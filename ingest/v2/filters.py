"""Member-level search predicates and attributed filter witnesses."""

from .identity import normalise, postcode
from .storage import literal

FILTER_VERSION="member-filter-1"
FACETS=("country","category","organisation","postcode","area","group")


def create_index(db,build):
    db.execute(f"""create view member_filter as select *,norm(term_text) term_normalised from (
        select d.reference_build_id,d.location_group_id,d.source_record_id,d.source_observation_id,
        case d.detail_kind when 'category' then 'category' when 'name' then 'name' else 'identifier' end facet,
        d.value_text facet_value,d.value_text term_text,d.evidence_table,d.evidence_id,null::varchar address_id
        from details d where current_eligible and detail_kind in ('category','name','identifier')
        union all select d.reference_build_id,d.location_group_id,d.source_record_id,d.source_observation_id,
        'group',d.location_group_id,g.display_name,'source_observation',d.source_observation_id,null
        from details d join location_group g using(location_group_id) where detail_kind='category'
        union all select {literal(build)},l.location_group_id,l.source_record_id,m.selected_observation_id,
        case when e.entity_type='country' then 'country' when e.entity_type='organisation' then 'organisation'
        when e.entity_type='postcode' then 'postcode' else 'area' end,
        case when e.entity_type in ('postcode','country') then e.display_name else e.entity_id end,e.display_name,
        'entity_location',l.entity_location_id,l.source_address_id from entity_location l join search_entity e using(entity_id)
        join location_record m on m.location_group_id=l.location_group_id and m.source_record_id=l.source_record_id
        where l.current_eligible and l.association_type<>'self')""")


def canonical_filters(filters):
    unknown=set(filters)-set(FACETS)-{"text"}
    if unknown:
        raise ValueError("Unknown facets")
    output = []
    for facet in FACETS:
        values = {v for v in filters.get(facet, ()) if v}
        if facet == "postcode":
            values = {postcode(v) or v.strip().upper() for v in values}
        if values:
            output.append((facet, tuple(sorted(values))))
    if value := normalise(filters.get("text")):
        output.append(("text", (value,)))
    return tuple(output)


def _route_ctes(filters):
    predicates=[]
    args=[]
    for facet,values in canonical_filters(filters):
        if facet=="text":
            clause="""((facet in ('name','identifier') and contains(term_normalised,?))
                      or (facet='postcode' and contains(facet_value,?)))"""
            args.extend((values[0], values[0].replace(" ", "")))
        else:
            clause="facet=? and facet_value in ("+",".join("?" for _ in values)+")"
            args.extend((facet,*values))
        predicates.append(clause)
    if not predicates:
        return "", []
    # Member-wide hits can participate on every route. A null route itself
    # qualifies only when member-wide hits satisfy all predicates.
    selects=[f"select *,{i} predicate_no from member_filter where {c}" for i,c in enumerate(predicates)]
    sql=f"""with hits as ({" union all ".join(selects)}), routes as (
        select distinct source_record_id,address_id from hits), qualified as (
        select x.source_record_id,x.address_id from routes x join hits h on h.source_record_id=x.source_record_id
        and (h.address_id is null or h.address_id=x.address_id) group by 1,2 having count(distinct h.predicate_no)={len(selects)})"""
    return sql, args


def qualifying_routes(filters):
    ctes, args = _route_ctes(filters)
    if not ctes:
        return "select source_record_id,address_id from member_filter where facet='group'", []
    return ctes + " select * from qualified", args


def witnesses(filters):
    ctes, args = _route_ctes(filters)
    if not ctes:
        return "select * from member_filter where facet='group'", []
    sql=ctes+""", chosen as (
        select * from qualified qualify row_number() over(partition by source_record_id order by address_id nulls last)=1)
        select h.* exclude(predicate_no) from chosen x join hits h on h.source_record_id=x.source_record_id
        and (h.address_id is null or h.address_id=x.address_id) qualify row_number() over(
        partition by h.source_record_id,h.predicate_no order by h.evidence_table,h.evidence_id)=1"""
    return sql,args

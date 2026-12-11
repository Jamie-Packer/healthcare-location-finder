"""Member-level search predicates and attributed filter witnesses."""

from .identity import normalise, postcode
from .storage import literal

FILTER_VERSION="member-filter-2"
FACETS=("country","category","organisation","postcode","area","group")


def index_query(build):
    bid = literal(build)
    return f"""with members as (
        select {bid} reference_build_id, location_group_id, source_record_id,
               selected_observation_id as source_observation_id
        from location_record
    ) select *,norm(term_text) term_normalised from (
        select m.*, 'name' facet,n.name_text facet_value,n.name_text term_text,
               'source_name' evidence_table,n.source_name_id evidence_id,null::varchar address_id
        from members m join source_name n using(source_observation_id)
        union all select m.*, 'identifier',i.identifier_value,i.identifier_value,
               'source_identifier',i.source_identifier_id,null
        from members m join source_identifier i using(source_observation_id)
        union all select m.*, 'category',o.service_category,o.service_category,
               'source_observation',m.source_observation_id,null
        from members m join source_observation o using(source_observation_id)
        union all select m.*, 'group',m.location_group_id,g.display_name,
               'source_observation',m.source_observation_id,null
        from members m join location_group g using(location_group_id)
        union all select m.reference_build_id, m.location_group_id, m.source_record_id,
        coalesce(r.subject_observation_id, a.source_observation_id, l.evidence_observation_id, m.source_observation_id),
        case when e.entity_type='country' then 'country' when e.entity_type='organisation' then 'organisation'
        when e.entity_type='postcode' then 'postcode' else 'area' end,
        case e.entity_type when 'postcode' then e.code when 'country' then e.display_name else e.entity_id end,
        case when e.entity_type='postcode' then e.code else e.display_name end,
        'entity_location',l.entity_location_id,l.source_address_id from entity_location l join search_entity e using(entity_id)
        left join source_relationship r using(assertion_id)
        left join source_address a using(source_address_id)
        join members m on m.location_group_id=l.location_group_id and m.source_record_id=l.source_record_id
        where l.current_eligible and l.association_type<>'self')"""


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
            clause="""((facet in ('name','identifier','area','organisation') and contains(term_normalised,?))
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

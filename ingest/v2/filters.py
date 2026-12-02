"""Member-level search predicates and attributed filter witnesses."""

from .identity import normalise

FILTER_VERSION="member-filter-1"
FACETS=("country","category","organisation","postcode","area","group")


def create_index(db,build):
    db.execute("""create view member_filter as
        select d.reference_build_id,d.location_group_id,d.source_record_id,d.source_observation_id,
        case d.detail_kind when 'category' then 'category' when 'name' then 'name' else 'identifier' end facet,
        d.value_text facet_value,d.value_text term_text,d.evidence_table,d.evidence_id,null::varchar address_id
        from details d where current_eligible and detail_kind in ('category','name','identifier')
        union all select d.reference_build_id,d.location_group_id,d.source_record_id,d.source_observation_id,
        'group',d.location_group_id,g.display_name,'source_observation',d.source_observation_id,null
        from details d join location_group g using(location_group_id) where detail_kind='category'
        union all select ?,l.location_group_id,l.source_record_id,m.selected_observation_id,
        case when e.entity_type='country' then 'country' when e.entity_type='organisation' then 'organisation'
        when e.entity_type='postcode' then 'postcode' else 'area' end,
        case when e.entity_type in ('postcode','country') then e.display_name else e.entity_id end,e.display_name,
        'entity_location',l.entity_location_id,l.source_address_id from entity_location l join search_entity e using(entity_id)
        join location_record m on m.location_group_id=l.location_group_id and m.source_record_id=l.source_record_id
        where l.current_eligible and l.association_type<>'self'""".replace("select ?,","select "+literal_build(build)+","))


def literal_build(value):
    from .storage import literal
    return literal(value)


def canonical_filters(filters):
    unknown=set(filters)-set(FACETS)-{"text"}
    if unknown:
        raise ValueError("Unknown facets")
    return tuple((k,tuple(sorted(set(v for v in filters.get(k,[]) if v)))) for k in FACETS
                 if filters.get(k))+ (("text",(normalise(filters["text"]),)),) if normalise(filters.get("text")) else tuple(
                     (k,tuple(sorted(set(filters[k])))) for k in FACETS if filters.get(k))


def witnesses(filters):
    predicates=[]
    args=[]
    for facet,values in canonical_filters(filters):
        if facet=="text":
            clause="contains(norm(term_text),?)"
            args.extend(values)
        else:
            clause="facet=? and facet_value in ("+",".join("?" for _ in values)+")"
            args.extend((facet,*values))
        predicates.append(clause)
    if not predicates:
        return "select * from member_filter where facet='group'",[]
    # Use an address as a candidate route only for members having address-bound predicates.
    # A null-address (member-wide) fact can participate on every compatible route.
    selects=[f"select *,{i} predicate_no from member_filter where {c}" for i,c in enumerate(predicates)]
    sql=f"""with hits as ({" union all ".join(selects)}), routes as (
        select distinct source_record_id,address_id from hits), qualified as (
        select x.source_record_id,x.address_id from routes x join hits h on h.source_record_id=x.source_record_id
        and (h.address_id is null or h.address_id=x.address_id) group by 1,2 having count(distinct h.predicate_no)={len(selects)}
        qualify row_number() over(partition by x.source_record_id order by x.address_id nulls last)=1)
        select h.* exclude(predicate_no) from qualified x join hits h on h.source_record_id=x.source_record_id
        and (h.address_id is null or h.address_id=x.address_id) qualify row_number() over(
        partition by h.source_record_id,h.predicate_no order by h.evidence_table,h.evidence_id)=1"""
    return sql,args

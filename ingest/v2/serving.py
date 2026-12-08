"""Versioned reader interfaces derived from one immutable set of base facts."""

from .filters import index_query
from .schema import MATCH_INPUT_FIELDS, STOPWORDS, TERM_EXACT_FIELDS
from .storage import literal


# Use only a supported ordering within the selected member's own product.
# Tied or undated active observations do not establish historical evidence.
HISTORICAL_OBSERVATIONS = """
    with dated as (
        select source_observation_id, source_record_id, source_product_id,
            coalesce(source_updated_date,effective_date) as comparable_date
        from source_observation join source_edition using(source_edition_id)
        where record_state='active' and record_kind in ('site','service','practice','service_base')
    )
    select source_observation_id from source_observation where record_state='inactive'
    union all
    select prior.source_observation_id from location_record l
    join dated chosen on chosen.source_observation_id=l.selected_observation_id
    join dated prior on prior.source_record_id=chosen.source_record_id and prior.source_product_id=chosen.source_product_id
    where prior.comparable_date<chosen.comparable_date
"""


def repeated_current_name(name):
    return f"""exists (select 1 from source_name chosen
        where chosen.source_observation_id=l.selected_observation_id
        and coalesce(chosen.name_normalised,chosen.name_text)=coalesce({name}.name_normalised,{name}.name_text))"""


def keyword_sql():
    stop = ",".join(literal(x) for x in STOPWORDS)
    return f"""case when detail_kind='identifier' then identifier_system||':'||value_text
        when starts_with(native_label,'postcode:') then value_text else
        array_to_string(list_filter(string_split(norm(value_text),' '),lambda v: v not in ({stop})),' ') end"""


def interfaces(db, build):
    bid=literal(build)
    db.execute("""create view term_paths as
        select 'name' term_kind,case when a.alias_scope='member_record' then 'member_record'
            when e.organisation_id is not null then 'organisation_only' when e.location_group_id is not null then 'group_only'
            when e.entity_type='postcode' then 'postcode' else 'geography' end evidence_scope,
        e.entity_id,e.location_group_id,e.organisation_id,a.source_record_id,n.source_observation_id,
        case when n.source_name_id is not null then 'source_name' end claim_table,n.source_name_id claim_id,
        null::varchar entity_location_id,'entity_alias' source_projection_table,a.alias_id source_projection_id,
        'alias_text' source_projection_field,a.alias_text term_text,a.alias_normalised term_normalised,
        null::varchar identifier_system,'name-norm-1' normalisation_version,a.derivation_rule,true current_eligible,
        false is_historical,to_json([n.source_field,coalesce(n.name_kind,a.derivation_rule)])::varchar semantic_role
        from entity_alias a join search_entity e using(entity_id) left join source_name n using(source_name_id)
        where e.organisation_id is null or e.organisation_id in (select organisation_id from current_organisations)
        union all
        select 'identifier',case when i.identifier_scope='member_record' then 'member_record'
            when e.organisation_id is not null then 'organisation_only' when e.entity_type='postcode' then 'postcode' else 'geography' end,
        e.entity_id,e.location_group_id,e.organisation_id,i.source_record_id,n.source_observation_id,
        case when n.source_identifier_id is not null then 'source_identifier' end,n.source_identifier_id,null,
        'entity_identifier',entity_identifier_id,'identifier_value',i.identifier_value,
        case when n.source_identifier_id is null then i.identifier_value else n.identifier_canonical end,
        i.identifier_system,'issuer-1',i.derivation_rule,true,false,to_json([n.source_field,coalesce(n.identifier_role,i.derivation_rule)])
        from entity_identifier i join search_entity e using(entity_id) left join source_identifier n using(source_identifier_id)
        where e.organisation_id is null or e.organisation_id in (select organisation_id from current_organisations)
        union all
        select case l.association_type when 'postcode' then 'postcode' else 'geography' end,
        case l.association_type when 'postcode' then 'postcode' else 'geography' end,e.entity_id,l.location_group_id,null,
        l.source_record_id,a.source_observation_id,case when a.source_address_id is not null then 'source_address' end,
        a.source_address_id,l.entity_location_id,'search_entity',e.entity_id,'display_name',e.display_name,
        case when l.association_type='postcode' then e.code else norm(e.display_name) end,null,
        case when l.association_type='postcode' then 'uk-postcode-1' else 'name-norm-1' end,
        l.derivation_rule,l.current_eligible,false,to_json([l.association_type,l.geography_basis,l.derivation_rule])
        from entity_location l join search_entity e using(entity_id) left join source_address a using(source_address_id)
        where l.current_eligible and l.association_type in ('postcode','geography')
        union all
        select 'address','address','location:'||l.location_group_id,l.location_group_id,null,l.source_record_id,
        a.source_observation_id,'source_address',a.source_address_id,null,'source_address',a.source_address_id,
        'address_line_1',a.address_line_1,norm(a.address_line_1),null,'name-norm-1',null,true,false,
        to_json([a.source_field,a.address_role]) from source_address a join location_record l on
        a.source_observation_id=l.selected_observation_id where a.address_line_1 is not null
        """)
    history=[]
    for table,kind,field,norm,issuer,role in (
            ("source_name","name","name_text","n.name_normalised","null","name_kind"),
            ("source_identifier","identifier","identifier_value","n.identifier_canonical","n.identifier_system","identifier_role"),
            ("source_address","address","address_line_1","norm(n.address_line_1)","null","address_role"),
            ("source_address","postcode","postcode","n.postcode_compact","null","address_role")):
        pk=table+"_id"
        name_filter = f"and not {repeated_current_name('n')}" if kind == "name" else ""
        history.append(f"""select '{kind}',case when '{kind}' in ('postcode','address') then '{kind}'
            when o.record_kind='organisation' then 'organisation_only' else 'member_record' end,
            e.entity_id,l.location_group_id,m.organisation_id,
            o.source_record_id,o.source_observation_id,'{table}',n.{pk},null,'{table}',n.{pk},'{field}',
            n.{field},{norm},{issuer},'{ {"identifier":"issuer-1","postcode":"uk-postcode-1"}.get(kind,"name-norm-1") }',
            null,false,true,to_json([n.source_field,n.{role}]) from {table} n
            join historical_observations using(source_observation_id)
            join source_observation o using(source_observation_id)
            left join location_record l on l.source_record_id=o.source_record_id and o.record_kind<>'organisation'
            left join organisation_record m on m.source_record_id=o.source_record_id and o.record_kind='organisation'
            left join search_entity e on e.entity_id=coalesce('location:'||l.location_group_id,'org:'||m.organisation_id)
            where n.{field} is not null {name_filter}""")
    def key_args(fields):
        return ",".join(f"lower({c}::varchar)" if c in ("current_eligible","is_historical") else c for c in fields)
    db.execute(f"""create view reference_term as with historical_observations as ({HISTORICAL_OBSERVATIONS})
        select distinct k('rt2',{key_args(TERM_EXACT_FIELDS)}) reference_term_id,{bid} reference_build_id,
        * exclude(semantic_role),k('mi1',{key_args(MATCH_INPUT_FIELDS)})
        match_input_fingerprint,'match-input-1' match_input_fingerprint_scheme
        from (select * from term_paths union all {" union all ".join(history)}) x""")
    db.execute(f"""create table details as with history as ({HISTORICAL_OBSERVATIONS})
        select {bid} reference_build_id,l.location_group_id,l.source_record_id,l.selected_observation_id source_observation_id,
        'name' detail_kind,'source_name' evidence_table,n.source_name_id evidence_id,n.name_kind native_label,
        n.name_text value_text,null::varchar identifier_system,null::varchar organisation_id,null::varchar relation_kind,
        true current_eligible,null::varchar derivation_rule
        from location_record l join source_name n on n.source_observation_id=l.selected_observation_id
        union all select {bid},l.location_group_id,l.source_record_id,o.source_observation_id,
        'name','source_name',n.source_name_id,
        concat_ws(' · ', 'Other active observation', e.source_product_id, n.name_kind),
        n.name_text,null,null,null,false,null
        from location_record l join source_observation o using(source_record_id)
        join source_edition e using(source_edition_id) join source_name n using(source_observation_id)
        where o.record_state='active' and o.record_kind in ('site','service','practice','service_base')
        and site_in_scope(e.source_product_id,o.native_class_code)
        and o.source_observation_id<>l.selected_observation_id
        and not exists (select 1 from history h where h.source_observation_id=o.source_observation_id)
        and not {repeated_current_name('n')}
        union all select {bid},l.location_group_id,l.source_record_id,l.selected_observation_id,'identifier','source_identifier',
        i.source_identifier_id,i.identifier_role,i.identifier_value,i.identifier_system,null,null,true,null
        from location_record l join source_identifier i on i.source_observation_id=l.selected_observation_id
        union all select {bid},l.location_group_id,l.source_record_id,l.selected_observation_id,'category','source_observation',
        o.source_observation_id,o.native_class_label,o.service_category,null,null,null,true,o.service_category_rule
        from location_record l join source_observation o on l.selected_observation_id=o.source_observation_id
        union all select {bid},l.location_group_id,l.source_record_id,l.selected_observation_id,'address','source_address',
        a.source_address_id,a.address_role,coalesce(a.address_text,
        nullif(concat_ws(', ',a.address_line_1,a.address_line_2,a.address_line_3,a.town,a.postcode),'')),
        null,null,null,true,null from location_record l join source_address a on a.source_observation_id=l.selected_observation_id
        where a.address_text is not null or nullif(concat_ws(', ',a.address_line_1,a.address_line_2,a.address_line_3,a.town,a.postcode),'') is not null
        union all select {bid},l.location_group_id,l.source_record_id,
        coalesce(r.subject_observation_id,a.source_observation_id,l.evidence_observation_id),
        case when l.association_type='organisation_assertion' then 'organisation_assertion' else 'geography' end,
        case when l.assertion_id is not null then 'source_relationship' when l.source_address_id is not null then
        'source_address' else 'source_observation' end,coalesce(l.assertion_id,l.source_address_id,l.evidence_observation_id),
        case when l.association_type='postcode' then 'postcode:'||a.postcode_lookup_outcome
             when l.association_type='geography' then concat_ws(':', e.entity_type, l.geography_basis,
                  coalesce(r.native_relation_label,r.native_relation_code))
             else coalesce(r.native_relation_label,r.native_relation_code,l.geography_basis,l.association_type) end,
        e.display_name,
        e.code_system,e.organisation_id,l.relation_kind,l.current_eligible,l.derivation_rule
        from entity_location l join search_entity e using(entity_id) left join source_relationship r using(assertion_id)
        left join source_address a using(source_address_id) where l.association_type<>'self'""")
    db.execute(f"""create table components as select * exclude(component) replace ('keyword_component' as detail_kind,
        'group-keywords-1' as derivation_rule, component as value_text)
        from (select *, {keyword_sql()} component
        from details where current_eligible and (detail_kind in ('name','organisation_assertion') or
        (detail_kind='identifier' and native_label='native_id') or
        (detail_kind='geography' and starts_with(native_label,'postcode:')))) x where nullif(component,'') is not null""")
    db.execute(f"""create view group_member_detail as select * from details union select * from components
        union all select {bid},location_group_id,null,null,'keyword_component',null,null,'group identifier fallback',
        'Group '||location_group_id,null,null,null,true,'group-keywords-1' from location_group g
        where not exists(select 1 from components c where c.location_group_id=g.location_group_id)""")
    def display(expr,cond):
        clean=f"regexp_replace(trim({expr}),'\\s+',' ','g')"
        return f"string_agg(distinct {clean},chr(10) order by {clean}) filter(where {cond})"
    db.execute(f"""create view location_group_export as with lists as (select location_group_id,
        {display("value_text","detail_kind='category'")} service_categories,
        {display("value_text||' ('||concat_ws(', ',native_label,relation_kind)||')'","detail_kind='organisation_assertion'")} associated_organisations,
        {display("identifier_system||':'||value_text","detail_kind='identifier'")} qualified_identifiers
        from details where current_eligible group by 1), geo as (select l.location_group_id,
        {display("e.display_name","e.entity_type='country'")} country_names,
        {display("e.entity_type||': '||e.display_name||' ('||l.geography_basis||')'","true")} geographies
        from entity_location l join search_entity e using(entity_id) where l.current_eligible and l.association_type='geography'
        group by 1), keywords as (select location_group_id,string_agg(value_text,' ' order by component_order,value_text) match_string
        from (select location_group_id,value_text,
            min(row(source_record_id,evidence_table,native_label,relation_kind)) component_order
            from components group by 1,2)
        group by 1), units as (select location_group_id,count(distinct unit_anchor_record_id) identifier_unit_count
        from location_record group by 1) select {bid} reference_build_id,g.location_group_id,g.display_name,
        nullif(concat_ws(', ',a.address_line_1,a.address_line_2,a.address_line_3),'') display_address,a.town display_town,
        g.display_postcode,g.grouping_postcode_compact,geo.country_names,lists.service_categories,g.member_record_count,
        units.identifier_unit_count,lists.associated_organisations,lists.qualified_identifiers,geo.geographies,
        g.member_set_fingerprint,coalesce(keywords.match_string,'Group '||g.location_group_id) match_string,
        'group-keywords-1' keyword_recipe_version,'keyword-stopwords-1' stopword_policy_version from location_group g
        left join lateral (select addr.* from location_record l
            join source_observation o on o.source_observation_id=l.selected_observation_id
            join source_edition e using(source_edition_id)
            join source_record r on r.source_record_id=l.source_record_id
            left join source_address addr on addr.source_observation_id=l.selected_observation_id
              and addr.address_role in ('service_location','service_base')
            where l.location_group_id=g.location_group_id
            order by addr.source_address_id=g.grouping_source_address_id desc,
                addr.source_address_id is not null desc,
                case when e.source_product_id in ('ods/ets','ods/wlhbsite','ods/epraccur','ods/npraccur',
                    'phs/hospitals','phs/gp_practices','maintained/ni_hsc_hospitals') then 1
                     when e.source_product_id in ('cqc/locations','ciw/services','care_inspectorate/services','rqia/services')
                     then 2 when e.source_product_id='ods/ephpsite' then 3 else 4 end,
                r.canonical_identifier,e.source_product_id,
                addr.ordinal,addr.source_address_id limit 1) a on true
        join units on units.location_group_id=g.location_group_id left join geo on geo.location_group_id=g.location_group_id
        left join lists on lists.location_group_id=g.location_group_id left join keywords on keywords.location_group_id=g.location_group_id""")
    db.execute("create view member_filter as " + index_query(build))

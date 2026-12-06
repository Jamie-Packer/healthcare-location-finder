"""Project eligible member evidence into selectable organisations, groups and areas."""

from .products import PRODUCTS, properties
from .storage import literal
from .eligibility import POLICY, linked_assertions, current_organisations, observation_eligibility


def project(db, evaluation, ledger, sources=()):
    observation_eligibility(db, evaluation)
    db.execute("create table product_country(product varchar, country varchar)")
    db.executemany("insert into product_country values (?,?)",[(p,properties(p)[3]) for p in PRODUCTS])
    db.execute("create table bridge_age(edition varchar,freshness varchar)")
    ages=[(r["source_edition_id"],r["freshness_state"]) for r in ledger["requests"] if r["source_edition_id"]]
    if ages:
        db.executemany("insert into bridge_age values (?,?)",ages)
    db.execute("create table product_freshness(product varchar, freshness varchar)")
    if sources:
        db.executemany("insert into product_freshness values (?,?)", [
            (s["product"], "maintained_snapshot" if s["product"].startswith("maintained/") else
             "cached_usable" if s["state"] == "cached" else "fresh" if s.get("checked_at") else "unknown")
            for s in sources
        ])
    db.execute("""insert into product_freshness
        select 'maintained/ni_hsc_hospitals','maintained_snapshot'
        where not exists(select 1 from product_freshness where product='maintained/ni_hsc_hospitals')""")
    db.execute("""create view member_freshness as select l.source_record_id, l.location_group_id,
        coalesce(f.freshness,'unknown') as freshness
        from location_record l join selected s on s.rid=l.source_record_id
        left join product_freshness f using(product)""")
    db.execute("""create view postcode_freshness as select coalesce(
        (select freshness from product_freshness where product='ons/postcodes'),'unknown') as freshness""")
    db.execute("""create table routes(eid varchar,etype varchar,label varchar,code varchar,issuer varchar,
        gid varchar,typ varchar,relation varchar,rid varchar,assertion varchar,address varchar,edition varchar,
        observation varchar,witness varchar,extent varchar,rule varchar,state varchar,basis varchar,
        freshness varchar,geo varchar)""")
    db.execute("""insert into routes by name select 'location:'||location_group_id eid,'location_group' etype,
        display_name as label,location_group_id gid,'self' typ,'self' relation,'self' extent,
        k('ev1','self',location_group_id) witness,'self-1' as rule,'current' state,'self' basis,
        case when bool_or(f.freshness='unknown') then 'unknown'
             when bool_or(f.freshness='cached_usable') then 'cached_usable'
             when bool_or(f.freshness='maintained_snapshot') then 'maintained_snapshot'
             else 'fresh' end freshness
        from location_group join member_freshness f using(location_group_id)
        group by location_group_id, display_name""")
    linked_assertions(db,evaluation)
    db.execute(f"""insert into routes by name select 'org:'||m.organisation_id eid,'organisation' etype,
        o.organisation_name as label,r.gid,'organisation_assertion' typ,r.interpretation_kind relation,
        r.subject_record_id rid,r.assertion_id as assertion,k('ev1','assertion',r.assertion_id) witness,
        'source_record' extent,{literal(POLICY)} as rule,r.evaluated_state state,
        r.basis,r.freshness from linked_assertions r join organisation_record m on m.source_record_id=r.target_record_id
        join organisation o using(organisation_id) where r.interpretation_kind<>'geography_of_source_record'""")
    db.execute("""create table board_names as select distinct health_board_code code,health_board_name as label,
                    regexp_replace(norm(health_board_name),'^NHS +','') bare from geo_council_board""")
    db.execute("""insert into routes by name select 'area:scotland_health_board:'||coalesce(b.code,t.canonical_identifier) eid,
        'health_board' etype,coalesce(b.label,t.native_identifier) as label,coalesce(b.code,t.canonical_identifier) code,
        'scotland_health_board' issuer,r.gid,'geography' typ,'geography_of_source_record' relation,r.subject_record_id rid,
        r.assertion_id as assertion,k('ev1','source_area',r.assertion_id) witness,'geography' extent,'source-area-1' as rule,
        r.evaluated_state state,case when r.evaluated_state='current' then 'source_geography' else r.basis end basis,
        r.freshness,'source_area' geo from linked_assertions r join source_record t on t.source_record_id=r.target_record_id
        left join board_names b on (t.record_namespace='area_scotland_health_board_code' and t.canonical_identifier=b.code)
        or (t.record_namespace='area_scotland_health_board_name' and regexp_replace(norm(t.native_identifier),'^NHS +','')=b.bare)
        where r.interpretation_kind='geography_of_source_record' and t.record_namespace like 'area_scotland_%'""")
    db.execute("""insert into routes by name select 'area:ods_geography:'||t.canonical_identifier eid,
        case r.target_role_code when 'RO142' then 'health_board' else 'region' end etype,
        'ODS geography '||t.native_identifier as label,t.native_identifier code,'ods_geography' issuer,
        r.gid,'geography' typ,'geography_of_source_record' relation,r.subject_record_id rid,
        r.assertion_id as assertion,k('ev1','source_area',r.assertion_id) witness,'geography' extent,'ods-source-area-1' as rule,
        r.evaluated_state state,case when r.evaluated_state='current' then 'source_geography' else r.basis end basis,
        r.freshness,'source_area' geo from linked_assertions r join source_record t on t.source_record_id=r.target_record_id
        where t.record_namespace='area_ods' and r.target_role_code in ('RO128','RO142','RO185','RO209')""")
    db.execute("""create table addresses as select a.*,l.source_record_id rid,l.location_group_id gid,f.freshness from
        source_address a join location_record l on l.selected_observation_id=a.source_observation_id
        join member_freshness f on f.source_record_id=l.source_record_id
        where a.address_role in ('service_location','service_base','other_service_location')""")
    db.execute("""insert into routes by name select 'postcode:'||postcode_compact eid,'postcode' etype,
        postcode_compact as label,postcode_compact code,'uk_postcode' issuer,gid,'postcode' typ,'geography_of_source_record' relation,
        rid,source_address_id address,k('ev1','postcode',source_address_id) witness,'geography' extent,
        'postcode-shape-1' as rule,'current' state,
        case when freshness='maintained_snapshot' then 'maintained_snapshot' else 'active_register_scope' end basis,
        freshness from addresses
        where postcode_compact is not null""")
    for field,lookup,typ in (("country_code","CTRY","country"),("region_code","RGN","region"),
                             ("county_code","CTY","county"),("local_authority_code","LAD","local_authority"),
                             ("icb_code","ICB","icb"),("sicbl_code","SICBL","health_board")):
        restriction = {"CTY":"and p.country_code='E92000001' and n.code not like 'E13%'",
                       "RGN":"and p.country_code='E92000001'","ICB":"and p.country_code='E92000001'",
                       "SICBL":"and p.country_code='W92000004' and n.code like 'W%'"}.get(lookup,"")
        db.execute(f"""insert into routes by name select 'area:ons:'||n.code eid,'{typ}' etype,n.name as label,
            n.code,'ons' issuer,a.gid,'geography' typ,'geography_of_source_record' relation,a.rid,
            a.source_address_id address,a.postcode_lookup_source_edition_id edition,
            k('ev1','postcode_lookup',a.source_address_id,a.postcode_lookup_source_edition_id) witness,
            'geography' extent,'nspl-1' as rule,case a.postcode_lookup_outcome when 'current' then 'current'
            else 'historical' end state,'postcode_lookup' basis,f.freshness,'postcode_lookup' geo
            from addresses a join geo_postcodes p using(postcode_compact) join geo_{lookup} n on p.{field}=n.code
            cross join postcode_freshness f where n.code not like '%99999999' and n.name not ilike '(pseudo)%' {restriction}""")
    from .products import SEEDS
    db.execute(f"""create view geo_ni_trust as select distinct lcg_code,trust_code,trust_name from
               read_csv({literal(SEEDS/'ni_lcg_trust.csv')},all_varchar=true)""")
    db.execute("""insert into routes by name select 'area:ni_hsc_area:'||n.trust_code eid,'hsc_trust_area' etype,
        n.trust_name as label,n.trust_code code,'ni_hsc_area' issuer,r.gid,'geography' typ,
        'geography_of_source_record' relation,r.subject_record_id rid,r.assertion_id as assertion,
        k('ev1','source_area',r.assertion_id) witness,'geography' extent,'ni-source-area-1' as rule,r.evaluated_state state,
        case when r.evaluated_state='current' then 'source_geography' else r.basis end basis,
        r.freshness,'source_area' geo from linked_assertions r
        join source_record t on t.source_record_id=r.target_record_id and t.record_namespace='area_ni_lcg'
        join geo_ni_trust n on n.lcg_code=t.canonical_identifier""")
    for typ,scheme,lookup,join,code,label,country in (
        ("health_board","scotland_health_board","geo_council_board","n.council_code=p.local_authority_code","health_board_code","health_board_name","S92000003"),
        ("hsc_trust_area","ni_hsc_area","geo_ni_trust","n.lcg_code=p.sicbl_code","trust_code","trust_name","N92000002")):
        db.execute(f"""insert into routes by name select 'area:{scheme}:'||n.{code} eid,'{typ}' etype,n.{label} as label,
            n.{code} code,'{scheme}' issuer,a.gid,'geography' typ,'geography_of_source_record' relation,a.rid,
            a.source_address_id address,a.postcode_lookup_source_edition_id edition,
            k('ev1','postcode_lookup',a.source_address_id,a.postcode_lookup_source_edition_id) witness,
            'geography' extent,'nspl-1' as rule,case a.postcode_lookup_outcome when 'current' then 'current'
            else 'historical' end state,'postcode_lookup' basis,f.freshness,'postcode_lookup' geo from addresses a
            join geo_postcodes p using(postcode_compact) join {lookup} n on {join}
            cross join postcode_freshness f where p.country_code='{country}'""")
    db.execute("""insert into routes by name select 'area:ons:'||c.code eid,'country' etype,c.name as label,c.code,'ons' issuer,
          a.gid,'geography' typ,'geography_of_source_record' relation,a.rid,a.source_address_id address,
          k('ev1','source_country',a.source_address_id) witness,'geography' extent,'source-country-1' as rule,
          'current' state,'source_country' basis,a.freshness,'source_country' geo
          from addresses a join geo_CTRY c on upper(trim(a.country_name))=upper(c.name)""")
    db.execute("""insert into routes by name select 'area:ons:'||c.code eid,'country' etype,c.name as label,c.code,'ons' issuer,
        l.location_group_id gid,'geography' typ,'geography_of_source_record' relation,l.source_record_id rid,
        l.selected_observation_id observation,k('ev1','product_country',l.selected_observation_id) witness,
        'geography' extent,'product-country-1' as rule,'current' state,'product_country' basis,f.freshness,
        'product_country' geo from location_record l join selected s on l.source_record_id=s.rid
        join product_country pc using(product) join geo_CTRY c on c.name=pc.country
        join member_freshness f on f.source_record_id=l.source_record_id
        where not exists(select 1 from routes x where x.rid=s.rid and etype='country' and state='current')""")
    db.execute(f"""insert into entity_location select distinct k('el2',eid,gid,typ,relation,rid,witness,rule),
        eid,gid,typ,relation,assertion,rid,address,edition,observation,witness,extent,rule,state,basis,
        state='current',date {literal(evaluation)},freshness,geo from routes""")
    current_organisations(db, ledger)
    db.execute("""create view usable_organisation_observations as select p.* from organisation_observations p
        join source_observation o on o.source_observation_id=p.oid where p.state='active'
        and not exists(select 1 from stale_organisation_editions s where s.edition=o.source_edition_id)""")
    db.execute("""insert into search_entity select eid,etype,min(label),null,null,min(code),min(issuer),null,
        coalesce(norm(min(label)),min(label)),count(distinct gid) filter(where state='current') from routes
        where etype not in ('organisation','location_group') group by eid,etype""")
    db.execute("""insert into search_entity by name select 'org:'||organisation_id entity_id,'organisation' entity_type,
        coalesce(chosen.label,case when o.organisation_id in (select organisation_id from current_organisations)
            then r.record_namespace||': '||r.native_identifier end,o.organisation_name) display_name,o.organisation_id,r.native_identifier code,
        case when r.native_identifier is not null then r.record_namespace end code_system,
        organisation_kind entity_subtype,organisation_name search_text,
        (select count(distinct gid) from routes where eid='org:'||organisation_id and state='current') location_group_count
        from organisation o join source_record r on r.source_record_id=o.anchor_record_id
        left join lateral (select p.label from organisation_record m join usable_organisation_observations p
          on p.rid=m.source_record_id where m.organisation_id=o.organisation_id and p.nid is not null
          order by p.nid=o.preferred_source_name_id desc,p.product like 'ord/%',p.product,p.label,p.oid limit 1) chosen on true
        where exists(select 1 from organisation_record m join source_observation p using(source_record_id)
          where m.organisation_id=o.organisation_id and p.record_kind='organisation' and p.record_state='active')
        or exists(select 1 from routes where eid='org:'||o.organisation_id)""")
    db.execute("""insert into search_entity by name select 'location:'||location_group_id entity_id,'location_group' entity_type,
        display_name, location_group_id,display_name search_text,1 location_group_count from location_group""")
    db.execute("""create table owners as select 'location:'||location_group_id eid,l.source_record_id rid,
        selected_observation_id oid,'member_record' as scope from location_record l union all
        select distinct 'org:'||organisation_id,r.source_record_id,o.oid,'entity' from organisation_record r
        join usable_organisation_observations o on o.rid=r.source_record_id join search_entity e using(organisation_id)
        where o.state='active'""")
    db.execute("""insert into entity_alias select k('ea1',eid,scope,n.source_name_id,n.name_text),eid,n.name_text,
        n.name_normalised,scope,rid,n.source_name_id,coalesce(n.source_name_id=o.preferred_source_name_id,false),null
        from owners join source_name n on oid=n.source_observation_id left join organisation o on eid='org:'||o.organisation_id""")
    db.execute("""insert into entity_alias select k('ea1',entity_id,'entity','display-1',display_name),entity_id,
        display_name,norm(display_name),'entity',null,null,true,'display-1' from search_entity e
        where not exists(select 1 from entity_alias a where a.entity_id=e.entity_id and a.is_preferred)""")
    db.execute("""insert into entity_identifier select k('ei1',eid,scope,identifier_system,identifier_value,source_identifier_id),
        eid,identifier_system,identifier_value,scope,rid,source_identifier_id,
        case when i.claim_basis='validated_source_rule' then 'derived'
             when identifier_system='hsc_seed_site' then 'manually_maintained' else 'source_assigned' end,i.rule_version
        from owners join source_identifier i on oid=i.source_observation_id""")
    db.execute("""insert into entity_identifier select k('ei1',entity_id,'entity',code_system,code,'area-code-1'),
        entity_id,code_system,code,'entity',null,null,'derived','area-code-1' from search_entity
        where code is not null and entity_type<>'organisation'""")
    db.execute("""update search_entity e set search_text=x.terms from (
        select entity_id,string_agg(distinct term,' ' order by term) terms from (
            select entity_id,alias_normalised term from entity_alias
            union all select entity_id,norm(identifier_value) from entity_identifier
        ) terms where term is not null group by entity_id) x where x.entity_id=e.entity_id and e.entity_type<>'location_group'""")

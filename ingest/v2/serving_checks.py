"""Validate materialised consumer interfaces against their base evidence."""

from .checks import reject
from .schema import ASSETS, MATCH_INPUT_FIELDS, SQL_TYPES, TERM_EXACT_FIELDS, columns
from .serving import HISTORICAL_OBSERVATIONS
from .storage import literal


def verify_interfaces(db, directory, build):
    for name, interface in ASSETS.items():
        src = f"read_parquet({literal(directory / (name + '.parquet'))})"
        actual = db.execute("describe select * from " + src).fetchall()
        expected = columns(interface)
        if [(r[0], r[1]) for r in actual] != [(n, SQL_TYPES[t[0]]) for n, t in expected]:
            raise ValueError(f"Wrong serving profile for {name}")
        db.execute(f"create view {name} as select * from {src}")
        conditions = [f"{n} is null" for n,t in expected if t.endswith("!")]
        conditions.extend(f"{n}=''" for n,t in expected if t.startswith("T"))
        conditions.append(f"reference_build_id <> {literal(build)}")
        reject(db,name+" serving values",f"select 1 from {name} where "+" or ".join(conditions))
    verify_terms(db)
    verify_groups(db)


def verify_terms(db):
    args = ",".join(f"lower({n}::varchar)" if n in ("current_eligible","is_historical") else n for n in TERM_EXACT_FIELDS)
    reject(db,"term identity",f"""select 1 from reference_term where reference_term_id<>k('rt2',{args})
           union all select 1 from reference_term group by reference_build_id,reference_term_id having count(*)>1""")
    reject(db,"term scope", f"""with history as ({HISTORICAL_OBSERVATIONS})
        select 1 from reference_term t left join search_entity e using(entity_id)
        left join location_group g on g.location_group_id=t.location_group_id
        left join organisation org on org.organisation_id=t.organisation_id
        left join source_observation o on o.source_observation_id=t.source_observation_id
        left join history h on t.is_historical and h.source_observation_id=t.source_observation_id
        left join location_record l on l.location_group_id=t.location_group_id and l.source_record_id=t.source_record_id
        where (t.claim_table is null)<>(t.claim_id is null)
          or (t.claim_id is null and t.derivation_rule is null)
          or (t.evidence_scope='member_record' and t.source_record_id is null)
          or (t.evidence_scope='group_only' and (t.location_group_id is null or t.source_record_id is not null))
          or (t.evidence_scope='organisation_only' and t.organisation_id is null and not is_historical)
          or (t.term_kind='identifier')<>(t.identifier_system is not null)
          or (t.source_observation_id is not null and o.source_record_id is distinct from t.source_record_id)
          or (t.entity_id is not null and e.entity_id is null)
          or (t.organisation_id is not null and org.organisation_id is null)
          or (t.location_group_id is not null and g.location_group_id is null)
          or (t.location_group_id is not null and t.source_record_id is not null and l.source_record_id is null)
          or t.current_eligible=t.is_historical
          or (t.is_historical and (t.source_record_id is null or h.source_observation_id is null))
          or t.term_kind not in ('name','identifier','postcode','address','geography')
          or t.evidence_scope not in ('member_record','group_only','organisation_only','postcode','address','geography')
          or t.match_input_fingerprint_scheme<>'match-input-1'""")
    semantic_args = ",".join(
        f"lower(t.{n}::varchar)" if n in ("current_eligible", "is_historical")
        else "semantic_role" if n == "semantic_role" else f"t.{n}" for n in MATCH_INPUT_FIELDS
    )
    reject(db, "match input fingerprint", f"""with inputs as (
        select t.*, case t.source_projection_table
          when 'entity_alias' then to_json([n.source_field,coalesce(n.name_kind,t.derivation_rule)])
          when 'entity_identifier' then to_json([i.source_field,coalesce(i.identifier_role,t.derivation_rule)])
          when 'entity_location' then to_json([l.association_type,l.geography_basis,l.derivation_rule])
          when 'search_entity' then to_json([l.association_type,l.geography_basis,l.derivation_rule])
          when 'source_name' then to_json([n.source_field,n.name_kind])
          when 'source_identifier' then to_json([i.source_field,i.identifier_role])
          when 'source_address' then to_json([a.source_field,a.address_role])
        end::varchar as semantic_role
        from reference_term t
        left join source_name n on t.claim_table='source_name' and n.source_name_id=t.claim_id
        left join source_identifier i on t.claim_table='source_identifier' and i.source_identifier_id=t.claim_id
        left join source_address a on t.claim_table='source_address' and a.source_address_id=t.claim_id
        left join entity_location l using(entity_location_id)
        ) select 1 from inputs t where match_input_fingerprint is distinct from k('mi1',{semantic_args})""")
    claims = ("source_name","source_identifier","source_address")
    reject(db,"term claim table",f"""select 1 from reference_term where claim_table not in
            ({','.join(literal(n) for n in claims)})""")
    for table in claims:
        reject(db,"term native owner",f"""select 1 from reference_term t left join {table} n on n.{table}_id=t.claim_id
            where t.claim_table={literal(table)} and (n.{table}_id is null or
            t.source_observation_id is distinct from n.source_observation_id)""")
    paths = {
        "entity_alias":("alias_id", "alias_text",
             """p.entity_id=t.entity_id and p.source_record_id is not distinct from t.source_record_id
                and p.alias_text=t.term_text and p.source_name_id is not distinct from t.claim_id
                and p.derivation_rule is not distinct from t.derivation_rule"""),
        "entity_identifier":("entity_identifier_id","identifier_value",
             """p.entity_id=t.entity_id and p.source_record_id is not distinct from t.source_record_id
                and p.identifier_value=t.term_text and p.identifier_system=t.identifier_system
                and p.source_identifier_id is not distinct from t.claim_id
                and p.derivation_rule is not distinct from t.derivation_rule"""),
        "entity_location":("entity_location_id","entity_id",
             "p.entity_id=t.entity_id and p.entity_location_id=t.entity_location_id and p.source_record_id=t.source_record_id and p.location_group_id=t.location_group_id and p.current_eligible"),
        "search_entity":("entity_id","display_name",
             "p.entity_id=t.entity_id and p.display_name=t.term_text"),
        "source_name":("source_name_id","name_text","p.source_name_id=t.claim_id and p.name_text=t.term_text"),
        "source_identifier":("source_identifier_id","identifier_value",
             "p.source_identifier_id=t.claim_id and p.identifier_value=t.term_text and p.identifier_system=t.identifier_system"),
        "source_address":("source_address_id",None,
             """p.source_address_id=t.claim_id and
               ((t.source_projection_field='address_line_1' and p.address_line_1=t.term_text)
               or (t.source_projection_field='postcode' and p.postcode=t.term_text))"""),
    }
    reject(db,"term projection table","select 1 from reference_term where source_projection_table not in ("+
           ",".join(literal(n) for n in paths)+")")
    for table,(pk,field,match) in paths.items():
        condition = f"and t.source_projection_field={literal(field)}" if field else ""
        reject(db,"term projection owner",f"""select 1 from reference_term t anti join {table} p on
              p.{pk}=t.source_projection_id and ({match}) {condition}
              where t.source_projection_table={literal(table)}""")
    reject(db,"term location route","""select 1 from reference_term t left join entity_location l using(entity_location_id)
        where t.source_projection_table='search_entity' and (l.entity_location_id is null or l.entity_id<>t.entity_id
        or l.source_record_id is distinct from t.source_record_id or l.location_group_id is distinct from t.location_group_id
        or l.source_address_id is distinct from t.claim_id or l.association_type<>t.term_kind
        or l.derivation_rule is distinct from t.derivation_rule
        or not l.current_eligible)""")


def verify_groups(db):
    reject(db,"summary group coverage", """select 1 from location_group g full join (
            select location_group_id,count(*) n,min(member_set_fingerprint) fingerprint,min(member_record_count) size
            from location_group_export group by 1) s using(location_group_id)
            where g.location_group_id is null or n is distinct from 1 or fingerprint<>g.member_set_fingerprint
            or size<>g.member_record_count""")
    reject(db,"summary detail binding", """select 1 from group_member_detail d
        left join location_group_export g using(reference_build_id,location_group_id)
        left join location_record l on l.location_group_id=d.location_group_id and l.source_record_id=d.source_record_id
        left join source_observation o on o.source_observation_id=d.source_observation_id
        where g.location_group_id is null or (d.evidence_table is null)<>(d.evidence_id is null)
        or (d.evidence_table is null and d.derivation_rule is null)
        or (d.source_record_id is null and not (detail_kind='keyword_component' and d.evidence_id is null))
        or (d.source_record_id is not null and l.source_record_id is null)
        or (d.source_observation_id is not null and o.source_record_id is distinct from d.source_record_id)""")
    reject(db,"detail paths", """select * from group_member_detail group by all having count(*)>1""")
    reject(db,"member filter grain", """select 1 from member_filter f left join location_record l
        on l.source_record_id=f.source_record_id and l.location_group_id=f.location_group_id
        left join source_address a on a.source_address_id=f.address_id
        left join source_observation o on o.source_observation_id=a.source_observation_id
        where l.location_group_id is null or f.source_observation_id<>l.selected_observation_id
        or (f.address_id is not null and o.source_record_id is distinct from f.source_record_id)
        or f.facet not in ('country','category','organisation','postcode','area','group','name','identifier')""")
    reject(db,"member filter association route", """select 1 from member_filter f
        anti join entity_location l on l.entity_location_id=f.evidence_id
            and l.location_group_id=f.location_group_id and l.source_record_id=f.source_record_id
            and l.source_address_id is not distinct from f.address_id and l.current_eligible
        where f.facet in ('country','organisation','postcode','area') and f.evidence_table='entity_location'
        union all select 1 from member_filter
        where (facet in ('country','organisation','postcode','area'))<>(evidence_table='entity_location')""")

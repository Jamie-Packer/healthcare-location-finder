"""Validate materialised consumer interfaces against their base evidence."""

from .errors import PipelineError
from .checks import reject
from .filters import index_query
from .schema import ASSETS, MATCH_INPUT_FIELDS, SQL_TYPES, TERM_EXACT_FIELDS, columns
from .serving import HISTORICAL_OBSERVATIONS, repeated_current_name, keyword_sql
from .storage import literal


def verify_interfaces(db, directory, build):
    for name, interface in ASSETS.items():
        src = f"read_parquet({literal(directory / (name + '.parquet'))})"
        actual = db.execute("describe select * from " + src).fetchall()
        expected = columns(interface)
        if [(r[0], r[1]) for r in actual] != [(n, SQL_TYPES[t[0]]) for n, t in expected]:
            raise PipelineError(f"Wrong serving profile for {name}")
        db.execute(f"create view {name} as select * from {src}")
        conditions = [f"{n} is null" for n,t in expected if t.endswith("!")]
        conditions.extend(f"{n}=''" for n,t in expected if t.startswith("T"))
        conditions.append(f"reference_build_id <> {literal(build)}")
        reject(db,name+" serving values",f"select 1 from {name} where "+" or ".join(conditions))
    verify_terms(db)
    verify_groups(db)
    reject(db, "member filter projection", f"""with expected as ({index_query(build)})
        (select * from member_filter except all select * from expected)
        union all
        (select * from expected except all select * from member_filter)""")


def verify_terms(db):
    reject(db,"term normalisation", """select 1 from reference_term t where
        term_normalised is distinct from case term_kind
            when 'identifier' then case when claim_table='source_identifier'
                then canonical_identifier(identifier_system,term_text) else term_text end
            when 'postcode' then postcode_norm(term_text) else norm(term_text) end
        or normalisation_version is distinct from case term_kind when 'identifier' then 'issuer-1'
            when 'postcode' then 'uk-postcode-1' else 'name-norm-1' end""")
    reject(db,"current organisation term currency", """select 1 from reference_term t
        where current_eligible and organisation_id is not null and organisation_id not in
          (select organisation_id from current_organisations)""")
    reject(db,"current organisation observation currency", """select 1 from reference_term t
        where t.current_eligible and t.organisation_id is not null and t.source_observation_id is not null
          and not exists(select 1 from current_organisation_observations o
              where o.source_observation_id=t.source_observation_id)""")
    reject(db,"current term expired evidence", """select 1 from reference_term t
        join source_observation o using(source_observation_id)
        join stale_organisation_editions s on s.edition=o.source_edition_id where t.current_eligible""")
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
    reject(db, "historical name repeats current name", f"""select 1 from reference_term t
        join source_name n on n.source_name_id=t.claim_id
        join location_record l on l.source_record_id=t.source_record_id
        where t.is_historical and t.term_kind='name' and {repeated_current_name('n')}""")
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
    required = (
        ("entity_alias", "alias_id", "alias_text", "name"),
        ("entity_identifier", "entity_identifier_id", "identifier_value", "identifier"),
    )
    for table, pk, field, kind in required:
        reject(db,"term coverage " + table,f"""select 1 from {table} p join search_entity e using(entity_id)
            where (e.organisation_id is null or e.organisation_id in (select organisation_id from current_organisations))
            and not exists(select 1 from reference_term t where t.source_projection_table='{table}'
                and t.source_projection_id=p.{pk} and t.source_projection_field='{field}'
                and t.term_kind='{kind}' and t.current_eligible and not t.is_historical)""")
    reject(db,"term coverage current address", """select 1 from location_record l join source_address a
        on a.source_observation_id=l.selected_observation_id where a.address_line_1 is not null
        and not exists(select 1 from reference_term t where t.source_projection_table='source_address'
            and t.source_projection_id=a.source_address_id and t.source_projection_field='address_line_1'
            and t.location_group_id=l.location_group_id and t.source_record_id=l.source_record_id
            and t.term_kind='address' and t.current_eligible)""")
    reject(db,"term coverage current routes", """select 1 from entity_location l
        where l.current_eligible and l.association_type in ('postcode','geography')
        and not exists(select 1 from reference_term t where t.entity_location_id=l.entity_location_id
            and t.source_projection_table='search_entity' and t.source_projection_id=l.entity_id
            and t.term_kind=l.association_type and t.current_eligible)""")
    reject(db,"current term scope", """select 1 from reference_term t join search_entity e using(entity_id)
        left join entity_alias a on t.source_projection_table='entity_alias' and a.alias_id=t.source_projection_id
        left join entity_identifier i on t.source_projection_table='entity_identifier' and i.entity_identifier_id=t.source_projection_id
        where not is_historical and evidence_scope is distinct from case
          when t.source_projection_table='source_address' then 'address'
          when t.source_projection_table='search_entity' then t.term_kind
          when coalesce(a.alias_scope,i.identifier_scope)='member_record' then 'member_record'
          when e.organisation_id is not null then 'organisation_only'
          when e.location_group_id is not null then 'group_only'
          when e.entity_type='postcode' then 'postcode' else 'geography' end""")
    for table, kind, field in (("source_name","name","name_text"),
                               ("source_identifier","identifier","identifier_value"),
                               ("source_address","address","address_line_1"),
                               ("source_address","postcode","postcode")):
        repeated = f"and not {repeated_current_name('n')}" if kind == "name" else ""
        reject(db,"term coverage historical " + kind, f"""with history as ({HISTORICAL_OBSERVATIONS})
            select 1 from {table} n join history using(source_observation_id)
            join source_observation o using(source_observation_id)
            left join location_record l on l.source_record_id=o.source_record_id and o.record_kind<>'organisation'
            where n.{field} is not null {repeated} and not exists(select 1 from reference_term t
              where t.source_projection_table='{table}' and t.source_projection_id=n.{table}_id
                and t.source_projection_field='{field}' and t.term_kind='{kind}' and t.is_historical)""")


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
    reject(db,"detail name claim", """select 1 from group_member_detail d
        join location_record m using(location_group_id,source_record_id)
        anti join source_name n on d.evidence_table='source_name' and d.evidence_id=n.source_name_id
            and d.source_observation_id=n.source_observation_id and d.value_text=n.name_text
            and d.current_eligible=(d.source_observation_id=m.selected_observation_id)
        where d.detail_kind='name'""")
    for table, kind in (("source_name", "name"), ("source_identifier", "identifier"), ("source_address", "address")):
        usable = ("and coalesce(n.address_text,n.address_line_1,n.address_line_2,n.address_line_3,n.town,n.postcode) is not null"
                  if kind == "address" else "")
        reject(db,"detail coverage " + kind,f"""select 1 from location_record l join {table} n
            on n.source_observation_id=l.selected_observation_id where true {usable} and not exists(
            select 1 from group_member_detail d where d.location_group_id=l.location_group_id
              and d.source_record_id=l.source_record_id and d.evidence_table='{table}'
              and d.evidence_id=n.{table}_id and d.detail_kind='{kind}' and d.current_eligible)""")
    reject(db,"detail coverage category", """select 1 from location_record l join source_observation o
        on o.source_observation_id=l.selected_observation_id where o.service_category is not null
        and not exists(select 1 from group_member_detail d where d.location_group_id=l.location_group_id
            and d.source_record_id=l.source_record_id and d.detail_kind='category'
            and d.evidence_id=o.source_observation_id and d.value_text=o.service_category and d.current_eligible)""")
    reject(db,"detail coverage routes", """select 1 from entity_location l
        left join source_relationship r using(assertion_id) left join source_address a using(source_address_id)
        where l.association_type<>'self' and not exists(select 1 from group_member_detail d
            where d.location_group_id=l.location_group_id and d.source_record_id=l.source_record_id
            and d.evidence_id=coalesce(l.assertion_id,l.source_address_id,l.evidence_observation_id)
            and d.detail_kind=case when l.association_type='organisation_assertion' then 'organisation_assertion' else 'geography' end
            and d.current_eligible=l.current_eligible)""")
    reject(db,"detail keyword coverage", """select 1 from location_group g where not exists(
        select 1 from group_member_detail d where d.location_group_id=g.location_group_id
        and d.detail_kind='keyword_component' and d.current_eligible)""")
    reject(db,"detail identifier claim", """select 1 from group_member_detail d
        anti join source_identifier i on i.source_identifier_id=d.evidence_id
            and d.evidence_table='source_identifier' and i.source_observation_id=d.source_observation_id
            and i.identifier_value=d.value_text and i.identifier_system=d.identifier_system
        where d.detail_kind='identifier'""")
    reject(db,"detail address claim", """select 1 from group_member_detail d
        anti join source_address a on a.source_address_id=d.evidence_id and d.evidence_table='source_address'
            and a.source_observation_id=d.source_observation_id and a.address_role=d.native_label
            and d.value_text=coalesce(a.address_text,nullif(concat_ws(', ',a.address_line_1,a.address_line_2,
                a.address_line_3,a.town,a.postcode),'')) where d.detail_kind='address'""")
    reject(db,"detail category claim", """select 1 from group_member_detail d anti join source_observation o
        on d.evidence_table='source_observation' and o.source_observation_id=d.evidence_id
        and o.source_observation_id=d.source_observation_id and o.service_category=d.value_text
        and o.service_category_rule=d.derivation_rule where d.detail_kind='category'""")
    reject(db,"detail route claim", """select 1 from group_member_detail d where d.detail_kind in ('organisation_assertion','geography')
        and not exists(select 1 from entity_location l join search_entity e using(entity_id)
          left join source_relationship r using(assertion_id) left join source_address a using(source_address_id)
          where l.association_type<>'self' and l.location_group_id=d.location_group_id and l.source_record_id=d.source_record_id
          and d.evidence_id=coalesce(l.assertion_id,l.source_address_id,l.evidence_observation_id)
          and d.source_observation_id is not distinct from coalesce(r.subject_observation_id,a.source_observation_id,l.evidence_observation_id)
          and d.value_text=e.display_name and d.current_eligible=l.current_eligible
          and d.relation_kind=l.relation_kind and d.derivation_rule=l.derivation_rule
          and d.organisation_id is not distinct from e.organisation_id
          and d.detail_kind=case when l.association_type='organisation_assertion' then 'organisation_assertion' else 'geography' end)""")
    keyword_inputs = f"""select *, {keyword_sql()} component from group_member_detail
        where current_eligible and (detail_kind in ('name','organisation_assertion') or
        (detail_kind='identifier' and native_label='native_id') or
        (detail_kind='geography' and starts_with(native_label,'postcode:')))"""
    reject(db,"detail keyword source coverage",f"""with inputs as ({keyword_inputs})
        select 1 from inputs i where nullif(component,'') is not null and not exists(
            select 1 from group_member_detail d where d.location_group_id=i.location_group_id
              and d.source_record_id=i.source_record_id and d.evidence_id=i.evidence_id
              and d.detail_kind='keyword_component' and d.value_text=i.component)""")
    reject(db,"summary keyword meaning", f"""with inputs as ({keyword_inputs}), components as (
        select location_group_id,component,min(row(source_record_id,evidence_table,native_label,relation_kind)) ordering
        from inputs where nullif(component,'') is not null group by 1,2), expected as (
        select location_group_id,string_agg(component,' ' order by ordering,component) match_string from components group by 1)
        select 1 from location_group_export g left join expected e using(location_group_id)
        where g.match_string is distinct from coalesce(e.match_string,'Group '||g.location_group_id)""")

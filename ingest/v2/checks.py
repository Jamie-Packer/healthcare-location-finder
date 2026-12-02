"""Cross-table invariants for imported and freshly built catalogues."""

from .schema import ENUMS, TABLES, columns, references, primary
from .storage import literal

# Every query returns offending rows. These checks also run over reimported wire files.
CHECKS = {
    "native identity": """select 1 from source_record where (identity_basis='native') <>
        (native_identifier is not null and canonical_identifier is not null and anchor_record_id is null and derived_identity_key is null)
        or (identity_basis='derived_endpoint' and (anchor_record_id is null or derived_identity_key is null or native_identifier is not null))""",
    "occurrences": "select 1 from source_observation where occurrence_count<1 or (service_category is null)<>(service_category_rule is null)",
    "attribute presence": "select 1 from source_attribute where (value_presence='value')<>(value_text is not null)",
    "identifier origin": "select 1 from source_identifier where (claim_basis='validated_source_rule')<>(rule_version is not null)",
    "assertion endpoints": """select 1 from source_relationship r left join source_observation s on s.source_observation_id=r.subject_observation_id
        left join source_observation t on t.source_observation_id=r.target_observation_id where s.source_record_id<>r.subject_record_id
        or t.source_record_id<>r.target_record_id or s.source_edition_id<>r.source_edition_id or t.source_edition_id<>r.source_edition_id""",
    "one eligible mapping": """with eligible as (select distinct source_record_id from source_observation
        join source_edition using(source_edition_id)
        where record_kind in ('site','service','practice','service_base') and record_state='active'
        and source_product_id not like 'ord/%'
        and coalesce(native_class_code,'') not like '%RO31%'), actual as (select source_record_id,count(*) n
        from location_record group by 1) select 1 from eligible full join actual using(source_record_id)
        where n is distinct from 1 or eligible.source_record_id is null""",
    "one organisation mapping": """with eligible as (select source_record_id from source_observation where record_kind='organisation'
        union select target_record_id from source_relationship r where interpretation_kind<>'geography_of_source_record'
        and not exists(select 1 from source_observation o where o.source_record_id=r.target_record_id
        and o.record_kind in ('site','service','practice','service_base','geography'))),
        actual as (select source_record_id,count(*) n from organisation_record group by 1)
        select 1 from eligible full join actual using(source_record_id) where n is distinct from 1 or eligible.source_record_id is null""",
    "preferred alias": """select 1 from search_entity e left join entity_alias a using(entity_id)
        group by e.entity_id having count(*) filter(where is_preferred)<>1""",
    "unit pair": """select 1 from location_record l join source_observation o on o.source_observation_id=l.selected_observation_id
        left join source_name n on n.source_name_id=l.unit_source_name_id left join source_address a on a.source_address_id=l.unit_source_address_id
        where o.source_record_id<>l.source_record_id or o.record_state<>'active' or n.source_observation_id is distinct from a.source_observation_id
        or (n.source_name_id is not null and not exists(select 1 from location_record m where m.unit_anchor_record_id=l.unit_anchor_record_id
        and m.selected_observation_id=n.source_observation_id))""",
    "unit assignment": """select 1 from location_record group by unit_anchor_record_id having count(distinct location_group_id)<>1 or
        count(distinct row(unit_source_name_id,unit_source_address_id))<>1""",
    "group representative": """select 1 from location_group g where not exists(select 1 from location_record l where
        l.location_group_id=g.location_group_id and l.unit_source_name_id is not distinct from g.grouping_source_name_id
        and l.unit_source_address_id is not distinct from g.grouping_source_address_id)""",
    "group size": """select 1 from location_group g left join location_record l using(location_group_id)
        group by g.location_group_id,member_record_count having count(l.source_record_id)<>member_record_count""",
    "qualified display code": "select 1 from search_entity where (code is null)<>(code_system is null)",
    "eligible group count": """select 1 from search_entity e left join entity_location l using(entity_id)
        group by e.entity_id,location_group_count having count(distinct l.location_group_id) filter(where current_eligible)<>location_group_count""",
    "association evidence": """select 1 from entity_location l left join source_address a using(source_address_id)
        left join source_observation o on o.source_observation_id=a.source_observation_id
        left join source_relationship r using(assertion_id) left join location_record m on m.location_group_id=l.location_group_id
        and m.source_record_id=l.source_record_id where
        (current_eligible<>(association_state='current')) or (current_eligible and freshness_state='stale')
        or (association_type='self')<>(l.source_record_id is null) or (association_type<>'self' and m.source_record_id is null)
        or (association_type='geography')<>(geography_basis is not null) or
        ((association_type='organisation_assertion' or coalesce(geography_basis='source_area',false))<>(l.assertion_id is not null))
        or ((association_type='postcode' or coalesce(geography_basis in ('postcode_lookup','source_country'),false))<>(a.source_address_id is not null))
        or (coalesce(geography_basis='postcode_lookup',false)<>(lookup_source_edition_id is not null))
        or (coalesce(geography_basis='product_country',false)<>(evidence_observation_id is not null))
        or l.evidence_observation_id<>m.selected_observation_id or o.source_record_id<>m.source_record_id
        or r.subject_record_id<>m.source_record_id or (association_type='organisation_assertion' and not exists(
        select 1 from organisation_record x where x.source_record_id=r.target_record_id and l.entity_id='org:'||x.organisation_id))""",
    "decision direction": """select 1 from resolution_decision where right_record_id<=left_record_id or
        (decision_kind='location_group_assignment')<>(location_group_id is not null and right_record_id is null)""",
}


def reject(db,label,sql):
    if db.execute(f"select 1 from ({sql}) invalid limit 1").fetchall():
        raise ValueError(f"Invalid catalogue: {label}")


def validate(db):
    for table in TABLES:
        pk=primary(table)
        reject(db,table+" duplicate key",f"select {pk} from {table} group by 1 having count(*)>1")
        conditions=[]
        for col,kind in columns(table):
            if kind.endswith("!"):
                conditions.append(f"{col} is null")
            if kind.startswith("T"):
                conditions.append(f"{col}=''")
            if col in ENUMS:
                vals=",".join(literal(v) for v in ENUMS[col].split())
                conditions.append(f"{col} not in ({vals})")
        reject(db,table+" values",f"select 1 from {table} where "+" or ".join(conditions))
        for field,target in references(table).items():
            reject(db,table+"."+field,f"select 1 from {table} s anti join {target} t on s.{field}=t.{primary(target)} where s.{field} is not null")
    for label,sql in CHECKS.items():
        reject(db,label,sql)
    for t,claim,scope in (("entity_alias","source_name","alias_scope"),("entity_identifier","source_identifier","identifier_scope")):
        pk=primary(claim)
        reject(db,t+" owner",f"""select 1 from {t} i join search_entity e using(entity_id) left join {claim} c using({pk})
            left join source_observation o using(source_observation_id) where
            (i.{pk} is null and i.derivation_rule is null) or o.source_record_id is distinct from i.source_record_id
            and i.{pk} is not null or (i.{scope}='member_record' and not exists(select 1 from location_record l
            where l.location_group_id=e.location_group_id and l.source_record_id=i.source_record_id))
            or (e.organisation_id is not null and i.source_record_id is not null and not exists(select 1 from
            organisation_record m where m.organisation_id=e.organisation_id and m.source_record_id=i.source_record_id))""")
    evidence=("source_record","source_observation","source_name","source_identifier","source_address","source_attribute","source_relationship")
    for table, in db.execute("select distinct evidence_table from resolution_evidence").fetchall():
        if table not in evidence:
            raise ValueError("Invalid resolution evidence table")
        reject(db,"resolution evidence target",f"""select 1 from resolution_evidence e anti join {table} t
                on t.{primary(table)}=e.evidence_id where evidence_table={literal(table)}""")

"""Cross-table invariants for imported and freshly built catalogues."""

from .errors import PipelineError
from .schema import TABLES, columns, enum_values, references, primary
from .storage import literal
from ingest.geography import POSTCODE_POLICY, public_postcodes

# Every query returns offending rows. These checks also run over reimported wire files.
CHECKS = {
    "public postcode boundary": f"""select 1 from source_address
        where postcode_compact is not null and not ({public_postcodes()}) and
        (postcode_lookup_outcome<>'not_attempted' or postcode_lookup_source_edition_id is not null
         or postcode_lookup_rule<>'{POSTCODE_POLICY}')""",
    "native identity": """select 1 from source_record where (identity_basis='native') <>
        (native_identifier is not null and canonical_identifier is not null and anchor_record_id is null and derived_identity_key is null)
        or (identity_basis='derived_endpoint' and (anchor_record_id is null or derived_identity_key is null
            or native_identifier is not null or canonical_identifier is not null))""",
    "derived endpoint native identifier": """select 1 from source_identifier i
        join source_observation o using(source_observation_id) join source_record r using(source_record_id)
        where r.identity_basis='derived_endpoint' and i.identifier_role='native_id'""",
    "occurrences": "select 1 from source_observation where occurrence_count<1 or (service_category is null)<>(service_category_rule is null)",
    "attribute presence": "select 1 from source_attribute where (value_presence='value')<>(value_text is not null)",
    "identifier origin": "select 1 from source_identifier where (claim_basis='validated_source_rule')<>(rule_version is not null)",
    "normalised postcode and lookup": """select 1 from source_address where
        (postcode_status='usable_shape')<>(postcode_compact is not null)
        or (postcode_status='missing')<>(postcode is null)
        or (postcode_lookup_outcome in ('current','terminated','unmatched'))<>(postcode_lookup_source_edition_id is not null)
        or (postcode_lookup_source_edition_id is not null and postcode_status<>'usable_shape')
        or (postcode_status<>'usable_shape' and postcode_lookup_outcome<>postcode_status)""",
    "assertion endpoints": """select 1 from source_relationship r left join source_observation s on s.source_observation_id=r.subject_observation_id
        left join source_observation t on t.source_observation_id=r.target_observation_id where s.source_record_id<>r.subject_record_id
        or t.source_record_id<>r.target_record_id or s.source_edition_id<>r.source_edition_id or t.source_edition_id<>r.source_edition_id""",
    "one eligible mapping": """with eligible as (select distinct source_record_id from eligible_site_observations), actual as (select source_record_id,count(*) n
        from location_record group by 1) select 1 from eligible full join actual using(source_record_id)
        where n is distinct from 1 or eligible.source_record_id is null""",
    "contradicted current association": """select 1 from entity_location l join source_relationship r using(assertion_id)
        where l.current_eligible and exists(select 1 from contradicted_organisation_targets t
            where t.source_record_id=r.target_record_id)""",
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
        where o.source_record_id<>l.source_record_id or not exists(select 1 from eligible_site_observations s
            where s.source_observation_id=l.selected_observation_id) or n.source_observation_id is distinct from a.source_observation_id
        or (n.source_name_id is not null and not exists(select 1 from location_record m where m.unit_anchor_record_id=l.unit_anchor_record_id
        and m.selected_observation_id=n.source_observation_id))""",
    "unit assignment": """select 1 from location_record group by unit_anchor_record_id having count(distinct location_group_id)<>1 or
        count(distinct row(unit_source_name_id,unit_source_address_id))<>1""",
    "unit anchor coverage": """select 1 from location_record l where not exists(
        select 1 from location_record a where a.source_record_id=l.unit_anchor_record_id
        and a.location_group_id=l.location_group_id and a.unit_anchor_record_id=l.unit_anchor_record_id)
        or not exists(select 1 from resolution_decision d where d.decision_kind='location_group_assignment'
        and d.decision_outcome='accepted' and d.left_record_id=l.unit_anchor_record_id and d.location_group_id=l.location_group_id)""",
    "group representative": """select 1 from location_group g where not exists(select 1 from location_record l where
        l.location_group_id=g.location_group_id and l.unit_source_name_id is not distinct from g.grouping_source_name_id
        and l.unit_source_address_id is not distinct from g.grouping_source_address_id)""",
    "group size": """select 1 from location_group g left join location_record l using(location_group_id)
        group by g.location_group_id,member_record_count having count(l.source_record_id)<>member_record_count""",
    "qualified display code": "select 1 from search_entity where (code is null)<>(code_system is null)",
    "entity grain": """select 1 from search_entity where (entity_type='organisation')<>(organisation_id is not null)
        or (entity_type='location_group')<>(location_group_id is not null)
        or (entity_type='organisation' and entity_id<>'org:'||organisation_id)
        or (entity_type='location_group' and entity_id<>'location:'||location_group_id)""",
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
    "location mapping basis": """select 1 from location_record l join location_group g using(location_group_id)
        where (g.group_kind='source_linked_unit' and l.mapping_basis not in
               ('source_cross_reference','legacy_validated_cross_reference'))
        or (l.mapping_basis='source_singleton' and g.group_kind<>'source_singleton')""",
    "decision direction": """select 1 from resolution_decision where right_record_id<=left_record_id or
        (decision_kind='location_group_assignment')<>(location_group_id is not null)
        or (decision_kind='location_group_assignment')<>(right_record_id is null)""",
    "assignment pair evidence": """select 1 from resolution_decision d join location_record l
        on l.source_record_id=d.left_record_id and l.location_group_id=d.location_group_id
        where d.decision_kind='location_group_assignment' and
        ((l.unit_source_name_id is not null and not exists(select 1 from resolution_evidence e
          where e.resolution_decision_id=d.resolution_decision_id and e.evidence_role='chosen_name' and e.evidence_id=l.unit_source_name_id))
        or (l.unit_source_address_id is not null and not exists(select 1 from resolution_evidence e
          where e.resolution_decision_id=d.resolution_decision_id and e.evidence_role='chosen_address' and e.evidence_id=l.unit_source_address_id)))""",
    "witness identity and meaning": """with binding as (select l.*,e.entity_type,e.code,e.display_name,e.location_group_id entity_group,
        a.postcode_compact,a.postcode_lookup_outcome,a.postcode_lookup_source_edition_id,o.source_product_id,
        r.interpretation_kind,
        case l.association_type when 'self' then k('ev1','self',l.location_group_id)
          when 'organisation_assertion' then k('ev1','assertion',l.assertion_id)
          when 'postcode' then k('ev1','postcode',l.source_address_id)
          else case l.geography_basis
            when 'source_area' then k('ev1','source_area',l.assertion_id)
            when 'postcode_lookup' then k('ev1','postcode_lookup',l.source_address_id,l.lookup_source_edition_id)
            when 'source_country' then k('ev1','source_country',l.source_address_id)
            when 'product_country' then k('ev1','product_country',l.evidence_observation_id) end end expected,
        a.country_name, t.record_namespace target_namespace
        from entity_location l join search_entity e using(entity_id)
        left join source_address a using(source_address_id) left join source_relationship r using(assertion_id)
        left join source_record t on t.source_record_id=r.target_record_id
        left join (select s.source_observation_id,d.source_product_id from source_observation s
                   join source_edition d using(source_edition_id)) o on o.source_observation_id=l.evidence_observation_id)
        select 1 from binding where association_evidence_key is distinct from expected
        or entity_location_id<>k('el2',entity_id,location_group_id,association_type,relation_kind,source_record_id,expected,derivation_rule)
        or (association_type='self' and (extent<>'self' or relation_kind<>'self' or eligibility_basis<>'self'
          or entity_group is distinct from location_group_id or not current_eligible))
        or (association_type='organisation_assertion' and (extent<>'source_record' or entity_type<>'organisation'
          or relation_kind is distinct from interpretation_kind))
        or (association_type='postcode' and (entity_type<>'postcode' or code is distinct from postcode_compact))
        or (geography_basis='postcode_lookup' and (lookup_source_edition_id is distinct from postcode_lookup_source_edition_id
          or current_eligible<>(postcode_lookup_outcome='current')))
        or (geography_basis='source_country' and (entity_type<>'country'
          or upper(trim(country_name)) is distinct from upper(display_name)))
        or (geography_basis='product_country' and entity_type<>'country')
        or (geography_basis='source_area' and (target_namespace not like 'area_%' or interpretation_kind<>'geography_of_source_record'))
        or (association_state='conflicted' and eligibility_basis<>'conflicting_evidence')
        or (association_state='future' and eligibility_basis<>'not_yet_effective')
        or (current_eligible and eligibility_basis in ('explicit_ended','not_yet_effective','no_current_evidence','conflicting_evidence','stale_input'))""",
}


def reject(db,label,sql):
    if db.execute(f"select 1 from ({sql}) invalid limit 1").fetchall():
        raise PipelineError(f"Invalid catalogue: {label}")


def validate_identity_links(db):
    """Check published link witnesses and connectivity, without resolving again."""
    reject(db, "identity link evidence coverage", """select 1 from resolution_decision d
        cross join (values ('left'),('right')) sides(side)
        where d.decision_outcome='accepted' and d.decision_kind in ('location_identity_link','organisation_identity_link')
          and (not exists(select 1 from resolution_evidence e where e.resolution_decision_id=d.resolution_decision_id
                and e.evidence_side=side and e.evidence_role=case when d.reason_code='exact_name_address' then 'chosen_name' else 'identity_claim' end
                and e.evidence_table=case when d.reason_code='exact_name_address' then 'source_name' else 'source_identifier' end)
            or (d.decision_kind='organisation_identity_link' and d.reason_code='legacy_validated_cross_reference'
                and not exists(select 1 from resolution_evidence e where e.resolution_decision_id=d.resolution_decision_id
                    and e.evidence_side=side and e.evidence_role='chosen_name' and e.evidence_table='source_name'))
            or (d.reason_code='exact_name_address' and not exists(select 1 from resolution_evidence e
                where e.resolution_decision_id=d.resolution_decision_id and e.evidence_side=side
                  and e.evidence_role='chosen_address' and e.evidence_table='source_address'))
            or (d.decision_kind='location_identity_link' and d.reason_code='legacy_validated_cross_reference'
                and (not exists(select 1 from resolution_evidence e where e.resolution_decision_id=d.resolution_decision_id
                    and e.evidence_side=side and e.evidence_role='supporting_assertion' and e.evidence_table='source_relationship')
                  or (d.rule_version<>'site-preference-1' and not exists(select 1 from resolution_evidence e
                    where e.resolution_decision_id=d.resolution_decision_id and e.evidence_side=side
                      and e.evidence_role='chosen_address' and e.evidence_table='source_address')))))""")
    for kind, table, owner in (("location", "location_record", "unit_anchor_record_id"),
                               ("organisation", "organisation_record", "organisation_id")):
        membership = dict(db.execute(f"select source_record_id,{owner} from {table}").fetchall())
        parent = {r:r for r in membership}

        def root(r):
            while parent[r] != r:
                parent[r] = parent[parent[r]]
                r = parent[r]
            return r

        for a,b in db.execute("""select left_record_id,right_record_id from resolution_decision
                where decision_kind=? and decision_outcome='accepted'""", [kind+"_identity_link"]).fetchall():
            if a not in membership or b not in membership or membership[a] != membership[b]:
                raise PipelineError(f"Invalid catalogue: {kind} link membership")
            parent[root(a)] = root(b)
        components = {}
        for r, group in membership.items():
            representative = components.setdefault(group, root(r))
            if representative != root(r):
                raise PipelineError(f"Invalid catalogue: {kind} identity link connectivity")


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
            if enum := enum_values(table,col):
                vals=",".join(literal(v) for v in enum)
                conditions.append(f"{col} not in ({vals})")
        reject(db,table+" values",f"select 1 from {table} where "+" or ".join(conditions))
        for field,target in references(table).items():
            reject(db,table+"."+field,f"select 1 from {table} s anti join {target} t on s.{field}=t.{primary(target)} where s.{field} is not null")
    for label,sql in CHECKS.items():
        reject(db,label,sql)
    validate_identity_links(db)
    for kind, table, entity, method in (
        ("location","location_record","location_group_id","location_group"),
        ("organisation","organisation_record","organisation_id","organisation"),
    ):
        reject(db,kind+" membership fingerprint",f"""select 1 from {method} g join (
            select {entity},k('mf1','source-record-set-1',to_json(list(distinct source_record_id
            order by source_record_id))::varchar) expected from {table} group by 1) s using({entity})
            where g.member_set_fingerprint<>s.expected""")
    reject(db,"location group key", """select 1 from location_group g left join
        (select location_group_id,min(unit_anchor_record_id) anchor,count(distinct unit_anchor_record_id) unit_count
         from location_record group by 1) u using(location_group_id)
        where case grouping_key_scheme when 'location-name-postcode-1' then
             (grouping_name_normalised is null or grouping_postcode_compact is null or fallback_reason is not null
              or grouping_source_name_id is null or grouping_source_address_id is null
              or location_group_id<>k('lg1','location-name-postcode-1',grouping_name_normalised,grouping_postcode_compact))
        else (u.unit_count is distinct from 1 or grouping_name_normalised is not null
              or grouping_postcode_compact is not null or fallback_reason is null
              or grouping_source_name_id is not null or grouping_source_address_id is not null
              or location_group_id<>k('lg1','location-source-fallback-1',u.anchor)) end""")
    for t,claim,scope in (("entity_alias","source_name","alias_scope"),("entity_identifier","source_identifier","identifier_scope")):
        pk=primary(claim)
        reject(db,t+" owner",f"""select 1 from {t} i join search_entity e using(entity_id) left join {claim} c using({pk})
            left join source_observation o using(source_observation_id) where
            (i.{pk} is null and i.derivation_rule is null) or o.source_record_id is distinct from i.source_record_id
            and i.{pk} is not null or (i.{scope}='member_record' and not exists(select 1 from location_record l
            where l.location_group_id=e.location_group_id and l.source_record_id=i.source_record_id))
            or (e.organisation_id is not null and i.source_record_id is not null and not exists(select 1 from
            organisation_record m where m.organisation_id=e.organisation_id and m.source_record_id=i.source_record_id))
            or (e.location_group_id is not null and i.source_record_id is not null and not exists(select 1 from
            location_record l where l.location_group_id=e.location_group_id and l.source_record_id=i.source_record_id))""")
    evidence=("source_record","source_observation","source_name","source_identifier","source_address","source_attribute","source_relationship")
    for table, in db.execute("select distinct evidence_table from resolution_evidence").fetchall():
        if table not in evidence:
            raise PipelineError("Invalid resolution evidence table")
        if table=="source_relationship":
            owner, join = "t.subject_record_id", ""
        elif table in ("source_record","source_observation"):
            owner, join = "t.source_record_id", ""
        else:
            owner, join = "o.source_record_id", "join source_observation o on o.source_observation_id=t.source_observation_id"
        reject(db,"resolution evidence target",f"""with owners as (
            select t.{primary(table)} claim,{owner} rid from {table} t {join}
        ) select 1 from resolution_evidence e join resolution_decision d using(resolution_decision_id)
            left join owners a on a.claim=e.evidence_id where evidence_table={literal(table)} and
            (a.rid is null or (evidence_side='left' and a.rid<>d.left_record_id)
              or (evidence_side='right' and a.rid is distinct from d.right_record_id)
              or (evidence_side='component' and d.decision_kind='location_group_assignment' and not exists(
                select 1 from location_record l where l.source_record_id=a.rid
                  and l.unit_anchor_record_id=d.left_record_id and l.location_group_id=d.location_group_id))
              or (evidence_side='component' and d.decision_kind='organisation_identity_link' and not exists(
                select 1 from resolution_evidence c where c.resolution_decision_id=d.resolution_decision_id
                  and c.evidence_role='component_member' and c.evidence_id=a.rid)))""")

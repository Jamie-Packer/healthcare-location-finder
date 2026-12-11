"""Structural and semantic diagnostics against a pinned immutable baseline."""

from collections import defaultdict
import csv
import io
import json
import zipfile

from ingest.download import sha256_file
from .errors import PipelineError
from .identity import canonical, identifier, key, normalise
from .eligibility import CURRENT_SLOTS
from .schema import TABLES, fingerprint
from .storage import Writer, literal, rows


def migration(db,directory):
    if not directory:
        return {"status":"unavailable","reason":"No pinned version one bundle supplied"}
    archive=directory/"location-reference-bundle.zip"
    digest=sha256_file(archive)
    if (directory/(archive.name+".sha256")).read_text().split()[0].lower()!=digest:
        raise PipelineError("Migration bundle checksum mismatch")
    current={(r["ns"],r["code"]):(r["gid"],r["rid"],r["anchor"]) for r in rows(db,"""select record_namespace ns,
             canonical_identifier code,location_group_id gid,source_record_id rid,unit_anchor_record_id anchor
             from location_record join source_record using(source_record_id)""")}
    all_native={(namespace,code):rid for namespace,code,rid in db.execute("""select record_namespace,
        canonical_identifier,source_record_id from source_record where identity_basis='native'""").fetchall()}
    hsc={(normalise(name),pc):code for name,pc,code in db.execute("""select label,pc,code from selected
           where ns='hsc_seed_site'""").fetchall()}
    links=set()
    with zipfile.ZipFile(archive) as z:
        m=json.loads(z.read("manifest.json"))
        if m["schema_version"]!="1.0.0":
            raise PipelineError("Expected schema one migration baseline")
        mapped=[]
        with z.open("location.csv") as handle:
            for row in csv.DictReader(io.TextIOWrapper(handle,encoding="utf-8-sig")):
                claims=[(row[a],row[b]) for a,b in (("nhs_code_system","nhs_code"),("regulator_id_system","regulator_id"))
                        if row[a] and row[b]]
                if row["location_id_basis"]=="hsc_seed":
                    code=hsc.get((normalise(row["name"]),row["postcode_compact"]))
                    if code:
                        claims.append(("hsc_seed_site",code))
                claims=[(namespace,identifier(namespace,value)) for namespace,value in claims]
                destinations=sorted({current[c][0] for c in claims if c in current})
                mappings=[dict(namespace=c[0],identifier=c[1],record=all_native.get(c),
                               group=current[c][0] if c in current else None,
                               unit=current[c][2] if c in current else None) for c in claims]
                status=("mapped" if len(destinations)==1 else "ambiguous" if destinations else
                        "historical_only" if any(all_native.get(c) for c in claims) else "unmapped")
                mapped.append(dict(previous=row["location_id"],groups=destinations,qualified_members=mappings,status=status))
                if row["source"]=="ods+cqc":
                    links.add((row["nhs_code"],row["regulator_id"]))
    decisions={(r["ods"],r["cqc"]):r for r in rows(db,"""select a.canonical_identifier ods,b.canonical_identifier cqc,
         d.resolution_decision_id,d.reason_code,d.decision_outcome from resolution_decision d
         join source_record a on a.source_record_id in (d.left_record_id,d.right_record_id) and a.record_namespace='ods'
         join source_record b on b.source_record_id in (d.left_record_id,d.right_record_id) and b.record_namespace='cqc_location'
         where decision_kind='location_identity_link'""")}
    new={pair for pair,r in decisions.items() if r["decision_outcome"]=="accepted"}
    return dict(status="compared",build_id=m["build_id"],contract_sha256=m["contract_sha256"],bundle_sha256=digest,
                cache_sha256=sha256_file(directory/"source-cache.zip"),locations=mapped,
                direct_links=dict(previous=len(links),current=len(new),lost=sorted(links-new),gained=sorted(new-links),
                                  retained_examples=sorted(links & new)[:12],
                                  changed_decisions=[decisions.get(pair,dict(ods=pair[0],cqc=pair[1],
                                      decision_outcome="no_candidate")) for pair in sorted(links ^ new)]))


def membership(db, prefix, kind):
    table,pk=("location_record","location_group_id") if kind=="location_group" else ("organisation_record","organisation_id")
    return dict(db.execute(f"select {pk},list(source_record_id order by source_record_id) from {prefix}{table} group by 1").fetchall())


def field_trails(db,w,before,build):
    def current(prefix):
        raw = CURRENT_SLOTS
        for table in ("source_attribute","source_observation","source_edition"):
            raw=raw.replace(f" {table} ",f" {prefix}{table} ")
        return {r["source_field_key"]:r for r in rows(db,f"""
            with usable as (select * from ({raw}) where supported),
            supported as (
                select source_field_key,min(source_record_id) as owner,min(value_text) as value,
                    list(distinct source_attribute_id order by source_attribute_id) claim_ids
                from usable group by 1 having count(distinct row(value_presence,value_text))=1
            ), links as (
                select s.source_field_key,min(m.organisation_id) organisation_id,
                       bool_and(endpoint.identity_basis='derived_endpoint') derived_endpoint,
                       list(distinct r.assertion_id order by r.assertion_id) assertions
                from supported s join {prefix}source_relationship r using(source_field_key)
                join usable u on u.source_field_key=r.source_field_key and u.source_observation_id=r.subject_observation_id
                join {prefix}organisation_record m on m.source_record_id=r.target_record_id
                join {prefix}source_record endpoint on endpoint.source_record_id=r.target_record_id
                group by 1 having count(distinct m.organisation_id)=1
            )
            select * from supported left join links using(source_field_key)
        """)}
    old,new=current("old_"),current("")
    details={}
    replaced=set()
    for field in sorted(old.keys() & new.keys()):
        a,b=old[field],new[field]
        if a["value"]==b["value"]:
            continue
        left,right=a["organisation_id"],b["organisation_id"]
        # Organisation replacement trails describe unresolved name-dependent
        # endpoints only. Native target transfers retain their own structural
        # events and the separate assertion-field change.
        if not (a["derived_endpoint"] or b["derived_endpoint"]) or any(
                row["organisation_id"] and not row["derived_endpoint"] for row in (a,b)):
            continue
        marker=key("ic2",before,build,"organisation",left,right,b["owner"],field)
        w.add("identity_changes",identity_change_id=marker,previous_build_id=before,build_id=build,
              entity_kind="organisation",previous_entity_id=left,entity_id=right,change_kind="field_value_changed",
              evidence_source_record_id=b["owner"],evidence_source_field_key=field,interpretation_status="structural_only",
              change_reason="provider_text_changed",scope_comparison="not_comparable")
        details[marker]=dict(reasons=["provider_text_changed"],previous_claims=a["claim_ids"],claims=b["claim_ids"],
                             previous_assertions=a["assertions"],assertions=b["assertions"],owner=b["owner"])
        replaced.update((left,right))
    return details,replaced


def structural(db,w,before,build):
    details,replaced=field_trails(db,w,before,build)
    for kind in ("organisation","location_group"):
        old=membership(db,"old_",kind)
        new=membership(db,"",kind)
        lookup={r:gid for gid,group in new.items() for r in group}
        edges=defaultdict(set)
        reverse=defaultdict(set)
        for a,group in old.items():
            edges[a]={lookup[r] for r in group if r in lookup}
            if a in new:
                edges[a].add(a)
            for b in edges[a]:
                reverse[b].add(a)
        pairs=[(a,b) for a in old for b in sorted(edges[a]) or [None]]
        pairs.extend((None,b) for b in new if not reverse[b])
        pk=kind+"_id"
        cols=("grouping_name_normalised,grouping_postcode_compact,grouping_method_version,fallback_reason"
              if kind=="location_group" else "anchor_record_id")
        def metadata(prefix):
            return {row[0]:row[1:] for row in db.execute(f"select {pk},{cols} from {prefix}{kind}").fetchall()}
        left,right=metadata("old_"),metadata("")
        for a,b in pairs:
            shared=sorted(set(old.get(a,())) & set(new.get(b,())))
            same=old.get(a)==new.get(b)
            ambiguous=len(edges[a])>1 or len(reverse[b])>1
            if kind=="organisation" and (not a or not b) and (a or b) in replaced:
                continue
            scope="not_comparable" if not a or not b else "ambiguous_overlap" if ambiguous else "same_member_set" if same else "changed_member_set"
            reasons=[]
            if not a or not b:
                reasons.append("introduced" if b else "absent")
            else:
                if ambiguous:
                    reasons.append("unresolved_overlap")
                if kind=="location_group":
                    x,y=left[a],right[b]
                    if bool(x[3])!=bool(y[3]):
                        reasons.append("fallback_became_usable" if x[3] else "fallback_became_unusable")
                    reasons.extend(label for i,label in ((2,"grouping_rule_changed"),(0,"grouping_name_changed"),
                                                          (1,"grouping_postcode_changed")) if x[i]!=y[i])
                elif left[a]!=right[b]:
                    reasons.append("anchor_absent" if left[a][0] not in new[b] else "new_higher_ranked_anchor")
                if not same:
                    reasons.append("membership_changed")
            reason=next(iter(reasons),"unchanged")
            change=("added" if not a else "absent" if not b else "split_candidate" if len(edges[a])>1 else
                    "consolidation_candidate" if len(reverse[b])>1 else "rekey_candidate" if a!=b else
                    "unchanged_key" if same else "membership_changed")
            witness=shared[0] if shared else None
            cid=key("ic2",before,build,kind,a,b,witness,None)
            w.add("identity_changes",identity_change_id=cid,previous_build_id=before,build_id=build,entity_kind=kind,
                  previous_entity_id=a,entity_id=b,change_kind=change,evidence_source_record_id=witness,
                  interpretation_status="structural_only",change_reason=reason,scope_comparison=scope)
            if reason!="unchanged":
                details[cid]=dict(reasons=reasons,previous_members=old.get(a,[]),members=new.get(b,[]))
    return details


def signatures(p):
    # Native observation suffixes cannot serve as semantic fingerprints across editions.
    claims=[]
    for table,fields in {
        "source_name":"source_field,name_kind,ordinal,name_text",
        "source_identifier":"source_field,identifier_system,identifier_value,identifier_role",
        "source_attribute":"a.source_field,a.ordinal,a.value_text,a.value_presence",
        "source_address":"source_field,address_role,ordinal,address_line_1,address_line_2,address_line_3,town,postcode,country_name,uprn,address_text",
    }.items():
        where = {
            "source_identifier": "where claim_basis='source_asserted'",
            "source_attribute": f"""where a.attribute_key not in ('observation_date_issue','relationship_date_issue')
                and a.source_field not in
                    ('Date.Legal.Start','Date.Legal.End','Date.Operational.Start','Date.Operational.End')
                and not (a.attribute_key in ('operator','commissioner') and exists(
                    select 1 from {p}source_attribute slot where slot.source_observation_id=a.source_observation_id
                    and slot.source_field=a.source_field and slot.attribute_key='provider_field'
                    and slot.value_text is not distinct from a.value_text
                    and slot.value_presence=a.value_presence))""",
        }.get(table, "")
        claims.append(f"""select source_observation_id,to_json(row('{table}',{fields})) as value from {p}{table} a {where}""")
    native=f"""with sets as (select source_observation_id,list(value order by value) facts
        from ({" union all ".join(claims)}) group by 1)
        select source_record_id,'native_fact_changed','source_record',to_json(row(native_class_code,native_class_label,native_status,
             case when e.source_product_id not like 'ord/%' then
               to_json(row(legal_start_date,legal_end_date,operational_start_date,operational_end_date)) end,
             registration_start_date,registration_end_date,source_updated_date,facts))
        from {p}source_observation join {p}source_edition e using(source_edition_id)
        left join sets using(source_observation_id)"""
    claims = ["("+native+")"]
    claims.extend([
        f"""select source_record_id,'classification_changed','source_record',to_json(row(record_kind,service_category,service_category_rule)) from {p}source_observation""",
        f"""select source_record_id,'provenance_changed','source_record',to_json(row(source_edition_id,source_locator,occurrence_count))
              from {p}source_observation""",
        f"""select source_record_id,'lookup_changed','geography',to_json(row(source_field,ordinal,postcode,postcode_lookup_outcome,
              postcode_lookup_source_edition_id,postcode_lookup_rule)) from {p}source_address join {p}source_observation using(source_observation_id)""",
        f"""select l.source_record_id,'lookup_changed','geography',to_json(row(l.geography_basis,
              l.entity_id,e.entity_type,e.code_system,e.code,e.display_name,l.derivation_rule,
              r.assertion_comparison_key,a.source_field,a.ordinal))
              from {p}entity_location l join {p}search_entity e using(entity_id)
              left join {p}source_relationship r using(assertion_id)
              left join {p}source_address a using(source_address_id)
              where l.association_type='geography'""",
        f"""select assertion_comparison_key,'native_fact_changed','assertion',to_json(row(subject_record_id,target_record_id,
              r.source_field,native_relation_code,native_relation_label,native_status,target_role_code,target_role_instance_id,
              coalesce(a.value_text,to_json(row(legal_start_date,legal_end_date,operational_start_date,operational_end_date))::varchar)))
              from {p}source_relationship r left join {p}source_attribute a on a.source_observation_id=r.subject_observation_id
                and a.source_field=r.source_locator||'.Date' and a.attribute_key='native_relationship_intervals'""",
        f"""select k('fs1',e.source_product_id,o.source_record_id,a.source_field),'provider_text_changed','assertion_field',
              to_json(row(a.value_text,a.value_presence)) from {p}source_attribute a
              join {p}source_observation o using(source_observation_id) join {p}source_edition e using(source_edition_id)
              where a.attribute_key='provider_field'""",
        f"""select assertion_comparison_key,'eligibility_changed','assertion',to_json(row(association_state,eligibility_basis,freshness_state,
              derivation_rule)) from {p}entity_location join {p}source_relationship using(assertion_id)""",
        f"""select organisation_id,'membership_changed','organisation',to_json(row(member_set_fingerprint))
             from {p}organisation""",
        f"""select location_group_id,'membership_changed','location_group',to_json(row(member_set_fingerprint))
             from {p}location_group""",
        f"""select source_record_id,'membership_changed','mapping',to_json(row(location_group_id,unit_anchor_record_id,mapping_kind,mapping_basis))
             from {p}location_record""",
        f"""select location_group_id,'rule_changed','location_group',to_json(row(grouping_method_version,source_preference_version))
             from {p}location_group""",
    ])
    return "select id,reason,typ,sha256(to_json(list(distinct value order by value))) sig from ("+" union all ".join(claims)+") as facts(id,reason,typ,value) group by 1,2,3"


def scope_inputs(p):
    return f"""with values_ as (
        select location_group_id,to_json(row(source_record_id,mapping_kind)) sig from {p}location_record
        union all select l.location_group_id,to_json(row(l.entity_id,l.source_record_id,l.relation_kind,l.extent,
            r.assertion_comparison_key,r.native_relation_code,r.native_status,r.legal_start_date,r.legal_end_date,
            r.operational_start_date,r.operational_end_date,l.current_eligible,l.derivation_rule))
            from {p}entity_location l left join {p}source_relationship r using(assertion_id)
            where l.current_eligible and l.association_type='organisation_assertion'
    )
    select location_group_id,k('sc1','scope-input-1',to_json(list(distinct sig order by sig))::varchar) fingerprint
    from values_ group by location_group_id"""


def semantic_delta(db,previous):
    term = previous/"reference_term.parquet"
    result={}
    if term.is_file():
        db.execute(f"create view old_reference_term as select * from read_parquet({literal(term)})")
        result["match-input-1"] = db.execute("""with a as (select distinct match_input_fingerprint as key
            from old_reference_term where current_eligible), b as (select distinct match_input_fingerprint as key
            from reference_term where current_eligible)
            select count(*) filter(where a.key is null) gained,count(*) filter(where b.key is null) lost
            from a full join b using(key)""").fetchall()[0]
    result["scope-input-1"] = db.execute(f"""with a as ({scope_inputs('old_')}),b as ({scope_inputs('')})
        select count(*) filter(where a.fingerprint is distinct from b.fingerprint) from a full join b using(location_group_id)""").fetchall()[0][0]
    return result


def compare(db,build,previous=None,v1=None):
    report=dict(schema_version="1.0.0",comparison_kind="first_v2",identity_change_details={},
                v1_migration=migration(db,v1),
                semantic_input_profiles={"match-input-1":"current_eligible_only",
                                         "historical_reuse":"compare_selected_terms_or_full_build"})
    report["native_instance_conflicts"]=[k for k, in db.execute(
        "select assertion_comparison_key from incompatible_instances order by 1").fetchall()]
    def conflict_details(keys, old=None):
        details = {}
        snapshots = [("current", "", build)]
        if old:
            snapshots.append(("previous", "old_", old))
        for marker in keys:
            # Older producers included the subject in the comparison key.
            # Compare the publisher-qualified native ID across that boundary.
            instances = set()
            for _, prefix, _ in snapshots:
                instances.update(db.execute(f"""select e.publisher,r.native_relationship_id
                    from {prefix}source_relationship r join {prefix}source_edition e using(source_edition_id)
                    where r.assertion_comparison_key={literal(marker)} and r.native_relationship_id is not null""").fetchall())
            same_instance = " or ".join(f"(e.publisher={literal(p)} and r.native_relationship_id={literal(n)})"
                                       for p, n in sorted(instances)) or "false"
            details[marker] = {}
            for label, prefix, bid in snapshots:
                details[marker][label] = [dict(row, build_id=bid) for row in rows(db,f"""select r.assertion_id,
                    r.subject_record_id,r.target_record_id,r.native_relation_code,r.target_role_code,r.assertion_state
                    from {prefix}source_relationship r join {prefix}source_edition e using(source_edition_id)
                    where r.assertion_comparison_key={literal(marker)} or ({same_instance}) order by r.assertion_id""")]
        return details
    report["native_instance_conflict_details"] = conflict_details(report["native_instance_conflicts"])
    if previous is None:
        return report
    if not (previous/"manifest.json").is_file():
        report.update(comparison_kind="incompatible_baseline",unavailable_reason="Previous manifest is unavailable")
        return report
    m=json.loads((previous/"manifest.json").read_text(encoding="utf-8"))
    if m.get("contract_sha256")!=fingerprint():
        report["comparison_kind"]="incompatible_baseline"
        report["unavailable_reason"]="Previous catalogue uses a different contract"
        return report
    for table in (*TABLES,"reference_term"):
        path=previous/(table+".parquet")
        if sha256_file(path)!=m["assets"][path.name]["sha256"]:
            raise PipelineError("Comparison baseline checksum mismatch")
        if table in TABLES:
            db.execute(f"create view old_{table} as select * from read_parquet({literal(path)})")
    old=m["build_id"]
    report.update(comparison_kind="adjacent_v2",previous_build_id=old)
    reused = [r[0] for r in db.execute("""select distinct a.assertion_comparison_key
        from source_relationship a join source_edition ae on ae.source_edition_id=a.source_edition_id
        join old_source_relationship b on b.native_relationship_id=a.native_relationship_id
        join old_source_edition be on be.source_edition_id=b.source_edition_id and be.publisher=ae.publisher
        where a.assertion_comparison_scheme='native-instance-1' and b.assertion_comparison_scheme='native-instance-1' and
        row(a.subject_record_id,a.target_record_id,a.native_relation_code,a.target_role_code) is distinct from
        row(b.subject_record_id,b.target_record_id,b.native_relation_code,b.target_role_code)""").fetchall()]
    report["native_instance_conflicts"] = sorted(set(report["native_instance_conflicts"]) | set(reused))
    report["native_instance_conflict_details"] = conflict_details(report["native_instance_conflicts"], old)
    w=Writer(db)
    report["identity_change_details"]=structural(db,w,old,build)
    report["semantic_inputs"]=semantic_delta(db,previous)
    for row in rows(db,f"""with a as ({signatures('old_')}),b as ({signatures('')}),
        domains as (select id,reason,typ,a.sig previous,b.sig as current,
            count(a.sig) over (partition by typ,id) > 0 was_present,
            count(b.sig) over (partition by typ,id) > 0 is_present
            from a full join b using(id,reason,typ))
        select id,reason,typ,previous,current,
            case when reason in ('membership_changed','provenance_changed','rule_changed') then reason
                 else 'attributes_changed' end kind
        from domains where was_present and is_present and previous is distinct from current
        union all
        select id,case when typ='assertion_field' then 'provider_text_changed'
                       when is_present then 'introduced' else 'absent' end as reason,
            typ,sha256(to_json(list(row(reason,previous) order by reason) filter(where previous is not null))),
            sha256(to_json(list(row(reason,current) order by reason) filter(where current is not null))),
            case when is_present then 'added' else 'absent' end kind
        from domains where not (was_present and is_present) group by id,typ,is_present"""):
        reason,change=row["reason"],row["kind"]
        w.add("entity_changes",entity_change_id=key("ec1",old,build,row["typ"],row["id"],change,reason),
              previous_build_id=old,build_id=build,record_type=row["typ"],record_id=row["id"],
              change_kind=change,previous_fingerprint=row["previous"],fingerprint=row["current"],
              change_reason=reason)
    w.flush()
    return report

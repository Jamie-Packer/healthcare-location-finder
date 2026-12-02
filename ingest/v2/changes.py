"""Structural and semantic diagnostics against a pinned immutable baseline."""

from collections import defaultdict
import csv
import io
import json
from pathlib import Path
import zipfile

from ingest.download import sha256_file
from .identity import canonical, checksum, key
from .schema import TABLES, fingerprint
from .storage import Writer, literal, rows


def migration(db,directory):
    if not directory:
        return {"status":"unavailable","reason":"No pinned version one bundle supplied"}
    archive=directory/"location-reference-bundle.zip"
    digest=sha256_file(archive)
    if (directory/(archive.name+".sha256")).read_text().split()[0].lower()!=digest:
        raise ValueError("Migration bundle checksum mismatch")
    current={(r["ns"],r["code"]):(r["gid"],r["rid"],r["anchor"]) for r in rows(db,"""select record_namespace ns,
             canonical_identifier code,location_group_id gid,source_record_id rid,unit_anchor_record_id anchor
             from location_record join source_record using(source_record_id)""")}
    links=set()
    with zipfile.ZipFile(archive) as z:
        m=json.loads(z.read("manifest.json"))
        if m["schema_version"]!="1.0.0":
            raise ValueError("Expected schema one migration baseline")
        mapped=[]
        with z.open("location.csv") as handle:
            for row in csv.DictReader(io.TextIOWrapper(handle,encoding="utf-8-sig")):
                claims=[(row[a],row[b]) for a,b in (("nhs_code_system","nhs_code"),("regulator_id_system","regulator_id"))
                        if row[a] and row[b]]
                destinations=sorted({current[c][0] for c in claims if c in current})
                mapped.append(dict(previous=row["location_id"],groups=destinations,
                                   status="mapped" if len(destinations)==1 else "ambiguous" if destinations else "unmapped"))
                if row["source"]=="ods+cqc":
                    links.add((row["nhs_code"],row["regulator_id"]))
    new={(r["ods"],r["cqc"]) for r in rows(db,"""select a.canonical_identifier ods,b.canonical_identifier cqc
         from resolution_decision d join source_record l on l.source_record_id=d.left_record_id
         join source_record r on r.source_record_id=d.right_record_id
         join source_record a on a.source_record_id in (d.left_record_id,d.right_record_id) and a.record_namespace='ods'
         join source_record b on b.source_record_id in (d.left_record_id,d.right_record_id) and b.record_namespace='cqc_location'
         where decision_kind='location_identity_link' and decision_outcome='accepted'""")}
    return dict(status="compared",build_id=m["build_id"],contract_sha256=m["contract_sha256"],bundle_sha256=digest,
                cache_sha256=sha256_file(directory/"source-cache.zip"),locations=mapped,
                direct_links=dict(previous=len(links),current=len(new),lost=sorted(links-new),gained=sorted(new-links),
                                  retained_examples=sorted(links & new)[:12]))


def membership(db, prefix, kind):
    table,pk=("location_record","location_group_id") if kind=="location_group" else ("organisation_record","organisation_id")
    return dict(db.execute(f"select {pk},list(source_record_id order by source_record_id) from {prefix}{table} group by 1").fetchall())


def structural(db,w,before,build):
    details={}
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


def signatures(db,p):
    # Native observation suffixes cannot serve as semantic fingerprints across editions.
    claims=[]
    for table,fields in {
        "source_name":"source_field,name_kind,ordinal,name_text",
        "source_identifier":"source_field,identifier_system,identifier_value,identifier_role",
        "source_attribute":"source_field,ordinal,value_text,value_presence",
        "source_address":"source_field,address_role,ordinal,address_line_1,address_line_2,address_line_3,town,postcode,country_name,uprn,address_text",
    }.items():
        claims.append(f"""select o.source_record_id id,'native_fact_changed' reason,'source_record' typ,
                to_json(row('{table}',{fields})) value from {p}{table} n join {p}source_observation o using(source_observation_id)""")
    claims.extend([
        f"""select source_record_id,'native_fact_changed','source_record',to_json(row(native_class_code,native_class_label,native_status,
             legal_start_date,legal_end_date,operational_start_date,operational_end_date,registration_start_date,registration_end_date,source_updated_date)) from {p}source_observation""",
        f"""select source_record_id,'classification_changed','source_record',to_json(row(record_kind,service_category,service_category_rule)) from {p}source_observation""",
        f"""select source_record_id,'provenance_changed','source_record',to_json(row(source_edition_id,source_locator,occurrence_count))
              from {p}source_observation""",
        f"""select source_record_id,'lookup_changed','geography',to_json(row(source_field,ordinal,postcode,postcode_lookup_outcome,
              postcode_lookup_source_edition_id,postcode_lookup_rule)) from {p}source_address join {p}source_observation using(source_observation_id)""",
        f"""select assertion_comparison_key,'native_fact_changed','assertion',to_json(row(subject_record_id,target_record_id,
              source_field,native_relation_code,native_relation_label,native_status,target_role_code,target_role_instance_id,
              legal_start_date,legal_end_date,operational_start_date,operational_end_date)) from {p}source_relationship""",
        f"""select source_field_key,'provider_text_changed','assertion_field',to_json(row(target_record_id))
              from {p}source_relationship where source_field_key is not null""",
        f"""select assertion_comparison_key,'eligibility_changed','assertion',to_json(row(association_state,eligibility_basis,freshness_state,
              derivation_rule)) from {p}entity_location join {p}source_relationship using(assertion_id)""",
    ])
    return "select id,reason,typ,sha256(to_json(list(distinct value order by value))) sig from ("+" union all ".join(claims)+") group by 1,2,3"


def compare(db,build,previous=None,v1=None):
    report=dict(schema_version="1.0.0",comparison_kind="first_v2",identity_change_details={},
                v1_migration=migration(db,v1))
    if previous is None:
        return report
    m=json.loads((previous/"manifest.json").read_text(encoding="utf-8"))
    if m.get("contract_sha256")!=fingerprint():
        report["comparison_kind"]="incompatible_baseline"
        return report
    for table in TABLES:
        path=previous/(table+".parquet")
        if sha256_file(path)!=m["assets"][path.name]["sha256"]:
            raise ValueError("Comparison baseline checksum mismatch")
        db.execute(f"create view old_{table} as select * from read_parquet({literal(path)})")
    old=m["build_id"]
    report.update(comparison_kind="adjacent_v2",previous_build_id=old)
    w=Writer(db)
    report["identity_change_details"]=structural(db,w,old,build)
    for row in rows(db,f"""with a as ({signatures(db,'old_')}),b as ({signatures(db,'')})
        select id,reason,typ,a.sig previous,b.sig current from a full join b using(id,reason,typ)
        where a.sig is distinct from b.sig"""):
        reason=row["reason"]
        change="added" if not row["previous"] else "absent" if not row["current"] else (
            "provenance_changed" if reason=="provenance_changed" else "attributes_changed")
        w.add("entity_changes",entity_change_id=key("ec1",old,build,row["typ"],row["id"],change,reason),
              previous_build_id=old,build_id=build,record_type=row["typ"],record_id=row["id"],
              change_kind=change,previous_fingerprint=row["previous"],fingerprint=row["current"],change_reason=reason)
    w.flush()
    return report

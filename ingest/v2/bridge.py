"""Bounded optional Welsh organisation lookups with a per-code success ledger."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from collections import Counter
import json
import os
from pathlib import Path
import re
from threading import Lock, local
import time
from zoneinfo import ZoneInfo

import requests
from .errors import PipelineError
from .identity import canonical, checksum, key, calendar
from .products import read_product, read_projection
from .facts import observation_state

VERSION = "ord-public-fields-2"
PRODUCT = "ord/organisation"
AGE_DAYS = 28
OUTCOMES = ("success_nonempty","success_empty","failed","not_attempted")
ODS_ROOT = "2.16.840.1.113883.2.1.3.2.4.18.48"
PREMISE_FIELDS = ("AddrLn1","AddrLn2","AddrLn3","Town","PostCode","Country","UPRN")
BASE = "https://directory.spineservices.nhs.uk/ORD/2-0-0/organisations/"
CODES = re.compile("[A-Z0-9]{2,12}")
RELATIONSHIPS = {
    "RE2": ("IS A SUB-DIVISION OF", "subdivision_of"),
    "RE3": ("IS DIRECTED BY", "directed_by"),
    "RE4": ("IS COMMISSIONED BY", "commissioner_of_source_record"),
    "RE5": ("IS LOCATED IN THE GEOGRAPHY OF", "geography_of_source_record"),
    "RE6": ("IS OPERATED BY", "operator_of_source_record"),
}


def utc():
    return datetime.now(timezone.utc).isoformat()


def universe(root, projection=None, evaluation=None):
    evaluation = evaluation or datetime.now(timezone.utc).date()
    records = read_projection(projection,"ods/wlhbsite") if projection else read_product(root,"ods/wlhbsite")
    codes = set()
    for _, row in records:
        code = row["code"].strip().upper()
        state, _, _ = observation_state("ods/wlhbsite", row, "independent_record", evaluation)
        if CODES.fullmatch(code) and state == "active":
            codes.add(code)
    return sorted(codes)


def project(payload, code):
    org = payload["Organisation"]
    if str(org["OrgId"]["extension"]).upper()!=code or org["OrgId"].get("root",ODS_ROOT)!=ODS_ROOT:
        raise PipelineError("Unexpected record identity")
    def intervals(items):
        return sorted([[str(i["Type"]),i.get("Start"),i.get("End")] for i in items],key=canonical)
    rels=[]
    for rel in org.get("Rels",{}).get("Rel",[]):
        target=rel["Target"]
        orgid=str(target["OrgId"]["extension"]).upper()
        if not CODES.fullmatch(orgid) or target["OrgId"].get("root",ODS_ROOT)!=ODS_ROOT:
            raise PipelineError("Invalid target")
        role=target.get("PrimaryRoleId",{})
        rels.append(dict(code=rel["id"],instance=str(rel["uniqueRelId"]) if "uniqueRelId" in rel else None,
                         status=rel.get("Status"),target=orgid,target_role=role.get("id"),
                         role_instance=str(role["uniqueRoleId"]) if "uniqueRoleId" in role else None,
                         dates=intervals(rel.get("Date",[]))))
    # NHS organisation and service-premises names are useful lookup facts.
    # Free text, contact details and addresses of unverified provider offices
    # are outside the bridge projection.
    loc = org.get("GeoLoc",{}).get("Location",{})
    klass = org.get("orgRecordClass")
    premises = {field:str(loc[field]) for field in PREMISE_FIELDS
                if klass=="RC2" and loc.get(field) not in (None,"")}
    return dict(code=code,name=org.get("Name"),status=org.get("Status"), record_class=klass,
                updated=org.get("LastChangeDate"),dates=intervals(org.get("Date",[])),
                roles=sorted([[str(r["id"]),str(r["uniqueRoleId"]) if "uniqueRoleId" in r else None,
                               r.get("primaryRole"),r.get("Status"),intervals(r.get("Date",[]))]
                              for r in org.get("Roles",{}).get("Role",[])],key=canonical),
                premises=premises,
                relationships=sorted(rels,key=canonical))


def load(path, codes, run=None, branch=None, commit=None):
    artifact=json.loads(path.read_text(encoding="utf-8"))
    meta=artifact["manifest"]
    entries=artifact["entries"]
    if (meta["version"]!=VERSION or meta["age_days"] != AGE_DAYS or
            meta["entries_sha256"]!=checksum(entries) or (run and str(meta["run"])!=str(run)) or
            (branch and meta["branch"]!=branch) or (commit and meta["commit"]!=commit)):
        raise PipelineError("Incompatible lookup artifact")
    eligible = meta.get("eligible_codes")
    if eligible is not None and (
        eligible != sorted(set(eligible)) or meta["universe"] != checksum(eligible) or
        any(not CODES.fullmatch(code) for code in eligible) or not set(eligible) <= entries.keys()
    ):
        raise PipelineError("Invalid eligible lookup universe")
    for code,r in entries.items():
        successful = r["last_success_at"]
        if (r.keys()!=blank().keys() or not CODES.fullmatch(code) or r["lookup_outcome"] not in OUTCOMES
                or r["response_sha256"]!=(checksum(r["facts"]) if successful else None)):
            raise PipelineError("Invalid lookup entry")
        if r["facts"] is not None:
            if not successful or r["facts"]["code"]!=code:
                raise PipelineError("Invalid lookup owner")
            check_projection(r["facts"])
        attempt = instant(r["last_attempt_at"]) if r["last_attempt_at"] else None
        success = instant(successful) if successful else None
        outcome = r["lookup_outcome"]
        # Pinned pre-cutover verification artifacts omit eligible_codes and
        # reset skipped outcomes but still keep their clocks. Normalise only
        # this known shape, then enforce the same outcome/time invariants.
        if eligible is None and outcome == "not_attempted" and attempt is not None:
            if attempt == success:
                outcome = "success_nonempty" if r["facts"] is not None else "success_empty"
            else:
                outcome = "failed"
                r["failure_reason"] = "previous_failure_reason_unavailable"
            r["lookup_outcome"] = outcome
        if ((success is not None and (attempt is None or success > attempt)) or
                (outcome == "not_attempted") != (attempt is None) or
                (outcome == "failed") != bool(r["failure_reason"]) or
                (outcome.startswith("success") and (success is None or attempt != success or
                 (outcome == "success_nonempty") != (r["facts"] is not None)))):
            raise PipelineError("Invalid lookup outcome or timestamps")
    if eligible is not None and set(entries) != set(scoped_entries(eligible, entries)):
        raise PipelineError("Unexpected lookup entry")
    instant(meta["checked_at"])
    return scoped_entries(codes, entries)


def check_projection(facts):
    def nullable_text(value):
        return value is None or isinstance(value,str)

    def intervals(values):
        return isinstance(values,list) and all(isinstance(v,list) and len(v)==3 and all(map(nullable_text,v))
                                               for v in values)

    if (facts.keys()!=set("code name status record_class updated dates roles premises relationships".split())
            or any(not nullable_text(facts[f]) for f in ("code","name","status","record_class","updated"))
            or not intervals(facts["dates"])
            or not set(facts["premises"])<=set(PREMISE_FIELDS)
            or (facts["premises"] and facts["record_class"]!="RC2")
            or any(not nullable_text(v) for v in facts["premises"].values())):
        raise PipelineError("Unrecognised source fields in lookup projection")
    for role in facts["roles"]:
        if len(role)!=5 or not all(nullable_text(role[i]) for i in (0,1,3)) or (
            role[2] is not None and type(role[2]) is not bool) or not intervals(role[4]):
            raise PipelineError("Unrecognised role in lookup projection")
    for rel in facts["relationships"]:
        scalar = set("code instance status target target_role role_instance".split())
        if (rel.keys()!=scalar|{"dates"} or not all(nullable_text(rel[k]) for k in scalar)
                or not CODES.fullmatch(rel["target"]) or not intervals(rel["dates"])):
            raise PipelineError("Unrecognised relationship in lookup projection")


def blank():
    return dict(lookup_outcome="not_attempted",facts=None,response_sha256=None,
                last_attempt_at=None,last_success_at=None,failure_reason=None)


def instant(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset()!=timezone.utc.utcoffset(None):
        raise PipelineError("Expected a UTC acquisition timestamp")
    return stamp


def scoped_entries(codes, prior):
    eligible = set(codes)
    targets = {rel["target"] for code in eligible
               for rel in (prior.get(code, {}).get("facts") or {}).get("relationships", [])}
    return {code: dict(prior.get(code, blank())) for code in sorted(eligible | targets)}


def sweep(codes, prior, fetch, budget=600, now=utc, clock=time.monotonic):
    codes = set(codes)
    entries = scoped_entries(codes, prior)
    def order(c):
        r=entries[c]
        return (r["last_attempt_at"] or "",r["last_success_at"] or "",c)
    pending=sorted(entries,key=order)
    deadline=clock()+budget
    with ThreadPoolExecutor(max_workers=2) as pool:
        while pending and clock()<deadline:
            batch=pending[:2]
            del pending[:2]
            for code,result in zip(batch,pool.map(lambda code: fetch(code,deadline),batch)):
                if result is None:
                    continue
                record=entries[code]
                record["last_attempt_at"]=now()
                facts,error=result
                if error:
                    record.update(lookup_outcome="failed",failure_reason=error)
                else:
                    record.update(facts=facts,response_sha256=checksum(facts),last_success_at=record["last_attempt_at"],
                                  failure_reason=None,
                                  lookup_outcome="success_nonempty" if facts else "success_empty")
                    if code in codes:
                        new={r["target"] for r in (facts or {}).get("relationships",[])}-entries.keys()
                        entries.update({c:blank() for c in new})
                        pending=sorted(pending+list(new),key=order)
    return scoped_entries(codes, entries)


def fetcher():
    lock=Lock()
    last=[0.]
    threads=local()
    def fetch(code, deadline):
        if not hasattr(threads,"session"):
            threads.session=requests.Session()
        attempted = False
        for attempt in range(3):
            with lock:
                delay=max(0.,last[0]+0.25-time.monotonic())
                if time.monotonic()+delay>=deadline:
                    return (None,"budget_exhausted") if attempted else None
                time.sleep(delay)
                last[0]=time.monotonic()
            attempted = True
            try:
                timeout=max(.01,min(15, (deadline-time.monotonic())/2))
                response=threads.session.get(BASE+code,headers={"Accept":"application/json"},timeout=(timeout,timeout))
                response.raise_for_status()
                if response.status_code==204:
                    return None,None
                facts = project(response.json(),code)
                check_projection(facts)
                return facts,None
            except Exception as exc:
                transient=isinstance(exc,(requests.Timeout,requests.ConnectionError)) or (
                    isinstance(exc,requests.HTTPError) and exc.response is not None and (exc.response.status_code==429 or exc.response.status_code>=500))
                if not transient or attempt==2:
                    return None,type(exc).__name__
                if time.monotonic()+2**attempt>=deadline:
                    return None,type(exc).__name__
                time.sleep(2**attempt)
    return fetch


def ledger(codes, entries, evaluation):
    requests_=[]
    for code in sorted(set(codes)|set(entries)):
        r=entries.get(code,blank())
        age=(evaluation-date.fromisoformat(r["last_success_at"][:10])).days if r["last_success_at"] else None
        if age is not None and age<0:
            raise PipelineError("Lookup success is later than the evaluation day")
        fresh=("unknown" if age is None else "stale" if age>AGE_DAYS else
               "fresh" if age==0 and r["lookup_outcome"].startswith("success") else "cached_usable")
        facts=r["facts"]
        requests_.append(dict(product_id=PRODUCT,record_namespace="ods",canonical_identifier=code,
            lookup_outcome=r["lookup_outcome"],response_sha256=r["response_sha256"],
            source_edition_id=key("se1",PRODUCT+"/"+code,VERSION,r["response_sha256"]) if facts else None,
            last_attempt_at=r["last_attempt_at"],last_success_at=r["last_success_at"],
            cache_used=facts is not None and fresh!="fresh",cache_age_days=age,freshness_state=fresh,
            failure_reason=r["failure_reason"]))
    return {"schema_version":"1.0.0","projection_version":VERSION,"age_days":AGE_DAYS,
            "universe_sha256":checksum(sorted(codes)),"totals":dict(sorted(Counter(r["lookup_outcome"] for r in requests_).items())),
            "requests":requests_}


def applicable_intervals(intervals, day):
    """Select one typed interval per family. A parsed interval outranks an unparseable sibling."""
    selected = {}
    issues = {}
    for family in ("Legal", "Operational"):
        candidates = []
        any_invalid = False
        for typ, raw_start, raw_end in intervals:
            if typ != family or not (raw_start or raw_end):
                continue
            start, end = calendar(raw_start), calendar(raw_end)
            invalid = ((raw_start and start is None) or (raw_end and end is None) or
                       (start is not None and end is not None and start > end))
            if invalid:
                any_invalid = True
                rank = (3, 0, 0)
            elif end is not None and end <= day:
                rank = (2, -end.toordinal(), 0)
            elif start is not None and start > day:
                rank = (1, start.toordinal(), 0)
            else:
                rank = (0, -start.toordinal() if start else 0, -end.toordinal() if end else -date.max.toordinal())
            candidates.append((rank, canonical([raw_start, raw_end]), raw_start, raw_end))
        if candidates:
            rank, _, raw_start, raw_end = min(candidates)
            key = family.lower()
            selected[key+"_start"] = raw_start
            selected[key+"_end"] = raw_end
            if rank[0] == 3:
                issues[key] = "invalid_applicable_interval"
            elif any_invalid:
                issues[key] = "unselected_invalid_interval"
    governing = "operational" if "operational_start" in selected else "legal"
    return selected, issues.get(governing)


def include(facts, requests_, entries):
    for request in requests_["requests"]:
        code=request["canonical_identifier"]
        record=entries.get(code,{}).get("facts")
        if not record:
            continue
        product=PRODUCT+"/"+code
        eid=request["source_edition_id"]
        facts.w.add("source_edition",source_edition_id=eid,source_product_id=product,
                    projection_version=VERSION,publisher="NHS England",source_format="json",
                    content_sha256=request["response_sha256"],source_url=BASE+code)
        rid=facts.record("ods",code)
        facts.product, facts.edition, facts.locator=product,eid,"Organisation"
        facts.observations.clear()
        roles=record["roles"]
        row=dict(code=code,name=record["name"],status=record["status"],record_class=record.get("record_class"),
                 role=next((r[0] for r in roles if r[2]),None),updated=record["updated"],
                 native_roles=roles)
        row.update({key:value for field,key in (("AddrLn1","address_1"),("AddrLn2","address_2"),("AddrLn3","address_3"),
                   ("Town","town"),("PostCode","postcode"),("Country","country_name"),("UPRN","uprn"))
                   if (value:=record["premises"].get(field)) is not None})
        dates, issue = applicable_intervals(record["dates"], facts.evaluation)
        row.update(dates)
        kind={"RC1":"organisation","RC2":"site"}.get(record["record_class"],"unknown")
        attributes = []
        if record["dates"]:
            attributes.append(("Date", "native_date_intervals", 0, "reference", canonical(record["dates"])))
        for index, relationship in enumerate(record["relationships"]):
            if relationship["dates"]:
                path = f"Rels.Rel[{index}].Date"
                attributes.append((path, "native_relationship_intervals", 0, "reference",
                                   canonical(relationship["dates"])))
        oid=facts.observe(rid,"ods",row,"code",kind,retained_attributes=attributes, interval_issue=issue)
        exact = set()
        for index,r in enumerate(record["relationships"]):
            target=facts.record("area_ods" if r["code"]=="RE5" else "ods",r["target"])
            label, interpretation = RELATIONSHIPS.get(r["code"],(None,"other"))
            intervals, issue = applicable_intervals(r["dates"], facts.evaluation)
            dates = {name+"_date": calendar(value) for name, value in intervals.items()}
            native=r["instance"]
            field="Rels.Rel"
            scheme="native-instance-1" if native else "endpoint-field-bucket-1"
            parts=[native] if native else [target,r["code"],field]
            aid=key("as1",eid,rid,target,checksum(r))
            if aid in exact:
                continue
            exact.add(aid)
            if issue:
                path = f"Rels.Rel[{index}].Date"
                facts.w.add("source_attribute", source_attribute_id=key("st1",oid,path,"1"),
                    source_observation_id=oid, source_field=path, attribute_key="relationship_date_issue",
                    ordinal=1, value_type="text", value_text=issue, value_presence="value")
            facts.w.add("source_relationship",assertion_id=aid,
                source_edition_id=eid,subject_record_id=rid,subject_observation_id=oid,target_record_id=target,
                native_relationship_id=native,assertion_comparison_scheme=scheme,
                assertion_comparison_key=key("ac1",scheme,PRODUCT,*parts) if native else key("ac1",scheme,PRODUCT,rid,*parts),source_field=field,
                native_relation_code=r["code"],native_relation_label=label,native_status=r["status"],assertion_state={
                    "ACTIVE":"active","INACTIVE":"inactive"}.get((r["status"] or "").upper(),"unknown"),
                state_basis="explicit" if r["status"] else "not_supplied",target_role_code=r["target_role"],
                target_role_instance_id=r["role_instance"],source_locator=f"Rels.Rel[{index}]",
                interpretation_kind=interpretation,interpretation_rule="ord-rel-1",**dates)


def require_window(now):
    local = now.astimezone(ZoneInfo("Europe/London"))
    if local.weekday()>4 or not 8<=local.hour<18:
        raise PipelineError("Run the lookup within the weekday 08:00–18:00 UK service window")


def outcome_totals(entries):
    return dict(sorted(Counter(r["lookup_outcome"] for r in entries.values()).items()))


def write_artifact(path,codes,entries,branch=None):
    codes = sorted(set(codes))
    entries = scoped_entries(codes, entries)
    meta=dict(version=VERSION,eligible_codes=codes,universe=checksum(codes),entries_sha256=checksum(entries),checked_at=utc(),
              age_days=AGE_DAYS,run=os.getenv("GITHUB_RUN_ID"),branch=branch or os.getenv("GITHUB_REF_NAME"),
              commit=os.getenv("GITHUB_SHA"))
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(canonical(dict(manifest=meta,entries=entries)),encoding="utf-8")


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("raw",type=Path)
    parser.add_argument("output",type=Path)
    parser.add_argument("--prior",type=Path)
    parser.add_argument("--budget",type=int,default=600)
    args=parser.parse_args()
    now=datetime.now(timezone.utc)
    require_window(now)
    if not 1 <= args.budget <= 600:
        parser.error("Budget must be from 1 to 600 seconds")
    codes=universe(args.raw)
    prior=load(args.prior,codes) if args.prior else {}
    entries=sweep(codes,prior,fetcher(),args.budget)
    write_artifact(args.output,codes,entries)
    print("Lookup outcomes",outcome_totals(entries))


if __name__=="__main__":
    main()

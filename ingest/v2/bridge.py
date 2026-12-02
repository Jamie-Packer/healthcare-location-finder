"""Bounded optional Welsh organisation lookups with a per-code success ledger."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from threading import Lock
import time

import requests
from .identity import canonical, checksum, key, calendar
from .products import read_product

VERSION = "ord-public-fields-1"
PRODUCT = "ord/organisation"
BASE = "https://directory.spineservices.nhs.uk/ORD/2-0-0/organisations/"
CODES = re.compile("[A-Z0-9]{2,12}")


def utc():
    return datetime.now(timezone.utc).isoformat()


def universe(root):
    return sorted({r["code"].strip().upper() for _,r in read_product(root,"ods/wlhbsite")
                  if not r.get("legal_end") and CODES.fullmatch(r["code"].strip().upper())})


def project(payload, code):
    org = payload["Organisation"]
    if str(org["OrgId"]["extension"]).upper()!=code:
        raise ValueError("Unexpected record identity")
    def intervals(items):
        return sorted([[str(i["Type"]),i.get("Start"),i.get("End")] for i in items],key=canonical)
    rels=[]
    for rel in org.get("Rels",{}).get("Rel",[]):
        target=rel["Target"]
        orgid=str(target["OrgId"]["extension"]).upper()
        if not CODES.fullmatch(orgid):
            raise ValueError("Invalid target")
        role=target.get("PrimaryRoleId",{})
        rels.append(dict(code=rel["id"],instance=str(rel["uniqueRelId"]) if "uniqueRelId" in rel else None,
                         status=rel.get("Status"),target=orgid,target_role=role.get("id"),
                         role_instance=str(role["uniqueRoleId"]) if "uniqueRoleId" in role else None,
                         dates=intervals(rel.get("Date",[]))))
    return dict(code=code,name=org.get("Name"),status=org.get("Status"),
                updated=org.get("LastChangeDate"),dates=intervals(org.get("Date",[])),
                roles=sorted([str(r["id"]) for r in org.get("Roles",{}).get("Role",[])]),
                relationships=sorted(rels,key=canonical))


def load(path, codes, run=None, branch=None, commit=None):
    artifact=json.loads(path.read_text(encoding="utf-8"))
    meta=artifact["manifest"]
    entries=artifact["entries"]
    if (meta["version"]!=VERSION or meta["universe"]!=checksum(sorted(codes)) or
            meta["entries_sha256"]!=checksum(entries) or (run and str(meta["run"])!=str(run)) or
            (branch and meta["branch"]!=branch) or (commit and meta["commit"]!=commit)):
        raise ValueError("Incompatible lookup artifact")
    for code,r in entries.items():
        if not CODES.fullmatch(code) or r["response_sha256"]!=(checksum(r["facts"]) if r["facts"] is not None else None):
            raise ValueError("Invalid lookup entry")
    return entries


def blank():
    return dict(lookup_outcome="not_attempted",facts=None,response_sha256=None,
                last_attempt_at=None,last_success_at=None,failure_reason=None)


def sweep(codes, prior, fetch, budget=600, now=utc, clock=time.monotonic):
    entries={c:dict(prior.get(c,blank())) for c in set(codes) | {
        rel["target"] for c in codes for rel in (prior.get(c,{}).get("facts") or {}).get("relationships",[])}}
    for r in entries.values():
        r.update(lookup_outcome="not_attempted",failure_reason=None)
    def order(c):
        r=entries[c]
        return (r["last_attempt_at"] or "",r["last_success_at"] or "",c)
    pending=sorted(entries,key=order)
    deadline=clock()+budget
    with ThreadPoolExecutor(max_workers=2) as pool:
        while pending and clock()<deadline:
            batch=pending[:2]
            del pending[:2]
            for code,result in zip(batch,pool.map(fetch,batch)):
                record=entries[code]
                record["last_attempt_at"]=now()
                facts,error=result
                if error:
                    record.update(lookup_outcome="failed",failure_reason=error)
                else:
                    record.update(facts=facts,response_sha256=checksum(facts),last_success_at=record["last_attempt_at"],
                                  lookup_outcome="success_nonempty" if facts else "success_empty")
                    if code in codes:
                        new={r["target"] for r in (facts or {}).get("relationships",[])}-entries.keys()
                        entries.update({c:blank() for c in new})
                        pending=sorted(pending+list(new),key=order)
    return entries


def fetcher():
    lock=Lock()
    last=[0.]
    def fetch(code):
        for attempt in range(3):
            with lock:
                time.sleep(max(0.,last[0]+0.25-time.monotonic()))
                last[0]=time.monotonic()
            try:
                response=requests.get(BASE+code,params={"_format":"json"},timeout=15)
                response.raise_for_status()
                return project(response.json(),code),None
            except (requests.RequestException,KeyError,TypeError,ValueError) as exc:
                transient=isinstance(exc,(requests.Timeout,requests.ConnectionError)) or (
                    isinstance(exc,requests.HTTPError) and (exc.response.status_code==429 or exc.response.status_code>=500))
                if not transient or attempt==2:
                    return None,type(exc).__name__
                time.sleep(2**attempt)
    return fetch


def ledger(codes, entries, evaluation):
    requests_=[]
    for code in sorted(set(codes)|set(entries)):
        r=entries.get(code,blank())
        age=(evaluation-date.fromisoformat(r["last_success_at"][:10])).days if r["last_success_at"] else None
        fresh=("unknown" if age is None else "stale" if age>28 else
               "fresh" if age==0 and r["lookup_outcome"].startswith("success") else "cached_usable")
        facts=r["facts"]
        requests_.append(dict(product_id=PRODUCT,record_namespace="ods",canonical_identifier=code,
            lookup_outcome=r["lookup_outcome"],response_sha256=r["response_sha256"],
            source_edition_id=key("se1",PRODUCT+"/"+code,VERSION,r["response_sha256"]) if facts else None,
            last_attempt_at=r["last_attempt_at"],last_success_at=r["last_success_at"],
            cache_used=facts is not None and fresh!="fresh",cache_age_days=age,freshness_state=fresh,
            failure_reason=r["failure_reason"]))
    return {"schema_version":"1.0.0","projection_version":VERSION,"universe_sha256":checksum(sorted(codes)),"requests":requests_}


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
        row=dict(code=code,name=record["name"],status=record["status"],role=" ".join(record["roles"]))
        for typ,start,end in record["dates"]:
            if typ=="Legal":
                row.update(legal_start=start,legal_end=end)
        oid=facts.observe(rid,"ods",row,"code","unknown")
        for index,r in enumerate(record["relationships"]):
            target=facts.record("ods",r["target"])
            dates={}
            for typ,start,end in r["dates"]:
                if typ in ("Legal","Operational"):
                    dates.update({typ.lower()+"_start_date":calendar(start),typ.lower()+"_end_date":calendar(end)})
            native=r["instance"]
            field="Rels.Rel"
            scheme="native-instance-1" if native else "endpoint-field-bucket-1"
            parts=[native] if native else [target,r["code"],field]
            facts.w.add("source_relationship",assertion_id=key("as1",eid,rid,target,checksum(r)),
                source_edition_id=eid,subject_record_id=rid,subject_observation_id=oid,target_record_id=target,
                native_relationship_id=native,assertion_comparison_scheme=scheme,
                assertion_comparison_key=key("ac1",scheme,PRODUCT,rid,*parts),source_field=field,
                native_relation_code=r["code"],native_status=r["status"],assertion_state={
                    "ACTIVE":"active","INACTIVE":"inactive"}.get((r["status"] or "").upper(),"unknown"),
                state_basis="explicit" if r["status"] else "not_supplied",target_role_code=r["target_role"],
                target_role_instance_id=r["role_instance"],source_locator=f"Rels.Rel[{index}]",
                interpretation_kind={"RE6":"operator_of_source_record","RE4":"commissioner_of_source_record",
                    "RE5":"directed_by","RE2":"subdivision_of"}.get(r["code"],"other"),interpretation_rule="ord-rel-1",**dates)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("raw",type=Path)
    parser.add_argument("output",type=Path)
    parser.add_argument("--prior",type=Path)
    args=parser.parse_args()
    now=datetime.now(timezone.utc)
    if now.weekday()>4 or not 8<=now.hour<17:
        raise SystemExit("Run in the weekday daytime service window")
    codes=universe(args.raw)
    prior=load(args.prior,codes) if args.prior else {}
    entries=sweep(codes,prior,fetcher())
    meta=dict(version=VERSION,universe=checksum(codes),entries_sha256=checksum(entries),checked_at=utc(),
              run=os.getenv("GITHUB_RUN_ID"),branch=os.getenv("GITHUB_REF_NAME"),commit=os.getenv("GITHUB_SHA"))
    args.output.write_text(canonical(dict(manifest=meta,entries=entries)),encoding="utf-8")


if __name__=="__main__":
    main()

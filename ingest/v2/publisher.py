"""Prepare a verified candidate without modifying a published release."""

import argparse
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from ingest.channel import build_id
from ingest.download import sha256_file
from ingest.geography import POSTCODE_POLICY
from .errors import PipelineError
from .changes import compare
from .identity import calendar, checksum
from .package import export, verify
from .projection import project
from .resolution import resolve
from .schema import RECIPES, fingerprint
from .serving import interfaces
from .stage import connect, stage
from .operations import degradation, maintained_review, enrichment_state
from .quality import evidence_metrics, check_regression
from .relational import validate_relations

ROOT=Path(__file__).resolve().parents[2]


def git(*args):
    return subprocess.check_output(["git","-C",str(ROOT),*args],text=True).strip()


def code_digest():
    paths=sorted({p for p in git("ls-files","--cached","--others","--exclude-standard","--",
              "ingest","dbt/seeds","dbt/reference","requirements.txt","requirements-build.txt").splitlines()
              if (ROOT/p).is_file()})
    return checksum([(p,sha256_file(ROOT/p)) for p in paths])


def metadata(work,build,now,enable_address,scope,ledger,checked=False):
    from .intake import freshness_policy, REQUIRED, registry_shape

    coverage=json.loads((work/"coverage.json").read_text())
    from .resolution import SITE_RULE, ORG_RULE
    from .eligibility import POLICY

    rules=dict(grouping="location-grouping-1",preference=SITE_RULE,organisation=ORG_RULE,
               org_name_address_enabled=enable_address,relationships=POLICY,native="fact-set-2",
               postcode_coverage=POSTCODE_POLICY)
    if scope == "full":
        for item in coverage:
            if item["state"] != "omitted":
                registry_shape(item["product"],item["rows"],item.get("raw_rows"))
    core = scope == "full" and REQUIRED <= {p["product"] for p in coverage if p["state"] != "omitted"}
    return dict(build_id=build,built_at=now.isoformat(),evaluation_date=now.date().isoformat(),
                commit=git("rev-parse","HEAD"),worktree_dirty=bool(git("status","--porcelain")),
                producing_run=os.getenv("GITHUB_RUN_ID"),producing_attempt=os.getenv("GITHUB_RUN_ATTEMPT"),
                code_fingerprint=code_digest(),rule_versions=rules,consumer_interface_versions=RECIPES,
                current_relationship_policy_version=rules["relationships"],sources=coverage,
                data_scope=scope,required_core_complete=core, acquisition_mode="checked" if checked else "pinned",
                optional_coverage_state="omitted" if any(r["state"]=="omitted" for r in coverage) else "included",
                enrichment_state=enrichment_state(ledger),
                freshness_policy=freshness_policy())


def preflight(manifest, ledger, previous, today, force):
    inputs = sorted([p["product"], p.get("sha256"), p.get("upstream_sha256"),
                     p["projection_version"], p["state"],p.get("published_date"),p.get("upstream_edition"),
                     p.get("failure_reason")] for p in manifest["sources"])
    lookups = [[r["canonical_identifier"],r["lookup_outcome"],r["response_sha256"],
               r["freshness_state"],r["cache_used"],r["failure_reason"]] for r in ledger["requests"]]
    value = checksum([fingerprint(), manifest["code_fingerprint"], manifest["rule_versions"], inputs, lookups,
                      manifest.get("ord_bridge_enabled"), manifest.get("acquisition_warnings", [])])
    manifest["preflight_fingerprint"] = value
    transition = previous.get("next_known_transition_at") if previous else None
    # Refresh the accepted success clock after at most two quiet weeks.
    prior_sources = {r["product"]: r for r in previous.get("sources", [])} if previous else {}
    renewal_due = any(
        row["state"] == "included" and row.get("last_success_at") and
        (not prior_sources.get(row["product"], {}).get("last_success_at") or
         (today - date.fromisoformat(prior_sources[row["product"]]["last_success_at"][:10])).days >= 14)
        for row in manifest["sources"]
    )
    return bool(previous and not force and not renewal_due and previous.get("preflight_fingerprint") == value
                and (not transition or today.isoformat() < transition))


def build(raw,out,fixtures=False,previous=None,v1=None,bridge=None,enable_address=False,now=None,
          *, projected=None, acquisitions=None, accepted=None, baseline=None, diagnostics=None, force=False,
          overrides=None, bridge_enabled=True, acquisition_warnings=()):
    now=now or datetime.now(timezone.utc)
    run=os.getenv("GITHUB_RUN_ID") if not fixtures else None
    build=build_id(git("rev-parse","HEAD"),run,os.getenv("GITHUB_RUN_ATTEMPT"),now)
    out=out.resolve()
    out.parent.mkdir(parents=True,exist_ok=True)
    if out.exists():
        raise PipelineError("Candidate output already exists. Choose a new directory.")
    with TemporaryDirectory(prefix="prepare-",dir=out.parent) as tmp:
        work=Path(tmp)
        db=connect(work/"stage.duckdb")
        try:
            stage(db,raw,work,now.date(),bridge,projected=projected,acquisitions=acquisitions)
            ledger=json.loads((work/"acquisition_status.json").read_text())
            m=metadata(work,build,now,enable_address,"fixture" if fixtures else "full",ledger,bool(acquisitions))
            m["ord_bridge_enabled"] = bridge_enabled
            m["acquisition_warnings"] = list(acquisition_warnings)
            m["maintained_review"] = maintained_review(db, now.date())
            m["degradation_reasons"] = degradation(m, ledger, bridge_enabled=bridge_enabled) + list(acquisition_warnings)
            m["source_change_acceptance"] = overrides or {}
            skip = preflight(m,ledger,accepted,now.date(),force or bool(overrides))
            m["next_known_transition_at"]=next_transition(db,ledger,now.date())
            review_date = m["maintained_review"]["oldest_checked_on"]
            if review_date:
                due = (date.fromisoformat(review_date) + timedelta(days=366)).isoformat()
                if due > now.date().isoformat():
                    m["next_known_transition_at"] = min(filter(None, (due, m["next_known_transition_at"])))
            if diagnostics:
                from .package import write_json
                write_json(diagnostics, {**m, "action":"skip" if skip else "build", "acquisition":ledger})
            if skip:
                return None
            resolve(db,enable_address)
            project(db,now.date(),ledger, m["sources"])
            interfaces(db,build)
            comparison_root = baseline() if baseline else previous
            diff=compare(db,build,comparison_root,v1)
            validate_relations(db)
            m["evidence_metrics"] = evidence_metrics(db)
            if diff["comparison_kind"] == "adjacent_v2":
                check_regression(m["evidence_metrics"], evidence_metrics(db, "old_"), overrides or {},
                                 {r["product"] for r in m["sources"] if r["state"] == "omitted"},
                                 optional_degraded=any(r["freshness_state"] == "stale" or not r["source_edition_id"]
                                                       for r in ledger["requests"]))
            if diff["comparison_kind"] == "incompatible_baseline" and (comparison_root/"manifest.json").is_file():
                m["previous_contract_sha256"] = json.loads((comparison_root/"manifest.json").read_text())["contract_sha256"]
            m["derived_state_fingerprint"]=db.execute("""select sha256(string_agg(to_json(row(entity_location_id,
                association_state,eligibility_basis,freshness_state,current_eligible))::varchar,chr(10)
                order by entity_location_id)) from entity_location""").fetchall()[0][0] or checksum([])
            export(db,work,work/"release",m,diff)
        finally:
            db.close()
        verify(work/"release")
        (work/"release").rename(out)
    return build


def next_transition(db,ledger,today):
    values=[date.fromisoformat(r["last_success_at"][:10])+timedelta(days=29) for r in ledger["requests"] if r["last_success_at"]]
    for table in ("source_relationship","source_observation"):
        fields = ["legal_start_date","legal_end_date","operational_start_date","operational_end_date"]
        if table == "source_observation":
            fields.extend(("registration_start_date","registration_end_date"))
        for k in fields:
            d=db.execute(f"select min({k}) from {table} where {k}>?",[today]).fetchall()[0][0]
            if d:
                values.append(d)
    for raw, in db.execute("""select value_text from source_attribute
            where attribute_key in ('native_date_intervals','native_relationship_intervals')""").fetchall():
        for _, start, end in json.loads(raw):
            values.extend(d for value in (start, end) if (d := calendar(value)))
    return min((d.isoformat() for d in values if d>today), default=None)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--fixtures",action="store_true")
    p.add_argument("--raw",type=Path)
    p.add_argument("--out",type=Path)
    p.add_argument("--previous",type=Path,help="Verified prior compatible release directory")
    p.add_argument("--v1",type=Path,help="Pinned v1 migration bundle and cache directory")
    p.add_argument("--bridge",type=Path)
    p.add_argument("--org-name-address",action="store_true",
                   help="Evaluate guarded name/address conformance using retained public office evidence")
    a=p.parse_args()
    raw=a.raw or ROOT/("dbt/fixtures" if a.fixtures else "data/raw")
    prefix = "fixture-v2-" if a.fixtures else "candidate-v2-"
    out=a.out or ROOT/"data/build"/(prefix + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"))
    print(build(raw,out,a.fixtures,a.previous,a.v1,a.bridge,a.org_name_address),out)


if __name__=="__main__":
    main()

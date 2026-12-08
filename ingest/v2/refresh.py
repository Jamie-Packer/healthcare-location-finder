"""Acquire and prepare the next release from public sources and a verified prior build."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from ingest.download import http_session, land_spec, sha256_file
from ingest.registry import SPECS
from . import bridge
from .github import GitHub
from .intake import acquire, cached_inputs, REGISTRY
from .errors import PipelineError, failure_detail
from .operations import summary, workflow_status
from .package import write_json
from .products import projection_path
from .publisher import build
from .release_io import ROOT, READ_ERRORS, bound_manifest, download, parse_pointer, repository, asset_url
from .schema import TABLES, VERSION, fingerprint


output_fields = workflow_status


def current(api, scratch):
    raw, sha = api.pointer()
    if raw is None:
        return None, sha, None, scratch/"previous"
    pointer = parse_pointer(raw, supported=False)
    root = scratch/"previous"
    root.mkdir()
    path = root/"manifest.json"
    tag = pointer["immutable_release_tag"]
    download(api.session,asset_url(api.repo,tag,path.name),path,max_bytes=2_000_000)
    if pointer["contract_sha256"] != fingerprint() or pointer["schema_version"] != VERSION:
        from ingest.channel import digest
        manifest = json.loads(path.read_bytes())
        if digest(path.read_bytes()) != pointer["manifest_sha256"] or any(
                manifest.get(field) != pointer[field] for field in ("build_id", "schema_version", "contract_sha256")):
            raise PipelineError("Incompatible predecessor manifest differs from its channel pointer")
        # Preserve the verified comparison label, sequence and expected Git SHA.
        # No cache or data assets from this contract may enter the new build.
        return None, sha, tag, root
    manifest = bound_manifest(path.read_bytes(),pointer)
    return manifest, sha, tag, root


def comparison(api, tag, manifest, root):
    if not manifest:
        return None
    for table in (*TABLES,"reference_term"):
        name = table+".parquet"
        download(api.session,asset_url(api.repo,tag,name),root/name,expected=manifest["assets"][name])
    return root


def migration_baseline(api, root):
    configured = json.loads((ROOT/"release.json").read_text(encoding="utf-8"))["v1_migration"]
    root.mkdir()
    for name, expected in configured["assets"].items():
        path = root/name
        download(api.session,asset_url(api.repo,configured["tag"],name),path,
                 expected={"bytes":expected["bytes"],"sha256":expected["sha256"]})
    return root


def bridge_input(api, raw, projected, cache, root, branch, today):
    codes = bridge.universe(raw, projected / projection_path("ods/wlhbsite"), today)
    try:
        path = api.bridge_cache(codes, branch, root / "ord-artifact.json")
    except READ_ERRORS:
        path = None
    if path is not None:
        return path, []
    cached = cache / "ord-artifact.json"
    if cached.is_file():
        try:
            bridge.load(cached, codes, branch=branch)
            return cached, ["ORD daylight artifact unavailable: using verified release cache"]
        except READ_ERRORS:
            pass
    return None, ["ORD daylight artifact unavailable: optional relationships unknown"]


def refresh(api, out, report, *, branch="main", bridge_enabled=False, force=False, now=None, overrides=None):
    started = now or datetime.now(timezone.utc)
    out.parent.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(prefix="refresh-",dir=out.parent) as tmp, http_session() as session:
        root = Path(tmp)
        previous, sha, tag, prior = current(api,root)
        cache = root/"last-good"
        if previous:
            cache_file = prior/"source-cache.zip"
            try:
                download(api.session,asset_url(api.repo,tag,cache_file.name),cache_file,
                         expected=previous["assets"][cache_file.name])
                cached_inputs(cache_file,previous,cache)
            except READ_ERRORS:
                # No fallback may use a partially extracted cache.
                cache = root/"unavailable"
                print("Prior source cache could not be verified.",flush=True)
        raw, projected = root/"raw", root/"projected"
        acquisitions = acquire(session,raw,projected,previous,cache,started.date(), overrides=overrides, diagnostics=report)
        evaluation_now = now or datetime.now(timezone.utc)
        latest_included = max(
            (datetime.fromisoformat(r["last_success_at"]) for r in acquisitions.values()
             if r.get("state") == "included" and r.get("last_success_at")),
            default=evaluation_now,
        )
        if latest_included > evaluation_now:
            evaluation_now = latest_included
        bridge_path = None
        acquisition_warnings = []
        if bridge_enabled:
            bridge_path, acquisition_warnings = bridge_input(api, raw, projected, cache, root, branch, evaluation_now.date())
        def baseline():
            return comparison(api,tag,previous,prior) if previous else (prior if tag else None)
        v1 = migration_baseline(api,root/"legacy") if tag is None else None
        identifier = build(raw,out,v1=v1,bridge=bridge_path,now=evaluation_now,projected=projected,
                           acquisitions=acquisitions,accepted=previous,baseline=baseline,
                           diagnostics=report,force=force,overrides=overrides,bridge_enabled=bridge_enabled,
                           acquisition_warnings=acquisition_warnings)
        data=json.loads(report.read_text(encoding="utf-8"))
        reasons = data.get("degradation_reasons", [])
        comparison_kind = ""
        review_required = False
        if identifier:
            manifest = json.loads((out/"manifest.json").read_bytes())
            comparison_kind = manifest["comparison_kind"]
            review_required = comparison_kind != "adjacent_v2"
            data.update(action="prepared",manifest_sha=sha256_file(out/"manifest.json"),
                        comparison_kind=comparison_kind, review_required=review_required)
            write_json(report,data)
        review_note = ["Manual forward promotion required: no adjacent comparison is available."] if review_required else []
        summary("Reference refresh", ["Prepared candidate" if identifier else "Compatible outputs unchanged", *reasons, *review_note])
        output_fields(action="prepared" if identifier else "skip", degraded=str(bool(reasons)).lower(),
                      comparison_kind=comparison_kind, review_required=str(review_required).lower(),
                      reasons="; ".join(reasons), expected_sha=sha or "",
                      manifest_sha=sha256_file(out/"manifest.json") if identifier else "",
                      build_id=identifier or "", artifact=f"reference-v2-r{os.getenv('GITHUB_RUN_ID','local')}-a{os.getenv('GITHUB_RUN_ATTEMPT','1')}")
        return identifier


def prepare_bridge(api, branch, out, *, allow_reseed=False):
    instant = datetime.now(timezone.utc)
    bridge.require_window(instant)
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="ord-",dir=out.parent) as tmp, http_session() as session:
        root = Path(tmp)
        spec = next(s for s in SPECS if s.key=="ods/wlhbsite.csv")
        land_spec(session,spec,refresh=True,today=instant.date(),raw=root)
        codes = bridge.universe(root,evaluation=instant.date())
        path = api.bridge_cache(codes, branch, root/"ord-artifact.json", carry_forward=True,
                                allow_reseed=allow_reseed)
        prior = bridge.load(path,codes,branch=branch) if path else {}
        entries = bridge.sweep(codes,prior,bridge.fetcher())
        bridge.write_artifact(out,codes,entries,branch=branch)
        totals = bridge.outcome_totals(entries)
        print("Lookup outcomes",totals,flush=True)
        # The artifact remains a successful, usable ledger even with failed checks.
        # Turning this job red would hide it from the successful-run collector.
        summary("ORD lookup coverage", [f"{key}: {value}" for key,value in sorted(totals.items())])
        if totals.get("failed") or totals.get("not_attempted"):
            print("::warning::ORD coverage is incomplete. See the lookup summary.", flush=True)


def source_overrides(products, reason):
    keys = {p.strip() for p in products.split(",") if p.strip()}
    if not keys:
        if reason.strip():
            raise PipelineError("A source-change reason requires explicit product keys")
        return {}
    if os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch":
        raise PipelineError("Source-change acceptance is restricted to manual dispatch")
    if keys - REGISTRY.keys():
        raise PipelineError("Unknown source-change products: " + ", ".join(sorted(keys - REGISTRY.keys())))
    if not reason.strip() or len(reason) > 300 or "\n" in reason or "\r" in reason:
        raise PipelineError("Provide one public source-change reason of at most 300 characters")
    # A multi-file acquisition has one row band and must be reviewed as a whole.
    from .intake import products_for
    for p in keys:
        if not set(products_for(REGISTRY[p])) <= keys:
            raise PipelineError("Accept every product of a multi-file acquisition together")
    return dict.fromkeys(sorted(keys), reason.strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("prepare","bridge"),nargs="?",default="prepare")
    parser.add_argument("--out",type=Path,required=True)
    parser.add_argument("--report",type=Path,default=ROOT/"data/build/reference-refresh.json")
    parser.add_argument("--branch",default=os.getenv("PUBLISHER_BRANCH","main"))
    parser.add_argument("--bridge",action="store_true",default=os.getenv("ORD_BRIDGE_ENABLED")=="true")
    parser.add_argument("--force",action="store_true")
    parser.add_argument("--reseed-bridge",action="store_true",default=os.getenv("ORD_RESEED") == "true",
                        help="Start the ORD ledger over only when no prior artifact verifies")
    parser.add_argument("--accept-source-change", default=os.getenv("ACCEPT_SOURCE_CHANGE", ""))
    parser.add_argument("--source-change-reason", default=os.getenv("SOURCE_CHANGE_REASON", ""))
    args = parser.parse_args()
    repo = os.getenv("GITHUB_REPOSITORY") or repository()
    if repo != repository():
        parser.error("Workflow repository does not match release configuration")
    args.report.parent.mkdir(parents=True,exist_ok=True)
    api = GitHub(repo,os.getenv("GH_TOKEN"))
    try:
        overrides = source_overrides(args.accept_source_change, args.source_change_reason)
        if args.command=="bridge":
            prepare_bridge(api,args.branch,args.out,allow_reseed=args.reseed_bridge)
        else:
            value = refresh(api,args.out,args.report,branch=args.branch,bridge_enabled=args.bridge,force=args.force,overrides=overrides)
            print(f"Prepared {value}" if value else "Compatible outputs remain current.")
    except Exception as exc:
        data = json.loads(args.report.read_text()) if args.report.is_file() else {}
        detail = " ".join(failure_detail(exc).split())
        data.update(action="fail", failure_type=type(exc).__name__, failure_detail=detail)
        write_json(args.report,data)
        output_fields(action="fail", failure_detail=detail[:4000])
        summary("Reference refresh failed", [detail])
        raise SystemExit(f"Reference refresh failed: {detail}") from None


if __name__=="__main__":
    main()

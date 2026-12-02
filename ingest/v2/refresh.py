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
from .github import BridgeCacheUnavailable, GitHub
from .intake import acquire, cached_inputs
from .package import write_json
from .products import projection_path
from .publisher import build
from .release_io import ROOT, READ_ERRORS, bound_manifest, download, parse_pointer, repository, asset_url
from .schema import TABLES


def output_fields(**fields):
    if path := os.getenv("GITHUB_OUTPUT"):
        with Path(path).open("a",encoding="utf-8") as dest:
            for name,value in fields.items():
                if "\n" in str(value) or "\r" in str(value):
                    raise ValueError("Unexpected workflow output value")
                dest.write(f"{name}={value}\n")


def current(api, scratch):
    raw, sha = api.pointer()
    if raw is None:
        return None, sha, None, scratch/"previous"
    pointer = parse_pointer(raw)
    root = scratch/"previous"
    root.mkdir()
    path = root/"manifest.json"
    tag = pointer["immutable_release_tag"]
    download(api.session,asset_url(api.repo,tag,path.name),path,max_bytes=2_000_000)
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


def refresh(api, out, report, *, branch="main", bridge_enabled=False, force=False, now=None):
    now = now or datetime.now(timezone.utc)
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
        acquisitions = acquire(session,raw,projected,previous,cache,now.date())
        bridge_path = None
        if bridge_enabled:
            codes = bridge.universe(raw,projected/projection_path("ods/wlhbsite"),now.date())
            try:
                bridge_path = api.bridge_cache(codes,branch,root/"ord-artifact.json")
            except READ_ERRORS:
                print("Daylight lookup artifact could not be verified.",flush=True)
            if bridge_path is None and (cache/"ord-artifact.json").is_file():
                try:
                    bridge.load(cache/"ord-artifact.json",codes,branch=branch)
                    bridge_path = cache/"ord-artifact.json"
                except READ_ERRORS:
                    pass
        baseline = lambda: comparison(api,tag,previous,prior)
        v1 = migration_baseline(api,root/"legacy") if previous is None else None
        identifier = build(raw,out,v1=v1,bridge=bridge_path,now=now,projected=projected,
                           acquisitions=acquisitions,accepted=previous,baseline=baseline,
                           diagnostics=report,force=force)
        if identifier:
            data=json.loads(report.read_text(encoding="utf-8"))
            data.update(action="prepared",manifest_sha=sha256_file(out/"manifest.json"))
            write_json(report,data)
        output_fields(action="prepared" if identifier else "skip", expected_sha=sha or "",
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
        print("Lookup outcomes",bridge.outcome_totals(entries),flush=True)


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
    args = parser.parse_args()
    repo = os.getenv("GITHUB_REPOSITORY") or repository()
    if repo != repository():
        parser.error("Workflow repository does not match release configuration")
    args.report.parent.mkdir(parents=True,exist_ok=True)
    api = GitHub(repo,os.getenv("GH_TOKEN"))
    try:
        if args.command=="bridge":
            prepare_bridge(api,args.branch,args.out,allow_reseed=args.reseed_bridge)
        else:
            value = refresh(api,args.out,args.report,branch=args.branch,bridge_enabled=args.bridge,force=args.force)
            print(f"Prepared {value}" if value else "Compatible outputs remain current.")
    except Exception as exc:
        write_json(args.report,{"action":"fail","failure_type":type(exc).__name__})
        # A download URL or server response might contain credentials. The
        # acquisition ledger reports the failing product and typed outcome.
        if isinstance(exc, BridgeCacheUnavailable) or (
                isinstance(exc, ValueError) and str(exc).startswith("Required products unavailable: ")):
            raise SystemExit(str(exc)) from None
        raise SystemExit(f"Reference refresh failed ({type(exc).__name__}).") from None


if __name__=="__main__":
    main()

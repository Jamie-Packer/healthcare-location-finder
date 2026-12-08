"""Stage immutable releases and advance the channel with compare-and-swap."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile

from ingest.channel import release_tag
from ingest.download import sha256_file
from .github import GitHub
from .package import asset, validate_manifest, verify
from .release_io import bound_manifest, parse_pointer, repository
from .operations import workflow_status, summary
from .errors import PipelineError, failure_detail

ASSET_LIMIT = 2_147_483_648


def check_build(manifest, kind):
    tag = release_tag(manifest["build_id"], kind)
    if kind == "stable":
        if (manifest["data_scope"] != "full" or not manifest["required_core_complete"]
                or manifest.get("acquisition_mode") != "checked"
                or manifest["worktree_dirty"] or manifest["validation_result"] != "passed"):
            raise PipelineError("Candidate is ineligible for the stable channel")
        build_time, commit, run, attempt = manifest["build_id"].split("-")
        if (manifest["commit"][:12] != commit or run != "r" + str(manifest["producing_run"])
                or attempt != "a" + str(manifest["producing_attempt"])
                or datetime.fromisoformat(manifest["built_at"]).strftime("%Y%m%dT%H%M%SZ") != build_time):
            raise PipelineError("Production build metadata does not match its identifier")
    return tag


def release_inventory(root, manifest):
    files = {name: root / name for name in (*manifest["assets"], *manifest["metadata"], "manifest.json")}
    records = {name: asset(path) for name, path in files.items()}
    if any(info["bytes"] >= ASSET_LIMIT for info in records.values()):
        raise PipelineError("An asset exceeds the release size limit")
    return files, records


def check_remote(api, items, expected, scratch, partial=False):
    if not items.keys() <= expected.keys() or (not partial and items.keys() != expected.keys()):
        raise PipelineError("Release asset inventory differs from the reviewed package")
    for name, item in items.items():
        record = expected[name]
        if item["size"] != record["bytes"]:
            raise PipelineError(f"Existing release bytes differ for {name}")
        remote_digest = item.get("digest")
        if remote_digest:
            if remote_digest != "sha256:" + record["sha256"]:
                raise PipelineError(f"Existing release bytes differ for {name}")
        else:
            path = scratch / name
            api.release_asset(item, path, record)
            path.unlink()


def stage_release(api, root, expected_manifest, kind, scratch):
    if expected_manifest != sha256_file(root/"manifest.json"):
        raise PipelineError("Artifact manifest differs from the reviewed digest")
    manifest = verify(root)
    tag = check_build(manifest, kind)
    files, records = release_inventory(root, manifest)
    body = f"Reference build {manifest['build_id']}\n\nManifest SHA-256 {records['manifest.json']['sha256']}"
    release = api.release(tag)
    prerelease = kind != "stable"
    if release is None:
        release = api.create_draft(tag, manifest["commit"], body, prerelease)
    if release["prerelease"] != prerelease or release["body"] != body:
        raise PipelineError("The existing tag belongs to a different release package")
    items = api.assets(release)
    if release["draft"]:
        for name, item in list(items.items()):
            if item.get("state") == "starter":
                api.delete_asset(item)
                items.pop(name, None)
    check_remote(api, items, records, scratch, partial=release["draft"])
    if release["draft"]:
        for name in sorted(files.keys() - items.keys()):
            api.upload(release, files[name])
        check_remote(api, api.assets(release), records, scratch)
        release = api.publish(release)
    if release["draft"] or release["prerelease"] != prerelease:
        raise PipelineError("The completed release has unexpected visibility")
    return manifest, records["manifest.json"]["sha256"]


def existing_release(api, tag, expected_manifest, scratch):
    if release_tag(tag.removeprefix("reference-v2-")) != tag:
        raise PipelineError("Rollback requires a stable reference tag")
    release = api.release(tag)
    if not release or release["draft"] or release["prerelease"]:
        raise PipelineError("Rollback requires an available normal release")
    items = api.assets(release)
    path = scratch/"manifest.json"
    api.release_asset(items[path.name], path)
    reviewed = asset(path)
    if reviewed["sha256"] != expected_manifest:
        raise PipelineError("Rollback manifest differs from the reviewed digest")
    manifest = json.loads(path.read_bytes())
    validate_manifest(manifest)
    if check_build(manifest, "stable") != tag:
        raise PipelineError("Rollback manifest has a different release identity")
    records = {**manifest["assets"], **manifest["metadata"], path.name: reviewed}
    with tempfile.TemporaryDirectory(dir=scratch) as temp:
        check_remote(api, items, records, Path(temp))
    return manifest, reviewed["sha256"]


def publish(api, *, expected, expected_manifest, kind="forward", root=None, tag=None, reason="", work=None):
    if kind not in ("forward", "rollback", "preview", "candidate"):
        raise PipelineError("Unknown promotion operation")
    if kind == "rollback" and (root or not tag or not reason.strip()):
        raise PipelineError("Rollback requires an exact published tag and a reason")
    if kind != "rollback" and root is None:
        raise PipelineError("A prepared release directory is required")
    if "\n" in reason or "\r" in reason or len(reason) > 300:
        raise PipelineError("Use a single short rollback reason")

    current = None
    changes_channel = kind in ("forward", "rollback")
    if changes_channel:
        current_raw, revision = api.pointer()
        if revision != expected:
            raise PipelineError("The expected channel revision is stale")
        current = parse_pointer(current_raw, supported=False) if current_raw else None
        if kind == "rollback" and not current:
            raise PipelineError("Rollback requires an existing channel")
        if kind == "forward" and current:
            candidate = json.loads((root/"manifest.json").read_bytes())
            if candidate["build_id"][:16] < current["build_id"][:16]:
                raise PipelineError("Use an explicit rollback to adopt an older build")
        if kind == "forward" and os.getenv("GITHUB_EVENT_NAME") == "schedule":
            candidate = json.loads((root/"manifest.json").read_bytes())
            if (candidate.get("comparison_kind") != "adjacent_v2" or not current
                    or candidate["contract_sha256"] != current["contract_sha256"]):
                raise PipelineError("Scheduled publication requires an adjacent comparison with the accepted build. "
                                    "Review the prepared artifact and use manual forward promotion.")
            comparison = json.loads((root/"release_diff.json").read_bytes())
            if comparison.get("previous_build_id") != current["build_id"]:
                raise PipelineError("Scheduled comparison does not reference the current accepted build. "
                                    "Prepare a new candidate against the current channel.")

    with tempfile.TemporaryDirectory(prefix="promote-", dir=work) as tmp:
        scratch = Path(tmp)
        if kind == "rollback":
            m, manifest_sha = existing_release(api, tag, expected_manifest, scratch)
        else:
            m, manifest_sha = stage_release(api, root, expected_manifest,
                                                       "stable" if changes_channel else kind, scratch)
        reasons = m.get("degradation_reasons", [])
        workflow_status(degraded=str(bool(reasons)).lower(), reasons="; ".join(reasons))
        summary("Reference promotion", [f"Operation: {kind}", f"Build: {m['build_id']}", *reasons])
        if not changes_channel:
            return release_tag(m["build_id"],kind)
        if current and current["build_id"] == m["build_id"]:
            if manifest_sha != current["manifest_sha256"]:
                raise PipelineError("Current build identifier already binds different bytes")
            return current["immutable_release_tag"]
        pointer = dict(channel="reference-v2", schema_version=m["schema_version"],
                       contract_sha256=m["contract_sha256"], build_id=m["build_id"],
                       immutable_release_tag=release_tag(m["build_id"]),
                       manifest_asset="manifest.json", manifest_sha256=manifest_sha,
                       promoted_at=datetime.now(timezone.utc).isoformat(),
                       promotion_sequence=(current["promotion_sequence"]+1) if current else 1,
                       previous_build_id=current["build_id"] if current else None, previous_pointer_sha=expected,
                       promotion_kind=kind)
        if current and current["contract_sha256"] != m["contract_sha256"]:
            pointer["previous_contract_sha256"] = current["contract_sha256"]
        if kind=="rollback":
            pointer["rollback_reason"] = reason.strip()
        raw = (json.dumps(pointer,sort_keys=True,indent=2)+"\n").encode("utf-8")
        bound_manifest((root/"manifest.json" if root else scratch/"manifest.json").read_bytes(),parse_pointer(raw))
        api.update_pointer(raw,expected,f"{kind.capitalize()} reference build {m['build_id']}")
        return pointer["immutable_release_tag"]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=("preview","candidate","forward","rollback"), required=True)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--tag")
    parser.add_argument("--expected", default=os.getenv("EXPECTED_POINTER_SHA",""))
    parser.add_argument("--manifest-sha", default=os.getenv("REVIEWED_MANIFEST_SHA",""))
    parser.add_argument("--reason", default=os.getenv("ROLLBACK_REASON",""))
    args=parser.parse_args()
    if not os.environ.get("GH_TOKEN"):
        parser.error("GH_TOKEN is required to publish")
    repo = os.getenv("GITHUB_REPOSITORY") or repository()
    if repo != repository():
        parser.error("Workflow repository does not match release configuration")
    try:
        if args.root:
            manifest = json.loads((args.root/"manifest.json").read_bytes())
            for key, env in (("producing_run","EXPECTED_BUILD_RUN"),("commit","EXPECTED_BUILD_COMMIT")):
                expected = os.getenv(env)
                if expected and manifest[key]!=expected:
                    raise PipelineError(f"Prepared manifest {key} differs from its workflow")
        result=publish(GitHub(repo,os.environ["GH_TOKEN"]),expected=args.expected or None,
                       expected_manifest=args.manifest_sha, kind=args.kind, root=args.root, tag=args.tag, reason=args.reason)
    except Exception as exc:
        detail = " ".join(failure_detail(exc).split())
        workflow_status(failure_detail=detail[:4000])
        summary("Reference promotion failed", [detail])
        raise SystemExit(f"Reference promotion failed: {detail}") from None
    print(result)


if __name__ == "__main__":
    main()

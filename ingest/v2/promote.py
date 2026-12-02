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
from .package import ZIP, asset, verify
from .release_io import bound_manifest, parse_pointer, repository

ASSET_LIMIT = 2_147_483_648


def check_build(manifest, kind):
    tag = release_tag(manifest["build_id"], kind)
    if kind == "stable":
        if (manifest["data_scope"] != "full" or not manifest["required_core_complete"]
                or manifest.get("acquisition_mode") != "checked"
                or manifest["worktree_dirty"] or manifest["validation_result"] != "passed"):
            raise ValueError("Candidate is ineligible for the stable channel")
        build_time, commit, run, attempt = manifest["build_id"].split("-")
        if (manifest["commit"][:12] != commit or run != "r" + str(manifest["producing_run"])
                or attempt != "a" + str(manifest["producing_attempt"])
                or datetime.fromisoformat(manifest["built_at"]).strftime("%Y%m%dT%H%M%SZ") != build_time):
            raise ValueError("Production build metadata does not match its identifier")
    return tag


def release_inventory(root, manifest):
    files = {name: root / name for name in (*manifest["assets"], "manifest.json", ZIP, ZIP+".sha256")}
    records = {name: asset(path) for name, path in files.items()}
    if any(info["bytes"] >= ASSET_LIMIT for info in records.values()):
        raise ValueError("An asset exceeds the release size limit")
    return files, records


def check_remote(api, items, expected, scratch, partial=False):
    if not items.keys() <= expected.keys() or (not partial and items.keys() != expected.keys()):
        raise ValueError("Release asset inventory differs from the reviewed package")
    for name, item in items.items():
        record = expected[name]
        if item["size"] != record["bytes"]:
            raise ValueError(f"Existing release bytes differ for {name}")
        remote_digest = item.get("digest")
        if remote_digest:
            if remote_digest != "sha256:" + record["sha256"]:
                raise ValueError(f"Existing release bytes differ for {name}")
        else:
            path = scratch / name
            api.release_asset(item, path, record)
            path.unlink()


def stage_release(api, root, expected_manifest, kind, scratch):
    if expected_manifest != sha256_file(root/"manifest.json"):
        raise ValueError("Artifact manifest differs from the reviewed digest")
    manifest = verify(root/ZIP, root)
    tag = check_build(manifest, kind)
    files, records = release_inventory(root, manifest)
    body = f"Reference build {manifest['build_id']}\n\nManifest SHA-256 {records['manifest.json']['sha256']}\nBundle SHA-256 {records[ZIP]['sha256']}."
    release = api.release(tag)
    prerelease = kind != "stable"
    if release is None:
        release = api.create_draft(tag, manifest["commit"], body, prerelease)
    if release["prerelease"] != prerelease or release["body"] != body:
        raise ValueError("The existing tag belongs to a different release package")
    items = api.assets(release)
    check_remote(api, items, records, scratch, partial=release["draft"])
    if release["draft"]:
        for name in sorted(files.keys() - items.keys()):
            api.upload(release, files[name])
        check_remote(api, api.assets(release), records, scratch)
        release = api.publish(release)
    if release["draft"] or release["prerelease"] != prerelease:
        raise ValueError("The completed release has unexpected visibility")
    return manifest, records["manifest.json"]["sha256"], records[ZIP]["sha256"]


def existing_release(api, tag, expected_manifest, scratch):
    if release_tag(tag.removeprefix("reference-v2-")) != tag:
        raise ValueError("Rollback requires a stable reference tag")
    release = api.release(tag)
    if not release or release["draft"] or release["prerelease"]:
        raise ValueError("Rollback requires an available normal release")
    items = api.assets(release)
    for name in ("manifest.json", ZIP, ZIP+".sha256"):
        api.release_asset(items[name], scratch/name)
    manifest_sha = sha256_file(scratch/"manifest.json")
    if manifest_sha != expected_manifest:
        raise ValueError("Rollback manifest differs from the reviewed digest")
    manifest = verify(scratch/ZIP)
    if (json.loads((scratch/"manifest.json").read_bytes()) != manifest or
            check_build(manifest,"stable") != tag):
        raise ValueError("Rollback bundle has a different manifest or release identity")
    import zipfile
    with zipfile.ZipFile(scratch/ZIP) as archive:
        if archive.read("manifest.json") != (scratch/"manifest.json").read_bytes():
            raise ValueError("Rollback manifest bytes differ within bundle")
    bundle_sha = sha256_file(scratch/ZIP)
    if (scratch/(ZIP+".sha256")).read_text().split()[0] != bundle_sha:
        raise ValueError("Rollback bundle does not agree with its checksum")
    records = {**manifest["assets"], **{n:asset(scratch/n) for n in ("manifest.json", ZIP, ZIP+".sha256")}}
    with tempfile.TemporaryDirectory(dir=scratch) as temp:
        check_remote(api, items, records, Path(temp))
    return manifest, manifest_sha, bundle_sha


def publish(api, *, expected, expected_manifest, kind="forward", root=None, tag=None, reason="", work=None):
    if kind not in ("forward", "rollback", "preview", "candidate"):
        raise ValueError("Unknown promotion operation")
    if kind == "rollback" and (root or not tag or not reason.strip()):
        raise ValueError("Rollback requires an exact published tag and a reason")
    if kind != "rollback" and root is None:
        raise ValueError("A prepared release directory is required")
    if "\n" in reason or "\r" in reason or len(reason) > 300:
        raise ValueError("Use a single short rollback reason")

    current = None
    changes_channel = kind in ("forward", "rollback")
    if changes_channel:
        current_raw, revision = api.pointer()
        if revision != expected:
            raise ValueError("The expected channel revision is stale")
        current = parse_pointer(current_raw) if current_raw else None
        if kind == "rollback" and not current:
            raise ValueError("Rollback requires an existing channel")
        if kind == "forward" and current:
            candidate = json.loads((root/"manifest.json").read_bytes())
            if candidate["build_id"][:16] < current["build_id"][:16]:
                raise ValueError("Use an explicit rollback to adopt an older build")

    with tempfile.TemporaryDirectory(prefix="promote-", dir=work) as tmp:
        scratch = Path(tmp)
        if kind == "rollback":
            m, manifest_sha, bundle_sha = existing_release(api, tag, expected_manifest, scratch)
        else:
            m, manifest_sha, bundle_sha = stage_release(api, root, expected_manifest,
                                                       "stable" if changes_channel else kind, scratch)
        if not changes_channel:
            return release_tag(m["build_id"],kind)
        if current and current["build_id"] == m["build_id"]:
            if (manifest_sha, bundle_sha) != (current["manifest_sha256"],current["bundle_sha256"]):
                raise ValueError("Current build identifier already binds different bytes")
            return current["immutable_release_tag"]
        pointer = dict(channel="reference-v2", schema_version=m["schema_version"],
                       contract_sha256=m["contract_sha256"], build_id=m["build_id"],
                       immutable_release_tag=release_tag(m["build_id"]), bundle_asset=ZIP, bundle_sha256=bundle_sha,
                       manifest_asset="manifest.json", manifest_sha256=manifest_sha,
                       promoted_at=datetime.now(timezone.utc).isoformat(),
                       promotion_sequence=(current["promotion_sequence"]+1) if current else 1,
                       previous_build_id=current["build_id"] if current else None, previous_pointer_sha=expected,
                       promotion_kind=kind)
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
    if args.root:
        manifest = json.loads((args.root/"manifest.json").read_bytes())
        for key, env in (("producing_run","EXPECTED_BUILD_RUN"),("commit","EXPECTED_BUILD_COMMIT")):
            expected = os.getenv(env)
            if expected and manifest[key]!=expected:
                parser.error(f"Prepared manifest {key} differs from its workflow")
    result=publish(GitHub(repo,os.environ["GH_TOKEN"]),expected=args.expected or None,
                   expected_manifest=args.manifest_sha, kind=args.kind, root=args.root, tag=args.tag, reason=args.reason)
    print(result)


if __name__ == "__main__":
    main()

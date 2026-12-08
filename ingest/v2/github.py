"""GitHub release and workflow-artifact operations for the publisher."""

import base64
from datetime import datetime, timezone
from pathlib import Path
import re
import zipfile

import requests

from ingest.channel import BRANCH
from .errors import PipelineError
from .release_io import download

API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
BRIDGE_WORKFLOW = "ods_bridge_cache.yml"
BRIDGE_ARTIFACT = "reference-v2-ord-cache"


class BridgeCacheUnavailable(PipelineError):
    """The cache writer cannot establish a safe carry-forward baseline."""


class GitHub:
    def __init__(self, repo, token):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise PipelineError("Invalid repository")
        self.repo = repo
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {token}" if token else None,
                                     "Accept": "application/vnd.github+json",
                                     "X-GitHub-Api-Version": "2022-11-28"})
        if not token:
            del self.session.headers["Authorization"]

    def request(self, method, path, *, missing=False, **kwargs):
        response = self.session.request(method, f"{API}/repos/{self.repo}{path}", timeout=(15, 90), **kwargs)
        if missing and response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    def pointer(self):
        data = self.request("GET", "/contents/channel.json", params={"ref": BRANCH}, missing=True)
        if data is None:
            return None, None
        return base64.b64decode(data["content"]), data["sha"]

    def update_pointer(self, raw, expected, message):
        data = {"content": base64.b64encode(raw).decode("ascii"), "branch": BRANCH, "message": message}
        if expected is not None:
            data["sha"] = expected
        return self.request("PUT", "/contents/channel.json", json=data)

    def release(self, tag):
        release = self.request("GET", f"/releases/tags/{tag}", missing=True)
        if release:
            return release
        # Drafts can be visible in the authenticated listing before the tag exists.
        for page in range(1, 11):
            batch = self.request("GET", "/releases", params={"per_page": 100, "page": page})
            for item in batch:
                if item["tag_name"] == tag:
                    return item
            if len(batch) < 100:
                break
        return None

    def create_draft(self, tag, commit, body, prerelease):
        return self.request("POST", "/releases", json={
            "tag_name": tag, "target_commitish": commit, "name": tag, "body": body,
            "draft": True, "prerelease": prerelease, "make_latest": "false",
        })

    def assets(self, release):
        items = self.request("GET", f"/releases/{release['id']}/assets", params={"per_page": 100})
        if len(items) == 100 or len({item["name"] for item in items}) != len(items):
            raise PipelineError("Unexpected release inventory")
        return {item["name"]: item for item in items}

    def delete_asset(self, item):
        ident = int(item["id"])
        response = self.session.delete(f"{API}/repos/{self.repo}/releases/assets/{ident}", timeout=(15, 90))
        if response.status_code != 404:
            response.raise_for_status()

    def upload(self, release, path):
        release_id = int(release["id"])
        with path.open("rb") as handle, self.session.post(
            f"{UPLOADS}/repos/{self.repo}/releases/{release_id}/assets",
            params={"name": path.name}, data=handle, headers={"Content-Type": "application/octet-stream"},
            timeout=(15, 600),
        ) as reply:
            reply.raise_for_status()

    def release_asset(self, item, dest, record=None):
        ident = int(item["id"])
        with requests.Session() as session:
            session.headers.update(self.session.headers)
            session.headers["Accept"] = "application/octet-stream"
            download(session, f"{API}/repos/{self.repo}/releases/assets/{ident}", dest,
                     expected=record, max_bytes=item["size"])

    def publish(self, release):
        return self.request("PATCH", f"/releases/{release['id']}",
                            json={"draft": False, "make_latest": "false"})

    def bridge_runs(self, branch, *, require_workflow=False):
        workflow = self.request("GET", f"/actions/workflows/{BRIDGE_WORKFLOW}", missing=True)
        if not workflow or workflow["path"] != f".github/workflows/{BRIDGE_WORKFLOW}":
            if require_workflow:
                raise BridgeCacheUnavailable("Cannot verify the prior ORD cache workflow")
            return
        workflow_id = int(workflow["id"])
        data = self.request("GET", f"/actions/workflows/{workflow_id}/runs",
                            params={"branch": branch, "status": "success", "per_page": 40})
        for run in data["workflow_runs"]:
            if (run["workflow_id"] == workflow_id and run["head_branch"] == branch
                    and run["status"] == "completed" and run["conclusion"] == "success"
                    and run["head_repository"]["full_name"].lower() == self.repo.lower()
                    and run["path"] == workflow["path"]):
                yield run

    def bridge_cache(self, codes, branch, output, *, carry_forward=False, allow_reseed=False):
        from .bridge import load

        prior_run = False
        for run in self.bridge_runs(branch, require_workflow=carry_forward):
            prior_run = True
            entries = self.request("GET", f"/actions/runs/{int(run['id'])}/artifacts",
                                   params={"name": BRIDGE_ARTIFACT, "per_page": 100})["artifacts"]
            for item in entries:
                try:
                    if (item["name"] != BRIDGE_ARTIFACT or item["expired"]
                            or datetime.fromisoformat(item["expires_at"]) <= datetime.now(timezone.utc)
                            or item["workflow_run"]["id"] != run["id"]):
                        continue
                    self.download_bridge(item, output)
                    load(output, codes, run=run["id"], branch=branch, commit=run["head_sha"])
                    return output
                except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, requests.RequestException):
                    output.unlink(missing_ok=True)
        if carry_forward and prior_run:
            if not allow_reseed:
                raise BridgeCacheUnavailable("Prior ORD cache runs exist but no artifact verified")
            print("Explicit ORD reseed: no prior cache artifact verified.", flush=True)
        return None

    def download_bridge(self, item, output):
        archive = output.with_suffix(".zip")
        try:
            archive_sha = item.get("digest") or ""
            if not re.fullmatch(r"sha256:[a-f0-9]{64}", archive_sha):
                raise PipelineError("Missing cache artifact digest")
            download(self.session, f"{API}/repos/{self.repo}/actions/artifacts/{int(item['id'])}/zip",
                     archive, expected={"bytes": item["size_in_bytes"], "sha256": archive_sha[7:]})
            with zipfile.ZipFile(archive) as z:
                if z.namelist() != ["ord-artifact.json"] or z.getinfo("ord-artifact.json").file_size > 64_000_000:
                    raise PipelineError("Invalid bridge artifact inventory")
                with z.open("ord-artifact.json") as data, output.open("wb") as dest:
                    import shutil
                    shutil.copyfileobj(data, dest)
        finally:
            archive.unlink(missing_ok=True)

"""Read one immutable manifest and stream hash-checked release assets."""

import hashlib
import json
from pathlib import Path
import re
import tempfile

import requests

from ingest.channel import BRANCH, digest, read_pointer
from .errors import PipelineError
from .package import validate_manifest
from .schema import fingerprint

ROOT = Path(__file__).resolve().parents[2]
READ_ERRORS = (OSError, ValueError, KeyError, TypeError, requests.RequestException)


def repository():
    value = json.loads((ROOT / "release.json").read_text(encoding="utf-8"))["repo"]
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", value, re.ASCII):
        raise PipelineError("Invalid release repository")
    return value


def pointer_url(repo):
    return f"https://raw.githubusercontent.com/{repo}/{BRANCH}/channel.json"


def asset_url(repo, tag, name):
    return f"https://github.com/{repo}/releases/download/{tag}/{name}"


def download(session, url, dest, *, expected=None, max_bytes=None):
    """Install only whole bytes. A failed or interrupted retry leaves dest alone."""
    sha = hashlib.sha256()
    size = 0
    limit = expected["bytes"] if expected else max_bytes
    with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".download-", delete=False) as spool:
        temp = Path(spool.name)
        try:
            with session.get(url, timeout=(15, 75), stream=True) as response:
                response.raise_for_status()
                for chunk in response.iter_content(1024 * 1024):
                    size += len(chunk)
                    if limit is not None and size > limit:
                        raise PipelineError(f"Asset exceeds declared size: {dest.name}")
                    sha.update(chunk)
                    spool.write(chunk)
            spool.close()
            if expected and (size != expected["bytes"] or sha.hexdigest() != expected["sha256"]):
                raise PipelineError(f"Asset verification failed: {dest.name}")
            temp.replace(dest)
        finally:
            spool.close()
            temp.unlink(missing_ok=True)


def bound_manifest(raw, pointer):
    if digest(raw) != pointer["manifest_sha256"]:
        raise PipelineError("Manifest digest differs from the channel")
    manifest = json.loads(raw)
    validate_manifest(manifest)
    if any(manifest[field] != pointer[field] for field in ("build_id", "schema_version", "contract_sha256")):
        raise PipelineError("Manifest identity differs from the channel")
    if (not manifest["required_core_complete"] or manifest["worktree_dirty"]
            or manifest["data_scope"] != "full" or manifest.get("acquisition_mode") != "checked"):
        raise PipelineError("Channel refers to a release ineligible for stable serving")
    return manifest


def parse_pointer(raw, previous=None, *, supported=True):
    return read_pointer(raw, fingerprint() if supported else None, previous)

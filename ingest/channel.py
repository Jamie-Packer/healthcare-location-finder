"""Names and trust boundaries shared by channel readers and promotion."""

import hashlib
import json
import re
from datetime import datetime, timezone
from uuid import uuid4

CHANNEL = "reference-v2"
BRANCH = "reference-v2-channel"
PRODUCTION = r"[0-9]{8}T[0-9]{6}Z-[a-f0-9]{12}-r[1-9][0-9]*-a[1-9][0-9]*"
LOCAL = r"[0-9]{8}T[0-9]{6}Z-[a-f0-9]{12}-local-[a-f0-9]{32}"
SHA256 = r"[a-f0-9]{64}"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def build_id(commit, run=None, attempt=None, now=None):
    timestamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    suffix = f"r{run}-a{attempt}" if run is not None else f"local-{uuid4().hex}"
    value = f"{timestamp}-{commit[:12]}-{suffix}"
    release_tag(value, "preview")
    return value


def release_tag(build, kind="stable"):
    if kind not in {"stable", "candidate", "preview"}:
        raise ValueError("Invalid release kind")
    if not re.fullmatch(PRODUCTION, build) and not (kind == "preview" and re.fullmatch(LOCAL, build)):
        raise ValueError("Invalid build identifier for release")
    datetime.strptime(build[:16], "%Y%m%dT%H%M%SZ")
    prefix = CHANNEL if kind == "stable" else f"{CHANNEL}-{kind}"
    return f"{prefix}-{build}"


def read_pointer(raw, contract, previous=None):
    pointer = json.loads(raw)
    sequence = pointer["promotion_sequence"]
    if type(sequence) is not int or sequence < 1:
        raise ValueError("Invalid channel sequence")
    for field in ("bundle_sha256", "manifest_sha256"):
        if not re.fullmatch(SHA256, pointer[field]):
            raise ValueError(f"Invalid {field}")
    expected = dict(channel=CHANNEL, schema_version="2.0.0", contract_sha256=contract,
                    immutable_release_tag=release_tag(pointer["build_id"]),
                    bundle_asset="location-reference-bundle.zip", manifest_asset="manifest.json")
    if any(pointer.get(key) != value for key, value in expected.items()):
        raise ValueError("Incompatible release pointer")
    if pointer["promotion_kind"] not in ("forward", "rollback"):
        raise ValueError("Invalid promotion kind")
    if sequence == 1:
        if (pointer["promotion_kind"] != "forward" or pointer["previous_build_id"] is not None
                or pointer["previous_pointer_sha"] is not None):
            raise ValueError("Unexpected channel predecessor")
    else:
        release_tag(pointer["previous_build_id"])
        if not re.fullmatch(r"[0-9a-f]{40}", pointer["previous_pointer_sha"]):
            raise ValueError("Invalid predecessor revision")
    instant = datetime.fromisoformat(pointer["promoted_at"])
    if instant.utcoffset() != timezone.utc.utcoffset(None):
        raise ValueError("Expected UTC promotion time")
    if previous:
        last, last_digest = previous
        if sequence < last or (sequence == last and last_digest != digest(raw)):
            raise ValueError("Stale or inconsistent channel revision")
    return pointer

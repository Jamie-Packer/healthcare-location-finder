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
    if not re.fullmatch(SHA256, pointer["manifest_sha256"]):
        raise ValueError("Invalid manifest SHA-256")
    declared = pointer.get("contract_sha256")
    schema = pointer.get("schema_version")
    if not isinstance(declared, str) or not re.fullmatch(SHA256, declared):
        raise ValueError("Invalid contract SHA-256")
    if not isinstance(schema, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", schema):
        raise ValueError("Invalid schema version")
    if contract is not None and (declared != contract or schema != "2.0.0"):
        raise ValueError("Incompatible release pointer")
    expected = dict(channel=CHANNEL, schema_version=schema, contract_sha256=declared,
                    immutable_release_tag=release_tag(pointer["build_id"]),
                    manifest_asset="manifest.json")
    required = {"build_id", "manifest_sha256", "promoted_at", "promotion_sequence", "previous_build_id",
                "previous_pointer_sha", "promotion_kind"}
    if "previous_contract_sha256" in pointer:
        if sequence == 1 or not re.fullmatch(SHA256, pointer["previous_contract_sha256"]):
            raise ValueError("Invalid predecessor contract")
        required.add("previous_contract_sha256")
    if pointer.get("promotion_kind") == "rollback":
        required.add("rollback_reason")
        reason = pointer.get("rollback_reason")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 300 or "\n" in reason or "\r" in reason:
            raise ValueError("Invalid rollback reason")
    if set(pointer) != set(expected) | required or any(pointer.get(key) != value for key, value in expected.items()):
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

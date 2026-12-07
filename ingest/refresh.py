"""Download, validate, build, and describe a publishable location refresh.

A failed check leaves the previous release in place. One optional source can
fall back to its last good copy so the others still publish. The workflow
sends mail after that publish, because this command reports the run as degraded.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.metadata
import json
import os
import platform
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

import duckdb
import requests

from ingest.build import database_path, dbt_build
from ingest.bundle import git_commit, publish_bundle, worktree_dirty
from ingest.contract import SCHEMA_VERSION, contract_sha256
from ingest.convert import OUTPUT_FIELDS
from ingest.download import RAW, discover_spec, http_session, land_spec, prepare_cqc_file, prepare_nspl
from ingest.history import export_history, restore_history
from ingest.geography import ONS_LICENCE, write_public_postcodes
from ingest.registry import OGL, SPECS, SourceSpec, cache_members
from ingest.sources import CQC_ACTIVE, CQC_DEACTIVATED, NSPL_KEY, RemoteFile, identity_unchanged
from ingest.validate import (
    ValidationError,
    _product,
    measure_source,
    validate_marts,
    validate_raw,
    within_band,
    write_json,
)

ROOT = Path(__file__).resolve().parents[1]
MART = ROOT / "data" / "mart"
BUILD = ROOT / "data" / "build"
STATUS = BUILD / "refresh-status.json"
REPORT = BUILD / "validation-report.json"
NOTES = BUILD / "release-notes.txt"
PREVIOUS = BUILD / "previous"
CACHE_NAME = "source-cache.zip"
DATED = {CQC_ACTIVE, CQC_DEACTIVATED, NSPL_KEY}


@dataclass
class Landed:
    spec: SourceSpec
    remote: RemoteFile | None
    status: str
    rows: int | None = None
    error: str | None = None
    stale_since: str | None = None
    checked_at: str = ""


def _enabled(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes"}


def _timestamp() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def build_status(statuses: set[str]) -> str:
    """normal, degraded when a source was reused, partial when a source was left out."""
    if "missing" in statuses:
        return "partial"
    if "fallback" in statuses:
        return "degraded"
    return "normal"


def coverage_effect(status: str) -> str:
    if status == "fallback":
        return "last_good_copy"
    if status == "missing":
        return "omitted"
    return "included"


def _commit() -> str | None:
    return git_commit()


def _same_contract(previous: dict) -> bool:
    """False when the published release predates this output contract."""
    return (
        previous.get("schema_version") == SCHEMA_VERSION
        and previous.get("contract_sha256") == contract_sha256()
    )


def code_fingerprint() -> str:
    """Hash of data-producing SQL, seeds and Python ingest modules."""
    patterns = (
        "dbt/models/**/*.sql",
        "dbt/macros/**/*.sql",
        "dbt/seeds/**/*.csv",
        "dbt/snapshots/**/*.sql",
        "ingest/*.py",
    )
    paths: list[Path] = []
    for pattern in patterns:
        paths.extend(ROOT.glob(pattern))
    digest = hashlib.sha256()
    for path in sorted({p for p in paths if p.is_file()}):
        rel = path.relative_to(ROOT).as_posix()
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _build_env() -> dict[str, str]:
    env = {"python": platform.python_version()}
    for pkg in ("duckdb", "dbt-core", "dbt-duckdb", "pandas", "pyarrow"):
        try:
            env[pkg] = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            continue
    return env


def _can_skip_for_previous(previous: dict | None) -> bool:
    if not previous:
        return False
    if not _same_contract(previous):
        return False
    if previous.get("build_status") != "normal":
        return False
    return previous.get("code_fingerprint") == code_fingerprint()


def _build_id(built_at: str, commit: str | None) -> str:
    stamp = datetime.fromisoformat(built_at).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{(commit or 'local')[:7]}"


def _conflict_count(database: Path) -> int:
    if not database.exists():
        return 0
    connection = duckdb.connect(database.as_posix())
    try:
        found = connection.execute(
            """
            select count(*)
            from information_schema.tables
            where table_name = 'entity_conflict'
            """
        ).fetchone()[0]
        if not found:
            return 0
        return int(connection.execute("select count(*) from entity_conflict").fetchone()[0])
    finally:
        connection.close()


def repository() -> str:
    if os.environ.get("LOCATIONS_DATA_REPO"):
        return os.environ["LOCATIONS_DATA_REPO"]
    if os.environ.get("GITHUB_REPOSITORY"):
        return os.environ["GITHUB_REPOSITORY"]
    payload = json.loads((ROOT / "release.json").read_text(encoding="utf-8"))
    return payload["repo"]


def release_tag() -> str:
    payload = json.loads((ROOT / "release.json").read_text(encoding="utf-8"))
    return payload["tag"]


def _asset_url(name: str, tag: str | None = None) -> str:
    return f"https://github.com/{repository()}/releases/download/{tag or release_tag()}/{name}"


def _download_asset(session: requests.Session, name: str, dest: Path, tag: str | None = None) -> bool:
    response = session.get(_asset_url(name, tag), timeout=(30, 600), allow_redirects=True)
    if response.status_code == 404:
        dest.unlink(missing_ok=True)
        return False
    response.raise_for_status()
    if "text/html" in response.headers.get("Content-Type", ""):
        dest.unlink(missing_ok=True)
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(response.content)
    return True


def _latest_immutable_tag(session: requests.Session) -> str | None:
    """Find the newest complete immutable data-<build_id> release when data-latest is absent."""
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = session.get(
            f"https://api.github.com/repos/{repository()}/releases",
            params={"per_page": 20},
            headers=headers,
            timeout=(15, 60),
        )
        if response.status_code >= 400:
            return None
        releases = response.json()
    except (requests.RequestException, ValueError):
        return None
    required_assets = {"manifest.json", "location.parquet", "location_history.parquet"}
    mutable = release_tag()
    candidates: list[str] = []
    for rel in releases:
        tag = str(rel.get("tag_name") or "")
        if not tag.startswith("data-") or tag == mutable or rel.get("draft"):
            continue
        asset_names = {str(a.get("name") or "") for a in rel.get("assets") or []}
        if required_assets <= asset_names:
            candidates.append(tag)
    return max(candidates) if candidates else None


def resolve_previous(session: requests.Session) -> tuple[dict | None, str | None]:
    dest = PREVIOUS / "manifest.json"
    tag = release_tag()
    if _download_asset(session, "manifest.json", dest, tag):
        return json.loads(dest.read_text(encoding="utf-8")), tag
    fallback_tag = _latest_immutable_tag(session)
    if fallback_tag and _download_asset(session, "manifest.json", dest, fallback_tag):
        print(f"resolved previous release from immutable tag {fallback_tag}", flush=True)
        return json.loads(dest.read_text(encoding="utf-8")), fallback_tag
    print("no previous release", flush=True)
    return None, None


def previous_manifest(session: requests.Session) -> dict | None:
    manifest, _tag = resolve_previous(session)
    return manifest


def _previous_source(manifest: dict | None, key: str) -> dict | None:
    if not manifest:
        return None
    for item in manifest.get("sources", []):
        if item.get("key") == key:
            return item
    return None


def _previous_rows(manifest: dict | None, spec: SourceSpec) -> int | None:
    if not manifest:
        return None
    relative, _header = _product(spec)
    raw = (manifest.get("raw_counts") or {}).get(relative)
    if raw:
        return int(raw)
    old = _previous_source(manifest, spec.key)
    if old and old.get("rows"):
        return int(old["rows"])
    return None


def _same(spec: SourceSpec, remote: RemoteFile | None, old: dict | None) -> bool:
    if remote is None or old is None:
        return False
    if spec.kind in {"cqc", "nspl"}:
        return identity_unchanged(remote, old)
    return bool(remote.sha256) and old.get("sha256") == remote.sha256


def _placeholder(spec: SourceSpec) -> None:
    relative, header = _product(spec)
    dest = RAW / relative
    dest.parent.mkdir(parents=True, exist_ok=True)
    if spec.converter:
        fields = OUTPUT_FIELDS[spec.converter]
        with dest.open("w", encoding="utf-8", newline="") as handle:
            csv.DictWriter(handle, fieldnames=fields, lineterminator="\n").writeheader()
        return
    width = max(spec.minimum_columns, 1)
    dest.write_text(",".join([""] * width) + "\n", encoding="utf-8")


def _restore_spec(bundle: Path, spec: SourceSpec) -> bool:
    if not bundle.exists():
        return False
    with zipfile.ZipFile(bundle) as archive:
        names = set(archive.namelist())
        wanted = [name.replace("\\", "/") for name in spec.cache]
        if any(name not in names for name in wanted):
            return False
        for name in wanted:
            dest = RAW / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(archive.read(name))
    print(f"restored {spec.key} from the last good copy", flush=True)
    return True


V1_CACHE_COLUMNS = {
    "cqc/locations.csv": "cqc_location_id name ods_code postcode town address_1 address_2 brand_name provider_id provider_name care_home sector primary_category region_name local_authority_name valid_from dormant".split(),
    "cqc/deactivated_locations.csv": "cqc_location_id name ods_code postcode valid_from valid_to".split(),
    "ciw/services.csv": "service_urn name known_as service_type service_subtype address_1 address_2 address_3 town postcode local_authority provider_urn provider_name provider_type company_number charity_number provider_registered_on".split(),
}


def _write_cache(dest: Path, included_keys: set[str] | None = None) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    allowed: set[str] | None = None
    if included_keys is not None:
        allowed = {
            member
            for spec in SPECS
            if spec.key in included_keys
            for member in spec.cache
        }
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for relative in cache_members():
            if allowed is not None and relative not in allowed:
                continue
            path = RAW / relative
            if path.exists() and path.stat().st_size > 0:
                name = relative.replace("\\", "/")
                if name == "ons/postcodes.parquet":
                    from tempfile import TemporaryDirectory

                    with TemporaryDirectory(prefix="postcode-cache-", dir=dest.parent) as temporary:
                        public = Path(temporary) / "postcodes.parquet"
                        write_public_postcodes(path, public)
                        archive.write(public, name)
                elif fields := V1_CACHE_COLUMNS.get(name):
                    # Shared converters retain additional v2 evidence. The v1
                    # recovery cache keeps its original public column boundary.
                    from io import TextIOWrapper

                    with path.open(encoding="utf-8-sig", newline="") as source, \
                            archive.open(name, "w") as member, TextIOWrapper(member, encoding="utf-8", newline="") as output:
                        reader = csv.DictReader(source)
                        writer = csv.DictWriter(output, fieldnames=[f for f in fields if f in reader.fieldnames], extrasaction="ignore")
                        writer.writeheader()
                        writer.writerows(reader)
                else:
                    archive.write(path, name)
    print(f"wrote {dest.name}", flush=True)


def _remote_from_previous(spec: SourceSpec, old: dict | None) -> RemoteFile | None:
    if not old:
        return None
    return RemoteFile(
        key=spec.key,
        url=old.get("url") or "",
        publisher_date=old.get("publisher_date"),
        edition=old.get("edition"),
        modified=old.get("modified"),
        last_modified=old.get("last_modified"),
        etag=old.get("etag"),
        sha256=old.get("sha256"),
        size=old.get("bytes"),
    )


def _accept(spec: SourceSpec, remote: RemoteFile, previous: dict | None) -> Landed:
    rows = measure_source(RAW, spec)
    if not within_band(rows, _previous_rows(previous, spec), spec.row_band, spec.row_band_floor):
        raise ValidationError([
            f"{spec.key} rows moved outside {spec.row_band:.0%} of {_previous_rows(previous, spec)}"
        ])
    return Landed(spec, remote, "ok", rows=rows, checked_at=_timestamp())


def _fail(spec: SourceSpec, previous: dict | None, cache: Path, error: str) -> Landed:
    print(f"fallback {spec.key}: {error}", flush=True)
    old = _previous_source(previous, spec.key)
    if _restore_spec(cache, spec):
        try:
            rows = measure_source(RAW, spec)
        except ValidationError:
            rows = None
        stale = (old or {}).get("stale_since") or date.today().isoformat()
        return Landed(
            spec,
            _remote_from_previous(spec, old),
            "fallback",
            rows=rows,
            error=error,
            stale_since=stale,
            checked_at=_timestamp(),
        )
    if not spec.required:
        _placeholder(spec)
    return Landed(spec, None, "missing", error=error, checked_at=_timestamp())


def _source_record(item: Landed) -> dict:
    remote = item.remote
    return {
        "key": item.spec.key,
        "nation": item.spec.nation,
        "publisher": item.spec.publisher,
        "licence": ONS_LICENCE if item.spec.kind == "nspl" else OGL,
        "url": remote.url if remote else None,
        "publisher_date": remote.publisher_date if remote else None,
        "edition": remote.edition if remote else None,
        "modified": remote.modified if remote else None,
        "last_modified": remote.last_modified if remote else None,
        "etag": remote.etag if remote else None,
        "sha256": remote.sha256 if remote else None,
        "bytes": remote.size if remote else None,
        "rows": item.rows,
        "status": item.status,
        "stale_since": item.stale_since,
        "error": item.error,
        "checked_at": item.checked_at,
        "coverage_effect": coverage_effect(item.status),
    }


def _hospital_review() -> str | None:
    path = ROOT / "dbt" / "seeds" / "ni_hsc_hospitals.csv"
    if not path.exists():
        return None
    with path.open(encoding="utf-8", newline="") as handle:
        stamps = [row["checked_on"] for row in csv.DictReader(handle) if row.get("checked_on")]
    if not stamps:
        return None
    checked = datetime.strptime(min(stamps), "%Y-%m-%d").date()
    if (date.today() - checked).days <= 365:
        return None
    checked_label = checked.strftime("%d %B %Y").lstrip("0")
    return (
        f"The Northern Ireland hospital list was last checked on {checked_label} "
        "and is due a review."
    )


def _country_sentence() -> str:
    location = (MART / "location.parquet").as_posix()
    connection = duckdb.connect()
    try:
        pairs = connection.sql(
            f"""
            select country_name, count(*)
            from read_parquet('{location}')
            group by 1
            order by 2 desc
            """
        ).fetchall()
    finally:
        connection.close()
    parts = [f"{count:,} {country}" for country, count in pairs]
    return "Current sites: " + ", ".join(parts) + "."


def _notes(manifest: dict, landed: list[Landed]) -> str:
    stale = [item for item in landed if item.status == "fallback"]
    missing = [item for item in landed if item.status == "missing"]
    lines = [
        f"Location reference {manifest.get('build_id', '')} built {manifest['built_at']}.",
        f"Schema {manifest.get('schema_version', '')}. Status {manifest.get('build_status', '')}.",
        _country_sentence(),
    ]
    if manifest.get("bundle_sha256"):
        lines.append(f"Bundle sha256 {manifest['bundle_sha256']}.")
    if stale:
        names = ", ".join(f"{item.spec.publisher} ({item.spec.key})" for item in stale)
        lines.append(f"Stale sources, last good copy kept: {names}.")
    if missing:
        names = ", ".join(f"{item.spec.publisher} ({item.spec.key})" for item in missing)
        lines.append(f"Sources left out of this build: {names}.")
    review = _hospital_review()
    if review:
        lines.append(review)
    return " ".join(lines)


def _manifest(landed: list[Landed], raw_counts: dict, row_counts: dict, conflicts: int) -> dict:
    nspl = next((item.remote.edition for item in landed if item.spec.kind == "nspl" and item.remote), None)
    built_at = _timestamp()
    commit = _commit()
    return {
        "schema_version": SCHEMA_VERSION,
        "contract_sha256": contract_sha256(),
        "code_fingerprint": code_fingerprint(),
        "build_id": _build_id(built_at, commit),
        "built_at": built_at,
        "commit": commit,
        "worktree_dirty": worktree_dirty(),
        "repository": repository(),
        "data_scope": "current",
        "build_status": build_status({item.status for item in landed}),
        "nspl_edition": nspl,
        "build_env": _build_env(),
        "sources": [_source_record(item) for item in landed],
        "raw_counts": raw_counts,
        "row_counts": row_counts,
        "validation": {"conflicts": conflicts},
    }


def _finish(action: str, reason: str, report: dict, degraded: bool = False, stale: list[str] | None = None) -> None:
    write_json(STATUS, {
        "action": action,
        "reason": reason,
        "degraded": degraded,
        "stale": stale or [],
    })
    write_json(REPORT, report)
    print(f"{action}: {reason}", flush=True)


def _unchanged(
    session: requests.Session,
    previous: dict,
    force: bool,
    prelanded: dict[str, RemoteFile] | None = None,
) -> bool:
    """Skip the large files when every discovered source still matches."""
    if force:
        return False
    discovered: dict[str, RemoteFile] = {}
    for spec in SPECS:
        if spec.kind not in {"cqc", "nspl"}:
            continue
        try:
            discovered[spec.key] = discover_spec(session, spec)
        except Exception:
            return False
        if not identity_unchanged(discovered[spec.key], _previous_source(previous, spec.key)):
            return False
    for spec in SPECS:
        if spec.key in DATED:
            continue
        try:
            remote = land_spec(session, spec, refresh=True)
            measure_source(RAW, spec)
        except Exception:
            return False
        if prelanded is not None:
            prelanded[spec.key] = remote
        if not _same(spec, remote, _previous_source(previous, spec.key)):
            return False
    return True


def _land_and_prepare(session: requests.Session, spec: SourceSpec) -> RemoteFile:
    remote = land_spec(session, spec, refresh=True)
    if spec.kind == "cqc":
        prepare_cqc_file(spec.key, refresh=True)
    elif spec.kind == "nspl":
        prepare_nspl(refresh=True)
    return remote


def run(force: bool, reset_history: bool = False) -> None:
    session = http_session()
    previous, prev_tag = resolve_previous(session)
    cache = PREVIOUS / CACHE_NAME
    if prev_tag:
        _download_asset(session, CACHE_NAME, cache, prev_tag)
    prelanded: dict[str, RemoteFile] = {}
    if _can_skip_for_previous(previous) and _unchanged(session, previous, force, prelanded):
        _finish("skip", "sources unchanged", {"ok": True, "action": "skip", "reason": "sources unchanged"})
        return

    fetched: list[tuple[SourceSpec, RemoteFile | None, str | None]] = []
    for spec in SPECS:
        if spec.key in prelanded:
            fetched.append((spec, prelanded[spec.key], None))
            continue
        try:
            fetched.append((spec, _land_and_prepare(session, spec), None))
        except Exception as exc:
            fetched.append((spec, None, str(exc)))
    landed: list[Landed] = []
    for spec, remote, error in fetched:
        if error is not None or remote is None:
            landed.append(_fail(spec, previous, cache, error or "download failed"))
            continue
        try:
            landed.append(_accept(spec, remote, previous))
        except Exception as exc:
            landed.append(_fail(spec, previous, cache, str(exc)))
    fatal = [item for item in landed if item.status == "missing" and item.spec.required]
    if fatal:
        failures = [f"{item.spec.key}: {item.error}" for item in fatal]
        _finish("fail", "required sources failed", {"ok": False, "failures": failures})
        raise SystemExit(1)
    waived = {item.spec.key for item in landed if item.status == "missing"}
    try:
        raw_counts = validate_raw(RAW, waived)
    except ValidationError as exc:
        _finish("fail", "raw checks failed", {"ok": False, "failures": exc.failures})
        raise SystemExit(1) from exc

    history = PREVIOUS / "location_history.parquet"
    if prev_tag:
        _download_asset(session, "location_history.parquet", history, prev_tag)
    database = database_path(fixtures=False)
    for path in (database, Path(str(database) + ".wal")):
        path.unlink(missing_ok=True)
    restored = restore_history(database, history)
    if previous is not None and not restored and not reset_history:
        failures = ["previous location history could not be restored; pass --reset-history to start fresh"]
        _finish("fail", "history continuity failed", {"ok": False, "failures": failures})
        raise SystemExit(1)
    try:
        dbt_build(fixtures=False)
    except SystemExit as exc:
        _finish("fail", "dbt build failed", {"ok": False, "failures": [str(exc)]})
        raise
    export_history(database, MART / "location_history.parquet")
    nations = {}
    for item in landed:
        nations.setdefault(item.spec.nation, set()).add(item.status)
    waived_countries = {
        nation for nation, statuses in nations.items() if statuses == {"missing"}
    }
    try:
        row_counts = validate_marts(MART, previous, force, waived_countries)
    except ValidationError as exc:
        _finish("fail", "mart checks failed", {"ok": False, "failures": exc.failures})
        raise SystemExit(1) from exc
    if prev_tag:
        for name in (
            "location.parquet",
            "search_entity.parquet",
            "entity_site.parquet",
            "entity_identifier.parquet",
        ):
            _download_asset(session, name, PREVIOUS / name, prev_tag)
    manifest = _manifest(landed, raw_counts, row_counts, _conflict_count(database))
    try:
        manifest = publish_bundle(
            MART,
            manifest,
            PREVIOUS if (PREVIOUS / "location.parquet").exists() else None,
        )
    except ValidationError as exc:
        _finish("fail", "bundle checks failed", {"ok": False, "failures": exc.failures})
        raise SystemExit(1) from exc
    NOTES.write_text(_notes(manifest, landed) + "\n", encoding="utf-8")
    _write_cache(MART / CACHE_NAME, {item.spec.key for item in landed if item.status != "missing"})
    stale = [item.spec.key for item in landed if item.status != "ok"]
    _finish(
        "publish",
        "marts passed checks",
        {"ok": True, "action": "publish", "row_counts": row_counts, "failures": [], "stale": stale},
        degraded=bool(stale),
        stale=stale,
    )


def legacy_main() -> None:
    parser = argparse.ArgumentParser(description="Refresh and validate location data")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Rebuild even when sources are unchanged, and allow a large row-count change",
    )
    parser.add_argument(
        "--reset-history",
        action="store_true",
        help="Allow rebuilding without restoring the previous snapshot history",
    )
    args = parser.parse_args()
    try:
        run(
            force=args.force or _enabled("FORCE_REFRESH"),
            reset_history=args.reset_history or _enabled("RESET_HISTORY"),
        )
    except ValidationError as exc:
        _finish("fail", "checks failed", {"ok": False, "failures": exc.failures})
        raise SystemExit(1) from exc
    except SystemExit:
        raise
    except Exception as exc:
        _finish("fail", "refresh failed", {"ok": False, "failures": [str(exc)]})
        raise SystemExit(1) from exc


def main() -> None:
    from ingest.v2.refresh import main as prepare
    prepare()


if __name__ == "__main__":
    main()

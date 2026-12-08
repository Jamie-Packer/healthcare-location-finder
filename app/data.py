"""Discover and cache one verified reference build at a time."""

from contextlib import closing
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

import requests
import streamlit as st

from ingest.channel import digest
from ingest.v2.package import checked_asset, validate_manifest
from ingest.v2.release_io import READ_ERRORS, asset_url, bound_manifest, download, parse_pointer, pointer_url, repository

APP_VERSION = "0.5.0"
COLD_ASSETS = ("search_entity", "organisation", "member_filter", "location_group_export")
STALE_CACHE_WARNING = "Showing the last verified build. The channel could not be refreshed."


class ReleaseUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class Catalogue:
    root: Path
    manifest: dict
    manifest_sha256: str
    release_tag: str | None = None
    repo: str | None = None
    stale: bool = False

    def asset(self, table):
        return verified_asset(self.root, self.manifest_sha256, table, self.release_tag, self.repo)


def _stat_stamp(path):
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_size, info.st_mtime_ns, info.st_ino)


@st.cache_resource(show_spinner=False)
def _verified_asset_cached(root, manifest_sha, table, release_tag, repo, manifest_stamp, file_stamp):
    raw = (root / "manifest.json").read_bytes()
    if digest(raw) != manifest_sha:
        raise ValueError("Cached manifest has changed")
    m = json.loads(raw)
    name = table + ".parquet"
    record = m["assets"][name]
    path = root / name
    try:
        checked_asset(path, record)
    except ValueError:
        if not release_tag:
            raise
        with requests.Session() as session:
            download(session, asset_url(repo, release_tag, name), path, expected=record)
    return path


def verified_asset(root, manifest_sha, table, release_tag=None, repo=None):
    return _verified_asset_cached(
        root,
        manifest_sha,
        table,
        release_tag,
        repo,
        _stat_stamp(root / "manifest.json"),
        _stat_stamp(root / (table + ".parquet")),
    )


def cache_dir():
    default = Path.home() / ".cache" / "healthcare-location-reference" / "v2"
    return Path(os.environ.get("LOCATIONS_CACHE_DIR", default)).resolve()


def local_catalogue(root):
    raw = (root / "manifest.json").read_bytes()
    m = json.loads(raw)
    validate_manifest(m)
    catalogue = Catalogue(root, m, digest(raw))
    for name in COLD_ASSETS:
        catalogue.asset(name)
    return catalogue


def cached_binding(db):
    row = db.execute("select pointer from channel where singleton=1").fetchone()
    if row is None:
        return None, None
    raw = row[0]
    pointer = parse_pointer(raw, supported=False)
    return raw, (pointer["promotion_sequence"], digest(raw))


def from_binding(cache, repo, raw):
    pointer = parse_pointer(raw)
    root = cache / pointer["manifest_sha256"][:24]
    m = bound_manifest((root / "manifest.json").read_bytes(), pointer)
    return Catalogue(root, m, pointer["manifest_sha256"], pointer["immutable_release_tag"], repo)


def update(cache, repo, session):
    # Each release lives in a content-addressed directory. Install selected files
    # before committing the accepted pointer and sequence in a single transaction.
    cache.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(cache / "channel.sqlite", timeout=30)) as db:
        db.execute("""create table if not exists channel(
            singleton integer primary key check(singleton=1), pointer blob not null)""")
        try:
            with TemporaryDirectory(prefix=".channel-", dir=cache) as tmp:
                staging = Path(tmp)
                scratch = staging / "channel.json"
                download(session, pointer_url(repo), scratch, max_bytes=16_384)
                raw = scratch.read_bytes()
                _, high_water = cached_binding(db)
                pointer = parse_pointer(raw, high_water)
                # Short local directory names also work with Windows cache
                # roots. The full manifest digest is verified on every bind.
                root = cache / pointer["manifest_sha256"][:24]
                root.mkdir(exist_ok=True)
                manifest_path = root / "manifest.json"
                pending = []
                try:
                    m = bound_manifest(manifest_path.read_bytes(), pointer)
                except READ_ERRORS:
                    download(session, asset_url(repo, pointer["immutable_release_tag"], "manifest.json"),
                             staging / manifest_path.name, max_bytes=2_000_000)
                    staged = staging / manifest_path.name
                    m = bound_manifest(staged.read_bytes(), pointer)
                    pending.append((staged, manifest_path))
                for table in COLD_ASSETS:
                    name = table + ".parquet"
                    path = root / name
                    record = m["assets"][name]
                    try:
                        checked_asset(path, record)
                    except ValueError:
                        download(session, asset_url(repo, pointer["immutable_release_tag"], name),
                                 staging / name, expected=record)
                        pending.append((staging / name, path))
                db.execute("begin immediate")
                _, high_water = cached_binding(db)
                parse_pointer(raw, high_water)
                for staged, destination in reversed(pending):
                    staged.replace(destination)
                db.execute("insert or replace into channel values (1,?)", (raw,))
                db.commit()
                return from_binding(cache, repo, raw)
        except READ_ERRORS as failure:
            db.rollback()
            try:
                raw, _ = cached_binding(db)
                if raw is not None:
                    catalogue = from_binding(cache, repo, raw)
                    for table in COLD_ASSETS:
                        name = table + ".parquet"
                        checked_asset(catalogue.root / name, catalogue.manifest["assets"][name])
                    return replace(catalogue, stale=True)
            except READ_ERRORS:
                pass
            raise ReleaseUnavailable("The reference catalogue is currently unavailable.") from failure


@st.cache_resource(ttl=300, show_spinner="Checking the reference catalogue…")
def published_catalogue(cache, repo):
    with requests.Session() as session:
        return update(cache, repo, session)


def ensure_data():
    path = os.getenv("LOCATIONS_MART_DIR")
    try:
        if path:
            return local_catalogue(Path(path).resolve())
        return published_catalogue(cache_dir(), repository())
    except READ_ERRORS + (sqlite3.Error,) as exc:
        raise ReleaseUnavailable("The configured reference catalogue is unavailable or incompatible.") from exc


def currency(catalogue):
    manifest = catalogue.manifest
    return (f"Evaluated {manifest['evaluation_date']} UTC · Source lookups {manifest['enrichment_state']} "
            f"· Build {manifest['build_id']}")

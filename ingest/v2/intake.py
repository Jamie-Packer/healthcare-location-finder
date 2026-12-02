"""Required-core profile, vetted source acquisition and last-good restoration."""

from datetime import date, datetime, timezone
from pathlib import Path
import shutil
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import zipfile

import duckdb
import requests

from ingest.download import land_spec, prepare_cqc_file, prepare_nspl, sha256_file
from ingest.registry import SPECS
from ingest.sources import CQC_DEACTIVATED
from ingest.validate import ValidationError, measure_source, within_band
from .package import checked_asset
from .products import (
    LOOKUPS, LOOKUP_VERSION, PRODUCTS, PROJECTION_VERSION, projection_path, project_file, read_projection,
)

OGL = "https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/"
MAINTAINED = "maintained/ni_hsc_hospitals"


def products_for(spec):
    if spec.kind == "nspl":
        return tuple(p for p in LOOKUPS if p.startswith("ons/"))
    return (spec.cache[0].rsplit(".", 1)[0],)


REGISTRY = {product: spec for spec in SPECS for product in products_for(spec)}
REQUIRED = {product for product, spec in REGISTRY.items() if spec.key != CQC_DEACTIVATED} | {MAINTAINED}
# Age is measured from a successful check of the corresponding product.
CACHE_DAYS = {spec.key: 28 for spec in SPECS}


def version(product):
    return LOOKUP_VERSION if product in LOOKUPS else PROJECTION_VERSION


def prior_sources(manifest):
    return {r["product"]:r for r in manifest.get("sources", [])} if manifest else {}


def public_locator(url):
    value = urlsplit(url)
    if value.scheme != "https" or not value.hostname or value.username or value.password:
        return None
    query = urlencode([(k,v) for k,v in parse_qsl(value.query) if k in ("report","_format")])
    return urlunsplit(("https",value.hostname,value.path,query,""))


def cached_inputs(cache, manifest, output):
    """Restore only files bound to this compatible manifest and known product registry."""
    if not cache:
        return
    checked_asset(cache, manifest["assets"]["source-cache.zip"])
    expected = manifest["cache_members"]
    known = {projection_path(p) for p in (*PRODUCTS, *LOOKUPS)} | {"ord-artifact.json"}
    with zipfile.ZipFile(cache) as bundle:
        if set(bundle.namelist()) != expected.keys() or len(bundle.namelist()) != len(expected) or not expected.keys() <= known:
            raise ValueError("Invalid source cache inventory")
        for name, record in expected.items():
            if bundle.getinfo(name).file_size != record["bytes"]:
                raise ValueError("Invalid source cache member size")
            path = Path(bundle.extract(name, output))
            checked_asset(path, record)


def registry_shape(product, row_count, raw_count, fixtures=False):
    if fixtures:
        return
    if product in ("ods/epraccur", "ods/wlhbsite"):
        minimum = {"ods/epraccur": 400, "ods/wlhbsite": 500}[product]
    elif product.startswith("ons/names/"):
        minimum = 1
    elif product == MAINTAINED:
        minimum = 1
    else:
        minimum = REGISTRY[product].minimum_rows
    if row_count < minimum:
        raise ValueError(f"{product} has {row_count:,} retained rows. Expected at least {minimum:,}.")


def valid_prior(path, product, row, today):
    checked = row.get("last_success_at")
    if (not path.is_file() or row.get("projection_version") != version(product)
            or not checked or not 0 <= (today-date.fromisoformat(checked[:10])).days <= CACHE_DAYS[REGISTRY[product].key]):
        return False
    if product in LOOKUPS:
        with duckdb.connect() as db:
            count = db.execute("select count(*) from read_parquet(?)",[path.as_posix()]).fetchall()[0][0]
    else:
        count = sum(1 for _ in read_projection(path, product))
    registry_shape(product,count,row.get("raw_rows"))
    return count == row["rows"]


def land(session, spec, raw, projected, prior, today):
    item = land_spec(session, spec, refresh=True, today=today, raw=raw)
    if spec.kind == "cqc":
        prepare_cqc_file(spec.key, refresh=True, raw=raw)
    elif spec.kind == "nspl":
        prepare_nspl(refresh=True, raw=raw)
    count = measure_source(raw, spec)
    old_count = next((prior.get(p, {}).get("raw_rows") for p in products_for(spec)), None)
    if not within_band(count, old_count, spec.row_band, spec.row_band_floor):
        raise ValueError("Source row count is outside the expected range")
    now = datetime.now(timezone.utc).isoformat()
    rows = {}
    for product in products_for(spec):
        if product in LOOKUPS:
            path = raw / (product + (".parquet" if product == "ons/postcodes" else ".csv"))
            if not path.is_file() or path.stat().st_size == 0:
                raise ValueError(f"Missing lookup for {product}")
        else:
            retained = project_file(raw, product, projected / projection_path(product))
            registry_shape(product,retained,count)
        rows[product] = dict(state="included", source_key=spec.key, raw_rows=count, last_success_at=now,
                             checked_at=now, failure_reason=None, source_url=public_locator(item.url),
                             upstream_sha256=item.raw_sha256 or item.sha256, upstream_bytes=item.raw_bytes or item.size,
                             publisher=spec.publisher, licence_url=OGL,
                             published_date=item.publisher_date, upstream_edition=item.edition,
                             last_modified=item.last_modified, projection_version=version(product))
    return rows


def acquire(session, raw, projected, previous, last_good, today):
    ledger = {}
    prior = prior_sources(previous)
    for spec in SPECS:
        try:
            ledger.update(land(session,spec,raw,projected,prior,today))
        except (OSError,ValueError,RuntimeError,UnicodeError,ValidationError,duckdb.Error,
                requests.RequestException,zipfile.BadZipFile) as exc:
            checked = datetime.now(timezone.utc).isoformat()
            products = products_for(spec)
            # Restore all members of an acquisition together, including lookup names.
            can_restore = False
            try:
                can_restore = all(valid_prior(last_good/projection_path(p),p,prior.get(p,{}),today) for p in products)
            except (OSError, ValueError, KeyError, TypeError, duckdb.Error):
                pass
            for p in products:
                if can_restore:
                    dest = projected/projection_path(p)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(last_good/projection_path(p),dest)
                ledger[p] = {
                    **(prior[p] if can_restore else {}),
                    "state":"cached" if can_restore else "omitted",
                    "source_key":spec.key,"checked_at":checked,"failure_reason":type(exc).__name__,
                    "projection_version":version(p),"publisher":spec.publisher,"licence_url":OGL,
                }
                print(f"{p}: {ledger[p]['state']} ({type(exc).__name__})", flush=True)
    missing = sorted(p for p in REQUIRED - {MAINTAINED} if ledger[p]["state"] == "omitted")
    if missing:
        raise ValueError("Required products unavailable: " + ", ".join(missing))
    return ledger

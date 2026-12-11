"""Required-core profile, vetted source acquisition and last-good restoration."""

from datetime import date, datetime, timezone
from pathlib import Path
import shutil
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import duckdb

from ingest.download import land_spec, prepare_cqc_file, prepare_nspl
from ingest.registry import SPECS
from ingest.sources import CQC_DEACTIVATED
from ingest.geography import ONS_LICENCE
from ingest.validate import ValidationError, measure_source, within_band
from .errors import PipelineError, failure_detail
from .package import checked_asset, verify_cache
from .products import (
    LOOKUPS, LOOKUP_FIELDS, LOOKUP_VERSION, PROJECTION_VERSION, projection_path, project_file, read_projection,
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


def freshness_policy():
    from .bridge import AGE_DAYS, PRODUCT

    return {
        **{p: {"maximum_success_age_days": CACHE_DAYS[spec.key]} for p, spec in REGISTRY.items()},
        MAINTAINED: {"basis": "maintained_snapshot"},
        PRODUCT: {"maximum_success_age_days": AGE_DAYS},
    }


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
    verify_cache(cache, manifest, output)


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
        raise PipelineError(f"{product} has {row_count:,} retained rows. Expected at least {minimum:,}.")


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


def validate_lookup(path, product, raw_count):
    from .storage import literal

    source = (f"read_parquet({literal(path)})" if path.suffix == ".parquet" else
              f"read_csv({literal(path)},all_varchar=true,header=true)")
    with duckdb.connect() as db:
        supplied = {row[0] for row in db.execute("describe select * from " + source).fetchall()}
        missing = set(LOOKUP_FIELDS[product].split(",")) - supplied
        if missing:
            raise PipelineError(f"{product} missing evidence columns: " + ", ".join(sorted(missing)))
        count = db.execute("select count(*) from " + source).fetchone()[0]
    registry_shape(product, count, raw_count)


def land(session, spec, raw, projected, prior, today, overrides=None):
    item = land_spec(session, spec, refresh=True, today=today, raw=raw)
    if spec.kind == "cqc":
        prepare_cqc_file(spec.key, refresh=True, raw=raw)
    elif spec.kind == "nspl":
        prepare_nspl(refresh=True, raw=raw)
    try:
        count = measure_source(raw, spec)
    except ValidationError as exc:
        # This validator constructs messages from registered paths, column
        # names and counts, without interpolating payload rows or HTTP text.
        raise PipelineError(str(exc)) from None
    old_count = next((prior.get(p, {}).get("raw_rows") for p in products_for(spec)), None)
    overrides = overrides or {}
    override = all(p in overrides for p in products_for(spec))
    if not override and not within_band(count, old_count, spec.row_band, spec.row_band_floor):
        raise PipelineError(f"Source row count outside the expected range: {old_count} -> {count} "
                            f"(band {spec.row_band:.0%}, floor {spec.row_band_floor})")
    now = datetime.now(timezone.utc).isoformat()
    rows = {}
    for product in products_for(spec):
        if product in LOOKUPS:
            path = raw / (product + (".parquet" if product == "ons/postcodes" else ".csv"))
            if not path.is_file() or path.stat().st_size == 0:
                raise PipelineError(f"Missing lookup for {product}")
            validate_lookup(path, product, count)
        else:
            retained = project_file(raw, product, projected / projection_path(product), require_evidence=True)
            registry_shape(product,retained,count)
        rows[product] = dict(state="included", source_key=spec.key, raw_rows=count, last_success_at=now,
                             checked_at=now, failure_reason=None, source_url=public_locator(item.url),
                             upstream_sha256=item.raw_sha256 or item.sha256, upstream_bytes=item.raw_bytes or item.size,
                             publisher=spec.publisher, licence_url=ONS_LICENCE if spec.kind == "nspl" else OGL,
                             published_date=item.publisher_date, upstream_edition=item.edition,
                             last_modified=item.last_modified, projection_version=version(product),
                             band_override=bool(product in overrides), override_reason=overrides.get(product))
    return rows


def acquire(session, raw, projected, previous, last_good, today, *, overrides=None, diagnostics=None):
    ledger = {}
    prior = prior_sources(previous)
    for spec in SPECS:
        try:
            kwargs = {"overrides": overrides} if overrides else {}
            ledger.update(land(session,spec,raw,projected,prior,today,**kwargs))
        except Exception as exc:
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
                    "failure_detail":f"{p}: {failure_detail(exc)}",
                    "band_override":False,"override_reason":None,
                    "projection_version":version(p),"publisher":spec.publisher,
                    "licence_url":ONS_LICENCE if spec.kind == "nspl" else OGL,
                }
                print(f"{p}: {ledger[p]['state']} ({failure_detail(exc)})", flush=True)
    if diagnostics:
        from .package import write_json
        write_json(diagnostics, {"action":"acquired", "sources":[{"product":p, **r} for p,r in ledger.items()]})
    missing = sorted(p for p in REQUIRED - {MAINTAINED} if ledger[p]["state"] == "omitted")
    if missing:
        raise PipelineError("Required products unavailable: " + ", ".join(missing))
    return ledger

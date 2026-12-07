"""Download public register files into data/raw.

ODS predefined reports, CQC location spreadsheets, and the ONS National
Statistics Postcode Lookup. Raw files stay out of git.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import re
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import duckdb
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from ingest.cqc_spreadsheet import ACTIVE_COLUMNS, DEACTIVATED_COLUMNS, convert_locations
from ingest.convert import CONVERTERS
from ingest.registry import SPECS, SourceSpec
from ingest.sources import (
    CQC_ACTIVE,
    CQC_DEACTIVATED,
    NSPL_KEY,
    ODS,
    RemoteFile,
    canonical_name_indexes,
    ckan_latest,
    discover_care_inspectorate,
    discover_ciw,
    discover_cqc,
    discover_nspl,
    discover_rqia,
    pick_postcode_columns,
)

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
NAME_CODES = ("CTRY", "CTY", "ICB", "LAD", "RGN", "SICBL")


def http_session() -> requests.Session:
    retry = Retry(
        total=5,
        connect=5,
        read=5,
        backoff_factor=1,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET", "HEAD"]),
        raise_on_status=False,
    )
    session = requests.Session()
    session.headers["User-Agent"] = "healthcare-location-reference/0.2"
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_file(
    session: requests.Session,
    url: str,
    dest: Path,
    minimum: int,
    refresh: bool,
) -> tuple[str, int, str | None, str | None]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    label = dest.relative_to(ROOT) if dest.is_relative_to(ROOT) else dest.name
    if dest.exists() and dest.stat().st_size >= minimum and not refresh:
        print(f"skip {label}", flush=True)
        return sha256_file(dest), dest.stat().st_size, None, None
    print(f"get  {label}", flush=True)
    partial = dest.with_suffix(dest.suffix + ".part")
    try:
        with session.get(url, stream=True, timeout=(30, 600)) as response:
            response.raise_for_status()
            content_type = response.headers.get("Content-Type", "")
            if "text/html" in content_type:
                raise RuntimeError(f"{url} returned HTML instead of a data file")
            last_modified = response.headers.get("Last-Modified")
            etag = response.headers.get("ETag")
            with partial.open("wb") as handle:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        handle.write(chunk)
        size = partial.stat().st_size
        if size < minimum:
            raise RuntimeError(f"{dest.name} is {size} bytes, below {minimum}")
        partial.replace(dest)
    except Exception:
        partial.unlink(missing_ok=True)
        raise
    return sha256_file(dest), dest.stat().st_size, etag, last_modified


def apply_download(
    session: requests.Session,
    item: RemoteFile,
    refresh: bool,
    minimum: int,
    raw: Path | None = None,
) -> RemoteFile:
    digest, size, etag, modified = download_file(
        session,
        item.url,
        (raw or RAW) / item.key,
        minimum,
        refresh,
    )
    item.sha256 = digest
    item.size = size
    item.etag = etag or item.etag
    item.last_modified = modified or item.last_modified
    return item


def prepare_cqc_file(key: str, refresh: bool, raw: Path | None = None) -> None:
    raw = raw or RAW
    outputs = {
        CQC_ACTIVE: (raw / CQC_ACTIVE, raw / "cqc" / "locations.csv", ACTIVE_COLUMNS),
        CQC_DEACTIVATED: (raw / CQC_DEACTIVATED, raw / "cqc" / "deactivated_locations.csv", DEACTIVATED_COLUMNS),
    }
    source, dest, columns = outputs[key]
    if dest.exists() and dest.stat().st_size > 0 and not refresh:
        print(f"skip {dest.name}", flush=True)
        return
    print(f"convert {source.name}", flush=True)
    count = convert_locations(source, dest, columns)
    print(f"wrote {dest.name} ({count} rows)", flush=True)


def prepare_cqc(refresh: bool) -> None:
    for key in (CQC_ACTIVE, CQC_DEACTIVATED):
        prepare_cqc_file(key, refresh)


def _name_code(member: str) -> str | None:
    base = member.split("/")[-1]
    for code in NAME_CODES:
        if base.startswith(code + " "):
            return code
    return None


def postcode_member(names: list[str]) -> str:
    matches = [name for name in names if re.search(r"(^|/)NSPL_.*_UK\.csv$", name)]
    preferred = [name for name in matches if "/Data/" in f"/{name}"]
    chosen = preferred or matches
    if len(chosen) != 1:
        raise RuntimeError(f"Expected one UK postcode file, found {chosen}")
    return chosen[0]


def rewrite_name_csv(text: str) -> str:
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        raise RuntimeError("Geography name file is empty")
    indexes = canonical_name_indexes(rows[0])
    fields = ["code", "name"] + (["ods_code"] if "ods_code" in indexes else [])
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    for row in rows[1:]:
        if not any(cell.strip() for cell in row):
            continue
        record = {
            field: row[indexes[field]].strip() if indexes[field] < len(row) else ""
            for field in fields
        }
        if record["code"] and record["name"]:
            writer.writerow(record)
    return buffer.getvalue()


def _extract_names(bundle: zipfile.ZipFile, refresh: bool, raw: Path | None = None) -> None:
    dest_dir = (raw or RAW) / "ons" / "names"
    dest_dir.mkdir(parents=True, exist_ok=True)
    for name in bundle.namelist():
        code = _name_code(name)
        if code is None or not name.endswith(".csv"):
            continue
        dest = dest_dir / f"{code}.csv"
        if dest.exists() and dest.stat().st_size > 0 and not refresh:
            continue
        text = bundle.read(name).decode("utf-8-sig")
        dest.write_text(rewrite_name_csv(text), encoding="utf-8")
        print(f"wrote {dest.name}", flush=True)


def _header(path: Path) -> list[str]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return next(csv.reader(handle))


def build_postcode_parquet(extracted: Path, parquet: Path) -> None:
    from ingest.geography import public_postcodes

    header = _header(extracted)
    lookup = {name.lower(): name for name in header}
    if missing := {"pcds", "doterm"} - lookup.keys():
        from ingest.v2.errors import SourceSchemaError
        raise SourceSchemaError("Postcode file is missing columns: " + ", ".join(sorted(missing)))
    columns = pick_postcode_columns(header)
    doterm = lookup["doterm"]
    order = f"case when \"{doterm}\" is null or \"{doterm}\" = '' then 0 else 1 end"
    selects = [
        f"upper(replace(\"{lookup['pcds']}\", ' ', '')) as postcode_compact",
    ]
    for alias, source in columns.items():
        selects.append(f"nullif(\"{source}\", '') as {alias}")
    selects.append(
        f"case when \"{doterm}\" is null or \"{doterm}\" = '' then false else true end as terminated"
    )
    print("build postcode parquet", flush=True)
    duckdb.sql(
        f"""
        copy (
            select {", ".join(selects)}
            from read_csv(
                '{extracted.as_posix()}',
                header = true,
                all_varchar = true,
                quote = '"',
                escape = '"',
                delim = ','
            )
            where \"{lookup['pcds']}\" is not null and \"{lookup['pcds']}\" <> ''
              and {public_postcodes('"' + lookup['pcds'] + '"')}
            qualify row_number() over (
                partition by upper(replace(\"{lookup['pcds']}\", ' ', ''))
                order by {order}
            ) = 1
        ) to '{parquet.as_posix()}' (format parquet)
        """
    )
    print(f"wrote {parquet.name}", flush=True)


def prepare_nspl(refresh: bool, raw: Path | None = None) -> None:
    raw = raw or RAW
    archive = raw / NSPL_KEY
    parquet = raw / "ons" / "postcodes.parquet"
    with zipfile.ZipFile(archive) as bundle:
        _extract_names(bundle, refresh, raw)
        if parquet.exists() and parquet.stat().st_size > 0 and not refresh:
            print(f"skip {parquet.name}", flush=True)
            return
        member = postcode_member(bundle.namelist())
        extracted = raw / "ons" / Path(member).name
        if not extracted.exists() or refresh:
            print("unzip postcode directory", flush=True)
            import shutil
            with bundle.open(member) as source, extracted.open("wb") as dest:
                shutil.copyfileobj(source, dest)
    build_postcode_parquet(extracted, parquet)
    extracted.unlink(missing_ok=True)


def discover_spec(session: requests.Session, spec: SourceSpec, today=None) -> RemoteFile:
    if spec.kind == "ods":
        return RemoteFile(key=spec.key, url=ODS.format(report=spec.report))
    if spec.kind == "cqc":
        return discover_cqc(session, today, wanted=spec.key)[spec.key]
    if spec.kind == "nspl":
        return discover_nspl(session)
    if spec.kind == "ckan":
        return ckan_latest(session, spec.ckan_base or "", spec.ckan_package or "", spec.ckan_pattern or "", spec.key)
    if spec.kind == "page" and spec.converter == "care_inspectorate":
        return discover_care_inspectorate(session, spec.key)
    if spec.kind == "page" and spec.converter == "rqia":
        return discover_rqia(session, spec.key)
    if spec.kind == "direct":
        return discover_ciw(spec.key)
    raise RuntimeError(f"No discovery for {spec.key}")


def land_spec(session: requests.Session, spec: SourceSpec, refresh: bool, today=None, raw: Path | None = None) -> RemoteFile:
    """Download one source. Converter outputs drop person columns."""
    raw = raw or RAW
    output = raw / spec.key
    if spec.converter and output.exists() and output.stat().st_size > 0 and not refresh:
        print(f"skip {spec.key}", flush=True)
        item = RemoteFile(key=spec.key, url="")
        item.sha256 = sha256_file(output)
        item.size = output.stat().st_size
        return item
    item = discover_spec(session, spec, today)
    if not spec.converter:
        return apply_download(session, item, refresh, spec.minimum_bytes, raw)
    suffix = Path(urlparse(item.url).path).suffix.lower() or ".bin"
    incoming = raw / "_incoming" / f"{Path(spec.key).stem}{suffix}"
    raw_hash, raw_bytes, etag, modified = download_file(session, item.url, incoming, spec.minimum_bytes, True)
    try:
        count = CONVERTERS[spec.converter](incoming, output)
    finally:
        incoming.unlink(missing_ok=True)
    print(f"wrote {spec.key} ({count} rows)", flush=True)
    item.sha256 = sha256_file(output)
    item.size = output.stat().st_size
    item.etag = etag
    item.last_modified = modified
    item.raw_sha256 = raw_hash
    item.raw_bytes = raw_bytes
    return item


def fetch_all(session: requests.Session, refresh: bool, today=None) -> dict[str, RemoteFile]:
    found = {spec.key: land_spec(session, spec, refresh, today) for spec in SPECS}
    prepare_cqc(refresh)
    prepare_nspl(refresh)
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description="Download public location registers")
    parser.add_argument("--refresh", action="store_true", help="Download again even if present")
    args = parser.parse_args()
    fetch_all(http_session(), args.refresh)


if __name__ == "__main__":
    main()

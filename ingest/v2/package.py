"""Create and independently reimport the typed release package."""

from datetime import datetime, timezone
import hashlib
import json
import re
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import zipfile
import duckdb

from ingest.channel import SHA256, release_tag
from ingest.contract import attribution_markdown
from ingest.download import sha256_file
from ingest.geography import POSTCODE_POLICY, public_postcodes
from .errors import PipelineError
from .checks import reject, validate
from .metadata_schema import verify_json
from .schema import ASSETS, CONDITIONS, VERSION, TABLES, METADATA, INTERFACES, SQL_TYPES, columns, references, primary, fingerprint, enum_values
from .stage import connect
from .storage import literal
from .serving_checks import verify_interfaces
from .eligibility import (current_organisations, observation_eligibility, freshness_context,
                          linked_assertions, verify_relationship_eligibility)

def write_json(path,value):
    path.write_text(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(",",":"),allow_nan=False)+"\n",encoding="utf-8",newline="\n")


def dictionary():
    lines=["# Healthcare reference catalogue","",f"Schema {VERSION}. The first column is the primary key of each base table.",
           "T is text, I is a signed 64-bit integer, B is boolean and D is a calendar date. An exclamation mark denotes a required value.",""]
    descriptions = {**CONDITIONS, "entity_changes": (
        "The ec1 key binds the previous build, current build, record type, record ID, change kind and change reason in that order. "
        "Each introduced or absent comparison identity has one event. Its fingerprint hashes the ordered reason and domain fingerprint pairs. "
        "For identities present in both builds, each changed domain has its own event.")}
    interface_names = {version: name for name, version in ASSETS.items()}
    for table in [*TABLES,*INTERFACES]:
        description = descriptions.get(table) or descriptions.get(interface_names.get(table, ""), "")
        lines.extend([f"## {table}","",description,"",
                      "| Field | Type | References | Allowed values |","|---|---|---|---|"])
        fks=references(table) if table in TABLES else {}
        lines.extend(f"| {n} | {t} | {fks.get(n,'')} | {', '.join(enum_values(table,n))} |" for n,t in columns(table))
        lines.append("")
    return "\n".join(lines)


def asset(path):
    return dict(bytes=path.stat().st_size,sha256=sha256_file(path))


def write_zip(path, files):
    with zipfile.ZipFile(path,"x",zipfile.ZIP_DEFLATED,compresslevel=3,allowZip64=True) as out:
        for name,file in sorted(files.items()):
            out.write(file,name)


def checked_asset(path,record):
    if not path.is_file() or asset(path)!={"sha256":record["sha256"],"bytes":record["bytes"]}:
        raise PipelineError(f"Asset verification failed for {path.name}")


def export(db, work, out, manifest, diff):
    validate(db)
    out.mkdir(parents=True, exist_ok=False)
    manifest.update(schema_version=VERSION, contract_sha256=fingerprint(), tables={}, assets={},
                    serving=ASSETS, comparison_kind=diff["comparison_kind"], validation_result="passed")
    for table in (*TABLES, *ASSETS):
        path = out / (table + ".parquet")
        order = primary(table) if table in TABLES else {
            "reference_term": "reference_term_id",
            "group_member_detail": "location_group_id,source_record_id,detail_kind,evidence_id,value_text,native_label",
            "location_group_export": "location_group_id",
            "member_filter": "location_group_id,source_record_id,facet,evidence_id",
        }[table]
        print("Exporting", table, flush=True)
        db.execute(f"copy (select * from {table} order by {order}) to {literal(path)} (format parquet,compression zstd)")
        manifest["assets"][path.name] = asset(path)
        if table in TABLES:
            manifest["tables"][table] = dict(rows=db.execute(f"select count(*) from {table}").fetchone()[0],
                                              columns=columns(table))
    write_json(out/"release_diff.json", diff)
    shutil.copyfile(work/"acquisition_status.json", out/"acquisition_status.json")
    (out/"data_dictionary.md").write_text(dictionary(), encoding="utf-8")
    (out/"ATTRIBUTION.md").write_text(attribution_markdown(int(manifest["built_at"][:4])), encoding="utf-8")
    from ingest.geography import POSTCODE_COVERAGE
    (out/"coverage.md").write_text("# Source coverage\n\n" + POSTCODE_COVERAGE + "\n\n" + "\n".join(
        f"- {p['product']}: {p['state']}, {p['rows']:,} rows." for p in manifest["sources"]
    ) + "\n\nOptional organisation data availability: " + manifest["enrichment_state"] + ".\n"
      + "\n".join(f"- {reason}" for reason in manifest.get("degradation_reasons", [])) + "\n", encoding="utf-8")
    manifest["metadata"] = {name: asset(out/name) for name in METADATA}
    cache = work/"cache"
    cache_files = {p.relative_to(cache).as_posix(): p for p in cache.rglob("*") if p.is_file()}
    manifest["cache_members"] = {name: asset(path) for name, path in cache_files.items()}
    write_zip(out/"source-cache.zip", cache_files)
    manifest["assets"]["source-cache.zip"] = asset(out/"source-cache.zip")
    write_json(out/"manifest.json", manifest)
    return manifest


def validate_manifest(m):
    if m["schema_version"]!=VERSION or m["contract_sha256"]!=fingerprint():
        raise PipelineError("Unsupported reference contract")
    release_tag(m["build_id"],"preview")
    try:
        built_at = datetime.fromisoformat(m.get("built_at"))
    except (TypeError, ValueError) as exc:
        raise PipelineError("Invalid build timestamp") from exc
    if built_at.utcoffset() != timezone.utc.utcoffset(None):
        raise PipelineError("Build timestamp must be UTC")
    if m.get("evaluation_date") != built_at.date().isoformat():
        raise PipelineError("Evaluation date differs from the UTC build date")
    if set(m["tables"])!=set(TABLES) or m["serving"]!=ASSETS:
        raise PipelineError("Unexpected table inventory")
    if set(m["assets"])!={t+".parquet" for t in [*TABLES,*ASSETS]}|{"source-cache.zip"}:
        raise PipelineError("Unexpected asset inventory")
    if set(m["metadata"])!=set(METADATA) or m["validation_result"]!="passed":
        raise PipelineError("Invalid release metadata")
    if not re.fullmatch(r"[0-9a-f]{40}",m["commit"]) or type(m["worktree_dirty"]) is not bool:
        raise PipelineError("Invalid source provenance")
    if (type(m["required_core_complete"]) is not bool or m["data_scope"] not in ("fixture","full")
            or m.get("acquisition_mode") not in ("checked", "pinned")):
        raise PipelineError("Invalid coverage manifest")
    from .intake import freshness_policy
    if m.get("freshness_policy") != freshness_policy():
        raise PipelineError("Invalid product freshness policy")
    for record in [*m["assets"].values(),*m["metadata"].values(),*m["cache_members"].values()]:
        if (set(record)!={"sha256","bytes"} or type(record["bytes"]) is not int or record["bytes"]<=0
                or not re.fullmatch(SHA256,record["sha256"])):
            raise PipelineError("Invalid release asset metadata")
    for table in TABLES:
        row=m["tables"][table]
        if set(row) != {"rows", "columns"} or row["columns"]!=[list(x) for x in columns(table)] or type(row["rows"])!=int or row["rows"]<0:
            raise PipelineError(f"Invalid manifest table {table}")


def verify_coverage(db,manifest):
    from .intake import CACHE_DAYS, MAINTAINED, REGISTRY, REQUIRED, registry_shape

    editions=dict(db.execute("""select source_product_id,content_sha256 from source_edition
        where source_product_id not like 'ord/%'""").fetchall())
    rows=manifest["sources"]
    products={r["product"]:r for r in rows}
    if len(products)!=len(rows) or set(editions)!={r["product"] for r in rows if r["state"]!="omitted"}:
        raise PipelineError("Coverage differs from staged source editions")
    if manifest["required_core_complete"] and not REQUIRED <= editions.keys():
        raise PipelineError("Required-core coverage is incomplete")
    for product,digest in editions.items():
        row=products[product]
        if row["sha256"]!=digest or row["state"] not in ("included","cached"):
            raise PipelineError("Coverage content hash or state is invalid")
        if manifest["data_scope"]=="full":
            registry_shape(product,row["rows"],row.get("raw_rows"))
        if manifest["acquisition_mode"]=="checked" and product!=MAINTAINED:
            evaluation=datetime.fromisoformat(manifest["built_at"]).date()
            success=datetime.fromisoformat(row["last_success_at"]).date()
            if not 0<=(evaluation-success).days<=CACHE_DAYS[REGISTRY[product].key]:
                raise PipelineError("Included product has expired or invalid check time")


def verify_cache(path, manifest, output=None):
    from .products import LOOKUPS, PRODUCTS, projection_path

    expected = manifest["cache_members"]
    known = {projection_path(p) for p in (*PRODUCTS, *LOOKUPS)} | {"ord-artifact.json"}
    required = {projection_path(row["product"]) for row in manifest["sources"] if row["state"] != "omitted"}
    with zipfile.ZipFile(path) as archive:
        if sorted(archive.namelist()) != sorted(expected) or set(expected) - {'ord-artifact.json'} != required or not expected.keys() <= known:
            raise PipelineError("Invalid source cache inventory")
        for name, record in expected.items():
            if archive.getinfo(name).file_size != record["bytes"]:
                raise PipelineError("Invalid source cache member size")
            if output is not None:
                checked_asset(Path(archive.extract(name, output)), record)
            else:
                with archive.open(name) as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != record["sha256"]:
                        raise PipelineError(f"Invalid source cache member hash: {name}")
            if name == 'ons/postcodes.parquet' and manifest.get('rule_versions', {}).get('postcode_coverage') == POSTCODE_POLICY:
                with TemporaryDirectory(prefix='postcode-check-') as temporary:
                    member = Path(archive.extract(name, temporary))
                    with duckdb.connect() as db:
                        reject(db, 'public postcode cache boundary',
                               f"select 1 from read_parquet({literal(member)}) where not ({public_postcodes()})")


def verify(directory):
    m = json.loads((directory/"manifest.json").read_bytes())
    validate_manifest(m)
    for name, record in {**m["assets"], **m["metadata"]}.items():
        checked_asset(directory/name, record)
    acquisition = json.loads((directory/"acquisition_status.json").read_bytes())
    verify_json(acquisition, json.loads((directory/"release_diff.json").read_bytes()), m)
    verify_cache(directory/"source-cache.zip", m)

    with TemporaryDirectory(prefix="verify-", dir=directory.parent) as temp, connect(Path(temp)/"validation.duckdb") as db:
        for table in TABLES:
            src = f"read_parquet({literal(directory/(table+'.parquet'))})"
            fields = [(n, SQL_TYPES[t[0]]) for n, t in columns(table)]
            if [(r[0], r[1]) for r in db.execute("describe select * from "+src).fetchall()] != fields:
                raise PipelineError(f"Incorrect Parquet schema for {table}")
            db.execute(f"create view {table} as select * from {src}")
            if db.execute(f"select count(*) from {table}").fetchone()[0] != m["tables"][table]["rows"]:
                raise PipelineError(f"Row count mismatch for {table}")
            pk = primary(table)
            if db.execute(f"select 1 from (select {pk},lag({pk}) over() as previous from {table}) "
                          f"where {pk}<previous limit 1").fetchone():
                raise PipelineError(f"Row order mismatch for {table}")
        freshness_context(db, acquisition, m['sources'])
        observation_eligibility(db, m['evaluation_date'])
        validate(db)
        reject(db, "association evaluation date", f"""select 1 from entity_location
            where evaluation_date is distinct from date {literal(m['evaluation_date'])}""")
        verify_coverage(db, m)
        for r in acquisition["requests"]:
            if r["source_edition_id"] and not db.execute("""select 1 from source_edition where
                source_edition_id=? and source_product_id=? and content_sha256=?""",
                [r["source_edition_id"],r["product_id"]+"/"+r["canonical_identifier"],r["response_sha256"]]).fetchone():
                raise PipelineError("Acquisition ledger refers to a different source edition")
        linked_assertions(db, m['evaluation_date'])
        verify_relationship_eligibility(db)
        current_organisations(db, acquisition)
        verify_interfaces(db, directory, m["build_id"])
    return m

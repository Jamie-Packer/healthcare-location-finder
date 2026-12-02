"""Create and independently reimport the typed release package."""

from datetime import datetime, timezone
import hashlib
import json
import re
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import zipfile

from ingest.channel import SHA256, release_tag
from ingest.contract import attribution_markdown
from ingest.download import sha256_file
from .checks import validate
from .metadata_schema import verify_json
from .schema import ASSETS, CONDITIONS, VERSION, TABLES, METADATA, INTERFACES, SQL_TYPES, columns, references, primary, fingerprint, enum_values
from .stage import connect
from .storage import literal
from .serving_checks import verify_interfaces

ZIP = "location-reference-bundle.zip"


def write_json(path,value):
    path.write_text(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(",",":"),allow_nan=False)+"\n",encoding="utf-8",newline="\n")


def dictionary():
    lines=["# Healthcare reference catalogue","",f"Schema {VERSION}. The first column is the primary key of each base table.",
           "T is text, I is a signed 64-bit integer, B is boolean and D is a calendar date. An exclamation mark denotes a required value.",""]
    for table in [*TABLES,*INTERFACES]:
        lines.extend([f"## {table}","",CONDITIONS.get(table,""),"",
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
        raise ValueError(f"Asset verification failed for {path.name}")


def export(db,work,out,manifest,diff):
    validate(db)
    out.mkdir(parents=True,exist_ok=False)
    csvdir=work/"wire"
    csvdir.mkdir()
    files={}
    manifest.update(schema_version=VERSION,contract_sha256=fingerprint(),tables={},assets={},serving=ASSETS,
                    comparison_kind=diff["comparison_kind"],validation_result="passed")
    for table in [*TABLES,*ASSETS]:
        path=out/(table+".parquet")
        order=primary(table) if table in TABLES else {"reference_term":"reference_term_id",
            "group_member_detail":"location_group_id,source_record_id,detail_kind,evidence_id,value_text",
            "location_group_export":"location_group_id","member_filter":"location_group_id,source_record_id,facet,evidence_id"}[table]
        print("Exporting",table,flush=True)
        db.execute(f"copy (select * from {table} order by {order}) to {literal(path)} (format parquet,compression zstd)")
        manifest["assets"][path.name]=asset(path)
        if table not in TABLES:
            continue
        csvpath=csvdir/(table+".csv")
        db.execute(f"copy (select * from read_parquet({literal(path)})) to {literal(csvpath)} (header,format csv)")
        manifest["tables"][table]=dict(rows=db.execute(f"select count(*) from {table}").fetchall()[0][0],
                                      columns=columns(table),csv=asset(csvpath))
        files[csvpath.name]=csvpath
    write_json(csvdir/"release_diff.json",diff)
    shutil.copyfile(work/"acquisition_status.json",csvdir/"acquisition_status.json")
    (csvdir/"data_dictionary.md").write_text(dictionary(),encoding="utf-8")
    (csvdir/"ATTRIBUTION.md").write_text(attribution_markdown(int(manifest["built_at"][:4])),encoding="utf-8")
    (csvdir/"coverage.md").write_text("# Source coverage\n\n"+"\n".join(
        f"- {p['product']}: {p['state']}, {p['rows']:,} rows." for p in manifest["sources"])+
        "\n\nOptional organisation lookups: "+manifest["enrichment_state"]+".\n",encoding="utf-8")
    manifest["metadata"]={}
    for name in METADATA:
        files[name]=csvdir/name
        manifest["metadata"][name]=asset(files[name])
    cache=work/"cache"
    cache_files = {p.relative_to(cache).as_posix():p for p in cache.rglob("*") if p.is_file()}
    manifest["cache_members"] = {name:asset(path) for name,path in cache_files.items()}
    write_zip(out/"source-cache.zip",cache_files)
    manifest["assets"]["source-cache.zip"]=asset(out/"source-cache.zip")
    write_json(out/"manifest.json",manifest)
    files["manifest.json"]=out/"manifest.json"
    write_zip(out/ZIP,files)
    (out/(ZIP+".sha256")).write_text(sha256_file(out/ZIP)+"  "+ZIP+"\n",encoding="ascii")
    return manifest


def validate_manifest(m):
    if m["schema_version"]!=VERSION or m["contract_sha256"]!=fingerprint():
        raise ValueError("Unsupported reference contract")
    release_tag(m["build_id"],"preview")
    if set(m["tables"])!=set(TABLES) or m["serving"]!=ASSETS:
        raise ValueError("Unexpected table inventory")
    if set(m["assets"])!={t+".parquet" for t in [*TABLES,*ASSETS]}|{"source-cache.zip"}:
        raise ValueError("Unexpected asset inventory")
    if set(m["metadata"])!=set(METADATA) or m["validation_result"]!="passed":
        raise ValueError("Invalid release metadata")
    if not re.fullmatch(r"[0-9a-f]{40}",m["commit"]) or type(m["worktree_dirty"]) is not bool:
        raise ValueError("Invalid source provenance")
    if type(m["required_core_complete"]) is not bool or m["data_scope"] not in ("fixture","full"):
        raise ValueError("Invalid coverage manifest")
    for record in [*m["assets"].values(),*m["metadata"].values(),*m["cache_members"].values()]:
        if (set(record)!={"sha256","bytes"} or type(record["bytes"]) is not int or record["bytes"]<=0
                or not re.fullmatch(SHA256,record["sha256"])):
            raise ValueError("Invalid release asset metadata")
    for table in TABLES:
        row=m["tables"][table]
        if row["columns"]!=[list(x) for x in columns(table)] or type(row["rows"])!=int or row["rows"]<0:
            raise ValueError(f"Invalid manifest table {table}")


def verify_coverage(db,manifest):
    from .intake import CACHE_DAYS, MAINTAINED, REGISTRY, REQUIRED, registry_shape

    editions=dict(db.execute("""select source_product_id,content_sha256 from source_edition
        where source_product_id not like 'ord/%'""").fetchall())
    rows=manifest["sources"]
    products={r["product"]:r for r in rows}
    if len(products)!=len(rows) or set(editions)!={r["product"] for r in rows if r["state"]!="omitted"}:
        raise ValueError("Coverage differs from staged source editions")
    if manifest["required_core_complete"] and not REQUIRED <= editions.keys():
        raise ValueError("Required-core coverage is incomplete")
    for product,digest in editions.items():
        row=products[product]
        if row["sha256"]!=digest or row["state"] not in ("included","cached"):
            raise ValueError("Coverage content hash or state is invalid")
        if manifest["data_scope"]=="full":
            registry_shape(product,row["rows"],row.get("raw_rows"))
        if manifest["acquisition_mode"]=="checked" and product!=MAINTAINED:
            evaluation=datetime.fromisoformat(manifest["built_at"]).date()
            success=datetime.fromisoformat(row["last_success_at"]).date()
            if not 0<=(evaluation-success).days<=CACHE_DAYS[REGISTRY[product].key]:
                raise ValueError("Included product has expired or invalid check time")


def verify(archive,parquet=None):
    side=(parquet or archive.parent)/(ZIP+".sha256")
    if parquet or side.is_file():
        if side.read_text(encoding="ascii").split()!=[sha256_file(archive),ZIP]:
            raise ValueError("Bundle checksum mismatch")
    with TemporaryDirectory(dir=archive.parent) as tmp, zipfile.ZipFile(archive) as z:
        root=Path(tmp)
        names=[t+".csv" for t in TABLES]+[*METADATA,"manifest.json"]
        if sorted(z.namelist())!=sorted(names):
            raise ValueError("Unexpected bundle members")
        raw=z.read("manifest.json")
        m=json.loads(raw)
        validate_manifest(m)
        if parquet and (parquet/"manifest.json").read_bytes()!=raw:
            raise ValueError("Different standalone manifest")
        acquisition=json.loads(z.read("acquisition_status.json"))
        verify_json(acquisition,json.loads(z.read("release_diff.json")),m)
        db=connect(root/"validation.duckdb")
        try:
            for name in METADATA:
                data=z.read(name)
                if dict(bytes=len(data),sha256=hashlib.sha256(data).hexdigest())!=m["metadata"][name]:
                    raise ValueError(f"Metadata verification failed for {name}")
            if parquet:
                for name,record in m["assets"].items():
                    checked_asset(parquet/name,record)
            for table in TABLES:
                path=Path(z.extract(table+".csv",root))
                record=m["tables"][table]
                checked_asset(path,record["csv"])
                fields=columns(table)
                if path.open("rb").readline().decode("utf-8").rstrip("\r\n")!=",".join(c for c,_ in fields):
                    raise ValueError(f"Incorrect CSV header for {table}")
                types="{"+",".join(literal(c)+":"+literal(SQL_TYPES[t[0]]) for c,t in fields)+"}"
                source=f"read_csv({literal(path)},header=true,columns={types},auto_detect=false,quote='\"',escape='\"')"
                db.execute(f"create table {table} as select * from {source}")
                if db.execute(f"select count(*) from {table}").fetchall()[0][0]!=record["rows"]:
                    raise ValueError(f"Row count mismatch for {table}")
                pk=primary(table)
                if db.execute(f"select 1 from (select {pk},lag({pk}) over() previous from {table}) "
                              f"where {pk}<previous limit 1").fetchall():
                    raise ValueError(f"Row order mismatch for {table}")
                if parquet:
                    p=parquet/(table+".parquet")
                    src=f"read_parquet({literal(p)})"
                    meta=db.execute("describe select * from "+src).fetchall()
                    if [(r[0],r[1]) for r in meta]!=[(c,SQL_TYPES[t[0]]) for c,t in fields]:
                        raise ValueError(f"Parquet type mismatch for {table}")
                    # Streaming re-serialization verifies logical values and physical row order.
                    check=root/"roundtrip.csv"
                    db.execute(f"copy (select * from {src}) to {literal(check)} (header,format csv)")
                    try:
                        checked_asset(check,record["csv"])
                    except ValueError:
                        # Writers may differ in quoting. Compare typed values
                        # with their declared order as an independent check.
                        if db.execute(f"""select 1 from
                            ((select row_number() over(),* from {src} except all
                              select row_number() over(),* from {table})
                            union all (select row_number() over(),* from {table} except all
                              select row_number() over(),* from {src})) difference limit 1""").fetchall():
                            raise ValueError(f"CSV and Parquet values differ for {table}") from None
                    check.unlink()
                path.unlink()
            validate(db)
            verify_coverage(db,m)
            for r in acquisition["requests"]:
                if r["source_edition_id"] and not db.execute("""select 1 from source_edition where
                    source_edition_id=? and source_product_id=? and content_sha256=?""",
                    [r["source_edition_id"],r["product_id"]+"/"+r["canonical_identifier"],r["response_sha256"]]).fetchall():
                    raise ValueError("Acquisition ledger refers to a different source edition")
            if parquet:
                verify_interfaces(db,parquet,m["build_id"])
        finally:
            db.close()
        return m

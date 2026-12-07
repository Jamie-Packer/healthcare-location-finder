"""Build source staging in a dedicated candidate database."""

import json
import shutil
import duckdb

from ingest.download import sha256_file
from ingest.geography import ONS_LICENCE, POSTCODE_POLICY, public_postcodes
from . import schema
from .identity import calendar, key, normalise, SITE_IN_SCOPE_SQL, identifier, postcode
from .products import LOOKUPS, LOOKUP_FIELDS, LOOKUP_VERSION, PRODUCTS, projection_path
from .facts import Facts
from .storage import Writer, literal


def connect(path):
    db = duckdb.connect(str(path))
    db.execute("set threads=4")
    db.execute("set enable_progress_bar=false")
    db.execute("set memory_limit='3GB'")
    db.create_function("k", key, return_type="VARCHAR", null_handling="special")
    db.create_function("norm", normalise, ["VARCHAR"], "VARCHAR", null_handling="special")
    db.execute(f"create or replace macro site_in_scope(product, roles) as ({SITE_IN_SCOPE_SQL})")
    db.create_function("canonical_identifier", identifier, ["VARCHAR", "VARCHAR"], "VARCHAR", null_handling="special")
    db.create_function("postcode_norm", postcode, ["VARCHAR"], "VARCHAR", null_handling="special")
    return db


def geography(db, root, cache, facts, projected, acquisitions):
    for name in LOOKUPS:
        metadata = acquisitions.get(name, {})
        path = root / (name+".csv")
        if projected and metadata.get("state") == "cached":
            path = projected / projection_path(name)
        if name == "ons/postcodes" and not path.exists():
            path = path.with_suffix(".parquet")
        table = name.split("/")[-1]
        source = (f"read_parquet({literal(path)})" if path.suffix == ".parquet" else
                  f"read_csv({literal(path)},all_varchar=true,header=true)")
        fields = LOOKUP_FIELDS[name]
        boundary = f" where {public_postcodes()}" if table == "postcodes" else ""
        db.execute(f"create table geo_{table} as select {fields} from {source}{boundary}")
        dest = cache / (name+".parquet")
        dest.parent.mkdir(parents=True,exist_ok=True)
        db.execute(f"copy (select * from geo_{table} order by all) to {literal(dest)} (format parquet)")
        # Stable ordered UTF-8 content, separate from the physical Parquet byte digest.
        projection = dest.with_suffix(".facts")
        db.execute(f"copy (select to_json(row({fields})) as fact from geo_{table} order by fact) to {literal(projection)} (format csv, header false)")
        digest = sha256_file(projection)
        projection.unlink()
        eid = key("se1",name,LOOKUP_VERSION,digest)
        facts.w.add("source_edition",source_edition_id=eid,source_product_id=name,projection_version=LOOKUP_VERSION,
                    publisher="Public Health Scotland" if name.startswith("phs") else "Office for National Statistics",
                    content_sha256=digest,source_format="parquet", source_url=metadata.get("source_url"),
                    licence_url=ONS_LICENCE if name.startswith("ons/") else metadata.get("licence_url"),
                    published_date=calendar(metadata.get("published_date")))
        facts.coverage.append({**metadata, "product":name,"sha256":digest,"state":metadata.get("state","included"),
                               "licence_url":ONS_LICENCE if name.startswith("ons/") else metadata.get("licence_url"),
                               "projection_version":LOOKUP_VERSION,
                               "rows":db.execute(f"select count(*) from geo_{table}").fetchall()[0][0]})
        if table == "postcodes":
            db.execute(f"""update source_address set postcode_lookup_rule='nspl-1',
                       postcode_lookup_source_edition_id=?,postcode_lookup_outcome='unmatched'
                       where postcode_compact is not null and {public_postcodes()}""",[eid])
            db.execute(f"""update source_address set postcode_lookup_rule=?,
                       postcode_lookup_source_edition_id=null,postcode_lookup_outcome='not_attempted'
                       where postcode_compact is not null and not ({public_postcodes()})""", [POSTCODE_POLICY])
            db.execute("""update source_address a set postcode_lookup_outcome=
                       case when p.terminated::boolean then 'terminated' else 'current' end
                       from geo_postcodes p where a.postcode_compact=p.postcode_compact""")


def stage(db, raw, work, evaluation, bridge_path=None, *, projected=None, acquisitions=None):
    from . import bridge
    acquisitions = acquisitions or {}
    schema.create_tables(db)
    writer = Writer(db)
    facts = Facts(writer,evaluation)
    cache = work/"cache"
    for product in PRODUCTS:
        metadata = acquisitions.get(product, {})
        if metadata.get("state") == "omitted":
            facts.coverage.append({**metadata, "product":product,"rows":0})
            continue
        print("Staging",product,flush=True)
        candidates = (projected / projection_path(product)) if projected else None
        source = candidates if candidates and candidates.exists() else None
        facts.product_rows(raw,product,cache,source,metadata)
    codes=bridge.universe(raw, cache / projection_path("ods/wlhbsite"), evaluation)
    entries=bridge.load(bridge_path,codes) if bridge_path else {}
    ledger=bridge.ledger(codes,entries,evaluation)
    bridge.include(facts,ledger,entries)
    if bridge_path:
        shutil.copyfile(bridge_path,cache/"ord-artifact.json")
    (work/"acquisition_status.json").write_text(json.dumps(ledger,indent=2),encoding="utf-8")
    writer.flush()
    geography(db,raw,cache,facts,projected,acquisitions)
    writer.flush()
    from .eligibility import observation_eligibility
    observation_eligibility(db, evaluation)
    (work/"coverage.json").write_text(json.dumps(facts.coverage,indent=2),encoding="utf-8")

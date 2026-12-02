"""Build source staging in a dedicated candidate database."""

from datetime import date
from pathlib import Path
import json
import duckdb

from ingest.download import sha256_file
from . import schema
from .identity import key, normalise, canonical
from .products import PRODUCTS
from .facts import Facts
from .storage import Writer, literal


def connect(path):
    db = duckdb.connect(str(path))
    db.execute("set threads=4")
    db.execute("set enable_progress_bar=false")
    db.execute("set memory_limit='3GB'")
    db.create_function("k", key, return_type="VARCHAR", null_handling="special")
    db.create_function("norm", normalise, ["VARCHAR"], "VARCHAR", null_handling="special")
    return db


def geography(db, root, cache, facts):
    import shutil
    for name in ["ons/postcodes","phs/council_board", *["ons/names/"+k for k in ("CTRY","CTY","RGN","LAD","ICB","SICBL")]]:
        path = root / (name+".csv")
        if name == "ons/postcodes" and not path.exists():
            path = path.with_suffix(".parquet")
        table = name.split("/")[-1]
        source = (f"read_parquet({literal(path)})" if path.suffix == ".parquet" else
                  f"read_csv({literal(path)},all_varchar=true,header=true)")
        allowed = {"postcodes": "postcode_compact,country_code,region_code,county_code,local_authority_code,icb_code,sicbl_code,terminated",
                   "council_board":"council_code,council_name,health_board_code,health_board_name"}
        fields = allowed.get(table, "code,name,ods_code" if table in ("ICB","SICBL") else "code,name")
        db.execute(f"create table geo_{table} as select {fields} from {source}")
        dest = cache / (name+".parquet")
        dest.parent.mkdir(parents=True,exist_ok=True)
        db.execute(f"copy (select * from geo_{table} order by all) to {literal(dest)} (format parquet)")
        digest = sha256_file(dest)
        eid = key("se1",name,"lookup-1",digest)
        facts.w.add("source_edition",source_edition_id=eid,source_product_id=name,projection_version="lookup-1",
                    publisher="Public Health Scotland" if name.startswith("phs") else "Office for National Statistics",
                    content_sha256=digest,source_format="parquet")
        facts.coverage.append(dict(product=name,sha256=digest,state="included",projection_version="lookup-1",
                                   rows=db.execute(f"select count(*) from geo_{table}").fetchall()[0][0]))
        if table == "postcodes":
            db.execute("""update source_address set postcode_lookup_rule='nspl-1',
                       postcode_lookup_source_edition_id=?,postcode_lookup_outcome='unmatched'
                       where postcode_compact is not null""",[eid])
            db.execute("""update source_address a set postcode_lookup_outcome=
                       case when p.terminated::boolean then 'terminated' else 'current' end
                       from geo_postcodes p where a.postcode_compact=p.postcode_compact""")


def stage(db, raw, work, evaluation, bridge_path=None):
    from . import bridge
    schema.create_tables(db)
    writer = Writer(db)
    facts = Facts(writer,evaluation)
    cache = work/"cache"
    for product in PRODUCTS:
        print("Staging",product,flush=True)
        facts.product_rows(raw,product,cache)
    codes=bridge.universe(raw)
    entries=bridge.load(bridge_path,codes) if bridge_path else {}
    ledger=bridge.ledger(codes,entries,evaluation)
    bridge.include(facts,ledger,entries)
    if bridge_path:
        import shutil
        shutil.copyfile(bridge_path,cache/"ord-artifact.json")
    (work/"acquisition_status.json").write_text(json.dumps(ledger,indent=2),encoding="utf-8")
    geography(db,raw,cache,facts)
    writer.flush()
    (work/"coverage.json").write_text(json.dumps(facts.coverage,indent=2),encoding="utf-8")

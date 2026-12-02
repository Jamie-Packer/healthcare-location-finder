from datetime import date
from pathlib import Path

import pytest
from ingest.v2.identity import key, normalise, postcode
from ingest.v2.schema import TABLES, columns
from ingest.v2.stage import connect, stage
from ingest.v2.resolution import resolve


@pytest.fixture(scope="module")
def catalogue(tmp_path_factory):
    root = tmp_path_factory.mktemp("catalogue")
    db = connect(root/"catalogue.duckdb")
    stage(db,Path(__file__).resolve().parents[1]/"dbt/fixtures",root,date(2026,12,2))
    resolve(db)
    yield db
    db.close()


def test_wire_and_normalisation():
    assert len(TABLES)==20 and sum(len(columns(t)) for t in TABLES)==232
    assert [normalise(v) for v in ["Café & Care","St. Mary's","D’Angelo","HC-One No. 1"]] == [
        "CAFE AND CARE","ST MARYS","DANGELO","HC ONE NO 1"]
    assert len({key("t","00"),key("t","0"),key("t",None),key("t","null")})==4
    assert postcode("GIR 0AA")=="GIR0AA" and postcode("BT12")==None


def test_units_and_source_assertions(catalogue):
    def query(sql):
        return catalogue.execute(sql).fetchall()
    assert query("select count(*) from selected")[0]==query("select count(*) from location_record")[0]
    assert query("select count(*) from location_record where mapping_basis='legacy_validated_cross_reference'")[0][0]>=1
    assert not query("""select 1 from source_relationship join source_edition using(source_edition_id)
                    where source_product_id in ('ods/wlhbsite','ods/npraccur')
                    and interpretation_kind<>'geography_of_source_record'""")
    assert query("""select distinct interpretation_kind from source_relationship join source_edition using(source_edition_id)
                    where source_product_id='phs/hospitals'""")==[("geography_of_source_record",)]
    assert not query("""select 1 from selected where code in ('EPA1','OLD1','1-103')""")

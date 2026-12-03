from datetime import date
from pathlib import Path

import pytest
from ingest.v2.identity import identifier, key, normalise, postcode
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
    assert identifier("uk_companies_house", "r0123456") == "R0123456"
    assert identifier("uk_companies_house", "ZZ123456") is None


def test_units_and_source_assertions(catalogue):
    def query(sql):
        return catalogue.execute(sql).fetchall()
    assert query("select count(*) from selected")[0]==query("select count(*) from location_record")[0]
    assert query("""select r.record_namespace,r.native_identifier,l.mapping_basis
        from location_record l join location_group g using(location_group_id) join source_record r using(source_record_id)
        where g.group_kind='source_linked_unit' and r.native_identifier in ('1-100','RX1','RX3')
        order by r.native_identifier,r.record_namespace""") == [
        ("cqc_location", "1-100", "source_cross_reference"), ("ods", "RX1", "source_cross_reference"),
        ("cqc_location", "RX3", "legacy_validated_cross_reference"), ("ods", "RX3", "legacy_validated_cross_reference"),
    ]
    assert query("""select r.native_relation_code,r.source_field_key is not null, r.source_field
        from source_relationship r join source_record s on s.source_record_id=r.subject_record_id
        where s.canonical_identifier='W90001'""") == [("RE4", True, "column:15")]
    assert not query("""select 1 from source_relationship join source_edition using(source_edition_id)
                    where source_product_id in ('ods/wlhbsite','ods/npraccur')
                    and interpretation_kind<>'geography_of_source_record'""")
    assert query("""select distinct interpretation_kind from source_relationship join source_edition using(source_edition_id)
                    where source_product_id='phs/hospitals'""")==[("geography_of_source_record",)]
    assert not query("""select 1 from selected where code in ('EPA1','OLD1','1-103')""")


@pytest.mark.parametrize("product", ["ods/ephp", "ods/eother"])
def test_unqualified_offices_are_suppressed_in_projection_and_rejected_from_old_cache(tmp_path, product):
    import csv
    import json
    from ingest.v2.products import project_file, read_projection, PROJECTION_VERSION
    from ingest.v2.intake import valid_prior

    source = tmp_path / (product + ".csv")
    source.parent.mkdir(parents=True)
    row = [""] * 27
    row[0], row[1], row[4], row[7], row[9] = "OFFICE-X", "Example provider", "1 Private Office", "Example Town", "TN24 0LZ"
    with source.open("w", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerow(row)
    path = tmp_path / "projection.jsonl"
    project_file(tmp_path, product, path)
    projected = next(read_projection(path, product))[1]
    assert projected["code"] == "OFFICE-X" and projected["name"] == "Example provider"
    assert not {"address_1","address_2","address_3","town","postcode"} & projected.keys()
    assert PROJECTION_VERSION == "public-fields-4"
    assert not valid_prior(path, product, {"projection_version":"public-fields-3", "last_success_at":"2026-12-02T00:00:00Z"}, date(2026,12,2))
    path.write_text(json.dumps([1, sorted({**projected, "address_1":"1 Private Office"}.items())]) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid cached projection"):
        list(read_projection(path, product))

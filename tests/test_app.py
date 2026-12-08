import csv
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import shutil

import duckdb
import openpyxl
import pytest
from streamlit.testing.v1 import AppTest

from app import catalogue
from app.data import ReleaseUnavailable, ensure_data, local_catalogue, update
from ingest.channel import digest, release_tag
from ingest.v2.filters import witnesses
from ingest.v2.identity import normalise
from ingest.v2.release_io import asset_url, pointer_url

ROOT = Path(__file__).resolve().parents[1]
REPO = "example/reference"


@pytest.fixture
def build(v2_release):
    return local_catalogue(v2_release)


def test_current_discovery_and_zero_group_organisation(build):
    hits = catalogue.find(build, "Kent", {})
    assert any(item[1] in ("county", "icb") for item in hits)
    wards = catalogue.find(build, "Ward Brand", {})
    assert len(wards) == 1 and wards[0][1] == "location_group"
    rows, frame = catalogue.results(build, {"text": "Ward Brand"})
    assert rows == 1 and len(frame) == 1
    group = frame.iloc[0].location_group_id
    witnesses_ = catalogue.detail(build, {"text": "Ward Brand"}, group)
    witness = witnesses_[witnesses_.detail_kind == "filter_witness"]
    assert witness.value_text.tolist() == ["Ward Brand"]
    assert witness.source_record_id.notna().all()
    assert catalogue.results(build, {"organisation": ["org:absent"]})[0] == 0
    with catalogue.query(build, "search_entity", "organisation") as db:
        zero = db.execute("""select entity_id,display_name,organisation_name_group_key from search_entity
            join organisation using(organisation_id) where entity_type='organisation' and location_group_count=0 order by entity_id limit 1""").fetchone()
    assert zero[0] in {choice[0] for choice in catalogue.find(build, zero[1], {})}
    assert zero[0] not in {choice[0] for choice in catalogue.find(build, zero[1], {"category":["hospital"]})}
    assert zero[0] not in {choice[0] for choice in catalogue.same_name(build, zero[2], {"category":["hospital"]})}


def test_country_and_service_facets_and_member_address_agreement():
    with duckdb.connect() as db:
        db.create_function("norm", normalise, ["VARCHAR"], "VARCHAR", null_handling="special")
        db.execute("""create table member_filter as select *,norm(term_text) term_normalised from (values
            ('b','g','hospital','h','category','hospital','Hospital','source_observation','1',null),
            ('b','g','clinic','c','category','other','Clinic','source_observation','2',null),
            ('b','g','hospital','h','postcode','TN240LZ','TN240LZ','entity_location','3','A'),
            ('b','g','clinic','c','postcode','ME78YH','ME78YH','entity_location','4','B'),
            ('b','g','hospital','h','area','area:ons:near','Near','entity_location','5','C'),
            ('b','g','clinic','c','name','Unique clinic','Unique clinic','source_name','6',null)
            ) as f(reference_build_id,location_group_id,source_record_id,source_observation_id,
                   facet,facet_value,term_text,evidence_table,evidence_id,address_id)""")
        for filters in ({"category":["hospital"],"postcode":["ME7 8YH"]},
                        {"category":["hospital"],"text":"Unique Clinic"},
                        {"postcode":["TN240LZ"],"area":["area:ons:near"]}):
            assert not db.execute(*witnesses(filters)).fetchall()
        result = db.execute(*witnesses({"category":["hospital","other"],"postcode":["ME78YH"]})).fetchall()
        assert {r[2] for r in result} == {"clinic"}


def test_autocomplete_keeps_all_compatible_address_routes(tmp_path):
    from ingest.v2.publisher import build as publish

    raw = tmp_path / "raw"
    shutil.copytree(ROOT / "dbt/fixtures", raw)
    path = raw / "ciw/services.csv"
    path.write_text("service_urn,name,service_type,postcode,other_service_postcodes\n"
                    'SIN-TEST,Example Care Home,Care Home Service,CF10 1AA,"NP20 1AA\nTN24 0LZ"\n',
                    encoding="utf-8")
    release = tmp_path / "release"
    publish(raw, release, fixtures=True, now=datetime(2026, 12, 2, tzinfo=timezone.utc))
    cat = local_catalogue(release)
    facets = {"country": ["Wales"], "category": ["care_home"]}
    for code, expected in [("CF101AA", 1), ("NP201AA", 1), ("TN240LZ", 0)]:
        hits = {row[0] for row in catalogue.find(cat, code, facets)}
        assert (f"postcode:{code}" in hits) == bool(expected)
        assert catalogue.results(cat, {**facets, "postcode": [code]})[0] == expected
    # A candidate for an already active facet can qualify independently.
    assert "postcode:NP201AA" in {row[0] for row in catalogue.find(cat, "NP20 1AA", {**facets, "postcode": ["CF101AA"]})}


def test_verifier_keeps_the_exact_address_on_member_routes(tmp_path):
    from ingest.v2.package import asset, verify, write_json
    from ingest.v2.publisher import build as publish
    from ingest.v2.schema import TERM_EXACT_FIELDS
    from ingest.v2.stage import connect
    from ingest.v2.storage import literal

    raw = tmp_path / "raw"
    shutil.copytree(ROOT / "dbt/fixtures", raw)
    (raw / "ciw/services.csv").write_text("service_urn,name,service_type,postcode,other_service_postcodes\n"
        "SIN-TEST,Example Care Home,Care Home Service,CF10 1AA,NP20 1AA\n", encoding="utf-8")
    release = tmp_path / "release"
    publish(raw, release, fixtures=True, now=datetime(2026, 12, 2, tzinfo=timezone.utc))
    path = release / "manifest.json"
    manifest = json.loads(path.read_bytes())
    with connect(":memory:") as db:
        db.execute(f"create view filter_data as select * from read_parquet({literal(release/'member_filter.parquet')})")
        record, wrong_address, wrong_route = db.execute("""select p.source_record_id, p.address_id, p.evidence_id from filter_data p
            join filter_data a using(source_record_id) where p.facet='postcode' and p.facet_value='NP201AA'
            and a.facet='postcode' and a.facet_value='CF101AA'""").fetchone()
        address_fields = ",".join(f"lower({n}::varchar)" if n in ("current_eligible", "is_historical") else n
                                  for n in TERM_EXACT_FIELDS)
        target = f"source_record_id is not distinct from {literal(record)}"
        postcode_row = f"facet='postcode' and {target} and facet_value='CF101AA'"
        category_row = f"facet='category' and {target}"
        edits = [
            ("reference_term", "term location route", f"""select * replace (k('rt2',{address_fields}) as reference_term_id)
                from (select * replace ({literal(wrong_address)} as claim_id) from incoming
                      where {target} and source_projection_table='search_entity' and term_kind='postcode' and term_text='CF101AA')
                union all select * from incoming where not ({target} and source_projection_table='search_entity'
                    and term_kind='postcode' and term_text='CF101AA')"""),
            ("member_filter", "member filter projection", f"""select * replace (
                case when {postcode_row} then {literal(wrong_address)} else address_id end as address_id)
                from incoming"""),
            ("member_filter", "member filter projection", f"""select * replace (
                case when {postcode_row} then {literal(wrong_address)} else address_id end as address_id,
                case when {postcode_row} then {literal(wrong_route)} else evidence_id end as evidence_id)
                from incoming"""),
            ("member_filter", "member filter projection", f"""select * replace (
                case when {category_row} then 'gp' else facet_value end as facet_value,
                case when {category_row} then 'gp' else term_text end as term_text,
                case when {category_row} then 'GP' else term_normalised end as term_normalised)
                from incoming"""),
        ]
        for name, expected, edit in edits:
            original = release / f"{name}.parquet"
            bad = tmp_path / f"bad-{name}.parquet"
            db.execute(f"create or replace view incoming as select * from read_parquet({literal(original)})")
            db.execute(f"copy ({edit}) to {literal(bad)} (format parquet)")
            original_bytes = original.read_bytes()
            bad.replace(original)
            write_json(path, {**manifest, "assets": {**manifest["assets"], original.name: asset(original)}})
            with pytest.raises(ValueError, match=expected):
                verify(release)
            original.write_bytes(original_bytes)


def test_download_preserves_binding_order_and_keyword_witnesses(build):
    filters = {"text": "Ward Brand"}
    files, detail_count = catalogue.exports(build, filters, (), True, True)
    summary = list(csv.DictReader(io.StringIO(files["groups.csv"].decode("utf-8"))))
    facts = list(csv.DictReader(io.StringIO(files["members.csv"].decode("utf-8"))))
    assert len(summary) == 1
    assert len(facts) == detail_count
    assert all((r["reference_build_id"],r["location_group_id"]) ==
               (summary[0]["reference_build_id"],summary[0]["location_group_id"]) for r in facts)
    assert any(r["value_text"] == "Ward Brand" and r["detail_kind"] == "filter_witness" for r in facts)
    assert "WARD BRAND" in summary[0]["match_string"]
    assert "cqc_location:1-107" in summary[0]["match_string"] and "ods:RX9" in summary[0]["match_string"]
    assert "uk_companies_house:" not in summary[0]["match_string"]
    assert json.loads(files["selection.json"])["filters"] == {"text":["WARD BRAND"]}
    assert json.loads(files["selection.json"])["filter_rule"] == "member-filter-2"
    with io.BytesIO(files["locations.xlsx"]) as stream:
        book = openpyxl.load_workbook(stream, read_only=True)
        assert book.sheetnames == ["Groups","Member detail","Selection"]
        assert list(book["Groups"].values)[1][0] == summary[0]["reference_build_id"]
        book.close()


def select_location(test, row):
    # AppTest exposes the dataframe but has no action for its selection event.
    state = test._tree.get_widget_states()
    widget = state.widgets.add(id=test.dataframe[0].proto.id)
    widget.string_value = json.dumps({"selection": {"rows": [row], "columns": [], "cells": []}})
    return test._run(state)


def test_native_streamlit_filters_detail_and_download(build, monkeypatch):
    monkeypatch.setenv("LOCATIONS_MART_DIR", str(build.root))
    app = AppTest.from_file(str(ROOT/"app"/"search.py"), default_timeout=30).run()
    assert not app.exception
    assert app.expander[0].label == "How to use" and not app.expander[0].proto.expanded
    all_groups = app.subheader[0].value
    app.button(key="country-option-england").click().run()
    assert not app.exception and app.subheader[0].value != all_groups
    app.text_input[0].set_value("Ward Brand").run()
    assert not app.exception and app.subheader[0].value == "1 location"
    assert app.expander[1].label == "Linked organisations" and not app.expander[1].proto.expanded
    select_location(app, 0)
    assert not app.exception
    next(c for c in app.checkbox if c.label.startswith("Show full register details")).check()
    select_location(app, 0)
    assert not app.exception and any(x.value == "Records matching the filters" for x in app.caption)
    assert any("Ward Brand" in frame.value["Recorded value"].tolist()
               for frame in app.dataframe if "Recorded value" in frame.value.columns)
    next(x for x in app.button if x.label == "Prepare download").click()
    select_location(app, 0)
    assert "groups.csv" in app.session_state["prepared_export"][0]
    app.text_input[0].set_value("Kent").run()
    assert "prepared_export" not in app.session_state
    help_page = AppTest.from_file(str(ROOT/"app"/"help.py"), default_timeout=30).run()
    assert not help_page.exception and help_page.header
    import xml.etree.ElementTree as ET
    for svg in ("relationships.svg", "relationships_tables.svg", "relationships_erd.svg"):
        ET.parse(ROOT / "app" / "assets" / svg)


class Response:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def raise_for_status(self):
        if self.data is None:
            raise OSError("missing")

    def iter_content(self, _):
        yield self.data


class MemoryChannel:
    def __init__(self):
        self.responses = {}

    def get(self,url,**_):
        return Response(self.responses.get(url))

    def set_build(self, source, stamp, sequence, kind="forward"):
        manifest = dict(source.manifest, build_id=stamp, worktree_dirty=False, required_core_complete=True,
                        data_scope="full", acquisition_mode="checked", commit=stamp.split("-")[1]+"0"*28, producing_run=stamp.split("-")[2][1:],
                        producing_attempt="1")
        raw = json.dumps(manifest).encode()
        tag = release_tag(stamp)
        pointer = dict(channel="reference-v2",schema_version=manifest["schema_version"],contract_sha256=manifest["contract_sha256"],
                       build_id=stamp,manifest_asset="manifest.json",manifest_sha256=digest(raw),
                       immutable_release_tag=tag,promoted_at="2026-12-02T12:00:00Z",promotion_sequence=sequence,
                       previous_build_id=None if sequence==1 else "20261201T120000Z-123456789abc-r2-a1",
                       previous_pointer_sha=None if sequence==1 else "b"*40,promotion_kind=kind)
        if kind == "rollback":
            pointer["rollback_reason"] = "Restore a verified build"
        self.responses[pointer_url(REPO)] = json.dumps(pointer).encode()
        self.responses[asset_url(REPO,tag,"manifest.json")] = raw
        for name in ("search_entity","organisation","member_filter","location_group_export","source_relationship"):
            self.responses[asset_url(REPO,tag,name+".parquet")] = source.asset(name).read_bytes()
        return tag


def test_verified_cache_cold_warm_and_sequence(build, tmp_path):
    remote = MemoryChannel()
    marker = pointer_url(REPO)
    cache = tmp_path/"cache"
    with pytest.raises(ReleaseUnavailable):
        update(cache,REPO,remote)
    first = "20261201T120000Z-123456789abc-r2-a1"
    later = "20261202T120000Z-123456789abc-r3-a1"
    remote.set_build(build,first,1,"rollback")
    with pytest.raises(ReleaseUnavailable):
        update(cache,REPO,remote)
    remote.set_build(build,first,1)
    raw_first = remote.responses[marker]
    assert update(cache,REPO,remote).manifest["build_id"] == first
    tag = remote.set_build(build,later,2)
    asset = asset_url(REPO,tag,"organisation.parquet")
    original = remote.responses[asset]
    remote.responses[asset] = b"bad parquet"
    warmed = update(cache,REPO,remote)
    assert warmed.manifest["build_id"] == first and warmed.stale
    rejected = json.loads(remote.responses[marker])
    assert not (cache/rejected["manifest_sha256"][:24]/"manifest.json").exists()
    remote.responses[asset] = original
    assert update(cache,REPO,remote).manifest["build_id"] == later
    raw_later = remote.responses[marker]
    remote.responses[marker] = raw_first
    assert update(cache,REPO,remote).stale
    remote.responses[marker] = raw_later + b"\n"
    assert update(cache,REPO,remote).stale
    remote.set_build(build,first,3,"rollback")
    assert update(cache,REPO,remote).manifest["build_id"] == first


def test_selective_asset_hash_is_pinned(build, tmp_path, monkeypatch):
    remote = MemoryChannel()
    tag = remote.set_build(build,"20261201T120000Z-123456789abc-r2-a1",1)
    published = update(tmp_path,REPO,remote)
    monkeypatch.setattr("app.data.requests.Session.get",lambda self,url,**kwargs: remote.get(url,**kwargs))
    url = asset_url(REPO,tag,"source_relationship.parquet")
    data = remote.responses[url]
    remote.responses[url] = b"changed"
    with pytest.raises(ValueError,match="verification"):
        published.asset("source_relationship")
    remote.responses[url] = data
    assert published.asset("source_relationship").read_bytes() == data


def test_invalid_explicit_bundle_does_not_use_samples(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCATIONS_MART_DIR",str(tmp_path))
    with pytest.raises(ReleaseUnavailable):
        ensure_data()


def test_historical_postcode_search_ignores_spacing(build):
    compact = catalogue.historical(build, "TN240LZ")
    spaced = catalogue.historical(build, "TN24 0LZ")
    assert not compact.empty
    assert set(compact.reference_term_id) == set(spaced.reference_term_id)
    records_compact = catalogue.historical_records(build, "TN240LZ")
    records_spaced = catalogue.historical_records(build, "TN24 0LZ")
    assert not records_compact.empty
    assert list(records_compact.columns) == [
        "location", "postcode", "town", "service_category", "record_kind", "record_state",
        "source_product_id", "code", "start_date", "end_date", "date_basis",
    ]
    assert set(records_compact.code) == set(records_spaced.code)


def test_place_picker_preserves_same_name_organisation_alternatives(monkeypatch):
    import app.search as search

    choices = [("org:org1_aaaaaa", "organisation", "Example Provider", None, None, 1, "same", False),
               ("org:org1_bbbbbb", "organisation", "Example Provider", None, None, 2, "same", False)]
    matches = [("org:org1_aaaaaa", "Example Provider", None, 1), ("org:org1_bbbbbb", "Example Provider", None, 2)]
    monkeypatch.setattr(search, "find", lambda *args: choices)
    monkeypatch.setattr(search.reader, "same_name", lambda *args: matches)
    run = AppTest.from_string("""
from types import SimpleNamespace
import streamlit as st
from app.search import discovery
filters = {}
discovery(SimpleNamespace(manifest_sha256='0'*64), filters)
st.json(filters)
""").run()
    run.text_input[0].set_value("Example Provider").run()
    labels = run.selectbox[0].proto.options
    assert len(labels) == len(set(labels))
    run.selectbox[0].set_value("org:org1_aaaaaa").run()
    assert not run.exception and json.loads(run.json[0].value) == {"organisation":["org:org1_aaaaaa"]}
    run.selectbox[0].set_value("org:org1_bbbbbb").run()
    assert not run.exception and json.loads(run.json[0].value) == {"organisation":["org:org1_bbbbbb"]}
    run.selectbox[0].set_value(("same_name", "same")).run()
    assert not run.exception and json.loads(run.json[0].value) == {"organisation":["org:org1_aaaaaa", "org:org1_bbbbbb"]}
    run.selectbox[0].set_value(None).run()
    assert not run.exception and json.loads(run.json[0].value) == {"text":"Example Provider"}


def test_result_pages_cover_every_filtered_group(tmp_path, monkeypatch):
    from app import search
    from app.data import Catalogue

    root = tmp_path / "catalogue"
    root.mkdir()
    groups = root / "location_group_export.parquet"
    members = root / "member_filter.parquet"
    with duckdb.connect() as db:
        db.execute("""create table location_group_export as
            select 'b' reference_build_id, 'g'||lpad(i::varchar,3,'0') location_group_id,
                   'Group '||lpad(i::varchar,3,'0') display_name,
                   null::varchar display_address, null::varchar display_town, null::varchar display_postcode,
                   null::varchar grouping_postcode_compact, null::varchar country_names,
                   null::varchar service_categories, 1 member_record_count, 1 identifier_unit_count,
                   null::varchar associated_organisations, null::varchar qualified_identifiers,
                   null::varchar geographies, 'fingerprint' member_set_fingerprint, 'match' match_string,
                   'group-keywords-1' keyword_recipe_version, 'keyword-stopwords-1' stopword_policy_version
            from range(101) t(i)""")
        db.execute("""create table member_filter as
            select reference_build_id, location_group_id, location_group_id source_record_id,
                   'observation' source_observation_id, 'group' facet, location_group_id facet_value,
                   display_name term_text, 'source_observation' evidence_table, location_group_id evidence_id,
                   null::varchar address_id, null::varchar term_normalised
            from location_group_export""")
        db.execute("copy location_group_export to ? (format parquet)", [str(groups)])
        db.execute("copy member_filter to ? (format parquet)", [str(members)])
    assets = {"location_group_export": groups, "member_filter": members}
    monkeypatch.setattr("app.data.verified_asset", lambda *args: assets[args[2]])
    catalogue_ = Catalogue(root, {"build_id": "b", "data_scope": "fixture", "evaluation_date": "2026-12-02"}, "abc")
    total, first = catalogue.results(catalogue_, {})
    later_total, second = catalogue.results(catalogue_, {}, 1)
    assert total == later_total == 101
    assert len(first) == 100 and len(second) == 1
    assert set(first.location_group_id).isdisjoint(second.location_group_id)
    assert second.iloc[0].location_group_id == "g100"

    monkeypatch.setattr(search, "ensure_data", lambda: catalogue_)
    monkeypatch.setattr(search, "show_details", lambda *args: None)
    run = AppTest.from_string("from app.search import render\nrender()", default_timeout=15).run()
    assert not run.exception and len(run.dataframe[0].value) == 100
    assert any("Showing the first 100 locations" in caption.value for caption in run.caption)
    select_location(run, 0)
    next(c for c in run.checkbox if c.label == "Selected location only").check()
    select_location(run, 0)
    assert any("Exports the selected location only as CSV." in caption.value for caption in run.caption)
    next(b for b in run.button if b.label == "Prepare download").click()
    select_location(run, 0)
    files, _ = run.session_state["prepared_export"]
    assert json.loads(files["selection.json"])["selected_groups"] == ["g000"]
    assert json.loads(files["selection.json"])["summary_rows"] == 1

    next(c for c in run.checkbox if c.label == "Selected location only").uncheck().run()
    assert not run.exception
    assert any("all 101 matching locations" in caption.value for caption in run.caption)
    assert "prepared_export" not in run.session_state
    next(b for b in run.button if b.label == "Prepare download").click().run()
    files, _ = run.session_state["prepared_export"]
    assert json.loads(files["selection.json"])["selected_groups"] == []
    assert json.loads(files["selection.json"])["summary_rows"] == 101
    assert all("members.csv" not in c.label for c in run.checkbox)


def test_text_search_matches_area_and_ranks_closer_names_first(tmp_path, monkeypatch):
    from app.data import Catalogue

    root = tmp_path / "catalogue"
    root.mkdir()
    groups = root / "location_group_export.parquet"
    members = root / "member_filter.parquet"
    with duckdb.connect() as db:
        db.execute("""create table location_group_export as select * from (values
            ('b','g1','Alpha Care Home',null,'Brighton','BN1 1AA','BN11AA','England','care_home',1,1,null,null,'local_authority: Brighton and Hove (postcode_lookup)','f1','m1','group-keywords-1','keyword-stopwords-1'),
            ('b','g2','Royal Sussex County Hospital',null,'Brighton','BN2 5BE','BN25BE','England','hospital',2,1,'University Hospitals Sussex NHS Foundation Trust (NHS Trust, operator_of_source_record)',null,'local_authority: Brighton and Hove (postcode_lookup)','f2','m2','group-keywords-1','keyword-stopwords-1'),
            ('b','g3','Brighton General Hospital',null,'Brighton','BN2 3EW','BN23EW','England','hospital',1,1,null,null,'local_authority: Brighton and Hove (postcode_lookup)','f3','m3','group-keywords-1','keyword-stopwords-1')
            ) t(reference_build_id,location_group_id,display_name,display_address,display_town,display_postcode,
                grouping_postcode_compact,country_names,service_categories,member_record_count,identifier_unit_count,
                associated_organisations,qualified_identifiers,geographies,member_set_fingerprint,match_string,
                keyword_recipe_version,stopword_policy_version)""")
        db.execute("""create table member_filter as select * from (values
            ('b','g1','r1','o1','name','Alpha Care Home','Alpha Care Home','source_name','n1',null,'ALPHA CARE HOME'),
            ('b','g1','r1','o1','area','area:lad:bh','Brighton and Hove','entity_location','e1','a1','BRIGHTON AND HOVE'),
            ('b','g2','r2','o2','name','Royal Sussex County Hospital','Royal Sussex County Hospital','source_name','n2',null,'ROYAL SUSSEX COUNTY HOSPITAL'),
            ('b','g2','r2','o2','area','area:lad:bh','Brighton and Hove','entity_location','e2','a2','BRIGHTON AND HOVE'),
            ('b','g2','r2','o2','organisation','org:uhs','University Hospitals Sussex NHS Foundation Trust','entity_location','e2o',null,'UNIVERSITY HOSPITALS SUSSEX NHS FOUNDATION TRUST'),
            ('b','g3','r3','o3','name','Brighton General Hospital','Brighton General Hospital','source_name','n3',null,'BRIGHTON GENERAL HOSPITAL'),
            ('b','g3','r3','o3','area','area:lad:bh','Brighton and Hove','entity_location','e3','a3','BRIGHTON AND HOVE')
            ) t(reference_build_id,location_group_id,source_record_id,source_observation_id,facet,facet_value,
                term_text,evidence_table,evidence_id,address_id,term_normalised)""")
        db.execute("copy location_group_export to ? (format parquet)", [str(groups)])
        db.execute("copy member_filter to ? (format parquet)", [str(members)])
    assets = {"location_group_export": groups, "member_filter": members}
    monkeypatch.setattr("app.data.verified_asset", lambda *args: assets[args[2]])
    catalogue_ = Catalogue(root, {"build_id": "b", "data_scope": "fixture", "evaluation_date": "2026-12-02"}, "abc")

    total, frame = catalogue.results(catalogue_, {"text": "Brighton"})
    assert total == 3
    assert frame.iloc[0].display_name == "Brighton General Hospital"
    assert "Royal Sussex County Hospital" in frame.display_name.tolist()

    total_sussex, frame_sussex = catalogue.results(catalogue_, {"text": "Sussex"})
    assert total_sussex == 1 and frame_sussex.iloc[0].display_name == "Royal Sussex County Hospital"
    assert frame_sussex.iloc[0].organisation_count == 1


def test_historical_records_keeps_start_and_end_from_same_date_type(tmp_path, monkeypatch):
    from app.data import Catalogue

    root = tmp_path / "catalogue"
    root.mkdir()
    assets = {}
    with duckdb.connect() as db:
        tables = {
            "reference_term": """
                select 'b' reference_build_id, 'rt1' reference_term_id, 'Mixed Clinic' term_text,
                       'MIXED CLINIC' term_normalised, 'name' term_kind, 'member_record' evidence_scope,
                       null::varchar identifier_system, 'sr1' source_record_id, 'so1' source_observation_id,
                       'source_name' claim_table, 'sn1' claim_id, true is_historical
            """,
            "source_observation": """
                select 'so1' source_observation_id, 'sr1' source_record_id, 'se1' source_edition_id,
                       'site' record_kind, 'hospital' service_category, 'inactive' record_state,
                       null::date registration_start_date, null::date registration_end_date,
                       date '2010-01-01' legal_start_date, null::date legal_end_date,
                       null::date operational_start_date, date '2024-06-30' operational_end_date
            """,
            "source_record": "select 'sr1' source_record_id, 'MIX1' native_identifier",
            "source_edition": "select 'se1' source_edition_id, 'ods/ets' source_product_id",
            "source_name": "select 'sn1' source_name_id, 'so1' source_observation_id, 'primary' name_kind, 1 ordinal, 'Mixed Clinic' name_text",
            "source_address": "select 'sa1' source_address_id, 'so1' source_observation_id, 'service_location' address_role, 1 ordinal, 'TN24 0LZ' postcode, 'Ashford' town",
        }
        for name, sql in tables.items():
            path = root / f"{name}.parquet"
            db.execute(f"copy ({sql}) to ? (format parquet)", [str(path)])
            assets[name] = path
    monkeypatch.setattr("app.data.verified_asset", lambda *args: assets[args[2]])
    cat = Catalogue(root, {"build_id": "b", "data_scope": "fixture", "evaluation_date": "2026-12-02"}, "abc")
    df = catalogue.historical_records(cat, "Mixed Clinic")
    assert len(df) == 1
    row = df.iloc[0]
    assert row.date_basis == "Operational"
    assert str(row.end_date)[:10] == "2024-06-30"
    assert row.start_date is None or str(row.start_date) == "NaT"


def test_warm_cache_adopts_compatible_release_after_contract_upgrade(build, tmp_path):
    import sqlite3

    remote = MemoryChannel()
    cache = tmp_path / "cache"
    cache.mkdir()
    old_pointer = {
        "channel": "reference-v2",
        "schema_version": "2.0.0",
        "contract_sha256": "0" * 64,
        "build_id": "20261201T120000Z-123456789abc-r1-a1",
        "immutable_release_tag": "reference-v2-20261201T120000Z-123456789abc-r1-a1",
        "manifest_asset": "manifest.json",
        "manifest_sha256": "1" * 64,
        "promoted_at": "2026-12-01T12:00:00Z",
        "promotion_sequence": 1,
        "previous_build_id": None,
        "previous_pointer_sha": None,
        "promotion_kind": "forward",
    }
    with sqlite3.connect(cache / "channel.sqlite") as db:
        db.execute("create table channel(singleton integer primary key check(singleton=1), pointer blob not null)")
        db.execute("insert into channel values (1, ?)", (json.dumps(old_pointer).encode("utf-8"),))
        db.commit()

    # Incompatible sequence-1 pointer blocks stale sequence-1, but permits a compatible sequence-2 upgrade.
    remote.set_build(build, "20261201T120000Z-123456789abc-r2-a1", 1)
    with pytest.raises(ReleaseUnavailable):
        update(cache, REPO, remote)
    remote.set_build(build, "20261202T120000Z-123456789abc-r3-a1", 2)
    upgraded = update(cache, REPO, remote)
    assert upgraded.manifest["build_id"] == "20261202T120000Z-123456789abc-r3-a1" and not upgraded.stale


def test_export_rejects_mutated_parquet_after_initial_verification(v2_release, tmp_path):
    copied = tmp_path / "release"
    shutil.copytree(v2_release, copied)
    cat = local_catalogue(copied)
    target = copied / "location_group_export.parquet"
    with duckdb.connect() as db:
        db.execute(
            f"copy (select * replace ('Tampered' as display_name) from read_parquet('{target.as_posix()}')) "
            f"to '{(tmp_path / 'bad.parquet').as_posix()}' (format parquet)"
        )
    (tmp_path / "bad.parquet").replace(target)
    with pytest.raises(ValueError, match="verification"):
        catalogue.exports(cat, {}, (), False, False)


def test_preview_formats_ni_hsc_trust_area_and_help_helpers():
    import pandas as pd
    import app.help as help_page
    import app.search as search

    preview = pd.DataFrame([{
        "display_name": "Belfast Practice",
        "display_postcode": "BT1 1AA",
        "display_town": "Belfast",
        "country_names": "Northern Ireland",
        "service_categories": "gp",
        "organisation_count": 1,
        "associated_organisations": "Belfast Trust (operator_of_source_record)",
        "display_address": "1 Main Street",
        "geographies": "country: Northern Ireland (product_country)\nhsc_trust_area: Belfast Health and Social Care Trust (source_area)",
        "member_record_count": 1,
        "qualified_identifiers": "ods:NI001",
    }])
    formatted = search._format_preview(preview)
    assert formatted.iloc[0]["health_area"] == "Belfast Health and Social Care Trust"

    hist = pd.DataFrame([
        {"location": "Welsh GP", "postcode": "CF10 1AA", "town": "Cardiff", "service_category": "gp",
         "record_kind": "practice", "record_state": "inactive", "source_product_id": "ods/epraccur",
         "code": "W99001", "start_date": "1974-04-01", "end_date": "2024-01-01", "date_basis": "ODS legal"},
        {"location": "ORD Org", "postcode": None, "town": None, "service_category": None,
         "record_kind": "organisation", "record_state": "active", "source_product_id": "ord/organisation/W999",
         "code": "W999", "start_date": None, "end_date": None, "date_basis": None},
    ])
    out = help_page._format_historical(hist)
    assert out.iloc[0]["Date type"] == "ODS legal (1974 default)"
    assert out.iloc[0]["Status"] == "Closed"
    assert out.iloc[1]["Source"] == "NHS England ODS"
    assert out.iloc[1]["Status"] == "Earlier snapshot"
    assert "no extra details for 3 codes" in help_page._describe_degradation("ORD checks success_empty: 3")


def test_punctuation_only_search_returns_no_locations(build, monkeypatch):
    monkeypatch.setenv("LOCATIONS_MART_DIR", str(build.root))
    app = AppTest.from_file(str(ROOT / "app" / "search.py"), default_timeout=30).run()
    app.text_input[0].set_value("---").run()
    assert not app.exception
    assert any("No locations found" in info.value for info in app.info)
    assert not app.dataframe

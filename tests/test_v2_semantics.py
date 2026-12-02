from datetime import date, datetime, timezone
import json
from pathlib import Path
import shutil
import zipfile

import duckdb
import pytest

from ingest.v2 import bridge
from ingest.v2.checks import validate
from ingest.v2.facts import Facts
from ingest.v2.identity import key
from ingest.v2.package import verify
from ingest.v2.projection import project
from ingest.v2.publisher import build
from ingest.v2.resolution import resolve
from ingest.v2.serving import interfaces
from ingest.v2.stage import connect, stage
from ingest.v2.storage import Writer, literal

ROOT = Path(__file__).resolve().parents[1]
DATE = date(2026, 12, 2)


@pytest.fixture
def stage_db(tmp_path):
    db = connect(tmp_path/"catalogue.duckdb")
    stage(db, ROOT/"dbt/fixtures", tmp_path, DATE)
    yield db
    db.close()


def test_guarded_components_require_coherent_addresses_and_company_identity(stage_db):
    writer = Writer(stage_db)
    facts = Facts(writer,DATE)
    providers = [
        ("cqc_provider","1-001","Anchor Legal","1 Legal Street","12345678"),
        ("ciw_provider","CMP-02","Shared Identity","2 Shared Office","12345678"),
        ("care_inspectorate_provider","SP0003","Shared Identity","2 Shared Office","22345678"),
    ]
    for ns,code,name,street,company in providers:
        facts.product = {"cqc_provider":"cqc/locations","ciw_provider":"ciw/services",
                         "care_inspectorate_provider":"care_inspectorate/services"}[ns]
        facts.edition=stage_db.execute("select source_edition_id from source_edition where source_product_id=?",
                                       [facts.product]).fetchall()[0][0]
        facts.locator="fixture:provider"
        record=facts.record(ns,code)
        facts.observe(record,ns,dict(code=code,provider_name=name,address_1=street,town="Ashford",
                                    postcode="TN24 0LZ",company_number=company),"code","organisation","embedded_endpoint")
    writer.flush()
    resolve(stage_db,enable_address=True)
    outcomes=stage_db.execute("""select reason_code,decision_outcome from resolution_decision
        where decision_kind='organisation_identity_link'""").fetchall()
    assert ("qualified_identifier","accepted") in outcomes
    assert ("component_conflict","withheld") in outcomes
    orgs=dict(stage_db.execute("""select r.native_identifier,m.organisation_id from source_record r
        join organisation_record m using(source_record_id) where r.native_identifier in ('1-001','CMP-02','SP0003')""").fetchall())
    assert orgs["1-001"]==orgs["CMP-02"]!=orgs["SP0003"]
    project(stage_db,DATE,{"requests":[]})
    validate(stage_db)


def test_validator_rejects_missing_mapping_half_code_and_wrong_claim_owner(stage_db):
    resolve(stage_db)
    project(stage_db,DATE,{"requests":[]})
    validate(stage_db)
    cases=[
        ("delete from location_record where location_record_id=(select min(location_record_id) from location_record)",
         "one eligible mapping"),
        ("update search_entity set code_system=null where code is not null","qualified display code"),
        ("""update resolution_evidence set evidence_id=(select min(source_identifier_id) from source_identifier)
            where evidence_table='source_identifier' and evidence_side='left'""","resolution evidence target"),
        ("delete from entity_alias where is_preferred","preferred alias"),
    ]
    for sql,message in cases:
        stage_db.execute("begin transaction")
        stage_db.execute(sql)
        with pytest.raises(ValueError,match=message):
            validate(stage_db)
        stage_db.execute("rollback")


def test_provider_field_blank_and_unrelated_bulk_edit_compare_at_native_grain(v2_release,tmp_path):
    raw=tmp_path/"raw"
    shutil.copytree(ROOT/"dbt/fixtures",raw)
    rqia=raw/"rqia/services.csv"
    rqia.write_text(rqia.read_text().replace("Example Belfast Care",""),encoding="utf-8")
    cqc=raw/"cqc/locations.csv"
    header,*rows=cqc.read_text(encoding="utf-8").splitlines()
    cqc.write_text("\n".join([header,*reversed(rows)]).replace("Example Nursing Home","Example Nursing Centre")+"\n",encoding="utf-8")
    dest=tmp_path/"adjacent"
    build(raw,dest,fixtures=True,previous=v2_release,now=datetime(2026,12,3,tzinfo=timezone.utc))
    with zipfile.ZipFile(dest/"location-reference-bundle.zip") as archive:
        diff=json.loads(archive.read("release_diff.json"))
    assert diff["comparison_kind"]=="adjacent_v2"
    assert any(d["reasons"]==["provider_text_changed"] and d["previous_claims"] and d["claims"]
               for d in diff["identity_change_details"].values())
    with duckdb.connect() as db:
        old=v2_release/"reference_term.parquet"
        new=dest/"reference_term.parquet"
        exact=db.execute(f"""select p.reference_term_id,c.reference_term_id,
                  p.match_input_fingerprint,c.match_input_fingerprint
              from read_parquet({literal(old)}) p join read_parquet({literal(new)}) c
              using(source_record_id,term_text,evidence_scope)
              where p.term_text='Ward Brand' and p.current_eligible and c.current_eligible""").fetchall()
        assert len(exact)==1 and exact[0][0]!=exact[0][1] and exact[0][2]==exact[0][3]
        changed=db.execute("""select count(*) from read_parquet(?) where record_type='source_record'
                               and change_reason='native_fact_changed'""",[str(dest/"entity_changes.parquet")]).fetchall()[0][0]
        assert changed==2


def test_eligible_bridge_assertion_and_same_source_facts_after_expiry(tmp_path):
    raw=ROOT/"dbt/fixtures"
    codes=bridge.universe(raw,evaluation=DATE)
    code=codes[0]
    response=dict(code=code,name="Example community hospital",status="Active",record_class="RC2",
                  updated="2026-11-01",dates=[["Operational","2009-01-01",None]],
                  roles=[["RO148","0012",True,"Active",[["Operational","2009-01-01",None]]]],premises={},
                  relationships=[dict(code="RE6",instance="000828",status="Active",target="7A4",
                                      target_role="RO142",role_instance="0048",dates=[["Operational","2009-01-01",None]]),
                                 dict(code="RE5",instance="000829",status="Active",target="W001",
                                      target_role="RO185",role_instance="0049",dates=[])])
    entries={code:dict(bridge.blank(),facts=response,last_success_at="2026-11-04T10:00:00Z",
                       last_attempt_at="2026-11-04T10:00:00Z",response_sha256=bridge.checksum(response))}
    artifact=tmp_path/"ord.json"
    bridge.write_artifact(artifact,codes,entries)
    facts=[]
    for elapsed,day in ((28,DATE),(29,date(2026,12,3))):
        root=tmp_path/str(elapsed)
        root.mkdir()
        with connect(root/"db.duckdb") as db:
            stage(db,raw,root,day,artifact)
            resolve(db)
            project(db,day,json.loads((root/"acquisition_status.json").read_text()))
            validate(db)
            assert db.execute("""select interpretation_kind,target_role_code from source_relationship
                     where native_relationship_id='000829'""").fetchall()==[("geography_of_source_record","RO185")]
            facts.append(db.execute("""select r.assertion_id,l.association_state,l.freshness_state,
                    l.current_eligible,r.target_role_instance_id from entity_location l
                    join source_relationship r using(assertion_id) where r.native_relationship_id='000828'""").fetchall()[0])
    assert facts[0][0]==facts[1][0]
    assert facts[0][1:]==("current","cached_usable",True,"0048")
    assert facts[1][1:]==("unknown","stale",False,"0048")


def test_sanitized_public_projection_keeps_premises_and_suppresses_unqualified_office(tmp_path):
    from ingest.v2.products import project_file,read_projection

    (tmp_path/"cqc").mkdir()
    file=tmp_path/"cqc/locations.csv"
    file.write_text("""cqc_location_id,name,postcode,provider_id,provider_name,provider_ownership,provider_address_1,provider_postcode,manager_name
1-1,Example Service,TN24 0LZ,1-10,Example Person,Individual,Private office fixture,ME7 8YH,Discard Fixture
1-2,Example NHS Service,TN24 0LZ,1-11,Example NHS Trust,NHS Body,Public office fixture,TN24 0LZ,Discard Fixture
""",encoding="utf-8")
    cache=tmp_path/"public.jsonl"
    project_file(tmp_path,"cqc/locations",cache)
    projected=[row for _,row in read_projection(cache,"cqc/locations")]
    assert projected[0]["postcode"]=="TN24 0LZ" and "provider_address_1" not in projected[0]
    assert projected[1]["provider_address_1"]=="Public office fixture"
    assert b"Discard Fixture" not in cache.read_bytes() and b"Private office fixture" not in cache.read_bytes()


def test_non_empty_closed_terms_are_opt_in_and_do_not_acquire_a_group(v2_release):
    with duckdb.connect() as db:
        terms=db.execute("""select is_historical,current_eligible,location_group_id,claim_table
            from read_parquet(?) where term_text='Former Example Home'""",
            [str(v2_release/"reference_term.parquet")]).fetchall()
    assert terms==[(True,False,None,"source_name")]
    assert verify(v2_release/"location-reference-bundle.zip", v2_release)["comparison_kind"]=="first_v2"

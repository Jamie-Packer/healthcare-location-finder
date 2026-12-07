from datetime import date, datetime, timezone
import json
from pathlib import Path
import shutil

import duckdb
import pytest

from ingest.v2 import bridge
from ingest.v2.checks import validate
from ingest.v2.facts import Facts
from ingest.v2.identity import key
from ingest.v2.package import asset, verify, write_json
from ingest.v2.projection import project
from ingest.v2.publisher import build
from ingest.v2.resolution import resolve
from ingest.v2.serving import interfaces
from ingest.v2.serving_checks import verify_terms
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


def test_optional_address_rule_only_matches_agreed_current_offices(stage_db):
    writer = Writer(stage_db)
    facts = Facts(writer, DATE)
    facts.product = "cqc/locations"
    facts.edition = edition(stage_db, facts.product)
    offices = {
        "AUTH-A": (("1 Old Street", "2020-01-01"), ("9 New Street", "2026-06-01")),
        "AUTH-B": (("1 Old Street", "2026-01-01"),),
        "AUTH-C": (("9 New Street", "2026-01-01"),),
        "AUTH-D": (("9 New Street", "2026-06-01"), ("3 Other Street", None)),
    }
    for code, addresses in offices.items():
        rid = facts.record("cqc_provider", code)
        for address, updated in addresses:
            facts.locator = f"{code}:{address}"
            facts.observe(rid, "cqc_provider", dict(code=code, provider_name="Shared Authority",
                          provider_ownership="Local Authority", address_1=address, town="Ashford", postcode="TN24 0LZ",
                          updated=updated), "code", "organisation", "embedded_endpoint")
    writer.flush()
    resolve(stage_db, enable_address=True)
    orgs = dict(stage_db.execute("""select r.native_identifier, m.organisation_id
        from source_record r join organisation_record m using(source_record_id)
        where starts_with(r.native_identifier, 'AUTH-')""").fetchall())
    assert orgs["AUTH-A"] == orgs["AUTH-C"]
    assert len(set(orgs.values())) == 3
    assert stage_db.execute("""select distinct a.address_line_1 from resolution_decision d
        join resolution_evidence e using(resolution_decision_id) join source_address a on a.source_address_id=e.evidence_id
        where d.reason_code='exact_name_address' and d.decision_outcome='accepted'""").fetchall() == [("9 New Street",)]
    assert stage_db.execute("""select distinct rule_version from resolution_decision
        where reason_code='exact_name_address' and decision_outcome='accepted'""").fetchall() == [("org-conformance-2",)]
    assert stage_db.execute("""select distinct a.address_line_1 from resolution_decision d
        join resolution_evidence e using(resolution_decision_id) join source_address a on a.source_address_id=e.evidence_id
        where d.decision_outcome='ambiguous' and e.evidence_role='conflicting_claim'""").fetchall() == [("3 Other Street",)]
    project(stage_db, DATE, {"requests": []})
    validate(stage_db)


@pytest.mark.parametrize("ods_company", [None, "22345678"])
def test_legacy_nhs_crosswalk_checks_company_conflicts_and_supports_the_site(stage_db, ods_company):
    writer = Writer(stage_db)
    for namespace, code, company in (("cqc_provider", "RXX", "12345678"),
                                     ("cqc_provider", "1-201", "12345678"), ("ods", "RXX", ods_company)):
        if company is None:
            continue
        oid = stage_db.execute("""select source_observation_id from source_observation join source_record using(source_record_id)
            where record_namespace=? and canonical_identifier=? and record_kind='organisation'""", [namespace, code]).fetchall()[0][0]
        writer.add("source_identifier", source_identifier_id=key("si1", oid, "company_number", company),
                   source_observation_id=oid, source_field="company_number", identifier_system="uk_companies_house",
                   identifier_value=company, identifier_canonical=company, identifier_role="legal_registration",
                   claim_basis="source_asserted")
    writer.flush()
    resolve(stage_db)
    outcome = "accepted" if ods_company is None else "withheld"
    for kind, code, reason in (
            ("organisation_identity_link", "RXX", "conflicting_identifier"),
            ("location_identity_link", "RX3", "insufficient_evidence")):
        assert stage_db.execute("""select decision_outcome, reason_code from resolution_decision d
            join source_record a on a.source_record_id=d.left_record_id
            join source_record b on b.source_record_id=d.right_record_id
            where decision_kind=? and a.canonical_identifier=? and b.canonical_identifier=?""", [kind, code, code]).fetchall() == [
            (outcome, "legacy_validated_cross_reference" if ods_company is None else reason)
        ]
    if ods_company is None:
        assert stage_db.execute("""select count(distinct organisation_id) from organisation_record
            join source_record using(source_record_id) where canonical_identifier in ('RXX','1-201')""").fetchall() == [(2,)]
    project(stage_db, DATE, {"requests": []})
    validate(stage_db)


def test_distinct_explicit_site_targets_are_ambiguous(stage_db):
    oid = stage_db.execute("""select source_observation_id from source_observation join source_record using(source_record_id)
        where record_namespace='cqc_location' and canonical_identifier='1-100'""").fetchall()[0][0]
    writer = Writer(stage_db)
    writer.add("source_identifier", source_identifier_id=key("si1", oid, "ods_code", "RX3"),
               source_observation_id=oid, source_field="ods_code", identifier_system="ods",
               identifier_value="RX3", identifier_canonical="RX3", identifier_role="same_record_cross_reference",
               claim_basis="source_asserted")
    writer.flush()
    resolve(stage_db)
    assert stage_db.execute("""select ods.canonical_identifier, d.decision_outcome, d.reason_code
        from resolution_decision d join source_record cqc on cqc.canonical_identifier='1-100'
            and cqc.source_record_id in (d.left_record_id,d.right_record_id)
        join source_record ods on ods.source_record_id in (d.left_record_id,d.right_record_id) and ods.record_namespace='ods'
        where decision_kind='location_identity_link' order by 1""").fetchall() == [
        ("RX1", "ambiguous", "ambiguous_target"), ("RX3", "ambiguous", "ambiguous_target"),
    ]


@pytest.mark.parametrize("sibling_code,sibling_date,accepted", [
    ("RXLINK", None, True), ("RXOTHER", None, False),
    ("RXOTHER", "2020-01-01", True), ("RXABSENT", None, False),
])
def test_explicit_site_link_distinguishes_observation_ties_from_code_conflicts(
        stage_db, sibling_code, sibling_date, accepted):
    writer = Writer(stage_db)
    facts = Facts(writer, DATE)
    facts.product = "ods/ets"
    facts.edition = edition(stage_db, facts.product)
    for code, name, updated in (("RXLINK", "Linked Hospital", "2026-06-01"),
                                 ("RXLINK", "Linked Annex", None),
                                 ("RXOTHER", "Another Hospital", "2026-06-01")):
        facts.locator = name
        facts.consume(dict(code=code, name=name, postcode="TN24 0LZ", updated=updated), "code", "ods", "site", "ods")
    facts.product = "cqc/locations"
    facts.edition = edition(stage_db, facts.product)
    for name, code, updated in (("Different Clinic", "RXLINK", "2026-06-01"),
                                 ("Different Annex", sibling_code, sibling_date)):
        facts.locator = name
        facts.consume(dict(cqc_location_id="1-LINK", name=name, postcode="SW1A 1AA", ods_code=code, updated=updated),
                      "cqc_location_id", "cqc_location", "service", "cqc")
    writer.flush()
    # These appended addresses arrive after the fixture's lookup stage.
    stage_db.execute("""update source_address a set postcode_lookup_outcome='current',
        postcode_lookup_rule='nspl-1', postcode_lookup_source_edition_id=(
            select source_edition_id from source_edition where source_product_id='ons/postcodes')
        where a.postcode_compact in (select postcode_compact from geo_postcodes where not terminated::boolean)""")
    resolve(stage_db)
    outcomes = stage_db.execute("""select distinct decision_outcome from resolution_decision d
        join source_record r on r.source_record_id in (d.left_record_id,d.right_record_id)
        where r.native_identifier='1-LINK' and d.decision_kind='location_identity_link'""").fetchall()
    assert outcomes == [("accepted" if accepted else "ambiguous",)]
    assert stage_db.execute("""select count(distinct location_group_id) from location_record
        join source_record using(source_record_id) where native_identifier in ('1-LINK','RXLINK')""").fetchall() == [
        (1 if accepted else 2,)]
    assert stage_db.execute("select observation_conflict from selected where code='RXLINK'").fetchall() == [(True,)]
    project(stage_db, DATE, {"requests": []})
    validate(stage_db)


@pytest.mark.parametrize("terminated", [False, True])
def test_tied_observations_keep_the_product_country_without_a_current_postcode(stage_db, terminated):
    writer = Writer(stage_db)
    facts = Facts(writer, DATE)
    facts.product = "ods/wlhbsite"
    facts.edition = edition(stage_db, facts.product)
    for code, name, updated in (("RXONE", "One", "2026-06-01"),
                                 ("RXTWO", "Two", "2026-06-01"), ("RXTWO", "Two Annex", None)):
        facts.locator = name
        facts.consume(dict(code=code, name=name, updated=updated, postcode="CF10 1AA" if terminated else None),
                      "code", "ods", "site", "ods")
    writer.flush()
    if terminated:
        stage_db.execute("update geo_postcodes set terminated=true where postcode_compact='CF101AA'")
        stage_db.execute("""update source_address set postcode_lookup_outcome='terminated',
            postcode_lookup_rule='nspl-1', postcode_lookup_source_edition_id=(
                select source_edition_id from source_edition where source_product_id='ons/postcodes')
            where postcode_compact='CF101AA'""")
    resolve(stage_db)
    project(stage_db, DATE, {"requests": []})
    interfaces(stage_db, "country-tie-build")
    assert stage_db.execute("""select r.native_identifier,e.display_name,l.geography_basis,l.current_eligible
        from entity_location l join source_record r using(source_record_id) join search_entity e using(entity_id)
        where r.native_identifier in ('RXONE','RXTWO') and e.entity_type='country' and l.current_eligible order by 1""").fetchall() == [
        ("RXONE", "Wales", "product_country", True), ("RXTWO", "Wales", "product_country", True)]
    assert stage_db.execute("""select count(distinct m.source_record_id) from member_filter m
        join source_record r using(source_record_id) where r.native_identifier in ('RXONE','RXTWO')
        and facet='country' and facet_value='Wales'""").fetchall() == [(2,)]
    validate(stage_db)


@pytest.mark.parametrize("states", [("CLOSED", "ACTIVE"), ("ACTIVE", "CLOSED")])
def test_repeated_area_claim_belongs_to_each_observation_regardless_of_row_order(stage_db, states):
    writer = Writer(stage_db)
    facts = Facts(writer, DATE)
    facts.product = "phs/hospitals"
    facts.edition = edition(stage_db, facts.product)
    for state in states:
        facts.locator = state
        facts.consume(dict(hospital_code="H-REPEATED", name="Geography Hospital", status=state,
                           health_board_code="S08000999"), "hospital_code", "phs_hospital", "site", "phs")
    writer.flush()
    resolve(stage_db)
    project(stage_db, DATE, {"requests": []})
    interfaces(stage_db, "geography-repeat-build")
    assert stage_db.execute("""select o.record_state,a.evaluated_state from linked_assertions a
        join source_record r on r.source_record_id=a.subject_record_id
        join source_observation o on o.source_observation_id=a.subject_observation_id
        where r.native_identifier='H-REPEATED' and a.interpretation_kind='geography_of_source_record'
        order by 1""").fetchall() == [("active", "current"), ("inactive", "historical")]
    assert stage_db.execute("""select count(*) from member_filter m join source_record r using(source_record_id)
        where r.native_identifier='H-REPEATED' and facet='area'
        and facet_value='area:scotland_health_board:S08000999'""").fetchall() == [(1,)]
    validate(stage_db)


def test_company_number_conformance_does_not_support_legacy_site_link(stage_db):
    facts = Facts(Writer(stage_db), DATE)
    oid = stage_db.execute("select source_observation_id from source_observation where source_record_id=?",
                           [key("sr1", "ods", "IND")]).fetchone()[0]
    facts.w.add("source_identifier", source_identifier_id=key("si1", oid, "company_number", "12345678"),
                source_observation_id=oid, source_field="company_number", identifier_system="uk_companies_house",
                identifier_value="12345678", identifier_canonical="12345678", identifier_role="legal_registration",
                claim_basis="source_asserted")
    facts.product = "cqc/locations"
    facts.edition = edition(stage_db, facts.product)
    facts.locator = "independent-site"
    facts.consume(dict(code="IND1", name="Regulator site", postcode="TN24 0LZ", provider_id="1-999",
                       provider_name="Independent provider", company_number="12345678"),
                  "code", "cqc_location", "service", "cqc")
    facts.w.flush()
    resolve(stage_db)
    assert stage_db.execute("""select decision_kind, decision_outcome, reason_code
        from resolution_decision d join source_record a on a.source_record_id=d.left_record_id
        join source_record b on b.source_record_id=d.right_record_id
        where (a.canonical_identifier='IND' and b.canonical_identifier='1-999')
           or (b.canonical_identifier='IND' and a.canonical_identifier='1-999')
           or (a.canonical_identifier='IND1' and b.canonical_identifier='IND1')
        order by decision_kind""").fetchall() == [
        ("location_identity_link", "withheld", "insufficient_evidence"),
        ("organisation_identity_link", "accepted", "qualified_identifier"),
    ]


@pytest.mark.parametrize(("label", "name", "kind", "category", "decision"), [
    ("GP Services", "Hospital Road Surgery", "service", "gp", None),
    ("Community based adult social care services", "Hospital to Home Care", "service_base", "home_care", "withheld"),
])
def test_explicit_cqc_category_precedes_hospital_name(stage_db, label, name, kind, category, decision):
    facts = Facts(Writer(stage_db), DATE)
    facts.product = "cqc/locations"
    facts.edition = edition(stage_db, facts.product)
    facts.locator = "category-and-site-code"
    record = facts.record("cqc_location", "1-999")
    oid = facts.observe(record, "cqc_location", dict(code="1-999", name=name, primary_category=label,
                                                    ods_code="IND1" if decision else None,
                                                    postcode="TN24 0LZ", care_home="N"),
                        "code", "service")
    facts.w.flush()
    resolve(stage_db)
    assert stage_db.execute("""select record_kind, service_category from source_observation
        where source_observation_id=?""", [oid]).fetchone() == (kind, category)
    assert stage_db.execute("""select decision_outcome from resolution_decision
        where decision_kind='location_identity_link' and ? in (left_record_id,right_record_id)""", [record]).fetchall() == (
        [(decision,)] if decision else []
    )


def test_rqia_independent_hospital_categories_preserve_native_scope(stage_db):
    facts = Facts(Writer(stage_db), DATE)
    facts.product = "rqia/services"
    facts.edition = edition(stage_db, facts.product)
    for code, name, label in (
        ("IH1", "Example Hospital", "Independent Hospital (IH)"),
        ("IH2", "Example Centre", "Independent Hospital (IH)"),
        ("IH3", "Example Dental Hospital", "Independent Hospital (IH) - Dental Treatment"),
    ):
        facts.locator = code
        rid = facts.record("rqia_service", code)
        facts.observe(rid, "rqia_service", dict(code=code, name=name, category=label), "code", "service")
    facts.w.flush()
    assert stage_db.execute("""select canonical_identifier, service_category from source_observation
        join source_record using(source_record_id) where canonical_identifier in ('IH1','IH2','IH3') order by 1""").fetchall() == [
        ("IH1", "hospital"), ("IH2", "other"), ("IH3", "other"),
    ]


def test_newer_organisation_name_supersedes_current_alias_but_retains_source(stage_db):
    facts = Facts(Writer(stage_db), DATE)
    facts.product = "ods/etr"
    facts.edition = edition(stage_db, facts.product)
    rid = facts.record("ods", "NEWORG")
    for label, updated in (("Alpha Provider", "2020-01-01"), ("Zebra Provider", "2026-06-01")):
        facts.locator = updated
        facts.observe(rid, "ods", dict(code="NEWORG", name=label, status="ACTIVE", updated=updated),
                      "code", "organisation")
    facts.w.flush()
    resolve(stage_db)
    project(stage_db, DATE, {"requests": []})
    assert stage_db.execute("""select organisation_name, organisation_name_group_key, alias_text, is_preferred
        from organisation join search_entity using(organisation_id) join entity_alias using(entity_id)
        where anchor_record_id=? order by alias_text""", [rid]).fetchall() == [
        ("Zebra Provider", key("ong1", "name-norm-1", "ZEBRA PROVIDER"), "Zebra Provider", True),
    ]
    assert stage_db.execute("""select n.name_text from source_name n join source_observation o using(source_observation_id)
        where o.source_record_id=? order by n.name_text""", [rid]).fetchall() == [("Alpha Provider",), ("Zebra Provider",)]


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
        ("update resolution_decision set right_record_id=null where decision_kind='location_identity_link'",
         "decision direction"),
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
    diff=json.loads((dest/"release_diff.json").read_bytes())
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
    response=dict(code=code,name="Example ORD hospital",status="Active",record_class="RC2",
                  updated="2026-11-01",dates=[["Operational","2009-01-01",None],["Operational","not-a-date",None]],
                  roles=[["RO148","0012",True,"Active",[["Operational","2009-01-01",None]]]],
                  relationships=[dict(code="RE6",instance="000828",status="Active",target="7A4",
                                      target_role="RO142",role_instance="0048",
                                      dates=[["Legal","2006-01-01","2008-01-01"],
                                             ["Operational","2009-01-01",None],
                                             ["Operational","2011-01-01","2012-01-01"]]),
                                 dict(code="RE6",instance="000830",status="Inactive",target="7A4",
                                      target_role="RO142",role_instance=None,dates=[["Legal","2000-01-01","2008-01-01"]]),
                                 dict(code="RE6",instance="000831",status="Unknown",target="7A5",
                                      target_role="RO142",role_instance="0050",
                                      dates=[["Operational","not-a-date",None],
                                             ["Operational","2020-01-01","2020-06-01"]]),
                                 dict(code="RE6",instance="000832",status="Active",target="7A4",
                                      target_role="RO142",role_instance="0051",
                                      dates=[["Operational","2019-01-01","2019-06-01"]]),
                                 dict(code="RE6",instance="000833",status="Active",target="7A4",
                                      target_role="RO142",role_instance="0052",
                                      dates=[["Operational","2019-01-01",None],
                                             ["Operational","2019-01-01","not-a-date"]]),
                                 dict(code="RE6",instance="000834",status="Active",target="7A4",
                                      target_role="RO142",role_instance="0053",
                                      dates=[["Operational",None,None],["Legal","2019-01-01","2019-06-01"]]),
                                 dict(code="RE5",instance="000829",status="Active",target="W001",
                                      target_role="RO185",role_instance="0049",dates=[])],
                  premises={"PostCode":"TN24 0LZ"})
    entries={code:dict(bridge.blank(),lookup_outcome="success_nonempty",facts=response,last_success_at="2026-11-04T10:00:00Z",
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
            assert db.execute("""select o.record_state, a.value_text from source_relationship r
                join source_observation o on o.source_observation_id=r.subject_observation_id
                join source_attribute a on a.source_observation_id=o.source_observation_id
                where r.native_relationship_id='000828' and a.attribute_key='observation_date_issue'""").fetchall() == [
                ("active", "unselected_invalid_interval"),
            ]
            if elapsed == 28:
                interfaces(db, "bridge-name-test")
                assert db.execute("""select d.value_text, d.current_eligible from group_member_detail d
                    join source_observation o using(source_observation_id) join source_edition e using(source_edition_id)
                    where d.detail_kind='name' and e.source_product_id=?""", [f"{bridge.PRODUCT}/{code}"]).fetchall() == [
                    (response["name"], False),
                ]
                assert not db.execute("select 1 from member_filter where term_text=?", [response["name"]]).fetchall()
            assert db.execute("""select interpretation_kind,target_role_code from source_relationship
                     where native_relationship_id='000829'""").fetchall()==[("geography_of_source_record","RO185")]
            assert db.execute("""select association_state,eligibility_basis from entity_location
                join source_relationship using(assertion_id) where native_relationship_id='000830'""").fetchall() == [
                ("historical", "explicit_ended")
            ]
            assert db.execute("""select r.operational_start_date,r.operational_end_date,a.value_text
                from source_relationship r join source_attribute a on a.source_observation_id=r.subject_observation_id
                and a.source_field=r.source_locator||'.Date'
                where r.native_relationship_id='000828' and a.attribute_key='native_relationship_intervals'""").fetchone() == (
                date(2009,1,1), None, bridge.canonical(response["relationships"][0]["dates"])
            )
            assert db.execute("""select operational_start_date,operational_end_date,association_state,value_text
                from source_relationship r join entity_location l using(assertion_id)
                left join source_attribute a on a.source_observation_id=r.subject_observation_id
                and a.source_field=r.source_locator||'.Date' and a.attribute_key='relationship_date_issue'
                where r.native_relationship_id='000831'""").fetchone() == (
                date(2020,1,1), date(2020,6,1), "historical", "unselected_invalid_interval")
            assert db.execute("""select association_state,eligibility_basis from entity_location
                join source_relationship using(assertion_id) where native_relationship_id='000832'""").fetchall() == [
                ("conflicted", "conflicting_evidence")
            ]
            assert db.execute("""select native_relationship_id,association_state,eligibility_basis,current_eligible
                from entity_location join source_relationship using(assertion_id)
                where native_relationship_id in ('000833','000834') order by 1""").fetchall() == [
                ("000833", "unknown", "no_current_evidence", False),
                ("000834", "conflicted", "conflicting_evidence", False),
            ]
            assert db.execute("""select postcode_lookup_outcome from source_address a
                join source_edition e on e.source_edition_id=(
                    select source_edition_id from source_observation o
                    where o.source_observation_id=a.source_observation_id)
                where e.source_product_id like 'ord/%' and a.postcode_compact='TN240LZ'""").fetchall() == [("current",)]
            facts.append(db.execute("""select r.assertion_id,l.association_state,l.freshness_state,
                    l.current_eligible,r.target_role_instance_id from entity_location l
                    join source_relationship r using(assertion_id) where r.native_relationship_id='000828'""").fetchall()[0])
    assert facts[0][0]==facts[1][0]
    assert facts[0][1:]==("current","cached_usable",True,"0048")
    assert facts[1][1:]==("unknown","stale",False,"0048")


def test_ord_preserves_an_invalid_sibling_on_the_observation(stage_db):
    facts = Facts(Writer(stage_db), DATE)
    code = "X00001"
    dates = [["Operational", "2020-01-01", None], ["Operational", "not-a-date", None]]
    record = dict(code=code, name="Example organisation", status="Active", record_class="RC1",
                  roles=[], premises={}, updated=None, dates=dates, relationships=[])
    requests = {"requests": [{"canonical_identifier": code, "source_edition_id": "example-ord",
                              "response_sha256": bridge.checksum(record)}]}
    bridge.include(facts, requests, {code: {"facts": record}})
    facts.w.flush()
    assert stage_db.execute("""select record_state, operational_start_date, attribute_key, value_text
        from source_observation join source_attribute using(source_observation_id)
        where source_edition_id='example-ord' and attribute_key in ('native_date_intervals','observation_date_issue')
        order by attribute_key""").fetchall() == [
        ("active", date(2020, 1, 1), "native_date_intervals", bridge.canonical(dates)),
        ("active", date(2020, 1, 1), "observation_date_issue", "unselected_invalid_interval"),
    ]


def test_bulk_ods_operator_keeps_invalid_dates_without_current_eligibility(stage_db):
    facts = Facts(Writer(stage_db), DATE)
    facts.product = "ods/epraccur"
    facts.edition = edition(stage_db, facts.product)
    facts.records.add(key("sr1", "ods", "7A4"))
    for code, end in (("W99888", "not-a-date"), ("W99889", "2019-01-01")):
        facts.locator = code
        facts.consume(dict(code=code, name="Example practice", status="Active", operator="7A4",
                           operator_legal_start="2020-01-01", operator_legal_end=end),
                      "code", "ods", "practice", "ods")
    facts.w.flush()
    resolve(stage_db)
    project(stage_db, DATE, {"requests": []})
    assert stage_db.execute("""select s.canonical_identifier, a.value_text, association_state, eligibility_basis
        from entity_location l join source_relationship r using(assertion_id)
        join source_record s on s.source_record_id=r.subject_record_id
        join source_attribute a on a.source_observation_id=r.subject_observation_id
        where s.canonical_identifier in ('W99888','W99889') and a.attribute_key='operator_legal_end'
        order by 1""").fetchall() == [
        ("W99888", "not-a-date", "unknown", "no_current_evidence"),
        ("W99889", "2019-01-01", "unknown", "no_current_evidence"),
    ]
    validate(stage_db)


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
    assert not list(v2_release.glob("*.csv"))
    assert sorted(p.name for p in v2_release.glob("*.zip")) == ["source-cache.zip"]
    assert verify(v2_release)["comparison_kind"]=="first_v2"


def test_detail_preserves_same_named_geography_levels(stage_db):
    stage_db.execute("update geo_LAD set name='Kent' where code='E07000001'")
    resolve(stage_db)
    project(stage_db, DATE, {"requests": []})
    interfaces(stage_db, "geography-test-build")
    assert stage_db.execute("""select d.native_label, d.evidence_id from group_member_detail d
        join source_record r using(source_record_id)
        where r.canonical_identifier='1-100' and d.detail_kind='geography' and d.value_text='Kent'
        order by d.native_label""").fetchall() == [
        (f"{level}:postcode_lookup", claim) for level in ("county", "local_authority")
        for (claim,) in stage_db.execute("""select a.source_address_id from source_address a
            join source_observation o using(source_observation_id) join source_record r using(source_record_id)
            where r.canonical_identifier='1-100'""").fetchall()
    ]


def test_same_group_key_with_disjoint_members_reports_scope_change(stage_db):
    from ingest.v2.changes import structural

    resolve(stage_db)
    for table in ("location_group", "location_record", "organisation", "organisation_record",
                  "source_attribute", "source_observation", "source_edition", "source_relationship", "source_record"):
        stage_db.execute(f"create table old_{table} as select * from {table}")
    gid, member = stage_db.execute("""select g.location_group_id, r.source_record_id
        from location_group g join location_record r using(location_group_id)
        where g.member_record_count=1 order by g.location_group_id limit 1""").fetchone()
    stage_db.execute("update old_location_record set source_record_id='prior-member' where location_group_id=?", [gid])
    writer = Writer(stage_db)
    details = structural(stage_db, writer, "before", "after")
    writer.flush()
    change_id, scope, witness = stage_db.execute("""select identity_change_id, scope_comparison, evidence_source_record_id
        from identity_changes where previous_entity_id=? and entity_id=? and change_kind='membership_changed'""",
        [gid, gid]).fetchone()
    assert (scope, witness) == ("changed_member_set", None)
    assert details[change_id] == {"reasons": ["membership_changed"], "previous_members": ["prior-member"], "members": [member]}


def test_current_observation_policy_and_complete_pair_preference(stage_db, tmp_path):
    from app.catalogue import date_conflicts

    writer = Writer(stage_db)
    facts = Facts(writer, DATE)
    facts.product = "ods/ets"
    facts.edition = stage_db.execute("select source_edition_id from source_edition where source_product_id='ods/ets'").fetchall()[0][0]
    rows = (
        ("DATE1", {"valid_to": "2020-01-01", "status": "ACTIVE"}, "active"),
        ("DATE2", {"legal_end": "31/13/2020", "status": "ACTIVE"}, "unknown"),
        ("DATE3", {"legal_start": "2027-01-01", "status": "ACTIVE"}, "unknown"),
        ("DATE4", {"name": "Conflicted Clinic", "legal_end": "2020-01-01", "status": "ACTIVE"}, "unknown"),
        ("DATE5", {"legal_end": "2020-01-01"}, "inactive"),
        ("DATE1", {"name": "New incomplete", "postcode": "", "updated": "2026-11-01"}, "active"),
    )
    for code, edits, expected in rows:
        row = dict(code=code, name="Earlier complete", postcode="TN24 0LZ", updated="2020-01-01")
        row.update(edits)
        facts.locator = code
        oid = facts.observe(facts.record("ods", code), "ods", row, "code", "site")
        writer.flush()
        assert stage_db.execute("select record_state from source_observation where source_observation_id=?", [oid]).fetchall() == [(expected,)]
    resolve(stage_db)
    assert stage_db.execute("select code, label, pc from selected where code like 'DATE%'").fetchall() == [
        ("DATE1", "New incomplete", None)
    ]
    assert stage_db.execute("""select display_name, fallback_reason from location_group
        join location_record using(location_group_id) join selected on source_record_id=rid
        where code='DATE1'""").fetchone() == ("New incomplete", "missing_postcode")
    assert set(stage_db.execute("""select value_text from source_attribute where attribute_key='observation_date_issue'""").fetchall()) == {
        ("unparseable_applicable_date",), ("status_date_conflict",), ("not_yet_effective",)
    }
    for table in ("source_attribute", "source_observation", "source_name", "source_address", "source_record",
                  "source_edition", "source_identifier"):
        stage_db.execute(f"copy {table} to {literal(tmp_path / (table + '.parquet'))} (format parquet)")

    class Catalogue:
        def asset(self, table):
            return tmp_path / (table + ".parquet")

    for term in ("Conflicted Clinic", "DATE4", "TN240LZ"):
        hit, = date_conflicts(Catalogue(), term).itertuples(index=False)
        assert (hit.source_code, hit.issue, hit.supplied_status) == ("DATE4", "Status and dates disagree", "ACTIVE")
    assert date_conflicts(Catalogue(), "DATE5").empty


def test_freshness_and_postcode_syntax_are_separate_from_area_lookup(stage_db):
    # NI is intentionally outside the lookup. Exercise termination with a GB
    # postcode so historical geography remains covered independently.
    stage_db.execute("update source_address set postcode_lookup_outcome='terminated' where postcode_compact='TN240LZ'")
    stage_db.execute("update geo_postcodes set terminated=true where postcode_compact='TN240LZ'")
    resolve(stage_db)
    project(stage_db, DATE, {"requests":[]}, [{"product":"ons/postcodes","state":"cached"}])
    validate(stage_db)
    assert set(stage_db.execute("""select distinct l.association_type,l.eligibility_basis,l.freshness_state
        from entity_location l join source_record r using(source_record_id)
        where r.record_namespace='hsc_seed_site' and l.association_type in ('organisation_assertion','postcode')""").fetchall()) == {
        ("organisation_assertion", "maintained_snapshot", "maintained_snapshot"),
        ("postcode", "maintained_snapshot", "maintained_snapshot"),
    }
    assert stage_db.execute("""select distinct l.association_state,l.current_eligible,l.freshness_state
        from entity_location l join source_address a using(source_address_id)
        where l.geography_basis='postcode_lookup' and a.postcode_lookup_outcome='terminated'""").fetchall() == [
        ("historical",False,"cached_usable")
    ]


def test_verifier_rejects_rehashed_bad_projections(v2_release, tmp_path):
    release = tmp_path/"tampered"
    shutil.copytree(v2_release, release)
    path = release/"manifest.json"
    manifest = json.loads(path.read_bytes())
    write_json(path, dict(manifest, acquisition_mode="unexpected"))
    with pytest.raises(ValueError, match="coverage manifest"):
        verify(release)

    members = {**manifest["cache_members"]}
    first = next(iter(members))
    members[first] = dict(members[first], sha256="0"*64)
    write_json(path, dict(manifest, cache_members=members))
    with pytest.raises(ValueError, match="cache member hash"):
        verify(release)

    term = release/"reference_term.parquet"
    tampered = tmp_path/"term.parquet"
    with duckdb.connect() as db:
        db.execute(f"""copy (select * replace ('mi1_'||repeat('0',64) as match_input_fingerprint)
            from read_parquet({literal(term)})) to {literal(tampered)} (format parquet)""")
    tampered.replace(term)
    manifest["assets"][term.name] = asset(term)
    write_json(path, manifest)
    with pytest.raises(ValueError, match="match input fingerprint"):
        verify(release)


def test_verifier_binds_evaluation_date_to_the_manifest_and_associations(v2_release, tmp_path):
    release = tmp_path / "evaluation-date"
    shutil.copytree(v2_release, release)
    path = release / "manifest.json"
    manifest = json.loads(path.read_bytes())
    for overrides, error in [({"evaluation_date": None}, "Evaluation date"),
                             ({"evaluation_date": "2026-12-1"}, "Evaluation date"),
                             ({"evaluation_date": "2026-12-01"}, "Evaluation date"),
                             ({"built_at": "2026-12-02T01:00:00+01:00"}, "must be UTC")]:
        write_json(path, {**manifest, **overrides})
        with pytest.raises(ValueError, match=error):
            verify(release)

    association = release / "entity_location.parquet"
    tampered = tmp_path / "association.parquet"
    with duckdb.connect() as db:
        db.execute(f"""copy (select * replace (date '2026-12-01' as evaluation_date)
            from read_parquet({literal(association)}) order by entity_location_id)
            to {literal(tampered)} (format parquet)""")
    tampered.replace(association)
    manifest["assets"][association.name] = asset(association)
    write_json(path, manifest)
    with pytest.raises(ValueError, match="association evaluation date"):
        verify(release)


def test_dbt_audits_against_the_integrated_candidate(v2_release):
    from ingest.v2.relational import MODELS, TEMPLATES, selection_stages
    from ingest.v2.eligibility import observation_eligibility

    with connect(":memory:") as db:
        for table in ("source_record", "source_edition", "source_observation", "source_name",
                      "source_address", "source_attribute", "source_identifier", "source_relationship",
                      "location_record", "organisation_record", "search_entity", "entity_location", "entity_alias"):
            db.execute(f"create view {table} as select * from read_parquet({literal(v2_release/(table+'.parquet'))})")
        observation_eligibility(db, DATE)
        selection_stages(db)
        for audit in sorted((MODELS.parent/"tests").glob("*.sql")):
            sql = TEMPLATES.from_string(audit.read_text()).render(source=lambda _, table: table, ref=lambda name: name)
            assert db.execute(sql).fetchall() == [], audit.name


def test_scottish_source_area_accepts_prefixed_board_name(tmp_path):
    raw = tmp_path/"raw"
    shutil.copytree(ROOT/"dbt/fixtures", raw)
    path = raw/"care_inspectorate/services.csv"
    original = path.read_text(encoding="utf-8")
    assert ",Lothian," in original
    path.write_text(original.replace(",Lothian,", ",NHS Lothian,"), encoding="utf-8")
    with connect(tmp_path/"board.duckdb") as db:
        stage(db, raw, tmp_path, DATE)
        resolve(db)
        project(db, DATE, {"requests":[]})
        assert db.execute("""select entity_id from search_entity where entity_type='health_board'
             and display_name='NHS Lothian'""").fetchall() == [("area:scotland_health_board:S08000024",)]


def test_newer_blank_ods_association_supersedes_without_losing_evidence(stage_db):
    writer = Writer(stage_db)
    facts = Facts(writer, DATE)
    facts.product = "ods/epraccur"
    facts.edition = stage_db.execute("""select source_edition_id from source_edition
        where source_product_id='ods/epraccur'""").fetchall()[0][0]
    for day, commissioner in (("2025-01-01","Y991"), ("2026-01-01","")):
        facts.locator = day
        facts.consume(dict(code="W99001", name="Example practice",
                           status="ACTIVE", updated=day, commissioner=commissioner),
                      "code", "ods", "practice", "ods")
    writer.flush()
    resolve(stage_db)
    project(stage_db, DATE, {"requests":[]})
    validate(stage_db)
    assert stage_db.execute("""select r.native_relation_code,r.source_field_key is not null,l.current_eligible,
          l.eligibility_basis from source_relationship r join source_record s on s.source_record_id=r.subject_record_id
          join entity_location l using(assertion_id) where s.canonical_identifier='W99001'""").fetchall() == [
        ("RE4", True, False, "no_current_evidence")
    ]


def edition(db, product):
    return db.execute("select source_edition_id from source_edition where source_product_id=?", [product]).fetchall()[0][0]


def test_later_complete_observation_beats_an_older_complete_pair(stage_db, tmp_path):
    from app.catalogue import other_names

    writer = Writer(stage_db)
    facts = Facts(writer, DATE)
    facts.product = "ods/ets"
    facts.edition = edition(stage_db, "ods/ets")
    for code, rows in {
        "SITE1": (("ALPHA CLINIC", "TN24 0LZ", "2020-01-01"), ("BETA CLINIC", "TN24 0LZ", "2026-06-01"),
                  ("TIED CLINIC", "TN24 0LZ", "2026-06-01"), ("UNDATED CLINIC", "TN24 0LZ", None)),
        "SITE2": (("SAME CLINIC", "SW1A 1AA", "2020-01-01"), ("SAME CLINIC", "TN24 0LZ", "2026-06-01")),
        "SITE3": (("UNDATED CLINIC", "SW1A 1AA", None), ("DATED CLINIC", "TN24 0LZ", "2026-06-01")),
    }.items():
        record = facts.record("ods", code)
        for name, postcode, updated in rows:
            facts.locator = f"{updated}:{code}"
            facts.observe(record, "ods", dict(code=code, name=name, postcode=postcode, status="ACTIVE", updated=updated),
                          "code", "site")
    writer.flush()
    resolve(stage_db)
    selected = {code: (label, pc, conflict) for code, label, pc, conflict in stage_db.execute(
        "select code, label, pc, observation_conflict from selected where code in ('SITE1','SITE2')").fetchall()}
    assert selected["SITE1"] == ("BETA CLINIC", "TN240LZ", True)
    assert selected["SITE2"] == ("SAME CLINIC", "TN240LZ", False)
    project(stage_db, DATE, {"requests": []})
    interfaces(stage_db, "historical-test-build")
    assert stage_db.execute("""select term_text, current_eligible, is_historical from reference_term t
        join source_record r on r.source_record_id=t.source_record_id
        where term_kind='name' and r.canonical_identifier='SITE1' order by term_text""").fetchall() == [
        ("ALPHA CLINIC", False, True), ("BETA CLINIC", True, False),
    ]
    assert stage_db.execute("""select term_kind, term_text from reference_term t
        join source_record r using(source_record_id) where r.canonical_identifier='SITE2' and is_historical
        and term_kind in ('name', 'postcode')""").fetchall() == [("postcode", "SW1A 1AA")]
    assert stage_db.execute("""select d.value_text from group_member_detail d join source_record r using(source_record_id)
        where r.canonical_identifier='SITE1' and d.detail_kind='name' and not d.current_eligible
        order by d.value_text""").fetchall() == [("TIED CLINIC",), ("UNDATED CLINIC",)]
    assert not stage_db.execute("select 1 from member_filter where facet_value in ('TIED CLINIC','UNDATED CLINIC')").fetchall()
    for table in ("group_member_detail", "location_group_export"):
        stage_db.execute(f"copy {table} to {literal(tmp_path / (table + '.parquet'))} (format parquet)")

    class Catalogue:
        def asset(self, table):
            return tmp_path / (table + ".parquet")

    hit, = other_names(Catalogue(), "tied clinic").itertuples(index=False)
    assert (hit.recorded_name, hit.group_name) == ("TIED CLINIC", "BETA CLINIC")
    assert not stage_db.execute("""select 1 from reference_term t join source_record r using(source_record_id)
        where r.canonical_identifier='SITE3' and is_historical""").fetchall()
    verify_terms(stage_db)


def test_other_service_address_keeps_the_current_mapping(stage_db):
    writer = Writer(stage_db)
    facts = Facts(writer, DATE)
    facts.product = "ciw/services"
    facts.edition = edition(stage_db, "ciw/services")
    facts.locator = "fixture:other-address"
    facts.observe(facts.record("ciw_service", "W999999"), "ciw_service", dict(
        name="Other Address Only Service", service_type="Care Home Service", status="Active",
            other_service_postcodes="CF10 1AA"), "service_urn", "service")
    writer.flush()
    stage_db.execute("""update source_address set postcode_lookup_rule='nspl-1',
        postcode_lookup_source_edition_id=(select source_edition_id from source_edition where source_product_id='ons/postcodes'),
        postcode_lookup_outcome='unmatched'
        where postcode_lookup_outcome='not_attempted' and postcode_compact is not null and postcode_lookup_rule='nspl-1'""")
    stage_db.execute("""update source_address a set postcode_lookup_outcome=
        case when p.terminated::boolean then 'terminated' else 'current' end
        from geo_postcodes p where a.postcode_compact=p.postcode_compact""")
    resolve(stage_db)
    assert stage_db.execute("select label, aid is null, pc is null from selected where code='W999999'").fetchone() == (
        "Other Address Only Service", True, True)
    project(stage_db, DATE, {"requests": []})
    validate(stage_db)


def test_representative_follows_the_national_preference_matrix(stage_db):
    writer = Writer(stage_db)
    facts = Facts(writer, DATE)
    pairs = (
        ("Preference Scottish Hospital", "TN24 0LZ",
         ("phs/hospitals", "phs_hospital", "HPREF", "site"),
         ("care_inspectorate/services", "care_inspectorate_service", "CPREF", "service")),
        ("Preference Welsh Practice", "ME7 8YH",
         ("ods/wlhbsite", "ods", "WPREF", "site"),
         ("ciw/services", "ciw_service", "WCIW", "service")),
        ("Preference Northern Hospital", "CF10 1AA",
         ("maintained/ni_hsc_hospitals", "hsc_seed_site", "NPREF", "site"),
         ("rqia/services", "rqia_service", "RPREF", "service")),
    )
    for name, postcode, preferred, other in pairs:
        for product, namespace, code, kind in (preferred, other):
            facts.product = product
            facts.edition = edition(stage_db, product)
            facts.locator = code
            facts.observe(facts.record(namespace, code), namespace,
                          dict(code=code, name=name, postcode=postcode, status="ACTIVE", service_type="Care Home Service"),
                          "code", kind)
    writer.flush()
    resolve(stage_db)
    chosen = dict(stage_db.execute("""select g.display_name, e.source_product_id from location_group g
        join source_name n on n.source_name_id=g.grouping_source_name_id
        join source_observation o using(source_observation_id)
        join source_edition e using(source_edition_id)
        where g.display_name like 'Preference %'""").fetchall())
    assert chosen == {
        "Preference Scottish Hospital": "phs/hospitals",
        "Preference Welsh Practice": "ods/wlhbsite",
        "Preference Northern Hospital": "maintained/ni_hsc_hospitals",
    }


def test_name_address_conformance_rejects_operational_codes_and_punctuation(stage_db):
    writer = Writer(stage_db)
    facts = Facts(writer, DATE)
    facts.product = "ods/ephp"
    facts.edition = edition(stage_db, "ods/ephp")
    for code in ("A1111", "B2222"):
        facts.locator = code
        facts.observe(facts.record("ods", code), "ods", dict(
            code=code, name="Example Provider", address_1="1 High Street", town="Ashford",
            postcode="TN24 0LZ", status="ACTIVE"), "code", "organisation")
    for namespace, code, product in (
            ("cqc_provider", "P-PUB1", "cqc/locations"), ("ciw_provider", "P-PUB2", "ciw/services")):
        facts.product = product
        facts.edition = edition(stage_db, product)
        facts.locator = code
        facts.observe(facts.record(namespace, code), namespace, dict(
            provider_name="Shared Authority", address_1="---", town="Cardiff", postcode="CF10 1AA",
            provider_ownership="Local Authority"), "code", "organisation", "embedded_endpoint")
    writer.flush()
    resolve(stage_db, enable_address=True)
    organisations = dict(stage_db.execute("""select native_identifier, organisation_id from source_record
        join organisation_record using(source_record_id) where native_identifier in ('A1111','B2222')""").fetchall())
    assert organisations["A1111"] != organisations["B2222"]
    assert stage_db.execute("""select count(*) from resolution_decision d join source_record r
        on r.source_record_id in (d.left_record_id, d.right_record_id)
        where d.reason_code='exact_name_address' and d.decision_outcome='accepted'
        and r.native_identifier in ('A1111','B2222','P-PUB1','P-PUB2')""").fetchone()[0] == 0


def test_group_alias_cannot_borrow_a_non_member_record(stage_db):
    resolve(stage_db)
    project(stage_db, DATE, {"requests": []})
    validate(stage_db)
    stage_db.execute("begin transaction")
    changed = stage_db.execute("""update entity_alias set alias_scope='entity', source_record_id=(
            select s.source_record_id from source_record s
            where not exists (select 1 from location_record l where l.source_record_id=s.source_record_id) limit 1)
        where alias_id=(select min(a.alias_id) from entity_alias a join search_entity e using(entity_id)
            where e.location_group_id is not null and a.source_record_id is not null)
        returning alias_id""").fetchall()
    assert changed
    with pytest.raises(ValueError, match="entity_alias owner"):
        validate(stage_db)
    stage_db.execute("rollback")


def test_adjacent_changes_report_presence_once_and_keep_separate_changed_domains(v2_release, tmp_path):
    raw = tmp_path / "raw"
    shutil.copytree(ROOT / "dbt/fixtures", raw)
    path = raw / "cqc/locations.csv"
    lines = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("1-101,"):
            line = line.replace("Example Nursing Home", "Example Nursing Centre").replace(
                ",Y,Adult social care,", ",N,Adult social care,", 1)
        if line.startswith("1-108,"):
            line = line.replace("1-108,", "1-999,", 1)
        lines.append(line)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    dest = tmp_path / "adjacent"
    build(raw, dest, fixtures=True, previous=v2_release, now=datetime(2026, 12, 3, tzinfo=timezone.utc))
    with duckdb.connect() as db:
        record = db.execute("select source_record_id from read_parquet(?) where canonical_identifier='1-101'",
                            [str(v2_release / "source_record.parquet")]).fetchone()[0]
        reasons = {row[0] for row in db.execute(
            "select change_reason from read_parquet(?) where record_type='source_record' and record_id=?",
            [str(dest / "entity_changes.parquet"), record]).fetchall()}
        changes = str(dest / "entity_changes.parquet")
        assert not db.execute("""select 1 from read_parquet(?) where change_kind in ('added','absent')
            group by record_type,record_id,change_kind having count(*) > 1""", [changes]).fetchall()
        introduced = db.execute("""select c.* from read_parquet(?) c join read_parquet(?) r
            on c.record_id=r.source_record_id where c.record_type='source_record' and r.canonical_identifier='1-999'""",
            [changes, str(dest / "source_record.parquet")]).fetchall()
        [(cid, prior, current, record_type, record_id, kind, previous_fp, fingerprint, reason)] = introduced
        assert (kind, reason) == ("added", "introduced")
        assert previous_fp is None and len(fingerprint) == 64
        assert cid == key("ec1", prior, current, record_type, record_id, kind, reason)
        assert db.execute("""select c.change_kind,c.change_reason,c.fingerprint is null
            from read_parquet(?) c join read_parquet(?) r on c.record_id=r.source_record_id
            where c.record_type='source_record' and r.canonical_identifier='1-108'""",
            [changes, str(v2_release / "source_record.parquet")]).fetchall() == [("absent", "absent", True)]
    assert {"native_fact_changed", "classification_changed"} <= reasons


def test_derived_provider_names_never_become_native_identifiers(stage_db):
    resolve(stage_db)
    project(stage_db, DATE, {"requests": []})
    interfaces(stage_db, "test-build")
    assert stage_db.execute("""select count(*) from source_record
        where record_namespace='rqia_provider_endpoint' and identity_basis='derived_endpoint'
        and native_identifier is null and canonical_identifier is null""").fetchone()[0] > 0
    assert stage_db.execute("""select count(*) from source_identifier i
        join source_observation o using(source_observation_id) join source_record r using(source_record_id)
        where r.identity_basis='derived_endpoint'""").fetchone()[0] == 0
    assert stage_db.execute("select count(*) from entity_identifier where identifier_system='rqia_provider_endpoint'").fetchone()[0] == 0
    assert stage_db.execute("""select count(*) from reference_term where identifier_system='rqia_provider_endpoint'
        and term_kind='identifier'""").fetchone()[0] == 0
    assert stage_db.execute("""select count(*) from source_name n join source_observation o using(source_observation_id)
        join source_record r using(source_record_id) where r.identity_basis='derived_endpoint'""").fetchone()[0] > 0
    validate(stage_db)
    oid = stage_db.execute("""select source_observation_id from source_observation
        join source_record using(source_record_id) where identity_basis='derived_endpoint' limit 1""").fetchone()[0]
    Writer(stage_db).db.execute("""insert into source_identifier values
        ('bad-derived-id',?,'Provider','rqia_provider_endpoint','A name','A NAME','native_id','source_asserted',null)""", [oid])
    with pytest.raises(ValueError, match="derived endpoint native identifier"):
        validate(stage_db)


def test_supplied_inactive_names_remain_labels_without_reactivation(stage_db):
    facts = Facts(Writer(stage_db), DATE)
    facts.product = "ods/etr"
    facts.edition = edition(stage_db, facts.product)
    for code, label, state in (("CLOSED-LABEL", "Closed supplied name", "CLOSED"),
                                ("NAMED-LIVE", "Old supplied name", "CLOSED"),
                                ("OBSERVED-UNNAMED", None, "CLOSED")):
        facts.locator = code
        rid = facts.record("ods", code)
        facts.observe(rid, "ods", dict(code=code, name=label, status=state), "code", "organisation")
    rid = facts.record("ods", "NAMED-LIVE")
    facts.observe(rid, "ods", dict(code="NAMED-LIVE", name="Current supplied name", status="ACTIVE"), "code", "organisation")
    facts.product = "cqc/deactivated_locations"
    facts.edition = edition(stage_db, facts.product)
    rid = facts.record("cqc_provider", "UNKNOWN-LABEL")
    facts.observe(rid, "cqc_provider", dict(provider_id="UNKNOWN-LABEL", provider_name="Unknown-state supplied name"),
                  "provider_id", "organisation", "embedded_endpoint")
    facts.product = "ods/ets"
    facts.edition = edition(stage_db, facts.product)
    facts.locator = "reference-only-target"
    facts.consume(dict(code="REF-SITE", name="Reference-only target site", operator="REF-ONLY"),
                  "code", "ods", "site", "ods")
    facts.w.flush()
    resolve(stage_db)
    labels = dict(stage_db.execute("""select r.native_identifier,row(o.organisation_name,o.name_basis,o.identity_status)
        from organisation o join source_record r on r.source_record_id=o.anchor_record_id
        where r.native_identifier in ('CLOSED-LABEL','NAMED-LIVE','OBSERVED-UNNAMED','UNKNOWN-LABEL')""").fetchall())
    assert labels["CLOSED-LABEL"] == ("Closed supplied name", "source_name", "source_specific")
    assert labels["UNKNOWN-LABEL"] == ("Unknown-state supplied name", "source_name", "source_specific")
    assert labels["NAMED-LIVE"][0] == "Current supplied name"
    assert labels["OBSERVED-UNNAMED"][1:] == ("identifier_fallback", "source_specific")
    assert stage_db.execute("""select count(*) from source_observation join source_record using(source_record_id)
        where native_identifier in ('CLOSED-LABEL','UNKNOWN-LABEL') and record_state='active'""").fetchone()[0] == 0
    assert stage_db.execute("""select count(*) from organisation o join source_record r on r.source_record_id=o.anchor_record_id
        where not exists(select 1 from source_observation p where p.source_record_id=r.source_record_id)
        and o.identity_status='unresolved_endpoint' and o.name_basis='identifier_fallback'""").fetchone()[0] > 0


@pytest.mark.parametrize("basis", ["postcode_lookup", "source_area"])
def test_derived_geography_labels_are_lookup_changes(stage_db, basis):
    from ingest.v2.changes import signatures

    resolve(stage_db)
    project(stage_db, DATE, {"requests": []})
    before = {(rid,reason,kind): value for rid,reason,kind,value in stage_db.execute(signatures("")).fetchall()}
    entity, label = stage_db.execute("""select e.entity_id,e.display_name from entity_location l
        join search_entity e using(entity_id) where l.geography_basis=? limit 1""", [basis]).fetchone()
    stage_db.execute("update search_entity set display_name=? where entity_id=?", [label + " revised", entity])
    after = {(rid,reason,kind): value for rid,reason,kind,value in stage_db.execute(signatures("")).fetchall()}
    changes = {reason for key,value in after.items() if before.get(key)!=value for _,reason,_ in [key]}
    assert changes == {"lookup_changed"}


def test_native_transfer_keeps_added_absent_and_assertion_field_events(tmp_path):
    import csv

    raw = tmp_path / "raw"
    shutil.copytree(ROOT / "dbt/fixtures", raw)
    def append(product, code, name, operator=None):
        values = [""] * 27
        for index, value in {0:code, 1:name, 9:"TN24 0LZ", 10:"20200101", 12:"ACTIVE", 14:operator or ""}.items():
            values[index] = value
        with (raw / product).open("a", encoding="utf-8", newline="") as handle:
            csv.writer(handle).writerow(values)
    append("ods/ephp.csv", "NATIVE-A", "Original native provider")
    append("ods/ets.csv", "TRANSFER-SITE", "Transfer site", "NATIVE-A")
    old = tmp_path / "before"
    build(raw, old, fixtures=True, now=datetime(2026,12,2,tzinfo=timezone.utc))
    for product in ("ods/ephp.csv", "ods/ets.csv"):
        path = raw / product
        path.write_text(path.read_text(encoding="utf-8").replace("NATIVE-A", "NATIVE-B"), encoding="utf-8")
    new = tmp_path / "after"
    build(raw, new, fixtures=True, previous=old, now=datetime(2026,12,3,tzinfo=timezone.utc))
    with duckdb.connect() as db:
        events = db.execute("select change_kind,change_reason from read_parquet(?) where entity_kind='organisation'",
                            [str(new / "identity_changes.parquet")]).fetchall()
        assert ("added", "introduced") in events and ("absent", "absent") in events
        assert ("field_value_changed", "provider_text_changed") not in events
        assert db.execute("""select count(*) from read_parquet(?) where record_type='assertion_field'
            and change_reason='provider_text_changed'""", [str(new / "entity_changes.parquet")]).fetchone()[0] == 1


def test_duplicate_operator_cleanup_preserves_semantic_history_and_raw_dates(stage_db):
    from ingest.v2.changes import signatures

    facts = Facts(Writer(stage_db), DATE)
    facts.product = "ods/ets"
    facts.edition = edition(stage_db, facts.product)
    facts.locator = "raw-dates"
    facts.consume(dict(code="DATES-SITE", name="Date evidence site", postcode="TN24 0LZ",
                       legal_start="20200101", legal_end="", updated="2026-01-01T09:30:00",
                       operator="DATES-PROVIDER"), "code", "ods", "site", "ods")
    facts.w.flush()
    attrs = stage_db.execute("""select attribute_key,value_text,value_presence from source_attribute a
        join source_observation o using(source_observation_id) join source_record r using(source_record_id)
        where r.canonical_identifier='DATES-SITE'""").fetchall()
    assert ("legal_start", "20200101", "value") in attrs
    assert ("updated", "2026-01-01T09:30:00", "value") in attrs
    assert ("legal_end", None, "supplied_blank") in attrs
    assert ("provider_field", "DATES-PROVIDER", "value") in attrs
    assert not any(kind in ("operator", "commissioner") for kind,_,_ in attrs)
    resolve(stage_db)
    project(stage_db, DATE, {"requests": []})
    before = stage_db.execute(signatures("")).fetchall()
    stage_db.execute("""insert into source_attribute select 'legacy-operator-copy',source_observation_id,
        source_field,'operator',0,'text',value_text,value_presence from source_attribute
        where attribute_key='provider_field' and value_text='DATES-PROVIDER'""")
    assert sorted(stage_db.execute(signatures("")).fetchall()) == sorted(before)


def test_phs_fourth_address_line_keeps_native_provenance(stage_db):
    facts = Facts(Writer(stage_db), DATE)
    facts.product = "phs/hospitals"
    facts.edition = edition(stage_db, facts.product)
    facts.locator = "phs-fourth-line"
    facts.consume(dict(hospital_code="H-PROVENANCE", name="Provenance hospital", address_1="1 Example Road",
                       address_4="Example Town", postcode="EH1 2NG"), "hospital_code", "phs_hospital", "site", "phs")
    facts.locator = "phs-blank-fourth-line"
    facts.consume(dict(hospital_code="H-BLANK-LINE4", name="Blank fourth line hospital", address_1="2 Example Road",
                       address_4="", postcode="EH1 2NG"), "hospital_code", "phs_hospital", "site", "phs")
    facts.w.flush()
    assert stage_db.execute("""select a.source_field,a.town from source_address a
        join source_observation o using(source_observation_id) join source_record r using(source_record_id)
        where r.canonical_identifier='H-PROVENANCE'""").fetchall() == [("AddressLine1", "Example Town")]
    assert stage_db.execute("""select count(*) from source_attribute a join source_observation o using(source_observation_id)
        join source_edition e using(source_edition_id) where e.source_product_id like 'phs/%'
        and a.attribute_key='town_blank'""").fetchone()[0] == 0
    assert stage_db.execute("""select a.source_field,a.attribute_key,a.value_presence from source_attribute a
        join source_observation o using(source_observation_id) join source_record r using(source_record_id)
        where r.canonical_identifier='H-BLANK-LINE4' and a.attribute_key='address_4_blank'""").fetchall() == [
        ("AddressLine4", "address_4_blank", "supplied_blank")]


@pytest.mark.parametrize("older_date,conforms", [("2025-01-01", True), ("2026-06-01", False), (None, False)])
def test_organisation_conformance_and_current_claims_use_unsuperseded_observations(stage_db, older_date, conforms):
    facts = Facts(Writer(stage_db), DATE)
    for ns, product, code, versions in (
        ("ciw_provider", "ciw/services", "DATED-PROVIDER", (
            ("Old Legal Name", "00000001", older_date), ("New Legal Name", "00000002", "2026-06-01"))),
        ("cqc_provider", "cqc/locations", "DATED-CQC", (("New Legal Name", "00000002", "2026-06-01"),)),
        ("cqc_provider", "cqc/locations", "DATED-NHS", (
            ("Old NHS Name", None, older_date), ("New NHS Name", None, "2026-06-01"))),
        ("ods", "ods/etr", "DATED-NHS", (("New NHS Name", None, "2026-06-01"),)),
    ):
        facts.product, facts.edition = product, edition(stage_db, product)
        rid = facts.record(ns, code)
        for label, company, updated in versions:
            facts.locator = f"{code}:{label}"
            facts.observe(rid, ns, dict(code=code, provider_name=label, company_number=company, updated=updated),
                          "code", "organisation", "embedded_endpoint")
    facts.w.flush()
    resolve(stage_db)
    mapping = {(ns, code): org for ns, code, org in stage_db.execute("""select r.record_namespace,
        r.native_identifier,m.organisation_id from organisation_record m join source_record r using(source_record_id)
        where starts_with(r.native_identifier,'DATED-')""").fetchall()}
    assert (mapping["ciw_provider", "DATED-PROVIDER"] == mapping["cqc_provider", "DATED-CQC"]) is conforms
    assert (mapping["cqc_provider", "DATED-NHS"] == mapping["ods", "DATED-NHS"]) is conforms
    project(stage_db, DATE, {"requests": []})
    interfaces(stage_db, "dated-orgs")
    validate(stage_db)
    verify_terms(stage_db)
    assert bool(stage_db.execute("select 1 from entity_alias where alias_text='Old Legal Name'").fetchall()) is not conforms
    assert bool(stage_db.execute("""select 1 from entity_identifier where identifier_system='uk_companies_house'
        and identifier_value='00000001'""").fetchall()) is not conforms
    assert bool(stage_db.execute("""select 1 from reference_term where term_text='Old Legal Name'
        and current_eligible""").fetchall()) is not conforms
    assert stage_db.execute("select count(*) from source_name where name_text='Old Legal Name'").fetchall() == [(1,)]
    assert stage_db.execute("select count(*) from source_identifier where identifier_value='00000001'").fetchall() == [(1,)]


@pytest.mark.parametrize("undated", ["SLOT-NEW", "SLOT-OTHER", ""])
def test_single_provider_slot_supersedes_older_dates_even_with_undated_sibling(stage_db, undated):
    facts = Facts(Writer(stage_db), DATE)
    facts.product = "ods/ets"
    facts.edition = edition(stage_db, facts.product)
    for updated, operator in (("2026-01-01", "SLOT-OLD"), ("2026-06-01", "SLOT-NEW"), (None, undated)):
        facts.locator = str(updated)
        facts.consume(dict(code="SLOT-SITE", name="Slot test site", status="ACTIVE", updated=updated, operator=operator),
                      "code", "ods", "site", "ods")
    facts.w.flush()
    resolve(stage_db)
    project(stage_db, DATE, {"requests": []})
    validate(stage_db)
    conflict = undated != "SLOT-NEW"
    assert stage_db.execute("""select p.supported,p.conflict from provider_slots p join source_record r using(source_record_id)
        where r.native_identifier='SLOT-SITE' order by p.source_updated_date nulls last""").fetchall() == [
        (False, conflict), (True, conflict), (True, conflict)]
    eligible = stage_db.execute("""select t.native_identifier,l.current_eligible from entity_location l
        join source_relationship a using(assertion_id) join source_record s on s.source_record_id=a.subject_record_id
        join source_record t on t.source_record_id=a.target_record_id where s.native_identifier='SLOT-SITE'
        order by t.native_identifier""").fetchall()
    assert ("SLOT-OLD", False) in eligible
    assert ("SLOT-NEW", not conflict) in eligible
    assert not conflict or not any(current for _, current in eligible)


@pytest.mark.parametrize("undated", ["New provider", "Conflicting provider", ""])
def test_provider_field_history_uses_same_mixed_date_selection(stage_db, undated):
    from ingest.v2.changes import field_trails

    facts = Facts(Writer(stage_db), DATE)
    facts.product = "rqia/services"
    facts.edition = edition(stage_db, facts.product)
    def observe(label, updated):
        facts.locator = f"{label}:{updated}"
        facts.consume(dict(service_id="HISTORY-SITE", name="History test site", provider_name=label, updated=updated),
                      "service_id", "rqia_service", "service", "rqia")
    observe("Original provider", "2026-01-01")
    facts.w.flush()
    for table in ("source_attribute", "source_observation", "source_edition", "source_record", "source_relationship"):
        stage_db.execute(f"create table old_{table} as select * from {table}")
    observe("New provider", "2026-06-01")
    observe(undated, None)
    facts.w.flush()
    resolve(stage_db)
    stage_db.execute("create table old_organisation_record as select * from organisation_record")
    writer = Writer(stage_db)
    details, replaced = field_trails(stage_db, writer, "before", "after")
    writer.flush()
    assert len(details) == (1 if undated == "New provider" else 0)
    if details:
        change, = details.values()
        assert len(change["claims"]) == len(change["assertions"]) == 2
        assert len(replaced) == 2


@pytest.mark.parametrize("rewrite", ["unrelated_row", "projection"])
def test_keyword_order_survives_edition_rewrites(tmp_path, monkeypatch, rewrite):
    from ingest.v2 import facts as facts_module

    raw = tmp_path / "raw"
    shutil.copytree(ROOT / "dbt/fixtures", raw)
    def snapshot(name):
        work = tmp_path / name
        work.mkdir()
        with connect(work / "catalogue.duckdb") as db:
            stage(db, raw, work, DATE)
            resolve(db)
            project(db, DATE, {"requests": []})
            interfaces(db, name)
            strings = dict(db.execute("select location_group_id,match_string from location_group_export").fetchall())
            claims = set(db.execute("""select source_name_id from source_name join source_observation using(source_observation_id)
                join source_edition using(source_edition_id) where source_product_id='cqc/locations'""").fetchall())
            return strings, claims
    before, old_claims = snapshot("before")
    if rewrite == "projection":
        monkeypatch.setattr(facts_module, "PROJECTION_VERSION", "public-fields-test")
    else:
        path = raw / "cqc/locations.csv"
        path.write_text(path.read_text(encoding="utf-8").replace("Example Nursing Home", "Other Nursing Home"), encoding="utf-8")
    after, new_claims = snapshot("after")
    assert old_claims.isdisjoint(new_claims)
    compared = 0
    for group in before.keys() & after.keys():
        if sorted(before[group].split()) == sorted(after[group].split()):
            assert before[group] == after[group]
            compared += 1
    assert compared > 0


def test_secondary_postcodes_ignore_blank_lines_and_keep_native_ordinals(stage_db):
    facts = Facts(Writer(stage_db), DATE)
    facts.product = "ciw/services"
    facts.edition = edition(stage_db, facts.product)
    facts.locator = "secondary-postcodes"
    rid = facts.record("ciw_service", "BLANK-POSTCODES")
    facts.observe(rid, "ciw_service", dict(service_urn="BLANK-POSTCODES", name="Secondary postcode site",
                  other_service_postcodes="CF10 1AA\n\n  \nCF10 2BB"), "service_urn", "service")
    facts.w.flush()
    assert stage_db.execute("""select ordinal,postcode from source_address a join source_observation o using(source_observation_id)
        where o.source_record_id=? order by ordinal""", [rid]).fetchall() == [(0, "CF10 1AA"), (3, "CF10 2BB")]
    stage_db.execute("""update source_address set postcode_lookup_rule='nspl-1',
        postcode_lookup_source_edition_id=(select source_edition_id from source_edition where source_product_id='ons/postcodes'),
        postcode_lookup_outcome='unmatched' where postcode_lookup_outcome='not_attempted' and postcode_compact is not null
        and postcode_lookup_rule='nspl-1'""")
    stage_db.execute("""update source_address a set postcode_lookup_outcome=
        case when p.terminated::boolean then 'terminated' else 'current' end
        from geo_postcodes p where a.postcode_compact=p.postcode_compact""")
    resolve(stage_db)
    project(stage_db, DATE, {"requests": []})
    validate(stage_db)

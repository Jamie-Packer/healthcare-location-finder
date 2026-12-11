import csv
from datetime import date

import duckdb
import pytest

from ingest.v2.errors import PipelineError
from ingest.v2.operations import maintained_review
from ingest.v2.products import EVIDENCE_FIELDS, project_file
from ingest.v2.quality import check_regression, evidence_metrics


@pytest.mark.parametrize("product,missing", [("cqc/locations", "provider_id"), ("cqc/locations", "ods_code"),
                                            ("ciw/services", "provider_urn"), ("care_inspectorate/services", "registered_on")])
def test_missing_evidence_header_rejects_checked_product(tmp_path, product, missing):
    source = tmp_path / (product + ".csv")
    source.parent.mkdir(parents=True)
    fields = sorted(EVIDENCE_FIELDS[product])
    fields[fields.index(missing)] = "renamed_column"
    with source.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fields)
        writer.writeheader()
        writer.writerow(dict.fromkeys(fields, "test"))
    with pytest.raises(PipelineError, match="missing evidence columns: " + missing):
        project_file(tmp_path, product, tmp_path / "projection", require_evidence=True)


def test_relative_bands_catch_blank_columns_and_projection_loss_with_scoped_acceptance():
    previous = {"cqc/locations": {"observations": 1000, "postcode_filled": 900, "provider_assertions": 900, "groups": 950},
                "ciw/services": {"observations": 1000, "provider_assertions": 900}}
    current = {"cqc/locations": {"observations": 1000, "postcode_filled": 0, "provider_assertions": 0, "groups": 1300},
               "ciw/services": previous["ciw/services"]}
    with pytest.raises(PipelineError, match="cqc/locations postcode_filled"):
        check_regression(current, previous, {})
    check_regression(current, previous, {"cqc/locations": "Reviewed upstream change"})
    current["ciw/services"] = {"observations": 1000}
    with pytest.raises(PipelineError, match="ciw/services provider_assertions"):
        check_regression(current, previous, {"cqc/locations": "Reviewed upstream change"})
    # Optional products may be explicitly omitted and reported as degradation.
    check_regression(current, previous, {"cqc/locations": "Reviewed upstream change"}, {"ciw/services"})
    # Exactly ten percentage points is permitted, even for ratios such as .8-.7.
    check_regression({"p": {"observations": 100, "postcode_filled": 70}},
                     {"p": {"observations": 100, "postcode_filled": 80}}, {})
    with pytest.raises(PipelineError, match="fill"):
        check_regression({"p": {"observations": 100, "postcode_filled": 69}},
                         {"p": {"observations": 100, "postcode_filled": 80}}, {})


def test_evidence_metrics_can_read_independent_release(v2_release):
    from ingest.v2.schema import TABLES

    with duckdb.connect() as db:
        for table in TABLES:
            path = (v2_release / (table + ".parquet")).as_posix()
            db.execute(f"create view {table} as select * from read_parquet('{path}')")
        metrics = evidence_metrics(db)
        associations = db.execute("select count(*) from entity_location where association_type<>'self'").fetchone()[0]
    assert metrics["cqc/locations"]["observations"] > 0
    assert metrics["cqc/locations"]["provider_assertions"] > 0
    assert metrics["cqc/locations"]["site_crossrefs"] > 0
    assert metrics["cqc/locations"]["associations/organisation_assertion/registered_provider_of_source_record"] > 0
    assert metrics["cqc/locations"]["associations/postcode/geography_of_source_record"] > 0
    assert sum(value for product in metrics.values() for name,value in product.items()
               if name.startswith("associations/")) == associations


def test_projected_association_loss_blocks_core_but_not_optional_ord():
    old = {"cqc/locations": {"associations/organisation_assertion/registered_provider_of_source_record": 1000},
           "ord/organisation/W001": {"associations/organisation_assertion/operator_of_source_record": 1000}}
    with pytest.raises(PipelineError, match="cqc/locations associations/organisation_assertion"):
        check_regression({}, old, {})
    check_regression({"cqc/locations": old["cqc/locations"]}, old, {})


def test_maintained_review_ages_at_declared_boundary():
    with duckdb.connect() as db:
        db.execute("create table source_attribute(attribute_key varchar, value_text varchar)")
        db.execute("insert into source_attribute values ('checked_on','2025-12-02')")
        assert maintained_review(db, date(2026, 12, 2))["state"] == "current"
        assert maintained_review(db, date(2026, 12, 3))["state"] == "review_overdue"
        db.execute("update source_attribute set value_text='unknown'")
        assert maintained_review(db, date(2026, 12, 3))["state"] == "review_overdue"


def test_dbt_singular_checks_execute_over_resolved_tables():
    from ingest.v2.relational import validate_relations

    with duckdb.connect() as db:
        db.execute("create table search_entity(entity_id varchar,location_group_count integer)")
        db.execute("create table entity_location(entity_id varchar,location_group_id varchar,current_eligible boolean)")
        db.execute("create table entity_alias(entity_id varchar,is_preferred boolean)")
        db.execute("create table organisation_record(source_record_id varchar)")
        db.execute("create table organisation_universe(source_record_id varchar)")
        db.execute("create table selected(rid varchar)")
        db.execute("create table location_record(source_record_id varchar)")
        db.execute("insert into search_entity values ('e',1)")
        db.execute("insert into entity_location values ('e','g',true)")
        db.execute("insert into entity_alias values ('e',true)")
        validate_relations(db)
        db.execute("update search_entity set location_group_count=2")
        with pytest.raises(PipelineError, match="current_group_counts"):
            validate_relations(db)


def test_lookup_header_loss_fails_inside_acquisition(tmp_path):
    from ingest.v2.intake import validate_lookup

    path = tmp_path / "names.csv"
    path.write_text("code,renamed_name\nE92000001,England\n")
    with pytest.raises(PipelineError, match="missing evidence columns: name"):
        validate_lookup(path, "ons/names/CTRY", 1)

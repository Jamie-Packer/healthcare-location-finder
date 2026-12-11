"""Exercise the postcode boundary in downloads, both publishers and readers."""

import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import zipfile

import duckdb
from jinja2 import Environment
import pytest

from ingest import refresh
from ingest.build import dbt_build
from ingest.bundle import publish_bundle
from ingest.compare import write_comparison
from ingest.contract import BUNDLE_ZIP
from ingest.download import build_postcode_parquet
from ingest.geography import POSTCODE_POLICY
from ingest.history import export_history, restore_history
from ingest.sources import NSPL_KEY
from ingest.v2.errors import PipelineError
from ingest.v2.package import asset, verify_cache
from ingest.v2.publisher import build
from ingest.v2.quality import check_regression, evidence_metrics
from ingest.v2.schema import TABLES
from ingest.v2.stage import connect
from ingest.v2.storage import literal

ROOT = Path(__file__).resolve().parents[1]


def test_download_and_legacy_cache_remove_ni_even_from_older_inputs(tmp_path, monkeypatch):
    raw = tmp_path/'raw'
    (raw/'ons').mkdir(parents=True)
    native = tmp_path/'native.csv'
    native.write_text('pcds,doterm,ctry26cd,rgn26cd,cty26cd,lad26cd,icb26cd,sicbl26cd\n'
                      'TN24 0LZ,,E92000001,E12000008,E10000016,E07000001,E54000032,\n'
                      'BT1 1AA,,N92000002,,,NI-AREA,,NI-HEALTH\n'
                      'bt2 2bb,202001,N92000002,,,NI-AREA,,NI-HEALTH\n', encoding='utf-8')
    build_postcode_parquet(native, raw/'ons/postcodes.parquet')
    with duckdb.connect() as db:
        assert db.execute('select postcode_compact from read_parquet(?)',
                          [str(raw/'ons/postcodes.parquet')]).fetchall() == [('TN240LZ',)]
        # A cache from before the boundary still needs sanitising at export.
        db.execute(f"copy (select 'BT11AA' postcode_compact, 'NI-EXCLUDED-AREA' local_authority_code "
                   f"union all select 'TN240LZ', 'GB-AREA') to {literal(tmp_path/'old.parquet')} (format parquet)")
    shutil.copyfile(tmp_path/'old.parquet', raw/'ons/postcodes.parquet')
    monkeypatch.setattr(refresh, 'RAW', raw)
    refresh._write_cache(tmp_path/'v1-cache.zip', {NSPL_KEY})
    with zipfile.ZipFile(tmp_path/'v1-cache.zip') as z:
        z.extract('ons/postcodes.parquet', tmp_path/'cache')
    with duckdb.connect() as db:
        assert db.execute('select * from read_parquet(?)',
                          [str(tmp_path/'cache/ons/postcodes.parquet')]).fetchall() == [('TN240LZ', 'GB-AREA')]


def test_v1_staging_filters_pinned_lookup_without_discarding_source_records(tmp_path):
    raw = tmp_path/'raw'
    shutil.copytree(ROOT/'dbt/fixtures', raw)
    macros = (ROOT/'dbt/macros/sources.sql').read_text(encoding='utf-8')
    model = (ROOT/'dbt/models/staging/stg_nspl_postcodes.sql').read_text(encoding='utf-8')
    sql = Environment().from_string(macros+'\n'+model).render(
        var=lambda key, default=None: raw.as_posix() if key == 'raw_root' else
        'csv' if key == 'postcodes_format' else default)
    with duckdb.connect() as db:
        assert db.execute("select count(*) from read_csv(?,all_varchar=true) where postcode_compact like 'BT%'",
                          [str(raw/'ons/postcodes.csv')]).fetchall()[0][0] > 0
        rows = db.execute(sql).fetchall()
        assert rows and not any(row[0].startswith('BT') for row in rows)


def _append_csv(path: Path, row: list) -> None:
    terminator = "\r\n" if b"\r\n" in path.read_bytes() else "\n"
    with path.open("a", newline="", encoding="utf-8") as handle:
        csv.writer(handle, lineterminator=terminator).writerow(row)


def test_actual_v1_exports_keep_bt_records_and_never_repeat_old_area_links(tmp_path, monkeypatch):
    raw = tmp_path/'raw'
    shutil.copytree(ROOT/'dbt/fixtures', raw)
    row = [''] * 27
    row[0],row[1],row[4],row[7],row[9] = 'NIX01','Cross-border Clinic','1 Native Road','Native Town','BT1 1AA'
    _append_csv(raw/'ods/ets.csv', row)
    database, mart = tmp_path/'v1.duckdb', tmp_path/'mart'
    monkeypatch.setenv('LOCATIONS_DUCKDB', str(database))
    monkeypatch.setenv('MART_DIR', str(mart))
    dbt_build(fixtures=True, raw_root=raw, mart_dir=mart, database=database)
    monkeypatch.setattr('ingest.bundle.STAGING', tmp_path/'staging')
    monkeypatch.setattr('ingest.bundle.BUILD', tmp_path/'build')
    publish_bundle(mart, dict(build_id='fixture-ni', built_at='2026-12-02T00:00:00+00:00',
                             sources=[], build_status='fixture',data_scope='current'), None)
    with zipfile.ZipFile(mart/BUNDLE_ZIP) as z:
        data = list(csv.DictReader(z.read('location.csv').decode('utf-8').splitlines()))
        row = next(r for r in data if r['nhs_code']=='NIX01')
        assert (row['postcode'],row['town'],row['country_name']) == ('BT1 1AA','Native Town','Northern Ireland')
        assert row['local_authority_code'] == row['health_area_code'] == ''
        assert any(r['health_area_source']=='source_record' and r['country_name']=='Northern Ireland' for r in data)
        assert 'excluded' in z.read('coverage.md').decode('utf-8')
    # Recreate a prior NSPL-derived link; its removal must not republish it.
    prior = tmp_path/'previous'
    shutil.copytree(mart, prior)
    with duckdb.connect() as db:
        db.execute(f"""copy (select * from read_parquet({literal(prior/'entity_site.parquet')})
            union all select 'local_authority:NI-OLD-AREA', ?, 'geography','ons_postcode')
            to {literal(tmp_path/'links.parquet')} (format parquet)""", [row['location_id']])
    (tmp_path/'links.parquet').replace(prior/'entity_site.parquet')
    write_comparison(mart, prior, tmp_path/'comparison')
    assert 'NI-OLD-AREA' not in (tmp_path/'comparison/entity_changes.csv').read_text()


@pytest.fixture(scope='module')
def ni_release(tmp_path_factory):
    root = tmp_path_factory.mktemp('ni-release')
    raw = root/'raw'
    shutil.copytree(ROOT/'dbt/fixtures', raw)
    # The boundary follows the address, including a multi-country ODS product.
    row = [''] * 27
    row[0], row[1], row[4], row[7], row[9] = 'NIX01', 'Cross-border Clinic', '1 Native Road', 'Native Town', 'BT1 1AA'
    _append_csv(raw/'ods/ets.csv', row)
    _append_csv(raw/'ons/postcodes.csv', ['BT11AA','N92000002','','','NI-EXCLUDED-AREA','','NI-EXCLUDED-HEALTH',True])
    release = root/'release'
    build(raw, release, fixtures=True, now=datetime(2026,12,2,tzinfo=timezone.utc))
    return release


def test_actual_v2_package_preserves_ni_native_fields_and_discovery(ni_release, tmp_path):
    manifest = json.loads((ni_release/'manifest.json').read_text())
    assert manifest['rule_versions']['postcode_coverage'] == POSTCODE_POLICY
    assert next(s for s in manifest['sources'] if s['product']=='ons/postcodes')['projection_version'] == 'lookup-3'
    assert 'Northern Ireland' in (ni_release/'coverage.md').read_text()
    with zipfile.ZipFile(ni_release/'source-cache.zip') as z:
        z.extract('ons/postcodes.parquet', tmp_path)
    with connect(tmp_path/'check.duckdb') as db:
        for table in TABLES:
            db.execute(f"create view {table} as select * from read_parquet({literal(ni_release/(table+'.parquet'))})")
        assert not db.execute('select 1 from read_parquet(?) where postcode_compact like \'BT%\'',
                              [str(tmp_path/'ons/postcodes.parquet')]).fetchall()
        rows = db.execute("""select distinct postcode_lookup_outcome,postcode_lookup_source_edition_id,postcode_lookup_rule
            from source_address where postcode_compact like 'BT%'""").fetchall()
        assert rows == [('not_attempted',None,POSTCODE_POLICY)]
        assert db.execute("""select a.address_line_1,a.town,a.postcode from source_address a
            join source_observation o using(source_observation_id) join source_record r using(source_record_id)
            where r.native_identifier='NIX01'""").fetchall() == [('1 Native Road','Native Town','BT1 1AA')]
        assert not db.execute("""select 1 from entity_location l join source_address a using(source_address_id)
            where a.postcode_compact like 'BT%' and l.geography_basis='postcode_lookup'""").fetchall()
        assert db.execute("""select 1 from entity_location l join source_record r using(source_record_id)
            where r.native_identifier='NIX01' and l.entity_id='postcode:BT11AA' and l.current_eligible""").fetchall()
        assert db.execute("select 1 from entity_location where geography_basis='source_area'").fetchall()
        for table in ('reference_term','member_filter','group_member_detail','location_group_export'):
            assert 'NI-EXCLUDED-' not in json.dumps(db.execute('select * from read_parquet(?)',
                                                              [str(ni_release/(table+'.parquet'))]).fetchall(), default=str)
        assert db.execute("select 1 from read_parquet(?) where source_record_id in "
                          "(select source_record_id from source_record where native_identifier='NIX01') and facet='postcode'",
                          [str(ni_release/'member_filter.parquet')]).fetchall()


def test_regression_guard_normalises_only_the_intentionally_excluded_routes(ni_release, tmp_path):
    with connect(tmp_path/'metrics.duckdb') as db:
        for table in TABLES:
            db.execute(f"create view {table} as select * from read_parquet({literal(ni_release/(table+'.parquet'))})")
            db.execute(f"create view old_{table} as select * from {table}")
        db.execute('drop view old_entity_location')
        # Simulate a predecessor containing many BT postcode-derived areas.
        db.execute("""create table old_entity_location as select * from entity_location union all by name
            select l.* replace ('geography' as association_type, 'postcode_lookup' as geography_basis)
            from entity_location l join source_address a using(source_address_id), range(100)
            where a.postcode_compact like 'BT%' and l.association_type='postcode'""")
        # The same country was previously supplied by NSPL; the public build
        # now uses the independent product-country fallback instead.
        db.execute("""update old_entity_location l set geography_basis='postcode_lookup',
            source_address_id=(select min(a.source_address_id) from source_address a
                join location_record m on m.selected_observation_id=a.source_observation_id
                where m.source_record_id=l.source_record_id and a.postcode_compact like 'BT%'),
            evidence_observation_id=null where l.geography_basis='product_country'
            and exists(select 1 from source_address a join location_record m
                on m.selected_observation_id=a.source_observation_id
                where m.source_record_id=l.source_record_id and a.postcode_compact like 'BT%')""")
        assert evidence_metrics(db) == evidence_metrics(db,'old_')
        check_regression(evidence_metrics(db), evidence_metrics(db,'old_'), {})
        # An equally sized loss outside NI must still fail the ordinary gate.
        db.execute("""insert into old_entity_location select l.* from entity_location l
            join source_address a using(source_address_id), range(100)
            where a.postcode_compact='TN240LZ' and l.geography_basis='postcode_lookup'""")
        with pytest.raises(PipelineError, match='Evidence regression'):
            check_regression(evidence_metrics(db), evidence_metrics(db,'old_'), {})


def test_rehashed_cache_with_ni_rows_is_rejected(ni_release, tmp_path):
    manifest = json.loads((ni_release/'manifest.json').read_text())
    malicious = tmp_path/'postcodes.parquet'
    with duckdb.connect() as db:
        db.execute(f"copy (select 'BT11AA' postcode_compact) to {literal(malicious)} (format parquet)")
    cache = tmp_path/'cache.zip'
    with zipfile.ZipFile(ni_release/'source-cache.zip') as source, zipfile.ZipFile(cache,'w') as target:
        for name in source.namelist():
            target.writestr(name, malicious.read_bytes() if name=='ons/postcodes.parquet' else source.read(name))
    manifest['cache_members']['ons/postcodes.parquet'] = asset(malicious)
    with pytest.raises(PipelineError, match='public postcode cache boundary'):
        verify_cache(cache, manifest)


@pytest.mark.parametrize('provenance', [False,True])
def test_v1_historical_area_is_removed_without_losing_history(tmp_path, provenance):
    source = ", 'source_record' as health_area_source" if provenance else ''
    history = tmp_path/'before.parquet'
    with duckdb.connect() as db:
        db.execute(f"""copy (select 'native-id' location_id,'Native name' name,'Native provider' parent_name,
            'BT1 1AA' postcode,'NI-AREA' health_area_code,'history-key' dbt_scd_id,
            timestamp '2020-01-01' dbt_updated_at,timestamp '2020-01-01' dbt_valid_from,
            timestamp '2021-01-01' dbt_valid_to {source}) to {literal(history)} (format parquet)""")
    database = tmp_path/'history.duckdb'
    assert restore_history(database, history)
    export_history(database, tmp_path/'after.parquet')
    with duckdb.connect() as db:
        assert db.execute('select location_id,postcode,dbt_scd_id,health_area_code from read_parquet(?)',
                          [str(tmp_path/'after.parquet')]).fetchall() == [
                              ('native-id','BT1 1AA','history-key','NI-AREA' if provenance else None)]

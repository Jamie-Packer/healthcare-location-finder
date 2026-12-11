"""Current discovery must be supported by the specific native evidence."""

from datetime import date
import json
from pathlib import Path
import shutil

import duckdb
import pytest

from ingest.v2.facts import Facts
from ingest.v2.storage import Writer, literal
from ingest.v2.stage import connect, stage
from ingest.v2.resolution import resolve
from ingest.v2.projection import project
from ingest.v2.serving import interfaces
from ingest.v2.package import asset, verify, write_json
from ingest.v2.errors import PipelineError
from ingest.v2.quality import evidence_metrics, check_regression
from ingest.v2.schema import TABLES

ROOT = Path(__file__).resolve().parents[1]
DAY = date(2026, 12, 2)


@pytest.fixture
def catalogue(staged_template, tmp_path):
    target = tmp_path / 'catalogue.duckdb'
    shutil.copyfile(staged_template, target)
    with connect(target) as db:
        yield db


def facts_for(db, product):
    f = Facts(Writer(db), DAY)
    f.records.update(r[0] for r in db.execute('select source_record_id from source_record').fetchall())
    f.product = product
    f.edition = db.execute('select source_edition_id from source_edition where source_product_id=?', [product]).fetchall()[0][0]
    f.locator = 'current-evidence-test'
    return f


def finish(db, ledger=None):
    resolve(db)
    project(db, DAY, ledger or {'requests': []})
    interfaces(db, 'current-evidence-test')


@pytest.mark.parametrize('mode', ['inactive_cqc', 'superseded_ciw', 'same_provider_other_name'])
def test_embedded_current_claim_needs_its_exact_current_assertion(catalogue, mode):
    db = catalogue
    if mode == 'inactive_cqc':
        f = facts_for(db, 'cqc/locations')
        f.consume(dict(cqc_location_id='INACTIVE', name='Inactive service', dormant='Y',
                       provider_id='OLD', provider_name='Unsupported provider name'),
                  'cqc_location_id', 'cqc_location', 'service', 'cqc')
    else:
        f = facts_for(db, 'ciw/services')
        for code, name, stamp in [('OLD', 'Unsupported provider name', '2025-01-01'),
                                  ('NEW', 'Current provider name', '2026-01-01')]:
            f.consume(dict(service_urn='CHANGING', name='Changing service', status='Active', updated=stamp,
                           provider_urn=code, provider_name=name), 'service_urn', 'ciw_service', 'service', 'ciw')
        if mode == 'same_provider_other_name':
            f.consume(dict(service_urn='OTHER', name='Another service', status='Active', provider_urn='OLD',
                           provider_name='Supported different name'), 'service_urn', 'ciw_service', 'service', 'ciw')
    f.w.flush()
    finish(db)
    assert db.execute("select count(*) from reference_term where term_text='Unsupported provider name' and current_eligible").fetchall() == [(0,)]
    assert db.execute("select count(*) from source_name where name_text='Unsupported provider name'").fetchall() == [(1,)]
    if mode == 'same_provider_other_name':
        assert db.execute("select count(*) from reference_term where term_text='Supported different name' and current_eligible").fetchall()[0][0] > 0


@pytest.mark.parametrize('mode,eligible', [('closed', False), ('fresh_renewal', True), ('bulk_renewed', True), ('stale_active', False),
                                        ('preclosure_bulk', False), ('stale_closure', True), ('missing', True),
                                        ('future', False), ('standalone', True), ('undated_closure', False),
                                        ('active_ended_conflict', False)])
def test_target_lifecycle_uses_fresh_ordered_independent_support(catalogue, mode, eligible):
    db = catalogue
    f = facts_for(db, 'ods/etr')
    if mode not in ('stale_closure', 'missing'):
        row = dict(code='TEST-TRUST', name='Test Trust', legal_start='2010-01-01', legal_end='2021-01-01')
        if mode == 'future': row.update(legal_start='2030-01-01', legal_end=None)
        if mode == 'standalone': row.update(legal_end=None)
        if mode == 'undated_closure': row.update(legal_start=None, legal_end=None, status='Closed')
        if mode == 'active_ended_conflict': row.update(status='Active')
        f.consume(row, 'code', 'ods', 'organisation', 'ods')
    if mode == 'bulk_renewed':
        f.consume(dict(code='TEST-TRUST', name='Test Trust', legal_start='2022-01-01'), 'code', 'ods', 'organisation', 'ods')
    if mode == 'preclosure_bulk':
        f.consume(dict(code='TEST-TRUST', name='Test Trust', legal_start='2010-01-01'), 'code', 'ods', 'organisation', 'ods')
    ledger = {'requests': []}
    if mode in ('fresh_renewal', 'stale_active', 'stale_closure'):
        f.product = 'ord/organisation/TEST-TRUST'
        f.edition = 'test-ord-' + mode
        f.w.add('source_edition', source_edition_id=f.edition, source_product_id=f.product,
                projection_version='ord-public-1', publisher='NHS England', content_sha256='0'*64, source_format='json')
        row = dict(code='TEST-TRUST', name='Test Trust', status='Inactive' if mode == 'stale_closure' else 'Active',
                   operational_start='2022-01-01' if mode == 'fresh_renewal' else '2010-01-01')
        if mode == 'stale_closure': row['operational_end'] = '2021-01-01'
        f.observe(f.record('ods', 'TEST-TRUST'), 'ods', row, 'code', 'organisation')
        ledger['requests'].append(dict(source_edition_id=f.edition, freshness_state='fresh' if mode == 'fresh_renewal' else 'stale'))
    f.w.flush()
    if mode != 'standalone':
        f = facts_for(db, 'ods/ets')
        f.consume(dict(code='TEST-SITE', name='Test site', operator='TEST-TRUST'), 'code', 'ods', 'site', 'ods')
        f.w.flush()
    finish(db, ledger)
    if mode == 'standalone':
        assert db.execute("select count(*) from reference_term where term_text='Test Trust' and current_eligible").fetchall()[0][0] > 0
    else:
        assert db.execute("""select l.current_eligible from entity_location l join source_record r using(source_record_id)
            where r.canonical_identifier='TEST-SITE' and l.association_type='organisation_assertion'""").fetchall() == [(eligible,)]
        if mode in ('closed', 'stale_active', 'preclosure_bulk', 'future', 'undated_closure', 'active_ended_conflict'):
            assert db.execute("select count(*) from reference_term where term_text='Test Trust' and current_eligible").fetchall() == [(0,)]


@pytest.mark.parametrize('mutation', ['ended', 'missing', 'false_current'])
def test_wire_verifier_recomputes_relationship_eligibility(v2_release, tmp_path, mutation):
    release = tmp_path / 'release'
    shutil.copytree(v2_release, release)
    with duckdb.connect() as db:
        aid = db.execute("select assertion_id from read_parquet(?) where association_type='organisation_assertion' and current_eligible limit 1",
                         [str(release / 'entity_location.parquet')]).fetchall()[0][0]
        table = 'source_relationship' if mutation == 'ended' else 'entity_location'
        path = release / (table + '.parquet')
        db.execute(f'create table edited as select * from read_parquet({literal(path)})')
        if mutation == 'ended':
            db.execute("update edited set legal_end_date=date '2020-01-01' where assertion_id=?", [aid])
        elif mutation == 'missing':
            db.execute('delete from edited where assertion_id=?', [aid])
        else:
            db.execute("update edited set current_eligible=false,association_state='historical',eligibility_basis='explicit_ended' where assertion_id=?", [aid])
        path.unlink()
        db.execute(f"copy (select * from edited order by { 'assertion_id' if table=='source_relationship' else 'entity_location_id'}) to {literal(path)} (format parquet)")
        m = json.loads((release / 'manifest.json').read_text())
        m['assets'][path.name] = asset(path)
        m['tables'][table]['rows'] = db.execute('select count(*) from edited').fetchall()[0][0]
        if mutation != 'ended':
            # Keep the existing aggregate check coherent; the new check must
            # detect the wrong assertion disposition independently of counts.
            entities = release / 'search_entity.parquet'
            db.execute(f"create table entities as select * from read_parquet({literal(entities)})")
            db.execute("""update entities e set location_group_count=(select count(distinct location_group_id)
                from edited l where l.entity_id=e.entity_id and l.current_eligible)""")
            entities.unlink()
            db.execute(f"copy (select * from entities order by entity_id) to {literal(entities)} (format parquet)")
            m['assets'][entities.name] = asset(entities)
        write_json(release / 'manifest.json', m)
    with pytest.raises(PipelineError, match='canonical relationship eligibility'):
        verify(release)


def test_current_relationship_collapse_is_guarded_even_when_retained_counts_match(v2_release):
    with duckdb.connect() as db:
        for t in TABLES:
            src = f'read_parquet({literal(v2_release/(t+".parquet"))})'
            db.execute(f'create view old_{t} as select * from {src}')
            if t == 'entity_location':
                db.execute(f"create view {t} as select * replace (false as current_eligible) from {src}")
            else:
                db.execute(f'create view {t} as select * from {src}')
        before, after = evidence_metrics(db, 'old_'), evidence_metrics(db)
        metric = 'current_associations/organisation_assertion/registered_provider_of_source_record'
        assert before['cqc/locations'][metric] > after['cqc/locations'][metric]
        # Scale the tiny fixture so this tests the real 40-row floor.
        before = {p: {k:v*100 for k,v in m.items()} for p,m in before.items()}
        after = {p: {k:v*100 for k,v in m.items()} for p,m in after.items()}
        with pytest.raises(PipelineError, match='current_associations/'):
            check_regression(after, before, {})


def test_optional_target_expiry_does_not_block_other_core_current_links():
    metric = 'current_associations/organisation_assertion/operator_of_source_record'
    before = {'ods/ets': {metric: 1000, 'ord_sensitive_' + metric: 400}}
    after = {'ods/ets': {metric: 600}}
    with pytest.raises(PipelineError): check_regression(after, before, {})
    check_regression(after, before, {}, optional_degraded=True)
    with pytest.raises(PipelineError): check_regression({'ods/ets': {metric: 0}}, before, {}, optional_degraded=True)


def test_explicit_site_link_audits_disagreeing_addresses(catalogue):
    db = catalogue
    for product, row, idfield, namespace, kind, authority in (
        ('ods/ets', dict(code='EXPLICIT', name='Shared service', postcode='TN24 0LZ'), 'code', 'ods', 'site', 'ods'),
        ('cqc/locations', dict(cqc_location_id='REGULATOR', ods_code='EXPLICIT', name='Shared service', postcode='EX35 6HA'),
         'cqc_location_id', 'cqc_location', 'service', 'cqc')):
        f = facts_for(db, product)
        f.consume(row, idfield, namespace, kind, authority)
        f.w.flush()
    finish(db)
    assert db.execute("""select count(distinct a.postcode_compact),count(distinct e.evidence_side)
        from resolution_decision d join resolution_evidence e using(resolution_decision_id)
        join source_address a on a.source_address_id=e.evidence_id
        join source_record r on r.source_record_id=d.left_record_id
        join source_record rr on rr.source_record_id=d.right_record_id
        where 'EXPLICIT' in (r.native_identifier,rr.native_identifier)
        and d.decision_outcome='accepted' and e.evidence_role='conflicting_claim'""").fetchall() == [(2,2)]


def test_invalid_postcode_summary_keeps_native_street_without_grouping_pair(catalogue):
    db = catalogue
    f = facts_for(db, 'cqc/locations')
    f.consume(dict(cqc_location_id='BAD-POSTCODE', name='Native premises', postcode='invalid',
                   address_1='1 Supplied Street', town='Supplied Town', other_service_postcodes='TN24 0LZ'),
              'cqc_location_id', 'cqc_location', 'service', 'cqc')
    f.w.flush()
    finish(db)
    assert db.execute("""select g.grouping_source_address_id,x.display_address,x.display_town from location_group g
        join location_group_export x using(location_group_id) where g.display_name='Native premises'""").fetchall() == [
        (None, '1 Supplied Street', 'Supplied Town')]


def test_reviewed_false_company_link_is_withheld_but_renames_are_allowed(catalogue):
    db = catalogue
    f = facts_for(db, 'cqc/locations')
    for code, name, company in [('1-101648089','Essex County Council','06723149'),
                                ('1-101683972','Essex Cares Limited','06723149'),
                                ('RENAME-A','Old Trading Name','12345678'),('RENAME-B','New Legal Name','12345678')]:
        f.consume(dict(cqc_location_id='SERVICE-'+code, name='Premises '+code, provider_id=code,
                       provider_name=name, company_number=company), 'cqc_location_id', 'cqc_location', 'service', 'cqc')
    f.w.flush()
    finish(db)
    mapping = dict(db.execute("""select r.native_identifier,m.organisation_id from organisation_record m
        join source_record r using(source_record_id)""").fetchall())
    assert mapping['1-101648089'] != mapping['1-101683972']
    assert db.execute("select organisation_kind from organisation where organisation_id=?", [mapping['1-101648089']]).fetchall() == [('unknown',)]
    assert db.execute("select organisation_kind from organisation where organisation_id=?", [mapping['1-101683972']]).fetchall() == [('legal_provider',)]
    assert mapping['RENAME-A'] == mapping['RENAME-B']
    assert db.execute("select count(*) from source_identifier where identifier_canonical='06723149'").fetchall() == [(2,)]
    assert db.execute("""select count(*) from resolution_decision d join resolution_evidence e using(resolution_decision_id)
        join source_name n on n.source_name_id=e.evidence_id
        where d.decision_outcome='withheld' and e.evidence_role='conflicting_claim' and n.name_text='Essex County Council'""").fetchall()[0][0] > 0


def test_shared_hospital_suggestion_can_be_narrowed_to_one_member_and_operator(catalogue):
    from ingest.v2.filters import qualifying_routes

    db = catalogue
    f = facts_for(db, 'ods/ets')
    for code, operator in [('CAMPUS-A', 'OPERATOR-A'), ('CAMPUS-B', 'OPERATOR-B')]:
        f.consume(dict(code=code, name='Shared Community Hospital', postcode='TN24 0LZ', operator=operator),
                  'code', 'ods', 'site', 'ods')
    f.w.flush()
    finish(db)
    gid = db.execute("select location_group_id from location_group where display_name='Shared Community Hospital'").fetchall()[0][0]
    assert db.execute('select count(distinct unit_anchor_record_id) from location_record where location_group_id=?', [gid]).fetchall() == [(2,)]
    assert db.execute("select count(distinct entity_id) from entity_location where location_group_id=? and association_type='organisation_assertion' and current_eligible", [gid]).fetchall() == [(2,)]
    sql, args = qualifying_routes({'group': [gid], 'text': 'CAMPUS-A'})
    selected = db.execute(f"select distinct source_record_id from ({sql})", args).fetchall()
    assert len(selected) == 1
    assert db.execute("""select t.native_identifier from entity_location l join source_relationship r using(assertion_id)
        join source_record t on t.source_record_id=r.target_record_id where l.source_record_id=? and l.current_eligible""",
        [selected[0][0]]).fetchall() == [('OPERATOR-A',)]


def test_non_current_organisations_are_excluded_from_search_entity(catalogue):
    from ingest.v2.checks import validate

    db = catalogue
    f = facts_for(db, 'cqc/locations')
    f.consume(dict(cqc_location_id='DORMANT-LOC', name='Dormant Service', dormant='Y',
                   provider_id='DORMANT-P', provider_name='Dormant Provider'),
              'cqc_location_id', 'cqc_location', 'service', 'cqc')
    f.consume(dict(cqc_location_id='FUTURE-LOC', name='Future Service', valid_from='2030-01-01',
                   provider_id='FUTURE-P', provider_name='Future Provider'),
              'cqc_location_id', 'cqc_location', 'service', 'cqc')
    f.w.flush()
    f = facts_for(db, 'ods/etr')
    f.consume(dict(code='CURRENT-STANDALONE', name='Current Standalone Trust', legal_start='2010-01-01'),
              'code', 'ods', 'organisation', 'ods')
    f.consume(dict(code='HIST-ROUTE-ORG', name='Ended Operator Trust', legal_start='2010-01-01', legal_end='2020-01-01'),
              'code', 'ods', 'organisation', 'ods')
    f.product = 'ord/organisation/STALE-ORD'
    f.edition = 'test-ord-stale-only'
    f.w.add('source_edition', source_edition_id=f.edition, source_product_id=f.product,
            projection_version='ord-public-1', publisher='NHS England', content_sha256='0'*64, source_format='json')
    f.observe(f.record('ods', 'STALE-ORD'), 'ods', dict(code='STALE-ORD', name='Stale ORD Org', status='Active'),
              'code', 'organisation')
    f.w.flush()
    f = facts_for(db, 'ods/ets')
    f.consume(dict(code='HIST-ROUTE-SITE', name='Site With Ended Operator', operator='HIST-ROUTE-ORG'),
              'code', 'ods', 'site', 'ods')
    f.w.flush()
    ledger = {'requests': [dict(source_edition_id='test-ord-stale-only', freshness_state='stale')]}
    finish(db, ledger)
    validate(db)
    found = dict(db.execute("select code, location_group_count from search_entity where entity_type='organisation'").fetchall())
    assert 'DORMANT-P' not in found
    assert 'FUTURE-P' not in found
    assert 'STALE-ORD' not in found
    assert found.get('CURRENT-STANDALONE') == 0
    assert found.get('HIST-ROUTE-ORG') == 0


def test_wire_verifier_rejects_missing_chosen_address_on_legacy_site_link(v2_release, tmp_path):
    release = tmp_path / 'release'
    shutil.copytree(v2_release, release)
    with duckdb.connect() as db:
        dids = [r[0] for r in db.execute(
            "select resolution_decision_id from read_parquet(?) "
            "where decision_kind='location_identity_link' and decision_outcome='accepted' "
            "and reason_code='legacy_validated_cross_reference'",
            [str(release / 'resolution_decision.parquet')]).fetchall()]
        assert dids
        path = release / 'resolution_evidence.parquet'
        db.execute(f"create table edited as select * from read_parquet({literal(path)})")
        before = db.execute("select count(*) from edited").fetchall()[0][0]
        db.execute("delete from edited where resolution_decision_id=? and evidence_role='chosen_address'", [dids[0]])
        after = db.execute("select count(*) from edited").fetchall()[0][0]
        assert after < before
        path.unlink()
        db.execute(f"copy (select * from edited order by resolution_evidence_id) to {literal(path)} (format parquet)")
        m = json.loads((release / 'manifest.json').read_text())
        m['assets'][path.name] = asset(path)
        m['tables']['resolution_evidence']['rows'] = after
        write_json(release / 'manifest.json', m)
    with pytest.raises(PipelineError, match='identity link evidence coverage'):
        verify(release)


def test_fallback_group_summary_prefers_supplied_primary_address_over_blank_member(catalogue):
    db = catalogue
    f = facts_for(db, 'ods/ets')
    f.consume(dict(code='BLANK-REP', name='Fallback Premises'), 'code', 'ods', 'site', 'ods')
    f.w.flush()
    f = facts_for(db, 'cqc/locations')
    f.consume(dict(cqc_location_id='SUPPLIED-SIB', ods_code='BLANK-REP', name='Fallback Premises',
                   address_1='10 Supplied Lane', town='Supplied Town', postcode='invalid',
                   other_service_postcodes='TN24 0LZ'),
              'cqc_location_id', 'cqc_location', 'service', 'cqc')
    f.w.flush()
    finish(db)
    assert db.execute("""select g.grouping_source_address_id, x.display_address, x.display_town
        from location_group g join location_group_export x using(location_group_id)
        where g.display_name='Fallback Premises'""").fetchall() == [(None, '10 Supplied Lane', 'Supplied Town')]


def test_dormant_cqc_provider_does_not_anchor_live_ciw_organisation(catalogue):
    db = catalogue
    f = facts_for(db, 'cqc/locations')
    f.consume(dict(cqc_location_id='DORMANT-CO-LOC', name='Dormant Site', dormant='Y',
                   provider_id='1-999999001', provider_name='Dormant Care Ltd', company_number='12345678'),
              'cqc_location_id', 'cqc_location', 'service', 'cqc')
    # Same embedded provider appearing on a dormant row first and an active row second stays active.
    f.consume(dict(cqc_location_id='MIXED-DORMANT', name='Mixed Dormant Site', dormant='Y',
                   provider_id='1-999999002', provider_name='Mixed Status Care Ltd'),
              'cqc_location_id', 'cqc_location', 'service', 'cqc')
    f.consume(dict(cqc_location_id='MIXED-ACTIVE', name='Mixed Active Site', dormant='N',
                   provider_id='1-999999002', provider_name='Mixed Status Care Ltd'),
              'cqc_location_id', 'cqc_location', 'service', 'cqc')
    f.w.flush()
    f = facts_for(db, 'ciw/services')
    f.consume(dict(service_urn='CIW-LIVE-CO', name='Live Welsh Service', status='Active',
                   provider_urn='SPROV-LIVE-01', provider_name='Live Welsh Care Ltd', company_number='12345678'),
              'service_urn', 'ciw_service', 'service', 'ciw')
    f.w.flush()
    finish(db)
    assert db.execute("""select o.record_state from source_observation o join source_record r using(source_record_id)
        where r.record_namespace='cqc_provider' and r.native_identifier='1-999999001'""").fetchall() == [('unknown',)]
    assert db.execute("""select o.record_state from source_observation o join source_record r using(source_record_id)
        where r.record_namespace='cqc_provider' and r.native_identifier='1-999999002'""").fetchall() == [('active',)]
    assert db.execute("""select code, code_system, display_name from search_entity
        where entity_type='organisation' and display_name='Live Welsh Care Ltd'""").fetchall() == [
            ('SPROV-LIVE-01', 'ciw_provider', 'Live Welsh Care Ltd')]


def test_dated_active_renewal_overrides_status_only_closure(catalogue):
    db = catalogue
    f = facts_for(db, 'ods/etr')
    f.consume(dict(code='RENEWED-TRUST', name='Renewed Trust', status='Closed', updated='2025-01-01'),
              'code', 'ods', 'organisation', 'ods')
    f.consume(dict(code='RENEWED-TRUST', name='Renewed Trust', status='Active',
                   legal_start='2025-06-01', updated='2026-06-01'),
              'code', 'ods', 'organisation', 'ods')
    f.w.flush()
    f = facts_for(db, 'ods/ets')
    f.consume(dict(code='RENEWED-SITE', name='Renewed Site', operator='RENEWED-TRUST'),
              'code', 'ods', 'site', 'ods')
    f.w.flush()
    finish(db)
    assert db.execute("""select l.current_eligible from entity_location l join source_record r using(source_record_id)
        where r.canonical_identifier='RENEWED-SITE' and l.association_type='organisation_assertion'""").fetchall() == [(True,)]


def test_member_filter_witness_uses_assertion_subject_observation(catalogue):
    from ingest.v2 import bridge
    from ingest.v2.filters import index_query

    db = catalogue
    f = facts_for(db, 'ods/wlhbsite')
    f.consume(dict(code='W9999', name='Welsh Site', postcode='CF10 1AA'), 'code', 'ods', 'site', 'ods')
    f.w.flush()
    facts = bridge.project({
        'Organisation': {
            'OrgId': {'extension': 'W9999'},
            'Name': 'Welsh Site',
            'Status': 'Active',
            'orgRecordClass': 'RC2',
            'Rels': {'Rel': [{'id': 'RE6', 'uniqueRelId': 1, 'Status': 'Active',
                              'Target': {'OrgId': {'extension': '7A4'}, 'PrimaryRoleId': {'id': 'RO144'}}}]},
        }
    }, 'W9999')
    entries = {'W9999': dict(bridge.blank(), lookup_outcome='success_nonempty', facts=facts,
                             response_sha256=bridge.checksum(facts), last_attempt_at='2026-12-02T09:00:00Z',
                             last_success_at='2026-12-02T09:00:00Z')}
    ledger = bridge.ledger(['W9999'], entries, DAY)
    bridge.include(f, ledger, entries)
    f.w.flush()
    finish(db, ledger)
    rows = db.execute(f"""select mf.source_observation_id, r.subject_observation_id
        from ({index_query('test-build')}) mf
        join entity_location l on l.entity_location_id=mf.evidence_id
        join source_relationship r using(assertion_id)
        join source_record sr on sr.source_record_id=mf.source_record_id
        where sr.canonical_identifier='W9999' and mf.facet='organisation'""").fetchall()
    assert rows and all(obs == subj for obs, subj in rows)

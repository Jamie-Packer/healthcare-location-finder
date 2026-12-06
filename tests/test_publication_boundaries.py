"""Exercise native conversion, retained publication and independently checked links."""
import csv
from datetime import date, datetime, timezone
import json
from pathlib import Path
import shutil
import zipfile
from xml.sax.saxutils import escape

import duckdb
from jinja2 import Environment
import pytest

from ingest import refresh
from ingest.cqc_spreadsheet import ACTIVE_COLUMNS, DEACTIVATED_COLUMNS, convert_locations
from ingest.download import build_postcode_parquet
from ingest.sources import CQC_ACTIVE
from ingest.v2 import bridge, intake
from ingest.v2.changes import compare
from ingest.v2.checks import validate
from ingest.v2.errors import PipelineError, SourceSchemaError
from ingest.v2.facts import Facts
from ingest.v2.operations import degradation, enrichment_state
from ingest.v2.package import asset, verify, write_json
from ingest.v2.products import ods_fields, read_product
from ingest.v2.projection import project
from ingest.v2.publisher import build
from ingest.v2.quality import check_regression, evidence_metrics
from ingest.v2.resolution import resolve
from ingest.v2.serving import interfaces
from ingest.v2.stage import connect, stage
from ingest.v2.storage import Writer, literal

ROOT = Path(__file__).resolve().parents[1]
DAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 18, tzinfo=timezone.utc)


@pytest.fixture
def staged(tmp_path):
    with connect(tmp_path/'stage.duckdb') as db:
        stage(db, ROOT/'dbt/fixtures', tmp_path, DAY)
        yield db


def facts(db, product):
    f = Facts(Writer(db), DAY)
    f.records.update(r[0] for r in db.execute('select source_record_id from source_record').fetchall())
    f.product = product
    f.edition = db.execute('select source_edition_id from source_edition where source_product_id=?', [product]).fetchall()[0][0]
    f.locator = 'native-example'
    return f


def ods_sheet(path, columns, row, dated=()):
    def cell(label, value):
        attribute = f' office:date-value="{escape(value)}"' if label in dated else ''
        return f'<table:table-cell{attribute}><text:p>{escape(value)}</text:p></table:table-cell>'
    content = ''.join('<table:table-row>'+''.join(cell(k, v) for k, v in values)+'</table:table-row>'
                      for values in ([(k, k) for k in columns.values()], [(k, row.get(k, '')) for k in columns.values()]))
    xml = ('<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
           'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
           'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
           '<office:body><office:spreadsheet><table:table>'+content+
           '</table:table></office:spreadsheet></office:body></office:document-content>')
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('content.xml', xml)


def render_v1(sql, raw):
    macros = (ROOT/'dbt/macros/sources.sql').read_text(encoding='utf-8')
    return Environment().from_string(macros+'\n'+sql).render(
        var=lambda name, default=None: str(raw.as_posix()) if name == 'raw_root' else default,
        ref=lambda name: name)


def test_shared_cqc_conversion_keeps_native_dates_but_v1_publishes_original_columns(tmp_path, monkeypatch):
    raw = tmp_path/'raw'; (raw/'cqc').mkdir(parents=True)
    native = tmp_path/'source.ods'
    row = {'Location ID':'1-X', 'Location Name':'Example Service', 'Location Postal Code':'TN24 0LZ',
           'Provider ID':'1-P', 'Provider Name':'Example Person', 'Provider Ownership Type':'Individual',
           'Provider Street Address':'EXCLUDED OFFICE', 'Provider Postal Code':'ME7 8YH',
           'Location HSCA start date':'2015-01-23T00:00:00'}
    ods_sheet(native, ACTIVE_COLUMNS, row, ('Location HSCA start date',))
    convert_locations(native, raw/'cqc/locations.csv', ACTIVE_COLUMNS)
    assert '2015-01-23T00:00:00' in (raw/'cqc/locations.csv').read_text()
    monkeypatch.setattr(refresh, 'RAW', raw)
    refresh._write_cache(tmp_path/'v1.zip', {CQC_ACTIVE})
    with zipfile.ZipFile(tmp_path/'v1.zip') as z:
        payload = z.read('cqc/locations.csv').decode()
        assert 'EXCLUDED OFFICE' not in payload and 'provider_address_1' not in payload
        assert 'Example Person' in payload and 'TN24 0LZ' in payload
    # Run the actual v1 staging SQL, not a duplicate parser expression.
    archived = dict(row, **{'Location HSCA End Date':'2020-05-06T13:15:00'})
    ods_sheet(native, DEACTIVATED_COLUMNS, archived, ('Location HSCA start date','Location HSCA End Date'))
    convert_locations(native, raw/'cqc/deactivated_locations.csv', DEACTIVATED_COLUMNS)
    with duckdb.connect() as db:
        sql = (ROOT/'dbt/models/staging/stg_cqc_locations.sql').read_text()
        db.execute('create table stg_cqc_locations as '+render_v1(sql, raw))
        assert db.execute('select valid_from from stg_cqc_locations').fetchall() == [(date(2015, 1, 23),)]
        sql = (ROOT/'dbt/models/staging/stg_cqc_deactivated.sql').read_text()
        db.execute('create table stg_cqc_deactivated as '+render_v1(sql, raw))
        assert db.execute('select valid_from,valid_to from stg_cqc_deactivated').fetchall() == [(date(2015, 1, 23),date(2020, 5, 6))]
        guard = render_v1((ROOT/'dbt/tests/cqc_registration_date_coverage.sql').read_text(), raw)
        assert db.execute(guard).fetchall() == []
        db.execute('update stg_cqc_locations set valid_from=null')
        assert db.execute(guard).fetchall()
    assert 'provider_address_1' not in list(read_product(raw, 'cqc/locations'))[0][1]


def test_v1_ciw_cache_keeps_service_address_and_drops_office(tmp_path, monkeypatch):
    raw = tmp_path/'raw'; (raw/'ciw').mkdir(parents=True)
    (raw/'ciw/services.csv').write_text('service_urn,name,address_1,provider_name,provider_address_1,provider_postcode\n'
                                      'SIN1,Example Service,SERVICE PREMISES,Example Provider,EXCLUDED OFFICE,ME7 8YH\n')
    monkeypatch.setattr(refresh, 'RAW', raw)
    refresh._write_cache(tmp_path/'cache.zip', {'ciw/services.csv'})
    with zipfile.ZipFile(tmp_path/'cache.zip') as z:
        payload = z.read('ciw/services.csv')
        assert b'SERVICE PREMISES' in payload and b'EXCLUDED OFFICE' not in payload


@pytest.mark.parametrize('postcode,accepted', [('TN24 0LZ',True), ('ME7 8YH',False), ('',False)])
def test_legacy_site_link_requires_positive_premises_agreement(staged, postcode, accepted):
    staged.execute("""update source_address set postcode=?,postcode_compact=nullif(replace(?, ' ', ''), '')
        where source_observation_id in (select source_observation_id from source_observation
        join source_record using(source_record_id) where record_namespace='cqc_location' and canonical_identifier='RX3')""",
        [postcode or None, postcode])
    resolve(staged)
    assert staged.execute("""select decision_outcome from resolution_decision d
        join source_record a on a.source_record_id=d.left_record_id
        join source_record b on b.source_record_id=d.right_record_id
        where decision_kind='location_identity_link' and a.canonical_identifier='RX3' and b.canonical_identifier='RX3'""").fetchall() == [('accepted' if accepted else 'withheld',)]


@pytest.mark.parametrize('ownership,accepted', [('NHS Body',True), ('Partnership',False), ('Individual',False), ('',True)])
def test_public_crosswalk_respects_explicit_ownership(staged, ownership, accepted):
    f = facts(staged, 'cqc/locations')
    oid = staged.execute("""select source_observation_id from source_observation join source_record using(source_record_id)
        where record_namespace='cqc_provider' and canonical_identifier='RXX'""").fetchall()[0][0]
    if ownership:
        f.w.add('source_attribute',source_attribute_id='ownership-example',source_observation_id=oid,
                source_field='Provider Ownership Type',attribute_key='provider_ownership',ordinal=1,
                value_type='text',value_text=ownership,value_presence='value')
    f.w.flush(); resolve(staged); project(staged, DAY, {'requests':[]}); validate(staged)
    for kind, code in [('organisation','RXX'), ('location','RX3')]:
        assert staged.execute("""select decision_outcome from resolution_decision d
            join source_record a on a.source_record_id=d.left_record_id join source_record b on b.source_record_id=d.right_record_id
            where decision_kind=? and a.canonical_identifier=? and b.canonical_identifier=?""",
            [kind+'_identity_link',code,code]).fetchall() == [('accepted' if accepted else 'withheld',)]


@pytest.mark.parametrize('current_start,end,current', [('2010-04-01','2026-11-25',False),
    ('2026-11-26','2026-11-25',True), ('2010-04-01','2026-12-03',True), ('2010-04-01','2026-12-02',False)])
def test_same_cqc_registration_closure_and_renewal(staged, current_start, end, current):
    for product, start, extra in [('cqc/locations',current_start,{}),
                                 ('cqc/deactivated_locations','2010-04-01',{'valid_to':end})]:
        f = facts(staged, product)
        f.consume(dict(cqc_location_id='CQC-EDGE',name='Example service',valid_from=start,
                       provider_id='P-EDGE',provider_name='Example provider',**extra),
                  'cqc_location_id','cqc_location','service','cqc'); f.w.flush()
    resolve(staged); project(staged, DAY, {'requests':[]}); validate(staged)
    assert bool(staged.execute("select 1 from selected where code='CQC-EDGE'").fetchall()) is current
    assert staged.execute("""select count(*) from source_observation join source_record using(source_record_id)
        where canonical_identifier='CQC-EDGE'""").fetchall() == [(2,)]


@pytest.mark.parametrize('target,current', [('closed',False), ('future',False), ('renewed',True), ('missing',True)])
def test_decisive_target_lifecycle_requires_independent_evidence(staged, target, current):
    if target != 'missing':
        f = facts(staged, 'ods/etr')
        f.consume(dict(code='RCL',name='Example Trust',legal_start='2027-01-01' if target=='future' else '2010-01-01',
                       legal_end='' if target=='future' else '2020-01-01'), 'code','ods','organisation','ods')
        if target == 'renewed':
            f.consume(dict(code='RCL',name='Example Trust',legal_start='2022-01-01'), 'code','ods','organisation','ods')
        f.w.flush()
    f = facts(staged, 'ods/ets')
    f.consume(dict(code='CLOSED-TARGET-SITE',name='Example Site',operator='RCL'),
              'code','ods','site','ods'); f.w.flush()
    resolve(staged); project(staged, DAY, {'requests':[]}); interfaces(staged, 'example'); validate(staged)
    assert staged.execute("""select l.current_eligible from entity_location l join source_relationship r using(assertion_id)
        join source_record s on s.source_record_id=r.subject_record_id where s.canonical_identifier='CLOSED-TARGET-SITE'""").fetchall() == [(current,)]
    assert bool(staged.execute("""select 1 from reference_term t join organisation_record m using(organisation_id)
        join source_record r on r.source_record_id=m.source_record_id
        where r.canonical_identifier='RCL' and t.current_eligible""").fetchall()) is current


def test_native_ciw_update_format_supersedes_without_losing_precision(staged):
    f = facts(staged, 'ciw/services')
    for name, stamp, provider in [('Alpha old','01/11/2026 19:40','POLD'), ('Zebra new','02/11/2026 20:45','PNEW')]:
        f.consume(dict(service_urn='SIN-ORDER',name=name,updated=stamp,provider_urn=provider,provider_name=provider),
                  'service_urn','ciw_service','service','ciw')
    f.w.flush(); resolve(staged); project(staged, DAY, {'requests':[]}); validate(staged)
    assert staged.execute("select label from selected where code='SIN-ORDER'").fetchall() == [('Zebra new',)]
    assert staged.execute("""select t.canonical_identifier,l.current_eligible from entity_location l
        join source_relationship r using(assertion_id) join source_record s on s.source_record_id=r.subject_record_id
        join source_record t on t.source_record_id=r.target_record_id where s.canonical_identifier='SIN-ORDER'
        order by 1""").fetchall() == [('PNEW',True),('POLD',False)]
    assert staged.execute("select value_text from source_attribute where attribute_key='updated' order by 1").fetchall() == [
        ('01/11/2026 19:40',), ('02/11/2026 20:45',)]
    assert evidence_metrics(staged)['ciw/services']['source_updated_filled'] == 2
    with pytest.raises(PipelineError, match='source_updated_filled'):
        check_regression({'ciw/services':{'observations':100}}, {'ciw/services':{'observations':100,'source_updated_filled':100}}, {})


@pytest.mark.parametrize('product', [p for p in intake.REGISTRY if p.startswith('ods/')])
def test_checked_ods_requires_every_consumed_native_position(tmp_path, product):
    fields = ods_fields(product); width = max(i for i in fields.values() if i is not None)+1
    path = tmp_path/(product+'.csv'); path.parent.mkdir()
    row = ['']*width; row[0]='W001' if product=='ods/epraccur' else 'Z001'; row[1]='Example'
    if product=='ods/epraccur': row[fields['prescribing_setting_roles']]='RO76'
    with path.open('w',newline='') as out: csv.writer(out).writerow(row)
    assert list(read_product(tmp_path, product, require_evidence=True))
    with path.open('w',newline='') as out: csv.writer(out).writerow(row[:-1])
    with pytest.raises(PipelineError, match='Invalid .* identity'):
        list(read_product(tmp_path, product, require_evidence=True))


def test_missing_nspl_termination_field_fails_but_supplied_blank_is_current(tmp_path):
    path = tmp_path/'native.csv'
    header='pcds,ctry26cd,rgn26cd,cty26cd,lad26cd,icb26cd,sicbl26cd'
    row='TN24 0LZ,E92000001,E12000008,E10000016,E07000001,E54000032,'
    path.write_text(header+'\n'+row+'\n')
    with pytest.raises(SourceSchemaError, match='doterm'): build_postcode_parquet(path,tmp_path/'rejected.parquet')
    path.write_text(header+',doterm\n'+row+',\nME7 8YH,E92000001,E12000008,E10000016,E07000001,E54000032,,202001\n')
    build_postcode_parquet(path,tmp_path/'accepted.parquet')
    with duckdb.connect() as db:
        assert db.execute('select postcode_compact,terminated from read_parquet(?) order by 1',
                          [str(tmp_path/'accepted.parquet')]).fetchall() == [('ME78YH',True),('TN240LZ',False)]


@pytest.mark.parametrize('kind,remove_decision', [('location',True),('organisation',True),('location',False),('organisation',False)])
def test_wire_verification_requires_links_and_their_minimum_witnesses(v2_release, tmp_path, kind, remove_decision):
    out = tmp_path/'broken'; shutil.copytree(v2_release,out)
    with duckdb.connect() as db:
        for table in ('resolution_decision','resolution_evidence'):
            db.execute(f'create table {table} as select * from read_parquet(?)', [str(out/(table+'.parquet'))])
        db.execute("delete from resolution_evidence where resolution_decision_id in (select resolution_decision_id from resolution_decision where decision_kind=? and decision_outcome='accepted')", [kind+'_identity_link'])
        if remove_decision:
            db.execute("delete from resolution_decision where decision_kind=? and decision_outcome='accepted'", [kind+'_identity_link'])
        m = json.loads((out/'manifest.json').read_bytes())
        for table in ('resolution_decision','resolution_evidence'):
            path = out/(table+'.parquet'); path.unlink()
            db.execute(f'copy (select * from {table} order by {table}_id) to ? (format parquet)',[str(path)])
            m['assets'][path.name]=asset(path);m['tables'][table]['rows']=db.execute('select count(*) from '+table).fetchall()[0][0]
        write_json(out/'manifest.json',m)
    with pytest.raises(PipelineError,match='identity link (connectivity|evidence coverage)'): verify(out)


def test_failed_optional_checks_with_usable_cache_still_need_attention():
    row = dict(source_edition_id='usable',freshness_state='cached_usable',lookup_outcome='failed')
    ledger={'requests':[row]}
    m=dict(sources=[],enrichment_state=enrichment_state(ledger),maintained_review={'state':'current'})
    assert m['enrichment_state']=='complete'
    assert degradation(m,ledger)==['ORD checks failed: 1']
    assert degradation(m,ledger,bridge_enabled=False)==[]
    ledger['requests'][0]['lookup_outcome']='success_nonempty'
    assert degradation(m,ledger)==[]


def ord_entry(code, instance='REUSE'):
    payload=dict(code=code,name='Example '+code,status='Active',record_class='RC2',updated=None,
                 dates=[],roles=[],premises={},relationships=[dict(code='RE6',instance=instance,status='Active',
                    target='RXX',target_role='RO142',role_instance=None,dates=[])])
    return dict(bridge.blank(),facts=payload,response_sha256=bridge.checksum(payload),lookup_outcome='success_nonempty',
                last_attempt_at='2026-12-02T10:00:00Z',last_success_at='2026-12-02T10:00:00Z')


@pytest.mark.parametrize('shared_id', [True,False])
def test_native_instance_conflicts_across_subjects(staged, shared_id):
    entries={code:ord_entry(code,'REUSE' if shared_id else code) for code in ('7A601','WLS1')}
    ledger=bridge.ledger(list(entries),entries,DAY)
    f=facts(staged,'ods/wlhbsite');bridge.include(f,ledger,entries);f.w.flush()
    resolve(staged);project(staged,DAY,ledger);validate(staged)
    assert bool(staged.execute('select 1 from incompatible_instances').fetchall()) is shared_id
    assert staged.execute("""select count(*) filter(where current_eligible) from entity_location l
        join source_relationship r using(assertion_id) where r.native_relationship_id is not null""").fetchall()==[(0 if shared_id else 2,)]


def test_adjacent_native_instance_subject_reuse_keeps_both_witnesses(tmp_path):
    code=bridge.universe(ROOT/'dbt/fixtures',evaluation=DAY)[0]
    artifact=tmp_path/'ord.json';bridge.write_artifact(artifact,[code],{code:ord_entry(code)})
    old=tmp_path/'old';build(ROOT/'dbt/fixtures',old,fixtures=True,bridge=artifact,now=NOW)
    work=tmp_path/'next';work.mkdir()
    with connect(work/'db') as db:
        stage(db,ROOT/'dbt/fixtures',work,DAY)
        entries={'WLS1':ord_entry('WLS1')};ledger=bridge.ledger(list(entries),entries,DAY)
        f=facts(db,'ods/wlhbsite');bridge.include(f,ledger,entries);f.w.flush()
        resolve(db);project(db,DAY,ledger);interfaces(db,'next')
        diff=compare(db,'next',old)
        assert len(diff['native_instance_conflicts'])==1
        details,=diff['native_instance_conflict_details'].values()
        assert len(details['previous'])==len(details['current'])==1
        assert details['previous'][0]['subject_record_id']!=details['current'][0]['subject_record_id']


@pytest.mark.parametrize('product', ['ons/postcodes','ods/npraccur'])
def test_native_schema_rejection_restores_compatible_cache_or_fails_required_core(tmp_path,monkeypatch,product):
    spec=intake.REGISTRY[product]
    monkeypatch.setattr(intake,'SPECS',(spec,));monkeypatch.setattr(intake,'REQUIRED',{product})
    monkeypatch.setattr(intake,'products_for',lambda _: (product,))
    monkeypatch.setattr(intake,'registry_shape',lambda *args,**kwargs: None)
    monkeypatch.setattr(intake,'measure_source',lambda *args: 1)
    raw=tmp_path/'raw';(raw/'ons').mkdir(parents=True);(raw/'ods').mkdir()
    def land(*args,**kwargs):
        if product.startswith('ons/'):
            native=tmp_path/'native.csv';native.write_text('pcds\nTN24 0LZ\n')
            build_postcode_parquet(native,raw/'ons/postcodes.parquet')
        else:
            with (raw/'ods/npraccur.csv').open('w',newline='') as out:
                csv.writer(out).writerow(['Z001','Example']+['']*10)
    monkeypatch.setattr(intake,'land_spec',land)
    cache=tmp_path/'cache';path=cache/intake.projection_path(product);path.parent.mkdir(parents=True)
    if product.startswith('ons/'):
        with duckdb.connect() as db:
            db.execute('copy (select * from read_csv(?)) to ? (format parquet)',
                       [str(ROOT/'dbt/fixtures/ons/postcodes.csv'),str(path)])
            count=db.execute('select count(*) from read_parquet(?)',[str(path)]).fetchall()[0][0]
    else:
        path.write_text('[1,[["code","Z001"],["name","Accepted practice"]]]\n');count=1
    previous={'sources':[dict(product=product,state='included',projection_version=intake.version(product),rows=count,
                              last_success_at='2026-12-01T12:00:00Z')]}
    ledger=intake.acquire(None,raw,tmp_path/'projected',previous,cache,DAY)
    assert ledger[product]['state']=='cached' and ledger[product]['last_success_at']=='2026-12-01T12:00:00Z'
    assert 'doterm' in ledger[product]['failure_detail'] if product.startswith('ons/') else 'identity' in ledger[product]['failure_detail']
    with pytest.raises(PipelineError,match='Required products unavailable'):
        intake.acquire(None,raw,tmp_path/'unavailable',{},tmp_path/'no-cache',DAY)


def test_invalid_ciw_update_is_rejected_at_checked_input_boundary(tmp_path):
    (tmp_path/'ciw').mkdir()
    (tmp_path/'ciw/services.csv').write_text('service_urn,name,updated\nSIN1,Example,unparseable\n')
    with pytest.raises(PipelineError,match='CIW update date'):
        list(read_product(tmp_path,'ciw/services'))

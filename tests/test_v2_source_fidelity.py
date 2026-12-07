"""Check native source meanings and exported evidence, beyond internal consistency."""
import csv
from datetime import date, datetime, timezone
import json
from pathlib import Path
import shutil

import duckdb
import pytest
from openpyxl import Workbook

from ingest import convert
from ingest.v2 import bridge, intake
from ingest.v2.checks import validate
from ingest.v2.errors import PipelineError, SourceSchemaError
from ingest.v2.facts import Facts
from ingest.v2.identity import canonical, key
from ingest.v2.package import asset, verify, write_json
from ingest.v2.projection import project
from ingest.v2.publisher import build, metadata
from ingest.v2.resolution import resolve
from ingest.v2.schema import TERM_EXACT_FIELDS, MATCH_INPUT_FIELDS
from ingest.v2.serving import interfaces
from ingest.v2.stage import connect, stage
from ingest.v2.storage import Writer, literal

ROOT = Path(__file__).resolve().parents[1]
DAY = date(2026,12,2)
NOW = datetime(2026,12,2,18,tzinfo=timezone.utc)


def append_ods(raw, product, values):
    row = [""] * 27
    for column, value in values.items():
        row[column-1] = value
    with (raw / (product+".csv")).open("a",newline="",encoding="utf-8") as out:
        csv.writer(out).writerow(row)


def test_native_ods_roles_names_addresses_and_current_selection(tmp_path):
    raw=tmp_path/"raw"
    shutil.copytree(ROOT/"dbt/fixtures",raw)
    # Expected meanings come from the ODS field dictionaries, not adapter constants.
    for code, roles in (("CDC1","RO317"),("CDC2","RO317|RO320"),("EPACT1","RO31"),("EPACT2","RO31|RO317")):
        append_ods(raw,"ods/ets",{1:code,2:code+" site",10:"TN24 0LZ",14:roles,15:"RXX"})
    append_ods(raw,"ods/npraccur",{1:"Z00532",2:"EXAMPLE MEDICAL PRACTICE",5:"GREENCASTLE STREET",
                                  6:"SECOND LINE",7:"THIRD LINE",8:"KILKEEL",10:"BT34 4BH",13:"ACTIVE"})
    for code, setting, status in (("W60001","RO76|RO72","ACTIVE"),("W60002","RO760","ACTIVE"),
                                  ("W60003","RO76","PROPOSED"),("W60004","RO76","DORMANT"),
                                  ("W60005","RO76","UNRECOGNISED")):
        append_ods(raw,"ods/epraccur",{1:code,2:"Welsh practice",10:"CF10 1AA",13:status,14:"ALLOCATION",
                                      15:"7A4",24:"7A4",26:setting})
    with connect(tmp_path/"db") as db:
        stage(db,raw,tmp_path,DAY);resolve(db);project(db,DAY,{"requests":[]});interfaces(db,"native-fields")
        validate(db)
        selected={r[0] for r in db.execute("select code from selected").fetchall()}
        assert {"CDC1","CDC2","W60001","Z00532"} <= selected
        assert not selected & {"EPACT1","EPACT2","W60002","W60003","W60004","W60005"}
        assert db.execute("""select n.name_text,n.source_field,a.address_line_1,a.address_line_2,a.address_line_3,a.town
            from location_record l join source_observation o on o.source_observation_id=l.selected_observation_id
            join source_record r on r.source_record_id=l.source_record_id join source_name n on n.source_observation_id=o.source_observation_id
            join source_address a on a.source_observation_id=o.source_observation_id
            where r.native_identifier='Z00532' and n.name_kind='primary'""").fetchall() == [
                ("EXAMPLE MEDICAL PRACTICE","column:2","GREENCASTLE STREET","SECOND LINE","THIRD LINE","KILKEEL")]
        assert db.execute("""select attribute_key,source_field,value_text from source_attribute a
            join source_observation o using(source_observation_id) join source_record r using(source_record_id)
            where r.native_identifier='W60001' and attribute_key in ('role','primary_role','allocation_subtype','prescribing_setting_roles')
            order by attribute_key""").fetchall() == [
                ("allocation_subtype","column:14","ALLOCATION"),("prescribing_setting_roles","column:26","RO76|RO72")]
        assert db.execute("""select count(distinct l.source_record_id) from entity_location l
            join source_record r using(source_record_id) where r.native_identifier in ('CDC1','CDC2')
            and l.association_type='organisation_assertion' and l.current_eligible""").fetchall() == [(2,)]
        assert db.execute("""select count(distinct t.source_record_id) from reference_term t join source_record r using(source_record_id)
            where r.native_identifier in ('CDC1','CDC2') and t.current_eligible and t.term_kind='identifier'""").fetchall() == [(2,)]


@pytest.mark.parametrize("kind", ["hospitals","practices"])
def test_phs_native_header_loss_rejected_but_explicit_blank_name_retained(tmp_path, kind):
    converter = convert.convert_phs_hospitals if kind=='hospitals' else convert.convert_phs_practices
    fields = (["HospitalCode","HospitalName","HealthBoard","CouncilArea"] if kind=='hospitals' else
              ["PracticeCode","GPPracticeName","HB","PracticeType"]) + ["AddressLine1","AddressLine2","AddressLine3","AddressLine4","Postcode"]
    source,dest=tmp_path/"native.csv",tmp_path/"converted.csv"
    def write(names):
        with source.open("w",newline="",encoding="utf-8") as out:
            w=csv.DictWriter(out,names);w.writeheader()
            for code,name in (("TEST1","Named service"),("TEST2","")):
                row=dict.fromkeys(names,"");row[names[0]]=code;row[names[1]]=name;row["Postcode"]="TN24 0LZ";w.writerow(row)
    write(fields)
    assert converter(source,dest)==2
    rows=list(csv.DictReader(dest.open(encoding="utf-8")))
    assert rows[1]["name"]=="" and rows[1]["address_1"]==""
    for missing in ("AddressLine1", "AddressLine4", fields[3]):
        write([n if n!=missing else "RenamedColumn" for n in fields])
        with pytest.raises(SourceSchemaError,match=missing): converter(source,dest)


@pytest.mark.parametrize("kind", ["ciw","inspectorate","rqia"])
def test_regulators_keep_identifiable_in_scope_blank_names(tmp_path, kind):
    source,dest=tmp_path/"source.csv",tmp_path/"out.csv"
    if kind=='rqia':
        source=source.with_suffix('.xlsx');book=Workbook();sheet=book.active
        sheet.append(["Service ID","Service","Address Line1","Address Line2","Town","Postcode","Category","Provider"])
        sheet.append(["123456","","Road","","Belfast","BT12 6BA","Nursing (NH)","Example provider"])
        book.save(source);assert convert.convert_rqia(source,dest)==1
    else:
        names,values = ((["Service URN","Service name","Service type","Service sub-type","Service postcode","Provider name"],
                         ["SIN-TEST","","Care Home Service","Adults With Nursing","CF10 1AA","Example provider"])
                        if kind=='ciw' else
                        (["CSNumber","CareService","Subtype","ServiceName","Service_Postcode","ServiceStatus"],
                         ["CS123","Care Home Service","Older People","","EH1 2NG","Active"]))
        with source.open('w',newline='',encoding='utf-8') as out:
            w=csv.writer(out);w.writerow(names);w.writerow(values)
        assert (convert.convert_ciw if kind=='ciw' else convert.convert_care_inspectorate)(source,dest)==1
    assert list(csv.DictReader(dest.open(encoding='utf-8')))[0]['name']==''


def test_missing_native_phs_header_uses_cache_or_fails_required_core(tmp_path, monkeypatch):
    product='phs/hospitals';spec=intake.REGISTRY[product]
    native=tmp_path/'renamed.csv'
    native.write_text('HospitalCode,HospitalName,Postcode,HealthBoard\nH1,Hospital,TN24 0LZ,B1\n',encoding='utf-8')
    def land(*args,**kwargs):
        convert.convert_phs_hospitals(native,kwargs['raw']/'phs/hospitals.csv')
    monkeypatch.setattr(intake,'land_spec',land)
    monkeypatch.setattr(intake,'SPECS',(spec,));monkeypatch.setattr(intake,'REQUIRED',{product})
    # Synthetic count floor; cache payload and projection compatibility are still validated.
    monkeypatch.setattr(intake,'registry_shape',lambda *args,**kwargs:None)
    cache=tmp_path/'cache';path=cache/intake.projection_path(product);path.parent.mkdir(parents=True)
    path.write_text(canonical([1,sorted(dict(hospital_code='H1',name='Accepted hospital').items())])+'\n',encoding='utf-8')
    previous={'sources':[dict(product=product,state='included',projection_version='public-fields-5',rows=1,
                              last_success_at='2026-12-01T12:00:00Z')]}
    ledger=intake.acquire(None,tmp_path/'raw',tmp_path/'projected',previous,cache,DAY)
    assert ledger[product]['state']=='cached' and ledger[product]['last_success_at']=='2026-12-01T12:00:00Z'
    assert 'AddressLine1' in ledger[product]['failure_detail']
    with pytest.raises(PipelineError,match='Required products unavailable'):
        intake.acquire(None,tmp_path/'raw',tmp_path/'no-cache',{},tmp_path/'absent',DAY)


@pytest.mark.parametrize("asset_name,partial", [("reference_term",False),("reference_term",True),
                                             ("group_member_detail",False),("group_member_detail",True)])
def test_full_wire_verifier_rejects_missing_matching_paths(v2_release,tmp_path,asset_name,partial):
    out=tmp_path/'broken';shutil.copytree(v2_release,out)
    path=out/(asset_name+'.parquet');replacement=out/'replacement.parquet'
    with duckdb.connect() as db:
        if asset_name=='reference_term':
            condition="term_kind<>'name'" if partial else 'false'
        else:
            condition="detail_kind<>'identifier'" if partial else 'false'
        db.execute('copy (select * from read_parquet(?) where '+condition+') to ? (format parquet)',[str(path),str(replacement)])
    replacement.replace(path)
    manifest=json.loads((out/'manifest.json').read_bytes());manifest['assets'][path.name]=asset(path);write_json(out/'manifest.json',manifest)
    with pytest.raises(PipelineError,match='coverage'):verify(out)


def test_full_wire_verifier_rejects_false_normalisation_with_recalculated_keys(v2_release,tmp_path):
    out=tmp_path/'broken';shutil.copytree(v2_release,out);path=out/'reference_term.parquet';replacement=out/'replacement.parquet'
    with connect(':memory:') as db:
        for table in ('reference_term','source_name'):
            db.execute(f"create table {table} as select * from read_parquet(?)",[str(out/(table+'.parquet'))])
        cursor=db.execute("select * from reference_term where claim_table='source_name' and source_projection_table='entity_alias' limit 1")
        names=[c[0] for c in cursor.description];row=dict(zip(names,cursor.fetchall()[0]))
        field,kind=db.execute('select source_field,name_kind from source_name where source_name_id=?',[row['claim_id']]).fetchall()[0]
        prior=row['reference_term_id'];row['term_normalised']='UNRELATED MATCHING NAME'
        def value(name):
            if name=='semantic_role':return canonical([field,kind])
            return str(row[name]).lower() if isinstance(row[name],bool) else row[name]
        db.execute('update reference_term set term_normalised=?,reference_term_id=?,match_input_fingerprint=? where reference_term_id=?',
                   [row['term_normalised'],key('rt2',*[value(f) for f in TERM_EXACT_FIELDS]),
                    key('mi1',*[value(f) for f in MATCH_INPUT_FIELDS]),prior])
        db.execute('copy (select * from reference_term order by reference_term_id) to ? (format parquet)',[str(replacement)])
    replacement.replace(path)
    manifest=json.loads((out/'manifest.json').read_bytes());manifest['assets'][path.name]=asset(path);write_json(out/'manifest.json',manifest)
    with pytest.raises(PipelineError,match='term normalisation'):verify(out)


@pytest.fixture
def staged(tmp_path):
    with connect(tmp_path/'db') as db:
        stage(db,ROOT/'dbt/fixtures',tmp_path,DAY)
        yield db


def source_facts(db, product):
    f=Facts(Writer(db),DAY)
    f.records.update(r[0] for r in db.execute('select source_record_id from source_record').fetchall())
    f.product=product
    f.edition=db.execute('select source_edition_id from source_edition where source_product_id=?',[product]).fetchall()[0][0]
    f.locator='source-example'
    return f


def test_country_fallback_requires_a_single_country_product(staged):
    f=source_facts(staged,'ods/ets')
    for code,postcode in (('RGT1W','JE1 3QS'),('RHM58',None),('REM95',None),('RHM34',None),('WELSH-SITE','CF10 1AA')):
        f.consume(dict(code=code,name=code,postcode=postcode),'code','ods','site','ods')
    f.w.flush()
    f=source_facts(staged,'phs/hospitals')
    f.observe(f.record('phs_hospital','H-COUNTRY'),'phs_hospital',dict(hospital_code='H-COUNTRY',name='Country only hospital'),'hospital_code','site')
    f.w.flush()
    # Known Welsh lookup remains authoritative; a missing or unsupported lookup proves no England location.
    staged.execute("""update source_address a set postcode_lookup_outcome='current',postcode_lookup_rule='nspl-1',
        postcode_lookup_source_edition_id=(select source_edition_id from source_edition where source_product_id='ons/postcodes')
        where postcode_compact='CF101AA'""")
    resolve(staged);project(staged,DAY,{'requests':[]});validate(staged)
    assert not staged.execute("""select 1 from entity_location l join source_record r using(source_record_id)
        join search_entity e using(entity_id) where r.native_identifier in ('RGT1W','RHM58','REM95','RHM34')
        and e.entity_type='country' and l.current_eligible""").fetchall()
    assert staged.execute("""select e.display_name from entity_location l join source_record r using(source_record_id)
        join search_entity e using(entity_id) where r.native_identifier='WELSH-SITE' and e.entity_type='country'
        and l.current_eligible""").fetchall()==[('Wales',)]
    assert staged.execute("""select 1 from entity_location l join search_entity e using(entity_id)
        where e.display_name='Scotland' and l.geography_basis='product_country' and l.current_eligible limit 1""").fetchall()


def test_exact_assertions_preserve_all_provider_observations_independent_of_row_order():
    results=[]
    for labels in (('Alpha Provider','Beta Provider','Alpha Provider'),('Beta Provider','Alpha Provider','Alpha Provider')):
        with connect(':memory:') as db:
            from ingest.v2.schema import create_tables
            create_tables(db)
            f=Facts(Writer(db),DAY);f.product='cqc/locations';f.edition='test-edition'
            for label in labels:
                f.locator=label
                f.consume(dict(cqc_location_id='SITE',name='Same site',provider_id='PROVIDER',provider_name=label),
                          'cqc_location_id','cqc_location','service','cqc')
            f.w.flush()
            paths=db.execute("select assertion_id,target_observation_id from source_relationship order by 1").fetchall()
            assert len(paths)==2
            assert db.execute("select count(distinct assertion_comparison_key) from source_relationship").fetchall()==[(1,)]
            assert db.execute("select count(distinct target_record_id) from source_relationship").fetchall()==[(1,)]
            results.append(paths)
    assert results[0]==results[1]


@pytest.mark.parametrize('product,expected', [('cqc/locations','Provider Address Line 2'),('ciw/services','Provider address line 2')])
def test_provider_blank_claim_has_provider_header_not_service_header(staged,product,expected):
    f=source_facts(staged,product)
    ns,id_field=('cqc_location','cqc_location_id') if product.startswith('cqc/') else ('ciw_service','service_urn')
    f.consume({id_field:'BLANK-PATH','name':'Example service','address_1':'Service Road','address_2':'Service second line',
               'provider_id':'BLANK-PROVIDER','provider_urn':'BLANK-PROVIDER','provider_name':'Example provider',
               'provider_ownership':'NHS Body','provider_type':'NHS Body','provider_address_1':'Provider Road',
               'provider_address_2':''},id_field,ns,'service',product.split('/')[0])
    f.w.flush()
    assert staged.execute("""select a.source_field,a.value_presence from source_attribute a
        join source_observation o using(source_observation_id) where o.observation_origin='embedded_endpoint'
        and a.attribute_key='address_2_blank' and a.source_field=?""",[expected]).fetchall()==[(expected,'supplied_blank')]
    assert staged.execute("""select a.address_line_1 from source_address a join source_observation o using(source_observation_id)
        join source_record r using(source_record_id) where r.native_identifier='BLANK-PROVIDER'""").fetchall()==[('Provider Road',)]


def ord_record(code,name,kind='RC2',relationships=()):
    return dict(code=code,name=name,status='Active',record_class=kind,updated=None,dates=[],roles=[],premises={},relationships=list(relationships))


def ord_relation(target,status='Active',instance='123',dates=()):
    return dict(code='RE6',instance=instance,status=status,target=target,target_role='RO142',role_instance=None,dates=list(dates))


def ord_entry(facts,stamp='2026-12-02T10:00:00Z'):
    return dict(bridge.blank(),facts=facts,response_sha256=bridge.checksum(facts),lookup_outcome='success_nonempty',
                last_attempt_at=stamp,last_success_at=stamp)


@pytest.mark.parametrize('mode', ['empty','mixed','nonempty'])
def test_ord_checked_coverage_distinguishes_empty_from_usable_enrichment(tmp_path,mode):
    from ingest.v2.operations import degradation
    entries={'W001':ord_entry(ord_record('W001','Known organisation','RC1'))}
    if mode in ('empty','mixed'):
        entries['W002']=dict(bridge.blank(),lookup_outcome='success_empty',response_sha256=bridge.checksum(None),
                             last_attempt_at='2026-12-02T10:00:00Z',last_success_at='2026-12-02T10:00:00Z')
    if mode=='empty':del entries['W001']
    ledger=bridge.ledger(list(entries),entries,DAY)
    (tmp_path/'coverage.json').write_text('[]',encoding='utf-8')
    m=metadata(tmp_path,'test',NOW,False,'fixture',ledger);m['maintained_review']={'state':'current'}
    assert m['enrichment_state']==('complete' if mode=='nonempty' else 'degraded')
    assert bool(degradation(m,ledger)) is (mode!='nonempty')
    assert all(r['last_success_at'] for r in ledger['requests'])


@pytest.mark.parametrize('age,independent', [(28,False),(29,False),(29,True)])
def test_expired_ord_names_do_not_supply_current_matches(staged,age,independent):
    f=source_facts(staged,'ods/wlhb')
    if independent:
        f.observe(f.record('ods','QZZ'),'ods',dict(code='QZZ',name='Independent current name'),'code','organisation')
    code=bridge.universe(ROOT/'dbt/fixtures',evaluation=DAY)[0]
    entries={code:ord_entry(ord_record(code,'Fetched site',relationships=[ord_relation('QZZ')]),'2026-11-04T10:00:00Z'),
             'QZZ':ord_entry(ord_record('QZZ','Fetched organisation','RC1'),'2026-11-04T10:00:00Z')}
    day=date(2026,12,2) if age==28 else date(2026,12,3)
    ledger=bridge.ledger([code],entries,day);bridge.include(f,ledger,entries);f.w.flush()
    resolve(staged);project(staged,day,ledger);interfaces(staged,'expiry');validate(staged)
    from ingest.v2.serving_checks import verify_terms
    verify_terms(staged)
    assert bool(staged.execute("select 1 from reference_term where term_text='Fetched organisation' and current_eligible").fetchall()) is (age==28)
    if independent:
        assert staged.execute("select 1 from reference_term where term_text='Independent current name' and current_eligible").fetchall()
    assert staged.execute("select count(*) from source_name where name_text='Fetched organisation'").fetchall()==[(1,)]


@pytest.mark.parametrize('other_date,accepted',[('2025-01-01',True),('2026-06-01',False),(None,False)])
def test_organisation_and_site_crosswalk_withhold_current_grain_conflict(staged,other_date,accepted):
    f=source_facts(staged,'cqc/locations')
    rid=f.record('cqc_provider','GRA1')
    for ownership,updated in (('NHS Body','2026-06-01'),('Local Authority',other_date)):
        f.observe(rid,'cqc_provider',dict(code='GRA1',provider_name='Example NHS body',provider_ownership=ownership,updated=updated),
                  'code','organisation','embedded_endpoint')
    f.consume(dict(cqc_location_id='RZ9',name='Grain site',provider_id='GRA1',provider_name='Example NHS body',
                   provider_ownership='NHS Body',postcode='TN24 0LZ'),'cqc_location_id','cqc_location','service','cqc')
    f.w.flush()
    f=source_facts(staged,'ods/etr')
    f.observe(f.record('ods','GRA1'),'ods',dict(code='GRA1',name='Example NHS body'),'code','organisation');f.w.flush()
    f=source_facts(staged,'ods/ets')
    f.consume(dict(code='RZ9',name='Grain site',operator='GRA1',postcode='TN24 0LZ'),'code','ods','site','ods');f.w.flush()
    refresh_lookup(staged)
    resolve(staged);project(staged,DAY,{'requests':[]});validate(staged)
    for kind,code in (('organisation_identity_link','GRA1'),('location_identity_link','RZ9')):
        outcome=staged.execute("""select decision_outcome from resolution_decision d join source_record a
            on a.source_record_id=d.left_record_id join source_record b on b.source_record_id=d.right_record_id
            where d.decision_kind=? and a.native_identifier=? and b.native_identifier=?""",[kind,code,code]).fetchall()
        assert outcome==[('accepted' if accepted else 'withheld',)]
    if not accepted:
        assert staged.execute("""select 1 from resolution_evidence e join resolution_decision d using(resolution_decision_id)
            where d.decision_kind='organisation_identity_link' and d.reason_code='incompatible_grain'
            and e.evidence_table='source_observation' and e.evidence_role='conflicting_claim'""").fetchall()


@pytest.mark.parametrize('shape,conflict', [('same_interval',True),('separate_intervals',False),('separate_instances',False),('duplicate',False)])
def test_ord_instance_status_conflicts_require_same_identity_and_overlapping_interval(staged,shape,conflict):
    code=bridge.universe(ROOT/'dbt/fixtures',evaluation=DAY)[0]
    relations=[ord_relation('7A4')]
    if shape=='same_interval':relations.append(ord_relation('7A4','Inactive'))
    elif shape=='separate_intervals':
        relations=[ord_relation('7A4',dates=[['Operational','2021-01-01',None]]),
                   ord_relation('7A4','Inactive',dates=[['Operational','2010-01-01','2021-01-01']])]
    elif shape=='separate_instances':relations.append(ord_relation('7A4','Inactive',instance='456'))
    else:relations.append(ord_relation('7A4'))
    entries={code:ord_entry(ord_record(code,'Welsh site',relationships=relations))};ledger=bridge.ledger([code],entries,DAY)
    f=source_facts(staged,'ods/wlhbsite');bridge.include(f,ledger,entries);f.w.flush()
    resolve(staged);project(staged,DAY,ledger);validate(staged)
    assert bool(staged.execute('select 1 from incompatible_instances').fetchall()) is conflict
    current=staged.execute("""select l.current_eligible from entity_location l join source_relationship r using(assertion_id)
        where r.native_relationship_id='123'""").fetchall()
    assert any(row[0] for row in current) is not conflict


def test_native_instance_reuse_reports_both_builds_without_flagging_status_updates(tmp_path):
    from ingest.v2.changes import compare
    code=bridge.universe(ROOT/'dbt/fixtures',evaluation=DAY)[0];artifact=tmp_path/'ord.json'
    def prepare(target,status='Active'):
        entries={code:ord_entry(ord_record(code,'Welsh site',relationships=[ord_relation(target,status)]))}
        bridge.write_artifact(artifact,[code],entries)
    prepare('7A4');old=tmp_path/'old'
    build(ROOT/'dbt/fixtures',old,fixtures=True,bridge=artifact,now=NOW)
    for target,status,warning in (('7A4','Inactive',False),('7A5','Active',True)):
        prepare(target,status);work=tmp_path/(target+status);work.mkdir()
        with connect(work/'db') as db:
            stage(db,ROOT/'dbt/fixtures',work,DAY,artifact);resolve(db)
            project(db,DAY,json.loads((work/'acquisition_status.json').read_bytes()));interfaces(db,'next')
            diff=compare(db,'next',old)
            assert bool(diff['native_instance_conflicts']) is warning
            if warning:
                details,=diff['native_instance_conflict_details'].values()
                assert details['previous'][0]['build_id']!=details['current'][0]['build_id']
                assert details['previous'][0]['target_record_id']!=details['current'][0]['target_record_id']
                assert details['previous'][0]['assertion_id'] and details['current'][0]['assertion_id']


def test_historical_only_edit_has_explicit_current_only_delta(v2_release,tmp_path):
    raw=tmp_path/'raw';shutil.copytree(ROOT/'dbt/fixtures',raw)
    path=raw/'cqc/deactivated_locations.csv'
    path.write_text(path.read_text(encoding='utf-8').replace('Former Example Home','Renamed historic home'),encoding='utf-8')
    out=tmp_path/'next';build(raw,out,fixtures=True,previous=v2_release,now=NOW)
    diff=json.loads((out/'release_diff.json').read_bytes())
    assert diff['semantic_inputs']['match-input-1']==[0,0]
    assert diff['semantic_input_profiles']['match-input-1']=='current_eligible_only'
    with duckdb.connect() as db:
        for label,root in (('a',v2_release),('b',out)):
            db.execute('create view '+label+' as select match_input_fingerprint from read_parquet('+literal(root/'reference_term.parquet')+') where is_historical')
        assert db.execute('select count(*) from ((select * from a except select * from b) union all (select * from b except select * from a))').fetchall()[0][0]>0


def refresh_lookup(db):
    db.execute("""update source_address set postcode_lookup_rule='nspl-1',postcode_lookup_outcome='unmatched',
        postcode_lookup_source_edition_id=(select source_edition_id from source_edition where source_product_id='ons/postcodes')
        where postcode_lookup_outcome='not_attempted' and postcode_compact is not null and postcode_lookup_rule='nspl-1'""")
    db.execute("""update source_address a set postcode_lookup_outcome=case when p.terminated::boolean then 'terminated' else 'current' end
        from geo_postcodes p where a.postcode_compact=p.postcode_compact""")



def test_source_predicate_is_available_to_standalone_sql_clients(tmp_path):
    path=tmp_path/'shared.duckdb'
    connect(path).close()
    with duckdb.connect(str(path)) as db:
        assert db.execute("select site_in_scope('ods/ets','RO31'),site_in_scope('ods/ets','RO317'),site_in_scope('ods/ets','RO31|RO317'),site_in_scope('cqc/locations','RO31')").fetchall()==[(False,True,False,True)]


def test_relative_evidence_guard_detects_street_loss_with_unchanged_postcodes():
    from ingest.v2.quality import check_regression
    old={'phs/hospitals':{'observations':244,'postcode_filled':244,'address_filled':244}}
    new={'phs/hospitals':{'observations':244,'postcode_filled':244,'address_filled':0}}
    with pytest.raises(PipelineError,match='address_filled'):check_regression(new,old,{})



@pytest.mark.parametrize('kind',['identifier','address','category','organisation_assertion','keyword_component'])
def test_detail_value_must_agree_with_native_evidence(v2_release,tmp_path,kind):
    out=tmp_path/'broken';shutil.copytree(v2_release,out);path=out/'group_member_detail.parquet';replacement=out/'replacement.parquet'
    with duckdb.connect() as db:
        db.execute('create table detail as select * from read_parquet(?)',[str(path)])
        db.execute("update detail set value_text='UNRELATED EVIDENCE VALUE' where rowid=(select min(rowid) from detail where detail_kind=?)",[kind])
        db.execute('copy (select * from detail) to ? (format parquet)',[str(replacement)])
    replacement.replace(path)
    manifest=json.loads((out/'manifest.json').read_bytes());manifest['assets'][path.name]=asset(path);write_json(out/'manifest.json',manifest)
    with pytest.raises(PipelineError,match='detail .*|summary keyword'):verify(out)



def test_wire_verifier_does_not_accept_complete_enrichment_without_usable_evidence(v2_release,tmp_path):
    out=tmp_path/'broken';shutil.copytree(v2_release,out)
    m=json.loads((out/'manifest.json').read_bytes());m['enrichment_state']='complete';write_json(out/'manifest.json',m)
    with pytest.raises(PipelineError,match='Enrichment state'):verify(out)

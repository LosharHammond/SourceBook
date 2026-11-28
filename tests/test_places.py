"""Overture Maps import, from a small local Parquet file shaped like the real release."""
import duckdb
import pytest

from sourcebook import catalog
from sourcebook.collect import overture
from sourcebook.db import DB


def make_release(path, per=30):
    con = duckdb.connect()
    con.execute("""CREATE TABLE t AS SELECT
        'gers-' || cc || '-' || i AS id,
        {'primary': CASE WHEN i % 3 = 0 THEN 'Good Health Pharmacy ' || i ELSE 'Star Bank Branch ' || i END} AS names,
        CASE WHEN i % 3 = 0 THEN 'pharmacy' ELSE 'bank_credit_union' END AS basic_category,
        {'primary': CASE WHEN i % 3 = 0 THEN 'pharmacy' ELSE 'bank_credit_union' END, 'hierarchy': CASE WHEN i % 3 = 0 THEN ['health','pharmacy'] ELSE ['finance','bank_credit_union'] END, 'alternates': []::VARCHAR[]} AS taxonomy,
        [{'freeform': i || ' Main St', 'locality': 'Accra', 'postcode': NULL, 'region': 'GA', 'country': cc}] AS addresses,
        CASE WHEN i % 2 = 0 THEN ['https://example' || i || '.com'] ELSE NULL END AS websites,
        ['+233 20 000 ' || i] AS phones, NULL::VARCHAR[] AS emails, ['https://facebook.com/p' || i] AS socials,
        0.9 AS confidence, {'xmin': -0.2, 'ymin': 5.6, 'xmax': -0.2, 'ymax': 5.6} AS bbox,
        CASE WHEN i = 5 THEN 'permanently_closed' ELSE 'open' END AS operating_status
        FROM (SELECT unnest(['gh','ke','us']) AS cc), range(?) r(i)""", [per])
    con.execute(f"COPY t TO '{path}' (FORMAT parquet)")


def test_pool_and_growth(tmp_path):
    src = tmp_path / "release.parquet"
    make_release(src)
    pool = tmp_path / "pool.parquet"
    meta = overture.build_pool(pool, per_country=20, source=str(src), log=lambda *a, **k: None)
    assert meta["countries"] == 3 and meta["rows"] == 60          # 20 kept per country, the closed place left out
    db = DB(tmp_path / "t.db")
    r1 = catalog.grow_places(db, pool, 30, log=lambda *a, **k: None)
    assert r1["new"] == 30
    r2 = catalog.grow_places(db, pool, 30, log=lambda *a, **k: None)
    assert r2["new"] == 30                                          # the next slice, never the same places twice
    assert db.entity_count() == 60
    found = db.search_page("pharmacies")
    assert found["total"] > 0 and "Pharmacy" in found["rows"][0]["name"]
    assert {c["code"] for c in found["countries"]} == {"GH", "KE", "US"}
    ghana = db.search_page("banks", country="GH")
    assert ghana["total"] and all(r["country"] == "GH" for r in ghana["rows"])
    e = db.entity(ghana["rows"][0]["dataset"], ghana["rows"][0]["slug"])
    assert e["contacts"]["phone"] and e["contacts"]["facebook"]


def test_quotas_spread_and_cap():
    q = overture.quotas({"US": 4000, "GH": 400, "TV": 3}, {"GH": 399}, 1000)
    assert sum(q.values()) == 1000 and q["GH"] == 1 and q["TV"] == 3 and q["US"] == 996


def test_sector_pool_fills_every_available_country_sector_and_reports_shortages(tmp_path):
    from sourcebook import coverage
    from starlette.testclient import TestClient
    from sourcebook.web import create_app
    src=tmp_path/'sectors-release.parquet';make_release(src)
    pool=tmp_path/'sector-pool.parquet'
    meta=overture.build_pool(pool,source=str(src),per_sector=5,log=lambda *a,**kw:None)
    assert meta['version']==3 and meta['rows']==30
    assert len(overture.sector_counts(pool))==6
    db=DB(tmp_path/'sector.db')
    result=coverage.grow(db,pool,target=100,per_sector=5,max_db_mb=0,log=lambda *a,**kw:None)
    assert result['new']==30
    for cc in ['GH','KE','US']:
        row=next(r for r in result['countries'] if r['code']==cc)
        assert row['sectors']['banks']['count']==5 and row['sectors']['pharmacies']['count']==5
        assert row['sectors']['software']['count']==0
    assert result['reason']=='source_shortage'
    again=coverage.grow(db,pool,target=100,per_sector=5,max_db_mb=0,log=lambda *a,**kw:None)
    assert again['new']==0 and db.entity_count()==30
    with TestClient(create_app(db,run_jobs=False)) as client:
        page=client.get('/coverage?in=KE')
        assert page.status_code==200 and 'Kenya' in page.text and 'No more matches' in page.text
        assert client.get('/coverage').status_code==200


def test_coverage_stops_at_configured_storage_budget(tmp_path):
    from sourcebook import coverage
    src=tmp_path/'limit-release.parquet';make_release(src)
    pool=tmp_path/'limit-pool.parquet';overture.build_pool(pool,source=str(src),per_sector=5,log=lambda *a,**kw:None)
    db=DB(tmp_path/'limit.db')
    report=coverage.grow(db,pool,target=100,per_sector=5,max_db_mb=0.001,log=lambda *a,**kw:None)
    assert report['limited'] and report['new']==0 and report['reason']=='storage_limit'


def test_prepare_pool_can_be_cached_before_importing(tmp_path,monkeypatch):
    import sys
    from sourcebook.__main__ import main
    src=tmp_path/'prepare-release.parquet';make_release(src)
    pool=tmp_path/'prepared.parquet';database=tmp_path/'prepared.db'
    monkeypatch.setattr(sys,'argv',['sourcebook','--db',str(database),'places','--coverage','--prepare-only','--source',str(src),'--pool',str(pool),'--per-sector','5'])
    main()
    assert overture.pool_metadata(pool)['version']==3
    assert DB(database).entity_count()==0


def test_detailed_taxonomy_keeps_software_companies_out_of_generic_offices(tmp_path):
    src=tmp_path/'base.parquet';make_release(src)
    detailed=tmp_path/'detailed.parquet'
    with duckdb.connect() as con:
        con.execute(f"CREATE TABLE details AS SELECT * FROM read_parquet('{src}')")
        con.execute("UPDATE details SET basic_category='corporate_or_business_office', taxonomy={'primary':'software_development','hierarchy':['businesses_and_services','software_development'],'alternates':[]::VARCHAR[]}")
        con.execute(f"COPY details TO '{detailed}' (FORMAT parquet)")
    pool=tmp_path/'detailed-pool.parquet'
    overture.build_pool(pool,source=str(detailed),per_sector=5,log=lambda *a,**kw:None)
    assert overture.sector_counts(pool)=={('GH','software'):5,('KE','software'):5,('US','software'):5}
    row=overture.take_sector(pool,'US','software',0,1)[0]
    assert row['category']=='software_development'


def test_requested_country_sector_gaps_are_filled_first(tmp_path):
    from sourcebook import coverage
    src=tmp_path/'requested-release.parquet';make_release(src)
    pool=tmp_path/'requested-pool.parquet';overture.build_pool(pool,source=str(src),per_sector=5,log=lambda *a,**kw:None)
    db=DB(tmp_path/'requested.db');db.log_search('banks in Kenya','banks','KE',None,False)
    report=coverage.grow(db,pool,target=5,per_sector=5,max_db_mb=0,requested_only=True,log=lambda *a,**kw:None)
    assert report['new']==5
    assert db.search_page('banks',country='KE')['total']==5
    assert db.search_page('banks',country='GH')['total']==0
    assert sum(row['total'] for row in report['countries'])==5


def test_updated_official_source_feed_is_imported_once_and_stays_searchable(tmp_path):
    import json
    db=DB(tmp_path/'verified.db');path=tmp_path/'verified.json'
    row={'name':'Source-backed Food Factory','country':'NG','city':'','website':'https://food.example','source_url':'https://food.example/about','topic':'food processing','services':['Food processing'],'verified_at':'2026-11-28'}
    path.write_text(json.dumps([row]))
    assert catalog.load_curated(db,path)==1
    assert catalog.load_curated(db,path)==0
    assert db.search_page('food processing',country='NG')['total']==1
    path.write_text(json.dumps([row,{**row,'name':'Second Source-backed Food Factory','website':'https://second.example'}]))
    assert catalog.load_curated(db,path)==1
    assert db.search_page('food processing',country='NG')['total']==2


def test_daily_growth_skips_coverage_imports_and_resumes(tmp_path):
    src=tmp_path/'release.parquet'; make_release(src)
    pool=tmp_path/'pool.parquet'
    overture.build_pool(pool,per_country=20,source=str(src),log=lambda *a,**k:None)
    db=DB(tmp_path/'growth.db')
    for cc in ['GH','KE','US']:
        catalog.ingest_places(db,cc,list(overture.take(pool,cc,0,10)))
    result=catalog.grow_places(db,pool,20,log=lambda *a,**k:None)
    assert result['new']==20 and db.entity_count()==50
    result=catalog.grow_places(db,pool,20,log=lambda *a,**k:None)
    assert result['new']==10 and result['reason']=='source_exhausted'
    assert catalog.grow_places(db,pool,20,log=lambda *a,**k:None)['new']==0


def test_pipeline_health_preserves_last_success_and_exposes_failure(tmp_path,monkeypatch):
    from sourcebook import pipeline
    db=DB(tmp_path/'health.db')
    monkeypatch.setattr(pipeline.time,'time',lambda:10000)
    pipeline.record(db,'worldwide','success')
    monkeypatch.setattr(pipeline.time,'time',lambda:11000)
    pipeline.record(db,'worldwide','running')
    pipeline.record(db,'worldwide','failure')
    row=pipeline.health(db)[0]
    assert row['status']=='failure' and row['last_success_at']==10000 and not row['stale']
    monkeypatch.setattr(pipeline.time,'time',lambda:20000)
    assert pipeline.health(db)[0]['stale']


def test_legacy_query_label_is_not_business_sector_evidence(tmp_path):
    from sourcebook.describe import template_description
    db=DB(tmp_path/'neutral.db')
    db.create_dataset('software-ng','Software development in Nigeria','', 'NG',{},None,'published')
    eid=db.upsert_entity('software-ng','Regional Development Commission',website='https://example.org')
    db.set_description(eid,'Regional Development Commission is a software development in Nigeria. It publishes a phone number.',[],[])
    db.reindex('software-ng')
    assert db.search_page('software development',country='NG')['total']==1
    assert catalog.repair_generated_descriptions(db)==1
    assert db.search_page('software development',country='NG')['total']==0
    assert catalog.repair_generated_descriptions(db)==0
    text,_=template_description('Regional Development Commission','software developer','Nigeria',[],[],[],'')
    assert 'software developer' not in text and 'listed in Nigeria' in text

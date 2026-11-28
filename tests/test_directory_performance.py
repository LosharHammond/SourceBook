import json
import re
import time
import pytest
from starlette.testclient import TestClient
from sourcebook import catalog, discover
from sourcebook.db import DB
from sourcebook.web import create_app


def seed(db, count=120):
    rows=[{'id':f'place-{i}', 'name':f'Active Cafe {i:03}', 'category':'restaurant', 'city':'Accra' if i%2==0 else 'Kumasi',
           'website':f'https://cafe{i}.example' if i%3 else '', 'phone':'+233200000000', 'lat':5.6,'lon':-0.2,'status':'open'} for i in range(count)]
    catalog.ingest_places(db,'GH',rows)
    catalog.ingest(db,'GH',[{'registry_id':'ARCHIVED0000000000001','name':'Archived Cafe Holdings 1990', 'city':'Accra','source_url':'https://example.org/registry/1'}])
    return rows


def test_business_search_hides_registry_only_rows_but_keeps_an_explicit_archive(tmp_path):
    db=DB(tmp_path/'s.db');seed(db,6)
    assert db.search_page('cafe')['total']==6
    assert db.search_page('cafe',scope='all')['total']==7
    assert 'Archived' not in db.search_page('cafe')['rows'][0]['name']
    online=db.search_page('popular current cafes online',online=True)
    assert online['total']==4 and all(r['website'] for r in online['rows'])
    assert db.search_page('Active Cafe 003')['rows'][0]['name']=='Active Cafe 003' # exact names beat website ordering
    assert db.search_page('cafe',city='Kumasi')['total']==3
    assert db.search_page('businesses',country='GH')['total']==6


def test_country_page_is_bounded_and_filters_in_sql(tmp_path,monkeypatch):
    db=DB(tmp_path/'d.db');seed(db)
    monkeypatch.setattr(db,'entities',lambda *a:pytest.fail('A country page must not load the full directory'))
    with TestClient(create_app(db,run_jobs=False)) as client:
        r=client.get('/d/businesses-gh')
        assert r.status_code==200 and 'Page 1 of 3' in r.text
        assert len(re.findall('class="name"',r.text))==50
        second=client.get('/d/businesses-gh?page=2')
        assert 'Active Cafe 050' in second.text and 'Active Cafe 000' not in second.text
        filtered=client.get('/d/businesses-gh?city=Accra&channel=phone')
        assert '60 matching businesses' in filtered.text
        assert 'page=2' in filtered.text and 'city=Accra' in filtered.text


def test_search_returns_saved_results_without_geocoding_or_queueing(tmp_path,monkeypatch):
    db=DB(tmp_path/'w.db');seed(db,6)
    async def forbidden(*a,**kw): pytest.fail('GET must not wait for live discovery')
    monkeypatch.setattr(discover,'resolve',forbidden)
    with TestClient(create_app(db,run_jobs=False)) as client:
        r=client.get('/search?q=cafes+in+Ghana')
        assert r.status_code==200 and 'Active Cafe' in r.text and 'Archived Cafe' not in r.text
        assert not db.jobs() and 'data-query="cafes in Ghana"' in r.text
        assert client.post('/search/start',data={'q':'cafes in Ghana'}).status_code==400
        assert 'Has a website' in r.text and 'Highest rated by members' in r.text


def test_nested_database_helpers_share_a_transaction_and_roll_back(tmp_path):
    db=DB(tmp_path/'atomic.db')
    with pytest.raises(RuntimeError):
        with db.session():
            db.set_meta('temporary','value')
            assert db.meta('temporary')=='value'
            raise RuntimeError('abort')
    assert db.meta('temporary') is None


def test_feedback_invalidates_search_order_and_hidden_rows_disappear(tmp_path):
    db=DB(tmp_path/'ratings.db');seed(db,6)
    rows=db.search_page('cafe',sort='rated')['rows']; entity=rows[-1]['entity']
    user=db.create_user('ratings@example.org','Reviewer','unused')
    db.review_business(entity,user,5,'A useful review from a real member.')
    assert db.search_page('cafe',sort='rated')['rows'][0]['entity']==entity
    db.hide(entity)
    assert entity not in [r['entity'] for r in db.search_page('cafe',sort='rated')['rows']]


def test_country_results_keep_location_and_options_when_paginating(tmp_path):
    db=DB(tmp_path/'pages.db');seed(db,120)
    with TestClient(create_app(db,run_jobs=False)) as c:
        page=c.get('/search?q=cafes+in+Accra&in=GH&sort=recent&online=1')
        assert page.status_code==200
        assert 'cafes%20in%20Accra' in page.text or 'cafes+in+Accra' in page.text
        assert 'sort=recent' in page.text and 'online=1' in page.text


def test_home_cache_initializes_even_just_after_machine_boot(tmp_path,monkeypatch):
    from sourcebook import web
    db=DB(tmp_path/'boot.db');seed(db,6)
    monkeypatch.setattr(web.time,'monotonic',lambda:1.0)
    with TestClient(create_app(db,run_jobs=False)) as client:
        r=client.get('/')
        assert r.status_code==200 and 'Ghana' in r.text


def test_category_matches_rank_ahead_of_names_that_only_mention_the_category(tmp_path):
    db=DB(tmp_path/'category.db')
    catalog.ingest_places(db,'GH',[
        {'id':'academy','name':'National Banking College','category':'college','city':'Accra','website':'https://college.example'},
        {'id':'bank','name':'Savings Union','category':'bank','city':'Accra','website':'https://bank.example'}])
    assert db.search_page('banks',country='GH')['rows'][0]['name']=='Savings Union'
    assert db.search_page('National Banking College',country='GH')['rows'][0]['name']=='National Banking College'


def test_country_facets_can_clear_a_country_written_in_the_query(tmp_path):
    from bs4 import BeautifulSoup
    from urllib.parse import urlparse,parse_qs
    db=DB(tmp_path/'facets.db');seed(db,6)
    with TestClient(create_app(db,run_jobs=False)) as c:
        page=c.get('/search?q=cafes+in+Ghana&online=1&sort=recent')
        link=BeautifulSoup(page.text,'html.parser').select_one('.facets a')['href']
        params=parse_qs(urlparse(link).query)
        assert params['q']==['cafes'] and params['in']==['world']
        assert params['online']==['1'] and params['sort']==['recent']
        assert 'in Ghana' not in BeautifulSoup(c.get(link).text,'html.parser').h1.get_text()


def test_topic_pages_rank_real_banks_above_financial_consultants_and_colleges(tmp_path):
    db=DB(tmp_path/'bank-topic.db')
    catalog.ingest_places(db,'GH',[
        {'id':'academy','name':'Banking College','category':'college university','website':'https://college.example'},
        {'id':'consultant','name':'Finance Consulting','category':'financial service','website':'https://consultant.example'}])
    db.upsert_dataset('bank-in-ghana','Bank in Ghana','','GH',{})
    db.set_status('bank-in-ghana','discovered')
    db.upsert_entity('bank-in-ghana','GCB Bank',website='https://gcb.example')
    db.reindex('bank-in-ghana')
    assert db.search_page('banks',country='GH')['rows'][0]['name']=='GCB Bank'


def test_worldwide_search_balances_countries_and_never_defaults_live_to_ghana(tmp_path,monkeypatch):
    monkeypatch.setenv('SOURCEBOOK_DEFAULT_COUNTRY','GH')
    db=DB(tmp_path/'world.db')
    for cc in ['GH','US','GB','FR','DE','IN']:
        catalog.ingest_places(db,cc,[{'id':cc+str(i),'name':('Cafe Cafe Cafe' if cc=='GH' else 'Cafe')+str(i),'category':'cafe','website':'https://example.org/'+cc+str(i)} for i in range(12)])
    found=db.search_page('cafes',per_page=6)
    assert len({r['country'] for r in found['rows']})==6
    assert len(db.search_page('cafes',country='US')['rows'])==12
    with TestClient(create_app(db,run_jobs=False)) as client:
        r=client.get('/search?q=cafes')
        assert 'Showing worldwide results' in r.text and 'id="live"' not in r.text
        assert 'data-country="GH"' not in r.text
        assert {r['country'] for r in found['rows']}=={'GH','US','GB','FR','DE','IN'}


def test_geo_country_priority_explicit_override_and_worldwide_switch(tmp_path):
    from bs4 import BeautifulSoup
    db=DB(tmp_path/'geo.db')
    for cc in ['GH','KE','CN','NG','US']:
        catalog.ingest_places(db,cc,[{'id':cc,'name':cc+' Software company','category':'software','website':'https://'+cc.lower()+'.example'}])
    with TestClient(create_app(db,run_jobs=False)) as c:
        def results(url,cc):
            r=c.get(url,headers={'x-vercel-ip-country':cc});assert r.status_code==200
            soup=BeautifulSoup(r.text,'html.parser');return soup,[x.get_text() for x in soup.select('a.biz-name')]
        soup,names=results('/search?q=software','KE')
        assert names[0].startswith('KE') and len(names)==5
        assert soup.select_one('#live')['data-country']=='KE'
        assert 'approximate connection location' in soup.get_text()
        _,names=results('/search?q=software','CN');assert names[0].startswith('CN')
        soup,names=results('/search?q=software+in+Nigeria','KE');assert len(names)==1 and names[0].startswith('NG')
        assert soup.select_one('#sin option[selected]')['value']=='NG'
        _,names=results('/search?q=software&in=US','KE');assert len(names)==1 and names[0].startswith('US')
        soup,names=results('/search?q=software&in=world','KE')
        assert len(names)==5 and 'approximate connection location' not in soup.get_text()


def test_software_and_web_development_do_not_match_banks_colleges_or_estate_developers(tmp_path):
    db=DB(tmp_path/'intent.db')
    catalog.ingest_places(db,'NG',[
      {'id':'bank','name':'Digital Bank','category':'bank','website':'https://bank.example'},
      {'id':'finnish-bank','name':'Aito Saastopankki','category':'bank','website':'https://saasto.example'},
      {'id':'college','name':'Institute of Technology','category':'college university','website':'https://college.example'},
      {'id':'estate','name':'Digital Property Developers','category':'real estate service','website':'https://estate.example'},
      {'id':'software','name':'Modern Software Studio','category':'software development','website':'https://software.example'},
      {'id':'web','name':'Site Studio','category':'web design','website':'https://web.example'},
      {'id':'food','name':'Good Food Company','category':'food manufacturer','website':'https://food.example'},
      {'id':'diner','name':'Good Food Restaurant','category':'restaurant','website':'https://diner.example'}])
    assert {r['name'] for r in db.search_page('software development')['rows']}=={'Modern Software Studio'}
    web={r['name'] for r in db.search_page('web developers')['rows']}
    assert web=={'Modern Software Studio','Site Studio'}
    assert [r['name'] for r in db.search_page('food processing')['rows']]==['Good Food Company']

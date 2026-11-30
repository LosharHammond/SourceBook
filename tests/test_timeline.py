"""Company timelines (news, press releases, events) and the worldwide business news monitor, with canned responses."""
import asyncio
import json
import time

import httpx
import pytest
from starlette.testclient import TestClient

from sourcebook import catalog, timeline
from sourcebook.collect import news
from sourcebook.db import DB
from sourcebook.web import create_app

NOW = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(time.time() - 3600))
GDELT_COMPANY = {"articles": [
    {"url": "https://news.test/a", "title": "Zenvia Ghana raises $50 million to expand SME lending", "seendate": NOW, "domain": "news.test", "language": "English", "sourcecountry": "Ghana"},
    {"url": "https://news.test/b", "title": "Zenvia Ghana PLC appoints new managing director", "seendate": NOW, "domain": "news.test", "language": "English"},
    {"url": "https://news.test/c", "title": "Banks in Accra report record deposits", "seendate": NOW, "domain": "news.test"},          # doesn't name it
    {"url": "https://zenvia.test/press/x", "title": "Annual customer week kicks off", "seendate": NOW, "domain": "zenvia.test"},      # its own site
]}
HOME = '<html><head><link rel="alternate" type="application/rss+xml" href="/news/feed"><link rel="alternate" type="application/rss+xml" href="/comments/feed"></head></html>'
RSS = f"""<?xml version="1.0"?><rss version="2.0"><channel><title>Zenvia news</title>
<item><title>Zenvia hosts SME finance summit in Accra</title><link>https://zenvia.test/news/summit</link><pubDate>{time.strftime('%a, %d %b %Y %H:%M:%S +0000', time.gmtime(time.time() - 86400))}</pubDate></item>
<item><title>Statement on service maintenance</title><link>https://zenvia.test/news/maint</link><pubDate>{time.strftime('%a, %d %b %Y %H:%M:%S +0000', time.gmtime(time.time() - 2 * 86400))}</pubDate></item>
</channel></rss>"""
FIREHOSE = {"articles": [
    {"url": "https://wire.test/1", "title": "Zenvia Ghana signs partnership with PayLink", "seendate": NOW, "domain": "wire.test", "language": "French", "sourcecountry": "Ghana"},
    {"url": "https://wire.test/2", "title": "Orbit Robotics raises $20m Series A", "seendate": NOW, "domain": "wire.test", "language": "English", "sourcecountry": "United States"},
    {"url": "https://wire.test/3", "title": "Weather turns cold tonight", "seendate": NOW, "domain": "wire.test"},
]}


def handler(request: httpx.Request) -> httpx.Response:
    u = str(request.url)
    if "gdeltproject" in u:
        q = request.url.params.get("query", "")
        if q.startswith('"'):
            return httpx.Response(200, json=GDELT_COMPANY if "Zenvia" in q else {"articles": []})
        return httpx.Response(200, json=FIREHOSE if "partnership" in q or "raises" in q else {})
    if u.endswith("/robots.txt"):
        return httpx.Response(404)
    if u == "https://zenvia.test/" or u == "https://zenvia.test":
        return httpx.Response(200, text=HOME, headers={"content-type": "text/html"})
    if u.endswith("/news/feed"):
        return httpx.Response(200, text=RSS, headers={"content-type": "application/rss+xml"})
    if "wikidata" in u:
        return httpx.Response(200, json={"results": {"bindings": [{"inception": {"value": "1990-03-01T00:00:00Z"}}]}})
    return httpx.Response(404)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(news, "client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(news, "gdelt_throttle", news._Throttle(0))
    db = DB(tmp_path / "t.db")
    catalog.ingest_places(db, "GH", [
        {"id": "g1", "name": "Zenvia Ghana PLC", "category": "bank", "city": "Accra", "website": "https://zenvia.test/", "lat": 5.6, "lon": -0.2},
        {"id": "g2", "name": "Royal Pharmacy", "category": "pharmacy", "city": "Accra", "lat": 5.6, "lon": -0.2},
        {"id": "g3", "name": "Ridgeway Trust Bank PLC", "category": "bank", "city": "Accra", "website": "https://ridgeway.test/", "lat": 5.6, "lon": -0.2},
    ])
    with db.conn() as c:
        ids = {r["name"]: dict(r) for r in c.execute("SELECT * FROM entities")}
    with db.conn() as c:
        c.execute("INSERT INTO facts(entity,field,value,source_url,source_type,observed_at) VALUES(?,?,?,?,?,?)",
                  (ids["Zenvia Ghana PLC"]["id"], "name", "Zenvia Ghana PLC", "http://www.wikidata.org/entity/Q123", "wikidata", time.time()))
    return db, ids


def test_names_and_kinds():
    assert news.core_name("Zenvia Ghana PLC") == "Zenvia Ghana"
    assert news.is_generic("Royal Pharmacy Ltd") and not news.is_generic("Zenvia Ghana")
    assert news.gdelt_query("Royal Pharmacy", "") is None and news.gdelt_query("Royal Pharmacy", "Accra") == '"Royal Pharmacy" "Accra"'
    assert news.names_company("ZENVIA GHANA posts profit", "Zenvia Ghana PLC") and not news.names_company("Zenviaers unite", "Zenvia")
    assert news.classify("Acme acquires Beta for $2bn") == "acquisition"
    assert news.classify("Acme to cut 300 jobs") == "cutbacks"
    assert news.classify("Acme hosts annual investor conference") == "event"
    assert news.classify("A note to customers", from_company=True) == "press"


def test_company_timeline_refresh(setup):
    db, ids = setup
    eco = ids["Zenvia Ghana PLC"]
    r = asyncio.run(timeline.refresh(db, eco))
    titles = {e["title"]: e for e in db.events(eco["id"])}
    assert "Banks in Accra report record deposits" not in titles                     # headline doesn't name it
    assert titles["Zenvia Ghana raises $50 million to expand SME lending"]["kind"] == "funding"
    assert titles["Zenvia Ghana PLC appoints new managing director"]["kind"] == "leadership"
    assert titles["Zenvia hosts SME finance summit in Accra"]["source"] == "company_site"
    assert titles["Zenvia hosts SME finance summit in Accra"]["kind"] == "event"
    assert titles["Statement on service maintenance"]["kind"] == "press"
    assert any(e["kind"] == "founded" for e in titles.values())
    assert r["new"] == len(titles) and db.event_check(eco["id"])["feed"].endswith("/news/feed")
    again = asyncio.run(timeline.refresh(db, eco))
    assert again["new"] == 0                                                          # same links aren't stored twice
    # generic name without a town: no news search at all (avoids other companies' stories)
    assert asyncio.run(timeline.refresh(db, {**ids["Royal Pharmacy"], "city": ""}))["total"] == 0


def test_worldwide_monitor_files_stories_on_timelines(setup):
    db, ids = setup
    out = asyncio.run(timeline.monitor(db))
    assert out["stories"] == 2                                     # the weather story isn't business news
    st = db.stream()
    assert st["total"] == 2 and st["listed"] == 1
    eco_events = db.events(ids["Zenvia Ghana PLC"]["id"])
    assert any(e["title"] == "Zenvia Ghana signs partnership with PayLink" and e["kind"] == "partnership" for e in eco_events)
    assert db.events(ids["Ridgeway Trust Bank PLC"]["id"]) == []
    assert db.stream(listed_only=True)["rows"][0]["companies"][0]["name"] == "Zenvia Ghana PLC"


def test_pages(setup):
    db, ids = setup
    eco = ids["Zenvia Ghana PLC"]
    asyncio.run(timeline.refresh(db, eco))
    asyncio.run(timeline.monitor(db))
    c = TestClient(create_app(db, run_jobs=False))
    prof = c.get(f"/d/{eco['dataset']}/{eco['slug']}").text
    assert 'id="timeline"' in prof and "Zenvia Ghana raises $50 million" in prof and "Funding" in prof
    only = c.get(f"/d/{eco['dataset']}/{eco['slug']}/timeline?tl=event").text
    assert "summit" in only and "raises $50 million" not in only
    js = c.get(f"/d/{eco['dataset']}/{eco['slug']}/timeline?format=json").json()
    assert js["summary"]["total"] >= 6 and all("url" in e for e in js["events"])
    assert c.post(f"/d/{eco['dataset']}/{eco['slug']}/timeline/refresh").json()["fresh"] is True   # checked just now
    t = c.get("/trends").text
    assert "Most in the news" in t and "Zenvia Ghana PLC" in t
    assert c.get("/api/trends?in=GH&kind=funding").json()["by_kind"] == {"funding": 1}
    n = c.get("/news").text
    assert "Orbit Robotics raises $20m Series A" in n and "Zenvia Ghana PLC on Sourcebook" in n
    assert c.get("/news?listed=1").text.count("wire.test/2") == 0
    assert c.get("/api/news?kind=funding").json()["total"] == 1


def test_members_add_events(setup):
    db, ids = setup
    from tests.test_sourcebook import csrf_of, signup
    eco = ids["Zenvia Ghana PLC"]
    c = TestClient(create_app(db, run_jobs=False))
    path = f"/d/{eco['dataset']}/{eco['slug']}"
    assert c.post(path + "/timeline-add", data={}, follow_redirects=False).status_code in (302, 303)   # sign in first
    signup(c, "Ama", "ama@example.test")
    tok = csrf_of(c.get(path).text)
    bad = c.post(path + "/timeline-add", data={"csrf": tok, "url": "http://127.0.0.1/x", "title": "Opens a new branch", "date": "2026-11-01"})
    assert bad.status_code == 400
    r = c.post(path + "/timeline-add", data={"csrf": tok, "url": "https://paper.test/new-branch", "title": "Opens new branch in Kumasi",
                                              "date": "2026-11-01", "kind": ""}, follow_redirects=False)
    assert r.status_code == 303
    ev = [e for e in db.events(eco["id"]) if e["source"] == "member"][0]
    assert ev["kind"] == "expansion" and ev["added_by"]
    assert "added by a member" in c.get(path).text

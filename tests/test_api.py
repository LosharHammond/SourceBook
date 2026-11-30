"""Public API v1 and its documentation page."""
import time

from starlette.testclient import TestClient

from sourcebook import catalog
from sourcebook.db import DB
from sourcebook.web import create_app


def make(tmp_path):
    db = DB(tmp_path / "t.db")
    rows = [{"id": f"g{i}", "name": f"Kwame Pharmacy {i}" if i % 2 else f"Sunrise Bank {i}", "category": "pharmacy" if i % 2 else "bank",
             "city": "Accra", "website": f"https://s{i}.test", "phone": f"+233 20 000 {i:04d}", "lat": 5.6, "lon": -0.2} for i in range(60)]
    catalog.ingest_places(db, "GH", rows)
    catalog.ingest_places(db, "KE", [{"id": "k1", "name": "Nairobi Chemists", "category": "pharmacy", "city": "Nairobi", "lat": -1.3, "lon": 36.8}])
    with db.conn() as c:
        e = dict(c.execute("SELECT * FROM entities WHERE name='Sunrise Bank 0'").fetchone())
    db.add_events(e["id"], [{"kind": "funding", "title": "Sunrise Bank 0 raises $5m", "url": "https://n.test/1", "source": "gdelt", "happened_at": time.time() - 86400}])
    db.add_stream([{"title": "Sunrise Bank 0 raises $5m", "url": "https://n.test/1", "kind": "funding", "happened_at": time.time() - 600, "entities": [e["id"]]}])
    return db, e, TestClient(create_app(db, run_jobs=False))


def test_search_paging_and_shape(tmp_path):
    db, e, c = make(tmp_path)
    r = c.get("/api/v1/search?q=pharmacies&per_page=10")
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == "*"
    j = r.json()
    assert set(j) >= {"data", "meta", "links", "licence"}
    assert j["meta"]["total"] == 31 and j["meta"]["pages"] == 4 and len(j["data"]) == 10
    assert {x["country"] for x in j["meta"]["by_country"]} == {"GH", "KE"}
    b = j["data"][0]
    assert any(x["phone"] for x in j["data"])
    assert b["category"] == "pharmacy" and b["api_url"].startswith("http") and "location" in b
    nxt = c.get(j["links"]["next"].replace("http://testserver", "")).json()
    assert nxt["meta"]["page"] == 2 and nxt["data"][0]["name"] != b["name"]
    assert c.get("/api/v1/search?q=pharmacy&country=KE").json()["meta"]["total"] == 1


def test_business_timeline_and_lists(tmp_path):
    db, e, c = make(tmp_path)
    b = c.get(f"/api/v1/businesses/{e['dataset']}/{e['slug']}").json()["data"]
    assert b["name"] == "Sunrise Bank 0" and b["country"] == "GH" and b["contacts"]["phone"][0]["source"].startswith("https://")
    assert b["timeline"]["entries"] == 1 and b["timeline"]["latest"][0]["kind"] == "funding" and b["community"]["reviews"] == 0
    tl = c.get(f"/api/v1/businesses/{e['dataset']}/{e['slug']}/timeline?kind=funding").json()
    assert tl["data"][0]["headline"] == "Sunrise Bank 0 raises $5m" and tl["meta"]["total"] == 1
    ds = c.get("/api/v1/datasets?country=GH").json()
    assert ds["data"][0]["slug"] == "businesses-gh" and ds["data"][0]["count"] == 60
    page = c.get("/api/v1/datasets/businesses-gh/businesses?per_page=25&page=3").json()
    assert page["meta"]["total"] == 60 and len(page["data"]) == 10 and "next" not in page["links"] and "prev" in page["links"]
    cs = c.get("/api/v1/countries?with_data=1").json()["data"]
    assert {x["code"] for x in cs} == {"GH", "KE"}
    assert c.get("/api/v1/news?kind=funding").json()["data"][0]["businesses"][0]["name"] == "Sunrise Bank 0"
    t = c.get("/api/v1/trends?country=GH").json()["data"]
    assert t["events"] == 1 and t["most_in_the_news"][0]["name"] == "Sunrise Bank 0"
    assert c.get("/api/v1/stats").json()["data"]["businesses"] == 61
    assert c.get("/api/v1").json()["data"]["endpoints"]["search"].endswith("/api/v1/search?q=pharmacies&country=GH")
    spec = c.get("/api/openapi.json").json()
    assert spec["openapi"].startswith("3.1") and "/api/v1/search" in spec["paths"]


def test_errors_cors_and_limits(tmp_path, monkeypatch):
    db, e, c = make(tmp_path)
    for url, code, status in [("/api/v1/search", "missing_parameter", 400), ("/api/v1/search?q=x&country=ZZZ", "bad_parameter", 400),
                              ("/api/v1/search?q=x&per_page=1000", "bad_parameter", 400), ("/api/v1/search?q=x&page=abc", "bad_parameter", 400),
                              ("/api/v1/businesses/businesses-gh/nope", "not_found", 404), ("/api/v1/datasets/nope/businesses", "not_found", 404),
                              ("/api/v1/news?kind=zzz", "bad_parameter", 400)]:
        r = c.get(url)
        assert r.status_code == status and r.json()["error"]["code"] == code and r.headers["access-control-allow-origin"] == "*", url
    pre = c.options("/api/v1/search", headers={"Origin": "https://example.com", "Access-Control-Request-Method": "GET"})
    assert pre.status_code == 204 and pre.headers["access-control-allow-origin"] == "*"
    monkeypatch.setenv("SOURCEBOOK_API_PER_MINUTE", "3")
    c2 = TestClient(create_app(db, run_jobs=False))
    codes = [c2.get("/api/v1/stats").status_code for _ in range(5)]
    assert codes[:3] == [200, 200, 200] and codes[-1] == 429
    assert c2.get("/api/v1/stats").headers["retry-after"] == "60"


def test_docs_page(tmp_path):
    db, e, c = make(tmp_path)
    html = c.get("/api").text
    assert "Sourcebook API" in html and 'id="console"' in html and "/api/v1/search" in html
    assert f"/api/v1/businesses/{e['dataset']}/" in html              # examples use a real business
    assert c.get("/developers", follow_redirects=False).headers["location"] == "/api"
    assert 'href="/api"' in c.get("/").text
    assert c.get("/api/datasets").status_code == 200                   # the old address keeps working

"""Investment marketplace, hourly maintenance, and the speed work (precomputed counts, CDN caching)."""
import json
import re

from starlette.testclient import TestClient

from sourcebook import invest as iv
from sourcebook import maintain
from sourcebook.db import DB
from sourcebook.web import create_app

RAISE = {"company": "Zenvia Cold Chain", "headline": "Cold rooms for tomato farmers", "country": "GH", "city": "Tamale",
         "sector": "agri", "stage": "seed", "instrument": "equity", "amount_usd": "250k", "min_ticket_usd": "25k",
         "use_of_funds": "Two cold rooms and a truck.", "pitch": "We store harvests so farmers sell later at better prices.",
         "website": "zenvia.example", "founded": "2023", "team_size": "9", "confirm": "1"}
INVESTOR = {"name": "Ridgeway Angels", "kind": "syndicate", "headline": "Early agritech in West Africa", "based_in": "NG",
            "sectors": ["agri", "fintech"], "countries": ["GH", "NG"], "stages": ["preseed", "seed"], "instruments": ["equity"],
            "ticket_min_usd": "10k", "ticket_max_usd": "100k", "thesis": "Founders close to farmers.", "confirm": "1"}


def csrf_of(page: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


def signup(c: TestClient, email: str, name: str) -> str:
    c.cookies.clear()
    tok = csrf_of(c.get("/signup").text)
    assert c.post("/signup", data={"csrf": tok, "name": name, "email": email, "password": "long test password"},
                  follow_redirects=False).status_code == 303
    return csrf_of(c.get("/invest/raise/new").text)


def test_money_parsing_and_scoring():
    assert iv.money("250k", "x") == 250000 and iv.money("$1,500,000", "x") == 1.5e6 and iv.money("1.5m", "x") == 1.5e6
    assert iv.money("", "x", required=False) is None
    for bad in ("lots", "-5", "0"):
        try:
            iv.money(bad, "x")
            raise AssertionError(bad)
        except iv.Invalid:
            pass
    assert iv.fmt_usd(250000) == "$250k" and iv.fmt_usd(1.5e6) == "$1.5m"
    r = {"sector": "agri", "country": "GH", "stage": "seed", "instrument": "equity", "amount_usd": 250000, "min_ticket_usd": 25000}
    inv = {"sectors": ["agri"], "countries": ["GH"], "stages": ["seed"], "instruments": ["equity"], "ticket_min_usd": 10000, "ticket_max_usd": 100000}
    s, why = iv.score(r, inv)
    assert s == 100 and "Right stage" in why and "Cheque size fits" in why
    assert iv.score({**r, "country": "KE"}, inv)[0] == 0                   # outside the investor's countries
    anyone = {"sectors": [], "countries": [], "stages": [], "instruments": [], "ticket_min_usd": None, "ticket_max_usd": None}
    assert iv.score(r, anyone)[0] > 0                                      # "any" mandates still match


def test_marketplace_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCEBOOK_OFFLINE", "1")
    db = DB(tmp_path / "invest.db")
    with TestClient(create_app(db, run_jobs=False)) as c:
        hub = c.get("/invest")
        assert hub.status_code == 200 and "List a business for investment" in hub.text and "not an offer" in hub.text
        assert c.get("/invest/raise/new", follow_redirects=False).status_code == 303          # sign-in first

        tok = signup(c, "founder@example.test", "Ama Founder")
        bad = c.post("/invest/raise/new", data={**RAISE, "csrf": tok, "amount_usd": "lots"})
        assert bad.status_code == 400 and "US dollars" in bad.text
        assert c.post("/invest/raise/new", data={**RAISE, "csrf": tok, "confirm": ""}).status_code == 400
        assert c.post("/invest/raise/new", data={**RAISE}, follow_redirects=False).status_code == 400   # no CSRF token
        r = c.post("/invest/raise/new", data={**RAISE, "csrf": tok}, follow_redirects=False)
        assert r.status_code == 303
        rid = int(re.search(r"/invest/raise/(\d+)", r.headers["location"]).group(1))
        page = c.get(f"/invest/raise/{rid}").text
        assert "Zenvia Cold Chain" in page and "$250k" in page and "Investors who fit" in page

        tok = signup(c, "angel@example.test", "Kofi Angel")
        r = c.post("/invest/investor/new", data={**INVESTOR, "csrf": tok}, follow_redirects=False)
        assert r.status_code == 303
        iid = int(re.search(r"/invest/investor/(\d+)", r.headers["location"]).group(1))
        mine = c.get(f"/invest/investor/{iid}").text
        assert "Businesses that fit" in mine and "Zenvia Cold Chain" in mine        # matched automatically

        # the investor asks for an introduction; emails stay private until it's accepted
        assert c.post("/invest/intro", data={"csrf": tok, "raise_id": rid, "investor_id": iid, "message": "Keen to learn more."},
                      follow_redirects=False).status_code == 303
        again = c.post("/invest/intro", data={"csrf": tok, "raise_id": rid, "investor_id": iid, "message": "Hello again"})
        assert "already connected" in again.text
        assert "founder@example.test" not in c.get("/invest/inbox").text

        tok = signup(c, "founder2@example.test", "Someone Else")
        assert "Kofi" not in c.get("/invest/inbox").text
        c.cookies.clear()
        tok = csrf_of(c.get("/signin").text)
        c.post("/signin", data={"csrf": tok, "email": "founder@example.test", "password": "long test password"})
        tok = csrf_of(c.get("/invest/raise/new").text)
        box = c.get("/invest/inbox").text
        assert "Ridgeway Angels" in box and "Keen to learn more." in box and "angel@example.test" not in box
        xid = int(re.search(r"/invest/intro/(\d+)/accept", box).group(1))
        assert c.post(f"/invest/intro/{xid}/accept", data={"csrf": tok}, follow_redirects=False).status_code == 303
        assert "angel@example.test" in c.get("/invest/inbox").text

        # owners close their listing; others can't
        assert c.post(f"/invest/raise/{rid}/status", data={"csrf": tok, "status": "closed"}, follow_redirects=False).status_code == 303
        c.cookies.clear()
        assert c.get(f"/invest/raise/{rid}").status_code == 404

        api = c.get("/api/v1/invest/investors?sector=agri").json()
        assert api["meta"]["total"] == 1 and api["data"][0]["name"] == "Ridgeway Angels" and "user_id" not in api["data"][0]
        assert c.get("/api/v1/invest/raises").json()["meta"]["total"] == 0
        assert c.get("/api/v1/invest/nope").status_code == 404


def test_reports_take_a_listing_down(tmp_path):
    db = DB(tmp_path / "reports.db")
    users = [db.create_user(f"u{i}@example.test", f"U{i}", "pw-hash") for i in range(4)]
    from sourcebook.pages import countries
    rid = iv.save_raise(db, users[0], _Form(RAISE), dict(countries()))
    for u in users[1:]:
        iv.report(db, u, "raise", rid, "looks like a scam")
        iv.report(db, u, "raise", rid, "twice")                          # one report per member
    r = iv.get_raise(db, rid)
    assert r["reports"] == 3 and r["status"] == "review"
    assert not iv.set_status(db, "raise", rid, "open", {"id": users[0], "role": "member"})   # owner can't undo moderation


def test_maintenance_prunes_and_precomputes(tmp_path):
    import time
    db = DB(tmp_path / "m.db")
    db.create_dataset("businesses-gh", "Businesses in Ghana", "", "GH", {}, None, "published")
    for n in range(3):
        db.upsert_entity("businesses-gh", f"Fixture Shop {n}")
    db.add_stream([{"url": "https://news.example/old", "title": "Old story", "kind": "deal", "happened_at": time.time() - 10 * 86400},
                   {"url": "https://news.example/new", "title": "New story", "kind": "deal", "happened_at": time.time()}])
    out = maintain.run(db, log=lambda *a, **k: None)
    assert out["tables"] and json.loads(db.meta("storage_report"))["database_mb"] >= 0
    with db.conn() as c:
        assert [r[0] for r in c.execute("SELECT url FROM news_stream").fetchall()] == ["https://news.example/new"]
    stats = json.loads(db.meta("home_stats"))
    assert stats["total"] == 3 and stats["datasets"][0]["n"] == 3
    assert db.entity_count() == 3 and {d["slug"]: d["n"] for d in db.datasets()}["businesses-gh"] == 3


def test_public_pages_are_cdn_cacheable_but_private_ones_are_not(tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCEBOOK_OFFLINE", "1")
    db = DB(tmp_path / "cache.db")
    with TestClient(create_app(db, run_jobs=False)) as c:
        home = c.get("/")
        assert "s-maxage" in home.headers["cache-control"] and "set-cookie" not in home.headers
        assert "s-maxage" in c.get("/invest").headers["cache-control"]
        assert "max-age=86400" in c.get("/static/style.css").headers["cache-control"]
        assert "no-store" in c.get("/signin").headers["cache-control"]       # has a form, sets a session
        c.cookies.clear()
        page = c.get("/invest/raise/new?x=1", follow_redirects=False)
        assert page.status_code == 303
        tok = c.get("/csrf").json()["csrf"]                                   # shared pages fetch a token when a form is sent
        assert tok and "no-store" in c.get("/csrf").headers["cache-control"]
        signup(c, "m@example.test", "Member")
        assert "no-store" in c.get("/").headers["cache-control"]              # signed in: never shared


class _Form(dict):
    def getlist(self, k):
        v = self.get(k)
        return v if isinstance(v, list) else ([] if v is None else [v])

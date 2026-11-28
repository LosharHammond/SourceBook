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
        {'primary': 'x', 'hierarchy': ['health', 'pharmacy'], 'alternates': ['x']} AS taxonomy,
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

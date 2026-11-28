"""Worldwide businesses from Overture Maps Places (about 70 million places; CC0, CDLA-Permissive-2.0 and Apache-2.0 sources,
no OpenStreetMap data). Read with DuckDB straight from Overture's public bucket, no account or key needed.

Two steps, so the big download happens rarely:
  1. build_pool(): one pass over the release keeps the best-documented places of every country (website or phone, highest
     confidence first, stable order) in a small local Parquet file — the "pool".
  2. take(): reads the next slice of each country from the pool. The import cursor lives in the database, so every run adds
     businesses Sourcebook doesn't have yet.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any, Iterator

FALLBACK_RELEASE = "2026-11-18.0"
BUCKET = "s3://overturemaps-us-west-2/release/{release}/theme=places/type=place/*"
LICENCE = "Overture Maps Foundation, Places (CC0-1.0 / CDLA-Permissive-2.0 / Apache-2.0 by source)"


def latest_release() -> str:
    if os.environ.get("OVERTURE_RELEASE"):
        return os.environ["OVERTURE_RELEASE"]
    try:
        import httpx
        r = httpx.get("https://labs.overturemaps.org/data/releases.json", timeout=20)
        r.raise_for_status()
        return str(r.json()["latest"])
    except Exception:  # noqa: BLE001 - offline or moved: the pinned release still works
        return FALLBACK_RELEASE


def _connect(source: str):
    import duckdb
    con = duckdb.connect()
    con.execute("SET preserve_insertion_order=false")
    if source.startswith("s3://"):
        con.execute("INSTALL httpfs; LOAD httpfs; SET s3_region='us-west-2'")
    return con


def _columns(con, source: str) -> set[str]:
    return {r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{source}', hive_partitioning=1)").fetchall()}


def _select(cols: set[str]) -> str:
    """The SELECT list, tolerant of schema versions (basic_category/taxonomy since 2026-09, categories before)."""
    if "basic_category" in cols:
        cat = "COALESCE(taxonomy.primary,basic_category)" if "taxonomy" in cols else "basic_category"
        alts = "list_distinct(list_concat(taxonomy.hierarchy,taxonomy.alternates,[basic_category]))" if "taxonomy" in cols else "NULL"
    else:
        cat = "categories.primary"
        alts = "categories.alternate" if "categories" in cols else "NULL"
    status = "operating_status" if "operating_status" in cols else "NULL"
    return f"""id, names.primary AS name, {cat} AS category, {alts} AS alternates,
        upper(addresses[1].country) AS cc, addresses[1].locality AS city, addresses[1].region AS region,
        addresses[1].freeform AS street, addresses[1].postcode AS postcode,
        websites[1] AS website, phones[1] AS phone, emails[1] AS email, socials[1] AS social,
        confidence, bbox.xmin AS lon, bbox.ymin AS lat, {status} AS status"""


def build_pool(out: Path, per_country: int = 4000, source: str | None = None, log=print, per_sector: int | None = None) -> dict[str, Any]:
    """One pass over Overture places: up to per_country best-documented open places for each country, in a stable order."""
    release = latest_release() if source is None else "local"
    source = source or BUCKET.format(release=release)
    con = _connect(source)
    cols = _columns(con, source)
    log(f"Overture: reading {source}", flush=True)
    if per_sector:
        from ..coverage import sector_sql
        sector=sector_sql("COALESCE(category,'')")
        partition='cc,sector'
        selected=f"SELECT p.*, {sector} AS sector, '{release}' AS source_release FROM p"
        limit=max(1,int(per_sector))
    else:
        partition='cc'; selected='SELECT * FROM p'; limit=int(per_country)
    sql = f"""
      COPY (
        WITH p AS (
          SELECT {_select(cols)} FROM read_parquet('{source}', hive_partitioning=1)
          WHERE names.primary IS NOT NULL AND addresses[1].country IS NOT NULL AND confidence >= 0.6
            AND (websites IS NOT NULL OR phones IS NOT NULL OR emails IS NOT NULL)
        )
        , tagged AS ({selected})
        SELECT * FROM tagged WHERE status IS NULL OR status = 'open'
        QUALIFY row_number() OVER (PARTITION BY {partition} ORDER BY
           (website IS NOT NULL)::INT + (phone IS NOT NULL)::INT + (email IS NOT NULL)::INT DESC, confidence DESC, hash(id)) <= {limit}
        ORDER BY cc, {('sector,' if per_sector else '')} id
      ) TO '{out}' (FORMAT parquet, COMPRESSION zstd)"""
    out.parent.mkdir(parents=True, exist_ok=True)
    con.execute(sql)
    stats = con.execute(f"SELECT count(*), count(DISTINCT cc) FROM read_parquet('{out}')").fetchone()
    meta = {"release": release, "rows": int(stats[0]), "countries": int(stats[1]), "version":3 if per_sector else 1, "per_sector":per_sector}
    out.with_suffix(".json").write_text(json.dumps(meta))
    log(f"Overture pool: {meta['rows']:,} places in {meta['countries']} countries", flush=True)
    return meta


def pool_counts(pool: Path) -> dict[str, int]:
    con = _connect(str(pool))
    return {cc: int(n) for cc, n in con.execute(f"SELECT cc, count(*) FROM read_parquet('{pool}') GROUP BY cc").fetchall()}


def quotas(available: dict[str, int], done: dict[str, int], target: int) -> dict[str, int]:
    """Share target between countries: every country gets some, bigger ones more (square-root weighting), never more than is left."""
    left = {cc: max(0, n - done.get(cc, 0)) for cc, n in available.items()}
    left = {cc: n for cc, n in left.items() if n}
    out: dict[str, int] = {cc: 0 for cc in left}
    remaining = target
    while remaining > 0 and left:
        weights = {cc: math.sqrt(n) for cc, n in left.items()}
        total = sum(weights.values())
        handed = 0
        for cc in sorted(left, key=lambda c: -weights[c]):
            share = max(1, int(remaining * weights[cc] / total))
            share = min(share, left[cc], remaining - handed)
            if share <= 0:
                continue
            out[cc] += share
            left[cc] -= share
            handed += share
            if handed >= remaining:
                break
        left = {cc: n for cc, n in left.items() if n}
        remaining -= handed
        if handed == 0:
            break
    return {cc: n for cc, n in out.items() if n}


def take(pool: Path, cc: str, start: int, count: int) -> Iterator[dict[str, Any]]:
    """Rows start..start+count-1 (0-based) of one country, in the pool's stable order."""
    con = _connect(str(pool))
    cur = con.execute(f"""SELECT * FROM (SELECT *, row_number() OVER (ORDER BY
            (website IS NOT NULL)::INT + (phone IS NOT NULL)::INT + (email IS NOT NULL)::INT DESC, confidence DESC, hash(id)) AS rn
            FROM read_parquet('{pool}') WHERE cc = ?) WHERE rn > ? AND rn <= ? ORDER BY rn""", [cc, start, start + count])
    names = [d[0] for d in cur.description]
    for row in cur.fetchall():
        yield dict(zip(names, row))


def label(category: str | None) -> str:
    return (category or "").replace("_", " ").strip()


def pool_metadata(pool: Path) -> dict:
    path=pool.with_suffix('.json')
    return json.loads(path.read_text()) if path.exists() else {}


def sector_counts(pool: Path) -> dict:
    with _connect(str(pool)) as con:
        return {(cc,sector):int(n) for cc,sector,n in con.execute(f"SELECT cc,sector,COUNT(*) FROM read_parquet('{pool}') GROUP BY cc,sector").fetchall()}


def take_sector(pool: Path,cc: str,sector: str,start: int,count: int):
    with _connect(str(pool)) as con:
        cur=con.execute(f"SELECT * FROM read_parquet('{pool}') WHERE cc=? AND sector=? ORDER BY (website IS NOT NULL)::INT + (phone IS NOT NULL)::INT + (email IS NOT NULL)::INT DESC,confidence DESC,hash(id) LIMIT ? OFFSET ?",[cc,sector,count,start])
        names=[d[0] for d in cur.description]
        return [dict(zip(names,row)) for row in cur.fetchall()]

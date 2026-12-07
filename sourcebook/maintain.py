"""Keeps the database small and the busy pages fast.

Run hourly by the crawler (python -m sourcebook maintain):
  * prunes data that only needs to be kept for a short time (news stream, old searches, finished job logs),
  * gives the space back to the database (VACUUM, and VACUUM FULL on the small, prunable tables),
  * recounts each page's businesses and precomputes the home page figures, so visitors never wait for a count,
  * records how much space each table uses, shown on /coverage.
"""
from __future__ import annotations

import json
import time
from typing import Any

from .db import DB

NEWS_KEEP_DAYS = 3
NEWS_MAX_ROWS = 30000
SEARCH_KEEP_DAYS = 120
JOB_KEEP_DAYS = 14
SHRINK = ("news_stream", "jobs", "searches", "event_checks")


def storage_report(db: DB) -> dict[str, Any]:
    """Size of every table (data + indexes) and of the whole database."""
    if db.pg:
        with db.conn() as c:
            rows = c.execute("""SELECT c.relname, pg_total_relation_size(c.oid), pg_relation_size(c.oid), c.reltuples
                                FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                                WHERE c.relkind='r' AND n.nspname=current_schema() ORDER BY 2 DESC""").fetchall()
            total = int(c.execute("SELECT pg_database_size(current_database())").fetchone()[0])
        tables = [{"table": r[0], "mb": round(int(r[1]) / 1024 ** 2, 1), "data_mb": round(int(r[2]) / 1024 ** 2, 1),
                   "rows": max(0, int(r[3] or 0))} for r in rows]
    else:
        from pathlib import Path
        with db.conn() as c:
            names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            tables = [{"table": n, "mb": None, "data_mb": None, "rows": int(c.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0])}
                      for n in names]
        total = Path(db.path).stat().st_size
    return {"at": time.time(), "database_mb": round(total / 1024 ** 2, 1), "tables": tables}


def prune(db: DB) -> dict[str, int]:
    now, out = time.time(), {}
    with db.conn() as c:
        out["news_stream"] = c.execute("DELETE FROM news_stream WHERE happened_at < ?", (now - NEWS_KEEP_DAYS * 86400,)).rowcount
        row = c.execute("SELECT happened_at FROM news_stream ORDER BY happened_at DESC LIMIT 1 OFFSET ?", (NEWS_MAX_ROWS,)).fetchone()
        if row:
            out["news_stream"] += c.execute("DELETE FROM news_stream WHERE happened_at <= ?", (row[0],)).rowcount
        out["searches"] = c.execute("DELETE FROM searches WHERE created_at < ?", (now - SEARCH_KEEP_DAYS * 86400,)).rowcount
        # finished jobs keep their outcome but not their full log
        out["job_logs"] = c.execute("UPDATE jobs SET log='' WHERE status IN ('done','failed','cancelled') AND finished_at < ? AND log<>''",
                                    (now - 2 * 86400,)).rowcount
        out["jobs"] = c.execute("DELETE FROM jobs WHERE status IN ('done','failed','cancelled') AND finished_at < ?",
                                (now - JOB_KEEP_DAYS * 86400,)).rowcount
    return out


def vacuum(db: DB, full: tuple[str, ...] = SHRINK) -> None:
    """VACUUM can't run inside a transaction, so it uses its own autocommit connection."""
    if not db.pg:
        import sqlite3
        con = sqlite3.connect(db.path, isolation_level=None)
        try:
            con.execute("VACUUM")
        finally:
            con.close()
        return
    import psycopg
    with psycopg.connect(db.url, autocommit=True, prepare_threshold=None, connect_timeout=10) as con:
        con.execute(f'SET search_path TO "{db._schema}", public')
        con.execute("SET statement_timeout = '600s'")
        for t in full:                     # small tables: rewrite them so freed space goes back to the database
            try:
                con.execute(f'VACUUM (FULL, ANALYZE) "{t}"')
            except psycopg.Error as exc:
                print(f"VACUUM FULL {t} skipped: {type(exc).__name__}", flush=True)
        try:
            con.execute("VACUUM (ANALYZE)")  # everything else: mark dead rows reusable, refresh planner statistics
        except psycopg.Error as exc:
            print(f"VACUUM skipped: {type(exc).__name__}", flush=True)


def home_stats(db: DB) -> dict[str, Any]:
    """Everything the home page shows, computed once here instead of on every visit."""
    from .pages import countries
    names = dict(countries())
    sets = db.home_directory()
    by_country: dict[str, dict[str, Any]] = {}
    for d in sets:
        if not d["country"] or not d["n"]:
            continue
        cur = by_country.setdefault(d["country"], {"title": names.get(d["country"], d["country"]), "n": 0, "slug": d["slug"], "best": 0})
        cur["n"] += d["n"]
        if d["slug"].startswith("businesses-") or d["n"] > cur["best"] and not cur["slug"].startswith("businesses-"):
            cur["slug"], cur["best"] = d["slug"], d["n"]
    recent = sorted((d for d in sets if d["status"] == "discovered"), key=lambda d: d["built_at"] or 0, reverse=True)[:8]
    stats = {"at": time.time(), "day": int(time.time() // 86400) * 86400,
             "datasets": sorted(by_country.values(), key=lambda d: d["title"]),
             "recent": [{k: d[k] for k in ("slug", "title", "country", "status", "built_at", "n")} for d in recent],
             "total": sum(int(d["n"]) for d in sets), "today": sum(int(d["today"]) for d in sets)}
    db.set_meta("home_stats", json.dumps(stats, separators=(",", ":")))
    return stats


def run(db: DB, do_vacuum: bool = True, log=print) -> dict[str, Any]:
    before = storage_report(db)
    pruned = prune(db)
    if do_vacuum:
        vacuum(db)
    db.recount()
    home_stats(db)
    after = storage_report(db)
    after["before_mb"] = before["database_mb"]
    after["pruned"] = pruned
    db.set_meta("storage_report", json.dumps(after, separators=(",", ":")))
    log(json.dumps({"before_mb": before["database_mb"], "after_mb": after["database_mb"], "pruned": pruned,
                    "largest": after["tables"][:6]}), flush=True)
    return after

"""python -m sourcebook  serve | build <definition.json> | demo | refresh-all | make-admin <email> | crawl [--minutes N]"""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path

from .build import build, load_demo
from .db import DB

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DEF = ROOT / "datasets" / "food-packaging-ghana.json"


def main() -> None:
    p = argparse.ArgumentParser(prog="sourcebook", description="Public, source-linked data pages.")
    p.add_argument("--db", help="database file (default: $SOURCEBOOK_DB or sourcebook.db)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the website")
    s.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    s.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8100")))
    s.add_argument("--build-if-empty", action="store_true", help="start a build in the background when there are no data pages yet")
    b = sub.add_parser("build", help="collect and publish a data page")
    b.add_argument("definition", nargs="?", default=str(DEFAULT_DEF))
    b.add_argument("--no-websites", action="store_true", help="skip reading business websites (OpenStreetMap + list only)")
    b.add_argument("--delay", type=float, default=2.0, help="seconds between page requests on one website")
    d = sub.add_parser("demo", help="load clearly-labelled fictional sample data to preview the design")
    d.add_argument("definition", nargs="?", default=str(DEFAULT_DEF))
    sub.add_parser("refresh-all", help="rebuild every definition in datasets/")
    cr = sub.add_parser("crawl", help="one scheduled crawler run (for GitHub Actions or cron): queue this hour's work and run it")
    cr.add_argument("--minutes", type=float, default=float(os.environ.get("SOURCEBOOK_CRAWL_MINUTES", "50")))
    cr.add_argument("--workers", type=int, default=int(os.environ.get("SOURCEBOOK_WORKERS", "3")))
    cat = sub.add_parser("catalog", help="import real CC0 registered businesses across countries")
    cat.add_argument("--target", type=int, default=1000)
    cat.add_argument("--minutes", type=float, default=30)
    cat.add_argument("--daily", action="store_true", help="subtract businesses already added today from target")
    cat.add_argument("--bootstrap", action="store_true", help="only add the deficit below the initial target")
    pl = sub.add_parser("places", help="add worldwide businesses from Overture Maps Places (needs: pip install duckdb)")
    pl.add_argument("--target", type=int, default=1000, help="how many new businesses to add")
    pl.add_argument("--coverage", action="store_true", help="fill missing country/sector coverage before growing already well-covered sectors")
    pl.add_argument("--requested-only", action="store_true", help="fill only countries and sectors searched in the last seven days")
    pl.add_argument("--prepare-only", action="store_true", help="prepare and cache the balanced source pool without importing")
    pl.add_argument("--per-sector", type=int, default=100, help="coverage target per country and sector")
    pl.add_argument("--max-db-mb", type=int, default=420, help="stop coverage imports before the database storage limit")
    pl.add_argument("--bootstrap", action="store_true", help="only add what is missing below --target businesses in total")
    pl.add_argument("--daily", action="store_true", help="only add what is missing below --target new businesses today")
    pl.add_argument("--pool", default=os.environ.get("OVERTURE_POOL", ".cache/overture-pool.parquet"))
    pl.add_argument("--per-country", type=int, default=4000, help="places kept per country in the local pool")
    pl.add_argument("--source", help="read this Parquet instead of Overture's bucket (tests)")
    pl.add_argument("--minutes", type=float, default=30)
    nw = sub.add_parser("news", help="update company timelines: news, press releases, events (GDELT, company feeds, Wikidata)")
    nw.add_argument("--minutes", type=float, default=40)
    nw.add_argument("--limit", type=int, default=2000, help="most companies to check in this run")
    nw.add_argument("--workers", type=int, default=4)
    nw.add_argument("--monitor", action="store_true", help="first collect all business news worldwide from the last 75 minutes")
    mt = sub.add_parser("maintain", help="prune short-lived data, reclaim space, precompute page counts and home figures")
    mt.add_argument("--no-vacuum", action="store_true")
    ma = sub.add_parser("make-admin", help="give an existing account admin rights")
    ma.add_argument("email")
    a = p.parse_args()
    db = DB(a.db)
    if a.cmd == "serve":
        import uvicorn
        from .web import create_app
        if a.build_if_empty and not db.datasets():
            import threading
            threading.Thread(target=lambda: asyncio.run(build(DEFAULT_DEF, db)), daemon=True).start()
            print("No data pages yet: building the first one in the background.")
        print(f"Sourcebook running at http://{a.host}:{a.port}")
        uvicorn.run(create_app(db), host=a.host, port=a.port, log_level="warning")
    elif a.cmd == "build":
        asyncio.run(build(Path(a.definition), db, websites=not a.no_websites, delay=a.delay))
    elif a.cmd == "demo":
        load_demo(db, Path(a.definition))
        print("Sample data loaded. Run:  python -m sourcebook serve")
    elif a.cmd == "crawl":
        from .jobs import Runner
        result = asyncio.run(Runner(db, workers=a.workers).run_for(a.minutes * 60, refill=True))
        print(f"Crawler run: {result['jobs_run']} jobs run, {result['queued']} queued this hour, "
              f"{result['requeued']} picked up again, {result['still_queued']} still waiting. "
              f"{db.entity_count()} businesses in total.")
    elif a.cmd == "catalog":
        from .catalog import grow, load_curated
        load_curated(db)
        from .discover import today_start
        target = a.target - (db.entity_count() if a.bootstrap else db.new_entities_since(today_start()) if a.daily else 0)
        print(asyncio.run(grow(db, max(0,target), seconds=a.minutes*60)))
    elif a.cmd == "places":
        import time as _t
        from .catalog import grow_places
        from .collect.overture import build_pool
        from .discover import today_start
        pool = Path(a.pool)
        if a.coverage:
            from .coverage import grow as grow_coverage,counts,publish_report
            meta=__import__('sourcebook.collect.overture',fromlist=['pool_metadata']).pool_metadata(pool)
            if not pool.exists() or meta.get('version')!=3 or int(meta.get('per_sector') or 0)<a.per_sector or _t.time()-pool.stat().st_mtime>35*86400:
                publish_report(db,counts(db),{},'preparing',a.per_sector,reason='preparing_source',max_db_mb=a.max_db_mb)
                build_pool(pool,source=a.source,per_sector=a.per_sector)
            if a.prepare_only:
                print("Balanced source pool ready.")
                return
            from .catalog import load_curated
            load_curated(db)
            result=grow_coverage(db,pool,target=a.target,per_sector=a.per_sector,seconds=a.minutes*60,max_db_mb=a.max_db_mb,requested_only=a.requested_only)
            print({k:result[k] for k in ('new','reason','database_mb')})
            return
        target = a.target - (db.entity_count() if a.bootstrap else db.new_entities_since(today_start()) if a.daily else 0)
        if target <= 0:
            print("Target already reached; nothing to add.")
            return
        if not pool.exists() or _t.time() - pool.stat().st_mtime > 35 * 86400:
            build_pool(pool, per_country=a.per_country, source=a.source)
        print(grow_places(db, pool, target, seconds=a.minutes * 60,max_db_mb=a.max_db_mb))
    elif a.cmd == "news":
        import asyncio as _asyncio
        from .timeline import run as _news_run, monitor as _monitor
        if a.monitor:
            print(_asyncio.run(_monitor(db)))
        print(_asyncio.run(_news_run(db, minutes=a.minutes, limit=a.limit, workers=a.workers)))
    elif a.cmd == "maintain":
        from .maintain import run as _maintain
        _maintain(db, do_vacuum=not a.no_vacuum)
    elif a.cmd == "make-admin":
        user = db.user(email=a.email)
        if not user:
            raise SystemExit(f"No account with the email {a.email}. Sign up on the website first.")
        db.update_user(user["id"], role="admin")
        print(f"{a.email} is now an admin.")
    elif a.cmd == "refresh-all":
        for f in sorted((ROOT / "datasets").glob("*.json")):
            print(f"== {f.name}")
            asyncio.run(build(f, db))


if __name__ == "__main__":
    main()

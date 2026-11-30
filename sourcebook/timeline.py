"""Keeps each company's timeline up to date: news coverage (GDELT), its own press feed, key dates (Wikidata).
Used by the hourly news workflow (`python -m sourcebook news`) and when someone opens a profile that hasn't been checked lately."""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from .collect import news
from .db import DB

FEED_RECHECK = 30 * 86400        # look for a company's own feed again after a month


def _domain(website: str) -> str:
    if not website:
        return ""
    host = urlparse(website if "://" in website else "https://" + website).hostname or ""
    return host.removeprefix("www.")


async def refresh(db: DB, e: dict[str, Any], client: httpx.AsyncClient | None = None, gdelt_on: bool = True) -> dict[str, Any]:
    """Check one company now. Returns {"new": n, "errors": [...]}; never raises for a source that is down."""
    own = client is None
    client = client or news.client()
    found: list[dict[str, Any]] = []
    errors: list[str] = []
    check = db.event_check(e["id"]) or {}
    website = e.get("website") or ""
    if not website and e.get("extra"):
        try:
            website = json.loads(e["extra"]).get("website", "")
        except ValueError:
            pass
    try:
        if gdelt_on:
            try:
                found += await news.gdelt(client, e["name"], e.get("city") or "", _domain(website))
            except httpx.HTTPError as exc:
                errors.append(f"news index: {exc}"[:150])
        feed, feed_checked = check.get("feed") or "", False
        if website and (feed or not check.get("feed_checked_at") or time.time() - (check.get("feed_checked_at") or 0) > FEED_RECHECK):
            try:
                feed, items = await news.company_feed(client, website, e["name"], known_feed=feed)
                found += items
                feed_checked = True
            except httpx.HTTPError as exc:
                errors.append(f"company website: {exc}"[:150])
        if not check:
            qid = db.wikidata_id(e["id"])
            if qid:
                try:
                    found += await news.wikidata_dates(client, qid)
                except (httpx.HTTPError, ValueError):
                    pass
    finally:
        if own:
            await client.aclose()
    new = db.add_events(e["id"], found)
    total = db.event_summary(e["id"])["total"]
    db.mark_event_check(e["id"], total, feed=feed if feed_checked else None, error="; ".join(errors), feed_checked=feed_checked)
    return {"new": new, "total": total, "errors": errors}


async def run(db: DB, minutes: float = 40, limit: int = 2000, workers: int = 4, log=print) -> dict[str, int]:
    """Check as many companies as fit in the time: new ones first, then the longest unchecked."""
    end = time.time() + minutes * 60
    queue: asyncio.Queue = asyncio.Queue()
    for row in db.timeline_candidates(limit):
        queue.put_nowait(row)
    stats = {"checked": 0, "new": 0, "with_news": 0}

    async def worker(client: httpx.AsyncClient) -> None:
        while time.time() < end:
            try:
                row = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            try:
                r = await asyncio.wait_for(refresh(db, row, client), timeout=90)
            except Exception as exc:  # noqa: BLE001 - one bad company must not stop the run
                db.mark_event_check(row["id"], 0, error=str(exc)[:200])
                continue
            stats["checked"] += 1
            stats["new"] += r["new"]
            stats["with_news"] += 1 if r["total"] else 0
            if stats["checked"] % 50 == 0:
                log(f"  {stats['checked']} companies checked, {stats['new']} new timeline entries", flush=True)

    async with news.client() as client:
        await asyncio.gather(*(worker(client) for _ in range(workers)))
    db.set_meta("news_last_run", json.dumps({"at": time.time(), **stats}))
    log(f"News: {stats['checked']} companies checked, {stats['new']} new entries, {stats['with_news']} with a timeline", flush=True)
    return stats


async def monitor(db: DB, minutes: int = 75, log=print) -> dict[str, int]:
    """All business news worldwide from the last `minutes`: kept on the News page for a week, and filed permanently on
    the timeline of every listed company a headline names."""
    async with news.client() as client:
        stories = await news.firehose(client, minutes=minutes, log=log)
    index = news.NameIndex(db.name_rows())
    filed = 0
    for st in stories:
        st["entities"] = index.match(st["title"])
        for ent in st["entities"]:
            filed += db.add_events(ent, [st])
    added = db.add_stream(stories)
    db.set_meta("news_monitor_last", json.dumps({"at": time.time(), "stories": len(stories), "new": added, "filed": filed}))
    log(f"News monitor: {len(stories)} business stories in the last {minutes} min, {added} new, {filed} filed on company timelines", flush=True)
    return {"stories": len(stories), "new": added, "filed": filed}

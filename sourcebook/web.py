"""Sourcebook web application.

Public site  /, /search, /d/<page>, /d/<page>/<business>, CSV/JSON export, corrections — server-rendered so it can be indexed.
Workspace    /app/... — signed-in members build data pages, keep shortlists and review corrections; admins approve pages.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import csv
import time
import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import quote, urlparse

from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from html import escape
from . import invest, invest_web
from starlette.concurrency import run_in_threadpool
from functools import wraps

from . import auth
from .db import DB, SOURCE_LABEL
from .jobs import Runner
from . import discover, gaps as gapmod, leads as leadmod, sso
from . import api as apimod
from .pages import country_name, countries, definition_from_form, form_from_definition, merge_definition

HERE = Path(__file__).parent
LICENCE = ("Includes data from OpenStreetMap © OpenStreetMap contributors, available under the Open Database Licence (ODbL) — "
           "https://www.openstreetmap.org/copyright. Other facts come from the businesses' own public websites, linked per fact. "
           "If you publish a database built from this export, keep this notice and share it under the ODbL.")
CONTACT_LABEL = {"phone": "Phone", "email": "Email", "whatsapp": "WhatsApp", "telegram": "Telegram", "website": "Website",
                 "facebook": "Facebook", "instagram": "Instagram", "linkedin": "LinkedIn", "x": "X"}
FIELD_LABEL = {**CONTACT_LABEL, "name": "Name", "city": "Town or city", "address": "Address", "product": "Product",
               "registry_id": "Legal Entity Identifier"}
STATUS_LABEL = {"draft": "Draft", "building": "Building", "review": "Waiting for review", "published": "Public", "rejected": "Not approved",
                "discovered": "Found by search"}
JOB_LABEL = {"queued": "Waiting to start", "running": "Running", "done": "Finished", "failed": "Failed", "cancelled": "Stopped"}
# Pages that look the same for every visitor who isn't signed in (no location-based defaults, no forms).
CDN_PAGES = {"home.html", "coverage.html", "news.html", "trends.html", "api.html", "dataset.html", "entity.html",
             "invest.html", "invest_request.html", "invest_investor.html"}
DAILY_BUILDS = int(os.environ.get("SOURCEBOOK_DAILY_BUILDS", "5"))
MAX_PAGES_PER_MEMBER = int(os.environ.get("SOURCEBOOK_MAX_PAGES", "20"))

Handler = Callable[[Request], Awaitable[Response]]


def fmt_date(ts: float | None) -> str:
    if not ts:
        return ""
    dt = datetime.fromtimestamp(ts, timezone.utc)
    return f"{dt.day} {dt:%b %Y}"


def fmt_month(ts: float | None) -> str:
    return f"{datetime.fromtimestamp(ts, timezone.utc):%B %Y}" if ts else ""


def fmt_day(ts: float | None) -> str:
    return f"{datetime.fromtimestamp(ts, timezone.utc):%d %b}" if ts else ""


def iso_date(ts: float | None) -> str:
    return f"{datetime.fromtimestamp(ts, timezone.utc):%Y-%m-%d}" if ts else ""


def ago(ts: float | None) -> str:
    if not ts:
        return "never"
    s = time.time() - ts
    for unit, n in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if s >= n:
            k = int(s // n)
            return f"{k} {unit}{'s' if k != 1 else ''} ago"
    return "just now"


def fmt_time(ts: float | None) -> str:
    if not ts:
        return ""
    dt = datetime.fromtimestamp(ts, timezone.utc)
    return f"{dt.day} {dt:%b %Y, %H:%M} UTC"


def contact_href(field: str, value: str) -> str:
    if field == "phone":
        return "tel:" + value.replace(" ", "")
    if field == "email":
        return "mailto:" + value
    if field == "whatsapp":
        return "https://wa.me/" + value.lstrip("+").replace(" ", "")
    if value.startswith(("http://", "https://")):
        return value
    return ""


def safe_next(url: str, default: str = "/app") -> str:
    p = urlparse(url or "")
    return url if url and not p.scheme and not p.netloc and url.startswith("/") and not url.startswith("//") else default


def site_url(request: Request) -> str:
    return os.environ.get("SOURCEBOOK_PUBLIC_URL") or str(request.base_url).rstrip("/")


class CachedStatic(StaticFiles):
    """Stylesheets, icons and scripts are cached by browsers and the CDN for a day, so they never wake the server."""
    async def get_response(self, path: str, scope: Any) -> Response:
        resp = await super().get_response(path, scope)
        if resp.status_code == 200:
            resp.headers["Cache-Control"] = "public, max-age=86400, s-maxage=604800, stale-while-revalidate=604800"
        return resp


def create_app(db: DB | None = None, run_jobs: bool | None = None) -> Starlette:
    seed_catalog = db is None
    db = db or DB()
    from .catalog import load_curated
    if seed_catalog:
        load_curated(db)
    # Hosts with no always-on process (Vercel): a search runs its own job inside a request (/search/run), within a time limit,
    # and the scheduled crawler (python -m sourcebook crawl, e.g. GitHub Actions) does everything else.
    inline = os.environ.get("SOURCEBOOK_INLINE_JOBS") == "1"
    run_seconds = float(os.environ.get("SOURCEBOOK_RUN_SECONDS", "240"))
    if run_jobs is None:
        run_jobs = not inline
    env = Environment(loader=FileSystemLoader(HERE / "templates"), autoescape=select_autoescape(["html", "xml"]))
    env.globals.update(fmt_month=fmt_month, fmt_day=fmt_day, iso_date=iso_date, ago=ago, fmt_date=fmt_date, fmt_time=fmt_time, contact_href=contact_href, CONTACT_LABEL=CONTACT_LABEL,
                       FIELD_LABEL=FIELD_LABEL, SOURCE_LABEL=SOURCE_LABEL, STATUS_LABEL=STATUS_LABEL, JOB_LABEL=JOB_LABEL,
                       LICENCE=LICENCE, year=datetime.now().year, COUNTRIES=countries(), GAPS=gapmod.GAPS, GAP_GROUPS=gapmod.grouped())
    env.filters["fromjson"] = json.loads
    env.globals["kenuxa_apps"] = sso.kenuxa_apps
    runner = Runner(db)
    signin_limit, signup_limit, correction_limit = auth.RateLimit(10, 600), auth.RateLimit(5, 3600), auth.RateLimit(20, 3600)
    live_limit = auth.RateLimit(60, 3600)
    timeline_limit = auth.RateLimit(int(os.environ.get("SOURCEBOOK_TIMELINE_REFRESH_PER_HOUR", "40")), 3600)
    trends_cache: dict[str, tuple[float, dict[str, Any]]] = {}
    discovery_limit = auth.RateLimit(int(os.environ.get("SOURCEBOOK_SEARCHES_PER_HOUR", "8")), 3600)

    # ------------------------------------------------------------------ helpers
    class LazyCsrf:
        """The form token is only created (and a session cookie only set) on pages that actually show a form,
        so pages for visitors who aren't signed in can be served from the CDN."""
        def __init__(self, request: Request) -> None:
            self.request = request
        def __str__(self) -> str:
            return auth.csrf_token(self.request)
        def __html__(self) -> str:
            return str(self)

    def render(name: str, request: Request, status: int = 200, **ctx: Any) -> HTMLResponse:
        user = auth.current_user(request)
        shareable = (status == 200 and request.method == "GET" and not user and not request.session and name in CDN_PAGES
                     and "flash" not in request.query_params)
        # On shared pages, forms get their token from /csrf when they're used (see base.html)
        html = env.get_template(name).render(request=request, base=site_url(request), user=user,
                                             csrf="" if shareable else LazyCsrf(request), path=request.url.path, **ctx)
        shared = shareable and not request.session
        if shared:   # same page for every anonymous visitor: the CDN serves it, refreshing in the background
            headers = {"Cache-Control": "public, max-age=0, s-maxage=120, stale-while-revalidate=600"}
        else:
            headers = {"Cache-Control": "private, no-store", "Vary": "X-Vercel-IP-Country"}
        return HTMLResponse(html, status_code=status, headers=headers)

    def message(request: Request, status: int, title: str, text: str) -> HTMLResponse:
        return render("message.html", request, status, title=title, message=text)

    def not_found(request: Request) -> HTMLResponse:
        return message(request, 404, "Page not found", "That page doesn't exist, or it isn't public yet.")

    def back(url: str, flash: str = "", kind: str = "ok") -> RedirectResponse:
        if flash:
            url += ("&" if "?" in url else "?") + f"flash={quote(flash)}&fk={kind}"
        return RedirectResponse(url, status_code=303)

    def can_view(d: dict[str, Any] | None, user: dict[str, Any] | None) -> bool:
        return bool(d) and (d["status"] in ("published", "discovered") or can_manage(d, user))

    def can_manage(d: dict[str, Any] | None, user: dict[str, Any] | None) -> bool:
        return bool(d and user) and (user["role"] == "admin" or d.get("owner") == user["id"])

    def login_required(fn: Handler) -> Handler:
        async def wrapped(request: Request) -> Response:
            if not auth.current_user(request):
                return RedirectResponse(f"/signin?next={quote(request.url.path)}", status_code=303)
            if request.method == "POST":
                form = await request.form()
                if not auth.csrf_ok(request, form):
                    return message(request, 400, "Please try again", "This form expired. Go back, reload the page and send it again.")
            return await fn(request)
        wrapped.__name__ = fn.__name__
        return wrapped

    def admin_required(fn: Handler) -> Handler:
        async def inner(request: Request) -> Response:
            if auth.current_user(request)["role"] != "admin":
                return message(request, 403, "Admins only", "Only Sourcebook admins can open this page.")
            return await fn(request)
        inner.__name__ = fn.__name__
        return login_required(inner)

    def visible_rows(slug: str, request: Request) -> tuple[list[dict[str, Any]], dict[str, str]]:
        rows = db.entities(slug)
        f = {k: request.query_params.get(k, "").strip() for k in ("city", "product", "channel", "q", "lacks")}
        if f["lacks"]:
            rows = [r for r in rows if f["lacks"] in r["gap_codes"]]
        if f["city"]:
            rows = [r for r in rows if (r["city"] or "").lower() == f["city"].lower()]
        if f["product"]:
            rows = [r for r in rows if f["product"] in r["products"]]
        if f["channel"]:
            rows = [r for r in rows if r["contacts"].get(f["channel"])]
        if f["q"]:
            q = f["q"].lower()
            rows = [r for r in rows if q in (r["name"] + " " + (r["description"] or "") + " " + " ".join(r["products"])).lower()]
        return rows, f

    def record(r: dict[str, Any], base: str, slug: str) -> dict[str, Any]:
        out: dict[str, Any] = {"name": r["name"], "city": r["city"], "region": r["region"], "website": r["website"],
                               "products": r["products"], "description": r["description"],
                               "profile_url": f"{base}/d/{slug}/{r['slug']}", "last_checked": fmt_date(r["checked_at"]),
                               "sources": r["sources"], "example_data": bool(r["demo"])}
        for field in ("phone", "email", "whatsapp", "telegram"):
            out[field] = [c["value"] for c in r["contacts"].get(field, [])]
        out["missing"] = [g["label"] for g in r["gaps"]]
        out["who_could_help"] = sorted({g["helper"] for g in r["gaps"]})
        out["stated_needs"] = [g["detail"] for g in r["gaps"] if g["category"] == "Stated needs"]
        out["missing_details"] = [{"missing": g["label"], "detail": g["detail"], "checked": fmt_date(g["observed_at"]), "page_checked": g["source_url"]}
                                  for g in r["gaps"]]
        if "note" in r:
            out["note"] = r["note"]
        return out

    def csv_response(records: list[dict[str, Any]], filename: str, extra_cols: tuple[str, ...] = ()) -> Response:
        buf = io.StringIO()
        cols = ["name", "city", "region", "website", "phone", "email", "whatsapp", "telegram", "products", "description",
                "stated_needs", "missing", "who_could_help", "profile_url", "sources", "last_checked", "example_data", *extra_cols]
        w = csv.writer(buf)
        w.writerow(cols)
        for r in records:
            w.writerow(["; ".join(r.get(c) or []) if isinstance(r.get(c), list) else r.get(c, "") for c in cols])
        w.writerow([])
        w.writerow([LICENCE])
        return Response("﻿" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    def queue_build(slug: str, user: dict[str, Any], kind: str = "build") -> str | None:
        """Queue a build if limits allow; returns a problem message otherwise."""
        if db.jobs(dataset=slug, status=("queued", "running")):
            return "This page is already building."
        if user["role"] != "admin":
            if db.jobs(user_id=user["id"], status=("queued", "running")):
                return "You already have a build running. Wait for it to finish, then try again."
            if db.jobs_today(user["id"]) >= DAILY_BUILDS:
                return f"You can start {DAILY_BUILDS} builds a day. Try again tomorrow."
        db.add_job(slug, user["id"], kind)
        if db.dataset(slug)["status"] in ("draft", "rejected", "review"):
            db.set_status(slug, "building")
        return None

    # ------------------------------------------------------------------ public pages
    home_cache: dict[str, Any] = {"at": 0.0}

    def home(request: Request) -> Response:
        """Figures come from home_stats, precomputed hourly by `python -m sourcebook maintain`; never counted per visit."""
        if "datasets" not in home_cache or time.monotonic() - home_cache["at"] > 120:
            from . import maintain
            try:
                stats = json.loads(db.meta("home_stats", "") or "{}")
            except ValueError:
                stats = {}
            if not stats.get("datasets"):
                stats = maintain.home_stats(db)          # first visit on a new database only
            if stats.get("day") != int(time.time() // 86400) * 86400:
                stats["today"] = 0                       # a new UTC day began since the last hourly update
            home_cache.update(at=time.monotonic(), **{k: stats.get(k) for k in ("datasets", "recent", "total", "today")})
        c=home_cache
        return render('home.html',request,datasets=c['datasets'],recent=c['recent'],total=c['total'],today=c['today'],country_count=len(c['datasets']))

    def coverage_page(request: Request) -> Response:
        report=json.loads(db.meta('business_coverage','{}'))
        code=request.query_params.get('in','').upper()
        selected=next((row for row in report.get('countries',[]) if row['code']==code),None)
        from .pipeline import health
        storage=json.loads(db.meta('storage_report','{}') or '{}')
        return render('coverage.html',request,pipelines=health(db),report=report,selected=selected,code=code,country_name=country_name,storage=storage)

    def search(request: Request) -> Response:
        """Only saved data on the critical path. Remote discovery starts after the page is visible."""
        q=request.query_params.get('q','').strip()[:200]
        raw_country=request.query_params.get('in','').upper()
        worldwide=raw_country=='WORLD'
        picked=raw_country if raw_country in dict(countries()) else ''
        geo=request.headers.get('x-vercel-ip-country','').upper()
        preferred_country=geo if geo in dict(countries()) and not picked and not worldwide else ''
        lens=request.query_params.get('lens','mixed');lens=lens if lens in leadmod.LENSES else 'mixed'
        scope='all' if request.query_params.get('scope')=='all' else 'businesses'
        sort=request.query_params.get('sort','relevance');sort=sort if sort in ('relevance','rated','recent') else 'relevance'
        online=request.query_params.get('online')=='1'
        try: page=max(1,min(200,int(request.query_params.get('page','1'))))
        except ValueError: page=1
        found={'rows':[],'total':0,'countries':[],'relaxed':False,'page':page,'per_page':25}
        what,country,live='',picked,None
        facet_query=q
        if q:
            parsed=discover.parse_search(q,None)
            what=parsed['what'] or q
            country=parsed['country'] if parsed['named_country'] else picked
            if country or parsed['place']: preferred_country=''
            if parsed['named_country']: facet_query=what+(' in '+parsed['place'] if parsed['place'] else '')
            found=db.search_page(what,country=country or None,page=page,scope=scope,sort=sort,city=parsed['place'] or '',online=online,preferred_country=preferred_country)
            if page==1 and discover.valid_topic(what) and (country or preferred_country or parsed['place']):
                live={'deferred':True,'slug':'','what':what,'country':country or preferred_country or '','place':None,'started':False,'running':False}
            elif page==1: live={'reason':'country','slug':''}
        pages=min(200,max(1,-(-found['total']//found['per_page']))) if found['total'] else 0
        return render('search.html',request,q=q,what=what,found=found,rows=found['rows'],total=found['total'],page=page,pages=pages,
                      live=live,chosen=('world' if worldwide and not country else (country or picked)),country=country,lens=lens,LENSES=leadmod.LENSES,country_name=country_name,
                      sources=source_list(),monitored=False,scope=scope,sort=sort,online=online,facet_query=facet_query,preferred_country=preferred_country)

    async def search_start(request: Request) -> Response:
        import asyncio
        form=await request.form()
        if not auth.csrf_ok(request,form): return JSONResponse({'status':'forbidden'},status_code=400)
        if not discovery_limit.allow(auth.client_ip(request)): return JSONResponse({'status':'limited'},status_code=429)
        q=str(form.get('q','')).strip()[:200]
        country=str(form.get('in','')).upper()
        country=country if country in dict(countries()) else None
        parsed=discover.parse_search(q,country)
        if not discover.valid_topic(parsed['what']): return JSONResponse({'status':'unclear'})
        # Town resolution is optional enrichment, never a reason to hold up the results page.
        try: parsed=await asyncio.wait_for(discover.resolve(db,q,country),timeout=2.5)
        except Exception: parsed={**parsed,'place_info':None,'slug':None}
        if not parsed.get('country'): return JSONResponse({'status':'choose_country','reason':'Choose a country for a live lookup. Saved results are worldwide.'})
        user=auth.current_user(request)
        def start():
            with db.session():
                return discover.queue_discovery(db,q,parsed,user['id'] if user else None)
        live=await run_in_threadpool(start)
        return JSONResponse({'status':'ready' if live.get('slug') else live.get('reason','unavailable'),**live})

    def source_list() -> list[str]:
        from .collect import websearch
        return ["OpenStreetMap", "Wikidata"] + (["the web"] if websearch.available() else []) + ["business websites"]

    def ranked(slug: str, lens: str) -> list[dict[str, Any]]:
        rows=db.entities(slug)
        rows=[e for e in rows if e.get('website') or not e['facts'] or any(f['source_type'] not in ('gleif','check') for f in e['facts'])]
        return leadmod.rank(rows, lens)

    def search_live(request: Request) -> Response:
        slug = request.path_params["slug"]
        d = db.dataset(slug)
        if not d or d["status"] not in ("published", "discovered"):
            return JSONResponse({"error": "not found"}, status_code=404)
        lens = request.query_params.get("lens", "mixed")
        lens = lens if lens in leadmod.LENSES else "mixed"
        active = db.jobs(dataset=slug, status=("queued", "running"), limit=1)
        last = active[0] if active else (db.jobs(dataset=slug, limit=1) or [None])[0]
        progress = ""
        if last:
            lines = [ln for ln in last["log"].splitlines() if ln.strip() and not ln.startswith(("Traceback", "  File", "    "))]
            found = [ln for ln in lines if ln.endswith(" found") or ln.startswith(("Checked", "Done:", "Kept businesses")) or "after merging" in ln]
            problems = [ln for ln in lines if "could not be reached" in ln or "timed out" in ln or "stopped with an error" in ln]
            progress = (problems[-1] if problems and last["status"] in ("done", "failed") else None) or (found[-1] if found else ("Waiting for a free worker…" if last["status"] == "queued" else "Starting…"))
        rows = ranked(slug, lens)
        tabs = [{"key": k, "label": lbl, "count": sum(1 for r in rows if test(r))} for k, lbl, test in leadmod.TABS]
        run = None  # queued deep enrichment belongs to the scheduled crawler
        return JSONResponse({
            "run": run,
            "status": "running" if active else (last["status"] if last else "idle"),
            "queued": bool(active and active[0]["status"] == "queued"), "progress": progress, "count": len(rows),
            "checked": fmt_time(d["built_at"]), "url": f"/d/{slug}", "lens": lens, "lens_label": leadmod.LENSES[lens][0], "tabs": tabs,
            "businesses": [{
                "name": r["name"], "url": f"/d/{slug}/{r['slug']}", "city": r["city"] or "", "kind": ", ".join(r["products"][:2]),
                "lat": r["lat"], "lon": r["lon"], "priority": r["priority"], "opening": r["opening"],
                "reasons": [{"label": g["label"], "detail": g["detail"], "need": g["category"] == "Stated needs"} for g in r["reasons"][:4]],
                "tabs": [k for k, _l, test in leadmod.TABS if test(r)],
                "contacts": {c: r["contacts"][c][0]["value"] for c in ("phone", "whatsapp", "email") if r["contacts"].get(c)},
                "website": r["website"] or "", "demo": bool(r["demo"]),
            } for r in rows[:200]],
        })

    async def search_run(request: Request) -> Response:
        """Inline mode: the search page asks for its queued job to run here. Only an already-queued job for this page can run,
        one at a time, and it stops before the host's time limit."""
        if not inline:
            return JSONResponse({"ran": False}, status_code=404)
        job = db.claim_job(dataset=request.path_params["slug"])
        if not job:
            return JSONResponse({"ran": False})
        import time as _t
        await runner.run(job, deadline=_t.time() + run_seconds)
        return JSONResponse({"ran": True})

    async def search_source(request: Request) -> Response:
        from . import federated
        from .build import definition_for
        slug, source = request.path_params["slug"], request.path_params["source"]
        d = db.dataset(slug)
        if not d or d["status"] not in ("published", "discovered") or source not in federated.PROVIDERS:
            return JSONResponse({"status":"not_found"},status_code=404)
        form = await request.form()
        if not auth.csrf_ok(request,form):
            return JSONResponse({"status":"forbidden"},status_code=400)
        if not live_limit.allow(auth.client_ip(request)):
            return JSONResponse({"status":"limited","message":"Live search limit reached. Saved results are still available."},status_code=429)
        # Fresh provider data can be shared across searches; failures are never cached as empty success.
        marker = "live_source:v2:"+slug+":"+source
        last = float(db.meta(marker,"0"))
        if time.time()-last < 300:
            return JSONResponse({"source":source,"label":federated.PROVIDERS[source],"status":"recent","count":None})
        definition = definition_for(db,slug)
        try:
            import asyncio
            rows = await asyncio.wait_for(federated.fetch_source(source,definition),timeout=12)
            if source == "gleif":
                rows = [r for r in rows if r.get("website") or r.get("contacts",{}).get("website")]
            def save():
                with db.session(): return federated.save_results(db,slug,rows)
            count = await run_in_threadpool(save)
            db.set_meta(marker,str(time.time()))
            db.set_meta("live_enrich:"+slug,str(time.time()))
            return JSONResponse({"source":source,"label":federated.PROVIDERS[source],"status":"done","count":count})
        except Exception as exc:
            import logging
            logging.getLogger("sourcebook").warning("Live %s lookup failed (%s)",source,type(exc).__name__)
            return JSONResponse({"source":source,"label":federated.PROVIDERS[source],"status":"unavailable","message":"This source is temporarily unavailable; other sources and saved results are still shown."})

    async def search_export(request: Request) -> Response:
        slug = request.path_params["slug"]
        d = db.dataset(slug)
        if not d or d["status"] not in ("published", "discovered"):
            return not_found(request)
        lens = request.query_params.get("lens", "mixed")
        lens = lens if lens in leadmod.LENSES else "mixed"
        base = site_url(request)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["rank", "name", "city", "phone", "whatsapp", "email", "website", "priority", "lens", "why_reach_out", "opening_line",
                    "profile_url", "latitude", "longitude", "last_checked"])
        for i, r in enumerate(ranked(slug, lens), 1):
            w.writerow([i, r["name"], r["city"], *["; ".join(c["value"] for c in r["contacts"].get(k, [])) for k in ("phone", "whatsapp", "email")],
                        r["website"], r["priority"], leadmod.LENSES[lens][0], " | ".join(f"{g['label']}: {g['detail']}" for g in r["reasons"]),
                        r["opening"], f"{base}/d/{slug}/{r['slug']}", r["lat"] or "", r["lon"] or "", fmt_date(r["checked_at"])])
        w.writerow([])
        w.writerow([LICENCE])
        return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{slug}-{lens}-leads.csv"'})

    def dataset(request: Request) -> Response:
        slug=request.path_params['slug']
        for ext in ('.csv','.json'):
            if slug.endswith(ext): return export(request,slug[:-len(ext)],ext[1:])
        d=db.dataset(slug); user=auth.current_user(request)
        if not can_view(d,user): return not_found(request)
        f={k:request.query_params.get(k,'').strip() for k in ('city','product','channel','q','lacks')}
        try: page=max(1,int(request.query_params.get('page','1')))
        except ValueError: page=1
        result=db.entity_page(slug,f,page=page)
        query='&'.join(f'{k}={quote(v)}' for k,v in f.items() if v)
        return render('dataset.html',request,d=d,**result,f=f,query=query,pages=max(1,-(-result['filtered_total']//result['per_page'])),
                      gap_counts_nonzero=[k for k,v in result['gap_counts'].items() if v],definition=json.loads(d['definition'] or '{}'),
                      demo=bool(d['demo']),manage=can_manage(d,user))

    def entity(request: Request) -> Response:
        slug, eslug = request.path_params["slug"], request.path_params["entity"]
        d, e = db.dataset(slug), db.entity(slug, eslug)
        user = auth.current_user(request)
        if not can_view(d, user) or not e:
            return not_found(request)
        by_field: dict[str, list[dict[str, Any]]] = {}
        for fct in e["facts"]:
            by_field.setdefault(fct["field"], []).append(fct)
        lists = db.lists(user["id"]) if user else []
        saved = db.saved_in(user["id"], e["id"]) if user else []
        from .collect.news import KINDS, gdelt_url
        tl_kind = request.query_params.get("tl")
        tl_kind = tl_kind if tl_kind in KINDS else None
        return render("entity.html", request, d=d, e=e, by_field=by_field, sent=request.query_params.get("sent"), lists=lists, saved=saved,
                      feedback=db.feedback(e["id"], user["id"] if user else None),
                      events=db.events(e["id"], tl_kind, limit=100), tl=db.event_summary(e["id"]), tl_kind=tl_kind, KINDS=KINDS,
                      related=db.related_events(e), news_search=gdelt_url(e["name"], e.get("city") or ""),
                      tl_stale=_timeline_stale(e["id"]), added=request.query_params.get("added"),
                      raising=invest.for_entity(db, e["id"]), usd=invest.fmt_usd, INVEST_LABEL=invest.LABEL)

    def _timeline_stale(entity_id: str) -> bool:
        ch = db.event_check(entity_id)
        return not ch or time.time() - ch["checked_at"] > 24 * 3600

    async def timeline(request: Request) -> Response:
        """GET: this company's timeline as HTML (for the profile to reload) or JSON (?format=json).
        POST .../refresh: check the sources now, if not checked in the last day."""
        from .collect.news import KINDS
        slug, eslug = request.path_params["slug"], request.path_params["entity"]
        d, e = db.dataset(slug), db.entity(slug, eslug)
        user = auth.current_user(request)
        if not can_view(d, user) or not e:
            return JSONResponse({"error": "not found"}, status_code=404)
        action = request.path_params.get("action", "")
        if action == "refresh":
            if not _timeline_stale(e["id"]):
                return JSONResponse({"new": 0, "fresh": True})
            if not timeline_limit.allow(auth.client_ip(request)):
                return JSONResponse({"new": 0, "limited": True}, status_code=429)
            from .timeline import refresh
            try:
                r = await asyncio.wait_for(refresh(db, e), timeout=25)
            except Exception:  # noqa: BLE001 - a slow source just means "try later"
                return JSONResponse({"new": 0, "error": "sources were slow; the hourly collector will try again"})
            return JSONResponse({"new": r["new"], "total": r["total"]})
        tl_kind = request.query_params.get("tl")
        tl_kind = tl_kind if tl_kind in KINDS else None
        events = db.events(e["id"], tl_kind, limit=100)
        if request.query_params.get("format") == "json":
            return JSONResponse({"business": e["name"], "summary": db.event_summary(e["id"]),
                                 "events": [{k: ev[k] for k in ("kind", "title", "url", "publisher", "source", "happened_at")} for ev in events],
                                 "note": "Headlines and links only; follow each link for the full story."})
        return render("_timeline.html", request, d=d, e=e, events=events, tl=db.event_summary(e["id"]), tl_kind=tl_kind, KINDS=KINDS)

    async def timeline_add(request: Request) -> Response:
        """A member adds a news story, press release or event (a link). Shown as added by a member; admins can remove it."""
        from .collect.news import KINDS, _ts, classify
        from .collect.site import public_host
        slug, eslug = request.path_params["slug"], request.path_params["entity"]
        d, e = db.dataset(slug), db.entity(slug, eslug)
        user = auth.current_user(request)
        if not can_view(d, user) or not e:
            return not_found(request)
        form = await request.form()
        if not auth.csrf_ok(request, form):
            return message(request, 400, "Please try again", "That form expired. Go back, refresh the page and send it again.")
        back = f"/d/{slug}/{eslug}"
        if request.path_params.get("event_id"):
            if user["role"] != "admin":
                return message(request, 403, "Admins only", "Only an administrator can remove timeline entries.")
            db.hide_event(int(request.path_params["event_id"]))
            return RedirectResponse(back + "#timeline", status_code=303)
        if not correction_limit.allow(f"tl{user['id']}"):
            return message(request, 429, "Please wait", "You have added a lot today. Try again later.")
        url, title = str(form.get("url", "")).strip(), " ".join(str(form.get("title", "")).split())[:300]
        when = _ts(str(form.get("date", "")))
        kind = str(form.get("kind", ""))
        if not re.match(r"^https?://", url) or len(url) > 1000 or not await asyncio.to_thread(public_host, url):
            return message(request, 400, "Check the link", "Add the full web address of the story, starting with https://.")
        if len(title) < 8 or not when or when > time.time() + 366 * 86400:
            return message(request, 400, "Check the details", "Add a headline (at least 8 characters) and the date it happened.")
        kind = kind if kind in KINDS and kind != "founded" else classify(title)
        db.add_events(e["id"], [{"kind": kind, "title": title, "url": url, "source": "member", "happened_at": when,
                                 "publisher": (urlparse(url).hostname or "").removeprefix("www.")}], user_id=user["id"])
        return RedirectResponse(back + "?added=1#timeline", status_code=303)

    async def newsfeed(request: Request) -> Response:
        """All business news worldwide from the last week, newest first; stories naming a listed company link to it."""
        from .collect.news import KINDS
        kind = request.query_params.get("kind", "")
        kind = kind if kind in KINDS else ""
        place = request.query_params.get("from", "")[:60]
        q = " ".join(request.query_params.get("q", "").split())[:80]
        listed = request.query_params.get("listed") == "1"
        try:
            page = max(1, min(100, int(request.query_params.get("page", "1"))))
        except ValueError:
            page = 1
        st = db.stream(kind or None, place or None, listed, q, page)
        if request.url.path.startswith("/api/"):
            for r in st["rows"]:
                r.pop("entities", None)
            return JSONResponse({**st, "note": "Headlines and links only, from the GDELT news index. Kept for 7 days."})
        pages = max(1, -(-st["total"] // st["per_page"]))
        return render("news.html", request, st=st, KINDS=KINDS, kind=kind, place=place, q=q, listed=listed, page=page, pages=min(pages, 100),
                      last=json.loads(db.meta("news_monitor_last", "{}") or "{}"))

    async def trends(request: Request) -> Response:
        from .collect.news import KINDS, NEGATIVE, POSITIVE
        country = request.query_params.get("in", "").upper()
        country = country if country in dict(countries()) else ""
        kind = request.query_params.get("kind", "")
        kind = kind if kind in KINDS else ""
        category = " ".join(request.query_params.get("category", "").split())[:40]
        try:
            days = int(request.query_params.get("days", "90"))
        except ValueError:
            days = 90
        days = days if days in (7, 30, 90, 365) else 90
        key = f"{country}|{kind}|{category}|{days}"
        hit = trends_cache.get(key)
        if hit and time.time() - hit[0] < 300:
            t = hit[1]
        else:
            t = db.trends(country or None, kind or None, days, category or None)
            trends_cache[key] = (time.time(), t)
            if len(trends_cache) > 300:
                trends_cache.clear()
        if request.url.path.startswith("/api/"):
            return JSONResponse({**t, "filters": {"country": country, "kind": kind, "category": category, "days": days},
                                 "note": "Headlines and links only. Counted from stories Sourcebook has matched to listed businesses."})
        peak = max([w["n"] for w in t["weeks"]] or [1]) or 1
        return render("trends.html", request, t=t, KINDS=KINDS, POSITIVE=POSITIVE, NEGATIVE=NEGATIVE, country=country, kind=kind,
                      category=category, days=days, peak=peak, country_name=country_name, COUNTRIES=countries(),
                      last=json.loads(db.meta("news_last_run", "{}") or "{}"))

    async def community(request: Request) -> Response:
        slug, eslug = request.path_params["slug"], request.path_params["entity"]
        d, e = db.dataset(slug), db.entity(slug, eslug)
        if not can_view(d, auth.current_user(request)) or not e or e["demo"]:
            return not_found(request)
        user = auth.current_user(request)
        form = await request.form()
        if not auth.csrf_ok(request, form):
            return message(request, 400, "Please try again", "That form expired. Go back, refresh the page and send it again.")
        if not correction_limit.allow(str(user["id"])):
            return message(request, 429, "Please wait", "Try again later.")
        try:
            if request.path_params["action"] == "review":
                db.review_business(e["id"], user["id"], int(form.get("rating", "0")), str(form.get("body", "")))
            elif request.path_params["action"] == "vote":
                db.vote_business(e["id"], user["id"], int(form.get("value", "0")))
            else:
                return not_found(request)
        except ValueError as exc:
            return message(request, 400, "Check your feedback", str(exc))
        return RedirectResponse(f"/d/{slug}/{eslug}#community", status_code=303)

    async def correct(request: Request) -> Response:
        slug, eslug = request.path_params["slug"], request.path_params["entity"]
        d, e = db.dataset(slug), db.entity(slug, eslug)
        if not can_view(d, auth.current_user(request)) or not e:
            return not_found(request)
        form = await request.form()
        if form.get("website_url"):            # honeypot: people never fill this hidden field
            return RedirectResponse(f"/d/{slug}/{eslug}?sent=1", status_code=303)
        if not auth.csrf_ok(request, form):
            return message(request, 400, "Please try again", "This form expired. Go back, reload the page and send it again.")
        if not correction_limit.allow(auth.client_ip(request)):
            return message(request, 429, "Too many corrections", "You've sent a lot of corrections in the last hour. Please try again later.")
        kind = "remove" if form.get("kind") == "remove" else "change"
        field = str(form.get("field", ""))[:40] if kind == "change" else ""
        if kind == "change" and field not in FIELD_LABEL:
            field = "other"
        db.add_correction(entity=e["id"], dataset=slug, kind=kind, field=field, value=str(form.get("value", ""))[:500],
                          evidence_url=str(form.get("evidence_url", ""))[:500], message=str(form.get("message", ""))[:2000],
                          contact=str(form.get("contact", ""))[:200], is_owner=int(bool(form.get("is_owner"))))
        return RedirectResponse(f"/d/{slug}/{eslug}?sent=1#correct", status_code=303)

    def export(request: Request, slug: str, fmt: str) -> Response:
        d = db.dataset(slug)
        if not can_view(d, auth.current_user(request)):
            return not_found(request)
        rows, _f = visible_rows(slug, request)
        base = site_url(request)
        records = [record(r, base, slug) for r in rows]
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if fmt == "json":
            body = {"dataset": d["title"], "description": d["summary"], "exported": stamp, "count": len(records),
                    "licence": LICENCE, "records": records}
            return Response(json.dumps(body, ensure_ascii=False, indent=2), media_type="application/json",
                            headers={"Content-Disposition": f'attachment; filename="{slug}-{stamp}.json"'})
        return csv_response(records, f"{slug}-{stamp}.csv")

    def opportunities(request: Request) -> Response:
        """Find businesses that lack what you build — and the contacts they publish so you can offer it."""
        user = auth.current_user(request)
        lacks = request.query_params.get("lacks", "")
        country = request.query_params.get("in", "").upper()
        kind = request.query_params.get("kind", "").strip()[:80]
        channel = request.query_params.get("channel", "")
        results,total=[],0
        if lacks in gapmod.GAPS:
            rows,total=db.opportunity_page(lacks,country,kind,channel)
            pages={d['slug']:d for d in db.datasets(status=None)}
            results=[(pages[e['dataset']],e) for e in rows]
        lists = db.lists(user["id"]) if user else []
        opp_counts = opportunity_counts() if not lacks else {}
        countries_with_pages = sorted({d["country"] for d in db.datasets(status=None) if d["status"] in ("published", "discovered")})
        query = "&".join(f"{k}={quote(v)}" for k, v in (("lacks", lacks), ("in", country), ("kind", kind), ("channel", channel)) if v)
        return render("opportunities.html", request, lacks=lacks, country=country, kind=kind, channel=channel, results=results, total=total,
                      lists=lists, country_name=country_name, page_countries=countries_with_pages, query=query, opp_counts=opp_counts)

    _opp_cache: dict[str, Any] = {"at": 0.0, "counts": {}}

    def opportunity_counts() -> dict[str, int]:
        import time as _t
        if _t.time() - _opp_cache["at"] > 600:
            with db.conn() as c:
                rows = c.execute("""SELECT substr(f.value, 1, instr(f.value, ':') - 1) AS code, COUNT(DISTINCT f.entity) FROM facts f
                                    JOIN entities e ON e.id=f.entity JOIN datasets d ON d.slug=e.dataset
                                    WHERE f.field='gap' AND e.hidden=0 AND d.status IN ('published','discovered') GROUP BY code""").fetchall()
            _opp_cache.update(at=_t.time(), counts={r[0]: r[1] for r in rows})
        return _opp_cache["counts"]

    async def opportunities_csv(request: Request) -> Response:
        lacks = request.query_params.get("lacks", "")
        if lacks not in gapmod.GAPS:
            return not_found(request)
        country = request.query_params.get("in", "").upper()
        base = site_url(request)
        records = []
        for d in db.datasets(status=None):
            if d["status"] in ("published", "discovered") and (not country or d["country"] == country):
                records += [record(e, base, d["slug"]) for e in db.entities(d["slug"]) if lacks in e["gap_codes"]]
        return csv_response(records, f"businesses-without-{lacks.replace('_', '-')}.csv")

    _sample_cache: dict[str, Any] = {}

    def api_sample() -> dict[str, Any] | None:
        """One real listed business for the examples: one indexed lookup, remembered for an hour."""
        if "row" in _sample_cache and _sample_cache["at"] > time.monotonic() - 3600:
            return _sample_cache["row"]
        with db.conn() as c:
            row = c.execute("""SELECT e.dataset, e.slug, e.name FROM entities e JOIN datasets d ON d.slug=e.dataset
                               WHERE d.slug='businesses-gb' AND d.status IN ('published','discovered') AND e.hidden=0 AND e.demo=0 LIMIT 1""").fetchone() \
                or c.execute("""SELECT e.dataset, e.slug, e.name FROM entities e JOIN datasets d ON d.slug=e.dataset
                               WHERE d.status IN ('published','discovered') AND e.hidden=0 AND e.demo=0 LIMIT 1""").fetchone()
        _sample_cache.update(at=time.monotonic(), row=({"dataset": row[0], "slug": row[1], "name": row[2]} if row else None))
        return _sample_cache["row"]

    async def api_docs(request: Request) -> Response:
        """Developer page: quick start, live console, reference. Examples use real slugs so every link works."""
        from . import api as apimod
        from .collect.news import KINDS
        sample = api_sample()
        sets = [d for d in db.datasets() if d["n"]]
        return render("api.html", request, sample=sample, sample_set=(sets[0]["slug"] if sets else "businesses-gh"),
                      KINDS=KINDS, version=apimod.VERSION, per_page_max=apimod.MAX_PER_PAGE, licence=apimod.LICENCE)

    def api_datasets(request: Request) -> Response:
        base = site_url(request)
        return JSONResponse([{"slug": d["slug"], "title": d["title"], "count": d["n"], "url": f"{base}/d/{d['slug']}",
                              "json": f"{base}/d/{d['slug']}.json", "csv": f"{base}/d/{d['slug']}.csv"} for d in db.datasets()])

    async def csrf_endpoint(request: Request) -> Response:
        return JSONResponse({"csrf": auth.csrf_token(request)}, headers={"Cache-Control": "private, no-store"})

    async def robots(request: Request) -> Response:
        return PlainTextResponse(f"User-agent: *\nDisallow: /app\nDisallow: /invest/inbox\nDisallow: /search\nDisallow: /signin\nDisallow: /signup\nSitemap: {site_url(request)}/sitemap.xml\n", headers={"Cache-Control": "public, max-age=3600, s-maxage=86400"})

    def sitemap(request: Request) -> Response:
        """A sitemap index: one small sitemap per page of businesses, so search engines never make the server list 280,000+ rows at once."""
        base = site_url(request)
        parts = [f"<sitemap><loc>{base}/sitemap/{d['slug']}.xml</loc></sitemap>" for d in db.datasets() if d["n"]]
        body = f'<?xml version="1.0" encoding="UTF-8"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>{base}/sitemap/main.xml</loc></sitemap>{"".join(parts)}</sitemapindex>'
        return Response(body, media_type="application/xml", headers={"Cache-Control": "public, max-age=3600, s-maxage=86400, stale-while-revalidate=86400"})

    def sitemap_part(request: Request) -> Response:
        base, slug = site_url(request), request.path_params["slug"]
        if slug == "main":
            urls = [base + p for p in ("/", "/search", "/news", "/trends", "/invest", "/invest?tab=investors", "/api", "/coverage")]
        else:
            d = db.dataset(slug)
            if not d or d["status"] not in ("published", "discovered"):
                return Response("Not found", status_code=404)
            with db.conn() as c:
                rows = c.execute("SELECT slug FROM entities WHERE dataset=? AND hidden=0 AND demo=0 ORDER BY slug LIMIT 50000", (slug,)).fetchall()
            urls = [f"{base}/d/{slug}"] + [f"{base}/d/{slug}/{r[0]}" for r in rows]
        xml = "".join(f"<url><loc>{escape(u)}</loc></url>" for u in urls)
        return Response(f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{xml}</urlset>',
                        media_type="application/xml", headers={"Cache-Control": "public, max-age=3600, s-maxage=86400, stale-while-revalidate=86400"})

    # ------------------------------------------------------------------ accounts
    async def signin(request: Request) -> Response:
        nxt = safe_next(request.query_params.get("next", ""))
        if auth.current_user(request):
            return RedirectResponse(nxt, status_code=303)
        if request.method == "GET":
            return render("auth.html", request, mode="signin", next=nxt, values={}, providers=sso.providers())
        form = await request.form()
        email = str(form.get("email", "")).strip().lower()
        if not auth.csrf_ok(request, form):
            return render("auth.html", request, 400, mode="signin", next=nxt, values={"email": email}, error="This form expired. Please try again.", providers=sso.providers())
        if not signin_limit.allow(auth.client_ip(request)) or not signin_limit.allow("email:" + email):
            return render("auth.html", request, 429, mode="signin", next=nxt, values={"email": email},
                          error="Too many attempts. Wait 10 minutes, then try again.", providers=sso.providers())
        user = db.user(email=email)
        if not user or not auth.check_password(str(form.get("password", "")), user["password"]) or user["disabled"]:
            return render("auth.html", request, 400, mode="signin", next=nxt, values={"email": email},
                          error="That email and password don't match an account. If you signed up with Google or Kenuxa, use that button.", providers=sso.providers())
        auth.sign_in(request, user)
        return RedirectResponse(safe_next(str(form.get("next", "")), nxt), status_code=303)

    async def signup(request: Request) -> Response:
        nxt = safe_next(request.query_params.get("next", ""))
        if auth.current_user(request):
            return RedirectResponse(nxt, status_code=303)
        if request.method == "GET":
            return render("auth.html", request, mode="signup", next=nxt, values={}, providers=sso.providers())
        form = await request.form()
        values = {"email": str(form.get("email", "")).strip().lower(), "name": str(form.get("name", "")).strip()[:80]}
        password = str(form.get("password", ""))
        error = None
        if form.get("company"):                      # honeypot
            return RedirectResponse("/", status_code=303)
        if not auth.csrf_ok(request, form):
            error = "This form expired. Please try again."
        elif not signup_limit.allow(auth.client_ip(request)):
            error = "Too many new accounts from this network. Try again in an hour."
        elif not auth.EMAIL_RE.match(values["email"]):
            error = "Enter a valid email address."
        elif db.user(email=values["email"]):
            error = "There's already an account with that email. Sign in instead."
        elif not values["name"]:
            error = "Enter your name."
        else:
            error = auth.password_problem(password)
        if error:
            return render("auth.html", request, 400, mode="signup", next=nxt, values=values, error=error, providers=sso.providers())
        uid = db.create_user(values["email"], values["name"], auth.hash_password(password), auth.role_for_new_user(db, values["email"]))
        auth.sign_in(request, db.user(uid))
        return back(safe_next(str(form.get("next", "")), "/app"), "Welcome to Sourcebook.")

    async def sso_start(request: Request) -> Response:
        provider = request.path_params["provider"]
        nxt = safe_next(request.query_params.get("next", ""))
        try:
            url = sso.start(provider, f"{site_url(request)}/auth/callback", request.session, nxt)
        except sso.SsoError as exc:
            return render("auth.html", request, 400, mode="signin", next=nxt, values={}, error=str(exc), providers=sso.providers())
        return RedirectResponse(url, status_code=302)

    async def sso_callback(request: Request) -> Response:
        try:
            ident = await sso.finish(dict(request.query_params), f"{site_url(request)}/auth/callback", request.session)
        except sso.SsoError as exc:
            return render("auth.html", request, 400, mode="signin", next="/app", values={}, error=str(exc), providers=sso.providers())
        if not auth.EMAIL_RE.match(ident["email"]):
            return render("auth.html", request, 400, mode="signin", next="/app", values={}, error="Your sign-in provider didn't share an email address.", providers=sso.providers())
        user = db.identity_user(ident["provider"], ident["subject"])
        if not user:
            # A confirmed email that already has an account joins it; otherwise a new account without a password.
            user = db.user(email=ident["email"])
            if not user:
                if not signup_limit.allow(auth.client_ip(request)):
                    return render("auth.html", request, 429, mode="signin", next="/app", values={}, error="Too many new accounts from this network. Try again in an hour.", providers=sso.providers())
                uid = db.create_user(ident["email"], ident["name"][:80], "!sso", auth.role_for_new_user(db, ident["email"]))
                user = db.user(uid)
            db.link_identity(user["id"], ident["provider"], ident["subject"], ident["email"])
        if user["disabled"]:
            return render("auth.html", request, 403, mode="signin", next="/app", values={}, error="This account has been disabled.", providers=sso.providers())
        auth.sign_in(request, user)
        return back(safe_next(ident.get("next", "/app")), f"Signed in with {'Google' if ident['provider'] == 'google' else 'your Kenuxa Account'}.")

    async def signout(request: Request) -> Response:
        form = await request.form()
        if auth.csrf_ok(request, form):
            request.session.clear()
        return RedirectResponse("/", status_code=303)

    # ------------------------------------------------------------------ workspace
    async def app_home(request: Request) -> Response:
        user = auth.current_user(request)
        mine = db.datasets(status=None, owner=user["id"])
        lists = db.lists(user["id"])
        my_slugs = [d["slug"] for d in (db.datasets(status=None) if user["role"] == "admin" else mine)]
        open_corrections = len(db.corrections("open", None if user["role"] == "admin" else my_slugs))
        pending = len(db.datasets(status="review")) if user["role"] == "admin" else 0
        return render("app_home.html", request, mine=mine, lists=lists, jobs=db.jobs(user_id=user["id"], limit=6),
                      open_corrections=open_corrections, pending=pending, public=db.datasets())

    async def app_new(request: Request) -> Response:
        user = auth.current_user(request)
        if request.method == "GET":
            return render("app_new.html", request, values={"country": ""}, errors=[])
        form = dict(await request.form())
        if user["role"] != "admin" and len(db.datasets(status=None, owner=user["id"])) >= MAX_PAGES_PER_MEMBER:
            return render("app_new.html", request, 400, values=form, errors=[f"You can have up to {MAX_PAGES_PER_MEMBER} pages. Delete one to make another."])
        definition, errors = definition_from_form(form)
        if errors:
            return render("app_new.html", request, 400, values=form, errors=errors)
        slug = db.create_dataset(definition["slug"], definition["title"], definition["summary"], definition["country"], definition, user["id"])
        problem = queue_build(slug, user)
        return back(f"/app/pages/{slug}", problem or "Your page is building. You can leave this screen; it keeps going.", "warn" if problem else "ok")

    async def app_pages(request: Request) -> Response:
        user = auth.current_user(request)
        show_all = user["role"] == "admin" and request.query_params.get("all") == "1"
        pages = db.datasets(status=None) if show_all else db.datasets(status=None, owner=user["id"])
        owners = {u["id"]: u["name"] or u["email"] for u in db.users()} if show_all else {}
        return render("app_pages.html", request, pages=pages, show_all=show_all, owners=owners)

    async def app_page(request: Request) -> Response:
        user = auth.current_user(request)
        d = db.dataset(request.path_params["slug"])
        if not can_manage(d, user):
            return not_found(request)
        jobs = db.jobs(dataset=d["slug"], limit=10)
        owner = db.user(d["owner"]) if d.get("owner") else None
        n = len(db.entities(d["slug"]))
        return render("app_page.html", request, d=d, jobs=jobs, job=jobs[0] if jobs else None, owner=owner, n=n,
                      definition=json.loads(d["definition"] or "{}"), corrections=len(db.corrections("open", [d["slug"]])))

    async def app_page_edit(request: Request) -> Response:
        user = auth.current_user(request)
        d = db.dataset(request.path_params["slug"])
        if not can_manage(d, user):
            return not_found(request)
        if request.method == "GET":
            return render("app_new.html", request, values=form_from_definition(json.loads(d["definition"] or "{}")), errors=[], editing=d)
        form = dict(await request.form())
        definition, errors = definition_from_form(form)
        if errors:
            return render("app_new.html", request, 400, values=form, errors=errors, editing=d)
        merge_definition(definition, json.loads(d["definition"] or "{}"))
        db.update_definition(d["slug"], definition["title"], definition["summary"], definition["country"], definition)
        problem = queue_build(d["slug"], user) if form.get("rebuild") else None
        return back(f"/app/pages/{d['slug']}", problem or ("Saved. Rebuilding with the new settings." if form.get("rebuild") else "Saved."),
                    "warn" if problem else "ok")

    async def app_page_action(request: Request) -> Response:
        user = auth.current_user(request)
        d = db.dataset(request.path_params["slug"])
        action = request.path_params["action"]
        if not can_manage(d, user):
            return not_found(request)
        form = await request.form()
        url = f"/app/pages/{d['slug']}"
        if action == "build":
            problem = queue_build(d["slug"], user, "refresh" if d["status"] == "published" else "build")
            return back(url, problem or "Build started.", "warn" if problem else "ok")
        if action == "cancel":
            for j in db.jobs(dataset=d["slug"], status=("queued", "running")):
                db.cancel_job(j["id"])
            if d["status"] == "building" and not db.jobs(dataset=d["slug"], status=("running",)):
                db.set_status(d["slug"], "review" if db.entities(d["slug"]) else "draft")
            return back(url, "Stopping the build. Businesses already checked are kept.")
        if action == "delete":
            if str(form.get("confirm", "")).strip() != d["title"]:
                return back(url, "Type the page title exactly to delete it.", "warn")
            for j in db.jobs(dataset=d["slug"], status=("queued", "running")):
                db.cancel_job(j["id"])
            db.delete_dataset(d["slug"])
            return back("/app/pages", f"Deleted “{d['title']}”.")
        if action in ("publish", "reject", "unpublish") and user["role"] == "admin":
            note = str(form.get("note", ""))[:500]
            db.set_status(d["slug"], {"publish": "published", "reject": "rejected", "unpublish": "review"}[action], note)
            return back(url, {"publish": "Page is now public.", "reject": "Page marked as not approved.", "unpublish": "Page taken off the public site."}[action])
        if action == "submit" and d["status"] in ("draft", "rejected") and db.entities(d["slug"]):
            db.set_status(d["slug"], "review")
            return back(url, "Sent for review.")
        return back(url)

    async def app_job(request: Request) -> Response:
        user = auth.current_user(request)
        job = db.job(request.path_params["jid"])
        d = db.dataset(job["dataset"]) if job else None
        if not job or not can_manage(d, user):
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse({"id": job["id"], "status": job["status"], "label": JOB_LABEL.get(job["status"], job["status"]),
                             "log": job["log"][-20000:], "stats": json.loads(job["stats"] or "{}"),
                             "page_status": d["status"], "page_status_label": STATUS_LABEL.get(d["status"], d["status"]),
                             "count": len(db.entities(d["slug"]))})

    # shortlists
    async def app_lists(request: Request) -> Response:
        user = auth.current_user(request)
        if request.method == "POST":
            form = await request.form()
            lid = db.create_list(user["id"], str(form.get("name", "")))
            return back(f"/app/lists/{lid}", "Shortlist created.")
        return render("app_lists.html", request, lists=db.lists(user["id"]))

    async def app_list(request: Request) -> Response:
        user = auth.current_user(request)
        lid = request.path_params["lid"]
        lst = db.list_(lid, user["id"])
        if not lst:
            return not_found(request)
        items = db.list_items(lid)
        names = {d["slug"]: d["title"] for d in db.datasets(status=None)}
        return render("app_list.html", request, lst=lst, items=items, names=names)

    async def app_list_csv(request: Request) -> Response:
        user = auth.current_user(request)
        lst = db.list_(request.path_params["lid"], user["id"])
        if not lst:
            return not_found(request)
        base = site_url(request)
        records = [record(r, base, r["dataset"]) for r in db.list_items(lst["id"])]
        return csv_response(records, f"shortlist-{lst['id']}.csv", ("note",))

    async def app_list_action(request: Request) -> Response:
        user = auth.current_user(request)
        lid, action = request.path_params["lid"], request.path_params["action"]
        lst = db.list_(lid, user["id"])
        if not lst:
            return not_found(request)
        form = await request.form()
        if action == "rename":
            db.rename_list(lid, user["id"], str(form.get("name", "")))
            return back(f"/app/lists/{lid}", "Renamed.")
        if action == "delete":
            db.delete_list(lid, user["id"])
            return back("/app/lists", "Shortlist deleted.")
        if action == "remove":
            db.remove_from_list(lid, str(form.get("entity", "")))
            return back(f"/app/lists/{lid}", "Removed from the shortlist.")
        if action == "note":
            db.add_to_list(lid, str(form.get("entity", "")), str(form.get("note", "")))
            return back(f"/app/lists/{lid}", "Note saved.")
        return back(f"/app/lists/{lid}")

    async def app_save(request: Request) -> Response:
        user = auth.current_user(request)
        form = await request.form()
        entity_id = str(form.get("entity", ""))
        ds, _, es = entity_id.partition(":")
        e, d = db.entity(ds, es), db.dataset(ds)
        nxt = safe_next(str(form.get("next", "")), f"/d/{ds}/{es}")
        if not e or not can_view(d, user):
            return not_found(request)
        lid = form.get("list")
        if lid == "new" or not lid:
            lid = db.create_list(user["id"], str(form.get("new_name", "")) or "My shortlist")
        elif not db.list_(int(lid), user["id"]):
            return not_found(request)
        db.add_to_list(int(lid), e["id"])
        return back(nxt, f"Saved {e['name']} to your shortlist.")

    # corrections review
    def correction_scope(user: dict[str, Any]) -> list[str] | None:
        return None if user["role"] == "admin" else [d["slug"] for d in db.datasets(status=None, owner=user["id"])]

    async def app_corrections(request: Request) -> Response:
        user = auth.current_user(request)
        items = db.corrections("open", correction_scope(user))
        names = {}
        for c in items:
            if c["entity"]:
                ds, es = c["entity"].split(":", 1)
                ent = db.entity(ds, es)
                names[c["id"]] = (ent["name"], f"/d/{ds}/{es}") if ent else ("(removed)", "")
        return render("app_corrections.html", request, items=items, names=names)

    async def app_correction_review(request: Request) -> Response:
        user = auth.current_user(request)
        c = db.correction(request.path_params["cid"])
        scope = correction_scope(user)
        if not c or (scope is not None and c["dataset"] not in scope):
            return not_found(request)
        form = await request.form()
        approve = form.get("action") == "approve"
        db.review(c["id"], approve)
        db.reindex(c["dataset"])
        return back("/app/corrections", "Correction applied." if approve and c["kind"] != "remove" else
                    "Listing removed." if approve else "Correction rejected.")

    # admin
    async def app_admin(request: Request) -> Response:
        users = db.users()
        return render("app_admin.html", request, review=db.datasets(status="review"), users=users,
                      running=db.jobs(status=("queued", "running"), limit=50), owners={u["id"]: u for u in users})

    async def app_admin_user(request: Request) -> Response:
        me = auth.current_user(request)
        uid = request.path_params["uid"]
        target = db.user(uid)
        form = await request.form()
        if not target or uid == me["id"]:
            return back("/app/admin", "You can't change your own account here.", "warn")
        action = form.get("action")
        if action == "make_admin":
            db.update_user(uid, role="admin")
        elif action == "make_member":
            db.update_user(uid, role="member")
        elif action == "disable":
            db.update_user(uid, disabled=1)
        elif action == "enable":
            db.update_user(uid, disabled=0)
        return back("/app/admin", f"Updated {target['name'] or target['email']}.")

    # monitors and history
    MAX_MONITORS = int(os.environ.get("SOURCEBOOK_MAX_MONITORS", "10"))

    async def app_monitors(request: Request) -> Response:
        user = auth.current_user(request)
        if request.method == "POST":
            form = await request.form()
            slug, q = str(form.get("dataset", "")), str(form.get("q", ""))[:200]
            lens = str(form.get("lens", "mixed"))
            d = db.dataset(slug)
            if not d or d["status"] not in ("published", "discovered"):
                return not_found(request)
            mine = db.monitors(user["id"])
            if any(m["dataset"] == slug for m in mine):
                return back(f"/search?q={quote(q)}&lens={lens}", "You're already monitoring this search.")
            if len(mine) >= MAX_MONITORS and user["role"] != "admin":
                return back(f"/search?q={quote(q)}&lens={lens}", f"You can monitor up to {MAX_MONITORS} searches. Remove one first.", "warn")
            db.add_monitor(user["id"], q, slug, lens if lens in leadmod.LENSES else "mixed")
            return back(f"/search?q={quote(q)}&lens={lens}", "Monitoring this search. Sourcebook re-checks it every day and counts new businesses for you.")
        return render("app_monitors.html", request, monitors=db.monitors(user["id"]), history=db.search_history(user["id"]),
                      max_monitors=MAX_MONITORS, LENSES=leadmod.LENSES)

    async def app_monitor_action(request: Request) -> Response:
        user = auth.current_user(request)
        m = db.monitor(request.path_params["mid"], user["id"])
        if not m:
            return not_found(request)
        if request.path_params["action"] == "delete":
            db.delete_monitor(m["id"], user["id"])
            return back("/app/monitors", "Monitor removed.")
        return back("/app/monitors")

    async def app_monitor_open(request: Request) -> Response:
        user = auth.current_user(request)
        m = db.monitor(request.path_params["mid"], user["id"])
        if not m:
            return not_found(request)
        db.touch_monitor(m["id"], seen_at=time.time())
        return RedirectResponse(f"/search?q={quote(m['q'])}&lens={m['lens']}", status_code=303)

    # crawler
    async def app_crawler(request: Request) -> Response:
        settings = discover.crawler_settings(db)
        days = dict(db.daily_new(14))
        import datetime as _dt
        today = _dt.datetime.now(timezone.utc).date()
        series = [((today - _dt.timedelta(days=i)).isoformat(), days.get((today - _dt.timedelta(days=i)).isoformat(), 0)) for i in range(13, -1, -1)]
        last_tick = float(db.meta("crawler_last_tick", "0") or 0)
        return render("app_crawler.html", request, settings=settings, targets=db.targets(), series=series,
                      peak=max([n for _, n in series] + [settings["daily_target"], 1]),
                      today=db.new_entities_since(discover.today_start()), total=db.entity_count(),
                      discovered=sorted(db.datasets(status="discovered"), key=lambda d: d["built_at"] or 0, reverse=True)[:30],
                      popular=db.popular_searches(), last_tick=last_tick, running=db.jobs(status=("queued", "running"), limit=50),
                      web_search=__import__("sourcebook.collect.websearch", fromlist=["available"]).available(),
                      interval=runner.crawl_interval, country_name=country_name, coverage=discover.world_coverage(db),
                      world_types=len(discover.world_categories()))

    async def app_crawler_action(request: Request) -> Response:
        me = auth.current_user(request)
        form = await request.form()
        action = request.path_params["action"]
        url = "/app/admin/crawler"
        if action == "settings":
            db.set_meta("crawler_enabled", "1" if form.get("enabled") else "0")
            db.set_meta("crawler_world", "1" if form.get("world") else "0")
            try:
                db.set_meta("crawler_daily_target", str(max(10, min(20000, int(form.get("daily_target", 500))))))
                db.set_meta("crawler_per_run", str(max(1, min(20, int(form.get("per_run", 4))))))
            except ValueError:
                return back(url, "Enter whole numbers for the target and topics per hour.", "warn")
            return back(url, "Crawler settings saved.")
        if action == "add":
            what, country = str(form.get("what", "")).strip(), str(form.get("country", "")).upper()
            definition, errors = definition_from_form({"what": what, "country": country, "keywords": str(form.get("keywords", ""))})
            if errors:
                return back(url, " ".join(errors), "warn")
            try:
                every = max(1.0, min(365.0, float(form.get("every_days", 14))))
            except ValueError:
                every = 14.0
            tid = db.add_target(what, country, str(form.get("keywords", "")), str(form.get("products", "")), every, me["id"])
            return back(url, f"Added “{definition['title']}”." if tid else "That topic is already on the list.", "ok" if tid else "warn")
        if action == "starter":
            n = discover.load_starter_targets(db, me["id"])
            return back(url, f"Added {n} starter topics." if n else "The starter topics are already on the list.")
        if action == "run":
            queued = discover.crawl_tick(db, force=True)
            return back(url, f"Queued {len(queued)} topic{'s' if len(queued) != 1 else ''}." if queued else "Nothing is due, and no pages need refreshing.")
        if action == "from-search":
            what, country = str(form.get("what", "")), str(form.get("country", ""))
            tid = db.add_target(what, country, created_by=me["id"])
            return back(url, "Added to the crawl list." if tid else "That topic is already on the list.")
        if action.startswith("t-"):
            _, tid, op = action.split("-", 2)
            t = db.target(int(tid))
            if not t:
                return not_found(request)
            if op == "toggle":
                db.update_target(t["id"], enabled=0 if t["enabled"] else 1)
            elif op == "delete":
                db.delete_target(t["id"])
            elif op == "now":
                db.update_target(t["id"], last_run=None)
                discover.crawl_tick(db, force=True)
            return back(url, {"toggle": "Updated.", "delete": "Topic removed. Its page stays.", "now": "Queued."}.get(op, "Done."))
        return back(url)

    # account
    async def app_account(request: Request) -> Response:
        user = auth.current_user(request)
        if request.method == "GET":
            return render("app_account.html", request, identities=db.identities(user["id"]), has_password=not user["password"].startswith("!"))
        form = await request.form()
        action = form.get("action")
        if action == "profile":
            db.update_user(user["id"], name=str(form.get("name", "")).strip()[:80] or user["name"])
            return back("/app/account", "Saved.")
        if action == "password":
            if not user["password"].startswith("!") and not auth.check_password(str(form.get("current", "")), user["password"]):
                return back("/app/account", "Your current password isn't right.", "warn")
            problem = auth.password_problem(str(form.get("new", "")))
            if problem:
                return back("/app/account", problem, "warn")
            db.update_user(user["id"], password=auth.hash_password(str(form.get("new", ""))))
            auth.sign_in(request, db.user(user["id"]))
            return back("/app/account", "Password changed. Other devices have been signed out.")
        if action == "delete":
            if not user["password"].startswith("!") and not auth.check_password(str(form.get("current", "")), user["password"]):
                return back("/app/account", "Enter your password to delete your account.", "warn")
            if user["role"] == "admin" and sum(1 for u in db.users() if u["role"] == "admin") == 1:
                return back("/app/account", "You're the only admin. Make someone else an admin first.", "warn")
            db.delete_user(user["id"])
            request.session.clear()
            return RedirectResponse("/", status_code=303)
        return back("/app/account")

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette):
        if run_jobs:
            await runner.start()
        yield
        if run_jobs:
            await runner.stop()

    def database_page(fn):
        @wraps(fn)
        def wrapped(request):
            with db.session():
                return fn(request)
        return wrapped

    home,search,search_live,dataset,entity,opportunities,api_datasets,coverage_page = [database_page(fn) for fn in
        (home,search,search_live,dataset,entity,opportunities,api_datasets,coverage_page)]

    routes = [
        Route("/", home), Route("/coverage", coverage_page),
        Route("/search", search), Route("/search/live/{slug}", search_live), Route("/search/run/{slug}", search_run, methods=["POST"]),
        Route("/search/source/{slug}/{source}", search_source, methods=["POST"]), Route("/search/start", search_start, methods=["POST"]), Route("/search/export/{slug}.csv", search_export),
        Route("/opportunities", opportunities), Route("/opportunities.csv", opportunities_csv), Route("/api/datasets", api_datasets),
        *invest_web.routes(db, render, message, back, login_required, site_url, country_name),
        Route("/api", api_docs), Route("/developers", lambda r: RedirectResponse("/api", status_code=301)), *apimod.routes(db, site_url, can_view),
        Route("/signin", signin, methods=["GET", "POST"]), Route("/signup", signup, methods=["GET", "POST"]),
        Route("/signout", signout, methods=["POST"]),
        Route("/auth/callback", sso_callback), Route("/auth/{provider:str}", sso_start),
        Route("/app", login_required(app_home)),
        Route("/app/new", login_required(app_new), methods=["GET", "POST"]),
        Route("/app/pages", login_required(app_pages)),
        Route("/app/pages/{slug}", login_required(app_page)),
        Route("/app/pages/{slug}/edit", login_required(app_page_edit), methods=["GET", "POST"]),
        Route("/app/pages/{slug}/{action}", login_required(app_page_action), methods=["POST"]),
        Route("/app/jobs/{jid:int}", login_required(app_job)),
        Route("/app/lists", login_required(app_lists), methods=["GET", "POST"]),
        Route("/app/lists/save", login_required(app_save), methods=["POST"]),
        Route("/app/lists/{lid:int}", login_required(app_list)),
        Route("/app/lists/{lid:int}.csv", login_required(app_list_csv)),
        Route("/app/lists/{lid:int}/{action}", login_required(app_list_action), methods=["POST"]),
        Route("/app/corrections", login_required(app_corrections)),
        Route("/app/corrections/{cid:int}", login_required(app_correction_review), methods=["POST"]),
        Route("/app/admin", admin_required(app_admin)),
        Route("/app/admin/users/{uid:int}", admin_required(app_admin_user), methods=["POST"]),
        Route("/app/admin/crawler", admin_required(app_crawler)),
        Route("/app/admin/crawler/{action}", admin_required(app_crawler_action), methods=["POST"]),
        Route("/app/account", login_required(app_account), methods=["GET", "POST"]),
        Route("/app/monitors", login_required(app_monitors), methods=["GET", "POST"]),
        Route("/app/monitors/{mid:int}", login_required(app_monitor_open)),
        Route("/app/monitors/{mid:int}/{action}", login_required(app_monitor_action), methods=["POST"]),
        Route("/d/{slug}", dataset), Route("/d/{slug}/{entity}", entity),
        Route("/d/{slug}/{entity}/correct", correct, methods=["POST"]),
        Route("/d/{slug}/{entity}/timeline", timeline), Route("/d/{slug}/{entity}/timeline/{action:str}", timeline, methods=["POST"]),
        Route("/d/{slug}/{entity}/timeline-add", login_required(timeline_add), methods=["POST"]),
        Route("/d/{slug}/{entity}/timeline-hide/{event_id:int}", login_required(timeline_add), methods=["POST"]),
        Route("/trends", trends), Route("/api/trends", trends), Route("/news", newsfeed), Route("/api/news", newsfeed),
        Route("/d/{slug}/{entity}/community/{action}", login_required(community), methods=["POST"]),
        Route("/csrf", csrf_endpoint), Route("/robots.txt", robots), Route("/sitemap.xml", sitemap), Route("/sitemap/{slug:str}.xml", sitemap_part),
        Mount("/static", CachedStatic(directory=HERE / "static"), name="static"),
    ]
    secure = os.environ.get("SOURCEBOOK_PUBLIC_URL", "").startswith("https://")
    middleware = [Middleware(SessionMiddleware, secret_key=auth.session_secret(db), session_cookie="sourcebook",
                             max_age=60 * 60 * 24 * 30, same_site="lax", https_only=secure)]
    app = Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
    app.state.db = db
    app.state.runner = runner
    return app

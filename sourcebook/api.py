"""Sourcebook public API, version 1. Read-only JSON, no key needed, open to any website (CORS).

Every response has the same shape:
  {"data": ..., "meta": {"page", "per_page", "total", "next"}?, "links": {...}?, "licence": "..."}
Errors:  {"error": {"code": "not_found", "message": "..."}} with the matching HTTP status.
Docs for people: /api.  Machine-readable: /api/openapi.json.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Callable
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import auth
from .collect.news import KINDS
from .db import DB
from .pages import country_name, countries

VERSION = "1.0"
MAX_PER_PAGE = 100
LICENCE = ("Facts link to their sources. Places: Overture Maps Foundation (CC0 / CDLA-Permissive-2.0 / Apache-2.0). "
           "Map data: OpenStreetMap contributors (ODbL). Company records: GLEIF (CC0). News: headlines and links only (GDELT). "
           "Credit “Sourcebook” and link to the business's profile when you show this data.")
CONTACT_FIELDS = ("phone", "email", "whatsapp", "telegram", "website", "facebook", "instagram", "linkedin", "x", "address")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def routes(db: DB, site_url: Callable[[Request], str], can_view: Callable[[Any, Any], bool]) -> list[Route]:
    limit = auth.RateLimit(int(os.environ.get("SOURCEBOOK_API_PER_MINUTE", "120")), 60)
    cache: dict[str, tuple[float, Any]] = {}

    def cached(key: str, seconds: float, fn: Callable[[], Any]) -> Any:
        hit = cache.get(key)
        if hit and time.time() - hit[0] < seconds:
            return hit[1]
        val = fn()
        if len(cache) > 500:
            cache.clear()
        cache[key] = (time.time(), val)
        return val

    def ok(request: Request, data: Any, meta: dict | None = None, links: dict | None = None, cache_s: int = 60) -> JSONResponse:
        body: dict[str, Any] = {"data": data}
        if meta is not None:
            body["meta"] = meta
        if links:
            body["links"] = links
        body["licence"] = LICENCE
        return JSONResponse(body, headers={"Cache-Control": f"public, max-age={cache_s}, s-maxage={cache_s}, stale-while-revalidate=300"})

    def int_param(request: Request, name: str, default: int, lo: int, hi: int) -> int:
        raw = request.query_params.get(name)
        if raw in (None, ""):
            return default
        try:
            v = int(raw)
        except ValueError:
            raise ApiError(400, "bad_parameter", f"“{name}” must be a whole number.") from None
        if not lo <= v <= hi:
            raise ApiError(400, "bad_parameter", f"“{name}” must be between {lo} and {hi}.")
        return v

    def country_param(request: Request, name: str = "country") -> str:
        c = request.query_params.get(name, "").strip().upper()
        if c and c not in dict(countries()):
            raise ApiError(400, "bad_parameter", f"“{name}” must be a two-letter country code such as GH, NG, KE or US. See /api/v1/countries.")
        return c

    def paging(request: Request, total: int, page: int, per_page: int) -> tuple[dict, dict]:
        pages = max(1, -(-total // per_page)) if total else 0
        base = site_url(request) + request.url.path
        q = dict(request.query_params)
        def at(n: int) -> str:
            return base + "?" + urlencode({**q, "page": n, "per_page": per_page})
        links = {"self": at(page)}
        if page < pages:
            links["next"] = at(page + 1)
        if page > 1:
            links["prev"] = at(page - 1)
        return {"page": page, "per_page": per_page, "total": total, "pages": pages}, links

    def business_summary(r: dict[str, Any], base: str) -> dict[str, Any]:
        return {"id": r.get("entity") or r.get("id"), "name": r["name"], "category": (r.get("products") or [None])[0],
                "categories": r.get("products") or [], "city": r.get("city") or None, "region": r.get("region") or None,
                "country": r.get("country"), "website": r.get("website") or None, "phone": r.get("phone") or None,
                "email": r.get("email") or None, "whatsapp": r.get("whatsapp") or None,
                "rating": r.get("rating"), "reviews": int(r.get("reviews") or 0), "recommend_score": int(r.get("score") or 0),
                "location": {"lat": r["lat"], "lon": r["lon"]} if r.get("lat") is not None and r.get("lon") is not None else None,
                "url": f"{base}/d/{r['dataset']}/{r['slug']}",
                "api_url": f"{base}/api/v1/businesses/{r['dataset']}/{r['slug']}"}

    def visible(slug: str) -> dict[str, Any]:
        d = db.dataset(slug)
        if not can_view(d, None):
            raise ApiError(404, "not_found", "No published dataset has that slug. See /api/v1/datasets.")
        return d

    def event_out(ev: dict[str, Any]) -> dict[str, Any]:
        return {"date": time.strftime("%Y-%m-%d", time.gmtime(ev["happened_at"])), "kind": ev["kind"],
                "kind_label": KINDS.get(ev["kind"], (ev["kind"],))[0], "headline": ev["title"], "url": ev["url"],
                "publisher": ev.get("publisher") or None, "source": ev["source"]}

    # ---------------------------------------------------------------------------------------------- endpoints
    async def index(request: Request) -> Response:
        base = site_url(request)
        return ok(request, {"name": "Sourcebook API", "version": VERSION, "docs": f"{base}/api", "openapi": f"{base}/api/openapi.json",
                            "endpoints": {k: f"{base}/api/v1/{v}" for k, v in [
                                ("search", "search?q=pharmacies&country=GH"), ("business", "businesses/{dataset}/{slug}"),
                                ("timeline", "businesses/{dataset}/{slug}/timeline"), ("datasets", "datasets"),
                                ("dataset_businesses", "datasets/{slug}/businesses"), ("countries", "countries"),
                                ("news", "news"), ("trends", "trends"), ("stats", "stats")]}})

    async def search(request: Request) -> Response:
        q = " ".join(request.query_params.get("q", "").split())[:200]
        if not q:
            raise ApiError(400, "missing_parameter", "Add q, the words to search for, e.g. ?q=pharmacies.")
        country = country_param(request)
        page, per_page = int_param(request, "page", 1, 1, 200), int_param(request, "per_page", 25, 1, MAX_PER_PAGE)
        found = db.search_page(q, country=country or None, page=page, per_page=per_page)
        base = site_url(request)
        meta, links = paging(request, found["total"], page, per_page)
        meta.update(query=q, country=country or None, matched_all_words=not found["relaxed"],
                    by_country=[{"country": c["code"], "name": country_name(c["code"]), "count": c["n"]} for c in found["countries"][:50]])
        return ok(request, [business_summary(r, base) for r in found["rows"]], meta, links)

    async def business(request: Request) -> Response:
        slug, eslug = request.path_params["dataset"], request.path_params["slug"]
        d = visible(slug)
        e = db.entity(slug, eslug)
        if not e:
            raise ApiError(404, "not_found", "No business with that slug in this dataset.")
        base = site_url(request)
        fb = db.feedback(e["id"])
        contacts: dict[str, list[dict[str, Any]]] = {}
        for f in e["facts"]:
            if f["field"] in CONTACT_FIELDS:
                contacts.setdefault(f["field"], [])
                if not any(x["value"] == f["value"] for x in contacts[f["field"]]):
                    contacts[f["field"]].append({"value": f["value"], "source": f["source_url"],
                                                 "checked": time.strftime("%Y-%m-%d", time.gmtime(f["observed_at"])) if f.get("observed_at") else None})
        tl = db.event_summary(e["id"])
        data = {"id": e["id"], "name": e["name"], "category": (e["products"] or [None])[0], "categories": e["products"],
                "description": e.get("description") or None, "city": e.get("city") or None, "region": e.get("region") or None,
                "country": d.get("country"), "country_name": country_name(d["country"]) if d.get("country") else None,
                "website": e.get("website") or None, "contacts": contacts,
                "location": {"lat": e["lat"], "lon": e["lon"]} if e.get("lat") is not None and e.get("lon") is not None else None,
                "community": {"rating": fb["rating"], "reviews": fb["count"], "recommend_score": fb["score"], "votes": fb["votes"],
                              "latest_reviews": [{"rating": r["rating"], "text": r["body"], "date": time.strftime("%Y-%m-%d", time.gmtime(r["updated_at"]))}
                                                 for r in fb["reviews"][:10]]},
                "timeline": {"entries": tl["total"], "last_30_days": tl["last30"], "previous_30_days": tl["prev30"], "by_kind": tl["kinds"],
                             "latest": [event_out(ev) for ev in db.events(e["id"], limit=5)]},
                "dataset": {"slug": d["slug"], "title": d["title"]}, "sources": sorted({f["source_url"] for f in e["facts"] if f.get("source_url")})[:30],
                "url": f"{base}/d/{slug}/{eslug}"}
        return ok(request, data, links={"self": f"{base}/api/v1/businesses/{slug}/{eslug}", "timeline": f"{base}/api/v1/businesses/{slug}/{eslug}/timeline",
                                        "html": data["url"]})

    async def business_timeline(request: Request) -> Response:
        slug, eslug = request.path_params["dataset"], request.path_params["slug"]
        visible(slug)
        e = db.entity(slug, eslug)
        if not e:
            raise ApiError(404, "not_found", "No business with that slug in this dataset.")
        kind = request.query_params.get("kind", "")
        if kind and kind not in KINDS:
            raise ApiError(400, "bad_parameter", "“kind” must be one of: " + ", ".join(KINDS) + ".")
        lim = int_param(request, "limit", 100, 1, 500)
        evs = db.events(e["id"], kind or None, limit=lim)
        tl = db.event_summary(e["id"])
        return ok(request, [event_out(ev) for ev in evs],
                  {"business": e["name"], "total": tl["total"], "by_kind": tl["kinds"], "last_checked": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(tl["checked_at"])) if tl["checked_at"] else None},
                  {"business": f"{site_url(request)}/api/v1/businesses/{slug}/{eslug}"})

    async def datasets(request: Request) -> Response:
        country = country_param(request)
        base = site_url(request)
        rows = [d for d in cached("datasets", 60, db.datasets) if not country or d.get("country") == country]
        return ok(request, [{"slug": d["slug"], "title": d["title"], "country": d.get("country"), "count": d["n"],
                             "url": f"{base}/d/{d['slug']}", "businesses": f"{base}/api/v1/datasets/{d['slug']}/businesses",
                             "download_json": f"{base}/d/{d['slug']}.json", "download_csv": f"{base}/d/{d['slug']}.csv"} for d in rows],
                  {"total": len(rows)})

    async def dataset_businesses(request: Request) -> Response:
        d = visible(request.path_params["slug"])
        page, per_page = int_param(request, "page", 1, 1, 10000), int_param(request, "per_page", 50, 1, MAX_PER_PAGE)
        rows, total = db.entities_page(d["slug"], (page - 1) * per_page, per_page)
        base = site_url(request)
        out = []
        for r in rows:
            c = r.get("contacts") or {}
            first = lambda k: (c.get(k) or [{}])[0].get("value")
            out.append({**business_summary({**r, "country": d.get("country"), "phone": first("phone"), "email": first("email"),
                                            "whatsapp": first("whatsapp")}, base), "id": r["id"]})
        meta, links = paging(request, total, page, per_page)
        meta["dataset"] = {"slug": d["slug"], "title": d["title"], "country": d.get("country")}
        return ok(request, out, meta, links)

    async def countries_ep(request: Request) -> Response:
        def build() -> list[dict[str, Any]]:
            by: dict[str, int] = {}
            for d in db.datasets():
                if d.get("country"):
                    by[d["country"]] = by.get(d["country"], 0) + d["n"]
            return [{"code": c, "name": n, "businesses": by.get(c, 0)} for c, n in countries()]
        rows = cached("countries", 300, build)
        if request.query_params.get("with_data") == "1":
            rows = [r for r in rows if r["businesses"]]
        return ok(request, rows, {"total": len(rows)}, cache_s=300)

    async def news(request: Request) -> Response:
        kind = request.query_params.get("kind", "")
        if kind and kind not in KINDS:
            raise ApiError(400, "bad_parameter", "“kind” must be one of: " + ", ".join(KINDS) + ".")
        page, per_page = int_param(request, "page", 1, 1, 100), int_param(request, "per_page", 50, 1, MAX_PER_PAGE)
        q = " ".join(request.query_params.get("q", "").split())[:80]
        st = db.stream(kind or None, request.query_params.get("from") or None, request.query_params.get("listed") == "1", q, page, per_page)
        base = site_url(request)
        meta, links = paging(request, st["total"], page, per_page)
        meta.update(by_kind=st["kinds"], kept_days=7)
        data = [{"date": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(r["happened_at"])), "kind": r["kind"], "headline": r["title"], "url": r["url"],
                 "publisher": r["publisher"] or None, "outlet_country": r["source_country"] or None, "language": r["lang"] or None,
                 "businesses": [{"name": co["name"], "api_url": f"{base}/api/v1/businesses/{co['dataset']}/{co['slug']}"} for co in r["companies"]]}
                for r in st["rows"]]
        return ok(request, data, meta, links)

    async def trends(request: Request) -> Response:
        country = country_param(request)
        kind = request.query_params.get("kind", "")
        if kind and kind not in KINDS:
            raise ApiError(400, "bad_parameter", "“kind” must be one of: " + ", ".join(KINDS) + ".")
        days = int_param(request, "days", 90, 1, 365)
        category = " ".join(request.query_params.get("category", "").split())[:40]
        t = cached(f"trends|{country}|{kind}|{category}|{days}", 300, lambda: db.trends(country or None, kind or None, days, category or None))
        base = site_url(request)
        data = {"events": t["total"], "businesses_with_news": t["companies"], "by_kind": t["by_kind"],
                "weekly": [{"week_start": time.strftime("%Y-%m-%d", time.gmtime(w["start"])), "events": w["n"], "by_kind": w["kinds"]} for w in t["weeks"]],
                "most_in_the_news": [{"name": m["name"], "category": (m["products"] or [None])[0], "country": m["country"], "this_week": m["week"],
                                      "previous_week": m["prev"], "legal_or_cutbacks": int(m["negative"] or 0), "in_period": int(m["total"]),
                                      "api_url": f"{base}/api/v1/businesses/{m['dataset']}/{m['slug']}"} for m in t["movers"]],
                "latest": [{**event_out(ev), "business": ev["name"], "api_url": f"{base}/api/v1/businesses/{ev['dataset']}/{ev['slug']}"} for ev in t["latest"][:30]]}
        return ok(request, data, {"country": country or None, "kind": kind or None, "category": category or None, "days": days}, cache_s=300)

    async def stats(request: Request) -> Response:
        def build() -> dict[str, Any]:
            sets = db.datasets()
            from .discover import today_start
            return {"businesses": db.entity_count(), "added_today": db.new_entities_since(today_start()),
                    "countries": len({d["country"] for d in sets if d.get("country") and d["n"]}), "datasets": len(sets),
                    "news_this_week": db.stream(per_page=1)["total"],
                    "last_news_update": json.loads(db.meta("news_monitor_last", "{}") or "{}").get("at")}
        return ok(request, cached("stats", 60, build))

    async def openapi(request: Request) -> Response:
        return JSONResponse(spec(site_url(request)), headers={"Cache-Control": "public, max-age=3600"})

    def wrap(fn: Callable) -> Callable:
        async def handler(request: Request) -> Response:
            cors = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, OPTIONS", "Access-Control-Allow-Headers": "Content-Type",
                    "X-Sourcebook-API": VERSION}
            if request.method == "OPTIONS":
                return Response(status_code=204, headers={**cors, "Access-Control-Max-Age": "86400"})
            if not limit.allow(auth.client_ip(request)):
                r: Response = JSONResponse({"error": {"code": "rate_limited", "message": "Too many requests: up to 120 a minute per address. Wait a minute and try again."}},
                                           status_code=429, headers={"Retry-After": "60"})
            else:
                try:
                    r = await fn(request)
                except ApiError as e:
                    r = JSONResponse({"error": {"code": e.code, "message": e.message}}, status_code=e.status)
                except Exception:  # noqa: BLE001 - never leak a stack trace through the API
                    r = JSONResponse({"error": {"code": "server_error", "message": "Something went wrong on our side. Try again shortly."}}, status_code=500)
            r.headers.update(cors)
            return r
        return handler

    m = ["GET", "OPTIONS"]
    return [
        Route("/api/v1", wrap(index), methods=m), Route("/api/v1/search", wrap(search), methods=m),
        Route("/api/v1/businesses/{dataset}/{slug}", wrap(business), methods=m),
        Route("/api/v1/businesses/{dataset}/{slug}/timeline", wrap(business_timeline), methods=m),
        Route("/api/v1/datasets", wrap(datasets), methods=m), Route("/api/v1/datasets/{slug}/businesses", wrap(dataset_businesses), methods=m),
        Route("/api/v1/countries", wrap(countries_ep), methods=m), Route("/api/v1/news", wrap(news), methods=m),
        Route("/api/v1/trends", wrap(trends), methods=m), Route("/api/v1/stats", wrap(stats), methods=m),
        Route("/api/openapi.json", wrap(openapi), methods=m),
    ]


def spec(base: str) -> dict[str, Any]:
    """OpenAPI 3.1 description, for Postman, Insomnia and code generators."""
    def p(name: str, desc: str, typ: str = "string", required: bool = False, where: str = "query", example: Any = None) -> dict:
        d = {"name": name, "in": where, "required": required or where == "path", "description": desc, "schema": {"type": typ}}
        if example is not None:
            d["example"] = example
        return d
    page = [p("page", "Page number, from 1.", "integer", example=1), p("per_page", f"Results per page, up to {MAX_PER_PAGE}.", "integer", example=25)]
    kinds = list(KINDS)
    def op(summary: str, desc: str, params: list, tag: str) -> dict:
        return {"get": {"summary": summary, "description": desc, "tags": [tag], "parameters": params,
                        "responses": {"200": {"description": "OK: {data, meta?, links?, licence}"},
                                      "400": {"description": "A parameter is missing or wrong: {error: {code, message}}"},
                                      "404": {"description": "Not found"}, "429": {"description": "More than 120 requests a minute from one address"}}}}
    biz = [p("dataset", "Dataset slug, e.g. businesses-gh", where="path"), p("slug", "Business slug from search results", where="path")]
    return {"openapi": "3.1.0",
            "info": {"title": "Sourcebook API", "version": VERSION, "description": "Read-only data about businesses worldwide: search, profiles with sourced contacts, community ratings, company timelines (news, press releases, events), business news and trends. No key needed. " + LICENCE},
            "servers": [{"url": base}],
            "paths": {
                "/api/v1/search": op("Search businesses", "Words are matched by meaning (plurals and similar words); all words must match, else any.", [p("q", "What to look for", required=True, example="pharmacies"), p("country", "Two-letter country code", example="GH"), *page], "Businesses"),
                "/api/v1/businesses/{dataset}/{slug}": op("One business", "Contacts with their sources, location, community rating, timeline summary.", biz, "Businesses"),
                "/api/v1/businesses/{dataset}/{slug}/timeline": op("A business's timeline", "News, press releases, events and key dates, newest first.", [*biz, p("kind", "Only this kind: " + ", ".join(kinds)), p("limit", "Most entries, up to 500", "integer")], "Timelines & news"),
                "/api/v1/datasets": op("Datasets", "Every published page of businesses, e.g. one per country.", [p("country", "Two-letter country code")], "Datasets"),
                "/api/v1/datasets/{slug}/businesses": op("Businesses in a dataset", "Page through a whole dataset.", [p("slug", "Dataset slug", where="path"), *page], "Datasets"),
                "/api/v1/countries": op("Countries", "Every country with how many businesses Sourcebook has.", [p("with_data", "1 = only countries with businesses")], "Datasets"),
                "/api/v1/news": op("Business news worldwide", "The last 7 days of business stories, refreshed hourly.", [p("kind", "Only this kind"), p("q", "Words in the headline"), p("listed", "1 = only stories naming a business on Sourcebook"), *page], "Timelines & news"),
                "/api/v1/trends": op("Trends", "Events by week and kind, most-covered businesses, latest events.", [p("country", "Two-letter country code"), p("kind", "Only this kind"), p("category", "Sector words, e.g. bank"), p("days", "Period in days, up to 365", "integer")], "Timelines & news"),
                "/api/v1/stats": op("Totals", "How many businesses, countries and news stories.", [], "About"),
            }}

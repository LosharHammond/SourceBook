"""Pages and API for the investment marketplace (see invest.py)."""
from __future__ import annotations

from typing import Any, Callable

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import auth
from . import invest as iv
from .pages import countries


def routes(db: Any, render: Callable, message: Callable, back: Callable, login_required: Callable,
           site_url: Callable, country_name: Callable) -> list[Route]:
    names = dict(countries())
    common = {"SECTORS": iv.SECTORS, "STAGES": iv.STAGES, "INSTRUMENTS": iv.INSTRUMENTS, "KINDS": iv.INVESTOR_KINDS,
              "LABEL": iv.LABEL, "usd": iv.fmt_usd, "country_name": country_name, "COUNTRY_LIST": countries()}

    def page(name: str, request: Request, status: int = 200, **ctx: Any) -> Response:
        return render(name, request, status, **common, **ctx)

    def visible(row: dict | None, user: dict | None) -> bool:
        return bool(row) and (row["status"] == "open" or bool(user) and (user["role"] == "admin" or user["id"] == row["user_id"]))

    def money_param(request: Request, name: str) -> float | None:
        try:
            return iv.money(request.query_params.get(name), name, required=False)
        except iv.Invalid:
            return None

    def int_param(request: Request, name: str, default: int = 1) -> int:
        try:
            return max(1, min(500, int(request.query_params.get(name, default))))
        except ValueError:
            return default

    # ------------------------------------------------------------------ browse
    def hub(request: Request) -> Response:
        user = auth.current_user(request)
        tab = "investors" if request.query_params.get("tab") == "investors" else "raises"
        f = {k: request.query_params.get(k, "").strip()[:80] for k in ("sector", "in", "stage", "kind", "instrument", "q", "amount")}
        f["in"] = f["in"].upper() if f["in"].upper() in names else ""
        pg = int_param(request, "page")
        per = 24
        if tab == "raises":
            rows, total = iv.raises(db, sector=f["sector"] if f["sector"] in iv.SECTOR_KEYS else "", country=f["in"],
                                    stage=f["stage"] if f["stage"] in iv.STAGE_KEYS else "",
                                    instrument=f["instrument"] if f["instrument"] in iv.INSTRUMENT_KEYS else "",
                                    q=f["q"], max_usd=money_param(request, "amount"), limit=per, offset=(pg - 1) * per)
        else:
            rows, total = iv.investors(db, sector=f["sector"] if f["sector"] in iv.SECTOR_KEYS else "", country=f["in"],
                                       stage=f["stage"] if f["stage"] in iv.STAGE_KEYS else "",
                                       kind=f["kind"] if f["kind"] in iv.KIND_KEYS else "",
                                       q=f["q"], ticket_usd=money_param(request, "amount"), limit=per, offset=(pg - 1) * per)
        mine = None
        if user:
            mine = {"raises": iv.raises(db, user_id=user["id"], status="", limit=20)[0],
                    "investors": iv.investors(db, user_id=user["id"], status="", limit=10)[0],
                    "pending": iv.pending_count(db, user["id"])}
        from urllib.parse import urlencode
        query = urlencode({**({"tab": "investors"} if tab == "investors" else {}), **{k: v for k, v in f.items() if v}})
        return page("invest.html", request, tab=tab, rows=rows, total=total, f=f, page=pg, pages=max(1, -(-total // per)),
                    stats=iv.stats(db), mine=mine, query=query)

    def raise_page(request: Request) -> Response:
        user = auth.current_user(request)
        r = iv.get_raise(db, request.path_params["rid"])
        if not visible(r, user):
            return message(request, 404, "Listing not found", "This listing was closed or removed.")
        own = bool(user) and user["id"] == r["user_id"]
        my_investors = iv.investors(db, user_id=user["id"], limit=10)[0] if user and not own else []
        links = {}
        if user:
            for inv in my_investors:
                links[inv["id"]] = iv.connection(db, user["id"], r["id"], inv["id"])
        matches = iv.matches_for_raise(db, r) if own else []
        sent = {m[2]["id"]: iv.connection(db, user["id"], r["id"], m[2]["id"]) for m in matches} if own else {}
        return page("invest_request.html", request, r=r, own=own, my_investors=my_investors, links=links, matches=matches, sent=sent)

    def investor_page(request: Request) -> Response:
        user = auth.current_user(request)
        inv = iv.get_investor(db, request.path_params["iid"])
        if not visible(inv, user):
            return message(request, 404, "Investor not found", "This investor profile was closed or removed.")
        own = bool(user) and user["id"] == inv["user_id"]
        my_raises = iv.raises(db, user_id=user["id"], limit=10)[0] if user and not own else []
        links = {r["id"]: iv.connection(db, user["id"], r["id"], inv["id"]) for r in my_raises} if user else {}
        fits = {r["id"]: iv.score(r, inv) for r in my_raises}
        matches = iv.matches_for_investor(db, inv) if own else []
        sent = {m[2]["id"]: iv.connection(db, user["id"], m[2]["id"], inv["id"]) for m in matches} if own else {}
        return page("invest_investor.html", request, inv=inv, own=own, my_raises=my_raises, links=links, fits=fits,
                    matches=matches, sent=sent)

    # ------------------------------------------------------------------ create / edit
    async def raise_form(request: Request) -> Response:
        user = auth.current_user(request)
        rid = request.path_params.get("rid")
        existing = iv.get_raise(db, rid) if rid else None
        if rid and (not existing or (existing["user_id"] != user["id"] and user["role"] != "admin")):
            return message(request, 404, "Listing not found", "You can only edit your own listings.")
        values: dict[str, Any] = dict(existing or {})
        if not existing and request.query_params.get("entity"):
            with db.conn() as c:
                e = c.execute("""SELECT e.id, e.name, e.city, e.website, d.country FROM entities e JOIN datasets d ON d.slug=e.dataset
                                 WHERE e.id=? AND e.hidden=0""", (request.query_params["entity"],)).fetchone()
            if e:
                values.update(entity=e[0], company=e[1], city=e[2] or "", website=e[3] or "", country=e[4] or "")
        error = ""
        if request.method == "POST":
            form = await request.form()
            values = {k: form.get(k) for k in form.keys()}
            if not existing and form.get("confirm") != "1":
                error = "Please confirm you're allowed to raise money for this business."
            else:
                try:
                    new_id = iv.save_raise(db, existing["user_id"] if existing else user["id"], form, names, rid)
                    return back(f"/invest/raise/{new_id}", "Listing saved. Investors who fit it are shown below." if not existing else "Changes saved.")
                except iv.Invalid as exc:
                    error = str(exc)
        return page("invest_raise_form.html", request, values=values, existing=existing, error=error,
                    status=400 if error else 200)

    async def investor_form(request: Request) -> Response:
        user = auth.current_user(request)
        iid = request.path_params.get("iid")
        existing = iv.get_investor(db, iid) if iid else None
        if iid and (not existing or (existing["user_id"] != user["id"] and user["role"] != "admin")):
            return message(request, 404, "Profile not found", "You can only edit your own investor profiles.")
        values: dict[str, Any] = dict(existing or {"name": user.get("name") or ""})
        error = ""
        if request.method == "POST":
            form = await request.form()
            values = {k: form.get(k) for k in form.keys()}
            for k in ("sectors", "countries", "stages", "instruments"):
                values[k] = form.getlist(k)
            if not existing and form.get("confirm") != "1":
                error = "Please confirm the profile describes you or an organisation you represent."
            else:
                try:
                    new_id = iv.save_investor(db, existing["user_id"] if existing else user["id"], form, names, iid)
                    return back(f"/invest/investor/{new_id}", "Profile saved. Businesses that fit it are shown below." if not existing else "Changes saved.")
                except iv.Invalid as exc:
                    error = str(exc)
        return page("invest_investor_form.html", request, values=values, existing=existing, error=error,
                    status=400 if error else 200)

    async def set_status(request: Request) -> Response:
        user = auth.current_user(request)
        kind, target = request.path_params["kind"], request.path_params["tid"]
        form = await request.form()
        if kind not in ("raise", "investor") or not iv.set_status(db, kind, target, str(form.get("status")), user):
            return message(request, 403, "Not allowed", "You can only change your own listings.")
        word = {"open": "reopened", "closed": "closed", "hidden": "hidden"}[str(form.get("status"))]
        return back(f"/invest/{kind}/{target}", f"Listing {word}.")

    # ------------------------------------------------------------------ introductions
    async def intro(request: Request) -> Response:
        user = auth.current_user(request)
        form = await request.form()
        try:
            rid, iid = int(form.get("raise_id", 0)), int(form.get("investor_id", 0))
        except ValueError:
            return message(request, 400, "Please try again", "Choose one of your listings first.")
        ret = str(form.get("next", "/invest/inbox"))
        ret = ret if ret.startswith("/invest/") else "/invest/inbox"
        try:
            iv.request_intro(db, user["id"], rid, iid, str(form.get("message", "")))
        except iv.Invalid as exc:
            return back(ret, str(exc), "warn")
        return back(ret, "Introduction request sent. You'll see each other's email address if it's accepted.")

    async def inbox(request: Request) -> Response:
        user = auth.current_user(request)
        return page("invest_inbox.html", request, box=iv.inbox(db, user["id"]))

    async def answer(request: Request) -> Response:
        user = auth.current_user(request)
        if request.path_params["action"] not in ("accept", "decline"):
            return message(request, 404, "Not found", "")
        accept = request.path_params["action"] == "accept"
        if not iv.answer_intro(db, user["id"], request.path_params["xid"], accept):
            return back("/invest/inbox", "That request was already answered.", "warn")
        return back("/invest/inbox", "Accepted — you can now see each other's email address." if accept else "Request declined.")

    async def report(request: Request) -> Response:
        user = auth.current_user(request)
        kind, target = request.path_params["kind"], request.path_params["tid"]
        if kind not in ("raise", "investor"):
            return message(request, 404, "Not found", "")
        form = await request.form()
        iv.report(db, user["id"], kind, target, str(form.get("reason", "")))
        return back(f"/invest/{kind}/{target}", "Thanks — moderators will review this listing.")

    async def review(request: Request) -> Response:
        user = auth.current_user(request)
        if user["role"] != "admin":
            return message(request, 403, "Admins only", "Only Sourcebook admins can open this page.")
        return page("invest_review.html", request, rep=iv.reported(db))

    # ------------------------------------------------------------------ API
    def api_list(request: Request) -> Response:
        base = site_url(request)
        kind = request.path_params["kind"]
        if kind not in ("raises", "investors"):
            return JSONResponse({"error": {"code": "not_found", "message": "Use /api/v1/invest/raises or /api/v1/invest/investors."}}, status_code=404)
        f = {k: request.query_params.get(k, "").strip()[:80] for k in ("sector", "country", "stage", "q")}
        pg = int_param(request, "page")
        per = min(100, int_param(request, "per_page", 50))
        if kind == "raises":
            rows, total = iv.raises(db, sector=f["sector"], country=f["country"].upper(), stage=f["stage"], q=f["q"],
                                    limit=per, offset=(pg - 1) * per)
            data = [iv.public_raise(r, base) for r in rows]
        else:
            rows, total = iv.investors(db, sector=f["sector"], country=f["country"].upper(), stage=f["stage"], q=f["q"],
                                       limit=per, offset=(pg - 1) * per)
            data = [iv.public_investor(r, base) for r in rows]
        return JSONResponse({"data": data, "meta": {"total": total, "page": pg, "per_page": per,
                             "notice": "Listings are posted by members and not verified by Sourcebook. Not an offer of securities."}},
                            headers={"Cache-Control": "public, max-age=60, s-maxage=60, stale-while-revalidate=300"})

    return [
        Route("/invest", hub),
        Route("/invest/raise/new", login_required(raise_form), methods=["GET", "POST"]),
        Route("/invest/raise/{rid:int}", raise_page),
        Route("/invest/raise/{rid:int}/edit", login_required(raise_form), methods=["GET", "POST"]),
        Route("/invest/investor/new", login_required(investor_form), methods=["GET", "POST"]),
        Route("/invest/investor/{iid:int}", investor_page),
        Route("/invest/investor/{iid:int}/edit", login_required(investor_form), methods=["GET", "POST"]),
        Route("/invest/{kind:str}/{tid:int}/status", login_required(set_status), methods=["POST"]),
        Route("/invest/{kind:str}/{tid:int}/report", login_required(report), methods=["POST"]),
        Route("/invest/intro", login_required(intro), methods=["POST"]),
        Route("/invest/inbox", login_required(inbox)),
        Route("/invest/intro/{xid:int}/{action:str}", login_required(answer), methods=["POST"]),
        Route("/invest/review", login_required(review)),
        Route("/api/v1/invest/{kind:str}", api_list),
    ]

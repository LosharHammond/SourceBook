"""Investment marketplace: businesses list what they want to raise, investors list what they invest in,
and each side sees its best matches and can ask the other for an introduction.

Sourcebook never handles money, gives no advice and verifies no claims. Contact details are only shared
between two members after the person receiving an introduction request accepts it.
"""
from __future__ import annotations

import json
import re
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .db import DB

SECTORS = [
    ("agri", "Agriculture & food"), ("fintech", "Fintech & financial services"), ("health", "Health & pharma"),
    ("edu", "Education"), ("energy", "Energy & climate"), ("manufacturing", "Manufacturing"),
    ("retail", "Retail & e-commerce"), ("property", "Real estate & construction"), ("logistics", "Logistics & transport"),
    ("software", "Software & SaaS"), ("media", "Media, creative & entertainment"), ("hospitality", "Hospitality & tourism"),
    ("telecom", "Telecoms & connectivity"), ("resources", "Mining & natural resources"), ("services", "Professional services"),
    ("consumer", "Consumer goods"), ("water", "Water & sanitation"), ("mobility", "Mobility & automotive"),
    ("other", "Other"),
]
STAGES = [
    ("idea", "Idea"), ("preseed", "Pre-seed"), ("seed", "Seed"), ("a", "Series A"), ("b", "Series B and later"),
    ("growth", "Growth / expansion of a trading business"), ("acquisition", "Sale or acquisition"),
]
INSTRUMENTS = [
    ("equity", "Equity"), ("convertible", "Convertible note / SAFE"), ("debt", "Loan / debt"),
    ("revenue", "Revenue-based financing"), ("grant", "Grant"), ("partnership", "Partnership / joint venture"),
]
INVESTOR_KINDS = [
    ("angel", "Angel investor"), ("vc", "Venture capital fund"), ("family", "Family office"), ("corporate", "Corporate investor"),
    ("pe", "Private equity"), ("lender", "Bank or lender"), ("impact", "Impact investor / development finance"),
    ("accelerator", "Accelerator or incubator"), ("syndicate", "Angel network or syndicate"), ("other", "Other"),
]
LABEL = {k: v for group in (SECTORS, STAGES, INSTRUMENTS, INVESTOR_KINDS) for k, v in group}
SECTOR_KEYS = {k for k, _ in SECTORS}
STAGE_KEYS = {k for k, _ in STAGES}
INSTRUMENT_KEYS = {k for k, _ in INSTRUMENTS}
KIND_KEYS = {k for k, _ in INVESTOR_KINDS}
HIDE_AFTER_REPORTS = 3
INTROS_PER_DAY = 25

SCHEMA = """
CREATE TABLE IF NOT EXISTS raises (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  entity TEXT REFERENCES entities(id) ON DELETE SET NULL,
  company TEXT NOT NULL, headline TEXT NOT NULL, country TEXT NOT NULL, city TEXT DEFAULT '',
  sector TEXT NOT NULL, stage TEXT NOT NULL, instrument TEXT NOT NULL,
  amount_usd REAL NOT NULL, min_ticket_usd REAL, local_amount TEXT DEFAULT '',
  use_of_funds TEXT DEFAULT '', pitch TEXT DEFAULT '', traction TEXT DEFAULT '', website TEXT DEFAULT '',
  founded INTEGER, team_size INTEGER, status TEXT DEFAULT 'open', reports INTEGER DEFAULT 0,
  created_at REAL, updated_at REAL
);
CREATE INDEX IF NOT EXISTS raises_open ON raises(status, created_at);
CREATE INDEX IF NOT EXISTS raises_user ON raises(user_id);
CREATE INDEX IF NOT EXISTS raises_entity ON raises(entity);
CREATE TABLE IF NOT EXISTS investors (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL, kind TEXT NOT NULL, headline TEXT NOT NULL, based_in TEXT DEFAULT '',
  sectors TEXT DEFAULT '[]', countries TEXT DEFAULT '[]', stages TEXT DEFAULT '[]', instruments TEXT DEFAULT '[]',
  ticket_min_usd REAL, ticket_max_usd REAL, thesis TEXT DEFAULT '', portfolio TEXT DEFAULT '', website TEXT DEFAULT '',
  status TEXT DEFAULT 'open', reports INTEGER DEFAULT 0, created_at REAL, updated_at REAL
);
CREATE INDEX IF NOT EXISTS investors_open ON investors(status, created_at);
CREATE INDEX IF NOT EXISTS investors_user ON investors(user_id);
CREATE TABLE IF NOT EXISTS intros (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  from_user INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  to_user INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  raise_id INTEGER NOT NULL REFERENCES raises(id) ON DELETE CASCADE,
  investor_id INTEGER NOT NULL REFERENCES investors(id) ON DELETE CASCADE,
  direction TEXT NOT NULL, message TEXT DEFAULT '', status TEXT DEFAULT 'pending',
  created_at REAL, answered_at REAL,
  UNIQUE(raise_id, investor_id)
);
CREATE INDEX IF NOT EXISTS intros_to ON intros(to_user, status, created_at);
CREATE INDEX IF NOT EXISTS intros_from ON intros(from_user, created_at);
CREATE TABLE IF NOT EXISTS listing_reports (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  kind TEXT NOT NULL, target INTEGER NOT NULL, reason TEXT DEFAULT '', created_at REAL,
  UNIQUE(user_id, kind, target)
);
"""
SERIAL = {"raises", "investors", "intros", "listing_reports"}


class Invalid(ValueError):
    """A form value that can't be saved; the message is shown to the member."""


# ------------------------------------------------------------------ parsing
def money(raw: Any, field: str, required: bool = True) -> float | None:
    """'250k', '1.5m', '$40,000' → dollars."""
    s = str(raw or "").strip().lower().replace(",", "").replace("$", "").replace("usd", "").strip()
    if not s:
        if required:
            raise Invalid(f"Enter the {field} in US dollars.")
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(k|m|mn|million|bn|b|billion)?", s)
    if not m:
        raise Invalid(f"The {field} should be a number in US dollars, like 250000, 250k or 1.5m.")
    n = float(m.group(1)) * {"k": 1e3, "m": 1e6, "mn": 1e6, "million": 1e6, "b": 1e9, "bn": 1e9, "billion": 1e9}.get(m.group(2) or "", 1)
    if n <= 0 or n > 5e10:
        raise Invalid(f"The {field} must be between $1 and $50 billion.")
    return round(n, 2)


def text(raw: Any, limit: int, field: str = "", required: bool = False) -> str:
    s = re.sub(r"[ \t]+", " ", str(raw or "")).strip()[:limit]
    if required and not s:
        raise Invalid(f"Add {field}.")
    return s


def url(raw: Any) -> str:
    s = text(raw, 300)
    if not s:
        return ""
    if not re.match(r"https?://", s):
        s = "https://" + s
    if not re.fullmatch(r"https?://[^\s<>\"']+\.[^\s<>\"']+", s):
        raise Invalid("The website address doesn't look right.")
    return s


def pick(raw: Any, allowed: set[str], field: str) -> str:
    if raw not in allowed:
        raise Invalid(f"Choose the {field}.")
    return str(raw)


def picks(values: list[str], allowed: set[str]) -> list[str]:
    return [v for v in dict.fromkeys(values) if v in allowed]


def fmt_usd(n: float | None) -> str:
    if n is None:
        return ""
    for div, suf in ((1e9, "bn"), (1e6, "m"), (1e3, "k")):
        if n >= div:
            v = n / div
            return f"${v:.1f}".rstrip("0").rstrip(".") + suf if v < 100 else f"${v:.0f}{suf}"
    return f"${n:,.0f}"


# ------------------------------------------------------------------ store
def _decode_investor(r: dict[str, Any]) -> dict[str, Any]:
    for k in ("sectors", "countries", "stages", "instruments"):
        r[k] = json.loads(r.get(k) or "[]")
    return r


def save_raise(db: DB, user_id: int, form: Any, countries: dict[str, str], raise_id: int | None = None) -> int:
    company = text(form.get("company"), 120, "the business name", True)
    data = {
        "company": company,
        "headline": text(form.get("headline"), 160, "a one-line summary", True),
        "country": pick(str(form.get("country", "")).upper(), set(countries), "country"),
        "city": text(form.get("city"), 80),
        "sector": pick(form.get("sector"), SECTOR_KEYS, "sector"),
        "stage": pick(form.get("stage"), STAGE_KEYS, "stage"),
        "instrument": pick(form.get("instrument"), INSTRUMENT_KEYS, "kind of investment"),
        "amount_usd": money(form.get("amount_usd"), "amount you want to raise"),
        "min_ticket_usd": money(form.get("min_ticket_usd"), "smallest investment you'll accept", required=False),
        "local_amount": text(form.get("local_amount"), 60),
        "use_of_funds": text(form.get("use_of_funds"), 1200, "what the money is for", True),
        "pitch": text(form.get("pitch"), 3000, "a description of the business", True),
        "traction": text(form.get("traction"), 1500),
        "website": url(form.get("website")),
        "founded": _year(form.get("founded")),
        "team_size": _int(form.get("team_size"), 0, 1_000_000),
        "entity": (str(form.get("entity")) or None) if form.get("entity") else None,
    }
    if data["min_ticket_usd"] and data["min_ticket_usd"] > data["amount_usd"]:
        raise Invalid("The smallest investment can't be more than the total you want to raise.")
    if data["entity"]:
        with db.conn() as c:
            if not c.execute("SELECT 1 FROM entities WHERE id=? AND hidden=0", (data["entity"],)).fetchone():
                data["entity"] = None
    now = time.time()
    with db.conn() as c:
        if raise_id:
            sets = ", ".join(f"{k}=?" for k in data)
            c.execute(f"UPDATE raises SET {sets}, updated_at=? WHERE id=? AND user_id=?", (*data.values(), now, raise_id, user_id))
            return raise_id
        if c.execute("SELECT COUNT(*) FROM raises WHERE user_id=? AND status IN ('open','review')", (user_id,)).fetchone()[0] >= 10:
            raise Invalid("You already have 10 open listings. Close one before adding another.")
        cols = ", ".join(data)
        cur = c.execute(f"INSERT INTO raises(user_id, {cols}, status, created_at, updated_at) VALUES(?, {', '.join('?' * len(data))}, 'open', ?, ?)",
                        (user_id, *data.values(), now, now))
        return int(cur.lastrowid)


def save_investor(db: DB, user_id: int, form: Any, countries: dict[str, str], investor_id: int | None = None) -> int:
    lo = money(form.get("ticket_min_usd"), "smallest investment", required=False)
    hi = money(form.get("ticket_max_usd"), "largest investment", required=False)
    if lo and hi and lo > hi:
        raise Invalid("The smallest investment can't be more than the largest.")
    data = {
        "name": text(form.get("name"), 120, "your name or your fund's name", True),
        "kind": pick(form.get("kind"), KIND_KEYS, "kind of investor"),
        "headline": text(form.get("headline"), 160, "a one-line summary", True),
        "based_in": str(form.get("based_in", "")).upper() if str(form.get("based_in", "")).upper() in countries else "",
        "sectors": json.dumps(picks(form.getlist("sectors"), SECTOR_KEYS)),
        "countries": json.dumps(picks([c.upper() for c in form.getlist("countries")], set(countries))),
        "stages": json.dumps(picks(form.getlist("stages"), STAGE_KEYS)),
        "instruments": json.dumps(picks(form.getlist("instruments"), INSTRUMENT_KEYS)),
        "ticket_min_usd": lo, "ticket_max_usd": hi,
        "thesis": text(form.get("thesis"), 3000, "what you look for", True),
        "portfolio": text(form.get("portfolio"), 1500),
        "website": url(form.get("website")),
    }
    now = time.time()
    with db.conn() as c:
        if investor_id:
            sets = ", ".join(f"{k}=?" for k in data)
            c.execute(f"UPDATE investors SET {sets}, updated_at=? WHERE id=? AND user_id=?", (*data.values(), now, investor_id, user_id))
            return investor_id
        if c.execute("SELECT COUNT(*) FROM investors WHERE user_id=? AND status IN ('open','review')", (user_id,)).fetchone()[0] >= 5:
            raise Invalid("You already have 5 investor profiles. Close one before adding another.")
        cols = ", ".join(data)
        cur = c.execute(f"INSERT INTO investors(user_id, {cols}, status, created_at, updated_at) VALUES(?, {', '.join('?' * len(data))}, 'open', ?, ?)",
                        (user_id, *data.values(), now, now))
        return int(cur.lastrowid)


def _year(raw: Any) -> int | None:
    return _int(raw, 1800, time.gmtime().tm_year)


def _int(raw: Any, lo: int, hi: int) -> int | None:
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return n if lo <= n <= hi else None


def get_raise(db: DB, rid: int) -> dict[str, Any] | None:
    with db.conn() as c:
        row = c.execute("""SELECT r.*, e.dataset AS entity_dataset, e.slug AS entity_slug, e.name AS entity_name
                           FROM raises r LEFT JOIN entities e ON e.id=r.entity WHERE r.id=?""", (rid,)).fetchone()
    return dict(row) if row else None


def get_investor(db: DB, iid: int) -> dict[str, Any] | None:
    with db.conn() as c:
        row = c.execute("SELECT * FROM investors WHERE id=?", (iid,)).fetchone()
    return _decode_investor(dict(row)) if row else None


def raises(db: DB, sector: str = "", country: str = "", stage: str = "", instrument: str = "", q: str = "",
           max_usd: float | None = None, user_id: int | None = None, status: str = "open", limit: int = 60, offset: int = 0) -> tuple[list[dict], int]:
    where, args = ["1=1"], []
    if status:
        where.append("r.status=?"); args.append(status)
    if user_id is not None:
        where.append("r.user_id=?"); args.append(user_id)
    for col, val in (("sector", sector), ("country", country), ("stage", stage), ("instrument", instrument)):
        if val:
            where.append(f"r.{col}=?"); args.append(val)
    if max_usd:
        where.append("COALESCE(r.min_ticket_usd, r.amount_usd) <= ?"); args.append(max_usd)
    if q:
        where.append("(lower(r.company) LIKE ? OR lower(r.headline) LIKE ? OR lower(r.pitch) LIKE ?)")
        args += [f"%{q.lower()}%"] * 3
    w = " AND ".join(where)
    with db.conn() as c:
        total = int(c.execute(f"SELECT COUNT(*) FROM raises r WHERE {w}", args).fetchone()[0])
        rows = c.execute(f"""SELECT r.*, e.dataset AS entity_dataset, e.slug AS entity_slug FROM raises r
                             LEFT JOIN entities e ON e.id=r.entity WHERE {w} ORDER BY r.created_at DESC LIMIT ? OFFSET ?""",
                         (*args, limit, offset)).fetchall()
    return [dict(r) for r in rows], total


def investors(db: DB, sector: str = "", country: str = "", stage: str = "", kind: str = "", q: str = "",
              ticket_usd: float | None = None, user_id: int | None = None, status: str = "open", limit: int = 60, offset: int = 0) -> tuple[list[dict], int]:
    where, args = ["1=1"], []
    if status:
        where.append("status=?"); args.append(status)
    if user_id is not None:
        where.append("user_id=?"); args.append(user_id)
    if kind:
        where.append("kind=?"); args.append(kind)
    for col, val in (("sectors", sector), ("countries", country), ("stages", stage)):
        if val:   # an empty list means "any"
            where.append(f"({col}='[]' OR {col} LIKE ?)"); args.append(f'%"{val}"%')
    if ticket_usd:
        where.append("(ticket_min_usd IS NULL OR ticket_min_usd <= ?) AND (ticket_max_usd IS NULL OR ticket_max_usd >= ?)")
        args += [ticket_usd, ticket_usd]
    if q:
        where.append("(lower(name) LIKE ? OR lower(headline) LIKE ? OR lower(thesis) LIKE ?)")
        args += [f"%{q.lower()}%"] * 3
    w = " AND ".join(where)
    with db.conn() as c:
        total = int(c.execute(f"SELECT COUNT(*) FROM investors WHERE {w}", args).fetchone()[0])
        rows = c.execute(f"SELECT * FROM investors WHERE {w} ORDER BY created_at DESC LIMIT ? OFFSET ?", (*args, limit, offset)).fetchall()
    return [_decode_investor(dict(r)) for r in rows], total


def stats(db: DB) -> dict[str, Any]:
    with db.conn() as c:
        r = c.execute("SELECT COUNT(*), COALESCE(SUM(amount_usd),0), COUNT(DISTINCT country) FROM raises WHERE status='open'").fetchone()
        i = c.execute("SELECT COUNT(*) FROM investors WHERE status='open'").fetchone()
        m = c.execute("SELECT COUNT(*) FROM intros WHERE status='accepted'").fetchone()
    return {"raises": int(r[0]), "sought": float(r[1]), "countries": int(r[2]), "investors": int(i[0]), "connections": int(m[0])}


# ------------------------------------------------------------------ matching
def score(r: dict[str, Any], inv: dict[str, Any]) -> tuple[int, list[str]]:
    """How well a raise fits an investor's mandate (0 = outside it). Empty lists on the investor mean "any"."""
    why: list[str] = []
    pts = 0
    for key, field, label, weight in (("sector", "sectors", "sector", 30), ("country", "countries", "country", 25)):
        if inv[field]:
            if r[key] not in inv[field]:
                return 0, []
            pts += weight; why.append(f"Invests in this {label}")
        else:
            pts += weight // 3
    if inv["stages"]:
        if r["stage"] in inv["stages"]:
            pts += 15; why.append("Right stage")
        else:
            pts -= 10
    if inv["instruments"]:
        if r["instrument"] in inv["instruments"]:
            pts += 10; why.append(f"Offers {LABEL[r['instrument']].lower()}")
        else:
            pts -= 10
    lo, hi = inv.get("ticket_min_usd"), inv.get("ticket_max_usd")
    need_lo = r.get("min_ticket_usd") or r["amount_usd"]
    if (lo is None or lo <= r["amount_usd"]) and (hi is None or hi >= need_lo):
        if lo is not None or hi is not None:
            pts += 20; why.append("Cheque size fits")
    else:
        pts -= 25
    return max(0, min(100, pts)), why


def matches_for_raise(db: DB, r: dict[str, Any], limit: int = 12) -> list[tuple[int, list[str], dict]]:
    rows, _ = investors(db, sector=r["sector"], country=r["country"], limit=500)
    out = [(s, why, inv) for inv in rows if inv["user_id"] != r["user_id"] for s, why in [score(r, inv)] if s >= 25]
    return sorted(out, key=lambda t: (-t[0], -t[2]["created_at"]))[:limit]


def matches_for_investor(db: DB, inv: dict[str, Any], limit: int = 12) -> list[tuple[int, list[str], dict]]:
    rows, _ = raises(db, limit=1000)
    out = [(s, why, r) for r in rows if r["user_id"] != inv["user_id"] for s, why in [score(r, inv)] if s >= 25]
    return sorted(out, key=lambda t: (-t[0], -t[2]["created_at"]))[:limit]


# ------------------------------------------------------------------ introductions
def request_intro(db: DB, from_user: int, raise_id: int, investor_id: int, message: str) -> int:
    r, inv = get_raise(db, raise_id), get_investor(db, investor_id)
    if not r or not inv or r["status"] != "open" or inv["status"] != "open":
        raise Invalid("That listing is no longer open.")
    if from_user == inv["user_id"] and from_user != r["user_id"]:
        direction, to_user = "investor_to_raise", r["user_id"]
    elif from_user == r["user_id"] and from_user != inv["user_id"]:
        direction, to_user = "raise_to_investor", inv["user_id"]
    else:
        raise Invalid("Introductions are between your own listing and someone else's.")
    message = text(message, 1500, "a short message", True)
    now = time.time()
    with db.conn() as c:
        if c.execute("SELECT COUNT(*) FROM intros WHERE from_user=? AND created_at>?", (from_user, now - 86400)).fetchone()[0] >= INTROS_PER_DAY:
            raise Invalid(f"You can send {INTROS_PER_DAY} introduction requests a day. Try again tomorrow.")
        if c.execute("SELECT 1 FROM intros WHERE raise_id=? AND investor_id=?", (raise_id, investor_id)).fetchone():
            raise Invalid("These two listings are already connected or have a request waiting.")
        cur = c.execute("""INSERT INTO intros(from_user, to_user, raise_id, investor_id, direction, message, status, created_at)
                           VALUES(?,?,?,?,?,?,'pending',?)""", (from_user, to_user, raise_id, investor_id, direction, message, now))
        return int(cur.lastrowid)


def answer_intro(db: DB, user_id: int, intro_id: int, accept: bool) -> bool:
    with db.conn() as c:
        cur = c.execute("UPDATE intros SET status=?, answered_at=? WHERE id=? AND to_user=? AND status='pending'",
                        ("accepted" if accept else "declined", time.time(), intro_id, user_id))
        return cur.rowcount == 1


def inbox(db: DB, user_id: int) -> dict[str, list[dict]]:
    """Requests received and sent. Email addresses only appear on accepted introductions."""
    sql = """SELECT i.*, r.company, r.headline AS raise_headline, v.name AS investor_name, v.headline AS investor_headline,
                    fu.name AS from_name, tu.name AS to_name,
                    CASE WHEN i.status='accepted' THEN fu.email ELSE NULL END AS from_email,
                    CASE WHEN i.status='accepted' THEN tu.email ELSE NULL END AS to_email
             FROM intros i JOIN raises r ON r.id=i.raise_id JOIN investors v ON v.id=i.investor_id
             JOIN users fu ON fu.id=i.from_user JOIN users tu ON tu.id=i.to_user
             WHERE i.{who}=? ORDER BY i.created_at DESC LIMIT 200"""
    with db.conn() as c:
        received = [dict(r) for r in c.execute(sql.format(who="to_user"), (user_id,)).fetchall()]
        sent = [dict(r) for r in c.execute(sql.format(who="from_user"), (user_id,)).fetchall()]
    return {"received": received, "sent": sent}


def pending_count(db: DB, user_id: int) -> int:
    with db.conn() as c:
        return int(c.execute("SELECT COUNT(*) FROM intros WHERE to_user=? AND status='pending'", (user_id,)).fetchone()[0])


def connection(db: DB, user_id: int, raise_id: int, investor_id: int) -> dict[str, Any] | None:
    with db.conn() as c:
        row = c.execute("SELECT * FROM intros WHERE raise_id=? AND investor_id=? AND (from_user=? OR to_user=?)",
                        (raise_id, investor_id, user_id, user_id)).fetchone()
    return dict(row) if row else None


# ------------------------------------------------------------------ moderation
def set_status(db: DB, kind: str, target: int, status: str, user: dict[str, Any]) -> bool:
    table = {"raise": "raises", "investor": "investors"}[kind]
    if status not in ("open", "closed", "hidden"):
        return False
    with db.conn() as c:
        if user["role"] == "admin":
            cur = c.execute(f"UPDATE {table} SET status=?, updated_at=? WHERE id=?", (status, time.time(), target))
        elif status in ("open", "closed"):   # owners can close and reopen, but not reopen what moderators hid
            cur = c.execute(f"UPDATE {table} SET status=?, updated_at=? WHERE id=? AND user_id=? AND status IN ('open','closed')",
                            (status, time.time(), target, user["id"]))
        else:
            return False
        return cur.rowcount == 1


def report(db: DB, user_id: int, kind: str, target: int, reason: str) -> None:
    table = {"raise": "raises", "investor": "investors"}[kind]
    with db.conn() as c:
        cur = c.execute("INSERT INTO listing_reports(user_id, kind, target, reason, created_at) VALUES(?,?,?,?,?) ON CONFLICT(user_id, kind, target) DO NOTHING",
                        (user_id, kind, target, text(reason, 500), time.time()))
        if cur.rowcount:
            c.execute(f"UPDATE {table} SET reports=reports+1 WHERE id=?", (target,))
            c.execute(f"UPDATE {table} SET status='review' WHERE id=? AND status='open' AND reports>=?", (target, HIDE_AFTER_REPORTS))


def reported(db: DB) -> dict[str, list[dict]]:
    with db.conn() as c:
        r = [dict(x) for x in c.execute("SELECT * FROM raises WHERE status='review' OR reports>0 ORDER BY reports DESC LIMIT 100").fetchall()]
        i = [_decode_investor(dict(x)) for x in c.execute("SELECT * FROM investors WHERE status='review' OR reports>0 ORDER BY reports DESC LIMIT 100").fetchall()]
    return {"raises": r, "investors": i}


def for_entity(db: DB, entity_id: str) -> list[dict[str, Any]]:
    with db.conn() as c:
        return [dict(r) for r in c.execute("SELECT id, headline, amount_usd, stage, instrument FROM raises WHERE entity=? AND status='open' ORDER BY created_at DESC LIMIT 3",
                                           (entity_id,)).fetchall()]


def public_raise(r: dict[str, Any], base: str) -> dict[str, Any]:
    keys = ("id", "company", "headline", "country", "city", "sector", "stage", "instrument", "amount_usd", "min_ticket_usd",
            "use_of_funds", "pitch", "traction", "website", "founded", "team_size", "created_at", "updated_at")
    out = {k: r.get(k) for k in keys}
    out["url"] = f"{base}/invest/raise/{r['id']}"
    if r.get("entity_slug"):
        out["business_url"] = f"{base}/d/{r['entity_dataset']}/{r['entity_slug']}"
    return out


def public_investor(i: dict[str, Any], base: str) -> dict[str, Any]:
    keys = ("id", "name", "kind", "headline", "based_in", "sectors", "countries", "stages", "instruments", "ticket_min_usd",
            "ticket_max_usd", "thesis", "portfolio", "website", "created_at", "updated_at")
    out = {k: i.get(k) for k in keys}
    out["url"] = f"{base}/invest/investor/{i['id']}"
    return out

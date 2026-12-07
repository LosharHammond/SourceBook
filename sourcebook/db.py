"""Storage: SQLite on your own computer, PostgreSQL (e.g. Supabase) when DATABASE_URL is set. Every fact about an entity is stored with where it came from and when it was seen.

Tables
  datasets     one public data page (e.g. "Food packaging suppliers in Ghana")
  entities     a business/organisation within a dataset
  facts        field/value pairs with source_url, source_type and observed_at (many per field allowed)
  corrections  suggestions and removal requests from the public, reviewed before they change anything
  search       full-text index over entities (FTS5 in SQLite, tsvector in PostgreSQL)

The SQL below is written for SQLite; _PgConn translates the few differences (placeholders, new-row ids, instr) for PostgreSQL.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from collections import OrderedDict
from copy import deepcopy
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS datasets (
  slug TEXT PRIMARY KEY, title TEXT NOT NULL, summary TEXT DEFAULT '', country TEXT DEFAULT '',
  definition TEXT DEFAULT '{}', built_at REAL, demo INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS entities (
  id TEXT PRIMARY KEY, dataset TEXT NOT NULL REFERENCES datasets(slug) ON DELETE CASCADE,
  name TEXT NOT NULL, slug TEXT NOT NULL, city TEXT DEFAULT '', region TEXT DEFAULT '', website TEXT DEFAULT '',
  description TEXT DEFAULT '', description_sources TEXT DEFAULT '[]', products TEXT DEFAULT '[]',
  lat REAL, lon REAL, hidden INTEGER DEFAULT 0, demo INTEGER DEFAULT 0, updated_at REAL,
  UNIQUE(dataset, slug)
);
CREATE TABLE IF NOT EXISTS facts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, entity TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  field TEXT NOT NULL, value TEXT NOT NULL, source_url TEXT NOT NULL, source_type TEXT NOT NULL,
  observed_at REAL NOT NULL, UNIQUE(entity, field, value, source_url)
);
CREATE INDEX IF NOT EXISTS facts_entity ON facts(entity, field);
CREATE INDEX IF NOT EXISTS facts_gaps ON facts(value, entity) WHERE field='gap';
CREATE INDEX IF NOT EXISTS entities_visible_name ON entities(dataset, lower(name), id) WHERE hidden=0;
CREATE TABLE IF NOT EXISTS corrections (
  id INTEGER PRIMARY KEY AUTOINCREMENT, entity TEXT, dataset TEXT, kind TEXT NOT NULL,
  field TEXT DEFAULT '', value TEXT DEFAULT '', evidence_url TEXT DEFAULT '', message TEXT DEFAULT '',
  contact TEXT DEFAULT '', is_owner INTEGER DEFAULT 0, status TEXT DEFAULT 'open', created_at REAL, reviewed_at REAL
);
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(entity UNINDEXED, dataset UNINDEXED, name, city, products, description);
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE NOT NULL, name TEXT DEFAULT '', password TEXT NOT NULL,
  role TEXT DEFAULT 'member', disabled INTEGER DEFAULT 0, created_at REAL, last_login REAL
);
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, dataset TEXT NOT NULL, user_id INTEGER, kind TEXT DEFAULT 'build',
  status TEXT DEFAULT 'queued', log TEXT DEFAULT '', stats TEXT DEFAULT '{}', cancel INTEGER DEFAULT 0,
  created_at REAL, started_at REAL, finished_at REAL
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, created_at);
CREATE TABLE IF NOT EXISTS lists (
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL, created_at REAL
);
CREATE TABLE IF NOT EXISTS list_items (
  list_id INTEGER NOT NULL REFERENCES lists(id) ON DELETE CASCADE, entity TEXT NOT NULL, note TEXT DEFAULT '',
  added_at REAL, PRIMARY KEY(list_id, entity)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS crawl_targets (
  id INTEGER PRIMARY KEY AUTOINCREMENT, what TEXT NOT NULL, country TEXT NOT NULL, keywords TEXT DEFAULT '',
  products TEXT DEFAULT '', every_days REAL DEFAULT 14, enabled INTEGER DEFAULT 1, dataset TEXT, last_run REAL,
  last_new INTEGER DEFAULT 0, created_by INTEGER, created_at REAL, UNIQUE(what, country)
);
CREATE TABLE IF NOT EXISTS searches (
  id INTEGER PRIMARY KEY AUTOINCREMENT, q TEXT NOT NULL, what TEXT, country TEXT, dataset TEXT, started INTEGER DEFAULT 0,
  created_at REAL
);
CREATE INDEX IF NOT EXISTS searches_time ON searches(created_at);
CREATE TABLE IF NOT EXISTS monitors (
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, q TEXT NOT NULL,
  dataset TEXT NOT NULL, lens TEXT DEFAULT 'mixed', created_at REAL, seen_at REAL, last_run REAL
);
CREATE TABLE IF NOT EXISTS identities (
  provider TEXT NOT NULL, subject TEXT NOT NULL, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  email TEXT, created_at REAL, PRIMARY KEY(provider, subject)
);
CREATE TABLE IF NOT EXISTS world_runs (category TEXT NOT NULL, country TEXT NOT NULL, dataset TEXT, last_run REAL, PRIMARY KEY(category, country));
CREATE TABLE IF NOT EXISTS business_reviews (
  entity TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  rating INTEGER NOT NULL CHECK(rating BETWEEN 1 AND 5), body TEXT NOT NULL,
  hidden INTEGER DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL,
  PRIMARY KEY(entity, user_id)
);
CREATE TABLE IF NOT EXISTS company_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  entity TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  kind TEXT NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL, source TEXT NOT NULL, publisher TEXT DEFAULT '', lang TEXT DEFAULT '',
  happened_at REAL NOT NULL, added_at REAL NOT NULL, added_by INTEGER, hidden INTEGER DEFAULT 0,
  UNIQUE(entity, url)
);
CREATE INDEX IF NOT EXISTS company_events_entity ON company_events(entity, happened_at);
CREATE INDEX IF NOT EXISTS company_events_time ON company_events(happened_at);
CREATE INDEX IF NOT EXISTS company_events_kind ON company_events(kind, happened_at);
CREATE TABLE IF NOT EXISTS dataset_counts (
  slug TEXT PRIMARY KEY REFERENCES datasets(slug) ON DELETE CASCADE,
  n INTEGER NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS news_stream (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  url TEXT NOT NULL UNIQUE, title TEXT NOT NULL, kind TEXT NOT NULL, publisher TEXT DEFAULT '', lang TEXT DEFAULT '',
  source_country TEXT DEFAULT '', happened_at REAL NOT NULL, added_at REAL NOT NULL, entities TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS news_stream_time ON news_stream(happened_at);
CREATE TABLE IF NOT EXISTS event_checks (
  entity TEXT PRIMARY KEY REFERENCES entities(id) ON DELETE CASCADE,
  checked_at REAL NOT NULL, found INTEGER DEFAULT 0, feed TEXT DEFAULT '', feed_checked_at REAL, error TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS business_votes (
  entity TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  value INTEGER NOT NULL CHECK(value IN (-1,1)), updated_at REAL NOT NULL,
  PRIMARY KEY(entity, user_id)
);

"""

# columns added after the first release: (table, column, declaration)
from .invest import SCHEMA as _INVEST_SCHEMA, SERIAL as _INVEST_SERIAL  # noqa: E402  (no runtime import back into db)
SCHEMA += _INVEST_SCHEMA

MIGRATIONS = [
    ("datasets", "owner", "INTEGER"),
    ("datasets", "status", "TEXT DEFAULT 'published'"),   # draft → building → review → published / rejected
    ("datasets", "created_at", "REAL"),
    ("datasets", "review_note", "TEXT DEFAULT ''"),
    ("entities", "created_at", "REAL"),
    ("jobs", "priority", "INTEGER DEFAULT 5"),
    ("searches", "user_id", "INTEGER"),
    ("entities", "extra", "TEXT DEFAULT ''"),     # compact facts for bulk imports: {"src": "overture", "phone": ..., ...}      # 0 = someone is waiting on a search, 5 = workspace, 9 = scheduled crawl
]

CONTACT_FIELDS = ("phone", "email", "whatsapp", "telegram", "website", "facebook", "instagram", "linkedin", "x")
SOURCE_LABEL = {"osm": "OpenStreetMap", "website": "the business's own website", "submission": "submitted by the business",
                "correction": "a reviewed correction", "curator": "the curator's list", "demo": "example data",
                "wikidata": "Wikidata", "check": "Sourcebook's check", "gleif": "the GLEIF company register", "web": "a web search result", "overture": "Overture Maps Places"}


def compact_facts(e: dict[str, Any]) -> list[dict[str, Any]]:
    """Facts stored inline on the entity row by bulk imports (to keep the database small), shaped like rows of the facts table."""
    try:
        extra = json.loads(e.get("extra") or "{}")
    except ValueError:
        return []
    if not extra:
        return []
    src_type = extra.get("src", "overture")
    lat, lon = e.get("lat"), e.get("lon")
    url = (f"https://explore.overturemaps.org/#17/{lat:.5f}/{lon:.5f}" if lat is not None and lon is not None
           else "https://docs.overturemaps.org/guides/places/")
    when = e.get("updated_at") or e.get("created_at") or 0
    return [{"id": 0, "entity": e["id"], "field": k, "value": v, "source_url": url, "source_type": src_type, "observed_at": when}
            for k, v in extra.items() if k != "src" and not k.startswith("_") and v]


def compact_description(e: dict[str, Any]) -> str:
    from .pages import country_name
    products = e["products"] if isinstance(e.get("products"), list) else json.loads(e.get("products") or "[]")
    kind = products[0] if products else "business"
    country = (e.get("dataset") or "").rsplit("-", 1)[-1].upper()
    where = ", ".join(x for x in (e.get("city"), country_name(country) if len(country) == 2 else "") if x)
    return (f"{e['name']} is listed as {'an' if kind[:1] in 'aeiou' else 'a'} {kind}{' in ' + where if where else ''} in Overture Maps Places. "
            "Sourcebook shows only the contacts that listing publishes.")


def slugify(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:80] or "item"


def default_path() -> Path:
    return Path(os.environ.get("SOURCEBOOK_DB", "sourcebook.db"))

STOP = {"in", "the", "of", "and", "for", "a", "an", "to", "near", "suppliers", "supplier", "companies", "company", "list", "who"}


SCHEMA_VERSION = "8"   # raise when SCHEMA or MIGRATIONS change, so PostgreSQL re-applies them once


def pg_schema_sql() -> str:
    """SCHEMA in PostgreSQL types, with every MIGRATIONS column, and a tsvector table in place of FTS5."""
    sql = SCHEMA.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY").replace(" REAL", " DOUBLE PRECISION")
    sql = re.sub(r"CREATE VIRTUAL TABLE[^\n]*\n", "CREATE TABLE IF NOT EXISTS search (entity TEXT PRIMARY KEY, dataset TEXT, doc TSVECTOR);\n"
                 "CREATE INDEX IF NOT EXISTS search_doc ON search USING GIN (doc);\nCREATE INDEX IF NOT EXISTS search_dataset ON search(dataset);\n", sql)
    for table, col, decl in MIGRATIONS:
        sql += f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {decl.replace('REAL', 'DOUBLE PRECISION')};\n"
    sql += "CREATE INDEX IF NOT EXISTS entities_dataset ON entities(dataset);\nCREATE INDEX IF NOT EXISTS entities_created ON entities(created_at);\n"
    return sql


# tables whose rows get a new id from the database (cursor.lastrowid)
_SERIAL = {"news_stream", "company_events", "facts", "corrections", "users", "jobs", "lists", "crawl_targets", "searches", "monitors"} | _INVEST_SERIAL
_pools: dict[str, Any] = {}


class _Row(dict):
    """A result row readable both by column name and by position, like sqlite3.Row."""
    def __init__(self, names: list[str], values: tuple) -> None:
        super().__init__(zip(names, values))
        self._values = values

    def __getitem__(self, k: Any) -> Any:
        return self._values[k] if isinstance(k, int) else dict.__getitem__(self, k)


class _Result:
    def __init__(self, rows: list[_Row], rowcount: int, lastrowid: int | None) -> None:
        self.rows, self.rowcount, self.lastrowid = rows, rowcount, lastrowid

    def fetchone(self) -> _Row | None:
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list[_Row]:
        return self.rows

    def __iter__(self):
        return iter(self.rows)


class _PgConn:
    """Runs Sourcebook's SQLite-flavoured SQL on PostgreSQL."""
    def __init__(self, raw: Any) -> None:
        self.raw = raw

    def execute(self, sql: str, args: Any = ()) -> _Result:
        sql = re.sub(r"\binstr\(", "strpos(", sql)
        lastid = False
        m = re.match(r"\s*INSERT INTO (\w+)", sql)
        if m and m.group(1) in _SERIAL and "RETURNING" not in sql.upper():
            sql, lastid = sql.rstrip().rstrip(";") + " RETURNING id", True
        params = list(args) if args else None
        if params is not None:
            sql = sql.replace("%", "%%").replace("?", "%s")
        cur = self.raw.execute(sql, params)
        rows: list[_Row] = []
        if cur.description:
            names = [d.name for d in cur.description]
            rows = [_Row(names, tuple(v)) for v in cur.fetchall()]
        return _Result(rows, cur.rowcount, (rows[0][0] if rows else None) if lastid else None)

    def executescript(self, sql: str) -> None:
        self.raw.execute(sql)


class DB:
    def __init__(self, path: Path | str | None = None, url: str | None = None) -> None:
        self._request_conn = ContextVar(f"sourcebook_connection_{id(self)}", default=None)
        self._search_cache = OrderedDict()
        self.url = url if url is not None else (os.environ.get("DATABASE_URL") if path is None else None)
        self.pg = bool(self.url)
        self.path = "" if self.pg else str(path or default_path())
        if self.pg:
            self._pg_setup()
            return
        with self.conn() as c:
            c.executescript(SCHEMA)
            for table, col, decl in MIGRATIONS:
                if col not in [r[1] for r in c.execute(f"PRAGMA table_info({table})")]:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")

    # ------------------------------------------------------------------ PostgreSQL
    def _pg_setup(self) -> None:
        from psycopg_pool import ConnectionPool
        schema = os.environ.get("DATABASE_SCHEMA", "sourcebook")
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,40}", schema):
            raise ValueError("DATABASE_SCHEMA may only use a-z, 0-9 and _")

        self._schema = schema
        key = f"{self.url}|{schema}"
        if key not in _pools:
            _pools[key] = ConnectionPool(self.url, min_size=0, max_size=int(os.environ.get("DATABASE_POOL_MAX", "3")),
                                         max_idle=120, timeout=10, open=True,
                                         kwargs={"prepare_threshold": None, "connect_timeout": 8})
        self._pool = _pools[key]
        # Warm and cold requests only read the version. DDL and the advisory lock belong to upgrades.
        from psycopg.errors import UndefinedTable
        try:
            with self.conn() as c:
                row = c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                if row and row[0] == SCHEMA_VERSION:
                    return
        except UndefinedTable:
            pass
        with self.conn() as c:
            c.execute("SELECT pg_advisory_xact_lock(4207)")
            c.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
            c.executescript(pg_schema_sql())
            c.execute("INSERT INTO meta(key, value) VALUES('schema_version', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (SCHEMA_VERSION,))

    @contextmanager
    def session(self):
        """One short transaction per synchronous page, rather than reconnecting for every helper."""
        with self.conn() as c:
            token = self._request_conn.set(c)
            try:
                yield c
            finally:
                self._request_conn.reset(token)

    @contextmanager
    def conn(self) -> Iterator[Any]:
        active = self._request_conn.get()
        if active is not None:
            yield active
            return
        if self.pg:
            with self._pool.connection() as raw:   # commits on success, rolls back on error
                # per transaction too, so Supabase's transaction pooler (port 6543, for many simultaneous visitors) works
                raw.execute(f'SET LOCAL search_path TO "{self._schema}", public')
                yield _PgConn(raw)
            return
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys = ON")
        try:
            yield c
            c.commit()
        finally:
            c.close()

    # ------------------------------------------------------------------ datasets
    def upsert_dataset(self, slug: str, title: str, summary: str, country: str, definition: dict[str, Any], demo: bool = False) -> None:
        with self.conn() as c:
            c.execute("""INSERT INTO datasets(slug, title, summary, country, definition, built_at, demo) VALUES(?,?,?,?,?,?,?)
                         ON CONFLICT(slug) DO UPDATE SET title=excluded.title, summary=excluded.summary, country=excluded.country,
                         definition=excluded.definition, built_at=excluded.built_at, demo=excluded.demo""",
                      (slug, title, summary, country, json.dumps(definition), time.time(), int(demo)))

    def datasets(self, status: str | None = "published", owner: int | None = None) -> list[dict[str, Any]]:
        """Published pages by default; status=None for every page; owner= to limit to one user's pages.
        Counts come from dataset_counts (kept up to date) so listing pages never recounts every business."""
        where, args = [], []
        if status:
            where.append("d.status=?"); args.append(status)
        if owner is not None:
            where.append("d.owner=?"); args.append(owner)
        sql = ("SELECT d.*, dc.n AS n, dc.updated_at AS counted_at FROM datasets d LEFT JOIN dataset_counts dc ON dc.slug=d.slug"
               + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY lower(d.title)")
        with self.conn() as c:
            rows = [dict(r) for r in c.execute(sql, args).fetchall()]
        now = time.time()
        stale = [r["slug"] for r in rows if r["n"] is None
                 or ((r.get("built_at") or 0) > (r["counted_at"] or 0) and now - (r["counted_at"] or 0) > 600)]
        if stale and len(stale) == len(rows) and len(rows) > 10 and status is None and owner is None:
            fresh = self.recount(None)                # first run after an upgrade: one grouped count for every page
            for r in rows:
                r["n"] = fresh.get(r["slug"], 0)
            stale = []
        if stale:
            fresh = self.recount(stale[:10])          # at most every 10 minutes per page; the hourly job recounts everything
            for r in rows:
                if r["slug"] in fresh:
                    r["n"] = fresh[r["slug"]]
        for r in rows:
            r["n"] = int(r["n"] or 0)
            r.pop("counted_at", None)
        return rows

    def recount(self, slugs: list[str] | None = None) -> dict[str, int]:
        """Count each page's visible businesses (all pages when slugs is None) and store the result."""
        now = time.time()
        with self.conn() as c:
            if slugs is None:
                got = {r[0]: int(r[1]) for r in c.execute("SELECT dataset, COUNT(*) FROM entities WHERE hidden=0 AND demo=0 GROUP BY dataset")}
                got.update({r[0]: 0 for r in c.execute("SELECT slug FROM datasets") if r[0] not in got})
            else:
                got = {s: int(c.execute("SELECT COUNT(*) FROM entities WHERE dataset=? AND hidden=0 AND demo=0", (s,)).fetchone()[0]) for s in slugs}
            for slug, n in got.items():
                c.execute("INSERT INTO dataset_counts(slug,n,updated_at) VALUES(?,?,?) ON CONFLICT(slug) DO UPDATE SET n=excluded.n, updated_at=excluded.updated_at",
                          (slug, n, now))
        return got

    def create_dataset(self, slug: str, title: str, summary: str, country: str, definition: dict[str, Any], owner: int | None,
                       status: str = "draft") -> str:
        """A new page made in the workspace. Picks a free slug."""
        base, n = slug, 2
        while self.dataset(slug):
            slug = f"{base}-{n}"; n += 1
        definition = {**definition, "slug": slug}
        with self.conn() as c:
            c.execute("""INSERT INTO datasets(slug, title, summary, country, definition, owner, status, created_at)
                         VALUES(?,?,?,?,?,?,?,?)""", (slug, title, summary, country, json.dumps(definition), owner, status, time.time()))
        return slug

    def update_definition(self, slug: str, title: str, summary: str, country: str, definition: dict[str, Any]) -> None:
        with self.conn() as c:
            c.execute("UPDATE datasets SET title=?, summary=?, country=?, definition=? WHERE slug=?",
                      (title, summary, country, json.dumps({**definition, "slug": slug}), slug))

    def set_status(self, slug: str, status: str, note: str | None = None) -> None:
        with self.conn() as c:
            if note is None:
                c.execute("UPDATE datasets SET status=? WHERE slug=?", (status, slug))
            else:
                c.execute("UPDATE datasets SET status=?, review_note=? WHERE slug=?", (status, note, slug))

    def delete_dataset(self, slug: str) -> None:
        self.clear_dataset(slug)
        with self.conn() as c:
            c.execute("DELETE FROM jobs WHERE dataset=?", (slug,))
            c.execute("DELETE FROM corrections WHERE dataset=?", (slug,))
            c.execute("DELETE FROM datasets WHERE slug=?", (slug,))

    def dataset(self, slug: str) -> dict[str, Any] | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM datasets WHERE slug=?", (slug,)).fetchone()
        return dict(r) if r else None

    # ------------------------------------------------------------------ entities & facts
    def upsert_entity(self, dataset: str, name: str, **fields: Any) -> str:
        slug = fields.pop("slug", None) or slugify(name)
        eid = f"{dataset}:{slug}"
        cols = {k: v for k, v in fields.items() if k in ("city", "region", "website", "lat", "lon", "demo")}
        with self.conn() as c:
            c.execute("INSERT INTO entities(id, dataset, name, slug, updated_at, created_at) VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
                      (eid, dataset, name, slug, time.time(), time.time()))
            for k, v in cols.items():
                if v not in (None, ""):
                    c.execute(f"UPDATE entities SET {k}=?, updated_at=? WHERE id=?", (v, time.time(), eid))
        return eid

    def add_fact(self, entity: str, field: str, value: str, source_url: str, source_type: str, observed_at: float | None = None) -> None:
        value = (value or "").strip()
        if not value:
            return
        with self.conn() as c:
            c.execute("""INSERT INTO facts(entity, field, value, source_url, source_type, observed_at) VALUES(?,?,?,?,?,?)
                         ON CONFLICT(entity, field, value, source_url) DO UPDATE SET observed_at=excluded.observed_at""",
                      (entity, field, value[:2000], source_url, source_type, observed_at or time.time()))

    def facts(self, entity: str) -> list[dict[str, Any]]:
        with self.conn() as c:
            rows = c.execute("SELECT * FROM facts WHERE entity=? ORDER BY field, observed_at DESC", (entity,)).fetchall()
        return [dict(r) for r in rows]

    def clear_field(self, entity: str, field: str) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM facts WHERE entity=? AND field=?", (entity, field))

    def set_description(self, entity: str, text: str, sources: list[str], products: list[str]) -> None:
        with self.conn() as c:
            c.execute("UPDATE entities SET description=?, description_sources=?, products=?, updated_at=? WHERE id=?",
                      (text, json.dumps(sources), json.dumps(products), time.time(), entity))

    def entity(self, dataset: str, slug: str) -> dict[str, Any] | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM entities WHERE dataset=? AND slug=? AND hidden=0", (dataset, slug)).fetchone()
        return self._entity(dict(r)) if r else None

    def entities(self, dataset: str) -> list[dict[str, Any]]:
        with self.conn() as c:
            rows = c.execute("SELECT * FROM entities WHERE dataset=? AND hidden=0 ORDER BY lower(name)", (dataset,)).fetchall()
            by: dict[str, list[dict[str, Any]]] = {}
            for f in c.execute("""SELECT f.* FROM facts f JOIN entities e ON e.id=f.entity WHERE e.dataset=? AND e.hidden=0
                                  ORDER BY f.field, f.observed_at DESC""", (dataset,)).fetchall():
                by.setdefault(f["entity"], []).append(dict(f))
        return [self._entity(dict(r), by.get(r["id"], [])) for r in rows]

    def entities_page(self, dataset: str, offset: int, limit: int) -> tuple[list[dict[str, Any]], int]:
        """One page of a dataset's businesses (with their facts), and how many there are in total."""
        with self.conn() as c:
            total = c.execute("SELECT COUNT(*) FROM entities WHERE dataset=? AND hidden=0", (dataset,)).fetchone()[0]
            rows = c.execute("SELECT * FROM entities WHERE dataset=? AND hidden=0 ORDER BY lower(name), id LIMIT ? OFFSET ?",
                             (dataset, limit, offset)).fetchall()
            by: dict[str, list[dict[str, Any]]] = {}
            ids = [r["id"] for r in rows]
            if ids:
                marks = ",".join("?" * len(ids))
                for f in c.execute(f"SELECT * FROM facts WHERE entity IN ({marks}) ORDER BY field, observed_at DESC", ids).fetchall():
                    by.setdefault(f["entity"], []).append(dict(f))
        return [self._entity(dict(r), by.get(r["id"], [])) for r in rows], int(total)

    def _entity(self, e: dict[str, Any], facts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        e["products"] = json.loads(e.get("products") or "[]")
        e["description_sources"] = json.loads(e.get("description_sources") or "[]")
        facts = self.facts(e["id"]) if facts is None else facts
        facts = compact_facts(e) + list(facts)
        if not e.get("description") and e.get("extra"):
            e["description"] = compact_description(e)
            e["description_sources"] = [facts[0]["source_url"]] if facts else []
        e["facts"] = facts
        contacts: dict[str, list[dict[str, Any]]] = {}
        for f in facts:
            if f["field"] in CONTACT_FIELDS:
                contacts.setdefault(f["field"], [])
                if f["value"] not in [x["value"] for x in contacts[f["field"]]]:
                    contacts[f["field"]].append(f)
        e["contacts"] = contacts
        from .gaps import ORDER, category, helper, label
        gaps = []
        for f in facts:
            if f["field"] == "gap":
                code, _, detail = f["value"].partition(": ")
                gaps.append({"code": code, "label": label(code), "helper": helper(code), "category": category(code), "detail": detail,
                             "source_url": f["source_url"], "observed_at": f["observed_at"]})
        e["gaps"] = sorted(gaps, key=lambda g: ORDER.index(g["code"]) if g["code"] in ORDER else 99)
        e["gap_codes"] = [g["code"] for g in e["gaps"]]
        e["sources"] = sorted({f["source_url"] for f in facts if f["source_type"] != "check"})
        e["checked_at"] = max([f["observed_at"] for f in facts], default=e.get("updated_at"))
        return e

    def hide(self, entity: str) -> None:
        self._search_cache.clear()
        with self.conn() as c:
            c.execute("UPDATE entities SET hidden=1, updated_at=? WHERE id=?", (time.time(), entity))
            c.execute("DELETE FROM search WHERE entity=?", (entity,))

    def clear_dataset(self, dataset: str, demo_only: bool = False) -> None:
        with self.conn() as c:
            ids = [r[0] for r in c.execute("SELECT id FROM entities WHERE dataset=?" + (" AND demo=1" if demo_only else ""), (dataset,))]
            for eid in ids:
                c.execute("DELETE FROM search WHERE entity=?", (eid,))
                c.execute("DELETE FROM entities WHERE id=?", (eid,))


    def listing_condition(self, scope="businesses"):
        if scope == "all":
            return "1=1"
        return """(e.dataset NOT LIKE 'registered-businesses-%'
             AND NOT (COALESCE(e.website,'')='' AND COALESCE(e.extra,'')=''
                      AND EXISTS (SELECT 1 FROM facts legal WHERE legal.entity=e.id AND legal.source_type='gleif')
                      AND NOT EXISTS (SELECT 1 FROM facts evidence WHERE evidence.entity=e.id AND evidence.source_type NOT IN ('gleif','check')))
             AND NOT EXISTS (SELECT 1 FROM facts closed WHERE closed.entity=e.id AND closed.field='operating_status'
                              AND closed.value IN ('closed','permanently_closed','temporarily_closed','dissolved'))
             AND e.extra NOT LIKE '%permanently_closed%' AND e.extra NOT LIKE '%temporarily_closed%')"""

    def home_directory(self):
        with self.conn() as c:
            rows=c.execute("""SELECT d.slug,d.title,d.country,d.status,d.built_at,COUNT(e.id) AS n,
                         COALESCE(SUM(CASE WHEN e.created_at>=? THEN 1 ELSE 0 END),0) AS today
                         FROM datasets d JOIN entities e ON e.dataset=d.slug AND e.hidden=0 AND e.demo=0
                         WHERE d.status IN ('published','discovered') AND """+self.listing_condition()+
                         " GROUP BY d.slug,d.title,d.country,d.status,d.built_at", (int(time.time()//86400)*86400,)).fetchall()
        return [dict(r) for r in rows]

    def _contact_condition(self, field):
        if field not in CONTACT_FIELDS:
            return "1=0"
        direct = "e.website<>'' OR " if field == "website" else ""
        return "("+direct+"e.extra LIKE '%\""+field+"\":%' OR EXISTS (SELECT 1 FROM facts cf WHERE cf.entity=e.id AND cf.field='"+field+"'))"

    def entity_page(self, dataset, filters=None, page=1, per_page=50):
        """Bounded country/topic pages: filter and page in SQL, fetch facts only for displayed rows."""
        filters=filters or {}; page=max(1,int(page)); per_page=min(100,max(1,int(per_page)))
        base=" FROM entities e WHERE e.dataset=? AND e.hidden=0"
        args=[dataset]; clauses=[]
        if filters.get('city'): clauses.append('lower(e.city)=lower(?)');args.append(filters['city'])
        if filters.get('product'): clauses.append('e.products LIKE ?');args.append('%'+json.dumps(filters['product'])[1:-1]+'%')
        if filters.get('q'): clauses.append("lower(e.name || ' ' || e.products || ' ' || e.description) LIKE ?");args.append('%'+filters['q'].lower()+'%')
        if filters.get('channel'): clauses.append(self._contact_condition(filters['channel']))
        if filters.get('lacks'): clauses.append("EXISTS (SELECT 1 FROM facts gf WHERE gf.entity=e.id AND gf.field='gap' AND gf.value LIKE ?)");args.append(filters['lacks']+': %')
        where=base+((' AND '+' AND '.join(clauses)) if clauses else '')
        with self.conn() as c:
            total=c.execute('SELECT COUNT(*)'+where,args).fetchone()[0]
            raw=c.execute('SELECT e.*'+where+' ORDER BY lower(e.name), e.id LIMIT ? OFFSET ?',[*args,per_page,(page-1)*per_page]).fetchall()
            rows=self._batch_entities(c,raw)
            all_total=c.execute('SELECT COUNT(*)'+base,[dataset]).fetchone()[0]
            cities=[r[0] for r in c.execute('SELECT DISTINCT e.city'+base+" AND e.city<>'' ORDER BY e.city",[dataset])]
            products=sorted({p for r in c.execute('SELECT DISTINCT e.products'+base,[dataset]) for p in json.loads(r[0] or '[]')})
            counts={field:c.execute('SELECT COUNT(*)'+base+' AND '+self._contact_condition(field),[dataset]).fetchone()[0] for field in ('phone','email','whatsapp','telegram')}
            gaps=c.execute("SELECT f.value,COUNT(DISTINCT f.entity) FROM facts f JOIN entities e ON e.id=f.entity WHERE e.dataset=? AND e.hidden=0 AND f.field='gap' GROUP BY f.value",[dataset]).fetchall()
            gap_counts={}
            for r in gaps:
                code=r[0].split(':',1)[0];gap_counts[code]=gap_counts.get(code,0)+r[1]
        return dict(rows=rows,total=all_total,filtered_total=total,page=page,per_page=per_page,cities=cities,products=products,counts=counts,gap_counts=gap_counts)

    def _batch_entities(self,c,raw):
        by={}; ids=[r['id'] for r in raw]
        if ids:
            marks=','.join('?' for _ in ids)
            for f in c.execute(f'SELECT * FROM facts WHERE entity IN ({marks}) ORDER BY field,observed_at DESC',ids):
                by.setdefault(f['entity'],[]).append(dict(f))
        return [self._entity(dict(r),by.get(r['id'],[])) for r in raw]

    def opportunity_page(self,lacks,country='',kind='',channel='',limit=200):
        base=" FROM entities e JOIN datasets d ON d.slug=e.dataset WHERE e.hidden=0 AND d.status IN ('published','discovered') AND EXISTS (SELECT 1 FROM facts f WHERE f.entity=e.id AND f.field='gap' AND f.value LIKE ?)"
        args=[lacks+': %']
        if country:base+=' AND d.country=?';args.append(country)
        if channel:base+=' AND '+self._contact_condition(channel)
        if kind:
            base+=" AND lower(e.name || ' ' || e.products || ' ' || d.title) LIKE ?";args.append('%'+kind.lower().rstrip('s')+'%')
        with self.conn() as c:
            total=c.execute('SELECT COUNT(*)'+base,args).fetchone()[0]
            raw=c.execute('SELECT e.*'+base+' ORDER BY lower(e.name),e.id LIMIT ?',[*args,limit]).fetchall()
            rows=self._batch_entities(c,raw)
        return rows,total

    # ------------------------------------------------------------------ search
    def index_entities(self, ids: list[str]) -> None:
        """Add or refresh the search entries of these businesses only (fast for big imports)."""
        self._search_cache.clear()
        if not ids:
            return
        with self.conn() as c:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                marks = ",".join("?" * len(chunk))
                if self.pg:
                    c.execute(f"""INSERT INTO search(entity,dataset,doc) SELECT id,dataset, setweight(to_tsvector('simple',name),'A')
                                  || setweight(to_tsvector('simple',COALESCE(city,'') || ' ' || COALESCE(region,'') || ' ' || products),'B')
                                  || to_tsvector('simple',COALESCE(description,'')) FROM entities WHERE id IN ({marks}) AND hidden=0
                                  ON CONFLICT(entity) DO UPDATE SET dataset=excluded.dataset, doc=excluded.doc""", chunk)
                else:
                    c.execute(f"DELETE FROM search WHERE entity IN ({marks})", chunk)
                    for r in c.execute(f"SELECT id, dataset, name, city, products, description FROM entities WHERE id IN ({marks}) AND hidden=0", chunk).fetchall():
                        c.execute("INSERT INTO search(entity, dataset, name, city, products, description) VALUES(?,?,?,?,?,?)",
                                  (r["id"], r["dataset"], r["name"], r["city"], " ".join(json.loads(r["products"] or "[]")), r["description"]))

    def reindex(self, dataset: str) -> None:
        self._search_cache.clear()
        with self.conn() as c:
            c.execute("DELETE FROM search WHERE dataset=?", (dataset,))
            if self.pg:
                c.execute("INSERT INTO search(entity,dataset,doc) SELECT id,dataset, setweight(to_tsvector('simple',name),'A') || setweight(to_tsvector('simple',COALESCE(city,'') || ' ' || products),'B') || to_tsvector('simple',COALESCE(description,'')) FROM entities WHERE dataset=? AND hidden=0 ON CONFLICT(entity) DO UPDATE SET doc=excluded.doc", (dataset,))
                return
            for r in c.execute("SELECT id, name, city, products, description FROM entities WHERE dataset=? AND hidden=0", (dataset,)).fetchall():
                products = " ".join(json.loads(r["products"] or "[]"))
                if self.pg:
                    c.execute("""INSERT INTO search(entity, dataset, doc) VALUES(?, ?, setweight(to_tsvector('simple', ?::text), 'A')
                                 || setweight(to_tsvector('simple', ?::text || ' ' || ?::text), 'B') || to_tsvector('simple', ?::text))
                                 ON CONFLICT(entity) DO UPDATE SET dataset=excluded.dataset, doc=excluded.doc""",
                              (r["id"], dataset, r["name"], r["city"] or "", products, r["description"] or ""))
                else:
                    c.execute("INSERT INTO search(entity, dataset, name, city, products, description) VALUES(?,?,?,?,?,?)",
                              (r["id"], dataset, r["name"], r["city"], products, r["description"]))

    def search(self, query: str, limit: int = 50, published_only: bool = True, country: str | None = None) -> list[dict[str, Any]]:
        return self.search_page(query, country=country, per_page=limit, published_only=published_only, scope="all")["rows"]

    def search_page(self, query: str, country: str | None = None, page: int = 1, per_page: int = 25,
                    published_only: bool = True, scope: str = "businesses", sort: str = "relevance", city: str = "", online: bool = False, preferred_country: str = "") -> dict[str, Any]:
        """Every saved business matching the words, across all pages. Words are singularised and widened with synonyms; all
        words must match, and if nothing does, any word may. Returns rows, total and a per-country breakdown."""
        from .textsearch import concepts, fts5_query, pg_tsquery
        groups = concepts(query)
        empty = {"rows": [], "total": 0, "countries": [], "relaxed": False, "page": page, "per_page": per_page}
        if not groups and not query.strip():
            return empty
        page, per_page = max(1, int(page)), max(1, min(100, int(per_page)))
        cache_key=(query,country,page,per_page,published_only,scope,sort,city,online,preferred_country)
        cached=self._search_cache.get(cache_key)
        if cached and time.monotonic()-cached[0]<30:
            return deepcopy(cached[1])
        status = "(d.status IN ('published','discovered') OR ?=0) AND "+self.listing_condition(scope)
        extra_args=[]
        if city:
            status += " AND lower(e.city) LIKE ?"
            extra_args.append('%'+city.lower()+'%')
        if online:
            status += " AND e.website<>''"
        order = "CASE WHEN lower(e.name)=? THEN 0 ELSE 1 END, "
        if sort == 'rated': order += 'rating DESC NULLS LAST, reviews DESC, score DESC, '
        if sort == 'recent': order += 'e.updated_at DESC, '
        category_args = []
        if sort == 'relevance' and len(groups) == 1:
            # A bank category is a closer match than a school merely named "Banking College".
            terms = list(dict.fromkeys(groups[0]))[:8]
            primary = groups[0][0]
            order += "CASE WHEN (lower(e.products) LIKE ? OR lower(e.products) LIKE ? OR lower(d.title) LIKE ?) THEN 0 WHEN (" + " OR ".join("lower(e.products) LIKE ?" for _ in terms) + ") THEN 1 ELSE 2 END, "
            category_args = ['%"'+primary+'"%', '%"'+primary+' %', primary+' %', *['%"' + term + '%' for term in terms]]
        order += "(CASE WHEN e.website<>'' THEN 0 ELSE 1 END), rank DESC, lower(e.name)"
        for mode in ("and", "or") if len(groups) > 1 and scope == "all" else ("and",):
            with self.conn() as c:
                if self.pg:
                    q = pg_tsquery(groups, mode)
                    base = (" FROM search s JOIN entities e ON e.id = s.entity JOIN datasets d ON d.slug = s.dataset"
                            " WHERE "+("s.doc @@ to_tsquery('simple', ?::text) AND " if groups else "")+"e.hidden=0 AND " + status)
                    args: list[Any] = ([q] if groups else [])+[int(published_only),*extra_args]
                    rank = "ts_rank(s.doc, to_tsquery('simple', ?::text))" if groups else "0.0"
                    rank_args = [q] if groups else []
                else:
                    q = fts5_query(groups, mode)
                    base = (" FROM search s JOIN entities e ON e.id = s.entity JOIN datasets d ON d.slug = s.dataset"
                            " WHERE "+("search MATCH ? AND " if groups else "")+"e.hidden=0 AND " + status)
                    args = ([q] if groups else [])+[int(published_only),*extra_args]
                    rank = "-bm25(search)" if groups else "0.0"
                    rank_args = []
                facet = c.execute("SELECT d.country AS country, COUNT(*) AS n" + base + " GROUP BY d.country ORDER BY n DESC", args).fetchall()
                countries = [{"code": r["country"], "n": int(r["n"])} for r in facet if r["country"]]
                cwhere, cargs = ("", []) if not country else (" AND d.country=?", [country])
                total = sum(x["n"] for x in countries if not country or x["code"] == country)
                if not total:
                    if mode == "and" and len(groups) > 1:
                        continue
                    return {**empty, "countries": countries}
                select = (
                    "SELECT e.id AS entity, e.dataset, e.slug, e.name, e.city, e.region, e.products, e.description, e.website, e.lat, e.lon,"
                    " e.extra, e.updated_at, d.status AS dataset_status, d.country, d.title AS dataset_title,"
                    " (SELECT value FROM facts f WHERE f.entity=e.id AND f.field='phone' LIMIT 1) AS phone,"
                    " (SELECT value FROM facts f WHERE f.entity=e.id AND f.field='email' LIMIT 1) AS email,"
                    " (SELECT value FROM facts f WHERE f.entity=e.id AND f.field='whatsapp' LIMIT 1) AS whatsapp,"
                    " (SELECT AVG(rating) FROM business_reviews r WHERE r.entity=e.id AND r.hidden=0) AS rating,"
                    " (SELECT COUNT(*) FROM business_reviews r WHERE r.entity=e.id AND r.hidden=0) AS reviews,"
                    " (SELECT COALESCE(SUM(value),0) FROM business_votes v WHERE v.entity=e.id) AS score, "
                )
                if not country and sort == 'relevance' and len(countries)>1:
                    # Worldwide search interleaves countries. A rich local topic must not fill every result.
                    window_order=order.replace('d.title','e.dataset_title')
                    chosen=c.execute("WITH candidates AS MATERIALIZED (SELECT e.id,e.name,e.products,e.website,d.country,d.title AS dataset_title,"+rank+" AS rank"+base+"), "
                                     "balanced AS (SELECT e.id,e.country,e.rank,e.name,CASE WHEN lower(e.name)=? THEN 0 ELSE 1 END AS exact_match, "
                                     "ROW_NUMBER() OVER (PARTITION BY e.country ORDER BY "+window_order+") AS country_position FROM candidates e) "
                                     "SELECT id,rank FROM balanced ORDER BY exact_match,CASE WHEN country=? THEN 0 ELSE 1 END,country_position,rank DESC,country,lower(name) LIMIT ? OFFSET ?",
                                     [*rank_args,*args,query.lower(),query.lower(),*category_args,preferred_country,per_page,(page-1)*per_page]).fetchall()
                    ids=[r['id'] for r in chosen]
                    raw=c.execute(select+"0.0 AS rank FROM entities e JOIN datasets d ON d.slug=e.dataset WHERE e.id IN ("+','.join('?' for _ in ids)+")",ids).fetchall() if ids else []
                    by_id={r['entity']:dict(r) for r in raw}
                    rows=[{**by_id[r['id']], 'rank':r['rank']} for r in chosen]
                else:
                    local_order=("CASE WHEN d.country=? THEN 0 ELSE 1 END, " if preferred_country and not country else "")+order
                    location_args=[preferred_country] if preferred_country and not country else []
                    rows=c.execute(select+rank+" AS rank"+base+cwhere+" ORDER BY "+local_order+" LIMIT ? OFFSET ?",
                                   [*rank_args,*args,*cargs,*location_args,query.lower(),*category_args,per_page,(page-1)*per_page]).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["products"] = json.loads(d.get("products") or "[]")
                try:
                    extra = json.loads(d.pop("extra", "") or "{}")
                except ValueError:
                    extra = {}
                for k in ("phone", "email", "whatsapp"):
                    d[k] = d.get(k) or extra.get(k)
                d["rating"] = round(float(d["rating"]), 1) if d.get("rating") is not None else None
                out.append(d)
            result={"rows": out, "total": total, "countries": countries, "relaxed": mode == "or", "page": page, "per_page": per_page}
            self._search_cache[cache_key]=(time.monotonic(),deepcopy(result))
            while len(self._search_cache)>128: self._search_cache.popitem(last=False)
            return result
        return empty

    # ------------------------------------------------------------------ corrections
    def add_correction(self, **fields: Any) -> int:
        keys = ("entity", "dataset", "kind", "field", "value", "evidence_url", "message", "contact", "is_owner")
        vals = [fields.get(k, "") for k in keys]
        with self.conn() as c:
            cur = c.execute(f"INSERT INTO corrections({', '.join(keys)}, created_at) VALUES({', '.join('?' * len(keys))}, ?)",
                            (*vals, time.time()))
            return int(cur.lastrowid)

    def corrections(self, status: str = "open", datasets: list[str] | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM corrections WHERE status=?", [status]
        if datasets is not None:
            if not datasets:
                return []
            sql += f" AND dataset IN ({','.join('?' * len(datasets))})"; args += datasets
        with self.conn() as c:
            return [dict(r) for r in c.execute(sql + " ORDER BY created_at", args).fetchall()]

    def correction(self, cid: int) -> dict[str, Any] | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM corrections WHERE id=?", (cid,)).fetchone()
        return dict(r) if r else None

    def review(self, cid: int, approve: bool) -> dict[str, Any] | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM corrections WHERE id=?", (cid,)).fetchone()
            if not r:
                return None
            c.execute("UPDATE corrections SET status=?, reviewed_at=? WHERE id=?", ("approved" if approve else "rejected", time.time(), cid))
        row = dict(r)
        if approve and row["entity"]:
            if row["kind"] == "remove":
                self.hide(row["entity"])
            elif row["field"] and row["value"]:
                self.add_fact(row["entity"], row["field"], row["value"], row["evidence_url"] or "correction", "correction")
        return row




    # ------------------------------------------------------------------ meta
    def meta(self, key: str, default: str | None = None) -> str | None:
        with self.conn() as c:
            r = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else default

    def set_meta(self, key: str, value: str) -> None:
        with self.conn() as c:
            c.execute("INSERT INTO meta(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    # ------------------------------------------------------------------ users
    def create_user(self, email: str, name: str, password_hash: str, role: str = "member") -> int:
        with self.conn() as c:
            cur = c.execute("INSERT INTO users(email, name, password, role, created_at) VALUES(?,?,?,?,?)",
                            (email.lower().strip(), name.strip(), password_hash, role, time.time()))
            return int(cur.lastrowid)

    def user(self, uid: int | None = None, email: str | None = None) -> dict[str, Any] | None:
        with self.conn() as c:
            if uid is not None:
                r = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            else:
                r = c.execute("SELECT * FROM users WHERE email=?", ((email or "").lower().strip(),)).fetchone()
        return dict(r) if r else None

    def identity_user(self, provider: str, subject: str) -> dict[str, Any] | None:
        with self.conn() as c:
            r = c.execute("SELECT u.* FROM identities i JOIN users u ON u.id=i.user_id WHERE i.provider=? AND i.subject=?", (provider, subject)).fetchone()
        return dict(r) if r else None

    def link_identity(self, user_id: int, provider: str, subject: str, email: str) -> None:
        with self.conn() as c:
            c.execute("INSERT INTO identities(provider, subject, user_id, email, created_at) VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING",
                      (provider, subject, user_id, email, time.time()))

    def identities(self, user_id: int) -> list[dict[str, Any]]:
        with self.conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM identities WHERE user_id=? ORDER BY created_at", (user_id,))]

    def users(self) -> list[dict[str, Any]]:
        with self.conn() as c:
            rows = c.execute("""SELECT u.*, (SELECT COUNT(*) FROM datasets d WHERE d.owner=u.id) AS pages
                                FROM users u ORDER BY u.created_at""").fetchall()
        return [dict(r) for r in rows]

    def user_count(self) -> int:
        with self.conn() as c:
            return int(c.execute("SELECT COUNT(*) FROM users").fetchone()[0])

    def update_user(self, uid: int, **fields: Any) -> None:
        allowed = {k: v for k, v in fields.items() if k in ("name", "password", "role", "disabled", "last_login")}
        if not allowed:
            return
        with self.conn() as c:
            c.execute(f"UPDATE users SET {', '.join(f'{k}=?' for k in allowed)} WHERE id=?", (*allowed.values(), uid))

    def delete_user(self, uid: int) -> None:
        with self.conn() as c:
            c.execute("UPDATE datasets SET owner=NULL WHERE owner=?", (uid,))
            c.execute("DELETE FROM users WHERE id=?", (uid,))

    # ------------------------------------------------------------------ jobs
    def add_job(self, dataset: str, user_id: int | None, kind: str = "build", priority: int = 5) -> int:
        with self.conn() as c:
            cur = c.execute("INSERT INTO jobs(dataset, user_id, kind, priority, created_at) VALUES(?,?,?,?,?)",
                            (dataset, user_id, kind, priority, time.time()))
            return int(cur.lastrowid)

    def job(self, jid: int) -> dict[str, Any] | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        return dict(r) if r else None

    def jobs(self, dataset: str | None = None, user_id: int | None = None, status: tuple[str, ...] | None = None,
             limit: int = 50) -> list[dict[str, Any]]:
        where, args = [], []
        if dataset:
            where.append("j.dataset=?"); args.append(dataset)
        if user_id is not None:
            where.append("j.user_id=?"); args.append(user_id)
        if status:
            where.append(f"j.status IN ({','.join('?' * len(status))})"); args += list(status)
        sql = ("SELECT j.*, d.title FROM jobs j LEFT JOIN datasets d ON d.slug=j.dataset"
               + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY j.id DESC LIMIT ?")
        with self.conn() as c:
            return [dict(r) for r in c.execute(sql, (*args, limit)).fetchall()]

    def claim_job(self, dataset: str | None = None) -> dict[str, Any] | None:
        with self.conn() as c:
            if dataset:
                r = c.execute("SELECT * FROM jobs WHERE status='queued' AND dataset=? ORDER BY priority, id LIMIT 1", (dataset,)).fetchone()
            else:
                r = c.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY priority, id LIMIT 1").fetchone()
            if not r:
                return None
            n = c.execute("UPDATE jobs SET status='running', started_at=? WHERE id=? AND status='queued'", (time.time(), r["id"])).rowcount
        return dict(r) if n else None

    def job_log(self, jid: int, line: str) -> None:
        with self.conn() as c:
            c.execute("UPDATE jobs SET log = log || ? WHERE id=?", (line.rstrip() + "\n", jid))

    def finish_job(self, jid: int, status: str, stats: dict[str, Any] | None = None) -> None:
        with self.conn() as c:
            c.execute("UPDATE jobs SET status=?, stats=?, finished_at=? WHERE id=?", (status, json.dumps(stats or {}), time.time(), jid))
            row = c.execute("SELECT dataset FROM jobs WHERE id=?", (jid,)).fetchone()
        if row and self.dataset(row[0]):
            self.recount([row[0]])                     # the page's business count is current as soon as its build ends

    def cancel_job(self, jid: int) -> None:
        with self.conn() as c:
            c.execute("UPDATE jobs SET cancel=1 WHERE id=? AND status='running'", (jid,))
            c.execute("UPDATE jobs SET status='cancelled', finished_at=? WHERE id=? AND status='queued'", (time.time(), jid))

    def requeue_interrupted(self, older_than: float | None = None) -> int:
        """Jobs marked running when nothing is running them: all of them at start-up, or (older_than) ones started that many
        seconds ago, which a host with a time limit stopped."""
        with self.conn() as c:
            if older_than is None:
                return c.execute("UPDATE jobs SET status='queued', log = log || 'Restarted after the server stopped.\n' "
                                 "WHERE status='running'").rowcount
            return c.execute("UPDATE jobs SET status='queued', log = log || 'Picked up again by the crawler.\n' "
                             "WHERE status='running' AND started_at < ?", (time.time() - older_than,)).rowcount

    def jobs_today(self, user_id: int) -> int:
        with self.conn() as c:
            return int(c.execute("SELECT COUNT(*) FROM jobs WHERE user_id=? AND created_at>?", (user_id, time.time() - 86400)).fetchone()[0])

    # ------------------------------------------------------------------ shortlists
    def create_list(self, user_id: int, name: str) -> int:
        with self.conn() as c:
            return int(c.execute("INSERT INTO lists(user_id, name, created_at) VALUES(?,?,?)", (user_id, name.strip()[:80] or "Shortlist", time.time())).lastrowid)

    def lists(self, user_id: int) -> list[dict[str, Any]]:
        with self.conn() as c:
            rows = c.execute("""SELECT l.*, (SELECT COUNT(*) FROM list_items i WHERE i.list_id=l.id) AS n FROM lists l
                                WHERE l.user_id=? ORDER BY l.created_at DESC""", (user_id,)).fetchall()
        return [dict(r) for r in rows]

    def list_(self, lid: int, user_id: int) -> dict[str, Any] | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM lists WHERE id=? AND user_id=?", (lid, user_id)).fetchone()
        return dict(r) if r else None

    def rename_list(self, lid: int, user_id: int, name: str) -> None:
        with self.conn() as c:
            c.execute("UPDATE lists SET name=? WHERE id=? AND user_id=?", (name.strip()[:80] or "Shortlist", lid, user_id))

    def delete_list(self, lid: int, user_id: int) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM lists WHERE id=? AND user_id=?", (lid, user_id))

    def add_to_list(self, lid: int, entity: str, note: str = "") -> None:
        with self.conn() as c:
            c.execute("INSERT INTO list_items(list_id, entity, note, added_at) VALUES(?,?,?,?) ON CONFLICT(list_id, entity) DO UPDATE SET note=excluded.note",
                      (lid, entity, note[:500], time.time()))

    def remove_from_list(self, lid: int, entity: str) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM list_items WHERE list_id=? AND entity=?", (lid, entity))

    def list_items(self, lid: int) -> list[dict[str, Any]]:
        with self.conn() as c:
            rows = c.execute("""SELECT i.note, i.added_at, e.* FROM list_items i JOIN entities e ON e.id=i.entity
                                WHERE i.list_id=? AND e.hidden=0 ORDER BY i.added_at DESC""", (lid,)).fetchall()
        return [{**self._entity(dict(r)), "note": r["note"], "added_at": r["added_at"]} for r in rows]

    def saved_in(self, user_id: int, entity: str) -> list[int]:
        with self.conn() as c:
            return [r[0] for r in c.execute("""SELECT i.list_id FROM list_items i JOIN lists l ON l.id=i.list_id
                                               WHERE l.user_id=? AND i.entity=?""", (user_id, entity))]

    # ------------------------------------------------------------------ discovery & crawling
    def new_entities_since(self, ts: float) -> int:
        with self.conn() as c:
            return int(c.execute("SELECT COUNT(*) FROM entities WHERE created_at>=? AND hidden=0 AND demo=0", (ts,)).fetchone()[0])

    def entity_count(self) -> int:
        """All visible businesses, from the stored per-page counts (recounting 280,000+ rows takes seconds on a small database)."""
        with self.conn() as c:
            n = c.execute("SELECT COUNT(*), COALESCE(SUM(n),0) FROM dataset_counts").fetchone()
            if not n[0]:
                return int(c.execute("SELECT COUNT(*) FROM entities WHERE hidden=0 AND demo=0").fetchone()[0])
        self.datasets(status=None)            # brings any changed page up to date first
        with self.conn() as c:
            return int(c.execute("SELECT COALESCE(SUM(n),0) FROM dataset_counts").fetchone()[0])

    def daily_new(self, days: int = 14) -> list[tuple[str, int]]:
        with self.conn() as c:
            day = "to_char(to_timestamp(created_at) AT TIME ZONE 'UTC', 'YYYY-MM-DD')" if self.pg else "date(created_at, 'unixepoch')"
            rows = c.execute(f"""SELECT {day} AS day, COUNT(*) FROM entities
                                WHERE created_at>=? AND hidden=0 AND demo=0 GROUP BY day ORDER BY day""",
                             (time.time() - days * 86400,)).fetchall()
        return [(r[0], r[1]) for r in rows]

    def add_target(self, what: str, country: str, keywords: str = "", products: str = "", every_days: float = 14,
                   created_by: int | None = None) -> int | None:
        with self.conn() as c:
            cur = c.execute("""INSERT INTO crawl_targets(what, country, keywords, products, every_days, created_by, created_at)
                               VALUES(?,?,?,?,?,?,?) ON CONFLICT(what, country) DO NOTHING""",
                            (what.strip(), country.upper(), keywords, products, every_days, created_by, time.time()))
            return int(cur.lastrowid) if cur.rowcount else None

    def targets(self) -> list[dict[str, Any]]:
        with self.conn() as c:
            rows = c.execute("""SELECT t.*, (SELECT COUNT(*) FROM entities e WHERE e.dataset=t.dataset AND e.hidden=0) AS n
                                FROM crawl_targets t ORDER BY t.enabled DESC, COALESCE(t.last_run, 0), t.id""").fetchall()
        return [dict(r) for r in rows]

    def target(self, tid: int) -> dict[str, Any] | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM crawl_targets WHERE id=?", (tid,)).fetchone()
        return dict(r) if r else None

    def update_target(self, tid: int, **fields: Any) -> None:
        allowed = {k: v for k, v in fields.items() if k in ("enabled", "dataset", "last_run", "last_new", "every_days")}
        if allowed:
            with self.conn() as c:
                c.execute(f"UPDATE crawl_targets SET {', '.join(f'{k}=?' for k in allowed)} WHERE id=?", (*allowed.values(), tid))

    def delete_target(self, tid: int) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM crawl_targets WHERE id=?", (tid,))

    def due_targets(self, limit: int) -> list[dict[str, Any]]:
        now = time.time()
        with self.conn() as c:
            rows = c.execute("""SELECT * FROM crawl_targets WHERE enabled=1 AND (last_run IS NULL OR last_run < ? - every_days*86400)
                                ORDER BY COALESCE(last_run, 0), id LIMIT ?""", (now, limit)).fetchall()
        return [dict(r) for r in rows]

    def log_search(self, q: str, what: str | None, country: str | None, dataset: str | None, started: bool,
                   user_id: int | None = None) -> None:
        with self.conn() as c:
            c.execute("INSERT INTO searches(q, what, country, dataset, started, created_at, user_id) VALUES(?,?,?,?,?,?,?)",
                      (q[:200], what, country, dataset, int(started), time.time(), user_id))

    def search_history(self, user_id: int, limit: int = 50) -> list[dict[str, Any]]:
        with self.conn() as c:
            rows = c.execute("""SELECT h.q, h.dataset, h.last, h.times, d.title,
                                (SELECT COUNT(*) FROM entities e WHERE e.dataset=h.dataset AND e.hidden=0) AS n
                                FROM (SELECT MAX(s.q) AS q, MAX(s.dataset) AS dataset, MAX(s.created_at) AS last, COUNT(*) AS times
                                      FROM searches s WHERE s.user_id=? GROUP BY lower(s.q)) h
                                LEFT JOIN datasets d ON d.slug=h.dataset ORDER BY h.last DESC LIMIT ?""", (user_id, limit)).fetchall()
        return [dict(r) for r in rows]

    # monitors: saved searches that are re-checked and report new businesses
    def add_monitor(self, user_id: int, q: str, dataset: str, lens: str) -> int:
        with self.conn() as c:
            return int(c.execute("INSERT INTO monitors(user_id, q, dataset, lens, created_at, seen_at) VALUES(?,?,?,?,?,?)",
                                 (user_id, q[:200], dataset, lens, time.time(), time.time())).lastrowid)

    def monitors(self, user_id: int | None = None) -> list[dict[str, Any]]:
        sql = """SELECT m.*, d.title, d.built_at,
                 (SELECT COUNT(*) FROM entities e WHERE e.dataset=m.dataset AND e.hidden=0) AS n,
                 (SELECT COUNT(*) FROM entities e WHERE e.dataset=m.dataset AND e.hidden=0 AND e.created_at>m.seen_at) AS fresh
                 FROM monitors m LEFT JOIN datasets d ON d.slug=m.dataset"""
        with self.conn() as c:
            rows = c.execute(sql + (" WHERE m.user_id=?" if user_id is not None else "") + " ORDER BY m.created_at DESC",
                             (user_id,) if user_id is not None else ()).fetchall()
        return [dict(r) for r in rows]

    def monitor(self, mid: int, user_id: int) -> dict[str, Any] | None:
        return next((m for m in self.monitors(user_id) if m["id"] == mid), None)

    def touch_monitor(self, mid: int, **fields: Any) -> None:
        allowed = {k: v for k, v in fields.items() if k in ("seen_at", "lens", "last_run")}
        if allowed:
            with self.conn() as c:
                c.execute(f"UPDATE monitors SET {', '.join(f'{k}=?' for k in allowed)} WHERE id=?", (*allowed.values(), mid))

    def delete_monitor(self, mid: int, user_id: int) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM monitors WHERE id=? AND user_id=?", (mid, user_id))

    def popular_searches(self, days: int = 30, limit: int = 20) -> list[dict[str, Any]]:
        with self.conn() as c:
            rows = c.execute("""SELECT what, country, COUNT(*) AS n, MAX(created_at) AS last, MAX(dataset) AS dataset FROM searches
                                WHERE created_at>? AND what IS NOT NULL GROUP BY what, country ORDER BY n DESC, last DESC LIMIT ?""",
                             (time.time() - days * 86400, limit)).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ timeline: news, press releases, events
    def add_events(self, entity: str, events: list[dict[str, Any]], user_id: int | None = None) -> int:
        """Store timeline entries (headline, date, link). The same link twice for one company is stored once."""
        now, added = time.time(), 0
        with self.conn() as c:
            for ev in events:
                cur = c.execute("""INSERT INTO company_events(entity,kind,title,url,source,publisher,lang,happened_at,added_at,added_by)
                                   VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(entity,url) DO NOTHING""",
                                (entity, ev["kind"], ev["title"][:300], ev["url"][:1000], ev["source"], ev.get("publisher", "")[:120],
                                 ev.get("lang", "")[:20], float(ev["happened_at"]), now, user_id))
                added += max(0, cur.rowcount or 0)
        return added

    def events(self, entity: str, kind: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        with self.conn() as c:
            sql = "SELECT * FROM company_events WHERE entity=? AND hidden=0" + (" AND kind=?" if kind else "") + " ORDER BY happened_at DESC LIMIT ?"
            return [dict(r) for r in c.execute(sql, (entity, kind, limit) if kind else (entity, limit)).fetchall()]

    def event_summary(self, entity: str) -> dict[str, Any]:
        """Counts by kind, and coverage in the last 30 days against the 30 before, for one company."""
        now = time.time()
        with self.conn() as c:
            kinds = {r["kind"]: int(r["n"]) for r in c.execute("SELECT kind, COUNT(*) AS n FROM company_events WHERE entity=? AND hidden=0 GROUP BY kind", (entity,))}
            recent = c.execute("SELECT COUNT(*) FROM company_events WHERE entity=? AND hidden=0 AND happened_at>?", (entity, now - 30 * 86400)).fetchone()[0]
            before = c.execute("SELECT COUNT(*) FROM company_events WHERE entity=? AND hidden=0 AND happened_at BETWEEN ? AND ?",
                               (entity, now - 60 * 86400, now - 30 * 86400)).fetchone()[0]
            check = c.execute("SELECT * FROM event_checks WHERE entity=?", (entity,)).fetchone()
        return {"kinds": kinds, "total": sum(kinds.values()), "last30": int(recent), "prev30": int(before),
                "checked_at": check["checked_at"] if check else None, "feed": check["feed"] if check else ""}

    def hide_event(self, event_id: int) -> None:
        with self.conn() as c:
            c.execute("UPDATE company_events SET hidden=1 WHERE id=?", (event_id,))

    def event_check(self, entity: str) -> dict[str, Any] | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM event_checks WHERE entity=?", (entity,)).fetchone()
        return dict(r) if r else None

    def mark_event_check(self, entity: str, found: int, feed: str | None = None, error: str = "", feed_checked: bool = False) -> None:
        now = time.time()
        with self.conn() as c:
            old = c.execute("SELECT feed, feed_checked_at FROM event_checks WHERE entity=?", (entity,)).fetchone()
            feed_v = feed if feed is not None else (old["feed"] if old else "")
            feed_at = now if feed_checked else (old["feed_checked_at"] if old else None)
            c.execute("""INSERT INTO event_checks(entity,checked_at,found,feed,feed_checked_at,error) VALUES(?,?,?,?,?,?)
                         ON CONFLICT(entity) DO UPDATE SET checked_at=excluded.checked_at, found=excluded.found, feed=excluded.feed,
                         feed_checked_at=excluded.feed_checked_at, error=excluded.error""", (entity, now, found, feed_v or "", feed_at, error[:300]))

    def timeline_candidates(self, limit: int, stale_days: float = 7) -> list[dict[str, Any]]:
        """Who to check next: never checked first (companies with a website or a company-register entry before shops),
        then those checked longest ago; companies with news are rechecked every 2 days, others every stale_days."""
        now = time.time()
        with self.conn() as c:
            rows = c.execute(f"""SELECT e.id, e.dataset, e.slug, e.name, e.city, e.website, e.extra, ch.checked_at, ch.found, ch.feed, ch.feed_checked_at
                FROM entities e LEFT JOIN event_checks ch ON ch.entity=e.id
                WHERE e.hidden=0 AND (ch.entity IS NULL OR ch.checked_at < ? OR (ch.found > 0 AND ch.checked_at < ?))
                ORDER BY (CASE WHEN ch.entity IS NULL THEN 0 ELSE 1 END),
                         (CASE WHEN COALESCE(e.website,'')<>'' THEN 0 ELSE 1 END),
                         (CASE WHEN EXISTS (SELECT 1 FROM facts f WHERE f.entity=e.id AND f.source_type IN ('gleif','wikidata')) THEN 0 ELSE 1 END),
                         COALESCE(ch.checked_at, 0), e.created_at
                LIMIT ?""", (now - stale_days * 86400, now - 2 * 86400, limit)).fetchall()
        return [dict(r) for r in rows]

    def wikidata_id(self, entity: str) -> str:
        with self.conn() as c:
            for r in c.execute("SELECT source_url FROM facts WHERE entity=? AND source_type='wikidata' LIMIT 20", (entity,)):
                m = re.search(r"wikidata\.org/(?:wiki|entity)/(Q\d+)", r[0] or "")
                if m:
                    return m.group(1)
        return ""

    def add_stream(self, stories: list[dict[str, Any]], keep_days: int = 3) -> int:
        """All business news of the last three days (headline, link, kind), whether or not the company is listed yet."""
        now, added = time.time(), 0
        with self.conn() as c:
            for st in stories:
                cur = c.execute("""INSERT INTO news_stream(url,title,kind,publisher,lang,source_country,happened_at,added_at,entities)
                                   VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET entities=excluded.entities
                                   WHERE excluded.entities<>''""",
                                (st["url"][:1000], st["title"][:300], st["kind"], st.get("publisher", "")[:120], st.get("lang", ""),
                                 st.get("source_country", ""), float(st["happened_at"]), now, ",".join(st.get("entities", []))[:500]))
                added += max(0, cur.rowcount or 0)
            c.execute("DELETE FROM news_stream WHERE happened_at < ?", (now - keep_days * 86400,))
        return added

    def stream(self, kind: str | None = None, country: str | None = None, listed_only: bool = False, q: str = "",
               page: int = 1, per_page: int = 50) -> dict[str, Any]:
        where, args = ["1=1"], []
        if kind:
            where.append("kind=?"); args.append(kind)
        if country:
            where.append("source_country=?"); args.append(country)
        if listed_only:
            where.append("entities<>''")
        if q:
            where.append("lower(title) LIKE ?"); args.append("%" + q.lower().replace("%", "") + "%")
        w = " WHERE " + " AND ".join(where)
        with self.conn() as c:
            total = c.execute("SELECT COUNT(*) FROM news_stream" + w, args).fetchone()[0]
            rows = [dict(r) for r in c.execute("SELECT * FROM news_stream" + w + " ORDER BY happened_at DESC LIMIT ? OFFSET ?",
                                                [*args, per_page, (page - 1) * per_page])]
            kinds = {r["kind"]: int(r["n"]) for r in c.execute("SELECT kind, COUNT(*) AS n FROM news_stream GROUP BY kind")}
            places = [dict(r) for r in c.execute("SELECT source_country AS name, COUNT(*) AS n FROM news_stream WHERE source_country<>'' GROUP BY source_country ORDER BY n DESC LIMIT 30")]
            listed = c.execute("SELECT COUNT(*) FROM news_stream WHERE entities<>''").fetchone()[0]
            ids = {i for r in rows for i in (r["entities"] or "").split(",") if i}
            names = {}
            if ids:
                marks = ",".join("?" * len(ids))
                names = {r["id"]: dict(r) for r in c.execute(f"SELECT id, name, dataset, slug FROM entities WHERE id IN ({marks})", list(ids))}
        for r in rows:
            r["companies"] = [names[i] for i in (r["entities"] or "").split(",") if i in names]
        return {"rows": rows, "total": int(total), "kinds": kinds, "places": places, "listed": int(listed), "page": page, "per_page": per_page}

    def name_rows(self) -> list[tuple[str, str]]:
        with self.conn() as c:
            return [(r[0], r[1]) for r in c.execute("SELECT id, name FROM entities WHERE hidden=0")]

    def trends(self, country: str | None = None, kind: str | None = None, days: int = 90, category: str | None = None) -> dict[str, Any]:
        """What is happening across companies: activity by week and kind, who is most in the news (and rising), latest events."""
        now = time.time()
        since = now - days * 86400
        where = ["ev.hidden=0", "e.hidden=0", "ev.happened_at > ?", "ev.kind <> 'founded'"]
        args: list[Any] = [since]
        if country:
            where.append("d.country = ?"); args.append(country)
        if kind:
            where.append("ev.kind = ?"); args.append(kind)
        if category:
            where.append("lower(e.products) LIKE ?"); args.append("%" + category.lower().replace("%", "") + "%")
        base = " FROM company_events ev JOIN entities e ON e.id=ev.entity JOIN datasets d ON d.slug=e.dataset WHERE " + " AND ".join(where)
        week = "FLOOR((ev.happened_at - ?) / 604800)" if self.pg else "CAST((ev.happened_at - ?) / 604800 AS INTEGER)"
        with self.conn() as c:
            by_kind = {r["kind"]: int(r["n"]) for r in c.execute("SELECT ev.kind AS kind, COUNT(*) AS n" + base + " GROUP BY ev.kind", args)}
            weeks: dict[int, dict[str, int]] = {}
            for r in c.execute(f"SELECT {week} AS w, ev.kind AS kind, COUNT(*) AS n" + base + " GROUP BY w, ev.kind", [since, *args]):
                weeks.setdefault(int(r["w"]), {})[r["kind"]] = int(r["n"])
            last7, prev7 = now - 7 * 86400, now - 14 * 86400
            movers = [dict(r) for r in c.execute(
                "SELECT e.id AS entity, e.dataset, e.slug, e.name, e.products, d.country,"
                " SUM(CASE WHEN ev.happened_at > ? THEN 1 ELSE 0 END) AS week,"
                " SUM(CASE WHEN ev.happened_at BETWEEN ? AND ? THEN 1 ELSE 0 END) AS prev,"
                " SUM(CASE WHEN ev.kind IN ('legal','cutbacks') THEN 1 ELSE 0 END) AS negative,"
                " COUNT(*) AS total" + base + " GROUP BY e.id, e.dataset, e.slug, e.name, e.products, d.country"
                " ORDER BY week DESC, total DESC LIMIT 15", [last7, prev7, last7, *args])]
            latest = [dict(r) for r in c.execute(
                "SELECT ev.*, e.name, e.dataset, e.slug, d.country" + base + " ORDER BY ev.happened_at DESC LIMIT 60", args)]
            countries = [dict(r) for r in c.execute("SELECT d.country AS code, COUNT(*) AS n" + base + " GROUP BY d.country ORDER BY n DESC LIMIT 20", args)]
            companies = c.execute("SELECT COUNT(DISTINCT ev.entity)" + base, args).fetchone()[0]
        for m in movers:
            m["products"] = json.loads(m.get("products") or "[]")
            m["week"], m["prev"] = int(m["week"] or 0), int(m["prev"] or 0)
        n_weeks = max(1, days // 7)
        series = [{"week": w, "start": since + w * 604800, "kinds": weeks.get(w, {}), "n": sum(weeks.get(w, {}).values())} for w in range(n_weeks + 1)]
        return {"by_kind": by_kind, "weeks": series, "movers": [m for m in movers if m["total"]], "latest": latest,
                "countries": countries, "total": sum(by_kind.values()), "companies": int(companies or 0), "days": days}

    def related_events(self, entity: dict[str, Any], limit: int = 8) -> list[dict[str, Any]]:
        """Recent news about businesses of the same kind in the same country: what competitors are doing."""
        kind = (entity.get("products") or [""])[0]
        if not kind:
            return []
        with self.conn() as c:
            rows = c.execute("""SELECT ev.*, e.name, e.dataset, e.slug FROM company_events ev JOIN entities e ON e.id=ev.entity
                                JOIN datasets d ON d.slug=e.dataset
                                WHERE ev.hidden=0 AND e.hidden=0 AND ev.entity<>? AND ev.kind<>'founded' AND lower(e.products) LIKE ?
                                  AND d.country=(SELECT country FROM datasets WHERE slug=?) AND ev.happened_at > ?
                                ORDER BY ev.happened_at DESC LIMIT ?""",
                             (entity["id"], "%" + kind.lower() + "%", entity["dataset"], time.time() - 180 * 86400, limit)).fetchall()
        return [dict(r) for r in rows]

    # Community feedback is separate from facts collected from public sources.
    def feedback(self, entity: str, user_id: int | None = None) -> dict:
        with self.conn() as c:
            reviews = [dict(r) for r in c.execute("SELECT r.*, u.name AS author FROM business_reviews r JOIN users u ON u.id=r.user_id WHERE r.entity=? AND r.hidden=0 ORDER BY r.updated_at DESC LIMIT 100", (entity,))]
            totals = c.execute("SELECT COUNT(*), AVG(rating) FROM business_reviews WHERE entity=? AND hidden=0", (entity,)).fetchone()
            votes = c.execute("SELECT COALESCE(SUM(value),0), COUNT(*) FROM business_votes WHERE entity=?", (entity,)).fetchone()
            mine = c.execute("SELECT value FROM business_votes WHERE entity=? AND user_id=?", (entity, user_id or 0)).fetchone()
        return {"reviews": reviews, "count": totals[0], "rating": round(float(totals[1]), 1) if totals[1] is not None else None,
                "score": votes[0], "votes": votes[1], "my_vote": mine[0] if mine else 0}

    def review_business(self, entity: str, user_id: int, rating: int, body: str) -> None:
        if rating not in range(1, 6) or not 10 <= len(body.strip()) <= 2000:
            raise ValueError("Choose 1 to 5 stars and write a review of 10 to 2,000 characters.")
        now = time.time()
        self._search_cache.clear()
        with self.conn() as c:
            c.execute("INSERT INTO business_reviews(entity,user_id,rating,body,created_at,updated_at) VALUES(?,?,?,?,?,?) ON CONFLICT(entity,user_id) DO UPDATE SET rating=excluded.rating, body=excluded.body, updated_at=excluded.updated_at", (entity,user_id,rating,body.strip(),now,now))

    def vote_business(self, entity: str, user_id: int, value: int) -> None:
        self._search_cache.clear()
        if value not in (-1, 0, 1):
            raise ValueError("Choose recommend, do not recommend, or remove vote.")
        with self.conn() as c:
            if value == 0:
                c.execute("DELETE FROM business_votes WHERE entity=? AND user_id=?", (entity,user_id))
            else:
                c.execute("INSERT INTO business_votes(entity,user_id,value,updated_at) VALUES(?,?,?,?) ON CONFLICT(entity,user_id) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at", (entity,user_id,value,time.time()))

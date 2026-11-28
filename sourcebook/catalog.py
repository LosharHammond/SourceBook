"""Source-linked CC0 legal-entity seed catalogue. Never invents contacts or industries.
The registry complements local businesses collected from OpenStreetMap and websites.
"""
from __future__ import annotations
import asyncio
import json
import time
import httpx
from .collect import USER_AGENT
from .collect.gleif import ENDPOINT, parse
from .db import DB, slugify
from .pages import countries, country_name

PRIORITY = []  # No country receives a geographic preference.


def ingest(db: DB, country: str, records: list[dict]) -> int:
    slug = "registered-businesses-" + country.lower()
    if not db.dataset(slug):
        db.create_dataset(slug, "Registered businesses in " + country_name(country),
                          "Active legal entities from GLEIF (CC0). Registry entries are not proof of trading activity, services, or endorsement.", country,
                          {"slug": slug, "country": country, "sources": ["gleif"], "what": "registered businesses"}, None, "published")
    now = time.time()
    entities, facts = [], []
    for row in records:
        lei = row["registry_id"]
        eslug = slugify(row["name"])[:55] + "-" + lei.lower()
        eid = slug + ":" + eslug
        text = f"{row['name']} is recorded as an active legal entity in {country_name(country)} by GLEIF. Services and contact details have not yet been checked."
        entities.append((eid, slug, row["name"], eslug, row.get("city", ""), row.get("region", ""), text,
                         json.dumps([row["source_url"]]), now, now))
        for field, value in (("name",row["name"]),("registry_id",lei),("address",row.get("address", ""))):
            if value:
                facts.append((eid,field,value,row["source_url"],"gleif",now))
    with db.conn() as c:
        before = c.execute("SELECT COUNT(*) FROM entities WHERE dataset=?", (slug,)).fetchone()[0]
        sql = "INSERT INTO entities(id,dataset,name,slug,city,region,description,description_sources,updated_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,city=excluded.city,region=excluded.region,updated_at=excluded.updated_at"
        factsql = "INSERT INTO facts(entity,field,value,source_url,source_type,observed_at) VALUES(?,?,?,?,?,?) ON CONFLICT(entity,field,value,source_url) DO UPDATE SET observed_at=excluded.observed_at"
        if db.pg:
            with c.raw.cursor() as cur:
                cur.executemany(sql.replace("?", "%s"), entities)
                cur.executemany(factsql.replace("?", "%s"), facts)
        else:
            c.executemany(sql, entities)
            c.executemany(factsql, facts)
        after = c.execute("SELECT COUNT(*) FROM entities WHERE dataset=?", (slug,)).fetchone()[0]
        c.execute("UPDATE datasets SET built_at=? WHERE slug=?", (now,slug))
    db.reindex(slug)
    return after - before


async def grow(db: DB, target: int, seconds: float = 1800, log=print) -> dict:
    """Add up to target new records, rotating countries and paginating between runs.
    Durable cursor: reruns do not keep importing the first page or count updates as additions.
    """
    from .discover import today_start
    end = time.time() + seconds
    codes = list(dict.fromkeys(PRIORITY + [code for code,_ in countries()]))
    offset = int(db.meta("catalog_country_cursor", "0")) % len(codes)
    added = fetched = errors = 0
    touched = set()
    async with httpx.AsyncClient(headers={"User-Agent":USER_AGENT,"Accept":"application/vnd.api+json"}, timeout=45, follow_redirects=True) as client:
        for i in range(len(codes)*4):
            if time.time() > end - 50 or added >= target:
                break
            index = (offset+i) % len(codes)
            code = codes[index]
            page = int(db.meta("catalog_page_"+code, "1"))
            try:
                response = await client.get(ENDPOINT, params={"filter[entity.legalAddress.country]":code,
                    "filter[entity.status]":"ACTIVE", "page[size]":200, "page[number]":page})
                response.raise_for_status()
                data = response.json()
                rows = parse(data)
                new = ingest(db, code, rows) if rows else 0
                added += new
                fetched += len(rows)
                touched.add(code)
                last = int(data.get("meta",{}).get("pagination",{}).get("lastPage") or 1)
                db.set_meta("catalog_page_"+code, str(page+1 if page < last else 1))
                db.set_meta("catalog_country_cursor", str((index+1) % len(codes)))
                log(f"Catalogue {code}: {len(rows)} sourced records, {new} new; {added}/{target} added this run", flush=True)
            except (httpx.HTTPError, ValueError) as exc:
                errors += 1
                log(f"Catalogue {code}: source unavailable ({type(exc).__name__}); retry next run", flush=True)
            await asyncio.sleep(.25)
    if added == 0 and errors and not touched:
        raise RuntimeError("The catalogue sources could not be reached; no additions were made.")
    db.set_meta("catalog_last_run", json.dumps({"at":time.time(),"new":added,"fetched":fetched,"countries":len(touched),"source_errors":errors}))
    return {"new":added,"fetched":fetched,"countries":len(touched),"source_errors":errors}


def load_curated(db: DB, path=None) -> int:
    """Small, manually verified service listings. Sourced facts, never imported third-party reviews."""
    from pathlib import Path
    from .discover import page_for
    path = Path(path) if path else Path(__file__).resolve().parent.parent / "datasets" / "verified-businesses.json"
    if not path.exists():
        return 0
    import hashlib
    version = hashlib.sha256(path.read_bytes()).hexdigest()
    if db.meta("curated_version", "") == version:
        return 0
    added = 0
    touched = set()
    for row in json.loads(path.read_text()):
        slug = page_for(db, row["topic"], row["country"])
        eid = f"{slug}:{slugify(row['name'])}"
        old = db.entity(slug, slugify(row["name"]))
        db.upsert_entity(slug,row["name"],city=row.get("city",""),website=row["website"])
        src = row["source_url"]
        for field,value in (("name",row["name"]),("website",row["website"]),("city",row.get("city",""))):
            if value:
                db.add_fact(eid,field,value,src,"curator")
        for service in row["services"]:
            db.add_fact(eid,"product",service,src,"curator")
        db.set_description(eid, f"{row['name']} publishes {', '.join(row['services']).lower()} services in {country_name(row['country'])} on its website. Details manually checked on {row['verified_at']}.", [src], row["services"])
        touched.add(slug)
        added += int(old is None)
    for slug in touched:
        db.reindex(slug)
    db.set_meta("curated_version", version)
    return added


# ---------------------------------------------------------------------------------------------- Overture Maps places
SOCIAL_FIELDS = (("facebook.com", "facebook"), ("instagram.com", "instagram"), ("linkedin.com", "linkedin"),
                 ("twitter.com", "x"), ("x.com", "x"))


def _places_dataset(db: DB, country: str) -> str:
    from .collect.overture import LICENCE
    slug = "businesses-" + country.lower()
    if not db.dataset(slug):
        db.create_dataset(slug, "Businesses in " + country_name(country),
                          f"Shops, services and companies in {country_name(country)} with a published website, phone or email. "
                          f"Source: {LICENCE}. Listings are not endorsements; check details before you rely on them.", country,
                          {"slug": slug, "country": country, "sources": ["overture"], "what": "businesses"}, None, "published")
    return slug


def ingest_places(db: DB, country: str, rows: list[dict]) -> int:
    """Add Overture places to the country's page. Re-running is safe: the same place keeps the same id."""
    from .collect.overture import label
    if not rows:
        return 0
    slug = _places_dataset(db, country)
    now = time.time()
    entities = []
    for r in rows:
        name = (r.get("name") or "").strip()
        if not name:
            continue
        gid = str(r["id"])
        eslug = slugify(name)[:55] + "-" + slugify(gid)[-8:]
        eid = slug + ":" + eslug
        lat = float(r["lat"]) if r.get("lat") is not None else None
        lon = float(r["lon"]) if r.get("lon") is not None else None
        cat = label(r.get("category"))
        products = [p for p in dict.fromkeys([cat, *[label(a) for a in (r.get("alternates") or [])[-2:]]]) if p]
        city = (r.get("city") or "").strip()
        website = (r.get("website") or "").strip()
        address = ", ".join(x for x in (r.get("street"), city, r.get("postcode")) if x)
        social = (r.get("social") or "").strip()
        sfield = next((f for dom, f in SOCIAL_FIELDS if dom in social.lower()), "")
        extra = {"src": "overture", "phone": (r.get("phone") or "").strip(), "email": (r.get("email") or "").strip(),
                 "website": website, "address": address}
        if r.get('status'): extra['_status']=str(r['status'])
        if r.get('confidence') is not None: extra['_confidence']=str(r['confidence'])
        if r.get('source_release'): extra['_release']=str(r['source_release'])
        if sfield:
            extra[sfield] = social
        extra = {k: v[:300] for k, v in extra.items() if v}
        entities.append((eid, slug, name, eslug, city, (r.get("region") or "").strip(), website, lat, lon,
                         json.dumps(products), json.dumps(extra, separators=(",", ":")), now, now))
    with db.conn() as c:
        before = c.execute("SELECT COUNT(*) FROM entities WHERE dataset=?", (slug,)).fetchone()[0]
        sql = ("INSERT INTO entities(id,dataset,name,slug,city,region,website,lat,lon,products,extra,updated_at,created_at)"
               " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, city=excluded.city,"
               " website=excluded.website, products=excluded.products, extra=excluded.extra, updated_at=excluded.updated_at")
        if db.pg:
            with c.raw.cursor() as cur:
                cur.executemany(sql.replace("?", "%s"), entities)
        else:
            c.executemany(sql, entities)
        after = c.execute("SELECT COUNT(*) FROM entities WHERE dataset=?", (slug,)).fetchone()[0]
        c.execute("UPDATE datasets SET built_at=? WHERE slug=?", (now, slug))
    db.index_entities([e[0] for e in entities])
    return after - before


def grow_places(db: DB, pool, target: int, seconds: float = 1800, log=print, max_db_mb=420) -> dict:
    """Resume across releases and skip previously imported places until actual new target."""
    from .collect import overture
    from .coverage import database_bytes
    end = time.monotonic() + seconds
    available = overture.pool_counts(pool)
    meta = overture.pool_metadata(pool)
    prefix = "places_cursor:" + str(meta.get("release", "local")) + ":" + str(meta.get("per_sector", 0)) + ":"
    with db.conn() as c:
        known = {r[0] for r in c.execute("SELECT id FROM entities WHERE dataset LIKE 'businesses-%'")}
    done = {cc: int(db.meta(prefix + cc, "0")) for cc in available}
    added = scanned = 0
    touched = set()
    reason = "source_exhausted"
    while added < target:
        if time.monotonic() >= end:
            reason = "time_limit"; break
        if max_db_mb and database_bytes(db) >= max_db_mb * 1024**2:
            reason = "storage_limit"; break
        plan = overture.quotas(available, done, target-added)
        if not plan: break
        for cc,n in sorted(plan.items(), key=lambda kv: -kv[1]):
            if time.monotonic() >= end: break
            start = done[cc]
            rows = list(overture.take(pool,cc,start,min(max(n,100),available[cc]-start)))
            selected = []
            consumed = 0
            for row in rows:
                consumed += 1
                eid = "businesses-"+cc.lower()+":"+slugify(row['name'])[:55]+"-"+slugify(str(row['id']))[-8:]
                if eid not in known:
                    selected.append(row); known.add(eid)
                if len(selected) >= min(n,target-added): break
            if not consumed:
                done[cc] = available[cc]
            else:
                done[cc] += consumed
            scanned += consumed
            added += ingest_places(db,cc,selected)
            db.set_meta(prefix+cc,str(done[cc]))
            touched.add(cc)
            if added >= target: break
            if max_db_mb and database_bytes(db) >= max_db_mb*1024**2: break
    if added >= target: reason = "daily_target"
    result = {"at":time.time(),"new":added,"scanned":scanned,"countries":len(touched),"reason":reason}
    db.set_meta("overture_last_run",json.dumps(result))
    log(f"Overture: {added:,} actual new businesses; {reason}",flush=True)
    return result


def repair_generated_descriptions(db):
    """Remove old query-derived sector claims, preserving sourced facts and listings."""
    with db.conn() as c:
        rows=c.execute("SELECT e.id,e.dataset,e.name,e.description,d.country FROM entities e JOIN datasets d ON d.slug=e.dataset WHERE e.description LIKE e.name || ' is a %' AND e.dataset NOT LIKE 'businesses-%'").fetchall()
    touched=set()
    updates=[]
    for row in rows:
        text=row['description']
        # The generated first sentence has no source-backed sector classification.
        prefix=row['name']+' is a '
        tail=text[len(prefix):]
        split=tail.find('. ')
        remainder=tail[split+2:] if split>=0 else ''
        neutral=row['name']+' is listed in '+country_name(row['country'])+'.'
        updates.append((neutral+(' '+remainder if remainder else ''),row['id']))
        touched.add(row['dataset'])
    if updates:
        with db.conn() as c:
            if db.pg:
                with c.raw.cursor() as cur:
                    cur.executemany('UPDATE entities SET description=%s WHERE id=%s',updates)
            else:
                c.executemany('UPDATE entities SET description=? WHERE id=?',updates)
    for dataset in touched: db.reindex(dataset)
    db.set_meta('neutral_descriptions_v1','done')
    return len(rows)

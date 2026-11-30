"""A company's timeline: news coverage, its own press releases and announcements, events and conferences, key dates.

Sources (headline, date and link only; Sourcebook never copies article text):
  * GDELT DOC 2.0 — a free index of news from about 150,000 outlets in 100+ languages, rolling 3 months.
    https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/  No key. Ask at most once every 5 seconds.
  * The company's own website feed (RSS/Atom: news, press, blog), following robots.txt.
  * Wikidata: founding date (CC0).
  * Members: a link to a news story, press release or event, labelled as added by a member.

A story is kept only if its headline names the company (or it is on the company's own website), so a business called
"City Pharmacy" doesn't collect every story about every city pharmacy. Very generic names are only searched with their town.
"""
from __future__ import annotations

import asyncio
import re
import time
import unicodedata
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote, urljoin, urlparse
from urllib.robotparser import RobotFileParser
from xml.etree import ElementTree

import httpx

from . import USER_AGENT

GDELT = "https://api.gdeltproject.org/api/v2/doc/doc"
GDELT_GAP = 5.5                      # seconds between GDELT requests (their published limit is one per 5 s)
FEED_PATHS = ("/feed", "/rss", "/news/feed", "/press/feed", "/blog/feed", "/feed.xml", "/rss.xml", "/atom.xml", "/news/rss")
MAX_FEED_BYTES = 2_000_000

# What happened, from the headline. Order matters: the first match wins.
KINDS: dict[str, tuple[str, str]] = {   # code -> (label, plural label for filters)
    "funding": ("Funding", "Funding & investment"),
    "acquisition": ("Acquisition", "Mergers & acquisitions"),
    "results": ("Results", "Financial results"),
    "leadership": ("Leadership", "Leadership changes"),
    "partnership": ("Partnership", "Partnerships & deals"),
    "launch": ("Launch", "Product launches"),
    "expansion": ("Expansion", "Expansion & new locations"),
    "event": ("Event", "Conferences & events"),
    "award": ("Award", "Awards & rankings"),
    "legal": ("Legal & regulatory", "Legal & regulatory"),
    "cutbacks": ("Cutbacks", "Layoffs & closures"),
    "press": ("Press release", "Press releases"),
    "founded": ("Founded", "Key dates"),
    "news": ("News", "Other news"),
}
_RULES: list[tuple[str, re.Pattern]] = [(k, re.compile(p, re.I)) for k, p in [
    ("cutbacks", r"\b(lay ?offs?|laid off|job cuts?|cuts? \d* ?jobs|redundanc|shuts? down|shutdown|closes? (its |the )?(doors|plant|factory|branch|stores?)|bankrupt|insolven|receivership|liquidation|winds? up)"),
    ("legal", r"\b(lawsuit|sues?d?\b|court|fined?\b|penalt|probe|investigat|regulator|sanction|banned?\b|recalls?\b|fraud|antitrust|charged|settle(s|d|ment)?\b|licen[cs]e (revoked|suspended))"),
    ("funding", r"\b(raises?|raised|funding|investment round|series [a-e]\b|seed round|pre-seed|venture|backed by|secures? (\$|usd|€|£|ghs|ngn|kes|[\d.]+ ?(m|bn|million|billion))|ipo\b|listing on|bond issue|capital injection)"),
    ("acquisition", r"\b(acquires?|acquired|acquisition|merg(er|es|ed|ing)|takeover|take over|buys?\b|to buy|stake in|divest|sells? (its |a )?(stake|unit|business))"),
    ("results", r"\b(profit|revenue|earnings|results|turnover|quarter(ly)?|\bq[1-4]\b|half[- ]year|h[12] \d{4}|full[- ]year|annual report|dividend|financial statements?)"),
    ("leadership", r"\b(appoint(s|ed|ment)|names? .{0,30}\b(ceo|cfo|coo|chair|director|president|md)\b|new (ceo|cfo|md|chair(man|person)?|managing director)|steps? down|resign|retires?|succeed(s|ed)? .{0,20}as|board of directors)"),
    ("event", r"\b(conference|summit|expo\b|exhibition|trade (fair|show)|webinar|forum|keynote|hosts?\b|workshop|launch event|roadshow|symposium|congress|hackathon)"),
    ("award", r"\b(awards?\b|wins?\b|won\b|honou?red|recogni[sz]ed|ranked|ranking|named (best|top)|certified|certification|accredit)"),
    ("partnership", r"\b(partner(s|ship|ed|ing)?\b|teams? up|collaborat|alliance|joint venture|\bmou\b|memorandum|agreement|signs?\b|signed|deal\b|contract)"),
    ("launch", r"\b(launch(es|ed)?|unveil|introduc|rolls? out|debuts?|new (product|service|app|range|brand)|releases?\b)"),
    ("expansion", r"\b(expand|expansion|opens?\b|opened|new (branch|office|store|plant|factory|hub|headquarters)|enters?\b.{0,20}market|breaks ground|commission(s|ed)|inaugurat)"),
]]
POSITIVE = {"funding", "acquisition", "partnership", "launch", "expansion", "award", "results"}
NEGATIVE = {"legal", "cutbacks"}

_LEGAL = r"\b(ltd|limited|plc|inc|incorporated|llc|llp|corp|corporation|co|company|gmbh|ag|sa|sas|sarl|bv|nv|pty|pvt|private|public|group|holdings?)\b\.?"
GENERIC = set("""the a an and of in at for city star royal golden prime unity grace blue new best top first quality good great modern
super general global international national african africa ghana nigeria kenya united local family community central royal
pharmacy chemist chemists clinic hospital hotel restaurant bar cafe shop store stores supermarket mart bakery salon barber
school academy college church ministry services service enterprise enterprises ventures venture trading traders solutions
consult consulting consultancy agency limited ltd company and co plaza mall market motors auto garage spot place house
center centre hub point world link links express foods food farm farms construction builders electrical electronics fashion
boutique""".split())


def core_name(name: str) -> str:
    """'Ecobank Ghana PLC' -> 'Ecobank Ghana'; keeps the words that identify the business."""
    n = re.sub(r"\(.*?\)", " ", name)
    n = re.sub(_LEGAL, " ", n, flags=re.I)
    return re.sub(r"\s+", " ", re.sub(r"[^\w&'.\- ]", " ", n)).strip(" .-&")


def _plain(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


def is_generic(name: str) -> bool:
    words = [w for w in re.findall(r"[a-z0-9]+", _plain(core_name(name))) if not w.isdigit()]
    return not words or all(w in GENERIC for w in words) or (len(words) == 1 and len(words[0]) < 4)


def names_company(title: str, name: str) -> bool:
    """Does the headline name this company? Whole words, ignoring accents, case and legal suffixes."""
    core = _plain(core_name(name))
    if len(core) < 3:
        return False
    return re.search(r"(?<![a-z0-9])" + re.escape(core) + r"(?![a-z0-9])", _plain(title)) is not None


def classify(title: str, from_company: bool = False) -> str:
    for kind, rx in _RULES:
        if rx.search(title):
            return kind
    return "press" if from_company else "news"


def _ts(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    for fmt in ("%Y%m%dT%H%M%SZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(value).timestamp()
    except (TypeError, ValueError, IndexError):
        return None


def _clean_title(t: str) -> str:
    t = re.sub(r"<[^>]+>", "", t or "")
    t = re.sub(r"\s+", " ", t).strip()
    return t[:300]


# ------------------------------------------------------------------------------------------------------------ GDELT
class _Throttle:
    def __init__(self, gap: float) -> None:
        self.gap, self.last, self.lock = gap, 0.0, asyncio.Lock()

    async def wait(self) -> None:
        async with self.lock:
            delay = self.last + self.gap - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self.last = time.monotonic()


gdelt_throttle = _Throttle(GDELT_GAP)


def gdelt_query(name: str, city: str = "") -> str | None:
    core = core_name(name)
    if len(core) < 4:
        return None
    if is_generic(name):
        if not city or len(city) < 3:
            return None
        return f'"{core}" "{city}"'
    return f'"{core}"'


def parse_gdelt(data: dict[str, Any], name: str, domain: str = "") -> list[dict[str, Any]]:
    out = []
    for a in data.get("articles") or []:
        title, url = _clean_title(a.get("title", "")), a.get("url", "")
        if not title or not url.startswith(("http://", "https://")):
            continue
        own = bool(domain) and urlparse(url).hostname and urlparse(url).hostname.removeprefix("www.").endswith(domain)
        if not (own or names_company(title, name)):
            continue
        when = _ts(a.get("seendate"))
        if not when:
            continue
        out.append({"title": title, "url": url, "happened_at": when, "kind": classify(title, own), "source": "gdelt",
                    "publisher": (a.get("domain") or urlparse(url).hostname or "").removeprefix("www."),
                    "lang": (a.get("language") or "")[:20]})
    return out


async def gdelt(client: httpx.AsyncClient, name: str, city: str = "", domain: str = "", months: int = 3) -> list[dict[str, Any]]:
    q = gdelt_query(name, city)
    if not q:
        return []
    await gdelt_throttle.wait()
    r = await client.get(GDELT, params={"query": q, "mode": "ArtList", "format": "json", "maxrecords": "75",
                                        "sort": "DateDesc", "timespan": f"{months * 30}d"})
    if r.status_code != 200 or "json" not in r.headers.get("content-type", "") and not r.text.lstrip().startswith("{"):
        raise httpx.HTTPError(f"GDELT answered: {r.text[:120]!r}")     # e.g. "Please limit requests to one every 5 seconds"
    try:
        data = r.json()
    except ValueError:
        return []
    return parse_gdelt(data, name, domain)


# ------------------------------------------------------------------------------------------------- company's own feed
def find_feed_links(html: str, base: str) -> list[str]:
    links = re.findall(r"<link\b[^>]*>", html[:200_000], re.I)
    out = []
    for tag in links:
        if re.search(r"rel=[\"']?alternate", tag, re.I) and re.search(r"type=[\"']?application/(rss|atom)\+xml", tag, re.I):
            m = re.search(r"href=[\"']([^\"']+)", tag, re.I)
            if m and not re.search(r"comments", m.group(1), re.I):
                out.append(urljoin(base, m.group(1)))
    return out


def parse_feed(xml: str, name: str, feed_url: str) -> list[dict[str, Any]]:
    try:
        root = ElementTree.fromstring(xml.encode("utf-8") if isinstance(xml, str) else xml)
    except ElementTree.ParseError:
        return []
    strip = lambda tag: tag.rsplit("}", 1)[-1]
    items = [e for e in root.iter() if strip(e.tag) in ("item", "entry")]
    host = (urlparse(feed_url).hostname or "").removeprefix("www.")
    out = []
    for it in items[:60]:
        fields: dict[str, str] = {}
        for ch in it:
            t = strip(ch.tag)
            if t == "link" and ch.get("href") and ch.get("rel", "alternate") == "alternate":
                fields.setdefault("link", ch.get("href"))
            elif ch.text:
                fields.setdefault(t, ch.text.strip())
        title, link = _clean_title(fields.get("title", "")), fields.get("link", "")
        when = _ts(fields.get("pubDate") or fields.get("published") or fields.get("updated") or fields.get("date"))
        if not title or not link.startswith(("http://", "https://")) or not when:
            continue
        out.append({"title": title, "url": link, "happened_at": when, "kind": classify(title, from_company=True),
                    "source": "company_site", "publisher": host, "lang": ""})
    return out


async def company_feed(client: httpx.AsyncClient, website: str, name: str, known_feed: str = "") -> tuple[str, list[dict[str, Any]]]:
    """(feed address, items) from the company's own site. Reads robots.txt and at most 4 addresses."""
    from .site import public_host
    if not website:
        return "", []
    if not re.match(r"^https?://", website):
        website = "https://" + website
    p = urlparse(website)
    root = f"{p.scheme}://{p.netloc}"
    if not await asyncio.to_thread(public_host, root):
        return "", []
    robots = RobotFileParser()
    try:
        r = await client.get(root + "/robots.txt")
        robots.parse(r.text.splitlines() if r.status_code == 200 else [])
    except httpx.HTTPError:
        robots.parse([])
    candidates = [known_feed] if known_feed else []
    if not candidates:
        try:
            if robots.can_fetch(USER_AGENT, website):
                r = await client.get(website)
                if r.status_code == 200 and "html" in r.headers.get("content-type", ""):
                    candidates = find_feed_links(r.text, str(r.url))
        except httpx.HTTPError:
            pass
        candidates += [root + p for p in FEED_PATHS[:2]]
    for url in list(dict.fromkeys(candidates))[:4]:
        if not robots.can_fetch(USER_AGENT, url) or not await asyncio.to_thread(public_host, url):
            continue
        try:
            r = await client.get(url)
        except httpx.HTTPError:
            continue
        if r.status_code != 200 or len(r.content) > MAX_FEED_BYTES or not re.search(rb"<(rss|feed|rdf:RDF)\b", r.content[:3000]):
            continue
        items = parse_feed(r.text, name, str(r.url))
        if items:
            return str(r.url), items
    return "", []


# ------------------------------------------------------------------------------------------------------- Wikidata
async def wikidata_dates(client: httpx.AsyncClient, qid: str) -> list[dict[str, Any]]:
    if not re.fullmatch(r"Q\d+", qid or ""):
        return []
    q = f"SELECT ?inception WHERE {{ wd:{qid} wdt:P571 ?inception }} LIMIT 1"
    r = await client.get("https://query.wikidata.org/sparql", params={"query": q, "format": "json"})
    if r.status_code != 200:
        return []
    rows = r.json().get("results", {}).get("bindings", [])
    out = []
    for row in rows:
        when = _ts(row.get("inception", {}).get("value", "")[:10])
        if when:
            out.append({"title": f"Founded ({datetime.fromtimestamp(when, timezone.utc).year})", "url": f"https://www.wikidata.org/wiki/{qid}",
                        "happened_at": when, "kind": "founded", "source": "wikidata", "publisher": "wikidata.org", "lang": ""})
    return out


def client() -> httpx.AsyncClient:
    from .site import _guard
    return httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True, max_redirects=4,
                             event_hooks={"request": [_guard]})


def gdelt_url(name: str, city: str = "") -> str:
    """A link people can open to see the same search themselves."""
    q = gdelt_query(name, city) or f'"{core_name(name)}"'
    return f"{GDELT}?query={quote(q)}&mode=ArtList&format=html&sort=DateDesc"


# ------------------------------------------------------------------------------------- all business news, every hour
# GDELT translates coverage from 65 languages into English before indexing, so English keywords find stories worldwide.
FIREHOSE: dict[str, str] = {
    "acquisition": "(acquires OR acquisition OR merger OR takeover OR \"to buy\")",
    "funding": "(\"raises\" OR \"funding round\" OR \"series a\" OR \"series b\" OR \"seed round\" OR \"secures funding\" OR IPO)",
    "partnership": "(\"partnership with\" OR \"partners with\" OR \"joint venture\" OR \"signs agreement\" OR \"signs deal\" OR MoU)",
    "launch": "(launches OR unveils OR \"rolls out\" OR \"new product\")",
    "expansion": "(\"opens new\" OR expands OR \"new factory\" OR \"new branch\" OR \"enters market\")",
    "results": "(\"quarterly results\" OR \"net profit\" OR revenue OR earnings OR \"annual results\" OR dividend)",
    "leadership": "(\"appoints\" OR \"new CEO\" OR \"steps down\" OR \"managing director\" OR \"chief executive\")",
    "cutbacks": "(layoffs OR \"job cuts\" OR bankruptcy OR insolvency OR \"shuts down\" OR receivership)",
    "legal": "(fined OR lawsuit OR \"sues\" OR regulator OR \"court rules\" OR antitrust OR recall)",
    "event": "(conference OR summit OR expo OR \"trade fair\" OR exhibition) (company OR business OR industry)",
    "award": "(\"wins award\" OR \"named best\" OR \"awarded\" OR \"ranked\") (company OR firm OR bank OR brand)",
}
BUSINESS_HINT = re.compile(r"\b(company|firm|group|bank|ltd|limited|plc|inc|corp|brand|business|startup|investor|shares?|market|ceo|"
                           r"industry|manufacturer|retailer|telecom|airline|insurer|lender|fintech|deal|billion|million)\b", re.I)


async def firehose(client: httpx.AsyncClient, minutes: int = 75, per_kind: int = 250, log=print) -> list[dict[str, Any]]:
    """Business stories published worldwide in the last `minutes`, one GDELT query per kind of event."""
    out: dict[str, dict[str, Any]] = {}
    for kind, q in FIREHOSE.items():
        await gdelt_throttle.wait()
        try:
            r = await client.get(GDELT, params={"query": q, "mode": "ArtList", "format": "json", "maxrecords": str(per_kind),
                                                "sort": "DateDesc", "timespan": f"{minutes}min"})
            data = r.json() if r.status_code == 200 and r.text.lstrip().startswith("{") else {}
        except (httpx.HTTPError, ValueError) as exc:
            log(f"  news index ({kind}): {exc}", flush=True)
            continue
        for a in data.get("articles") or []:
            title, url = _clean_title(a.get("title", "")), a.get("url", "")
            when = _ts(a.get("seendate"))
            if not title or not when or not url.startswith(("http://", "https://")) or url in out:
                continue
            found = classify(title)
            if found == "news" and not BUSINESS_HINT.search(title):
                continue
            out[url] = {"title": title, "url": url, "happened_at": when, "kind": found if found != "news" else kind,
                        "publisher": (a.get("domain") or urlparse(url).hostname or "").removeprefix("www."),
                        "lang": (a.get("language") or "")[:20], "source_country": (a.get("sourcecountry") or "")[:60], "source": "gdelt"}
    return list(out.values())


class NameIndex:
    """Finds which listed companies a headline names. Built once per run from distinctive names only."""
    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self.by_first: dict[str, list[tuple[tuple[str, ...], str]]] = {}
        for entity, name in rows:
            if is_generic(name):
                continue
            words = tuple(re.findall(r"[a-z0-9&']+", _plain(core_name(name))))
            if not words or (len(words) == 1 and len(words[0]) < 7):
                continue
            self.by_first.setdefault(words[0], []).append((words, entity))

    def match(self, title: str) -> list[str]:
        words = re.findall(r"[a-z0-9&']+", _plain(title))
        hits = []
        for i, w in enumerate(words):
            for name_words, entity in self.by_first.get(w, ()):
                if tuple(words[i:i + len(name_words)]) == name_words:
                    hits.append(entity)
        return list(dict.fromkeys(hits))[:5]

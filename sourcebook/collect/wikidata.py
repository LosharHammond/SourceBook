"""Wikidata (CC0): companies in a country whose name or industry matches the keywords."""

from __future__ import annotations

import re
from typing import Any

import httpx

from . import USER_AGENT

ENDPOINT = "https://query.wikidata.org/sparql"


def _safe(term: str) -> str:
    return re.sub(r'[^\w\s-]', "", term).strip()[:40]


def build_query(country: str, keywords: list[str]) -> str:
    # Bind the country first. A federated EntitySearch over the whole world was timing out.
    terms = [t.lower() for t in (_safe(k) for k in keywords[:6]) if len(t) >= 3]
    conditions = " || ".join(f'(CONTAINS(LCASE(?itemLabel), "{term}") || CONTAINS(LCASE(COALESCE(?industryLabel,"")), "{term}"))' for term in terms) or "false"
    safe_country = re.sub("[^A-Z]", "", country.upper())[:2]
    return f'''SELECT DISTINCT ?item ?itemLabel ?website ?phone ?email ?hqLabel ?industryLabel WHERE {{
      ?c wdt:P297 "{safe_country}".
      ?item wdt:P17 ?c; rdfs:label ?itemLabel.
      FILTER(LANG(?itemLabel) = "en")
      FILTER NOT EXISTS {{ ?item wdt:P576 ?dissolved }}
      OPTIONAL {{ ?item wdt:P856 ?website }}
      OPTIONAL {{ ?item wdt:P452 ?industry. ?industry rdfs:label ?industryLabel. FILTER(LANG(?industryLabel)="en") }}
      FILTER(BOUND(?website) || BOUND(?industry))
      FILTER({conditions})
      OPTIONAL {{ ?item wdt:P1329 ?phone }}
      OPTIONAL {{ ?item wdt:P968 ?email }}
      OPTIONAL {{ ?item wdt:P159/rdfs:label ?hqLabel. FILTER(LANG(?hqLabel)="en") }}
    }} LIMIT 100'''


def parse(data: dict[str, Any]) -> list[dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for b in data.get("results", {}).get("bindings", []):
        url = b["item"]["value"].replace("http://www.wikidata.org/", "https://www.wikidata.org/")
        name = b.get("itemLabel", {}).get("value", "")
        if not name or re.fullmatch(r"Q\d+", name):
            continue
        row = out.setdefault(url, {"name": name, "source_url": url, "source_type": "wikidata", "city": b.get("hqLabel", {}).get("value", ""),
                                   "contacts": {}, "products": [], "kind": ""})
        for key, field in (("website", "website"), ("phone", "phone"), ("email", "email")):
            if key in b and field not in row["contacts"]:
                row["contacts"][field] = b[key]["value"].replace("mailto:", "")
        if "industryLabel" in b and not row["kind"]:
            row["kind"] = b["industryLabel"]["value"]
        if re.fullmatch(r"Q\d+", row["city"]):
            row["city"] = ""
    return list(out.values())


async def fetch(country: str, keywords: list[str]) -> list[dict[str, Any]]:
    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT, "Accept": "application/sparql-results+json"}, timeout=70) as c:
        r = await c.get(ENDPOINT, params={"query": build_query(country, keywords), "format":"json"})
        r.raise_for_status()
        return parse(r.json())

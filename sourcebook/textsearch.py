"""Turns what people type into search terms that match how businesses are stored.

"pharmacies in ghana" -> [["pharmacy", "pharmacie", "chemist", "drugstore"]], country GH
Each inner list is one concept (any of its words may match); concepts are ANDed, then relaxed to OR if nothing matches.
"""
from __future__ import annotations

import re
import unicodedata

STOP = {"in", "the", "of", "and", "for", "a", "an", "to", "near", "suppliers", "supplier", "companies", "company", "list", "who",
        "find", "show", "me", "all", "best", "top", "some", "any", "with", "at", "from", "around", "businesses", "business",
        "popular", "current", "latest", "online", "recommended", "rated", "active", "services", "service", "shops", "shop", "store", "stores", "providers", "provider", "firms", "firm", "local"}

# words people type -> words businesses and map categories use
SYNONYMS: dict[str, list[str]] = {
    "pharmacy": ["pharmacy", "pharmacie", "chemist", "drugstore", "pharmaceutical"],
    "chemist": ["pharmacy", "chemist", "drugstore"],
    "drugstore": ["pharmacy", "chemist", "drugstore"],
    "doctor": ["doctor", "clinic", "medical", "physician"],
    "clinic": ["clinic", "medical", "health", "doctor"],
    "hospital": ["hospital", "clinic", "medical"],
    "dentist": ["dentist", "dental"],
    "dental": ["dentist", "dental"],
    "restaurant": ["restaurant", "eatery", "food", "dining", "chop", "cafe"],
    "food": ["food", "restaurant", "eatery", "grocery"],
    "cafe": ["cafe", "coffee"],
    "coffee": ["coffee", "cafe"],
    "hotel": ["hotel", "lodge", "guesthouse", "guest", "inn", "resort", "accommodation"],
    "lodging": ["hotel", "lodge", "guesthouse", "accommodation"],
    "bank": ["bank", "banking", "financial", "finance"],
    "finance": ["finance", "financial", "bank", "microfinance", "credit"],
    "insurance": ["insurance", "assurance", "insurer"],
    "telecom": ["telecom", "telecommunication", "telecommunications", "mobile", "network", "internet"],
    "internet": ["internet", "isp", "broadband", "telecom"],
    "lawyer": ["lawyer", "law", "legal", "attorney", "solicitor", "advocate"],
    "legal": ["legal", "law", "lawyer", "attorney"],
    "accountant": ["accountant", "accounting", "audit", "tax", "chartered"],
    "accounting": ["accounting", "accountant", "audit", "tax"],
    "school": ["school", "academy", "college", "education"],
    "university": ["university", "college", "education"],
    "car": ["car", "auto", "automotive", "vehicle", "motor"],
    "mechanic": ["mechanic", "garage", "auto", "repair"],
    "garage": ["garage", "mechanic", "auto"],
    "fuel": ["fuel", "gas", "petrol", "filling"],
    "supermarket": ["supermarket", "grocery", "mart", "hypermarket"],
    "grocery": ["grocery", "supermarket", "mart", "provision"],
    "salon": ["salon", "beauty", "hair", "barber", "spa"],
    "barber": ["barber", "barbershop", "salon", "hair"],
    "beauty": ["beauty", "salon", "cosmetic", "cosmetics", "spa"],
    "gym": ["gym", "fitness"],
    "fitness": ["fitness", "gym"],
    "web": ["web", "website", "digital", "software"],
    "software": ["software", "programming", "saas", "application development"],
    "webdevelopment": ["web development", "web design", "website development", "website design", "software", "programming"],
    "developer": ["developer", "software", "development", "web"],
    "it": ["software", "computer", "computing", "information technology"],
    "logistics": ["logistics", "freight", "shipping", "courier", "transport", "haulage", "cargo"],
    "shipping": ["shipping", "freight", "logistics", "cargo"],
    "courier": ["courier", "delivery", "logistics"],
    "transport": ["transport", "logistics", "haulage", "bus", "taxi"],
    "construction": ["construction", "builder", "building", "contractor", "engineering"],
    "builder": ["builder", "construction", "contractor"],
    "solar": ["solar", "renewable", "energy", "pv"],
    "energy": ["energy", "power", "solar", "electric", "electricity"],
    "electrician": ["electrician", "electrical", "electric"],
    "plumber": ["plumber", "plumbing"],
    "real": ["real", "estate", "property", "realty"],
    "estate": ["estate", "real", "property", "realty"],
    "property": ["property", "estate", "realty"],
    "farm": ["farm", "farming", "agriculture", "agro", "agricultural"],
    "agriculture": ["agriculture", "agro", "farm", "farming", "agricultural"],
    "cocoa": ["cocoa", "cacao"],
    "packaging": ["packaging", "package", "packing", "carton", "cartons", "label", "labels"],
    "printing": ["printing", "print", "printer", "press"],
    "clothing": ["clothing", "clothes", "fashion", "apparel", "boutique", "tailor"],
    "fashion": ["fashion", "clothing", "apparel", "boutique"],
    "tailor": ["tailor", "seamstress", "fashion"],
    "electronics": ["electronics", "electronic", "phone", "mobile", "computer"],
    "phone": ["phone", "mobile", "electronics"],
    "furniture": ["furniture", "furnishing"],
    "hardware": ["hardware", "building", "tools"],
    "bakery": ["bakery", "bakeries", "bread", "pastry"],
    "bar": ["bar", "pub", "lounge"],
    "church": ["church", "chapel", "ministry"],
    "mosque": ["mosque", "masjid"],
    "travel": ["travel", "tour", "tours", "agency"],
    "consulting": ["consulting", "consultancy", "consultant", "advisory"],
    "marketing": ["marketing", "advertising", "media", "agency"],
    "advertising": ["advertising", "marketing", "media"],
    "security": ["security", "guard"],
    "cleaning": ["cleaning", "cleaner", "laundry"],
    "laundry": ["laundry", "dry", "cleaning"],
    "processing": ["processing", "processor", "manufacturing", "manufacturer"],
    "manufacturer": ["manufacturer", "manufacturing", "factory", "industries", "industrial"],
    "factory": ["factory", "manufacturing", "manufacturer"],
    "export": ["export", "exporter", "exporters", "trading"],
    "import": ["import", "importer", "trading"],
    "wholesale": ["wholesale", "wholesaler", "distributor", "distribution"],
    "distributor": ["distributor", "distribution", "wholesale"],
    "veterinary": ["veterinary", "vet", "animal"],
    "optician": ["optician", "optical", "eye"],
    "photographer": ["photographer", "photography", "studio"],
    "event": ["event", "events", "catering", "rental"],
    "catering": ["catering", "caterer", "food"],
}

_IRREGULAR = {"pharmacies": "pharmacy", "bakeries": "bakery", "companies": "company", "industries": "industry", "agencies": "agency",
              "churches": "church", "businesses": "business", "boxes": "box", "glasses": "glass", "addresses": "address",
              "dentists": "dentist", "clinics": "clinic", "hotels": "hotel", "lawyers": "lawyer", "banks": "bank", "children": "child",
              "men": "man", "women": "woman", "people": "person", "chemists": "chemist", "accountants": "accountant",
              "salons": "salon", "barbers": "barber", "mechanics": "mechanic", "garages": "garage", "electricians": "electrician",
              "plumbers": "plumber", "builders": "builder", "farms": "farm", "factories": "factory", "manufacturers": "manufacturer",
              "distributors": "distributor", "exporters": "export", "importers": "import", "wholesalers": "wholesale",
              "restaurants": "restaurant", "cafes": "cafe", "schools": "school", "universities": "university", "gyms": "gym",
              "developers": "developer", "consultants": "consulting", "photographers": "photographer", "opticians": "optician",
              "supermarkets": "supermarket", "groceries": "grocery", "bars": "bar", "mosques": "mosque", "tailors": "tailor",
              "printers": "printing", "hospitals": "hospital", "doctors": "doctor", "cars": "car", "vets": "veterinary"}


def plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9' ]+", " ", text)


def singular(word: str) -> str:
    if word in _IRREGULAR:
        return _IRREGULAR[word]
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("ches", "shes", "sses", "xes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def concepts(query: str) -> list[list[str]]:
    """Each word the person typed becomes a group of equivalent search words."""
    out: list[list[str]] = []
    normalized=plain(query)
    normalized=re.sub(r"\bsoftware\s+(?:development|developers?|programmers?)\b", "software", normalized)
    normalized=re.sub(r"\b(?:web|website)\s+(?:development|developers?|designers?|design)\b", "webdevelopment", normalized)
    for raw in re.findall(r"[a-z0-9']+", normalized):
        raw = raw.strip("'")
        if len(raw) < 2 or raw in STOP:
            continue
        w = singular(raw)
        if w in STOP:
            continue
        group = list(dict.fromkeys(([w] if w != "it" else []) + SYNONYMS.get(w, []) + ([raw] if raw != w else [])))
        out.append([g for g in group if g])
    return out


def pg_tsquery(groups: list[list[str]], mode: str = "and") -> str:
    parts=[]
    for group in groups:
        alts=[]
        for term in group:
            words=re.findall(r"[a-z0-9]+",term)
            if words: alts.append("("+" <-> ".join(word+(':*' if len(word)>=4 and word not in {'saas'} else '') for word in words)+")")
        if alts:parts.append('('+' | '.join(alts)+')')
    return (' & ' if mode=='and' else ' | ').join(parts)


def fts5_query(groups: list[list[str]], mode: str = "and") -> str:
    parts=[]
    for group in groups:
        alts=[]
        for term in group:
            words=re.findall(r"[a-z0-9]+",term)
            if words:alts.append('"'+' '.join(words)+'"'+('*' if len(words[-1])>=4 and words[-1] not in {'saas'} else ''))
        if alts:parts.append('('+' OR '.join(alts)+')')
    return (' AND ' if mode=='and' else ' OR ').join(parts)

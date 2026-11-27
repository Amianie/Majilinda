"""Parse free-text community SMS in Kiswahili, Sheng-ish spellings or English.

Examples that work:
    "Hakuna maji Chaani tangu jana"        -> no_water, chaani
    "bomba limepasuka Jomvu karibu na shule" -> leak, jomvu_kuu
    "maji machafu yana harufu kipevu"      -> dirty, kipevu
    "BEI 50 Miritini"                      -> price 50 KES / 20 L, miritini
    "JIUNGE Changamwe"                     -> subscribe to alerts
    "HALI Port Reitz"                      -> status request
    "PIMA Kipevu CL 0.1 TURB 8 PH 7.2"     -> field test result (registered testers)
"""
import re

from .config import AREAS
from .quality import normalise_metric

COMMANDS = {
    "subscribe": ["jiunge", "join", "subscribe", "sajili"],
    "unsubscribe": ["acha", "stop", "ondoa", "unsubscribe"],
    "status": ["hali", "status", "taarifa"],
    "help": ["msaada", "help", "saidia"],
    "price": ["bei", "price"],
    "test": ["pima", "test", "kipimo"],
}

# Order matters: restored before no_water ("maji yamerudi" contains "maji").
# Kiswahili verbs take prefixes (li-me-pasuka, li-na-vuja), so Swahili stems are
# matched anywhere in a word; English words must match at a word start.
KEYWORDS = [
    ("restored", ["rudi", "rejea", "yamekuja"], ["restored", "water is back", "water back"]),
    ("leak", ["vuja", "pasuka", "vunjika", "mwagika"], ["leak", "burst"]),
    ("dirty", ["chafu", "harufu", "rangi", "tope"], ["dirty", "smell", "brown", "muddy", "taste", "colour", "color"]),
    ("no_water", ["hakuna", "hamna", "mekatika", "katizwa", "kauka", "kavu"], ["no water", "nowater", "no supply", "dry"]),
]

EN_WORDS = {"join", "subscribe", "stop", "unsubscribe", "status", "help", "price", "test",
            "restored", "water", "back", "leak", "burst", "dirty", "smell", "brown", "muddy",
            "taste", "colour", "color", "no", "supply", "dry", "nowater"}


def _norm(text):
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s.,=-]", " ", (text or "").lower())).strip()


def find_area(text):
    t = _norm(text)
    compact = t.replace(" ", "")
    best = None
    for aid, name, _lat, _lon, aliases in AREAS:
        for alias in [name.lower()] + aliases:
            a = alias.lower()
            # whole-word match, or a long alias typed without spaces ("portreitz")
            if re.search(r"\b" + re.escape(a) + r"\b", t) or (len(a) > 5 and a.replace(" ", "") in compact):
                # prefer the longest alias match ("jomvu kuu" over "jomvu")
                if best is None or len(a) > best[1]:
                    best = (aid, len(a))
    return best[0] if best else None


def detect_lang(text):
    words = set(_norm(text).split())
    return "en" if len(words & EN_WORDS) >= 1 and not words & {"maji", "hakuna", "bomba", "na", "ya"} else "sw"


def parse(text):
    """Return {"kind", "area", "value", "lang", "metrics"}."""
    t = _norm(text)
    first = t.split(" ", 1)[0] if t else ""
    out = {"kind": "unknown", "area": find_area(t), "value": None, "lang": detect_lang(t), "metrics": {}}

    for kind, words in COMMANDS.items():
        if first in words:
            out["kind"] = kind
            break

    if out["kind"] == "price":
        m = re.search(r"\b(\d{1,4})(?:\.\d+)?\b", t)
        if m:
            out["value"] = float(m.group(1))
        else:
            out["kind"] = "unknown"
        return out

    if out["kind"] == "test":
        # pairs like "cl 0.1", "cl=0.1", "turb 8", "ph7.2"
        for name, val in re.findall(r"([a-z][a-z0-9_.]*?)\s*=?\s*(-?\d+(?:\.\d+)?)", t):
            m = normalise_metric(name)
            if m:
                out["metrics"][m] = float(val)
        if not out["metrics"]:
            out["kind"] = "unknown"
        return out

    if out["kind"] != "unknown":
        return out

    for kind, stems, en_words in KEYWORDS:
        if any(s in t for s in stems) or any(re.search(r"\b" + re.escape(w), t) for w in en_words):
            out["kind"] = kind
            break
    return out


AREA_NAMES = {a[0]: a[1] for a in AREAS}
AREA_LIST = ", ".join(a[1] for a in AREAS)


def reply(kind, lang, area=None, extra=""):
    """Short (<160 char where possible) confirmation messages."""
    name = AREA_NAMES.get(area, area or "")
    sw = {
        "no_water": f"Asante. Ripoti ya kukosa maji {name} imepokelewa na kutumwa MOWASCO.",
        "dirty": f"Asante. Ripoti ya maji machafu {name} imepokelewa. Chemsha maji ya kunywa hadi tutakapothibitisha.",
        "leak": f"Asante! Ripoti ya bomba linalovuja {name} imetumwa kwa mafundi wa MOWASCO.",
        "restored": f"Asante. Tumerekodi maji yamerudi {name}.",
        "price": f"Asante. Bei ya mchuuzi {name} imerekodiwa.",
        "subscribe": f"Umejiunga na arifa za maji za {name}. Tuma ACHA {name} kujiondoa.",
        "unsubscribe": f"Umeondolewa kwenye arifa za {name}.",
        "test": f"Kipimo cha {name} kimepokelewa. {extra}",
        "need_area": f"Tafadhali taja eneo: {AREA_LIST}.",
        "not_tester": "Namba yako haijasajiliwa kutuma vipimo. Wasiliana na MOWASCO.",
        "help": "MajiLinda: tuma HAKUNA MAJI <eneo>, MAJI MACHAFU <eneo>, BOMBA LINAVUJA <eneo>, BEI <shilingi> <eneo>, HALI <eneo>, JIUNGE <eneo>.",
    }
    en = {
        "no_water": f"Thank you. Your no-water report for {name} has been sent to MOWASCO.",
        "dirty": f"Thank you. Dirty-water report for {name} received. Boil drinking water until we confirm.",
        "leak": f"Thank you! Leak report for {name} sent to MOWASCO technicians.",
        "restored": f"Thank you. Supply restored in {name} recorded.",
        "price": f"Thank you. Vendor price for {name} recorded.",
        "subscribe": f"You will get water alerts for {name}. Send STOP {name} to leave.",
        "unsubscribe": f"You will no longer get alerts for {name}.",
        "test": f"Test for {name} received. {extra}",
        "need_area": f"Please include your area: {AREA_LIST}.",
        "not_tester": "Your number is not registered to send test results. Contact MOWASCO.",
        "help": "MajiLinda: send NO WATER <area>, DIRTY <area>, LEAK <area>, PRICE <KES> <area>, STATUS <area>, JOIN <area>.",
    }
    table = en if lang == "en" else sw
    return table.get(kind, table["help"]).strip()

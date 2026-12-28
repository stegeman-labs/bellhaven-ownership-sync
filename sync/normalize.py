"""Text normalization. Pure functions, no I/O, covered by tests/test_normalize.py."""
import re

_SUFFIX = {
    "street": "st", "avenue": "ave", "av": "ave", "road": "rd", "drive": "dr",
    "lane": "ln", "boulevard": "blvd", "court": "ct", "place": "pl", "pike": "pk",
    "highway": "hwy", "parkway": "pkwy", "circle": "cir", "terrace": "ter",
    "trail": "trl", "square": "sq",
}
_DIRECTION = {
    "north": "n", "south": "s", "east": "e", "west": "w",
    "northwest": "nw", "northeast": "ne", "southwest": "sw", "southeast": "se",
}
_NAME_STOP = {"the", "of", "at", "and", "a"}
_NAME_SYNONYM = {
    "rehabilitation": ["rehab"],
    "centre": ["center"],
    "ctr": ["center"],
    "healthcare": ["health", "care"],
}


def _words(text):
    return re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower().replace("&", " and ")).split()


def street_key(street):
    """'1250 Northwest Franklin Street' and '1250 NW Franklin St' -> '1250 nw franklin st'."""
    return " ".join(_DIRECTION.get(w, _SUFFIX.get(w, w)) for w in _words(street))


def house_number(street):
    match = re.match(r"\s*(\d+)", street or "")
    return match.group(1) if match else ""


def is_po_box(street):
    return bool(re.match(r"\s*p\.?\s*o\.?\s*box\b", street or "", re.I))


def zip5(value):
    match = re.search(r"\d{5}", value or "")
    return match.group(0) if match else ""


def phone_key(phone):
    digits = re.sub(r"\D", "", phone or "")
    return digits[-10:] if len(digits) >= 10 else ""


def person_key(name):
    return " ".join(_words(name))


def name_tokens(name):
    tokens = []
    for word in _words(name):
        if word in _NAME_STOP:
            continue
        tokens.extend(_NAME_SYNONYM.get(word, [word]))
    return tokens


def name_similarity(a, b):
    """Token overlap (Jaccard), 0 to 1. Deliberately not character based:
    'Bellhaven of Marion' and 'Bellhaven of Marietta' must not look alike."""
    ta, tb = set(name_tokens(a)), set(name_tokens(b))
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)

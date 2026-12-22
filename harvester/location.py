"""Location classification: Canada / US / remote flavours / other.

Classification works per location fragment so that a multi-site posting such as
"Austin, TX; Toronto, ON" keeps only its Canadian part.
"""

from __future__ import annotations

import re
from enum import StrEnum

from .text import clean, fold


class Loc(StrEnum):
    CANADA = "canada"
    REMOTE_CANADA = "remote_canada"
    REMOTE_NA = "remote_north_america"
    US = "us"
    REMOTE_US = "remote_us"
    REMOTE_ANY = "remote_unqualified"
    OTHER = "other"          # outside North America
    UNKNOWN = "unknown"      # empty / "3 Locations" etc.


_PROVINCE_CODES = r"(?:ON|BC|QC|AB|MB|SK|NS|NB|NL|PE|PEI|YT|NT|NU)"
_CAN_PREFIX_RE = re.compile(r"(?:^|[\s(,;])CAN?(?:-|\s*,|\s*$)")  # Workday "CAN-ON-Toronto", "Toronto, CA"
_PROVINCES = (
    "ontario", "british columbia", "quebec", "alberta", "manitoba", "saskatchewan", "nova scotia",
    "new brunswick", "newfoundland", "prince edward island", "yukon", "northwest territories", "nunavut",
)
# Unambiguous Canadian cities / regions (ambiguous ones like London, Hamilton, Victoria,
# Windsor, Kingston, Cambridge, Burlington are only trusted with a province/country marker).
CANADIAN_CITIES = (
    "toronto", "gta", "greater toronto", "vancouver", "montreal", "ottawa", "kanata", "waterloo",
    "kitchener", "calgary", "edmonton", "halifax", "mississauga", "markham", "brampton", "vaughan",
    "oakville", "richmond hill", "burnaby", "surrey, bc", "gatineau", "quebec city", "laval",
    "saskatoon", "regina", "winnipeg", "fredericton", "moncton", "st. john's", "guelph",
    "north york", "scarborough", "etobicoke", "thornhill", "concord, on", "bromont", "sherbrooke",
    "longueuil", "boucherville", "pickering", "ajax", "whitby", "oshawa", "barrie", "brossard",
    "charlottetown", "bedford, ns", "dartmouth, ns", "kelowna", "nanaimo", "lethbridge", "red deer",
)
_AMBIGUOUS_CA_CITIES = ("london", "hamilton", "victoria", "windsor", "kingston", "cambridge", "burlington",
                        "richmond", "sudbury", "peterborough")
_US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS",
    "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY",
    "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC", "PR",
}
_US_STATE_NAMES = (
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware",
    "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky",
    "louisiana", "maine", "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "new hampshire", "new jersey", "new mexico",
    "new york", "north carolina", "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania",
    "rhode island", "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont",
    "virginia", "washington", "west virginia", "wisconsin", "wyoming",
)
_US_CITIES = ("san francisco", "new york", "nyc", "seattle", "boston", "austin", "chicago", "los angeles",
              "santa clara", "mountain view", "palo alto", "sunnyvale", "san jose", "bay area",
              "silicon valley", "pittsburgh", "denver", "atlanta", "san diego", "menlo park", "redmond")
_US_STATE_CODE_RE = re.compile(r"(?:,|\s-|^)\s*([A-Z]{2})\b(?!-)")
_US_WORDS_CI = re.compile(r"\b(?:united states|usa)\b|\bu\.s\.(?:a\.)?(?!\w)", re.I)
_US_WORDS_CS = re.compile(r"\bUSA?\b|^US-")  # case-sensitive so "us" in prose never matches


def _has_us_words(s: str) -> bool:
    return bool(_US_WORDS_CI.search(s) or _US_WORDS_CS.search(s))
_REMOTE_RE = re.compile(r"\b(remote|work from home|wfh|anywhere|distributed|virtual)\b", re.I)
_NA_RE = re.compile(r"\b(north america|americas|na remote|remote[-\s,(]+na)\b", re.I)
_OTHER_RE = re.compile(
    r"\b(uk|united kingdom|england|london, uk|ireland|germany|france|paris|berlin|munich|netherlands|amsterdam|"
    r"spain|italy|switzerland|zurich|poland|india|bangalore|bengaluru|hyderabad|pune|china|prc|shanghai|beijing|"
    r"shenzhen|japan|tokyo|korea|seoul|singapore|taiwan|taipei|israel|tel aviv|australia|sydney|melbourne|brazil|"
    r"mexico|armenia|yerevan|romania|czech|slovakia|bratislava|peru|lima|south korea|rotterdam|the hague|eindhoven|sweden|denmark|finland|norway|vietnam|philippines|emea|apac|europe|latam)\b",
    re.I,
)
_COUNT_ONLY_RE = re.compile(r"^\d+\s+locations?$", re.I)


def split_locations(raw: str | list[str] | None) -> list[str]:
    if not raw:
        return []
    items = raw if isinstance(raw, list) else [raw]
    out: list[str] = []
    for item in items:
        for part in re.split(r"[;|•\n]|</?br\s*/?>|\s{2,}|\s+/\s+", str(item)):
            part = clean(part).strip(" ,-")
            if part and part not in out:
                out.append(part)
    return out


_PROVINCE_NAME_RE = re.compile(r"\b(" + "|".join(_PROVINCES) + r")\b")
# Two-letter codes that are also common country codes (Netherlands, Peru, Slovakia) only count
# next to a known Canadian city.
_AMBIGUOUS_CODES = {"NL", "PE", "SK"}
_CODE_FIND_RE = re.compile(rf"(?:,|\s-|\()\s*({_PROVINCE_CODES})\b(?!-)|^\s*({_PROVINCE_CODES})\b")


def _known_ca_city(f: str) -> bool:
    return any(re.search(rf"\b{re.escape(c)}\b", f) for c in CANADIAN_CITIES)


def _province_code_hit(s: str, f: str) -> bool:
    codes = {a or b for a, b in _CODE_FIND_RE.findall(s)}
    if codes - _AMBIGUOUS_CODES:
        return True
    return bool(codes) and _known_ca_city(f)


def _us_state_codes(s: str) -> set[str]:
    return {m for m in _US_STATE_CODE_RE.findall(s) if m in _US_STATES}


def classify_one(location: str) -> Loc:
    """Order matters: explicit country words beat everything, explicit US / foreign markers beat
    Canadian province names and codes (so "New Brunswick, NJ" is US and "Lima, PE" is not PEI),
    and "CA" is only California when no Canadian city is present."""
    s = clean(location)
    if not s or _COUNT_ONLY_RE.match(s):
        return Loc.UNKNOWN
    f = fold(s)
    remote = bool(_REMOTE_RE.search(s))
    ca = Loc.REMOTE_CANADA if remote else Loc.CANADA
    us = Loc.REMOTE_US if remote else Loc.US
    if re.search(r"\bcanada\b", f):
        return ca
    us_codes = _us_state_codes(s) - {"CA"}
    if us_codes or _has_us_words(s):
        return us
    if _OTHER_RE.search(s):
        return Loc.OTHER
    known_city = _known_ca_city(f)
    if _PROVINCE_NAME_RE.search(f) or _province_code_hit(s, f):
        return ca
    if known_city or (_CAN_PREFIX_RE.search(s) and any(c in f for c in _AMBIGUOUS_CA_CITIES)):
        return ca   # "Toronto" or "Toronto, CA" (CA = country code here, not California)
    if remote and _NA_RE.search(s):
        return Loc.REMOTE_NA
    if "CA" in _us_state_codes(s) or any(re.search(rf"\b{n}\b", f) for n in _US_STATE_NAMES + _US_CITIES):
        return us
    if remote:
        return Loc.REMOTE_ANY
    if any(re.search(rf"\b{c}\b", f) for c in _AMBIGUOUS_CA_CITIES):
        return Loc.UNKNOWN
    return Loc.OTHER


def classify(locations: list[str]) -> list[tuple[str, Loc]]:
    return [(loc, classify_one(loc)) for loc in locations]

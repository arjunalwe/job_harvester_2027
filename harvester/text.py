"""Pure text helpers: cleaning, URL canonicalization, date / term / pay extraction.

Everything here is side-effect free so it can be unit tested in isolation.
"""

from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup

_WS = re.compile(r"\s+")
# Emoji, pictographs, regional-indicator flags, dingbats, variation selectors, ZWJ.
_EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿️‍⭐⬆↔-↪]")


def utc_today() -> date:
    return datetime.now(timezone.utc).date()


def clean(value: object) -> str:
    if value is None:
        return ""
    s = html.unescape(str(value)).replace("\xa0", " ")
    return _WS.sub(" ", s).strip()


def strip_emoji(value: str) -> str:
    return clean(_EMOJI.sub("", value or ""))


def fold(value: str) -> str:
    """Lowercase + strip accents ('Montréal' -> 'montreal') for matching."""
    nfkd = unicodedata.normalize("NFKD", value or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


def html_to_text(fragment: str | None, limit: int = 20000) -> str:
    if not fragment:
        return ""
    raw = html.unescape(fragment) if "&lt;" in fragment else fragment
    text = BeautifulSoup(raw, "html.parser").get_text(" ")
    return clean(text)[:limit]


def short_hash(value: str, n: int = 12) -> str:
    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:n]


# --------------------------------------------------------------------------- URLs

_TRACKING_PARAMS = {
    "ref", "refs", "source", "src", "gh_src", "lever-source", "lever-origin", "lever-via",
    "trk", "referrer", "utm", "fbclid", "gclid", "mc_cid", "mc_eid", "codes", "jobboard",
}


def canonical_url(url: str | None) -> str:
    """Normalize a job URL for de-duplication (never used as the outgoing link)."""
    if not url:
        return ""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url.strip().lower()
    host = parts.netloc.lower().removeprefix("www.")
    if host == "boards.greenhouse.io":
        host = "job-boards.greenhouse.io"
    path = parts.path
    if "myworkdayjobs.com" in host:
        path = re.sub(r"^/[a-z]{2}-[a-z]{2}(?=/)", "", path, flags=re.I)
    path = path.rstrip("/")
    for suffix in ("/apply", "/application"):
        if path.lower().endswith(suffix):
            path = path[: -len(suffix)]
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith("utm_")
    ]
    return urlunsplit(("https", host, path, urlencode(sorted(query)), "")).lower()


# --------------------------------------------------------------------------- dates

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_REL = re.compile(
    r"\b(\d+)(\+?)\s*(h|hr|hrs|hours?|d|days?|w|wks?|weeks?|mo|mos|months?|y|yrs?|years?)\b")
_MONTH_DAY = re.compile(r"\b([a-z]{3})[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?(?:\s+(\d{4}))?\b")
_ISO = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_SLASH = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")


def parse_date(value: object, today: date | None = None) -> date | None:
    """Parse epoch seconds/ms, ISO strings, 'Dec 18, 2026', '3d', 'Posted 30+ Days Ago', ..."""
    today = today or utc_today()
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = value / 1000 if value > 1e11 else value
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).date()
        except (OverflowError, OSError, ValueError):
            return None
    s = clean(value)
    low = s.lower()
    if re.fullmatch(r"\d{10,13}", s):
        return parse_date(int(s), today)
    if m := _ISO.search(s):
        try:
            return date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            return None
    if "today" in low or "just posted" in low or "just now" in low:
        return today
    if "yesterday" in low:
        return today - timedelta(days=1)
    if m := _REL.search(low):
        n, plus, unit = int(m[1]), m[2], m[3]
        if unit.startswith("h"):
            days = 0
        elif unit.startswith("d"):
            days = n
        elif unit.startswith("w"):
            days = 7 * n
        elif unit.startswith("mo"):
            days = 30 * n
        else:
            days = 365 * n
        return today - timedelta(days=days + (1 if plus else 0))
    if m := _MONTH_DAY.search(low):
        month = _MONTHS.get(m[1])
        if month:
            year = int(m[3]) if m[3] else today.year
            try:
                d = date(year, month, int(m[2]))
            except ValueError:
                return None
            if not m[3] and d > today + timedelta(days=2):
                d = d.replace(year=year - 1)
            return d
    if m := _SLASH.search(s):
        try:
            return date(int(m[3]), int(m[1]), int(m[2]))
        except ValueError:
            return None
    return None


# --------------------------------------------------------------------------- terms

_SEASON_NAMES = {"summer": "Summer", "winter": "Winter", "fall": "Fall", "autumn": "Fall", "spring": "Spring",
                 # French (Quebec postings), matched on accent-folded text
                 "ete": "Summer", "hiver": "Winter", "automne": "Fall", "printemps": "Spring"}
_SEASONS = r"(summer|winter|fall|autumn|spring|ete|hiver|automne|printemps)"
_SEASONS_NC = "(?:" + _SEASONS[1:]
# "Summer 2027", "Summer/Fall 2027", "Summer & Fall 2027", "Winter, Summer 2027"
_SEASON_YEAR = re.compile(
    rf"\b({_SEASONS_NC}(?:\s*(?:/|&|,|and|or)\s*{_SEASONS_NC})*)(?:\s+terms?)?\s*[-/,]?\s*'?((?:20)?2[4-9])\b",
    re.I)
_SEASON_WORD = re.compile(rf"\b{_SEASONS}\b", re.I)
# Description matches only count with internship-start context, and never near graduation /
# cohort wording ("expected graduation Spring 2028", "our Summer 2025 cohort").
_TERM_CONTEXT = re.compile(r"(start|term|intern|co-?op|placement|session|stage|stagiaire|position|role)", re.I)
_TERM_NOT_CONTEXT = re.compile(r"(graduat|class of|cohort|expected|completed|previous|last (year|summer))", re.I)
_YEAR_SEASON = re.compile(rf"\b(20[2-3]\d)\s*-?\s*{_SEASONS}\b", re.I)
_MONTH_NAMES = (r"(january|february|march|april|may|june|july|august|september|october|november|december"
                r"|jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec)")
_MONTH_YEAR = re.compile(rf"\b{_MONTH_NAMES}\.?\s+(20[2-3]\d)\b", re.I)
_START_MONTH_YEAR = re.compile(
    rf"\b(?:start(?:ing|s)?|commenc\w*|beginning|begin)\b[^.\n]{{0,40}}?\b{_MONTH_NAMES}\.?\s+(20[2-3]\d)\b",
    re.I)
_YEAR = re.compile(r"\b(20[2-3]\d)\b")


def _month_to_season(month: str) -> str:
    idx = _MONTHS[month[:3].lower()]
    if idx <= 4:
        return "Winter"
    if idx <= 8:
        return "Summer"
    return "Fall"


def _norm_year(y: str) -> int:
    return int(y) if len(y) == 4 else 2000 + int(y)


def detect_terms(text: str, *, description: bool = False) -> list[str]:
    """Return explicit terms like ['Summer 2027', 'Fall 2026'] found in text (ordered, unique).

    description=True applies the stricter rules for long free text: season matches need
    internship/start context in the preceding words (and no graduation/cohort wording), and month
    matches need an explicit "starting ..." phrase.
    """
    found: list[str] = []
    text = fold(text or "")

    def add(t: str) -> None:
        if t not in found:
            found.append(t)

    def context_ok(start: int, end: int) -> bool:
        """Same-sentence window around the match must look like an internship term."""
        if not description:
            return True
        before = re.split(r"[.!?\n]", text[max(0, start - 80):start])[-1]
        after = re.split(r"[.!?\n]", text[end:end + 60])[0]
        window = f"{before} {after}"
        return bool(_TERM_CONTEXT.search(window)) and not _TERM_NOT_CONTEXT.search(window)

    used: list[tuple[int, int]] = []
    for m in _SEASON_YEAR.finditer(text):
        used.append(m.span())
        if not context_ok(m.start(), m.end()):
            continue
        for season in _SEASON_WORD.findall(m[1]):
            add(f"{_SEASON_NAMES[season.lower()]} {_norm_year(m[2])}")
    for m in _YEAR_SEASON.finditer(text):
        if any(a < m.end() and m.start() < b for a, b in used):
            continue  # "Fall 2026 / Winter 2027": 2026 already belongs to Fall
        if context_ok(m.start(), m.end()):
            add(f"{_SEASON_NAMES[m[2].lower()]} {m[1]}")
    month_re = _START_MONTH_YEAR if description else _MONTH_YEAR
    for m in month_re.finditer(text):
        if not description or not _TERM_NOT_CONTEXT.search(m[0]):
            add(f"{_month_to_season(m[1])} {m[2]}")
    return found


def detect_years(text: str) -> set[int]:
    return {int(y) for y in _YEAR.findall(text or "")}


_NUM_WORDS = {"four": 4, "eight": 8, "twelve": 12, "sixteen": 16}
_LEN_TOKEN = r"(?:4|8|12|16|four|eight|twelve|sixteen)"
_TERM_LEN = re.compile(
    rf"\b({_LEN_TOKEN})(?=[\s-]*(?:(?:or|to|/|,|and|-|–|—)\s*{_LEN_TOKEN}\s*)*[\s\-–—]*months?\b)", re.I)
_TERM_WEEKS = re.compile(r"\b(1[2-7])[\s-]*weeks?\b", re.I)


def detect_term_length(text: str) -> str:
    """'4, 8 or 12-month co-op' -> '4/8/12 months'; '16-week work term' -> '4 months'."""
    lengths: set[int] = set()
    for m in _TERM_LEN.finditer(text or ""):
        tok = m[1].lower()
        lengths.add(_NUM_WORDS.get(tok) or int(tok))
    if not lengths and _TERM_WEEKS.search(text or ""):
        lengths.add(4)
    if not lengths:
        return ""
    ordered = sorted(lengths)
    return f"{ordered[0]} months" if len(ordered) == 1 else "/".join(map(str, ordered)) + " months"


# --------------------------------------------------------------------------- pay

@dataclass(frozen=True)
class Pay:
    amount: float
    basis: str           # e.g. "Hourly CAD"
    low: float
    high: float

    @property
    def range_text(self) -> str:
        cur = self.basis.split()[-1]
        if self.low == self.high:
            return f"{self.low:g} {cur}"
        return f"{self.low:g}-{self.high:g} {cur}"


_CUR = r"(?:CA\$|C\$|CAD\s?\$?|US\$|USD\s?\$?|\$)"
_NUM = r"(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?\s?([kK])?"
_INTERVAL = r"(?:\s*(?:/|per|an|a)\s*(?P<{name}>hour|hr|h|year|yr|annum|month|mo|week|wk)\b)"
_PAY = re.compile(
    rf"(?P<cur>{_CUR})\s?(?P<lo>\d{{1,3}}(?:,\d{{3}})+|\d+)(?:\.(?P<lof>\d{{1,2}}))?\s?(?P<lok>[kK])?"
    + _INTERVAL.format(name="i1") + "?"            # "$25/hr - $30/hr"
    + rf"(?:\s*(?:-|–|—|to)\s*(?:{_CUR})?\s?(?P<hi>\d{{1,3}}(?:,\d{{3}})+|\d+)(?:\.(?P<hif>\d{{1,2}}))?\s?(?P<hik>[kK])?)?"
    + r"\s*(?P<cur2>CAD|USD)?"
    + "(?:" + _INTERVAL.format(name="i2") + r"|\s+(?P<i3>hourly|annually|yearly|monthly|weekly)\b)?",
    re.I,
)
_BIG_SUFFIX = re.compile(r"^\s*(?:million|billion|m\b|b\b|bn\b|mm\b)", re.I)
_BASIS = {
    "hour": "Hourly", "hr": "Hourly", "h": "Hourly", "hourly": "Hourly",
    "year": "Annual", "yr": "Annual", "annum": "Annual", "annually": "Annual", "yearly": "Annual",
    "month": "Monthly", "mo": "Monthly", "monthly": "Monthly",
    "week": "Weekly", "wk": "Weekly", "weekly": "Weekly",
}
_PLAUSIBLE = {"Hourly": (12, 300), "Annual": (20_000, 500_000), "Monthly": (1_500, 40_000), "Weekly": (400, 10_000)}


def _to_num(whole: str | None, frac: str | None, k: str | None) -> float | None:
    if not whole:
        return None
    v = float(whole.replace(",", "") + (f".{frac}" if frac else ""))
    return v * 1000 if k else v


# Case-sensitive: "join us" / "tell us" / "North American" must not read as USD context.
_CTX_US = re.compile(r"(\bU\.S\.?(?!\w)|\bUS\b|\bUSA\b|United States|united states)")
_CTX_CA = re.compile(r"(canad|\bCAD\b|ontario|toronto|vancouver|montreal|quebec)", re.I)


def _currency(token: str, explicit: str | None, context: str, default_currency: str) -> str:
    t = (explicit or token or "").upper()
    if t.startswith(("CA", "C$")):
        return "CAD"
    if t.startswith(("US", "USD")):
        return "USD"
    # bare "$": look at the words just before it ("the Canada hourly range is $41-$53")
    us, ca = _CTX_US.search(context), _CTX_CA.search(context)
    if us and not ca:
        return "USD"
    if ca and not us:
        return "CAD"
    if us and ca:
        return "USD" if us.end() > ca.end() else "CAD"
    return default_currency


def extract_pay(text: str, default_currency: str = "USD") -> Pay | None:
    """Find a plausible compensation figure in free text, preferring `default_currency`
    (the job location's currency) when a posting lists several ranges."""
    candidates: list[Pay] = []
    for m in _PAY.finditer(text or ""):
        if _BIG_SUFFIX.match(text[m.end():m.end() + 10]):
            continue
        low = _to_num(m["lo"], m["lof"], m["lok"])
        high = _to_num(m["hi"], m["hif"], m["hik"]) or low
        if low is None:
            continue
        interval = (m["i2"] or m["i3"] or m["i1"] or "").lower()
        basis = _BASIS.get(interval)
        if not basis:
            if not m["hi"] and not m["lok"]:
                continue  # a lone "$40" with no interval/range is too ambiguous
            basis = "Hourly" if high < 300 else "Annual" if high >= 20_000 else None
        if not basis:
            continue
        lo_ok, hi_ok = _PLAUSIBLE[basis]
        if not (lo_ok <= low <= hi_ok and lo_ok <= high <= hi_ok and high >= low):
            continue
        context = text[max(0, m.start() - 60):m.start()]
        cur = _currency(m["cur"], m["cur2"], context, default_currency)
        candidates.append(Pay(amount=round((low + high) / 2, 2), basis=f"{basis} {cur}", low=low, high=high))
    if not candidates:
        return None
    for pay in candidates:
        if pay.basis.endswith(default_currency):
            return pay
    return candidates[0]


_DEADLINE = re.compile(
    r"(?:application\s+deadline|deadline\s+to\s+apply|deadline|apply\s+by|applications?\s+(?:will\s+)?close[sd]?"
    r"|closing\s+date)\s*(?:is|:|on|-)?\s*(?:(?!posted)[^.\n;]){0,25}?"
    r"(\b[A-Z][a-z]{2,8}\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}|\d{4}-\d{2}-\d{2})",
    re.I,
)


def extract_deadline(text: str) -> str:
    if m := _DEADLINE.search(text or ""):
        d = parse_date(m[1])
        if d:
            return d.isoformat()
    return ""

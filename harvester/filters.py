"""Candidate-calibrated filtering. `FilterPolicy.evaluate(job)` returns a Decision and, for kept
jobs, fills the derived fields (lane, work_term, term_length, location)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from .location import Loc, classify
from .models import Job
from .text import detect_term_length, detect_terms, detect_years, fold, utc_today

# Drop reasons (stable strings; they show up in run reports).
CLOSED = "closed"
US_CITIZEN = "us_citizenship"
ADV_DEGREE = "advanced_degree"
NON_INTERN_TRACK = "non_intern_track"
NOT_INTERN = "not_intern"
NON_TECH = "non_technical"
NO_LANE = "no_lane_match"
WRONG_TERM = "wrong_term"
STALE = "stale"
LOCATION = "location"
KEPT = "kept"


@dataclass(frozen=True)
class Decision:
    keep: bool
    reason: str
    detail: str = ""


def _compile(patterns: list[str] | None) -> list[re.Pattern[str]]:
    return [re.compile(p, re.I) for p in (patterns or [])]


def _any(patterns: list[re.Pattern[str]], text: str) -> re.Match[str] | None:
    for p in patterns:
        if m := p.search(text):
            return m
    return None


class FilterPolicy:
    def __init__(self, cfg: dict[str, Any], *, max_age_days: int | None = None, today: date | None = None):
        self.cfg = cfg
        self.today = today or utc_today()
        self.max_age_days = int(max_age_days if max_age_days is not None else cfg.get("max_age_days", 30))
        wl = cfg.get("watchlist_max_age_days")
        # Live company boards only list open roles, so their window can be longer (None = same as above).
        self.watchlist_max_age_days = int(wl) if wl is not None else self.max_age_days

        terms = cfg.get("terms", {}) or {}
        self.accept_terms = {t.lower() for t in terms.get("accept", ["Summer 2027"])}
        self.wrong_years = set(terms.get("wrong_years_in_title", [2025, 2026]))
        self.target_year = int(terms.get("target_year", 2027))
        self.unspecified_label = terms.get("unspecified_label", "")

        loc = cfg.get("location", {}) or {}
        self.include_us = bool(loc.get("include_us", False))
        self.keep_remote_na = bool(loc.get("keep_remote_north_america", True))
        self.keep_unqualified_remote = bool(loc.get("keep_unqualified_remote", False))
        self.keep_unknown_watchlist = bool(loc.get("keep_unknown_location_watchlist", True))

        self.intern = _compile(cfg.get("intern_patterns"))
        self.intern_types = {t.lower() for t in cfg.get("intern_employment_types", [])}
        self.closed = _compile(cfg.get("closed_markers"))
        self.track_always = _compile(cfg.get("non_intern_track_patterns"))
        self.track_unless_intern = _compile(cfg.get("non_intern_track_unless_intern_patterns"))
        self.intern_title = _compile(cfg.get("intern_title_patterns"))
        self.us_citizen = _compile(cfg.get("us_citizenship_patterns"))
        self.us_clearance = _compile(cfg.get("us_clearance_patterns"))
        self.us_export = _compile(cfg.get("us_export_control_patterns"))
        self.dept_ignore = _compile(cfg.get("department_ignore_patterns"))
        self.adv_title = _compile(cfg.get("advanced_degree_title_patterns"))
        self.adv_desc = _compile(cfg.get("advanced_degree_description_patterns"))
        self.undergrad_values = {v.lower() for v in cfg.get("undergrad_degree_values", ["Bachelor's"])}
        self.non_tech = _compile(cfg.get("non_technical_patterns"))
        self.rescue = _compile(cfg.get("technical_rescue_patterns"))
        self.lanes = {name: _compile(pats) for name, pats in (cfg.get("lanes") or {}).items()}
        self.category_lanes: dict[str, tuple[str, re.Pattern[str] | None]] = {}
        for cat, spec in (cfg.get("category_lanes") or {}).items():
            if isinstance(spec, str):
                self.category_lanes[cat] = (spec, None)
            else:
                req = spec.get("title_requires")
                self.category_lanes[cat] = (spec["lane"], re.compile(req, re.I) if req else None)

    # ------------------------------------------------------------------ helpers
    def is_intern(self, job: Job) -> bool:
        if job.employment_type and fold(job.employment_type) in self.intern_types:
            return True
        return bool(_any(self.intern, fold(f"{job.job_title} {job.employment_type}")))

    def classify_lane(self, job: Job) -> str:
        text = fold(f"{job.job_title} {job.department}")
        best, best_score = "", 0
        for name, pats in self.lanes.items():
            score = sum(1 for p in pats if p.search(text))
            if score > best_score:
                best, best_score = name, score
        if not best and job.category in self.category_lanes:
            lane, requires = self.category_lanes[job.category]
            if requires is None or requires.search(fold(job.job_title)):
                best = lane
        return best

    def _normalize_declared(self, raw: str) -> list[str]:
        """Repo term cells: 'Summer 2027', 'Summer', 'S27', 'N/A', free text -> canonical terms."""
        if not raw or raw.strip().upper() in {"N/A", "NA", "-", "TBD"}:
            return []
        if found := detect_terms(raw):
            return found
        seasons = re.findall(r"\b(summer|winter|fall|autumn|spring|ete|hiver|automne)\b", fold(raw))
        if seasons:
            names = {"ete": "Summer", "hiver": "Winter", "automne": "Fall", "autumn": "Fall"}
            out = []
            for s_ in seasons:
                name = names.get(s_, s_.capitalize())
                out.append(f"Summer {self.target_year}" if name == "Summer" else f"{name} (year unspecified)")
            return out
        return []   # unrecognized cell text -> treat as unspecified, never as a wrong term

    def _resolve_term(self, job: Job) -> tuple[bool, str, str]:
        """Returns (ok, work_term, detail)."""
        title = job.job_title
        terms = [t for raw in job.declared_terms for t in self._normalize_declared(raw)]
        terms += detect_terms(title)
        if not terms and job.description:
            loose = detect_terms(job.description)
            if hit := [t for t in loose if t.lower() in self.accept_terms]:
                return True, hit[0], ""
            # Only drop on description terms stated as the internship's own term/start date.
            terms = detect_terms(job.description, description=True)
        accepted = [t for t in terms if t.lower() in self.accept_terms]
        if accepted:
            return True, accepted[0], ""
        if terms:
            return False, "", ", ".join(terms)
        years = detect_years(title)
        if years and self.target_year not in years and years & self.wrong_years:
            return False, "", f"title years {sorted(years)}"
        return True, self.unspecified_label, ""

    def _location_ok(self, job: Job, allow_us: bool) -> tuple[bool, str]:
        classified = classify(job.locations)
        home = (job.company_cfg.get("home_country") or "").upper()
        allowed: list[str] = []
        for raw, kind in classified:
            if home == "CA" and kind in (Loc.REMOTE_ANY, Loc.UNKNOWN):
                kind = Loc.REMOTE_CANADA if kind == Loc.REMOTE_ANY else Loc.CANADA
            if kind in (Loc.CANADA, Loc.REMOTE_CANADA):
                allowed.append(raw)
            elif kind == Loc.REMOTE_NA and self.keep_remote_na:
                allowed.append(raw)
            elif kind in (Loc.US, Loc.REMOTE_US) and allow_us:
                allowed.append(raw)
            elif kind == Loc.REMOTE_ANY and self.keep_unqualified_remote:
                allowed.append(raw)
        if allowed:
            # Canadian locations first so the sheet shows the relevant one.
            order = {Loc.CANADA: 0, Loc.REMOTE_CANADA: 1, Loc.REMOTE_NA: 2}
            kinds = dict(classified)
            allowed.sort(key=lambda r: order.get(kinds.get(r, Loc.OTHER), 3))
            return True, "; ".join(allowed)
        # Unknown is only trusted when NOTHING contradicts it ("London" + "London, England" -> drop).
        all_unknown = all(k == Loc.UNKNOWN for _, k in classified)
        if all_unknown and job.is_watchlist and self.keep_unknown_watchlist:
            return True, "; ".join(job.locations)
        return False, "; ".join(f"{r} [{k}]" for r, k in classified) or "no location"

    def _is_us_role(self, job: Job) -> bool:
        """True only when the posting is in the US and has no Canadian location (home_country aware)."""
        home = (job.company_cfg.get("home_country") or "").upper()
        kinds = set()
        for _, k in classify(job.locations):
            if home == "CA" and k in (Loc.REMOTE_ANY, Loc.UNKNOWN):
                k = Loc.CANADA
            kinds.add(k)
        return bool(kinds & {Loc.US, Loc.REMOTE_US}) and not (kinds & {Loc.CANADA, Loc.REMOTE_CANADA})

    def _citizenship_hit(self, text: str) -> re.Match[str] | None:
        """US-citizenship wording, ignoring inclusive/negated forms such as 'Canadian or US citizen'
        and 'non-US citizens welcome'."""
        for p in self.us_citizen:
            for m in p.finditer(text):
                window = text[max(0, m.start() - 50):m.end() + 50]
                if "canad" in window or re.search(r"non[- ]?$", text[max(0, m.start() - 5):m.start()]):
                    continue
                return m
        return None

    # ------------------------------------------------------------------ main
    def evaluate(self, job: Job) -> Decision:
        title_f = fold(job.job_title)
        desc_f = fold(job.description)
        structured = fold(f"{job.sponsorship} {' '.join(job.flags)}")

        # 1. closed / inactive
        if not job.active or "closed" in job.flags or _any(self.closed, job.job_title):
            return Decision(False, CLOSED)
        if "page_change" in job.flags:  # HTML watcher "page changed" notice for a hand-picked company
            job.lane, job.location = "Watchlist", "; ".join(job.locations)
            return Decision(True, KEPT)

        # 1b. post-grad / non-intern tracks (residencies, fellowships, new grad, ...)
        track = _any(self.track_always, title_f)
        if not track and not _any(self.intern_title, title_f):
            track = _any(self.track_unless_intern, title_f)
        if track:
            return Decision(False, NON_INTERN_TRACK, track.group(0))

        # 2. US citizenship / ITAR
        if "us_citizen" in job.flags or "u.s. citizenship is required" in structured:
            return Decision(False, US_CITIZEN, "structured flag")
        if m := self._citizenship_hit(f"{title_f} {desc_f}"):
            return Decision(False, US_CITIZEN, m.group(0))
        us_role = self._is_us_role(job)
        if us_role and (m := _any(self.us_clearance + self.us_export, f"{title_f} {desc_f}")):
            return Decision(False, US_CITIZEN, m.group(0))
        if not us_role and (m := _any(self.us_export, f"{title_f} {desc_f}")):
            # Canadian roles at space/defence firms cite ITAR next to the Controlled Goods Program,
            # which a Canadian citizen can clear; keep, but flag it in the sheet notes.
            note = f"Mentions {m.group(0).upper()}; check eligibility"
            if note not in job.meta_notes:
                job.meta_notes.append(note)

        # 3. Master's / PhD only
        if "advanced_degree" in job.flags:
            return Decision(False, ADV_DEGREE, "structured flag")
        if job.degrees and not ({d.lower() for d in job.degrees} & self.undergrad_values):
            return Decision(False, ADV_DEGREE, ",".join(job.degrees))
        undergrad_ok = re.search(r"\b(bs|b\.?sc|ba|beng|bachelor'?s?|undergrad(uate)?s?)\b", title_f)
        if not undergrad_ok and (m := _any(self.adv_title, title_f)):
            return Decision(False, ADV_DEGREE, m.group(0))
        if m := _any(self.adv_desc, desc_f):
            return Decision(False, ADV_DEGREE, m.group(0))

        # 4. intern signal (watchlist only; GitHub internship repos are intern by construction)
        if job.is_watchlist and not self.is_intern(job):
            return Decision(False, NOT_INTERN)

        # 5. non-technical departments
        if (m := _any(self.non_tech, title_f)) and not _any(self.rescue, title_f):
            return Decision(False, NON_TECH, m.group(0))
        dept_f = fold(job.department)
        if dept_f and not _any(self.dept_ignore, dept_f) and (m := _any(self.non_tech, dept_f)):
            # Department-only hit: a technical title (rescue word or any lane) still wins.
            title_only = Job(source="", origin="", external_id="", company="", job_title=job.job_title, job_link="")
            if not _any(self.rescue, title_f) and not self.classify_lane(title_only):
                return Decision(False, NON_TECH, f"dept: {m.group(0)}")

        # 6. lane
        lane = self.classify_lane(job)
        if not lane and not job.is_watchlist:
            return Decision(False, NO_LANE)

        # 7. term
        ok, work_term, detail = self._resolve_term(job)
        if not ok:
            return Decision(False, WRONG_TERM, detail)

        # 8. staleness
        max_age = self.watchlist_max_age_days if job.is_watchlist else self.max_age_days
        if job.date_posted and job.date_posted < self.today - timedelta(days=max_age):
            return Decision(False, STALE, job.date_posted.isoformat())

        # 9. location
        allow_us = bool(job.company_cfg.get("allow_us", self.include_us))
        loc_ok, loc_text = self._location_ok(job, allow_us)
        if not loc_ok:
            return Decision(False, LOCATION, loc_text)

        job.lane = lane or "Watchlist"
        job.work_term = work_term
        job.term_length = job.term_length or detect_term_length(f"{job.job_title} {job.description}")
        job.location = loc_text
        return Decision(True, KEPT)

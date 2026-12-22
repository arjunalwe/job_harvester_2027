"""Local JSON state committed back to the repo by the workflow.

Tracks every job successfully DELIVERED to the sheet (by external_id, canonical link and a
company/title/city fingerprint for cross-source de-duplication) plus per-source health so that
expirations are only computed from complete, healthy fetches.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from .models import SOURCE_GITHUB, Job, SourceResult
from .text import canonical_url, fold

log = logging.getLogger(__name__)
STATE_VERSION = 1

_COMPANY_SUFFIX = re.compile(r"\b(inc|incorporated|ltd|limited|llc|corp|corporation|co|company|plc|gmbh|ulc)\b\.?")
_TERM_NOISE = re.compile(
    r"[\(\[\-–—,]?\s*\b(summer|winter|fall|spring|autumn)?\s*(20)?2[5-9]\b\s*(intern(ship)?|co-?op)?s?\s*[\)\]]?", re.I)


# Common aliases across repos ("BMO" vs "Bank of Montreal"). Keys/values are norm_company() output.
COMPANY_ALIASES = {
    "bmo": "bankofmontreal", "bmofinancialgroup": "bankofmontreal",
    "rbc": "royalbankofcanada", "rbccapitalmarkets": "royalbankofcanada",
    "td": "tdbank", "tdbankgroup": "tdbank", "tdsecurities": "tdbank", "torontodominionbank": "tdbank",
    "cibc": "canadianimperialbankofcommerce", "scotiabank": "bankofnovascotia",
    "aws": "amazon", "amazonwebservices": "amazon", "amazonwebservicesaws": "amazon",
    "meta": "metaplatforms", "google": "alphabet", "googledeepmind": "alphabet",
}
_TITLE_STOP = {
    "intern", "interns", "internship", "internships", "co", "op", "coop", "student", "students", "summer",
    "winter", "fall", "spring", "2026", "2027", "the", "and", "of", "for", "in", "a", "an", "team", "program",
    "jr", "junior", "months", "month", "4", "8", "12", "16", "to", "with", "at", "on", "stagiaire", "stage",
}


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def norm_company(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "", _COMPANY_SUFFIX.sub("", fold(name)))
    return COMPANY_ALIASES.get(s, s)


def norm_title(title: str) -> str:
    s = _TERM_NOISE.sub(" ", fold(title))
    return re.sub(r"[^a-z0-9+#]+", "", s)


def title_tokens(title: str) -> frozenset[str]:
    return frozenset(w for w in re.findall(r"[a-z0-9+#]+", fold(title)) if w not in _TITLE_STOP)


def similar_titles(a: frozenset[str], b: frozenset[str]) -> bool:
    """Near-identical titles: high Jaccard overlap, or one is the other plus <=2 qualifier words
    ("Junior SDE Intern" vs "Junior SDE Intern - Jr. Developer Program")."""
    if not a or not b:
        return False
    if len(a & b) / len(a | b) >= 0.8:
        return True
    small, large = sorted((a, b), key=len)
    return len(small) >= 3 and small <= large and len(large - small) <= 2


def job_city(job: Job) -> str:
    loc = (job.location or (job.locations[0] if job.locations else "")).split(";")[0]
    return re.sub(r"[^a-z]+", "", fold(loc.split(",")[0]).replace("remote", ""))


def fingerprint(job: Job) -> str:
    return f"{norm_company(job.company)}|{norm_title(job.job_title)}|{job_city(job)}"


def _host(canon_link: str) -> str:
    return canon_link.split("/")[2] if canon_link.count("/") >= 2 else ""


class FuzzyIndex:
    """Finds the same posting re-listed by a DIFFERENT source with a slightly different title.

    Two links on the same host that differ are treated as distinct requisitions (e.g. Capital One
    "Full Stack SWE Intern" vs "Full Stack SWE Intern - Team Sprout" on the same Workday site), so
    fuzzy matching only bridges different hosts / shortlinks / missing links.
    """

    def __init__(self) -> None:
        self._idx: dict[tuple[str, str], list[tuple[frozenset[str], str, str, str]]] = defaultdict(list)

    def add(self, company: str, city: str, title: str, origin: str, ext: str, link: str = "") -> None:
        self._idx[(norm_company(company), city)].append((title_tokens(title), origin, ext, canonical_url(link)))

    def add_job(self, job: Job) -> None:
        self.add(job.company, job_city(job), job.job_title, job.origin, job.external_id, job.job_link)

    def find(self, job: Job, alive: Callable[[str], bool] = lambda ext: True) -> str | None:
        toks = title_tokens(job.job_title)
        link = canonical_url(job.job_link)
        for other, origin, ext, other_link in self._idx.get((norm_company(job.company), job_city(job)), []):
            if origin == job.origin or not alive(ext) or not similar_titles(toks, other):
                continue
            if link and other_link and link != other_link and _host(link) == _host(other_link):
                continue
            return ext
        return None


@dataclass
class Expiration:
    external_id: str
    record: dict[str, Any]
    reason: str   # "closed" | "removed"


class StateStore:
    REBASELINE_RUNS = 3      # consecutive "collapsed" runs before a lower posting count is accepted
    REJECT_RETRY_DAYS = 7    # jobs the webhook rejected are retried after this long

    def __init__(self, path: str | Path, data: dict[str, Any] | None = None):
        self.path = Path(path)
        self.data = data or {}
        self.data.setdefault("version", STATE_VERSION)
        for key in ("jobs", "links", "fingerprints", "sources", "html_snapshots", "rejected"):
            self.data.setdefault(key, {})
        self.alive_this_run: set[str] = set()   # delivered ids re-seen this run under another id/source
        self.fuzzy = FuzzyIndex()
        for ext, rec in self.data["jobs"].items():
            if rec.get("city") is not None:
                self.fuzzy.add(rec.get("company", ""), rec["city"], rec.get("title", ""),
                               rec.get("origin", ""), ext, rec.get("link", ""))

    # ------------------------------------------------------------------ io
    @classmethod
    def load(cls, path: str | Path) -> "StateStore":
        p = Path(path)
        if not p.exists():
            log.info("no state at %s; starting fresh (initial run)", p)
            return cls(p)
        with p.open(encoding="utf-8") as fh:
            data = json.load(fh)
        if data == {}:      # manual reset
            log.info("empty state at %s; starting fresh", p)
            return cls(p)
        if data.get("version") != STATE_VERSION:
            raise ValueError(f"unsupported state version {data.get('version')} in {p}")
        return cls(p, data)

    def save(self) -> None:
        self.data["updated_at"] = _now()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".state-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, indent=1, sort_keys=True, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, self.path)

    @property
    def is_initial(self) -> bool:
        return not self.data["jobs"]

    @property
    def jobs(self) -> dict[str, dict[str, Any]]:
        return self.data["jobs"]

    @property
    def html_snapshots(self) -> dict[str, Any]:
        return self.data["html_snapshots"]

    # ------------------------------------------------------------------ dedupe
    def keys_for(self, job: Job) -> tuple[str, str, str]:
        if "page_change" in job.flags:      # each "[Careers page updated]" notice is unique by id only
            return job.external_id, "", ""
        return job.external_id, canonical_url(job.job_link), fingerprint(job)

    def _alive(self, ext: str) -> bool:
        rec = self.jobs.get(ext)
        return rec is not None and rec.get("status") != "expired"

    def known(self, job: Job) -> str | None:
        """Return the external_id of an already-delivered, still-active equivalent job, if any.

        Expired records never match: a posting that comes back (or a new req with the same title)
        is delivered again and its record re-activated.
        """
        ext, link, fp = self.keys_for(job)
        if self._alive(ext):
            return ext
        if ext in self.jobs or "page_change" in job.flags:
            return None
        if link and (hit := self.data["links"].get(link)) and self._alive(hit):
            return hit
        if fp and (hit := self.data["fingerprints"].get(fp)) and self._alive(hit):
            # Same source + same company/title/city: GitHub repos list one req several times, but an
            # ATS board's distinct ids are distinct reqs.
            if self.jobs[hit].get("origin") != job.origin or job.source == SOURCE_GITHUB:
                return hit
        return self.fuzzy.find(job, self._alive)

    def mark_alive(self, ext: str) -> None:
        """A delivered job was re-seen (active) under another id or source this run."""
        self.alive_this_run.add(ext)

    def is_rejected(self, job: Job) -> bool:
        rec = self.data["rejected"].get(job.external_id)
        if not rec:
            return False
        cutoff = (datetime.now(timezone.utc) - timedelta(days=self.REJECT_RETRY_DAYS)).isoformat()
        return rec.get("at", "") >= cutoff

    def mark_rejected(self, job: Job, error: str) -> None:
        self.data["rejected"][job.external_id] = {
            "at": _now(), "error": error[:300], "company": job.company, "title": job.job_title}

    def mark_delivered(self, jobs: Iterable[Job]) -> None:
        now = _now()
        for job in jobs:
            ext, link, fp = self.keys_for(job)
            prev = self.jobs.get(ext) or {}
            self.jobs[ext] = {
                "company": job.company,
                "title": job.job_title,
                "link": job.job_link,
                "source": job.source,
                "origin": job.origin,
                "city": job_city(job),
                "first_seen": prev.get("first_seen", now),
                "last_seen": now,
                "delivered_at": now,
                "status": "active",
                "missing_runs": 0,
                "track_expiry": "page_change" not in job.flags,
            }
            if prev.get("status") == "expired":
                self.jobs[ext]["reactivated_at"] = now
            self.data["rejected"].pop(ext, None)
            if "page_change" in job.flags:
                continue
            if link:
                self.data["links"][link] = ext
            self.data["fingerprints"][fp] = ext
            self.fuzzy.add_job(job)

    def mark_expired(self, ext_ids: Iterable[str]) -> None:
        now = _now()
        for ext in ext_ids:
            if rec := self.jobs.get(ext):
                rec["status"] = "expired"
                rec["expired_at"] = now

    # ------------------------------------------------------------------ expiration
    def _source_healthy(self, res: SourceResult, has_active: bool, min_ratio: float, now: str) -> bool:
        src = self.data["sources"].setdefault(res.key, {})
        if not res.ok:
            src["last_error"], src["last_error_at"] = res.error, now
            return False
        src["last_ok"] = now
        count = len(res.jobs)
        if not res.complete:
            log.warning("source %s: incomplete fetch; skipping expiration", res.key)
            return False
        has_baseline = "last_count" in src
        prev = int(src.get("last_count") or 0)
        collapsed = (prev >= 10 and count < prev * min_ratio) or (count == 0 and (prev > 0 or (has_active and not has_baseline)))
        if collapsed:
            low = int(src.get("low_runs", 0)) + 1
            if low >= self.REBASELINE_RUNS:
                log.warning("source %s: count %d persisted for %d runs (was %d); accepting new baseline",
                            res.key, count, low, prev)
                src["last_count"], src["low_runs"] = count, 0
            else:
                log.warning("source %s: count %d vs baseline %d looks like a fetch problem; skipping "
                            "expiration (%d/%d)", res.key, count, prev, low, self.REBASELINE_RUNS)
                src["low_runs"] = low
            return False
        src["last_count"], src["low_runs"] = count, 0
        return True

    def compute_expirations(
        self, results: list[SourceResult], *, missing_runs_threshold: int = 2, min_ratio: float = 0.5
    ) -> list[Expiration]:
        """Update last_seen / missing counters and return jobs that should be expired.

        Only healthy sources participate: fetched OK and completely, and the posting count did not
        collapse (below `min_ratio` of the baseline, or to zero). A sustained lower count becomes the
        new baseline after REBASELINE_RUNS runs. A job re-seen this run under another id/source
        (`mark_alive`) is never expired as "removed".
        """
        now = _now()
        by_origin: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for ext, rec in self.jobs.items():
            if rec.get("status") == "active" and rec.get("track_expiry", True):
                by_origin.setdefault(rec.get("origin", ""), []).append((ext, rec))

        out: list[Expiration] = []
        for res in results:
            active = by_origin.get(res.key, [])
            if not self._source_healthy(res, bool(active), min_ratio, now):
                continue
            present = res.by_id()
            for ext, rec in active:
                job = present.get(ext)
                if job is not None and not job.active:
                    out.append(Expiration(ext, rec, "closed"))
                elif (job is not None and job.active) or ext in self.alive_this_run:
                    rec["last_seen"] = now
                    rec["missing_runs"] = 0
                else:
                    rec["missing_runs"] = int(rec.get("missing_runs", 0)) + 1
                    if rec["missing_runs"] >= missing_runs_threshold:
                        out.append(Expiration(ext, rec, "removed"))
        return out

    def prune(self, keep_days: int = 180) -> int:
        """Forget expired jobs older than keep_days (their links/fingerprints too)."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).isoformat()
        stale = [e for e, r in self.jobs.items() if r.get("status") == "expired" and r.get("expired_at", "") < cutoff]
        for e in stale:
            del self.jobs[e]
        stale_set = set(stale)
        cutoff_rej = (datetime.now(timezone.utc) - timedelta(days=keep_days)).isoformat()
        self.data["rejected"] = {k: v for k, v in self.data["rejected"].items() if v.get("at", "") >= cutoff_rej}
        for table in ("links", "fingerprints"):
            self.data[table] = {k: v for k, v in self.data[table].items() if v not in stale_set}
        return len(stale)

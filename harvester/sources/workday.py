"""Workday CXS endpoints used by every `*.myworkdayjobs.com` career site.

Search:  POST https://{host}/wday/cxs/{tenant}/{site}/jobs   {"searchText", "limit"<=20, "offset", "appliedFacets"}
Detail:  GET  https://{host}/wday/cxs/{tenant}/{site}{externalPath}
"""

from __future__ import annotations

import threading
import time
from typing import Any

import httpx

from ..http import FetchError, get_json, post_json
from ..location import split_locations
from ..models import SOURCE_DIRECT, Job, SourceResult
from ..text import clean, html_to_text, parse_date
from .common import enrich_from_text, is_intern_fn

PAGE = 20  # Workday rejects larger page sizes
MIN_INTERVAL = 1.5  # seconds between Workday calls; tenants share rate-limited infrastructure

_lock = threading.Lock()
_last_call = [0.0]


def _polite(ctx, fn, *args, **kwargs):
    """Serialize and space out Workday requests across all tenants (one at a time). Raises
    immediately once any tenant has been rate-limited this run (circuit breaker)."""
    with _lock:
        if tripped := ctx.get("workday_rate_limited"):
            raise FetchError(f"skipped: Workday rate-limited earlier in this run ({tripped})")
        wait = MIN_INTERVAL - (time.monotonic() - _last_call[0])
        if wait > 0:
            time.sleep(wait)
        try:
            return fn(*args, **kwargs)
        except FetchError as exc:
            if "HTTP 429" in str(exc):
                ctx["workday_rate_limited"] = str(exc)[:80]
            raise
        finally:
            _last_call[0] = time.monotonic()


def _req_id(posting: dict[str, Any]) -> str:
    bullets = posting.get("bulletFields") or []
    if bullets:
        return clean(bullets[0])
    path = posting.get("externalPath", "")
    return path.rsplit("_", 1)[-1] if "_" in path else path


def fetch(client: httpx.Client, company: dict[str, Any], *, key: str, ctx: dict[str, Any]) -> SourceResult:
    if tripped := ctx.get("workday_rate_limited"):
        # Circuit breaker: Workday tenants share infrastructure; once it 429s us, back off for this run.
        raise FetchError(f"skipped: Workday rate-limited earlier in this run ({tripped})")
    return _fetch(client, company, key=key, ctx=ctx)


def _fetch(client: httpx.Client, company: dict[str, Any], *, key: str, ctx: dict[str, Any]) -> SourceResult:
    host, tenant, site = company["host"], company["tenant"], company["site"]
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    is_intern = is_intern_fn(ctx)
    terms = company.get("search_terms") or ["intern", "co-op", "student"]
    facets = company.get("facets") or {}
    max_pages = int(company.get("max_pages", 10))
    budget = int(company.get("max_details", 60))
    res = SourceResult(key=key, kind="watchlist")
    seen: dict[str, Job] = {}

    for term in terms:
        offset, total, capped = 0, None, True
        for _ in range(max_pages):
            data = _polite(ctx, post_json, client, f"{base}/jobs", {
                "appliedFacets": facets, "limit": PAGE, "offset": offset, "searchText": term},
                retries=2, backoff=5.0)
            if total is None:
                total = int(data.get("total") or 0)  # Workday only reports total on the first page
            postings = data.get("jobPostings") or []
            for p in postings:
                path = p.get("externalPath")
                if not path or path in seen:
                    continue
                title = clean(p.get("title"))
                job = Job(
                    source=SOURCE_DIRECT,
                    origin=key,
                    external_id=f"wd:{tenant}:{_req_id(p)}",
                    company=company["name"],
                    job_title=title,
                    job_link=f"https://{host}/{site}{path}",
                    locations=split_locations(p.get("locationsText")),
                    date_posted=parse_date(p.get("postedOn")),
                    employment_type=clean(p.get("timeType")),
                )
                seen[path] = job
                if is_intern(title, "") and budget > 0:
                    budget -= 1
                    _enrich_detail(client, base, path, job, res, ctx)
            offset += len(postings)
            if not postings or offset >= total:
                capped = False
                break
        if capped:
            res.complete = False
            res.warnings.append(f"search '{term}' capped at {max_pages} pages of {total}")
    res.jobs = list(seen.values())
    return res


def _enrich_detail(client: httpx.Client, base: str, path: str, job: Job, res: SourceResult,
                   ctx: dict[str, Any]) -> None:
    try:
        d = (_polite(ctx, get_json, client, f"{base}{path}", retries=2, backoff=5.0) or {}).get("jobPostingInfo") or {}
    except FetchError as exc:
        res.warnings.append(f"detail {path}: {exc}")
        return
    primary = split_locations(d.get("location"))
    country = clean((d.get("country") or {}).get("descriptor"))
    # `country` describes the PRIMARY location only; never stamp it onto additionalLocations.
    if country:
        primary = [l if country.lower() in l.lower() else f"{l}, {country}" for l in primary]
    locs = primary
    for extra in d.get("additionalLocations") or []:
        locs += split_locations(extra)
    if locs:
        job.locations = list(dict.fromkeys(locs))
    if start := parse_date(d.get("startDate")):
        job.date_posted = start
    job.job_link = clean(d.get("externalUrl")) or job.job_link
    job.employment_type = clean(d.get("timeType")) or job.employment_type
    if d.get("canApply") is False:
        job.active = False
    enrich_from_text(job, html_to_text(d.get("jobDescription")))

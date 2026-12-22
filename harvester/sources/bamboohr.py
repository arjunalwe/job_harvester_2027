"""BambooHR careers JSON (used by many small Canadian companies, e.g. SideFX, Amii).

List:   GET https://{token}.bamboohr.com/careers/list
Detail: GET https://{token}.bamboohr.com/careers/{id}/detail
Career pages embed these via JavaScript, so the HTML watcher can't see them — use this instead.
"""

from __future__ import annotations

from typing import Any

import httpx

from ..http import FetchError, get_json
from ..models import SOURCE_DIRECT, Job, SourceResult
from ..text import clean, html_to_text, parse_date
from .common import enrich_from_text, is_intern_fn

HEADERS = {"Accept": "application/json"}


def _location(loc: dict[str, Any], remote: Any) -> str:
    parts = [clean(loc.get(k)) for k in ("city", "state", "addressCountry") if clean(loc.get(k))]
    text = ", ".join(dict.fromkeys(parts))
    return f"Remote - {text}" if remote and text else ("Remote" if remote else text)


def fetch(client: httpx.Client, company: dict[str, Any], *, key: str, ctx: dict[str, Any]) -> SourceResult:
    token = company["token"]
    base = f"https://{token}.bamboohr.com/careers"
    is_intern = is_intern_fn(ctx)
    data = get_json(client, f"{base}/list", headers=HEADERS)
    res = SourceResult(key=key, kind="watchlist")
    for p in data.get("result") or []:
        title = clean(p.get("jobOpeningName")).strip("* ")
        etype = clean(p.get("employmentStatusLabel"))
        if "talent community" in etype.lower():
            continue
        dept = clean(p.get("departmentLabel")).removeprefix("Department:").strip()
        loc = _location(p.get("location") or {}, p.get("isRemote"))
        job = Job(
            source=SOURCE_DIRECT,
            origin=key,
            external_id=f"bamboo:{token}:{p['id']}",
            company=company["name"],
            job_title=title,
            job_link=f"{base}/{p['id']}",
            locations=[loc] if loc else [],
            department=dept,
            employment_type=etype,
        )
        if is_intern(title, etype):
            try:
                d = ((get_json(client, f"{base}/{p['id']}/detail", headers=HEADERS) or {})
                     .get("result") or {}).get("jobOpening") or {}
                if dloc := _location(d.get("location") or {}, d.get("isRemote")):
                    job.locations = [dloc]
                job.date_posted = parse_date(d.get("datePosted"))
                job.active = (d.get("jobOpeningStatus") or "Open") == "Open"
                enrich_from_text(job, html_to_text(d.get("description")))
            except FetchError as exc:
                res.warnings.append(f"detail {p['id']}: {exc}")
        res.jobs.append(job)
    return res

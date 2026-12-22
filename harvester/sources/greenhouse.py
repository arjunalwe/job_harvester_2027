"""Greenhouse Job Board API: https://developers.greenhouse.io/job-board.html"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from ..http import FetchError, get_json
from ..location import split_locations
from ..models import SOURCE_DIRECT, Job, SourceResult
from ..text import clean, html_to_text, parse_date
from .common import enrich_from_text, is_intern_fn

log = logging.getLogger(__name__)
API = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs"


def fetch(client: httpx.Client, company: dict[str, Any], *, key: str, ctx: dict[str, Any]) -> SourceResult:
    token = company["token"]
    is_intern = is_intern_fn(ctx)
    data = get_json(client, API.format(token=token))
    res = SourceResult(key=key, kind="watchlist")
    budget = int(company.get("max_details", 80))
    skipped = 0
    for j in data.get("jobs", []):
        title = clean(j.get("title"))
        job = Job(
            source=SOURCE_DIRECT,
            origin=key,
            external_id=f"gh:{token}:{j['id']}",
            company=company["name"],
            job_title=title,
            job_link=clean(j.get("absolute_url")),
            locations=split_locations((j.get("location") or {}).get("name")),
            date_posted=parse_date(j.get("first_published") or j.get("updated_at")),
        )
        if deadline := parse_date(j.get("application_deadline")):
            job.deadline = deadline.isoformat()
        # Only pull full descriptions for intern-looking titles (keeps API usage small).
        if is_intern(title, "") and budget <= 0:
            skipped += 1
        elif is_intern(title, ""):
            budget -= 1
            try:
                d = get_json(client, f"{API.format(token=token)}/{j['id']}")
                depts = [clean(x.get("name")) for x in d.get("departments") or [] if x.get("name")]
                job.department = ", ".join(depts)
                for o in d.get("offices") or []:
                    for loc in split_locations(o.get("location") or o.get("name")):
                        if loc not in job.locations:
                            job.locations.append(loc)
                if job.department:
                    job.meta_notes.append(f"Dept: {job.department}")
                enrich_from_text(job, html_to_text(d.get("content")))
            except FetchError as exc:
                res.warnings.append(f"detail {j['id']}: {exc}")
        res.jobs.append(job)
    if skipped:
        res.warnings.append(f"detail budget exhausted; {skipped} intern descriptions not checked")
    return res

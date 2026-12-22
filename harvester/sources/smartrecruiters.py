"""SmartRecruiters Posting API: https://developers.smartrecruiters.com/docs/posting-api"""

from __future__ import annotations

from typing import Any

import httpx

from ..http import FetchError, get_json
from ..models import SOURCE_DIRECT, Job, SourceResult
from ..text import clean, html_to_text, parse_date
from .common import enrich_from_text, is_intern_fn

API = "https://api.smartrecruiters.com/v1/companies/{token}/postings"
PAGE = 100


def fetch(client: httpx.Client, company: dict[str, Any], *, key: str, ctx: dict[str, Any]) -> SourceResult:
    token = company["token"]
    is_intern = is_intern_fn(ctx)
    max_pages = int(company.get("max_pages", 20))
    budget = int(company.get("max_details", 60))
    res = SourceResult(key=key, kind="watchlist")
    offset, total = 0, None
    for _ in range(max_pages):
        data = get_json(client, API.format(token=token), params={"limit": PAGE, "offset": offset})
        total = data.get("totalFound", 0) if total is None else total
        content = data.get("content") or []
        for p in content:
            loc = p.get("location") or {}
            full = clean(loc.get("fullLocation")) or ", ".join(
                x for x in (loc.get("city"), loc.get("region"), (loc.get("country") or "").upper()) if x)
            if loc.get("remote"):
                full = f"Remote - {full}" if full else "Remote"
            etype = " ".join(x for x in (
                clean((p.get("typeOfEmployment") or {}).get("label")),
                clean((p.get("experienceLevel") or {}).get("label"))) if x)
            title = clean(p.get("name"))
            job = Job(
                source=SOURCE_DIRECT,
                origin=key,
                external_id=f"sr:{token}:{p['id']}",
                company=company["name"],
                job_title=title,
                job_link=f"https://jobs.smartrecruiters.com/{token}/{p['id']}",
                locations=[full] if full else [],
                date_posted=parse_date(p.get("releasedDate")),
                department=clean((p.get("department") or {}).get("label")),
                employment_type=etype,
            )
            if (is_intern(title, etype) or "intern" in etype.lower()) and budget > 0:
                budget -= 1
                try:
                    d = get_json(client, f"{API.format(token=token)}/{p['id']}")
                    job.job_link = clean(d.get("postingUrl")) or job.job_link
                    sections = ((d.get("jobAd") or {}).get("sections") or {})
                    text = " ".join(html_to_text((s or {}).get("text")) for s in sections.values())
                    enrich_from_text(job, text)
                except FetchError as exc:
                    res.warnings.append(f"detail {p['id']}: {exc}")
            res.jobs.append(job)
        offset += len(content)
        if not content or offset >= total:
            break
    else:
        res.complete = False
        res.warnings.append(f"pagination capped at {max_pages} pages")
    if not total:
        res.warnings.append("0 postings (SmartRecruiters returns 200 for unknown ids; verify identifier)")
    return res

"""Ashby public job board API: https://developers.ashbyhq.com/docs/public-job-posting-api"""

from __future__ import annotations

from typing import Any

import httpx

from ..http import get_json
from ..models import SOURCE_DIRECT, Job, SourceResult
from ..text import clean, parse_date
from .common import enrich_from_text, interval_basis


def _locations(j: dict[str, Any]) -> list[str]:
    locs: list[str] = []
    addr = ((j.get("address") or {}).get("postalAddress") or {})
    full = ", ".join(x for x in (addr.get("addressLocality"), addr.get("addressRegion"), addr.get("addressCountry")) if x)
    primary = clean(j.get("location"))
    if full and (not primary or primary.lower() in full.lower()):
        primary = full
    elif full and addr.get("addressCountry") and addr["addressCountry"].lower() not in primary.lower():
        primary = f"{primary}, {addr['addressCountry']}"
    if primary:
        locs.append(f"Remote - {primary}" if j.get("isRemote") and "remote" not in primary.lower() else primary)
    for s in j.get("secondaryLocations") or []:
        sa = ((s.get("address") or {}).get("postalAddress") or {}) if isinstance(s, dict) else {}
        name = clean(s.get("location") if isinstance(s, dict) else s)
        if sa.get("addressCountry") and sa["addressCountry"].lower() not in name.lower():
            name = f"{name}, {sa['addressCountry']}"
        if name and name not in locs:
            locs.append(name)
    return locs


def _pay(job: Job, comp: dict[str, Any]) -> None:
    for c in comp.get("summaryComponents") or []:
        if c.get("compensationType") != "Salary" or not c.get("minValue"):
            continue
        basis = interval_basis(c.get("interval", ""))
        if not basis:
            continue
        lo, hi = float(c["minValue"]), float(c.get("maxValue") or c["minValue"])
        job.posted_pay = round((lo + hi) / 2, 2)
        job.pay_basis = f"{basis} {c.get('currencyCode') or 'USD'}"
        job.meta_notes.append(f"Pay range: {lo:g}-{hi:g} {c.get('currencyCode') or ''}".strip())
        return


def fetch(client: httpx.Client, company: dict[str, Any], *, key: str, ctx: dict[str, Any]) -> SourceResult:
    token = company["token"]
    data = get_json(client, f"https://api.ashbyhq.com/posting-api/job-board/{token}?includeCompensation=true")
    res = SourceResult(key=key, kind="watchlist")
    jobs = data.get("jobs", []) if isinstance(data, dict) else []
    if not jobs:
        res.warnings.append("0 postings (verify Ashby board name)")
    for j in jobs:
        job = Job(
            source=SOURCE_DIRECT,
            origin=key,
            external_id=f"ashby:{token}:{j['id']}",
            company=company["name"],
            job_title=clean(j.get("title")),
            job_link=clean(j.get("jobUrl") or j.get("applyUrl")),
            locations=_locations(j),
            date_posted=parse_date(j.get("publishedAt")),
            active=j.get("isListed", True) is not False,
            department=", ".join(x for x in (clean(j.get("department")), clean(j.get("team"))) if x),
            employment_type=clean(j.get("employmentType")),
        )
        if job.department:
            job.meta_notes.append(f"Dept: {job.department}")
        _pay(job, j.get("compensation") or {})
        enrich_from_text(job, clean(j.get("descriptionPlain")))
        res.jobs.append(job)
    return res

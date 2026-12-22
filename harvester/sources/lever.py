"""Lever Postings API: https://github.com/lever/postings-api"""

from __future__ import annotations

from typing import Any

import httpx

from ..http import get_json
from ..location import split_locations
from ..models import SOURCE_DIRECT, Job, SourceResult
from ..text import clean, html_to_text, parse_date
from .common import enrich_from_text, interval_basis

# Lever's `country` is ISO-3166 alpha-2; "CA" must not be read as California downstream.
_COUNTRIES = {"CA": "Canada", "US": "United States", "GB": "United Kingdom", "UK": "United Kingdom",
              "IE": "Ireland", "DE": "Germany", "FR": "France", "NL": "Netherlands", "IN": "India",
              "AU": "Australia", "SG": "Singapore", "JP": "Japan", "MX": "Mexico", "BR": "Brazil"}


def fetch(client: httpx.Client, company: dict[str, Any], *, key: str, ctx: dict[str, Any]) -> SourceResult:
    token = company["token"]
    host = "api.eu.lever.co" if company.get("region") == "eu" else "api.lever.co"
    data = get_json(client, f"https://{host}/v0/postings/{token}?mode=json")
    if isinstance(data, dict) and data.get("ok") is False:
        raise ValueError(f"lever: {data.get('error')}")
    res = SourceResult(key=key, kind="watchlist")
    for p in data:
        cats = p.get("categories") or {}
        locs = split_locations(cats.get("allLocations") or cats.get("location"))
        if p.get("workplaceType") == "remote" and p.get("country"):
            code = str(p["country"]).upper()
            locs.append(f"Remote - {_COUNTRIES.get(code, code)}")
        job = Job(
            source=SOURCE_DIRECT,
            origin=key,
            external_id=f"lever:{token}:{p['id']}",
            company=company["name"],
            job_title=clean(p.get("text")),
            job_link=clean(p.get("hostedUrl") or p.get("applyUrl")),
            locations=locs,
            date_posted=parse_date(p.get("createdAt")),
            department=", ".join(x for x in (clean(cats.get("department")), clean(cats.get("team"))) if x),
            employment_type=clean(cats.get("commitment")),
        )
        if job.department:
            job.meta_notes.append(f"Dept: {job.department}")
        sal = p.get("salaryRange") or {}
        basis = interval_basis(sal.get("interval", ""))
        if sal.get("min") and basis:
            hi = sal.get("max") or sal["min"]
            job.posted_pay = round((float(sal["min"]) + float(hi)) / 2, 2)
            job.pay_basis = f"{basis} {sal.get('currency') or 'USD'}"
            job.meta_notes.append(f"Pay range: {sal['min']:g}-{hi:g} {sal.get('currency', '')}".strip())
        lists = " ".join(f"{l.get('text', '')}: {html_to_text(l.get('content'))}" for l in p.get("lists") or [])
        text = " ".join(x for x in (p.get("descriptionPlain"), lists, p.get("additionalPlain")) if x)
        enrich_from_text(job, clean(text))
        res.jobs.append(job)
    return res

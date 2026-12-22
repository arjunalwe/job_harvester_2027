"""SimplifyJobs-style `listings.json` (also used by vanshb03 and other forks)."""

from __future__ import annotations

from typing import Any

import httpx

from ..http import get_json
from ..models import SOURCE_GITHUB, Job, SourceResult
from ..text import canonical_url, clean, parse_date, short_hash, strip_emoji


def _declared_terms(item: dict[str, Any], season_year: int) -> list[str]:
    terms = [clean(t) for t in item.get("terms") or [] if clean(t) and clean(t).upper() != "N/A"]
    season = clean(item.get("season") or "")
    if not terms and season and season.lower() != "null":
        # vanshb03 publishes a bare season. Summer in a "Summer 2027" repo is Summer 2027;
        # other seasons are ambiguous between 2026/2027 and are non-target either way.
        if "summer" in season.lower():
            terms.append(f"Summer {season_year}")
        else:
            terms.append(f"{season} ({season_year} cycle)")
    return terms


def parse_listings(data: list[dict[str, Any]], src: dict[str, Any]) -> list[Job]:
    prefix = src.get("id_prefix") or src["key"]
    repo = src.get("repo", "")
    season_year = int(src.get("season_year", 2027))
    jobs: list[Job] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        title = strip_emoji(item.get("title", ""))
        company = strip_emoji(item.get("company_name", ""))
        url = clean(item.get("url", ""))
        if not title or not company:
            continue
        raw_id = clean(item.get("id")) or short_hash(canonical_url(url) or f"{company}|{title}")
        active = bool(item.get("active", True)) and item.get("is_visible", True) is not False
        notes = [f"Repo: {repo}" if repo else f"Source: {src['key']}"]
        if item.get("category"):
            notes.append(f"Category: {clean(item['category'])}")
        if item.get("sponsorship") and item["sponsorship"] != "Other":
            notes.append(f"Sponsorship: {clean(item['sponsorship'])}")
        jobs.append(Job(
            source=SOURCE_GITHUB,
            origin=src["key"],
            external_id=f"{prefix}:{raw_id}",
            company=company,
            job_title=title,
            job_link=url,
            locations=[clean(l) for l in item.get("locations") or [] if clean(l)],
            date_posted=parse_date(item.get("date_posted")),
            active=active,
            declared_terms=_declared_terms(item, season_year),
            degrees=[clean(d) for d in item.get("degrees") or [] if clean(d)],
            sponsorship=clean(item.get("sponsorship", "")),
            category=clean(item.get("category", "")),
            meta_notes=notes,
        ))
    return jobs


def fetch(client: httpx.Client, src: dict[str, Any]) -> SourceResult:
    data = get_json(client, src["url"], timeout=90.0)
    if not isinstance(data, list):
        raise ValueError("listings.json is not a JSON array")
    jobs = parse_listings(data, src)
    return SourceResult(key=src["key"], kind="github", jobs=jobs)

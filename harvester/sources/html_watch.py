"""Career-page diff watcher for small companies without a supported ATS.

Each run extracts candidate job links from the page (anchor text / href matching the intern
signal, optionally restricted by `link_pattern`). New links become jobs; links that vanish are
expired by the normal state machinery. With `notify_on_change: true` a single "[Careers page
updated]" row is emitted whenever the (optionally `selector`-scoped) visible text changes and no
individual job link was found — useful for pages that list roles as plain text.

Note: this fetches server-rendered HTML only; JavaScript-rendered pages will look empty.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from ..http import get_text
from ..models import SOURCE_DIRECT, Job, SourceResult
from ..text import canonical_url, clean, fold, short_hash, utc_today
from .common import is_intern_fn


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def parse_page(html: str, company: dict[str, Any], key: str, is_intern) -> tuple[list[Job], str]:
    base = company["url"]
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    scope = soup.select_one(company["selector"]) if company.get("selector") else soup
    scope = scope or soup
    link_re = re.compile(company["link_pattern"], re.I) if company.get("link_pattern") else None
    title_re = re.compile(company["title_pattern"], re.I) if company.get("title_pattern") else None
    slug = _slug(company["name"])
    default_loc = company.get("default_location")
    jobs: dict[str, Job] = {}
    for a in scope.find_all("a", href=True):
        href = urljoin(base, a["href"].strip())
        if not href.startswith("http"):
            continue
        text = clean(a.get_text(" ")) or clean(a.get("title")) or clean(a.get("aria-label"))
        if not text or len(text) > 200:
            continue
        if link_re and not link_re.search(href):
            continue
        haystack = f"{text} {href.rsplit('/', 1)[-1].replace('-', ' ')}"
        matched = title_re.search(fold(haystack)) if title_re else is_intern(haystack, "")
        if not matched:
            continue
        canon = canonical_url(href)
        if canon in jobs:
            continue
        jobs[canon] = Job(
            source=SOURCE_DIRECT,
            origin=key,
            external_id=f"html:{slug}:{short_hash(canon)}",
            company=company["name"],
            job_title=text,
            job_link=href,
            locations=[default_loc] if default_loc else [],
            date_posted=utc_today(),          # first-seen date; pages rarely expose posting dates
            employment_type="intern" if title_re else "",
            meta_notes=["Career page watcher (date = first seen)"],
        )
    text_hash = short_hash(clean(scope.get_text(" ")), 16)
    return list(jobs.values()), text_hash


def fetch(client: httpx.Client, company: dict[str, Any], *, key: str, ctx: dict[str, Any]) -> SourceResult:
    html = get_text(client, company["url"])
    jobs, text_hash = parse_page(html, company, key, is_intern_fn(ctx))
    res = SourceResult(key=key, kind="watchlist", jobs=jobs)

    prev = (ctx.get("html_snapshots") or {}).get(key) or {}   # read-only here; see SourceResult.snapshot
    if company.get("notify_on_change") and not jobs and prev.get("hash") and prev["hash"] != text_hash:
        res.jobs.append(Job(
            source=SOURCE_DIRECT,
            origin=key,
            external_id=f"html:{_slug(company['name'])}:page:{text_hash}",
            company=company["name"],
            job_title=f"[Careers page updated] {company['name']}",
            job_link=f"{company['url']}#changed-{text_hash}",   # unique per change (sheet may key on link)
            locations=[company["default_location"]] if company.get("default_location") else [],
            date_posted=utc_today(),
            flags={"page_change"},
            meta_notes=["Page content changed since last run; review manually"],
        ))
    res.snapshot = {"hash": text_hash, "links": sorted(j.job_link for j in jobs), "checked": utc_today().isoformat()}
    return res

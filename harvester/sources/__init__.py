"""Source fetchers. Each returns a SourceResult containing ALL postings it saw (active or not,
filtered or not) so the pipeline can both filter new jobs and detect expirations."""

from __future__ import annotations

import logging
from typing import Any, Callable

import httpx

from ..models import SourceResult
from . import ashby, bamboohr, github_json, github_markdown, greenhouse, html_watch, lever, smartrecruiters, workday

log = logging.getLogger(__name__)

GITHUB_FETCHERS: dict[str, Callable[..., SourceResult]] = {
    "simplify_json": github_json.fetch,
    "markdown": github_markdown.fetch,
}

ATS_FETCHERS: dict[str, Callable[..., SourceResult]] = {
    "greenhouse": greenhouse.fetch,
    "lever": lever.fetch,
    "ashby": ashby.fetch,
    "smartrecruiters": smartrecruiters.fetch,
    "workday": workday.fetch,
    "bamboohr": bamboohr.fetch,
    "html": html_watch.fetch,
}


def watch_key(company: dict[str, Any]) -> str:
    return "watch:" + company["name"].lower().replace(" ", "-")


def run_github_source(client: httpx.Client, src: dict[str, Any]) -> SourceResult:
    try:
        return GITHUB_FETCHERS[src["type"]](client, src)
    except Exception as exc:  # one bad source must never sink the run
        log.warning("github source %s failed: %s", src["key"], exc)
        return SourceResult(key=src["key"], kind="github", ok=False, error=str(exc))


def run_watch_source(client: httpx.Client, company: dict[str, Any], ctx: dict[str, Any]) -> SourceResult:
    key = watch_key(company)
    try:
        res = ATS_FETCHERS[company["ats"]](client, company, key=key, ctx=ctx)
    except Exception as exc:
        log.warning("watchlist %s (%s) failed: %s", company["name"], company["ats"], exc)
        return SourceResult(key=key, kind="watchlist", ok=False, error=str(exc))
    for job in res.jobs:
        job.is_watchlist = True
        job.company_cfg = company
    return res

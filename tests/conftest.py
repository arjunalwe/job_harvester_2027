from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import pytest
import yaml

from harvester.filters import FilterPolicy
from harvester.models import SOURCE_DIRECT, SOURCE_GITHUB, Job

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 12, 21)


@pytest.fixture(scope="session")
def filters_cfg() -> dict:
    return yaml.safe_load((ROOT / "config" / "filters.yaml").read_text(encoding="utf-8"))


@pytest.fixture
def policy(filters_cfg) -> FilterPolicy:
    return FilterPolicy(filters_cfg, today=TODAY)


def make_job(title="Software Engineer Intern", company="Acme", locations=("Toronto, ON, Canada",),
             watch=False, posted=TODAY, **kw) -> Job:
    job = Job(
        source=SOURCE_DIRECT if watch else SOURCE_GITHUB,
        origin=kw.pop("origin", "watch:acme" if watch else "simplify_summer2027"),
        external_id=kw.pop("external_id", f"test:{company}:{title}:{locations}"),
        company=company,
        job_title=title,
        job_link=kw.pop("job_link", f"https://example.com/{abs(hash((company, title, locations)))}"),
        locations=list(locations),
        date_posted=posted,
        is_watchlist=watch,
        **kw,
    )
    return job


class FakeAppsScript:
    """Mimics an Apps Script Web App: POST -> 302 -> GET on googleusercontent returns JSON."""

    def __init__(self, fail_first: int = 0, fail_status: int = 503, reply: dict | None = None, html: bool = False):
        self.posts: list[dict] = []
        self.fail_first = fail_first
        self.fail_status = fail_status
        self.reply = reply
        self.html = html
        self.calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "script.google.com":
            assert request.method == "POST"
            self.calls += 1
            if self.calls <= self.fail_first:
                return httpx.Response(self.fail_status, text="busy")
            body = json.loads(request.content)
            self.posts.append(body)
            n = len(self.posts)
            return httpx.Response(302, headers={"Location": f"https://script.googleusercontent.com/macros/echo?n={n}"})
        assert request.url.host == "script.googleusercontent.com"
        assert request.method == "GET", "302 after POST must be followed with GET"
        if self.html:
            return httpx.Response(200, text="<html>Service invoked too many times</html>")
        body = self.posts[-1]
        reply = self.reply or {"ok": True, "action": body["action"], "received": len(body.get("jobs", []))}
        return httpx.Response(200, json=reply)


@pytest.fixture
def fake_script():
    return FakeAppsScript()


def webhook_for(fake: FakeAppsScript):
    from harvester.webhook import WebhookClient

    client = httpx.Client(transport=httpx.MockTransport(fake), follow_redirects=True, timeout=60.0)
    return WebhookClient("https://script.google.com/macros/s/abc/exec", "s3cret", client=client, sleep=lambda s: None)

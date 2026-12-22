import pytest

from harvester.webhook import WebhookClient, WebhookError

from .conftest import FakeAppsScript, webhook_for


def jobs(n):
    return [{"external_id": f"id{i}", "job_title": f"T{i}"} for i in range(n)]


def test_follows_302_and_chunks_by_50():
    fake = FakeAppsScript()
    wh = webhook_for(fake)
    seen = []
    report = wh.ingest(jobs(120), on_batch_ok=lambda s, e, r: seen.append((s, e, r["received"])))
    assert report.ok and report.sent == 120 and report.batches_ok == 3
    assert [len(p["jobs"]) for p in fake.posts] == [50, 50, 20]
    assert seen == [(0, 50, 50), (50, 100, 50), (100, 120, 20)]
    first = fake.posts[0]
    assert first["secret"] == "s3cret" and first["action"] == "ingest" and first["default_source"] == "GitHub_2027"


def test_retries_transient_errors():
    fake = FakeAppsScript(fail_first=2, fail_status=503)
    report = webhook_for(fake).ingest(jobs(3))
    assert report.ok and fake.calls == 3


def test_gives_up_after_three_retries():
    fake = FakeAppsScript(fail_first=10, fail_status=429)
    report = webhook_for(fake).ingest(jobs(3))
    assert not report.ok and report.failed == 3 and fake.calls == 4   # 1 try + 3 retries


def test_rejection_is_not_retried():
    fake = FakeAppsScript(reply={"ok": False, "error": "bad secret"})
    report = webhook_for(fake).ingest(jobs(2))
    assert not report.ok and "bad secret" in report.errors[0] and fake.calls == 1


def test_non_json_final_response_fails():
    fake = FakeAppsScript(html=True)
    report = webhook_for(fake).ingest(jobs(1))
    assert not report.ok and "non-JSON" in report.errors[0]


def test_continues_after_failed_batch():
    fake = FakeAppsScript(reply={"ok": False, "error": "nope"})
    report = webhook_for(fake).ingest(jobs(60))
    assert report.batches_failed == 2 and report.sent == 0


def test_requires_credentials():
    with pytest.raises(WebhookError):
        WebhookClient("", "")


class PickyScript(FakeAppsScript):
    """Rejects any batch containing a poisoned job (validation error), accepts the rest."""

    def __init__(self, bad_ids):
        super().__init__()
        self.bad = set(bad_ids)

    def __call__(self, request):
        import json as _json
        import httpx as _httpx
        if request.url.host == "script.googleusercontent.com":
            body = self.posts[-1]
            if any(j["external_id"] in self.bad for j in body["jobs"]):
                return _httpx.Response(200, json={"ok": False, "error": "invalid date_posted"})
        return super().__call__(request)


def test_bisect_isolates_bad_job():
    fake = PickyScript({"id7"})
    delivered = []
    report = webhook_for(fake).ingest(jobs(50), on_batch_ok=lambda s, e, r: delivered.extend(range(s, e)))
    assert report.ok and [i for i, _ in report.rejected] == [7]
    assert sorted(delivered) == [i for i in range(50) if i != 7]


def test_global_rejection_not_bisected():
    fake = FakeAppsScript(reply={"ok": False, "error": "unauthorized: bad secret"})
    report = webhook_for(fake).ingest(jobs(100))
    assert fake.calls == 2 and report.failed == 100 and not report.rejected


def test_breaker_after_exhausted_retries():
    fake = FakeAppsScript(fail_first=999, fail_status=503)
    report = webhook_for(fake).ingest(jobs(120))
    assert fake.calls == 4 and report.failed == 120 and report.batches_failed == 3


def test_other_5xx_retried_and_redirect_loop_handled():
    import httpx as _httpx
    fake = FakeAppsScript(fail_first=1, fail_status=520)
    assert webhook_for(fake).ingest(jobs(1)).ok and fake.calls == 2

    def loop(request):
        return _httpx.Response(302, headers={"Location": str(request.url)})
    client = _httpx.Client(transport=_httpx.MockTransport(loop), follow_redirects=True, max_redirects=3)
    wh = WebhookClient("https://script.google.com/x", "s", client=client, sleep=lambda s: None)
    report = wh.ingest(jobs(2))
    assert not report.ok and "TooManyRedirects" in report.errors[0]


def _expired(n, missing_link_at=()):
    return [{"external_id": f"gh:acme:{i}", "job_link": "" if i in missing_link_at else f"https://x/{i}"}
            for i in range(n)]


def test_expire_payload_matches_apps_script_contract():
    fake = FakeAppsScript()
    marked = []
    report = webhook_for(fake).expire(_expired(3), on_batch_ok=lambda s, e, r: marked.append((s, e)))
    assert report.ok and marked == [(0, 3)]
    (body,) = fake.posts
    assert body == {
        "secret": "s3cret",
        "action": "mark_expired",
        "urls": ["https://x/0", "https://x/1", "https://x/2"],
        "external_ids": ["gh:acme:0", "gh:acme:1", "gh:acme:2"],
    }


def test_expire_chunks_by_50_and_skips_blank_urls():
    fake = FakeAppsScript()
    report = webhook_for(fake).expire(_expired(120, missing_link_at={5}))
    assert report.ok and report.batches_ok == 3
    assert [len(p["external_ids"]) for p in fake.posts] == [50, 50, 20]
    assert [len(p["urls"]) for p in fake.posts] == [49, 50, 20]   # "" never sent as a URL
    assert all(p["action"] == "mark_expired" and "jobs" not in p for p in fake.posts)


def test_expire_action_override():
    fake = FakeAppsScript()
    webhook_for(fake).expire(_expired(1), action="expire_rows")
    assert fake.posts[0]["action"] == "expire_rows"


def test_cli_default_expire_action():
    from harvester.cli import build_parser
    assert build_parser().parse_args(["run"]).expire_action == "mark_expired"


def test_ingest_stats_summed_over_batches():
    fake = FakeAppsScript(reply={"ok": True, "inserted": 40, "skipped_duplicates": 9, "skipped_invalid": 1,
                                 "duplicate_breakdown": {"url": 4, "ext_id": 3, "exact": 2, "fuzzy": 0}})
    stats = webhook_for(fake).ingest(jobs(100)).ingest_stats
    assert (stats.inserted, stats.skipped_duplicates, stats.skipped_invalid) == (80, 18, 2)
    assert stats.duplicate_breakdown == {"url": 8, "ext_id": 6, "exact": 4, "fuzzy": 0}


def test_ingest_stats_tolerate_missing_or_malformed_fields():
    assert webhook_for(FakeAppsScript()).ingest(jobs(1)).ingest_stats is None
    fake = FakeAppsScript(reply={"ok": True, "inserted": 1, "skipped_invalid": None, "duplicate_breakdown": "n/a"})
    assert str(webhook_for(fake).ingest(jobs(1)).ingest_stats) == "1 inserted, 0 skipped_duplicates"

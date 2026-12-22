"""Client for the deployed Google Apps Script Web App.

Apps Script answers a POST with `302 Found` -> script.googleusercontent.com, where the JSON body is
served via GET. httpx (follow_redirects=True) re-issues that hop as GET, so we only need to verify
the FINAL response is JSON with `"ok": true`.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

import httpx

log = logging.getLogger(__name__)

BATCH_SIZE = 50
MAX_RETRIES = 3
DEFAULT_EXPIRE_ACTION = "mark_expired"
DUPLICATE_KINDS = ("url", "ext_id", "exact", "fuzzy")   # keys of the script's duplicate_breakdown
MAX_BISECT_CALLS = 24     # extra POSTs allowed per send() to isolate jobs the script rejects
# Rejections that are about the request as a whole, not one job: never bisect these.
_GLOBAL_REJECTION = re.compile(r"secret|auth|unauthori[sz]ed|forbidden|permission|action|quota|disabled", re.I)


class WebhookError(RuntimeError):
    pass


class WebhookRejected(WebhookError):
    """The script answered, deterministically, with ok != true (or a 4xx). Not retried."""


def _count(value: Any) -> int:
    """Counter from a script response; anything missing or malformed counts as 0."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


@dataclass
class IngestStats:
    """Row counts the Apps Script reported, summed over every accepted batch."""
    inserted: int = 0
    skipped_duplicates: int = 0
    skipped_invalid: int = 0
    duplicate_breakdown: dict[str, int] = field(default_factory=lambda: dict.fromkeys(DUPLICATE_KINDS, 0))

    def __str__(self) -> str:
        text = f"{self.inserted} inserted, {self.skipped_duplicates} skipped_duplicates"
        if any(self.duplicate_breakdown.values()):
            text += f" ({', '.join(f'{k}={v}' for k, v in self.duplicate_breakdown.items())})"
        if self.skipped_invalid:
            text += f", {self.skipped_invalid} skipped_invalid"
        return text


@dataclass
class DeliveryReport:
    action: str
    sent: int = 0
    failed: int = 0
    batches_ok: int = 0
    batches_failed: int = 0
    rejected: list[tuple[int, str]] = field(default_factory=list)   # (record index, error)
    responses: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Isolated per-job rejections are reported via `rejected` but don't fail the run."""
        return self.batches_failed == 0

    @property
    def ingest_stats(self) -> IngestStats | None:
        """None when no response carried stats (e.g. an older script deployment)."""
        reported = [r for r in self.responses if "inserted" in r or "skipped_duplicates" in r]
        if not reported:
            return None
        stats = IngestStats()
        for resp in reported:
            stats.inserted += _count(resp.get("inserted"))
            stats.skipped_duplicates += _count(resp.get("skipped_duplicates"))
            stats.skipped_invalid += _count(resp.get("skipped_invalid"))
            breakdown = resp.get("duplicate_breakdown")
            if isinstance(breakdown, dict):
                for kind in DUPLICATE_KINDS:
                    stats.duplicate_breakdown[kind] += _count(breakdown.get(kind))
        return stats


class WebhookClient:
    def __init__(
        self,
        url: str,
        secret: str,
        *,
        client: httpx.Client | None = None,
        batch_size: int = BATCH_SIZE,
        max_retries: int = MAX_RETRIES,
        backoff_base: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if not url or not secret:
            raise WebhookError("WEBHOOK_URL and WEBHOOK_SECRET must both be set")
        self.url = url
        self.secret = secret
        self.client = client or httpx.Client(follow_redirects=True, timeout=60.0)
        self.batch_size = batch_size
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.sleep = sleep

    def close(self) -> None:
        self.client.close()

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        """One logical POST (following Apps Script's 302 -> GET hop) with retries on transient errors.
        Raises WebhookRejected for deterministic rejections, WebhookError when retries run out."""
        last_err = ""
        for attempt in range(self.max_retries + 1):
            try:
                resp = self.client.post(self.url, json=payload)
            except (httpx.TransportError, httpx.DecodingError) as exc:
                last_err = f"{type(exc).__name__}: {exc}"
            except httpx.HTTPError as exc:      # e.g. TooManyRedirects: retrying won't help
                raise WebhookError(f"{type(exc).__name__}: {exc}") from exc
            else:
                if resp.status_code == 429 or resp.status_code >= 500:
                    last_err = f"HTTP {resp.status_code}"
                elif resp.status_code >= 400:
                    raise WebhookRejected(f"HTTP {resp.status_code}: {resp.text[:300]}")
                else:
                    try:
                        data = resp.json()
                    except ValueError:
                        # Apps Script quota / crash pages are HTML with status 200. A Google login
                        # page here means the deployment isn't "Anyone" access.
                        last_err = f"non-JSON response from {resp.url.host}: {resp.text[:200]!r}"
                    else:
                        if isinstance(data, dict) and data.get("ok") is True:
                            return data
                        err = data.get("error") if isinstance(data, dict) else data
                        raise WebhookRejected(f"webhook rejected request: {err!r}")
            if attempt < self.max_retries:
                delay = self.backoff_base * (2**attempt)
                log.warning("webhook attempt %d/%d failed (%s); retrying in %.0fs",
                            attempt + 1, self.max_retries + 1, last_err, delay)
                self.sleep(delay)
        raise WebhookError(f"webhook failed after {self.max_retries + 1} attempts: {last_err}")

    def send(
        self,
        action: str,
        records: Sequence[dict[str, Any]],
        *,
        extra: dict[str, Any] | None = None,
        encode: Callable[[list[dict[str, Any]]], dict[str, Any]] | None = None,
        on_batch_ok: Callable[[int, int, dict[str, Any]], None] | None = None,
    ) -> DeliveryReport:
        """POST records in batches of `batch_size`.

        `encode(batch)` turns a slice of records into the action-specific body fields
        (default `{"jobs": batch}`); `secret`, `action` and `extra` are always added.

        - `on_batch_ok(start, end, response)` fires for every accepted slice so callers can persist
          progress immediately (a later failure never re-sends or loses delivered jobs).
        - A batch the script rejects deterministically is bisected (bounded by MAX_BISECT_CALLS) to
          isolate the offending job(s); those land in `report.rejected` and the rest are delivered.
          If nothing in the batch is accepted, the rejection is treated as global (no isolation).
        - When retries are exhausted (endpoint down / timing out), the remaining batches are skipped
          and left for the next run instead of burning the workflow's time budget.
        """
        report = DeliveryReport(action=action)
        budget = [MAX_BISECT_CALLS]

        def post(start: int, end: int) -> dict[str, Any]:
            batch = list(records[start:end])
            body = encode(batch) if encode else {"jobs": batch}
            return self._post({"secret": self.secret, "action": action, **(extra or {}), **body})

        def accept(start: int, end: int, data: dict[str, Any]) -> None:
            report.sent += end - start
            report.responses.append({k: v for k, v in data.items() if k != "jobs"})
            log.info("%s %d-%d ok: %s", action, start, end,
                     {k: v for k, v in data.items() if k not in ("ok", "jobs")})
            if on_batch_ok:
                on_batch_ok(start, end, data)

        def bisect(start: int, end: int, err: str) -> tuple[int, list[tuple[int, str]]]:
            """Returns (accepted count, rejected (index, error))."""
            if end - start == 1:
                return 0, [(start, err)]
            if budget[0] < 2:
                return 0, [(i, err) for i in range(start, end)]
            mid = (start + end) // 2
            accepted, rejected = 0, []
            for a, b in ((start, mid), (mid, end)):
                budget[0] -= 1
                try:
                    data = post(a, b)
                except WebhookRejected as exc:
                    n, r = bisect(a, b, str(exc))
                    accepted, rejected = accepted + n, rejected + r
                else:
                    accept(a, b, data)
                    accepted += b - a
            return accepted, rejected

        starts = list(range(0, len(records), self.batch_size))
        for pos, start in enumerate(starts):
            end = min(start + self.batch_size, len(records))
            try:
                data = post(start, end)
            except WebhookRejected as exc:
                err = str(exc)
                if end - start > 1 and not _GLOBAL_REJECTION.search(err):
                    log.warning("%s batch %d-%d rejected (%s); bisecting to isolate bad job(s)",
                                action, start, end, err)
                    accepted, rejected = bisect(start, end, err)
                    unresolved = (end - start) - accepted
                    if accepted and len(rejected) == unresolved and len(rejected) <= max(1, (end - start) // 4):
                        report.batches_ok += 1
                        report.rejected += rejected
                        continue
                    report.failed += unresolved
                else:
                    report.failed += end - start
                report.batches_failed += 1
                report.errors.append(err)
                log.error("%s batch %d-%d rejected: %s", action, start, end, err)
                continue
            except WebhookError as exc:
                skipped = len(records) - start
                report.batches_failed += len(starts) - pos
                report.failed += skipped
                report.errors.append(str(exc))
                log.error("%s batch %d-%d failed: %s; skipping the remaining %d record(s) until next run",
                          action, start, end, exc, skipped - (end - start))
                break
            report.batches_ok += 1
            accept(start, end, data)
        return report

    def ingest(self, jobs: Sequence[dict[str, Any]], *, default_source: str = "GitHub_2027",
               on_batch_ok: Callable[[int, int, dict[str, Any]], None] | None = None) -> DeliveryReport:
        return self.send("ingest", jobs, extra={"default_source": default_source}, on_batch_ok=on_batch_ok)

    def expire(self, items: Sequence[dict[str, Any]], *, action: str = DEFAULT_EXPIRE_ACTION,
               on_batch_ok: Callable[[int, int, dict[str, Any]], None] | None = None) -> DeliveryReport:
        """Deployed Apps Script contract (50 jobs per POST):
        {"secret", "action": "mark_expired", "urls": [job_link, ...], "external_ids": [external_id, ...]}

        Empty links are left out of `urls` so a script matching on URL can never hit blank cells.
        """
        return self.send(action, items, encode=encode_expire, on_batch_ok=on_batch_ok)


def encode_expire(batch: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "urls": [r["job_link"] for r in batch if r.get("job_link")],
        "external_ids": [r["external_id"] for r in batch],
    }

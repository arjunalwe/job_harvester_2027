"""Run orchestration: fetch -> filter -> de-dupe against state -> deliver -> expire -> persist."""

from __future__ import annotations

import json
import logging
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import sources as src_mod
from .config import AppConfig, ConfigError, load_config
from .filters import KEPT, FilterPolicy
from .http import make_client
from .models import SOURCE_GITHUB, Job, SourceResult
from .state import FuzzyIndex, StateStore
from .webhook import DEFAULT_EXPIRE_ACTION, DeliveryReport, WebhookClient, WebhookError

log = logging.getLogger(__name__)

DUP_KNOWN = "duplicate_already_sent"
DUP_RUN = "duplicate_in_run"
REJECTED = "rejected_by_webhook"


@dataclass
class RunOptions:
    config_dir: str = "config"
    state_path: str = "state/seen.json"
    max_age_days: int | None = None
    dry_run: bool = False
    expire: bool = True
    expire_action: str = DEFAULT_EXPIRE_ACTION
    expire_after_missing_runs: int = 2
    bootstrap: bool = False
    only: set[str] = field(default_factory=lambda: {"github", "watchlist"})
    companies: list[str] | None = None
    out_path: str = "out/payload.json"
    report_path: str | None = None
    workers: int = 8


@dataclass
class RunSummary:
    fetched: dict[str, SourceResult] = field(default_factory=dict)
    reasons: dict[str, Counter] = field(default_factory=dict)
    new_jobs: list[Job] = field(default_factory=list)
    ingest: DeliveryReport | None = None
    expire: DeliveryReport | None = None
    expirations_pending: int = 0
    decisions: list[dict[str, Any]] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        if self.ingest and not self.ingest.ok:
            return 1
        if self.fetched and not any(r.ok for r in self.fetched.values()):
            return 1
        return 0


def make_policy(cfg: AppConfig, max_age_days: int | None) -> FilterPolicy:
    return FilterPolicy(cfg.filters, max_age_days=max_age_days)


def build_ctx(policy: FilterPolicy, state: StateStore) -> dict[str, Any]:
    def is_intern(title: str, etype: str = "") -> bool:
        probe = Job(source="", origin="", external_id="", company="", job_title=title, job_link="",
                    employment_type=etype)
        return policy.is_intern(probe)

    return {"is_intern": is_intern, "html_snapshots": state.html_snapshots}


def fetch_all(cfg: AppConfig, opts: RunOptions, ctx: dict[str, Any]) -> list[SourceResult]:
    companies = cfg.watchlist
    if opts.companies:
        wanted = {c.lower() for c in opts.companies}
        companies = [c for c in companies if c["name"].lower() in wanted]
        unknown = wanted - {c["name"].lower() for c in companies}
        if unknown:
            raise ConfigError(f"--company not found among enabled watchlist entries: {sorted(unknown)}")
    tasks: list[tuple[str, Any]] = []
    if "watchlist" in opts.only:
        tasks += [("watchlist", c) for c in companies]
    if "github" in opts.only and not opts.companies:
        tasks += [("github", s) for s in cfg.github_sources]

    with make_client() as client, ThreadPoolExecutor(max_workers=max(1, opts.workers)) as pool:
        futures = [
            pool.submit(src_mod.run_watch_source, client, item, ctx) if kind == "watchlist"
            else pool.submit(src_mod.run_github_source, client, item)
            for kind, item in tasks
        ]
        # Preserve task order: watchlist (richer data: pay, deadline) wins cross-source de-dupe.
        results = [f.result() for f in futures]
    for r in results:
        level = logging.INFO if r.ok else logging.WARNING
        log.log(level, "source %-38s ok=%s jobs=%d%s%s", r.key, r.ok, len(r.jobs),
                f" error={r.error}" if r.error else "", f" warnings={r.warnings}" if r.warnings else "")
    return results


def select_new(results: list[SourceResult], policy: FilterPolicy, state: StateStore,
               summary: RunSummary, keep_decisions: bool) -> list[Job]:
    new: list[Job] = []
    run_keys: set[str] = set()
    run_fuzzy = FuzzyIndex()
    for res in results:
        counts = summary.reasons.setdefault(res.key, Counter())
        for job in res.jobs:
            d = policy.evaluate(job)
            reason = d.reason
            if d.keep:
                ext, link, fp = state.keys_for(job)
                if hit := state.known(job):
                    reason = DUP_KNOWN
                    state.mark_alive(hit)      # keeps the delivered row alive under any alias
                elif state.is_rejected(job):
                    reason = REJECTED
                elif {k for k in (ext, link, fp) if k} & run_keys or run_fuzzy.find(job):
                    reason = DUP_RUN
                else:
                    run_keys.update(k for k in (ext, link, fp) if k)
                    run_fuzzy.add_job(job)
                    new.append(job)
            counts[reason] += 1
            if keep_decisions:
                summary.decisions.append({
                    "source": res.key, "reason": reason, "detail": d.detail, "company": job.company,
                    "title": job.job_title, "locations": job.locations, "link": job.job_link,
                    "date_posted": job.date_posted.isoformat() if job.date_posted else "",
                    "lane": job.lane,
                })
    new.sort(key=lambda j: (j.source == SOURCE_GITHUB, -(j.date_posted.toordinal() if j.date_posted else 0)))
    return new


def _webhook_from_env() -> WebhookClient:
    return WebhookClient(os.environ.get("WEBHOOK_URL", "").strip(), os.environ.get("WEBHOOK_SECRET", "").strip())


def run(opts: RunOptions, *, webhook: WebhookClient | None = None,
        prefetched: list[SourceResult] | None = None) -> RunSummary:
    cfg = load_config(opts.config_dir)
    policy = make_policy(cfg, opts.max_age_days)
    state = StateStore.load(opts.state_path)
    summary = RunSummary()
    log.info("run: max_age_days=%d dry_run=%s initial_state=%s sources=%s",
             policy.max_age_days, opts.dry_run, state.is_initial, sorted(opts.only))

    results = prefetched if prefetched is not None else fetch_all(cfg, opts, build_ctx(policy, state))
    summary.fetched = {r.key: r for r in results}
    new = select_new(results, policy, state, summary, keep_decisions=bool(opts.report_path))
    summary.new_jobs = new
    payloads = [j.payload() for j in new]
    log.info("net-new jobs after filtering + de-dupe: %d", len(new))

    can_deliver = not opts.dry_run and not opts.bootstrap
    if opts.bootstrap:
        state.mark_delivered(new)
        log.info("bootstrap: recorded %d jobs as already delivered (nothing sent)", len(new))
    # Redacted copy of what is (or, in a dry run, would be) sent; uploaded as a workflow artifact.
    _write_json(opts.out_path, {"action": "ingest", "default_source": SOURCE_GITHUB, "secret": "***",
                                "jobs": payloads})
    if opts.dry_run:
        log.info("dry run: wrote %d jobs to %s", len(payloads), opts.out_path)

    clients: list[WebhookClient] = []

    def get_client() -> WebhookClient:
        if not clients:
            clients.append(webhook or _webhook_from_env())
        return clients[0]

    try:
        if can_deliver and payloads:
            def on_ingest(start: int, end: int, _resp: dict[str, Any]) -> None:
                state.mark_delivered(new[start:end])
                state.save()     # persist per batch: a later failure never causes re-sends

            summary.ingest = get_client().ingest(payloads, default_source=SOURCE_GITHUB, on_batch_ok=on_ingest)
            for idx, err in summary.ingest.rejected:
                log.warning("webhook rejected job %s (%s): %s", new[idx].external_id, new[idx].job_title, err)
                state.mark_rejected(new[idx], err)

        # ---- expiration sync (only from healthy, complete sources; never in dry-run / bootstrap)
        # Only sources fetched in THIS run participate, so --only / --company runs are safe.
        exps = state.compute_expirations(results, missing_runs_threshold=opts.expire_after_missing_runs)
        summary.expirations_pending = len(exps)
        if exps:
            log.info("expiration candidates: %d (%s)", len(exps), Counter(e.reason for e in exps))
        if exps and opts.expire and can_deliver:
            # WebhookClient.expire encodes these as {"urls": [...], "external_ids": [...]}.
            items = [{"external_id": e.external_id, "job_link": e.record.get("link", "")} for e in exps]

            def on_expire(start: int, end: int, _resp: dict[str, Any]) -> None:
                state.mark_expired(e.external_id for e in exps[start:end])

            summary.expire = get_client().expire(items, action=opts.expire_action, on_batch_ok=on_expire)
            if not summary.expire.ok:
                log.warning("expire sync failed (will retry next run): %s", summary.expire.errors[:1])
    finally:
        if clients and webhook is None:
            clients[0].close()

    _commit_snapshots(results, state)
    if not opts.dry_run:
        pruned = state.prune()
        if pruned:
            log.info("pruned %d long-expired jobs from state", pruned)
        state.save()
    if opts.report_path:
        _write_json(opts.report_path, summary.decisions)
    _write_step_summary(summary, policy, opts)
    return summary


def _commit_snapshots(results: list[SourceResult], state: StateStore) -> None:
    """Advance HTML-watcher page snapshots, except where this run's "[Careers page updated]"
    notice was not delivered (so the change is detected again next run)."""
    for res in results:
        if res.snapshot is None:
            continue
        undelivered = [j for j in res.jobs if "page_change" in j.flags and j.external_id not in state.jobs]
        if not undelivered:
            state.html_snapshots[res.key] = res.snapshot


def _write_json(path: str, data: Any) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def format_ingest(report: DeliveryReport) -> str:
    """e.g. "136 sent -> 110 inserted, 26 skipped_duplicates (url=12, ext_id=8, exact=4, fuzzy=2)"."""
    text = f"{report.sent} sent"
    if stats := report.ingest_stats:
        text += f" -> {stats}"
    return text + f"; {report.batches_ok} batches ok, {report.failed} failed"


def format_summary(summary: RunSummary, policy: FilterPolicy, opts: RunOptions) -> str:
    lines = [f"## Job harvest — {len(summary.new_jobs)} net-new"
             f"{' (dry run)' if opts.dry_run else ''}{' (bootstrap)' if opts.bootstrap else ''}", "",
             f"max_age_days={policy.max_age_days} · include_us={policy.include_us}", ""]
    if summary.ingest:
        r = summary.ingest
        lines.append(f"**Ingest:** {format_ingest(r)}"
                     + (f" — `{r.errors[0][:200]}`" if r.errors else ""))
    if summary.expire:
        r = summary.expire
        lines.append(f"**Expire:** {r.sent} sent, {r.failed} failed"
                     + (f" — `{r.errors[0][:200]}`" if r.errors else ""))
    elif summary.expirations_pending:
        lines.append(f"**Expire:** {summary.expirations_pending} candidates (not sent)")
    lines += ["", "| Source | OK | Postings | New | Top drop reasons |", "|---|---|---|---|---|"]
    new_by_src = Counter(j.origin for j in summary.new_jobs)
    for key, res in summary.fetched.items():
        counts = summary.reasons.get(key, Counter())
        drops = ", ".join(f"{k} {v}" for k, v in counts.most_common() if k != KEPT)[:160]
        status = "✅" if res.ok else f"❌ {res.error[:80]}"
        if res.warnings:
            status += " ⚠️"
        lines.append(f"| {key} | {status} | {len(res.jobs)} | {new_by_src.get(key, 0)} | {drops} |")
    if summary.new_jobs:
        lines += ["", "### New postings", "", "| Company | Title | Location | Lane | Term | Posted |",
                  "|---|---|---|---|---|---|"]
        for j in summary.new_jobs[:100]:
            lines.append(f"| {j.company} | [{j.job_title}]({j.job_link}) | {j.location[:60]} | {j.lane} | "
                         f"{j.work_term} | {j.date_posted or ''} |")
    return "\n".join(lines) + "\n"


def _write_step_summary(summary: RunSummary, policy: FilterPolicy, opts: RunOptions) -> None:
    text = format_summary(summary, policy, opts)
    if summary.ingest:
        log.info("Ingest: %s", format_ingest(summary.ingest))
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        if summary.expire and not summary.expire.ok:
            print(f"::warning title=Expire sync failed::{summary.expire.errors[0][:300]}")
        for r in summary.fetched.values():
            if not r.ok:
                print(f"::warning title=Source failed: {r.key}::{r.error[:300]}")


__all__ = ["RunOptions", "RunSummary", "run", "fetch_all", "make_policy", "build_ctx", "WebhookError"]

"""Command line entry point.

    python -m harvester run [--max-age-days N] [--dry-run] [--no-expire] [--only github|watchlist]
    python -m harvester check-watchlist [--company NAME ...]
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections import Counter
from pathlib import Path

from .config import ConfigError, load_config
from .filters import KEPT
from .pipeline import RunOptions, build_ctx, fetch_all, make_policy, run
from .state import StateStore
from .webhook import DEFAULT_EXPIRE_ACTION, WebhookError


def _load_dotenv(path: str = ".env") -> None:
    """Minimal .env support for local runs (does not override real environment variables)."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config-dir", default="config")
    p.add_argument("--state", default="state/seen.json", help="state file (committed by the workflow)")
    p.add_argument("--max-age-days", type=int, default=None,
                   help="drop postings older than N days (default: filters.yaml max_age_days, 30)")
    p.add_argument("--company", action="append", help="limit to watchlist company NAME (repeatable)")
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("-v", "--verbose", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="harvester", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd")

    r = sub.add_parser("run", help="harvest, filter, deliver to the sheet, sync expirations")
    _common(r)
    r.add_argument("--dry-run", action="store_true", help="don't POST or write state; dump payload to --out")
    r.add_argument("--out", default="out/payload.json", help="dry-run payload file")
    r.add_argument("--report", default=None, help="write every filter decision to this JSON file")
    r.add_argument("--no-expire", action="store_true", help="skip the expiration sync")
    r.add_argument("--expire-action", default=DEFAULT_EXPIRE_ACTION,
                   help=f"Apps Script action name for expirations (default: {DEFAULT_EXPIRE_ACTION})")
    r.add_argument("--expire-after-missing-runs", type=int, default=2,
                   help="consecutive healthy runs a job must be missing before it's expired")
    r.add_argument("--only", choices=["github", "watchlist"], action="append",
                   help="restrict to one source family (repeatable)")
    r.add_argument("--bootstrap", action="store_true",
                   help="record all currently matching jobs as delivered WITHOUT sending (seed state)")

    c = sub.add_parser("check-watchlist", help="probe every watchlist board and show what would match")
    _common(c)
    return parser


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)


def cmd_run(args: argparse.Namespace) -> int:
    opts = RunOptions(
        config_dir=args.config_dir,
        state_path=args.state,
        max_age_days=args.max_age_days,
        dry_run=args.dry_run,
        expire=not args.no_expire,
        expire_action=args.expire_action,
        expire_after_missing_runs=args.expire_after_missing_runs,
        bootstrap=args.bootstrap,
        only=set(args.only) if args.only else {"github", "watchlist"},
        companies=args.company,
        out_path=args.out,
        report_path=args.report,
        workers=args.workers,
    )
    summary = run(opts)
    return summary.exit_code


def cmd_check_watchlist(args: argparse.Namespace) -> int:
    cfg = load_config(args.config_dir)
    policy = make_policy(cfg, args.max_age_days)
    state = StateStore(args.state)   # throwaway: never saved
    opts = RunOptions(config_dir=args.config_dir, only={"watchlist"}, companies=args.company, workers=args.workers)
    results = fetch_all(cfg, opts, build_ctx(policy, state))
    bad = 0
    print(f"\n{'company':<28}{'ok':<5}{'postings':>9}{'intern':>8}{'kept':>6}  notes")
    for res in results:
        counts = Counter(policy.evaluate(j).reason for j in res.jobs)
        intern = sum(1 for j in res.jobs if policy.is_intern(j))
        note = res.error or "; ".join(res.warnings)
        bad += not res.ok
        print(f"{res.key.removeprefix('watch:'):<28}{'yes' if res.ok else 'NO':<5}{len(res.jobs):>9}"
              f"{intern:>8}{counts.get(KEPT, 0):>6}  {note[:90]}")
        for j in res.jobs:
            if policy.evaluate(j).keep:
                print(f"{'':<6}+ {j.job_title[:70]} | {j.location[:40]} | {j.lane}")
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0].startswith("-"):
        argv = ["run", *argv]
    args = build_parser().parse_args(argv)
    _setup_logging(args.verbose)
    _load_dotenv()
    try:
        if args.cmd == "check-watchlist":
            return cmd_check_watchlist(args)
        return cmd_run(args)
    except ConfigError as exc:
        logging.error("config error: %s", exc)
        return 2
    except WebhookError as exc:
        logging.error("webhook error: %s", exc)
        return 1
    except Exception:  # noqa: BLE001 - last-resort: clean log line + non-zero exit for Actions
        logging.exception("unexpected error")
        return 1


if __name__ == "__main__":
    sys.exit(main())

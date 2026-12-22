from __future__ import annotations

from typing import Any, Callable

from ..location import Loc, classify
from ..models import Job
from ..text import extract_deadline, extract_pay

IsIntern = Callable[[str, str], bool]   # (title, employment_type) -> bool


def guess_currency(locations: list[str]) -> str:
    kinds = {k for _, k in classify(locations)}
    return "CAD" if kinds & {Loc.CANADA, Loc.REMOTE_CANADA} else "USD"


def enrich_from_text(job: Job, text: str) -> None:
    """Fill description, pay and deadline from free text when not already structured."""
    job.description = (text or "")[:20000]
    if job.posted_pay is None and text:
        if pay := extract_pay(text, default_currency=guess_currency(job.locations)):
            job.posted_pay, job.pay_basis = pay.amount, pay.basis
            job.meta_notes.append(f"Pay range: {pay.range_text}")
    if not job.deadline and text:
        deadline = extract_deadline(text)
        # A "deadline" before the posting date is some other date that matched (e.g. posted-on).
        if deadline and not (job.date_posted and deadline < job.date_posted.isoformat()):
            job.deadline = deadline


def is_intern_fn(ctx: dict[str, Any]) -> IsIntern:
    fn = ctx.get("is_intern")
    return fn if callable(fn) else (lambda title, etype="": True)


def interval_basis(interval: str) -> str:
    i = (interval or "").lower()
    if "hour" in i:
        return "Hourly"
    if "month" in i:
        return "Monthly"
    if "week" in i:
        return "Weekly"
    if "year" in i or "annual" in i or "salary" in i:
        return "Annual"
    return ""

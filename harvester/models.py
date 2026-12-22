from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

SOURCE_GITHUB = "GitHub_2027"
SOURCE_DIRECT = "Company_Direct"

NOTES_MAX = 450


@dataclass
class Job:
    """A normalized posting. Raw signals are filled by sources; derived fields by filters."""

    source: str                      # SOURCE_GITHUB | SOURCE_DIRECT (sheet value)
    origin: str                      # source key, e.g. "simplify_summer2027", "watch:tenstorrent"
    external_id: str
    company: str
    job_title: str
    job_link: str
    locations: list[str] = field(default_factory=list)
    date_posted: date | None = None
    deadline: str = ""
    posted_pay: float | None = None
    pay_basis: str = ""
    active: bool = True
    declared_terms: list[str] = field(default_factory=list)   # structured terms from the source
    degrees: list[str] = field(default_factory=list)          # structured degree requirements
    sponsorship: str = ""
    department: str = ""
    category: str = ""
    employment_type: str = ""
    description: str = ""            # plain text, may be truncated
    flags: set[str] = field(default_factory=set)              # closed / us_citizen / advanced_degree
    meta_notes: list[str] = field(default_factory=list)
    is_watchlist: bool = False
    company_cfg: dict[str, Any] = field(default_factory=dict)
    # Derived by FilterPolicy
    lane: str = ""
    work_term: str = ""
    term_length: str = ""
    location: str = ""

    def notes(self) -> str:
        parts = [f"Lane: {self.lane}"] if self.lane else []
        parts += [n for n in self.meta_notes if n]
        text = " | ".join(parts)
        return text if len(text) <= NOTES_MAX else text[: NOTES_MAX - 1] + "…"

    def payload(self) -> dict[str, Any]:
        """Exact shape expected by the Apps Script `ingest` action."""
        return {
            "source": self.source,
            "company": self.company,
            "job_title": self.job_title,
            "job_link": self.job_link,
            "work_term": self.work_term,
            "term_length": self.term_length,
            "location": self.location or "; ".join(self.locations),
            "date_posted": self.date_posted.isoformat() if self.date_posted else "",
            "deadline": self.deadline or "",
            "external_id": self.external_id,
            "posted_pay": round(self.posted_pay, 2) if self.posted_pay is not None else "",
            "pay_basis": self.pay_basis if self.posted_pay is not None else "",
            "notes": self.notes(),
        }


@dataclass
class SourceResult:
    key: str
    kind: str                        # "github" | "watchlist"
    jobs: list[Job] = field(default_factory=list)
    ok: bool = True
    complete: bool = True            # False if pagination was capped -> never expire from it
    error: str = ""
    warnings: list[str] = field(default_factory=list)
    # HTML watcher page snapshot; committed to state only after this run's notices are delivered.
    snapshot: dict[str, Any] | None = None

    def by_id(self) -> dict[str, Job]:
        return {j.external_id: j for j in self.jobs}

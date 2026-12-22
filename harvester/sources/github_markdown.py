"""Generic README table parser for internship repos.

Handles both GitHub pipe tables (`| Company | Role | ... |`) and inline HTML tables
(`<table><tr><td>...`), the `↳` "same company as above" convention, emoji flags
(🔒 closed, 🇺🇸 US citizenship, 🎓 advanced degree) and relative ages ("3d", "1mo").
"""

from __future__ import annotations

import re
from typing import Any

import httpx
from bs4 import BeautifulSoup, Tag

from ..http import get_text
from ..models import SOURCE_GITHUB, Job, SourceResult
from ..text import canonical_url, clean, extract_pay, fold, parse_date, short_hash, strip_emoji

HEADER_ALIASES = {
    "company": {"company", "company name", "employer", "organization"},
    "title": {"role", "position", "title", "job", "job title", "role title", "internship"},
    "location": {"location", "locations", "office", "city"},
    "link": {"application", "apply", "link", "posting", "application/link", "apply link", "url"},
    "date": {"date posted", "posted", "date", "age", "date added", "added", "posted on"},
    "salary": {"salary", "pay", "compensation", "wage"},
    "term": {"term", "terms", "season", "work term"},
    "deadline": {"deadline", "closes", "application deadline"},
}
_SKIP_LINK_HOSTS = ("simplify.jobs/p/", "simplify.jobs/c/", "img.shields.io", "imgur.com", "github.com/user-attachments")
_MD_IMG_LINK = re.compile(r"\[!\[[^\]]*\]\([^)]*\)\]\((https?://[^)\s]+)\)")   # [![badge](img)](url)
_MD_IMG = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)\)")
_BR = re.compile(r"<\s*/?\s*br\s*/?\s*>", re.I)
_CONTINUATION = {"↳", "⤷", "", "\"", "''", "same"}


def _map_headers(headers: list[str]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for idx, h in enumerate(headers):
        key = strip_emoji(re.sub(r"<[^>]+>|\*", "", h)).lower().strip(" :")
        for field, aliases in HEADER_ALIASES.items():
            if key in aliases and field not in mapping:
                mapping[field] = idx
    return mapping


class Cell:
    """A table cell with its visible text and hyperlinks."""

    def __init__(self, raw: str):
        self.raw = raw
        img_links = _MD_IMG_LINK.findall(raw)
        rest = _MD_IMG.sub("", _MD_IMG_LINK.sub(" ", raw))
        md_links = img_links + [u for _, u in _MD_LINK.findall(rest)]
        html_part = _MD_LINK.sub(lambda m: m.group(1), rest)
        soup = BeautifulSoup(html_part, "html.parser")
        for br in soup.find_all("br"):
            br.replace_with("; ")
        self.text = clean(soup.get_text(" "))
        self.links = md_links + [a["href"] for a in soup.find_all("a", href=True)]
        self.locations_text = self._locations(soup)

    def _locations(self, soup: BeautifulSoup) -> str:
        details = soup.find("details")
        if isinstance(details, Tag):
            summary = details.find("summary")
            if summary:
                summary.extract()
            return clean(details.get_text("; "))
        return self.text

    def job_link(self) -> str:
        for u in self.links:
            if not any(h in u for h in _SKIP_LINK_HOSTS):
                return u
        return self.links[0] if self.links else ""


def _split_row(line: str) -> list[str]:
    """Split a pipe-table row, honouring markdown-escaped pipes (`\\|`)."""
    body = line.strip()
    body = body[1:] if body.startswith("|") else body
    body = body[:-1] if body.endswith("|") and not body.endswith("\\|") else body
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", body)]


def _iter_pipe_tables(md: str):
    lines = md.splitlines()
    i = 0
    while i < len(lines) - 1:
        line, nxt = lines[i].strip(), lines[i + 1].strip()
        if line.startswith("|") and re.fullmatch(r"\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?", nxt):
            headers = _split_row(line)
            rows = []
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(_split_row(lines[i]))
                i += 1
            yield headers, rows
        else:
            i += 1


def _iter_html_tables(md: str):
    if "<table" not in md.lower():
        return
    soup = BeautifulSoup(md, "html.parser")
    for table in soup.find_all("table"):
        header_row = table.find("tr")
        if not header_row:
            continue
        headers = [clean(th.get_text(" ")) for th in header_row.find_all(["th", "td"])]
        rows = []
        for tr in table.find_all("tr")[1:]:
            cells = tr.find_all("td")
            if cells:
                rows.append([c.decode_contents() for c in cells])
        yield headers, rows


def parse_readme(md: str, src: dict[str, Any]) -> list[Job]:
    prefix = src.get("id_prefix") or src["key"]
    repo = src.get("repo", "")
    jobs: list[Job] = []
    seen_ids: set[str] = set()
    md = _BR.sub("<br/>", md)   # "</br>" (invalid but common) would otherwise be dropped by the parser
    for headers, rows in [*_iter_pipe_tables(md), *_iter_html_tables(md)]:
        col = _map_headers(headers)
        if "company" not in col or "title" not in col:
            continue
        last_company = ""
        for row in rows:
            if len(row) < len(headers) - 1:
                continue

            def cell(field: str) -> Cell | None:
                idx = col.get(field)
                return Cell(row[idx]) if idx is not None and idx < len(row) else None

            c_company, c_title = cell("company"), cell("title")
            c_loc, c_link, c_date = cell("location"), cell("link"), cell("date")
            c_salary, c_term, c_deadline = cell("salary"), cell("term"), cell("deadline")
            company = strip_emoji(c_company.text if c_company else "")
            if company in _CONTINUATION or company.startswith("↳"):
                company = last_company
            else:
                last_company = company
            title = strip_emoji(c_title.text if c_title else "")
            if not company or not title:
                continue

            whole_row = " ".join(row)
            flags: set[str] = set()
            link = (c_link.job_link() if c_link else "") or (c_title.job_link() if c_title else "")
            link_text = c_link.text.lower() if c_link else ""
            if "🔒" in whole_row or "closed" in link_text or (c_link is not None and not link):
                flags.add("closed")
            if "🇺🇸" in whole_row:
                flags.add("us_citizen")
            if "🎓" in whole_row:
                flags.add("advanced_degree")

            loc_text = c_loc.locations_text if c_loc else ""
            locations = [l for l in (clean(x) for x in re.split(r";|</?br\s*/?>", loc_text)) if l]
            # Link-independent identity: when a row closes, the apply link is replaced by 🔒, and
            # the id must stay the same so the closure is detected (not seen as a new row).
            base = f"{fold(company)}|{fold(title)}|{fold(loc_text)}"
            ext_id = f"{prefix}:{short_hash(base)}"
            if ext_id in seen_ids:
                # Same company/title/location listed twice with different links = distinct rows.
                ext_id = f"{prefix}:{short_hash(base + '|' + canonical_url(link))}"
                if ext_id in seen_ids:
                    continue
            seen_ids.add(ext_id)

            job = Job(
                source=SOURCE_GITHUB,
                origin=src["key"],
                external_id=ext_id,
                company=company,
                job_title=title,
                job_link=link,
                locations=locations,
                date_posted=parse_date(c_date.text) if c_date else None,
                active="closed" not in flags,
                flags=flags,
                declared_terms=[c_term.text] if c_term and c_term.text else [],
                meta_notes=[f"Repo: {repo}" if repo else f"Source: {src['key']}"],
            )
            if c_deadline and (d := parse_date(c_deadline.text)):
                job.deadline = d.isoformat()
            if c_salary and c_salary.text:
                is_ca = any(re.search(r"\b(ON|BC|QC|AB|Canada)\b", l) for l in locations)
                if pay := extract_pay(c_salary.text, default_currency="CAD" if is_ca else "USD"):
                    job.posted_pay, job.pay_basis = pay.amount, pay.basis
                elif m := re.search(r"\$?\s*(\d+(?:\.\d+)?)\s*/\s*h", c_salary.text, re.I):
                    job.posted_pay = float(m[1])
                    job.pay_basis = f"Hourly {'CAD' if is_ca else 'USD'}"
            jobs.append(job)
    return jobs


def fetch(client: httpx.Client, src: dict[str, Any]) -> SourceResult:
    md = get_text(client, src["url"], timeout=60.0)
    jobs = parse_readme(md, src)
    res = SourceResult(key=src["key"], kind="github", jobs=jobs)
    if not jobs:
        res.warnings.append("no table rows parsed (README format changed?)")
        res.complete = False
    return res

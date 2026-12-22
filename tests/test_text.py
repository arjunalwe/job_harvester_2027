from datetime import date

import pytest

from harvester.text import (
    canonical_url, detect_term_length, detect_terms, extract_deadline, extract_pay, parse_date,
)

TODAY = date(2026, 12, 21)


@pytest.mark.parametrize("value,expected", [
    (1797895740, date(2026, 12, 21)),
    (1797895740000, date(2026, 12, 21)),
    ("2026-12-11T11:08:33-05:00", date(2026, 12, 11)),
    ("Dec 18, 2026", date(2026, 12, 18)),
    ("Dec 18", date(2026, 12, 18)),
    ("Jan 3", date(2026, 1, 3)),          # no year + future -> previous year
    ("0d", TODAY),
    ("3d", date(2026, 12, 18)),
    ("2w", date(2026, 12, 7)),
    ("1mo", date(2026, 11, 21)),
    ("Posted Today", TODAY),
    ("Posted Yesterday", date(2026, 12, 20)),
    ("Posted 5 Days Ago", date(2026, 12, 16)),
    ("Posted 30+ Days Ago", date(2026, 11, 20)),
    ("", None),
    (None, None),
    ("garbage", None),
])
def test_parse_date(value, expected):
    assert parse_date(value, TODAY) == expected


@pytest.mark.parametrize("text,expected", [
    ("Software Engineer Intern - Summer 2027", ["Summer 2027"]),
    ("Developer Intern (Winter 2027)", ["Winter 2027"]),
    ("2027 Summer Analyst", ["Summer 2027"]),
    ("Fall 2026 / Winter 2027 Co-op", ["Fall 2026", "Winter 2027"]),
    ("Stagiaire en développement logiciel - Été 2027", ["Summer 2027"]),
    ("Stage - Hiver 2027", ["Winter 2027"]),
    ("Co-op starting May 2027", ["Summer 2027"]),
    ("Software Engineer Intern", []),
    ("Spring/Summer 2027 Intern", ["Spring 2027", "Summer 2027"]),
    ("Software Intern - Summer/Fall 2027", ["Summer 2027", "Fall 2027"]),
    ("Summer & Fall 2027 Co-op", ["Summer 2027", "Fall 2027"]),
])
def test_detect_terms(text, expected):
    assert detect_terms(text) == expected


def test_detect_terms_description_needs_start_context():
    desc = "Apply by January 2027. This internship starts in May 2027."
    assert detect_terms(desc, description=True) == ["Summer 2027"]
    grad = "Students with an expected graduation of Spring 2028 are welcome. Our Summer 2025 cohort loved it."
    assert detect_terms(grad, description=True) == []
    assert detect_terms("This is a Winter 2027 co-op term.", description=True) == ["Winter 2027"]


@pytest.mark.parametrize("text,expected", [
    ("a 4, 8 or 12-month co-op", "4/8/12 months"),
    ("16-month PEY internship", "16 months"),
    ("eight month term", "8 months"),
    ("16-week work term: May to August", "4 months"),
    ("12-16 months", "12/16 months"),
    ("4–8 month co-op", "4/8 months"),
    ("no length here", ""),
])
def test_term_length(text, expected):
    assert detect_term_length(text) == expected


def test_pay_prefers_location_currency():
    text = ("The US hourly range for this role is: $40-$52 USD and the Canada hourly range for this role "
            "is: $41-$53 CAD in addition to perks.")
    pay = extract_pay(text, default_currency="CAD")
    assert pay and pay.basis == "Hourly CAD" and pay.amount == 47.0
    assert extract_pay(text, default_currency="USD").basis == "Hourly USD"


@pytest.mark.parametrize("text,amount,basis", [
    ("$45/hr", 45.0, "Hourly USD"),
    ("Pay: CA$30 - CA$40 per hour", 35.0, "Hourly CAD"),
    ("Salary Range: $66,084 - $91,084 CAD", 78584.0, "Annual CAD"),
    ("CA$175K – CA$210K • Offers Equity", 192500.0, "Annual CAD"),
    ("$7,500/month", 7500.0, "Monthly USD"),
    ("$25/hr - $30/hr", 27.5, "Hourly USD"),
])
def test_extract_pay(text, amount, basis):
    pay = extract_pay(text)
    assert pay is not None and pay.amount == amount and pay.basis == basis


@pytest.mark.parametrize("text", ["We raised $40 million", "Lunch stipend $15", "$5 billion valuation", ""])
def test_extract_pay_rejects_noise(text):
    assert extract_pay(text) is None


def test_pay_us_context_is_case_sensitive():
    text = "Join us! Toronto-based. Pay: $30 - $40 per hour for North American interns."
    assert extract_pay(text, default_currency="CAD").basis == "Hourly CAD"


def test_extract_deadline():
    assert extract_deadline("Application deadline: January 15, 2027. Apply soon.") == "2027-01-15"
    assert extract_deadline("Applications close 2027-02-01") == "2027-02-01"
    assert extract_deadline("no deadline mentioned") == ""
    assert extract_deadline("Deadline: rolling; posted December 1, 2026") == ""


def test_canonical_url():
    a = canonical_url("https://boards.greenhouse.io/acme/jobs/123?gh_src=abc&utm_source=Simplify")
    b = canonical_url("https://job-boards.greenhouse.io/acme/jobs/123/")
    assert a == b
    assert canonical_url("https://jobs.lever.co/x/abc/apply") == canonical_url("https://jobs.lever.co/x/abc")
    assert canonical_url("https://nvidia.wd5.myworkdayjobs.com/en-US/Site/job/X_JR1") == \
        canonical_url("https://nvidia.wd5.myworkdayjobs.com/Site/job/X_JR1")
    # meaningful query params survive
    assert "jobid=575730" in canonical_url("https://workforcenow.adp.com/x?cid=1&jobId=575730&ref=foo")

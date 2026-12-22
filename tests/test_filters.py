from datetime import timedelta

import pytest

from harvester import filters as F
from harvester.filters import FilterPolicy

from .conftest import TODAY, make_job


def reason(policy, job):
    return policy.evaluate(job).reason


def test_keeps_core_lanes(policy):
    for title, lane in [
        ("C++ Simulation Intern", "Robotics_CPP"),
        ("Robotics Software Co-op", "Robotics_CPP"),
        ("Embedded Firmware Intern", "Robotics_CPP"),
        ("Computer Vision Intern", "ML_CV"),
        ("Machine Learning Engineer Intern", "ML_CV"),
        ("Backend Software Engineer Intern", "Backend_Data"),
        ("Data Engineering Co-op (ETL / dbt)", "Backend_Data"),
        ("SDET Intern", "Backend_Data"),
        ("IT Co-op", "Backend_Data"),
    ]:
        job = make_job(title)
        assert policy.evaluate(job).keep, title
        assert job.lane == lane, (title, job.lane)


def test_closed(policy):
    assert reason(policy, make_job(active=False)) == F.CLOSED
    assert reason(policy, make_job(flags={"closed"})) == F.CLOSED
    assert reason(policy, make_job("🔒 Software Intern")) == F.CLOSED
    assert policy.evaluate(make_job("Closed-Loop Controls Intern")).keep  # word "closed" alone is fine


def test_us_citizenship(policy):
    assert reason(policy, make_job(sponsorship="U.S. Citizenship is Required")) == F.US_CITIZEN
    assert reason(policy, make_job(flags={"us_citizen"})) == F.US_CITIZEN
    assert reason(policy, make_job(description="Must be a U.S. citizen due to ITAR.")) == F.US_CITIZEN


def test_clearance_only_dropped_for_us_roles(policy):
    desc = "Candidates must be able to obtain Secret clearance."
    assert policy.evaluate(make_job(description=desc)).keep                       # Canadian role
    us = make_job(description=desc, locations=("Denver, CO",), company_cfg={"allow_us": True}, watch=True)
    assert reason(policy, us) == F.US_CITIZEN


def test_advanced_degree(policy):
    assert reason(policy, make_job("PhD Machine Learning Intern")) == F.ADV_DEGREE
    assert reason(policy, make_job("MBA Intern")) == F.ADV_DEGREE
    assert reason(policy, make_job("Master's ML Engineer, Intern")) == F.ADV_DEGREE
    assert reason(policy, make_job(flags={"advanced_degree"})) == F.ADV_DEGREE
    assert reason(policy, make_job(degrees=["Master's", "PhD"])) == F.ADV_DEGREE
    assert policy.evaluate(make_job(degrees=["Bachelor's", "Master's"])).keep
    assert policy.evaluate(make_job("Undergraduate Software Intern")).keep


def test_non_technical_with_rescue(policy):
    assert reason(policy, make_job("Marketing Intern", watch=True)) == F.NON_TECH
    assert reason(policy, make_job("Accounting Co-op", watch=True)) == F.NON_TECH
    assert reason(policy, make_job("Mechanical Engineering Intern", watch=True)) == F.NON_TECH
    assert reason(policy, make_job("Product Design Intern", watch=True)) == F.NON_TECH
    assert reason(policy, make_job("Intern", department="Finance", watch=True)) == F.NON_TECH
    # rescued by technical title words
    assert policy.evaluate(make_job("Quantitative Developer Intern - Finance")).keep
    assert policy.evaluate(make_job("Mechanical Engineering Intern - Robotics")).keep
    assert policy.evaluate(make_job("Software Engineer Intern", department="Finance Platform")).keep


def test_lane_required_for_github_only(policy):
    assert reason(policy, make_job("Business Analyst Intern")) == F.NO_LANE
    job = make_job("Business Analyst Intern", watch=True)
    assert policy.evaluate(job).keep and job.lane == "Watchlist"


def test_category_fallback(policy):
    assert policy.evaluate(make_job("Engineer Intern - GPU Performance", category="Software")).keep
    assert reason(policy, make_job("Associate Analyst Intern", category="AI/ML/Data")) == F.NO_LANE
    assert policy.evaluate(make_job("Engineer Intern - Research", category="AI/ML/Data")).keep


def test_watchlist_needs_intern_signal(policy):
    assert reason(policy, make_job("Senior Software Engineer", watch=True)) == F.NOT_INTERN
    for t in ["Software Co-op", "Student Developer", "Summer 2027 - Robotics", "University Grad Program Intern",
              "PEY Software", "Stagiaire en développement"]:
        assert policy.evaluate(make_job(t, watch=True)).keep, t
    assert policy.evaluate(make_job("Software Engineer", watch=True, employment_type="Intern")).keep


def test_terms(policy):
    job = make_job("Software Intern - Summer 2027")
    assert policy.evaluate(job).keep and job.work_term == "Summer 2027"
    assert reason(policy, make_job("Software Intern (Winter 2027)")) == F.WRONG_TERM
    assert reason(policy, make_job("Software Intern", declared_terms=["Fall 2026"])) == F.WRONG_TERM
    assert reason(policy, make_job("2026 Software Intern")) == F.WRONG_TERM
    job = make_job("Software Intern", declared_terms=["Winter 2027", "Summer 2027"])
    assert policy.evaluate(job).keep and job.work_term == "Summer 2027"
    job = make_job("Software Intern")                       # unspecified + recent -> keep
    assert policy.evaluate(job).keep and job.work_term == ""
    job = make_job("Software Co-op", description="This 4 or 8-month co-op starts May 2027.")
    assert policy.evaluate(job).keep and job.work_term == "Summer 2027" and job.term_length == "4/8 months"


def test_staleness(policy, filters_cfg):
    assert reason(policy, make_job(posted=TODAY - timedelta(days=31))) == F.STALE
    assert policy.evaluate(make_job(posted=TODAY - timedelta(days=29))).keep
    assert policy.evaluate(make_job(posted=None)).keep
    # watchlist boards get their own (longer) window
    assert policy.evaluate(make_job(watch=True, posted=TODAY - timedelta(days=100))).keep
    strict = FilterPolicy(filters_cfg, max_age_days=7, today=TODAY)
    assert reason(strict, make_job(posted=TODAY - timedelta(days=8))) == F.STALE


def test_location_policy(policy, filters_cfg):
    assert reason(policy, make_job(locations=("San Francisco, CA",))) == F.LOCATION
    assert reason(policy, make_job(locations=("Remote in USA",))) == F.LOCATION
    assert reason(policy, make_job(locations=("Remote",))) == F.LOCATION
    assert reason(policy, make_job(locations=("London, UK",))) == F.LOCATION
    job = make_job(locations=("Austin, TX", "Toronto, ON"))
    assert policy.evaluate(job).keep and job.location == "Toronto, ON"
    assert policy.evaluate(make_job(locations=("Remote - North America",))).keep
    assert policy.evaluate(make_job(locations=("Waterloo, ON",))).keep
    # include_us globally
    us_cfg = {**filters_cfg, "location": {**filters_cfg["location"], "include_us": True}}
    assert FilterPolicy(us_cfg, today=TODAY).evaluate(make_job(locations=("Seattle, WA",))).keep
    # per-company overrides
    assert policy.evaluate(make_job(watch=True, locations=("Seattle, WA",), company_cfg={"allow_us": True})).keep
    assert policy.evaluate(make_job(watch=True, locations=("Remote",), company_cfg={"home_country": "CA"})).keep
    # unknown kept for watchlist only when nothing contradicts it
    assert policy.evaluate(make_job(watch=True, locations=())).keep
    assert reason(policy, make_job(watch=True, locations=("London", "London, England, United Kingdom"))) == F.LOCATION


def test_review_regressions(policy):
    # description terms only drop with internship context, never graduation/cohort wording
    job = make_job("Robotics Co-op", watch=True,
                   description="Open to students with expected graduation in Spring 2028. Join our Summer 2025 alumni.")
    assert policy.evaluate(job).keep
    assert reason(policy, make_job("Robotics Co-op", watch=True,
                                   description="This is a Winter 2027 co-op term.")) == F.WRONG_TERM
    # season lists
    job = make_job("Software Intern - Summer/Fall 2027")
    assert policy.evaluate(job).keep and job.work_term == "Summer 2027"
    # raw markdown Term cells are normalized
    assert policy.evaluate(make_job(declared_terms=["Summer"])).keep
    assert policy.evaluate(make_job(declared_terms=["Rolling"])).keep
    assert reason(policy, make_job(declared_terms=["Winter"])) == F.WRONG_TERM
    # inclusive / negated citizenship wording
    assert policy.evaluate(make_job(description="Applicants must be a Canadian or US citizen.")).keep
    assert policy.evaluate(make_job(description="Non-US citizens are welcome to apply.")).keep
    # ITAR on a Canadian role: kept + flagged; on a US role: dropped
    job = make_job("Flight Software Co-op", description="This role involves ITAR controlled goods (CGP).")
    assert policy.evaluate(job).keep and any("ITAR" in n for n in job.notes().split(" | "))
    us = make_job(description="ITAR applies.", locations=("Denver, CO",), watch=True, company_cfg={"allow_us": True})
    assert reason(policy, us) == F.US_CITIZEN
    # degree titles listing bachelor's too
    assert policy.evaluate(make_job("ML Intern (BS/MS/PhD)")).keep
    assert policy.evaluate(make_job(description="Must be currently enrolled in a graduate or undergraduate program.")).keep
    # recruiting-program departments don't make a technical role non-technical
    assert policy.evaluate(make_job("Software Engineering Intern", department="University Recruiting", watch=True)).keep
    assert policy.evaluate(make_job("Spacecraft GNC Intern", department="Finance", watch=True)).keep
    # home_country CA: bare Remote is Canadian, so clearance wording does not drop it
    job = make_job("Software Co-op", watch=True, locations=("Remote",), description="Secret clearance an asset.",
                   company_cfg={"home_country": "CA"})
    assert policy.evaluate(job).keep


@pytest.mark.parametrize("watch", [False, True])
def test_non_intern_tracks(policy, watch):
    for t in ["Machine Learning Resident", "AI Residency Intern", "ML Fellowship Internship", "AI Resident (Co-op)",
              "Machine Learning Fellow", "Software Engineer, New Grad", "Software Graduate Program",
              "Software Apprenticeship", "Research Scientist, Machine Learning",
              "Research Scientist, International AI"]:         # "International" is not an intern signal
        assert reason(policy, make_job(t, company="Amii", watch=watch)) == F.NON_INTERN_TRACK, t
    for t in ["Software Engineering Intern", "ML Research Intern", "Research Scientist Intern, ML",
              "Research Scientist Co-op, ML", "Software Coop - New Grad Program", "Software Apprenticeship Internship"]:
        assert policy.evaluate(make_job(t, watch=watch)).keep, t

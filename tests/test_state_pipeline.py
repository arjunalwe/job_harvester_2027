import json
import shutil
from pathlib import Path

import pytest

from harvester.models import SourceResult
from harvester.pipeline import RunOptions, run
from harvester.state import StateStore, similar_titles, title_tokens

from .conftest import ROOT, FakeAppsScript, make_job, webhook_for


# ---------------------------------------------------------------- state

def test_known_by_id_link_fingerprint_and_fuzzy(tmp_path):
    st = StateStore(tmp_path / "s.json")
    a = make_job("Junior Software Development Engineer Intern - Jr. Developer Program", company="Amazon",
                 locations=("Vancouver, BC, Canada",), origin="simplify", job_link="https://amazon.jobs/1?ref=x")
    st.mark_delivered([a])
    assert st.known(a) == a.external_id
    by_link = make_job("Different", company="Other", external_id="z", job_link="https://amazon.jobs/1")
    assert st.known(by_link) == a.external_id
    by_fuzzy = make_job("Junior Software Development Engineer Intern (Summer 2027)", company="Amazon",
                        locations=("Vancouver, BC",), origin="catech", external_id="c1", job_link="https://x/2")
    assert st.known(by_fuzzy) == a.external_id
    same_source_variant = make_job("Junior Software Development Engineer Intern", company="Amazon",
                                   locations=("Vancouver, BC",), origin="simplify", external_id="s2",
                                   job_link="https://x/3")
    assert st.known(same_source_variant) is None   # same repo listing twice = two real postings
    alias = make_job("Software Developer Co-op", company="BMO", origin="vansh", external_id="b1", job_link="https://b/1")
    st.mark_delivered([make_job("Software Developer Co-op", company="Bank of Montreal", origin="simplify",
                                external_id="b0", job_link="https://b/0")])
    assert st.known(alias) == "b0"


def test_similar_titles():
    t = title_tokens
    assert similar_titles(t("Full Stack Software Engineer Intern - Team Integrated Storefront"),
                          t("Full Stack Software Engineer Intern, Integrated Storefront"))
    assert not similar_titles(t("Full Stack Software Engineer Intern - Team Sprout"),
                              t("Backend Software Engineer Intern - Team Pickle"))


def _res(key, jobs, **kw):
    return SourceResult(key=key, kind="watchlist", jobs=jobs, **kw)


def test_expiration_rules(tmp_path):
    st = StateStore(tmp_path / "s.json")
    j1 = make_job("A Intern", origin="watch:x", external_id="x:1", job_link="https://x/1")
    j2 = make_job("B Intern", origin="watch:x", external_id="x:2", job_link="https://x/2")
    j3 = make_job("C Intern", origin="watch:x", external_id="x:3", job_link="https://x/3")
    st.mark_delivered([j1, j2, j3])
    closed = make_job("B Intern", origin="watch:x", external_id="x:2", job_link="https://x/2", active=False)
    # run 1: j1 present, j2 closed, j3 missing once
    exps = st.compute_expirations([_res("watch:x", [j1, closed])])
    assert [(e.external_id, e.reason) for e in exps] == [("x:2", "closed")]
    assert st.jobs["x:3"]["missing_runs"] == 1
    # failed / incomplete fetches never count
    assert st.compute_expirations([_res("watch:x", [], ok=False, error="boom")]) == []
    assert st.compute_expirations([_res("watch:x", [j1], complete=False)]) == []
    assert st.jobs["x:3"]["missing_runs"] == 1
    # run 2: missing again -> expire
    exps = st.compute_expirations([_res("watch:x", [j1])])
    assert ("x:3", "removed") in [(e.external_id, e.reason) for e in exps]


def test_zero_count_guard_then_rebaseline(tmp_path):
    st = StateStore(tmp_path / "s.json")
    j = make_job("A Intern", origin="w", external_id="w:1", job_link="https://w/1")
    st.mark_delivered([j])
    st.compute_expirations([_res("w", [j])])                       # baseline 1
    for _ in range(StateStore.REBASELINE_RUNS):
        assert st.compute_expirations([_res("w", [])]) == []        # empty board: suspicious
    assert st.jobs["w:1"]["missing_runs"] == 0
    st.compute_expirations([_res("w", [])])                        # accepted baseline 0 -> counts now
    exps = st.compute_expirations([_res("w", [])])
    assert [e.external_id for e in exps] == ["w:1"]


def test_alias_keeps_row_alive_and_expired_rows_reactivate(tmp_path):
    st = StateStore(tmp_path / "s.json")
    a = make_job("Robotics Intern", origin="repoA", external_id="A:1", job_link="https://x/1")
    st.mark_delivered([a])
    filler = [make_job(f"F{i}", origin="repoA", external_id=f"A:f{i}", job_link=f"https://f/{i}") for i in range(3)]
    st.compute_expirations([_res("repoA", [a, *filler])])
    for _ in range(3):                                   # repoA drops the row, repoB still lists it
        st.alive_this_run.clear()
        b = make_job("Robotics Intern", origin="repoB", external_id="B:1", job_link="https://x/1")
        hit = st.known(b)
        assert hit == "A:1"
        st.mark_alive(hit)
        assert st.compute_expirations([_res("repoA", filler)]) == []
    st.mark_expired(["A:1"])
    assert st.known(a) is None                           # comes back -> delivered again
    st.mark_delivered([a])
    assert st.jobs["A:1"]["status"] == "active" and "reactivated_at" in st.jobs["A:1"]


def test_fingerprint_same_origin_ats_reqs_are_distinct(tmp_path):
    st = StateStore(tmp_path / "s.json")
    r1 = make_job("Software Engineering Intern", watch=True, origin="watch:acme", external_id="gh:acme:100",
                  job_link="https://job-boards.greenhouse.io/acme/jobs/100")
    r2 = make_job("Software Engineering Intern", watch=True, origin="watch:acme", external_id="gh:acme:101",
                  job_link="https://job-boards.greenhouse.io/acme/jobs/101")
    st.mark_delivered([r1])
    assert st.known(r2) is None
    gh1 = make_job("SWE Intern", origin="simplify", external_id="s:1", job_link="https://a/1")
    gh2 = make_job("SWE Intern", origin="simplify", external_id="s:2", job_link="https://a/2")
    st.mark_delivered([gh1])
    assert st.known(gh2) == "s:1"                        # repos re-list the same req


def test_expiration_guard_on_count_collapse(tmp_path):
    st = StateStore(tmp_path / "s.json")
    many = [make_job(f"Job {i} Intern", origin="g", external_id=f"g:{i}", job_link=f"https://g/{i}") for i in range(20)]
    st.mark_delivered(many[:1])
    st.compute_expirations([_res("g", many)])                 # healthy baseline: 20 postings
    for _ in range(3):
        assert st.compute_expirations([_res("g", many[5:7])]) == []   # collapsed to 2 -> ignored
    assert st.jobs["g:0"]["missing_runs"] == 0


def test_state_roundtrip(tmp_path):
    st = StateStore(tmp_path / "state" / "seen.json")
    st.mark_delivered([make_job()])
    st.save()
    again = StateStore.load(tmp_path / "state" / "seen.json")
    assert again.jobs.keys() == st.jobs.keys() and again.known(make_job())


# ---------------------------------------------------------------- pipeline (offline)

@pytest.fixture
def opts(tmp_path):
    cfg = tmp_path / "config"
    shutil.copytree(ROOT / "config", cfg)
    return RunOptions(config_dir=str(cfg), state_path=str(tmp_path / "state" / "seen.json"),
                      out_path=str(tmp_path / "out" / "payload.json"))


def _results():
    good = make_job("Robotics Software Intern - Summer 2027", company="Kepler", watch=True,
                    origin="watch:kepler", external_id="lever:kepler:1", job_link="https://jobs.lever.co/kepler/1",
                    posted_pay=30.0, pay_basis="Hourly CAD")
    good.company_cfg = {"name": "Kepler"}
    dup = make_job("Robotics Software Intern (Summer 2027)", company="Kepler", origin="simplify_summer2027",
                   external_id="simplify:k1", job_link="https://jobs.lever.co/kepler/1?utm_source=Simplify")
    us = make_job("Software Intern", company="Acme", locations=("Austin, TX",), external_id="simplify:a1",
                  job_link="https://a/1")
    gh = make_job("Computer Vision Intern", company="Acme", external_id="simplify:a2", job_link="https://a/2")
    return [_res("watch:kepler", [good]), SourceResult(key="simplify_summer2027", kind="github", jobs=[dup, us, gh])]


def test_pipeline_end_to_end(opts):
    fake = FakeAppsScript()
    summary = run(opts, webhook=webhook_for(fake), prefetched=_results())
    assert summary.exit_code == 0
    assert [j.external_id for j in summary.new_jobs] == ["lever:kepler:1", "simplify:a2"]
    sent = fake.posts[0]["jobs"]
    assert set(sent[0]) == {"source", "company", "job_title", "job_link", "work_term", "term_length", "location",
                            "date_posted", "deadline", "external_id", "posted_pay", "pay_basis", "notes"}
    assert sent[0]["source"] == "Company_Direct" and sent[0]["posted_pay"] == 30.0
    assert sent[1]["source"] == "GitHub_2027" and sent[1]["notes"].startswith("Lane: ML_CV")
    state = json.loads(Path(opts.state_path).read_text(encoding="utf-8"))
    assert set(state["jobs"]) == {"lever:kepler:1", "simplify:a2"}

    # second run: nothing new; kepler posting disappears twice -> expire is sent once
    fake2 = FakeAppsScript()
    res = _results()
    other = make_job("Senior Accountant", company="Kepler", watch=True, origin="watch:kepler",
                     external_id="lever:kepler:99", job_link="https://jobs.lever.co/kepler/99")
    res[0] = _res("watch:kepler", [other])     # board still healthy, intern posting gone
    res[1].jobs = [j for j in res[1].jobs if j.external_id != "simplify:k1"]   # ...and gone from the repo
    # (while ANY source still lists it, the alias rule keeps the row alive)
    run(opts, webhook=webhook_for(fake2), prefetched=res)
    assert fake2.posts == []
    run(opts, webhook=webhook_for(fake2), prefetched=res)
    assert [p["action"] for p in fake2.posts] == ["mark_expired"]
    assert fake2.posts[0]["external_ids"] == ["lever:kepler:1"]
    assert fake2.posts[0]["urls"] == ["https://jobs.lever.co/kepler/1"]
    assert "jobs" not in fake2.posts[0] and fake2.posts[0]["secret"] == "s3cret"
    state = json.loads(Path(opts.state_path).read_text(encoding="utf-8"))
    assert state["jobs"]["lever:kepler:1"]["status"] == "expired"


def test_failed_ingest_is_retried_next_run(opts):
    bad = FakeAppsScript(fail_first=99)
    summary = run(opts, webhook=webhook_for(bad), prefetched=_results())
    assert summary.exit_code == 1
    good = FakeAppsScript()
    summary = run(opts, webhook=webhook_for(good), prefetched=_results())
    assert len(good.posts[0]["jobs"]) == 2 and summary.exit_code == 0


def test_html_snapshot_not_advanced_when_notice_undelivered(opts):
    from harvester.models import SOURCE_DIRECT, Job
    notice = Job(source=SOURCE_DIRECT, origin="watch:tiny", external_id="html:tiny:page:abc", company="Tiny",
                 job_title="[Careers page updated] Tiny", job_link="https://tiny/careers#changed-abc",
                 flags={"page_change"})
    res = [SourceResult(key="watch:tiny", kind="watchlist", jobs=[notice], snapshot={"hash": "abc"})]
    run(opts, webhook=webhook_for(FakeAppsScript(fail_first=99)), prefetched=res)
    state = json.loads(Path(opts.state_path).read_text(encoding="utf-8"))
    assert "watch:tiny" not in state["html_snapshots"]
    run(opts, webhook=webhook_for(FakeAppsScript()), prefetched=res)
    state = json.loads(Path(opts.state_path).read_text(encoding="utf-8"))
    assert state["html_snapshots"]["watch:tiny"]["hash"] == "abc"


def test_dry_run_writes_payload_and_no_state(opts):
    summary = run(RunOptions(**{**opts.__dict__, "dry_run": True}), prefetched=_results())
    payload = json.loads(Path(opts.out_path).read_text(encoding="utf-8"))
    assert payload["secret"] == "***" and len(payload["jobs"]) == len(summary.new_jobs) == 2
    assert not Path(opts.state_path).exists()


def test_bootstrap_records_without_sending(opts):
    fake = FakeAppsScript()
    run(RunOptions(**{**opts.__dict__, "bootstrap": True}), webhook=webhook_for(fake), prefetched=_results())
    assert fake.posts == []
    summary = run(opts, webhook=webhook_for(fake), prefetched=_results())
    assert summary.new_jobs == [] and fake.posts == []


def test_fuzzy_does_not_merge_distinct_reqs_on_same_host(tmp_path):
    st = StateStore(tmp_path / "s.json")
    generic = make_job("Full Stack Software Engineer Intern", company="Capital One", origin="simplify",
                       external_id="s:1", job_link="https://capitalone.wd1.myworkdayjobs.com/x/job/A_1")
    st.mark_delivered([generic])
    sprout = make_job("Full Stack Software Engineer Intern, Team Sprout", company="Capital One", origin="catech",
                      external_id="c:2", job_link="https://capitalone.wd1.myworkdayjobs.com/x/job/B_2")
    assert st.known(sprout) is None
    shortlink = make_job("Full Stack Software Engineer Intern (Summer 2027)", company="Capital One",
                         origin="vansh", external_id="v:1", job_link="https://go.vansh.nyc/9")
    assert st.known(shortlink) == "s:1"


def test_unknown_company_is_config_error(opts):
    from harvester.config import ConfigError
    with pytest.raises(ConfigError):
        run(RunOptions(**{**opts.__dict__, "companies": ["Nope Inc"]}), webhook=webhook_for(FakeAppsScript()))


def test_ingest_stats_in_cli_log_and_step_summary(opts, tmp_path, monkeypatch, caplog):
    step = tmp_path / "step.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step))
    fake = FakeAppsScript(reply={"ok": True, "inserted": 1, "skipped_duplicates": 1, "skipped_invalid": 0,
                                 "duplicate_breakdown": {"url": 1, "ext_id": 0, "exact": 0, "fuzzy": 0}})
    with caplog.at_level("INFO"):
        run(opts, webhook=webhook_for(fake), prefetched=_results())
    expected = "2 sent -> 1 inserted, 1 skipped_duplicates (url=1, ext_id=0, exact=0, fuzzy=0)"
    assert f"Ingest: {expected}" in caplog.text
    assert f"**Ingest:** {expected}" in step.read_text(encoding="utf-8")


def test_state_reset_to_empty_object_loads_fresh(tmp_path):
    p = tmp_path / "seen.json"
    p.write_text("{}", encoding="utf-8")
    st = StateStore.load(p)
    assert st.is_initial
    st.save()
    assert StateStore.load(p).is_initial

from harvester.sources.github_json import parse_listings
from harvester.sources.github_markdown import parse_readme
from harvester.sources.html_watch import parse_page

PIPE_MD = """
| Company | Role | Location | Apply | Date Posted |
|--------|------|----------|:-----:|--------------|
| Amazon | Junior SDE Intern (Summer 2027) | Vancouver, BC | [![Apply](https://img.shields.io/badge/-Apply-blue)](https://amazon.jobs/en/jobs/1/x) | Dec 18, 2026 |
| ↳ | Robotics SDE Intern 🇺🇸 | Seattle, WA | [![Apply](https://img.shields.io/badge/x)](https://amazon.jobs/en/jobs/2/y) | Dec 17, 2026 |
| GE Aerospace | Programming Intern | Bromont, QC | Closed🔒 | Dec 17, 2026 |
| Uber | Software Engineering Intern - PhD 🎓 | San Francisco, CA +2 | <a href="https://www.uber.com/careers/list/306243"><img src="x" alt="Apply"></a> | 2d |
"""

HTML_MD = """
<table><thead><tr><th>Company</th><th>Role</th><th>Location</th><th>Application</th><th>Age</th></tr></thead>
<tbody>
<tr>
<td><strong><a href="https://simplify.jobs/c/Acme">Acme</a></strong></td>
<td>C++ Developer Intern</td>
<td><details><summary><strong>2 locations</strong></summary>Toronto, ON</br>Austin, TX</details></td>
<td><div align="center"><a href="https://acme.wd1.myworkdayjobs.com/x?utm_source=Simplify"><img alt="Apply"></a> <a href="https://simplify.jobs/p/abc"><img alt="Simplify"></a></div></td>
<td>0d</td>
</tr>
</tbody></table>
"""

SALARY_MD = """
| Company | Position | Location | Salary | Posting | Age |
|---|---|---|---|---|---|
| <a href="https://www.nvidia.com"><strong>NVIDIA</strong></a> | Dev Intern - Summer 2027 | Santa Clara, CA | $62/hr | <a href="https://nvidia.wd5.myworkdayjobs.com/en-US/site/job/A_JR1"><img alt="Apply"/></a> | 6d |
"""


def test_pipe_table():
    jobs = parse_readme(PIPE_MD, {"key": "t", "repo": "x/y"})
    assert [j.company for j in jobs] == ["Amazon", "Amazon", "GE Aerospace", "Uber"]
    amazon, seattle, ge, uber = jobs
    assert amazon.job_link == "https://amazon.jobs/en/jobs/1/x" and amazon.active
    assert amazon.date_posted.isoformat() == "2026-12-18"
    assert "us_citizen" in seattle.flags and seattle.job_title == "Robotics SDE Intern"
    assert not ge.active and "closed" in ge.flags
    assert "advanced_degree" in uber.flags and uber.job_link.startswith("https://www.uber.com")
    assert len({j.external_id for j in jobs}) == 4


def test_html_table_prefers_direct_link_and_expands_locations():
    (job,) = parse_readme(HTML_MD, {"key": "t"})
    assert job.company == "Acme" and job.job_title == "C++ Developer Intern"
    assert job.job_link.startswith("https://acme.wd1.myworkdayjobs.com")
    assert job.locations == ["Toronto, ON", "Austin, TX"]


def test_salary_column():
    (job,) = parse_readme(SALARY_MD, {"key": "t"})
    assert job.company == "NVIDIA" and job.posted_pay == 62.0 and job.pay_basis == "Hourly USD"


def test_simplify_json():
    data = [
        {"id": "a1", "company_name": "Acme", "title": "ML Intern", "url": "https://x/1", "active": True,
         "is_visible": True, "terms": ["Summer 2027"], "locations": ["Toronto, ON, Canada"],
         "date_posted": 1797895740, "sponsorship": "Other", "degrees": ["Bachelor's"], "category": "AI/ML/Data"},
        {"id": "a2", "company_name": "Acme", "title": "Old", "url": "https://x/2", "active": True,
         "is_visible": False, "terms": ["N/A"], "locations": []},
        {"id": "v1", "company_name": "Beta", "title": "SWE Intern", "url": "https://go.vansh.nyc/1",
         "active": True, "season": "Summer", "locations": ["Remote in Canada"]},
    ]
    jobs = parse_listings(data, {"key": "simplify_summer2027", "id_prefix": "simplify", "season_year": 2027})
    assert [j.external_id for j in jobs] == ["simplify:a1", "simplify:a2", "simplify:v1"]
    assert jobs[0].declared_terms == ["Summer 2027"] and jobs[0].date_posted.isoformat() == "2026-12-21"
    assert jobs[1].active is False and jobs[1].declared_terms == []
    assert jobs[2].declared_terms == ["Summer 2027"]


def test_html_watch_extracts_intern_links():
    html = """<html><body><nav><a href="/students">Students</a></nav>
      <a href="/careers/robotics-intern-123">Robotics Software Intern</a>
      <a href="/careers/senior-eng">Senior Engineer</a>
      <a href="https://other.com/blog/co-op-life">Life as a co-op</a>
    </body></html>"""
    company = {"name": "Tiny Robotics", "url": "https://tiny.example/careers", "link_pattern": "/careers/",
               "default_location": "Toronto, ON"}
    from harvester.pipeline import build_ctx  # noqa: F401  (ensure import works)
    jobs, h = parse_page(html, company, "watch:tiny-robotics", lambda t, e="": "intern" in t.lower())
    assert [j.job_title for j in jobs] == ["Robotics Software Intern"]
    assert jobs[0].job_link == "https://tiny.example/careers/robotics-intern-123"
    assert jobs[0].locations == ["Toronto, ON"] and len(h) == 16


def test_markdown_ids_stable_when_row_closes_and_escaped_pipes():
    open_md = ("| Company | Role | Location | Apply | Date Posted |\n|---|---|---|---|---|\n"
               "| Acme | SWE Intern \\| Backend | Toronto, ON | [Apply](https://acme.com/jobs/1) | Dec 18, 2026 |\n"
               "| Acme | Data Intern | Toronto, ON | [Apply](https://acme.com/jobs/shared) | Dec 18, 2026 |\n"
               "| Acme | ML Intern | Toronto, ON | [Apply](https://acme.com/jobs/shared) | Dec 18, 2026 |\n")
    closed_md = open_md.replace("[Apply](https://acme.com/jobs/1)", "Closed🔒")
    a = parse_readme(open_md, {"key": "t"})
    b = parse_readme(closed_md, {"key": "t"})
    assert [j.job_title for j in a] == ["SWE Intern | Backend", "Data Intern", "ML Intern"]
    assert a[0].locations == ["Toronto, ON"]
    assert a[0].external_id == b[0].external_id and not b[0].active
    assert len({j.external_id for j in a}) == 3


def test_lever_remote_country_code():
    import httpx
    from harvester.sources import lever
    data = [{"id": "1", "text": "Software Intern", "hostedUrl": "https://jobs.lever.co/x/1",
             "categories": {"location": "Remote", "commitment": "Intern"}, "workplaceType": "remote",
             "country": "CA", "createdAt": 1797895740000}]
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=data)))
    res = lever.fetch(client, {"name": "X", "token": "x"}, key="watch:x", ctx={})
    assert "Remote - Canada" in res.jobs[0].locations

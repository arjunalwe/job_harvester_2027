# job-harvester-2027

Finds Summer 2027 internship postings that fit one specific candidate profile and sends the net-new ones to a Google Sheets tracker through an Apps Script webhook. A GitHub Actions workflow runs it every 6 hours.

```
GitHub internship repos ─┐
  (JSON + README tables) │   normalize → candidate filter → de-dupe vs state → POST ingest (50/batch)
Company ATS watchlist ───┤                                              └→ expiration sync → POST mark_expired
  Greenhouse · Lever · Ashby · SmartRecruiters · Workday · BambooHR · HTML diff
```

Out of scope: the U of T ASIP portal. That's handled by the Phase 3 Chrome extension.

## Quick start

```bash
python3.13 -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                      # set WEBHOOK_URL + WEBHOOK_SECRET

python -m pytest                                          # offline test suite
python -m harvester check-watchlist                       # verify ATS tokens + preview matches
python -m harvester run --dry-run --report out/decisions.json   # writes out/payload.json, sends nothing
python -m harvester run                                   # real run: POST + update state/seen.json
```

### GitHub Actions setup

1. Push this repo to GitHub (a **private** repo is a good idea, since the state file lists your tracked jobs).
2. Go to Settings → Secrets and variables → Actions and add **`WEBHOOK_URL`** and **`WEBHOOK_SECRET`**.
3. Under Settings → Actions → General → Workflow permissions, choose **Read and write**. The workflow commits `state/seen.json` back to the repo.
4. Under Actions → *Harvest jobs* → **Run workflow**, start with `dry_run: true`, check the job summary, then do a real run.

The schedule is `17 */6 * * *` UTC. Every run uploads `out/` as an artifact: a secret-redacted copy of the ingest payload and every filter decision. It also writes a job summary with per-source counts, drop reasons, and the new postings.

If the sheet already contains jobs, run once with `bootstrap: true`. That records everything that currently matches as "already sent" without posting any of it, so you don't get duplicates.

## Webhook contract

The Apps Script Web App answers `POST` with a `302` redirect to `script.googleusercontent.com`, which returns the JSON body over `GET`. The client uses `httpx.Client(follow_redirects=True, timeout=60.0)`, so httpx re-issues that second hop as a GET. A batch only counts as delivered when the final response is JSON with `"ok": true`.

| Situation | Behaviour |
|---|---|
| 429 / any 5xx / network error / non-JSON (quota page, Google login page) | Exponential backoff 2s → 4s → 8s, 3 retries |
| Retries run out (endpoint down) | The remaining batches are skipped and left for the next run, so the 30-minute workflow budget isn't spent on timeouts |
| `{"ok": false}` or a 4xx that looks global (secret / auth / action / quota) | No retry and no isolation. The batch fails and is re-sent next run |
| `{"ok": false}` for a specific batch (e.g. one job fails validation) | The batch is **bisected** (at most 24 extra POSTs) to isolate the bad job(s). Everything else is delivered, and rejected jobs are quarantined in state for 7 days before being retried |
| Any failure | Only batches the sheet confirmed are recorded in state, so nothing is lost and nothing is sent twice |

**Ingest:** `{"secret", "action": "ingest", "default_source": "GitHub_2027", "jobs": [...]}`, 50 jobs per POST. Each job has exactly these keys: `source, company, job_title, job_link, work_term, term_length, location, date_posted, deadline, external_id, posted_pay, pay_basis, notes`. Unknown values are sent as `""`. `posted_pay` is a number (the midpoint of any posted range, with the full range in `notes`). `pay_basis` looks like `Hourly CAD`.

**Expire:** `{"secret", "action": "mark_expired", "urls": [job_link, ...], "external_ids": [external_id, ...]}`, also 50 per POST. A job whose link is empty is listed in `external_ids` only, so `urls` never contains `""`. The action name can be overridden with `--expire-action NAME`. If the script rejects the call, the run logs a warning and retries the expiration on the next run; ingest is never affected. To turn expiration off, use `--no-expire`.

## Sources

### GitHub repos (`config/sources.yaml`)
| key | format | notes |
|---|---|---|
| `simplify_summer2027` | `listings.json` | Structured: `active`, `terms`, `degrees`, `sponsorship`, `category` |
| `vanshb03_summer2027` | `listings.json` | Has `season` but no year. A Summer posting in this repo is treated as Summer 2027 |
| `canadian_tech_2027` | README pipe table | Canada-only list. Rows marked `↳` inherit the company above; a `Closed🔒` cell means the posting is closed |
| `speedyapply_swe_2027`, `speedyapply_ai_2027` | README pipe tables | Includes a Salary column (`$62/hr`) |

The README parser picks columns by header name (Company / Role / Position / Location / Apply / Posting / Age / Date Posted / Salary). It handles both pipe tables and HTML tables, so other repos can usually be added with config alone.

### Company watchlist (`config/watchlist.yaml`)
| ats | endpoint |
|---|---|
| greenhouse | `boards-api.greenhouse.io/v1/boards/{token}/jobs` (descriptions are fetched only for intern-titled jobs) |
| lever | `api.lever.co/v0/postings/{token}?mode=json` (`region: eu` uses the EU API) |
| ashby | `api.ashbyhq.com/posting-api/job-board/{token}?includeCompensation=true` |
| smartrecruiters | `api.smartrecruiters.com/v1/companies/{token}/postings` (returns 200 with zero postings for an unknown id, which the harvester flags) |
| workday | `POST https://{host}/wday/cxs/{tenant}/{site}/jobs` with `search_terms`, then a detail GET |
| bamboohr | `{token}.bamboohr.com/careers/list` (SideFX and Amii use this; their careers pages load it through JavaScript) |
| html | Diffs a server-rendered careers page: new matching links become jobs and links that disappear are expired. `notify_on_change` adds one row when the page text changes |

Watchlist companies use a **looser filter**. Any title or employment type that signals intern, co-op, student, university, PEY, stage, or Summer 2027 qualifies, with no lane match required. Non-technical, US-citizen-only, grad-degree-only, wrong-term, and non-Canadian postings are still dropped.

## Filtering policy (`config/filters.yaml`)

Checks run in this order. The first failing check becomes the drop reason, which you can see in `--report` and in the job summary.

1. `closed`: `active:false`, hidden, 🔒, or a "Closed" apply cell
2. `non_intern_track`: titles with resident, residency, or fellowship are always dropped. Fellow, new grad, graduate program, apprenticeship, and research scientist are dropped unless the title also says intern or co-op.
3. `us_citizenship`: Simplify's "U.S. Citizenship is Required", 🇺🇸, or "must be a US citizen" style text. Inclusive or negated wording such as "Canadian or US citizen" and "non-US citizens welcome" is ignored. Clearance wording (Secret, TS/SCI) and export-control wording (ITAR, "U.S. person") cause a drop **for US roles**. A Canadian role that mentions ITAR, which is common at space and defence firms alongside the Controlled Goods Program, is kept and marked `Mentions ITAR; check eligibility` in its notes. *(This deliberately relaxes the brief's blanket ITAR drop for Canadian roles; to restore it, move the patterns into `us_citizenship_patterns`.)*
4. `advanced_degree`: 🎓, PhD / MBA / Master's / Postdoc titles (unless the title also lists a bachelor's, e.g. "BS/MS/PhD"), a structured `degrees` field with no Bachelor's, or "PhD students only" text
5. `not_intern`: watchlist only
6. `non_technical`: Accounting, Finance, Audit, HR, Recruiting, Marketing, Sales, BD, Legal, Comms, Supply Chain, Procurement, Graphic/Product Design, UX Research, Clinical, Civil/Chemical/Environmental/Mechanical. A technical title word overrides this (software, quant, robotics, ML, …), so "Quant Developer – Finance" and "Mechanical Engineering Intern – Robotics" are kept.
7. `no_lane_match`: GitHub sources need a lane: **Robotics_CPP**, **ML_CV**, or **Backend_Data**
8. `wrong_term`: the posting names terms and none of them is Summer 2027. Season lists such as "Summer/Fall 2027", French *été/hiver*, and "starts May 2027" are understood. In descriptions, a term only counts when it is stated as the internship's own term (start/term/co-op context), never in graduation or cohort wording. Postings with no term are kept.
9. `stale`: older than `max_age_days` (30, or `--max-age-days N`). Watchlist boards use `watchlist_max_age_days` (150) instead, because they only list open roles and large companies post summer internships months ahead. For example, Stripe's Toronto SWE intern posting has been live since August.
10. `location`: keeps Canada (any province; Waterloo/Kitchener included) plus Remote-Canada and Remote-North-America. Set `include_us: true` to keep US roles everywhere, or `allow_us: true` / `home_country: CA` on a single company.

Non-technical *department* values that only name the hiring program ("University Recruiting", "Early Talent") are ignored.

Kept jobs also get a **lane**, `work_term`, `term_length` ("4/8/12 months"), and a location string with the Canadian locations listed first.

## State and de-duplication

`state/seen.json` records every job the sheet has **confirmed** (state is saved after each batch). A posting is considered already sent if it matches an **active** record by any of:
- its `external_id`
- its canonical URL (tracking parameters removed, `boards.` and `job-boards.greenhouse.io` treated as the same, `/apply` stripped)
- a company + title + city fingerprint. Within a single ATS board this only applies across sources, because distinct requisition ids are distinct jobs. GitHub repos often list the same requisition twice, so it applies within a repo.
- a fuzzy title match from a **different** source for the same company and city, provided the two links aren't different pages on the same host. This catches the same Amazon role listed by three repos under slightly different titles, and BMO vs "Bank of Montreal", without merging Capital One's "Team Sprout" and "Team Pickle" requisitions.

Within a run, watchlist results are processed first, so the direct posting (which has pay and deadline) wins over repo copies. Expired records never match. A posting that comes back is delivered again and its record is reactivated.

**Expiration** only uses sources that fetched successfully *and* completely and whose posting count looks sane. A count below 50% of the baseline, or a drop to 0, skips expiration for that source. If the lower count lasts 3 runs, it becomes the new baseline. A posting the source reports as closed is expired immediately. A posting that disappears must be missing for 2 consecutive healthy runs (`--expire-after-missing-runs`), **and** no other source can still list it as an alias. Records expired for more than 180 days are pruned.

## CLI

```
python -m harvester run [--dry-run] [--max-age-days N] [--no-expire] [--expire-action NAME]
                        [--only github|watchlist] [--company NAME ...] [--bootstrap]
                        [--report out/decisions.json] [--out out/payload.json] [-v]
python -m harvester check-watchlist [--company NAME ...]
```
Exit codes: `0` ok, `1` ingest failure or every source failed, `2` config error. A single failing source or an expire failure only produces warnings (`::warning` annotations in Actions).

## Operational notes

- **Workday** tenants sit behind Cloudflare and rate-limit aggressively. Calls go out one at a time, 1.5s apart. The first 429 trips a circuit breaker that skips the remaining Workday companies for that run, so the other sources are unaffected. Use specific `search_terms` (e.g. `"intern canada"`) and `facets` to keep the number of requests low.
- The **HTML watcher** only sees server-rendered pages. If a careers page loads its jobs with JavaScript, find the ATS feed it calls (look in the browser devtools Network tab) and use that adapter instead.
- After editing the watchlist, run `check-watchlist`. A wrong token shows up as `NO` (HTTP 404) or as 0 postings with a warning.
- GitHub disables scheduled workflows after 60 days without repo activity. The bot's state commits count as activity.

## Layout

```
config/       filters.yaml · sources.yaml · watchlist.yaml
harvester/    cli · pipeline · filters · location · text · state · webhook · http · models
  sources/    github_json · github_markdown · greenhouse · lever · ashby · smartrecruiters · workday · bamboohr · html_watch
state/        seen.json (written by the workflow)
tests/        offline pytest suite (mock Apps Script with the 302 hop, parsers, filters, state, pipeline)
```

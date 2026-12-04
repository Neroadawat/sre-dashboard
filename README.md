# Service health & SLO dashboard

Synthetic monitoring for projects I've built (ROPA, TamsoodBase, my portfolio). A scheduled
GitHub Actions job probes each endpoint about every 30 minutes, turns the history into
SLIs, SLO compliance and error budgets, and publishes a static dashboard to GitHub Pages.

```
GitHub Actions (cron 7,37 * * * *)
  ├─ test      pytest: probe, SLO maths, tag audit (no network, no AWS account)
  └─ probe     restore history (Actions cache)
               → probe.py      GET each endpoint, 1 JSON line per result
               → report.py     SLIs, error budget, incident check → site/index.html + data.json
               → save history  → deploy to GitHub Pages
               → red run if an endpoint just failed twice in a row (GitHub emails the owner)
  └─ schedule-next  wait 25 min → dispatch the next run, unless cron ran recently
                    or another run is already in flight (fallback scheduler)
```

## What is measured

| Endpoint | Why it is interesting |
|---|---|
| ROPA API `/health` | FastAPI on Render's free tier: it sleeps after 15 idle minutes, so probes show cold starts |
| ROPA web | Next.js on Vercel |
| TamsoodBase `/api/readyz` | Crosses the whole path: Vercel function → Cloudflare tunnel → Docker on EC2 → database query |
| TamsoodBase web, Portfolio | Static sites on Vercel (baseline) |

- **Availability SLI** = passed probes ÷ all probes. A probe passes only on HTTP 200 and, for
  health endpoints, a healthy JSON body (`{"status":"ok"}`, `{"ready":true}`).
- **Latency SLI** = probes that passed *and* answered under the endpoint's threshold ÷ all probes.
- **Error budget** = (1 − SLO) × probes, i.e. how many failed probes the target allows.
- **Incident** = 2 failed probes in a row. The run turns red once, when the second failure
  happens, so one blip does not alert and a long outage does not alert every 30 minutes.

Limits: one probe location and one request per run, so outages shorter than the interval are
missed; GitHub may delay scheduled runs; the Actions cache is evicted after 7 days without use,
which would restart the history.

## Keeping the monitor itself honest

- **Fallback scheduler.** GitHub's cron is best effort, and in this repo's first hours it did not
  fire at all. Each run therefore ends with a job that waits 25 minutes and dispatches the next
  run. It stands down if a cron run happened in the last 40 minutes or another run is already in
  flight, so there is never more than one chain.
- **Staleness banner.** The page records when it was generated, and the browser shows a warning
  if that is more than 90 minutes ago (three missed probes), so a stopped monitor cannot look
  healthy.

## Run locally

```bash
python probe.py            # appends to data/history.jsonl
python report.py           # writes site/index.html and site/data.json
python -m http.server 4180 --directory site
pip install -r requirements-dev.txt && python -m pytest -q
```

## AWS tag and idle-cost audit (local only)

`tag_audit.py` is read-only. It lists EC2 instances and S3 buckets missing the `Owner`,
`Project` or `Environment` tag, plus unattached EBS volumes and unassociated Elastic IPs (both
billed while unused), and writes `tag-audit.csv`. It is not part of the public dashboard because
the findings describe an AWS account. Permissions needed: `iam-readonly-policy.json`.

```bash
python tag_audit.py --profile <your-profile> --regions ap-southeast-1
```

## Design choices

- Standard library only for probing and reporting, so the scheduled job installs nothing.
- Runner pinned to `ubuntu-24.04` and Dependabot enabled, after a moving `ubuntu-latest`
  broke another project's CI.
- History kept in the Actions cache rather than committed, so the repo is not flooded with a
  commit every 30 minutes.

"""Turn probe history into SLIs, SLO compliance and error budgets, then write a
static dashboard (site/index.html) plus the numbers behind it (site/data.json)."""
import argparse
import html
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

from probe import load_endpoints

ALERT_AFTER = 2  # consecutive failed probes before we call it an incident (filters one-off blips)
BANGKOK = timezone(timedelta(hours=7))
STALE_AFTER_MIN = 90  # three missed probes in a row


def read_history(path):
    """Return (samples, skipped). A corrupt line is skipped, never fatal."""
    samples, skipped = [], 0
    file = Path(path)
    if not file.exists():
        return samples, skipped
    for line in file.read_text(encoding="utf-8").splitlines():
        try:
            sample = json.loads(line)
            sample["_t"] = datetime.fromisoformat(sample["ts"])
            samples.append(sample)
        except (ValueError, KeyError, TypeError):
            skipped += 1
    return samples, skipped


def percentile(values, p):
    """Nearest-rank percentile: the smallest value that p% of samples are at or below."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(p / 100 * len(ordered)))
    return ordered[rank - 1]


def find_incidents(name, mine):
    """Group consecutive failed probes. Only runs of ALERT_AFTER or more count as incidents;
    "recovered" is the first passing probe afterwards (None while still failing)."""
    found, run = [], []
    for s in mine + [None]:
        if s is not None and not s["ok"]:
            run.append(s)
            continue
        if len(run) >= ALERT_AFTER:
            found.append({"name": name, "start": run[0]["ts"], "recovered": s["ts"] if s else None,
                          "failed_probes": len(run), "error": run[-1]["error"]})
        run = []
    return found


def daily(mine, now, days=14):
    """Availability per Bangkok calendar day for the last `days` days (None = no probes)."""
    buckets = {}
    for s in mine:
        day = s["_t"].astimezone(BANGKOK).date()
        good, total = buckets.get(day, (0, 0))
        buckets[day] = (good + bool(s["ok"]), total + 1)
    today = now.astimezone(BANGKOK).date()
    out = []
    for offset in range(days - 1, -1, -1):
        day = today - timedelta(days=offset)
        good, total = buckets.get(day, (0, 0))
        out.append({"date": day.isoformat(), "samples": total, "availability": good / total if total else None})
    return out


def summarize(endpoint, samples, now, window_days):
    since = now - timedelta(days=window_days)
    mine = sorted((s for s in samples if s["name"] == endpoint["name"] and s["_t"] >= since), key=lambda s: s["_t"])
    total = len(mine)
    good = sum(1 for s in mine if s["ok"])
    fast = sum(1 for s in mine if s["ok"] and s["ms"] is not None and s["ms"] <= endpoint["slo_latency_ms"])
    latencies = [s["ms"] for s in mine if s["ok"] and s["ms"] is not None]

    slo = endpoint["slo_availability"]
    allowed_failures = (1 - slo) * total  # the error budget, counted in probes
    failures = total - good
    budget_left = None if total == 0 else (1 - failures / allowed_failures if allowed_failures else (1.0 if failures == 0 else -1.0))

    streak = 0
    for s in reversed(mine):
        if s["ok"]:
            break
        streak += 1

    return {
        "name": endpoint["name"],
        "url": endpoint["url"],
        "note": endpoint.get("note", ""),
        "samples": total,
        "since": mine[0]["ts"] if mine else None,
        "availability": good / total if total else None,
        "slo_availability": slo,
        "latency_sli": fast / total if total else None,
        "slo_latency_ms": endpoint["slo_latency_ms"],
        "p50_ms": percentile(latencies, 50),
        "p95_ms": percentile(latencies, 95),
        "failures": failures,
        "allowed_failures": round(allowed_failures, 2),
        "error_budget_remaining": budget_left,
        "consecutive_failures": streak,
        "new_incident": streak == ALERT_AFTER,
        "incidents": find_incidents(endpoint["name"], mine),
        "daily": daily(mine, now),
        "last": {k: mine[-1][k] for k in ("ts", "ok", "status", "ms", "error")} if mine else None,
        "points": [{"ts": s["ts"], "ok": s["ok"], "ms": s["ms"]} for s in mine],
    }


# ----------------------------------------------------------------------------- HTML

def pct(value, digits=2):
    return "—" if value is None else f"{value * 100:.{digits}f}%"


def local(ts):
    return datetime.fromisoformat(ts).astimezone(BANGKOK).strftime("%d %b %H:%M")


def chart(points, slo_ms, width=640, height=130):
    """Inline SVG: successful probes as a latency line, failures as red marks on top."""
    if not points:
        return '<p class="empty">No samples yet.</p>'
    times = [datetime.fromisoformat(p["ts"]).timestamp() for p in points]
    t0, t1 = min(times), max(times)
    span = (t1 - t0) or 1
    top = max([slo_ms * 1.3] + [p["ms"] for p in points if p["ok"] and p["ms"]])
    pad_l, pad_r, pad_t, pad_b = 46, 8, 14, 20

    def x(t):
        return pad_l + (t - t0) / span * (width - pad_l - pad_r)

    def y(ms):
        return pad_t + (1 - min(ms, top) / top) * (height - pad_t - pad_b)

    line = " ".join(f"{x(t):.1f},{y(p['ms']):.1f}" for t, p in zip(times, points) if p["ok"] and p["ms"] is not None)
    dots = []
    for t, p in zip(times, points):
        label = html.escape(f"{local(p['ts'])} · {'OK' if p['ok'] else 'FAILED'} · {p['ms']} ms")
        if p["ok"]:
            cls = "slow" if p["ms"] > slo_ms else "fast"
            dots.append(f'<circle class="{cls}" cx="{x(t):.1f}" cy="{y(p["ms"]):.1f}" r="3"><title>{label}</title></circle>')
        else:
            dots.append(f'<rect class="fail" x="{x(t) - 2:.1f}" y="2" width="4" height="10"><title>{label}</title></rect>')
    slo_y = y(slo_ms)
    return f"""<svg viewBox="0 0 {width} {height}" role="img" aria-label="Latency per probe">
<line class="base" x1="{pad_l}" x2="{width - pad_r}" y1="{height - pad_b}" y2="{height - pad_b}"/>
<line class="slo" x1="{pad_l}" x2="{width - pad_r}" y1="{slo_y:.1f}" y2="{slo_y:.1f}"/>
<text class="axis" x="{pad_l - 6}" y="{slo_y + 4:.1f}" text-anchor="end">{slo_ms / 1000:g}s</text>
<text class="axis" x="{pad_l - 6}" y="{pad_t + 4}" text-anchor="end">{top / 1000:.0f}s</text>
<text class="axis" x="{pad_l}" y="{height - 4}">{local(points[0]['ts'])}</text>
<text class="axis" x="{width - pad_r}" y="{height - 4}" text-anchor="end">{local(points[-1]['ts'])}</text>
<polyline class="lat" points="{line}"/>{''.join(dots)}</svg>"""


def strip(days, slo):
    cells = []
    for d in days:
        a = d["availability"]
        cls = "none" if a is None else "good" if a >= slo else "warn" if a >= 0.9 else "bad"
        label = f"{d['date']}: " + ("no data" if a is None else f"{a * 100:.1f}% of {d['samples']} probes")
        cells.append(f'<i class="{cls}" title="{html.escape(label)}"></i>')
    return f'<div class="days" aria-label="Daily availability, last {len(days)} days">{"".join(cells)}</div><p class="days-cap">Last {len(days)} days (one block per day, UTC+7)</p>'


def duration(start, end, now):
    stop = datetime.fromisoformat(end) if end else now
    minutes = round((stop - datetime.fromisoformat(start)).total_seconds() / 60)
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"


ONGOING = '<b class="miss">ongoing</b>'


def incident_log(summaries, now):
    rows = sorted((i for s in summaries for i in s["incidents"]), key=lambda i: i["start"], reverse=True)
    if not rows:
        return '<p class="empty">No incidents recorded in this window (an incident = 2+ failed probes in a row).</p>'
    body = "".join(
        f"<tr><td>{html.escape(i['name'])}</td><td>{local(i['start'])}</td>"
        f"<td>{local(i['recovered']) if i['recovered'] else ONGOING}</td>"
        f"<td>{duration(i['start'], i['recovered'], now)}</td><td>{i['failed_probes']}</td>"
        f"<td>{html.escape(i['error'] or '')}</td></tr>" for i in rows)
    return ("<div class=\"tablewrap\"><table><thead><tr><th>Endpoint</th><th>Started</th><th>Recovered</th><th>Duration (approx.)</th>"
            f"<th>Failed probes</th><th>Last error</th></tr></thead><tbody>{body}</tbody></table></div>"
            "<p class=\"days-cap\">Duration is measured between probes, so it can be off by up to one probe interval.</p>")


def card(s):
    last = s["last"]
    if last is None:
        state, state_cls = "NO DATA", "nodata"
    elif last["ok"]:
        state, state_cls = "UP", "up"
    else:
        state, state_cls = "DOWN", "down"
    budget = s["error_budget_remaining"]
    if budget is None:
        budget_text, budget_w, budget_cls = "—", 0, "ok"
    else:
        budget_text = "exhausted" if budget <= 0 else pct(budget, 0) + " left"
        budget_w = max(0, min(1, budget)) * 100
        budget_cls = "ok" if budget > 0.5 else "warn" if budget > 0 else "bad"
    avail_ok = s["availability"] is not None and s["availability"] >= s["slo_availability"]
    lat_ok = s["latency_sli"] is not None and s["latency_sli"] >= s["slo_availability"]
    error = f'<p class="err">Last error: {html.escape(last["error"])}</p>' if last and last["error"] else ""
    return f"""<article class="card">
<header><h2>{html.escape(s['name'])}</h2><span class="pill {state_cls}">{state}</span></header>
<p class="url"><a href="{html.escape(s['url'])}" rel="noopener" target="_blank">{html.escape(s['url'])}</a></p>
<div class="stats">
 <div><span>Availability</span><b class="{'good' if avail_ok else 'miss'}">{pct(s['availability'])}</b><small>SLO {pct(s['slo_availability'], 1)}</small></div>
 <div><span>Under {s['slo_latency_ms'] / 1000:g}s</span><b class="{'good' if lat_ok else 'miss'}">{pct(s['latency_sli'], 1)}</b><small>latency SLI</small></div>
 <div><span>p50 / p95</span><b>{s['p50_ms'] or '—'} / {s['p95_ms'] or '—'}</b><small>ms, successful probes</small></div>
 <div><span>Probes</span><b>{s['samples']}</b><small>{s['failures']} failed</small></div>
</div>
<div class="budget"><span>Error budget: {s['failures']} of {s['allowed_failures']:g} allowed failures used — <b>{budget_text}</b></span>
 <div class="bar"><i class="{budget_cls}" style="width:{budget_w:.0f}%"></i></div></div>
{strip(s['daily'], s['slo_availability'])}
{chart(s['points'], s['slo_latency_ms'])}
<p class="note">{html.escape(s['note'])}</p>{error}
</article>"""


CSS = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#16202c;--muted:#5d6b7c;--line:#e2e6eb;--ok:#1b8a5a;--warn:#b7791f;--bad:#c53030;--accent:#2b6cb0}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1080px;margin:auto;padding:28px 18px 60px}h1{font-size:26px;margin:0 0 4px}.lead{color:var(--muted);margin:0 0 18px}
.summary{display:flex;flex-wrap:wrap;gap:10px;margin:0 0 20px}.summary div{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px}
.summary b{display:block;font-size:20px}.summary span{color:var(--muted);font-size:13px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(460px,1fr));gap:16px}@media(max-width:520px){.grid{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px}
.card header{display:flex;justify-content:space-between;align-items:center}.card h2{font-size:18px;margin:0}
.pill{font-size:12px;font-weight:700;padding:3px 10px;border-radius:999px;color:#fff}.up{background:var(--ok)}.down{background:var(--bad)}.nodata{background:var(--muted)}
.url{margin:2px 0 10px;font-size:13px;word-break:break-all}.url a{color:var(--accent)}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-bottom:10px}@media(max-width:520px){.stats{grid-template-columns:1fr 1fr}}
.stats span,.stats small{display:block;color:var(--muted);font-size:12px}.stats b{font-size:17px}.good{color:var(--ok)}.miss{color:var(--bad)}
.budget{font-size:13px;color:var(--muted);margin-bottom:8px}.bar{height:8px;background:var(--line);border-radius:6px;overflow:hidden;margin-top:4px}
.bar i{display:block;height:100%}.bar .ok{background:var(--ok)}.bar .warn{background:var(--warn)}.bar .bad{background:var(--bad)}
svg{width:100%;height:auto;display:block}line.base{stroke:var(--line)}.slo{stroke:var(--warn);stroke-dasharray:4 4}
.lat{fill:none;stroke:#90a4ba;stroke-width:1.2}.fast{fill:var(--accent)}.slow{fill:var(--warn)}.fail{fill:var(--bad)}.axis{font-size:10px;fill:var(--muted)}
.note{font-size:13px;color:var(--muted);margin:8px 0 0}.err{font-size:13px;color:var(--bad);margin:4px 0 0}.empty{color:var(--muted)}
section.method{margin-top:26px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:6px 20px 14px;font-size:14px}
.stale{background:#fff4e5;border:1px solid var(--warn);color:#7a4a00;border-radius:10px;padding:10px 14px;margin:0 0 16px}section.method h2{font-size:17px}section.method li{margin:3px 0}
.days{display:flex;gap:3px;margin:6px 0 0}.days i{flex:1;height:16px;border-radius:3px;background:var(--line)}
.days .good{background:var(--ok)}.days .warn{background:var(--warn)}.days .bad{background:var(--bad)}.days-cap{font-size:11px;color:var(--muted);margin:2px 0 8px}
.tablewrap{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line)}th{color:var(--muted);font-weight:600}code{background:#eef1f5;padding:1px 5px;border-radius:4px}
"""


def render(summaries, now, window_days, skipped):
    up = sum(1 for s in summaries if s["last"] and s["last"]["ok"])
    meeting = sum(1 for s in summaries if s["availability"] is not None and s["availability"] >= s["slo_availability"])
    total = sum(s["samples"] for s in summaries)
    since = min((s["since"] for s in summaries if s["since"]), default=None)
    skipped_note = f"<li>{skipped} unreadable history line(s) were skipped.</li>" if skipped else ""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Service health &amp; SLOs</title><style>{CSS}</style></head><body><main>
<h1>Service health &amp; SLOs</h1>
<p class="lead">Synthetic checks of projects I've built, measured from outside like a user. Updated {now.astimezone(BANGKOK).strftime('%d %b %Y %H:%M')} (UTC+7).</p>
<p id="stale" class="stale" data-generated="{now.isoformat(timespec='seconds')}" hidden></p>
<div class="summary">
 <div><b>{up}/{len(summaries)}</b><span>up at last check</span></div>
 <div><b>{meeting}/{len(summaries)}</b><span>meeting availability SLO</span></div>
 <div><b>{total}</b><span>probes in the last {window_days} days</span></div>
 <div><b>{local(since) if since else '—'}</b><span>data since</span></div>
</div>
<div class="grid">{''.join(card(s) for s in summaries)}</div>
<section class="method"><h2>Incident log</h2>{incident_log(summaries, now)}</section>
<section class="method"><h2>How this is measured</h2><ul>
<li>A GitHub Actions job requests each URL about every 30 minutes (GitHub may delay scheduled runs). A probe passes only if the status is 200 and, for health endpoints, the JSON body says the service is healthy.</li>
<li><b>Availability SLI</b> = passed probes ÷ all probes. <b>Latency SLI</b> = probes that passed <i>and</i> answered under the threshold ÷ all probes, judged against the same target.</li>
<li><b>Error budget</b> = (1 − SLO) × probes: how many failures the target allows. With few samples, a single failure can use all of it.</li>
<li>An incident is flagged after {ALERT_AFTER} failed probes in a row, once per incident, so a single blip does not page anyone.</li>
<li>Limits: one probe location, one request per run, so short outages between runs are missed. Probes on a sleeping free-tier service measure cold starts.</li>{skipped_note}
</ul></section></main>
<script>
// The page is static, so the browser checks its own age: if the probe job stops,
// visitors see that the numbers are old instead of trusting them.
(function () {{
  var el = document.getElementById("stale");
  var minutes = (Date.now() - Date.parse(el.dataset.generated)) / 60000;
  if (minutes > {STALE_AFTER_MIN}) {{
    el.textContent = "Data is " + Math.round(minutes / 60 * 10) / 10 + " hours old. The probe job may have stopped, so these numbers may not reflect current health.";
    el.hidden = false;
  }}
}})();
</script></body></html>"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoints", default="endpoints.json")
    parser.add_argument("--history", default="data/history.jsonl")
    parser.add_argument("--out", default="site")
    parser.add_argument("--window-days", type=int, default=30)
    parser.add_argument("--fail-on-new-incident", action="store_true",
                        help="exit 1 when an endpoint has just reached the incident threshold (for CI alerting)")
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc)
    samples, skipped = read_history(args.history)
    summaries = [summarize(e, samples, now, args.window_days) for e in load_endpoints(args.endpoints)]

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text(render(summaries, now, args.window_days, skipped), encoding="utf-8")
    public = [{k: v for k, v in s.items() if k != "points"} for s in summaries]
    (out / "data.json").write_text(json.dumps({"generated": now.isoformat(timespec="seconds"), "endpoints": public}, indent=2), encoding="utf-8")

    for s in summaries:
        print(f"{s['name']:<24} avail {pct(s['availability'])}  p95 {s['p95_ms']} ms  budget {s['error_budget_remaining']}")
    incidents = [s["name"] for s in summaries if s["new_incident"]]
    if incidents:
        print("NEW INCIDENT:", ", ".join(incidents))
        if args.fail_on_new_incident:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

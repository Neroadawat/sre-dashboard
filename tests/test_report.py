import json
from datetime import datetime, timedelta, timezone

import pytest

import report

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
EP = {"name": "API", "url": "https://example.test/health", "slo_availability": 0.99, "slo_latency_ms": 1000}


def sample(minutes_ago, ok=True, ms=200, name="API"):
    t = NOW - timedelta(minutes=minutes_ago)
    return {"ts": t.isoformat(), "_t": t, "name": name, "ok": ok, "status": 200 if ok else 500, "ms": ms,
            "error": None if ok else "HTTP 500"}


def test_percentile_nearest_rank():
    values = list(range(1, 101))
    assert report.percentile(values, 50) == 50
    assert report.percentile(values, 95) == 95
    assert report.percentile([7], 95) == 7
    assert report.percentile([], 50) is None


def test_availability_latency_sli_and_error_budget():
    # 200 probes: 2 failures, 10 slow successes
    samples = [sample(i, ms=1500 if i < 10 else 200) for i in range(198)] + [sample(500, ok=False), sample(501, ok=False)]
    s = report.summarize(EP, samples, NOW, window_days=30)
    assert s["samples"] == 200 and s["failures"] == 2
    assert s["availability"] == pytest.approx(0.99)
    assert s["latency_sli"] == pytest.approx(188 / 200)
    assert s["allowed_failures"] == 2.0           # (1 - 0.99) * 200
    assert s["error_budget_remaining"] == pytest.approx(0.0)  # budget fully used


def test_budget_untouched_when_no_failures():
    s = report.summarize(EP, [sample(i) for i in range(50)], NOW, 30)
    assert s["error_budget_remaining"] == 1.0


def test_failure_with_tiny_budget_counts_as_exhausted():
    s = report.summarize(EP, [sample(0, ok=False)], NOW, 30)  # allowed = 0.01 failures
    assert s["error_budget_remaining"] < 0


def test_window_excludes_old_samples_and_other_endpoints():
    samples = [sample(0), sample(60 * 24 * 40, ok=False), sample(0, ok=False, name="Other")]
    s = report.summarize(EP, samples, NOW, 30)
    assert s["samples"] == 1 and s["availability"] == 1.0


def test_incident_flagged_once_at_threshold():
    first = report.summarize(EP, [sample(60), sample(30, ok=False)], NOW, 30)
    second = report.summarize(EP, [sample(60), sample(30, ok=False), sample(0, ok=False)], NOW, 30)
    third = report.summarize(EP, [sample(90), sample(60, ok=False), sample(30, ok=False), sample(0, ok=False)], NOW, 30)
    assert (first["new_incident"], second["new_incident"], third["new_incident"]) == (False, True, False)
    assert third["consecutive_failures"] == 3


def test_corrupt_history_lines_are_skipped(tmp_path):
    good = {k: v for k, v in sample(0).items() if k != "_t"}
    path = tmp_path / "h.jsonl"
    path.write_text(json.dumps(good) + "\n{not json\n" + json.dumps({"no_ts": 1}) + "\n", encoding="utf-8")
    samples, skipped = report.read_history(path)
    assert len(samples) == 1 and skipped == 2


def test_end_to_end_writes_valid_site(tmp_path):
    endpoints = tmp_path / "endpoints.json"
    endpoints.write_text(json.dumps({"endpoints": [dict(EP, name='<script>x</script>')]}), encoding="utf-8")
    history = tmp_path / "h.jsonl"
    rec = {k: v for k, v in sample(0, ok=False).items() if k != "_t"}
    rec["name"] = "<script>x</script>"
    rec["ts"] = datetime.now(timezone.utc).isoformat()
    history.write_text(json.dumps(rec) + "\n", encoding="utf-8")
    out = tmp_path / "site"
    code = report.main(["--endpoints", str(endpoints), "--history", str(history), "--out", str(out)])
    page = (out / "index.html").read_text(encoding="utf-8")
    data = json.loads((out / "data.json").read_text(encoding="utf-8"))  # must be strict JSON
    assert code == 0
    assert "<script>x</script>" not in page and "&lt;script&gt;" in page  # names are escaped
    assert data["endpoints"][0]["failures"] == 1


def test_incidents_need_two_failures_in_a_row_and_track_recovery():
    mine = [sample(100), sample(90, ok=False), sample(80),                       # blip: not an incident
            sample(70, ok=False), sample(60, ok=False), sample(50, ok=False),    # incident, 3 failed probes
            sample(40), sample(20, ok=False), sample(10, ok=False)]              # ongoing incident
    found = report.find_incidents("API", mine)
    assert [(i["failed_probes"], i["recovered"] is not None) for i in found] == [(3, True), (2, False)]
    assert found[0]["recovered"] == mine[6]["ts"]


def test_daily_availability_buckets_by_bangkok_day():
    # NOW is 19:00 in Bangkok; a probe 20 hours earlier falls on the previous Bangkok day
    mine = [sample(60 * 20, ok=False), sample(30), sample(0, ok=False)]
    days = report.daily(mine, NOW, days=3)
    assert [d["date"] for d in days] == ["2026-12-02", "2026-12-03", "2026-12-04"]
    assert [d["samples"] for d in days] == [0, 1, 2]
    assert days[0]["availability"] is None and days[1]["availability"] == 0.0 and days[2]["availability"] == 0.5


def test_page_shows_incident_log(tmp_path):
    endpoints = tmp_path / "e.json"
    endpoints.write_text(json.dumps({"endpoints": [EP]}), encoding="utf-8")
    now = datetime.now(timezone.utc)
    lines = [dict(ts=(now - timedelta(minutes=m)).isoformat(), name="API", ok=False, status=None, ms=30000,
                  error="TimeoutError: timed out") for m in (60, 30)]
    (tmp_path / "h.jsonl").write_text("\n".join(json.dumps(l) for l in lines) + "\n", encoding="utf-8")
    code = report.main(["--endpoints", str(endpoints), "--history", str(tmp_path / "h.jsonl"),
                        "--out", str(tmp_path / "site"), "--fail-on-new-incident"])
    page = (tmp_path / "site" / "index.html").read_text(encoding="utf-8")
    assert code == 1                                  # new incident -> CI run goes red
    assert "Incident log" in page and "ongoing" in page and "TimeoutError" in page


def test_page_carries_its_generation_time_for_the_staleness_banner(tmp_path):
    endpoints = tmp_path / "e.json"
    endpoints.write_text(json.dumps({"endpoints": [EP]}), encoding="utf-8")
    report.main(["--endpoints", str(endpoints), "--history", str(tmp_path / "none.jsonl"), "--out", str(tmp_path / "site")])
    page = (tmp_path / "site" / "index.html").read_text(encoding="utf-8")
    assert 'id="stale"' in page and "data-generated=" in page and f"> {report.STALE_AFTER_MIN})" in page

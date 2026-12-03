"""Synthetic probe: request each endpoint once and append one JSON line per result.

Uses only the Python standard library so the scheduled job needs no installs.
"""
import argparse
import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

USER_AGENT = "sre-dashboard-probe/1.0 (+synthetic uptime check)"
MAX_BODY_BYTES = 64 * 1024  # health responses are tiny; never read a whole page into memory


def load_endpoints(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))["endpoints"]


def check(endpoint, opener=urllib.request.urlopen, clock=time.perf_counter):
    """Return one result dict. A probe is "ok" only if the status (and body, when
    configured) is what a healthy service returns; it never raises."""
    result = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "name": endpoint["name"],
        "ok": False,
        "status": None,
        "ms": None,
        "error": None,
    }
    started = clock()
    try:
        request = urllib.request.Request(endpoint["url"], headers={"User-Agent": USER_AGENT})
        with opener(request, timeout=endpoint.get("timeout_s", 30)) as response:
            body = response.read(MAX_BODY_BYTES)
            result["status"] = response.status
            healthy = response.status == endpoint.get("expect_status", 200)
            expected = endpoint.get("expect_json")
            if healthy and expected:
                data = json.loads(body)
                healthy = all(data.get(key) == value for key, value in expected.items())
                if not healthy:
                    result["error"] = "unexpected response body"
            result["ok"] = healthy
    except urllib.error.HTTPError as error:  # 4xx/5xx
        result["status"] = error.code
        result["error"] = f"HTTP {error.code}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
        reason = getattr(error, "reason", error)
        result["error"] = f"{type(error).__name__}: {reason}"[:160]
    result["ms"] = round((clock() - started) * 1000)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoints", default="endpoints.json")
    parser.add_argument("--history", default="data/history.jsonl")
    args = parser.parse_args(argv)

    history = Path(args.history)
    history.parent.mkdir(parents=True, exist_ok=True)
    results = [check(endpoint) for endpoint in load_endpoints(args.endpoints)]
    with history.open("a", encoding="utf-8") as file:
        for result in results:
            file.write(json.dumps(result, ensure_ascii=False) + "\n")

    for r in results:
        state = "UP  " if r["ok"] else "DOWN"
        print(f"{state} {r['ms']:>6} ms  {r['status']}  {r['name']}  {r['error'] or ''}")
    return 0  # alerting is decided by report.py from the whole history, not one sample


if __name__ == "__main__":
    raise SystemExit(main())

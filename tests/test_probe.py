import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from probe import check


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        routes = {
            "/ok": (200, {"status": "ok"}),
            "/wrong-body": (200, {"status": "degraded"}),
            "/error": (500, {"detail": "boom"}),
        }
        if self.path == "/slow":
            time.sleep(1.5)
        code, body = routes.get(self.path, (200, {"status": "ok"}))
        payload = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def base_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def endpoint(url, **extra):
    return {"name": "svc", "url": url, "timeout_s": 5, **extra}


def test_healthy_json_passes_and_records_latency(base_url):
    r = check(endpoint(base_url + "/ok", expect_json={"status": "ok"}))
    assert r["ok"] and r["status"] == 200 and r["error"] is None and r["ms"] >= 0


def test_200_with_unhealthy_body_fails(base_url):
    r = check(endpoint(base_url + "/wrong-body", expect_json={"status": "ok"}))
    assert not r["ok"] and r["status"] == 200 and r["error"] == "unexpected response body"


def test_http_500_fails_with_status(base_url):
    r = check(endpoint(base_url + "/error"))
    assert not r["ok"] and r["status"] == 500 and r["error"] == "HTTP 500"


def test_timeout_fails_without_raising(base_url):
    r = check(endpoint(base_url + "/slow", timeout_s=0.3))
    assert not r["ok"] and r["status"] is None and "timed out" in r["error"].lower()


def test_connection_refused_fails_without_raising():
    r = check(endpoint("http://127.0.0.1:9/"))
    assert not r["ok"] and r["error"]

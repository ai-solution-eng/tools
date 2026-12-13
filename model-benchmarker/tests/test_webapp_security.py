"""Security hardening for the webapp (AEGIS wave 2026-12-10): response
security headers on every response, the BENCH_REQUIRE_AUTH fail-closed
switch, and the cloud-metadata / link-local target refusal in
validate_target (loopback and private ranges must stay allowed)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from model_benchmarker.webapp import runner as R  # noqa: E402
from model_benchmarker.webapp.app import _SECURITY_CSP, create_app  # noqa: E402

_KEY_VARS = ("BENCH_API_KEYS", "MCP_API_KEYS", "BENCH_API_KEYS_FILE", "MCP_API_KEYS_FILE")


def _call(app, method, path, headers=None, body=None):
    """Invoke the assembled ASGI app directly (same call path uvicorn
    uses, no socket). Returns (status, body, response-headers)."""
    path_part, _, query_part = path.partition("?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "method": method,
        "path": path_part,
        "raw_path": path.encode(),
        "query_string": query_part.encode(),
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 80),
    }
    status_box = {}
    header_box = {}
    parts = []

    async def receive():
        return {"type": "http.request", "body": body or b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            status_box["status"] = message["status"]
            header_box["headers"] = {k.decode(): v.decode() for k, v in message["headers"]}
        elif message["type"] == "http.response.body":
            parts.append(message.get("body", b""))

    asyncio.run(app(scope, receive, send))
    return status_box.get("status", 0), b"".join(parts), header_box.get("headers", {})


@pytest.fixture()
def open_app(monkeypatch, tmp_path):
    """A keyless app in its DEFAULT mode: BENCH_REQUIRE_AUTH unset, so the
    historical gated-open local-development behavior applies."""
    for var in (*_KEY_VARS, "BENCH_REQUIRE_AUTH"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("BENCH_WORK_DIR", str(tmp_path / "w"))
    return create_app(str(tmp_path / "w"))


def _assert_security_headers(headers):
    # Exactly the five headers the DAST finding names (AEGIS-DAST-001).
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("x-frame-options") == "DENY"
    assert headers.get("referrer-policy") == "no-referrer"
    assert headers.get("content-security-policy") == _SECURITY_CSP
    assert headers.get("permissions-policy") == "camera=(), microphone=(), geolocation=()"


# ---------------------------------------------------------------------------
# response security headers (DAST AEGIS-DAST-001)
# ---------------------------------------------------------------------------


def test_security_headers_on_public_page(open_app):
    status, _, headers = _call(open_app, "GET", "/")
    assert status == 200
    _assert_security_headers(headers)


def test_security_headers_on_404(open_app):
    status, _, headers = _call(open_app, "GET", "/no-such-page")
    assert status == 404
    _assert_security_headers(headers)


def test_security_headers_on_the_gate_401(monkeypatch, tmp_path):
    """The 401 an unauthenticated API client gets is synthesized by the fleet
    gate OUTSIDE the FastAPI app, so _GatedApp has to decorate it; a prober
    sees this response first."""
    for var in _KEY_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("BENCH_REQUIRE_AUTH", raising=False)
    monkeypatch.setenv("BENCH_API_KEYS", "test-key-1")
    monkeypatch.setenv("BENCH_WORK_DIR", str(tmp_path / "w"))
    app = create_app(str(tmp_path / "w"))
    status, _, headers = _call(app, "POST", "/api/runs")  # gated, no key
    assert status == 401
    _assert_security_headers(headers)


def test_security_headers_on_the_unlock_redirect(monkeypatch, tmp_path):
    """A browser navigation without the key gets the synthesized 302 to
    /unlock -- that response must carry the headers too."""
    for var in _KEY_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("BENCH_REQUIRE_AUTH", raising=False)
    monkeypatch.setenv("BENCH_API_KEYS", "test-key-1")
    monkeypatch.setenv("BENCH_WORK_DIR", str(tmp_path / "w"))
    app = create_app(str(tmp_path / "w"))
    status, _, headers = _call(app, "GET", "/benchmark/chat", headers={"accept": "text/html"})
    assert status == 302
    assert headers["location"].startswith("/unlock?next=")
    _assert_security_headers(headers)


def test_security_headers_survive_the_auth_stack(monkeypatch, tmp_path):
    """A keyed response (through the fleet gate + the cookie bridge) still
    carries the headers -- the middleware sits inside the auth wrapper."""
    for var in _KEY_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("BENCH_API_KEYS", "test-key-1")
    monkeypatch.setenv("BENCH_WORK_DIR", str(tmp_path / "w"))
    app = create_app(str(tmp_path / "w"))
    status, _, headers = _call(app, "GET", "/benchmark/chat", headers={"X-API-Key": "test-key-1"})
    assert status == 200
    _assert_security_headers(headers)


# ---------------------------------------------------------------------------
# BENCH_REQUIRE_AUTH fail-closed switch (AEGIS-LLM-005)
# ---------------------------------------------------------------------------


def test_require_auth_without_keys_refuses_to_start(monkeypatch, tmp_path):
    for value in ("1", "true", "yes", "on"):
        for var in _KEY_VARS:
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("BENCH_REQUIRE_AUTH", value)
        monkeypatch.setenv("BENCH_WORK_DIR", str(tmp_path / "w"))
        with pytest.raises(RuntimeError, match="BENCH_API_KEYS"):
            create_app(str(tmp_path / "w"))


def test_require_auth_falsy_or_unset_keeps_default(monkeypatch, tmp_path):
    """The switch is opt-in: unset and falsy spellings keep today's
    gated-open local-development behavior (no raise)."""
    for value in ("0", "false", "no", "off", ""):
        for var in _KEY_VARS:
            monkeypatch.delenv(var, raising=False)
        if value:
            monkeypatch.setenv("BENCH_REQUIRE_AUTH", value)
        else:
            monkeypatch.delenv("BENCH_REQUIRE_AUTH", raising=False)
        monkeypatch.setenv("BENCH_WORK_DIR", str(tmp_path / "w"))
        app = create_app(str(tmp_path / "w"))  # must NOT raise
        status, _, _ = _call(app, "GET", "/healthz")
        assert status == 200


def test_require_auth_satisfied_by_configured_keys(monkeypatch, tmp_path):
    for var in _KEY_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("BENCH_API_KEYS", "test-key-1")
    monkeypatch.setenv("BENCH_REQUIRE_AUTH", "1")
    monkeypatch.setenv("BENCH_WORK_DIR", str(tmp_path / "w"))
    app = create_app(str(tmp_path / "w"))  # keys present -> the gate can be on
    status, _, _ = _call(app, "GET", "/healthz")
    assert status == 200


def test_status_payload_reports_require_auth(monkeypatch, tmp_path):
    for var in _KEY_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("BENCH_API_KEYS", "test-key-1")
    monkeypatch.setenv("BENCH_REQUIRE_AUTH", "1")
    monkeypatch.setenv("BENCH_WORK_DIR", str(tmp_path / "w"))
    app = create_app(str(tmp_path / "w"))
    status, body, _ = _call(app, "GET", "/api/status")
    assert status == 200
    assert json.loads(body)["require_auth"] is True


def test_status_payload_default_is_open(open_app):
    status, body, _ = _call(open_app, "GET", "/api/status")
    assert status == 200
    assert json.loads(body)["require_auth"] is False


# ---------------------------------------------------------------------------
# cloud-metadata / link-local target refusal (SSRF guard)
# ---------------------------------------------------------------------------


def test_validate_target_refuses_metadata_and_link_local():
    bad = [
        "http://169.254.169.254/latest/meta-data/",  # AWS metadata
        "http://169.254.0.1/",  # anywhere in link-local
        "http://[::ffff:169.254.169.254]/",  # IPv4-mapped form
        "http://100.100.100.200/latest/meta-data/",  # Alibaba metadata
        "http://[::ffff:100.100.100.200]/",  # IPv4-mapped form
        "http://[fd00:ec2::254]/",  # Azure metadata (IPv6)
        "http://[fe80::1]/",  # IPv6 link-local
        # libc/browser address rewrites of 169.254.169.254: ipaddress alone
        # rejects all of these, so the guard canonicalizes via inet_aton
        "http://2852039166/",  # bare 32-bit integer
        "http://0xa9fea9fe/",  # hex
        "http://0xa9.254.169.254/",  # mixed hex part
        "http://0251.0376.0251.0376/",  # octal parts
        "http://metadata.google.internal/computeMetadata/v1/",  # GCP metadata
        "http://metadata.google.internal./computeMetadata/v1/",  # trailing dot
        "http://metadata.goog/computeMetadata/v1/",
        "http://instance-data/latest/meta-data/",  # GCP instance-data alias
        "http://INSTANCE-DATA./latest/meta-data/",  # case + trailing dot
        "http://kubernetes.default.svc/",  # the in-cluster API server
    ]
    for url in bad:
        with pytest.raises(R.BenchError, match="refused"):
            R.validate_target(url)


def test_validate_target_keeps_loopback_private_and_public():
    """The refusal is metadata/link-local ONLY: the in-cluster and local
    model servers the app exists to benchmark (and the test suite's
    http://127.0.0.1:<port> launches) must keep working."""
    ok = [
        "http://127.0.0.1:8000/v1",
        "http://[::1]:8000/v1",
        "http://10.0.0.5:8000/v1",
        "http://172.16.3.4:8000/v1",
        "http://172.31.255.255:8000/v1",
        "http://192.168.1.10:8000/v1",
        "https://model.example.com",
        "http://model-a.svc:8000",
        "http://134744072/",  # 8.8.8.8 as a bare integer: canonicalized, allowed
    ]
    for url in ok:
        assert R.validate_target(url) == url


def test_validate_target_reports_bracketed_non_ipv6_as_a_bencherror():
    """Python 3.14 urlsplit raises ValueError for a bracketed host that is not a
    strict IPv6 literal; that must surface as a 400 BenchError, not a 500."""
    for url in ("http://[example.com]/", "http://[0x1]/", "http://[::ffff:0xa9fea9fe]/"):
        with pytest.raises(R.BenchError):
            R.validate_target(url)


def test_origin_of_refuses_metadata_host_too():
    """origin_of validates through validate_target, so the contention
    identity (and target_aliases) cannot launder a metadata host either."""
    with pytest.raises(R.BenchError):
        R.origin_of("http://169.254.169.254/anything")

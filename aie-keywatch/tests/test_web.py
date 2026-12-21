from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from kubernetes.client.rest import ApiException

from aie_keywatch.config import Settings
from aie_keywatch.evaluate import Alert
from aie_keywatch.runner import CheckResult
from aie_keywatch.state import ConfigMapState, FileState
from aie_keywatch.status import build_summary
from aie_keywatch.web import CachedSummary, assess, make_server, public_json, render_html

from .conftest import NOW, make_key

TZ = ZoneInfo("Asia/Kolkata")


def summary(**kw) -> dict:
    base = {
        "version": "0.2.0",
        "checked_at": NOW.isoformat(),
        "keys_total": 11,
        "watched": 11,
        "expired": 0,
        "due_now": 0,
        "soonest_days": 27.1,
        "notified": 0,
        "errors": 0,
    }
    return base | kw


def test_assess_levels() -> None:
    assert assess(None, NOW, 36).level == "waiting"
    assert assess({"checked_at": "garbage"}, NOW, 36).level == "waiting"
    assert assess(summary(), NOW + timedelta(hours=1), 36).level == "ok"
    assert assess(summary(due_now=1), NOW, 36).level == "attention"
    assert assess(summary(expired=2), NOW, 36).level == "attention"
    assert assess(summary(errors=1), NOW, 36).level == "attention"
    assert assess(summary(), NOW + timedelta(hours=40), 36).level == "stale"  # watcher broken


def test_html_escapes_everything_from_the_summary() -> None:
    evil = '<script>alert(1)</script>"><img src=x onerror=1>'
    s = summary(
        keys=[{"model": evil, "project": evil, "status": evil, "key": evil, "days_left": 1}]
    )
    page = render_html(s, NOW, TZ, 36, detail=True)
    assert "<script>" not in page and "onerror=1>" not in page and "&lt;script&gt;" in page


def test_totals_only_by_default_even_if_detail_is_present_in_the_summary() -> None:
    s = summary(
        keys=[
            {"model": "secret-model", "project": "p", "status": "Ready", "key": "k", "days_left": 3}
        ]
    )
    assert "secret-model" not in render_html(s, NOW, TZ, 36, detail=False)
    assert "keys" not in public_json(s, NOW, 36, detail=False)
    assert public_json(s, NOW, 36, detail=True)["keys"][0]["model"] == "secret-model"
    assert "secret-model" in render_html(s, NOW, TZ, 36, detail=True)


def test_page_formats_the_time_in_the_configured_zone() -> None:
    assert "IST" in render_html(summary(), NOW, TZ, 36, detail=False)


def start(provider, detail=False):
    srv = make_server("127.0.0.1", 0, provider, TZ, 36, detail, clock=lambda: NOW)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def fetch(url, method="GET"):
    req = urllib.request.Request(url, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
            return r.status, dict(r.headers), r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode()


def test_server_routes_headers_and_methods() -> None:
    srv, base = start(lambda: summary())
    try:
        code, headers, body = fetch(base + "/?x=1")
        assert code == 200 and "aie-keywatch" in body and "OK" in body
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["Content-Security-Policy"].startswith("default-src 'none'")
        assert headers["Cache-Control"] == "no-store"
        assert fetch(base + "/healthz")[0] == 200 and fetch(base + "/readyz")[0] == 200
        code, _, body = fetch(base + "/api/status")
        assert code == 200 and json.loads(body)["status"] == "ok"
        assert "keys" not in json.loads(body)
        assert fetch(base + "/nope")[0] == 404
        assert fetch(base + "/", method="POST")[0] == 405
        assert fetch(base + "/", method="DELETE")[0] == 405
        assert fetch(base + "/", method="HEAD")[2] == ""
    finally:
        srv.shutdown()
        srv.server_close()


def test_cached_summary_caches_and_survives_a_failing_loader() -> None:
    calls = {"n": 0, "fail": False}

    def loader() -> dict:
        calls["n"] += 1
        if calls["fail"]:
            raise RuntimeError("api down")
        return summary(keys_total=calls["n"])

    c = CachedSummary(loader, ttl=3600)
    assert c.get()["keys_total"] == 1 and c.get()["keys_total"] == 1 and calls["n"] == 1
    c2 = CachedSummary(loader, ttl=0)
    calls["fail"] = True
    assert c2.get() is None  # nothing good yet, but no exception
    calls["fail"] = False
    assert c2.get() is not None
    calls["fail"] = True
    assert c2.get() is not None  # keeps serving the last good value


def test_build_summary_counts_and_detail_gating(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = [make_key("a", 4), make_key("b", 40), make_key("c", -0.5), make_key("old", -9)]
    result = CheckResult(
        keys_total=4, alerts=[Alert(keys[0], 5, 4.0)], sent_to=["email:x***@e.com"]
    )
    s = build_summary(Settings(), keys, result, ["one fetch error"], NOW)
    assert (s["watched"], s["expired"], s["due_now"], s["soonest_days"]) == (3, 1, 1, 4.0)
    assert (s["notified"], s["errors"]) == (1, 1) and "keys" not in s
    assert "@" not in json.dumps(s)  # no email addresses, ever
    monkeypatch.setenv("KEYWATCH_STATUS_DETAIL", "true")
    d = build_summary(Settings(), keys, result, [], NOW)
    assert [k["key"] for k in d["keys"]] == [
        "c",
        "a",
        "b",
    ]  # by expiry; the long-expired one is out
    assert "token" not in json.dumps(d).lower()


def test_file_state_keeps_state_and_summary_separate(tmp_path) -> None:
    f = FileState(str(tmp_path / "state.json"))
    assert f.load_summary() is None
    f.save_summary({"a": 1})
    f.save({"k": 3})
    assert f.load_summary() == {"a": 1} and f.load() == {"k": 3}
    f.summary_path.write_text("not json")
    assert f.load_summary() is None


def test_configmap_saving_state_does_not_erase_the_summary() -> None:
    class Api:
        cm = None

        def read_namespaced_config_map(self, name, ns):
            if self.cm is None:
                raise ApiException(status=404)
            return self.cm

        def replace_namespaced_config_map(self, name, ns, body):
            if self.cm is None:
                raise ApiException(status=404)
            self.cm = body

        def create_namespaced_config_map(self, ns, body):
            self.cm = body

    s = ConfigMapState(Api(), "ns", "aie-keywatch-state")
    assert s.load_summary() is None
    s.save_summary({"watched": 5})
    s.save({"k": 5})
    s.save_summary({"watched": 6})
    assert s.load() == {"k": 5} and s.load_summary() == {"watched": 6}

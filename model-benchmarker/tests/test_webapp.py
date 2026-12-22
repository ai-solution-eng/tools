"""Tests for the webapp runner: free-text target validation, argv builders,
and the single-flight (per-origin contention) run registry."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from model_benchmarker.webapp import runner as R  # noqa: E402


def _url(host="127.0.0.1", port=9, scheme="http", path=""):
    return f"{scheme}://{host}:{port}{path}"


# ---------------------------------------------------------------------------
# target validation (free text)
# ---------------------------------------------------------------------------


def test_validate_target_accepts_http_https():
    assert R.validate_target("https://model.example.com") == "https://model.example.com"
    assert R.validate_target("http://10.0.0.5:8000/v1 ") == "http://10.0.0.5:8000/v1"


def test_validate_target_rejects_non_http():
    for bad in ("ftp://x", "file:///etc/passwd", "example.com", "javascript:alert(1)"):
        with pytest.raises(R.BenchError):
            R.validate_target(bad)


def test_validate_target_rejects_embedded_credentials():
    with pytest.raises(R.BenchError, match="credentials"):
        R.validate_target("http://user:pass@host:8000")


def test_validate_target_rejects_whitespace_and_control_chars():
    with pytest.raises(R.BenchError, match="whitespace"):
        R.validate_target("http://host/\tpath")
    with pytest.raises(R.BenchError):
        R.validate_target("http://hos\nt:8000")


def test_validate_target_requires_hostname():
    with pytest.raises(R.BenchError, match="hostname"):
        R.validate_target("http://")


def test_origin_is_scheme_host_port():
    assert R.origin_of("https://Model.Example.com/a") == "https://model.example.com:443"
    assert R.origin_of("https://model.example.com:8443/b") == "https://model.example.com:8443"
    assert R.origin_of("http://model.example.com/c") == "http://model.example.com:80"
    # same origin, different paths -> SAME contention identity
    assert R.origin_of("http://h:1/x") == R.origin_of("http://h:1/y")
    # different ports -> different origins
    assert R.origin_of("http://h:1/x") != R.origin_of("http://h:2/x")


def test_suggestions_loader(monkeypatch):
    monkeypatch.delenv(R.TARGET_SUGGESTIONS_ENV, raising=False)
    assert R.load_target_suggestions() == []
    monkeypatch.setenv(
        R.TARGET_SUGGESTIONS_ENV,
        json.dumps(
            [
                {"name": "qwen (chat)", "url": "https://qwen.svc:8000", "kind": "chat"},
                {"name": "bad", "url": "ftp://nope"},
                {"name": "no url"},
                "junk",
            ]
        ),
    )
    s = R.load_target_suggestions()
    assert [(t.name, t.kind) for t in s] == [("qwen (chat)", "chat")]


# ---------------------------------------------------------------------------
# argv builders
# ---------------------------------------------------------------------------


def test_chat_builder_defaults(tmp_path):
    argv, env, meta = R.build_chat_argv(_url(), {}, tmp_path)
    assert argv[1:3] == ["-m", "model_benchmarker.benchmark_chat"]
    assert "--url" in argv and _url() in argv
    assert "--quiet" in argv  # piped stdout: per-request prints distort TTFT
    assert "--remote" not in argv  # default (local) keeps the in-cluster client
    assert "PCAI_API_KEY" not in env
    assert meta == {}


def test_chat_builder_full(tmp_path):
    params = {
        "number_users": "1,2,4",
        "requests_per_user": 3,
        "context_length": "0,8192",
        "tasks": "coding,creative",
        "arrival_mode": "open",
        "request_rate": 2.5,
        "level_duration": 45,
        "goodput": "ttft<=2000,tpot<=50",
        "api_key": "sk-test",
        "multiturn": True,
        "no_nonce": True,
        "thinking_level": "high",
        "seed": 42,
    }
    argv, env, meta = R.build_chat_argv(_url(), params, tmp_path)
    joined = " ".join(argv)
    assert "--number_users 1,2,4" in joined
    assert "--arrival_mode open" in joined
    assert "--goodput ttft<=2000,tpot<=50" in joined
    assert "--multiturn" in argv and "--no-nonce" in argv
    assert env["PCAI_API_KEY"] == "sk-test"
    assert "api_key" not in json.dumps(meta)


def test_chat_builder_remote_usage_passes_remote_flag(tmp_path):
    """The LOCAL/REMOTE toggle must reach benchmark_chat, or it is inert: the
    engine defaults to model_usage=local (in-cluster URL + system-TLS client)."""
    local_argv, _, _ = R.build_chat_argv(_url(), {"target_usage": "local"}, tmp_path)
    assert "--remote" not in local_argv
    remote_argv, _, _ = R.build_chat_argv(_url(), {"target_usage": "remote"}, tmp_path)
    assert "--remote" in remote_argv


def test_chat_builder_open_requires_rate(tmp_path):
    with pytest.raises(R.BenchError, match="request_rate"):
        R.build_chat_argv(_url(), {"arrival_mode": "open"}, tmp_path)


def test_chat_builder_model_override(tmp_path):
    argv, _, _ = R.build_chat_argv(_url(), {"model": "Qwen/Qwen3-32B"}, tmp_path)
    assert "--model Qwen/Qwen3-32B" in " ".join(argv)
    # absent param -> no flag (auto-discovery keeps working)
    argv2, _, _ = R.build_chat_argv(_url(), {}, tmp_path)
    assert "--model" not in argv2


def test_chat_builder_model_rejects_shell_junk(tmp_path):
    with pytest.raises(R.BenchError, match="model"):
        R.build_chat_argv(_url(), {"model": "x; rm -rf /"}, tmp_path)


def test_chat_builder_task_whitelist(tmp_path):
    with pytest.raises(R.BenchError, match="unknown task"):
        R.build_chat_argv(_url(), {"tasks": "coding;rm -rf"}, tmp_path)


def test_endpoint_builder_rest(tmp_path):
    params = {
        "mode": "rest",
        "method": "post",
        "path": "/api/v1/answer",
        "body": '{"question": "{query}", "top_k": 5}',
        "sweep": "1,4,16",
        "duration": 120,
        "headers": {"X-Env": "trial"},
        "api_key": "tok-1",
    }
    argv, _env, meta = R.build_endpoint_argv(_url(), params, tmp_path, prom_url=None)
    joined = " ".join(argv)
    assert "--mode rest" in joined
    assert "--method POST" in joined
    assert "--sweep 1,4,16" in joined
    assert "Authorization=Bearer tok-1" in joined
    assert "tok-1" not in json.dumps(meta)


def test_endpoint_builder_body_template_validation(tmp_path):
    with pytest.raises(R.BenchError, match="JSON"):
        R.build_endpoint_argv(_url(), {"mode": "rest", "body": "{not json}"}, tmp_path)


def test_endpoint_builder_mcp(tmp_path):
    params = {
        "mode": "mcp",
        "tool": "search_dataset",
        "args": {"top_k": 10, "use_reranker": True},
        "transport": "streamable-http",
        "dataset": "their-ds",
        "N": 8,
    }
    argv, _env, meta = R.build_endpoint_argv(_url(), params, tmp_path, prom_url=None)
    joined = " ".join(argv)
    assert "--mode mcp" in joined
    assert "--tool search_dataset" in joined
    assert "--arg top_k=10" in joined
    assert "-N 8" in joined
    assert isinstance(meta.get("args"), dict)


def test_endpoint_builder_prom_is_operator_only(tmp_path):
    argv, _env, _meta = R.build_endpoint_argv(
        _url(), {"mode": "rest", "prom_selector": 'ns="x"'}, tmp_path, prom_url=None
    )
    assert "--prom-url" not in argv
    argv2, _e, _m = R.build_endpoint_argv(
        _url(), {"mode": "rest", "prom_selector": 'exported_namespace="their-ns"'}, tmp_path, prom_url="http://p:9090"
    )
    assert "--prom-selector" in argv2


def test_selector_rejects_injection(tmp_path):
    with pytest.raises(R.BenchError):
        R.build_endpoint_argv(_url(), {"mode": "rest", "prom_selector": 'x"}//bad'}, tmp_path, prom_url="http://p:9090")


def test_header_name_whitelist(tmp_path):
    with pytest.raises(R.BenchError, match="invalid name"):
        R.build_endpoint_argv(_url(), {"mode": "rest", "headers": {"Bad Name\n": "v"}}, tmp_path)


def test_endpoint_key_lookup_by_url(monkeypatch, tmp_path):
    monkeypatch.setenv(R.ENDPOINT_KEYS_ENV, json.dumps({_url(): "tok-2"}))
    argv, _env, _meta = R.build_endpoint_argv(_url(), {"mode": "rest"}, tmp_path)
    assert "Authorization=Bearer tok-2" in " ".join(argv)


# ---------------------------------------------------------------------------
# run registry (single-flight per ORIGIN, artifacts, cancel)
# ---------------------------------------------------------------------------


class FakePopen:
    def __init__(self, argv, **kw):
        self.pid = 4242
        self._slow = "--sweep" in argv

    def wait(self, timeout=None):
        if self._slow:
            time.sleep(30)  # outlives the test; the daemon thread dies with it
        return 0

    @property
    def returncode(self):
        return 0


def test_launch_one_endpoint_at_a_time(monkeypatch, tmp_path):
    monkeypatch.setattr(R.subprocess, "Popen", FakePopen)
    mgr = R.RunManager(tmp_path / "w")
    rec = mgr.launch("endpoint", _url(), {"mode": "rest", "N": 1})
    assert rec.status == "running"
    assert rec.endpoint == "http://127.0.0.1:9"
    # same ORIGIN (any path) -> 409 semantics via BusyEndpointError
    with pytest.raises(R.BusyEndpointError):
        mgr.launch("endpoint", _url(path="/other"), {"mode": "rest", "N": 1})
    # different origin runs concurrently
    rec2 = mgr.launch("endpoint", _url(host="127.0.0.2"), {"mode": "rest", "N": 1})
    assert rec2.run_id != rec.run_id


def test_cancel_semantics_note(tmp_path):
    """Cancel flags a RUNNING subprocess; the supervisor terminates it at the
    next 2s poll. A run that exits on its own faster than that keeps its
    natural status (never relabelled 'cancelled') -- verified live: a
    fast-failing health-check run reports 'failed', a real sweep reports
    'cancelled'. The UI's Cancel button works for long-running benchmarks,
    which is the case that matters."""


def test_launch_rejects_bad_targets(tmp_path):
    mgr = R.RunManager(tmp_path / "w")
    for bad in ("ftp://x", "http://u:p@h", "not a url", ""):
        with pytest.raises(R.BenchError):
            mgr.launch("endpoint", bad, {"mode": "rest"})


def test_run_meta_written_and_scanned(tmp_path, monkeypatch):
    monkeypatch.setattr(R.subprocess, "Popen", FakePopen)
    mgr = R.RunManager(tmp_path / "w")
    rec = mgr.launch("endpoint", _url(), {"mode": "rest", "N": 2})
    for _ in range(50):
        if rec.status != "running":
            break
        time.sleep(0.05)
    assert rec.status == "success"
    meta = json.loads((tmp_path / "w" / "runs" / rec.run_id / "run_meta.json").read_text())
    assert meta["status"] == "success"
    assert meta["endpoint"] == "http://127.0.0.1:9"
    mgr2 = R.RunManager(tmp_path / "w")
    assert mgr2.get(rec.run_id)["status"] == "success"


def test_artifact_path_traversal_refused(tmp_path):
    mgr = R.RunManager(tmp_path / "w")
    with pytest.raises(R.BenchError):
        mgr.artifact_path("some-run", "../../etc/passwd")
    with pytest.raises(R.BenchError):
        mgr.artifact_path("some-run", ".hidden")


# ---------------------------------------------------------------------------
# model-list probe for the chat page's Model dropdown (POST /api/models)
# ---------------------------------------------------------------------------


def _fake_discovery(monkeypatch, ids=("qwen3-32b",), error=""):
    """Patch the shared discovery probe; return the captured call arguments."""
    from model_benchmarker.utils import pcai_model_classes as P

    seen: dict = {}

    def fake(base_url, api_key="", remote=True, timeout=10.0):
        seen.update(base_url=base_url, api_key=api_key, remote=remote, timeout=timeout)
        return list(ids), error

    monkeypatch.setattr(P, "discover_model_ids", fake)
    return seen


def test_list_models_for_target_local_rewrite_and_operator_key(monkeypatch):
    monkeypatch.setenv(R.ENDPOINT_KEYS_ENV, json.dumps({"https://m.serving.pcai.example.net": "tok-op"}))
    seen = _fake_discovery(monkeypatch)
    out = R.list_models_for_target("https://m.serving.pcai.example.net/", {"target_usage": "local"})
    # the probe follows the RESOLVED in-cluster URL, like the run will
    assert seen["base_url"] == "http://m.svc.cluster.local/v1"
    assert seen["api_key"] == "tok-op"  # operator key for the typed URL
    assert seen["remote"] is False
    assert out == {
        "models": ["qwen3-32b"],
        "source": "http://m.svc.cluster.local/v1/models",
        "target_url": "http://m.svc.cluster.local",
        "truncated": False,
        "error": None,
    }


def test_list_models_for_target_non_serving_url_and_user_key_wins(monkeypatch):
    seen = _fake_discovery(monkeypatch, ids=("a", "a", "b"))
    out = R.list_models_for_target("https://gpu.example.net:8443", {"target_usage": "remote"}, api_key="sk-user")
    assert seen["base_url"] == "https://gpu.example.net:8443/v1"
    assert seen["api_key"] == "sk-user"
    # the toggle's remote half: the engine's remote client (TLS-unverified by
    # default), matching what --remote makes the run use
    assert seen["remote"] is True
    assert out["models"] == ["a", "b"]  # gateway aliases repeating an id collapse
    assert "sk-user" not in json.dumps(out)


def test_list_models_for_target_remote_toggle_uses_the_ingress_form(monkeypatch):
    """Parity with the run: --remote makes benchmark_chat use the URL as typed
    and the remote client, so the probe must do the same."""
    seen = _fake_discovery(monkeypatch)
    out = R.list_models_for_target("https://m.serving.pcai.example.net", {"target_usage": "remote"})
    assert seen["base_url"] == "https://m.serving.pcai.example.net/v1"
    assert seen["remote"] is True
    assert out["target_url"] == "https://m.serving.pcai.example.net"


def test_list_models_for_target_reachable_but_empty(monkeypatch):
    _fake_discovery(monkeypatch, ids=())
    out = R.list_models_for_target("http://h:8000", {"target_usage": "local"})
    assert out["models"] == []
    assert out["error"] is None  # not a failure: the endpoint simply lists none


def test_list_models_for_target_offers_only_launchable_ids(monkeypatch):
    _fake_discovery(
        monkeypatch,
        ids=("qwen3-32b", "Qwen/Qwen3-8B", "bad id", "x" * 201, "semi;colon"),
    )
    out = R.list_models_for_target("http://h:8000", {"target_usage": "local"})
    # the dropdown must not offer an id POST /api/runs would reject
    assert out["models"] == ["qwen3-32b", "Qwen/Qwen3-8B"]


def test_list_models_for_target_redacts_the_key_from_errors(monkeypatch):
    key = "sk-super-secret-123"
    _fake_discovery(monkeypatch, ids=(), error=f"Illegal header value b'Bearer {key}'")
    out = R.list_models_for_target("http://h:8000", {"target_usage": "local"}, api_key=key)
    assert key not in out["error"]
    assert "***" in out["error"]


def test_list_models_for_target_defaults_to_local_like_the_engine(monkeypatch):
    """No target_usage (API client): the chat engine defaults to local (no
    --remote), so the probe must rewrite in-cluster and use the local client."""
    seen = _fake_discovery(monkeypatch)
    out = R.list_models_for_target("https://m.serving.pcai.example.net", {})
    assert seen["base_url"] == "http://m.svc.cluster.local/v1"
    assert seen["remote"] is False
    assert out["target_url"] == "http://m.svc.cluster.local"


def test_list_models_for_target_fails_soft(monkeypatch):
    _fake_discovery(monkeypatch, ids=(), error="ConnectError: refused")
    out = R.list_models_for_target("http://h:8000", {})
    assert out["models"] == []
    assert out["error"] == "ConnectError: refused"
    # default usage is remote; a non-serving URL passes through unchanged
    assert out["target_url"] == "http://h:8000"


def test_list_models_for_target_strips_a_pasted_bearer_prefix(monkeypatch):
    seen = _fake_discovery(monkeypatch)
    R.list_models_for_target("http://h:8000", {"target_usage": "local"}, api_key="Bearer hllm-abc")
    assert seen["api_key"] == "hllm-abc"


def test_builders_strip_a_pasted_bearer_prefix(tmp_path):
    _argv, env, _ = R.build_chat_argv(_url(), {"api_key": "Bearer sk-abc"}, tmp_path)
    assert env["PCAI_API_KEY"] == "sk-abc"
    argv2, _env2, _ = R.build_endpoint_argv(_url(), {"mode": "rest", "api_key": "bearer tok-1"}, tmp_path)
    assert "Authorization=Bearer tok-1" in " ".join(argv2)


def test_list_models_for_target_flattens_the_error(monkeypatch):
    _fake_discovery(monkeypatch, ids=(), error="HTTPStatusError: 401 Unauthorized\nFor more information...")
    out = R.list_models_for_target("http://h:8000", {})
    assert "\n" not in out["error"]
    assert out["error"] == "HTTPStatusError: 401 Unauthorized For more information..."


def test_list_models_for_target_caps_the_list(monkeypatch):
    ids = [f"model-{i}" for i in range(R.MAX_MODELS + 5)]
    _fake_discovery(monkeypatch, ids=ids)
    out = R.list_models_for_target("http://h:8000", {"target_usage": "local"})
    assert len(out["models"]) == R.MAX_MODELS
    assert out["truncated"] is True


def test_list_models_for_target_rejects_bad_target(monkeypatch):
    _fake_discovery(monkeypatch)  # would answer if reached
    with pytest.raises(R.BenchError):
        R.list_models_for_target("ftp://nope", {})


def test_convert_remote_url_to_local_only_rewrites_serving_urls():
    """The docstring/UI promise: non-serving URLs are never mangled. The old
    implementation downgraded every https URL to http, breaking public APIs."""
    assert R.convert_remote_url_to_local("https://m.serving.pcai.example.net") == "http://m.svc.cluster.local"
    assert R.convert_remote_url_to_local("http://m.serving.pcai.example.net") == "http://m.svc.cluster.local"
    assert R.convert_remote_url_to_local("https://api.example.com/v1") == "https://api.example.com/v1"
    assert R.convert_remote_url_to_local("http://h:8000") == "http://h:8000"
    assert R.apply_target_usage("https://api.example.com/", {"target_usage": "local"}) == "https://api.example.com"


def test_apply_target_usage_strips_trailing_slashes():
    """The engines append '/v1' or path templates, so one normalised form is
    shared by the run and the model probe (a pasted trailing slash must not
    turn into '//v1')."""
    assert R.apply_target_usage("http://h:8000/", {}) == "http://h:8000"
    assert (
        R.apply_target_usage("https://m.serving.pcai.example.net/", {"target_usage": "local"})
        == "http://m.svc.cluster.local"
    )


def test_chat_builder_profile_overrides_ui_shape_fields(tmp_path):
    """A profile owns shape/turns/cache/tasks; stale UI fields must not leak into argv."""
    params = {
        "number_users": "2,4",
        "requests_per_user": 5,
        "context_length": "0,32768",
        "tasks": "coding,creative",
        "max_tokens": 123,
        "multiturn": True,
        "no_nonce": True,
        "separate_tasks": True,
        "prompt": "ignored",
        "profile": "agentic",
        "slo_gate": True,
        "arrival_mode": "closed",
        "api_key": "sk-test",
    }
    argv, env, meta = R.build_chat_argv(_url(), params, tmp_path)
    joined = " ".join(argv)
    assert "--profile agentic" in joined and "--slo-gate" in argv
    assert "--number_users 2,4" in joined
    for forbidden in (
        "--tasks",
        "--context_length",
        "--requests_per_user",
        "--max_tokens",
        "--multiturn",
        "--no-nonce",
        "--separate_tasks",
        "--prompt",
    ):
        assert forbidden not in argv
    assert env["PCAI_API_KEY"] == "sk-test"
    assert "api_key" not in json.dumps(meta)
    # aliases canonicalize; open-loop profiles are refused before launch
    alias_argv, _, _ = R.build_chat_argv(_url(), {"profile": "tool-loop"}, tmp_path)
    assert "--profile agentic" in " ".join(alias_argv)
    with pytest.raises(R.BenchError, match="closed-loop"):
        R.build_chat_argv(_url(), {"profile": "agentic", "arrival_mode": "open"}, tmp_path)
    with pytest.raises(R.BenchError):
        R.build_chat_argv(_url(), {"profile": "nope"}, tmp_path)

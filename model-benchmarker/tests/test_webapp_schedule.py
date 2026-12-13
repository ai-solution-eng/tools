"""Scheduled launches ("start this benchmark at 02:00"): the ISO-8601 parser,
the run registry pending-start waiter, and the POST /api/runs contract.

The waiter is a thread, but every unit test drives it deterministically
through scheduler_tick(now=...): no sleeping on the clock, no races. One test
exercises the real thread end to end.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from model_benchmarker.webapp import runner as R  # noqa: E402
from model_benchmarker.webapp.app import create_app  # noqa: E402


def _url(host: str = "127.0.0.1", port: int = 9, path: str = "") -> str:
    return f"http://{host}:{port}{path}"


def _wait_terminal(rec: R.RunRecord, timeout: float = 5.0) -> None:
    """Let the supervisor thread finish a fake subprocess."""
    deadline = time.monotonic() + timeout
    while rec.status in ("running", R.SCHEDULED_STATUS) and time.monotonic() < deadline:
        time.sleep(0.01)


class FakePopen:
    """A bench CLI that exits 0 at once, recording the argv it was given."""

    launched: ClassVar[list[list[str]]] = []

    def __init__(self, argv: list[str], **kw: object) -> None:
        self.argv = argv
        self.pid = 4242
        self.returncode = 0
        FakePopen.launched.append(argv)

    def wait(self, timeout: float | None = None) -> int:
        return 0


class BlockingPopen:
    """A bench CLI that keeps running until the test releases it: the
    contention case, where the target stays occupied across a scheduled start."""

    release = threading.Event()

    def __init__(self, argv: list[str], **kw: object) -> None:
        self.pid = 4243
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int:
        if BlockingPopen.release.wait(timeout or 5.0):
            return 0
        raise subprocess.TimeoutExpired("bench", timeout or 0)


@pytest.fixture(autouse=True)
def _clean_fakes() -> None:
    FakePopen.launched = []
    BlockingPopen.release = threading.Event()


@pytest.fixture()
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> R.RunManager:
    """A RunManager whose waiter thread never wakes on its own: the tests
    advance the clock explicitly with scheduler_tick(now=...)."""
    mgr = R.RunManager(tmp_path / "w")
    monkeypatch.setattr(mgr, "ensure_scheduler", lambda: None)
    return mgr


def _due(minutes: float = 5.0) -> datetime:
    return datetime.now(UTC) + timedelta(minutes=minutes)


# ---------------------------------------------------------------------------
# the parser: an absolute instant, never a guess
# ---------------------------------------------------------------------------


def test_parse_scheduled_at_requires_a_timezone_and_a_future_instant() -> None:
    now = datetime(2026, 12, 12, 19, 0, tzinfo=UTC)
    assert R.parse_scheduled_at("2026-12-13T02:00:00Z", now=now) == datetime(2026, 12, 13, 2, 0, tzinfo=UTC)
    # an offset is the same instant as its UTC form
    assert R.parse_scheduled_at("2026-12-12T21:00:00-05:00", now=now) == datetime(2026, 12, 13, 2, 0, tzinfo=UTC)
    with pytest.raises(R.BenchError, match="timezone offset"):
        # a naive time would be reinterpreted in the SERVER timezone
        R.parse_scheduled_at("2026-12-13T02:00", now=now)
    with pytest.raises(R.BenchError, match="future"):
        R.parse_scheduled_at("2026-12-12T18:59:59Z", now=now)
    with pytest.raises(R.BenchError, match="ISO-8601"):
        R.parse_scheduled_at("tomorrow 2am", now=now)
    with pytest.raises(R.BenchError, match="too far"):
        R.parse_scheduled_at("2027-02-01T00:00:00Z", now=now)
    with pytest.raises(R.BenchError, match="empty"):
        R.parse_scheduled_at("   ", now=now)


# ---------------------------------------------------------------------------
# the registry: a queued run reserves nothing and starts on time
# ---------------------------------------------------------------------------


def test_launch_scheduled_queues_without_starting(manager: R.RunManager, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(R.subprocess, "Popen", FakePopen)
    due = _due(60)
    rec = manager.launch("endpoint", _url(), {"mode": "rest", "N": 1}, scheduled_for=due)
    assert rec.status == R.SCHEDULED_STATUS
    assert rec.started_utc == ""  # nothing has started yet
    assert rec.created_utc  # ... but the request was accepted now
    assert rec.scheduled_for == due.isoformat()
    assert FakePopen.launched == []  # no subprocess
    assert manager.busy_endpoints() == {}  # the target is NOT reserved
    assert [r["run_id"] for r in manager.list_runs()] == [rec.run_id]
    meta = json.loads((manager.work_dir / "runs" / rec.run_id / "run_meta.json").read_text())
    assert meta["status"] == R.SCHEDULED_STATUS
    assert meta["scheduled_for"] == due.isoformat()
    assert "scheduled for" in (manager.work_dir / "runs" / rec.run_id / "run.log").read_text()


def test_scheduler_starts_the_run_when_its_time_comes(manager: R.RunManager, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(R.subprocess, "Popen", FakePopen)
    due = _due(5)
    rec = manager.launch("endpoint", _url(), {"mode": "rest", "N": 1}, scheduled_for=due)
    manager.scheduler_tick(now=due - timedelta(seconds=1))
    assert rec.status == R.SCHEDULED_STATUS
    assert FakePopen.launched == []
    manager.scheduler_tick(now=due + timedelta(seconds=1))
    assert rec.status == "running"
    assert rec.started_utc  # the actual start is stamped
    assert manager.busy_endpoints() == {rec.endpoint: rec.run_id}
    _wait_terminal(rec)
    assert rec.status == "success"
    assert len(FakePopen.launched) == 1


def test_scheduled_start_waits_for_a_busy_target_then_runs(
    manager: R.RunManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The point of scheduling is avoiding contention, not losing the run to
    it: a target still busy at the start time is waited for (inside the grace
    window), then the run goes."""
    monkeypatch.setattr(R.subprocess, "Popen", BlockingPopen)
    holder = manager.launch("endpoint", _url(), {"mode": "rest", "N": 1})
    due = _due(5)
    rec = manager.launch("endpoint", _url(path="/other"), {"mode": "rest", "N": 1}, scheduled_for=due)
    manager.scheduler_tick(now=due + timedelta(seconds=1))
    assert rec.status == R.SCHEDULED_STATUS  # waiting, not failed
    assert manager.busy_endpoints() == {holder.endpoint: holder.run_id}
    BlockingPopen.release.set()
    _wait_terminal(holder)
    assert holder.status == "success"
    manager.scheduler_tick(now=due + timedelta(seconds=2))
    assert rec.status == "running"


def test_scheduled_start_waits_for_a_free_concurrency_slot(
    manager: R.RunManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not just the target: the deployment-wide concurrency cap is honoured at
    start time too (a different origin, but no free slot yet)."""
    monkeypatch.setattr(R.subprocess, "Popen", BlockingPopen)
    holder = manager.launch("endpoint", _url(), {"mode": "rest", "N": 1})
    due = _due(5)
    rec = manager.launch(
        "endpoint",
        _url(host="127.0.0.2"),
        {"mode": "rest", "N": 1},
        scheduled_for=due,
        max_concurrent=1,
        schedule_grace_seconds=60,
    )
    manager.scheduler_tick(now=due + timedelta(seconds=1))
    assert rec.status == R.SCHEDULED_STATUS
    BlockingPopen.release.set()
    _wait_terminal(holder)
    manager.scheduler_tick(now=due + timedelta(seconds=2))
    assert rec.status == "running"


def test_scheduled_start_gives_up_after_the_grace_window(
    manager: R.RunManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(R.subprocess, "Popen", BlockingPopen)
    holder = manager.launch("endpoint", _url(), {"mode": "rest", "N": 1})
    due = _due(5)
    rec = manager.launch(
        "endpoint",
        _url(path="/x"),
        {"mode": "rest", "N": 1},
        scheduled_for=due,
        schedule_grace_seconds=60,
    )
    manager.scheduler_tick(now=due + timedelta(seconds=30))
    assert rec.status == R.SCHEDULED_STATUS
    manager.scheduler_tick(now=due + timedelta(seconds=61))
    assert rec.status == "failed"
    assert rec.finished_utc
    log = (manager.work_dir / "runs" / rec.run_id / "run.log").read_text()
    assert "did not start" in log and "busy" in log
    BlockingPopen.release.set()
    _wait_terminal(holder)


def test_cancel_a_scheduled_run_before_it_starts(manager: R.RunManager, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(R.subprocess, "Popen", FakePopen)
    due = _due(30)
    rec = manager.launch("endpoint", _url(), {"mode": "rest", "N": 1}, scheduled_for=due)
    manager.cancel(rec.run_id)
    assert rec.status == "cancelled"
    assert rec.finished_utc
    manager.scheduler_tick(now=due + timedelta(seconds=5))
    assert rec.status == "cancelled"
    assert FakePopen.launched == []
    with pytest.raises(R.BenchError):
        manager.cancel(rec.run_id)


def test_a_start_failure_frees_the_target_and_reports_failed(
    manager: R.RunManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The commit happens under the lock; persisting it must not leave a run
    "running" forever (PVC full, thread refused) with the target locked."""
    monkeypatch.setattr(R.subprocess, "Popen", FakePopen)
    due = _due(5)
    rec = manager.launch("endpoint", _url(), {"mode": "rest", "N": 1}, scheduled_for=due)
    calls = {"n": 0}

    def flaky(_rec: R.RunRecord) -> None:
        calls["n"] += 1
        raise OSError("No space left on device")

    # every persist from here on fails: the start-time commit cannot be written
    monkeypatch.setattr(manager, "_write_meta", flaky)
    manager.scheduler_tick(now=due + timedelta(seconds=1))
    assert rec.status == "failed"
    assert manager.busy_endpoints() == {}  # the target is free again
    assert FakePopen.launched == []  # no subprocess was left dangling
    log = (manager.work_dir / "runs" / rec.run_id / "run.log").read_text()
    assert "start failed" in log


def test_the_scheduled_queue_is_capped(manager: R.RunManager, monkeypatch: pytest.MonkeyPatch) -> None:
    """Queued starts hold no slot, so they need their own bound (a key holder
    must not be able to grow memory/PVC for 30 days)."""
    monkeypatch.setattr(R, "MAX_SCHEDULED", 2)
    recs = [
        manager.launch("endpoint", _url(path=f"/q{i}"), {"mode": "rest", "N": 1}, scheduled_for=_due(60))
        for i in range(2)
    ]
    assert [r.status for r in recs] == [R.SCHEDULED_STATUS, R.SCHEDULED_STATUS]
    with pytest.raises(R.MaxRunsError):
        manager.launch("endpoint", _url(path="/q9"), {"mode": "rest", "N": 1}, scheduled_for=_due(60))
    assert len(manager._pending) == 2


def test_a_run_that_never_started_is_never_fused_into_a_completed_row(
    manager: R.RunManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelled / restart-adopted queued runs have no started_utc: they own no
    rows, so folding them into a completed row would hide them."""
    monkeypatch.setattr(R.subprocess, "Popen", FakePopen)
    params = {"tasks": "coding", "model": "m-a", "number_users": "1"}
    done = manager.launch("chat", _url(), dict(params))
    _wait_terminal(done)
    queued = manager.launch("chat", _url(), dict(params), scheduled_for=_due(10))
    manager.cancel(queued.run_id)
    assert queued.status == "cancelled" and queued.started_utc == ""
    rows = {row["run_id"]: row for row in manager.public_index()}
    assert "fused_from" not in rows[done.run_id]  # nothing absorbed
    assert rows[queued.run_id]["status"] == "cancelled"
    assert manager._fused_group(manager._require(queued.run_id)) == []


def test_restart_marks_a_pending_start_interrupted(manager: R.RunManager) -> None:
    """The pending launch (argv/env, incl. the endpoint key) is memory-only,
    so a restart cannot honour it -- it must SAY so, not pretend."""
    due = _due(60)
    rec = manager.launch("endpoint", _url(), {"mode": "rest", "N": 1}, scheduled_for=due)
    restarted = R.RunManager(manager.work_dir)
    got = restarted.get(rec.run_id)
    assert got["status"] == "interrupted"
    assert got["scheduled_for"] == due.isoformat()
    assert got["created_utc"] == rec.created_utc
    log = (manager.work_dir / "runs" / rec.run_id / "run.log").read_text()
    assert "never started" in log


def test_meta_written_before_created_utc_existed_still_loads(manager: R.RunManager) -> None:
    run_dir = manager.runs_dir / "20260101T000000Z-legacy1"
    run_dir.mkdir(parents=True)
    (run_dir / "run_meta.json").write_text(
        json.dumps(
            {
                "run_id": "20260101T000000Z-legacy1",
                "kind": "endpoint",
                "endpoint": "http://127.0.0.1:9",
                "target_url": "http://127.0.0.1:9",
                "params": {},
                "started_utc": "2026-01-01T00:00:00+00:00",
                "status": "success",
                "exit_code": 0,
                "finished_utc": "2026-01-01T00:10:00+00:00",
            }
        )
    )
    adopted = R.RunManager(manager.work_dir).get("20260101T000000Z-legacy1")
    assert adopted["created_utc"] == "2026-01-01T00:00:00+00:00"
    assert adopted["scheduled_for"] is None


def test_a_pending_run_is_its_own_results_row_never_fused(
    manager: R.RunManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(R.subprocess, "Popen", FakePopen)
    params = {"tasks": "coding", "model": "m-a", "number_users": "1"}
    done = manager.launch("chat", _url(), dict(params))
    _wait_terminal(done)
    assert done.status == "success"
    pending = manager.launch("chat", _url(), dict(params), scheduled_for=_due(10))
    rows = {row["run_id"]: row for row in manager.public_index()}
    assert rows[pending.run_id]["status"] == R.SCHEDULED_STATUS
    assert "fused_from" not in rows[pending.run_id]
    assert rows[pending.run_id]["scheduled_for"] == pending.scheduled_for
    # the completed run keeps standing alone too (no live run is absorbed)
    assert "fused_from" not in rows[done.run_id]


def test_the_waiter_thread_starts_a_due_run_on_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """End to end through the real thread: launch(now+1s) starts itself and
    the thread stands down afterwards."""
    monkeypatch.setattr(R.subprocess, "Popen", FakePopen)
    mgr = R.RunManager(tmp_path / "w")
    rec = mgr.launch(
        "endpoint",
        _url(),
        {"mode": "rest", "N": 1},
        scheduled_for=datetime.now(UTC) + timedelta(seconds=1),
    )
    assert rec.status == R.SCHEDULED_STATUS
    _wait_terminal(rec, timeout=10.0)
    assert rec.status == "success"
    for _ in range(300):
        with mgr._sched_lock:
            if mgr._sched_thread is None:
                break
        time.sleep(0.01)
    with mgr._sched_lock:
        assert mgr._sched_thread is None


# ---------------------------------------------------------------------------
# the API contract: POST /api/runs with scheduled_at
# ---------------------------------------------------------------------------


def _call(app, method, path, headers=None, body=None):
    """Drive the assembled ASGI app the way uvicorn does (no socket)."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 80),
    }
    status_box = {}
    parts = []

    async def receive():
        return {"type": "http.request", "body": body or b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            status_box["status"] = message["status"]
        elif message["type"] == "http.response.body":
            parts.append(message.get("body", b""))

    asyncio.run(app(scope, receive, send))
    return status_box.get("status", 0), b"".join(parts)


@pytest.fixture()
def app_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("BENCH_API_KEYS", "test-key")
    monkeypatch.setenv("BENCH_WORK_DIR", str(tmp_path / "w"))
    monkeypatch.delenv(R.SCHEDULE_GRACE_ENV, raising=False)
    monkeypatch.setattr(R.subprocess, "Popen", FakePopen)
    return create_app(str(tmp_path / "w")), tmp_path / "w"


def _body(**kw) -> bytes:
    base = {"kind": "endpoint", "target": _url(), "params": {"mode": "rest", "N": 1}}
    base.update(kw)
    return json.dumps(base).encode()


def test_api_accepts_scheduled_at(app_env) -> None:
    app, _work = app_env
    due = (datetime.now(UTC) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    status, raw = _call(app, "POST", "/api/runs", {"X-API-Key": "test-key"}, _body(scheduled_at=due))
    assert status == 202
    data = json.loads(raw)
    assert data["status"] == R.SCHEDULED_STATUS
    assert data["scheduled_for"] == due.replace("Z", "+00:00")
    assert FakePopen.launched == []
    status, raw = _call(app, "GET", "/api/runs/" + data["run_id"])
    detail = json.loads(raw)
    assert detail["status"] == R.SCHEDULED_STATUS
    assert detail["scheduled_for"] == data["scheduled_for"]
    assert detail["started_utc"] == ""
    # the public results index carries the planned start (that is how the next
    # person sees the slot)
    status, raw = _call(app, "GET", "/api/results")
    rows = {r["run_id"]: r for r in json.loads(raw)["runs"]}
    assert rows[data["run_id"]]["scheduled_for"] == data["scheduled_for"]


@pytest.mark.parametrize(
    "value",
    [
        "2026-12-13T02:00",  # naive: no offset
        "2020-01-01T00:00:00Z",  # past
        "not-a-time",
        "2027-06-01T00:00:00Z",  # beyond the 30-day horizon
    ],
)
def test_api_rejects_a_bad_scheduled_at(app_env, value: str) -> None:
    app, _work = app_env
    status, raw = _call(app, "POST", "/api/runs", {"X-API-Key": "test-key"}, _body(scheduled_at=value))
    assert status == 400
    assert "scheduled_at" in json.loads(raw)["detail"]


def test_api_refuses_scheduled_at_inside_params(app_env) -> None:
    """A stray params entry must not silently mean "run now": the caller would
    believe the run was queued."""
    app, _work = app_env
    due = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = json.dumps(
        {
            "kind": "endpoint",
            "target": _url(),
            "params": {"mode": "rest", "N": 1, "scheduled_at": due},
        }
    ).encode()
    status, raw = _call(app, "POST", "/api/runs", {"X-API-Key": "test-key"}, body)
    assert status == 400
    assert "top-level" in json.loads(raw)["detail"]
    assert FakePopen.launched == []


def test_api_rejects_a_non_string_scheduled_at(app_env) -> None:
    app, _work = app_env
    status, raw = _call(app, "POST", "/api/runs", {"X-API-Key": "test-key"}, _body(scheduled_at=123))
    assert status == 400
    assert "ISO-8601 string" in json.loads(raw)["detail"]


def test_api_cancel_a_scheduled_run(app_env) -> None:
    app, _work = app_env
    due = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    status, raw = _call(app, "POST", "/api/runs", {"X-API-Key": "test-key"}, _body(scheduled_at=due))
    assert status == 202
    run_id = json.loads(raw)["run_id"]
    status, raw = _call(app, "POST", "/api/runs/" + run_id + "/cancel", {"X-API-Key": "test-key"})
    assert status == 200
    assert json.loads(raw)["status"] == "cancelling"
    status, raw = _call(app, "GET", "/api/runs/" + run_id)
    assert json.loads(raw)["status"] == "cancelled"
    assert FakePopen.launched == []


def test_api_scheduling_reserves_nothing(app_env) -> None:
    """A future start must not block the target for everyone until then."""
    app, _work = app_env
    due = (datetime.now(UTC) + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    status, _raw = _call(app, "POST", "/api/runs", {"X-API-Key": "test-key"}, _body(scheduled_at=due))
    assert status == 202
    status, _raw = _call(app, "POST", "/api/runs", {"X-API-Key": "test-key"}, _body())
    assert status == 202  # 409 would mean the future start had reserved the target


# ---------------------------------------------------------------------------
# the pages carry the control (drift guard: both launchers, same widget)
# ---------------------------------------------------------------------------


def test_both_launcher_pages_carry_the_schedule_control() -> None:
    ui = Path(R.__file__).parent / "ui"
    for page, prefix in (("bench_chat.html", "c"), ("bench_endpoint.html", "e")):
        html = (ui / page).read_text(encoding="utf-8")
        for suffix in ("sched", "sched-row", "sched-at", "sched-hint"):
            assert f'id="{prefix}-{suffix}"' in html, page + ": missing " + prefix + "-" + suffix
        assert "MB.scheduleField(" in html, page
        assert "scheduled_at" in html, page
        assert 's === "scheduled"' in html, page
    shared = (ui / "shared.js").read_text(encoding="utf-8")
    assert "function scheduleField(" in shared
    assert "scheduleField: scheduleField" in shared
    assert 's === "scheduled"' in shared
    results = (ui / "results.html").read_text(encoding="utf-8")
    assert 's === "scheduled"' in results

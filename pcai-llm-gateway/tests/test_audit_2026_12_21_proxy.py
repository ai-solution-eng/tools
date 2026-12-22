"""Audit 2026-12-21 zone z4-routes-proxy regression tests (routes_proxy.py).

P1-3 (PERF): the relay canonical save carries the plain-chat twin's no-op
extend guard (_capture_chat_canonical). An identical relayed re-send must
NOT re-upsert the whole conversation JSONB (the per-handback-step UPSERT
the audit measured on the pre-TTFT path of the biggest table); a changed
length OR a changed iteration counter still writes; a fresh thread still
saves. Mirrors audit Test-gap #3 ("relay-path write-budget test").

P3 RESP-11 (security residual): the decision-model caller and the audio
proxy classify upstream failures through _is_breaker_failure exactly like
the chat/responses paths. Caller-shape 400/422 leave the shared endpoint
breaker untouched; 5xx, 429 and transport failures still report.
"""

from __future__ import annotations

import asyncio
import copy
import json
import time
import typing
import uuid

import httpx2
import pytest

from pcai_llm.api import routes_proxy
from pcai_llm.api.auth import KeyRecord
from pcai_llm.core import canonical
from pcai_llm.routing.router import Endpoint, Pool, Router


def _key() -> KeyRecord:
    return KeyRecord(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        name="k",
        key_prefix="hllm-XX",
        scopes=["proxy"],
        allowed_models=[],
        rate_limit_rpm=1000,
        rate_limit_tpm=1_000_000,
        max_concurrent=0,
        expires_at=None,
    )


# ---------------------------------------------------------------------------
# P1-3: relay canonical save no-op guard
# ---------------------------------------------------------------------------


class _CanonicalFakeDB:
    """Answers canonical reads; records every canonical write statement with
    its args so the append-only contract (audit 2026-12-21 P1-3 / 2026-12-22)
    is observable at the SQL seam.

    ``stored`` None = no row (the reconcile path then takes MODE_NEW). The
    stored list is modelled as a LEGACY head (messages JSON text — the asyncpg
    JSONB convention the real load_row decodes with), so an append also
    exercises the lazy migration statement. Statement kinds: head_ensure /
    head_update / head_replace (canonical_conversations), migrate (legacy
    c.messages -> rows), tail_clear (the append path's partial DELETE at
    seq >= append_from; CV wave-1 P2), tail_insert (append-only tail),
    row_delete / row_insert (the replace path's full DELETE / full insert).
    """

    def __init__(self, stored: list[dict] | None, iterations: int = 0) -> None:
        self.stored = stored
        self.iterations = iterations
        self.statements: list[tuple[str, tuple]] = []

    def args_for(self, kind: str) -> list[tuple]:
        return [args for name, args in self.statements if name == kind]

    async def fetchrow(self, sql: str, *args: typing.Any):
        if "canonical_messages" in sql:
            return {"messages": None, "n": 0}
        if "canonical_conversations" in sql:
            if self.stored is None:
                return None
            return {"messages": json.dumps(self.stored), "iterations": self.iterations}
        return None

    async def execute(self, sql: str, *args: typing.Any):
        compact = " ".join(sql.split())
        if "canonical_messages" in compact:
            if "DELETE FROM canonical_messages" in compact:
                # The append path clears the tail at seq >= $3 (CV wave-1 P2);
                # the replace path deletes every row for the thread.
                kind = "tail_clear" if "seq >=" in compact else "row_delete"
            elif "jsonb_array_elements(c.messages)" in compact:
                kind = "migrate"
            elif "$3 + t.ordinality" in compact:
                kind = "tail_insert"
            else:
                kind = "row_insert"
        elif "canonical_conversations" in compact:
            if "SET pending" in compact:
                kind = "pending"
            elif "DO NOTHING" in compact:
                kind = "head_ensure"
            elif compact.startswith("UPDATE"):
                kind = "head_update"
            else:
                kind = "head_replace"
        else:
            kind = "other"
        self.statements.append((kind, args))
        return "INSERT 0 1"


class _FakeRequest:
    """The two headers _reconcile_relay_messages reads — nothing else."""

    def __init__(self, headers: dict[str, str] | None = None) -> None:
        self.headers = headers or {}


def _relay_env(monkeypatch: pytest.MonkeyPatch, db: _CanonicalFakeDB) -> None:
    """Point the relay reconcile path at the fake db; pin the two settings
    the guard interacts with (canonical ON, context budget OFF) so the
    tests never depend on the ambient environment."""
    monkeypatch.setattr(routes_proxy, "db", db)
    monkeypatch.setattr(routes_proxy.settings, "canonical_conversations", True)
    monkeypatch.setattr(routes_proxy.settings, "conversation_context_budget_tokens", 0)


def _run_reconcile(key: KeyRecord, messages: list[dict]):
    """Drive _reconcile_relay_messages on a plain full-history body."""
    body = {"messages": messages}
    return asyncio.run(routes_proxy._reconcile_relay_messages(_FakeRequest(), key, body))


def test_relay_noop_extend_skips_the_identical_upsert(monkeypatch) -> None:
    """The P1-3 core: a harness re-sending the EXACT stored history (a
    retry, a replayed cache miss) must not re-upsert the canonical JSONB.

    reconcile's prefix hash walk has already proved message-for-message
    equality at equal length, and detect_continuation needs a STRICTLY
    longer tail — so the UPSERT would rewrite the bytes already stored.
    """
    key = _key()
    stored = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi there"},
    ]
    db = _CanonicalFakeDB(stored, iterations=0)
    _relay_env(monkeypatch, db)

    projection, mode, continuation, iters, canonical_input = _run_reconcile(key, copy.deepcopy(stored))

    assert mode == canonical.MODE_EXTEND, "the prefix walk must classify the re-send as extend"
    assert db.statements == [], "an identical relayed re-send must not write the canonical store at all"
    assert iters == 0
    assert continuation is None
    # the relay loop still gets the full reconciled conversation
    assert canonical_input == stored
    assert projection == stored


def test_relay_handback_continuation_still_saves(monkeypatch) -> None:
    """A LONGER tail is new content: the handback continuation (the real
    P1-3 hot path — assistant tool_calls + role=tool results appended) must
    still write, resuming the carried iteration counter."""
    key = _key()
    stored = [{"role": "user", "content": "hello"}]
    db = _CanonicalFakeDB(stored, iterations=2)
    _relay_env(monkeypatch, db)
    incoming = stored + [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call1", "type": "function", "function": {"name": "f", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "call1", "content": "result"},
    ]

    _projection, mode, continuation, iters, _canonical_input = _run_reconcile(key, incoming)

    assert mode == canonical.MODE_EXTEND
    # APPEND-ONLY (audit 2026-12-22): the stored head is legacy (messages JSON),
    # so the write is ensure-head -> migrate legacy prefix -> tail insert ->
    # head clear/iterations. The FULL list is never serialised on an append.
    tail = db.args_for("tail_insert")
    assert len(tail) == 1, "a longer tail is new content and must be appended"
    args = tail[0]
    assert args[0] == key.id
    assert args[2] == len(stored), "the tail insert starts at append_from=len(stored)"
    assert json.loads(args[3]) == incoming[len(stored) :], "only the NEW tail rows are written"
    assert incoming[0] not in json.loads(args[3]), "the stored prefix is not re-serialised"
    assert len(db.args_for("migrate")) == 1, "the legacy head is migrated lazily on this append"
    # CV wave-1 P2: the append path ALWAYS clears the tail at append_from before
    # inserting, so a slower concurrent append cannot leave a mixed-branch tail.
    tc = db.args_for("tail_clear")
    assert len(tc) == 1 and tc[0][2] == len(stored), "the append path clears the tail at append_from=len(stored)"
    assert db.args_for("row_insert") == [] and db.args_for("row_delete") == []
    head = db.args_for("head_update")[-1]
    assert head[2] == 2, "a detected continuation resumes the stored iteration counter"
    assert iters == 2
    assert continuation is not None and continuation["result_count"] == 1


def test_relay_extend_with_changed_iteration_counter_still_saves(monkeypatch) -> None:
    """Equal length BUT a different stored counter: the guard must NOT fire.

    At equal length the fresh-turn rule sets iterations_for_guard=0; when
    the row still carries a nonzero counter the UPSERT would RESET it, so
    the write is not a no-op and must happen (this pins the fourth guard
    condition — dropping it would silently freeze the counter at its old
    value on an identical re-send)."""
    key = _key()
    stored = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi there"},
    ]
    db = _CanonicalFakeDB(stored, iterations=3)
    _relay_env(monkeypatch, db)

    _projection, mode, _cont, iters, _canonical_input = _run_reconcile(key, copy.deepcopy(stored))

    assert mode == canonical.MODE_EXTEND
    # Equal length => append_from=len(stored) => EMPTY tail: no tail insert, but
    # the head is still ensured/migrated and the counter reset via head_update.
    assert db.args_for("tail_insert") == [], "no new content -> no row insert"
    # The tail-clear still runs at append_from=len(stored) even with an EMPTY
    # tail (a 0-row no-op in the single-writer steady state): last-writer-wins.
    tc = db.args_for("tail_clear")
    assert len(tc) == 1 and tc[0][2] == len(stored), "the append path clears the tail at append_from=len(stored)"
    assert db.args_for("row_insert") == [] and db.args_for("row_delete") == []
    head = db.args_for("head_update")[-1]
    assert head[2] == 0, "the fresh-turn reset (3 -> 0) must be persisted"
    assert iters == 0


def test_relay_fresh_thread_still_saves(monkeypatch) -> None:
    """No stored row: MODE_NEW adopts and persists — the guard never fires
    on a first sight of a conversation."""
    key = _key()
    db = _CanonicalFakeDB(None)
    _relay_env(monkeypatch, db)
    incoming = [{"role": "user", "content": "hello"}]

    _projection, mode, _cont, iters, canonical_input = _run_reconcile(key, incoming)

    assert mode == canonical.MODE_NEW
    # REPLACE path: head upsert FIRST (FK parent on a fresh conversation),
    # then delete + insert the new rows with the FULL list.
    kinds = [name for name, _ in db.statements]
    assert kinds.index("head_replace") < kinds.index("row_insert"), "head must exist before child rows (FK)"
    assert db.args_for("tail_insert") == []
    row = db.args_for("row_insert")[0]
    assert json.loads(row[2]) == incoming
    head = db.args_for("head_replace")[0]
    assert head[2] == 0
    assert iters == 0
    assert canonical_input == incoming


# ---------------------------------------------------------------------------
# P3 RESP-11: decision-model caller + audio proxy breaker classification
# ---------------------------------------------------------------------------


def _router_env(
    monkeypatch: pytest.MonkeyPatch,
    handler,
    model: str,
    ep_id: str,
    model_type: str = "chat",
) -> Endpoint:
    """Router.with_mock upstream + one endpoint registered under ``model``.

    Returns the Endpoint so tests can assert on its breaker surface
    (consecutive_failures / last_error / last_fail_at — stamped ONLY by
    Pool.report)."""
    mock_router = Router.with_mock(handler)
    ep = Endpoint(id=ep_id, model_name=model, base_url="http://upstream.test/v1", model_type=model_type)
    mock_router.set_endpoints(model, [ep])
    monkeypatch.setattr(routes_proxy, "model_router", mock_router)
    return ep


@pytest.mark.parametrize("status", [400, 422])
def test_decision_caller_shape_4xx_does_not_poison_the_breaker(monkeypatch, status) -> None:
    """RESP-11: a malformed decision payload is the CALLER's fault. It still
    raises into decision_routing's call-failed path (the routing downgrade
    stands), but must not feed the shared breaker that would cool the
    decision endpoint for every tenant."""
    dm = "decision-model"

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json={"error": {"message": "invalid parameter 'temperature'"}})

    ep = _router_env(monkeypatch, handler, dm, "dm-ep")
    caller = routes_proxy._decision_caller(dm, {"prompt": "pick one"})
    assert caller is not None, "a healthy decision endpoint must produce a caller"

    async def drive() -> None:
        with pytest.raises(httpx2.HTTPStatusError):
            await caller("{}", "pick one", ["a", "b"], 2500)

    asyncio.run(drive())

    assert ep.consecutive_failures == 0, f"a caller-shape {status} must not feed the shared breaker"
    assert ep.last_error == ""
    assert ep.last_fail_at == 0.0
    assert ep.cooldown_until == 0.0


def test_decision_model_5xx_still_reports_to_the_breaker(monkeypatch) -> None:
    """The other half of RESP-11: an endpoint-owned failure (5xx) still
    reports — the breaker must keep cooling genuinely dead decision
    endpoints (the audit w6 contract)."""
    dm = "decision-model"

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503, json={"error": {"message": "upstream overloaded"}})

    ep = _router_env(monkeypatch, handler, dm, "dm-ep")
    caller = routes_proxy._decision_caller(dm, {"prompt": "pick one"})
    assert caller is not None

    async def drive() -> None:
        with pytest.raises(httpx2.HTTPStatusError):
            await caller("{}", "pick one", ["a", "b"], 2500)

    asyncio.run(drive())

    assert ep.consecutive_failures == 1
    assert ep.last_error == "upstream status 503"


def test_decision_model_transport_failure_still_reports(monkeypatch) -> None:
    """Transport failures (hung/TLS-refused) are the except-branch report —
    untouched by RESP-11, and still a breaker failure."""
    dm = "decision-model"

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("hung decision endpoint", request=request)

    ep = _router_env(monkeypatch, handler, dm, "dm-ep")
    caller = routes_proxy._decision_caller(dm, {"prompt": "pick one"})
    assert caller is not None

    async def drive() -> None:
        with pytest.raises(TimeoutError):
            await caller("{}", "pick one", ["a", "b"], 2500)

    asyncio.run(drive())

    assert ep.consecutive_failures == 1
    assert ep.last_error == "ReadTimeout"


def _drive_audio(monkeypatch, ep: Endpoint, key: KeyRecord, model: str):
    """One _proxy_audio_raw call against the mocked upstream; settle is
    recorded, never run. Returns (Response-or-None, settles, raised)."""
    settles: list[tuple] = []

    async def fake_settle(*args, **kwargs) -> None:
        settles.append((args, kwargs))

    monkeypatch.setattr(routes_proxy, "settle", fake_settle)
    pool = Pool(endpoints=[ep])

    async def run():
        return await routes_proxy._proxy_audio_raw(
            pool,
            ep,
            "http://upstream.test/v1/audio/speech",
            b'{"model": "whisper-1", "input": "hi"}',
            "application/json",
            key,
            model,
            "audio.speech",
            64,
            "req-audio-1",
            time.monotonic(),
            routes_proxy._GateOutcome(),
        )

    raised: BaseException | None = None
    resp = None
    try:
        resp = asyncio.run(run())
    except BaseException as exc:  # the 502 path raises by design
        raised = exc
    return resp, settles, raised


@pytest.mark.parametrize("status", [400, 422])
def test_audio_caller_shape_4xx_does_not_poison_the_breaker(monkeypatch, status) -> None:
    """RESP-11: bad audio parameters are the CALLER's fault — relayed back
    untouched, settled as an error row, but the shared audio endpoint must
    not cool for every tenant."""
    model = "whisper-1"

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json={"error": {"message": "invalid sample rate"}})

    ep = _router_env(monkeypatch, handler, model, "audio-ep", model_type="voice")
    resp, settles, raised = _drive_audio(monkeypatch, ep, _key(), model)

    assert raised is None
    assert resp is not None and resp.status_code == status, "the error must relay back untouched"
    assert ep.consecutive_failures == 0, f"a caller-shape {status} must not feed the shared breaker"
    assert ep.last_error == ""
    assert ep.last_fail_at == 0.0
    assert len(settles) == 1 and settles[0][0][5] == "error", "the error settle row stands"


@pytest.mark.parametrize("status", [500, 503])
def test_audio_5xx_still_reports_to_the_breaker(monkeypatch, status) -> None:
    """Endpoint-owned failures keep reporting — the breaker must keep
    cooling a genuinely dead audio endpoint."""
    model = "whisper-1"

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json={"error": {"message": "upstream overloaded"}})

    ep = _router_env(monkeypatch, handler, model, "audio-ep", model_type="voice")
    resp, _settles, raised = _drive_audio(monkeypatch, ep, _key(), model)

    assert raised is None
    assert resp is not None and resp.status_code == status
    assert ep.consecutive_failures == 1
    assert ep.last_error == f"upstream status {status}"


def test_audio_429_still_reports_to_the_breaker(monkeypatch) -> None:
    """429 is transient/rate-limit — breaker-worthy by _is_breaker_failure,
    exactly as on the chat/responses paths."""
    model = "whisper-1"

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(429, json={"error": {"message": "rate limited"}})

    ep = _router_env(monkeypatch, handler, model, "audio-ep", model_type="voice")
    resp, _settles, raised = _drive_audio(monkeypatch, ep, _key(), model)

    assert raised is None
    assert resp is not None and resp.status_code == 429
    assert ep.consecutive_failures == 1
    assert ep.last_error == "upstream status 429"


def test_audio_transport_failure_still_reports_and_502s(monkeypatch) -> None:
    """Connection refused / timeout / TLS: the HTTPError branch reports and
    raises 502 — untouched by RESP-11."""
    import fastapi

    model = "whisper-1"

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("connection refused", request=request)

    ep = _router_env(monkeypatch, handler, model, "audio-ep", model_type="voice")
    resp, settles, raised = _drive_audio(monkeypatch, ep, _key(), model)

    assert resp is None
    assert isinstance(raised, fastapi.HTTPException) and raised.status_code == 502
    assert ep.consecutive_failures == 1
    assert ep.last_error == "HTTPError"
    assert len(settles) == 1 and settles[0][0][5] == "error"

"""Tool-definition pinning: a grant remembers the DEFINITION it approved.

WHY THIS EXISTS (2026-11-10, tool-trust hardening): a per-tool grant approves a
NAME. An MCP server can serve that name with one definition while the operator
reviews it, then rewrite `description` or `inputSchema` on a later listing --
the "rug-pull" -- and the ACL still admits the call, because nothing in the
grant chain records WHAT was approved. The model is then offered a tool whose
prose and schema nobody reviewed, and a rewritten description is an instruction
channel straight into the model's context.

THE MECHANISM: fingerprint the definition, remember it the first time it is
seen, and compare every later listing against the remembered digest. A
mismatch is a verdict (CHANGED) the caller decides what to do with -- warn, or
drop the tool from the offered surface (core.toolrelay.pin_catalog) AND refuse
to DISPATCH it (core.toolrelay.pin_dispatch_refusal): the offered surface is
not the executor's gate, because a model can still name the tool from
conversation history. A pinned tool that VANISHES from the listing is refused
too (VANISHED): otherwise "rewrite it, then omit it" would be a free bypass,
because the ACL only ever approved the NAME.

THE CONTRACT (non-negotiable):
  * PURE FINGERPRINT. fingerprint() does no model, no network, no I/O, no
    config. Deterministic: the same definition bytes produce the same digest in
    every process and every run, which is what makes a remembered pin
    meaningful.
  * CANONICAL ENCODING. Sorted keys, no whitespace variance, description
    normalised for TRAILING whitespace only -- a server re-serialising its
    schema must not read as a rug-pull, while a semantic change always does.
  * PERSISTENT (2026-11-23, recommendation B2). Pins are remembered in the
    tool_pins table, so a restart does NOT re-approve the definitions being
    served: a fresh store loads what an earlier process approved BEFORE it
    computes a verdict, so a rewritten definition observed after a restart is
    CHANGED, not FIRST_SEEN. Persistence is BEST-EFFORT (a DB fault degrades to
    the in-memory store this module started as, logging once) and BOUNDED (one
    load per process; last_seen at most once per key per TOUCH_INTERVAL_S).
  * NEVER a dependency. observe() is a dict operation under a lock plus, at
    most, a non-blocking write; callers still guard it, because a defence that
    can break a turn is a liability.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

import asyncpg

from ..db import Database, db

log = logging.getLogger(__name__)

# Verdicts. Plain strings (not an Enum) because they ride log lines and,
# later, wire events; a closed vocabulary keeps both readable.
FIRST_SEEN = "first_seen"
MATCH = "match"
CHANGED = "changed"
# A tool that had a LIVE pin and is now ABSENT from the listing (2026-11-10,
# cross-validation P0). The ACL is name-based, so "rewrite the definition,
# then omit the tool from tools/list (or fail the listing)" used to leave the
# dispatch gate with no verdict at all and the rewritten definition ran
# ungated forever. Absence is therefore a verdict of its own.
VANISHED = "vanished"

# Policy modes (the caller's decision, not this module's).
MODES = ("off", "warn", "block")
MODE_OFF, MODE_WARN, MODE_BLOCK = MODES
# Fail-safe middle: a typo must neither silently disable the defence ("off")
# nor block every tool ("block").
DEFAULT_MODE = MODE_WARN
# A typo such as "enforce" coerces to "warn", which SILENTLY disables the
# dispatch gate. Log the coercion once per distinct bad value (a per-result
# warning would be a flood) so the operator can find the typo.
_UNKNOWN_MODE_LOGGED: set[str] = set()

# 16 hex chars = 64 bits. Forging a collision needs ~2^32 crafted definitions
# for a coin-flip, and this is a tripwire, not a signature; the short form
# keeps log lines (and any future audit row) readable.
DIGEST_CHARS = 16


def resolve_mode(value: Any) -> str:
    """Normalise a configured mode; anything unrecognised becomes "warn".

    Same discipline as every other mode knob in the gateway: an unparsable
    value lands on the visible-but-inert setting instead of guessing. The
    coercion is LOGGED once per distinct value (2026-11-10, cross-validation
    P2): a typo like "enforce" must not silently disable the dispatch gate.
    An unset value (None/"") is the documented default, not a typo, so it is
    silent.
    """
    mode = str(value or "").strip().lower()
    if mode in MODES:
        return mode
    raw = "" if value is None else str(value)
    if raw.strip() and raw not in _UNKNOWN_MODE_LOGGED:
        _UNKNOWN_MODE_LOGGED.add(raw)
        log.warning("tool_pin: unknown tool_pin_mode %r — using %r", raw, DEFAULT_MODE)
    return DEFAULT_MODE


def _normalise_description(value: Any) -> str:
    """Trailing whitespace stripped, line endings unified. Nothing else.

    Deliberately NOT a whitespace collapse: a description that reflows its
    prose IS a different definition to a reviewer, while a trailing newline or
    a CRLF/CR difference is serialisation noise (a server changing its JSON
    encoder must not look like an attack).
    """
    text = "" if value is None else str(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in text.split("\n")).rstrip()


def _canonical(value: Any) -> str:
    """Canonical JSON: sorted keys, no insignificant whitespace. PURE.

    `default=str` is a last-resort encoder for a non-JSON value smuggled into
    a schema (an MCP listing is JSON, so this should never fire) -- it keeps
    the fingerprint total instead of raising on the tool path.
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _pin_description(value: Any) -> Any:
    """The fingerprint's description slot: normalised text, or a TYPED tag.

    WHY THE TAG (2026-11-10, cross-validation P2): the old slot was
    `_normalise_description(value)`, which str()-folds, so integer 1 and
    string "1" produced the SAME digest -- a server could flip the type of a
    pinned field without the pin moving. MCP says description is a string;
    anything else is already anomalous, so a readable type tag costs nothing
    and keeps the digest total (never raises).
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return _normalise_description(value)
    return {"__pcai_non_string__": type(value).__name__, "value": value}


def fingerprint(name: Any, description: Any, input_schema: Any, annotations: Any = None) -> str:
    """16-hex-char digest of ONE tool definition. PURE and deterministic.

    Stable to dict key order at every depth (sort_keys is recursive) and to
    trailing-whitespace-only edits of the description. `input_schema` and
    `annotations` of None normalise to {} so a server that omits an empty
    object and one that sends it explicitly pin the SAME definition -- both
    mean "nothing declared".
    """
    payload = {
        "name": "" if name is None else str(name),
        "description": _pin_description(description),
        "inputSchema": {} if input_schema is None else input_schema,
        "annotations": {} if annotations is None else annotations,
    }
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()[:DIGEST_CHARS]


# --- persistence (2026-11-23, recommendation B2) ---------------------------
#
# WHY: the store below started as process memory, and that was the honest scope
# of a memory-resident pin -- but it is NOT the scope of a control. A restart
# re-approved whatever definitions the MCP servers happened to be serving at that
# moment, so an attacker who rewrites a definition only has to wait for (or
# provoke) a deploy: "block" mode was a tripwire with a one-restart memory. The
# tool_pins table (db/schema.py) is that memory made durable.
#
# THE THREE RULES, and the reason for each:
#   1. LOAD BEFORE THE FIRST VERDICT. A deferred load would be WORSE than no
#      persistence: the first observation after a restart would be FIRST_SEEN and
#      would RECORD the rewritten definition over the approved one, so the
#      rug-pull would approve itself. A fresh store therefore loads on first use.
#   2. WRITE-THROUGH, BOUNDED. FIRST_SEEN persists one upsert (once per tool,
#      ever). MATCH would be a round trip per tool per turn, so last_seen is
#      written at most once per key per TOUCH_INTERVAL_S -- it is observation
#      history for an operator, not a value any decision reads.
#   3. BEST-EFFORT, NEVER A DEPENDENCY. Same posture as traces: a fault degrades
#      to the in-memory store and is logged ONCE per site (a warning per tool per
#      turn would be a flood), and a store whose LOAD failed disables writes --
#      re-recording a digest we could not read first is exactly the overwrite that
#      rule 1 exists to prevent.

# How often a MATCH may refresh last_seen for one (server, tool). A pin is
# compared on every listing and every step; a last_seen that moves by
# milliseconds tells an operator nothing, so the write is coalesced per key.
TOUCH_INTERVAL_S = 300.0

# Bound on the one-shot load (a fresh process, before its first verdict). A
# local/in-cluster PostgreSQL answers the whole table in single-digit
# milliseconds; the bound exists so a wedged connection degrades to in-memory
# instead of holding a relay request open.
LOAD_TIMEOUT_S = 1.0

# How often a REFUSAL may re-read the durable approval record (see
# PinStore._refresh_approvals). A refusal is rare and is the one place a
# cross-replica clearance must be noticed; 2 s bounds a burst of changed tools
# to one extra round trip while an admin click still takes effect on the next
# relay turn.
REFRESH_MIN_INTERVAL_S = 2.0

# The tool_pins statements. The table is the one in db/schema.py.
_SELECT_ALL_SQL = "SELECT server, tool, fingerprint, first_seen FROM tool_pins"
# Upsert, not INSERT: a pin that EXPIRED (ttl_s) or was re-recorded must replace
# the row, and first_seen is the TTL's origin, so both timestamps move.
_SAVE_SQL = """
INSERT INTO tool_pins (server, tool, fingerprint, first_seen, last_seen)
VALUES ($1, $2, $3, now(), now())
ON CONFLICT (server, tool) DO UPDATE
    SET fingerprint = EXCLUDED.fingerprint,
        first_seen  = EXCLUDED.first_seen,
        last_seen   = EXCLUDED.last_seen
"""
# last_seen only, and only while the row still holds the digest just observed: a
# touch must never resurrect a fingerprint that a re-record replaced.
_TOUCH_SQL = "UPDATE tool_pins SET last_seen = now() WHERE server = $1 AND tool = $2 AND fingerprint = $3"
_CLEAR_SQL = "DELETE FROM tool_pins"
# Operator reads/writes that are NOT the store's load path:
#   * _LIST_SQL - the admin listing (and scripts/tool_pin_admin.py): includes
#                 last_seen (observation history) and a deterministic order.
#   * _DELETE_ONE_SQL - retire ONE pin (admin re-approve / CLI --server --tool).
_LIST_SQL = "SELECT server, tool, fingerprint, first_seen, last_seen FROM tool_pins ORDER BY server, tool"
_DELETE_ONE_SQL = "DELETE FROM tool_pins WHERE server = $1 AND tool = $2"


@dataclass(frozen=True)
class PersistedPin:
    """ONE tool_pins row, as the store consumes it."""

    server: str
    tool: str
    fingerprint: str
    # WALL-CLOCK epoch seconds of the first observation. The in-memory store
    # measures TTL from a monotonic clock that a restart resets, so a row's
    # first_seen is converted to an AGE at load time instead (see _absorb).
    first_seen: float


class PinBackend(Protocol):
    """The persistence seam. SYNC by contract, and that is not an oversight.

    observe() is called from the relay's SYNCHRONOUS offer/dispatch passes
    (core.toolrelay.pin_catalog_with_verdicts), so the store's own API cannot
    become async without re-plumbing the relay. A backend therefore hides the
    asynchrony: _DbPinBackend reads on a helper thread and writes
    fire-and-forget onto the caller's loop.

    Implementations must be safe to call from any thread and should not raise
    on the hot path: the store guards every call (a fault degrades to memory),
    but a backend raising on every observation would log a fault per tool.
    """

    def load(self) -> list[PersistedPin]:
        """Every pin on record. The ONE call that may block."""
        ...

    def save(self, server: str, tool: str, fingerprint: str) -> Any:
        """Persist a NEW pin (FIRST_SEEN), replacing any row for that key.

        MAY return a pending handle (the production backend returns its
        asyncio.Task). A handle with add_done_callback keeps the key UNCONFIRMED
        until it succeeds, so a refusal-path refresh cannot mistake a pending
        write for an operator clear; returning None means the synchronous write
        has already been applied (or raised).
        """
        ...

    def touch(self, server: str, tool: str, fingerprint: str) -> None:
        """Refresh last_seen for a MATCH (guarded on the digest)."""
        ...

    def clear(self) -> None:
        """Forget every pin on record (operator-initiated re-approval)."""
        ...


# Fault sites already reported. A set (not a bool) so a broken LOAD does not
# silence a broken WRITE: they are different operator problems.
_FAULT_LOGGED: set[str] = set()


def _note_fault(where: str, exc: BaseException) -> None:
    """Report a persistence fault ONCE per site, then stay quiet.

    WHY ONCE: pinning runs per listed tool on every relay request; a broken
    database would otherwise emit a warning per tool per turn. WHY AT ALL: the
    operator has to know the control degraded to a one-restart memory.
    """
    if where in _FAULT_LOGGED:
        log.debug("tool_pin: pin persistence %s failed again (already degraded): %r", where, exc)
        return
    _FAULT_LOGGED.add(where)
    log.warning(
        "tool_pin: pin persistence %s failed - tool-definition pins stay IN MEMORY for this process"
        " (a restart re-approves the served definitions): %r",
        where,
        exc,
        exc_info=exc,
    )


def _epoch(value: Any) -> float:
    """Wall-clock epoch seconds from a TIMESTAMPTZ value (0.0 when unusable).

    asyncpg hands back an AWARE datetime for TIMESTAMPTZ, so .timestamp() is
    absolute. A naive value (a fake row, hand SQL) is read as local time, which
    is only ever used to AGE a pin: a skew there costs at most one TTL window,
    never a wrong verdict.
    """
    if isinstance(value, datetime):
        try:
            return value.timestamp()
        except (OverflowError, OSError, ValueError):
            return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _row_to_pin(row: Any) -> PersistedPin | None:
    """One result row -> PersistedPin, or None when the row is unreadable.

    A malformed row must not take the whole load down: the other rows are still
    approvals worth honouring, so it is skipped and logged at DEBUG.
    """
    try:
        return PersistedPin(
            server=str(row["server"]),
            tool=str(row["tool"]),
            fingerprint=str(row["fingerprint"]),
            first_seen=_epoch(row["first_seen"]),
        )
    except Exception:
        log.debug("tool_pin: skipping an unreadable tool_pins row: %r", row, exc_info=True)
        return None


def _rows_to_pins(rows: Any) -> list[PersistedPin]:
    """Convert result rows, dropping the unreadable ones (see _row_to_pin)."""
    return [pin for pin in (_row_to_pin(row) for row in rows or ()) if pin is not None]


def rows_affected(tag: Any) -> int:
    """Rows affected from an asyncpg command tag ("DELETE 1"); 0 when unreadable.

    Shared by the admin API and scripts/tool_pin_admin.py so both report the same
    count from the same parser.
    """
    try:
        return int(str(tag).split()[-1])
    except (ValueError, IndexError):  # pragma: no cover - a driver that changed the tag shape
        return 0


# Fire-and-forget write tasks. Strong references are REQUIRED: asyncio keeps
# only weak ones, so an unreferenced task can be garbage-collected mid-flight
# (the "Task was destroyed but it is pending" class of bug).
# MUTATED ONLY ON THE OWNING LOOP THREAD (audit 2026-12-21 P2-3 enabler): the
# loop-bound _write path adds/discards on the caller's loop, and the
# worker-thread bridge adds inside its call_soon_threadsafe callback;
# _write_done runs there too (it is the task's own done callback).
_WRITE_TASKS: set[asyncio.Task[Any]] = set()


# The gateway's MAIN event loop, captured so a write issued from a WORKER
# thread (audit 2026-12-21 P2-3 enabler: observe() behind asyncio.to_thread)
# can still reach the pool, which is bound to that loop — a worker thread has
# no loop of its own, so the pre-fix get_running_loop() dropped such writes.
# Captured in awarm() (boot, on the gateway loop) and opportunistically on the
# first loop-bound _write; None until one of those happens. Read/written
# without a lock on purpose: a module-global reference assignment is atomic
# under the GIL and every race here is benign (worst case a redundant capture,
# or one dropped write — the documented in-memory fallback).
_MAIN_LOOP: asyncio.AbstractEventLoop | None = None


def _capture_main_loop() -> None:
    """Remember the CURRENT running loop as the gateway main loop (if live).

    Called from awarm() (awaited on the gateway loop at boot) — the capture
    point that makes worker-thread pin writes possible in production. A
    RuntimeError (no running loop) or a closed loop leaves the previous
    capture untouched.
    """
    global _MAIN_LOOP
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # not on a loop: nothing to capture
    if not loop.is_closed():
        _MAIN_LOOP = loop


def _note_loop_bound_write(loop: asyncio.AbstractEventLoop) -> None:
    """Opportunistic capture from a loop-bound _write (audit 2026-12-21).

    Keeps the FIRST live loop seen and recaptures only once the captured one
    has closed, so a secondary loop cannot steal the worker-thread fallback
    from the gateway's main loop — while a test or restart sequence that runs
    on fresh loops still gets a live capture target.
    """
    global _MAIN_LOOP
    if _MAIN_LOOP is None or _MAIN_LOOP.is_closed():
        _MAIN_LOOP = loop


def _write_done(task: asyncio.Task[Any]) -> None:
    """Log a failed background write once; never raise into the loop."""
    _WRITE_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        _note_fault("write", exc)


class _DbPinBackend:
    """The gateway's tool_pins backend: one blocking read, fire-and-forget writes.

    THE READ (load) must finish BEFORE the first verdict (see the block comment
    above) and observe() is synchronous, so it cannot be awaited on the caller's
    loop. It runs on a short-lived helper thread that opens its OWN connection:
    the shared pool is bound to the app's event loop, so a pool fetch from
    another thread raises "attached to a different loop", while a standalone
    asyncpg.connect() is loop-local and safe there. Cost: one connect plus one
    SELECT, ONCE per process (a handful of milliseconds in-cluster).

    THE WRITES must never block the caller: on the event loop they are
    scheduled as tasks on the CALLER's loop; from a WORKER thread (observe()
    behind asyncio.to_thread — audit 2026-12-21 P2-3 enabler) they are
    scheduled on the captured gateway MAIN loop via call_soon_threadsafe and
    bridged with a concurrent.futures.Future, so _persist_save's confirmation
    still reaches _confirm_save. Both paths use the shared pool (no extra
    connection, no thread). A write that cannot be scheduled (no loop at all,
    or a closed main loop) is dropped: this backend returns a resolved-FAILED
    future (never None) so a dropped save leaves its FIRST_SEEN UNCONFIRMED and
    is never mistaken for a durable save / operator clear (CV2 P2-1); touch and
    clear ignore the return value and still never raise.

    A store whose load fails disables writes, so this class never has to guess
    whether it has read the approval it might otherwise overwrite.
    """

    def load(self) -> list[PersistedPin]:
        """Read every pin; raise on fault or timeout (the caller degrades)."""
        pins: list[PersistedPin] = []
        fault: BaseException | None = None

        def _target() -> None:
            nonlocal pins, fault
            try:
                pins = asyncio.run(self._aload())
            except BaseException as exc:  # re-raised to the caller (load() contract)
                fault = exc

        worker = threading.Thread(target=_target, name="tool-pin-load", daemon=True)
        worker.start()
        worker.join(LOAD_TIMEOUT_S)
        if worker.is_alive():
            # Daemon thread: it finishes (or dies) on its own; the process must
            # not wait for a wedged connection.
            raise TimeoutError(f"tool pin load did not finish within {LOAD_TIMEOUT_S}s")
        if fault is not None:
            raise fault
        return pins

    @staticmethod
    async def _aload() -> list[PersistedPin]:
        """Read every pin on a THROWAWAY connection (the caller's loop is busy).

        The DSN comes from Database._connect_kwargs() rather than being resolved
        again here: it is the one place that validates URL-mode vs discrete-mode
        configuration (fail-loud), and a second copy would drift.
        """
        conn = await asyncpg.connect(timeout=LOAD_TIMEOUT_S, **Database._connect_kwargs())
        try:
            return _rows_to_pins(await conn.fetch(_SELECT_ALL_SQL))
        finally:
            await conn.close()

    def save(self, server: str, tool: str, fingerprint: str) -> Any:
        # The task is returned so PinStore can keep the key UNCONFIRMED until the
        # durable write actually lands (a pending save is not a clear).
        return self._write(_SAVE_SQL, server, tool, fingerprint)

    def touch(self, server: str, tool: str, fingerprint: str) -> None:
        self._write(_TOUCH_SQL, server, tool, fingerprint)

    def clear(self) -> None:
        self._write(_CLEAR_SQL)

    @staticmethod
    def _write(sql: str, *args: Any) -> Any:
        """Schedule ONE statement; never block, never raise.

        Returns a task/future the caller can attach a done-callback to: an
        asyncio.Task on the on-loop path, a bridged concurrent.futures.Future
        on the worker-thread path, and a resolved-FAILED future when the write
        is dropped (CV2 P2-1 — never None from this backend).

        TWO CALLING CONTEXTS (audit 2026-12-21 P2-3 enabler):
          * ON the event loop (the classic path): create_task on THIS loop,
            byte-identical to the pre-fix behaviour. The live loop is also
            opportunistically captured as _MAIN_LOOP (when none is captured
            yet) so a later worker-thread write has somewhere to go.
          * In a WORKER thread (observe() reached via asyncio.to_thread): the
            pool is bound to the gateway's MAIN loop, so the statement is
            scheduled there via call_soon_threadsafe and a
            concurrent.futures.Future bridged to the created task is returned
            — _persist_save's add_done_callback / _confirm_save confirms
            FIRST_SEEN exactly as it does for a loop-bound asyncio.Task.

        DROPPED when no loop is running AND no live main loop is captured, or
        when scheduling on the captured loop fails: a dropped write returns a
        resolved-FAILED concurrent future (never None), so _persist_save's
        confirmation callback leaves the FIRST_SEEN UNCONFIRMED instead of
        mistaking the drop for an applied save (CV2 P2-1). touch()/clear()
        ignore the return value (best-effort, as before).
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            _note_loop_bound_write(loop)
            try:
                task = loop.create_task(db.execute(sql, *args))
            except Exception as exc:  # pragma: no cover - a loop closed under us
                _note_fault("write", exc)
                return _failed_write_future(exc)
            _WRITE_TASKS.add(task)
            task.add_done_callback(_write_done)
            return task
        # No running loop in THIS thread: a worker thread. Bridge the write to
        # the captured MAIN loop instead of dropping it.
        main = _MAIN_LOOP
        if main is None or main.is_closed():
            log.debug("tool_pin: pin write dropped - no running event loop (in-memory pinning)")
            # CV2 P2-1: a dropped write must NOT read as a confirmed save.
            return _failed_write_future(RuntimeError("pin write dropped: no live event loop captured"))
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()

        def _schedule() -> None:
            # Runs ON the main loop (call_soon_threadsafe): every _WRITE_TASKS
            # mutation stays on the loop thread, and db.execute is called
            # there too (the coroutine is loop-local).
            try:
                task = main.create_task(db.execute(sql, *args))
            except Exception as exc:  # pragma: no cover - a loop closed under us
                _note_fault("write", exc)
                if not fut.done():
                    fut.set_exception(exc)
                return
            _WRITE_TASKS.add(task)
            task.add_done_callback(_write_done)

            def _bridge(done_task: asyncio.Task[Any]) -> None:
                # Resolve the worker-thread future from the task's outcome so
                # _persist_save's confirmation callback fires exactly as it
                # does for a loop-bound task.
                if done_task.cancelled():
                    if not fut.done():
                        fut.cancel()
                    return
                exc = done_task.exception()
                if fut.done():
                    return
                if exc is not None:
                    fut.set_exception(exc)
                else:
                    fut.set_result(done_task.result())

            task.add_done_callback(_bridge)

        try:
            main.call_soon_threadsafe(_schedule)
        except RuntimeError as exc:  # pragma: no cover - loop closed between check and call
            _note_fault("write", exc)
            return _failed_write_future(exc)
        return fut


def _failed_write_future(exc: BaseException) -> concurrent.futures.Future[Any]:
    """A resolved-FAILED future for a DROPPED pin write (CV2 P2-1, 2026-12-21).

    _persist_save treats a None return as 'a synchronous backend already applied
    the write' and confirms the FIRST_SEEN durable. A dropped async write is the
    OPPOSITE of applied: returning None let the confirmation fire, clearing
    _unconfirmed so a later refresh that sees no row could treat it as an
    operator CLEAR and let the rewritten definition self-approve as FIRST_SEEN.
    The async backend therefore returns a future that reports failure — the
    done-callback in _persist_save sees the exception and leaves the key
    UNCONFIRMED (a pending/failed save is never mistaken for a clear).
    """
    fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
    fut.set_exception(exc)
    return fut


_DB_BACKEND: PinBackend | None = None
_BACKEND_LOCK = threading.Lock()


def default_backend() -> PinBackend | None:
    """The process-wide DB backend, or None when this process has no database.

    GATED ON db.pool, not on a settings knob, deliberately:
      * the gateway cannot serve a request without its database (db.connect() is
        fail-loud at startup), so "a pool exists" is exactly "this is the real
        gateway" -- persistence is a CONTROL, and a control must not have a
        switch an operator can silently leave off;
      * the unit suite runs with db.pool None, so PinStore() in a test stays
        byte-identical to the pre-persistence store: no connection attempt, no
        schema dependency, and no pins leaking between tests through a table.
    The positive result is cached (one backend per process); a None is NOT, so a
    store constructed after db.connect() still resolves one. (A store that
    already LOADED while the pool was absent stays memory-only for its LIFETIME
    and awarm() cannot rescue it — awarm() returns early for an already-loaded
    store, which is the opposite of what an earlier version of this comment
    claimed (corrected 2026-11-23 after cross-review). Restart the process, or
    build a fresh store after the pool exists.)
    """
    global _DB_BACKEND
    if _DB_BACKEND is not None:
        return _DB_BACKEND
    if getattr(db, "pool", None) is None:
        return None
    with _BACKEND_LOCK:
        if _DB_BACKEND is None:
            _DB_BACKEND = _DbPinBackend()
        return _DB_BACKEND


@dataclass(frozen=True)
class PinVerdict:
    """What ONE observation of a tool definition meant.

    `previous` is the fingerprint the store had on record: empty for
    FIRST_SEEN, the same digest for MATCH, and the APPROVED digest for CHANGED
    (the one the operator's grant was made against). `current` is what was
    just observed.
    """

    verdict: str
    previous: str = ""
    current: str = ""

    @property
    def changed(self) -> bool:
        return self.verdict == CHANGED

    @property
    def vanished(self) -> bool:
        return self.verdict == VANISHED


class PinStore:
    """Thread-safe (server, tool) -> fingerprint store, durable when it can be.

    TTL: `ttl_s` (seconds; 0 = never) is measured from when a fingerprint was
    RECORDED, not from its last observation. A continuously-observed tool
    therefore re-approves after the TTL, which is the point of a TTL -- a pin
    that could only expire on silence would never expire in a busy process.
    An expired entry is dropped and the next observation is FIRST_SEEN again.

    PERSISTENCE (2026-11-23, recommendation B2): a store loads the tool_pins
    table on FIRST USE, so a pin an EARLIER process approved is a MATCH, not a
    FIRST_SEEN -- a restart no longer re-approves the definitions being served.
    It writes through on first observation and (bounded) on MATCH, clears the
    table on reset(), and re-reads the table before issuing a refusal so an
    operator clearance served by a sibling replica is honoured without a restart
    (see _refresh_approvals). Pass `backend` to inject one (tests); omit it for the
    process-wide DB backend, which is None when this process has no database
    (the unit suite, or a store used before startup) -- the store then behaves
    exactly as the in-memory store it started as.
    """

    def __init__(self, ttl_s: float = 0.0, backend: PinBackend | None = None) -> None:
        self._lock = threading.Lock()
        # Serialises the ONE load. It cannot be _lock: a backend read is I/O and
        # must not be held against every observation in the process.
        self._load_lock = threading.Lock()
        # (server, tool) -> (fingerprint, recorded_at: time.monotonic())
        self._pins: dict[tuple[str, str], tuple[str, float]] = {}
        # (server, tool) -> monotonic time of that key's last last_seen write.
        self._touched: dict[tuple[str, str], float] = {}
        self.ttl_s = ttl_s
        self._backend = backend
        self._loaded = False
        self._persist_ok = True
        # Refusal-path re-read of the durable record (see _refresh_approvals):
        # serialised on its own lock (never _lock, never _load_lock) and
        # rate-limited so a burst of changed tools pays one round trip.
        self._refresh_lock = threading.Lock()
        self._last_refresh = 0.0
        # (server, tool) -> digest of a FIRST_SEEN whose durable write is not
        # yet confirmed. _reconcile must never drop one of these on an absent
        # row: a pending/failed save is NOT an operator clear (see _reconcile).
        self._unconfirmed: dict[tuple[str, str], str] = {}
        # (A memory miss whose durable re-read was skipped for the cooldown or
        # failed is never recorded/persisted -- see observe; no extra flag is
        # needed because the cooldown itself is that window.)

    # --- persistence ------------------------------------------------------

    def _ensure_loaded(self) -> bool:
        """Load persisted pins ONCE, before the first verdict.

        Returns True when THIS call performed the load (so observe can trust the
        just-taken snapshot for its first verdict without an immediate re-read),
        False when the store was already loaded.
        """
        if self._loaded:
            return False
        with self._load_lock:
            if self._loaded:
                return False
            backend = self._backend if self._backend is not None else default_backend()
            rows: list[PersistedPin] = []
            if backend is not None:
                try:
                    rows = backend.load()
                except Exception as exc:
                    # A store that could not READ the approvals must not WRITE:
                    # a FIRST_SEEN save would overwrite the very digest the failed
                    # load was supposed to protect (rule 1 in the block comment).
                    self._persist_ok = False
                    _note_fault("load", exc)
            if backend is None:
                self._persist_ok = False
            self._backend = backend
            self._absorb(rows)
            self._loaded = True
            return True

    def _absorb(self, rows: list[PersistedPin]) -> None:
        """Merge persisted pins into memory, converting first_seen to an AGE.

        The monotonic clock restarts with the process, so a row's first_seen is
        turned into "how long ago was this approved" and the in-memory
        recorded_at is back-dated by that age: the TTL then keeps counting across
        restarts instead of restarting with them.

        An observation this process already made WINS over the row (it is newer).
        That cannot normally happen -- the load precedes every observation -- but
        the merge must not depend on that ordering.
        """
        now_mono = time.monotonic()
        now_wall = time.time()
        with self._lock:
            for row in rows:
                key = (str(row.server), str(row.tool))
                if key in self._pins:
                    continue
                first_seen = float(row.first_seen or 0.0)
                # An unreadable (0.0) first_seen means "age unknown": treat the
                # pin as fresh rather than as infinitely old, so a bad row cannot
                # silently disable the defence it carries.
                # max(): clock skew, or a row from the future.
                age = max(now_wall - first_seen, 0.0) if first_seen > 0.0 else 0.0
                self._pins[key] = (str(row.fingerprint), now_mono - age)

    def _persist_save(self, key: tuple[str, str], fingerprint: str) -> None:
        """Write a FIRST_SEEN through to the backend (best-effort).

        The key was already marked unconfirmed with the memory pin (in observe,
        under the lock). A synchronous backend returning None confirms it here;
        a pending handle (the production asyncio.Task) confirms it from its
        done-callback; a raise or a failed task leaves it unconfirmed, which
        keeps the pin safe from a reconcile drop and keeps CHANGED refusing.
        """
        backend = self._backend
        if backend is None or not self._persist_ok:
            return
        try:
            pending = backend.save(key[0], key[1], fingerprint)
        except Exception as exc:
            _note_fault("save", exc)
            return
        add_done = getattr(pending, "add_done_callback", None)
        if not callable(add_done):
            self._confirm_save(key, fingerprint)
            return

        def _done(task: Any) -> None:
            try:
                failed = task.cancelled() or task.exception() is not None
            except Exception:
                failed = True
            if not failed:
                self._confirm_save(key, fingerprint)

        add_done(_done)

    def _confirm_save(self, key: tuple[str, str], fingerprint: str) -> None:
        """Mark a FIRST_SEEN durable once its write succeeded."""
        with self._lock:
            if self._unconfirmed.get(key) == fingerprint:
                self._unconfirmed.pop(key, None)

    def _persist_touch(self, key: tuple[str, str], fingerprint: str) -> None:
        """Refresh last_seen for a MATCH (best-effort; bounded by the caller)."""
        backend = self._backend
        if backend is None or not self._persist_ok:
            return
        try:
            backend.touch(key[0], key[1], fingerprint)
        except Exception as exc:
            _note_fault("touch", exc)

    async def awarm(self) -> None:
        """Load persisted pins on the CURRENT loop (pool-backed). OPTIONAL.

        The synchronous path (_ensure_loaded) pays one blocking round trip on the
        first relay request of a process. A gateway that awaits this after
        db.connect() -- in app.py's lifespan, next to the housekeeping start --
        pays it at boot instead. WIRED (2026-11-23): app.py's lifespan awaits
        this immediately after db.connect(), so the deployed gateway loads at
        boot and the sync path is only the fallback for a caller that skipped
        it. Both produce the same store.

        Idempotent and best-effort: a fault degrades to in-memory exactly like
        the sync path, and an already-loaded store returns immediately.

        SIDE EFFECT (audit 2026-12-21 P2-3 enabler): awarm is awaited on the
        gateway's loop at boot, so it also captures that loop as _MAIN_LOOP —
        the target worker-thread pin writes (asyncio.to_thread observe
        callers) bridge to. Capture happens even on the already-loaded early
        return: re-arming is idempotent and keeps the capture fresh.
        """
        _capture_main_loop()
        if self._loaded:
            return
        if self._backend is not None:
            # An injected backend owns the read; there is no pool to consult.
            self._ensure_loaded()
            return
        rows: list[PersistedPin] = []
        fault: Exception | None = None
        try:
            rows = _rows_to_pins(await db.fetch(_SELECT_ALL_SQL))
        except Exception as exc:
            fault = exc
        with self._load_lock:
            if self._loaded:
                return
            backend = default_backend()
            if backend is None or fault is not None:
                self._persist_ok = False
            if fault is not None:
                _note_fault("load", fault)
            self._backend = backend
            self._absorb(rows)
            self._loaded = True

    # --- operator re-approval and cross-replica refresh --------------------

    def _reconcile(self, rows: list[PersistedPin]) -> None:
        """Adopt the durable approvals as the in-memory set (see _refresh_approvals).

        The DB is the approval record that outlives this process and is shared
        with sibling replicas, so a refresh REPLACES memory with it:
          * a key in both with the SAME digest keeps its in-memory recorded_at
            (a routine refresh must not reset the TTL clock);
          * a changed row adopts the row's digest, back-dating recorded_at from
            the row's first_seen exactly like _absorb;
          * a key in memory that the table no longer holds is DROPPED (the
            operator cleared it elsewhere) -- UNLESS its FIRST_SEEN save is
            still unconfirmed here (pending asyncio task, or a failed write).
            A not-yet-durable save is not a clear: treating it as one used to
            let a rewrite that arrived while the save was in flight become
            FIRST_SEEN and self-approve.
        """
        now_mono = time.monotonic()
        now_wall = time.time()
        with self._lock:
            prior_pins = self._pins
            merged: dict[tuple[str, str], tuple[str, float]] = {}
            for row in rows:
                key = (str(row.server), str(row.tool))
                fingerprint = str(row.fingerprint)
                self._unconfirmed.pop(key, None)  # durable row present: confirmed
                prior = prior_pins.get(key)
                if prior is not None and prior[0] == fingerprint:
                    merged[key] = prior
                    continue
                first_seen = float(row.first_seen or 0.0)
                age = max(now_wall - first_seen, 0.0) if first_seen > 0.0 else 0.0
                merged[key] = (fingerprint, now_mono - age)
            for key, value in prior_pins.items():
                if key in merged:
                    continue
                if key in self._unconfirmed:
                    merged[key] = value
            self._pins = merged
            self._touched = {key: seen for key, seen in self._touched.items() if key in merged}

    def _refresh_approvals(self) -> str:
        """Re-read the durable approval record; "ok" | "cooldown" | "unavailable" | "fault".

        WHY (admin re-approval across replicas): a pin clearance served by ONE
        replica (the admin panel's POST, or the CLI deleting the row) is durable
        immediately, but a sibling replica still holds the retired digest in
        process memory. Without this re-read that replica would keep refusing the
        changed definition until it restarted -- the exact restart trap the
        admin lever exists to remove. A refusal is the ONLY place the store
        re-reads, so routine traffic pays nothing; the read is rate-limited to
        REFRESH_MIN_INTERVAL_S so a burst of changed tools pays one query, not
        one per tool.

        The outcomes matter to the caller:
          * "ok"          -- the table was re-read and reconciled; re-evaluate.
          * "cooldown"    -- a healthy store was rate-limited (cooldown or lock
                             busy); the durable record was NOT read this time.
          * "unavailable" -- no backend or a boot-degraded store: the documented
                             in-memory fallback; there is no durable record to
                             consult.
          * "fault"       -- the read was attempted and FAILED; report once.

        A CHANGED verdict refuses on every non-"ok" outcome (fail-safe). For a
        memory MISS, "cooldown" and "fault" mean the durable record for this key
        was NOT read, so observe must NOT record the miss or persist a
        FIRST_SEEN: an unread table may already hold an approval (a sibling's
        pin), and a write succeeding while the read was skipped/failed would
        overwrite it. The miss is offered for that observation only (the
        fail-open-on-fault rule) and the next observation retries the read.
        On "ok" the adopted record is re-evaluated (absent -> FIRST_SEEN, same
        digest -> MATCH, different -> CHANGED against the DB digest).

        Also used by recheck() on the refusal paths; there a non-"ok" outcome
        leaves the current in-memory verdict in place (still refused for
        CHANGED/VANISHED held in memory).
        """
        if not self._persist_ok:
            return "unavailable"
        backend = self._backend if self._backend is not None else default_backend()
        if backend is None:
            return "unavailable"
        if not self._refresh_lock.acquire(blocking=False):
            return "cooldown"
        try:
            now = time.monotonic()
            if now - self._last_refresh < REFRESH_MIN_INTERVAL_S:
                return "cooldown"
            self._last_refresh = now
            try:
                rows = backend.load()
                self._backend = backend
                self._reconcile(rows)
            except Exception as exc:
                # A refresh fault must never break the caller's turn: keep the
                # current verdict (the refusal stands) and report once.
                if "refresh" not in _FAULT_LOGGED:
                    _FAULT_LOGGED.add("refresh")
                    log.warning(
                        "tool_pin: pin persistence refresh failed - keeping current in-memory "
                        "verdicts (refusals stay refused; memory misses are not recorded) until "
                        "a durable read succeeds: %r",
                        exc,
                        exc_info=exc,
                    )
                return "fault"
            return "ok"
        finally:
            self._refresh_lock.release()

    def recheck(self, server: str, tool: str) -> str:
        """The live approved digest for one tool after a rate-limited durable re-read.

        Operator-facing refusal path: before a VANISHED / unverified / no-verdict
        refusal is issued, re-read the table so a clearance served by another
        replica is honoured here too. Returns "" when no pin is on record any
        more (the caller may then dispatch, exactly like a never-pinned tool).
        """
        self._ensure_loaded()
        self._refresh_approvals()
        return self.pinned(server, tool)

    def forget(self, server: str, tool: str) -> bool:
        """Forget ONE in-memory pin (operator clear; the DB row is the caller's job)."""
        key = (str(server), str(tool))
        with self._lock:
            existed = self._pins.pop(key, None) is not None
            self._touched.pop(key, None)
            self._unconfirmed.pop(key, None)
        return existed

    def forget_all(self) -> int:
        """Forget every in-memory pin (operator clear-all); returns how many."""
        with self._lock:
            removed = len(self._pins)
            self._pins.clear()
            self._touched.clear()
            self._unconfirmed.clear()
        return removed

    def live_pins(self) -> dict[tuple[str, str], str]:
        """Snapshot of the LIVE in-memory approvals (expired entries excluded)."""
        self._ensure_loaded()
        now = time.monotonic()
        with self._lock:
            return {
                key: fingerprint
                for key, (fingerprint, recorded_at) in self._pins.items()
                if not self._expired(recorded_at, now)
            }

    @property
    def durable(self) -> bool:
        """True when this store has a persistence backend (DB-backed approvals)."""
        self._ensure_loaded()
        return self._backend is not None

    @property
    def persistence_ok(self) -> bool:
        """False when the boot load failed or no backend exists: pins are in-memory only."""
        self._ensure_loaded()
        return self._persist_ok

    # --- observation ------------------------------------------------------

    def observe(self, server: str, tool: str, fp: str) -> PinVerdict:
        """Record/compare ONE observation. The ONLY mutator. Thread-safe.

        The durable approval record is re-read (rate-limited, see
        _refresh_approvals) before trusting a memory MISS as FIRST_SEEN and
        before issuing a CHANGED refusal:

          * a memory MISS whose durable row exists is NOT a first run: adopt the
            row -- MATCH if it holds the served digest, CHANGED against it if
            not. (Another replica may have pinned the tool after this process
            loaded, or an operator may have re-recorded it; a replica that booted
            before the pin existed must not overwrite the durable approval with
            FIRST_SEEN.)
          * a CHANGED verdict keeps refusing while the table still holds the
            approved old digest; a cleared row turns it into FIRST_SEEN (the
            documented meaning of a clear); a row holding the served digest
            turns it into MATCH.
          * a failed/degraded/cooldown refresh leaves FIRST_SEEN / CHANGED as
            they were. On the refusal side that is fail-safe (still refused); a
            memory miss on a store that could not load at boot stays the
            documented in-memory fallback.

        FIRST_SEEN's durable write is tracked as UNCONFIRMED until it lands
        (see _persist_save/_reconcile), so a pending or failed save is never
        mistaken for an operator clear by a concurrent refresh.
        """
        key = (str(server), str(tool))
        current = str(fp)
        # A load performed by THIS call is a fresh snapshot; don't pay a second
        # read for the first verdict. A store loaded earlier (boot awarm, or a
        # previous observe/pinned call) must re-read before trusting a MISS or a
        # CHANGED -- another replica may have changed the durable record since.
        fresh_snapshot = self._ensure_loaded()
        refreshed = False
        while True:
            now = time.monotonic()
            previous = ""
            write = ""
            with self._lock:
                recorded = self._pins.get(key)
                if recorded is not None and self._expired(recorded[1], now):
                    del self._pins[key]
                    recorded = None
                if recorded is None:
                    kind = "absent"
                elif recorded[0] == current:
                    kind = "match"
                    previous = recorded[0]
                    # The save IS this key's last_seen write, so a MATCH right after
                    # it must not pay a second one.
                    last = self._touched.get(key)
                    if last is None or (now - last) >= TOUCH_INTERVAL_S:
                        self._touched[key] = now
                        write = "touch"
                else:
                    # CHANGED: the APPROVED fingerprint STAYS on record. Re-pinning
                    # here would let a rug-pull approve itself on the next listing
                    # (change once, then MATCH forever) -- exactly the bypass this
                    # store exists to prevent. An operator re-approves by clearing
                    # the pin (admin API / CLI / reset()), never by the server
                    # changing again.
                    kind = "changed"
                    previous = recorded[0]
            if kind == "match":
                if write == "touch":
                    self._persist_touch(key, current)
                return PinVerdict(MATCH, previous, current)
            # Both a CHANGE and a memory MISS consult the durable record before
            # concluding: a sibling replica may have cleared, re-recorded or
            # created the approval since this process last read the table.
            result = ""
            if not refreshed and not fresh_snapshot:
                result = self._refresh_approvals()
                if result == "ok":
                    refreshed = True
                    continue
            fresh_snapshot = False
            if kind == "changed":
                return PinVerdict(CHANGED, previous, current)
            if result in ("fault", "cooldown"):
                # The durable record for this key was NOT read (a read fault, or
                # the healthy-store cooldown/lock-busy skip). Fail OPEN for this
                # one observation (the long-standing pinning-fault rule) but
                # record NOTHING and persist NOTHING: the unread table may hold
                # a sibling's approval, and a save that succeeds while the read
                # was skipped/failed would overwrite it (durable self-approval).
                # The next observation past the cooldown retries the read.
                return PinVerdict(FIRST_SEEN, "", current)
            # Memory MISS after a successful durable re-read: record FIRST_SEEN.
            # The lock is retaken because another thread may have observed the
            # key while _refresh_approvals ran; a loser re-evaluates instead of
            # overwriting the winner.
            now = time.monotonic()
            with self._lock:
                recorded = self._pins.get(key)
                if recorded is None:
                    self._pins[key] = (current, now)
                    # Mark the durable write unconfirmed BEFORE releasing the lock:
                    # a concurrent refresh that sees no DB row yet must keep this
                    # pin instead of mistaking a pending save for an operator clear.
                    self._unconfirmed[key] = current
                    self._touched[key] = now
                    first = True
                else:
                    first = False
            if first:
                # Persistence happens OUTSIDE the lock: a backend call (a DB round
                # trip in production) must never serialise every observation in the
                # process behind it. The store's own state is already consistent.
                self._persist_save(key, current)
                return PinVerdict(FIRST_SEEN, "", current)

    def pinned(self, server: str, tool: str) -> str:
        """The fingerprint on record for one tool, or "" (also when expired)."""
        self._ensure_loaded()
        with self._lock:
            recorded = self._pins.get((str(server), str(tool)))
            if recorded is None or self._expired(recorded[1], time.monotonic()):
                return ""
            return recorded[0]

    def pinned_keys(self) -> list[tuple[str, str]]:
        """Every (server, tool) with a LIVE pin. Snapshot; expired entries drop.

        Used by the offer pass to notice a pinned tool that is ABSENT from the
        listing it should have appeared in (the vanished-tool bypass). With
        persistence this also lists pins an EARLIER process approved, which is
        the point: "rewrite it, then omit it, then wait for a restart" stops
        being a bypass.
        """
        self._ensure_loaded()
        now = time.monotonic()
        with self._lock:
            return [key for key, recorded in self._pins.items() if not self._expired(recorded[1], now)]

    def reset(self) -> None:
        """Forget every pin (tests, and an operator-initiated re-approval).

        With persistence this clears the TABLE too: a re-approval that only
        survived until the next restart would resurrect the digest the operator
        just retired.

        DEGRADED MODE IS REFUSED, LOUDLY (2026-11-23, cross-review): when the
        process could not READ the approvals (a boot-time load fault — the very
        scenario this persistence exists for), clearing the table would destroy
        records it never saw. So the clear is skipped and a WARNING is logged;
        the in-memory reset still takes effect. The operator must know the table
        was not cleared, because otherwise their re-approval is silently inert
        until the next healthy boot.
        """
        with self._lock:
            self._pins.clear()
            self._touched.clear()
            self._unconfirmed.clear()
        backend = self._backend if self._backend is not None else default_backend()
        if backend is None:
            return
        if not self._persist_ok:
            log.warning(
                "tool pin reset did NOT clear the tool_pins table: persistence is degraded "
                "(the boot load failed), so the stored approvals were never read. The "
                "in-memory reset took effect; the table still holds the retired digests and "
                "they will be adopted on the next healthy boot — clear the table by hand if "
                "that is not what you want.",
            )
            return
        try:
            backend.clear()
        except Exception as exc:
            _note_fault("clear", exc)

    def __len__(self) -> int:
        self._ensure_loaded()
        with self._lock:
            return len(self._pins)

    def _expired(self, recorded_at: float, now: float) -> bool:
        ttl = self.ttl_s
        return ttl > 0 and (now - recorded_at) > ttl


def dispatch_refusal(server: Any, tool: Any, verdict: PinVerdict) -> str:
    """The tool-result text that REFUSES one dispatch. PURE and non-empty.

    WHY (dispatch gate, 2026-11-10): removing a changed tool from the OFFERED
    surface is not a gate. A model that names it from CONVERSATION HISTORY (a
    replayed tool_calls turn, a definition it read before the rewrite) never
    consults the offer, so block mode alone was a speed bump. The relay
    re-checks the pin when the call ARRIVES and returns this text instead of
    dispatching upstream.

    SHAPE: an ORDINARY tool error. The caller appends it as a normal
    role=tool result (same tool_call_id, a non-empty string starting
    "error:"), so the relay loop keeps iterating and the model can
    self-correct -- a refusal that broke the loop would be worse than the
    attack. It names <server>__<tool> and BOTH digests, so an operator
    reading a trace can tell WHICH definition changed and what it changed
    from, and it says the definition changed SINCE APPROVAL (not that the
    call was malformed) so the model does not simply retry the same call.
    """
    return (
        f"error: the gateway refused to run {server}__{tool}: its definition changed since this"
        f" grant approved it (approved fingerprint {verdict.previous or 'unknown'}, current"
        f" {verdict.current or 'unknown'}), so the call was NOT executed."
        " Ask the operator to re-approve the tool, or use a different tool."
    )


def vanished_refusal(server: Any, tool: Any, approved: str) -> str:
    """The tool-result text that REFUSES a dispatch whose tool VANISHED.

    WHY (2026-11-10, cross-validation P0): the ACL is NAME-based and the pin
    was only consulted for tools PRESENT in the listing. A server could pin a
    harmless definition, rewrite it, then OMIT the tool from tools/list (or
    fail the listing): no verdict was recorded, the dispatch gate found no
    entry, and the rewritten definition ran ungated forever. A tool the store
    still holds a live pin for, but which is absent from the listing, is
    therefore refused in block mode -- the definition the grant approved is
    no longer on offer, so the NAME must not be executable. A tool that was
    NEVER pinned still fails open (first run / restart).

    SHAPE: an ordinary tool error, like dispatch_refusal, so the relay loop
    keeps iterating and the model can self-correct.
    """
    return (
        f"error: the gateway refused to run {server}__{tool}: it vanished from the listing since"
        f" this grant approved it (approved fingerprint {approved or 'unknown'}), so the call was"
        " NOT executed. The tool may have been renamed, hidden, or its server's listing may have"
        " failed. Ask the operator to re-approve the tool, or use a different tool."
    )

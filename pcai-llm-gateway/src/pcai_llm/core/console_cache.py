"""Postgres-backed read cache for the admin console's main-window queries.

WHY: the admin console Usage and Traces tabs re-run full-ledger / full-trace
aggregates on every load. The three main windows the console offers — last 24
hours, last 7 days, and the 366-day cap ("max") — are the expensive ones, and
the same aggregate used to be recomputed once per viewer per page load. Caching
those windows in POSTGRES (not in process memory) lets every replica share one
entry: a live refresh served by one pod is immediately visible to the others,
and a rolling deploy does not start from a cold per-process cache.

CONTRACT:
  * Only the MAIN LEVELS (LEVELS below) are cached. Any other window
    (30/90/365-day, custom since/until) keeps the old live behaviour.
  * TTL comes from settings.console_cache_refresh_s (default 300s). 0 (or
    negative) is the kill switch: get_or_compute never touches the cache table
    and the prefetch loop never starts.
  * refresh=True bypasses the read, computes live, and overwrites the entry
    (the console's refresh button).
  * Cache reads/writes are best-effort: a DB fault on the cache path is
    swallowed (log.debug) and the live payload is still served. Loader
    exceptions are NOT swallowed — a 400 from the window guard or a query
    error must reach the caller exactly as it did before caching existed.
  * A background prefetcher (start/stop, wired in app.lifespan) keeps the
    registered main-window entries fresh. It skips an entry another replica
    refreshed within the last half-TTL, so N replicas do not run N redundant
    24h/7d/366d aggregates on one cadence.
  * Rows are pure cache state: housekeeping prunes any entry older than 7 days.
    Main-level rows are kept fresh by the prefetcher; filtered views (which
    nothing refreshes) age out.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import TypeAdapter

from ..config import settings
from ..db import db

log = logging.getLogger(__name__)

# The windows the console caches. 'max' is the hard query-cost cap the usage
# and trace endpoints enforce (366 days) — the widest option the console labels
# "Max". Values are the span subtracted from now for the window start.
LEVELS: dict[str, timedelta] = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "max": timedelta(days=366),
}

# Slack for legacy since-only callers: a client that computed "24h ago" a few
# seconds before the request still lands on the 24h level instead of missing
# it by milliseconds and falling back to a live (uncached) window.
_LEVEL_TOLERANCE = timedelta(seconds=120)

Loader = Callable[[], Awaitable[Any]]
# One adapter for the whole module: FastAPI's annotated-route serialization is
# pydantic JSON mode, so Any is the exact type shape the routes expose.
_PAYLOAD_ADAPTER: TypeAdapter[Any] = TypeAdapter(Any)

_SELECT_SQL = (
    "SELECT payload, computed_at, "
    "EXTRACT(EPOCH FROM (now() - computed_at))::float AS age_s "
    "FROM console_cache WHERE cache_key = $1"
)
_UPSERT_SQL = (
    "INSERT INTO console_cache (cache_key, payload, computed_at) VALUES ($1, $2::jsonb, now()) "
    "ON CONFLICT (cache_key) DO UPDATE SET payload = EXCLUDED.payload, computed_at = now()"
)

# Registered prefetch entries: cache key -> zero-arg async loader. Populated by
# the route modules at import (routes_admin._register_console_prefetch).
_prefetch_loaders: dict[str, Loader] = {}
_task: asyncio.Task | None = None

# Bounded fan-out for one prefetch pass (audit P3): the pass used to run every
# registered key SEQUENTIALLY, so a 12-key registration paid 12 serial heavy
# aggregates per cadence. The semaphore caps concurrent loaders at 3.
_PREFETCH_CONCURRENCY = 3

# Per-key in-process single-flight for get_or_compute: while one computation
# for a key is in flight, concurrent viewers of the same key await the SAME
# task instead of each running the heavy aggregate. Keyed by cache_key; the
# entry is removed by a done callback whether the task succeeds, fails or is
# cancelled (a failed leader propagates its exception to the followers, who
# then retry on their next call).
_inflight: dict[str, asyncio.Task[tuple[Any, dict[str, Any]]]] = {}


def _raw_ttl() -> int:
    """settings.console_cache_refresh_s as an int (0 on a malformed value)."""
    try:
        return int(settings.console_cache_refresh_s or 0)
    except (TypeError, ValueError):
        return 0


def enabled() -> bool:
    """True when the cache is on (refresh_s > 0). 0 = kill switch."""
    return _raw_ttl() > 0


def ttl_s() -> int:
    """Effective TTL in seconds (0 when disabled; never negative)."""
    return max(0, _raw_ttl())


def validate_level(level: str) -> str:
    """Normalize a level name (strip + lower); ValueError on anything else.

    The level comes from a query string, so case/whitespace are tolerated
    (" 24H " -> "24h") — the error names the whole allowed set so a typo gets
    a precise 400 instead of a silent fallback to a live window.
    """
    norm = str(level).strip().lower() if level is not None else ""
    if norm not in LEVELS:
        raise ValueError("level must be one of " + str(sorted(LEVELS)))
    return norm


def level_window(level: str) -> tuple[datetime, datetime]:
    """(since, until) for a main level: UTC-aware, until = now, since = now - span.

    Raises ValueError for an unknown level (validate_level owns the message).
    """
    norm = validate_level(level)
    now = datetime.now(UTC)
    return now - LEVELS[norm], now


def infer_level(since: datetime | None, until: datetime | None) -> str | None:
    """Map a legacy since-only window to a main level, or None.

    ONLY a since with NO explicit until can be a main level: a canned custom
    end (the quarterly/yearly chargeback range pins BOTH ends) must always
    stay live even if its length happens to land near 24h/7d/366d. `until`
    here is the caller's explicit bound, NOT the synthesized now a resolver
    may compute alongside since — passing that would disable inference.

    The map is deliberately narrow: age = now - since (UTC), matched against
    the main spans with +/-120s slack for 24h, 7d AND max. The slack exists
    for the client clock/request-latency gap on a legacy `since=now-366d` Max
    request; it is NOT a licence to narrow a genuinely wider range (a since
    12h past 366d is a non-level live window, or a 400 past the bounded-window
    cap — never a silent truncation to 366d). Anything else stays live.
    """
    if since is None or until is not None:
        return None
    now = datetime.now(UTC)
    since_utc = since.replace(tzinfo=UTC) if since.tzinfo is None else since.astimezone(UTC)
    age = now - since_utc
    if abs(age - LEVELS["24h"]) <= _LEVEL_TOLERANCE:
        return "24h"
    if abs(age - LEVELS["7d"]) <= _LEVEL_TOLERANCE:
        return "7d"
    max_span = LEVELS["max"]
    if max_span - _LEVEL_TOLERANCE <= age <= max_span + _LEVEL_TOLERANCE:
        return "max"
    return None


def make_key(namespace: str, level: str, **params: Any) -> str:
    """Deterministic cache key: namespace + level + canonical JSON of params.

    Sorted keys + tight separators make the key stable across processes and
    Python versions; default=str keeps a UUID/datetime param from raising (the
    routes spell those as str already, but a future caller may not).
    """
    return f"{namespace}:{level}:" + json.dumps(params, sort_keys=True, separators=(",", ":"), default=str)


def _meta(
    *,
    enabled_flag: bool,
    level: str | None,
    hit: bool,
    refreshed: bool,
    cached_at: str | None,
    age_s: float | None,
    ttl: int,
) -> dict[str, Any]:
    """The cache block every cached response carries (identical keys always)."""
    return {
        "enabled": enabled_flag,
        "level": level,
        "hit": hit,
        "refreshed": refreshed,
        "cached_at": cached_at,
        "age_s": age_s,
        "ttl_s": ttl,
    }


def _iso(value: Any) -> str | None:
    """ISO string for a computed_at (datetime from asyncpg, or a fake's str)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.isoformat()
    return str(value)


def _decode_payload(raw: Any) -> Any:
    """JSONB column -> Python value. asyncpg returns jsonb as str; accept
    dict/list too so a driver/fake that pre-decodes works either way."""
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    if isinstance(raw, str):
        return json.loads(raw)
    return raw


def _encode_payload(payload: Any) -> str:
    """Serialize EXACTLY as FastAPI serializes the live annotated response.

    The console routes return `dict[str, Any]` / `list[dict[str, Any]]` / `Any`,
    so FastAPI 0.143 serializes through pydantic's JSON mode (`TypeAdapter`),
    NOT `jsonable_encoder`. That matters for values whose two encoders differ:
    `Decimal` (DB NUMERIC columns) -> a JSON STRING live, but a JSON NUMBER via
    jsonable_encoder; UTC datetime -> `Z` live, but `+00:00` via jsonable_encoder.
    Storing pydantic's own output means a cache hit re-serializes to the same
    JSON values and types as the live query, not merely the same instant.
    (Postgres JSONB may canonicalise object key order; JSON objects are
    unordered, so only order-sensitive consumers could observe that.)
    """
    return _PAYLOAD_ADAPTER.dump_json(payload).decode("utf-8")


async def _write(key: str, payload: Any) -> bool:
    """Best-effort upsert. Never raises (except cancellation); True = stored."""
    try:
        body = _encode_payload(payload)
        await db.execute(_UPSERT_SQL, key, body)
        return True
    except asyncio.CancelledError:
        raise
    except Exception:
        log.debug("console_cache: write failed for %s", key, exc_info=True)
        return False


async def get_or_compute(
    key: str,
    loader: Loader,
    *,
    refresh: bool = False,
    level: str | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Return (payload, cache_meta) for one cache key — single-flight per key.

    Concurrent callers for the SAME key await one in-flight computation rather
    than each running the heavy aggregate (audit P3); the followers receive the
    leader's (payload, meta). A leader exception propagates to every follower
    (loader errors are not swallowed — see _get_or_compute_uncached), and a
    cancelled leader's task keeps running for any follower still awaiting it
    (shield), then cleans itself up via the done callback.

    Cache semantics are unchanged from _get_or_compute_uncached: disabled ->
    live; refresh -> live + overwrite; fresh hit -> cached; miss/stale ->
    compute + store.
    """
    existing = _inflight.get(key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)
    task: asyncio.Task[tuple[Any, dict[str, Any]]] = asyncio.create_task(
        _get_or_compute_uncached(key, loader, refresh=refresh, level=level)
    )
    _inflight[key] = task

    def _done(done: asyncio.Task[tuple[Any, dict[str, Any]]]) -> None:
        if _inflight.get(key) is done:
            _inflight.pop(key, None)
        if not done.cancelled():
            # Retrieve so a cancelled leader cannot leave an unretrieved-exception
            # warning behind; awaiters still receive the exception normally.
            done.exception()

    task.add_done_callback(_done)
    return await asyncio.shield(task)


async def _get_or_compute_uncached(
    key: str,
    loader: Loader,
    *,
    refresh: bool = False,
    level: str | None = None,
) -> tuple[Any, dict[str, Any]]:
    """The cache read/compute/write body behind get_or_compute's single-flight.

    Flow:
    - disabled (ttl <= 0): compute live, never touch the cache table; meta says
      enabled=False, ttl_s=0.
    - refresh=True: skip the read, compute live, upsert, report refreshed=True.
    - otherwise: read the row; a fresh hit (age_s <= ttl) returns the decoded
      payload with hit=True. A miss/stale row computes, upserts, reports
      refreshed=True.
    Loader exceptions (e.g. HTTPException 400 from the axis guard) propagate
    untouched; cache DB faults are swallowed and the live payload is returned.
    """
    ttl = ttl_s()
    if ttl <= 0:
        return await loader(), _meta(
            enabled_flag=False,
            level=level,
            hit=False,
            refreshed=False,
            cached_at=None,
            age_s=None,
            ttl=0,
        )
    if not refresh:
        try:
            row = await db.fetchrow(_SELECT_SQL, key)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug("console_cache: read failed for %s", key, exc_info=True)
            row = None
        if row is not None:
            try:
                payload = _decode_payload(row["payload"])
                age_s = float(row["age_s"])
                computed_at = row["computed_at"]
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("console_cache: unreadable row for %s — recomputing", key, exc_info=True)
            else:
                if age_s <= ttl:
                    return payload, _meta(
                        enabled_flag=True,
                        level=level,
                        hit=True,
                        refreshed=False,
                        cached_at=_iso(computed_at),
                        age_s=round(age_s, 1),
                        ttl=ttl,
                    )
    # Miss, stale, or refresh=True: compute live FIRST (loader errors propagate)
    # and only then touch the cache. `cached_at` is stamped now even if the
    # write itself fails — the payload served IS fresh; the failure only means
    # the next reader will not get the hit.
    payload = await loader()
    await _write(key, payload)
    return payload, _meta(
        enabled_flag=True,
        level=level,
        hit=False,
        refreshed=True,
        cached_at=datetime.now(UTC).isoformat(),
        age_s=0.0,
        ttl=ttl,
    )


def register_prefetch(key: str, loader: Loader) -> None:
    """Register a zero-arg async loader for the background prefetch pass.

    Re-registering the same key replaces its loader (idempotent at import),
    so a module reload never doubles the work.
    """
    _prefetch_loaders[key] = loader


async def _existing_age_s(key: str) -> float | None:
    """Age in seconds of an existing cache row; None = no row (or no age)."""
    row = await db.fetchrow(_SELECT_SQL, key)
    if row is None:
        return None
    age_s = row["age_s"]
    return float(age_s) if age_s is not None else None


async def _prefetch_one(key: str, loader: Loader, ttl: int) -> bool:
    """One registered key's prefetch: skip if fresh, else load + upsert.

    Per-key failures are swallowed (log.debug) so one bad view never starves
    the others; CancelledError is re-raised for shutdown. True = stored.
    """
    try:
        try:
            age_s = await _existing_age_s(key)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug("console_cache: prefetch age read failed for %s", key, exc_info=True)
            age_s = None
        if age_s is not None and age_s <= ttl * 0.5:
            return False
        payload = await loader()
        return await _write(key, payload)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.debug("console_cache: prefetch skipped %s", key, exc_info=True)
        return False


async def _prefetch_pass() -> int:
    """Refresh every registered entry that is missing or older than half-TTL.

    The half-TTL skip is the cross-replica courtesy: when N pods share one
    table, the first pod to refresh pushes age_s to ~0 and the rest see a
    fresh row and skip, instead of every pod running the same N-hour aggregate
    on the same cadence. Keys run CONCURRENTLY under a bound of
    _PREFETCH_CONCURRENCY (audit P3: the pass used to be strictly sequential,
    so 12 registered keys meant 12 serial heavy aggregates per cadence).
    Per-key failures are swallowed (log.debug) so one bad view never starves
    the others; CancelledError is re-raised for shutdown.
    Returns the number of entries actually stored.
    """
    ttl = ttl_s()
    if ttl <= 0:
        return 0
    items = list(_prefetch_loaders.items())
    if not items:
        return 0
    semaphore = asyncio.Semaphore(_PREFETCH_CONCURRENCY)

    async def _bounded(key: str, loader: Loader) -> bool:
        async with semaphore:
            return await _prefetch_one(key, loader, ttl)

    results = await asyncio.gather(
        *(_bounded(key, loader) for key, loader in items),
        return_exceptions=True,
    )
    refreshed = 0
    for result in results:
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, BaseException):
            # Defensive: _prefetch_one already swallows non-cancellation faults.
            log.debug("console_cache: prefetch task failed", exc_info=result)
            continue
        if result:
            refreshed += 1
    return refreshed


async def _loop() -> None:
    """Prefetch immediately, then once per TTL; exits when the TTL becomes 0."""
    while True:
        ttl = ttl_s()
        if ttl <= 0:
            log.info("console cache prefetch loop exiting (refresh_s <= 0)")
            return
        try:
            await _prefetch_pass()
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - defensive; _prefetch_pass isolates keys
            log.debug("console_cache: prefetch pass failed", exc_info=True)
        # Re-read AFTER the pass: the operator can flip refresh_s to 0 while a
        # pass is running, and the kill switch must take effect before sleeping
        # for the old TTL (the next pass recomputes a fresh window anyway).
        next_ttl = ttl_s()
        if next_ttl <= 0:
            log.info("console cache prefetch loop exiting (refresh_s <= 0)")
            return
        await asyncio.sleep(max(1.0, float(next_ttl)))


async def start() -> None:
    """Start the background prefetch loop (idempotent; lifespan hook).

    No-op when the cache is disabled (refresh_s <= 0) or the task is already
    running. Defensive by contract: it only orders a task, it never awaits a
    loader, so a cold/unconnected DB cannot block boot.
    """
    global _task
    ttl = ttl_s()
    if ttl <= 0:
        return
    if _task is not None and not _task.done():
        return
    _task = asyncio.create_task(_loop(), name="console-cache")
    log.info("console cache prefetch started (ttl %ds, %d loader(s))", ttl, len(_prefetch_loaders))


async def stop() -> None:
    """Cancel the prefetch loop (idempotent, never raises)."""
    global _task
    task = _task
    _task = None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        log.warning("console cache: stop did not complete cleanly", exc_info=True)


def reset() -> None:
    """Test seam: cancel the task without awaiting (same contract as
    housekeeping/health_probe reset). Registered prefetch loaders are NOT
    cleared — they are import-time wiring, not runtime state."""
    global _task
    if _task is not None and not _task.done():
        _task.cancel()
    _task = None
    # Single-flight entries are owned by their awaiting callers; the map is
    # cleared here so an isolated test starts with no stale keys (a still-
    # running task cleans itself up through its done callback).
    _inflight.clear()


__all__ = [
    "LEVELS",
    "enabled",
    "get_or_compute",
    "infer_level",
    "level_window",
    "make_key",
    "register_prefetch",
    "reset",
    "start",
    "stop",
    "ttl_s",
    "validate_level",
]

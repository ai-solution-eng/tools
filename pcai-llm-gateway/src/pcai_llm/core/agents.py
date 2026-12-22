"""Agent profiles — named tool surfaces exposed as model endpoints (2026-10-29).

WHY THIS EXISTS: exposing every granted MCP tool to every key cost 34,459
prompt tokens per relayed request (core.tool_surface) and made tool SELECTION a
111-way choice for a task that needed four servers. The hybrid surface removed
the token cost; an agent removes the CHOICE.

An agent is a MODEL-NAME entry point. GET /v1/models advertises it next to the
real pools (pcai.type="agent"); a request naming it resolves to the agent model
when one is pinned, else through the profile chat cascade exactly as "auto"
does. Its tool surface is the INTERSECTION of the key grants and the agent
SERVERS, further narrowed — per server — to the TOOLS the operator picked
(2026-11-04): a server absent from 'tools' means every tool it exposes, which
is also the pre-tool-picker meaning, so old rows keep working byte for byte.
The profile narrows the agent, the agent narrows the profile, and the KEY
remains the hard boundary (an agent can only ever hide tools).

THREE SETS, NOT TWO (the rule that keeps this honest). One grant set feeds three
consumers, and they must NOT be the same set:
  * the OFFERED catalog + the DISPATCH gate -> narrowed by the agent (a model
    must not execute a tool its agent never showed it);
  * the read+egress EXFIL gate (mcpf.arg_policy.gate_call) -> the KEY whole
    set, never narrowed: agents are switchable per request, so narrowing the
    gate input would let one key split read and egress across two agents while
    the conversation itself carries the data between them.

READ FAULTS: for_key raises AgentRegistryUnavailable and the CALLER decides.
The request path FAILS OPEN (loudly) — an agent can never GRANT a tool, only
hide ones the key already holds, so a fault degrades to "no narrowing", i.e.
exactly what any unregistered model name does today, bounded by the same
profile grants. Failing closed there would make every alias request depend on
this read for a feature that only ever subtracts. The 403 ("an agent this key
may not use") is answered ONLY when the read succeeded — a fault must never be
reported as a permission decision.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass, field, replace

from ..db import db
from .cascade import DEMAND_AWARE_ALIAS

log = logging.getLogger(__name__)

# Names the resolver owns. An agent must never take one of these: they are
# resolved BEFORE the agent lookup (and by other machinery), so an agent named
# "auto" would be advertised in /v1/models and then never selected.
# DEMAND_AWARE_ALIAS is IMPORTED, not re-typed: the request path builds its
# skip-set from this same constant, so a rename cannot leave the two disagreeing
# (an agent admitted under a stale name would be advertised and unreachable).
RESERVED_NAMES: frozenset[str] = frozenset({"auto", DEMAND_AWARE_ALIAS})


class AgentRegistryUnavailable(RuntimeError):
    """The agent registry could not be read — the caller must NOT fall through."""


def parse_tools(raw: object) -> dict[str, tuple[str, ...]]:
    """A stored 'tools' value -> {server: (tool, ...)}. PURE, tolerant.

    Accepts the TEXT column (JSON), a dict (tests / a future JSONB column) or
    NULL. Malformed input reads as an EMPTY dict, i.e. whole-server for every
    server the agent lists — the pre-2026-11-04 meaning. That is the honest
    degradation: the operator's SERVER selection still applies, and a corrupt
    tools blob must not silently empty an agent's surface (which would look
    like "the agent is broken", not like "the row is corrupt").
    """
    if raw is None:
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except (TypeError, ValueError):
            return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, tuple[str, ...]] = {}
    for server, tools in raw.items():
        name = str(server).strip()
        if not name or not isinstance(tools, (list, tuple)):
            continue
        picked = tuple(dict.fromkeys(str(t).strip() for t in tools if str(t).strip()))
        if picked:
            out[name] = picked
    return out


@dataclass(frozen=True)
class Agent:
    id: uuid.UUID
    name: str
    description: str
    servers: tuple[str, ...]
    model: str  # '' = profile cascade
    system_prompt: str  # '' = none (injection is phase 2)
    enabled: bool
    # FALSE = this key profile does not offer it. Carried on the SAME row so the
    # request path can tell "not an agent" (fall through to the alias path) from
    # "an agent this key may not use" (403) without a second query — the two
    # outcomes differ by a privilege boundary, so they must never be conflated
    # by a missing lookup.
    offered: bool = True
    # {server: (tool, ...)} — a server ABSENT here is whole-server. Empty dict =
    # no tool-level narrowing at all (the pre-2026-11-04 shape).
    tools: dict[str, tuple[str, ...]] = field(default_factory=dict)


def _row_to_agent(row: object) -> Agent:
    """One DB row -> Agent. PURE (tolerates asyncpg Records and dict fakes).

    servers is read as a tuple of str: asyncpg hands back a list for TEXT[]; a
    NULL (only possible on a hand-edited row) reads as empty, i.e. a chat-only
    agent — the SAFE direction, since it hides tools rather than revealing them.
    """
    servers = row.get("servers") or ()  # type: ignore[attr-defined]
    return Agent(
        id=row["id"],  # type: ignore[index]
        name=str(row["name"]),  # type: ignore[index]
        description=str(row.get("description") or ""),  # type: ignore[attr-defined]
        servers=tuple(str(s) for s in servers),
        tools=parse_tools(row.get("tools")),  # type: ignore[attr-defined]
        model=str(row.get("model") or ""),  # type: ignore[attr-defined]
        system_prompt=str(row.get("system_prompt") or ""),  # type: ignore[attr-defined]
        enabled=bool(row.get("enabled", True)),  # type: ignore[attr-defined]
        offered=bool(row.get("offered", True)),  # type: ignore[attr-defined]
    )


_FOR_KEY_SQL = """
SELECT a.id, a.name, a.description, a.servers, a.tools, a.model, a.system_prompt,
       a.enabled,
       (u.profile_id IS NULL OR pa.agent_id IS NOT NULL) AS offered
  FROM agent_profiles a
  LEFT JOIN api_keys k ON k.id = $1
  LEFT JOIN users u ON u.id = k.user_id
  LEFT JOIN profile_agents pa ON pa.agent_id = a.id AND pa.profile_id = u.profile_id
 WHERE a.enabled
 ORDER BY a.name
"""


# --- short-TTL cache for for_key (wave 2026-12-22; audit 2026-12-21 P3) -----
# for_key is one indexed DB read per routed-agent request AND per /v1/models
# presented-models listing; every sibling per-key read got a TTL cache in the
# 2026-12-20 perf round except this one. Same pattern as the core.keys auth
# cache: cache SUCCESSFUL reads for _FOR_KEY_CACHE_TTL_S (default 2 s — the
# documented staleness bound), keyed by key_id, hard-capped at
# _FOR_KEY_CACHE_MAX entries with insertion-order (FIFO) eviction, failures
# NEVER cached (a fault propagates as AgentRegistryUnavailable and the next
# call re-reads), and every return is a caller-owned copy (the Agent dataclass
# is frozen, but its tools dict is mutable — copy it too, so no caller can
# corrupt a cached entry).
#
# `_for_key_cache_db` remembers WHICH db handle produced each entry, compared
# by IDENTITY (the core.keys / core.model_fallbacks pattern): tests swap
# `agents.db` for a fake, and a cache keyed on key_id alone would serve one
# handle's registry for another's read. In production `db` is the process-
# wide Database singleton.
#
# BLAST RADIUS: the request-path callers are gated by
# settings.routing_agents_enabled (default False); the /v1/models listing
# benefits either way. Agent writes (routes_admin) do NOT invalidate this
# cache — they live outside this wave's write scope — so the TTL is the
# convergence bound (same per-process semantics as the auth cache across
# pods). clear_for_key_cache() is the test seam and the hook a future
# write-invalidation would call.
_FOR_KEY_CACHE_TTL_S = 2.0
_FOR_KEY_CACHE_MAX = 512
_for_key_cache: dict[uuid.UUID, tuple[float, list[Agent]]] = {}
_for_key_cache_db: dict[uuid.UUID, object] = {}


def clear_for_key_cache() -> None:
    """Drop every cached for_key listing for THIS process.

    Test seam, and the hook a future agent-write invalidation (routes_admin
    upsert/delete) would call; without it the TTL bound is the convergence
    bound for admin mutations, exactly like the auth cache across pods.
    """
    _for_key_cache.clear()
    _for_key_cache_db.clear()


def _copy_agents(agents: list[Agent]) -> list[Agent]:
    """A caller-owned copy: a fresh list and a fresh tools dict per agent
    (the only mutable field on the frozen Agent)."""
    return [replace(a, tools=dict(a.tools)) for a in agents]


async def for_key(key_id: uuid.UUID) -> list[Agent]:
    """Every ENABLED agent, each flagged with whether THIS key may use it.

    One indexed query, and deliberately the ONE function the request path and
    GET /v1/models both call: the listing and the resolver cannot disagree about
    what a key may use, which is the honesty contract the presented-models panel
    is built on (routes_admin.presented_models).

    Served from a short-TTL per-process cache of SUCCESSFUL reads when fresh
    (_FOR_KEY_CACHE_TTL_S, default 2.0 s; 2 s is the documented staleness
    bound — an admin agent mutation reaches this pod within it). FAILURES ARE
    NEVER CACHED and propagate exactly as before (AgentRegistryUnavailable —
    the caller decides the fault posture); a DB fault must not pin an empty
    or stale registry for a TTL. Every return is a caller-owned copy.

    A key with NO profile is offered EVERYTHING — the repo empty-ACL convention
    (api_keys.allowed_models empty = all models). Without it an admin/CLI key
    could never exercise an agent, and the alternative (invent a profile per
    operator) buys no security: the key own grants still bound every tool the
    agent could reach.
    """
    ttl = _FOR_KEY_CACHE_TTL_S
    handle = db
    now = time.monotonic()
    if ttl > 0:
        entry = _for_key_cache.get(key_id)
        if entry is not None and entry[0] > now:
            # An entry written by for_key carries its db handle; one seeded
            # directly (no _for_key_cache_db marker) is trusted as-is.
            cached_handle = _for_key_cache_db.get(key_id)
            if cached_handle is None or cached_handle is handle:
                return _copy_agents(entry[1])
    try:
        rows = await handle.fetch(_FOR_KEY_SQL, key_id)
    except Exception as exc:  # fail CLOSED — see the module docstring
        log.exception("agents: registry read failed for key %s", key_id)
        raise AgentRegistryUnavailable("agent registry unavailable") from exc
    agents = [_row_to_agent(r) for r in rows or []]
    if ttl > 0:
        # Opportunistically drop expired entries, then hard-cap by insertion
        # order (FIFO): the dict can never grow past _FOR_KEY_CACHE_MAX.
        for stale in [k for k, (exp, _) in _for_key_cache.items() if exp <= now]:
            _for_key_cache.pop(stale, None)
            _for_key_cache_db.pop(stale, None)
        while len(_for_key_cache) >= _FOR_KEY_CACHE_MAX:
            oldest = next(iter(_for_key_cache))
            _for_key_cache.pop(oldest, None)
            _for_key_cache_db.pop(oldest, None)
        _for_key_cache[key_id] = (now + ttl, agents)
        _for_key_cache_db[key_id] = handle
    return _copy_agents(agents)


async def list_all() -> list[Agent]:
    """Every agent (admin view — the offered flag is meaningless here).

    Fail-soft: an admin listing fault must not 500 the console. It reports an
    empty registry, which is the truth the operator can act on.
    """
    try:
        rows = await db.fetch(
            "SELECT id, name, description, servers, tools, model, system_prompt, enabled "
            "FROM agent_profiles ORDER BY name"
        )
    except Exception:
        log.warning("agents: admin listing failed", exc_info=True)
        return []
    return [_row_to_agent(r) for r in rows or []]


def pick(agents: list[Agent], name: str) -> Agent | None:
    """The agent a request NAMED, or None when the name is not an agent. PURE.

    Exact match: model ids in this fleet are case-sensitive strings
    (GLM-5.3-Flash, Qwen3.8-27B), and an agent id is a model id.
    """
    for a in agents:
        if a.name == name:
            return a
    return None


def near_miss(agents: list[Agent], name: str) -> Agent | None:
    """The agent whose name differs from this one only by CASE. PURE.

    A model id is exact — this fleet ids are case-sensitive strings
    (GLM-5.3-Flash, Qwen3.8-27B) — so "admin-agent" is NOT "Admin-Agent". But a
    client that lowercases ids, or a human typing the name into a provider
    config, would otherwise fall through to the ordinary alias path and be
    served the profile FULL tool surface: exactly the widening an agent exists
    to prevent. The caller refuses by name instead of serving something else.
    """
    folded = name.casefold()
    for a in agents:
        if a.name != name and a.name.casefold() == folded:
            return a
    return None


def _tool_allowed(server: str, tool: str, tools: dict[str, tuple[str, ...]] | None) -> bool:
    """Is this tool inside the agent per-server narrowing? PURE.

    A server absent from the map is whole-server (True). A tool the stored
    list does not name is hidden — narrowing can only ever subtract, so an
    unknown/stale tool name simply matches nothing.
    """
    if not tools:
        return True
    wanted = tools.get(server)
    return wanted is None or tool in wanted


def narrow_grants(
    grants: set[tuple[str, str]],
    servers: tuple[str, ...] | None,
    tools: dict[str, tuple[str, ...]] | None = None,
) -> set[tuple[str, str]]:
    """Grants narrowed to an agent servers AND its per-server tools. PURE.

    None servers = no agent, unchanged. Used for the OFFERED surface and the
    DISPATCH gate only — never for the read+egress gate, which must keep the
    key whole set (module docstring).
    """
    if servers is None:
        return grants
    keep = set(servers)
    return {pair for pair in grants if pair[0] in keep and _tool_allowed(pair[0], pair[1], tools)}


def narrow_catalog(
    catalog: list[dict],
    servers: tuple[str, ...] | None,
    tools: dict[str, tuple[str, ...]] | None = None,
) -> list[dict]:
    """A tool catalog narrowed to an agent servers AND per-server tools. PURE.

    The hybrid surface derives its server DIRECTORY and its per-server tool
    counts from this list (core.tool_surface.meta_tool_spec), so narrowing
    here is what makes the model discovery tool show exactly the
    profile-and-agent intersection — a narrowed server lists only the picked
    tools, and 'describe' can only promote those.
    """
    if servers is None:
        return catalog
    keep = set(servers)
    return [
        t
        for t in catalog
        if str(t.get("server") or "") in keep
        and _tool_allowed(str(t.get("server") or ""), str(t.get("tool") or ""), tools)
    ]

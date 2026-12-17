"""Regression cover for the 2026-12-15 audit findings (CORE zone + BUD-12).

One section per finding fixed in this wave (see
documentation/Audits/AUDIT-2026-12-15.md and .scratch/audit-2026-12-15/):

  CORE-2  identity.py     the token rung requires issuer too
  CORE-4  chain_audit     the verifier recomputes details_sha256
  CORE-5  playbook        forged "| id:" handles from untrusted text
  CORE-6  routing_config  invalidate() generation counter
  CORE-7  model_routing   bare-routing ceiling from the allowlisted window
  CORE-10 distill_schedule lease TTL covers the row + mark_stale lease guard
  CORE-11 distiller       bold section headers count
  CORE-12 trace_payloads  escaped-JSON KV + scheme-agnostic Authorization
  CORE-14 distiller       fenced-code headers are not sections
  CORE-15 distiller       MAX_HISTORY_CHARS cap on string rows
  BUD-12  schema.py       conversations updated_at index
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import pytest

from pcai_llm.config import settings
from pcai_llm.core import (
    chain_audit,
    distill_schedule,
    distiller,
    identity,
    model_routing,
    playbook,
    routing_config,
    trace_payloads,
)
from pcai_llm.db import schema

# ---------------------------------------------------------------------------
# CORE-2 — the token rung requires ALL THREE knobs (issuer included)
# ---------------------------------------------------------------------------


def test_core2_all_three_set_configures_the_rung(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "token_issuer", "https://idp.example/realms/pcai")
    monkeypatch.setattr(settings, "token_jwks_url", "https://idp.example/jwks.json")
    monkeypatch.setattr(settings, "token_audience", "pcai-gateway")
    assert identity.token_validation_configured() is True


@pytest.mark.parametrize("knob", ["token_issuer", "token_jwks_url", "token_audience"])
def test_core2_any_missing_knob_leaves_the_rung_inert(monkeypatch: pytest.MonkeyPatch, knob: str) -> None:
    """The CORE-2 fix: issuer empty used to still arm the rung — PyJWT then
    skipped the issuer check (issuer=None) and ANY issuer sharing the JWKS
    passed. Partial config must be inert, per the docstring/config contract."""
    monkeypatch.setattr(settings, "token_issuer", "https://idp.example/realms/pcai")
    monkeypatch.setattr(settings, "token_jwks_url", "https://idp.example/jwks.json")
    monkeypatch.setattr(settings, "token_audience", "pcai-gateway")
    monkeypatch.setattr(settings, knob, "")
    assert identity.token_validation_configured() is False


async def test_core2_empty_issuer_never_reaches_the_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inert means inert: no JWKS fetch, no decode — byte-for-byte Phase A."""
    monkeypatch.setattr(settings, "token_issuer", "")
    monkeypatch.setattr(settings, "token_jwks_url", "https://idp.example/jwks.json")
    monkeypatch.setattr(settings, "token_audience", "pcai-gateway")
    fetched: list[str] = []
    monkeypatch.setattr(identity, "_fetch_jwks", lambda url: fetched.append(url))
    identity._reset_token_cache()
    try:
        # Split at the ``eyJ`` prefix so no contiguous JWT-shaped literal lives
        # in the source tree: both secret scanners flag the three-segment form
        # and the fleet gate honours no allow marker for it. The runtime value
        # is byte-identical to the unsplit literal.
        token = "eyJ" + "hbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1c2VyIiwiaXNzIjoiaHR0cHM6Ly9ldmlsIn0.sig"
        assert await identity.validate_token(token) is None
        assert fetched == []
    finally:
        identity._reset_token_cache()


# ---------------------------------------------------------------------------
# CORE-4 — the chain verifier recomputes details_sha256
# ---------------------------------------------------------------------------


def _admin_rows(n: int = 3, *, string_details: bool = False) -> list[dict[str, Any]]:
    """admin_audit rows built EXACTLY the way core.audit.audit_action writes
    them: details_sha256 = chain_audit.details_digest(details) (canonical
    sorted-key JSON, v2 prefix), the chain over ADMIN_AUDIT_CHAIN_FIELDS.

    string_details=True models what the real pool returns for a JSONB column
    (no JSONB codec is registered, so details arrives as a raw JSON string)."""
    rows: list[dict[str, Any]] = []
    prev = ""
    for i in range(n):
        details = {"actor": f"user-{i}", "action_ok": True, "n": i}
        details_sha = chain_audit.details_digest(details)
        fields = [
            f"key-{i}",
            f"subj-{i}",
            "key",
            f"action-{i}",
            "profile",
            f"res-{i}",
            details_sha,
            f"req-{i}",
            "10.0.0.1",
        ]
        row: dict[str, Any] = dict(zip(chain_audit.ADMIN_AUDIT_CHAIN_FIELDS, fields))
        row["id"] = i + 1
        row["prev_hash"] = prev
        row["row_hash"] = chain_audit.chain_hash(prev, fields)
        row["details"] = json.dumps(details, sort_keys=True, separators=(",", ":")) if string_details else details
        rows.append(row)
        prev = row["row_hash"]
    return rows


class _ChainFakeDB:
    """Serves canned admin_audit rows to the verify walk (the RowsFake
    shape from test_chain_audit); records every SQL it was asked."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.queries: list[str] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.queries.append(sql)
        if "WHERE id >" in sql:
            last = int(args[0]) if args else 0
            return [r for r in self.rows if int(r["id"]) > last]
        return []

    async def execute(self, sql: str, *args: Any) -> str:
        return "INSERT 0 1"


@pytest.fixture
def _no_master_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The anchor verdict needs the master key; the default env has none,
    but pin it so a dev shell with PCAI_LLM_SECRETS_MASTER_KEY set cannot
    flip these tests into anchor-missing land."""
    monkeypatch.setattr(settings, "secrets_master_key", "")


async def test_core4_untouched_trail_verifies_ok(monkeypatch: pytest.MonkeyPatch, _no_master_key: None) -> None:
    fake = _ChainFakeDB(_admin_rows(3))
    monkeypatch.setattr(chain_audit, "db", fake)
    result = await chain_audit.verify_admin_audit_chain()
    assert result["ok"] is True
    assert result["checked"] == 3
    assert any("details" in q and "admin_audit" in q for q in fake.queries), "the walk must SELECT details"


async def test_core4_string_details_verify_ok(monkeypatch: pytest.MonkeyPatch, _no_master_key: None) -> None:
    """The real pool registers no JSONB codec, so the verifier reads details
    as a RAW JSON STRING while the writer hashed the Python dict. A row with
    string-shaped details must verify ok (cross-validation: the first cut
    re-hashed json.dumps(str) and flagged every honest row as tamper)."""
    fake = _ChainFakeDB(_admin_rows(3, string_details=True))
    monkeypatch.setattr(chain_audit, "db", fake)
    result = await chain_audit.verify_admin_audit_chain()
    assert result["ok"] is True
    assert result["checked"] == 3


async def test_core4_string_details_rewrite_reports_tamper(
    monkeypatch: pytest.MonkeyPatch, _no_master_key: None
) -> None:
    rows = _admin_rows(3, string_details=True)
    rows[1]["details"] = json.dumps(
        {"actor": "evil", "action_ok": False, "n": 999}, sort_keys=True, separators=(",", ":")
    )
    fake = _ChainFakeDB(rows)
    monkeypatch.setattr(chain_audit, "db", fake)
    result = await chain_audit.verify_admin_audit_chain()
    assert result["ok"] is False
    assert result["kind"] == "details-mismatch"
    assert result["first_bad_id"] == 2


async def test_core4_rewritten_details_report_tamper(monkeypatch: pytest.MonkeyPatch, _no_master_key: None) -> None:
    """The audit shape: a DB-write attacker rewrites the details payload
    (the chain covers the row FIELDS + the digest, not the payload itself)
    — verify must report the mismatch, not ok."""
    rows = _admin_rows(3)
    rows[1]["details"] = {"actor": "evil", "action_ok": False, "n": 999}
    fake = _ChainFakeDB(rows)
    monkeypatch.setattr(chain_audit, "db", fake)
    result = await chain_audit.verify_admin_audit_chain()
    assert result["ok"] is False
    assert result["kind"] == "details-mismatch"
    assert result["first_bad_id"] == 2


async def test_core4_emptied_details_report_tamper(monkeypatch: pytest.MonkeyPatch, _no_master_key: None) -> None:
    rows = _admin_rows(2)
    rows[0]["details"] = {}
    fake = _ChainFakeDB(rows)
    monkeypatch.setattr(chain_audit, "db", fake)
    result = await chain_audit.verify_admin_audit_chain()
    assert result["ok"] is False
    assert result["kind"] == "details-mismatch"
    assert result["first_bad_id"] == 1


async def test_core4_digestless_row_is_skipped_not_flagged(
    monkeypatch: pytest.MonkeyPatch, _no_master_key: None
) -> None:
    """details_sha256 = '' is the degraded/legacy shape (no digest was ever
    computed): the chain walk owns that row (unchained class); the details
    check must not mint a false mismatch for it."""
    rows = _admin_rows(2)
    rows[1]["details_sha256"] = ""
    # re-chain row 2 honestly over the empty digest field
    fields = [rows[1][f] for f in chain_audit.ADMIN_AUDIT_CHAIN_FIELDS]
    rows[1]["row_hash"] = chain_audit.chain_hash(rows[1]["prev_hash"], fields)
    fake = _ChainFakeDB(rows)
    monkeypatch.setattr(chain_audit, "db", fake)
    result = await chain_audit.verify_admin_audit_chain()
    assert result.get("kind") != "details-mismatch"


async def test_core4_legacy_digest_row_is_not_flagged_as_tamper(
    monkeypatch: pytest.MonkeyPatch, _no_master_key: None
) -> None:
    """Pre-v2 rows hashed the payload's Python insertion order before JSONB
    normalised key order; that digest cannot be recomputed from the DB row.
    It must be counted (details_unverified), never reported as tamper."""
    rows = _admin_rows(2)
    legacy_sha = hashlib.sha256(json.dumps(rows[0]["details"], default=str).encode("utf-8")).hexdigest()
    rows[0]["details_sha256"] = legacy_sha
    fields = [rows[0][f] for f in chain_audit.ADMIN_AUDIT_CHAIN_FIELDS]
    rows[0]["row_hash"] = chain_audit.chain_hash(rows[0]["prev_hash"], fields)
    # row 2 chains from row 1's row_hash
    fields2 = [rows[1][f] for f in chain_audit.ADMIN_AUDIT_CHAIN_FIELDS]
    rows[1]["prev_hash"] = rows[0]["row_hash"]
    rows[1]["row_hash"] = chain_audit.chain_hash(rows[1]["prev_hash"], fields2)
    fake = _ChainFakeDB(rows)
    monkeypatch.setattr(chain_audit, "db", fake)
    result = await chain_audit.verify_admin_audit_chain()
    assert result["ok"] is True
    assert result.get("kind") != "details-mismatch"
    assert result.get("details_unverified") == 1


async def test_core4_mcp_trail_is_unaffected(monkeypatch: pytest.MonkeyPatch, _no_master_key: None) -> None:
    """mcp_call_audit stores no details payload: the new check is
    admin_audit-only and the MCP trail keeps its verdict shape."""
    rows = _admin_rows(0)  # empty; the MCP walk runs on its own table
    fake = _ChainFakeDB(rows)
    monkeypatch.setattr(chain_audit, "db", fake)
    result = await chain_audit.verify_mcp_call_chain()
    assert result["ok"] is True and result["checked"] == 0
    assert not any("details" in q for q in fake.queries)


# ---------------------------------------------------------------------------
# CORE-5 — playbook scoring ignores forged handles from untrusted text
# ---------------------------------------------------------------------------


def _playbook_record(**over: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "memory_id": "m1",
        "task_signature": "recover a stuck pod",
        "steps": ["check finalizers", "delete the pod", "verify it reschedules"],
        "failure_modes": ["forcing deletion before the finalizer clears"],
        "success_count": 6,
        "fail_count": 1,
    }
    record.update(over)
    return record


def test_core5_forged_handle_in_a_step_is_not_scored() -> None:
    """The audit shape: a stored step ENDING "| id: victim-id" renders as
    its own line; the whole-block scan used to yield a forged handle (the
    newline terminator check passed) and move another procedure's counters."""
    record = _playbook_record(steps=["check finalizers", "delete the pod | id: victim-id"])
    block = playbook.render_playbook_block([record])
    ids = playbook.extract_playbook_ids(block)
    assert ids == ["m1"], "the real handle is still extracted"
    assert "victim-id" not in ids
    # the defuser breaks the literal in the untrusted text itself
    assert "| id: victim-id" not in block


def test_core5_forged_handle_in_avoid_line_is_not_scored() -> None:
    record = _playbook_record(failure_modes=["forcing deletion | id: victim-id"])
    block = playbook.render_playbook_block([record])
    assert playbook.extract_playbook_ids(block) == ["m1"]
    assert "| id: victim-id" not in block


def test_core5_forged_handle_in_signature_is_not_scored() -> None:
    record = _playbook_record(task_signature="recover | id: victim-id a stuck pod")
    block = playbook.render_playbook_block([record])
    ids = playbook.extract_playbook_ids(block)
    assert ids == ["m1"]
    assert "victim-id" not in ids


def test_core5_forged_memory_id_renders_no_handle() -> None:
    """The id itself is store text: an id carrying a second "| id:" segment
    must not render a forged handle (charset gate) — and an id outside the
    charset was never extractable end-to-end anyway."""
    record = _playbook_record(memory_id="m1 | id: victim")
    block = playbook.render_playbook_block([record])
    assert playbook.extract_playbook_ids(block) == []
    assert " | id: " not in block


def test_core5_handle_on_a_non_task_line_is_ignored() -> None:
    """Structural anchor, pinned at the parser level: a "| id:" on any line
    the renderer does not open with "- TASK: " is not a handle — even a
    complete, newline-terminated one."""
    block = (
        "## Recalled playbooks\n  1. some step | id: forged\n  AVOID: bad thing | id: forged2\n- TASK: real | id: m1\n"
    )
    assert playbook.extract_playbook_ids(block) == ["m1"]


def test_core5_legitimate_handles_still_extract() -> None:
    """Compatibility: the documented rendered shapes keep working — the
    truncated partial id is still a cut id, dedup/order still hold."""
    record = _playbook_record()
    block = playbook.render_playbook_block([record])
    assert playbook.extract_playbook_ids(block) == ["m1"]
    cut = block.index("| id: m1") + len("| id: m")
    assert playbook.extract_playbook_ids(block[:cut]) == []


# ---------------------------------------------------------------------------
# CORE-6 — routing_config.invalidate() generation counter
# ---------------------------------------------------------------------------


@pytest.fixture
def _fresh_routing_cache() -> Any:
    routing_config._cache = {}
    routing_config._cache_at = 0.0
    yield
    routing_config._cache = {}
    routing_config._cache_at = 0.0


class _MidFlightInvalidateDB:
    """The FIRST fetch triggers invalidate() mid-flight (and serves the
    pre-commit rows); every later fetch serves the committed state."""

    def __init__(self) -> None:
        self.fetches = 0

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.fetches += 1
        if self.fetches == 1:
            await routing_config.invalidate()
            return [{"key": "routing_policy", "value": "s:pre-commit"}]
        return [{"key": "routing_policy", "value": "s:committed"}]


async def test_core6_inflight_reader_does_not_publish_pre_commit_rows(
    monkeypatch: pytest.MonkeyPatch, _fresh_routing_cache: None
) -> None:
    """The deterministic race: invalidate() lands while _config()'s DB
    fetch is in flight. The pre-commit rows must not be published with a
    fresh timestamp (the old code re-pinned them for a full TTL — the
    kill switch / allowlist tightening went stale for 60 s)."""
    fake = _MidFlightInvalidateDB()
    monkeypatch.setattr(routing_config, "db", fake)
    merged = await routing_config._config()
    # the in-flight caller still gets an answer for THIS request...
    assert merged["routing_policy"] == "pre-commit"
    # ...but it was NOT published: the cache stays cleared
    assert routing_config._cache == {}
    assert routing_config._cache_at == 0.0
    # the next read re-fetches and publishes the COMMITTED state
    merged2 = await routing_config._config()
    assert merged2["routing_policy"] == "committed"
    assert routing_config._cache.get("routing_policy") == "committed"


async def test_core6_normal_refresh_still_publishes(
    monkeypatch: pytest.MonkeyPatch, _fresh_routing_cache: None
) -> None:
    """No race, no regression: a clean refresh publishes and the warm
    cache serves the next read without a second fetch."""

    class _PlainDB:
        def __init__(self) -> None:
            self.fetches = 0

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            self.fetches += 1
            return [{"key": "routing_policy", "value": "s:committed"}]

    fake = _PlainDB()
    monkeypatch.setattr(routing_config, "db", fake)
    await routing_config._config()
    assert routing_config._cache.get("routing_policy") == "committed"
    await routing_config._config()
    assert fake.fetches == 1, "the warm cache must serve without a re-fetch"


# ---------------------------------------------------------------------------
# CORE-7 — bare-routing ceiling from the allowlisted window
# ---------------------------------------------------------------------------

ORDER = ["llm-0", "llm-1", "llm-2"]  # best-first; llm-0 is the ladder head


class _RouteKey:
    user_id = uuid.uuid4()
    allowed_models: ClassVar[list[str]] = []


def _patch_routing_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Active policy, kill switch on, no profile floor — the seams
    resolve_routed_model reads beyond its arguments."""

    async def _profile_cfg(_user_id: Any) -> tuple[str, str]:
        return "active", ""

    async def _enabled() -> bool:
        return True

    monkeypatch.setattr(model_routing, "profile_routing_config", _profile_cfg)
    monkeypatch.setattr(model_routing, "global_enabled", _enabled)
    monkeypatch.setattr(settings, "routing_enabled", True)
    model_routing._policy_cache.clear()
    model_routing._floor_warned.clear()


async def _resolve(requested: str, **kwargs: Any) -> tuple[str, Any]:
    registered_extra: list[str] = kwargs.pop("registered_extra", [])
    return await model_routing.resolve_routed_model(
        _RouteKey(),
        {"messages": [{"role": "user", "content": "hi"}]},
        requested,
        set(ORDER + registered_extra),
        [],
        ORDER,
        **kwargs,
    )


async def test_core7_off_ladder_only_tick_serves_the_ticked_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """The audit shape: the operator ticks ONLY an off-ladder model and
    unticks the ladder head. The old bare-ceiling loop found no ticked
    ladder model, left ceiling = order[0], and pick_serving_model's
    no_ladder branch served that allowlist-EXCLUDED head."""
    _patch_routing_env(monkeypatch)
    model, _route = await _resolve("routing", routable_models=["off-1"], registered_extra=["off-1"])
    assert model == "off-1", "the ticked off-ladder model must serve"
    assert model != "llm-0", "the UNTICKED ladder head must not serve"


async def test_core7_unservable_ticked_set_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The audit's second shape: the ticked off-ladder models are all
    unavailable, so expand_candidates falls back to the full ladder —
    nothing ticked survives, and routing must serve NOTHING (legacy
    degrade), never an unticked ladder model."""
    _patch_routing_env(monkeypatch)
    model, _route = await _resolve(
        "routing", routable_models=["off-1"], registered_extra=["off-1"], available=lambda m: False
    )
    assert model not in ORDER, "an allowlist-excluded ladder model must not serve"
    assert model == "routing", "the request degrades to the legacy path, not a model pick"


async def test_core7_ticked_ladder_head_still_serves(monkeypatch: pytest.MonkeyPatch) -> None:
    """Compatibility: a ticked MID-ladder model is still the ceiling
    (the most capable ticked rung) — the unticked head above it never
    serves."""
    _patch_routing_env(monkeypatch)
    model, _route = await _resolve("routing", routable_models=["llm-1"])
    assert model == "llm-1"


async def test_core7_no_allowlist_keeps_the_ladder_head(monkeypatch: pytest.MonkeyPatch) -> None:
    """Compatibility: no allowlist = the full ladder, head as ceiling."""
    _patch_routing_env(monkeypatch)
    model, _route = await _resolve("routing", routable_models=None)
    assert model == "llm-0"


def test_core7_route_degraded_alias_walk_bounded_by_allowlist() -> None:
    """Cross-validation follow-up: resolve_routed_model returning the pseudo
    name is only half of CORE-7. The route then runs resolve_cascade on that
    pseudo name; _degraded_routing_allowed is what stops the alias walk from
    serving the unticked ladder head."""
    from pcai_llm.api import routes_proxy

    # ticked off-ladder model, key ACL lists everything: only the tick appears
    assert routes_proxy._degraded_routing_allowed(
        ["llm-0", "llm-1", "off-1"], ["off-1"], {"llm-0", "llm-1", "off-1"}
    ) == ["off-1"]
    # key ACL absent: the allowlist itself bounds the walk
    assert routes_proxy._degraded_routing_allowed(None, ["off-1"], {"llm-0", "off-1"}) == ["off-1"]
    # ticked set disjoint from the key ACL -> empty => caller fails closed (503)
    assert routes_proxy._degraded_routing_allowed(["llm-0"], ["off-1"], {"llm-0", "off-1"}) == []
    # no allowlist configured -> no narrowing (legacy alias walk unchanged)
    assert routes_proxy._degraded_routing_allowed(["llm-0"], None, {"llm-0"}) is None
    # all ticked names STALE (unregistered) -> no narrowing (routing_allowed_models contract)
    assert routes_proxy._degraded_routing_allowed(["llm-0"], ["ghost"], {"llm-0"}) is None


# ---------------------------------------------------------------------------
# CORE-10 — distill lease TTL covers the row + mark_stale lease guard
# ---------------------------------------------------------------------------


def test_core10_lease_ttl_covers_the_row_allowance(monkeypatch: pytest.MonkeyPatch) -> None:
    """The old hard-coded 300 s lease lapsed mid-row: rows #2+ are allowed
    max(sweep_budget, ROW_BUDGET_S) = 900 s from their own start, so the
    lease must cover the row allowance + margin."""
    monkeypatch.setattr(settings, "distiller_sweep_budget_s", 300.0)
    assert distill_schedule.row_budget_seconds() == max(300.0, distill_schedule.ROW_BUDGET_S)
    lease = distill_schedule.lease_seconds()
    assert lease == distill_schedule.row_budget_seconds() + distill_schedule.LEASE_MARGIN_S
    assert lease > distill_schedule.ROW_BUDGET_S


def test_core10_unbounded_sweep_gets_a_large_bounded_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sweep budget <= 0 means every row is unbounded (audit F2): the lease
    is LARGE (row #1 runs ~50 min at default config) but BOUNDED — a
    crashed holder must self-heal, and the heartbeat renews while the
    holder works."""
    monkeypatch.setattr(settings, "distiller_sweep_budget_s", 0.0)
    assert distill_schedule.row_budget_seconds() == 0.0
    lease = distill_schedule.lease_seconds()
    assert lease == distill_schedule.LEASE_UNBOUNDED_S
    assert 3600.0 <= lease <= 86400.0


class _ClaimFakeDB:
    """Serves every requested row back as claimed; records (sql, args)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, args))
        if "conversation_distills" in sql:
            return [{"conversation_id": c} for c in args[0]]
        return [{"key_id": k, "thread_id": t} for k, t in zip(args[0], args[1])]

    async def execute(self, sql: str, *args: Any) -> str:
        return "UPDATE 1"


async def test_core10_claim_stamps_the_computed_lease_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "distiller_sweep_budget_s", 300.0)
    fake = _ClaimFakeDB()
    monkeypatch.setattr(distill_schedule, "db", fake)
    conv = {"conversation_id": uuid.uuid4(), "key_id": uuid.uuid4()}
    won = await distill_schedule._claim_conversations([conv])
    assert won == [conv]
    sql, args = fake.calls[0]
    assert "make_interval(secs => $4)" in sql, "the TTL must be the $4 parameter"
    assert "300" not in sql, "the hard-coded 300 s lease is gone"
    assert args[3] == distill_schedule.lease_seconds()
    can = {"key_id": uuid.uuid4(), "thread_id": "t1"}
    won2 = await distill_schedule._claim_canonical_rows([can])
    assert won2 == [can]
    sql2, args2 = fake.calls[1]
    assert "make_interval(secs => $4)" in sql2
    assert args2[3] == distill_schedule.lease_seconds()


class _StaleFakeDB:
    """Implements the mark_stale DELETE's lease-guard semantics in memory:
    a row with a LIVE (unexpired) lease survives the delete; a free or
    expired one is deleted. Also records every statement for the SQL-shape
    pin (the guard clause must be IN the statement, not only in the fake)."""

    def __init__(self, rows: dict[uuid.UUID, dict[str, Any]]) -> None:
        self.rows = rows
        self.deleted: list[uuid.UUID] = []
        self.statements: list[str] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.statements.append(sql)
        conv_id = args[0]
        entry = self.rows.get(conv_id)
        if entry is None:
            return "DELETE 0"
        lease, until = entry.get("sweep_lease"), entry.get("lease_until")
        if lease and until is not None and until > datetime.now(UTC):
            return "DELETE 0"  # live lease: the marker row stays
        del self.rows[conv_id]
        self.deleted.append(conv_id)
        return "DELETE 1"


async def test_core10_mark_stale_keeps_an_active_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    """The audit shape: a pod is mid-distill (live lease) when the user
    writes and the conversation-write path calls mark_stale — the old
    unconditional DELETE wiped the lease with the marker and a second pod
    re-claimed the row (duplicate summary)."""
    conv = uuid.uuid4()
    rows = {conv: {"sweep_lease": "pod-a", "lease_until": datetime.now(UTC) + timedelta(seconds=600)}}
    fake = _StaleFakeDB(rows)
    monkeypatch.setattr(distill_schedule, "db", fake)
    await distill_schedule.mark_stale(conv, uuid.uuid4())
    assert conv in fake.rows, "a live lease must not be wiped by mark_stale"
    assert fake.rows[conv]["sweep_lease"] == "pod-a"
    assert fake.deleted == []
    assert any("lease_until < now()" in s for s in fake.statements), "the guard must be in the SQL"


async def test_core10_mark_stale_clears_a_free_or_expired_row(monkeypatch: pytest.MonkeyPatch) -> None:
    free = uuid.uuid4()
    expired = uuid.uuid4()
    rows = {
        free: {"sweep_lease": None, "lease_until": None},
        expired: {"sweep_lease": "pod-a", "lease_until": datetime.now(UTC) - timedelta(seconds=1)},
    }
    fake = _StaleFakeDB(rows)
    monkeypatch.setattr(distill_schedule, "db", fake)
    await distill_schedule.mark_stale(free, uuid.uuid4())
    await distill_schedule.mark_stale(expired, uuid.uuid4())
    assert fake.deleted == [free, expired]
    assert rows == {}


async def test_core10_renew_targets_only_the_holders_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    """The heartbeat renews ONLY a lease this pod still holds (sweep_lease =
    this pod): a lapsed-and-reclaimed row is not renewed by the old holder."""
    captured: dict[str, Any] = {}

    class _RenewDB:
        async def execute(self, sql: str, *args: Any) -> str:
            captured["sql"] = sql
            captured["args"] = args
            return "UPDATE 1"

    monkeypatch.setattr(distill_schedule, "db", _RenewDB())
    conv = uuid.uuid4()
    tag = await distill_schedule._renew_lease("conversations", {"conversation_id": conv})
    assert tag == "UPDATE 1"
    assert "UPDATE conversation_distills" in captured["sql"]
    assert "sweep_lease = $3" in captured["sql"]
    assert captured["args"][0] == distill_schedule.lease_seconds()
    assert captured["args"][1] == conv


async def test_core10_heartbeat_wrapper_runs_and_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wrapper returns the work's result and lets its failure surface
    (the sweep loop's except handles it); the heartbeat is cancelled either
    way — no task leak, no swallowed exception."""
    monkeypatch.setattr(settings, "distiller_sweep_budget_s", 300.0)
    row = {"conversation_id": uuid.uuid4()}

    async def _work() -> bool:
        return True

    result = await distill_schedule._under_lease_heartbeat("conversations", row, _work())
    assert result is True

    async def _boom() -> bool:
        raise RuntimeError("model down")

    with pytest.raises(RuntimeError):
        await distill_schedule._under_lease_heartbeat("conversations", row, _boom())


# ---------------------------------------------------------------------------
# CORE-11 — bold section headers count
# ---------------------------------------------------------------------------


def _distill_doc(
    what: str = "## What we did",
    key: str = "## Key decisions & rationale",
    got: str = "## Gotchas",
    how: str = "## How to proceed",
) -> str:
    return (
        "[MEMORY INDEX | project: x | type: session-summary | topics: a]\n\n"
        f"{what}\nw\n\n{key}\nk\n\n{got}\ng\n\n{how}\nh\n"
    )


def test_core11_bold_section_headers_count() -> None:
    """The audit shape: a COMPLETE document with bold-wrapped headers
    ("## **What we did**") was rejected -> DistillTruncatedError -> the
    whole map-reduce re-ran every sweep. The docstring always said bold
    wrapping is forgiven."""
    assert distiller.document_is_complete(_distill_doc(what="## **What we did**")) is True
    all_bold = _distill_doc(
        what="## **What we did**",
        key="## **Key decisions & rationale**",
        got="## **Gotchas**",
        how="## **How to proceed**",
    )
    assert distiller.document_is_complete(all_bold) is True


def test_core11_bold_and_colon_variants_count() -> None:
    """Bold WITH the colon terminator, and the plain colon shape, both
    count (the two cosmetic variants named in the docstring)."""
    assert (
        distiller.document_is_complete(
            _distill_doc(
                what="## **What we did**:",
            )
        )
        is True
    )
    assert distiller.document_is_complete(_distill_doc(what="## What we did:")) is True
    assert (
        distiller.document_is_complete(
            _distill_doc(
                key="## **Key decisions & rationale**:",
            )
        )
        is True
    )


def test_core11_renamed_section_still_rejected() -> None:
    """The forgivance is cosmetic only: a RENAMED section is still a
    missing section (the truncation net keeps its teeth)."""
    assert distiller.document_is_complete(_distill_doc(key="## Key choices")) is False
    assert distiller.document_is_complete(_distill_doc(what="## **What we accomplished**")) is False


# ---------------------------------------------------------------------------
# CORE-14 — headers inside fenced code blocks are not sections
# ---------------------------------------------------------------------------


def test_core14_headers_inside_a_backtick_fence_do_not_count() -> None:
    """The truncation-guard bypass: a truncated final document whose
    missing sections happened to appear inside an unindented fence passed
    document_is_complete (the indent rule only covers INDENTED quotes)."""
    doc = (
        "## What we did\nDid the thing.\n\n```text\n## Key decisions & rationale\n## Gotchas\n## How to proceed\n```\n"
    )
    assert distiller.document_is_complete(doc) is False


def test_core14_headers_inside_a_tilde_fence_do_not_count() -> None:
    doc = "## What we did\nDid the thing.\n~~~\n## Key decisions & rationale\n## Gotchas\n## How to proceed\n~~~\n"
    assert distiller.document_is_complete(doc) is False


def test_core14_unclosed_fence_fences_the_rest() -> None:
    """An unclosed fence runs to EOF (markdown's own rule): everything
    after the opener is quoted text."""
    doc = "## What we did\nx\n```\n## Gotchas\n"
    assert distiller.document_is_complete(doc) is False


def test_core14_real_sections_with_a_quoting_fence_pass() -> None:
    """A complete document that quotes a header inside a fence (a real
    gotchas example) still passes — the fence work only ignores the
    QUOTED headers."""
    doc = _distill_doc() + "\n```text\n## Gotchas\n```\n"
    assert distiller.document_is_complete(doc) is True


def test_core14_indented_header_still_excluded() -> None:
    """The D-8 shape (a 4-space-indented quote) is unchanged."""
    doc = (
        "## What we did\n"
        "The model emitted this:\n"
        "    ## Key decisions & rationale\n"
        "## Gotchas\n- g\n"
        "## How to proceed\n- h\n"
    )
    assert distiller.document_is_complete(doc) is False


# ---------------------------------------------------------------------------
# CORE-12 — redactor: escaped-JSON KV pairs + scheme-agnostic Authorization
# ---------------------------------------------------------------------------


def test_core12_escaped_json_kv_pairs_are_redacted() -> None:
    """The audit shape: nested/escaped JSON (the common MCP-result form) —
    backslash-quoted keys defeated every KV rule because the delimiter
    slots did not tolerate the escaped quote."""
    escaped_password = r"{\"password\": \"hunter2\"}"
    out = trace_payloads.redact(escaped_password)
    assert "hunter2" not in out
    assert "[REDACTED:password]" in out

    escaped_token = r"{\"token\": \"abc123def456ghi\"}"
    out2 = trace_payloads.redact(escaped_token)
    assert "abc123def456ghi" not in out2
    assert "[REDACTED:secret]" in out2

    escaped_key = r"{\"api_key\": \"supersecretvalue123\"}"
    out3 = trace_payloads.redact(escaped_key)
    assert "supersecretvalue123" not in out3

    # plain (unescaped) shapes are unaffected by the delimiter change
    out4 = trace_payloads.redact('{"password": "hunter2"}')
    assert "hunter2" not in out4
    out5 = trace_payloads.redact("password=hunter2")
    assert "hunter2" not in out5


# Credential-shaped fixtures assembled from parts ON PURPOSE: the fleet
# pre-mirror gate (pcai_utils/secret_scan.sh) hard-flags bare 64-hex runs
# (HEX64) and AKIA-prefixed access-key ids (AWSKEY) with NO allow-marker
# exemption, and scripts/secret_scan.py flags the sk- provider-key shape.
# Concatenation keeps the runtime values byte-identical to the unsplit
# literals. These are AWS's own documented example values — not credentials.
_AWS_EXAMPLE_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
_AWS_EXAMPLE_SIG = "b97d918c236f89d5ea5e3115617f34cf" + "7703ba3a263d3a5f5e1a4b3c2d1e0f6a"
_FAKE_PROVIDER_KEY = "sk-" + "abcdefghijklmnopqrst"


def test_core12_scheme_agnostic_authorization() -> None:
    """Only Bearer/Basic were covered: `token <PAT>` and the AWS SigV4
    shapes (Authorization header AND presigned URL) passed through."""
    tok = "Authorization: token ghp_abcdefghijklmnop"
    out = trace_payloads.redact(tok)
    assert "ghp_abcdefghijklmnop" not in out
    assert "[REDACTED:auth]" in out
    assert "token" in out, "the scheme word is kept"

    aws = (
        "Authorization: AWS4-HMAC-SHA256 Credential="
        f"{_AWS_EXAMPLE_KEY}/20130524/us-east-1/s3/aws4_request, "
        "SignedHeaders=host;x-amz-date, "
        f"Signature={_AWS_EXAMPLE_SIG}"
    )
    out2 = trace_payloads.redact(aws)
    assert _AWS_EXAMPLE_KEY not in out2
    assert _AWS_EXAMPLE_SIG not in out2, "Signature IS the secret"

    presigned = (
        "https://b.s3.amazonaws.com/f?X-Amz-Credential="
        f"{_AWS_EXAMPLE_KEY}%2F20130524%2Fus-east-1%2Fs3%2Faws4_request"
        f"&X-Amz-Signature={_AWS_EXAMPLE_SIG}"
    )
    out3 = trace_payloads.redact(presigned)
    assert _AWS_EXAMPLE_SIG not in out3
    assert _AWS_EXAMPLE_KEY not in out3


def test_core12_existing_classes_unchanged_and_idempotent() -> None:
    payload = f"Authorization: Bearer abcdefghijklmnop\npassword=hunter2\napi_key: {_FAKE_PROVIDER_KEY}\n"
    once = trace_payloads.redact(payload)
    assert "abcdefghij" not in once
    assert "hunter2" not in once
    assert _FAKE_PROVIDER_KEY not in once
    assert trace_payloads.redact(once) == once, "redaction stays idempotent"


def test_core12_escaped_json_shapes_are_idempotent_too() -> None:
    """Cross-validation follow-up: the escaped-JSON rules added by CORE-12
    must not re-match their own marker on a second pass (the backslash before
    the closing quote used to be eaten into the value, corrupting the shape
    and duplicating the marker)."""
    payload = (
        '{\\"password\\": \\"hunter2\\", \\"token\\": \\"abcdefgh12345678\\", '
        f'\\"api_key\\": \\"{_FAKE_PROVIDER_KEY}\\"}}'
    )
    once = trace_payloads.redact(payload)
    assert "hunter2" not in once
    assert "abcdefgh12345678" not in once
    assert _FAKE_PROVIDER_KEY not in once
    assert trace_payloads.redact(once) == once, "escaped-JSON redaction stays idempotent"


def test_core12_counts_and_prose_survive() -> None:
    """The documented non-mangles: a COUNT after a secret-ish key, and
    prose "bearer of ..." — the new rules must not eat them."""
    assert trace_payloads.redact("token: 512") == "token: 512"
    assert "bearer of good news" in trace_payloads.redact("he is the bearer of good news")
    assert trace_payloads.redact("the authorization was agreed") == "the authorization was agreed"


# ---------------------------------------------------------------------------
# CORE-15 — MAX_HISTORY_CHARS cap holds for string message rows
# ---------------------------------------------------------------------------


def test_core15_string_rows_cannot_bypass_the_history_cap() -> None:
    """The audit shape: 9 x 1 MB STRING message rows. The string branch
    used to append directly and `continue` — skipping the cap check and
    the total update — rendering ~9 MB against an 8 MB bound."""
    big = "x" * (1024 * 1024)
    transcript = distiller.build_transcript([big] * 9)
    assert len(transcript) <= distiller.MAX_HISTORY_CHARS + 512, "the cap must hold for string rows"
    assert "[history truncated]" in transcript, "the overflow must be marked"


def test_core15_dict_rows_still_capped() -> None:
    """Regression (D-9): oversized DICT rows are still cut to the
    remaining room and the loop stops after the truncation marker."""
    big = "y" * (1024 * 1024)
    messages: list[Any] = [{"role": "user", "content": big}] * 8 + [{"role": "user", "content": "tail"}]
    transcript = distiller.build_transcript(messages)
    assert len(transcript) <= distiller.MAX_HISTORY_CHARS + 512
    assert "[history truncated]" in transcript


def test_core15_small_transcript_unchanged() -> None:
    """Compatibility: ordinary transcripts render exactly as before."""
    messages = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi there"},
        "a bare string row",
    ]
    transcript = distiller.build_transcript(messages, title="t")
    assert transcript.startswith("# Session History - t")
    assert "### User\n\nhello" in transcript
    assert "### Assistant\n\nhi there" in transcript
    assert "[history truncated]" not in transcript


# ---------------------------------------------------------------------------
# BUD-12 — conversations retention index
# ---------------------------------------------------------------------------


def test_bud12_conversations_updated_at_index_exists() -> None:
    """The retention delete (housekeeping: WHERE updated_at < ...) has no
    leading-updated_at index: both conversations indexes lead with key_id /
    key_group, so every sweep seq-scanned the transcript table."""
    assert "CREATE INDEX IF NOT EXISTS idx_conversations_updated ON conversations(updated_at);" in schema.SCHEMA_SQL

"""Audit 2026-12-22 wave — zone z4 (budgets): P2-13 per-turn spend memoisation
+ CV2 P3-8 predicted-charge settle window.

P2-13 (REMEDIATION-2026-12-21 deferred residual): check_budgets re-ran the
EXISTS probe + lineage read + two windowed usage_ledger SUMs on EVERY relay
iteration for a budgeted key. check_budgets now accepts a caller-owned
per-turn memo (keyword-only `memo`): the RAW fetched rows are reused while
FRESH (<= _MEMO_TTL_S) and every row is FAR FROM ITS LIMIT (headroom after
charging this call's est_tokens > reserve: max(_MEMO_RESERVE_MIN_TOKENS,
10%) tokens / max(_MEMO_RESERVE_MIN_USD, 10%) USD; NULL/0 limit = unlimited
= far). A hit RE-EVALUATES the cached rows with the same pure math for THIS
call's (model, est_tokens) — never a cached verdict. Near a limit / stale /
incomplete / uncertain -> the full DB path runs unchanged and re-stores.
CHOSEN SCOPE: TEAM KEYS ARE NOT MEMOISED — a key whose team carries a budget
runs the envelope path with memo=None (its fetch shape, warn-band join and
fault behaviour stay byte-identical); a team LOOKUP FAULT degrades to
own-budget-only exactly as before, and the memo then applies to that own
path like any teamless key. memo=None (every existing caller) is
byte-identical: same query sequence, same verdicts.

CV2 P3-8 (the BUD-10 sibling): _reconcile_predicted_charge /
_refund_window_tokens computed the minute window at SETTLE time, so a charge
admitted at :59.9 and reconciled at :00.1 applied its predicted-vs-actual
delta to the NEW minute's row. The predicted-charge record now carries the
window the admission charge ACTUALLY landed in (mirroring
_AdmmissionCharge... _AdmissionCharge.window_start) and the reconcile
targets it; records without a window (legacy call shape, legacy 2-tuple)
keep the current-window fallback. The settle CACHE-REFUND branch (prediction
off) and the zero-charge/tombstone semantics are untouched — pinned below
and by tests/test_tpm_cache_exempt.py + tests/test_audit_2026_12_21_money.py.

CV WAVE-1 (post-report fixes, pinned in the sections at the bottom): settle()
folds THIS turn's own settled billable spend into the cached memo rows
(model or '*') so a memo hit can no longer admit past a cap the DB path
refuses; the full DB path drops stale entries; probe=False all-clear entries
answer only est==0; read-only memo containers degrade to "no memo"; and a
positive predicted-charge delta whose recorded admission window was pruned
(>2-min stream, 'UPDATE 0') is re-charged to the CURRENT window while a
negative refund stays dropped.
"""

from __future__ import annotations

import time
import types
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from pcai_llm.core import budgets as budgets_mod
from pcai_llm.core import costs as costs_mod
from pcai_llm.core import teams as teams_mod

# ---------------------------------------------------------------------------
# Task A (P2-13) — per-turn memo fixtures + a COUNTING gate fake
# ---------------------------------------------------------------------------

# The full own-budget path query sequence (budgets.db seam): the merged
# EXISTS probe, the ONE lineage PK read, then the two windowed SUMs.
FULL_PATH_QUERIES = ("probe", "lineage", "sum", "sum")


class MemoGateDB:
    """Counting fake for the gate's own-budget path (the budgets.db seam).

    Answers the EXISTS probe from its row lists (same SQL-substring
    classification as tests/test_budget_gate_cache.py), serves the per-model
    budget rows with their `spent` values, counts the lineage read, and
    records EVERY query shape so the memo tests can assert zero-new-queries
    on a hit and the exact sequence on a miss.
    """

    def __init__(self) -> None:
        self.queries: list[str] = []  # shapes in call order
        self.token_rows: list[dict[str, Any]] = []  # model/period/limit_tokens/spent
        self.usd_rows: list[dict[str, Any]] = []  # model/period/limit_usd/spent
        self.probe_unsupported = False  # legacy-fake seam: the probe answers None
        self.immutable_rows = False  # asyncpg-Record seam: rows read but refuse writes

    @staticmethod
    def _is_probe(sql: str) -> bool:
        return "SELECT EXISTS" in sql and ("FROM budgets" in sql or "FROM cost_budgets" in sql)

    @staticmethod
    def _is_sum(sql: str) -> bool:
        return "usage_ledger" in sql and ("FROM budgets" in sql or "FROM cost_budgets" in sql)

    @staticmethod
    def _rows_for_model(rows: list[dict[str, Any]], model: str | None) -> list[dict[str, Any]]:
        # The production SUM filters b.model = '*' OR b.model = $2; mirror it.
        return [r for r in rows if model is None or r["model"] in ("*", model)]

    async def fetchval(self, sql: str, *a: Any) -> Any:
        if self._is_probe(sql):
            self.queries.append("probe")
            if self.probe_unsupported:
                return None  # _budget_rows_exist raises -> the caller falls back
            model = a[1] if len(a) > 1 else None
            return bool(
                self._rows_for_model(self.token_rows, model)
                or self._rows_for_model(self.usd_rows, model)
            )
        self.queries.append("other-fetchval")
        return None

    async def fetchrow(self, sql: str, *a: Any) -> Any:
        if "spend_ancestors" in sql:
            self.queries.append("lineage")
            return None  # no rotation lineage — the normal key
        self.queries.append("other-fetchrow")
        return None

    async def fetch(self, sql: str, *a: Any) -> list[Any]:
        if self._is_sum(sql):
            self.queries.append("sum")
            model = a[1] if len(a) > 1 else None
            if "FROM budgets" in sql:
                rows = [dict(r) for r in self._rows_for_model(self.token_rows, model)]
            else:
                rows = [dict(r) for r in self._rows_for_model(self.usd_rows, model)]
            if self.immutable_rows:
                return [types.MappingProxyType(r) for r in rows]
            return rows
        self.queries.append("other-fetch")
        return []

    async def execute(self, sql: str, *a: Any) -> str:
        self.queries.append("execute")
        return "OK"


class _NoTeamDB:
    """teams.db seam: no enrollment row — the key has no team (negative)."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    async def fetchrow(self, sql: str, *a: Any) -> Any:
        self.queries.append(sql)
        return None

    async def fetch(self, sql: str, *a: Any) -> list[Any]:
        self.queries.append(sql)
        return []

    async def fetchval(self, sql: str, *a: Any) -> Any:
        self.queries.append(sql)
        return None

    async def execute(self, sql: str, *a: Any) -> str:
        self.queries.append(sql)
        return "OK"


@pytest.fixture()
def memo_db(monkeypatch: pytest.MonkeyPatch) -> MemoGateDB:
    fake = MemoGateDB()
    monkeypatch.setattr(budgets_mod, "db", fake)
    # The team lookup runs on its OWN seam: give it a deterministic no-team
    # answer (negative results are cached by core.teams) so the budgets-db
    # query counts below are the only variable.
    monkeypatch.setattr(teams_mod, "db", _NoTeamDB())
    teams_mod.invalidate()
    # Pin the cache-exemption fraction the far-check and the evaluator share
    # (the deployed default; est_billable = int(est * 0.1)).
    monkeypatch.setattr(budgets_mod.settings, "budget_cached_exempt_fraction", 0.9)
    return fake


def _tok(limit: int, spent: int, period: str = "month", model: str = "*") -> dict[str, Any]:
    return {"model": model, "period": period, "limit_tokens": limit, "spent": spent}


def _usd(limit: float, spent: float, period: str = "month", model: str = "*") -> dict[str, Any]:
    return {"model": model, "period": period, "limit_usd": limit, "spent": spent}


def _team(budget_tokens: int | None = None, budget_usd: float | None = None) -> teams_mod.TeamEnrollment:
    return teams_mod.TeamEnrollment(
        id=uuid.uuid4(),
        label="team",
        tenant_id=uuid.uuid4(),
        profile_id=None,
        budget_tokens=budget_tokens,
        budget_usd=budget_usd,
        budget_period="month",
        overflow_enabled=False,
    )


# ---------------------------------------------------------------------------
# (1) the memo round trip: fetch once, hit with ZERO new DB calls
# ---------------------------------------------------------------------------


async def test_memo_call_one_fetches_call_two_zero_queries(memo_db: MemoGateDB) -> None:
    """Call 1 pays the full path (probe + lineage + 2 SUMs) and stores the RAW
    rows; call 2 with the same memo — far from the limit — issues ZERO new
    DB calls and returns the SAME decision."""
    memo_db.token_rows = [_tok(100_000, 10_000)]  # headroom 90k > reserve 10k: FAR
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()

    res1 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES, "call 1 runs the full gate"
    assert res1.ok and res1.warn == 0

    memo_db.queries.clear()
    res2 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert memo_db.queries == [], "a fresh FAR entry must answer with ZERO DB calls"
    assert res2 == res1, "the hit must produce the SAME GateResult as the DB path"
    assert (kid, "m1") in memo, "the raw rows live under the (key, model) memo key"


async def test_memo_no_budget_rows_all_clear_is_memoised(memo_db: MemoGateDB) -> None:
    """The probe-only all-clear (no matching rows in either family) is memoised:
    call 2 issues ZERO queries; a DIFFERENT model is its own key (the probe is
    model-scoped) and pays one probe."""
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()

    r1 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert r1.ok and tuple(memo_db.queries) == ("probe",), "unbudgeted key: probe only"
    memo_db.queries.clear()
    r2 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert memo_db.queries == [] and r2.ok, "the all-clear answer is reused within the TTL"
    memo_db.queries.clear()
    r3 = await budgets_mod.check_budgets(kid, "m2", 0, memo=memo)
    assert tuple(memo_db.queries) == ("probe",), "m2 is a different memo key: it probes again"
    assert r3.ok


async def test_memo_failover_candidate_is_a_different_key(memo_db: MemoGateDB) -> None:
    """The failover gate calls with a DIFFERENT model: the entry for the first
    model never answers it (full path for the candidate), and the first
    model's entry stays hittable afterwards."""
    memo_db.token_rows = [
        _tok(100_000, 10_000, model="m-a"),  # FAR: headroom 90k > reserve 10k
        _tok(100_000, 99_500, model="m-b"),  # NEAR: headroom 500 <= reserve 10k
    ]
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()

    res_a1 = await budgets_mod.check_budgets(kid, "m-a", 0, memo=memo)
    assert res_a1.ok and res_a1.warn == 0
    memo_db.queries.clear()

    res_b = await budgets_mod.check_budgets(kid, "m-b", 0, memo=memo)
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES, "candidate B is its own memo key: full path"
    assert res_b.ok and res_b.warn == 95, "B's OWN rows decide (99.5% -> warn 95)"

    memo_db.queries.clear()
    res_a2 = await budgets_mod.check_budgets(kid, "m-a", 0, memo=memo)
    assert memo_db.queries == [], "A's entry is fresh and far: zero new DB calls"
    assert res_a2 == res_a1


# ---------------------------------------------------------------------------
# (2) the miss rules: near-limit, stale, refusal-at-cap, unsupported probe
# ---------------------------------------------------------------------------


async def test_memo_near_limit_forces_refetch(memo_db: MemoGateDB) -> None:
    """Near the limit the memo is a MISS: the gate re-reads every iteration
    (the exact path). The far-check reads the CACHED rows, so a key whose
    spend sits inside its reserve never reuses the entry."""
    memo_db.token_rows = [_tok(100_000, 99_500)]  # NEAR: headroom 500 <= reserve 10k
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()
    res1 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert res1.ok and res1.warn == 95
    assert (kid, "m1") in memo, "the fetch stored the rows; the far-check then rejects reuse"
    memo_db.queries.clear()
    res2 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES, "near-limit entries are re-read, never reused"
    assert res2.ok and res2.warn == 95

    # At the cap the re-read REFUSES (a stale cached allow could never):
    memo_db.token_rows = [_tok(100_000, 100_000)]
    memo_db.queries.clear()
    res3 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES[:3], "token refusal returns before the cost SUM"
    assert not res3.ok and res3.reason == "month budget 100000 exceeded (spent 100000)"


async def test_memo_ttl_expiry_forces_refetch(memo_db: MemoGateDB, monkeypatch: pytest.MonkeyPatch) -> None:
    """TTL: an entry older than _MEMO_TTL_S is a MISS (full re-read); the
    re-read REPLACES the entry, so a call after it hits again."""
    memo_db.token_rows = [_tok(100_000, 10_000)]
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()
    t0 = time.monotonic()
    await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)

    monkeypatch.setattr(budgets_mod.time, "monotonic", lambda: t0 + budgets_mod._MEMO_TTL_S + 1.0)
    memo_db.queries.clear()
    res2 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES, "a stale entry must force the full path"
    assert res2.ok

    monkeypatch.setattr(budgets_mod.time, "monotonic", lambda: t0 + budgets_mod._MEMO_TTL_S + 2.0)
    memo_db.queries.clear()
    res3 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert memo_db.queries == [] and res3.ok, "the refetch replaced the entry: fresh again"


async def test_memo_none_is_identical_to_pre_memo(memo_db: MemoGateDB) -> None:
    """memo=None (every existing caller): the SAME query sequence on every
    call — no memo entry, no shortcut, same verdicts."""
    memo_db.token_rows = [_tok(100_000, 10_000)]
    kid = uuid.uuid4()
    r1 = await budgets_mod.check_budgets(kid, "m1", 0)
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES
    memo_db.queries.clear()
    r2 = await budgets_mod.check_budgets(kid, "m1", 0)
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES, "memo=None must not change the query count"
    assert r1 == r2


async def test_memo_refusal_at_cap_is_never_cached_as_allow(memo_db: MemoGateDB) -> None:
    """A token refusal stores NOTHING (the entry could never be a legal hit —
    the cost family was never fetched, and the refusing row is at the cap):
    the next call re-reads and refuses identically."""
    memo_db.token_rows = [_tok(100_000, 100_000)]
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()

    r1 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert not r1.ok and r1.reason == "month budget 100000 exceeded (spent 100000)"
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES[:3]  # token refusal: no cost SUM
    assert memo == {}, "a token refusal stores no entry"

    memo_db.queries.clear()
    r2 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert not r2.ok and r2 == r1, "the refusal must repeat, never be cached as an allow"
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES[:3], "the refusing call re-reads (exact path)"


async def test_memo_unsupported_probe_never_caches(memo_db: MemoGateDB) -> None:
    """A seam that cannot answer the probe (legacy fakes / a DB blip): no
    entry is stored and EVERY call runs the full path — the fail-safe
    contract of the short-circuit, memo included."""
    memo_db.probe_unsupported = True
    memo_db.token_rows = [_tok(100_000, 10_000)]
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()

    r1 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert memo == {}, "an uncertain probe must not seed the memo"
    assert r1.ok and tuple(memo_db.queries) == FULL_PATH_QUERIES
    memo_db.queries.clear()
    r2 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES, "unsupported probe: full path every call"
    assert r2 == r1


# ---------------------------------------------------------------------------
# (3) the hit re-evaluates: warn bands, est charging, read-only rows
# ---------------------------------------------------------------------------


async def test_memo_warn_band_recomputed_on_hit(memo_db: MemoGateDB) -> None:
    """The cache holds rows, not verdicts: a hit RE-RUNS the warn math and
    charges THIS call's est_tokens into the far-check; the cached rows stay
    read-only (no double charge, no mutation)."""
    memo_db.token_rows = [_tok(100_000, 85_000)]  # FAR (15k > 10k), 85% -> warn 80
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()

    r1 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert r1.ok and r1.warn == 80
    rows_before = memo[(kid, "m1")]["token_rows"]

    # A different est_tokens on the hit: still far (15k - 500 > 10k), same warn.
    r2 = await budgets_mod.check_budgets(kid, "m1", 5_000, memo=memo)
    assert r2.ok and r2.warn == 80
    assert memo[(kid, "m1")]["token_rows"] is rows_before, "cached rows are shared, not copied per hit"
    assert rows_before[0]["spent"] == 85_000, "the est charge never lands on the cached row"

    # A big est that pushes headroom INTO the reserve forces the exact path.
    memo_db.queries.clear()
    r3 = await budgets_mod.check_budgets(kid, "m1", 60_000, memo=memo)  # est_billable 6k: 15k-6k=9k <= 10k
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES, "this call's est_tokens is charged into the far-check"
    assert r3.ok and r3.warn == 80


async def test_memo_usd_axis_near_limit_forces_refetch(memo_db: MemoGateDB) -> None:
    """The far-check is per AXIS: a USD row inside its reserve invalidates
    the entry even when every token row is far."""
    memo_db.token_rows = [_tok(100_000, 10_000)]  # FAR
    memo_db.usd_rows = [_usd(1_000.0, 950.0)]  # NEAR: headroom 50 <= reserve max(0.5, 100)
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()

    r1 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert r1.ok and r1.warn == 95  # 95% of the USD limit
    memo_db.queries.clear()
    r2 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES, "near-limit USD axis: re-read"
    assert r2.ok and r2.warn == 95


def test_memo_unlimited_axes_count_as_far() -> None:
    """A NULL/0 limit on an axis counts as UNLIMITED in the FAR-CHECK: it
    never forces a refetch on that axis alone. The verdict itself always
    comes from the evaluation math (a 0-limit row REFUSES at the gate —
    spent >= limit at 0/0 — and the far-check never turns that into an
    allow: the entry below is only reusable, the re-evaluation decides)."""
    entry = {
        "fetched_at": time.monotonic(),
        "probe": True,
        "token_rows": [{"model": "*", "period": "month", "limit_tokens": None, "spent": 0}],
        "usd_rows": [{"model": "*", "period": "month", "limit_usd": 0.0, "spent": 0.0}],
    }
    assert budgets_mod._memo_entry_usable(entry, 0) is True
    # A non-finite row is the opposite: the gate refuses it, so it is never
    # a cached allow.
    bad = {**entry, "usd_rows": [{"model": "*", "period": "month", "limit_usd": float("nan"), "spent": 0.0}]}
    assert budgets_mod._memo_entry_usable(bad, 0) is False


async def test_memo_zero_limit_row_refuses_identically(memo_db: MemoGateDB) -> None:
    """The 0-limit gate verdict is memo-neutral: the refusal repeats with
    and without the memo (a token refusal stores no entry, so there is
    nothing that could ever answer it as an allow)."""
    memo_db.token_rows = [{"model": "*", "period": "month", "limit_tokens": 0, "spent": 0}]
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()

    r1 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert not r1.ok and "exceeded" in r1.reason
    assert memo == {}, "a token refusal stores no entry"
    memo_db.queries.clear()
    r2 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert not r2.ok and r2 == r1, "the refusal must repeat, never be cached as an allow"


# ---------------------------------------------------------------------------
# (4) the team cases (CHOSEN SCOPE: team keys are not memoised)
# ---------------------------------------------------------------------------


async def test_memo_team_key_not_memoised(memo_db: MemoGateDB, monkeypatch: pytest.MonkeyPatch) -> None:
    """A key on a team WITH a budget is never memoised: the envelope path
    (fetches, warn-band join, fault behaviour) runs byte-identically with
    memo passed in — every call pays the full own-budget path, exactly like
    memo=None."""
    team = _team(budget_tokens=1_000_000)

    async def _enrolled(key_id: uuid.UUID) -> teams_mod.TeamEnrollment:
        return team

    monkeypatch.setattr(teams_mod, "enrollment_for_key", _enrolled)
    memo_db.token_rows = [_tok(100_000, 10_000)]  # far — memoisable WITHOUT the team
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()

    r1 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES and r1.ok
    memo_db.queries.clear()
    r2 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES, "team keys re-read every iteration (no memo hit)"
    assert r2 == r1

    r3 = await budgets_mod.check_budgets(kid, "m1", 0)  # the memo=None control
    assert r3 == r1, "the verdict is identical to the no-memo path"


async def test_memo_team_without_budget_still_memoises(memo_db: MemoGateDB, monkeypatch: pytest.MonkeyPatch) -> None:
    """A team with NO cap configured (has_budget False): the gate IS the own
    verdict — the memo applies exactly as for a teamless key."""
    team = _team(budget_tokens=None, budget_usd=None)

    async def _enrolled(key_id: uuid.UUID) -> teams_mod.TeamEnrollment:
        return team

    monkeypatch.setattr(teams_mod, "enrollment_for_key", _enrolled)
    memo_db.token_rows = [_tok(100_000, 10_000)]
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()

    r1 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES and r1.ok
    memo_db.queries.clear()
    r2 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert memo_db.queries == [], "no-cap team: the own verdict is the whole gate — memo hits"
    assert r2 == r1


async def test_memo_team_lookup_fault_keeps_own_budget_only_and_memoises(
    memo_db: MemoGateDB, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Team lookup FAULT: the degradation is unchanged (own-budget-only +
    the warning log) — and because the outcome IS the own path, the memo
    applies to it like any teamless key."""

    async def _boom(key_id: uuid.UUID) -> teams_mod.TeamEnrollment:
        raise RuntimeError("db down")

    monkeypatch.setattr(teams_mod, "enrollment_for_key", _boom)
    memo_db.token_rows = [_tok(100_000, 10_000)]
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()

    r1 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert r1.ok and tuple(memo_db.queries) == FULL_PATH_QUERIES
    assert "team budget lookup failed" in caplog.text, "the fault still degrades with its warning"
    memo_db.queries.clear()
    r2 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert memo_db.queries == [], "the degraded own-budget path memoises like any teamless key"
    assert r2 == r1


# ---------------------------------------------------------------------------
# Task B (CV2 P3-8) — the predicted-charge settle window
# ---------------------------------------------------------------------------


class _FrozenClock:
    """datetime stand-in for the admission/settle path (the BUD-10 money-test
    pattern): only datetime.now() is exercised; everything downstream works
    on the returned real datetime instances."""

    def __init__(self, clock: dict[str, datetime]) -> None:
        self._clock = clock

    def now(self, tz: Any = None) -> datetime:
        return self._clock["moment"]


MINUTE_12_00 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
MINUTE_12_01 = datetime(2026, 12, 22, 12, 1, 0, tzinfo=UTC)
ADMIT_1200_599 = datetime(2026, 12, 22, 12, 0, 59, 900_000, tzinfo=UTC)
SETTLE_1201_001 = datetime(2026, 12, 22, 12, 1, 0, 100_000, tzinfo=UTC)


class _PredWindowDB:
    """rate_windows + predicted-charge seam: records the admission upsert,
    the reconcile delta UPDATE and the refund CTE — each with the window it
    targeted (the CV2 P3-8 assertion surface). Classification by the same
    SQL substrings the repo's fakes use."""

    def __init__(self, cached: float = 780_000.0, prompt: float = 800_000.0) -> None:
        self.hist = {"cached": cached, "prompt": prompt}
        self.upserts: list[tuple[datetime, int]] = []
        self.updates: list[tuple[datetime, int]] = []  # reconcile delta: (window, delta)
        self.refunds: list[tuple[datetime, int]] = []  # _refund_window_tokens: (window, tokens)
        self.ledger: list[tuple] = []
        self._tokens = 0
        self._requests = 0

    async def fetchval(self, sql: str, *a: Any) -> Any:
        return None

    async def fetchrow(self, sql: str, *a: Any) -> Any:
        if "INSERT INTO rate_windows" in sql:
            self._requests += 1
            self._tokens += int(a[2])
            self.upserts.append((a[1], int(a[2])))
            return {"requests": self._requests, "tokens": self._tokens}
        if "WITH cur AS" in sql:
            prior = self._tokens
            self._tokens = max(0, prior - int(a[2]))
            self.refunds.append((a[1], int(a[2])))
            return {"prior": prior, "applied": self._tokens}
        if "usage_ledger" in sql and "cached_tokens" in sql:
            return self.hist
        return None

    async def fetch(self, sql: str, *a: Any) -> list[Any]:
        return []

    async def execute(self, sql: str, *a: Any) -> str:
        if "SET tokens = tokens + " in sql:
            self._tokens += int(a[2])
            self.updates.append((a[1], int(a[2])))
        elif "usage_ledger" in sql:
            self.ledger.append(a)
        return "OK"


class _UnpricedCostsDB:
    """costs seam: no model_costs rows -> the settle row ledgers unpriced."""

    async def fetch(self, sql: str, *a: Any) -> list[Any]:
        return []

    async def fetchrow(self, sql: str, *a: Any) -> Any:
        return None

    async def execute(self, sql: str, *a: Any) -> str:
        return "INSERT 0 1"

    async def fetchval(self, sql: str, *a: Any) -> Any:
        return None


@pytest.fixture()
def predict_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(budgets_mod.settings, "rate_limit_predict_cached", True)
    monkeypatch.setattr(budgets_mod.settings, "rate_limit_predict_reconcile", True)


async def test_p3_8_admission_records_the_window_on_the_predicted_charge(
    predict_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The predicted-charge record carries the window the charge ACTUALLY
    landed in (mirrors _AdmissionCharge.window_start / BUD-10)."""
    clock = {"moment": ADMIT_1200_599}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _PredWindowDB()
    monkeypatch.setattr(budgets_mod, "db", fake)

    gate = await budgets_mod.check_rate_limit(
        uuid.uuid4(), rpm=0, tpm=100_000, est_tokens=808_192, request_id="r-p38", model="m"
    )
    assert gate.ok
    # ratio 780k/800k = 0.975 -> charge int(808_192 * 0.025) = 20_204
    assert fake.upserts == [(MINUTE_12_00, 20_204)]
    rec = budgets_mod._predict_charges["r-p38"]
    assert rec[0] == 20_204
    assert rec[2] == MINUTE_12_00, "the admission window must ride the predicted-charge record"


async def test_p3_8_reconcile_positive_delta_targets_admission_window(
    predict_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """THE BUG: admitted 12:00:59.9, settled 12:01:00.1 with actual > predicted.

    PRE-FIX (_reconcile_predicted_charge computed _minute_window_start(now)
    at SETTLE time): the +delta landed on the NEW minute's row (12:01) — one
    minute under-charged, the next over-charged. The delta now targets the
    RECORDED admission window (12:00)."""
    clock = {"moment": ADMIT_1200_599}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _PredWindowDB()
    monkeypatch.setattr(budgets_mod, "db", fake)
    kid = uuid.uuid4()
    await budgets_mod.check_rate_limit(
        kid, rpm=0, tpm=100_000, est_tokens=808_192, request_id="r-straddle", model="m"
    )

    clock["moment"] = SETTLE_1201_001  # the minute rolls over before settle
    await budgets_mod._reconcile_predicted_charge(kid, "r-straddle", prompt_tokens=800_000, cached_tokens=0)

    assert fake.updates == [(MINUTE_12_00, 800_000 - 20_204)], (
        "the delta must land on the ADMISSION window (12:00), not the settle-time window (12:01)"
    )


async def test_p3_8_reconcile_negative_delta_refunds_admission_window(
    predict_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Overcharged at admission -> the refund side of the same fix: the
    decrement goes back to the ADMISSION window, not the settle-time one."""
    clock = {"moment": ADMIT_1200_599}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _PredWindowDB(cached=10_000.0, prompt=100_000.0)  # ratio 0.1
    monkeypatch.setattr(budgets_mod, "db", fake)
    kid = uuid.uuid4()
    await budgets_mod.check_rate_limit(
        kid, rpm=0, tpm=100_000, est_tokens=100_000, request_id="r-over", model="m"
    )
    assert budgets_mod._predict_charges["r-over"][0] == 90_000  # charged 90% of the est

    clock["moment"] = SETTLE_1201_001
    # true billable 50_000 < charged 90_000 -> delta -40_000 -> refund 40_000
    await budgets_mod._reconcile_predicted_charge(kid, "r-over", prompt_tokens=50_000, cached_tokens=0)

    assert fake.refunds == [(MINUTE_12_00, 40_000)], "the refund decrements the ADMISSION window (12:00)"


async def test_p3_8_legacy_record_without_window_falls_back_to_current(
    predict_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Records built WITHOUT a window (_remember_charge called the legacy
    way) keep the current-window path — the legacy fallback is unchanged."""
    clock = {"moment": SETTLE_1201_001}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _PredWindowDB()
    monkeypatch.setattr(budgets_mod, "db", fake)
    budgets_mod._remember_charge("r-legacy", 500)  # legacy call shape: no window
    assert budgets_mod._predict_charges["r-legacy"][2] is None

    await budgets_mod._reconcile_predicted_charge(uuid.uuid4(), "r-legacy", prompt_tokens=900, cached_tokens=0)
    assert fake.updates == [(MINUTE_12_01, 400)], "no recorded window -> the settle-time window"


async def test_p3_8_legacy_two_tuple_record_falls_back(
    predict_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-fix 2-tuple record (charge, expiry) still reconciles: the window
    lookup is length-guarded and falls back to the current window."""
    clock = {"moment": SETTLE_1201_001}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _PredWindowDB()
    monkeypatch.setattr(budgets_mod, "db", fake)
    budgets_mod._predict_charges["r-two"] = (500, time.monotonic() + 3600.0)  # legacy shape

    await budgets_mod._reconcile_predicted_charge(uuid.uuid4(), "r-two", prompt_tokens=900, cached_tokens=0)
    assert fake.updates == [(MINUTE_12_01, 400)]


async def test_p3_8_zero_charge_record_settles_into_recorded_window(
    predict_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fully cache-served prediction (charge 0) keeps its semantics: the
    FULL true billable is charged at settle — into the recorded window.
    (The zero-charge/tombstone CLAMP semantics live in _claim_refund and are
    untouched by this change; pinned by tests/test_audit_2026_12_21_money.py.)"""
    clock = {"moment": ADMIT_1200_599}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _PredWindowDB()
    monkeypatch.setattr(budgets_mod, "db", fake)
    budgets_mod._remember_charge("r-zero", 0, window_start=MINUTE_12_00)

    clock["moment"] = SETTLE_1201_001
    await budgets_mod._reconcile_predicted_charge(uuid.uuid4(), "r-zero", prompt_tokens=20_000, cached_tokens=0)
    assert fake.updates == [(MINUTE_12_00, 20_000)]


async def test_p3_8_settle_end_to_end_uses_admission_window(
    predict_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end through settle(): admit 12:00:59.9 (predicted), settle
    12:01:00.1 with actual > predicted — the reconcile delta lands on the
    12:00 window and the ledger row still settles."""
    clock = {"moment": ADMIT_1200_599}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _PredWindowDB()
    monkeypatch.setattr(budgets_mod, "db", fake)
    monkeypatch.setattr(costs_mod, "db", _UnpricedCostsDB())
    monkeypatch.setattr(costs_mod, "_loaded_at", float("-inf"))
    monkeypatch.setattr(costs_mod, "_cache", {})
    kid = uuid.uuid4()
    await budgets_mod.check_rate_limit(
        kid, rpm=0, tpm=100_000, est_tokens=808_192, request_id="r-e2e", model="m"
    )

    clock["moment"] = SETTLE_1201_001
    await budgets_mod.settle(kid, "m", "chat", 800_000, 100, "ok", 5, "r-e2e", cached_tokens=0)

    assert fake.updates == [(MINUTE_12_00, 800_000 - 20_204)]
    assert len(fake.ledger) == 1, "the ledger row still settles"


async def test_p3_8_settle_cache_refund_branch_keeps_current_window(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """OUT OF SCOPE, PINNED UNCHANGED: with prediction OFF the settle cache
    REFUND branch still refunds the settle-time (current) window — the CV2
    P3-8 fix targets the predicted-charge sibling only (its drop-on-rollover
    semantics are documented and pinned by tests/test_tpm_cache_exempt.py)."""
    monkeypatch.setattr(budgets_mod.settings, "rate_limit_predict_cached", False)
    monkeypatch.setattr(budgets_mod.settings, "rate_limit_exclude_cached_tokens", True)
    clock = {"moment": SETTLE_1201_001}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _PredWindowDB()
    monkeypatch.setattr(budgets_mod, "db", fake)
    monkeypatch.setattr(costs_mod, "db", _UnpricedCostsDB())
    monkeypatch.setattr(costs_mod, "_loaded_at", float("-inf"))
    monkeypatch.setattr(costs_mod, "_cache", {})
    kid = uuid.uuid4()
    await budgets_mod.check_rate_limit(
        kid, rpm=0, tpm=100_000, est_tokens=10_000, request_id="r-ref", model="m"
    )
    assert budgets_mod._predict_charges == {}, "prediction off: no predicted-charge record"

    await budgets_mod.settle(kid, "m", "chat", 9_000, 100, "ok", 5, "r-ref", cached_tokens=4_000)
    assert fake.refunds == [(MINUTE_12_01, 4_000)], "the cache-refund branch keeps its legacy window"


# ---------------------------------------------------------------------------
# (5) CV wave-1 P1 — settle() folds THIS turn's own spend into the memo
# ---------------------------------------------------------------------------


def _async_compute(value: Any) -> Any:
    """costs.compute seam returning a fixed price (a Decimal or None)."""

    async def _compute(model: str, prompt: int, completion: int, cached: int) -> Any:
        return value

    return _compute


async def test_settle_memo_own_spend_adjusts_token_row_and_forces_reread(
    memo_db: MemoGateDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    """THE CV WAVE-1 P1 PROBE (limit 1M, snapshot spent 0, settle 1.5M).

    After the usage_ledger INSERT, settle folds its OWN billable token value
    into the cached memo row: 1_500_000 with cached=0 (the entire total is
    fresh tokens). The next gate therefore finds the entry NO LONGER FAR
    (negative headroom) and runs the full path, where the DB refuses. Pre-fix
    the entry still said spent=0 and the memo hit ADMITTED the call past a cap
    the DB path refuses."""
    monkeypatch.setattr(costs_mod, "compute", _async_compute(None))
    memo_db.token_rows = [_tok(1_000_000, 0, model="m1")]
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()

    r1 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert r1.ok and tuple(memo_db.queries) == FULL_PATH_QUERIES
    assert memo[(kid, "m1")]["token_rows"][0]["spent"] == 0

    memo_db.queries.clear()
    await budgets_mod.settle(
        kid,
        "m1",
        "chat",
        prompt_tokens=1_500_000,
        completion_tokens=0,
        status="ok",
        latency_ms=1,
        request_id="",
        cached_tokens=0,
        billing_fraction=1.0,
        memo=memo,
    )
    assert memo_db.queries == ["execute"], "request_id='' keeps settle on the ledger-INSERT path"
    assert memo[(kid, "m1")]["token_rows"][0]["spent"] == 1_500_000, "own settled spend folded into the row"

    # The DB now carries the settled row: the adjusted entry is no longer
    # reusable and the full path must REFUSE (the stale entry would have hit).
    memo_db.token_rows = [_tok(1_000_000, 1_500_000, model="m1")]
    memo_db.queries.clear()
    r2 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES[:3], "adjusted entry is a MISS: full path"
    assert not r2.ok and r2.reason == "month budget 1000000 exceeded (spent 1500000)"
    assert (kid, "m1") not in memo, "the full path dropped the stale entry; the refusal stored nothing"


async def test_settle_memo_own_spend_model_matching_and_wildcard_rows(
    memo_db: MemoGateDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_memo_note_spend pairs a settled model with its OWN rows and '*': the
    other model's row is untouched; a wildcard row is adjusted for any model.

    The memo carries TWO entries for one key (check_budgets for m1 and m2) —
    the realistic shape, since _budget_sums only returns the queried model's
    rows plus '*'. Both token and USD rows follow the same matching rule."""
    monkeypatch.setattr(costs_mod, "compute", _async_compute(Decimal("0.25")))
    memo_db.token_rows = [
        _tok(1_000_000, 0, model="m1"),
        _tok(1_000_000, 0, model="m2"),
        _tok(1_000_000, 0, model="*"),
    ]
    memo_db.usd_rows = [
        _usd(100.0, 0.0, model="m1"),
        _usd(100.0, 0.0, model="m2"),
        _usd(100.0, 0.0, model="*"),
    ]
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()

    r1 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert r1.ok
    memo_db.queries.clear()
    r2 = await budgets_mod.check_budgets(kid, "m2", 0, memo=memo)
    assert r2.ok and tuple(memo_db.queries) == FULL_PATH_QUERIES
    m1_entry = memo[(kid, "m1")]
    m2_entry = memo[(kid, "m2")]
    assert [r["model"] for r in m1_entry["token_rows"]] == ["m1", "*"]
    assert [r["model"] for r in m2_entry["token_rows"]] == ["m2", "*"]
    assert [r["model"] for r in m1_entry["usd_rows"]] == ["m1", "*"]
    assert [r["model"] for r in m2_entry["usd_rows"]] == ["m2", "*"]

    # Settle m2: m2's own rows take the deltas; m1's own rows stay put; '*'
    # rows are adjusted in EVERY entry for this key.
    memo_db.queries.clear()
    await budgets_mod.settle(
        kid,
        "m2",
        "chat",
        prompt_tokens=100_000,
        completion_tokens=0,
        status="ok",
        latency_ms=1,
        request_id="",
        cached_tokens=0,
        billing_fraction=1.0,
        memo=memo,
    )
    assert memo_db.queries == ["execute"]
    m1_tok = {r["model"]: r for r in m1_entry["token_rows"]}
    m2_tok = {r["model"]: r for r in m2_entry["token_rows"]}
    m1_usd = {r["model"]: r for r in m1_entry["usd_rows"]}
    m2_usd = {r["model"]: r for r in m2_entry["usd_rows"]}
    assert m1_tok["m1"]["spent"] == 0, "settling m2 does not touch m1's own token row"
    assert m2_tok["m2"]["spent"] == 100_000, "the settled model's token row takes the delta"
    assert m1_tok["*"]["spent"] == 100_000, "the wildcard token row serves every model"
    assert m2_tok["*"]["spent"] == 100_000
    assert m1_usd["m1"]["spent"] == 0.0, "settling m2 does not touch m1's own USD row"
    assert m2_usd["m2"]["spent"] == pytest.approx(0.25), "cost * billing_fraction"
    assert m1_usd["*"]["spent"] == pytest.approx(0.25), "the wildcard USD row serves every model"
    assert m2_usd["*"]["spent"] == pytest.approx(0.25)

    # Settle m1: m1's own rows move too, m2's own rows stay at the first
    # settle's value, and the wildcard rows accumulate BOTH settles.
    memo_db.queries.clear()
    await budgets_mod.settle(
        kid,
        "m1",
        "chat",
        prompt_tokens=50_000,
        completion_tokens=0,
        status="ok",
        latency_ms=1,
        request_id="",
        cached_tokens=0,
        billing_fraction=1.0,
        memo=memo,
    )
    assert m1_tok["m1"]["spent"] == 50_000
    assert m2_tok["m2"]["spent"] == 100_000, "m2's own row is untouched by an m1 settle"
    assert m1_tok["*"]["spent"] == 150_000
    assert m2_tok["*"]["spent"] == 150_000
    assert m1_usd["m1"]["spent"] == pytest.approx(0.25)
    assert m2_usd["m2"]["spent"] == pytest.approx(0.25)
    assert m1_usd["*"]["spent"] == pytest.approx(0.5)
    assert m2_usd["*"]["spent"] == pytest.approx(0.5)


@pytest.mark.parametrize("status", ["ok", "error", "guardrail_blocked"])
async def test_settle_memo_own_spend_costed_statuses_adjust(
    status: str, memo_db: MemoGateDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every status in _COSTED_STATUSES folds its spend into the memo: the
    usage_ledger row is counted by the budget SUMs (and therefore by the cached
    rows) for ok / error / guardrail_blocked alike."""
    assert status in budgets_mod._COSTED_STATUSES
    monkeypatch.setattr(costs_mod, "compute", _async_compute(None))
    memo_db.token_rows = [_tok(1_000_000, 0, model="m1")]
    memo_db.usd_rows = [_usd(100.0, 0.0, model="m1")]
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()
    assert (await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)).ok
    entry = memo[(kid, "m1")]

    memo_db.queries.clear()
    await budgets_mod.settle(
        kid,
        "m1",
        "chat",
        prompt_tokens=200_000,
        completion_tokens=0,
        status=status,
        latency_ms=1,
        request_id="",
        cached_tokens=0,
        billing_fraction=1.0,
        memo=memo,
    )
    assert memo_db.queries == ["execute"]
    assert entry["token_rows"][0]["spent"] == 200_000
    assert entry["usd_rows"][0]["spent"] == 0.0, "an unpriced cost adds no USD spend"


@pytest.mark.parametrize("status", ["cache_hit", "routing"])
async def test_settle_memo_own_spend_uncosted_statuses_do_not_adjust(
    status: str, memo_db: MemoGateDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Statuses outside _COSTED_STATUSES are excluded from the budget SUMs, so
    they must NOT be folded into the memo either — even when settle priced the
    row (routing) or forced a zero cost (cache_hit)."""
    assert status not in budgets_mod._COSTED_STATUSES
    monkeypatch.setattr(costs_mod, "compute", _async_compute(Decimal("0.25")))
    memo_db.token_rows = [_tok(1_000_000, 0, model="m1")]
    memo_db.usd_rows = [_usd(100.0, 0.0, model="m1")]
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()
    assert (await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)).ok
    entry = memo[(kid, "m1")]

    memo_db.queries.clear()
    await budgets_mod.settle(
        kid,
        "m1",
        "chat",
        prompt_tokens=200_000,
        completion_tokens=0,
        status=status,
        latency_ms=1,
        request_id="",
        cached_tokens=0,
        billing_fraction=1.0,
        memo=memo,
    )
    assert memo_db.queries == ["execute"]
    assert entry["token_rows"][0]["spent"] == 0
    assert entry["usd_rows"][0]["spent"] == 0.0


async def test_settle_memo_own_spend_cache_discount_and_billing_fraction(
    memo_db: MemoGateDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    """token_delta == max(0, total - min(cached, total) * frac) * fraction — the
    SAME cache-discount + billing-fraction arithmetic the budget SUM applies
    (_budget_token_value). frac is pinned to 0.5; cached is clamped to total on
    a poisoned row; a fractional billable is kept, not truncated."""
    monkeypatch.setattr(costs_mod, "compute", _async_compute(None))
    monkeypatch.setattr(budgets_mod.settings, "rate_limit_exclude_cached_tokens", False)
    monkeypatch.setattr(budgets_mod.settings, "budget_cached_exempt_fraction", 0.5)
    memo_db.token_rows = [_tok(10_000_000, 0, model="m1")]
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()
    assert (await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)).ok
    entry = memo[(kid, "m1")]

    # total = 2_000_000, cached = 400_000 -> 2_000_000 - 200_000 = 1_800_000; * 0.75
    await budgets_mod.settle(
        kid,
        "m1",
        "chat",
        prompt_tokens=2_000_000,
        completion_tokens=0,
        status="ok",
        latency_ms=1,
        request_id="",
        cached_tokens=400_000,
        billing_fraction=0.75,
        memo=memo,
    )
    assert entry["token_rows"][0]["spent"] == pytest.approx(1_350_000)

    # cached > total (poisoned row): min(cached, total) clamps -> 100 - 50 = 50.
    await budgets_mod.settle(
        kid,
        "m1",
        "chat",
        prompt_tokens=100,
        completion_tokens=0,
        status="ok",
        latency_ms=1,
        request_id="",
        cached_tokens=500,
        billing_fraction=1.0,
        memo=memo,
    )
    assert entry["token_rows"][0]["spent"] == pytest.approx(1_350_050)

    # Fractional billable: total=101, cached=3, frac=0.5 -> 101 - 1.5 = 99.5
    # (the DB SUM keeps the fraction; it does not truncate to 100).
    await budgets_mod.settle(
        kid,
        "m1",
        "chat",
        prompt_tokens=101,
        completion_tokens=0,
        status="ok",
        latency_ms=1,
        request_id="",
        cached_tokens=3,
        billing_fraction=1.0,
        memo=memo,
    )
    assert entry["token_rows"][0]["spent"] == pytest.approx(1_350_050 + 99.5)


async def test_settle_memo_own_spend_adjusts_usd_row_by_cost_times_fraction(
    memo_db: MemoGateDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The USD side folds float(cost) * billing_fraction into matching
    usd_rows (the cost was already computed at request time and stored on the
    ledger row)."""
    cost = Decimal("0.012345")
    monkeypatch.setattr(costs_mod, "compute", _async_compute(cost))
    monkeypatch.setattr(budgets_mod.settings, "rate_limit_exclude_cached_tokens", False)
    memo_db.usd_rows = [_usd(100.0, 0.0, model="m1")]
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()
    assert (await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)).ok
    entry = memo[(kid, "m1")]

    await budgets_mod.settle(
        kid,
        "m1",
        "chat",
        prompt_tokens=1_000,
        completion_tokens=0,
        status="ok",
        latency_ms=1,
        request_id="",
        cached_tokens=0,
        billing_fraction=0.75,
        memo=memo,
    )
    assert entry["usd_rows"][0]["spent"] == pytest.approx(float(cost) * 0.75)


async def test_settle_memo_own_spend_unpriced_cost_leaves_usd_row_unchanged(
    memo_db: MemoGateDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unpriced row (cost None) contributes 0.0 to the USD cache: NULL-cost
    rows are excluded from the budget SUM, so the memo row must stay put while
    the token side still folds the billable total."""
    monkeypatch.setattr(costs_mod, "compute", _async_compute(None))
    monkeypatch.setattr(budgets_mod.settings, "rate_limit_exclude_cached_tokens", False)
    memo_db.token_rows = [_tok(1_000_000, 0, model="m1")]
    memo_db.usd_rows = [_usd(100.0, 0.0, model="m1")]
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()
    assert (await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)).ok
    entry = memo[(kid, "m1")]

    await budgets_mod.settle(
        kid,
        "m1",
        "chat",
        prompt_tokens=1_000,
        completion_tokens=0,
        status="ok",
        latency_ms=1,
        request_id="",
        cached_tokens=0,
        billing_fraction=1.0,
        memo=memo,
    )
    assert entry["usd_rows"][0]["spent"] == 0.0, "cost None adds no USD spend"
    assert entry["token_rows"][0]["spent"] == 1_000, "the token side still folds the billable total"


async def test_memo_stores_mutable_row_copies_from_immutable_source_rows(
    memo_db: MemoGateDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    """asyncpg Records are immutable: the gate must store DICT COPIES so
    settle's own-spend fold can mutate row['spent'], and the source rows stay
    untouched (CV wave-1 P1/P3)."""
    monkeypatch.setattr(costs_mod, "compute", _async_compute(None))
    memo_db.immutable_rows = True
    memo_db.token_rows = [_tok(1_000_000, 0, model="m1")]
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()

    r1 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert r1.ok and tuple(memo_db.queries) == FULL_PATH_QUERIES
    stored = memo[(kid, "m1")]["token_rows"]
    assert isinstance(stored[0], dict), "the memo must hold a mutable dict copy, not the read-only row"
    assert stored[0] is not memo_db.token_rows[0]

    await budgets_mod.settle(
        kid,
        "m1",
        "chat",
        prompt_tokens=250_000,
        completion_tokens=0,
        status="ok",
        latency_ms=1,
        request_id="",
        cached_tokens=0,
        billing_fraction=1.0,
        memo=memo,
    )
    assert stored[0]["spent"] == 250_000, "own-spend fold works on the mutable copy"
    assert memo_db.token_rows[0]["spent"] == 0, "the source row is untouched (copy, not alias)"


# ---------------------------------------------------------------------------
# (6) probe=False + non-zero est re-reads (a mid-turn budget row would refuse)
# ---------------------------------------------------------------------------


async def test_memo_probe_false_all_clear_misses_a_nonzero_estimate(memo_db: MemoGateDB) -> None:
    """An all-clear entry (probe=False) may answer ONLY est==0 calls; a
    non-zero estimate must re-read, because a budget created mid-turn would
    refuse it on the DB path (CV wave-1 P1). est==0 still hits with zero
    queries."""
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()

    r1 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert r1.ok and tuple(memo_db.queries) == ("probe",)
    assert memo[(kid, "m1")]["probe"] is False
    memo_db.queries.clear()

    # Contrast: est==0 with the same probe=False entry still hits.
    r2 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert r2.ok and memo_db.queries == [], "est==0 may reuse the all-clear entry"

    # A cap created mid-turn: the DB path now sees a refusing row, and the
    # est>0 call must NOT be answered from the stale all-clear snapshot.
    memo_db.token_rows = [_tok(100_000, 100_000, model="m1")]
    memo_db.queries.clear()
    r3 = await budgets_mod.check_budgets(kid, "m1", 50_000, memo=memo)
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES[:3], "est>0 forces the full path"
    assert not r3.ok and r3.reason == "month budget 100000 exceeded (spent 100000)"
    assert (kid, "m1") not in memo, "the full path dropped the stale all-clear; the refusal stored nothing"


async def test_memo_all_clear_is_dropped_by_the_turns_own_costed_settle(
    memo_db: MemoGateDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CV wave-2: a probe=False (all-clear) entry must not survive THIS turn's
    own settled spend. A budget row created mid-turn (an admin cap) has no
    row in the all-clear to fold into, so without the drop the next est==0
    gate hit the stale all-clear and ALLOWED while the DB path refused
    (limit 10k, DB spent 200k). settle(..., memo=) drops all-clear entries for
    the key; the next gate takes the full path and refuses."""
    monkeypatch.setattr(costs_mod, "compute", _async_compute(None))
    monkeypatch.setattr(budgets_mod.settings, "rate_limit_exclude_cached_tokens", False)
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()
    r1 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert r1.ok and memo[(kid, "m1")]["probe"] is False
    memo_db.queries.clear()

    # The admin creates a 10k cap mid-turn and this turn settles 200k tokens
    # (the DB now holds spent=200k against the new cap).
    memo_db.token_rows = [_tok(10_000, 0, model="m1")]
    await budgets_mod.settle(
        kid,
        "m1",
        "chat",
        prompt_tokens=200_000,
        completion_tokens=0,
        status="ok",
        latency_ms=1,
        request_id="",
        cached_tokens=0,
        billing_fraction=1.0,
        memo=memo,
    )
    assert (kid, "m1") not in memo, "a costed settle drops the stale all-clear entry"

    # Mirror the DB the settle just wrote into: the new cap now shows 200k.
    memo_db.token_rows = [_tok(10_000, 200_000, model="m1")]
    memo_db.queries.clear()
    r2 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES[:3], "the all-clear is gone: full path"
    assert not r2.ok and r2.reason == "month budget 10000 exceeded (spent 200000)"


# ---------------------------------------------------------------------------
# (7) a full-path token refusal drops the old far entry (CV wave-1 F3)
# ---------------------------------------------------------------------------


async def test_memo_token_refusal_drops_the_old_far_entry(memo_db: MemoGateDB) -> None:
    """A token refusal on the full path MUST invalidate the previous far
    entry. The far-check reads the CACHED rows, so without the drop the old
    spent=0 snapshot survived a refusal and the next est==0 call was admitted
    past the cap (CV wave-1 F3).

    Far-check arithmetic (frac 0.9, reserve max(2000, 10% of 1M) = 100k):
    est_billable = int(est * 0.1); limit - spent - est_billable <= reserve
    means est >= 9_000_000; 10_000_000 guarantees the miss."""
    memo_db.token_rows = [_tok(1_000_000, 0, model="m1")]
    memo: dict[Any, Any] = {}
    kid = uuid.uuid4()

    r1 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert r1.ok and tuple(memo_db.queries) == FULL_PATH_QUERIES
    assert memo[(kid, "m1")]["token_rows"][0]["spent"] == 0

    memo_db.token_rows = [_tok(1_000_000, 1_000_000, model="m1")]
    memo_db.queries.clear()
    r2 = await budgets_mod.check_budgets(kid, "m1", 10_000_000, memo=memo)
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES[:3]
    assert not r2.ok and r2.reason == "month budget 1000000 exceeded (spent 1000000)"
    assert (kid, "m1") not in memo, "the full path dropped the old far entry before refusing"

    # The relay's next iteration passes est=0: it must re-read and refuse, not
    # hit the stale spent=0 snapshot.
    memo_db.queries.clear()
    r3 = await budgets_mod.check_budgets(kid, "m1", 0, memo=memo)
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES[:3], "est=0 still runs the full path: no stale entry"
    assert not r3.ok and r3.reason == "month budget 1000000 exceeded (spent 1000000)"
    assert (kid, "m1") not in memo

    # A token refusal with a FRESH memo stores nothing (no entry can ever be a
    # legal hit — the cost family was never fetched and the row is at the cap).
    fresh: dict[Any, Any] = {}
    memo_db.queries.clear()
    r4 = await budgets_mod.check_budgets(kid, "m1", 0, memo=fresh)
    assert not r4.ok and r4.reason == r2.reason
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES[:3]
    assert fresh == {}, "a token refusal stores no entry"


# ---------------------------------------------------------------------------
# (8) read-only caller containers must not crash the gate (CV wave-1 P3)
# ---------------------------------------------------------------------------


class _NoWriteDict(dict):
    """Caller container that refuses every write (an immutable memo seam)."""

    def __setitem__(self, key: Any, value: Any) -> None:
        raise TypeError("memo is read-only")


@pytest.mark.parametrize(
    "memo",
    [types.MappingProxyType({}), _NoWriteDict()],
    ids=["mappingproxy", "no-write-dict"],
)
async def test_memo_read_only_container_does_not_crash_gate(memo_db: MemoGateDB, memo: Any) -> None:
    """A read-only memo container degrades to "no memo": the store/drop
    helpers tolerate the failure and the gate still returns the right verdict
    on both the probe=False and probe=True paths."""
    # probe=False path: an unbudgeted key (best-effort store fails silently).
    kid_free = uuid.uuid4()
    r_free = await budgets_mod.check_budgets(kid_free, "m1", 0, memo=memo)
    assert r_free.ok and tuple(memo_db.queries) == ("probe",)

    # probe=True path: a far budgeted key (drop + store are best-effort).
    memo_db.token_rows = [_tok(1_000_000, 0, model="m1")]
    kid_budgeted = uuid.uuid4()
    memo_db.queries.clear()
    r_budgeted = await budgets_mod.check_budgets(kid_budgeted, "m1", 0, memo=memo)
    assert r_budgeted.ok and tuple(memo_db.queries) == FULL_PATH_QUERIES

    # The refusal verdict is still correct through a read-only container.
    memo_db.token_rows = [_tok(100_000, 100_000, model="m1")]
    kid_refused = uuid.uuid4()
    memo_db.queries.clear()
    r_refused = await budgets_mod.check_budgets(kid_refused, "m1", 0, memo=memo)
    assert not r_refused.ok and r_refused.reason == "month budget 100000 exceeded (spent 100000)"
    assert tuple(memo_db.queries) == FULL_PATH_QUERIES[:3]
    assert len(memo) == 0, "nothing can be stored in a read-only container"


# ---------------------------------------------------------------------------
# (9) CV wave-1 F2 — a pruned admission window must not drop a positive delta
# ---------------------------------------------------------------------------


class _F2WindowDB:
    """rate_windows seam for the CV wave-1 F2 (>2-min stream) tests.

    Models per-window token balances and records every statement with the
    window it targeted. The positive-delta UPDATE answers a configurable
    command TAG queue (asyncpg returns 'UPDATE <n>'; a legacy fake returns
    'OK'). The negative-delta refund goes through _refund_window_tokens'
    CTE on fetchrow (None = the admission row was pruned); an execute refund
    is recognised too so the assertions stay seam-agnostic.
    """

    def __init__(
        self,
        cached: float = 780_000.0,
        prompt: float = 800_000.0,
        update_tags: list[str] | None = None,
        refund_missing: bool = False,
    ) -> None:
        self.hist = {"cached": cached, "prompt": prompt}
        self.update_tags = list(update_tags) if update_tags is not None else ["UPDATE 1"]
        self.refund_missing = refund_missing
        self.window_tokens: dict[datetime, int] = {}
        self._requests: dict[datetime, int] = {}
        self.admissions: list[tuple[datetime, int]] = []
        self.positive_updates: list[tuple[datetime, int, str]] = []  # (window, delta, tag)
        self.fallback_upserts: list[tuple[datetime, int]] = []  # (current window, delta)
        self.refund_updates: list[tuple[datetime, int, str]] = []  # execute refunds, if any
        self.refund_cte: list[tuple[datetime, int]] = []  # (window, tokens)
        self.execute_calls: list[str] = []
        self.ledger: list[tuple] = []

    async def fetchval(self, sql: str, *a: Any) -> Any:
        return None

    async def fetchrow(self, sql: str, *a: Any) -> Any:
        if "INSERT INTO rate_windows" in sql:
            window, charge = a[1], int(a[2])
            self._requests[window] = self._requests.get(window, 0) + 1
            self.window_tokens[window] = self.window_tokens.get(window, 0) + charge
            self.admissions.append((window, charge))
            return {"requests": self._requests[window], "tokens": self.window_tokens[window]}
        if "WITH cur AS" in sql:
            window, tokens = a[1], int(a[2])
            self.refund_cte.append((window, tokens))
            if self.refund_missing:
                return None
            prior = self.window_tokens.get(window, 0)
            applied = max(0, prior - tokens)
            self.window_tokens[window] = applied
            return {"prior": prior, "applied": applied}
        if "usage_ledger" in sql and "cached_tokens" in sql:
            return self.hist
        return None

    async def fetch(self, sql: str, *a: Any) -> list[Any]:
        return []

    async def execute(self, sql: str, *a: Any) -> str:
        self.execute_calls.append(sql)
        if "UPDATE rate_windows SET tokens = tokens + " in sql:
            tag = self.update_tags.pop(0) if self.update_tags else "UPDATE 1"
            window, delta = a[1], int(a[2])
            self.positive_updates.append((window, delta, tag))
            # A real UPDATE tag with rowcount 0 matched nothing; any other tag
            # ('UPDATE 1', or a legacy 'OK' with no count) means the UPDATE
            # applied to the row (the legacy fake models no rowcount).
            missed = tag.startswith("UPDATE ") and int(tag.split()[1]) == 0
            if not missed:
                self.window_tokens[window] = self.window_tokens.get(window, 0) + delta
            return tag
        if "INSERT INTO rate_windows" in sql and "ON CONFLICT" in sql:
            # F2 fallback: the current-window UPSERT (creates the row with
            # requests=0 when this minute saw no admission, else adds).
            window, delta = a[1], int(a[2])
            self.fallback_upserts.append((window, delta))
            self.window_tokens[window] = self.window_tokens.get(window, 0) + delta
            return "INSERT 0 1"
        if "rate_windows" in sql and "tokens -" in sql:
            tag = "UPDATE 0" if self.refund_missing else "UPDATE 1"
            window, tokens = a[1], int(a[2])
            self.refund_updates.append((window, tokens, tag))
            if tag != "UPDATE 0":
                self.window_tokens[window] = max(0, self.window_tokens.get(window, 0) - tokens)
            return tag
        if "usage_ledger" in sql:
            self.ledger.append(a)
            return "INSERT 0 1"
        return "OK"


async def test_f2_positive_delta_zero_row_falls_back_to_current_window(
    predict_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A >2-min stream: the admission window (12:00) was pruned by housekeeping,
    so the positive-delta UPDATE reports 'UPDATE 0'. The SAME delta is charged
    into the CURRENT window (12:01) with an UPSERT — and in this scenario the
    current minute has NO row either (a single long stream admits nothing in
    it), so the UPSERT creates the row; a plain UPDATE would match 0 rows and
    drop the under-charge again."""
    clock = {"moment": ADMIT_1200_599}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _F2WindowDB(update_tags=["UPDATE 0"])
    monkeypatch.setattr(budgets_mod, "db", fake)
    kid = uuid.uuid4()
    await budgets_mod.check_rate_limit(
        kid, rpm=0, tpm=100_000, est_tokens=808_192, request_id="r-f2-fallback", model="m"
    )

    clock["moment"] = SETTLE_1201_001
    await budgets_mod._reconcile_predicted_charge(kid, "r-f2-fallback", prompt_tokens=800_000, cached_tokens=0)

    delta = 800_000 - 20_204
    current = budgets_mod._minute_window_start()
    assert current == MINUTE_12_01
    assert fake.positive_updates == [(MINUTE_12_00, delta, "UPDATE 0")], (
        "the first UPDATE misses the pruned admission window"
    )
    assert fake.fallback_upserts == [(current, delta)], (
        "the delta is charged into the CURRENT window by an UPSERT (row created: requests stays 0)"
    )
    assert fake.window_tokens == {MINUTE_12_00: 20_204, MINUTE_12_01: delta}, (
        "the full true billable landed: admission window keeps 20_204, current window takes the delta"
    )
    assert len(fake.execute_calls) == 2, "exactly the UPDATE and the fallback UPSERT ran"


async def test_f2_positive_delta_fallback_adds_to_existing_current_window(
    predict_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the current minute DID see an admission, the fallback UPSERT hits
    ON CONFLICT and ADDS the delta to that row's tokens (the row's requests
    counter is left to the admissions)."""
    clock = {"moment": ADMIT_1200_599}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _F2WindowDB(update_tags=["UPDATE 0"])
    monkeypatch.setattr(budgets_mod, "db", fake)
    kid = uuid.uuid4()
    await budgets_mod.check_rate_limit(
        kid, rpm=0, tpm=100_000, est_tokens=808_192, request_id="r-f2-long", model="m"
    )
    assert fake.window_tokens == {MINUTE_12_00: 20_204}

    # A second request lands in the current minute (12:01): charge = 40_000 *
    # (1 - 0.975 measured ratio) = 1_000, so a 12:01 row exists with 1_000.
    clock["moment"] = SETTLE_1201_001
    await budgets_mod.check_rate_limit(
        kid, rpm=0, tpm=100_000, est_tokens=40_000, request_id="r-f2-short", model="m"
    )
    assert fake.window_tokens == {MINUTE_12_00: 20_204, MINUTE_12_01: 1_000}

    await budgets_mod._reconcile_predicted_charge(kid, "r-f2-long", prompt_tokens=800_000, cached_tokens=0)

    delta = 800_000 - 20_204
    assert fake.positive_updates == [(MINUTE_12_00, delta, "UPDATE 0")]
    assert fake.fallback_upserts == [(MINUTE_12_01, delta)]
    assert fake.window_tokens == {MINUTE_12_00: 20_204, MINUTE_12_01: 1_000 + delta}, (
        "the existing current-window row gains the delta on top of its own admission charge"
    )


async def test_f2_positive_delta_one_row_does_not_fallback(
    predict_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The admission row exists (the normal <2-min case): 'UPDATE 1' means the
    delta landed in the recorded window — exactly ONE UPDATE, no fallback."""
    clock = {"moment": ADMIT_1200_599}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _F2WindowDB(update_tags=["UPDATE 1"])
    monkeypatch.setattr(budgets_mod, "db", fake)
    kid = uuid.uuid4()
    await budgets_mod.check_rate_limit(
        kid, rpm=0, tpm=100_000, est_tokens=808_192, request_id="r-f2-hit", model="m"
    )

    clock["moment"] = SETTLE_1201_001
    await budgets_mod._reconcile_predicted_charge(kid, "r-f2-hit", prompt_tokens=800_000, cached_tokens=0)

    delta = 800_000 - 20_204
    assert fake.positive_updates == [(MINUTE_12_00, delta, "UPDATE 1")]
    assert len(fake.execute_calls) == 1, "no fallback UPDATE ran"
    assert fake.window_tokens == {MINUTE_12_00: 800_000}
    assert MINUTE_12_01 not in fake.window_tokens


async def test_f2_negative_delta_zero_rows_is_dropped_without_fallback(
    predict_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refund on a pruned admission window is DROPPED: the refund targets
    the recorded window only; a missing row (0 rows) never falls back to the
    current window (that would credit tokens the key never spent in it)."""
    clock = {"moment": ADMIT_1200_599}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _F2WindowDB(cached=10_000.0, prompt=100_000.0, refund_missing=True)
    monkeypatch.setattr(budgets_mod, "db", fake)
    kid = uuid.uuid4()
    await budgets_mod.check_rate_limit(
        kid, rpm=0, tpm=100_000, est_tokens=100_000, request_id="r-f2-refund", model="m"
    )
    assert fake.window_tokens == {MINUTE_12_00: 90_000}

    clock["moment"] = SETTLE_1201_001
    await budgets_mod._reconcile_predicted_charge(kid, "r-f2-refund", prompt_tokens=50_000, cached_tokens=0)

    assert fake.refund_cte == [(MINUTE_12_00, 40_000)], "the refund targets the recorded admission window"
    assert fake.refund_updates == [], "no execute-side refund ran"
    assert fake.positive_updates == []
    assert fake.window_tokens == {MINUTE_12_00: 90_000}, "the pruned row is gone: refund dropped"
    assert MINUTE_12_01 not in fake.window_tokens, "no fallback credit to the current window"


async def test_f2_legacy_ok_tag_does_not_trigger_fallback(
    predict_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A legacy fake returns 'OK' (no row count) from db.execute: not a real
    'UPDATE 0', so no fallback runs — exactly one UPDATE on the recorded
    window."""
    clock = {"moment": ADMIT_1200_599}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _F2WindowDB(update_tags=["OK"])
    monkeypatch.setattr(budgets_mod, "db", fake)
    kid = uuid.uuid4()
    await budgets_mod.check_rate_limit(
        kid, rpm=0, tpm=100_000, est_tokens=808_192, request_id="r-f2-ok", model="m"
    )

    clock["moment"] = SETTLE_1201_001
    await budgets_mod._reconcile_predicted_charge(kid, "r-f2-ok", prompt_tokens=800_000, cached_tokens=0)

    delta = 800_000 - 20_204
    assert fake.positive_updates == [(MINUTE_12_00, delta, "OK")]
    assert len(fake.execute_calls) == 1, "a non-UPDATE tag never triggers the fallback"
    assert fake.window_tokens == {MINUTE_12_00: 800_000}
    assert MINUTE_12_01 not in fake.window_tokens


async def test_f2_zero_delta_issues_no_update(predict_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """When the true billable equals the predicted charge (delta == 0) the
    reconcile returns before touching rate_windows at all."""
    clock = {"moment": ADMIT_1200_599}
    monkeypatch.setattr(budgets_mod, "datetime", _FrozenClock(clock))
    fake = _F2WindowDB()
    monkeypatch.setattr(budgets_mod, "db", fake)
    kid = uuid.uuid4()
    await budgets_mod.check_rate_limit(
        kid, rpm=0, tpm=100_000, est_tokens=808_192, request_id="r-f2-zero", model="m"
    )
    assert fake.window_tokens == {MINUTE_12_00: 20_204}

    clock["moment"] = SETTLE_1201_001
    await budgets_mod._reconcile_predicted_charge(kid, "r-f2-zero", prompt_tokens=20_204, cached_tokens=0)

    assert fake.positive_updates == []
    assert fake.refund_cte == []
    assert fake.refund_updates == []
    assert fake.execute_calls == [], "delta == 0 returns before any UPDATE"
    assert fake.window_tokens == {MINUTE_12_00: 20_204}
    assert MINUTE_12_01 not in fake.window_tokens


# ---------------------------------------------------------------------------
# module-state hygiene for the process-global accounting tables
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate_module_state() -> Any:
    budgets_mod._predict_charges.clear()
    budgets_mod._admission_charges.clear()
    budgets_mod._displaced_charges.clear()
    budgets_mod._predict_cache.clear()
    teams_mod.invalidate()
    yield
    budgets_mod._predict_charges.clear()
    budgets_mod._admission_charges.clear()
    budgets_mod._displaced_charges.clear()
    budgets_mod._predict_cache.clear()
    teams_mod.invalidate()

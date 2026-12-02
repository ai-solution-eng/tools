"""GET /admin/usage/timeseries: the per-user chart's axis, query and assembly.

Both contracts pinned here fail SILENTLY in production, which is why they are
tested at this level:

1. THE AXIS must agree with PostgreSQL's date_trunc. A week axis that floors
   to Sunday (or an hour axis that does not truncate at all) shifts every
   point one slot off the row it came from, and the chart still renders — it
   just draws the wrong day. The week axis may legitimately START BEFORE
   `since`: that bucket is partially covered.
2. THE WIRE TYPES. SUM() over bigint is numeric, asyncpg decodes numeric as
   Decimal and the JSON layer stringifies it — the console received
   "4427047307" and could not do arithmetic on it. ::bigint is the fix; the
   tests pin the cast in the SQL AND plain JSON numbers on the wire.

Plus the window contract shared with /usage/summary (same 400s, both bounds),
the deliberate status exclusions ('routing' is the gateway's own decision
turn, 'cache_hit' never reached an upstream), and the user-not-key grouping.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from pcai_llm.api import routes_admin as ra
from pcai_llm.config import settings

ADMIN_H = {"Authorization": "Bearer admin-secret"}


def _dt(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _naive(text: str) -> datetime:
    """A tz-NAIVE datetime — exactly what asyncpg hands back for
    date_trunc('day', ts AT TIME ZONE 'UTC'): a `timestamp` column carries no
    offset, and a fake that returned aware datetimes would hide the
    attach-UTC bug the chart would show as an all-zero line."""
    return datetime.fromisoformat(text).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# _bucket_axis: alignment, inclusivity, the week-is-Monday rule, the guard
# ---------------------------------------------------------------------------


def test_hour_axis_truncates_down_and_includes_the_end() -> None:
    axis = ra._bucket_axis(_dt("2026-11-01T05:37:12+00:00"), _dt("2026-11-01T08:00:00+00:00"), "hour")
    # truncated DOWN (:37 -> :00), not rounded to the nearest boundary
    assert axis[0] == _dt("2026-11-01T05:00:00+00:00")
    # inclusive: `until` IS a bucket, so its point exists
    assert axis[-1] == _dt("2026-11-01T08:00:00+00:00")
    assert len(axis) == 4
    assert all(b - a == timedelta(hours=1) for a, b in pairwise(axis))


def test_hour_axis_ends_at_the_bucket_containing_until() -> None:
    # 08:00:01 is INSIDE the 08:00 bucket, so the axis still ends at 08:00:
    # a bucket appears when it covers any part of the window, never before.
    axis = ra._bucket_axis(_dt("2026-11-01T05:00:00+00:00"), _dt("2026-11-01T08:00:01+00:00"), "hour")
    assert axis[-1] == _dt("2026-11-01T08:00:00+00:00")
    assert len(axis) == 4


def test_day_axis_starts_at_midnight() -> None:
    axis = ra._bucket_axis(_dt("2026-11-01T13:45:00+00:00"), _dt("2026-11-03T00:00:00+00:00"), "day")
    assert axis == [
        _dt("2026-11-01T00:00:00+00:00"),
        _dt("2026-11-02T00:00:00+00:00"),
        _dt("2026-11-03T00:00:00+00:00"),
    ]


def test_week_axis_starts_on_the_monday_at_or_before_since() -> None:
    # 2026-11-05 is a Thursday. PostgreSQL's date_trunc('week') is ISO, so it
    # returns Monday 2026-11-02 — the axis MUST return that same instant or
    # every weekly point lands a day off its row.
    since = _dt("2026-11-05T10:00:00+00:00")
    axis = ra._bucket_axis(since, _dt("2026-11-17T00:00:00+00:00"), "week")
    assert axis[0] == _dt("2026-11-02T00:00:00+00:00")
    assert axis[0].weekday() == 0
    # the axis MAY precede the window: that week is PARTIALLY covered, and
    # the tokens in it are real
    assert axis[0] < since
    assert since - axis[0] < timedelta(days=7)
    assert axis == [
        _dt("2026-11-02T00:00:00+00:00"),
        _dt("2026-11-09T00:00:00+00:00"),
        _dt("2026-11-16T00:00:00+00:00"),
    ]


def test_axis_is_utc_normalised_and_gap_free() -> None:
    # 02:30+02:00 IS 00:30Z: the offset must be CONVERTED, not reinterpreted,
    # or a caller in another zone gets a silently shifted chart.
    axis = ra._bucket_axis(_dt("2026-11-01T02:30:00+02:00"), _dt("2026-11-01T04:00:00+00:00"), "hour")
    assert axis[0] == _dt("2026-11-01T00:00:00+00:00")
    assert all(ts.utcoffset() == timedelta(0) for ts in axis)
    assert all(b - a == timedelta(hours=1) for a, b in pairwise(axis))


def test_hour_axis_over_a_year_is_a_400_that_names_the_fix() -> None:
    # 8784 points: 'auto' never asks for this, an explicit bucket= can.
    with pytest.raises(HTTPException) as exc:
        ra._bucket_axis(_dt("2026-01-01T00:00:00+00:00"), _dt("2027-01-01T00:00:00+00:00"), "hour")
    assert exc.value.status_code == 400
    assert "coarser bucket" in str(exc.value.detail)
    assert str(ra._TS_MAX_POINTS) in str(exc.value.detail)


def test_axis_guard_boundary_is_exactly_the_cap() -> None:
    start = _dt("2026-01-01T00:00:00+00:00")
    assert len(ra._bucket_axis(start, start + timedelta(hours=ra._TS_MAX_POINTS - 1), "hour")) == ra._TS_MAX_POINTS
    with pytest.raises(HTTPException) as exc:
        ra._bucket_axis(start, start + timedelta(hours=ra._TS_MAX_POINTS), "hour")
    assert exc.value.status_code == 400


# ---------------------------------------------------------------------------
# the endpoint: fake db, wire shape, assembly
# ---------------------------------------------------------------------------


class FakeDB:
    """Captures (sql, args) and replays canned ledger rows.

    The rows are NAIVE datetimes on purpose: that is what asyncpg hands back
    for date_trunc('day', ts AT TIME ZONE 'UTC') (a timestamp column), and a
    fake that returned aware datetimes would hide the attach-UTC bug the
    chart would show as an all-zero line.
    """

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self.calls.append((sql, args))
        return self.rows

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        return {}

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        return None


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "admin_api_keys", "admin-secret")
    fake = FakeDB()
    monkeypatch.setattr(ra, "db", fake)
    app = FastAPI()
    app.include_router(ra.router)
    return TestClient(app, raise_server_exceptions=False), fake


WINDOW = {"since": "2026-11-01T00:00:00+00:00", "until": "2026-11-04T00:00:00+00:00"}


def test_the_query_carries_both_exclusions_and_the_cache_free_expression(client) -> None:
    tc, fake = client
    r = tc.get("/admin/usage/timeseries", params=WINDOW, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    assert len(fake.calls) == 1
    sql, args = fake.calls[0]
    # the two exclusions live in SQL, not in Python post-filtering:
    # 'routing' is the gateway's own decision turn, 'cache_hit' never
    # reached an upstream at all
    assert "NOT IN ('routing', 'cache_hit')" in sql
    # cache-free input: upstream-reported cached tokens are subtracted, and a
    # buggy upstream cannot push the line below the axis
    assert "GREATEST(l.prompt_tokens - l.cached_tokens, 0)" in sql
    # ::bigint is what keeps SUM(numeric) off the wire as a JSON string
    assert sql.count("::bigint") == 2
    assert "AS input_uncached" in sql and "AS output" in sql
    # grouped by USER (rotation-proof), never by key id
    assert "k.user_id" in sql and "k.id = l.key_id" in sql
    # one bucket + THREE identity columns: every dimension projects all three
    # (unused ones as typed NULLs) so the positional GROUP BY never changes
    assert "GROUP BY 1, 2, 3, 4" in sql
    assert "date_trunc($3" in sql
    # args = (since, until, effective bucket) in that order
    assert args == (datetime.fromisoformat(WINDOW["since"]), datetime.fromisoformat(WINDOW["until"]), "day")


@pytest.mark.parametrize(
    ("span", "expected"),
    [
        (timedelta(hours=6), "hour"),
        (timedelta(hours=48), "hour"),  # the boundary belongs to hour
        (timedelta(hours=49), "day"),
        (timedelta(days=120), "day"),  # ... and this one to day
        (timedelta(days=121), "week"),
    ],
)
def test_auto_picks_the_finest_readable_bucket(client, span: timedelta, expected: str) -> None:
    tc, fake = client
    since = datetime(2026, 1, 1, tzinfo=UTC)
    r = tc.get(
        "/admin/usage/timeseries",
        params={"since": since.isoformat(), "until": (since + span).isoformat()},
        headers=ADMIN_H,
    )
    assert r.status_code == 200, r.text
    assert r.json()["bucket"] == expected
    assert fake.calls[0][1][2] == expected  # the SAME name reaches date_trunc


def test_a_single_mid_window_row_zero_fills_both_ends(client) -> None:
    tc, fake = client
    fake.rows = [
        {
            "bucket": _naive("2026-11-02T00:00:00"),
            "user_id": uuid.UUID(int=1),
            "user_name": "andrew",
            "input_uncached": 12,
            "output": 3,
        }
    ]
    r = tc.get("/admin/usage/timeseries", params=WINDOW, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["t"] == [
        "2026-11-01T00:00:00Z",
        "2026-11-02T00:00:00Z",
        "2026-11-03T00:00:00Z",
        "2026-11-04T00:00:00Z",
    ]
    (series,) = body["series"]
    # gap-free x axis: one slot per point, zero where nothing happened
    assert series["input_uncached"] == [0, 12, 0, 0]
    assert series["output"] == [0, 3, 0, 0]
    assert series["total_input_uncached"] == 12
    assert series["total_output"] == 3
    assert series["user_id"] == str(uuid.UUID(int=1))
    assert series["user_name"] == "andrew"
    assert body["users_total"] == body["users_shown"] == 1 and body["truncated"] == 0


def test_a_key_with_no_user_reports_an_empty_user_id(client) -> None:
    tc, fake = client
    fake.rows = [
        {
            "bucket": _naive("2026-11-02T00:00:00"),
            "user_id": None,
            "user_name": "(no user)",
            "input_uncached": 5,
            "output": 1,
        }
    ]
    r = tc.get("/admin/usage/timeseries", params=WINDOW, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    (series,) = r.json()["series"]
    # empty string — never the string "None", which a console would render as a user
    assert series["user_id"] == ""
    assert series["user_name"] == "(no user)"


def test_an_off_axis_bucket_is_folded_into_the_nearest_slot(client) -> None:
    tc, fake = client
    # 06:30 is not an axis point (the axis is hourly): a programming error,
    # but dropping its tokens would under-count the line, so it folds to 06:00.
    fake.rows = [
        {
            "bucket": _naive("2026-11-01T06:30:00"),
            "user_id": uuid.UUID(int=3),
            "user_name": "a",
            "input_uncached": 7,
            "output": 2,
        }
    ]
    r = tc.get(
        "/admin/usage/timeseries",
        params={"since": "2026-11-01T05:00:00+00:00", "until": "2026-11-01T08:00:00+00:00"},
        headers=ADMIN_H,
    )
    assert r.status_code == 200, r.text
    (series,) = r.json()["series"]
    assert series["input_uncached"] == [0, 7, 0, 0]
    assert series["total_input_uncached"] == 7


def test_limit_truncates_by_traffic_and_reports_the_counts(client) -> None:
    tc, fake = client
    fake.rows = [
        {
            "bucket": _naive("2026-11-02T00:00:00"),
            "user_id": uuid.UUID(int=1),
            "user_name": "small",
            "input_uncached": 1,
            "output": 1,
        },
        {
            "bucket": _naive("2026-11-02T00:00:00"),
            "user_id": uuid.UUID(int=2),
            "user_name": "big",
            "input_uncached": 900,
            "output": 100,
        },
        {
            "bucket": _naive("2026-11-02T00:00:00"),
            "user_id": uuid.UUID(int=3),
            "user_name": "middle",
            "input_uncached": 50,
            "output": 0,
        },
    ]
    r = tc.get("/admin/usage/timeseries", params={**WINDOW, "limit": 2}, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [s["user_name"] for s in body["series"]] == ["big", "middle"]  # traffic desc
    assert body["users_total"] == 3
    assert body["users_shown"] == 2
    assert body["truncated"] == 1


def test_limit_is_clamped_to_at_least_one(client) -> None:
    tc, fake = client
    fake.rows = [
        {
            "bucket": _naive("2026-11-02T00:00:00"),
            "user_id": uuid.UUID(int=1),
            "user_name": "a",
            "input_uncached": 1,
            "output": 0,
        },
        {
            "bucket": _naive("2026-11-02T00:00:00"),
            "user_id": uuid.UUID(int=2),
            "user_name": "b",
            "input_uncached": 2,
            "output": 0,
        },
    ]
    r = tc.get("/admin/usage/timeseries", params={**WINDOW, "limit": 0}, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    assert r.json()["users_shown"] == 1


def test_sums_are_json_numbers_not_strings(client) -> None:
    """The ::bigint trap, pinned at the wire.

    A numeric SUM decodes as Decimal and the JSON layer writes it as a
    STRING — the console then renders a comma-less string and cannot do
    arithmetic on it.
    """
    tc, fake = client
    fake.rows = [
        {
            "bucket": _naive("2026-11-02T00:00:00"),
            "user_id": uuid.UUID(int=4),
            "user_name": "d",
            "input_uncached": Decimal(12),
            "output": Decimal(3),
        }
    ]
    r = tc.get("/admin/usage/timeseries", params=WINDOW, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    (series,) = r.json()["series"]
    assert series["input_uncached"] == [0, 12, 0, 0]
    assert all(isinstance(v, int) for v in series["input_uncached"] + series["output"])
    assert isinstance(series["total_input_uncached"], int)
    assert isinstance(series["total_output"], int)
    # the RAW body, not the decoded one: a stringified sum arrives as "12"
    # and r.json() would hand back str
    assert '"total_input_uncached":12' in r.text
    assert '"total_output":3' in r.text


def test_a_bad_bucket_is_a_400_naming_the_allowed_set(client) -> None:
    tc, fake = client
    r = tc.get("/admin/usage/timeseries", params={**WINDOW, "bucket": "minute"}, headers=ADMIN_H)
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "bucket must be one of" in detail
    for allowed in ("auto", "hour", "day", "week"):
        assert allowed in detail
    assert fake.calls == []  # refused before any query


def test_an_over_long_window_is_the_same_400_as_the_summary(client) -> None:
    tc, fake = client
    r = tc.get(
        "/admin/usage/timeseries",
        params={"since": "2025-01-01T00:00:00+00:00", "until": "2027-01-01T00:00:00+00:00"},
        headers=ADMIN_H,
    )
    assert r.status_code == 400, r.text
    assert "window too large" in r.json()["detail"]
    assert fake.calls == []


def test_explicit_hour_over_the_full_window_is_a_400_before_the_query(client) -> None:
    tc, fake = client
    r = tc.get(
        "/admin/usage/timeseries",
        params={"since": "2026-01-01T00:00:00+00:00", "until": "2027-01-01T00:00:00+00:00", "bucket": "hour"},
        headers=ADMIN_H,
    )
    assert r.status_code == 400, r.text
    assert "coarser bucket" in r.json()["detail"]
    assert fake.calls == []  # the guard is up front: the query never runs


def test_the_window_block_echoes_the_effective_bounds(client) -> None:
    tc, _fake = client
    r = tc.get("/admin/usage/timeseries", params=WINDOW, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["window"] == {"since": WINDOW["since"], "until": WINDOW["until"]}
    assert len(body["t"]) == 4  # Nov 1..4, one point per day
    assert body["series"] == [] and body["users_total"] == 0


# ---------------------------------------------------------------------------
# dimension=model — the same series, split by the ledger's model column
# ---------------------------------------------------------------------------


def test_dimension_model_swaps_the_identity_columns(client) -> None:
    """The breakdown is a projection swap, not a second query: the column the
    dimension does not use rides as a typed NULL so GROUP BY 1,2,3 stays right."""
    tc, fake = client
    r = tc.get("/admin/usage/timeseries", params={**WINDOW, "dimension": "model"}, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    sql, _args = fake.calls[0]
    assert "l.model AS model" in sql
    assert "NULL::uuid AS user_id" in sql

    # the DEFAULT dimension must not group by model: that would split one
    # person into one series per model they touched
    r2 = tc.get("/admin/usage/timeseries", params=WINDOW, headers=ADMIN_H)
    assert r2.status_code == 200
    default_sql = fake.calls[1][0]
    assert "k.user_id AS user_id" in default_sql
    assert "l.model AS model" not in default_sql
    assert r2.json()["dimension"] == "user"


def test_dimension_model_series_carry_model_and_label(client) -> None:
    tc, fake = client
    fake.rows = [
        {
            "bucket": _naive("2026-11-01T00:00:00"),
            "user_id": None,
            "user_name": None,
            "model": "Qwen/Qwen3.8-27B-FP8",
            "input_uncached": 100,
            "output": 10,
        },
        {
            "bucket": _naive("2026-11-02T00:00:00"),
            "user_id": None,
            "user_name": None,
            "model": "llama-8b",
            "input_uncached": 50,
            "output": 5,
        },
    ]
    r = tc.get("/admin/usage/timeseries", params={**WINDOW, "dimension": "model"}, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["dimension"] == "model"
    # traffic-desc, same ordering rule as the user dimension
    assert [s["label"] for s in body["series"]] == ["Qwen/Qwen3.8-27B-FP8", "llama-8b"]
    top = body["series"][0]
    assert top["model"] == "Qwen/Qwen3.8-27B-FP8"
    assert top["user_id"] == "" and top["user_name"] == ""
    assert top["input_uncached"] == [100, 0, 0, 0]
    assert top["total_input_uncached"] == 100


def test_the_user_dimension_also_carries_a_label(client) -> None:
    """`label` is the one field the chart reads whatever the dimension is; the
    user series keeps user_id/user_name so an older console still renders."""
    tc, fake = client
    fake.rows = [
        {
            "bucket": _naive("2026-11-01T00:00:00"),
            "user_id": uuid.UUID(int=1),
            "user_name": "andrew",
            "input_uncached": 1,
            "output": 1,
        }
    ]
    r = tc.get("/admin/usage/timeseries", params=WINDOW, headers=ADMIN_H)
    series = r.json()["series"][0]
    assert series["label"] == "andrew"
    assert series["user_name"] == "andrew"
    assert "model" not in series


def test_dimension_is_validated_before_the_query(client) -> None:
    tc, fake = client
    r = tc.get("/admin/usage/timeseries", params={**WINDOW, "dimension": "key"}, headers=ADMIN_H)
    assert r.status_code == 400, r.text
    assert "dimension must be one of" in r.json()["detail"]
    assert fake.calls == []  # a typo must not reach the database


# ---------------------------------------------------------------------------
# dimension=pair — the joint (user, model) view
# ---------------------------------------------------------------------------


def test_dimension_pair_projects_both_halves(client) -> None:
    tc, fake = client
    r = tc.get("/admin/usage/timeseries", params={**WINDOW, "dimension": "pair"}, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    sql, _args = fake.calls[0]
    # BOTH halves are real columns here — that is what makes the pair a pair
    assert "k.user_id AS user_id" in sql
    assert "COALESCE(u.name, '(no user)') AS user_name" in sql
    assert "l.model AS model" in sql
    assert "NULL::" not in sql, "the pair dimension uses no placeholder column"


def test_dimension_pair_keeps_one_series_per_combination(client) -> None:
    """Two models under ONE user must stay two lines: collapsing them is what
    the user dimension does, and 'andrew spent 100' would hide that 90 of it
    went to the expensive model."""
    tc, fake = client
    fake.rows = [
        {
            "bucket": _naive("2026-11-01T00:00:00"),
            "user_id": uuid.UUID(int=1),
            "user_name": "andrew",
            "model": "llama-8b",
            "input_uncached": 10,
            "output": 1,
        },
        {
            "bucket": _naive("2026-11-01T00:00:00"),
            "user_id": uuid.UUID(int=1),
            "user_name": "andrew",
            "model": "Qwen/Qwen3.8-27B-FP8",
            "input_uncached": 90,
            "output": 9,
        },
        {
            "bucket": _naive("2026-11-02T00:00:00"),
            "user_id": uuid.UUID(int=2),
            "user_name": "fran",
            "model": "llama-8b",
            "input_uncached": 5,
            "output": 1,
        },
    ]
    r = tc.get("/admin/usage/timeseries", params={**WINDOW, "dimension": "pair"}, headers=ADMIN_H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["dimension"] == "pair"
    # three combinations, traffic-desc — andrew's two models never merge
    assert [s["label"] for s in body["series"]] == [
        "andrew · Qwen/Qwen3.8-27B-FP8",
        "andrew · llama-8b",
        "fran · llama-8b",
    ]
    top = body["series"][0]
    assert top["user_name"] == "andrew"
    assert top["model"] == "Qwen/Qwen3.8-27B-FP8"
    assert top["input_uncached"] == [90, 0, 0, 0]
    # the same model under a different user is a DIFFERENT series
    assert body["series"][1]["model"] == body["series"][2]["model"] == "llama-8b"
    assert body["series"][1]["user_name"] != body["series"][2]["user_name"]

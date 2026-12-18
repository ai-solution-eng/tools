"""Admin-panel tool-definition pin management: GET /admin/tool-pins + POST /admin/tool-pins/clear.

Pins the operator contract:
  * GET merges durable tool_pins rows with the live in-process store (states
    synced / db_only / memory_only / diverged), degrades a DB fault to
    db_ok=false without hiding live pins, and never mutates;
  * check_live=1 reports match / changed / vanished / unavailable / unregistered
    for the currently served definitions (one dead server never fails the list);
  * POST clear deletes the durable row(s) on the gateway pool AND forgets the
    matching live pin(s), audits tool_pin.clear, validates like the CLI
    (all needs confirm, no mixed/half target), is idempotent for an absent pin,
    and leaves memory untouched when the durable delete fails.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pcai_llm.api import routes_admin, routes_mcp
from pcai_llm.config import settings
from pcai_llm.core import tool_pin, toolrelay

ADMIN_KEY = "admin-secret-0123456789abcdef0123456789ab"
APPROVED = "0123456789abcdef"
OTHER = "fedcba9876543210"
ROW_FIRST = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
ROW_LAST = datetime(2026, 12, 18, 13, 45, 0, tzinfo=UTC)


def _h() -> dict[str, str]:
    return {"Authorization": f"Bearer {ADMIN_KEY}"}


def _row(server: str, tool: str, fingerprint: str) -> dict[str, Any]:
    return {
        "server": server,
        "tool": tool,
        "fingerprint": fingerprint,
        "first_seen": ROW_FIRST,
        "last_seen": ROW_LAST,
    }


class PinDB:
    """The two seams the pin routes use: fetch rows and execute DELETEs."""

    def __init__(self) -> None:
        self.pin_rows: list[dict[str, Any]] = []
        self.fetch_error: Exception | None = None
        self.execute_error: Exception | None = None
        self.fetches: list[tuple[str, tuple[Any, ...]]] = []
        self.executes: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.fetches.append((sql, args))
        if self.fetch_error is not None:
            raise self.fetch_error
        return [dict(row) for row in self.pin_rows]

    async def execute(self, sql: str, *args: Any) -> str:
        self.executes.append((sql, args))
        if self.execute_error is not None:
            raise self.execute_error
        if "WHERE server = $1 AND tool = $2" in sql:
            before = len(self.pin_rows)
            self.pin_rows = [row for row in self.pin_rows if not (row["server"] == args[0] and row["tool"] == args[1])]
            return f"DELETE {before - len(self.pin_rows)}"
        if sql.strip() == "DELETE FROM tool_pins":
            removed = len(self.pin_rows)
            self.pin_rows = []
            return f"DELETE {removed}"
        return "OK"


@pytest.fixture
def admin(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setattr(settings, "admin_api_keys", ADMIN_KEY)
    monkeypatch.setattr(settings, "tool_pin_mode", "block")
    fake = PinDB()
    monkeypatch.setattr(routes_admin, "db", fake)
    store = tool_pin.PinStore()
    monkeypatch.setattr(toolrelay, "_PIN_STORE", store)
    audits: list[dict[str, Any]] = []

    async def _capture_audit(request: Any, **kwargs: Any) -> None:
        audits.append(kwargs)

    monkeypatch.setattr(routes_admin, "_audit", _capture_audit)
    app = FastAPI()
    app.include_router(routes_admin.router)
    tc = TestClient(app, raise_server_exceptions=False)
    return SimpleNamespace(tc=tc, db=fake, store=store, audits=audits)


# ---------------------------------------------------------------------------
# auth + discovery
# ---------------------------------------------------------------------------


def test_tool_pins_routes_are_admin_gated(admin: SimpleNamespace) -> None:
    assert admin.tc.get("/admin/tool-pins").status_code == 401
    assert admin.tc.post("/admin/tool-pins/clear", json={"server": "s", "tool": "t"}).status_code == 401


def test_admin_help_lists_the_tool_pin_routes(admin: SimpleNamespace) -> None:
    r = admin.tc.get("/admin/help", headers=_h())
    assert r.status_code == 200
    endpoints = r.json()["endpoints"]
    assert "GET    /admin/tool-pins" in endpoints
    assert "POST   /admin/tool-pins/clear" in endpoints


# ---------------------------------------------------------------------------
# GET /admin/tool-pins
# ---------------------------------------------------------------------------


def test_list_merges_durable_and_live_state(admin: SimpleNamespace) -> None:
    admin.db.pin_rows = [
        _row("a", "one", APPROVED),  # synced
        _row("b", "two", OTHER),  # db_only
        _row("d", "four", OTHER),  # diverged: DB is the approval, memory is stale
    ]
    admin.store.observe("a", "one", APPROVED)
    admin.store.observe("c", "three", OTHER)  # memory_only
    admin.store.observe("d", "four", APPROVED)

    r = admin.tc.get("/admin/tool-pins", headers=_h())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mode"] == "block"
    assert body["count"] == 4
    assert body["db_ok"] is True and body["db_error"] is None
    pins = {(p["server"], p["tool"]): p for p in body["pins"]}
    assert sorted(pins) == [("a", "one"), ("b", "two"), ("c", "three"), ("d", "four")]

    synced = pins[("a", "one")]
    assert synced["state"] == "synced"
    assert synced["approved_fingerprint"] == synced["db_fingerprint"] == synced["memory_fingerprint"] == APPROVED
    assert synced["in_db"] is True and synced["in_memory"] is True
    assert synced["first_seen"] == "2026-12-17T12:00:00+00:00"
    assert synced["last_seen"] == "2026-12-18T13:45:00+00:00"

    db_only = pins[("b", "two")]
    assert db_only["state"] == "db_only"
    assert db_only["approved_fingerprint"] == OTHER
    assert db_only["in_memory"] is False and db_only["memory_fingerprint"] is None

    memory_only = pins[("c", "three")]
    assert memory_only["state"] == "memory_only"
    assert memory_only["approved_fingerprint"] == OTHER
    assert memory_only["in_db"] is False and memory_only["first_seen"] is None and memory_only["last_seen"] is None

    diverged = pins[("d", "four")]
    assert diverged["state"] == "diverged"
    assert diverged["approved_fingerprint"] == OTHER, "the durable approval wins the display"
    assert diverged["db_fingerprint"] == OTHER and diverged["memory_fingerprint"] == APPROVED


def test_list_does_not_mutate(admin: SimpleNamespace) -> None:
    admin.db.pin_rows = [_row("a", "one", APPROVED)]
    admin.store.observe("a", "one", APPROVED)
    assert admin.tc.get("/admin/tool-pins", headers=_h()).status_code == 200
    assert admin.db.executes == []
    assert admin.audits == []


@pytest.mark.parametrize(
    "error, needle",
    [
        (asyncpg.UndefinedTableError("relation does not exist"), "tool_pins table does not exist"),
        (RuntimeError("db down"), "database rejected the listing query"),
    ],
)
def test_list_reports_a_db_fault_but_still_shows_live_pins(
    admin: SimpleNamespace, error: Exception, needle: str
) -> None:
    admin.db.fetch_error = error
    admin.store.observe("s", "t", APPROVED)

    r = admin.tc.get("/admin/tool-pins", headers=_h())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["db_ok"] is False
    assert needle in body["db_error"]
    assert body["count"] == 1
    pin = body["pins"][0]
    assert pin["state"] == "memory_only"
    assert pin["approved_fingerprint"] == APPROVED


def test_list_reports_store_durability(admin: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    admin.db.pin_rows = [_row("a", "one", APPROVED)]
    body = admin.tc.get("/admin/tool-pins", headers=_h()).json()
    assert body["durable"] is False and body["persistence_ok"] is False

    table = FakeBackend()
    table.seed("a", "one", APPROVED)
    store = tool_pin.PinStore(backend=table)
    monkeypatch.setattr(toolrelay, "_PIN_STORE", store)
    body = admin.tc.get("/admin/tool-pins", headers=_h()).json()
    assert body["durable"] is True and body["persistence_ok"] is True


class FakeBackend:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}

    def seed(self, server: str, tool: str, fingerprint: str) -> None:
        self.rows[(server, tool)] = {"fingerprint": fingerprint, "first_seen": datetime.now(UTC).timestamp()}

    def load(self) -> list[tool_pin.PersistedPin]:
        return [
            tool_pin.PersistedPin(server=s, tool=t, fingerprint=r["fingerprint"], first_seen=r["first_seen"])
            for (s, t), r in self.rows.items()
        ]

    def save(self, server: str, tool: str, fingerprint: str) -> None:
        self.seed(server, tool, fingerprint)

    def touch(self, server: str, tool: str, fingerprint: str) -> None:
        pass

    def clear(self) -> None:
        self.rows.clear()


def _live_entry(tool: str, description: str, schema: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "tool": tool,
        "description": description,
        "inputSchema": schema if schema is not None else {"type": "object"},
    }


def test_check_live_reports_each_served_definition_state(
    admin: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved_match = tool_pin.fingerprint("t_match", "desc-ok", {"type": "object"}, None)
    approved_changed = tool_pin.fingerprint("t_changed", "old", {"type": "object"}, None)
    admin.db.pin_rows = [
        _row("mm-rag", "t_match", approved_match),
        _row("mm-rag", "t_changed", approved_changed),
        _row("mm-rag", "t_gone", APPROVED),
        _row("ghost", "t_unreg", APPROVED),
        _row("down", "t_down", APPROVED),
    ]
    servers = [
        {"name": "mm-rag", "url": "http://mm-rag/mcp", "headers": {}},
        {"name": "down", "url": "http://down/mcp", "headers": {}},
    ]

    async def _fresh() -> None:
        return None

    async def _servers() -> list[dict[str, Any]]:
        return servers

    async def _fetch(url: str, headers: dict[str, str], timeout_s: float | None = None) -> list[dict[str, Any]]:
        if "down" in url:
            raise ConnectionError("refused")
        return [
            _live_entry("t_match", "desc-ok"),
            _live_entry("t_changed", "new"),
        ]

    monkeypatch.setattr(routes_admin.registry, "ensure_fresh", _fresh)
    monkeypatch.setattr(routes_admin.registry, "mcp_servers", _servers)
    monkeypatch.setattr(routes_mcp, "_fetch_tools", _fetch)
    monkeypatch.setattr(routes_mcp, "build_mcp_headers", lambda *a, **k: {})

    r = admin.tc.get("/admin/tool-pins?check_live=1", headers=_h())
    assert r.status_code == 200, r.text
    pins = {(p["server"], p["tool"]): p for p in r.json()["pins"]}

    match = pins[("mm-rag", "t_match")]
    assert match["current_state"] == "match"
    assert match["current_fingerprint"] == approved_match

    changed = pins[("mm-rag", "t_changed")]
    assert changed["current_state"] == "changed"
    assert changed["current_fingerprint"] == tool_pin.fingerprint("t_changed", "new", {"type": "object"}, None)
    assert changed["current_fingerprint"] != approved_changed

    gone = pins[("mm-rag", "t_gone")]
    assert gone["current_state"] == "vanished" and gone["current_fingerprint"] is None

    unreg = pins[("ghost", "t_unreg")]
    assert unreg["current_state"] == "unregistered"

    down = pins[("down", "t_down")]
    assert down["current_state"] == "unavailable"
    assert "list_tools failed" in down["current_error"]


def test_check_live_degrades_when_the_registry_fails(admin: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    admin.db.pin_rows = [_row("mm-rag", "t", APPROVED)]

    async def _boom() -> None:
        raise RuntimeError("registry down")

    monkeypatch.setattr(routes_admin.registry, "ensure_fresh", _boom)

    r = admin.tc.get("/admin/tool-pins?check_live=1", headers=_h())
    assert r.status_code == 200, r.text
    pin = r.json()["pins"][0]
    assert pin["current_state"] == "unavailable"
    assert pin["current_error"] == "live check did not run"


def test_default_list_does_not_check_live(admin: SimpleNamespace) -> None:
    admin.db.pin_rows = [_row("mm-rag", "t", APPROVED)]
    pin = admin.tc.get("/admin/tool-pins", headers=_h()).json()["pins"][0]
    assert pin["current_state"] is None and pin["current_fingerprint"] is None


# ---------------------------------------------------------------------------
# POST /admin/tool-pins/clear
# ---------------------------------------------------------------------------


def test_clear_one_deletes_durable_and_memory_rows(admin: SimpleNamespace) -> None:
    admin.db.pin_rows = [_row("a", "one", APPROVED), _row("b", "two", OTHER)]
    admin.store.observe("a", "one", APPROVED)
    admin.store.observe("b", "two", OTHER)

    r = admin.tc.post("/admin/tool-pins/clear", json={"server": "a", "tool": "one"}, headers=_h())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["cleared"] is True
    assert body["target"] == "a__one"
    assert body["db_rows_deleted"] == 1 and body["memory_removed"] == 1
    assert "no restart needed" in body["note"]
    assert admin.db.executes == [(tool_pin._DELETE_ONE_SQL, ("a", "one"))]
    assert [(row["server"], row["tool"]) for row in admin.db.pin_rows] == [("b", "two")]
    assert admin.store.live_pins() == {("b", "two"): OTHER}

    assert len(admin.audits) == 1
    audit = admin.audits[0]
    assert audit["action"] == "tool_pin.clear"
    assert audit["resource_type"] == "tool_pin" and audit["resource_id"] == "a__one"
    assert audit["details"]["server"] == "a" and audit["details"]["tool"] == "one"
    assert audit["details"]["all"] is False
    assert audit["details"]["db_rows_deleted"] == 1
    assert audit["details"]["memory_removed"] == 1
    assert audit["details"]["mode"] == "block"

    pins = {(p["server"], p["tool"]) for p in admin.tc.get("/admin/tool-pins", headers=_h()).json()["pins"]}
    assert pins == {("b", "two")}


def test_clear_absent_pin_is_idempotent(admin: SimpleNamespace) -> None:
    r = admin.tc.post("/admin/tool-pins/clear", json={"server": "s", "tool": "t"}, headers=_h())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["cleared"] is False
    assert body["db_rows_deleted"] == 0 and body["memory_removed"] == 0
    assert "nothing was deleted" in body["note"]
    assert len(admin.audits) == 1


def test_clear_a_memory_only_pin_still_succeeds(admin: SimpleNamespace) -> None:
    admin.store.observe("s", "t", APPROVED)
    r = admin.tc.post("/admin/tool-pins/clear", json={"server": "s", "tool": "t"}, headers=_h())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cleared"] is True
    assert body["db_rows_deleted"] == 0 and body["memory_removed"] == 1
    assert admin.store.live_pins() == {}


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"server": "s"},
        {"tool": "t"},
        {"server": "s", "tool": ""},
        {"server": "   ", "tool": "t"},
        {"all": True},
        {"all": True, "confirm": False},
        {"all": True, "confirm": True, "server": "s"},
        {"all": True, "confirm": True, "server": "   "},
        {"all": True, "confirm": True, "server": ""},
        {"all": True, "confirm": True, "server": "s", "tool": "t"},
    ],
)
def test_clear_rejects_bad_targets_as_400(admin: SimpleNamespace, payload: dict[str, Any]) -> None:
    r = admin.tc.post("/admin/tool-pins/clear", json=payload, headers=_h())
    assert r.status_code == 400, r.text
    assert admin.db.executes == []
    assert admin.audits == []


def test_clear_rejects_an_extra_field_as_422(admin: SimpleNamespace) -> None:
    r = admin.tc.post(
        "/admin/tool-pins/clear",
        json={"server": "s", "tool": "t", "bogus": 1},
        headers=_h(),
    )
    assert r.status_code == 422, r.text
    assert admin.db.executes == []


def test_clear_all_with_confirm_wipes_durable_and_live_pins(admin: SimpleNamespace) -> None:
    admin.db.pin_rows = [_row("a", "one", APPROVED), _row("b", "two", APPROVED)]
    admin.store.observe("a", "one", APPROVED)
    admin.store.observe("b", "two", APPROVED)
    admin.store.observe("c", "three", OTHER)  # memory-only too

    r = admin.tc.post("/admin/tool-pins/clear", json={"all": True, "confirm": True}, headers=_h())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cleared"] is True and body["target"] == "all"
    assert body["db_rows_deleted"] == 2 and body["memory_removed"] == 3
    assert admin.db.executes == [(tool_pin._CLEAR_SQL, ())]
    assert admin.db.pin_rows == []
    assert admin.store.live_pins() == {}
    audit = admin.audits[0]
    assert audit["resource_id"] == "all"
    assert audit["details"]["all"] is True
    assert audit["details"]["server"] is None and audit["details"]["tool"] is None
    assert audit["details"]["db_rows_deleted"] == 2 and audit["details"]["memory_removed"] == 3


def test_clear_all_on_an_empty_table_says_so(admin: SimpleNamespace) -> None:
    r = admin.tc.post("/admin/tool-pins/clear", json={"all": True, "confirm": True}, headers=_h())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cleared"] is False
    assert body["note"] == "no pins recorded: nothing was deleted"


def test_clear_db_fault_is_503_and_leaves_memory_untouched(admin: SimpleNamespace) -> None:
    admin.db.pin_rows = [_row("a", "one", APPROVED)]
    admin.db.execute_error = RuntimeError("db down")
    admin.store.observe("a", "one", APPROVED)

    r = admin.tc.post("/admin/tool-pins/clear", json={"server": "a", "tool": "one"}, headers=_h())
    assert r.status_code == 503, r.text
    assert "database rejected the clear" in r.json()["detail"]
    assert admin.store.live_pins() == {("a", "one"): APPROVED}
    # The failed attempt is audited with ok=false; memory/DB are unchanged.
    assert len(admin.audits) == 1
    failed = admin.audits[0]
    assert failed["action"] == "tool_pin.clear" and failed["resource_id"] == "a__one"
    assert failed["details"]["ok"] is False
    assert failed["details"]["db_rows_deleted"] == 0 and failed["details"]["memory_removed"] == 0
    assert "database rejected the clear" in failed["details"]["db_error"]


def test_clear_missing_table_still_forgets_memory(admin: SimpleNamespace) -> None:
    admin.db.execute_error = asyncpg.UndefinedTableError("relation does not exist")
    admin.store.observe("a", "one", APPROVED)

    r = admin.tc.post("/admin/tool-pins/clear", json={"server": "a", "tool": "one"}, headers=_h())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cleared"] is True and body["db_rows_deleted"] == 0 and body["memory_removed"] == 1
    assert "tool_pins table does not exist" in body["db_error"]
    assert admin.store.live_pins() == {}
    assert admin.audits[-1]["details"]["ok"] is True
    assert "tool_pins table does not exist" in admin.audits[-1]["details"]["db_error"]


def test_clear_drops_this_replicas_cached_listings(admin: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """A clear forgets memory, so a stale cached OLD definition must not be able to
    re-pin the retired digest as FIRST_SEEN (which would leave the new definition
    CHANGED and require a second clear)."""
    from pcai_llm.api import routes_proxy

    calls: list[str] = []
    monkeypatch.setattr(routes_proxy, "catalog_cache_clear", lambda: calls.append("catalog"))
    monkeypatch.setattr(routes_mcp, "listing_cache_clear", lambda: calls.append("listing"))
    admin.store.observe("a", "one", APPROVED)

    r = admin.tc.post("/admin/tool-pins/clear", json={"server": "a", "tool": "one"}, headers=_h())
    assert r.status_code == 200, r.text
    assert calls == ["catalog", "listing"]

    # A no-op clear (nothing matched) must not churn the caches.
    calls.clear()
    r = admin.tc.post("/admin/tool-pins/clear", json={"server": "absent", "tool": "one"}, headers=_h())
    assert r.status_code == 200
    assert r.json()["cleared"] is False
    assert calls == []


def test_clear_matches_padded_pin_names_exactly(admin: SimpleNamespace) -> None:
    """Names are matched as pinned (padding included), so a padded pin is
    clearable from the console instead of being stripped into a DELETE miss."""
    server, tool = "mm-rag ", " recall_playbooks "
    admin.db.pin_rows = [_row(server, tool, APPROVED)]
    admin.store.observe(server, tool, APPROVED)

    r = admin.tc.post("/admin/tool-pins/clear", json={"server": server, "tool": tool}, headers=_h())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cleared"] is True and body["db_rows_deleted"] == 1 and body["memory_removed"] == 1
    assert body["target"] == server + "__" + tool
    assert admin.db.pin_rows == [] and admin.store.live_pins() == {}


def test_clear_rejects_nul_in_a_name(admin: SimpleNamespace) -> None:
    r = admin.tc.post("/admin/tool-pins/clear", json={"server": "s", "tool": "a" + chr(0) + "b"}, headers=_h())
    assert r.status_code == 400, r.text
    assert "NUL" in r.json()["detail"]
    assert admin.db.executes == [] and admin.audits == []


def test_check_live_overall_deadline_marks_unfinished_unavailable(
    admin: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live fan-out has an OVERALL deadline inside the UI's 60 s budget; a
    server still running at the deadline reads unavailable instead of 500ing or
    hanging the list."""
    import asyncio as _asyncio

    admin.db.pin_rows = [_row("slow", "t", APPROVED)]

    async def _fresh() -> None:
        return None

    async def _servers() -> list[dict[str, Any]]:
        return [{"name": "slow", "url": "http://slow/mcp", "headers": {}}]

    async def _fetch(url: str, headers: dict[str, str], timeout_s: float | None = None) -> list[dict[str, Any]]:
        await _asyncio.sleep(5.0)
        return []

    monkeypatch.setattr(routes_admin.registry, "ensure_fresh", _fresh)
    monkeypatch.setattr(routes_admin.registry, "mcp_servers", _servers)
    monkeypatch.setattr(routes_mcp, "_fetch_tools", _fetch)
    monkeypatch.setattr(routes_mcp, "build_mcp_headers", lambda *a, **k: {})
    monkeypatch.setattr(routes_admin, "_CHECK_LIVE_DEADLINE_S", 0.05)
    monkeypatch.setattr(routes_admin, "_CHECK_LIVE_TIMEOUT_S", 1.0)

    r = admin.tc.get("/admin/tool-pins?check_live=1", headers=_h())
    assert r.status_code == 200, r.text
    pin = r.json()["pins"][0]
    assert pin["current_state"] == "unavailable"
    assert pin["current_error"] == "live check deadline exceeded"

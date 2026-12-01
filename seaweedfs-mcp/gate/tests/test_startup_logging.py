"""The boot line must be visible, and kubelet probes must not bury it.

A live 0.2.0 deployment logged nothing at boot: uvicorn configures its own
loggers and leaves root at WARNING, so the module-level INFO line was dropped.
These tests pin the fix.
"""

from __future__ import annotations

import logging

import pytest
from starlette.testclient import TestClient

from filer_gate import app as gate_app


def _app(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test:8888")
    monkeypatch.setenv("GATE_AUTH_MODE", "key")
    monkeypatch.setenv("GATE_ADMIN_KEY", "k" * 20)
    return gate_app.create_app()


def test_boot_config_line_is_emitted(monkeypatch, caplog) -> None:
    with caplog.at_level(logging.INFO, logger="filer_gate"):
        _app(monkeypatch)
    assert any("filer-gate config:" in record.message for record in caplog.records), (
        "the boot line an operator needs was not logged"
    )


def test_our_logger_owns_a_handler_after_create_app(monkeypatch) -> None:
    """Independent of root/uvicorn config: the handler lives on our namespace."""
    _app(monkeypatch)
    package_logger = logging.getLogger("filer_gate")
    assert package_logger.handlers, "no handler on the filer_gate logger"
    assert package_logger.level <= logging.INFO


def test_gate_log_level_env_is_honoured(monkeypatch) -> None:
    monkeypatch.setenv("GATE_LOG_LEVEL", "DEBUG")
    _app(monkeypatch)
    assert logging.getLogger("filer_gate").level == logging.DEBUG


def _access_record(path: str) -> logging.LogRecord:
    # uvicorn.access args: (client_addr, method, full_path, http_version, status)
    return logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.1:1", "GET", path, "1.1", 200),
        None,
    )


def test_probe_requests_are_filtered_from_the_access_log(monkeypatch) -> None:
    monkeypatch.delenv("GATE_ACCESS_LOG_PROBES", raising=False)
    with TestClient(_app(monkeypatch)):  # the lifespan is where the filter attaches
        pass
    access = logging.getLogger("uvicorn.access")
    assert not access.filter(_access_record("/healthz")), "probe line not filtered"
    assert not access.filter(_access_record("/readyz?probe=1")), "probe line not filtered"
    assert access.filter(_access_record("/dir/buckets/")), "a real request must be kept"


def test_probe_filter_can_be_turned_off_for_debugging(monkeypatch) -> None:
    monkeypatch.setenv("GATE_ACCESS_LOG_PROBES", "1")
    with TestClient(_app(monkeypatch)):
        pass
    access = logging.getLogger("uvicorn.access")
    assert all(not isinstance(f, gate_app._ProbeAccessFilter) for f in access.filters)

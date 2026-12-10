"""GATE_ADMIN_KEY_FILE — a mounted Secret rotates without a pod restart."""

from __future__ import annotations

import logging
import os

import pytest

from filer_gate.auth import AdminKeyProvider


def _write(path, value: str) -> str:
    path.write_text(value + "\n", encoding="utf-8")
    return str(path)


async def test_key_file_wins_over_the_env_value(gate, tmp_path):
    path = _write(tmp_path / "admin-key", "file-secret")
    client, _ = gate(admin_key="env-secret", admin_key_file=path)
    assert (await client.get("/", headers={"Authorization": "Bearer file-secret"})).status_code == 200
    assert (await client.get("/", headers={"Authorization": "Bearer env-secret"})).status_code == 401


async def test_rotation_is_picked_up_without_a_restart(gate, tmp_path):
    path = tmp_path / "admin-key"
    _write(path, "first-secret")
    client, _ = gate(admin_key_file=str(path))
    assert (await client.get("/", headers={"Authorization": "Bearer first-secret"})).status_code == 200

    _write(path, "rotated-secret-value")

    assert (await client.get("/", headers={"Authorization": "Bearer first-secret"})).status_code == 401
    assert (await client.get("/", headers={"Authorization": "Bearer rotated-secret-value"})).status_code == 200


async def test_deleting_the_key_file_revokes_the_key(gate, tmp_path):
    path = tmp_path / "admin-key"
    _write(path, "only-secret")
    client, _ = gate(admin_key_file=str(path))
    assert (await client.get("/", headers={"Authorization": "Bearer only-secret"})).status_code == 200
    path.unlink()
    assert (await client.get("/", headers={"Authorization": "Bearer only-secret"})).status_code == 401


async def test_missing_file_falls_back_to_the_env_value(gate, tmp_path):
    client, _ = gate(admin_key="env-secret", admin_key_file=str(tmp_path / "absent"))
    assert (await client.get("/", headers={"Authorization": "Bearer env-secret"})).status_code == 200


async def test_key_file_surrounding_whitespace_is_stripped(gate, tmp_path):
    path = tmp_path / "admin-key"
    path.write_text("  spaced-secret  \n", encoding="utf-8")
    client, _ = gate(admin_key_file=str(path))
    assert (await client.get("/", headers={"Authorization": "Bearer spaced-secret"})).status_code == 200


async def test_unreadable_file_keeps_the_last_good_key(gate, tmp_path):
    path = tmp_path / "admin-key"
    _write(path, "good-secret")
    client, _ = gate(admin_key_file=str(path))
    assert (await client.get("/", headers={"Authorization": "Bearer good-secret"})).status_code == 200

    os.chmod(path, 0o000)
    try:
        if os.access(path, os.R_OK):
            pytest.skip("running with privileges that ignore file permissions")
        # A failed re-read must not take authentication down: last good key wins.
        assert (await client.get("/", headers={"Authorization": "Bearer good-secret"})).status_code == 200
    finally:
        os.chmod(path, 0o600)


# ---------------------------------------------------------------------------
# a group/other-readable key file is REPORTED once, never fatal
# ---------------------------------------------------------------------------


class _Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _read_with_collector(path) -> list[logging.LogRecord]:
    collector = _Collect()
    auth_logger = logging.getLogger("filer_gate.auth")
    auth_logger.addHandler(collector)
    try:
        provider = AdminKeyProvider(file_path=str(path))
        assert provider.key() == "secret", "permissions must NEVER fail closed"
        assert provider.key() == "secret"  # cached: the second stat must not re-warn
    finally:
        auth_logger.removeHandler(collector)
    return collector.records


def test_a_group_or_other_readable_key_file_warns_once(tmp_path):
    path = tmp_path / "admin-key"
    _write(path, "secret")
    os.chmod(path, 0o644)
    records = _read_with_collector(path)
    warnings = [record for record in records if "readable by group/other" in record.getMessage()]
    assert len(warnings) == 1, "one warning per provider, not one per request"
    assert "secret" not in warnings[0].getMessage(), "never log the key"


def test_a_private_key_file_does_not_warn(tmp_path):
    path = tmp_path / "admin-key"
    _write(path, "secret")
    os.chmod(path, 0o600)
    records = _read_with_collector(path)
    assert not [record for record in records if "readable by group/other" in record.getMessage()]

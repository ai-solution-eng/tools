"""Startup diagnostics — one INFO line that names the sources, never the values."""

from __future__ import annotations

import logging

import httpx
from conftest import make_settings

from filer_gate.app import create_app


async def test_startup_logs_the_config_sources_without_values(caplog, oidc, filer):
    caplog.set_level(logging.INFO, logger="filer_gate.app")
    settings = make_settings(
        auth_mode="oidc",
        admin_key="admin-secret-key",
        admin_key_file="/run/gate/admin-key",
        oidc_admin_groups=oidc.admin_groups,
    )

    create_app(
        settings,
        upstream_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.ASGITransport(app=filer.app),
            base_url=settings.upstream_url,
        ),
    )

    line = next(
        (record.getMessage() for record in caplog.records if "filer-gate config:" in record.getMessage()),
        None,
    )
    assert line is not None, "startup must log one config-source line"
    assert "auth_mode=oidc" in line
    assert "admin_key=file:/run/gate/admin-key (UNREADABLE)" in line
    assert "oidc_enabled=True" in line
    assert "oidc_issuer_host=idp.test" in line
    assert "oidc_login=True" in line
    assert f"oidc_admin_groups={len(oidc.admin_groups)}" in line
    assert "branding=False" in line
    assert "upstream_host=filer.test" in line
    # never the values
    assert "admin-secret-key" not in line
    assert "test-client-secret" not in line


async def test_startup_warns_loudly_when_nothing_is_configured(caplog, filer):
    caplog.set_level(logging.ERROR, logger="filer_gate.app")
    settings = make_settings(admin_key="")
    create_app(
        settings,
        upstream_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.ASGITransport(app=filer.app),
            base_url=settings.upstream_url,
        ),
    )
    banner = "\n".join(record.getMessage() for record in caplog.records)
    assert "STARTUP WARNING" in banner
    assert "refuse to serve" in banner

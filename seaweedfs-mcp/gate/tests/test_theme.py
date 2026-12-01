"""Theme injection — the fleet data-theme contract, applied to the filer UI."""

from __future__ import annotations

import gzip
import shutil
import subprocess

import pytest
from conftest import BIG_HTML, GZIP_PAGE, HTML_PAGE, make_settings

from filer_gate import branding
from filer_gate.config import Settings

BEARER = {"authorization": "Bearer admin-secret-key"}


def _theme_head(settings: Settings) -> str:
    return branding.render_theme_head(settings)


# ---------------------------------------------------------------------------
# off / on
# ---------------------------------------------------------------------------


async def test_off_renders_no_payload_and_no_buttons(gate):
    client, _ = gate(branding_enabled=True, branding_theme="off")
    body = (await client.get("/", headers=BEARER)).content
    assert b"<script" not in body
    assert b"data-theme" not in body
    assert b"--bg:" not in body
    assert b"filer-gate-bar" in body, "branding itself still applies"


async def test_off_is_byte_identical_to_a_gate_without_the_feature(gate):
    """``off`` must be a no-op: same bytes as the pre-theme injection."""
    settings = make_settings(branding_enabled=True, branding_theme="off")
    expected = branding.inject(
        HTML_PAGE,
        branding.render_bar(settings, show_logout=False),
        branding.render_theme_head(settings),
    )
    client, _ = gate(branding_enabled=True, branding_theme="off")
    assert (await client.get("/", headers=BEARER)).content == expected
    assert _theme_head(settings) == ""


async def test_theme_is_inert_when_branding_is_disabled(gate):
    client, _ = gate()  # GATE_BRANDING_ENABLED unset
    body = (await client.get("/", headers=BEARER)).content
    assert b"data-theme" not in body
    assert b"filer-gate-bar" not in body


@pytest.mark.parametrize("theme", ["auto", "light", "dark"])
async def test_each_default_theme_sets_the_initial_value(gate, theme):
    client, _ = gate(branding_enabled=True, branding_theme=theme)
    body = (await client.get("/", headers=BEARER)).text
    assert f"DFLT='{theme}'" in body, "the configured theme is the first-visit default"


# ---------------------------------------------------------------------------
# The payload
# ---------------------------------------------------------------------------


async def test_the_payload_lands_before_head_close(gate):
    client, _ = gate(branding_enabled=True)
    body = (await client.get("/", headers=BEARER)).text
    assert body.index("<head>") < body.index("data-theme") < body.index("</head>")


async def test_a_document_without_head_keeps_the_payload_and_the_bar(gate):
    client, _ = gate(branding_enabled=True)
    body = (await client.get("/fragment.html", headers=BEARER)).text
    assert "data-theme" in body
    assert 'id="filer-gate-bar"' in body
    assert body.endswith("<p>fragment without a body tag</p>")


async def test_the_three_buttons_carry_the_contract_attributes(gate):
    client, _ = gate(branding_enabled=True)
    body = (await client.get("/", headers=BEARER)).text
    for value in ("auto", "light", "dark"):
        assert f'data-theme-btn="{value}"' in body
    assert body.count("data-theme-btn=") == 3
    assert ">Auto</button>" in body
    assert ">Light</button>" in body
    assert ">Dark</button>" in body


async def test_off_has_no_buttons(gate):
    client, _ = gate(branding_enabled=True, branding_theme="off")
    assert "data-theme-btn=" not in (await client.get("/", headers=BEARER)).text


async def test_the_script_uses_the_fleet_localstorage_key(gate):
    client, _ = gate(branding_enabled=True)
    body = (await client.get("/", headers=BEARER)).text
    assert "K='theme'" in body, "localStorage key must be literally theme (fleet-wide)"
    assert "localStorage.getItem(K)" in body
    assert "localStorage.setItem(K,t)" in body
    assert "setAttribute('data-theme'" in body
    assert "prefers-color-scheme: dark" in body
    assert "classList.toggle('on'" in body
    assert "aria-pressed" in body


async def test_the_css_keeps_the_three_block_shape(gate):
    client, _ = gate(branding_enabled=True)
    body = (await client.get("/", headers=BEARER)).text
    assert ':root,:root[data-theme="light"]{' in body
    assert '@media (prefers-color-scheme:dark){:root[data-theme="auto"]{' in body
    assert ':root[data-theme="dark"]{' in body
    assert "--bg:#f4f6f9" in body, "light bg"
    assert "--bg:#0b0e14" in body, "dark bg"
    assert "--accent:#01a982" in body
    assert "data-theme is NOT binary" in body, "the auto-is-not-binary comment"


async def test_the_payload_has_no_external_urls():
    head = _theme_head(make_settings(branding_enabled=True, branding_theme="dark"))
    assert "http" not in head
    assert "url(" not in head
    assert "src=" not in head
    assert "<link" not in head


async def test_no_user_value_reaches_the_payload(gate):
    hostile = '"><script>alert(1)</script>'
    head = _theme_head(make_settings(branding_enabled=True, branding_theme=hostile))
    assert "alert(1)" not in head
    assert "DFLT='auto'" in head, "an invalid value falls back to auto in the renderer too"

    client, _ = gate(branding_enabled=True, branding_theme=hostile)
    assert "alert(1)" not in (await client.get("/", headers=BEARER)).text


def test_the_script_is_syntactically_valid(tmp_path):
    """The payload is minified JS on EVERY page: one bad paren silently kills
    theming.  (This is exactly the bug the Chromium run caught — the head
    script was unbalanced while the CSS still applied, so nothing looked
    broken in a plain HTML assertion.)"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed in this environment")
    head = _theme_head(make_settings(branding_enabled=True))
    script = head.split("<script>", 1)[1].split("</script>", 1)[0]
    path = tmp_path / "theme.js"
    path.write_text(script, encoding="utf-8")
    completed = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr


def test_the_payload_stays_small():
    head = _theme_head(make_settings(branding_enabled=True))
    assert len(head) < 4096
    assert len(gzip.compress(head.encode())) < 2048, "on the wire it gzips to ~1 KB"


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["off", "auto", "light", "dark"])
def test_env_values_are_accepted(monkeypatch, value):
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("GATE_BRANDING_THEME", value)
    settings = Settings.from_env()
    assert settings.branding_theme == value
    assert settings.branding_theme_invalid == ""


def test_invalid_env_falls_back_to_auto_with_one_warning(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("GATE_BRANDING_ENABLED", "1")
    monkeypatch.setenv("GATE_BRANDING_THEME", "purple")
    settings = Settings.from_env()
    assert settings.branding_theme == "auto"
    assert settings.branding_theme_invalid == "purple"
    warnings = [line for line in settings.warnings() if "GATE_BRANDING_THEME" in line]
    assert len(warnings) == 1
    assert "purple" in warnings[0]


def test_theme_defaults_to_auto(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.delenv("GATE_BRANDING_THEME", raising=False)
    assert Settings.from_env().branding_theme == "auto"


# ---------------------------------------------------------------------------
# Same eligibility rules as branding itself
# ---------------------------------------------------------------------------


async def test_non_html_and_non_get_are_not_themed(gate):
    client, _ = gate(branding_enabled=True)
    assert "data-theme" not in (await client.get("/plain", headers=BEARER)).text
    assert "data-theme" not in (await client.post("/html-post", headers=BEARER)).text


async def test_bodies_over_the_cap_are_not_themed(gate):
    client, _ = gate(branding_enabled=True, branding_inject_max_bytes=2048)
    response = await client.get("/big.html", headers=BEARER)
    assert "data-theme" not in response.text
    assert response.content == BIG_HTML


async def test_gzip_bodies_stay_untouched(gate):
    client, _ = gate(branding_enabled=True)
    request = client.build_request("GET", "/gzip.html", headers=BEARER)
    response = await client.send(request, stream=True)
    try:
        assert response.headers["content-encoding"] == "gzip"
        raw = b"".join([chunk async for chunk in response.aiter_raw()])
    finally:
        await response.aclose()
    assert raw == GZIP_PAGE
    assert b"data-theme" not in gzip.decompress(raw)


# ---------------------------------------------------------------------------
# The gate's own login page
# ---------------------------------------------------------------------------


async def test_the_login_page_is_themed_too(gate):
    client, _ = gate(branding_enabled=True, branding_theme="dark")
    page = (await client.get("/__gate/login")).text
    assert "DFLT='dark'" in page
    assert page.index("data-theme") < page.index("</head>")
    assert page.count("data-theme-btn=") == 3


async def test_the_bar_follows_the_palette_when_themed(gate):
    themed = (await gate(branding_enabled=True)[0].get("/", headers=BEARER)).text
    plain = (await gate(branding_enabled=True, branding_theme="off")[0].get("/", headers=BEARER)).text
    assert "background:var(--panel,#fff)" in themed
    assert "background:#fff" in plain

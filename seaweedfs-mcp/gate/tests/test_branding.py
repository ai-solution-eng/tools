"""Branding injection — HTML only, bounded, and it must never break a page."""

from __future__ import annotations

import gzip

from conftest import BIG_HTML, GZIP_PAGE, HTML_PAGE

import filer_gate.branding as branding_module

BEARER = {"authorization": "Bearer admin-secret-key"}


async def test_html_response_gets_the_bar(gate):
    client, _ = gate(branding_enabled=True)
    response = await client.get("/", headers=BEARER)
    assert response.status_code == 200
    body = response.text
    assert "filer-gate-bar" in body
    assert "HPE Private Cloud AI" in body
    assert "SeaweedFS object storage" in body
    assert "#01A982" in body
    assert body.index("filer-gate-bar") > body.index("<body")
    assert int(response.headers["content-length"]) == len(response.content)
    assert "Logout" not in body, "key mode has no SSO session to sign out of"


async def test_bar_lands_immediately_after_the_body_tag(gate):
    client, _ = gate(branding_enabled=True)
    body = (await client.get("/", headers=BEARER)).text
    _, separator, tail = body.partition("<body>")
    assert separator == "<body>"
    assert tail.startswith("<style>"), "the bar must be the first thing inside <body>"


async def test_bar_is_prepended_when_there_is_no_body_tag(gate):
    client, _ = gate(branding_enabled=True)
    body = (await client.get("/fragment.html", headers=BEARER)).text
    # No </head> either, so the theme payload rides WITH the bar at the front —
    # nothing is lost and the document content is untouched.
    assert 'id="filer-gate-bar"' in body
    assert body.index('id="filer-gate-bar"') < body.index("<p>fragment without a body tag</p>")
    assert body.endswith("<p>fragment without a body tag</p>")
    assert "data-theme" in body


async def test_branding_knobs_are_rendered(gate):
    client, _ = gate(
        branding_enabled=True,
        branding_title="Example Cloud",
        branding_subtitle="Object storage",
        branding_footer="Managed by Example",
        branding_logo_url="https://example.test/logo.svg",
        branding_accent="#123456",
    )
    body = (await client.get("/", headers=BEARER)).text
    assert "Example Cloud" in body
    assert "Object storage" in body
    assert "Managed by Example" in body
    assert 'src="https://example.test/logo.svg"' in body
    assert "#123456" in body


async def test_logout_link_appears_in_oidc_mode_only(oidc, oidc_gate):
    token = oidc.mint()
    client, _ = oidc_gate(branding_enabled=True)
    response = await client.get("/", headers={**oidc.cookie_header(token), "accept": "text/html"})
    assert response.status_code == 200
    assert 'href="/oauth/logout"' in response.text


async def test_non_html_is_never_touched(gate):
    client, _ = gate(branding_enabled=True)
    response = await client.get("/plain", headers=BEARER)
    assert response.text == "plain text body"
    assert "filer-gate-bar" not in response.text


async def test_compressed_html_passes_through_untouched(gate):
    client, _ = gate(branding_enabled=True)
    # stream=True: reading .content would make httpx gunzip it for us and the
    # point here is the BYTES the gate emitted.
    request = client.build_request("GET", "/gzip.html", headers=BEARER)
    response = await client.send(request, stream=True)
    try:
        assert response.status_code == 200
        assert response.headers["content-encoding"] == "gzip"
        raw = b"".join([chunk async for chunk in response.aiter_raw()])
    finally:
        await response.aclose()
    assert raw == GZIP_PAGE, "a compressed body must not be decompressed or rewritten"
    assert b"filer-gate-bar" not in gzip.decompress(raw)


async def test_bodies_above_the_budget_are_streamed_unbranded(gate):
    client, _ = gate(branding_enabled=True, branding_inject_max_bytes=2048)
    small = await client.get("/", headers=BEARER)
    assert b"filer-gate-bar" in small.content

    big = await client.get("/big.html", headers=BEARER)
    assert big.content == BIG_HTML
    assert b"filer-gate-bar" not in big.content


async def test_oversized_chunked_html_streams_unbranded(gate):
    """No content-length: the proxy buffers only the budget, then streams on."""
    client, _ = gate(branding_enabled=True, branding_inject_max_bytes=1024)
    response = await client.get("/stream.html", headers=BEARER)
    assert response.status_code == 200
    assert response.content == BIG_HTML
    assert b"filer-gate-bar" not in response.content


async def test_post_html_is_not_injected(gate):
    client, _ = gate(branding_enabled=True)
    response = await client.post("/html-post", headers=BEARER)
    assert response.status_code == 200
    assert response.content == HTML_PAGE


async def test_injection_failure_returns_the_original_body(monkeypatch, gate):
    def explode(body, bar, head=""):
        raise RuntimeError("branding exploded")

    monkeypatch.setattr(branding_module, "inject", explode)
    client, _ = gate(branding_enabled=True)
    response = await client.get("/", headers=BEARER)
    assert response.status_code == 200
    assert response.content == HTML_PAGE


async def test_branding_is_off_by_default(gate):
    client, _ = gate()
    response = await client.get("/", headers=BEARER)
    assert response.content == HTML_PAGE

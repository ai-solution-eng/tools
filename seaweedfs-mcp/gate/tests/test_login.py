"""The key-entry page — an HttpOnly session cookie instead of the Basic dialog."""

from __future__ import annotations

import logging

import pytest

BEARER = {"authorization": "Bearer admin-secret-key"}

#: What a browser sends for a top-level navigation.  The gate uses this to
#: tell a human from a script: humans get the login page, scripts keep 401.
HTML_NAV = {"accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}

KEY_COOKIE = "filer-gate-key"


def _set_cookies(response) -> list[str]:
    return response.headers.get_list("set-cookie")


def _cookie_value(set_cookie: str) -> str:
    return set_cookie.split(";", 1)[0].partition("=")[2]


def _login_cookie(response) -> str:
    for cookie in _set_cookies(response):
        if cookie.startswith(f"{KEY_COOKIE}="):
            return _cookie_value(cookie)
    raise AssertionError(f"no {KEY_COOKIE} cookie in response")


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------


async def test_login_page_renders_with_the_branding_bar_and_a_password_field(gate):
    client, _ = gate(branding_enabled=True)
    response = await client.get("/__gate/login")
    assert response.status_code == 200
    assert 'id="filer-gate-bar"' in response.text, "the page must look like the product"
    assert "HPE Private Cloud AI" in response.text
    assert 'type="password"' in response.text
    assert 'name="key"' in response.text
    assert 'name="next"' in response.text
    assert 'action="/__gate/login"' in response.text


async def test_login_page_needs_no_authentication(gate):
    """It IS the way in: reaching it must never require a credential."""
    client, _ = gate()
    assert (await client.get("/__gate/login", headers=HTML_NAV)).status_code == 200


async def test_login_page_without_branding_has_no_bar(gate):
    client, _ = gate()
    response = await client.get("/__gate/login")
    assert response.status_code == 200
    assert "filer-gate-bar" not in response.text
    assert 'type="password"' in response.text


async def test_login_page_uses_the_configured_accent(gate):
    client, _ = gate(branding_enabled=True, branding_accent="#123456")
    assert "#123456" in (await client.get("/__gate/login")).text


async def test_login_page_escapes_a_hostile_next_value(gate):
    client, _ = gate()
    response = await client.get("/__gate/login?next=/%22%3E%3Cscript%3Ealert(1)%3C/script%3E")
    assert response.status_code == 200
    assert "<script>" not in response.text
    assert "&lt;script&gt;" in response.text


# ---------------------------------------------------------------------------
# POST — success and failure
# ---------------------------------------------------------------------------


async def test_wrong_key_is_401_with_an_error_and_no_cookie(gate):
    client, _ = gate()
    response = await client.post("/__gate/login", data={"key": "not-the-key", "next": "/dir/buckets/"})
    assert response.status_code == 401
    assert "not accepted" in response.text
    assert _set_cookies(response) == [], "a failed sign-in must never plant a cookie"
    assert response.headers.get("www-authenticate") is None, "no Basic dialog on the form page"


async def test_right_key_is_303_and_sets_the_httponly_cookie(gate):
    client, _ = gate()
    response = await client.post("/__gate/login", data={"key": "admin-secret-key", "next": "/dir/buckets/"})
    assert response.status_code == 303
    assert response.headers["location"] == "/dir/buckets/"
    cookie = next(item for item in _set_cookies(response) if item.startswith(f"{KEY_COOKIE}="))
    assert "HttpOnly" in cookie
    assert "SameSite=Lax" in cookie
    assert "Path=/" in cookie
    assert "Max-Age=43200" in cookie
    assert "Secure" in cookie
    assert _cookie_value(cookie) == "admin-secret-key"


async def test_the_cookie_authenticates_a_proxied_request(gate, filer):
    """The whole point: no Authorization header, no Basic dialog, still in."""
    client, _ = gate()
    login = await client.post("/__gate/login", data={"key": "admin-secret-key"})
    token = _login_cookie(login)
    client.cookies.clear()

    proxied = await client.get("/dir/buckets/", headers={"cookie": f"{KEY_COOKIE}={token}"})
    assert proxied.status_code == 200
    assert filer.last_request["path"] == "/dir/buckets/"
    assert "authorization" not in filer.last_request["headers"]

    status = await client.get("/__gate/status", headers={"cookie": f"{KEY_COOKIE}={token}"})
    assert status.status_code == 200
    assert status.json()["method"] == "admin-key-cookie"
    assert status.json()["identity"] == "admin"
    assert "admin-secret-key" not in status.text


async def test_the_login_cookie_is_never_forwarded_to_the_filer(gate, filer):
    client, _ = gate()
    login = await client.post("/__gate/login", data={"key": "admin-secret-key"})
    token = _login_cookie(login)
    client.cookies.clear()

    await client.get("/echo", headers={"cookie": f"{KEY_COOKIE}={token}; other=keep-me"})
    forwarded = filer.last_request["headers"]
    assert KEY_COOKIE not in forwarded.get("cookie", "")
    assert forwarded["cookie"] == "other=keep-me"


async def test_absent_or_wrong_cookie_is_not_a_credential(gate):
    client, _ = gate()
    for headers in (
        {"accept": "*/*"},
        {"accept": "*/*", "cookie": f"{KEY_COOKIE}=not-the-key"},
        {"accept": "*/*", "cookie": f"{KEY_COOKIE}="},
    ):
        response = await client.get("/", headers=headers)
        assert response.status_code == 401, headers
        assert response.headers["www-authenticate"] == 'Basic realm="SeaweedFS"'


async def test_cookie_stops_working_when_the_key_rotates(gate, tmp_path):
    """The cookie carries the key, so rotation revokes every session."""
    path = tmp_path / "admin-key"
    path.write_text("first-key\n", encoding="utf-8")
    client, _ = gate(admin_key="", admin_key_file=str(path))

    login = await client.post("/__gate/login", data={"key": "first-key"})
    token = _login_cookie(login)
    client.cookies.clear()
    headers = {"accept": "*/*", "cookie": f"{KEY_COOKIE}={token}"}
    assert (await client.get("/", headers=headers)).status_code == 200

    path.write_text("rotated-key\n", encoding="utf-8")
    assert (await client.get("/", headers=headers)).status_code == 401


async def test_a_key_with_cookie_illegal_characters_round_trips(gate, tmp_path):
    """The cookie value is percent-encoded, so ``;``/space/+ cannot break it."""
    weird = "k;ey with space+plus"
    path = tmp_path / "admin-key"
    path.write_text(weird + "\n", encoding="utf-8")
    client, _ = gate(admin_key="", admin_key_file=str(path))

    response = await client.post("/__gate/login", data={"key": weird})
    assert response.status_code == 303
    cookie = next(item for item in _set_cookies(response) if item.startswith(f"{KEY_COOKIE}="))
    assert ";" not in _cookie_value(cookie)
    client.cookies.clear()
    assert (await client.get("/", headers={"cookie": f"{KEY_COOKIE}={_cookie_value(cookie)}"})).status_code == 200


async def test_a_non_urlencoded_body_is_rejected(gate):
    client, _ = gate()
    response = await client.post(
        "/__gate/login",
        content=b'{"key": "admin-secret-key"}',
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 401


async def test_an_oversized_form_body_is_rejected(gate):
    client, _ = gate()
    response = await client.post(
        "/__gate/login",
        content=b"key=" + b"x" * 20_000,
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 401


async def test_the_submitted_value_is_never_logged(gate, caplog):
    caplog.set_level(logging.DEBUG)
    client, _ = gate()
    await client.post("/__gate/login", data={"key": "super-secret-wrong-value"})
    assert "super-secret-wrong-value" not in caplog.text


# ---------------------------------------------------------------------------
# next= must stay local (open-redirect guard)
# ---------------------------------------------------------------------------


async def test_next_is_honoured(gate):
    client, _ = gate()
    for target in ("/", "/dir/buckets/", "/dir/list?limit=5&path=%2Fdeep"):
        response = await client.post("/__gate/login", data={"key": "admin-secret-key", "next": target})
        assert response.status_code == 303
        assert response.headers["location"] == target
        client.cookies.clear()


@pytest.mark.parametrize(
    "hostile",
    [
        "//evil.test/steal",
        "https://evil.test/steal",
        "http://evil.test",
        r"/\evil.test",
        "evil.test",
        "/\t//evil.test",
        "",
    ],
)
async def test_hostile_next_values_fall_back_to_root(gate, hostile):
    client, _ = gate()
    response = await client.post("/__gate/login", data={"key": "admin-secret-key", "next": hostile})
    assert response.status_code == 303
    assert response.headers["location"] == "/", hostile


async def test_a_hostile_next_on_the_get_page_is_not_reflected_as_a_link(gate, oidc, oidc_gate):
    client, _ = oidc_gate()
    response = await client.get("/__gate/login?next=//evil.test/steal")
    assert response.status_code == 200
    assert "//evil.test" not in response.text
    assert 'href="/oauth/login?next=/"' in response.text


# ---------------------------------------------------------------------------
# Browser UX vs API clients
# ---------------------------------------------------------------------------


async def test_html_navigation_redirects_to_the_login_page(gate):
    client, _ = gate()
    response = await client.get("/dir/buckets/", headers=HTML_NAV)
    assert response.status_code == 302
    assert response.headers["location"] == "/__gate/login?next=/dir/buckets/"

    response = await client.get("/dir/list?limit=5", headers=HTML_NAV)
    assert response.headers["location"] == "/__gate/login?next=/dir/list%3Flimit%3D5"


async def test_head_navigation_redirects_too(gate):
    client, _ = gate()
    response = await client.head("/", headers=HTML_NAV)
    assert response.status_code == 302
    assert response.headers["location"] == "/__gate/login?next=/"


async def test_non_html_gets_keep_the_401_and_basic_challenge(gate):
    """curl, probes, fetch() and scripts must see EXACTLY today's contract."""
    client, _ = gate()
    for accept in ("*/*", "application/json", "text/plain", "application/xml"):
        response = await client.get("/", headers={"accept": accept})
        assert response.status_code == 401, accept
        assert response.headers["www-authenticate"] == 'Basic realm="SeaweedFS"', accept


async def test_non_get_navigations_keep_the_401(gate):
    client, _ = gate()
    response = await client.post("/upload", content=b"x", headers=HTML_NAV)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Basic realm="SeaweedFS"'


async def test_api_paths_never_redirect_a_browser(gate):
    client, _ = gate()
    response = await client.get("/__gate/status", headers=HTML_NAV)
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/json")


# ---------------------------------------------------------------------------
# Logout, env knobs, fail-closed, oidc mode
# ---------------------------------------------------------------------------


async def test_logout_clears_the_key_cookie(gate):
    client, _ = gate()
    for path in ("/__gate/logout", "/oauth/logout"):
        response = await client.get(path)
        assert response.status_code == 302
        cookies = _set_cookies(response)
        key = [item for item in cookies if item.startswith(f"{KEY_COOKIE}=;")]
        assert len(key) == 1, path
        assert "Max-Age=0" in key[0]
        assert "HttpOnly" in key[0]
        assert "SameSite=Lax" in key[0]
        assert "Secure" in key[0], "cleared with the same attributes it was set with"


async def test_cookie_env_knobs_are_honoured(gate):
    client, _ = gate(key_cookie_name="my-gate-key", key_cookie_max_age=120, key_cookie_secure=False)
    response = await client.post("/__gate/login", data={"key": "admin-secret-key"})
    assert response.status_code == 303
    cookie = next(item for item in _set_cookies(response) if item.startswith("my-gate-key="))
    assert "Max-Age=120" in cookie
    assert "Secure" not in cookie
    client.cookies.clear()
    authed = await client.get("/", headers={"cookie": f"my-gate-key={_cookie_value(cookie)}"})
    assert authed.status_code == 200


async def test_an_unconfigured_gate_answers_the_login_page_with_503(gate):
    client, _ = gate(admin_key="")
    assert (await client.get("/__gate/login")).status_code == 503
    assert (await client.post("/__gate/login", data={"key": "anything"})).status_code == 503


async def test_oidc_mode_offers_both_the_sso_button_and_the_admin_key(oidc, oidc_gate):
    """SSO is the normal way in; the admin key is the break-glass path, SAME page.

    2026-12-01: the page used to show the SSO button ALONE, so when the token
    exchange broke every visitor was locked out with no alternative.
    """
    client, _ = oidc_gate()
    response = await client.get("/__gate/login?next=/dir/buckets/")
    assert response.status_code == 200
    assert "Sign in with SSO" in response.text
    assert 'href="/oauth/login?next=/dir/buckets/"' in response.text
    assert 'type="password"' in response.text
    assert "Use the admin key instead" in response.text
    # SSO first: it is the primary path, the key form is folded under it.
    assert response.text.index("Sign in with SSO") < response.text.index('type="password"')


async def test_oidc_mode_without_an_admin_key_offers_only_sso(oidc, oidc_gate):
    client, _ = oidc_gate(admin_key="")
    page = (await client.get("/__gate/login")).text
    assert "Sign in with SSO" in page
    assert 'type="password"' not in page


async def test_an_inert_sso_block_falls_back_to_the_admin_key(oidc, oidc_gate, monkeypatch):
    """A half-filled oidc block must not leave a dead button as the only way in."""
    monkeypatch.delenv("OIDC_SSO_CLIENT_SECRET", raising=False)
    client, _ = oidc_gate()
    page = (await client.get("/__gate/login")).text
    assert "Sign in with SSO" not in page
    assert 'type="password"' in page


async def test_a_key_post_with_no_configured_key_is_401_without_a_cookie(oidc, oidc_gate):
    client, _ = oidc_gate(admin_key="")
    response = await client.post("/__gate/login", data={"key": "anything"})
    assert response.status_code == 401
    assert _set_cookies(response) == []
    assert "does not accept an admin key" in response.text


async def test_a_failed_sso_attempt_comes_back_to_the_page_with_a_reason(oidc, oidc_gate):
    """The 2026-12-01 report: a dead button dropped the user on /?sso=error.

    The callback used to redirect to /?sso=error, which the middleware bounced
    to /__gate/login?next=/%3Fsso%3Derror - a page that explained nothing and
    carried a junk next.  It must now land on the page WITH the reason and the
    real target, and still offer both ways in.
    """
    client, _ = oidc_gate()
    response = await client.get("/__gate/login?sso=error&next=/dir/buckets/")
    assert response.status_code == 200
    assert "did not complete" in response.text
    assert "Sign in with SSO" in response.text, "retrying must stay possible"
    assert 'type="password"' in response.text, "the break-glass path must stay possible"
    assert 'value="/dir/buckets/"' in response.text, "the target survives"


async def test_the_button_label_cannot_be_repainted_by_the_theme_css(gate):
    """The theme payload styles the FILER's markup with a{color:var(--accent)!important}.

    Without an !important class rule of its own the button label rendered in the
    accent colour ON the accent background - an unreadable button in both themes
    (reported 2026-12-01).
    """
    client, _ = gate(branding_enabled=True, branding_theme="auto")
    page = (await client.get("/__gate/login")).text
    assert "a{color:var(--accent)!important}" in page, "the conflicting rule must be present"
    assert "text-decoration:none;color:#fff!important" in page, "the button rule must win on specificity"


async def test_oidc_mode_browser_navigation_goes_through_the_gate_login_page(oidc, oidc_gate):
    client, _ = oidc_gate()
    response = await client.get("/dir/x", headers=HTML_NAV)
    assert response.status_code == 302
    assert response.headers["location"] == "/__gate/login?next=/dir/x"


async def test_oidc_mode_accepts_the_key_cookie_as_break_glass(oidc, oidc_gate):
    client, _ = oidc_gate()
    login = await client.post("/__gate/login", data={"key": "admin-secret-key"})
    assert login.status_code == 303
    token = _login_cookie(login)
    client.cookies.clear()
    response = await client.get("/", headers={"cookie": f"{KEY_COOKIE}={token}"})
    assert response.status_code == 200

async def test_submitted_key_is_whitespace_tolerant(gate):
    """A pasted key carries the newline that ended the command's output."""
    client, _ = gate()
    for noisy in ("admin-secret-key\n", "  admin-secret-key  ", "\tadmin-secret-key\r\n"):
        login = await client.post("/__gate/login", data={"key": noisy, "next": "/"})
        assert login.status_code == 303, noisy
        assert "set-cookie" in login.headers


async def test_internal_whitespace_is_still_rejected(gate):
    """Stripping is edges-only: it must not turn a wrong key into a right one."""
    client, _ = gate()
    login = await client.post("/__gate/login", data={"key": "admin secret key", "next": "/"})
    assert login.status_code == 401

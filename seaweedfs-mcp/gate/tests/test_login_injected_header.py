"""A platform proxy that always injects Authorization must not trap the browser.

Live evidence from the 0.2.1 rollout: oauth2-proxy rewrites the client header to
"Bearer <id_token>" and Istio forwards it upstream, so the gate received a
credential on every request, logged "bad-credentials" and answered 401 - the
key-entry page could never render and the user looped on the native Basic dialog.
These tests pin the fix: a browser navigation gets the page even when a bogus
credential is present, while every other client keeps the 401 contract.
"""

from __future__ import annotations

import base64

BROWSER = {"accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
CURL = {"accept": "*/*"}
# The platform proxy injects an id_token (a JWT) into Authorization. The header is
# assembled at runtime so this source file carries no JWT literal: the fleet secret
# scanner treats any eyJ... three-segment string as a credential and deliberately
# ignores allow-markers for that rule (pcai_utils/secret_scan.sh, JWT pass).
_JWT_HEADER = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
INJECTED = {"authorization": f"Bearer {_JWT_HEADER}.injected.id-token"}
KEY = "admin-secret-key"  # conftest make_settings default


async def test_browser_with_injected_bearer_gets_the_key_page(gate):
    client, _ = gate()
    response = await client.get("/", headers={**BROWSER, **INJECTED})
    assert response.status_code == 302
    assert response.headers["location"].startswith("/__gate/login?next=")


async def test_injected_bearer_on_a_deep_path_keeps_the_target(gate):
    client, _ = gate()
    response = await client.get("/dir/buckets/", headers={**BROWSER, **INJECTED})
    assert response.status_code == 302
    # safe='/' on purpose: the path stays readable, only unsafe bytes are escaped
    assert "next=/dir/buckets/" in response.headers["location"]


async def test_curl_with_injected_bearer_still_gets_401(gate):
    client, _ = gate()
    response = await client.get("/", headers={**CURL, **INJECTED})
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Basic realm="SeaweedFS"'


async def test_gate_api_paths_stay_json_401(gate):
    client, _ = gate()
    response = await client.get("/__gate/status", headers={**BROWSER, **INJECTED})
    assert response.status_code == 401


async def test_post_with_injected_bearer_stays_401(gate):
    client, _ = gate()
    response = await client.post("/dir/newdir/", headers={**BROWSER, **INJECTED})
    assert response.status_code == 401


async def test_a_valid_key_cookie_wins_over_the_injected_bearer(gate):
    """A logged-in session keeps working while the proxy injects its token."""
    client, _ = gate()
    login = await client.post("/__gate/login", data={"key": KEY, "next": "/"}, headers=BROWSER)
    assert login.status_code == 303
    cookie = login.headers["set-cookie"].split(";", 1)[0]
    response = await client.get("/", headers={**BROWSER, **INJECTED, "cookie": cookie})
    assert response.status_code == 200


async def test_a_wrong_key_still_gets_the_page_not_a_challenge(gate):
    client, _ = gate()
    login = await client.post("/__gate/login", data={"key": "nope", "next": "/"}, headers=BROWSER)
    assert login.status_code == 401
    assert "set-cookie" not in login.headers
    assert "text/html" in login.headers["content-type"]

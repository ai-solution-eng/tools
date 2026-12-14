"""
Identify the signed-in user from the headers PCAI's Istio gateway / oauth2-proxy add to each request.

Behind PCAI, the AuthorizationPolicy sends every request through oauth2-proxy (ext_authz). After
login, the request reaching the app usually carries one or more of:
  - X-Auth-Request-Email / X-Auth-Request-User / X-Auth-Request-Preferred-Username
  - X-Forwarded-Email / X-Forwarded-User / X-Forwarded-Preferred-Username
  - Authorization: Bearer <Keycloak JWT>   (or X-Auth-Request-Access-Token)
Which ones appear depends on how oauth2-proxy and the ext_authz provider are configured, so this
module checks all of them, header names first, then the JWT's claims.

The JWT is decoded WITHOUT signature verification — only to display who is signed in. The gateway
already authenticated the request; nothing here is used for access control.
"""

from __future__ import annotations

import base64
import json
from typing import Mapping

USER_HEADERS = (
    "x-auth-request-preferred-username",
    "x-forwarded-preferred-username",
    "x-auth-request-user",
    "x-forwarded-user",
)
EMAIL_HEADERS = ("x-auth-request-email", "x-forwarded-email")
TOKEN_HEADERS = ("authorization", "x-auth-request-access-token", "x-forwarded-access-token")

# Never show these values in the debug view
SECRET_HEADERS = {"authorization", "cookie", "x-auth-request-access-token", "x-forwarded-access-token"}


def _lower(headers: Mapping[str, str] | None) -> dict[str, str]:
    return {str(k).lower(): str(v) for k, v in (headers or {}).items()}


def decode_jwt_claims(token: str) -> dict:
    """Return the payload of a JWT (no signature check), or {} if it isn't one."""
    token = token.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        return json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, json.JSONDecodeError):
        return {}


def get_user(headers: Mapping[str, str] | None) -> dict | None:
    """Return {'username', 'email', 'name', 'groups', 'source'} or None if no identity is present."""
    h = _lower(headers)

    username = next((h[k] for k in USER_HEADERS if h.get(k)), "")
    email = next((h[k] for k in EMAIL_HEADERS if h.get(k)), "")
    claims: dict = {}
    for k in TOKEN_HEADERS:
        if h.get(k):
            claims = decode_jwt_claims(h[k])
            if claims:
                break

    username = username or claims.get("preferred_username", "")
    email = email or claims.get("email", "")
    name = claims.get("name", "")
    groups = claims.get("groups", [])

    if not (username or email or name):
        return None
    return {
        "username": username or email.split("@")[0],
        "email": email,
        "name": name,
        "groups": groups if isinstance(groups, list) else [],
        "source": "headers" if (h.keys() & {*USER_HEADERS, *EMAIL_HEADERS}) else "jwt",
    }


def redacted(headers: Mapping[str, str] | None) -> dict[str, str]:
    """Headers safe to display: secrets masked, sorted by name."""
    out = {}
    for k, v in sorted(_lower(headers).items()):
        out[k] = f"<redacted, {len(v)} chars>" if k in SECRET_HEADERS else v
    return out

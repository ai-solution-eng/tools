"""Shared fixtures for the filer-gate suite.

Everything is hermetic: the upstream "filer" is a real Starlette app injected
through the gate's client factory (no monkeypatching, no sockets), and OIDC
tokens are minted with a locally generated RS256 key whose JWKS is seeded into
the vendored resolver's own cache — one test additionally serves it over a
loopback HTTP server to prove the real urllib fetch path works (the audited
module fetches with urllib, so httpx MockTransport cannot intercept it).
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import os
import time

# The vendored OIDC modules read PCAI_OIDC_ENV_PREFIX at IMPORT time.  The
# suite always exercises the UNPREFIXED fleet names, so any inherited
# configuration is scrubbed BEFORE filer_gate is imported below.
for _inherited in list(os.environ):
    if _inherited.startswith(("OIDC_", "RAG_OIDC_", "FILERGATE_", "GATE_")) or _inherited in (
        "PCAI_OIDC_ENV_PREFIX",
        "UPSTREAM_URL",
    ):
        os.environ.pop(_inherited, None)

import httpx  # noqa: E402  (imported after the env scrub above)
import jwt  # noqa: E402
import pytest  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.responses import (  # noqa: E402
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route  # noqa: E402

from filer_gate import oidc_identity, oidc_sso  # noqa: E402
from filer_gate.app import create_app  # noqa: E402
from filer_gate.auth import Authenticator  # noqa: E402
from filer_gate.config import Settings  # noqa: E402

#: Every HTTP method the fake filer answers (the gate must route them all).
ALL_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "PROPFIND"]

#: The page the fake filer serves (small, has a <body> tag).
HTML_PAGE = (
    b"<!doctype html><html><head><title>SeaweedFS filer</title></head>"
    b"<body><h1>SeaweedFS filer</h1><p>unbranded</p></body></html>"
)
GZIP_PAGE = gzip.compress(HTML_PAGE)
BIG_HTML = b"<html><body>" + b"x" * 8192 + b"</body></html>"
RANGE_BODY = b"0123456789"


def make_settings(**overrides) -> Settings:
    """Settings for a key-mode gate in front of the fake filer."""
    values = {
        "upstream_url": "http://filer.test",
        "auth_mode": "key",
        "admin_key": "admin-secret-key",
    }
    values.update(overrides)
    return Settings(**values)


def cookie_header(name: str, value: str) -> dict[str, str]:
    """A Cookie request header (httpx deprecates per-request ``cookies=``)."""
    return {"cookie": f"{name}={value}"}


def build_gate(
    settings: Settings, filer: FakeFiler, *, authenticator: Authenticator | None = None, client_factory=None
):
    """Build a gate client wired to *filer* through the app's client factory.

    No monkeypatching: the fake upstream enters through the SAME seam
    production uses (``upstream_client_factory``).
    """

    def default_factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=filer.app),
            base_url=settings.upstream_url,
            follow_redirects=False,
        )

    app = create_app(
        settings,
        upstream_client_factory=client_factory or default_factory,
        authenticator=authenticator,
    )
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://gate.test",
        follow_redirects=False,
    )
    return client, app


class FakeFiler:
    """A real Starlette app standing in for the SeaweedFS filer web UI."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.app = Starlette(
            routes=[
                Route("/", self._home, methods=["GET", "HEAD"]),
                Route("/plain", self._plain, methods=["GET"]),
                Route("/fragment.html", self._fragment, methods=["GET"]),
                Route("/gzip.html", self._gzip_page, methods=["GET"]),
                Route("/big.html", self._big_page, methods=["GET"]),
                Route("/stream.html", self._stream_page, methods=["GET"]),
                Route("/html-post", self._html_post, methods=["POST"]),
                Route("/hop", self._hop, methods=["GET"]),
                Route("/download", self._download, methods=["GET"]),
                Route("/redirect", self._redirect, methods=["GET"]),
                Route("/range", self._range, methods=["GET"]),
                Route("/status/{code:int}", self._status, methods=["GET"]),
                Route("/echo", self._echo, methods=ALL_METHODS),
                Route("/upload", self._upload, methods=["POST", "PUT", "PATCH"]),
                # The bucket browser (the identity policy's primary surface) and its
                # static assets: the fake filer must model them for the ACL tests,
                # otherwise an ALLOWED request would answer the router's 404 and be
                # indistinguishable from a gate denial.
                Route("/buckets/{path:path}", self._buckets, methods=ALL_METHODS),
                Route("/seaweedfsstatic/{path:path}", self._static, methods=["GET"]),
                Route("/dir/{path:path}", self._dir, methods=ALL_METHODS),
            ]
        )

    # -- recording ----------------------------------------------------------

    async def _record(self, request, **extra) -> dict:
        entry = {
            "method": request.method,
            "path": request.url.path,
            "query": request.url.query,
            "headers": request.headers,
            "raw_headers": list(request.headers.raw),
        }
        entry.update(extra)
        self.requests.append(entry)
        return entry

    @property
    def last_request(self) -> dict:
        assert self.requests, "the fake filer received no request"
        return self.requests[-1]

    # -- endpoints ----------------------------------------------------------

    async def _home(self, request):
        await self._record(request)
        return HTMLResponse(HTML_PAGE)

    async def _plain(self, request):
        await self._record(request)
        return PlainTextResponse("plain text body")

    async def _fragment(self, request):
        """HTML with no <body> tag (the bar is prepended in that case)."""
        await self._record(request)
        return HTMLResponse(b"<p>fragment without a body tag</p>")

    async def _gzip_page(self, request):
        await self._record(request)
        return Response(GZIP_PAGE, media_type="text/html", headers={"content-encoding": "gzip"})

    async def _big_page(self, request):
        await self._record(request)
        return HTMLResponse(BIG_HTML)

    async def _stream_page(self, request):
        await self._record(request)

        async def chunks():
            for start in range(0, len(BIG_HTML), 1024):
                yield BIG_HTML[start : start + 1024]

        return StreamingResponse(chunks(), media_type="text/html")

    async def _html_post(self, request):
        await self._record(request)
        return HTMLResponse(HTML_PAGE)

    async def _redirect(self, request):
        await self._record(request)
        return RedirectResponse("/", status_code=302)

    async def _hop(self, request):
        """Answer with hop-by-hop headers the gate must NOT forward."""
        await self._record(request)
        return Response(
            b"hop body",
            media_type="text/plain",
            headers={
                "connection": "keep-alive",
                "keep-alive": "timeout=5",
                "proxy-authenticate": "Basic",
                "x-keep": "yes",
            },
        )

    async def _download(self, request):
        """A 4 MiB streamed download (no single-shot body)."""
        await self._record(request)

        async def chunks():
            block = b"D" * (256 * 1024)
            for _ in range(16):
                yield block

        return StreamingResponse(chunks(), media_type="application/octet-stream")

    async def _range(self, request):
        await self._record(request)
        return Response(
            RANGE_BODY[2:6],
            status_code=206,
            media_type="application/octet-stream",
            headers={
                "content-range": f"bytes 2-5/{len(RANGE_BODY)}",
                "accept-ranges": "bytes",
                "etag": '"abc123"',
                "last-modified": "Wed, 21 Oct 2015 07:28:00 GMT",
            },
        )

    async def _status(self, request):
        code = int(request.path_params["code"])
        await self._record(request, status=code)
        return Response(b"upstream status body", status_code=code, media_type="text/plain")

    async def _echo(self, request):
        await self._record(request)
        return JSONResponse(
            {
                "method": request.method,
                "path": request.url.path,
                "query": request.url.query,
                "headers": {name: value for name, value in request.headers.items()},
            }
        )

    async def _upload(self, request):
        digest = hashlib.sha256()
        size = 0
        chunks = 0
        async for chunk in request.stream():
            chunks += 1
            size += len(chunk)
            digest.update(chunk)
        await self._record(request, size=size, sha256=digest.hexdigest(), chunks=chunks)
        return JSONResponse({"size": size, "sha256": digest.hexdigest(), "chunks": chunks})

    async def _buckets(self, request):
        """The bucket browser: any method, any bucket/prefix path."""
        await self._record(request)
        return HTMLResponse(HTML_PAGE)

    async def _static(self, request):
        """The filer's own static assets (CSS/JS behind the UI)."""
        await self._record(request)
        return PlainTextResponse("static asset")

    async def _dir(self, request):
        await self._record(request)
        return HTMLResponse(HTML_PAGE)


def jwk_for(private_key: rsa.RSAPrivateKey, kid: str) -> dict:
    """The RSA public JWK the vendored resolver parses (n/e base64url, no padding)."""
    numbers = private_key.public_key().public_numbers()

    def encode(value: int) -> str:
        raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    return {"kty": "RSA", "kid": kid, "use": "sig", "alg": "RS256", "n": encode(numbers.n), "e": encode(numbers.e)}


def seed_jwks(jwks_url: str, kid: str, private_key: rsa.RSAPrivateKey) -> None:
    """Seed the vendored resolver's own TTL cache with the test signing key.

    ``oidc_identity`` fetches the JWKS with urllib, so there is no httpx
    transport hook; seeding its cache exercises the REAL verification path
    (RS256 signature, iss/aud/exp, RFC 9068 typ) without a network.  A separate
    test serves the document over loopback to cover the fetch itself.
    """
    numbers = private_key.public_key().public_numbers()
    oidc_identity._jwks_cache.clear()
    oidc_identity._jwks_negative.clear()
    oidc_identity._forced_refetch_at.clear()
    oidc_identity._jwks_cache[jwks_url] = (time.time(), {kid: (numbers.n, numbers.e)})


class OidcHarness:
    """A self-contained OIDC deployment: env, signing key, JWKS, token minting."""

    issuer = "http://idp.test/realms/seaweedfs"
    audience = "filer-gate"
    jwks_url = "http://idp.test/realms/seaweedfs/protocol/openid-connect/certs"
    kid = "gate-test-key"
    admin_groups = ("seaweedfs-admins", "platform-ops")

    def __init__(self) -> None:
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.pem = self.private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        self._saved: tuple[dict, dict, dict] | None = None

    def install(self, monkeypatch) -> None:
        """Point the vendored modules at this harness (unprefixed fleet names)."""
        monkeypatch.setenv("OIDC_ENABLED", "1")
        monkeypatch.setenv("OIDC_ISSUER", self.issuer)
        monkeypatch.setenv("OIDC_AUDIENCE", self.audience)
        monkeypatch.setenv("OIDC_JWKS_URL", self.jwks_url)
        monkeypatch.setenv("OIDC_SSO_ENABLED", "1")
        monkeypatch.setenv("OIDC_SSO_CLIENT_ID", "filer-gate")
        monkeypatch.setenv("OIDC_SSO_CLIENT_SECRET", "test-client-secret")
        monkeypatch.setenv("OIDC_SSO_REDIRECT_URI", "http://gate.test/oauth/oidc/callback")
        # Explicit endpoints: provider_config() must never touch discovery here.
        monkeypatch.setenv("OIDC_SSO_AUTHORIZATION_ENDPOINT", "http://idp.test/auth")
        monkeypatch.setenv("OIDC_SSO_TOKEN_ENDPOINT", "http://idp.test/token")
        monkeypatch.setenv("GATE_OIDC_ADMIN_GROUPS", ",".join(self.admin_groups))
        monkeypatch.setenv("GATE_OIDC_GROUPS_CLAIM", "groups")
        self._saved = (
            dict(oidc_identity._jwks_cache),
            dict(oidc_identity._jwks_negative),
            dict(oidc_identity._forced_refetch_at),
        )
        seed_jwks(self.jwks_url, self.kid, self.private_key)

    def cleanup(self) -> None:
        oidc_identity._jwks_cache.clear()
        oidc_identity._jwks_negative.clear()
        oidc_identity._forced_refetch_at.clear()
        if self._saved is not None:
            cached, negative, forced = self._saved
            oidc_identity._jwks_cache.update(cached)
            oidc_identity._jwks_negative.update(negative)
            oidc_identity._forced_refetch_at.update(forced)

    def mint(
        self,
        *,
        groups=("seaweedfs-admins",),
        identity: str = "alice",
        typ: str = "at+jwt",
        exp_delta: int = 600,
        audience: str | None = None,
        issuer: str | None = None,
        kid: str | None = None,
        claims: dict | None = None,
    ) -> str:
        """Mint a REAL RS256 access token (pyjwt + the generated key)."""
        now = int(time.time())
        payload: dict = {
            "iss": issuer or self.issuer,
            "aud": audience or self.audience,
            "sub": identity,
            "preferred_username": identity,
            "iat": now,
            "exp": now + exp_delta,
        }
        if groups is not None:
            payload["groups"] = list(groups)
        if claims:
            payload.update(claims)
        return jwt.encode(
            payload,
            self.pem,
            algorithm="RS256",
            headers={"kid": kid or self.kid, "typ": typ},
        )

    def cookie(self, token: str) -> dict:
        """The cookie jar the gate's own session cookie name expects."""
        return {oidc_sso.cookie_name(): token}

    def cookie_header(self, token: str) -> dict[str, str]:
        """A Cookie request header (avoids httpx's deprecated per-request ``cookies=``)."""
        return {"cookie": f"{oidc_sso.cookie_name()}={token}"}


@pytest.fixture
def filer() -> FakeFiler:
    return FakeFiler()


@pytest.fixture
def settings_factory():
    return make_settings


@pytest.fixture
def gate(filer):
    """Factory: ``gate(**settings_overrides)`` → ``(client, app)``."""

    def build(**overrides):
        return build_gate(make_settings(**overrides), filer)

    return build


@pytest.fixture
def oidc(monkeypatch):
    harness = OidcHarness()
    harness.install(monkeypatch)
    yield harness
    harness.cleanup()


@pytest.fixture
def oidc_gate(oidc, filer):
    """Factory: ``oidc_gate(**settings_overrides)`` → ``(client, app)`` in oidc mode."""

    def build(**overrides):
        overrides.setdefault("auth_mode", "oidc")
        # Settings are built directly (not from env), so the allowlist the
        # harness exported has to be threaded through explicitly.
        overrides.setdefault("oidc_admin_groups", oidc.admin_groups)
        # The gate refuses to serve in oidc mode unless the audience is set
        # explicitly (the shared default "ua" is fail-closed).
        overrides.setdefault("oidc_audience", oidc.audience)
        return build_gate(make_settings(**overrides), filer)

    return build

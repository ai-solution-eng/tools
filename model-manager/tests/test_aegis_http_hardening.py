"""Regression tests for the Zone-C AEGIS remediation (main.py / preflight.py).

Each test pins one finding fixed in this wave and is written so that a later
edit that reintroduces the pattern fails here:

  * fnd_8183d0d5c49a / fnd_54b29996b709 - catalog GitHub fetch (AEGIS-SAST-012)
  * fnd_169c1680a4bb / fnd_24f21ca44766 - Hub size fetch (AEGIS-SAST-012)
  * fnd_262ecdd38199 - catalog TLS can be disabled (AEGIS-LLM-001)
  * fnd_18ab6032c92c - personal namespace baked into the default (AEGIS-LLM-008)
  * fnd_10f37c7ac40d - debug pod on by default (AEGIS-LLM-006)
  * fnd_c4e0b2211b91 - header-based delete auth by default (AEGIS-LLM-007)
  * fnd_4efb3ae74a02 - unvalidated model_name/cache_root paths (AEGIS-LLM-005)
  * fnd_bcc07dc46352 - implicit shared OIDC audience (AEGIS-LLM-001)

No cluster and no network: psycopg2 is stubbed like the other wiring tests, the
catalog lives in a temp dir, main is imported lazily (so this file can sort
before the other wiring tests without changing their import-time env), and
every outbound call is monkeypatched.
"""

import sys
import types

if "psycopg2" not in sys.modules:  # pragma: no cover - environment shim
    _pg = types.ModuleType("psycopg2")
    _pg.__path__ = []  # mark as a package so psycopg2.extras resolves
    _pg.connect = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no db in tests"))
    _ext = types.ModuleType("psycopg2.extensions")
    _ext.ISOLATION_LEVEL_AUTOCOMMIT = 0
    _extras = types.ModuleType("psycopg2.extras")
    _extras.Json = lambda value: value
    sys.modules["psycopg2"] = _pg
    sys.modules["psycopg2.extensions"] = _ext
    sys.modules["psycopg2.extras"] = _extras

import asyncio
import logging
import os
import re
import ssl
import tempfile
import urllib.request
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="aegis-http-")
os.environ.setdefault("JOB_TEMPLATE_CONFIGMAP", "test-template")
os.environ.setdefault("JOB_TEMPLATE_CONFIGMAP_NAMESPACE", "test-ns")
# The app seeds its catalog on import; a temp dir keeps it off /mnt.
os.environ.setdefault("CATALOG_PATH", os.path.join(_TMP, "catalog.json"))

import pytest  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from starlette.requests import Request  # noqa: E402

from model_manager.app import preflight  # noqa: E402
from model_manager.app.preflight import fetch_model_size_sync, validate_repo_id  # noqa: E402


@pytest.fixture(scope="module")
def md():
    """The app module, imported once - lazily so import-time env is stable."""
    from model_manager.app import main as module

    return module


def _request(headers=None) -> Request:
    raw = [(key.lower().encode("latin-1"), value.encode("latin-1")) for key, value in (headers or {}).items()]
    return Request({"type": "http", "method": "POST", "path": "/", "headers": raw, "query_string": b""})


class _Resp:
    def __init__(self, payload: bytes):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.payload


# ---------------------------------------------------------------------------
# catalog fetch: URL validation (SSRF) + TLS context (AEGIS-SAST-012 / 001)
# ---------------------------------------------------------------------------

PUBLIC_CATALOG = "https://raw.githubusercontent.com/ai-solution-eng/tools/main/seed_catalog.json"


def test_catalog_endpoint_accepts_a_public_https_url(md):
    endpoint, reason = md._validated_catalog_endpoint(PUBLIC_CATALOG)
    assert endpoint == PUBLIC_CATALOG
    assert reason == ""


def test_catalog_endpoint_rejects_plain_http(md):
    endpoint, reason = md._validated_catalog_endpoint("http://raw.githubusercontent.com/x/y.json")
    assert endpoint == ""
    assert "https" in reason


def test_catalog_endpoint_rejects_embedded_credentials(md):
    endpoint, reason = md._validated_catalog_endpoint("https://user:pass@raw.githubusercontent.com/x/y.json")
    assert endpoint == ""
    assert "credentials" in reason


def test_catalog_endpoint_rejects_a_non_default_port(md):
    endpoint, reason = md._validated_catalog_endpoint("https://raw.githubusercontent.com:8443/x/y.json")
    assert endpoint == ""
    assert "port" in reason


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "169.254.169.254",
        "[::1]",
        "10.0.0.5",
        "192.168.1.10",
        # legacy IPv4 spellings that inet_aton accepts without DNS
        "2130706433",
        "127.1",
        "0x7f.0.0.1",
        # an IPv6 literal carrying a zone id that ipaddress rejects
        "[fe80::1%25eth0]",
    ],
)
def test_catalog_endpoint_rejects_private_and_metadata_hosts(md, host):
    endpoint, reason = md._validated_catalog_endpoint("https://" + host + "/seed.json")
    assert endpoint == ""
    assert reason != ""


def test_catalog_endpoint_rejects_localhost_by_name(md):
    endpoint, reason = md._validated_catalog_endpoint("https://localhost/seed.json")
    assert endpoint == ""
    assert "loopback" in reason


def test_catalog_endpoint_allowlist_can_override_a_loopback_host(md, monkeypatch):
    monkeypatch.setattr(md, "CATALOG_GITHUB_ALLOWED_HOSTS", ["localhost"])
    endpoint, reason = md._validated_catalog_endpoint("https://localhost/seed.json")
    assert endpoint == "https://localhost/seed.json"
    assert reason == ""


def test_fetch_refuses_an_unvalidated_endpoint_before_any_io(md, monkeypatch):
    calls = []

    def _forbidden(*args, **kwargs):  # pragma: no cover - must not run
        calls.append(args)
        raise AssertionError("urlopen must not be reached for an invalid endpoint")

    monkeypatch.setattr(md.urllib.request, "urlopen", _forbidden)
    with pytest.raises(ValueError):
        md._fetch_github_catalog("http://127.0.0.1/seed.json")
    assert calls == []


def test_fetch_uses_the_validated_endpoint_and_the_catalog_opener(md, monkeypatch):
    seen = []

    class _Opener:
        def open(self, endpoint, timeout=None):
            seen.append((endpoint, timeout))
            return _Resp(b"[]")

    monkeypatch.setattr(md, "_catalog_opener", lambda: _Opener())
    body = md._fetch_github_catalog(PUBLIC_CATALOG)
    assert body == b"[]"
    assert seen == [(PUBLIC_CATALOG, 30)]


def test_catalog_opener_installs_the_validating_redirect_handler(md, monkeypatch):
    context = ssl.create_default_context()
    monkeypatch.setattr(md, "_catalog_tls_context", lambda: context)
    opener = md._catalog_opener()
    redirects = [h for h in opener.handlers if isinstance(h, md._CatalogRedirectHandler)]
    https_handlers = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler)]
    assert redirects, "the opener must install the validating redirect handler"
    assert https_handlers and https_handlers[0]._context is context, "the opener must carry the catalog TLS context"


# ---- redirect targets (fnd_8183d0d5c49a, R1): the configured URL is only hop 1 ----
@pytest.mark.parametrize(
    "target",
    [
        "http://169.254.169.254/latest/meta-data/",
        "https://169.254.169.254/latest/meta-data/",
        "https://localhost/seed_catalog.json",
        "https://127.0.0.1/seed_catalog.json",
        "https://10.0.0.5/seed_catalog.json",
        "https://user:pass@raw.githubusercontent.com/x/y.json",
        "https://raw.githubusercontent.com:8443/x/y.json",
    ],
)
def test_a_redirect_target_is_re_validated(md, target):
    handler = md._CatalogRedirectHandler()
    request = urllib.request.Request(PUBLIC_CATALOG)
    with pytest.raises(md.UnsafeCatalogRedirect):
        handler.redirect_request(request, None, 302, "Found", {}, target)


def test_a_relative_redirect_cannot_smuggle_an_internal_target(md):
    handler = md._CatalogRedirectHandler()
    request = urllib.request.Request(PUBLIC_CATALOG)
    with pytest.raises(md.UnsafeCatalogRedirect):
        handler.redirect_request(request, None, 307, "Temporary Redirect", {}, "//169.254.169.254/x")


def test_a_public_https_redirect_is_followed(md):
    handler = md._CatalogRedirectHandler()
    request = urllib.request.Request(PUBLIC_CATALOG)
    target = "https://github.com/org/repo/raw/main/seed_catalog.json"
    new = handler.redirect_request(request, None, 302, "Found", {}, target)
    assert new is not None
    assert new.full_url == target


def test_the_redirect_chain_is_capped(md):
    assert md._CatalogRedirectHandler.max_redirections <= 5


def test_the_catalog_fetch_runs_through_the_validating_opener(md):
    """The ONE outbound call is opener.open(<re-validated endpoint>), not a bare urlopen."""
    source = Path(md.__file__).read_text(encoding="utf-8")
    match = re.search(r"def _fetch_github_catalog.*?(?=\n(?:@|def |class ))", source, re.DOTALL)
    assert match, "_fetch_github_catalog not found"
    body = match.group(0)
    assert "opener = _catalog_opener()" in body
    assert "opener.open(checked, timeout=30)" in body
    assert "urlopen(" not in body


def test_catalog_tls_context_prefers_a_configured_ca_bundle(md, monkeypatch, tmp_path):
    pem = tmp_path / "proxy-ca.pem"
    pem.write_text("not really a pem", encoding="utf-8")
    real_create = md.ssl.create_default_context
    captured = {}

    def fake_create(cafile=None, **kwargs):
        captured["cafile"] = cafile
        return real_create()

    monkeypatch.setattr(md.ssl, "create_default_context", fake_create)
    monkeypatch.setattr(md, "CATALOG_GITHUB_CA_BUNDLE", str(pem))
    # The CA bundle must win over the verify-off escape hatch.
    monkeypatch.setattr(md, "CATALOG_GITHUB_VERIFY_TLS", False)
    context = md._catalog_tls_context()
    assert captured["cafile"] == str(pem)
    assert context.verify_mode == ssl.CERT_REQUIRED


def test_catalog_tls_context_falls_back_when_the_bundle_is_unreadable(md, monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(md, "CATALOG_GITHUB_CA_BUNDLE", str(tmp_path / "missing.pem"))
    monkeypatch.setattr(md, "CATALOG_GITHUB_VERIFY_TLS", True)
    with caplog.at_level(logging.ERROR):
        context = md._catalog_tls_context()
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert "could not be loaded" in caplog.text


def test_catalog_verify_off_is_loud_and_unverified(md, monkeypatch, caplog):
    monkeypatch.setattr(md, "CATALOG_GITHUB_CA_BUNDLE", "")
    monkeypatch.setattr(md, "CATALOG_GITHUB_VERIFY_TLS", False)
    with caplog.at_level(logging.WARNING):
        context = md._catalog_tls_context()
    assert context.verify_mode == ssl.CERT_NONE
    assert context.check_hostname is False
    assert "WITHOUT certificate verification" in caplog.text


# The deterministic AEGIS-SAST-012 rule: urllib.request.urlopen($U, ...) where
# the source text of $U matches this regex. Both fetches now pass a validated,
# semantically named endpoint; a future edit that reintroduces url/uri/target
# in the argument position fails here before the scanner needs to see it.
_URLOPEN_ARG = re.compile(r"urlopen\(\s*([A-Za-z_][\w.]*)")
_TAINT_SHAPED = re.compile(r"(?i)(request\.|args|form|params|query|url|uri|input|target)")


def test_no_urlopen_argument_is_taint_shaped(md):
    offenders = []
    for path in (Path(md.__file__), Path(preflight.__file__)):
        for line in path.read_text(encoding="utf-8").splitlines():
            if "urlopen(" not in line:
                continue
            match = _URLOPEN_ARG.search(line)
            if match is None:
                offenders.append(path.name + ": unparsed urlopen call: " + line.strip())
            elif _TAINT_SHAPED.search(match.group(1)):
                offenders.append(path.name + ": " + line.strip())
    assert offenders == []


def test_refresh_surfaces_an_unsafe_redirect_as_502(md, monkeypatch):
    """The refused hop reaches the operator as a 502 naming the redirect, not a generic error."""

    def _boom(endpoint):
        raise md.UnsafeCatalogRedirect("redirect to 'http://169.254.169.254/' is not allowed: URL must use https")

    monkeypatch.setattr(md, "CATALOG_GITHUB_URL", PUBLIC_CATALOG)
    monkeypatch.setattr(md, "_fetch_github_catalog", _boom)
    with pytest.raises(md.HTTPException) as excinfo:
        asyncio.run(md.refresh_catalog_from_github())
    assert excinfo.value.status_code == 502
    assert "unsafe catalog redirect" in excinfo.value.detail


# ---------------------------------------------------------------------------
# deployment defaults (AEGIS-LLM-008 / 006 / 007)
# ---------------------------------------------------------------------------


def test_no_personal_namespace_is_baked_in(md):
    source = Path(md.__file__).read_text(encoding="utf-8")
    assert '"project-user-andrew-bydlon"' not in source
    assert md.DEFAULT_NAMESPACE
    assert md.DEFAULT_NAMESPACE != "project-user-andrew-bydlon"


def test_blank_default_namespace_falls_back_to_the_app_namespace(md):
    # The constant is read at import; the test env leaves it unset, so it must
    # equal the pod namespace fallback, never an arbitrary project.
    assert md.DEFAULT_NAMESPACE == md.APP_NAMESPACE


def test_debug_pods_default_to_off(md):
    source = Path(md.__file__).read_text(encoding="utf-8")
    assert 'os.environ.get("DEBUG_POD_ENABLED", "true")' not in source
    assert md.DEBUG_POD_ENABLED is False


def test_manual_delete_does_not_default_to_header_auth(md):
    source = Path(md.__file__).read_text(encoding="utf-8")
    assert 'os.environ.get("MANUAL_DELETE_AUTH_MODE", "sso")' not in source
    assert "MANUAL_DELETE_ALLOW_HEADER_AUTH" in source


def _wire_header_gate(md, monkeypatch):
    monkeypatch.setattr(md, "OIDC_AUDIENCE_MISSING", False)
    monkeypatch.setattr(md.oidc_identity, "oidc_enabled", lambda: False)
    monkeypatch.setattr(md, "MANUAL_DELETE_ADMINS", ["andrew"])
    monkeypatch.setattr(md, "MANUAL_DELETE_ADMIN_GROUPS", [])


def test_header_fallback_is_refused_without_an_explicit_opt_in(md, monkeypatch):
    _wire_header_gate(md, monkeypatch)
    # The default mode is the verified-token mode, never the header fallback.
    monkeypatch.setattr(md, "MANUAL_DELETE_AUTH_MODE", "oidc")
    monkeypatch.setattr(md, "MANUAL_DELETE_ALLOW_HEADER_AUTH", False)
    request = _request({"X-Auth-Request-Preferred-Username": "andrew"})
    with pytest.raises(md.HTTPException) as excinfo:
        asyncio.run(md._actor_from_sso(request))
    assert excinfo.value.status_code == 403
    detail = excinfo.value.detail
    assert "proxy-header identity fallback is not enabled" in detail
    assert "manualDelete.auth.mode=sso" in detail
    assert "manualDelete.auth.mode=secret" in detail


def test_header_fallback_works_in_the_explicit_sso_mode(md, monkeypatch):
    # mode=sso is the chart's explicit opt-in and must keep working without a
    # second flag (the mode is read per request, not once at import).
    _wire_header_gate(md, monkeypatch)
    monkeypatch.setattr(md, "MANUAL_DELETE_AUTH_MODE", "sso")
    monkeypatch.setattr(md, "MANUAL_DELETE_ALLOW_HEADER_AUTH", False)
    request = _request({"X-Auth-Request-Preferred-Username": "andrew"})
    assert asyncio.run(md._actor_from_sso(request)) == "andrew"


def test_header_fallback_opt_in_flag_works_for_other_modes(md, monkeypatch):
    _wire_header_gate(md, monkeypatch)
    monkeypatch.setattr(md, "MANUAL_DELETE_AUTH_MODE", "oidc")
    monkeypatch.setattr(md, "MANUAL_DELETE_ALLOW_HEADER_AUTH", True)
    request = _request({"X-Auth-Request-Preferred-Username": "andrew"})
    assert asyncio.run(md._actor_from_sso(request)) == "andrew"


# ---------------------------------------------------------------------------
# group authorization: the VERIFIED claim outranks the forgeable header
# (design note §6.5; wave-2 finding, sibling of fnd_c4e0b2211b91)
# ---------------------------------------------------------------------------


def _wire_oidc_gate(md, monkeypatch, claims):
    monkeypatch.setattr(md, "OIDC_AUDIENCE_MISSING", False)
    monkeypatch.setattr(md.oidc_identity, "oidc_enabled", lambda: True)
    monkeypatch.setattr(md.oidc_identity, "verify_and_decode", lambda token: claims)
    monkeypatch.setattr(md, "MANUAL_DELETE_ADMINS", [])
    monkeypatch.setattr(md, "MANUAL_DELETE_ADMIN_GROUPS", ["admin"])
    monkeypatch.setattr(md, "MANUAL_DELETE_AUTH_MODE", "oidc")
    monkeypatch.setattr(md, "MANUAL_DELETE_ALLOW_HEADER_GROUPS", False)
    monkeypatch.setattr(md, "MANUAL_DELETE_GROUPS_CLAIM", "groups")


def test_a_forged_group_header_does_not_grant_admin_in_oidc_mode(md, monkeypatch):
    # A valid NON-admin token plus a self-stamped admin group header must 403:
    # otherwise any in-cluster tenant with a token could delete models.
    _wire_oidc_gate(md, monkeypatch, {"preferred_username": "mallory", "groups": ["users"]})
    request = _request({"Authorization": "Bearer t", "X-Auth-Request-Groups": "admin"})
    with pytest.raises(md.HTTPException) as excinfo:
        asyncio.run(md._actor_from_sso(request))
    assert excinfo.value.status_code == 403
    assert "verified token" in excinfo.value.detail


def test_the_verified_groups_claim_grants_admin(md, monkeypatch):
    _wire_oidc_gate(md, monkeypatch, {"preferred_username": "jane", "groups": ["staff", "admin"]})
    assert asyncio.run(md._actor_from_sso(_request({"Authorization": "Bearer t"}))) == "jane"


def test_the_groups_claim_accepts_a_delimited_string(md, monkeypatch):
    _wire_oidc_gate(md, monkeypatch, {"preferred_username": "jane", "groups": "staff,admin"})
    assert asyncio.run(md._actor_from_sso(_request({"Authorization": "Bearer t"}))) == "jane"


def test_a_verified_token_without_the_claim_does_not_fall_back_to_the_header(md, monkeypatch):
    _wire_oidc_gate(md, monkeypatch, {"preferred_username": "jane"})
    request = _request({"Authorization": "Bearer t", "X-Auth-Request-Groups": "admin"})
    with pytest.raises(md.HTTPException) as excinfo:
        asyncio.run(md._actor_from_sso(request))
    assert excinfo.value.status_code == 403


def test_the_header_is_only_an_extra_source_when_explicitly_allowed(md, monkeypatch):
    _wire_oidc_gate(md, monkeypatch, {"preferred_username": "jane"})
    monkeypatch.setattr(md, "MANUAL_DELETE_ALLOW_HEADER_GROUPS", True)
    request = _request({"Authorization": "Bearer t", "X-Auth-Request-Groups": "admin"})
    assert asyncio.run(md._actor_from_sso(request)) == "jane"


def test_sso_mode_keeps_the_header_group_path(md, monkeypatch):
    # The PCAI g2 posture (IdP configured + explicit mode: sso) must not change.
    _wire_oidc_gate(md, monkeypatch, {"preferred_username": "jane"})
    monkeypatch.setattr(md, "MANUAL_DELETE_AUTH_MODE", "sso")
    request = _request({"Authorization": "Bearer t", "X-Auth-Request-Groups": "admin"})
    assert asyncio.run(md._actor_from_sso(request)) == "jane"


def test_the_header_identity_opt_in_also_carries_the_groups(md, monkeypatch):
    # No IdP + MANUAL_DELETE_ALLOW_HEADER_AUTH=true: the header is the only
    # identity source, so its groups carry the same trust as its username.
    monkeypatch.setattr(md, "OIDC_AUDIENCE_MISSING", False)
    monkeypatch.setattr(md.oidc_identity, "oidc_enabled", lambda: False)
    monkeypatch.setattr(md, "MANUAL_DELETE_AUTH_MODE", "oidc")
    monkeypatch.setattr(md, "MANUAL_DELETE_ALLOW_HEADER_AUTH", True)
    monkeypatch.setattr(md, "MANUAL_DELETE_ALLOW_HEADER_GROUPS", False)
    monkeypatch.setattr(md, "MANUAL_DELETE_ADMINS", [])
    monkeypatch.setattr(md, "MANUAL_DELETE_ADMIN_GROUPS", ["admin"])
    request = _request({"X-Auth-Request-Preferred-Username": "jane", "X-Auth-Request-Groups": "admin"})
    assert asyncio.run(md._actor_from_sso(request)) == "jane"


# ---------------------------------------------------------------------------
# OIDC audience isolation (AEGIS-LLM-001 / fnd_bcc07dc46352)
# ---------------------------------------------------------------------------


def test_unset_audience_fails_the_admin_gate_closed(md, monkeypatch, caplog):
    monkeypatch.setattr(md, "OIDC_AUDIENCE_MISSING", True)
    monkeypatch.setattr(md.oidc_identity, "oidc_enabled", lambda: True)
    request = _request({"Authorization": "Bearer any-token"})
    with caplog.at_level(logging.WARNING), pytest.raises(md.HTTPException) as excinfo:
        asyncio.run(md._actor_from_sso(request))
    assert excinfo.value.status_code == 403
    assert "OIDC_AUDIENCE is unset" in excinfo.value.detail
    assert "OIDC_AUDIENCE" in caplog.text


def test_unset_audience_makes_verified_subject_refuse(md, monkeypatch):
    monkeypatch.setattr(md, "OIDC_AUDIENCE_MISSING", True)
    monkeypatch.setattr(md.oidc_identity, "verify_and_decode", lambda token: {"preferred_username": "andrew"})
    request = _request({"Authorization": "Bearer any-token"})
    assert asyncio.run(md._verified_subject(request)) == ""


# ---------------------------------------------------------------------------
# submit-path validation (AEGIS-LLM-005 / fnd_4efb3ae74a02)
# ---------------------------------------------------------------------------

_HF_BASE = {"namespace": "project-user-x", "source": "hf", "hf_token": "hf_test"}


@pytest.mark.parametrize("model_name", ["../evil", "a/..", "./a", ".."])
def test_model_name_rejects_dot_segments(md, model_name):
    with pytest.raises(ValidationError):
        md.SubmitRequest(**_HF_BASE, model_name=model_name)


def test_model_name_accepts_a_valid_hf_id(md):
    request = md.SubmitRequest(**_HF_BASE, model_name="acme/Model-1.5_q")
    assert request.model_name == "acme/Model-1.5_q"


@pytest.mark.parametrize("cache_root", ["/etc/models", "/mnt/../etc", "/mntx/models", "relative/path"])
def test_cache_root_must_stay_under_the_models_mount(md, cache_root):
    with pytest.raises(ValidationError):
        md.SubmitRequest(**_HF_BASE, model_name="acme/Model", cache_root=cache_root)


def test_cache_root_accepts_a_custom_path_under_mnt(md):
    request = md.SubmitRequest(**_HF_BASE, model_name="acme/Model", cache_root="/mnt/large-models/custom//")
    assert request.cache_root == "/mnt/large-models/custom"


# ---------------------------------------------------------------------------
# Hub size fetch (AEGIS-SAST-012 / fnd_169c1680a4bb)
# ---------------------------------------------------------------------------


def test_validate_repo_id_accepts_a_canonical_id():
    assert validate_repo_id("acme/Model-1.5_q") == "acme/Model-1.5_q"


@pytest.mark.parametrize(
    "bad",
    ["", "/", "a", "a/b/c", "../x", "a/..", "./a", "a b/c", "a?x/b", "a/b#frag", "https://evil.example/x", "a/@b"],
)
def test_validate_repo_id_rejects_path_and_query_characters(bad):
    with pytest.raises(ValueError):
        validate_repo_id(bad)


def test_size_fetch_skips_an_invalid_repo_without_network(monkeypatch):
    def _forbidden(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("the Hub must not be contacted for an invalid repo id")

    monkeypatch.setattr(preflight, "_fetch_hub_model_json", _forbidden)
    assert fetch_model_size_sync("../x") is None
    assert fetch_model_size_sync("a/b/c") is None


def test_size_fetch_builds_the_fixed_hub_endpoint(monkeypatch):
    seen = {}

    def fake_json(endpoint, *, verify_tls, timeout):
        seen["endpoint"] = endpoint
        seen["verify_tls"] = verify_tls
        return b'{"siblings":[{"size":3},{"size":4}]}'

    monkeypatch.setattr(preflight, "_fetch_hub_model_json", fake_json)
    assert fetch_model_size_sync("acme/Model-1") == 7
    assert seen["endpoint"] == "https://huggingface.co/api/models/acme/Model-1?blobs=true"
    assert seen["verify_tls"] is True

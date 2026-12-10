"""The identity policy at the gate: target extraction, the decision, and the app.

Two layers of coverage:

* the pure functions in :mod:`filer_gate.access` — every rule in
  documentation/IDENTITY.md § 2, and every traversal / smuggling shape the
  extractor must refuse, with no server in the loop;
* the ASGI app end to end (gate -> auth -> access -> proxy -> the fake filer),
  with real RS256 tokens from the conftest harness, so "policy off is
  unchanged" and "a broken policy is 503, never 200" are OBSERVED rather than
  asserted about internals.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from conftest import make_settings

from filer_gate import access
from filer_gate import identity_policy as ip
from filer_gate.auth import Authenticator
from filer_gate.config import Settings

BEARER = {"authorization": "Bearer admin-secret-key"}

#: The groups the tests pretend a Keycloak realm issues.
TEAM_A = ("swfs-team-a",)
TEAM_B = ("swfs-team-b",)
ADMINS = ("swfs-admins",)
READERS = ("swfs-readers",)
NOBODY = ("swfs-nobody",)

#: One policy exercising every branch: concrete and glob grants, a glob-only
#: bucket, a prefix grant, a readonly group, an empty group and a deny pattern.
POLICY_DOC: dict = {
    "version": 1,
    "admins": ["swfs-admins"],
    "readonly": ["swfs-readers"],
    "deny": ["*-secrets"],
    "groups": {
        "swfs-team-a": ["team-a", "shared/team-a*"],
        "swfs-team-b": ["team-b", "shared"],
        "swfs-glob-prefix": ["shared/team-a*"],
        "swfs-glob-bucket": ["data-*"],
        "swfs-shared-glob": ["shared*"],
        "swfs-readers": ["team-a"],
        "swfs-nobody": [],
    },
    "uiPaths": ["/custom-ui/"],
}


def write_policy(tmp_path: Path, doc: dict | None = None) -> str:
    """Write *doc* (default POLICY_DOC) to a temp file; return its path."""
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(doc if doc is not None else POLICY_DOC), encoding="utf-8")
    return str(path)


def scope(path: str, query: str | bytes = b"") -> dict:
    """A minimal ASGI-scope-shaped mapping (what the middleware passes down)."""
    return {"path": path, "query_string": query}


@pytest.fixture
def policy() -> ip.Policy:
    return ip.parse_policy(POLICY_DOC)


# --------------------------------------------------------------------------- #
# extract_targets — every caller-controlled target in one request
# --------------------------------------------------------------------------- #


def test_bucket_url_is_the_target_itself() -> None:
    assert access.extract_targets(scope("/buckets/team-a/report.txt")) == ["team-a/report.txt"]


def test_bucket_url_without_a_trailing_slash_or_path() -> None:
    assert access.extract_targets(scope("/buckets/team-a")) == ["team-a"]
    assert access.extract_targets(scope("/buckets/team-a/")) == ["team-a"]


def test_dir_url_carries_a_filer_path_that_must_be_bucket_scoped() -> None:
    assert access.extract_targets(scope("/dir/buckets/team-a/x")) == ["team-a/x"]
    assert access.extract_targets(scope("/dir/objects")) == []
    assert access.extract_targets(scope("/dir/buckets")) == [], "the buckets root is not a target"


def test_path_query_parameter_is_a_filer_path() -> None:
    assert access.extract_targets(scope("/dir/buckets/team-a/x", "path=/buckets/team-b/y")) == [
        "team-a/x",
        "team-b/y",
    ]
    assert access.extract_targets(scope("/", "path=%2Fbuckets%2Fteam-a%2Fx")) == ["team-a/x"]
    assert access.extract_targets(scope("/", "path=buckets/team-a/x")) == ["team-a/x"]
    assert access.extract_targets(scope("/", "path=objects")) == [], "not bucket-scoped"


def test_path_query_parameter_is_double_decoded() -> None:
    # %252F -> %2F -> "/" — the same repeated decoding the matcher performs.
    assert access.extract_targets(scope("/", "path=%252Fbuckets%252Fteam-a")) == ["team-a"]


def test_every_source_is_collected_and_deduplicated() -> None:
    targets = access.extract_targets(scope("/dir/buckets/team-a/x", "path=/buckets/team-a/x&path=/buckets/team-b/z"))
    assert targets == ["team-a/x", "team-b/z"]


@pytest.mark.parametrize(
    "path",
    [
        "/buckets/../etc/passwd",
        "/buckets/%2e%2e/etc/passwd",
        "/buckets/%252e%252e/etc/passwd",
        "/buckets/team-a\\..\\team-b/x",
        "/buckets/team-a%00x",
        "/dir/buckets/../../x",
    ],
)
def test_traversal_shapes_yield_no_target(path: str) -> None:
    # They are REFUSED by decide() as bad-target; the extractor simply never
    # hands the matcher something it would have to guess about.
    assert access.extract_targets(scope(path)) == []


def test_a_backslash_is_a_separator_like_the_matcher_says() -> None:
    assert access.extract_targets(scope("/buckets/team-a\\x")) == ["team-a/x"]


def test_empty_and_root_paths_yield_no_target() -> None:
    assert access.extract_targets(scope("/buckets/")) == []
    assert access.extract_targets(scope("/buckets")) == []
    assert access.extract_targets(scope("")) == []
    assert access.extract_targets(scope("/", "path=")) == []


def test_the_extractor_is_total_for_hostile_scopes() -> None:
    # Never raises on a shape the ASGI server could hand us.
    assert access.extract_targets({}) == []
    assert access.extract_targets({"path": None, "query_string": None}) == []
    assert access.extract_targets({"path": 42}) == []


# --------------------------------------------------------------------------- #
# decide — the request-level rules
# --------------------------------------------------------------------------- #


def test_an_admin_group_sees_everything(policy: ip.Policy) -> None:
    result = access.decide(policy, ADMINS, "GET", "/buckets/team-b/x")
    assert result.allowed is True
    assert result.reason == access.REASON_ADMIN
    assert result.targets == ("team-b/x",)


def test_an_admin_may_write_anything(policy: ip.Policy) -> None:
    assert access.decide(policy, ADMINS, "DELETE", "/buckets/team-b/x").allowed


def test_being_an_admin_wins_over_being_readonly() -> None:
    both = ip.parse_policy({"version": 1, "admins": ["ops"], "readonly": ["ops"], "groups": {"ops": []}})
    result = access.decide(both, ("ops",), "PUT", "/buckets/any/x")
    assert result.allowed is True
    assert result.reason == access.REASON_ADMIN


def test_the_deny_list_does_not_apply_to_an_admin(policy: ip.Policy) -> None:
    # deny is a user rule; an admin is the operator (IDENTITY.md § 3).
    assert access.decide(policy, ADMINS, "GET", "/buckets/shared-secrets/x").allowed


def test_a_readonly_group_may_read_its_grant(policy: ip.Policy) -> None:
    for method in ("GET", "HEAD"):
        assert access.decide(policy, READERS, method, "/buckets/team-a/x").allowed, method


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_a_readonly_group_may_not_write(policy: ip.Policy, method: str) -> None:
    result = access.decide(policy, READERS, method, "/buckets/team-a/x")
    assert result.allowed is False
    assert result.status == 403
    assert result.reason == access.REASON_READ_ONLY


def test_a_readonly_write_is_refused_before_the_target_is_checked(policy: ip.Policy) -> None:
    # The order is a contract: read-only is about the METHOD, so it fires even
    # for a path the caller could not read either.
    result = access.decide(policy, READERS, "DELETE", "/buckets/team-b/x")
    assert result.reason == access.REASON_READ_ONLY


def test_a_group_that_is_not_readonly_may_write(policy: ip.Policy) -> None:
    assert access.decide(policy, TEAM_A, "PUT", "/buckets/team-a/x").allowed


def test_a_caller_with_no_grants_is_403_no_buckets(policy: ip.Policy) -> None:
    for path in ("/", "/buckets", "/buckets/team-a/x"):
        result = access.decide(policy, NOBODY, "GET", path)
        assert result.allowed is False, path
        assert result.status == 403
        assert result.reason == access.REASON_NO_BUCKETS, path


def test_an_unknown_group_and_no_group_at_all_have_no_grants(policy: ip.Policy) -> None:
    assert access.decide(policy, ("not-in-the-policy",), "GET", "/").reason == access.REASON_NO_BUCKETS
    assert access.decide(policy, (), "GET", "/").reason == access.REASON_NO_BUCKETS


def test_root_redirects_to_the_first_concrete_grant(policy: ip.Policy) -> None:
    result = access.decide(policy, TEAM_A, "GET", "/")
    assert result.allowed is True
    assert result.status == 302
    assert result.reason == access.REASON_LANDING
    assert result.redirect == "/buckets/team-a/"


def test_root_redirects_to_a_glob_prefix_when_that_is_all_there_is(policy: ip.Policy) -> None:
    # documentation/IDENTITY.md § 3: shared/team-a* lands on /buckets/shared/team-a/
    result = access.decide(policy, ("swfs-glob-prefix",), "GET", "/")
    assert result.redirect == "/buckets/shared/team-a/"


def test_root_falls_back_to_the_bucket_page_when_nothing_is_browseable(policy: ip.Policy) -> None:
    result = access.decide(policy, ("swfs-glob-bucket",), "GET", "/")
    assert result.redirect == "/buckets/"


def test_root_is_not_a_landing_redirect_for_an_admin(policy: ip.Policy) -> None:
    # admins are allowed outright: the proxy serves the filer root unchanged.
    assert access.decide(policy, ADMINS, "GET", "/").reason == access.REASON_ADMIN


def test_the_bucket_page_is_allowed_for_a_policy_user(policy: ip.Policy) -> None:
    for method in ("GET", "HEAD"):
        for path in ("/buckets", "/buckets/"):
            result = access.decide(policy, TEAM_A, method, path)
            assert result.allowed is True, (method, path)
            assert result.reason == access.REASON_BUCKETS_PAGE


def test_a_write_to_the_bucket_page_is_not_the_page(policy: ip.Policy) -> None:
    result = access.decide(policy, TEAM_A, "POST", "/buckets")
    assert result.allowed is False
    assert result.reason == access.REASON_NO_TARGET


@pytest.mark.parametrize(
    "path",
    [
        "/seaweedfsstatic/app.css",
        "/seaweedfsstatic/js/app.js",
        "/favicon.ico",
        "/robots.txt",
        "/custom-ui/app.js",
    ],
)
def test_the_static_allowlist_is_reachable(policy: ip.Policy, path: str) -> None:
    result = access.decide(policy, TEAM_A, "GET", path)
    assert result.allowed is True, path
    assert result.reason == access.REASON_STATIC


def test_a_ui_path_without_its_trailing_slash_is_not_allowlisted(policy: ip.Policy) -> None:
    assert access.decide(policy, TEAM_A, "GET", "/custom-ui").reason == access.REASON_NO_TARGET


def test_a_whole_site_ui_path_cannot_disable_the_policy() -> None:
    # A typo in uiPaths must not become "allow everything".
    policy = ip.parse_policy(POLICY_DOC | {"uiPaths": ["/"]})
    result = access.decide(policy, TEAM_A, "GET", "/buckets/team-b/x")
    assert result.allowed is False
    assert result.reason == access.REASON_DENIED


def test_the_static_allowlist_is_decided_before_the_targets(policy: ip.Policy) -> None:
    # A static asset with a smuggled ?path= is still just a static asset: the
    # embedded-file handler ignores the parameter.
    result = access.decide(policy, TEAM_A, "GET", "/seaweedfsstatic/app.css", "path=/buckets/team-b/x")
    assert result.allowed is True
    assert result.reason == access.REASON_STATIC


def test_a_target_outside_the_grants_is_403_denied(policy: ip.Policy) -> None:
    result = access.decide(policy, TEAM_A, "GET", "/buckets/team-b/x")
    assert result.allowed is False
    assert result.status == 403
    assert result.reason == access.REASON_DENIED
    assert result.targets == ("team-b/x",)


def test_every_extracted_target_must_be_allowed(policy: ip.Policy) -> None:
    result = access.decide(policy, TEAM_A, "GET", "/buckets/team-a/x", "path=/buckets/team-b/y")
    assert result.allowed is False
    assert result.reason == access.REASON_DENIED
    assert result.targets == ("team-a/x", "team-b/y")


def test_a_prefix_grant_does_not_imply_its_bucket_root(policy: ip.Policy) -> None:
    assert access.decide(policy, TEAM_A, "GET", "/buckets/shared/team-a/x").allowed
    root = access.decide(policy, TEAM_A, "GET", "/buckets/shared/")
    assert root.allowed is False
    assert root.reason == access.REASON_DENIED


def test_the_dir_upload_surface_is_checked_too(policy: ip.Policy) -> None:
    assert access.decide(policy, TEAM_A, "POST", "/dir/buckets/team-a/x").allowed
    denied = access.decide(policy, TEAM_A, "POST", "/dir/buckets/team-b/x")
    assert denied.reason == access.REASON_DENIED


def test_a_deny_pattern_wins_over_a_matching_grant(policy: ip.Policy) -> None:
    # swfs-shared-glob has "shared*", which matches the bucket shared-secrets.
    result = access.decide(policy, ("swfs-shared-glob",), "GET", "/buckets/shared-secrets/x")
    assert result.allowed is False
    assert result.reason == access.REASON_DENIED


def test_a_request_with_no_target_is_403_no_target(policy: ip.Policy) -> None:
    for path in ("/__gate/status", "/somewhere/else"):
        result = access.decide(policy, TEAM_A, "GET", path)
        assert result.allowed is False, path
        assert result.status == 403
        assert result.reason == access.REASON_NO_TARGET, path
        assert result.targets == ()


def test_a_filer_path_outside_the_bucket_tree_is_a_bad_target(policy: ip.Policy) -> None:
    """A recognised-but-unmappable target must deny, never be dropped.

    Dropping it would let a request name a granted path in one field and an
    arbitrary filer path in another (the upstream would act on the second).
    """
    for path, query in (
        ("/dir/outside-buckets/x", "path=buckets/team-a/ok"),
        ("/dir/buckets", None),
        ("/buckets/team-a/x", "path=team-b"),
    ):
        result = access.decide(policy, TEAM_A, "POST", path, query)
        assert result.allowed is False, (path, query)
        assert result.reason == access.REASON_BAD_TARGET, (path, query)


@pytest.mark.parametrize(
    "path",
    [
        "/buckets/../etc/passwd",
        "/buckets/%2e%2e/etc/passwd",
        "/buckets/%252e%252e/x",
        "/buckets/team-a\\..\\team-b/x",
        "/buckets/team-a%00x",
    ],
)
def test_a_poisoned_target_is_403_bad_target(policy: ip.Policy, path: str) -> None:
    result = access.decide(policy, TEAM_A, "GET", path)
    assert result.allowed is False
    assert result.status == 403
    assert result.reason == access.REASON_BAD_TARGET, path


def test_one_poisoned_candidate_denies_the_whole_request(policy: ip.Policy) -> None:
    result = access.decide(policy, TEAM_A, "GET", "/dir/buckets/team-a/x", "path=/buckets/../etc")
    assert result.allowed is False
    assert result.reason == access.REASON_BAD_TARGET
    assert result.targets == ("team-a/x",)


def test_the_method_is_case_insensitive(policy: ip.Policy) -> None:
    assert access.decide(policy, READERS, "get", "/buckets/team-a/x").allowed


# --------------------------------------------------------------------------- #
# render_buckets_page — the one HTML the gate renders for a policy user
# --------------------------------------------------------------------------- #


def test_the_buckets_page_links_every_visible_path() -> None:
    body = access.render_buckets_page("alice", TEAM_A, ["team-a", "shared/team-a"])
    assert 'href="/buckets/team-a/"' in body
    assert 'href="/buckets/shared/team-a/"' in body
    assert "Signed in as <code>alice</code>" in body
    assert "swfs-team-a" in body
    assert 'href="/__gate/logout"' in body


def test_the_buckets_page_says_so_when_nothing_is_browseable() -> None:
    body = access.render_buckets_page("alice", TEAM_A, [])
    assert "No browseable buckets" in body


def test_the_buckets_page_escapes_the_identity_and_groups() -> None:
    body = access.render_buckets_page("<script>alert(1)</script>", ['g"><script>'], ["team-a"])
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "g&quot;&gt;&lt;script&gt;" in body


def test_the_buckets_page_escapes_a_policy_path() -> None:
    body = access.render_buckets_page("alice", TEAM_A, ["team&b"])
    assert "team&amp;b" in body
    assert 'href="/buckets/team%26b/"' in body


# --------------------------------------------------------------------------- #
# Configuration — one knob, read per process, disabled when empty
# --------------------------------------------------------------------------- #


def test_from_env_reads_the_policy_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("GATE_IDENTITY_POLICY_FILE", " /etc/seaweedfs-identity/policy.json ")
    settings = Settings.from_env()
    assert settings.identity_policy_file == "/etc/seaweedfs-identity/policy.json"
    assert settings.identity_policy_enabled is True


def test_the_policy_is_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    settings = Settings.from_env()
    assert settings.identity_policy_file == ""
    assert settings.identity_policy_enabled is False


def test_key_mode_with_a_policy_warns_that_it_is_inert(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UPSTREAM_URL", "http://filer.test")
    monkeypatch.setenv("GATE_IDENTITY_POLICY_FILE", "/etc/seaweedfs-identity/policy.json")
    settings = Settings.from_env()
    assert any("INERT" in line for line in settings.warnings())


def test_a_policy_deployment_needs_no_admin_groups(oidc, tmp_path: Path) -> None:
    settings = make_settings(
        auth_mode="oidc",
        admin_key="",
        oidc_admin_groups=(),
        oidc_audience="filer-gate",
        identity_policy_file=write_policy(tmp_path),
    )
    assert Authenticator(settings).configured() is True


def test_without_a_policy_an_empty_admin_group_list_is_unconfigured(oidc) -> None:
    settings = make_settings(auth_mode="oidc", admin_key="", oidc_admin_groups=(), oidc_audience="filer-gate")
    assert Authenticator(settings).configured() is False


def test_a_broken_policy_is_a_startup_warning(oidc, tmp_path: Path) -> None:
    broken = tmp_path / "policy.json"
    broken.write_text("{not json", encoding="utf-8")
    settings = make_settings(auth_mode="oidc", identity_policy_file=str(broken))
    assert any("identity policy is unusable" in line for line in Authenticator(settings).warnings())


def test_an_empty_policy_is_a_startup_warning(oidc, tmp_path: Path) -> None:
    settings = make_settings(
        auth_mode="oidc",
        identity_policy_file=write_policy(tmp_path, {"version": 1, "groups": {}}),
    )
    assert any("grants no group" in line for line in Authenticator(settings).warnings())


# --------------------------------------------------------------------------- #
# End to end — the ASGI app, the real auth path, real signed tokens
# --------------------------------------------------------------------------- #


async def test_policy_off_keeps_todays_behaviour(oidc, oidc_gate, filer) -> None:
    """No policy file: adminGroups admits and the WHOLE filer stays visible."""
    client, _ = oidc_gate()
    admin = oidc.mint(groups=("seaweedfs-admins",))
    response = await client.get("/buckets/team-b/x", headers=oidc.cookie_header(admin))
    assert response.status_code == 200
    assert filer.last_request["path"] == "/buckets/team-b/x"
    # and the old gate still refuses a verified user outside adminGroups
    other = oidc.mint(groups=("swfs-team-a",))
    denied = await client.get("/buckets/team-a/x", headers=oidc.cookie_header(other))
    assert denied.status_code == 403
    assert "GATE_OIDC_ADMIN_GROUPS" in denied.text


async def test_policy_admits_a_granted_bucket_and_refuses_another(oidc, oidc_gate, filer, tmp_path) -> None:
    client, _ = oidc_gate(identity_policy_file=write_policy(tmp_path))
    token = oidc.mint(groups=("swfs-team-a",))
    allowed = await client.get("/buckets/team-a/report.txt", headers=oidc.cookie_header(token))
    assert allowed.status_code == 200
    assert filer.last_request["path"] == "/buckets/team-a/report.txt"
    seen = len(filer.requests)
    denied = await client.get("/buckets/team-b/report.txt", headers=oidc.cookie_header(token))
    assert denied.status_code == 403
    assert "swfs-team-a" in denied.text
    assert token not in denied.text
    assert len(filer.requests) == seen, "a denied request must never reach the filer"


async def test_admission_is_the_policy_not_admin_groups(oidc, oidc_gate, tmp_path) -> None:
    client, _ = oidc_gate(
        identity_policy_file=write_policy(tmp_path),
        oidc_admin_groups=("seaweedfs-admins",),
    )
    token = oidc.mint(groups=("swfs-team-a",))  # NOT an adminGroup
    response = await client.get("/buckets/team-a/x", headers=oidc.cookie_header(token))
    assert response.status_code == 200


async def test_root_lands_on_the_first_granted_bucket(oidc, oidc_gate, tmp_path) -> None:
    client, _ = oidc_gate(identity_policy_file=write_policy(tmp_path))
    token = oidc.mint(groups=("swfs-team-a",))
    response = await client.get("/", headers=oidc.cookie_header(token))
    assert response.status_code == 302
    assert response.headers["location"] == "/buckets/team-a/"


async def test_the_buckets_page_lists_only_the_callers_grants(oidc, oidc_gate, tmp_path) -> None:
    client, _ = oidc_gate(identity_policy_file=write_policy(tmp_path))
    token = oidc.mint(groups=("swfs-team-a",))
    response = await client.get("/buckets", headers=oidc.cookie_header(token))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    body = response.text
    assert "Signed in as <code>alice</code>" in body
    assert 'href="/buckets/team-a/"' in body
    assert "team-b" not in body
    assert 'href="/__gate/logout"' in body


async def test_a_verified_user_without_grants_is_403_naming_their_groups(oidc, oidc_gate, tmp_path) -> None:
    client, _ = oidc_gate(identity_policy_file=write_policy(tmp_path))
    token = oidc.mint(groups=("swfs-nobody", "unrelated"), identity="carol")
    response = await client.get("/buckets/team-a/x", headers=oidc.cookie_header(token))
    assert response.status_code == 403
    assert "carol" in response.text
    assert "swfs-nobody" in response.text and "unrelated" in response.text
    assert token not in response.text


async def test_a_readonly_group_reads_but_cannot_write(oidc, oidc_gate, filer, tmp_path) -> None:
    client, _ = oidc_gate(identity_policy_file=write_policy(tmp_path))
    token = oidc.mint(groups=("swfs-readers",))
    assert (await client.get("/buckets/team-a/x", headers=oidc.cookie_header(token))).status_code == 200
    seen = len(filer.requests)
    response = await client.put("/buckets/team-a/x", content=b"data", headers=oidc.cookie_header(token))
    assert response.status_code == 403
    assert "read-only" in response.text
    assert len(filer.requests) == seen


async def test_a_smuggled_path_parameter_is_refused(oidc, oidc_gate, filer, tmp_path) -> None:
    client, _ = oidc_gate(identity_policy_file=write_policy(tmp_path))
    token = oidc.mint(groups=("swfs-team-a",))
    seen = len(filer.requests)
    response = await client.get(
        "/buckets/team-a/x?path=%2Fbuckets%2Fteam-b%2Fy",
        headers=oidc.cookie_header(token),
    )
    assert response.status_code == 403
    assert len(filer.requests) == seen


async def test_the_upload_surface_is_scoped_too(oidc, oidc_gate, filer, tmp_path) -> None:
    client, _ = oidc_gate(identity_policy_file=write_policy(tmp_path))
    token = oidc.mint(groups=("swfs-team-a",))
    allowed = await client.post("/dir/buckets/team-a/x", content=b"data", headers=oidc.cookie_header(token))
    assert allowed.status_code == 200
    assert filer.last_request["path"] == "/dir/buckets/team-a/x"
    denied = await client.post("/dir/buckets/team-b/x", content=b"data", headers=oidc.cookie_header(token))
    assert denied.status_code == 403


async def test_static_assets_stay_reachable(oidc, oidc_gate, filer, tmp_path) -> None:
    client, _ = oidc_gate(identity_policy_file=write_policy(tmp_path))
    token = oidc.mint(groups=("swfs-team-a",))
    response = await client.get("/seaweedfsstatic/app.css", headers=oidc.cookie_header(token))
    assert response.status_code == 200
    assert filer.last_request["path"] == "/seaweedfsstatic/app.css"


async def test_a_json_caller_gets_a_json_denial(oidc, oidc_gate, tmp_path) -> None:
    client, _ = oidc_gate(identity_policy_file=write_policy(tmp_path))
    token = oidc.mint(groups=("swfs-team-a",))
    response = await client.get(
        "/buckets/team-b/x",
        headers={**oidc.cookie_header(token), "accept": "application/json"},
    )
    assert response.status_code == 403
    payload = response.json()
    assert payload["error"] == "denied"
    assert payload["identity"] == "alice"
    assert payload["groups"] == ["swfs-team-a"]


async def test_the_admin_key_is_break_glass_under_a_policy(oidc, oidc_gate, filer, tmp_path) -> None:
    client, _ = oidc_gate(identity_policy_file=write_policy(tmp_path))
    response = await client.get("/buckets/team-b/x", headers=BEARER)
    assert response.status_code == 200
    assert filer.last_request["path"] == "/buckets/team-b/x"
    # "/" is the filer root for the operator, not the landing redirect
    assert (await client.get("/", headers=BEARER)).status_code == 200


async def test_a_broken_policy_is_503_never_a_200(oidc, oidc_gate, filer, tmp_path) -> None:
    broken = tmp_path / "policy.json"
    broken.write_text("{ this is not json", encoding="utf-8")
    client, _ = oidc_gate(identity_policy_file=str(broken))
    token = oidc.mint(groups=("swfs-team-a",))
    seen = len(filer.requests)
    for path in ("/", "/buckets", "/buckets/team-a/x"):
        response = await client.get(path, headers=oidc.cookie_header(token))
        assert response.status_code == 503, path
    assert "identity policy" in response.text.lower()
    assert len(filer.requests) == seen
    # the admin key is still the way in (break-glass, IDENTITY.md § 7)
    assert (await client.get("/", headers=BEARER)).status_code == 200


async def test_an_edited_policy_takes_effect_on_the_next_request(oidc, oidc_gate, tmp_path) -> None:
    """The cache re-stats the file: revoking a grant needs no restart."""
    path = write_policy(tmp_path)
    client, _ = oidc_gate(identity_policy_file=path)
    token = oidc.mint(groups=("swfs-team-a",))
    assert (await client.get("/buckets/team-a/x", headers=oidc.cookie_header(token))).status_code == 200
    Path(path).write_text(json.dumps({"version": 1, "groups": {"swfs-team-a": ["other"]}}), encoding="utf-8")
    denied = await client.get("/buckets/team-a/x", headers=oidc.cookie_header(token))
    assert denied.status_code == 403


async def test_a_missing_policy_file_is_503(oidc, oidc_gate, tmp_path) -> None:
    client, _ = oidc_gate(identity_policy_file=str(tmp_path / "missing.json"))
    token = oidc.mint(groups=("swfs-team-a",))
    assert (await client.get("/buckets/team-a/x", headers=oidc.cookie_header(token))).status_code == 503


async def test_readyz_is_503_when_the_policy_is_broken(oidc, oidc_gate, tmp_path) -> None:
    broken = tmp_path / "policy.json"
    broken.write_text("{", encoding="utf-8")
    client, _ = oidc_gate(identity_policy_file=str(broken))
    response = await client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["reason"] == "identity_policy_unavailable"


async def test_the_bar_names_the_signed_in_user(oidc, oidc_gate, tmp_path) -> None:
    client, _ = oidc_gate(identity_policy_file=write_policy(tmp_path), branding_enabled=True)
    token = oidc.mint(groups=("swfs-team-a",), identity="alice")
    response = await client.get("/buckets/team-a/x", headers=oidc.cookie_header(token))
    assert response.status_code == 200
    assert "Signed in as alice" in response.text
    assert 'id="filer-gate-bar"' in response.text


async def test_policy_off_keeps_the_bar_without_an_identity(oidc, oidc_gate) -> None:
    client, _ = oidc_gate(branding_enabled=True)
    token = oidc.mint(groups=("seaweedfs-admins",))
    body = (await client.get("/", headers=oidc.cookie_header(token))).text
    assert 'id="filer-gate-bar"' in body
    assert "Signed in as" not in body


async def test_the_gate_status_endpoint_has_no_bucket_target(oidc, oidc_gate, tmp_path) -> None:
    # A consequence of the contract: any path that is not a bucket target is
    # refused.  The JSON denial still names the identity and groups, which is
    # what an operator debugging a policy needs.
    client, _ = oidc_gate(identity_policy_file=write_policy(tmp_path))
    token = oidc.mint(groups=("swfs-team-a",))
    response = await client.get("/__gate/status", headers=oidc.cookie_header(token))
    assert response.status_code == 403
    assert response.json()["error"] == "no-target"


async def test_the_public_routes_stay_public_under_a_policy(oidc, oidc_gate, tmp_path) -> None:
    client, _ = oidc_gate(identity_policy_file=write_policy(tmp_path))
    assert (await client.get("/healthz")).status_code == 200
    assert (await client.get("/readyz")).status_code == 200
    assert (await client.get("/__gate/login")).status_code == 200
    assert (await client.get("/__gate/logout")).status_code == 302


async def test_a_deny_is_logged_with_identity_groups_and_targets(oidc, oidc_gate, tmp_path) -> None:
    client, _ = oidc_gate(identity_policy_file=write_policy(tmp_path))
    token = oidc.mint(groups=("swfs-team-a",))
    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Collect()
    app_logger = logging.getLogger("filer_gate.app")
    app_logger.addHandler(handler)
    try:
        await client.get("/buckets/team-b/x", headers=oidc.cookie_header(token))
    finally:
        app_logger.removeHandler(handler)
    line = next((record.getMessage() for record in records if "access identity=" in record.getMessage()), "")
    assert "alice" in line
    assert "swfs-team-a" in line
    assert "team-b/x" in line
    assert "denied" in line
    assert token not in line


async def test_an_allow_is_logged_at_debug(oidc, oidc_gate, tmp_path) -> None:
    client, _ = oidc_gate(identity_policy_file=write_policy(tmp_path))
    token = oidc.mint(groups=("swfs-team-a",))
    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Collect()
    app_logger = logging.getLogger("filer_gate.app")
    package_logger = logging.getLogger("filer_gate")
    app_logger.addHandler(handler)
    previous_level = package_logger.level
    # An allow is DEBUG, and GATE_LOG_LEVEL defaults to INFO: the operator has to
    # ask for it, which is the point of the level split.
    package_logger.setLevel(logging.DEBUG)
    try:
        await client.get("/buckets/team-a/x", headers=oidc.cookie_header(token))
    finally:
        package_logger.setLevel(previous_level)
        app_logger.removeHandler(handler)
    allow = [record for record in records if "access identity=" in record.getMessage()]
    assert allow and allow[0].levelno == logging.DEBUG

# --------------------------------------------------------------------------- #
# Regressions found by adversarial review
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "path",
    [
        # the upstream client removes dot segments, so a path the gate allowed as
        # "static" can arrive at the filer as a different, data-bearing path
        "/seaweedfsstatic/../buckets/team-b/x",
        "/seaweedfsstatic/./../buckets/team-b/x",
        "/seaweedfsstatic/../../dir/buckets/team-b/x",
        "/seaweedfsstatic//../buckets/team-b/x",
        "/seaweedfsstatic/%2e%2e/buckets/team-b/x",
    ],
)
def test_the_static_allowlist_cannot_smuggle_a_traversal(policy: ip.Policy, path: str) -> None:
    """P0 regression: a static prefix must not authorise a path that normalisation rewrites."""
    for method in ("GET", "POST", "PUT", "DELETE"):
        result = access.decide(policy, TEAM_A, method, path)
        assert result.allowed is False, (method, path)
        assert result.reason in (access.REASON_BAD_TARGET, access.REASON_DENIED), (method, path)


def test_a_canonical_static_path_is_still_allowed(policy: ip.Policy) -> None:
    assert access.decide(policy, TEAM_A, "GET", "/seaweedfsstatic/app.css").allowed
    assert access.decide(policy, TEAM_A, "GET", "/seaweedfsstatic/").allowed
    assert access.decide(policy, TEAM_A, "GET", "/favicon.ico").allowed


@pytest.mark.parametrize("entry", ["/buckets/", "/buckets", "/dir", "/dir/", "/b", "/d", "/bu/"])
def test_ui_paths_may_not_shadow_the_data_surface(entry: str) -> None:
    with pytest.raises(ip.PolicyError, match="overlaps the data surface"):
        ip.parse_policy({"version": 1, "uiPaths": [entry]})


def test_a_hand_written_ui_path_still_cannot_widen_the_policy() -> None:
    """Defence in depth: a Policy built without parse_policy is filtered at request time."""
    policy = ip.Policy(groups={"g": ("team-a",)}, ui_paths=("/buckets/",))
    assert access.decide(policy, ("g",), "GET", "/buckets/team-b/x").allowed is False


@pytest.mark.parametrize("method", ["MKCOL", "MOVE", "COPY", "PROPPATCH", "LOCK", "TRACE"])
def test_readonly_refuses_every_method_outside_the_read_allowlist(policy: ip.Policy, method: str) -> None:
    """Readonly is an allowlist: the proxy forwards every verb, so unlisted ones fail closed."""
    result = access.decide(policy, ("swfs-readers",), method, "/buckets/team-a/x")
    assert result.allowed is False, method
    assert result.reason == access.REASON_READ_ONLY, method


async def test_a_non_get_method_on_a_public_path_is_not_public(oidc, oidc_gate, filer, tmp_path) -> None:
    """P1 regression: a path-only public check let an unauthenticated POST skip auth."""
    client, _ = oidc_gate(identity_policy_file=write_policy(tmp_path))
    seen = len(filer.requests)
    anonymous = await client.post("/healthz", content=b"x")
    assert anonymous.status_code == 401
    token = oidc.mint(groups=("swfs-team-a",))
    authenticated = await client.post("/healthz", content=b"x", headers=oidc.cookie_header(token))
    assert authenticated.status_code == 403
    assert len(filer.requests) == seen
    # the probes themselves stay public for GET
    assert (await client.get("/healthz")).status_code == 200

"""Realm roles as the group source.

Keycloak nests realm roles at ``realm_access.roles``, not at a top-level
``groups`` claim.  A platform that governs access with roles therefore points
``filerGate.auth.oidc.groupsClaim`` at that path and everything downstream
(admission, the policy, ``adminGroups``, the bar) works unchanged.
"""

from __future__ import annotations

import json
from pathlib import Path

from conftest import make_settings

from filer_gate.auth import Authenticator, claim_at, groups_from_claim

POLICY_DOC = {
    "version": 1,
    "admins": ["admin"],
    "groups": {"member": ["shared"], "swfs-team-a": ["team-a"]},
}


def write_policy(tmp_path: Path) -> str:
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(POLICY_DOC), encoding="utf-8")
    return str(path)


# --------------------------------------------------------------------------- #
# claim_at
# --------------------------------------------------------------------------- #


def test_claim_at_reads_a_flat_claim() -> None:
    assert claim_at({"groups": ["a"]}, "groups") == ["a"]


def test_claim_at_reads_a_dotted_path() -> None:
    claims = {"realm_access": {"roles": ["admin", "member"]}}
    assert claim_at(claims, "realm_access.roles") == ["admin", "member"]


def test_claim_at_returns_none_for_a_missing_path() -> None:
    assert claim_at({"groups": ["a"]}, "realm_access.roles") is None
    assert claim_at({}, "groups") is None


def test_claim_at_returns_none_when_an_intermediate_is_not_an_object() -> None:
    assert claim_at({"realm_access": "not-an-object"}, "realm_access.roles") is None
    assert claim_at({"realm_access": ["roles"]}, "realm_access.roles") is None


def test_a_claim_that_is_an_object_yields_no_groups() -> None:
    """Fail closed: pointing the knob at a parent object must not invent names."""
    assert groups_from_claim({"roles": ["admin"]}) == ()


# --------------------------------------------------------------------------- #
# the configured path is the only source
# --------------------------------------------------------------------------- #


def test_group_claim_values_uses_the_configured_path() -> None:
    settings = make_settings(
        auth_mode="oidc",
        oidc_groups_claim="realm_access.roles",
        oidc_admin_groups=("admin",),
    )
    authenticator = Authenticator(settings)
    claims = {"realm_access": {"roles": ["admin", "member"]}, "groups": ["ignored"]}
    assert authenticator.group_claim_values(claims) == ("admin", "member")


def test_a_token_without_the_configured_path_has_no_groups() -> None:
    settings = make_settings(
        auth_mode="oidc",
        oidc_groups_claim="realm_access.roles",
        oidc_admin_groups=("admin",),
    )
    authenticator = Authenticator(settings)
    # a groups claim is present, but the deployment reads roles
    assert authenticator.group_claim_values({"groups": ["admin"]}) == ()


# --------------------------------------------------------------------------- #
# end to end: roles drive the policy
# --------------------------------------------------------------------------- #


async def test_realm_roles_admit_and_scope_a_member(oidc, oidc_gate, filer, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GATE_OIDC_GROUPS_CLAIM", "realm_access.roles")
    client, _ = oidc_gate(
        identity_policy_file=write_policy(tmp_path),
        oidc_groups_claim="realm_access.roles",
    )
    token = oidc.mint(groups=None, claims={"realm_access": {"roles": ["member"]}})
    # member: the global grant only
    assert (await client.get("/buckets/shared/x", headers=oidc.cookie_header(token))).status_code == 200
    assert (await client.get("/buckets/team-a/x", headers=oidc.cookie_header(token))).status_code == 403


async def test_realm_roles_union_a_team_grant_with_the_member_grant(oidc, oidc_gate, filer, tmp_path) -> None:
    client, _ = oidc_gate(
        identity_policy_file=write_policy(tmp_path),
        oidc_groups_claim="realm_access.roles",
    )
    token = oidc.mint(groups=None, claims={"realm_access": {"roles": ["member", "swfs-team-a"]}})
    # union: the global bucket AND the team bucket
    assert (await client.get("/buckets/shared/x", headers=oidc.cookie_header(token))).status_code == 200
    assert (await client.get("/buckets/team-a/x", headers=oidc.cookie_header(token))).status_code == 200
    assert (await client.get("/buckets/team-b/x", headers=oidc.cookie_header(token))).status_code == 403


async def test_realm_roles_give_admin_everything(oidc, oidc_gate, filer, tmp_path) -> None:
    client, _ = oidc_gate(
        identity_policy_file=write_policy(tmp_path),
        oidc_groups_claim="realm_access.roles",
    )
    token = oidc.mint(groups=None, claims={"realm_access": {"roles": ["admin", "member"]}})
    for bucket in ("shared", "team-a", "team-b", "never-granted"):
        response = await client.get(f"/buckets/{bucket}/x", headers=oidc.cookie_header(token))
        assert response.status_code == 200, bucket


async def test_a_groups_claim_is_ignored_when_roles_are_configured(oidc, oidc_gate, filer, tmp_path) -> None:
    client, _ = oidc_gate(
        identity_policy_file=write_policy(tmp_path),
        oidc_groups_claim="realm_access.roles",
    )
    token = oidc.mint(groups=("swfs-team-a",))  # groups claim only
    response = await client.get("/buckets/team-a/x", headers=oidc.cookie_header(token))
    assert response.status_code == 403

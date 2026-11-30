"""Unit tests for the shared identity policy (gate copy).

The same file is copied into the MCP package; tests/test_identity_policy_parity.py
asserts the two modules stay byte-identical, so this suite covers both.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from filer_gate import identity_policy as ip


def _doc(**overrides: object) -> dict:
    doc: dict = {
        "version": 1,
        "admins": ["swfs-admins"],
        "readonly": ["swfs-readers"],
        "deny": ["*-secrets"],
        "groups": {
            "swfs-team-a": ["team-a", "shared/team-a*"],
            "swfs-team-b": ["team-b", "shared"],
        },
        "uiPaths": ["/seaweedfsstatic/"],
    }
    doc.update(overrides)
    return doc


def _policy(**overrides: object) -> ip.Policy:
    return ip.parse_policy(_doc(**overrides))


# --------------------------------------------------------------------------- #
# parsing / validation
# --------------------------------------------------------------------------- #


def test_parse_full_document() -> None:
    policy = _policy()
    assert policy.groups["swfs-team-a"] == ("team-a", "shared/team-a*")
    assert policy.admins == frozenset({"swfs-admins"})
    assert policy.readonly == frozenset({"swfs-readers"})
    assert policy.deny == ("*-secrets",)
    assert policy.ui_paths == ("/seaweedfsstatic/",)


def test_parse_accepts_a_scalar_where_a_list_is_allowed() -> None:
    policy = ip.parse_policy({"version": 1, "admins": "swfs-admins"})
    assert policy.admins == frozenset({"swfs-admins"})


def test_parse_rejects_a_non_object() -> None:
    with pytest.raises(ip.PolicyError, match="JSON object"):
        ip.parse_policy(["not", "an", "object"])


def test_parse_rejects_an_unknown_version() -> None:
    with pytest.raises(ip.PolicyError, match="unsupported version"):
        ip.parse_policy({"version": 2})


def test_parse_rejects_groups_that_are_not_an_object() -> None:
    with pytest.raises(ip.PolicyError, match="'groups' must be an object"):
        ip.parse_policy({"version": 1, "groups": ["a"]})


def test_parse_rejects_a_leading_slash_grant() -> None:
    with pytest.raises(ip.PolicyError, match="must not start with"):
        ip.parse_policy({"version": 1, "groups": {"g": ["/team-a"]}})


def test_parse_rejects_a_dotdot_grant() -> None:
    with pytest.raises(ip.PolicyError, match="'..'"):
        ip.parse_policy({"version": 1, "groups": {"g": ["team-a/../other"]}})


def test_parse_rejects_an_empty_grant() -> None:
    with pytest.raises(ip.PolicyError, match="empty entry"):
        ip.parse_policy({"version": 1, "groups": {"g": ["  "]}})


def test_parse_rejects_a_non_string_entry() -> None:
    with pytest.raises(ip.PolicyError, match="non-string"):
        ip.parse_policy({"version": 1, "groups": {"g": [1]}})


def test_parse_rejects_an_empty_group_name() -> None:
    with pytest.raises(ip.PolicyError, match="non-empty strings"):
        ip.parse_policy({"version": 1, "groups": {"": ["team-a"]}})


# --------------------------------------------------------------------------- #
# grant matching
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("grant", "target", "expected"),
    [
        ("team-a", "team-a", True),
        ("team-a", "team-a/anything", True),
        ("team-a", "team-a/nested/deep", True),
        ("team-a", "team-b", False),
        ("team-a", "team-ab", False),
        ("team-a/analytics", "team-a/analytics", True),
        ("team-a/analytics", "team-a/analytics/x.csv", True),
        ("team-a/analytics", "team-a/analyticsX", False),
        ("team-a/analytics", "team-a", False),
        ("team-a/analytics", "team-a/other", False),
        ("shared/team-a*", "shared/team-a", True),
        ("shared/team-a*", "shared/team-a/report.pdf", True),
        ("shared/team-a*", "shared/team-b/report.pdf", False),
        ("data-*", "data-2026", True),
        ("data-*", "other-2026", False),
        ("team-a/", "team-a/deep/x", True),
    ],
)
def test_grant_matches(grant: str, target: str, expected: bool) -> None:
    assert ip.grant_matches(grant, target) is expected


# --------------------------------------------------------------------------- #
# target normalisation (the traversal surface)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("team-a/x", "team-a/x"),
        ("/team-a/x", "team-a/x"),
        ("//team-a//x//", "team-a/x"),
        ("team-a/./x", "team-a/x"),
        ("team-a/x/", "team-a/x"),
        ("%74eam-a/x", "team-a/x"),
        ("team-a%2Fx", "team-a/x"),
        ("team-a" + chr(92) + "x", "team-a/x"),
    ],
)
def test_normalize_target_accepts(raw: str, expected: str) -> None:
    assert ip.normalize_target(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "/",
        "team-a/../team-b",
        "%2e%2e/team-b",
        "team-a/%2E%2E/team-b",
        "%252e%252e/team-b",
        "team-a/x%00y",
        "team-a/x" + chr(10) + "y",
    ],
)
def test_normalize_target_rejects(raw: str) -> None:
    assert ip.normalize_target(raw) is None


# --------------------------------------------------------------------------- #
# the decision
# --------------------------------------------------------------------------- #


def test_allows_whole_bucket() -> None:
    policy = _policy()
    assert ip.allows(policy, ["swfs-team-a"], "team-a/x") is True
    assert ip.allows(policy, ["swfs-team-a"], "team-b/x") is False


def test_allows_unions_across_groups() -> None:
    policy = _policy()
    assert ip.allows(policy, ["swfs-team-a", "swfs-team-b"], "team-b/x") is True
    assert ip.allows(policy, ["swfs-team-a", "swfs-team-b"], "team-a/x") is True


def test_allows_fails_closed_without_a_matching_group() -> None:
    policy = _policy()
    assert ip.allows(policy, [], "team-a/x") is False
    assert ip.allows(policy, ["unknown-group"], "team-a/x") is False


def test_deny_wins_over_a_grant() -> None:
    policy = _policy(deny=["team-a/secret*"])
    assert ip.allows(policy, ["swfs-team-a"], "team-a/secret/x") is False
    assert ip.allows(policy, ["swfs-team-a"], "team-a/public/x") is True


def test_deny_matches_the_bucket_itself() -> None:
    policy = _policy(deny=["team-b"])
    assert ip.allows(policy, ["swfs-team-b"], "team-b/x") is False


def test_admin_sees_everything_and_ignores_deny() -> None:
    policy = _policy(deny=["team-b"])
    assert ip.allows(policy, ["swfs-admins"], "team-b/x") is True
    assert ip.allows(policy, ["swfs-admins"], "never-granted/x") is True


def test_glob_grant_is_enforced_but_not_enumerable() -> None:
    policy = _policy()
    assert ip.allows(policy, ["swfs-team-a"], "shared/team-a/report.pdf") is True
    assert ip.visible_paths(policy, ["swfs-team-a"]) == ("team-a",)


def test_visible_paths_are_sorted_deduped_and_deny_filtered() -> None:
    policy = _policy(deny=["team-b"])
    assert ip.visible_paths(policy, ["swfs-team-b", "swfs-team-a"]) == ("shared", "team-a")


def test_may_write_refuses_a_readonly_group() -> None:
    policy = _policy()
    for method in ("POST", "PUT", "PATCH", "DELETE", "post"):
        assert ip.may_write(policy, ["swfs-readers"], method) is False
    for method in ("GET", "HEAD", "OPTIONS"):
        assert ip.may_write(policy, ["swfs-readers"], method) is True


def test_may_write_admin_beats_readonly() -> None:
    policy = _policy()
    assert ip.may_write(policy, ["swfs-admins", "swfs-readers"], "DELETE") is True


def test_may_write_allows_a_normal_group() -> None:
    policy = _policy()
    assert ip.may_write(policy, ["swfs-team-a"], "PUT") is True


# --------------------------------------------------------------------------- #
# file loading and the cache
# --------------------------------------------------------------------------- #


def test_load_policy_with_no_path_is_disabled() -> None:
    assert ip.load_policy(None) is None
    assert ip.load_policy("") is None


def test_load_policy_reads_a_file(tmp_path: Path) -> None:
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(_doc()), encoding="utf-8")
    policy = ip.load_policy(path)
    assert policy is not None
    assert policy.source == str(path)


def test_load_policy_missing_file_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(ip.PolicyError, match="cannot read"):
        ip.load_policy(tmp_path / "absent.json")


def test_load_policy_invalid_json_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "policy.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ip.PolicyError, match="not valid JSON"):
        ip.load_policy(path)


def test_load_policy_oversized_file_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "policy.json"
    path.write_text("x" * (ip.MAX_POLICY_BYTES + 1), encoding="utf-8")
    with pytest.raises(ip.PolicyError, match="larger than"):
        ip.load_policy(path)


def test_cache_without_a_path_stays_disabled() -> None:
    assert ip.PolicyCache(None).get() is None


def test_cache_serves_the_cached_document_until_it_changes(tmp_path: Path) -> None:
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(_doc()), encoding="utf-8")
    cache = ip.PolicyCache(str(path))
    first = cache.get()
    assert first is not None
    assert cache.get() is first  # same object: no re-parse


def test_cache_reloads_on_change(tmp_path: Path) -> None:
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(_doc()), encoding="utf-8")
    cache = ip.PolicyCache(str(path))
    assert cache.get() is not None
    path.write_text(json.dumps(_doc(groups={"swfs-team-a": ["only-b"]})), encoding="utf-8")
    reloaded = cache.get()
    assert reloaded is not None
    assert reloaded.groups["swfs-team-a"] == ("only-b",)


def test_cache_fails_closed_on_a_broken_document_and_recovers(tmp_path: Path) -> None:
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(_doc()), encoding="utf-8")
    cache = ip.PolicyCache(str(path))
    assert cache.get() is not None
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(ip.PolicyError):
        cache.get()
    with pytest.raises(ip.PolicyError):  # keeps failing while the file is broken
        cache.get()
    path.write_text(json.dumps(_doc()), encoding="utf-8")
    assert cache.get() is not None


def test_cache_fails_closed_when_the_file_disappears(tmp_path: Path) -> None:
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(_doc()), encoding="utf-8")
    cache = ip.PolicyCache(str(path))
    assert cache.get() is not None
    path.unlink()
    with pytest.raises(ip.PolicyError, match="cannot stat"):
        cache.get()

"""Unit tests for seaweedfs_mcp.groupkeys - the per-team key file.

The file is a credential document, so the tests are as interested in what it
REFUSES as in what it parses: a malformed line, a key listed under two groups,
an unreadable mount or a stale cache entry must all fail closed, and no error
message may ever echo key material (the tests assert that directly).

Run:  python3 -m pytest tests/test_groupkeys.py -v
"""

from __future__ import annotations

import pytest
from seaweedfs_mcp.groupkeys import (
    MAX_GROUP_KEYS_BYTES,
    GroupKeyCache,
    GroupKeysError,
    load_group_keys,
    match_group,
    parse_group_keys,
)

KEY_A1 = "team-a-key-0001"
KEY_A2 = "team-a-key-0002"
KEY_B1 = "team-b-key-0001"


def headers(**values: str) -> list[tuple[bytes, bytes]]:
    """ASGI-style raw headers (names must be lowercase)."""
    return [
        (name.lower().replace("_", "-").encode("latin-1"), value.encode("latin-1")) for name, value in values.items()
    ]


def scope_with(**values: str) -> dict:
    return {"type": "http", "headers": headers(**values)}


def cache_for(tmp_path, text: str) -> GroupKeyCache:
    path = tmp_path / "group-keys"
    path.write_text(text, encoding="utf-8")
    return GroupKeyCache(str(path))


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def test_parse_one_group_per_line():
    parsed = parse_group_keys(f"swfs-team-a: {KEY_A1}\nswfs-team-b: {KEY_B1}\n")
    assert parsed == {"swfs-team-a": (KEY_A1,), "swfs-team-b": (KEY_B1,)}


def test_parse_ignores_blank_lines_and_comments():
    text = f"# team keys, rotated 2026-11\n\n   \n  swfs-team-a :  {KEY_A1}   # lead\nswfs-team-b: {KEY_B1}\n"
    assert parse_group_keys(text) == {"swfs-team-a": (KEY_A1,), "swfs-team-b": (KEY_B1,)}


def test_parse_keeps_a_rotation_window_in_file_order():
    """Two lines for one group = two live keys; the old one is dropped by deleting its line."""
    text = f"swfs-team-a: {KEY_A1}\nswfs-team-b: {KEY_B1}\nswfs-team-a: {KEY_A2}\n"
    parsed = parse_group_keys(text)
    assert parsed["swfs-team-a"] == (KEY_A1, KEY_A2)
    assert parsed["swfs-team-b"] == (KEY_B1,)


def test_parse_collapses_an_exact_duplicate_key():
    parsed = parse_group_keys(f"swfs-team-a: {KEY_A1}\nswfs-team-a: {KEY_A1}\n")
    assert parsed == {"swfs-team-a": (KEY_A1,)}


def test_parse_allows_a_group_name_with_spaces():
    """Keycloak group names may contain spaces; only the first ':' delimits."""
    assert parse_group_keys(f"seaweedfs team a: {KEY_A1}\n") == {"seaweedfs team a": (KEY_A1,)}


def test_parse_empty_text_is_an_empty_mapping():
    """The PARSER is total; the FILE layer treats zero keys as a revocation (see load_group_keys)."""
    assert parse_group_keys("") == {}
    assert parse_group_keys("# only comments\n\n") == {}


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        (f"swfs-team-a {KEY_A1}\n", "expected 'group: key'"),
        (f": {KEY_A1}\n", "empty group name"),
        ("swfs-team-a:\n", "empty key"),
        ("swfs-team-a:   # rotated away\n", "empty key"),
        (f"swfs-team-a: {KEY_A1} extra\n", "must not contain whitespace"),
        ("swfs-team-a: bad\x01key\n", "control character"),
        ("swfs-team-a: key:with:colons\n", "exactly one ':'"),
        ("swfs-team-a: k1\nswfs-team-b: k1\n", "listed under two groups"),
    ],
)
def test_parse_rejects_malformed_lines(text, fragment):
    with pytest.raises(GroupKeysError) as excinfo:
        parse_group_keys(text)
    assert fragment in str(excinfo.value)


def test_parse_rejects_a_second_colon():
    # The first colon delimits, so a colon inside the GROUP name would silently
    # shorten it and hand the key to a different group - refuse the ambiguity.
    with pytest.raises(GroupKeysError) as excinfo:
        parse_group_keys("swfs:team-a: key\n")
    assert "exactly one ':'" in str(excinfo.value)


@pytest.mark.parametrize(
    "text",
    [
        f"swfs-team-a {KEY_A1}\n",
        f"swfs-team-a: {KEY_A1} extra\n",
        "swfs-team-a: k1\nswfs-team-b: k1\n",
    ],
)
def test_errors_never_echo_key_material(text):
    """A key in a log line or an exception is a leaked credential."""
    with pytest.raises(GroupKeysError) as excinfo:
        parse_group_keys(text)
    assert KEY_A1 not in str(excinfo.value)


# ---------------------------------------------------------------------------
# Loading (path handling)
# ---------------------------------------------------------------------------


def test_load_with_no_path_is_disabled():
    assert load_group_keys(None) is None
    assert load_group_keys("") is None


def test_load_reads_and_parses_a_file(tmp_path):
    path = tmp_path / "keys"
    path.write_text(f"swfs-team-a: {KEY_A1}\n", encoding="utf-8")
    assert load_group_keys(str(path)) == {"swfs-team-a": (KEY_A1,)}
    assert load_group_keys(path) == {"swfs-team-a": (KEY_A1,)}  # PathLike too


def test_load_missing_file_fails_closed(tmp_path):
    with pytest.raises(GroupKeysError) as excinfo:
        load_group_keys(str(tmp_path / "absent"))
    assert "cannot read" in str(excinfo.value)


def test_load_directory_fails_closed(tmp_path):
    with pytest.raises(GroupKeysError):
        load_group_keys(str(tmp_path))


def test_load_oversized_file_fails_closed(tmp_path):
    path = tmp_path / "keys"
    path.write_bytes(b"#" * (MAX_GROUP_KEYS_BYTES + 1))
    with pytest.raises(GroupKeysError) as excinfo:
        load_group_keys(str(path))
    assert "larger than" in str(excinfo.value)


def test_load_empty_file_fails_closed(tmp_path):
    """Zero keys in a configured file must not read as "group keys disabled"."""
    path = tmp_path / "keys"
    path.write_text("", encoding="utf-8")
    with pytest.raises(GroupKeysError) as excinfo:
        load_group_keys(str(path))
    assert "no group keys" in str(excinfo.value)
    assert "authoritative" in str(excinfo.value)


def test_load_comments_only_file_fails_closed(tmp_path):
    path = tmp_path / "keys"
    path.write_text("# no teams configured yet\n\n", encoding="utf-8")
    with pytest.raises(GroupKeysError):
        load_group_keys(str(path))


def test_load_non_utf8_file_fails_closed(tmp_path):
    path = tmp_path / "keys"
    path.write_bytes(b"swfs-team-a: \xff\xfe\n")
    with pytest.raises(GroupKeysError) as excinfo:
        load_group_keys(str(path))
    assert "UTF-8" in str(excinfo.value)


def test_load_error_carries_the_file_path_and_line_number(tmp_path):
    path = tmp_path / "keys"
    path.write_text("not a mapping\n", encoding="utf-8")
    with pytest.raises(GroupKeysError) as excinfo:
        load_group_keys(str(path))
    message = str(excinfo.value)
    assert str(path) in message
    assert "line 1" in message


# ---------------------------------------------------------------------------
# The cache: re-read on change, fail closed otherwise
# ---------------------------------------------------------------------------


def test_cache_with_no_path_is_disabled():
    cache = GroupKeyCache(None)
    assert cache.path is None
    assert cache.get() is None


def test_cache_reads_then_reloads_when_the_file_changes(tmp_path):
    cache = cache_for(tmp_path, f"swfs-team-a: {KEY_A1}\n")
    assert cache.get() == {"swfs-team-a": (KEY_A1,)}
    (tmp_path / "group-keys").write_text(f"swfs-team-a: {KEY_A2}\nswfs-team-b: {KEY_B1}\n", encoding="utf-8")
    assert cache.get() == {"swfs-team-a": (KEY_A2,), "swfs-team-b": (KEY_B1,)}


def test_cache_is_stable_while_the_file_is_unchanged(tmp_path):
    cache = cache_for(tmp_path, f"swfs-team-a: {KEY_A1}\n")
    first = cache.get()
    second = cache.get()
    assert first == second
    assert first is second  # the cached object, no re-parse per request


def test_cache_fails_closed_on_an_empty_file_until_it_gains_a_key(tmp_path):
    """Revoking every key by emptying the file is a fail-closed state, not a fallback."""
    cache = cache_for(tmp_path, "")
    with pytest.raises(GroupKeysError):
        cache.get()
    with pytest.raises(GroupKeysError):
        cache.get()  # cached error: the same stamp does not re-read
    (tmp_path / "group-keys").write_text(f"swfs-team-a: {KEY_A1}\n", encoding="utf-8")
    assert cache.get() == {"swfs-team-a": (KEY_A1,)}


def test_cache_stays_failed_closed_until_the_file_changes(tmp_path):
    """A policy-style cache: a broken file keeps raising, it never falls back."""
    cache = cache_for(tmp_path, "this line has no delimiter\n")
    with pytest.raises(GroupKeysError):
        cache.get()
    with pytest.raises(GroupKeysError):
        cache.get()  # still the same stamp: the cached error, not a re-read
    (tmp_path / "group-keys").write_text(f"swfs-team-a: {KEY_A1}\n", encoding="utf-8")
    assert cache.get() == {"swfs-team-a": (KEY_A1,)}


def test_cache_fails_closed_when_the_file_disappears(tmp_path):
    cache = cache_for(tmp_path, f"swfs-team-a: {KEY_A1}\n")
    assert cache.get() == {"swfs-team-a": (KEY_A1,)}
    (tmp_path / "group-keys").unlink()
    with pytest.raises(GroupKeysError) as excinfo:
        cache.get()
    assert "cannot stat" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Matching a request to a group
# ---------------------------------------------------------------------------


def test_match_group_reads_a_bearer_token(tmp_path):
    cache = cache_for(tmp_path, f"swfs-team-a: {KEY_A1}\nswfs-team-b: {KEY_B1}\n")
    scope = scope_with(Authorization=f"Bearer {KEY_B1}")
    assert match_group(scope, cache) == "swfs-team-b"


def test_match_group_reads_the_x_api_key_header(tmp_path):
    cache = cache_for(tmp_path, f"swfs-team-a: {KEY_A1}\n")
    assert match_group(scope_with(X_API_KEY=KEY_A1), cache) == "swfs-team-a"


def test_match_group_reads_the_proxy_forwarded_token_from_a_trusted_peer(tmp_path, monkeypatch):
    """The forwarded token is a candidate only from a trusted proxy peer (AEGIS-LLM-007)."""
    monkeypatch.setenv("MCP_CALLER_TRUSTED_CIDRS", "10.0.0.0/8")
    cache = cache_for(tmp_path, f"swfs-team-a: {KEY_A1}\n")
    scope = {
        "type": "http",
        "client": ("10.1.2.3", 40000),
        "headers": headers(X_Auth_Request_Access_Token=f"Bearer {KEY_A1}"),
    }
    assert match_group(scope, cache) == "swfs-team-a"


def test_match_group_ignores_the_forwarded_token_from_an_untrusted_peer(tmp_path, monkeypatch):
    """A direct caller cannot spoof an SSO identity through the proxy header."""
    monkeypatch.delenv("MCP_CALLER_TRUSTED_CIDRS", raising=False)
    monkeypatch.delenv("MCP_TRUST_FORWARDED_TOKEN", raising=False)
    cache = cache_for(tmp_path, f"swfs-team-a: {KEY_A1}\n")
    scope = {
        "type": "http",
        "client": ("192.0.2.9", 40000),
        "headers": headers(X_Auth_Request_Access_Token=f"Bearer {KEY_A1}"),
    }
    assert match_group(scope, cache) is None


def test_match_group_accepts_every_key_of_a_rotation_window(tmp_path):
    cache = cache_for(tmp_path, f"swfs-team-a: {KEY_A1}\nswfs-team-a: {KEY_A2}\n")
    assert match_group(scope_with(Authorization=f"Bearer {KEY_A1}"), cache) == "swfs-team-a"
    assert match_group(scope_with(Authorization=f"Bearer {KEY_A2}"), cache) == "swfs-team-a"


def test_match_group_returns_none_for_an_unlisted_key(tmp_path):
    """None is the legacy signal; authentication already happened upstream."""
    cache = cache_for(tmp_path, f"swfs-team-a: {KEY_A1}\n")
    assert match_group(scope_with(Authorization="Bearer not-a-configured-key"), cache) is None
    assert match_group(scope_with(), cache) is None


def test_match_group_returns_none_when_disabled(tmp_path):
    cache = GroupKeyCache(None)
    assert match_group(scope_with(Authorization=f"Bearer {KEY_A1}"), cache) is None


def test_match_group_fails_closed_on_an_empty_file(tmp_path):
    """An existing-but-empty file is an authoritative revocation, never "disabled"."""
    cache = cache_for(tmp_path, "# all team keys revoked\n")
    with pytest.raises(GroupKeysError) as excinfo:
        match_group(scope_with(Authorization=f"Bearer {KEY_A1}"), cache)
    assert "no group keys" in str(excinfo.value)


def test_match_group_is_an_exact_comparison(tmp_path):
    cache = cache_for(tmp_path, f"swfs-team-a: {KEY_A1}\n")
    for candidate in (KEY_A1 + "x", KEY_A1[:-1], KEY_A1.upper(), KEY_A1.replace("a", "A")):
        assert match_group(scope_with(Authorization=f"Bearer {candidate}"), cache) is None


def test_match_group_ignores_a_non_bearer_authorization_header(tmp_path):
    cache = cache_for(tmp_path, f"swfs-team-a: {KEY_A1}\n")
    scope = {"type": "http", "headers": [(b"authorization", f"Basic {KEY_A1}".encode())]}
    assert match_group(scope, cache) is None


def test_match_group_fails_closed_on_a_broken_file(tmp_path):
    cache = cache_for(tmp_path, "broken line\n")
    with pytest.raises(GroupKeysError):
        match_group(scope_with(Authorization=f"Bearer {KEY_A1}"), cache)

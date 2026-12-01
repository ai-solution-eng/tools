"""Per-caller scope: group key -> identity policy -> every tool path.

One MCP deployment serves several teams.  These tests pin the whole chain: the
bearer key a request presents resolves to a group, the shared identity policy
turns that group into bucket/prefix grants, and EVERY tool path enforces it -
including the ones that only mint a URL.  They also pin the two compatibility
promises: the deployment (break-glass) key keeps exactly the pre-groups
behaviour, and a broken identity document fails closed (503) instead of falling
back to "no scope".

Run:  python3 -m pytest tests/test_scope.py -v
"""

from __future__ import annotations

import importlib
import io
import json
from types import SimpleNamespace

import pytest
from botocore.stub import Stubber
from seaweedfs_mcp import server
from seaweedfs_mcp.identity_policy import parse_policy
from seaweedfs_mcp.s3store import (
    BucketNotAllowedError,
    CallerScope,
    S3Config,
    S3Store,
    ScopeNotAllowedError,
    WriteDisabledError,
    build_s3_client,
    scope_for_group,
)
from starlette.testclient import TestClient

S3_ENV = {
    "S3_ENDPOINT": "http://seaweedfs-s3:8333",
    "S3_ACCESS_KEY": "test-access-key",
    "S3_SECRET_KEY": "test-secret-key",
}

CLUSTER = "http://seaweedfs-s3:8333"
HOST = {"Host": "localhost:8000"}
ACCEPT = {"Accept": "application/json, text/event-stream"}

ALPHA = "alpha-bucket"
BETA = "beta-bucket"
GAMMA = "gamma-bucket"
SHARED = "shared-bucket"

ALPHA_KEY = "alpha-team-key-0000000001"
BETA_KEY = "beta-team-key-00000000002"
PREFIX_KEY = "prefix-team-key-00000003"
PREFIX_B_KEY = "prefix-b-team-key-000003"
GLOB_KEY = "glob-team-key-0000000004"
READER_KEY = "reader-team-key-00000005"
ADMIN_KEY = "admin-team-key-000000006"
BREAKGLASS_KEY = "break-glass-key-000000009"
EMPTY_KEY = "empty-team-key-00000007"
UNLISTED_KEY = "unlisted-key-00000000008"
LEGACY_KEY = "deployment-break-glass-key"

POLICY_DOC = {
    "version": 1,
    "admins": ["swfs-admins"],
    "readonly": ["swfs-readers"],
    "deny": [f"{ALPHA}/private*"],
    "groups": {
        "swfs-alpha": [ALPHA],
        "swfs-beta": [BETA],
        "swfs-prefix": [f"{SHARED}/logs"],
        "swfs-prefix-b": [f"{SHARED}/other"],
        "swfs-glob": [f"{GAMMA}/reports*"],
        "swfs-readers": [ALPHA],
        "swfs-empty": [],
    },
}

GROUP_KEYS_TEXT = (
    f"swfs-alpha: {ALPHA_KEY}\n"
    f"swfs-beta: {BETA_KEY}\n"
    f"swfs-prefix: {PREFIX_KEY}\n"
    f"swfs-prefix-b: {PREFIX_B_KEY}\n"
    f"swfs-glob: {GLOB_KEY}\n"
    f"swfs-readers: {READER_KEY}\n"
    f"swfs-admins: {ADMIN_KEY}\n"
    f"swfs-admins: {BREAKGLASS_KEY}\n"  # the deployment key, listed so it is auditable
    f"swfs-empty: {EMPTY_KEY}\n"
    f"swfs-unlisted: {UNLISTED_KEY}\n"  # configured key, group the policy never mentions
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _clean_env(monkeypatch) -> None:
    for name in (
        "MCP_API_KEYS",
        "SEAWEEDFS_API_KEYS",
        "MCP_API_KEYS_FILE",
        "SEAWEEDFS_API_KEYS_FILE",
        "MCP_ALLOWED_BUCKETS",
        "MCP_ALLOW_WRITE",
        "MCP_PRESIGN_ENDPOINT",
        "S3_PUBLIC_ENDPOINT",
        "MCP_IDENTITY_POLICY_FILE",
        "MCP_GROUP_KEYS_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in S3_ENV.items():
        monkeypatch.setenv(name, value)


@pytest.fixture()
def deployment(tmp_path, monkeypatch) -> SimpleNamespace:
    """A multi-team deployment: policy + group keys + one deployment key."""
    _clean_env(monkeypatch)
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps(POLICY_DOC), encoding="utf-8")
    keys_file = tmp_path / "group-keys"
    keys_file.write_text(GROUP_KEYS_TEXT, encoding="utf-8")
    monkeypatch.setenv("MCP_API_KEYS", f"{LEGACY_KEY},{BREAKGLASS_KEY}")
    monkeypatch.setenv("MCP_IDENTITY_POLICY_FILE", str(policy_file))
    monkeypatch.setenv("MCP_GROUP_KEYS_FILE", str(keys_file))
    server.reset_store()
    server.reset_identity()
    return SimpleNamespace(policy_file=policy_file, keys_file=keys_file, tmp_path=tmp_path)


@pytest.fixture()
def app(deployment):
    return server._build_http_app()


@pytest.fixture()
def write_app(deployment, monkeypatch):
    """An app whose write tools are REGISTERED (MCP_ALLOW_WRITE is import-time)."""
    monkeypatch.setenv("MCP_ALLOW_WRITE", "1")
    reloaded = importlib.reload(server)
    server.reset_store()
    try:
        yield reloaded._build_http_app()
    finally:
        monkeypatch.delenv("MCP_ALLOW_WRITE", raising=False)
        importlib.reload(server)
        server.reset_store()


def _rpc(client, method, params=None, headers=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers={**HOST, **ACCEPT, **(headers or {})})


def _call(client, name, arguments=None, headers=None):
    return _rpc(client, "tools/call", {"name": name, "arguments": arguments or {}}, headers)


def _json_result(response) -> dict:
    payload = response.json()["result"]
    assert payload["isError"] is False, payload
    return json.loads(payload["content"][0]["text"])


def _error_text(response) -> str:
    payload = response.json()["result"]
    assert payload["isError"] is True, payload
    return payload["content"][0]["text"]


def _bearer(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def _xkey(key: str) -> dict:
    return {"X-API-Key": key}


def _tool_names(client, headers=None) -> set[str]:
    response = _rpc(client, "tools/list", headers=headers)
    assert response.status_code == 200, response.text
    return {tool["name"] for tool in response.json()["result"]["tools"]}


def _inject_store(monkeypatch, **overrides) -> Stubber:
    """Point server.get_store() at a Stubber-wrapped store (no network possible)."""
    env = {**S3_ENV, **{name: str(value) for name, value in overrides.items()}}
    config = S3Config.from_env(env)
    client = build_s3_client(config, config.endpoint)
    stubber = Stubber(client)
    monkeypatch.setattr(server, "_STORE", S3Store(config, clients={"cluster": client, "ready": client}))
    return stubber


def make_policy(doc: dict | None = None):
    return parse_policy(POLICY_DOC if doc is None else doc, source="<test>")


def make_scope(group: str | None, doc: dict | None = None) -> CallerScope:
    return scope_for_group(make_policy(doc), group)


def make_store(**overrides) -> tuple[S3Store, Stubber]:
    env = {**S3_ENV, **{name: str(value) for name, value in overrides.items()}}
    config = S3Config.from_env(env)
    client = build_s3_client(config, config.endpoint)
    stubber = Stubber(client)
    return S3Store(config, clients={"cluster": client, "ready": client}), stubber


def bucket_entry(name: str) -> dict:
    return {"Name": name, "CreationDate": "2026-01-02T03:04:05Z"}


def object_entry(key: str, size: int = 1) -> dict:
    return {"Key": key, "Size": size, "ETag": '"e"', "LastModified": "2026-01-02T03:04:05Z"}


def head(size: int, content_type: str = "text/plain") -> dict:
    return {"ContentLength": size, "ContentType": content_type, "ETag": '"etag"', "Metadata": {}}


def body(text: str) -> dict:
    raw = text.encode("utf-8")
    return {"Body": io.BytesIO(raw), "ContentLength": len(raw), "ContentType": "text/plain"}


# ---------------------------------------------------------------------------
# Scope construction (the policy -> (buckets, prefixes) mapping)
# ---------------------------------------------------------------------------


def test_scope_for_no_group_or_no_policy_is_legacy():
    assert scope_for_group(None, "swfs-alpha").legacy is True
    assert scope_for_group(make_policy(), None).legacy is True
    assert scope_for_group(None, None).legacy is True


def test_scope_lists_buckets_and_prefixes():
    alpha = make_scope("swfs-alpha")
    assert alpha.buckets() == (ALPHA,)
    assert alpha.prefixes() == ()
    assert alpha.legacy is False
    prefix = make_scope("swfs-prefix")
    assert prefix.buckets() == (SHARED,)
    assert prefix.prefixes() == (f"{SHARED}/logs",)


def test_scope_flags_admin_and_readonly_groups():
    assert make_scope("swfs-admins").admin is True
    assert make_scope("swfs-admins").readonly is False
    assert make_scope("swfs-readers").readonly is True
    assert make_scope("swfs-readers").admin is False


def test_a_group_the_policy_never_mentions_has_an_empty_scope():
    unlisted = make_scope("swfs-unlisted")
    assert unlisted.legacy is False
    assert unlisted.buckets() == ()
    assert unlisted.prefixes() == ()
    assert unlisted.allows(f"{ALPHA}/anything") is False


def test_scope_uses_the_shared_policy_matcher_including_deny():
    alpha = make_scope("swfs-alpha")
    assert alpha.allows(f"{ALPHA}/public/notes.txt") is True
    assert alpha.allows(f"{ALPHA}/private/secret.txt") is False  # deny wins
    assert alpha.allows(f"{BETA}/anything") is False


# ---------------------------------------------------------------------------
# Store enforcement: two groups, different buckets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        lambda store, scope: store.list_objects(BETA, scope=scope),
        lambda store, scope: store.stat_object(BETA, "k", scope=scope),
        lambda store, scope: store.search_objects(BETA, "q", scope=scope),
        lambda store, scope: store.read_text(BETA, "k", scope=scope),
        lambda store, scope: store.presign_get(BETA, "k", scope=scope),
        lambda store, scope: store.presign_put(BETA, "k", scope=scope),
        lambda store, scope: store.put_text(BETA, "k", "x", scope=scope),
        lambda store, scope: store.delete_object(BETA, "k", scope=scope),
    ],
)
def test_another_groups_bucket_is_refused_on_every_path(call):
    store, _ = make_store(MCP_ALLOW_WRITE="1")
    with pytest.raises(ScopeNotAllowedError) as excinfo:
        call(store, make_scope("swfs-alpha"))
    message = str(excinfo.value)
    assert BETA in message  # the requested bucket, so the caller can act on it
    assert GAMMA not in message  # never another team's bucket
    assert ALPHA not in message  # not even the caller's own, as a list


def test_legacy_store_call_without_a_scope_keeps_todays_behaviour():
    store, stubber = make_store()
    stubber.add_response("head_object", head(3), {"Bucket": BETA, "Key": "k"})
    stubber.activate()
    assert store.stat_object(BETA, "k")["bucket"] == BETA
    stubber.assert_no_pending_responses()


def test_a_scoped_caller_is_also_bounded_by_the_deployment_allowlist():
    store, _ = make_store(MCP_ALLOWED_BUCKETS=GAMMA)
    with pytest.raises(BucketNotAllowedError):
        store.stat_object(ALPHA, "k", scope=make_scope("swfs-alpha"))


def test_legacy_allowlist_error_does_not_echo_the_allowlist():
    """Defect: the old message printed every allowed bucket to every caller."""
    store, _ = make_store(MCP_ALLOWED_BUCKETS=f"{ALPHA},{GAMMA}")
    with pytest.raises(BucketNotAllowedError) as excinfo:
        store.stat_object(BETA, "k")
    message = str(excinfo.value)
    assert BETA in message
    assert ALPHA not in message
    assert GAMMA not in message
    assert "MCP_ALLOWED_BUCKETS" in message  # the operator-actionable part stays


# ---------------------------------------------------------------------------
# list_buckets
# ---------------------------------------------------------------------------


def test_list_buckets_is_filtered_per_group():
    for group, expected in (
        ("swfs-alpha", [ALPHA]),
        ("swfs-beta", [BETA]),
        ("swfs-empty", []),
        ("swfs-unlisted", []),
        ("swfs-admins", [ALPHA, BETA, GAMMA, SHARED]),
    ):
        store, stubber = make_store()
        stubber.add_response(
            "list_buckets", {"Buckets": [bucket_entry(name) for name in (ALPHA, BETA, GAMMA, SHARED)]}, {}
        )
        stubber.activate()
        names = [item["name"] for item in store.list_buckets(scope=make_scope(group))["buckets"]]
        assert names == expected, group
        stubber.assert_no_pending_responses()


def test_list_buckets_legacy_sees_everything():
    store, stubber = make_store()
    stubber.add_response("list_buckets", {"Buckets": [bucket_entry(name) for name in (ALPHA, BETA)]}, {})
    stubber.activate()
    names = [item["name"] for item in store.list_buckets()["buckets"]]
    assert names == [ALPHA, BETA]


def test_list_buckets_hides_a_glob_only_bucket_but_still_allows_the_glob():
    """A glob grant is enforced by the matcher but is not enumerable."""
    store, stubber = make_store()
    stubber.add_response("list_buckets", {"Buckets": [bucket_entry(name) for name in (ALPHA, GAMMA)]}, {})
    stubber.activate()
    glob_scope = make_scope("swfs-glob")
    names = [item["name"] for item in store.list_buckets(scope=glob_scope)["buckets"]]
    assert names == []  # not enumerable
    assert glob_scope.allows(f"{GAMMA}/reports/2026/x.json") is True  # but reachable
    assert glob_scope.allows(f"{GAMMA}/other/x.json") is False


# ---------------------------------------------------------------------------
# list_objects: refusal AND filtering
# ---------------------------------------------------------------------------


def test_list_objects_refuses_a_prefix_outside_the_scope():
    store, _ = make_store()
    prefix_scope = make_scope("swfs-prefix")
    with pytest.raises(ScopeNotAllowedError):
        store.list_objects(SHARED, prefix="other", scope=prefix_scope)
    with pytest.raises(ScopeNotAllowedError):
        store.list_objects(SHARED, scope=prefix_scope)  # the bucket root


def test_list_objects_allows_the_granted_prefix():
    store, stubber = make_store()
    prefix_scope = make_scope("swfs-prefix")
    stubber.add_response(
        "list_objects_v2",
        {"Contents": [object_entry("logs/a.txt")], "IsTruncated": False},
        {"Bucket": SHARED, "MaxKeys": 200, "Prefix": "logs", "Delimiter": "/"},
    )
    stubber.activate()
    result = store.list_objects(SHARED, prefix="logs", scope=prefix_scope)
    assert [obj["key"] for obj in result["objects"]] == ["logs/a.txt"]
    stubber.assert_no_pending_responses()


def test_list_objects_filters_a_result_the_gateway_should_not_have_returned():
    """Defence in depth: a gateway that ignores Prefix must not widen the scope."""
    store, stubber = make_store()
    prefix_scope = make_scope("swfs-prefix")
    stubber.add_response(
        "list_objects_v2",
        {
            "Contents": [object_entry("logs/ok.txt"), object_entry("other/leak.txt")],
            "CommonPrefixes": [{"Prefix": "logs/sub/"}, {"Prefix": "other/"}],
            "IsTruncated": False,
        },
        {"Bucket": SHARED, "MaxKeys": 200, "Prefix": "logs", "Delimiter": "/"},
    )
    stubber.activate()
    result = store.list_objects(SHARED, prefix="logs", scope=prefix_scope)
    assert [obj["key"] for obj in result["objects"]] == ["logs/ok.txt"]
    assert result["prefixes"] == ["logs/sub/"]


def test_a_prefix_grant_is_not_a_naive_string_prefix():
    prefix_scope = make_scope("swfs-prefix")
    assert prefix_scope.allows(f"{SHARED}/logs/a") is True
    assert prefix_scope.allows(f"{SHARED}/logs") is True
    assert prefix_scope.allows(f"{SHARED}/logs-other/a") is False  # sibling name
    assert prefix_scope.allows(f"{SHARED}/other/a") is False
    assert prefix_scope.allows(SHARED) is False


def test_two_prefix_grants_in_one_bucket_cannot_see_each_other():
    """The shared-bucket case: the same bucket, two teams, disjoint prefixes."""
    store, stubber = make_store()
    logs_scope = make_scope("swfs-prefix")
    other_scope = make_scope("swfs-prefix-b")
    # Both may enumerate the bucket, neither may leave its prefix.
    assert logs_scope.buckets() == other_scope.buckets() == (SHARED,)
    with pytest.raises(ScopeNotAllowedError):
        store.list_objects(SHARED, prefix="other", scope=logs_scope)
    with pytest.raises(ScopeNotAllowedError):
        store.list_objects(SHARED, prefix="logs", scope=other_scope)
    with pytest.raises(ScopeNotAllowedError):
        store.stat_object(SHARED, "other/report.csv", scope=logs_scope)
    with pytest.raises(ScopeNotAllowedError):
        store.presign_get(SHARED, "logs/report.csv", scope=other_scope)
    # And the positive side still works.
    stubber.add_response(
        "list_objects_v2",
        {"Contents": [object_entry("other/report.csv")], "IsTruncated": False},
        {"Bucket": SHARED, "MaxKeys": 200, "Prefix": "other", "Delimiter": "/"},
    )
    stubber.activate()
    result = store.list_objects(SHARED, prefix="other", scope=other_scope)
    assert [obj["key"] for obj in result["objects"]] == ["other/report.csv"]


# ---------------------------------------------------------------------------
# Canonical targets: refuse rather than reinterpret (no lossy normalisation)
# ---------------------------------------------------------------------------

#: Keys whose NORMALISED form differs from the literal key.  A scoped caller
#: granted "shared-bucket/logs" would otherwise reach them, because the policy
#: decision strips the decoration while S3 operates on the literal name.
NON_CANONICAL_KEYS = (
    "/logs/x",
    "./logs/x",
    "//logs/x",
    "logs//x",
    "logs/./x",
    "logs/../x",
    "logs/x/",
)


@pytest.mark.parametrize(
    "call",
    [
        lambda store, scope, key: store.stat_object(SHARED, key, scope=scope),
        lambda store, scope, key: store.read_text(SHARED, key, scope=scope),
        lambda store, scope, key: store.presign_get(SHARED, key, scope=scope),
        lambda store, scope, key: store.presign_put(SHARED, key, scope=scope),
        lambda store, scope, key: store.put_text(SHARED, key, "x", scope=scope),
        lambda store, scope, key: store.delete_object(SHARED, key, scope=scope),
    ],
)
@pytest.mark.parametrize("key", NON_CANONICAL_KEYS)
def test_non_canonical_keys_are_refused(call, key):
    """The literal key must already be canonical; the scope is never reinterpreted."""
    store, _ = make_store(MCP_ALLOW_WRITE="1")
    with pytest.raises(ScopeNotAllowedError) as excinfo:
        call(store, make_scope("swfs-prefix"), key)
    assert "not a canonical object path" in str(excinfo.value)


@pytest.mark.parametrize("prefix", ["/logs", "./logs", "//logs", "logs//x", "logs/", "logs/../x"])
def test_non_canonical_prefixes_are_refused(prefix):
    """A prefix is a decision target too: listing it would enumerate outside the grant."""
    store, _ = make_store()
    scope = make_scope("swfs-prefix")
    with pytest.raises(ScopeNotAllowedError) as excinfo:
        store.list_objects(SHARED, prefix=prefix, scope=scope)
    assert "not a canonical object path" in str(excinfo.value)
    with pytest.raises(ScopeNotAllowedError):
        store.search_objects(SHARED, "x", prefix=prefix, scope=scope)


def test_a_listed_entry_that_is_not_canonical_is_not_shown():
    """The result filter uses the same rule, so a gateway cannot widen the listing."""
    store, stubber = make_store()
    scope = make_scope("swfs-prefix")
    stubber.add_response(
        "list_objects_v2",
        {
            "Contents": [object_entry("logs/ok.txt"), object_entry("/logs/leak.txt")],
            "CommonPrefixes": [{"Prefix": "logs/sub/"}, {"Prefix": "/logs/evil/"}],
            "IsTruncated": False,
        },
        {"Bucket": SHARED, "MaxKeys": 200, "Prefix": "logs", "Delimiter": "/"},
    )
    stubber.activate()
    result = store.list_objects(SHARED, prefix="logs", scope=scope)
    assert [obj["key"] for obj in result["objects"]] == ["logs/ok.txt"]
    # A COMMON PREFIX keeps its trailing "/" (S3 always sends it); a key does not.
    assert result["prefixes"] == ["logs/sub/"]


def test_a_legacy_caller_may_still_use_a_non_canonical_key():
    """No scope decision is made for a legacy caller, so its behaviour is untouched."""
    store, stubber = make_store()
    stubber.add_response("head_object", head(3), {"Bucket": SHARED, "Key": "/logs/x"})
    stubber.activate()
    assert store.stat_object(SHARED, "/logs/x")["key"] == "/logs/x"
    stubber.assert_no_pending_responses()


def test_search_objects_only_scans_the_callers_scope():
    store, stubber = make_store()
    prefix_scope = make_scope("swfs-prefix")
    stubber.add_response(
        "list_objects_v2",
        {
            "Contents": [object_entry("logs/report.txt"), object_entry("other/report.txt")],
            "IsTruncated": False,
        },
        {"Bucket": SHARED, "MaxKeys": 1000, "Prefix": "logs"},
    )
    stubber.activate()
    result = store.search_objects(SHARED, "report", prefix="logs", scope=prefix_scope)
    assert [obj["key"] for obj in result["objects"]] == ["logs/report.txt"]


# ---------------------------------------------------------------------------
# Read paths inside the scope still work
# ---------------------------------------------------------------------------


def test_read_paths_work_inside_the_callers_scope():
    store, stubber = make_store()
    alpha = make_scope("swfs-alpha")
    stubber.add_response("head_object", head(5), {"Bucket": ALPHA, "Key": "notes.txt"})
    stubber.add_response("head_object", head(5), {"Bucket": ALPHA, "Key": "notes.txt"})
    stubber.add_response(
        "get_object",
        body("hello"),
        {"Bucket": ALPHA, "Key": "notes.txt", "Range": "bytes=0-4"},
    )
    stubber.activate()
    assert store.stat_object(ALPHA, "notes.txt", scope=alpha)["size"] == 5
    assert store.read_text(ALPHA, "notes.txt", scope=alpha)["text"] == "hello"
    stubber.assert_no_pending_responses()


def test_presign_works_inside_the_callers_scope():
    store, _ = make_store()
    alpha = make_scope("swfs-alpha")
    result = store.presign_get(ALPHA, "notes.txt", scope=alpha)
    assert result["url"].startswith(f"{CLUSTER}/{ALPHA}/notes.txt?")
    assert store.presign_put(ALPHA, "out.bin", scope=alpha)["method"] == "PUT"


# ---------------------------------------------------------------------------
# Read-only groups
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        lambda store, scope: store.put_text(ALPHA, "k", "x", scope=scope),
        lambda store, scope: store.delete_object(ALPHA, "k", scope=scope),
        lambda store, scope: store.presign_put(ALPHA, "k", scope=scope),
    ],
)
def test_readonly_group_cannot_write(call):
    store, _ = make_store(MCP_ALLOW_WRITE="1")
    with pytest.raises(ScopeNotAllowedError) as excinfo:
        call(store, make_scope("swfs-readers"))
    assert "read-only" in str(excinfo.value)
    assert "swfs-readers" in str(excinfo.value)


def test_readonly_group_can_still_read():
    store, stubber = make_store()
    stubber.add_response("head_object", head(2), {"Bucket": ALPHA, "Key": "k"})
    stubber.activate()
    assert store.stat_object(ALPHA, "k", scope=make_scope("swfs-readers"))["size"] == 2


def test_readonly_group_is_refused_before_the_write_switch_is_consulted():
    """The group verdict is the caller's own restriction, so it is reported first."""
    store, _ = make_store()  # MCP_ALLOW_WRITE off
    with pytest.raises(ScopeNotAllowedError):
        store.put_text(ALPHA, "k", "x", scope=make_scope("swfs-readers"))


def test_legacy_write_without_the_switch_is_still_write_disabled():
    store, _ = make_store()
    with pytest.raises(WriteDisabledError):
        store.put_text(ALPHA, "k", "x")


# ---------------------------------------------------------------------------
# whoami
# ---------------------------------------------------------------------------


def test_whoami_legacy_payload_is_unchanged():
    """The pre-groups payload, byte for byte: existing clients see no change."""
    store, _ = make_store()
    assert store.whoami() == {
        "endpoint_cluster": CLUSTER,
        "endpoint_public": None,
        "buckets_allowed": [],
        "write_enabled": False,
        "max_read_bytes": 65536,
        "presign_max_ttl": 3600,
        "presign_endpoint": "auto",
        "presign_endpoint_default": "cluster",
    }


def test_whoami_scoped_payload_reports_group_buckets_and_prefixes():
    store, _ = make_store()
    alpha = store.whoami(scope=make_scope("swfs-alpha"))
    assert alpha["group"] == "swfs-alpha"
    assert alpha["admin"] is False
    assert alpha["readonly"] is False
    assert alpha["buckets"] == [ALPHA]
    assert alpha["prefixes"] == []
    prefix = store.whoami(scope=make_scope("swfs-prefix"))
    assert prefix["buckets"] == [SHARED]
    assert prefix["prefixes"] == [f"{SHARED}/logs"]
    assert store.whoami(scope=make_scope("swfs-readers"))["readonly"] is True
    assert store.whoami(scope=make_scope("swfs-admins"))["admin"] is True


# ---------------------------------------------------------------------------
# Through the app: the key a request presents decides the scope
# ---------------------------------------------------------------------------


def test_bearer_group_key_resolves_the_group(app):
    with TestClient(app) as client:
        assert _json_result(_call(client, "whoami", headers=_bearer(ALPHA_KEY)))["group"] == "swfs-alpha"


def test_x_api_key_group_key_resolves_the_group(app):
    with TestClient(app) as client:
        assert _json_result(_call(client, "whoami", headers=_xkey(BETA_KEY)))["group"] == "swfs-beta"


def test_group_key_is_a_standalone_credential(app, monkeypatch):
    """A team key authenticates by itself - it is not in MCP_API_KEYS."""
    monkeypatch.setenv("MCP_API_KEYS", LEGACY_KEY)
    with TestClient(app) as client:
        response = _call(client, "whoami", headers=_bearer(ALPHA_KEY))
        assert response.status_code == 200
        assert _json_result(response)["group"] == "swfs-alpha"


def test_group_key_rotation_needs_no_restart(app, deployment):
    """Add a line -> the key works; remove it -> 401 even while MCP_API_KEYS lists it.

    Revocation must never increase privilege: the key below is in BOTH documents,
    and removing the group-key line still revokes it, because a configured
    group-key file is the authoritative credential source.
    """
    without_break_glass = GROUP_KEYS_TEXT.replace(f"swfs-admins: {BREAKGLASS_KEY}\n", "")
    deployment.keys_file.write_text(without_break_glass, encoding="utf-8")
    with TestClient(app) as client:
        # Still in MCP_API_KEYS, but the authoritative document no longer lists it.
        assert _call(client, "whoami", headers=_bearer(BREAKGLASS_KEY)).status_code == 401
        # Add the line while the app is running (a mounted Secret rotates in place).
        deployment.keys_file.write_text(GROUP_KEYS_TEXT, encoding="utf-8")
        result = _json_result(_call(client, "whoami", headers=_bearer(BREAKGLASS_KEY)))
        assert result["group"] == "swfs-admins"
        assert result["admin"] is True
        # Remove it again: the key is no longer a credential, anywhere.
        deployment.keys_file.write_text(without_break_glass, encoding="utf-8")
        assert _call(client, "whoami", headers=_bearer(BREAKGLASS_KEY)).status_code == 401


def test_a_key_listed_in_both_documents_is_scoped_by_its_group(app, monkeypatch):
    """The group-key file is checked first, so a duplicated key cannot escape its scope."""
    monkeypatch.setenv("MCP_API_KEYS", f"{LEGACY_KEY},{ALPHA_KEY}")
    server.reset_identity()
    with TestClient(app) as client:
        result = _json_result(_call(client, "whoami", headers=_bearer(ALPHA_KEY)))
    assert result["group"] == "swfs-alpha"
    assert result["buckets"] == [ALPHA]


def test_the_break_glass_key_is_listed_in_the_group_file(app):
    """The deployment key keeps full access by being LISTED (auditable), not by fallback."""
    with TestClient(app) as client:
        result = _json_result(_call(client, "whoami", headers=_bearer(BREAKGLASS_KEY)))
    assert result["group"] == "swfs-admins"
    assert result["admin"] is True
    assert result["readonly"] is False


def test_a_deployment_key_not_in_the_group_file_is_401(app):
    """The old fall-through (legacy/full) is gone: an unlisted deployment key is refused."""
    with TestClient(app) as client:
        assert _call(client, "whoami", headers=_bearer(LEGACY_KEY)).status_code == 401
        assert _call(client, "tools/list", headers=_bearer(LEGACY_KEY)).status_code == 401


def test_a_revoked_key_is_401_even_when_the_deployment_key_file_lists_it(app, deployment, monkeypatch, tmp_path):
    """The fleet file channel is not consulted either while group keys are configured."""
    fleet_keys = tmp_path / "api-keys"
    fleet_keys.write_text(f"{BREAKGLASS_KEY}\n", encoding="utf-8")
    monkeypatch.setenv("MCP_API_KEYS_FILE", str(fleet_keys))
    without_break_glass = GROUP_KEYS_TEXT.replace(f"swfs-admins: {BREAKGLASS_KEY}\n", "")
    deployment.keys_file.write_text(without_break_glass, encoding="utf-8")
    server.reset_identity()
    with TestClient(app) as client:
        assert _call(client, "whoami", headers=_bearer(BREAKGLASS_KEY)).status_code == 401


def test_an_anonymous_request_is_refused_when_group_keys_are_configured(app, monkeypatch):
    """Group keys are authoritative, so they also close the dev-mode "open" state."""
    monkeypatch.delenv("MCP_API_KEYS", raising=False)
    server.reset_identity()
    with TestClient(app) as client:
        assert _call(client, "whoami").status_code == 401
        assert _json_result(_call(client, "whoami", headers=_bearer(ALPHA_KEY)))["group"] == "swfs-alpha"


def test_an_empty_group_key_file_fails_closed(app, deployment):
    """Emptying the file revokes every team key (503) - it never re-enables the fallback."""
    deployment.keys_file.write_text("# all team keys revoked\n", encoding="utf-8")
    server.reset_identity()
    with TestClient(app) as client:
        assert _call(client, "whoami", headers=_bearer(ALPHA_KEY)).status_code == 503
        assert _call(client, "whoami", headers=_bearer(BREAKGLASS_KEY)).status_code == 503
        assert client.get("/healthz", headers=HOST).status_code == 200


def test_a_key_in_neither_file_is_401(app):
    with TestClient(app) as client:
        assert _call(client, "whoami", headers=_bearer("nobody-knows-this-key")).status_code == 401
        assert _call(client, "whoami").status_code == 401


def test_two_groups_cannot_see_each_others_buckets(app, monkeypatch):
    stubber = _inject_store(monkeypatch)
    for _ in range(2):
        stubber.add_response(
            "list_buckets",
            {"Buckets": [bucket_entry(name) for name in (ALPHA, BETA, GAMMA, SHARED)]},
            {},
        )
    stubber.activate()
    with TestClient(app) as client:
        alpha = _json_result(_call(client, "list_buckets", headers=_bearer(ALPHA_KEY)))
        beta = _json_result(_call(client, "list_buckets", headers=_bearer(BETA_KEY)))
    assert [item["name"] for item in alpha["buckets"]] == [ALPHA]
    assert [item["name"] for item in beta["buckets"]] == [BETA]
    stubber.assert_no_pending_responses()


def test_team_cannot_list_another_teams_objects(app, monkeypatch):
    _inject_store(monkeypatch)
    with TestClient(app) as client:
        response = _call(client, "list_objects", {"bucket": BETA}, headers=_bearer(ALPHA_KEY))
    message = _error_text(response)
    assert BETA in message
    assert GAMMA not in message
    assert ALPHA not in message


def test_team_cannot_stat_or_presign_another_teams_object(app, monkeypatch):
    _inject_store(monkeypatch)
    with TestClient(app) as client:
        for name, arguments in (
            ("stat_object", {"bucket": BETA, "key": "report.csv"}),
            ("presign_get", {"bucket": BETA, "key": "report.csv"}),
            ("presign_put", {"bucket": BETA, "key": "report.csv"}),
            ("read_text", {"bucket": BETA, "key": "report.csv"}),
            ("search_objects", {"bucket": BETA, "query": "report"}),
        ):
            response = _call(client, name, arguments, headers=_bearer(ALPHA_KEY))
            assert _error_text(response) != "", name
            assert BETA in _error_text(response), name


def test_a_non_canonical_key_is_a_tool_error_not_a_500(app, monkeypatch):
    """The refusal reaches the agent as an actionable tool error, never a crash."""
    _inject_store(monkeypatch)
    with TestClient(app) as client:
        response = _call(client, "stat_object", {"bucket": SHARED, "key": "/logs/x"}, headers=_bearer(PREFIX_KEY))
    assert response.status_code == 200
    message = _error_text(response)
    assert "not a canonical object path" in message
    assert "no leading '/'" in message


def test_a_deployment_key_unlisted_in_the_group_file_is_a_tool_401(app):
    """The revocation rule holds for the tool surface too, not just whoami."""
    with TestClient(app) as client:
        assert _call(client, "list_buckets", headers=_bearer(LEGACY_KEY)).status_code == 401


def test_whoami_never_exposes_key_material(app):
    with TestClient(app) as client:
        response = _call(client, "whoami", headers=_bearer(ALPHA_KEY))
    assert response.status_code == 200
    text = response.text
    for key in (ALPHA_KEY, BETA_KEY, LEGACY_KEY):
        assert key not in text
    result = _json_result(response)
    assert result["group"] == "swfs-alpha"
    assert result["buckets"] == [ALPHA]


def test_unlisted_group_denies_every_bucket_through_the_tools(app, monkeypatch):
    stubber = _inject_store(monkeypatch)
    stubber.add_response("list_buckets", {"Buckets": [bucket_entry(ALPHA)]}, {})
    stubber.activate()
    with TestClient(app) as client:
        result = _json_result(_call(client, "list_buckets", headers=_bearer(UNLISTED_KEY)))
        denied = _call(client, "stat_object", {"bucket": ALPHA, "key": "k"}, headers=_bearer(UNLISTED_KEY))
    assert result == {"buckets": []}
    assert "outside this caller's scope" in _error_text(denied)


def test_empty_group_scope_denies_everything(app, monkeypatch):
    stubber = _inject_store(monkeypatch)
    stubber.add_response("list_buckets", {"Buckets": [bucket_entry(ALPHA)]}, {})
    stubber.activate()
    with TestClient(app) as client:
        result = _json_result(_call(client, "list_buckets", headers=_bearer(EMPTY_KEY)))
        denied = _call(client, "presign_get", {"bucket": ALPHA, "key": "k"}, headers=_bearer(EMPTY_KEY))
    assert result == {"buckets": []}
    assert "outside this caller's scope" in _error_text(denied)


def test_admin_group_sees_every_bucket(app, monkeypatch):
    stubber = _inject_store(monkeypatch)
    stubber.add_response("list_buckets", {"Buckets": [bucket_entry(name) for name in (ALPHA, BETA)]}, {})
    stubber.activate()
    with TestClient(app) as client:
        result = _json_result(_call(client, "list_buckets", headers=_bearer(ADMIN_KEY)))
    assert [item["name"] for item in result["buckets"]] == [ALPHA, BETA]


def test_presign_put_is_registered_with_writes_off_and_refused_for_a_readonly_group(app):
    """Registration is about bytes-in-context; the read-only guarantee is per caller."""
    with TestClient(app) as client:
        assert "presign_put" in _tool_names(client, _bearer(ALPHA_KEY))  # registered, as documented
        reader = _call(client, "presign_put", {"bucket": ALPHA, "key": "out.bin"}, headers=_bearer(READER_KEY))
        writer = _call(client, "presign_put", {"bucket": ALPHA, "key": "out.bin"}, headers=_bearer(ALPHA_KEY))
    assert "read-only" in _error_text(reader)
    assert _json_result(writer)["method"] == "PUT"


def test_readonly_group_cannot_use_the_registered_write_tools(write_app, monkeypatch):
    """End to end: the write tools exist (MCP_ALLOW_WRITE=1) and the group still wins."""
    stubber = _inject_store(monkeypatch, MCP_ALLOW_WRITE="1")
    stubber.add_response(
        "put_object",
        {"ETag": '"written"'},
        {"Bucket": ALPHA, "Key": "notes.txt", "Body": b"x", "ContentType": "text/plain; charset=utf-8"},
    )
    stubber.activate()
    with TestClient(write_app) as client:
        reader = _call(
            client, "put_text", {"bucket": ALPHA, "key": "notes.txt", "text": "x"}, headers=_bearer(READER_KEY)
        )
        writer = _call(
            client, "put_text", {"bucket": ALPHA, "key": "notes.txt", "text": "x"}, headers=_bearer(ALPHA_KEY)
        )
        reader_delete = _call(
            client, "delete_object", {"bucket": ALPHA, "key": "notes.txt"}, headers=_bearer(READER_KEY)
        )
    assert "read-only" in _error_text(reader)
    assert "read-only" in _error_text(reader_delete)
    assert _json_result(writer) == {"etag": "written", "size": 1}
    stubber.assert_no_pending_responses()


# ---------------------------------------------------------------------------
# Outside a request (stdio transport, direct tool call) the legacy scope applies
# ---------------------------------------------------------------------------


def test_a_direct_tool_call_outside_a_request_is_legacy(deployment):
    """stdio/local dev has no request and no key: the pre-groups behaviour applies."""
    assert server.current_group() is None
    assert server.current_scope().legacy is True
    result = server.whoami()
    assert "group" not in result
    assert result["buckets_allowed"] == []


# ---------------------------------------------------------------------------
# Fail closed: a configured document that cannot be read
# ---------------------------------------------------------------------------


def test_invalid_policy_fails_closed(app, deployment, monkeypatch):
    deployment.policy_file.write_text("{not json", encoding="utf-8")
    server.reset_identity()
    with TestClient(app) as client:
        response = _call(client, "whoami", headers=_bearer(ALPHA_KEY))
        assert response.status_code == 503
        assert client.get("/healthz", headers=HOST).status_code == 200


def test_missing_group_keys_file_fails_closed(app, deployment):
    deployment.keys_file.unlink()
    server.reset_identity()
    with TestClient(app) as client:
        assert _call(client, "whoami", headers=_bearer(ALPHA_KEY)).status_code == 503
        assert client.get("/healthz", headers=HOST).status_code == 200


def test_invalid_group_keys_file_fails_closed(app, deployment):
    deployment.keys_file.write_text("this line has no delimiter\n", encoding="utf-8")
    server.reset_identity()
    with TestClient(app) as client:
        response = _call(client, "whoami", headers=_bearer(ALPHA_KEY))
        assert response.status_code == 503
        assert ALPHA_KEY not in response.text  # never echo key material
        assert str(deployment.keys_file) not in response.text  # nor internal paths


def test_a_broken_identity_document_does_not_break_the_probes(app, deployment, monkeypatch):
    deployment.policy_file.write_text("{not json", encoding="utf-8")
    server.reset_identity()
    stubber = _inject_store(monkeypatch)
    stubber.add_response("list_buckets", {"Buckets": []}, {})
    stubber.activate()
    with TestClient(app) as client:
        assert client.get("/healthz", headers=HOST).status_code == 200
        assert client.get("/readyz", headers=HOST).status_code == 200


# ---------------------------------------------------------------------------
# The two half-configured postures (documented, warned about at startup)
# ---------------------------------------------------------------------------


def test_policy_without_group_keys_leaves_everyone_legacy(app, deployment, monkeypatch):
    """Half-configured: team keys are unknown, the deployment key is full access."""
    monkeypatch.delenv("MCP_GROUP_KEYS_FILE", raising=False)
    server.reset_identity()
    with TestClient(app) as client:
        assert _call(client, "whoami", headers=_bearer(ALPHA_KEY)).status_code == 401
        result = _json_result(_call(client, "whoami", headers=_bearer(LEGACY_KEY)))
    assert "group" not in result  # no group keys => no scopes


def test_group_keys_without_a_policy_cannot_be_scoped(app, deployment, monkeypatch):
    """The other half-configured posture: a team key authenticates but is not scoped."""
    monkeypatch.delenv("MCP_IDENTITY_POLICY_FILE", raising=False)
    server.reset_identity()
    with TestClient(app) as client:
        result = _json_result(_call(client, "whoami", headers=_bearer(ALPHA_KEY)))
    assert "group" not in result  # no policy => nothing to enforce


def test_group_scope_is_enforced_even_when_authentication_is_open(app, deployment, monkeypatch):
    """Dev mode (no MCP_API_KEYS) must not silently widen a GROUP key."""
    monkeypatch.delenv("MCP_API_KEYS", raising=False)
    server.reset_identity()
    with TestClient(app) as client:
        result = _json_result(_call(client, "whoami", headers=_bearer(ALPHA_KEY)))
    assert result["group"] == "swfs-alpha"


# ---------------------------------------------------------------------------
# The chart -> service env contract
# ---------------------------------------------------------------------------


def test_env_var_names_match_the_chart_contract():
    """helm/templates/mcp.yaml wires these exact names; a rename here is silent."""
    assert server.IDENTITY_POLICY_ENV == "MCP_IDENTITY_POLICY_FILE"
    assert server.GROUP_KEYS_ENV == "MCP_GROUP_KEYS_FILE"


# ---------------------------------------------------------------------------
# Startup posture warnings (the only clue an operator gets)
# ---------------------------------------------------------------------------


def test_the_open_surface_warning_is_suppressed_when_group_keys_gate_it(deployment, monkeypatch, capsys):
    """MCP_API_KEYS being unset is not "open" when the group-key file gates /mcp."""
    monkeypatch.delenv("MCP_API_KEYS", raising=False)
    server.reset_identity()
    server._warn_auth_posture()
    captured = capsys.readouterr()
    assert "OPEN" not in captured.out + captured.err


def test_the_open_surface_warning_still_fires_without_group_keys(deployment, monkeypatch, capsys):
    """The single-team deployment keeps the fleet warning it has always had."""
    monkeypatch.delenv("MCP_API_KEYS", raising=False)
    monkeypatch.delenv("MCP_GROUP_KEYS_FILE", raising=False)
    server.reset_identity()
    server._warn_auth_posture()
    captured = capsys.readouterr()
    assert "OPEN" in captured.out + captured.err


def test_posture_warning_names_the_two_values_to_set(deployment, monkeypatch, capsys):
    monkeypatch.delenv("MCP_GROUP_KEYS_FILE", raising=False)
    server.reset_identity()
    server._IDENTITY_POSTURE_WARNED.clear()
    server._warn_identity_posture()
    err = capsys.readouterr().err
    assert "mcp.groupKeys.existingSecret" in err
    assert "identityPolicy.enabled" in err


def test_posture_warning_is_one_shot(deployment, monkeypatch, capsys):
    monkeypatch.delenv("MCP_GROUP_KEYS_FILE", raising=False)
    server.reset_identity()
    server._IDENTITY_POSTURE_WARNED.clear()
    server._warn_identity_posture()
    capsys.readouterr()
    server._warn_identity_posture()
    assert capsys.readouterr().err == ""


def test_no_posture_warning_when_both_documents_are_configured(deployment, capsys):
    server.reset_identity()
    server._IDENTITY_POSTURE_WARNED.clear()
    server._warn_identity_posture()
    assert capsys.readouterr().err == ""

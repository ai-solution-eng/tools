"""Unit tests for seaweedfs_mcp.s3store — the whole S3 surface, no MCP imports.

botocore's Stubber stands in for the object store, so every test is hermetic
and offline. Presigning is a CLIENT-side operation (no network, no Stubber
involvement), so the host-binding tests call the real presigner with fake
credentials and assert the URL the caller would actually fetch.

Run:  python3 -m pytest tests/test_s3store.py -v
"""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime

import pytest
from botocore.stub import Stubber
from seaweedfs_mcp.s3store import (
    DEFAULT_MAX_READ_BYTES,
    DEFAULT_PRESIGN_MAX_TTL,
    DEFAULT_PRESIGN_TTL,
    HARD_MAX_PRESIGN_TTL,
    HARD_MAX_READ_BYTES,
    MAX_LIST_LIMIT,
    MAX_PUT_TEXT_BYTES,
    MAX_READY_TIMEOUT_SECONDS,
    MAX_SEARCH_SCAN,
    MIN_READY_TIMEOUT_SECONDS,
    BinaryContentError,
    BucketNotAllowedError,
    S3AccessDeniedError,
    S3Config,
    S3ConfigError,
    S3NotFoundError,
    S3Store,
    S3StoreError,
    WriteDisabledError,
    build_s3_client,
    tls_verify_setting,
)

BASE_ENV = {
    "S3_ENDPOINT": "http://seaweedfs-s3:8333",
    "S3_ACCESS_KEY": "test-access-key",
    "S3_SECRET_KEY": "test-secret-key",
}

CLUSTER = "http://seaweedfs-s3:8333"
PUBLIC = "https://seaweedfs-s3.example.com"

MOMENT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def make_config(**overrides) -> S3Config:
    env = {**BASE_ENV, **{name: str(value) for name, value in overrides.items()}}
    return S3Config.from_env(env)


def make_store(**overrides) -> tuple[S3Store, Stubber]:
    """A store whose cluster client is Stubber-wrapped (no network possible)."""
    config = make_config(**overrides)
    client = build_s3_client(config, config.endpoint)
    stubber = Stubber(client)
    # The same stubbed client backs both roles: normal API calls and the
    # bounded readiness-probe client (a Stubber is bound to one client object).
    store = S3Store(config, clients={"cluster": client, "ready": client})
    return store, stubber


def object_entry(key: str, size: int = 1, etag: str = '"e"') -> dict:
    return {"Key": key, "Size": size, "ETag": etag, "LastModified": MOMENT}


def head_response(size: int, content_type: str | None = "text/plain", metadata: dict | None = None) -> dict:
    response = {
        "ContentLength": size,
        "ETag": '"abc"',
        "LastModified": MOMENT,
        "Metadata": metadata or {},
    }
    if content_type is not None:
        response["ContentType"] = content_type
    return response


def get_response(body: bytes, content_type: str | None = "text/plain") -> dict:
    response = {"Body": io.BytesIO(body), "ContentLength": len(body)}
    if content_type is not None:
        response["ContentType"] = content_type
    return response


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_config_defaults():
    config = make_config()
    assert config.endpoint == CLUSTER
    assert config.public_endpoint is None
    assert config.region == "us-east-1"
    assert config.allowed_buckets == ()
    assert config.max_read_bytes == DEFAULT_MAX_READ_BYTES == 65536
    assert config.presign_ttl == DEFAULT_PRESIGN_TTL == 900
    assert config.presign_max_ttl == DEFAULT_PRESIGN_MAX_TTL == 3600
    assert config.allow_write is False
    assert config.tls_verify is True
    assert config.tls_ca_file is None


@pytest.mark.parametrize("missing", ["S3_ENDPOINT", "S3_ACCESS_KEY", "S3_SECRET_KEY"])
def test_config_requires_env(missing):
    env = {name: value for name, value in BASE_ENV.items() if name != missing}
    with pytest.raises(S3ConfigError) as excinfo:
        S3Config.from_env(env)
    assert missing in str(excinfo.value)


@pytest.mark.parametrize(
    ("name", "value"),
    [("S3_ENDPOINT", "seaweedfs-s3:8333"), ("S3_PUBLIC_ENDPOINT", "ftp://example.com")],
)
def test_config_rejects_bad_scheme(name, value):
    with pytest.raises(S3ConfigError) as excinfo:
        make_config(**{name: value})
    assert name in str(excinfo.value)


def test_config_read_ceiling_is_clamped_to_hard_max():
    assert make_config(MCP_MAX_READ_BYTES=10**9).max_read_bytes == HARD_MAX_READ_BYTES
    assert make_config(MCP_MAX_READ_BYTES=0).max_read_bytes == 1


def test_config_file_bytes_max_alias():
    assert make_config(MCP_FILE_BYTES_MAX=4096).max_read_bytes == 4096


def test_config_max_read_bytes_wins_over_alias():
    config = make_config(MCP_MAX_READ_BYTES=2048, MCP_FILE_BYTES_MAX=4096)
    assert config.max_read_bytes == 2048


def test_config_rejects_non_integer_read_ceiling():
    with pytest.raises(S3ConfigError):
        make_config(MCP_MAX_READ_BYTES="lots")


def test_config_presign_ttl_clamped_into_operator_ceiling():
    config = make_config(MCP_PRESIGN_MAX_TTL=120)
    assert config.presign_max_ttl == 120
    assert config.presign_ttl == 120  # default 900 clamped down to the ceiling


def test_config_presign_max_ttl_hard_cap():
    assert make_config(MCP_PRESIGN_MAX_TTL=10**9).presign_max_ttl == HARD_MAX_PRESIGN_TTL


def test_config_allowed_buckets_csv_is_sorted_and_deduped():
    config = make_config(MCP_ALLOWED_BUCKETS=" beta, alpha ,alpha,, gamma")
    assert config.allowed_buckets == ("alpha", "beta", "gamma")


def test_config_flags():
    config = make_config(MCP_ALLOW_WRITE="1", MCP_TLS_VERIFY="0", S3_REGION="us-west-2")
    assert config.allow_write is True
    assert config.tls_verify is False
    assert config.region == "us-west-2"


def test_config_tls_ca_file_must_exist(tmp_path):
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text("not really a cert")
    config = make_config(MCP_TLS_CA_FILE=str(ca_file))
    assert tls_verify_setting(config) == str(ca_file)
    with pytest.raises(S3ConfigError):
        make_config(MCP_TLS_CA_FILE=str(tmp_path / "missing.pem"))


def test_tls_verify_setting_false_when_disabled():
    assert tls_verify_setting(make_config(MCP_TLS_VERIFY="0")) is False
    assert tls_verify_setting(make_config()) is True


# ---------------------------------------------------------------------------
# Client factory (SigV4 + path-style, the SeaweedFS contract)
# ---------------------------------------------------------------------------


def test_client_uses_sigv4_and_path_style():
    config = make_config()
    client = build_s3_client(config, config.endpoint)
    assert client.meta.config.signature_version == "s3v4"
    assert client.meta.config.s3 == {"addressing_style": "path"}
    assert client.meta.endpoint_url == CLUSTER
    assert client.meta.region_name == "us-east-1"


# ---------------------------------------------------------------------------
# Presigning — host binding is the whole point
# ---------------------------------------------------------------------------


def test_presign_get_signs_cluster_host():
    store = S3Store(make_config())
    result = store.presign_get("b1", "dir/a b.txt")
    assert result["method"] == "GET"
    assert result["endpoint_used"] == "cluster"
    assert result["expires_in"] == result["expires_in_seconds"] == DEFAULT_PRESIGN_TTL
    assert result["download_url"] == result["url"]
    assert result["url"].startswith(CLUSTER + "/b1/dir/a%20b.txt?X-Amz-Algorithm=AWS4-HMAC-SHA256")
    assert "X-Amz-Signature=" in result["url"]


def test_presign_get_auto_prefers_public_endpoint():
    store = S3Store(make_config(S3_PUBLIC_ENDPOINT=PUBLIC))
    result = store.presign_get("b1", "k.txt")
    assert result["endpoint_used"] == "public"
    assert result["url"].startswith(PUBLIC + "/b1/k.txt?")


def test_presign_get_explicit_cluster_wins_over_public():
    store = S3Store(make_config(S3_PUBLIC_ENDPOINT=PUBLIC))
    result = store.presign_get("b1", "k.txt", endpoint="cluster")
    assert result["endpoint_used"] == "cluster"
    assert result["url"].startswith(CLUSTER + "/b1/k.txt?")


def test_presign_public_without_public_endpoint_is_a_config_error():
    store = S3Store(make_config())
    with pytest.raises(S3ConfigError):
        store.presign_get("b1", "k.txt", endpoint="public")


def test_presign_rejects_unknown_endpoint():
    store = S3Store(make_config())
    with pytest.raises(S3StoreError):
        store.presign_get("b1", "k.txt", endpoint="edge")


def test_presign_ttl_none_uses_the_configured_default():
    store = S3Store(make_config(MCP_PRESIGN_TTL="120"))
    assert store.presign_get("b1", "k")["expires_in"] == 120
    assert store.presign_put("b1", "k")["expires_in"] == 120


def test_presign_ttl_is_clamped_to_operator_ceiling():
    store = S3Store(make_config(MCP_PRESIGN_MAX_TTL=120))
    assert store.presign_get("b1", "k", ttl_seconds=10**6)["expires_in"] == 120
    with pytest.raises(S3StoreError):
        store.presign_get("b1", "k", ttl_seconds=0)


def test_presign_put_binds_content_type_into_the_signature():
    store = S3Store(make_config())
    result = store.presign_put("b1", "k.bin", content_type="application/octet-stream")
    assert result["method"] == "PUT"
    assert result["headers"] == {"Content-Type": "application/octet-stream"}
    assert "X-Amz-SignedHeaders=content-type%3Bhost" in result["url"]


def test_presign_put_without_content_type_has_no_required_headers():
    store = S3Store(make_config())
    result = store.presign_put("b1", "k.bin")
    assert result["headers"] == {}
    assert "X-Amz-SignedHeaders=host" in result["url"]


# ---------------------------------------------------------------------------
# MCP_PRESIGN_ENDPOINT — the operator default an "auto" presign resolves through
# ---------------------------------------------------------------------------


def test_presign_endpoint_selector_defaults_to_auto():
    assert make_config().presign_endpoint == "auto"


@pytest.mark.parametrize("value", ["edge", "CLUSTER-ISH", "both"])
def test_config_rejects_unknown_presign_endpoint(value):
    with pytest.raises(S3ConfigError) as excinfo:
        make_config(MCP_PRESIGN_ENDPOINT=value)
    assert "MCP_PRESIGN_ENDPOINT" in str(excinfo.value)


def test_config_presign_endpoint_public_requires_a_public_endpoint():
    with pytest.raises(S3ConfigError) as excinfo:
        make_config(MCP_PRESIGN_ENDPOINT="public")
    assert "S3_PUBLIC_ENDPOINT" in str(excinfo.value)


def test_auto_presign_follows_pinned_cluster_default():
    store = S3Store(make_config(S3_PUBLIC_ENDPOINT=PUBLIC, MCP_PRESIGN_ENDPOINT="cluster"))
    result = store.presign_get("b1", "k")
    assert result["endpoint_used"] == "cluster"
    assert result["url"].startswith(CLUSTER)
    assert store.presign_endpoint_default() == "cluster"


def test_auto_presign_follows_pinned_public_default():
    store = S3Store(make_config(S3_PUBLIC_ENDPOINT=PUBLIC, MCP_PRESIGN_ENDPOINT="public"))
    result = store.presign_get("b1", "k")
    assert result["endpoint_used"] == "public"
    assert result["url"].startswith(PUBLIC)
    assert store.presign_endpoint_default() == "public"


def test_auto_presign_without_public_endpoint_uses_cluster():
    store = S3Store(make_config(MCP_PRESIGN_ENDPOINT="auto"))
    assert store.presign_get("b1", "k")["endpoint_used"] == "cluster"
    assert store.presign_endpoint_default() == "cluster"


def test_explicit_per_call_endpoint_overrides_the_pinned_default():
    pinned_cluster = S3Store(make_config(S3_PUBLIC_ENDPOINT=PUBLIC, MCP_PRESIGN_ENDPOINT="cluster"))
    assert pinned_cluster.presign_get("b1", "k", endpoint="public")["endpoint_used"] == "public"
    pinned_public = S3Store(make_config(S3_PUBLIC_ENDPOINT=PUBLIC, MCP_PRESIGN_ENDPOINT="public"))
    assert pinned_public.presign_get("b1", "k", endpoint="cluster")["endpoint_used"] == "cluster"


def test_presign_put_follows_the_pinned_default():
    store = S3Store(make_config(S3_PUBLIC_ENDPOINT=PUBLIC, MCP_PRESIGN_ENDPOINT="public"))
    result = store.presign_put("b1", "k.bin")
    assert result["endpoint_used"] == "public"
    assert result["url"].startswith(PUBLIC)


# ---------------------------------------------------------------------------
# list_buckets
# ---------------------------------------------------------------------------


def test_list_buckets_sorted_and_allowlist_filtered():
    store, stubber = make_store(MCP_ALLOWED_BUCKETS="zulu,alpha")
    stubber.add_response(
        "list_buckets",
        {
            "Buckets": [
                {"Name": "zulu", "CreationDate": MOMENT},
                {"Name": "other", "CreationDate": MOMENT},
                {"Name": "alpha", "CreationDate": MOMENT},
            ]
        },
        {},
    )
    stubber.activate()
    assert store.list_buckets() == {
        "buckets": [
            {"name": "alpha", "creation_date": "2026-01-02T03:04:05Z"},
            {"name": "zulu", "creation_date": "2026-01-02T03:04:05Z"},
        ]
    }
    stubber.assert_no_pending_responses()


def test_list_buckets_is_deterministic():
    store, stubber = make_store()
    payload = {"Buckets": [{"Name": "b", "CreationDate": MOMENT}, {"Name": "a", "CreationDate": MOMENT}]}
    stubber.add_response("list_buckets", payload, {})
    stubber.add_response("list_buckets", payload, {})
    stubber.activate()
    assert json.dumps(store.list_buckets()) == json.dumps(store.list_buckets())


# ---------------------------------------------------------------------------
# list_objects
# ---------------------------------------------------------------------------


def test_list_objects_page_shape_and_next_token():
    store, stubber = make_store()
    stubber.add_response(
        "list_objects_v2",
        {
            "Contents": [object_entry("b.txt", 2, '"e2"'), object_entry("a.txt", 1, '"e1"')],
            "CommonPrefixes": [{"Prefix": "logs/"}, {"Prefix": "data/"}],
            "IsTruncated": True,
            "NextContinuationToken": "tok-2",
        },
        {"Bucket": "b1", "MaxKeys": 200, "Prefix": "p/", "Delimiter": "/"},
    )
    stubber.activate()
    result = store.list_objects("b1", prefix="p/")
    assert [obj["key"] for obj in result["objects"]] == ["a.txt", "b.txt"]
    assert result["objects"][0] == {
        "key": "a.txt",
        "size": 1,
        "etag": "e1",
        "last_modified": "2026-01-02T03:04:05Z",
    }
    assert result["prefixes"] == ["data/", "logs/"]
    assert result["next_continuation_token"] == "tok-2"
    stubber.assert_no_pending_responses()


def test_list_objects_limit_is_capped_and_continuation_passed_through():
    store, stubber = make_store()
    stubber.add_response(
        "list_objects_v2",
        {"Contents": [], "IsTruncated": False},
        {"Bucket": "b1", "MaxKeys": MAX_LIST_LIMIT, "Delimiter": "/", "ContinuationToken": "tok-1"},
    )
    stubber.activate()
    result = store.list_objects("b1", limit=5000, continuation_token="tok-1")
    assert result == {"objects": [], "prefixes": [], "next_continuation_token": None}
    stubber.assert_no_pending_responses()


def test_list_objects_flat_listing_omits_delimiter():
    store, stubber = make_store()
    stubber.add_response(
        "list_objects_v2",
        {"Contents": [object_entry("deep/key.txt")], "IsTruncated": False},
        {"Bucket": "b1", "MaxKeys": 10},
    )
    stubber.activate()
    assert len(store.list_objects("b1", delimiter="", limit=10)["objects"]) == 1


def test_list_objects_rejects_non_positive_limit():
    store, _ = make_store()
    with pytest.raises(S3StoreError):
        store.list_objects("b1", limit=0)


# ---------------------------------------------------------------------------
# stat_object
# ---------------------------------------------------------------------------


def test_stat_object_shape():
    store, stubber = make_store()
    stubber.add_response(
        "head_object",
        head_response(42, "application/json", {"z": "last", "a": "first"}),
        {"Bucket": "b1", "Key": "dir/doc.json"},
    )
    stubber.activate()
    assert store.stat_object("b1", "dir/doc.json") == {
        "bucket": "b1",
        "key": "dir/doc.json",
        "size": 42,
        "content_type": "application/json",
        "etag": "abc",
        "last_modified": "2026-01-02T03:04:05Z",
        "metadata": {"a": "first", "z": "last"},
    }
    stubber.assert_no_pending_responses()


def test_missing_object_is_a_not_found_error():
    store, stubber = make_store()
    stubber.add_client_error(
        "head_object",
        service_error_code="NoSuchKey",
        service_message="The specified key does not exist.",
        http_status_code=404,
        expected_params={"Bucket": "b1", "Key": "nope"},
    )
    stubber.activate()
    with pytest.raises(S3NotFoundError) as excinfo:
        store.stat_object("b1", "nope")
    assert "not found" in str(excinfo.value)


def test_access_denied_is_mapped_to_its_own_error():
    store, stubber = make_store()
    stubber.add_client_error(
        "list_buckets",
        service_error_code="AccessDenied",
        service_message="Access Denied",
        http_status_code=403,
    )
    stubber.activate()
    with pytest.raises(S3AccessDeniedError) as excinfo:
        store.list_buckets()
    assert "S3_ACCESS_KEY" in str(excinfo.value)


# ---------------------------------------------------------------------------
# search_objects — bounded by design
# ---------------------------------------------------------------------------


def test_search_objects_substring_match_and_scanned_count():
    store, stubber = make_store()
    stubber.add_response(
        "list_objects_v2",
        {
            "Contents": [
                object_entry("docs/README.md"),
                object_entry("docs/report.PDF"),
                object_entry("docs/other.txt"),
            ],
            "IsTruncated": False,
        },
        {"Bucket": "b1", "MaxKeys": MAX_LIST_LIMIT, "Prefix": "docs/"},
    )
    stubber.activate()
    result = store.search_objects("b1", "read", prefix="docs/")
    assert result["scanned"] == 3
    assert result["matched"] == 1
    assert result["truncated"] is False
    assert [obj["key"] for obj in result["objects"]] == ["docs/README.md"]


def test_search_objects_limit_truncates():
    store, stubber = make_store()
    stubber.add_response(
        "list_objects_v2",
        {"Contents": [object_entry("match-1"), object_entry("match-2")], "IsTruncated": False},
        {"Bucket": "b1", "MaxKeys": MAX_LIST_LIMIT},
    )
    stubber.activate()
    result = store.search_objects("b1", "match", limit=1)
    assert result["matched"] == 1
    assert result["truncated"] is True


def test_search_objects_scan_is_bounded_at_max_search_scan():
    class PagedClient:
        """Returns endless pages of non-matching keys, counting calls."""

        def __init__(self, pages: int) -> None:
            self.pages = pages
            self.calls = 0

        def list_objects_v2(self, **_kwargs):
            page = self.pages and self.calls < self.pages
            self.calls += 1
            if not page:
                return {"Contents": [], "IsTruncated": False}
            contents = [{"Key": f"page-{self.calls}/key-{index:04d}", "Size": 1} for index in range(MAX_LIST_LIMIT)]
            return {"Contents": contents, "IsTruncated": True, "NextContinuationToken": f"tok-{self.calls}"}

    client = PagedClient(pages=10)
    store = S3Store(make_config(), clients={"cluster": client})
    result = store.search_objects("b1", "never-matches")
    assert result["scanned"] == MAX_SEARCH_SCAN
    assert result["objects"] == []
    assert result["truncated"] is True
    assert client.calls == MAX_SEARCH_SCAN // MAX_LIST_LIMIT


def test_search_objects_requires_a_query():
    store, _ = make_store()
    with pytest.raises(S3StoreError):
        store.search_objects("b1", "   ")


# ---------------------------------------------------------------------------
# read_text — caps, truncation, binary refusal
# ---------------------------------------------------------------------------


def test_read_text_returns_bounded_text():
    store, stubber = make_store()
    body = b"hello world"
    stubber.add_response("head_object", head_response(len(body)), {"Bucket": "b1", "Key": "greeting.txt"})
    stubber.add_response(
        "get_object",
        get_response(body),
        {"Bucket": "b1", "Key": "greeting.txt", "Range": "bytes=0-10"},
    )
    stubber.activate()
    result = store.read_text("b1", "greeting.txt")
    assert result == {
        "text": "hello world",
        "offset": 0,
        "bytes_returned": 11,
        "truncated": False,
        "next_offset": None,
        "content_type": "text/plain",
        "total_size": 11,
        "untrusted_content_notice": True,
    }
    stubber.assert_no_pending_responses()


def test_read_text_truncates_with_marker_and_next_offset():
    store, stubber = make_store()
    stubber.add_response("head_object", head_response(10), {"Bucket": "b1", "Key": "k"})
    stubber.add_response(
        "get_object",
        get_response(b"hello"),
        {"Bucket": "b1", "Key": "k", "Range": "bytes=0-4"},
    )
    stubber.activate()
    result = store.read_text("b1", "k", max_bytes=5)
    assert result["text"].startswith("hello")
    assert "[... truncated" in result["text"]
    assert "offset=5" in result["text"]
    assert result["bytes_returned"] == 5
    assert result["truncated"] is True
    assert result["next_offset"] == 5


def test_read_text_window_never_exceeds_server_ceiling():
    store, stubber = make_store(MCP_MAX_READ_BYTES=8)
    stubber.add_response("head_object", head_response(100), {"Bucket": "b1", "Key": "k"})
    stubber.add_response(
        "get_object",
        get_response(b"12345678"),
        {"Bucket": "b1", "Key": "k", "Range": "bytes=0-7"},
    )
    stubber.activate()
    result = store.read_text("b1", "k", max_bytes=10**9)
    assert result["bytes_returned"] == 8
    assert result["next_offset"] == 8


def test_read_text_resumes_on_a_character_boundary():
    # "héllo" is 6 UTF-8 bytes; a 2-byte window cuts the é in half.
    store, stubber = make_store()
    body = "héllo".encode()
    stubber.add_response("head_object", head_response(len(body)), {"Bucket": "b1", "Key": "k"})
    stubber.add_response("get_object", get_response(body[:2]), {"Bucket": "b1", "Key": "k", "Range": "bytes=0-1"})
    stubber.add_response("head_object", head_response(len(body)), {"Bucket": "b1", "Key": "k"})
    stubber.add_response("get_object", get_response(body[1:3]), {"Bucket": "b1", "Key": "k", "Range": "bytes=1-2"})
    stubber.activate()
    first = store.read_text("b1", "k", max_bytes=2)
    assert first["bytes_returned"] == 1
    assert first["text"].startswith("h")
    assert first["next_offset"] == 1
    second = store.read_text("b1", "k", offset=first["next_offset"], max_bytes=2)
    assert second["text"].startswith("é")
    assert second["bytes_returned"] == 2
    assert second["next_offset"] == 3


def test_read_text_offset_past_end_returns_empty_without_a_get():
    store, stubber = make_store()
    stubber.add_response("head_object", head_response(5), {"Bucket": "b1", "Key": "k"})
    stubber.activate()
    result = store.read_text("b1", "k", offset=5)
    assert result["text"] == ""
    assert result["bytes_returned"] == 0
    assert result["truncated"] is False
    assert result["next_offset"] is None
    stubber.assert_no_pending_responses()


def test_read_text_refuses_declared_binary_before_fetching_bytes():
    store, stubber = make_store()
    stubber.add_response("head_object", head_response(1234, "image/png"), {"Bucket": "b1", "Key": "logo.png"})
    stubber.activate()
    with pytest.raises(BinaryContentError) as excinfo:
        store.read_text("b1", "logo.png")
    message = str(excinfo.value)
    assert "presign_get" in message
    assert "never returns object bytes" in message
    stubber.assert_no_pending_responses()  # no get_object was issued


def test_read_text_sniffs_empty_content_type_as_utf8():
    store, stubber = make_store()
    body = b"plain text with no declared type"
    stubber.add_response("head_object", head_response(len(body), None), {"Bucket": "b1", "Key": "k"})
    stubber.add_response(
        "get_object",
        get_response(body, None),
        {"Bucket": "b1", "Key": "k", "Range": "bytes=0-31"},
    )
    stubber.activate()
    result = store.read_text("b1", "k")
    assert result["text"] == body.decode()
    assert result["content_type"] == ""


def test_read_text_refuses_undeclared_binary():
    store, stubber = make_store()
    body = b"\x89PNG\r\n\x1a\n"
    stubber.add_response("head_object", head_response(len(body), None), {"Bucket": "b1", "Key": "k"})
    stubber.add_response(
        "get_object",
        get_response(body, None),
        {"Bucket": "b1", "Key": "k", "Range": "bytes=0-7"},
    )
    stubber.activate()
    with pytest.raises(BinaryContentError):
        store.read_text("b1", "k")


def test_read_text_declared_text_with_invalid_utf8_is_replaced():
    store, stubber = make_store()
    body = b"\xff\xfe"
    stubber.add_response("head_object", head_response(len(body), "text/plain"), {"Bucket": "b1", "Key": "k"})
    stubber.add_response(
        "get_object",
        get_response(body, "text/plain"),
        {"Bucket": "b1", "Key": "k", "Range": "bytes=0-1"},
    )
    stubber.activate()
    result = store.read_text("b1", "k")
    assert result["text"] == chr(0xFFFD) * 2
    assert result["bytes_returned"] == 2


def test_read_text_rejects_negative_offset_and_zero_window():
    store, _ = make_store()
    with pytest.raises(S3StoreError):
        store.read_text("b1", "k", offset=-1)
    with pytest.raises(S3StoreError):
        store.read_text("b1", "k", max_bytes=0)


# ---------------------------------------------------------------------------
# Bucket allowlist (MCP_ALLOWED_BUCKETS)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        lambda store: store.list_objects("secret"),
        lambda store: store.stat_object("secret", "k"),
        lambda store: store.search_objects("secret", "q"),
        lambda store: store.read_text("secret", "k"),
        lambda store: store.presign_get("secret", "k"),
        lambda store: store.presign_put("secret", "k"),
    ],
)
def test_bucket_allowlist_blocks_every_read_path(call):
    store = S3Store(make_config(MCP_ALLOWED_BUCKETS="allowed"))
    with pytest.raises(BucketNotAllowedError) as excinfo:
        call(store)
    assert "MCP_ALLOWED_BUCKETS" in str(excinfo.value)


def test_bucket_allowlist_blocks_writes():
    store = S3Store(make_config(MCP_ALLOWED_BUCKETS="allowed", MCP_ALLOW_WRITE="1"))
    with pytest.raises(BucketNotAllowedError):
        store.put_text("secret", "k", "x")
    with pytest.raises(BucketNotAllowedError):
        store.delete_object("secret", "k")


def test_empty_bucket_and_key_are_rejected():
    store, _ = make_store()
    with pytest.raises(S3StoreError):
        store.stat_object("", "k")
    with pytest.raises(S3StoreError):
        store.stat_object("b1", "")


# ---------------------------------------------------------------------------
# Write surface (only meaningful when MCP_ALLOW_WRITE=1)
# ---------------------------------------------------------------------------


def test_put_text_writes_and_returns_etag_and_size():
    store, stubber = make_store(MCP_ALLOW_WRITE="1")
    stubber.add_response(
        "put_object",
        {"ETag": '"deadbeef"'},
        {"Bucket": "b1", "Key": "notes/a.txt", "Body": b"hello", "ContentType": "text/plain; charset=utf-8"},
    )
    stubber.activate()
    assert store.put_text("b1", "notes/a.txt", "hello") == {"etag": "deadbeef", "size": 5}
    stubber.assert_no_pending_responses()


def test_put_text_is_capped_at_64_kib():
    store = S3Store(make_config(MCP_ALLOW_WRITE="1"))
    with pytest.raises(S3StoreError) as excinfo:
        store.put_text("b1", "big.txt", "x" * (MAX_PUT_TEXT_BYTES + 1))
    assert "presign_put" in str(excinfo.value)


def test_write_operations_are_disabled_by_default():
    store = S3Store(make_config())
    with pytest.raises(WriteDisabledError):
        store.put_text("b1", "k", "x")
    with pytest.raises(WriteDisabledError):
        store.delete_object("b1", "k")


def test_delete_object():
    store, stubber = make_store(MCP_ALLOW_WRITE="1")
    stubber.add_response("delete_object", {}, {"Bucket": "b1", "Key": "gone.txt"})
    stubber.activate()
    assert store.delete_object("b1", "gone.txt") == {"deleted": True}
    stubber.assert_no_pending_responses()


# ---------------------------------------------------------------------------
# readiness probe (/readyz) — cheap, bounded, credential-free
# ---------------------------------------------------------------------------


def test_readiness_lists_buckets_when_no_allowlist():
    store, stubber = make_store()
    stubber.add_response("list_buckets", {"Buckets": [{"Name": "b1"}]}, {})
    stubber.activate()
    assert store.readiness() == (True, "ok")
    stubber.assert_no_pending_responses()


def test_readiness_heads_the_first_allowed_bucket():
    store, stubber = make_store(MCP_ALLOWED_BUCKETS="beta,alpha")
    stubber.add_response("head_bucket", {}, {"Bucket": "alpha"})
    stubber.activate()
    assert store.readiness() == (True, "ok")
    stubber.assert_no_pending_responses()


def test_readiness_reports_s3_failure_without_credentials():
    store, stubber = make_store()
    stubber.add_client_error(
        "list_buckets",
        service_error_code="AccessDenied",
        service_message="Access Denied",
        http_status_code=403,
    )
    stubber.activate()
    ready, reason = store.readiness()
    assert ready is False
    assert "access denied" in reason
    assert BASE_ENV["S3_ACCESS_KEY"] not in reason
    assert BASE_ENV["S3_SECRET_KEY"] not in reason


def test_readiness_connection_failure_stays_generic():
    store, stubber = make_store()
    stubber.add_client_error(
        "list_buckets",
        service_error_code="SlowDown",
        service_message="Please reduce your request rate.",
        http_status_code=503,
    )
    stubber.activate()
    ready, reason = store.readiness()
    assert ready is False
    assert "SlowDown" in reason

    class UnreachableClient:
        def list_buckets(self, **_kwargs):
            from botocore.exceptions import EndpointConnectionError

            raise EndpointConnectionError(endpoint_url="http://seaweedfs-s3:8333")

    store = S3Store(make_config(), clients={"ready": UnreachableClient()})
    ready, reason = store.readiness()
    assert ready is False
    assert "unreachable" in reason
    # A probe body is keyless-reachable: no endpoint URL, no credentials.
    assert "seaweedfs-s3" not in reason
    assert BASE_ENV["S3_SECRET_KEY"] not in reason


def test_readiness_uses_a_bounded_zero_retry_client():
    store = S3Store(make_config(MCP_READY_TIMEOUT_SECONDS="1.5"))
    ready_client = store._client_for("ready")
    assert ready_client.meta.config.read_timeout == 1.5
    assert ready_client.meta.config.connect_timeout == 1.5
    # max_attempts=0 -> total_max_attempts=1: the probe never stacks retries.
    assert ready_client.meta.config.retries["total_max_attempts"] == 1
    # The normal API client keeps the generous budget.
    assert store._client_for("cluster").meta.config.read_timeout == 30


def test_readiness_timeout_env_is_validated_and_clamped():
    assert make_config().ready_timeout_seconds == 2.0
    assert make_config(MCP_READY_TIMEOUT_SECONDS="1.5").ready_timeout_seconds == 1.5
    assert make_config(MCP_READY_TIMEOUT_SECONDS="0.001").ready_timeout_seconds == MIN_READY_TIMEOUT_SECONDS
    assert make_config(MCP_READY_TIMEOUT_SECONDS="9999").ready_timeout_seconds == MAX_READY_TIMEOUT_SECONDS
    with pytest.raises(S3ConfigError):
        make_config(MCP_READY_TIMEOUT_SECONDS="soon")


# ---------------------------------------------------------------------------
# whoami
# ---------------------------------------------------------------------------


def test_whoami_reports_effective_configuration():
    store = S3Store(
        make_config(
            S3_PUBLIC_ENDPOINT=PUBLIC,
            MCP_ALLOWED_BUCKETS="b,a",
            MCP_ALLOW_WRITE="1",
            MCP_MAX_READ_BYTES="4096",
            MCP_PRESIGN_MAX_TTL="600",
        )
    )
    assert store.whoami() == {
        "endpoint_cluster": CLUSTER,
        "endpoint_public": PUBLIC,
        "buckets_allowed": ["a", "b"],
        "write_enabled": True,
        "max_read_bytes": 4096,
        "presign_max_ttl": 600,
        "presign_endpoint": "auto",
        "presign_endpoint_default": "public",
    }

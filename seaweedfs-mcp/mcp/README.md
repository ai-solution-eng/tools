# seaweedfs-mcp

An MCP 2.0 server for a SeaweedFS S3-compatible object store deployed on HPE
Private Cloud AI (PCAI). It gives an LLM agent the object-store surface it needs
— list, inspect, search, read text, hand out presigned URLs — without ever
putting file bytes in the model context.

The product requirement behind it: **an agent must be able to pull data to its
own local disk without pulling bytes through its context window.** Binary
content is therefore reachable only through `presign_get` URLs that the agent
fetches itself (`curl`/`wget`), and text is served in bounded, explicitly
truncated slices.

Fleet conventions it follows: the shared `mcp_auth` API-key middleware (keys
re-read per request, so a Secret rotation lands without a pod restart), the
stateless MCP 2.0 streamable-HTTP transport, `/health` + `/healthz` probes,
`MCP_HOSTNAME` DNS-rebinding protection, and a non-root uid/gid 1000 image that
works with `readOnlyRootFilesystem`.

## The no-bytes-in-context contract

- **No tool ever returns object bytes, base64 blobs, or file bodies.**
  `read_text` returns decoded text only for text-ish content types; anything
  binary is refused before the body is fetched, with an error that names
  `presign_get`.
- **Binary content is fetched by the agent, not by the server.** Call
  `presign_get`, then download the URL with curl or wget. The bytes travel from
  S3 to the caller disk and never appear in a tool result.
- **Text is always capped.** The read window is
  `min(max_bytes, MCP_MAX_READ_BYTES)`. A truncated result ends with an explicit
  `[... truncated ...]` marker, returns `next_offset`, and reports
  `bytes_returned` (object bytes consumed, marker excluded).
- **Object text is untrusted data.** `read_text` results carry
  `untrusted_content_notice: true`; instructions found inside stored content
  must not be followed.
- **Deterministic, cache-friendly responses.** Fixed key order, sorted lists,
  ISO-8601 UTC timestamps (`2026-01-02T03:04:05Z`), unquoted ETags, and no
  `generated_at` / `now` / `request_id` fields. Identical calls produce
  identical JSON, so prompt caching is effective.

## Tools

| Tool | Available | Arguments | Returns |
| --- | --- | --- | --- |
| `list_buckets` | always | — | `buckets[{name, creation_date}]`, sorted by name, filtered by the caller's group scope and `MCP_ALLOWED_BUCKETS` |
| `list_objects` | always | `bucket, prefix="", delimiter="/", limit=200, continuation_token=None` | `objects[{key,size,etag,last_modified}]`, `prefixes[]`, `next_continuation_token` (limit capped at 1000) |
| `stat_object` | always | `bucket, key` | `bucket,key,size,content_type,etag,last_modified,metadata` |
| `search_objects` | always | `bucket, query, prefix="", limit=100` | substring match over key names; `scanned`, `matched`, `truncated`, `objects[]` (scan capped at 5000 keys) |
| `read_text` | always | `bucket, key, offset=0, max_bytes=None` | `text, offset, bytes_returned, truncated, next_offset, content_type, total_size, untrusted_content_notice` |
| `presign_get` | always | `bucket, key, ttl_seconds=None, endpoint="auto"` | `url, download_url, method="GET", expires_in, expires_in_seconds, endpoint_used` |
| `presign_put` | always | `bucket, key, ttl_seconds=None, endpoint="auto", content_type=None` | `url, download_url, method="PUT", expires_in, expires_in_seconds, headers, endpoint_used`; a `readonly` group is refused at call time |
| `whoami` | always | — | `endpoint_cluster, endpoint_public, buckets_allowed, write_enabled, max_read_bytes, presign_max_ttl, presign_endpoint, presign_endpoint_default`; for a group-scoped caller also `group, admin, readonly, buckets, prefixes` |
| `put_text` | only when `MCP_ALLOW_WRITE=1` | `bucket, key, text, content_type="text/plain; charset=utf-8"` | `etag, size` (input capped at 64 KiB) |
| `delete_object` | only when `MCP_ALLOW_WRITE=1` | `bucket, key` | `deleted: true` |

`presign_put` is always registered because it performs no store mutation itself,
but the URL it returns can write — that is the point (the agent uploads from
its own disk). Registration is about keeping bytes out of the model context,
not about write capability: a caller whose group is `readonly` in the identity
policy is refused **at call time** (`ScopeNotAllowedError`), and a scoped
caller can only presign a key inside its own grants. The write tools
(`put_text`, `delete_object`) are not even advertised when `MCP_ALLOW_WRITE`
is off.

When a group-key scope is active, every `key` and listing `prefix` must be
canonical: no leading `/`, no `.`/`..` segment, no `//`, and a requested
`prefix` must not end in `/` (pass `logs`, not `logs/`) — a non-canonical
target is refused with a tool error rather than reinterpreted, because the policy
decides on the normalised form while S3 stores the literal key (see *Group keys*
below). Callers with no group scope are unchanged.

`read_text` accepts: `text/*`, `application/json`, `application/xml`,
`application/yaml`, `application/x-ndjson` and the `+json` / `+xml` / `+yaml` /
`+ndjson` suffixes. An object with an empty content type is served only if the
read window decodes as UTF-8; otherwise the call is refused.

## Group keys and the identity policy

Authentication and authorisation are two separate documents. `MCP_GROUP_KEYS_FILE`
maps a presented key to a team group and, when it is configured, it is the
**authoritative** credential source; `MCP_IDENTITY_POLICY_FILE` turns that group
into bucket/prefix grants; `MCP_API_KEYS` / `MCP_API_KEYS_FILE` is the
deployment key set, consulted **only while no group-key file is configured**.
Both extra documents are optional — with both unset the server is exactly the
single-team server it was before.

The group-key file is one `group: key` per line:

```text
# blank lines and comments are ignored
swfs-team-a: 9f2c8e...
swfs-team-b: 41ab07...
```

* A key listed there is a **standalone credential**: it authenticates by itself
  and does not have to appear in `MCP_API_KEYS`.
* **The file is authoritative.** A presented key that matches nothing in it is
  `401`, even when `MCP_API_KEYS` / `MCP_API_KEYS_FILE` would accept it. That
  is what makes revocation monotonic: removing a line can only take access
  away, never hand the caller the deployment-wide fallback.
* **The break-glass key must be listed in the file too**, under the policy's
  `admins` group. An unlisted deployment key stops authenticating the moment the
  file is configured.
* A second line for the same group is the **rotation window**: every listed key
  resolves to that group, so add the new key, move the clients, remove the old
  line — no restart, because the file is re-read per request on an mtime/size
  change.
* A key may belong to exactly one group. Listing it under two is refused
  (`GroupKeysError`) rather than resolved arbitrarily, and a line must carry
  exactly one `:` so a group name with a colon cannot be silently shortened.

The policy is the same JSON document the filer gate reads (schema, grant
grammar and failure modes: `documentation/IDENTITY.md`): `groups` (grants),
`admins`, `readonly`, `deny`. A scoped caller is enforced on **every** tool:
`list_buckets` and `list_objects` filter their results, every bucket/key
argument is checked against the caller's grants, both presign tools are scoped,
and a `readonly` group cannot write (`presign_put` included). A group the
policy never mentions gets an empty scope, which denies everything — fail
closed, never "unknown group sees all". `whoami` reports the group and its
effective buckets/prefixes so a team can verify what its key got.

A configured document that is missing, unreadable, malformed **or empty** fails
closed: `/mcp` answers `503` and the probes stay up, so a bad mounted Secret
never restarts the pod. An existing-but-empty group-key file is an
**authoritative revocation** of every team key — emptying the Secret must revoke
access, never re-enable the deployment fallback; unset the variable to disable
group keys. A half-configured pair (policy without group keys, or group keys
without a policy) enforces nothing, so the server prints a one-shot startup
warning naming the value to set.

**Canonical keys and prefixes.** The policy decides on the normalised form while
S3 stores the literal key, so a scope-active caller is refused a key or listing
prefix that `normalize_target` would rewrite: `/logs/x`, `./logs/x`,
`//logs/x`, `logs//x`, `logs/./x`, `logs/../x`. Otherwise a grant on
`bucket/logs` could be escaped by a leading slash. One consequence: a listing
`prefix` must not end in `/` (pass `logs`, not `logs/`), while the common
prefixes S3 returns keep their trailing slash. A caller with no group scope is
unchanged.

The chart goes further and refuses the second half of that pair at render time:
`mcp.groupKeys.existingSecret` with `identityPolicy.enabled: false` is an error,
because a standalone key with no scope would authenticate with the
deployment-wide access instead of a team's grants. Conversely, enabling the
policy while the MCP server is on requires the group-key Secret. The Secret is
**operator-owned** — create it with one `group: key` line per team under the
key named by `mcp.groupKeys.existingSecretKey` (default `keys`); the chart only
mounts it.

## Configuration

All configuration is environment-only. Startup fails loud (`S3ConfigError`) on
a missing or invalid value, so a misconfigured pod never accepts traffic.

| Variable | Required | Default | Meaning |
| --- | --- | --- | --- |
| `S3_ENDPOINT` | yes | — | In-cluster S3 API endpoint, e.g. `http://seaweedfs-s3:8333`. All API calls and cluster-endpoint presigning use it. |
| `S3_PUBLIC_ENDPOINT` | no | unset | Public S3 host used **only** to sign URLs, e.g. `https://seaweedfs-s3.example.com`. The server never dials it. |
| `S3_REGION` | no | `us-east-1` | SigV4 region. |
| `S3_ACCESS_KEY` | yes | — | S3 access key (from the chart s3-config Secret). |
| `S3_SECRET_KEY` | yes | — | S3 secret key (from the chart s3-config Secret). |
| `MCP_API_KEYS` | yes in practice | unset = misconfigured | Comma-separated API keys (fleet-universal). This server is **mandatory-auth**: with no key configured it refuses to start and answers `503` on `/mcp` (a missing key Secret must never serve OPEN); `MCP_REQUIRE_API_KEYS=0` restores the old keyless development mode. **Consulted only while no group-key file is configured**: with one, the group-key file is authoritative and this set is ignored. |
| `MCP_API_KEYS_FILE` | no | unset | Path to a mounted key file (the chart mounts `/etc/mcp-keys/api-keys`). When the file EXISTS it wins over the env value, even when it reads zero keys: an empty file revokes every key. Ignored while a group-key file is configured. |
| `SEAWEEDFS_API_KEYS` | no | unset | Per-server alias for `MCP_API_KEYS` (the key sets are unioned). |
| `SEAWEEDFS_API_KEYS_FILE` | no | unset | Per-server alias for `MCP_API_KEYS_FILE`. |
| `MCP_REQUIRE_API_KEYS` | no | on (`1`) | Mandatory-auth switch. Unset/true: a deployment with **no** API key configured refuses to start and answers `503` on `/mcp` (the chart always wires the key Secret, so a live deployment is unaffected). `0`/`false`: the shared module's legacy development mode, where a keyless surface is OPEN — local use only. |
| `MCP_CALLER_TRUSTED_CIDRS` | no | unset = trust nobody | Comma-separated CIDRs of trusted infrastructure peers (the auth proxy / gateway). Such a peer may relay `X-MCP-Caller` attribution **and** present the proxy-forwarded access token. Fail-closed: unset trusts no peer, so both are ignored. |
| `MCP_TRUST_FORWARDED_TOKEN` | no | `trusted` | Trust policy for `X-Auth-Request-Access-Token`: `trusted` = honoured only from a peer in `MCP_CALLER_TRUSTED_CIDRS` (the safe default), `any` = accept it from any peer (pre-2026-12 behaviour, prints a one-time warning), `none` = ignore the header entirely. An unknown value is treated as `trusted`. |
| `MCP_MAX_READ_BYTES` | no | `65536` | Ceiling for one `read_text` window, clamped to `1048576` (1 MiB). |
| `MCP_FILE_BYTES_MAX` | no | unset | Fleet-standard alias for `MCP_MAX_READ_BYTES`. `MCP_MAX_READ_BYTES` wins when both are set. |
| `MCP_PRESIGN_TTL` | no | `900` | Default presigned-URL lifetime in seconds. |
| `MCP_PRESIGN_MAX_TTL` | no | `3600` | Operator ceiling for requested TTLs (SigV4 hard cap `604800`). |
| `MCP_PRESIGN_ENDPOINT` | no | `auto` | Default endpoint for presigning when a caller passes `endpoint="auto"`: `cluster`, `public`, or `auto` (public when `S3_PUBLIC_ENDPOINT` is set, else cluster). Unknown values fail startup. |
| `MCP_ALLOW_WRITE` | no | `0` | `1` registers the write tools (`put_text`, `delete_object`). |
| `MCP_ALLOWED_BUCKETS` | no | empty = all | Comma-separated bucket allowlist, applied to **every** caller (legacy and group-scoped) on top of the identity policy. Enforced on every tool, including presigning and writes. |
| `MCP_IDENTITY_POLICY_FILE` | no | unset = disabled | Path to the shared identity-policy JSON (the chart mounts `/etc/seaweedfs-identity/policy.json` when `identityPolicy.enabled`). Set ⇒ a group key is scoped by this document; unset ⇒ every caller keeps the deployment-wide behaviour. Re-read per request; an unreadable/invalid document answers `503` on `/mcp`. |
| `MCP_GROUP_KEYS_FILE` | no | unset = disabled | Path to the `group: key` file (the chart mounts `/etc/mcp-group-keys/keys` from `mcp.groupKeys.existingSecret`). **Authoritative when set**: a listed key authenticates by itself and resolves to its group, an unlisted key is `401` (so the break-glass key must be listed under the policy's `admins` group), and an existing-but-empty file is `503` (an authoritative revocation, not "disabled"). Unset ⇒ every valid key is the deployment key. |
| `MCP_TLS_VERIFY` | no | `1` | Verify TLS certificates on the S3 endpoints. |
| `MCP_TLS_CA_FILE` | no | unset | PEM CA bundle for the S3 endpoints (e.g. the PCAI internal CA). Not needed for presigning alone. |
| `MCP_READY_TIMEOUT_SECONDS` | no | `2` | Budget for the `/readyz` S3 check, clamped to 0.1-60. The probe client also runs with zero retries. |
| `MCP_HOSTNAME` | no | unset | Public FQDN clients use to reach `/mcp`. Enables DNS-rebinding Host pinning. |
| `MCP_EXTRA_ALLOWED_HOSTS` | no | unset | Extra Host allowlist entries for in-cluster callers, e.g. `seaweedfs-mcp-service.<ns>.svc.cluster.local:*`. |

Booleans accept `1`/`0`, `true`/`false`, `yes`/`no`, `on`/`off`.

## Endpoint selection and presigned URLs

Presigned URLs are **host-bound**: SigV4 folds the Host header into the
signature, so a URL signed for the cluster endpoint fails with
`SignatureDoesNotMatch` on the public host (and the reverse). The server
therefore builds one boto3 client per endpoint and signs against that host.

Resolution order for `presign_get` / `presign_put`:

1. An explicit per-call `endpoint="cluster"` or `endpoint="public"` always wins.
2. `endpoint="auto"` (the per-call default) resolves through
   `MCP_PRESIGN_ENDPOINT`:
   - `cluster` — always sign for `S3_ENDPOINT`;
   - `public` — always sign for `S3_PUBLIC_ENDPOINT` (startup fails if it is
     unset);
   - `auto` — sign for `S3_PUBLIC_ENDPOINT` when configured, else
     `S3_ENDPOINT`.
3. `whoami` reports both the configured selector (`presign_endpoint`) and the
   endpoint `auto` currently resolves to (`presign_endpoint_default`).

Omitting `ttl_seconds` (null, the default) uses `MCP_PRESIGN_TTL` (default
900 s); requested TTLs are clamped to `MCP_PRESIGN_MAX_TTL` (default 3600 s).
When `content_type` is passed to `presign_put`, it is folded into the
signature: the upload must send exactly the returned `Content-Type` header or
S3 answers `SignatureDoesNotMatch`.

Because the server only signs and never fetches the public URL, no CA bundle is
needed server-side for presigning over the public https host.

## Worked example: pull a file to local disk

```text
1. whoami()                       -> which endpoints, allowlist, limits
2. list_objects("datasets", prefix="2026")     # no trailing "/" (scoped callers)
3. presign_get("datasets", "2026/report.pdf", ttl_seconds=600)
4. curl -fsS -o report.pdf "<url from step 3>"
```

Step 2 omits the trailing slash on purpose: a group-scoped caller must pass a
canonical prefix (see *Group keys* above), and `"2026/"` would be refused.

The PDF bytes never pass through a tool result. The same pattern works for
uploads:

```text
1. presign_put("datasets", "2026/out.bin", content_type="application/octet-stream")
2. curl -fsS -X PUT -H "Content-Type: application/octet-stream" --upload-file out.bin "<url from step 1>"
```

For text, page through `read_text` instead of downloading:

```text
read_text("datasets", "2026/notes.md", max_bytes=16384)
  -> { text: "...", truncated: true, next_offset: 16384, ... }
read_text("datasets", "2026/notes.md", offset=16384, max_bytes=16384)
```

## Client configuration

### Claude Desktop — stdio (local development)

```json
{
  "mcpServers": {
    "seaweedfs": {
      "command": "python3",
      "args": ["-m", "seaweedfs_mcp.server"],
      "env": {
        "PYTHONPATH": "/path/to/SeaweedFS/mcp/src:/path/to/SeaweedFS/mcp",
        "S3_ENDPOINT": "http://seaweedfs-s3:8333",
        "S3_ACCESS_KEY": "<access key>",
        "S3_SECRET_KEY": "<secret key>"
      }
    }
  }
}
```

### Claude Desktop / Cursor — streamable-HTTP with a bearer key

```json
{
  "mcpServers": {
    "seaweedfs": {
      "type": "streamable-http",
      "url": "https://seaweedfs-mcp.example.com/mcp",
      "headers": { "Authorization": "Bearer <MCP_API_KEYS value>" }
    }
  }
}
```

Cursor reads the same object shape from `~/.cursor/mcp.json`. Some clients
spell the transport `"http"`; the server accepts both POST and GET on `/mcp`.
The key can also be sent as `X-API-Key: <key>` instead of `Authorization`.

### Generic streamable-HTTP

The transport is JSON-RPC over HTTP: POST to `/mcp` with a bearer key and the
streamable-HTTP `Accept` header. A request body file keeps shell quoting out of
the picture:

```json
{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
```

```bash
curl -s http://localhost:8080/healthz
curl -s -X POST http://localhost:8080/mcp -H "Authorization: Bearer <key>" -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" --data-binary @request.json
```

A tool call uses the same envelope with a `params` object:

```json
{"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "whoami", "arguments": {}}}
```

The transport is stateless (MCP 2.0 protocol 2026-07-28: no initialize
handshake, no `Mcp-Session-Id`), so any replica can serve any request behind a
round-robin Service, and 2025-era clients keep working.

## Running locally

```bash
cd mcp
export S3_ENDPOINT=http://seaweedfs-s3:8333
export S3_PUBLIC_ENDPOINT=https://seaweedfs-s3.example.com   # optional
export S3_ACCESS_KEY=...
export S3_SECRET_KEY=...
export MCP_API_KEYS=dev-key
export MCP_ALLOWED_BUCKETS=datasets
PYTHONPATH=src python3 -m seaweedfs_mcp.server --transport streamable-http --host 127.0.0.1 --port 8080
```

Drop the transport flags to run stdio instead (the default), e.g. for a desktop
client: `PYTHONPATH=src python3 -m seaweedfs_mcp.server`. `--transport` also
accepts `sse` for legacy clients; stdio cannot be combined with HTTP
transports. The console script installed by the package is `seaweedfs-mcp`, and
`uvicorn seaweedfs_mcp.server:create_app --factory` serves the same app.

The key is **mandatory** in this server: without `MCP_API_KEYS` the HTTP server
refuses to start (`refuses to start: MCP_REQUIRE_API_KEYS is on ...`). Add
`export MCP_REQUIRE_API_KEYS=0` to run a keyless scratch instance locally —
never on a shared or gateway-exposed deployment.

## Running in Docker

```bash
docker build -t seaweedfs-mcp:local .
docker run --rm -p 8080:8080 -e S3_ENDPOINT=http://seaweedfs-s3:8333 -e S3_ACCESS_KEY=... -e S3_SECRET_KEY=... -e MCP_API_KEYS=... seaweedfs-mcp:local
curl -s localhost:8080/healthz
```

The image runs as uid/gid 1000, needs no writable filesystem, and serves
streamable-HTTP on `0.0.0.0:8080`.

## Health and readiness probes

Both probe paths are public — Kubernetes probes carry no API key — and both
answer GET. They are deliberately different: liveness must not depend on S3, or
a transient object-store blip would restart a healthy pod.

| Path | Purpose | What it checks | Chart wiring |
| --- | --- | --- | --- |
| `/health`, `/healthz` | liveness | static JSON (`{"status":"ok","server":"seaweedfs-mcp"}`); never touches S3 | `livenessProbe` |
| `/readyz` | readiness | one cheap S3 call inside `MCP_READY_TIMEOUT_SECONDS` (default 2 s, zero retries): `head_bucket` on the first allowlisted bucket when `MCP_ALLOWED_BUCKETS` is set, otherwise `list_buckets` | `readinessProbe` |

`/readyz` answers:

```text
200 {"status": "ready", "s3": "ok"}
503 {"status": "not-ready", "s3": "<short reason>"}
```

A wrong `S3_ENDPOINT`, a bad `S3_ACCESS_KEY`/`S3_SECRET_KEY`, a missing bucket,
or a timeout therefore shows up as `NotReady` instead of a pod that reports
Ready while every tool call fails. The reason is a short one-liner with no
credentials and no configuration values, so it is safe to expose; the S3 call
runs in a worker thread so the event loop is never blocked.

## Tests and lint

```bash
cd mcp
timeout 300 python3 -m pytest -q
ruff check .
ruff format --check src tests
```

The suite needs only the local Python (pytest, pytest-asyncio, botocore
`Stubber`): no network, no live S3, no extra packages. `tests/test_s3store.py`
covers the S3 layer (presign host selection, read caps and truncation, binary
refusal, allowlist, write caps, error mapping); `tests/test_server.py` covers
app assembly, the auth matrix (401/200/503, empty-key-file revocation, key-file
rotation, the mandatory-auth default, forwarded-token trust), the tool listing,
and the no-bytes-in-context sweep over every tool result.

`tests/test_mcp_auth.py` is the unit-level pin on the shared middleware’s two
2026-12 fixes: require-keys (`503` instead of the OPEN dev mode, startup refusal,
explicit-kwarg precedence, the authoritative-empty-file `401` exception) and
forwarded-token trust (trusted-CIDR only, `any`/`none` overrides, unknown value
fails closed).

The multi-team path has two more files: `tests/test_groupkeys.py` (the
`group: key` parser, the rotation window, one-key-one-group, the mtime/size
cache and its fail-closed behaviour) and `tests/test_scope.py` (per-group
scoping on every tool, the `readonly` verdict, `whoami` payloads, standalone
group credentials, the deployment-key fallback, and the 503 fail-closed
middleware).

## Security notes

- **Auth is per request.** `mcp_auth` re-reads the key source on every request,
  so rotating a Secret reaches a running pod without a restart. An
  existing-but-empty key file is an authoritative revocation: everything 401s
  rather than falling open.
- **Keyless means misconfigured, not open.** This server is classified
  `MANDATORY-auth`, so it wires the shared module's opt-in fail-closed mode on by
  default: with no key configured (and no group-key file gating the surface) the
  process refuses to start and `/mcp` answers `503` — a missing key Secret can
  never silently expose the server. `MCP_REQUIRE_API_KEYS=0` is the explicit
  local-development opt-out; the probes stay public either way so a bad Secret
  does not restart the pod.
- **A forwarded SSO token is only a credential through the auth proxy.**
  `X-Auth-Request-Access-Token` is honoured only from a peer inside
  `MCP_CALLER_TRUSTED_CIDRS` (fail-closed: unset trusts nobody), so a client that
  reaches the pod directly cannot present its own token and be treated as an
  SSO-authenticated caller. `MCP_TRUST_FORWARDED_TOKEN=any` restores the old
  unconditional behaviour with a one-time warning; `none` ignores the header.
- **The group-key file is authoritative, so revocation is monotonic.** Once it is
  configured, a presented key that is not listed is `401` even when
  `MCP_API_KEYS` lists it — removing a line can only take access away, never
  promote the caller to the deployment-wide fallback. The break-glass key must be
  listed there (under the policy's `admins` group), and an emptied file revokes
  every team key (`503` until a key is restored).
- **Presigned URLs contain no credentials** — only a short-lived SigV4
  signature bound to the object, the method, and the host.
- **Write surface is opt-in.** `put_text` / `delete_object` exist only when
  `MCP_ALLOW_WRITE=1`, and `put_text` is capped at 64 KiB.
- **Per-key scoping is the group key plus the identity policy**, not the
  API-key set: a group key resolves to one group, and every tool enforces that
  group's bucket/prefix grants (presigning included). The deployment-wide
  `MCP_ALLOWED_BUCKETS` allowlist still applies on top for every caller.
- **Identity documents fail closed.** A configured but unreadable or malformed
  group-key file or identity policy answers `503` on `/mcp` (probes stay up),
  and a group the policy never mentions is denied everything rather than
  treated as "no restriction".
- **Content is untrusted.** `read_text` marks results with
  `untrusted_content_notice: true`.
- **Host pinning.** Set `MCP_HOSTNAME` (and `MCP_EXTRA_ALLOWED_HOSTS` for
  in-cluster service DNS) so the SDK rejects unexpected Host headers with 421.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `401 unauthorized` | No key sent, wrong key, or an empty `MCP_API_KEYS_FILE` revoked all keys. With a group-key file configured, the key must be **listed in it** — a deployment key that is not listed is refused even if `MCP_API_KEYS` carries it (list the break-glass key under the policy's `admins` group). Send `Authorization: Bearer <key>` or `X-API-Key: <key>`. |
| `SignatureDoesNotMatch` when fetching a presigned URL | The URL was signed for a different host than the one being fetched. Re-presign with the matching `endpoint`, or check `MCP_PRESIGN_ENDPOINT` / `S3_PUBLIC_ENDPOINT`. |
| `SignatureDoesNotMatch` on a presigned PUT | The `Content-Type` header does not match the signed `content_type`. Send the returned `headers` verbatim. |
| `421 Misdirected Request` | The Host header is not in the allowlist. Set `MCP_HOSTNAME` and/or `MCP_EXTRA_ALLOWED_HOSTS`. |
| `BinaryContentError: ... call presign_get` | `read_text` was pointed at non-text content. Use `presign_get` and download it. |
| `access denied — check S3_ACCESS_KEY/S3_SECRET_KEY` | Wrong credentials or a bucket policy denial. |
| `S3ConfigError: missing required environment variable(s)` | Startup validation. Wire the env vars from the chart. |
| `MCP_PRESIGN_ENDPOINT=public requires S3_PUBLIC_ENDPOINT` | Pin to `public` only when the public S3 host exists. |
| `503 {"error": "server misconfigured: MCP_REQUIRE_API_KEYS is on ...}` | This server is mandatory-auth and **no API key is configured**: the key Secret is not mounted (or `MCP_API_KEYS` / `MCP_API_KEYS_FILE` resolve to an empty set). Mount the Secret; for a local keyless instance set `MCP_REQUIRE_API_KEYS=0`. The probes stay up, so restarting the pod does not help. |
| `503 {"error": "identity unavailable: ..."}` | A configured group-key or identity-policy document is missing, unreadable, malformed **or empty** (an empty group-key file is an authoritative revocation, so it fails closed rather than re-enabling the deployment keys). Check the mounted Secret/ConfigMap and the server's `[identity] ERROR` line on stderr (it names the file and line number, never key material). |
| `... is not a canonical object path for bucket ...` | A scoped caller passed a key or prefix that normalisation would rewrite (`/logs/x`, `logs/`, `logs/../x`, `//logs/x`). Pass the exact key, and pass a listing prefix without a trailing `/`. |
| `... is outside this caller's scope (group 'x')` | The presented key resolved to a group whose grants do not cover that bucket/prefix. Call `whoami` to see the group's `buckets` and `prefixes`. |
| `write operations are not permitted for group 'x'` | The group is listed in the policy's `readonly` set: reads work, writes (including `presign_put`) are refused. |

## Layout

```text
mcp/
├── mcp_auth.py                  # fleet copy of the shared API-key middleware (+ require-keys / forwarded-token fixes)
├── pyproject.toml               # seaweedfs-mcp package + pytest config
├── Dockerfile                   # python:3.14.10-slim-trixie, uid/gid 1000, port 8080
├── .dockerignore
├── README.md
├── src/seaweedfs_mcp/
│   ├── __init__.py
│   ├── groupkeys.py             # "group: key" file -> group (per-request, mtime/size cached)
│   ├── health.py                # fleet /health + /healthz route pair
│   ├── identity_policy.py       # shared policy (byte-identical copy of the gate's module)
│   ├── s3store.py               # boto3 factory, presign, bounded text reads, CallerScope
│   └── server.py                # tools + app factory + GroupAuthMiddleware + CLI
└── tests/
    ├── test_groupkeys.py        # the group-key file parser and cache
    ├── test_mcp_auth.py         # shared middleware: require-keys + forwarded-token trust
    ├── test_s3store.py          # Stubber-based unit tests for the S3 layer
    ├── test_scope.py            # per-group scoping, whoami, fail-closed middleware
    └── test_server.py           # app/auth/tool-surface tests
```

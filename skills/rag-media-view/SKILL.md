---
name: rag-media-view
description: Use when asked to show, view, or render an image or video in a MultimodalRAG dataset (PCAI), when a rag-mcp-server /api/datasets/.../files/... URL fails to render in markdown, or when a tool result must become a viewable local file. Covers the SSO-gate root cause, fetch-to-disk rendering, and the MCP_FILE_BYTES_MAX ceiling. Do NOT use for uploading media or for dataset search itself.
---

# Viewing RAG dataset media

## The one thing to understand first

**A RAG media URL will almost never render as markdown in a browser on a different origin.** Not a harness bug, not a config mistake — a browser rule.

Two independent gates stack up:

1. **The app host sits behind oauth2-proxy.** A `CUSTOM` AuthorizationPolicy on the istio-ingressgateway 302s *every* request on that host to Keycloak before FastAPI runs. That includes the HMAC-signed `?token=` URLs the MCP server mints precisely so `<img>` tags can fetch protected media — the app-level token is never evaluated. Verified 2026-12-17: a freshly minted signed URL fetched with `curl` from the agent sandbox returned `HTTP/2 302` to `keycloak…/realms/UA/…` with `server: istio-envoy`.
2. **The gateway cookie is `SameSite=Lax`.** Lax cookies are sent on top-level navigation but NOT on cross-site subresource loads. So clicking the link works (you have a session); embedding it in a page on another origin does not (the `<img>` fires cookieless and is 302d again).
3. **The agent sandbox cannot authenticate to that host.** Direct DNS for the media host does not resolve; through the sandbox proxy the request reaches istio-envoy and gets the same 302 to Keycloak (2026-12-17: `curl` → 302, 698-byte HTML body; never media). `web_fetch` is a dead end too. Do NOT probe URL reachability, and do NOT hand-assemble a signed URL from a guessed token (that produced an invented token AND an expired one): go straight to the MCP tool `get_dataset_files(..., return_bytes: true)`, which authenticates server-side.

Measured, on a controlled host pair:

| Context | Cookie sent? | Renders? |
|---|---|---|
| Same-site `<img>` (app page -> app host) | yes | yes |
| Cross-site `<img>` (foreign page -> app host) | **no** | **no** |
| Top-level navigation (clicking the link) | yes | yes |

A same-site front end (e.g. Open WebUI on the same registrable domain) works for exactly this reason — the cookie rides along. A local harness on `127.0.0.1` is a foreign site, so it never does.

**Do not try to fix this client-side.** No CSP tweak, config flag, or harness setting changes it. The browser will not attach a Lax cookie to a cross-site subresource. Route around it.

## The working path: fetch bytes, write to disk, render the local file

**Two gateway surfaces — hybrid since 2026-12-14/17.**

- **RELAY (preferred):** top-level `<server>__<tool>` tools. Call `pcai_tools({action:"describe", server:"mm-rag"})` once to promote mm-rag; then call `mm-rag__get_dataset_files`, `mm-rag__search_dataset`, `mm-rag__get_dataset_info`, … DIRECTLY at top level (ordinary tool calls, never inside `run_code`). Promotion is per API key in Postgres, ttl 3600s rolling, survives gateway restarts; granted is not offered. Relay names never exist in the run_code tools object.
- **LOCAL MCP CLIENT:** inside `run_code`: `tools["mcp__pcai-llm-gateway__mcp_call"]({server:"mm-rag", tool:"get_dataset_files", arguments:{...}})`, with `tools["mcp__pcai-llm-gateway__mcp_catalog"]({})` to list; same gate chain. Use it when a relay tool is missing/unpromoted or when a program must consume the payload (bytes to disk). Never call both surfaces for the same effect.

**The tool is `get_dataset_files`, not `get_dataset_file_bytes`.** The standalone bytes tool is gone from the live mm-rag (2026-12-17); `get_dataset_files(file_path=<full stored name>, return_bytes: true)` is the fetch. Without `return_bytes`, an image returns metadata plus an SSO-gated `download_url` / `markdown` (which 302s cross-origin like any other URL), not bytes. `search_dataset` matched-image links are the same signed URLs — do not expect them to render in a local harness either.

**CONTEXT COST — use the local MCP client for the bytes.** A relayed `return_bytes=true` result enters the conversation verbatim, so a 200 KB photo lands as ~100k tokens of base64. Use the local MCP client INSIDE `run_code` instead: call, parse, decode, write — only the path and size reach the model. Verified end-to-end 2026-12-17 (a 1583-byte PNG fetched and written to disk):

```js
const r = await tools["mcp__pcai-llm-gateway__mcp_call"]({
  server: "mm-rag", tool: "get_dataset_files",
  arguments: {dataset_name: "<dataset>", file_path: "<full stored name>", return_bytes: true},
});
const outer = JSON.parse(r.content[0].text);   // {ok, server, tool, content:[{type:"text", text:"<JSON>"}]}
const innerText = outer.content[0].text;       // may start with "[pcai:tool-result-screen ...]"
const inner = JSON.parse(innerText.slice(innerText.indexOf("{"), innerText.lastIndexOf("}") + 1));
const buf = Buffer.from(inner.data, "base64"); // {dataset, file, size_bytes, type, mime_type, encoding:"base64", data}
await (await import("node:fs/promises")).writeFile("/abs/path/photo.png", buf);
```

Then render it with an **absolute local path** in markdown. The harness rewrites absolute paths into its own authenticated file route (`api/file?path=...`) on its own origin, so there is no cross-site fetch and no cookie problem:

```markdown
![description](/abs/path/to/photo.jpg)
```

Alternatively call the `read_image` tool on the written path — it attaches the image inline and downscales automatically. Verified with a 16 MB source.

## Filenames: two forms, only one is stable

`get_dataset_files` with no `file_path` lists the **stored** names with a 32-hex prefix: `2f2e7aee2826424fa3feb7ad2560bdef_DSC01378_preprocessed.JPG` (paginated; `limit` max 500).

- `get_dataset_files(file_path=...)` requires the **full stored name** — 2026-12-17: short `image.png` → `File 'image.png' not found in dataset 'andrew-personal-dataset'`; the full name worked.
- The REST file route also accepts the short name (uuid prefix stripped).
- The HMAC media token is bound to whichever form it was minted for — a token minted for the short name will NOT validate against the full path.

## The size ceiling

`get_dataset_files(return_bytes=true)` refuses files over `MCP_FILE_BYTES_MAX` (default **256 KiB**): `File '<f>' is N bytes — over the <max>-byte tool cap (MCP_FILE_BYTES_MAX). Use the REST API / download URL for bulk media; preprocessed previews usually fit.` There is **no offset/range parameter** — you cannot chunk around it. The check is server-side and env-only. (Text types over the cap return a PREFIX with `truncated: true` plus a `download_url` instead of a refusal.)

Measured on a real 195-image dataset: 256 KiB covers 79%, 1 MiB 90%, 4 MiB 93%, 8 MiB 95%. The tail is brutal (largest was 29 MB), so pick a sane cap rather than chasing 100%.

To raise it, set it via chart `extraEnv` (it reaches both containers):

```yaml
extraEnv:
  MCP_FILE_BYTES_MAX: "8388608"   # 8 MiB
```

Cost is **transient server RAM (~2x file size per call)** and, on the relay path, tokens; through the local-MCP `run_code` path the bytes never enter context. Watch `MCP_POOL_SIZE`: worst case is pool-size x 2 x cap of peak RAM.

## What NOT to do

- **Do not propose `--skip-auth-route` on the shared oauth2-proxy** to make URLs render. It is a platform-wide process: the flag weakens the pattern for every app behind that proxy, it strips the identity headers the app ACL check needs (`if identity is not None` — so the per-user dataset ACL silently stops being enforced), and it still does not make a tokenless URL work: the app then 403s because `registry_configured()` demands a token or password. If a gateway change is genuinely needed, ask for a host-scoped `notPaths` on that app only.
- **Do not `curl` the signed URL.** The ingress 302s to Keycloak before the app sees the token (2026-12-17), so a curl "test" proves nothing about the URL and only burns turns.
- **Do not set the cap to the largest file you can find.** Size it to the distribution you actually need and keep the pool-size multiplication in mind.
- **Do not build a local proxy** unless a *non-agent* consumer needs a stable URL (a browser tab, an external doc). For rendering inside an agent session, fetch-to-disk is simpler, has no listener to keep alive, and has no network dependency at all.

## Fast triage

| Symptom | Cause | Do |
|---|---|---|
| Image renders as bare alt text | cross-site Lax cookie, 302 to SSO | fetch bytes -> disk -> local path |
| `curl` gets 302 HTML / token "rejected" | oauth2-proxy on the ingress runs before the app; signed tokens cannot pass it | fetch via `get_dataset_files(return_bytes=true)` inside run_code |
| `over the tool cap` error | file > `MCP_FILE_BYTES_MAX` | raise via `extraEnv`, or use a `_preprocessed` variant |
| "File not found" for a name you can see | used the short name | use the full 32-hex-prefixed stored name |
| `get_dataset_file_bytes` unknown tool | removed; folded into `get_dataset_files(return_bytes=true)` | update the call |
| Nothing renders, no error | gateway 302 returned HTML to an `<img>` | same as row 1 |

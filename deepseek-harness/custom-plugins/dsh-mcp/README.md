# MCP status (`@local/dsh-mcp`)

Shows which MCP servers are connected in the chat interface. The bundle is
status-only: adding, editing, disabling, and removing MCP servers is done by
the Harness's built-in MCP connector; this plugin only reports the live
connections.

## What it shows

The browser half registers one **MCP** chip in the conversation composer dock:

- Collapsed: the status dot and how many MCP servers are connected, plus the
  number of upstream servers when a federating gateway reports them.
- Expanded: every configured MCP server with its transport, connection state,
  tool count, latency, endpoint or command, and error text, followed by the
  upstream servers behind a federating gateway.

The Host half serves the snapshot on an authenticated route
(`GET /api/mcp-status`, registered through `ctx.connection.fetch`), polled by
the browser while the chip is mounted. Request headers and credentials never
leave the Host: the wire projection whitelists fields.

Discovery reads the Loader rows and configured server entries from:

1. `@deepseek-ai/dsh-mcp-manager/server` rows and other `mcp-client` rows;
2. the built-in `mcp-manager` row's `servers` map;
3. the legacy page-managed `servers` list, when one is still present.

Streamable HTTP servers are probed with a real MCP handshake when no registered
`mcp__<name>__*` tools exist yet (`tools.getAll()` on current DSH, with the old
`tools.schemas()` fallback). Servers whose tools are already registered are
reported connected from the tool registry. `${credential:REF}` templates in
endpoint URLs and headers are resolved through the Host's `credentials` service
before a probe, so federating gateways are discovered with the real credential.
stdio servers are not spawned for a status read.

## Upstream discovery

One connection can stand for many MCP servers. Upstreams are discovered through
the same three paths, in order:

1. **MCP catalog tool** — `mcp_catalog`, `list_mcp_servers`, `list_servers`,
   `list_mcp_tools`, or a strict `list_*/get_*/show_*` name guess.
2. **REST catalog** — `{origin}/v1/mcp/server` derived from an `/mcp` URL, or an
   explicit `catalogUrl` on the server entry.
3. **Tool-name grouping** — when the catalog exists but denies access (401/403),
   upstreams are read from namespaced tool names (`server-tool`). A 404 means
   "not a gateway", so a plain server's tools are never misread.

The answer is cached per server for `upstreamTtlMs` (60 s), including the
negative one, and an in-flight probe is shared. A server with no upstreams
renders no block at all.

## Layout

```
index.js                  Host entry: re-exports the status half
client.js                 browser half: the composer-dock MCP status chip
src/status/index.js       status route, connection discovery, wire projection
src/status/probe.js       MCP handshake probe, catalog parsing, URL redaction
src/status/upstream.js    upstream discovery and caching
locale/{en,zh}.json       plugin metadata for the Plugins page
test/status/host-check.mjs  offline Host-half checks against mock MCP servers
test/status/client-check.mjs  render checks for the browser half
test/bundle-check.mjs     route, manifest, and client registration checks
```

Nothing outside this package is required; the only browser dependency is React,
which the Harness module table provides.

## The row

```yaml
- id: mcp-servers                 # kept for existing profiles; status-only now
  name: '@local/dsh-mcp'
```

The row id stays `mcp-servers` so profiles that already link this package under
that id keep loading it. It no longer owns a server list or any settings form.
Optional status settings (defaults shown):

```yaml
  config:
    routePath: /api/mcp-status      # authenticated route the browser reads
    connectionTtlMs: 5000           # reuse one probe result this long
    maxToolsListed: 24              # tool names included per connection
    probeTimeoutMs: 4000            # one endpoint probe budget
    upstreamTtlMs: 60000            # cache upstream discovery per server
    catalogTool: mcp_catalog        # preferred catalog tool name
    catalogTools: [mcp_catalog, list_mcp_servers, list_servers, list_mcp_tools]
    maxUpstreamServers: 64          # upstream rows kept per connection
```

## Requirements

- A Host with the `connection` and `tools` services (every Web profile).

## Verify

```bash
node test/bundle-check.mjs
node test/status/host-check.mjs
node test/status/client-check.mjs
```

/**
 * MCP status — Host half.
 *
 * Reports which MCP servers this Harness is connected to, and the upstream
 * servers behind a federating gateway, on an authenticated route
 * (`GET /api/mcp-status`). MCP server configuration is owned by the product's
 * built-in connector; this bundle only observes the connections it exposes.
 *
 * @module
 */

export { apply, inject } from './src/status/index.js'

"""The fleet's shared ``/health`` + ``/healthz`` probe routes.

Single-module vendored copy of the canonical
``pcai_utils/mcp_fleet_common/health.py`` (that package is the source of
truth; the rest of the fleet vendors the whole directory through
``fleet_common_sync.sh``). Only the health module is vendored here because
this server uses none of the other ``mcp_fleet_common`` modules (metrics,
audit, namespace policy) — the route pair, response bytes and semantics are
byte-identical to the fleet probe contract, which is what matters to the
chart probes and the auth middleware's public-path set.

Both paths answer the same JSON body, no auth, no lifespan coupling. The
payload may be a mapping or a zero-arg callable (re-read per request).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

__all__ = ["DEFAULT_HEALTHZ_PATH", "DEFAULT_HEALTH_PATH", "health_routes"]

DEFAULT_HEALTH_PATH = "/health"
DEFAULT_HEALTHZ_PATH = "/healthz"

PayloadLike = Mapping | Callable[[], Mapping]


def health_routes(
    payload: PayloadLike | None = None,
    *,
    server_name: str | None = None,
    health_path: str = DEFAULT_HEALTH_PATH,
    healthz_path: str = DEFAULT_HEALTHZ_PATH,
):
    """Build the ``(Route("/health"), Route("/healthz"))`` probe pair.

    *payload* is the JSON body mapping — or a zero-arg callable returning the
    mapping, evaluated per request. When *payload* is omitted, *server_name*
    builds the fleet's common shape ``{"status": "ok", "server": <name>}``.

    Returns a 2-tuple of ``starlette.routing.Route`` — spread or list() it
    into the consumer's route table, ahead of the MCP routes.
    """
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    if payload is None:
        if server_name is None:
            raise ValueError("health_routes needs payload= or server_name=")
        payload = {"status": "ok", "server": server_name}

    async def health(_request):
        body = payload() if callable(payload) else payload
        return JSONResponse(dict(body))

    return Route(health_path, health), Route(healthz_path, health)

"""
Starlette app for the MCP Streamable HTTP transport (local :8765 and Cloud Run).

Assembles, around FastMCP's own Streamable HTTP app:
  - GET /health: a liveness answer that touches neither MongoDB nor OpenAI, so a
    keep-warm ping is free and works while the database is unreachable;
  - ConsumerKeyAuthMiddleware: bearer / anonymous-lane auth (health exempt);
  - OriginSecretMiddleware (outermost, only when rag.mcp_origin_secret is set):
    rejects anything that did not come through Cloudflare, before any key lookup;
  - a background index bootstrap scoped to the podcast tools, which can neither
    block startup nor crash the process.

Middleware order matters: Starlette runs the LAST added middleware first, so the
origin guard is added after the auth middleware.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp.server.fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from api.client_ip import UNKNOWN_CLIENT_IP, origin_secret_matches, resolve_client_ip
from config import get_settings
from constants import (
    HEADER_LANGRAG_ORIGIN_AUTH,
    HTTP_STATUS_FORBIDDEN,
    MCP_HEALTH_SERVICE_KEY,
    MCP_HEALTH_SERVICE_NAME,
    MCP_HEALTH_STATUS_KEY,
    MCP_HEALTH_STATUS_OK,
    MCP_ORIGIN_GUARD_REJECTED_MESSAGE,
    MCP_ROUTE_HEALTH,
)
from db.connection import get_database
from db.mcp_indexes import ensure_mcp_indexes
from rag.mcp.auth_context import ConsumerKeyAuthMiddleware

logger = logging.getLogger(__name__)

_HTTP_SCOPE_TYPE = "http"
_GET_METHOD = "GET"

# Strong ref so the fire-and-forget bootstrap task cannot be GC'd mid-flight.
_bootstrap_tasks: set[asyncio.Task] = set()


async def health(_request: Request) -> JSONResponse:
    """Liveness probe: answers from process memory only (no MongoDB, no OpenAI)."""
    return JSONResponse({MCP_HEALTH_STATUS_KEY: MCP_HEALTH_STATUS_OK, MCP_HEALTH_SERVICE_KEY: MCP_HEALTH_SERVICE_NAME})


class OriginSecretMiddleware:
    """Reject requests lacking the edge-injected origin secret (health exempt).

    Constant-time comparison; the presented value is never logged. Lifespan and
    other non-HTTP scopes pass through untouched.
    """

    def __init__(self, app: ASGIApp, secret: str) -> None:
        self.app = app
        self._secret = secret

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != _HTTP_SCOPE_TYPE or scope["path"] == MCP_ROUTE_HEALTH:
            await self.app(scope, receive, send)
            return

        presented = Headers(scope=scope).get(HEADER_LANGRAG_ORIGIN_AUTH)
        if origin_secret_matches(presented, self._secret):
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        try:
            client_ip = resolve_client_ip(request)
        except Exception:  # noqa: BLE001 — logging context only; the 403 below still fires
            client_ip = UNKNOWN_CLIENT_IP
        peer_ip = request.client.host if request.client else UNKNOWN_CLIENT_IP
        logger.warning(
            "MCP request rejected by origin guard: missing or mismatched origin header",
            extra={
                "event": "mcp_origin_guard_rejected",
                "path": scope["path"],
                "client_ip": client_ip,
                "peer_ip": peer_ip,
                "header_present": presented is not None,
            },
        )
        response = JSONResponse({"detail": MCP_ORIGIN_GUARD_REJECTED_MESSAGE}, status_code=HTTP_STATUS_FORBIDDEN)
        await response(scope, receive, send)


async def run_index_bootstrap() -> None:
    """Ensure the podcast-tool indexes; log a failure instead of propagating it.

    Runs as a detached task, so re-raising would only surface as an
    unretrieved-task warning. The process keeps serving: /health stays green
    and a search against a missing index fails loudly per request.
    """
    try:
        db = await get_database()
        await ensure_mcp_indexes(db)
        logger.info("MCP index bootstrap complete", extra={"event": "mcp_index_bootstrap_complete"})
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(
            f"MCP index bootstrap failed; serving continues: {e}",
            extra={"event": "mcp_index_bootstrap_failed", "function": "run_index_bootstrap", "error": str(e)},
        )


def _wrap_lifespan_with_index_bootstrap(app: Starlette) -> None:
    inner_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(lifespan_app: Starlette) -> AsyncIterator[None]:
        task = asyncio.create_task(run_index_bootstrap())
        _bootstrap_tasks.add(task)
        task.add_done_callback(_bootstrap_tasks.discard)
        try:
            async with inner_lifespan(lifespan_app):
                yield
        finally:
            task.cancel()

    app.router.lifespan_context = lifespan


def build_http_app(server: FastMCP) -> Starlette:
    """Build the stateless Streamable HTTP Starlette app with health, auth and origin guard."""
    try:
        rag_settings = get_settings().rag
        server.settings.stateless_http = True
        server.custom_route(MCP_ROUTE_HEALTH, methods=[_GET_METHOD], include_in_schema=False)(health)

        app = server.streamable_http_app()
        app.add_middleware(ConsumerKeyAuthMiddleware)
        if rag_settings.mcp_origin_secret:
            app.add_middleware(OriginSecretMiddleware, secret=rag_settings.mcp_origin_secret)
            logger.info("MCP origin guard enabled", extra={"event": "mcp_origin_guard_enabled", "header": HEADER_LANGRAG_ORIGIN_AUTH})
        else:
            logger.info("MCP origin guard disabled (no RAG_MCP_ORIGIN_SECRET)", extra={"event": "mcp_origin_guard_disabled"})

        if rag_settings.mcp_ensure_indexes_on_startup:
            _wrap_lifespan_with_index_bootstrap(app)
        return app
    except Exception as e:
        logger.error(f"build_http_app failed: {e}", extra={"event": "mcp_http_app_build_failed", "function": "build_http_app", "error": str(e)})
        raise

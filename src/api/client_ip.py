"""
Shared real-client-IP resolution behind trusted proxies.

Used by both the FastAPI app (:8000, via slowapi per-IP rate limiting) and the
MCP server process (:8765, via the anonymous-principal quota lane). Kept free of
slowapi imports so the MCP process does not grow that dependency.
"""

import hmac
import ipaddress
import logging

from starlette.requests import Request

from config import get_settings
from constants import (
    HEADER_CF_CONNECTING_IP,
    HEADER_LANGRAG_CLIENT_IP,
    HEADER_LANGRAG_ORIGIN_AUTH,
    HEADER_X_FORWARDED_FOR,
)

logger = logging.getLogger(__name__)

# Fallback identity when the ASGI transport exposes no client tuple at all
# (e.g. in-process test clients). Never None so quota keys stay well-formed.
UNKNOWN_CLIENT_IP = "unknown"

_UTF8 = "utf-8"


def origin_secret_matches(presented: str | None, secret: str) -> bool:
    """Constant-time check of the edge-injected origin secret. Unset secret never matches."""
    if not secret or presented is None:
        return False
    return hmac.compare_digest(presented.encode(_UTF8), secret.encode(_UTF8))


def _edge_forwarded_client_ip(request: Request, peer: str) -> str | None:
    """The visitor IP the Cloudflare Worker forwarded, or None when not trustworthy.

    Honored only when the request carries the matching origin secret, so a
    direct caller cannot choose its own quota bucket. A missing/unparseable value
    on an authenticated request is a Worker misconfiguration: warn and let the
    caller fall back to the existing resolution.
    """
    secret = get_settings().rag.mcp_origin_secret
    if not origin_secret_matches(request.headers.get(HEADER_LANGRAG_ORIGIN_AUTH), secret):
        return None

    raw = request.headers.get(HEADER_LANGRAG_CLIENT_IP)
    try:
        return str(ipaddress.ip_address((raw or "").strip()))
    except ValueError:
        logger.warning(
            "Edge-authenticated request carried a missing or invalid client-IP header; falling back",
            extra={
                "event": "client_ip_edge_header_invalid",
                "path": request.url.path,
                "peer_ip": peer,
                "header": HEADER_LANGRAG_CLIENT_IP,
                "header_present": raw is not None,
            },
        )
        return None


def resolve_client_ip(request: Request) -> str:
    """Resolve the real client IP for per-IP limiting behind proxies.

    Behind nginx/Cloudflare the raw TCP peer is the PROXY's IP, so a per-IP
    limit collapses to one global bucket; and a raw X-Forwarded-For is
    client-spoofable. Resolution order (config-driven, see APISettings/RAGSettings):

      0. If the request carries the matching origin secret (rag.mcp_origin_secret,
         X-LangRAG-Origin-Auth), trust X-LangRAG-Client-IP set by the Cloudflare
         Worker, when it parses as an IP address.
      1. If Cloudflare is authoritative (cloudflare_authoritative=True), trust
         the CF-Connecting-IP header. Cloudflare strips a client-supplied one,
         so this is safe ONLY when Cloudflare is the sole ingress.
      2. Else, if the immediate TCP peer is in the trusted-proxy allowlist
         (trusted_proxy_ips), use the LEFTMOST X-Forwarded-For entry (the
         original client the trusted proxy recorded).
      3. Else (dev / no proxy / untrusted peer) use the raw peer address — an
         untrusted or absent XFF is never honored, so it cannot be spoofed.

    Works for both fastapi.Request and starlette.requests.Request (the former
    subclasses the latter).
    """
    try:
        settings = get_settings().api
        peer = request.client.host if request.client else UNKNOWN_CLIENT_IP

        edge_ip = _edge_forwarded_client_ip(request, peer)
        if edge_ip:
            return edge_ip

        if settings.cloudflare_authoritative:
            cf_ip = request.headers.get(HEADER_CF_CONNECTING_IP)
            if cf_ip and cf_ip.strip():
                return cf_ip.strip()

        if peer in set(settings.trusted_proxy_ips):
            xff = request.headers.get(HEADER_X_FORWARDED_FOR, "")
            leftmost = xff.split(",", 1)[0].strip() if xff else ""
            if leftmost:
                return leftmost

        return peer
    except Exception as e:
        logger.error(f"resolve_client_ip failed: {e}", extra={"event": "resolve_client_ip_failed", "function": "resolve_client_ip", "error": str(e)})
        raise

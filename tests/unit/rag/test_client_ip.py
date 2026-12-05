"""resolve_client_ip trusted-proxy resolution tests (no Docker).

The spoofing surface: X-Forwarded-For is client-controlled, so it may only be
honored when the immediate TCP peer is an allowlisted proxy; CF-Connecting-IP
may only be honored when Cloudflare is configured as the sole authoritative
ingress (it strips a client-supplied copy).
"""

import os

os.environ.setdefault("RAG_API_KEY_PEPPER", "test-pepper-do-not-use-in-prod")

import pytest
from starlette.requests import Request

from api.client_ip import UNKNOWN_CLIENT_IP, resolve_client_ip


@pytest.fixture(autouse=True)
def _reset_settings_cache():
    from config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _request(headers: dict[str, str] | None = None, peer: str | None = "10.0.0.9") -> Request:
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": raw_headers,
        "client": (peer, 55555) if peer else None,
        "query_string": b"",
    }
    return Request(scope)


def test_plain_peer_no_headers():
    assert resolve_client_ip(_request()) == "10.0.0.9"


def test_no_client_tuple_degrades_to_unknown():
    assert resolve_client_ip(_request(peer=None)) == UNKNOWN_CLIENT_IP


def test_cf_header_honored_only_when_authoritative(monkeypatch):
    from config import get_settings

    req = _request(headers={"CF-Connecting-IP": "198.51.100.42"})

    # Not authoritative (default): CF header is IGNORED (spoofable).
    assert resolve_client_ip(req) == "10.0.0.9"

    monkeypatch.setenv("API_CLOUDFLARE_AUTHORITATIVE", "true")
    get_settings.cache_clear()
    assert resolve_client_ip(req) == "198.51.100.42"


def test_xff_honored_only_from_trusted_peer(monkeypatch):
    from config import get_settings

    req = _request(headers={"X-Forwarded-For": "198.51.100.42, 10.0.0.9"})

    # Untrusted peer: spoofed XFF is IGNORED, peer wins.
    assert resolve_client_ip(req) == "10.0.0.9"

    monkeypatch.setenv("API_TRUSTED_PROXY_IPS", '["10.0.0.9"]')
    get_settings.cache_clear()
    # Trusted peer: leftmost XFF entry (the original client) wins.
    assert resolve_client_ip(req) == "198.51.100.42"


def test_cf_beats_xff_when_both_configured(monkeypatch):
    from config import get_settings

    monkeypatch.setenv("API_CLOUDFLARE_AUTHORITATIVE", "true")
    monkeypatch.setenv("API_TRUSTED_PROXY_IPS", '["10.0.0.9"]')
    get_settings.cache_clear()

    req = _request(headers={"CF-Connecting-IP": "203.0.113.1", "X-Forwarded-For": "198.51.100.42"})
    assert resolve_client_ip(req) == "203.0.113.1"


def test_blank_cf_header_falls_through(monkeypatch):
    from config import get_settings

    monkeypatch.setenv("API_CLOUDFLARE_AUTHORITATIVE", "true")
    get_settings.cache_clear()

    req = _request(headers={"CF-Connecting-IP": "   "})
    assert resolve_client_ip(req) == "10.0.0.9"


# ---- Cloudflare Worker edge header (X-LangRAG-Client-IP) -----------------------
#
# The Worker in front of Cloud Run cannot pass CF-Connecting-IP through to a
# non-Cloudflare origin, so it forwards the visitor IP in X-LangRAG-Client-IP
# alongside the origin secret. The header is honored ONLY when the request also
# carries the matching origin secret; otherwise any direct caller could pick
# their own quota bucket.

WORKER_SECRET = "worker-origin-secret"
CLOUDFLARE_EGRESS_PEER = "172.71.1.2"


def _worker_request(client_ip: str | None, auth: str | None = WORKER_SECRET) -> Request:
    headers: dict[str, str] = {}
    if auth is not None:
        headers["X-LangRAG-Origin-Auth"] = auth
    if client_ip is not None:
        headers["X-LangRAG-Client-IP"] = client_ip
    return _request(headers=headers, peer=CLOUDFLARE_EGRESS_PEER)


@pytest.fixture
def worker_secret(monkeypatch):
    from config import get_settings

    monkeypatch.setenv("RAG_MCP_ORIGIN_SECRET", WORKER_SECRET)
    get_settings.cache_clear()


@pytest.mark.parametrize("visitor_ip", ["198.51.100.77", "2001:db8::42"])
def test_worker_client_ip_honored_with_matching_origin_secret(worker_secret, visitor_ip):
    assert resolve_client_ip(_worker_request(visitor_ip)) == visitor_ip


def test_worker_client_ip_is_normalized(worker_secret):
    assert resolve_client_ip(_worker_request(" 2001:0db8:0000::0042 ")) == "2001:db8::42"


def test_worker_client_ip_ignored_with_wrong_origin_secret(worker_secret):
    assert resolve_client_ip(_worker_request("198.51.100.77", auth="guess")) == CLOUDFLARE_EGRESS_PEER


def test_worker_client_ip_ignored_without_origin_header(worker_secret):
    assert resolve_client_ip(_worker_request("198.51.100.77", auth=None)) == CLOUDFLARE_EGRESS_PEER


def test_worker_client_ip_ignored_when_secret_unset(monkeypatch):
    from config import get_settings

    monkeypatch.delenv("RAG_MCP_ORIGIN_SECRET", raising=False)
    get_settings.cache_clear()
    # Even an empty presented value must not "match" an unset secret.
    assert resolve_client_ip(_worker_request("198.51.100.77", auth="")) == CLOUDFLARE_EGRESS_PEER
    assert resolve_client_ip(_worker_request("198.51.100.77", auth="anything")) == CLOUDFLARE_EGRESS_PEER


@pytest.mark.parametrize("bad_value", ["not-an-ip", "198.51.100.300", "198.51.100.1, 10.0.0.1", ""])
def test_worker_invalid_client_ip_falls_back_and_warns(worker_secret, caplog, bad_value):
    import logging

    with caplog.at_level(logging.WARNING):
        assert resolve_client_ip(_worker_request(bad_value)) == CLOUDFLARE_EGRESS_PEER
    record = next(r for r in caplog.records if getattr(r, "event", None) == "client_ip_edge_header_invalid")
    assert record.path == "/mcp"
    assert record.peer_ip == CLOUDFLARE_EGRESS_PEER
    dumped = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert WORKER_SECRET not in dumped


def test_worker_missing_client_ip_falls_back_to_existing_resolution(worker_secret, monkeypatch, caplog):
    import logging

    from config import get_settings

    monkeypatch.setenv("API_CLOUDFLARE_AUTHORITATIVE", "true")
    get_settings.cache_clear()
    req = _request(headers={"X-LangRAG-Origin-Auth": WORKER_SECRET, "CF-Connecting-IP": "203.0.113.5"}, peer=CLOUDFLARE_EGRESS_PEER)
    with caplog.at_level(logging.WARNING):
        assert resolve_client_ip(req) == "203.0.113.5"
    assert any(getattr(r, "event", None) == "client_ip_edge_header_invalid" for r in caplog.records)


def test_worker_client_ip_beats_cf_connecting_ip(worker_secret, monkeypatch):
    from config import get_settings

    monkeypatch.setenv("API_CLOUDFLARE_AUTHORITATIVE", "true")
    get_settings.cache_clear()
    req = _request(
        headers={"X-LangRAG-Origin-Auth": WORKER_SECRET, "X-LangRAG-Client-IP": "198.51.100.77", "CF-Connecting-IP": "203.0.113.5"},
        peer=CLOUDFLARE_EGRESS_PEER,
    )
    assert resolve_client_ip(req) == "198.51.100.77"

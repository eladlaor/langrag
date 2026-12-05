"""Cloud Run readiness of the public podcast MCP HTTP app (no Docker, no MongoDB).

Pins:
  - GET /health answers 200 JSON without touching MongoDB, and is exempt from
    the origin-secret guard and from bearer auth (keep-warm pings carry neither);
  - the origin-secret guard: when RAG_MCP_ORIGIN_SECRET is set, every other
    request must carry a matching X-LangRAG-Origin-Auth header or it gets a 403
    JSON error (logged with path + client IP, never the header value); unset
    leaves local dev unchanged;
  - the Host allowlist accepts the *.run.app hostname Cloud Run delivers;
  - PORT (set by Cloud Run) drives the default HTTP port;
  - the MCP startup index bootstrap only touches collections the public tools
    read, never agent_memories / discussions, and a failure in it cannot crash
    or block the app;
  - hybrid ($rankFusion) retrieval can be switched off via RAG_HYBRID_ENABLED;
  - importing the server does not pull the LLM-judge / Langfuse stacks.
"""

import logging
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from starlette.testclient import TestClient

import config as config_module
from constants import (
    COLLECTION_AGENT_MEMORIES,
    COLLECTION_DISCUSSIONS,
    HEADER_LANGRAG_ORIGIN_AUTH,
    HTTP_STATUS_FORBIDDEN,
    HTTP_STATUS_OK,
    MCP_HTTP_DEFAULT_PORT,
    MCP_ROUTE_HEALTH,
    MCP_SERVER_INDEXED_COLLECTIONS,
)
from rag.mcp import auth_context
from rag.mcp import http_app as http_app_module
from rag.mcp.server import build_server, resolve_default_http_port

SECRET = "origin-secret-for-tests"
RUN_APP_HOST = "langrag-mcp-abc123-ew.a.run.app"
PUBLIC_HOST = "mcp.langrag.ai"
MCP_PATH = "/mcp"

INITIALIZE_BODY = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}},
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    # sse-starlette keeps a process-global exit Event bound to the first test's
    # event loop; reset it so each TestClient's SSE response gets a fresh one.
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit_event = None
    monkeypatch.setenv("RAG_MCP_ENSURE_INDEXES_ON_STARTUP", "false")
    monkeypatch.delenv("RAG_MCP_ORIGIN_SECRET", raising=False)
    monkeypatch.delenv("RAG_MCP_ALLOWED_HOSTS", raising=False)
    config_module.get_settings.cache_clear()
    auth_context.set_current_key_record(None)
    yield
    config_module.get_settings.cache_clear()
    auth_context.set_current_key_record(None)


@pytest.fixture
def no_db(monkeypatch):
    """Any MongoDB access from the code under test fails the test."""
    boom = AsyncMock(side_effect=AssertionError("MongoDB must not be touched"))
    monkeypatch.setattr(auth_context, "get_database", boom)
    monkeypatch.setattr(http_app_module, "get_database", boom)
    return boom


def _client() -> TestClient:
    app = http_app_module.build_http_app(build_server(public_mode=True))
    return TestClient(app, base_url=f"https://{RUN_APP_HOST}")


# ---- /health ------------------------------------------------------------------


def test_health_returns_200_json_without_db(no_db):
    with _client() as client:
        resp = client.get(MCP_ROUTE_HEALTH)
    assert resp.status_code == HTTP_STATUS_OK
    assert resp.json()["status"] == "ok"
    no_db.assert_not_called()


def test_health_exempt_from_origin_guard_and_bearer_auth(monkeypatch, no_db):
    monkeypatch.setenv("RAG_MCP_ORIGIN_SECRET", SECRET)
    monkeypatch.setenv("RAG_MCP_ANONYMOUS_ENABLED", "false")
    config_module.get_settings.cache_clear()
    with _client() as client:
        resp = client.get(MCP_ROUTE_HEALTH)
    assert resp.status_code == HTTP_STATUS_OK


# ---- origin-secret guard -------------------------------------------------------


def test_guard_rejects_missing_header(monkeypatch, no_db, caplog):
    monkeypatch.setenv("RAG_MCP_ORIGIN_SECRET", SECRET)
    config_module.get_settings.cache_clear()
    with caplog.at_level(logging.WARNING), _client() as client:
        resp = client.post(MCP_PATH, json=INITIALIZE_BODY, headers=MCP_HEADERS)
    assert resp.status_code == HTTP_STATUS_FORBIDDEN
    assert "detail" in resp.json()
    record = next(r for r in caplog.records if getattr(r, "event", None) == "mcp_origin_guard_rejected")
    assert record.path == MCP_PATH
    assert record.client_ip


def test_guard_rejects_wrong_header_and_never_logs_it(monkeypatch, no_db, caplog):
    monkeypatch.setenv("RAG_MCP_ORIGIN_SECRET", SECRET)
    config_module.get_settings.cache_clear()
    wrong = "attacker-guess-value"
    with caplog.at_level(logging.DEBUG), _client() as client:
        resp = client.post(MCP_PATH, json=INITIALIZE_BODY, headers={**MCP_HEADERS, HEADER_LANGRAG_ORIGIN_AUTH: wrong})
    assert resp.status_code == HTTP_STATUS_FORBIDDEN
    dumped = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert wrong not in dumped
    assert SECRET not in dumped


def test_guard_admits_matching_header(monkeypatch, no_db):
    monkeypatch.setenv("RAG_MCP_ORIGIN_SECRET", SECRET)
    config_module.get_settings.cache_clear()
    with _client() as client:
        resp = client.post(MCP_PATH, json=INITIALIZE_BODY, headers={**MCP_HEADERS, HEADER_LANGRAG_ORIGIN_AUTH: SECRET})
    assert resp.status_code == HTTP_STATUS_OK
    assert "serverInfo" in resp.text


def test_guard_rejects_before_bearer_auth_touches_db(monkeypatch, no_db):
    """A bypassing caller with a bogus bearer must be stopped before any key lookup."""
    monkeypatch.setenv("RAG_MCP_ORIGIN_SECRET", SECRET)
    config_module.get_settings.cache_clear()
    with _client() as client:
        resp = client.post(MCP_PATH, json=INITIALIZE_BODY, headers={**MCP_HEADERS, "Authorization": "Bearer bogus"})
    assert resp.status_code == HTTP_STATUS_FORBIDDEN
    no_db.assert_not_called()


def test_no_secret_configured_leaves_behavior_unchanged(no_db):
    with _client() as client:
        resp = client.post(MCP_PATH, json=INITIALIZE_BODY, headers=MCP_HEADERS)
    assert resp.status_code == HTTP_STATUS_OK
    assert "serverInfo" in resp.text


# ---- Host allowlist with the run.app hostname ----------------------------------


def test_host_allowlist_accepts_run_app_host(monkeypatch, no_db):
    monkeypatch.setenv("RAG_MCP_ALLOWED_HOSTS", f"{PUBLIC_HOST},{RUN_APP_HOST}")
    config_module.get_settings.cache_clear()
    with _client() as client:
        resp = client.post(MCP_PATH, json=INITIALIZE_BODY, headers=MCP_HEADERS)
    assert resp.status_code == HTTP_STATUS_OK


def test_host_allowlist_still_rejects_unknown_host(monkeypatch, no_db):
    monkeypatch.setenv("RAG_MCP_ALLOWED_HOSTS", PUBLIC_HOST)
    config_module.get_settings.cache_clear()
    with _client() as client:
        resp = client.post(MCP_PATH, json=INITIALIZE_BODY, headers=MCP_HEADERS)
    assert resp.status_code == 421


def test_host_allowlist_accepts_public_origin_via_run_app_host(monkeypatch, no_db):
    """Cloudflare rewrites Host to run.app but a browser Origin stays the public host."""
    monkeypatch.setenv("RAG_MCP_ALLOWED_HOSTS", f"{PUBLIC_HOST},{RUN_APP_HOST}")
    config_module.get_settings.cache_clear()
    with _client() as client:
        resp = client.post(MCP_PATH, json=INITIALIZE_BODY, headers={**MCP_HEADERS, "Origin": f"https://{PUBLIC_HOST}"})
    assert resp.status_code == HTTP_STATUS_OK


# ---- PORT ----------------------------------------------------------------------


def test_port_env_drives_default_port(monkeypatch):
    monkeypatch.setenv("PORT", "8080")
    assert resolve_default_http_port() == 8080


def test_default_port_without_env(monkeypatch):
    monkeypatch.delenv("PORT", raising=False)
    assert resolve_default_http_port() == MCP_HTTP_DEFAULT_PORT


# ---- index bootstrap scoping ----------------------------------------------------


class _FakeCollection:
    def __init__(self, name: str, log: list):
        self.name = name
        self._log = log

    async def create_index(self, keys, **options):
        self._log.append(self.name)


class _FakeDb:
    def __init__(self):
        self.touched: list[str] = []

    def __getitem__(self, name):
        return _FakeCollection(name, self.touched)


async def test_mcp_indexes_only_touch_mcp_collections(monkeypatch):
    from db import mcp_indexes

    vector = AsyncMock()
    lexical = AsyncMock(return_value=True)
    monkeypatch.setattr(mcp_indexes, "_ensure_vector_search_index", vector)
    monkeypatch.setattr(mcp_indexes, "_ensure_lexical_search_index", lexical)
    db = _FakeDb()

    await mcp_indexes.ensure_mcp_indexes(db)

    assert set(db.touched) <= set(MCP_SERVER_INDEXED_COLLECTIONS)
    assert COLLECTION_AGENT_MEMORIES not in db.touched
    assert COLLECTION_DISCUSSIONS not in db.touched
    vector.assert_awaited_once()
    lexical.assert_awaited_once()


async def test_mcp_indexes_skip_lexical_when_hybrid_disabled(monkeypatch):
    from db import mcp_indexes

    monkeypatch.setenv("RAG_HYBRID_ENABLED", "false")
    config_module.get_settings.cache_clear()
    lexical = AsyncMock(return_value=False)
    monkeypatch.setattr(mcp_indexes, "_ensure_vector_search_index", AsyncMock())
    monkeypatch.setattr(mcp_indexes, "_ensure_lexical_search_index", lexical)

    await mcp_indexes.ensure_mcp_indexes(_FakeDb())

    lexical.assert_not_awaited()


def test_mcp_indexes_never_reference_unused_search_indexes():
    from db import mcp_indexes

    source = Path(mcp_indexes.__file__).read_text()
    assert "agent_memory" not in source
    assert "_ensure_discussion_vector_index" not in source


def test_index_bootstrap_failure_cannot_crash_or_block_app(monkeypatch, caplog):
    """An over-limit / unreachable-DB failure is logged; /health keeps answering."""
    monkeypatch.setenv("RAG_MCP_ENSURE_INDEXES_ON_STARTUP", "true")
    config_module.get_settings.cache_clear()
    monkeypatch.setattr(http_app_module, "get_database", AsyncMock(return_value=_FakeDb()))
    monkeypatch.setattr(
        http_app_module,
        "ensure_mcp_indexes",
        AsyncMock(side_effect=RuntimeError("The maximum number of FTS indexes has been reached for this instance size.")),
    )
    with caplog.at_level(logging.ERROR), _client() as client:
        resp = client.get(MCP_ROUTE_HEALTH)
        assert resp.status_code == HTTP_STATUS_OK
    assert any(getattr(r, "event", None) == "mcp_index_bootstrap_failed" for r in caplog.records)


# ---- hybrid toggle -------------------------------------------------------------


def test_hybrid_toggle_is_env_configurable(monkeypatch):
    monkeypatch.setenv("RAG_HYBRID_ENABLED", "false")
    config_module.get_settings.cache_clear()
    assert config_module.get_settings().rag.hybrid_enabled is False


# ---- cold-start import surface -------------------------------------------------


def test_server_import_does_not_load_llm_judge_or_langfuse():
    probe = "import sys, rag.mcp.server; heavy = [m for m in ('langchain_openai', 'langfuse', 'rag.evaluation.runtime.judge', 'rag.generation.rag_chain') if m in sys.modules]; print(','.join(heavy))"
    src_dir = Path(__file__).resolve().parents[3] / "src"
    out = subprocess.run([sys.executable, "-c", probe], cwd=src_dir, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == ""


# ---- Worker-forwarded client IP drives the keyless per-IP quota -----------------

WORKER_VISITOR_IP = "198.51.100.77"
HEADER_WORKER_CLIENT_IP = "X-LangRAG-Client-IP"
SEARCH_CALL_BODY = {
    "jsonrpc": "2.0",
    "id": 2,
    "method": "tools/call",
    "params": {"name": "search_podcasts", "arguments": {"query": "what is rag"}},
}


class _RecordingQuotaRepo:
    """Denies every per-IP quota check so the tool stops before any embedding."""

    def __init__(self) -> None:
        self.keys: list[str] = []

    async def check_and_increment_key_with_remaining(self, key_id: str, *, limit: int) -> tuple[bool, int]:
        self.keys.append(key_id)
        return False, 0

    async def check_and_increment_key(self, key_id: str, *, limit: int) -> bool:
        self.keys.append(key_id)
        return False


class _RecordingRateLimiter:
    def __init__(self) -> None:
        self.keys: list[str] = []

    def allow(self, key: str) -> bool:
        self.keys.append(key)
        return True


@pytest.fixture
def keyless_quota_spies(monkeypatch, no_db):
    from rag.mcp import tools as mcp_tools
    from rag.quota import admission

    repo = _RecordingQuotaRepo()
    limiter = _RecordingRateLimiter()
    monkeypatch.setenv("RAG_MCP_ANONYMOUS_ENABLED", "true")
    monkeypatch.setattr(mcp_tools, "_get_quota_repo", AsyncMock(return_value=repo))
    monkeypatch.setattr(admission, "_get_anon_rate_limiter", lambda: limiter)
    config_module.get_settings.cache_clear()
    return repo, limiter


def _call_search(headers: dict[str, str]) -> None:
    with _client() as client:
        resp = client.post(MCP_PATH, json=SEARCH_CALL_BODY, headers={**MCP_HEADERS, **headers})
    assert resp.status_code == HTTP_STATUS_OK


def test_worker_client_ip_keys_keyless_quota_and_rate_limit(monkeypatch, keyless_quota_spies):
    repo, limiter = keyless_quota_spies
    monkeypatch.setenv("RAG_MCP_ORIGIN_SECRET", SECRET)
    config_module.get_settings.cache_clear()

    _call_search({HEADER_LANGRAG_ORIGIN_AUTH: SECRET, HEADER_WORKER_CLIENT_IP: WORKER_VISITOR_IP})

    expected = auth_context.anonymous_key_id_for_ip(WORKER_VISITOR_IP)
    assert limiter.keys == [expected]
    assert repo.keys[0] == expected


def test_worker_client_ip_ignored_without_origin_secret(keyless_quota_spies):
    """Guard off (no secret): a caller-supplied client-IP header cannot pick the bucket."""
    repo, limiter = keyless_quota_spies

    _call_search({HEADER_WORKER_CLIENT_IP: WORKER_VISITOR_IP})

    spoofed = auth_context.anonymous_key_id_for_ip(WORKER_VISITOR_IP)
    assert limiter.keys and limiter.keys[0] != spoofed
    assert repo.keys and repo.keys[0] != spoofed

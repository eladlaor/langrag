"""scan_and_ingest_podcasts honors body.podcast_slug, rejects an unknown slug
fail-fast (4xx), and refuses to ingest a show that has not been approved.

Show membership is resolved against the `podcasts` CATALOG (the source of truth),
not PODCAST_REGISTRY, so a show onboarded at runtime is ingestible without a
redeploy — and a PENDING one is not ingestible at all, which is the gate that
bounds transcription cost.

Calls the route handler directly (bypassing the require_api_key route
dependency) so no Docker/auth is needed. The catalog lookup, PodcastSource and
IngestionPipeline are all stubbed to avoid touching disk or Mongo.
"""

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from constants import HTTP_STATUS_BAD_REQUEST, PODCAST_SLUG_LANGTALKS, PodcastStatus
from custom_types.api_schemas import RAGPodcastIngestRequest
from custom_types.field_keys import PodcastCatalogKeys as Keys


def _fake_request() -> Request:
    """Minimal ASGI Request satisfying slowapi's isinstance check."""
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [],
        "query_string": b"",
        "client": ("127.0.0.1", 0),
    }
    return Request(scope)


def _stub_catalog(monkeypatch, rows: dict[str, dict]):
    """Replace the catalog lookup with an in-memory dict of slug -> row.

    Keeps these tests Docker-free now that show membership is a database
    concern rather than a dict lookup in constants.
    """
    from api import rag_conversation

    class _FakeCatalog:
        def __init__(self, _db):
            pass

        async def get_by_slug(self, slug):
            return rows.get(slug)

        async def list_active(self):
            return list(rows.values())

    async def _fake_get_database():
        return None

    monkeypatch.setattr(rag_conversation, "PodcastsRepository", _FakeCatalog)
    monkeypatch.setattr(rag_conversation, "get_database", _fake_get_database)


def _row(slug: str, status: PodcastStatus = PodcastStatus.ACTIVE) -> dict:
    return {Keys.SLUG: slug, Keys.STATUS: str(status)}


@pytest.fixture(autouse=True)
def _disable_limiter(monkeypatch):
    from rag.auth.rate_limit import limiter

    monkeypatch.setattr(limiter, "enabled", False, raising=False)


async def test_unknown_slug_rejected(monkeypatch):
    from api import rag_conversation

    _stub_catalog(monkeypatch, {PODCAST_SLUG_LANGTALKS: _row(PODCAST_SLUG_LANGTALKS)})

    body = RAGPodcastIngestRequest(podcast_slug="no-such-show")
    with pytest.raises(HTTPException) as exc:
        await rag_conversation.scan_and_ingest_podcasts(request=_fake_request(), body=body)
    assert exc.value.status_code == HTTP_STATUS_BAD_REQUEST
    assert "no-such-show" in str(exc.value.detail)


@pytest.mark.parametrize("status", [PodcastStatus.PENDING, PodcastStatus.FAILED])
async def test_unapproved_show_rejected(monkeypatch, status):
    """The approval gate: a catalogued but unapproved show must not ingest."""
    from api import rag_conversation

    _stub_catalog(monkeypatch, {"new-show": _row("new-show", status)})

    body = RAGPodcastIngestRequest(podcast_slug="new-show")
    with pytest.raises(HTTPException) as exc:
        await rag_conversation.scan_and_ingest_podcasts(request=_fake_request(), body=body)
    assert exc.value.status_code == HTTP_STATUS_BAD_REQUEST
    assert str(status) in str(exc.value.detail)


async def test_runtime_onboarded_show_is_ingestible(monkeypatch):
    """A show absent from PODCAST_REGISTRY still ingests once approved.

    This is the point of the whole workstream: no code edit, no redeploy.
    """
    from api import rag_conversation
    from constants import PODCAST_REGISTRY

    assert "runtime-show" not in PODCAST_REGISTRY
    _stub_catalog(monkeypatch, {"runtime-show": _row("runtime-show", PodcastStatus.APPROVED)})

    class _FakeSource:
        def __init__(self, podcast_slug=PODCAST_SLUG_LANGTALKS):
            self._data_dir = f"data/{podcast_slug}/podcasts"

        async def list_sources(self):
            return []

    monkeypatch.setattr(rag_conversation, "PodcastSource", _FakeSource)

    body = RAGPodcastIngestRequest(podcast_slug="runtime-show")
    result = await rag_conversation.scan_and_ingest_podcasts(request=_fake_request(), body=body)

    # Reached the scan (no audio on disk) rather than being rejected outright.
    assert result["results"] == []


async def test_known_slug_constructs_source_with_slug(monkeypatch):
    from api import rag_conversation

    _stub_catalog(monkeypatch, {PODCAST_SLUG_LANGTALKS: _row(PODCAST_SLUG_LANGTALKS)})
    captured = {}

    class _FakeSource:
        def __init__(self, podcast_slug=PODCAST_SLUG_LANGTALKS):
            captured["source_slug"] = podcast_slug
            self._data_dir = f"data/{podcast_slug}/podcasts"

        async def list_sources(self):
            return [{"source_id": "ep1.mp3"}]

    class _FakePipeline:
        async def ingest_batch(self, source, source_ids, force_refresh, **kwargs):
            captured["ingest_kwargs"] = kwargs
            captured["ingest_ids"] = source_ids
            return [{"source_id": "ep1.mp3", "chunks_stored": 3}]

    monkeypatch.setattr(rag_conversation, "PodcastSource", _FakeSource)
    monkeypatch.setattr("rag.ingestion.pipeline.IngestionPipeline", _FakePipeline)

    body = RAGPodcastIngestRequest(podcast_slug=PODCAST_SLUG_LANGTALKS)
    result = await rag_conversation.scan_and_ingest_podcasts(request=_fake_request(), body=body)

    assert captured["source_slug"] == PODCAST_SLUG_LANGTALKS
    assert captured["ingest_kwargs"].get("podcast_slug") == PODCAST_SLUG_LANGTALKS
    assert result["results"]


def test_request_defaults_to_langtalks_slug():
    assert RAGPodcastIngestRequest().podcast_slug == PODCAST_SLUG_LANGTALKS

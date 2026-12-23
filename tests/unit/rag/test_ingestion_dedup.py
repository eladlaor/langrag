"""Ingestion must not store an episode twice.

Two real duplications motivated these tests:
- LangTalks 68-70 were stored twice because the stored source_id hashes the
  audio path, and the podcast dir moved (data/podcasts -> data/langtalks/podcasts).
- LangTalks 65 and 67 were stored twice because two overlapping scans both
  passed the "already ingested?" check before either finished transcribing.
"""

from datetime import UTC, datetime
from pathlib import Path

import pytest

import rag.ingestion.pipeline as pipeline_module
from constants import INGEST_SKIP_REASON_ALREADY_INGESTED, INGEST_SKIP_REASON_INGESTED_CONCURRENTLY
from rag.ingestion.pipeline import IngestionPipeline
from rag.sources.base import ContentChunk
from rag.sources.podcast_source import PodcastSource

AUDIO_NAME = "2026-05-24-68-ai-sdlc.mp3"


def _podcast_source(tmp_path: Path, monkeypatch, subdir: str) -> tuple[PodcastSource, Path]:
    audio = tmp_path / subdir / AUDIO_NAME
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"x")
    src = PodcastSource.__new__(PodcastSource)
    src._podcast_slug = "langtalks"
    src._data_dir = audio.parent
    monkeypatch.setattr(PodcastSource, "_load_manifest_entry", lambda self, p: {})
    return src, audio


def test_episode_identity_survives_a_data_dir_move(tmp_path, monkeypatch):
    old_src, old_audio = _podcast_source(tmp_path, monkeypatch, "data/podcasts")
    new_src, new_audio = _podcast_source(tmp_path, monkeypatch, "data/langtalks/podcasts")

    # The stored id differs between the two layouts (that is the old bug) ...
    assert old_src.canonical_source_id(str(old_audio)) != new_src.canonical_source_id(str(new_audio))
    # ... but the existence check matches the same episode either way.
    assert old_src.existing_chunks_filter(str(old_audio)) == new_src.existing_chunks_filter(str(new_audio))
    assert new_src.existing_chunks_filter(str(new_audio)) == {
        "content_source": "podcast",
        "podcast_slug": "langtalks",
        "metadata.audio_file": AUDIO_NAME,
    }


class _FakeRepo:
    """Chunks repo whose exists() answers from a scripted sequence."""

    def __init__(self, exists_answers: list[bool]) -> None:
        self.exists_answers = list(exists_answers)
        self.queries: list[dict] = []
        self.stored: list[dict] = []

    async def exists(self, query: dict) -> bool:
        self.queries.append(query)
        return self.exists_answers.pop(0)

    async def store_chunks(self, docs: list[dict]) -> int:
        self.stored.extend(docs)
        return len(docs)


class _Source:
    source_type = "podcast"

    def existing_chunks_filter(self, source_id: str) -> dict:
        return {"identity": source_id}

    async def extract(self, source_id: str, **kwargs) -> list[ContentChunk]:
        d = datetime(2026, 5, 24, tzinfo=UTC)
        return [ContentChunk(chunk_id="c0", content="text", content_source="podcast", source_id="sid", source_title="t", chunk_index=0, source_date_start=d, source_date_end=d)]


class _Embedder:
    def embed_texts_batch(self, texts: list[str]) -> list[list[float]]:
        return [[0.1, 0.2] for _ in texts]


@pytest.fixture
def make_pipeline(monkeypatch):
    def _make(repo: _FakeRepo) -> IngestionPipeline:
        async def _db():
            return object()

        monkeypatch.setattr(pipeline_module, "get_database", _db)
        monkeypatch.setattr(pipeline_module, "ChunksRepository", lambda db: repo)
        pipe = IngestionPipeline.__new__(IngestionPipeline)
        pipe._embedder = _Embedder()
        pipe._embedding_model = "test-model"
        return pipe

    return _make


async def test_skips_an_episode_already_stored(make_pipeline):
    repo = _FakeRepo([True])
    result = await make_pipeline(repo).ingest(_Source(), "ep")
    assert result["skipped"] and result["reason"] == INGEST_SKIP_REASON_ALREADY_INGESTED
    assert repo.queries == [{"identity": "ep"}]
    assert repo.stored == []


async def test_discards_its_chunks_when_a_concurrent_run_stored_first(make_pipeline):
    # Absent at the start, present by the time this run finished transcribing.
    repo = _FakeRepo([False, True])
    result = await make_pipeline(repo).ingest(_Source(), "ep")
    assert result["skipped"] and result["reason"] == INGEST_SKIP_REASON_INGESTED_CONCURRENTLY
    assert repo.stored == []


async def test_stores_a_new_episode(make_pipeline):
    repo = _FakeRepo([False, False])
    result = await make_pipeline(repo).ingest(_Source(), "ep")
    assert result["chunks_stored"] == 1 and len(repo.stored) == 1

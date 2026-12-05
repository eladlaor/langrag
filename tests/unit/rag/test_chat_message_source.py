"""
Unit tests for ChatMessageSource.

All DB dependencies are mocked (no live Mongo): the source reads a ranked
discussion + its raw messages, renders a dated speaker transcript, chunks it,
and stamps community + provenance metadata on every chunk.
"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from constants import ContentSourceType
from custom_types.field_keys import RAGChunkMetadataKeys
from rag.sources.chat_message_source import ChatMessageSource


def _ts_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


_T0 = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
_T1 = datetime(2026, 3, 1, 10, 5, tzinfo=UTC)
_T2 = datetime(2026, 3, 2, 9, 30, tzinfo=UTC)


def _make_discussion(**overrides) -> dict:
    doc = {
        "discussion_id": "run1_chat_disc_1",
        "run_id": "run1",
        "chat_name": "LangTalks Community",
        "data_source_name": "langtalks",
        "title": "RAG evaluation approaches",
        "nutshell": "Members compared eval gates and golden datasets.",
        "message_ids": ["m1", "m2", "m3"],
        "message_count": 3,
        "ranking_score": 8.5,
        "first_message_timestamp": _ts_ms(_T0),
    }
    doc.update(overrides)
    return doc


def _make_message(message_id: str, sender: str, ts: datetime, content: str, content_translated: str | None = None, is_translated: bool = False) -> dict:
    return {
        "message_id": message_id,
        "sender": sender,
        "timestamp": _ts_ms(ts),
        "content": content,
        "content_translated": content_translated,
        "is_translated": is_translated,
    }


_DEFAULT_MESSAGES = [
    _make_message("m1", "Alice", _T0, "How do you gate RAG regressions?"),
    _make_message("m2", "Bob", _T1, "hebrew original", content_translated="We use golden datasets in CI.", is_translated=True),
    _make_message("m3", "Carol", _T2, "DeepEval worked well for us."),
]


@pytest.fixture
def mocked_source():
    """ChatMessageSource with mocked settings, DB, and repositories."""
    with (
        patch("rag.sources.chat_message_source.get_settings") as mock_settings,
        patch("rag.sources.chat_message_source.get_database", new_callable=AsyncMock) as mock_get_db,
        patch("rag.sources.chat_message_source.DiscussionsRepository") as mock_disc_repo_cls,
        patch("rag.sources.chat_message_source.MessagesRepository") as mock_msg_repo_cls,
    ):
        mock_settings.return_value.rag.chat_chunk_size = 1500
        mock_settings.return_value.rag.chat_chunk_overlap = 200
        mock_settings.return_value.rag.chat_ingest_min_ranking_score = 0.0
        mock_get_db.return_value = MagicMock()

        disc_repo = MagicMock()
        disc_repo.get_discussion = AsyncMock(return_value=_make_discussion())
        disc_repo.list_for_rag_ingestion = AsyncMock(return_value=[_make_discussion()])
        mock_disc_repo_cls.return_value = disc_repo

        msg_repo = MagicMock()
        msg_repo.get_messages_by_ids = AsyncMock(return_value=list(_DEFAULT_MESSAGES))
        mock_msg_repo_cls.return_value = msg_repo

        source = ChatMessageSource()
        yield source, disc_repo, msg_repo


class TestExtract:
    async def test_missing_discussion_fails_fast(self, mocked_source):
        source, disc_repo, _ = mocked_source
        disc_repo.get_discussion.return_value = None
        with pytest.raises(ValueError, match="not found"):
            await source.extract("missing-id")

    async def test_discussion_with_no_stored_messages_fails_fast(self, mocked_source):
        source, _, msg_repo = mocked_source
        msg_repo.get_messages_by_ids.return_value = []
        with pytest.raises(ValueError, match="no stored messages"):
            await source.extract("run1_chat_disc_1")

    async def test_chunks_carry_chat_message_source_type_and_community(self, mocked_source):
        source, _, _ = mocked_source
        chunks = await source.extract("run1_chat_disc_1")
        assert chunks
        for chunk in chunks:
            assert chunk.content_source == ContentSourceType.CHAT_MESSAGE
            assert chunk.data_source_name == "langtalks"
            assert chunk.podcast_slug is None

    async def test_date_range_spans_first_to_last_message(self, mocked_source):
        source, _, _ = mocked_source
        chunks = await source.extract("run1_chat_disc_1")
        assert chunks[0].source_date_start == _T0
        assert chunks[0].source_date_end == _T2

    async def test_transcript_contains_title_nutshell_and_speakers(self, mocked_source):
        source, _, _ = mocked_source
        chunks = await source.extract("run1_chat_disc_1")
        text = "\n".join(c.content for c in chunks)
        assert "RAG evaluation approaches" in text
        assert "Members compared eval gates" in text
        assert "Alice:" in text
        assert "Carol:" in text

    async def test_translated_content_is_preferred(self, mocked_source):
        source, _, _ = mocked_source
        chunks = await source.extract("run1_chat_disc_1")
        text = "\n".join(c.content for c in chunks)
        assert "We use golden datasets in CI." in text
        assert "hebrew original" not in text

    async def test_empty_content_messages_are_skipped(self, mocked_source):
        source, _, msg_repo = mocked_source
        msg_repo.get_messages_by_ids.return_value = [
            _make_message("m1", "Alice", _T0, "real message"),
            _make_message("m2", "Bob", _T1, ""),
        ]
        chunks = await source.extract("run1_chat_disc_1")
        text = "\n".join(c.content for c in chunks)
        assert "real message" in text
        assert "Bob:" not in text

    async def test_provenance_metadata_enables_parent_document_expansion(self, mocked_source):
        source, _, _ = mocked_source
        chunks = await source.extract("run1_chat_disc_1")
        meta = chunks[0].metadata
        assert meta[RAGChunkMetadataKeys.DISCUSSION_IDS] == ["run1_chat_disc_1"]
        assert meta[RAGChunkMetadataKeys.MESSAGE_IDS] == ["m1", "m2", "m3"]
        assert meta["chat_name"] == "LangTalks Community"
        assert meta["participant_count"] == 3

    async def test_source_title_names_chat_and_discussion(self, mocked_source):
        source, _, _ = mocked_source
        chunks = await source.extract("run1_chat_disc_1")
        assert chunks[0].source_title == "LangTalks Community discussion: RAG evaluation approaches"


class TestListing:
    async def test_list_sources_filtered_converts_dates_to_ms_epoch(self, mocked_source):
        source, disc_repo, _ = mocked_source
        await source.list_sources_filtered(
            data_source_name="langtalks",
            limit=25,
            start_date="2026-03-01",
            end_date="2026-03-31",
            min_ranking_score=6.0,
        )
        call = disc_repo.list_for_rag_ingestion.await_args.kwargs
        assert call["data_source_name"] == "langtalks"
        assert call["limit"] == 25
        assert call["min_ranking_score"] == 6.0
        assert call["start_timestamp_ms"] == _ts_ms(datetime(2026, 3, 1, tzinfo=UTC))
        # End date is inclusive: filter extends to the last ms of that day.
        assert call["end_timestamp_ms"] == _ts_ms(datetime(2026, 4, 1, tzinfo=UTC)) - 1

    async def test_list_sources_filtered_defaults_min_score_from_settings(self, mocked_source):
        source, disc_repo, _ = mocked_source
        await source.list_sources_filtered(data_source_name="langtalks")
        call = disc_repo.list_for_rag_ingestion.await_args.kwargs
        assert call["min_ranking_score"] == 0.0

    async def test_list_sources_filtered_returns_source_ids(self, mocked_source):
        source, _, _ = mocked_source
        rows = await source.list_sources_filtered(data_source_name="langtalks")
        assert rows[0]["source_id"] == "run1_chat_disc_1"
        assert rows[0]["title"] == "LangTalks Community discussion: RAG evaluation approaches"

    async def test_get_source_metadata_missing_returns_empty(self, mocked_source):
        source, disc_repo, _ = mocked_source
        disc_repo.get_discussion.return_value = None
        assert await source.get_source_metadata("missing") == {}

    async def test_get_source_metadata_shape(self, mocked_source):
        source, _, _ = mocked_source
        meta = await source.get_source_metadata("run1_chat_disc_1")
        assert meta["source_id"] == "run1_chat_disc_1"
        assert meta["data_source_name"] == "langtalks"
        assert meta["chat_name"] == "LangTalks Community"
        assert meta["ranking_score"] == 8.5

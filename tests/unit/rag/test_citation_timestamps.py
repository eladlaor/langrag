"""
Unit tests for timestamped citations on transcript (podcast) chunks.

Transcript chunks carry `timestamp_start`/`timestamp_end` (seconds into the
episode) written at ingest by TranscriptChunker. These tests cover the two
surfaces that expose them:

  1. The context header the LLM sees — it can only cite a timestamp it is shown.
  2. The citations payload — `timestamp` (HH:MM:SS, for display) and
     `timestamp_seconds` (raw, for building player deep links).

Non-transcript chunks (newsletters, chat messages) carry no offset and must be
completely unaffected — no header change, no timestamp keys on the citation.
"""

import pytest

from constants import RAG_CITATION_TIMESTAMP_FIELD, RAG_CITATION_TIMESTAMP_SECONDS_FIELD
from custom_types.field_keys import RAGChunkKeys as Keys, RAGChunkMetadataKeys
from rag.retrieval.pipeline import RetrievalPipeline, _format_timestamp


# ============================================================================
# TEST DATA HELPERS
# ============================================================================


def _transcript_chunk(start: float | None = 754.0, end: float | None = 812.0, title: str = "LangTalks Ep. 42") -> dict:
    """A podcast chunk with an offset into the episode audio."""
    metadata: dict = {}
    if start is not None:
        metadata[RAGChunkMetadataKeys.TIMESTAMP_START] = start
    if end is not None:
        metadata[RAGChunkMetadataKeys.TIMESTAMP_END] = end
    return {
        Keys.CHUNK_ID: "c-podcast",
        Keys.CONTENT: "we talked about agent reliability",
        Keys.SOURCE_TITLE: title,
        Keys.METADATA: metadata,
    }


def _newsletter_chunk() -> dict:
    """A non-transcript chunk: no timestamp metadata at all."""
    return {
        Keys.CHUNK_ID: "c-newsletter",
        Keys.CONTENT: "this week in the community",
        Keys.SOURCE_TITLE: "LangTalks Newsletter",
        Keys.METADATA: {},
    }


# ============================================================================
# _format_timestamp
# ============================================================================


class TestFormatTimestamp:
    """Seconds -> HH:MM:SS, or None when there is no usable offset."""

    @pytest.mark.parametrize(
        "seconds,expected",
        [
            (0, "00:00:00"),
            (0.0, "00:00:00"),
            (9, "00:00:09"),
            (59, "00:00:59"),
            (60, "00:01:00"),
            (754, "00:12:34"),
            (754.9, "00:12:34"),  # truncates, never rounds up past the boundary
            (3599, "00:59:59"),
            (3600, "01:00:00"),  # the >1h case
            (7384, "02:03:04"),
            (36000, "10:00:00"),  # hours field stays correct beyond 2 digits of minutes
        ],
    )
    def test_formats_seconds_as_hhmmss(self, seconds, expected):
        assert _format_timestamp(seconds) == expected

    @pytest.mark.parametrize("value", [None, "754", "", [], {}, object()])
    def test_returns_none_for_non_numeric(self, value):
        assert _format_timestamp(value) is None

    def test_returns_none_for_negative(self):
        assert _format_timestamp(-1) is None

    def test_rejects_booleans(self):
        """bool subclasses int; True must not render as 00:00:01."""
        assert _format_timestamp(True) is None
        assert _format_timestamp(False) is None


# ============================================================================
# Context header (what the LLM sees)
# ============================================================================


class TestContextHeader:
    """The model can only cite a timestamp that appears in the context."""

    def test_transcript_chunk_header_carries_timestamp(self):
        context, _ = RetrievalPipeline._format_context([_transcript_chunk(start=754.0)])

        assert "at 00:12:34" in context
        assert "LangTalks Ep. 42" in context

    def test_header_is_well_formed(self):
        """Exactly one closing paren, timestamp inside it, content on next line."""
        context, _ = RetrievalPipeline._format_context([_transcript_chunk(start=754.0)])
        header = context.splitlines()[0]

        assert header.startswith("[1] (source: LangTalks Ep. 42;")
        assert header.endswith("at 00:12:34)")
        assert header.count(")") == 1
        assert "we talked about agent reliability" in context.splitlines()[1]

    def test_newsletter_chunk_header_unchanged(self):
        """No offset -> no 'at' segment, and the paren still closes correctly."""
        context, _ = RetrievalPipeline._format_context([_newsletter_chunk()])
        header = context.splitlines()[0]

        assert "at " not in header
        assert header.endswith(")")
        assert header.count(")") == 1

    def test_zero_offset_is_rendered_not_dropped(self):
        """A chunk at the very start is 00:00:00 — falsy seconds must still show."""
        context, _ = RetrievalPipeline._format_context([_transcript_chunk(start=0)])

        assert "at 00:00:00" in context

    def test_mixed_chunks_only_transcript_gets_timestamp(self):
        context, _ = RetrievalPipeline._format_context([_transcript_chunk(start=90), _newsletter_chunk()])
        first, second = context.split("\n\n")[0], context.split("\n\n")[1]

        assert "at 00:01:30" in first
        assert "at " not in second.splitlines()[0]


# ============================================================================
# Citation payload (what callers render / link from)
# ============================================================================


class TestCitationPayload:
    """Display string and raw seconds, present only for transcript chunks."""

    def test_transcript_citation_carries_both_fields(self):
        _, citations = RetrievalPipeline._format_context([_transcript_chunk(start=754.0)])

        assert citations[0][RAG_CITATION_TIMESTAMP_FIELD] == "00:12:34"
        assert citations[0][RAG_CITATION_TIMESTAMP_SECONDS_FIELD] == 754

    def test_seconds_field_is_int_for_deep_links(self):
        """A float would produce '?t=754.0', which players reject."""
        _, citations = RetrievalPipeline._format_context([_transcript_chunk(start=754.9)])
        seconds = citations[0][RAG_CITATION_TIMESTAMP_SECONDS_FIELD]

        assert isinstance(seconds, int)
        assert seconds == 754

    def test_newsletter_citation_omits_timestamp_fields(self):
        _, citations = RetrievalPipeline._format_context([_newsletter_chunk()])

        assert RAG_CITATION_TIMESTAMP_FIELD not in citations[0]
        assert RAG_CITATION_TIMESTAMP_SECONDS_FIELD not in citations[0]

    def test_zero_offset_citation_is_present(self):
        _, citations = RetrievalPipeline._format_context([_transcript_chunk(start=0)])

        assert citations[0][RAG_CITATION_TIMESTAMP_FIELD] == "00:00:00"
        assert citations[0][RAG_CITATION_TIMESTAMP_SECONDS_FIELD] == 0

    def test_malformed_offset_is_skipped_not_fatal(self):
        """A corrupt metadata value degrades to 'no timestamp', never an error."""
        chunk = _transcript_chunk()
        chunk[Keys.METADATA][RAGChunkMetadataKeys.TIMESTAMP_START] = "not-a-number"

        context, citations = RetrievalPipeline._format_context([chunk])

        assert "at " not in context.splitlines()[0]
        assert RAG_CITATION_TIMESTAMP_FIELD not in citations[0]

    def test_snippet_carries_the_whole_transcript_passage(self):
        """A keyless MCP caller sees only the snippet, so a clipped one loses the answer."""
        chunk = _transcript_chunk()
        passage = ("filler " * 170) + "we support AWS"
        chunk[Keys.CONTENT] = passage

        _, citations = RetrievalPipeline._format_context([chunk])

        assert citations[0]["snippet"] == passage

    def test_existing_citation_fields_untouched(self):
        """Regression guard: adding timestamps must not disturb the payload."""
        _, citations = RetrievalPipeline._format_context([_transcript_chunk()])
        citation = citations[0]

        assert citation["index"] == 1
        assert citation["chunk_id"] == "c-podcast"
        assert citation["source_title"] == "LangTalks Ep. 42"
        assert citation["snippet"] == "we talked about agent reliability"
        assert citation["metadata"][RAGChunkMetadataKeys.TIMESTAMP_END] == 812.0

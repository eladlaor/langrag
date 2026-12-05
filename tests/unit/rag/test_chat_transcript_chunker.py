"""
Unit tests for ChatTranscriptChunker.

The chunker splits a chat discussion transcript on message-line boundaries:
it must never split inside a message line, must respect the target chunk
size, and must carry trailing-line overlap between consecutive chunks.
"""

from datetime import UTC, datetime

from constants import ContentSourceType
from rag.chunking.chat_transcript_chunker import ChatTranscriptChunker

_START = datetime(2026, 3, 1, tzinfo=UTC)
_END = datetime(2026, 3, 2, tzinfo=UTC)


def _chunk(content: str, chunk_size: int = 200, chunk_overlap: int = 50):
    chunker = ChatTranscriptChunker(chunk_size=chunk_size, chunk_overlap=chunk_overlap)
    return chunker.chunk(
        content=content,
        source_id="disc-1",
        source_title="LangTalks Community discussion: RAG evals",
        source_date_start=_START,
        source_date_end=_END,
        metadata={"chat_name": "LangTalks Community"},
    )


class TestChatTranscriptChunker:
    def test_empty_content_returns_no_chunks(self):
        assert _chunk("") == []
        assert _chunk("   \n  \n") == []

    def test_small_transcript_is_a_single_chunk(self):
        content = "[2026-03-01 10:00] Alice: hello\n[2026-03-01 10:01] Bob: hi"
        chunks = _chunk(content, chunk_size=500)
        assert len(chunks) == 1
        assert chunks[0].content == content
        assert chunks[0].chunk_index == 0

    def test_chunks_are_stamped_chat_message_source_type(self):
        chunks = _chunk("[2026-03-01 10:00] Alice: hello")
        assert chunks[0].content_source == ContentSourceType.CHAT_MESSAGE

    def test_chunk_carries_source_fields_and_metadata(self):
        chunks = _chunk("[2026-03-01 10:00] Alice: hello")
        chunk = chunks[0]
        assert chunk.source_id == "disc-1"
        assert chunk.source_title == "LangTalks Community discussion: RAG evals"
        assert chunk.source_date_start == _START
        assert chunk.source_date_end == _END
        assert chunk.metadata["chat_name"] == "LangTalks Community"

    def test_never_splits_inside_a_message_line(self):
        lines = [f"[2026-03-01 10:{i:02d}] Sender{i}: message body number {i} with some padding text" for i in range(12)]
        content = "\n".join(lines)
        chunks = _chunk(content, chunk_size=200, chunk_overlap=0)
        assert len(chunks) > 1
        emitted_lines = [ln for c in chunks for ln in c.content.splitlines()]
        # Every emitted line must be one of the original whole lines.
        for line in emitted_lines:
            assert line in lines

    def test_all_messages_are_covered(self):
        lines = [f"[2026-03-01 10:{i:02d}] Sender{i}: message {i}" for i in range(20)]
        chunks = _chunk("\n".join(lines), chunk_size=150, chunk_overlap=0)
        emitted = "\n".join(c.content for c in chunks)
        for line in lines:
            assert line in emitted

    def test_overlap_repeats_trailing_lines(self):
        lines = [f"[2026-03-01 10:{i:02d}] Sender{i}: message body {i} padded out to a real length" for i in range(10)]
        chunks = _chunk("\n".join(lines), chunk_size=250, chunk_overlap=100)
        assert len(chunks) > 1
        first_lines = chunks[0].content.splitlines()
        second_lines = chunks[1].content.splitlines()
        # The second chunk must start with the tail of the first chunk.
        assert second_lines[0] in first_lines

    def test_chunk_indexes_are_sequential(self):
        lines = [f"[2026-03-01 10:{i:02d}] Sender{i}: message body {i} padded out to a real length" for i in range(10)]
        chunks = _chunk("\n".join(lines), chunk_size=250, chunk_overlap=50)
        assert [c.chunk_index for c in chunks] == list(range(len(chunks)))

    def test_oversized_single_line_is_kept_whole(self):
        long_line = "[2026-03-01 10:00] Alice: " + "x" * 500
        chunks = _chunk(long_line, chunk_size=100, chunk_overlap=20)
        assert len(chunks) == 1
        assert chunks[0].content == long_line

"""
Chat Transcript Chunker

Message-boundary chunking strategy for chat discussion transcripts.
The transcript is one message per line; chunks accumulate whole lines up to
the target size with trailing-line overlap, so a message is never split.
"""

import uuid
from datetime import datetime

from constants import ContentSourceType
from rag.chunking.base import ChunkingStrategyInterface
from rag.sources.base import ContentChunk


class ChatTranscriptChunker(ChunkingStrategyInterface):
    """
    Chunking strategy for chat discussion transcripts.

    - Splits only at message-line boundaries (one message per input line)
    - A single line longer than chunk_size is emitted whole, never split
    - Consecutive chunks share up to chunk_overlap characters of trailing lines
    """

    def __init__(self, chunk_size: int = 1500, chunk_overlap: int = 200) -> None:
        self._chunk_size = chunk_size
        self._chunk_overlap = chunk_overlap

    def chunk(
        self,
        content: str,
        source_id: str,
        source_title: str,
        source_date_start: datetime,
        source_date_end: datetime,
        metadata: dict | None = None,
    ) -> list[ContentChunk]:
        """
        Chunk a chat transcript into message-aligned chunks.

        Args:
            content: Transcript text, one message per line
            source_id: Parent discussion identifier
            source_title: Human-readable discussion title
            source_date_start: Timestamp of the first message (UTC)
            source_date_end: Timestamp of the last message (UTC)
            metadata: Additional metadata attached to each chunk

        Returns:
            List of ContentChunk instances
        """
        if not content or not content.strip():
            return []

        base_metadata = metadata or {}
        lines = [line for line in content.splitlines() if line.strip()]

        chunks: list[ContentChunk] = []
        current_lines: list[str] = []
        current_len = 0

        for line in lines:
            line_len = len(line) + 1  # +1 for the joining newline
            if current_lines and current_len + line_len > self._chunk_size:
                chunks.append(self._build_chunk(
                    text="\n".join(current_lines),
                    chunk_index=len(chunks),
                    source_id=source_id,
                    source_title=source_title,
                    source_date_start=source_date_start,
                    source_date_end=source_date_end,
                    metadata=base_metadata,
                ))
                current_lines = self._overlap_tail(current_lines)
                current_len = sum(len(ln) + 1 for ln in current_lines)

            current_lines.append(line)
            current_len += line_len

        if current_lines:
            chunks.append(self._build_chunk(
                text="\n".join(current_lines),
                chunk_index=len(chunks),
                source_id=source_id,
                source_title=source_title,
                source_date_start=source_date_start,
                source_date_end=source_date_end,
                metadata=base_metadata,
            ))

        return chunks

    def _overlap_tail(self, lines: list[str]) -> list[str]:
        """Return the trailing lines of a chunk that fit within chunk_overlap."""
        tail: list[str] = []
        tail_len = 0
        for line in reversed(lines):
            if tail_len + len(line) + 1 > self._chunk_overlap:
                break
            tail.insert(0, line)
            tail_len += len(line) + 1
        return tail

    @staticmethod
    def _build_chunk(
        text: str,
        chunk_index: int,
        source_id: str,
        source_title: str,
        source_date_start: datetime,
        source_date_end: datetime,
        metadata: dict,
    ) -> ContentChunk:
        """Build a ContentChunk from transcript text."""
        return ContentChunk(
            chunk_id=str(uuid.uuid4()),
            content=text,
            content_source=ContentSourceType.CHAT_MESSAGE,
            source_id=source_id,
            source_title=source_title,
            chunk_index=chunk_index,
            source_date_start=source_date_start,
            source_date_end=source_date_end,
            metadata=dict(metadata),
        )

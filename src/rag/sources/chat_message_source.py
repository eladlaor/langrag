"""
Chat Message Content Source

Implements ContentSourceInterface for ranked chat discussions stored in
MongoDB. Reads a discussion from the `discussions` collection, joins its raw
messages from the `messages` collection, renders a dated speaker transcript,
and chunks it via ChatTranscriptChunker for the ingestion pipeline.

This is the "Ask the community" source: it makes the raw discussion corpus
(not just generated newsletters) retrievable with citations and date tags.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from config import get_settings
from constants import ContentSourceType
from custom_types.field_keys import DbFieldKeys, DiscussionKeys, RAGChunkMetadataKeys
from db.connection import get_database
from db.repositories.discussions import DiscussionsRepository
from db.repositories.messages import MessagesRepository
from rag.chunking.chat_transcript_chunker import ChatTranscriptChunker
from rag.sources.base import ContentChunk, ContentSourceInterface

logger = logging.getLogger(__name__)

# Timestamp rendered on every transcript line so the generator can copy
# grounded dates verbatim (matches the date-tag grounding check's expectations).
_LINE_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M"


class ChatMessageSource(ContentSourceInterface):
    """
    Content source for ranked chat discussions stored in MongoDB.

    Flow:
    1. Reads a discussion from the `discussions` collection
    2. Joins its raw messages (by the embedded message_ids) from `messages`
    3. Renders a transcript: title + nutshell header, then one dated
       "[YYYY-MM-DD HH:MM] sender: text" line per message (translated text
       preferred when available)
    4. Chunks via ChatTranscriptChunker (message-boundary aligned)
    5. Returns ContentChunk list stamped with community + provenance metadata
    """

    source_type = ContentSourceType.CHAT_MESSAGE

    def __init__(self) -> None:
        settings = get_settings().rag
        self._chunker = ChatTranscriptChunker(
            chunk_size=settings.chat_chunk_size,
            chunk_overlap=settings.chat_chunk_overlap,
        )
        self._default_min_ranking_score = settings.chat_ingest_min_ranking_score

    async def extract(self, source_id: str, **kwargs) -> list[ContentChunk]:
        """
        Extract and chunk one ranked discussion from MongoDB.

        Args:
            source_id: Discussion ID (discussion_id field in MongoDB)
            **kwargs: Not used

        Returns:
            List of ContentChunk instances

        Raises:
            ValueError: If the discussion is missing, has no stored messages,
                or its messages carry no renderable content/timestamps
        """
        db = await get_database()
        discussion = await DiscussionsRepository(db).get_discussion(source_id)
        if not discussion:
            raise ValueError(f"Discussion not found: {source_id}")

        message_ids = discussion.get(DbFieldKeys.MESSAGE_IDS, [])
        messages = await MessagesRepository(db).get_messages_by_ids(message_ids)
        if not messages:
            raise ValueError(
                f"Discussion {source_id} has no stored messages "
                f"(referenced {len(message_ids)} message_ids). "
                f"Chat ingestion requires the raw message corpus."
            )

        chat_name = discussion.get(DbFieldKeys.CHAT_NAME, "")
        data_source_name = discussion.get(DbFieldKeys.DATA_SOURCE_NAME, "") or ""
        title = discussion.get(DbFieldKeys.TITLE, "")
        nutshell = discussion.get(DbFieldKeys.NUTSHELL, "")

        source_date_start, source_date_end = self._message_date_range(messages, source_id)
        transcript, participant_count = self._render_transcript(title, nutshell, messages, source_id)
        source_title = self._build_source_title(chat_name, title)

        chunk_metadata = {
            "chat_name": chat_name,
            "data_source_name": data_source_name,
            "discussion_title": title,
            "ranking_score": discussion.get(DbFieldKeys.RANKING_SCORE, 0.0),
            "message_count": len(messages),
            "participant_count": participant_count,
            # Parent-document provenance (D10): retrieval can expand a chat
            # chunk back to its raw messages, same as newsletter chunks.
            RAGChunkMetadataKeys.DISCUSSION_IDS: [source_id],
            RAGChunkMetadataKeys.MESSAGE_IDS: message_ids,
        }

        chunks = self._chunker.chunk(
            content=transcript,
            source_id=source_id,
            source_title=source_title,
            source_date_start=source_date_start,
            source_date_end=source_date_end,
            metadata=chunk_metadata,
        )

        # Stamp the community key top-level on every chunk so retrieval can
        # pre-filter by community (the metadata copy stays for display).
        for chunk in chunks:
            chunk.data_source_name = data_source_name

        logger.info(f"Chat discussion extraction complete: {source_id} -> {len(chunks)} chunks ({len(messages)} messages, {participant_count} participants)")
        return chunks

    async def list_sources(self) -> list[dict]:
        """List recent ranked discussions available for ingestion."""
        return await self.list_sources_filtered(limit=100)

    async def get_source_metadata(self, source_id: str) -> dict:
        """
        Get metadata for a specific discussion.

        Args:
            source_id: Discussion ID

        Returns:
            Discussion metadata dict, empty when not found
        """
        db = await get_database()
        discussion = await DiscussionsRepository(db).get_discussion(source_id)
        if not discussion:
            return {}

        return self._source_row(discussion)

    async def list_sources_filtered(
        self,
        data_source_name: str | None = None,
        limit: int = 50,
        start_date: str | None = None,
        end_date: str | None = None,
        min_ranking_score: float | None = None,
    ) -> list[dict[str, Any]]:
        """
        List discussions with filtering for the ingestion endpoint.

        Args:
            data_source_name: Filter by community
            limit: Maximum discussions to return
            start_date: First-message date floor, YYYY-MM-DD (inclusive)
            end_date: First-message date ceiling, YYYY-MM-DD (inclusive)
            min_ranking_score: Minimum discussion ranking_score (0-10);
                defaults to the configured chat_ingest_min_ranking_score

        Returns:
            List of discussion metadata dicts with source_id
        """
        db = await get_database()
        repo = DiscussionsRepository(db)

        effective_min_score = self._default_min_ranking_score if min_ranking_score is None else min_ranking_score

        discussions = await repo.list_for_rag_ingestion(
            data_source_name=data_source_name,
            limit=limit,
            start_timestamp_ms=self._date_to_ms(start_date, end_of_day=False),
            end_timestamp_ms=self._date_to_ms(end_date, end_of_day=True),
            min_ranking_score=effective_min_score,
        )

        return [self._source_row(discussion) for discussion in discussions]

    def _source_row(self, discussion: dict[str, Any]) -> dict[str, Any]:
        """Map a discussion document to the listing/metadata row shape."""
        discussion_id = discussion.get(DbFieldKeys.DISCUSSION_ID, "")
        chat_name = discussion.get(DbFieldKeys.CHAT_NAME, "")
        title = discussion.get(DbFieldKeys.TITLE, "")
        first_ts = discussion.get(DiscussionKeys.FIRST_MESSAGE_TIMESTAMP)
        return {
            "source_id": discussion_id,
            "title": self._build_source_title(chat_name, title),
            "data_source_name": discussion.get(DbFieldKeys.DATA_SOURCE_NAME, ""),
            "chat_name": chat_name,
            "nutshell": discussion.get(DbFieldKeys.NUTSHELL, ""),
            "ranking_score": discussion.get(DbFieldKeys.RANKING_SCORE, 0.0),
            "message_count": discussion.get(DbFieldKeys.MESSAGE_COUNT, 0),
            "first_message_date": self._ms_to_datetime(first_ts).date().isoformat() if isinstance(first_ts, int) else None,
        }

    @staticmethod
    def _message_text(message: dict[str, Any]) -> str:
        """Best renderable text for a message: translated when available."""
        if message.get(DbFieldKeys.IS_TRANSLATED):
            translated = message.get(DbFieldKeys.CONTENT_TRANSLATED)
            if isinstance(translated, str) and translated.strip():
                return translated.strip()
        content = message.get(DbFieldKeys.CONTENT)
        return content.strip() if isinstance(content, str) else ""

    def _render_transcript(self, title: str, nutshell: str, messages: list[dict[str, Any]], source_id: str) -> tuple[str, int]:
        """Render the discussion transcript and count unique participants.

        Raises:
            ValueError: If no message has renderable text content.
        """
        lines: list[str] = []
        if title:
            lines.append(f"# {title}")
        if nutshell:
            lines.append(nutshell)

        participants: set[str] = set()
        rendered_messages = 0
        for message in messages:
            text = self._message_text(message)
            if not text:
                continue
            sender = message.get(DbFieldKeys.SENDER, "") or "Unknown"
            timestamp = message.get(DbFieldKeys.TIMESTAMP)
            stamp = self._ms_to_datetime(timestamp).strftime(_LINE_TIMESTAMP_FORMAT) if isinstance(timestamp, int) else ""
            prefix = f"[{stamp}] " if stamp else ""
            # Collapse in-message newlines so the chunker's line = message invariant holds.
            lines.append(f"{prefix}{sender}: {' '.join(text.split())}")
            participants.add(sender)
            rendered_messages += 1

        if rendered_messages == 0:
            raise ValueError(f"Discussion {source_id}: none of its {len(messages)} messages carry renderable text content")

        return "\n".join(lines), len(participants)

    @staticmethod
    def _message_date_range(messages: list[dict[str, Any]], source_id: str) -> tuple[datetime, datetime]:
        """Derive the discussion's UTC date range from message timestamps.

        Fail-fast: date-aware RAG requires every chunk to carry its source
        date range, so a discussion whose messages have no timestamps is
        unusable.
        """
        timestamps = [m.get(DbFieldKeys.TIMESTAMP) for m in messages]
        valid = [ts for ts in timestamps if isinstance(ts, int)]
        if not valid:
            raise ValueError(f"Discussion {source_id}: no message carries a numeric timestamp; cannot derive the source date range required for date-aware RAG")
        return ChatMessageSource._ms_to_datetime(min(valid)), ChatMessageSource._ms_to_datetime(max(valid))

    @staticmethod
    def _ms_to_datetime(timestamp_ms: int) -> datetime:
        """Convert a millisecond epoch timestamp to a UTC datetime."""
        return datetime.fromtimestamp(timestamp_ms / 1000, tz=UTC)

    @staticmethod
    def _date_to_ms(date_str: str | None, end_of_day: bool) -> int | None:
        """Convert a YYYY-MM-DD date string to a millisecond epoch bound.

        end_of_day=True returns the last millisecond of that day so the
        resulting range bound is inclusive.
        """
        if not date_str:
            return None
        try:
            day = datetime.fromisoformat(date_str).replace(tzinfo=UTC)
        except ValueError as e:
            raise ValueError(f"Invalid date filter '{date_str}': expected YYYY-MM-DD") from e
        if end_of_day:
            return int((day + timedelta(days=1)).timestamp() * 1000) - 1
        return int(day.timestamp() * 1000)

    @staticmethod
    def _build_source_title(chat_name: str, title: str) -> str:
        """Build a human-readable source title for a discussion."""
        parts = []
        if chat_name:
            parts.append(f"{chat_name} discussion")
        else:
            parts.append("Chat discussion")
        if title:
            parts.append(f": {title}")
        return "".join(parts)

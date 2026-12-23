"""
Podcast Content Source

Implements ContentSourceInterface for podcast audio files.
Handles transcription, chunking, and metadata extraction.

Date metadata convention:
  - Filename MUST start with YYYY-MM-DD (e.g., 2026-03-15-episode-title.mp3)
  - OR data/langtalks/podcasts/manifest.json provides {"<filename>": {"episode_date": "...", ...}}
  - Ingestion fails fast if neither source yields a valid episode date.
"""

import json
import logging
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from config import get_settings
from constants import (
    SUPPORTED_AUDIO_EXTENSIONS,
    ContentSourceType,
    DIR_NAME_DATA,
    DIR_NAME_PODCAST_TRANSCRIPTS,
    DIR_NAME_PODCASTS,
    PODCAST_REGISTRY,
    PODCAST_SLUG_LANGTALKS,
    TranscriptionProvider,
)
from custom_types.field_keys import RAGChunkKeys, RAGChunkMetadataKeys
from rag.chunking.transcript_chunker import TranscriptChunker
from rag.sources.base import ContentChunk, ContentSourceInterface
from rag.transcription.factory import TranscriptionProviderFactory
from rag.transcription.interface import TranscriptionProviderInterface
from rag.transcription.local_transcripts import SEGMENTS_FILENAME, LocalTranscriptsProvider

logger = logging.getLogger(__name__)

# Re-exported from constants so existing importers of this module keep working;
# the canonical definition lives in constants.py now that the feed layer needs it
# too (a source module should not be the home of a shared constant).
__all__ = ["PODCAST_DATA_DIR", "PODCAST_MANIFEST_FILENAME", "SUPPORTED_AUDIO_EXTENSIONS", "PodcastSource", "podcast_data_dir", "transcript_language"]


def podcast_data_dir(community: str = PODCAST_SLUG_LANGTALKS) -> Path:
    """Community-scoped podcast assets dir: data/{community}/podcasts."""
    return Path(DIR_NAME_DATA) / community / DIR_NAME_PODCASTS


def transcript_language(slug: str) -> str:
    """Spoken language of a show's transcripts: the registry's, else the configured default."""
    show = PODCAST_REGISTRY.get(slug)
    return show.language if show else get_settings().rag.local_transcripts_language


PODCAST_DATA_DIR = podcast_data_dir()
PODCAST_MANIFEST_FILENAME = "manifest.json"
_FILENAME_DATE_PATTERN = re.compile(r"^(\d{4}-\d{2}-\d{2})")


class PodcastSource(ContentSourceInterface):
    """
    Content source for podcast audio files.

    Flow:
    1. Takes audio file path
    2. Resolves episode date from filename (YYYY-MM-DD prefix) and/or manifest
    3. Transcribes via TranscriptionProviderFactory
    4. Chunks transcript via TranscriptChunker (speaker-aware, timestamp-preserving)
    5. Returns ContentChunk list, every chunk tagged with the episode's date
    """

    source_type = ContentSourceType.PODCAST

    # True only when the caller passed a transcription_provider.
    _provider_is_explicit = False

    def __init__(
        self,
        podcast_slug: str = PODCAST_SLUG_LANGTALKS,
        transcription_provider: TranscriptionProviderInterface | None = None,
        audio_required: bool = True,
    ) -> None:
        """
        Args:
            podcast_slug: show whose data/{slug}/podcasts/ dir this source reads.
            transcription_provider: explicit provider; None picks one from settings.
            audio_required: False lets a bare audio filename resolve without the
                file on disk. The podcast sync job ingests publisher transcripts
                and never downloads that audio; identity (show + audio filename)
                and the stored source_id stay exactly as if the file were there.
        """
        settings = get_settings().rag
        self._podcast_slug = podcast_slug
        self._audio_required = audio_required
        # Per-show asset dir. Every path this source touches (audio, manifest)
        # hangs off this, so a PodcastSource("foo") reads data/foo/podcasts/.
        self._data_dir = podcast_data_dir(podcast_slug)
        self._chunker = TranscriptChunker(
            chunk_size=settings.podcast_chunk_size,
            chunk_overlap=settings.podcast_chunk_overlap,
        )
        # An explicitly passed provider always wins (see _provider_for). Otherwise
        # this one is used only for episodes with no transcript on disk. For the
        # local provider, transcripts live under the show's own dir, so a
        # non-default show resolves its own transcripts, not the langtalks ones.
        self._provider_is_explicit = transcription_provider is not None
        if transcription_provider is not None:
            self._transcription_provider = transcription_provider
        elif settings.transcription_provider == TranscriptionProvider.LOCAL:
            self._transcription_provider = self._local_provider()
        else:
            self._transcription_provider = TranscriptionProviderFactory.create()

    def _local_provider(self) -> LocalTranscriptsProvider:
        """Provider reading this show's transcripts/<audio-stem>/segments.json."""
        return LocalTranscriptsProvider(
            transcripts_dir=str(self._data_dir / DIR_NAME_PODCAST_TRANSCRIPTS),
            language=transcript_language(self._podcast_slug),
        )

    def _provider_for(self, audio_path: Path) -> TranscriptionProviderInterface:
        """Pick the transcription provider for one episode.

        A provider the caller passed in is used as is. Failing that, a transcript
        already on disk (publisher SRT stored by episode sync, or the offline ASR
        pipeline's output) wins: it is free, and running paid ASR over it would
        only duplicate it. Otherwise the configured provider runs.
        """
        if self._provider_is_explicit:
            return self._transcription_provider
        segments_path = self._data_dir / DIR_NAME_PODCAST_TRANSCRIPTS / audio_path.stem / SEGMENTS_FILENAME
        if segments_path.is_file():
            logger.info(f"Using transcript on disk for {audio_path.name}: {segments_path}")
            return self._local_provider()
        return self._transcription_provider

    def canonical_source_id(self, source_id: str) -> str:
        """Chunks are stamped with uuid5(resolved audio path), not the raw path.

        Must stay in lockstep with the episode_id derivation in extract();
        without this mapping every /ingest/podcasts/scan run duplicated the
        entire podcast corpus (source_exists never matched the stored id).
        """
        audio_path = self._resolve_audio_path(source_id)
        return str(uuid.uuid5(uuid.NAMESPACE_URL, str(audio_path)))

    def existing_chunks_filter(self, source_id: str) -> dict[str, Any]:
        """Match an episode's stored chunks by (show, audio filename), not by source_id.

        The stored source_id hashes the audio PATH, so the same episode gets a
        new id whenever the data dir moves or the app runs from another
        checkout. That is how LangTalks 68-70 were stored twice when the
        podcast dir moved from data/podcasts/ to data/{slug}/podcasts/.
        """
        audio_path = self._resolve_audio_path(source_id)
        slug = self._load_manifest_entry(audio_path).get("podcast_slug") or self._podcast_slug
        return {
            RAGChunkKeys.CONTENT_SOURCE: str(ContentSourceType.PODCAST),
            RAGChunkKeys.PODCAST_SLUG: slug,
            f"{RAGChunkKeys.METADATA}.{RAGChunkMetadataKeys.AUDIO_FILE}": audio_path.name,
        }

    async def extract(self, source_id: str, **kwargs) -> list[ContentChunk]:
        """
        Transcribe and chunk a podcast audio file.

        Args:
            source_id: Path to the audio file (absolute or relative to data/langtalks/podcasts/)
            **kwargs:
                title: Optional episode title (defaults to filename stem)
                episode_date: Optional ISO date string overriding filename/manifest
                podcast_slug: Optional podcast tenant slug stamped on every chunk
                    (defaults to the LangTalks corpus). Resolution order:
                    kwarg -> manifest entry -> PODCAST_SLUG_LANGTALKS.

        Returns:
            List of ContentChunk instances

        Raises:
            FileNotFoundError: If the audio file does not exist
            ValueError: If no episode date can be derived (fail-fast on missing dates)
            RuntimeError: If transcription fails
        """
        audio_path = self._resolve_audio_path(source_id)
        manifest_entry = self._load_manifest_entry(audio_path)

        title = kwargs.get("title") or manifest_entry.get("title") or audio_path.stem
        podcast_slug = kwargs.get("podcast_slug") or manifest_entry.get("podcast_slug") or self._podcast_slug
        explicit_episode_date = kwargs.get("episode_date") or manifest_entry.get("episode_date")
        episode_date = self._resolve_episode_date(audio_path, explicit_episode_date)

        logger.info(f"Extracting podcast source: {audio_path.name}, title={title}, episode_date={episode_date.date().isoformat()}")

        transcription = await self._provider_for(audio_path).transcribe(str(audio_path))

        episode_id = kwargs.get("episode_id", str(uuid.uuid5(uuid.NAMESPACE_URL, str(audio_path))))

        episode_metadata = {
            "episode_title": title,
            "episode_date": episode_date.date().isoformat(),
            RAGChunkMetadataKeys.AUDIO_FILE: audio_path.name,
            "duration_seconds": transcription.duration_seconds,
            "language": transcription.language,
            "total_segments": len(transcription.segments),
        }
        if "guests" in manifest_entry:
            episode_metadata["guests"] = manifest_entry["guests"]

        chunks = self._chunker.chunk_segments(
            segments=transcription.segments,
            source_id=episode_id,
            source_title=title,
            source_date_start=episode_date,
            source_date_end=episode_date,
            metadata=episode_metadata,
        )

        # Stamp the podcast tenant slug on every chunk so search_podcasts can
        # scope retrieval to a single show. The source owns tenant identity; the
        # chunker stays tenant-agnostic.
        for chunk in chunks:
            chunk.podcast_slug = podcast_slug

        logger.info(f"Podcast extraction complete: {audio_path.name} -> {len(chunks)} chunks (podcast_slug={podcast_slug})")
        return chunks

    async def list_sources(self) -> list[dict]:
        """List audio files in this show's data/{slug}/podcasts/ directory."""
        sources = []
        if not self._data_dir.exists():
            logger.warning(f"Podcast directory does not exist: {self._data_dir}")
            return sources

        for audio_file in sorted(self._data_dir.iterdir()):
            if audio_file.suffix.lower() in SUPPORTED_AUDIO_EXTENSIONS:
                sources.append(
                    {
                        "source_id": str(audio_file),
                        "title": audio_file.stem,
                        "filename": audio_file.name,
                        "size_bytes": audio_file.stat().st_size,
                    }
                )

        return sources

    async def get_source_metadata(self, source_id: str) -> dict:
        """Get metadata for a specific audio file."""
        audio_path = self._resolve_audio_path(source_id)
        stat = audio_path.stat()
        return {
            "source_id": source_id,
            "title": audio_path.stem,
            "filename": audio_path.name,
            "size_bytes": stat.st_size,
            "extension": audio_path.suffix,
        }

    def _resolve_audio_path(self, source_id: str) -> Path:
        """Resolve source_id to an absolute Path, checking existence.

        A bare filename resolves against this show's data/{slug}/podcasts/ dir.
        """
        path = Path(source_id)
        if path.is_absolute() and path.exists():
            return path

        relative_path = self._data_dir / source_id
        if relative_path.exists():
            return relative_path
        if not self._audio_required and path.name == source_id:
            return relative_path

        if path.exists():
            return path

        raise FileNotFoundError(f"Audio file not found: '{source_id}'. Searched: {source_id}, {relative_path}")

    def _load_manifest_entry(self, audio_path: Path) -> dict:
        """Load this episode's entry from data/{slug}/podcasts/manifest.json, if present."""
        manifest_path = self._data_dir / PODCAST_MANIFEST_FILENAME
        if not manifest_path.exists():
            return {}

        try:
            with open(manifest_path) as f:
                manifest = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            raise ValueError(f"Podcast manifest at {manifest_path} is unreadable: {e}") from e

        return manifest.get(audio_path.name, {})

    def _resolve_episode_date(self, audio_path: Path, explicit_date: str | None) -> datetime:
        """Resolve an episode date from explicit override or filename prefix.

        Fail-fast: every podcast chunk MUST be tagged with the episode date so that
        date-scoped retrieval works correctly.
        """
        if explicit_date:
            try:
                parsed = datetime.fromisoformat(explicit_date)
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
            except ValueError as e:
                raise ValueError(f"Podcast {audio_path.name}: explicit episode_date '{explicit_date}' is not a valid ISO date") from e

        match = _FILENAME_DATE_PATTERN.match(audio_path.stem)
        if not match:
            raise ValueError(f"Podcast {audio_path.name}: cannot derive episode date. Either rename to 'YYYY-MM-DD-<title>{audio_path.suffix}' or add an entry to {self._data_dir / PODCAST_MANIFEST_FILENAME} with 'episode_date'.")

        try:
            parsed = datetime.fromisoformat(match.group(1))
        except ValueError as e:
            raise ValueError(f"Podcast {audio_path.name}: filename date '{match.group(1)}' is invalid") from e

        return parsed.replace(tzinfo=UTC)

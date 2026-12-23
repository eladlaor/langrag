"""
Podcast sync job: add a show's new episodes to the RAG corpus.

Runs weekly, in the cloud or on a Mac:

    # Cloud Run Job langrag-podcast-sync (publisher SRT, else the Whisper API)
    python -m rag.feeds.sync_job --show mongodb-podcast
    # Apple Silicon Mac: Hebrew shows, transcribed locally on the GPU for $0
    python -m rag.feeds.sync_job --show langtalks osim-tochna explainable --transcriber local

The job has no persistent disk, so the database is the only record of what is
already in. Each run:

1. Reads the newest episode date already ingested for the show. A show with no
   chunks fails the run unless --backfill is given.
2. Reads the show's RSS feed and keeps episodes published on or after that date
   (same-day episodes included, so a second episode on that day is not missed),
   and inside the show's retention window (PodcastShow.max_episode_age_days,
   see rag.feeds.retention): the Hebrew shows keep 90 days, the MongoDB Podcast
   keeps everything.
3. Skips every episode whose chunks exist (show + audio filename, the same
   identity the ingestion pipeline uses), so a re-run adds nothing.
4. Gets a transcript: the publisher's <podcast:transcript> SRT when the feed has
   one. Otherwise the audio goes through the run's transcriber: the OpenAI
   Whisper API (re-encoded to fit its upload limit), or, with --transcriber
   local, mlx-whisper plus pyannote on this machine. Whisper and embedding spend
   are charged against a per-show cap before the call is made; crossing it fails
   that show. Local audio is deleted once the episode is stored.
5. Chunks, embeds and stores through the regular ingestion pipeline, so new
   chunks are indistinguishable from the ones ingested through the API.
6. Prunes, for every registry show with a retention window, stored chunks whose
   episode date fell out of it (never newsletters, never a show without one).
7. Logs one structured summary line per show (event=podcast_sync_summary),
   including pruned_chunks and pruned_by_show.

--dry-run stops after step 3: it reports what would be added, spends nothing
and prunes nothing.

--backfill drops the anchor of step 1: every in-window feed episode that has a
publisher transcript and is not stored is ingested; episodes without one are
skipped and logged (no Whisper spend). It first projects the added storage and
stops if the database would pass 70% of its quota (rag.ops.storage_guard).
A failing show does not stop the others; any failure exits non-zero, which the
cloud job's failure alert reports.
"""

import argparse
import asyncio
import json
import logging
import subprocess
import sys
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from config import get_settings
from constants import (
    DIR_NAME_PODCAST_TRANSCRIPTS,
    EMBEDDING_CHARS_PER_TOKEN_ESTIMATE,
    EMBEDDING_PRICE_USD_PER_MILLION_TOKENS,
    OPENAI_AUDIO_UPLOAD_LIMIT_BYTES,
    PODCAST_REGISTRY,
    PODCAST_SYNC_FAILED_EVENT,
    PODCAST_SYNC_SUMMARY_EVENT,
    SECONDS_PER_MINUTE,
    TOKENS_PER_MILLION,
    WHISPER_PRICE_USD_PER_MINUTE,
    WHISPER_TRANSCODE_BITRATE_BPS,
    WHISPER_TRANSCODE_SAMPLE_RATE_HZ,
    WHISPER_TRANSCODE_SUFFIX,
    ContentSourceType,
)
from custom_types.field_keys import RAGChunkKeys
from rag.feeds.episode_sync import download_enclosure, episode_filename
from rag.feeds.retention import episode_retention_days, prune_expired_chunks, retention_cutoff
from rag.feeds.rss_client import FeedEpisode, fetch_feed
from rag.ops.json_logging import configure_json_logging
from rag.ops.storage_guard import enforce, project_storage
from rag.sources.podcast_source import PodcastSource, podcast_data_dir, transcript_language
from rag.transcription.interface import TranscriptionProviderInterface
from rag.transcription.local_asr import LocalAsr
from rag.transcription.local_transcripts import SEGMENTS_FILENAME, TURNS_FILENAME, LocalTranscriptsProvider
from rag.transcription.published_transcripts import fetch_published_transcript, write_segments

logger = logging.getLogger(__name__)

_BITS_PER_BYTE = 8
_INGEST_RESULT_SKIPPED = "skipped"
_INGEST_RESULT_REASON = "reason"
_INGEST_RESULT_CHUNKS_STORED = "chunks_stored"
_INGEST_RESULT_CHUNKS_FAILED = "chunks_failed_embedding"
_SEGMENT_TEXT = "text"
_SEGMENT_START = "start"
_SEGMENT_END = "end"
_LOG_FIELD_EVENT = "event"
_FFMPEG_STDERR_TAIL_CHARS = 2000
_COST_DECIMALS = 4
_MINUTES_DECIMALS = 1


class PodcastSyncError(RuntimeError):
    """The sync cannot proceed safely; the run must fail and alert."""


class CostCapExceededError(PodcastSyncError):
    """The next paid call would push this run's spend over its cap."""


class TranscriptOrigin(StrEnum):
    PUBLISHER = "publisher"
    WHISPER = "whisper"
    LOCAL = "local"


class TranscriptRoute(StrEnum):
    """How an episode without a publisher transcript is transcribed."""

    WHISPER = "whisper"
    LOCAL = "local"


@dataclass
class CostMeter:
    """Running OpenAI spend of one run, checked against its cap before each call."""

    cap_usd: float
    spent_usd: float = 0.0

    def reserve(self, amount_usd: float, purpose: str) -> None:
        """Charge amount_usd, or raise without charging when it would cross the cap."""
        projected = self.spent_usd + amount_usd
        if projected > self.cap_usd:
            raise CostCapExceededError(f"CostMeter.reserve: {purpose} would cost ${amount_usd:.4f}, taking this run to ${projected:.4f}, over its ${self.cap_usd:.2f} cap (PODCAST_SYNC_MAX_COST_USD)")
        self.spent_usd = projected


@dataclass(frozen=True)
class AcquiredTranscript:
    origin: TranscriptOrigin
    text_chars: int
    whisper_seconds: float


@dataclass(frozen=True)
class SyncSummary:
    show: str
    newest_ingested_date: date | None  # None in backfill mode, which does not anchor on it
    episodes_checked: int
    episodes_new: int
    episodes_added: int
    chunks_added: int
    whisper_minutes: float
    cost_usd: float
    dry_run: bool = False
    backfill: bool = False
    episodes_skipped_no_transcript: int = 0
    pruned_chunks: int = 0
    pruned_by_show: dict[str, int] = field(default_factory=dict)

    def log_fields(self) -> dict[str, Any]:
        fields = asdict(self)
        fields[_LOG_FIELD_EVENT] = PODCAST_SYNC_SUMMARY_EVENT
        fields["newest_ingested_date"] = self.newest_ingested_date.isoformat() if self.newest_ingested_date else None
        fields["whisper_minutes"] = round(self.whisper_minutes, _MINUTES_DECIMALS)
        fields["cost_usd"] = round(self.cost_usd, _COST_DECIMALS)
        return fields


class ChunksStore(Protocol):
    async def latest_source_date(self, query: dict[str, Any]) -> Any: ...

    async def exists(self, query: dict[str, Any]) -> bool: ...


class LocalTranscriber(Protocol):
    def transcribe(self, audio: Path, episode_dir: Path) -> Path: ...

    def diarize(self, audio: Path, episode_dir: Path) -> Path: ...


class Ingestor(Protocol):
    async def ingest(self, source: Any, source_id: str, force_refresh: bool = False, **kwargs: Any) -> dict[str, Any]: ...


def select_candidates(episodes: list[FeedEpisode], newest_ingested: date | None, *, now: datetime, max_age_days: int | None) -> list[FeedEpisode]:
    """Feed episodes to consider, oldest first.

    An episode qualifies when it was published on or after the newest ingested
    date (None, in backfill mode, drops that condition) AND, when the show has a
    retention window, on or after its cutoff day (retention_cutoff, the same day
    the weekly prune uses). The window wins: an episode outside it is skipped
    even if it is newer than everything stored.
    """
    cutoff = retention_cutoff(now, max_age_days) if max_age_days is not None else None

    def wanted(episode: FeedEpisode) -> bool:
        day = episode.published_at.date()
        return (newest_ingested is None or day >= newest_ingested) and (cutoff is None or day >= cutoff)

    return sorted((e for e in episodes if wanted(e)), key=lambda e: e.published_at)


def whisper_cost_usd(duration_seconds: float) -> float:
    return duration_seconds / SECONDS_PER_MINUTE * WHISPER_PRICE_USD_PER_MINUTE


def embedding_cost_usd(text_chars: int, model: str, chunk_size: int, chunk_overlap: int) -> float:
    """Estimated embedding cost of a transcript, counting the text the chunk overlap repeats."""
    if model not in EMBEDDING_PRICE_USD_PER_MILLION_TOKENS:
        raise PodcastSyncError(f"embedding_cost_usd: no price for embedding model {model!r}; add it to EMBEDDING_PRICE_USD_PER_MILLION_TOKENS")
    embedded_chars = text_chars * (1 + chunk_overlap / chunk_size)
    return embedded_chars / EMBEDDING_CHARS_PER_TOKEN_ESTIMATE / TOKENS_PER_MILLION * EMBEDDING_PRICE_USD_PER_MILLION_TOKENS[model]


def transcode_for_whisper(source: Path, destination: Path) -> None:
    """Re-encode audio to mono constant-bitrate MP3 that fits the Whisper upload limit."""
    import imageio_ffmpeg  # Only the Whisper fallback needs the bundled ffmpeg binary.

    command = [
        imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-y", "-loglevel", "error",
        "-i", str(source), "-vn", "-ac", "1",
        "-ar", str(WHISPER_TRANSCODE_SAMPLE_RATE_HZ),
        "-codec:a", "libmp3lame", "-b:a", str(WHISPER_TRANSCODE_BITRATE_BPS),
        str(destination),
    ]  # fmt: skip
    try:
        subprocess.run(command, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as e:
        raise PodcastSyncError(f"transcode_for_whisper: ffmpeg failed on {source.name}: {e.stderr[-_FFMPEG_STDERR_TAIL_CHARS:]}") from e


def _segments_text_chars(segments_path: Path) -> int:
    try:
        segments = json.loads(segments_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise PodcastSyncError(f"_segments_text_chars: unreadable transcript {segments_path}: {e}") from e
    return sum(len(segment[_SEGMENT_TEXT]) for segment in segments)


class TranscriptAcquirer:
    """Puts an episode's transcript where the ingestion pipeline reads it.

    Layout: <transcripts_dir>/<audio-stem>/segments.json (plus turns.json from the
    local route), the same files the Mac pipeline produces, so ingestion is
    unchanged whichever way the text arrived. Exactly one fallback is wired for
    episodes without a publisher transcript: the Whisper API or local ASR.
    """

    def __init__(
        self,
        transcripts_dir: Path,
        audio_dir: Path,
        whisper: TranscriptionProviderInterface | None,
        meter: CostMeter,
        local_asr: LocalTranscriber | None = None,
        fetch_transcript: Callable[[str, Path], Path] = fetch_published_transcript,
        download: Callable[[str, Path], None] = download_enclosure,
        transcode: Callable[[Path, Path], None] = transcode_for_whisper,
    ) -> None:
        if (whisper is None) == (local_asr is None):
            raise PodcastSyncError("TranscriptAcquirer: wire exactly one fallback transcriber (whisper or local_asr)")
        self._transcripts_dir = transcripts_dir
        self._audio_dir = audio_dir
        self._whisper = whisper
        self._local_asr = local_asr
        self._meter = meter
        self._fetch_transcript = fetch_transcript
        self._download = download
        self._transcode = transcode

    async def acquire(self, episode: FeedEpisode, audio_filename: str) -> AcquiredTranscript:
        episode_dir = self._transcripts_dir / Path(audio_filename).stem
        if episode.transcript_url:
            path = await asyncio.to_thread(self._fetch_transcript, episode.transcript_url, episode_dir)
            logger.info("Using the publisher transcript", extra={"audio_file": audio_filename, "transcript_url": episode.transcript_url})
            return AcquiredTranscript(origin=TranscriptOrigin.PUBLISHER, text_chars=_segments_text_chars(path), whisper_seconds=0.0)
        if self._local_asr is not None:
            return await self._transcribe_locally(episode, audio_filename, episode_dir)
        return await self._transcribe_with_whisper(episode, audio_filename, episode_dir)

    def discard_audio(self, audio_filename: str) -> None:
        """Delete an episode's downloaded audio; called once the episode is stored."""
        (self._audio_dir / audio_filename).unlink(missing_ok=True)

    async def _transcribe_locally(self, episode: FeedEpisode, audio_filename: str, episode_dir: Path) -> AcquiredTranscript:
        """mlx-whisper + pyannote on this machine. Files from an earlier, interrupted run are reused."""
        segments_path = episode_dir / SEGMENTS_FILENAME
        turns_path = episode_dir / TURNS_FILENAME
        audio = self._audio_dir / audio_filename
        if not (segments_path.is_file() and turns_path.is_file()):
            self._audio_dir.mkdir(parents=True, exist_ok=True)
            if not audio.is_file():
                await asyncio.to_thread(self._download, episode.audio_url, audio)
            if not segments_path.is_file():
                await asyncio.to_thread(self._local_asr.transcribe, audio, episode_dir)
            if not turns_path.is_file():
                await asyncio.to_thread(self._local_asr.diarize, audio, episode_dir)
        logger.info("Local transcript ready", extra={"audio_file": audio_filename})
        return AcquiredTranscript(origin=TranscriptOrigin.LOCAL, text_chars=_segments_text_chars(segments_path), whisper_seconds=0.0)

    async def _transcribe_with_whisper(self, episode: FeedEpisode, audio_filename: str, episode_dir: Path) -> AcquiredTranscript:
        self._audio_dir.mkdir(parents=True, exist_ok=True)
        original = self._audio_dir / audio_filename
        transcoded = self._audio_dir / f"{Path(audio_filename).stem}{WHISPER_TRANSCODE_SUFFIX}"
        try:
            logger.warning("No publisher transcript; falling back to Whisper", extra={"audio_file": audio_filename, "audio_url": episode.audio_url})
            await asyncio.to_thread(self._download, episode.audio_url, original)
            await asyncio.to_thread(self._transcode, original, transcoded)

            size_bytes = transcoded.stat().st_size
            if size_bytes > OPENAI_AUDIO_UPLOAD_LIMIT_BYTES:
                raise PodcastSyncError(f"_transcribe_with_whisper: {audio_filename} is {size_bytes} bytes after re-encoding, over the Whisper upload limit of {OPENAI_AUDIO_UPLOAD_LIMIT_BYTES}")
            duration_seconds = size_bytes * _BITS_PER_BYTE / WHISPER_TRANSCODE_BITRATE_BPS
            self._meter.reserve(whisper_cost_usd(duration_seconds), f"Whisper on {audio_filename} ({duration_seconds / SECONDS_PER_MINUTE:.1f} min)")

            result = await self._whisper.transcribe(str(transcoded))
            segments = [{_SEGMENT_START: s.start, _SEGMENT_END: s.end, _SEGMENT_TEXT: s.text} for s in result.segments if s.text]
            if not segments:
                raise PodcastSyncError(f"_transcribe_with_whisper: Whisper returned no text for {audio_filename}")
            write_segments(segments, episode_dir)
            logger.info("Whisper transcript stored", extra={"audio_file": audio_filename, "segments": len(segments), "minutes": round(duration_seconds / SECONDS_PER_MINUTE, _MINUTES_DECIMALS)})
            return AcquiredTranscript(origin=TranscriptOrigin.WHISPER, text_chars=sum(len(s[_SEGMENT_TEXT]) for s in segments), whisper_seconds=duration_seconds)
        finally:
            original.unlink(missing_ok=True)
            transcoded.unlink(missing_ok=True)


class PodcastSyncJob:
    """One sync pass over one show. All collaborators are injected."""

    def __init__(
        self,
        slug: str,
        *,
        feed_url: str,
        chunks_repo: ChunksStore,
        pipeline: Ingestor,
        source: PodcastSource,
        acquirer: TranscriptAcquirer,
        meter: CostMeter,
        fetch_episodes: Callable[[str], Awaitable[list[FeedEpisode]]] | None = None,
        embedding_model: str | None = None,
        max_age_days: int | None = None,
        now: Callable[[], datetime] | None = None,
        dry_run: bool = False,
        backfill: bool = False,
        storage_guard: Callable[[int], Awaitable[None]] | None = None,
    ) -> None:
        settings = get_settings()
        self._slug = slug
        self._feed_url = feed_url
        self._chunks_repo = chunks_repo
        self._pipeline = pipeline
        self._source = source
        self._acquirer = acquirer
        self._meter = meter
        self._fetch_episodes = fetch_episodes or (lambda url: asyncio.to_thread(fetch_feed, url))
        self._embedding_model = embedding_model or settings.rag_embedding.model or settings.embedding.default_model
        self._chunk_size = settings.rag.podcast_chunk_size
        self._chunk_overlap = settings.rag.podcast_chunk_overlap
        self._max_age_days = max_age_days
        self._now = now or (lambda: datetime.now(UTC))
        self._dry_run = dry_run
        self._backfill = backfill
        self._storage_guard = storage_guard

    async def run(self) -> SyncSummary:
        if self._backfill and self._storage_guard is None:
            raise PodcastSyncError("PodcastSyncJob: backfill needs a storage guard; refusing to bulk-ingest without one")
        newest = None if self._backfill else await self._newest_ingested_date()
        episodes = await self._fetch_episodes(self._feed_url)
        candidates = select_candidates(episodes, newest, now=self._now(), max_age_days=self._max_age_days)
        skipped_no_transcript: list[FeedEpisode] = []
        if self._backfill:
            skipped_no_transcript = [e for e in candidates if not e.transcript_url]
            candidates = [e for e in candidates if e.transcript_url]
            if skipped_no_transcript:
                logger.info("Backfill skips episodes without a publisher transcript", extra={"show": self._slug, "count": len(skipped_no_transcript), "episodes": [episode_filename(e) for e in skipped_no_transcript]})
        logger.info("Podcast sync candidates", extra={"show": self._slug, "backfill": self._backfill, "newest_ingested_date": newest.isoformat() if newest else None, "max_episode_age_days": self._max_age_days, "feed_episodes": len(episodes), "candidates": [episode_filename(e) for e in candidates]})

        new_episodes = [e for e in candidates if not await self._is_ingested(episode_filename(e))]
        if self._backfill:
            await self._storage_guard(len(new_episodes))
        if self._dry_run:
            logger.info("Dry run: nothing transcribed or stored", extra={"show": self._slug, "would_add": [episode_filename(e) for e in new_episodes]})

        added = chunks = 0
        whisper_seconds = 0.0
        for episode in [] if self._dry_run else new_episodes:
            stored, seconds = await self._sync_episode(episode)
            if stored:
                added += 1
                chunks += stored
            whisper_seconds += seconds

        return SyncSummary(
            show=self._slug,
            newest_ingested_date=newest,
            episodes_checked=len(candidates),
            episodes_new=len(new_episodes),
            episodes_added=added,
            chunks_added=chunks,
            whisper_minutes=whisper_seconds / SECONDS_PER_MINUTE,
            cost_usd=self._meter.spent_usd,
            dry_run=self._dry_run,
            backfill=self._backfill,
            episodes_skipped_no_transcript=len(skipped_no_transcript),
        )

    async def _is_ingested(self, filename: str) -> bool:
        return await self._chunks_repo.exists(self._source.existing_chunks_filter(filename))

    async def _newest_ingested_date(self) -> date:
        query = {RAGChunkKeys.CONTENT_SOURCE: str(ContentSourceType.PODCAST), RAGChunkKeys.PODCAST_SLUG: self._slug}
        newest = await self._chunks_repo.latest_source_date(query)
        if newest is None:
            raise PodcastSyncError(f"PodcastSyncJob: show {self._slug!r} has no ingested episodes; seed it first or run with --backfill")
        return newest.date()

    async def _sync_episode(self, episode: FeedEpisode) -> tuple[int, float]:
        """Ingest one episode not yet in the DB. Returns (chunks stored, Whisper seconds)."""
        filename = episode_filename(episode)
        try:
            acquired = await self._acquirer.acquire(episode, filename)
            self._meter.reserve(embedding_cost_usd(acquired.text_chars, self._embedding_model, self._chunk_size, self._chunk_overlap), f"embedding {filename}")
            result = await self._pipeline.ingest(
                self._source,
                filename,
                title=episode.title,
                episode_date=episode.published_at.date().isoformat(),
                podcast_slug=self._slug,
            )
        except PodcastSyncError:
            raise
        except Exception as e:
            logger.error("Episode ingest failed", extra={"show": self._slug, "audio_file": filename, "error": str(e)})
            raise PodcastSyncError(f"PodcastSyncJob: ingest of {filename} failed: {e}") from e

        if result.get(_INGEST_RESULT_SKIPPED):
            logger.warning("Episode stored by a concurrent run", extra={"show": self._slug, "audio_file": filename, "reason": result.get(_INGEST_RESULT_REASON)})
            self._acquirer.discard_audio(filename)
            return 0, acquired.whisper_seconds
        stored = result.get(_INGEST_RESULT_CHUNKS_STORED, 0)
        if not stored:
            raise PodcastSyncError(f"PodcastSyncJob: {filename} stored no chunks (result={result})")
        if result.get(_INGEST_RESULT_CHUNKS_FAILED):
            raise PodcastSyncError(f"PodcastSyncJob: {filename} stored {stored} chunks but {result[_INGEST_RESULT_CHUNKS_FAILED]} failed to embed; delete its chunks and re-run")
        logger.info("Episode ingested", extra={"show": self._slug, "audio_file": filename, "transcript": str(acquired.origin), "chunks": stored})
        self._acquirer.discard_audio(filename)
        return stored, acquired.whisper_seconds


def build_source(slug: str) -> PodcastSource:
    """PodcastSource reading the transcripts this job writes, with no audio on disk."""
    transcripts_dir = podcast_data_dir(slug) / DIR_NAME_PODCAST_TRANSCRIPTS
    provider = LocalTranscriptsProvider(transcripts_dir=str(transcripts_dir), language=transcript_language(slug))
    return PodcastSource(slug, transcription_provider=provider, audio_required=False)


def _fallback_transcribers(route: TranscriptRoute, language: str) -> dict[str, Any]:
    """The acquirer's fallback for episodes without a publisher transcript."""
    if route == TranscriptRoute.LOCAL:
        return {"whisper": None, "local_asr": LocalAsr(language=language)}
    from rag.transcription.openai_whisper import OpenAIWhisperProvider

    return {"whisper": OpenAIWhisperProvider(language=language)}


async def run_sync(slug: str, *, route: TranscriptRoute = TranscriptRoute.WHISPER, dry_run: bool = False, backfill: bool = False) -> SyncSummary:
    """Wire the production collaborators, sync one show, then prune every show's expired episodes.

    The prune runs only after a successful, non-dry-run sync, over every
    registry show with a retention window (not just this one), so one weekly
    job keeps the whole podcast corpus inside its windows.
    """
    from db.connection import close_connection, get_database
    from db.repositories.chunks import ChunksRepository
    from rag.ingestion.pipeline import IngestionPipeline

    show = PODCAST_REGISTRY[slug]
    sync_settings = get_settings().podcast_sync
    meter = CostMeter(cap_usd=sync_settings.max_cost_usd)
    data_dir = podcast_data_dir(slug)
    try:
        db = await get_database()

        async def storage_guard(new_episodes: int) -> None:
            enforce(await project_storage(db, slug, new_episodes, limit_bytes=sync_settings.storage_limit_bytes, max_fraction=sync_settings.max_storage_fraction))

        chunks_repo = ChunksRepository(db)
        job = PodcastSyncJob(
            slug,
            feed_url=show.feed_url,
            chunks_repo=chunks_repo,
            pipeline=IngestionPipeline(),
            source=build_source(slug),
            acquirer=TranscriptAcquirer(
                transcripts_dir=data_dir / DIR_NAME_PODCAST_TRANSCRIPTS,
                audio_dir=data_dir,
                meter=meter,
                **_fallback_transcribers(route, show.language),
            ),
            meter=meter,
            max_age_days=episode_retention_days(slug),
            dry_run=dry_run,
            backfill=backfill,
            storage_guard=storage_guard,
        )
        summary = await job.run()
        if dry_run:
            return summary
        pruned = await prune_expired_chunks(chunks_repo, now=datetime.now(UTC))
        return replace(summary, pruned_chunks=sum(pruned.values()), pruned_by_show=pruned)
    finally:
        await close_connection()


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m rag.feeds.sync_job", description="Add podcasts' new episodes to the RAG corpus.")
    parser.add_argument("--show", required=True, nargs="+", choices=sorted(PODCAST_REGISTRY), help="One or more show slugs from PODCAST_REGISTRY, synced in order")
    parser.add_argument("--transcriber", type=TranscriptRoute, choices=list(TranscriptRoute), default=TranscriptRoute.WHISPER, help="Fallback for episodes without a publisher transcript: the OpenAI Whisper API, or mlx-whisper + pyannote on this Mac")
    parser.add_argument("--dry-run", action="store_true", help="Select and report new episodes; transcribe and store nothing")
    parser.add_argument("--backfill", action="store_true", help="Ingest every feed episode inside the show's retention window that has a publisher transcript and is not stored, instead of only those newer than the newest stored one. Episodes without a transcript are skipped (no Whisper). Stops first if projected storage would exceed PODCAST_SYNC_MAX_STORAGE_FRACTION of the quota.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Sync each show independently; one summary (or failure) line per show."""
    args = _parse_args(argv)
    configure_json_logging()
    failed: list[str] = []
    for slug in args.show:
        try:
            summary = asyncio.run(run_sync(slug, route=args.transcriber, dry_run=args.dry_run, backfill=args.backfill))
        except Exception as e:
            logger.error(f"Podcast sync failed for {slug}: {e}", extra={_LOG_FIELD_EVENT: PODCAST_SYNC_FAILED_EVENT, "show": slug, "error_type": type(e).__name__, "error": str(e)}, exc_info=True)
            failed.append(slug)
            continue
        logger.info(
            f"Podcast sync complete for {summary.show}: {summary.episodes_added} of {summary.episodes_new} new episode(s) added ({summary.episodes_checked} checked), {summary.chunks_added} chunks, ${summary.cost_usd:.4f}, {summary.pruned_chunks} expired chunks pruned{' [dry run]' if summary.dry_run else ''}",
            extra=summary.log_fields(),
        )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

"""
Podcast Worker

Drains the episode transcribe-and-ingest queue: claim a job, transcribe its
audio, embed and store the chunks, mark it done.

Runs as an asyncio task inside the app (started from the FastAPI lifespan), the
same shape as the feed poller. Transcription is slow — roughly 1-3x audio
duration on CPU — so it must not happen inline in a request, and it must survive
a restart mid-show.

Provider-agnostic by construction: the worker only ever touches
TranscriptionProviderFactory via PodcastSource, so local (faster-whisper +
pyannote, keeps diarization) and hosted (Whisper API) both plug in behind
RAG_TRANSCRIPTION_PROVIDER. That is what defers the local-vs-hosted decision
until there is real backlog data.

The ingestion pipeline itself is untouched — it is already source-agnostic and
idempotent, so this only adds queueing and lifecycle around it.
"""

import asyncio
import logging
from datetime import UTC, datetime

from config import get_settings
from constants import PodcastJobStatus, PodcastStatus
from custom_types.field_keys import PodcastJobKeys as Keys
from db.connection import get_database
from db.repositories.podcast_jobs import PodcastJobsRepository
from db.repositories.podcasts import PodcastsRepository

logger = logging.getLogger(__name__)

_worker_task: asyncio.Task | None = None
_shutdown_event: asyncio.Event | None = None


async def enqueue_show_episodes(podcast_slug: str) -> int:
    """Queue every not-yet-queued episode on disk for a show.

    Returns the number of NEW jobs created. Idempotent: episodes already queued
    or ingested are skipped, so this is safe to call after every feed poll.
    """
    from rag.sources.podcast_source import PodcastSource

    db = await get_database()
    jobs = PodcastJobsRepository(db)

    source = PodcastSource(podcast_slug=podcast_slug)
    available = await source.list_sources()

    queued = 0
    for entry in available:
        if await jobs.enqueue(podcast_slug, entry["source_id"]) is not None:
            queued += 1

    if queued:
        logger.info(f"Queued {queued} episode(s) for slug={podcast_slug}")
        # A show with work in flight is INGESTING, so onboarding progress is
        # visible without inspecting the job rows.
        await PodcastsRepository(db).set_status(podcast_slug, PodcastStatus.INGESTING)
    return queued


async def _process_job(job: dict) -> None:
    """Transcribe and ingest one claimed episode.

    Retries are bounded and the decision is made here (the repository only
    applies it): a job that has already used its attempts is failed terminally
    rather than cycling through the queue forever.
    """
    from rag.ingestion.pipeline import IngestionPipeline
    from rag.sources.podcast_source import PodcastSource

    job_id = job[Keys.JOB_ID]
    slug = job[Keys.PODCAST_SLUG]
    source_id = job[Keys.SOURCE_ID]
    db = await get_database()
    jobs = PodcastJobsRepository(db)

    try:
        logger.info(f"Transcribing and ingesting episode: slug={slug}, source_id={source_id}")
        source = PodcastSource(podcast_slug=slug)
        result = await IngestionPipeline().ingest(source, source_id, podcast_slug=slug)
        await jobs.complete(job_id, result.get("chunks_stored", 0))
        await _finalize_show_if_drained(db, slug)
    except Exception as e:
        max_attempts = get_settings().rag.podcast_job_max_attempts
        attempts = job.get(Keys.ATTEMPTS, 1)
        requeue = attempts < max_attempts
        await jobs.fail(job_id, str(e), requeue=requeue)
        if not requeue:
            logger.error(f"Episode permanently failed after {attempts} attempt(s): slug={slug}, source_id={source_id}: {e}", exc_info=True)
            await _finalize_show_if_drained(db, slug)


async def _finalize_show_if_drained(db, slug: str) -> None:
    """Move a show to ACTIVE once nothing is left queued or in flight.

    A show whose every episode failed is left INGESTING rather than advertised
    ACTIVE: it has no queryable chunks, and calling it active would misrepresent
    an empty corpus as a working one.
    """
    try:
        counts = await PodcastJobsRepository(db).status_counts(slug)
        outstanding = counts.get(str(PodcastJobStatus.QUEUED), 0) + counts.get(str(PodcastJobStatus.TRANSCRIBING), 0)
        if outstanding:
            return
        if counts.get(str(PodcastJobStatus.COMPLETED), 0):
            await PodcastsRepository(db).set_status(slug, PodcastStatus.ACTIVE)
            logger.info(f"Show ingestion finished, now queryable: slug={slug}")
    except Exception as e:
        logger.warning(f"Could not finalize show status for slug={slug}: {e}")


async def _worker_loop() -> None:
    """Claim and process jobs until shutdown; idle politely when empty."""
    settings = get_settings().rag
    poll_interval = settings.podcast_worker_poll_interval_seconds

    # Anything still TRANSCRIBING at startup was claimed by a process that no
    # longer exists — without this it would stay claimed forever and that
    # episode would silently never be ingested.
    try:
        await PodcastJobsRepository(await get_database()).reclaim_stale(datetime.now(UTC))
    except Exception as e:
        logger.warning(f"Could not reclaim stale podcast jobs at startup: {e}")

    while not _shutdown_event.is_set():
        try:
            job = await PodcastJobsRepository(await get_database()).claim_next()
            if job is None:
                # Queue empty: wait, but wake immediately on shutdown.
                try:
                    await asyncio.wait_for(_shutdown_event.wait(), timeout=poll_interval)
                    return
                except TimeoutError:
                    continue
            await _process_job(job)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            # The loop itself must survive: a transient DB error should not end
            # the worker and strand the whole queue.
            logger.error(f"Podcast worker loop error: {e}", exc_info=True)
            try:
                await asyncio.wait_for(_shutdown_event.wait(), timeout=poll_interval)
                return
            except TimeoutError:
                continue


async def start_podcast_worker() -> None:
    """Start the worker. Called once during FastAPI startup."""
    global _worker_task, _shutdown_event

    if not get_settings().rag.podcast_worker_enabled:
        logger.info("Podcast worker is disabled (RAG_PODCAST_WORKER_ENABLED=false)")
        return
    if _worker_task is not None:
        logger.warning("Podcast worker is already running")
        return

    _shutdown_event = asyncio.Event()
    _worker_task = asyncio.create_task(_worker_loop(), name="podcast_ingestion_worker")
    logger.info("Podcast worker started")


async def stop_podcast_worker() -> None:
    """Stop the worker. Called once during FastAPI shutdown."""
    global _worker_task, _shutdown_event

    if _shutdown_event is not None:
        _shutdown_event.set()
    if _worker_task is not None:
        _worker_task.cancel()
        try:
            await _worker_task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        _worker_task = None
    _shutdown_event = None
    logger.info("Podcast worker stopped")


def is_podcast_worker_running() -> bool:
    return _worker_task is not None and not _worker_task.done()


__all__ = [
    "enqueue_show_episodes",
    "is_podcast_worker_running",
    "start_podcast_worker",
    "stop_podcast_worker",
]

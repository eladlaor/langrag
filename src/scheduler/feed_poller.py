"""
Podcast feed poller (change-stream driven).

Keeps the corpus current without anyone running /extract-podcasts by hand: one
APScheduler IntervalTrigger job per ingestible show polls that show's RSS feed
and downloads whatever is new.

Mirrors the newsletter_scheduler design — APScheduler does the firing, a MongoDB
change stream on `podcasts` does discovery — with one deliberate difference:
newsletter schedules fire at an exact instant (DateTrigger), whereas feed polling
is recurring and has no meaningful "next run" stored on the row, so this uses
IntervalTrigger.

Only shows past the approval gate are polled. A PENDING show is invisible here,
which is what stops automated discovery from downloading audio nobody approved.
Downloading is where the cost starts: every fetched episode implies a
transcription.
"""

import asyncio
import logging
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from pymongo import ReadPreference

from config import get_settings
from constants import (
    CHANGE_STREAM_RECONNECT_DELAY_SECONDS,
    COLLECTION_PODCASTS,
    FEED_POLLER_JOB_ID_PREFIX,
    ChangeStreamOperation,
)
from custom_types.field_keys import PodcastCatalogKeys as Keys
from db.repositories.podcasts import INGESTIBLE_STATUSES

logger = logging.getLogger(__name__)

_scheduler: AsyncIOScheduler | None = None
_change_stream_task: asyncio.Task | None = None
_shutdown_event: asyncio.Event | None = None

_INGESTIBLE = {str(status) for status in INGESTIBLE_STATUSES}


def _job_id_for(slug: str) -> str:
    return f"{FEED_POLLER_JOB_ID_PREFIX}{slug}"


def _is_pollable(show: dict[str, Any]) -> bool:
    """Whether this show should have a polling job.

    Requires both a feed to poll and a status past the approval gate. A show
    without a feed_url is catalogued but unfetchable — polling it would just log
    failures every interval.
    """
    return bool(show.get(Keys.FEED_URL)) and show.get(Keys.STATUS) in _INGESTIBLE and show.get(Keys.ACTIVE, True)


async def poll_show(slug: str, feed_url: str) -> int:
    """Poll one show's feed and download any new episodes.

    Returns the number of episodes downloaded (0 when nothing is new, which is
    the common case).

    Errors are logged and swallowed rather than raised: this runs inside an
    APScheduler job, and one show's unreachable feed must not take down the
    poller for every other show. The show's status is left alone — a transient
    network failure is not grounds for marking a show FAILED.
    """
    from rag.feeds.episode_sync import sync_episodes
    from rag.feeds.rss_client import fetch_feed

    try:
        settings = get_settings().rag
        episodes = await asyncio.to_thread(fetch_feed, feed_url)
        if not episodes:
            logger.info(f"Feed poll: no episodes advertised, slug={slug}")
            return 0

        result = await asyncio.to_thread(sync_episodes, slug, episodes, settings.feed_poll_max_episodes)
        if result.has_new_episodes:
            logger.info(f"Feed poll: downloaded {len(result.downloaded)} new episode(s), slug={slug}")
            await _record_newest_episode(slug, episodes[0].published_at)
            # Downloaded audio is inert until transcribed, so hand the new
            # episodes to the ingestion queue. Enqueueing is idempotent, so a
            # failure here is recoverable on the next poll.
            await _enqueue_new_episodes(slug)
        return len(result.downloaded)
    except Exception as e:
        logger.error(f"Feed poll failed for slug={slug}: {e}", exc_info=True)
        return 0


async def _enqueue_new_episodes(slug: str) -> None:
    """Queue freshly downloaded episodes for transcription and ingestion."""
    try:
        from background_jobs.podcast_worker import enqueue_show_episodes

        await enqueue_show_episodes(slug)
    except Exception as e:
        logger.warning(f"Could not enqueue episodes for slug={slug}: {e}")


async def _record_newest_episode(slug: str, published_at) -> None:
    """Stamp the newest episode date seen, for operator visibility."""
    try:
        from db.connection import get_database
        from db.repositories.podcasts import PodcastsRepository

        await PodcastsRepository(await get_database()).mark_episode_seen(slug, published_at)
    except Exception as e:
        logger.warning(f"Could not record last_episode_seen_at for slug={slug}: {e}")


def _register_show_job(scheduler: AsyncIOScheduler, show: dict[str, Any]) -> None:
    """Add or replace the polling job for a show; remove it if not pollable."""
    slug = show.get(Keys.SLUG)
    if not slug:
        logger.warning("Catalog row with no slug; skipping feed job registration")
        return

    if not _is_pollable(show):
        _remove_show_job(scheduler, slug)
        return

    interval_hours = get_settings().rag.feed_poll_interval_hours
    scheduler.add_job(
        poll_show,
        trigger=IntervalTrigger(hours=interval_hours),
        id=_job_id_for(slug),
        args=[slug, show[Keys.FEED_URL]],
        replace_existing=True,
        # A missed window (process restart, long-running poll) should not stack
        # up duplicate fetches of the same feed.
        coalesce=True,
        max_instances=1,
    )
    logger.info(f"Registered feed poll job: slug={slug}, every {interval_hours}h")


def _remove_show_job(scheduler: AsyncIOScheduler, slug: str) -> None:
    job_id = _job_id_for(slug)
    if scheduler.get_job(job_id):
        scheduler.remove_job(job_id)
        logger.info(f"Removed feed poll job: slug={slug}")


async def _reconcile_jobs_from_db(scheduler: AsyncIOScheduler) -> None:
    """Rebuild the job set from the catalog (startup and post-reconnect)."""
    from db.connection import get_database
    from db.repositories.podcasts import PodcastsRepository

    shows = await PodcastsRepository(await get_database()).list_ingestible()
    for show in shows:
        _register_show_job(scheduler, show)
    logger.info(f"Feed poller reconciled: {len(shows)} ingestible show(s)")


async def _apply_change(scheduler: AsyncIOScheduler, change: dict[str, Any]) -> None:
    """Mirror one catalog change into the job set.

    An approval (PENDING -> APPROVED) arrives here as an update and starts
    polling the show without a restart; a deactivation removes the job.
    """
    operation = change.get("operationType")

    if operation == ChangeStreamOperation.DELETE:
        # Deletes carry no fullDocument, and documentKey holds only _id, so the
        # slug is unknown. Reconciling is cheap and keeps the job set correct.
        await _reconcile_jobs_from_db(scheduler)
        return

    if operation in (ChangeStreamOperation.INSERT, ChangeStreamOperation.UPDATE, ChangeStreamOperation.REPLACE):
        full_doc = change.get("fullDocument")
        if not full_doc:
            logger.debug(f"Skipping catalog change with no fullDocument: op={operation}")
            return
        _register_show_job(scheduler, full_doc)


async def _change_stream_watcher() -> None:
    """Watch `podcasts` and mirror changes into the poller's job set."""
    from db.connection import get_database

    scheduler = get_scheduler()

    while not _shutdown_event.is_set():
        try:
            db = await get_database()
            # Pin to the primary so the watcher never opens against a lagging
            # secondary and misses an approval.
            collection = db.get_collection(COLLECTION_PODCASTS, read_preference=ReadPreference.PRIMARY)
            change_stream = await collection.watch(full_document="updateLookup")
            async with change_stream as stream:
                logger.info(f"Change stream open on {COLLECTION_PODCASTS}")
                await _reconcile_jobs_from_db(scheduler)

                async for change in stream:
                    if _shutdown_event.is_set():
                        break
                    await _apply_change(scheduler, change)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error(
                f"Change stream on {COLLECTION_PODCASTS} failed: {e}. Reconciling from scratch and re-opening in {CHANGE_STREAM_RECONNECT_DELAY_SECONDS}s.",
                exc_info=True,
            )
            try:
                await asyncio.wait_for(_shutdown_event.wait(), timeout=CHANGE_STREAM_RECONNECT_DELAY_SECONDS)
                return
            except TimeoutError:
                continue


def get_scheduler() -> AsyncIOScheduler:
    """The poller's APScheduler instance.

    Separate from the newsletter scheduler's so a failure in one cannot stall
    the other's job set.
    """
    global _scheduler
    if _scheduler is None:
        _scheduler = AsyncIOScheduler()
    return _scheduler


async def start_feed_poller() -> None:
    """Start the poller. Called once during FastAPI startup."""
    global _change_stream_task, _shutdown_event

    if not get_settings().rag.feed_polling_enabled:
        logger.info("Feed polling is disabled (RAG_FEED_POLLING_ENABLED=false)")
        return

    scheduler = get_scheduler()
    if scheduler.running:
        logger.warning("Feed poller is already running")
        return

    scheduler.start()
    _shutdown_event = asyncio.Event()
    _change_stream_task = asyncio.create_task(_change_stream_watcher(), name="podcast_feed_change_stream")
    logger.info("Feed poller started (IntervalTrigger per show, change-stream discovery)")


async def stop_feed_poller() -> None:
    """Stop the poller. Called once during FastAPI shutdown."""
    global _change_stream_task, _shutdown_event

    if _shutdown_event is not None:
        _shutdown_event.set()
    if _change_stream_task is not None:
        _change_stream_task.cancel()
        try:
            await _change_stream_task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        _change_stream_task = None
    _shutdown_event = None

    scheduler = get_scheduler()
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("Feed poller stopped")


def is_feed_poller_running() -> bool:
    return get_scheduler().running


__all__ = [
    "is_feed_poller_running",
    "poll_show",
    "start_feed_poller",
    "stop_feed_poller",
]

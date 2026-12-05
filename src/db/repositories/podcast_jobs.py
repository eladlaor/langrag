"""
Podcast Jobs Repository

The transcribe-and-ingest work queue: one row per episode.

Transcription is the slow, expensive step (roughly 1-3x audio duration on CPU),
so it cannot run inline in a request. Queuing it makes onboarding a show
asynchronous, resumable across restarts, and observable — a caller can see how
far a show's ingestion has got, and a single bad episode fails alone instead of
taking a whole show's batch with it.

Claiming is atomic (findOneAndUpdate on QUEUED), so running more than one worker
never double-transcribes an episode.
"""

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase

from constants import COLLECTION_PODCAST_JOBS, PodcastJobStatus
from custom_types.field_keys import PodcastJobKeys as Keys
from db.repositories.base import BaseRepository

logger = logging.getLogger(__name__)


class PodcastJobsRepository(BaseRepository):
    """Repository for the episode transcribe-and-ingest queue."""

    def __init__(self, db: AsyncDatabase) -> None:
        super().__init__(db, COLLECTION_PODCAST_JOBS)

    async def enqueue(self, podcast_slug: str, source_id: str) -> str | None:
        """Queue one episode. Returns its job_id, or None if already queued.

        Idempotent by (podcast_slug, source_id): re-scanning a show whose
        episodes are already queued or ingested is a no-op rather than a way to
        transcribe the same audio twice. The unique index on that pair is the
        real guard; this check keeps the common path quiet.
        """
        try:
            existing = await self.find_one({Keys.PODCAST_SLUG: podcast_slug, Keys.SOURCE_ID: source_id})
            if existing is not None:
                logger.debug(f"Episode already queued: slug={podcast_slug}, source_id={source_id}, status={existing.get(Keys.STATUS)}")
                return None

            now = datetime.now(UTC)
            job_id = str(uuid.uuid4())
            await self.create(
                {
                    Keys.JOB_ID: job_id,
                    Keys.PODCAST_SLUG: podcast_slug,
                    Keys.SOURCE_ID: source_id,
                    Keys.STATUS: str(PodcastJobStatus.QUEUED),
                    Keys.ATTEMPTS: 0,
                    Keys.CREATED_AT: now,
                    Keys.UPDATED_AT: now,
                }
            )
            logger.info(f"Queued episode for ingestion: slug={podcast_slug}, source_id={source_id}, job_id={job_id}")
            return job_id
        except Exception as e:
            logger.error(f"Failed to enqueue episode slug={podcast_slug}, source_id={source_id}: {e}")
            raise

    async def claim_next(self) -> dict[str, Any] | None:
        """Atomically claim the oldest queued job, or None if the queue is empty.

        findOneAndUpdate filtered on QUEUED is what makes this safe with several
        workers: the status transition and the read are one operation, so two
        workers cannot both take the same episode.
        """
        try:
            now = datetime.now(UTC)
            return await self.collection.find_one_and_update(
                {Keys.STATUS: str(PodcastJobStatus.QUEUED)},
                {
                    "$set": {Keys.STATUS: str(PodcastJobStatus.TRANSCRIBING), Keys.STARTED_AT: now, Keys.UPDATED_AT: now},
                    "$inc": {Keys.ATTEMPTS: 1},
                },
                sort=[(Keys.CREATED_AT, 1)],
                return_document=ReturnDocument.AFTER,
            )
        except Exception as e:
            logger.error(f"Failed to claim next podcast job: {e}")
            raise

    async def complete(self, job_id: str, chunks_stored: int) -> None:
        """Mark a job COMPLETED and record how many chunks it produced."""
        try:
            now = datetime.now(UTC)
            await self.update_one(
                {Keys.JOB_ID: job_id},
                {"$set": {Keys.STATUS: str(PodcastJobStatus.COMPLETED), Keys.CHUNKS_STORED: chunks_stored, Keys.COMPLETED_AT: now, Keys.UPDATED_AT: now}},
            )
            logger.info(f"Episode ingestion complete: job_id={job_id}, chunks_stored={chunks_stored}")
        except Exception as e:
            logger.error(f"Failed to complete podcast job {job_id}: {e}")
            raise

    async def fail(self, job_id: str, error: str, requeue: bool) -> None:
        """Record a failure, either returning the job to the queue or ending it.

        The retry decision belongs to the worker (which knows the attempt count
        and the error), so this method only applies it. The reason is stored on
        the row, not just logged, so the API can explain why an episode never
        became queryable.
        """
        try:
            now = datetime.now(UTC)
            status = PodcastJobStatus.QUEUED if requeue else PodcastJobStatus.FAILED
            await self.update_one(
                {Keys.JOB_ID: job_id},
                {"$set": {Keys.STATUS: str(status), Keys.ERROR: error, Keys.UPDATED_AT: now}},
            )
            logger.warning(f"Episode ingestion failed: job_id={job_id}, requeued={requeue}, error={error}")
        except Exception as e:
            logger.error(f"Failed to record failure for podcast job {job_id}: {e}")
            raise

    async def reclaim_stale(self, older_than: datetime) -> int:
        """Return jobs stuck in TRANSCRIBING back to the queue.

        A worker killed mid-transcription leaves its job claimed forever; without
        this, that episode is silently never ingested. Called at worker startup,
        where "started before this process existed and is still TRANSCRIBING"
        means the previous owner is gone.
        """
        try:
            result = await self.collection.update_many(
                {Keys.STATUS: str(PodcastJobStatus.TRANSCRIBING), Keys.STARTED_AT: {"$lt": older_than}},
                {"$set": {Keys.STATUS: str(PodcastJobStatus.QUEUED), Keys.UPDATED_AT: datetime.now(UTC)}},
            )
            count = result.modified_count
            if count:
                logger.warning(f"Reclaimed {count} stale podcast job(s) left mid-transcription")
            return count
        except Exception as e:
            logger.error(f"Failed to reclaim stale podcast jobs: {e}")
            raise

    async def status_counts(self, podcast_slug: str) -> dict[str, int]:
        """Per-status job counts for a show, for onboarding progress display."""
        try:
            cursor = await self.collection.aggregate(
                [
                    {"$match": {Keys.PODCAST_SLUG: podcast_slug}},
                    {"$group": {"_id": f"${Keys.STATUS}", "count": {"$sum": 1}}},
                ]
            )
            return {row["_id"]: row["count"] async for row in cursor}
        except Exception as e:
            logger.error(f"Failed to get job status counts for slug={podcast_slug}: {e}")
            raise

    async def list_for_show(self, podcast_slug: str) -> list[dict[str, Any]]:
        """All jobs for a show, oldest first (no _id)."""
        try:
            return await self.find_many(
                {Keys.PODCAST_SLUG: podcast_slug},
                sort=[(Keys.CREATED_AT, 1)],
                projection={"_id": 0},
            )
        except Exception as e:
            logger.error(f"Failed to list jobs for slug={podcast_slug}: {e}")
            raise

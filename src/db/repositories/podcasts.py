"""
Podcasts Catalog Repository

CRUD for the `podcasts` catalog collection: one row per podcast (tenant) on the
multi-podcast platform.

This collection is the SOURCE OF TRUTH for which shows exist. `PODCAST_REGISTRY`
only seeds it with the curated shows at startup; a show onboarded from a pasted
URL or surfaced by topic discovery exists solely here, so registering a show is a
database insert rather than a code edit and redeploy.

Onboarding is status-gated (see PodcastStatus): a new show lands PENDING and is
not transcribed until approved, which bounds the cost of automated discovery.
Registry-seeded shows are seeded ACTIVE because their corpus is already ingested.
"""

import logging
from datetime import UTC, datetime
from typing import Any

from pymongo.asynchronous.database import AsyncDatabase

from constants import (
    COLLECTION_PODCASTS,
    PODCAST_REGISTRY,
    PODCAST_SLUG_LANGTALKS,
    PodcastShow,
    PodcastSourceOrigin,
    PodcastStatus,
)
from custom_types.field_keys import PodcastCatalogKeys as Keys
from db.repositories.base import BaseRepository

logger = logging.getLogger(__name__)

# Statuses whose shows may have episodes fetched/transcribed. PENDING is excluded
# on purpose: it is the human-approval gate in front of the expensive work.
INGESTIBLE_STATUSES = (PodcastStatus.APPROVED, PodcastStatus.INGESTING, PodcastStatus.ACTIVE)


class PodcastsRepository(BaseRepository):
    """Repository for the podcast catalog."""

    def __init__(self, db: AsyncDatabase) -> None:
        super().__init__(db, COLLECTION_PODCASTS)

    async def upsert_podcast(
        self,
        slug: str,
        title: str,
        description: str,
        active: bool = True,
        feed_url: str | None = None,
        language: str | None = None,
        source_url: str | None = None,
        topics: list[str] | None = None,
        status: PodcastStatus | None = None,
        origin: PodcastSourceOrigin | None = None,
        added_by: str | None = None,
    ) -> None:
        """Insert or update a catalog row by slug.

        Idempotent and deterministic: a repeat call with the same slug updates the
        display fields but never duplicates the row and never resets created_at
        (created_at is only set on first insert via $setOnInsert).

        `status` and `origin` are written ONLY on insert. Re-seeding must never
        drag an approved show back to its seed status, nor relabel the provenance
        of a show a human already acted on — that would silently re-gate a live
        corpus on every startup.

        Optional fields are omitted from `$set` when None rather than written as
        null, so a narrow update (e.g. refreshing a title) cannot blank out a
        feed_url or topic list that another path populated.
        """
        try:
            update_fields: dict[str, Any] = {
                Keys.TITLE: title,
                Keys.DESCRIPTION: description,
                Keys.ACTIVE: active,
            }
            for key, value in (
                (Keys.FEED_URL, feed_url),
                (Keys.LANGUAGE, language),
                (Keys.SOURCE_URL, source_url),
                (Keys.TOPICS, topics),
                (Keys.ADDED_BY, added_by),
            ):
                if value is not None:
                    update_fields[key] = value

            await self.update_one(
                {Keys.SLUG: slug},
                {
                    "$set": update_fields,
                    "$setOnInsert": {
                        Keys.SLUG: slug,
                        Keys.CREATED_AT: datetime.now(UTC),
                        Keys.STATUS: str(status or PodcastStatus.PENDING),
                        Keys.ORIGIN: str(origin or PodcastSourceOrigin.USER_SUBMITTED),
                    },
                },
                upsert=True,
            )
            logger.info(f"Upserted podcast catalog row: slug={slug}, active={active}")
        except Exception as e:
            logger.error(f"Failed to upsert podcast catalog row slug={slug}: {e}")
            raise

    async def set_status(self, slug: str, status: PodcastStatus) -> bool:
        """Transition a show's lifecycle status. Returns False if no such slug.

        The approval gate (PENDING -> APPROVED) runs through here, as do the
        ingestion transitions. Fail-fast on a DB error; a silently-dropped
        transition would either strand a show or let an unapproved one ingest.
        """
        try:
            # BaseRepository.update_one collapses the driver result to a bool by
            # design (True = modified or upserted). A False here means either no
            # such slug or the row already held this status; both are non-events
            # for the caller, which only needs to know a transition did not occur.
            changed = await self.update_one(
                {Keys.SLUG: slug},
                {"$set": {Keys.STATUS: str(status)}},
            )
            if not changed:
                logger.warning(f"set_status: no row updated for slug={slug} (unknown slug, or already {status})")
                return False
            logger.info(f"Podcast status transition: slug={slug} -> {status}")
            return True
        except Exception as e:
            logger.error(f"Failed to set status for slug={slug}: {e}")
            raise

    async def mark_episode_seen(self, slug: str, published_at: datetime) -> None:
        """Record the newest episode publish date observed on this show's feed."""
        try:
            await self.update_one(
                {Keys.SLUG: slug},
                {"$set": {Keys.LAST_EPISODE_SEEN_AT: published_at}},
            )
        except Exception as e:
            logger.error(f"Failed to mark episode seen for slug={slug}: {e}")
            raise

    async def list_by_status(self, status: PodcastStatus) -> list[dict[str, Any]]:
        """Return catalog rows in a given lifecycle status (no _id)."""
        try:
            return await self.find_many(
                {Keys.STATUS: str(status)},
                sort=[(Keys.SLUG, 1)],
                projection={"_id": 0},
            )
        except Exception as e:
            logger.error(f"Failed to list podcasts by status={status}: {e}")
            raise

    async def list_ingestible(self) -> list[dict[str, Any]]:
        """Return shows cleared for episode fetching (everything past PENDING).

        This is what the feed poller iterates: a PENDING show is deliberately
        invisible to it until a human approves.
        """
        try:
            return await self.find_many(
                {Keys.STATUS: {"$in": [str(s) for s in INGESTIBLE_STATUSES]}, Keys.ACTIVE: True},
                sort=[(Keys.SLUG, 1)],
                projection={"_id": 0},
            )
        except Exception as e:
            logger.error(f"Failed to list ingestible podcasts: {e}")
            raise

    async def slug_exists(self, slug: str) -> bool:
        """Whether a show with this slug is catalogued (any status).

        Membership checks read the catalog, not PODCAST_REGISTRY, so a show
        onboarded at runtime is immediately valid without a redeploy.
        """
        try:
            return await self.find_one({Keys.SLUG: slug}) is not None
        except Exception as e:
            logger.error(f"Failed to check slug existence slug={slug}: {e}")
            raise

    async def seed_from_registry(self, registry: dict[str, PodcastShow] = PODCAST_REGISTRY) -> None:
        """Seed one ACTIVE catalog row per curated show. Idempotent.

        Registry shows skip the approval gate: they are the vetted seed set and
        their corpus is already ingested, so seeding them PENDING would strand a
        live corpus behind an approval nobody is waiting to give. Because status
        is $setOnInsert, re-seeding never overwrites a status a human has since
        changed.
        """
        for show in registry.values():
            await self._seed_show(show)

    async def seed_langtalks(self) -> None:
        """Seed only the LangTalks catalog row (podcast #1). Idempotent.

        Thin back-compat wrapper over seed_from_registry for the seed slug.
        """
        await self._seed_show(PODCAST_REGISTRY[PODCAST_SLUG_LANGTALKS])

    async def _seed_show(self, show: PodcastShow) -> None:
        """Upsert one registry show as an ACTIVE, registry-origin catalog row."""
        await self.upsert_podcast(
            slug=show.slug,
            title=show.title,
            description=show.description,
            active=True,
            feed_url=show.feed_url,
            language=show.language,
            status=PodcastStatus.ACTIVE,
            origin=PodcastSourceOrigin.REGISTRY,
        )

    async def list_active(self) -> list[dict[str, Any]]:
        """Return active catalog rows (slug/title/description/created_at), no _id."""
        try:
            rows = await self.find_many(
                {Keys.ACTIVE: True},
                sort=[(Keys.SLUG, 1)],
                projection={"_id": 0},
            )
            return rows
        except Exception as e:
            logger.error(f"Failed to list active podcasts: {e}")
            raise

    async def get_by_slug(self, slug: str) -> dict[str, Any] | None:
        """Return a single catalog row by slug, or None."""
        try:
            return await self.find_one({Keys.SLUG: slug})
        except Exception as e:
            logger.error(f"Failed to get podcast by slug={slug}: {e}")
            raise

"""
Per-show episode retention.

Each show in PODCAST_REGISTRY declares how many days of episodes it keeps
(PodcastShow.max_episode_age_days): None keeps every episode (the MongoDB
Podcast), a number keeps that many days (the Hebrew shows, 90), and
RetentionPolicy.CONFIG_DEFAULT uses PODCAST_SYNC_MAX_EPISODE_AGE_DAYS.

The cutoff is a calendar day: an episode dated on the cutoff day is kept, one
dated the day before is out. Ingest selection and the weekly prune share it, so
the job never stores an episode its own prune would delete.
"""

import logging
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from config import get_settings
from constants import PODCAST_REGISTRY, ContentSourceType, RetentionPolicy
from custom_types.field_keys import RAGChunkKeys

logger = logging.getLogger(__name__)

_EPISODE_DATE_KEY = f"{RAGChunkKeys.METADATA}.episode_date"
_MONGO_LT = "$lt"


class ChunkDeleter(Protocol):
    async def delete_many(self, query: dict[str, Any]) -> int: ...


def episode_retention_days(slug: str) -> int | None:
    """How many days of episodes the show keeps; None means all of them."""
    show = PODCAST_REGISTRY.get(slug)
    setting = show.max_episode_age_days if show else RetentionPolicy.CONFIG_DEFAULT
    if setting == RetentionPolicy.CONFIG_DEFAULT:
        return get_settings().podcast_sync.max_episode_age_days
    return setting


def retention_cutoff(now: datetime, days: int) -> date:
    """First calendar day still inside a window of `days` ending at `now`."""
    return (now - timedelta(days=days)).date()


async def prune_expired_chunks(chunks: ChunkDeleter, *, now: datetime, slugs: Iterable[str] | None = None) -> dict[str, int]:
    """Delete podcast chunks dated before each show's cutoff. Returns deleted counts per show.

    Only podcast chunks of the named show are matched (content_source and
    podcast_slug are always in the filter), so newsletter chunks and shows
    without a window are never touched. Shows without a window are left out of
    the result.
    """
    pruned: dict[str, int] = {}
    for slug in slugs if slugs is not None else PODCAST_REGISTRY:
        days = episode_retention_days(slug)
        if days is None:
            continue
        cutoff = retention_cutoff(now, days).isoformat()
        query = {
            RAGChunkKeys.CONTENT_SOURCE: str(ContentSourceType.PODCAST),
            RAGChunkKeys.PODCAST_SLUG: slug,
            _EPISODE_DATE_KEY: {_MONGO_LT: cutoff},
        }
        try:
            pruned[slug] = await chunks.delete_many(query)
        except Exception as e:
            logger.error("Retention prune failed", extra={"show": slug, "cutoff": cutoff, "error": str(e)})
            raise
        logger.info("Retention prune", extra={"show": slug, "cutoff": cutoff, "retention_days": days, "pruned_chunks": pruned[slug]})
    return pruned

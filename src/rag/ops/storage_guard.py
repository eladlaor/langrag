"""
Storage guard for bulk podcast ingestion (sync job --backfill).

Projects what a backfill would add to the database and refuses to start when
the result would cross a fraction of the cluster's quota (Atlas M0: 512 MB).
Sizes are uncompressed data + index bytes, which overstates on-disk use and so
errs on the safe side. Atlas Search / Vector Search index files live outside
these numbers.
"""

import logging
from dataclasses import dataclass
from typing import Any

from constants import COLLECTION_RAG_CHUNKS, ContentSourceType
from custom_types.field_keys import RAGChunkKeys

logger = logging.getLogger(__name__)

_DB_STATS = "dbStats"
_COLL_STATS_STAGE = "$collStats"
_STORAGE_STATS = "storageStats"
_DATA_SIZE = "dataSize"
_INDEX_SIZE = "indexSize"
_STORAGE_SIZE = "storageSize"
_COLL_SIZE = "size"
_COLL_INDEX_SIZE = "totalIndexSize"
_COLL_COUNT = "count"
_EPISODE_KEY = f"{RAGChunkKeys.METADATA}.audio_file"
_BYTES_PER_MB = 1024 * 1024


class StorageLimitError(RuntimeError):
    """A bulk ingest would push the database past its allowed share of the quota."""


@dataclass(frozen=True)
class StorageProjection:
    used_bytes: int
    added_bytes: int
    limit_bytes: int
    max_fraction: float
    new_episodes: int
    chunks_per_episode: float
    bytes_per_chunk: float

    @property
    def projected_bytes(self) -> int:
        return self.used_bytes + self.added_bytes

    @property
    def projected_fraction(self) -> float:
        return self.projected_bytes / self.limit_bytes

    def log_fields(self) -> dict[str, Any]:
        return {
            "used_mb": round(self.used_bytes / _BYTES_PER_MB, 1),
            "added_mb": round(self.added_bytes / _BYTES_PER_MB, 1),
            "projected_mb": round(self.projected_bytes / _BYTES_PER_MB, 1),
            "limit_mb": round(self.limit_bytes / _BYTES_PER_MB, 1),
            "projected_fraction": round(self.projected_fraction, 3),
            "max_fraction": self.max_fraction,
            "new_episodes": self.new_episodes,
            "chunks_per_episode": round(self.chunks_per_episode, 1),
            "bytes_per_chunk": round(self.bytes_per_chunk),
        }


async def project_storage(db: Any, slug: str, new_episodes: int, *, limit_bytes: int, max_fraction: float) -> StorageProjection:
    """Current data + index bytes plus new_episodes x the show's average chunks x average chunk bytes."""
    try:
        db_stats = await db.command(_DB_STATS)
        coll_cursor = await db[COLLECTION_RAG_CHUNKS].aggregate([{_COLL_STATS_STAGE: {_STORAGE_STATS: {}}}])
        coll_stats = (await coll_cursor.to_list(1))[0][_STORAGE_STATS]
        show_query = {RAGChunkKeys.CONTENT_SOURCE: str(ContentSourceType.PODCAST), RAGChunkKeys.PODCAST_SLUG: slug}
        show_chunks = await db[COLLECTION_RAG_CHUNKS].count_documents(show_query)
        show_episodes = len(await db[COLLECTION_RAG_CHUNKS].distinct(_EPISODE_KEY, show_query))
    except Exception as e:
        logger.error("Storage projection failed", extra={"show": slug, "error": str(e)})
        raise StorageLimitError(f"project_storage: cannot measure storage for {slug}: {e}") from e
    if not show_episodes or not coll_stats[_COLL_COUNT]:
        raise StorageLimitError(f"project_storage: show {slug!r} has no stored episodes to size a backfill from")
    bytes_per_chunk = (coll_stats[_COLL_SIZE] + coll_stats[_COLL_INDEX_SIZE]) / coll_stats[_COLL_COUNT]
    chunks_per_episode = show_chunks / show_episodes
    return StorageProjection(
        # After deletes the on-disk size can exceed the logical size (space not
        # yet reclaimed); count whichever is larger.
        used_bytes=int(max(db_stats[_DATA_SIZE], db_stats[_STORAGE_SIZE]) + db_stats[_INDEX_SIZE]),
        added_bytes=int(new_episodes * chunks_per_episode * bytes_per_chunk),
        limit_bytes=limit_bytes,
        max_fraction=max_fraction,
        new_episodes=new_episodes,
        chunks_per_episode=chunks_per_episode,
        bytes_per_chunk=bytes_per_chunk,
    )


def enforce(projection: StorageProjection) -> None:
    """Raise StorageLimitError when the projection crosses the allowed fraction; log it either way."""
    logger.info("Backfill storage projection", extra=projection.log_fields())
    if projection.projected_fraction > projection.max_fraction:
        raise StorageLimitError(f"enforce: backfill would take the database to {projection.projected_bytes / _BYTES_PER_MB:.1f} MB, {projection.projected_fraction:.0%} of {projection.limit_bytes / _BYTES_PER_MB:.0f} MB, over the {projection.max_fraction:.0%} ceiling")

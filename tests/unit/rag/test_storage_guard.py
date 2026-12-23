"""Backfill storage guard: projection math and the 70% ceiling."""

import pytest

from rag.ops.storage_guard import StorageLimitError, StorageProjection, enforce, project_storage

MB = 1024 * 1024


class _Cursor:
    def __init__(self, docs):
        self.docs = docs

    async def to_list(self, n):
        return self.docs[:n]


class _Collection:
    async def aggregate(self, pipeline):
        return _Cursor([{"storageStats": {"size": 30 * MB, "totalIndexSize": 2 * MB, "count": 2000}}])

    async def count_documents(self, query):
        assert query == {"content_source": "podcast", "podcast_slug": "mongodb-podcast"}
        return 400

    async def distinct(self, key, query):
        assert key == "metadata.audio_file"
        return [f"ep{i}.mp3" for i in range(10)]


class _Db:
    async def command(self, name):
        assert name == "dbStats"
        return {"dataSize": 25 * MB, "storageSize": 35 * MB, "indexSize": 5 * MB}

    def __getitem__(self, name):
        return _Collection()


async def test_projection_uses_show_average_chunks_and_collection_average_bytes():
    """used = max(dataSize, storageSize) + indexSize: unreclaimed space after a prune still counts."""
    p = await project_storage(_Db(), "mongodb-podcast", 100, limit_bytes=512 * MB, max_fraction=0.7)
    assert p.chunks_per_episode == 40
    assert p.bytes_per_chunk == pytest.approx(32 * MB / 2000)
    assert p.used_bytes == 40 * MB
    assert p.added_bytes == int(100 * 40 * 32 * MB / 2000)  # 64 MB
    assert p.projected_bytes == pytest.approx(104 * MB, rel=1e-6)


def _projection(projected_mb: float) -> StorageProjection:
    return StorageProjection(used_bytes=int(projected_mb * MB), added_bytes=0, limit_bytes=100 * MB, max_fraction=0.7, new_episodes=0, chunks_per_episode=1, bytes_per_chunk=1)


def test_at_the_ceiling_passes_above_it_stops():
    enforce(_projection(70))
    with pytest.raises(StorageLimitError, match="70%"):
        enforce(_projection(70.5))

"""Per-show episode retention.

The MongoDB Podcast keeps every episode; the three Hebrew shows keep the last
90 days; a show without an explicit setting gets the configured default. The
weekly job prunes stored chunks outside each show's window and must never touch
newsletter chunks or a show without a window.
"""

import dataclasses
from datetime import UTC, date, datetime

import pytest

from config import get_settings
from constants import PODCAST_REGISTRY, PodcastShow, RetentionPolicy
from rag.feeds import retention
from rag.feeds.retention import episode_retention_days, prune_expired_chunks, retention_cutoff

NOW = datetime(2026, 12, 9, 6, 0, tzinfo=UTC)


class TestRegistryRetention:
    def test_mongodb_podcast_is_exempt(self):
        assert episode_retention_days("mongodb-podcast") is None

    @pytest.mark.parametrize("slug", ["langtalks", "osim-tochna", "explainable"])
    def test_hebrew_shows_keep_90_days(self, slug):
        assert episode_retention_days(slug) == 90

    def test_registry_entry_without_a_setting_uses_the_config_default(self, monkeypatch):
        monkeypatch.setattr(get_settings().podcast_sync, "max_episode_age_days", 45)
        show = dataclasses.replace(PODCAST_REGISTRY["langtalks"], slug="new-show", max_episode_age_days=RetentionPolicy.CONFIG_DEFAULT)
        monkeypatch.setitem(retention.PODCAST_REGISTRY, "new-show", show)
        assert episode_retention_days("new-show") == 45

    def test_show_outside_the_registry_uses_the_config_default(self):
        assert episode_retention_days("onboarded-at-runtime") == get_settings().podcast_sync.max_episode_age_days == 90

    def test_the_dataclass_default_is_the_config_default(self):
        show = PodcastShow(slug="s", title="t", description="d", feed_url="u")
        assert show.max_episode_age_days == RetentionPolicy.CONFIG_DEFAULT


def test_cutoff_is_a_calendar_day():
    assert retention_cutoff(NOW, 90) == date(2026, 9, 10)


# ============================================================================
# Prune
# ============================================================================


def _chunk(source: str, slug: str | None, episode_date: str | None) -> dict:
    metadata = {"episode_date": episode_date} if episode_date else {}
    return {"content_source": source, "podcast_slug": slug, "metadata": metadata}


class InMemoryChunks:
    """Applies the prune filter the way MongoDB would, for the keys it uses."""

    def __init__(self, docs: list[dict]) -> None:
        self.docs = docs
        self.filters: list[dict] = []

    @staticmethod
    def _matches(doc: dict, query: dict) -> bool:
        for key, condition in query.items():
            value = doc
            for part in key.split("."):
                value = value.get(part) if isinstance(value, dict) else None
            if isinstance(condition, dict):
                if value is None or not value < condition["$lt"]:
                    return False
            elif value != condition:
                return False
        return True

    async def delete_many(self, query: dict) -> int:
        self.filters.append(query)
        keep = [d for d in self.docs if not self._matches(d, query)]
        deleted = len(self.docs) - len(keep)
        self.docs = keep
        return deleted


class TestPrune:
    def _store(self) -> InMemoryChunks:
        return InMemoryChunks(
            [
                _chunk("podcast", "langtalks", "2026-09-09"),  # day before the cutoff: pruned
                _chunk("podcast", "langtalks", "2026-09-10"),  # cutoff day: kept
                _chunk("podcast", "langtalks", "2026-12-01"),
                _chunk("podcast", "mongodb-podcast", "2019-01-01"),  # exempt show: kept
                _chunk("newsletter", None, None),  # newsletter: never touched
                _chunk("newsletter", "langtalks", "2020-01-01"),
            ]
        )

    async def test_boundary_exempt_show_and_newsletters(self):
        store = self._store()
        pruned = await prune_expired_chunks(store, now=NOW, slugs=["langtalks", "mongodb-podcast"])

        assert pruned == {"langtalks": 1}
        remaining = [(d["content_source"], d["podcast_slug"], d["metadata"].get("episode_date")) for d in store.docs]
        assert ("podcast", "langtalks", "2026-09-10") in remaining
        assert ("podcast", "mongodb-podcast", "2019-01-01") in remaining
        assert sum(1 for r in remaining if r[0] == "newsletter") == 2
        assert all(f["content_source"] == "podcast" and f["podcast_slug"] == "langtalks" for f in store.filters)

    async def test_nothing_expired_prunes_nothing(self):
        store = InMemoryChunks([_chunk("podcast", "langtalks", "2026-12-01")])
        assert await prune_expired_chunks(store, now=NOW, slugs=["langtalks"]) == {"langtalks": 0}

    async def test_defaults_to_every_registry_show(self):
        store = self._store()
        pruned = await prune_expired_chunks(store, now=NOW)
        assert set(pruned) == {"langtalks", "osim-tochna", "explainable"}

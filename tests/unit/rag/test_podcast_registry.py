"""PODCAST_REGISTRY seeds the catalog with the curated shows, one row per entry.

The registry is SEED DATA, not the runtime source of truth — the `podcasts`
collection is (see test_podcast_catalog_gating.py). These tests cover the seed
path: every registry entry produces exactly one catalog row, carrying the
show's feed and language, seeded ACTIVE with registry provenance.

No Docker: the repository is replaced by an in-memory fake that records
upsert calls.
"""

from constants import (
    PODCAST_DESCRIPTION_LANGTALKS,
    PODCAST_LANGUAGE_ENGLISH,
    PODCAST_LANGUAGE_HEBREW,
    PODCAST_REGISTRY,
    PODCAST_SLUG_LANGTALKS,
    PODCAST_SLUG_MONGODB_PODCAST,
    PODCAST_TITLE_LANGTALKS,
    PodcastSourceOrigin,
    PodcastStatus,
)
from db.repositories.podcasts import PodcastsRepository


def test_registry_seeds_langtalks_from_existing_constants():
    entry = PODCAST_REGISTRY[PODCAST_SLUG_LANGTALKS]
    assert entry.title == PODCAST_TITLE_LANGTALKS
    assert entry.description == PODCAST_DESCRIPTION_LANGTALKS
    assert entry.feed_url  # RSS feed url present


def test_registry_includes_mongodb_podcast():
    entry = PODCAST_REGISTRY[PODCAST_SLUG_MONGODB_PODCAST]
    assert entry.slug == "mongodb-podcast"
    assert entry.title == "The MongoDB Podcast"
    assert entry.feed_url == "https://anchor.fm/s/1004c5698/podcast/rss"
    # English show: transcripts and catalog row must not inherit the Hebrew default.
    assert entry.language == PODCAST_LANGUAGE_ENGLISH


def test_registry_keyed_by_slug():
    for slug, entry in PODCAST_REGISTRY.items():
        assert entry.slug == slug


class _FakeRepo:
    """Records upsert_podcast kwargs. Reuses the real _seed_show so the
    registry-entry -> catalog-row mapping under test is the production one."""

    _seed_show = PodcastsRepository._seed_show

    def __init__(self):
        self.upserts: list[dict] = []

    async def upsert_podcast(self, **kwargs):
        self.upserts.append(kwargs)


async def test_seed_from_registry_upserts_one_row_per_entry():
    fake = _FakeRepo()
    # Call the real method with a fake `self` exposing only the seed helpers.
    await PodcastsRepository.seed_from_registry(fake, registry=PODCAST_REGISTRY)

    seeded_slugs = {u["slug"] for u in fake.upserts}
    assert seeded_slugs == set(PODCAST_REGISTRY.keys())
    assert len(fake.upserts) == len(PODCAST_REGISTRY)
    assert all(u["active"] is True for u in fake.upserts)

    lt = next(u for u in fake.upserts if u["slug"] == PODCAST_SLUG_LANGTALKS)
    assert lt["title"] == PODCAST_TITLE_LANGTALKS
    assert lt["description"] == PODCAST_DESCRIPTION_LANGTALKS


async def test_seeded_shows_are_active_and_registry_origin():
    """Curated shows skip the PENDING approval gate — their corpus is ingested."""
    fake = _FakeRepo()
    await PodcastsRepository.seed_from_registry(fake, registry=PODCAST_REGISTRY)

    assert all(u["status"] is PodcastStatus.ACTIVE for u in fake.upserts)
    assert all(u["origin"] is PodcastSourceOrigin.REGISTRY for u in fake.upserts)


async def test_seed_carries_feed_url_and_language():
    """Without a feed on the row, the poller could never fetch new episodes."""
    fake = _FakeRepo()
    await PodcastsRepository.seed_from_registry(fake, registry=PODCAST_REGISTRY)

    for upsert in fake.upserts:
        assert upsert["feed_url"] == PODCAST_REGISTRY[upsert["slug"]].feed_url
        assert upsert["language"]

    # LangTalks is Hebrew-spoken despite English episode titles: its feed
    # declares <language>he</language> and transcription runs --language he.
    lt = next(u for u in fake.upserts if u["slug"] == PODCAST_SLUG_LANGTALKS)
    assert lt["language"] == PODCAST_LANGUAGE_HEBREW

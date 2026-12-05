"""
Catalog-as-source-of-truth: status gating and seed semantics.

The `podcasts` collection — not PODCAST_REGISTRY — decides which shows exist,
so a show onboarded at runtime is valid without a redeploy. Onboarding is
status-gated: a show lands PENDING and nothing is transcribed until it is
approved, which is what bounds the cost of automated topic discovery.

These tests exercise the gating rules and the Mongo update documents the
repository builds, using a fake collection rather than a live database, so they
run anywhere (the DB-backed behaviours live in test_podcasts_repository.py,
which requires MongoDB and auto-skips).
"""

import pytest

from constants import (
    COLLECTION_PODCASTS,
    PODCAST_LANGUAGE_HEBREW,
    PODCAST_REGISTRY,
    PODCAST_SLUG_LANGTALKS,
    PodcastSourceOrigin,
    PodcastStatus,
)
from custom_types.field_keys import PodcastCatalogKeys as Keys
from db.repositories.podcasts import INGESTIBLE_STATUSES, PodcastsRepository


# ============================================================================
# FAKES
# ============================================================================


class _FakeUpdateResult:
    """Mirrors the pymongo UpdateResult fields BaseRepository.update_one reads."""

    def __init__(self, matched_count: int = 1):
        self.matched_count = matched_count
        self.modified_count = matched_count
        self.upserted_id = None


class _FakeCollection:
    """Captures update_one calls so the built Mongo document can be asserted."""

    def __init__(self, matched_count: int = 1):
        self.calls: list[tuple[dict, dict, bool]] = []
        self._matched_count = matched_count

    async def update_one(self, filter_doc, update_doc, upsert=False, **kwargs):
        self.calls.append((filter_doc, update_doc, upsert))
        return _FakeUpdateResult(self._matched_count)


def _repo(matched_count: int = 1) -> tuple[PodcastsRepository, _FakeCollection]:
    """A repository whose collection is a capture fake (no DB needed).

    Bypasses __init__ (which wants a live AsyncDatabase) and supplies the two
    attributes BaseRepository actually touches on this path: the collection and
    its name (used in log lines).
    """
    repo = PodcastsRepository.__new__(PodcastsRepository)
    fake = _FakeCollection(matched_count)
    repo.collection = fake
    repo.collection_name = COLLECTION_PODCASTS
    return repo, fake


# ============================================================================
# THE APPROVAL GATE
# ============================================================================


class TestIngestionGate:
    """PENDING is the human-approval gate in front of expensive transcription."""

    def test_pending_is_not_ingestible(self):
        assert PodcastStatus.PENDING not in INGESTIBLE_STATUSES

    def test_failed_is_not_ingestible(self):
        assert PodcastStatus.FAILED not in INGESTIBLE_STATUSES

    @pytest.mark.parametrize("status", [PodcastStatus.APPROVED, PodcastStatus.INGESTING, PodcastStatus.ACTIVE])
    def test_post_approval_statuses_are_ingestible(self, status):
        assert status in INGESTIBLE_STATUSES

    def test_every_status_is_classified(self):
        """A new status must be consciously placed on one side of the gate."""
        gated = {PodcastStatus.PENDING, PodcastStatus.FAILED}
        assert gated | set(INGESTIBLE_STATUSES) == set(PodcastStatus)


# ============================================================================
# STATUS IS WRITE-ONCE ON INSERT
# ============================================================================


class TestSeedDoesNotClobberStatus:
    """Re-seeding must never re-gate a corpus a human already approved."""

    @pytest.mark.asyncio
    async def test_status_and_origin_are_set_only_on_insert(self):
        repo, fake = _repo()
        await repo.upsert_podcast(slug="s", title="T", description="D", status=PodcastStatus.ACTIVE)

        _, update_doc, upsert = fake.calls[0]
        assert upsert is True
        assert Keys.STATUS in update_doc["$setOnInsert"]
        assert Keys.ORIGIN in update_doc["$setOnInsert"]
        # The decisive assertion: a repeat call cannot move an existing row's
        # status, because status never appears in $set.
        assert Keys.STATUS not in update_doc["$set"]
        assert Keys.ORIGIN not in update_doc["$set"]

    @pytest.mark.asyncio
    async def test_defaults_to_pending_when_status_omitted(self):
        """An unspecified show is gated, not silently trusted."""
        repo, fake = _repo()
        await repo.upsert_podcast(slug="s", title="T", description="D")

        assert fake.calls[0][1]["$setOnInsert"][Keys.STATUS] == str(PodcastStatus.PENDING)

    @pytest.mark.asyncio
    async def test_defaults_to_user_submitted_origin(self):
        repo, fake = _repo()
        await repo.upsert_podcast(slug="s", title="T", description="D")

        assert fake.calls[0][1]["$setOnInsert"][Keys.ORIGIN] == str(PodcastSourceOrigin.USER_SUBMITTED)

    @pytest.mark.asyncio
    async def test_registry_seed_is_active_and_registry_origin(self):
        """Curated shows skip the gate: their corpus is already ingested."""
        repo, fake = _repo()
        await repo._seed_show(PODCAST_REGISTRY[PODCAST_SLUG_LANGTALKS])

        on_insert = fake.calls[0][1]["$setOnInsert"]
        assert on_insert[Keys.STATUS] == str(PodcastStatus.ACTIVE)
        assert on_insert[Keys.ORIGIN] == str(PodcastSourceOrigin.REGISTRY)

    @pytest.mark.asyncio
    async def test_seed_carries_feed_url_and_language(self):
        repo, fake = _repo()
        await repo._seed_show(PODCAST_REGISTRY[PODCAST_SLUG_LANGTALKS])

        fields = fake.calls[0][1]["$set"]
        assert fields[Keys.FEED_URL] == PODCAST_REGISTRY[PODCAST_SLUG_LANGTALKS].feed_url
        # Hebrew-spoken despite English titles; see PODCAST_REGISTRY.
        assert fields[Keys.LANGUAGE] == PODCAST_LANGUAGE_HEBREW

    @pytest.mark.asyncio
    async def test_seeding_all_registry_shows_writes_one_row_each(self):
        repo, fake = _repo()
        await repo.seed_from_registry()

        assert len(fake.calls) == len(PODCAST_REGISTRY)
        slugs = {call[0][Keys.SLUG] for call in fake.calls}
        assert slugs == set(PODCAST_REGISTRY)


# ============================================================================
# PARTIAL UPDATES MUST NOT BLANK POPULATED FIELDS
# ============================================================================


class TestOptionalFieldsOmittedWhenNone:
    """A narrow update must not null out data another path populated."""

    @pytest.mark.asyncio
    async def test_none_fields_are_absent_from_set(self):
        repo, fake = _repo()
        await repo.upsert_podcast(slug="s", title="T", description="D")

        fields = fake.calls[0][1]["$set"]
        for key in (Keys.FEED_URL, Keys.LANGUAGE, Keys.SOURCE_URL, Keys.TOPICS, Keys.ADDED_BY):
            assert key not in fields

    @pytest.mark.asyncio
    async def test_supplied_fields_are_written(self):
        repo, fake = _repo()
        await repo.upsert_podcast(
            slug="s",
            title="T",
            description="D",
            feed_url="https://example.com/rss",
            language=PODCAST_LANGUAGE_HEBREW,
            source_url="https://open.spotify.com/show/abc",
            topics=["ai"],
            added_by="elad",
        )

        fields = fake.calls[0][1]["$set"]
        assert fields[Keys.FEED_URL] == "https://example.com/rss"
        assert fields[Keys.LANGUAGE] == PODCAST_LANGUAGE_HEBREW
        assert fields[Keys.SOURCE_URL] == "https://open.spotify.com/show/abc"
        assert fields[Keys.TOPICS] == ["ai"]
        assert fields[Keys.ADDED_BY] == "elad"

    @pytest.mark.asyncio
    async def test_empty_topics_list_is_written(self):
        """[] is a deliberate 'no topics', distinct from None (leave alone)."""
        repo, fake = _repo()
        await repo.upsert_podcast(slug="s", title="T", description="D", topics=[])

        assert fake.calls[0][1]["$set"][Keys.TOPICS] == []


# ============================================================================
# STATUS TRANSITIONS
# ============================================================================


class TestSetStatus:
    @pytest.mark.asyncio
    async def test_transition_writes_status(self):
        repo, fake = _repo(matched_count=1)
        assert await repo.set_status("s", PodcastStatus.APPROVED) is True

        assert fake.calls[0][1]["$set"][Keys.STATUS] == str(PodcastStatus.APPROVED)

    @pytest.mark.asyncio
    async def test_no_op_transition_returns_false(self):
        """A transition that changed nothing is reported, never swallowed.

        BaseRepository.update_one returns a bool by contract, so False covers
        both 'unknown slug' and 'already in that status'.
        """
        repo, _ = _repo(matched_count=0)
        assert await repo.set_status("nope", PodcastStatus.APPROVED) is False


# ============================================================================
# REGISTRY IS SEED DATA, NOT THE AUTHORITY
# ============================================================================


class TestRegistryIsSeedOnly:
    def test_registry_shows_all_carry_a_feed_url(self):
        """A seed row without a feed could never be polled for new episodes."""
        for show in PODCAST_REGISTRY.values():
            assert show.feed_url.startswith("http")

    def test_registry_shows_declare_a_language(self):
        for show in PODCAST_REGISTRY.values():
            assert show.language

    def test_ingest_endpoint_does_not_consult_the_registry(self):
        """Membership moved to the catalog; the API must not read the registry.

        Guards the regression that would silently reinstate 'a show must be in
        code to be ingestible' — the exact constraint this workstream removes.
        Parses the AST rather than grepping text, so a comment mentioning the
        registry does not fail the test while a real import or reference does.
        """
        import ast
        from pathlib import Path

        tree = ast.parse(Path("src/api/rag_conversation.py").read_text())
        referenced = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
        imported = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        }
        assert "PODCAST_REGISTRY" not in referenced | imported

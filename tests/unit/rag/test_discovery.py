"""
Topic-driven show discovery.

Discovery proposes; a human approves. The properties that matter:

  - Everything discovered is filed PENDING, so nothing is ever transcribed
    without approval. An unbounded discovery feed that ingested what it found
    would queue hundreds of transcriptions unattended.
  - A show already in the catalog is left alone, so a sweep cannot re-gate an
    approved show or resurrect one a human already rejected.
  - Topics and languages are data on the subscription row, never constants, and
    an empty language filter means worldwide.
"""

import pytest

from constants import DISCOVERY_MIN_CANDIDATE_SCORE, PodcastSourceOrigin, PodcastStatus
from custom_types.field_keys import PodcastCatalogKeys, TopicSubscriptionKeys
from rag.feeds import discovery
from rag.feeds.discovery import DiscoveredShow, file_candidates, slugify_show_title, sweep_topic
from rag.feeds.resolver import FeedCandidate


def _candidate(title="AI Podcast", feed="https://f/a.rss", score=0.9, language=None) -> FeedCandidate:
    return FeedCandidate(title=title, feed_url=feed, publisher="Pub", score=score, language=language)


def _subscription(topic="ai", queries=None, languages=None, limit=None) -> dict:
    row = {TopicSubscriptionKeys.TOPIC: topic}
    if queries is not None:
        row[TopicSubscriptionKeys.QUERIES] = queries
    if languages is not None:
        row[TopicSubscriptionKeys.LANGUAGES] = languages
    if limit is not None:
        row[TopicSubscriptionKeys.MAX_CANDIDATES_PER_SWEEP] = limit
    return row


class _FakeCatalog:
    def __init__(self, rows=None):
        self.rows = rows or {}
        self.upserts = []

    async def get_by_slug(self, slug):
        return self.rows.get(slug)

    async def upsert_podcast(self, **kwargs):
        self.upserts.append(kwargs)
        self.rows[kwargs["slug"]] = {PodcastCatalogKeys.SLUG: kwargs["slug"], PodcastCatalogKeys.STATUS: str(kwargs["status"])}


# ============================================================================
# SLUGS
# ============================================================================


class TestSlugifyShowTitle:
    @pytest.mark.parametrize(
        "title,expected",
        [
            ("The AI Podcast", "the-ai-podcast"),
            ("Lex Fridman Podcast #42", "lex-fridman-podcast-42"),
            ("A  B   C", "a-b-c"),
            ("--Trimmed--", "trimmed"),
        ],
    )
    def test_ascii_kebab_case(self, title, expected):
        assert slugify_show_title(title) == expected

    def test_non_ascii_title_reduces_to_ascii(self):
        """The slug is a path segment and an MCP filter value."""
        assert slugify_show_title("עושים תוכנה") == ""

    def test_slug_is_length_bounded(self):
        """A slug the MCP boundary would reject as over-long is useless."""
        assert len(slugify_show_title("word " * 100)) <= 64


# ============================================================================
# SWEEPS
# ============================================================================


class TestSweepTopic:
    def test_returns_candidates_above_the_noise_floor(self, monkeypatch):
        monkeypatch.setattr(discovery, "search_feed_by_name", lambda q, limit=10: [_candidate()])

        found = sweep_topic(_subscription())

        assert len(found) == 1
        assert found[0].topic == "ai"

    def test_drops_candidates_below_the_noise_floor(self, monkeypatch):
        weak = DISCOVERY_MIN_CANDIDATE_SCORE - 0.1
        monkeypatch.setattr(discovery, "search_feed_by_name", lambda q, limit=10: [_candidate(score=weak)])

        assert sweep_topic(_subscription()) == []

    def test_dedupes_the_same_show_across_queries(self, monkeypatch):
        """One show surfacing under several phrasings must be filed once."""
        monkeypatch.setattr(discovery, "search_feed_by_name", lambda q, limit=10: [_candidate(feed="https://f/same.rss", score=0.8 if q == "ai" else 0.95)])

        found = sweep_topic(_subscription(queries=["ai", "artificial intelligence"]))

        assert len(found) == 1
        assert found[0].score == 0.95  # keeps the better match

    def test_one_failing_query_does_not_lose_the_others(self, monkeypatch):
        def _search(query, limit=10):
            if query == "boom":
                raise RuntimeError("index down")
            return [_candidate()]

        monkeypatch.setattr(discovery, "search_feed_by_name", _search)

        assert len(sweep_topic(_subscription(queries=["boom", "ai"]))) == 1

    def test_respects_the_per_sweep_cap(self, monkeypatch):
        """One sweep must not flood the approval queue."""
        many = [_candidate(title=f"Show {n}", feed=f"https://f/{n}.rss", score=0.9) for n in range(20)]
        monkeypatch.setattr(discovery, "search_feed_by_name", lambda q, limit=10: many)

        assert len(sweep_topic(_subscription(limit=5))) == 5

    def test_uses_the_topic_as_the_query_when_none_given(self, monkeypatch):
        seen = []

        def _search(query, limit=10):
            seen.append(query)
            return []

        monkeypatch.setattr(discovery, "search_feed_by_name", _search)
        sweep_topic(_subscription(topic="robotics"))

        assert seen == ["robotics"]

    def test_untitled_candidate_is_skipped(self, monkeypatch):
        """No derivable slug means nothing to catalogue it under."""
        monkeypatch.setattr(discovery, "search_feed_by_name", lambda q, limit=10: [_candidate(title="עושים תוכנה")])

        assert sweep_topic(_subscription()) == []


class TestLanguageFilter:
    def test_empty_filter_means_worldwide(self, monkeypatch):
        monkeypatch.setattr(discovery, "search_feed_by_name", lambda q, limit=10: [_candidate(language="he"), _candidate(title="B", feed="https://f/b.rss", language="en")])

        assert len(sweep_topic(_subscription(languages=[]))) == 2

    def test_filter_keeps_only_requested_languages(self, monkeypatch):
        monkeypatch.setattr(
            discovery,
            "search_feed_by_name",
            lambda q, limit=10: [_candidate(title="Heb", feed="https://f/h.rss", language="he"), _candidate(title="Eng", feed="https://f/e.rss", language="en")],
        )

        found = sweep_topic(_subscription(languages=["he"]))

        assert [s.title for s in found] == ["Heb"]

    def test_unknown_language_is_not_a_mismatch(self, monkeypatch):
        """Dropping a good match for missing metadata would be worse."""
        monkeypatch.setattr(discovery, "search_feed_by_name", lambda q, limit=10: [_candidate(language=None)])
        monkeypatch.setattr(discovery, "_feed_language", lambda url: None)

        assert len(sweep_topic(_subscription(languages=["he"]))) == 1

    def test_falls_back_to_the_feed_for_language(self, monkeypatch):
        """The index supplies no language (its `country` says USA for a Hebrew
        show), so the feed's <language> is the real source."""
        monkeypatch.setattr(discovery, "search_feed_by_name", lambda q, limit=10: [_candidate(language=None)])
        monkeypatch.setattr(discovery, "_feed_language", lambda url: "en")

        assert sweep_topic(_subscription(languages=["he"])) == []

    def test_feed_is_not_fetched_when_no_filter_is_set(self, monkeypatch):
        """The fallback costs a fetch per candidate; skip it when unfiltered."""
        fetched = []
        monkeypatch.setattr(discovery, "search_feed_by_name", lambda q, limit=10: [_candidate(language=None)])
        monkeypatch.setattr(discovery, "_feed_language", lambda url: fetched.append(url))

        sweep_topic(_subscription())

        assert fetched == []


# ============================================================================
# FILING — the approval gate
# ============================================================================


class TestFileCandidates:
    @pytest.mark.asyncio
    async def test_files_everything_as_pending(self):
        """Nothing discovered may be ingestible without a human."""
        catalog = _FakeCatalog()
        show = DiscoveredShow(slug="ai-pod", title="AI Pod", feed_url="https://f/a.rss", publisher="P", score=0.9, topic="ai")

        assert await file_candidates(catalog, [show]) == 1
        assert catalog.upserts[0]["status"] is PodcastStatus.PENDING
        assert catalog.upserts[0]["origin"] is PodcastSourceOrigin.DISCOVERED

    @pytest.mark.asyncio
    async def test_records_the_topic_that_found_the_show(self):
        catalog = _FakeCatalog()
        show = DiscoveredShow(slug="ai-pod", title="AI Pod", feed_url="https://f/a.rss", publisher="P", score=0.9, topic="robotics")

        await file_candidates(catalog, [show])

        assert catalog.upserts[0]["topics"] == ["robotics"]

    @pytest.mark.asyncio
    async def test_already_catalogued_show_is_untouched(self):
        """A sweep must not re-gate an approved show or revive a rejected one."""
        catalog = _FakeCatalog({"ai-pod": {PodcastCatalogKeys.SLUG: "ai-pod", PodcastCatalogKeys.STATUS: str(PodcastStatus.ACTIVE)}})
        show = DiscoveredShow(slug="ai-pod", title="AI Pod", feed_url="https://f/a.rss", publisher="P", score=0.9, topic="ai")

        assert await file_candidates(catalog, [show]) == 0
        assert catalog.upserts == []
        assert catalog.rows["ai-pod"][PodcastCatalogKeys.STATUS] == str(PodcastStatus.ACTIVE)

    @pytest.mark.asyncio
    async def test_files_only_the_new_ones(self):
        catalog = _FakeCatalog({"old": {PodcastCatalogKeys.SLUG: "old", PodcastCatalogKeys.STATUS: str(PodcastStatus.PENDING)}})
        shows = [
            DiscoveredShow(slug="old", title="Old", feed_url="https://f/o.rss", publisher="P", score=0.9, topic="ai"),
            DiscoveredShow(slug="new", title="New", feed_url="https://f/n.rss", publisher="P", score=0.9, topic="ai"),
        ]

        assert await file_candidates(catalog, shows) == 1
        assert catalog.upserts[0]["slug"] == "new"

    @pytest.mark.asyncio
    async def test_nothing_to_file_is_not_an_error(self):
        assert await file_candidates(_FakeCatalog(), []) == 0

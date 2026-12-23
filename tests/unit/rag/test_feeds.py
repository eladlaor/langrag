"""
Feed layer: RSS parsing, episode sync idempotency, and show-URL resolution.

This layer is what lets the service fetch its own audio instead of depending on
a human running /extract-podcasts. The rules under test were earned by that
skill against real feeds, so they are asserted explicitly:

  - Anchor serves %-encoded play URLs whose real suffix is in the path, so the
    extension must come from the URL before the MIME type.
  - Hebrew titles must survive slugification (stripping non-ASCII would collapse
    them to an empty filename).
  - Idempotency keys on the "YYYY-MM-DD-<number>" prefix, so a lightly edited
    episode title does not re-download audio that is already ingested.

No network: feeds are parsed from bytes and downloads are monkeypatched.
"""

from datetime import UTC, datetime

import pytest

from constants import RESOLVER_MIN_CONFIDENCE
from rag.feeds import episode_sync
from rag.feeds.episode_sync import episode_filename, slugify_title, sync_episodes
from rag.feeds.resolver import FeedCandidate, ResolutionResult, extract_spotify_show_id, resolve_show_url
from rag.feeds.rss_client import FeedEpisode, FeedError, parse_feed


# ============================================================================
# HELPERS
# ============================================================================


def _feed(*items: str) -> bytes:
    return f"<?xml version='1.0'?><rss><channel>{''.join(items)}</channel></rss>".encode()


def _item(title: str, pub: str = "Sun, 15 Mar 2026 08:00:00 +0000", url: str | None = "https://cdn.example.com/a.mp3", mime: str = "audio/mpeg") -> str:
    enclosure = f'<enclosure url="{url}" type="{mime}"/>' if url else ""
    return f"<item><title>{title}</title><pubDate>{pub}</pubDate>{enclosure}</item>"


def _episode(title: str = "42 - Test", date: str = "2026-03-15", ext: str = ".mp3") -> FeedEpisode:
    return FeedEpisode(
        title=title,
        published_at=datetime.fromisoformat(date).replace(tzinfo=UTC),
        audio_url="https://cdn.example.com/a.mp3",
        audio_extension=ext,
    )


# ============================================================================
# RSS PARSING
# ============================================================================


class TestParseFeed:
    def test_returns_episodes_newest_first(self):
        episodes = parse_feed(
            _feed(
                _item("Old", pub="Sun, 01 Jan 2026 08:00:00 +0000"),
                _item("New", pub="Sun, 15 Mar 2026 08:00:00 +0000"),
            )
        )
        assert [e.title for e in episodes] == ["New", "Old"]

    def test_skips_items_without_enclosure(self):
        """Trailers and show notes carry no audio; they are not episodes."""
        episodes = parse_feed(_feed(_item("Trailer", url=None), _item("Real")))
        assert [e.title for e in episodes] == ["Real"]

    def test_skips_unparseable_pubdate_without_failing_feed(self):
        """One malformed item must not cost the show every other episode."""
        episodes = parse_feed(_feed(_item("Broken", pub="not-a-date"), _item("Good")))
        assert [e.title for e in episodes] == ["Good"]

    def test_raises_on_invalid_xml(self):
        with pytest.raises(FeedError, match="not valid XML"):
            parse_feed(b"<rss><unclosed>")

    def test_empty_feed_yields_no_episodes(self):
        assert parse_feed(_feed()) == []

    def test_extension_from_url_path_beats_mime(self):
        """Anchor's %-encoded play URL hides the real suffix in the path."""
        episodes = parse_feed(_feed(_item("E", url="https://anchor.fm/s/x/play/99%2Fep.m4a", mime="audio/mpeg")))
        assert episodes[0].audio_extension == ".m4a"

    def test_extension_falls_back_to_mime(self):
        episodes = parse_feed(_feed(_item("E", url="https://cdn.example.com/stream?id=7", mime="audio/mp4")))
        assert episodes[0].audio_extension == ".m4a"

    def test_unknown_mime_defaults_to_mp3(self):
        episodes = parse_feed(_feed(_item("E", url="https://cdn.example.com/stream", mime="application/octet-stream")))
        assert episodes[0].audio_extension == ".mp3"


class TestFeedLanguage:
    """The feed's <language> is the authority — the index supplies none.

    Verified against the live iTunes API: it returns only a `country`
    storefront, which reads "USA" even for a Hebrew-language show.
    """

    def test_reads_declared_language(self):
        from rag.feeds.rss_client import parse_feed_language

        xml = b"<?xml version='1.0'?><rss><channel><language>he</language></channel></rss>"
        assert parse_feed_language(xml) == "he"

    def test_strips_region_subtag(self):
        from rag.feeds.rss_client import parse_feed_language

        xml = b"<?xml version='1.0'?><rss><channel><language>en-US</language></channel></rss>"
        assert parse_feed_language(xml) == "en"

    def test_absent_language_is_none(self):
        """Unknown must stay unknown rather than become a wrong guess."""
        from rag.feeds.rss_client import parse_feed_language

        assert parse_feed_language(b"<?xml version='1.0'?><rss><channel/></rss>") is None

    def test_invalid_xml_is_none_not_fatal(self):
        from rag.feeds.rss_client import parse_feed_language

        assert parse_feed_language(b"<rss><unclosed>") is None


class TestSimilarityScoring:
    """Indexes decorate titles; plain edit distance refuses correct matches.

    Regression guard for a live-API finding: 'עושים תוכנה' scored 0.65 against
    the index's 'עושים תוכנה Osim Tochna' — the right show — and was refused.
    """

    def test_exact_title_scores_one(self):
        from rag.feeds.resolver import _similarity

        assert _similarity("Lex Fridman Podcast", "Lex Fridman Podcast") == 1.0

    def test_containment_clears_the_confidence_bar(self):
        from constants import RESOLVER_MIN_CONFIDENCE
        from rag.feeds.resolver import _similarity

        score = _similarity("עושים תוכנה", "עושים תוכנה Osim Tochna")
        assert score >= RESOLVER_MIN_CONFIDENCE

    def test_containment_is_case_insensitive(self):
        from constants import RESOLVER_MIN_CONFIDENCE
        from rag.feeds.resolver import _similarity

        assert _similarity("the ai podcast", "The AI Podcast Network") >= RESOLVER_MIN_CONFIDENCE

    def test_unrelated_titles_still_score_low(self):
        """The fix must not turn every query into a confident match."""
        from constants import RESOLVER_MIN_CONFIDENCE
        from rag.feeds.resolver import _similarity

        assert _similarity("Lex Fridman Podcast", "Cooking With Grandma") < RESOLVER_MIN_CONFIDENCE

    def test_short_query_in_long_unrelated_title_is_bounded(self):
        """Containment scales with coverage, so a stray substring is not 1.0."""
        from rag.feeds.resolver import _similarity

        assert _similarity("ai", "ai " + "unrelated words " * 20) < 0.85

    def test_empty_input_scores_zero(self):
        from rag.feeds.resolver import _similarity

        assert _similarity("", "Something") == 0.0


class TestEpisodeNumbering:
    def test_leading_number_is_the_episode_number(self):
        assert _episode("42 - Agents").episode_number == "42"

    def test_unnumbered_title_uses_marker(self):
        assert _episode("Agents in Production").episode_number == "xx"

    def test_number_is_stripped_from_title(self):
        assert _episode("42 - Agents").title_without_number == "Agents"


# ============================================================================
# FILENAMES (the convention PodcastSource depends on)
# ============================================================================


class TestEpisodeFilename:
    def test_starts_with_iso_date(self):
        """Ingestion fail-fasts without a YYYY-MM-DD prefix."""
        assert episode_filename(_episode(date="2026-03-15")).startswith("2026-03-15-")

    def test_full_convention(self):
        assert episode_filename(_episode("42 - Agents In Production")) == "2026-03-15-42-agents-in-production.mp3"

    def test_hebrew_title_survives(self):
        """Stripping non-ASCII would collapse a Hebrew title to nothing."""
        name = episode_filename(_episode("בינה מלאכותית"))
        assert "בינה" in name
        assert name.startswith("2026-03-15-xx-")

    def test_extension_is_preserved(self):
        assert episode_filename(_episode(ext=".m4a")).endswith(".m4a")

    @pytest.mark.parametrize(
        "title,expected",
        [
            ("Hello World", "hello-world"),
            ("A | B", "a-b"),
            ("A - B", "a-b"),
            ("Multiple   Spaces", "multiple-spaces"),
            ("Punctuation!@#$%", "punctuation"),
            ("  padded  ", "padded"),
        ],
    )
    def test_slugify(self, title, expected):
        assert slugify_title(title) == expected


# ============================================================================
# SYNC IDEMPOTENCY (the real regression risk)
# ============================================================================


class TestSyncEpisodes:
    @pytest.fixture(autouse=True)
    def _no_network(self, monkeypatch, tmp_path):
        """Redirect the show dir to tmp and stub the actual download."""
        self.downloads: list[str] = []

        def fake_download(audio_url, destination):
            self.downloads.append(destination.name)
            destination.write_bytes(b"audio")

        monkeypatch.setattr(episode_sync, "download_enclosure", fake_download)
        monkeypatch.setattr(episode_sync, "podcast_data_dir", lambda slug: tmp_path / slug / "podcasts")
        self.tmp_path = tmp_path

    def test_downloads_new_episodes(self):
        result = sync_episodes("show", [_episode("42 - A"), _episode("41 - B", date="2026-03-01")])

        assert len(result.downloaded) == 2
        assert result.has_new_episodes

    def test_second_sync_downloads_nothing(self):
        """The load-bearing property: re-running must not re-download."""
        episodes = [_episode("42 - A")]
        first = sync_episodes("show", episodes)
        second = sync_episodes("show", episodes)

        assert len(first.downloaded) == 1
        assert second.downloaded == []
        assert second.skipped == ["42 - A"]

    def test_edited_title_does_not_retrigger_download(self):
        """Identity is date+number, so a retitled episode is still the same one."""
        sync_episodes("show", [_episode("42 - Original Title")])
        second = sync_episodes("show", [_episode("42 - Edited Title")])

        assert second.downloaded == []

    def test_only_new_episode_is_fetched(self):
        sync_episodes("show", [_episode("41 - B", date="2026-03-01")])
        result = sync_episodes("show", [_episode("42 - A"), _episode("41 - B", date="2026-03-01")])

        assert len(result.downloaded) == 1
        assert result.downloaded[0].startswith("2026-03-15-42-")

    def test_limit_caps_downloads(self):
        """Onboarding a long back catalogue must be boundable — each episode costs a transcription."""
        episodes = [_episode(f"{n} - Ep", date=f"2026-03-{n:02d}") for n in range(1, 11)]
        result = sync_episodes("show", episodes, limit=3)

        assert len(result.downloaded) == 3

    def test_manifest_records_date_title_and_slug(self):
        import json

        sync_episodes("show", [_episode("42 - A")])
        manifest = json.loads((self.tmp_path / "show" / "podcasts" / "manifest.json").read_text())

        entry = manifest["2026-03-15-42-a.mp3"]
        assert entry["episode_date"] == "2026-03-15"
        assert entry["title"] == "42 - A"
        assert entry["podcast_slug"] == "show"

    def test_manifest_not_rewritten_when_nothing_new(self):
        """A no-op sync leaves the manifest (and its mtime) untouched."""
        sync_episodes("show", [_episode("42 - A")])
        manifest_path = self.tmp_path / "show" / "podcasts" / "manifest.json"
        before = manifest_path.stat().st_mtime_ns

        sync_episodes("show", [_episode("42 - A")])

        assert manifest_path.stat().st_mtime_ns == before

    def test_corrupt_manifest_fails_fast(self):
        """Starting from an empty manifest would re-ingest a whole back catalogue."""
        directory = self.tmp_path / "show" / "podcasts"
        directory.mkdir(parents=True)
        (directory / "manifest.json").write_text("{invalid")

        with pytest.raises(ValueError, match="unreadable"):
            sync_episodes("show", [_episode("42 - A")])

    def test_shows_are_isolated_by_slug(self):
        sync_episodes("show-a", [_episode("42 - A")])
        result = sync_episodes("show-b", [_episode("42 - A")])

        assert len(result.downloaded) == 1  # not skipped: different show


# ============================================================================
# URL RESOLUTION
# ============================================================================


class TestSpotifyUrlParsing:
    @pytest.mark.parametrize(
        "url",
        [
            "https://open.spotify.com/show/2Yqo7i3psncgNKznDJMvEB",
            "https://open.spotify.com/intl-he/show/2Yqo7i3psncgNKznDJMvEB",
            "https://open.spotify.com/show/2Yqo7i3psncgNKznDJMvEB?si=abc123",
            "spotify:show:2Yqo7i3psncgNKznDJMvEB",
        ],
    )
    def test_extracts_show_id(self, url):
        assert extract_spotify_show_id(url) == "2Yqo7i3psncgNKznDJMvEB"

    @pytest.mark.parametrize("url", ["https://example.com/podcast", "https://open.spotify.com/episode/abc", ""])
    def test_returns_none_for_non_show_urls(self, url):
        assert extract_spotify_show_id(url) is None


class TestResolveShowUrl:
    def test_rss_url_is_taken_at_face_value(self):
        result = resolve_show_url("https://feeds.example.com/show.rss")

        assert result.confident
        assert result.feed_url == "https://feeds.example.com/show.rss"

    def test_spotify_url_without_lookup_is_not_confident(self):
        """Rather than guess, say what is needed."""
        result = resolve_show_url("https://open.spotify.com/show/2Yqo7i3psncgNKznDJMvEB")

        assert not result.confident
        assert result.feed_url is None
        assert "RSS feed URL" in result.detail

    def test_spotify_url_resolves_via_injected_lookup(self, monkeypatch):
        from rag.feeds import resolver

        monkeypatch.setattr(
            resolver,
            "search_feed_by_name",
            lambda name, limit=10: [FeedCandidate(title=name, feed_url="https://feeds.example.com/lt.rss", publisher="P", score=1.0)],
        )

        result = resolve_show_url("https://open.spotify.com/show/abc123", spotify_show_name_lookup=lambda _id: "LangTalks")

        assert result.confident
        assert result.feed_url == "https://feeds.example.com/lt.rss"

    def test_weak_match_is_not_confident(self, monkeypatch):
        """A wrong feed silently ingests the WRONG SHOW — refuse instead."""
        from rag.feeds import resolver

        monkeypatch.setattr(
            resolver,
            "search_feed_by_name",
            lambda name, limit=10: [FeedCandidate(title="Something Else Entirely", feed_url="https://feeds.example.com/x.rss", publisher="P", score=0.2)],
        )

        result = resolve_show_url("https://open.spotify.com/show/abc123", spotify_show_name_lookup=lambda _id: "LangTalks")

        assert not result.confident
        assert result.feed_url is None
        assert str(RESOLVER_MIN_CONFIDENCE) in result.detail

    def test_no_index_match_is_not_confident(self, monkeypatch):
        from rag.feeds import resolver

        monkeypatch.setattr(resolver, "search_feed_by_name", lambda name, limit=10: [])

        result = resolve_show_url("https://open.spotify.com/show/abc123", spotify_show_name_lookup=lambda _id: "Unknown Show")

        assert not result.confident
        assert "No podcast index match" in result.detail


class TestResolutionResult:
    def test_feed_url_is_withheld_when_not_confident(self):
        """The guard against acting on a low-confidence match."""
        candidate = FeedCandidate(title="X", feed_url="https://x/rss", publisher=None, score=0.3)
        result = ResolutionResult(query="q", confident=False, best=candidate, candidates=[candidate])

        assert result.feed_url is None

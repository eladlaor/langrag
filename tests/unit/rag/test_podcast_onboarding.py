"""
Show onboarding endpoints: submit a URL, approve, read progress.

This is the "paste a show URL and make it chattable" flow. Two properties carry
the design:

  - A URL that cannot be resolved confidently must NOT be catalogued. Acting on
    a weak match silently ingests someone else's podcast, which is far worse
    than asking the user for the feed URL.
  - A submitted show lands PENDING and is not transcribed until approved. That
    gate is what bounds the cost of automated discovery.

Handlers are called directly (bypassing the API-key route dependency) with the
catalog, queue, and resolver stubbed, so no Docker or network is needed.
"""

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from constants import HTTP_STATUS_BAD_REQUEST, HTTP_STATUS_NOT_FOUND, PodcastJobStatus, PodcastStatus
from custom_types.api_schemas import RAGPodcastOnboardRequest
from custom_types.field_keys import PodcastCatalogKeys as Keys
from rag.feeds.resolver import FeedCandidate, ResolutionResult


def _request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "query_string": b"", "client": ("127.0.0.1", 0)})


class _FakeCatalog:
    """In-memory catalog honouring the $setOnInsert status rule."""

    rows: dict[str, dict] = {}

    def __init__(self, _db=None):
        pass

    async def upsert_podcast(self, slug, title, description, active=True, feed_url=None, language=None, source_url=None, topics=None, status=None, origin=None, added_by=None):
        row = _FakeCatalog.rows.setdefault(slug, {Keys.SLUG: slug, Keys.STATUS: str(status or PodcastStatus.PENDING)})
        row.update({Keys.TITLE: title, Keys.FEED_URL: feed_url, Keys.LANGUAGE: language, Keys.TOPICS: topics or []})

    async def get_by_slug(self, slug):
        return _FakeCatalog.rows.get(slug)

    async def set_status(self, slug, status):
        if slug not in _FakeCatalog.rows:
            return False
        _FakeCatalog.rows[slug][Keys.STATUS] = str(status)
        return True

    async def list_active(self):
        return list(_FakeCatalog.rows.values())


class _FakeJobs:
    counts: dict[str, int] = {}

    def __init__(self, _db=None):
        pass

    async def status_counts(self, slug):
        return dict(_FakeJobs.counts)


@pytest.fixture(autouse=True)
def _stubs(monkeypatch):
    from api import rag_conversation
    from rag.auth.rate_limit import limiter

    monkeypatch.setattr(limiter, "enabled", False, raising=False)
    _FakeCatalog.rows = {}
    _FakeJobs.counts = {}

    async def _db():
        return None

    monkeypatch.setattr(rag_conversation, "get_database", _db)
    monkeypatch.setattr(rag_conversation, "PodcastsRepository", _FakeCatalog)
    monkeypatch.setattr(rag_conversation, "PodcastJobsRepository", _FakeJobs)

    async def _enqueue(slug):
        return 3

    monkeypatch.setattr("background_jobs.podcast_worker.enqueue_show_episodes", _enqueue)


def _resolve_to(monkeypatch, *, confident: bool, feed="https://feeds.example.com/x.rss", title="LangTalks", score=0.98):
    from api import rag_conversation

    candidate = FeedCandidate(title=title, feed_url=feed, publisher="P", score=score)
    monkeypatch.setattr(
        rag_conversation,
        "resolve_show_url",
        lambda url: ResolutionResult(query=url, confident=confident, best=candidate, candidates=[candidate], detail="resolved" if confident else "below threshold"),
    )


pytestmark = pytest.mark.asyncio


# ============================================================================
# ONBOARDING
# ============================================================================


class TestOnboard:
    async def test_confident_resolution_catalogues_as_pending(self, monkeypatch):
        from api.rag_conversation import onboard_podcast

        _resolve_to(monkeypatch, confident=True)
        result = await onboard_podcast(_request(), RAGPodcastOnboardRequest(url="https://open.spotify.com/show/abc"))

        assert result.confident
        assert result.slug == "langtalks"
        assert result.status == str(PodcastStatus.PENDING)
        assert result.feed_url == "https://feeds.example.com/x.rss"

    async def test_weak_resolution_does_not_catalogue(self, monkeypatch):
        """The guard against silently ingesting the wrong show."""
        from api.rag_conversation import onboard_podcast

        _resolve_to(monkeypatch, confident=False, score=0.2)
        result = await onboard_podcast(_request(), RAGPodcastOnboardRequest(url="https://open.spotify.com/show/abc"))

        assert not result.confident
        assert result.slug is None
        assert _FakeCatalog.rows == {}
        assert result.candidates  # caller can pick, or resubmit with feed_url

    async def test_direct_feed_url_skips_resolution(self):
        from api.rag_conversation import onboard_podcast

        result = await onboard_podcast(_request(), RAGPodcastOnboardRequest(feed_url="https://feeds.example.com/y.rss", title="My Show"))

        assert result.confident
        assert result.slug == "my-show"

    async def test_requires_url_or_feed_url(self):
        from api.rag_conversation import onboard_podcast

        with pytest.raises(HTTPException) as exc:
            await onboard_podcast(_request(), RAGPodcastOnboardRequest())
        assert exc.value.status_code == HTTP_STATUS_BAD_REQUEST

    async def test_auto_approve_skips_the_gate(self, monkeypatch):
        from api.rag_conversation import onboard_podcast

        _resolve_to(monkeypatch, confident=True)
        result = await onboard_podcast(_request(), RAGPodcastOnboardRequest(url="https://open.spotify.com/show/abc", auto_approve=True))

        assert result.status == str(PodcastStatus.APPROVED)

    async def test_hebrew_title_yields_ascii_slug(self):
        """The slug is a path segment and an MCP filter value, so ASCII-only."""
        from api.rag_conversation import onboard_podcast

        result = await onboard_podcast(_request(), RAGPodcastOnboardRequest(feed_url="https://feeds.example.com/h.rss", title="עושים תוכנה", slug="osim-tochna"))

        assert result.slug == "osim-tochna"

    async def test_undecodable_title_requires_explicit_slug(self):
        """Rather than mint an empty slug, say what is needed."""
        from api.rag_conversation import onboard_podcast

        with pytest.raises(HTTPException) as exc:
            await onboard_podcast(_request(), RAGPodcastOnboardRequest(feed_url="https://feeds.example.com/h.rss", title="עושים תוכנה"))
        assert exc.value.status_code == HTTP_STATUS_BAD_REQUEST
        assert "slug" in str(exc.value.detail)

    async def test_topics_are_stored(self):
        from api.rag_conversation import onboard_podcast

        await onboard_podcast(_request(), RAGPodcastOnboardRequest(feed_url="https://f/x.rss", title="Show", topics=["ai", "ml"]))

        assert _FakeCatalog.rows["show"][Keys.TOPICS] == ["ai", "ml"]

    async def test_resubmitting_does_not_reset_an_approved_show(self, monkeypatch):
        """Status is $setOnInsert; the response must reflect the real row."""
        from api.rag_conversation import onboard_podcast

        _resolve_to(monkeypatch, confident=True)
        await onboard_podcast(_request(), RAGPodcastOnboardRequest(url="https://x/show/abc", auto_approve=True))
        result = await onboard_podcast(_request(), RAGPodcastOnboardRequest(url="https://x/show/abc"))

        assert result.status == str(PodcastStatus.APPROVED)


# ============================================================================
# APPROVAL
# ============================================================================


class TestApprove:
    async def test_approval_clears_the_show_and_queues_episodes(self):
        from api.rag_conversation import approve_podcast

        _FakeCatalog.rows["show"] = {Keys.SLUG: "show", Keys.STATUS: str(PodcastStatus.PENDING)}
        result = await approve_podcast(_request(), "show")

        assert result["status"] == str(PodcastStatus.APPROVED)
        assert result["episodes_queued"] == 3
        assert _FakeCatalog.rows["show"][Keys.STATUS] == str(PodcastStatus.APPROVED)

    async def test_unknown_slug_is_404(self):
        from api.rag_conversation import approve_podcast

        with pytest.raises(HTTPException) as exc:
            await approve_podcast(_request(), "nope")
        assert exc.value.status_code == HTTP_STATUS_NOT_FOUND


# ============================================================================
# PROGRESS
# ============================================================================


class TestStatus:
    async def test_reports_show_and_job_progress(self):
        from api.rag_conversation import podcast_status

        _FakeCatalog.rows["show"] = {
            Keys.SLUG: "show",
            Keys.STATUS: str(PodcastStatus.INGESTING),
            Keys.TITLE: "Show",
            Keys.LANGUAGE: "he",
            Keys.TOPICS: ["ai"],
            Keys.FEED_URL: "https://f/x.rss",
        }
        _FakeJobs.counts = {str(PodcastJobStatus.COMPLETED): 4, str(PodcastJobStatus.QUEUED): 2}

        result = await podcast_status(_request(), "show")

        assert result.status == str(PodcastStatus.INGESTING)
        assert result.episode_jobs[str(PodcastJobStatus.COMPLETED)] == 4
        assert result.topics == ["ai"]

    async def test_unknown_slug_is_404(self):
        from api.rag_conversation import podcast_status

        with pytest.raises(HTTPException) as exc:
            await podcast_status(_request(), "nope")
        assert exc.value.status_code == HTTP_STATUS_NOT_FOUND

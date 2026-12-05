"""
Feed poller: which shows get polled, and what a poll does.

The load-bearing property is the approval gate. Polling downloads audio, and
every downloaded episode implies a transcription, so a show that has not been
approved must never acquire a polling job — no matter how it reaches the
poller (startup reconcile, or a live change-stream event).

No scheduler is started and no network is touched: jobs are registered against a
fake scheduler and the sync/fetch calls are monkeypatched.
"""

from datetime import UTC, datetime

import pytest

from constants import FEED_POLLER_JOB_ID_PREFIX, PodcastStatus
from custom_types.field_keys import PodcastCatalogKeys as Keys
from scheduler import feed_poller
from scheduler.feed_poller import _apply_change, _is_pollable, _register_show_job, poll_show


# ============================================================================
# FAKES
# ============================================================================


class _FakeJob:
    def __init__(self, job_id, args):
        self.id = job_id
        self.args = args


class _FakeScheduler:
    """Records add/remove so the resulting job set can be asserted."""

    def __init__(self):
        self.jobs: dict[str, _FakeJob] = {}

    def add_job(self, func, trigger=None, id=None, args=None, **kwargs):
        self.jobs[id] = _FakeJob(id, args)

    def get_job(self, job_id):
        return self.jobs.get(job_id)

    def remove_job(self, job_id):
        self.jobs.pop(job_id, None)


def _show(slug="show", status=PodcastStatus.ACTIVE, feed_url="https://feeds.example.com/x.rss", active=True) -> dict:
    row = {Keys.SLUG: slug, Keys.STATUS: str(status), Keys.ACTIVE: active}
    if feed_url is not None:
        row[Keys.FEED_URL] = feed_url
    return row


def _job_id(slug: str) -> str:
    return f"{FEED_POLLER_JOB_ID_PREFIX}{slug}"


# ============================================================================
# THE APPROVAL GATE
# ============================================================================


class TestPollability:
    @pytest.mark.parametrize("status", [PodcastStatus.APPROVED, PodcastStatus.INGESTING, PodcastStatus.ACTIVE])
    def test_approved_shows_are_pollable(self, status):
        assert _is_pollable(_show(status=status))

    @pytest.mark.parametrize("status", [PodcastStatus.PENDING, PodcastStatus.FAILED])
    def test_unapproved_shows_are_not_pollable(self, status):
        """Polling downloads audio, so it must sit behind the approval gate."""
        assert not _is_pollable(_show(status=status))

    def test_show_without_feed_is_not_pollable(self):
        """Catalogued but unfetchable — polling would just log failures."""
        assert not _is_pollable(_show(feed_url=None))

    def test_inactive_show_is_not_pollable(self):
        assert not _is_pollable(_show(active=False))


# ============================================================================
# JOB REGISTRATION
# ============================================================================


class TestRegisterShowJob:
    def test_registers_job_for_approved_show(self):
        scheduler = _FakeScheduler()
        _register_show_job(scheduler, _show("langtalks"))

        job = scheduler.get_job(_job_id("langtalks"))
        assert job is not None
        assert job.args == ["langtalks", "https://feeds.example.com/x.rss"]

    @pytest.mark.parametrize("status", [PodcastStatus.PENDING, PodcastStatus.FAILED])
    def test_no_job_for_unapproved_show(self, status):
        scheduler = _FakeScheduler()
        _register_show_job(scheduler, _show("new-show", status=status))

        assert scheduler.jobs == {}

    def test_row_without_slug_is_ignored(self):
        scheduler = _FakeScheduler()
        _register_show_job(scheduler, {Keys.FEED_URL: "https://x/rss", Keys.STATUS: str(PodcastStatus.ACTIVE)})

        assert scheduler.jobs == {}

    def test_demotion_removes_an_existing_job(self):
        """A show pulled back from approved must stop being polled."""
        scheduler = _FakeScheduler()
        _register_show_job(scheduler, _show("s", status=PodcastStatus.ACTIVE))
        assert scheduler.get_job(_job_id("s")) is not None

        _register_show_job(scheduler, _show("s", status=PodcastStatus.FAILED))
        assert scheduler.get_job(_job_id("s")) is None

    def test_jobs_are_namespaced_per_show(self):
        scheduler = _FakeScheduler()
        _register_show_job(scheduler, _show("a"))
        _register_show_job(scheduler, _show("b"))

        assert set(scheduler.jobs) == {_job_id("a"), _job_id("b")}


# ============================================================================
# CHANGE-STREAM EVENTS
# ============================================================================


class TestApplyChange:
    @pytest.mark.asyncio
    async def test_approval_event_starts_polling_without_restart(self):
        """The point of the change stream: approve a show, it starts polling."""
        scheduler = _FakeScheduler()
        await _apply_change(scheduler, {"operationType": "update", "fullDocument": _show("new-show", status=PodcastStatus.APPROVED)})

        assert scheduler.get_job(_job_id("new-show")) is not None

    @pytest.mark.asyncio
    async def test_insert_of_pending_show_does_not_poll(self):
        """Discovery writes PENDING rows; none of them may start downloading."""
        scheduler = _FakeScheduler()
        await _apply_change(scheduler, {"operationType": "insert", "fullDocument": _show("discovered", status=PodcastStatus.PENDING)})

        assert scheduler.jobs == {}

    @pytest.mark.asyncio
    async def test_change_without_full_document_is_skipped(self):
        scheduler = _FakeScheduler()
        await _apply_change(scheduler, {"operationType": "update"})

        assert scheduler.jobs == {}


# ============================================================================
# POLLING A SHOW
# ============================================================================


class TestPollShow:
    @pytest.mark.asyncio
    async def test_downloads_new_episodes(self, monkeypatch):
        from rag.feeds.rss_client import FeedEpisode

        episode = FeedEpisode(title="42 - A", published_at=datetime(2026, 3, 15, tzinfo=UTC), audio_url="https://cdn/a.mp3", audio_extension=".mp3")

        monkeypatch.setattr("rag.feeds.rss_client.fetch_feed", lambda url: [episode])
        monkeypatch.setattr(
            "rag.feeds.episode_sync.sync_episodes",
            lambda slug, eps, limit=None: type("R", (), {"downloaded": ["f.mp3"], "has_new_episodes": True})(),
        )

        async def _noop(slug, published_at):
            return None

        monkeypatch.setattr(feed_poller, "_record_newest_episode", _noop)

        assert await poll_show("show", "https://feeds/x.rss") == 1

    @pytest.mark.asyncio
    async def test_empty_feed_is_not_an_error(self, monkeypatch):
        monkeypatch.setattr("rag.feeds.rss_client.fetch_feed", lambda url: [])

        assert await poll_show("show", "https://feeds/x.rss") == 0

    @pytest.mark.asyncio
    async def test_unreachable_feed_does_not_raise(self, monkeypatch):
        """One broken feed must not take the poller down for every other show."""

        def _boom(url):
            raise RuntimeError("connection refused")

        monkeypatch.setattr("rag.feeds.rss_client.fetch_feed", _boom)

        assert await poll_show("show", "https://feeds/x.rss") == 0

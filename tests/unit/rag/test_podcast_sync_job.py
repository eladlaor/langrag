"""Weekly podcast sync job (Cloud Run Job `langrag-podcast-sync`).

The job has no persistent disk, so every "have we seen this episode?" decision
must come from the database. These tests pin the four behaviours that matter:
which feed episodes are considered, publisher transcript vs Whisper fallback,
the per-run cost cap, and that a re-run adds nothing.
"""

import asyncio
import json
import logging
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from constants import PODCAST_SYNC_SUMMARY_EVENT, WHISPER_PRICE_USD_PER_MINUTE, WHISPER_TRANSCODE_BITRATE_BPS
from rag.feeds import sync_job
from rag.feeds.episode_sync import episode_filename
from rag.feeds.rss_client import FeedEpisode
from rag.feeds.sync_job import (
    CostCapExceededError,
    CostMeter,
    PodcastSyncError,
    PodcastSyncJob,
    TranscriptAcquirer,
    TranscriptOrigin,
    select_candidates,
)
from rag.ops.json_logging import CloudLoggingJsonFormatter
from rag.ops.storage_guard import StorageLimitError
from rag.sources.podcast_source import PodcastSource
from rag.transcription.interface import TranscriptionResult, TranscriptionSegment
from rag.transcription.local_transcripts import SEGMENTS_FILENAME

SLUG = "mongodb-podcast"
SRT_URL = "https://example.test/ep.srt"


def _episode(day: date, title: str, transcript_url: str | None = SRT_URL) -> FeedEpisode:
    return FeedEpisode(
        title=title,
        published_at=datetime(day.year, day.month, day.day, 0, 30, tzinfo=UTC),
        audio_url=f"https://example.test/{title}.mp3",
        audio_extension=".mp3",
        transcript_url=transcript_url,
    )


OLD = _episode(date(2026, 11, 20), "Old Episode")
NEWEST_INGESTED = _episode(date(2026, 12, 2), "Newest Ingested")
NEW = _episode(date(2026, 12, 9), "Brand New")
NEW_NO_TRANSCRIPT = _episode(date(2026, 12, 9), "No Transcript Here", transcript_url=None)


# ============================================================================
# Fakes
# ============================================================================


class FakeChunksRepo:
    """Answers the job's two DB questions from an in-memory set of audio files."""

    def __init__(self, newest: datetime | None, ingested_files: set[str]) -> None:
        self.newest = newest
        self.ingested_files = set(ingested_files)
        self.latest_queries: list[dict] = []

    async def latest_source_date(self, query: dict) -> datetime | None:
        self.latest_queries.append(query)
        return self.newest

    async def exists(self, query: dict) -> bool:
        return query["metadata.audio_file"] in self.ingested_files


class FakePipeline:
    """Records ingest calls and 'stores' a fixed number of chunks per episode."""

    def __init__(self, repo: FakeChunksRepo, chunks_per_episode: int = 7) -> None:
        self.repo = repo
        self.chunks_per_episode = chunks_per_episode
        self.calls: list[tuple[str, dict]] = []

    async def ingest(self, source, source_id: str, force_refresh: bool = False, **kwargs) -> dict:
        self.calls.append((source_id, kwargs))
        self.repo.ingested_files.add(source_id)
        return {"source_id": source_id, "skipped": False, "chunks_stored": self.chunks_per_episode}


class FakeAcquirer:
    def __init__(self) -> None:
        self.acquired: list[str] = []
        self.discarded: list[str] = []

    def discard_audio(self, audio_filename: str) -> None:
        self.discarded.append(audio_filename)

    async def acquire(self, episode: FeedEpisode, audio_filename: str):
        self.acquired.append(audio_filename)
        return sync_job.AcquiredTranscript(origin=TranscriptOrigin.PUBLISHER, text_chars=4000, whisper_seconds=0.0)


class FakeWhisper:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def transcribe(self, audio_path: str) -> TranscriptionResult:
        self.calls.append(audio_path)
        segments = [TranscriptionSegment(text="hello there", start=0.0, end=2.5), TranscriptionSegment(text="general kenobi", start=2.5, end=5.0)]
        return TranscriptionResult(text="hello there general kenobi", segments=segments, duration_seconds=5.0, language="english")


@pytest.fixture
def in_tmp_cwd(tmp_path, monkeypatch) -> Path:
    """The job works relative to its cwd (data/<slug>/podcasts/...), like the Mac pipeline."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _source() -> PodcastSource:
    return PodcastSource(SLUG, transcription_provider=FakeWhisper(), audio_required=False)


def _job(repo, pipeline, acquirer, episodes, cap: float = 2.0, max_age_days: int | None = None, dry_run: bool = False, backfill: bool = False, storage_guard=None) -> PodcastSyncJob:
    async def fetch(_feed_url: str) -> list[FeedEpisode]:
        return episodes

    return PodcastSyncJob(
        SLUG,
        feed_url="https://example.test/feed.rss",
        chunks_repo=repo,
        pipeline=pipeline,
        source=_source(),
        acquirer=acquirer,
        meter=CostMeter(cap_usd=cap),
        fetch_episodes=fetch,
        max_age_days=max_age_days,
        backfill=backfill,
        storage_guard=storage_guard,
        now=lambda: datetime(2026, 12, 9, 6, 0, tzinfo=UTC),
        dry_run=dry_run,
    )


# ============================================================================
# Selection of new episodes
# ============================================================================


NOW = datetime(2026, 12, 9, 6, 0, tzinfo=UTC)


class TestSelectCandidates:
    def test_only_episodes_on_or_after_the_newest_ingested_date_oldest_first(self):
        feed = [NEW, NEWEST_INGESTED, OLD]  # feeds are newest first
        assert select_candidates(feed, date(2026, 12, 2), now=NOW, max_age_days=None) == [NEWEST_INGESTED, NEW]

    def test_nothing_newer_leaves_only_the_newest_ingested_day(self):
        assert select_candidates([NEWEST_INGESTED, OLD], date(2026, 12, 2), now=NOW, max_age_days=None) == [NEWEST_INGESTED]

    def test_no_back_catalogue(self):
        assert select_candidates([OLD], date(2026, 12, 2), now=NOW, max_age_days=None) == []


class TestRetentionWindow:
    """Per-show retention: never ingest an episode older than the show's window.

    The cutoff is a calendar day, now minus the window, shared with the prune
    step: an episode published on the cutoff day is kept, the day before is not.
    """

    def _at(self, moment: datetime, title: str, transcript_url: str | None = SRT_URL) -> FeedEpisode:
        return FeedEpisode(title=title, published_at=moment, audio_url=f"https://example.test/{title}.mp3", audio_extension=".mp3", transcript_url=transcript_url)

    def test_boundary_cutoff_day_is_kept_the_day_before_is_not(self):
        cutoff_day = (NOW - timedelta(days=90)).replace(hour=0, minute=0)
        on_cutoff_day = self._at(cutoff_day, "On Cutoff Day")
        day_before = self._at(cutoff_day - timedelta(seconds=1), "Day Before")
        selected = select_candidates([on_cutoff_day, day_before], date(2026, 1, 1), now=NOW, max_age_days=90)
        assert selected == [on_cutoff_day]

    def test_window_wins_even_when_the_episode_is_newer_than_the_newest_stored(self):
        stale_but_new = self._at(NOW - timedelta(days=120), "Stale But New")
        assert select_candidates([stale_but_new], date(2026, 6, 1), now=NOW, max_age_days=90) == []

    def test_show_without_a_window_keeps_everything(self):
        old_episode = self._at(NOW - timedelta(days=4000), "Evergreen")
        assert select_candidates([old_episode], date(2015, 1, 1), now=NOW, max_age_days=None) == [old_episode]

    async def test_job_skips_an_out_of_window_episode_newer_than_the_newest_stored(self, in_tmp_cwd):
        repo = FakeChunksRepo(datetime(2026, 6, 1), set())
        pipeline, acquirer = FakePipeline(repo), FakeAcquirer()
        stale = self._at(NOW - timedelta(days=100), "Stale")
        fresh = self._at(NOW - timedelta(days=10), "Fresh")
        summary = await _job(repo, pipeline, acquirer, [fresh, stale], max_age_days=90).run()
        assert acquirer.acquired == [episode_filename(fresh)]
        assert (summary.episodes_checked, summary.episodes_added) == (1, 1)


class TestBackfill:
    """--backfill: every in-window feed episode with a publisher transcript that is not stored."""

    def _feed(self) -> list[FeedEpisode]:
        return [
            _episode(date(2026, 12, 9), "New With Transcript"),
            _episode(date(2026, 12, 2), "Stored"),
            _episode(date(2022, 5, 10), "Old With Transcript"),
            _episode(date(2021, 3, 1), "Old Without Transcript", transcript_url=None),
        ]

    async def test_ingests_old_and_new_transcript_episodes_and_skips_no_transcript_ones(self, in_tmp_cwd):
        feed = self._feed()
        repo = FakeChunksRepo(datetime(2026, 12, 2), {episode_filename(feed[1])})
        pipeline, acquirer = FakePipeline(repo), FakeAcquirer()
        guard_calls: list[int] = []

        async def guard(new_episodes: int) -> None:
            guard_calls.append(new_episodes)

        summary = await _job(repo, pipeline, acquirer, feed, backfill=True, storage_guard=guard).run()

        assert acquirer.acquired == [episode_filename(feed[2]), episode_filename(feed[0])]  # oldest first
        assert guard_calls == [2]
        assert (summary.episodes_checked, summary.episodes_added, summary.episodes_skipped_no_transcript) == (3, 2, 1)
        assert summary.backfill is True

    async def test_backfill_respects_the_retention_window(self, in_tmp_cwd):
        feed = self._feed()
        repo = FakeChunksRepo(datetime(2026, 12, 2), {episode_filename(feed[1])})
        acquirer = FakeAcquirer()

        async def guard(new_episodes: int) -> None:
            return None

        await _job(repo, FakePipeline(repo), acquirer, feed, backfill=True, storage_guard=guard, max_age_days=90).run()
        assert acquirer.acquired == [episode_filename(feed[0])]

    async def test_storage_guard_stops_the_backfill_before_anything_is_ingested(self, in_tmp_cwd):
        feed = self._feed()
        repo = FakeChunksRepo(datetime(2026, 12, 2), set())
        pipeline, acquirer = FakePipeline(repo), FakeAcquirer()

        async def guard(new_episodes: int) -> None:
            raise StorageLimitError("would exceed 70%")

        with pytest.raises(StorageLimitError):
            await _job(repo, pipeline, acquirer, feed, backfill=True, storage_guard=guard).run()
        assert pipeline.calls == [] and acquirer.acquired == []

    async def test_backfill_rerun_adds_nothing(self, in_tmp_cwd):
        feed = self._feed()
        repo = FakeChunksRepo(datetime(2026, 12, 2), {episode_filename(e) for e in feed if e.transcript_url})
        pipeline = FakePipeline(repo)

        async def guard(new_episodes: int) -> None:
            assert new_episodes == 0

        summary = await _job(repo, pipeline, FakeAcquirer(), feed, backfill=True, storage_guard=guard).run()
        assert summary.episodes_added == 0 and pipeline.calls == []

    async def test_backfill_needs_a_storage_guard(self, in_tmp_cwd):
        repo = FakeChunksRepo(datetime(2026, 12, 2), set())
        with pytest.raises(PodcastSyncError, match="storage guard"):
            await _job(repo, FakePipeline(repo), FakeAcquirer(), self._feed(), backfill=True).run()


# ============================================================================
# Job orchestration: selection, idempotency, summary
# ============================================================================


class TestPodcastSyncJob:
    async def test_adds_only_the_episode_missing_from_the_db(self, in_tmp_cwd):
        repo = FakeChunksRepo(datetime(2026, 12, 2), {episode_filename(NEWEST_INGESTED)})
        pipeline, acquirer = FakePipeline(repo), FakeAcquirer()

        summary = await _job(repo, pipeline, acquirer, [NEW, NEWEST_INGESTED, OLD]).run()

        assert acquirer.acquired == [episode_filename(NEW)]
        assert [call[0] for call in pipeline.calls] == [episode_filename(NEW)]
        assert pipeline.calls[0][1] == {"title": NEW.title, "episode_date": "2026-12-09", "podcast_slug": SLUG}
        assert (summary.episodes_checked, summary.episodes_added, summary.chunks_added) == (2, 1, 7)
        assert summary.newest_ingested_date == date(2026, 12, 2)
        assert repo.latest_queries == [{"content_source": "podcast", "podcast_slug": SLUG}]

    async def test_rerun_adds_nothing(self, in_tmp_cwd):
        repo = FakeChunksRepo(datetime(2026, 12, 2), {episode_filename(NEWEST_INGESTED)})
        pipeline, acquirer = FakePipeline(repo), FakeAcquirer()
        feed = [NEW, NEWEST_INGESTED, OLD]

        await _job(repo, pipeline, acquirer, feed).run()
        repo.newest = datetime(2026, 12, 9)
        second = await _job(repo, pipeline, acquirer, feed).run()

        assert (second.episodes_checked, second.episodes_added, second.chunks_added) == (1, 0, 0)
        assert second.cost_usd == 0.0
        assert len(pipeline.calls) == 1 and len(acquirer.acquired) == 1

    async def test_show_with_no_chunks_fails_instead_of_backfilling(self, in_tmp_cwd):
        repo = FakeChunksRepo(None, set())
        with pytest.raises(PodcastSyncError, match="no ingested episodes"):
            await _job(repo, FakePipeline(repo), FakeAcquirer(), [NEW, OLD]).run()

    async def test_zero_chunks_from_a_new_episode_fails_loudly(self, in_tmp_cwd):
        repo = FakeChunksRepo(datetime(2026, 12, 2), {episode_filename(NEWEST_INGESTED)})
        pipeline = FakePipeline(repo, chunks_per_episode=0)
        with pytest.raises(PodcastSyncError, match="stored no chunks"):
            await _job(repo, pipeline, FakeAcquirer(), [NEW, NEWEST_INGESTED]).run()

    async def test_embedding_cost_counts_against_the_cap(self, in_tmp_cwd):
        repo = FakeChunksRepo(datetime(2026, 12, 2), {episode_filename(NEWEST_INGESTED)})
        with pytest.raises(CostCapExceededError):
            await _job(repo, FakePipeline(repo), FakeAcquirer(), [NEW, NEWEST_INGESTED], cap=1e-9).run()


# ============================================================================
# Transcript acquisition: publisher transcript vs Whisper fallback, and the cap
# ============================================================================


class TestTranscriptAcquirer:
    def _acquirer(self, tmp_path: Path, meter: CostMeter, transcoded_bytes: int = 40_000):
        self.fetched: list[str] = []
        self.downloads: list[str] = []
        self.whisper = FakeWhisper()

        def fetch_transcript(url: str, episode_dir: Path) -> Path:
            self.fetched.append(url)
            episode_dir.mkdir(parents=True, exist_ok=True)
            path = episode_dir / SEGMENTS_FILENAME
            path.write_text(json.dumps([{"start": 0.0, "end": 1.0, "text": "abcdefghij"}]))
            return path

        def download(url: str, destination: Path) -> None:
            self.downloads.append(url)
            destination.write_bytes(b"original-audio")

        def transcode(source: Path, destination: Path) -> None:
            destination.write_bytes(b"\0" * transcoded_bytes)

        return TranscriptAcquirer(
            transcripts_dir=tmp_path / "transcripts",
            audio_dir=tmp_path / "audio",
            whisper=self.whisper,
            meter=meter,
            fetch_transcript=fetch_transcript,
            download=download,
            transcode=transcode,
        )

    async def test_publisher_transcript_is_used_without_audio_or_asr(self, tmp_path):
        meter = CostMeter(cap_usd=2.0)
        acquired = await self._acquirer(tmp_path, meter).acquire(NEW, "ep.mp3")

        assert acquired.origin == TranscriptOrigin.PUBLISHER
        assert acquired.text_chars == 10
        assert self.fetched == [SRT_URL]
        assert self.downloads == [] and self.whisper.calls == []
        assert meter.spent_usd == 0.0

    async def test_missing_transcript_falls_back_to_whisper_and_writes_segments(self, tmp_path):
        meter = CostMeter(cap_usd=2.0)
        transcoded_bytes = 240_000  # 60 s at the transcode bitrate
        acquired = await self._acquirer(tmp_path, meter, transcoded_bytes).acquire(NEW_NO_TRANSCRIPT, "ep.mp3")

        assert acquired.origin == TranscriptOrigin.WHISPER
        assert self.fetched == [] and len(self.whisper.calls) == 1
        assert acquired.whisper_seconds == pytest.approx(transcoded_bytes * 8 / WHISPER_TRANSCODE_BITRATE_BPS)
        assert meter.spent_usd == pytest.approx(WHISPER_PRICE_USD_PER_MINUTE)
        segments = json.loads((tmp_path / "transcripts" / "ep" / SEGMENTS_FILENAME).read_text())
        assert segments == [{"start": 0.0, "end": 2.5, "text": "hello there"}, {"start": 2.5, "end": 5.0, "text": "general kenobi"}]
        # Audio is scratch: nothing is left behind on the job's in-memory disk.
        assert list((tmp_path / "audio").iterdir()) == []

    async def test_whisper_above_the_cap_fails_before_spending(self, tmp_path):
        meter = CostMeter(cap_usd=0.01)
        transcoded_bytes = 240_000 * 10  # 10 min = $0.06
        with pytest.raises(CostCapExceededError, match="cap"):
            await self._acquirer(tmp_path, meter, transcoded_bytes).acquire(NEW_NO_TRANSCRIPT, "ep.mp3")
        assert self.whisper.calls == []
        assert meter.spent_usd == 0.0

    async def test_audio_too_long_for_the_whisper_upload_limit_fails(self, tmp_path):
        meter = CostMeter(cap_usd=100.0)
        with pytest.raises(PodcastSyncError, match="upload limit"):
            await self._acquirer(tmp_path, meter, 26 * 1024 * 1024).acquire(NEW_NO_TRANSCRIPT, "ep.mp3")
        assert self.whisper.calls == []


class TestCostMeter:
    def test_reserve_within_cap(self):
        meter = CostMeter(cap_usd=1.0)
        meter.reserve(0.4, "a")
        meter.reserve(0.6, "b")
        assert meter.spent_usd == pytest.approx(1.0)

    def test_reserve_over_cap_raises_and_spends_nothing(self):
        meter = CostMeter(cap_usd=1.0)
        meter.reserve(0.5, "a")
        with pytest.raises(CostCapExceededError):
            meter.reserve(0.6, "b")
        assert meter.spent_usd == pytest.approx(0.5)


# ============================================================================
# Entry point: one structured summary line, exit codes
# ============================================================================


class TestMain:
    @pytest.fixture(autouse=True)
    def _restore_event_loop(self):
        """main() uses asyncio.run, which leaves no current loop; later tests in the session expect one."""
        yield
        asyncio.set_event_loop(asyncio.new_event_loop())

    def _capture(self, monkeypatch) -> list[dict]:
        lines: list[dict] = []

        class _Handler(logging.Handler):
            def emit(self, record):
                lines.append(json.loads(CloudLoggingJsonFormatter().format(record)))

        monkeypatch.setattr(sync_job, "configure_json_logging", lambda: logging.getLogger().addHandler(_Handler()))
        logging.getLogger().setLevel(logging.INFO)
        return lines

    def test_success_logs_one_summary_line_and_exits_zero(self, monkeypatch):
        lines = self._capture(monkeypatch)
        summary = sync_job.SyncSummary(show=SLUG, newest_ingested_date=date(2026, 12, 2), episodes_checked=1, episodes_new=0, episodes_added=0, chunks_added=0, whisper_minutes=0.0, cost_usd=0.0)

        async def fake_run(slug: str, **kwargs):
            return summary

        monkeypatch.setattr(sync_job, "run_sync", fake_run)
        assert sync_job.main(["--show", SLUG]) == 0

        summaries = [line for line in lines if line.get("event") == PODCAST_SYNC_SUMMARY_EVENT]
        assert len(summaries) == 1
        assert summaries[0]["episodes_added"] == 0 and summaries[0]["show"] == SLUG and summaries[0]["severity"] == "INFO"

    def test_failure_exits_non_zero_with_an_error_line(self, monkeypatch):
        lines = self._capture(monkeypatch)

        async def boom(slug: str, **kwargs):
            raise CostCapExceededError("over cap")

        monkeypatch.setattr(sync_job, "run_sync", boom)
        assert sync_job.main(["--show", SLUG]) == 1
        assert any(line["severity"] == "ERROR" and "over cap" in line["error"] for line in lines)

    def test_backfill_flag_reaches_the_run_and_the_summary_carries_pruned_counts(self, monkeypatch):
        lines = self._capture(monkeypatch)
        seen: dict = {}
        summary = sync_job.SyncSummary(show=SLUG, newest_ingested_date=None, episodes_checked=3, episodes_new=2, episodes_added=2, chunks_added=80, whisper_minutes=0.0, cost_usd=0.01, backfill=True, episodes_skipped_no_transcript=1, pruned_chunks=5, pruned_by_show={"langtalks": 5})

        async def fake_run(slug: str, **kwargs):
            seen["backfill"] = kwargs.get("backfill")
            return summary

        monkeypatch.setattr(sync_job, "run_sync", fake_run)
        assert sync_job.main(["--show", SLUG, "--backfill"]) == 0
        assert seen == {"backfill": True}
        line = next(line for line in lines if line.get("event") == PODCAST_SYNC_SUMMARY_EVENT)
        assert (line["backfill"], line["pruned_chunks"], line["pruned_by_show"], line["newest_ingested_date"]) == (True, 5, {"langtalks": 5}, None)

    def test_unknown_show_is_rejected(self):
        with pytest.raises(SystemExit):
            sync_job.main(["--show", "not-a-show"])


# ============================================================================
# Source wiring: same identity and chunk metadata as the Mac-ingested episodes
# ============================================================================


class TestJobSource:
    def test_audio_optional_source_keeps_the_relative_path_identity(self, in_tmp_cwd):
        import uuid

        source = sync_job.build_source(SLUG)
        assert source.canonical_source_id("ep.mp3") == str(uuid.uuid5(uuid.NAMESPACE_URL, f"data/{SLUG}/podcasts/ep.mp3"))
        assert source.existing_chunks_filter("ep.mp3") == {"content_source": "podcast", "podcast_slug": SLUG, "metadata.audio_file": "ep.mp3"}

    async def test_extracts_from_the_written_segments_without_audio(self, in_tmp_cwd):
        episode_dir = in_tmp_cwd / "data" / SLUG / "podcasts" / "transcripts" / "ep"
        episode_dir.mkdir(parents=True)
        (episode_dir / SEGMENTS_FILENAME).write_text(json.dumps([{"start": 0.0, "end": 3.0, "text": "MongoDB vector search."}]))

        chunks = await sync_job.build_source(SLUG).extract("ep.mp3", title="T", episode_date="2026-12-09", podcast_slug=SLUG)

        assert len(chunks) == 1
        assert chunks[0].podcast_slug == SLUG
        assert chunks[0].metadata["audio_file"] == "ep.mp3"
        assert chunks[0].metadata["language"] == "en"
        assert chunks[0].source_date_start == datetime(2026, 12, 9, tzinfo=UTC)


# ============================================================================
# Local route (macOS): mlx-whisper + pyannote instead of the Whisper API
# ============================================================================


class FakeLocalAsr:
    def __init__(self) -> None:
        self.transcribed: list[str] = []
        self.diarized: list[str] = []

    def transcribe(self, audio: Path, episode_dir: Path) -> Path:
        assert audio.is_file(), "the audio must be downloaded before ASR"
        self.transcribed.append(audio.name)
        episode_dir.mkdir(parents=True, exist_ok=True)
        path = episode_dir / SEGMENTS_FILENAME
        path.write_text(json.dumps([{"start": 0.0, "end": 1.0, "text": "שלום עולם"}]), encoding="utf-8")
        return path

    def diarize(self, audio: Path, episode_dir: Path) -> Path:
        self.diarized.append(audio.name)
        path = episode_dir / "turns.json"
        path.write_text(json.dumps([{"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00"}]))
        return path


class TestLocalRoute:
    def _acquirer(self, tmp_path: Path, meter: CostMeter, local: FakeLocalAsr) -> TranscriptAcquirer:
        self.downloads: list[str] = []

        def download(url: str, destination: Path) -> None:
            self.downloads.append(url)
            destination.write_bytes(b"audio")

        return TranscriptAcquirer(transcripts_dir=tmp_path / "transcripts", audio_dir=tmp_path / "audio", whisper=None, local_asr=local, meter=meter, download=download)

    async def test_missing_transcript_is_transcribed_and_diarized_locally_for_free(self, tmp_path):
        meter, local = CostMeter(cap_usd=2.0), FakeLocalAsr()
        acquirer = self._acquirer(tmp_path, meter, local)

        acquired = await acquirer.acquire(NEW_NO_TRANSCRIPT, "ep.mp3")

        assert acquired.origin == TranscriptOrigin.LOCAL
        assert (acquired.text_chars, acquired.whisper_seconds, meter.spent_usd) == (9, 0.0, 0.0)
        assert local.transcribed == ["ep.mp3"] and local.diarized == ["ep.mp3"]
        assert (tmp_path / "transcripts" / "ep" / "turns.json").is_file()
        # Audio stays until the episode is safely stored; the job discards it after ingest.
        assert (tmp_path / "audio" / "ep.mp3").is_file()
        acquirer.discard_audio("ep.mp3")
        assert not (tmp_path / "audio" / "ep.mp3").exists()

    async def test_a_publisher_transcript_still_wins_over_local_asr(self, tmp_path):
        local = FakeLocalAsr()
        acquirer = self._acquirer(tmp_path, CostMeter(cap_usd=2.0), local)
        acquirer._fetch_transcript = lambda url, episode_dir: (episode_dir.mkdir(parents=True, exist_ok=True), (episode_dir / SEGMENTS_FILENAME).write_text("[]"), episode_dir / SEGMENTS_FILENAME)[-1]

        acquired = await acquirer.acquire(NEW, "ep.mp3")

        assert acquired.origin == TranscriptOrigin.PUBLISHER
        assert local.transcribed == [] and self.downloads == []

    async def test_existing_transcript_files_are_reused_without_rerunning_the_tools(self, tmp_path):
        local = FakeLocalAsr()
        episode_dir = tmp_path / "transcripts" / "ep"
        episode_dir.mkdir(parents=True)
        (episode_dir / SEGMENTS_FILENAME).write_text(json.dumps([{"start": 0.0, "end": 1.0, "text": "abc"}]))
        (episode_dir / "turns.json").write_text("[]")

        acquired = await self._acquirer(tmp_path, CostMeter(cap_usd=2.0), local).acquire(NEW_NO_TRANSCRIPT, "ep.mp3")

        assert acquired.text_chars == 3
        assert local.transcribed == [] and local.diarized == [] and self.downloads == []

    def test_exactly_one_fallback_route_is_required(self, tmp_path):
        with pytest.raises(PodcastSyncError, match="exactly one"):
            TranscriptAcquirer(transcripts_dir=tmp_path, audio_dir=tmp_path, whisper=FakeWhisper(), local_asr=FakeLocalAsr(), meter=CostMeter(cap_usd=1.0))
        with pytest.raises(PodcastSyncError, match="exactly one"):
            TranscriptAcquirer(transcripts_dir=tmp_path, audio_dir=tmp_path, whisper=None, meter=CostMeter(cap_usd=1.0))


class TestAudioCleanupAndDryRun:
    async def test_audio_is_discarded_only_after_a_successful_ingest(self, in_tmp_cwd):
        repo = FakeChunksRepo(datetime(2026, 12, 2), {episode_filename(NEWEST_INGESTED)})
        acquirer = FakeAcquirer()
        await _job(repo, FakePipeline(repo), acquirer, [NEW, NEWEST_INGESTED]).run()
        assert acquirer.discarded == [episode_filename(NEW)]

        failing_repo = FakeChunksRepo(datetime(2026, 12, 2), {episode_filename(NEWEST_INGESTED)})
        failing_acquirer = FakeAcquirer()
        with pytest.raises(PodcastSyncError):
            await _job(failing_repo, FakePipeline(failing_repo, chunks_per_episode=0), failing_acquirer, [NEW, NEWEST_INGESTED]).run()
        assert failing_acquirer.discarded == []

    async def test_dry_run_selects_but_never_transcribes_or_ingests(self, in_tmp_cwd):
        repo = FakeChunksRepo(datetime(2026, 12, 2), {episode_filename(NEWEST_INGESTED)})
        pipeline, acquirer = FakePipeline(repo), FakeAcquirer()

        summary = await _job(repo, pipeline, acquirer, [NEW, NEWEST_INGESTED, OLD], dry_run=True).run()

        assert acquirer.acquired == [] and pipeline.calls == []
        assert (summary.episodes_checked, summary.episodes_new, summary.episodes_added, summary.chunks_added) == (2, 1, 0, 0)
        assert summary.dry_run is True
        assert summary.log_fields()["dry_run"] is True


class TestMainSeveralShows:
    @pytest.fixture(autouse=True)
    def _restore_event_loop(self):
        yield
        asyncio.set_event_loop(asyncio.new_event_loop())

    def _summary(self, slug: str) -> sync_job.SyncSummary:
        return sync_job.SyncSummary(show=slug, newest_ingested_date=date(2026, 12, 6), episodes_checked=1, episodes_new=0, episodes_added=0, chunks_added=0, whisper_minutes=0.0, cost_usd=0.0)

    def test_one_summary_per_show_and_the_route_and_dry_run_are_passed_through(self, monkeypatch):
        calls: list[tuple[str, dict]] = []
        logged: list[dict] = []

        async def fake_run(slug: str, **kwargs):
            calls.append((slug, kwargs))
            return self._summary(slug)

        monkeypatch.setattr(sync_job, "configure_json_logging", lambda: None)
        monkeypatch.setattr(sync_job, "run_sync", fake_run)
        monkeypatch.setattr(sync_job.logger, "info", lambda msg, extra=None, **kw: logged.append(extra or {}))

        assert sync_job.main(["--show", "langtalks", "osim-tochna", "--transcriber", "local", "--dry-run"]) == 0

        assert [slug for slug, _ in calls] == ["langtalks", "osim-tochna"]
        assert all(kwargs == {"route": sync_job.TranscriptRoute.LOCAL, "dry_run": True, "backfill": False} for _, kwargs in calls)
        assert [line["show"] for line in logged if line.get("event") == PODCAST_SYNC_SUMMARY_EVENT] == ["langtalks", "osim-tochna"]

    def test_a_failing_show_does_not_stop_the_others_but_fails_the_run(self, monkeypatch):
        ran: list[str] = []

        async def fake_run(slug: str, **kwargs):
            ran.append(slug)
            if slug == "langtalks":
                raise PodcastSyncError("feed down")
            return self._summary(slug)

        monkeypatch.setattr(sync_job, "configure_json_logging", lambda: None)
        monkeypatch.setattr(sync_job, "run_sync", fake_run)

        assert sync_job.main(["--show", "langtalks", "explainable"]) == 1
        assert ran == ["langtalks", "explainable"]

    def test_default_route_stays_whisper_for_the_cloud_job(self, monkeypatch):
        calls: list[dict] = []

        async def fake_run(slug: str, **kwargs):
            calls.append(kwargs)
            return self._summary(slug)

        monkeypatch.setattr(sync_job, "configure_json_logging", lambda: None)
        monkeypatch.setattr(sync_job, "run_sync", fake_run)
        assert sync_job.main(["--show", SLUG]) == 0
        assert calls == [{"route": sync_job.TranscriptRoute.WHISPER, "dry_run": False, "backfill": False}]

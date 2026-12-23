"""Publisher transcripts flow end to end without manual steps.

1. sync_episodes stores a feed's <podcast:transcript> SRT as segments.json next
   to the audio it downloads (and backfills it for audio already on disk).
2. PodcastSource prefers a transcript already on disk over the configured
   provider, so a show with publisher transcripts never reaches paid ASR.

No network: the SRT fetch and audio download are monkeypatched.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from constants import DIR_NAME_DATA, DIR_NAME_PODCAST_TRANSCRIPTS, DIR_NAME_PODCASTS
from rag.feeds import episode_sync
from rag.feeds.episode_sync import sync_episodes
from rag.feeds.rss_client import FeedEpisode
from rag.sources.podcast_source import PodcastSource, podcast_data_dir
from rag.transcription.local_transcripts import SEGMENTS_FILENAME, LocalTranscriptsProvider
from rag.transcription.published_transcripts import write_segments

SRT_URL = "https://t.example.com/ep.srt"
SEGMENTS = [{"start": 0.0, "end": 2.5, "text": "Welcome to the show."}]


def _episode(title: str = "42 - A", transcript_url: str | None = SRT_URL) -> FeedEpisode:
    return FeedEpisode(
        title=title,
        published_at=datetime(2026, 3, 15, tzinfo=UTC),
        audio_url="https://cdn.example.com/a.mp3",
        audio_extension=".mp3",
        transcript_url=transcript_url,
    )


class TestSyncFetchesPublishedTranscripts:
    @pytest.fixture(autouse=True)
    def _no_network(self, monkeypatch, tmp_path):
        self.events: list[str] = []
        self.show_dir = tmp_path / "show" / "podcasts"

        def fake_download(audio_url, destination):
            self.events.append(f"audio:{destination.name}")
            destination.write_bytes(b"audio")

        def fake_fetch_transcript(transcript_url, episode_dir):
            self.events.append(f"transcript:{episode_dir.name}")
            return write_segments(SEGMENTS, episode_dir)

        monkeypatch.setattr(episode_sync, "download_enclosure", fake_download)
        monkeypatch.setattr(episode_sync, "fetch_published_transcript", fake_fetch_transcript)
        monkeypatch.setattr(episode_sync, "podcast_data_dir", lambda slug: tmp_path / slug / "podcasts")

    def _segments_path(self, audio_name: str) -> Path:
        return self.show_dir / DIR_NAME_PODCAST_TRANSCRIPTS / Path(audio_name).stem / SEGMENTS_FILENAME

    def test_new_episode_gets_segments_next_to_its_audio(self):
        result = sync_episodes("show", [_episode()])

        audio_name = result.downloaded[0]
        assert json.loads(self._segments_path(audio_name).read_text()) == SEGMENTS
        assert result.transcripts_fetched == [audio_name]

    def test_transcript_is_fetched_before_audio(self):
        """A failed transcript fetch must not leave audio the next poll would skip."""
        sync_episodes("show", [_episode()])

        assert self.events[0].startswith("transcript:")
        assert self.events[1].startswith("audio:")

    def test_failed_transcript_fetch_fails_fast_without_audio(self, monkeypatch):
        def broken_fetch(transcript_url, episode_dir):
            raise RuntimeError("fetch_published_transcript: cannot load")

        monkeypatch.setattr(episode_sync, "fetch_published_transcript", broken_fetch)

        with pytest.raises(RuntimeError, match="cannot load"):
            sync_episodes("show", [_episode()])
        assert not any(self.show_dir.glob("*.mp3"))

    def test_feed_without_transcript_fetches_none(self):
        result = sync_episodes("show", [_episode(transcript_url=None)])

        assert result.transcripts_fetched == []
        assert not self._segments_path(result.downloaded[0]).exists()

    def test_backfills_transcript_for_audio_already_on_disk(self):
        first = sync_episodes("show", [_episode(transcript_url=None)])
        second = sync_episodes("show", [_episode()])

        audio_name = first.downloaded[0]
        assert second.downloaded == []
        assert second.transcripts_fetched == [audio_name]
        assert self._segments_path(audio_name).is_file()

    def test_backfill_uses_existing_audio_stem_after_title_edit(self):
        first = sync_episodes("show", [_episode("42 - Original", transcript_url=None)])
        sync_episodes("show", [_episode("42 - Edited")])

        assert self._segments_path(first.downloaded[0]).is_file()

    def test_existing_transcript_is_not_refetched(self):
        sync_episodes("show", [_episode()])
        self.events.clear()

        second = sync_episodes("show", [_episode()])

        assert self.events == []
        assert second.transcripts_fetched == []


class TestPodcastSourcePrefersTranscriptOnDisk:
    SLUG = "mongodb-podcast"

    def _make_source(self) -> PodcastSource:
        """PodcastSource with a configured provider that must not be called."""
        src = PodcastSource.__new__(PodcastSource)
        src._podcast_slug = self.SLUG
        src._data_dir = podcast_data_dir(self.SLUG)

        class _PaidAsr:
            async def transcribe(self, path):
                raise AssertionError("configured ASR provider must not run when a transcript is on disk")

        src._transcription_provider = _PaidAsr()
        return src

    def _write_audio(self, base: Path, filename: str) -> Path:
        directory = base / DIR_NAME_DATA / self.SLUG / DIR_NAME_PODCASTS
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / filename
        path.write_bytes(b"\x00")
        return path

    async def test_uses_local_transcript_when_segments_exist(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        audio = self._write_audio(tmp_path, "2026-03-15-42-a.mp3")
        write_segments(SEGMENTS, podcast_data_dir(self.SLUG) / DIR_NAME_PODCAST_TRANSCRIPTS / audio.stem)

        provider = self._make_source()._provider_for(Path(DIR_NAME_DATA) / self.SLUG / DIR_NAME_PODCASTS / audio.name)

        assert isinstance(provider, LocalTranscriptsProvider)
        result = await provider.transcribe(str(audio))
        assert result.segments[0].text == SEGMENTS[0]["text"]

    def test_falls_back_to_configured_provider_without_segments(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        audio = self._write_audio(tmp_path, "2026-03-15-42-a.mp3")
        src = self._make_source()

        assert src._provider_for(audio) is src._transcription_provider

    async def test_extract_never_calls_configured_provider_when_transcript_on_disk(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        audio = self._write_audio(tmp_path, "2026-03-15-42-a.mp3")
        write_segments(SEGMENTS, podcast_data_dir(self.SLUG) / DIR_NAME_PODCAST_TRANSCRIPTS / audio.stem)
        src = self._make_source()
        src._chunker = SimpleNamespace(chunk_segments=lambda **kwargs: [])

        assert await src.extract(audio.name) == []

    def test_explicit_provider_wins_over_transcript_on_disk(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        audio = self._write_audio(tmp_path, "2026-03-15-42-a.mp3")
        write_segments(SEGMENTS, podcast_data_dir(self.SLUG) / DIR_NAME_PODCAST_TRANSCRIPTS / audio.stem)
        explicit = SimpleNamespace()

        assert PodcastSource(self.SLUG, transcription_provider=explicit)._provider_for(audio) is explicit

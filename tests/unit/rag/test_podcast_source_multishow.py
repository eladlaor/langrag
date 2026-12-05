"""PodcastSource is multi-show: the slug given at construction scopes every
per-show path (data dir, audio resolution, manifest) instead of a frozen
module-level LangTalks dir.

No Docker / audio / API: the transcription provider and chunker are stubbed.
Filesystem work uses tmp dirs with the cwd pointed at them so the relative
`data/{slug}/podcasts` layout resolves against the tmp tree.
"""

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace


from constants import DIR_NAME_DATA, DIR_NAME_PODCASTS, PODCAST_SLUG_LANGTALKS
from rag.sources.base import ContentChunk
from rag.sources.podcast_source import PodcastSource

OTHER_SLUG = "some-show"


def _make_source(slug: str) -> PodcastSource:
    """Build a PodcastSource for `slug` without touching settings/factory."""
    src = PodcastSource.__new__(PodcastSource)
    from rag.sources.podcast_source import podcast_data_dir

    src._podcast_slug = slug
    src._data_dir = podcast_data_dir(slug)

    class _Chunker:
        def chunk_segments(self, **kwargs):
            d = datetime(2026, 3, 1, tzinfo=UTC)
            return [
                ContentChunk(
                    chunk_id=f"c{i}",
                    content="text",
                    content_source="podcast",
                    source_id="ep1",
                    source_title="Ep 1",
                    chunk_index=i,
                    source_date_start=d,
                    source_date_end=d,
                )
                for i in range(2)
            ]

    class _Transcriber:
        async def transcribe(self, path):
            return SimpleNamespace(duration_seconds=1.0, language="en", segments=[SimpleNamespace()])

    src._chunker = _Chunker()
    src._transcription_provider = _Transcriber()
    return src


def _write_audio(base: Path, slug: str, filename: str) -> Path:
    d = base / DIR_NAME_DATA / slug / DIR_NAME_PODCASTS
    d.mkdir(parents=True, exist_ok=True)
    p = d / filename
    p.write_bytes(b"\x00")
    return p


def test_default_source_resolves_langtalks_dir():
    src = _make_source(PODCAST_SLUG_LANGTALKS)
    assert src._data_dir == Path(DIR_NAME_DATA) / PODCAST_SLUG_LANGTALKS / DIR_NAME_PODCASTS


def test_non_default_source_resolves_own_dir():
    src = _make_source(OTHER_SLUG)
    assert src._data_dir == Path(DIR_NAME_DATA) / OTHER_SLUG / DIR_NAME_PODCASTS


def test_resolve_audio_path_uses_instance_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    audio = _write_audio(tmp_path, OTHER_SLUG, "2026-03-01-ep.mp3")
    src = _make_source(OTHER_SLUG)
    resolved = src._resolve_audio_path("2026-03-01-ep.mp3")
    assert resolved.resolve() == audio.resolve()
    assert resolved.parent == Path(DIR_NAME_DATA) / OTHER_SLUG / DIR_NAME_PODCASTS


async def test_list_sources_uses_instance_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_audio(tmp_path, OTHER_SLUG, "2026-03-01-ep.mp3")
    _write_audio(tmp_path, PODCAST_SLUG_LANGTALKS, "2026-01-01-lt.mp3")

    src = _make_source(OTHER_SLUG)
    sources = await src.list_sources()
    names = {Path(s["source_id"]).name for s in sources}
    assert names == {"2026-03-01-ep.mp3"}  # ONLY the other-show dir, not langtalks


async def test_default_source_lists_only_langtalks_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_audio(tmp_path, OTHER_SLUG, "2026-03-01-ep.mp3")
    _write_audio(tmp_path, PODCAST_SLUG_LANGTALKS, "2026-01-01-lt.mp3")

    src = _make_source(PODCAST_SLUG_LANGTALKS)
    sources = await src.list_sources()
    names = {Path(s["source_id"]).name for s in sources}
    assert names == {"2026-01-01-lt.mp3"}


def test_load_manifest_entry_uses_instance_dir(tmp_path, monkeypatch):
    import json

    monkeypatch.chdir(tmp_path)
    audio = _write_audio(tmp_path, OTHER_SLUG, "2026-03-01-ep.mp3")
    manifest = audio.parent / "manifest.json"
    manifest.write_text(json.dumps({"2026-03-01-ep.mp3": {"title": "From Manifest"}}), encoding="utf-8")

    src = _make_source(OTHER_SLUG)
    entry = src._load_manifest_entry(audio)
    assert entry == {"title": "From Manifest"}


async def test_extract_stamps_instance_slug(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_audio(tmp_path, OTHER_SLUG, "2026-03-01-ep.mp3")
    src = _make_source(OTHER_SLUG)
    chunks = await src.extract("2026-03-01-ep.mp3")
    assert chunks
    assert all(c.podcast_slug == OTHER_SLUG for c in chunks)


async def test_extract_kwarg_slug_beats_instance_slug(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_audio(tmp_path, OTHER_SLUG, "2026-03-01-ep.mp3")
    src = _make_source(OTHER_SLUG)
    chunks = await src.extract("2026-03-01-ep.mp3", podcast_slug="explicit-kwarg")
    assert all(c.podcast_slug == "explicit-kwarg" for c in chunks)


def test_transcript_language_follows_registry_then_settings_default():
    from constants import PODCAST_LANGUAGE_ENGLISH, PODCAST_SLUG_MONGODB_PODCAST
    from config import get_settings
    from rag.sources.podcast_source import transcript_language

    assert transcript_language(PODCAST_SLUG_MONGODB_PODCAST) == PODCAST_LANGUAGE_ENGLISH
    assert transcript_language("not-registered") == get_settings().rag.local_transcripts_language

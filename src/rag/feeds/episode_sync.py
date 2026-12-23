"""
Episode sync: diff a show's feed against what is already on disk and download
the new episodes.

This is the /extract-podcasts skill's download step moved into the service, so
new episodes can be picked up on a schedule instead of by hand. The skill
remains the manual/dev path; the naming and idempotency rules are identical
because PodcastSource consumes the result either way.

Filenames MUST start with YYYY-MM-DD: PodcastSource._resolve_episode_date
fail-fasts without a date prefix, since every chunk has to be date-tagged for
date-scoped retrieval to work. The full convention is:

    YYYY-MM-DD-<episode-number>-<slugified-title>.<ext>

Idempotency keys on the "YYYY-MM-DD-<number>" prefix rather than the whole
filename, so a show that lightly edits an episode title later does not cause a
re-download of audio that is already ingested.

When the feed advertises a publisher transcript (<podcast:transcript>, SRT),
it is stored as transcripts/<audio-stem>/segments.json, which PodcastSource
reads instead of running ASR. The transcript is fetched before the audio, so a
failed fetch leaves nothing on disk for the next poll to skip; audio already on
disk without a transcript gets one backfilled.
"""

import json
import logging
import re
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from constants import (
    DIR_NAME_PODCAST_TRANSCRIPTS,
    PODCAST_DOWNLOAD_CHUNK_BYTES,
    PODCAST_FEED_FETCH_TIMEOUT_SECONDS,
    PODCAST_FEED_USER_AGENT,
    SUPPORTED_AUDIO_EXTENSIONS,
)
from rag.feeds.rss_client import FeedEpisode
from rag.sources.podcast_source import PODCAST_MANIFEST_FILENAME, podcast_data_dir
from rag.transcription.local_transcripts import SEGMENTS_FILENAME
from rag.transcription.published_transcripts import fetch_published_transcript

logger = logging.getLogger(__name__)

# Manifest keys. The manifest is read by PodcastSource._load_manifest_entry to
# resolve an episode's date/title/show, so these names are a contract with it.
MANIFEST_KEY_EPISODE_DATE = "episode_date"
MANIFEST_KEY_TITLE = "title"
MANIFEST_KEY_PODCAST_SLUG = "podcast_slug"

# Length of the "YYYY-MM-DD-NN" identity prefix used for idempotency.
_DATE_PREFIX_LENGTH = 14

# Characters kept in a slugified title: ASCII alphanumerics, hyphen, parens,
# dot, and the Hebrew block (these shows are largely Hebrew, and stripping it
# would collapse every Hebrew title to an empty string).
_SLUG_ALLOWED_RE = re.compile(r"[^a-z0-9\-()֐-׿.]")
_SLUG_SEPARATORS_RE = re.compile(r"\s+")
_SLUG_COLLAPSE_RE = re.compile(r"-{2,}")


@dataclass(frozen=True)
class SyncResult:
    """Outcome of one sync pass over a show's feed."""

    slug: str
    downloaded: list[str]
    skipped: list[str]
    # Audio filenames whose publisher transcript was stored during this pass.
    transcripts_fetched: list[str] = field(default_factory=list)

    @property
    def has_new_episodes(self) -> bool:
        return bool(self.downloaded)


def slugify_title(title: str) -> str:
    """Reduce an episode title to a filesystem-safe slug.

    Mirrors the extract-podcasts skill exactly so filenames produced by the
    service and by the skill are indistinguishable.
    """
    text = title.lower().replace(" | ", "-").replace(" - ", "-")
    text = _SLUG_SEPARATORS_RE.sub("-", text.strip())
    text = _SLUG_ALLOWED_RE.sub("", text)
    return _SLUG_COLLAPSE_RE.sub("-", text).strip("-")


def episode_filename(episode: FeedEpisode) -> str:
    """Build the on-disk filename for an episode.

    The YYYY-MM-DD prefix is mandatory — ingestion derives the episode date from
    it when the manifest has no entry.
    """
    date = episode.published_at.date().isoformat()
    return f"{date}-{episode.episode_number}-{slugify_title(episode.title_without_number)}{episode.audio_extension}"


def _existing_audio(directory: Path) -> dict[str, str]:
    """Audio already on disk, keyed by identity prefix, for the skip check."""
    if not directory.exists():
        return {}
    return {f.name[:_DATE_PREFIX_LENGTH]: f.name for f in directory.iterdir() if f.suffix.lower() in SUPPORTED_AUDIO_EXTENSIONS}


def _store_published_transcript(episode: FeedEpisode, directory: Path, audio_filename: str) -> bool:
    """Store the episode's publisher transcript next to its audio, if it has one.

    Returns True when a transcript was fetched; False when the feed offers none
    or segments.json already exists (it is never re-fetched).

    Raises:
        RuntimeError: the advertised transcript could not be fetched or parsed.
    """
    if not episode.transcript_url:
        return False
    episode_dir = directory / DIR_NAME_PODCAST_TRANSCRIPTS / Path(audio_filename).stem
    if (episode_dir / SEGMENTS_FILENAME).is_file():
        return False
    logger.info(f"Fetching publisher transcript: title={episode.title!r} -> {episode_dir.name}")
    fetch_published_transcript(episode.transcript_url, episode_dir)
    return True


def _load_manifest(manifest_path: Path) -> dict:
    if not manifest_path.exists():
        return {}
    try:
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        # Fail-fast: silently starting from an empty manifest would re-download
        # and re-ingest an entire show's back catalogue.
        raise ValueError(f"Podcast manifest at {manifest_path} is unreadable: {e}") from e


def download_enclosure(audio_url: str, destination: Path) -> None:
    """Stream an enclosure to disk.

    Downloads to a .part file and renames on completion, so an interrupted run
    cannot leave a truncated audio file that the next pass would treat as
    already-downloaded and then fail to transcribe.
    """
    request = urllib.request.Request(audio_url, headers={"User-Agent": PODCAST_FEED_USER_AGENT})
    partial = destination.with_suffix(destination.suffix + ".part")
    try:
        with urllib.request.urlopen(request, timeout=PODCAST_FEED_FETCH_TIMEOUT_SECONDS) as response, open(partial, "wb") as handle:
            while chunk := response.read(PODCAST_DOWNLOAD_CHUNK_BYTES):
                handle.write(chunk)
        partial.replace(destination)
    except Exception:
        partial.unlink(missing_ok=True)
        raise


def sync_episodes(slug: str, episodes: list[FeedEpisode], limit: int | None = None) -> SyncResult:
    """Download episodes not already present for this show.

    Args:
        slug: catalogued show slug; resolves data/{slug}/podcasts/.
        episodes: feed episodes, newest first (as returned by fetch_feed).
        limit: cap on how many of the newest episodes to consider. None means
            the whole feed — use a limit when onboarding a show with a long back
            catalogue, since every episode costs a transcription.

    Returns:
        SyncResult naming what was downloaded and what already existed.

    Raises:
        ValueError: the manifest exists but cannot be read.
        RuntimeError: an advertised publisher transcript could not be fetched.
        Exception: propagated from a failed download, after cleanup.
    """
    directory = podcast_data_dir(slug)
    directory.mkdir(parents=True, exist_ok=True)
    manifest_path = directory / PODCAST_MANIFEST_FILENAME
    manifest = _load_manifest(manifest_path)
    existing = _existing_audio(directory)

    downloaded: list[str] = []
    skipped: list[str] = []
    transcripts_fetched: list[str] = []

    for episode in episodes[:limit] if limit else episodes:
        date = episode.published_at.date().isoformat()
        identity = f"{date}-{episode.episode_number}"
        existing_audio = next((name for prefix, name in existing.items() if prefix.startswith(identity)), None)
        if existing_audio:
            if _store_published_transcript(episode, directory, existing_audio):
                transcripts_fetched.append(existing_audio)
            skipped.append(episode.title)
            continue

        filename = episode_filename(episode)
        if _store_published_transcript(episode, directory, filename):
            transcripts_fetched.append(filename)
        logger.info(f"Downloading episode: slug={slug}, title={episode.title!r} -> {filename}")
        download_enclosure(episode.audio_url, directory / filename)

        manifest[filename] = {
            MANIFEST_KEY_EPISODE_DATE: date,
            MANIFEST_KEY_TITLE: episode.title,
            MANIFEST_KEY_PODCAST_SLUG: slug,
        }
        downloaded.append(filename)
        existing[filename[:_DATE_PREFIX_LENGTH]] = filename

    if downloaded:
        # Written only when something changed, so a no-op sync leaves the file
        # (and its mtime) untouched.
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    logger.info(
        f"Episode sync complete: slug={slug}, downloaded={len(downloaded)}, skipped={len(skipped)}, "
        f"transcripts_fetched={len(transcripts_fetched)}"
    )
    return SyncResult(slug=slug, downloaded=downloaded, skipped=skipped, transcripts_fetched=transcripts_fetched)

"""
Publisher-supplied transcripts

Some feeds advertise a transcript per episode (<podcast:transcript>, SubRip).
Using it costs nothing and avoids ASR entirely. This module fetches the SRT and
converts it into the segments.json layout LocalTranscriptsProvider reads, so the
rest of ingestion (chunking, embedding, storage) is unchanged:

    data/<slug>/podcasts/transcripts/<audio-stem>/segments.json

Publisher SRTs carry no speaker labels, so no turns.json is written; segments
then carry no speaker (the provider already handles that).
"""

import json
import logging
import re
import urllib.request
from pathlib import Path

from constants import PODCAST_FEED_FETCH_TIMEOUT_SECONDS, PODCAST_FEED_USER_AGENT
from rag.transcription.local_transcripts import SEGMENTS_FILENAME

logger = logging.getLogger(__name__)

_SRT_TIMING_RE = re.compile(r"(\d+):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d+):(\d{2}):(\d{2})[,.](\d{3})")
_SRT_CUE_SEPARATOR_RE = re.compile(r"\r?\n\s*\r?\n")
_MILLIS_PER_SECOND = 1000
_SECONDS_PER_MINUTE = 60
_SECONDS_PER_HOUR = 3600


def _to_seconds(hours: str, minutes: str, seconds: str, millis: str) -> float:
    total = int(hours) * _SECONDS_PER_HOUR + int(minutes) * _SECONDS_PER_MINUTE + int(seconds)
    return round(total + int(millis) / _MILLIS_PER_SECOND, 3)


def parse_srt(srt_text: str) -> list[dict]:
    """Parse SubRip text into [{"start", "end", "text"}] segments, in file order.

    Raises:
        ValueError: the payload holds no timed cue (an empty or non-SRT body must
            not become an empty transcript that ingests as zero chunks).
    """
    segments: list[dict] = []
    for block in _SRT_CUE_SEPARATOR_RE.split(srt_text.strip()):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        timing_index = next((i for i, line in enumerate(lines) if _SRT_TIMING_RE.search(line)), None)
        if timing_index is None:
            continue
        timing = _SRT_TIMING_RE.search(lines[timing_index])
        text = " ".join(lines[timing_index + 1 :])
        if not text:
            continue
        segments.append(
            {
                "start": _to_seconds(*timing.groups()[:4]),
                "end": _to_seconds(*timing.groups()[4:]),
                "text": text,
            }
        )
    if not segments:
        raise ValueError("parse_srt: payload contains no cues")
    return segments


def write_segments(segments: list[dict], episode_dir: Path) -> Path:
    """Write segments as <episode_dir>/segments.json; returns the file path."""
    episode_dir.mkdir(parents=True, exist_ok=True)
    path = episode_dir / SEGMENTS_FILENAME
    path.write_text(json.dumps(segments, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def fetch_published_transcript(transcript_url: str, episode_dir: Path) -> Path:
    """Download an SRT transcript and store it as segments.json for one episode.

    Raises:
        RuntimeError: the transcript could not be fetched or parsed.
    """
    request = urllib.request.Request(transcript_url, headers={"User-Agent": PODCAST_FEED_USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=PODCAST_FEED_FETCH_TIMEOUT_SECONDS) as response:
            payload = response.read().decode("utf-8-sig")
        segments = parse_srt(payload)
    except (OSError, UnicodeDecodeError, ValueError) as e:
        logger.error("Published transcript fetch failed", extra={"transcript_url": transcript_url, "episode_dir": str(episode_dir), "error": str(e)})
        raise RuntimeError(f"fetch_published_transcript: cannot load {transcript_url} for {episode_dir.name}: {e}") from e
    path = write_segments(segments, episode_dir)
    logger.info("Published transcript stored", extra={"episode_dir": str(episode_dir), "segments": len(segments)})
    return path

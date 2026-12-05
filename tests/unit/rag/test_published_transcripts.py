"""Publisher-supplied transcripts (RSS <podcast:transcript>) as a $0 alternative
to ASR: the feed advertises an SRT, which is converted into the segments.json
layout the local transcription provider already consumes.

No network: feeds and SRT payloads are parsed from strings.
"""

import pytest

from rag.feeds.rss_client import parse_feed
from rag.transcription.local_transcripts import LocalTranscriptsProvider
from rag.transcription.published_transcripts import parse_srt, write_segments

PODCAST_NS = "https://podcastindex.org/namespace/1.0"

SRT = """1
00:00:06,040 --> 00:00:09,880
Hey everyone, welcome to this
episode of the podcast.

2
00:00:09,880 --> 00:01:12,200
So we've got a great conversation.
"""


def _feed(transcripts: str) -> bytes:
    return (f"<?xml version='1.0'?><rss xmlns:podcast='{PODCAST_NS}'><channel><item><title>Ep</title><pubDate>Tue, 02 Dec 2026 10:00:00 +0000</pubDate><enclosure url='https://cdn.example.com/a.mp3' type='audio/mpeg'/>{transcripts}</item></channel></rss>").encode()


def test_parse_srt_joins_multiline_cues_and_parses_timestamps():
    segments = parse_srt(SRT)
    assert segments == [
        {"start": 6.04, "end": 9.88, "text": "Hey everyone, welcome to this episode of the podcast."},
        {"start": 9.88, "end": 72.2, "text": "So we've got a great conversation."},
    ]


def test_parse_srt_rejects_empty_payload():
    with pytest.raises(ValueError, match="no cues"):
        parse_srt("   \n")


def test_feed_exposes_srt_transcript_url():
    xml = _feed("<podcast:transcript url='https://t.example.com/a.srt' type='application/x-subrip'/>")
    assert parse_feed(xml)[0].transcript_url == "https://t.example.com/a.srt"


def test_feed_ignores_unsupported_transcript_types():
    xml = _feed("<podcast:transcript url='https://t.example.com/a.html' type='text/html'/>")
    assert parse_feed(xml)[0].transcript_url is None


async def test_written_segments_are_consumable_by_local_provider(tmp_path):
    write_segments(parse_srt(SRT), tmp_path / "ep")
    result = await LocalTranscriptsProvider(transcripts_dir=str(tmp_path), language="en").transcribe("/x/ep.mp3")
    assert len(result.segments) == 2
    assert result.duration_seconds == 72.2

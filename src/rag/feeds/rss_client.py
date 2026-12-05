"""
RSS feed client for podcast shows.

Parses a public podcast RSS feed into normalized episode records. This is the
layer the service uses to discover new episodes on its own, rather than a human
running the /extract-podcasts skill by hand.

The parsing rules here are ported from that skill, which earned them against
real feeds:
  - A browser-ish User-Agent, because several hosts (feeds.async.com among them)
    return 403 to urllib's default.
  - The audio extension is derived from the URL path FIRST and the MIME type
    only as a fallback, because Anchor serves %-encoded play URLs whose real
    suffix is embedded in the path.
  - Episode numbers are parsed off a leading "N - " in the title, which is how
    these shows number their episodes.

Deliberately stdlib-only (no feedparser): the subset of RSS that matters here is
item/title/pubDate/enclosure, and ElementTree already handles it.
"""

import logging
import re
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import unquote, urlparse

from constants import (
    PODCAST_FEED_FETCH_TIMEOUT_SECONDS,
    PODCAST_NAMESPACE_URI,
    PODCAST_TRANSCRIPT_SRT_MIME_TYPES,
    PODCAST_TRANSCRIPT_TAG,
    PODCAST_FEED_USER_AGENT,
    PODCAST_MIME_TO_EXTENSION,
    SUPPORTED_AUDIO_EXTENSIONS,
)

logger = logging.getLogger(__name__)

# "12 - Some Title" -> episode number 12. Shows that do not number their
# episodes fall back to UNNUMBERED_EPISODE_MARKER in the filename.
_EPISODE_NUMBER_RE = re.compile(r"^(\d+)\s*-\s*")
UNNUMBERED_EPISODE_MARKER = "xx"


@dataclass(frozen=True)
class FeedEpisode:
    """One episode as advertised by a show's RSS feed."""

    title: str
    published_at: datetime
    audio_url: str
    audio_extension: str
    # Feed-provided GUID when present. Not used for identity (the date+number
    # filename prefix is), but retained for diagnostics.
    guid: str | None = None
    # Publisher transcript (<podcast:transcript>) in a format the pipeline can
    # convert; None when the feed advertises none.
    transcript_url: str | None = None

    @property
    def episode_number(self) -> str:
        """Leading episode number in the title, or a marker when unnumbered."""
        match = _EPISODE_NUMBER_RE.match(self.title)
        return match.group(1) if match else UNNUMBERED_EPISODE_MARKER

    @property
    def title_without_number(self) -> str:
        """Title with any leading 'N - ' stripped."""
        return _EPISODE_NUMBER_RE.sub("", self.title)


class FeedError(RuntimeError):
    """Raised when a feed cannot be fetched or parsed.

    Fail-fast and explicit: a show whose feed is unreachable must surface as a
    failure the caller can record (and mark the show FAILED), never as an empty
    episode list that looks like 'nothing new'.
    """


def _audio_extension(audio_url: str, mime_type: str | None) -> str:
    """Resolve the real audio extension for an enclosure.

    URL path wins when it ends in a known extension; otherwise fall back to the
    declared MIME type. Mislabeling matters: the file suffix is what
    PodcastSource matches on when scanning for ingestible audio.
    """
    path = urlparse(unquote(audio_url)).path.lower()
    for extension in SUPPORTED_AUDIO_EXTENSIONS:
        if path.endswith(extension):
            return extension
    return PODCAST_MIME_TO_EXTENSION.get((mime_type or "").lower(), ".mp3")


def _fetch(url: str, timeout: int = PODCAST_FEED_FETCH_TIMEOUT_SECONDS):
    """Open a URL with a User-Agent real podcast hosts accept."""
    request = urllib.request.Request(url, headers={"User-Agent": PODCAST_FEED_USER_AGENT})
    return urllib.request.urlopen(request, timeout=timeout)


def _transcript_url(item: ET.Element) -> str | None:
    """URL of the first publisher transcript in a supported format, if any."""
    for tag in item.findall(f"{{{PODCAST_NAMESPACE_URI}}}{PODCAST_TRANSCRIPT_TAG}"):
        if (tag.get("type") or "").lower() in PODCAST_TRANSCRIPT_SRT_MIME_TYPES and tag.get("url"):
            return tag.get("url")
    return None


def parse_feed_language(feed_xml: bytes) -> str | None:
    """Primary language subtag from a feed's <channel><language>, if declared.

    This is where a show's language actually lives. The podcast index does not
    supply one (its `country` field reports the storefront, "USA" even for a
    Hebrew show), so the feed is the authority. Returns None when the feed omits
    it — unknown must stay unknown rather than become a wrong guess.
    """
    try:
        root = ET.fromstring(feed_xml)
    except ET.ParseError:
        return None
    raw = (root.findtext(".//channel/language") or "").strip()
    return raw.split("-")[0].lower() or None


def parse_feed(feed_xml: bytes) -> list[FeedEpisode]:
    """Parse feed XML into episodes, newest first.

    Items without an enclosure (many feeds carry trailers or notes) or without a
    parseable pubDate are skipped rather than failing the whole feed: one
    malformed item must not cost a show every other episode.
    """
    try:
        root = ET.fromstring(feed_xml)
    except ET.ParseError as e:
        raise FeedError(f"Feed is not valid XML: {e}") from e

    episodes: list[FeedEpisode] = []
    for item in root.findall(".//item"):
        enclosure = item.find("enclosure")
        if enclosure is None or not enclosure.get("url"):
            continue

        raw_date = item.findtext("pubDate")
        title = (item.findtext("title") or "").strip()
        if not raw_date or not title:
            logger.warning(f"Skipping feed item with missing title or pubDate: title={title!r}")
            continue

        try:
            published_at = parsedate_to_datetime(raw_date)
        except (TypeError, ValueError) as e:
            logger.warning(f"Skipping feed item with unparseable pubDate {raw_date!r}: {e}")
            continue

        audio_url = enclosure.get("url")
        episodes.append(
            FeedEpisode(
                title=title,
                published_at=published_at,
                audio_url=audio_url,
                audio_extension=_audio_extension(audio_url, enclosure.get("type")),
                guid=item.findtext("guid"),
                transcript_url=_transcript_url(item),
            )
        )

    episodes.sort(key=lambda e: e.published_at, reverse=True)
    return episodes


def fetch_feed(feed_url: str) -> list[FeedEpisode]:
    """Fetch and parse a show's RSS feed. Newest episode first.

    Raises FeedError on any network or parse failure so the caller can mark the
    show FAILED instead of mistaking a broken feed for an empty one.
    """
    logger.info(f"Fetching podcast feed: {feed_url}")
    try:
        with _fetch(feed_url) as response:
            payload = response.read()
    except Exception as e:
        raise FeedError(f"Failed to fetch feed {feed_url}: {e}") from e

    episodes = parse_feed(payload)
    logger.info(f"Parsed {len(episodes)} episode(s) from {feed_url}")
    return episodes

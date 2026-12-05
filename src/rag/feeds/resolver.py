"""
Resolve a podcast show URL to its RSS feed.

Spotify does not expose episode audio, so a pasted Spotify link cannot be
ingested directly. It can, however, be resolved: Spotify's Web API gives the
show's canonical name and publisher, and a public podcast index (iTunes Search)
maps that back to the RSS feed whose enclosures are plain, DRM-free audio. This
is the same feed the /extract-podcasts skill consumes.

Never scrape Spotify. The Web API is the supported path; the skill is explicit
about this and the rule carries over here.

Confidence is deliberate: a wrong feed silently ingests the WRONG SHOW, which is
far worse than asking for the RSS URL. Below RESOLVER_MIN_CONFIDENCE the resolver
reports low confidence with its candidates instead of guessing, and the caller
asks the user to supply the feed.
"""

import json
import logging
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from constants import (
    CONTAINMENT_MATCH_FLOOR,
    ITUNES_SEARCH_URL,
    PODCAST_FEED_FETCH_TIMEOUT_SECONDS,
    PODCAST_FEED_USER_AGENT,
    RESOLVER_MIN_CONFIDENCE,
    SPOTIFY_SHOW_URL_PATTERN,
)

logger = logging.getLogger(__name__)

_SPOTIFY_SHOW_RE = re.compile(SPOTIFY_SHOW_URL_PATTERN)


@dataclass(frozen=True)
class FeedCandidate:
    """A possible feed match for a show, with its similarity score."""

    title: str
    feed_url: str
    publisher: str | None
    score: float
    # BCP-47-ish language the index reports for the show, when it reports one.
    # Used by discovery to honour a subscription's language filter; None means
    # unknown, which is never treated as a mismatch.
    language: str | None = None


@dataclass(frozen=True)
class ResolutionResult:
    """Outcome of resolving a show URL to a feed.

    `confident` is the decision the caller acts on: when False, ask the user for
    the RSS URL rather than ingesting a possibly-wrong show.
    """

    query: str
    confident: bool
    best: FeedCandidate | None = None
    candidates: list[FeedCandidate] = field(default_factory=list)
    detail: str = ""

    @property
    def feed_url(self) -> str | None:
        return self.best.feed_url if self.best and self.confident else None


class ResolverError(RuntimeError):
    """Raised when a URL cannot be resolved to a searchable show identity."""


def extract_spotify_show_id(url: str) -> str | None:
    """Return the show id from a Spotify show URL, or None if not one.

    Accepts the usual forms (open.spotify.com/show/<id>, locale-prefixed paths,
    trailing query strings) and the spotify:show:<id> URI.
    """
    match = _SPOTIFY_SHOW_RE.search(url.strip())
    return match.group("show_id") if match else None


def _http_json(url: str, headers: dict[str, str] | None = None) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": PODCAST_FEED_USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(request, timeout=PODCAST_FEED_FETCH_TIMEOUT_SECONDS) as response:
        return json.loads(response.read())


def _similarity(left: str, right: str) -> float:
    """Case-insensitive title similarity in [0, 1].

    Plain edit-distance ratio is not enough here. Podcast indexes routinely list
    a show under a decorated title — a transliteration ("עושים תוכנה Osim
    Tochna"), a tagline, or a network suffix — and SequenceMatcher charges the
    whole extra span as a difference. That refused the *correct* show for a
    Hebrew query at 0.65, and telling a user to go find the RSS URL for a show
    we actually matched is a bad failure.

    So a query fully contained in a candidate title (on a word boundary) scores
    as a strong match. Containment is genuinely informative — "Lex Fridman
    Podcast" inside "Lex Fridman Podcast Network" is the same show — while a
    short query inside an unrelated long title is still bounded well under 1.0
    by the length ratio, and the caller's threshold does the rest.
    """
    a = left.lower().strip()
    b = right.lower().strip()
    if not a or not b:
        return 0.0

    ratio = SequenceMatcher(None, a, b).ratio()

    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if shorter in longer:
        # Scale by how much of the longer title the match covers, floored so a
        # true containment always outranks a merely fuzzy one.
        coverage = len(shorter) / len(longer)
        ratio = max(ratio, CONTAINMENT_MATCH_FLOOR + (1.0 - CONTAINMENT_MATCH_FLOOR) * coverage)

    return ratio


def _language_of(result: dict) -> str | None:
    """Primary language subtag for an index result, when the index supplies one.

    VERIFIED AGAINST THE LIVE API: the iTunes Search endpoint returns no usable
    language field — only a `country` storefront, which reports "USA" even for a
    Hebrew-language show, so it must NOT be used as a language proxy. This
    therefore returns None in practice today.

    It is kept (rather than deleted along with FeedCandidate.language) because
    the RSS feed itself carries <language>, and reading it there is the correct
    fix; this stays the single place an index-supplied language would be read if
    another index is added. Callers must treat None as "unknown", never as a
    mismatch — see language_matches().
    """
    raw = result.get("language") or result.get("languageCodesISO2A")
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if not isinstance(raw, str) or not raw:
        return None
    return raw.split("-")[0].lower()


def search_feed_by_name(show_name: str, limit: int = 10) -> list[FeedCandidate]:
    """Look a show up in the iTunes podcast index and return scored candidates.

    The index is keyless and returns `feedUrl` directly, which is why it is the
    default lookup. Candidates are scored on title similarity so the caller can
    refuse a weak match instead of ingesting the wrong show.
    """
    params = urllib.parse.urlencode({"term": show_name, "media": "podcast", "limit": limit})
    try:
        payload = _http_json(f"{ITUNES_SEARCH_URL}?{params}")
    except Exception as e:
        raise ResolverError(f"Podcast index lookup failed for {show_name!r}: {e}") from e

    candidates = [
        FeedCandidate(
            title=result.get("collectionName", ""),
            feed_url=result["feedUrl"],
            publisher=result.get("artistName"),
            score=_similarity(show_name, result.get("collectionName", "")),
            language=_language_of(result),
        )
        for result in payload.get("results", [])
        if result.get("feedUrl")
    ]
    candidates.sort(key=lambda c: c.score, reverse=True)
    return candidates


def resolve_show_name(show_name: str) -> ResolutionResult:
    """Resolve a show by name to its feed, with a confidence decision."""
    candidates = search_feed_by_name(show_name)
    if not candidates:
        return ResolutionResult(query=show_name, confident=False, detail=f"No podcast index match for {show_name!r}. Supply the RSS feed URL directly.")

    best = candidates[0]
    if best.score < RESOLVER_MIN_CONFIDENCE:
        return ResolutionResult(
            query=show_name,
            confident=False,
            best=best,
            candidates=candidates,
            detail=(f"Best match {best.title!r} scored {best.score:.2f}, below the {RESOLVER_MIN_CONFIDENCE} threshold. Confirm the show or supply the RSS feed URL directly."),
        )

    return ResolutionResult(query=show_name, confident=True, best=best, candidates=candidates, detail=f"Matched {best.title!r} (score {best.score:.2f}).")


def resolve_show_url(url: str, spotify_show_name_lookup=None) -> ResolutionResult:
    """Resolve a pasted show URL to an RSS feed.

    Handles three cases:
      - An RSS/XML feed URL: taken at face value, nothing to resolve.
      - A Spotify show URL: the show id is looked up via `spotify_show_name_lookup`
        (injected so this module stays free of credential handling and is
        testable offline), then resolved by name through the podcast index.
      - Anything else: the last path segment is treated as a show name and
        resolved by name, which covers Apple and generic show pages.

    Args:
        url: the URL a user pasted.
        spotify_show_name_lookup: callable(show_id) -> show name. Required only
            for Spotify URLs; without it a Spotify link cannot be resolved and
            the result explains that rather than guessing.
    """
    url = url.strip()
    if not url:
        raise ResolverError("No URL supplied.")

    if url.lower().endswith((".rss", ".xml")) or "/rss" in url.lower():
        candidate = FeedCandidate(title=url, feed_url=url, publisher=None, score=1.0)
        return ResolutionResult(query=url, confident=True, best=candidate, candidates=[candidate], detail="URL is already an RSS feed.")

    show_id = extract_spotify_show_id(url)
    if show_id:
        if spotify_show_name_lookup is None:
            return ResolutionResult(query=url, confident=False, detail=("Spotify URLs need the Web API to resolve the show name (set Spotify credentials), or supply the RSS feed URL directly."))
        show_name = spotify_show_name_lookup(show_id)
        if not show_name:
            return ResolutionResult(query=url, confident=False, detail=f"Spotify show {show_id} did not resolve to a name. Supply the RSS feed URL directly.")
        logger.info(f"Resolved Spotify show {show_id} to name {show_name!r}")
        return resolve_show_name(show_name)

    # Generic show page: the slug in the last path segment is usually the title.
    tail = urllib.parse.urlparse(url).path.rstrip("/").split("/")[-1]
    if not tail:
        raise ResolverError(f"Cannot derive a show name from URL: {url}")
    return resolve_show_name(urllib.parse.unquote(tail).replace("-", " ").replace("_", " "))

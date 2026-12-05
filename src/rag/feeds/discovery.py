"""
Topic-driven show discovery.

A topic subscription is a standing "find me shows about X" instruction. A sweep
searches podcast indexes for it and files what it finds as PENDING catalog rows.

Nothing is transcribed here. Discovery only proposes; a human approves. That
separation is the whole cost model — an unbounded discovery feed that ingested
what it found would queue hundreds of transcriptions unattended.

Topics are data, not constants: "AI" is a row in `topic_subscriptions`, so the
platform can accumulate knowledge on any topic without a code change. Languages
are a filter on that row, and an empty filter means every language — worldwide
discovery is the default, not a special case.
"""

import logging
import re
import unicodedata
from dataclasses import dataclass

from constants import (
    DISCOVERY_MIN_CANDIDATE_SCORE,
    MCP_PODCAST_SLUG_MAX_LENGTH,
    PodcastSourceOrigin,
    PodcastStatus,
)
from custom_types.field_keys import PodcastCatalogKeys, TopicSubscriptionKeys
from rag.feeds.resolver import FeedCandidate, search_feed_by_name
from rag.feeds.rss_client import _fetch, parse_feed_language

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DiscoveredShow:
    """A candidate show found by a sweep, not yet catalogued."""

    slug: str
    title: str
    feed_url: str
    publisher: str | None
    score: float
    topic: str


def slugify_show_title(title: str) -> str:
    """Derive an ASCII kebab-case slug from a show title.

    ASCII-only because the slug is a filesystem path segment and an MCP filter
    value. Bounded by the same length the MCP tool boundary enforces so a slug
    minted here can never be rejected downstream.
    """
    ascii_only = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_only.lower()).strip("-")[:MCP_PODCAST_SLUG_MAX_LENGTH]


def _feed_language(feed_url: str) -> str | None:
    """Read a show's declared language from its feed. None if unavailable.

    Fail-soft: an unreachable feed yields None, which the caller treats as
    unknown rather than as a mismatch.
    """
    try:
        with _fetch(feed_url) as response:
            return parse_feed_language(response.read())
    except Exception as e:
        logger.debug(f"Could not read feed language from {feed_url}: {e}")
        return None


def _dedupe_by_feed(candidates: list[FeedCandidate]) -> list[FeedCandidate]:
    """Collapse candidates sharing a feed URL, keeping the best-scoring one.

    The same show surfaces under several query phrasings, and filing it twice
    would put duplicate rows in the approval queue.
    """
    best: dict[str, FeedCandidate] = {}
    for candidate in candidates:
        existing = best.get(candidate.feed_url)
        if existing is None or candidate.score > existing.score:
            best[candidate.feed_url] = candidate
    return sorted(best.values(), key=lambda c: c.score, reverse=True)


def sweep_topic(subscription: dict) -> list[DiscoveredShow]:
    """Search the indexes for one subscription and return scored candidates.

    A failing query is logged and skipped rather than raised: one bad index
    response must not lose the other queries' results.
    """
    topic = subscription[TopicSubscriptionKeys.TOPIC]
    queries = subscription.get(TopicSubscriptionKeys.QUERIES) or [topic]
    limit = subscription.get(TopicSubscriptionKeys.MAX_CANDIDATES_PER_SWEEP) or 10
    # Empty means every language. Worldwide discovery is the default here, not a
    # special case, so a subscription only narrows if it explicitly asks to.
    languages = {lang.lower() for lang in (subscription.get(TopicSubscriptionKeys.LANGUAGES) or [])}

    found: list[FeedCandidate] = []
    for query in queries:
        try:
            found.extend(search_feed_by_name(query))
        except Exception as e:
            logger.warning(f"Discovery query failed: topic={topic!r}, query={query!r}: {e}")

    discovered: list[DiscoveredShow] = []
    for candidate in _dedupe_by_feed(found):
        # A very weak match is noise in the approval queue, so it never gets
        # filed. This threshold is lower than the resolver's: discovery is
        # proposing for review, not deciding what to ingest.
        if candidate.score < DISCOVERY_MIN_CANDIDATE_SCORE:
            continue
        # Language filtering reads the FEED, not the index: the index supplies
        # no usable language (its `country` field says "USA" even for a Hebrew
        # show), whereas the feed declares <language>. Costs one extra fetch per
        # candidate, so it only runs when a subscription actually filters.
        if languages:
            language = candidate.language or _feed_language(candidate.feed_url)
            # Unknown is NOT a mismatch: dropping a correctly-matched show for
            # missing metadata is worse than showing it to a human for review.
            if language and language not in languages:
                continue
        slug = slugify_show_title(candidate.title)
        if not slug:
            logger.debug(f"Skipping discovered show with no derivable slug: {candidate.title!r}")
            continue
        discovered.append(
            DiscoveredShow(
                slug=slug,
                title=candidate.title,
                feed_url=candidate.feed_url,
                publisher=candidate.publisher,
                score=candidate.score,
                topic=topic,
            )
        )
        if len(discovered) >= limit:
            break

    logger.info(f"Discovery sweep: topic={topic!r} produced {len(discovered)} candidate(s)")
    return discovered


async def file_candidates(catalog, discovered: list[DiscoveredShow]) -> int:
    """Write candidates to the catalog as PENDING rows. Returns how many are new.

    Already-catalogued shows are left completely alone — status is $setOnInsert,
    so re-discovering an approved show cannot re-gate it, and a show a human
    already rejected is not resurrected as a fresh proposal every sweep.
    """
    filed = 0
    for show in discovered:
        existing = await catalog.get_by_slug(show.slug)
        if existing is not None:
            logger.debug(f"Discovered show already catalogued: slug={show.slug}, status={existing.get(PodcastCatalogKeys.STATUS)}")
            continue

        await catalog.upsert_podcast(
            slug=show.slug,
            title=show.title,
            description=show.publisher or show.title,
            feed_url=show.feed_url,
            topics=[show.topic],
            status=PodcastStatus.PENDING,
            origin=PodcastSourceOrigin.DISCOVERED,
        )
        filed += 1

    if filed:
        logger.info(f"Discovery filed {filed} new show(s) for approval")
    return filed

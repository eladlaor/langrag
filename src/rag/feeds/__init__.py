"""
Podcast feed layer: RSS parsing, episode sync, and show-URL resolution.

This is what lets the service fetch its own audio — discovering new episodes of
catalogued shows on a schedule, and resolving a pasted show URL to the RSS feed
behind it — rather than depending on a human running the /extract-podcasts
skill by hand.
"""

from rag.feeds.discovery import DiscoveredShow, file_candidates, slugify_show_title, sweep_topic
from rag.feeds.episode_sync import SyncResult, episode_filename, slugify_title, sync_episodes
from rag.feeds.resolver import (
    FeedCandidate,
    ResolutionResult,
    ResolverError,
    extract_spotify_show_id,
    resolve_show_name,
    resolve_show_url,
    search_feed_by_name,
)
from rag.feeds.rss_client import FeedEpisode, FeedError, fetch_feed, parse_feed

__all__ = [
    "DiscoveredShow",
    "FeedCandidate",
    "FeedEpisode",
    "FeedError",
    "ResolutionResult",
    "ResolverError",
    "SyncResult",
    "episode_filename",
    "file_candidates",
    "slugify_show_title",
    "sweep_topic",
    "extract_spotify_show_id",
    "fetch_feed",
    "parse_feed",
    "resolve_show_name",
    "resolve_show_url",
    "search_feed_by_name",
    "slugify_title",
    "sync_episodes",
]

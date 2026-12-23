"""
Application Configuration using Pydantic Settings

This module provides centralized configuration management for the LangRAG application.
All configurable values (environment variables, runtime settings) should be defined here.

Priority (highest to lowest):
1. Environment variables
2. .env file
3. Default values defined here

Usage:
    from config import load_environment, get_settings

    # Call once at startup, before other imports
    load_environment()

    # Then use settings
    settings = get_settings()
    model = settings.llm.default_model
"""

import os
from functools import lru_cache

from dotenv import load_dotenv
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from constants import ANTHROPIC_LLM_PROVIDER, APP_VERSION, CookieSameSite, DEFAULT_LLM_PROVIDER, ENV_BOOTSTRAP_ADMIN_EMAIL, ENV_BOOTSTRAP_ADMIN_PASSWORD, GEMINI_LLM_PROVIDER, PODCAST_CONSUMER_MCP_URL_DEFAULT, SimilarityThreshold, VisionDescribeScope


# ============================================================================
# ENVIRONMENT LOADING
# ============================================================================

_environment_loaded = False


def load_environment() -> None:
    """
    Load environment variables with proper fallback chain.

    Priority:
        1. ENV_FILE env var (explicit path)
        2. .env (production default)
        3. .env.dev (development fallback)
        4. System environment variables (Docker/containerized)

    Call this once at application startup, before importing other modules
    that depend on environment variables.

    Raises:
        RuntimeError: If ENV_FILE is specified but the file doesn't exist.
    """
    global _environment_loaded

    if _environment_loaded:
        return

    env_file = os.getenv("ENV_FILE")

    if env_file:
        # Explicit path provided
        if not os.path.exists(env_file):
            raise RuntimeError(f"ENV_FILE specified but not found: {env_file}")
        load_dotenv(env_file)
        _environment_loaded = True
        return

    # Auto-detect: prefer .env (production), fallback to .env.dev (development)
    for candidate in [".env", ".env.dev"]:
        if os.path.exists(candidate):
            load_dotenv(candidate)
            _environment_loaded = True
            return

    # No .env file found - rely on system environment variables (e.g., Docker)
    # This is valid in containerized environments
    _environment_loaded = True


# ============================================================================
# LLM CONFIGURATION
# ============================================================================


class LLMSettings(BaseSettings):
    """LLM model and parameter configuration.

    Provider selection is controlled by the `provider` field (env: LLM_PROVIDER).
    Each provider has its own model mapping. Helper methods return the correct
    model for the active provider.
    """

    # Provider selection
    provider: str = Field(default="openai", description="LLM provider: openai, anthropic, gemini")

    # =========================================================================
    # OpenAI models
    # =========================================================================
    openai_default_model: str = Field(default="gpt-4.1", description="OpenAI default model for structured output and complex tasks")
    openai_mini_model: str = Field(default="gpt-4.1-mini", description="OpenAI lightweight model for simple text generation")
    openai_ranking_model: str = Field(default="gpt-4o", description="OpenAI model used for discussion ranking")

    # =========================================================================
    # Anthropic models
    # =========================================================================
    anthropic_default_model: str = Field(default="claude-sonnet-4-6", description="Anthropic default model for structured output and complex tasks")
    anthropic_mini_model: str = Field(default="claude-haiku-4-5-20251001", description="Anthropic lightweight model for simple text generation")
    anthropic_ranking_model: str = Field(default="claude-sonnet-4-6", description="Anthropic model used for discussion ranking")
    anthropic_max_tokens: int = Field(default=16384, description="Max tokens for Anthropic responses")

    # =========================================================================
    # Gemini models
    # =========================================================================
    gemini_default_model: str = Field(default="gemini-2.5-flash", description="Gemini default model for structured output and complex tasks")
    gemini_mini_model: str = Field(default="gemini-2.5-flash", description="Gemini lightweight model for simple text generation")
    gemini_ranking_model: str = Field(default="gemini-2.5-flash", description="Gemini model used for discussion ranking")

    # =========================================================================
    # Shared temperature settings (provider-agnostic)
    # =========================================================================
    temperature_json: float = Field(default=0.2, description="Temperature for structured JSON output (lower = more deterministic)")
    temperature_simple: float = Field(default=0.3, description="Temperature for simple text generation")
    temperature_ranking: float = Field(default=0.3, description="Temperature for ranking analysis")
    temperature_link_enricher: float = Field(default=0.2, description="Temperature for link enrichment")
    temperature_web_search: float = Field(default=0.0, description="Temperature for web search (deterministic)")
    temperature_translation: float = Field(default=0.3, description="Temperature for translation tasks")
    temperature_discussion_separation: float = Field(default=0.2, description="Temperature for discussion separation")

    # =========================================================================
    # Client request timeout (provider-agnostic)
    # =========================================================================
    # The OpenAI/Anthropic SDKs default to a very long timeout (up to ~10 min),
    # which lets a hung upstream call block a request slot far too long for the
    # interactive RAG/agent paths. Cap it explicitly.
    request_timeout_seconds: float = Field(default=120.0, description="HTTP request timeout (seconds) applied to the AsyncOpenAI and AsyncAnthropic clients. Bounds how long a hung upstream LLM call can block a request slot.")

    # Upper bound on the estimated input-token size of a generation prompt
    # (system + examples + serialized discussions). When the assembled prompt is
    # estimated to exceed this, the builder fails fast with a descriptive error
    # rather than letting the call hit the provider's context-length limit and
    # then burn the full retry budget on a guaranteed failure. Generous default;
    # tune per the smallest model actually used for generation.
    max_prompt_input_tokens: int = Field(default=180000, description="Fail-fast ceiling on estimated prompt input tokens for newsletter generation, to pre-empt context-length errors and wasted retries.")

    model_config = SettingsConfigDict(env_prefix="LLM_")

    # =========================================================================
    # Provider-aware model accessors
    # =========================================================================

    @property
    def default_model(self) -> str:
        """Return the default model for the configured provider."""
        return self._get_model_for_provider("default")

    @property
    def default_model_mini(self) -> str:
        """Return the lightweight model for the configured provider."""
        return self._get_model_for_provider("mini")

    @property
    def ranking_model(self) -> str:
        """Return the ranking model for the configured provider."""
        return self._get_model_for_provider("ranking")

    @property
    def link_enricher_model(self) -> str:
        """Return the link enricher model (uses ranking model tier)."""
        return self._get_model_for_provider("ranking")

    @property
    def web_search_model(self) -> str:
        """Return the web search model (uses ranking model tier)."""
        return self._get_model_for_provider("ranking")

    @property
    def merger_model(self) -> str:
        """Return the merger model (uses default model tier)."""
        return self._get_model_for_provider("default")

    @property
    def merger_model_mini(self) -> str:
        """Return the lightweight merger model."""
        return self._get_model_for_provider("mini")

    def _get_model_for_provider(self, tier: str) -> str:
        """Return the model name for a given tier and the active provider.

        Args:
            tier: Model tier — 'default', 'mini', or 'ranking'

        Returns:
            Model identifier string
        """
        model_map = {
            DEFAULT_LLM_PROVIDER: {
                "default": self.openai_default_model,
                "mini": self.openai_mini_model,
                "ranking": self.openai_ranking_model,
            },
            ANTHROPIC_LLM_PROVIDER: {
                "default": self.anthropic_default_model,
                "mini": self.anthropic_mini_model,
                "ranking": self.anthropic_ranking_model,
            },
            GEMINI_LLM_PROVIDER: {
                "default": self.gemini_default_model,
                "mini": self.gemini_mini_model,
                "ranking": self.gemini_ranking_model,
            },
        }
        provider_models = model_map.get(self.provider)
        if not provider_models:
            raise ValueError(f"Unknown LLM provider '{self.provider}'. Available: {list(model_map.keys())}")
        return provider_models[tier]


# ============================================================================
# EMBEDDING CONFIGURATION
# ============================================================================


class EmbeddingSettings(BaseSettings):
    """Embedding model and parameter configuration."""

    default_model: str = Field(default="text-embedding-3-large", description="Default embedding model. text-embedding-3-large (3072 dims) is used so the dense, jargon-heavy corpus separates near-duplicate concepts better than 3-small (1536); also unifies discussion + rag_chunks embeddings on one model/dim so a single query embedding can search both.")
    max_text_length: int = Field(default=8000, description="Maximum text length for embedding")
    batch_size: int = Field(default=100, description="Batch size for embedding multiple texts")
    discussion_batch_size: int = Field(default=50, description="Batch size for embedding discussions")
    # text-embedding-3-* models accept an optional `dimensions` parameter that
    # truncates the output vector via Matryoshka. Lets us A/B smaller dims
    # (e.g. 512, 768) without swapping models. Set to 3072 (3-large native) so
    # discussions and rag_chunks share one dimension. Existing vectors ARE NOT
    # re-embedded when this changes; switching requires a full re-ingest +
    # vector-index rebuild because the index stores numDimensions at build time
    # and HNSW comparisons require dim equality (see migration scripts).
    output_dimensions: int | None = Field(default=3072, description="OpenAI 'dimensions' override. 3072 = text-embedding-3-large native. Must match the vector index's numDimensions or queries fail; changing it requires a re-embed + index rebuild.")

    model_config = SettingsConfigDict(env_prefix="EMBEDDING_")


class RAGEmbeddingSettings(BaseSettings):
    """RAG-specific embedding model overrides for A/B testing.

    Separate from EmbeddingSettings so the discussion-embedding path
    (`utils.embedding.openai_embedder.OpenAIEmbedder`) used outside RAG is
    not implicitly retuned. When `model` is left at the default, the RAG
    ingestion/retrieval paths use `EmbeddingSettings.default_model` for
    backward compatibility.
    """

    model: str | None = Field(default=None, description="Override embedding model for RAG ingestion/retrieval. Defaults to embedding.default_model.")
    dimensions: int | None = Field(default=None, description="Override OpenAI 'dimensions' for RAG embeddings. Defaults to embedding.output_dimensions.")

    model_config = SettingsConfigDict(env_prefix="RAG_EMBEDDING_")


# ============================================================================
# DATABASE CONFIGURATION
# ============================================================================


class DatabaseSettings(BaseSettings):
    """MongoDB connection configuration."""

    host: str = Field(default="localhost", description="MongoDB host")
    port: str = Field(default="27017", description="MongoDB port")
    database: str = Field(default="langrag", description="Database name")
    username: str = Field(default="", description="MongoDB username")
    password: str = Field(default="", description="MongoDB password")
    uri: str | None = Field(default=None, description="Full MongoDB URI (overrides host/port if set)")

    # Connection pool settings
    max_pool_size: int = Field(default=50, description="Maximum connection pool size")
    min_pool_size: int = Field(default=10, description="Minimum connection pool size")
    server_selection_timeout_ms: int = Field(default=5000, description="Server selection timeout in milliseconds")

    # Vector index settings
    vector_index_dimension: int = Field(default=1536, description="Dimension for vector indexes (must match embedding model)")

    # MongoDB-Only Migration Feature Flags
    # These flags enable phased migration from file-based to MongoDB-only persistence
    enable_file_outputs: bool = Field(default=False, description="Generate output files (rollback flag for Phase 1)")
    use_file_based_history: bool = Field(default=False, description="Use file-based history loader instead of MongoDB (rollback flag for Phase 2)")
    enable_file_cache: bool = Field(default=False, description="Use file-based extraction cache instead of MongoDB (rollback flag for Phase 3)")
    enable_room_id_file_cache: bool = Field(default=True, description="Use file-based room ID cache as fallback when MongoDB cache misses")
    legacy_file_path_support: bool = Field(default=False, description="Keep file path fields in state schemas (rollback flag for Phase 4)")

    # MongoDB-specific configuration
    extraction_cache_ttl_days: int = Field(default=30, description="Extraction cache expiration in days")
    translation_cache_ttl_days: int = Field(default=30, description="Translation cache expiration in days")
    newsletter_history_limit: int = Field(default=10, description="Maximum newsletters for anti-repetition context")
    query_timeout_ms: int = Field(default=5000, description="MongoDB query timeout in milliseconds")

    model_config = SettingsConfigDict(env_prefix="MONGODB_")


# ============================================================================
# CHECKPOINTER CONFIGURATION
# ============================================================================


class CheckpointerSettings(BaseSettings):
    """LangGraph checkpoint persistence configuration (MongoDB-backed)."""

    db_name: str | None = Field(default=None, description="MongoDB database name for checkpoints. None = use the main app database.")
    checkpoint_collection: str = Field(default="checkpoints", description="Collection name for checkpoint documents.")
    writes_collection: str = Field(default="checkpoint_writes", description="Collection name for intermediate writes.")
    # TTL bounds the working set of the durable checkpoint collections (checkpoints +
    # checkpoint_writes), which otherwise grow unbounded (one checkpoint per super-step,
    # N pending-write docs per parallel fan-out). 7 days by default.
    #
    # SAFETY: TTL MUST stay well above the longest legitimate paused HITL run, or a
    # human-in-the-loop run could have its checkpoint reaped mid-pause and become
    # unresumable. Anchor: CHECKPOINTER_TTL_SECONDS >> hitl_selection_timeout_minutes * 60.
    # If HITL can pause indefinitely, raise this generously rather than tighten it.
    ttl_seconds: int | None = Field(default=604800, description="TTL for checkpoint documents in seconds (default 7 days). MUST exceed the longest paused HITL run. None = never expire.")

    model_config = SettingsConfigDict(env_prefix="CHECKPOINTER_")


class AgentSettings(BaseSettings):
    """Agentic chatbot runtime configuration (v1.13.0+)."""

    enabled: bool = Field(default=False, description="Feature flag: when False, /api/agent/* routes are not mounted.")
    agent_model: str = Field(default="claude-sonnet-4-6", description="Chat model identifier for the agent node (tool-calling loop).")
    memory_model: str = Field(default="claude-opus-4-7", description="Chat model identifier for the memory extractor + summarizer.")
    max_tool_calls_per_turn: int = Field(default=12, description="Hard ceiling on tool invocations within a single agent turn.")
    summarize_threshold: int = Field(default=30, description="Trigger conversation summarization when len(messages) exceeds this.")
    summarize_keep_recent: int = Field(default=12, description="How many recent messages to keep verbatim after summarization.")
    importance_threshold: float = Field(default=0.4, description="Memories below this extractor-assigned importance are dropped.")
    memory_top_k: int = Field(default=6, description="Top-K memories injected into the agent prompt per turn.")
    memory_search_num_candidates_multiplier: int = Field(default=15, ge=1, description="Multiplier applied to top_k to derive $vectorSearch numCandidates for the hybrid ($rankFusion) agent-memory retrieval path. Mirrors the RAG retrieval knob (default 15) to widen the HNSW candidate pool for recall.")

    model_config = SettingsConfigDict(env_prefix="AGENT_")


# ============================================================================
# API CONFIGURATION
# ============================================================================


class APISettings(BaseSettings):
    """FastAPI and HTTP configuration."""

    host: str = Field(default="::", description="FastAPI host")
    port: int = Field(default=8000, description="FastAPI port")

    # CORS settings
    cors_allowed_origins: list[str] = Field(default=["http://localhost:3000", "http://localhost:3001"], description="Allowed CORS origins")

    # Rate limiting
    rate_limit_storage_uri: str = Field(default="", description="Shared storage backend for rate-limit counters (e.g. redis://host:6379). Empty = in-memory per-process (correct for a single uvicorn worker). MUST be set to a shared store if you run more than one worker or replica, otherwise each process keeps its own counter and the effective limit becomes N× the configured value.")

    # Real-client-IP resolution for per-IP rate limiting. Behind nginx/Cloudflare
    # the raw peer address is the proxy's IP (so the per-IP limit collapses to a
    # single global bucket) and X-Forwarded-For is spoofable unless it is only
    # trusted from a known proxy. See _client_ip in api/rate_limiting.py.
    cloudflare_authoritative: bool = Field(default=False, description="When true, trust the CF-Connecting-IP header set by Cloudflare as the authoritative client IP for per-IP rate limiting. Only enable when Cloudflare is the sole ingress (it strips client-supplied CF-Connecting-IP), otherwise a client can spoof it. Env: API_CLOUDFLARE_AUTHORITATIVE.")
    trusted_proxy_ips: list[str] = Field(default=[], description="Peer IPs (the immediate TCP peer, e.g. the local nginx) trusted to have set X-Forwarded-For. Only when the peer is in this allowlist is the leftmost XFF entry used as the client IP; otherwise the raw peer address is used. Empty = never trust XFF (dev/no-proxy: use the peer address directly). Env: API_TRUSTED_PROXY_IPS.")

    # SSE streaming settings
    keepalive_interval_seconds: int = Field(default=15, description="SSE keepalive interval in seconds")
    min_event_timeout_seconds: float = Field(default=0.5, description="Minimum event timeout for SSE streaming")

    # Pagination defaults
    runs_limit_default: int = Field(default=50, description="Default limit for runs list")
    runs_limit_max: int = Field(default=200, description="Maximum limit for runs list")
    discussions_limit_default: int = Field(default=100, description="Default limit for discussions list")
    discussions_limit_max: int = Field(default=500, description="Maximum limit for discussions list")
    analytics_limit_default: int = Field(default=20, description="Default limit for analytics")
    analytics_limit_max: int = Field(default=100, description="Maximum limit for analytics")

    model_config = SettingsConfigDict(env_prefix="API_")


# ============================================================================
# BEEPER/MATRIX CONFIGURATION
# ============================================================================


class BeeperSettings(BaseSettings):
    """Beeper/Matrix extraction configuration."""

    base_url: str = Field(default="https://matrix.beeper.com", description="Beeper Matrix homeserver URL")
    matrix_sync_timeout_ms: int = Field(default=30000, description="Matrix sync timeout in milliseconds")
    message_batch_size: int = Field(default=100, description="Batch size for message fetching")
    process_timeout_seconds: int = Field(default=600, description="Timeout for extraction process in seconds")
    async_sleep_delay_seconds: float = Field(default=0.2, description="Delay between async operations")

    model_config = SettingsConfigDict(env_prefix="BEEPER_")


# ============================================================================
# PROCESSING CONFIGURATION
# ============================================================================


class ProcessingSettings(BaseSettings):
    """Message processing and batch configuration."""

    # Batch sizes
    translation_batch_size: int = Field(default=100, description="Batch size for translation")
    chunk_size_processing: int = Field(default=1000, description="Chunk size for message processing")

    # Text limits
    large_message_threshold: int = Field(default=500, description="Character threshold for large messages")
    debug_response_preview_length: int = Field(default=500, description="Length of response preview in debug logs")
    debug_response_preview_length_short: int = Field(default=200, description="Short length of response preview in debug logs")
    link_context_snippet_length: int = Field(default=200, description="Length of context snippet for links")
    nutshell_snippet_length: int = Field(default=50, description="Length of nutshell snippet")
    nutshell_truncate_length: int = Field(default=200, description="Truncation length for nutshell")
    title_preview_length: int = Field(default=30, description="Length of title preview")

    # LinkedIn limits
    linkedin_content_max_length: int = Field(default=2997, description="Maximum length for LinkedIn content")

    # Cache settings
    cache_key_hash_length: int = Field(default=16, description="Length of hash for cache keys")

    # Sender ID offset
    sender_id_start_offset: int = Field(default=1000, description="Starting offset for sender IDs")

    model_config = SettingsConfigDict(env_prefix="PROCESSING_")


# ============================================================================
# SLM ENRICHMENT CONFIGURATION
# ============================================================================


class SLMEnrichmentSettings(BaseSettings):
    """SLM multi-label enrichment configuration for discussion messages.

    Uses the chat-message-tagger-deberta-v3 model to add 15 semantic labels
    to each message before discussion ranking.
    """

    enabled: bool = Field(default=False, description="Enable SLM-based message enrichment. Set to true to activate.")
    model_name: str = Field(default="eladlaor/chat-message-tagger-deberta-v3", description="HuggingFace model name for multi-label enrichment")
    batch_size: int = Field(default=32, description="Inference batch size for enrichment")
    max_length: int = Field(default=256, description="Max token sequence length for enrichment model")

    model_config = SettingsConfigDict(env_prefix="SLM_ENRICHMENT_")


# ============================================================================
# VISION (IMAGE UNDERSTANDING) CONFIGURATION
# ============================================================================


class VisionSettings(BaseSettings):
    """Vision LLM configuration for image understanding in WhatsApp messages."""

    enabled: bool = Field(default=False, description="Master toggle for image extraction and vision description")
    provider: str = Field(default="openai", description="Vision LLM provider")
    model: str = Field(default="gpt-4.1-mini", description="Vision model for image description")
    max_images_per_chat: int = Field(default=50, description="Maximum images to process per chat")
    max_image_size_bytes: int = Field(default=10_485_760, description="Maximum image size in bytes (10MB)")
    description_max_tokens: int = Field(default=300, description="Max tokens for vision description response")
    temperature: float = Field(default=0.2, description="Temperature for vision description")
    download_timeout_seconds: int = Field(default=30, description="Timeout for image download")
    download_concurrency: int = Field(default=5, description="Max parallel image downloads")
    cache_ttl_days: int = Field(default=30, description="Vision description cache TTL in days")
    describe_scope: VisionDescribeScope = Field(default=VisionDescribeScope.ALL, description="Which images to describe: 'all' or 'featured_only'")
    media_base_dir: str = Field(default="data/media/images", description="Base directory for persistent media storage")

    model_config = SettingsConfigDict(env_prefix="VISION_")


# ============================================================================
# RANKING CONFIGURATION
# ============================================================================


class RankingSettings(BaseSettings):
    """Discussion ranking configuration."""

    default_top_k_discussions: int = Field(default=5, description="Default number of top discussions to feature")
    default_previous_newsletters_to_consider: int = Field(default=8, description="Default number of previous newsletters to load for anti-repetition. Set to 0 to disable anti-repetition.")
    default_similarity_threshold: str = Field(default=SimilarityThreshold.MODERATE, description="Default similarity threshold for merging")
    max_discussions_per_merge: int = Field(default=5, description="Maximum discussions per merge group")

    # MMR Diversity Settings
    enable_mmr_diversity: bool = Field(default=True, description="Enable MMR (Maximal Marginal Relevance) diversity reranking. When enabled, top-K discussions are selected to balance quality and diversity, preventing redundant discussions about the same topic.")
    mmr_lambda: float = Field(default=0.7, ge=0.0, le=1.0, description="MMR diversity weight parameter (0-1). Higher values favor quality, lower favor diversity. 0.7 (default) = 70% quality, 30% diversity. 1.0 = pure quality (disable diversity). 0.5 = equal weight.")

    model_config = SettingsConfigDict(env_prefix="RANKING_")


# ============================================================================
# RAG (RETRIEVAL-AUGMENTED GENERATION) CONFIGURATION
# ============================================================================


class RAGSettings(BaseSettings):
    """RAG retrieval, chunking, transcription, and generation configuration."""

    # Retrieval
    vector_search_top_k: int = Field(default=20, description="Top-K candidates from vector search before reranking")
    vector_search_num_candidates_multiplier: int = Field(default=15, ge=1, description="Multiplier applied to top_k to derive $vectorSearch numCandidates for both the vector-only and hybrid ($rankFusion) RAG retrieval paths. Bumped from 10 -> 15 to widen the HNSW candidate pool and improve recall at the cost of a small extra mongot scan.")
    rerank_top_k: int = Field(default=5, description="Top-K chunks after reranking for context window")
    hybrid_enabled: bool = Field(default=True, description="When true, retrieve via MongoDB 8.1+ $rankFusion (server-side RRF over vector + lexical) instead of vector-only search. Requires the lexical Atlas Search index 'rag_chunks_lexical' to be built (created automatically on startup by ensure_indexes()). Set false on MongoDB 8.0 clusters (e.g. Atlas M0), which reject $rankFusion. Env: RAG_HYBRID_ENABLED.")
    min_similarity_score: float = Field(default=0.5, description="Minimum NORMALIZED Atlas vectorSearchScore (1+cosine)/2, in [0,1], NOT raw cosine. Compared directly against $meta:'vectorSearchScore' by both the vector-only and hybrid retrieval paths. With text-embedding-3-small, normalized question->passage scores cluster in the 0.5-0.75 range; values >=0.7 starve retrieval. Override per deployment.")
    min_answer_evidence_score: float = Field(default=0.0, ge=0.0, le=1.0, description="Answer evidence gate: minimum absolute evidence_score (normalized vector cosine, same scale as min_similarity_score) the BEST retrieved chunk must reach before an LLM answer is generated; below it every generation surface refuses. 0.0 disables. Must exceed min_similarity_score to have effect; tune per deployment.")
    max_conversation_history: int = Field(default=10, description="Maximum number of previous messages to include as conversation context")

    # MMR Diversity Settings (server default; overridable per user and per request)
    mmr_lambda: float = Field(default=0.7, ge=0.0, le=1.0, description="RAG MMR diversity weight (0-1). Higher favors relevance, lower favors diversity. 1.0 = pure relevance (no diversity rerank). Server default; overridable per user and per request.")
    enable_mmr_diversity: bool = Field(default=True, description="When false, RAG retrieval skips MMR and returns fused top-k by relevance (equivalent to lambda=1.0).")
    include_raw_messages_default: bool = Field(default=False, description="Default for parent-document retrieval (D10): when true, retrieval expands selected chunks to the raw underlying messages via $lookup and injects them as a primary-sources context section. The agent can override per call; this is the fallback when no explicit value is passed.")
    default_retrieval_window_days: int = Field(default=30, ge=0, description="Soft default date window for retrieval: when a caller passes NO date_start, retrieval defaults to now - this many days (community discourse moves fast, so recent content is the sensible default). An explicit date_start always overrides it (including older). 0 disables the default (unbounded search).")
    parent_messages_per_chunk_cap: int = Field(default=40, ge=1, description="Max raw messages injected per chunk during parent-document expansion. Guards prompt size; truncation is logged, never silent.")

    # Podcast chunking
    podcast_chunk_size: int = Field(default=1000, description="Target chunk size in characters for podcast transcripts")
    podcast_chunk_overlap: int = Field(default=200, description="Character overlap between consecutive podcast chunks")

    # Newsletter chunking (Plan B)
    newsletter_chunk_size: int = Field(default=1500, description="Target chunk size in characters for newsletter content")
    newsletter_chunk_overlap: int = Field(default=300, description="Character overlap between consecutive newsletter chunks")

    # Chat-discussion chunking (ChatMessageSource: raw community discussions)
    chat_chunk_size: int = Field(default=1500, description="Target chunk size in characters for chat discussion transcripts")
    chat_chunk_overlap: int = Field(default=200, description="Character overlap (trailing whole messages) between consecutive chat discussion chunks")
    chat_ingest_min_ranking_score: float = Field(default=0.0, ge=0.0, le=10.0, description="Default minimum discussion ranking_score (0-10) required for a discussion to be ingested into the RAG corpus; 0 ingests every ranked discussion. Overridable per ingest request.")

    # Podcast feed polling (per-show RSS watch for new episodes)
    feed_polling_enabled: bool = Field(default=False, description="Poll each ingestible show's RSS feed for new episodes. Default OFF: enabling it makes the service download audio on its own, which implies transcription cost.")
    feed_poll_interval_hours: int = Field(default=6, description="How often each show's feed is polled. Podcasts publish weekly at most, so this is about latency to a new episode, not keeping up.")
    feed_poll_max_episodes: int = Field(default=5, description="Max new episodes downloaded per poll per show. Bounds a first poll against a long back catalogue, where every episode implies a transcription.")

    # Episode transcribe-and-ingest worker
    podcast_worker_enabled: bool = Field(default=False, description="Drain the episode ingestion queue in-process. Default OFF: transcription is CPU-heavy (roughly 1-3x audio duration) and should be switched on deliberately.")
    podcast_worker_poll_interval_seconds: int = Field(default=30, description="How long the worker waits before re-checking an empty queue.")
    podcast_job_max_attempts: int = Field(default=3, description="Attempts before an episode is failed terminally, so a permanently broken file cannot cycle through the queue forever.")

    # Transcription
    transcription_provider: str = Field(default="openai", description="Transcription provider for episodes with no transcript on disk: 'openai' (Whisper API) or 'local' (pre-computed speaker-diarized transcripts under data/{slug}/podcasts/transcripts/, produced by the extract-podcasts pipeline; fail-fast if missing). An episode whose transcripts/<audio-stem>/segments.json already exists (a publisher SRT stored by episode sync, or offline ASR output) always uses it, whatever this is set to.")
    local_transcripts_dir: str = Field(default="data/langtalks/podcasts/transcripts", description="Default (LangTalks) directory holding pre-computed per-episode transcript folders (segments.json + turns.json) for the 'local' transcription provider. Used only as the provider's standalone default; multi-show ingestion goes through PodcastSource, which builds a per-slug LocalTranscriptsProvider pointing at data/{slug}/podcasts/transcripts so non-langtalks shows resolve their own transcripts.")
    local_transcripts_language: str = Field(default="he", description="Language code stamped on transcripts loaded by the 'local' transcription provider")
    whisper_model: str = Field(default="whisper-1", description="OpenAI Whisper model name")
    local_whisper_url: str = Field(default="http://whisper:9000", description="Local Whisper Docker service URL")

    # Generation
    rag_llm_provider: str = Field(default="openai", description="LLM provider for RAG answer generation")
    rag_llm_model: str = Field(default="gpt-4.1", description="LLM model for RAG answer generation")

    # Freshness ("AI info melts like ice cream") — flag answers when retrieved
    # content is older than this threshold so the model can warn the reader.
    freshness_warning_days: int = Field(default=60, description="If the newest retrieved chunk is older than this many days, warn the user that the answer may be stale. Set to 0 to disable.")

    # Public API authentication and rate limiting (langrag.ai bring-up)
    auth_enabled: bool = Field(default=False, description="Require an API key on /api/v1/rag/* endpoints. Disabled by default for local dev; MUST be true in production.")
    api_key_pepper: str = Field(default="", description="Server-side pepper appended before hashing API keys. Required when auth_enabled is true.")
    mcp_api_key: str = Field(default="", description="Bearer token validated by the MCP server. Required when running the MCP server publicly.")
    mcp_public_mode: bool = Field(default=False, description="Public-tenant MCP mode. When true, the MCP server registers ONLY the frozen public podcast tools (search_podcasts, list_podcasts) and NEVER the internal tools (rag_query, rag_search, list_rag_sources). rag_query (server-side generation on our key) is unreachable in public mode by construction. Default false preserves the current internal deployment (all tools registered). Env: RAG_MCP_PUBLIC_MODE.")
    mcp_key_reauth_ttl_seconds: int = Field(
        default=45, ge=0, description="TTL (seconds) for re-authorizing a key on the Streamable HTTP MCP transport. A revoked/rotated key must not keep working, so authorize_current_tool re-resolves it against the live enabled flag once the resolved record is older than this. On the stateless transport records are resolved fresh per request, so this is a cheap backstop. 0 = re-resolve every call. Env: RAG_MCP_KEY_REAUTH_TTL_SECONDS."
    )
    mcp_allowed_hosts: str = Field(default="", description="Comma-separated Host allowlist for the Streamable HTTP MCP transport (MCP SDK DNS-rebinding guard). nginx/Cloudflare forward Host: mcp.langrag.ai; the SDK default allowlist is localhost-only and 421s that host. Set the public host(s) here to allow them. Empty string DISABLES DNS-rebinding protection, safe when nginx is the sole ingress and pins the vhost to this upstream. Env: RAG_MCP_ALLOWED_HOSTS.")
    mcp_origin_secret: str = Field(default="", description="Shared secret the edge (Cloudflare) adds as the X-LangRAG-Origin-Auth header. When set, the MCP HTTP app 403s every request except GET /health that lacks a matching header, so the publicly reachable *.run.app origin cannot be hit directly (bypassing Cloudflare and spoofing CF-Connecting-IP). A request carrying the matching header also has its X-LangRAG-Client-IP (set by the Cloudflare Worker) trusted as the client IP for per-IP quotas. Empty = guard off and X-LangRAG-Client-IP ignored (local dev). Env: RAG_MCP_ORIGIN_SECRET.")
    mcp_ensure_indexes_on_startup: bool = Field(default=True, description="On MCP HTTP startup, ensure in the background ONLY the indexes the public podcast tools use (rag_chunks vector, plus lexical when hybrid_enabled, plus the catalog/auth/quota collections). Never blocks or crashes startup; failures are logged. Env: RAG_MCP_ENSURE_INDEXES_ON_STARTUP.")
    rate_limit_enabled: bool = Field(default=True, description="Apply slowapi rate limits on RAG endpoints.")

    # Public podcast-MCP consumer key self-service (langrag.ai/podcasts).
    mcp_public_url: str = Field(default=PODCAST_CONSUMER_MCP_URL_DEFAULT, description="Public MCP Streamable HTTP endpoint returned to a consumer on successful key verification (the URL they add to their MCP client). Env: RAG_MCP_PUBLIC_URL.")
    podcast_consumer_verify_base_url: str = Field(default="https://langrag.ai/podcasts", description="Base URL of the public key-issuance page. The verification email links here with the single-use token appended as ?token=<TOKEN>. Env: RAG_PODCAST_CONSUMER_VERIFY_BASE_URL.")
    podcast_consumer_token_ttl_minutes: int = Field(default=45, ge=1, description="Lifetime of a single-use podcast-consumer verification token, in minutes. After this it is expired (410 on verify). Env: RAG_PODCAST_CONSUMER_TOKEN_TTL_MINUTES.")
    podcast_consumer_max_requests_per_email_per_day: int = Field(default=3, ge=1, description="Per-email cap on request-key calls within a rolling 24h window. Beyond it the endpoint still returns the generic 202 (no enumeration) but skips sending and logs. Env: RAG_PODCAST_CONSUMER_MAX_REQUESTS_PER_EMAIL_PER_DAY.")
    online_eval_enabled: bool = Field(default=False, description="Master switch: fire background LLM-judge + SE-shadow scoring after each LIVE RAG answer (REST + MCP). Independent of the orphaned rag_conversation graph. Actual work is additionally gated by runtime_eval.enabled and runtime_eval.sampling_rate (single source of truth for judge behavior).")

    # Hard concurrency admission control (independent of slowapi rate limiting)
    max_concurrent_requests: int = Field(default=50, ge=1, description="Hard cap on simultaneous in-flight RAG executions (REST chat + MCP tools). The (N+1)th concurrent request is rejected with HTTP 503 + Retry-After. Enforced per-process by an asyncio.Semaphore; the nginx edge layer bounds the aggregate across processes (REST :8000 and MCP :8765 are separate processes, so the true app-tier aggregate is up to workers x this value). Env: RAG_MAX_CONCURRENT_REQUESTS.")
    concurrency_retry_after_seconds: int = Field(default=5, ge=1, description="Value returned in the Retry-After header (seconds) when a RAG request is shed due to the concurrency cap. Env: RAG_CONCURRENCY_RETRY_AFTER_SECONDS.")

    # Public podcast-MCP cost/abuse controls (COST-1, COST-2, COST-4, COST-5).
    # Each admitted search_podcasts call triggers one owner-paid OpenAI
    # text-embedding-3-large embedding, so the search path is guarded BEFORE the
    # embedding call by a per-key daily quota (COST-1) and an in-process per-key
    # sliding-window rate limit (COST-2); embeddings are cached (COST-4a) and the
    # whole surface is bounded by a global daily embedding circuit breaker (COST-4b).
    mcp_max_queries_per_key_per_day: int = Field(default=500, ge=1, description="Per-key daily quota on public podcast-MCP search calls (keyed by key_id + UTC day). Checked and incremented BEFORE the owner-paid embedding call; over quota returns a clean tool error with no embedding call. Env: RAG_MCP_MAX_QUERIES_PER_KEY_PER_DAY.")
    mcp_query_rate_per_min: int = Field(default=60, ge=1, description="In-process per-key sliding-window rate limit (requests/min) on the public podcast-MCP search path. Guards the MCP uvicorn (:8765), which slowapi does NOT cover. Over rate returns a clean tool error. Env: RAG_MCP_QUERY_RATE_PER_MIN.")
    mcp_global_embed_daily_max: int = Field(default=20000, ge=1, description="Global daily hard cap on query embeddings across ALL keys on the podcast-MCP surface (circuit breaker). Past this, search hard-stops with a clean error, bounding total OpenAI embedding exposure regardless of key count. Env: RAG_MCP_GLOBAL_EMBED_DAILY_MAX.")
    query_embedding_cache_ttl_seconds: int = Field(default=900, ge=0, description="TTL (seconds) for the in-process query-embedding cache. A repeated normalized query within the TTL reuses the cached vector instead of re-embedding (cuts cost + replay abuse). 0 disables the cache. Env: RAG_QUERY_EMBEDDING_CACHE_TTL_SECONDS.")
    query_embedding_cache_max_size: int = Field(default=2048, ge=1, description="Max entries in the in-process query-embedding cache (bounded LRU). Env: RAG_QUERY_EMBEDDING_CACHE_MAX_SIZE.")
    mcp_max_concurrent: int = Field(default=6, ge=1, description="Concurrency cap for the MCP process (:8765), SEPARATE from and lower than the REST app's max_concurrent_requests. Right-sizes the 4GB box shared with mongot so the MCP surface cannot alone drive ~50 concurrent retrievals. Env: RAG_MCP_MAX_CONCURRENT.")

    # Anonymous (keyless) lane on the public podcast MCP ("Bring Your Own Agent").
    # A request with NO bearer gets a synthetic podcast_query-scoped principal
    # keyed by a hash of the client IP; it gets full semantic search under its
    # own tighter admission stack, bounded additionally by the shared global
    # embed breaker above. Keys remain the higher-limit tier.
    mcp_anonymous_enabled: bool = Field(default=True, description="Allow keyless (anonymous) access to the public podcast-MCP tools. When false, requests without a bearer are 401-rejected exactly as before (rollback lever). Env: RAG_MCP_ANONYMOUS_ENABLED.")
    mcp_anon_max_queries_per_ip_per_day: int = Field(default=200, ge=1, description="Anonymous-lane per-IP daily quota on search_podcasts (keyed by hashed client IP + UTC day). Checked BEFORE the owner-paid embedding call. Env: RAG_MCP_ANON_MAX_QUERIES_PER_IP_PER_DAY.")
    mcp_anon_query_rate_per_min: int = Field(default=10, ge=1, description="In-process per-IP sliding-window rate limit (requests/min) for the anonymous lane; deliberately lower than the keyed mcp_query_rate_per_min since an unauthenticated flood is the primary abuse vector. Env: RAG_MCP_ANON_QUERY_RATE_PER_MIN.")
    mcp_anon_soft_warning_enabled: bool = Field(default=True, description="Append a non-blocking notice on the LAST keyless query of the day inviting the caller to get a free API key that raises their daily limit. Env: RAG_MCP_ANON_SOFT_WARNING_ENABLED.")
    mcp_anon_global_daily_max: int = Field(default=5000, ge=1, description="Global daily cap on anonymous-lane search calls across ALL IPs (anonymous breaker), consumed IN ADDITION to mcp_global_embed_daily_max. Past it, keyless search returns a clean tool error suggesting a free API key. Env: RAG_MCP_ANON_GLOBAL_DAILY_MAX.")
    mcp_max_sse_connections: int = Field(default=100, ge=1, description="Max simultaneous SSE connections accepted by the MCP transport (:8765). Enforcement point is the SSE auth middleware (owned by the auth layer); this is the single source of truth for the cap. Env: RAG_MCP_MAX_SSE_CONNECTIONS.")

    model_config = SettingsConfigDict(env_prefix="RAG_")


class PodcastSyncSettings(BaseSettings):
    """Weekly podcast sync job (Cloud Run Job langrag-podcast-sync)."""

    max_cost_usd: float = Field(default=2.0, gt=0.0, description="Per-run OpenAI spend cap (Whisper fallback plus embeddings). The run fails loudly, before spending, when the next call would cross it. Env: PODCAST_SYNC_MAX_COST_USD.")

    max_episode_age_days: int = Field(default=90, gt=0, description="Default episode retention window in days, for a show whose registry entry says RetentionPolicy.CONFIG_DEFAULT or that is only in the catalog collection. The sync job never ingests an older episode and its weekly prune deletes stored chunks that fall outside the window. Per-show values live in PODCAST_REGISTRY (max_episode_age_days). Env: PODCAST_SYNC_MAX_EPISODE_AGE_DAYS.")
    storage_limit_bytes: int = Field(default=512 * 1024 * 1024, gt=0, description="Database storage quota the backfill guard measures against (Atlas M0: 512 MB). Env: PODCAST_SYNC_STORAGE_LIMIT_BYTES.")
    max_storage_fraction: float = Field(default=0.7, gt=0.0, le=1.0, description="A backfill stops before ingesting anything if its projected data + index size would exceed this fraction of storage_limit_bytes. Env: PODCAST_SYNC_MAX_STORAGE_FRACTION.")

    model_config = SettingsConfigDict(env_prefix="PODCAST_SYNC_")


# ============================================================================
# RUNTIME EVAL CONFIGURATION
# ============================================================================


class RuntimeEvalSettings(BaseSettings):
    """
    Per-request RAG quality scoring configuration.

    Runs a thin local langchain-openai LLM judge after each scored response and
    dual-writes scores to MongoDB (rag_evaluations) and Langfuse (trace scores).
    Replaces DeepEval at runtime. DeepEval is still used by the CI eval gate.
    """

    enabled: bool = Field(default=False, description="Enable per-request LLM-judge scoring after each RAG response")
    metrics: list[str] = Field(
        default=["faithfulness", "answer_relevancy", "hallucination"],
        description="EvaluationMetric values to run at runtime",
    )
    sampling_rate: float = Field(default=1.0, ge=0.0, le=1.0, description="Fraction of responses to score (1.0 = all)")
    faithfulness_threshold: float = Field(default=0.7, description="Minimum faithfulness score to pass")
    answer_relevancy_threshold: float = Field(default=0.7, description="Minimum answer relevancy score to pass")
    hallucination_threshold: float = Field(default=0.5, description="Maximum hallucination score to pass (lower is better)")
    eval_model: str = Field(default="gpt-4.1-mini", description="LLM model used by the judge")
    judge_timeout_seconds: int = Field(default=30, description="Per-metric judge call timeout")
    se_shadow_enabled: bool = Field(default=False, description="Enable SE-only shadow scoring (taste) alongside the LLM judge; sink-only, never alters the answer")
    se_shadow_sample_n: int = Field(default=10, ge=2, le=50, description="Number of independent answer samples generated for SE diversity scoring")
    se_shadow_temperature: float = Field(default=1.0, gt=0.0, le=2.0, description="Sampling temperature for SE shadow samples (must be > 0 for diversity)")
    se_shadow_threshold: float = Field(default=1.0, description="SE score above which the SingleDetector shadow policy reports escalation (recorded only, never acted on)")
    se_shadow_sampling_rate: float = Field(default=1.0, ge=0.0, le=1.0, description="Fraction of already-scored responses to additionally SE-shadow-score")

    model_config = SettingsConfigDict(env_prefix="RUNTIME_EVAL_")


# ============================================================================
# DEEPEVAL CONFIGURATION
# ============================================================================


class DeepEvalSettings(BaseSettings):
    """DeepEval quality evaluation configuration for RAG responses."""

    enabled: bool = Field(default=False, description="Enable background DeepEval evaluation after each RAG response")
    metrics: list[str] = Field(default=["faithfulness", "answer_relevancy", "hallucination"], description="DeepEval metrics to run")
    sampling_rate: float = Field(default=1.0, ge=0.0, le=1.0, description="Fraction of responses to evaluate (1.0 = all)")
    faithfulness_threshold: float = Field(default=0.7, description="Minimum faithfulness score to pass")
    answer_relevancy_threshold: float = Field(default=0.7, description="Minimum answer relevancy score to pass")
    contextual_relevancy_threshold: float = Field(default=0.5, description="Minimum contextual relevancy score to pass")
    hallucination_threshold: float = Field(default=0.5, description="Minimum hallucination score to pass")
    eval_model: str = Field(default="gpt-4.1-mini", description="LLM model used for evaluation judgments")
    evaluation_timeout_seconds: int = Field(default=120, description="Maximum time for a single evaluation run")
    results_ttl_days: int = Field(default=90, description="TTL for evaluation results in MongoDB")

    model_config = SettingsConfigDict(env_prefix="DEEPEVAL_")


class LoginSettings(BaseSettings):
    """
    Shared-password UI login gate.

    Gates the entire UI behind a single shared password. The password is
    compared in constant time at login; a Fernet-encrypted session cookie is
    then issued. Both the password and the Fernet key are required when
    `enabled` is true (fail-fast at startup, see main.py lifespan).

    Env names resolve via the LANGRAG_LOGIN_ prefix, e.g.
    LANGRAG_LOGIN_PASSWORD and LANGRAG_LOGIN_SESSION_KEY.
    """

    enabled: bool = Field(default=True, description="Gate the entire UI behind login. MUST stay true in production.")
    password: str = Field(default="", description="DEPRECATED. The single shared password is no longer used by the login path now that individual email+password accounts exist. Retained only so old deployments that still set LANGRAG_LOGIN_PASSWORD do not fail validation. Safe to remove from the environment.")
    session_key: str = Field(default="", description="urlsafe-base64 32-byte Fernet key signing+encrypting session cookies. Generate with Fernet.generate_key(). Required when enabled. Must stay stable across deploys; rotating it revokes every live session.")
    bootstrap_admin_email: str = Field(default="", validation_alias=ENV_BOOTSTRAP_ADMIN_EMAIL, description="Email of the first admin, seeded on startup only when the users collection is empty. Read from LANGRAG_BOOTSTRAP_ADMIN_EMAIL.")
    bootstrap_admin_password: str = Field(default="", validation_alias=ENV_BOOTSTRAP_ADMIN_PASSWORD, description="Plaintext password for the bootstrap admin, hashed (argon2id) at seed time. Read from LANGRAG_BOOTSTRAP_ADMIN_PASSWORD. Unset it after first login.")
    internal_api_key: str = Field(default="", description="Shared secret for internal machine-to-machine auth on session-gated routes. When non-empty, a request presenting it in the X-Internal-Key header resolves to an admin-equivalent service principal, bypassing the cookie. Empty (default) DISABLES the header path entirely (fail-closed). Env: LANGRAG_LOGIN_INTERNAL_API_KEY.")
    session_ttl_minutes: int = Field(default=720, description="Session cookie lifetime in minutes (default 12h).")
    cookie_secure: bool = Field(default=True, description="Set the Secure flag on the session cookie. Correct behind Cloudflare Flexible SSL since the browser sees HTTPS.")
    cookie_samesite: CookieSameSite = Field(default=CookieSameSite.LAX, description="SameSite policy for the session cookie (CSRF mitigation).")

    model_config = SettingsConfigDict(env_prefix="LANGRAG_LOGIN_")


class SignupSettings(BaseSettings):
    """
    Self-serve signup gate.

    Gates email+password and Google self-registration behind an email
    allowlist. The allowlist is a small list that grows slowly; entries are
    normalized (lowercased + trimmed) at check time via is_email_allowlisted().
    `oauth_state_secret` signs the transient Starlette session Authlib uses to
    stash the OAuth state+nonce during the Google redirect round-trip (wired in
    a later slice); fail-fast at startup when Google is enabled but it is empty.

    Env names resolve via the LANGRAG_SIGNUP_ prefix, e.g.
    LANGRAG_SIGNUP_ENABLED, LANGRAG_SIGNUP_ALLOWLIST,
    LANGRAG_SIGNUP_OAUTH_STATE_SECRET.
    """

    enabled: bool = Field(default=True, description="Allow self-serve signup. When false, the signup endpoints reject with 403.")
    allowlist: list[str] = Field(default_factory=list, description="Emails permitted to self-register (JSON or CSV). Compared after normalization (lowercase + trim).")
    oauth_state_secret: str = Field(default="", description="Secret signing the transient Starlette session for Authlib's OAuth state+nonce round-trip. Required when Google is enabled.")

    model_config = SettingsConfigDict(env_prefix="LANGRAG_SIGNUP_")


class GoogleOAuthSettings(BaseSettings):
    """
    Google OAuth2 / OIDC sign-in.

    The fields exist now so config and .env.example are complete; the OAuth
    login/callback endpoints that consume them are wired in a later slice once
    a Google client is registered. When `enabled` is true, the client id +
    secret + redirect_uri are required (fail-fast at startup, see main.py
    lifespan).

    Env names resolve via the LANGRAG_GOOGLE_ prefix, e.g.
    LANGRAG_GOOGLE_ENABLED, LANGRAG_GOOGLE_CLIENT_ID,
    LANGRAG_GOOGLE_CLIENT_SECRET, LANGRAG_GOOGLE_REDIRECT_URI.
    """

    enabled: bool = Field(default=False, description="Enable 'Sign in with Google'. When false, no Google routes are mounted and /api/auth/config reports google_enabled=false.")
    client_id: str = Field(default="", description="Google OAuth web-application client id. Required when enabled.")
    client_secret: str = Field(default="", description="Google OAuth web-application client secret. Required when enabled. Deploy-env only; never committed.")
    redirect_uri: str = Field(default="", description="Authorized redirect URI registered in the Google Cloud console, e.g. https://langrag.ai/api/auth/google/callback. Required when enabled.")

    model_config = SettingsConfigDict(env_prefix="LANGRAG_GOOGLE_")


# ============================================================================
# MAIN SETTINGS CLASS
# ============================================================================


class Settings(BaseSettings):
    """
    Main application settings.

    Aggregates all configuration sections into a single settings object.
    Use get_settings() to access the cached singleton instance.
    """

    # App metadata
    app_name: str = Field(default="LangRAG Newsletter", description="Application name")
    app_version: str = Field(default=APP_VERSION, description="Application version")
    debug: bool = Field(default=False, description="Debug mode flag")

    # Nested settings
    llm: LLMSettings = Field(default_factory=LLMSettings)
    embedding: EmbeddingSettings = Field(default_factory=EmbeddingSettings)
    rag_embedding: RAGEmbeddingSettings = Field(default_factory=RAGEmbeddingSettings)
    database: DatabaseSettings = Field(default_factory=DatabaseSettings)
    api: APISettings = Field(default_factory=APISettings)
    beeper: BeeperSettings = Field(default_factory=BeeperSettings)
    processing: ProcessingSettings = Field(default_factory=ProcessingSettings)
    ranking: RankingSettings = Field(default_factory=RankingSettings)
    slm_enrichment: SLMEnrichmentSettings = Field(default_factory=SLMEnrichmentSettings)
    vision: VisionSettings = Field(default_factory=VisionSettings)
    rag: RAGSettings = Field(default_factory=RAGSettings)
    podcast_sync: PodcastSyncSettings = Field(default_factory=PodcastSyncSettings)
    runtime_eval: RuntimeEvalSettings = Field(default_factory=RuntimeEvalSettings)
    deepeval: DeepEvalSettings = Field(default_factory=DeepEvalSettings)
    checkpointer: CheckpointerSettings = Field(default_factory=CheckpointerSettings)
    agent: AgentSettings = Field(default_factory=AgentSettings)
    login: LoginSettings = Field(default_factory=LoginSettings)
    signup: SignupSettings = Field(default_factory=SignupSettings)
    google: GoogleOAuthSettings = Field(default_factory=GoogleOAuthSettings)

    # Output directories
    output_base_dir: str = Field(default="output", description="Base output directory")
    logs_dir: str = Field(default="logs", description="Logs directory")

    model_config = SettingsConfigDict(
        env_prefix="APP_",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    def get_mongodb_url(self) -> str:
        """
        Get MongoDB connection URL.

        Priority:
        1. MONGODB_URI environment variable
        2. Build from host/port/username/password
        """
        # Check for explicit URI first
        uri = os.getenv("MONGODB_URI") or self.database.uri
        if uri:
            return uri

        # Build from components
        if self.database.username and self.database.password:
            return f"mongodb://{self.database.username}:{self.database.password}@{self.database.host}:{self.database.port}"
        return f"mongodb://{self.database.host}:{self.database.port}"


@lru_cache
def get_settings() -> Settings:
    """
    Get the cached settings instance.

    Returns:
        Settings singleton instance
    """
    return Settings()


# ============================================================================
# BACKWARD COMPATIBILITY EXPORTS
# ============================================================================


# Export commonly used values for direct import
def get_default_llm_model() -> str:
    """Get the default LLM model."""
    return get_settings().llm.default_model


def get_default_llm_temperature() -> float:
    """Get the default LLM temperature for JSON output."""
    return get_settings().llm.temperature_json

"""
RAG Conversation API Router

FastAPI endpoints for RAG chat, session management, podcast ingestion, and evaluations.
All chat / search / sources endpoints accept optional date_start / date_end so callers
can scope retrieval to a window. Public endpoints are gated by the API key dependency
and rate-limited via slowapi when enabled in config.
"""

import asyncio
import json
import logging
import re
import unicodedata
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse

from config import get_settings
from constants import (
    CONTENT_TYPE_EVENT_STREAM,
    HTTP_STATUS_BAD_REQUEST,
    HTTP_DETAIL_INTERNAL_ERROR,
    HTTP_DETAIL_RAG_OVERLOADED,
    HTTP_HEADER_RETRY_AFTER,
    HTTP_STATUS_INTERNAL_SERVER_ERROR,
    HTTP_STATUS_NOT_FOUND,
    HTTP_STATUS_SERVICE_UNAVAILABLE,
    MCP_PODCAST_SLUG_MAX_LENGTH,
    PodcastSourceOrigin,
    PodcastStatus,
    RAGEventType,
    RAG_RATE_LIMIT_CHAT,
    RAG_RATE_LIMIT_DEFAULT,
    RAG_RATE_LIMIT_INGEST,
    ROUTE_RAG_CHAT,
    ROUTE_RAG_CHAT_STREAM,
    ROUTE_RAG_EVALUATIONS,
    ROUTE_RAG_INGEST_CHATS,
    ROUTE_RAG_INGEST_NEWSLETTERS,
    ROUTE_RAG_INGEST_PODCASTS,
    ROUTE_RAG_INGEST_PODCASTS_SCAN,
    ROUTE_RAG_PODCASTS,
    ROUTE_RAG_PODCAST_APPROVE,
    ROUTE_RAG_PODCAST_STATUS,
    ROUTE_RAG_SESSIONS,
    ROUTE_RAG_SESSION_BY_ID,
    ROUTE_RAG_SOURCES_CHATS,
    ROUTE_RAG_SOURCES_NEWSLETTERS,
    ROUTE_RAG_SOURCES_STATS,
    ContentSourceType,
    RAGTraceName,
    RAGTraceTag,
    TAG_STREAMING,
    RAG_REFUSAL_INSUFFICIENT_EVIDENCE,
    RAG_TRACE_META_CITATION_COUNT,
    RAG_TRACE_META_REFUSAL,
    RAG_TRACE_OUTPUT_ANSWER,
)
from custom_types.api_schemas import (
    RAGChatDiscussionIngestRequest,
    RAGChatRequest,
    RAGChatResponse,
    RAGCitationResponse,
    RAGEvaluationResponse,
    RAGNewsletterIngestRequest,
    RAGPodcastIngestRequest,
    RAGPodcastOnboardRequest,
    RAGPodcastOnboardResponse,
    RAGPodcastStatusResponse,
    RAGSessionCreateRequest,
    RAGSessionResponse,
    RAGSourceStats,
)
from custom_types.field_keys import PodcastCatalogKeys, RAGApiKeyKeys, RAGConversationKeys, RAGEvaluationKeys
from db.connection import get_database
from db.repositories.chunks import ChunksRepository
from db.repositories.podcast_jobs import PodcastJobsRepository
from db.repositories.podcasts import INGESTIBLE_STATUSES, PodcastsRepository
from db.repositories.rag_evaluations import EvaluationsRepository
from rag.auth.dependencies import require_api_key
from rag.auth.rate_limit import limiter
from rag.concurrency.guard import RagCapacityExceeded, capacity, current_in_flight, rag_slot, release, try_acquire
from rag.conversation.manager import ConversationManager
from rag.feeds.resolver import resolve_show_url
from rag.generation.grounding import find_ungrounded_date_tags, is_evidence_sufficient
from rag.generation.rag_chain import generate_answer, generate_answer_stream, refusal_for_empty_context
from rag.retrieval.pipeline import RetrievalPipeline
from rag.sources.podcast_source import PODCAST_DATA_DIR, SUPPORTED_AUDIO_EXTENSIONS, PodcastSource
from observability.llm.langfuse_client import flush_langfuse, get_langfuse_callback_handler
from observability.llm.rag_tracing import create_rag_trace, schedule_rag_online_eval

logger = logging.getLogger(__name__)

router = APIRouter()


def _parse_date(value: str | None, label: str) -> datetime | None:
    """Parse YYYY-MM-DD or ISO 8601 into a UTC-aware datetime; raise 400 on invalid."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as e:
        raise HTTPException(
            status_code=HTTP_STATUS_BAD_REQUEST,
            detail=f"Invalid {label}: '{value}'. Expected YYYY-MM-DD or ISO 8601.",
        ) from e
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _citation_to_response(c: dict) -> RAGCitationResponse:
    """Map a citation dict from the retrieval pipeline into the API response model."""
    return RAGCitationResponse(
        index=c.get("index", 0),
        chunk_id=c.get("chunk_id", ""),
        source_type=c.get("source_type", ""),
        source_title=c.get("source_title", ""),
        source_date_start=c.get("source_date_start") or "",
        source_date_end=c.get("source_date_end") or "",
        snippet=c.get("snippet", ""),
        search_score=c.get("search_score", 0.0),
        evidence_score=c.get("evidence_score", 0.0),
        metadata=c.get("metadata", {}),
    )


def _iso_date_or_none(value: datetime | None) -> str | None:
    return value.date().isoformat() if value else None


# ============================================================================
# STREAMING CHAT
# ============================================================================


@router.post(ROUTE_RAG_CHAT_STREAM)
@limiter.limit(RAG_RATE_LIMIT_CHAT)
async def rag_chat_stream(request: Request, body: RAGChatRequest, key_record: dict = Depends(require_api_key)):
    """SSE streaming chat endpoint with optional date-range scoping."""
    manager = ConversationManager()
    owner = key_record[RAGApiKeyKeys.OWNER]

    session_id = body.session_id
    if not session_id:
        session_id = await manager.create_session(body.content_sources, owner=owner)

    session = await manager.get_session(session_id, owner=owner)
    if not session:
        raise HTTPException(status_code=HTTP_STATUS_NOT_FOUND, detail=f"Session not found: {session_id}")

    await manager.add_user_message(session_id, body.query)
    history = await manager.get_conversation_history(session_id)

    date_start = _parse_date(body.date_start, "date_start")
    date_end = _parse_date(body.date_end, "date_end")

    # Create the Langfuse trace in the OUTER handler scope BEFORE returning the
    # StreamingResponse. Creating it inside event_stream() would let it be
    # garbage-collected before the closure flushes it. trace.id is captured in
    # the closure below; the trace object itself is held by this frame.
    trace, trace_id = create_rag_trace(
        name=RAGTraceName.REST_CHAT_STREAM,
        user_id=owner,
        session_id=session_id,
        query=body.query,
        content_sources=body.content_sources,
        date_start=date_start,
        date_end=date_end,
        tags=[RAGTraceTag.RAG, TAG_STREAMING],
    )

    # Concurrency admission control. The slot MUST be acquired in this outer
    # handler scope BEFORE the StreamingResponse is returned — once a 200 stream
    # is committed we can no longer emit a 503 status line. The matching release
    # lives in event_stream()'s finally so the slot is held for the ENTIRE stream
    # lifetime and released on success, exception, AND client disconnect
    # (Starlette aclose()s the generator on disconnect, triggering finally).
    if not await try_acquire():
        logger.warning(
            "RAG stream shed at capacity",
            extra={"in_flight": current_in_flight(), "cap": capacity(), "surface": "rest", "session_id": session_id},
        )
        raise HTTPException(
            status_code=HTTP_STATUS_SERVICE_UNAVAILABLE,
            detail=HTTP_DETAIL_RAG_OVERLOADED,
            headers={HTTP_HEADER_RETRY_AFTER: str(get_settings().rag.concurrency_retry_after_seconds)},
        )

    async def event_stream():
        refused = False
        try:
            pipeline = RetrievalPipeline()
            # Per-user MMR lambda is NOT applied on this path: the public RAG
            # API authenticates via an api-key whose OWNER is a free-form label
            # (or "local-dev" when auth is disabled), not a users.user_id, so it
            # carries no users identity to resolve a saved preference from.
            # Retrieval uses the config default. Wiring per-user lambda here is a
            # follow-up that requires mapping api-key owners to users rows.
            retrieval_result = await pipeline.retrieve(
                query=body.query,
                content_sources=body.content_sources or None,
                date_start=date_start,
                date_end=date_end,
                mmr_lambda=body.mmr_lambda,
                trace_id=trace_id,
            )

            context = retrieval_result["context"]
            citations = retrieval_result["citations"]

            # Empty-context guard: emit the canonical refusal as a single TOKEN
            # event (so the client renders it identically to a normal answer) and
            # skip the LLM entirely. No citations on a refusal.
            if not context:
                refused = True
                refusal = refusal_for_empty_context(date_start, date_end)
                full_answer = refusal
                citations = []
                yield f"event: {RAGEventType.TOKEN}\ndata: {json.dumps({'token': refusal})}\n\n"
            elif not is_evidence_sufficient(citations, get_settings().rag.min_answer_evidence_score):
                # Evidence gate: only weakly-related chunks came back — streaming a
                # generated answer here risks parametric hallucination, and streamed
                # tokens cannot be retracted. Refuse up front instead.
                refused = True
                refusal = RAG_REFUSAL_INSUFFICIENT_EVIDENCE
                full_answer = refusal
                citations = []
                yield f"event: {RAGEventType.TOKEN}\ndata: {json.dumps({'token': refusal})}\n\n"
            else:
                # Handler built by the caller (SRP): threads the request's trace
                # onto the gpt-4.1 generation so token usage -> Langfuse cost.
                callback = get_langfuse_callback_handler(trace_id=trace_id, session_id=session_id, user_id=owner)
                full_answer = ""
                async for token in generate_answer_stream(
                    query=body.query,
                    context=context,
                    conversation_history=history,
                    date_start=date_start,
                    date_end=date_end,
                    freshness_warning=retrieval_result["freshness_warning"],
                    newest_source_date=retrieval_result["newest_source_date"],
                    callbacks=[callback] if callback else None,
                ):
                    full_answer += token
                    yield f"event: {RAGEventType.TOKEN}\ndata: {json.dumps({'token': token})}\n\n"

                # Streamed tokens cannot be retracted, so this is observability-only:
                # surface fabricated date tags loudly for the eval/alerting loop. The
                # pre-generation evidence gate above is the enforced protection.
                ungrounded_tags = find_ungrounded_date_tags(full_answer, citations)
                if ungrounded_tags:
                    logger.error(f"rag_chat_stream: streamed answer contains ungrounded date tags {ungrounded_tags} not covered by any citation (query='{body.query[:120]}')")

            for citation in citations:
                yield f"event: {RAGEventType.CITATION}\ndata: {json.dumps(citation, default=str)}\n\n"

            message_id = await manager.add_assistant_message(
                session_id=session_id,
                content=full_answer,
                citations=citations,
            )

            done_payload = {
                "session_id": session_id,
                "message_id": message_id,
                "freshness_warning": retrieval_result["freshness_warning"],
                "oldest_source_date": _iso_date_or_none(retrieval_result["oldest_source_date"]),
                "newest_source_date": _iso_date_or_none(retrieval_result["newest_source_date"]),
            }
            yield f"event: {RAGEventType.DONE}\ndata: {json.dumps(done_payload, default=str)}\n\n"

            # AFTER DONE, still inside the try: update the trace output + refusal
            # flag and (only on a real answer) schedule background online eval.
            if trace:
                trace.update(
                    output={RAG_TRACE_OUTPUT_ANSWER: full_answer},
                    metadata={RAG_TRACE_META_REFUSAL: refused, RAG_TRACE_META_CITATION_COUNT: len(citations)},
                )
            if not refused:
                schedule_rag_online_eval(
                    session_id=session_id,
                    query=body.query,
                    answer=full_answer,
                    contexts=[context],
                    trace_id=trace_id,
                )

        except Exception as e:
            logger.error(f"RAG chat stream error: {e}", extra={"session_id": session_id})
            yield f"event: {RAGEventType.ERROR}\ndata: {json.dumps({'error': str(e)})}\n\n"
        finally:
            # Flush the trace BEFORE the frame unwinds so it is not GC'd
            # unflushed; runs on success, on the except-branch, and on client
            # disconnect. Release the admission-control slot last.
            flush_langfuse()
            # Release the admission-control slot acquired in the outer scope. Runs
            # on normal completion, on the except-branch above, and on client
            # disconnect (Starlette aclose()s the generator, which triggers this).
            release()

    return StreamingResponse(
        event_stream(),
        media_type=CONTENT_TYPE_EVENT_STREAM,
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ============================================================================
# SESSION MANAGEMENT
# ============================================================================


@router.post(ROUTE_RAG_SESSIONS)
@limiter.limit(RAG_RATE_LIMIT_DEFAULT)
async def create_session(request: Request, body: RAGSessionCreateRequest, key_record: dict = Depends(require_api_key)) -> RAGSessionResponse:
    """Create a new conversation session owned by the calling API key."""
    manager = ConversationManager()
    session_id = await manager.create_session(
        content_sources=body.content_sources,
        owner=key_record[RAGApiKeyKeys.OWNER],
        title=body.title,
    )
    return RAGSessionResponse(
        session_id=session_id,
        content_sources=body.content_sources,
        title=body.title,
    )


@router.get(ROUTE_RAG_SESSIONS)
@limiter.limit(RAG_RATE_LIMIT_DEFAULT)
async def list_sessions(request: Request, limit: int = 20, skip: int = 0, key_record: dict = Depends(require_api_key)) -> list[RAGSessionResponse]:
    """List the calling key's conversation sessions (most recent first)."""
    manager = ConversationManager()
    sessions = await manager.list_sessions(owner=key_record[RAGApiKeyKeys.OWNER], limit=limit, skip=skip)
    return [
        RAGSessionResponse(
            session_id=s.get(RAGConversationKeys.SESSION_ID, ""),
            title=s.get(RAGConversationKeys.TITLE),
            content_sources=s.get(RAGConversationKeys.CONTENT_SOURCES, []),
            created_at=str(s.get(RAGConversationKeys.CREATED_AT, "")),
            updated_at=str(s.get(RAGConversationKeys.UPDATED_AT, "")),
            message_count=s.get(RAGConversationKeys.MESSAGE_COUNT, 0),
        )
        for s in sessions
    ]


@router.get(ROUTE_RAG_SESSION_BY_ID)
@limiter.limit(RAG_RATE_LIMIT_DEFAULT)
async def get_session(request: Request, session_id: str, key_record: dict = Depends(require_api_key)):
    """Get a session with full message history (only if owned by the calling key)."""
    manager = ConversationManager()
    session = await manager.get_session(session_id, owner=key_record[RAGApiKeyKeys.OWNER], include_messages=True)
    if not session:
        raise HTTPException(status_code=HTTP_STATUS_NOT_FOUND, detail=f"Session not found: {session_id}")
    session.pop("_id", None)
    return session


@router.delete(ROUTE_RAG_SESSION_BY_ID)
@limiter.limit(RAG_RATE_LIMIT_DEFAULT)
async def delete_session(request: Request, session_id: str, key_record: dict = Depends(require_api_key)):
    """Delete a conversation session (only if owned by the calling key)."""
    manager = ConversationManager()
    deleted = await manager.delete_session(session_id, owner=key_record[RAGApiKeyKeys.OWNER])
    if not deleted:
        raise HTTPException(status_code=HTTP_STATUS_NOT_FOUND, detail=f"Session not found: {session_id}")
    return {"message": f"Session {session_id} deleted"}


# ============================================================================
# PODCAST INGESTION
# ============================================================================


@router.post(ROUTE_RAG_INGEST_PODCASTS, dependencies=[Depends(require_api_key)])
@limiter.limit(RAG_RATE_LIMIT_INGEST)
async def ingest_podcast(
    request: Request,
    file: UploadFile = File(...),
    title: str = Form(None),
    episode_date: str = Form(None),
):
    """
    Upload and ingest a podcast audio file.

    Filename should start with YYYY-MM-DD; otherwise pass episode_date explicitly
    (or include the file in data/langtalks/podcasts/manifest.json before scanning).
    """
    if not file.filename:
        raise HTTPException(status_code=HTTP_STATUS_BAD_REQUEST, detail="No filename provided")

    safe_name = PurePosixPath(file.filename).name
    if not safe_name:
        raise HTTPException(status_code=HTTP_STATUS_BAD_REQUEST, detail="Invalid filename")

    ext = Path(safe_name).suffix.lower()
    if ext not in SUPPORTED_AUDIO_EXTENSIONS:
        raise HTTPException(
            status_code=HTTP_STATUS_BAD_REQUEST,
            detail=f"Unsupported audio format: {ext}. Supported: {SUPPORTED_AUDIO_EXTENSIONS}",
        )

    PODCAST_DATA_DIR.mkdir(parents=True, exist_ok=True)
    file_path = PODCAST_DATA_DIR / safe_name
    content = await file.read()
    await asyncio.to_thread(file_path.write_bytes, content)

    logger.info(f"Saved uploaded podcast: {file_path}")

    try:
        from rag.ingestion.pipeline import IngestionPipeline

        pipeline = IngestionPipeline()
        source = PodcastSource()
        kwargs = {"title": title or file_path.stem}
        if episode_date:
            kwargs["episode_date"] = episode_date
        result = await pipeline.ingest(
            source=source,
            source_id=str(file_path),
            **kwargs,
        )
        return result
    except Exception as e:
        logger.error(f"Podcast ingestion failed: {e}", extra={"filename": file.filename})
        raise HTTPException(status_code=HTTP_STATUS_INTERNAL_SERVER_ERROR, detail=HTTP_DETAIL_INTERNAL_ERROR) from e


@router.post(ROUTE_RAG_INGEST_PODCASTS_SCAN, dependencies=[Depends(require_api_key)])
@limiter.limit(RAG_RATE_LIMIT_INGEST)
async def scan_and_ingest_podcasts(request: Request, body: RAGPodcastIngestRequest = RAGPodcastIngestRequest()):
    """Scan data/{slug}/podcasts/ and ingest any new audio files for the given show."""
    # Membership is resolved against the CATALOG, not PODCAST_REGISTRY, so a show
    # onboarded at runtime (pasted URL, topic discovery) is ingestible without a
    # redeploy. Fail-fast: an unknown show errors, never silently defaults to
    # LangTalks.
    catalog = PodcastsRepository(await get_database())
    show = await catalog.get_by_slug(body.podcast_slug)
    if show is None:
        known = sorted(row[PodcastCatalogKeys.SLUG] for row in await catalog.list_active())
        raise HTTPException(
            status_code=HTTP_STATUS_BAD_REQUEST,
            detail=f"Unknown podcast slug '{body.podcast_slug}'. Catalogued shows: {known}",
        )

    # The approval gate: transcription is the expensive, slow step, so a show
    # still awaiting review must not be ingestible even by a direct API call.
    status = show.get(PodcastCatalogKeys.STATUS)
    if status not in {str(s) for s in INGESTIBLE_STATUSES}:
        raise HTTPException(
            status_code=HTTP_STATUS_BAD_REQUEST,
            detail=f"Podcast '{body.podcast_slug}' is not approved for ingestion (status: {status}). Approve it first.",
        )

    source = PodcastSource(podcast_slug=body.podcast_slug)
    data_dir = str(source._data_dir)
    available = await source.list_sources()

    if not available:
        return {"message": f"No audio files found in {data_dir}/", "results": []}

    from rag.ingestion.pipeline import IngestionPipeline

    pipeline = IngestionPipeline()
    results = await pipeline.ingest_batch(
        source=source,
        source_ids=[s["source_id"] for s in available],
        force_refresh=body.force_refresh,
        podcast_slug=body.podcast_slug,
    )
    return {"message": f"Processed {len(results)} audio files", "results": results}


def _slugify_show_title(title: str) -> str:
    """Derive a kebab-case slug from a show title.

    ASCII-only: the slug is a path segment (data/{slug}/podcasts/) and an MCP
    filter value, so it must stay URL- and filesystem-safe even for a show whose
    title is Hebrew — unlike episode filenames, where the original script is
    preserved.
    """
    ascii_only = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_only.lower()).strip("-")
    # Same bound the MCP tool boundary enforces, so a slug minted here can never
    # be rejected as over-long by search_podcasts(podcast=...).
    return slug[:MCP_PODCAST_SLUG_MAX_LENGTH]


@router.post(ROUTE_RAG_PODCASTS, dependencies=[Depends(require_api_key)], response_model=RAGPodcastOnboardResponse)
@limiter.limit(RAG_RATE_LIMIT_INGEST)
async def onboard_podcast(request: Request, body: RAGPodcastOnboardRequest) -> RAGPodcastOnboardResponse:
    """Catalogue a podcast show from a URL so it can be made chattable.

    Resolution is confidence-gated: when the URL cannot be matched to a feed
    confidently, the show is NOT catalogued and the candidates are returned
    instead. Ingesting the wrong show is far worse than asking for the feed URL.

    The show lands `pending` and is not transcribed until approved, unless
    `auto_approve` is set. Approval is the gate that bounds transcription cost.
    """
    if not body.url and not body.feed_url:
        raise HTTPException(status_code=HTTP_STATUS_BAD_REQUEST, detail="Supply either 'url' (a show page) or 'feed_url' (a direct RSS feed).")

    feed_url = body.feed_url
    title = body.title
    detail = "Feed URL supplied directly."
    candidates: list[dict] = []

    if not feed_url:
        resolution = await asyncio.to_thread(resolve_show_url, body.url)
        detail = resolution.detail
        candidates = [{"title": c.title, "feed_url": c.feed_url, "publisher": c.publisher, "score": round(c.score, 3)} for c in resolution.candidates]
        if not resolution.confident:
            # Deliberately does NOT catalogue the show: a weak match acted on
            # silently ingests someone else's podcast.
            return RAGPodcastOnboardResponse(confident=False, detail=detail, candidates=candidates)
        feed_url = resolution.feed_url
        title = title or (resolution.best.title if resolution.best else None)

    slug = body.slug or _slugify_show_title(title or "")
    if not slug:
        raise HTTPException(status_code=HTTP_STATUS_BAD_REQUEST, detail="Could not derive a slug for this show; supply 'slug' explicitly.")

    status = PodcastStatus.APPROVED if body.auto_approve else PodcastStatus.PENDING
    catalog = PodcastsRepository(await get_database())
    await catalog.upsert_podcast(
        slug=slug,
        title=title or slug,
        description=body.title or title or slug,
        feed_url=feed_url,
        language=body.language,
        source_url=body.url,
        topics=body.topics,
        status=status,
        origin=PodcastSourceOrigin.USER_SUBMITTED,
    )

    # Status is $setOnInsert, so an existing row keeps whatever status it holds;
    # re-read rather than assume the value written above took effect.
    row = await catalog.get_by_slug(slug)
    logger.info(f"Onboarded podcast show: slug={slug}, status={row.get(PodcastCatalogKeys.STATUS)}")
    return RAGPodcastOnboardResponse(
        slug=slug,
        status=row.get(PodcastCatalogKeys.STATUS),
        confident=True,
        feed_url=feed_url,
        detail=detail,
        candidates=candidates,
    )


@router.post(ROUTE_RAG_PODCAST_APPROVE, dependencies=[Depends(require_api_key)])
@limiter.limit(RAG_RATE_LIMIT_INGEST)
async def approve_podcast(request: Request, slug: str):
    """Clear a pending show for ingestion and queue whatever audio it has.

    This is the human gate in front of the expensive work: everything discovered
    automatically waits here until someone approves it.
    """
    catalog = PodcastsRepository(await get_database())
    show = await catalog.get_by_slug(slug)
    if show is None:
        raise HTTPException(status_code=HTTP_STATUS_NOT_FOUND, detail=f"No catalogued podcast with slug '{slug}'.")

    await catalog.set_status(slug, PodcastStatus.APPROVED)

    # Queue any audio already on disk. Enqueueing is idempotent, so a show with
    # nothing downloaded yet simply queues nothing and waits for a feed poll.
    from background_jobs.podcast_worker import enqueue_show_episodes

    queued = await enqueue_show_episodes(slug)
    return {"slug": slug, "status": str(PodcastStatus.APPROVED), "episodes_queued": queued}


@router.get(ROUTE_RAG_PODCAST_STATUS, dependencies=[Depends(require_api_key)], response_model=RAGPodcastStatusResponse)
@limiter.limit(RAG_RATE_LIMIT_DEFAULT)
async def podcast_status(request: Request, slug: str) -> RAGPodcastStatusResponse:
    """Onboarding and ingestion progress for one show."""
    db = await get_database()
    show = await PodcastsRepository(db).get_by_slug(slug)
    if show is None:
        raise HTTPException(status_code=HTTP_STATUS_NOT_FOUND, detail=f"No catalogued podcast with slug '{slug}'.")

    last_seen = show.get(PodcastCatalogKeys.LAST_EPISODE_SEEN_AT)
    return RAGPodcastStatusResponse(
        slug=slug,
        status=show.get(PodcastCatalogKeys.STATUS, ""),
        title=show.get(PodcastCatalogKeys.TITLE),
        language=show.get(PodcastCatalogKeys.LANGUAGE),
        topics=show.get(PodcastCatalogKeys.TOPICS) or [],
        feed_url=show.get(PodcastCatalogKeys.FEED_URL),
        last_episode_seen_at=last_seen.isoformat() if hasattr(last_seen, "isoformat") else last_seen,
        episode_jobs=await PodcastJobsRepository(db).status_counts(slug),
    )


# ============================================================================
# SOURCE STATS
# ============================================================================


@router.get(ROUTE_RAG_SOURCES_STATS, dependencies=[Depends(require_api_key)])
@limiter.limit(RAG_RATE_LIMIT_DEFAULT)
async def get_source_stats(request: Request) -> list[RAGSourceStats]:
    """Get chunk counts per content source type."""
    db = await get_database()
    repo = ChunksRepository(db)
    stats = await repo.count_by_source_type()
    return [RAGSourceStats(source_type=source_type, chunk_count=count) for source_type, count in stats.items()]


# ============================================================================
# NON-STREAMING CHAT (CLI / Agent-friendly)
# ============================================================================


@router.post(ROUTE_RAG_CHAT)
@limiter.limit(RAG_RATE_LIMIT_CHAT)
async def rag_chat(request: Request, body: RAGChatRequest, key_record: dict = Depends(require_api_key)) -> RAGChatResponse:
    """Non-streaming chat endpoint with optional date-range scoping."""
    manager = ConversationManager()
    owner = key_record[RAGApiKeyKeys.OWNER]

    session_id = body.session_id
    if not session_id:
        session_id = await manager.create_session(body.content_sources, owner=owner)

    session = await manager.get_session(session_id, owner=owner)
    if not session:
        raise HTTPException(status_code=HTTP_STATUS_NOT_FOUND, detail=f"Session not found: {session_id}")

    await manager.add_user_message(session_id, body.query)
    history = await manager.get_conversation_history(session_id)

    date_start = _parse_date(body.date_start, "date_start")
    date_end = _parse_date(body.date_end, "date_end")

    trace, trace_id = create_rag_trace(
        name=RAGTraceName.REST_CHAT,
        user_id=owner,
        session_id=session_id,
        query=body.query,
        content_sources=body.content_sources,
        date_start=date_start,
        date_end=date_end,
        tags=[RAGTraceTag.RAG, RAGTraceTag.SYNC],
    )

    try:
        # rag_slot() ENCLOSES the retrieval+generation body so a capacity
        # rejection surfaces as RagCapacityExceeded (mapped to 503 below) and is
        # NOT swallowed by the generic `except Exception -> 500`. The slot is
        # released in rag_slot()'s finally, so a downstream error never leaks it.
        async with rag_slot():
            pipeline = RetrievalPipeline()
            # Per-user MMR lambda is NOT applied here: the public RAG api-key OWNER
            # is a free-form label, not a users.user_id, so there is no users
            # identity to resolve a saved preference from. Config default is used.
            # See the streaming handler above for the same rationale.
            retrieval_result = await pipeline.retrieve(
                query=body.query,
                content_sources=body.content_sources or None,
                date_start=date_start,
                date_end=date_end,
                mmr_lambda=body.mmr_lambda,
                trace_id=trace_id,
            )

            context = retrieval_result["context"]
            citations = retrieval_result["citations"]

            # Empty-context guard: never feed the LLM an empty context (it would
            # hallucinate an ungrounded answer). Return the canonical refusal instead,
            # persisted to session history exactly like a normal answer.
            if not context:
                answer = refusal_for_empty_context(date_start, date_end)
                if trace:
                    trace.update(output={RAG_TRACE_OUTPUT_ANSWER: answer}, metadata={RAG_TRACE_META_REFUSAL: True})
                await manager.add_assistant_message(
                    session_id=session_id,
                    content=answer,
                    citations=[],
                )
                return RAGChatResponse(
                    session_id=session_id,
                    answer=answer,
                    citations=[],
                    freshness_warning=False,
                    oldest_source_date=None,
                    newest_source_date=None,
                )

            # Evidence gate: retrieval returned something, but nothing strong
            # enough to ground an answer — refuse rather than let the LLM fill
            # the gap from parametric knowledge.
            if not is_evidence_sufficient(citations, get_settings().rag.min_answer_evidence_score):
                answer = RAG_REFUSAL_INSUFFICIENT_EVIDENCE
                if trace:
                    trace.update(output={RAG_TRACE_OUTPUT_ANSWER: answer}, metadata={RAG_TRACE_META_REFUSAL: True})
                await manager.add_assistant_message(
                    session_id=session_id,
                    content=answer,
                    citations=[],
                )
                return RAGChatResponse(
                    session_id=session_id,
                    answer=answer,
                    citations=[],
                    freshness_warning=False,
                    oldest_source_date=None,
                    newest_source_date=None,
                )

            # Handler built by the caller (SRP): threads the request's trace onto
            # the gpt-4.1 generation so token usage -> Langfuse cost.
            callback = get_langfuse_callback_handler(trace_id=trace_id, session_id=session_id, user_id=owner)
            answer = await generate_answer(
                query=body.query,
                context=context,
                conversation_history=history,
                date_start=date_start,
                date_end=date_end,
                freshness_warning=retrieval_result["freshness_warning"],
                newest_source_date=retrieval_result["newest_source_date"],
                callbacks=[callback] if callback else None,
            )

            # Date-tag grounding check: a date tag not covered by any cited chunk
            # means the model answered from its own knowledge — discard the answer.
            ungrounded_tags = find_ungrounded_date_tags(answer, citations)
            if ungrounded_tags:
                logger.error(f"rag_chat: answer discarded — ungrounded date tags {ungrounded_tags} not covered by any citation (query='{body.query[:120]}')")
                answer = RAG_REFUSAL_INSUFFICIENT_EVIDENCE
                citations = []

            await manager.add_assistant_message(
                session_id=session_id,
                content=answer,
                citations=citations,
            )

            if trace:
                trace.update(
                    output={RAG_TRACE_OUTPUT_ANSWER: answer},
                    metadata={RAG_TRACE_META_REFUSAL: bool(ungrounded_tags), RAG_TRACE_META_CITATION_COUNT: len(citations)},
                )
            schedule_rag_online_eval(
                session_id=session_id,
                query=body.query,
                answer=answer,
                contexts=[context],
                trace_id=trace_id,
            )

            return RAGChatResponse(
                session_id=session_id,
                answer=answer,
                citations=[_citation_to_response(c) for c in citations],
                freshness_warning=retrieval_result["freshness_warning"],
                oldest_source_date=_iso_date_or_none(retrieval_result["oldest_source_date"]),
                newest_source_date=_iso_date_or_none(retrieval_result["newest_source_date"]),
            )

    except RagCapacityExceeded:
        logger.warning(
            "RAG chat shed at capacity",
            extra={"in_flight": current_in_flight(), "cap": capacity(), "surface": "rest", "session_id": session_id},
        )
        raise HTTPException(
            status_code=HTTP_STATUS_SERVICE_UNAVAILABLE,
            detail=HTTP_DETAIL_RAG_OVERLOADED,
            headers={HTTP_HEADER_RETRY_AFTER: str(get_settings().rag.concurrency_retry_after_seconds)},
        ) from None
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"RAG chat error: {e}", extra={"session_id": session_id})
        raise HTTPException(status_code=HTTP_STATUS_INTERNAL_SERVER_ERROR, detail=HTTP_DETAIL_INTERNAL_ERROR) from e
    finally:
        # Flush the trace on every exit path (success, capacity 503, HTTP errors,
        # and the generic 500) so a request's trace is never left unsent.
        flush_langfuse()


# ============================================================================
# NEWSLETTER INGESTION
# ============================================================================


@router.post(ROUTE_RAG_INGEST_NEWSLETTERS, dependencies=[Depends(require_api_key)])
@limiter.limit(RAG_RATE_LIMIT_INGEST)
async def ingest_newsletters(request: Request, body: RAGNewsletterIngestRequest):
    """Ingest newsletters from MongoDB into RAG chunks."""
    try:
        from rag.ingestion.pipeline import IngestionPipeline
        from rag.sources.newsletter_source import NewsletterSource

        source = NewsletterSource()
        newsletters = await source.list_sources_filtered(
            data_source_name=body.data_source_name,
            limit=body.limit,
            start_date=body.start_date,
            end_date=body.end_date,
        )

        if not newsletters:
            return {
                "message": "No newsletters found matching filters",
                "ingested_count": 0,
                "skipped_count": 0,
                "total_chunks": 0,
            }

        pipeline = IngestionPipeline()
        results = await pipeline.ingest_batch(
            source=source,
            source_ids=[nl["source_id"] for nl in newsletters],
            force_refresh=body.force_refresh,
        )

        ingested_count = sum(1 for r in results if not r.get("skipped") and not r.get("error"))
        skipped_count = sum(1 for r in results if r.get("skipped"))
        total_chunks = sum(r.get("chunks_stored", 0) for r in results)

        return {
            "message": f"Processed {len(results)} newsletters",
            "ingested_count": ingested_count,
            "skipped_count": skipped_count,
            "total_chunks": total_chunks,
            "results": results,
        }

    except Exception as e:
        logger.error(f"Newsletter ingestion failed: {e}")
        raise HTTPException(status_code=HTTP_STATUS_INTERNAL_SERVER_ERROR, detail=HTTP_DETAIL_INTERNAL_ERROR) from e


@router.get(ROUTE_RAG_SOURCES_NEWSLETTERS, dependencies=[Depends(require_api_key)])
@limiter.limit(RAG_RATE_LIMIT_DEFAULT)
async def list_newsletter_sources(request: Request):
    """List ingested newsletters with metadata."""
    try:
        db = await get_database()
        repo = ChunksRepository(db)
        ingested = await repo.list_ingested_sources(str(ContentSourceType.NEWSLETTER))
        return ingested
    except Exception as e:
        logger.error(f"Failed to list newsletter sources: {e}")
        raise HTTPException(status_code=HTTP_STATUS_INTERNAL_SERVER_ERROR, detail=HTTP_DETAIL_INTERNAL_ERROR) from e


# ============================================================================
# CHAT DISCUSSION INGESTION
# ============================================================================


@router.post(ROUTE_RAG_INGEST_CHATS, dependencies=[Depends(require_api_key)])
@limiter.limit(RAG_RATE_LIMIT_INGEST)
async def ingest_chat_discussions(request: Request, body: RAGChatDiscussionIngestRequest):
    """Ingest ranked chat discussions from MongoDB into RAG chunks."""
    try:
        from rag.ingestion.pipeline import IngestionPipeline
        from rag.sources.chat_message_source import ChatMessageSource

        source = ChatMessageSource()
        discussions = await source.list_sources_filtered(
            data_source_name=body.data_source_name,
            limit=body.limit,
            start_date=body.start_date,
            end_date=body.end_date,
            min_ranking_score=body.min_ranking_score,
        )

        if not discussions:
            return {
                "message": "No discussions found matching filters",
                "ingested_count": 0,
                "skipped_count": 0,
                "total_chunks": 0,
            }

        pipeline = IngestionPipeline()
        results = await pipeline.ingest_batch(
            source=source,
            source_ids=[discussion["source_id"] for discussion in discussions],
            force_refresh=body.force_refresh,
        )

        ingested_count = sum(1 for r in results if not r.get("skipped") and not r.get("error"))
        skipped_count = sum(1 for r in results if r.get("skipped"))
        total_chunks = sum(r.get("chunks_stored", 0) for r in results)

        return {
            "message": f"Processed {len(results)} discussions",
            "ingested_count": ingested_count,
            "skipped_count": skipped_count,
            "total_chunks": total_chunks,
            "results": results,
        }

    except Exception as e:
        logger.error(f"Chat discussion ingestion failed: {e}")
        raise HTTPException(status_code=HTTP_STATUS_INTERNAL_SERVER_ERROR, detail=HTTP_DETAIL_INTERNAL_ERROR) from e


@router.get(ROUTE_RAG_SOURCES_CHATS, dependencies=[Depends(require_api_key)])
@limiter.limit(RAG_RATE_LIMIT_DEFAULT)
async def list_chat_sources(request: Request):
    """List ingested chat discussions with metadata."""
    try:
        db = await get_database()
        repo = ChunksRepository(db)
        ingested = await repo.list_ingested_sources(str(ContentSourceType.CHAT_MESSAGE))
        return ingested
    except Exception as e:
        logger.error(f"Failed to list chat discussion sources: {e}")
        raise HTTPException(status_code=HTTP_STATUS_INTERNAL_SERVER_ERROR, detail=HTTP_DETAIL_INTERNAL_ERROR) from e


# ============================================================================
# EVALUATIONS
# ============================================================================


@router.get(ROUTE_RAG_EVALUATIONS, dependencies=[Depends(require_api_key)])
@limiter.limit(RAG_RATE_LIMIT_DEFAULT)
async def get_evaluations(request: Request, session_id: str) -> list[RAGEvaluationResponse]:
    """Get evaluation scores for a session."""
    db = await get_database()
    repo = EvaluationsRepository(db)
    evaluations = await repo.get_session_evaluations(session_id)
    return [
        RAGEvaluationResponse(
            evaluation_id=e.get(RAGEvaluationKeys.EVALUATION_ID, ""),
            session_id=e.get(RAGEvaluationKeys.SESSION_ID, ""),
            scores=e.get(RAGEvaluationKeys.SCORES, {}),
            overall_passed=e.get(RAGEvaluationKeys.OVERALL_PASSED, False),
            status=e.get(RAGEvaluationKeys.STATUS, "pending"),
            duration_ms=e.get(RAGEvaluationKeys.EVALUATION_DURATION_MS, 0),
        )
        for e in evaluations
    ]

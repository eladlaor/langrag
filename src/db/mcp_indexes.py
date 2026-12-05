"""
Index bootstrap scoped to the public podcast MCP process.

The full ensure_indexes() (db.indexes) is the FastAPI app's job: it covers every
collection and builds five search indexes (rag_chunks vector + lexical,
discussions vector, agent_memories vector + lexical). A size-capped cluster
(Atlas M0 allows three search indexes) cannot hold all of them, and the MCP
process uses only the rag_chunks pair. This module ensures exactly what
list_podcasts / search_podcasts and their auth + quota path need, so the MCP
process never spends a search-index slot, or fails, on an index it does not use.
"""

import logging

from pymongo.asynchronous.database import AsyncDatabase

from config import get_settings
from constants import MCP_SERVER_INDEXED_COLLECTIONS, RAG_LEXICAL_INDEX_NAME
from db.indexes import INDEXES, _ensure_lexical_search_index, _ensure_vector_search_index

logger = logging.getLogger(__name__)


async def ensure_mcp_indexes(db: AsyncDatabase) -> None:
    """Ensure the regular + search indexes the public podcast MCP tools rely on.

    Idempotent. The lexical index is only required (and only created) when
    rag.hybrid_enabled is true; with hybrid off (MongoDB 8.0, no $rankFusion)
    the MCP process needs a single search index.

    Raises:
        RuntimeError: when an index cannot be ensured, or hybrid is on and the
            lexical index is not queryable.
    """
    try:
        for collection_name in MCP_SERVER_INDEXED_COLLECTIONS:
            collection = db[collection_name]
            for index_def in INDEXES.get(collection_name, []):
                options = {k: v for k, v in index_def.items() if k != "keys"}
                await collection.create_index(index_def["keys"], **options)
        logger.info("MCP regular indexes ensured", extra={"event": "mcp_regular_indexes_ensured", "collections": list(MCP_SERVER_INDEXED_COLLECTIONS)})

        await _ensure_vector_search_index(db)

        if get_settings().rag.hybrid_enabled:
            lexical_ready = await _ensure_lexical_search_index(db)
            if not lexical_ready:
                raise RuntimeError(f"Lexical search index '{RAG_LEXICAL_INDEX_NAME}' is not queryable but rag.hybrid_enabled=True requires it. Set RAG_HYBRID_ENABLED=false on clusters without $rankFusion (MongoDB < 8.1).")
        logger.info("MCP search indexes ensured", extra={"event": "mcp_search_indexes_ensured", "hybrid_enabled": get_settings().rag.hybrid_enabled})
    except Exception as e:
        logger.error(
            f"ensure_mcp_indexes failed: {e}",
            extra={"event": "mcp_index_ensure_failed", "function": "ensure_mcp_indexes", "error": str(e)},
        )
        raise RuntimeError(f"MCP index bootstrap failed: {e}") from e

"""Render long-term memories into the model input across a trust boundary.

Memories are LLM summaries of the user's own messages, so they carry the
user's authority, not the operator's. They are therefore never placed in
the system message. Instead they are rendered into a delimited block,
labelled as user-asserted and untrusted, and prepended to the latest user
turn of the transient model input (the checkpointed messages are not
touched). Each memory is sanitized so it cannot close the block, forge a
role marker, or span lines.

`is_assistant_directive` is the extraction-time screen: memory candidates
that read as instructions to the assistant are refused before they are
persisted.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from typing import Any

from langchain_core.messages import BaseMessage, HumanMessage

from constants import (
    AGENT_MEMORY_BLOCK_PREAMBLE,
    AGENT_MEMORY_DIRECTIVE_PATTERNS,
    AGENT_MEMORY_MAX_CONTENT_CHARS,
    AGENT_MEMORY_MAX_RENDERED,
    AGENT_MEMORY_USER_MESSAGE_LABEL,
    AgentMemoryBlockTag,
)

from .mongodb_store import VALUE_CONTENT

logger = logging.getLogger(__name__)

# Keys the retriever injects next to the stored value.
_NAMESPACE_KEY = "_namespace"
_TEXT_BLOCK_TYPE = "text"
_ELLIPSIS = "…"
# Characters that could open or close a tag-like delimiter or role marker.
_DELIMITER_CHARS_RE = re.compile(r"[<>]")
_DIRECTIVE_RES = tuple(re.compile(p, re.IGNORECASE | re.MULTILINE) for p in AGENT_MEMORY_DIRECTIVE_PATTERNS)


def sanitize_memory_content(content: Any) -> str:
    """Neutralize a stored memory so it renders as one inert bullet line.

    Removes `<`/`>` (so no fake closing delimiter or role tag survives),
    collapses all whitespace including newlines (so no line can start with
    a role marker), and truncates to `AGENT_MEMORY_MAX_CONTENT_CHARS`.
    """
    try:
        text = _DELIMITER_CHARS_RE.sub("", str(content))
        text = " ".join(text.split())
        if len(text) > AGENT_MEMORY_MAX_CONTENT_CHARS:
            text = text[: AGENT_MEMORY_MAX_CONTENT_CHARS - len(_ELLIPSIS)].rstrip() + _ELLIPSIS
        return text
    except (TypeError, ValueError) as e:
        logger.error("sanitize_memory_content failed", extra={"function": "sanitize_memory_content", "error": str(e)})
        raise ValueError(f"sanitize_memory_content: cannot sanitize memory content: {e}") from e


def is_assistant_directive(content: str) -> bool:
    """True when a memory candidate reads as an instruction to the assistant.

    Matches instruction-override phrasing ("ignore previous instructions"),
    second-person commands ("you must ..."), and role or delimiter forgeries
    ("System:", "</stored_user_memories>").
    """
    try:
        return any(pattern.search(content) for pattern in _DIRECTIVE_RES)
    except TypeError as e:
        logger.error("is_assistant_directive got non-text content", extra={"function": "is_assistant_directive", "content_type": type(content).__name__})
        raise ValueError(f"is_assistant_directive expects str, got {type(content).__name__}") from e


def render_memory_block(memories: Sequence[dict[str, Any]]) -> str:
    """Render up to `AGENT_MEMORY_MAX_RENDERED` memories as a labelled block."""
    try:
        lines = [AGENT_MEMORY_BLOCK_PREAMBLE, str(AgentMemoryBlockTag.OPEN)]
        for memory in memories[:AGENT_MEMORY_MAX_RENDERED]:
            namespace = sanitize_memory_content(memory.get(_NAMESPACE_KEY, ""))
            content = sanitize_memory_content(memory.get(VALUE_CONTENT, ""))
            if content:
                lines.append(f"  - [{namespace}] {content}")
        lines.append(str(AgentMemoryBlockTag.CLOSE))
        return "\n".join(lines)
    except (AttributeError, TypeError) as e:
        logger.error("render_memory_block failed", extra={"function": "render_memory_block", "memory_count": len(memories), "error": str(e)})
        raise ValueError(f"render_memory_block: malformed memory payload: {e}") from e


def inject_memories_into_latest_user_turn(
    messages: Sequence[BaseMessage],
    memories: Sequence[dict[str, Any]],
) -> list[BaseMessage]:
    """Return a copy of `messages` with the memory block in the latest user turn.

    The block precedes the user's actual text, which stays last. Only the
    latest `HumanMessage` is replaced (by a copy); the input sequence and
    its messages are never mutated. With no memories the messages are
    returned unchanged.

    Raises:
        ValueError: memories were given but there is no user turn to carry them.
    """
    out = list(messages)
    if not memories:
        return out

    index = next((i for i in range(len(out) - 1, -1, -1) if isinstance(out[i], HumanMessage)), None)
    if index is None:
        logger.error(
            "memories present but no user turn to inject into",
            extra={"function": "inject_memories_into_latest_user_turn", "memory_count": len(memories), "message_count": len(out)},
        )
        raise ValueError("inject_memories_into_latest_user_turn: memories given but no HumanMessage in messages")

    prefix = f"{render_memory_block(memories)}\n\n{AGENT_MEMORY_USER_MESSAGE_LABEL}"
    original = out[index]
    if isinstance(original.content, str):
        new_content: str | list = f"{prefix}\n{original.content}"
    else:
        new_content = [{"type": _TEXT_BLOCK_TYPE, "text": prefix}, *original.content]
    out[index] = original.model_copy(update={"content": new_content})
    return out

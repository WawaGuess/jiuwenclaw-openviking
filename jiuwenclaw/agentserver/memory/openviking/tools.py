# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Explicit OpenViking tools for agent tool-calling."""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from openjiuwen.core.foundation.tool.tool import tool

from jiuwenclaw.agentserver.memory.openviking.client import get_global_client, OpenVikingClient
from jiuwenclaw.agentserver.memory.openviking.session_mapper import (
    open_claw_session_to_ov_storage_id,
    resolve_agent_id,
)

logger = logging.getLogger(__name__)


def _get_client() -> Optional[OpenVikingClient]:
    return get_global_client()


@tool(
    name="memory_recall",
    description=(
        "Recall relevant memories from the OpenViking long-term memory system. "
        "Use this when the user asks about past work, decisions, preferences, or any context "
        "that may have been stored in previous sessions."
    ),
)
async def memory_recall(
    query: str,
    target_uri: str = "viking://user/memories",
    limit: int = 5,
    score_threshold: float = 0.0,
) -> Dict[str, Any]:
    """Recall relevant memories from OpenViking.

    Args:
        query: Search query.
        target_uri: Memory namespace URI to search.
        limit: Max results to return.
        score_threshold: Minimum relevance score.

    Returns:
        Dict with memories list.
    """
    client = _get_client()
    if client is None:
        return {"memories": [], "error": "OpenViking client not available"}

    try:
        result = await client.find(
            query,
            target_uri=target_uri,
            limit=limit,
            score_threshold=score_threshold,
            agent_id=client.default_agent_id,
        )
        memories = result if isinstance(result, list) else result.get("memories", [])
        simplified: List[Dict[str, Any]] = []
        for m in memories:
            simplified.append(
                {
                    "uri": m.get("uri", ""),
                    "score": m.get("score", 0),
                    "abstract": m.get("abstract", ""),
                }
            )
        return {"memories": simplified}
    except Exception as exc:
        logger.warning("memory_recall failed: %s", exc)
        return {"memories": [], "error": str(exc)}


@tool(
    name="memory_store",
    description=(
        "Store a new memory into the OpenViking long-term memory system. "
        "Use this to persist important facts, decisions, or summaries that should be "
        "available in future sessions."
    ),
)
async def memory_store(
    uri: str,
    content: str,
) -> Dict[str, Any]:
    """Store a memory into OpenViking.

    Args:
        uri: Target URI for the memory (e.g., viking://user/memories/<name>).
        content: Text content to store.

    Returns:
        Dict with status.
    """
    client = _get_client()
    if client is None:
        return {"ok": False, "error": "OpenViking client not available"}

    try:
        result = await client.write(uri, content, agent_id=client.default_agent_id)
        return {"ok": True, "result": result}
    except Exception as exc:
        logger.warning("memory_store failed: %s", exc)
        return {"ok": False, "error": str(exc)}


@tool(
    name="ov_archive_expand",
    description=(
        "Expand a specific OpenViking session archive to retrieve its full content. "
        "Use this when the [Archive Index] indicates a past archive may contain "
        "relevant details and you need the full text."
    ),
)
async def ov_archive_expand(
    session_id: str,
    archive_id: str,
) -> Dict[str, Any]:
    """Expand an OpenViking session archive.

    Args:
        session_id: JiuwenClaw session ID.
        archive_id: Archive ID to expand.

    Returns:
        Dict with archive content or error.
    """
    client = _get_client()
    if client is None:
        return {"ok": False, "error": "OpenViking client not available"}

    ov_session_id = open_claw_session_to_ov_storage_id(session_id)
    agent_id = resolve_agent_id(session_id, None, client.default_agent_id)

    try:
        result = await client.get_session_archive(
            ov_session_id,
            archive_id,
            agent_id=agent_id,
        )
        return {"ok": True, "archive": result}
    except Exception as exc:
        logger.warning("ov_archive_expand failed: %s", exc)
        return {"ok": False, "error": str(exc)}


@tool(
    name="ov_read_uri",
    description=(
        "Read the full content of a specific OpenViking URI. "
        "Use this when a recalled memory abstract is insufficient and you need the complete text."
    ),
)
async def ov_read_uri(
    uri: str,
) -> Dict[str, Any]:
    """Read full content from an OpenViking URI.

    Args:
        uri: URI to read.

    Returns:
        Dict with content or error.
    """
    client = _get_client()
    if client is None:
        return {"ok": False, "error": "OpenViking client not available"}

    try:
        text = await client.read(uri, agent_id=client.default_agent_id)
        return {"ok": True, "content": text}
    except Exception as exc:
        logger.warning("ov_read_uri failed: %s", exc)
        return {"ok": False, "error": str(exc)}


def get_decorated_tools() -> List[Any]:
    """Return all OpenViking tools decorated with @tool."""
    return [memory_recall, memory_store, ov_archive_expand, ov_read_uri]

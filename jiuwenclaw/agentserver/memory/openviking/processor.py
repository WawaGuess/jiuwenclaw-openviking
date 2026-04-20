# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

# LEGACY NOTICE:
# 本文件仅在 develop 分支（使用 DeepAgent + ContextEngine 运行时）中生效。
# officeclaw 分支通过 interface.py / react_agent.py 手动注入 OpenViking，
# 不经过 ContextProcessor 管道。保留本文件仅作分支合并兼容，无需维护。

"""OpenViking ContextProcessor — implements assemble() semantics."""

from __future__ import annotations

import json
import logging
from typing import Any, List, Tuple

from pydantic import BaseModel

from openjiuwen.core.context_engine.base import ContextWindow, ModelContext
from openjiuwen.core.context_engine.context_engine import ContextEngine
from openjiuwen.core.context_engine.processor.base import ContextProcessor
from openjiuwen.core.foundation.llm import (
    AssistantMessage,
    BaseMessage,
    ToolCall,
    ToolMessage,
    UserMessage,
)

from jiuwenclaw.agentserver.memory.openviking.client import get_global_client
from jiuwenclaw.agentserver.memory.openviking.config import OpenVikingConfig
from jiuwenclaw.agentserver.memory.openviking.session_mapper import (
    open_claw_session_to_ov_storage_id,
    resolve_agent_id,
)

logger = logging.getLogger(__name__)


class OpenVikingProcessorConfig(BaseModel):
    """Configuration schema for OpenVikingContextProcessor."""

    enabled: bool = True


try:

    @ContextEngine.register_processor(OpenVikingProcessorConfig)
    class OpenVikingContextProcessor(ContextProcessor):
        """Replaces the full message history with OpenViking's compressed view."""

        def __init__(self, config: OpenVikingProcessorConfig) -> None:
            super().__init__(config)
            self._config = config

        async def trigger_get_context_window(
            self,
            context: ModelContext,
            context_window: ContextWindow,
            **kwargs: Any,
        ) -> bool:
            if not self._config.enabled:
                return False
            client = get_global_client()
            return client is not None

        async def on_get_context_window(
            self,
            context: ModelContext,
            context_window: ContextWindow,
            **kwargs: Any,
        ) -> Tuple[None, ContextWindow]:
            client = get_global_client()
            if client is None:
                return None, context_window

            session_id = context.session_id()
            ov_session_id = open_claw_session_to_ov_storage_id(session_id)
            agent_id = resolve_agent_id(session_id, None, client.default_agent_id)

            try:
                ctx = await client.get_session_context(
                    ov_session_id,
                    token_budget=128_000,
                    agent_id=agent_id,
                )
            except Exception as exc:
                logger.warning(
                    "OpenViking get_session_context failed for %s: %s", ov_session_id, exc
                )
                return None, context_window

            new_messages: List[BaseMessage] = []

            overview = ctx.get("latest_archive_overview") or ""
            if overview:
                new_messages.append(
                    UserMessage(
                        role="user",
                        content=f"[Session History Summary]\n{overview}",
                    )
                )

            # Note: newer OpenViking no longer returns pre_archive_abstracts;
            # we keep the field lookup for backward compatibility.
            pre_abstracts = ctx.get("pre_archive_abstracts") or []
            if pre_abstracts:
                lines = []
                for i, abstract in enumerate(pre_abstracts, start=1):
                    lines.append(f"archive_{i:03d}: {abstract}")
                new_messages.append(
                    UserMessage(
                        role="user",
                        content="[Archive Index]\n" + "\n".join(lines),
                    )
                )

            ov_messages = ctx.get("messages") or []
            if ov_messages:
                new_messages.extend(_convert_ov_messages_to_openjiuwen(ov_messages))

            new_messages = _sanitize_tool_use_result_pairing(new_messages)

            context_window.context_messages = new_messages
            return None, context_window

        def load_state(self, state: dict) -> None:
            pass

        def save_state(self) -> dict:
            return {}

except Exception as _exc:
    logger.warning(
        "Failed to register OpenVikingContextProcessor with ContextEngine: %s. "
        "Assemble() semantics will not be available.",
        _exc,
    )
    OpenVikingContextProcessor = None  # type: ignore[misc,assignment]


def _convert_ov_messages_to_openjiuwen(
    ov_messages: List[dict],
) -> List[BaseMessage]:
    """Convert OpenViking session messages to openjiuwen BaseMessage list."""
    result: List[BaseMessage] = []

    for msg in ov_messages:
        role = msg.get("role")
        parts = msg.get("parts", [])

        text_chunks: List[str] = []
        tool_calls: List[ToolCall] = []
        tool_results: List[ToolMessage] = []

        for p in parts:
            ptype = p.get("type")
            if ptype == "text":
                text_chunks.append(p.get("text", ""))
            elif ptype == "context":
                text_chunks.append(p.get("abstract", ""))
            elif ptype == "tool":
                tool_id = p.get("tool_id") or ""
                tool_name = p.get("tool_name") or ""
                tool_input = p.get("tool_input")
                tool_output = p.get("tool_output", "")
                tool_status = p.get("tool_status", "")

                if tool_status in ("pending", "running") or not tool_output:
                    tool_calls.append(
                        ToolCall(
                            id=tool_id,
                            type="function",
                            name=tool_name,
                            arguments=json.dumps(tool_input, ensure_ascii=False)
                            if tool_input is not None
                            else "{}",
                        )
                    )
                else:
                    tool_results.append(
                        ToolMessage(
                            role="tool",
                            content=str(tool_output),
                            tool_call_id=tool_id,
                        )
                    )

        content = "\n".join(text_chunks).strip()

        if role == "user":
            result.append(UserMessage(role="user", content=content))
        elif role == "assistant":
            if content or tool_calls:
                result.append(
                    AssistantMessage(
                        role="assistant",
                        content=content,
                        tool_calls=tool_calls if tool_calls else None,
                    )
                )
            result.extend(tool_results)

    return result


def _sanitize_tool_use_result_pairing(
    messages: List[BaseMessage],
) -> List[BaseMessage]:
    """Ensure every tool_call is followed by its tool_result and vice versa."""
    # Collect all tool_call ids from assistant messages
    call_ids = set()
    for msg in messages:
        if isinstance(msg, AssistantMessage) and msg.tool_calls:
            for tc in msg.tool_calls:
                if tc.id:
                    call_ids.add(tc.id)

    # Collect all tool_result ids
    result_ids = set()
    for msg in messages:
        if isinstance(msg, ToolMessage) and msg.tool_call_id:
            result_ids.add(msg.tool_call_id)

    fixed: List[BaseMessage] = []
    for msg in messages:
        fixed.append(msg)
        if isinstance(msg, AssistantMessage) and msg.tool_calls:
            for tc in msg.tool_calls:
                if tc.id and tc.id not in result_ids:
                    # Missing result → synthesize one
                    fixed.append(
                        ToolMessage(
                            role="tool",
                            content="(no output)",
                            tool_call_id=tc.id or "",
                        )
                    )

    # If there are results without preceding calls, prepend a dummy assistant
    existing_call_ids = set()
    for msg in fixed:
        if isinstance(msg, AssistantMessage) and msg.tool_calls:
            for tc in msg.tool_calls:
                if tc.id:
                    existing_call_ids.add(tc.id)

    prepend: List[BaseMessage] = []
    for msg in fixed:
        if isinstance(msg, ToolMessage) and msg.tool_call_id not in existing_call_ids:
            prepend.append(
                AssistantMessage(
                    role="assistant",
                    content="",
                    tool_calls=[
                        ToolCall(
                            id=msg.tool_call_id,
                            type="function",
                            name="unknown",
                            arguments="{}",
                        )
                    ],
                )
            )
            existing_call_ids.add(msg.tool_call_id)

    return prepend + fixed

# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

# LEGACY NOTICE:
# 本文件仅在 develop 分支（使用 DeepAgentRail 运行时）中生效。
# officeclaw 分支的 JiuClawReActAgent 直接继承 openjiuwen.ReActAgent，
# 没有 Rail 生命周期钩子（before_invoke / after_invoke）。保留本文件仅作分支合并兼容。
# 其中 _RELEVANT_MEMORIES_BLOCK 正则（L37）已被迁移到 interface.py。

"""OpenViking MemoryRail — auto-recall + afterTurn capture."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, List, Optional

from openjiuwen.core.foundation.llm import (
    AssistantMessage,
    BaseMessage,
    ToolCall,
    ToolMessage,
    UserMessage,
)
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, InvokeInputs
from openjiuwen.harness.prompts import PromptSection
from openjiuwen.harness.rails.base import DeepAgentRail

from openjiuwen.core.runner import Runner

from jiuwenclaw.agentserver.memory.openviking.client import get_global_client, OpenVikingClient
from jiuwenclaw.agentserver.memory.openviking.config import OpenVikingConfig
from jiuwenclaw.agentserver.memory.openviking.session_mapper import (
    open_claw_session_to_ov_storage_id,
    resolve_agent_id,
)
from jiuwenclaw.agentserver.memory.openviking.tools import get_decorated_tools

logger = logging.getLogger(__name__)

# Regex to strip injected memory blocks that may have been accidentally echoed.
_RELEVANT_MEMORIES_BLOCK = re.compile(
    r"<relevant-memories>.*?</relevant-memories>", re.DOTALL | re.IGNORECASE
)


class OpenVikingMemoryRail(DeepAgentRail):
    """Rail that auto-recalls OpenViking memories and captures turns."""

    priority = 80

    def __init__(self, config: OpenVikingConfig) -> None:
        super().__init__()
        self._config = config
        self._client = get_global_client()
        self.system_prompt_builder: Any = None
        self._prefetch_task: Optional[asyncio.Task[str]] = None
        self._pre_message_count: Optional[int] = None

    def init(self, agent) -> None:
        self.system_prompt_builder = getattr(agent, "system_prompt_builder", None)
        self._register_tools(agent)

    def uninit(self, agent) -> None:  # noqa: ARG002
        if self.system_prompt_builder is not None:
            self.system_prompt_builder.remove_section("openviking_memory")
        self.system_prompt_builder = None
        self._prefetch_task = None
        self._pre_message_count = None

    def _register_tools(self, agent) -> None:
        if not hasattr(agent, "ability_manager"):
            logger.warning("[OpenVikingMemoryRail] Agent has no ability_manager")
            return
        try:
            for tool in get_decorated_tools():
                try:
                    tool_card = getattr(tool, "card", None)
                    if not tool_card:
                        logger.warning("[OpenVikingMemoryRail] Tool %s has no card", tool.__name__)
                        continue
                    existing = Runner.resource_mgr.get_tool(tool_card.id)
                    if existing is None:
                        Runner.resource_mgr.add_tool(tool)
                    agent.ability_manager.add(tool_card)
                    logger.info("[OpenVikingMemoryRail] Registered tool: %s", tool_card.name)
                except Exception as exc:
                    logger.warning("[OpenVikingMemoryRail] Failed to register tool %s: %s", tool.__name__, exc)
        except Exception as exc:
            logger.error("[OpenVikingMemoryRail] Failed to register tools: %s", exc)

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        logger.info("[OpenVikingMemoryRail] before_invoke called")
        if self._client is None or not self._config.auto_capture:
            logger.info("[OpenVikingMemoryRail] before_invoke skipped: client=%s auto_capture=%s", self._client is not None, self._config.auto_capture)
            return
        # Skip recall for cron / heartbeat
        if isinstance(ctx.inputs, InvokeInputs) and (
            ctx.inputs.is_cron() or ctx.inputs.is_heartbeat()
        ):
            logger.info("[OpenVikingMemoryRail] before_invoke skipped: cron/heartbeat")
            return

        query = _extract_latest_user_text(ctx)
        logger.info("[OpenVikingMemoryRail] before_invoke query=%s", query)
        if query and len(query) >= 5:
            self._prefetch_task = asyncio.create_task(
                self._do_recall(query), name="ov_recall"
            )

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        logger.info("[OpenVikingMemoryRail] before_model_call called")
        if self.system_prompt_builder is None:
            logger.info("[OpenVikingMemoryRail] before_model_call skipped: no system_prompt_builder")
            return

        # Record message count on the first model call of this turn.
        if self._pre_message_count is None and ctx.context is not None:
            self._pre_message_count = len(ctx.context.get_messages())
            logger.info("[OpenVikingMemoryRail] before_model_call recorded pre_message_count=%s", self._pre_message_count)

        if self._prefetch_task is not None:
            try:
                block = await self._prefetch_task
            except Exception as exc:
                logger.warning("OpenViking recall prefetch failed: %s", exc)
                block = ""
            self._prefetch_task = None

            if block:
                self.system_prompt_builder.remove_section("openviking_memory")
                self.system_prompt_builder.add_section(
                    PromptSection(
                        name="openviking_memory",
                        content={"cn": block, "en": block},
                        priority=85,
                    )
                )

    async def after_invoke(self, ctx: AgentCallbackContext) -> None:
        logger.info("[OpenVikingMemoryRail] after_invoke called")
        if self._client is None or not self._config.auto_capture:
            logger.info("[OpenVikingMemoryRail] after_invoke skipped: client=%s auto_capture=%s", self._client is not None, self._config.auto_capture)
            return

        # Skip cron / heartbeat
        if isinstance(ctx.inputs, InvokeInputs) and (
            ctx.inputs.is_cron() or ctx.inputs.is_heartbeat()
        ):
            logger.info("[OpenVikingMemoryRail] after_invoke skipped: cron/heartbeat")
            return

        session_id = _get_session_id(ctx)
        logger.info("[OpenVikingMemoryRail] after_invoke session_id=%s", session_id)
        if not session_id:
            return

        # Resolve messages: ctx.context is available in single-round mode,
        # but may be None in task-loop mode. Fall back to the inner ReActAgent's context_engine.
        messages = None
        if ctx.context is not None:
            messages = ctx.context.get_messages()
        elif ctx.agent is not None and ctx.session is not None:
            react_agent = getattr(ctx.agent, "react_agent", None)
            if react_agent is not None:
                context_engine = getattr(react_agent, "context_engine", None)
                if context_engine is not None:
                    try:
                        model_ctx = context_engine.get_context(session_id=session_id)
                        if model_ctx is not None:
                            messages = model_ctx.get_messages()
                    except Exception as exc:
                        logger.warning("[OpenVikingMemoryRail] Failed to get messages from context_engine: %s", exc)

        if not messages:
            logger.info("[OpenVikingMemoryRail] after_invoke skipped: no messages available")
            return

        ov_session_id = open_claw_session_to_ov_storage_id(session_id)
        agent_id = resolve_agent_id(session_id, None, self._client.default_agent_id)

        current_count = len(messages)
        start_idx = self._pre_message_count if self._pre_message_count is not None else current_count
        new_messages = messages[start_idx:]
        logger.info("[OpenVikingMemoryRail] after_invoke current_count=%s start_idx=%s new_messages=%s", current_count, start_idx, len(new_messages))

        if not new_messages:
            self._pre_message_count = None
            logger.info("[OpenVikingMemoryRail] after_invoke skipped: no new messages")
            return

        try:
            ov_messages = _convert_openjiuwen_messages_to_ov(new_messages)
            logger.info("[OpenVikingMemoryRail] after_invoke writing %s messages to ov_session_id=%s", len(ov_messages), ov_session_id)
            for ov_msg in ov_messages:
                parts = ov_msg.get("parts", [])
                # Clean any accidentally echoed memory blocks
                for p in parts:
                    if p.get("type") == "text":
                        p["text"] = _clean_injected_blocks(p.get("text", ""))
                await self._client.add_session_message(
                    ov_session_id,
                    ov_msg["role"],
                    parts,
                    agent_id=agent_id,
                )
        except Exception as exc:
            logger.warning("OpenViking afterTurn write failed: %s", exc)

        try:
            session_info = await self._client.get_session(ov_session_id, agent_id=agent_id)
            pending_tokens = session_info.get("pending_tokens", 0)
            if pending_tokens >= self._config.commit_token_threshold:
                asyncio.create_task(
                    self._client.commit_session(ov_session_id, agent_id=agent_id),
                    name="ov_commit",
                )
                logger.info(
                    "OpenViking async commit triggered for %s (pending_tokens=%s)",
                    ov_session_id,
                    pending_tokens,
                )
        except Exception as exc:
            logger.warning("OpenViking afterTurn commit check failed: %s", exc)

        self._pre_message_count = None

    async def _do_recall(self, query: str) -> str:
        if self._client is None:
            return ""

        candidate_limit = max(self._config.recall_limit * 4, 20)
        all_memories: List[dict[str, Any]] = []

        for target_uri in self._config.recall_target_uris:
            try:
                result = await self._client.find(
                    query,
                    target_uri=target_uri,
                    limit=candidate_limit,
                    score_threshold=0.0,
                    agent_id=self._client.default_agent_id,
                )
                memories = result.get("memories", []) if isinstance(result, dict) else []
                all_memories.extend(memories)
            except Exception as exc:
                logger.warning("OpenViking find failed for %s: %s", target_uri, exc)

        # Deduplicate by uri
        seen: set[str] = set()
        unique: List[dict[str, Any]] = []
        for m in all_memories:
            uri = m.get("uri")
            if uri and uri not in seen:
                seen.add(uri)
                unique.append(m)

        # Filter and sort by score descending
        filtered = [
            m for m in unique if m.get("score", 0) >= self._config.recall_score_threshold
        ]
        filtered.sort(key=lambda m: m.get("score", 0), reverse=True)

        lines: List[str] = []
        total_tokens = 0
        for m in filtered[: self._config.recall_limit * 2]:
            uri = m.get("uri", "")
            text = ""
            if self._config.recall_prefer_abstract:
                try:
                    text = await self._client.overview(uri, agent_id=self._client.default_agent_id)
                except Exception:
                    text = m.get("overview", "") or m.get("abstract", "") or ""
                if not text:
                    try:
                        text = await self._client.read(uri, agent_id=self._client.default_agent_id)
                    except Exception:
                        pass
            else:
                try:
                    text = await self._client.read(uri, agent_id=self._client.default_agent_id)
                except Exception:
                    text = m.get("overview", "") or m.get("abstract", "") or ""

            text = (text or "").strip()
            if not text:
                continue

            if len(text) > self._config.recall_max_content_chars:
                text = text[: self._config.recall_max_content_chars] + "..."

            line = f"- {uri}: {text}"
            tokens = max(1, len(line) // 4)
            if total_tokens + tokens > self._config.recall_token_budget and lines:
                break
            lines.append(line)
            total_tokens += tokens

        if not lines:
            return ""

        return (
            "<relevant-memories>\n"
            "The following OpenViking memories may be relevant:\n"
            + "\n".join(lines)
            + "\n</relevant-memories>"
        )


def _extract_latest_user_text(ctx: AgentCallbackContext) -> str:
    """Extract the latest user query from callback context."""
    if isinstance(ctx.inputs, InvokeInputs):
        q = ctx.inputs.query
        if isinstance(q, str):
            return q.strip()
        # InteractiveInput case
        if hasattr(q, "text") and q.text:
            return str(q.text).strip()
    if isinstance(ctx.inputs, dict):
        q = ctx.inputs.get("query")
        if isinstance(q, str):
            return q.strip()
    return ""


def _get_session_id(ctx: AgentCallbackContext) -> Optional[str]:
    """Resolve session ID from callback context."""
    if ctx.session is not None and hasattr(ctx.session, "get_session_id"):
        return ctx.session.get_session_id()
    if isinstance(ctx.inputs, InvokeInputs):
        return ctx.inputs.conversation_id
    if isinstance(ctx.inputs, dict):
        return ctx.inputs.get("conversation_id") or ctx.inputs.get("session_id")
    return None


def _clean_injected_blocks(text: str) -> str:
    """Remove any echoed <relevant-memories> blocks."""
    return _RELEVANT_MEMORIES_BLOCK.sub("", text).strip()


def _convert_openjiuwen_messages_to_ov(
    messages: List[BaseMessage],
) -> List[dict[str, Any]]:
    """Convert openjiuwen messages to OpenViking message dicts."""
    result: List[dict[str, Any]] = []
    pending_tool_inputs: dict[str, tuple[str, dict[str, Any]]] = {}

    for msg in messages:
        if isinstance(msg, UserMessage):
            result.append(
                {
                    "role": "user",
                    "parts": [{"type": "text", "text": str(msg.content or "")}],
                }
            )
        elif isinstance(msg, AssistantMessage):
            parts: List[dict[str, Any]] = []
            if msg.content:
                parts.append({"type": "text", "text": str(msg.content)})
            if msg.tool_calls:
                for tc in msg.tool_calls:
                    tool_id = tc.id or ""
                    tool_name = tc.name or ""
                    try:
                        tool_input = json.loads(tc.arguments) if tc.arguments else {}
                    except json.JSONDecodeError:
                        tool_input = {}
                    pending_tool_inputs[tool_id] = (tool_name, tool_input)
                    parts.append(
                        {
                            "type": "tool",
                            "tool_id": tool_id,
                            "tool_name": tool_name,
                            "tool_input": tool_input,
                            "tool_status": "pending",
                        }
                    )
            result.append({"role": "assistant", "parts": parts})
        elif isinstance(msg, ToolMessage):
            tool_id = msg.tool_call_id or ""
            tool_name, tool_input = pending_tool_inputs.get(tool_id, ("unknown", {}))
            result.append(
                {
                    "role": "assistant",
                    "parts": [
                        {
                            "type": "tool",
                            "tool_id": tool_id,
                            "tool_name": tool_name,
                            "tool_input": tool_input,
                            "tool_output": str(msg.content or ""),
                            "tool_status": "success",
                        }
                    ],
                }
            )

    return result

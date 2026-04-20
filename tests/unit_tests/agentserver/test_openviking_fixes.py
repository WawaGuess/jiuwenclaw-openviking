# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for the 6 OpenViking fix issues (without requiring interface.py full import).

These tests cover:
- _serialize_messages_for_capture (react_agent.py)
- _compact_context_for_openviking (react_agent.py)
- _assemble_openviking_context cache (react_agent.py)
- _sanitize_echoed_memory_blocks (interface.py static method, reimplemented inline)
- session_mapper short-hash + prefix mapping and persistence
"""

import asyncio
import json
import os
import re
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.core.foundation.llm import (
    AssistantMessage,
    SystemMessage,
    ToolCall,
    ToolMessage,
    UserMessage,
)

from jiuwenclaw.agentserver.memory.openviking.session_mapper import (
    open_claw_session_to_ov_storage_id,
    persist_session_mapping,
    resolve_original_session_id,
)


# ---------------------------------------------------------------------------
# Inline copy of _sanitize_echoed_memory_blocks to avoid importing interface.py
# ---------------------------------------------------------------------------

_RELEVANT_MEMORIES_BLOCK = re.compile(
    r"<relevant-memories>.*?</relevant-memories>", re.DOTALL | re.IGNORECASE
)


def _sanitize_echoed_memory_blocks(text: str) -> str:
    if not text:
        return text
    cleaned = _RELEVANT_MEMORIES_BLOCK.sub("", text)
    return cleaned.strip()


# ---------------------------------------------------------------------------
# _sanitize_echoed_memory_blocks
# ---------------------------------------------------------------------------

class TestSanitizeEchoedMemoryBlocks:
    """Test memory block echo sanitization."""

    @staticmethod
    def test_removes_relevant_memories_block():
        text = (
            "Some answer\n"
            "<relevant-memories>\n"
            "The following OpenViking memories may be relevant:\n"
            "- viking://foo: bar\n"
            "</relevant-memories>\n"
            "More answer"
        )
        result = _sanitize_echoed_memory_blocks(text)
        assert "<relevant-memories>" not in result
        assert "</relevant-memories>" not in result
        assert "Some answer" in result
        assert "More answer" in result

    @staticmethod
    def test_case_insensitive_match():
        text = "<RELEVANT-MEMORIES>foo</RELEVANT-MEMORIES>"
        result = _sanitize_echoed_memory_blocks(text)
        assert result.strip() == ""

    @staticmethod
    def test_multiline_block():
        text = "start\n<relevant-memories>\nline1\nline2\n</relevant-memories>\nend"
        result = _sanitize_echoed_memory_blocks(text)
        assert "<relevant-memories>" not in result
        assert "start" in result
        assert "end" in result

    @staticmethod
    def test_empty_and_none_input():
        assert _sanitize_echoed_memory_blocks("") == ""
        assert _sanitize_echoed_memory_blocks("no block") == "no block"


# ---------------------------------------------------------------------------
# _serialize_messages_for_capture (react_agent.py)
# ---------------------------------------------------------------------------

class TestSerializeMessagesForCapture:
    """Test JiuClawReActAgent._serialize_messages_for_capture."""

    @staticmethod
    def test_serializes_user_and_assistant():
        from jiuwenclaw.agentserver.react_agent import JiuClawReActAgent
        msgs = [
            UserMessage(content="hello"),
            AssistantMessage(content="hi", tool_calls=[]),
        ]
        result = JiuClawReActAgent._serialize_messages_for_capture(msgs)
        assert result == [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
        ]

    @staticmethod
    def test_includes_tool_calls_in_assistant():
        from jiuwenclaw.agentserver.react_agent import JiuClawReActAgent
        tc = ToolCall(id="tc1", type="function", name="search", arguments='{"q": "test"}')
        msgs = [
            AssistantMessage(content="", tool_calls=[tc]),
        ]
        result = JiuClawReActAgent._serialize_messages_for_capture(msgs)
        assert result[0]["role"] == "assistant"
        assert "[tool_call] search" in result[0]["content"]

    @staticmethod
    def test_serializes_tool_message():
        from jiuwenclaw.agentserver.react_agent import JiuClawReActAgent
        msgs = [
            ToolMessage(content="result", tool_call_id="tc1"),
        ]
        result = JiuClawReActAgent._serialize_messages_for_capture(msgs)
        assert result[0]["role"] == "tool"
        assert result[0]["content"] == "result"
        assert result[0]["tool_call_id"] == "tc1"

    @staticmethod
    def test_skips_system_messages():
        from jiuwenclaw.agentserver.react_agent import JiuClawReActAgent
        msgs = [
            SystemMessage(content="sys"),
            UserMessage(content="hello"),
        ]
        result = JiuClawReActAgent._serialize_messages_for_capture(msgs)
        assert len(result) == 1
        assert result[0]["role"] == "user"

    @staticmethod
    def test_skips_empty_content():
        from jiuwenclaw.agentserver.react_agent import JiuClawReActAgent
        msgs = [
            UserMessage(content="  "),
            AssistantMessage(content="", tool_calls=[]),
        ]
        result = JiuClawReActAgent._serialize_messages_for_capture(msgs)
        assert result == []


# ---------------------------------------------------------------------------
# _compact_context_for_openviking (react_agent.py)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestCompactContextForOpenViking:
    """Test JiuClawReActAgent._compact_context_for_openviking."""

    @staticmethod
    async def test_compacts_old_history():
        from jiuwenclaw.agentserver.react_agent import JiuClawReActAgent
        agent = MagicMock(spec=JiuClawReActAgent)
        agent._compact_context_for_openviking = JiuClawReActAgent._compact_context_for_openviking

        old_msgs = [
            SystemMessage(content="sys"),
            UserMessage(content="old question"),
            AssistantMessage(content="old answer", tool_calls=[]),
            UserMessage(content="current question"),
        ]
        context = MagicMock()
        context.messages = old_msgs

        await agent._compact_context_for_openviking(agent, context)

        assert len(context.messages) == 2
        assert isinstance(context.messages[0], SystemMessage)
        assert isinstance(context.messages[1], UserMessage)
        assert context.messages[1].content == "current question"

    @staticmethod
    async def test_noop_when_no_messages_attr():
        from jiuwenclaw.agentserver.react_agent import JiuClawReActAgent
        agent = MagicMock(spec=JiuClawReActAgent)
        agent._compact_context_for_openviking = JiuClawReActAgent._compact_context_for_openviking

        context = MagicMock()
        del context.messages

        await agent._compact_context_for_openviking(agent, context)

    @staticmethod
    async def test_noop_when_only_current_messages():
        from jiuwenclaw.agentserver.react_agent import JiuClawReActAgent
        agent = MagicMock(spec=JiuClawReActAgent)
        agent._compact_context_for_openviking = JiuClawReActAgent._compact_context_for_openviking

        context = MagicMock()
        context.messages = [
            SystemMessage(content="sys"),
            UserMessage(content="current"),
        ]

        await agent._compact_context_for_openviking(agent, context)
        assert len(context.messages) == 2


# ---------------------------------------------------------------------------
# _assemble_openviking_context caching (react_agent.py)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestAssembleOpenVikingCache:
    """Test TTL caching in _assemble_openviking_context."""

    @staticmethod
    async def test_cache_hit_returns_same_result():
        from jiuwenclaw.agentserver.react_agent import JiuClawReActAgent
        client = MagicMock()
        client.default_agent_id = "default"
        client.get_session_context = AsyncMock(return_value={
            "latest_archive_overview": "Overview",
            "pre_archive_abstracts": [],
        })

        with patch("jiuwenclaw.agentserver.react_agent.get_global_client", return_value=client):
            agent = MagicMock(spec=JiuClawReActAgent)
            agent._assemble_openviking_context = JiuClawReActAgent._assemble_openviking_context
            agent._ov_assemble_cache = {}
            agent._ov_assemble_cache_ttl = 5.0

            result1 = await agent._assemble_openviking_context(agent, "sess_123")
            result2 = await agent._assemble_openviking_context(agent, "sess_123")

            assert client.get_session_context.await_count == 1
            assert result1 == result2

    @staticmethod
    async def test_cache_miss_after_ttl_expired():
        from jiuwenclaw.agentserver.react_agent import JiuClawReActAgent
        client = MagicMock()
        client.default_agent_id = "default"
        client.get_session_context = AsyncMock(return_value={
            "latest_archive_overview": "Overview",
            "pre_archive_abstracts": [],
        })

        with patch("jiuwenclaw.agentserver.react_agent.get_global_client", return_value=client):
            agent = MagicMock(spec=JiuClawReActAgent)
            agent._assemble_openviking_context = JiuClawReActAgent._assemble_openviking_context
            agent._ov_assemble_cache = {}
            agent._ov_assemble_cache_ttl = 0.0

            await agent._assemble_openviking_context(agent, "sess_123")
            await agent._assemble_openviking_context(agent, "sess_123")

            assert client.get_session_context.await_count == 2

    @staticmethod
    async def test_cache_isolated_by_session():
        from jiuwenclaw.agentserver.react_agent import JiuClawReActAgent
        client = MagicMock()
        client.default_agent_id = "default"
        client.get_session_context = AsyncMock(return_value={
            "latest_archive_overview": "Overview",
            "pre_archive_abstracts": [],
        })

        with patch("jiuwenclaw.agentserver.react_agent.get_global_client", return_value=client):
            agent = MagicMock(spec=JiuClawReActAgent)
            agent._assemble_openviking_context = JiuClawReActAgent._assemble_openviking_context
            agent._ov_assemble_cache = {}
            agent._ov_assemble_cache_ttl = 5.0

            await agent._assemble_openviking_context(agent, "sess_a")
            await agent._assemble_openviking_context(agent, "sess_b")

            assert client.get_session_context.await_count == 2


# ---------------------------------------------------------------------------
# Session ID mapping readability (session_mapper.py)
# ---------------------------------------------------------------------------

class TestSessionIdMapping:
    """Test improved session ID mapping with short hash + readable prefix."""

    @staticmethod
    def test_uuid_session_id_unchanged():
        uuid_sess = "550e8400-E29b-41d4-a716-446655440000"
        result = open_claw_session_to_ov_storage_id(uuid_sess)
        assert result == uuid_sess.lower()

    @staticmethod
    def test_non_uuid_gets_prefix_and_short_hash():
        result = open_claw_session_to_ov_storage_id("session_abc_123")
        assert "--" in result
        prefix, short_hash = result.split("--", 1)
        assert prefix == "session_abc_123"
        assert len(short_hash) == 12
        assert all(c in "0123456789abcdef" for c in short_hash)

    @staticmethod
    def test_long_non_uuid_truncates_prefix():
        long_id = "a" * 100
        result = open_claw_session_to_ov_storage_id(long_id)
        prefix, _ = result.split("--", 1)
        assert len(prefix) == 20

    @staticmethod
    def test_persist_and_resolve_roundtrip(tmp_path):
        workspace = str(tmp_path)
        original = "my_session_123"
        ov_id = open_claw_session_to_ov_storage_id(original)

        persist_session_mapping(workspace, original, ov_id)
        resolved = resolve_original_session_id(workspace, ov_id)

        assert resolved == original

    @staticmethod
    def test_resolve_returns_none_for_unknown_id(tmp_path):
        workspace = str(tmp_path)
        assert resolve_original_session_id(workspace, "unknown--abc123") is None

    @staticmethod
    def test_persist_overwrites_existing_mapping(tmp_path):
        workspace = str(tmp_path)
        ov_id = "prefix--hash123"
        persist_session_mapping(workspace, "old_value", ov_id)
        persist_session_mapping(workspace, "new_value", ov_id)
        assert resolve_original_session_id(workspace, ov_id) == "new_value"

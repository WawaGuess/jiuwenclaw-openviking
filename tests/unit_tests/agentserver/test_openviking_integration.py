# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for OpenViking integration in interface.py and react_agent.py.

These tests use mocks to avoid requiring a real OpenViking server.
"""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.core.foundation.llm import SystemMessage, UserMessage, AssistantMessage, ToolMessage

from jiuwenclaw.agentserver.memory.openviking.config import OpenVikingConfig
from jiuwenclaw.agentserver.memory.openviking.session_mapper import (
    open_claw_session_to_ov_storage_id,
    persist_session_mapping,
    resolve_original_session_id,
)

import jiuwenclaw.agentserver.interface as _interface_module


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def ov_config():
    """Default OpenVikingConfig fixture."""
    return OpenVikingConfig(
        enabled=True,
        base_url="http://127.0.0.1:9045",
        port=9045,
        commit_token_threshold=200,
        recall_limit=5,
        recall_token_budget=2048,
        recall_max_content_chars=500,
        recall_score_threshold=0.0,
        recall_prefer_abstract=True,
        auto_capture=True,
        capture_max_length=10000,
    )


@pytest.fixture
def mock_ov_client():
    """Mock OpenVikingClient with async methods."""
    client = MagicMock()
    client.default_agent_id = "default"
    client.find = AsyncMock(return_value={"memories": []})
    client.overview = AsyncMock(return_value="")
    client.read = AsyncMock(return_value="")
    client.add_session_message = AsyncMock(return_value={})
    client.get_session = AsyncMock(return_value={"pending_tokens": 0})
    client.commit_session = AsyncMock(return_value={})
    client.close = AsyncMock()
    return client


@pytest.fixture
def mock_jiuwenclaw():
    """Create a partially-mocked JiuWenClaw instance for testing helpers."""
    # We patch the class init to avoid full dependency setup
    with patch("jiuwenclaw.agentserver.JiuWenClaw.__init__", return_value=None):
        from jiuwenclaw.agentserver.interface import JiuWenClaw
        instance = JiuWenClaw.__new__(JiuWenClaw)
        instance._workspace_dir = "/tmp/test_workspace"
        instance._agent_name = "test_agent"
    return instance


# ---------------------------------------------------------------------------
# _inject_openviking_memory (recall)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestInjectOpenVikingMemory:
    """Test auto-recall logic in JiuWenClaw._inject_openviking_memory."""

    @staticmethod
    async def test_returns_empty_when_disabled(mock_jiuwenclaw):
        """Should return empty string when OpenViking is not configured."""
        mock_jiuwenclaw._openviking_client = None
        mock_jiuwenclaw._openviking_config = None

        result = await mock_jiuwenclaw._inject_openviking_memory("sess_123", "hello")
        assert result == ""

    @staticmethod
    async def test_recall_with_memories(mock_jiuwenclaw, ov_config, mock_ov_client):
        """Should format recalled memories into <relevant-memories> block."""
        mock_ov_client.find.return_value = {
            "memories": [
                {"uri": "viking://user/memories/profile.md", "score": 0.95, "overview": "User likes Python"},
                {"uri": "viking://agent/memories/patterns.md", "score": 0.87, "overview": "Prefer pytest"},
            ]
        }
        mock_ov_client.overview.side_effect = ["User likes Python", "Prefer pytest"]

        mock_jiuwenclaw._openviking_client = mock_ov_client
        mock_jiuwenclaw._openviking_config = ov_config

        result = await mock_jiuwenclaw._inject_openviking_memory("sess_123", "how to test")

        assert "<relevant-memories>" in result
        assert "User likes Python" in result
        assert "Prefer pytest" in result
        assert "</relevant-memories>" in result
        # Should call find for both target URIs
        assert mock_ov_client.find.call_count == 2

    @staticmethod
    async def test_recall_uses_read_when_overview_empty(mock_jiuwenclaw, ov_config, mock_ov_client):
        """Should fallback to read() when overview() returns empty."""
        mock_ov_client.find.return_value = {
            "memories": [
                {"uri": "viking://user/memories/foo.md", "score": 0.9, "abstract": "Abstract text"},
            ]
        }
        mock_ov_client.overview.return_value = ""
        mock_ov_client.read.return_value = "Full content from read"

        mock_jiuwenclaw._openviking_client = mock_ov_client
        mock_jiuwenclaw._openviking_config = ov_config
        mock_jiuwenclaw._openviking_config.recall_prefer_abstract = True

        result = await mock_jiuwenclaw._inject_openviking_memory("sess_123", "query")

        assert "Full content from read" in result
        mock_ov_client.read.assert_awaited_once()

    @staticmethod
    async def test_recall_truncates_long_content(mock_jiuwenclaw, ov_config, mock_ov_client):
        """Should truncate content exceeding recall_max_content_chars."""
        long_text = "A" * 1000
        mock_ov_client.find.return_value = {
            "memories": [
                {"uri": "viking://user/memories/long.md", "score": 0.9},
            ]
        }
        mock_ov_client.overview.return_value = long_text

        mock_jiuwenclaw._openviking_client = mock_ov_client
        mock_jiuwenclaw._openviking_config = ov_config
        mock_jiuwenclaw._openviking_config.recall_max_content_chars = 100

        result = await mock_jiuwenclaw._inject_openviking_memory("sess_123", "query")

        assert "A" * 100 + "..." in result
        assert len(result) < len(long_text) + 200

    @staticmethod
    async def test_recall_respects_token_budget(mock_jiuwenclaw, ov_config, mock_ov_client):
        """Should stop adding memories when token budget is exceeded."""
        memories = [
            {"uri": f"viking://user/memories/{i}.md", "score": 0.9 - i * 0.05}
            for i in range(20)
        ]
        mock_ov_client.find.return_value = {"memories": memories}
        mock_ov_client.overview.return_value = "Short text"

        mock_jiuwenclaw._openviking_client = mock_ov_client
        mock_jiuwenclaw._openviking_config = ov_config
        mock_jiuwenclaw._openviking_config.recall_token_budget = 50  # Very small

        result = await mock_jiuwenclaw._inject_openviking_memory("sess_123", "query")

        # Should only include a few items before hitting budget
        lines = [l for l in result.split("\n") if l.startswith("- viking://")]
        assert len(lines) <= 5

    @staticmethod
    async def test_recall_deduplicates_by_uri(mock_jiuwenclaw, ov_config, mock_ov_client):
        """Should deduplicate memories with the same URI."""
        mock_ov_client.find.return_value = {
            "memories": [
                {"uri": "viking://user/memories/a.md", "score": 0.9},
                {"uri": "viking://user/memories/a.md", "score": 0.85},  # duplicate
            ]
        }
        mock_ov_client.overview.return_value = "text"

        mock_jiuwenclaw._openviking_client = mock_ov_client
        mock_jiuwenclaw._openviking_config = ov_config

        result = await mock_jiuwenclaw._inject_openviking_memory("sess_123", "query")

        lines = [l for l in result.split("\n") if "viking://user/memories/a.md" in l]
        assert len(lines) == 1

    @staticmethod
    async def test_recall_graceful_on_exception(mock_jiuwenclaw, ov_config, mock_ov_client):
        """Should return empty string and log warning when client raises exception."""
        mock_ov_client.find.side_effect = Exception("network error")

        mock_jiuwenclaw._openviking_client = mock_ov_client
        mock_jiuwenclaw._openviking_config = ov_config

        result = await mock_jiuwenclaw._inject_openviking_memory("sess_123", "query")

        assert result == ""


# ---------------------------------------------------------------------------
# _capture_to_openviking (afterTurn)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestCaptureToOpenViking:
    """Test afterTurn capture logic in JiuWenClaw._capture_to_openviking."""

    @staticmethod
    async def test_skips_when_disabled(mock_jiuwenclaw, mock_ov_client):
        """Should skip capture when OpenViking is not configured."""
        mock_jiuwenclaw._openviking_client = None
        await mock_jiuwenclaw._capture_to_openviking("sess", "hi", "hello")
        mock_ov_client.add_session_message.assert_not_called()

    @staticmethod
    async def test_skips_when_auto_capture_disabled(mock_jiuwenclaw, ov_config, mock_ov_client):
        """Should skip capture when auto_capture is false."""
        mock_jiuwenclaw._openviking_client = mock_ov_client
        ov_config.auto_capture = False
        mock_jiuwenclaw._openviking_config = ov_config

        await mock_jiuwenclaw._capture_to_openviking("sess", "hi", "hello")
        mock_ov_client.add_session_message.assert_not_called()

    @staticmethod
    async def test_writes_user_and_assistant_messages(mock_jiuwenclaw, ov_config, mock_ov_client):
        """Should write both user and assistant messages to OpenViking session."""
        mock_jiuwenclaw._openviking_client = mock_ov_client
        mock_jiuwenclaw._openviking_config = ov_config

        await mock_jiuwenclaw._capture_to_openviking("sess_123", "user query", "assistant reply")

        assert mock_ov_client.add_session_message.call_count == 2
        # First call: user message
        args1 = mock_ov_client.add_session_message.call_args_list[0]
        assert args1[0][1] == "user"
        assert args1[0][2][0]["text"] == "user query"
        # Second call: assistant message
        args2 = mock_ov_client.add_session_message.call_args_list[1]
        assert args2[0][1] == "assistant"
        assert args2[0][2][0]["text"] == "assistant reply"

    @staticmethod
    async def test_triggers_async_commit_when_threshold_exceeded(mock_jiuwenclaw, ov_config, mock_ov_client):
        """Should trigger async commit_session when pending_tokens >= threshold."""
        mock_ov_client.get_session.return_value = {"pending_tokens": 500}
        mock_jiuwenclaw._openviking_client = mock_ov_client
        mock_jiuwenclaw._openviking_config = ov_config
        mock_jiuwenclaw._openviking_config.commit_token_threshold = 200

        # Intercept create_task so the scheduled coroutine actually runs in this test loop
        def _immediate_task(coro, **kwargs):
            return asyncio.get_running_loop().create_task(coro)

        with patch("asyncio.create_task", side_effect=_immediate_task):
            await mock_jiuwenclaw._capture_to_openviking("sess_123", "hi", "hello")
            # Yield so the scheduled commit task executes
            await asyncio.sleep(0)

        mock_ov_client.commit_session.assert_awaited_once()

    @staticmethod
    async def test_does_not_trigger_commit_when_below_threshold(mock_jiuwenclaw, ov_config, mock_ov_client):
        """Should not trigger commit when pending_tokens < threshold."""
        mock_ov_client.get_session.return_value = {"pending_tokens": 50}
        mock_jiuwenclaw._openviking_client = mock_ov_client
        mock_jiuwenclaw._openviking_config = ov_config
        mock_jiuwenclaw._openviking_config.commit_token_threshold = 200

        await mock_jiuwenclaw._capture_to_openviking("sess_123", "hi", "hello")

        mock_ov_client.commit_session.assert_not_called()

    @staticmethod
    async def test_graceful_on_exception(mock_jiuwenclaw, ov_config, mock_ov_client):
        """Should not raise when client methods fail."""
        mock_ov_client.add_session_message.side_effect = Exception("write failed")
        mock_jiuwenclaw._openviking_client = mock_ov_client
        mock_jiuwenclaw._openviking_config = ov_config

        # Should not raise
        await mock_jiuwenclaw._capture_to_openviking("sess_123", "hi", "hello")

    @staticmethod
    async def test_respects_capture_max_length(mock_jiuwenclaw, ov_config, mock_ov_client):
        """Should truncate messages exceeding capture_max_length."""
        mock_jiuwenclaw._openviking_client = mock_ov_client
        mock_jiuwenclaw._openviking_config = ov_config
        mock_jiuwenclaw._openviking_config.capture_max_length = 10

        long_query = "A" * 1000
        long_reply = "B" * 1000
        await mock_jiuwenclaw._capture_to_openviking("sess", long_query, long_reply)

        args1 = mock_ov_client.add_session_message.call_args_list[0]
        assert len(args1[0][2][0]["text"]) == 10
        args2 = mock_ov_client.add_session_message.call_args_list[1]
        assert len(args2[0][2][0]["text"]) == 10


# ---------------------------------------------------------------------------
# before_reset (pre-reset commit)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestBeforeReset:
    """Test pre-reset commit logic in JiuWenClaw.before_reset."""

    @staticmethod
    async def test_skips_when_no_client(mock_jiuwenclaw):
        """Should skip when OpenViking client is not available."""
        mock_jiuwenclaw._openviking_client = None
        await mock_jiuwenclaw.before_reset("sess_123")
        # Should not raise

    @staticmethod
    async def test_commits_session(mock_jiuwenclaw, mock_ov_client):
        """Should call commit_session before reset."""
        mock_jiuwenclaw._openviking_client = mock_ov_client
        await mock_jiuwenclaw.before_reset("sess_123")
        mock_ov_client.commit_session.assert_awaited_once()

    @staticmethod
    async def test_graceful_on_exception(mock_jiuwenclaw, mock_ov_client):
        """Should not raise when commit fails."""
        mock_ov_client.commit_session.side_effect = Exception("commit failed")
        mock_jiuwenclaw._openviking_client = mock_ov_client
        await mock_jiuwenclaw.before_reset("sess_123")
        # Should not raise


# ---------------------------------------------------------------------------
# _shutdown_openviking
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestShutdownOpenViking:
    """Test shutdown logic in JiuWenClaw._shutdown_openviking."""

    @staticmethod
    async def test_skips_when_no_client(mock_jiuwenclaw):
        """Should skip when no client is running."""
        mock_jiuwenclaw._openviking_client = None
        await mock_jiuwenclaw._shutdown_openviking()
        assert mock_jiuwenclaw._openviking_client is None

    @staticmethod
    async def test_stops_process_and_cleans_state(mock_jiuwenclaw, mock_ov_client):
        """Should stop process and clear client/config state."""
        with patch.object(_interface_module, "stop_openviking_process", new_callable=AsyncMock) as mock_stop:
            mock_jiuwenclaw._openviking_client = mock_ov_client
            mock_jiuwenclaw._openviking_config = MagicMock()
            await mock_jiuwenclaw._shutdown_openviking()

            mock_stop.assert_awaited_once()
            assert mock_jiuwenclaw._openviking_client is None
            assert mock_jiuwenclaw._openviking_config is None

    @staticmethod
    async def test_graceful_on_stop_failure(mock_jiuwenclaw, mock_ov_client):
        """Should clear state even when stop_openviking_process fails."""
        with patch.object(_interface_module, "stop_openviking_process", side_effect=Exception("kill failed")):
            mock_jiuwenclaw._openviking_client = mock_ov_client
            mock_jiuwenclaw._openviking_config = MagicMock()
            await mock_jiuwenclaw._shutdown_openviking()

            assert mock_jiuwenclaw._openviking_client is None
            assert mock_jiuwenclaw._openviking_config is None


# ---------------------------------------------------------------------------
# _assemble_openviking_context (react_agent.py)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestAssembleOpenVikingContext:
    """Test assemble semantics in JiuClawReActAgent._assemble_openviking_context."""

    @staticmethod
    async def test_returns_empty_when_no_global_client():
        """Should return empty list when global client is not set."""
        with patch("jiuwenclaw.agentserver.react_agent.get_global_client", return_value=None):
            from jiuwenclaw.agentserver.react_agent import JiuClawReActAgent
            # We only need to call the method, so mock the instance minimally
            agent = MagicMock(spec=JiuClawReActAgent)
            agent._assemble_openviking_context = JiuClawReActAgent._assemble_openviking_context

            result = await agent._assemble_openviking_context(agent, "sess_123")
            assert result == []

    @staticmethod
    async def test_includes_archive_overview():
        """Should include latest_archive_overview as SystemMessage."""
        client = MagicMock()
        client.default_agent_id = "default"
        client.get_session_context = AsyncMock(return_value={
            "latest_archive_overview": "Previous session discussed Python testing.",
            "pre_archive_abstracts": [],
            "messages": [],
        })

        with patch("jiuwenclaw.agentserver.react_agent.get_global_client", return_value=client):
            from jiuwenclaw.agentserver.react_agent import JiuClawReActAgent
            agent = MagicMock(spec=JiuClawReActAgent)
            agent._assemble_openviking_context = JiuClawReActAgent._assemble_openviking_context

            result = await agent._assemble_openviking_context(agent, "sess_123")

            assert len(result) == 1
            assert isinstance(result[0], SystemMessage)
            assert "Previous session discussed Python testing." in result[0].content
            assert "[Session History Summary]" in result[0].content

    @staticmethod
    async def test_includes_archive_abstracts():
        """Should include pre_archive_abstracts as Archive Index SystemMessage."""
        client = MagicMock()
        client.default_agent_id = "default"
        client.get_session_context = AsyncMock(return_value={
            "latest_archive_overview": "",
            "pre_archive_abstracts": ["First archive", "Second archive"],
            "messages": [],
        })

        with patch("jiuwenclaw.agentserver.react_agent.get_global_client", return_value=client):
            from jiuwenclaw.agentserver.react_agent import JiuClawReActAgent
            agent = MagicMock(spec=JiuClawReActAgent)
            agent._assemble_openviking_context = JiuClawReActAgent._assemble_openviking_context

            result = await agent._assemble_openviking_context(agent, "sess_123")

            assert len(result) == 1
            assert "[Archive Index]" in result[0].content
            assert "archive_001: First archive" in result[0].content
            assert "archive_002: Second archive" in result[0].content

    @staticmethod
    async def test_includes_both_overview_and_abstracts():
        """Should include both overview and abstracts when both are present."""
        client = MagicMock()
        client.default_agent_id = "default"
        client.get_session_context = AsyncMock(return_value={
            "latest_archive_overview": "Overview text",
            "pre_archive_abstracts": ["Abstract 1"],
            "messages": [],
        })

        with patch("jiuwenclaw.agentserver.react_agent.get_global_client", return_value=client):
            from jiuwenclaw.agentserver.react_agent import JiuClawReActAgent
            agent = MagicMock(spec=JiuClawReActAgent)
            agent._assemble_openviking_context = JiuClawReActAgent._assemble_openviking_context

            result = await agent._assemble_openviking_context(agent, "sess_123")

            assert len(result) == 2
            assert "[Session History Summary]" in result[0].content
            assert "[Archive Index]" in result[1].content

    @staticmethod
    async def test_returns_empty_on_exception():
        """Should return empty list when get_session_context raises."""
        client = MagicMock()
        client.default_agent_id = "default"
        client.get_session_context = AsyncMock(side_effect=Exception("server down"))

        with patch("jiuwenclaw.agentserver.react_agent.get_global_client", return_value=client):
            from jiuwenclaw.agentserver.react_agent import JiuClawReActAgent
            agent = MagicMock(spec=JiuClawReActAgent)
            agent._assemble_openviking_context = JiuClawReActAgent._assemble_openviking_context

            result = await agent._assemble_openviking_context(agent, "sess_123")
            assert result == []

    @staticmethod
    async def test_returns_empty_when_all_fields_empty():
        """Should return empty list when overview and abstracts are both empty."""
        client = MagicMock()
        client.default_agent_id = "default"
        client.get_session_context = AsyncMock(return_value={
            "latest_archive_overview": "",
            "pre_archive_abstracts": [],
            "messages": [],
        })

        with patch("jiuwenclaw.agentserver.react_agent.get_global_client", return_value=client):
            from jiuwenclaw.agentserver.react_agent import JiuClawReActAgent
            agent = MagicMock(spec=JiuClawReActAgent)
            agent._assemble_openviking_context = JiuClawReActAgent._assemble_openviking_context

            result = await agent._assemble_openviking_context(agent, "sess_123")
            assert result == []


# ---------------------------------------------------------------------------
# End-to-end flow sanity checks
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestOpenVikingEndToEndFlow:
    """Sanity checks for the complete OpenViking integration flow."""

    @staticmethod
    async def test_full_turn_cycle(mock_jiuwenclaw, ov_config, mock_ov_client):
        """Simulate one full turn: recall -> agent response -> capture -> commit trigger."""
        mock_ov_client.find.return_value = {
            "memories": [
                {"uri": "viking://user/memories/profile.md", "score": 0.9, "overview": "User name is Alice"},
            ]
        }
        mock_ov_client.overview.return_value = "User name is Alice"
        mock_ov_client.get_session.return_value = {"pending_tokens": 250}

        mock_jiuwenclaw._openviking_client = mock_ov_client
        mock_jiuwenclaw._openviking_config = ov_config

        # 1. Recall (before model call)
        memory_block = await mock_jiuwenclaw._inject_openviking_memory("sess_123", "what is my name")
        assert "Alice" in memory_block

        # 2. Capture (after model response)
        def _immediate_task(coro, **kwargs):
            return asyncio.get_running_loop().create_task(coro)

        with patch("asyncio.create_task", side_effect=_immediate_task):
            await mock_jiuwenclaw._capture_to_openviking("sess_123", "what is my name", "Your name is Alice")
            await asyncio.sleep(0)

        # 3. Verify messages written
        assert mock_ov_client.add_session_message.call_count == 2

        # 4. Verify commit triggered (pending_tokens 250 >= threshold 200)
        mock_ov_client.commit_session.assert_awaited_once()

    @staticmethod
    async def test_session_reset_flow(mock_jiuwenclaw, mock_ov_client):
        """Simulate session reset with pre-reset commit."""
        mock_jiuwenclaw._openviking_client = mock_ov_client
        await mock_jiuwenclaw.before_reset("sess_123")
        mock_ov_client.commit_session.assert_awaited_once()


# ---------------------------------------------------------------------------
# _sanitize_echoed_memory_blocks (interface.py)
# ---------------------------------------------------------------------------

class TestSanitizeEchoedMemoryBlocks:
    """Test memory block echo sanitization in JiuWenClaw._sanitize_echoed_memory_blocks."""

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
        result = _interface_module.JiuWenClaw._sanitize_echoed_memory_blocks(text)
        assert "<relevant-memories>" not in result
        assert "</relevant-memories>" not in result
        assert "Some answer" in result
        assert "More answer" in result

    @staticmethod
    def test_case_insensitive_match():
        text = "<RELEVANT-MEMORIES>foo</RELEVANT-MEMORIES>"
        result = _interface_module.JiuWenClaw._sanitize_echoed_memory_blocks(text)
        assert result.strip() == ""

    @staticmethod
    def test_multiline_block():
        text = "start\n<relevant-memories>\nline1\nline2\n</relevant-memories>\nend"
        result = _interface_module.JiuWenClaw._sanitize_echoed_memory_blocks(text)
        assert "<relevant-memories>" not in result
        assert "start" in result
        assert "end" in result

    @staticmethod
    def test_empty_and_none_input():
        assert _interface_module.JiuWenClaw._sanitize_echoed_memory_blocks("") == ""
        assert _interface_module.JiuWenClaw._sanitize_echoed_memory_blocks("no block") == "no block"


# ---------------------------------------------------------------------------
# _capture_to_openviking with full_messages (interface.py)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestCaptureWithFullMessages:
    """Test _capture_to_openviking full_messages parameter."""

    @staticmethod
    async def test_writes_full_message_stream(mock_jiuwenclaw, ov_config, mock_ov_client):
        """Should write all roles from full_messages list."""
        mock_jiuwenclaw._openviking_client = mock_ov_client
        mock_jiuwenclaw._openviking_config = ov_config

        full_msgs = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
            {"role": "tool", "content": "result", "tool_call_id": "tc1"},
        ]
        await mock_jiuwenclaw._capture_to_openviking("sess", "q", "a", full_msgs)

        assert mock_ov_client.add_session_message.call_count == 3
        roles = [call[0][1] for call in mock_ov_client.add_session_message.call_args_list]
        assert roles == ["user", "assistant", "tool"]

    @staticmethod
    async def test_sanitizes_assistant_in_full_messages(mock_jiuwenclaw, ov_config, mock_ov_client):
        """Should strip echoed memory blocks from assistant content in full_messages."""
        mock_jiuwenclaw._openviking_client = mock_ov_client
        mock_jiuwenclaw._openviking_config = ov_config

        full_msgs = [
            {"role": "assistant", "content": "<relevant-memories>foo</relevant-memories>answer"},
        ]
        await mock_jiuwenclaw._capture_to_openviking("sess", "q", "a", full_msgs)

        args = mock_ov_client.add_session_message.call_args
        assert "<relevant-memories>" not in args[0][2][0]["text"]
        assert "answer" in args[0][2][0]["text"]

    @staticmethod
    async def test_fallback_to_user_query_when_full_messages_none(mock_jiuwenclaw, ov_config, mock_ov_client):
        """Should fallback to user_query + assistant_content when full_messages is None."""
        mock_jiuwenclaw._openviking_client = mock_ov_client
        mock_jiuwenclaw._openviking_config = ov_config

        await mock_jiuwenclaw._capture_to_openviking("sess", "user_q", "assistant_a", None)

        assert mock_ov_client.add_session_message.call_count == 2
        assert mock_ov_client.add_session_message.call_args_list[0][0][1] == "user"
        assert mock_ov_client.add_session_message.call_args_list[1][0][1] == "assistant"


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
        tc = MagicMock()
        tc.name = "search"
        tc.args = {"q": "test"}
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

        # Simulate a context with old messages + current user message
        old_msgs = [
            SystemMessage(content="sys"),
            UserMessage(content="old question"),
            AssistantMessage(content="old answer", tool_calls=[]),
            UserMessage(content="current question"),
        ]
        context = MagicMock()
        context.messages = old_msgs

        await agent._compact_context_for_openviking(agent, context)

        # Should keep SystemMessage + last UserMessage only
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
        del context.messages  # No messages attribute

        # Should not raise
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
        # Length unchanged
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

            # Should only call RPC once
            assert client.get_session_context.await_count == 1
            assert result1 == result2

    @staticmethod
    async def test_cache_miss_after_ttl_expired():
        import time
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
            agent._ov_assemble_cache_ttl = 0.0  # Immediate expiry

            await agent._assemble_openviking_context(agent, "sess_123")
            await agent._assemble_openviking_context(agent, "sess_123")

            # Should call RPC twice because TTL is 0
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

            # Two different sessions = two RPC calls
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

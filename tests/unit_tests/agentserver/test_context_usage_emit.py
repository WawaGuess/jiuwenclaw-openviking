# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Tests for context.usage emission (limit coercion and used-token semantics)."""

# pylint: disable=protected-access

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from jiuwenclaw.agentserver.react_agent import (
    JiuClawReActAgent,
    _coerce_context_window_limit_tokens,
    _read_nonneg_usage_int,
)


def test_coerce_limit_accepts_numeric_forms() -> None:
    assert _coerce_context_window_limit_tokens(128000) == 128000
    assert _coerce_context_window_limit_tokens("128000") == 128000
    assert _coerce_context_window_limit_tokens(128000.0) == 128000


def test_coerce_limit_invalid_falls_back() -> None:
    assert _coerce_context_window_limit_tokens("nope") == 128000
    assert _coerce_context_window_limit_tokens(True) == 128000
    assert _coerce_context_window_limit_tokens(0) == 128000
    assert _coerce_context_window_limit_tokens(-1) == 128000


def test_read_usage_dict_and_aliases() -> None:
    assert _read_nonneg_usage_int({"prompt_tokens": 3, "input_tokens": 1}, "input_tokens", "prompt_tokens") == 1
    assert _read_nonneg_usage_int({"prompt_tokens": 3}, "input_tokens", "prompt_tokens") == 3


@pytest.mark.asyncio
async def test_emit_context_usage_uses_input_plus_output() -> None:
    session = AsyncMock()
    msg = SimpleNamespace(
        usage_metadata=SimpleNamespace(
            input_tokens=1000,
            output_tokens=9000,
            total_tokens=None,
            cache_tokens=None,
        )
    )
    with patch("jiuwenclaw.agentserver.react_agent.get_config") as gc:
        gc.return_value = {"react": {"context_window_limit_tokens": 20000}}
        await JiuClawReActAgent._emit_context_usage(MagicMock(), session, msg)
    event = session.write_stream.await_args.args[0]
    assert event.type == "context.usage"
    assert event.payload["used_tokens"] == 10000
    assert event.payload["usage_percent"] == 50.0


@pytest.mark.asyncio
async def test_emit_context_usage_max_with_total() -> None:
    session = AsyncMock()
    msg = SimpleNamespace(
        usage_metadata=SimpleNamespace(
            input_tokens=100,
            output_tokens=100,
            total_tokens=5000,
            cache_tokens=None,
        )
    )
    with patch("jiuwenclaw.agentserver.react_agent.get_config") as gc:
        gc.return_value = {"react": {"context_window_limit_tokens": 10000}}
        await JiuClawReActAgent._emit_context_usage(MagicMock(), session, msg)
    event = session.write_stream.await_args.args[0]
    assert event.payload["used_tokens"] == 5000
    assert event.payload["usage_percent"] == 50.0


@pytest.mark.asyncio
async def test_emit_context_usage_string_limit_coerced() -> None:
    session = AsyncMock()
    msg = SimpleNamespace(
        usage_metadata=SimpleNamespace(
            input_tokens=64000,
            output_tokens=0,
            total_tokens=None,
            cache_tokens=None,
        )
    )
    with patch("jiuwenclaw.agentserver.react_agent.get_config") as gc:
        gc.return_value = {"react": {"context_window_limit_tokens": "128000"}}
        await JiuClawReActAgent._emit_context_usage(MagicMock(), session, msg)
    event = session.write_stream.await_args.args[0]
    assert event.payload["limit_tokens"] == 128000
    assert event.payload["usage_percent"] == 50.0


@pytest.mark.asyncio
async def test_emit_context_usage_no_metadata_percent_none() -> None:
    session = AsyncMock()
    msg = SimpleNamespace(usage_metadata=None)
    with patch("jiuwenclaw.agentserver.react_agent.get_config") as gc:
        gc.return_value = {"react": {"context_window_limit_tokens": 1000}}
        await JiuClawReActAgent._emit_context_usage(MagicMock(), session, msg)
    event = session.write_stream.await_args.args[0]
    assert event.payload["used_tokens"] is None
    assert event.payload["usage_percent"] is None


# ── Accumulation tests ────────────────────────────────────────────


def _make_msg(input_t: int, output_t: int, total_t: int | None = None):
    return SimpleNamespace(
        usage_metadata=SimpleNamespace(
            input_tokens=input_t,
            output_tokens=output_t,
            total_tokens=total_t,
            cache_tokens=None,
        )
    )


@pytest.mark.asyncio
async def test_accumulate_single_iteration() -> None:
    agent = MagicMock()
    agent._usage_accumulator = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cache_tokens": 0, "call_count": 0}
    await JiuClawReActAgent._accumulate_context_usage(agent, _make_msg(100, 200, 300))
    assert agent._usage_accumulator["input_tokens"] == 100
    assert agent._usage_accumulator["output_tokens"] == 200
    assert agent._usage_accumulator["total_tokens"] == 300
    assert agent._usage_accumulator["cache_tokens"] == 0
    assert agent._usage_accumulator["call_count"] == 1


@pytest.mark.asyncio
async def test_accumulate_multi_iteration() -> None:
    agent = MagicMock()
    agent._usage_accumulator = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cache_tokens": 0, "call_count": 0}
    await JiuClawReActAgent._accumulate_context_usage(agent, _make_msg(100, 200, 300))
    await JiuClawReActAgent._accumulate_context_usage(agent, _make_msg(50, 150, None))
    await JiuClawReActAgent._accumulate_context_usage(agent, _make_msg(0, 0, 0))
    assert agent._usage_accumulator["input_tokens"] == 150
    assert agent._usage_accumulator["output_tokens"] == 350
    assert agent._usage_accumulator["total_tokens"] == 300
    assert agent._usage_accumulator["cache_tokens"] == 0
    assert agent._usage_accumulator["call_count"] == 3


@pytest.mark.asyncio
async def test_accumulate_skips_when_none() -> None:
    agent = MagicMock()
    agent._usage_accumulator = None
    # Should not raise
    await JiuClawReActAgent._accumulate_context_usage(agent, _make_msg(1, 2))


@pytest.mark.asyncio
async def test_accumulate_no_metadata() -> None:
    agent = MagicMock()
    agent._usage_accumulator = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cache_tokens": 0, "call_count": 0}
    await JiuClawReActAgent._accumulate_context_usage(agent, SimpleNamespace(usage_metadata=None))
    assert agent._usage_accumulator["input_tokens"] == 0
    assert agent._usage_accumulator["output_tokens"] == 0
    assert agent._usage_accumulator["total_tokens"] == 0
    assert agent._usage_accumulator["cache_tokens"] == 0
    assert agent._usage_accumulator["call_count"] == 1


@pytest.mark.asyncio
async def test_emit_accumulated_usage_total() -> None:
    session = AsyncMock()
    agent = MagicMock()
    agent._usage_accumulator = {"input_tokens": 1000, "output_tokens": 2000, "total_tokens": 3500, "cache_tokens": 0, "call_count": 2}
    with patch("jiuwenclaw.agentserver.react_agent.get_config") as gc:
        gc.return_value = {"react": {"context_window_limit_tokens": 10000}}
        await JiuClawReActAgent._emit_accumulated_context_usage(agent, session)
    event = session.write_stream.await_args.args[0]
    assert event.type == "context.usage"
    assert event.payload["input_tokens"] == 1000
    assert event.payload["output_tokens"] == 2000
    assert event.payload["total_tokens"] == 3500
    assert event.payload["cache_tokens"] is None
    assert event.payload["used_tokens"] == 3500  # max(3000, 3500)
    assert event.payload["usage_percent"] == 35.0
    assert event.payload["call_count"] == 2


@pytest.mark.asyncio
async def test_emit_accumulated_usage_without_total() -> None:
    session = AsyncMock()
    agent = MagicMock()
    agent._usage_accumulator = {"input_tokens": 1000, "output_tokens": 2000, "total_tokens": 0, "cache_tokens": 100, "call_count": 1}
    with patch("jiuwenclaw.agentserver.react_agent.get_config") as gc:
        gc.return_value = {"react": {"context_window_limit_tokens": 5000}}
        await JiuClawReActAgent._emit_accumulated_context_usage(agent, session)
    event = session.write_stream.await_args.args[0]
    assert event.payload["used_tokens"] == 3000
    assert event.payload["usage_percent"] == 60.0
    assert event.payload["cache_tokens"] == 100
    assert event.payload["cacheRead"] == 100
    assert event.payload["call_count"] == 1


@pytest.mark.asyncio
async def test_emit_accumulated_usage_zero_returns_none() -> None:
    session = AsyncMock()
    agent = MagicMock()
    agent._usage_accumulator = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cache_tokens": 0, "call_count": 0}
    with patch("jiuwenclaw.agentserver.react_agent.get_config") as gc:
        gc.return_value = {"react": {"context_window_limit_tokens": 10000}}
        await JiuClawReActAgent._emit_accumulated_context_usage(agent, session)
    event = session.write_stream.await_args.args[0]
    assert event.payload["input_tokens"] is None
    assert event.payload["output_tokens"] is None
    assert event.payload["total_tokens"] is None
    assert event.payload["cache_tokens"] is None
    assert event.payload["used_tokens"] is None
    assert event.payload["usage_percent"] is None
    assert event.payload["call_count"] == 0

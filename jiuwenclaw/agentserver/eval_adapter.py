# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""HTTP adapter for openclaw-eval inside JiuwenClaw AgentServer process.

Exposes OpenAI-compatible ``/v1/responses`` and ``/reset`` endpoints.
Runs in the same asyncio loop as AgentWebSocketServer so it can directly
call ``AgentManager.get_agent_nowait()``.

Usage (inside app_agentserver.py):
    if os.environ.get("JIUWENCLAW_EVAL_ADAPTER"):
        asyncio.create_task(start_eval_adapter("127.0.0.1", 18790))
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from aiohttp import web

from jiuwenclaw.agentserver.agent_ws_server import AgentWebSocketServer
from jiuwenclaw.schema.agent import AgentRequest, AgentResponse
from jiuwenclaw.schema.message import ReqMethod

logger = logging.getLogger(__name__)


async def _get_agent() -> "JiuWenClaw | None":
    """Get the default agent instance, creating it lazily if needed."""
    manager = AgentWebSocketServer.get_agent_manager()
    if manager is None:
        return None

    agent = manager.get_agent_nowait("default")
    if agent is not None:
        return agent

    # Lazy-create default agent
    agent = await manager.get_agent(channel_id="default")
    return agent


def _extract_content(resp: AgentResponse) -> str:
    """Extract text content from AgentResponse."""
    if not resp.ok or resp.payload is None:
        return ""
    payload = resp.payload
    if isinstance(payload, dict):
        return str(payload.get("content", ""))
    return str(payload)


def _extract_usage(resp: AgentResponse) -> dict[str, int]:
    """Extract usage from AgentResponse payload."""
    if not resp.ok or resp.payload is None:
        return {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    usage = {}
    if isinstance(resp.payload, dict):
        usage = resp.payload.get("usage", {})
    if isinstance(usage, dict):
        return {
            "input_tokens": int(usage.get("input_tokens", 0)),
            "output_tokens": int(usage.get("output_tokens", 0)),
            "total_tokens": int(usage.get("total_tokens", 0)),
        }
    return {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}


async def _handle_responses(request: web.Request) -> web.Response:
    """POST /v1/responses"""
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    message = str(body.get("input", ""))
    user = str(body.get("user") or "default-user")
    if not message:
        return web.json_response({"error": "input is required"}, status=400)

    agent = await _get_agent()
    if agent is None:
        return web.json_response({"error": "Agent not available"}, status=503)

    req = AgentRequest(
        request_id=f"eval-{int(time.time() * 1000)}",
        channel_id="default",
        session_id=user,
        req_method=ReqMethod.CHAT_SEND,
        params={"query": message},
        is_stream=False,
        timestamp=time.time(),
    )

    try:
        resp = await agent.process_message(req)
    except Exception as exc:
        logger.exception("[EvalAdapter] process_message failed: %s", exc)
        return web.json_response({"error": str(exc)}, status=500)

    content = _extract_content(resp)
    usage = _extract_usage(resp)

    return web.json_response({
        "output": [
            {
                "type": "message",
                "content": [
                    {"type": "output_text", "text": content}
                ],
            }
        ],
        "usage": usage,
    })


async def _handle_reset(request: web.Request) -> web.Response:
    """POST /reset - sync commit OpenViking and clear session state."""
    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = {}

    user = str(body.get("user") or "default-user")
    agent = await _get_agent()
    if agent is None:
        return web.json_response({"error": "Agent not available"}, status=503)

    try:
        if hasattr(agent, "before_reset"):
            await agent.before_reset(user)
            logger.info("[EvalAdapter] before_reset done for session_id=%s", user)
    except Exception as exc:
        logger.warning("[EvalAdapter] before_reset failed: %s", exc)

    return web.json_response({"ok": True, "session_id": user})


async def _handle_health(request: web.Request) -> web.Response:
    """GET /health"""
    return web.json_response({"status": "ok", "adapter": "jiuwenclaw-eval"})


async def _handle_models(request: web.Request) -> web.Response:
    """GET /v1/models"""
    return web.json_response({
        "data": [
            {
                "id": "jiuwenclaw",
                "object": "model",
                "created": 1700000000,
                "owned_by": "huawei",
            }
        ]
    })


def _build_app() -> web.Application:
    app = web.Application()
    app.router.add_post("/v1/responses", _handle_responses)
    app.router.add_post("/reset", _handle_reset)
    app.router.add_get("/health", _handle_health)
    app.router.add_get("/v1/models", _handle_models)
    return app


async def start_eval_adapter(host: str = "127.0.0.1", port: int = 18790) -> None:
    """Start the eval adapter HTTP server (non-blocking)."""
    app = _build_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    logger.info("[EvalAdapter] listening on http://%s:%s", host, port)

    # Keep alive forever (cancelled when event loop stops)
    try:
        while True:
            await asyncio.sleep(3600)
    except asyncio.CancelledError:
        logger.info("[EvalAdapter] shutting down")
        await runner.cleanup()
        raise

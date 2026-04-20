# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Local embedded OpenViking process lifecycle manager."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import sys
from dataclasses import dataclass
from typing import Optional

from jiuwenclaw.agentserver.memory.openviking.client import OpenVikingClient
from jiuwenclaw.agentserver.memory.openviking.config import OpenVikingConfig

logger = logging.getLogger(__name__)


@dataclass
class _ProcessEntry:
    process: asyncio.subprocess.Process
    port: int
    client: OpenVikingClient


# Module-level cache to prevent duplicate spawns per workspace.
_process_cache: dict[str, _ProcessEntry] = {}
_pending_promises: dict[str, asyncio.Future[_ProcessEntry]] = {}


def _is_port_available(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        return sock.connect_ex((host, port)) != 0


def _find_available_port(start: int, host: str = "127.0.0.1", max_attempts: int = 20) -> int:
    for offset in range(max_attempts):
        port = start + offset
        if _is_port_available(host, port):
            return port
    raise RuntimeError(f"No available port found in range {start}-{start + max_attempts - 1}")


async def _wait_for_health(client: OpenVikingClient, timeout_ms: int, interval_ms: int = 500) -> None:
    deadline = asyncio.get_event_loop().time() + (timeout_ms / 1000.0)
    last_error: Optional[Exception] = None
    while asyncio.get_event_loop().time() < deadline:
        try:
            await client.health_check()
            return
        except Exception as exc:
            last_error = exc
            await asyncio.sleep(interval_ms / 1000.0)
    raise RuntimeError(f"OpenViking health check failed after {timeout_ms}ms: {last_error}")


async def start_openviking_process(
    workspace_dir: str,
    config: OpenVikingConfig,
) -> OpenVikingClient:
    """Start (or reuse) a local OpenViking embedded server for the workspace.

    Returns a connected client pointing at the local server.
    """
    workspace_dir = os.path.abspath(workspace_dir)

    # Return cached client if process is still alive.
    cached = _process_cache.get(workspace_dir)
    if cached is not None and cached.process.returncode is None:
        logger.info("Reusing cached OpenViking local process on port %s", cached.port)
        return cached.client

    # Deduplicate concurrent start attempts.
    pending = _pending_promises.get(workspace_dir)
    if pending is not None and not pending.done():
        logger.info("Waiting for in-flight OpenViking startup...")
        entry = await pending
        return entry.client

    future: asyncio.Future[_ProcessEntry] = asyncio.get_event_loop().create_future()
    _pending_promises[workspace_dir] = future

    try:
        host = "127.0.0.1"
        port = _find_available_port(config.port, host)
        config_path = os.path.expanduser(config.config_path)

        env = os.environ.copy()
        env["OPENVIKING_START_HOST"] = host
        env["OPENVIKING_START_PORT"] = str(port)
        if config_path and os.path.exists(config_path):
            env["OPENVIKING_CONFIG_FILE"] = config_path

        cmd = [
            sys.executable,
            "-m",
            "openviking.server.bootstrap",
            "--host",
            host,
            "--port",
            str(port),
        ]
        if config_path and os.path.exists(config_path):
            cmd.extend(["--config", config_path])

        logger.info("Starting local OpenViking server on %s:%s", host, port)
        process = await asyncio.create_subprocess_exec(
            *cmd,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        actual_base_url = f"http://{host}:{port}"
        client = OpenVikingClient(
            base_url=actual_base_url,
            api_key=config.api_key,
            default_agent_id=config.agent_id,
            timeout_ms=config.startup_timeout_ms,
        )

        try:
            await _wait_for_health(client, config.startup_timeout_ms)
        except Exception as exc:
            logger.error("OpenViking local server failed to start: %s", exc)
            try:
                process.kill()
                await process.wait()
            except Exception:
                pass
            raise

        entry = _ProcessEntry(process=process, port=port, client=client)
        _process_cache[workspace_dir] = entry
        future.set_result(entry)
        logger.info("OpenViking local server ready on port %s (PID %s)", port, process.pid)
        return client
    except Exception as exc:
        if not future.done():
            future.set_exception(exc)
        raise
    finally:
        _pending_promises.pop(workspace_dir, None)


async def stop_openviking_process(workspace_dir: str) -> None:
    """Stop the local OpenViking server for the workspace."""
    workspace_dir = os.path.abspath(workspace_dir)
    cached = _process_cache.pop(workspace_dir, None)
    if cached is None:
        return

    logger.info("Stopping OpenViking local server (PID %s)", cached.process.pid)
    await cached.client.close()

    try:
        cached.process.terminate()
        await asyncio.wait_for(cached.process.wait(), timeout=5.0)
        logger.info("OpenViking local server stopped gracefully")
    except asyncio.TimeoutError:
        logger.warning("OpenViking local server did not stop gracefully, force killing")
        try:
            cached.process.kill()
            await cached.process.wait()
        except Exception as exc:
            logger.warning("Failed to kill OpenViking process: %s", exc)
    except Exception as exc:
        logger.warning("Error stopping OpenViking process: %s", exc)

# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Session ID mapping between JiuwenClaw and OpenViking AGFS."""

import hashlib
import re

# UUID pattern
_OPENVIKING_OV_SESSION_UUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)

# Characters unsafe for AGFS paths
_UNSAFE_PATH_CHARS = re.compile(r'[\\/:<>"|?*\x00-\x1f]')


def open_claw_session_to_ov_storage_id(
    session_id: str | None,
    session_key: str | None = None,
) -> str:
    """Map JiuwenClaw session identifiers to an OpenViking-safe storage ID.

    Rules (ported from OpenClaw plugin):
    1. If session_id is a standard UUID, use it directly (lowercased).
    2. If session_key is provided, hash it with SHA-256.
    3. Otherwise hash session_id with SHA-256.
    4. Strip any characters that are illegal in AGFS paths.
    """
    sid = (session_id or "").strip()
    key = (session_key or "").strip()

    if sid and _OPENVIKING_OV_SESSION_UUID.match(sid):
        return sid.lower()

    if key:
        hashed = hashlib.sha256(key.encode("utf-8")).hexdigest()
    elif sid:
        hashed = hashlib.sha256(sid.encode("utf-8")).hexdigest()
    else:
        hashed = "default"

    return _sanitize_path(hashed)


def _sanitize_path(value: str) -> str:
    """Remove characters that are unsafe for AGFS paths."""
    return _UNSAFE_PATH_CHARS.sub("-", value)


def sanitize_openviking_agent_id(agent_id: str) -> str:
    """Sanitize an agent identifier for the X-OpenViking-Agent header.

    Only alphanumeric, underscore, and hyphen are allowed.
    """
    return re.sub(r"[^a-zA-Z0-9_-]", "-", agent_id)


def resolve_agent_id(
    session_id: str | None,
    session_key: str | None,
    config_agent_id: str = "default",
) -> str:
    """Resolve the effective OpenViking agent ID for a session.

    Priority:
    1. agent: prefix extracted from session_key.
    2. Configured agent_id if it is not "default".
    3. Session-scoped agent id when config_agent_id == "default".
    """
    # 1. Extract from session_key like "agent:foo:session_123"
    key = (session_key or "").strip()
    if key.startswith("agent:"):
        parts = key.split(":")
        if len(parts) >= 2 and parts[1]:
            return sanitize_openviking_agent_id(parts[1])

    # 2. Explicit non-default config agent
    if config_agent_id and config_agent_id != "default":
        return sanitize_openviking_agent_id(config_agent_id)

    # 3. Session-scoped fallback
    ov_session_id = open_claw_session_to_ov_storage_id(session_id, session_key)
    return sanitize_openviking_agent_id(ov_session_id)

# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Session ID mapping between JiuwenClaw and OpenViking AGFS."""

import hashlib
import json
import os
import re

# UUID pattern
_OPENVIKING_OV_SESSION_UUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)

# Characters unsafe for AGFS paths
_UNSAFE_PATH_CHARS = re.compile(r'[\\/:<>"|?*\x00-\x1f]')

# Session mapping persistence
_SESSION_MAP_FILE = "session_map.json"


def _get_session_map_path(workspace_dir: str) -> str:
    path = os.path.join(workspace_dir, ".openviking")
    os.makedirs(path, exist_ok=True)
    return os.path.join(path, _SESSION_MAP_FILE)


def persist_session_mapping(workspace_dir: str, original: str, ov_id: str) -> None:
    """持久化原始 session_id 到 OpenViking storage_id 的映射."""
    path = _get_session_map_path(workspace_dir)
    mapping = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                mapping = json.load(f)
        except (json.JSONDecodeError, OSError):
            mapping = {}
    mapping[ov_id] = original
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(mapping, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def resolve_original_session_id(workspace_dir: str, ov_id: str) -> str | None:
    """从持久化映射中反向查询原始 session_id."""
    path = _get_session_map_path(workspace_dir)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            mapping = json.load(f)
        return mapping.get(ov_id)
    except (json.JSONDecodeError, OSError):
        return None


def open_claw_session_to_ov_storage_id(
    session_id: str | None,
    session_key: str | None = None,
) -> str:
    """Map JiuwenClaw session identifiers to an OpenViking-safe storage ID.

    Rules:
    1. If session_id is a standard UUID, use it directly (lowercased).
    2. For non-UUID identifiers, use short-hash (first 12 chars of SHA-256)
       plus a readable prefix (first 20 safe chars of the original id).
    3. Strip any characters that are illegal in AGFS paths.
    """
    sid = (session_id or "").strip()
    key = (session_key or "").strip()

    if sid and _OPENVIKING_OV_SESSION_UUID.match(sid):
        return sid.lower()

    raw = key or sid or "default"
    # 使用 SHA-256 的前 12 位（碰撞概率极低：48bit ≈ 2.8e14）
    short_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]

    # 提取原始 ID 的前 20 个安全字符作为可读前缀
    safe_prefix = _sanitize_path(raw)[:20]

    return f"{safe_prefix}--{short_hash}"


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

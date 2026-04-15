# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""OpenViking integration configuration."""

from pydantic import BaseModel, Field


class OpenVikingConfig(BaseModel):
    """Configuration for OpenViking local embedded integration."""

    enabled: bool = Field(default=False, description="Enable OpenViking integration")
    base_url: str = Field(
        default="http://127.0.0.1:9045",
        description="OpenViking HTTP server endpoint",
    )
    api_key: str = Field(default="", description="Optional API key for OpenViking")
    agent_id: str = Field(default="default", description="Default agent ID for OpenViking routing")

    # Local embedded settings
    port: int = Field(default=9045, description="Port for local embedded OpenViking server")
    config_path: str = Field(
        default="~/.openviking/ov.conf",
        description="Path to OpenViking config file",
    )
    startup_timeout_ms: int = Field(default=30000, description="Max time to wait for local server startup")

    # Session behavior
    commit_token_threshold: int = Field(
        default=4000,
        description="Trigger async commit when pending tokens exceed this",
    )
    max_active_messages: int = Field(
        default=20,
        description="Max raw messages to keep in active window",
    )

    # Recall behavior
    recall_target_uris: list[str] = Field(
        default_factory=lambda: [
            "viking://user/memories",
            "viking://agent/memories",
        ],
        description="URIs to search during auto-recall",
    )
    recall_token_budget: int = Field(default=2048, description="Token budget for injected memories")
    recall_max_content_chars: int = Field(default=2000, description="Max chars per recalled memory")
    recall_prefer_abstract: bool = Field(
        default=True,
        description="Prefer L1 overview over L2 full text",
    )
    recall_score_threshold: float = Field(default=0.0, description="Minimum relevance score for recall")
    recall_limit: int = Field(default=10, description="Max memories to inject")

    # Capture
    auto_capture: bool = Field(default=True, description="Automatically capture turns into OpenViking")
    capture_max_length: int = Field(default=10000, description="Max message length to capture")
    capture_mode: str = Field(default="semantic", description="Capture mode: semantic or keyword")

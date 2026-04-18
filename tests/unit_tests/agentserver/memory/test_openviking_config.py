# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for OpenViking configuration helpers in memory/config.py."""

import pytest

from jiuwenclaw.agentserver.memory.config import (
    is_openviking_enabled,
    get_openviking_config,
    get_memory_mode,
)


class TestIsOpenVikingEnabled:
    """Test is_openviking_enabled configuration parsing."""

    @staticmethod
    def test_disabled_by_default():
        """OpenViking should be disabled when no config is provided."""
        assert is_openviking_enabled({}) is False

    @staticmethod
    def test_enabled_explicitly():
        """OpenViking should be enabled when memory.openviking.enabled is true."""
        config = {"memory": {"openviking": {"enabled": True}}}
        assert is_openviking_enabled(config) is True

    @staticmethod
    def test_disabled_explicitly():
        """OpenViking should be disabled when memory.openviking.enabled is false."""
        config = {"memory": {"openviking": {"enabled": False}}}
        assert is_openviking_enabled(config) is False

    @staticmethod
    def test_missing_openviking_section():
        """OpenViking should be disabled when memory section exists but openviking is missing."""
        config = {"memory": {"mode": "local"}}
        assert is_openviking_enabled(config) is False

    @staticmethod
    def test_string_true_value():
        """String 'true' should be treated as truthy."""
        config = {"memory": {"openviking": {"enabled": "true"}}}
        assert is_openviking_enabled(config) is True


class TestGetOpenVikingConfig:
    """Test get_openviking_config configuration extraction."""

    @staticmethod
    def test_returns_empty_when_missing():
        """Should return empty dict when openviking section is missing."""
        assert get_openviking_config({}) == {}

    @staticmethod
    def test_extracts_full_config():
        """Should extract all openviking configuration values."""
        config = {
            "memory": {
                "openviking": {
                    "enabled": True,
                    "base_url": "http://127.0.0.1:9045",
                    "port": 9045,
                    "commit_token_threshold": 200,
                }
            }
        }
        result = get_openviking_config(config)
        assert result["enabled"] is True
        assert result["base_url"] == "http://127.0.0.1:9045"
        assert result["port"] == 9045
        assert result["commit_token_threshold"] == 200

    @staticmethod
    def test_returns_dict_copy():
        """Should return a copy of the config to prevent mutation."""
        ov_cfg = {"enabled": True, "port": 9045}
        config = {"memory": {"openviking": ov_cfg}}
        result = get_openviking_config(config)
        result["port"] = 9999
        # Original should be unchanged
        assert ov_cfg["port"] == 9045


class TestMemoryModeWithOpenViking:
    """Test that memory mode remains 'local' when OpenViking is enabled."""

    @staticmethod
    def test_local_mode_with_openviking():
        """OpenViking runs under local mode, not cloud mode."""
        config = {
            "memory": {
                "mode": "local",
                "openviking": {"enabled": True},
            }
        }
        assert get_memory_mode(config) == "local"

    @staticmethod
    def test_cloud_mode_ignores_openviking():
        """Cloud mode should take precedence over OpenViking settings."""
        config = {
            "memory": {
                "mode": "cloud",
                "openviking": {"enabled": True},
            }
        }
        assert get_memory_mode(config) == "cloud"

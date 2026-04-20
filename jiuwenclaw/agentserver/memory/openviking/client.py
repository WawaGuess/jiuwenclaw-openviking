# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Async HTTP client for OpenViking HTTP Server."""

from __future__ import annotations

import logging
from typing import Any, Optional

import httpx

from jiuwenclaw.agentserver.memory.openviking.config import OpenVikingConfig

logger = logging.getLogger(__name__)


class OpenVikingError(Exception):
    """Raised when OpenViking API returns an error."""

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


_global_client: Optional["OpenVikingClient"] = None


def set_global_client(client: Optional["OpenVikingClient"]) -> None:
    global _global_client
    _global_client = client


def get_global_client() -> Optional["OpenVikingClient"]:
    return _global_client


class OpenVikingClient:
    """Lightweight async client wrapping OpenViking REST API."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        default_agent_id: str = "default",
        timeout_ms: int = 15000,
        account_id: str = "default",
        user_id: str = "default",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.default_agent_id = default_agent_id
        self.timeout = timeout_ms / 1000.0
        self.account_id = account_id
        self.user_id = user_id
        self._client: Optional[httpx.AsyncClient] = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    def _headers(self, agent_id: Optional[str] = None) -> dict[str, str]:
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "X-OpenViking-Account": self.account_id,
            "X-OpenViking-User": self.user_id,
            "X-OpenViking-Agent": agent_id or self.default_agent_id,
        }
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        return headers

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def health_check(self) -> dict[str, Any]:
        """GET /health"""
        resp = await self._get_client().get(
            f"{self.base_url}/health",
            headers=self._headers(),
        )
        resp.raise_for_status()
        return resp.json()

    async def find(
        self,
        query: str,
        *,
        target_uri: str,
        limit: int = 10,
        score_threshold: float = 0.0,
        agent_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """POST /api/v1/search/find"""
        payload = {
            "query": query,
            "target_uri": target_uri,
            "limit": limit,
            "score_threshold": score_threshold,
        }
        resp = await self._get_client().post(
            f"{self.base_url}/api/v1/search/find",
            headers=self._headers(agent_id),
            json=payload,
        )
        return self._unwrap(resp)

    async def read(
        self,
        uri: str,
        *,
        agent_id: Optional[str] = None,
    ) -> str:
        """GET /api/v1/content/read"""
        resp = await self._get_client().get(
            f"{self.base_url}/api/v1/content/read",
            headers=self._headers(agent_id),
            params={"uri": uri},
        )
        return self._unwrap(resp)

    async def abstract(
        self,
        uri: str,
        *,
        agent_id: Optional[str] = None,
    ) -> str:
        """GET /api/v1/content/abstract (L0)"""
        resp = await self._get_client().get(
            f"{self.base_url}/api/v1/content/abstract",
            headers=self._headers(agent_id),
            params={"uri": uri},
        )
        return self._unwrap(resp)

    async def overview(
        self,
        uri: str,
        *,
        agent_id: Optional[str] = None,
    ) -> str:
        """GET /api/v1/content/overview (L1)"""
        resp = await self._get_client().get(
            f"{self.base_url}/api/v1/content/overview",
            headers=self._headers(agent_id),
            params={"uri": uri},
        )
        return self._unwrap(resp)

    async def write(
        self,
        uri: str,
        content: str,
        *,
        agent_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """POST /api/v1/content/write"""
        payload = {
            "uri": uri,
            "content": content,
            "mode": "append",
        }
        resp = await self._get_client().post(
            f"{self.base_url}/api/v1/content/write",
            headers=self._headers(agent_id),
            json=payload,
        )
        return self._unwrap(resp)

    async def add_session_message(
        self,
        session_id: str,
        role: str,
        parts: list[dict[str, Any]],
        *,
        agent_id: Optional[str] = None,
        created_at: Optional[str] = None,
    ) -> dict[str, Any]:
        """POST /api/v1/sessions/{session_id}/messages"""
        payload: dict[str, Any] = {
            "role": role,
            "parts": parts,
        }
        if created_at is not None:
            payload["created_at"] = created_at
        resp = await self._get_client().post(
            f"{self.base_url}/api/v1/sessions/{session_id}/messages",
            headers=self._headers(agent_id),
            json=payload,
        )
        return self._unwrap(resp)

    async def get_session(
        self,
        session_id: str,
        *,
        agent_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """GET /api/v1/sessions/{session_id}"""
        resp = await self._get_client().get(
            f"{self.base_url}/api/v1/sessions/{session_id}",
            headers=self._headers(agent_id),
        )
        return self._unwrap(resp)

    async def commit_session(
        self,
        session_id: str,
        *,
        wait: bool = True,
        timeout_ms: Optional[int] = None,
        agent_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """POST /api/v1/sessions/{session_id}/commit"""
        # OpenViking commit endpoint does not take wait/timeout query params in
        # the current server code; both are handled via async task polling.
        # We expose them for API symmetry but ignore them for now.
        resp = await self._get_client().post(
            f"{self.base_url}/api/v1/sessions/{session_id}/commit",
            headers=self._headers(agent_id),
        )
        return self._unwrap(resp)

    async def get_session_context(
        self,
        session_id: str,
        *,
        token_budget: Optional[int] = None,
        agent_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """GET /api/v1/sessions/{session_id}/context"""
        params: dict[str, Any] = {}
        if token_budget is not None:
            params["token_budget"] = token_budget
        resp = await self._get_client().get(
            f"{self.base_url}/api/v1/sessions/{session_id}/context",
            headers=self._headers(agent_id),
            params=params,
        )
        return self._unwrap(resp)

    async def get_session_archive(
        self,
        session_id: str,
        archive_id: str,
        *,
        agent_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """GET /api/v1/sessions/{session_id}/archives/{archive_id}"""
        resp = await self._get_client().get(
            f"{self.base_url}/api/v1/sessions/{session_id}/archives/{archive_id}",
            headers=self._headers(agent_id),
        )
        return self._unwrap(resp)

    async def delete_session(
        self,
        session_id: str,
        *,
        agent_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """DELETE /api/v1/sessions/{session_id}"""
        resp = await self._get_client().delete(
            f"{self.base_url}/api/v1/sessions/{session_id}",
            headers=self._headers(agent_id),
        )
        return self._unwrap(resp)

    async def delete_uri(
        self,
        uri: str,
        *,
        agent_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """DELETE /api/v1/fs"""
        resp = await self._get_client().delete(
            f"{self.base_url}/api/v1/fs",
            headers=self._headers(agent_id),
            params={"uri": uri},
        )
        return self._unwrap(resp)

    def _unwrap(self, resp: httpx.Response) -> Any:
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            logger.warning("OpenViking HTTP error: %s %s", exc.response.status_code, exc.response.text)
            raise OpenVikingError(
                f"OpenViking API error {exc.response.status_code}: {exc.response.text}",
                status_code=exc.response.status_code,
            ) from exc
        data = resp.json()
        if isinstance(data, dict) and data.get("status") == "error":
            error = data.get("error", {})
            message = error.get("message", "Unknown OpenViking error")
            raise OpenVikingError(message)
        if isinstance(data, dict) and "result" in data:
            return data["result"]
        return data

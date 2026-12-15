"""MCP client for the MailFlow Gmail server. The agent reaches Gmail only through these tools."""

from __future__ import annotations

import logging
from contextlib import AsyncExitStack
from typing import Any, Protocol

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from .config import GmailServerConfig

log = logging.getLogger(__name__)


class GmailToolError(RuntimeError):
    """A Gmail tool call returned an error."""

    @property
    def is_auth_error(self) -> bool:
        text = str(self).lower()
        return "gmail-mcp-auth" in text or "credentials" in text or "permission denied" in text


class GmailTools(Protocol):
    """The subset of Gmail MCP tools the agent uses (a fake implements this in tests)."""

    async def call(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]: ...


class GmailMCPClient:
    """Starts the Gmail MCP server over stdio and calls its tools. Use as an async context manager."""

    def __init__(self, cfg: GmailServerConfig):
        self._cfg = cfg
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None

    async def __aenter__(self) -> GmailMCPClient:
        params = StdioServerParameters(
            command=self._cfg.resolved_command(), args=self._cfg.args, cwd=self._cfg.resolved_cwd()
        )
        self._stack = AsyncExitStack()
        try:
            read, write = await self._stack.enter_async_context(stdio_client(params))
            self._session = await self._stack.enter_async_context(ClientSession(read, write))
            await self._session.initialize()
        except BaseException:
            await self._stack.aclose()
            raise
        log.debug("Connected to Gmail MCP server (%s)", params.command)
        return self

    async def __aexit__(self, *exc) -> None:
        if self._stack:
            await self._stack.aclose()
        self._session = None

    async def call(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._session is None:
            raise RuntimeError("GmailMCPClient is not connected")
        result = await self._session.call_tool(
            tool, arguments or {}, read_timeout_seconds=self._cfg.call_timeout_seconds
        )
        if getattr(result, "is_error", False):
            text = " ".join(getattr(c, "text", "") for c in result.content or [])
            raise GmailToolError(f"{tool}: {text or 'unknown error'}")
        structured = getattr(result, "structured_content", None)
        if structured is None:
            raise GmailToolError(f"{tool}: server returned no structured content")
        return structured

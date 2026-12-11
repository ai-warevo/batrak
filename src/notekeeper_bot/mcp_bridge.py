"""MCP Streamable HTTP bridge: the bot's only way to touch the vault.

Every call goes over the MCP protocol with `X-Client: notekeeper`, which is the
header `notekeeper_mcp` turns into commit attribution (`AGENTS.md` §3). Importing
`notekeeper_mcp` (or `asyncpg`) here would break the layer contract, so the note
index and the filesystem are simply not reachable from this package.

Which tools exist and what they take is `graph/steps.py`: the model is never shown an
OpenAI `tools` array (that module says why), so this bridge only runs calls.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Any, TypeVar

import httpx2
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, TextContent

from mcp import ClientSession
from notekeeper_bot.observability import http_client_kwargs

log = logging.getLogger(__name__)

CLIENT_NAME = "notekeeper"
TRUNCATION_MARKER = "\n[…truncated]"
# Safe to show a Telegram user: no URL, no credentials, no exception text.
UNAVAILABLE = "The note service is unavailable right now. Please try again."

T = TypeVar("T")


class McpBridgeError(RuntimeError):
    """Raised when the MCP server cannot be reached after one reconnect attempt."""


class NotekeeperBridge:
    """One long-lived MCP session, reopened once when the transport dies."""

    def __init__(self, mcp_url: str, *, max_output_chars: int = 16000) -> None:
        self._mcp_url = mcp_url
        self._max_output_chars = max_output_chars
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None

    async def connect(self) -> None:
        """Open the HTTP client, the transport and one initialized `ClientSession`."""
        stack = AsyncExitStack()
        try:
            http = await stack.enter_async_context(
                httpx2.AsyncClient(
                    headers={"X-Client": CLIENT_NAME},
                    # `read` is long because a hybrid search may embed a query first.
                    timeout=httpx2.Timeout(30.0, read=120.0),
                    # Per-request `X-Trace-Id` from the update's `ContextVar`: one client
                    # lives for the whole process, so a static header would freeze the
                    # first update's id into every later call.
                    **http_client_kwargs(),
                )
            )
            read, write = await stack.enter_async_context(
                streamable_http_client(self._mcp_url, http_client=http)
            )
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
        except BaseException:
            await stack.aclose()  # never leak a half-open transport
            raise
        self._stack, self._session = stack, session

    async def close(self) -> None:
        """Tear down whatever `connect` built; safe to call twice."""
        stack, self._stack = self._stack, None
        self._session = None
        if stack is not None:
            await stack.aclose()

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        """Run one tool and return its text; a tool-level failure comes back as text."""
        result = await self._recovering(lambda session: session.call_tool(name, arguments))
        return self._render(result)

    async def _recovering(self, action: Callable[[ClientSession], Awaitable[T]]) -> T:
        """Run `action`, reconnecting and retrying once before giving up."""
        try:
            return await action(self._require())
        except Exception:
            log.warning("MCP call failed; reconnecting once")
            try:
                await self.close()
                await self.connect()
                return await action(self._require())
            except Exception:
                # `from None`: the transport error can carry the MCP URL's userinfo,
                # and this exception is what reaches the Telegram handler.
                raise McpBridgeError(UNAVAILABLE) from None

    def _require(self) -> ClientSession:
        if self._session is None:
            raise McpBridgeError(UNAVAILABLE)
        return self._session

    def _render(self, result: CallToolResult) -> str:
        """Flatten the text parts, mark tool errors and cap the size (NFR-01)."""
        text = "".join(part.text for part in result.content if isinstance(part, TextContent))
        if result.is_error:
            # A string, not an exception: the model must see the failure and can retry.
            text = f"ERROR: {text}"
        if len(text) <= self._max_output_chars:
            return text
        return text[: self._max_output_chars] + TRUNCATION_MARKER

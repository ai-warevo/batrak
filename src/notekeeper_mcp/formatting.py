"""How a tool result reaches the client: `<vault_note>` framing, caller identity, errors.

Split out of `server.py` when the six tools pushed it past `AGENTS.md` §2's 300-line cap
(task 013 §0). `client_id` is typed against `Context[Any, Any]` on purpose: it only ever
reads the HTTP request, and depending on `server.AppContext` here would be circular.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError as MCPToolError

from notekeeper_core.models import ToolError as CoreToolError
from notekeeper_mcp.observability import bind_trace_id, timed_tool

# `docs/MCP_CONTRACT.md` §2: note bodies are capped at 12,000 chars, which keeps a
# framed response well inside NFR-01's 16 KB limit (see `frame_vault_note`).
NOTE_LIMIT = 12_000
_CLOSE_TAG = "</vault_note>"
_OPEN_TAG = "<vault_note"


def render_links(links: list[str], *, wikilinks: bool) -> str:
    """Body of the `Links:` line for one search hit.

    `outgoing_links` holds vault-relative paths by default and bare note names when
    the vault opted into wikilinks (`VAULT_WIKILINKS`, task 022). `quote` keeps a path
    with spaces a valid CommonMark target and round-trips through the chunker's resolver.
    """
    if wikilinks:
        return " ".join(f"[[{link}]]" for link in links)
    return " ".join(f"[{Path(link).stem}]({quote(link)})" for link in links)


def client_id(ctx: Context[Any, Any]) -> str:
    """Caller identity for commit attribution, bounded and printable.

    This string ends up inside a `git commit -m` argument: control characters and
    length must be trimmed here rather than trusted from a 4 KB header.
    """
    request = getattr(ctx.request_context, "request", None)
    raw = (request.headers.get("x-client") if request is not None else None) or "unknown"
    cleaned = "".join(ch for ch in raw if 32 < ord(ch) < 127)[:32].strip()
    return cleaned or "unknown"


def _attr(value: str) -> str:
    """Strip the characters that would terminate the attribute or the tag early."""
    return "".join(ch for ch in value if ch not in '"<>\n\r')[:512]


def _escape(text: str) -> str:
    """A note that contains the delimiters must not be able to end its own quarantine."""
    return text.replace(_CLOSE_TAG, r"<\/vault_note>").replace(_OPEN_TAG, r"<\vault_note")


def frame_vault_note(path: str, body: str, heading: str = "", *, limit: int = NOTE_LIMIT) -> str:
    """Wrap untrusted note text in `<vault_note>` (`AGENTS.md` §3, FR-A4).

    NFR-01 (16 KB) holds structurally: a body capped at 12,000 chars plus at most
    ~800 bytes of `_attr`-capped attributes and a 13-byte marker stays under 13 KB.
    """
    attrs = f'path="{_attr(path)}"'
    if heading:
        attrs += f' heading="{_attr(heading)[:256]}"'
    head, tail = f"<vault_note {attrs}>\n", "\n</vault_note>"
    # Escape first, then truncate: the cap must hold on the *rendered* length, and
    # 12,000 chars of `</vault_note>` would otherwise grow by 1 char per occurrence.
    escaped = _escape(body)
    text = escaped[:limit]
    if len(escaped) > limit:
        text += "\n[TRUNCATED]"
    return head + text + tail


async def _call(ctx: Context[Any, Any], tool: str, action: Callable[[], Awaitable[str]]) -> str:
    """Time and count `action`, then render a core `ToolError` as an MCP tool error."""
    bind_trace_id(ctx)  # the per-call header wins over the ASGI middleware's value
    try:
        return await timed_tool(tool, client_id(ctx), action)
    except CoreToolError as err:
        raise MCPToolError(str(err)) from err

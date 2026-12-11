"""Diff preview for the review gate: unwrap the MCP frame and diff the proposed write.

`read_note` answers inside `<vault_note ...>` (`notekeeper_mcp.formatting.frame_vault_note`);
the owner must see the note text itself, so the frame is undone here. Split out of
`workflow.py` when task 021's instrumentation pushed it past the 300-line cap
(`AGENTS.md` §2). Tolerant by design: an error string or a bare body passes through,
because the review gate must not depend on the server's rendering to stay safe.
"""

from __future__ import annotations

from typing import Any

from notekeeper_bot.mcp_bridge import NotekeeperBridge
from notekeeper_core.section_patcher import build_unified_diff

ERROR_PREFIX = "ERROR: "

_OPEN_TAG = "<vault_note"
_CLOSE_TAG = "</vault_note>"
_ESCAPED_OPEN = r"<\vault_note"
_ESCAPED_CLOSE = r"<\/vault_note>"


def unwrap_vault_note(text: str) -> str:
    """Undo `frame_vault_note` so the diff shows the note itself."""
    if not text.startswith(_OPEN_TAG):
        return text
    tag_end = text.find(">")
    if tag_end < 0:
        return text
    body = text[tag_end + 1 :]
    if body.startswith("\n"):  # the frame always puts the body on the line after the tag
        body = body[1:]
    if body.endswith(_CLOSE_TAG):
        body = body[: -len(_CLOSE_TAG)].removesuffix("\n")
    return body.replace(_ESCAPED_CLOSE, _CLOSE_TAG).replace(_ESCAPED_OPEN, _OPEN_TAG)


def section_body(text: str) -> str:
    """Drop the heading line that `read_note(heading=…)` puts first; the body is what changes."""
    first, _, rest = text.partition("\n")
    return rest.strip("\n") if first.lstrip().startswith("#") else text


def unframed_or_raise(raw: str) -> str:
    # The bridge renders a tool failure as "ERROR: …" text instead of raising.
    if raw.startswith(ERROR_PREFIX):
        raise RuntimeError(raw[len(ERROR_PREFIX) :].strip() or "read_note failed")
    return unwrap_vault_note(raw)


async def preview(bridge: NotekeeperBridge, name: str, args: dict[str, Any]) -> str:
    """Diff the stored text against the proposed write; raises when the preview fails."""
    path = str(args.get("path", ""))
    if name == "delete_note":
        raw = await bridge.call("read_note", {"path": path})
        return build_unified_diff(unframed_or_raise(raw), "", path, "")
    heading = str(args.get("heading", ""))
    raw = await bridge.call("read_note", {"path": path, "heading": heading})
    old = section_body(unframed_or_raise(raw))
    return build_unified_diff(old, str(args.get("new_content", "")), path, heading)

"""LangGraph state for the agent loop (`docs/ARCHITECTURE.md` §4).

`messages` are plain OpenAI chat-completion dicts, never `langchain_core` message
objects: `AGENTS.md` §2 keeps the model call on `AsyncOpenAI` and the MCP tool
schemas flat, so no LangChain serialiser ever touches this turn's history.

`total=False` because the entry state only carries `messages`, `chat_id`, `trace_id`
and `step`; the other keys appear as the turn progresses.
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict


class BotState(TypedDict, total=False):
    """One conversation's turn, checkpointed by `chat_id` (`NFR-02`)."""

    messages: Annotated[list[dict[str, Any]], operator.add]
    chat_id: int
    trace_id: str
    step: int
    # Cleared on every resume branch; `telegram/handlers.py` reads the live payload
    # from `aget_state(config).tasks[*].interrupts` because `interrupt()` cannot
    # write state before it pauses.
    pending_review: dict[str, Any] | None
    cancelled: bool
    # Set while the last assistant message is a correction that still needs its review:
    # after an approval the message history looks exactly the same, messages alone
    # cannot tell "review the correction" from "run what was just approved".
    revised: bool


# Keys of the `interrupt()` payload: a contract with `telegram/handlers.py` (task 017).
ReviewPayload = dict[str, Any]

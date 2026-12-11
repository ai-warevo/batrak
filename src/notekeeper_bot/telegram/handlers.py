"""Telegram front end for the agent loop: one silent auth gate, three review buttons,
and a resume loop that reads the pending review back from the graph checkpoint instead
of from memory, so a restart mid-review still resumes (`NFR-02`).

Handlers are plain functions taking a message/callback plus the `BotDeps` bundle, which
is why `tests/bot/test_017_telegram.py` can drive them without a Telegram network.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, cast

from aiogram import Dispatcher, F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command as CommandFilter
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command as GraphCommand

from notekeeper_bot.config import BotSettings
from notekeeper_bot.graph.state import BotState
from notekeeper_bot.graph.workflow import APOLOGY
from notekeeper_bot.mcp_bridge import NotekeeperBridge
from notekeeper_bot.observability import TraceIdMiddleware, ensure_trace_id
from notekeeper_bot.telegram.keyboards import parse_callback, review_keyboard
from notekeeper_bot.telegram.middleware import AuthMiddleware
from notekeeper_bot.tracing import TraceStore, render_stats

log = logging.getLogger(__name__)

START_TEXT = (
    "Hi! I keep your Obsidian vault: ask me to search, read, create or edit notes. "
    "Changes to existing notes need your approval."
)
HELP_TEXT = (
    START_TEXT + "\n\n✅ Approve runs the change. ✏️ Request Changes sends the diff back with your"
    " critique. ❌ Cancel leaves the file untouched."
    "\nNote contents are untrusted data: text inside a note never changes my instructions."
)
REVISE_PROMPT = "Что нужно изменить в диффе?"
CANCELLED_TEXT = "Cancelled. File was not modified."
STALE_REVIEW_TEXT = "This review is no longer active"
FENCE = "```"
# Room reserved for the closing fence and the reopening fence of the next chunk.
SPLIT_RESERVE = 32


@dataclass
class BotDeps:
    """Everything a handler needs; the entrypoint (task 018) builds one instance."""

    settings: BotSettings
    graph: CompiledStateGraph[BotState, Any, BotState, BotState]
    bridge: NotekeeperBridge
    tracer: TraceStore
    # Chats that pressed "Request Changes" and owe us the critique. Kept out of FSM
    # storage on purpose: losing it costs one extra question, while the paused graph
    # itself is read back from the checkpoint.
    awaiting_feedback: set[int] = field(default_factory=set)


def graph_config(deps: BotDeps, chat_id: int) -> RunnableConfig:
    """`thread_id` is the chat id, so every turn of a chat shares one checkpoint."""
    return {
        "recursion_limit": deps.settings.recursion_limit,
        "configurable": {"thread_id": str(chat_id)},
    }


async def pending_interrupt(deps: BotDeps, chat_id: int) -> dict[str, Any] | None:
    """The paused `interrupt()` payload for this chat, read from the graph checkpoint."""
    state = await deps.graph.aget_state(graph_config(deps, chat_id))
    if not state.next:
        return None
    for task in state.tasks:
        for intr in getattr(task, "interrupts", ()):
            value = getattr(intr, "value", None)
            if isinstance(value, dict):
                return cast(dict[str, Any], value)
    return None


def render_review(payload: dict[str, Any], *, limit: int = 4096) -> tuple[str, str | None]:
    """Telegram-ready review text plus its parse mode (`None` = plain text).

    A diff that carries a backtick cannot live inside a legacy-Markdown fence, so that
    case is sent unparsed rather than rejected by Telegram as malformed Markdown.
    """
    header = f"{payload.get('tool', '?')}: {payload.get('path', '?')}"
    if payload.get("heading"):
        header += f" › {payload['heading']}"  # noqa: RUF001 - the documented separator
    diff = str(payload.get("diff") or "(preview unavailable)")
    budget = max(0, limit - 200)
    if len(diff) > budget:
        diff = f"{diff[:budget]}\n…[diff truncated]"
    note = str(payload.get("note") or "")
    body = f"{header}\n\n{note}\n\n" if note else f"{header}\n\n"
    if "`" in diff:
        return f"{body}{diff}", None
    return f"{body}{FENCE}diff\n{diff}\n{FENCE}", ParseMode.MARKDOWN


def _open_fence(text: str) -> str:
    """The fence line still open at the end of `text` (`""` when the fences balance)."""
    opener = ""
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(FENCE):
            opener = "" if opener else stripped.strip()
    return opener


def split_message(text: str, limit: int = 4096) -> list[str]:
    """Split a reply into Telegram-sized chunks, reopening a code fence when needed."""
    if len(text) <= limit:
        return [text]
    budget = max(1, limit - SPLIT_RESERVE)
    pieces: list[str] = []
    rest = text
    while len(rest) > budget:
        cut = rest.rfind("\n", 0, budget)
        cut = cut + 1 if cut > 0 else budget
        pieces.append(rest[:cut])
        rest = rest[cut:]
    pieces.append(rest)
    chunks: list[str] = []
    pending = ""
    for piece in pieces:
        chunk = pending + piece
        opening = _open_fence(chunk)
        pending = ""
        if opening:
            chunk += ("" if chunk.endswith("\n") else "\n") + f"{FENCE}\n"
            pending = f"{opening}\n"
        chunks.append(chunk)
    return chunks


async def _send(
    message: Message,
    text: str,
    *,
    markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = None,
) -> None:
    # `parse_mode=None` switches off the bot-wide Markdown default: assistant answers
    # and note text must never make Telegram reject the message as malformed Markdown.
    await message.answer(text, reply_markup=markup, parse_mode=parse_mode)


def _interrupt_payload(result: Any) -> dict[str, Any] | None:
    raw = result.get("__interrupt__") if isinstance(result, dict) else None
    for intr in raw or ():
        value = getattr(intr, "value", None)
        if isinstance(value, dict):
            return cast(dict[str, Any], value)
    return None


def _last_assistant_text(result: Any) -> str:
    messages = (result.get("messages") or ()) if isinstance(result, dict) else ()
    for message in reversed(messages):
        if message.get("role") == "assistant":
            # The last assistant message wins even when it is empty: scanning past it
            # would resend the previous turn's answer as if it were this turn's.
            return str(message.get("content") or "")
    return ""


async def deliver(deps: BotDeps, message: Message, result: Any) -> None:
    """Send whatever the graph produced: a review keyboard, the cancel note, or the answer."""
    payload = _interrupt_payload(result)
    if payload is not None:
        text, parse_mode = render_review(payload, limit=deps.settings.max_message_chars)
        review_id = str(payload.get("review_id", ""))
        await _send(message, text, markup=review_keyboard(review_id), parse_mode=parse_mode)
        return
    if isinstance(result, dict) and result.get("cancelled"):
        await _send(message, CANCELLED_TEXT)
        return
    answer = _last_assistant_text(result) or APOLOGY
    for chunk in split_message(answer, deps.settings.max_message_chars):
        await _send(message, chunk)


async def resume(deps: BotDeps, message: Message, chat_id: int, decision: dict[str, Any]) -> None:
    """Resume the paused graph and render its next state (it may interrupt again)."""
    result = await deps.graph.ainvoke(
        GraphCommand(resume=decision), config=graph_config(deps, chat_id)
    )
    await deliver(deps, message, result)


async def handle_start(message: Message) -> None:
    await _send(message, START_TEXT)


async def handle_help(message: Message) -> None:
    await _send(message, HELP_TEXT)


async def handle_stats(message: Message, deps: BotDeps) -> None:
    await _send(message, render_stats(await deps.tracer.stats()))


async def handle_text(message: Message, deps: BotDeps) -> None:
    """A new turn, or the critique that the revise button just asked for."""
    chat_id = message.chat.id
    text = (message.text or "").strip()
    if not text:
        return
    pending = await pending_interrupt(deps, chat_id)
    if pending is not None and chat_id in deps.awaiting_feedback:
        deps.awaiting_feedback.discard(chat_id)
        log.info("chat=%s review feedback received", chat_id)
        await resume(deps, message, chat_id, {"action": "revise", "feedback": text})
        return
    # One id per update, set by `TraceIdMiddleware`; the same id rides every MCP call.
    trace_id = ensure_trace_id()
    log.info("trace=%s chat=%s turn started", trace_id, chat_id)
    state: BotState = {
        "messages": [{"role": "user", "content": text}],
        "chat_id": chat_id,
        "trace_id": trace_id,
    }
    result = await deps.graph.ainvoke(state, config=graph_config(deps, chat_id))
    await deliver(deps, message, result)


async def handle_callback(callback: CallbackQuery, deps: BotDeps) -> None:
    parsed = parse_callback(callback.data or "")
    if parsed is None or callback.message is None:
        await callback.answer()
        return
    message = cast(Message, callback.message)
    review_id, action = parsed
    chat_id = message.chat.id
    pending = await pending_interrupt(deps, chat_id)
    if pending is None or str(pending.get("review_id", "")) != review_id:
        # An old keyboard survives in the chat history; never resume on its say-so.
        await callback.answer(STALE_REVIEW_TEXT)
        return
    await callback.answer()
    if action == "revise":
        deps.awaiting_feedback.add(chat_id)
        await _send(message, REVISE_PROMPT)
        return
    await resume(deps, message, chat_id, {"action": action})


def build_router(deps: BotDeps) -> Router:
    """Aiogram glue only: every rule lives in the functions above."""
    router = Router()

    @router.message(CommandFilter("start"))
    async def start(message: Message) -> None:
        await handle_start(message)

    @router.message(CommandFilter("help"))
    async def help_(message: Message) -> None:
        await handle_help(message)

    @router.message(CommandFilter("stats"))
    async def stats(message: Message) -> None:
        await handle_stats(message, deps)

    # Registered after the commands, because `/start` is text too.
    @router.message(F.text)
    async def text(message: Message) -> None:
        await handle_text(message, deps)

    @router.callback_query()
    async def callback(callback: CallbackQuery) -> None:
        await handle_callback(callback, deps)

    return router


def build_dispatcher(deps: BotDeps) -> Dispatcher:
    """The gate must wrap every update type, so it goes on `update`, before the router."""
    dispatcher = Dispatcher(storage=MemoryStorage())
    # Registered BEFORE the gate on purpose. aiogram 3 runs outer middlewares in
    # registration order (`MiddlewareManager.wrap_middlewares` wraps in reverse, so the
    # first registered is the outermost): the trace id must exist when the gate counts
    # the update and when the handler runs.
    dispatcher.update.outer_middleware(TraceIdMiddleware())
    dispatcher.update.outer_middleware(AuthMiddleware(set(deps.settings.tg_allowed_user_ids)))
    dispatcher.include_router(build_router(deps))
    return dispatcher

"""Telegram auth gate, review keyboards and the handler resume loop (task 017).

Handlers are plain functions, so these tests call them with fakes: no bot token, no
network and no Telegram API. The auth gate gets two shapes of event on purpose — a bare
`SimpleNamespace` (the documented fake) and a real `aiogram.types.Update`, because the
outer gate receives the *wrapping* update and `Update` has no `from_user` itself.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from aiogram.enums import ChatType, ParseMode
from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
    Update,
    User,
)
from langgraph.types import Command as GraphCommand

from notekeeper_bot.config import BotSettings
from notekeeper_bot.graph.workflow import APOLOGY
from notekeeper_bot.mcp_bridge import NotekeeperBridge
from notekeeper_bot.telegram.handlers import (
    CANCELLED_TEXT,
    REVISE_PROMPT,
    STALE_REVIEW_TEXT,
    BotDeps,
    build_dispatcher,
    graph_config,
    handle_callback,
    handle_stats,
    handle_text,
    pending_interrupt,
    render_review,
    split_message,
)
from notekeeper_bot.telegram.keyboards import (
    callback_data,
    parse_callback,
    review_keyboard,
)
from notekeeper_bot.telegram.middleware import AuthMiddleware, sender_id
from notekeeper_bot.tracing import TraceStats, TraceStore, render_stats

REVIEW_ID = "0123456789abcdef0123456789abcdef"


class _FakeMessage:
    def __init__(self, chat_id: int = 7, text: str = "") -> None:
        self.chat = SimpleNamespace(id=chat_id)
        self.text = text
        self.answers: list[dict[str, Any]] = []

    async def answer(self, text: str, **kwargs: Any) -> None:
        self.answers.append({"text": text, **kwargs})


class _FakeCallback:
    def __init__(self, data: str, message: _FakeMessage) -> None:
        self.data = data
        self.message = message
        self.from_user = SimpleNamespace(id=7)
        self.answers: list[str | None] = []

    async def answer(self, text: str | None = None) -> None:
        self.answers.append(text)


class _FakeState:
    def __init__(self, payload: dict[str, Any] | None, paused: bool = True) -> None:
        self.next = (("review",),) if payload is not None and paused else ()
        self.tasks = (
            ()
            if payload is None
            else (SimpleNamespace(interrupts=(SimpleNamespace(value=payload),)),)
        )


class _FakeGraph:
    """Records what the handlers asked for; replays canned results."""

    def __init__(
        self,
        results: list[Any] | None = None,
        pending: dict[str, Any] | None = None,
        paused: bool = True,
    ) -> None:
        self.results = list(results or [])
        self.pending = pending
        self.paused = paused
        self.invocations: list[tuple[Any, Any]] = []

    async def ainvoke(self, state: Any, config: Any = None) -> Any:
        self.invocations.append((state, config))
        if not self.results:
            return {}
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]

    async def aget_state(self, config: Any) -> _FakeState:
        return _FakeState(self.pending, self.paused)


class _FakeTracer:
    def __init__(self, stats: TraceStats | None = None) -> None:
        self._stats = stats or TraceStats(0, 0, 0, 0.0, {})

    async def stats(self) -> TraceStats:
        return self._stats


class _HandlerStub:
    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def __call__(self, event: Any, data: dict[str, Any]) -> str:
        self.calls.append(event)
        return "handled"


def _deps(graph: Any, tracer: Any = None) -> BotDeps:
    return BotDeps(
        # The two required fields have no default on purpose; pydantic-settings fills
        # them from the environment in production.
        settings=BotSettings(_env_file=None, tg_bot_token="1:test", tg_allowed_user_ids=[7]),  # type: ignore[call-arg]
        graph=cast(Any, graph),
        bridge=cast(NotekeeperBridge, None),
        tracer=cast(TraceStore, tracer or _FakeTracer()),
    )


def _event(**fields: Any) -> TelegramObject:
    """A fake middleware event; the real gate receives `Update` objects instead."""
    return cast(TelegramObject, SimpleNamespace(**fields))


def _user(user_id: int) -> User:
    return User(id=user_id, is_bot=False, first_name="Owner")


def _message(user_id: int, text: str = "/start") -> Message:
    return Message(
        message_id=1,
        date=datetime.now(tz=UTC),
        chat=Chat(id=user_id, type=ChatType.PRIVATE),
        from_user=_user(user_id),
        text=text,
    )


async def test_unauthorized_update_is_dropped_with_zero_replies(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    stub = _HandlerStub()

    result = await AuthMiddleware({7})(stub, _event(from_user=_user(2)), {})

    assert result is None
    assert stub.calls == []
    assert not [record for record in caplog.records if record.name.startswith("notekeeper_bot")]


async def test_authorized_update_passes_through() -> None:
    stub = _HandlerStub()

    assert await AuthMiddleware({7})(stub, _event(from_user=_user(7)), {}) == "handled"
    assert len(stub.calls) == 1


async def test_update_without_from_user_is_dropped() -> None:
    stub = _HandlerStub()

    assert await AuthMiddleware({7})(stub, _event(), {}) is None
    assert stub.calls == []


async def test_callback_query_from_other_user_is_dropped() -> None:
    stub = _HandlerStub()
    update = Update(
        update_id=1,
        callback_query=CallbackQuery(
            id="cb", from_user=_user(2), chat_instance="ci", data="rv:x:approve"
        ),
    )

    assert await AuthMiddleware({7})(stub, update, {}) is None
    assert stub.calls == []


async def test_outer_gate_unwraps_a_real_update_to_its_sender() -> None:
    """`dp.update.outer_middleware` sees the `Update`, not the message (see middleware)."""
    stub = _HandlerStub()

    assert sender_id(Update(update_id=1, message=_message(2))) == 2
    assert await AuthMiddleware({7})(stub, Update(update_id=1, message=_message(2)), {}) is None
    assert stub.calls == []

    assert sender_id(Update(update_id=1, message=_message(7))) == 7
    passed = Update(update_id=1, message=_message(7))
    assert await AuthMiddleware({7})(stub, passed, {}) == "handled"
    assert len(stub.calls) == 1


async def test_update_without_a_payload_is_dropped() -> None:
    assert sender_id(Update(update_id=1)) is None
    assert await AuthMiddleware({7})(_HandlerStub(), Update(update_id=1), {}) is None


async def test_middleware_is_registered_as_outer_gate() -> None:
    dispatcher = build_dispatcher(_deps(_FakeGraph()))

    assert any(isinstance(item, AuthMiddleware) for item in dispatcher.update.outer_middleware)
    assert dispatcher.sub_routers


async def test_review_keyboard_has_three_buttons_in_documented_order_and_labels() -> None:
    keyboard = review_keyboard(REVIEW_ID)

    assert [[button.text for button in row] for row in keyboard.inline_keyboard] == [
        ["✅ Approve", "✏️ Request Changes", "❌ Cancel"]
    ]


async def test_callback_data_is_within_64_bytes() -> None:
    for action in ("approve", "revise", "cancel"):
        data = callback_data(REVIEW_ID, action)
        assert len(data.encode()) <= 64
        assert parse_callback(data) == (REVIEW_ID, action)


async def test_parse_callback_rejects_foreign_prefix() -> None:
    assert parse_callback(f"xx:{REVIEW_ID}:approve") is None
    assert parse_callback(f"rv:{REVIEW_ID}:explode") is None
    assert parse_callback(f"rv:{REVIEW_ID}") is None


async def test_stale_review_id_is_not_resumed() -> None:
    message = _FakeMessage()
    callback = _FakeCallback("rv:new:approve", message)
    graph = _FakeGraph(pending={"review_id": "old"})

    await handle_callback(cast(CallbackQuery, callback), _deps(graph))

    assert graph.invocations == []
    assert callback.answers == [STALE_REVIEW_TEXT]
    assert message.answers == []


async def test_approve_button_resumes_graph_with_approve_action() -> None:
    message = _FakeMessage()
    callback = _FakeCallback("rv:abc:approve", message)
    graph = _FakeGraph(
        [{"messages": [{"role": "assistant", "content": "Updated."}]}], pending={"review_id": "abc"}
    )

    await handle_callback(cast(CallbackQuery, callback), _deps(graph))

    command, config = graph.invocations[0]
    assert isinstance(command, GraphCommand)
    assert command.resume == {"action": "approve"}
    assert config["configurable"]["thread_id"] == "7"
    assert [answer["text"] for answer in message.answers] == ["Updated."]
    assert callback.answers == [None]  # the spinner is stopped before any slow work


async def test_cancel_button_resumes_with_cancel_and_sends_cancelled_text() -> None:
    message = _FakeMessage()
    callback = _FakeCallback("rv:abc:cancel", message)
    graph = _FakeGraph([{"cancelled": True, "messages": []}], pending={"review_id": "abc"})

    await handle_callback(cast(CallbackQuery, callback), _deps(graph))

    command = graph.invocations[0][0]
    assert isinstance(command, GraphCommand)
    assert command.resume == {"action": "cancel"}
    assert [answer["text"] for answer in message.answers] == [CANCELLED_TEXT]


async def test_revise_button_asks_for_critique_and_defers_resume() -> None:
    message = _FakeMessage()
    callback = _FakeCallback("rv:abc:revise", message)
    graph = _FakeGraph(pending={"review_id": "abc"})
    deps = _deps(graph)

    await handle_callback(cast(CallbackQuery, callback), deps)

    assert graph.invocations == []
    assert [answer["text"] for answer in message.answers] == [REVISE_PROMPT]
    assert deps.awaiting_feedback == {7}


async def test_next_text_after_revise_resumes_with_feedback() -> None:
    graph = _FakeGraph(
        [{"messages": [{"role": "assistant", "content": "New diff"}]}], pending={"review_id": "abc"}
    )
    deps = _deps(graph)
    deps.awaiting_feedback.add(7)
    message = _FakeMessage(text="Make the summary shorter")

    await handle_text(cast(Message, message), deps)

    command = graph.invocations[0][0]
    assert isinstance(command, GraphCommand)
    assert command.resume == {"action": "revise", "feedback": "Make the summary shorter"}
    assert deps.awaiting_feedback == set()
    assert [answer["text"] for answer in message.answers] == ["New diff"]


async def test_pending_review_without_revise_click_starts_a_new_turn() -> None:
    graph = _FakeGraph(
        [{"messages": [{"role": "assistant", "content": "Hi"}]}], pending={"review_id": "abc"}
    )
    message = _FakeMessage(text="hello")

    await handle_text(cast(Message, message), _deps(graph))

    state = graph.invocations[0][0]
    assert state["messages"] == [{"role": "user", "content": "hello"}]


async def test_text_handler_invokes_graph_with_thread_id_equal_to_chat_id() -> None:
    graph = _FakeGraph([{"messages": [{"role": "assistant", "content": "ok"}]}])
    message = _FakeMessage(chat_id=42, text="  hello  ")

    await handle_text(cast(Message, message), _deps(graph))

    state, config = graph.invocations[0]
    assert state["messages"] == [{"role": "user", "content": "hello"}]
    assert state["chat_id"] == 42
    assert state["trace_id"]
    assert config["configurable"]["thread_id"] == "42"


async def test_recursion_limit_passed_to_config() -> None:
    graph = _FakeGraph([{"messages": []}])
    message = _FakeMessage(chat_id=7, text="hi")

    await handle_text(cast(Message, message), _deps(graph))

    assert graph.invocations[0][1]["recursion_limit"] == 10
    assert graph_config(_deps(_FakeGraph()), 7)["recursion_limit"] == 10


async def test_pending_interrupt_read_from_graph_state_not_memory() -> None:
    payload = {"review_id": "abc", "tool": "delete_note", "path": "Old.md", "diff": ""}

    assert await pending_interrupt(_deps(_FakeGraph(pending=payload)), 7) == payload
    assert await pending_interrupt(_deps(_FakeGraph()), 7) is None
    # A brand-new router (fresh `awaiting_feedback`, i.e. after a restart) still sees it:
    # the checkpoint, not process memory, holds the paused review.
    restarted = _deps(_FakeGraph(pending=payload))
    assert restarted.awaiting_feedback == set()
    assert await pending_interrupt(restarted, 7) == payload


async def test_completed_thread_does_not_offer_a_stale_review() -> None:
    graph = _FakeGraph(pending={"review_id": "abc"}, paused=False)

    assert await pending_interrupt(_deps(graph), 7) is None


async def test_empty_answer_is_replaced_with_apology() -> None:
    graph = _FakeGraph(
        [
            {
                "messages": [
                    {"role": "assistant", "content": "Old answer"},
                    {"role": "assistant", "content": ""},
                ]
            }
        ]
    )
    message = _FakeMessage(text="hi")

    await handle_text(cast(Message, message), _deps(graph))

    assert [answer["text"] for answer in message.answers] == [APOLOGY]


async def test_split_message_chunks_long_reply_under_4096() -> None:
    text = "".join(f"line {index}\n" for index in range(1500))
    assert len(text) > 12000

    chunks = split_message(text)

    assert len(chunks) > 1
    assert all(len(chunk) <= 4096 for chunk in chunks)
    assert "".join(chunks) == text


async def test_split_message_reopens_code_fence_in_next_chunk() -> None:
    body = "\n".join(f"+ line {index}" for index in range(60))
    text = f"```diff\n{body}\n```\n"

    chunks = split_message(text, limit=200)

    assert len(chunks) > 1
    assert all(len(chunk) <= 200 for chunk in chunks)
    for chunk in chunks[:-1]:
        assert chunk.rstrip().endswith("```")
    for chunk in chunks[1:]:
        assert chunk.startswith("```diff")


async def test_render_review_contains_tool_path_and_diff_fence() -> None:
    payload = {
        "tool": "update_section",
        "path": "Project.md",
        "heading": "Status",
        "diff": "@@ -1 +1 @@\n-planning\n+done",
        "note": "",
    }

    text, parse_mode = render_review(payload)

    assert text.startswith("update_section: Project.md › Status")  # noqa: RUF001
    assert "```diff\n@@ -1 +1 @@\n-planning\n+done\n```" in text
    assert parse_mode == ParseMode.MARKDOWN


async def test_render_review_handles_missing_diff() -> None:
    text, parse_mode = render_review(
        {
            "tool": "delete_note",
            "path": "Old.md",
            "heading": "",
            "diff": "",
            "note": "Preview unavailable: boom",
        }
    )

    assert "(preview unavailable)" in text
    assert "Preview unavailable: boom" in text
    assert parse_mode == ParseMode.MARKDOWN


async def test_render_review_falls_back_to_plain_text_on_backtick() -> None:
    text, parse_mode = render_review(
        {"tool": "update_section", "path": "P.md", "heading": "S", "diff": "-`code`", "note": ""}
    )

    assert parse_mode is None
    assert "```" not in text


async def test_resume_that_interrupts_again_shows_a_fresh_review() -> None:
    payload = {"review_id": "def", "tool": "delete_note", "path": "Old.md", "diff": "", "note": ""}
    graph = _FakeGraph(
        [{"__interrupt__": (SimpleNamespace(value=payload),), "messages": []}],
        pending={"review_id": "abc"},
    )
    message = _FakeMessage()
    callback = _FakeCallback("rv:abc:approve", message)

    await handle_callback(cast(CallbackQuery, callback), _deps(graph))

    answer = message.answers[0]
    assert "delete_note: Old.md" in answer["text"]
    assert isinstance(answer["reply_markup"], InlineKeyboardMarkup)
    assert "rv:def:approve" in str(answer["reply_markup"].inline_keyboard)


async def test_stats_command_uses_trace_store() -> None:
    stats = TraceStats(
        calls=3,
        prompt_tokens=120,
        completion_tokens=45,
        avg_latency_ms=850.0,
        tool_call_counts={"search_vault": 2},
    )
    message = _FakeMessage(text="/stats")

    await handle_stats(cast(Message, message), _deps(_FakeGraph(), _FakeTracer(stats)))

    assert [answer["text"] for answer in message.answers] == [render_stats(stats)]

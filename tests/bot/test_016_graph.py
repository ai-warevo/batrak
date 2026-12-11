"""The LangGraph agent loop and the destructive-tool review gate (task 016).

Behaviour runs on `InMemorySaver` with a scripted fake model and a fake bridge, so the
default gate needs neither Docker nor `llama.cpp`. Only the restart test is DB-gated:
it proves a paused interrupt survives a pool reopen (NFR-02).
"""

import json
import os
import uuid
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, cast

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphRecursionError
from langgraph.types import Command
from openai import AsyncOpenAI
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from notekeeper_bot.config import BotSettings
from notekeeper_bot.graph.preview import section_body, unwrap_vault_note
from notekeeper_bot.graph.steps import (
    ACTION_FIELDS,
    APOLOGY,
    STEP_TEXT_FIELDS,
    SYSTEM_PROMPT,
    TOO_LONG,
    step_message,
)
from notekeeper_bot.graph.workflow import REJECTION_PREFIX, build_graph
from notekeeper_bot.mcp_bridge import McpBridgeError, NotekeeperBridge
from notekeeper_bot.tracing import TraceStore
from notekeeper_mcp import server as mcp_server

DSN = os.getenv("NK_TEST_DB_DSN", "")
db_required = pytest.mark.skipif(not DSN, reason="NK_TEST_DB_DSN is not set")

PAYLOAD_KEYS = {"kind", "review_id", "tool", "args", "path", "heading", "diff", "note"}
# The documented pool configuration (`dict_row`) is what `AsyncPostgresSaver` expects.
Pool = AsyncConnectionPool[AsyncConnection[dict[str, Any]]]


def _call(name: str, arguments: dict[str, Any] | str, call_id: str = "call_1") -> dict[str, Any]:
    """One tool call as the assistant message carries it: the arguments stay a JSON string."""
    raw = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": raw}}


def _update(content: str = "Done", call_id: str = "call_1") -> dict[str, Any]:
    return _call(
        "update_section",
        {"path": "Project.md", "heading": "Status", "new_content": content},
        call_id,
    )


def _delete(call_id: str = "call_1") -> dict[str, Any]:
    return _call("delete_note", {"path": "Old.md"}, call_id)


def _step(action: str, **fields: Any) -> str:
    """One model step as the wire carries it: every field present, empty where unused."""
    step: dict[str, Any] = dict.fromkeys(STEP_TEXT_FIELDS, "")
    step.update({"action": action, "limit": 0, **fields})
    return json.dumps(step, ensure_ascii=False)


def _raw(content: str, finish_reason: str = "stop") -> Any:
    """A completion whose content is whatever a server without a grammar would return."""
    message = SimpleNamespace(content=content, tool_calls=None)
    choice = SimpleNamespace(message=message, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], usage=None)


def _completion(content: str = "", calls: Sequence[dict[str, Any]] = ()) -> Any:
    """One canned `ChatCompletion` carrying a step: a call becomes the step a
    grammar-constrained model writes for it, and text becomes a `reply` step."""
    if calls:
        call = calls[0]  # one action per step
        fields = json.loads(call["function"]["arguments"])
        if "new_content" in fields:  # the tool's name for the step's `content`
            fields["content"] = fields.pop("new_content")
        content = _step(call["function"]["name"], **fields)
    elif content:
        content = _step("reply", content=content)
    message = SimpleNamespace(content=content, tool_calls=None)
    choice = SimpleNamespace(message=message, finish_reason="stop")
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5)
    return SimpleNamespace(choices=[choice], usage=usage)


class _FakeCompletions:
    """Scripted `chat.completions`; the last entry repeats so only the loop can end a turn."""

    def __init__(self, script: Sequence[Any]) -> None:
        self._script = list(script)
        self.requests: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.requests.append(kwargs)
        return self._script.pop(0) if len(self._script) > 1 else self._script[0]


class _FakeModel:
    def __init__(self, script: Sequence[Any]) -> None:
        self.completions = _FakeCompletions(script)
        self.chat = SimpleNamespace(completions=self.completions)


class _FakeBridge:
    def __init__(self, note: str | None = None, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._note = note
        self._error = error

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        self.calls.append((name, arguments))
        if name != "read_note":
            return f"{name} ok"
        if self._error is not None:
            raise self._error
        if self._note is not None:
            return self._note
        if "heading" in arguments:
            path = arguments["path"]
            return f'<vault_note path="{path}" heading="Status">\n# Status\nplanning\n</vault_note>'
        path = arguments["path"]
        return f'<vault_note path="{path}">\n# Old note\n\none\ntwo\n</vault_note>'


class _FakeTracer:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def record(self, **kwargs: Any) -> None:
        self.rows.append(kwargs)


def _settings() -> BotSettings:
    return BotSettings(_env_file=None, tg_bot_token="1:test", tg_allowed_user_ids=[1])  # type: ignore[call-arg]


def _graph(
    model: Any,
    bridge: Any,
    tracer: Any,
    saver: Any = None,
) -> Any:
    return build_graph(
        cast(AsyncOpenAI, model),
        cast(NotekeeperBridge, bridge),
        cast(TraceStore, tracer),
        _settings(),
        saver if saver is not None else InMemorySaver(),
    )


def _entry(chat_id: int = 1, text: str = "Update the Status section") -> dict[str, Any]:
    return {
        "messages": [{"role": "user", "content": text}],
        "chat_id": chat_id,
        "trace_id": "trace-1",
    }


def _config(chat_id: int = 1, limit: int = 10) -> dict[str, Any]:
    return {"recursion_limit": limit, "configurable": {"thread_id": str(chat_id)}}


def _interrupt(result: dict[str, Any]) -> dict[str, Any]:
    assert result.get("__interrupt__"), "the graph did not pause on interrupt()"
    return cast(dict[str, Any], result["__interrupt__"][0].value)


async def test_safe_tool_call_executes_without_interrupt() -> None:
    model = _FakeModel(
        [_completion(calls=[_call("search_vault", {"query": "status"})]), _completion("Found it.")]
    )
    bridge = _FakeBridge()
    graph = _graph(model, bridge, _FakeTracer())

    result = await graph.ainvoke(_entry(), _config())

    assert "__interrupt__" not in result
    assert ("search_vault", {"query": "status"}) in bridge.calls
    assert result["messages"][-1]["content"] == "Found it."


async def test_update_section_interrupts_before_execution() -> None:
    bridge = _FakeBridge()
    graph = _graph(_FakeModel([_completion(calls=[_update()])]), bridge, _FakeTracer())

    payload = _interrupt(await graph.ainvoke(_entry(), _config()))

    assert payload["tool"] == "update_section"
    assert [name for name, _ in bridge.calls] == ["read_note"]  # preview only, no write


async def test_interrupt_payload_contract_keys() -> None:
    graph = _graph(_FakeModel([_completion(calls=[_update()])]), _FakeBridge(), _FakeTracer())

    payload = _interrupt(await graph.ainvoke(_entry(), _config()))

    assert set(payload) == PAYLOAD_KEYS
    assert payload["kind"] == "review"
    assert len(payload["review_id"]) == 32
    assert payload["path"] == "Project.md"
    assert payload["heading"] == "Status"
    assert payload["args"]["new_content"] == "Done"
    assert payload["note"]


async def test_interrupt_diff_contains_minus_and_plus_lines() -> None:
    graph = _graph(_FakeModel([_completion(calls=[_update()])]), _FakeBridge(), _FakeTracer())

    diff = _interrupt(await graph.ainvoke(_entry(), _config()))["diff"]

    assert "-planning" in diff
    assert "+Done" in diff
    assert "a/Project.md" in diff
    assert "# Status" not in diff  # the heading line survives the patch, so it is not a hunk


async def test_delete_note_interrupts_with_removal_diff() -> None:
    graph = _graph(_FakeModel([_completion(calls=[_delete()])]), _FakeBridge(), _FakeTracer())

    payload = _interrupt(await graph.ainvoke(_entry(), _config()))

    assert payload["tool"] == "delete_note"
    assert "-two" in payload["diff"]
    assert "+two" not in payload["diff"]
    assert payload["heading"] == ""


async def test_approve_resume_executes_tool() -> None:
    model = _FakeModel([_completion(calls=[_update()]), _completion("Updated Status to Done.")])
    bridge = _FakeBridge()
    graph = _graph(model, bridge, _FakeTracer())
    await graph.ainvoke(_entry(), _config())

    result = await graph.ainvoke(Command(resume={"action": "approve"}), _config())

    expected = {"path": "Project.md", "heading": "Status", "new_content": "Done"}
    assert ("update_section", expected) in bridge.calls
    assert result["messages"][-1]["content"] == "Updated Status to Done."


async def test_cancel_resume_never_calls_destructive_tool() -> None:
    bridge = _FakeBridge()
    graph = _graph(_FakeModel([_completion(calls=[_update()])]), bridge, _FakeTracer())
    await graph.ainvoke(_entry(), _config())

    result = await graph.ainvoke(Command(resume={"action": "cancel"}), _config())

    assert result["cancelled"] is True
    # The preview re-runs when the resume re-enters `review_node`; nothing else ran.
    assert [name for name, _ in bridge.calls] == ["read_note", "read_note"]


async def test_revise_corrects_the_step_in_a_focused_request_and_previews_again() -> None:
    model = _FakeModel([_completion(calls=[_update()]), _completion(calls=[_update("Done, ok")])])
    bridge = _FakeBridge()
    graph = _graph(model, bridge, _FakeTracer())
    await graph.ainvoke(_entry(), _config())

    result = await graph.ainvoke(
        Command(resume={"action": "revise", "feedback": "mention APPROVED-9931"}), _config()
    )

    # Asked in a focused request: the refused step and the feedback, no conversation.
    assert len(model.completions.requests) == 2
    correction = model.completions.requests[1]["messages"]
    assert correction[0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert "mention APPROVED-9931" in correction[1]["content"]
    assert '"content": "Done"' in correction[1]["content"]  # the step as it was proposed
    # The refusal stays in the history as the refused call's result...
    rejection = next(m for m in result["messages"] if m.get("role") == "tool")
    assert rejection["content"] == f"{REJECTION_PREFIX}mention APPROVED-9931"
    # ...and the corrected change is previewed again, not executed on the way.
    payload = _interrupt(result)
    assert payload["tool"] == "update_section"
    assert payload["args"]["new_content"] == "Done, ok"
    assert [name for name, _ in bridge.calls] == ["read_note", "read_note", "read_note"]


async def test_revise_without_a_usable_correction_gives_the_agent_another_try() -> None:
    model = _FakeModel(
        [_completion(calls=[_update()]), _raw("no idea"), _completion(calls=[_update("Done!")])]
    )
    bridge = _FakeBridge()
    graph = _graph(model, bridge, _FakeTracer())
    await graph.ainvoke(_entry(), _config())

    result = await graph.ainvoke(
        Command(resume={"action": "revise", "feedback": "add the tests"}), _config()
    )

    assert len(model.completions.requests) == 3
    replayed = model.completions.requests[2]["messages"]
    assert any(
        m.get("role") == "tool" and str(m.get("content", "")).startswith(REJECTION_PREFIX)
        for m in replayed
    )
    assert _interrupt(result)["args"]["new_content"] == "Done!"  # the agent's own second try
    assert [name for name, _ in bridge.calls] == ["read_note", "read_note", "read_note"]


async def test_revise_then_approve_full_loop() -> None:
    model = _FakeModel(
        [
            _completion(calls=[_update()]),
            _completion(calls=[_update("Done (>90% coverage)", call_id="call_2")]),
            _completion("Updated with the coverage note."),
        ]
    )
    bridge = _FakeBridge()
    graph = _graph(model, bridge, _FakeTracer())
    await graph.ainvoke(_entry(), _config())
    await graph.ainvoke(
        Command(resume={"action": "revise", "feedback": "add the coverage note"}), _config()
    )

    result = await graph.ainvoke(Command(resume={"action": "approve"}), _config())

    executed = [args for name, args in bridge.calls if name == "update_section"]
    assert len(executed) == 1  # only the revised payload reached the vault
    assert "coverage" in executed[0]["new_content"]
    assert result["messages"][-1]["content"] == "Updated with the coverage note."


@pytest.mark.parametrize("call", [_update(), _delete()], ids=["update_section", "delete_note"])
async def test_review_gate_covers_both_destructive_tools(call: dict[str, Any]) -> None:
    bridge = _FakeBridge()
    graph = _graph(_FakeModel([_completion(calls=[call])]), bridge, _FakeTracer())

    payload = _interrupt(await graph.ainvoke(_entry(), _config()))

    assert payload["tool"] == call["function"]["name"]
    assert payload["diff"]
    assert [name for name, _ in bridge.calls] == ["read_note"]


async def test_preview_failure_still_interrupts() -> None:
    bridge = _FakeBridge(error=McpBridgeError("The note service is unavailable right now."))
    graph = _graph(_FakeModel([_completion(calls=[_update()])]), bridge, _FakeTracer())

    payload = _interrupt(await graph.ainvoke(_entry(), _config()))

    assert payload["diff"] == ""
    assert payload["note"].startswith("Preview unavailable: ")


async def test_recursion_limit_enforced() -> None:
    looping = _FakeModel([_completion(calls=[_call("search_vault", {"query": "x"})])])
    graph = _graph(looping, _FakeBridge(), _FakeTracer())

    with pytest.raises(GraphRecursionError):
        await graph.ainvoke(_entry(), _config(limit=10))


async def test_system_prompt_bytes_identical_across_turns() -> None:
    model = _FakeModel(
        [_completion(calls=[_call("search_vault", {"query": "x"})]), _completion("Done.")]
    )
    await _graph(model, _FakeBridge(), _FakeTracer()).ainvoke(_entry(), _config())

    systems = [json.dumps(request["messages"][0]) for request in model.completions.requests]
    assert len(systems) == 2
    assert len(set(systems)) == 1
    assert json.loads(systems[0]) == {"role": "system", "content": SYSTEM_PROMPT}


async def test_step_schema_bytes_identical_across_turns() -> None:
    model = _FakeModel(
        [_completion(calls=[_call("search_vault", {"query": "x"})]), _completion("Done.")]
    )
    await _graph(model, _FakeBridge(), _FakeTracer()).ainvoke(_entry(), _config())

    formats = [
        json.dumps(request["response_format"], sort_keys=True)
        for request in model.completions.requests
    ]
    assert len(formats) == 2
    assert len(set(formats)) == 1
    assert all("tools" not in request for request in model.completions.requests)


async def test_step_protocol_covers_every_mcp_tool_with_its_real_parameters() -> None:
    """`ACTION_FIELDS` names the tools by hand: this pins it to the server that runs them."""
    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}

    assert set(ACTION_FIELDS) == set(tools)
    for name, fields in ACTION_FIELDS.items():
        assert set(fields) <= set(tools[name].input_schema["properties"]), name


def test_step_message_is_one_call_with_only_the_used_fields() -> None:
    message = step_message(_step("update_section", path="A.md", heading="Status", content="Done"))

    call = message["tool_calls"][0]
    assert message["content"] == ""
    assert call["type"] == "function"
    assert call["id"]
    assert call["function"]["name"] == "update_section"
    # Empty fields never reach the tool and `limit` 0 means the tool's own default; the
    # step's `content` arrives under the name the tool uses.
    assert json.loads(call["function"]["arguments"]) == {
        "path": "A.md",
        "heading": "Status",
        "new_content": "Done",
    }


def test_step_content_is_the_reply_or_the_note_text() -> None:
    reply = step_message(_step("reply", content="  In progress.  ", path="ignored.md"))
    note = step_message(_step("create_note", path="Ideas.md", content="- a", limit=5))

    assert reply == {"role": "assistant", "content": "In progress."}
    call = note["tool_calls"][0]
    assert call["function"]["name"] == "create_note"
    arguments = json.loads(call["function"]["arguments"])
    assert arguments == {"path": "Ideas.md", "content": "- a", "limit": 5}


async def test_unusable_step_answers_with_apology_and_calls_nothing() -> None:
    """What the model does without a grammar, each shape measured on gemma-3-12b:
    prose that announces an action, or a call written as text with an invented name."""
    shapes = (
        "Okay, I will update the note.",
        '```json\n{"function": "update_note", "arguments": {}}\n```',
        '{"action": "update_note"}',
    )
    for content in shapes:
        bridge = _FakeBridge()
        graph = _graph(_FakeModel([_raw(content)]), bridge, _FakeTracer())

        result = await graph.ainvoke(_entry(), _config())

        assert result["messages"][-1] == {"role": "assistant", "content": APOLOGY}, content
        assert bridge.calls == []  # the vault never saw a half-understood request


async def test_step_cut_off_by_max_tokens_names_the_limit() -> None:
    """A step longer than `max_tokens` arrives truncated: it must not be executed half-way."""
    cut = _raw('{"action": "create_note", "path": "a.md", "content": "too long', "length")
    graph = _graph(_FakeModel([cut]), _FakeBridge(), _FakeTracer())

    result = await graph.ainvoke(_entry(), _config())

    assert result["messages"][-1] == {"role": "assistant", "content": TOO_LONG.format(limit=1024)}


async def test_empty_completion_answers_with_apology() -> None:
    empty = SimpleNamespace(choices=[], usage=None)
    graph = _graph(_FakeModel([empty]), _FakeBridge(), _FakeTracer())

    result = await graph.ainvoke(_entry(), _config())

    assert result["messages"][-1] == {"role": "assistant", "content": APOLOGY}


async def test_thread_id_is_chat_id() -> None:
    bridge = _FakeBridge()
    graph = _graph(_FakeModel([_completion(calls=[_delete()])]), bridge, _FakeTracer())
    first = _interrupt(await graph.ainvoke(_entry(chat_id=1), _config(1)))
    second = _interrupt(await graph.ainvoke(_entry(chat_id=2), _config(2)))

    assert first["review_id"] != second["review_id"]
    state_one = await graph.aget_state(_config(1))
    state_two = await graph.aget_state(_config(2))
    assert state_one.values["chat_id"] == 1
    assert state_two.values["chat_id"] == 2
    assert state_one.next == ("review",)
    assert state_two.next == ("review",)

    await graph.ainvoke(Command(resume={"action": "cancel"}), _config(1))

    assert (await graph.aget_state(_config(2))).next == ("review",)  # other chat untouched


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('<vault_note path="a.md">\nbody</vault_note>', "body"),
        ('<vault_note path="a.md" heading="H">\n# H\nbody</vault_note>', "# H\nbody"),
        ("plain body", "plain body"),
        ('<vault_note path="a.md">\n<\\/vault_note></vault_note>', "</vault_note>"),
    ],
)
def test_unwrap_vault_note_is_tolerant(raw: str, expected: str) -> None:
    assert unwrap_vault_note(raw) == expected


def test_section_body_drops_the_heading_line() -> None:
    assert section_body("# Status\nplanning\nmore") == "planning\nmore"
    assert section_body("# Status") == ""
    assert section_body("planning") == "planning"


async def _open_pool() -> Pool:
    pool: Pool = AsyncConnectionPool(
        DSN,
        min_size=1,
        max_size=4,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=False,
    )
    await pool.open()
    return pool


async def _drop_thread(pool: Pool, thread: str) -> None:
    for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
        async with pool.connection() as conn:
            await conn.execute(f"DELETE FROM {table} WHERE thread_id = %s", (thread,))


@db_required
async def test_checkpoint_survives_reopen() -> None:
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    thread = f"test-016-{uuid.uuid4().hex}"
    config = {"recursion_limit": 10, "configurable": {"thread_id": thread}}
    bridge = _FakeBridge()
    pool = await _open_pool()
    try:
        saver = AsyncPostgresSaver(pool)
        await saver.setup()
        graph = _graph(_FakeModel([_completion(calls=[_update()])]), bridge, _FakeTracer(), saver)
        payload = _interrupt(await graph.ainvoke(_entry(chat_id=99), config))
    finally:
        await pool.close()  # the bot "restarts"

    reopened = await _open_pool()
    try:
        graph = _graph(
            _FakeModel([_completion("Updated Status to Done.")]),
            bridge,
            _FakeTracer(),
            AsyncPostgresSaver(reopened),
        )
        state = await graph.aget_state(config)
        pending = [intr.value for task in state.tasks for intr in (task.interrupts or ())]
        assert state.next == ("review",)
        assert pending[0]["review_id"] == payload["review_id"]

        result = await graph.ainvoke(Command(resume={"action": "approve"}), config)

        assert result["messages"][-1]["content"] == "Updated Status to Done."
        assert "update_section" in {name for name, _ in bridge.calls}
    finally:
        await _drop_thread(reopened, thread)
        await reopened.close()

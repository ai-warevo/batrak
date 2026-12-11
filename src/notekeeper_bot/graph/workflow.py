"""The agent loop: `agent` -> `tools` / `review`, per `docs/ARCHITECTURE.md` §4.

`SYSTEM_PROMPT` and the step schema never change between turns: `llama.cpp` reuses its
prompt KV-cache only while the request prefix is byte-identical (`NFR-01`), so the
per-turn diff goes into the message list, never into `system`.

Each model step is one grammar-constrained JSON object naming the next action
(`steps.py`); this module turns it into an ordinary assistant `tool_calls` message, so
the loop below stays a plain tool-calling graph.

Destructive mutations (`update_section`, `delete_note`) pause on `interrupt()` before
the MCP server sees them; `Command(resume={"action": …})` then executes the call,
comes back with the corrected change (`steps.correction_prompt`) for a second review,
or ends with the vault untouched.
The diff the owner reviews is built in `preview.py`.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Literal, cast

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletionMessageParam

from notekeeper_bot.config import BotSettings
from notekeeper_bot.graph.preview import ERROR_PREFIX, preview
from notekeeper_bot.graph.state import BotState, ReviewPayload
from notekeeper_bot.graph.steps import (
    STEP_FORMAT,
    SYSTEM_PROMPT,
    correction_prompt,
    proposed_step,
    step_message,
)
from notekeeper_bot.mcp_bridge import McpBridgeError, NotekeeperBridge
from notekeeper_bot.observability import record_llm, record_review
from notekeeper_bot.tracing import TraceStore, new_trace_id

DESTRUCTIVE_TOOLS = frozenset({"update_section", "delete_note"})
REJECTION_PREFIX = "REJECTED BY USER REVIEW: "
REVIEW_HINTS = {
    "update_section": "update_section replaces the body of a heading.",
    "delete_note": "delete_note moves the note into .trash.",
}


def _arguments(call: dict[str, Any]) -> dict[str, Any]:
    """The call's arguments. The graph wrote them (`steps.step_message`), so they parse."""
    return cast(dict[str, Any], json.loads(call["function"]["arguments"]))


def _tool_calls(state: BotState) -> list[dict[str, Any]]:
    last = state["messages"][-1] if state["messages"] else {}
    return list(last.get("tool_calls") or [])


def _destructive_call(state: BotState) -> dict[str, Any]:
    # ponytail: only the first destructive call of a turn is previewed; at temperature 0
    # the model emits one mutation per turn. Upgrade path: loop a review per call.
    for call in _tool_calls(state):
        if call["function"]["name"] in DESTRUCTIVE_TOOLS:
            return call
    raise LookupError("review node reached without a destructive tool call")


def route_after_agent(state: BotState) -> Literal["tools", "review", "end"]:
    calls = _tool_calls(state)
    if not calls:
        return "end"
    if any(call["function"]["name"] in DESTRUCTIVE_TOOLS for call in calls):
        return "review"
    return "tools"


def route_after_review(state: BotState) -> Literal["tools", "agent", "review", "end"]:
    if state.get("cancelled"):
        return "end"
    last = state["messages"][-1]
    if state.get("revised") and last.get("role") == "assistant":
        return route_after_agent(state)  # the corrected change is previewed again
    if last.get("role") == "tool" and str(last.get("content", "")).startswith(REJECTION_PREFIX):
        return "agent"
    return "tools"


def _review_outcome(call: dict[str, Any], decision: Any) -> dict[str, Any]:
    """Translate the resume value into a graph update for `route_after_review`."""
    choice = decision if isinstance(decision, dict) else {}
    action = str(choice.get("action", "cancel"))
    if action == "approve":
        return {"pending_review": None, "revised": False}
    return {"cancelled": True, "pending_review": None, "revised": False}  # untouched


async def _model_step(
    model: Any,
    settings: BotSettings,
    tracer: Any,
    messages: list[dict[str, Any]],
    *,
    trace: str,
    step: int,
    chat_id: int,
) -> dict[str, Any]:
    """One grammar-constrained step as an assistant message, traced and counted.

    An exception is the caller's to handle: a failed agent step ends the turn, a failed
    correction falls back to the agent loop.
    """
    started = time.perf_counter()
    try:
        completion = await model.chat.completions.create(
            model=settings.ai_llm_model,
            # The state holds plain dicts on purpose (`graph/state.py`); the SDK wants
            # its own TypedDicts, and the wire bytes are identical either way.
            messages=cast(list[ChatCompletionMessageParam], messages),
            # One grammar for every step: the model can only render a valid step.
            # The SDK types this parameter as a class; on the wire it is this dict.
            response_format=cast(Any, STEP_FORMAT),
            max_tokens=settings.max_tokens,  # `AGENTS.md` §2 pins 1024
            temperature=0.0,
            extra_body={"chat_template_kwargs": {"add_generation_prompt": True}},
        )
    except Exception:
        record_llm("error", time.perf_counter() - started, 0, 0)
        raise
    latency_ms = int((time.perf_counter() - started) * 1000)
    choice = completion.choices[0] if completion.choices else None
    prompt_tokens = int(getattr(completion.usage, "prompt_tokens", 0) or 0)
    completion_tokens = int(getattr(completion.usage, "completion_tokens", 0) or 0)
    record_llm("ok", latency_ms / 1000, prompt_tokens, completion_tokens)
    assistant = step_message(
        choice.message.content if choice else None,
        cut_off=bool(choice and choice.finish_reason == "length"),
        max_tokens=settings.max_tokens,
    )
    await tracer.record(
        trace_id=trace,
        chat_id=chat_id,
        step=step,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        latency_ms=latency_ms,
        tool_calls=[str(call["function"]["name"]) for call in assistant.get("tool_calls") or []],
    )
    return assistant


async def _revision(
    model: Any,
    settings: BotSettings,
    tracer: Any,
    state: BotState,
    call: dict[str, Any],
    feedback: str,
) -> dict[str, Any]:
    """The owner refused the change with a note: come back with the corrected change.

    Without a usable correction the refusal alone goes back to the agent, which then
    has another try, as before the correction request existed.
    """
    # A `tool` result for the refused call id: without it the next request to a strict
    # provider is malformed ("tool message without preceding assistant tool_calls").
    rejection = {
        "role": "tool",
        "tool_call_id": str(call.get("id", "")),
        "content": f"{REJECTION_PREFIX}{feedback}",
    }
    request = next(
        (
            str(m.get("content") or "")
            for m in reversed(state["messages"])
            if m.get("role") == "user"
        ),
        "",
    )
    try:
        corrected = await _model_step(
            model,
            settings,
            tracer,
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": correction_prompt(
                        request,
                        proposed_step(str(call["function"]["name"]), _arguments(call)),
                        feedback,
                    ),
                },
            ],
            trace=str(state.get("trace_id") or new_trace_id()),
            step=int(state.get("step", 0)),  # the agent step that proposed the refused call
            chat_id=int(state.get("chat_id", 0)),
        )
    except Exception:
        corrected = None
    messages = (
        [rejection] if not corrected or not corrected.get("tool_calls") else [rejection, corrected]
    )
    return {"messages": messages, "pending_review": None, "revised": True}


async def _call_tool(bridge: NotekeeperBridge, name: str, args: dict[str, Any]) -> str:
    try:
        return await bridge.call(name, args)
    except McpBridgeError as err:
        # Already user-safe (no URL, no credentials): a dead service is a tool error, not
        # a crashed turn, so the model can apologise or retry within `recursion_limit`.
        return f"{ERROR_PREFIX}{err}"


def build_graph(
    model: AsyncOpenAI,
    bridge: NotekeeperBridge,
    tracer: TraceStore,
    settings: BotSettings,
    saver: BaseCheckpointSaver[Any],
) -> CompiledStateGraph[BotState, Any, BotState, BotState]:
    """Compile the workflow; production passes `AsyncPostgresSaver`, tests `InMemorySaver`."""

    async def agent_node(state: BotState) -> dict[str, Any]:
        step = int(state.get("step", 0)) + 1
        # One id for the whole turn; the entrypoint seeds it, and every step of a turn
        # that arrived without one still shares a single id instead of logging "".
        trace_id = str(state.get("trace_id") or new_trace_id())
        chat = int(state.get("chat_id", 0))
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            *state["messages"],
        ]
        assistant = await _model_step(
            model, settings, tracer, messages, trace=trace_id, step=step, chat_id=chat
        )
        return {"messages": [assistant], "step": step, "trace_id": trace_id}

    async def tools_node(state: BotState) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        for call in _tool_calls(state):
            name = str(call["function"]["name"])
            content = await _call_tool(bridge, name, _arguments(call))
            results.append(
                {"role": "tool", "tool_call_id": str(call.get("id", "")), "content": content}
            )
        return {"messages": results}

    async def review_node(state: BotState) -> dict[str, Any]:
        call = _destructive_call(state)
        name = call["function"]["name"]
        args = _arguments(call)
        payload: ReviewPayload = {
            "kind": "review",
            "review_id": uuid.uuid4().hex,  # echoed by every inline button
            "tool": name,
            "args": args,
            "path": str(args.get("path", "")),
            "heading": str(args.get("heading", "")) if name == "update_section" else "",
            "diff": "",
            "note": REVIEW_HINTS.get(name, ""),
        }
        try:
            payload["diff"] = await preview(bridge, name, args)
        except Exception as err:
            payload["note"] = f"Preview unavailable: {err}"
        # Resuming re-runs this node from the top, so nothing above is a side effect.
        decision = interrupt(payload)
        record_review(decision)
        if isinstance(decision, dict) and decision.get("action") == "revise":
            return await _revision(
                model, settings, tracer, state, call, str(decision.get("feedback", "")).strip()
            )
        return _review_outcome(call, decision)

    builder = StateGraph(BotState)
    builder.add_node("agent", agent_node)
    builder.add_node("tools", tools_node)
    builder.add_node("review", review_node)
    builder.add_edge(START, "agent")
    builder.add_conditional_edges(
        "agent", route_after_agent, {"tools": "tools", "review": "review", "end": END}
    )
    builder.add_edge("tools", "agent")
    builder.add_conditional_edges(
        "review",
        route_after_review,
        {"tools": "tools", "agent": "agent", "review": "review", "end": END},
    )
    return builder.compile(checkpointer=saver)

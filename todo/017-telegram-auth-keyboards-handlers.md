# 017 — `notekeeper_bot`: Telegram auth middleware, review keyboards, handlers

## Goal & Phase Reference
**Phase 4** (`docs/ROADMAP.md` — *Phase 4*, bullets 1 and 4: `aiogram 3` outer auth middleware, and the `[✅ Approve] / [✏️ Request Changes] / [❌ Cancel]` resume loop), implementing **FR-B1** and **BR-01**.
Single outcome: only `TG_ALLOWED_USER_IDS` drives the bot (silently), and every `interrupt()` from task 016 reaches Telegram as buttons that resume the graph.

## Dependencies
`016-langgraph-agent-and-review-gate.md`

## Files to Create / Modify
* Create: `src/notekeeper_bot/telegram/middleware.py` (≤ 60 lines)
* Create: `src/notekeeper_bot/telegram/keyboards.py` (≤ 70 lines)
* Create: `src/notekeeper_bot/telegram/handlers.py` (≤ 300 lines)
* Create: `tests/bot/test_017_telegram.py`

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. Auth middleware — silent drop (`AGENTS.md §3`, FR-B1)
```python
from aiogram import BaseMiddleware
from aiogram.types import TelegramObject, UpdateEvent

class AuthMiddleware(BaseMiddleware):
    def __init__(self, allowed_user_ids: set[int]) -> None:
        self._allowed = frozenset(allowed_user_ids)

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: UpdateEvent, data: dict[str, Any]) -> Any:
        user = getattr(event, "from_user", None)
        if user is None or user.id not in self._allowed:
            return None            # NO reply, NO exception, NO log of the user id
        return await handler(event, data)
```
* Registered on **every** update type: `dp.update.outer_middleware(AuthMiddleware(set(settings.tg_allowed_user_ids)))` — `Dispatcher().update.outer_middleware` is the outer gate, not `message.outer_middleware`, which would leave `callback_query` open.
* "Silent" is a requirement, not a style: replying "you are not allowed" confirms the bot exists. Return `None` before calling `handler`, and do not log the rejected user id at `INFO` (debug-level, id omitted).
* Callback queries carry `from_user` too, so button presses from a different account are dropped by the same gate.

### 2. Keyboards (`telegram/keyboards.py`)
```python
APPROVE_LABEL = "✅ Approve"
REVISE_LABEL = "✏️ Request Changes"
CANCEL_LABEL = "❌ Cancel"


def review_keyboard(review_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=APPROVE_LABEL, callback_data=f"rv:{review_id}:approve"),
        InlineKeyboardButton(text=REVISE_LABEL, callback_data=f"rv:{review_id}:revise"),
        InlineKeyboardButton(text=CANCEL_LABEL, callback_data=f"rv:{review_id}:cancel"),
    ]])
```
* Telegram caps `callback_data` at **64 bytes**. `rv:` + 32-hex `review_id` + `:approve` = 43 bytes — fine. A test asserts ≤ 64 for all three actions, because a longer id scheme (e.g. a full path in the callback) will silently break the buttons.
* Parse with `str.split(":", 2)` and reject anything that does not start with `rv:`.
* Stale buttons: a user may press an old review's button. Compare the pressed `review_id` with the currently pending one; if they differ, `answerCallbackQuery("This review is no longer active")` and **do not** resume the graph.

### 3. Dependency bundle so handlers are testable
```python
@dataclass
class BotDeps:
    settings: BotSettings
    graph: CompiledStateGraph
    bridge: NotekeeperBridge
    tracer: TraceStore

def build_router(deps: BotDeps) -> Router: ...
```
No module-level singletons, no `import bot` globals — the tests inject fakes.

### 4. Pending-review detection (restart-safe, NFR-02)
Ask the graph, not your own memory:
```python
async def pending_interrupt(deps: BotDeps, chat_id: int) -> dict[str, Any] | None:
    config = {"configurable": {"thread_id": str(chat_id)}}
    state = await deps.graph.aget_state(config)
    if state.next:
        for task in state.tasks:
            for intr in getattr(task, "interrupts", ()):
                return intr.value        # the payload from task 016 §5
    return None
```
Do **not** keep the pending review in `FSM` storage — an FSM restart would forget it while the checkpoint still holds a paused graph, and the next user message would then be sent as a fresh turn instead of review feedback.

### 5. Handlers
* `/start`, `/help` — short static text (also the place to restate that note contents are data).
* `/stats` (FR-B3) — `render_stats(await deps.tracer.stats())`, sent as plain text.
* **Text handler:**
  1. `pending = await pending_interrupt(deps, chat_id)`.
  2. If pending and the chat is awaiting critique (see §6) → resume with `Command(resume={"action": "revise", "feedback": text})`.
  3. Else append `{"role": "user", "content": text}` and `await deps.graph.ainvoke(state, config={"recursion_limit": settings.recursion_limit, "configurable": {"thread_id": str(chat_id)}})`.
  4. After the invoke, read the result: if it contains `__interrupt__`, send the diff + keyboard; else send the final assistant text.
* **`callback_query` handler:** `answer_callback_query()` first (Telegram shows a spinner until you do), then
  * `approve` → `Command(resume={"action": "approve"})`
  * `revise` → do **not** resume yet; send `"Что нужно изменить в диффе?"`, set a small in-memory `awaiting_feedback: set[int]` flag for the chat, and return. The next text message becomes the feedback (step 5.2).
  * `cancel` → `Command(resume={"action": "cancel"})` and send `"Cancelled. File was not modified."`
* After any resume, re-run the same "did it interrupt again?" logic — the revise loop re-interrupts (task 016 test 9), so this must be a loop, not a one-shot.

### 6. Rendering the review message
```python
def render_review(payload: dict[str, Any]) -> str:
    diff = payload.get("diff") or "(preview unavailable)"
    return (f"{payload['tool']}: {payload['path']}"
            + (f" › {payload['heading']}" if payload.get("heading") else "")
            + f"\n\n```diff\n{diff}\n```")
```
* Send with `parse_mode=ParseMode.MARKDOWN` and guard: if `diff` contains a backtick, fall back to plain text (Telegram breaks on nested fences).
* Truncate to `settings.max_message_chars - 200` **before** wrapping, and append `"\n…[diff truncated]"`.

### 7. Outgoing chunking (`SEND_REPLY chunk >4096`)
```python
def split_message(text: str, limit: int = 4096) -> list[str]: ...
```
Split on line boundaries; a single line longer than `limit` is hard-split. Never split inside a ```` ``` ```` fence without re-opening it in the next chunk — if a chunk ends inside a fence, append ` ``` ` to it and start the next chunk with ` ```diff `.

### 8. Forbidden
No `notekeeper_mcp`, no filesystem access, no direct Postgres access to the note-index tables (`indexed_files`/`note_chunks`), no direct vault path handling. The only DB touch is `deps.tracer` for `/stats`; everything the handlers do with notes goes through `deps.graph` → `bridge`.

## Unit / Integration Tests to Write
`tests/bot/test_017_telegram.py` — call the middleware and handlers directly with fakes (`SimpleNamespace(from_user=SimpleNamespace(id=…))`); no Telegram network.

1. `test_unauthorized_update_is_dropped_with_zero_replies` — a user outside `TG_ALLOWED_USER_IDS`; handler stub was never awaited, return value is `None`, and `caplog` contains no INFO record.
2. `test_authorized_update_passes_through`.
3. `test_update_without_from_user_is_dropped` (channel posts, anonymous).
4. `test_callback_query_from_other_user_is_dropped` — same allow-list check for callback queries.
5. `test_middleware_is_registered_as_outer_gate` — `dp.update.outer_middleware` contains an `AuthMiddleware` instance after wiring.
6. `test_review_keyboard_has_three_buttons_in_documented_order_and_labels`.
7. `test_callback_data_is_within_64_bytes` — encoded length ≤ 64 for all three actions.
8. `test_parse_callback_rejects_foreign_prefix`.
9. `test_stale_review_id_is_not_resumed` — pending `review_id` differs ⇒ no `Command(resume=…)` recorded on the fake graph.
10. `test_approve_button_resumes_graph_with_approve_action`.
11. `test_cancel_button_resumes_with_cancel_and_sends_cancelled_text`.
12. `test_revise_button_asks_for_critique_and_defers_resume` — no resume yet, a question was sent.
13. `test_next_text_after_revise_resumes_with_feedback` — resume payload is `{"action": "revise", "feedback": "<user text>"}`.
14. `test_text_handler_invokes_graph_with_thread_id_equal_to_chat_id`.
15. `test_recursion_limit_passed_to_config` — `10`.
16. `test_pending_interrupt_read_from_graph_state_not_memory` — fake graph reporting `state.next` yields the payload; a fresh router with empty FSM still detects it (restart-safety test).
17. `test_split_message_chunks_long_reply_under_4096` — a 12000-char reply yields all chunks ≤ 4096 and their concatenation preserves order.
18. `test_split_message_reopens_code_fence_in_next_chunk`.
19. `test_render_review_contains_tool_path_and_diff_fence`.
20. `test_render_review_handles_missing_diff`.
21. `test_stats_command_uses_trace_store` — `/stats` sends `render_stats(...)` output.

## Definition of Done (Verification Commands)
```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest tests/bot/test_017_telegram.py -v
uv run pytest -m "not eval"
awk 'END{print FILENAME, NR}' src/notekeeper_bot/telegram/handlers.py   # must be <= 300
```
All three interrupt branches (`approve`, `revise` loop, `cancel`) must be covered end-to-end here — that is the Phase-4 acceptance criterion.

## Result

**Status:** DONE — `telegram/middleware.py` (51 lines), `telegram/keyboards.py` (51 lines),
`telegram/handlers.py` (286 lines, cap 300), `telegram/__init__.py`, and
`tests/bot/test_017_telegram.py` (28 tests: the 21 from the guide plus 7 for the paths the guide
missed). `notekeeper_bot.telegram` is listed in the bot's `pyproject.toml` so the task-019 wheel
and image actually ship it.

**Gate (all green):**
```
uv run ruff check . && uv run ruff format --check .   All checks passed! / 62 files already formatted
uv run mypy src tests                                Success: no issues found in 55 source files
uv run lint-imports                                  Contracts: 2 kept, 0 broken.
uv run pytest tests/bot/test_017_telegram.py         28 passed
uv run pytest -m "not eval"                          281 passed, 66 skipped
awk 'END{print FILENAME, NR}' telegram/handlers.py   286
```

**Decisions / deviations worth knowing:**
* **The guide's `AuthMiddleware` would have silently dropped every update.** The gate is registered
  on `Dispatcher.update.outer_middleware`, and that observer receives the wrapping
  `aiogram.types.Update`, which has **no `from_user`** (`Update` only exposes `.event`), so the
  documented `getattr(event, "from_user", None)` returns `None` for an authorized owner too. The
  implementation unwraps `Update.event` first (`sender_id()`, catching `UpdateTypeLookupError` for an
  empty update), and the tests deliberately include a real `Update` next to the `SimpleNamespace`
  fakes: the "gate never unwraps" mutation is caught only by that real-`Update` test.
* `render_review` returns `(text, parse_mode)`, not `str`. The backtick fallback needs the parse mode
  to travel with the text, because `parse_mode=None` is what switches off the bot-wide
  `DefaultBotProperties(parse_mode=MARKDOWN)` from task 018 (aiogram resolves `Default("parse_mode")`
  to the bot default, but an explicit `None` stays `None` and is omitted from the request). A diff
  containing a backtick is sent unparsed instead of being rejected by Telegram as malformed Markdown.
* **One `callback.answer()` per query.** The stale notice *is* the answer rather than a second call
  after an empty one; the tests pin `answers == [STALE_REVIEW_TEXT]` / `[None]`. The single fast
  `get_state` read happens before it, which is the only work that can be done before the spinner is
  stopped.
* `BotDeps` gained a fifth field, `awaiting_feedback: set[int]`. Guide §5 asks for a small in-memory
  set; hanging it on the dependency bundle instead of a module global keeps handlers testable and
  stops one test's chat from arming another's. It is not FSM storage on purpose: losing it on a
  restart only costs one extra "what should change?" question, while the paused review itself is
  read back from the checkpoint (`pending_interrupt`).
* `build_dispatcher(deps)` was added although the file list names no such helper: the ordering rule
  ("gate on `update`, before any router") is exactly what guide test 5 must assert, and asserting it
  against a dispatcher the *test* assembles would prove nothing. Task 018's guide already performs
  those same three lines inline, so 018 should call `build_dispatcher(deps)` instead of duplicating
  them; if it keeps the inline version, the helper is still the one covered by test 5.
* `split_message` reserves 32 characters per chunk for the closing fence and the reopening fence, so
  a reopened chunk still fits in `max_message_chars`; a line longer than the budget is hard-split.
  `_open_fence` remembers the opener line (` ```diff `), so the next chunk reopens the fence *with its
  language tag*. The fence test uses `limit=200` to make the crossing deterministic.
* `_last_assistant_text` returns the **last** assistant message even when its content is empty (then
  `APOLOGY` from task 016 is sent); skipping empty entries would resend the previous turn's answer as
  if it were this turn's. Both branches have their own test.
* The review/critique loop stays a single `resume` call per button press: the fresh result is fed
  through the same `deliver()`, so an approved change that hits a second destructive call shows a new
  keyboard instead of ending the loop. `resume_that_interrupts_again` pins it.
* Reused instead of duplicating: `APOLOGY` (016), `render_stats(TraceStats)` and `new_trace_id()`
  (015), `review_keyboard` data prefix constants. `/stats` reads only `deps.tracer`; no handler
  imports `notekeeper_mcp`, touches the filesystem or opens the pool.
* Structured log lines carry the `trace_id`/chat id only — never note bodies — and a rejected update
  logs nothing at all, which is what `test_unauthorized_update_is_dropped_with_zero_replies` asserts
  (`caplog` scoped to the `notekeeper_bot` loggers).

**Mutation checks (injected edit, expected failure observed with `-k`, source restored and
`cmp`-verified; 22 in the first pass, 4 in the second):**
| Mutation | Caught by |
| :--- | :--- |
| gate accepts everyone | `test_unauthorized_update_is_dropped_with_zero_replies` |
| gate never unwraps the `Update` | `test_outer_gate_unwraps_a_real_update_to_its_sender` |
| gate logs the rejected update at INFO | `test_unauthorized_update_is_dropped_with_zero_replies` |
| stale review still resumes | `test_stale_review_id_is_not_resumed` |
| any button resumes with `revise` | `test_approve_button_resumes_graph_with_approve_action` |
| cancel result delivered as a normal answer | `test_cancel_button_resumes_with_cancel_and_sends_cancelled_text` |
| revise button does not arm the feedback flag | `test_revise_button_asks_for_critique_and_defers_resume` |
| revise button resumes without the critique | `test_revise_button_asks_for_critique_and_defers_resume` |
| `thread_id` is not the chat id | `test_text_handler_invokes_graph_with_thread_id_equal_to_chat_id` |
| `recursion_limit` hard-coded | `test_recursion_limit_passed_to_config` |
| `pending_interrupt` ignores `state.next` | `test_completed_thread_does_not_offer_a_stale_review` |
| review header drops the heading | `test_render_review_contains_tool_path_and_diff_fence` |
| backtick diff still sent as Markdown | `test_render_review_falls_back_to_plain_text_on_backtick` |
| split never reopens a fence | `test_split_message_reopens_code_fence_in_next_chunk` |
| split ignores the Telegram limit | `test_split_message_chunks_long_reply_under_4096` |
| deliver ignores the interrupt payload | `test_resume_that_interrupts_again_shows_a_fresh_review` |
| text handler ignores the critique flag | `test_next_text_after_revise_resumes_with_feedback` |
| `/stats` does not read the trace store | `test_stats_command_uses_trace_store` |
| gate registered on `message` instead of `update` | `test_middleware_is_registered_as_outer_gate` |
| approve label changed | `test_review_keyboard_has_three_buttons_in_documented_order_and_labels` |
| foreign callback prefix accepted | `test_parse_callback_rejects_foreign_prefix` |
| unknown callback action accepted | `test_parse_callback_rejects_foreign_prefix` |
| empty answer sent instead of `APOLOGY` | `test_empty_answer_is_replaced_with_apology` |
| empty last answer falls back to the previous turn | `test_empty_answer_is_replaced_with_apology` |

Two mutations were **missed on the first pass**, both test weaknesses rather than code gaps, and both
fixes were re-verified in the second pass: the label test compared the button texts with the very
constants it mutated (now compared with the literal documented labels), and the `state.next` guard
could not be distinguished by a fake whose `next` and `tasks` always agreed (the fake gained
`paused=False`: a completed thread keeps its last task list but has no `next`).

**Environment deviation:** none needed — every task-017 test runs without Telegram, `llama.cpp` or
PostgreSQL, so the full suite ran without `NK_TEST_DB_DSN` (66 DB-gated skips as always).

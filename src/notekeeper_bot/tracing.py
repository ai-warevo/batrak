"""Per-step LLM telemetry in the bot's own `llm_traces` table (`docs/DATABASE.md` §2).

The table lives in the **same** PostgreSQL 17 database as the LangGraph
checkpoints, written through the bot's shared `psycopg_pool.AsyncConnectionPool`.
`TraceStore` never opens, closes or configures that pool: the entrypoint owns it
(task 018). Telemetry is best effort — a failed insert logs one warning and never
crashes a user-facing turn.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, cast

from psycopg_pool import AsyncConnectionPool

log = logging.getLogger(__name__)

TRACE_DDL = """
CREATE TABLE IF NOT EXISTS llm_traces (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    trace_id          TEXT NOT NULL,
    chat_id           BIGINT NOT NULL,
    step              INTEGER NOT NULL,
    prompt_tokens     INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    latency_ms        INTEGER NOT NULL,
    tool_calls        TEXT NOT NULL DEFAULT '',
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_llm_traces_trace_id ON llm_traces(trace_id);
"""

_INSERT_SQL = """
INSERT INTO llm_traces
    (trace_id, chat_id, step, prompt_tokens, completion_tokens, latency_ms, tool_calls)
VALUES (%s, %s, %s, %s, %s, %s, %s)
"""

_RECENT_SQL = "SELECT tool_calls FROM llm_traces ORDER BY id DESC LIMIT %s"

_AGGREGATE_SQL = """
SELECT count(*) AS calls,
       COALESCE(sum(prompt_tokens), 0) AS prompt_tokens,
       COALESCE(sum(completion_tokens), 0) AS completion_tokens,
       COALESCE(avg(latency_ms), 0) AS avg_latency_ms
FROM (SELECT id, prompt_tokens, completion_tokens, latency_ms
      FROM llm_traces ORDER BY id DESC LIMIT %s) recent
"""


@dataclass(frozen=True)
class TraceStats:
    """What `/stats` shows: token totals, average latency and tool usage."""

    calls: int
    prompt_tokens: int
    completion_tokens: int
    avg_latency_ms: float
    tool_call_counts: dict[str, int]


def new_trace_id() -> str:
    """One id per Telegram update, echoed by every step of that turn."""
    return uuid.uuid4().hex


class TraceStore:
    """Write and summarise `llm_traces` rows for one turn at a time."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def open(self) -> None:
        """Create the table and its index once; `IF NOT EXISTS` makes it idempotent."""
        async with self._pool.connection() as conn:
            # `prepare=False`: the documented pool sets `prepare_threshold=0` for
            # `AsyncPostgresSaver`, and a prepared statement cannot carry two commands.
            await conn.execute(TRACE_DDL, prepare=False)

    async def record(
        self,
        *,
        trace_id: str,
        chat_id: int,
        step: int,
        prompt_tokens: int,
        completion_tokens: int,
        latency_ms: int,
        tool_calls: Sequence[str],
    ) -> None:
        """Insert one step's telemetry; a database failure is logged, never raised."""
        try:
            async with self._pool.connection() as conn:
                await conn.execute(
                    _INSERT_SQL,
                    (
                        trace_id,
                        chat_id,
                        step,
                        prompt_tokens,
                        completion_tokens,
                        latency_ms,
                        ",".join(tool_calls),
                    ),
                )
        except Exception:  # telemetry is never worth failing a user's turn for
            log.warning("llm_traces write failed for trace %s", trace_id, exc_info=True)

    async def stats(self, *, limit_traces: int = 20) -> TraceStats:
        """Aggregate the last `limit_traces` steps; both queries share the `ORDER BY id` window."""
        limit = max(1, int(limit_traces))
        # The pool is built with `row_factory=dict_row` (task 018), which psycopg's
        # static types cannot see through the pool's generic cursor.
        async with self._pool.connection() as conn:
            cursor = await conn.execute(_AGGREGATE_SQL, (limit,))
            row = cast(dict[str, Any] | None, await cursor.fetchone())
            cursor = await conn.execute(_RECENT_SQL, (limit,))
            tools = cast(list[dict[str, Any]], await cursor.fetchall())
        counts: dict[str, int] = {}
        for item in tools:
            # `tool_calls` is a flat TEXT column: "search_vault,update_section".
            for name in str(item["tool_calls"]).split(","):
                if name:
                    counts[name] = counts.get(name, 0) + 1
        assert row is not None  # an aggregate always returns exactly one row
        return TraceStats(
            calls=int(row["calls"]),
            prompt_tokens=int(row["prompt_tokens"]),
            completion_tokens=int(row["completion_tokens"]),
            avg_latency_ms=float(row["avg_latency_ms"]),
            tool_call_counts=counts,
        )


def render_stats(stats: TraceStats) -> str:
    """Short plain text for the `/stats` reply: Telegram renders Markdown tables badly."""
    tools = ", ".join(f"{name} x{count}" for name, count in sorted(stats.tool_call_counts.items()))
    return (
        f"LLM steps: {stats.calls}\n"
        f"Prompt tokens: {stats.prompt_tokens}\n"
        f"Completion tokens: {stats.completion_tokens}\n"
        f"Avg latency: {stats.avg_latency_ms:.0f} ms\n"
        f"Tool calls: {tools or 'none'}"
    )

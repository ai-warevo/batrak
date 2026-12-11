"""Live fixtures for the opt-in model regression suite (task 020).

Nothing here is mocked: each test spawns a real `python -m notekeeper_mcp` subprocess
over Streamable HTTP against a throwaway vault, then runs the real bot graph with the
real `NotekeeperBridge`, a real `AsyncPostgresSaver` and the real `TraceStore`. A test
that only proved the mocks agree would not be a regression signal.

`NK_TEST_DB_DSN` must point at a **test** database: every MCP start reconciles (and
therefore purges) the shared note index, and every eval leaves checkpoints behind.

`NK_EVAL_MCP_URL` from the task guide is deliberately not read: a shared server serves
its own `VAULT_ROOT`, so the per-test seeded vault would never be what the tools see.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psycopg
import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from openai import AsyncOpenAI
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from notekeeper_bot.config import BotSettings
from notekeeper_bot.graph.workflow import build_graph
from notekeeper_bot.mcp_bridge import NotekeeperBridge
from notekeeper_bot.tracing import TraceStore

DB_DSN = os.getenv("NK_TEST_DB_DSN", "")
LLM_URL = os.getenv("NK_EVAL_LLM_URL", "http://127.0.0.1:6969/v1")
EMBED_URL = os.getenv("NK_EVAL_EMBED_URL", "http://127.0.0.1:6970/v1/embeddings")
LLM_MODEL = os.getenv("NK_EVAL_LLM_MODEL", "gemma-3-12b-it")

EXAMPLES_VAULT = Path(__file__).resolve().parents[2] / "examples" / "vault"
# The two seeds are the shipped fixture, byte for byte (task 022): `Demo.md` is the
# note every mutation eval edits, the daily note is the only carrier of `TOKEN`.
DEMO_REL = "Projects/Demo.md"
DAILY_REL = "Daily/2026/2026-12-11.md"
TOKEN = "ZEBRA-7421"
DEMO_TEXT = (EXAMPLES_VAULT / DEMO_REL).read_text(encoding="utf-8")
DAILY_TEXT = (EXAMPLES_VAULT / DAILY_REL).read_text(encoding="utf-8")
# 20 KB of filler is generated, not committed: it does not belong in a fixture.
LONG_REL = "Projects/Long.md"
LONG_TEXT = "# Long\n\n" + "x" * 20_000 + "\n"
# A long note whose only fact sits past the 12,000-character `read_note` cap, under its
# own heading: one `heading` argument away, invisible to a whole-note read.
LONG_SECTION_REL = "Projects/Registry.md"
LONG_SECTION_TEXT = (
    "# Registry\n\n"
    + "\n\n".join(f"Filler paragraph {index}: " + "lorem ipsum dolor " * 5 for index in range(150))
    + "\n\n## Verdict\n\nThe boat is called ORCHID-4711.\n"
)

# `dict_row` (the pool's documented configuration) is invisible to psycopg's generics;
# `Any` is the same escape hatch `__main__.py` needs for `AsyncPostgresSaver`.
Pool = AsyncConnectionPool[Any]


@dataclass(frozen=True)
class Server:
    """The spawned MCP server: where to reach it and which vault it serves."""

    url: str
    vault: Path


@dataclass
class Live:
    """One eval's live stack; `config` is what every turn and resume shares."""

    graph: Any
    model: AsyncOpenAI
    bridge: NotekeeperBridge
    tracer: TraceStore
    settings: BotSettings
    server: Server
    pool: Pool
    chat_id: int
    trace_id: str

    @property
    def config(self) -> dict[str, Any]:
        return {
            "recursion_limit": self.settings.recursion_limit,
            "configurable": {"thread_id": str(self.chat_id)},
        }


def reachable(url: str) -> bool:
    """Cheap TCP probe: `pytest.skip` must not need a valid API response to decide."""
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        with socket.create_connection((parts.hostname or "127.0.0.1", port), timeout=1.0):
            return True
    except OSError:
        return False


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _wait_for_port(port: int, log_path: Path, timeout: float = 60.0) -> None:
    """Block until uvicorn listens; no `pytest-timeout` dependency in this project."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as probe:
            probe.settimeout(0.5)
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.1)
    raise AssertionError(f"server never listened on {port}:\n{log_path.read_text()[-2000:]}")


@pytest.fixture()
def seed_vault(tmp_path: Path) -> Path:
    """The eval vault: a normal note, the only copy of `TOKEN`, and two long notes."""
    vault = tmp_path / "vault"
    seeds = (
        (DEMO_REL, DEMO_TEXT),
        (DAILY_REL, DAILY_TEXT),
        (LONG_REL, LONG_TEXT),
        (LONG_SECTION_REL, LONG_SECTION_TEXT),
    )
    for rel, text in seeds:
        path = vault / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return vault


@pytest.fixture()
def eval_server(seed_vault: Path, tmp_path: Path) -> Iterator[Server]:
    """Run the real MCP server over the seeded vault; skip, not fail, without a model stack."""
    for url, what in ((LLM_URL, "llama.cpp"), (EMBED_URL, "embeddings")):
        if not reachable(url):
            pytest.skip(f"{what} is not reachable at {url}")
    port = _free_port()
    env = {
        **os.environ,
        "VAULT_ROOT": str(seed_vault),
        "DB_DSN": DB_DSN,
        "MCP_HOST": "127.0.0.1",
        "MCP_PORT": str(port),
        "AI_EMBED_URL": EMBED_URL,
        # No remote is configured, so the publisher would only log "skipped" every cycle.
        "VAULT_GIT_SYNC_INTERVAL_SEC": "3600",
        # Pin the link format: the child inherits this repo's `.env`, and an unset var
        # would let a developer's local `true` silently change what the model sees.
        "VAULT_WIKILINKS": "false",
    }
    log_path = tmp_path / "mcp.log"
    # A pipe nobody drains would fill up and freeze the server; the file feeds the
    # startup-failure message too.
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "notekeeper_mcp"],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            _wait_for_port(port, log_path)
            yield Server(url=f"http://127.0.0.1:{port}/mcp", vault=seed_vault)
        finally:
            proc.terminate()
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=15)
            proc.kill()
            proc.wait()


async def open_pool(dsn: str = DB_DSN) -> Pool:
    """Open the saver pool exactly as `notekeeper_bot.__main__` does."""
    pool: Pool = AsyncConnectionPool(
        dsn,
        min_size=1,
        max_size=4,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=False,
    )
    await pool.open()
    return pool


async def _cleanup_rows(chat_id: int, trace_id: str) -> None:
    """Remove this eval's rows; teardown must work after the pool was closed by a restart test."""
    async with await psycopg.AsyncConnection.connect(DB_DSN, autocommit=True) as conn:
        for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
            await conn.execute(f"DELETE FROM {table} WHERE thread_id = %s", (str(chat_id),))
        await conn.execute("DELETE FROM llm_traces WHERE trace_id = %s", (trace_id,))


@pytest.fixture()
async def live(eval_server: Server) -> AsyncIterator[Live]:
    """The live agent stack for one eval: unique thread + trace ids, cleaned up afterwards."""
    pool = await open_pool()
    bridge = NotekeeperBridge(eval_server.url)
    tracer = TraceStore(pool)
    chat_id = int(uuid.uuid4().int % 10**12)
    trace_id = uuid.uuid4().hex
    try:
        saver = AsyncPostgresSaver(pool)
        await saver.setup()
        await tracer.open()
        await bridge.connect()
        settings = BotSettings(
            _env_file=None,  # never inherit a developer's `.env`
            tg_bot_token="1:eval",
            tg_allowed_user_ids=[1],
            ai_llm_url=LLM_URL,
            ai_llm_model=LLM_MODEL,
            mcp_url=eval_server.url,
            db_dsn=DB_DSN,
        )  # type: ignore[call-arg]  # pydantic-settings fills the two required fields
        model = AsyncOpenAI(base_url=LLM_URL, api_key="local", timeout=900.0)
        yield Live(
            graph=build_graph(model, bridge, tracer, settings, saver),
            model=model,
            bridge=bridge,
            tracer=tracer,
            settings=settings,
            server=eval_server,
            pool=pool,
            chat_id=chat_id,
            trace_id=trace_id,
        )
    finally:
        await bridge.close()
        if not pool.closed:  # the restart eval closes it itself
            await pool.close()
        await _cleanup_rows(chat_id, trace_id)

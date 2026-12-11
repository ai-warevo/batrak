"""End-to-end proof of Phase 3: a real server subprocess over Streamable HTTP.

In-process tests (012/013) call the tools directly, so they cannot see the HTTP
layer where `X-Client` attribution, the flat schema the client receives and the
`isError` flag actually live. This file starts `python -m notekeeper_mcp` for
real: Streamable HTTP needs genuine SSE streaming, which an ASGI test transport
is not a substitute for.

DB-gated like `test_006_schema.py`: without `NK_TEST_DB_DSN` every case is skipped.
"""

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import asyncpg
import httpx2
import pytest
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, TextContent

from mcp import ClientSession

DSN = os.getenv("NK_TEST_DB_DSN", "")
pytestmark = pytest.mark.skipif(
    not DSN, reason="NK_TEST_DB_DSN is not set (start `docker compose up -d postgres`)"
)

DEMO = "# Demo\n\n## Status\n\nIn progress.\n"
# Any fixed 768-dim vector works: these tests assert wiring, never ranking.
FIXED_VECTOR = [0.01] * 768


class _StubEmbeddings(BaseHTTPRequestHandler):
    """Answer every `/v1/embeddings` with fixed vectors, so no live model is needed.

    The embedding call is made by the server *subprocess*, so the
    `httpx.MockTransport` used by 007/009 cannot reach it; a real socket is the
    only way to keep the startup reconcile and `search_vault` offline.
    """

    def do_POST(self) -> None:
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        body = {
            "data": [
                {"embedding": FIXED_VECTOR, "index": index}
                for index in range(len(payload["input"]))
            ]
        }
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - base class signature
        pass  # an access log per embedding request would drown the real server log


@dataclass(frozen=True)
class Server:
    """A running MCP server: where to reach it and what it serves."""

    port: int
    vault: Path


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _wait_for_port(port: int, log_path: Path, timeout: float = 60.0) -> None:
    """Block until uvicorn listens; this file has no `pytest-timeout` dependency.

    `uvicorn` runs the lifespan (migrations, pool, reconcile) before it binds, so a
    successful connect means the six tools are already registered.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as probe:
            probe.settimeout(0.5)
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.1)
    raise AssertionError(f"server never listened on {port}:\n{log_path.read_text()[-2000:]}")


@pytest.fixture()
def server(tmp_path: Path) -> Iterator[Server]:
    vault = tmp_path / "vault"
    (vault / "Projects").mkdir(parents=True)
    (vault / "Projects" / "Demo.md").write_text(DEMO, encoding="utf-8")

    stub = ThreadingHTTPServer(("127.0.0.1", 0), _StubEmbeddings)
    threading.Thread(target=stub.serve_forever, daemon=True).start()

    port = _free_port()
    env = {
        **os.environ,
        "VAULT_ROOT": str(vault),
        "DB_DSN": DSN,
        "MCP_HOST": "127.0.0.1",
        "MCP_PORT": str(port),
        "AI_EMBED_URL": f"http://127.0.0.1:{stub.server_address[1]}/v1/embeddings",
        # No remote is configured, so disable the publisher rather than race a `pull`.
        "VAULT_GIT_SYNC_INTERVAL_SEC": "3600",
    }
    log_path = tmp_path / "server.log"
    # A pipe nobody drains would fill up and freeze the server; the file also gives
    # `_wait_for_port` something useful to print when startup fails.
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
            yield Server(port=port, vault=vault)
        finally:
            proc.terminate()
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=15)
            proc.kill()
            proc.wait()
            stub.shutdown()
            stub.server_close()


@asynccontextmanager
async def _session(
    server: Server, client: str | None = "notekeeper"
) -> AsyncIterator[ClientSession]:
    """One MCP session over the wire; `client` becomes the `X-Client` header."""
    headers = {} if client is None else {"X-Client": client}
    async with httpx2.AsyncClient(headers=headers, timeout=30.0) as http_client:
        transport = streamable_http_client(
            f"http://127.0.0.1:{server.port}/mcp", http_client=http_client
        )
        async with transport as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            yield session


async def _tool_names(server: Server) -> list[str]:
    async with _session(server) as session:
        return [tool.name for tool in (await session.list_tools()).tools]


async def _calls(
    server: Server,
    calls: list[tuple[str, dict[str, Any]]],
    client: str | None = "notekeeper",
) -> list[CallToolResult]:
    """Run `calls` in caller order inside one session, so they share one caller identity."""
    async with _session(server, client) as session:
        return [
            # `read_timeout_seconds` bounds a hung call: the built-in replacement for
            # the `pytest-timeout` marker this project deliberately does not depend on.
            await session.call_tool(tool, arguments, read_timeout_seconds=30)
            for tool, arguments in calls
        ]


async def _call(
    server: Server, tool: str, arguments: dict[str, Any], client: str | None = "notekeeper"
) -> CallToolResult:
    return (await _calls(server, [(tool, arguments)], client))[0]


def _text(result: CallToolResult) -> str:
    return "\n".join(block.text for block in result.content if isinstance(block, TextContent))


def _subjects(vault: Path) -> list[str]:
    """Commit subjects, newest first."""
    done = subprocess.run(
        ["git", "-C", str(vault), "log", "--format=%s"],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.splitlines()


async def _index_counts(conn: asyncpg.Connection, note: str) -> tuple[int, int]:
    """(indexed_files rows, note_chunks rows) for one vault-relative path."""
    return (
        int(await conn.fetchval("SELECT count(*) FROM indexed_files WHERE file_path = $1", note)),
        int(await conn.fetchval("SELECT count(*) FROM note_chunks WHERE file_path = $1", note)),
    )


async def _wait_for_index(
    conn: asyncpg.Connection, note: str, *, present: bool, timeout_sec: float = 10.0
) -> None:
    """Poll through the watcher's debounce and the embedding call, then fail loudly."""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if (await _index_counts(conn, note))[0] == int(present):
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"{note}: index state {await _index_counts(conn, note)}, unknown present")


@pytest.fixture()
async def conn() -> AsyncIterator[asyncpg.Connection]:
    """Direct read access to the note index: the E2E assertion of §NFR is Postgres state."""
    connection = await asyncpg.connect(DSN)
    try:
        yield connection
    finally:
        await connection.close()


async def test_initialize_and_list_six_tools(server: Server) -> None:
    assert set(await _tool_names(server)) == {
        "search_vault",
        "read_note",
        "create_note",
        "append_to_note",
        "update_section",
        "delete_note",
    }


async def test_read_note_over_http_returns_vault_note_frame(server: Server) -> None:
    result = await _call(server, "read_note", {"path": "Projects/Demo.md"})
    assert not result.is_error
    text = _text(result)
    assert text.startswith('<vault_note path="Projects/Demo.md">')
    assert text.endswith("</vault_note>")
    assert "In progress." in text


async def test_create_note_over_http_writes_file_and_commits(server: Server) -> None:
    result = await _call(
        server, "create_note", {"path": "Daily/E2E.md", "content": "# E2E\n\nhi\n"}
    )
    assert not result.is_error
    assert (server.vault / "Daily" / "E2E.md").is_file()
    assert _subjects(server.vault)[0] == "mcp(notekeeper): create Daily/E2E.md"


async def test_append_then_update_then_delete_round_trip(
    server: Server, conn: asyncpg.Connection
) -> None:
    (created,) = await _calls(
        server,
        [("create_note", {"path": "Roundtrip.md", "content": "# Tasks\n\n- one\n"})],
    )
    assert not created.is_error
    await _wait_for_index(conn, "Roundtrip.md", present=True)

    appended, updated = await _calls(
        server,
        [
            ("append_to_note", {"path": "Roundtrip.md", "content": "- two\n"}),
            (
                "update_section",
                {"path": "Roundtrip.md", "heading": "# Tasks", "new_content": "- UNO\n"},
            ),
        ],
    )
    assert not appended.is_error
    assert not updated.is_error
    # Both writes landed in order: the append was visible, then the update replaced it.
    note = await asyncio.to_thread((server.vault / "Roundtrip.md").read_text, encoding="utf-8")
    assert "- UNO" in note
    assert "- one" not in note

    (deleted,) = await _calls(server, [("delete_note", {"path": "Roundtrip.md"})])
    assert not deleted.is_error
    assert not (server.vault / "Roundtrip.md").exists()
    assert (server.vault / ".trash" / "Roundtrip.md").is_file()
    await _wait_for_index(conn, "Roundtrip.md", present=False)
    assert (await _index_counts(conn, "Roundtrip.md"))[1] == 0


async def test_postgres_state_after_mutation(server: Server, conn: asyncpg.Connection) -> None:
    await _call(server, "create_note", {"path": "Pg/Indexed.md", "content": "# Indexed\n\ntext\n"})
    await _wait_for_index(conn, "Pg/Indexed.md", present=True)
    assert (await _index_counts(conn, "Pg/Indexed.md"))[1] >= 1

    await _call(server, "delete_note", {"path": "Pg/Indexed.md"})

    assert await _index_counts(conn, "Pg/Indexed.md") == (0, 0)


async def test_git_commit_history_matches_caller_identity(server: Server) -> None:
    await _call(server, "create_note", {"path": "FromSmlq.md", "content": "# a\n"}, "smlq_sfw")
    await _call(server, "create_note", {"path": "FromBot.md", "content": "# b\n"}, "notekeeper")

    subjects = _subjects(server.vault)
    assert "mcp(smlq_sfw): create FromSmlq.md" in subjects
    assert "mcp(notekeeper): create FromBot.md" in subjects


async def test_unknown_client_defaults_to_unknown(server: Server) -> None:
    await _call(server, "create_note", {"path": "Anonymous.md", "content": "# c\n"}, None)

    assert _subjects(server.vault)[0] == "mcp(unknown): create Anonymous.md"


async def test_error_result_is_flagged(server: Server) -> None:
    result = await _call(server, "read_note", {"path": "Missing.md"})

    assert result.is_error is True
    assert "[note_not_found]" in _text(result)


async def test_path_escape_rejected_over_http(server: Server) -> None:
    result = await _call(server, "read_note", {"path": "../../etc/passwd.md"})

    assert result.is_error is True
    assert "[path_escape]" in _text(result)


async def test_tool_output_under_16kb(server: Server) -> None:
    results = await _calls(
        server,
        [
            ("search_vault", {"query": "status"}),
            ("read_note", {"path": "Projects/Demo.md"}),
            ("create_note", {"path": "Sized.md", "content": "# Sized\n\n" + "x" * 20000 + "\n"}),
            # The cap is on the rendered frame, so the oversized note has to be read back.
            ("read_note", {"path": "Sized.md"}),
            ("delete_note", {"path": "Sized.md"}),
        ],
    )

    assert [result.is_error for result in results] == [False] * len(results)
    # NFR-01: 16 KB, i.e. the `<vault_note>` frame plus the 12,000-char body cap.
    assert all(len(_text(result)) <= 16000 for result in results)
    assert "[TRUNCATED]" in _text(results[3])

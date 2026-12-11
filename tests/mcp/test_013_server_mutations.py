"""Task 013: the four mutation tools against a real vault, real git and a recording pool.

Every test drives the tools in-process through `mcp.Client(server)`, so the real flat
schemas, the real path jail and the real `VaultMutator` (per-file lock, atomic write,
`.trash`, attributed commit) are exercised. Postgres, the embedder and the watcher are
the only stubs - task 014 repeats the HTTP/DB end of this over a live server.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult, TextContent

from mcp import Client
from notekeeper_mcp.formatting import client_id
from notekeeper_mcp.indexer.watcher import VaultIndexer
from notekeeper_mcp.server import AppContext, create_server, parse_tags_csv
from notekeeper_mcp.storage.embedder import EmbeddingClient
from notekeeper_mcp.vault.git_sync import GitSync
from notekeeper_mcp.vault.mutator import TRASH_DIR, VaultMutator

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

NOTE = "# Tasks\n- one\n\n# Later\n- two\n"
AMBIGUOUS = "# Tasks\n- one\n\n# Tasks\n- two\n"
FLFM = "---\ntags: [x]\n---\n\n# Tasks\n- one\n\n# Later\n- two\n"


class _FakeConn:
    def __init__(self, deleted: list[str]) -> None:
        self._deleted = deleted

    async def execute(self, _sql: str, file_path: str) -> None:
        self._deleted.append(file_path)


class _FakePool:
    """Stands in for the `asyncpg` pool so `delete_file`'s SQL is reachable but inert."""

    def __init__(self) -> None:
        self.deleted: list[str] = []

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[_FakeConn]:
        yield _FakeConn(self.deleted)


@dataclass
class _Harness:
    root: Path
    server: MCPServer[AppContext]
    pool: _FakePool


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout


def _subject(root: Path) -> str:
    return _git(root, "log", "-1", "--format=%s").strip()


async def _build(tmp_path: Path) -> _Harness:
    root = tmp_path / "vault"
    root.mkdir()
    (root / "Note.md").write_text(NOTE, encoding="utf-8")
    git = GitSync(root)
    await git.ensure_repository()
    # A baseline commit, so `trash_note` has a tracked file to stage the removal of.
    await git.commit_paths(["Note.md"], "test: seed vault")
    pool = _FakePool()
    app = AppContext(
        root=root,
        pool=pool,
        embedder=cast(EmbeddingClient, None),
        indexer=cast(VaultIndexer, None),
        git=git,
        mutator=VaultMutator(root, git),
    )

    @asynccontextmanager
    async def lifespan(_: MCPServer[AppContext]) -> AsyncIterator[AppContext]:
        yield app

    return _Harness(root=root, server=create_server(lifespan), pool=pool)


@pytest.fixture
async def harness(tmp_path: Path) -> _Harness:
    return await _build(tmp_path)


@pytest.fixture
def git_argv(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Record every git argv the vault runs, so a network call in a handler is visible."""
    seen: list[tuple[str, ...]] = []
    original = GitSync._run

    async def recording(
        self: GitSync, *args: str, timeout_sec: float = 30.0
    ) -> tuple[int, str, str]:
        seen.append(args)
        return await original(self, *args, timeout_sec=timeout_sec)

    monkeypatch.setattr(GitSync, "_run", recording)
    return seen


@asynccontextmanager
async def _client(harness: _Harness) -> AsyncIterator[Client]:
    async with Client(harness.server) as client:
        yield client


def _text(result: CallToolResult) -> str:
    return "\n".join(block.text for block in result.content if isinstance(block, TextContent))


async def test_create_note_writes_file_and_commits(harness: _Harness) -> None:
    async with _client(harness) as client:
        result = await client.call_tool("create_note", {"path": "Daily/x.md", "content": "- task"})

    assert not result.is_error
    assert _text(result) == "Created Daily/x.md"
    assert (harness.root / "Daily" / "x.md").is_file()
    # An in-process client carries no HTTP request, so attribution is the documented
    # `unknown` fallback; task 014 asserts the real `X-Client` header over HTTP.
    assert _subject(harness.root) == "mcp(unknown): create Daily/x.md"


async def test_create_note_parses_tags_csv(harness: _Harness) -> None:
    async with _client(harness) as client:
        result = await client.call_tool(
            "create_note",
            {"path": "Ideas.md", "content": "- idea", "tags_csv": "idea, python ,,mcp"},
        )

    assert not result.is_error
    text = (harness.root / "Ideas.md").read_text(encoding="utf-8")
    assert text.startswith("---\ncreated: ")
    assert "tags: [idea, python, mcp]\n" in text
    assert text.endswith("---\n\n- idea")


async def test_create_note_rejects_existing_file(harness: _Harness) -> None:
    before = (harness.root / "Note.md").read_bytes()
    async with _client(harness) as client:
        result = await client.call_tool("create_note", {"path": "Note.md", "content": "# replaced"})

    assert result.is_error
    assert "[note_exists]" in _text(result)
    assert (harness.root / "Note.md").read_bytes() == before


async def test_create_note_rejects_empty_content(harness: _Harness) -> None:
    async with _client(harness) as client:
        result = await client.call_tool(
            "create_note", {"path": "Daily/empty.md", "content": "  \n\t"}
        )

    assert result.is_error
    assert "[empty_content]" in _text(result)
    assert not (harness.root / "Daily" / "empty.md").exists()


async def test_create_note_rejects_non_md_path(harness: _Harness) -> None:
    async with _client(harness) as client:
        result = await client.call_tool("create_note", {"path": "notes.txt", "content": "x"})

    assert result.is_error
    assert "[path_escape]" in _text(result)
    assert not (harness.root / "notes.txt").exists()


async def test_append_to_note_under_heading_keeps_next_section_intact(harness: _Harness) -> None:
    async with _client(harness) as client:
        result = await client.call_tool(
            "append_to_note", {"path": "Note.md", "content": "- one-b", "heading": "# Tasks"}
        )

    assert not result.is_error
    text = (harness.root / "Note.md").read_text(encoding="utf-8")
    # The patcher drops the blank separator before the next heading (task 005).
    assert text == "# Tasks\n- one\n\n- one-b\n# Later\n- two\n"


async def test_append_to_note_empty_heading_appends_at_eof(harness: _Harness) -> None:
    async with _client(harness) as client:
        result = await client.call_tool("append_to_note", {"path": "Note.md", "content": "- three"})

    assert not result.is_error
    text = (harness.root / "Note.md").read_text(encoding="utf-8")
    assert text.endswith("- two\n\n- three\n")


async def test_append_to_note_missing_heading_raises(harness: _Harness) -> None:
    before = (harness.root / "Note.md").read_bytes()
    async with _client(harness) as client:
        result = await client.call_tool(
            "append_to_note", {"path": "Note.md", "content": "- x", "heading": "# Absent"}
        )

    assert result.is_error
    assert "[heading_not_found]" in _text(result)
    assert (harness.root / "Note.md").read_bytes() == before


async def test_update_section_replaces_only_target_body(harness: _Harness) -> None:
    async with _client(harness) as client:
        result = await client.call_tool(
            "update_section", {"path": "Note.md", "heading": "# Tasks", "new_content": "- UNO"}
        )

    assert not result.is_error
    text = (harness.root / "Note.md").read_text(encoding="utf-8")
    assert text.startswith("# Tasks\n- UNO\n")
    assert "# Later\n- two" in text
    assert "- one" not in text


async def test_update_section_ambiguous_heading_errors_without_writing(harness: _Harness) -> None:
    (harness.root / "Dup.md").write_text(AMBIGUOUS, encoding="utf-8")
    before = (harness.root / "Dup.md").read_bytes()
    async with _client(harness) as client:
        result = await client.call_tool(
            "update_section", {"path": "Dup.md", "heading": "Tasks", "new_content": "- x"}
        )

    assert result.is_error
    assert "[ambiguous_heading]" in _text(result)
    assert (harness.root / "Dup.md").read_bytes() == before


async def test_update_section_preserves_frontmatter_and_siblings(harness: _Harness) -> None:
    (harness.root / "Kept.md").write_text(FLFM, encoding="utf-8")
    async with _client(harness) as client:
        result = await client.call_tool(
            "update_section", {"path": "Kept.md", "heading": "Tasks", "new_content": "- UNO"}
        )

    assert not result.is_error
    text = (harness.root / "Kept.md").read_text(encoding="utf-8")
    assert text.startswith("---\ntags: [x]\n---\n\n")
    assert "# Tasks\n- UNO" in text
    assert "# Later\n- two" in text


async def test_delete_note_moves_to_trash_and_purges_db(harness: _Harness) -> None:
    before = (harness.root / "Note.md").read_bytes()
    async with _client(harness) as client:
        result = await client.call_tool("delete_note", {"path": "Note.md"})

    assert not result.is_error
    assert f"Moved Note.md to {TRASH_DIR}/Note.md" in _text(result)
    assert not (harness.root / "Note.md").exists()
    assert (harness.root / TRASH_DIR / "Note.md").read_bytes() == before
    assert harness.pool.deleted == ["Note.md"]
    assert _subject(harness.root) == "mcp(unknown): delete Note.md"


async def test_delete_note_never_hard_deletes(harness: _Harness) -> None:
    before = (harness.root / "Note.md").read_bytes()
    async with _client(harness) as client:
        await client.call_tool("delete_note", {"path": "Note.md"})

    survivors = [path for path in harness.root.rglob("*.md") if path.read_bytes() == before]
    assert survivors, "the trashed bytes must still exist somewhere under the vault"


async def test_delete_note_missing_file_raises(harness: _Harness) -> None:
    async with _client(harness) as client:
        result = await client.call_tool("delete_note", {"path": "Missing.md"})

    assert result.is_error
    assert "[note_not_found]" in _text(result)
    assert harness.pool.deleted == []


async def test_delete_note_purges_the_canonical_key(harness: _Harness) -> None:
    (harness.root / "Daily").mkdir()
    (harness.root / "Daily" / "x.md").write_text("# X\n", encoding="utf-8")
    async with _client(harness) as client:
        result = await client.call_tool("delete_note", {"path": "./Daily//x.md"})

    assert not result.is_error
    # The index is keyed by the canonical vault-relative path, never the caller's spelling.
    assert harness.pool.deleted == ["Daily/x.md"]


def test_client_header_parsing() -> None:
    request = SimpleNamespace(headers={"x-client": "smlq_sfw"})
    ctx = cast(Context[Any, Any], SimpleNamespace(request_context=SimpleNamespace(request=request)))

    assert client_id(ctx) == "smlq_sfw"


async def test_concurrent_update_and_append_same_note_are_serialized(harness: _Harness) -> None:
    async with _client(harness) as client:
        results = await asyncio.gather(
            client.call_tool(
                "update_section",
                {"path": "Note.md", "heading": "# Tasks", "new_content": "- UNO"},
            ),
            client.call_tool(
                "append_to_note",
                {"path": "Note.md", "content": "- three", "heading": "# Later"},
            ),
            return_exceptions=True,
        )

    assert all(isinstance(result, CallToolResult) and not result.is_error for result in results)
    text = (harness.root / "Note.md").read_text(encoding="utf-8")
    assert "- UNO" in text
    assert "- three" in text
    assert text.count("# Tasks") == 1
    assert text.endswith("\n")


async def test_no_network_git_during_tool_call(
    harness: _Harness, git_argv: list[tuple[str, ...]]
) -> None:
    async with _client(harness) as client:
        await client.call_tool("create_note", {"path": "A.md", "content": "# H\nx"})
        await client.call_tool("append_to_note", {"path": "A.md", "content": "y", "heading": "# H"})
        await client.call_tool(
            "update_section", {"path": "A.md", "heading": "# H", "new_content": "c"}
        )
        await client.call_tool("delete_note", {"path": "A.md"})

    verbs = [argv[0] for argv in git_argv if argv]
    assert "commit" in verbs
    assert not {"push", "pull", "fetch"}.intersection(verbs)


async def test_all_six_contract_tools_have_flat_schemas(harness: _Harness) -> None:
    async with _client(harness) as client:
        tools = (await client.list_tools()).tools

    assert {tool.name for tool in tools} == {
        "search_vault",
        "read_note",
        "create_note",
        "append_to_note",
        "update_section",
        "delete_note",
    }
    # `update_section`'s heading has no default on purpose: an omitted heading must be
    # a schema error, never a fall back to rewriting the whole file (contract §5).
    required = {tool.name: set(tool.input_schema.get("required", [])) for tool in tools}
    assert required["update_section"] == {"path", "heading", "new_content"}
    assert required["create_note"] == {"path", "content"}
    assert required["delete_note"] == {"path"}
    for tool in tools:
        assert re.fullmatch(r"[a-z0-9_]{1,45}", tool.name), tool.name
        for name, prop in tool.input_schema["properties"].items():
            # llama.cpp cannot compile `anyOf`/`$ref`/arrays: `AGENTS.md` §2 flat schemas.
            assert prop["type"] in {"string", "integer", "boolean"}, (tool.name, name)


def test_parse_tags_csv_dedupes_case_insensitively_and_drops_long_tags() -> None:
    assert parse_tags_csv("idea, IDEa, #mcp, ,  ," + "x" * 65) == ["idea", "mcp"]
    assert parse_tags_csv("") == []

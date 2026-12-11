"""Contract for the sanitized `examples/vault/` fixture (task 022).

Offline and part of the default gate: this is the proof that the vault's link format
(relative Markdown links, wikilinks off) round-trips through the real parser, the real
jail and the indexer's rules without Obsidian.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from notekeeper_core.markdown_ast import chunk_markdown
from notekeeper_core.models import PathEscapeError
from notekeeper_core.path_jail import resolve_vault_path

VAULT = Path(__file__).resolve().parents[2] / "examples" / "vault"
NOTES = sorted(VAULT.rglob("*.md"))


def _links(path: Path, *, wikilinks: bool) -> list[str]:
    rel = path.relative_to(VAULT).as_posix()
    text = path.read_text(encoding="utf-8")
    return [
        link
        for chunk in chunk_markdown(rel, text, wikilinks=wikilinks)
        for link in chunk.outgoing_links
    ]


def test_fixture_has_no_wikilinks() -> None:
    assert NOTES
    assert all("[[" not in path.read_text(encoding="utf-8") for path in NOTES)


def test_every_outgoing_link_resolves_to_an_existing_note() -> None:
    for path in NOTES:
        for link in _links(path, wikilinks=False):
            assert link.endswith(".md"), (path.name, link)
            assert (VAULT / link).is_file(), (path.name, link)


def test_flag_is_irrelevant_to_the_fixture() -> None:
    for path in NOTES:
        assert _links(path, wikilinks=True) == _links(path, wikilinks=False), path.name


def test_link_graph_is_not_empty() -> None:
    assert _links(VAULT / "Projects/README.md", wikilinks=False)
    assert _links(VAULT / "Areas/README.md", wikilinks=False)


def test_every_file_chunks_with_breadcrumbs() -> None:
    for path in NOTES:
        rel = path.relative_to(VAULT).as_posix()
        chunks = chunk_markdown(rel, path.read_text(encoding="utf-8"))
        assert chunks, rel
        assert all(chunk.heading_path and chunk.tags for chunk in chunks), rel


def test_obsidian_settings_disable_wikilinks() -> None:
    app = json.loads((VAULT / ".obsidian" / "app.json").read_text(encoding="utf-8"))
    assert app["useMarkdownLinks"] is True
    assert app["newLinkFormat"] == "relative"


def test_fixture_wires_the_jail_and_the_indexer() -> None:
    assert resolve_vault_path(VAULT, "Daily/2026/2026-12-11.md").is_file()
    with pytest.raises(PathEscapeError):
        resolve_vault_path(VAULT, ".obsidian/app.json")
    with pytest.raises(PathEscapeError):
        resolve_vault_path(VAULT, ".trash/x.md")


def test_seed_token_appears_exactly_once() -> None:
    # The groundedness eval asks for this token: exactly one note may carry it.
    carriers = [
        path
        for path in VAULT.rglob("*")
        if path.is_file() and "ZEBRA-7421" in path.read_text(encoding="utf-8", errors="replace")
    ]
    assert carriers == [VAULT / "Daily/2026/2026-12-11.md"]

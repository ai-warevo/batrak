"""Flat-schema contract for the six vault tools (`AGENTS.md` §2, task 014).

The C++ client (`smlq_sfw`) turns every `inputSchema` into a `llama.cpp` grammar.
`anyOf`, arrays and nested objects break that conversion at runtime, far from the
tool that caused it, so the schema is checked here as a specification — and the
walk is recursive, because `anyOf` can hide inside `items`.
"""

import asyncio
import re
from collections.abc import Iterator
from typing import Any, cast

import pytest
from mcp.types import Tool

from notekeeper_mcp.server import mcp

FLAT_TYPES = {"string", "integer", "number", "boolean"}
COMPOSITION_KEYS = ("anyOf", "oneOf", "allOf", "$ref", "$defs", "definitions")
NAME_RE = re.compile(r"^[a-z0-9_]{1,45}$")
CLIENT_PREFIX = "mcp__notekeeper__"

EXPECTED_TOOLS = {
    "search_vault",
    "read_note",
    "create_note",
    "append_to_note",
    "update_section",
    "delete_note",
}

# `docs/MCP_CONTRACT.md` §1-§6: the required list *and* the flat type of every
# parameter in one table, so a new `list[str]` cannot slip in unnoticed.
EXPECTED_PARAMS: dict[str, dict[str, str]] = {
    "search_vault": {"query": "string", "tag": "string", "folder": "string", "limit": "integer"},
    "read_note": {"path": "string", "heading": "string"},
    "create_note": {"path": "string", "content": "string", "tags_csv": "string"},
    "append_to_note": {"path": "string", "content": "string", "heading": "string"},
    "update_section": {"path": "string", "heading": "string", "new_content": "string"},
    "delete_note": {"path": "string"},
}

EXPECTED_REQUIRED: dict[str, list[str]] = {
    "search_vault": ["query"],
    "read_note": ["path"],
    "create_note": ["path", "content"],
    "append_to_note": ["path", "content"],
    "update_section": ["path", "heading", "new_content"],
    "delete_note": ["path"],
}


@pytest.fixture(scope="module")
def tools() -> list[Tool]:
    # mcp 2.x returns `MCPTool` models with the snake_case `input_schema` attribute.
    return asyncio.run(mcp.list_tools())


def _walk(node: Any) -> Iterator[dict[str, Any]]:
    """Yield every dict in the schema tree, including those nested in lists."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def _properties(tool: Tool) -> dict[str, Any]:
    return cast(dict[str, Any], tool.input_schema["properties"])


def _required(tool: Tool) -> list[str]:
    return cast(list[str], tool.input_schema["required"])


def test_all_six_tools_registered(tools: list[Tool]) -> None:
    assert {tool.name for tool in tools} == EXPECTED_TOOLS


def test_tool_names_match_contract_regex(tools: list[Tool]) -> None:
    for tool in tools:
        assert NAME_RE.match(tool.name), tool.name


def test_prefixed_name_fits_64_chars(tools: list[Tool]) -> None:
    for tool in tools:
        assert len(f"{CLIENT_PREFIX}{tool.name}") <= 64


def test_every_tool_has_nonempty_description(tools: list[Tool]) -> None:
    for tool in tools:
        assert tool.description, f"{tool.name} has no description"
        assert len(tool.description) >= 20, f"{tool.name}: {tool.description!r}"


def test_schema_root_is_object(tools: list[Tool]) -> None:
    for tool in tools:
        assert tool.input_schema["type"] == "object", tool.name


def test_no_composition_keywords_anywhere(tools: list[Tool]) -> None:
    for tool in tools:
        for node in _walk(tool.input_schema):
            found = [key for key in COMPOSITION_KEYS if key in node]
            assert not found, f"{tool.name}: {found} in {node}"


def test_no_array_or_nested_object_properties(tools: list[Tool]) -> None:
    for tool in tools:
        for name, prop in _properties(tool).items():
            assert prop["type"] in FLAT_TYPES, f"{tool.name}.{name}: {prop['type']}"
            assert "items" not in prop, f"{tool.name}.{name} is an array"
            assert "properties" not in prop, f"{tool.name}.{name} is a nested object"


def test_no_null_type(tools: list[Tool]) -> None:
    for tool in tools:
        for node in _walk(tool.input_schema):
            declared = node.get("type")
            assert declared != "null", f"{tool.name}: bare null type"
            if isinstance(declared, list):  # `X | None` renders as ["string", "null"]
                assert "null" not in declared, f"{tool.name}: {declared}"


def test_optional_parameters_have_defaults(tools: list[Tool]) -> None:
    for tool in tools:
        required = set(_required(tool))
        for name, prop in _properties(tool).items():
            if name not in required:
                assert "default" in prop, f"{tool.name}.{name} has no default"


def test_required_parameters_match_contract(tools: list[Tool]) -> None:
    for tool in tools:
        assert _required(tool) == EXPECTED_REQUIRED[tool.name], tool.name


def test_parameters_are_stringly_typed_primitives(tools: list[Tool]) -> None:
    for tool in tools:
        actual = {name: prop["type"] for name, prop in _properties(tool).items()}
        assert actual == EXPECTED_PARAMS[tool.name], tool.name


def test_enum_only_if_present_is_flat(tools: list[Tool]) -> None:
    for tool in tools:
        for name, prop in _properties(tool).items():
            if "enum" in prop:
                assert all(isinstance(value, str) for value in prop["enum"]), f"{tool.name}.{name}"

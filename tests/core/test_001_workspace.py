"""Workspace harness tests (task 001): prove the uv workspace and tooling are wired."""

import asyncio
import sys

import pytest

import notekeeper_bot
import notekeeper_core
import notekeeper_mcp


def test_packages_are_importable_from_workspace() -> None:
    for module in (notekeeper_core, notekeeper_mcp, notekeeper_bot):
        assert module.__file__ is not None
        assert "/src/" in module.__file__, f"{module.__name__} is not an editable install"


def test_python_version_supports_312() -> None:
    assert sys.version_info >= (3, 12)


async def test_pytest_asyncio_auto_mode() -> None:
    await asyncio.sleep(0)
    assert True


def test_eval_marker_is_registered(pytestconfig: pytest.Config) -> None:
    markers = pytestconfig.getini("markers")
    assert any(marker.split(":")[0].strip() == "eval" for marker in markers)

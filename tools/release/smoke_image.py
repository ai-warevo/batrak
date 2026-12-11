"""Release smoke for the two images, run *inside* the image before the tag is pushed.

    docker run --rm -v "$PWD/tools/release/smoke_image.py:/smoke_image.py:ro" \
        --entrypoint python ghcr.io/ai-warevo/notekeeper-<mcp|bot>:<version> /smoke_image.py <mcp|bot>

No network, no database, no Telegram token: each check is something a broken image
gets wrong at startup and a running deployment then discovers the hard way.

  mcp: runs as uid 10001, `git` and `ssh` are present (the vault remote is SSH), the
       migration the server applies at startup is in the image, and the six contract
       tools register.
  bot: runs as uid 10001, and the real `HealthRunner` answers `/health` and `/metrics`
       on ONE port, the way compose healthchecks and Prometheus scrape it.

Stdout lines are the report; a failed check exits 1 before anything is pushed.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import sys
from pathlib import Path

UID = 10001
TOOL_NAMES = [
    "append_to_note",
    "create_note",
    "delete_note",
    "read_note",
    "search_vault",
    "update_section",
]


def _require(ok: bool, what: str) -> None:
    print(f"{'ok' if ok else 'FAIL'}: {what}")
    if not ok:
        sys.exit(1)


async def _smoke_bot() -> None:
    from aiohttp import ClientSession
    from prometheus_client import CONTENT_TYPE_LATEST

    from notekeeper_bot.__main__ import BOT_HTTP_PORT, HealthRunner

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("0.0.0.0", BOT_HTTP_PORT))  # the deployment port is free in here
    runner = HealthRunner(port=BOT_HTTP_PORT)
    await runner.start()
    try:
        async with ClientSession() as session:
            async with session.get(f"http://127.0.0.1:{BOT_HTTP_PORT}/health") as response:
                _require(response.status == 200, "GET /health -> 200")
                _require(
                    await response.json() == {"status": "ok", "service": "notekeeper_bot"},
                    "/health body names the service",
                )
            async with session.get(f"http://127.0.0.1:{BOT_HTTP_PORT}/metrics") as response:
                _require(response.status == 200, "GET /metrics -> 200 on the same port")
                _require(
                    response.headers["Content-Type"] == CONTENT_TYPE_LATEST,
                    "/metrics content type is the Prometheus exposition format",
                )
                body = await response.text()
    finally:
        await runner.stop()
    _require("notekeeper_bot_updates_total" in body, "the bot's own counters are exposed")


def _smoke_mcp() -> None:
    import notekeeper_mcp.server as server

    _require(shutil.which("git") is not None, "git is installed (vault sync)")
    _require(shutil.which("ssh") is not None, "openssh-client is installed (SSH vault remote)")
    migrations = Path(server.MIGRATIONS_SQL)
    _require(migrations.is_file(), f"{migrations} is in the image")
    names = sorted(tool.name for tool in asyncio.run(server.mcp.list_tools()))
    _require(names == TOOL_NAMES, f"the six contract tools register: {names}")


def main() -> None:
    _require(os.getuid() == UID, f"runs as uid {UID}, not root")
    match sys.argv[1:]:
        case ["mcp"]:
            _smoke_mcp()
        case ["bot"]:
            asyncio.run(_smoke_bot())
        case _:
            print(__doc__)
            sys.exit(2)


if __name__ == "__main__":
    main()

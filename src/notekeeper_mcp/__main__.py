"""`python -m notekeeper_mcp`: serve the vault tools over Streamable HTTP (`/mcp`)."""

from __future__ import annotations

import uvicorn

from notekeeper_mcp.config import load_settings
from notekeeper_mcp.server import mcp


def main() -> None:
    """Entrypoint shared by `python -m notekeeper_mcp` and the container CMD."""
    settings = load_settings()
    # `host` also decides the SDK's DNS-rebinding protection: localhost enables it,
    # 0.0.0.0 leaves it off (the service is reachable only inside the compose network).
    uvicorn.run(
        mcp.streamable_http_app(host=settings.mcp_host),
        host=settings.mcp_host,
        port=settings.mcp_port,
    )


if __name__ == "__main__":
    main()

"""`python -m notekeeper_mcp`: serve the vault tools over Streamable HTTP (`/mcp`)."""

from __future__ import annotations

import uvicorn
from starlette.types import ASGIApp, Receive, Scope, Send

from notekeeper_mcp.config import load_settings
from notekeeper_mcp.observability import TraceIdMiddleware, configure_logging, metrics_app
from notekeeper_mcp.server import mcp


def build_app(host: str) -> ASGIApp:
    """The MCP app plus a plain `GET /metrics`, wrapped in the trace middleware."""
    app = mcp.streamable_http_app(host=host)
    metrics = metrics_app()

    async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
        # Starlette's `Mount("/metrics")` 307-redirects the bare path to `/metrics/`.
        # Prometheus follows it, but the contract is a 200 on `/metrics`, so dispatch exactly.
        if scope["type"] == "http" and scope["path"].rstrip("/") == "/metrics":
            await metrics(scope, receive, send)
            return
        await app(scope, receive, send)

    return TraceIdMiddleware(dispatch)


def main() -> None:
    """Entrypoint shared by `python -m notekeeper_mcp` and the container CMD."""
    settings = load_settings()
    configure_logging()
    # `host` also decides the SDK's DNS-rebinding protection: localhost enables it,
    # 0.0.0.0 leaves it off (the service is reachable only inside the compose network).
    uvicorn.run(
        build_app(settings.mcp_host),
        host=settings.mcp_host,
        port=settings.mcp_port,
        log_config=None,  # `configure_logging` above is the only log config
    )


if __name__ == "__main__":
    main()

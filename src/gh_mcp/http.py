"""HTTP entry point: the same read-only tools, served as a remote MCP (Streamable HTTP).

Run by the Docker image (see ``Dockerfile``). A second entry point keeps the stdio
path untouched: ``gh-mcp`` stays a local stdio server, ``gh-mcp-http`` serves the
same ``create_server()`` over Streamable HTTP for remote MCP clients.

Concurrency model: one server instance, one ``AppContext`` (one shared
``httpx.AsyncClient``) for all requests — the session manager enters the server
lifespan once at startup. ``httpx.AsyncClient`` is safe for concurrent requests,
and none of our tools mutate shared state.
"""

from __future__ import annotations

import argparse
import logging
import os
import secrets
from collections.abc import Mapping

import uvicorn
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__
from .server import create_server

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8080
MCP_PATH = "/mcp"

BEARER_TOKEN_ENV = "GH_MCP_BEARER_TOKEN"
"""Pre-shared token that remote MCP clients must send as ``Authorization: Bearer <token>``.
Empty or unset disables authentication — only acceptable on a trusted network."""


def token_from_env(env: Mapping[str, str]) -> str | None:
    value = env.get(BEARER_TOKEN_ENV, "").strip()
    return value or None


class BearerAuthMiddleware:
    """Pure-ASGI gate: reject requests without the pre-shared bearer token."""

    def __init__(self, app: ASGIApp, token: str | None) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self.token is None:
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        scheme, _, value = headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not secrets.compare_digest(value.strip(), self.token):
            response = JSONResponse(
                {
                    "error": "unauthorized",
                    "detail": "Send the pre-shared token as 'Authorization: Bearer <token>'.",
                },
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def create_http_app(env: Mapping[str, str] | None = None, *, host: str = DEFAULT_HOST) -> ASGIApp:
    """Build the ASGI app. ``env`` defaults to ``os.environ``; tests pass a mapping."""
    environ = os.environ if env is None else env
    server = create_server(environ)
    mcp_app = server.streamable_http_app(streamable_http_path=MCP_PATH, stateless_http=True, host=host)
    return BearerAuthMiddleware(mcp_app, token_from_env(environ))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="gh-mcp-http",
        description="Remote MCP server (Streamable HTTP) for gh-mcp.",
    )
    parser.add_argument("-V", "--version", action="version", version=__version__)
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Bind address (default: {DEFAULT_HOST}).")
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Bind port (default: {DEFAULT_PORT}).",
    )
    args = parser.parse_args(argv)

    # httpx logs every request at INFO; that only clutters the server log.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    uvicorn.run(
        create_http_app(host=args.host),
        host=args.host,
        port=args.port,
        log_level="info",
        access_log=False,
    )


if __name__ == "__main__":  # pragma: no cover
    main()

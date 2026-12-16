"""Transports for the server: stdio (default) or streamable HTTP for a hosted instance.

A hosted instance can require a bearer token (`--token` or BLE_LIVE_MCP_TOKEN) and run
read-only, which removes:

- the tools that touch the server's file system or bench (xlsx files, serial ports, live
  scanning);
- the firmware generator and the reference design templates. They read NPE's private source,
  which anyone holding the token could then retrieve, so firmware is written on a developer's
  own machine;
- the 0xFD key tools, so encryption keys stay on the caller's machine.

Everything left is pure computation on the public specification.

Over HTTP every MCP connection gets its own decode sessions (sessions.py): one caller never
sees another's learned DFDs or 0xFD keys. A connection idle for `--session-idle-timeout`
seconds is closed with its sessions, and at most `--max-sessions` are open at once. The
connections live in the process, so run one replica (or route each connection to one).

GET /healthz answers without the token: the version and spec version, for a load balancer's
probes. Request bodies over MAX_BODY_BYTES get 413.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import sys
from collections.abc import Sequence
from typing import Any

from mcp.server.mcpserver import MCPServer

from . import __version__, sessions, spec
from .hardware_tools import HARDWARE_TOOLS

FIRMWARE_TOOLS = ("generate_firmware",)
KEY_TOOLS = ("set_session_key", "derive_key", "encrypt_payload", "decrypt_payload")
READ_ONLY_REMOVED = (
    "import_xlsx_file",
    "export_xlsx_file",
    *FIRMWARE_TOOLS,
    *KEY_TOOLS,
    *HARDWARE_TOOLS,
)
READ_ONLY_REMOVED_TEMPLATES = ("refdesign://templates/{name}",)
TOKEN_ENV = "BLE_LIVE_MCP_TOKEN"
HEALTH_PATH = "/healthz"
MAX_BODY_BYTES = 1 << 20
SESSION_IDLE_TIMEOUT_S = 1800.0
MAX_SESSIONS = 100


def make_read_only(mcp: MCPServer) -> list[str]:
    """Remove the tools and resource templates a hosted, shared instance must not expose.
    Returns what was removed."""
    removed = []
    for name in READ_ONLY_REMOVED:
        try:
            mcp.remove_tool(name)
            removed.append(name)
        except Exception:  # noqa: BLE001 - already absent
            continue
    # The SDK has no public way to remove a resource template, so drop it from the manager's
    # table: it is then neither listed nor readable.
    templates = getattr(getattr(mcp, "_resource_manager", None), "_templates", None)
    if isinstance(templates, dict):
        for uri in READ_ONLY_REMOVED_TEMPLATES:
            if templates.pop(uri, None) is not None:
                removed.append(uri)
    return removed


async def _send_json(send: Any, status: int, payload: dict[str, Any], *extra: Any) -> None:
    body = json.dumps(payload).encode()
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
        *extra,
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class BearerTokenMiddleware:
    """Minimal ASGI middleware: every HTTP request needs `Authorization: Bearer <token>`."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        if not hmac.compare_digest(headers.get(b"authorization", b""), self.expected):
            await _send_json(send, 401, {"error": "unauthorized"}, (b"www-authenticate", b"Bearer"))
            return
        await self.app(scope, receive, send)


class GuardMiddleware:
    """Outermost ASGI layer of a hosted instance: GET /healthz without the token, and a cap on
    request bodies (JSON-RPC calls are small; a capture of 200 frames is a few kilobytes)."""

    def __init__(self, app: Any, max_body: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.max_body = max_body

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope.get("path") == HEALTH_PATH and scope.get("method") in ("GET", "HEAD"):
            await _send_json(
                send,
                200,
                {"ok": True, "version": __version__, "spec_version": spec.version()},
            )
            return
        if scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        declared = headers.get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > self.max_body:
            await _send_json(send, 413, {"error": "request body too large"})
            return
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > self.max_body:
                await _send_json(send, 413, {"error": "request body too large"})
                return
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        replayed = False

        async def replay() -> dict[str, Any]:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


def build_http_app(
    mcp: MCPServer,
    token: str | None = None,
    read_only: bool = False,
    path: str = "/mcp",
    host: str = "127.0.0.1",
    session_idle_timeout: float = SESSION_IDLE_TIMEOUT_S,
    max_sessions: int = MAX_SESSIONS,
    max_body: int = MAX_BODY_BYTES,
) -> Any:
    """The ASGI app for streamable HTTP: per-connection decode sessions, GET /healthz, a body
    cap, and optionally read-only and token-protected. `.mcp_app` is the Starlette app inside
    (run its lifespan once per instance)."""
    if read_only:
        make_read_only(mcp)
    sessions.isolate(True, idle_s=session_idle_timeout, max_connections=max_sessions)
    security = None
    if token:
        # The token is the access control. The SDK's DNS-rebinding guard (Host header must
        # match the bind address) would reject a public hostname behind a proxy, so it is off
        # when a token is required and on for an open localhost server.
        from mcp.server.transport_security import TransportSecuritySettings

        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    app = mcp.streamable_http_app(
        streamable_http_path=path,
        json_response=True,
        stateless_http=False,
        session_idle_timeout=session_idle_timeout,
        max_sessions=max_sessions,
        host=host,
        transport_security=security,
    )
    inner = BearerTokenMiddleware(app, token) if token else app
    guarded = GuardMiddleware(inner, max_body)
    guarded.mcp_app = app  # type: ignore[attr-defined]
    return guarded


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ble-live-mcp", description="BLE Live MCP server")
    p.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    p.add_argument("--host", default="127.0.0.1", help="http: bind address")
    p.add_argument("--port", type=int, default=8765, help="http: bind port")
    p.add_argument("--path", default="/mcp", help="http: endpoint path")
    p.add_argument(
        "--token",
        default=None,
        help=f"http: required bearer token (default: ${TOKEN_ENV}); none = open access",
    )
    p.add_argument(
        "--read-only",
        action="store_true",
        help="remove the file, bench, firmware, reference design and 0xFD key tools",
    )
    p.add_argument(
        "--session-idle-timeout",
        type=float,
        default=SESSION_IDLE_TIMEOUT_S,
        help="http: seconds before an idle connection and its decode sessions are closed",
    )
    p.add_argument(
        "--max-sessions",
        type=int,
        default=MAX_SESSIONS,
        help="http: most connections open at once",
    )
    return p


def run_from_args(mcp: MCPServer, argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if args.transport == "stdio":
        if args.read_only:
            make_read_only(mcp)
        mcp.run("stdio")
        return
    token = args.token if args.token is not None else os.environ.get(TOKEN_ENV)
    if not token and args.host not in ("127.0.0.1", "localhost", "::1"):
        print(
            f"refusing to listen on {args.host} without a token; pass --token or set {TOKEN_ENV}",
            file=sys.stderr,
        )
        sys.exit(2)
    import uvicorn

    app = build_http_app(
        mcp,
        token=token,
        read_only=args.read_only,
        path=args.path,
        host=args.host,
        session_idle_timeout=args.session_idle_timeout,
        max_sessions=args.max_sessions,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")

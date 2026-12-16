"""Streamable HTTP hosting: bearer token gate, read-only tool removal, /healthz, the body cap,
and decode sessions kept per connection."""

import asyncio
import json

import httpx
import pytest
from mcp.server.mcpserver import MCPServer

from ble_live import hosting, server, sessions

INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def fresh_server() -> MCPServer:
    mcp = MCPServer("t", version="0")

    @mcp.tool()
    def add(a: int, b: int) -> int:
        """Add."""
        return a + b

    @mcp.tool()
    def import_xlsx_file(path: str) -> dict:
        """Stand-in for the file tool."""
        return {"path": path}

    @mcp.tool()
    def scan_live(source: str) -> dict:
        """Stand-in for the bench tool."""
        return {"source": source}

    @mcp.tool()
    def generate_firmware(config: dict) -> dict:
        """Stand-in for the firmware generator."""
        return config

    @mcp.tool()
    def set_session_key(session: str, key_hex: str) -> dict:
        """Stand-in for a key tool."""
        return {"session": session}

    @mcp.resource("refdesign://templates/{name}", mime_type="text/x-c")
    def template(name: str) -> str:
        """Stand-in for the reference design templates."""
        return "/* NPE source */"

    return mcp


def test_read_only_removes_file_bench_firmware_and_key_tools():
    mcp = fresh_server()
    removed = hosting.make_read_only(mcp)
    assert set(removed) == {
        "import_xlsx_file",
        "scan_live",
        "generate_firmware",
        "set_session_key",
        "refdesign://templates/{name}",
    }
    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert names == {"add"}
    assert asyncio.run(mcp.list_resource_templates()) == []
    with pytest.raises(Exception, match="Unknown resource"):
        asyncio.run(mcp.read_resource("refdesign://templates/ble_live_base.c"))


def test_read_only_list_names_real_tools():
    """Every name read-only removes exists in the real server, so a rename cannot leave a
    tool exposed on a hosted instance."""
    tools = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert set(hosting.READ_ONLY_REMOVED) <= tools
    templates = {t.uri_template for t in asyncio.run(server.mcp.list_resource_templates())}
    assert set(hosting.READ_ONLY_REMOVED_TEMPLATES) <= templates
    left = tools - set(hosting.READ_ONLY_REMOVED)
    assert "generate_firmware" not in left and "derive_key" not in left
    assert {"decode_frame", "spec_search", "check_design", "scaffold_receiver"} <= left


async def _post(app, headers):
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post("/mcp", json=INIT, headers=headers)


def test_token_gate_and_initialize():
    mcp = fresh_server()
    app = hosting.build_http_app(mcp, token="s3cret", read_only=True)
    inner = app.mcp_app  # the Starlette app under the middleware, for its lifespan

    async def run():
        # the session manager's lifespan may only start once per instance
        async with inner.router.lifespan_context(inner):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                denied = await client.post("/mcp", json=INIT, headers=HEADERS)
                wrong = await client.post(
                    "/mcp", json=INIT, headers={**HEADERS, "authorization": "Bearer nope"}
                )
                allowed = await client.post(
                    "/mcp", json=INIT, headers={**HEADERS, "authorization": "Bearer s3cret"}
                )
                return denied, wrong, allowed

    denied, wrong, allowed = asyncio.run(run())
    assert denied.status_code == 401 and denied.headers["www-authenticate"] == "Bearer"
    assert wrong.status_code == 401
    assert allowed.status_code == 200, allowed.text
    assert allowed.headers.get("mcp-session-id")
    body = json.loads(allowed.text)
    assert body["result"]["serverInfo"]["name"] == "t"


def _hosted(mcp, **kw):
    app = hosting.build_http_app(mcp, token="s3cret", **kw)
    return app, app.mcp_app


AUTH = {**HEADERS, "authorization": "Bearer s3cret"}


async def _connect(client) -> dict[str, str]:
    """initialize + initialized; returns the headers that carry the connection."""
    r = await client.post("/mcp", json=INIT, headers=AUTH)
    assert r.status_code == 200, r.text
    headers = {
        **AUTH,
        "mcp-session-id": r.headers["mcp-session-id"],
        "mcp-protocol-version": r.json()["result"]["protocolVersion"],
    }
    note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    r = await client.post("/mcp", json=note, headers=headers)
    assert r.status_code in (200, 202), r.text
    return headers


async def _call(client, headers, name, args, rid=2):
    req = {
        "jsonrpc": "2.0",
        "id": rid,
        "method": "tools/call",
        "params": {"name": name, "arguments": args},
    }
    r = await client.post("/mcp", json=req, headers=headers)
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert not result.get("isError"), result
    if result.get("structuredContent") is not None:
        return result["structuredContent"]
    return json.loads(result["content"][0]["text"])


def test_healthz_needs_no_token():
    app, inner = _hosted(fresh_server(), read_only=True)

    async def run():
        async with inner.router.lifespan_context(inner):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.get("/healthz")

    r = asyncio.run(run())
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["version"] and body["spec_version"]


def test_large_bodies_are_refused():
    app, inner = _hosted(fresh_server(), max_body=1024)

    async def run():
        async with inner.router.lifespan_context(inner):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                big = {**INIT, "params": {**INIT["params"], "pad": "x" * 4096}}
                return await client.post("/mcp", json=big, headers=AUTH)

    r = asyncio.run(run())
    assert r.status_code == 413


def test_each_connection_has_its_own_decode_sessions():
    mcp = MCPServer("t", version="0")
    mcp.add_tool(server.set_session_key)
    mcp.add_tool(server.session_state)
    app, inner = _hosted(mcp)
    key = "00112233445566778899aabbccddeeff"

    async def run():
        async with inner.router.lifespan_context(inner):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                a = await _connect(client)
                b = await _connect(client)
                assert a["mcp-session-id"] != b["mcp-session-id"]
                await _call(client, a, "set_session_key", {"private_key_hex": key})
                a_state = await _call(client, a, "session_state", {}, rid=3)
                b_state = await _call(client, b, "session_state", {}, rid=3)
                return a_state, b_state

    a_state, b_state = asyncio.run(run())
    assert a_state["private_key_set"] is True
    assert b_state["private_key_set"] is False


def test_isolated_store_without_a_connection_is_fresh_each_call():
    sessions.isolate(True)
    sessions.decoder("x").keys.private_key = b"k" * 16
    assert sessions.decoder("x").keys.private_key is None


class _Ctx:
    def __init__(self, sid):
        self.headers = {"mcp-session-id": sid}


def test_isolated_connection_holds_a_bounded_number_of_sessions():
    sessions.isolate(True)
    ctx = _Ctx("abc")
    for i in range(sessions.MAX_NAMED_SESSIONS):
        sessions.decoder(f"s{i}", ctx)
    assert sessions.decoder("s0", ctx) is sessions.decoder("s0", _Ctx("abc"))
    with pytest.raises(ValueError):
        sessions.decoder("one-too-many", ctx)
    sessions.forget("s0", ctx)
    sessions.decoder("one-too-many", ctx)


def test_idle_and_surplus_connections_are_forgotten(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(sessions.time, "monotonic", lambda: clock[0])
    sessions.isolate(True, idle_s=60, max_connections=2)
    sessions.decoder("x", _Ctx("a")).keys.private_key = b"a" * 16
    clock[0] += 61
    assert sessions.decoder("x", _Ctx("a")).keys.private_key is None  # idle: forgotten
    sessions.decoder("x", _Ctx("b")).keys.private_key = b"b" * 16
    sessions.decoder("x", _Ctx("c"))  # third connection: a (least recent) goes
    assert sessions.decoder("x", _Ctx("b")).keys.private_key == b"b" * 16
    assert set(sessions._by_connection) == {"b", "c"}


def test_process_wide_sessions_when_not_hosted():
    assert not sessions.isolated()
    sessions.decoder("y").keys.private_key = b"k" * 16
    assert sessions.decoder("y").keys.private_key == b"k" * 16


def test_parser_defaults_and_refusal_without_token(monkeypatch, capsys):
    args = hosting.build_parser().parse_args([])
    assert args.transport == "stdio" and not args.read_only
    monkeypatch.delenv(hosting.TOKEN_ENV, raising=False)
    try:
        hosting.run_from_args(fresh_server(), ["--transport", "http", "--host", "0.0.0.0"])
    except SystemExit as exc:
        assert exc.code == 2
    else:  # pragma: no cover
        raise AssertionError("expected a refusal")
    assert "without a token" in capsys.readouterr().err

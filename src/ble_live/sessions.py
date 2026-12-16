"""Decode sessions: which Decoder a tool call's `session` name refers to.

Over stdio there is one caller, so names map to decoders process-wide, as they always have.

A hosted instance serves many callers through one process. With isolation on (the HTTP transport
turns it on), each MCP connection gets its own names: one caller's learned DFDs and 0xFD keys are
never visible to another. A connection is its `Mcp-Session-Id`. The transport issues it at
initialize and runs a tool only for a request whose id names a live connection, so the id seen
here is the connection's own. A connection's sessions are forgotten after it has been idle as
long as the transport's idle timeout, and at most `max_connections` are kept, least recently used
first out. A call with no connection id, such as a stateless HTTP request, gets fresh decoders
that are forgotten when it returns.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any

from .codec import Decoder

MAX_NAMED_SESSIONS = 32
"""Decode sessions one connection may hold at once (hosted only)."""

SESSION_HEADER = "mcp-session-id"

_process: dict[str, Decoder] = {}
_by_connection: OrderedDict[str, tuple[float, dict[str, Decoder]]] = OrderedDict()
_isolate = False
_idle_s = 1800.0
_max_connections = 100


def isolate(on: bool = True, idle_s: float = 1800.0, max_connections: int = 100) -> None:
    """Give each MCP connection its own decode sessions (on) or share them process-wide (off)."""
    global _isolate, _idle_s, _max_connections
    if idle_s <= 0 or max_connections <= 0:
        raise ValueError("idle_s and max_connections are positive")
    _isolate, _idle_s, _max_connections = on, idle_s, max_connections


def isolated() -> bool:
    return _isolate


def _connection(ctx: Any) -> str | None:
    if ctx is None:
        return None
    try:
        headers = ctx.headers
    except Exception:  # noqa: BLE001 - outside a request there is no connection
        return None
    return (headers or {}).get(SESSION_HEADER) or None


def store(ctx: Any = None) -> dict[str, Decoder]:
    """The name-to-decoder map for this call."""
    if not _isolate:
        return _process
    key = _connection(ctx)
    if key is None:
        return {}
    now = time.monotonic()
    for stale in [k for k, (seen, _) in _by_connection.items() if now - seen > _idle_s]:
        del _by_connection[stale]
    entry = _by_connection.pop(key, None)
    names = entry[1] if entry else {}
    while len(_by_connection) >= _max_connections:
        _by_connection.popitem(last=False)
    _by_connection[key] = (now, names)
    return names


def decoder(session: str, ctx: Any = None) -> Decoder:
    """The decoder named `session` for this call, created on first use."""
    names = store(ctx)
    dec = names.get(session)
    if dec is None:
        if _isolate and len(names) >= MAX_NAMED_SESSIONS:
            raise ValueError(
                f"at most {MAX_NAMED_SESSIONS} decode sessions per connection; "
                "reset_session one you no longer need"
            )
        dec = names[session] = Decoder()
    return dec


def forget(session: str, ctx: Any = None) -> None:
    store(ctx).pop(session, None)


def reset_all() -> None:
    """Forget every session and turn isolation off (tests)."""
    _process.clear()
    _by_connection.clear()
    isolate(False)

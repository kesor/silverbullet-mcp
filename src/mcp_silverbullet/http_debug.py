"""DEBUG-level inbound HTTP logging with secrets redacted."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send

_LOG = logging.getLogger("mcp_silverbullet.http")

# HTTP/2 or TLS bytes on this HTTP/1.1 port mean the tunnel origin protocol is wrong.
_HTTP2_PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"

_TLS_HANDSHAKE = 0x16

_HTTP_METHODS = (
    b"GET ",
    b"POST ",
    b"PUT ",
    b"HEAD ",
    b"PATCH ",
    b"DELETE ",
    b"OPTIONS ",
    b"CONNECT ",
    b"TRACE ",
)

_REDACT_HEADERS = frozenset(
    {
        "authorization",
        "cookie",
        "set-cookie",
        "cf-access-jwt-assertion",
        "cf-access-token",
        "x-forwarded-authorization",
    }
)

_PREVIEW_BYTES = 200


def classify_inbound(data: bytes) -> str:
    if not data:
        return "empty"
    if data.startswith(_HTTP2_PREFACE) or data.startswith(b"PRI * HTTP/2.0"):
        return "http2-preface"
    if data[0] == _TLS_HANDSHAKE and len(data) > 2 and data[1] == 0x03:
        return "tls-clienthello"
    if data.startswith(_HTTP_METHODS):
        return "http1-request"
    if data.startswith(b"\x00") or data.startswith(b"\x16"):
        return "binary-non-http"
    return "unknown"


def preview_bytes(data: bytes, limit: int = _PREVIEW_BYTES) -> str:
    return repr(_scrub_secrets(data)[:limit]) + (
        "…" if len(data) > limit else ""
    )


def _scrub_secrets(data: bytes) -> bytes:
    out = bytearray()
    i = 0
    while i < len(data):
        j = data.find(b"\r\n", i)
        if j == -1:
            out.extend(data[i:])
            break
        line = data[i:j]
        out.extend(_scrub_line(line))
        out.extend(b"\r\n")
        i = j + 2
    return bytes(out)


def _scrub_line(line: bytes) -> bytes:
    if b":" not in line:
        return line
    name, _, value = line.partition(b":")
    if name.decode("latin-1", errors="replace").strip().lower() not in (
        _REDACT_HEADERS
    ):
        return line
    padded = value.lstrip(b" ")
    if padded.startswith(b"Bearer "):
        token = padded[len(b"Bearer "):]
        scheme = b"Bearer "
    else:
        token = padded
        scheme = b""
    token_str = token.decode("latin-1", errors="replace")
    if len(token_str) <= 24:
        scrubbed = b"<redacted>"
    else:
        scrubbed = (token_str[:8] + "…" + token_str[-4:]).encode("utf-8")
    head = name + b":"
    leading = b" " if value.startswith(b" ") else b""
    return head + leading + scheme + scrubbed


def redact_headers(headers: list[tuple[bytes, bytes]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw_name, raw_value in headers:
        name = raw_name.decode("latin-1", errors="replace").lower()
        if name in _REDACT_HEADERS:
            out[name] = "<redacted>"
        else:
            out[name] = raw_value.decode("latin-1", errors="replace")
    return out


def _client_addr(protocol: Any) -> str:  # noqa: ANN401
    client = getattr(protocol, "client", None)
    if client:
        return f"{client[0]}:{client[1]}"
    return "unknown"


def _wrap_data_received(cls: type, orig: Callable[..., None]) -> None:
    def data_received(self: Any, data: bytes) -> None:  # noqa: ANN401
        kind = classify_inbound(data)
        client = _client_addr(self)
        _LOG.debug(
            "inbound %s from %s (%d bytes): %s",
            kind,
            client,
            len(data),
            preview_bytes(data),
        )
        if kind != "http1-request":
            _LOG.warning(
                "non-HTTP/1 inbound from %s (%s, %d bytes): %s",
                client,
                kind,
                len(data),
                preview_bytes(data),
            )
        orig(self, data)

    data_received._mcp_sb_wrapped = True  # type: ignore[attr-defined]
    cls.data_received = data_received  # type: ignore[method-assign]


def install_http_debug_hooks() -> None:
    hooked: list[str] = []
    try:
        from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol
    except ImportError:
        HttpToolsProtocol = None  # type: ignore[misc, assignment]
    else:
        if not getattr(HttpToolsProtocol.data_received, "_mcp_sb_wrapped", False):
            _wrap_data_received(HttpToolsProtocol, HttpToolsProtocol.data_received)
            hooked.append("httptools")

    try:
        from uvicorn.protocols.http.h11_impl import H11Protocol
    except ImportError:
        H11Protocol = None  # type: ignore[misc, assignment]
    else:
        if not getattr(H11Protocol.data_received, "_mcp_sb_wrapped", False):
            _wrap_data_received(H11Protocol, H11Protocol.data_received)
            hooked.append("h11")
        if not getattr(H11Protocol.handle_events, "_mcp_sb_wrapped", False):
            _wrap_h11_handle_events(H11Protocol)
            hooked.append("h11.handle_events")

    if hooked:
        _LOG.info(
            "installed inbound dump hooks (%s); non-HTTP/1 first-bytes "
            "log as mcp_silverbullet.http WARNING",
            ", ".join(hooked),
        )
    else:
        _LOG.warning(
            "could not hook uvicorn HTTP protocols; Invalid HTTP request "
            "lines will stay opaque"
        )


def _wrap_h11_handle_events(cls: type) -> None:
    import h11

    orig = cls.handle_events

    def handle_events(self: Any) -> None:  # noqa: ANN401
        conn = self.conn
        orig_next = conn.next_event

        def next_event() -> Any:  # noqa: ANN401
            try:
                return orig_next()
            except h11.RemoteProtocolError as exc:
                _LOG.warning(
                    "h11 rejected request from %s: %s",
                    _client_addr(self),
                    exc,
                )
                raise

        conn.next_event = next_event
        try:
            orig(self)
        finally:
            conn.next_event = orig_next

    handle_events._mcp_sb_wrapped = True  # type: ignore[attr-defined]
    cls.handle_events = handle_events  # type: ignore[method-assign]


class RequestDumpMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "?")
        path = scope.get("path", "?")
        query = scope.get("query_string", b"").decode("latin-1", errors="replace")
        client = scope.get("client")
        client_s = f"{client[0]}:{client[1]}" if client else "unknown"
        http_version = scope.get("http_version", "?")
        headers = redact_headers(list(scope.get("headers") or []))
        _LOG.debug(
            "http %s %s%s v%s from %s headers=%s",
            method,
            path,
            f"?{query}" if query else "",
            http_version,
            client_s,
            headers,
        )

        status_holder: dict[str, int] = {}

        async def send_wrapped(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                status_holder["status"] = int(message.get("status", 0))
            await send(message)

        try:
            await self.app(scope, receive, send_wrapped)
        finally:
            _LOG.debug(
                "http %s %s -> %s from %s",
                method,
                path,
                status_holder.get("status", "-"),
                client_s,
            )

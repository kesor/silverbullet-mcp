from __future__ import annotations

import asyncio
import os
import socket
import time
from contextlib import suppress

import httpx2 as httpx
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from mcp_silverbullet.journal import JournalConfig
from mcp_silverbullet.main import Settings, serve
from tool_results import payload as _payload

INBOUND_TOKEN = "e2e-live-journal-inbound-token"


def _require_live_env() -> str:
    raw = os.environ.get("MCP_SILVERBULLET_LIVE_SPACE_PATH", "").strip()
    if not raw:
        pytest.skip(
            "live-journal e2e skipped: set MCP_SILVERBULLET_LIVE_SPACE_PATH "
            "to an absolute path to the SB space directory"
        )
    if not os.path.isdir(raw):
        pytest.skip(
            f"live-journal e2e skipped: MCP_SILVERBULLET_LIVE_SPACE_PATH={raw!r} "
            "is not a directory"
        )
    if not os.access(raw, os.R_OK):
        pytest.skip(
            f"live-journal e2e skipped: MCP_SILVERBULLET_LIVE_SPACE_PATH={raw!r} "
            "is not readable"
        )
    return raw


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _wait_listening(host: str, port: int, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            reader, writer = await asyncio.open_connection(host, port)
            writer.close()
            await writer.wait_closed()
            return
        except OSError:
            await asyncio.sleep(0.05)
    raise TimeoutError(f"bridge did not listen on {host}:{port} within {timeout}s")


@pytest.mark.asyncio
async def test_live_journal_histogram_tag_summary_recent_pages() -> None:
    space_path = _require_live_env()
    port = _free_port()
    host = "127.0.0.1"
    resource_url = f"http://{host}:{port}/mcp"
    settings = Settings(
        token=INBOUND_TOKEN,
        sb_url="http://127.0.0.1:1",
        sb_token="",
        resource_url=resource_url,
        host=host,
        port=port,
        allowed_hosts=(),
        journal=JournalConfig(enabled=True, space_path=space_path),
        list_pages_hydrate_etags=False,
    )
    server_task = asyncio.create_task(serve(settings))
    try:
        await _wait_listening(host, port)
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {INBOUND_TOKEN}"},
            timeout=15.0,
        ) as http_client:
            async with streamable_http_client(
                url=resource_url,
                http_client=http_client,
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    tools = await session.list_tools()
                    names = {t.name for t in tools.tools}
                    assert {
                        "journal_histogram",
                        "tag_summary",
                        "recent_pages",
                        "pages_touching_topic",
                    } <= names

                    histogram = await session.call_tool(
                        "journal_histogram", {}
                    )
                    assert histogram.is_error is False
                    payload = _payload(histogram) or {}
                    assert isinstance(payload, dict)
                    assert payload
                    newer_keys = [k for k in payload if k > "2023-10"]
                    assert newer_keys

                    tags = await session.call_tool("tag_summary", {})
                    assert tags.is_error is False
                    tag_payload = _payload(tags) or {}
                    assert "daily" in tag_payload

                    recent = await session.call_tool(
                        "recent_pages", {"limit": 5, "prefix": "Daily"}
                    )
                    assert recent.is_error is False
                    rows = (_payload(recent) or {}).get("result", [])
                    assert len(rows) == 5
                    assert all(r["name"].startswith("Daily/") for r in rows)
                    for row in rows:
                        assert set(row.keys()) == {
                            "name",
                            "mtime_iso",
                            "size_bytes",
                        }
                        assert row["mtime_iso"].endswith("+00:00")
                        assert isinstance(row["size_bytes"], int)
    finally:
        server_task.cancel()
        with suppress(asyncio.CancelledError):
            await server_task


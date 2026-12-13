from __future__ import annotations

import httpx2 as httpx
import pytest
from mcp.client import Client
from mcp.server.mcpserver.server import MCPServer

from mcp_silverbullet.journal import (
    JournalConfig,
    register_journal_tools,
    resolve_journal_config,
)
from mcp_silverbullet.sb_client import SBClient
from mcp_silverbullet.server import build_mcp
from tool_results import payload as _payload


TOKEN = "test-secret-do-not-use-in-prod"
RESOURCE_URL = "http://bridge.test/mcp"
JOURNAL_TOOL_NAMES = {
    "journal_histogram",
    "tag_summary",
    "recent_pages",
    "pages_touching_topic",
    "search_pages",
    "find_backlinks",
}
SB_TOOL_NAMES = {
    "read_page",
    "write_page",
    "delete_page",
    "list_pages",
    "append_to_page",
    "patch_page_lines",
    "patch_page_replace",
    "prepend_to_page",
    "move_page",
    "page_exists",
    "diff_pages",
    "check_task",
    "list_tasks",
    "create_page",
    "read_attachment",
    "write_attachment",
    "move_attachment",
    "delete_attachment",
    "server_info",
    "eval_lua",
    "search_index",
}


def _build(handler, journal: JournalConfig | None = None) -> MCPServer:
    transport = httpx.MockTransport(handler)
    sb = SBClient.__new__(SBClient)
    sb._client = httpx.AsyncClient(
        base_url="http://sb.test",
        headers={"Authorization": f"Bearer {TOKEN}"},
        transport=transport,
    )
    return build_mcp(
        sb,
        token=TOKEN,
        resource_url=RESOURCE_URL,
        journal=journal,
    )


def test_resolve_defaults_to_disabled_when_no_env_vars_are_set() -> None:
    cfg = resolve_journal_config({})
    assert cfg == JournalConfig(enabled=False, space_path=None)


def test_resolve_disables_when_only_opt_in_is_set() -> None:
    cfg = resolve_journal_config({"MCP_SILVERBULLET_JOURNAL_TOOLS": "1"})
    assert cfg.enabled is False
    assert cfg.space_path is None


def test_resolve_disables_when_opt_in_is_untruthy() -> None:
    for value in ("", "0", "no", "false"):
        cfg = resolve_journal_config(
            {
                "MCP_SILVERBULLET_JOURNAL_TOOLS": value,
                "MCP_SILVERBULLET_SPACE_PATH": "/tmp",
            }
        )
        assert cfg.enabled is False


def test_resolve_disables_when_space_path_is_unreadable(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    bad = tmp_path / "missing"
    with caplog.at_level("WARNING"):
        cfg = resolve_journal_config(
            {
                "MCP_SILVERBULLET_JOURNAL_TOOLS": "true",
                "MCP_SILVERBULLET_SPACE_PATH": str(bad),
            }
        )
    assert cfg.enabled is False
    assert cfg.space_path == str(bad)
    assert any(
        "not readable" in rec.message for rec in caplog.records
    )


def test_resolve_disables_when_opt_in_set_but_space_path_empty(
    caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING"):
        cfg = resolve_journal_config(
            {
                "MCP_SILVERBULLET_JOURNAL_TOOLS": "yes",
                "MCP_SILVERBULLET_SPACE_PATH": "",
            }
        )
    assert cfg.enabled is False
    assert cfg.space_path is None
    assert any("SPACE_PATH is empty" in rec.message for rec in caplog.records)


def test_resolve_enables_when_opt_in_truthy_and_space_path_readable(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO"):
        cfg = resolve_journal_config(
            {
                "MCP_SILVERBULLET_JOURNAL_TOOLS": "1",
                "MCP_SILVERBULLET_SPACE_PATH": str(tmp_path),
            }
        )
    assert cfg == JournalConfig(enabled=True, space_path=str(tmp_path))
    assert any(
        "journal tools enabled" in rec.message for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_build_mcp_omits_journal_tools_when_journal_is_none() -> None:
    server = _build(lambda req: httpx.Response(200))
    async with Client(server, raise_exceptions=True) as client:
        tools = await client.list_tools()
        names = {t.name for t in tools.tools}
    assert names == SB_TOOL_NAMES
    assert names.isdisjoint(JOURNAL_TOOL_NAMES)


@pytest.mark.asyncio
async def test_build_mcp_omits_journal_tools_when_gate_is_off() -> None:
    server = _build(
        lambda req: httpx.Response(200),
        journal=JournalConfig(enabled=False, space_path=None),
    )
    async with Client(server, raise_exceptions=True) as client:
        tools = await client.list_tools()
        names = {t.name for t in tools.tools}
    assert names == SB_TOOL_NAMES


@pytest.mark.asyncio
async def test_build_mcp_registers_journal_tools_when_gate_is_on(
    tmp_path,
) -> None:
    server = _build(
        lambda req: httpx.Response(200),
        journal=JournalConfig(enabled=True, space_path=str(tmp_path)),
    )
    async with Client(server, raise_exceptions=True) as client:
        tools = await client.list_tools()
        names = {t.name for t in tools.tools}
        assert names == SB_TOOL_NAMES | JOURNAL_TOOL_NAMES
        empty = await client.call_tool("journal_histogram", {})
        assert empty.is_error is False
        assert _payload(empty) == {}
        empty = await client.call_tool("tag_summary", {})
        assert empty.is_error is False
        assert _payload(empty) == {}
        empty = await client.call_tool("recent_pages", {})
        assert empty.is_error is False
        assert _payload(empty) == {"result": []}
        result = await client.call_tool(
            "pages_touching_topic", {"query": "anything"}
        )
        assert result.is_error is False
        assert _payload(result) == {"result": []}
        result = await client.call_tool(
            "find_backlinks", {"target": "anything"}
        )
        assert result.is_error is False
        assert _payload(result) == {"result": []}


def test_register_journal_tools_no_ops_when_disabled() -> None:
    mcp = MCPServer(name="noop-test")
    register_journal_tools(mcp, JournalConfig(enabled=False, space_path=None))
    assert mcp is not None


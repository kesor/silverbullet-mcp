from __future__ import annotations

from pathlib import Path

import httpx2 as httpx
import pytest
from mcp.client import Client
from mcp.server.mcpserver.exceptions import ToolError

from mcp_silverbullet.journal import (
    JournalConfig,
    TaskEntry,
    _apply_checkbox_flip,
    _parse_tasks,
)
from mcp_silverbullet.sb_client import SBClient
from mcp_silverbullet.server import build_mcp
from tool_results import payload as _payload


TOKEN = "test-secret-do-not-use-in-prod"
RESOURCE_URL = "http://bridge.test/mcp"
SB_URL = "http://sb.test"


def test_parse_tasks_returns_empty_when_body_has_no_bullets() -> None:
    assert _parse_tasks("x.md", "# just a heading\n") == []


def test_parse_tasks_captures_the_three_state_characters() -> None:
    body = "- [ ] todo\n- [x] done\n- [X] cancelled\n"
    entries = _parse_tasks("x.md", body)
    assert [e.state for e in entries] == [" ", "x", "X"]


def test_parse_tasks_ref_is_none_when_bullet_has_no_wikilink() -> None:
    [entry] = _parse_tasks("x.md", "- [ ] plain bullet\n")
    assert entry.ref is None


def test_parse_tasks_text_strips_leading_whitespace() -> None:
    [entry] = _parse_tasks("x.md", "- [ ]     todo item\n")
    assert entry.text == "todo item"


def test_parse_tasks_skips_frontmatter_bullets() -> None:
    body = (
        "---\n"
        "tags:\n"
        "  - foo\n"
        "  - bar\n"
        "---\n"
        "- [ ] real task\n"
    )
    entries = _parse_tasks("x.md", body)
    assert len(entries) == 1
    assert entries[0].ref is None
    assert entries[0].text == "real task"


def test_parse_tasks_skips_malformed_frontmatter() -> None:
    body = "---\ntags: foo\n# never closes\n- [ ] real task\n"
    entries = _parse_tasks("x.md", body)
    assert len(entries) == 1
    assert entries[0].text == "real task"


def test_parse_tasks_nested_bullets_match_at_any_indent() -> None:
    body = (
        "- [ ] outer [[O]]\n"
        "  - [ ] nested-1 [[N1]]\n"
        "    - [ ] deep [[N2]]\n"
    )
    entries = _parse_tasks("x.md", body)
    assert [e.ref for e in entries] == ["O", "N1", "N2"]
    assert [e.line for e in entries] == [1, 2, 3]


def test_parse_tasks_line_numbers_include_frontmatter() -> None:
    body = (
        "---\n"
        "tags: foo\n"
        "---\n"
        "\n"
        "- [ ] task\n"
    )
    [entry] = _parse_tasks("x.md", body)
    assert entry.line == 5


def test_parse_tasks_does_not_match_regular_bullets() -> None:
    entries = _parse_tasks("x.md", "- regular bullet\n- [ ] real task\n")
    assert len(entries) == 1
    assert entries[0].text == "real task"


def test_parse_tasks_does_not_match_checkbox_without_space_after_marker() -> None:
    entries = _parse_tasks("x.md", "-[ ]not a task\n- [ ] real task\n")
    assert len(entries) == 1
    assert entries[0].text == "real task"


def test_task_entry_fields_match_the_wire_shape() -> None:
    entry = TaskEntry(
        name="x.md",
        line=5,
        state=" ",
        ref="Ref",
        text="task with [[Ref]] ref",
    )
    from dataclasses import asdict

    assert asdict(entry) == {
        "name": "x.md",
        "line": 5,
        "state": " ",
        "ref": "Ref",
        "text": "task with [[Ref]] ref",
    }


def _build_with_journal(space_path: Path):
    transport = httpx.MockTransport(lambda req: httpx.Response(200))
    sb = SBClient.__new__(SBClient)
    sb._client = httpx.AsyncClient(
        base_url=SB_URL,
        headers={"Authorization": f"Bearer {TOKEN}"},
        transport=transport,
    )
    return build_mcp(
        sb,
        token=TOKEN,
        resource_url=RESOURCE_URL,
        journal=JournalConfig(enabled=True, space_path=str(space_path)),
    )


def _write(tmp: Path, name: str, body: str) -> None:
    path = tmp / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


@pytest.mark.asyncio
async def test_list_tasks_space_walk_returns_tasks_from_every_page(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "Areas/Kanban.md", "- [ ] kanban task [[K]]\n")
    _write(tmp_path, "Daily/2026-01-05.md", "- [x] done journal task\n")
    _write(tmp_path, "no-tasks.md", "no bullets here\n")
    server = _build_with_journal(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_tasks", {})
    sc = _payload(result)
    assert sc["result"] == [
        {"name": "Areas/Kanban.md", "ref": "K", "line": 1, "state": " ", "text": "kanban task [[K]]"},
        {"name": "Daily/2026-01-05.md", "ref": None, "line": 1, "state": "x", "text": "done journal task"},
    ]


@pytest.mark.asyncio
async def test_list_tasks_space_walk_skips_hidden_directories(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "Daily.md", "- [ ] real task\n")
    _write(tmp_path, ".git/HEAD.md", "- [ ] fake task\n")
    _write(tmp_path, ".cache/index.md", "- [ ] fake task\n")
    server = _build_with_journal(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_tasks", {})
    sc = _payload(result)
    assert sc["result"] == [
        {"name": "Daily.md", "ref": None, "line": 1, "state": " ", "text": "real task"},
    ]


@pytest.mark.asyncio
async def test_list_tasks_space_walk_prefix_filters_to_subtree(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "Daily/2026-01-05.md", "- [ ] journal task [[J]]\n")
    _write(tmp_path, "Areas/Kanban.md", "- [ ] kanban task [[K]]\n")
    server = _build_with_journal(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_tasks", {"prefix": "Daily"})
    sc = _payload(result)
    assert sc["result"] == [
        {"name": "Daily/2026-01-05.md", "ref": "J", "line": 1, "state": " ", "text": "journal task [[J]]"},
    ]


@pytest.mark.asyncio
async def test_list_tasks_space_walk_rejects_dot_dot_prefix(
    tmp_path: Path,
) -> None:
    server = _build_with_journal(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "list_tasks", {"prefix": "../etc"}
        )
    assert result.is_error is True
    text = "".join(
        block.text for block in result.content
        if getattr(block, "type", None) == "text"
    )
    assert ".." in text


@pytest.mark.asyncio
async def test_list_tasks_space_walk_returns_empty_when_space_empty(
    tmp_path: Path,
) -> None:
    server = _build_with_journal(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_tasks", {})
    assert result.is_error is False
    assert _payload(result) == {"result": []}


@pytest.mark.asyncio
async def test_list_tasks_space_walk_skips_unreadable_files(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "good.md", "- [ ] good task\n")
    bad = tmp_path / "bad.md"
    bad.write_bytes(b"- [ ] \xff\xfe bad task\n")
    server = _build_with_journal(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_tasks", {})
    sc = _payload(result)
    assert sc["result"] == [
        {"name": "good.md", "ref": None, "line": 1, "state": " ", "text": "good task"},
    ]


def test_validate_check_task_state_accepts_the_three_documented_states() -> None:
    from mcp_silverbullet.journal import _validate_check_task_state

    assert _validate_check_task_state("done") == "x"
    assert _validate_check_task_state("todo") == " "
    assert _validate_check_task_state("cancelled") == "X"


def test_validate_check_task_state_rejects_unknown_values() -> None:
    from mcp_silverbullet.journal import _validate_check_task_state

    with pytest.raises(ToolError) as excinfo:
        _validate_check_task_state("complete")
    assert "done" in str(excinfo.value)
    assert "todo" in str(excinfo.value)
    assert "cancelled" in str(excinfo.value)


@pytest.mark.parametrize(
    ("body", "ref", "state", "expected"),
    [
        ("- [ ] a [[Ref]]\n", "Ref", "done", "- [x] a [[Ref]]\n"),
        ("- [x] a [[Ref]]\n", "Ref", "todo", "- [ ] a [[Ref]]\n"),
        ("- [ ] a [[Ref]]\n", "Ref", "cancelled", "- [X] a [[Ref]]\n"),
        ("h\n- [ ] a [[Ref]]\nt\n", "Ref", "done", "h\n- [x] a [[Ref]]\nt\n"),
        ("h\n- [ ] a [[Ref]]", "Ref", "done", "h\n- [x] a [[Ref]]"),
        ("- [ ] [[P/H|alias]]\n", "P/H", "done", "- [x] [[P/H|alias]]\n"),
        ("- [ ] [[S]]\n- [ ] [[S]]\n", "S", "done", "- [x] [[S]]\n- [ ] [[S]]\n"),
        ("- [ ] [[O]]\n  - [ ] [[N]]\n", "N", "done", "- [ ] [[O]]\n  - [x] [[N]]\n"),
        ("café\n- [ ] [[Milk]]\n", "Milk", "done", "café\n- [x] [[Milk]]\n"),
        ("-   [ ]   spaced [[R]]\n", "R", "done", "-   [x]   spaced [[R]]\n"),
        ("- [ ] [[Pages/Hobbies]]\n", "pages/hobbies", "done", None),
        ("- [ ] [[Other]]\n", "Ref", "done", None),
        ("- [ ] [[Ref]]\n", "", "done", None),
        ("", "Ref", "done", None),
    ],
)
def test_apply_checkbox_flip(body: str, ref: str, state: str, expected: str | None) -> None:
    assert _apply_checkbox_flip(body, ref, state) == expected

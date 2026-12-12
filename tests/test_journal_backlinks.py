from __future__ import annotations

from pathlib import Path

import httpx2 as httpx
import pytest
from mcp.client import Client

from mcp_silverbullet.journal import JournalConfig
from mcp_silverbullet.sb_client import SBClient
from mcp_silverbullet.server import build_mcp
from tool_results import payload as _payload


TOKEN = "test-secret-do-not-use-in-prod"
RESOURCE_URL = "http://bridge.test/mcp"


def _build(space_path: Path):
    transport = httpx.MockTransport(lambda req: httpx.Response(200))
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
        journal=JournalConfig(enabled=True, space_path=str(space_path)),
    )


def _write(tmp: Path, name: str, body: str) -> None:
    path = tmp / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _entries(result) -> list[dict[str, object]]:
    return list(_payload(result)["result"])


@pytest.mark.asyncio
async def test_find_backlinks_rejects_empty_target(
    tmp_path: Path,
) -> None:
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("find_backlinks", {"target": ""})
    assert result.is_error is True
    assert "target must not be empty" in result.content[0].text


@pytest.mark.asyncio
async def test_find_backlinks_rejects_whitespace_only_target(
    tmp_path: Path,
) -> None:
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "find_backlinks", {"target": "   \n  "}
        )
    assert result.is_error is True
    assert "target must not be empty" in result.content[0].text


@pytest.mark.asyncio
async def test_find_backlinks_single_reference_returns_one_entry(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "linker.md", "Intro paragraph\nSee [[Projects/Foo]] for details\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "find_backlinks", {"target": "Projects/Foo"}
        )

    assert result.is_error is False
    entries = _entries(result)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["file"] == "linker.md"
    assert entry["line"] == 2
    assert entry["text"] == "See [[Projects/Foo]] for details"


@pytest.mark.asyncio
async def test_find_backlinks_multiple_references_on_different_lines(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "linker.md",
        "First [[Projects/Foo]] here\n"
        "Body paragraph\n"
        "Another [[Projects/Foo]] there\n"
        "Tail [[Projects/Foo]] finally\n",
    )
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "find_backlinks", {"target": "Projects/Foo"}
        )

    assert result.is_error is False
    entries = _entries(result)
    assert len(entries) == 3
    assert [e["line"] for e in entries] == [1, 3, 4]
    assert entries[0]["text"] == "First [[Projects/Foo]] here"
    assert entries[1]["text"] == "Another [[Projects/Foo]] there"
    assert entries[2]["text"] == "Tail [[Projects/Foo]] finally"


@pytest.mark.asyncio
async def test_find_backlinks_multiple_references_on_one_line_collapse_to_one_entry(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "index.md",
        "Related: [[Projects/Foo]] [[Projects/Foo]] [[Projects/Foo]]\n",
    )
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "find_backlinks", {"target": "Projects/Foo"}
        )

    assert result.is_error is False
    entries = _entries(result)
    assert len(entries) == 1
    assert entries[0]["line"] == 1
    assert entries[0]["text"] == (
        "Related: [[Projects/Foo]] [[Projects/Foo]] [[Projects/Foo]]"
    )


@pytest.mark.asyncio
async def test_find_backlinks_aliased_reference_matches_bare_target(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "linker.md",
        "See [[Projects/Foo|the foo project]] for context\n",
    )
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "find_backlinks", {"target": "Projects/Foo"}
        )

    assert result.is_error is False
    entries = _entries(result)
    assert len(entries) == 1
    assert entries[0]["text"] == (
        "See [[Projects/Foo|the foo project]] for context"
    )


@pytest.mark.asyncio
async def test_find_backlinks_aliased_target_does_not_match_bare(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "linker.md", "See [[Projects/Foo]] here\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "find_backlinks", {"target": "Foo"}
        )

    assert result.is_error is False
    assert _entries(result) == []


@pytest.mark.asyncio
async def test_find_backlinks_query_with_trailing_md_matches(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "linker.md", "See [[Projects/Foo]] for context\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "find_backlinks", {"target": "Projects/Foo.md"}
        )

    assert result.is_error is False
    assert len(_entries(result)) == 1


@pytest.mark.asyncio
async def test_find_backlinks_query_with_leading_and_trailing_slashes_matches(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "linker.md", "See [[Projects/Foo]] for context\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "find_backlinks", {"target": "/Projects/Foo/"}
        )

    assert result.is_error is False
    assert len(_entries(result)) == 1


@pytest.mark.asyncio
async def test_find_backlinks_target_with_md_extension_inside_link_matches(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "linker.md", "See [[Projects/Foo.md]] for context\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "find_backlinks", {"target": "Projects/Foo"}
        )

    assert result.is_error is False
    assert len(_entries(result)) == 1


@pytest.mark.asyncio
async def test_find_backlinks_is_case_sensitive(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "linker.md", "See [[Projects/Foo]] for context\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "find_backlinks", {"target": "projects/foo"}
        )

    assert result.is_error is False
    assert _entries(result) == []


@pytest.mark.asyncio
async def test_find_backlinks_self_link_is_returned(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "Projects/Foo.md", "Intro\nSelf-ref [[Projects/Foo]] here\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "find_backlinks", {"target": "Projects/Foo"}
        )

    assert result.is_error is False
    entries = _entries(result)
    assert len(entries) == 1
    assert entries[0]["file"] == "Projects/Foo.md"
    assert entries[0]["line"] == 2


@pytest.mark.asyncio
async def test_find_backlinks_no_matches_returns_empty_list(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "linker.md", "Body with no wikilinks\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "find_backlinks", {"target": "Projects/Missing"}
        )

    assert result.is_error is False
    assert _entries(result) == []


@pytest.mark.asyncio
async def test_find_backlinks_empty_space_returns_empty_list(
    tmp_path: Path,
) -> None:
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "find_backlinks", {"target": "anything"}
        )

    assert result.is_error is False
    assert _entries(result) == []


@pytest.mark.asyncio
async def test_find_backlinks_walks_multiple_pages(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "Daily/2026-01-05.md",
        "Pre-market notes\nSee [[Projects/Foo]]\n",
    )
    _write(
        tmp_path,
        "Projects/Bar.md",
        "Body\nReference: [[Projects/Foo]]\n",
    )
    _write(
        tmp_path,
        "index.md",
        "Top-level\n[[Projects/Foo]] somewhere\n",
    )
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "find_backlinks", {"target": "Projects/Foo"}
        )

    assert result.is_error is False
    entries = _entries(result)
    assert len(entries) == 3
    files = sorted(e["file"] for e in entries)
    assert files == [
        "Daily/2026-01-05.md",
        "Projects/Bar.md",
        "index.md",
    ]


@pytest.mark.asyncio
async def test_find_backlinks_skips_hidden_directories(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "visible.md", "See [[Projects/Foo]]\n")
    _write(tmp_path, ".cache/notes.md", "Should be skipped [[Projects/Foo]]\n")
    _write(tmp_path, ".git/index.md", "Should be skipped [[Projects/Foo]]\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "find_backlinks", {"target": "Projects/Foo"}
        )

    assert result.is_error is False
    entries = _entries(result)
    assert len(entries) == 1
    assert entries[0]["file"] == "visible.md"


@pytest.mark.asyncio
async def test_find_backlinks_unreadable_page_is_skipped_silently(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "visible.md", "See [[Projects/Foo]]\n")
    bad = tmp_path / "binary.md"
    bad.write_bytes(b"\xff\xfe not utf-8 [[Projects/Foo]] here")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "find_backlinks", {"target": "Projects/Foo"}
        )

    assert result.is_error is False
    entries = _entries(result)
    assert len(entries) == 1
    assert entries[0]["file"] == "visible.md"


@pytest.mark.asyncio
async def test_find_backlinks_line_numbers_are_one_indexed(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "linker.md",
        "Line 1\nLine 2\nLine 3 [[Projects/Foo]]\n",
    )
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "find_backlinks", {"target": "Projects/Foo"}
        )

    assert result.is_error is False
    entries = _entries(result)
    assert entries[0]["line"] == 3


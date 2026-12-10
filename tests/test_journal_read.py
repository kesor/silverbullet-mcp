from __future__ import annotations

import datetime as _dt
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


def _text(result) -> str:
    return "".join(
        block.text for block in result.content if getattr(block, "type", None) == "text"
    )


def _write(tmp: Path, name: str, body: str) -> None:
    path = tmp / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


@pytest.mark.asyncio
async def test_journal_histogram_empty_space_returns_empty(tmp_path: Path) -> None:
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("journal_histogram", {})
    assert result.is_error is False
    assert _payload(result) == {}


@pytest.mark.asyncio
async def test_journal_histogram_buckets_by_filename_date(tmp_path: Path) -> None:
    _write(tmp_path, "Daily/2026-01-05.md", "# jan")
    _write(tmp_path, "Daily/2026-01-09.md", "# jan")
    _write(tmp_path, "Daily/2026-02-01.md", "# feb")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("journal_histogram", {})
    assert _payload(result) == {
        "2026-01": 2, "2026-02": 1
    }


@pytest.mark.asyncio
async def test_journal_histogram_falls_back_to_mtime_for_undated_files(
    tmp_path: Path,
) -> None:
    nondated = tmp_path / "ideas/random-note.md"
    nondated.parent.mkdir(parents=True, exist_ok=True)
    nondated.write_text("# note", encoding="utf-8")
    ts = _dt.datetime(2025, 7, 14, 12, 0, 0, tzinfo=_dt.timezone.utc)
    ns = int(ts.timestamp() * 1_000_000_000)
    import os

    os.utime(nondated, ns=(ns, ns))
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("journal_histogram", {})
    assert _payload(result) == {"2025-07": 1}


@pytest.mark.asyncio
async def test_journal_histogram_prefix_filters_to_subtree(tmp_path: Path) -> None:
    _write(tmp_path, "Daily/2026-01-05.md", "# jan")
    _write(tmp_path, "Daily/2026-02-01.md", "# feb")
    _write(tmp_path, "Areas/Daily Notes.md", "# other daily")
    _write(tmp_path, "Library/static.md", "# static")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "journal_histogram", {"prefix": "Daily"}
        )
    sc = _payload(result)
    assert sc["2026-01"] == 1
    assert sc["2026-02"] == 1
    assert sum(sc.values()) == 3


@pytest.mark.asyncio
async def test_journal_histogram_skips_hidden_directories(tmp_path: Path) -> None:
    _write(tmp_path, "Daily/2026-01-05.md", "# visible")
    _write(tmp_path, ".git/HEAD.md", "# git noise")
    _write(tmp_path, ".cache/index.md", "# cache noise")
    _write(tmp_path, ".ssh/config.md", "# ssh noise")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("journal_histogram", {})
    assert _payload(result) == {"2026-01": 1}


@pytest.mark.asyncio
async def test_journal_histogram_rejects_dot_dot_prefix(tmp_path: Path) -> None:
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "journal_histogram", {"prefix": "../etc"}
        )
    assert result.is_error is True
    assert ".." in _text(result)


@pytest.mark.asyncio
async def test_journal_histogram_rejects_absolute_prefix(tmp_path: Path) -> None:
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "journal_histogram", {"prefix": "/etc"}
        )
    assert result.is_error is True
    assert "/" in _text(result)


@pytest.mark.asyncio
async def test_tag_summary_empty_space_returns_empty(tmp_path: Path) -> None:
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("tag_summary", {})
    assert _payload(result) == {}


@pytest.mark.asyncio
async def test_tag_summary_counts_scalar_and_list_tags(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "a.md",
        "---\ntags: book-review\n---\n\nbody\n",
    )
    _write(
        tmp_path,
        "b.md",
        "---\ntags:\n  - daily-journal\n  - work\n---\n\nbody\n",
    )
    _write(
        tmp_path,
        "c.md",
        "---\ntags:\n  - work\n  - meta\n---\n\nbody\n",
    )
    _write(tmp_path, "d.md", "no frontmatter here\n")
    _write(
        tmp_path,
        "e.md",
        "---\ntags: 'meta'\n---\n\nbody\n",
    )
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("tag_summary", {})
    assert _payload(result) == {
        "work": 2, "meta": 2, "book-review": 1, "daily-journal": 1
    }


@pytest.mark.asyncio
async def test_tag_summary_preserves_case(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "---\ntags: daily\n---\n\nbody\n")
    _write(tmp_path, "b.md", "---\ntags: Daily\n---\n\nbody\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("tag_summary", {})
    assert _payload(result) == {"daily": 1, "Daily": 1}


@pytest.mark.asyncio
async def test_tag_summary_strips_surrounding_quotes(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", '---\ntags: "meta"\n---\n\nbody\n')
    _write(tmp_path, "b.md", "---\ntags: 'meta'\n---\n\nbody\n")
    _write(tmp_path, "c.md", "---\ntags: meta\n---\n\nbody\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("tag_summary", {})
    assert _payload(result) == {"meta": 3}


@pytest.mark.asyncio
async def test_tag_summary_handles_malformed_frontmatter(tmp_path: Path) -> None:
    _write(tmp_path, "broken.md", "---\ntags: foo\n# never closes\n")
    _write(tmp_path, "good.md", "---\ntags: real\n---\n\nbody\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("tag_summary", {})
    assert _payload(result) == {"real": 1}


@pytest.mark.asyncio
async def test_tag_summary_prefix_filters_to_subtree(tmp_path: Path) -> None:
    _write(tmp_path, "Areas/Contacts/a.md", "---\ntags: contact\n---\n\n")
    _write(tmp_path, "Areas/Books/b.md", "---\ntags: book-review\n---\n\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("tag_summary", {"prefix": "Contacts"})
    assert _payload(result) == {"contact": 1}


@pytest.mark.asyncio
async def test_recent_pages_empty_space_returns_empty(tmp_path: Path) -> None:
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("recent_pages", {})
    assert _payload(result) == {"result": []}


@pytest.mark.asyncio
async def test_recent_pages_returns_newest_first(tmp_path: Path) -> None:
    import os

    base = _dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=_dt.timezone.utc)
    for offset, name in enumerate(["a.md", "b.md", "c.md"]):
        path = tmp_path / name
        path.write_text("# body", encoding="utf-8")
        ts = base + _dt.timedelta(hours=offset)
        ns = int(ts.timestamp() * 1_000_000_000)
        os.utime(path, ns=(ns, ns))
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("recent_pages", {})
    names = [row["name"] for row in _payload(result)["result"]]
    assert names == ["c.md", "b.md", "a.md"]


@pytest.mark.asyncio
async def test_recent_pages_truncates_to_limit(tmp_path: Path) -> None:
    import os

    base = _dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=_dt.timezone.utc)
    for offset, name in enumerate(["a.md", "b.md", "c.md"]):
        path = tmp_path / name
        path.write_text("# body", encoding="utf-8")
        ts = base + _dt.timedelta(hours=offset)
        ns = int(ts.timestamp() * 1_000_000_000)
        os.utime(path, ns=(ns, ns))
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("recent_pages", {"limit": 2})
        names = [row["name"] for row in _payload(result)["result"]]
        assert names == ["c.md", "b.md"]
        result = await client.call_tool("recent_pages", {"limit": 0})
        assert result.is_error is False
        assert _payload(result) == {"result": []}


@pytest.mark.asyncio
async def test_recent_pages_carries_name_mtime_iso_size_bytes(tmp_path: Path) -> None:
    path = tmp_path / "note.md"
    path.write_text("hello world", encoding="utf-8")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("recent_pages", {})
    [row] = _payload(result)["result"]
    assert row["name"] == "note.md"
    assert row["size_bytes"] == len("hello world")
    assert isinstance(row["mtime_iso"], str)
    assert row["mtime_iso"].endswith("+00:00")


@pytest.mark.asyncio
async def test_recent_pages_prefix_filters_to_subtree(tmp_path: Path) -> None:
    import os

    base = _dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=_dt.timezone.utc)
    for offset, rel in enumerate(
        ["Daily/2026-01-05.md", "Daily/2026-01-06.md", "Library/static.md"]
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# body", encoding="utf-8")
        ts = base + _dt.timedelta(hours=offset)
        ns = int(ts.timestamp() * 1_000_000_000)
        os.utime(path, ns=(ns, ns))
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("recent_pages", {"prefix": "Daily"})
    names = [row["name"] for row in _payload(result)["result"]]
    assert names == ["Daily/2026-01-06.md", "Daily/2026-01-05.md"]


@pytest.mark.asyncio
async def test_recent_pages_skips_hidden_directories(tmp_path: Path) -> None:
    visible = tmp_path / "Daily/2026-01-05.md"
    visible.parent.mkdir(parents=True, exist_ok=True)
    visible.write_text("# visible", encoding="utf-8")
    noise = tmp_path / ".git/HEAD.md"
    noise.parent.mkdir(parents=True, exist_ok=True)
    noise.write_text("# noise", encoding="utf-8")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("recent_pages", {})
    names = [row["name"] for row in _payload(result)["result"]]
    assert names == ["Daily/2026-01-05.md"]


from __future__ import annotations

from pathlib import Path

import httpx2 as httpx
import pytest
from mcp.client import Client

import mcp_silverbullet.journal as journal_mod
from mcp_silverbullet.journal import JournalConfig
from mcp_silverbullet.sb_client import SBClient
from mcp_silverbullet.server import build_mcp
from tool_results import payload as _payload


TOKEN = "test-secret-do-not-use-in-prod"
RESOURCE_URL = "http://bridge.test/mcp"


@pytest.fixture
def force_python_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(journal_mod, "_RG_BIN", "")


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


def _names(result) -> list[str]:
    return [row["name"] for row in _payload(result)["result"]]


@pytest.mark.asyncio
async def test_pages_touching_topic_rejects_empty_query(
    tmp_path: Path, force_python_path: None
) -> None:
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("pages_touching_topic", {"query": ""})
    assert result.is_error is True
    assert "empty" in result.content[0].text.lower()


@pytest.mark.asyncio
async def test_pages_touching_topic_rejects_whitespace_only_query(
    tmp_path: Path, force_python_path: None
) -> None:
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "   \n\t  "}
        )
    assert result.is_error is True
    assert "empty" in result.content[0].text.lower()


@pytest.mark.asyncio
async def test_pages_touching_topic_rejects_dot_dot_prefix(
    tmp_path: Path, force_python_path: None
) -> None:
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic",
            {"query": "anything", "prefix": "../etc"},
        )
    assert result.is_error is True
    assert ".." in result.content[0].text


@pytest.mark.asyncio
async def test_pages_touching_topic_rejects_absolute_prefix(
    tmp_path: Path, force_python_path: None
) -> None:
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic",
            {"query": "anything", "prefix": "/etc"},
        )
    assert result.is_error is True
    assert "/" in result.content[0].text


@pytest.mark.asyncio
async def test_pages_touching_topic_empty_space_returns_empty(
    tmp_path: Path, force_python_path: None
) -> None:
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "anything"}
        )
    assert result.is_error is False
    assert _payload(result) == {"result": []}


@pytest.mark.asyncio
async def test_pages_touching_topic_no_match_returns_empty(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "a.md", "alpha\n")
    _write(tmp_path, "b.md", "beta\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "zzz"}
        )
    assert _payload(result) == {"result": []}


@pytest.mark.asyncio
async def test_pages_touching_topic_matches_name_only(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "alpha-notes.md", "Body about something else entirely.\n")
    _write(tmp_path, "beta.md", "Body with no occurrence of the query at all.\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "alpha"}
        )
    assert result.is_error is False
    payload = _payload(result)["result"]
    assert len(payload) == 1
    [row] = payload
    assert row["name"] == "alpha-notes.md"
    assert row["match"] == "name"
    assert row["snippet"] == "Body about something else entirely."


@pytest.mark.asyncio
async def test_pages_touching_topic_name_match_against_relative_path(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "Daily/2026-01-05.md", "Today I shipped something.\n")
    _write(tmp_path, "Library/static.md", "old reference page\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "Daily"}
        )
    payload = _payload(result)["result"]
    assert len(payload) == 1
    assert payload[0]["name"] == "Daily/2026-01-05.md"
    assert payload[0]["match"] == "name"


@pytest.mark.asyncio
async def test_pages_touching_topic_inverted_case_finds_daily_directory(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "Daily/2026-01-05.md", "Today I shipped something.\n")
    _write(tmp_path, "Daily/2026-02-09.md", "Other day's note.\n")
    _write(tmp_path, "Areas/Daily Notes.md", "no match at all in body\n")
    _write(tmp_path, "Library/daily-journal-aggregator.md", "the bridge parsed the daily dump\n")
    _write(tmp_path, "Library/static.md", "old reference page\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "DAILY"}
        )
    names = sorted(_names(result))
    assert names == [
        "Areas/Daily Notes.md",
        "Daily/2026-01-05.md",
        "Daily/2026-02-09.md",
        "Library/daily-journal-aggregator.md",
    ]
    kinds = {row["name"]: row["match"] for row in _payload(result)["result"]}
    assert kinds == {
        "Areas/Daily Notes.md": "name",
        "Daily/2026-01-05.md": "name",
        "Daily/2026-02-09.md": "name",
        "Library/daily-journal-aggregator.md": "both",
    }


@pytest.mark.asyncio
async def test_pages_touching_topic_matches_content_only(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "totally-unrelated.md", "The bridge shipped today.\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "bridge"}
        )
    payload = _payload(result)["result"]
    assert len(payload) == 1
    [row] = payload
    assert row["name"] == "totally-unrelated.md"
    assert row["match"] == "content"
    assert "bridge" in row["snippet"]


@pytest.mark.asyncio
async def test_pages_touching_topic_matches_both_name_and_content(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "bridge.md", "Today the bridge was first wired up.\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "bridge"}
        )
    payload = _payload(result)["result"]
    assert len(payload) == 1
    [row] = payload
    assert row["match"] == "both"
    assert "bridge" in row["snippet"]


@pytest.mark.asyncio
async def test_pages_touching_topic_snippet_short_line_returns_line_verbatim(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(
        tmp_path,
        "short.md",
        "Bridge shipped today; ceremony at 4pm.\n",
    )
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "shipped"}
        )
    [row] = _payload(result)["result"]
    assert row["snippet"] == "Bridge shipped today; ceremony at 4pm."
    assert "…" not in row["snippet"]


@pytest.mark.asyncio
async def test_pages_touching_topic_snippet_long_line_is_windowed_with_ellipses(
    tmp_path: Path, force_python_path: None
) -> None:
    long_line = (
        "lorem ipsum dolor sit amet consectetur adipiscing "
        "elit sed do eiusmod tempor incididunt ut labore et "
        "dolore magna aliqua ut enim ad minim veniam quis "
        "nostrud exercitation ullamco laboris nisi ut aliquip "
        "ex ea commodo consequat the KEYWORD here duis aute "
        "irure dolor in reprehenderit in voluptate velit esse"
    )
    assert len(long_line) > 80
    _write(tmp_path, "long.md", long_line + "\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "KEYWORD"}
        )
    [row] = _payload(result)["result"]
    snippet = row["snippet"]
    assert len(snippet) <= 80 + 4
    assert "KEYWORD" in snippet
    assert "…" in snippet


@pytest.mark.asyncio
async def test_pages_touching_topic_snippet_picks_correct_line(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(
        tmp_path,
        "many.md",
        (
            "first line, no match here\n"
            "second line, also no match\n"
            "third line, finally has the marker token\n"
            "fourth line\n"
        ),
    )
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "marker"}
        )
    [row] = _payload(result)["result"]
    assert row["snippet"] == "third line, finally has the marker token"


@pytest.mark.asyncio
async def test_pages_touching_topic_body_excerpt_strips_frontmatter(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(
        tmp_path,
        "fronmatter-name.md",
        "---\ntags: meta\nauthor: anon\n---\n\nActual content here.\n",
    )
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic",
            {"query": "fronmatter"},
        )
    [row] = _payload(result)["result"]
    assert row["match"] == "name"
    assert row["snippet"] == "Actual content here."


@pytest.mark.asyncio
async def test_pages_touching_topic_results_sorted_by_name(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "zeta.md", "alpha\n")
    _write(tmp_path, "alpha.md", "alpha\n")
    _write(tmp_path, "mike.md", "alpha\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "alpha"}
        )
    assert _names(result) == ["alpha.md", "mike.md", "zeta.md"]


@pytest.mark.asyncio
async def test_pages_touching_topic_prefix_filters_to_subtree(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "Daily/2026-01-05.md", "bridge was wired\n")
    _write(tmp_path, "Areas/Contacts/c.md", "bridge mentioned\n")
    _write(tmp_path, "Library/static.md", "no mention here\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic",
            {"query": "bridge", "prefix": "Areas"},
        )
    payload = _payload(result)["result"]
    assert [row["name"] for row in payload] == ["Areas/Contacts/c.md"]


@pytest.mark.asyncio
async def test_pages_touching_topic_skips_hidden_directories(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "Daily/2026-01-05.md", "bridge\n")
    _write(tmp_path, ".git/HEAD.md", "bridge in a hidden dir\n")
    _write(tmp_path, ".cache/index.md", "another bridge\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "bridge"}
        )
    payload = _payload(result)["result"]
    assert [row["name"] for row in payload] == ["Daily/2026-01-05.md"]


@pytest.mark.asyncio
async def test_pages_touching_topic_treats_query_as_literal_substring(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "a.md", "the pattern .* matches everything\n")
    _write(tmp_path, "b.md", "body mentions a period and a star like this: .* literally\n")
    _write(tmp_path, "c.md", "no special chars here\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": ".*"}
        )
    payload = _payload(result)["result"]
    assert sorted(row["name"] for row in payload) == ["a.md", "b.md"]


@pytest.mark.asyncio
async def test_pages_touching_topic_collapses_query_whitespace(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "a.md", "the bridge is up\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "  the\tbridge\nis "}
        )
    [row] = _payload(result)["result"]
    assert row["name"] == "a.md"


@pytest.mark.asyncio
async def test_pages_touching_topic_uses_rg_when_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rg = shutil_which("rg")
    if rg is None:
        pytest.skip("rg not on PATH in this test env")
    monkeypatch.setattr(journal_mod, "_RG_BIN", rg)
    _write(tmp_path, "Daily/2026-01-05.md", "the bridge is up\n")
    _write(tmp_path, "Library/static.md", "no match here\n")
    _write(tmp_path, "Areas/Notes.md", "bridge also mentioned\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "bridge"}
        )
    payload = _payload(result)["result"]
    assert sorted(row["name"] for row in payload) == [
        "Areas/Notes.md",
        "Daily/2026-01-05.md",
    ]
    for row in payload:
        assert "snippet" in row


def shutil_which(name: str) -> str | None:
    import shutil

    return shutil.which(name)


@pytest.mark.asyncio
async def test_pages_touching_topic_falls_back_when_rg_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rg = shutil_which("rg")
    if rg is None:
        pytest.skip("rg not on PATH in this test env")
    monkeypatch.setattr(journal_mod, "_RG_BIN", rg)

    import subprocess as _sp

    def _raise_timeout(*args, **kwargs):
        raise _sp.TimeoutExpired(cmd=args[0] if args else "rg", timeout=0.001)

    monkeypatch.setattr(journal_mod.subprocess, "run", _raise_timeout)
    _write(tmp_path, "a.md", "bridge\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "bridge"}
        )
    [row] = _payload(result)["result"]
    assert row["name"] == "a.md"
    assert row["match"] == "content"


@pytest.mark.asyncio
async def test_pages_touching_topic_falls_back_when_rg_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rg = shutil_which("rg")
    if rg is None:
        pytest.skip("rg not on PATH in this test env")
    monkeypatch.setattr(journal_mod, "_RG_BIN", rg)

    import subprocess as _sp

    def _fake_run_fail(*args, **kwargs):
        return _sp.CompletedProcess(
            args=["rg"], returncode=2, stdout="", stderr="rg: boom"
        )

    monkeypatch.setattr(journal_mod.subprocess, "run", _fake_run_fail)
    _write(tmp_path, "a.md", "bridge\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "bridge"}
        )
    [row] = _payload(result)["result"]
    assert row["name"] == "a.md"


@pytest.mark.asyncio
async def test_pages_touching_topic_list_payload_is_wrapped(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "a.md", "bridge\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "bridge"}
        )
    payload = _payload(result)
    assert isinstance(payload, dict)
    assert list(payload.keys()) == ["result"]
    assert isinstance(payload["result"], list)
    row = payload["result"][0]
    assert set(row.keys()) == {"name", "match", "snippet"}
    assert row["match"] in {"name", "content", "both"}


@pytest.mark.asyncio
async def test_pages_touching_topic_skips_files_that_disappear_between_walk_and_read(
    tmp_path: Path, force_python_path: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, "a.md", "bridge\n")
    _write(tmp_path, "b.md", "bridge too\n")

    real_read = journal_mod._safe_read_body
    call_count = {"n": 0}

    def _read_once_then_fail(path: Path):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return None
        return real_read(path)

    monkeypatch.setattr(journal_mod, "_safe_read_body", _read_once_then_fail)
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "pages_touching_topic", {"query": "bridge"}
        )
    [row] = _payload(result)["result"]
    assert row["name"] in {"a.md", "b.md"}


@pytest.mark.asyncio
async def test_search_pages_returns_matches_with_default_limit(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "zeta.md", "bridge mentioned\n")
    _write(tmp_path, "alpha.md", "bridge too\n")
    _write(tmp_path, "mike.md", "bridge three\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("search_pages", {"query": "bridge"})
    assert result.is_error is False
    assert _names(result) == ["alpha.md", "mike.md", "zeta.md"]
    for row in _payload(result)["result"]:
        assert set(row.keys()) == {"name", "match", "snippet"}
        assert row["match"] == "content"


@pytest.mark.asyncio
async def test_search_pages_limit_truncates_after_sort(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "zeta.md", "bridge mentioned\n")
    _write(tmp_path, "alpha.md", "bridge too\n")
    _write(tmp_path, "mike.md", "bridge three\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "search_pages", {"query": "bridge", "limit": 2}
        )
    assert result.is_error is False
    assert _names(result) == ["alpha.md", "mike.md"]


@pytest.mark.asyncio
async def test_search_pages_limit_higher_than_match_count_returns_all(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "a.md", "bridge mentioned\n")
    _write(tmp_path, "b.md", "bridge too\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "search_pages", {"query": "bridge", "limit": 50}
        )
    assert result.is_error is False
    assert _names(result) == ["a.md", "b.md"]


@pytest.mark.asyncio
async def test_search_pages_limit_one_returns_first_match(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "zeta.md", "bridge mentioned\n")
    _write(tmp_path, "alpha.md", "bridge too\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "search_pages", {"query": "bridge", "limit": 1}
        )
    assert result.is_error is False
    [row] = _payload(result)["result"]
    assert row["name"] == "alpha.md"


@pytest.mark.asyncio
async def test_search_pages_rejects_empty_query(
    tmp_path: Path, force_python_path: None
) -> None:
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("search_pages", {"query": ""})
    assert result.is_error is True
    assert "empty" in result.content[0].text.lower()


@pytest.mark.asyncio
async def test_search_pages_rejects_whitespace_only_query(
    tmp_path: Path, force_python_path: None
) -> None:
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "search_pages", {"query": "   \n\t  "}
        )
    assert result.is_error is True
    assert "empty" in result.content[0].text.lower()


@pytest.mark.asyncio
async def test_search_pages_rejects_zero_limit(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "a.md", "bridge mentioned\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "search_pages", {"query": "bridge", "limit": 0}
        )
    assert result.is_error is True
    assert "limit" in result.content[0].text.lower()


@pytest.mark.asyncio
async def test_search_pages_rejects_negative_limit(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "a.md", "bridge mentioned\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "search_pages", {"query": "bridge", "limit": -5}
        )
    assert result.is_error is True
    assert "limit" in result.content[0].text.lower()


@pytest.mark.asyncio
async def test_search_pages_rejects_limit_over_hard_cap(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "a.md", "bridge mentioned\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "search_pages", {"query": "bridge", "limit": 9999}
        )
    assert result.is_error is True
    assert "100" in result.content[0].text
    assert "cap" in result.content[0].text.lower()


@pytest.mark.asyncio
async def test_search_pages_accepts_limit_at_hard_cap(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "a.md", "bridge mentioned\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "search_pages", {"query": "bridge", "limit": 100}
        )
    assert result.is_error is False
    assert len(_payload(result)["result"]) == 1


@pytest.mark.asyncio
async def test_search_pages_prefix_filters_to_subtree(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "Daily/2026-01-05.md", "bridge mentioned\n")
    _write(tmp_path, "Areas/contacts.md", "bridge too\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "search_pages", {"query": "bridge", "prefix": "Areas"}
        )
    assert _names(result) == ["Areas/contacts.md"]


@pytest.mark.asyncio
async def test_search_pages_rejects_dot_dot_prefix(
    tmp_path: Path, force_python_path: None
) -> None:
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "search_pages", {"query": "anything", "prefix": "../etc"}
        )
    assert result.is_error is True
    assert ".." in result.content[0].text


@pytest.mark.asyncio
async def test_search_pages_no_match_returns_empty(
    tmp_path: Path, force_python_path: None
) -> None:
    _write(tmp_path, "a.md", "alpha\n")
    _write(tmp_path, "b.md", "beta\n")
    server = _build(tmp_path)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("search_pages", {"query": "zzz"})
    assert result.is_error is False
    assert _payload(result) == {"result": []}


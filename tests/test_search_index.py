"""The index search tool talks to SilverBullet's own search API."""

import httpx2 as httpx
import pytest
from mcp.client import Client

from mcp_silverbullet.sb_client import SBClient
from mcp_silverbullet.server import build_mcp

RESULT = {
    "items": [
        {
            "page": "Areas/Archive",
            "pos": 10,
            "line": 4,
            "heading": "Notes",
            "excerpt": "an archived note",
            "highlights": [[3, 11]],
        },
        {"page": "Deep Dive.shortlist.md", "pos": 0, "line": 1, "excerpt": "x", "highlights": []},
    ],
    "total": 2,
    "partial": False,
}


class FakeIndex:
    def __init__(self, body=None, status: int = 200) -> None:
        self.requests: list[tuple[str, dict]] = []
        self.body = body if body is not None else RESULT
        self.status = status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.url.path, __import__("json").loads(request.content)))
        return httpx.Response(self.status, json=self.body)


def _server(fake: FakeIndex):
    sb = SBClient.__new__(SBClient)
    sb._client = httpx.AsyncClient(
        base_url="http://sb.test", transport=httpx.MockTransport(fake)
    )
    return build_mcp(sb, token="t", resource_url="http://b/mcp")


async def _call(fake: FakeIndex, args: dict):
    async with Client(_server(fake), raise_exceptions=True) as client:
        result = await client.call_tool("search_index", args)
    text = "".join(b.text for b in result.content if b.type == "text")
    if result.is_error:
        return True, text
    return False, __import__("json").loads(text)


@pytest.mark.asyncio
async def test_search_posts_the_query_and_names_pages_for_read_page() -> None:
    fake = FakeIndex()
    error, out = await _call(fake, {"query": "archived", "limit": 5})
    assert not error
    assert fake.requests == [("/.search/query", {"query": "archived", "mode": "words", "limit": 5})]
    # Every page name gets the suffix read_page expects, and an already
    # suffixed name is left alone.
    assert [item["page"] for item in out["items"]] == [
        "Areas/Archive.md",
        "Deep Dive.shortlist.md",
    ]
    assert out["total"] == 2 and out["partial"] is False
    assert "notice" not in out


@pytest.mark.asyncio
async def test_search_surfaces_a_server_notice() -> None:
    body = dict(RESULT, partial=True, notice="Semantic search isn't available right now")
    error, out = await _call(FakeIndex(body), {"query": "x", "mode": "natural"})
    assert not error
    assert out["partial"] is True and out["notice"].startswith("Semantic")


@pytest.mark.asyncio
async def test_search_rejects_a_bad_mode_before_the_round_trip() -> None:
    fake = FakeIndex()
    error, text = await _call(fake, {"query": "x", "mode": "regex"})
    assert error and "mode must be one of" in text
    assert fake.requests == []


@pytest.mark.asyncio
async def test_search_reports_a_server_error() -> None:
    fake = FakeIndex({}, status=500)
    error, text = await _call(fake, {"query": "x"})
    assert error and "silverbullet error: 500" in text

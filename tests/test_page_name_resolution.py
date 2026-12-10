"""Page-name resolution between the bridge and a resolving SilverBullet.

A SilverBullet carrying ``page-name-resolution.patch`` reads ``/.fs/{path}``
as a page name when the request sends ``X-Resolve-Page-Names: 1``: a path
that does not exist and does not end in ``.md`` becomes ``<path>.md``, and
the response reports the path it used in ``X-Resolved-Path``. These tests
run the bridge against a fake server built to that contract, so the
bridge's half — which names it sends, what it does with the answer, and
what a stock server still gets — is covered without a real SilverBullet.
"""

from __future__ import annotations

import urllib.parse

import httpx2 as httpx
import pytest
from mcp.client import Client

from mcp_silverbullet.sb_client import SBClient
from mcp_silverbullet.server import build_mcp
from tool_results import payload as _payload


TOKEN = "test-secret-do-not-use-in-prod"
RESOURCE_URL = "http://bridge.test/mcp"


class FakeSpace:
    """A SilverBullet space behind ``/.fs``, with the patch's resolution rule."""

    def __init__(self, files: dict[str, str]) -> None:
        self.files = dict(files)
        self.requests: list[tuple[str, str]] = []
        self.resolve_requests: list[bool] = []

    def resolve(self, path: str) -> str:
        if not path or path.endswith("/") or path.endswith(".md"):
            return path
        if path in self.files:
            return path
        return path + ".md"

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = urllib.parse.unquote(request.url.path)
        if path == "/.fs":
            rows = [
                {"name": name, "size": len(body), "lastModified": 1, "created": 1}
                for name, body in sorted(self.files.items())
            ]
            return httpx.Response(200, json=rows)
        assert path.startswith("/.fs/"), path
        name = path[len("/.fs/") :]
        self.requests.append((request.method, name))
        resolving = request.headers.get("X-Resolve-Page-Names") == "1"
        self.resolve_requests.append(resolving)
        resolved = self.resolve(name) if resolving else name
        headers = {"X-Resolved-Path": urllib.parse.quote(resolved)}
        if request.method == "GET":
            if resolved in self.files:
                return httpx.Response(
                    200, text=self.files[resolved], headers=headers
                )
            return httpx.Response(404, headers=headers)
        if request.method == "PUT":
            if request.headers.get("If-None-Match") and resolved in self.files:
                return httpx.Response(412, headers=headers)
            self.files[resolved] = request.content.decode("utf-8")
            return httpx.Response(200, headers={**headers, "ETag": '"v1"'})
        if request.method == "DELETE":
            if resolved not in self.files:
                return httpx.Response(404, headers=headers)
            del self.files[resolved]
            return httpx.Response(200, headers={**headers, "ETag": '"v1"'})
        return httpx.Response(405)


def _build(space: FakeSpace):
    sb = SBClient.__new__(SBClient)
    sb._resolves_page_names = False
    sb._client = httpx.AsyncClient(
        base_url="http://sb.test",
        transport=httpx.MockTransport(space.handler),
    )
    return build_mcp(sb, token=TOKEN, resource_url=RESOURCE_URL)


async def _call(space: FakeSpace, tool: str, args: dict[str, object]):
    server = _build(space)
    async with Client(server, raise_exceptions=True) as client:
        return await client.call_tool(tool, args)


@pytest.mark.asyncio
async def test_read_page_lets_the_server_resolve_the_name() -> None:
    """``Foo`` reaches ``Foo.md``, and the bridge stops guessing the suffix.

    The first call still carries ``.md``, because the client has not seen
    the server resolve yet. The answer teaches it, and the second call
    sends the bare name.
    """
    space = FakeSpace({"Foo.md": "# body of Foo"})

    first = await _call(space, "read_page", {"name": "Foo"})
    assert first.is_error is False
    assert _payload(first)["body"] == "# body of Foo"
    assert _payload(first)["name_resolution"] == {
        "requested": "Foo",
        "resolved": "Foo.md",
        "suffix_added": ".md",
    }

    # From the second call on the request carries the caller's name.
    await _call(space, "read_page", {"name": "Bar"})
    assert space.requests[-1] == ("GET", "Bar")


@pytest.mark.asyncio
async def test_read_page_reaches_a_real_non_md_file() -> None:
    """A file named ``notes.txt`` opens under its own name.

    The pre-patch bridge always appended ``.md``, so this file was
    unreachable: ``notes.txt.md`` is not ``notes.txt``.
    """
    space = FakeSpace({"notes.txt": "plain text"})

    result = await _call(space, "read_page", {"name": "notes.txt"})
    assert result.is_error is False
    assert _payload(result)["body"] == "plain text"
    # Nothing was appended: the caller's name is the file's name.
    assert "name_resolution" not in _payload(result)
    assert space.requests[-1] == ("GET", "notes.txt")


@pytest.mark.asyncio
async def test_read_page_retries_the_bare_name_once() -> None:
    """The first request for a non-md name costs one 404, then succeeds."""
    space = FakeSpace({"notes.txt": "plain text"})

    await _call(space, "read_page", {"name": "notes.txt"})
    assert space.requests == [("GET", "notes.txt.md"), ("GET", "notes.txt")]


@pytest.mark.asyncio
async def test_write_page_creates_the_md_sibling_of_a_dotted_name() -> None:
    """``X.shortlist`` writes ``X.shortlist.md``, and the payload says so."""
    space = FakeSpace({})

    result = await _call(
        space, "write_page", {"name": "X.shortlist", "content": "body"}
    )
    assert result.is_error is False
    assert _payload(result)["name"] == "X.shortlist.md"
    assert space.files == {"X.shortlist.md": "body"}


@pytest.mark.asyncio
async def test_write_page_overwrites_the_resolved_page() -> None:
    """A write to ``Foo`` after the server resolved ``Foo.md`` hits that file."""
    space = FakeSpace({"Foo.md": "old"})

    await _call(space, "read_page", {"name": "Foo"})
    result = await _call(space, "write_page", {"name": "Foo", "content": "new"})

    assert result.is_error is False
    assert _payload(result)["name"] == "Foo.md"
    assert space.files == {"Foo.md": "new"}


@pytest.mark.asyncio
async def test_create_page_reports_the_resolved_name_on_collision() -> None:
    """``create_page("Foo")`` refuses when ``Foo.md`` exists."""
    space = FakeSpace({"Foo.md": "already here"})

    await _call(space, "read_page", {"name": "Foo"})
    result = await _call(space, "create_page", {"name": "Foo", "content": "x"})

    assert result.is_error is True
    assert "page already exists: Foo.md" in "".join(
        block.text for block in result.content
    )


@pytest.mark.asyncio
async def test_delete_page_removes_the_resolved_page() -> None:
    space = FakeSpace({"Foo.md": "body"})

    await _call(space, "read_page", {"name": "Foo"})
    result = await _call(space, "delete_page", {"name": "Foo"})

    assert result.is_error is False
    assert space.files == {}


@pytest.mark.asyncio
async def test_page_exists_follows_the_server_resolution() -> None:
    space = FakeSpace({"Foo.md": "body"})

    await _call(space, "read_page", {"name": "Foo"})
    present = await _call(space, "page_exists", {"name": "Foo"})
    missing = await _call(space, "page_exists", {"name": "Nope"})

    assert _payload(present) == {"result": True}
    assert _payload(missing) == {"result": False}


@pytest.mark.asyncio
async def test_every_page_request_asks_for_resolution() -> None:
    space = FakeSpace({"Foo.md": "body"})

    await _call(space, "read_page", {"name": "Foo"})
    await _call(space, "write_page", {"name": "Foo", "content": "x"})
    await _call(space, "delete_page", {"name": "Foo"})

    assert space.resolve_requests, "no page request sent the opt-in header"
    assert all(space.resolve_requests)


@pytest.mark.asyncio
async def test_stock_server_keeps_the_appended_suffix() -> None:
    """A server without the patch never resolves, so the bridge appends ``.md``."""
    space = FakeSpace({"Foo.md": "body"})

    def stock_handler(request: httpx.Request) -> httpx.Response:
        # A stock server answers exactly the path it was given.
        response = space.handler(request)
        response.headers.pop("x-resolved-path", None)
        return response

    sb = SBClient.__new__(SBClient)
    sb._resolves_page_names = False
    sb._client = httpx.AsyncClient(
        base_url="http://sb.test",
        transport=httpx.MockTransport(stock_handler),
    )
    server = build_mcp(sb, token=TOKEN, resource_url=RESOURCE_URL)
    async with Client(server, raise_exceptions=True) as client:
        for _ in range(2):
            result = await client.call_tool("read_page", {"name": "Foo"})
            assert _payload(result)["body"] == "body"

    assert [name for _, name in space.requests] == ["Foo.md", "Foo.md"]

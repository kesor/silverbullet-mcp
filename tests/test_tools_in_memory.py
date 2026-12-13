from __future__ import annotations

import json
import time

import httpx2 as httpx
import pytest
from mcp.client import Client
from mcp.server.mcpserver.exceptions import ToolError

from mcp_silverbullet.sb_client import SBClient
from mcp_silverbullet.server import build_mcp
from tool_results import payload as _payload, strip_paging as _strip_paging


TOKEN = "test-secret-do-not-use-in-prod"
SB_URL = "http://sb.test"
RESOURCE_URL = "http://bridge.test/mcp"


def _build(handler, *, hydrate_etags: bool = False) -> MCPServer:
    transport = httpx.MockTransport(handler)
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
        list_pages_hydrate_etags=hydrate_etags,
    )


def _text(result) -> str:
    return "".join(
        block.text for block in result.content if getattr(block, "type", None) == "text"
    )


@pytest.fixture(autouse=True)
def _reset_contention_log():
    from mcp_silverbullet.server import _contention_log

    _contention_log.clear()
    yield
    _contention_log.clear()


@pytest.mark.asyncio
async def test_read_page_returns_ack_envelope_on_200() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/.fs/index.md"
        return httpx.Response(
            200,
            text="# hello",
            headers={
                "ETag": '"abc123"',
                "X-Last-Modified": "1700000000123",
                "X-Content-Length": "7",
            },
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "index.md"})

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "body": "# hello",
        "etag": '"abc123"',
        "size_bytes": 7,
        "last_modified_ms": 1700000000123,
    }


@pytest.mark.asyncio
async def test_read_page_ack_envelope_is_none_when_meta_stripped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="body")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "index.md"})

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "body": "body",
        "etag": None,
        "size_bytes": None,
        "last_modified_ms": None,
    }


@pytest.mark.asyncio
async def test_read_page_404_returns_tool_error_with_design_doc_wording() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "missing.md"})

    assert result.is_error is True
    assert _text(result) == "Error executing tool read_page: page not found: missing.md"


@pytest.mark.asyncio
async def test_read_page_5xx_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream gone")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "anything.md"})

    assert result.is_error is True
    assert _text(result) == "Error executing tool read_page: silverbullet error: 503"


@pytest.mark.asyncio
async def test_read_page_normalizes_bare_name_to_md() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/.fs/Foo.md"
        return httpx.Response(
            200,
            text="# body of Foo",
            headers={"X-Content-Length": "14"},
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "Foo"})

    assert result.is_error is False
    sc = _payload(result) or {}
    assert sc["body"] == "# body of Foo"
    assert sc["name_resolution"] == {
        "requested": "Foo",
        "resolved": "Foo.md",
        "suffix_added": ".md",
    }


@pytest.mark.asyncio
async def test_read_page_canonical_name_is_idempotent() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/.fs/Foo.md"
        return httpx.Response(
            200,
            text="# body of Foo",
            headers={"X-Content-Length": "14"},
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "Foo.md"})

    assert result.is_error is False
    sc = _payload(result) or {}
    assert sc["body"] == "# body of Foo"
    assert "name_resolution" not in sc


@pytest.mark.asyncio
async def test_read_page_dotted_name_gets_md_suffix() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/.fs/Foo.txt.md"
        return httpx.Response(
            200,
            text="plain text body",
            headers={"X-Content-Length": "16"},
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "Foo.txt"})

    assert result.is_error is False
    sc = _payload(result) or {}
    assert sc["body"] == "plain text body"
    assert sc["name_resolution"]["resolved"] == "Foo.txt.md"


@pytest.mark.asyncio
async def test_read_page_strips_whitespace() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/.fs/Foo.md"
        return httpx.Response(
            200,
            text="body",
            headers={"X-Content-Length": "4"},
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "  Foo  "})

    assert result.is_error is False
    sc = _payload(result) or {}
    assert sc["body"] == "body"
    assert sc["name_resolution"] == {
        "requested": "  Foo  ",
        "resolved": "Foo.md",
        "suffix_added": ".md",
    }


@pytest.mark.asyncio
async def test_read_page_normalizes_nested_path() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/.fs/Areas/Foo.md"
        return httpx.Response(
            200,
            text="body",
            headers={"X-Content-Length": "4"},
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "Areas/Foo"})

    assert result.is_error is False
    sc = _payload(result) or {}
    assert sc["body"] == "body"
    assert sc["name_resolution"] == {
        "requested": "Areas/Foo",
        "resolved": "Areas/Foo.md",
        "suffix_added": ".md",
    }


@pytest.mark.asyncio
async def test_page_exists_normalizes_bare_name() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/.fs/Foo.md"
        return httpx.Response(200, text="body")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("page_exists", {"name": "Foo"})

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {"result": True}


@pytest.mark.asyncio
async def test_write_page_creates_md_file_for_bare_name() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.url.path == "/.fs/Foo.md"
        return httpx.Response(
            200,
            headers={
                "ETag": '"v1"',
                "X-Created": "1700000000000",
                "X-Last-Modified": "1700000000000",
                "X-Content-Length": "5",
            },
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page", {"name": "Foo", "content": "hello"}
        )

    assert result.is_error is False
    sc = _payload(result) or {}
    assert sc["name"] == "Foo.md"
    assert sc["name_resolution"] == {
        "requested": "Foo",
        "resolved": "Foo.md",
        "suffix_added": ".md",
    }


@pytest.mark.asyncio
async def test_write_page_dotted_name_gets_md_suffix() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/.fs/Foo.txt.md"
        return httpx.Response(
            200,
            headers={
                "ETag": '"v1"',
                "X-Created": "1700000000000",
                "X-Last-Modified": "1700000000000",
                "X-Content-Length": "5",
            },
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page", {"name": "Foo.txt", "content": "hello"}
        )

    assert result.is_error is False
    sc = _payload(result) or {}
    assert sc["name"] == "Foo.txt.md"
    assert sc["name_resolution"]["suffix_added"] == ".md"


@pytest.mark.asyncio
async def test_move_page_normalizes_both_names() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert request.url.path == "/.fs/Foo.md"
            return httpx.Response(200, text="body of Foo")
        if request.method == "PUT":
            assert request.url.path == "/.fs/Bar.md"
            return httpx.Response(
                200,
                headers={
                    "ETag": '"v2"',
                    "X-Created": "1700000000000",
                    "X-Last-Modified": "1700000000000",
                    "X-Content-Length": "9",
                },
            )
        if request.method == "DELETE":
            assert request.url.path == "/.fs/Foo.md"
            return httpx.Response(200, headers={"ETag": '"v2"'})
        raise AssertionError(f"unexpected method {request.method}")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "move_page", {"rewrite_links": False, "name": "Foo", "new_name": "Bar"}
        )

    assert result.is_error is False
    sc = _payload(result) or {}
    assert sc["name"] == "Bar.md"
    assert sc["name_resolution"] == {
        "requested": "Foo",
        "resolved": "Foo.md",
        "suffix_added": ".md",
    }


@pytest.mark.asyncio
async def test_move_page_same_name_normalizes_both() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/.fs/Foo.md"
        return httpx.Response(
            200,
            text="body of Foo",
            headers={"X-Content-Length": "11"},
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "move_page", {"rewrite_links": False, "name": "Foo", "new_name": "Foo.md"}
        )

    assert result.is_error is False
    sc = _payload(result) or {}
    assert sc["name"] == "Foo.md"
    assert sc["name_resolution"] == {
        "requested": "Foo",
        "resolved": "Foo.md",
        "suffix_added": ".md",
    }


@pytest.mark.asyncio
async def test_list_tasks_normalizes_page_name() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/.fs/Areas/Foo.md"
        return httpx.Response(
            200,
            text="- [ ] todo with [[Pages/Hobbies]] ref\n",
            headers={"X-Content-Length": "38"},
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "list_tasks", {"page": "Areas/Foo"}
        )

    assert result.is_error is False
    rows = _payload(result)["result"]
    assert len(rows) == 1
    assert rows[0]["name"] == "Areas/Foo.md"


@pytest.mark.asyncio
async def test_check_task_normalizes_page_name() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert request.url.path == "/.fs/Foo.md"
            return httpx.Response(
                200,
                text="header\n- [ ] task [[Ref]] ref\n",
                headers={
                    "ETag": '"v2"',
                    "X-Content-Length": "26",
                },
            )
        if request.method == "PUT":
            assert request.url.path == "/.fs/Foo.md"
            return httpx.Response(
                200,
                headers={
                    "ETag": '"v2"',
                    "X-Created": "1700000000000",
                    "X-Last-Modified": "1700000000000",
                    "X-Content-Length": "26",
                },
            )
        raise AssertionError(f"unexpected method {request.method}")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "check_task", {"page": "Foo", "ref": "Ref"}
        )

    assert result.is_error is False
    sc = _payload(result) or {}
    assert sc["name"] == "Foo.md"
    assert sc["name_resolution"] == {
        "requested": "Foo",
        "resolved": "Foo.md",
        "suffix_added": ".md",
    }


@pytest.mark.asyncio
async def test_resource_template_normalizes_name() -> None:
    import json

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/.fs/Foo.md"
        return httpx.Response(
            200,
            text="# page body",
            headers={"X-Content-Length": "11"},
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.read_resource("silverbullet://page/Foo")

    assert len(result.contents) == 1
    content = result.contents[0]
    assert getattr(content, "mime_type", None) == "application/json"
    payload = json.loads(content.text)
    assert payload["body"] == "# page body"
    assert payload["name_resolution"] == {
        "requested": "Foo",
        "resolved": "Foo.md",
        "suffix_added": ".md",
    }


@pytest.mark.asyncio
async def test_diff_pages_normalizes_both_names() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.fs/Foo.md":
            return httpx.Response(200, text="alpha\n")
        if request.url.path == "/.fs/Bar.md":
            return httpx.Response(200, text="alpha\n")
        return httpx.Response(404, text="page not found")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "diff_pages", {"name": "Foo", "other_name": "Bar"}
        )

    assert result.is_error is False
    payload = _payload(result) or {}
    assert payload["name"]["name_resolution"] == {
        "requested": "Foo",
        "resolved": "Foo.md",
        "suffix_added": ".md",
    }
    assert payload["other"]["name_resolution"] == {
        "requested": "Bar",
        "resolved": "Bar.md",
        "suffix_added": ".md",
    }


@pytest.mark.asyncio
async def test_page_exists_returns_true_on_200() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/.fs/index.md"
        return httpx.Response(200, text="# body")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("page_exists", {"name": "index.md"})

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {"result": True}


@pytest.mark.asyncio
async def test_page_exists_returns_false_on_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("page_exists", {"name": "missing.md"})

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {"result": False}


@pytest.mark.asyncio
async def test_page_exists_5xx_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream gone")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("page_exists", {"name": "anything.md"})

    assert result.is_error is True
    assert _text(result) == "Error executing tool page_exists: silverbullet error: 503"


@pytest.mark.asyncio
async def test_page_exists_timeout_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("page_exists", {"name": "anything.md"})

    assert result.is_error is True
    assert _text(result) == "Error executing tool page_exists: silverbullet request timed out"


@pytest.mark.asyncio
async def test_page_exists_412_returns_precondition_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("page_exists", {"name": "index.md"})

    assert result.is_error is True
    assert (
        _text(result)
        == "Error executing tool page_exists: precondition failed; check if_match/if_none_match"
    )


@pytest.mark.asyncio
async def test_page_exists_does_not_materialize_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="# body that must not leak",
            headers={"ETag": '"abc"', "X-Content-Length": "27"},
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("page_exists", {"name": "index.md"})

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {"result": True}


@pytest.mark.asyncio
async def test_write_page_returns_ack_envelope_on_200() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "ETag": '"abc123"',
                "X-Last-Modified": "1700000000123",
                "X-Created": "1700000000000",
            },
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {"name": "index.md", "content": "# new body"},
        )

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "name": "index.md",
        "etag": '"abc123"',
        "size_bytes": 10,
        "last_modified_ms": 1700000000123,
        "created_ms": 1700000000000,
    }


@pytest.mark.asyncio
async def test_write_page_ack_envelope_is_none_when_meta_stripped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {"name": "index.md", "content": "# new body"},
        )

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "name": "index.md",
        "etag": None,
        "size_bytes": 10,
        "last_modified_ms": None,
        "created_ms": None,
    }


@pytest.mark.asyncio
async def test_write_page_forwards_if_match() -> None:
    seen_match: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            seen_match.append(request.headers.get("If-Match", ""))
            return httpx.Response(200, headers={"ETag": '"v1"'})
        return httpx.Response(200, headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {"name": "index.md", "content": "body", "if_match": '"v1"'},
        )

    assert result.is_error is False
    assert seen_match == ['"v1"']


@pytest.mark.asyncio
async def test_write_page_404_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page", {"name": "missing.md", "content": "body"}
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool write_page: page not found: missing.md"


@pytest.mark.asyncio
async def test_write_page_412_returns_tool_error_with_design_doc_wording() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {"name": "index.md", "content": "body", "if_match": "*"},
        )

    assert result.is_error is True
    text = _text(result)
    assert text.startswith(
        "Error executing tool write_page: precondition failed; check if_match/if_none_match"
    )
    assert 'read_page("index.md") for the current etag and re-issue' in text
    assert "[concurrent_edit_hint:" not in text


@pytest.mark.asyncio
async def test_write_page_413_returns_tool_error_with_4_mib_wording() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(413, text="body too large")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page", {"name": "index.md", "content": "x" * 1024}
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool write_page: body too large: limit is 4 MiB"


@pytest.mark.asyncio
async def test_write_page_5xx_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page", {"name": "index.md", "content": "body"}
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool write_page: silverbullet error: 502"


@pytest.mark.asyncio
async def test_delete_page_returns_ack_envelope_on_200() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/.fs/index.md"
        return httpx.Response(200, headers={"ETag": '"abc123"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("delete_page", {"name": "index.md"})

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "name": "index.md",
        "etag": '"abc123"',
        "size_bytes": None,
        "last_modified_ms": None,
        "created_ms": None,
    }


@pytest.mark.asyncio
async def test_delete_page_ack_envelope_when_etag_header_missing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("delete_page", {"name": "index.md"})

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "name": "index.md",
        "etag": None,
        "size_bytes": None,
        "last_modified_ms": None,
        "created_ms": None,
    }


@pytest.mark.asyncio
async def test_delete_page_forwards_if_match_star() -> None:
    seen_match: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_match.append(request.headers.get("If-Match", ""))
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "delete_page",
            {"name": "index.md", "if_match": "*"},
        )

    assert result.is_error is False
    assert seen_match == ["*"]


@pytest.mark.asyncio
async def test_delete_page_404_returns_tool_error_with_design_doc_wording() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("delete_page", {"name": "missing.md"})

    assert result.is_error is True
    assert _text(result) == "Error executing tool delete_page: page not found: missing.md"


@pytest.mark.asyncio
async def test_delete_page_412_with_if_match_star_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "delete_page", {"name": "missing.md", "if_match": "*"}
        )

    assert result.is_error is True
    text = _text(result)
    assert text.startswith(
        "Error executing tool delete_page: precondition failed; check if_match/if_none_match"
    )
    assert 'read_page("missing.md") for the current etag and re-issue' in text
    assert "[concurrent_edit_hint:" not in text


@pytest.mark.asyncio
async def test_delete_page_412_with_stale_if_match_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "delete_page",
            {"name": "index.md", "if_match": '"stale"'},
        )

    assert result.is_error is True
    text = _text(result)
    assert text.startswith(
        "Error executing tool delete_page: precondition failed; check if_match/if_none_match"
    )
    assert 'read_page("index.md") for the current etag and re-issue' in text
    assert "[concurrent_edit_hint:" not in text


@pytest.mark.asyncio
async def test_delete_page_5xx_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("delete_page", {"name": "anything.md"})

    assert result.is_error is True
    assert _text(result) == "Error executing tool delete_page: silverbullet error: 502"


@pytest.mark.asyncio
async def test_append_to_page_returns_ack_envelope_on_200() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            calls.append(("GET", request.url.path))
            return httpx.Response(200, text="hello\n")
        calls.append(("PUT", request.url.path))
        assert request.content == b"hello\nworld"
        return httpx.Response(
            200,
            headers={
                "ETag": '"v2"',
                "X-Last-Modified": "1700000000123",
                "X-Created": "1700000000000",
            },
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "world"},
        )

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "name": "index.md",
        "etag": '"v2"',
        "size_bytes": 11,
        "last_modified_ms": 1700000000123,
        "created_ms": 1700000000000,
    }
    assert calls == [
        ("GET", "/.fs/index.md"),
        ("PUT", "/.fs/index.md"),
    ]


@pytest.mark.asyncio
async def test_append_to_page_separator_inserted_when_body_lacks_newline() -> None:
    seen_body: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="goodbye")
        seen_body.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "hello"},
        )

    assert seen_body == [b"goodbye\nhello"]


@pytest.mark.asyncio
async def test_append_to_page_no_extra_separator_when_body_ends_in_newline() -> None:
    seen_body: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello\n")
        seen_body.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "world"},
        )

    assert seen_body == [b"hello\nworld"]


@pytest.mark.asyncio
async def test_append_to_page_no_extra_separator_for_multiple_trailing_newlines() -> None:
    seen_body: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello\n\n")
        seen_body.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "world"},
        )

    assert seen_body == [b"hello\n\nworld"]


@pytest.mark.asyncio
async def test_append_to_page_works_on_empty_body() -> None:
    seen_body: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="")
        seen_body.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "hello"},
        )

    assert result.is_error is False
    assert seen_body == [b"hello"]


@pytest.mark.asyncio
async def test_append_to_page_text_with_leading_newline_does_not_double_separator() -> None:
    seen_body: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello")
        seen_body.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "\nworld"},
        )

    assert seen_body == [b"hello\n\nworld"]


@pytest.mark.asyncio
async def test_append_to_page_empty_text_returns_tool_error() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(200, text="hello")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": ""},
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool append_to_page: text must not be empty"
    assert calls == []


@pytest.mark.asyncio
async def test_append_to_page_forwards_if_match_to_write() -> None:
    seen_if_match: list[str] = []
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        seen_if_match.append(request.headers.get("If-Match", ""))
        if request.method == "GET":
            return httpx.Response(200, text="hello")
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "world", "if_match": '"v1"'},
        )

    assert calls[0] == "GET"
    assert calls[1] == "PUT"
    assert seen_if_match[0] == ""
    assert seen_if_match[1] == '"v1"'


@pytest.mark.asyncio
async def test_append_to_page_forwards_if_match_star() -> None:
    seen_if_match: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello")
        seen_if_match.append(request.headers.get("If-Match", ""))
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "world", "if_match": "*"},
        )

    assert seen_if_match == ["*"]


@pytest.mark.asyncio
async def test_append_to_page_404_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page", {"name": "missing.md", "text": "world"}
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool append_to_page: page not found: missing.md"


@pytest.mark.asyncio
async def test_append_to_page_412_returns_tool_error_with_design_doc_wording() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello")
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "world", "if_match": '"stale"'},
        )

    assert result.is_error is True
    text = _text(result)
    assert text.startswith(
        "Error executing tool append_to_page: precondition failed; check if_match/if_none_match"
    )
    assert 'read_page("index.md") for the current etag and re-issue' in text
    assert "[concurrent_edit_hint:" not in text


@pytest.mark.asyncio
async def test_append_to_page_413_returns_tool_error_with_4_mib_wording() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello")
        return httpx.Response(413, text="body too large")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page", {"name": "index.md", "text": "world"}
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool append_to_page: body too large: limit is 4 MiB"


@pytest.mark.asyncio
async def test_append_to_page_5xx_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello")
        return httpx.Response(502, text="bad gateway")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page", {"name": "index.md", "text": "world"}
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool append_to_page: silverbullet error: 502"


@pytest.mark.asyncio
async def test_append_to_page_ack_envelope_when_etag_header_missing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello\n")
        return httpx.Response(200)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page", {"name": "index.md", "text": "world"}
        )

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "name": "index.md",
        "etag": None,
        "size_bytes": 11,
        "last_modified_ms": None,
        "created_ms": None,
    }


@pytest.mark.asyncio
async def test_append_to_page_dry_run_returns_envelope_without_writing() -> None:
    writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello\n")
        writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "world", "dry_run": True},
        )

    assert result.is_error is False
    assert writes == []
    payload = _payload(result) or {}
    assert payload["dry_run"] is True
    assert payload["original"] == "hello\n"
    assert payload["patched"] == "hello\nworld"
    diff = payload["diff"]
    assert "--- original\n" in diff
    assert "+++ patched\n" in diff
    assert " hello\n" in diff
    assert "+world\n" in diff


@pytest.mark.asyncio
async def test_append_to_page_dry_run_inserts_separator_when_body_lacks_newline() -> None:
    writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="goodbye")
        writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "hello", "dry_run": True},
        )

    assert writes == []
    payload = _payload(result) or {}
    assert payload["original"] == "goodbye"
    assert payload["patched"] == "goodbye\nhello"


@pytest.mark.asyncio
async def test_append_to_page_dry_run_matching_if_match_succeeds() -> None:
    writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200, text="hello\n", headers={"ETag": '"v1"'}
            )
        writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {
                "name": "index.md",
                "text": "world",
                "if_match": '"v1"',
                "dry_run": True,
            },
        )

    assert result.is_error is False
    assert writes == []
    payload = _payload(result) or {}
    assert payload["dry_run"] is True
    assert payload["patched"] == "hello\nworld"


@pytest.mark.asyncio
async def test_append_to_page_dry_run_stale_if_match_raises_412_tool_error() -> None:
    writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200, text="hello\n", headers={"ETag": '"v1"'}
            )
        writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {
                "name": "index.md",
                "text": "world",
                "if_match": '"stale"',
                "dry_run": True,
            },
        )

    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool append_to_page: "
        "precondition failed; check if_match/if_none_match"
    )
    assert writes == []


@pytest.mark.asyncio
async def test_append_to_page_dry_run_star_if_match_404s_on_missing_page() -> None:
    writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(404, text="page not found")
        writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {
                "name": "missing.md",
                "text": "world",
                "if_match": "*",
                "dry_run": True,
            },
        )

    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool append_to_page: page not found: missing.md"
    )
    assert writes == []


@pytest.mark.asyncio
async def test_append_to_page_dry_run_empty_text_still_errors() -> None:
    writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello\n")
        writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "", "dry_run": True},
        )

    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool append_to_page: text must not be empty"
    )
    assert writes == []


@pytest.mark.asyncio
async def test_patch_page_lines_dry_run_returns_envelope_without_writing() -> None:
    writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a\nb\nc\nd")
        writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 2,
                "end_line": 3,
                "new_content": "B\nC",
                "dry_run": True,
            },
        )

    assert result.is_error is False
    assert writes == []
    payload = _payload(result) or {}
    assert payload["dry_run"] is True
    assert payload["original"] == "a\nb\nc\nd"
    assert payload["patched"] == "a\nB\nC\nd"
    assert "--- original" in payload["diff"]
    assert "+++ patched" in payload["diff"]
    assert "-b" in payload["diff"]
    assert "-c" in payload["diff"]
    assert "+B" in payload["diff"]
    assert "+C" in payload["diff"]


@pytest.mark.asyncio
async def test_patch_page_lines_dry_run_preserves_trailing_newline() -> None:
    writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a\nb\n")
        writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 2,
                "end_line": 2,
                "new_content": "X",
                "dry_run": True,
            },
        )

    assert writes == []
    payload = _payload(result) or {}
    assert payload["original"] == "a\nb\n"
    assert payload["patched"] == "a\nX\n"


@pytest.mark.asyncio
async def test_patch_page_lines_dry_run_stale_if_match_raises_412_tool_error() -> None:
    writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200, text="a\nb\nc", headers={"ETag": '"v1"'}
            )
        writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 1,
                "end_line": 1,
                "new_content": "A",
                "if_match": '"stale"',
                "dry_run": True,
            },
        )

    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool patch_page_lines: "
        "precondition failed; check if_match/if_none_match"
    )
    assert writes == []


@pytest.mark.asyncio
async def test_patch_page_lines_dry_run_out_of_bounds_still_errors() -> None:
    writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a\nb")
        writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 5,
                "end_line": 6,
                "new_content": "X",
                "dry_run": True,
            },
        )

    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool patch_page_lines: "
        "line range 5..6 out of bounds for page with 2 lines"
    )
    assert writes == []


@pytest.mark.asyncio
async def test_patch_page_replace_dry_run_returns_envelope_without_writing() -> None:
    writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello world")
        writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "world",
                "new_string": "SB",
                "dry_run": True,
            },
        )

    assert result.is_error is False
    assert writes == []
    payload = _payload(result) or {}
    assert payload["dry_run"] is True
    assert payload["original"] == "hello world"
    assert payload["patched"] == "hello SB"
    diff = payload["diff"]
    assert "-hello world\n" in diff
    assert "+hello SB\n" in diff


@pytest.mark.asyncio
async def test_patch_page_replace_dry_run_replace_all_does_not_write() -> None:
    writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="aXbXc")
        writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "X",
                "new_string": "Y",
                "replace_all": True,
                "dry_run": True,
            },
        )

    assert writes == []
    payload = _payload(result) or {}
    assert payload["patched"] == "aYbYc"


@pytest.mark.asyncio
async def test_patch_page_replace_dry_run_stale_if_match_raises_412_tool_error() -> None:
    writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200, text="hello world", headers={"ETag": '"v1"'}
            )
        writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "world",
                "new_string": "SB",
                "if_match": '"stale"',
                "dry_run": True,
            },
        )

    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool patch_page_replace: "
        "precondition failed; check if_match/if_none_match"
    )
    assert writes == []


@pytest.mark.asyncio
async def test_patch_page_replace_dry_run_find_not_found_still_errors() -> None:
    writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello world")
        writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "absent",
                "new_string": "X",
                "dry_run": True,
            },
        )

    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool patch_page_replace: find not found in body"
    )
    assert writes == []


@pytest.mark.asyncio
async def test_patch_page_replace_dry_run_multiple_matches_default_errors() -> None:
    writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="abc abc abc")
        writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "abc",
                "new_string": "X",
                "dry_run": True,
            },
        )

    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool patch_page_replace: "
        "find matched 3 times; pass replace_all=True or narrow find"
    )
    assert writes == []


@pytest.mark.asyncio
async def test_patch_page_replace_dry_run_no_change_diff_is_empty() -> None:
    writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello world")
        writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "world",
                "new_string": "world",
                "dry_run": True,
            },
        )

    assert result.is_error is False
    assert writes == []
    payload = _payload(result) or {}
    assert payload["original"] == "hello world"
    assert payload["patched"] == "hello world"
    assert payload["diff"] == ""


@pytest.mark.asyncio
async def test_patch_page_lines_returns_etag_on_200() -> None:
    seen_writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a\nb\nc\nd")
        seen_writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 2,
                "end_line": 3,
                "new_content": "B\nC",
            },
        )

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "name": "index.md",
        "etag": '"v2"',
        "size_bytes": 7,
        "last_modified_ms": None,
        "created_ms": None,
    }
    assert seen_writes == [b"a\nB\nC\nd"]


@pytest.mark.asyncio
async def test_patch_page_lines_replaces_first_n_lines() -> None:
    seen_writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a\nb\nc")
        seen_writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 1,
                "end_line": 2,
                "new_content": "A\nB",
            },
        )

    assert seen_writes == [b"A\nB\nc"]


@pytest.mark.asyncio
async def test_patch_page_lines_replaces_last_n_lines() -> None:
    seen_writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a\nb\nc\nd")
        seen_writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 3,
                "end_line": 4,
                "new_content": "C\nD",
            },
        )

    assert seen_writes == [b"a\nb\nC\nD"]


@pytest.mark.asyncio
async def test_patch_page_lines_replaces_entire_body() -> None:
    seen_writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a\nb\nc")
        seen_writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 1,
                "end_line": 3,
                "new_content": "x",
            },
        )

    assert seen_writes == [b"x"]


@pytest.mark.asyncio
async def test_patch_page_lines_empty_new_content_deletes_range() -> None:
    seen_writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a\nb\nc\nd")
        seen_writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 2,
                "end_line": 3,
                "new_content": "",
            },
        )

    assert seen_writes == [b"a\nd"]


@pytest.mark.asyncio
async def test_patch_page_lines_preserves_trailing_newline() -> None:
    seen_writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a\nb\n")
        seen_writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 2,
                "end_line": 2,
                "new_content": "X",
            },
        )

    assert seen_writes == [b"a\nX\n"]


@pytest.mark.asyncio
async def test_patch_page_lines_no_trailing_newline_added_if_body_lacks_one() -> None:
    seen_writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a\nb")
        seen_writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 2,
                "end_line": 2,
                "new_content": "X",
            },
        )

    assert seen_writes == [b"a\nX"]


@pytest.mark.asyncio
async def test_patch_page_lines_new_content_with_trailing_newline_does_not_double_up() -> None:
    seen_writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a\nb\n")
        seen_writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 2,
                "end_line": 2,
                "new_content": "X\n",
            },
        )

    assert seen_writes == [b"a\nX\n"]


@pytest.mark.asyncio
async def test_patch_page_lines_start_line_zero_returns_tool_error() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(200, text="a\nb")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 0,
                "end_line": 1,
                "new_content": "X",
            },
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool patch_page_lines: start_line must be >= 1, got 0"
    assert calls == []


@pytest.mark.asyncio
async def test_patch_page_lines_negative_start_line_returns_tool_error() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(200, text="a\nb")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": -1,
                "end_line": 1,
                "new_content": "X",
            },
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool patch_page_lines: start_line must be >= 1, got -1"
    assert calls == []


@pytest.mark.asyncio
async def test_patch_page_lines_end_line_less_than_start_line_returns_tool_error() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(200, text="a\nb\nc")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 3,
                "end_line": 2,
                "new_content": "X",
            },
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool patch_page_lines: end_line (2) must be >= start_line (3)"
    assert calls == []


@pytest.mark.asyncio
async def test_patch_page_lines_end_line_past_last_line_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a\nb\nc")
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 2,
                "end_line": 99,
                "new_content": "X",
            },
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool patch_page_lines: line range 2..99 out of bounds for page with 3 lines"


@pytest.mark.asyncio
async def test_patch_page_lines_patches_into_an_empty_page() -> None:
    seen_writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="")
        seen_writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 1,
                "end_line": 1,
                "new_content": "x",
            },
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool patch_page_lines: line range 1..1 out of bounds for page with 0 lines"
    assert seen_writes == []


@pytest.mark.asyncio
async def test_patch_page_lines_replaces_only_line_in_single_line_page() -> None:
    seen_writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a")
        seen_writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 1,
                "end_line": 1,
                "new_content": "X",
            },
        )

    assert seen_writes == [b"X"]


@pytest.mark.asyncio
async def test_patch_page_lines_handles_universal_newlines_in_body() -> None:
    seen_writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a\r\nb\r\nc")
        seen_writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 2,
                "end_line": 2,
                "new_content": "B",
            },
        )

    assert seen_writes == [b"a\r\nB\nc"]


@pytest.mark.asyncio
async def test_patch_page_lines_forwards_if_match_to_write() -> None:
    seen_if_match: list[str] = []
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        seen_if_match.append(request.headers.get("If-Match", ""))
        if request.method == "GET":
            return httpx.Response(200, text="a\nb")
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 1,
                "end_line": 1,
                "new_content": "A",
                "if_match": '"v1"',
            },
        )

    assert calls[0] == "GET"
    assert calls[1] == "PUT"
    assert seen_if_match[0] == ""
    assert seen_if_match[1] == '"v1"'


@pytest.mark.asyncio
async def test_patch_page_lines_stale_if_match_returns_412_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a\nb")
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 1,
                "end_line": 1,
                "new_content": "A",
                "if_match": '"stale"',
            },
        )

    assert result.is_error is True
    text = _text(result)
    assert text.startswith(
        "Error executing tool patch_page_lines: precondition failed; check if_match/if_none_match"
    )
    assert 'read_page("index.md") for the current etag and re-issue' in text
    assert "[concurrent_edit_hint:" not in text


@pytest.mark.asyncio
async def test_patch_page_lines_404_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_lines",
            {
                "name": "missing.md",
                "start_line": 1,
                "end_line": 1,
                "new_content": "X",
            },
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool patch_page_lines: page not found: missing.md"


@pytest.mark.asyncio
async def test_patch_page_lines_413_returns_tool_error_with_4_mib_wording() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a\nb")
        return httpx.Response(413, text="body too large")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 1,
                "end_line": 2,
                "new_content": "x" * 1024,
            },
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool patch_page_lines: body too large: limit is 4 MiB"


@pytest.mark.asyncio
async def test_patch_page_lines_5xx_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a\nb")
        return httpx.Response(502, text="bad gateway")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 1,
                "end_line": 1,
                "new_content": "A",
            },
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool patch_page_lines: silverbullet error: 502"


@pytest.mark.asyncio
async def test_patch_page_lines_ack_envelope_when_etag_header_missing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="a\nb")
        return httpx.Response(200)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 1,
                "end_line": 1,
                "new_content": "A",
            },
        )

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "name": "index.md",
        "etag": None,
        "size_bytes": 3,
        "last_modified_ms": None,
        "created_ms": None,
    }


@pytest.mark.asyncio
async def test_patch_page_replace_returns_etag_on_200() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            calls.append(("GET", request.url.path))
            return httpx.Response(200, text="hello world")
        calls.append(("PUT", request.url.path))
        assert request.content == b"hello SB"
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {"name": "index.md", "find": "world", "new_string": "SB"},
        )

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "name": "index.md",
        "etag": '"v2"',
        "size_bytes": 8,
        "last_modified_ms": None,
        "created_ms": None,
    }
    assert calls == [
        ("GET", "/.fs/index.md"),
        ("PUT", "/.fs/index.md"),
    ]


@pytest.mark.asyncio
async def test_patch_page_replace_default_replace_all_replaces_single_match() -> None:
    seen_writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello world")
        seen_writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "patch_page_replace",
            {"name": "index.md", "find": "world", "new_string": "SB"},
        )

    assert seen_writes == [b"hello SB"]


@pytest.mark.asyncio
async def test_patch_page_replace_multiple_matches_with_default_errors() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(200, text="foo foo foo")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {"name": "index.md", "find": "foo", "new_string": "FOO"},
        )

    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool patch_page_replace: "
        "find matched 3 times; pass replace_all=True or narrow find"
    )
    assert calls == ["GET"]


@pytest.mark.asyncio
async def test_patch_page_replace_multiple_matches_explicit_replace_all_false_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="foo foo")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "foo",
                "new_string": "FOO",
                "replace_all": False,
            },
        )

    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool patch_page_replace: "
        "find matched 2 times; pass replace_all=True or narrow find"
    )


@pytest.mark.asyncio
async def test_patch_page_replace_replace_all_true_replaces_every_match() -> None:
    seen_writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="foo bar foo bar foo")
        seen_writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "foo",
                "new_string": "FOO",
                "replace_all": True,
            },
        )

    assert result.is_error is False
    assert seen_writes == [b"FOO bar FOO bar FOO"]


@pytest.mark.asyncio
async def test_patch_page_replace_find_not_found_returns_tool_error() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(200, text="hello world")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "missing",
                "new_string": "X",
                "replace_all": True,
            },
        )

    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool patch_page_replace: find not found in body"
    )
    assert calls == ["GET"]


@pytest.mark.asyncio
async def test_patch_page_replace_empty_find_returns_tool_error() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(200, text="hello")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {"name": "index.md", "find": "", "new_string": "X"},
        )

    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool patch_page_replace: find must not be empty"
    )
    assert calls == []


@pytest.mark.asyncio
async def test_patch_page_replace_find_with_no_textual_overlap_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="abc")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "xyz",
                "new_string": "FOO",
                "replace_all": True,
            },
        )

    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool patch_page_replace: find not found in body"
    )


@pytest.mark.asyncio
async def test_patch_page_replace_treats_find_as_literal_not_regex() -> None:
    seen_writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="the \\d placeholder")
        seen_writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "\\d",
                "new_string": "X",
                "replace_all": True,
            },
        )

    assert seen_writes == [b"the X placeholder"]


@pytest.mark.asyncio
async def test_patch_page_replace_empty_new_string_deletes_occurrences() -> None:
    seen_writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="abcdefg")
        seen_writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "cd",
                "new_string": "",
            },
        )

    assert seen_writes == [b"abefg"]


@pytest.mark.asyncio
async def test_patch_page_replace_find_spanning_newlines_works() -> None:
    seen_writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="line 1\nline 2\nline 3")
        seen_writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "1\nline 2",
                "new_string": "X",
            },
        )

    assert seen_writes == [b"line X\nline 3"]


@pytest.mark.asyncio
async def test_patch_page_replace_forwards_if_match_to_write() -> None:
    seen_if_match: list[str] = []
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        seen_if_match.append(request.headers.get("If-Match", ""))
        if request.method == "GET":
            return httpx.Response(200, text="hello world")
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "world",
                "new_string": "SB",
                "if_match": '"v1"',
            },
        )

    assert calls[0] == "GET"
    assert calls[1] == "PUT"
    assert seen_if_match[0] == ""
    assert seen_if_match[1] == '"v1"'


@pytest.mark.asyncio
async def test_patch_page_replace_forwards_if_match_star() -> None:
    seen_if_match: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello world")
        seen_if_match.append(request.headers.get("If-Match", ""))
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "world",
                "new_string": "SB",
                "if_match": "*",
            },
        )

    assert seen_if_match == ["*"]


@pytest.mark.asyncio
async def test_patch_page_replace_stale_if_match_returns_412_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello world")
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "world",
                "new_string": "SB",
                "if_match": '"stale"',
            },
        )

    assert result.is_error is True
    text = _text(result)
    assert text.startswith(
        "Error executing tool patch_page_replace: "
        "precondition failed; check if_match/if_none_match"
    )
    assert 'read_page("index.md") for the current etag and re-issue' in text
    assert "[concurrent_edit_hint:" not in text


@pytest.mark.asyncio
async def test_patch_page_replace_404_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "missing.md",
                "find": "anything",
                "new_string": "X",
            },
        )

    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool patch_page_replace: page not found: missing.md"
    )


@pytest.mark.asyncio
async def test_patch_page_replace_413_returns_tool_error_with_4_mib_wording() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello world")
        return httpx.Response(413, text="body too large")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "world",
                "new_string": "X",
            },
        )

    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool patch_page_replace: body too large: limit is 4 MiB"
    )


@pytest.mark.asyncio
async def test_patch_page_replace_5xx_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello world")
        return httpx.Response(502, text="bad gateway")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "world",
                "new_string": "SB",
            },
        )

    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool patch_page_replace: silverbullet error: 502"
    )


@pytest.mark.asyncio
async def test_patch_page_replace_ack_envelope_when_etag_header_missing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello world")
        return httpx.Response(200)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "world",
                "new_string": "SB",
            },
        )

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "name": "index.md",
        "etag": None,
        "size_bytes": 8,
        "last_modified_ms": None,
        "created_ms": None,
    }


@pytest.mark.asyncio
async def test_list_pages_returns_file_metas_on_200() -> None:
    payload = [
        {"name": "index.md", "etag": '"a"', "size": 12},
        {"name": "page-2.md", "etag": None, "size": 7},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/.fs"
        return httpx.Response(200, content=__import__("json").dumps(payload).encode())

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_pages", {})

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "result": [
            {
                "name": "index.md",
                "etag": '"a"',
                "size_bytes": 12,
                "last_modified_ms": None,
                "created_ms": None,
            },
            {
                "name": "page-2.md",
                "etag": None,
                "size_bytes": 7,
                "last_modified_ms": None,
                "created_ms": None,
            },
        ]
    }


@pytest.mark.asyncio
async def test_list_pages_filters_by_prefix() -> None:
    payload = [
        {"name": "index.md", "etag": None, "size": 1},
        {"name": "journal/2026-01-01.md", "etag": None, "size": 2},
        {"name": "journal/2026-01-02.md", "etag": None, "size": 3},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=__import__("json").dumps(payload).encode())

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_pages", {"prefix": "journal/"})

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "result": [
            {
                "name": "journal/2026-01-01.md",
                "etag": None,
                "size_bytes": 2,
                "last_modified_ms": None,
                "created_ms": None,
            },
            {
                "name": "journal/2026-01-02.md",
                "etag": None,
                "size_bytes": 3,
                "last_modified_ms": None,
                "created_ms": None,
            },
        ]
    }


@pytest.mark.asyncio
async def test_list_pages_contains_filter() -> None:
    payload = [
        {"name": "index.md", "etag": None, "size": 1},
        {"name": "journal/2026-01-01.md", "etag": None, "size": 2},
        {"name": "trade-journal-2026-q1.md", "etag": None, "size": 3},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=__import__("json").dumps(payload).encode())

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_pages", {"contains": "journal"})

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "result": [
            {
                "name": "journal/2026-01-01.md",
                "etag": None,
                "size_bytes": 2,
                "last_modified_ms": None,
                "created_ms": None,
            },
            {
                "name": "trade-journal-2026-q1.md",
                "etag": None,
                "size_bytes": 3,
                "last_modified_ms": None,
                "created_ms": None,
            },
        ]
    }


@pytest.mark.asyncio
async def test_list_pages_prefix_and_contains_compose() -> None:
    payload = [
        {"name": "index.md", "etag": None, "size": 1},
        {"name": "journal/2026-01-01.md", "etag": None, "size": 2},
        {"name": "journal/2026-01-02.md", "etag": None, "size": 3},
        {"name": "trade-journal-2026-q1.md", "etag": None, "size": 4},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=__import__("json").dumps(payload).encode())

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "list_pages",
            {"prefix": "journal/", "contains": "2026"},
        )

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "result": [
            {
                "name": "journal/2026-01-01.md",
                "etag": None,
                "size_bytes": 2,
                "last_modified_ms": None,
                "created_ms": None,
            },
            {
                "name": "journal/2026-01-02.md",
                "etag": None,
                "size_bytes": 3,
                "last_modified_ms": None,
                "created_ms": None,
            },
        ]
    }


@pytest.mark.asyncio
async def test_list_pages_contains_empty_is_full_list() -> None:
    payload = [
        {"name": "index.md", "etag": None, "size": 1},
        {"name": "journal/2026-01-01.md", "etag": None, "size": 2},
        {"name": "trade-journal-2026-q1.md", "etag": None, "size": 3},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=__import__("json").dumps(payload).encode())

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_pages", {"contains": ""})

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "result": [
            {
                "name": "index.md",
                "etag": None,
                "size_bytes": 1,
                "last_modified_ms": None,
                "created_ms": None,
            },
            {
                "name": "journal/2026-01-01.md",
                "etag": None,
                "size_bytes": 2,
                "last_modified_ms": None,
                "created_ms": None,
            },
            {
                "name": "trade-journal-2026-q1.md",
                "etag": None,
                "size_bytes": 3,
                "last_modified_ms": None,
                "created_ms": None,
            },
        ]
    }


@pytest.mark.asyncio
async def test_list_pages_contains_runs_before_hydration() -> None:
    list_payload = [
        {"name": "index.md", "size": 1},
        {"name": "journal/2026-01-01.md", "size": 2},
        {"name": "trade-journal-2026-q1.md", "size": 3},
    ]

    per_page_etags = {
        "index.md": '"hydrated-index"',
        "journal/2026-01-01.md": '"hydrated-journal-2026-01-01"',
        "trade-journal-2026-q1.md": '"hydrated-trade-journal-2026-q1"',
    }

    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == "/.fs":
            return httpx.Response(
                200, content=__import__("json").dumps(list_payload).encode()
            )
        name = request.url.path[len("/.fs/"):]
        return httpx.Response(
            200,
            text="body",
            headers={"ETag": per_page_etags[name]},
        )

    server = _build(handler, hydrate_etags=True)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_pages", {"contains": "journal"})

    assert result.is_error is False
    assert seen == [
        ("GET", "/.fs"),
        ("GET", "/.fs/journal/2026-01-01.md"),
        ("GET", "/.fs/trade-journal-2026-q1.md"),
    ]
    assert _strip_paging(_payload(result)) == {
        "result": [
            {
                "name": "journal/2026-01-01.md",
                "etag": '"hydrated-journal-2026-01-01"',
                "size_bytes": 2,
                "last_modified_ms": None,
                "created_ms": None,
            },
            {
                "name": "trade-journal-2026-q1.md",
                "etag": '"hydrated-trade-journal-2026-q1"',
                "size_bytes": 3,
                "last_modified_ms": None,
                "created_ms": None,
            },
        ]
    }


@pytest.mark.asyncio
async def test_list_pages_5xx_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_pages", {})

    assert result.is_error is True
    assert _text(result) == "Error executing tool list_pages: silverbullet error: 500"


@pytest.mark.asyncio
async def test_list_pages_hydration_off_by_default_keeps_etag_none() -> None:
    payload = [
        {"name": "index.md", "size": 1},
        {"name": "page-2.md", "size": 2},
    ]

    def recording(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=__import__("json").dumps(payload).encode(),
        )

    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return recording(request)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_pages", {})

    assert result.is_error is False
    assert seen == [("GET", "/.fs")]
    assert _strip_paging(_payload(result)) == {
        "result": [
            {
                "name": "index.md",
                "etag": None,
                "size_bytes": 1,
                "last_modified_ms": None,
                "created_ms": None,
            },
            {
                "name": "page-2.md",
                "etag": None,
                "size_bytes": 2,
                "last_modified_ms": None,
                "created_ms": None,
            },
        ]
    }


@pytest.mark.asyncio
async def test_list_pages_hydrates_etags_when_opted_in() -> None:
    list_payload = [
        {"name": "index.md", "size": 1, "created": 1700000000000},
        {"name": "page-2.md", "size": 2, "created": 1700000001000},
    ]

    per_page_etags = {
        "index.md": '"hydrated-a"',
        "page-2.md": '"hydrated-b"',
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.fs":
            return httpx.Response(
                200, content=__import__("json").dumps(list_payload).encode()
            )
        name = request.url.path[len("/.fs/"):]
        etag = per_page_etags[name]
        return httpx.Response(
            200,
            text="body bytes we don't want",
            headers={
                "ETag": etag,
                "X-Content-Length": "999",
                "X-Last-Modified": "1700000009999",
            },
        )

    seen: list[tuple[str, str]] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return handler(request)

    server = _build(recording, hydrate_etags=True)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_pages", {})

    assert result.is_error is False
    paths = [path for _, path in seen]
    assert paths[0] == "/.fs"
    assert sorted(paths[1:]) == ["/.fs/index.md", "/.fs/page-2.md"]
    assert _strip_paging(_payload(result)) == {
        "result": [
            {
                "name": "index.md",
                "etag": '"hydrated-a"',
                "size_bytes": 1,
                "last_modified_ms": 1700000009999,
                "created_ms": 1700000000000,
            },
            {
                "name": "page-2.md",
                "etag": '"hydrated-b"',
                "size_bytes": 2,
                "last_modified_ms": 1700000009999,
                "created_ms": 1700000001000,
            },
        ]
    }


@pytest.mark.asyncio
async def test_list_pages_hydration_skips_rows_with_list_payload_etag() -> None:
    list_payload = [
        {"name": "index.md", "etag": '"from-list"', "size": 1},
        {"name": "page-2.md", "etag": None, "size": 2},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.fs":
            return httpx.Response(
                200, content=__import__("json").dumps(list_payload).encode()
            )
        assert request.url.path == "/.fs/page-2.md"
        return httpx.Response(
            200,
            text="body",
            headers={"ETag": '"hydrated-page-2"'},
        )

    server = _build(handler, hydrate_etags=True)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_pages", {})

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "result": [
            {
                "name": "index.md",
                "etag": '"from-list"',
                "size_bytes": 1,
                "last_modified_ms": None,
                "created_ms": None,
            },
            {
                "name": "page-2.md",
                "etag": '"hydrated-page-2"',
                "size_bytes": 2,
                "last_modified_ms": None,
                "created_ms": None,
            },
        ]
    }


@pytest.mark.asyncio
async def test_list_pages_hydration_survives_per_page_404() -> None:
    list_payload = [
        {"name": "index.md", "size": 1},
        {"name": "deleted.md", "size": 2},
        {"name": "page-3.md", "size": 3},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.fs":
            return httpx.Response(
                200, content=__import__("json").dumps(list_payload).encode()
            )
        if request.url.path == "/.fs/deleted.md":
            return httpx.Response(404, text="page not found")
        name = request.url.path[len("/.fs/"):]
        return httpx.Response(
            200, text="body", headers={"ETag": f'"{name}-etag"'}
        )

    server = _build(handler, hydrate_etags=True)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_pages", {})

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "result": [
            {
                "name": "deleted.md",
                "etag": None,
                "size_bytes": 2,
                "last_modified_ms": None,
                "created_ms": None,
            },
            {
                "name": "index.md",
                "etag": '"index.md-etag"',
                "size_bytes": 1,
                "last_modified_ms": None,
                "created_ms": None,
            },
            {
                "name": "page-3.md",
                "etag": '"page-3.md-etag"',
                "size_bytes": 3,
                "last_modified_ms": None,
                "created_ms": None,
            },
        ]
    }


@pytest.mark.asyncio
async def test_list_pages_hydration_survives_per_page_5xx() -> None:
    list_payload = [
        {"name": "index.md", "size": 1},
        {"name": "flaky.md", "size": 2},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.fs":
            return httpx.Response(
                200, content=__import__("json").dumps(list_payload).encode()
            )
        if request.url.path == "/.fs/flaky.md":
            return httpx.Response(503, text="upstream gone")
        return httpx.Response(
            200, text="body", headers={"ETag": '"index-etag"'}
        )

    server = _build(handler, hydrate_etags=True)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_pages", {})

    assert result.is_error is False
    rows = _payload(result)["result"]
    assert [row["name"] for row in rows] == ["flaky.md", "index.md"]
    assert rows[0]["etag"] is None
    assert rows[1]["etag"] == '"index-etag"'


@pytest.mark.asyncio
async def test_list_pages_hydration_survives_per_page_timeout() -> None:
    list_payload = [
        {"name": "index.md", "size": 1},
        {"name": "slow.md", "size": 2},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.fs":
            return httpx.Response(
                200, content=__import__("json").dumps(list_payload).encode()
            )
        if request.url.path == "/.fs/slow.md":
            raise httpx.ReadTimeout("simulated")
        return httpx.Response(
            200, text="body", headers={"ETag": '"index-etag"'}
        )

    server = _build(handler, hydrate_etags=True)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_pages", {})

    assert result.is_error is False
    rows = _payload(result)["result"]
    assert rows[0]["etag"] == '"index-etag"'
    assert rows[1]["etag"] is None
    assert rows[1]["name"] == "slow.md"


@pytest.mark.asyncio
async def test_list_pages_hydration_runs_after_prefix_filter() -> None:
    list_payload = [
        {"name": "index.md", "size": 1},
        {"name": "journal/2026-01-01.md", "size": 2},
        {"name": "journal/2026-01-02.md", "size": 3},
    ]

    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path == "/.fs":
            return httpx.Response(
                200, content=__import__("json").dumps(list_payload).encode()
            )
        name = request.url.path[len("/.fs/"):]
        return httpx.Response(
            200, text="body", headers={"ETag": f'"{name}-etag"'}
        )

    server = _build(handler, hydrate_etags=True)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "list_pages", {"prefix": "journal/"}
        )

    assert result.is_error is False
    assert "/.fs/index.md" not in seen_paths
    assert "/.fs/journal/2026-01-01.md" in seen_paths
    assert "/.fs/journal/2026-01-02.md" in seen_paths
    names = [r["name"] for r in _payload(result)["result"]]
    assert names == ["journal/2026-01-01.md", "journal/2026-01-02.md"]


@pytest.mark.asyncio
async def test_move_page_returns_new_etag_on_200() -> None:
    calls: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content if request.method != "GET" else b""
        calls.append((request.method, request.url.path, body))
        if request.method == "GET":
            assert request.url.path == "/.fs/old.md"
            return httpx.Response(200, text="the body\n")
        if request.method == "PUT":
            assert request.url.path == "/.fs/new.md"
            assert request.headers.get("If-None-Match") == "*"
            assert request.content == b"the body\n"
            return httpx.Response(200, headers={"ETag": '"new-etag"'})
        assert request.url.path == "/.fs/old.md"
        return httpx.Response(200, headers={"ETag": '"old-etag"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "move_page", {"rewrite_links": False, "name": "old.md", "new_name": "new.md"}
        )

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "name": "new.md",
        "etag": '"new-etag"',
        "size_bytes": 9,
        "last_modified_ms": None,
        "created_ms": None,
    }
    assert [(m, p) for m, p, _ in calls] == [
        ("GET", "/.fs/old.md"),
        ("PUT", "/.fs/new.md"),
        ("DELETE", "/.fs/old.md"),
    ]
    assert calls[1][2] == b"the body\n"


@pytest.mark.asyncio
async def test_move_page_same_name_is_no_op() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(
            200,
            text="body",
            headers={"ETag": '"self-etag"', "X-Content-Length": "4"},
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "move_page", {"rewrite_links": False, "name": "self.md", "new_name": "self.md"}
        )

    assert result.is_error is False
    assert calls == [("GET", "/.fs/self.md")]
    assert _strip_paging(_payload(result)) == {
        "name": "self.md",
        "etag": '"self-etag"',
        "size_bytes": 4,
        "last_modified_ms": None,
        "created_ms": None,
    }


@pytest.mark.asyncio
async def test_move_page_same_name_missing_returns_404_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "move_page", {"rewrite_links": False, "name": "ghost.md", "new_name": "ghost.md"}
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool move_page: page not found: ghost.md"


@pytest.mark.asyncio
async def test_move_page_forwards_if_match_to_delete() -> None:
    seen_if_match: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_if_match.append(request.headers.get("If-Match", ""))
        if request.method == "GET":
            return httpx.Response(200, text="body")
        if request.method == "PUT":
            return httpx.Response(200, headers={"ETag": '"new"'})
        return httpx.Response(200, headers={"ETag": '"old"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "move_page",
            {"rewrite_links": False, "name": "old.md", "new_name": "new.md", "if_match": '"v1"'},
        )

    assert seen_if_match[:3] == ["", "", '"v1"']


@pytest.mark.asyncio
async def test_move_page_404_on_read_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "move_page", {"rewrite_links": False, "name": "missing.md", "new_name": "new.md"}
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool move_page: page not found: missing.md"


@pytest.mark.asyncio
async def test_move_page_destination_exists_returns_destination_collision_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="body")
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "move_page", {"rewrite_links": False, "name": "old.md", "new_name": "new.md"}
        )

    assert result.is_error is True
    assert (
        _text(result)
        == "Error executing tool move_page: destination page already exists: new.md; refusing to overwrite"
    )


@pytest.mark.asyncio
async def test_move_page_delete_412_returns_atomicity_caveat_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="body")
        if request.method == "PUT":
            return httpx.Response(200, headers={"ETag": '"new"'})
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "move_page", {"rewrite_links": False, "name": "old.md", "new_name": "new.md"}
        )

    assert result.is_error is True
    assert (
        _text(result)
        == "Error executing tool move_page: moved body to new.md but failed to delete old.md: precondition failed; check if_match/if_none_match; both now exist"
    )


@pytest.mark.asyncio
async def test_move_page_delete_404_surfaces_atomicity_message_not_generic_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="body")
        if request.method == "PUT":
            return httpx.Response(200, headers={"ETag": '"new"'})
        return httpx.Response(404, text="page not found")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "move_page", {"rewrite_links": False, "name": "old.md", "new_name": "new.md"}
        )

    assert result.is_error is True
    assert (
        _text(result)
        == "Error executing tool move_page: moved body to new.md but old.md was already deleted before the cleanup step"
    )


@pytest.mark.asyncio
async def test_move_page_delete_5xx_returns_atomicity_caveat_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="body")
        if request.method == "PUT":
            return httpx.Response(200, headers={"ETag": '"new"'})
        return httpx.Response(502, text="bad gateway")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "move_page", {"rewrite_links": False, "name": "old.md", "new_name": "new.md"}
        )

    assert result.is_error is True
    assert (
        _text(result)
        == "Error executing tool move_page: moved body to new.md but failed to delete old.md: silverbullet error: 502; both now exist"
    )


@pytest.mark.asyncio
async def test_move_page_delete_timeout_returns_atomicity_caveat_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="body")
        if request.method == "PUT":
            return httpx.Response(200, headers={"ETag": '"new"'})
        raise httpx.ReadTimeout("simulated")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "move_page", {"rewrite_links": False, "name": "old.md", "new_name": "new.md"}
        )

    assert result.is_error is True
    assert (
        _text(result)
        == "Error executing tool move_page: moved body to new.md but failed to delete old.md: silverbullet request timed out; both now exist"
    )


@pytest.mark.asyncio
async def test_move_page_destination_write_413_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="body")
        return httpx.Response(413, text="body too large")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "move_page", {"rewrite_links": False, "name": "old.md", "new_name": "new.md"}
        )

    assert result.is_error is True
    assert (
        _text(result)
        == "Error executing tool move_page: body too large: limit is 4 MiB"
    )


@pytest.mark.asyncio
async def test_move_page_read_5xx_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream gone")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "move_page", {"rewrite_links": False, "name": "old.md", "new_name": "new.md"}
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool move_page: silverbullet error: 503"


@pytest.mark.asyncio
async def test_move_page_ack_envelope_when_new_etag_header_missing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="body")
        if request.method == "PUT":
            return httpx.Response(200)
        return httpx.Response(200, headers={"ETag": '"old"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "move_page", {"rewrite_links": False, "name": "old.md", "new_name": "new.md"}
        )

    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {
        "name": "new.md",
        "etag": None,
        "size_bytes": 4,
        "last_modified_ms": None,
        "created_ms": None,
    }


@pytest.mark.asyncio
async def test_move_page_does_not_delete_on_destination_collision() -> None:
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, text="body")
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "move_page", {"rewrite_links": False, "name": "old.md", "new_name": "new.md"}
        )

    assert result.is_error is True
    assert methods == ["GET", "PUT"]


@pytest.mark.asyncio
async def test_resource_template_returns_ack_envelope() -> None:
    import json

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/.fs/index.md"
        return httpx.Response(
            200,
            text="# page body",
            headers={
                "ETag": '"abc123"',
                "X-Last-Modified": "1700000000123",
                "X-Content-Length": "11",
            },
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.read_resource("silverbullet://page/index.md")

    assert len(result.contents) == 1
    content = result.contents[0]
    assert getattr(content, "mime_type", None) == "application/json"
    assert json.loads(content.text) == {
        "body": "# page body",
        "etag": '"abc123"',
        "size_bytes": 11,
        "last_modified_ms": 1700000000123,
    }


@pytest.mark.asyncio
async def test_resource_template_404_raises_resource_not_found_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    from mcp.shared.exceptions import MCPError

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        with pytest.raises(MCPError) as exc_info:
            await client.read_resource("silverbullet://page/missing")

    assert "page not found: missing.md" in str(exc_info.value)


@pytest.mark.asyncio
async def test_read_page_timeout_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "anything.md"})

    assert result.is_error is True
    assert _text(result) == "Error executing tool read_page: silverbullet request timed out"


@pytest.mark.asyncio
async def test_diff_pages_page_vs_page_returns_unified_diff() -> None:
    pages = {
        "first.md": "alpha\nbeta\ngamma\n",
        "second.md": "alpha\nBETA\ngamma\n",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        name = request.url.path.removeprefix("/.fs/")
        if name not in pages:
            return httpx.Response(404, text="page not found")
        return httpx.Response(
            200,
            text=pages[name],
            headers={
                "ETag": f'"{name}-etag"',
                "X-Content-Length": str(len(pages[name].encode("utf-8"))),
            },
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "diff_pages",
            {"name": "first.md", "other_name": "second.md"},
        )

    assert result.is_error is False
    payload = _payload(result) or {}
    assert payload["name"] == {
        "name": "first.md",
        "body": "alpha\nbeta\ngamma\n",
        "etag": '"first.md-etag"',
        "size_bytes": 17,
        "last_modified_ms": None,
    }
    assert payload["other"] == {
        "name": "second.md",
        "body": "alpha\nBETA\ngamma\n",
        "etag": '"second.md-etag"',
        "size_bytes": 17,
        "last_modified_ms": None,
    }
    diff = payload["diff"]
    assert "--- first.md\n" in diff
    assert "+++ second.md\n" in diff
    assert "-beta\n" in diff
    assert "+BETA\n" in diff
    assert " alpha\n" in diff
    assert " gamma\n" in diff


@pytest.mark.asyncio
async def test_diff_pages_page_vs_literal_string() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/.fs/only.md"
        return httpx.Response(
            200,
            text="hello\nworld\n",
            headers={"ETag": '"only-etag"'},
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "diff_pages",
            {"name": "only.md", "other_body": "hello\nWORLD\n"},
        )

    assert result.is_error is False
    payload = _payload(result) or {}
    assert payload["name"]["body"] == "hello\nworld\n"
    assert payload["other"] is None
    diff = payload["diff"]
    assert "--- only.md\n" in diff
    assert "+++ <literal>\n" in diff
    assert "-world\n" in diff
    assert "+WORLD\n" in diff


@pytest.mark.asyncio
async def test_diff_pages_identical_bodies_yields_empty_diff() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        return httpx.Response(200, text="same\nlines\n", headers={"ETag": '"e"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "diff_pages",
            {"name": "a.md", "other_name": "b"},
        )

    assert result.is_error is False
    payload = _payload(result) or {}
    assert payload["diff"] == ""
    assert payload["name"]["body"] == "same\nlines\n"
    assert payload["other"]["body"] == "same\nlines\n"


@pytest.mark.asyncio
async def test_diff_pages_neither_other_name_nor_other_body_errors() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(200, text="body")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("diff_pages", {"name": "any.md"})

    assert result.is_error is True
    assert (
        _text(result)
        == "Error executing tool diff_pages: pass exactly one of other_name or other_body"
    )
    assert calls == []


@pytest.mark.asyncio
async def test_diff_pages_both_other_name_and_other_body_errors() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(200, text="body")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "diff_pages",
            {
                "name": "any.md",
                "other_name": "second.md",
                "other_body": "literal",
            },
        )

    assert result.is_error is True
    assert (
        _text(result)
        == "Error executing tool diff_pages: pass exactly one of other_name or other_body"
    )
    assert calls == []


@pytest.mark.asyncio
async def test_diff_pages_first_page_missing_returns_404_with_name_in_wording() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/.fs/missing-first.md":
            return httpx.Response(404, text="page not found")
        return httpx.Response(200, text="present")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "diff_pages",
            {"name": "missing-first.md", "other_name": "present"},
        )

    assert result.is_error is True
    assert (
        _text(result)
        == "Error executing tool diff_pages: page not found: missing-first.md"
    )
    assert calls == [("GET", "/.fs/missing-first.md")]


@pytest.mark.asyncio
async def test_diff_pages_second_page_missing_returns_404_with_other_name_in_wording() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/.fs/missing-other.md":
            return httpx.Response(404, text="page not found")
        return httpx.Response(200, text="present", headers={"ETag": '"p"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "diff_pages",
            {"name": "present.md", "other_name": "missing-other"},
        )

    assert result.is_error is True
    assert (
        _text(result)
        == "Error executing tool diff_pages: page not found: missing-other.md"
    )
    assert calls == [
        ("GET", "/.fs/present.md"),
        ("GET", "/.fs/missing-other.md"),
    ]


@pytest.mark.asyncio
async def test_diff_pages_5xx_on_first_read_returns_tool_error() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(500, text="internal error")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "diff_pages",
            {"name": "any.md", "other_name": "second.md"},
        )

    assert result.is_error is True
    assert (
        _text(result)
        == "Error executing tool diff_pages: silverbullet error: 500"
    )
    assert calls == [("GET", "/.fs/any.md")]


@pytest.mark.asyncio
async def test_diff_pages_timeout_on_first_read_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "diff_pages",
            {"name": "any.md", "other_body": "literal"},
        )

    assert result.is_error is True
    assert (
        _text(result)
        == "Error executing tool diff_pages: silverbullet request timed out"
    )


@pytest.mark.asyncio
async def test_diff_pages_does_not_issue_writes() -> None:
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        return httpx.Response(200, text="body", headers={"ETag": '"e"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "diff_pages",
            {"name": "a.md", "other_name": "b"},
        )

    assert result.is_error is False
    assert methods == ["GET", "GET"]


@pytest.mark.asyncio
async def test_list_tasks_returns_empty_when_page_has_no_bullets() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="# just a heading\n\nno tasks here\n")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "list_tasks", {"page": "Areas/Kanban"}
        )
    assert result.is_error is False
    assert _strip_paging(_payload(result)) == {"result": []}


@pytest.mark.asyncio
async def test_list_tasks_carries_name_ref_line_state_text() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=(
                "# kanban\n"
                "- [ ] todo with [[Pages/Hobbies]] ref\n"
                "- [x] done item\n"
                "- [X] cancelled item\n"
                "- [ ] no-ref bullet\n"
            ),
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "list_tasks", {"page": "Areas/Kanban"}
        )

    sc = _payload(result)
    assert sc["result"] == [
        {"name": "Areas/Kanban.md", "ref": "Pages/Hobbies", "line": 2, "state": " ", "text": "todo with [[Pages/Hobbies]] ref"},
        {"name": "Areas/Kanban.md", "ref": None, "line": 3, "state": "x", "text": "done item"},
        {"name": "Areas/Kanban.md", "ref": None, "line": 4, "state": "X", "text": "cancelled item"},
        {"name": "Areas/Kanban.md", "ref": None, "line": 5, "state": " ", "text": "no-ref bullet"},
    ]


@pytest.mark.asyncio
async def test_list_tasks_strips_wikilink_alias_to_target() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="- [ ] read the card [[Pages/Hobbies#card|read the card]]\n",
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_tasks", {"page": "x"})

    assert _payload(result)["result"][0]["ref"] == "Pages/Hobbies#card"


@pytest.mark.asyncio
async def test_list_tasks_picks_first_wikilink_on_multi_ref_line() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="- [ ] see [[First]] and [[Second]]\n",
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_tasks", {"page": "x"})

    [entry] = _payload(result)["result"]
    assert entry["ref"] == "First"


@pytest.mark.asyncio
async def test_list_tasks_skips_frontmatter_bullets() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=(
                "---\n"
                "tags:\n"
                "  - foo\n"
                "  - bar\n"
                "---\n"
                "# heading\n"
                "- [ ] real task after frontmatter\n"
            ),
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_tasks", {"page": "x"})

    sc = _payload(result)
    assert len(sc["result"]) == 1
    assert sc["result"][0]["ref"] is None
    assert sc["result"][0]["text"] == "real task after frontmatter"
    assert sc["result"][0]["line"] == 7


@pytest.mark.asyncio
async def test_list_tasks_line_numbers_are_editor_shaped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=(
                "---\n"
                "tags: foo\n"
                "---\n"
                "\n"
                "- [ ] task\n"
            ),
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_tasks", {"page": "x"})

    [entry] = _payload(result)["result"]
    assert entry["line"] == 5


@pytest.mark.asyncio
async def test_list_tasks_nested_bullets_are_addressable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=(
                "- [ ] outer\n"
                "  - [ ] nested-1 [[Inner1]]\n"
                "    - [ ] deep [[Inner2]]\n"
            ),
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_tasks", {"page": "x"})

    sc = _payload(result)
    assert len(sc["result"]) == 3
    assert sc["result"][0]["text"] == "outer"
    assert sc["result"][1]["ref"] == "Inner1"
    assert sc["result"][2]["ref"] == "Inner2"


@pytest.mark.asyncio
async def test_list_tasks_404_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "list_tasks", {"page": "missing"}
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool list_tasks: page not found: missing.md"


@pytest.mark.asyncio
async def test_list_tasks_5xx_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream gone")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_tasks", {"page": "x"})

    assert result.is_error is True
    assert _text(result) == "Error executing tool list_tasks: silverbullet error: 503"


@pytest.mark.asyncio
async def test_list_tasks_timeout_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_tasks", {"page": "x"})

    assert result.is_error is True
    assert _text(result) == "Error executing tool list_tasks: silverbullet request timed out"


@pytest.mark.asyncio
async def test_list_tasks_without_page_without_journal_root_errors() -> None:
    server = _build(lambda req: httpx.Response(200))
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_tasks", {})

    assert result.is_error is True
    text = _text(result)
    assert "list_tasks without page argument" in text
    assert "MCP_SILVERBULLET_JOURNAL_TOOLS" in text


@pytest.mark.asyncio
async def test_check_task_flips_todo_to_done_with_default_state() -> None:
    body = "header\n- [ ] task [[Ref]] ref\n"
    written_bodies: list[str] = []
    written_if_match: list[str | None] = []
    get_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            get_count["n"] += 1
            if get_count["n"] == 1:
                return httpx.Response(
                    200,
                    text=body,
                    headers={"ETag": '"read-etag"'},
                )
            return httpx.Response(
                200,
                text=body,
                headers={"ETag": '"write-etag"'},
            )
        if request.method == "PUT":
            written_bodies.append(request.read().decode("utf-8"))
            written_if_match.append(request.headers.get("If-Match"))
            return httpx.Response(
                200,
                text="",
                headers={
                    "ETag": '"write-etag"',
                    "X-Content-Length": str(
                        len(written_bodies[-1].encode("utf-8"))
                    ),
                    "X-Last-Modified": "1700000000000",
                },
            )
        return httpx.Response(500)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "check_task", {"page": "p", "ref": "Ref"}
        )

    assert result.is_error is False
    assert written_bodies == ["header\n- [x] task [[Ref]] ref\n"]
    assert written_if_match == ['"read-etag"']
    sc = _payload(result)
    assert sc is not None
    assert sc["name"] == "p.md"
    assert sc["etag"] == '"write-etag"'
    assert sc["last_modified_ms"] == 1700000000000


@pytest.mark.asyncio
async def test_check_task_returns_todo_state() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                text="- [x] task [[Ref]] ref\n",
                headers={"ETag": '"w"'},
            )
        if request.method == "PUT":
            return httpx.Response(
                200,
                text="",
                headers={
                    "ETag": '"w"',
                    "X-Content-Length": str(
                        len(request.read())
                    ),
                },
            )
        return httpx.Response(500)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "check_task", {"page": "p", "ref": "Ref", "state": "todo"}
        )
    assert result.is_error is False


@pytest.mark.asyncio
async def test_check_task_returns_cancelled_state() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                text="- [ ] task [[Ref]] ref\n",
                headers={"ETag": '"w"'},
            )
        if request.method == "PUT":
            body = request.read().decode("utf-8")
            assert body == "- [X] task [[Ref]] ref\n"
            return httpx.Response(
                200, text="", headers={"ETag": '"w"'}
            )
        return httpx.Response(500)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "check_task",
            {"page": "p", "ref": "Ref", "state": "cancelled"},
        )
    assert result.is_error is False


@pytest.mark.asyncio
async def test_check_task_rejects_unknown_state_upfront() -> None:
    requests_made: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_made.append(request.method)
        return httpx.Response(200, text="")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "check_task",
            {"page": "p", "ref": "Ref", "state": "complete"},
        )

    assert result.is_error is True
    text = _text(result)
    assert "state must be one of" in text
    assert "done" in text
    assert "todo" in text
    assert "cancelled" in text
    assert requests_made == []


@pytest.mark.asyncio
async def test_check_task_rejects_empty_ref_upfront() -> None:
    requests_made: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_made.append(request.method)
        return httpx.Response(200, text="")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "check_task", {"page": "p", "ref": ""}
        )

    assert result.is_error is True
    assert "ref must not be empty" in _text(result)
    assert requests_made == []


@pytest.mark.asyncio
async def test_check_task_errors_when_no_bullet_matches_ref() -> None:
    requests_made: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_made.append(request.method)
        if request.method == "GET":
            return httpx.Response(
                200,
                text="- [ ] task [[Other]] ref\n",
                headers={"ETag": '"e"'},
            )
        return httpx.Response(500)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "check_task", {"page": "p", "ref": "Pages/Hobbies"}
        )

    assert result.is_error is True
    text = _text(result)
    assert "no task with ref Pages/Hobbies" in text
    assert "on page p" in text
    assert requests_made == ["GET"]


@pytest.mark.asyncio
async def test_check_task_errors_when_multiple_bullets_match_ref() -> None:
    requests_made: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_made.append(request.method)
        if request.method == "GET":
            return httpx.Response(
                200,
                text=(
                    "- [ ] first [[Same]]\n"
                    "- [ ] second [[Same]]\n"
                ),
                headers={"ETag": '"e"'},
            )
        return httpx.Response(500)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "check_task", {"page": "p", "ref": "Same"}
        )

    assert result.is_error is True
    text = _text(result)
    assert "matches multiple tasks" in text
    assert "on page p" in text
    assert "patch_page_lines" in text
    assert requests_made == ["GET"]


@pytest.mark.asyncio
async def test_check_task_404_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "check_task", {"page": "missing", "ref": "Ref"}
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool check_task: page not found: missing.md"


@pytest.mark.asyncio
async def test_check_task_stale_if_match_returns_412_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                text="- [ ] task [[Ref]] ref\n",
                headers={"ETag": '"read-etag"'},
            )
        if request.method == "PUT":
            return httpx.Response(412, text="precondition failed")
        return httpx.Response(500)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "check_task",
            {"page": "p", "ref": "Ref", "if_match": '"stale-etag"'},
        )

    assert result.is_error is True
    text = _text(result)
    assert text.startswith(
        "Error executing tool check_task: precondition failed; check if_match/if_none_match"
    )
    assert 'read_page("p.md") for the current etag and re-issue' in text
    assert "[concurrent_edit_hint:" not in text


@pytest.mark.asyncio
async def test_check_task_dry_run_returns_envelope_without_writing() -> None:
    requests_made: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_made.append(request.method)
        if request.method == "GET":
            return httpx.Response(
                200,
                text="- [ ] task [[Ref]] ref\n",
                headers={"ETag": '"e"'},
            )
        return httpx.Response(500)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "check_task",
            {"page": "p", "ref": "Ref", "dry_run": True},
        )

    assert result.is_error is False
    sc = _payload(result)
    assert sc is not None
    assert sc["dry_run"] is True
    assert sc["original"] == "- [ ] task [[Ref]] ref\n"
    assert sc["patched"] == "- [x] task [[Ref]] ref\n"
    assert "- [ ]" in sc["diff"]
    assert "- [x]" in sc["diff"]
    assert requests_made == ["GET"]


@pytest.mark.asyncio
async def test_check_task_dry_run_stale_if_match_raises_412_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                text="- [ ] task [[Ref]] ref\n",
                headers={"ETag": '"read-etag"'},
            )
        return httpx.Response(500)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "check_task",
            {
                "page": "p",
                "ref": "Ref",
                "if_match": '"stale-etag"',
                "dry_run": True,
            },
        )

    assert result.is_error is True
    text = _text(result)
    assert "precondition failed" in text


@pytest.mark.asyncio
async def test_check_task_dry_run_empty_ref_still_errors() -> None:
    requests_made: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_made.append(request.method)
        return httpx.Response(200, text="")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "check_task",
            {"page": "p", "ref": "", "dry_run": True},
        )

    assert result.is_error is True
    assert "ref must not be empty" in _text(result)
    assert requests_made == []


@pytest.mark.asyncio
async def test_check_task_dry_run_no_match_still_errors() -> None:
    requests_made: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_made.append(request.method)
        if request.method == "GET":
            return httpx.Response(
                200,
                text="- [ ] task [[Other]] ref\n",
                headers={"ETag": '"e"'},
            )
        return httpx.Response(500)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "check_task",
            {
                "page": "p",
                "ref": "Pages/Hobbies",
                "dry_run": True,
            },
        )

    assert result.is_error is True
    assert "no task with ref Pages/Hobbies" in _text(result)
    assert requests_made == ["GET"]


@pytest.mark.asyncio
async def test_check_task_5xx_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream gone")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "check_task", {"page": "x", "ref": "Ref"}
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool check_task: silverbullet error: 503"


@pytest.mark.asyncio
async def test_check_task_timeout_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "check_task", {"page": "x", "ref": "Ref"}
        )

    assert result.is_error is True
    assert _text(result) == "Error executing tool check_task: silverbullet request timed out"


@pytest.mark.asyncio
async def test_write_page_detects_concurrent_edit_via_silent_overwrite() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(200, headers={"ETag": '"v1"'})
        return httpx.Response(200, headers={"ETag": '"new"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {"name": "index.md", "content": "body", "if_match": '"v1"'},
        )

    assert result.is_error is True
    assert "concurrent edit detected" in _text(result)
    assert '"v1"' in _text(result)
    assert '"new"' in _text(result)


@pytest.mark.asyncio
async def test_write_page_verification_passes_when_etag_unchanged() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(200, headers={"ETag": '"v1"'})
        return httpx.Response(200, headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {"name": "index.md", "content": "body", "if_match": '"v1"'},
        )

    assert result.is_error is False
    payload = _payload(result) or {}
    assert payload.get("name") == "index.md"
    assert payload.get("etag") == '"v1"'


@pytest.mark.asyncio
async def test_write_page_verification_passes_when_synthesized_etag_unchanged() -> None:
    pre_mtime = "1700000000000"
    post_mtime = "1700000001000"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and handler.first_read_done is False:
            handler.first_read_done = True
            return httpx.Response(
                200,
                text="body",
                headers={
                    "X-Last-Modified": pre_mtime,
                    "X-Content-Length": "4",
                },
            )
        if request.method == "PUT":
            return httpx.Response(
                200,
                headers={
                    "X-Last-Modified": post_mtime,
                    "X-Content-Length": "4",
                },
            )
        return httpx.Response(
            200,
            text="body",
            headers={
                "X-Last-Modified": post_mtime,
                "X-Content-Length": "4",
            },
        )

    handler.first_read_done = False  # type: ignore[attr-defined]

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        read = await client.call_tool("read_page", {"name": "index.md"})
        assert read.is_error is False
        read_etag = (_payload(read) or {}).get("etag")
        assert read_etag is not None
        result = await client.call_tool(
            "write_page",
            {"name": "index.md", "content": "body", "if_match": read_etag},
        )

    assert result.is_error is False
    payload = _payload(result) or {}
    assert payload.get("name") == "index.md"
    assert payload.get("etag") == '"4"'


@pytest.mark.asyncio
async def test_write_page_skips_verification_when_if_match_is_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(200, headers={"ETag": '"v2"'})
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {"name": "index.md", "content": "body"},
        )

    assert result.is_error is False


@pytest.mark.asyncio
async def test_write_page_skips_verification_when_if_match_is_star() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(200, headers={"ETag": '"whatever"'})
        return httpx.Response(200, headers={"ETag": '"whatever"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {"name": "index.md", "content": "body", "if_match": "*"},
        )

    assert result.is_error is False


@pytest.mark.asyncio
async def test_append_to_page_detects_concurrent_edit_via_silent_overwrite() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello")
        if request.method == "PUT":
            return httpx.Response(200, headers={"ETag": '"new"'})
        return httpx.Response(200, headers={"ETag": '"new"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "world", "if_match": '"v1"'},
        )

    assert result.is_error is True
    assert "concurrent edit detected" in _text(result)


@pytest.mark.asyncio
async def test_append_to_page_auto_threads_read_etag_when_if_match_is_none() -> None:
    request_count = {"get": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            request_count["get"] += 1
            if request_count["get"] == 1:
                return httpx.Response(
                    200, text="hello", headers={"ETag": '"read-etag"'}
                )
            return httpx.Response(200, headers={"ETag": '"new"'})
        if request.method == "PUT":
            return httpx.Response(200, headers={"ETag": '"read-etag"'})
        return httpx.Response(200, headers={"ETag": '"read-etag"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "world"},
        )

    assert result.is_error is True
    assert "concurrent edit detected" in _text(result)


@pytest.mark.asyncio
async def test_dry_run_skips_verification() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="hello", headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "world", "if_match": '"v1"', "dry_run": True},
        )

    assert result.is_error is False
    payload = _payload(result) or {}
    assert payload.get("dry_run") is True


@pytest.mark.asyncio
async def test_verification_skips_on_re_read_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(200, headers={"ETag": '"v1"'})
        return httpx.Response(404, text="not found")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {"name": "index.md", "content": "body", "if_match": '"v1"'},
        )

    assert result.is_error is False


@pytest.mark.asyncio
async def test_verification_skips_on_re_read_5xx() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(200, headers={"ETag": '"v1"'})
        return httpx.Response(503, text="upstream gone")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {"name": "index.md", "content": "body", "if_match": '"v1"'},
        )

    assert result.is_error is False


@pytest.mark.asyncio
async def test_412_wins_over_verification_on_sbs_that_honor_if_match() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {"name": "index.md", "content": "body", "if_match": '"v1"'},
        )

    assert result.is_error is True
    assert "precondition failed" in _text(result)


@pytest.mark.asyncio
async def test_delete_page_post_delete_verification_skips() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(200, headers={"ETag": '"v1"'})
        return httpx.Response(404, text="not found")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "delete_page", {"name": "index.md", "if_match": '"v1"'}
        )

    assert result.is_error is False


@pytest.mark.asyncio
async def test_create_page_returns_ack_envelope_on_200() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "ETag": '"abc123"',
                "X-Last-Modified": "1700000000123",
                "X-Created": "1700000000000",
                "X-Content-Length": "4",
            },
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "create_page", {"name": "new-page.md", "content": "body"}
        )

    assert result.is_error is False
    payload = _payload(result) or {}
    assert payload["name"] == "new-page.md"
    assert payload["etag"] == '"abc123"'
    assert payload["size_bytes"] == 4
    assert payload["last_modified_ms"] == 1700000000123
    assert payload["created_ms"] == 1700000000000


@pytest.mark.asyncio
async def test_create_page_sends_if_none_match_star_to_sb() -> None:
    captured: list[tuple[str | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            (request.headers.get("If-Match"), request.headers.get("If-None-Match"))
        )
        return httpx.Response(200, headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        await client.call_tool(
            "create_page", {"name": "new.md", "content": "body"}
        )

    assert captured == [(None, "*")]


@pytest.mark.asyncio
async def test_create_page_already_exists_translates_412_to_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "create_page", {"name": "existing.md", "content": "body"}
        )

    assert result.is_error is True
    text = _text(result)
    assert "page already exists" in text
    assert "existing" in text
    assert "write_page" in text
    assert "precondition failed" not in text


@pytest.mark.asyncio
async def test_create_page_empty_name_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "create_page", {"name": "", "content": "body"}
        )

    assert result.is_error is True
    assert "name must not be empty" in _text(result)


@pytest.mark.asyncio
async def test_create_page_whitespace_only_name_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "create_page", {"name": "   \n  ", "content": "body"}
        )

    assert result.is_error is True
    assert "name must not be empty" in _text(result)


@pytest.mark.asyncio
async def test_create_page_404_does_not_silently_succeed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "create_page", {"name": "anything.md", "content": "body"}
        )

    assert result.is_error is True
    assert "page not found" in _text(result)


@pytest.mark.asyncio
async def test_create_page_5xx_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream gone")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "create_page", {"name": "anything.md", "content": "body"}
        )

    assert result.is_error is True
    assert "silverbullet error: 503" in _text(result)


@pytest.mark.asyncio
async def test_create_page_does_not_expose_if_match_in_tool_schema() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        tools = await client.list_tools()
        create_page_tool = next(
            t for t in tools.tools if t.name == "create_page"
        )
        schema = create_page_tool.input_schema
        properties = schema.get("properties", {})
        assert "name" in properties
        assert "content" in properties
        assert "if_match" not in properties


@pytest.mark.asyncio
async def test_prepend_to_page_happy_path_no_frontmatter() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="hello world\n")
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "prepend_to_page",
            {"name": "index.md", "content": "HEADER\n"},
        )

    assert result.is_error is False
    payload = _payload(result) or {}
    assert payload["name"] == "index.md"


@pytest.mark.asyncio
async def test_prepend_to_page_default_after_frontmatter_inserts_below_block() -> None:
    original_body = "---\ntitle: My Page\ntags: [foo]\n---\nbody line\n"
    new_content = "INSERTED\n"

    captured_writes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text=original_body)
        if request.method == "PUT":
            captured_writes.append(request.content.decode("utf-8"))
            return httpx.Response(200, headers={"ETag": '"v2"'})
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "prepend_to_page",
            {"name": "index.md", "content": new_content},
        )

    assert result.is_error is False
    assert captured_writes == [
        "---\ntitle: My Page\ntags: [foo]\n---\nINSERTED\nbody line\n"
    ]


@pytest.mark.asyncio
async def test_prepend_to_page_position_top_inserts_above_frontmatter() -> None:
    original_body = "---\ntitle: My Page\n---\nbody line\n"
    new_content = "BEFORE FM\n"

    captured_writes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text=original_body)
        if request.method == "PUT":
            captured_writes.append(request.content.decode("utf-8"))
            return httpx.Response(200, headers={"ETag": '"v2"'})
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "prepend_to_page",
            {
                "name": "index.md",
                "content": new_content,
                "position": "top",
            },
        )

    assert result.is_error is False
    assert captured_writes == [
        "BEFORE FM\n---\ntitle: My Page\n---\nbody line\n"
    ]


@pytest.mark.asyncio
async def test_prepend_to_page_position_top_without_frontmatter() -> None:
    captured_writes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="body line\n")
        if request.method == "PUT":
            captured_writes.append(request.content.decode("utf-8"))
            return httpx.Response(200, headers={"ETag": '"v2"'})
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "prepend_to_page",
            {
                "name": "index.md",
                "content": "HEADER\n",
                "position": "top",
            },
        )

    assert result.is_error is False
    assert captured_writes == ["HEADER\nbody line\n"]


@pytest.mark.asyncio
async def test_prepend_to_page_malformed_frontmatter_treated_as_no_frontmatter() -> None:
    original_body = "---orphan body line\n"
    new_content = "HEADER\n"

    captured_writes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text=original_body)
        if request.method == "PUT":
            captured_writes.append(request.content.decode("utf-8"))
            return httpx.Response(200, headers={"ETag": '"v2"'})
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "prepend_to_page",
            {"name": "index.md", "content": new_content},
        )

    assert result.is_error is False
    assert captured_writes == ["HEADER\n---orphan body line\n"]


@pytest.mark.asyncio
async def test_prepend_to_page_empty_content_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "prepend_to_page",
            {"name": "index.md", "content": ""},
        )

    assert result.is_error is True
    assert "content must not be empty" in _text(result)


@pytest.mark.asyncio
async def test_prepend_to_page_unknown_position_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "prepend_to_page",
            {
                "name": "index.md",
                "content": "body",
                "position": "topmost",
            },
        )

    assert result.is_error is True
    assert "position must be one of" in _text(result)
    assert "after_frontmatter" in _text(result)
    assert "top" in _text(result)


@pytest.mark.asyncio
async def test_prepend_to_page_dry_run_returns_preview_without_writing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="body line\n")
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "prepend_to_page",
            {
                "name": "index.md",
                "content": "HEADER\n",
                "dry_run": True,
            },
        )

    assert result.is_error is False
    payload = _payload(result) or {}
    assert payload["dry_run"] is True
    assert payload["original"] == "body line\n"
    assert payload["patched"] == "HEADER\nbody line\n"
    assert payload["diff"]


@pytest.mark.asyncio
async def test_prepend_to_page_dry_run_does_not_invoke_t31b_verification() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200, text="body line\n", headers={"ETag": '"v1"'}
            )
        return httpx.Response(200, headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "prepend_to_page",
            {
                "name": "index.md",
                "content": "HEADER\n",
                "if_match": '"v1"',
                "dry_run": True,
            },
        )

    assert result.is_error is False
    payload = _payload(result) or {}
    assert payload["dry_run"] is True


@pytest.mark.asyncio
async def test_prepend_to_page_auto_threads_read_etag_when_if_match_is_none() -> None:
    request_count = {"get": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            request_count["get"] += 1
            if request_count["get"] == 1:
                return httpx.Response(
                    200, text="body\n", headers={"ETag": '"read-etag"'}
                )
            return httpx.Response(
                200, text="body\n", headers={"ETag": '"new"'}
            )
        return httpx.Response(200, headers={"ETag": '"read-etag"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "prepend_to_page",
            {"name": "index.md", "content": "HEADER\n"},
        )

    assert result.is_error is True
    assert "concurrent edit detected" in _text(result)


@pytest.mark.asyncio
async def test_prepend_to_page_404_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "prepend_to_page",
            {"name": "missing.md", "content": "body"},
        )

    assert result.is_error is True
    assert "page not found" in _text(result)
    assert "missing" in _text(result)


@pytest.mark.asyncio
async def test_prepend_to_page_412_returns_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "prepend_to_page",
            {"name": "index.md", "content": "body", "if_match": '"v0"'},
        )

    assert result.is_error is True
    assert "precondition failed" in _text(result)


def test_split_frontmatter_block_no_frontmatter_returns_none() -> None:
    from mcp_silverbullet.server import _split_frontmatter_block

    fm, rest = _split_frontmatter_block("body content\n")
    assert fm is None
    assert rest == "body content\n"


def test_split_frontmatter_block_with_frontmatter_splits_correctly() -> None:
    from mcp_silverbullet.server import _split_frontmatter_block

    body = "---\ntitle: My Page\ntags: [foo]\n---\nbody line\n"
    fm, rest = _split_frontmatter_block(body)
    assert fm == "---\ntitle: My Page\ntags: [foo]\n---\n"
    assert rest == "body line\n"


def test_split_frontmatter_block_malformed_returns_none() -> None:
    from mcp_silverbullet.server import _split_frontmatter_block

    fm, rest = _split_frontmatter_block("---orphan body line\n")
    assert fm is None
    assert rest == "---orphan body line\n"


def test_split_frontmatter_block_empty_body_returns_none() -> None:
    from mcp_silverbullet.server import _split_frontmatter_block

    fm, rest = _split_frontmatter_block("")
    assert fm is None
    assert rest == ""


def test_split_frontmatter_block_body_without_trailing_newline() -> None:
    from mcp_silverbullet.server import _split_frontmatter_block

    body = "---\ntitle: My Page\n---\nbody without trailing newline"
    fm, rest = _split_frontmatter_block(body)
    assert fm == "---\ntitle: My Page\n---\n"
    assert rest == "body without trailing newline"
    assert not rest.endswith("\n")


CAP_BODY = "a" * (256 * 1024)
OVER_CAP_BODY = "a" * (256 * 1024 + 1)


def _ok_handler() -> "callable":
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"ETag": '"v1"'})
    return handler


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name,args",
    [
        ("write_page", {"name": "x.md", "content": OVER_CAP_BODY}),
        ("create_page", {"name": "x.md", "content": OVER_CAP_BODY}),
        ("append_to_page", {"name": "x.md", "text": OVER_CAP_BODY}),
        ("prepend_to_page", {"name": "x.md", "content": OVER_CAP_BODY}),
        (
            "patch_page_lines",
            {
                "name": "x.md",
                "start_line": 1,
                "end_line": 1,
                "new_content": OVER_CAP_BODY,
            },
        ),
        (
            "patch_page_replace",
            {"name": "x.md", "find": "x", "new_string": OVER_CAP_BODY},
        ),
    ],
)
async def test_body_cap_fires_on_every_write_tool(
    tool_name: str, args: dict
) -> None:
    server = _build(_ok_handler())
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(tool_name, args)

    assert result.is_error is True
    text = _text(result)
    assert "body too large" in text
    assert str(256 * 1024 + 1) in text
    assert "256 KiB" in text
    assert "append_to_page" in text


@pytest.mark.asyncio
async def test_body_cap_accepts_exact_cap_boundary() -> None:
    server = _build(_ok_handler())
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page", {"name": "x.md", "content": CAP_BODY}
        )

    assert result.is_error is False


@pytest.mark.asyncio
async def test_body_cap_fires_before_sb_round_trip() -> None:
    put_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            put_count["n"] += 1
        return httpx.Response(200, headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page", {"name": "x.md", "content": OVER_CAP_BODY}
        )

    assert result.is_error is True
    assert "body too large" in _text(result)
    assert put_count["n"] == 0


@pytest.mark.asyncio
async def test_body_cap_does_not_apply_to_read_page() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text="a" * (500 * 1024), headers={"ETag": '"v1"'}
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "x.md"})

    assert result.is_error is False


@pytest.mark.asyncio
async def test_body_cap_does_not_apply_to_list_pages() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=json.dumps(
                [
                    {"name": f"page-{i}", "size": 1000000}
                    for i in range(100)
                ]
            ),
            headers={"Content-Type": "application/json"},
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_pages", {})

    assert result.is_error is False


@pytest.mark.asyncio
async def test_body_cap_does_not_apply_to_page_exists() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="body", headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("page_exists", {"name": "x.md"})

    assert result.is_error is False


@pytest.mark.asyncio
async def test_body_cap_does_not_apply_to_diff_pages() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="body", headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "diff_pages",
            {"name": "x.md", "other_body": "other"},
        )

    assert result.is_error is False


@pytest.mark.asyncio
async def test_body_cap_fires_on_move_page_when_source_body_is_oversized() -> None:
    oversized_source = "a" * (256 * 1024 + 1)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200, text=oversized_source, headers={"ETag": '"v1"'}
            )
        return httpx.Response(200, headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "move_page", {"rewrite_links": False, "name": "src.md", "new_name": "dst.md"}
        )

    assert result.is_error is True
    assert "body too large" in _text(result)


@pytest.mark.asyncio
async def test_body_cap_fires_on_check_task_when_page_body_is_oversized() -> None:
    oversized_page = "a" * (256 * 1024 + 1) + "\n- [ ] [[Ref]] bullet\n"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200, text=oversized_page, headers={"ETag": '"v1"'}
            )
        return httpx.Response(200, headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "check_task", {"page": "x", "ref": "Ref"}
        )

    assert result.is_error is True
    assert "body too large" in _text(result)


@pytest.mark.asyncio
async def test_body_cap_dry_run_still_fires() -> None:
    server = _build(_ok_handler())
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {
                "name": "x.md",
                "text": OVER_CAP_BODY,
                "dry_run": True,
            },
        )

    assert result.is_error is True
    assert "body too large" in _text(result)


def test_check_body_size_accepts_empty_string() -> None:
    from mcp_silverbullet.server import _check_body_size

    _check_body_size("")


def test_check_body_size_accepts_boundary() -> None:
    from mcp_silverbullet.server import _check_body_size

    _check_body_size("a" * (256 * 1024))


def test_check_body_size_rejects_over_cap() -> None:
    from mcp_silverbullet.server import _check_body_size

    with pytest.raises(ToolError) as excinfo:
        _check_body_size("a" * (256 * 1024 + 1))

    text = str(excinfo.value)
    assert "body too large" in text
    assert str(256 * 1024 + 1) in text
    assert "256 KiB" in text
    assert "append_to_page" in text


def test_check_body_size_uses_utf8_byte_count_not_codepoint_count() -> None:
    from mcp_silverbullet.server import _check_body_size

    boundary = "é" * (128 * 1024)
    assert len(boundary.encode("utf-8")) == 256 * 1024
    _check_body_size(boundary)

    over = boundary + "é"
    assert len(over.encode("utf-8")) == 256 * 1024 + 2
    with pytest.raises(ToolError) as excinfo:
        _check_body_size(over)
    assert "body too large" in str(excinfo.value)


@pytest.mark.parametrize(
    ("tool", "args", "message"),
    [
        ("write_page", {"name": "", "content": "x"}, "name must not be empty"),
        ("write_page", {"name": "  ", "content": "x"}, "name must not be empty"),
        ("write_page", {"name": "a", "content": ""}, "content must not be empty"),
        ("write_page", {"name": "a", "content": "  "}, "content must not be empty"),
        ("create_page", {"name": "", "content": "x"}, "name must not be empty"),
        ("delete_page", {"name": ""}, "name must not be empty"),
        ("move_page", {"rewrite_links": False, "name": "", "new_name": "b"}, "name must not be empty"),
        ("move_page", {"rewrite_links": False, "name": "a", "new_name": ""}, "name must not be empty"),
        ("append_to_page", {"name": "a", "text": ""}, "text must not be empty"),
        ("prepend_to_page", {"name": "a", "content": ""}, "content must not be empty"),
        (
            "patch_page_lines",
            {"name": "", "start_line": 1, "end_line": 1, "new_content": "x"},
            "name must not be empty",
        ),
        (
            "patch_page_replace",
            {"name": "a", "find": "", "new_string": "x"},
            "find must not be empty",
        ),
        ("check_task", {"page": "a", "ref": ""}, "ref must not be empty"),
    ],
)
@pytest.mark.asyncio
async def test_empty_input_is_rejected_before_any_sb_call(tool, args, message) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    async with Client(_build(handler), raise_exceptions=True) as client:
        result = await client.call_tool(tool, args)
    assert result.is_error is True
    assert _text(result).endswith(": " + message)
    assert requests == []


@pytest.mark.asyncio
async def test_patch_page_replace_empty_new_string_does_NOT_raise() -> None:
    seen_writes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="abcdefg")
        seen_writes.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "cd",
                "new_string": "",
            },
        )

    assert result.is_error is False
    assert seen_writes == [b"abefg"]


@pytest.mark.asyncio
async def test_list_tools_returns_fourteen_always_on_tools() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        tools = await client.list_tools()
        names = {t.name for t in tools.tools}
        expected = {
            "read_page",
            "page_exists",
            "write_page",
            "create_page",
            "delete_page",
            "append_to_page",
            "prepend_to_page",
            "patch_page_lines",
            "patch_page_replace",
            "move_page",
            "list_pages",
            "diff_pages",
            "check_task",
            "list_tasks",
        }
        assert expected.issubset(names)


@pytest.mark.asyncio
async def test_standard_412_message_includes_read_page_pointer() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {"name": "Foo.md", "content": "body", "if_match": "*"},
        )

    assert result.is_error is True
    text = _text(result)
    assert text.startswith(
        "Error executing tool write_page: precondition failed; "
        "check if_match/if_none_match"
    )
    assert 'read_page("Foo.md") for the current etag and re-issue' in text
    assert "[concurrent_edit_hint:" not in text


@pytest.mark.asyncio
async def test_standard_412_pointer_uses_resolved_name_after_t39() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {"name": "Foo", "content": "body", "if_match": "*"},
        )

    assert result.is_error is True
    text = _text(result)
    assert 'read_page("Foo.md")' in text
    assert 'read_page("Foo")' not in text


@pytest.mark.asyncio
async def test_concurrent_edit_message_includes_current_etag() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(200, headers={"ETag": '"v1"'})
        return httpx.Response(200, headers={"ETag": '"new"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {
                "name": "index.md",
                "content": "body",
                "if_match": '"v1"',
            },
        )

    assert result.is_error is True
    text = _text(result)
    assert 'current etag is "new"' in text
    assert '"v1"' in text
    assert "on index.md" in text


@pytest.mark.asyncio
async def test_concurrent_edit_message_includes_if_match_retry_form() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(200, headers={"ETag": '"v1"'})
        return httpx.Response(200, headers={"ETag": '"new"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {
                "name": "index.md",
                "content": "body",
                "if_match": '"v1"',
            },
        )

    assert result.is_error is True
    text = _text(result)
    assert 'if_match="new"' in text


@pytest.mark.asyncio
async def test_concurrent_edit_hint_marker_still_appends() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        for i in range(3):
            result = await client.call_tool(
                "write_page",
                {"name": "Foo.md", "content": "x", "if_match": "*"},
            )
            assert result.is_error is True
            text = _text(result)
            assert (
                "precondition failed; check if_match/if_none_match; "
                'read_page("Foo.md") for the current etag and re-issue'
            ) in text
            assert "[concurrent_edit_hint:" not in text

        result = await client.call_tool(
            "write_page",
            {"name": "Foo.md", "content": "x", "if_match": "*"},
        )
    assert result.is_error is True
    text = _text(result)
    assert 'read_page("Foo.md") for the current etag and re-issue' in text
    assert "[concurrent_edit_hint: true]" in text
    assert text.index('read_page("Foo.md")') < text.index(
        "[concurrent_edit_hint:"
    )


@pytest.mark.asyncio
async def test_concurrent_edit_message_uses_resolved_name() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(200, headers={"ETag": '"v1"'})
        return httpx.Response(200, headers={"ETag": '"new"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {
                "name": "Foo",
                "content": "body",
                "if_match": '"v1"',
            },
        )

    assert result.is_error is True
    text = _text(result)
    assert "on Foo.md:" in text
    assert "on Foo:" not in text


@pytest.mark.asyncio
async def test_standard_412_pointer_omitted_for_empty_name() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_pages", {})

    assert result.is_error is True
    text = _text(result)
    assert text.startswith(
        "Error executing tool list_pages: precondition failed; "
        "check if_match/if_none_match"
    )
    assert "read_page(" not in text
    assert "[concurrent_edit_hint:" not in text


@pytest.mark.asyncio
async def test_silent_overwrite_passes_on_read_modify_write_byte_growth() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            if not getattr(handler, "read_done", False):
                handler.read_done = True  # type: ignore[attr-defined]
                return httpx.Response(
                    200,
                    text="x" * 100,
                    headers={"X-Content-Length": "100"},
                )
            return httpx.Response(
                200,
                text="x" * 151,
                headers={"X-Content-Length": "151"},
            )
        if request.method == "PUT":
            return httpx.Response(
                200,
                headers={"X-Content-Length": "151"},
            )
        return httpx.Response(404)

    handler.read_done = False  # type: ignore[attr-defined]

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "y" * 50},
        )

    assert result.is_error is False
    payload = _payload(result) or {}
    assert payload.get("name") == "index.md"
    assert payload.get("size_bytes") == 151


@pytest.mark.asyncio
async def test_silent_overwrite_still_detects_concurrent_edit_after_put() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(
                200, headers={"ETag": '"v1"'}
            )
        return httpx.Response(
            200, headers={"ETag": '"new"'}
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {"name": "index.md", "content": "body", "if_match": '"v1"'},
        )

    assert result.is_error is True
    assert "concurrent edit detected" in _text(result)


@pytest.mark.asyncio
async def test_silent_overwrite_passes_for_write_page_same_body_back() -> None:
    pre_mtime = "1700000000000"
    post_mtime = "1700000001000"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and not getattr(handler, "read_done", False):
            handler.read_done = True  # type: ignore[attr-defined]
            return httpx.Response(
                200,
                text="body",
                headers={
                    "X-Last-Modified": pre_mtime,
                    "X-Content-Length": "4",
                },
            )
        if request.method == "PUT":
            return httpx.Response(
                200,
                headers={
                    "X-Last-Modified": post_mtime,
                    "X-Content-Length": "4",
                },
            )
        return httpx.Response(
            200,
            text="body",
            headers={
                "X-Last-Modified": post_mtime,
                "X-Content-Length": "4",
            },
        )

    handler.read_done = False  # type: ignore[attr-defined]

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        read = await client.call_tool("read_page", {"name": "index.md"})
        read_etag = (_payload(read) or {}).get("etag")
        assert read_etag is not None
        result = await client.call_tool(
            "write_page",
            {"name": "index.md", "content": "body", "if_match": read_etag},
        )

    assert result.is_error is False
    payload = _payload(result) or {}
    assert payload.get("etag") == '"4"'


@pytest.mark.asyncio
async def test_silent_overwrite_passes_for_patch_page_lines_growing_page() -> None:
    request_count = {"get": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            request_count["get"] += 1
            if request_count["get"] == 1:
                return httpx.Response(
                    200,
                    text="a\nb\nc\nd\n",
                    headers={"X-Content-Length": "8"},
                )
            return httpx.Response(
                200,
                text="A-LONG\nb\nc\nd\n",
                headers={"X-Content-Length": "16"},
            )
        if request.method == "PUT":
            return httpx.Response(
                200,
                headers={"X-Content-Length": "16"},
            )
        return httpx.Response(404)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_lines",
            {
                "name": "index.md",
                "start_line": 1,
                "end_line": 1,
                "new_content": "A-LONG",
            },
        )

    assert result.is_error is False
    payload = _payload(result) or {}
    assert payload.get("name") == "index.md"
    assert isinstance(payload.get("size_bytes"), int)
    assert payload.get("size_bytes") > 8


@pytest.mark.asyncio
async def test_silent_overwrite_message_uses_post_write_etag_for_expected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(
                200, headers={"ETag": '"we-wrote"'}
            )
        return httpx.Response(
            200, headers={"ETag": '"concurrent-wrote"'}
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "write_page",
            {
                "name": "index.md",
                "content": "body",
                "if_match": '"caller-read"',
            },
        )

    assert result.is_error is True
    text = _text(result)
    assert '"we-wrote"' in text
    assert '"concurrent-wrote"' in text
    assert '"caller-read"' not in text
    assert "since we wrote at" in text


@pytest.mark.asyncio
async def test_auto_retry_succeeds_on_first_concurrent_edit() -> None:
    state = {"get_count": 0, "put_count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            state["get_count"] += 1
            if state["get_count"] <= 2:
                if state["get_count"] == 1:
                    return httpx.Response(
                        200,
                        text="alpha\nbeta\n",
                        headers={"X-Content-Length": "11"},
                    )
                return httpx.Response(
                    200,
                    text="alpha\nbeta\nMUTATED\n",
                    headers={"X-Content-Length": "20"},
                )
            if state["get_count"] == 3:
                return httpx.Response(
                    200,
                    text="alpha\nbeta\nMUTATED\n",
                    headers={"X-Content-Length": "20"},
                )
            return httpx.Response(
                200,
                text="alpha\nbeta\nMUTATED\nappended\n",
                headers={"X-Content-Length": "28"},
            )
        if request.method == "PUT":
            state["put_count"] += 1
            size = 17 if state["put_count"] == 1 else 28
            return httpx.Response(
                200,
                headers={"X-Content-Length": str(size)},
            )
        return httpx.Response(404)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "appended\n"},
        )

    assert result.is_error is False
    payload = _payload(result) or {}
    assert payload.get("size_bytes") == 28


@pytest.mark.asyncio
async def test_auto_retry_exhausts_after_max_retries() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                text="body\n",
                headers={"X-Content-Length": "5"},
            )
        if request.method == "PUT":
            return httpx.Response(
                200, headers={"X-Content-Length": "11"}
            )
        return httpx.Response(404)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "appended\n", "max_retries": 2},
        )

    assert result.is_error is True
    assert "concurrent edit detected" in _text(result)


@pytest.mark.asyncio
async def test_auto_retry_reruns_when_the_server_refuses_the_fresh_etag() -> None:
    """A 412 on the etag the bridge just read is a race, and gets re-read.

    SilverBullet 2.12.1 and 3.0.1 evaluate ``If-Match``. An edit given no
    ``if_match`` threads the etag of its own read into the write, so a 412
    there means another writer landed in between.
    """
    gets = 0
    puts: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal gets
        if request.method == "GET":
            gets += 1
            return httpx.Response(
                200, text=f"body {gets}\n", headers={"ETag": f'"v{gets}"'}
            )
        if request.method == "PUT":
            puts.append(request.headers.get("If-Match"))
            if len(puts) == 1:
                return httpx.Response(412, text="Precondition Failed")
            return httpx.Response(200, headers={"ETag": '"v3"'})
        return httpx.Response(404)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page", {"name": "index.md", "text": "appended"}
        )

    assert result.is_error is False
    assert puts == ['"v1"', '"v2"']
    assert _payload(result)["size_bytes"] == len("body 2\nappended")


@pytest.mark.asyncio
async def test_auto_retry_leaves_a_caller_supplied_412_alone() -> None:
    """A 412 on an ``if_match`` the caller passed is the caller's to resolve."""
    puts: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="body\n", headers={"ETag": '"v1"'})
        if request.method == "PUT":
            puts.append(request.headers.get("If-Match"))
            return httpx.Response(412, text="Precondition Failed")
        return httpx.Response(404)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {"name": "index.md", "text": "appended", "if_match": '"stale"'},
        )

    assert result.is_error is True
    assert "precondition failed" in _text(result)
    assert puts == ['"stale"']


@pytest.mark.asyncio
async def test_auto_retry_passes_through_non_concurrent_edit_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200, text="alpha\ngamma\n", headers={"ETag": '"v1"'}
            )
        if request.method == "PUT":
            raise AssertionError("PUT should not be called")
        return httpx.Response(404)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "beta-not-in-body",
                "new_string": "BETA",
            },
        )

    assert result.is_error is True
    assert "find not found in body" in _text(result)


@pytest.mark.asyncio
async def test_auto_retry_opt_out_via_max_retries_zero() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200, text="body\n", headers={"X-Content-Length": "5"}
            )
        if request.method == "PUT":
            return httpx.Response(
                200, headers={"X-Content-Length": "11"}
            )
        return httpx.Response(404)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "append_to_page",
            {
                "name": "index.md",
                "text": "appended\n",
                "max_retries": 0,
            },
        )

    assert result.is_error is True
    assert "concurrent edit detected" in _text(result)


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_auto_retry_propagates_find_not_found_after_retry() -> None:
    state = {"get_count": 0, "put_count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            state["get_count"] += 1
            if state["get_count"] <= 2:
                if state["get_count"] == 1:
                    return httpx.Response(
                        200,
                        text="alpha\nbeta\ngamma\n",
                        headers={"X-Content-Length": "18"},
                    )
                return httpx.Response(
                    200,
                    text="alpha\ndelta\ngamma\n",
                    headers={"X-Content-Length": "18"},
                )
            return httpx.Response(
                200,
                text="alpha\ndelta\ngamma\n",
                headers={"X-Content-Length": "18"},
            )
        if request.method == "PUT":
            state["put_count"] += 1
            return httpx.Response(
                200, headers={"X-Content-Length": "24"}
            )
        return httpx.Response(404)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "patch_page_replace",
            {
                "name": "index.md",
                "find": "beta",
                "new_string": "BETA-PATCHED",
            },
        )

    assert result.is_error is True
    text = _text(result)
    assert "find not found in body" in text
    assert state["put_count"] == 1


@pytest.mark.asyncio
async def test_three_412s_no_hint_fourth_carries_concurrent_edit_hint() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        for i in range(3):
            result = await client.call_tool(
                "write_page",
                {"name": "W36.md", "content": "x", "if_match": "*"},
            )
            assert result.is_error is True
            text = _text(result)
            assert text.startswith(
                "Error executing tool write_page: precondition "
                "failed; check if_match/if_none_match"
            )
            assert (
                'read_page("W36.md") for the current etag and re-issue'
                in text
            )
            assert "[concurrent_edit_hint:" not in text

        result = await client.call_tool(
            "write_page",
            {"name": "W36.md", "content": "x", "if_match": "*"},
        )
    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool write_page: precondition failed; "
        'check if_match/if_none_match; '
        'read_page("W36.md") for the current etag and re-issue '
        "[concurrent_edit_hint: true]"
    )


@pytest.mark.asyncio
async def test_counter_is_per_page_not_global() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        for name in ("A.md", "B.md"):
            result = await client.call_tool(
                "write_page",
                {"name": name, "content": "x", "if_match": "*"},
            )
            assert result.is_error is True
            text = _text(result)
            assert text.startswith(
                "Error executing tool write_page: precondition "
                "failed; check if_match/if_none_match"
            )
            assert (
                f'read_page("{name}") for the current etag and re-issue'
                in text
            )
            assert "[concurrent_edit_hint:" not in text


@pytest.mark.asyncio
async def test_sliding_window_evicts_old_timestamps(monkeypatch) -> None:
    real_monotonic = time.monotonic
    fake_now = [1000.0]

    def fake_monotonic() -> float:
        return fake_now[0]

    monkeypatch.setattr("mcp_silverbullet.server.time.monotonic", fake_monotonic)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(412, text="precondition failed")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        for _ in range(3):
            result = await client.call_tool(
                "write_page",
                {"name": "W36.md", "content": "x", "if_match": "*"},
            )
            assert result.is_error is True
            assert "concurrent_edit_hint" not in _text(result)

        fake_now[0] += 61.0

        result = await client.call_tool(
            "write_page",
            {"name": "W36.md", "content": "x", "if_match": "*"},
        )
    assert result.is_error is True
    text = _text(result)
    assert text.startswith(
        "Error executing tool write_page: precondition failed; "
        "check if_match/if_none_match"
    )
    assert (
        'read_page("W36.md") for the current etag and re-issue'
        in text
    )
    assert "concurrent_edit_hint" not in text


@pytest.mark.asyncio
async def test_successful_write_after_412s_carries_no_hint() -> None:
    from mcp_silverbullet.server import _CONTENTION_THRESHOLD

    put_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal put_count
        if request.method == "PUT":
            put_count += 1
            if put_count <= _CONTENTION_THRESHOLD:
                return httpx.Response(412, text="precondition failed")
            return httpx.Response(
                200,
                headers={"ETag": '"v1"', "X-Content-Length": "1"},
            )
        return httpx.Response(
            200,
            text="x",
            headers={"ETag": '"v1"', "X-Content-Length": "1"},
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        for _ in range(_CONTENTION_THRESHOLD):
            result = await client.call_tool(
                "write_page",
                {"name": "W36.md", "content": "y", "if_match": "*"},
            )
            assert result.is_error is True
            assert "concurrent_edit_hint" not in _text(result)

        result = await client.call_tool(
            "write_page",
            {"name": "W36.md", "content": "y", "if_match": "*"},
        )
    assert result.is_error is False
    assert "concurrent_edit_hint" not in _text(result)


_T43_CF_BODY = (
    '{"type":"https://...","title":"Error 502: Bad gateway",'
    '"status":502,"detail":"...","instance":"a33e...",'
    '"error_code":502,"error_name":"origin_bad_gateway",'
    '"error_category":"origin","ray_id":"a33e...",'
    '"timestamp":"2026-08-31T19:40:15Z","zone":"sb.kesor.net",'
    '"cloudflare_error":true,"retryable":true,"retry_after":60,'
    '"owner_action_required":true,"what_you_should_do":"**Wait '
    'and retry.**...","footer":"..."}'
)


@pytest.mark.asyncio
async def test_cf_5xx_envelope_attaches_cf_hint_to_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text=_T43_CF_BODY)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "Foo"})
    assert result.is_error is True
    text = _text(result)
    assert text.startswith(
        "Error executing tool read_page: silverbullet error: 502"
    )
    assert "[cf_hint: " in text
    start = text.index("[cf_hint: ") + len("[cf_hint: ")
    end = text.rindex("]")
    payload = json.loads(text[start:end])
    assert payload == {
        "retry_after": 60,
        "error_code": 502,
        "title": "Error 502: Bad gateway",
    }


@pytest.mark.asyncio
async def test_non_cf_5xx_envelope_carries_no_cf_hint() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="internal server error plain text")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "Foo"})
    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool read_page: silverbullet error: 500"
    )
    assert "[cf_hint" not in _text(result)


@pytest.mark.asyncio
async def test_5xx_with_non_cf_json_body_carries_no_cf_hint() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text='{"error": "internal", "code": 500}')

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "Foo"})
    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool read_page: silverbullet error: 502"
    )
    assert "[cf_hint" not in _text(result)


@pytest.mark.asyncio
async def test_5xx_with_empty_body_carries_no_cf_hint() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="")

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "Foo"})
    assert result.is_error is True
    assert _text(result) == (
        "Error executing tool read_page: silverbullet error: 502"
    )
    assert "[cf_hint" not in _text(result)


@pytest.mark.asyncio
async def test_cf_body_without_retry_after_surfaces_field_as_none() -> None:
    body = (
        '{"cloudflare_error":true,"error_code":504,'
        '"title":"Error 504: Gateway timeout"}'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(504, text=body)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "Foo"})
    assert result.is_error is True
    text = _text(result)
    assert text.startswith(
        "Error executing tool read_page: silverbullet error: 504"
    )
    assert "[cf_hint: " in text
    start = text.index("[cf_hint: ") + len("[cf_hint: ")
    end = text.rindex("]")
    payload = json.loads(text[start:end])
    assert payload == {
        "retry_after": None,
        "error_code": 504,
        "title": "Error 504: Gateway timeout",
    }


@pytest.mark.asyncio
async def test_successful_write_after_5xx_carries_no_cf_hint() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            if not getattr(handler, "_first_read_done", False):
                handler._first_read_done = True  # type: ignore[attr-defined]
                return httpx.Response(502, text=_T43_CF_BODY)
            return httpx.Response(
                200,
                text="# hello",
                headers={
                    "ETag": '"v1"',
                    "X-Last-Modified": "1700000000123",
                    "X-Content-Length": "7",
                },
            )
        return httpx.Response(
            200,
            headers={"ETag": '"v2"', "X-Content-Length": "12"},
        )

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "Foo"})
        assert result.is_error is True
        assert "[cf_hint: " in _text(result)

        result = await client.call_tool("read_page", {"name": "Foo"})
        assert result.is_error is False
        assert "[cf_hint" not in _text(result)

        result = await client.call_tool(
            "write_page",
            {"name": "Foo", "content": "# hello"},
        )
        assert result.is_error is False
        assert "[cf_hint" not in _text(result)


@pytest.mark.asyncio
async def test_results_are_sent_once_as_text_without_structured_copy() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="x" * 3000, headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("read_page", {"name": "big"})
    assert result.structured_content is None
    assert len(result.content) == 1
    assert _payload(result)["body"] == "x" * 3000


@pytest.mark.asyncio
async def test_read_page_pages_large_bodies() -> None:
    body = "a" * 20 + "é" * 20

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=body, headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        first = _payload(
            await client.call_tool("read_page", {"name": "big", "max_bytes": 30})
        )
        assert first["complete"] is False
        assert first["body"] == "a" * 20 + "é" * 5
        assert first["next_offset"] == 25
        assert first["total_chars"] == 40
        parts = [first["body"]]
        offset = first["next_offset"]
        while offset is not None:
            chunk = _payload(
                await client.call_tool(
                    "read_page", {"name": "big", "offset": offset, "max_bytes": 30}
                )
            )
            assert chunk["complete"] is False
            parts.append(chunk["body"])
            offset = chunk["next_offset"]
        assert "".join(parts) == body
        whole = _payload(await client.call_tool("read_page", {"name": "big"}))
        assert whole["complete"] is True and whole["body"] == body


@pytest.mark.asyncio
async def test_list_pages_is_one_block_and_paginates() -> None:
    rows = [
        {"name": f"P/{i:03d}.md", "lastModified": 1, "created": 1, "size": 1}
        for i in range(120)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=rows)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_pages", {"prefix": "P/"})
        assert len(result.content) == 1
        page1 = _payload(result)
        assert page1["total"] == 120
        assert len(page1["result"]) == 50
        assert page1["next_offset"] == 50
        page3 = _payload(
            await client.call_tool("list_pages", {"prefix": "P/", "offset": 100})
        )
        assert [r["name"] for r in page3["result"]][-1] == "P/119.md"
        assert page3["next_offset"] is None


@pytest.mark.asyncio
async def test_page_exists_keeps_result_wrapper_shape() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("page_exists", {"name": "nope"})
    assert _payload(result) == {"result": False}


@pytest.mark.asyncio
async def test_dotted_page_name_resolves_to_md_file() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/.fs/Deep Dive.shortlist.md"
        return httpx.Response(200, text="ok", headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "read_page", {"name": "Deep Dive.shortlist"}
        )
    assert _payload(result)["body"] == "ok"


@pytest.mark.asyncio
async def test_read_page_chunk_bound_holds_on_the_wire() -> None:
    body = ('"quoted line\\n' * 60) + ("日本語のテキスト\n" * 20)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=body, headers={"ETag": '"v1"'})

    server = _build(handler)
    max_bytes = 400
    envelope_bytes = 600
    parts = []
    offset = 0
    async with Client(server, raise_exceptions=True) as client:
        while offset is not None:
            result = await client.call_tool(
                "read_page",
                {"name": "big", "offset": offset, "max_bytes": max_bytes},
            )
            text = result.content[0].text
            assert len(text.encode("utf-8")) <= max_bytes + envelope_bytes
            chunk = json.loads(text)
            parts.append(chunk["body"])
            offset = chunk["next_offset"]

    assert "".join(parts) == body


@pytest.mark.asyncio
async def test_read_page_chunk_always_advances() -> None:
    body = "é\nx"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=body, headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        first = _payload(
            await client.call_tool("read_page", {"name": "x", "max_bytes": 1})
        )
        assert first["body"] == "é"
        assert first["next_offset"] == 1
        second = _payload(
            await client.call_tool(
                "read_page", {"name": "x", "offset": 1, "max_bytes": 1}
            )
        )
        assert second["body"] == "\n"
        assert second["next_offset"] == 2


@pytest.mark.asyncio
async def test_read_page_rejects_bad_paging_before_sb_round_trip() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, text="body", headers={"ETag": '"v1"'})

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        for args in ({"offset": -1}, {"max_bytes": 0}):
            result = await client.call_tool("read_page", {"name": "x", **args})
            assert result.is_error is True
            assert _text(result) == (
                "Error executing tool read_page: "
                + ("offset must be >= 0" if "offset" in args else "max_bytes must be >= 1")
            )

    assert seen == []


@pytest.mark.asyncio
async def test_list_pages_rejects_bad_paging_before_sb_round_trip() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json=[])

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        for args in ({"offset": -1}, {"limit": 0}):
            result = await client.call_tool("list_pages", args)
            assert result.is_error is True
            assert _text(result) == (
                "Error executing tool list_pages: "
                + ("offset must be >= 0" if "offset" in args else "limit must be >= 1")
            )

    assert seen == []


@pytest.mark.asyncio
async def test_list_pages_sorts_rows_by_name() -> None:
    rows = [
        {"name": "zeta.md", "size": 1},
        {"name": "alpha.md", "size": 1},
        {"name": "Mid/beta.md", "size": 1},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=rows)

    server = _build(handler)
    async with Client(server, raise_exceptions=True) as client:
        first = _payload(await client.call_tool("list_pages", {"limit": 2}))
        second = _payload(
            await client.call_tool("list_pages", {"offset": 2, "limit": 2})
        )

    assert [row["name"] for row in first["result"]] == ["Mid/beta.md", "alpha.md"]
    assert first["next_offset"] == 2
    assert [row["name"] for row in second["result"]] == ["zeta.md"]
    assert second["next_offset"] is None

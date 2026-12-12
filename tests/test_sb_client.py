from __future__ import annotations

import json

import httpx2 as httpx
import pytest

from mcp_silverbullet.sb_client import (
    BodyTooLarge,
    PageMeta,
    PageNotFound,
    PreconditionFailed,
    SBClient,
    ServerError,
    _parse_cf_error,
    synthesize_etag,
)


TOKEN = "test-secret-do-not-use-in-prod"
BASE = "http://sb.test"


def _client(handler) -> SBClient:
    transport = httpx.MockTransport(handler)
    sb = SBClient.__new__(SBClient)
    sb._client = httpx.AsyncClient(
        base_url=BASE,
        headers={"Authorization": f"Bearer {TOKEN}"},
        transport=transport,
    )
    return sb


@pytest.mark.asyncio
async def test_read_page_returns_body_on_200() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/.fs/index"
        return httpx.Response(200, text="# hello")

    async with _client(handler) as sb:
        page = await sb.read_page("index")

    assert page.body == "# hello"
    assert page.name == "index"
    assert page.etag is None
    assert page.size_bytes is None
    assert page.last_modified_ms is None
    assert page.created_ms is None


@pytest.mark.asyncio
async def test_read_page_extracts_meta_from_response_headers() -> None:
    headers = {
        "ETag": '"abc123"',
        "X-Created": "1700000000000",
        "X-Last-Modified": "1700000000123",
        "X-Content-Length": "42",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="# hello", headers=headers)

    async with _client(handler) as sb:
        page = await sb.read_page("index")

    assert page.etag == '"abc123"'
    assert page.created_ms == 1700000000000
    assert page.last_modified_ms == 1700000000123
    assert page.size_bytes == 42
    assert page.body == "# hello"


@pytest.mark.asyncio
async def test_read_page_tolerates_non_numeric_x_meta_headers() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="body",
            headers={
                "X-Created": "not-a-number",
                "X-Last-Modified": "1700000000123",
                "X-Content-Length": "also-not-a-number",
            },
        )

    async with _client(handler) as sb:
        page = await sb.read_page("index")

    assert page.created_ms is None
    assert page.last_modified_ms == 1700000000123
    assert page.size_bytes is None
    assert page.body == "body"


@pytest.mark.asyncio
async def test_read_page_raises_page_not_found_on_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    async with _client(handler) as sb:
        with pytest.raises(PageNotFound):
            await sb.read_page("missing")


@pytest.mark.asyncio
async def test_read_page_raises_server_error_on_5xx() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream gone")

    async with _client(handler) as sb:
        with pytest.raises(ServerError):
            await sb.read_page("anything")


@pytest.mark.asyncio
async def test_write_page_round_trip_body_and_returns_etag() -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(request.headers)
        return httpx.Response(
            200,
            headers={
                "ETag": '"abc123"',
                "X-Last-Modified": "1700000000123",
                "X-Created": "1700000000000",
            },
        )

    async with _client(handler) as sb:
        meta = await sb.write_page("index", "# new body")

    assert isinstance(meta, PageMeta)
    assert meta.name == "index"
    assert meta.etag == '"abc123"'
    assert meta.last_modified_ms == 1700000000123
    assert meta.created_ms == 1700000000000
    assert meta.size_bytes == 10
    assert captured["x-source"] == "external"
    assert captured["x-permission"] == "rw"
    assert captured["content-type"] == "text/markdown"
    assert captured["x-created"] == captured["x-last-modified"]
    assert int(captured["x-created"]) > 0
    assert captured["x-content-length"] == "10"


@pytest.mark.asyncio
async def test_write_page_size_bytes_from_request_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"ETag": '"v1"'})

    body = "héllo"
    async with _client(handler) as sb:
        meta = await sb.write_page("index", body)

    assert meta.size_bytes == 6


@pytest.mark.asyncio
async def test_write_page_meta_is_none_when_response_headers_stripped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    async with _client(handler) as sb:
        meta = await sb.write_page("index", "body")

    assert meta.etag is None
    assert meta.last_modified_ms is None
    assert meta.created_ms is None
    assert meta.size_bytes == 4


@pytest.mark.asyncio
async def test_write_page_sends_if_match_header() -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(request.headers)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    async with _client(handler) as sb:
        await sb.write_page("index", "body", if_match='"v1"')

    assert captured["if-match"] == '"v1"'


@pytest.mark.asyncio
async def test_write_page_sends_if_none_match_star() -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(request.headers)
        return httpx.Response(200, headers={"ETag": '"v1"'})

    async with _client(handler) as sb:
        await sb.write_page("new", "body", if_none_match=True)

    assert captured["if-none-match"] == "*"
    assert "if-match" not in {k.lower() for k in captured}


@pytest.mark.asyncio
async def test_write_page_if_match_wins_over_if_none_match() -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(request.headers)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    async with _client(handler) as sb:
        await sb.write_page("index", "body", if_match='"v1"', if_none_match=True)

    assert captured["if-match"] == '"v1"'
    assert "if-none-match" not in {k.lower() for k in captured}


@pytest.mark.asyncio
async def test_write_page_body_is_utf8_markdown() -> None:
    received: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        received.append(request.content)
        return httpx.Response(200, headers={"ETag": '"v1"'})

    body = "# héllo\n\nπ=3.14\n"
    async with _client(handler) as sb:
        await sb.write_page("unicode", body)

    assert received[0] == body.encode("utf-8")


@pytest.mark.asyncio
async def test_write_page_x_content_length_matches_utf8_byte_count() -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(request.headers)
        return httpx.Response(200, headers={"ETag": '"v1"'})

    body = "éπ\n"
    async with _client(handler) as sb:
        await sb.write_page("unicode", body)

    assert len(body) == 3
    assert len(body.encode("utf-8")) == 5
    assert captured["x-content-length"] == "5"


@pytest.mark.asyncio
async def test_write_page_raises_page_not_found_on_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    async with _client(handler) as sb:
        with pytest.raises(PageNotFound):
            await sb.write_page("missing", "body")


@pytest.mark.asyncio
async def test_write_page_raises_precondition_failed_on_412() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(412, text="precondition failed")

    async with _client(handler) as sb:
        with pytest.raises(PreconditionFailed):
            await sb.write_page("index", "body", if_match="*")


@pytest.mark.asyncio
async def test_write_page_raises_body_too_large_on_413() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(413, text="body too large")

    async with _client(handler) as sb:
        with pytest.raises(BodyTooLarge):
            await sb.write_page("index", "x" * 1024)


@pytest.mark.asyncio
async def test_write_page_raises_server_error_on_5xx() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    async with _client(handler) as sb:
        with pytest.raises(ServerError):
            await sb.write_page("index", "body")


def test_synthesize_etag_returns_size_only_form_when_size_present() -> None:
    assert synthesize_etag(1700000000123, 42) == '"42"'


def test_synthesize_etag_returns_none_when_size_missing() -> None:
    assert synthesize_etag(1700000000123, None) is None


def test_synthesize_etag_returns_none_when_both_fields_missing() -> None:
    assert synthesize_etag(None, None) is None


def test_synthesize_etag_returns_size_form_when_only_size_present() -> None:
    assert synthesize_etag(None, 42) == '"42"'


@pytest.mark.asyncio
async def test_write_page_meta_etag_synthesized_when_etag_header_missing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "X-Last-Modified": "1700000000123",
                "X-Content-Length": "10",
            },
        )

    async with _client(handler) as sb:
        meta = await sb.write_page("index", "# new body")

    assert meta.etag == '"10"'
    assert meta.last_modified_ms == 1700000000123
    assert meta.size_bytes == 10


@pytest.mark.asyncio
async def test_read_page_meta_etag_synthesized_when_etag_header_missing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="body",
            headers={
                "X-Last-Modified": "1700000000123",
                "X-Content-Length": "4",
            },
        )

    async with _client(handler) as sb:
        page = await sb.read_page("index")

    assert page.etag == '"4"'


@pytest.mark.asyncio
async def test_synthesized_etag_is_stable_across_re_reads_of_same_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if handler.read_count == 0:
            handler.read_count += 1
            mtime = "1700000000000"
        else:
            mtime = "1700000001000"
        return httpx.Response(
            200,
            text="body",
            headers={
                "X-Last-Modified": mtime,
                "X-Content-Length": "4",
            },
        )

    handler.read_count = 0  # type: ignore[attr-defined]

    async with _client(handler) as sb:
        first = await sb.read_page("index")
        second = await sb.read_page("index")

    assert first.etag == second.etag == '"4"'


@pytest.mark.asyncio
async def test_synthesized_etag_differs_when_body_changes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(
                200,
                text="body_b is longer body",
                headers={
                    "X-Last-Modified": "1700000001000",
                    "X-Content-Length": "23",
                },
            )
        if handler.get_count == 0:
            handler.get_count += 1
            text = "body"
            size = "4"
        else:
            text = "body_b is longer body"
            size = "23"
        return httpx.Response(
            200,
            text=text,
            headers={
                "X-Last-Modified": "1700000001000",
                "X-Content-Length": size,
            },
        )

    handler.get_count = 0  # type: ignore[attr-defined]

    async with _client(handler) as sb:
        first = await sb.read_page("index")
        concurrent_write = await sb.write_page("index", "body_b is longer body")
        post_read = await sb.read_page("index")

    assert first.etag is not None
    assert concurrent_write.etag is not None
    assert post_read.etag is not None
    assert first.etag == '"4"'
    assert concurrent_write.etag == '"23"'
    assert post_read.etag == '"23"'
    assert concurrent_write.etag != first.etag
    assert post_read.etag != first.etag


@pytest.mark.asyncio
async def test_real_etag_wins_over_synthesis_when_both_present() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="body",
            headers={
                "ETag": '"real-etag"',
                "X-Last-Modified": "1700000000123",
                "X-Content-Length": "4",
            },
        )

    async with _client(handler) as sb:
        page = await sb.read_page("index")

    assert page.etag == '"real-etag"'


@pytest.mark.asyncio
async def test_delete_page_round_trip_and_returns_etag() -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(request.headers)
        return httpx.Response(200, headers={"ETag": '"abc123"'})

    async with _client(handler) as sb:
        meta = await sb.delete_page("index")

    assert meta.etag == '"abc123"'
    assert meta.name == "index"
    assert meta.size_bytes is None
    assert meta.last_modified_ms is None
    assert meta.created_ms is None
    assert captured["x-source"] == "external"
    assert "x-permission" not in {k.lower() for k in captured}
    assert "if-match" not in {k.lower() for k in captured}


@pytest.mark.asyncio
async def test_delete_page_uses_delete_method() -> None:
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return httpx.Response(200, headers={"ETag": '"v1"'})

    async with _client(handler) as sb:
        await sb.delete_page("index")

    assert seen == [("DELETE", "/.fs/index")]


@pytest.mark.asyncio
async def test_delete_page_forwards_if_match_star() -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(request.headers)
        return httpx.Response(200, headers={"ETag": '"v1"'})

    async with _client(handler) as sb:
        await sb.delete_page("index", if_match="*")

    assert captured["if-match"] == "*"


@pytest.mark.asyncio
async def test_delete_page_forwards_if_match_etag() -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(request.headers)
        return httpx.Response(200, headers={"ETag": '"v2"'})

    async with _client(handler) as sb:
        await sb.delete_page("index", if_match='"v1"')

    assert captured["if-match"] == '"v1"'


@pytest.mark.asyncio
async def test_delete_page_returns_none_when_etag_header_missing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    async with _client(handler) as sb:
        meta = await sb.delete_page("anything")

    assert meta.etag is None
    assert meta.size_bytes is None
    assert meta.last_modified_ms is None
    assert meta.created_ms is None
    assert meta.name == "anything"


@pytest.mark.asyncio
async def test_delete_page_raises_page_not_found_on_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    async with _client(handler) as sb:
        with pytest.raises(PageNotFound):
            await sb.delete_page("missing")


@pytest.mark.asyncio
async def test_delete_page_raises_precondition_failed_on_412_with_star() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(412, text="precondition failed")

    async with _client(handler) as sb:
        with pytest.raises(PreconditionFailed):
            await sb.delete_page("anything", if_match="*")


@pytest.mark.asyncio
async def test_delete_page_raises_precondition_failed_on_412_with_stale_etag() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(412, text="precondition failed")

    async with _client(handler) as sb:
        with pytest.raises(PreconditionFailed):
            await sb.delete_page("index", if_match='"stale"')


@pytest.mark.asyncio
async def test_delete_page_raises_server_error_on_5xx() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    async with _client(handler) as sb:
        with pytest.raises(ServerError):
            await sb.delete_page("anything")


@pytest.mark.asyncio
async def test_exists_page_returns_true_on_200() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/.fs/index"
        return httpx.Response(200, text="# body content")

    async with _client(handler) as sb:
        assert await sb.exists_page("index") is True


@pytest.mark.asyncio
async def test_exists_page_returns_false_on_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/.fs/missing"
        return httpx.Response(404, text="page not found")

    async with _client(handler) as sb:
        assert await sb.exists_page("missing") is False


@pytest.mark.asyncio
async def test_exists_page_does_not_materialize_body_on_200() -> None:
    big_body = "x" * (1024 * 64)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=big_body)

    async with _client(handler) as sb:
        result = await sb.exists_page("big")
    assert result is True
    del big_body


@pytest.mark.asyncio
async def test_exists_page_raises_server_error_on_5xx() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    async with _client(handler) as sb:
        with pytest.raises(ServerError):
            await sb.exists_page("anything")


@pytest.mark.asyncio
async def test_exists_page_uses_get_method() -> None:
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return httpx.Response(200, text="")

    async with _client(handler) as sb:
        await sb.exists_page("index")

    assert seen == [("GET", "/.fs/index")]


@pytest.mark.asyncio
async def test_list_pages_sends_x_sync_mode() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.headers)
        return httpx.Response(200, content=b"[]")

    async with _client(handler) as sb:
        await sb.list_pages()

    assert seen["x-sync-mode"] == "1"


@pytest.mark.asyncio
async def test_list_pages_returns_file_metas() -> None:
    payload = [
        {"name": "index", "etag": '"a"', "size": 12},
        {"name": "page-2", "etag": None, "size": 7},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/.fs"
        return httpx.Response(200, content=json.dumps(payload).encode("utf-8"))

    async with _client(handler) as sb:
        result = await sb.list_pages()

    assert result == [
        PageMeta(
            name="index",
            etag='"a"',
            size_bytes=12,
            last_modified_ms=None,
            created_ms=None,
            body=None,
        ),
        PageMeta(
            name="page-2",
            etag=None,
            size_bytes=7,
            last_modified_ms=None,
            created_ms=None,
            body=None,
        ),
    ]


@pytest.mark.asyncio
async def test_list_pages_raises_server_error_on_non_array_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'{"oops": "not an array"}')

    async with _client(handler) as sb:
        with pytest.raises(ServerError):
            await sb.list_pages()


@pytest.mark.asyncio
async def test_list_pages_raises_server_error_on_5xx() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    async with _client(handler) as sb:
        with pytest.raises(ServerError):
            await sb.list_pages()


@pytest.mark.asyncio
async def test_list_pages_extracts_meta_fields_from_list_payload() -> None:
    payload = [
        {
            "name": "index",
            "etag": '"a"',
            "created": 1700000000000,
            "lastModified": 1700000000123,
            "size": 1024,
        },
        {
            "name": "page-2",
            "etag": '"b"',
            "created": 1700000001000,
            "lastModified": 1700000001123,
            "size": 2048,
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps(payload).encode("utf-8"))

    async with _client(handler) as sb:
        result = await sb.list_pages()

    assert result == [
        PageMeta(
            name="index",
            etag='"a"',
            size_bytes=1024,
            last_modified_ms=1700000000123,
            created_ms=1700000000000,
            body=None,
        ),
        PageMeta(
            name="page-2",
            etag='"b"',
            size_bytes=2048,
            last_modified_ms=1700000001123,
            created_ms=1700000001000,
            body=None,
        ),
    ]


@pytest.mark.asyncio
async def test_list_pages_tolerates_missing_and_malformed_meta_fields() -> None:
    payload = [
        {"name": "minimal"},
        {"name": "broken", "created": "nope", "lastModified": 1, "size": 2},
        {"name": "nulled", "created": None, "lastModified": None},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps(payload).encode("utf-8"))

    async with _client(handler) as sb:
        result = await sb.list_pages()

    assert result == [
        PageMeta(
            name="minimal",
            etag=None,
            size_bytes=None,
            last_modified_ms=None,
            created_ms=None,
            body=None,
        ),
        PageMeta(
            name="broken",
            etag=None,
            size_bytes=2,
            last_modified_ms=1,
            created_ms=None,
            body=None,
        ),
        PageMeta(
            name="nulled",
            etag=None,
            size_bytes=None,
            last_modified_ms=None,
            created_ms=None,
            body=None,
        ),
    ]


@pytest.mark.asyncio
async def test_list_pages_skips_rows_without_a_name() -> None:
    payload = [
        {"name": "ok", "size": 1},
        {"size": 2},
        {"name": "also-ok", "size": 3},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps(payload).encode("utf-8"))

    async with _client(handler) as sb:
        result = await sb.list_pages()

    assert [m.name for m in result] == ["ok", "also-ok"]


@pytest.mark.asyncio
async def test_read_page_meta_returns_headers_only() -> None:
    big_body = "x" * (64 * 1024)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/.fs/index"
        return httpx.Response(
            200,
            content=big_body.encode("utf-8"),
            headers={
                "ETag": '"abc123"',
                "X-Last-Modified": "1700000000123",
                "X-Created": "1700000000000",
                "X-Content-Length": str(len(big_body)),
            },
        )

    async with _client(handler) as sb:
        meta = await sb.read_page_meta("index")

    assert meta.name == "index"
    assert meta.etag == '"abc123"'
    assert meta.last_modified_ms == 1700000000123
    assert meta.created_ms == 1700000000000
    assert meta.size_bytes == len(big_body)
    assert meta.body is None


@pytest.mark.asyncio
async def test_read_page_meta_returns_nones_when_headers_stripped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content="ignored body")

    async with _client(handler) as sb:
        meta = await sb.read_page_meta("anything")

    assert meta.name == "anything"
    assert meta.etag is None
    assert meta.size_bytes is None
    assert meta.last_modified_ms is None
    assert meta.created_ms is None
    assert meta.body is None


@pytest.mark.asyncio
async def test_read_page_meta_raises_page_not_found_on_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    async with _client(handler) as sb:
        with pytest.raises(PageNotFound):
            await sb.read_page_meta("missing")


@pytest.mark.asyncio
async def test_read_page_meta_safe_returns_none_on_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="page not found")

    async with _client(handler) as sb:
        result = await sb.read_page_meta_safe("missing")

    assert result is None


@pytest.mark.asyncio
async def test_read_page_meta_safe_returns_none_on_5xx() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream gone")

    async with _client(handler) as sb:
        result = await sb.read_page_meta_safe("anything")

    assert result is None


@pytest.mark.asyncio
async def test_read_page_meta_safe_returns_none_on_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated")

    async with _client(handler) as sb:
        result = await sb.read_page_meta_safe("anything")

    assert result is None


@pytest.mark.asyncio
async def test_read_page_meta_safe_returns_meta_on_200() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content="body bytes we never want to see",
            headers={"ETag": '"abc"', "X-Content-Length": "100"},
        )

    async with _client(handler) as sb:
        result = await sb.read_page_meta_safe("index")

    assert result is not None
    assert result.name == "index"
    assert result.etag == '"abc"'
    assert result.size_bytes == 100
    assert result.body is None


@pytest.mark.asyncio
async def test_inbound_bearer_is_forwarded_to_sb() -> None:
    seen_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization", ""))
        return httpx.Response(200, content=b"[]")

    async with _client(handler) as sb:
        await sb.list_pages()

    assert seen_auth[0] == f"Bearer {TOKEN}"


_CF_BODY = (
    '{"type":"https://...","title":"Error 502: Bad gateway",'
    '"status":502,"detail":"...","instance":"a33e...",'
    '"error_code":502,"error_name":"origin_bad_gateway",'
    '"error_category":"origin","ray_id":"a33e...",'
    '"timestamp":"2026-08-31T19:40:15Z","zone":"sb.kesor.net",'
    '"cloudflare_error":true,"retryable":true,"retry_after":60,'
    '"owner_action_required":true,"what_you_should_do":"**Wait '
    'and retry.**...","footer":"..."}'
)


def test_parse_cf_error_returns_hint_for_cf_shaped_body() -> None:
    hint = _parse_cf_error(_CF_BODY)
    assert hint == {
        "retry_after": 60,
        "error_code": 502,
        "title": "Error 502: Bad gateway",
    }


def test_parse_cf_error_returns_none_for_empty_body() -> None:
    assert _parse_cf_error("") is None
    assert _parse_cf_error(None) is None


def test_parse_cf_error_returns_none_for_non_json_body() -> None:
    assert _parse_cf_error("bad gateway") is None
    assert _parse_cf_error("<html><body>502 Bad Gateway</body></html>") is None


def test_parse_cf_error_returns_none_for_random_json_without_cf_markers() -> None:
    assert _parse_cf_error('{"error": "internal", "code": 500}') is None
    assert _parse_cf_error('{"detail": "upstream timeout"}') is None


def test_parse_cf_error_keeps_retry_after_field_even_when_omitted_upstream() -> None:
    body = (
        '{"cloudflare_error":true,"error_code":504,'
        '"title":"Error 504: Gateway timeout"}'
    )
    hint = _parse_cf_error(body)
    assert hint == {
        "retry_after": None,
        "error_code": 504,
        "title": "Error 504: Gateway timeout",
    }


def test_parse_cf_error_coerces_string_error_code_to_int() -> None:
    body = (
        '{"cloudflare_error":true,"error_code":"503",'
        '"retry_after":30,"title":"Error 503"}'
    )
    assert _parse_cf_error(body) == {
        "retry_after": 30,
        "error_code": 503,
        "title": "Error 503",
    }
    body_bad = '{"cloudflare_error":true,"error_code":"foo","title":"x"}'
    assert _parse_cf_error(body_bad) == {
        "retry_after": None,
        "error_code": "foo",
        "title": "x",
    }


def test_parse_cf_error_tolerates_top_level_non_object() -> None:
    assert _parse_cf_error("[]") is None
    assert _parse_cf_error("null") is None
    assert _parse_cf_error("42") is None


@pytest.mark.asyncio
async def test_5xx_response_populates_cf_hint_on_server_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text=_CF_BODY)

    async with _client(handler) as sb:
        with pytest.raises(ServerError) as ei:
            await sb.read_page("Foo")
    assert str(ei.value) == "silverbullet error: 502"
    assert ei.value.cf_hint == {
        "retry_after": 60,
        "error_code": 502,
        "title": "Error 502: Bad gateway",
    }


@pytest.mark.asyncio
async def test_5xx_response_leaves_cf_hint_none_for_non_cf_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="internal server error plain text")

    async with _client(handler) as sb:
        with pytest.raises(ServerError) as ei:
            await sb.read_page("Foo")
    assert str(ei.value) == "silverbullet error: 500"
    assert ei.value.cf_hint is None


@pytest.mark.asyncio
async def test_5xx_response_leaves_cf_hint_none_for_empty_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="")

    async with _client(handler) as sb:
        with pytest.raises(ServerError) as ei:
            await sb.read_page("Foo")
    assert str(ei.value) == "silverbullet error: 502"
    assert ei.value.cf_hint is None


@pytest.mark.asyncio
async def test_5xx_response_cf_hint_threads_to_every_write_tool() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text=_CF_BODY)

    async with _client(handler) as sb:
        for call in (
            ("read_page", lambda sb: sb.read_page("Foo")),
            ("write_page", lambda sb: sb.write_page("Foo", "body")),
            ("delete_page", lambda sb: sb.delete_page("Foo")),
            ("exists_page", lambda sb: sb.exists_page("Foo")),
            ("read_page_meta", lambda sb: sb.read_page_meta("Foo")),
            ("list_pages", lambda sb: sb.list_pages()),
        ):
            name, fn = call
            with pytest.raises(ServerError) as ei:
                await fn(sb)
            assert ei.value.cf_hint is not None
            assert ei.value.cf_hint["error_code"] == 502

# --- SilverBullet 3 validators -------------------------------------------


@pytest.mark.asyncio
async def test_read_page_uses_the_content_revision_header() -> None:
    """The revision header wins over the representation ETag.

    SilverBullet 3 serves a browser read with ``ETag:
    "sha256-typed:<hash>"`` and every read with
    ``X-Silverbullet-Revision: "sha256:<hash>"``. Its ``If-Match`` check
    parses the revision form only, so that is the value to hand back for
    the next write.
    """
    hash_hex = "a" * 64

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="body",
            headers={
                "ETag": f'"sha256-typed:{hash_hex}"',
                "X-Silverbullet-Revision": f'"sha256:{hash_hex}"',
            },
        )

    async with _client(handler) as sb:
        page = await sb.read_page("index.md")

    assert page.etag == f'"sha256:{hash_hex}"'


@pytest.mark.asyncio
async def test_read_page_normalises_a_typed_etag_without_the_revision_header() -> None:
    hash_hex = "b" * 64

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text="body", headers={"ETag": f'"sha256-typed:{hash_hex}"'}
        )

    async with _client(handler) as sb:
        page = await sb.read_page("index.md")

    assert page.etag == f'"sha256:{hash_hex}"'

"""Async client for SilverBullet's /.fs HTTP API."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, replace
from typing import Any

import httpx2 as httpx


_BODY_LIMIT_BYTES = 4 * 1024 * 1024

# SilverBullet rejects writes without these (VALID_WRITE_SOURCES, X-Permission).
_WRITE_HEADERS = {
    "X-Source": "external",
    "X-Permission": "rw",
}

_DELETE_HEADERS = {
    "X-Source": "external",
}

# SilverBullet 3 answers a read with two validators: ETag for the
# representation it served and this header for the content revision its
# preconditions compare against.
_REVISION_HEADER = "X-Silverbullet-Revision"
_TYPED_ETAG_PREFIX = '"sha256-typed:'


def _epoch_ms() -> int:
    return time.time_ns() // 1_000_000


class SBError(Exception):
    ...


class PageNotFound(SBError):
    ...


class PreconditionFailed(SBError):
    ...


class BodyTooLarge(SBError):
    ...


class ServerError(SBError):
    cf_hint: dict[str, Any] | None = None


@dataclass(frozen=True)
class FileMeta:
    name: str
    etag: str | None = None


@dataclass(frozen=True)
class PageMeta:
    name: str
    etag: str | None = None
    size_bytes: int | None = None
    last_modified_ms: int | None = None
    created_ms: int | None = None
    body: str | None = None


class SBClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: httpx.Timeout | None = None,
    ) -> None:
        headers: dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=timeout or httpx.Timeout(10.0, connect=3.0),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "SBClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()

    async def read_page(self, name: str) -> PageMeta:
        response = await self._client.get(f"/.fs/{name}")
        _raise_for_status(response)
        return _meta_from_response(response, name, body=response.text)

    async def exists_page(self, name: str) -> bool:
        response = await self._client.get(f"/.fs/{name}")
        if response.status_code == 200:
            return True
        if response.status_code == 404:
            return False
        _raise_for_status(response)
        return True

    async def read_file(
        self, path: str, *, start: int | None = None, end: int | None = None
    ) -> tuple[bytes, PageMeta, str | None]:
        """Read a file, or the bytes ``start``..``end`` of it.

        ``end`` is inclusive, like an HTTP range. SilverBullet answers a range
        with 206 and the slice; a server that ignores the header answers 200
        with everything, and the caller slices.
        """
        headers = {}
        if start is not None and end is not None:
            headers["Range"] = f"bytes={start}-{end}"
        response = await self._client.get(f"/.fs/{path}", headers=headers)
        if response.status_code == 416:
            # The range starts past the end of the file: nothing left to read,
            # which is what a caller walking offsets wants to hear. The plain
            # GET is what tells it how long the file is.
            response = await self._client.get(f"/.fs/{path}")
            meta = _meta_from_response(response, path)
            if meta.size_bytes is None:
                meta = replace(meta, size_bytes=len(response.content))
            return b"", meta, response.headers.get("Content-Type")
        _raise_for_status(response)
        meta = _meta_from_response(response, path)
        content = response.content
        if start is not None and end is not None and response.status_code == 200:
            # The server sent the whole file, so its length is the size even
            # when the X-Content-Length header is missing.
            if meta.size_bytes is None:
                meta = replace(meta, size_bytes=len(content))
            content = content[start : end + 1]
        return content, meta, response.headers.get("Content-Type")

    async def write_page(
        self,
        name: str,
        content: str,
        *,
        if_match: str | None = None,
        if_none_match: bool = False,
    ) -> PageMeta:
        return await self.write_file(
            name,
            content.encode("utf-8"),
            "text/markdown",
            if_match=if_match,
            if_none_match=if_none_match,
        )

    async def write_file(
        self,
        path: str,
        data: bytes,
        content_type: str,
        *,
        if_match: str | None = None,
        if_none_match: bool = False,
    ) -> PageMeta:
        headers = dict(_WRITE_HEADERS)
        headers["Content-Type"] = content_type
        now_ms = _epoch_ms()
        headers["X-Created"] = str(now_ms)
        headers["X-Last-Modified"] = str(now_ms)
        headers["X-Content-Length"] = str(len(data))
        if if_match is not None:
            headers["If-Match"] = if_match
        elif if_none_match:
            headers["If-None-Match"] = "*"

        response = await self._client.put(
            f"/.fs/{path}",
            content=data,
            headers=headers,
        )
        _raise_for_status(response)
        meta = _meta_from_response(response, path)
        return PageMeta(
            name=path,
            etag=meta.etag,
            size_bytes=len(data),
            last_modified_ms=meta.last_modified_ms,
            created_ms=meta.created_ms,
        )

    async def delete_page(
        self,
        name: str,
        *,
        if_match: str | None = None,
    ) -> PageMeta:
        headers = dict(_DELETE_HEADERS)
        if if_match is not None:
            headers["If-Match"] = if_match
        response = await self._client.delete(
            f"/.fs/{name}",
            headers=headers,
        )
        _raise_for_status(response)
        return _meta_from_response(response, name)

    async def list_pages(self) -> list[PageMeta]:
        response = await self._client.get(
            "/.fs", headers={"X-Sync-Mode": "1"}
        )
        _raise_for_status(response)
        data = response.json()
        if not isinstance(data, list):
            raise ServerError(f"unexpected /.fs response: {type(data).__name__}")
        return [
            _page_meta_from_list_item(item)
            for item in data
            if isinstance(item, dict) and "name" in item
        ]

    async def server_version(self) -> str | None:
        response = await self._client.get("/.ping")
        _raise_for_status(response)
        return response.headers.get("X-Server-Version")

    async def eval_lua(self, code: str, *, script: bool, timeout_s: int) -> Any:
        response = await self._client.post(
            "/.runtime/lua_script" if script else "/.runtime/lua",
            content=code.encode("utf-8"),
            headers={"X-Timeout": str(timeout_s)},
            timeout=timeout_s + 5,
        )
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code == 200 and isinstance(data, dict):
            return data.get("result")
        if isinstance(data, dict) and "error" in data:
            raise ServerError(f"runtime API {response.status_code}: {data['error']}")
        _raise_for_status(response)
        raise ServerError(f"unexpected runtime API response: {response.status_code}")

    async def search_index(
        self,
        query: str,
        *,
        mode: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Query SilverBullet's server-side index (``POST /.search/query``).

        Full text, and semantic where the space has a model: no page bodies
        travel, which is why this beats reading pages to find something.
        """
        body: dict[str, Any] = {"query": query}
        if mode is not None:
            body["mode"] = mode
        if limit is not None:
            body["limit"] = limit
        response = await self._client.post("/.search/query", json=body)
        _raise_for_status(response)
        return response.json()

    async def read_page_meta(self, name: str) -> PageMeta:
        async with self._client.stream("GET", f"/.fs/{name}") as response:
            _raise_for_status(response)
            return _meta_from_response(response, name, body=None)

    async def read_page_meta_safe(self, name: str) -> PageMeta | None:
        try:
            return await self.read_page_meta(name)
        except (PageNotFound, PreconditionFailed, ServerError, httpx.TimeoutException):
            return None


def _meta_from_response(
    response: httpx.Response, name: str, *, body: str | None = None
) -> PageMeta:
    return PageMeta(
        name=name,
        etag=_etag_from_response(response),
        size_bytes=_parse_int_header(response.headers.get("X-Content-Length")),
        last_modified_ms=_parse_int_header(response.headers.get("X-Last-Modified")),
        created_ms=_parse_int_header(response.headers.get("X-Created")),
        body=body,
    )


def _etag_from_response(response: httpx.Response) -> str | None:
    # The revision header wins: a browser read carries a typed ETag that the
    # server's own If-Match check rejects, and a sync read carries the
    # revision itself.
    revision = response.headers.get(_REVISION_HEADER)
    if revision:
        return revision
    raw = response.headers.get("ETag")
    if raw:
        if raw.startswith(_TYPED_ETAG_PREFIX):
            return '"sha256:' + raw[len(_TYPED_ETAG_PREFIX) :]
        return raw
    last_modified_ms = _parse_int_header(
        response.headers.get("X-Last-Modified")
    )
    size_bytes = _parse_int_header(
        response.headers.get("X-Content-Length")
    )
    return synthesize_etag(last_modified_ms, size_bytes)


def synthesize_etag(
    last_modified_ms: int | None, size_bytes: int | None
) -> str | None:
    if size_bytes is None:
        return None
    return f'"{size_bytes}"'


def _page_meta_from_list_item(item: dict[str, object]) -> PageMeta:
    name = item.get("name")
    etag = item.get("etag")
    return PageMeta(
        name=name if isinstance(name, str) else "",
        etag=etag if isinstance(etag, str) else None,
        size_bytes=_parse_int_header(_coerce_str(item.get("size"))),
        last_modified_ms=_parse_int_header(_coerce_str(item.get("lastModified"))),
        created_ms=_parse_int_header(_coerce_str(item.get("created"))),
        body=None,
    )


def _coerce_str(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    return str(value)


def _parse_int_header(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


_CF_MARKER_FIELDS = ("cloudflare_error", "error_category", "ray_id")


def _parse_cf_error(body: str | None) -> dict[str, Any] | None:
    if not body:
        return None
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if not any(field in data for field in _CF_MARKER_FIELDS):
        return None
    error_code = data.get("error_code")
    if isinstance(error_code, str):
        try:
            error_code = int(error_code)
        except (TypeError, ValueError):
            pass
    return {
        "retry_after": data.get("retry_after"),
        "error_code": error_code,
        "title": data.get("title"),
    }


def _raise_for_status(response: httpx.Response) -> None:
    status = response.status_code
    if 200 <= status < 300:
        return
    if status == 404:
        raise PageNotFound(f"page not found: {response.request.url}")
    if status == 412:
        raise PreconditionFailed(
            f"precondition failed: {response.request.url}"
        )
    if status == 413:
        raise BodyTooLarge(
            f"body too large: limit is {_BODY_LIMIT_BYTES // (1024 * 1024)} MiB"
        )
    if status >= 500:
        exc = ServerError(f"silverbullet error: {status}")
        exc.cf_hint = _parse_cf_error(response.text)
        raise exc
    exc = ServerError(f"silverbullet error: {status}")
    exc.cf_hint = _parse_cf_error(response.text)
    raise exc
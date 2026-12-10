"""Async client for SilverBullet's /.fs HTTP API."""

from __future__ import annotations

import json
import time
import urllib.parse
from dataclasses import dataclass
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

# Every page request asks SB to resolve the path as a page name. A patched
# server (page-name-resolution.patch) answers with X-Resolved-Path; a stock
# server doesn't, so the client appends .md itself.
_RESOLVE_HEADERS = {"X-Resolve-Page-Names": "1"}
_RESOLVED_PATH_HEADER = "X-Resolved-Path"


def _resolved_path(response: httpx.Response) -> str | None:
    raw = response.headers.get(_RESOLVED_PATH_HEADER)
    return None if raw is None else urllib.parse.unquote(raw)


def _requested_path(response: httpx.Response) -> str | None:
    path = urllib.parse.unquote(response.request.url.path)
    return path[len("/.fs/") :] if path.startswith("/.fs/") else None


def _epoch_ms() -> int:
    return time.time_ns() // 1_000_000


class SBError(Exception):
    resolved_path: str | None = None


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
    # False until a response carries X-Resolved-Path; then names go out bare.
    _resolves_page_names = False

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

    def _page_path(self, name: str) -> str:
        if self._resolves_page_names or not name or name.endswith(".md"):
            return name
        return name + ".md"

    def _note_resolution(self, response: httpx.Response, requested: str) -> str:
        resolved = _resolved_path(response)
        if resolved is None:
            return requested
        self._resolves_page_names = True
        return resolved

    async def _send(
        self, method: str, name: str, **kwargs: Any
    ) -> tuple[httpx.Response, str]:
        """Send a page request; return the response and the path SB used.

        The first request goes out with .md appended. On a resolving server
        that turns notes.txt into notes.txt.md, so a 404 that carries
        X-Resolved-Path is retried once with the bare name.
        """
        path = self._page_path(name)
        headers = {**kwargs.pop("headers", {}), **_RESOLVE_HEADERS}
        response = await self._client.request(
            method, f"/.fs/{path}", headers=headers, **kwargs
        )
        resolved = self._note_resolution(response, path)
        if (
            response.status_code == 404
            and path != name
            and _resolved_path(response) is not None
        ):
            response = await self._client.request(
                method, f"/.fs/{name}", headers=headers, **kwargs
            )
            resolved = self._note_resolution(response, name)
        return response, resolved

    async def read_page(self, name: str) -> PageMeta:
        response, resolved = await self._send("GET", name)
        _raise_for_status(response)
        return _meta_from_response(response, resolved, body=response.text)

    async def exists_page(self, name: str) -> bool:
        response, _ = await self._send("GET", name)
        if response.status_code == 200:
            return True
        if response.status_code == 404:
            return False
        _raise_for_status(response)
        return True

    async def write_page(
        self,
        name: str,
        content: str,
        *,
        if_match: str | None = None,
        if_none_match: bool = False,
    ) -> PageMeta:
        headers = dict(_WRITE_HEADERS)
        headers["Content-Type"] = "text/markdown"
        now_ms = _epoch_ms()
        headers["X-Created"] = str(now_ms)
        headers["X-Last-Modified"] = str(now_ms)
        headers["X-Content-Length"] = str(len(content.encode("utf-8")))
        if if_match is not None:
            headers["If-Match"] = if_match
        elif if_none_match:
            headers["If-None-Match"] = "*"

        response, resolved = await self._send(
            "PUT", name, content=content, headers=headers
        )
        _raise_for_status(response)
        meta = _meta_from_response(response, resolved)
        return PageMeta(
            name=resolved,
            etag=meta.etag,
            size_bytes=len(content.encode("utf-8")),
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
        response, resolved = await self._send("DELETE", name, headers=headers)
        _raise_for_status(response)
        return _meta_from_response(response, resolved)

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

    async def read_page_meta(self, name: str) -> PageMeta:
        path = self._page_path(name)
        async with self._client.stream(
            "GET", f"/.fs/{path}", headers=_RESOLVE_HEADERS
        ) as response:
            resolved = self._note_resolution(response, path)
            _raise_for_status(response)
            return _meta_from_response(response, resolved, body=None)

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
    raw = response.headers.get("ETag")
    if raw:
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
    exc: SBError
    if status == 404:
        exc = PageNotFound(f"page not found: {response.request.url}")
    elif status == 412:
        exc = PreconditionFailed(f"precondition failed: {response.request.url}")
    elif status == 413:
        raise BodyTooLarge(
            f"body too large: limit is {_BODY_LIMIT_BYTES // (1024 * 1024)} MiB"
        )
    else:
        exc = ServerError(f"silverbullet error: {status}")
        exc.cf_hint = _parse_cf_error(response.text)
    exc.resolved_path = _resolved_path(response) or _requested_path(response)
    raise exc

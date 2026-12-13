"""MCP tools over SilverBullet's /.fs HTTP API."""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import difflib
import functools
import json
import mimetypes
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import TypeVar

import httpx2 as httpx
from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver.exceptions import (
    ResourceError,
    ResourceNotFoundError,
    ToolError,
)
from mcp.server.mcpserver.server import MCPServer

from mcp_silverbullet.journal import (
    JournalConfig,
    _apply_checkbox_flip,
    _list_tasks_for_space,
    _parse_tasks,
    _validate_check_task_state,
    register_journal_tools,
)
from mcp_silverbullet.sb_client import (
    BodyTooLarge,
    FileMeta,
    PageMeta,
    PageNotFound,
    PreconditionFailed,
    SBClient,
    SBError,
    ServerError,
)
from mcp_silverbullet.verifier import StaticTokenVerifier

_T = TypeVar("_T")

_DEFAULT_RESOURCE_URL = "http://127.0.0.1:8000/mcp"

_BODY_LIMIT_MIB = 4


_CONTENTION_WINDOW_SECONDS = 60
_CONTENTION_THRESHOLD = 3

_contention_log: dict[str, deque[float]] = {}


def _contention_hint(name: str) -> bool:
    if not name:
        return False
    log = _contention_log.setdefault(name, deque(maxlen=_CONTENTION_THRESHOLD))
    now = time.monotonic()
    cutoff = now - _CONTENTION_WINDOW_SECONDS
    while log and log[0] < cutoff:
        log.popleft()
    already_at_threshold = len(log) >= _CONTENTION_THRESHOLD
    log.append(now)
    return already_at_threshold


_CONCURRENT_EDIT_PREFIX = "concurrent edit detected"

# Opening words of the standard 412 wording.
_PRECONDITION_FAILED_PREFIX = "precondition failed"


async def _auto_retry_on_concurrent_edit(
    operation: Callable[[], Awaitable[_T]],
    *,
    max_retries: int,
    retry_precondition: bool = False,
) -> _T:
    """Re-run a read-modify-write until it lands.

    ``retry_precondition`` widens the trigger to the standard 412. A
    read-modify-write given no ``if_match`` threads the etag of its own read
    into the write, so a 412 there means another writer landed in between and
    re-reading is the right answer. A caller-supplied ``if_match`` is never
    retried: that 412 is the caller's to resolve.
    """
    last_exc: ToolError | None = None
    for _ in range(max_retries + 1):
        try:
            return await operation()
        except ToolError as exc:
            text = str(exc)
            concurrent = text.startswith(_CONCURRENT_EDIT_PREFIX) or (
                retry_precondition and text.startswith(_PRECONDITION_FAILED_PREFIX)
            )
            if not concurrent:
                raise
            last_exc = exc
    assert last_exc is not None
    raise last_exc


@contextlib.asynccontextmanager
async def _translate_sb_errors(
    name: str, *, noun: str = "page"
) -> AsyncIterator[None]:
    try:
        yield
    except PageNotFound as exc:
        raise ToolError(f"{noun} not found: {name}") from exc
    except PreconditionFailed as exc:
        msg = "precondition failed; check if_match/if_none_match"
        if name:
            msg += f'; read_page("{name}") for the current etag and re-issue'
        if _contention_hint(name):
            msg += " [concurrent_edit_hint: true]"
        raise ToolError(msg) from exc
    except BodyTooLarge as exc:
        raise ToolError(f"body too large: limit is {_BODY_LIMIT_MIB} MiB") from exc
    except ServerError as exc:
        msg = str(exc)
        if getattr(exc, "cf_hint", None):
            msg += f" [cf_hint: {json.dumps(exc.cf_hint)}]"
        raise ToolError(msg) from exc
    except httpx.TimeoutException as exc:
        raise ToolError("silverbullet request timed out") from exc


_CONCURRENT_EDIT_MSG = (
    "concurrent edit detected on {name}: the page changed since we "
    "wrote at {expected_etag}; current etag is {current_etag} — "
    "re-issue the write with if_match={current_etag}"
)


_BODY_SIZE_CAP_BYTES = 256 * 1024


def _check_body_size(body: str) -> None:
    size_bytes = len(body.encode("utf-8"))
    if size_bytes > _BODY_SIZE_CAP_BYTES:
        raise ToolError(
            f"body too large: {size_bytes} bytes exceeds "
            f"{_BODY_SIZE_CAP_BYTES} byte (256 KiB) cap; "
            f"chunk into append_to_page calls"
        )


def _validate_nonempty_name(name: str) -> None:
    if not name or not name.strip():
        raise ToolError("name must not be empty")


def _validate_nonempty_value(value: str, *, label: str) -> None:
    if not value or not value.strip():
        raise ToolError(f"{label} must not be empty")


_READ_CHUNK_BYTES = 15000
_LIST_PAGE_LIMIT = 50

_EDIT_CONTRACT = (
    " Read-modify-write guarded by the read's etag; if_match ('*' or an "
    "etag) is checked against the read. dry_run=true returns {dry_run, "
    "original, patched, diff} and writes nothing; bad input and a stale "
    "if_match still raise. Concurrent edits retry up to max_retries "
    "(default 3). Returns {name, etag, size_bytes, last_modified_ms, "
    "created_ms}."
)

_JSON_PLAIN = frozenset(
    chr(code) for code in range(0x20, 0x7F) if chr(code) not in '"\\'
)


def _json_encoded_len(ch: str) -> int:
    if ch in _JSON_PLAIN:
        return 1
    return len(json.dumps(ch, ensure_ascii=False).encode("utf-8")) - 2


def _check_paging(
    offset: int, *, limit: int | None = None, max_bytes: int | None = None
) -> None:
    if offset < 0:
        raise ToolError("offset must be >= 0")
    if limit is not None and limit < 1:
        raise ToolError("limit must be >= 1")
    if max_bytes is not None and max_bytes < 1:
        raise ToolError("max_bytes must be >= 1")


def _chunk_body(body: str, *, offset: int, max_bytes: int) -> dict[str, object]:
    _check_paging(offset, max_bytes=max_bytes)
    total = len(body)
    start = min(offset, total)
    end = start
    used = 0
    for ch in body[start:]:
        n = _json_encoded_len(ch)
        if used + n > max_bytes and end > start:
            break
        used += n
        end += 1
    complete = start == 0 and end == total
    return {
        "body": body[start:end],
        "offset": start,
        "total_chars": total,
        "complete": complete,
        "next_offset": end if end < total else None,
    }


# Dotted names (Report.shortlist) are pages too; only a .md suffix is canonical.
def _normalize_page_name(name: str) -> str:
    stripped = name.strip()
    if not stripped or stripped.endswith(".md"):
        return stripped
    return stripped + ".md"


_ATTACHMENT_CAP_BYTES = 4 * 1024 * 1024
# base64 of this many bytes stays under read_page's default chunk.
_ATTACHMENT_CHUNK_BYTES = 11000
_SCAN_CONCURRENCY = 8


def _attachment_path(path: str) -> str:
    stripped = path.strip().lstrip("/")
    if not stripped:
        raise ToolError("path must not be empty")
    if stripped.endswith(".md"):
        raise ToolError(f"{stripped} is a page; use the page tools")
    return stripped


def _mime(path: str) -> str:
    if path.endswith(".md"):
        return "text/markdown"
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


def _link_target(path: str) -> str:
    return path.removesuffix(".md")


# Fenced blocks and inline code spans hold text, not links: rewriting inside
# them edits the example instead of the reference.
_CODE_SPAN = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.S)
_WIKILINK = re.compile(r"(\[\[)(/?)([^\]|#@]+?)(?:\.md)?(?=[\]|#@])")
_MDLINK = re.compile(r"(\]\(<?)(/?)([^)#>\s]+?)(?:\.md)?(?=[)#>\s])")


def _rewrite_links(body: str, old: str, new: str) -> str:
    """Point every link to ``old`` at ``new``, outside code.

    A page may be linked as ``Old`` or ``Old.md`` and as ``Old`` or
    ``Old%20Page``; all four spellings name the same page, so all four are
    rewritten. Text inside fenced blocks and inline code spans is left as
    written.
    """
    encoded = old.replace(" ", "%20")

    def target(name: str) -> str | None:
        if name == old:
            return new
        if name == encoded:
            return new.replace(" ", "%20")
        return None

    def rewrite(text: str) -> str:
        def sub(match: re.Match[str]) -> str:
            replacement = target(match.group(3))
            if replacement is None:
                return match.group(0)
            return match.group(1) + match.group(2) + replacement

        return _MDLINK.sub(sub, _WIKILINK.sub(sub, text))

    out, last = [], 0
    for span in _CODE_SPAN.finditer(body):
        out.append(rewrite(body[last : span.start()]))
        out.append(span.group(0))
        last = span.end()
    out.append(rewrite(body[last:]))
    return "".join(out)


def _name_resolution_payload(
    requested: str, resolved: str
) -> dict[str, object]:
    if requested == resolved:
        return {}
    stripped_requested = requested.strip()
    suffix_added = ".md" if resolved == stripped_requested + ".md" else None
    return {
        "name_resolution": {
            "requested": requested,
            "resolved": resolved,
            "suffix_added": suffix_added,
        }
    }


async def _verify_concurrency_token(
    sb_client: SBClient,
    name: str,
    *,
    post_write_meta: PageMeta,
    expected_etag: str | None,
) -> None:
    if expected_etag is None or expected_etag == "*":
        return
    try:
        post_meta = await sb_client.read_page_meta(name)
    except PageNotFound:
        return
    except (ServerError, httpx.TimeoutException):
        return
    # Compare with the PUT response etag: SBs that ignore If-Match overwrite silently.
    if post_meta.etag != post_write_meta.etag:
        raise ToolError(
            _CONCURRENT_EDIT_MSG.format(
                name=name,
                expected_etag=post_write_meta.etag,
                current_etag=post_meta.etag,
            )
        )


def _write_meta_to_payload(meta: PageMeta) -> dict[str, object]:
    return {
        "name": meta.name,
        "etag": meta.etag,
        "size_bytes": meta.size_bytes,
        "last_modified_ms": meta.last_modified_ms,
        "created_ms": meta.created_ms,
    }


def _read_meta_to_payload(meta: PageMeta) -> dict[str, object]:
    return {
        "body": meta.body or "",
        "etag": meta.etag,
        "size_bytes": meta.size_bytes,
        "last_modified_ms": meta.last_modified_ms,
    }


def _diff_page_envelope(meta: PageMeta) -> dict[str, object]:
    return {"name": meta.name, **_read_meta_to_payload(meta)}


def _split_body_lines(body: str) -> tuple[list[str], bool]:
    had_trailing_newline = bool(body) and body.endswith("\n")
    lines = body.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines, had_trailing_newline


def _split_frontmatter_block(
    body: str,
) -> tuple[str | None, str]:
    if not body.startswith("---"):
        return None, body
    lines = body.splitlines()
    if len(lines) < 2:
        return None, body
    close_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx] == "---":
            close_idx = idx
            break
    if close_idx is None:
        return None, body
    fm_str = "\n".join(lines[: close_idx + 1])
    if body[len(fm_str) : len(fm_str) + 1] == "\n":
        fm_str += "\n"
    rest_str = "\n".join(lines[close_idx + 1 :])
    if body.endswith("\n") and rest_str and not rest_str.endswith("\n"):
        rest_str += "\n"
    return fm_str, rest_str


def _apply_line_patch(
    lines: list[str],
    start_line: int,
    end_line: int,
    new_content: str,
) -> str:
    new_lines = new_content.split("\n") if new_content else []
    if new_lines and new_lines[-1] == "":
        new_lines.pop()
    patched = lines[: start_line - 1] + new_lines + lines[end_line:]
    return "\n".join(patched)


def _validate_if_match_on_read(
    etag: str | None,
    if_match: str | None,
) -> None:
    if if_match is None or if_match == "*":
        return
    if etag != if_match:
        raise ToolError(
            "precondition failed; check if_match/if_none_match"
        )


def _dry_run_payload(original: str, patched: str) -> dict[str, object]:
    return {
        "dry_run": True,
        "original": original,
        "patched": patched,
        "diff": "".join(
            line + "\n"
            for line in difflib.unified_diff(
                original.split("\n"),
                patched.split("\n"),
                fromfile="original",
                tofile="patched",
                lineterm="",
            )
        ),
    }


async def _hydrate_list_etags(
    sb_client: SBClient,
    metas: list[PageMeta],
) -> list[PageMeta]:
    out: list[PageMeta] = []
    for meta in metas:
        if meta.etag is not None:
            out.append(meta)
            continue
        hydrated = await sb_client.read_page_meta_safe(
            _normalize_page_name(meta.name)
        )
        if hydrated is None:
            out.append(meta)
            continue
        out.append(
            PageMeta(
                name=meta.name,
                etag=hydrated.etag,
                size_bytes=meta.size_bytes,
                last_modified_ms=hydrated.last_modified_ms,
                created_ms=meta.created_ms,
                body=None,
            )
        )
    return out


def _resolve_verifier(
    verifier: TokenVerifier | None, token: str | None
) -> TokenVerifier:
    if verifier is not None:
        return verifier
    if token:
        return StaticTokenVerifier(token)
    raise ValueError(
        "build_mcp requires either `verifier` or `token` to be set; "
        "neither was provided"
    )


def build_mcp(
    sb_client: SBClient,
    *,
    verifier: TokenVerifier | None = None,
    token: str | None = None,
    resource_url: str = _DEFAULT_RESOURCE_URL,
    name: str = "mcp-silverbullet",
    journal: JournalConfig | None = None,
    list_pages_hydrate_etags: bool = False,
    log_level: str = "INFO",
) -> MCPServer:
    mcp = MCPServer(
        name=name,
        debug=(log_level == "DEBUG"),
        log_level=log_level,  # type: ignore[arg-type]
        instructions=(
            "SilverBullet pages over MCP. Page names get .md appended "
            "unless they already end in .md, so Report.shortlist and "
            "Foo.txt resolve to Report.shortlist.md and Foo.txt.md; when "
            "the name changes, the result carries name_resolution. Large "
            "results are paged: read_page returns complete/next_offset and "
            "list_pages returns total/next_offset. Never write back a body "
            "read with complete=false. Journal tools exist only when the "
            "server enables them."
        ),
        token_verifier=_resolve_verifier(verifier, token),
        auth=AuthSettings(
            issuer_url=resource_url,  # type: ignore[arg-type]
            resource_server_url=resource_url,  # type: ignore[arg-type]
        ),
    )

    _install_text_only_tool_results(mcp)
    register_tools(
        mcp,
        sb_client,
        hydrate_etags=list_pages_hydrate_etags,
        journal_root=(
            Path(journal.space_path)
            if journal is not None and journal.enabled
            else None
        ),
    )
    if journal is not None:
        register_journal_tools(mcp, journal)
    return mcp


def _install_text_only_tool_results(mcp: MCPServer) -> None:
    original_tool = mcp.tool

    def tool(*args, **kwargs):  # type: ignore[no-untyped-def]
        kwargs.setdefault("structured_output", False)
        decorate = original_tool(*args, **kwargs)

        def register(fn):  # type: ignore[no-untyped-def]
            @functools.wraps(fn)
            async def wrapper(*a, **kw):  # type: ignore[no-untyped-def]
                result = await fn(*a, **kw)
                if isinstance(result, dict):
                    return result
                return {"result": result}

            decorate(wrapper)
            return fn

        return register

    mcp.tool = tool  # type: ignore[method-assign]


def register_tools(
    mcp: MCPServer,
    sb_client: SBClient,
    *,
    hydrate_etags: bool = False,
    journal_root: Path | None = None,
) -> None:

    async def edit_page(
        name: str,
        edit: Callable[[str], str],
        if_match: str | None,
        dry_run: bool,
        max_retries: int,
    ) -> dict[str, object]:
        resolved_name = _normalize_page_name(name)
        resolution = _name_resolution_payload(name, resolved_name)

        async def attempt() -> dict[str, object]:
            async with _translate_sb_errors(resolved_name):
                page = await sb_client.read_page(resolved_name)
                body = page.body or ""
                new_body = edit(body)
                if dry_run:
                    _validate_if_match_on_read(page.etag, if_match)
                    return {**_dry_run_payload(body, new_body), **resolution}
                write_if_match = if_match if if_match is not None else page.etag
                meta = await sb_client.write_page(
                    resolved_name, new_body, if_match=write_if_match
                )
            await _verify_concurrency_token(
                sb_client,
                resolved_name,
                post_write_meta=meta,
                expected_etag=write_if_match,
            )
            return {**_write_meta_to_payload(meta), **resolution}

        return await _auto_retry_on_concurrent_edit(
            attempt,
            max_retries=max_retries,
            retry_precondition=if_match is None,
        )

    @mcp.tool(
        title="Read page",
        description=(
            "Read a page. Returns {body, etag, size_bytes, "
            "last_modified_ms}; size and time are null when SilverBullet "
            "omits them. The body is raw markdown source: templates are "
            "not rendered. Large bodies are paged: the result also has "
            "offset, total_chars, complete and next_offset. Call again "
            "with offset=next_offset until next_offset is null and join "
            "the bodies. max_bytes (default 15000) caps the JSON-encoded "
            "body. complete is true only when one call returned the whole"
            " body. Never write back a body read with complete=false; "
            "edit big pages with the append/patch tools. Missing page: "
            "'page not found'."
        ),
    )
    async def read_page(
        name: str, offset: int = 0, max_bytes: int = _READ_CHUNK_BYTES
    ) -> dict[str, object]:
        _check_paging(offset, max_bytes=max_bytes)
        resolved_name = _normalize_page_name(name)
        async with _translate_sb_errors(resolved_name):
            page = await sb_client.read_page(resolved_name)
        payload = _read_meta_to_payload(page)
        payload.update(
            _chunk_body(str(payload["body"]), offset=offset, max_bytes=max_bytes)
        )
        payload.update(_name_resolution_payload(name, resolved_name))
        return payload

    @mcp.tool(
        title="Page exists",
        description=(
            "Return true if the page exists, false if not. Cheaper than "
            "read_page. A SilverBullet error or timeout raises instead of"
            " returning false."
        ),
    )
    async def page_exists(name: str) -> bool:
        resolved_name = _normalize_page_name(name)
        try:
            return await sb_client.exists_page(resolved_name)
        except PreconditionFailed as exc:
            raise ToolError(
                "precondition failed; check if_match/if_none_match"
            ) from exc
        except BodyTooLarge as exc:
            raise ToolError(
                f"body too large: limit is {_BODY_LIMIT_MIB} MiB"
            ) from exc
        except ServerError as exc:
            raise ToolError(str(exc)) from exc
        except httpx.TimeoutException as exc:
            raise ToolError("silverbullet request timed out") from exc

    @mcp.tool(
        title="Write page",
        description=(
            "Create or overwrite a page. if_match='*' requires the page "
            "to exist; if_match=<etag> requires its current etag. Returns"
            " {name, etag, size_bytes, last_modified_ms, created_ms}. "
            "Errors: precondition failed (412), body too large, empty "
            "name or content."
        ),
    )
    async def write_page(
        name: str,
        content: str,
        if_match: str | None = None,
    ) -> dict[str, object]:
        _validate_nonempty_name(name)
        _validate_nonempty_value(content, label="content")
        resolved_name = _normalize_page_name(name)
        _check_body_size(content)
        async with _translate_sb_errors(resolved_name):
            meta = await sb_client.write_page(
                resolved_name, content, if_match=if_match
            )
        await _verify_concurrency_token(
            sb_client,
            resolved_name,
            post_write_meta=meta,
            expected_etag=if_match,
        )
        payload = _write_meta_to_payload(meta)
        payload.update(_name_resolution_payload(name, resolved_name))
        return payload

    @mcp.tool(
        title="Create page",
        description=(
            "Create a page that must not exist yet. If it exists: 'page "
            "already exists: {name}; use write_page to overwrite'. "
            "Returns {name, etag, size_bytes, last_modified_ms, "
            "created_ms}."
        ),
    )
    async def create_page(
        name: str,
        content: str,
    ) -> dict[str, object]:
        _validate_nonempty_name(name)
        resolved_name = _normalize_page_name(name)
        _check_body_size(content)
        async with _translate_sb_errors(resolved_name):
            try:
                meta = await sb_client.write_page(
                    resolved_name, content, if_none_match=True
                )
            except PreconditionFailed as exc:
                raise ToolError(
                    f"page already exists: {resolved_name}; "
                    f"use write_page to overwrite"
                ) from exc
        payload = _write_meta_to_payload(meta)
        payload.update(_name_resolution_payload(name, resolved_name))
        return payload

    @mcp.tool(
        title="Delete page",
        description=(
            "Delete a page permanently (SilverBullet has no trash). "
            "if_match as in write_page. Returns {name, etag} of the "
            "deleted body; the size and time fields are null. Missing "
            "page: 'page not found'."
        ),
    )
    async def delete_page(
        name: str,
        if_match: str | None = None,
    ) -> dict[str, object]:
        _validate_nonempty_name(name)
        resolved_name = _normalize_page_name(name)
        async with _translate_sb_errors(resolved_name):
            meta = await sb_client.delete_page(
                resolved_name, if_match=if_match
            )
        await _verify_concurrency_token(
            sb_client,
            resolved_name,
            post_write_meta=meta,
            expected_etag=if_match,
        )
        payload = _write_meta_to_payload(meta)
        payload.update(_name_resolution_payload(name, resolved_name))
        return payload

    @mcp.tool(
        title="Append to page",
        description=(
            "Append text to the end of a page, adding one newline first "
            "unless the body already ends with one."
            + _EDIT_CONTRACT
        ),
    )
    async def append_to_page(
        name: str,
        text: str,
        if_match: str | None = None,
        dry_run: bool = False,
        max_retries: int = 3,
    ) -> dict[str, object]:
        _validate_nonempty_value(text, label="text")
        _check_body_size(text)

        def edit(body: str) -> str:
            if body and not body.endswith("\n"):
                return body + "\n" + text
            return body + text

        return await edit_page(name, edit, if_match, dry_run, max_retries)

    @mcp.tool(
        title="Prepend to page",
        description=(
            "Insert content at the top of a page. "
            "position='after_frontmatter' (default) puts it below a "
            "leading --- YAML block, or at the very top when there is "
            "none; position='top' puts it above the frontmatter."
            + _EDIT_CONTRACT
        ),
    )
    async def prepend_to_page(
        name: str,
        content: str,
        position: str = "after_frontmatter",
        if_match: str | None = None,
        dry_run: bool = False,
        max_retries: int = 3,
    ) -> dict[str, object]:
        _validate_nonempty_value(content, label="content")
        if position not in ("after_frontmatter", "top"):
            raise ToolError("position must be one of: after_frontmatter, top")
        _check_body_size(content)

        def edit(body: str) -> str:
            frontmatter, rest = _split_frontmatter_block(body)
            if position == "top" or frontmatter is None:
                return content + body
            return frontmatter + content + rest

        return await edit_page(name, edit, if_match, dry_run, max_retries)

    @mcp.tool(
        title="Patch page (lines)",
        description=(
            "Replace lines start_line..end_line (1-based, inclusive) with"
            " new_content; new_content='' deletes them. Lines split on \n"
            " and the page's trailing newline is kept. A range past the "
            "end raises with the page's line count."
            + _EDIT_CONTRACT
        ),
    )
    async def patch_page_lines(
        name: str,
        start_line: int,
        end_line: int,
        new_content: str,
        if_match: str | None = None,
        dry_run: bool = False,
        max_retries: int = 3,
    ) -> dict[str, object]:
        _validate_nonempty_name(name)
        for label, value in (("start_line", start_line), ("end_line", end_line)):
            if not isinstance(value, int) or isinstance(value, bool):
                raise ToolError(
                    f"{label} must be an int, got {type(value).__name__}"
                )
        if start_line < 1:
            raise ToolError(f"start_line must be >= 1, got {start_line}")
        if end_line < start_line:
            raise ToolError(
                f"end_line ({end_line}) must be >= start_line ({start_line})"
            )
        _check_body_size(new_content)

        def edit(body: str) -> str:
            lines, had_trailing_newline = _split_body_lines(body)
            if end_line > len(lines):
                raise ToolError(
                    f"line range {start_line}..{end_line} out of bounds "
                    f"for page with {len(lines)} lines"
                )
            new_body = _apply_line_patch(lines, start_line, end_line, new_content)
            if had_trailing_newline and new_body:
                new_body += "\n"
            return new_body

        return await edit_page(name, edit, if_match, dry_run, max_retries)

    @mcp.tool(
        title="Patch page (replace)",
        description=(
            "Replace the literal substring find (no regex) with "
            "new_string. Raises 'find not found in body' when absent, and"
            " when find matches more than once unless replace_all=true."
            + _EDIT_CONTRACT
        ),
    )
    async def patch_page_replace(
        name: str,
        find: str,
        new_string: str,
        replace_all: bool = False,
        if_match: str | None = None,
        dry_run: bool = False,
        max_retries: int = 3,
    ) -> dict[str, object]:
        _validate_nonempty_value(find, label="find")
        _check_body_size(new_string)

        def edit(body: str) -> str:
            occurrences = body.count(find)
            if occurrences == 0:
                raise ToolError("find not found in body")
            if not replace_all and occurrences > 1:
                raise ToolError(
                    f"find matched {occurrences} times; "
                    f"pass replace_all=True or narrow find"
                )
            return body.replace(find, new_string, -1 if replace_all else 1)

        return await edit_page(name, edit, if_match, dry_run, max_retries)

    async def move_file(
        src: str,
        dst: str,
        if_match: str | None,
        rewrite_links: bool,
        dry_run: bool,
    ) -> dict[str, object]:
        old, new = _link_target(src), _link_target(dst)
        if dry_run:
            async with _translate_sb_errors(src):
                await sb_client.read_page_meta(src)
            return {"dry_run": True, "backlinks": await scan_backlinks(old, new)}
        async with _translate_sb_errors(src):
            data, read_meta, content_type = await sb_client.read_file(src)
            if src.endswith(".md"):
                _check_body_size(data.decode("utf-8", "replace"))
            try:
                new_meta = await sb_client.write_file(
                    dst, data, content_type or _mime(dst), if_none_match=True
                )
            except PreconditionFailed as exc:
                raise ToolError(
                    f"destination page already exists: {dst}; refusing to overwrite"
                ) from exc
        failed = f"moved body to {dst} but failed to delete {src}"
        # The delete is conditioned on the etag we copied from, so an edit
        # that lands between the read and the delete is refused instead of
        # being copied and then discarded with the source. A caller's own
        # if_match still wins.
        delete_if_match = if_match if if_match is not None else read_meta.etag
        try:
            await sb_client.delete_page(src, if_match=delete_if_match)
        except PreconditionFailed as exc:
            raise ToolError(
                f"{failed}: precondition failed; check if_match/if_none_match; both now exist"
            ) from exc
        except PageNotFound as exc:
            raise ToolError(
                f"moved body to {dst} but {src} was already deleted before the cleanup step"
            ) from exc
        except ServerError as exc:
            raise ToolError(f"{failed}: {exc}; both now exist") from exc
        except httpx.TimeoutException as exc:
            raise ToolError(f"{failed}: silverbullet request timed out; both now exist") from exc
        payload = _write_meta_to_payload(new_meta)
        if rewrite_links:
            payload["backlinks"] = await rewrite_backlinks(old, new)
        return payload

    async def scan_backlinks(old: str, new: str) -> list[str]:
        async with _translate_sb_errors(""):
            names = [m.name for m in await sb_client.list_pages()]
        gate = asyncio.Semaphore(_SCAN_CONCURRENCY)

        async def links(name: str) -> bool:
            async with gate:
                try:
                    page = await sb_client.read_page(name)
                except (SBError, httpx.TimeoutException):
                    return False
            body = page.body or ""
            return _rewrite_links(body, old, new) != body

        md = sorted(n for n in names if n.endswith(".md"))
        hits = await asyncio.gather(*(links(n) for n in md))
        return [n for n, hit in zip(md, hits) if hit]

    async def rewrite_backlinks(old: str, new: str) -> dict[str, object]:
        rewritten: list[str] = []
        failed: list[dict[str, str]] = []
        for name in await scan_backlinks(old, new):
            try:
                await edit_page(
                    name, lambda b: _rewrite_links(b, old, new), None, False, 3
                )
                rewritten.append(name)
            except ToolError as exc:
                failed.append({"name": name, "error": str(exc)})
        return {"rewritten": rewritten, "failed": failed}

    @mcp.tool(
        title="Move page",
        description=(
            "Rename a page, byte-exact. The destination is written with "
            "If-None-Match: * so it never overwrites; then the source is "
            "deleted, guarded by if_match; if that fails the error says "
            "both pages now exist. Same name is a no-op read that never "
            "raises 412. rewrite_links=true points every page's [[name]],"
            " [[name|x]], [[name#x]], ![[name]] and ](name) links at the"
            " new name (backlinks {rewritten, failed}); off by default, it"
            " reads the whole space. dry_run=true returns {dry_run,"
            " backlinks} and writes nothing."
        ),
    )
    async def move_page(
        name: str,
        new_name: str,
        if_match: str | None = None,
        rewrite_links: bool = False,
        dry_run: bool = False,
    ) -> dict[str, object]:
        _validate_nonempty_name(name)
        _validate_nonempty_name(new_name)
        resolved_name = _normalize_page_name(name)
        resolved_new_name = _normalize_page_name(new_name)
        if resolved_name == resolved_new_name:
            async with _translate_sb_errors(resolved_name):
                page = await sb_client.read_page(resolved_name)
            payload = (
                {"dry_run": True, "backlinks": []}
                if dry_run
                else _write_meta_to_payload(page)
            )
        else:
            payload = await move_file(
                resolved_name, resolved_new_name, if_match, rewrite_links, dry_run
            )
        payload.update(_name_resolution_payload(name, resolved_name))
        return payload

    @mcp.tool(
        title="Read attachment",
        description=(
            "Read a non-page file (image, PDF) by its exact path. Returns "
            "{name, mime, size_bytes, etag, last_modified_ms, base64, "
            "offset, next_offset}: base64 of up to max_bytes raw bytes. "
            "Call again with offset=next_offset until it is null and join"
            " the decoded bytes."
        ),
    )
    async def read_attachment(
        path: str, offset: int = 0, max_bytes: int = _ATTACHMENT_CHUNK_BYTES
    ) -> dict[str, object]:
        _check_paging(offset, max_bytes=max_bytes)
        path = _attachment_path(path)
        limit = offset + max_bytes
        async with _translate_sb_errors(path, noun="file"):
            chunk, meta, content_type = await sb_client.read_file(
                path, start=offset, end=limit - 1
            )
        # 206 gives the slice; a server that ignored the range is sliced here.
        if len(chunk) > max_bytes:
            chunk = chunk[:max_bytes]
        size = meta.size_bytes if meta.size_bytes is not None else offset + len(chunk)
        end = min(limit, size)
        return {
            "name": path,
            "mime": content_type or _mime(path),
            "size_bytes": size,
            "etag": meta.etag,
            "last_modified_ms": meta.last_modified_ms,
            "base64": base64.b64encode(chunk).decode("ascii"),
            "offset": min(offset, size),
            "next_offset": end if end < size else None,
        }

    @mcp.tool(
        title="Write attachment",
        description=(
            "Create or overwrite a non-page file at its exact path from "
            "base64; the MIME type follows the extension. if_match as in "
            "write_page; create_only=true refuses to overwrite. Max 4 MiB."
            " Returns {name, etag, size_bytes, last_modified_ms, "
            "created_ms}."
        ),
    )
    async def write_attachment(
        path: str,
        base64_data: str,
        if_match: str | None = None,
        create_only: bool = False,
    ) -> dict[str, object]:
        path = _attachment_path(path)
        try:
            data = base64.b64decode(base64_data, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ToolError("base64_data is not valid base64") from exc
        if not data:
            raise ToolError("base64_data must not be empty")
        if len(data) > _ATTACHMENT_CAP_BYTES:
            raise ToolError(f"body too large: limit is {_BODY_LIMIT_MIB} MiB")
        async with _translate_sb_errors(path):
            meta = await sb_client.write_file(
                path, data, _mime(path), if_match=if_match, if_none_match=create_only
            )
        return _write_meta_to_payload(meta)

    @mcp.tool(
        title="Move attachment",
        description=(
            "move_page for a non-page file: byte-exact, same if_match;"
            " rewrite_links=true fixes links in every page, dry_run reports"
            " without writing."
        ),
    )
    async def move_attachment(
        path: str,
        new_path: str,
        if_match: str | None = None,
        rewrite_links: bool = False,
        dry_run: bool = False,
    ) -> dict[str, object]:
        path, new_path = _attachment_path(path), _attachment_path(new_path)
        if path == new_path:
            raise ToolError("path and new_path are the same")
        return await move_file(path, new_path, if_match, rewrite_links, dry_run)

    @mcp.tool(
        title="Delete attachment",
        description="delete_page for a non-page file at its exact path.",
    )
    async def delete_attachment(
        path: str, if_match: str | None = None
    ) -> dict[str, object]:
        path = _attachment_path(path)
        async with _translate_sb_errors(path):
            meta = await sb_client.delete_page(path, if_match=if_match)
        return _write_meta_to_payload(meta)

    @mcp.tool(
        title="Server info",
        description=(
            "SilverBullet's version as {version} (null if unreported)."
        ),
    )
    async def server_info() -> dict[str, object]:
        async with _translate_sb_errors(""):
            return {"version": await sb_client.server_version()}

    @mcp.tool(
        title="Evaluate Lua",
        description=(
            "Run Space Lua via SilverBullet's Runtime API (needs Chrome "
            "on the server); returns {result}. code is an expression, e.g."
            " query[[from index.tag 'page' limit 3]], or with script=true "
            "statements ending in return. It can write to the space."
        ),
    )
    async def eval_lua(
        code: str, script: bool = False, timeout_s: int = 30
    ) -> dict[str, object]:
        _validate_nonempty_value(code, label="code")
        try:
            async with _translate_sb_errors(""):
                result = await sb_client.eval_lua(
                    code, script=script, timeout_s=timeout_s
                )
        except ToolError as exc:
            if isinstance(exc.__cause__, PageNotFound):
                raise ToolError(
                    "this SilverBullet has no Runtime API (/.runtime/lua)"
                ) from exc
            raise
        return {"result": result}

    @mcp.tool(
        title="Search pages",
        description=(
            "Search page bodies through SilverBullet's server-side index "
            "without reading pages. Returns {items: [{page, line, heading?, "
            "excerpt, highlights}], total, partial}; `page` carries the .md "
            "suffix, so read_page takes it as is. mode: words (all words, "
            "any order), phrase, or natural (semantic; needs a model, "
            "otherwise the result says so in `notice`)."
        ),
    )
    async def search_index(
        query: str, limit: int = 10, mode: str = "words"
    ) -> dict[str, object]:
        _validate_nonempty_value(query, label="query")
        if mode not in ("words", "phrase", "natural"):
            raise ToolError("mode must be one of: words, phrase, natural")
        if limit < 1:
            raise ToolError("limit must be >= 1")
        async with _translate_sb_errors(""):
            result = await sb_client.search_index(
                query, mode=mode, limit=limit
            )
        items = [
            {**match, "page": _normalize_page_name(str(match.get("page", "")))}
            for match in result.get("items", [])
        ]
        payload: dict[str, object] = {
            "items": items,
            "total": result.get("total", len(items)),
            "partial": result.get("partial", False),
        }
        if result.get("notice"):
            payload["notice"] = result["notice"]
        return payload

    @mcp.tool(
        title="List pages",
        description=(
            "List pages as {result, total, offset, next_offset}. Each row"
            " is {name, etag, size_bytes, last_modified_ms, created_ms}, "
            "sorted by name. prefix matches the start of the name, "
            "contains any part; both must match when both are set. limit "
            "defaults to 50. Call again with offset=next_offset until it "
            "is null. etag is null unless the server sets "
            "MCP_SILVERBULLET_LIST_PAGES_HYDRATE_ETAGS=1. Non-.md rows "
            "are attachments: use the *_attachment tools. Filters match page names only; body search is "
            "search_pages, which exists only when the server enables "
            "journal tools."
        ),
    )
    async def list_pages(
        prefix: str = "",
        contains: str = "",
        offset: int = 0,
        limit: int = _LIST_PAGE_LIMIT,
    ) -> dict[str, object]:
        _check_paging(offset, limit=limit)
        async with _translate_sb_errors(""):
            metas = await sb_client.list_pages()
        if prefix:
            metas = [m for m in metas if m.name.startswith(prefix)]
        if contains:
            metas = [m for m in metas if contains in m.name]
        # SB lists in directory-walk order, which shifts between calls.
        metas.sort(key=lambda m: m.name)
        total = len(metas)
        metas = metas[offset : offset + limit]
        if hydrate_etags:
            metas = await _hydrate_list_etags(sb_client, metas)
        end = offset + len(metas)
        return {
            "result": [_write_meta_to_payload(m) for m in metas],
            "total": total,
            "offset": offset,
            "next_offset": end if end < total else None,
        }

    @mcp.tool(
        title="Diff pages",
        description=(
            "Unified line diff of page name against page other_name or "
            "the string other_body (pass exactly one). Returns {diff, "
            "name, other}: name and other are {name, body, etag, "
            "size_bytes, last_modified_ms}, other is null for other_body,"
            " and diff is '' when the bodies match."
        ),
    )
    async def diff_pages(
        name: str,
        other_name: str | None = None,
        other_body: str | None = None,
    ) -> dict[str, object]:
        other_name_given = other_name is not None
        other_body_given = other_body is not None
        if other_name_given == other_body_given:
            raise ToolError(
                "pass exactly one of other_name or other_body"
            )
        resolved_name = _normalize_page_name(name)
        resolved_other_name = (
            _normalize_page_name(other_name)
            if other_name_given else None
        )
        async with _translate_sb_errors(resolved_name):
            first = await sb_client.read_page(resolved_name)
        if other_name_given:
            assert resolved_other_name is not None
            async with _translate_sb_errors(resolved_other_name):
                second = await sb_client.read_page(resolved_other_name)
            other_body = second.body or ""
        first_body = first.body or ""
        diff = "".join(
            line + "\n"
            for line in difflib.unified_diff(
                first_body.split("\n"),
                other_body.split("\n"),
                fromfile=resolved_name,
                tofile=(
                    resolved_other_name
                    if other_name_given else "<literal>"
                ),
                lineterm="",
            )
        )
        first_envelope = _diff_page_envelope(first)
        first_envelope.update(
            _name_resolution_payload(name, resolved_name)
        )
        other_envelope = (
            _diff_page_envelope(second)
            if other_name_given else None
        )
        if other_envelope is not None and resolved_other_name is not None:
            other_envelope.update(
                _name_resolution_payload(
                    other_name, resolved_other_name
                )
            )
        return {
            "diff": diff,
            "name": first_envelope,
            "other": other_envelope,
        }

    @mcp.tool(
        title="List tasks",
        description=(
            "List checkbox bullets as {name, ref, line, state, text}. ref"
            " is the bullet's wikilink target (alias dropped) or null. "
            "line is 1-based, counting frontmatter. state is ' ' (todo), "
            "'x' (done) or 'X' (cancelled). With page, reads that page. "
            "Without page, walks the whole space and prefix filters paths"
            " by substring; this needs journal tools enabled on the "
            "server."
        ),
    )
    async def list_tasks(
        page: str | None = None, prefix: str = ""
    ) -> list[dict[str, object]]:
        if page is not None:
            resolved_page = _normalize_page_name(page)
            async with _translate_sb_errors(resolved_page):
                result = await sb_client.read_page(resolved_page)
            body = result.body or ""
            entries = _parse_tasks(resolved_page, body)
            return [
                {
                    "name": entry.name,
                    "ref": entry.ref,
                    "line": entry.line,
                    "state": entry.state,
                    "text": entry.text,
                }
                for entry in entries
            ]
        if journal_root is None:
            raise ToolError(
                "list_tasks without page argument requires the "
                "journal surface to be enabled "
                "(MCP_SILVERBULLET_JOURNAL_TOOLS=1 plus "
                "MCP_SILVERBULLET_SPACE_PATH)"
            )
        return await _list_tasks_for_space(journal_root, prefix)

    @mcp.tool(
        title="Check task",
        description=(
            "Set the checkbox state (done, todo, cancelled) of the one "
            "bullet on page whose wikilink target equals ref "
            "(case-sensitive). Only the marker changes. Raises when no "
            "bullet or several bullets match; use patch_page_lines for "
            "bullets without a ref."
            + _EDIT_CONTRACT       ),
    )
    async def check_task(
        page: str,
        ref: str,
        state: str = "done",
        if_match: str | None = None,
        dry_run: bool = False,
        max_retries: int = 3,
    ) -> dict[str, object]:
        _validate_nonempty_value(ref, label="ref")
        _validate_check_task_state(state)
        resolved_page = _normalize_page_name(page)

        def edit(body: str) -> str:
            flipped = _apply_checkbox_flip(body, ref, state)
            if flipped is None:
                raise ToolError(
                    f"no task with ref {ref} on page {resolved_page}; "
                    f"the task may not have a wikilink ref or may "
                    f"live on a different page"
                )
            if sum(1 for t in _parse_tasks(resolved_page, body) if t.ref == ref) > 1:
                raise ToolError(
                    f"ref {ref} matches multiple tasks on page "
                    f"{resolved_page}; narrow the ref or use "
                    f"patch_page_lines directly"
                )
            _check_body_size(flipped)
            return flipped

        return await edit_page(page, edit, if_match, dry_run, max_retries)

    @mcp.resource(
        "silverbullet://page/{name}",
        name="silverbullet_page",
        title="SilverBullet page",
        description=(
            "A page as JSON {body, etag, size_bytes, last_modified_ms}."
        ),
        mime_type="application/json",
    )
    async def silverbullet_page(name: str) -> dict[str, object]:
        resolved_name = _normalize_page_name(name)
        try:
            page = await sb_client.read_page(resolved_name)
        except PageNotFound as exc:
            raise ResourceNotFoundError(
                f"page not found: {resolved_name}"
            ) from exc
        except ServerError as exc:
            raise ResourceError(str(exc)) from exc
        except httpx.TimeoutException as exc:
            raise ResourceError("silverbullet request timed out") from exc
        payload = _read_meta_to_payload(page)
        payload.update(_name_resolution_payload(name, resolved_name))
        return payload


__all__ = [
    "build_mcp",
    "register_tools",
    "FileMeta",
    "PageMeta",
    "SBError",
    "JournalConfig",
]

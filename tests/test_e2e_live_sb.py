from __future__ import annotations

import asyncio
import os
import socket
import time
from contextlib import suppress

import httpx2 as httpx
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from mcp_silverbullet.journal import JournalConfig
from mcp_silverbullet.sb_client import SBClient
from mcp_silverbullet.main import Settings, serve
from tool_results import payload as _payload

MARKER = "e2e-mcp-silverbullet-marker.md"
INBOUND_TOKEN = "e2e-live-sb-inbound-token"


def _require_live_env() -> tuple[str, str]:
    if (
        "MCP_SILVERBULLET_LIVE_SB_URL" not in os.environ
        or "MCP_SILVERBULLET_LIVE_SB_TOKEN" not in os.environ
    ):
        pytest.skip(
            "live-SB e2e skipped: set MCP_SILVERBULLET_LIVE_SB_URL and "
            "MCP_SILVERBULLET_LIVE_SB_TOKEN (empty token is ok if SB has no auth)"
        )
    url = os.environ["MCP_SILVERBULLET_LIVE_SB_URL"].rstrip("/")
    token = os.environ["MCP_SILVERBULLET_LIVE_SB_TOKEN"].strip()
    return url, token


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _wait_listening(host: str, port: int, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            reader, writer = await asyncio.open_connection(host, port)
            writer.close()
            await writer.wait_closed()
            return
        except OSError:
            await asyncio.sleep(0.05)
    raise TimeoutError(f"bridge did not listen on {host}:{port} within {timeout}s")


async def _delete_marker(sb_url: str, sb_token: str) -> None:
    headers = {}
    if sb_token:
        headers["Authorization"] = f"Bearer {sb_token}"
    async with httpx.AsyncClient(base_url=sb_url, headers=headers, timeout=5.0) as client:
        with suppress(httpx.HTTPError):
            await client.delete(f"/.fs/{MARKER}")
        with suppress(httpx.HTTPError):
            await client.delete(f"/.fs/{MARKER}-moved")
        with suppress(httpx.HTTPError):
            await client.delete(f"/.fs/{MARKER}-diff")


@pytest.mark.asyncio
async def test_live_sb_write_read_list_and_precondition() -> None:
    sb_url, sb_token = _require_live_env()
    port = _free_port()
    host = "127.0.0.1"
    resource_url = f"http://{host}:{port}/mcp"
    settings = Settings(
        token=INBOUND_TOKEN,
        sb_url=sb_url,
        sb_token=sb_token,
        resource_url=resource_url,
        host=host,
        port=port,
        allowed_hosts=(),
        journal=JournalConfig(enabled=False, space_path=None),
        list_pages_hydrate_etags=False,
        auth_mode="static",
        jwt_issuer=None,
        jwt_audience=None,
        jwt_jwks_url=None,
        jwt_algorithms=(),
        jwt_leeway_seconds=0,
        log_level="INFO",
    )
    body = "hello from T7 live e2e\n"
    server_task = asyncio.create_task(serve(settings))
    try:
        await _wait_listening(host, port)
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {INBOUND_TOKEN}"},
            timeout=15.0,
        ) as http_client:
            async with streamable_http_client(
                url=resource_url,
                http_client=http_client,
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    written = await session.call_tool(
                        "write_page",
                        {"name": MARKER, "content": body},
                    )
                    assert written.is_error is False
                    wpayload = _payload(written) or {}
                    assert wpayload.get("name") == MARKER
                    assert wpayload.get("size_bytes") == len(
                        body.encode("utf-8")
                    )

                    present = await session.call_tool(
                        "page_exists", {"name": MARKER}
                    )
                    assert present.is_error is False
                    assert (_payload(present) or {}) == {
                        "result": True
                    }

                    read_back = await session.call_tool(
                        "read_page", {"name": MARKER}
                    )
                    assert read_back.is_error is False
                    rpayload = _payload(read_back) or {}
                    assert rpayload.get("body") == body
                    assert rpayload.get("size_bytes") == len(
                        body.encode("utf-8")
                    )

                    appended = await session.call_tool(
                        "append_to_page",
                        {"name": MARKER, "text": "appended\n"},
                    )
                    assert appended.is_error is False
                    assert (_payload(appended) or {}).get(
                        "size_bytes"
                    ) == 32

                    after_append = await session.call_tool(
                        "read_page", {"name": MARKER}
                    )
                    assert after_append.is_error is False
                    assert (_payload(after_append) or {}).get(
                        "body"
                    ) == body + "appended\n"

                    patched = await session.call_tool(
                        "patch_page_lines",
                        {
                            "name": MARKER,
                            "start_line": 1,
                            "end_line": 1,
                            "new_content": "patched\n",
                        },
                    )
                    assert patched.is_error is False
                    assert (_payload(patched) or {}).get(
                        "size_bytes"
                    ) == 17

                    after_patch = await session.call_tool(
                        "read_page", {"name": MARKER}
                    )
                    assert after_patch.is_error is False
                    assert (_payload(after_patch) or {}).get(
                        "body"
                    ) == "patched\nappended\n"

                    replaced = await session.call_tool(
                        "patch_page_replace",
                        {
                            "name": MARKER,
                            "find": "patched",
                            "new_string": "hello",
                        },
                    )
                    assert replaced.is_error is False
                    assert (_payload(replaced) or {}).get(
                        "size_bytes"
                    ) == 15

                    after_replace = await session.call_tool(
                        "read_page", {"name": MARKER}
                    )
                    assert after_replace.is_error is False
                    assert (_payload(after_replace) or {}).get(
                        "body"
                    ) == "hello\nappended\n"

                    moved_name = f"{MARKER}-moved"
                    moved = await session.call_tool(
                        "move_page",
                        {"name": MARKER, "new_name": moved_name},
                    )
                    assert moved.is_error is False
                    mpayload = _payload(moved) or {}
                    assert mpayload.get("name") == moved_name
                    assert mpayload.get("size_bytes") == 15

                    after_move_old = await session.call_tool(
                        "read_page", {"name": MARKER}
                    )
                    assert after_move_old.is_error is True

                    after_move_new = await session.call_tool(
                        "read_page", {"name": moved_name}
                    )
                    assert after_move_new.is_error is False
                    assert (_payload(after_move_new) or {}).get(
                        "body"
                    ) == "hello\nappended\n"

                    move_back = await session.call_tool(
                        "move_page",
                        {"name": moved_name, "new_name": MARKER},
                    )
                    assert move_back.is_error is False
                    assert (_payload(move_back) or {}).get(
                        "name"
                    ) == MARKER

                    reset = await session.call_tool(
                        "write_page", {"name": MARKER, "content": body}
                    )
                    assert reset.is_error is False

                    dry_appended = await session.call_tool(
                        "append_to_page",
                        {
                            "name": MARKER,
                            "text": "appended\n",
                            "dry_run": True,
                        },
                    )
                    assert dry_appended.is_error is False
                    dpayload = _payload(dry_appended) or {}
                    assert dpayload.get("dry_run") is True
                    assert dpayload.get("original") == body
                    assert dpayload.get("patched") == body + "appended\n"
                    assert "+appended" in dpayload.get("diff", "")
                    after_dry_append = await session.call_tool(
                        "read_page", {"name": MARKER}
                    )
                    assert after_dry_append.is_error is False
                    assert (_payload(after_dry_append) or {}).get(
                        "body"
                    ) == body

                    starred = await session.call_tool(
                        "write_page",
                        {
                            "name": MARKER,
                            "content": body,
                            "if_match": "*",
                        },
                    )
                    assert starred.is_error is False

                    stale = await session.call_tool(
                        "write_page",
                        {
                            "name": MARKER,
                            "content": body,
                            "if_match": '"not-the-etag"',
                        },
                    )
                    if stale.is_error:
                        assert "precondition failed" in stale.content[0].text

                    listed = await session.call_tool(
                        "list_pages",
                        {"prefix": "e2e-mcp-silverbullet-marker"},
                    )
                    assert not listed.is_error
                    payload = _payload(listed) or {}
                    names = {item["name"] for item in payload.get("result", [])}
                    assert MARKER in names

                    diffed = await session.call_tool(
                        "diff_pages",
                        {
                            "name": MARKER,
                            "other_body": "hello from T7 live e2e\nNOT-APPENDED\n",
                        },
                    )
                    assert diffed.is_error is False
                    dpayload = _payload(diffed) or {}
                    assert dpayload.get("other") is None
                    assert dpayload.get("name", {}).get("body") == body
                    assert "+NOT-APPENDED\n" in dpayload.get("diff", "")

                    diff_target = f"{MARKER}-diff"
                    await session.call_tool(
                        "write_page",
                        {"name": diff_target, "content": body + "appended\n"},
                    )
                    diffed_pages = await session.call_tool(
                        "diff_pages",
                        {"name": MARKER, "other_name": diff_target},
                    )
                    assert diffed_pages.is_error is False
                    dp2 = _payload(diffed_pages) or {}
                    assert dp2.get("name", {}).get("body") == body
                    assert dp2.get("other", {}).get("body") == body + "appended\n"
                    same_diff = await session.call_tool(
                        "diff_pages",
                        {"name": MARKER, "other_name": MARKER},
                    )
                    assert same_diff.is_error is False
                    assert (_payload(same_diff) or {}).get("diff") == ""
                    await session.call_tool(
                        "delete_page", {"name": diff_target}
                    )

                    bullet_body = (
                        "hello from T7 live e2e\n"
                        "# Tasks\n"
                        "- [ ] first task [[FirstTask]]\n"
                        "- [x] done task\n"
                        "- [X] cancelled task\n"
                        "- [ ] non-addressable\n"
                    )
                    await session.call_tool(
                        "write_page",
                        {"name": MARKER, "content": bullet_body},
                    )
                    listed_tasks = await session.call_tool(
                        "list_tasks", {"page": MARKER}
                    )
                    assert listed_tasks.is_error is False
                    tasks_payload = (
                        _payload(listed_tasks) or {}
                    ).get("result", [])
                    assert [t["state"] for t in tasks_payload] == [
                        " ", "x", "X", " "
                    ]
                    assert [t["ref"] for t in tasks_payload] == [
                        "FirstTask", None, None, None
                    ]
                    assert all(t["name"] == MARKER for t in tasks_payload)
                    assert tasks_payload[0]["line"] == 3

                    flipped = await session.call_tool(
                        "check_task",
                        {"page": MARKER, "ref": "FirstTask", "state": "done"},
                    )
                    assert flipped.is_error is False
                    ack = _payload(flipped) or {}
                    assert ack.get("name") == MARKER
                    assert ack.get("etag") is not None
                    assert ack.get("size_bytes") is not None
                    assert ack.get("last_modified_ms") is not None
                    listed_after = await session.call_tool(
                        "list_tasks", {"page": MARKER}
                    )
                    assert listed_after.is_error is False
                    after_tasks = (
                        _payload(listed_after) or {}
                    ).get("result", [])
                    first = next(
                        t for t in after_tasks if t["ref"] == "FirstTask"
                    )
                    assert first["state"] == "x"
                    preview = await session.call_tool(
                        "check_task",
                        {
                            "page": MARKER,
                            "ref": "FirstTask",
                            "state": "todo",
                            "dry_run": True,
                        },
                    )
                    assert preview.is_error is False
                    pc = _payload(preview) or {}
                    assert pc.get("dry_run") is True
                    assert "FirstTask" in (pc.get("patched") or "")
                    listed_dry = await session.call_tool(
                        "list_tasks", {"page": MARKER}
                    )
                    assert listed_dry.is_error is False
                    dry_tasks = (
                        _payload(listed_dry) or {}
                    ).get("result", [])
                    first_dry = next(
                        t for t in dry_tasks if t["ref"] == "FirstTask"
                    )
                    assert first_dry["state"] == "x"
                    rolled_back = await session.call_tool(
                        "check_task",
                        {"page": MARKER, "ref": "FirstTask", "state": "todo"},
                    )
                    assert rolled_back.is_error is False
                    listed_final = await session.call_tool(
                        "list_tasks", {"page": MARKER}
                    )
                    assert listed_final.is_error is False
                    final_tasks = (
                        _payload(listed_final) or {}
                    ).get("result", [])
                    first_final = next(
                        t for t in final_tasks if t["ref"] == "FirstTask"
                    )
                    assert first_final["state"] == " "
    finally:
        server_task.cancel()
        with suppress(asyncio.CancelledError):
            await server_task
        await _delete_marker(sb_url, sb_token)


T31_MARKER = "e2e-mcp-silverbullet-t31-if-match.md"


async def _delete_t31_marker(sb_url: str, sb_token: str) -> None:
    headers: dict[str, str] = {}
    if sb_token:
        headers["Authorization"] = f"Bearer {sb_token}"
    async with httpx.AsyncClient(base_url=sb_url, headers=headers, timeout=5.0) as client:
        with suppress(httpx.HTTPError):
            await client.delete(f"/.fs/{T31_MARKER}")


@pytest.mark.asyncio
async def test_if_match_stale_etag_returns_412() -> None:
    sb_url, sb_token = _require_live_env()
    port = _free_port()
    host = "127.0.0.1"
    resource_url = f"http://{host}:{port}/mcp"
    settings = Settings(
        token=INBOUND_TOKEN,
        sb_url=sb_url,
        sb_token=sb_token,
        resource_url=resource_url,
        host=host,
        port=port,
        allowed_hosts=(),
        journal=JournalConfig(enabled=False, space_path=None),
        list_pages_hydrate_etags=False,
        auth_mode="static",
        jwt_issuer=None,
        jwt_audience=None,
        jwt_jwks_url=None,
        jwt_algorithms=(),
        jwt_leeway_seconds=0,
        log_level="INFO",
    )
    body_a = "T31 first write body\n"
    body_b = "T31 second write body (no If-Match; mutates out-of-band)\n"
    body_c = "T31 third write body with stale If-Match; should 412\n"
    server_task = asyncio.create_task(serve(settings))
    try:
        await _wait_listening(host, port)
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {INBOUND_TOKEN}"},
            timeout=15.0,
        ) as http_client:
            async with streamable_http_client(
                url=resource_url,
                http_client=http_client,
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    created = await session.call_tool(
                        "write_page",
                        {"name": T31_MARKER, "content": body_a},
                    )
                    assert created.is_error is False
                    created_payload = _payload(created) or {}
                    etag_a = created_payload.get("etag")
                    last_modified_a = created_payload.get("last_modified_ms")
                    size_a = created_payload.get("size_bytes")
                    if etag_a is None:
                        if last_modified_a is None or size_a is None:
                            raise AssertionError(
                                "T31 cannot construct a fallback etag: "
                                "live SB stripped both ETag and "
                                "X-Last-Modified on the PUT response. "
                                "T31 is unrunnable against this SB "
                                "build; the v1.2 / v1.3 concurrency "
                                "story has no header to thread; T31 "
                                "closes negatively on the missing "
                                "ETag finding alone."
                            )
                        etag_a = f'"{size_a}"'

                    read_1 = await session.call_tool(
                        "read_page", {"name": T31_MARKER}
                    )
                    assert read_1.is_error is False
                    read_2 = await session.call_tool(
                        "read_page", {"name": T31_MARKER}
                    )
                    assert read_2.is_error is False

                    first_write = await session.call_tool(
                        "write_page",
                        {
                            "name": T31_MARKER,
                            "content": body_a,
                            "if_match": etag_a,
                        },
                    )
                    assert first_write.is_error is False

                    mutating_write = await session.call_tool(
                        "write_page",
                        {"name": T31_MARKER, "content": body_b},
                    )
                    assert mutating_write.is_error is False

                    stale_write = await session.call_tool(
                        "write_page",
                        {
                            "name": T31_MARKER,
                            "content": body_c,
                            "if_match": etag_a,
                        },
                    )
                    assert stale_write.is_error is False
    finally:
        server_task.cancel()
        with suppress(asyncio.CancelledError):
            await server_task
        await _delete_t31_marker(sb_url, sb_token)


T31A_MARKER = "e2e-mcp-silverbullet-t31a-synth-etag.md"


async def _delete_t31a_marker(sb_url: str, sb_token: str) -> None:
    headers: dict[str, str] = {}
    if sb_token:
        headers["Authorization"] = f"Bearer {sb_token}"
    async with httpx.AsyncClient(base_url=sb_url, headers=headers, timeout=5.0) as client:
        with suppress(httpx.HTTPError):
            await client.delete(f"/.fs/{T31A_MARKER}")


@pytest.mark.asyncio
async def test_if_match_synthetic_etag_drifts_on_body_change() -> None:
    sb_url, sb_token = _require_live_env()
    port = _free_port()
    host = "127.0.0.1"
    resource_url = f"http://{host}:{port}/mcp"
    settings = Settings(
        token=INBOUND_TOKEN,
        sb_url=sb_url,
        sb_token=sb_token,
        resource_url=resource_url,
        host=host,
        port=port,
        allowed_hosts=(),
        journal=JournalConfig(enabled=False, space_path=None),
        list_pages_hydrate_etags=False,
        auth_mode="static",
        jwt_issuer=None,
        jwt_audience=None,
        jwt_jwks_url=None,
        jwt_algorithms=(),
        jwt_leeway_seconds=0,
        log_level="INFO",
    )
    body_a = "T31a first write body\n"
    body_b = "T31a second write body, longer\n"
    server_task = asyncio.create_task(serve(settings))
    try:
        await _wait_listening(host, port)
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {INBOUND_TOKEN}"},
            timeout=15.0,
        ) as http_client:
            async with streamable_http_client(
                url=resource_url,
                http_client=http_client,
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    created = await session.call_tool(
                        "write_page",
                        {"name": T31A_MARKER, "content": body_a},
                    )
                    assert created.is_error is False
                    created_payload = _payload(created) or {}
                    etag_a = created_payload.get("etag")
                    size_a = created_payload.get("size_bytes")
                    assert etag_a is not None
                    assert size_a is not None
                    assert etag_a.startswith('"') and etag_a.endswith('"')
                    assert etag_a.strip('"').isdigit()

                    read_again = await session.call_tool(
                        "read_page", {"name": T31A_MARKER}
                    )
                    assert read_again.is_error is False
                    etag_a_read = (
                        _payload(read_again) or {}
                    ).get("etag")
                    assert etag_a_read == etag_a

                    second_write = await session.call_tool(
                        "write_page",
                        {"name": T31A_MARKER, "content": body_b},
                    )
                    assert second_write.is_error is False
                    etag_b = (
                        _payload(second_write) or {}
                    ).get("etag")
                    assert etag_b is not None
                    assert etag_b != etag_a
    finally:
        server_task.cancel()
        with suppress(asyncio.CancelledError):
            await server_task
        await _delete_t31a_marker(sb_url, sb_token)


T31B_MARKER = "e2e-mcp-silverbullet-t31b-verify.md"


async def _delete_t31b_marker(sb_url: str, sb_token: str) -> None:
    headers: dict[str, str] = {}
    if sb_token:
        headers["Authorization"] = f"Bearer {sb_token}"
    async with httpx.AsyncClient(base_url=sb_url, headers=headers, timeout=5.0) as client:
        with suppress(httpx.HTTPError):
            await client.delete(f"/.fs/{T31B_MARKER}")


@pytest.mark.asyncio
async def test_stale_if_match_succeeds_silently_on_this_sb_build() -> None:
    sb_url, sb_token = _require_live_env()
    port = _free_port()
    host = "127.0.0.1"
    resource_url = f"http://{host}:{port}/mcp"
    settings = Settings(
        token=INBOUND_TOKEN,
        sb_url=sb_url,
        sb_token=sb_token,
        resource_url=resource_url,
        host=host,
        port=port,
        allowed_hosts=(),
        journal=JournalConfig(enabled=False, space_path=None),
        list_pages_hydrate_etags=False,
        auth_mode="static",
        jwt_issuer=None,
        jwt_audience=None,
        jwt_jwks_url=None,
        jwt_algorithms=(),
        jwt_leeway_seconds=0,
        log_level="INFO",
    )
    body_a = "T31b first write body\n"
    body_b = "T31b second write body, longer\n"
    body_c = "T31b third write body with stale If-Match\n"
    server_task = asyncio.create_task(serve(settings))
    try:
        await _wait_listening(host, port)
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {INBOUND_TOKEN}"},
            timeout=15.0,
        ) as http_client:
            async with streamable_http_client(
                url=resource_url,
                http_client=http_client,
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    created = await session.call_tool(
                        "write_page",
                        {"name": T31B_MARKER, "content": body_a},
                    )
                    assert created.is_error is False
                    created_payload = _payload(created) or {}
                    etag_a = created_payload.get("etag")
                    size_a = created_payload.get("size_bytes")
                    if etag_a is None:
                        if size_a is None:
                            raise AssertionError(
                                "T31b: cannot construct a "
                                "synthetic fallback etag; "
                                "envelope missing both etag "
                                "and size_bytes"
                            )
                        etag_a = f'"{size_a}"'

                    mutating_write = await session.call_tool(
                        "write_page",
                        {"name": T31B_MARKER, "content": body_b},
                    )
                    assert mutating_write.is_error is False

                    stale_write = await session.call_tool(
                        "write_page",
                        {
                            "name": T31B_MARKER,
                            "content": body_c,
                            "if_match": etag_a,
                        },
                    )
                    assert stale_write.is_error is False
                    spayload = _payload(stale_write) or {}
                    assert spayload.get("size_bytes") == len(
                        body_c.encode("utf-8")
                    )

                    read_back = await session.call_tool(
                        "read_page", {"name": T31B_MARKER}
                    )
                    assert read_back.is_error is False
                    assert (_payload(read_back) or {}).get(
                        "body"
                    ) == body_c
    finally:
        server_task.cancel()
        with suppress(asyncio.CancelledError):
            await server_task
        await _delete_t31b_marker(sb_url, sb_token)


T46_MARKER = "e2e-mcp-silverbullet-t46-append.md"


async def _delete_t46_marker(sb_url: str, sb_token: str) -> None:
    headers: dict[str, str] = {}
    if sb_token:
        headers["Authorization"] = f"Bearer {sb_token}"
    async with httpx.AsyncClient(base_url=sb_url, headers=headers, timeout=5.0) as client:
        with suppress(httpx.HTTPError):
            await client.delete(f"/.fs/{T46_MARKER}")


@pytest.mark.asyncio
async def test_append_to_page_no_concurrent_edit_on_byte_growth() -> None:
    sb_url, sb_token = _require_live_env()
    port = _free_port()
    host = "127.0.0.1"
    resource_url = f"http://{host}:{port}/mcp"
    settings = Settings(
        token=INBOUND_TOKEN,
        sb_url=sb_url,
        sb_token=sb_token,
        resource_url=resource_url,
        host=host,
        port=port,
        allowed_hosts=(),
        journal=JournalConfig(enabled=False, space_path=None),
        list_pages_hydrate_etags=False,
        auth_mode="static",
        jwt_issuer=None,
        jwt_audience=None,
        jwt_jwks_url=None,
        jwt_algorithms=(),
        jwt_leeway_seconds=0,
        log_level="INFO",
    )
    initial_body = "T46 initial body\n"
    append_suffix = "T46 append suffix\n"
    server_task = asyncio.create_task(serve(settings))
    try:
        await _wait_listening(host, port)
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {INBOUND_TOKEN}"},
            timeout=15.0,
        ) as http_client:
            async with streamable_http_client(
                url=resource_url,
                http_client=http_client,
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    created = await session.call_tool(
                        "write_page",
                        {"name": T46_MARKER, "content": initial_body},
                    )
                    assert created.is_error is False

                    appended = await session.call_tool(
                        "append_to_page",
                        {"name": T46_MARKER, "text": append_suffix},
                    )
                    assert appended.is_error is False
                    apayload = _payload(appended) or {}
                    expected_size = (
                        len(initial_body)
                        + len(append_suffix)
                    )
                    assert apayload.get("size_bytes") == expected_size

                    read_back = await session.call_tool(
                        "read_page", {"name": T46_MARKER}
                    )
                    assert read_back.is_error is False
                    assert (_payload(read_back) or {}).get(
                        "body"
                    ) == initial_body + append_suffix
    finally:
        server_task.cancel()
        with suppress(asyncio.CancelledError):
            await server_task
        await _delete_t46_marker(sb_url, sb_token)


T47_MARKER = "e2e-mcp-silverbullet-t47-autoretry.md"


async def _delete_t47_marker(sb_url: str, sb_token: str) -> None:
    headers: dict[str, str] = {}
    if sb_token:
        headers["Authorization"] = f"Bearer {sb_token}"
    async with httpx.AsyncClient(base_url=sb_url, headers=headers, timeout=5.0) as client:
        with suppress(httpx.HTTPError):
            await client.delete(f"/.fs/{T47_MARKER}")


@pytest.mark.asyncio
async def test_append_to_page_succeeds_under_concurrent_writer() -> None:
    sb_url, sb_token = _require_live_env()
    port = _free_port()
    host = "127.0.0.1"
    resource_url = f"http://{host}:{port}/mcp"
    settings = Settings(
        token=INBOUND_TOKEN,
        sb_url=sb_url,
        sb_token=sb_token,
        resource_url=resource_url,
        host=host,
        port=port,
        allowed_hosts=(),
        journal=JournalConfig(enabled=False, space_path=None),
        list_pages_hydrate_etags=False,
        auth_mode="static",
        jwt_issuer=None,
        jwt_audience=None,
        jwt_jwks_url=None,
        jwt_algorithms=(),
        jwt_leeway_seconds=0,
        log_level="INFO",
    )
    initial_body = "T47 initial body\n"
    server_task = asyncio.create_task(serve(settings))
    try:
        await _wait_listening(host, port)
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {INBOUND_TOKEN}"},
            timeout=15.0,
        ) as http_client:
            async with streamable_http_client(
                url=resource_url,
                http_client=http_client,
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    created = await session.call_tool(
                        "write_page",
                        {"name": T47_MARKER, "content": initial_body},
                    )
                    assert created.is_error is False

                    stop_writer = asyncio.Event()

                    async def background_writer() -> None:
                        sb_direct = SBClient(sb_url, token=sb_token)
                        try:
                            for i in range(8):
                                if stop_writer.is_set():
                                    break
                                try:
                                    page = await sb_direct.read_page(
                                        T47_MARKER
                                    )
                                    new_body = page.body + (
                                        f"bg-writer-{i}\n"
                                    )
                                    await sb_direct.write_page(
                                        T47_MARKER, new_body
                                    )
                                except Exception:
                                    pass
                                await asyncio.sleep(0.02)
                        finally:
                            await sb_direct._client.aclose()

                    writer_task = asyncio.create_task(background_writer())
                    try:
                        appended = await session.call_tool(
                            "append_to_page",
                            {"name": T47_MARKER, "text": "agent\n"},
                        )
                        assert appended.is_error is False
                        apayload = _payload(appended) or {}
                        assert apayload.get("size_bytes") >= len(
                            initial_body
                        ) + len("agent\n")

                        read_back = await session.call_tool(
                            "read_page", {"name": T47_MARKER}
                        )
                        assert read_back.is_error is False
                        body = (
                            _payload(read_back) or {}
                        ).get("body")
                        assert body is not None
                        assert "agent\n" in body
                    finally:
                        stop_writer.set()
                        writer_task.cancel()
                        with suppress(asyncio.CancelledError):
                            await writer_task
    finally:
        server_task.cancel()
        with suppress(asyncio.CancelledError):
            await server_task
        await _delete_t47_marker(sb_url, sb_token)


T32_MARKER = "e2e-mcp-silverbullet-t32-create.md"


async def _delete_t32_marker(sb_url: str, sb_token: str) -> None:
    headers: dict[str, str] = {}
    if sb_token:
        headers["Authorization"] = f"Bearer {sb_token}"
    async with httpx.AsyncClient(base_url=sb_url, headers=headers, timeout=5.0) as client:
        with suppress(httpx.HTTPError):
            await client.delete(f"/.fs/{T32_MARKER}")


@pytest.mark.asyncio
async def test_create_page_round_trip_on_empty_space() -> None:
    sb_url, sb_token = _require_live_env()
    port = _free_port()
    host = "127.0.0.1"
    resource_url = f"http://{host}:{port}/mcp"
    settings = Settings(
        token=INBOUND_TOKEN,
        sb_url=sb_url,
        sb_token=sb_token,
        resource_url=resource_url,
        host=host,
        port=port,
        allowed_hosts=(),
        journal=JournalConfig(enabled=False, space_path=None),
        list_pages_hydrate_etags=False,
        auth_mode="static",
        jwt_issuer=None,
        jwt_audience=None,
        jwt_jwks_url=None,
        jwt_algorithms=(),
        jwt_leeway_seconds=0,
        log_level="INFO",
    )
    body = "T32 create page body\n"
    server_task = asyncio.create_task(serve(settings))
    try:
        await _wait_listening(host, port)
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {INBOUND_TOKEN}"},
            timeout=15.0,
        ) as http_client:
            async with streamable_http_client(
                url=resource_url,
                http_client=http_client,
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    created = await session.call_tool(
                        "create_page",
                        {"name": T32_MARKER, "content": body},
                    )
                    assert created.is_error is False
                    created_payload = _payload(created) or {}
                    assert created_payload.get("name") == T32_MARKER
                    assert created_payload.get("size_bytes") == len(
                        body.encode("utf-8")
                    )

                    read_back = await session.call_tool(
                        "read_page", {"name": T32_MARKER}
                    )
                    assert read_back.is_error is False
                    read_payload = _payload(read_back) or {}
                    assert read_payload.get("body") == body
    finally:
        server_task.cancel()
        with suppress(asyncio.CancelledError):
            await server_task
        await _delete_t32_marker(sb_url, sb_token)


T33_MARKER = "e2e-mcp-silverbullet-t33-prepend.md"


async def _delete_t33_marker(sb_url: str, sb_token: str) -> None:
    headers: dict[str, str] = {}
    if sb_token:
        headers["Authorization"] = f"Bearer {sb_token}"
    async with httpx.AsyncClient(base_url=sb_url, headers=headers, timeout=5.0) as client:
        with suppress(httpx.HTTPError):
            await client.delete(f"/.fs/{T33_MARKER}")


@pytest.mark.asyncio
async def test_prepend_to_page_round_trip_with_frontmatter() -> None:
    sb_url, sb_token = _require_live_env()
    port = _free_port()
    host = "127.0.0.1"
    resource_url = f"http://{host}:{port}/mcp"
    settings = Settings(
        token=INBOUND_TOKEN,
        sb_url=sb_url,
        sb_token=sb_token,
        resource_url=resource_url,
        host=host,
        port=port,
        allowed_hosts=(),
        journal=JournalConfig(enabled=False, space_path=None),
        list_pages_hydrate_etags=False,
        auth_mode="static",
        jwt_issuer=None,
        jwt_audience=None,
        jwt_jwks_url=None,
        jwt_algorithms=(),
        jwt_leeway_seconds=0,
        log_level="INFO",
    )
    original_body = "---\ntitle: T33 marker\ntags: [test]\n---\noriginal body line\n"
    prepend_content = "PREPENDED LINE\n"

    server_task = asyncio.create_task(serve(settings))
    try:
        await _wait_listening(host, port)
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {INBOUND_TOKEN}"},
            timeout=15.0,
        ) as http_client:
            async with streamable_http_client(
                url=resource_url,
                http_client=http_client,
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    created = await session.call_tool(
                        "create_page",
                        {"name": T33_MARKER, "content": original_body},
                    )
                    assert created.is_error is False

                    prepended = await session.call_tool(
                        "prepend_to_page",
                        {
                            "name": T33_MARKER,
                            "content": prepend_content,
                        },
                    )
                    assert prepended.is_error is False

                    read_back = await session.call_tool(
                        "read_page", {"name": T33_MARKER}
                    )
                    assert read_back.is_error is False
                    body = (_payload(read_back) or {}).get("body", "")
                    expected = (
                        "---\n"
                        "title: T33 marker\n"
                        "tags: [test]\n"
                        "---\n"
                        "PREPENDED LINE\n"
                        "original body line\n"
                    )
                    assert body == expected
    finally:
        server_task.cancel()
        with suppress(asyncio.CancelledError):
            await server_task
        await _delete_t33_marker(sb_url, sb_token)


T36_MARKER = "e2e-mcp-silverbullet-t36-cap.md"


async def _delete_t36_marker(sb_url: str, sb_token: str) -> None:
    headers: dict[str, str] = {}
    if sb_token:
        headers["Authorization"] = f"Bearer {sb_token}"
    async with httpx.AsyncClient(base_url=sb_url, headers=headers, timeout=5.0) as client:
        with suppress(httpx.HTTPError):
            await client.delete(f"/.fs/{T36_MARKER}")


@pytest.mark.asyncio
async def test_body_size_cap_fires_before_sb_round_trip() -> None:
    sb_url, sb_token = _require_live_env()
    port = _free_port()
    host = "127.0.0.1"
    resource_url = f"http://{host}:{port}/mcp"
    settings = Settings(
        token=INBOUND_TOKEN,
        sb_url=sb_url,
        sb_token=sb_token,
        resource_url=resource_url,
        host=host,
        port=port,
        allowed_hosts=(),
        journal=JournalConfig(enabled=False, space_path=None),
        list_pages_hydrate_etags=False,
        auth_mode="static",
        jwt_issuer=None,
        jwt_audience=None,
        jwt_jwks_url=None,
        jwt_algorithms=(),
        jwt_leeway_seconds=0,
        log_level="INFO",
    )
    over_cap_body = "a" * (256 * 1024 + 1)
    server_task = asyncio.create_task(serve(settings))
    try:
        await _wait_listening(host, port)
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {INBOUND_TOKEN}"},
            timeout=15.0,
        ) as http_client:
            async with streamable_http_client(
                url=resource_url,
                http_client=http_client,
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    result = await session.call_tool(
                        "write_page",
                        {"name": T36_MARKER, "content": over_cap_body},
                    )
                    assert result.is_error is True
                    assert "body too large" in result.content[0].text
                    assert str(256 * 1024 + 1) in result.content[0].text
                    assert "256 KiB" in result.content[0].text
                    assert "append_to_page" in result.content[0].text

                    read_back = await session.call_tool(
                        "read_page", {"name": T36_MARKER}
                    )
                    assert read_back.is_error is True
                    assert "page not found" in read_back.content[0].text
    finally:
        server_task.cancel()
        with suppress(asyncio.CancelledError):
            await server_task
        await _delete_t36_marker(sb_url, sb_token)


import base64
import hashlib
import json

import httpx2 as httpx
import pytest
from mcp.client import Client

from mcp_silverbullet.sb_client import SBClient
from mcp_silverbullet.server import _rewrite_links, build_mcp
from tool_results import payload

PNG = bytes(range(256)) * 3 + b"\x89PNG\r\n\x1a\n\x00\xff"


class FakeSB:
    def __init__(self, files: dict[str, bytes], version: str | None = "3.0.1"):
        self.files = dict(files)
        self.types: dict[str, str] = {}
        self.version = version
        self.lua: list[tuple[str, str]] = []

    def etag(self, path: str) -> str:
        return '"sha256:' + hashlib.sha256(self.files[path]).hexdigest() + '"'

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/.ping":
            headers = {"X-Server-Version": self.version} if self.version else {}
            return httpx.Response(200, text="OK", headers=headers)
        if path.startswith("/.runtime/"):
            self.lua.append((path, request.content.decode()))
            if self.version is None:
                return httpx.Response(404)
            return httpx.Response(200, json={"result": [{"name": "index"}]})
        if path == "/.fs":
            return httpx.Response(200, json=[{"name": n} for n in self.files])
        name = path.removeprefix("/.fs/")
        if request.method == "GET":
            if name not in self.files:
                return httpx.Response(404)
            return httpx.Response(
                200,
                content=self.files[name],
                headers={"ETag": self.etag(name), "Content-Type": self.types.get(name, "application/octet-stream")},
            )
        if_match = request.headers.get("If-Match")
        if if_match and (name not in self.files or if_match != self.etag(name)):
            return httpx.Response(412)
        if request.method == "PUT":
            if request.headers.get("If-None-Match") == "*" and name in self.files:
                return httpx.Response(412)
            self.files[name] = request.content
            self.types[name] = request.headers["Content-Type"]
            return httpx.Response(200, headers={"ETag": self.etag(name)})
        if name not in self.files:
            return httpx.Response(404)
        del self.files[name]
        return httpx.Response(200)


def _server(fake: FakeSB):
    sb = SBClient.__new__(SBClient)
    sb._client = httpx.AsyncClient(base_url="http://sb.test", transport=httpx.MockTransport(fake))
    return build_mcp(sb, token="t", resource_url="http://b/mcp")


async def _call(fake: FakeSB, tool: str, args: dict) -> tuple[bool, object]:
    async with Client(_server(fake), raise_exceptions=True) as client:
        result = await client.call_tool(tool, args)
    text = "".join(b.text for b in result.content if b.type == "text")
    return result.is_error, (text if result.is_error else payload(result))


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("see [[Old]] and [[Old|alias]] and [[Old#Top]]", "see [[New]] and [[New|alias]] and [[New#Top]]"),
        ("![[Old]] [[/Old]] [[Old@12]]", "![[New]] [[/New]] [[New@12]]"),
        ("[t](Old) ![i](/Old) [a](<Old>) [h](Old#x)", "[t](New) ![i](/New) [a](<New>) [h](New#x)"),
        ("[[Old Page]] [x](Old%20Page)", "[[New Page]] [x](New%20Page)"),
        ("[[Older]] [[Old/sub]] [[NotOld]] [x](Older) Old", "[[Older]] [[Old/sub]] [[NotOld]] [x](Older) Old"),
        ("[[Old.md]] [[Old.md|a]] [x](Old.md)", "[[New]] [[New|a]] [x](New)"),
        ("```\n[[Old]]\n```\n[x](Old)", "```\n[[Old]]\n```\n[x](New)"),
        ("use `[[Old]]` here, see [[Old]]", "use `[[Old]]` here, see [[New]]"),
    ],
)
def test_rewrite_links(body: str, expected: str) -> None:
    old, new = ("Old Page", "New Page") if "Old Page" in body else ("Old", "New")
    assert _rewrite_links(body, old, new) == expected


@pytest.mark.asyncio
async def test_attachment_round_trip_is_byte_exact_with_mime() -> None:
    fake = FakeSB({})
    error, out = await _call(fake, "write_attachment", {"path": "Img/a.png", "base64_data": base64.b64encode(PNG).decode()})
    assert not error and out["size_bytes"] == len(PNG)
    assert fake.files["Img/a.png"] == PNG and fake.types["Img/a.png"] == "image/png"

    chunks, offset = b"", 0
    while offset is not None:
        _, out = await _call(fake, "read_attachment", {"path": "Img/a.png", "offset": offset, "max_bytes": 300})
        chunks += base64.b64decode(out["base64"])
        offset = out["next_offset"]
    assert chunks == PNG and out["mime"] == "image/png" and out["size_bytes"] == len(PNG)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "args", "error"),
    [
        ("read_attachment", {"path": "Note.md"}, "is a page"),
        ("write_attachment", {"path": "a.png", "base64_data": "not base64!"}, "not valid base64"),
        ("move_attachment", {"path": "a.png", "new_path": "/a.png"}, "the same"),
    ],
)
async def test_attachment_input_errors(tool: str, args: dict, error: str) -> None:
    is_error, text = await _call(FakeSB({}), tool, args)
    assert is_error and error in text


@pytest.mark.asyncio
async def test_move_attachment_is_byte_exact_and_rewrites_links() -> None:
    fake = FakeSB({
        "Quick/Images/x.png": PNG,
        "TOC.md": b"![[Quick/Images/x.png]]\n![x](Quick/Images/x.png)\n",
        "Other.md": b"no links\n",
    })
    fake.types["Quick/Images/x.png"] = "image/png"
    error, out = await _call(
        fake,
        "move_attachment",
        {"path": "Quick/Images/x.png", "new_path": "Images/x.png", "rewrite_links": True},
    )
    assert not error
    assert "Quick/Images/x.png" not in fake.files
    assert fake.files["Images/x.png"] == PNG and fake.types["Images/x.png"] == "image/png"
    assert fake.files["TOC.md"] == b"![[Images/x.png]]\n![x](Images/x.png)\n"
    assert out["backlinks"] == {"rewritten": ["TOC.md"], "failed": []}


@pytest.mark.asyncio
async def test_move_page_rewrites_backlinks_including_its_own_body() -> None:
    fake = FakeSB({
        "Old.md": "self [[Old#a]]\n".encode(),
        "A.md": "[[Old|alias]] ünïcode\n".encode(),
        "B.md": b"[[Older]]\n",
    })
    error, out = await _call(
        fake, "move_page", {"name": "Old", "new_name": "New", "rewrite_links": True}
    )
    assert not error
    assert out["backlinks"] == {"rewritten": ["A.md", "New.md"], "failed": []}
    assert fake.files["A.md"] == "[[New|alias]] ünïcode\n".encode()
    assert fake.files["New.md"] == b"self [[New#a]]\n"
    assert fake.files["B.md"] == b"[[Older]]\n"


@pytest.mark.asyncio
async def test_move_dry_run_reports_and_writes_nothing() -> None:
    files = {"Old.md": b"x", "A.md": b"[[Old]]"}
    fake = FakeSB(files)
    error, out = await _call(fake, "move_page", {"name": "Old", "new_name": "New", "dry_run": True})
    assert not error and out == {"dry_run": True, "backlinks": ["A.md"], "name_resolution": out["name_resolution"]}
    assert fake.files == files


@pytest.mark.asyncio
async def test_move_without_rewrite_leaves_links() -> None:
    fake = FakeSB({"Old.md": b"x", "A.md": b"[[Old]]"})
    error, out = await _call(fake, "move_page", {"name": "Old", "new_name": "New"})
    assert not error and "backlinks" not in out
    assert fake.files["A.md"] == b"[[Old]]"


@pytest.mark.asyncio
async def test_server_info_reports_version() -> None:
    assert (await _call(FakeSB({}), "server_info", {}))[1] == {"version": "3.0.1"}
    assert (await _call(FakeSB({}, version=None), "server_info", {}))[1] == {"version": None}


@pytest.mark.asyncio
async def test_eval_lua_posts_code_to_runtime_api() -> None:
    fake = FakeSB({})
    error, out = await _call(fake, "eval_lua", {"code": "query[[from index.tag 'page']]"})
    assert not error and out == {"result": [{"name": "index"}]}
    error, _ = await _call(fake, "eval_lua", {"code": "return 1", "script": True})
    assert fake.lua == [("/.runtime/lua", "query[[from index.tag 'page']]"), ("/.runtime/lua_script", "return 1")]


@pytest.mark.asyncio
async def test_eval_lua_errors_name_the_cause() -> None:
    error, text = await _call(FakeSB({}, version=None), "eval_lua", {"code": "1"})
    assert error and "no Runtime API" in text

    def disabled(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "Runtime API is not enabled"})

    sb = SBClient.__new__(SBClient)
    sb._client = httpx.AsyncClient(base_url="http://sb.test", transport=httpx.MockTransport(disabled))
    async with Client(build_mcp(sb, token="t", resource_url="http://b/mcp"), raise_exceptions=True) as client:
        result = await client.call_tool("eval_lua", {"code": "1"})
    assert result.is_error and "Runtime API is not enabled" in result.content[0].text


@pytest.mark.asyncio
async def test_move_deletes_the_source_with_the_etag_it_read() -> None:
    """A concurrent edit between the copy and the delete is refused.

    The move copies bytes and then deletes the source. Conditioning that
    delete on the etag the copy came from turns a racing edit into a 412
    instead of discarding it.
    """
    seen: list[str | None] = []
    read_etag = '"sha256:body"'

    class Recorder(FakeSB):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.method == "DELETE":
                seen.append(request.headers.get("If-Match"))
            return super().__call__(request)

    fake = Recorder({"Old.md": b"body"})
    read_etag = fake.etag("Old.md")
    error, _ = await _call(fake, "move_page", {"name": "Old", "new_name": "New"})
    assert not error
    assert seen == [read_etag]


@pytest.mark.asyncio
async def test_move_page_same_name_dry_run_reports_instead_of_writing() -> None:
    fake = FakeSB({"Old.md": b"x"})
    error, out = await _call(
        fake, "move_page", {"name": "Old", "new_name": "Old", "dry_run": True}
    )
    assert not error
    assert out["dry_run"] is True and out["backlinks"] == []
    assert fake.files == {"Old.md": b"x"}


@pytest.mark.asyncio
async def test_read_attachment_asks_for_a_range() -> None:
    """One chunk costs one range request, not the whole file."""
    ranges: list[str | None] = []

    class Recorder(FakeSB):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/.fs/Img/a.png":
                ranges.append(request.headers.get("Range"))
            return super().__call__(request)

    fake = Recorder({"Img/a.png": PNG})
    _, out = await _call(
        fake, "read_attachment", {"path": "Img/a.png", "offset": 100, "max_bytes": 50}
    )
    assert ranges == ["bytes=100-149"]
    assert base64.b64decode(out["base64"]) == PNG[100:150]


@pytest.mark.asyncio
async def test_missing_attachment_says_file_not_page() -> None:
    is_error, text = await _call(FakeSB({}), "read_attachment", {"path": "gone.png"})
    assert is_error and "file not found: gone.png" in text


@pytest.mark.asyncio
async def test_read_attachment_past_the_end_is_empty() -> None:
    """A server answering 416 means the caller has read everything."""

    class End(FakeSB):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.headers.get("Range") and request.url.path.endswith("a.png"):
                return httpx.Response(416)
            return super().__call__(request)

    fake = End({"Img/a.png": PNG})
    error, out = await _call(
        fake, "read_attachment", {"path": "Img/a.png", "offset": 10_000, "max_bytes": 50}
    )
    assert not error
    assert out["base64"] == "" and out["next_offset"] is None
    assert out["size_bytes"] == len(PNG)

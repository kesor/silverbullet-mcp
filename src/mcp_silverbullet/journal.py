"""Opt-in tools that read the SilverBullet space directory directly."""

from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.server import MCPServer


_log = logging.getLogger(__name__)


def _is_truthy(raw: str) -> bool:
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class JournalConfig:
    enabled: bool
    space_path: str | None


def resolve_journal_config(environ: dict[str, str]) -> JournalConfig:
    opted_in = _is_truthy(environ.get("MCP_SILVERBULLET_JOURNAL_TOOLS", ""))
    space_path = (environ.get("MCP_SILVERBULLET_SPACE_PATH") or "").strip() or None
    if not opted_in:
        return JournalConfig(enabled=False, space_path=None)
    if space_path is None:
        _log.warning(
            "journal tools disabled: MCP_SILVERBULLET_JOURNAL_TOOLS is set "
            "but MCP_SILVERBULLET_SPACE_PATH is empty"
        )
        return JournalConfig(enabled=False, space_path=None)
    if not os.access(space_path, os.R_OK):
        _log.warning(
            "journal tools disabled: MCP_SILVERBULLET_SPACE_PATH=%s is "
            "not readable", space_path
        )
        return JournalConfig(enabled=False, space_path=space_path)
    _log.info(
        "journal tools enabled: MCP_SILVERBULLET_SPACE_PATH=%s", space_path
    )
    return JournalConfig(enabled=True, space_path=space_path)


@dataclass(frozen=True)
class PageRef:
    name: str
    mtime_iso: str
    size_bytes: int


_DAILY_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")


_STATE_TO_MARKER: dict[str, str] = {
    "todo": " ",
    "done": "x",
    "cancelled": "X",
}


def _validate_check_task_state(state: str) -> str:
    if state not in _STATE_TO_MARKER:
        raise ToolError(
            f"state must be one of: {', '.join(_STATE_TO_MARKER)}"
        )
    return _STATE_TO_MARKER[state]


def _apply_checkbox_flip(body: str, ref: str, target_state: str) -> str | None:
    lines = body.split("\n")
    for i, raw in enumerate(lines):
        match = _TASK_BULLET_RE.match(raw)
        if match and _extract_first_wikilink(match.group(3).strip()) == ref:
            marker = _STATE_TO_MARKER[target_state]
            lines[i] = raw[: match.start(2)] + marker + raw[match.end(2) :]
            return "\n".join(lines)
    return None


@dataclass(frozen=True)
class TaskEntry:
    name: str
    line: int
    state: str
    ref: str | None
    text: str


_TASK_BULLET_RE = re.compile(r"^(\s*)-\s+\[([ xX])\]\s+(.*)$")


_WIKILINK_RE = re.compile(r"\[\[([^\]\[]*?)\]\]")


def _split_frontmatter_lines(body: str) -> tuple[list[str] | None, list[str]]:
    lines = body.split("\n")
    if not lines or lines[0] != "---":
        return None, lines
    close_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx] == "---":
            close_idx = idx
            break
    if close_idx is None:
        return None, lines
    return lines[1:close_idx], lines[close_idx + 1 :]


def _parse_tasks(name: str, body: str) -> list[TaskEntry]:
    frontmatter_lines, body_lines = _split_frontmatter_lines(body)
    if frontmatter_lines is None:
        frontmatter_offset = 1
    else:
        frontmatter_offset = len(frontmatter_lines) + 3
    tasks: list[TaskEntry] = []
    for line_idx, raw in enumerate(body_lines):
        match = _TASK_BULLET_RE.match(raw)
        if match is None:
            continue
        editor_line = line_idx + frontmatter_offset
        state = match.group(2)
        text = match.group(3).strip()
        ref = _extract_first_wikilink(text)
        tasks.append(
            TaskEntry(
                name=name,
                line=editor_line,
                state=state,
                ref=ref,
                text=text,
            )
        )
    return tasks


def _extract_first_wikilink(text: str) -> str | None:
    match = _WIKILINK_RE.search(text)
    if match is None:
        return None
    target = match.group(1)
    pipe_idx = target.find("|")
    if pipe_idx >= 0:
        target = target[:pipe_idx]
    return target or None


def _validate_prefix(prefix: str) -> str:
    if not prefix:
        return prefix
    if prefix.startswith("/"):
        raise ToolError(
            f"journal prefix must not start with '/': {prefix!r}"
        )
    if ".." in prefix:
        raise ToolError(
            f"journal prefix must not contain '..': {prefix!r}"
        )
    return prefix


def _iter_md(
    space_root: Path, prefix: str
) -> Iterator[tuple[Path, str]]:
    validated = _validate_prefix(prefix)
    for path in space_root.rglob("*.md"):
        if any(part.startswith(".") for part in path.relative_to(space_root).parts):
            continue
        rel = path.relative_to(space_root).as_posix()
        if validated and validated not in rel:
            continue
        yield path, rel


def _bucket_key(name: str, mtime_ns: int) -> str:
    basename = name.rsplit("/", 1)[-1]
    match = _DAILY_DATE_RE.match(basename)
    if match is not None:
        return match.group(1)[:7]
    ts = _dt.datetime.fromtimestamp(mtime_ns / 1_000_000_000, tz=_dt.timezone.utc)
    return ts.strftime("%Y-%m")


def _parse_tags(body: str) -> list[str]:
    if not body.startswith("---"):
        return []
    after_open = body[3:]
    if not after_open.startswith("\n"):
        return []
    after_open = after_open[1:]
    m = re.search(r"\n---\r?\n", after_open)
    if m is None:
        return []
    frontmatter = after_open[: m.start()]
    lines = frontmatter.splitlines()
    for idx, raw in enumerate(lines):
        if raw.startswith("tags:"):
            value = raw[len("tags:") :].strip()
            if value:
                return [_unquote(value)]
            items: list[str] = []
            for follow in lines[idx + 1 :]:
                stripped = follow.strip()
                if not stripped.startswith("- "):
                    if stripped == "":
                        continue
                    break
                items.append(stripped[2:].strip())
            return [_unquote(item) for item in items]
    return []


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    return value


def _mtime_iso(mtime_ns: int) -> str:
    ts = _dt.datetime.fromtimestamp(mtime_ns / 1_000_000_000, tz=_dt.timezone.utc)
    return ts.isoformat()


_RG_BIN: str | None = None


def _rg_available() -> bool:
    global _RG_BIN
    if _RG_BIN is None:
        path = shutil.which("rg")
        _RG_BIN = path if path is not None else ""
    return bool(_RG_BIN)


_RG_TIMEOUT_S = 30.0

_SNIPPET_MAX_LEN = 80


def _rg_content_matches(
    query: str,
    files: list[tuple[Path, str]],
) -> dict[str, str] | None:
    if not _rg_available() or not files:
        return None
    assert _RG_BIN is not None
    cmd = [
        _RG_BIN,
        "--json",
        "-i",
        "--no-config",
        "--no-messages",
        "--",
        query,
    ]
    cmd.extend(str(path) for path, _name in files)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=_RG_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        _log.warning(
            "rg search timed out after %.1fs; falling back to Python",
            _RG_TIMEOUT_S,
        )
        return None
    except OSError as exc:
        _log.warning("rg invocation failed: %s; falling back", exc)
        return None
    if proc.returncode not in (0, 1):
        _log.warning(
            "rg failed (exit %d): %s",
            proc.returncode,
            proc.stderr.strip().splitlines()[0] if proc.stderr else "",
        )
        return None
    abs_to_name = {str(path): name for path, name in files}
    matches: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("type") != "match":
            continue
        try:
            path_text = rec["data"]["path"]["text"]
            line_text = rec["data"]["lines"]["text"].rstrip("\n")
        except (KeyError, TypeError):
            continue
        name = abs_to_name.get(path_text)
        if name is None or name in matches:
            continue
        matches[name] = line_text
    return matches


def _safe_read_body(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _content_snippet(query_lower: str, body: str, max_len: int) -> str:
    body_lower = body.lower()
    pos = body_lower.find(query_lower)
    if pos < 0:
        return _body_excerpt(body, max_len)
    line_start = body.rfind("\n", 0, pos) + 1
    line_end = body.find("\n", pos)
    if line_end < 0:
        line_end = len(body)
    line = body[line_start:line_end].strip()
    if len(line) <= max_len:
        return line
    match_in_line = pos - line_start
    half = max_len // 2
    start = max(0, match_in_line - half)
    end = start + max_len
    if end > len(line):
        end = len(line)
        start = max(0, end - max_len)
    snippet = line[start:end].strip()
    prefix = "… " if start > 0 else ""
    suffix = " …" if end < len(line) else ""
    return f"{prefix}{snippet}{suffix}"


def _body_excerpt(body: str, max_len: int) -> str:
    text = body
    if text.startswith("---"):
        m = re.search(r"\n---\r?\n", text[3:])
        if m is not None:
            text = text[3 + m.end():]
    text = text.strip().replace("\n", " ")
    if len(text) > max_len:
        return text[:max_len].rstrip() + "…"
    return text


def _normalize_query(query: str) -> str:
    normalized = " ".join(query.split())
    if not normalized:
        raise ToolError("query must not be empty")
    return normalized


async def _journal_histogram(
    space_root: Path, prefix: str
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for path, name in _iter_md(space_root, prefix):
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            continue
        key = _bucket_key(name, mtime_ns)
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


async def _tag_summary(
    space_root: Path, prefix: str
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for path, _name in _iter_md(space_root, prefix):
        try:
            body = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for tag in _parse_tags(body):
            counts[tag] = counts.get(tag, 0) + 1
    return dict(
        sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    )


async def _recent_pages(
    space_root: Path, *, limit: int, prefix: str
) -> list[PageRef]:
    if limit <= 0:
        return []
    pages: list[tuple[int, Path, str]] = []
    for path, name in _iter_md(space_root, prefix):
        try:
            stat = path.stat()
        except OSError:
            continue
        pages.append((stat.st_mtime_ns, path, name))
    pages.sort(key=lambda item: (-item[0], item[2]))
    return [
        PageRef(
            name=name,
            mtime_iso=_mtime_iso(item_mtime_ns),
            size_bytes=item_path.stat().st_size,
        )
        for item_mtime_ns, item_path, name in pages[:limit]
    ]


async def _pages_touching_topic(
    space_root: Path, query: str, prefix: str
) -> list[dict[str, str]]:
    q = _normalize_query(query)
    q_lower = q.lower()
    files = list(_iter_md(space_root, prefix))

    rg_matches: dict[str, str] | None = None
    if _rg_available():
        rg_matches = _rg_content_matches(q, files)

    results: list[dict[str, str]] = []
    for path, name in files:
        nm = q_lower in name.lower()
        if rg_matches is not None:
            cm = name in rg_matches
            if not (nm or cm):
                continue
            body = _safe_read_body(path)
            if body is None:
                continue
            snippet = _content_snippet(q_lower, body, _SNIPPET_MAX_LEN) if cm else _body_excerpt(body, _SNIPPET_MAX_LEN)
        else:
            body = _safe_read_body(path)
            if body is None:
                continue
            cm = q_lower in body.lower()
            if not (nm or cm):
                continue
            snippet = _content_snippet(q_lower, body, _SNIPPET_MAX_LEN) if cm else _body_excerpt(body, _SNIPPET_MAX_LEN)

        if nm and cm:
            kind = "both"
        elif nm:
            kind = "name"
        else:
            kind = "content"
        results.append({"name": name, "match": kind, "snippet": snippet})

    results.sort(key=lambda r: r["name"])
    return results


_SEARCH_DEFAULT_LIMIT = 20
_SEARCH_HARD_LIMIT = 100


def _validate_search_limit(limit: int) -> int:
    if limit < 1:
        raise ToolError(
            f"limit must be a positive integer; got {limit}"
        )
    if limit > _SEARCH_HARD_LIMIT:
        raise ToolError(
            f"limit {limit} exceeds hard cap of "
            f"{_SEARCH_HARD_LIMIT}; narrow the query or prefix "
            f"instead of raising the cap"
        )
    return limit


async def _search_pages(
    space_root: Path,
    query: str,
    prefix: str,
    limit: int,
) -> list[dict[str, str]]:
    validated_limit = _validate_search_limit(limit)
    results = await _pages_touching_topic(space_root, query, prefix)
    return results[:validated_limit]


_BACKLINK_WIKILINK_RE = re.compile(r"\[\[([^\[\]]+?)\]\]")


def _normalize_link_target(target: str) -> str:
    stripped = target.strip().strip("/")
    if stripped.endswith(".md"):
        stripped = stripped[: -len(".md")]
    return stripped.strip("/")


async def _find_backlinks(
    space_root: Path, target: str
) -> list[dict[str, object]]:
    normalized = _normalize_link_target(target)
    if not normalized:
        return []
    results: list[dict[str, object]] = []
    for path, name in _iter_md(space_root, prefix=""):
        try:
            body = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for line_idx, raw_line in enumerate(body.splitlines(), start=1):
            for match in _BACKLINK_WIKILINK_RE.finditer(raw_line):
                link_target = match.group(1)
                pipe_idx = link_target.find("|")
                if pipe_idx >= 0:
                    link_target = link_target[:pipe_idx]
                if _normalize_link_target(link_target) == normalized:
                    results.append(
                        {
                            "file": name,
                            "line": line_idx,
                            "text": raw_line.strip(),
                        }
                    )
                    break
    return results


async def _list_tasks_for_space(
    space_root: Path, prefix: str
) -> list[dict[str, object]]:
    tasks: list[dict[str, object]] = []
    validated_prefix = _validate_prefix(prefix)
    for path, name in _iter_md(space_root, validated_prefix):
        try:
            body = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for entry in _parse_tasks(name, body):
            tasks.append(
                {
                    "name": entry.name,
                    "ref": entry.ref,
                    "line": entry.line,
                    "state": entry.state,
                    "text": entry.text,
                }
            )
    tasks.sort(key=lambda t: (t["name"], t["line"]))
    return tasks


def register_journal_tools(
    mcp: MCPServer,
    config: JournalConfig,
) -> None:
    if not config.enabled:
        return
    assert config.space_path is not None
    root = Path(config.space_path)

    @mcp.tool(
        title="Journal histogram",
        description=(
            "Count *.md pages per YYYY-MM, from a YYYY-MM-DD filename or "
            "else the file mtime. Only paths containing prefix."
        ),
    )
    async def journal_histogram(prefix: str = "") -> dict[str, int]:
        return await _journal_histogram(root, prefix)

    @mcp.tool(
        title="Tag summary",
        description=(
            "Count each value under tags: in the frontmatter of *.md "
            "pages. Only paths containing prefix."
        ),
    )
    async def tag_summary(prefix: str = "") -> dict[str, int]:
        return await _tag_summary(root, prefix)

    @mcp.tool(
        title="Recent pages",
        description=(
            "Most recently modified *.md pages, newest first, as {name, "
            "mtime_iso, size_bytes}. Only paths containing prefix."
        ),
    )
    async def recent_pages(
        limit: int = 10, prefix: str = ""
    ) -> list[dict[str, object]]:
        return [
            {
                "name": ref.name,
                "mtime_iso": ref.mtime_iso,
                "size_bytes": ref.size_bytes,
            }
            for ref in await _recent_pages(root, limit=limit, prefix=prefix)
        ]

    @mcp.tool(
        title="Pages touching topic",
        description=(
            "Case-insensitive substring search over *.md page paths and "
            "bodies. Each match has name, the match kind (name, content "
            "or both) and a snippet. Unbounded; prefer search_pages. Only"
            " paths containing prefix."
        ),
    )
    async def pages_touching_topic(
        query: str, prefix: str = ""
    ) -> list[dict[str, str]]:
        return await _pages_touching_topic(root, query, prefix)

    @mcp.tool(
        title="Search pages",
        description=(
            "Like pages_touching_topic but returns at most limit matches "
            "(default 20, max 100). query must not be empty. Only paths "
            "containing prefix."
        ),
    )
    async def search_pages(
        query: str,
        prefix: str = "",
        limit: int = _SEARCH_DEFAULT_LIMIT,
    ) -> list[dict[str, str]]:
        _normalize_query(query)
        _validate_prefix(prefix)
        return await _search_pages(root, query, prefix, limit)

    @mcp.tool(
        title="Find backlinks",
        description=(
            "Lines in *.md pages that wikilink to target, as {file, line,"
            " text}. target ignores leading/trailing slashes and a .md "
            "suffix; [[target|alias]] matches. Self-links are included. "
            "No matches returns []."
        ),
    )
    async def find_backlinks(
        target: str,
    ) -> list[dict[str, object]]:
        if not target or not target.strip():
            raise ToolError("target must not be empty")
        return await _find_backlinks(root, target)


__all__ = [
    "JournalConfig",
    "PageRef",
    "TaskEntry",
    "register_journal_tools",
    "resolve_journal_config",
]

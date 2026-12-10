"""Helpers for reading the JSON payload out of a tool call result.

Tools return one JSON text block and no ``structuredContent`` since
the gateway fix (``_install_text_only_tool_results`` in
``mcp_silverbullet.server``), so a test that wants the payload parses
``content[0].text``.
"""

from __future__ import annotations

import json
from typing import Any


def payload(result: Any) -> Any:
    """The tool's JSON payload, or ``None`` when the result carries no JSON."""
    for block in result.content:
        if getattr(block, "type", None) == "text":
            try:
                return json.loads(block.text)
            except ValueError:
                return None
    return None


_PAGING_KEYS = ("offset", "total_chars", "complete", "next_offset", "total")


def strip_paging(value: Any) -> Any:
    """``value`` without the paging fields ``read_page`` / ``list_pages`` add."""
    if not isinstance(value, dict):
        return value
    return {k: v for k, v in value.items() if k not in _PAGING_KEYS}

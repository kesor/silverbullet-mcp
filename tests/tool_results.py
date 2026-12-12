from __future__ import annotations

import json
from typing import Any


def payload(result: Any) -> Any:
    for block in result.content:
        if getattr(block, "type", None) == "text":
            try:
                return json.loads(block.text)
            except ValueError:
                return None
    return None


_PAGING_KEYS = ("offset", "total_chars", "complete", "next_offset", "total")


def strip_paging(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    return {k: v for k, v in value.items() if k not in _PAGING_KEYS}

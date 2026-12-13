import re
import tempfile
from pathlib import Path

import httpx2 as httpx
import pytest
from mcp.client import Client

from mcp_silverbullet.journal import JournalConfig
from mcp_silverbullet.sb_client import SBClient
from mcp_silverbullet.server import build_mcp

EDIT_TOOLS = (
    "append_to_page",
    "prepend_to_page",
    "patch_page_lines",
    "patch_page_replace",
    "check_task",
)

# Facts an agent cannot learn from the input schema alone.
FACTS = {
    "read_page": [
        "raw markdown",
        "offset=next_offset",
        "next_offset is null",
        "Never write back a body read with complete=false",
    ],
    "list_pages": ["offset=next_offset", "sorted by name", "names only", "search_pages"],
    "create_page": ["use write_page to overwrite"],
    "move_page": ["never overwrites", "never raises 412", "both pages now exist"],
    "patch_page_replace": ["no regex", "replace_all"],
    "check_task": ["case-sensitive", "patch_page_lines"],
    **{name: ["dry_run", "max_retries", "if_match"] for name in EDIT_TOOLS},
}
INSTRUCTION_FACTS = ["Foo.txt.md", "name_resolution", "complete=false"]
# A ceiling on the whole tool surface, not a per-tool rule: 21 tools at about
# 380 characters each keeps the list near 8k while leaving room for one more
# tool before anyone has to cut prose again.
DESCRIPTION_BUDGET = 8000
TICKET_TAG = re.compile(r"\b(T\d{1,3}[a-z]?|v1\.\d)\b")


def _server():
    sb = SBClient.__new__(SBClient)
    sb._client = httpx.AsyncClient(
        base_url="http://sb.test",
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
    )
    journal = JournalConfig(enabled=True, space_path=tempfile.mkdtemp())
    return build_mcp(sb, token="t", resource_url="http://b/mcp", journal=journal)


async def _descriptions() -> dict[str, str]:
    async with Client(_server(), raise_exceptions=True) as client:
        tools = (await client.list_tools()).tools
    return {t.name: t.description or "" for t in tools}


@pytest.mark.asyncio
async def test_descriptions_state_the_agent_facing_contract() -> None:
    descriptions = await _descriptions()
    missing = {
        name: [fact for fact in facts if fact not in descriptions[name]]
        for name, facts in FACTS.items()
    }
    assert not {k: v for k, v in missing.items() if v}
    instructions = _server().instructions or ""
    assert [f for f in INSTRUCTION_FACTS if f not in instructions] == []


@pytest.mark.asyncio
async def test_descriptions_stay_within_budget() -> None:
    descriptions = await _descriptions()
    assert sum(map(len, descriptions.values())) <= DESCRIPTION_BUDGET


def test_source_carries_no_ticket_tags() -> None:
    src = Path(__file__).parent.parent / "src" / "mcp_silverbullet"
    hits = [
        f"{path.name}:{n}"
        for path in sorted(src.glob("*.py"))
        for n, line in enumerate(path.read_text().splitlines(), 1)
        if TICKET_TAG.search(line)
    ]
    assert hits == []

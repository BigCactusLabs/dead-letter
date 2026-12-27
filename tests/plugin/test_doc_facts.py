"""Pin facts that agent-read documents restate to the MCP server source.

The runtime contract (docs/reference/contracts-mcp.md) is the home for MCP
tool names, per-call caps and presets. The documents below repeat some of
those facts because agents and catalog readers use them without following
links. These tests fail when a repeated fact stops matching the source.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

from dead_letter.backend import mcp_server

ROOT = Path(__file__).resolve().parents[2]
MIB = 1024 * 1024

# Documents that list all five MCP tools by name.
TOOL_LISTS = (
    "README.md",
    "llms-install.md",
    "skills/dead-letter/SKILL.md",
    "docs/reference/contracts-mcp.md",
)

# Documents that name every preset.
PRESET_LISTS = (
    "README.md",
    "skills/dead-letter/SKILL.md",
    "plugin/skills/dead-letter-context/SKILL.md",
    "docs/reference/contracts-mcp.md",
    "docs/reference/contracts-cli.md",
)

# Documents that state per-call caps in numbers. Every cap-shaped number in
# them must equal the source value.
CAP_DOCS = (
    "README.md",
    "llms-install.md",
    "context7.json",
    "mcpb/manifest.json",
    "skills/dead-letter/SKILL.md",
    "plugin/skills/dead-letter-context/SKILL.md",
    "plugin/commands/mbox.md",
    "plugin/commands/triage.md",
    "plugin/README.md",
    "docs/reference/contracts-mcp.md",
    "docs/recipes/local-agent-mcp.md",
    "docker/mcp-registry/readme.md",
)

_MIB_RE = re.compile(r"(\d+) MiB")
_MESSAGES_RE = re.compile(r"(\d{1,3}(?:,\d{3})+|\d{3,}) messages")
_EML_FILES_RE = re.compile(r"(\d+) `?\.eml`? files")
_FLAG_RE = re.compile(r"`((?:strip|include|embed)_[a-z_]+|no_calendar_summary)`")


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _tool_names() -> set[str]:
    return {tool.name for tool in asyncio.run(mcp_server.mcp.list_tools())}


@pytest.mark.parametrize("relative", TOOL_LISTS)
def test_documents_name_every_mcp_tool(relative: str) -> None:
    text = _read(relative)
    missing = sorted(name for name in _tool_names() if name not in text)
    assert missing == [], f"{relative} does not name MCP tools: {missing}"


@pytest.mark.parametrize("relative", PRESET_LISTS)
def test_documents_name_every_preset(relative: str) -> None:
    text = _read(relative)
    missing = sorted(name for name in mcp_server.PRESETS if f"`{name}`" not in text)
    assert missing == [], f"{relative} does not name presets: {missing}"


@pytest.mark.parametrize("relative", CAP_DOCS)
def test_stated_caps_match_source(relative: str) -> None:
    text = _read(relative)
    expected = {
        "MiB": mcp_server.MCP_MAX_MBOX_BYTES // MIB,
        "messages": mcp_server.MCP_MAX_MBOX_MESSAGES,
        ".eml files": mcp_server.MCP_MAX_DIRECTORY_FILES,
    }
    found = {
        "MiB": {int(m) for m in _MIB_RE.findall(text)},
        "messages": {int(m.replace(",", "")) for m in _MESSAGES_RE.findall(text)},
        ".eml files": {int(m) for m in _EML_FILES_RE.findall(text)},
    }
    assert any(found.values()), f"{relative} states no cap; remove it from CAP_DOCS"
    for unit, values in found.items():
        assert values <= {expected[unit]}, (
            f"{relative} states {sorted(values)} {unit}; source says {expected[unit]}"
        )


@pytest.mark.parametrize("relative", sorted({*TOOL_LISTS, *PRESET_LISTS, *CAP_DOCS}))
def test_named_conversion_flags_exist(relative: str) -> None:
    unknown = sorted(set(_FLAG_RE.findall(_read(relative))) - mcp_server._CONVERSION_FLAGS)
    assert unknown == [], f"{relative} names unknown conversion flags: {unknown}"

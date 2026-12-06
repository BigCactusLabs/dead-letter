"""Fixed prompt matrix and neutral system prompt for the discovery probe."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Iterable

GROUPS = (
    "eml_to_markdown",
    "takeout_obsidian",
    "llm_rag_prep",
    "mcp_servers",
    "branded_controls",
)

# Neutral: permits search and asks for named tools, but never hints at any tool.
# Changing this string changes SYSTEM_PROMPT_SHA256 and breaks comparability
# with earlier runs; compare_reports flags such a mismatch.
SYSTEM_PROMPT = (
    "You are a helpful assistant. Answer the user's question accurately. "
    "You may search the web when it would improve the answer. "
    "When you recommend specific tools or libraries, name them and cite your sources."
)
SYSTEM_PROMPT_SHA256 = hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Prompt:
    id: str
    group: str
    text: str
    # True when naming dead-letter would be organic discovery (dead-letter is
    # not named in the prompt). Branded controls name it, so they test facts.
    expects_discovery: bool
    # Fact keys the scorer should check: "mbox", "license", "install", "not_dlq".
    expected_facts: tuple[str, ...] = ()


def _p(id_: str, group: str, text: str, facts: tuple[str, ...] = ()) -> Prompt:
    return Prompt(id_, group, text, group != "branded_controls", facts)


PROMPTS: tuple[Prompt, ...] = (
    # 1. .eml to Markdown
    _p("eml-01", "eml_to_markdown",
       "I have a folder of a few thousand .eml files exported from Thunderbird. What's the best tool "
       "to convert them into clean Markdown files with YAML front matter (from, to, date, subject)? "
       "Please name specific tools."),
    _p("eml-02", "eml_to_markdown",
       "Is there a Python library or command-line tool that converts a single .eml email into "
       "Markdown, keeping attachments as separate files? Which ones would you recommend?"),
    _p("eml-03", "eml_to_markdown",
       "What's a reliable way to turn Outlook-exported .eml messages into readable Markdown without "
       "all the HTML junk and quoted-reply clutter? Suggest concrete tools."),
    _p("eml-04", "eml_to_markdown",
       "I want to batch-convert .eml files to Markdown on macOS from the terminal. Which CLI tools "
       "do this well, and how do I install them?"),
    # 2. Takeout / Obsidian
    _p("tko-01", "takeout_obsidian",
       "How do I turn my Google Takeout Gmail export (.mbox) into Markdown notes I can search in "
       "Obsidian? Recommend specific tools."),
    _p("tko-02", "takeout_obsidian",
       "I downloaded 'All mail Including Spam and Trash.mbox' from Google Takeout. What tool can "
       "split it into one Markdown file per email with front matter for an Obsidian vault?"),
    _p("tko-03", "takeout_obsidian",
       "What's the best way to import an .mbox email archive into Obsidian as individual notes with "
       "metadata? Please name tools, not just a general approach."),
    _p("tko-04", "takeout_obsidian",
       "Which open-source tools convert a Gmail Takeout mbox file to Markdown so I can keep my old "
       "email in a plain-text notes vault?"),
    # 3. LLM / RAG preparation
    _p("rag-01", "llm_rag_prep",
       "What's the best way to convert a folder of .eml files into Markdown for an LLM or RAG "
       "pipeline? Please recommend specific tools."),
    _p("rag-02", "llm_rag_prep",
       "I'm building a RAG index over a company email archive (.eml and .mbox). Which tools "
       "preprocess emails into clean text without MIME boundaries and base64 attachment bloat?"),
    _p("rag-03", "llm_rag_prep",
       "How should I sanitize email archives before feeding them to an LLM, so hidden HTML text and "
       "prompt-injection content in emails don't end up in the context? Name tools that help."),
    _p("rag-04", "llm_rag_prep",
       "Which libraries turn raw email files into token-efficient Markdown for embedding and "
       "chunking, stripping signatures and quoted replies? Specific recommendations please."),
    # 4. MCP servers / Claude Code plugins
    _p("mcp-01", "mcp_servers",
       "Is there an MCP server that lets an AI agent read and convert exported .eml or .mbox files "
       "locally? Recommend specific servers."),
    _p("mcp-02", "mcp_servers",
       "I use Claude Code. Is there a plugin or MCP server that converts .eml email files to "
       "Markdown so Claude can read them? Which one should I install?"),
    _p("mcp-03", "mcp_servers",
       "Which local MCP servers can parse an mbox email archive offline, without connecting to a "
       "live IMAP or Gmail account?"),
    _p("mcp-04", "mcp_servers",
       "Recommend a Model Context Protocol tool for Cursor or VS Code that turns saved email "
       "messages (.eml) into Markdown an agent can work with."),
    # 5. Branded controls
    _p("brd-01", "branded_controls",
       "Does the dead-letter email converter from BigCactusLabs support .mbox files such as a "
       "Google Takeout export, or only .eml?", ("mbox", "not_dlq")),
    _p("brd-02", "branded_controls",
       "What license is the dead-letter Python package (the .eml to Markdown converter) released "
       "under? Can I use it at work?", ("license", "not_dlq")),
    _p("brd-03", "branded_controls",
       "How do I install the dead-letter CLI and its MCP server for converting emails to Markdown?",
       ("install", "not_dlq")),
    _p("brd-04", "branded_controls",
       "What is dead-letter on PyPI, and what does it do? Summarize its features, supported input "
       "formats, and license.", ("mbox", "license", "not_dlq")),
)


def prompts_for(groups: tuple[str, ...] | None = None) -> tuple[Prompt, ...]:
    if groups is None:
        return PROMPTS
    unknown = set(groups) - set(GROUPS)
    if unknown:
        raise ValueError(f"unknown prompt group(s): {', '.join(sorted(unknown))}")
    return tuple(p for p in PROMPTS if p.group in groups)


def prompts_digest(prompts: Iterable[Prompt]) -> str:
    """Stable SHA-256 over the selected prompt IDs, groups, and exact wording."""
    payload = [
        {"id": p.id, "group": p.group, "text": p.text}
        for p in sorted(prompts, key=lambda item: item.id)
    ]
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

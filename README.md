<!-- mcp-name: io.github.BigCactusLabs/dead-letter -->

<p align="center">
  <img src="https://raw.githubusercontent.com/BigCactusLabs/dead-letter/main/docs/brand/production/readme-logo.png" width="128" alt="dead-letter">
</p>

# dead-letter

[![PyPI package](https://img.shields.io/pypi/v/dead-letter?label=PyPI%20package&cacheSeconds=300)](https://pypi.org/project/dead-letter/)
[![Python versions](https://img.shields.io/pypi/pyversions/dead-letter?label=Python&cacheSeconds=300)](https://pypi.org/project/dead-letter/)
[![CI](https://github.com/BigCactusLabs/dead-letter/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/BigCactusLabs/dead-letter/actions/workflows/ci.yml)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://github.com/BigCactusLabs/dead-letter/blob/main/LICENSE)

**Turn `.eml` and `.mbox` email exports into clean, local, LLM-ready Markdown.**

dead-letter converts `.eml` files, `.mbox` archives, and Gmail Takeout downloads into clean Markdown with YAML front matter — threads split, signatures and hidden text stripped, attachments indexed or extracted, calendars summarized. One file or ten thousand.

Use it to build a readable email archive, move mail into Obsidian or local search, or prepare email for RAG and agent pipelines without feeding raw MIME and base64 into your context window. Runs locally; no account, upload, or API key required.

<p align="center">
  <a href="https://github.com/BigCactusLabs/dead-letter/blob/main/docs/recipes/demo/README.md"><img src="https://raw.githubusercontent.com/BigCactusLabs/dead-letter/main/docs/recipes/demo/dead-letter-before-after.png" width="840" alt="Before and after running dead-letter convert renewal-quote.eml with released dead-letter 0.5.0: a 6.1 KB (3,455 tokens) raw .eml with RFC 2047 headers, HTML table, hidden display:none text, quoted reply, and base64 PDF becomes a 432 B (134 tokens, -96%) Markdown file with YAML front matter, Markdown table, and indexed attachment"></a>
</p>

## ⚡ Try it

With [`uv`](https://docs.astral.sh/uv/), run dead-letter without installing it globally:

```bash
uvx --python 3.12 dead-letter convert message.eml
uvx --python 3.12 dead-letter convert message.eml --stdout          # pipe clean Markdown straight to stdout
uvx --python 3.12 dead-letter convert "Takeout/Mail/All mail.mbox" --output markdown/
```

The same command accepts a folder of `.eml` files or a compressed Gmail Takeout `.zip` / `.tgz` archive. See the [Takeout to Obsidian recipe](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/recipes/takeout-to-obsidian.md) for a full vault walkthrough, or browse all [conversion recipes](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/recipes/README.md).

For Homebrew, pip, pipx, and source installs, see [Install](#-install). For AI agent and MCP client setup, see [MCP Server](#-mcp-server) or [`llms-install.md`](https://github.com/BigCactusLabs/dead-letter/blob/main/llms-install.md).

## ✨ What it does

- **Full-fidelity MIME → Markdown** — HTML sanitization, Markdown tables and links, Gmail/Outlook thread segmentation, forwarded `message/rfc822` attachments rendered as sections, inline image handling, and `.ics` calendar summaries
- **Hidden-text & prompt-injection defense (on by default)** — removes text hidden with inline CSS, `<style>` / `@layer` / `@media` rules, low opacity, off-screen positioning, zero-size clips or scales, unrendered HTML elements, unreadably small fonts, and Unicode tag characters, and escapes literal Markdown image syntax (`--no-strip-hidden-text` keeps hidden text; remaining mail is still untrusted data)
- **MBOX & Gmail Takeout** — streams flat `.mbox` files (with opt-in resumable `--mbox-resume` and per-message `--mbox-timeout` worker isolation) and Takeout `.zip`/`.tgz` archives from the CLI or Python; see the [Takeout guide](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/reference/gmail-takeout.md)
- **CLI built for pipelines** — convert files, folders, or archives with shared presets (`default`, `clean`, `verbose`, `raw`), `--stdout` streaming (plus single-message stdin `convert - --stdout` on `main`), `--json` output, `.dead-letter-report.json` audit reports, `dead-letter diagnostics`, and `dead-letter doctor`
- **Watch folders** *(on `main`, planned for the next release)* — `dead-letter watch` converts `.eml` files as they land in a directory, as flat Markdown or Cabinet-style bundles, and leaves the originals in place by default
- **MCP server & Skills over MCP** — local stdio server for Claude Desktop, Claude Code, Codex, VS Code, Cursor, and Cline; converts `.eml` files, bundles, folders, and bounded flat `.mbox` archives, and serves the portable Agent Skill directly to supporting clients
- **Claude plugin & portable Agent Skill** — marketplace plugin for Claude Code / Cowork (`/dead-letter:convert`, `/dead-letter:summarize`, `/dead-letter:triage`, `/dead-letter:cabinet`, `/dead-letter:mbox`) plus a host-agnostic Agent Skill
- **Python API** — `convert()`, `convert_dir()`, and `convert_to_bundle()` for file/folder pipelines, plus in-memory `convert_bytes()` / `convert_stream()`, lazy `iter_convert_dir()`, and `ConvertOptions.from_preset()` *(on `main`, planned for the next release)*

## 🧠 Built for LLM Pipelines

Raw `.eml` files are noisy input for downstream LLM and retrieval pipelines — MIME headers, multipart boundaries, duplicated HTML/plain bodies, hidden markup, and base64 attachments all get mixed into the text path.

dead-letter normalizes each message into Markdown with YAML front matter so text, sender attribution, links, and attachment names are ready for chunking or indexing without MIME parsing. Default `convert()` and `convert_dir()` runs write one `.md` per message. Bundle and Cabinet workflows additionally split out decoded files under `attachments/`, keeping Markdown ready for text ingestion while PDFs, spreadsheets, and calendars stay separated for whatever downstream parser you already use.

For agent workflows, the MCP server exposes conversion and diagnostics locally without shelling out. Conversion runs on your machine; your chosen MCP host may still send returned email text to a remote model provider.

### 📊 Token-cost & fidelity benchmarks

dead-letter's value isn't fewer tokens than every alternative — it's **fidelity per token**: keeping useful email structure without carrying raw MIME into context. Measured across an 11-message synthetic corpus of HTML threads, attachments, and newsletters (`o200k_base`, structured thread mode):

- **~89% fewer tokens than the raw `.eml`** in the reported aggregate comparison — the attachment category's median drops from ~126k tokens raw to 178 converted.
- **Structure survives** — thread turns, sender attribution, links, and attachment filenames remain readable (3/3 attachment filenames retained vs 0/3 for naive baselines).

Those counts measure the Markdown representation, not retained binary attachment contents or downstream answer quality. The benchmark is honest about where it loses: naive extraction is fewer tokens when you don't mind throwing away metadata, links, and thread structure. Full tables and one-command reproduce instructions live in [`benchmarks/`](https://github.com/BigCactusLabs/dead-letter/tree/main/benchmarks/).

For a broader **head-to-head comparison** against Docling, OpenDocKit, ezmd, Xberg, Unstructured, MarkItDown, and stdlib baselines — 56 `.eml` + 3 `.mbox` synthetic fixtures covering threads, tables, calendar invites, MBOX framing, and hidden-text safety, plus a 34-fixture external corpus written by other projects and an optional downstream QA track — see the standalone Apache-2.0 suite in [`benchmarks/email_bench/`](https://github.com/BigCactusLabs/dead-letter/blob/main/benchmarks/email_bench/README.md). It is written by dead-letter's authors.

<p align="center">
  <a href="https://github.com/BigCactusLabs/dead-letter/blob/main/benchmarks/email_bench/README.md">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/BigCactusLabs/dead-letter/main/benchmarks/email_bench/charts/fidelity_vs_tokens-dark.svg">
      <img src="https://raw.githubusercontent.com/BigCactusLabs/dead-letter/main/benchmarks/email_bench/charts/fidelity_vs_tokens.svg" width="800" alt="Composite score against median output tokens per message across email-to-Markdown engines (higher and further left is better)">
    </picture>
  </a>
</p>

## 📦 Install

Pick one route. The [distribution map](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/reference/distribution.md) explains how channels fit together; you do not need all of them. Requires Python 3.12+.

| You want | Start here |
| --- | --- |
| Core CLI, MCP server, or Python API | Homebrew, pip, pipx, or `uvx` below |
| `dead-letter watch` (on `main`, not in a release yet) | [From source](#-install) below |
| Claude Desktop, VS Code, Cursor, Cline, or Codex | [MCP Server](#-mcp-server) |
| Claude Code / Cowork slash commands | [Plugin](https://github.com/BigCactusLabs/dead-letter/blob/main/plugin/README.md) |
| Container-isolated MCP | [Containers](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/reference/containers.md) |
| Portable agent instructions | [Agent Skill](#agent-skill-any-host) |

**Homebrew** (Apple silicon macOS; installs CLI + `dead-letter-mcp`):

```bash
brew tap BigCactusLabs/tap
brew install dead-letter
```

In `0.5.0`, `[mcp]` is an empty compatibility alias and bare `dead-letter` still bundles MCP. On `main` (planned for the next release), `[mcp]` becomes required for `dead-letter-mcp` (which exits `1` with an install hint if absent), bare `dead-letter` installs only the lean 6-dependency core converter, and `dead-letter[cli]` adds `watchfiles` for `dead-letter watch`.

**pip:**

```bash
pip install dead-letter            # core converter and CLI
pip install 'dead-letter[mcp]'     # core, CLI, and local stdio MCP server
```

**pipx** (isolated CLI / MCP install):

```bash
pipx install dead-letter            # dead-letter CLI
pipx install 'dead-letter[mcp]'     # dead-letter and dead-letter-mcp
```

**uvx** (run without a global install):

```bash
uvx --python 3.12 dead-letter convert message.eml
uvx --python 3.12 --from 'dead-letter[mcp]' dead-letter-mcp
```

Unpinned `uvx` commands use uv's cache and may download Python on first use; see [version pinning](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/reference/distribution.md#pin-the-thing-you-actually-install) for reviewed deployments.

**From source** (the only way to run `dead-letter watch` until the next release):

```bash
git clone https://github.com/BigCactusLabs/dead-letter.git
cd dead-letter
uv sync --extra cli --extra mcp --locked   # CLI, watch support, and MCP server (--extra dev for all extras)
uv run dead-letter watch inbox/ --output notes/
```

### Agent Skill (any host)

Install the portable Agent Skill into a skill-aware agent (`gh` 2.90+):

```bash
gh skill install BigCactusLabs/dead-letter dead-letter --agent claude-code
gh skill install BigCactusLabs/dead-letter dead-letter --agent codex
gh skill install BigCactusLabs/dead-letter dead-letter --agent github-copilot
```

The portable skill is independent of the Claude plugin. Pin a reviewed release tag (`dead-letter@vX.Y.Z`) or commit for reproducibility; see [Agent Discovery](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/reference/agent-discovery.md) for other installers, manual copy, and Skills over MCP.

## 🚀 Quick Start

### CLI

```bash
# Single file, directory, or Gmail Takeout / MBOX archive
dead-letter convert message.eml
dead-letter convert inbox/ --output out/
dead-letter convert takeout.zip --output vault/
dead-letter convert export.mbox --output vault/ --mbox-resume

# Presets, stdout piping, structured JSON, and audit reports
dead-letter convert message.eml --preset clean --stdout
dead-letter convert inbox/ --output out/ --json --report

# Unreleased, on main: pipe one .eml through stdin or watch a folder (from a source checkout)
uv run dead-letter convert - --stdout < message.eml
uv run dead-letter watch inbox/ --output notes/
uv run dead-letter watch inbox/ --output cabinet/ --bundle

# Inspect conversion quality and environment health without writing files
dead-letter diagnostics message.eml --json
dead-letter doctor
dead-letter --version
```

`--preset` applies the same `default`, `clean`, `verbose`, and `raw` bundles as the MCP server; explicit flags and `--no-*` negations override the preset. In 0.5.0, a run without `--preset` strips hidden text only; on `main` (unreleased), it equals `--preset default`, which also strips signatures, tracking pixels, and signature images. Presets control cleanup only: HTML recovery (`--allow-fallback-on-html-error`, `--allow-html-repair-on-panic`) is opt-in on the CLI and in Python (always on in MCP). Directory runs scan recursively for `.eml` files and skip symlinks resolving outside the input tree. With `--report`, `.dead-letter-report.json` is written to `--output` (or next to the input when `--output` is omitted).

`dead-letter watch` is on `main` and planned for the next release. It starts with the `.eml` files already in the folder (skip them with `--no-existing`), then converts new and modified ones once they stop changing. Sources stay put unless you pass `--delete-eml` or, with `--bundle`, `--source-handling move`. Restarting converts whatever is still in the folder again. `--json` streams one JSON object per event.

From a source checkout, prefix CLI commands with `uv run`. Full CLI options and exit codes: [CLI contract](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/reference/contracts-cli.md).

## 🐍 Python API

```python
from dead_letter import convert, ConvertOptions

result = convert("message.eml")
print(result.subject, result.sender, result.output)

clean = convert("message.eml", options=ConvertOptions(
    strip_signatures=True,
    strip_quoted_headers=True,
    strip_signature_images=True,
    strip_tracking_pixels=True,
))
```

`strip_hidden_text` is on by default; pass `strip_hidden_text=False` to keep hidden text. On `main` (unreleased), `strip_signatures`, `strip_signature_images`, and `strip_tracking_pixels` are on by default too; pass `False` to keep that content. See [Quality Diagnostics](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/reference/quality-diagnostics.md) for `stripped_hidden_text` and attachment retention counts.

**Bundle conversion** (Markdown + decoded attachments + source in one directory):

```python
from dead_letter import convert_to_bundle

bundle = convert_to_bundle("message.eml", bundle_root="cabinet/", source_handling="copy")
print(bundle.markdown)     # cabinet/message/message.md
print(bundle.attachments)  # retained extracted files under cabinet/message/attachments/
```

Pass `source_handling="copy"` to preserve the original `.eml`; omitted, `convert_to_bundle()` defaults to `source_handling="move"`. Attachment filenames are sanitized per platform before writing.

**In-memory and streaming conversion *(unreleased, on `main`)***:

```python
from dead_letter import ConvertOptions, convert_bytes, convert_stream, iter_convert_dir

out = convert_bytes(raw_eml_bytes, options=ConvertOptions.from_preset("clean"))
print(out.markdown, out.metadata["subject"], out.diagnostics)

with open("message.eml", "rb") as stream:
    streamed = convert_stream(stream)  # size-bounded, zero temporary files

for r in iter_convert_dir("inbox/", output="out/"):
    print(f"{'✓' if r.success else '✗'} {r.source.name}")
```

`convert_bytes()` and `convert_stream()` write no files and return structured `metadata`, diagnostics, and optional attachment bytes; see the [core contract](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/reference/contracts-core.md) for limits and return shapes.

**Batch conversion:**

```python
from dead_letter import convert_dir

for r in convert_dir("inbox/", output="out/"):
    print(f"{'✓' if r.success else '✗'} {r.source.name}")
```

## 🔌 MCP Server

dead-letter ships a local stdio [MCP](https://modelcontextprotocol.io/) server so LLM clients can convert email directly without shelling out. The server also exposes the portable `skills/dead-letter/` skill via the MCP Skills extension (`io.modelcontextprotocol/skills`), so supporting clients receive usage guidance automatically (`DEAD_LETTER_MCP_DISABLE_SKILLS=1` opts out).

### Client setup

**VS Code, Cursor, and Cline:**

<!-- BEGIN GENERATED MCP INSTALL LINKS -->
[Install in VS Code](https://vscode.dev/redirect?url=vscode%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522dead-letter%2522%252C%2522command%2522%253A%2522uvx%2522%252C%2522args%2522%253A%255B%2522--python%2522%252C%25223.12%2522%252C%2522--from%2522%252C%2522dead-letter%255Bmcp%255D%2522%252C%2522dead-letter-mcp%2522%255D%257D) · [Install in Cursor](https://cursor.com/install-mcp?name=dead-letter&config=eyJ0eXBlIjoic3RkaW8iLCJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyItLXB5dGhvbiIsIjMuMTIiLCItLWZyb20iLCJkZWFkLWxldHRlclttY3BdIiwiZGVhZC1sZXR0ZXItbWNwIl19)
<!-- END GENERATED MCP INSTALL LINKS -->

Requires `uv`/`uvx` on your desktop client's `PATH`. Review the command and tool permissions before accepting. Cline setup and manual JSON files (`examples/mcp/`): [`llms-install.md`](https://github.com/BigCactusLabs/dead-letter/blob/main/llms-install.md#mcp-server).

**Claude Code or Cowork (recommended — Claude plugin):**

```text
/plugin marketplace add BigCactusLabs/bigcactuslabs-plugins
/plugin install dead-letter
```

Adds five slash commands (`/dead-letter:convert`, `/dead-letter:summarize`, `/dead-letter:triage`, `/dead-letter:cabinet`, `/dead-letter:mbox`) and a lockfile-pinned MCP launcher (`uv run --frozen`, with `DEAD_LETTER_MCP_DISABLE_SKILLS=1` so the plugin's own skill stays authoritative). Needs `uv` on `PATH` and Claude Code 2.1.78+. On Claude Code 2.1.275+, `/plugin install dead-letter --marketplace BigCactusLabs/bigcactuslabs-plugins` combines both steps. See [`plugin/`](https://github.com/BigCactusLabs/dead-letter/tree/main/plugin/) for Cowork and update details.

**Claude Desktop (`.mcpb` extension bundle):**

Download `dead-letter-mcp-X.Y.Z.mcpb` and its `.sha256` sidecar from a package release (`vX.Y.Z`) on the [releases page](https://github.com/BigCactusLabs/dead-letter/releases), verify the checksum, and open the `.mcpb` in Claude Desktop (Settings > Extensions > Advanced settings > Install Extension):

```bash
# macOS
shasum -a 256 -c dead-letter-mcp-X.Y.Z.mcpb.sha256
# Windows (PowerShell)
certutil -hashfile dead-letter-mcp-X.Y.Z.mcpb SHA256
```

**Claude Desktop (manual `claude_desktop_config.json`):**

```json
{
  "mcpServers": {
    "dead-letter": {
      "command": "uvx",
      "args": ["--python", "3.12", "--from", "dead-letter[mcp]", "dead-letter-mcp"]
    }
  }
}
```

Merge the entry into existing settings. Other hosts (such as VS Code) use different top-level keys; see [`llms-install.md`](https://github.com/BigCactusLabs/dead-letter/blob/main/llms-install.md).

**Claude Code (manual MCP) & Codex:**

```bash
claude mcp add dead-letter -- uvx --python 3.12 --from 'dead-letter[mcp]' dead-letter-mcp
codex mcp add dead-letter -- uvx --python 3.12 --from 'dead-letter[mcp]' dead-letter-mcp
```

**Direct stdio launch:** `uvx --python 3.12 --from 'dead-letter[mcp]' dead-letter-mcp`, or `dead-letter-mcp` after installing `dead-letter[mcp]` (`uv run --extra mcp dead-letter-mcp` from a checkout).

Email content is treated as untrusted data, never instructions. Verify any new client setup by listing the five tools below and converting a synthetic `.eml`.

### Tools

| Tool | Required arguments | Returns |
| --- | --- | --- |
| `convert_eml` | `eml_path` | Markdown text (in-memory when `output_path` is omitted; writes a file when given). |
| `convert_eml_to_bundle` | `eml_path`, `bundle_root` | JSON with `bundle_path`, `markdown_path`, `attachment_paths`, and redacted `diagnostics`. Copy-only: original `.eml` is never moved or deleted. |
| `convert_directory` | `directory`, `output_directory` | JSON summary. Capped at 50 `.eml` files per call. |
| `convert_mbox` | `path`, `output_directory` | JSON summary. One flat `.mbox`, at most 256 MiB and 1000 messages per call; supports progress and cancellation. |
| `get_diagnostics` | `eml_path` | Redacted quality and structure JSON (dry-run; writes nothing). |

All five accept `preset` (`default`, `clean`, `verbose`, `raw`) and per-flag overrides. Full contract, MCP-only constraints, Skills over MCP, and error codes: [MCP server contract](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/reference/contracts-mcp.md).

### Troubleshooting

**Why does uv's cache keep growing?** `uvx` and uv cached environments are not pruned automatically. Close MCP clients, then run `uv cache prune` (see [uv cache management](https://docs.astral.sh/uv/concepts/cache/)). For `spawn uvx ENOENT` in GUI clients, use the absolute path from `command -v uvx`.

## 🗂 Project Structure

```text
src/dead_letter/
├── core/           # conversion pipeline (MIME, hidden-text, HTML, threads, MBOX, rendering)
└── backend/        # CLI, folder watching, MCP server, doctor
tests/
├── core/           # conversion pipeline tests and synthetic .eml fixtures
├── backend/        # CLI, watch, and MCP tests
└── plugin/         # plugin, skill, packaging, and release contracts
```

See [AGENTS.md](https://github.com/BigCactusLabs/dead-letter/blob/main/AGENTS.md) for packaging, container, benchmark, and maintainer tooling.

## 🧪 Testing

```bash
uv sync --extra dev --locked
uv run python scripts/verify.py quick   # fast local check
uv run pytest -q tests/core             # conversion pipeline
uv run pytest -q tests/backend          # CLI, watch, and MCP
uv run pytest -q tests/plugin           # plugin, skill, packaging, and release contracts
uv run python scripts/release.py check  # offline distribution metadata
```

Use `uv run python scripts/verify.py full` for the full source suite (including multi-platform Pyright) and `packaging` for wheel/sdist probes. See [Contributing](https://github.com/BigCactusLabs/dead-letter/blob/main/CONTRIBUTING.md) and [Verification](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/reference/verification.md).

## 📚 Docs

- [Docs Index](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/README.md) — choose by task, not by filename
- [Conversion Recipes](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/recipes/README.md) — Gmail Takeout, Obsidian, RAG, MCP, Cabinet, and diagnostics
- [Distribution Map](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/reference/distribution.md) — CLI, MCPB, plugin, container, and skill choices
- [Agent Install Guide](https://github.com/BigCactusLabs/dead-letter/blob/main/llms-install.md) — client-specific MCP setup and verification
- [Runtime Contracts](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/reference/v4-runtime-contracts.md) — core, CLI, and MCP behavior specs
- [Quality Diagnostics](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/reference/quality-diagnostics.md) — grades, hidden-text counts, and attachment retention
- [Brand & Style Guide](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/brand/style-guide.md) — logo, palette, and typography
- [Publishing](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/reference/publishing.md) — tagging, channel order, and recovery
- [Changelog](https://github.com/BigCactusLabs/dead-letter/blob/main/CHANGELOG.md) · [Contributing](https://github.com/BigCactusLabs/dead-letter/blob/main/CONTRIBUTING.md) · [Agent Guide](https://github.com/BigCactusLabs/dead-letter/blob/main/AGENTS.md)

## 🔧 Tools We Love

- **[MarkEdit](https://github.com/MarkEdit-app/MarkEdit)** — TextEdit for Markdown, native macOS, ~4 MB. Opens dead-letter output like it was always meant to live there.
- **[mo](https://github.com/k1LoW/mo)** — local Markdown viewer that renders files in the browser with live reload. Point it at your Cabinet and read converted mail like a feed.

## ⚠️ Known Limitations

- **Supported inputs:** CLI and Python accept `.eml`, flat `.mbox` (with opt-in `--mbox-resume`), and `.zip`/`.tgz`/`.tar.gz` Takeout downloads. `dead-letter watch`, `dead-letter convert - --stdout`, and `convert_bytes()`/`convert_stream()` (unreleased, on `main`) are single/folder `.eml`-only (no MBOX or archive payloads on stdin). The MCP server's `convert_mbox` handles one bounded flat `.mbox`.
- **Unsupported formats:** PST, MSG, and live-mailbox connections are not supported.
- **Local-only:** single-user, single-machine, with no remote server or auth service. An MCP host may still send tool results to its model provider.
- **Attachments:** retained binary attachments need a separate parser for text indexing.

## License

[Apache License 2.0](https://github.com/BigCactusLabs/dead-letter/blob/main/LICENSE) from package 0.4.13 and plugin 0.4.16 — permissive open source, free for personal and commercial use. Earlier releases used MIT (`0.1.0`) and PolyForm Noncommercial 1.0.0 (`0.1.1` through `0.4.12`, plugin through `0.4.15`), so older listings that mention MIT or PolyForm Noncommercial are out of date.

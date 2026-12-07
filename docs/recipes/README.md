# Email conversion recipes

Pick a workflow by what you are starting from or where the Markdown is going.
Each recipe, as written, leaves your source email in place and links to the
canonical [installation map](../reference/distribution.md) and
[runtime contract](../reference/v4-runtime-contracts.md).

## Gmail Takeout & `.mbox` archives

| Goal | Guide |
| --- | --- |
| Move a Gmail Takeout ZIP or flat `.mbox` into an Obsidian vault, with labels and attachments | [Takeout to Obsidian](takeout-to-obsidian.md) |
| Import a Takeout ZIP or `.mbox` in the local web UI (upload and resume from 0.4.11; local flat `.mbox` from 0.4.10) | [Takeout in the local web UI](takeout-web-ui.md) |
| Check all CLI, Python, compressed ZIP/TGZ, resume, worker, and MCP MBOX rules | [Gmail Takeout / MBOX reference](../reference/gmail-takeout.md) |

## `.eml` folders & archival pipelines

| Goal | Recipe |
| --- | --- |
| Put an `.eml` folder in an Obsidian vault or Markdown tree | [Folder to Markdown](folder-to-markdown.md) |
| Keep Markdown, original `.eml`, and decoded attachments together | [Durable Cabinet](durable-cabinet.md) |
| Prepare `.eml` folders with structured thread history for a RAG pipeline | [RAG preprocessing](rag-preprocessing.md) |

## AI agents & auditing

| Goal | Recipe |
| --- | --- |
| Ask a local Claude or Codex MCP client to convert `.eml` or bounded flat `.mbox` files | [Local agent MCP](local-agent-mcp.md) |
| Audit a conversion with `.dead-letter-report.json` and inspect quality signals | [Report and diagnostics](report-and-diagnostics.md) |

For Claude Code / Cowork slash commands or portable agent instructions, see the
[Claude plugin](../../plugin/README.md) and
[Agent Discovery](../reference/agent-discovery.md).

[![Released dead-letter 0.4.10 converting the synthetic inbox: raw MIME input, CLI folder conversion, Markdown with YAML front matter, a copy-only Cabinet bundle with the decoded CSV, and report plus diagnostics](demo/dead-letter-demo.gif)](demo/README.md)

*A 27-second capture of released dead-letter 0.4.10 run on the synthetic inbox.
It shows only real command output. See the [MP4](demo/dead-letter-demo.mp4) and
the [demo walkthrough and capture record](demo/README.md).*

## Samples and tested versions

- **Two-message `.eml` inbox:** the five `.eml` recipes share the
  [synthetic two-message inbox](fixtures/inbox/) (a quoted reply and a small
  CSV attachment, no private mail). Run their shell commands from the repository
  root, or substitute your own `.eml` files. Their CLI, Python, and four-tool
  `.eml` MCP examples were exercised against released `0.4.0` (the MCP recipe
  also documents `convert_mbox`, added in `0.4.5`); stdio tests do not
  establish a named GUI client's install or model behavior.
- **Five-message Takeout sample:** the CLI and web UI Takeout recipes share the
  [synthetic Takeout sample](takeout-sample/) (a ZIP downloadable without
  cloning, the vault released `0.4.10` produces from it, and the conversion
  report), checked in Obsidian 1.12.4 and verified byte for byte on released
  `0.4.11` and `0.4.12`.

See the [docs index](../README.md), [README](../../README.md),
[runtime contract](../reference/v4-runtime-contracts.md), and
[quality diagnostics](../reference/quality-diagnostics.md) for full details.

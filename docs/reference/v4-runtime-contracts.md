---
title: dead-letter v4 Runtime Contracts
doc_type: reference
status: canonical
last_updated: 2026-12-28
audience:
  - maintainers
  - contributors
scope:
  - src/dead_letter/core
  - src/dead_letter/backend
---

# dead-letter v4 Runtime Contracts

The runtime contracts are the canonical reference for core and backend behavior. Other docs (README, recipes, skills) are summaries and defer to these pages when there is any ambiguity.

| Surface | Contract |
| --- | --- |
| Python API: `convert`, `convert_bytes`, `convert_stream`, `convert_dir`, `iter_convert_dir`, `convert_to_bundle`, streaming MBOX, `ConvertOptions`, thread history, result types | [Core conversion](contracts-core.md) |
| Web UI HTTP API: settings, jobs, MBOX jobs, uploads and resume, imports, watch, error taxonomy, HTTP status mapping | [HTTP API](contracts-http-api.md) |
| `dead-letter convert`, `dead-letter diagnostics` and `dead-letter doctor` | [CLI](contracts-cli.md) |
| MCP tools, presets, MCP-only limits, success JSON, error text | [MCP server](contracts-mcp.md) |
| Diagnostics fields, states, warning codes | [Quality diagnostics](quality-diagnostics.md) |
| Web UI stores, polling and request lifecycle | [Frontend state model](frontend-state-model.md) |

Archive imports have their own reference pages: [Gmail Takeout / MBOX](gmail-takeout.md), [resumable imports](mbox-resume.md) and [MBOX workers](mbox-workers.md). `dead-letter analyze` is specified in [Experimental analysis](experimental-analysis.md).

These pages describe the source on `main`, which can be ahead of the latest release; the [CHANGELOG](../../CHANGELOG.md) marks what is unreleased. This page was one file until December 2026; section anchors kept their names and moved to the page for their surface.

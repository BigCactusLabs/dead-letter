---
title: dead-letter v4 Runtime Contracts
doc_type: reference
status: canonical
last_updated: 2026-12-07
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
| Python API: `convert`, `convert_dir`, `convert_to_bundle`, streaming MBOX, `ConvertOptions`, thread history, result types | [Core conversion](contracts-core.md) |
| Web UI HTTP API: settings, jobs, MBOX jobs, uploads and resume, imports, watch, error taxonomy, HTTP status mapping | [HTTP API](contracts-http-api.md) |
| `dead-letter convert` and `dead-letter doctor` | [CLI](contracts-cli.md) |
| MCP tools, presets, MCP-only limits, success JSON, error text | [MCP server](contracts-mcp.md) |

This page was one file until December 2026. Section anchors kept their names and moved to the page for their surface.

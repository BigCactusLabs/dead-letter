---
title: dead-letter v4 Runtime Contracts
doc_type: reference
status: canonical
last_updated: 2027-01-01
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
| Python API: `convert`, `convert_bytes`, `convert_stream`, `convert_dir`, `iter_convert_dir`, `convert_to_bundle`, streaming MBOX, `convert_maildir`, `iter_convert_maildir`, `convert_pst`, Apple Mail `.emlx`/`.mbox`, Outlook `.msg`/TNEF, S/MIME/OpenPGP/AMP, calendar events, `ConvertOptions`, thread history, result types | [Core conversion](contracts-core.md) |
| `dead-letter convert`, `dead-letter diagnostics`, `dead-letter watch` and `dead-letter doctor` | [CLI](contracts-cli.md) |
| MCP tools, presets, MCP-only limits, success JSON, error text | [MCP server](contracts-mcp.md) |
| Diagnostics fields, states, warning codes | [Quality diagnostics](quality-diagnostics.md) |

Archive imports have their own reference pages: [Gmail Takeout / MBOX](gmail-takeout.md), [resumable imports](mbox-resume.md) and [MBOX workers](mbox-workers.md).

These pages describe the source on `main`, which can be ahead of the latest release; the [CHANGELOG](../../CHANGELOG.md) marks what is unreleased. This page was one file until December 2026; section anchors kept their names and moved to the page for their surface.

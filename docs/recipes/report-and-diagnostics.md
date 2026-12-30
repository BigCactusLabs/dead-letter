# Audit a conversion with a report and quality diagnostics

**Problem.** You need a persistent record of which messages converted and a
way to inspect uncertain content before using it downstream.

From the repository root, with the [CLI installed](../reference/distribution.md):

```bash
dead-letter convert docs/recipes/fixtures/inbox/clients/order-update.eml --output audit/ --report
```

For the [synthetic order message](fixtures/inbox/clients/order-update.eml),
released 0.4.0 writes:

```text
audit/
├── cedar-works-order-4821-revised-delivery.md
└── .dead-letter-report.json
```

The hidden JSON report has `schema_version: 1`, generator version `0.4.0`,
`summary: {"total": 1, "written": 1, "skipped": 0, "errors": 0}`, and a
successful `results[]` entry for `order-update.eml`. The source remains in
place. A directory run places one report at the output root and records
source-relative paths, so `clients/` and `ops/` remain distinguishable.

This `.eml` CLI report does **not** contain the detailed `diagnostics` object
(an MBOX `--report` includes it per message). For a single message, call MCP `get_diagnostics` with
its absolute `eml_path`, or run [`dead-letter diagnostics`](../reference/contracts-cli.md#dead-letter-diagnostics)
on the file. The real MCP call on this sample reported one referenced
and one retained attachment. Review `state`, `confidence`, `warnings`, and
`attachments` counts (on `main`, warnings also include
`empty_visible_html_plain_text_fallback` when empty/hidden HTML falls back to
`text/plain` and `inline_image_embed_skipped` when inline `cid:` embedding
skips an ineligible or over-budget target; MCP `get_diagnostics` redacts
warning messages to fixed text); a successful report alone does not prove that extracted
text is complete or suitable for retrieval. `get_diagnostics` writes no
permanent files. Its quality signal does not inspect the CSV's content.

See the [CLI report contract](../reference/contracts-cli.md#cli-dead-letter),
[MCP tool contract](../reference/contracts-mcp.md#mcp-server-dead_letterbackendmcp_server),
and [field definitions](../reference/quality-diagnostics.md).

---

Back to [all conversion recipes](README.md) · Next:
[Local agent MCP](local-agent-mcp.md) or
[Takeout to Obsidian](takeout-to-obsidian.md).

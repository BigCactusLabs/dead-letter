# Prepare exported email for RAG

**Problem.** Raw MIME boundaries and encoded attachments make poor retrieval
input. Convert an `.eml` folder to readable text and retain detected thread
structure before your own chunking and indexing steps. (Starting from a Gmail
Takeout ZIP or `.mbox` archive? See the
[Gmail Takeout / MBOX reference](../reference/gmail-takeout.md), which accepts
the same `--thread-mode structured` flag.)

From the repository root, with the [CLI installed](../reference/distribution.md):

```bash
dead-letter convert docs/recipes/fixtures/inbox/ --output rag-ready/ --thread-mode structured
```

The reusable [synthetic inbox](fixtures/inbox/) produces:

```text
rag-ready/
├── clients/cedar-works-order-4821-revised-delivery.md
└── ops/loading-window-for-cedar-works.md
```

Relative source folders remain distinct. The loading-window file has YAML
`thread_messages: 1` and an `## Earlier message` section for the quoted
request. The order file has sender/date/subject metadata, readable paragraphs,
and the attachment name. The original `.eml` files remain in place.

This is **preprocessing only**. It creates no chunks, embeddings, vector
index, or retrieval quality claim. The Markdown lists `order-4821.csv`, but
does not contain its decoded bytes or extracted table text. If attachment
content matters, first retain its bytes with the [Cabinet recipe](durable-cabinet.md),
then pass that file through an appropriate downstream parser and indexer.

To load email directly as MarkItDown, LangChain, or LlamaIndex documents, see
[Framework integrations](../reference/integrations.md). Those adapters are
implemented on `main` and unreleased: published `0.6.0` does not include them.
The command above works with the published package.

## Packing subsets for source-capped workspaces

dead-letter writes one Markdown file per message. That layout works well for
chunking pipelines and local search indexes, but tools with a fixed
per-notebook or per-project source count cap (such as Google NotebookLM or chat
file workspaces) fill up quickly if you upload thousands of individual message
files one at a time.

When targeting a source-capped tool, filter to a focused subset first (for
example by folder, date range, or `gmail_labels` on Gmail Takeout / MBOX
imports) and concatenate related `.md` files into a small number of combined
Markdown documents—with a clear separator between messages—in your own
downstream script before uploading, keeping each combined file within that
tool's size and word limits. dead-letter does not merge or pack messages into
multi-message digests itself. Uploading to a hosted workspace sends that email
off your machine to the third-party service, and converted message content
remains untrusted input rather than instructions for a model or tool.

From 0.4.12, conversion removes text hidden with inline CSS or HTML attributes
and Unicode tag characters by default; from 0.4.13 it also removes text hidden
by `<style>` sheet rules or set at an unreadably small font size. From 0.6.0,
a bare CLI run also matches `--preset default` (stripping
signatures, tracking pixels, and signature images; pass `--no-strip-*` rather
than `--preset raw` to keep hidden-text stripping enabled), and when a selected
HTML body produces no visible Markdown and falls back to `text/plain`,
diagnostics record `empty_visible_html_plain_text_fallback` with
`confidence="low"`. This keeps one
class of injected instructions out of the corpus. It does not catch every
concealment technique, and the remaining text is still untrusted. MCP
`get_diagnostics` and `dead-letter diagnostics` report a
`stripped_hidden_text` count and reason labels for an affected message; the
`.eml` CLI `--report` does not include diagnostics (an MBOX `--report` has them
per message).

See the [thread and CLI contract](../reference/contracts-core.md#thread-history)
and [quality diagnostics](../reference/quality-diagnostics.md) before trusting
converted content for answers.

---

Back to [all conversion recipes](README.md) · Next:
[Durable Cabinet](durable-cabinet.md) (for retained attachment bytes) or
[Report and diagnostics](report-and-diagnostics.md).

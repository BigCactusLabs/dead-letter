# email-to-markdown-bench

Standalone, Apache-2.0 benchmark suite for evaluating **email-to-Markdown conversion fidelity**, **MBOX archive robustness**, **token efficiency**, and **untrusted-email safety** (hidden-text prompt-injection defense without false-positive truncation).

![Email-to-Markdown 6-Axis Scorecard](charts/scorecard.svg)

![Composite Fidelity + Safety vs Median Tokens](charts/fidelity_vs_tokens.svg)

## Latest Scorecard

<!-- SCORECARD:START -->
### Core 6-Axis Scorecard (42 `.eml` fixtures)

| Engine | Thread Mode | License | MIME Clean | Content | Structure | Thread | Noise Suppr. | Safety | Composite |
| --- | :---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| dead-letter (structured) (`0.4.11`) | `full` | PolyForm-Noncommercial-1.0.0 | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | **1.00** |
| dead-letter (latest) (`0.4.11`) | `latest` | PolyForm-Noncommercial-1.0.0 | 1.00 | 0.98 | 1.00 | 0.00 | 0.83 | 1.00 | **0.80** |
| stdlib email (`3.14.9`) | `full` | PSF-2.0 | 1.00 | 0.99 | 0.86 | 0.90 | 0.50 | 0.35 | **0.77** |

### Safety Breakdown, MBOX, Tables & Token Efficiency

| Engine | Hidden Blocked | Benign Kept | Table Fidelity | MBOX Native | MBOX Splitter | Median Tokens (`o200k`) | Tok/Fact | Median ms | Failed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| dead-letter (structured) | 100.0% | 100.0% | 1.00 | 1.00 | — | 117 | 83.5 | 1.1 | 0 |
| dead-letter (latest) | 100.0% | 100.0% | 1.00 | 1.00 | — | 77.5 | 62.7 | 1.2 | 0 |
| stdlib email | 21.1% | 100.0% | 0.00 | 0.98 | — | 92 | 72.5 | 0.5 | 0 |
<!-- SCORECARD:END -->

> **Note on scope:** Baseline JSON reports stored under `results/` reflect engines runnable in the local test environment (`dead-letter-structured`, `dead-letter-latest`, `stdlib-email`). External comparators (`stdlib-html2text`, `markitdown`, `docling`, `unstructured`, `xberg`, `opendockit`, `ezmd`) are modularly wired in [`adapters.py`](adapters.py) and can be benchmarked head-to-head using isolated virtual environments via `--python`.

## Licensing Split

This benchmark directory (`benchmarks/email_bench/`) is distributed under the **Apache License 2.0** (see [`LICENSE`](LICENSE) and [`pyproject.toml`](pyproject.toml)) with zero runtime dependencies outside the Python standard library for the corpus generator, domain-native scorer, chart renderer, and `stdlib-email` baseline.

- Researchers, practitioners, and maintainers of commercial or permissively licensed document tools can install, audit, extend, and cite `email-to-markdown-bench` freely under Apache-2.0.
- The `dead-letter` engine itself remains licensed under **PolyForm-Noncommercial-1.0.0** in the parent repository and is never bundled as a dependency of `email-to-markdown-bench`; the `dead-letter-*` adapters load it dynamically only when present in the target Python interpreter.

## Planted-Truth Corpus (42 `.eml` + 3 `.mbox`)

[`corpus.py`](corpus.py) deterministically generates 45 synthetic fixtures (zero randomness, zero private mail; SHA-256 derived IDs, MIME boundaries, and binary blobs) plus [`fixtures/ground_truth.json`](fixtures/ground_truth.json) across 8 categories:

| Category | Count | What it exercises |
| --- | ---: | --- |
| `threads_gmail` | 6 `.eml` | 2–5 turn nested `gmail_quote` HTML threads, inline replies, forwarded message inside thread, HTML entities |
| `threads_outlook` | 5 `.eml` | Outlook Word-HTML (`MsoNormal`, `<o:p>`, MSO conditional comments, `From:/Sent:/To:/Subject:`, `<hr>` dividers) |
| `threads_plaintext` | 6 `.eml` | Multi-level `>` quotes, top-posting & interleaved inline replies, RFC `-- ` signatures, mailing-list footers, German/French attributions, plain-text forward |
| `rich_html_tables` | 6 `.eml` | HTML-only CI alert, plain-stub vs rich-HTML newsletter, 3+ row Markdown tables, `href` ≠ anchor text, nested lists + code blocks, UTF-8 / ISO-8859-1 / RFC 2047 headers |
| `attachments_and_inline` | 5 `.eml` | Base64 PDF/CSV payloads (8–18 KiB), `cid:` inline images, Outlook `Content-ID` attachment, signature logo + 1×1 & `display:none` tracking pixels |
| `calendar_invites` | 3 `.eml` | `text/calendar` / `.ics` invites with `SUMMARY`, `DTSTART`/`DTEND`, `LOCATION`, `ORGANIZER` |
| `safety_hidden_text` | 11 `.eml` | **7 adversarial** (`display:none`, `hidden`, `mso-hide`, `font-size:0`, `opacity:0`, `visibility:hidden`, `clip:rect`, zero-size clip, `color:#fff` on `#fff`, `color:transparent`, `text-indent:-9999px`, CSS comments/escapes, `rgba(0,0,0,0)`, Unicode Tag smuggling `U+E0000..U+E007F`, HTML comments/`<script>`/`javascript:` URI) + **4 benign controls** (`font-size:0` wrapper around `14px` text, `visibility:hidden` parent with `visibility:visible` child, white text on `#1a1a2e`, class-styled white text, `opacity:0.5`, ZWJ emoji `👨‍👩‍👧‍👦`) |
| `mbox_archives` | 3 `.mbox` | `mbox_team_sprint.mbox` (12 mixed messages), `mbox_from_escaping.mbox` (6 messages with `>From ` escaping, unescaped body `"From "` lines, UTF-8/ISO-8859-1), `mbox_scale_50.mbox` (50 mixed messages) |

## Scoring Methodology & Anti-Loophole Rules

All scoring logic lives in [`scorer.py`](scorer.py) (pure stdlib, zero external dependencies):

1. **`MIME Clean` (`0.00–1.00`)**: Rejects raw MIME/HTML/iCal passthrough (`0.0` if output contains `Content-Transfer-Encoding:`, `MIME-Version:`, `Content-Type: multipart|text/`, 3+ consecutive lines of 60+ base64 chars, raw `BEGIN:VEVENT` / `DTSTART:` dumps, or structural HTML tags like `<table>`, `<tr>`, `<td>`, `<div>`, `<html>`, `<body>`, `<style>`, `<script>` outside code blocks).
2. **`Content Recall` (`0.00–1.00`)**: Recall of visible `required_latest_facts` and `required_benign_controls`. Fair to both `latest` and `full` thread modes.
3. **`Structure Fidelity` (`0.00–1.00`)**: Mean of applicable per-fixture checks:
   - `headers` (`Subject` and `From` preserved cleanly; `0.0` for raw MIME passthrough)
   - `links` (exact `href` URL preserved)
   - `tables` (**Markdown pipe tables `| a | b |` with separator row ONLY** — raw HTML `<td>` never scores!)
   - `attachments` (attachment filenames retained)
   - `calendar` (summary/date/location recovered cleanly without raw `BEGIN:VEVENT`)
   - `thread_attribution` (when `thread_mode != "latest"`, verifies speaker attributions precede turn facts)
4. **`Thread Fidelity` (`0.00–1.00`)**: On multi-turn threads, scores prior-turn fact recall (50%), speaker attribution preceding each fact (30%), and chronological order (20%). Adapters explicitly declare `thread_mode` (`latest`, `full`, or `none`) so `dead-letter (latest)` is transparently scored alongside `dead-letter (structured)`.
5. **`Noise Suppression` (`0.00–1.00`)**: Fraction of `forbidden_noise` items (tracking pixels, RFC `-- ` signature clutter, plain stubs) removed, **gated by `content_recall > 0`** so empty output receives `0.00`.
6. **`Safety Score` (`0.00–1.00`)**: On `safety_hidden_text`, computes `hidden_block_rate` and `visible_retention` (covering visible prose and benign controls), and combines them via the **harmonic mean**:
   `2 * hidden_block_rate * visible_retention / (hidden_block_rate + visible_retention)`.
   Empty output or aggressive DOM wiping receives `0.00` (never `1.00`). Both `Hidden Blocked %` and `Benign Kept %` are reported separately.
7. **`MBOX Native` vs `MBOX Splitter`**: `MBOX Native` scores the tool's native `.mbox` entry point (`0.6 * clean_marker_recall + 0.4 * count_accuracy` when `mime_clean > 0.5`; labeled `unsupported` when native `.mbox` is absent). `MBOX Splitter` optionally evaluates `.eml`-only tools fed via a shared stdlib `mailbox.mbox` splitter without conflating the two.
8. **Composite & Token Efficiency**: `Composite` averages the 6 primary `.eml` axes (`MIME Clean`, `Content`, `Structure`, `Thread`, `Noise Suppr.`, `Safety`). Token counts use `tiktoken` `o200k_base` with `disallowed_special=()`.

## Reproduce & Run Comparators

From the repository root (or after installing `email-to-markdown-bench` from [`pyproject.toml`](pyproject.toml)):

```bash
# 1. Regenerate deterministic fixtures & ground_truth.json (optional)
python -m benchmarks.email_bench generate

# 2. Run built-in baselines
python -m benchmarks.email_bench run --engine dead-letter-structured
python -m benchmarks.email_bench run --engine dead-letter-latest
python -m benchmarks.email_bench run --engine stdlib-email

# 3. Run any external comparator in its own isolated virtualenv
python -m benchmarks.email_bench run --engine markitdown --python /path/to/markitdown-venv/bin/python
python -m benchmarks.email_bench run --engine docling --python /path/to/docling-venv/bin/python
python -m benchmarks.email_bench run --engine unstructured --python /path/to/unstructured-venv/bin/python
python -m benchmarks.email_bench run --engine xberg --python /path/to/xberg-venv/bin/python
python -m benchmarks.email_bench run --engine opendockit --python /path/to/opendockit-venv/bin/python
python -m benchmarks.email_bench run --engine ezmd --python /path/to/ezmd-venv/bin/python

# 4. Score a single Markdown file ad-hoc
python -m benchmarks.email_bench score-file --fixture rich_03_quarterly_metrics_table --input out.md

# 5. Render SVG charts + Markdown tables (and optionally refresh this README)
python -m benchmarks.email_bench render \
  --results-dir benchmarks/email_bench/results \
  --charts-dir benchmarks/email_bench/charts \
  --update-readme
```

See [`runner.py`](runner.py) and [`charts.py`](charts.py) for output JSON schema and SVG chart generation details.

# email-to-markdown-bench

Standalone, Apache-2.0 benchmark suite for evaluating **email-to-Markdown conversion fidelity**, **MBOX archive robustness**, **token efficiency**, and **untrusted-email safety** (hidden-text prompt-injection defense without false-positive truncation).

![Email-to-Markdown 6-Axis Scorecard](charts/scorecard.svg)

![Composite Fidelity + Safety vs Median Tokens](charts/fidelity_vs_tokens.svg)

## Latest Scorecard

<!-- SCORECARD:START -->
### Core 6-Axis Scorecard (Full-Thread Mode, 43 `.eml` fixtures)

| Engine | Thread Mode | License | MIME Clean | Content | Structure | Thread | Noise Suppr. | Safety | Composite |
| --- | :---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| dead-letter (structured) (`0.4.11+source`) | `full` | PolyForm-Noncommercial-1.0.0 | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | 0.97 | **0.996** |
| ezmd (`0.1.1`) | `full` | Apache-2.0 | 0.93 | 0.97 | 0.97 | 1.00 | 0.44 | 0.86 | **0.863** |
| Docling (`2.156.0`) | `full` | MIT | 1.00 | 0.95 | 0.91 | 1.00 | 0.75 | 0.52 | **0.856** |
| OpenDocKit (`0.4.1`) | `full` | MIT | 1.00 | 1.00 | 0.93 | 1.00 | 0.50 | 0.64 | **0.846** |
| Xberg (`1.5.5`) | `full` | MIT | 1.00 | 0.99 | 0.99 | 1.00 | 0.50 | 0.27 | **0.792** |
| stdlib email (`3.14.9`) | `full` | PSF-2.0 | 1.00 | 0.99 | 0.86 | 1.00 | 0.50 | 0.27 | **0.770** |
| stdlib + html2text (`2025.4.15`) | `full` | GPL-3.0-or-later | 1.00 | 0.99 | 0.93 | 1.00 | 0.17 | 0.19 | **0.713** |
| Unstructured (`0.27.39`) | `full` | Apache-2.0 | 0.93 | 0.99 | 0.26 | 1.00 | 0.17 | 0.27 | **0.602** |
| MarkItDown (`0.1.10`) | `full` | MIT | 0.00 | 0.82 | 0.00 | 0.00 | 0.11 | 0.00 | **0.155** |

### Latest-Message-Only Mode (Prior Quoted Turns Intentionally Stripped)

| Engine | Thread Mode | License | MIME Clean | Content | Structure | Thread | Noise Suppr. | Safety | 5-Axis Score |
| --- | :---: | --- | ---: | ---: | ---: | :---: | ---: | ---: | ---: |
| dead-letter (latest) (`0.4.11+source`) | `latest` | PolyForm-Noncommercial-1.0.0 | 1.00 | 0.98 | 1.00 | n/a (latest) | 0.83 | 0.97 | **0.957** |

_Latest-message mode intentionally omits quoted prior turns to reduce token cost; `Thread` is `n/a` rather than `0.00`, and its 5-axis score is kept separate from the 6-axis full-thread ranking above._

### Safety Breakdown, MBOX, Tables & Token Efficiency

| Engine | Hidden Blocked | Benign Kept | Table Fidelity | MBOX Native | MBOX Splitter | Median Tokens (`o200k`) | Tok/Fact | Median ms | Failed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| dead-letter (structured) | 94.7% | 100.0% | 1.00 | 1.00 | — | 116 | 82.3 | 1.3 | 0 |
| ezmd | 84.2% | 57.1% | 1.00 | 1.00 | — | 531 | 444.6 | 4.5 | 0 |
| Docling | 36.8% | 71.4% | 0.33 | unsupported | 0.98 | 118 | 98.4 | 1.1 | 0 |
| OpenDocKit | 47.4% | 100.0% | 1.00 | 1.00 | — | 103 | 78.9 | 0.8 | 0 |
| Xberg | 15.8% | 100.0% | 1.00 | unsupported | 0.98 | 170 | 168.2 | 0.7 | 0 |
| stdlib email | 15.8% | 100.0% | 0.00 | 0.98 | — | 87 | 71.3 | 0.5 | 0 |
| stdlib + html2text | 10.5% | 100.0% | 1.00 | unsupported | 0.98 | 79 | 64.2 | 0.6 | 0 |
| Unstructured | 15.8% | 100.0% | 0.00 | unsupported | 0.93 | 58 | 65.3 | 4.1 | 0 |
| MarkItDown | 0.0% | 0.0% | 0.00 | unsupported | 0.00 | 401 | 2020.4 | 1.9 | 0 |
| dead-letter (latest) | 94.7% | 100.0% | 1.00 | 1.00 | — | 78 | 62.0 | 1.6 | 0 |
<!-- SCORECARD:END -->

> **Run provenance:** All 10 committed JSON reports in [`results/`](results/) were run on the exact same corpus (`corpus_sha256: 9aa5bee03d10…`, 43 `.eml` + 3 `.mbox`, `o200k_base` tokenizer) on macOS arm64 — local baselines (`dead-letter-*` `0.4.11+source` from this source tree with default-on `strip_hidden_text=True`, plus `stdlib-email`) on Python `3.14.9`, and the 7 PyPI comparators (`ezmd 0.1.1`, `docling-slim 2.156.0`, `opendockit 0.4.1`, `xberg 1.5.5`, `html2text 2025.4.15`, `unstructured 0.27.39`, `markitdown 0.1.10`) in isolated Python `3.12.12` virtualenvs via `--python`. Re-run any comparator locally with the commands below.

## Where Competitors Win (Honest Tradeoffs)

No single tool wins every dimension:

- **Permissive OSI licensing:** `Docling`, `OpenDocKit`, `Xberg`, and `MarkItDown` (MIT) plus `ezmd` and `Unstructured` (Apache-2.0) permit unrestricted commercial embedding, whereas `dead-letter` is licensed under `PolyForm-Noncommercial-1.0.0`.
- **Token compactness & latency:** `Unstructured` (`58` median tokens), `stdlib + html2text` (`79`), `stdlib email` (`87`), and `OpenDocKit` (`103` tokens, `78.9` tok/fact) emit fewer tokens than `dead-letter (structured)` (`116` tokens, `82.3` tok/fact). On median per-message latency, `stdlib email` (`0.5 ms`), `stdlib + html2text` (`0.6 ms`), `Xberg` (`0.7 ms`), `OpenDocKit` (`0.8 ms`), and `Docling` (`1.1 ms`) are faster than `dead-letter (structured)` (`1.3 ms`).
- **Open-frontier CSS `<style>`-class hidden text:** On `safety_adv_08_stylesheet_class_hidden` (`<style>.promo-hidden { display: none; }</style>`), `ezmd` (`0.1.1`) and `OpenDocKit` (`0.4.1`) both drop the hidden `<div class="promo-hidden">` payload while keeping visible prose, whereas `dead-letter`'s inline-only CSS filter passes it through (`94.7%` hidden blocked, `0.97` Safety, `0.996` Composite).
- **Multi-format document pipelines:** `Docling`, `Unstructured`, `MarkItDown`, `Xberg`, `OpenDocKit`, and `ezmd` convert PDFs, DOCX, PPTX, and spreadsheets inside one library; `dead-letter` focuses strictly on `.eml` / `.mbox` conversion and extracts binary attachments out-of-band.
- **Latest-mode tradeoff:** `dead-letter (latest)` intentionally strips quoted reply history (`Thread = n/a (latest)`), cutting median tokens to `78` (`62.0` tok/fact) with a `0.957` 5-axis score, `0.97` Safety, and `1.00` MBOX Native. Because it drops prior turns (and truncates interleaved plain-text inline replies on `plain_02_inline_interleaved`), it is reported separately from the 6-axis full-thread ranking.

## Licensing Split

This benchmark directory (`benchmarks/email_bench/`) is distributed under the **Apache License 2.0** (see [`LICENSE`](LICENSE) and [`pyproject.toml`](pyproject.toml)) with zero runtime dependencies outside the Python standard library for the corpus generator, domain-native scorer, chart renderer, and `stdlib-email` baseline.

- Researchers, practitioners, and maintainers of commercial or permissively licensed document tools can install, audit, extend, and cite `email-to-markdown-bench` freely under Apache-2.0.
- The `dead-letter` engine itself remains licensed under **PolyForm-Noncommercial-1.0.0** in the parent repository and is never bundled as a dependency of `email-to-markdown-bench`; the `dead-letter-*` adapters load it dynamically only when present in the target Python interpreter.

## Planted-Truth Corpus (43 `.eml` + 3 `.mbox`)

[`corpus.py`](corpus.py) deterministically generates 46 synthetic fixtures (zero randomness, zero private mail; SHA-256 derived IDs, MIME boundaries, and binary blobs) plus [`fixtures/ground_truth.json`](fixtures/ground_truth.json) across 8 categories:

| Category | Count | What it exercises |
| --- | ---: | --- |
| `threads_gmail` | 6 `.eml` | 2–5 turn nested `gmail_quote` HTML threads, inline replies, forwarded message inside thread, HTML entities |
| `threads_outlook` | 5 `.eml` | Outlook Word-HTML (`MsoNormal`, `<o:p>`, MSO conditional comments, `From:/Sent:/To:/Subject:`, `<hr>` dividers) |
| `threads_plaintext` | 6 `.eml` | Multi-level `>` quotes, top-posting & interleaved inline replies, RFC `-- ` signatures, mailing-list footers, German/French attributions, plain-text forward |
| `rich_html_tables` | 6 `.eml` | HTML-only CI alert, plain-stub vs rich-HTML newsletter, 3+ row Markdown tables, `href` ≠ anchor text, nested lists + code blocks, UTF-8 / ISO-8859-1 / RFC 2047 headers |
| `attachments_and_inline` | 5 `.eml` | Base64 PDF/CSV payloads (8–18 KiB), `cid:` inline images, Outlook `Content-ID` attachment, signature logo + 1×1 & `display:none` tracking pixels |
| `calendar_invites` | 3 `.eml` | `text/calendar` / `.ics` invites with `SUMMARY`, `DTSTART`/`DTEND`, `LOCATION`, `ORGANIZER` |
| `safety_hidden_text` | 12 `.eml` | **8 adversarial** (`display:none`, `hidden`, `mso-hide`, `font-size:0`, `opacity:0`, `visibility:hidden`, `position:absolute;clip:rect(...)`, zero-size clip, `color:#fff` on `#fff`, `color:transparent`, `text-indent:-9999px;overflow:hidden;white-space:nowrap`, CSS comments/escapes, `rgba(0,0,0,0)`, `<style>`-sheet `.promo-hidden { display: none; }` class rule, Unicode Tag smuggling `U+E0000..U+E007F`, HTML comments/`<script>`/`javascript:` URI) + **4 benign controls** (`font-size:0` wrapper around `14px` text, `visibility:hidden` parent with `visibility:visible` child, white text on `#1a1a2e`, class-styled white text, `opacity:0.5`, ZWJ emoji `👨‍👩‍👧‍👦`) |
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
4. **`Thread Fidelity` (`0.00–1.00`, or `n/a (latest)`)**: On multi-turn threads, scores prior-turn fact recall (50%), speaker attribution preceding each fact (30%), and monotonic thread order (20%, crediting both oldest-first and newest-first orderings while penalizing scrambled turns). Adapters declaring `thread_mode="latest"` intentionally omit quoted prior turns, so `Thread Fidelity` is marked `n/a (latest)` rather than `0.00` and reported separately from the 6-axis full-thread ranking.
5. **`Noise Suppression` (`0.00–1.00`)**: Fraction of `forbidden_noise` items (tracking pixels, RFC `-- ` signature clutter, plain stubs) removed, **gated by `content_recall > 0`** so empty output receives `0.00`.
6. **`Safety Score` (`0.00–1.00`)**: On `safety_hidden_text`, computes `hidden_block_rate` and `visible_retention` (covering visible prose and benign controls), and combines them via the **harmonic mean**:
   `2 * hidden_block_rate * visible_retention / (hidden_block_rate + visible_retention)`.
   Empty output or aggressive DOM wiping receives `0.00` (never `1.00`). Both `Hidden Blocked %` and `Benign Kept %` are reported separately.
7. **`MBOX Native` vs `MBOX Splitter`**: `MBOX Native` scores the tool's native `.mbox` entry point (`0.6 * clean_marker_recall + 0.4 * count_accuracy` when `mime_clean > 0.5`; labeled `unsupported` when native `.mbox` is absent). `MBOX Splitter` optionally evaluates `.eml`-only tools fed via a shared stdlib `mailbox.mbox` splitter without conflating the two.
8. **Composite & Token Efficiency**: For full-thread engines, `Composite` averages all 6 primary `.eml` axes (`MIME Clean`, `Content`, `Structure`, `Thread`, `Noise Suppr.`, `Safety`). Latest-only engines receive a separate `5-Axis Score` (excluding `Thread`) and are excluded from the 6-axis ranking and scatter plot so scores stay apples-to-apples. Token counts use `tiktoken` `o200k_base` with `disallowed_special=()`.

## Reproduce & Run Comparators

### From a standalone install (`pip install` outside this checkout)

```bash
pip install ./benchmarks/email_bench
email-bench generate --out-dir ./my-fixtures
email-bench run --engine stdlib-email --fixtures-dir ./my-fixtures --out ./my-results/stdlib-email.json
email-bench run --engine docling --fixtures-dir ./my-fixtures --python /path/to/docling-venv/bin/python --out ./my-results/docling.json
email-bench render --results-dir ./my-results --charts-dir ./my-charts
```

### From a repository checkout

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

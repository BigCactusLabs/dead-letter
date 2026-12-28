# Token-cost benchmarks

How many LLM tokens does an email cost, depending on how you hand it to the
model? This benchmark compares four representations of the same message and
reports the spread—including cases where a naive approach is *cheaper*.

> dead-letter's value is **fidelity per token**. In the stored synthetic-corpus
> results below, the median Markdown count across all 11 fixtures is about 89%
> below the median raw `.eml` count.
> Naive extraction is often smaller, but discards useful structure and metadata.
> These results are a comparison of these representations, not a claim of
> universal optimality or downstream answer quality.

## What it measures

For every email in [`fixtures/`](fixtures/), [`run.py`](run.py) counts tokens for:

| Representation | What it is | Caveat |
| --- | --- | --- |
| **Raw `.eml`** | File bytes, verbatim | Includes MIME/base64 rather than just readable message text |
| **Naive (plain)** | stdlib `email` `get_body()`, prefers `text/plain` | A good plain part can be compact; a stub can omit most useful content |
| **Naive (HTML)** | HTML body with tags crudely regex-stripped | Loses markup structure and link targets embedded only in tags |
| **dead-letter** | Real `convert()` output in `STRUCTURED` mode | Adds front matter and per-message thread headers; preserves useful links/metadata |

The attachment-retention metric checks whether **attachment filenames**
survive into each representation. It is not a measurement of decoded binary
retention, attachment text extraction, or the tokens those files would cost
in another parser/model. Bundle extraction is a separate workflow.

### Fidelity checks

Each fixture also gets named checks (`pass`, `fail` or `n/a`), with the
expectations derived by parsing the fixture's own `.eml` rather than from a
per-fixture table:

| Check | Passes when |
| --- | --- |
| `subject_retained` / `from_retained` | The source `Subject` text and `From` address appear in the output |
| `links_retained` | Every http(s) `<a href>` target in the HTML body appears in the Markdown |
| `tracking_pixel_removed` | No 1x1 http(s) `<img>` URL from the HTML body appears in the output |
| `signature_stripped` | A `-- ` (RFC 3676) block in the plain part is absent from the output |
| `attachment_filenames_retained` | Every attachment filename appears in the output |

`run.py` exits non-zero if any check is `fail`. `--json PATH` writes
provenance (`git_sha`, `git_dirty`, `timestamp_utc`, `dead_letter_version`,
`encoding`, the `ConvertOptions` used) with per-fixture token counts and check
results. Git fields are `null` when git is unavailable. Fixtures are
deterministic: `generate.py` derives Message-IDs, Content-IDs and MIME
boundaries from the fixture name, and `tests/core/test_bench_gate.py` checks
that regenerating reproduces the tracked files byte for byte.

### Why `STRUCTURED` thread mode

The shipping default is `LATEST`, which renders the newest message rather
than reconstructing the full quoted history. Comparing that default directly
to a baseline containing the whole thread would not be a same-information
comparison. The benchmark therefore uses `STRUCTURED` mode: deduplicated
thread sections with attribution where it can be parsed. Do not present these
numbers as a measurement of the default mode or every real-world thread.

## Results

Synthetic-corpus results, tokenizer `o200k_base` (tiktoken), medians per category.

- Command: `uv run python benchmarks/run.py --markdown-only`
- Run date: 2026-12-06 (`dead-letter 0.4.11` source with Phase 1 hidden-text
  and benchmark-hygiene changes, the tree released as 0.4.12; locked `tiktoken 0.14.0`, `o200k_base`).
  A rerun on 2026-12-16 at `ae18060`, after 0.4.13, produced identical tables.

<!-- BENCHMARK-TABLE:START (regenerate with: uv run python benchmarks/run.py --markdown-only) -->
| Category | N | Raw `.eml` | Naive (plain) | Naive (HTML) | dead-letter | vs raw | Attachments kept |
|---|---:|---:|---:|---:|---:|---:|:--:|
| attachment | 3 | 126,489 | 134 | 113 | 178 | 100% | 3/3 |
| gmail-html | 2 | 779 | 84 | 153 | 220 | 72% | n/a |
| html-only | 1 | 361 | 35 | 35 | 128 | 65% | n/a |
| newsletter | 1 | 1,582 | 26 | 157 | 430 | 73% | n/a |
| outlook-html | 2 | 1,949 | 317 | 257 | 300 | 85% | n/a |
| plaintext | 2 | 161 | 56 | 56 | 104 | 35% | n/a |
| **all** | **11** | **1,582** | **72** | **113** | **178** | **89%** | — |

| Fixture | subject | from | links | pixel | sig | attach |
|---|:--:|:--:|:--:|:--:|:--:|:--:|
| attachment__logo-proofs | pass | pass | n/a | pass | n/a | pass |
| attachment__sow-pdf-large | pass | pass | n/a | n/a | n/a | pass |
| attachment__sow-pdf-small | pass | pass | n/a | n/a | n/a | pass |
| gmail-html__webhook-thread-3 | pass | pass | n/a | n/a | n/a | n/a |
| gmail-html__webhook-thread-4 | pass | pass | n/a | n/a | n/a | n/a |
| html-only__ci-alert | pass | pass | pass | pass | n/a | n/a |
| newsletter__acme-weekly | pass | pass | pass | pass | n/a | n/a |
| outlook-html__sow-thread-3 | pass | pass | n/a | n/a | pass | n/a |
| outlook-html__sow-thread-5 | pass | pass | n/a | n/a | n/a | n/a |
| plaintext__parking-notice | pass | pass | n/a | n/a | pass | n/a |
| plaintext__standup-thread | pass | pass | n/a | n/a | n/a | n/a |

_Fidelity checks: 32 pass, 0 fail (`n/a` = not applicable to that fixture)._
<!-- BENCHMARK-TABLE:END -->

“Attachments kept” means filenames retained. “100%” is rounded, not zero
tokens or complete elimination of the message. When regenerating, record
source commit, dependency lock, tokenizer, and command. Different
corpora, package versions, and tokenizers can change both counts and ratios.

## How to read this

**The large measured saving is against raw MIME.** The attachment category
contains base64-heavy messages: its median is 126,489 raw tokens versus 178
Markdown tokens. The decoded attachment content is outside that Markdown
count; this is not equivalent to compressing the same binary information
into 178 tokens.

**dead-letter is not the cheapest possible representation.** The naive plain
and HTML baselines can be smaller, partly because they discard information.
For example, the newsletter's plain part is a “view in browser” stub: its low
count does not mean the newsletter body was preserved. Plain-text messages
show the other side: front matter and structure add meaningful overhead.

**The token premium buys useful structure:**

| Information | Raw `.eml` | Naive extraction | dead-letter's measured representation |
| --- | --- | --- | --- |
| Readable body | Encoded/mixed with MIME | Body text, subject to selected part | Markdown body |
| Thread order/attribution | Raw quote markup/headers | May flatten or duplicate | Structured sections where parsed |
| Link targets | Present in source HTML | Tag stripping can lose targets | Markdown links |
| Attachment presence | MIME parts and encoded payload | Not represented by these body-only baselines | Filenames in metadata |
| Subject/sender/date | Headers requiring parsing | Not added by these baselines | YAML front matter |

That supports **fidelity per token** as the product tradeoff, not a theorem
that no other representation can do better. The raw source, rendered text,
metadata, and retained binaries are different artifacts with different uses.

## Corpus honesty

The 11-message corpus is synthetic, generated by
[`fixtures/generate.py`](fixtures/generate.py). It deliberately exercises
HTML, quoted threads, attachments, newsletters, and plain text. It is not a
random sample of users' inboxes, and category weighting influences the
aggregate. Do not infer a universal traffic distribution from it.

Synthetic fixtures expose MIME/base64 overhead without publishing private
email. Real-world parsing robustness and retention belong to the regression
suite and additional explicitly evaluated corpora; token counts alone do not
establish either. No email-content telemetry is needed to reproduce this test.

## Reproduce

From a source checkout, use the project's committed dependency context:

```bash
uv sync --extra benchmark --locked
uv run python benchmarks/fixtures/generate.py         # optional regeneration
uv run python benchmarks/fixtures/generate.py --check # verify tracked bytes
uv run python benchmarks/run.py                       # full report
uv run python benchmarks/run.py --encoding cl100k_base # compare a tokenizer
uv run python benchmarks/run.py --markdown-only       # generated tables
uv run python benchmarks/run.py --json bench.json     # add provenance + metrics
```

Review regenerated fixtures/output before committing. Keep the table markers
so the report remains reproducible, and preserve the rows where a simpler
representation is cheaper.

## Runtime and memory benchmark

[`perf.py`](perf.py) is a separate, manual harness for before/after numbers
in performance PRs. It times the public conversion API and records memory. It
uses only the standard library and the project's own dependencies. Timing
measurements are manual and never run in CI or `scripts/verify.py`; only a
smoke test, `tests/backend/test_perf_benchmark.py`, runs the harness at its
smallest settings in CI to check the JSON schema and rendered tables, never
timing thresholds.

```bash
uv run python benchmarks/perf.py --list                     # scenario names
uv run python benchmarks/perf.py --quick                    # about 2 minutes
uv run python benchmarks/perf.py                            # full run, 20 processes per scenario
uv run python benchmarks/perf.py --scenario convert --scenario 'adversarial/*'
uv run python benchmarks/perf.py --json before.json         # choose the JSON path
uv run python benchmarks/perf.py --compare before.json after.json
```

The Markdown table goes to stdout and the JSON path to stderr. Without
`--json`, results go to a new file under the system temp directory, not into
the checkout.

**Scenarios.** All inputs are synthetic and built at run time with a fixed
seed in a temporary directory; nothing is fetched.

| Group | What runs |
| --- | --- |
| `convert/` | `convert()` on the plain, HTML-only, Gmail thread and newsletter fixtures |
| `attachment/` | One 5 MB and one 25 MB random binary attachment (base64): `convert()`, which does not request decoded payloads, versus `convert_to_bundle(source_handling="copy")`, which decodes and writes them |
| `adversarial/` | 4,000 nested `<div>`s; 2,500 adjacent signature spans with signature stripping on; 10,000 lines containing the indentation sentinel; long space, newline and tab runs |
| `mbox/` | `convert_mbox()` over 100 messages cycled from four fixtures: without resume, a first `resume=True` run, and a `resume=True` rerun over a completed journal |

**Method.** This follows pyperf's defaults without depending on pyperf. For
each scenario, one calibration child picks how many operations make up a
value (at least 0.1 s, or 0.05 s with `--quick`). Then 20 fresh child
processes (5 with `--quick`), started with `python -I`, each discard one
warm-up value and record three timed values with `time.perf_counter_ns`. GC
stays enabled, as in real use, and the JSON records that. Each operation
writes into a fresh empty directory; directory setup, a resume run's priming
conversion and cleanup are outside the timed region. The table reports median,
p10–p90, and min over all values, plus messages per second at the median.

Memory comes from separate children so tracing never slows the timed runs:

- **tracemalloc peak** wraps one call after an untraced warm-up. It covers
  Python-level allocations only, not memory allocated inside Rust or C
  extensions.
- **RSS peak** is `ru_maxrss` of a fresh child that imported dead-letter,
  ran setup, and made one call. It is the whole process's high-water mark,
  including the interpreter and imports (`rss_before_call_bytes` in the JSON
  shows that baseline). It is normalised to bytes (macOS reports bytes, Linux
  KiB) and is `null` where `resource` is unavailable, such as Windows.

The JSON keeps every raw value, per-scenario statistics, and metadata: Python
version, platform, CPU, git SHA and whether tracked files were modified,
package and dependency versions, loop counts and GC state.

**Comparing.** Run both variants on the same machine in one session, with
the same settings. `--compare A.json B.json` prints B/A ratios for the median
time and the tracemalloc peak, and marks a difference `no` when the medians
differ by less than the wider of the two p10–p90 spreads. That spread only
captures noise within each run. Drift between runs, such as other work on the
machine, is not in it: two quick runs of the same commit on a loaded laptop
differed by up to 28% and were marked `yes`. Repeat or alternate the A and B
runs before treating a `yes` as a real change.

**What the numbers mean.** They are wall-clock costs of these synthetic
inputs on one machine, with a warm file cache and no control of CPU frequency,
thermal state or background load. They support relative before/after
statements on the same host. They are not throughput targets, not a
prediction for real archives, and not comparable across machines. A
`--quick` run is for a first look; use the full run for numbers you report.
The MBOX resume rerun reports wall-clock time and the output tree size before
and after a rerun. The sizes come from one extra rerun that is neither timed
nor traced, so the timed and traced region is the `convert_mbox()` call only.
The public API does not expose bytes written to temporary storage, so
the harness does not report them.

## Stage-level profiler

[`profile_stages.py`](profile_stages.py) is an opt-in manual profiler (not part
of CI timing or `scripts/verify.py`) that breaks down exclusive/inclusive wall
time, CPU time, call counts, peak RSS, optional `tracemalloc` peak, and disk
totals across pipeline stages (MBOX framing/staging, MIME parsing, hidden-text
and image filtering, HTML sanitization, HTML-to-Markdown, zoning, rendering,
output writes, fresh-worker isolation, and SQLite resume journal) without
modifying runtime code in `src/dead_letter/`.

```bash
uv run python benchmarks/profile_stages.py --single-message --markdown
uv run python benchmarks/profile_stages.py --profile message-dense --messages 1000 --markdown
uv run python benchmarks/profile_stages.py --profile attachment-heavy --messages 200 --bundles --markdown
uv run python benchmarks/profile_stages.py --profile message-dense --messages 500 --resume rerun --markdown
uv run python benchmarks/profile_stages.py --archive /local/path/export.mbox --mode worker --bundles --markdown
```

Synthetic corpus generation and timed trials run in separate fresh child
processes so `importer_peak_rss_bytes` excludes corpus generation. `--archive`
is an explicit read-only opt-in for local archives; its JSON and Markdown
outputs record only aggregate metrics and withhold mail text, headers, names,
and file paths.

## Offline profile evaluation

The separate [analysis evaluation corpus](analysis_eval/README.md) contains
synthetic, unreviewed model pre-labels for the two experimental triage profiles.
The offline corpus and harness are implemented and tested, and run locally
without credentials. Every label is a `model_prelabel` with
`human_review_status: unreviewed`, so these are not gold labels. A September
2026 live probe against those pre-labels is recorded in issues
[#196](https://github.com/BigCactusLabs/dead-letter/issues/196) and
[#197](https://github.com/BigCactusLabs/dead-letter/issues/197); its result
trees are not bundled, and it does not establish human agreement or reviewed
quality.

## Standalone email-to-Markdown & safety benchmark

[`email_bench/`](email_bench/README.md) is a standalone, **Apache-2.0**
benchmark suite (zero runtime dependencies outside the Python standard library)
comparing `dead-letter` (library defaults, its MCP preset, and latest-message
mode) with `ezmd`, `Docling`, `OpenDocKit`, `Xberg`,
`Unstructured`, `MarkItDown`, `stdlib email`, and `stdlib + html2text` across
56 synthetic planted-truth `.eml` fixtures and 3 `.mbox` archives. It measures MIME
cleanliness, content recall, Markdown table/link/attachment/calendar structure,
thread fidelity, noise suppression, hidden-text prompt-injection safety (paired
with benign-control retention), native vs splitter MBOX handling, and token
efficiency. Every composite carries a 95% bootstrap interval, each engine's raw
output is committed so any score can be recomputed, and the scorecard lists the
fixtures on which `dead-letter` loses credit. The suite is written by
`dead-letter`'s authors; its README says what limits that bias and what does not.
Two separately reported tracks sit beside the scorecard: an
[external corpus](email_bench/external/README.md) of 34 fixtures written by
other projects, and an optional [downstream QA track](email_bench/qa/README.md)
in which a language model answers fixed questions from each engine's output.

## Opt-in AI assistant discovery probe

[`discovery_probe/`](discovery_probe/README.md) implements the opt-in
measurement plan in
[`docs/project/2026-11-10-agent-recommendation.md`](../docs/project/2026-11-10-agent-recommendation.md)
for tracking organic tool mentions across 20 deterministic prompts (OpenAI,
Anthropic, and Perplexity Agent API with search-on/search-off controls). It
defaults to offline `--dry-run` with zero network calls and reports Wilson 95%
confidence intervals with organic discovery rates separated from branded
controls.

# Discovery probe

A manual, opt-in harness that measures whether AI assistants name
dead-letter when someone asks for a tool it fits, and whether the facts they
state about it are current. It implements the measurement plan in
[Getting AI assistants to recommend dead-letter](../../docs/project/2026-11-10-agent-recommendation.md#measurement-plan).

Nothing here runs in CI. Without `--live` it makes no network calls.

## Usage

From the repository root:

```bash
# Plan only (default): prompt matrix, arms, request count, cost envelope.
.venv/bin/python -m benchmarks.discovery_probe --dry-run

# Live run: needs OPENAI_API_KEY and ANTHROPIC_API_KEY in the environment.
.venv/bin/python -m benchmarks.discovery_probe --live \
  --engines openai,anthropic --runs 5 --include-no-search-control \
  --out "$TMPDIR/probe-2026-12.json"

# Markdown summary of an existing run.
.venv/bin/python -m benchmarks.discovery_probe --render "$TMPDIR/probe-2026-12.json"

# Before/after comparison, for example around a metadata release.
.venv/bin/python -m benchmarks.discovery_probe --compare before.json after.json
```

A live run exits with status 2 before any request if a required key is
missing. Without `--out` it writes to a new file in the system temp
directory, never into the repository. Keep run artifacts outside the
repository: they contain verbatim model output.

Other options: `--groups` (subset of prompt groups), `--effort`
(default `medium`), `--max-output-tokens`, and `--openai-model`,
`--anthropic-model`, `--perplexity-model` to pin models. The default model
pins are in `providers.py`; check they are current before a live run, and
keep them fixed across runs you intend to compare.

## Method

- **Prompts:** 20 prompts in five groups of four (`prompts.py`): `.eml` to
  Markdown, Google Takeout and Obsidian, LLM and RAG preparation, MCP
  servers, and branded controls that name dead-letter and check its facts.
- **System prompt:** one fixed, neutral prompt that permits web search and
  never names a tool. Its text and SHA-256 are recorded in every report, and
  `--compare` warns when they differ. Model and effort are recorded too,
  since both change whether Claude searches.
- **Engines:** `openai` (Responses API with the `web_search` tool),
  `anthropic` (Messages API with the `web_search_20250305` server tool), and
  `perplexity` (Agent API). `--include-no-search-control` adds a search-off
  arm per engine.
- **Sampling:** five runs per prompt, pooled per arm (100 runs). Report
  rates with Wilson 95% intervals: with zero hits in 100 runs the upper bound
  is 3.7%, so single prompts are too noisy to read.
- **Scores** (`scorer.py`, deterministic regex, no model judge): whether the
  answer named dead-letter (rejecting message-queue "dead-letter queue"
  mentions), cited URLs and domains, owned versus third-party citations,
  whether it stated MBOX support correctly or repeated the stale "`.eml`
  only" claim, whether it gave the Apache-2.0 license, a stale PolyForm
  Noncommercial or MIT license, or a conflict, whether its install commands are
  valid, and which competing tools it named. Rank is not scored.
- **Untrusted output:** model text is treated as data. It is only matched
  with regular expressions, and Markdown reports contain aggregates only.
- **Credentials:** keys are read from the environment only in live mode,
  added to request headers at call time, and never logged or written to a
  report. Error messages carry only the HTTP status and endpoint.

## Cadence and cost

Run monthly, plus once two to four weeks after a change ships. Two engines
with search plus the search-off control is 400 requests; the dry run prints
an estimate from rough per-request prices in `cli.py`. Expect roughly
$5–20 a month; check current pricing before relying on the estimate.

## Why Gemini and Sonar are excluded

The [Gemini API terms](https://aistudio.google.com/docs/terms) forbid
analysing Google Search grounded results or collecting their links by
automated means, which is what this probe does. The harness refuses the
`gemini` engine until that is resolved. Perplexity ended Sonar Chat
Completions on 2026-09-27, so the `perplexity` engine uses the Agent API
([migration guide](https://docs.perplexity.ai/docs/agent-api/migrate-from-sonar/overview.md)).

## Tests

`tests/backend/test_discovery_probe.py` covers the prompt matrix, mocked
provider round-trips, scorer edge cases, Wilson intervals and the CLI with no
network access:

```bash
.venv/bin/pytest -q tests/backend/test_discovery_probe.py
```

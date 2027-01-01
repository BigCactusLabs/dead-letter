# Repository map

Directory and module index for contributors and coding agents. For operational
invariants and verification commands, see [AGENTS.md](../../AGENTS.md).

## Source packages

- `src/dead_letter/core/` — MIME parse (`mime.py`, `_mime_source.py`, `_mime_epilogue.py`, `_mime_stub.py`, `_mime_security.py`, `_asn1_cms.py`, `_flowed.py`) → sanitize & HTML conversion (`html_to_markdown_adapter.py`, prototype `_lexbor_markdown.py`) → thread/zone (`text_conversation.py`) → bounded attachment extraction (`attachment_extract.py`) → Markdown render (`render.py`, `_yaml.py`); `mbox*.py` and `stream_report.py` stream `.mbox` imports through the same pipeline; `_msg.py` reads Outlook `.msg` files on top of `_cfb.py` (compound file reader and shared limits), `_mapi.py` (MAPI message to parsed email) and `_rtf.py` (compressed RTF and encapsulated HTML), `_tnef.py` reads Outlook TNEF (`winmail.dat`) parts of MIME messages on top of the same layers, and `pst.py` (header check, message bridge, `convert_pst()`) with `pst_isolation.py` (worker runs, receipts, publication) converts Outlook `.pst` archives through the same MAPI layer; `hidden_text.py` (backed by `_hidden_css_*.py` and `_unicode_hidden.py`) strips hidden HTML, ANSI/control sequences, and invisible Unicode carriers before sanitization (default on).
- `src/dead_letter/_mbox_worker.py`, `_pst_worker.py` — scripts of the worker processes. `_pst_worker.py` is the only module that imports the native `dead_letter_pst`.
- `packages/dead-letter-pst/` — optional native companion (Rust, PyO3, maturin) around `outlook-pst`, with its own `Cargo.lock`. It is not a dependency, extra or uv workspace member of the root package, and is not published.
- `src/dead_letter/backend/` — CLI (`mbox_cli.py` for MBOX, `pst_cli.py` for Outlook `.pst`), directory watching (`watch.py`, `watch_cli.py`), MCP (`mcp_cli.py` launcher, `mcp_server.py`), doctor.
- `src/dead_letter/integrations/` — MarkItDown, LangChain, and LlamaIndex adapters over the core API, plus the `markitdown.plugin` entry point; implemented on `main` (unreleased; not in published `0.6.0`). The frameworks are never core dependencies. Contract: [Framework integrations](integrations.md).

## Distribution, packaging, and discovery

- `plugin/` — Claude manifest, commands, context skill, exact MCP launcher pin, and its locked runtime (`pyproject.toml`, `uv.lock`).
- `skills/dead-letter/` — portable Agent Skill. Keep Claude slash commands and Cowork-specific paths in `plugin/skills/`, not here; this root distribution directory is not a development auto-load directory.
- `.well-known/ard.json` — repository-hosted discovery catalog, not evidence of domain-anchored hosting or third-party acceptance.
- `server.json` — MCP Registry source template; release-time bundle hash and verified OCI digest are not committed here.
- `mcpb/` — bundle manifest, project metadata, Python selector, launcher.
- `Dockerfile`, `docker/` — non-root stdio image, build constraints, catalog template.

## Benchmarks and tests

- `benchmarks/` — token-cost benchmark (`run.py`), manual runtime/memory benchmark (`perf.py`), and manual stage-level conversion/MBOX profiler (`profile_stages.py`).
- `benchmarks/email_bench/` — standalone Apache-2.0 head-to-head suite. Its reports, raw engine outputs, and charts are committed: after changing its scorer or charts, run `python -m benchmarks.email_bench rescore` and `render --update-readme`, and keep `rescore --check` passing.
- `benchmarks/discovery_probe/` — opt-in AI discovery probe (offline `--dry-run` by default).
- `tests/{core,backend,plugin}/` — suites split by module; synthetic `.eml` fixtures under `tests/core/fixtures/`.
- `tests/plugin/test_doc_facts.py` — pins the MCP tool names, per-call caps, presets, and flag names that READMEs, skills, and commands restate to `mcp_server.py`; add a document to its lists when it starts restating them.
- `tests/pst_archives.py`, `tests/pst_writer.py` — a stand-in for the native PST reader, and a writer of small real `.pst` files. Tests of the native package are skipped when it is not installed.
- `tests/timing.py` — `reference_seconds()` for tests with a time limit; plain wall-clock limits calibrated on a fast host fail on slow CI runners.

## Scripts (`scripts/`)

- **Verification & CI:**
  - `scripts/verify.py` — shared `quick`/`full`/`packaging`/`workflows` checks with JSON outcomes.
  - `scripts/check_doc_anchors.py` — offline GitHub-style `#heading` anchor check for maintained Markdown (including `blob/main` URLs stripped by lychee); runs in `docs-link-check.yml` and `tests/plugin/test_doc_anchors.py`.
  - `scripts/check_install_redirect.py` — verifies installer redirect behavior.
  - `scripts/ci_provenance.py` — CI checkout/source provenance helper.
  - `scripts/smoke_pst_package.py` — locked Rust tests, pinned `maturin` wheel build, and isolated wheel smoke for `packages/dead-letter-pst` (wired into the `pst` CI job).
- **Release & packaging:**
  - `scripts/release.py` (with `release_cut.py`, `release_evidence.py`, `release_status.py`, `homebrew_prepare.py`, `homebrew_verify.py`) — offline metadata checks, dry-run version + changelog patches, changelog release-note rendering, PyPI/channel status reconciliation (`status --from-run --markdown`), immutable release asset upload, native Homebrew install verification (`homebrew-verify`), and verified package/plugin release cuts (`cut` / `cut-plugin`, dry-run unless `--publish` is explicitly passed).
  - `scripts/{package_artifacts,smoke_package,package_probe}.py` — built metadata, checksum evidence, and isolated noneditable wheel/sdist probes.
  - `scripts/{build_mcpb,smoke_mcpb}.py` — bundle construction and real stdio checks.
  - `scripts/{container_metadata,smoke_container}.py` — image metadata, catalog generation, mounted-path and tool checks.
  - `scripts/{smoke_client_install,smoke_cline_registration,smoke_plugin_launcher}.py` — client install, Cline registration, and plugin launcher smokes.
- **Generators, audits, and manual captures:**
  - `scripts/generate_client_installs.py` — regenerates client install configs/docs.
  - `scripts/generate_unicode_tables.py` — regenerates hidden-Unicode lookup tables.
  - `scripts/audit_mcp_discovery.py` — audits MCP discovery metadata.
  - `scripts/benchmark_mbox_{import,stream,workers}.py`, `scripts/measure_mbox_amplification.py` — MBOX performance and amplification measurement scripts.
  - `scripts/render_demo.py` — regenerates `docs/recipes/demo/` from the released PyPI package; manual only, never run in CI or tests.
  - `scripts/render_takeout_sample.py` — regenerates the synthetic Takeout ZIP and expected Obsidian vault in `docs/recipes/takeout-sample/` from the released PyPI package; manual only, never run in CI or tests.
  - `scripts/verify_published_quickstarts.py` — manual clean-directory verifier for published clone-free demo/Takeout quickstarts.

## Documentation (`docs/`)

- `docs/reference/` — durable public contracts and runbooks.
- `docs/project/` — open plans, decisions, and current records; completed ones live only in release tags (local copies in gitignored `docs/archive/`).
- `docs/brand/` — visual identity and brand assets.

# dead-letter docs

Start with the task. There is one installation map and one publishing runbook;
runtime contracts and historical design notes serve different purposes.

## Use dead-letter

| Task | Read |
| --- | --- |
| Understand the product and convert a first email | [README](../README.md) |
| Follow tested Markdown, RAG, MCP, Cabinet, and audit workflows | [Conversion recipes](recipes/README.md) |
| Load email into MarkItDown, LangChain, or LlamaIndex (on `main`, unreleased; not in published `0.6.0`) | [Framework integrations](reference/integrations.md) |
| Convert Outlook `.msg`, Maildir, Apple Mail `.emlx`/`.mbox`, TNEF, S/MIME, or calendar mail (on `main`, unreleased; not in published `0.6.0`) | [Core conversion contract](reference/contracts-core.md) |
| Convert an Outlook `.pst` archive with the optional native companion (on `main`, unreleased; not in published `0.6.0`) | [Outlook `.pst` archives](reference/contracts-core.md#outlook-pst-archives) / [`dead-letter-pst`](../packages/dead-letter-pst/README.md) |
| Convert a Gmail Takeout `.mbox` export locally | [Gmail Takeout / MBOX](reference/gmail-takeout.md) |
| Move a Takeout export into an Obsidian vault, starting from a synthetic sample | [Takeout to Obsidian](recipes/takeout-to-obsidian.md) |
| Convert `.eml` files automatically as they arrive in a folder | [`dead-letter watch`](reference/contracts-cli.md#dead-letter-watch) |
| Contain MBOX parser hangs or crashes with per-message deadlines | [MBOX Workers](reference/mbox-workers.md) |
| Resume an interrupted MBOX import | [Resumable MBOX imports](reference/mbox-resume.md) |
| Measure or audit a full MBOX import | [MBOX Validation](reference/mbox-validation.md) |
| Choose CLI, MCPB, plugin, container, or skill | [Installation and distribution map](reference/distribution.md) |
| Configure an agent or MCP client (Claude Desktop, VS Code, Cursor, Cline) safely | [Agent install guide](../llms-install.md) |
| Install or update the Claude plugin | [Plugin README](../plugin/README.md) |
| Install a portable skill or understand discovery | [Agent Discovery](reference/agent-discovery.md) |
| Run isolated MCP with selected mounts | [Containers](reference/containers.md) |
| Review data residency, threat model, supply chain, and licenses | [Enterprise security](reference/enterprise-security.md) |
| Interpret conversion quality and retained attachments | [Quality Diagnostics](reference/quality-diagnostics.md) |
| Reproduce token/fidelity, runtime/memory, or stage-level benchmarks | [Benchmarks](../benchmarks/README.md) |
| Compare converters on the standalone email-to-Markdown and hidden-text safety suite | [email_bench](../benchmarks/email_bench/README.md) |

## Develop and maintain

| Task | Read |
| --- | --- |
| Set up development and run the required checks | [Contributing](../CONTRIBUTING.md) |
| Orient a coding agent | [AGENTS.md](../AGENTS.md) |
| Locate source modules, scripts, packaging, and test suites | [Repo map](reference/repo-map.md) |
| Run quick, full, or packaging checks and read their JSON outcomes | [Verification](reference/verification.md) |
| Change core, CLI, or MCP behavior | [Runtime Contracts](reference/v4-runtime-contracts.md) |
| Prepare, tag, publish, verify, or recover a release, and prepare a tap PR | [Publishing](reference/publishing.md) |
| Track the draft-first immutable-release redesign | [Immutable sequencing plan](project/immutable-release-sequencing.md) |
| Check catalog listings and pending marketplace submissions | [MCP Distribution Ledger](reference/mcp-distribution.md) |
| Validate Claude-specific behavior manually | [Plugin testing](../plugin/TESTING.md) |
| Triage a CI checkout/source provenance mismatch | [CI Provenance](reference/ci-provenance.md) |
| Work on the visual identity | [Brand & Style Guide](brand/style-guide.md) |
| Review shipped changes or report a vulnerability | [Changelog](../CHANGELOG.md) / [Security](../SECURITY.md) |

“v4” in the runtime contracts file name refers to the interface generation,
not the PyPI package version. Do not infer a package release from a document
filename. Machine-readable versions live in package/distribution metadata;
`python scripts/release.py check` verifies their relationships.

## Project decisions and history

Open plans and current records in `docs/project/`:

- [December 22 AEO and distribution sweep](project/2026-12-22-aeo-sweep.md): the latest read-only status check of the MCP and agent-discovery channels and third-party listings.
- [November 30 distribution refresh](project/2026-11-30-distribution-refresh.md): the prior read-only status check of the MCP and agent-discovery channels.
- [November 10 assistant-recommendation record](project/2026-11-10-agent-recommendation.md): whether ChatGPT and Claude name dead-letter for its tasks, and the ranked remaining discovery work.
- [Immutable sequencing plan](project/immutable-release-sequencing.md): the draft-first release redesign.

Completed plans, earlier distribution refreshes, research spikes, and audit
records are no longer kept on `main`. The October 27 development handoff,
the November 5 discovery plan and the issue #110 analysis checkpoint are in
[`docs/project/` at tag v0.4.13](https://github.com/BigCactusLabs/dead-letter/tree/v0.4.13/docs/project).
Older records are in
[`docs/project/` at tag v0.4.12](https://github.com/BigCactusLabs/dead-letter/tree/v0.4.12/docs/project),
and the completed html-to-markdown v3 migration is at
[its v0.4.12 path](https://github.com/BigCactusLabs/dead-letter/blob/v0.4.12/docs/reference/html-to-markdown-v3-migration.md).
The reference for the removed experimental analysis and the issue #166
evaluation design are in
[`docs/` at tag v0.5.0](https://github.com/BigCactusLabs/dead-letter/tree/v0.5.0/docs).

## Keep the map useful

Give each topic a canonical home. Link to install commands and release policy
rather than copying version pins into every guide. Put durable contracts in
`docs/reference/`, plans and audit records in `docs/project/`, and brand work
in `docs/brand/`. Preserve existing URLs and heading anchors when practical.
Label completed or superseded plans explicitly; never present pending PRs as
released features.

Update the relevant docs in the same PR as a contract/workflow change. The
link-check workflow inventories tracked root guides, docs, plugin/skill
instructions, container/bundle docs, and the benchmark guide; test fixtures
are not public documentation. `release-check` catches version drift without
installing application dependencies. A green link check is not proof that a
client install, catalog listing, or runtime claim has been tested.

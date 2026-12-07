# dead-letter docs

Start with the task. There is one installation map and one publishing runbook;
runtime contracts and historical design notes serve different purposes.

## Use dead-letter

| Task | Read |
| --- | --- |
| Understand the product and convert a first email | [README](../README.md) |
| Follow tested Markdown, RAG, MCP, Cabinet, and audit workflows | [Conversion recipes](recipes/README.md) |
| Convert a Gmail Takeout `.mbox` export locally | [Gmail Takeout / MBOX](reference/gmail-takeout.md) |
| Move a Takeout export into an Obsidian vault, starting from a synthetic sample | [Takeout to Obsidian](recipes/takeout-to-obsidian.md) |
| Import a Gmail Takeout ZIP in the local web UI (0.4.11+) | [Takeout in the local web UI](recipes/takeout-web-ui.md) |
| Contain MBOX parser hangs or crashes with per-message deadlines | [MBOX Workers](reference/mbox-workers.md) |
| Resume an interrupted MBOX import (from 0.4.6) | [Resumable MBOX imports](reference/mbox-resume.md) |
| Measure or audit a full MBOX import | [MBOX Validation](reference/mbox-validation.md) |
| Install the MCP server in VS Code, Cursor, or Cline | [Client Installation](reference/client-installation.md) |
| Choose CLI, UI, MCPB, plugin, container, or skill | [Installation and distribution map](reference/distribution.md) |
| Configure an agent/MCP client safely | [Agent install guide](../llms-install.md) |
| Install or update the Claude plugin | [Plugin README](../plugin/README.md) |
| Install a portable skill or understand discovery | [Agent Discovery](reference/agent-discovery.md) |
| Run isolated MCP with selected mounts | [Containers](reference/containers.md) |
| Interpret conversion quality and retained attachments | [Quality Diagnostics](reference/quality-diagnostics.md) |
| Reproduce token/fidelity or runtime/memory benchmarks | [Benchmarks](../benchmarks/README.md) |
| Compare converters on the standalone email-to-Markdown and hidden-text safety suite | [email_bench](../benchmarks/email_bench/README.md) |
| Preview the experimental BYOK semantic analysis from a checkout | [Experimental analysis](reference/experimental-analysis.md) |

## Develop and maintain

| Task | Read |
| --- | --- |
| Set up development and run the required checks | [Contributing](../CONTRIBUTING.md) |
| Pick up an open issue with current code pointers and a first implementation slice | [October 27 development handoff](project/2026-10-27-development-groundwork.md) |
| Orient a coding agent | [AGENTS.md](../AGENTS.md) |
| Run quick, full, or packaging checks and read their JSON outcomes | [Verification](reference/verification.md) |
| Change core, CLI, API, or MCP behavior | [Runtime Contracts](reference/v4-runtime-contracts.md) |
| Change UI stores, job handling, or onboarding | [Frontend State Model](reference/frontend-state-model.md) |
| Prepare, tag, publish, or recover a release | [Publishing](reference/publishing.md) |
| Reconcile shipped channels or prepare a reviewed tap PR | [Release operations](reference/release-operations.md) |
| Track the draft-first immutable-release redesign | [Immutable sequencing plan](project/immutable-release-sequencing.md) |
| Check catalog listings and pending marketplace submissions | [MCP Distribution Ledger](reference/mcp-distribution.md) |
| Validate Claude-specific behavior manually | [Plugin testing](../plugin/TESTING.md) |
| Triage a CI checkout/source provenance mismatch | [CI Provenance](reference/ci-provenance.md) |
| Work on the visual identity | [Brand & Style Guide](brand/style-guide.md) |
| Review shipped changes or report a vulnerability | [Changelog](../CHANGELOG.md) / [Security](../SECURITY.md) |

“v4” in the runtime/state document names refers to the interface generation,
not the PyPI package version. Do not infer a package release from a document
filename. Machine-readable versions live in package/distribution metadata;
`python scripts/release.py check` verifies their relationships.

## Project decisions and history

Open plans and current records in `docs/project/`:

- [Reach & Distribution](project/reach.md): product and discovery strategy, with outstanding evidence requirements.
- [November 5 discovery plan](project/2026-11-05-discovery-without-social-posting.md): distribution experiments without regular social posting, their priorities, and completion evidence.
- [November 30 distribution refresh](project/2026-11-30-distribution-refresh.md): the latest read-only status check of the MCP and agent-discovery channels.
- [November 10 assistant-recommendation record](project/2026-11-10-agent-recommendation.md): whether ChatGPT and Claude name dead-letter for its tasks, and the ranked remaining discovery work.
- [Analysis foundation checkpoint](project/2026-09-18-issue-110-analysis-foundation.md): what has landed for issue #110 and what remains.
- [Issue #166 evaluation design](project/2026-09-28-issue-166-evaluation-design.md): the synthetic triage corpus, split, and scorer.
- [Immutable sequencing plan](project/immutable-release-sequencing.md): the draft-first release redesign.

Completed plans, earlier distribution refreshes, research spikes, and audit
records are no longer kept on `main`. Their last published copies are in
[`docs/project/` at tag v0.4.12](https://github.com/BigCactusLabs/dead-letter/tree/v0.4.12/docs/project),
and the completed html-to-markdown v3 migration is at
[its v0.4.12 path](https://github.com/BigCactusLabs/dead-letter/blob/v0.4.12/docs/reference/html-to-markdown-v3-migration.md).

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

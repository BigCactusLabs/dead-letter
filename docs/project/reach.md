# Reach & Distribution Plan

_Last reconciled with repository evidence: 2026-11-05_

Make dead-letter discoverable where people already need email-to-Markdown
conversion. This is a product/discovery plan, not a second installation guide
or a claim of acceptance by every catalog. Use the
[distribution map](../reference/distribution.md) for routes and
[Publishing](../reference/publishing.md) for release work.

The [November 5 discovery plan](2026-11-05-discovery-without-social-posting.md)
records the evidence, candidate channels, and completion criteria for growth
without regular social posting. Its first experiment is a public
Takeout-to-Obsidian workflow and inspectable sample vault; the
[Takeout to Obsidian recipe](../recipes/takeout-to-obsidian.md) and its
[synthetic sample](../recipes/takeout-sample/) now exist in the repository,
pending a public site (#159). The
[November 4 refresh](https://github.com/BigCactusLabs/dead-letter/blob/v0.4.12/docs/project/2026-11-04-distribution-refresh.md) and
[distribution ledger](../reference/mcp-distribution.md) retain detailed
catalog status and existing owner holds.

## Positioning and truthful boundaries

> Turn exported email into clean, local, LLM-ready Markdown.

Lead with email normalization, readable archives, attachment-aware ingestion,
and Markdown knowledge bases. MBOX/Gmail Takeout is available through the
CLI/Python importer and bounded MCP tool. Local-path MBOX web/API jobs have
shipped; browser uploads, compressed web imports, and durable web-job resume
are merged under the closed #146 but not yet released. The
[Takeout guide](../reference/gmail-takeout.md) owns current availability.
PST and MSG remain separate format-expansion work. See the
[development handoff](2026-10-27-development-groundwork.md) for the remaining
issue slices and their existing foundations.

Ordinary conversion retains attachment metadata; bundle workflows additionally
retain decoded files. Retained binaries are not automatically searchable
text. Local conversion does not make a cloud-connected agent offline. Use
synthetic samples, and describe the exact workflow a demo runs.

Keep [PolyForm Noncommercial 1.0.0](../../LICENSE) intact across channels.
Technical compatibility does not establish eligibility for an OSI-only
catalog or unrestricted commercial use.

## Current state and verification vocabulary

The September 17 plan's packaging pilots have advanced. Do not keep treating
MCPB, portable skills, or OCI as merely proposed when their implementations
are now in the repository. Equally, implementation is not blanket client or
catalog acceptance.

| Surface | Established repository state | Remaining evidence |
| --- | --- | --- |
| CLI, Python API, local UI, stdio MCP | Implemented runtime and tests | Release-specific installed behavior |
| PyPI / Homebrew | Package workflow and separate CLI/MCP tap preparation route | Per-release package and formula validation |
| Official MCP Registry | Publication workflow with package/artifact metadata | Exact registry version after each publication |
| Claude plugin | BCL marketplace release workflow, exact source and package pins | Code/Cowork update and fixture tests separately |
| MCPB (#107) | Bundle source, release assets, cross-platform stdio smoke pipeline | Named desktop-client GUI installation/update results |
| OCI / GHCR (#108) | Multi-platform workflow; first public image recorded as 0.3.1 | Docker Catalog submission/outcome and actual discovery |
| Portable skill / ARD (#109) | Portable source, catalog, CI validation | Named-host usability and domain-anchored discovery |
| Client-native listings (#104) | Setup and submission guidance | Dated submission, acceptance, and client evidence |
| MBOX (#103) | Released CLI/Python streaming, resume, workers, bounded MCP ingestion, local-path web/API jobs, and Windows CPU/memory budgets | Real-corpus acceptance (#138); release-specific validation of newer web/archive work (#146) |
| Demo / recipes (#105) | Five recipes, synthetic inbox, release-verification helper, and actual 27-second released-package recording plus still; #161/#162 complete. A sixth recipe, Takeout to Obsidian, adds a synthetic Takeout ZIP and the vault released 0.4.10 produces, checked in Obsidian 1.12.4 | Publish the Takeout page on a public site; record indexing and inbound use |

Use **implemented**, **published**, **submitted**, **accepted**,
**client-tested**, and **unverified** distinctly. Record date, version,
commit/digest, URL, client/OS, and what was actually exercised. A GitHub file
is not a public image; a generated catalog entry is not a listing; a green
MCPB subprocess smoke is not a tested extension installer.

## Execution order

Build on the completed recipes and demo to give people a discoverable path
from an email task to usable output. Repair concrete gaps in existing routes
alongside that work. The dated discovery plan supplies evidence and acceptance
criteria; the priorities below are proposed experiments, not submitted or
accepted placements.

| Priority | Deliverable | Completion evidence |
| --- | --- | --- |
| Now | Public Takeout-to-Obsidian page and finished synthetic sample vault | In-repo [recipe](../recipes/takeout-to-obsidian.md) and [sample](../recipes/takeout-sample/) reproduce released 0.4.10 and record Obsidian 1.12.4 behavior; still needed: a public page (#159) and indexing/inbound use when observed |
| Now | Project/help links in the UI and investigation of generated MCP launch commands | Installed UI links; exact directory-generated configuration diagnosed and corrected |
| Next | One PyCoder's editorial submission | Actual feature URL or recorded outcome; subsequent referrals/use |
| Next | Tested Thunderbird export workflow posted to the open ImportExportTools NG Markdown request | Reproducible export/conversion; issue URL and maintainer response |
| When available | COPTR entry (site offline as of 2026-11-05) | Current submission instructions confirmed; actual entry URL |
| Deferred | MarkItDown or Haystack adapter | User requests for archive conversion in that framework; license fit |
| Later | Native Obsidian integration or broader catalogs/formats | Observed user need and a maintainable install/update path |

Keep release/onboarding validation and real-export acceptance (#138) active
as separate engineering requirements. Existing client/catalog work (#104,
#108, #109) remains in its canonical ledger; new priorities do not remove
owner holds or turn prepared entries into submissions.

No acquisition baseline has been established by this audit. The dated plan
records public stars and package downloads with their limitations. Priorities
are product hypotheses, not traffic or conversion measurements.

## Client-native distribution

VS Code uses a `servers` map; Claude-style JSON uses `mcpServers`. Use the
[agent install guide](../../llms-install.md) instead of copying one universal
configuration. GitHub/VS Code gallery acceptance is separate from direct MCP
configuration and from publication in the Official Registry.

Cline, Cursor community directories, Smithery, mcp.so, mcpservers.org, and
curated lists remain candidates to evaluate individually. Read each current
license policy, local-stdio support, and update behavior at submission time.
Do not invent a remote service URL for a local stdio server, add hosted email
processing to qualify for a directory, or make automated mass submissions.
Record submission URLs and policy dates; do not imply first-party endorsement
for a community entry.

[Containers](../reference/containers.md) owns Docker build/mount/provenance
contracts and catalog submission. A generated candidate, locally imported
catalog, submitted PR, and accepted public listing are different states.
[Agent Discovery](../reference/agent-discovery.md) owns portable-skill pinning,
ARD's hosting limitation, and Agent Finder submission. Root-hosted source on
GitHub is not automatically discoverable through a domain-anchored crawler.

## Useful content before more channels

### A sample, not another feature list

Publish a synthetic input/output pair inspectable without installation: a
thread with attribution, retained attachment manifest, and plain-text fallback
case. Include local reproduction commands; do not ask people to upload
private mail to a demo server. Reuse the same example in README, docs, and
launch copy rather than inventing separate claims for each channel.

### Recipes that earn references

The [conversion recipes](../recipes/README.md) cover Markdown/Obsidian,
RAG preprocessing, MCP, Cabinet and auditing, with a shared synthetic inbox
and a release-verification helper, plus a Takeout-to-Obsidian walkthrough
with its own synthetic sample vault. The [demo](../recipes/demo/README.md)
already records a released conversion. Reuse those assets for searchable
task pages and client acceptance. Test one optional
adapter only when a concrete upstream discovery route and audience fit are
established. A field note about a real parser edge case can link the fixture,
regression test, and recipe;
do not invent adoption statistics.

### Benchmark credibility

Keep [benchmarks](../../benchmarks/README.md) reproducible and versioned.
Report corpus, tokenizer, thread mode, sender attribution, links, and exactly
what attachment retention means. Token savings against raw base64 mail do
not establish downstream answer quality, and a synthetic corpus does not
prove universal superiority. Binary attachment content is outside Markdown's
token count. Preserve the rows where naive extraction is cheaper.

### Format expansion is a separate product bet

The MBOX importer already reuses the converter with streaming, source
provenance, Gmail metadata, per-message failures and explicit resume behavior.
Its remaining real-export acceptance and unreleased web/archive extensions
should reuse that foundation. Evaluate PST/MSG separately; do not let search
keywords become unsupported product promises.

## Measurement without private-email telemetry

Track dated acceptances, reproducible setup results, release downloads,
meaningful bugs, and inbound workflow requests. Downloads/CI pulls are not
unique users. Aggregate GitHub traffic snapshots can help, but this plan does
not authorize adding email-content telemetry.

Use one small channel ledger with baseline, artifact/recipe, submission date,
verified listing, user-reported outcome, and next decision. Reprioritize from
observed use rather than continuing every packaging experiment automatically.

## Canonical submission copy

**Name:** dead-letter

**Description:** Convert `.eml` and `.mbox` email exports to clean Markdown
for RAG, LLM pipelines, and local knowledge bases.

**Repository:** https://github.com/BigCactusLabs/dead-letter

**License:** PolyForm Noncommercial 1.0.0; commercial use requires separate
permission under the project's licensing terms.

Use a tested, versioned install contract. Do not claim an input format,
platform, listing, or license approval without the corresponding evidence.
The [docs/release audit](https://github.com/BigCactusLabs/dead-letter/blob/v0.4.12/docs/project/docs-release-audit.md) records the September 19
maintenance pass; release notes and linked issues retain channel outcomes.

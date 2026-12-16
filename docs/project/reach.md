# Reach & Distribution Plan

_Last reconciled with repository evidence: 2026-12-16_

Make dead-letter discoverable where people already need email-to-Markdown
conversion. This is a product/discovery plan, not a second installation guide
or a claim of acceptance by every catalog. Use the
[distribution map](../reference/distribution.md) for routes,
[Publishing](../reference/publishing.md) for release work, and the
[distribution ledger](../reference/mcp-distribution.md) for catalog status and
existing owner holds.

The research behind the current priorities is the
[November 5 discovery plan](https://github.com/BigCactusLabs/dead-letter/blob/v0.4.13/docs/project/2026-11-05-discovery-without-social-posting.md)
and the [November 10 assistant-recommendation record](2026-11-10-agent-recommendation.md).

## Positioning and truthful boundaries

> Turn exported email into clean, local, LLM-ready Markdown.

Lead with email normalization, readable archives, attachment-aware ingestion,
and Markdown knowledge bases. MBOX/Gmail Takeout is available through the
CLI/Python importer, the bounded MCP tool, and local web UI jobs (local path or
browser upload, including compressed Takeout archives and resume). The
[Takeout guide](../reference/gmail-takeout.md) owns current availability.
PST and MSG remain separate format-expansion work.

Ordinary conversion retains attachment metadata; bundle workflows additionally
retain decoded files. Retained binaries are not automatically searchable
text. Local conversion does not make a cloud-connected agent offline. Use
synthetic samples, and describe the exact workflow a demo runs.

The project is licensed under [Apache-2.0](../../LICENSE) across channels.
Technical compatibility still does not imply catalog acceptance without
evidence.

## Current state and verification vocabulary

Implementation is not blanket client or catalog acceptance.

| Surface | Established repository state | Remaining evidence |
| --- | --- | --- |
| CLI, Python API, local UI, stdio MCP | Implemented runtime and tests | Release-specific installed behavior |
| PyPI / Homebrew | Package workflow and separate CLI/MCP tap preparation route | Per-release package and formula validation |
| Official MCP Registry | Publication workflow with package/artifact metadata | Exact registry version after each publication |
| Claude plugin | BCL marketplace release workflow, exact source and package pins | Code/Cowork update and fixture tests separately |
| MCPB (#107) | Bundle source, release assets, cross-platform stdio smoke pipeline | Named desktop-client GUI installation/update results |
| OCI / GHCR (#108, closed) | Multi-platform workflow; first public image recorded as 0.3.1 | Docker MCP Catalog submission (not submitted; see the [ledger](../reference/mcp-distribution.md)) and actual discovery |
| Portable skill / ARD (#109) | Portable source, catalog, CI validation; ARD served from `bigcactuslabs.xyz` (#159) | Named-host usability and Agent Finder outcome (#160) |
| Client-native listings (#104) | Setup and submission guidance | Dated submission, acceptance, and client evidence |
| MBOX (#103) | Released CLI/Python streaming, resume, workers, bounded MCP ingestion, and web UI jobs with browser upload, compressed input and resume | Real-corpus acceptance (#138) |
| Demo / recipes (#105) | Recipes, synthetic inbox and Takeout sample, release-verification helper, and a 27-second released-package recording | Publish the Takeout page on a public site; record indexing and inbound use |

Use **implemented**, **published**, **submitted**, **accepted**,
**client-tested**, and **unverified** distinctly. Record date, version,
commit/digest, URL, client/OS, and what was actually exercised. A GitHub file
is not a public image; a generated catalog entry is not a listing; a green
MCPB subprocess smoke is not a tested extension installer.

## Execution order

The priorities below are proposed experiments, not submitted or accepted
placements.

| Priority | Deliverable | Completion evidence |
| --- | --- | --- |
| Now | Public Takeout-to-Obsidian page | The in-repo [recipe](../recipes/takeout-to-obsidian.md) and [sample](../recipes/takeout-sample/) exist; still needed: a public page and indexing/inbound use when observed |
| Now | Diagnose generated MCP launch commands in third-party directories | Exact directory-generated configuration diagnosed and corrected |
| Next | One PyCoder's editorial submission | Actual feature URL or recorded outcome; subsequent referrals/use |
| Next | Tested Thunderbird export workflow posted to the open ImportExportTools NG Markdown request | Reproducible export/conversion; issue URL and maintainer response |
| When available | COPTR entry (site offline as of 2026-11-05) | Current submission instructions confirmed; actual entry URL |
| Deferred | MarkItDown or Haystack adapter | User requests for archive conversion in that framework |
| Later | Native Obsidian integration or broader catalogs/formats | Observed user need and a maintainable install/update path |

The UI project/help links from the November 5 list shipped in 0.4.11.

Keep release/onboarding validation and real-export acceptance (#138) active
as separate engineering requirements. Existing client/catalog work (#104, #109)
remains in its canonical ledger; new priorities do not remove
owner holds or turn prepared entries into submissions.

No acquisition baseline has been established. Priorities are product
hypotheses, not traffic or conversion measurements.

## Client-native distribution

VS Code uses a `servers` map; Claude-style JSON uses `mcpServers`. Use the
[agent install guide](../../llms-install.md) instead of copying one universal
configuration. GitHub/VS Code gallery acceptance is separate from direct MCP
configuration and from publication in the Official Registry.

Read each directory's current policy, local-stdio support, and update behavior
at submission time. Do not invent a remote service URL for a local stdio
server, add hosted email processing to qualify for a directory, or make
automated mass submissions. Record submission URLs and policy dates; do not
imply first-party endorsement for a community entry.

[Containers](../reference/containers.md) owns Docker build/mount/provenance
contracts and catalog submission.
[Agent Discovery](../reference/agent-discovery.md) owns portable-skill pinning,
ARD hosting, and Agent Finder submission.

## Content before more channels

- **Samples.** The [conversion recipes](../recipes/README.md), their shared
  synthetic inbox, the Takeout-to-Obsidian sample vault and the
  [demo](../recipes/demo/README.md) are the reusable examples. Reuse them in
  task pages and launch copy instead of writing separate claims for each
  channel, and never ask people to upload private mail to a demo server.
- **Benchmarks.** Keep [benchmarks](../../benchmarks/README.md) reproducible
  and versioned. Token savings against raw base64 mail do not establish
  downstream answer quality, and a synthetic corpus does not prove universal
  superiority. Preserve the rows where naive extraction is cheaper.
- **Formats.** Evaluate PST/MSG separately; do not let search keywords become
  unsupported product promises.

## Measurement without private-email telemetry

Track dated acceptances, reproducible setup results, release downloads,
meaningful bugs, and inbound workflow requests. Downloads/CI pulls are not
unique users. Aggregate GitHub traffic snapshots can help, but this plan does
not authorize adding email-content telemetry. The
[discovery probe](../../benchmarks/discovery_probe/README.md) measures whether
assistants name dead-letter.

## Canonical submission copy

**Name:** dead-letter

**Description:** Convert `.eml` and `.mbox` email exports to clean Markdown
for RAG, LLM pipelines, and local knowledge bases.

**Repository:** https://github.com/BigCactusLabs/dead-letter

**License:** Apache-2.0

Use a tested, versioned install contract. Do not claim an input format,
platform, listing, or license approval without the corresponding evidence.

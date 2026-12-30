# Reach & Distribution Plan

_Last reconciled with repository evidence: 2026-12-29 (catalog rows checked 2026-12-22 unless noted)_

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
CLI/Python importer (including compressed Takeout archives and resume) and the
bounded MCP tool (the local web UI was removed on `main` after `0.5.0`). The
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
| CLI, Python API, `dead-letter watch` (`[cli]` extra, unreleased), stdio MCP | Implemented runtime and tests | Release-specific installed behavior |
| PyPI / Homebrew | Package workflow and separate CLI/MCP tap preparation route | Per-release package and formula validation |
| Official MCP Registry | Publication workflow with package/artifact metadata (`0.4.21` active 2026-12-22) | Exact registry version after each publication |
| Claude plugin | BCL marketplace release workflow, exact source and package pins (`plugin-v0.4.18` pinning `0.5.0`, setting `DEAD_LETTER_MCP_DISABLE_SKILLS=1`); Skills over MCP ([#420](https://github.com/BigCactusLabs/dead-letter/issues/420)) shipped in package `0.5.0` | Code/Cowork update and fixture tests separately |
| MCPB (#107) | Bundle source, release assets, cross-platform stdio smoke pipeline | Named desktop-client GUI installation/update results |
| OCI / GHCR (#108, closed) | Multi-platform workflow; first public image recorded as 0.3.1 | Docker MCP Catalog submission (not submitted; see the [ledger](../reference/mcp-distribution.md)) and actual discovery |
| Portable skill / ARD (#109) | Portable source, ARD v1.0 catalog (`specVersion: "1.0"`, conformance run pending), CI validation; hosted `bigcactuslabs.xyz/.well-known/ard.json` updated `2026-12-23` to `0.4.21` with `specVersion: "1.0"` (Worker version `f0e57abd`) | Bump hosted ARD from `0.4.21` to `0.5.0`; named-host usability and Agent Finder outcome (#160) |
| Client-native listings (#104) | Setup and submission guidance; `awesome-mcp-servers` row is `.eml`-only, Context7 returns `404`, `skills.sh` absent | Dated submission, acceptance, and client evidence |
| MBOX (#103) | Released CLI/Python streaming, compressed input, resume, workers, and bounded MCP ingestion (local web UI jobs existed through `0.5.0` and were removed on `main`) | Real-corpus acceptance (#138) |
| Demo / recipes (#105) | Recipes, synthetic inbox and Takeout sample, release-verification helper, and the README before/after capture (`0.5.0`) | Public `/dead-letter/` and guide pages filed in `bcl-web` (`BCL-39`, `BCL-40`, `BCL-41`); record indexing and inbound use after deploy |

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
| Now | Public `/dead-letter/`, Takeout-to-Obsidian, and hidden-text guide pages on `bigcactuslabs.xyz` (+ ARD bump from `0.4.21` to `0.5.0`; `0.4.21`/v1.0 deployed `2026-12-23`) | `bcl-web` tasks `BCL-39`, `BCL-40`, `BCL-41` filed (`BCL-38` deployed `0.4.21`/v1.0); deployed pages in `sitemap.xml` and indexing/inbound use when observed |
| Now | Update stale third-party listings (`awesome-mcp-servers` line 1083, Enterprise DNA, `mcpservers.org`) and submit Context7 | Approved PRs/corrections merged or updated; `/bigcactuslabs/dead-letter` resolves on Context7 |
| Next | One PyCoder's editorial submission (Takeout-to-Obsidian or `email_bench` + hidden-text scope) | Actual feature URL or recorded outcome; subsequent referrals/use |
| Next | Obsidian Forum workflow post and `thebigby10/awesome-obsidian` PR; tested Thunderbird export workflow on ImportExportTools NG | Published post/PR URL and maintainer response |
| Shipped (`0.5.0`) | `mcp.extensions.skills` (Skills over MCP) in `dead-letter-mcp` ([#420](https://github.com/BigCactusLabs/dead-letter/issues/420)) | Shipped in package `0.5.0`; `plugin-v0.4.18` sets `DEAD_LETTER_MCP_DISABLE_SKILLS=1` so the plugin's own skill remains authoritative |
| When available | COPTR entry (site still unavailable as of 2026-12-22) | Current submission instructions confirmed; actual entry URL |
| Deferred | MarkItDown or Haystack adapter | User requests for archive conversion in that framework |
| Later | Native Obsidian integration or broader catalogs/formats | Observed user need and a maintainable install/update path |

The UI project/help links from the November 5 list shipped in 0.4.11 (the local web UI was later removed on `main` after `0.5.0`).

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

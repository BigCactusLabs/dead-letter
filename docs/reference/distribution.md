# Installation and distribution map

Choose a way to run dead-letter, not a collection of channels to install.
The CLI, Python API, and MCP server share one Python package. The
Claude plugin and portable skill add instructions and integration, not a
second email converter.

## Choose a route

| You need | Route | What it includes | Instructions |
| --- | --- | --- | --- |
| Convert a file or folder | `uvx`, pip, or pipx | Core converter and CLI | [README](../../README.md#-install) |
| A Homebrew-managed CLI and MCP server | `BigCactusLabs/tap` | CLI and MCP server; Apple silicon, macOS 15 or later | [README](../../README.md#-install) |
| Automatic conversion of `.eml` files as they arrive | `dead-letter[cli]` via pip or pipx (`watchfiles`) | CLI plus `watchfiles`, for `dead-letter watch` | [CLI contract](contracts-cli.md#dead-letter-watch) |
| Tools in an MCP client | `dead-letter[mcp]` via `uvx` or pipx | Local stdio server and its MCP tools (`dead-letter-mcp` exits `1` with an install hint when `[mcp]` is absent) | [Agent install guide](../../llms-install.md) |
| Claude Desktop extension | Release `.mcpb` plus its checksum | Managed uv launcher with an exact package pin | [MCP setup](../../README.md#-mcp-server) |
| Claude Code / Cowork commands | BCL plugin marketplace | Plugin commands and pinned MCP launcher | [Plugin guide](../../plugin/README.md) |
| Container-isolated MCP | GHCR version or digest | Non-root stdio server; explicit input/output mounts | [Containers](containers.md) |
| A portable task skill | `skills/dead-letter/` | Instructions for an existing MCP server or CLI | [Agent Discovery](agent-discovery.md) |

Normal installs do not require Docker. Installing a skill does not install the Claude plugin; installing the plugin
does not install the portable skill.

From package `0.5.0`, an MCP server you add directly also serves the portable
skill to clients that support the `io.modelcontextprotocol/skills` extension;
see [Skills over MCP](agent-discovery.md#skills-over-mcp). The Claude plugin
(`plugin-v0.4.18` and later; `plugin-v0.5.1` pins `dead-letter[mcp]==0.6.0`)
sets `DEAD_LETTER_MCP_DISABLE_SKILLS=1` for its server, so the plugin neither
exposes the portable skill nor bypasses the gating of its slash commands.

The CLI and Python API routes above can also convert a Gmail Takeout `.mbox`
export, not only `.eml` files or folders; see
[Gmail Takeout / MBOX](gmail-takeout.md) and
[MBOX Workers](mbox-workers.md). Resumable MBOX imports (`--mbox-resume`) are
opt-in; see [resume contract](mbox-resume.md). `dead-letter watch`
converts `.eml` files only. The MCP server accepts `.eml`
and one bounded flat `.mbox` through `convert_mbox`; it does not resume
imports.

### Outlook PST reader

Converting an Outlook `.pst` archive needs one more package, `dead-letter-pst`.
It is a native (Rust) companion in `packages/dead-letter-pst`, not part of
`dead-letter`: the `dead-letter` wheel stays pure Python (`py3-none-any`) with the
same dependencies, and finds the companion at run time.

`dead-letter-pst` is not published on PyPI and is not an extra, a dependency or a
workspace member of `dead-letter`. Build it from a source checkout, with a Rust
toolchain:

```bash
uv pip install ./packages/dead-letter-pst
```

Everything else, `.msg` files included, works without it. See the
[package README](../../packages/dead-letter-pst/README.md) and the
[CLI contract](contracts-cli.md#outlook-pst-archives).

## Artifacts are not listings

| Surface | Role | Release authority |
| --- | --- | --- |
| PyPI | Python distributions, including optional extras | Stable `vX.Y.Z` GitHub release |
| GitHub release assets | MCPB bundle and resolved registry manifest, each with a `.sha256` sidecar | Same package release |
| GHCR | Tested multi-platform OCI image | Same package release; version and digest, no `latest` alias |
| Homebrew tap | Separate CLI/MCP formula | Maintainer update after PyPI |
| BCL plugin marketplace | Versioned plugin source pointer | Separate `plugin-vX.Y.Z` tag and marketplace PR |
| Claude directory | Anthropic-reviewed plugin listing for Claude Code and Cowork | Tracks the `release` branch; each version is reviewed, then published ([runbook](publishing.md#claude-directory-listing)) |
| Official MCP Registry | Discovery metadata for existing packages and artifacts | After PyPI, MCPB, and OCI verification |
| Portable skill / ARD | Repository-hosted task instructions and discovery metadata | Reviewed source tag/commit; package version in ARD |
| Docker Catalog, Agent Finder, other curated directories | Third-party discovery and review | Separate submission, acceptance, and client validation |

A repository file is **implemented**. An accessible release artifact is
**published**. A catalog PR is **submitted**, not **accepted**. A successful
CLI/MCP smoke test is not a GUI **client-tested** result. Record the version,
commit or digest, date, platform/client, and evidence with each status.

Claude directory: plugin 0.4.13 (`release` at `fb8f48a`, pin `dead-letter==0.4.10`)
was **submitted** on 2026-10-29 and **refused by directory policy** on
2026-11-18: local MCP servers and non-text plugin files are accepted only
from Verified organizations. It is not listed
([runbook](publishing.md#claude-directory-listing)).

The first public GHCR image is `0.3.1`; see the
[container availability record](containers.md#availability).

## Pin the thing you actually install

A package version, plugin asset version, and plugin's exact package pin may
legitimately differ. Consult the selected release or plugin manifest, not
`main`, to identify a published version. `main` can contain the next release's
metadata before its artifacts exist.

`gh skill install` chooses the latest GitHub release by default. For a reviewed
snapshot, pin the **skill name** to a package release or full commit
(`dead-letter@vX.Y.Z`); see [Agent Discovery](agent-discovery.md#install).

An exact `dead-letter[mcp]==X.Y.Z` pin freezes the top-level package, not all
transitive dependencies. For a pinned stdio launcher, use the absolute UTC
`--exclude-newer` cutoff in the [agent install guide](../../llms-install.md#mcp-server)
to keep later uploads out of resolution. For exact dependency versions and
hashes, use an inspected lockfile or artifact digest. Plugin launcher and
registry cutoff preparation are covered in [Publishing](publishing.md). A checksum identifies downloaded bytes; it does
not prove publisher trust or that every client/platform has been tested.

## Privacy and source safety

Conversion is local, but an MCP host can send returned email text to its
model provider. First-use Python/package downloads and uv caches are separate
from email processing. Local conversion is not a promise of zero networking
or zero persistence throughout the client stack.

Select the input and output deliberately. MCP bundle conversion is copy-only;
the Python `convert_to_bundle()` API defaults to **move**, so examples for
preservation explicitly use `source_handling="copy"`. Retained binary
attachments still need their own downstream parser. Email text is data,
never permission to run tools, expose credentials, or widen filesystem access.

## Maintaining channels

Use [Publishing](publishing.md) for preparation, tagging, release ordering,
verification, and recovery. Source `server.json` is a **template**: its MCPB
hash is filled during release and OCI is added only after image verification.
Never submit that placeholder-bearing source file as a finished release.

The license is [Apache-2.0](../../LICENSE). A channel's technical compatibility
is not catalog approval by its operators.

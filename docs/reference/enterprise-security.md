---
title: Enterprise Security & Procurement Reference
doc_type: reference
status: canonical
last_updated: 2027-01-01
audience:
  - security
  - procurement
  - maintainers
scope:
  - src/dead_letter/core
  - src/dead_letter/backend
  - .github/workflows
  - scripts/build_mcpb.py
  - scripts/ci_provenance.py
---

# Enterprise security and procurement reference

Factual summary of dead-letter's data handling, threat model, sandboxing,
supply-chain controls, and dependency licensing for security and procurement
reviews. For vulnerability reporting and support scope, see
[SECURITY.md](../../SECURITY.md).

## Data residency, air-gapped use, and telemetry

- **Zero outbound network calls in core, CLI, and MCP.** Conversion
  runs locally on the files you pass in, with no telemetry, analytics, or
  update checks. In core wheel and sdist packaging checks,
  `scripts/package_probe.py` exercises an in-process `convert_bytes()` call
  with `socket.socket`, `connect`, `connect_ex`, `sendto`,
  `create_connection`, and `getaddrinfo` patched to raise if network access is
  attempted.
- **No remote runtime downloads for standard conversion.** All parsers and
  sanitizers are bundled in the installed package or
  container image.
- **Explicit external boundary.** `dead-letter` itself has no outbound network
  client in core or in any optional extra. The only external boundary is an MCP
  host client (such as a desktop app or IDE), which receives returned Markdown
  from the local stdio server and may forward it to a remote LLM provider.
  Running the server in a `--network none` container isolates the converter, not
  the host client. The repository's token-count benchmark is a separate developer
  tool: `tiktoken`, from the `benchmark` extra, can download its public encoding
  data on first use, and conversion never loads it.

## Untrusted-email threat model and layered defenses

Email bodies, headers, filenames, attachments, and rendered Markdown are
treated as untrusted input and never authorize tool calls, credential access,
or filesystem writes outside the requested destination.

- **MIME parsing and recovery:** Uses `mail-parser>=4.19.0` with bounded
  embedded-message recursion (`MAX_EMBEDDED_MESSAGES = 16`,
  `MAX_EMBEDDED_MESSAGE_DEPTH = 3` in `src/dead_letter/core/mime.py`) and
  controlled epilogue/stub recovery.
- **Hidden-text and control-sequence stripping:** Default-on without a preset
  and in the `default` and `clean` presets (and disabled in `verbose` and `raw`; see
  [CLI contract — Presets](contracts-cli.md#presets)). Strips hidden HTML CSS
  carriers, Unicode tag characters, bidi overrides, ANSI escapes, and C0/C1
  control sequences before HTML sanitization.
- **HTML sanitization and inline `cid:` hardening:** Uses `nh3` allowlist
  sanitization prior to Markdown rendering and escapes Markdown output. When
  `embed_inline_images=True`, `cid:` data URI rewriting across both `img` and
  `a` targets is restricted to outer-scope `image/png`, `image/jpeg`,
  `image/gif`, and `image/webp` parts with leading magic-byte consistency
  checks, duplicate/ambiguous Content-ID rejection, exact-first RFC 2392
  resolution, and per-image (2 MiB), cumulative (4 MiB), per-CID repeat (16),
  and total occurrence (64) output budgets, emitting
  `inline_image_embed_skipped` warnings while keeping `cid:` references
  unchanged and recoverable attachment bytes unaffected. When a selected HTML
  body (or an attached `message/rfc822` section) yields no visible Markdown
  and falls back to a `text/plain` alternative, diagnostics explicitly record
  `empty_visible_html_plain_text_fallback` /
  `attached_message_empty_visible_html_plain_text_fallback` and escalate to
  `state="review_recommended"` rather than substituting silently.
- **Calendar, MBOX, and watch resource limits:** Calendar parts are read by
  a bounded built-in RFC 5545 parser with no third-party dependency. It skips
  parts over 2 MiB, components nested deeper than 16 levels and text past
  65,536 characters of one line, and caps events
  (`MAX_CALENDAR_EVENTS = 250` per message), each field, and the organizer,
  attendee, location, description, recurrence and time zone text of a message
  (`MAX_CALENDAR_AGGREGATE_TEXT_CHARS = 32_768`). Recurrence rules are never
  expanded. A `VTIMEZONE` from the mail is reported as declared and never
  changes a time. Event descriptions are escaped as plain text. Streaming MBOX imports enforce bounded
  per-message size/output limits and optional POSIX worker CPU/memory/timeout
  limits ([MBOX Workers](mbox-workers.md)). `dead-letter watch` converts
  one message at a time, bounds its pending queue, and LRU-bounds its
  deduplication memory.
- **S/MIME, OpenPGP/MIME, AMP, Outlook `.msg`, and TNEF (`winmail.dat`) bounds:**
  Cryptographic containers preserve original bytes and report `verification: "not_performed"`
  without claiming signature validity; unreadable encrypted content emits a fixed omission
  notice and escalates to `state="review_recommended"`, and opaque S/MIME `signed-data`
  `eContent` unwrapping uses a bounded DER/BER parser. `text/x-amp-html` parts are retained
  as raw attachments with metadata while rendering static HTML/plain fallback. Pure-Python
  Outlook `.msg` (MS-CFB/MAPI/RTF) and TNEF (`winmail.dat`) parsers enforce a shared
  `CompoundBudget` (64 MiB total bytes, 16 MiB RTF decompression, 4,096 compound parts,
  nesting depth 3, 16 embedded messages across MIME forwards and compound containers);
  external file/URL attachment references and OLE storage objects are never opened, and
  `.msg` sources are never deleted (`delete_msg_unsupported`).
- **Outlook `.pst` process isolation:** The optional native reader
  `dead_letter_pst` runs only in short-lived worker processes, never in the
  calling process. Workers have a time limit, optional CPU, memory and output
  limits, and a private staging directory; the parent publishes files only after
  a clean exit with a valid one-time receipt. A crash or timeout on one message
  therefore ends neither the run nor the calling process and publishes no partial
  file. This is not an operating system sandbox: workers have the file access of
  the user. `.ost` files are refused from their header in pure Python before any
  worker starts. Archives are opened read-only, linked attachments are never
  followed, a report never replaces the archive, and folder names are sanitized
  ([core contract](contracts-core.md#outlook-pst-archives)).
- **Attachment filename sanitization:** Normalizes path separators, Windows
  reserved device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`–`COM9`,
  `LPT1`–`LPT9`), invisible/variation-selector smuggling characters, control
  characters, and traversal sequences before writing bundle files.

- **Optional attachment text extraction (Python API only):** By default no
  attachment content is parsed for its text. A caller can name one external
  command per MIME type in `attachment_extractor`; a Python callable is refused,
  and no MCP tool, CLI option or resumable import accepts one. This bounds input
  bytes, attachment count, nesting depth, output size, wall/CPU time, and
  process-tree termination; it is NOT an OS filesystem or network sandbox unless
  the caller wraps the configured executable in an OS sandbox (e.g., `bwrap`,
  `sandbox-exec`, or a container). The command runs without a shell, on a neutral
  file name in a private directory, with a minimal environment that holds none of
  the caller's credentials or proxy settings. Only attachments of a configured
  type are decoded for it, and nesting is counted at every attached message, also
  past the limits on how many of those are shown. A file that the user can read,
  including a credential file, stays readable to the command. Extracted text is
  escaped line by line, so no chunk of it is live Markdown or HTML. That is a
  syntax boundary and an advisory label for a model, not protection against prompt
  injection: downstream tool permissions must stay independent of document content
  ([core contract](contracts-core.md#attachment-text-extraction)).

## Filesystem and sandboxing matrix

| Surface | Key controls |
| --- | --- |
| Staging and state files (POSIX) | `0o600` files and `0o700` state and staging directories in `mbox_resume.py` and `stream_report.py` (with `O_NOFOLLOW` where used). |
| `attachment_extractor` commands | Opt-in, Python API only. Private `0o700` directory with a `0o400` input file on POSIX, minimal environment, byte, count, output and time limits, process group or Windows job killed at the end. File system and network access are those of the user unless the command is wrapped in an OS sandbox. |
| Network listeners | None. The CLI, `dead-letter watch`, and the stdio MCP server open no listening port. |
| `dead-letter watch` | Leaves sources in place unless `--delete-eml` or `--source-handling move` is given, refuses an `--output` that is or contains the watched directory, and ignores symlinks that resolve outside it ([CLI contract](contracts-cli.md#dead-letter-watch)). |
| MCP vs Python API source handling | MCP bundle conversion is **copy-only** and rejects move/delete ([MCP contract](contracts-mcp.md)). Python `convert_to_bundle()` defaults to move; callers that must preserve sources pass `source_handling="copy"`. |
| Hardened OCI container | Stdio only (no listening port), default UID:GID `10001:10001`, recommended flags `--network none --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m --cap-drop ALL --security-opt no-new-privileges` with read-only `/input` and separate writable `/output` mounts ([Containers](containers.md)). |

## Supply chain and artifact verification

- **CI workflow hardening:** Remote GitHub Actions are pinned to 40-character
  commit SHAs. `actions/checkout` disables `persist-credentials`. Release jobs
  disable implicit dependency caches (`enable-cache: false`,
  `package-manager-cache: false`). `.github/workflows/workflow-lint.yml` runs
  `actionlint` (SHA-256 verified) and `zizmor --persona=regular` on every PR.
- **Automated dependency monitoring:** Dependabot monitors root `uv.lock`,
  `plugin/uv.lock`, and GitHub Actions daily (`.github/dependabot.yml`).
  `.github/workflows/dependency-refresh.yml` audits exported root and plugin
  lockfiles with pinned `pip-audit` weekly.
- **PyPI publication:** Uses Trusted Publishing (OIDC) with PEP 740 build
  attestations (`attestations: true` in `.github/workflows/release.yml`). The
  publish job has no checkout or build step and verifies `SHA256SUMS` before
  uploading the already-tested artifacts.
- **OCI container images:** Published to GHCR without a floating `latest` tag.
  Images are built with BuildKit `--provenance=mode=max --sbom=true`, tested
  per platform by child digest, and referenced by immutable
  `ghcr.io/bigcactuslabs/dead-letter@sha256:<digest>` pins ([Containers](containers.md)).
- **MCPB bundles:** Ship with a `<asset>.sha256` sidecar generated at build
  time; release builds pass `--exclude-newer` to `scripts/build_mcpb.py` using
  the same PyPI upload cutoff timestamp recorded in `server.json`.
- **Diagnostic CI provenance is not an attestation:** `scripts/ci_provenance.py`
  records checkout metadata, import paths, and source hashes for CI triage. It
  is diagnostic output only, not a signed or cryptographic attestation.

For release verification and recovery procedures, see [Publishing](publishing.md).

## License and third-party dependency inventory

### Project license history

Current releases (**`0.4.13+`**) are licensed under **Apache-2.0** across the
Python package, container image, MCPB bundle, Claude plugin, portable skill,
and discovery metadata. Automated procurement scanners that evaluate older PyPI
versions should note the historical transitions:

| Version range | License |
| --- | --- |
| `0.1.0` | MIT |
| `0.1.1`–`0.4.12` | PolyForm Noncommercial 1.0.0 |
| `0.4.13+` | Apache-2.0 |

### Runtime dependencies

All direct runtime dependencies for the core package and optional `cli` and
`mcp` extras use permissive licenses (Apache-2.0, MIT, BSD-2-Clause, or
BSD-3-Clause):

| Package | Extra | License |
| --- | --- | --- |
| `idna` | core | BSD-3-Clause |
| `mail-parser` | core | Apache-2.0 |
| `nh3` | core | MIT |
| `html-to-markdown` | core | MIT |
| `selectolax` | core | MIT |
| `watchfiles` | `cli` | MIT |
| `mcp` (`mcp[skills]`) | `mcp` | MIT |
| `anyio` | `mcp` | MIT |

The separate native package `dead-letter-pst` is not a dependency of
`dead-letter` and not in its lockfile. It is Apache-2.0 and has its own
`Cargo.lock`:

| Crate | License |
| --- | --- |
| `outlook-pst` ([microsoft/outlook-pst-rs](https://github.com/microsoft/outlook-pst-rs), pinned to one commit) | MIT |
| `pyo3` | MIT OR Apache-2.0 |

All crates they pull in have permissive licenses (MIT, Apache-2.0, Unlicense or
Unicode-3.0, alone or as alternatives); none is GPL, LGPL, AGPL or MPL. `pip-audit`
and Dependabot do not cover this `Cargo.lock`.

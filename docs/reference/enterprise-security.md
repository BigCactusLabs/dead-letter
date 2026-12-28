---
title: Enterprise Security & Procurement Reference
doc_type: reference
status: canonical
last_updated: 2026-12-28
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

- **Zero outbound network calls in core, CLI, web UI, and MCP.** Conversion
  runs locally on the files you pass in, with no telemetry, analytics, or
  update checks. `scripts/package_probe.py` enforces this for packaging checks
  by monkeypatching `socket` calls (`connect`, `connect_ex`, `sendto`,
  `create_connection`, `getaddrinfo`) to raise if network access is attempted.
- **No remote runtime downloads for standard conversion.** All parsers,
  sanitizers, and static web UI assets are bundled in the installed package or
  container image.
- **Explicit external boundaries.** Two opt-in paths cross a network boundary
  when configured by the user:
  - The experimental BYOK `typesafe` analysis extra (`dead-letter analyze`),
    which is off unless installed and configured; see
    [Experimental analysis](experimental-analysis.md).
  - An MCP host client (such as a desktop app or IDE), which receives returned
    Markdown from the local stdio server and may forward it to a remote LLM
    provider. Running the server in a `--network none` container isolates the
    converter, not the host client.

## Untrusted-email threat model and layered defenses

Email bodies, headers, filenames, attachments, and rendered Markdown are
treated as untrusted input and never authorize tool calls, credential access,
or filesystem writes outside the requested destination.

- **MIME parsing and recovery:** Uses `mail-parser>=4.19.0` with bounded
  embedded-message recursion (`MAX_EMBEDDED_MESSAGES = 16`,
  `MAX_EMBEDDED_MESSAGE_DEPTH = 3` in `src/dead_letter/core/mime.py`) and
  controlled epilogue/stub recovery.
- **Hidden-text and control-sequence stripping:** Default-on in bare CLI,
  `default`, and `clean` presets (and disabled in `verbose` and `raw`; see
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
- **Calendar, upload, and MBOX resource limits:** Calendar extraction caps
  events (`MAX_CALENDAR_EVENTS = 250`) and summary length
  (`MAX_CALENDAR_SUMMARY_CHARS = 500`). Streaming MBOX imports enforce bounded
  per-message size/output limits and optional POSIX worker CPU/memory/timeout
  limits ([MBOX Workers](mbox-workers.md)). Web UI uploads and API requests
  enforce request-body limits (`RequestBodyLimitMiddleware`), upload read
  timeouts, dedicated EML worker executors, and LRU-bounded Watch deduplication.
- **Attachment filename sanitization:** Normalizes path separators, Windows
  reserved device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`–`COM9`,
  `LPT1`–`LPT9`), invisible/variation-selector smuggling characters, control
  characters, and traversal sequences before writing bundle or upload files.

## Filesystem, localhost API, and sandboxing matrix

| Surface | Key controls |
| --- | --- |
| Staging and state files (POSIX) | `0o600` files (`open_exclusive_private` / `tempfile.mkstemp`) and `0o700` state, upload-staging, batch, job, config, and analysis directories across `api.py`, `_api_routes.py`, `uploads.py`, `_upload_publish.py`, `settings.py`, `mbox_jobs.py`, `mbox_resume.py`, `stream_report.py`, `analysis/directory.py`, and `analysis/sidecar.py` (with `O_NOFOLLOW` where used). |
| Local web UI server | Binds to `127.0.0.1` by default (warns on non-loopback `--host`; network exposure is unsupported). `ui_server.py` sends `Cache-Control: no-store`. `api.py` enforces strict single-header loopback `Host` validation via Starlette's `parse_host_header` (rejecting userinfo syntax, duplicate/missing `Host`, and non-loopback hosts across all HTTP routes), emits `Content-Security-Policy`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and `Permissions-Policy`, rejects `Sec-Fetch-Site: cross-site`, validates `Origin` against the request origin, and requires a per-process CSRF token checked with `hmac.compare_digest` on mutating `/api/` routes. |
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

### Core and UI runtime dependencies

All direct runtime dependencies for the core package and optional `cli`/`ui`
extras use permissive licenses (Apache-2.0, MIT, BSD-2-Clause, or BSD-3-Clause):

| Package | Extra | License |
| --- | --- | --- |
| `icalendar` | core | BSD-2-Clause |
| `idna` | core | BSD-3-Clause |
| `mail-parser` | core | Apache-2.0 |
| `mail-parser-reply` | core | MIT |
| `nh3` | core | MIT |
| `html-to-markdown` | core | MIT |
| `selectolax` | core | MIT |
| `pyyaml` | core | MIT |
| `mcp` | core | MIT |
| `anyio` | core | MIT |
| `watchfiles` | `cli` | MIT |
| `fastapi` | `ui` | MIT |
| `httpx` | `ui` | BSD-3-Clause |
| `python-multipart` | `ui` | Apache-2.0 |
| `starlette` | `ui` | BSD-3-Clause |
| `uvicorn` | `ui` | BSD-3-Clause |

The optional `typesafe` extra (`typesafe-sdk`) is excluded from default and
container installs and is required only for opt-in external analysis.

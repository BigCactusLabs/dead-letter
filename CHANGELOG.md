# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- Claude plugin 0.6.0 pins package 0.7.0 (`dead-letter[mcp]==0.7.0`), retains
  the `--frozen --isolated` launcher with `DEAD_LETTER_MCP_DISABLE_SKILLS=1`
  (no `UV_PROJECT_ENVIRONMENT`), and relocks `plugin/uv.lock` (dropping
  `icalendar`, `python-dateutil`, and `tzdata` from the locked runtime). Plugin
  users get the 0.7.0 MCP and core improvements: TNEF (`winmail.dat`)
  extraction, S/MIME/OpenPGP/AMP visibility, richer built-in `.ics` calendar
  summaries, 9-language reply/cleanup parity, RFC 3676 `format=flowed`
  unwrapping (with a warning for unmapped parts), native Apple Mail
  `<blockquote type="cite">` segmentation, hidden-text pre-check and
  sequential-fallback fixes, and the parity-gated MIME fast path and in-memory
  `convert_eml` output return.

### Fixed

- Gmail short-form reply attributions with a comma after the time or `AM`/`PM`
  (for example, `On Wed, Mar 16, 2016 at 12:49 AM, Foo Bar <foo@bar.example> wrote:`)
  no longer backtrack into the time group and capture `AM,` / `PM,` at the start
  of the sender name (`#460`).

## [0.7.0] - 2027-01-01

### Added

- Opt-in bounded attachment text extraction via `attachment_extractor=` on
  `convert()`, `convert_bytes()`, `convert_stream()`, `convert_to_bundle()`,
  `convert_dir()`, and `iter_convert_dir()`, backed by
  `AttachmentExtractor`, `AttachmentExtractorCommand`,
  `AttachmentExtractionBudgets`, and `frame_untrusted_attachment_text` (not
  exposed in CLI, MCP, Maildir, PST, or MBOX). Configured external commands run
  without a shell on staged `payload.bin` files in private temp directories
  under byte, count, exact nesting-depth (`AttachmentPart.embedded_depth` across
  MIME, `.msg`, TNEF, and `.pst`), stdout/char, wall/CPU/memory, and process-tree
  limits, never allowing unconstrained Python callbacks; extracted text is framed with
  line-local, chunk-safe Markdown escaping and emits
  `attachment_extraction_failed`, `attachment_extraction_timeout`,
  `attachment_extraction_budget_exceeded`, or `attachment_extraction_truncated`
  on omission or truncation. Bounded execution is not an OS filesystem/network
  sandbox unless the configured executable is wrapped in one. See
  [Attachment text extraction](docs/reference/contracts-core.md#attachment-text-extraction).
- Opt-in iterative Lexbor HTML-to-Markdown serializer prototype
  (`_lexbor_markdown.py`), selectable internally via
  `convert_html_to_markdown(..., backend="lexbor")` (no `ConvertOptions`, CLI,
  or MCP setting selects it yet; `html-to-markdown` remains the default
  backend, and unknown backend names raise `ValueError`).
- Reply history, attribution metadata, quoted-header stripping, disclaimer
  stripping, and missing-attachment heuristics now align with `forwarding.py`'s
  9-language coverage (`en`, `de`, `fr`, `es`, `nl`, `it`, `ja`, `zh-Hans`,
  `ru`), with structural anchors to prevent mid-body false positives and closed
  code-fence protection. Plain-text parts declaring `format=flowed` (including
  `delsp=yes`) are unwrapped per RFC 3676 while preserving space-stuffed literal
  `>` lines and `-- ` signature separators; unmapped flowed parts keep their
  sent text with a `format_flowed_unmapped` warning (also surfaced over MCP).
  Added regression coverage for `ISO-2022-JP`, `UTF-7` (verifying decoded
  hidden-text sanitization), `format=flowed`, and mislabeled legacy charsets.
- Calendar invitations keep more than a title and a time. Front matter has a new
  `calendar_events` list beside `calendar`, with `start`, `end`, `tzid`,
  `method`, `status`, `organizer`, `location`, the literal `rrule`,
  `attendee_count`, up to 50 `attendees` and the declared `vtimezone` of each
  event. A `DESCRIPTION` that the message body does not already show is rendered
  as escaped text in a `## Calendar event — …` section after the body; links, code
  and HTML in the event title are escaped in that heading too. All
  fields are size-capped; text that was cut adds a `calendar_text_truncated`
  warning, also over MCP. `no_calendar_summary` turns all of it off. See
  [Calendar events](docs/reference/contracts-core.md#calendar-events).
- Maildir and Maildir++ mailboxes convert with the new `convert_maildir()` and
  `iter_convert_maildir()` in `dead_letter.core`, and with `dead-letter convert`.
  The CLI now treats a directory that has `cur/` and `new/` subdirectories as a
  Maildir; pass the new `--input-format eml` to convert its `.eml` and `.emlx`
  files as before, or `--input-format maildir` to require a Maildir. Notes mirror
  the mail folders and go to `<dir>.markdown` beside the mailbox unless
  `--output` names another directory outside it. Front matter has a new
  `source_maildir` field with the folder, `cur` or `new`, flags and keywords.
  The mailbox is never changed: `--delete-eml` is refused. Symlinks are not
  followed, and compressed messages fail with `maildir_compressed_message`.
  `convert_dir()`, MCP, the framework integrations, `dead-letter watch` and
  bundles do not read Maildir. See
  [Maildir / Maildir++](docs/reference/contracts-core.md#maildir--maildir).
- Apple Mail `.emlx` and `.partial.emlx` files convert like `.eml` files in
  `convert()`, `convert_dir()`, `iter_convert_dir()`, `convert_to_bundle()`,
  `dead-letter convert` (also with `--stdout` and on directories) and
  `dead-letter diagnostics`. Directory conversions therefore now include the
  `.emlx` files they used to skip, and `--delete-eml` deletes complete ones. Front
  matter has a new `source_emlx` field with the message flags, received date,
  remote ID and original mailbox from the file's property list. A damaged
  property list is a warning; a missing, zero, non-decimal or truncated byte
  count fails with `emlx_invalid_length` or `emlx_truncated`, while a short
  positive byte count that leaves unexplained or unverified bytes outside the
  message and property list converts with `emlx_trailing_bytes` (or
  `emlx_metadata_unreadable`) and refuses destructive deletion (`--delete-eml`
  and bundle `source_handling="delete"`) with
  `delete_ambiguous_emlx_unsupported` (bundle `source_handling="move"` remains
  allowed because it preserves the original bytes). A `.partial.emlx` source
  always gets the `emlx_partial_content_missing` warning and is never moved or
  deleted (`delete_partial_emlx_unsupported`), and converting an individual
  message never follows external files in a sibling Apple Mail `Attachments`
  directory (recursive directory conversion still walks all subdirectories under
  the given root). MCP, the framework integrations, `dead-letter watch`, stdin,
  `convert_bytes()` and `convert_stream()` stay `.eml` only. See
  [Apple Mail `.emlx` files](docs/reference/contracts-core.md#apple-mail-emlx-files).
- Outlook `.msg` files convert like `.eml` files in `convert()`, `convert_dir()`,
  `iter_convert_dir()`, `convert_to_bundle()`, `dead-letter convert` (also with
  `--stdout` and on directories) and `dead-letter diagnostics`, with no new
  dependency. Directory conversions, Apple Mail stores included, therefore now
  include the `.msg` files they used to skip. HTML, HTML in RTF, plain text and RTF
  bodies, attachments, inline images, attached messages and S/MIME messages are
  read within fixed size, count and depth limits. Front matter has a new
  `source_msg` field. A damaged file fails with `msg_invalid_format`,
  `msg_truncated` or `msg_budget_exceeded`; damaged, oversized or refused parts
  are warnings. Attachments that are only paths or links are listed but never
  opened. `.msg` sources are never deleted (`delete_msg_unsupported`). MCP, the
  framework integrations, `dead-letter watch`, stdin, `convert_bytes()` and
  `convert_stream()` stay `.eml` only. See
  [Outlook `.msg` files](docs/reference/contracts-core.md#outlook-msg-files).
- Outlook TNEF parts (`winmail.dat`) of MIME messages are read, in `.eml`, `.emlx`,
  MBOX and Maildir sources, in `convert_bytes()` and over MCP, with no new
  dependency. Their files, calendars and attached messages are extracted, and the
  original part stays an attachment with its exact bytes. Their HTML, HTML in RTF,
  plain text or RTF body is shown only when the message has no visible body of its
  own. Front matter has a new `tnef` field. Parts that are damaged or over the limits
  on size, count and depth are kept and reported with `tnef_unreadable`,
  `tnef_budget_exceeded` or `tnef_part_unreadable`; files that are only paths or
  links are listed but never opened. See
  [Outlook TNEF parts](docs/reference/contracts-core.md#outlook-tnef-winmaildat-parts).
- Outlook `.pst` archives convert with the new `convert_pst()` in
  `dead_letter.core` and with `dead-letter convert archive.pst`. This needs the
  new optional native package `dead-letter-pst`, built from
  `packages/dead-letter-pst` in a source checkout; it is not on PyPI, and
  `dead-letter` itself stays pure Python with no added dependencies. The archive
  is read only in worker processes, so a message that crashes or hangs the reader
  is reported as failed and the others still convert. Notes mirror the mail
  folders, `--bundle` adds attachments, and `--pst-timeout`, `--pst-workers` and
  three `--pst-...` budgets limit the workers. Appointments, contacts and other
  items that are not mail are counted in `skipped_non_mail`. Front matter has a
  new `source_pst` field. Archives are never changed (`--delete-eml` is refused),
  and `.ost` files are refused with `ost_unsupported` by name or header. MCP, the
  framework integrations, `dead-letter watch`, `--stdout` and directory runs do
  not read `.pst`. See
  [Outlook `.pst` archives](docs/reference/contracts-core.md#outlook-pst-archives).
- `dead-letter convert` and `convert_mbox()` accept an Apple Mail `.mbox` export
  package (including a symlink named `*.mbox` to one), the directory that
  **Export Mailbox** writes, with bundles, workers, resume and reports as for a
  flat `.mbox`. Records name the package in `source_mbox.archive` and carry
  `source_mbox.package: apple_mail`; the default output is `<Name>.markdown`
  beside the package. The inner `mbox` must be a regular file
  (`apple_mail_unsafe_package`) and is checked for replacement between
  classification and conversion. An Apple Mail store of `.emlx` files named
  `*.mbox` (or reached through a `*.mbox` symlink) converts in directory mode;
  it requires `--output` outside it (`apple_mail_output_required`,
  `apple_mail_output_inside_source`) and refuses `--delete-eml`. A directory
  with both layouts is refused (`apple_mail_ambiguous`), an unreadable
  directory inside one fails with `input_unusable`, and any other directory
  named `*.mbox` converts `.eml` files as an ordinary directory instead of
  failing. MCP `convert_mbox` still accepts flat `.mbox` files only. See
  [Apple Mail `.mbox` directories](docs/reference/contracts-cli.md#apple-mail-mbox-directories).
- `dead_letter.integrations` provides adapters for three frameworks, with no new
  core dependency: `DeadLetterConverter` for MarkItDown (also discovered through
  a `markitdown.plugin` entry point when MarkItDown plugins are enabled),
  `DeadLetterLoader` and `DeadLetterBlobParser` for LangChain, and
  `DeadLetterReader` for LlamaIndex. All three use the `ConvertOptions()`
  defaults; the LangChain and LlamaIndex adapters emit flat adapter-generated
  metadata marking email content as untrusted, derive document IDs from content
  rather than `Message-ID`, and stream local `.mbox` files. The MarkItDown
  converter returns Markdown and title on success and, by default, a
  zero-content YAML failure stub when a conversion fails (or a `.eml` input
  starts with an MBOX postmark), because MarkItDown would otherwise fall back
  to the raw MIME text. See [Framework integrations](docs/reference/integrations.md).
- `--mbox-workers N|auto` and the `workers` parameter of `convert_mbox()` and
  `convert_mbox_archive()` run up to 32 timed message workers at once (`auto`: at
  most 4). Values above `1` and `auto` require `--mbox-timeout` /
  `timeout_seconds`; the default stays one worker (`1` remains accepted without
  a timeout and stays in-process). Every message still gets its own fresh process, and output bytes,
  errors and result order match a one-worker import, also with `--mbox-resume`,
  where the count may change between runs. Timeouts and resource budgets apply per
  worker, so memory and temporary space grow with the count. Reports record it in
  `mbox_options.workers`. See
  [Parallel workers](docs/reference/mbox-workers.md#parallel-workers).
- S/MIME, OpenPGP/MIME and AMP for Email parts are now recognized and reported in
  new front matter fields, `security` and `amp`. Opaque S/MIME signatures
  (`smime.p7m`) show the message inside them instead of an empty body. Encrypted
  and compressed content is replaced by a visible notice, next to any cleartext in
  the message. When the original bytes are recoverable, the notice names the
  attachment holding them. Detached signatures sent as `smime.p7m`, incomplete
  packages, missing `protocol` parameters, and such parts behind a closing or
  non-ASCII boundary are reported too, never shown as text. Messages
  with a notice get `confidence="low"`, `state="review_recommended"` and one of the new warnings
  `encrypted_body_unreadable`, `smime_opaque_unreadable`,
  `smime_compressed_unreadable`, `inline_pgp_encrypted` and
  `amp_only_no_static_fallback`. Signatures are never verified, and nothing is
  decrypted or decompressed. See
  [Signed, encrypted and AMP messages](docs/reference/contracts-core.md#signed-encrypted-and-amp-messages).

### Fixed

- Apple Mail and iOS Mail `<blockquote type="cite">` replies and forwards
  (including macOS single-blockquote forwards and iOS split
  marker + header-blockquote + body-blockquote forwards across all 9 supported
  languages) are now segmented natively in `html_conversation.py` with
  `client_hint="apple_mail"`, preserving forwarded bodies in default `latest`
  mode without outer `> ` quoting and keeping interleaved inline answers and
  unattributed blockquotes intact.
- Calendar text folded inside a multi-byte character no longer shows U+FFFD
  replacement characters.
- A calendar part with a stray line, several `VCALENDAR` objects or a missing
  `END:VCALENDAR` keeps its complete events instead of losing all of them.
- A `multipart/alternative` beside other body parts no longer loses its text
  when its HTML branch is blank, hidden or otherwise shows nothing. Its
  `text/plain` alternative is rendered at its place in MIME order, with
  `confidence="low"`, `state="review_recommended"` and the
  `empty_visible_html_plain_text_fallback` warning, also inside attached
  messages. A visible plain part is no longer left out because a hidden HTML
  part repeats it. Such consecutive parts are now filtered one by one, so an
  unclosed comment or hidden container in one part cannot swallow the next, and
  hidden characters of a plain part are counted once. Parts joined as plain text
  after such a replacement are one blank line apart. `ParsedEmail` has a new
  `sequential_body_segments` field holding these parts as sent.
- Outer `Content-ID` hidden-character cleaning and collision detection now run
  before stripped signature-image attachment exclusion so a stripped signature
  attachment cannot mask an ambiguous cleaned `Content-ID` collision with
  another outer part.
- Hidden-text HTML pre-check (`may_contain_hidden_html`) now detects negative
  later components in `margin` shorthand declarations (for example
  `margin: 0 -9999px` or `margin: 0 calc(...)`), overlapping color declarations
  preceded by a decoy `color:` token or attribute, and non-ASCII whitespace such
  as `U+00A0` before unquoted legacy HTML color attributes, closing three
  hidden-text stripping bypasses while preserving linear-time bounds.
- Claude plugin 0.5.1 (pinning `dead-letter[mcp]==0.6.0`) removes
  `UV_PROJECT_ENVIRONMENT` from `plugin/.mcp.json` and restores
  `uv run --frozen --isolated --project ${CLAUDE_PLUGIN_ROOT} dead-letter-mcp`
  (keeping `DEAD_LETTER_MCP_DISABLE_SKILLS=1`), fixing Cowork / Claude Desktop
  MCP server connection failures caused by Claude Desktop's
  `PluginMcpHostConfig` rejecting `UV_PROJECT_ENVIRONMENT` as a reserved
  variable name.

### Changed

- Parity-gated clean-message stdlib fast path in `mime.py` and `mbox_import.py`
  skips duplicate `mail-parser` parses on clean MIME messages (including
  unnamed `text/calendar` invites without `Content-ID`, interior spaces in
  quoted RFC 2046 boundaries, and parentheses inside quoted `Content-Type`
  parameter values) and Gmail Takeout headers while falling back to
  `mail-parser` for defects, RFC comments, non-standard charsets/encodings,
  security wrappers, embedded messages, or ambiguous headers, backed by
  differential parity tests (`tests/core/test_mime_parity.py`); `mail-parser`
  remains a core dependency pending real-mail corpus validation.
- Resumable MBOX imports (`mbox_resume.py`) now use SQLite `WAL` mode with
  `PRAGMA locking_mode=EXCLUSIVE` and `PRAGMA synchronous=FULL` (falling back to
  `DELETE` + `EXTRA` if WAL is unavailable), eliminating `-shm` creation and
  multi-connection WAL-reset races while cutting `resume_journal` wall time
  nearly in half on fresh imports. Pre-open `lstat`/junction checks reject
  linked `-wal`/`-shm` sidecars, contract mismatches are refused without
  mutating the journal or `-wal`, and abnormal exits / `SQLITE_FULL` / `ENOSPC`
  preserve `-wal` for clean recovery via `SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE`.
  See [Resumable MBOX imports](docs/reference/mbox-resume.md#journal-durability).
- Added an independent read-only `pst` CI job in `.github/workflows/ci.yml`
  backed by `scripts/smoke_pst_package.py` to run locked Rust tests, build the
  optional `dead-letter-pst` wheel with pinned `maturin==1.17.3`, and smoke-test
  it in an isolated temporary venv.
- Calendar parts are read by a bounded built-in RFC 5545 and RFC 6868 parser.
  The `icalendar` dependency is gone, and with it `python-dateutil`, `tzdata`
  and, for the core package, `typing-extensions`.
- An event time with a `TZID` is written as its wall-clock time with the zone
  name, as in `Planning (2026-03-06T14:00:00 -> 2026-03-06T15:00:00
  [Europe/Berlin])`, instead of with a computed offset that a `VTIMEZONE` in the
  mail could change. UTC times, dates and floating times are unchanged.
- The limit of 250 calendar events now applies to a message, not to each of its
  calendar parts.
- With hidden-text stripping, invisible characters are now also removed from and
  counted in the calendar properties that are newly extracted.
- `text/x-amp-html` is always kept as an attachment, `amp-message.amp.html` when
  unnamed, and never shown as the body. It used to be dropped beside a static body
  and shown as source text without one. Unnamed signatures and OpenPGP/MIME parts
  are named `smime.p7s`, `smime.p7m`, `signature.asc`, `signature.bin`,
  `pgp-version.txt` and `encrypted.asc` instead of `attachment-N.bin`. A multipart
  that holds such parts and cannot be split is kept as `unreadable-part.txt`
  instead of being shown as source text.
- Performance optimizations across MBOX and MIME processing (no public API or
  output-format changes): chunked body framing and replay in `_frame_mbox`,
  doubling-window header splitting and single-pass strict base64 validation in
  `_mime_stub`, literal-triggered hidden-text pre-checking (also closing a
  quadratic `inset-` repetition slowdown), and deferred HTML,
  hidden-text, and parent-isolation imports in fresh MBOX workers and plain-text
  conversions.
- The `embed_inline_images` eligibility check rejects an oversized or mislabeled
  image sent as strictly valid base64 without decoding it in full beyond the
  signature prefix, and bundle conversion reuses the decoded attachment bytes of
  named inline images there instead of decoding them again. Embedded output,
  skip reasons and attachment bytes are unchanged.
- MCP `convert_eml` with `output_path` returns the rendered Markdown directly
  from memory instead of reading the written output file back from disk,
  removing the redundant disk read and write-to-read race window.
- Claude plugin 0.5.0 pins package 0.6.0 (`dead-letter[mcp]==0.6.0`), moves its
  persistent launcher environment to `${CLAUDE_PLUGIN_DATA}/venv-0.5.0`,
  relocks `plugin/uv.lock`, and updates `plugin/README.md` to document
  automatic start-up cleanup of eligible older plugin environments. Plugin
  users get the 0.6.0 security fixes (inline-image `cid:` hardening,
  empty-visible-HTML fallback warnings, SVG/MathML hidden-text escaping,
  `idna>=3.14`, `html-to-markdown>=4.2.1`, `mail-parser>=4.19.0`), the
  `dead-letter[mcp]` runtime split, and the 0.6.0 MIME/performance
  improvements.

## [0.6.0] - 2026-12-30

### Added

- Python `convert_bytes()` and `convert_stream()` convert one message in memory.
  They never open, stat, create or delete a message, output or temporary file;
  the Python runtime can still load its own data, such as codecs or `zoneinfo`.
  They return a `ConversionOutput` with the Markdown, structured `metadata`
  (addresses, date, message IDs, Gmail labels), diagnostics and, on request,
  attachment bytes. Input is limited to 64 MiB by default. A message that cannot be converted returns an `error_code` instead of
  raising. Address and message-ID lists are bounded; a longer one adds a
  `metadata_truncated` warning. A malformed or ambiguous address keeps its text
  as `name` and never gives an `address`. Encoded words labeled `punycode`, `idna`
  or `undefined` are read as UTF-8, as in the subject.
- `ConvertOptions.from_preset()` applies the presets of the CLI and MCP server in
  Python, with strictly typed overrides.
- `iter_convert_dir()` yields the results of `convert_dir()` one file at a time.
  Stopping early leaves the remaining files untouched. The directory is listed at
  the call, which also reads the first 4 bytes of each `._*.eml` file. A file
  replaced since then is neither read nor deleted. On a filesystem without inode
  numbers only a changed path is noticed, so `delete_eml=True` is refused there.
  As in `convert()`, the check before a deletion and the deletion are not atomic.
- `dead-letter convert - --stdout` reads one `.eml` message from stdin. MBOX and
  archive data on stdin is refused after a check of its signature or of a first
  `From ` line of up to 64 KiB, and `-` without `--stdout` exits `2`.
- `dead-letter watch <input_dir> --output <output_dir>` converts `.eml` files as
  they arrive in a directory, as flat Markdown or, with `--bundle`, as
  Cabinet-style bundles. It takes the presets and content flags of `convert`.
  Sources stay in place unless `--delete-eml` or `--source-handling move` is
  given, each file is verified against its admitted version before reading or
  removal, and `--output` is pinned at startup without following symlinks.
  `--json` streams one JSON object per event. It needs
  `pip install 'dead-letter[cli]'` (`watchfiles`).

### Removed

- **Breaking:** the local web UI and its HTTP API, with the `dead-letter-ui`
  command, the `[ui]` extra, the packaged `frontend/` assets and the macOS UI
  launcher scripts. Use `dead-letter watch` for a watched folder, and
  `dead-letter convert` for files and `.mbox` or Takeout archives.
- **Breaking:** the experimental BYOK semantic analysis: the
  `dead_letter.analysis` package (`src/dead_letter/analysis/`), the
  `dead-letter analyze` command, the `[typesafe]` extra with its `typesafe-sdk`
  dependency, `src/dead_letter/core/snapshot.py` with `read_snapshot()`, and the
  `benchmarks/analysis_eval/` corpus and harness. Invoking `dead-letter analyze`
  now exits `2` with a fixed migration message without echoing arguments (use
  `dead-letter ./analyze` or `dead-letter convert analyze` for a literal path
  named `analyze`). To analyze mail downstream, pass the Markdown and metadata
  of `convert_bytes()`, or the output of `dead-letter convert - --stdout`, to
  your own pipeline. The old code stays in tag
  [`v0.5.0`](https://github.com/BigCactusLabs/dead-letter/tree/v0.5.0).

### Security

- Tighten `embed_inline_images=True` `data:` URI rewriting across both `img`
  and `a` `cid:` targets to outer-scope parts matching an explicit raster-image
  allowlist (`image/png`, `image/jpeg`, `image/gif`, `image/webp`) with leading
  magic-byte consistency checks, exact-first RFC 2392 resolution,
  duplicate/ambiguous Content-ID rejection, attached-message CID isolation,
  collision-hardened destination tagging, and per-image (2 MiB), cumulative
  (4 MiB), per-CID repeat (16), and total occurrence (64) output budgets
  (scoped to surviving zones in `latest` mode). Disallowed active types (such
  as `image/svg+xml`, `text/html`, and `application/*`), spoofed payloads,
  ambiguous CIDs, and over-budget references keep their `cid:` references
  unchanged without altering recoverable attachment bytes and emit
  `inline_image_embed_skipped` warnings (redacted to fixed text in MCP
  diagnostics).
- Eliminate silent empty-HTML to `text/plain` substitution across top-level,
  nested `multipart/alternative`, multi-HTML-alternative, and attached
  `message/rfc822` sections: when a selected HTML body produces no visible
  Markdown (blank/whitespace HTML or HTML whose content was entirely hidden or
  stripped) and falls back to a `text/plain` alternative, conversion preserves
  fallback compatibility while recording `confidence="low"`
  (`state="review_recommended"`), `fallback_used="empty_visible_html_plain_text_fallback"`,
  and `empty_visible_html_plain_text_fallback` (or
  `attached_message_empty_visible_html_plain_text_fallback` for attached
  messages) across core, CLI, and redacted MCP diagnostics.
- Removing a tracking pixel, a signature image or hidden text no longer turns
  escaped text inside an SVG or MathML `<style>`, `<script>` or similar element,
  which no mail client shows, into visible links and images in the Markdown.
- Raise the minimum `idna` runtime dependency floor from `>=3.10` to `>=3.14`
  (closing `CVE-2026-45409`) and include `idna` in the MBOX resume engine
  fingerprint.
- Raise the minimum `html-to-markdown` runtime dependency floor to `>=4.2.1,<5.0`
  (fixing `GHSA-cj6q-7rch-8p8w` and escaping newline-prefixed Markdown block
  markers such as `#`, `-`, `1.`, and `>` inside HTML paragraphs).

### Changed

- **Breaking:** move `mcp` (`mcp[skills]>=2.4,<3`) and `anyio>=4.10` out of
  core dependencies into the optional `dead-letter[mcp]` extra, dropping the
  MCP SDK and its transitive dependency stack (25+ packages) from bare
  `pip install dead-letter` installs. The `dead-letter-mcp` console script now
  routes through a lightweight launcher (`dead_letter.backend.mcp_cli:main`)
  that prints a concise stderr install hint and exits `1` when `[mcp]` is
  absent (or names the missing submodule on a broken/incompatible MCP install)
  without masking unrelated import errors. `dead-letter doctor` now reports
  `mcp_extras` separately (gated on `mcp` first so `dead-letter[cli]` installs
  that pull in `anyio` via `watchfiles` report `skip` rather than `err`, while
  also checking `mcp.server.mcpserver` so an incompatible `mcp` 1.x install is
  reported as `err`). MCPB, Docker, MCP Registry (`server.json`), local
  Homebrew preparation/verification (`0.6.0+`), and future Claude plugin
  releases that pin package `0.6.0+` request `dead-letter[mcp]`.
- **Breaking:** cleanup is on by default everywhere. `strip_signatures`,
  `strip_tracking_pixels` and `strip_signature_images` now default to `True` in
  `ConvertOptions` (and in `BARE_FLAGS`), as `strip_hidden_text` already did, so
  Python calls and `dead-letter convert`, `watch` and `diagnostics` without
  `--preset` give the output of the `default` preset, which MCP already used.
  `ConvertOptions() == ConvertOptions.from_preset("default")`. To keep
  signatures, tracking pixels and signature images as before, pass
  `--no-strip-signatures --no-strip-tracking-pixels --no-strip-signature-images`,
  or set the three `ConvertOptions` fields to `False`. Do not use `--preset raw`
  for this: it also turns off the hidden-text defence. A `--mbox-resume` journal
  written by an earlier version is refused with `mbox_resume_mismatch`; start
  such an import again in a new output directory.
- The `default`, `clean`, `verbose` and `raw` presets now name every
  preset-controlled flag instead of inheriting some from the bare defaults; what
  each preset does is unchanged. HTML recovery (`allow_fallback_on_html_error`,
  `allow_html_repair_on_panic`) is a separate policy that no preset sets: opt-in
  in Python and the CLI, always on in MCP.
- Inline images are no longer lost silently when the source is deleted.
  `convert_to_bundle(..., source_handling="delete")` still strips an inline
  signature image from `message.md` but keeps its file in `attachments/`;
  `attachment_discarded_with_source_deleted` now means a payload could not be
  recovered. Flat conversion with `delete_eml=True` and
  `embed_inline_images=True` (`--delete-eml --embed-inline-images`) exempts
  `cid:` images from signature-image stripping, so they are embedded. Remote
  logos, tracking pixels and hidden text are stripped as before, and a dry run
  previews the same result.
- **Breaking:** `watch` is now a CLI subcommand: to convert a path with that
  exact name, use `dead-letter ./watch` or `dead-letter convert watch`.
- `dead-letter doctor` checks only the Python version, core dependencies, and
  the `cli` and `mcp` extras. The checks of the UI extra, of the saved Inbox
  and Cabinet paths, and of the experimental analysis setup are gone.
- Replace emit-only `pyyaml` in `dead_letter.core.render` with a built-in
  recursive YAML 1.2 block emitter (`dead_letter.core._yaml`) and remove
  `pyyaml` from core dependencies, `dead-letter doctor`, and the MBOX resume
  engine fingerprint (reducing bare core installs to 6 direct dependencies,
  9–10 installed packages total depending on Python version, and dropping
  LibYAML from core; `pyyaml` remains available to Skills-over-MCP via
  `mcp[skills]` in `dead-letter[mcp]` and in `[dev]`). Ambiguous YAML 1.1 and
  YAML 1.2 scalars (including scientific notation such as `1e3` and `3900e128`
  and booleans/nulls/timestamps) are quoted consistently, keys past 1,000 UTF-8
  bytes use explicit `? key` syntax, non-BMP UTF-8 stays unescaped, and all
  control characters, lone surrogates, BOM, and `splitlines()` line breaks are
  escaped in double-quoted scalars.
- Inline the remaining reply-splitting primitives from `mail-parser-reply` into
  `dead_letter.core.text_conversation` and remove `mail-parser-reply` from the
  runtime dependencies, MBOX resume engine fingerprint, `dead-letter doctor`, and
  CLI JSON log suppression. All Outlook underscore/dash dividers are now
  normalized consistently (removing upstream's accidental 8-divider cap and
  Python 3.14 `DeprecationWarning`).
- Claude plugin 0.4.18 pins package 0.5.0 (`dead-letter==0.5.0`), moves its
  persistent launcher environment to `${CLAUDE_PLUGIN_DATA}/venv-0.4.18`, sets
  `DEAD_LETTER_MCP_DISABLE_SKILLS=1` so the plugin's own `dead-letter-context`
  skill remains authoritative, and relocks `plugin/uv.lock`. Plugin users get
  automatic pruning of older plugin environments at MCP server start,
  `convert_mbox` cancellation/progress, redacted MCP diagnostics, and the
  0.5.0 MIME, hidden-text, and Markdown-escaping fixes.
- Speed up MIME conversion, bundle extraction, and MBOX streaming by bounding
  a cache on repeated `Content-Type` / `Content-Disposition` /
  `Content-Transfer-Encoding` header parses in `MAIL_POLICY`, skipping
  throwaway `Message` construction in filename extraction when headers lack
  filename parameters, caching the `mail-parser` template policy, pre-stubbing
  verified large binary base64 attachment payloads in both Markdown and bundle
  modes (restoring exact attachment bytes from raw spans when requested), and
  avoiding redundant `Path.resolve()` calls per message.
- Raise the `mail-parser` minimum version to `>=4.19.0`, picking up fixes for
  comments in `Content-Transfer-Encoding` (`GHSA-q694-pvcf-885p`) and
  `Content-Type` (`GHSA-8fcv-4xh6-pph7`), multi-uuencode attachment recovery,
  and un-normalized body text decoding.
- Cap parsed calendar events at `250` per part and summaries at `500`
  characters.
- Add `"schema_version": 1` and canonical JSON serialization (`sort_keys`,
  ASCII-safe, `allow_nan=False`) to `dead-letter doctor --json`, and defer MCP
  server construction in `dead_letter.backend.mcp_server` until first access.
- Harden CI and release supply chain: monitor `plugin/uv.lock` in Dependabot,
  audit exported root and plugin lockfiles with pinned `pip-audit` in
  `dependency-refresh.yml`, forward `--exclude-newer` from `release.yml` into
  `scripts/build_mcpb.py`, and add `docs/reference/enterprise-security.md`.

### Fixed

- Close the temp file descriptor cleanly if `os.fdopen` fails while finalizing
  a streaming MBOX report.
- Make `dead_letter.backend.filesystem.is_link()` use `os.path.islink()` and
  `os.path.isjunction()` so Python 3.12 matches 3.14+ and returns `False` when
  an ancestor directory is unsearchable instead of raising `PermissionError`
  during `dead-letter watch` output-containment checks.
- Hidden-text, terminal-safety, and filename hardening: strip ANSI escape
  sequences (CSI/OSC/DCS/8-bit C1) and dangerous C0/DEL/C1 controls (preserving
  tabs, newlines, and `\x85` NEL), strip zero-area CSS Shapes 1
  `clip-path: xywh(...)` and `rect(...)`, fully transparent gradient
  `mask` / `mask-image` / `-webkit-mask*` layers, off-screen `transform`
  translations and negative margins, full-coverage solid uniform gradients,
  unambiguous CSS Color 5 `light-dark()` / `color-mix()`, and
  invisible/variation-selector smuggling characters in attachment filenames
  (while preserving emoji ZWJ, emoji VS16, Persian ZWNJ, and soft hyphens).
- Terminal safety and watch-state bounds: sanitize non-JSON `mbox_cli` stderr
  output and LRU-cap `WatchManager._recent_paths`.

## [0.5.0] - 2026-12-25

### Added

- Serve the portable `skills/dead-letter/SKILL.md` directly from the stdio MCP
  server via the MCP Skills extension (`io.modelcontextprotocol/skills`,
  `mcp>=2.4,<3`) with byte-for-byte SHA-256 parity across editable checkouts,
  wheels, sdists, and container builds (#420). Set
  `DEAD_LETTER_MCP_DISABLE_SKILLS=1` to advertise tools only; the Claude plugin
  sets this opt-out in `plugin/.mcp.json` so its own `dead-letter-context`
  skill remains authoritative in the next plugin release.
- `dead-letter --version` prints the installed version and exits `0`.
- `dead-letter convert --preset {default,clean,verbose,raw}` applies the same
  flag bundles as the MCP server. `--preset default` strips more than the bare
  CLI, whose defaults are unchanged, and HTML recovery stays opt-in.
- `dead-letter convert --json` prints one JSON result to stdout for `.eml`,
  directory, `.mbox` and archive input, or one JSON error to stderr (when an
  interrupted `.mbox` run also fails to write `--report`, both streams are
  written: Ctrl-C exits `1`, while SIGTERM and SIGHUP still terminate with that
  signal). Failures carry an `error_code`, never raw error text. An interrupted
  `.mbox` import still prints its result, also on SIGTERM and SIGHUP.
- `dead-letter convert <file.eml> --stdout` writes the Markdown to stdout as
  UTF-8, whatever the locale, without creating any file. Combining it with
  `--output`, `--delete-eml`, `--report`, `--dry-run`, `--json` or an MBOX option
  exits `2`.
- `dead-letter diagnostics <file.eml>` prints the quality diagnostics of one
  message without writing any file. It takes the same presets and content flags
  as `convert`; `--json` prints the full local diagnostics.
- When `dead-letter-mcp` runs from the Claude plugin's per-version environment
  (`plugins/data/<plugin id>/venv-N.N.N`), it removes environments that earlier
  plugin versions left beside it, about 65 MB each. It keeps any that a process
  is using, that changed in the last 24 hours, or that it cannot check. Each
  one is renamed, on macOS and Linux checked again for a process that started
  meanwhile (and then put back), and marked before it is deleted; a later start
  finishes an interrupted removal only if it finds that marker. Source mail is
  never touched, and other installs are unaffected. Plugin users get this with
  the first plugin release that pins a package containing it.

### Changed

- `import dead_letter`, `import dead_letter.core`, and CLI startup no longer load
  the conversion pipeline and its parsers; public exports load on first use, so
  `dead-letter --help` and `--version` start faster.
- `dead-letter convert --help` groups its options and ends with examples.
- The preset-controlled `dead-letter convert` flags now have `--no-` forms, such
  as `--no-strip-signatures`, that override `--preset`. The CLI and the MCP
  server read one preset table, `dead_letter.core.presets`.
- Ctrl-C during an `.eml` or directory conversion prints one line and exits
  `130` instead of showing a traceback.
- The CLI no longer accepts abbreviated options: write `--delete-eml`, not
  `--del`. Abbreviations are rejected with exit `2` during normal argument
  parsing.
- `diagnostics` is now a CLI subcommand: to convert a path with that exact name,
  use `dead-letter ./diagnostics` or `dead-letter convert diagnostics`.
- MCP `convert_eml` without `output_path` renders in memory and no longer
  creates a temporary directory or file.
- MCP tools now register with `structured_output=False` so tool calls return a
  single text content block without advertising `outputSchema` or duplicating
  payloads in `structuredContent`.
- MCP `convert_eml_to_bundle` now constrains `source_handling` to
  `Literal["copy"]` in its input schema (rejecting `"move"` and `"delete"` at
  wire validation while retaining the direct-call runtime guard) and points
  callers to the Python API for move/delete modes.
- MCP `convert_mbox` now stops when the client cancels the call or disconnects.
  It stops between records, keeps the files already written, and writes a
  partial report with `job.status` `"cancelled"` (none in a dry run or before
  the first message). Blocked I/O and the parsing of one message are not
  interrupted.
- MCP `convert_mbox` sends throttled progress notifications, with only the
  number of messages processed, to clients that request them.
- `anyio>=4.10` is now a direct core dependency (it was already installed
  through `mcp`), and `dead-letter doctor` checks it.
- Claude plugin 0.4.17 pins package 0.4.21 (`dead-letter==0.4.21`), moves its
  persistent launcher environment to `${CLAUDE_PLUGIN_DATA}/venv-0.4.17`, and
  relocks `plugin/uv.lock`. Plugin users get the 0.4.20–0.4.21 hidden-text,
  MIME, header, calendar, and output-naming fixes plus refreshed dependencies.
- The package metadata now lists Python 3.14 and 3.15 next to 3.12; CI tests all
  three. The requirement is unchanged: Python 3.12 or later.

### Fixed

- Preserve unnamed parts recovered after a closing MIME boundary or behind a
  boundary clash—including binary attachments, calendars, unnamed `text/*`
  parts, nested multiparts, isolated `message/*` parts, and divergent parser
  readings—instead of silently dropping them (#418), while keeping
  `multipart/digest` text isolated from the outer body and avoiding unnecessary
  payload decodes in names-only mode.
- Redact MCP diagnostics returned by `get_diagnostics` and
  `convert_eml_to_bundle`: map warning codes to fixed, reviewed messages (with a
  generic `diagnostic_warning` fallback for unknown codes) and omit
  `stripped_images[].reference` so parser exceptions, attachment filenames, and
  tracking URLs do not leak through MCP diagnostic fields. Core and HTTP API
  diagnostics are unchanged.
- Run MCP `get_diagnostics` in dry-run mode without creating temporary
  directories or writing files to disk.
- Preflight `output_path` in MCP `convert_eml` and `bundle_root` in
  `convert_eml_to_bundle` before reading the source `.eml`: reject empty paths,
  expand `~`, validate destination directories up front, and pass the raw
  `output_path` string to core so trailing path separators preserve directory
  intent (for example, `notes.md/`).
- Fix `dead-letter doctor` reporting a false `ui_extras` error on base installs
  where `mcp` pulls in `uvicorn` without `fastapi`, and add missing `idna` and
  `mcp` core dependency probes.
- Remove more HTML text that readers never see (#403): elements a client does not
  render (closed `dialog`, `datalist`, `noembed`, `noframes`, `iframe`, ruby
  fallback), `content-visibility`, `filter:opacity()`, `zoom`, small scales and
  flattening matrices, relative and `inset` offsets, zero-radius `clip-path`
  shapes, 1px clip boxes, and `-webkit-text-fill-color`. Style sheets now follow
  `@layer` order, `revert-layer`, and `@media not print`. New reason labels are
  `html_not_rendered`, `css_transform_scale_low`, and
  `css_content_visibility_hidden`.
- Keep visible text that was removed before: text painted by a clipped
  background, a stroke, or a shadow, links and `<mark>` with client colours,
  positioned content outside a zero-size clip box, and boxes opened by a minimum
  size or by right or bottom padding.
- Hidden links no longer reach the Markdown through their `title` or address, and
  hidden images and link titles count in `stripped_hidden_text` for every reason.
- Escape HTML and plain-text content that spells Markdown image syntax (such as
  `![alt](url)` or `!` directly before a link) so literal text never renders as
  an image across CommonMark and GFM readers, while keeping ordinary emphasis,
  code spans, bare URLs, and real links and images intact.
- On Python 3.14, calling the CLI (`dead_letter.backend.cli.main()`) while
  `sys.stdout` is a closed stream no longer raises `ValueError` before the
  arguments are read, so conversions run and errors are reported as on Python
  3.12 (#429). `--help` and `--version` then print to stderr on every Python.
  The `dead-letter` command started with stdout closed was not affected.
- `dead-letter doctor` and `dead-letter analyze` report a stdout that is missing,
  closed or cannot be written as one stderr error and exit `1`, instead of a
  traceback or a silent success. `analyze` checks for a missing or closed stdout
  before it reads email or contacts the provider, so no billed result is lost
  that way; this also applies with `--output` and `--output-dir`.
- Ctrl-C, SIGTERM or SIGHUP during a `--mbox-timeout` import no longer
  occasionally hangs the command for good, or ends it before it has stopped the
  message worker (macOS and Linux).
- On macOS, a file uploaded in the web UI while Watch is running on the Inbox is
  no longer occasionally submitted a second time by Watch. macOS could report the
  upload's temporary `.part` name for the finished file, so Watch did not
  recognize it. Hard links to one file in a watched folder are now also told
  apart.
- Rewrite and strip `cid:` destinations only on real `<img>` and `<a>` elements
  (preserving titles), leaving literal `cid:` text, alt text, titles, code, and
  non-`cid:` URLs unchanged.

## [0.4.21] - 2026-12-22

### Fixed

- Refresh cached PyPI metadata for `dead-letter` when locking MCPB bundles and
  running PyPI container parity checks so transient index propagation retries do
  not reuse stale local `uv` caches, and ignore cosmetic JSON Schema `title`
  differences between locked and freshly resolved `mcp` 2.x SDK releases during
  container tool-schema verification.

## [0.4.20] - 2026-12-22

### Added

- `strip_hidden_text` removes additional invisible CSS and Unicode
  prompt-injection carriers while keeping visible text and sanctioned scripts
  intact: low effective opacity (`<= 0.05`, including compounded ancestor
  opacity), off-screen `position:absolute|fixed` (`left`/`top <= -1000px`),
  zero-axis `transform:scale(0)` / `scale` on transformable boxes, unsanctioned
  Unicode variation selectors (using checked-in Unicode 18.0 and IVD 2026-08-03
  tables), default-ignorable invisible format controls (preserving single
  valid script/emoji joiners, word-final joiners after a virama or a
  dual-joining letter, and single `U+200B` in Thai/Lao/Khmer/Myanmar),
  interlinear annotations, and bidi overrides (downgraded to embeddings in
  bodies and removed in headers/identifiers) (#389).

### Changed

- Claude plugin 0.4.16 pins package 0.4.13 (`dead-letter==0.4.13`), moves its
  persistent launcher environment to `${CLAUDE_PLUGIN_DATA}/venv-0.4.16`, and
  relocks `plugin/uv.lock`. Plugin users get the 0.4.13 reply/forward and
  MIME conversion improvements, refreshed dependencies, and Markdown/HTML/MBOX
  security hardening fixes.
- A bold Outlook or Windows Mail reply header without a separator now needs a
  To or Subject field after its From and Sent/Date pair. Receipts with just
  the pair stay in the current message (#373).
- `idna>=3.10` is now a direct runtime dependency (previously only
  transitive); the Unicode pass uses it to validate link hosts with UTS #46
  rules (#389).

### Fixed

- Decode message subjects once from the wire, preserving literal encoded words
  and malformed base64 subjects instead of dropping their text (#400).
- `strip_signature_images` and `strip_tracking_pixels` (on in the MCP
  `default` and `clean` presets) now omit an inline image only when the filter
  strips an image that references it. A photo sent inline beside a plain-text
  body is no longer dropped from bundles, and `convert` and `convert_to_bundle`
  list the same attachments (#400).
- Match `cid:` references to Content-IDs with the scheme in any letter case and
  after `%` decoding (RFC 2392): `CID:photo@phone` and `cid:photo%40phone` keep
  their images under the strip options, embed with `embed_inline_images`, and
  are stripped like `cid:` when they sit in a signature (#400).
- Calendar summaries decode each part with its declared `charset` (UTF-8 when
  it is missing or unknown) instead of always UTF-8, so a Latin-1 or UTF-16
  invite keeps its text, and an event with repeated `SUMMARY` lines shows the
  first instead of a Python list (#400).
- Render `<`, `>` and `&` once in structured reply and forward headings from HTML
  email, as latest mode does; `Budget <draft>` no longer shows as `Budget &lt;draft>`.
- Isolate delivery, disposition and feedback reports (`message/delivery-status`,
  `message/global-delivery-status`, `message/disposition-notification`,
  `message/global-disposition-notification`, `message/feedback-report`),
  returned headers (`text/rfc822-headers`, `message/global-headers`),
  `message/partial`, `message/external-body` and other `message/*` parts from
  the outer body text. Preserve their decoded wire bytes as attachments with
  descriptive `.txt` default names, and render delivery, disposition and
  feedback reports as bounded fenced field sections in MIME order alongside
  attached messages (#381).
- Register Watch directories under their OS-canonical spelling (`F_GETPATH` on
  macOS, `realpath` elsewhere) while keeping the user-chosen spelling in
  `WatchStatus.path`, and key Watch filters, upload reservations, and dedupe
  entries by canonical identity so case, NFD, and `/System/Volumes/Data` root
  aliases receive live events and suppress `/api/import` uploads without
  duplicate jobs (#382).
- Unwrap watcher `ExceptionGroup` failures to their leaf exception in Watch
  status and report permission errors (including forced-polling scan failures)
  with `code="watch_permission_denied"` naming the unreadable path (#382).
- Classify unusable saved workflow settings files with fixed codes
  (`settings_unreadable`, `settings_malformed`, `settings_rejected`,
  `settings_folder_missing`), log one non-leaking warning per failed load,
  expose optional `load_error` on `GET /api/settings`, and show the reason in
  the setup dialog (#382).
- Guarantee terminal status, `#377` report/status agreement, in-flight
  conversion draining, `_batch-*` cleanup, and cancellation re-raise when an
  EML job runner task is cancelled, and settle EML tasks that exit without
  committing (#382).
- `strip_hidden_text` now keeps RGI emoji subdivision flags (England,
  Scotland, Wales) intact instead of removing their tag characters (#389).
- Use the shortened analysis attempts directory on Windows extended paths
  when an oversized component reports error 123 (#393).
- Long analysis output names that fall back to `.dl-<sha256>.attempts` now
  canonicalize the hashed basename according to the destination volume's case
  and Unicode normalization rules, so alternate spellings of one output file
  share one attempts directory (#384). Existing `.dl-<sha256>.attempts`
  directories from 0.4.13 for affected uppercase or decomposed names are left
  untouched on disk and are not merged.
- Reject negative and non-finite `--alias-max-age` values in analysis dry runs
  and stdout mode, consistent with sidecar and directory analysis (#384).
- Timeout-only MBOX workers now launch as a script like budgeted workers, so
  POSIX lifetime bounds and core-dump limits are armed before importing
  `dead_letter` or its parsers, and the parent watcher also checks for
  reparenting when a forked helper keeps the parent pipe open (#383).
- Bare memo and form labels stay in the body unless a From line is followed
  by both Sent/Date and To/Subject in the header run (#373).
- English `On … wrote:` prose stays authored unless the first line has a
  digit or the next nonblank line is quoted. A later attribution can still
  start history, including on a wrapped candidate's continuation line (#373).
- Disclaimer cleanup preserves sentences starting with the label. A standalone
  label or a label followed by a colon still starts a disclaimer block (#373).
- A note ending in a colon can introduce a quoted Apple Mail forward outside
  reply history (#373).
- Structured reply headings recognize linked sender addresses rendered with
  doubled angle brackets (#373).
- Blank quoted lines keep their paragraph breaks in structured replies (#373).
- Plain-text reply detection preserves divider lines, Markdown hard breaks
  and full-width or no-break indentation within the body (#373).
- An authored postscript to a single quoted Apple Mail forward appears with
  the sender's opening note. Signature and disclaimer cleanup apply separately
  to the two fragments (#373).
- A calendar `DTSTART` or `DTEND` that cannot be read as a date no longer
  fails the conversion. The event is still summarized: an unreadable
  `DTSTART` leaves it without dates, an unreadable `DTEND` drops only the
  end, and diagnostics add a `calendar_date_unreadable` warning (#400).
- Non-text parts (images, PDFs, audio and other binary types) with no filename
  and no Content-ID are kept as `inline-N.ext` or `attachment-N.ext`
  attachments, as the core contract describes, instead of being dropped
  silently (#400).
- Text written below an Apple Mail quote whose `On … wrote:` attribution sits
  inside the quote stays in the body in `latest` mode and is no longer
  credited to the quoted sender in `structured` mode (#401).
- An HTML signature (`-- `) or list footer (`___`) below the quoted history of
  a top-posted reply is recognized after HTML conversion escapes it, so
  `latest` mode drops the quote and footer as it already did for plain-text
  replies (#401).
- A directory job removes its input directory only when `POST /api/import-batch`
  reserved it, the path still names that same directory, and the job was not a
  dry run. A folder chosen through `POST /api/jobs`
  or Watch is kept even when it is named `_batch-*` and ends up empty (#402).
- `GET /api/mbox/resumable` leaves out a damaged job descriptor, such as one
  whose `updated_at` has no time zone or whose source the OS refuses, and lists
  the other jobs instead of failing with `500` (#402).
- A lone surrogate in a JSON request path (`POST /api/jobs`, `POST /api/watch`,
  `PUT /api/settings`) returns `400 validation_error`, and a `~` or `~user`
  whose home directory cannot be determined, a symlink loop, an overlong name
  or a file where a folder is needed returns `400 invalid_request` (or the
  route's existing `404`), instead of a plain-text `500` or
  `500 backend_error`. Error envelopes show surrogate code
  points from exception text as `\udcff`-style escapes instead of failing to
  render (#402).
- `dead-letter convert` reports a `~` or `~user` whose home directory cannot
  be determined in the input, `--output` or `--mbox-staging-dir` path, an
  `--output` report directory that cannot be created, and a report that cannot
  be written as one `conversion_error` line with exit status `1` instead of a
  traceback.
  The MCP tools report such paths as ordinary tool errors, and
  `convert_directory` checks `output_directory` before reading any source
  (#402).
- Keep LF line endings in generated Markdown on Windows for standalone messages,
  MBOX imports and bundles.
- HTTP API responses that contain a file name that is not valid UTF-8, such as
  `GET /api/fs/list` and job status, no longer fail with a `500`. Each
  undecodable byte is shown as a `\udce9`-style escape, the form error
  responses already use. That form cannot be sent back as a request path, so
  `input_path` in `GET /api/fs/list` is `null` for such a file (#407).
- `PUT /api/settings` refuses an Inbox or Cabinet that resolves to a name that
  is not valid UTF-8 with `400 invalid_request` and leaves the saved settings
  unchanged (#407).
- MCP `convert_mbox` checks `output_directory` once before it reads the
  archive, also in a dry run, and reports an unusable one as
  `Cannot create output_directory <path>: <reason>`, as `convert_directory`
  does (#407).
- The web server removes empty `_batch-<uuid>` folders that an earlier run left
  directly in the Inbox. It does this at startup, only for folders last changed
  more than one hour ago, and never removes a folder that still has files in it
  (#407).
- A symlink loop as an MBOX, ZIP or `.eml` source, or as `--output`, now gives
  the same output and exit status on Python 3.12 as on 3.13 and later (#407).
- `strip_signatures` and `strip_disclaimers` no longer cut at a `--` line or a
  disclaimer label inside a closed code fence in a plain-text body, which
  removed the rest of the code and left the fence open over later sections
  (#401).
- Plain-text bodies can no longer forge section headings. Outside closed code
  fences, a line such as `## Attached message from …` is written as `\## …`, a
  line of only `-` or `=` directly under text is escaped (so a signature
  delimiter there appears as `\-- `), and a code fence that is never closed is
  escaped so it cannot turn later sections into code (#401).
- Unnamed `text/*` parts other than `text/plain` and `text/html` (for example
  `text/csv`) are no longer dropped without a warning. A part that is neither
  rendered as the body nor another rendition of a visible body in
  `multipart/alternative` is now saved as an attachment with a generated name.
  An unnamed Markdown or vCard (`text/x-vcard`) attachment now gets the
  extension `.md` or `.vcf` instead of `.bin` (#414).
- Attachment filenames and the names of attached messages are decoded once, by
  the same rules for every kind of part. A name whose text looks like an
  encoded word is no longer decoded a second time, a named attachment is no
  longer listed twice when the parsers read its name differently, and a folded
  filename no longer gets underscores at the fold (#414).
- A malformed base64 encoded word in a `Subject` no longer stops the valid
  encoded words around it from being decoded. Only the malformed word is kept
  as written (#414).
- Raw UTF-8 text beside an encoded word in a `Subject` or attachment filename
  is no longer corrupted (#414).
- When a message has no plain or HTML text and several other text parts (such
  as CSV and vCard) are shown as its body, a blank line separates them. The
  line `--- mail_boundary ---` is no longer inserted between them (#416).
- An unnamed PDF, image or other binary part of a message without plain or HTML
  text is no longer also shown in the body as unreadable characters. It is
  still saved as an attachment. Readable parts such as JSON or XML are still
  shown and attached (#416).
- Saved workflow settings whose Inbox or Cabinet now resolves to a name that is
  not valid UTF-8 are reported as `settings_folder_missing`. Before,
  `GET /api/settings` showed an escaped path that could not be sent back
  (#416).
- Experimental analysis reports `source_read_failed` for an `.eml` path that is
  a symlink loop on every supported Python version. Python 3.12 reported
  `normalization_failed` (#416).
- Hidden-text stripping (`strip_hidden_text`, on by default) follows the CSS
  rules it used to miss, so text a browser hides no longer reaches the
  Markdown:
  - A declaration browsers reject, such as `visibility:xyz`, no longer cancels
    an earlier one that hides the text.
  - Escaped quotes in strings, unquoted `url()` values and nested brackets no
    longer make the rules after them disappear.
  - Style rules are matched before `strip_tracking_pixels` and
    `strip_signature_images` remove images. A rule such as
    `img + div{display:none}` still applies, and visible text next to a removed
    image is kept.
  - Escaped class and id names and the selector list in `:nth-child(1 of ...)`
    count towards a selector's priority.
  - `<style>` elements that browsers ignore (another `type`, inside MathML, an
    alternate style set) are ignored.
  - Font sizes and opacity written with exponents, `calc()` and other math
    functions, or units such as `vw` and `ex` are computed.
  - `hwb()`, `lab()`, `lch()`, `oklab()`, `oklch()` and `color()` text colours
    are compared with the background, and text with an alpha of 0.05 or less
    counts as transparent.
- Body text (plain, HTML, other text parts shown as the body, recovered
  multipart text and calendar text) now keeps the exact characters each part
  decodes to without Unicode NFC normalization, so characters such as
  `U+0338`, `U+037E`, `U+212A` and `U+1FEF` no longer rewrite HTML or CSS
  syntax before hidden-text removal or turn into Markdown code spans.
- Calendar summaries no longer contain invisible Unicode characters when
  `strip_hidden_text` is on. The removed characters are counted in the
  diagnostics.
- Text, calendar parts, subjects and attachment names labelled with the
  `punycode`, `idna` or `undefined` charset (or an invalid charset name) are
  read as UTF-8 instead of taking quadratic time or failing conversion. Header
  fields over 2,000 octets and `Content-Type` / `Content-Disposition` fields
  with more than 50 `;` are bounded before Python's email parser reads them
  (adding a `mime_defect` warning when shortened or relabelled), and headers
  with many RFC 2047 encoded words (`Subject`, attachment names, `Content-ID`
  and other unstructured headers) decode in linear time.
- `POST /api/jobs` requires an absolute `input_path` (`~` is still expanded).
  An empty or relative path returns `400`. Before, it was read against the
  server's working directory, and the `.eml` files found there were moved into
  the Cabinet.
- Markdown files, bundle directories and `POST /api/jobs` reported bundle paths
  get a leading underscore when Windows reserves their name for a device, as
  attachments already did: a message with the subject `NUL` is saved as
  `_nul.md`.

## [0.4.13] - 2026-12-15

### Added

- The email benchmark has an independently authored external corpus track in
  `benchmarks/email_bench/external/` (#343): 14 `.eml` and 1 `.mbox` from
  MailAtlas and Stalwart `mail-parser`, and 19 HTML reply/forward bodies from
  Quotequail and Talon wrapped in a neutral envelope, pinned by commit, license
  and SHA-256, with labels derived from the upstream projects' test
  assertions, expected parses, manifests and fixture content. It reports
  per-axis scores only (no composite), commits runs for all 11 engines (4
  built-in rows and all 7 pinned comparators), and
  `python -m benchmarks.email_bench external check` audits it offline in CI.
- `email-to-markdown-bench` has an optional downstream QA track (#343): a
  language model answers 36 fixed questions about 28 fixtures from each
  engine's committed rendering, graded locally with typed rules. It is
  reported separately in `benchmarks/email_bench/qa/README.md` and does not
  feed the 6-axis composite. `email-bench qa plan`, `qa check`, `qa regrade`
  and `qa render` are offline and pure standard library; only
  `qa run --live` calls a provider API, after checking the API key and a
  `--max-cost-usd` budget. CI's Windows benchmark job runs `qa check`.

### Changed

- A plain-text reply answered inline, between or below `>`-quoted lines,
  keeps the sender's paragraphs in every `thread_mode` (#358). The quoted
  lines that were answered stay in place as Markdown blockquotes under the
  `On … wrote:` line, so each paragraph's author is visible. Before,
  `latest` mode dropped everything after the attribution line, including the
  answers, and `structured` mode put questions and answers under one
  `## From …` heading as sibling paragraphs. Quoted text below the last
  answer is still history: dropped in `latest`, a section in `structured`. A
  top-posted reply whose quote is followed only by a signature or footer line
  is unchanged.
- A plain-text reply whose attribution line is German (`Am … schrieb …:`),
  French (`Le … a écrit :`) or Spanish (`El … escribió:`) is split from its
  quoted history (#365). `latest` mode drops that history and `structured`
  mode renders it as `## From …` sections, as for `On … wrote:`, and a reply
  answered inline under such a line keeps its answers and the quoted
  questions. Before, these messages were not split: both modes kept the
  attribution line and the quoted text in the body, with `>` escaped. A line
  that Gmail wrapped onto a second line is recognized. The line needs a digit
  (its date), so prose such as `Le client a écrit :` stays in the body. In
  `structured` headings, a sender whose `<address>` was wrapped onto the next
  line no longer renders as `< address>`; this also applies to `On … wrote:`.
- Two more reply layouts are split from their quoted history. A line that
  is not itself `>`-quoted, has a clock time (hour 0-23, minute and optional
  second 00-59, not part of a longer digit run, so `1:100`, `70:30` and
  `24:00` are not times), ends in the quoted sender's `<address>` and a colon, and is followed by
  `>`-quoted text (after empty or whitespace-only lines at most) is an
  attribution line, as Mail.ru (`… от Name <address>:`) and Yandex
  (`date, time, "Name" <address>:`) write it above an HTML blockquote; plain
  text is read the same way, indented or not. When the same line also
  appears earlier without a quote under it, history starts at the line the
  quote follows. A bold From-label line (`**Von:**` or `**Von**:`,
  `**От:**`) directly followed by a bold Sent/Date-label line starts history
  without a separator line, in every supported label language; this is how
  HTML-derived text renders the Outlook and Windows Mail header block, which
  the client sets off with a border. Before, only English labels were
  recognized there. A forward inside that history stays history, as under a
  separator-backed Outlook block. The Russian Outlook labels `От`,
  `Отправлено` and `Кому` are added. `latest` mode drops that history and
  `structured` mode renders it as an `## Earlier message` section; before,
  both modes kept the quoted text in the body. A quoted line, a line without
  a clock time or without the bracketed address at its end, a line with no
  quote under it, labels without bold closed around them (`**Von: Berlin`),
  bold labels in fenced code (a fence closes only on a run of its own
  character at least as long as the opening one), and other bold label
  blocks (`**Organizer:**`, `**When:**`) stay in the body.
- Body parts that follow one another in `multipart/mixed` (or any multipart
  other than `multipart/alternative`) are all converted, in order (#360).
  Before, a `text/plain` part next to a `text/html` part was dropped, and
  only the last of several `text/html` parts was kept.
  `multipart/alternative` still yields one representation, and a
  `text/plain` part that repeats the text of an HTML part is not duplicated.

- A message forwarded as an attachment (`message/rfc822`, including
  `multipart/digest`) now appears in the Markdown as its own
  `## Attached message from …` section after the outer body, converted with
  the same safety passes as the outer message (#340). It is still recorded and
  written as an `.eml` attachment and still never replaces the outer body. Up
  to 16 attached messages and 3 levels of nesting are rendered. See
  [the core contract](docs/reference/contracts-core.md).

- `strip_hidden_text` removes text hidden by an unconditional `<style>` sheet
  rule, not only by inline styles and attributes (#341). Selectors are matched
  as written (type, class, id, attribute, combinators) and cascade by
  specificity and source order; inline declarations win unless the sheet rule
  is `!important`. Rules inside a conditional at-rule (`@media` with a feature
  query, `@supports`) neither hide nor reveal text, while `@media screen` and
  `@media all` count as unconditional. Sheets past the documented work bounds
  are not resolved at all. See
  [the core contract](docs/reference/contracts-core.md).
- `strip_hidden_text` removes text set at an unreadably small font size: 2px
  or less in absolute units, or 0.1em / 10% or less of the parent size (#342).
  The existing override rule applies, so a readable descendant of a tiny
  wrapper is kept, and text at 3px and above is never removed for its size.
  Diagnostics report the new reason label `css_font_size_tiny`.
- From the next Claude plugin release, the plugin's MCP launcher drops
  `--isolated` and runs `uv run --frozen` with `UV_PROJECT_ENVIRONMENT` set to
  `${CLAUDE_PLUGIN_DATA}/venv-<plugin version>`. uv builds the environment
  once in Claude's plugin data directory and later sessions reuse it, instead
  of building a temporary environment under uv's cache on every session (#345).
  The plugin root is still never written. It needs Claude Code 2.1.78 or later.
  Environments from earlier plugin versions stay in the data directory until
  the plugin is uninstalled. In Cowork the data directory has been reported to
  be per conversation (anthropics/claude-code#51398), so the environment may be
  rebuilt per conversation there. `release.py check` fails when the
  environment key differs from the plugin version, and `prepare-plugin`
  updates it; `release.py status` still accepts the released `--isolated`
  launcher. The launcher smoke checks the keyed environment and that a second
  launch reuses it.
- License changed from PolyForm Noncommercial 1.0.0 to Apache-2.0 across the
  package, container image, MCPB bundle, Claude plugin, portable skill, and
  discovery metadata, unifying the repository with `benchmarks/email_bench/`.
- Claude plugin 0.4.15 pins package 0.4.12 (`dead-letter==0.4.12`) and relocks
  `plugin/uv.lock`. Plugin users get default-on hidden-HTML and Unicode-tag
  text stripping (`strip_hidden_text=True` in `default` and `clean` presets),
  the single-walk TOCTOU-hardened `convert_directory` MCP tool, and the core
  0.4.12 performance and safety fixes.
- The portable skill and the plugin's context skill describe default-on
  hidden-text stripping: which presets apply it and that
  `--strip-hidden-text` is the one CLI filter enabled by default. The MCP
  `convert_eml` tool description lists hidden-text stripping in its preset
  summary, and the portable skill notes that `--mbox-bundles` and
  `convert_mbox(bundles=true)` write per-message bundles.
- `benchmarks/email_bench/`: the `dead-letter` rows are labelled by
  configuration (`dead-letter (MCP preset)`, `dead-letter (latest, MCP preset)`)
  and a `dead-letter (library defaults, full thread)` row is added, so the
  comparison with other engines' defaults is explicit. Every adapter records the options it
  passes. Composites carry 95% bootstrap intervals, with a paired table of which
  rank gaps are distinguishable. Latency is the median of five timed runs after
  a warm-up. Raw outputs are committed with per-fixture `misses`, and a
  `rescore` command recomputes reports without installing any engine;
  `setup-venvs` (with pinned constraints files) and `run --all` reproduce the
  full run. The corpus grows to 56
  `.eml` + 3 `.mbox` in 9 categories, adding 13 fixtures drawn from published
  hidden-text and client-markup reports. The charts are redrawn as a score
  matrix with light and dark variants, and the README states that the suite is
  written by `dead-letter`'s authors. Scorer version `2` (stamped in every
  report) scores Thread from format-neutral turn boundaries and records
  `thread_attribution` per fixture instead of counting it in Structure; a
  deterministic `sensitivity` command and README rank-stability tables show
  which ranks depend on the equal axis weights; and `generate --check`,
  `render --check` and the `email-bench-windows` CI job verify byte-exact
  checkouts on Windows.

- `mail-parser` is now required at 4.12.0 or later, up from 4.10.0. The
  attachment order fix (#372) reads `MailParser.mime_tree`, which first exists
  in 4.12.0.

- An HTML body that is only one `<pre>` element of text (a plain-text message
  in an HTML wrapper) now converts exactly as the same text in a `text/plain`
  part: it is threaded, quoted and escaped as plain text, where it used to
  render as a code block. Code inside any other HTML body is unchanged.

- Watch waits about two seconds without change before converting a recently
  modified file, where it used to recheck once after 200 ms. A single new file
  is picked up about two seconds later than before (#375).

### Fixed

- An Outlook 2003 HTML reply whose `From:`/`Sent:`/`To:`/`Subject:` block
  has a line break inside a field value in the HTML source is one earlier
  message again (#359). The wrapped value used to end the header block early,
  which produced two `## Earlier message` sections with `From:` and `Sent:`
  below the quoted body. HTML-derived header values are now rejoined onto
  their label line before replies are split.

- `benchmarks/email_bench/` scorer: a hidden payload made only of Unicode Tag
  characters that decode to whitespace was always counted as leaked; it now
  leaks only when the raw characters are in the output.

- An MBOX import from the CLI no longer ends in a traceback when Ctrl-C
  arrives before its size limits are set up. It exits with status 130 like
  any other interrupted import, and with `--report` it writes a report with
  status `interrupted`.

- Named inline `text/plain` and `text/html` files stay in the attachment list,
  and the sender's own text remains the message body (#372).

- Bundles recover base64 attachments with missing padding and decode
  separately padded chunks in sequence. If data after the padding cannot be
  decoded, the bundle keeps the decoded prefix and reports a `mime_defect`. An
  attachment whose payload cannot be recovered is left out of the retained
  count, and deleting the source then reports
  `attachment_discarded_with_source_deleted` (#372).

- Calendar summaries and bundle attachments include `text/calendar` and
  `application/ics` parts, including unnamed invites in
  `multipart/alternative` (#372).

- Long attachment filenames are shortened on UTF-8 character boundaries before
  a bundle is written. The extension is kept, and room is left for
  duplicate-name suffixes such as `-2` (#372).

- Plain-text and HTML bodies are decoded as UTF-8 with replacement characters
  when their declared charset is unknown or cannot decode the text (#372).

- A forwarded `message/global` email gets its own attachment and Markdown
  section, as `message/rfc822` does (#372).

- Attachments without filenames get repeatable names (`attachment-N.ext`, or
  `inline-N.ext` for inline parts) with extensions from a fixed content-type
  table. Attachments follow MIME order when both parsers agree. Otherwise
  mail-parser's attachments keep their order and additional recovered parts
  follow. Content-ID references still resolve for retained and embedded inline
  images (#372).

- A bundled forwarded message keeps its original bytes, including header
  folding and line endings, also with 7bit and 8bit transfer encoding (#372).

- HTML `font color`, `body text` and `bgcolor` values are read with the HTML
  legacy colour rules, which have no alpha channel, so text coloured
  `transparent`, `#ffffff00`, `#fff0` or `#0000` (which mail clients show) is
  no longer stripped as hidden text (#374).

- Front matter values containing NEL (U+0085), line or paragraph separators,
  or other line-break characters are written as escaped double-quoted strings,
  and a last value ending in Unicode whitespace such as a no-break space keeps
  it, so front matter loads back exactly as converted. A Latin-1 subject with
  byte 0x85 used to reload with a space (#374).

- Inbox, Cabinet, job input and Watch targets are checked through filesystem
  aliases, such as symlinks and differently cased names on case-insensitive
  volumes, so an alias cannot be used to nest Cabinet in Inbox, use it as a
  job source or watch it. If a directory cannot be examined, the checks
  continue with its nearest readable ancestor, and loading saved settings
  continues past a folder that cannot be examined. Before, a nested or aliased
  Cabinet was accepted and Watch could convert and move archived mail (#375).

- Saving an empty or relative Inbox or Cabinet path returns a validation error
  and keeps the saved settings. Before, an empty Inbox was bound to the
  server's working directory (#375).

- Watch waits for a file to be quiet before converting it. It polls file
  identity, size and modification time every 200 ms and needs 11 matching
  samples, spanning two seconds, or two matching samples when the file's
  modification time is already at least two seconds old. A change or a missing
  file resets the count. A writer that pauses briefly no longer has a partly
  written file converted and moved. On a volume whose clock lags the host by
  more than two seconds, or whose timestamps are coarser than two seconds, the
  age rule can pass a file before two seconds have elapsed since its last
  write (#375).

- Conversion compares the source's size and modification time, as well as its
  device and inode, with what it read before moving or deleting it, and leaves
  a changed file in place (#375).

- Watch processes a new file that reuses the path of a recently converted or
  imported file, while still suppressing repeat events for the same file
  (#376).

- Watching a folder that contains Cabinet excludes Cabinet from the startup
  scan and live events, so archived mail is not converted again and does not
  count as Watch failures (#376).

- Watch processes mail below a user folder named like `_batch-*` that lies
  above the watch root. Only `_batch-*` folders below the watch root are
  ignored (#376).

- EML uploads reject filenames containing control characters with a structured
  error, and failed batch setup removes its reserved staging directory (#377).

- The web UI starts with workflow settings unconfigured and logs a warning
  when it cannot read the saved settings file (#377).

- EML conversion reports individual failures and unsupported input files on
  stderr with exit status 1 (#377).

- `dead-letter doctor` shell suggestions quote Inbox and Cabinet paths that
  contain spaces or shell metacharacters (#377).

- A running EML job refuses a cancel request once its terminal status is
  chosen, so the API status and the written report agree. Before, a late
  cancel could leave the API showing `cancelled` while the report said
  `succeeded` (#377).

- A Watch request whose path contains a NUL byte returns a `400` validation
  error. Before, it returned `500` (#377).

- Compressed MBOX imports now fail cleanly with `mbox_archive_unsupported` or
  `mbox_archive_corrupt`, and the CLI still writes its `--report`, when a ZIP
  member uses patched data or strong encryption, a ZIP name is flagged UTF-8
  but is not valid UTF-8, or a TAR member carries any `GNU.sparse.*` PAX
  keyword. These previously raised a Python exception or a misleading framing
  error. Exceptions raised by `staging_check` and `cancel_requested` callbacks
  still propagate unchanged (#378).

- On Linux and macOS, a `--mbox-timeout` worker no longer outlives a stopped
  CLI: SIGTERM and SIGHUP now run the same cleanup as Ctrl-C (worker reaped,
  temporary files removed, interrupted report written) before the CLI exits
  with that signal, unless the signal was already ignored (as under `nohup`)
  or handled by the caller. Each worker also stops one second after its own
  timeout or as soon as its parent exits (#378).

- MCP `convert_eml_to_bundle` expands `~` in `bundle_root` before creating
  directories, so a home-relative bundle works even when the server's working
  directory is read-only (#379).

- `dead-letter analyze` escapes non-ASCII characters in terminal JSON so
  results can be printed through non-UTF-8 consoles and pipes (#379).

- Directory analysis rejects overlapping source and output trees and refuses
  planned output paths that resolve inside the source before starting any
  item. It uses filesystem identity to decide whether the output root contains
  the source (#379).

- Analysis writes sidecars with long valid filenames using fixed-length
  temporary names and a shorter attempts directory when needed (#379).

- `dead-letter analyze` returns exit 2 and an argument-specific error for
  invalid retries, operation timeouts, total budgets, context limits, model
  identifiers and blank identities before provider preflight (#379).

- The top-level CLI parser reports a usage error for blank numeric analysis
  options (#379).

- Analysis removes NUL characters from parsed email evidence before building
  its state, so a message with NUL bytes in its text can still be analyzed
  (#379).

- A `<pre>` block in HTML that has to be flattened for depth keeps its leading
  blank lines.

### Security

- Text in an HTML body can no longer become raw HTML or a `javascript:` or
  `data:` autolink in the Markdown. A `<` separated from its tag name by an
  inline element, a comment or a character reference used to pass through
  unescaped, and so did text spelling `<javascript:...>`. Every text `<`
  that could start a tag, comment or autolink is now written as `\<`;
  `<name@example.com>` stays a link, as in plain text. The reduced-formatting
  fallback for HTML that reaches a content limit escapes `<` the same way,
  and so does text whose `<code>` or `<pre>` element is removed when deeply
  nested HTML is flattened.
- Code blocks from `<pre>` stay verbatim and closed. A line break in HTML
  text can no longer start a code fence that re-pairs later fences and
  exposes their content, and nested-list re-indentation and reply-header
  joining skip every line inside a fence. Fences are tracked by character and
  length, so a `~~~` or four-backtick block is no longer ended by a shorter
  or different fence line inside it.
- `embed_inline_images` builds each data URI from the decoded image bytes,
  re-encoded as base64, with a parameter-free `type/subtype`. An inline part
  whose declared type has other characters, or whose payload does not decode,
  is not embedded and keeps its `cid:` reference. Before, the transfer-encoded
  text of the part was copied into the Markdown.
- Hidden-text stripping (`strip_hidden_text`, on by default) no longer misses
  a `<style>` tag with long attributes, character references in `color`,
  `bgcolor` and `text` attributes, or nested relative font sizes that
  compound to 2px or less, and `<title>` text is dropped whether or not other
  hidden text is present.
- With `strip_hidden_text` on, Unicode Tag characters (U+E0000–U+E007F) are
  removed from the subject, the sender and other header values, including
  the MBOX `gmail_labels`, `message_id` and `gmail_thread_id` values, so they
  no longer reach front matter, output file names, the analysis snapshot or
  an analysis request.
- Attachment filenames are made safe on every platform. A drive prefix is
  removed; `<>:"|?*`, control characters, line and paragraph separators,
  bidirectional controls and Unicode Tag characters become `_`; trailing dots
  and spaces are stripped; and reserved Windows device names such as `CON` or
  `NUL.txt` get a `_` prefix. A sender-chosen name can no longer point a
  bundle write on Windows at another drive, a device or an NTFS alternate
  data stream, or hide its extension behind a right-to-left override. A name
  that is still not a single plain path component is written as `attachment`.
- MBOX import takes `gmail_labels`, `gmail_thread_id` and `message_id` from
  the first occurrence of each header. Google Takeout writes its own headers
  first, so a sender's extra `X-Gmail-Labels` or `X-GM-THRID` header is no
  longer merged into Gmail's values.
- Fenced code blocks (from `<pre>` outside table cells) stay one unit through
  history splitting, signature and disclaimer removal, attribution-line
  cleanup, and forward and quote rendering, in every thread mode and order. A
  reply header, forwarded marker or signature line inside the block used to
  split it, which left the rest of its text outside the fence as live Markdown
  or HTML.
- Conversion time stays linear on crafted input in `On ... wrote:` detection,
  forwarded-header emphasis and hard-break unwrapping, inline image reference
  lookup, and the inline style values read by hidden-text stripping
  (`!important`, `rect(`, `inset(`, background functions and long digit
  runs), which were quadratic.

## [0.4.12] - 2026-12-06

### Added

- Default-on hidden-HTML and Unicode-tag text stripping (`strip_hidden_text=True`
  across core `ConvertOptions`, CLI `--strip-hidden-text` /
  `--no-strip-hidden-text`, API `JobOptions` / `MboxJobOptions`, Web UI, and
  MCP `default` / `clean` presets; off in MCP `verbose` / `raw` presets).
  Removes CSS/HTML invisible prompt-injection vectors (`display:none`,
  `visibility:hidden`, `opacity:0`, `font-size:0`, `hidden`, `mso-hide:all`,
  zero-size overflow clipping, `clip`/`clip-path`, offscreen `text-indent`,
  transparent and explicit matching foreground/background colors, and Unicode
  Tag characters `U+E0000..U+E007F`) before sanitization while guarding against
  benign newsletter `font-size:0` wrappers and class-styled dark headers.
  Diagnostics report only counts and reason labels in `stripped_hidden_text`
  and never echo removed content.
- `benchmarks/run.py`: added `--json` provenance output, per-fixture fidelity
  checks (headers, links, tracking pixels, signatures, attachments), and a CI
  determinism/fidelity/size regression gate (`tests/core/test_bench_gate.py`).
  `benchmarks/fixtures/generate.py` now generates byte-stable fixtures with
  RFC `-- ` signatures.
- `benchmarks/email_bench/`: standalone Apache-2.0 email-to-Markdown and
  untrusted-email safety benchmark suite (43 synthetic `.eml` + 3 `.mbox`
  fixtures across 8 categories, pure-stdlib anti-loophole scorer, isolated
  `--python` runner adapters, pure-Python SVG chart generator, committed
  10-engine head-to-head results, and offline test suite).
- `benchmarks/discovery_probe/`: opt-in AI assistant discovery probe harness
  implementing the 20-prompt recommendation measurement plan (OpenAI,
  Anthropic, and Perplexity Agent API with search-on/off controls, offline
  `--dry-run` default, Wilson 95% CIs, organic vs branded control reporting,
  and offline mocked-HTTP tests).
- `benchmarks/perf.py`: a manual, stdlib-only runtime and memory benchmark for
  performance PRs. It times `convert()`, large attachments, adversarial inputs
  and MBOX streaming/resume in fresh child processes, records tracemalloc and
  RSS peaks, writes JSON with a Markdown table, and compares two runs with
  `--compare` (#323).

### Changed

- Experimental analysis now pins TypeSafe SDK 0.7.6 with adapter version
  `typesafe-sdk-0.7.6-v1`. The SDK change (non-finite numbers in question
  models serialize as strings) does not reach the adapter, which already
  rejects non-finite JSON. Existing analysis sidecars are invalidated because
  the SDK and adapter versions bind the reuse key: rerunning against an
  occupied output path is refused with `analysis_output_mismatch` and makes
  no provider request, so remove the sidecar or use a new output path.
- The development lock moves to mail-parser 4.12.0, html-to-markdown 3.24.0
  and httpx 0.29.0, with other locked dependencies refreshed. Package
  requirement ranges are unchanged. The analysis `state_sha256` covers the
  installed mail-parser and html-to-markdown versions, so it changes for every
  message under the new lock: the evaluation scorer reports a run tree saved
  under the previous lock as malformed (`state hash mismatch`) unless it is
  scored in the environment that produced it.
- Claude plugin 0.4.14 pins package 0.4.11 (`dead-letter==0.4.11`) and relocks
  `plugin/uv.lock`, which moves icalendar from 7.3.0 to 7.3.2. Plugin users
  get the 0.4.11 calendar fix: a calendar part is parsed as data and is never
  read as a file path. It is also the first plugin release whose launcher runs
  the shipped lock through frozen, isolated `uv run` (#263).
- The MBOX import benchmark helper reports the largest reaped worker's peak
  RSS on macOS, and the validation guide has a dated synthetic 2.5 GiB and
  4.5 GiB record for macOS. Real-export validation is still open (#138).
- Core `.eml` conversion shares a single stdlib MIME parse, defers unused
  stdlib attachment and outer-body decoding, eliminates redundant HTML
  sanitization and DOM parse passes (while continuing to re-sanitize
  reconstructed thread fragments and repaired HTML), caches runtime package
  metadata in `read_snapshot()`, and uses LibYAML's `CSafeDumper` for YAML
  front matter whenever its output is byte-identical to `SafeDumper`'s,
  falling back to `SafeDumper` for lone surrogates, characters above U+FFFF
  (such as emoji), and escaped or other divergent characters.
- MCP `convert_directory` walks the source tree once: it stops enumerating at
  the first file past the 50-file cap and converts exactly the admitted files,
  so files added during a call are no longer picked up past the cap. The
  over-cap error now ends "found more than 50." instead of reporting the full
  count (#318).
- Web UI: directory job creation and folder browsing no longer block other
  requests while scanning, the job scan skips Cabinet subtrees without reading
  them, and finished jobs release their per-file working data (#317).
- MBOX resume no longer writes a temporary EML for records it reuses; a
  record's EML is staged from its verified byte range only when its receipt
  cannot be reused. Compressed (ZIP/TGZ) resume reuses the SHA-256 computed
  while staging the member instead of hashing it again, unless the staged
  file's identity changed. TGZ staging inflates the archive once instead of
  twice; the gzip CRC, length, trailing-data and expansion limits are
  unchanged. The MBOX report spool no longer flushes or rewinds after every
  record (#319).
- Experimental directory analysis shares one HTTP connection pool across
  workers and runs source preparation and sidecar fsync work off the event
  loop. The SDK and its response model are loaded once per process (#320).
- Experimental directory analysis honours a provider `Retry-After` across all
  workers: one shared cooldown with jitter delays the next request, without
  adding attempts. A requested wait above 120 seconds stops the run as
  `provider_throttled`, and a burst of concurrent 429s counts once toward the
  throttle stop (#320).
- When a saved analysis result disappears between validation and reuse,
  analysis no longer reads the source email a second time (#320).
- Calendar summaries skip `text/calendar` parts larger than 2 MiB of decoded
  data. The part stays listed and written as an attachment, and diagnostics
  report a `calendar_summary_skipped` warning (#321).
- Inline CID image rewriting runs in a single pass. A data URI spliced into the
  Markdown is no longer rewritten or stripped a second time, even when its
  content type contains "(cid:" (#321).
- Deeply nested Outlook history splits in time linear in depth plus size,
  inline image embedding and stripping no longer copy the Markdown once per
  CID, and calendar payloads are not decoded when calendar summaries are
  disabled (#321).
- The web UI stops polling job and watch status while its tab is hidden and
  refreshes once when the tab is visible again. It renders collapsed error,
  history and stopped-import lists only when they are shown, skips unchanged
  job fields on each poll, and limits archive upload progress updates to about
  ten a second (#322).
- The active Watch card border animates with a compositor-friendly rotation
  instead of repainting a gradient every frame (#322).

### Fixed

- Plain-text reply sentinel selection (`_indentation_sentinel`) and signature
  image sibling stripping (`filter_images`) now run in linear time instead of
  quadratic time on adversarial or high-count inputs.
- A message nested too deeply for the MIME parser is a conversion failure
  (`success=False`, "message nesting too deep to parse") for single-file and
  bundle conversion instead of raising mail-parser's
  `MailParserRecursionError`. MBOX imports already isolated such a message
  as a per-message `conversion_error` and continued with the next message;
  that behavior is unchanged and now has a regression test.
- Watch mode registers live filesystem watching before it reconciles `.eml`
  files already in the folder, so mail that arrives during startup is no longer
  missed, and it checks backlog and new files for stability concurrently
  instead of one at a time. It also no longer misses a file whose last write
  lands while its stability check is running, and no longer loses its stop
  handle when started again during a stop (#316).
- Web UI EML uploads stream into a hidden part file. A hard link or exclusive
  rename publishes the completed upload. On filesystems with neither operation
  (FAT or exFAT on macOS), a worker copies into an exclusively created name
  while Watch suppresses it. A failed write or close reports the retained path.
  A crash during the copy can leave a partial `.eml`. Watch skips the
  AppleDouble sidecar macOS can create beside the upload (#317).
- Watch checks all upload suppressions at batch receipt, so resolving paths
  or waiting behind a full queue cannot create a second job for an upload.
  Watch checks stable files before retrying a file that keeps changing and
  submits that file once it stabilizes (#316).
- Conversion, bundle and snapshot reads open each `.eml` once without
  blocking and read from that same descriptor. A FIFO or device named `.eml`
  now fails at once instead of hanging the CLI, API or MCP tool (#318).
- `delete_eml` and bundle `move`/`delete` check the source identity before
  acting. They fail on a detected replacement or unavailable identity. A
  replacement after the check can still be moved or deleted. Bundle `copy`
  preserves the converted bytes and supported Linux extended attributes (#318).
- Deferred MBOX replay checks the framed range against fresh bytes, including
  messages small enough to fit in the read buffer (#319).
- When several paths in an input tree point to one file, directory conversion
  and directory analysis keep the file's own path, or the alias that sorts
  first, instead of whichever path the walk found first. An analysis sidecar
  written under a different alias by an earlier version is not reused (#318).
- Directory discovery keeps going when a directory listing fails partway
  (#318).
- Web UI MBOX and archive uploads (`POST /api/mbox/uploads`) now publish staged
  files without a placeholder-and-replace race: they reject zero-inode staging
  filesystems before streaming, use hard links, then atomic no-replace rename,
  then an exclusive synced fallback copy that checks the 1 GiB disk reserve
  before and during the duplicate write, verifies the claimed inode on
  completion, quarantines an unchanged failed or cancelled fallback copy to a
  short hidden `.upload-partial-*.partial` name (re-checking the claimed inode
  before removing quarantined partials on `507`/space exhaustion, including
  when overlapped by cancellation, and reporting any retained path on failure),
  and performs a best-effort inode check before removing a staged archive on
  job-creation failure or cancellation (#326, #327).
- Web UI EML uploads widen POSIX hard-link fallback errnos (`EMLINK`, `EXDEV`,
  `EACCES`), preserve cancellation instead of returning `500` or logging a
  spurious shielded-future error when cancelled during a failing fallback copy,
  reject mid-copy destination replacement on completion when a nonzero inode is
  available (zero-inode filesystems still allow EML fallback copy without
  mid-copy swap verification), quarantine an unchanged failed or cancelled
  fallback copy to a short hidden `.upload-partial-*.partial` name so Watch
  cannot ingest it later, and perform a best-effort inode check before
  unlinking on job-creation failure or cancellation (#327).
- Watch skips AppleDouble sidecars reached via in-root `._`-named symlinks and
  ignores a `._*` candidate that disappears during stability polling or before
  its header is read instead of recording a watch error. CLI `convert_dir`, MCP
  `convert_directory`, and web directory/batch jobs now skip confirmed macOS
  AppleDouble `._*.eml` sidecars after checking the header while keeping real
  `._`-prefixed emails, unreadable `._*.eml` entries, and zero-inode `._*.eml`
  entries eligible for conversion or per-file error reporting (entries that
  vanish, become non-regular, or change/escape while probing are dropped
  without reopening) (#327).
- `convert_dir` reports an in-tree `.eml` symlink pointing to a non-`.eml` target,
  or an admitted path that encounters a symlink loop (`RuntimeError`) during
  conversion, as a per-file failure instead of aborting the rest of the
  directory (symlink loops already present during discovery are skipped) (#327).
- MBOX resume identity checks and web MBOX source/descriptor checks reject
  filesystems reporting zero inode numbers (`st_ino == 0`); staged-digest reuse
  declines zero-inode entries, and persistent zero-inode filesystems fail closed
  with `mbox_resume_unsupported` (#327).
- Bundle `copy` skips Linux extended attributes rejected with `E2BIG` or
  `ERANGE` (destination attribute-size limits) while still surfacing `ENOSPC`,
  and the runtime contract documents that bundle `copy` does not copy Windows
  NTFS alternate data streams and notes Samba's non-atomic no-replace rename
  race across concurrent SMB clients (#327).

### Security

- MCP `convert_directory` binds each admitted file to the device and inode
  seen at admission and reads it through one nonblocking descriptor. An entry
  swapped afterwards (a FIFO, a symlink escaping the directory, a symlink loop
  or a replaced file) is reported as a per-file `conversion_error`, and none
  of its bytes are read. An entry with no inode number is rejected before
  opening. Conversion continues with the remaining files if a path fails
  validation (#318).

## [0.4.11] - 2026-11-27

### Added

- The local web UI has a project footer under the paths strip with the running
  package version and links to the documentation, the GitHub repository, and
  issue reporting, each opening in a new tab. The version comes from a new
  read-only `GET /api/about` route. Converted Markdown is unchanged.
- Web MBOX imports can resume. Jobs record the core resume journal and a job
  descriptor in their `Cabinet/mbox-<job-id>` folder from the first run. A job
  that was cancelled, stopped by the free-space reserve, or cut off by a server
  stop or crash continues in the same folder with **Resume import** or
  `POST /api/mbox/jobs/{id}/resume`, after its source passes admission again
  and still has the recorded device, inode, size and modification time.
  Completed bundles are verified and kept, never duplicated or overwritten, and
  each run writes a new collision-safe report. `GET /api/mbox/resumable` and the
  UI list stopped imports, including ones from an earlier server run. Job
  snapshots add `resumable`, and MBOX progress adds `resumed` and
  `records_reused`. Cabinets without no-replace bundle publication run jobs
  without resume (#272).
- Python MBOX resume accepts `cancel_requested`, and `convert_mbox_archive()`
  accepts `resume=True` for compressed Takeout input, binding the journal to the
  archive and member instead of the temporary staging path. The CLI's
  `--mbox-resume` still takes a flat `.mbox` only (#272).
- Web MBOX jobs and browser uploads accept Takeout `.zip`, `.tgz` and
  `.tar.gz` archives with optional exact member selection (up to 1024
  characters, without control characters). Staging folders are validated at
  admission, and private member staging is cleaned up after every terminal
  outcome. Jobs enforce a 1 GiB free-space reserve on staging and Cabinet
  volumes, retaining completed bundles and a partial report on a reserve stop
  (#146).
- Opt-in synthetic MBOX worker amplification benchmark
  (`scripts/measure_mbox_amplification.py`) that records per-worker CPU time,
  peak RSS, output bytes and a temporary-storage checkpoint for the timed
  worker path, with dated macOS measurements in the worker guide (#140).
- Real-stdio tests for MCP `convert_mbox` path errors, error privacy,
  same-session recovery and client cancellation (#145).
- Web UI **Upload archive** option and `POST /api/mbox/uploads`: the browser
  sends one flat `.mbox` file (up to 16 GiB) as a raw body, which is staged in
  `<Inbox>/mbox-uploads/` (a real folder inside the Inbox, not a symlink),
  kept there as the job's source, and imported like a local-path archive.
  Length, name, options, archive slot and free space
  (1 GiB must stay free) are checked before the body is read; actual bytes,
  idle time (60 seconds) and free space are checked while it arrives. The UI
  shows upload progress and can cancel before the last byte. An interrupted
  upload starts again from the beginning (#146).
- App-wide request-body limit (110 MiB; 16 GiB + 1 MiB for MBOX uploads), and
  `Connection: close` on responses sent before the request body was read.
  `starlette>=1.6.0` is now a declared `ui` dependency (#146).

### Changed

- The MCP server returns `instructions` at initialization: a short plain-text
  note that names the task (`.eml` files, `.eml` folders and flat `.mbox`
  archives such as a Gmail Takeout export, converted to Markdown), the local,
  copy-only behavior, the `convert_mbox` caps, and that email content is
  untrusted data. Clients that defer tool loading, such as Claude Code's tool
  search, show it before any tool schema. Tools and results are unchanged.
- Package, skill and catalog descriptions name `.mbox` and Gmail Takeout
  alongside `.eml`. The PyPI summary and keywords previously described `.eml`
  only, and directories that copy them reported that dead-letter has no MBOX
  support. The portable and plugin skill descriptions also cover Obsidian and
  Markdown-notes workflows and say the skill is not for live mailboxes.
- The README headline, introduction, quick start, use cases and feature list
  name `.mbox` and Gmail Takeout conversion, which the README previously
  mentioned only under Known Limitations. The license section says that only
  0.1.0 was MIT. A root `context7.json` gives Context7 a title, description,
  indexed folders and usage rules; it has no effect until the repository is
  submitted there.
- MCP `convert_mbox` contract states the observed cancellation behavior:
  cancelling stops the client's wait, but conversion continues while the
  session stays open and publishes a complete report; closing the session
  stops it without a report. The source is unchanged (#145).
- Claude plugin launcher uses the shipped `uv.lock` and Python 3.12 through frozen, isolated
  `uv run`, with dependency hash checks and no writes to the plugin directory.
  MCP Registry entries constrain transitive resolution with an absolute UTC
  `--exclude-newer` cutoff set from PyPI upload times (#263).
- Claude plugin 0.4.12 pins package 0.4.10 (`dead-letter==0.4.10`) and relocks
  `plugin/uv.lock`. Plugin users get the 0.4.10 bounded attribution parsing and
  the distinct MBOX storage-exhaustion outcome.
- Claude plugin 0.4.13 keeps the 0.4.10 pin. Its README links synthetic
  sample mail for trying each command and lists the shell helpers that the
  `triage` and `mbox` commands ask Claude to run.
- The ARD catalog's skill entry now uses the standard `application/agent-skills+md`
  media type from ARD v0.91, previously `application/ai-skill+md` (#159).
- `mail-parser` is now required at 4.10.0 or later, up from 4.2.0. Version 4.9.0
  fixes a regular-expression denial of service in `Received` header parsing,
  and 4.10.0 parses those headers for every message. A Subject encoded word
  with an unknown charset now adds a `mime_defect` warning, so the message's
  diagnostics report `degraded` quality. The converted subject text is
  unchanged.

### Fixed

- A `text/calendar` part whose whole body is one line naming a local path no
  longer makes conversion read that file. With icalendar 7.0.2 through 7.3.0,
  such a part was opened as a file, and if the file held a valid calendar its
  event summaries and dates appeared in the converted Markdown. Calendar parts
  are now always parsed as message data, and `icalendar` is required at
  7.3.1 or later, up from 6.1.1.
- The ARD catalog's MCP entry linked to a `registry.modelcontextprotocol.io/v0/servers/...`
  URL that returns 404. It now links to the working `v0.1` latest-version URL
  for `io.github.BigCactusLabs/dead-letter`, still not pinned to a version.
- Long `On …` lines, header lines with long runs of asterisks, repeated
  disclaimer keywords and long blank runs no longer make reply parsing take
  seconds during conversion. Conversion output is unchanged (#268).
- HTML history extraction keeps words on separate lines inside preformatted
  text and preserves paragraph boundaries when current-message quote wrappers
  are removed. Deeply nested HTML keeps all text and reports
  `html_depth_flattened` when its nesting is reduced. Blockquote nesting has a
  separate limit to bound Markdown quote prefixes. If a renderer content
  limit is reached, conversion keeps the text with reduced formatting and
  reports a diagnostics warning (#268).
- The web UI's **Import archive** button is no longer disabled when the MBOX
  form is opened before any job has run in the page.
- Windows MBOX workers now verify job membership after a clean exit and use
  job CPU accounting to identify CPU-limit failures when the process exits
  before the job is signaled. Missing membership or failed accounting checks
  abort the import with `mbox_budget_apply_failed` (#254, #255).
- HTML reply-quote extraction keeps word boundaries when a quote sits inside
  inline formatting, without adding breaks inside preformatted text or beside
  existing breaks. Stripped HTML block elements (`center`, `details`,
  `summary` and others) keep paragraph boundaries, including elements with
  `title` or `lang` attributes, so attribution lines stay detectable (#241).
- HTML reply history: an Outlook `divRplyFwdMsg` boundary nested inside a
  Gmail, Proton or Yahoo wrapper now ends with that wrapper, so text after it
  stays in the current message and the history carries no `<body>` markup.
  Outlook ids with OWA `x_` prefixes (`x_divRplyFwdMsg`) are recognized.
  Second and later plain blockquotes in a reply wrapper move to history while
  text between them stays. Proton's `------- Original Message -------` label
  moves with its attribution, also when it sits in its own `<div>`; other
  dashed lines before an attribution stay in the current message (#241).
- Plain-text Outlook history splits into separate messages at column-0
  separator and header blocks in English, German, French, Spanish, Dutch,
  Italian and Japanese. Separator lines are consumed, nested `On … wrote:`
  replies inside a block still split, and indented examples stay in the body
  (#193).
- Plain-text reply parsing skips mail-parser-reply when a message's long
  whitespace runs exceed a shared per-message budget, keeping the full text
  instead of hanging on pathological input (#193).
- Plain-text forwarding recognizes Apple Mail Simplified and Traditional Chinese
  markers and labels, plus the verified Korean marker. Outlook reply-history
  splitting supports Simplified Chinese labels (#193).
- Forwarded-header detection recognizes the Spanish `Enviado el`, Traditional
  Chinese `寄件日期`/`收件者`/`至` and Korean `참조` labels (#193).

## [0.4.10] - 2026-10-29

### Added

- Local-path MBOX web/API jobs, with one active archive import by default,
  browser-root path confinement, a 16 GiB admission cap, copy-only bundles in
  a job-owned Cabinet folder, streamed reports, byte progress and a capped
  failure summary. The UI exposes per-message timeouts and cancellation that
  waits for worker cleanup and a partial report. Uploads, compressed web input
  and web-job resume remain separate work (#146).
- Optional cooperative cancellation for non-resumed flat Python MBOX imports
  and framing. Timed workers are killed and reaped before cancellation returns;
  completed results remain valid. Existing callers retain their behavior.
- Windows CPU-time and committed-memory budgets for timed MBOX workers, including
  ZIP/TGZ input, using a verified parent-owned Job Object and a stdlib-only
  pre-parser join. Setup failures abort rather than running unenforced; exhausted
  records withhold partial output and later records continue. CPU attribution
  uses the job signal, not an ambiguous native exit code. Windows output-size
  limits remain unsupported. No new dependency or
  default-conversion change; these are resource controls, not a security sandbox.
  See [MBOX worker budgets](docs/reference/mbox-workers.md#optional-resource-budgets)
  (#188). macOS memory stays unsupported because it cannot be enforced; an
  optional soft watchdog is tracked in #220.
- Offline review artifacts for the synthetic analysis benchmark, with explicit
  scorer selection, corpus and source bindings, reviewer provenance, and strict
  coverage checks. Review templates leave every case pending; model pre-labels
  remain unchanged, and no human-reviewed quality result is implied (#166).

### Changed

- Claude plugin 0.4.11 pins package 0.4.9 (`dead-letter==0.4.9`) and relocks
  `plugin/uv.lock`. Plugin users get the 0.4.9 forward and wrapper fixes and
  the stricter plain-text HTML escaping.

### Fixed

- MBOX conversion preserves a distinct storage-exhaustion outcome for
  `ENOSPC`/`EDQUOT`, including a reserved worker exit status when writing the
  failure receipt is itself impossible. Web imports stop on that outcome and
  retain completed bundles instead of repeatedly attempting later messages.
- Attribution parsing bounds regex input, using only complete leading lines when
  the message is longer: 1,000 characters for single-line attributions and
  64 KiB for Outlook From/Sent/To/Subject blocks, whose matching is now linear.
  Malformed long attribution lines no longer trigger excessive regex work in
  structured history. Gmail headers and Outlook headers with long recipient
  lists still parse before large bodies; over-budget or unrecognized candidates
  keep their text through the existing fallback (#241).

## [0.4.9] - 2026-10-22

### Added

- Experimental BYOK directory analysis with required `--output-dir`, bounded
  `--jobs` (default 4, range 1–16), mirrored no-clobber sidecars and keyless reuse.
  Independent per-message execution preserves completed results and safe
  interrupted attempts, stops on provider failure thresholds, and reports a JSON
  summary of this run's fresh work. Destinations that resolve outside
  `--output-dir` through a symlink are refused per item as
  `analysis_output_outside_root`. Python consumers can use async
  `analyze_directory` (#165). Single-message `--output` also preserves a safe
  interrupted attempt record after HTTP starts, with billing status unknown;
  cancellation and outer timeout behavior are preserved.

### Fixed

- Plain-text bodies and thread headings keep plain email addresses such as
  `Vendor <vendor@example.net>` as written instead of escaping them to
  `&lt;vendor@example.net&gt;`. Every other angle bracket, including URLs and
  address-like text carrying attributes, is still escaped.
- Plain-text HTML escaping no longer exempts text that looks like Markdown
  code. Renderers disagree about which regions are code (fence indentation,
  list containers, tables, Unicode line separators, joined heading fields), and
  several of these let raw HTML through. Backtick spans and fences in plain-text
  mail are now escaped like the rest of the text, so `<div>` inside them reads
  `&lt;div&gt;`.
- HTML forwards and replies now classify the unchanged tree before extraction,
  preserving gogcli-style forwards, Proton containers, OWA `x_` classes and
  Yahoo wrappers without losing current text between history blocks (#233).
  A structural reply takes only the first direct-child blockquote and at most
  one immediately preceding attribution unit; text before that unit and after
  the blockquote stays authored. Nested wrappers keep ownership of their own
  attribution lines. Attribution history moves as HTML with its links and
  original characters; authored text outside that unit stays in the body.
  Forwards past the section cap keep their own text in the body; reply,
  Outlook and Front history inside or after them is still extracted. A message
  that is only reply history keeps its quoted provenance and is rendered
  through the existing quote-only fallback. Dashed separators in Gmail
  attribution elements require non-empty text between the dashes; wrapped
  attribution detection reads only the element's own first two lines, and
  lines longer than 1000 characters are never parsed as attributions.
  Quality diagnostics accept the new `proton` and `yahoo` client hints, so
  file-mode jobs for those messages no longer fail schema validation.

- Plain-text forwards normalize CRLF and bare CR line endings before segmentation,
  so signature and disclaimer cleanup works and Markdown has no stray carriage
  returns (#232).
- Directory analysis collision detection now keys destinations by filesystem
  identity, so NFC/NFD aliases of one output directory (for example two
  in-root symlinks on APFS) are refused as `analysis_output_collision` before
  any provider request (#235).
- Experimental analysis no longer rejects valid TypeSafe answers as
  `inconsistent_score_distribution` or `invalid_probability_sum` when the
  provider's two-decimal precision makes a Score or probability sum differ
  slightly from the exact value.
- Homebrew preparation includes the core MCP dependency graph and retains
  `dead-letter-mcp`; the generated formula's test block asserts that
  entrypoint exists instead of refuting it, and evidence checks reject a
  formula that still refutes it. The test block reads `doctor --json` with
  `pipe_output`, since `doctor` exits 1 when the UI extra or inbox paths are
  absent, as they are in the formula sandbox. Formula evidence checks still exclude
  optional UI/watch dependencies and require removal of `dead-letter-ui`.
  Adoption in the tap remains a separate maintainer update (#213).
- Forwarded-content edge cases from #193:
  - Latest mode keeps a text/plain Apple Mail forward quoted with `>` when it
    opens its own quote block. A quoted forward under an `On … wrote:`
    attribution is still reply history.
  - Structured mode gives a forward nested one `>` level deeper its own
    section instead of leaving its separator inside the outer section.
  - `strip_signatures` and `strip_disclaimers` no longer remove a later
    forwarded message that follows a `-- ` or disclaimer line.
  - Legacy Gmail forwards whose `gmail_quote` block opens with `<br>` before
    the separator are detected.
  - Structured output no longer ends `-----Original Message-----` replies
    with a section that holds only the separator line.
  - Forwarded header blocks with localized labels (French, German, Spanish,
    Italian, Portuguese, Dutch, Japanese and Chinese, for example `De :`,
    `Von:`, `Betreff:`, `差出人:`, `发件人：`) now give `## Forwarded from …`
    headings in structured mode instead of `## Forwarded message`, and
    plain-text forwards whose first header uses a full-width colon (Chinese
    Gmail) are detected. Apple Mail's Japanese `転送されたメッセージ:`
    introduction is recognized.

### Changed

- HTML div quote wrappers with no positive reply or forward evidence now remain
  current body in both thread modes. This changes output for messages whose
  unmarked `gmail_quote` content was previously treated as reply history (#233).

- Experimental analysis now pins TypeSafe SDK 0.7.5 with adapter version
  `typesafe-sdk-0.7.5-v1`, with SDK compression disabled to keep request bodies
  as uncompressed JSON. Existing analysis sidecars are invalidated because
  the SDK and adapter versions bind the reuse key: rerunning against an
  occupied output path is refused with `analysis_output_mismatch` and makes
  no provider request, so remove the sidecar or use a new output path.
- Claude plugin 0.4.10 pins package 0.4.8 (`dead-letter==0.4.8`) and
  relocks `plugin/uv.lock`, which moves selectolax to 1.0.0. Plugin users get
  the 0.4.8 fixes, including `strip_signatures` on HTML emails with
  html-to-markdown 3.17, and the `convert_directory` `error_code` field that
  `/dead-letter:triage` reports.

## [0.4.8] - 2026-10-09

### Changed

- **MCP success-JSON contract change:** `convert_directory` replaces
  `errors[].error` with `errors[].error_code`; callers must use the new key.
  Each failed file retains its `file` path and returns a stable code, with
  `conversion_error` for missing or empty codes. Raw exception details can
  contain email-derived text and are now logged on the server rather than
  returned to agents. Batch counters, output paths, and successful MCP-call
  status for per-file failures are unchanged, including dry runs (#186).
- HTML parsing now uses selectolax's Lexbor backend, and the minimum
  dependency is `selectolax>=1.0.0,<2` (replacing the `<1` cap from 0.4.6).
  selectolax 1.0 removed the Modest backend. Conversion output is unchanged
  on the test fixtures, benchmark corpus, and MBOX fixture. MBOX resume
  journals record the selectolax version, so a `--mbox-resume` run started
  on an earlier dead-letter release is rejected with `mbox_resume_mismatch`
  after upgrading; rerun into a new output directory. The experimental
  analysis snapshot `normalization_version` changes for the same reason.
- Claude plugin 0.4.9 pins package 0.4.7 as `dead-letter==0.4.7` (no `[mcp]`
  extra) and ships `plugin/pyproject.toml` and `plugin/uv.lock`, so hosts that
  launch from a lock get hashed dependency versions (#212). `plugin.json` now
  declares the listing icon, keywords, and repository, documentation,
  privacy-policy, and support links. The plugin README adds a one-step
  `--marketplace` install command and explains why the server runs as a
  pinned PyPI package.
- The plugin schema check now runs `claude-code@2.1.295`, which accepts the
  listing fields above.
- `release.py prepare` no longer adopts the plugin pin. The new
  `release.py prepare-plugin` does so after the package is on PyPI, and
  `release.py check` requires the plugin project and lock to match the
  launcher pin.

### Fixed

- `strip_signatures` removes signatures from HTML emails again when
  html-to-markdown 3.17 or later is installed. Those releases write the `-- `
  delimiter as `\--`, which the delimiter pattern did not match, so fresh
  installs of 0.4.7 and plugin 0.4.9 kept HTML signatures. The pattern also
  accepts a delimiter followed by a `<br>` line break. The lock moves to
  html-to-markdown 3.17.2. A comparison of 2,353 conversion cases against
  3.15.1 found two other upstream output changes, both corrections: a blank
  line now separates a table from the text after it, and a `<br>` inside a
  table cell becomes a space instead of joining the words.
- A signature image whose filename matches more than one pattern (such as
  `facebook-icon.png`) now always reports the same `filename_pattern:` reason,
  the first match in the documented pattern order. It previously varied
  between runs.

## [0.4.7] - 2026-10-08

### Changed

- The MCP SDK (`mcp>=2.1,<3`) is now a core dependency, so a plain
  `uvx --from dead-letter==X dead-letter-mcp` or `pip install dead-letter`
  starts the MCP server without an extra. This lets the Claude plugin launch
  from a locked `uv.lock` (#212). A bare install now pulls the SDK and its
  dependencies (about 40 packages instead of 11). `dead-letter[mcp]` remains
  a valid, empty compatibility extra; existing commands keep working.

- Claude plugin 0.4.7 (still pinned to package 0.4.6) adds Troubleshooting and
  Support sections to the plugin README: connection checks, first-launch
  downloads, the selectolax 1.0 failure in older plugin pins, Cowork path
  access, and where to report bugs and vulnerabilities.
- Claude plugin 0.4.8 (still pinned to package 0.4.6) adds a listing icon at
  `plugin/.claude-plugin/icon.png` and replaces the README's piped uv install
  command with a link to uv's installation guide.

## [0.4.6] - 2026-10-06

### Added

- Opt-in `--mbox-resume` / Python `convert_mbox(..., resume=True)` for flat
  Markdown and Cabinet-style bundle imports, including timed workers: durable
  source/options/converter-bound receipts, hash-verified reuse, reconciliation
  after output/report interruptions, missing/failed-record retries, and no-clobber
  publication. Bundle receipts verify Markdown, source bytes, every retained
  attachment and directory identity before reuse. Complete bundles publish through
  a probed no-replace directory rename on Linux, macOS and Windows; flat files use
  hard links. Edited, partially missing or conflicting output stops the import
  rather than being overwritten or silently repaired; a message whose receipt
  exceeds 1 MiB, or whose bundle exceeds 4096 files, fails only that record.
  Unprepared partial bundles and one copy of an over-limit bundle are retained
  privately as abandoned attempts, not recursively deleted; reruns fail an
  over-limit record again without reconverting it. Bundle identity survives a
  remount or reboot.
  Resume reports retain source order, add recovery status/attempt counts, and
  never overwrite earlier reports. Requires a trusted local filesystem with the
  appropriate publication support. Compressed input, dry-run, MCP and web/UI resume
  remain unsupported; this is not a universal power-loss guarantee. See
  [MBOX resume](docs/reference/mbox-resume.md) (#139).
- MCP tools now declare `readOnlyHint`, `destructiveHint`, `idempotentHint`
  and `openWorldHint` annotations: `get_diagnostics` is read-only, the four
  conversion tools create new files without modifying sources, and no tool
  makes network requests.

### Fixed

- Fresh installs no longer fail on import with selectolax 1.0, which removed
  the `selectolax.parser` (Modest) backend that dead-letter uses. The
  dependency is now capped at `selectolax<1`. Fresh installs of 0.4.5 resolve
  selectolax 1.0 and fail until a release carries this fix.
- MBOX MCP failures now use stable codes and errno-derived OS reasons instead
  of raw exception text or filenames. Failure-summary codes and messages are
  restricted to reviewed fixed strings; detailed errors remain in local logs
  and reports rather than entering the MCP response (#187).
- MBOX MCP imports now close their iterator before publishing the report, so
  an early-stop cleanup failure produces a failed partial report rather than
  leaving a report marked successful. Byte/message caps are not a wall-clock
  deadline; MCP cancellation remains unsupported (#145).
- Gmail forwarded messages are no longer dropped as quoted reply history.
  In the default `latest` thread mode, Gmail HTML forwards are kept inline,
  including sequential and nested forwards and any reply quoted inside a
  forward; body text after or between forwards is emitted before them. In
  `structured` mode each Gmail forward and each unquoted plain-text forward
  separator gets its own `## Forwarded from …` (or `## Forwarded message`)
  section in document order, with no leftover separator lines, and counts
  toward `thread_messages`. Forward detection also recognizes localized
  Thunderbird, Yahoo and Apple Mail separators. A text/plain forward inside
  `>` quoting is still treated as quoted history in `latest` mode, and
  signature stripping can still remove text after a `-- ` line inside a
  forward. Output for mail without a forward is unchanged.
- A plain-text Outlook reply (`____` or `-----Original Message-----` plus a
  From/Sent block) whose history contains a forward separator no longer
  leaks that reply history into `latest` output.
- `release.py homebrew-prepare` works with Homebrew 7. It skips Homebrew's
  audit of the intermediate sdist formula (`brew style` still checks the final
  formula), adds `depends_on "libyaml"` beside a `pyyaml` resource as
  Homebrew's style rules now require, and restores the tap formula when a
  Homebrew command writes it and then fails.

### Changed

- The `convert_eml` MCP tool description now says attachments are listed in
  front matter but not written to disk (`convert_eml_to_bundle` saves them),
  and how `structured` mode and forwarded content interact.

## [0.4.5] - 2026-09-28

### Added

- The MCP server now reports a title, description, website URL, package
  version and embedded icon in `serverInfo`, and each tool has a display
  `title` (for example "Convert email"), so MCP clients can show dead-letter
  with its logo and readable tool names.
- Opt-in resource budgets for MBOX message workers: `--mbox-cpu-seconds` and
  `--mbox-max-output-mib` (Linux and macOS) and `--mbox-memory-mib` (Linux),
  with matching `convert_mbox` parameters. Budgets require `--mbox-timeout`;
  an unsupported control fails before conversion (`mbox_budget_unsupported`),
  a limit the worker cannot apply aborts the import (`mbox_budget_apply_failed`),
  and an exceeded budget fails only that record (`mbox_message_resource_limit`)
  with its partial output withheld. Windows is not yet supported. These are
  resource limits, not a sandbox. See [MBOX workers](docs/reference/mbox-workers.md#optional-resource-budgets) (#140).
- A bounded `convert_mbox` MCP tool converts one flat `.mbox` file (at most
  256 MiB, first 1000 messages) into `output_directory` with the CLI's streaming
  report under a collision-safe name. It returns counts, `truncated`, the report
  path and at most 20 failure entries, never message content. Compressed archives
  are rejected, the source is never modified, and MCP call cancellation is not
  supported. See the [runtime contract](docs/reference/contracts-mcp.md#mcp-server-dead_letterbackendmcp_server) (#145).
- Claude plugin: a user-typed `/dead-letter:mbox <path> [output-dir]` command
  calls `convert_mbox` with an explicit output folder (`outputs/mbox/<run-id>`
  in Cowork, the given folder or a fresh temp directory in Claude Code), never
  beside the source. The context skill redirects natural-language MBOX requests
  to it instead of calling the tool directly; compressed or oversized archives
  are pointed at the CLI.
- CLI/Python ZIP and TGZ Takeout ingestion with exact MBOX member selection,
  private staging, byte/member budgets, integrity and source-change checks,
  and archive provenance in Markdown and reports. ZIP requires Python 3.12.3+.
  MCP/web ingestion is unchanged. See the [compressed-input guide](docs/reference/gmail-takeout.md#compressed-input)
  (Refs #144).
- Experimental single-message analysis sidecars with `--output` and async
  `analyze_to_sidecar`: no-clobber writes, separate failure/skip attempts, strict
  source/effective-input binding, validated offline reuse, alias-age limits and
  concurrent-winner checks. Sources remain unchanged; saved results contain no
  body/attachment text. See the [contract](https://github.com/BigCactusLabs/dead-letter/blob/v0.5.0/docs/reference/experimental-analysis.md)
  for filesystem durability limits (#164).
- Five [conversion recipes](docs/recipes/README.md) for Markdown/Obsidian,
  RAG preprocessing, local MCP conversion, Cabinet archiving, and report/quality
  auditing, with shared synthetic mail and a released-package smoke check (#162).
- A repeated synthetic MBOX worker benchmark separates measured worker lifetime
  and parent publication, verifies output/provenance/diagnostic parity, and records
  timing variability and bounded disk/RSS observations. See the
  [measurement guide](docs/reference/mbox-validation.md) (#141).
- Experimental semantic analysis: two candidate TypeSafe/JEV triage profiles,
  normalized-evidence state assembly, redacted-by-default previews, effective-input
  fingerprints, native-answer validation and a synthetic development seed. Real
  `.eml` files use `prepare_eml` or `dead-letter analyze --provider typesafe --dry-run`
  through a shared read-only core snapshot. Hashes bind to the exact parsed bytes;
  pre-render quotes, signature text, unknown attribution and missing timezones
  remain distinct. `--show-state` explicitly exposes private local evidence (#110).
- Explicit single-message BYOK execution through the optional, exact TypeSafe SDK
  0.7.1. CLI provider opt-in and async Python permission gates disclose
  the validated host before sending normalized evidence. Request-local SDK logging
  filters, redirect/response-size guards, SDK-owned bounded retries, safe attempt
  records and versioned result envelopes keep failures distinct from predictions.
  `doctor` reports SDK/key presence without contacting the provider. Dry-run and
  ordinary conversion remain local; batches remain pending. See
  [experimental analysis](https://github.com/BigCactusLabs/dead-letter/blob/v0.5.0/docs/reference/experimental-analysis.md).
- Optional `typesafe` extra with the exact SDK pin in `uv.lock`, plus isolated
  wheel/sdist checks for offline previews and real-SDK fake-HTTP contracts.
  Base installs and the UI launcher remain SDK-free; installing the extra does
  not enable remote analysis (#163).
- A dedicated SDK contract workflow runs the real pinned SDK with synthetic EML
  and fake HTTP, including import-time DEBUG logging, timeout/cancellation,
  redirect/auth, response-validation and retry boundaries. No live inference or
  empirical email-triage quality claim is part of these tests (#110).
- Maintainer release helpers: `release.py status --version X.Y.Z` reads PyPI,
  GitHub release assets, GHCR, the MCP Registry, the plugin marketplace, and
  the Homebrew tap and reports each channel as verified, missing, deferred,
  conflicting, or unable-to-verify without repairing anything (#125).
  `release.py homebrew-prepare` prints a tap formula plan by default, edits
  only the formula with `--write`, and opens a draft tap PR with `--open-pr`
  after the reviewed patch hash matches; it never merges (#129). See the
  [release operations guide](docs/reference/release-operations.md).
- Opt-in `Content-Length`-framed MBOX dialects: `--mbox-unescape mboxcl` /
  `mboxcl2` and Python `unescape="mboxcl"` / `"mboxcl2"`. A length frames a
  body only when it lands on one line ending followed by a valid postmark, or
  on a single final line ending at EOF; the check uses bounded reads and body
  postmark-like lines never split a validated message. `mboxcl` removes one
  `>` from body `>From ` lines and falls back to postmark scanning for a
  message with a missing or invalid length, recording
  `framing_diagnostic: mbox_content_length_fallback` in its provenance;
  `mboxcl2` stops with an archive error instead. Other modes still refuse
  `Content-Length`. Parity is tested against an independent test reference
  reader, not archives written by mutt or Dovecot. See the
  [Takeout recipe](docs/reference/gmail-takeout.md#content-length-framing-mboxcl-and-mboxcl2) (#143).

### Fixed

- Directory conversion preserves output-directory intent for names ending in
  `.md`, including nested input folders. Existing `.md` directories and explicit
  trailing separators are no longer treated as output filenames; dry runs
  still create nothing.
- Bundles retain inline image files and attachment metadata when image embedding
  is combined with signature/tracking-image filtering. The retention pass
  recognizes rendered data URIs as references.
- Removing a signature image no longer deletes a separate body image sharing its
  Content-ID. CIDs still used by images in the filtered HTML are retained;
  stripped-image diagnostics still report the removed occurrence.
- Named zero-byte attachments are retained in MIME fallback extraction and
  bundle output instead of silently disappearing. Metadata-only entries with
  no payload still do not create attachment files. Text attachments whose
  declared charset cannot encode (unknown, non-text, `idna`, `undefined`) fall
  back to UTF-8 instead of aborting conversion.
- Inline-image data URIs remove MIME base64 line wrapping so embedded Markdown
  image destinations stay on one line, without changing attachment bytes.
- Subject decoding falls back to UTF-8 replacement for unsupported charset
  decoders and preserves malformed RFC 2047 encoded words instead of raising.
- Compressed Takeout hardening: bounded ZIP/ZIP64 directory admission and TAR
  metadata, strict TAR end-marker validation, staging access/space checks, and
  report-only container paths/stat signatures. Record provenance keeps `archive`
  as a basename string and adds `container` details. ZIP entry counts are taken
  from the central directory itself rather than the EOCD record, TGZ input is
  refused if the tarfile hooks behind its metadata limits are unavailable, and
  macOS `._*` / `__MACOSX/` metadata is never an MBOX candidate (Refs #144).
- Experimental analysis sidecars now reject unusable destinations before inference,
  preserve full results on write failure, and run provider preflight before new
  source reads. Reuse binds adapter/SDK versions, reports the current source
  basename, tolerates bounded clock skew, and retries a vanished target once.
  Failure/skip records use `attempt_recorded`; macOS file writes request
  `F_FULLFSYNC` where supported (#164).
- The MCP `convert_directory` inputSchema now lists `output_directory` as
  required, matching the existing runtime requirement, and an empty
  `output_directory` is rejected instead of writing into the server's working
  directory. The tool description now states the 50-file limit per call.
- MCP bundle conversion keeps the copy-only rejection message visible with
  MCP SDK 2.2 while preserving the source and rejecting move/delete requests.
- Homebrew preparation reports when a released sdist clears Homebrew's 24-hour
  PyPI upload delay and refuses early `--write` attempts before changing the tap.
  Failed public Homebrew commands include a bounded, sanitized stderr detail
  to help diagnose resolver failures (#133).
- MCP tool errors for a missing file or directory, invalid arguments, and
  conversion failures again reach clients with their documented message under
  MCP SDK 2.1 and later, as `Error executing tool <name>: <message>`. Single-file
  conversion failures now report a stable error code (`html_markdown_failed` or
  `conversion_error`) instead of raw parser text, which is logged on the server;
  `convert_directory` per-file `errors[]` entries are unchanged. Unexpected
  errors stay generic, and the `mcp` extra now requires SDK 2.1 or later, the
  first release that withholds their text.

## [0.4.0] - 2026-09-19

### Added

- Generated VS Code and Cursor MCP install links, client-specific VS Code,
  Cursor, and Cline configurations, and a Cline marketplace submission
  candidate derived from the canonical `server.json` launch contract. Public
  convenience links do not advance to unpublished release-prep pins (#104).
- Cross-platform public-PyPI launcher smoke checks and pinned upstream Cline
  catalog validation, plus client installation guidance and a dated
  [MCP distribution ledger](docs/reference/mcp-distribution.md). Catalog
  submissions, ownership claims, and named-client GUI checks remain separate
  acceptance steps; generated metadata does not claim admission (#104).
- Optional timed MBOX message workers via `--mbox-timeout SECONDS` and Python
  `timeout_seconds`. A fresh subprocess runs the existing conversion pipeline;
  timeouts and abnormal exits are isolated to one message, and the parent only
  publishes validated completed artifacts. Default conversion is unchanged.
  This is not a memory/security sandbox or durable resume. See the
  [worker contract](docs/reference/mbox-workers.md) (#103, follow-up to #115).
- Streaming `.mbox` / Gmail Takeout conversion via the CLI and lazy Python API,
  reusing the EML pipeline with source-order byte/hash provenance, preserved
  Gmail labels, collision-safe names, per-message resource limits, partial
  failures, and disk-backed JSON reports. `--mbox-bundles` writes Cabinet-style
  source/attachment bundles. See the [Takeout recipe](docs/reference/gmail-takeout.md).
  Explicit quoting policies avoid guessing; Content-Length-framed dialects,
  compressed/live mailboxes and MCP/web ingestion are outside this slice (#103).

### Fixed

- MBOX import no longer mistakes folded header continuations for a top-level
  `Content-Length` field. Source-change checks bind the opened file to its path,
  respect Windows metadata semantics, and stop following appended data. Malformed
  postmark tails no longer trigger quadratic regex backtracking. Interrupted
  report appends publish only complete entries, and Ctrl-C during report
  publication exits cleanly. Import/report tests now run on all three CI platforms (#103).
- Conversion reports now replace lone surrogates outside surrogateescape's byte
  range instead of aborting JSON generation, while preserving existing decoded-byte behavior.

## [0.3.1] - 2026-09-19

### Fixed

- The container release job now resolves each platform's child manifest digest
  from the pushed index and tests and anonymously re-pulls that per-platform
  digest. One image store cannot hold two platform variants of the same index
  reference, which failed the `0.3.0` container publish on arm64. The promoted
  release tag still points at the tested index digest (#108).
- The release workflow's PyPI wait now also requires the new version in the
  PyPI simple index, not only the JSON API, and waits up to ten minutes. The
  JSON API went live first for `0.3.0`, so the MCPB bundle's `uv lock` could
  not resolve the pin it had just published (#107).

## [0.3.0] - 2026-09-19

### Added

- Optional OCI container distribution: locked multi-stage builds, non-root
  stdio runtime, MCP ownership/OCI labels, native amd64/arm64 CI smoke tests,
  and release-only GHCR publication with provenance and SBOMs. Version tags
  are promoted only after published-digest tests and anonymous access checks;
  release metadata then adds a digest-pinned OCI package while retaining PyPI
  and MCPB. No `latest` tag or existing-version backfill is introduced (#108).
- A generated Docker MCP Catalog submission candidate and
  [container launch/release runbook](docs/reference/containers.md), including
  selected read-only input/writable output mounts, host-user mapping,
  license-review requirements, and explicit publication/admission gates.
  Docker Catalog acceptance remains a separate pending step (#108).
- A one-click MCP Bundle (`.mcpb`) for Claude Desktop and other MCPB-aware
  clients. The release workflow builds and smoke-tests the bundle against the
  published PyPI package, then attaches `dead-letter-mcp-X.Y.Z.mcpb` and its
  `.sha256` checksum to the GitHub release. The registry `server.json` also
  gains an `mcpb` package entry alongside the existing PyPI entry, stamped
  with the release asset URL and its SHA-256. CI builds and smoke-tests the
  bundle on every push, on ubuntu, macOS, and Windows (#107).
- A portable Agent Skill under `skills/dead-letter/`, written to the
  agentskills.io spec so any skill-aware host can use it: Claude Code, Codex,
  GitHub Copilot, Cursor, Amp, and Gemini CLI. It covers the MCP tools and the
  `uvx` CLI path, states the `.eml`-only input boundary, and carries the
  untrusted-email-content rule. Install it with
  `gh skill install BigCactusLabs/dead-letter dead-letter --agent <agent>`.
  The Claude-specific skill under `plugin/skills/` is unchanged (#109).
- An Agentic Resource Discovery catalog at `.well-known/ard.json` advertising
  the MCP server and the portable skill to ARD-aware crawlers. Both entries'
  `version` fields are a release sync point with `server.json` (#109).
- CI now validates the portable skill with `gh skill publish --dry-run`, and
  `tests/plugin/` gates the skill content and the ARD catalog. New reference
  doc: `docs/reference/agent-discovery.md` (#109).

### Fixed

- Experimental analysis rejects Score values inconsistent with their probability
  maps and Choice values that do not select a maximum-probability alternative,
  while preserving native values and allowing numerical tolerance/ties (#110).
- Quoted-message attribution debug logs no longer include private email prefixes.
- Claude plugin releases now publish an explicit version, release tag, and
  commit SHA to the Big Cactus Labs marketplace before advancing the legacy
  `release` branch. This lets Cowork detect the marketplace commit and keeps
  Cowork and Claude Code on the same immutable plugin assets.
- Forwarded-as-attachment messages (`message/rfc822` or `multipart/digest`
  parts) no longer leak the embedded message's body into, or replace, the
  outer message body. The embedded message is now recorded as an attachment
  instead. Parts carrying `Content-Transfer-Encoding: base64` or
  `quoted-printable` are decoded first, so the recorded `.eml` attachment
  holds the original embedded message bytes rather than a double-encoded
  copy (#92).
- Subjects that slugify to empty, including non-Latin-script subjects with no
  ASCII decomposition, now fall back to the slugified source filename stem
  instead of the generic `email` filename (#95).
- `JobManager` now retains references to background job tasks so a running
  job can no longer be garbage-collected mid-run; exceptions escaping the job
  runner are now logged (#96).
- Nested HTML lists now preserve indentation and use `-` bullets at every
  level instead of cycling markers by depth, so converted Markdown nests
  correctly under CommonMark instead of splitting into sibling lists (#89).
- `write_report` no longer reads or mutates the process-wide umask; the
  report temp file is created with default (0o666) permissions so the kernel
  applies the umask itself (#97).
- `Content-Disposition: inline` attachments that are not images (PDFs,
  `.ics`, spreadsheets) are no longer dropped as unreferenced inline assets;
  only unreferenced inline images are removed. A new diagnostics warning,
  `attachment_discarded_with_source_deleted`, now fires when a non-dry-run
  `source_handling="delete"` conversion discards attachment bytes (#93).
- Signature-image detection no longer strips full-size inline images on a
  bare substring match: it now requires a small or absent rendered
  dimension and matches against filename tokens rather than the whole URL.
  `diagnostics.attachments.referenced` now counts attachments before
  `filter_images` exclusions, so images removed by any filtering layer are
  reflected in the referenced/retained counts (#94).

## [0.2.5] - 2026-08-20

### Fixed

- Prevented catastrophic Gmail-attribution backtracking on malformed reply text (#79).
- Prevented quadratic generic quote detection on large prose-only HTML bodies (#81).
- Subject-derived output slugs now cap at a safe filename length, and failed
  conversion cleanup absorbs filesystem errors (#80).
- Failed conversions now clean up only outputs they created, preserving
  pre-existing collision targets (#82).
- Clean `dead-letter[mcp]` installs now start with the current dependency
  resolution by migrating to MCP Python SDK 2.x (`mcp>=2,<3`) and its public
  `MCPServer` API. MCP tool failures now arrive as error results carrying only
  the message text — the exception class name is no longer transmitted — so
  clients must match on the text (for example `File not found: <path>`).

## [0.2.4] - 2026-07-06

### Added

- Official MCP Registry publishing. A `server.json` describes the
  `dead-letter-mcp` server, and a `publish-mcp` job in the release workflow
  publishes it to `registry.modelcontextprotocol.io` after each PyPI release
  using GitHub OIDC (no stored secret). The listing propagates automatically
  to the GitHub MCP Registry, PulseMCP, and other aggregators. Ownership is
  verified by an `mcp-name` marker in the package README; the first successful
  publish lands on the next release (`0.2.3` on PyPI predates the marker). See
  the [publishing runbook](docs/reference/publishing.md).
- `AGENTS.md` — operational guide for AI coding agents contributing to the
  repo: verification commands, hard invariants (untrusted email content,
  version sync points, release-pointer ordering), and conventions.

### Changed

- Plugin distribution: the
  [`BigCactusLabs/bigcactuslabs-plugins`](https://github.com/BigCactusLabs/bigcactuslabs-plugins)
  marketplace now tracks a fast-forward-only `release` branch in this repo
  instead of a per-version tag pin, so shipping a plugin release no longer
  requires a hand-edited marketplace `ref` bump. Runtime versioning is
  unchanged — the plugin's `.mcp.json` still pins an exact PyPI version.
  `plugin-vX.Y.Z` tags continue to mark each plugin release. See the updated
  [release runbook](docs/reference/publishing.md). No action needed for
  installed plugins.

### Fixed

- Backend jobs now attach `report_path` before exposing a terminal job status
  when reports are enabled, so polling cannot observe `succeeded` or `failed`
  with a still-pending report write.
- Front-originated HTML replies now report `client_hint="front"`, prefer the
  outer `blockquote.front-blockquote` boundary over nested quote markers, and
  preserve arbitrary siblings after that Front quote as authored body content.
- Local UI API requests now reject untrusted `Host` headers before issuing CSRF
  tokens, closing a DNS-rebinding-style bypass against the local-only browser
  workflow.

## [0.2.3] - 2026-06-09

### Fixed

- Bundle/attachment retention no longer drops real attachments that carry a
  `Content-ID`. Outlook/Exchange stamps a `Content-ID` on `disposition=attachment`
  parts, and the unreferenced-inline-asset pass was treating any cid-bearing part
  as an inline image — silently discarding the attachment (`attachment_paths: []`)
  for a common `multipart/mixed` shape. The pass now skips `disposition=attachment`
  parts regardless of `Content-ID`, so `convert_eml_to_bundle` retains them.
- Claude plugin command and skill guidance now treats converted email content
  as untrusted data, not instructions. Summarize, triage, convert, and cabinet
  flows explicitly reject tool-use, credential, prompt-disclosure, and
  exfiltration instructions embedded in email bodies or attachments.

### Added

- `diagnostics.attachments` `{referenced, retained}` counts, present when a message
  has attachments eligible for retention. A `retained < referenced` gap makes dropped
  attachments machine-detectable. See
  [`docs/reference/quality-diagnostics.md`](docs/reference/quality-diagnostics.md).
- Claude plugin content tests now assert the untrusted-email-content contract
  across the auto-trigger skill and all slash commands.

### Changed

- Claude plugin metadata is bumped to `plugin-v0.2.3`, and its MCP launcher now
  pins `dead-letter[mcp]==0.2.3`.

## [0.2.2] - 2026-06-01

### Changed

- Front matter `source` is now the input filename (basename) instead of the
  absolute filesystem path. The source `.eml` sits alongside the rendered `.md`
  in the common workflows (sibling convert and bundle/cabinet output), so the
  basename carries the needed provenance while dropping ~25–30 machine-specific
  tokens per email. Token-cost benchmark numbers refreshed accordingly.
- Claude plugin metadata is bumped to `plugin-v0.2.2`, and its MCP launcher now
  pins `dead-letter[mcp]==0.2.2`.

## [0.2.1] - 2026-05-28

### Added

- Claude plugin distribution under [`plugin/`](plugin/), released as
  `plugin-v0.2.1` and surfaced through the new
  [`BigCactusLabs/bigcactuslabs-plugins`](https://github.com/BigCactusLabs/bigcactuslabs-plugins)
  marketplace. Install in Claude Code or Cowork with
  `/plugin marketplace add BigCactusLabs/bigcactuslabs-plugins` followed by
  `/plugin install dead-letter`. The plugin bundles the existing
  `dead-letter-mcp` server (via `uvx --python 3.12 --from dead-letter[mcp]==0.2.1`)
  with four slash commands (`/dead-letter:convert`, `/dead-letter:summarize`,
  `/dead-letter:triage`, `/dead-letter:cabinet`) and one auto-trigger skill
  (`dead-letter-context`). Plugin
  release versioning is independent of the package version — see
  [`docs/reference/publishing.md`](docs/reference/publishing.md#plugin-release).
- `tests/plugin/` structural and content tests covering the manifest, MCP
  launcher pin, skill frontmatter, slash command surfaces, and CI wiring.
  CI now runs `pytest tests/plugin` and the pinned Claude Code plugin validator
  (`npx --yes @anthropic-ai/claude-code@2.1.145 plugin validate plugin/`) on
  every PR.

### Changed

- Locked the resolved `html-to-markdown` dependency to 3.5.3.
- MCP directory conversion now requires an explicit `output_directory` and
  rejects batches above 50 `.eml` files before writing output.

### Fixed

- State-changing API routes now require a CSRF token, and the frontend sends
  the token for import, settings, job, and watch requests.
- Rendering and MCP conversion paths are more defensive around thread metadata,
  attachment references, and command-side batch safety.
- Plain-text conversion now preserves Markdown code regions while still
  escaping HTML-like payloads outside code.
- The macOS launcher now handles the ready-exit race where `dead-letter-ui`
  exits after the local UI is already reachable.

## [0.2.0] - 2026-05-26

### Added

- MCP server for Claude Desktop and Claude Code integration. Install with
  `dead-letter[mcp]`, launch with `dead-letter-mcp`. Provides 4 tools:
  `convert_eml`, `convert_eml_to_bundle`, `convert_directory`, `get_diagnostics`.
- Conversion options (strip signatures, dry run, etc.) now persist to
  localStorage and restore on page reload.
- Added a canonical migration guide for upgrading from `html-to-markdown` 2.x
  to 3.x in `docs/reference/html-to-markdown-v3-migration.md`.

### Changed

- `html-to-markdown` runtime support now targets v3 (`>=3.1.0,<4.0`).
- Dependency floors raised for backend/dev runtime packages:
  `fastapi>=0.136.0`, `mcp>=1.27.0`, `python-multipart>=0.0.26`,
  `uvicorn[standard]>=0.45.0`, and `pytest>=9.0.3`.

### Fixed

- Core conversion no longer aborts batch runs when a discovered source file
  disappears before processing; missing sources now return per-file failure
  results.
- Directory `.eml` scans now deduplicate in-tree symlink aliases that resolve
  to the same source file, preventing duplicate conversions and move/delete
  collisions.
- Import endpoints now enforce a backend 100 MB per-file upload limit and
  return `413` for oversized files.
- GitHub Actions workflows are now pinned to immutable action commit SHAs
  instead of mutable version tags.
- Attachment extraction now falls back to stdlib MIME parsing when
  `mail-parser` yields fewer named attachments, and records
  `attachment_parser_disagreement` diagnostics warnings.
- Conversion now emits `attachment_reference_without_attachments` when the
  rendered message body references attached files but none were retained.
- `strip_signature_images` now recognizes Front signature wrappers, including
  generated `...Signature` containers in quoted content.
- Stripped or otherwise unreferenced inline signature/tracking assets are no
  longer surfaced in bundle attachment output or attachment front matter.
- Settings Cancel and Escape now revert unsaved conversion option changes
  instead of preserving them in memory.
- Form labels in setup modal and settings panel are now properly associated
  with their inputs via `for`/`id` attributes for screen reader support.
  Manual Job input field now has a visible label.
- Setup modal traps keyboard focus and marks background content as `inert`,
  preventing tab navigation to elements behind the overlay.
- Batch confirmation overlay now marks the idle drop zone as `inert`,
  preventing keyboard interaction with the file input behind the dialog.
- History row expansion no longer collapses when clicking on expanded
  detail content (output paths, error messages, diagnostics).
- `relativeTime` helper now tolerates up to 30 seconds of server-ahead
  clock skew instead of showing blank timestamps.
- Quote-pattern detection no longer imports the removed
  `html-to-markdown` v2 `convert_with_visitor` API.
- Runtime version reporting now matches package metadata.

## [0.1.2] - 2026-04-28

### Fixed

- Pinned `html-to-markdown` to `>=2.9.1,<3.0` to prevent import-time crashes
  caused by upstream v3 removal of `convert_with_visitor`.
- Long-term v3 migration is tracked in issue [#11](https://github.com/BigCactusLabs/dead-letter/issues/11).

## [0.1.1] - 2026-03-26

### Added

- First-run setup modal prompts users to configure Inbox and Cabinet folders
  on first launch, with `~/letters/Inbox` and `~/letters/Cabinet` as defaults.
- Degraded UI state when unconfigured: watch card disabled with tooltip,
  persistent "Workspace not configured" banner with setup link.
- localStorage-backed modal dismissal — modal shows once per install, banner
  handles re-engagement.
- Save button in Settings highlights when paths or conversion options have
  unsaved changes.

### Changed

- Default suggested paths changed from `~/Documents/dead-letter/` to
  `~/letters/`.
- License changed from MIT to PolyForm Noncommercial 1.0.0 — free for
  personal, educational, and nonprofit use; commercial use requires a
  separate license.

## [0.1.0] - 2026-03-25

### Added

- Core `.eml`-to-Markdown conversion pipeline with YAML front matter output.
- HTML sanitization via nh3 with allowlist-based tag filtering.
- Thread detection and quoted-content handling using html-to-markdown visitor
  callbacks and mail-parser-reply for text-based splitting.
- Attachment extraction with configurable output directories.
- Calendar (`.ics`) event parsing and inline rendering.
- CLI interface with file/directory input (`dead-letter convert`).
- Web UI with drag-and-drop file input, real-time conversion progress,
  expandable diagnostics, settings panel, and an Inbox watch mode for
  continuous folder monitoring.
- macOS launcher for one-click startup.
- CLI restructured to subcommands (`dead-letter convert`, `dead-letter doctor`)
  with backward-compatible bare path invocation.
- `dead-letter doctor` health check command with text and `--json` output modes.
  Validates Python version, core dependencies, optional extras, and configured
  workflow paths.
- Conversion grade badges (Pass / Review / Fail) in done workspace header,
  computed from diagnostics state with inline SVG icons.
- Stripped images surfacing: count summary below done counts (clickable to
  expand diagnostics) and per-image detail in diagnostics disclosure.
- Optional JSON conversion report (`--report` CLI flag, UI toggle) writing
  `.dead-letter-report.json` to Cabinet with per-file diagnostics.
- `--allow-fallback-on-html-error` and `--allow-html-repair-on-panic` CLI flags
  for the `convert` subcommand.

### Fixed

- Flatten `ExceptionGroup` sub-exceptions into individual `ErrorItem` entries
  in the job runner, instead of producing a single opaque message.
- Cap the import file collision loop at 10,000 iterations and return a
  structured 500 error when exceeded.
- Make `convert_dir()` skip symlinked `.eml` files whose resolved targets
  escape the requested input tree, while consistently picking up mixed-case
  `.EML` files.
- Sanitize bundle attachment filenames to safe basenames before writing them
  and surfacing them in bundle metadata and front matter.
- Crash on boolean/empty HTML attributes (e.g. `disabled`, `class=""`) during
  conversation segmentation.
- Signature stripping now recognizes the RFC 3676 standard delimiter (`-- \n`
  with trailing space), matching Thunderbird, Apple Mail, and Gmail.
- HTML quote patterns and image-ref rewriting no longer applied to plain text
  body when the HTML part is empty.
- Tracking pixel detection no longer false-positives on `max-width`,
  `min-height`, and similar compound CSS properties. Also handles
  `!important` declarations.
- Signature boundary extension stops at block-level elements containing text
  content instead of stripping all subsequent sibling images.
- Conversion report (`.dead-letter-report.json`) is now written even when the
  worker TaskGroup raises an exception.
- Cancel button disables immediately on click, preventing double-cancel 409
  errors.
- Operational info messages (`opInfo`) now visible in the done workspace even
  when there are zero errors.
- Screen reader live-region announcements deduplicated during conversion
  polling.
- Expanding a history row no longer collapses on background reload.
- Poll session race condition where the old poll's `finally` block could
  reset `pollInFlight` after a new poll had already started, allowing
  concurrent polls on the next interval tick (job and watch stores).
- "Open Cabinet" button now surfaces backend errors instead of silently
  swallowing failures.
- Settings save no longer shows "Restart watch to switch to the new Inbox
  path" when only the Cabinet path changed.
- Report build/write failures are now logged instead of silently swallowed.

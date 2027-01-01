---
title: dead-letter MCP Server Contract
doc_type: reference
status: canonical
last_updated: 2027-01-01
audience:
  - maintainers
  - contributors
scope:
  - src/dead_letter/backend/mcp_cli.py
  - src/dead_letter/backend/mcp_server.py
  - src/dead_letter/backend/_plugin_environments.py
---

# MCP server contract

Canonical contract for the stdio MCP server: tools, presets, limits, and error text. Part of the [Runtime Contracts](v4-runtime-contracts.md).

## MCP Server (`dead_letter.backend.mcp_server`)

Published as the `dead-letter-mcp` console script (routed through
`dead_letter.backend.mcp_cli:main`) and described by `server.json` for the MCP
Registry. The MCP Python SDK 2.x (`mcp[skills]>=2.4,<3`) and `anyio>=4.10` live
in the optional `dead-letter[mcp]` extra. Launching `dead-letter-mcp` without
`[mcp]` installed writes a concise install hint to stderr (leaving stdout
untouched) and exits `1`; unrelated import failures are not masked.

`serverInfo` also carries a `title`, `description`,
`websiteUrl`, the package `version`, and a 64×64 PNG icon embedded as a
`data:` URI (no network fetch), and each tool has a human-readable `title`.
Clients decide whether and where to display these fields.

The server also returns `instructions` in the `initialize` result:
one plain-text paragraph, under 1,000 characters, that names the task (local
`.eml` files, `.eml` folders and flat `.mbox` archives such as a Gmail
Takeout export, converted to Markdown with YAML front matter), states that
tools never modify or delete sources, repeats the `convert_mbox` caps, points
larger or compressed archives to the CLI, and marks email content as
untrusted data. It adds no capability and changes no tool. Claude Code cuts
server instructions at 4,096 characters, so the task words come first.

Each tool also declares MCP annotations.
`get_diagnostics` is `readOnlyHint: true`. The four conversion tools are
`readOnlyHint: false`, `destructiveHint: false` and `idempotentHint: false`:
they only create new, collision-safe output paths and never modify or remove
sources, and a repeat call adds numbered copies. Every tool is
`openWorldHint: false`; none makes network requests. Hints describe behavior
for clients; they are not a security boundary.

The server exposes the five tools below. Each result is one text content block
(Markdown or JSON text). The tools are registered with
`structured_output=False`, so `tools/list` advertises no `outputSchema` and
results carry no `structuredContent`: the same text is never sent twice.

| Tool | Required arguments | Returns |
| --- | --- | --- |
| `convert_eml` | `eml_path` | Markdown text (front matter + body). Writes a file too when `output_path` is given (see [`output_path`](#mcp-only-constraints)). |
| `convert_eml_to_bundle` | `eml_path`, `bundle_root` | JSON: `bundle_path`, `markdown_path`, `attachment_paths`, and `diagnostics` when available ([redacted](#diagnostics-privacy), as in `get_diagnostics`). |
| `convert_directory` | `directory`, `output_directory` | JSON: `total`, `successes`, `failures`, `output_paths`, `errors`. |
| `convert_mbox` | `path`, `output_directory` | JSON: `output_directory`, `processed`, `converted`, `skipped`, `failed`, `truncated`, `report_path`, `failures` (at most 20 of `index`, `code`, `message`), `failures_omitted`, and `message` when truncated. Never returns message content. |
| `get_diagnostics` | `eml_path` | Diagnostics JSON — `state`, `selected_body`, `segmentation_path`, `client_hint`, `confidence`, `fallback_used`, `warnings`, plus conditional `stripped_images`, `stripped_hidden_text` (count and reason labels only) and `attachments` (see [quality-diagnostics.md](quality-diagnostics.md)), [redacted](#diagnostics-privacy). Runs as a dry run: writes nothing, not even temporary files. |

All five accept `preset` (`default`, `clean`, `verbose`, `raw`) plus per-flag
overrides: `strip_signatures`, `strip_disclaimers`, `strip_tracking_pixels`,
`strip_hidden_text`, `strip_signature_images`, `strip_quoted_headers`, `embed_inline_images`,
`include_all_headers`, `include_raw_html`, `no_calendar_summary`, `thread_mode`,
and `thread_order`. An explicit flag overrides the preset; `None` leaves the
preset value in place.

Presets:

| Preset | Flags set |
| --- | --- |
| `default` | `strip_signatures`, `strip_tracking_pixels`, `strip_hidden_text`, `strip_signature_images` |
| `clean` | `default` plus `strip_disclaimers`, `strip_quoted_headers` |
| `verbose` | `include_all_headers`, `include_raw_html`; all stripping is off, `strip_hidden_text` included (hidden text preserved) |
| `raw` | none; all stripping is off, `strip_hidden_text` included (hidden text preserved) |

The presets control cleanup and formatting only, and come from the table the CLI
and Python share. `default` is also what the CLI does without `--preset` and what
Python's `ConvertOptions()` does. HTML recovery is not part of any preset; see
the first constraint below.

### MCP-only constraints

These differ from the CLI and the Python API:

- **HTML recovery is forced on.** `_resolve_options` sets
  `allow_fallback_on_html_error` and `allow_html_repair_on_panic` to `True` for
  every tool call, independently of the preset. The CLI and Python API keep both
  off unless asked. This is the only difference in the options of a `default`
  run, so MCP output can differ from the equivalent CLI run only when the HTML
  body cannot be converted as it is.
- **`convert_eml_to_bundle` is copy-only.** The inputSchema
  declares `source_handling` as the constant `"copy"` (also the default), so
  the SDK's argument validation rejects `"move"`, `"delete"` or any other value
  with `is_error=True` before the tool runs. Moving or deleting the source is
  available only in the Python API. The original `.eml` is never modified over
  MCP. An empty `bundle_root` is rejected. A leading `~` is expanded on the
  server host, and the destination is checked before the source is read and
  before any directory is created.
- **`convert_eml` checks `output_path` first.** When it is omitted, the
  conversion renders in memory and creates no files or temporary directories.
  A path that ends in `.md` (any case) names the output file. Any
  other path, an existing directory, or a path with a trailing `/` (or the
  platform separator) is a directory, so `notes.md/` creates a directory named
  `notes.md`. An empty string is rejected, a leading `~` is expanded, and the
  directory that would hold the file is checked, without creating it, before
  the source is read. Output names are collision-safe; existing files are
  never overwritten, and the tool returns the rendered Markdown directly
  without reading the written file back from disk.
- **`convert_directory` requires `output_directory`.** Unlike `convert_dir`, it
  has no in-place default. The inputSchema lists it as required, and an empty
  string is rejected.
- **Directory batches cap at 50 files.** `MCP_MAX_DIRECTORY_FILES = 50`; a larger
  directory is rejected before any conversion runs. The tree is walked once:
  confirmed macOS AppleDouble sidecars (`._*.eml` starting with the AppleDouble
  magic) are skipped and do not count toward the cap (real emails whose literal
  filename starts with `._`, unreadable `._*.eml` files, and zero-inode
  `._*.eml` entries—which are not opened during admission—remain counted and
  eligible for per-file reporting; entries that vanish, become non-regular, or
  change/escape while probing are dropped without reopening), the walk stops at the 51st `.eml` file, and the admitted files are the ones
  converted, so files added during the call are not picked up. Each admitted
  path is re-checked before it is opened; one that no longer resolves to a
  regular file inside `directory` (for example, swapped for an escaping
  symlink, a symlink loop or a FIFO), or that has disappeared, is a per-file
  `conversion_error`, is not opened, and the rest of the batch continues.
  Admission also records each file's device and inode (`os.stat`, following
  links). The file is read through one nonblocking descriptor that must be a
  regular file with that identity, so an entry swapped after the re-check (a
  FIFO, an escaping symlink, or a different file, including an editor's
  atomic save) is a per-file `conversion_error` and none of its bytes are
  read. If the file system reports a zero inode number at admission, the file
  still counts toward the cap. MCP reports a per-file `conversion_error`
  before opening it and continues with the other files. The identity check
  cannot detect inode reuse after deletion, hard links to the admitted file,
  in-place edits, or a replacement during the admission walk itself.
- **`convert_mbox` is bounded.** It reuses the CLI's MBOX
  importer with the default `preserve` unescape mode and default per-message
  limits. It exposes only `bundles` plus the conversion options above
  (including `dry_run`); unescape modes, worker timeouts and the per-message
  size override are CLI/Python-only.
  - `path` must be one existing, readable regular file whose name ends in
    `.mbox` (case-insensitive). Compressed archives, other suffixes and Apple
    Mail `.mbox` directories are rejected before any output is written. This
    limit is specific to MCP: the CLI and Python also convert compressed
    archives and [Apple Mail `.mbox` directories](contracts-cli.md#apple-mail-mbox-directories).
  - Paths are local to the server host and use the OS permissions of the user
    running the MCP server. `~` is expanded and symlinks are resolved. The tool
    can read a permitted source and write to a permitted output directory;
    it does not enforce an Inbox/Cabinet root or an MCP client root allowlist.
    For container deployments, the configured [mounts](containers.md) determine
    which host paths the server can access.
  - The archive must be at most `MCP_MAX_MBOX_BYTES` (256 MiB); a larger one is
    rejected before conversion. The cap is also enforced on the bytes actually
    read: if a record ends past 256 MiB (the file grew or was swapped after
    the check), conversion stops at that record. After iteration the source is
    re-stated; a changed device, inode, size or modification time fails the
    call. Both cases publish the partial report as `"failed"`.
  - Conversion stops after `MCP_MAX_MBOX_MESSAGES` (1000) records. The
    iterator is closed, nothing further is converted, and `truncated` is `true`
    when the last processed record ended before end of file. The rest of the
    archive is not converted; use the CLI. There is no resume.
  - `output_directory` is required and must not be an existing file. It is
    checked once, without creating it, before the source is read, also in a
    dry run. Output names are collision-safe, as in the CLI. Unless `dry_run` is set, a
    streaming report with the CLI's MBOX report schema (`job.id` `"mcp"`,
    `mbox_options.max_messages`, `mbox_options.truncated`) is written to
    `.dead-letter-report.json` in `output_directory`, or `-2`, `-3`, ... when
    that name exists; earlier reports are never overwritten. `dry_run` writes
    nothing and returns `report_path: null`.
  - The source archive is opened read-only and never modified, moved or
    deleted.
  - **Cancellation is cooperative.** When a client sends
    `notifications/cancelled`, conversion stops at the next check, between
    records and bounded archive reads; checks are at most every 20 ms. Markdown
    already written stays in place. Unless it is a dry run or no message was
    processed, a partial report with `job.status` `"cancelled"` lists the
    messages committed before the stop, with `mbox_options.truncated` `false`.
    There is no resume. The same session accepts further calls.
    - A blocked filesystem call or the in-process parsing of one message is
      not interrupted; cancellation takes effect after it returns.
    - A failure is never reported as a clean cancellation: if importer cleanup
      fails, the archive itself failed, or the source changed, the report is
      `"failed"`.
    - When the client disconnects or closes the server's stdin, the
      conversion stops the same way. The partial report is then best effort: a
      client or host that kills the process first leaves no report.
    - A cancellation that arrives as the last record finishes may be too late;
      the report is then an ordinary complete one.
  - **Progress is optional and throttled.** If the request carries a progress
    token, the server sends `notifications/progress` for the first processed
    entry, then at most every 0.25 seconds, and once at the end.
    `progress` follows the running `processed` count (matching the response's
    `processed` field, including a terminal archive-error entry if one occurs),
    `total` is always null (omitted on the wire) because the message count is
    not known in advance, and no `message` text is sent. Each progress send is
    bounded by a short timeout; if it times out or cannot be delivered, further
    progress updates are disabled for that call without failing conversion.
  - Byte and message caps are not a wall-clock deadline; parsing and
    filesystem I/O have no MCP time limit.
  - An unwritable output directory can fail during message writes and report
    publication rather than before conversion.

### Skills over MCP

From package `0.5.0`, the server also serves the portable
[Agent Skill](agent-discovery.md#skills-over-mcp) through the MCP Skills
extension, `io.modelcontextprotocol/skills`
([SEP-2640](https://github.com/modelcontextprotocol/modelcontextprotocol/pull/2640)).
It is instructions only: it adds no tool and changes no tool, limit or preset.
The Claude plugin (`plugin-v0.4.18`, pinning `0.5.0`) sets
`DEAD_LETTER_MCP_DISABLE_SKILLS=1` so its server serves tools only while its
own `dead-letter-context` skill stays authoritative.

- **One static file.** The catalog holds exactly `skill://dead-letter/SKILL.md`
  (`text/markdown`). Its bytes, size and `sha256:` digest are those of
  `skills/dead-letter/SKILL.md`. No script, template or directory on the host
  is exposed, and the Claude plugin's `dead-letter-context` skill is never
  served.
- **Methods.** `skills/list`, `skills/get`, `resources/list`, `resources/read`
  and `resources/directory/read` (on `skill://dead-letter`). An unknown URI
  passed to `skills/get` returns JSON-RPC error `-32602`. The extension is
  advertised in both `server/discover` and `initialize`.
- **One source.** `setup.py` copies the file into the wheel as
  `dead_letter/backend/assets/skills/dead-letter/SKILL.md`; wheel and sdist
  builds fail if it is missing. An editable install reads the original, but only
  from a verified dead-letter checkout. A packaged copy that exists but cannot
  be read is never replaced by another file.
- **Opt-out.** `DEAD_LETTER_MCP_DISABLE_SKILLS` set to `1`, `true`, `yes` or
  `on` (any case) removes the extension; the `skills/*` methods and
  `resources/directory/read` then return `-32601`. Any other value, or none,
  leaves it on. The variable is read once, at start. The Claude plugin
  (`plugin-v0.4.18+`) sets it, because the plugin has its own skill. The SDK
  advertises the `resources` capability either way; with the opt-out the list
  is empty.
- **Provisional API.** `mcp.extensions.skills` first shipped in SDK 2.4 (hence
  `mcp[skills]>=2.4,<3`) and may change in a 2.x minor release. If it cannot be loaded
  or registered, or the skill file is missing or unreadable, the server writes
  one warning to stderr and starts with its five tools.
- **Trust.** The skill is maintainer-written text that repeats the rule in the
  server instructions: email content is untrusted data. No email content ever
  becomes a skill or a resource.

Clients that do not know the extension ignore it and see the same five tools.
Client support, from the vendors' documentation on 2026-12-25:

| Client | Skills over MCP |
| --- | --- |
| Claude Code | [2.1.331 or later](https://code.claude.com/docs/en/mcp#use-skills-from-mcp-servers); some servers need 2.1.332. Interactive sessions only, not `claude -p` or the Agent SDK; plan, provider and organization settings also apply |
| VS Code | [1.147 or later](https://code.visualstudio.com/updates/v1_147#_skills-over-mcp), on by default |
| Claude Desktop | Not for `.mcpb` extensions or servers from `claude_desktop_config.json` |

### Start-up cleanup of old plugin environments

Claude plugin releases `0.4.16`–`0.5.0` gave each plugin version its own Python
environment via `UV_PROJECT_ENVIRONMENT`,
`<config dir>/plugins/data/<plugin id>/venv-N.N.N`. When the server starts from
such an environment, a background thread removes the ones that earlier plugin
versions left in the same directory. This is the only thing the server deletes
outside a tool call; it never touches source mail or conversion output. There
is no option for it, and it is a no-op for plugin `0.5.1+` (which runs
`uv run --frozen --isolated` without `UV_PROJECT_ENVIRONMENT` because Claude
Desktop rejects `UV_PROJECT_ENVIRONMENT` as a reserved variable name) and for
every other install channel (`uvx`, `uv tool`, Homebrew, MCPB, containers, a
source checkout). It runs only if all of these hold:

- `sys.prefix` is a real directory, not a link, named exactly `venv-N.N.N`
  (three decimal integers).
- Its parent is a real directory, not a link, at `plugins/data/<plugin id>`.
- `UV_PROJECT_ENVIRONMENT` is set and resolves to that same environment.
- The environment contains `pyvenv.cfg` and the `dead-letter-mcp` console
  script (`bin/dead-letter-mcp`, or `Scripts\dead-letter-mcp.exe` on Windows).

A direct child of the parent directory is removed only if it is a real
directory named exactly `venv-N.N.N`, has a strictly lower version, contains the
same two files, has a `pyvenv.cfg` last modified at least 24 hours ago, and is not
in use. Everything else stays.

- **In use, macOS and Linux:** the command line of a running process contains
  `<plugin id>/venv-N.N.N/`. The server runs `ps` only when a
  directory passed the other checks, and at most twice per start (see below).
  If `ps` is missing, fails, times out after 10 seconds or returns an
  unexpected listing, or the plugin ID has characters `ps` may rewrite, that
  run removes nothing.
- **In use, Windows:** `Scripts\python.exe` or `Scripts\dead-letter-mcp.exe`
  cannot be opened for writing (nothing is written), or the directory cannot be
  renamed.

Removal goes in this order:

1. Every environment that passed is renamed to `venv-N.N.N.removing-<pid>`
   beside the original. An existing name is never replaced.
2. On macOS and Linux, `ps` runs a second time for the original paths, to catch
   a process that started before the rename. An environment now in use gets its
   original name back. If this check fails, all of them do, and nothing is
   removed. If the original name exists again, the renamed copy stays and
   one stderr line names it.
3. An empty file named `.dead-letter-mcp-removal` is created in the renamed
   directory. If that fails, the directory gets its original name back.
4. The contents are deleted without following links, then the marker, then the
   directory.

A later start finishes an interrupted removal only if the `.removing-<pid>`
directory is a real directory and its marker is a regular file. Without the
marker it is never touched, whatever it contains, so a removal interrupted
before step 3 leaves a complete copy to delete by hand.

Limits:

- On macOS and Linux, a launcher of an older plugin version that has already
  validated its environment but not yet started the server is not visible to
  the check. That one start fails, and the next rebuilds the environment.
- Processes in another PID namespace, such as a container sharing the data
  directory, are not visible to `ps`.
- If the operating system refuses to delete a file, the remainder stays in the
  marked leftover and is retried at later starts.

The cleanup does not delay the MCP
handshake, writes nothing to stdout, and never stops the server: it writes one
line to stderr per directory removed and one per failure.

### Diagnostics privacy

`get_diagnostics` and `convert_eml_to_bundle` return a projection of the core
diagnostics, built from an allowlist. Email-derived text does not cross this
boundary:

- `warnings[]` entries keep a known `code`, but `message` is replaced with
  fixed, reviewed text for that code. The core message can quote parser errors
  or attachment filenames. A code the server does not recognize becomes
  `diagnostic_warning` with a generic message. `severity` is `info`, `warning`
  or `error`; anything else becomes `warning`. This includes the warnings for
  [encrypted, opaque S/MIME and AMP content](contracts-core.md#signed-encrypted-and-amp-messages):
  their fixed text says that the original is kept as an attachment when it is
  recoverable, and the omission notice in the Markdown names the attachment if
  there is one. The warnings for
  [Outlook TNEF parts](contracts-core.md#outlook-tnef-winmaildat-parts) have fixed
  text too: `tnef_unreadable`, `tnef_budget_exceeded`, `tnef_part_unreadable`,
  `msg_rtf_unreadable`, `msg_external_reference_attachment`,
  `msg_ole_attachment_skipped` and `msg_embedded_limit_exceeded`. The front matter
  `security`, `amp` and `tnef` values are never in the diagnostics, but are part of
  the converted Markdown.
- `stripped_images[]` entries contain only `category` and `reason`. The core's
  `reference` (an image URL, which can carry a tracking token, or a `cid:`) is
  dropped.
- `stripped_hidden_text` contains only `count` and `reasons`, and `attachments`
  only `referenced` and `retained`. All three conditional keys are omitted when
  the core omits them.
- Any other key the core may add is not returned.

The redaction applies only to these two MCP responses. Core diagnostics,
`dead-letter diagnostics` and JSON reports, including the report `convert_mbox` writes to
`output_directory`, keep the full details. The bundle paths, which contain
attachment filenames, and the converted Markdown are still returned.

### Directory success-JSON contract

`convert_directory` reports per-file failures inside a successful
`CallToolResult` (`is_error=False`). Each `errors[]` entry carries a stable
`error_code`, never raw exception text; there is no `error` key. A mixed
batch returns:

```json
{
  "total": 2,
  "successes": 1,
  "failures": 1,
  "output_paths": ["/output/good.md"],
  "errors": [
    {"file": "/input/failed.eml", "error_code": "html_markdown_failed"}
  ]
}
```

- Each failed file contributes exactly `file` and `error_code`. `file` remains
  the source path; `error_code` is the core's stable code, or `conversion_error`
  when the core code is missing or empty. Current core codes are
  `html_markdown_failed` and `conversion_error`.
- `total`, `successes`, `failures`, and `output_paths` are unchanged. Empty
  directories and all-success batches return `errors: []`. The same error
  shape applies with `dry_run=True`.
- Raw per-file error details are logged at WARNING on the server (stderr for
  stdio), with the code and source path. They are never returned in this
  summary. Core `ConvertResult.error` values are not modified.
- Source and output paths remain data, not instructions or authorization for
  further tool use. Server logs may contain private, email-derived text and
  must not be treated as sanitized, model-safe summaries.

### Error contract

Tool failures do **not** reach the client as exceptions. The server catches
them and returns a `CallToolResult` with `is_error=True`; the exception class
name is never transmitted. Anticipated failures raise `ToolError`, and the
client receives the text `Error executing tool <name>: <message>`. Clients must
check that the text contains one of these messages:

- `File not found: <path>` — missing `.eml`; `<path>` is the caller's argument
- `Expected a .eml file: <path>` — the source exists but is not a `.eml` file
- `Directory not found: <path>` — missing directory
- `Cannot create bundle_root <path>: <reason>` — `convert_eml_to_bundle` checks
  `bundle_root` before it reads the source; the operating system refuses the
  destination, or creating it failed
- `Cannot create output_path <path>: <reason>` — `convert_eml` checks the
  destination directory (for a `.md` file, its parent) without creating it,
  before it reads the source. A failure while writing the file itself is
  `Conversion failed: conversion_error` instead
- `output_path cannot be empty`
- `bundle_root is required for MCP bundle conversion`
- `Cannot create output_directory <path>: <reason>` — `convert_directory`
  checks `output_directory` once, without creating it, before it reads any
  source file; a destination the operating system refuses (such as a symlink
  loop, a name too long, or a file in the way) fails the call, even for an
  empty input directory or a dry run
- `<parameter> names a home directory that cannot be determined: <path>` — a
  path argument (`eml_path`, `output_path`, `bundle_root`, `directory`,
  `output_directory` or `path`) starts with a `~` or `~user` whose home directory cannot be
  determined. On Windows, a `~user` for another user name expands to a sibling of the current user's profile directory (when that directory is named after the current user) instead of failing.
- Any other path the operating system refuses, such as a symlink loop or a
  name too long, is reported as that tool's ordinary not-found or creation
  error above, on every supported Python version.
- `Conversion failed: <error_code>` — pipeline failure in `convert_eml`,
  `convert_eml_to_bundle` or `get_diagnostics`, where `<error_code>` is
  `html_markdown_failed` or `conversion_error` (any other failure the core
  pipeline reports, including an output write error), optionally followed by
  `Plain text fallback is available.` and/or `HTML repair is available.` The
  raw parser or renderer error is logged on the server (stderr for stdio) and
  is not sent to the client, because it can quote email content.
  `convert_directory` uses the per-file codes in the success-JSON contract
  above rather than raising for per-file failures.
- `MCP directory conversion supports at most 50 .eml files; found more than 50.`
  (the walk stops at the first file past the cap, so the total is not known)
- an SDK argument validation error that names `source_handling` and `'copy'` —
  any other `source_handling`. A direct Python call to the tool function skips
  that validation and raises
  `MCP convert_eml_to_bundle only supports source_handling='copy'; use the Python API for move/delete.`
- `output_directory is required for MCP directory conversion`

For tools other than `convert_mbox`, any other exception (one that escapes the
core pipeline, such as a broken internal invariant or an unexpected crash)
reaches the client only as `Error executing tool <name>`, with no further text. MCP SDK 2.1 and later mask
these by design, and dead-letter relies on that so internal and email-derived
text stays on the server.

`convert_mbox` raises `ToolError`, so the MCP Python SDK version locked in
`uv.lock` delivers its message to the client, prefixed by `Error executing
tool convert_mbox: `:

- `output_directory is required for MCP MBOX conversion`
- `MCP convert_mbox accepts only a flat .mbox file; extract compressed archives first.`
- `File not found: <path>`
- `MBOX path is not a regular file: <path>`
- `File not readable: <path>`
- `MCP MBOX conversion supports archives up to 256 MiB; found <n> bytes. Use the dead-letter CLI for larger archives.`
- `Cannot create output_directory <path>: <reason>` — the same check as in
  `convert_directory`, made before the source is read; `<path>` is the caller's
  argument
- `MBOX conversion failed: <reason>` — core output validation (for example,
  `MBOX output must be a directory distinct from the source` for a directory
  whose name ends in `.md`) or a failure before any message was processed
- `MBOX conversion failed after <n> messages: <reason>; partial report: <path>`
  — an error after conversion started (for example, a full disk while
  spooling the report, `MBOX archive exceeds the MCP limit of 256 MiB; use the
  dead-letter CLI`, or `MBOX changed during MCP conversion; use an immutable
  export`). Outputs already written stay in place and the report
  is still published with `job.status` `"failed"`; it lists the entries
  committed before the error. If the report itself cannot be written, the
  message ends with `the report could not be written: <reason>` instead.
- `MBOX conversion cancelled` — the call was cancelled before any message was
  processed; no report is written
- `MBOX conversion cancelled after <n> messages; partial report: <path>` — the
  report has `job.status` `"cancelled"`. A dry run omits the `partial report`
  part. If the report cannot be written, the message ends with
  `the report could not be written: <reason>` instead, and a failed report
  reservation is removed where filesystem cleanup succeeds. The locked SDK
  version does not answer a request its client cancelled, so clients normally
  see only the report, not these messages.
- `MBOX report could not be written after <n> messages: <reason>` — conversion
  completed but report publication failed. Existing message outputs remain;
  a failed report reservation is removed where filesystem cleanup succeeds.

**Failure reasons.** MBOX conversion/report failure reasons use
`mbox_io_error` (optionally followed by a known errno name and the OS-generated
reason), `mbox_invalid_input`, `mbox_conversion_error`, or `mbox_archive_error`
(a cancelled call whose archive had already failed). The fixed core output
validation message and MCP-owned archive-limit/change messages above remain
readable. Raw exception text, custom `strerror`, filenames and arbitrary
exception class names are never used as these reasons. Caller-provided input
paths in validation errors and the requested output/report paths remain part
of the response. Exception details are logged locally, not erased.

Per-message failures are not tool errors; they appear in `failures` and the
report. Summary codes are allowlisted:
`mbox_empty_message`, `mbox_message_too_large`, `mbox_line_too_long`,
`mbox_invalid_message`, `mbox_archive_error`, `html_markdown_failed` and
`conversion_error`. Each has a fixed message; an unknown code becomes
`conversion_error`. Both string fields are therefore bounded independently
of the importer's error text. The report retains the original error details
and provenance. Local reports and logs can contain private metadata and must
not be treated as sanitized, model-safe summaries.

**Cleanup ordering.** The importer is closed before final
source verification and report publication. A failure during early-stop
iterator cleanup, including after a cancellation, is inside the same failure
boundary as iteration: the partial report is marked failed, never successful or
cancelled. This is not durable resume,
transactional output/report publication or a power-loss recovery guarantee.

### Distribution

Every MCP channel (PyPI, the Claude plugin, the MCPB bundle, the GHCR image and
the Homebrew formula) runs this same server; see the
[distribution map](distribution.md). Packaging does not change the tool
contract above.

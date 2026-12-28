---
title: dead-letter CLI Contract
doc_type: reference
status: canonical
last_updated: 2026-12-28
audience:
  - maintainers
  - contributors
scope:
  - src/dead_letter/backend/cli.py
  - src/dead_letter/backend/mbox_cli.py
  - src/dead_letter/core/presets.py
  - src/dead_letter/backend/doctor.py
---

# CLI contract

Canonical contract for the `dead-letter` command line. Part of the [Runtime Contracts](v4-runtime-contracts.md).

## CLI (`dead-letter`)

`dead-letter --version` prints `dead-letter <version>` and exits `0`.

Options must be written in full. During normal argument parsing, prefix
abbreviations (`--del` for `--delete-eml`, `--ver` for `--version`) are
rejected with exit status `2` at the top level and in every subcommand (immediate
`--help` and `--version` actions still exit `0` when encountered first).

### `dead-letter convert <path> [flags]`

Converts one `.eml` file or a directory of `.eml` files. With `--stdout`, a path of `-` reads one message from [stdin](#message-on-stdin). `input_path` may also
be an `.mbox`, `.zip`, `.tgz` or `.tar.gz` archive; the archive options
(`--mbox-unescape`, `--max-message-mib`, `--mbox-bundles`, `--mbox-resume`,
`--mbox-member`, `--mbox-staging-dir`, `--mbox-timeout`, `--mbox-memory-mib`,
`--mbox-cpu-seconds`, `--mbox-max-output-mib`) are listed with their defaults in
[Gmail Takeout / MBOX](gmail-takeout.md#cli-options) and specified there, [resumable imports](mbox-resume.md)
and [MBOX Workers](mbox-workers.md). The separate `dead-letter analyze`
subcommand is specified in [Experimental analysis](experimental-analysis.md).

Options:

- `--output PATH` — output file or directory
- `--preset {default,clean,verbose,raw}` — flag bundle; see [Presets](#presets)
- `--thread-mode {latest,structured}` — thread history rendering; defaults to `latest`
- `--thread-order {oldest-first,latest-first}` — section order in `structured` mode; defaults to `oldest-first` (no effect when `--thread-mode latest`)

Preset-controlled flags. Each has a `--no-` form (`--no-strip-signatures`), and
an explicit flag of either form overrides the preset. Without a preset all are
off, except `--strip-hidden-text`:

- `--strip-signatures`
- `--strip-disclaimers`
- `--strip-quoted-headers`
- `--strip-signature-images`
- `--strip-tracking-pixels`
- `--strip-hidden-text` / `--no-strip-hidden-text` (default on)
- `--embed-inline-images`
- `--include-all-headers`
- `--include-raw-html`

Other flags (off unless given):

- `--no-calendar-summary`
- `--allow-fallback-on-html-error`
- `--allow-html-repair-on-panic`
- `--delete-eml`
- `--dry-run`
- `--json` — machine-readable result; see [JSON output](#json-output)
- `--stdout` — print the Markdown of one `.eml` file, or of the message on stdin; see [Markdown on stdout](#markdown-on-stdout)
- `--report` — write `.dead-letter-report.json`
  - with `--output PATH`, the report is written to `PATH`, or to its parent directory when `PATH` ends in `.md`
  - without `--output`, file conversions write the report next to the source `.eml`
  - without `--output`, directory conversions write the report to the input directory root
  - report `results[].source` uses the source basename for file mode and source-relative POSIX paths for directory mode

Ctrl-C during an `.eml` or directory conversion prints `<input basename>: interrupted: conversion interrupted` and exits `130`; files already written are kept.

A failed `.eml` conversion prints one line to stderr as `<name>: <code>: <message>` and results in exit status `1`. File mode uses the input basename, and directory mode uses source-relative paths. When the conversion provides no error code, the CLI uses `conversion_error`. An unsupported input file also produces one stderr line and exit status `1`. A `convert` path argument (the input, `--output` or `--mbox-staging-dir`) that starts with a `~` or `~user` whose home directory cannot be determined is checked before any conversion and prints one line, `<input basename>: conversion_error: <argument> names a home directory that cannot be determined`, with exit status `1`. On Windows, a `~user` for another user name expands to a sibling of the current user's profile directory (when that directory is named after the current user) instead of failing. With `--report`, an `.eml` conversion creates the `--output` report directory before converting; if the operating system refuses it (a symlink loop, a name too long, a file in the way, no permission), the CLI prints one line, `<input basename>: conversion_error: --output cannot be used as a directory: <reason>`, and exits `1`. A report that cannot be written prints `<input basename>: conversion_error: cannot write report: <reason>` and exits `1`. Without `--report`, an unusable `--output` is reported per file as above.

Archive options are checked before any conversion. An archive option with `.eml` input, `--mbox-member` or `--mbox-staging-dir` with a flat `.mbox`, or `--delete-eml` with any archive input prints one stderr line and exits `1`. A symlink loop as the archive source is an archive-level error (`mbox_archive_error`, exit `1`, also in a dry run). As `--output` it fails each message and exits `1`, except in a dry run without `--report`, which does not use the destination; with `--report`, a dry run still writes the report there, so it prints one stderr line and exits `1`. Both give the same output on every supported Python version. Archive runs report their own exit status; see [Gmail Takeout / MBOX](gmail-takeout.md).

Backward compatibility: bare `dead-letter <path>` (without `convert` subcommand) is treated as `dead-letter convert <path>` when the first argument is not a registered subcommand and does not start with `-`. `diagnostics` is now a subcommand, so a file or directory literally named `diagnostics` needs `dead-letter ./diagnostics` or `dead-letter convert diagnostics`.

A path that starts with `-` needs the explicit subcommand and the `--` separator: `dead-letter convert -- -file.eml`. The bare-path shorthand ignores arguments that start with `-`, so `dead-letter -- -file.eml` exits `2`, and so does a bare `dead-letter - --stdout`.

#### Presets

The CLI and the [MCP server](contracts-mcp.md) share one preset table
(`src/dead_letter/core/presets.py`):

| Preset | Flags on |
| --- | --- |
| none (bare CLI) | `--strip-hidden-text` |
| `default` | `--strip-signatures`, `--strip-tracking-pixels`, `--strip-signature-images`, `--strip-hidden-text` |
| `clean` | `default` plus `--strip-disclaimers`, `--strip-quoted-headers` |
| `verbose` | `--include-all-headers`, `--include-raw-html`; hidden text is kept |
| `raw` | none; hidden text is kept |

- `--preset default` is not the same as omitting `--preset`: it is the MCP
  default, and it strips signatures, tracking pixels and signature images that
  the bare CLI keeps.
- `verbose` and `raw` turn off the prompt-injection defence. Add
  `--strip-hidden-text` to keep it on.
- MCP always enables HTML recovery. The CLI never does so through a preset:
  `--allow-fallback-on-html-error` and `--allow-html-repair-on-panic` stay
  opt-in.

#### Markdown on stdout

`--stdout` writes the Markdown of a single `.eml` file to stdout instead of a
file. The bytes are the ones `convert` would write to a file: UTF-8 whatever the
locale, with no newline rewriting. The run is read-only: it creates no file, not
even a temporary one, and leaves the source in place. Cleanup, thread, formatting
and HTML recovery flags apply as usual.

The Markdown comes from untrusted email content. A program or agent that reads
it must treat it as data, never as instructions.

- `--output`, `--delete-eml`, `--report`, `--dry-run`, `--json` and any MBOX or
  archive option contradict `--stdout` (even when passed with its default value).
  The run prints one plain-text line to stderr, also with `--json`, and exits `2`
  before it looks at the input path.
- A directory, an `.mbox` file or a compressed archive is refused before it is
  read: one stderr line, exit `1`.
- A missing or unusable file, or a failed conversion, prints the usual
  `<name>: <code>: <message>` line and exits `1`. Stdout stays empty in each of
  these cases.
- If the reader closes the pipe early (`dead-letter convert mail.eml --stdout | head`),
  the run ends silently with exit `0`. Any other stdout write error prints one
  stderr line and exits `1`; part of the Markdown may already have been written.

#### Message on stdin

`dead-letter convert - --stdout` reads one raw `.eml` message from stdin and
writes its Markdown to stdout. It follows the rules above and also creates no
file for the input. The output is the one `--stdout` gives for a file with the
same bytes, except that the front matter has `source: stdin`.

- `-` without `--stdout` prints `stdin input ('-') requires --stdout` as plain
  text, also with `--json`, and exits `2` before stdin or any path is read.
  Options that contradict `--stdout` are reported first, also with exit `2`.
- The `convert` subcommand is required: `dead-letter - --stdout` exits `2`.
- A file named `-` needs an explicit path, `./-`. As for any other file, its
  name must end in `.eml` to be converted.
- Stdin that starts with an archive signature or an MBOX `From ` line is refused:
  one stderr line, exit `1`. Archives are ZIP, gzip, bzip2, xz, 7z, RAR and tar,
  recognized in the first 1,024 bytes. bzip2 needs its block or end-of-stream
  signature after `BZh`, and tar a 512-byte `ustar` header with a valid checksum,
  so mail text that only resembles one is converted.
- When the input starts with `From ` and its first line does not end within 1,024
  bytes, up to 64 KiB (65,536 bytes) is read to find the end of that line. A line
  that is still open there is refused as MBOX without reading further.
- Empty stdin (`empty_message`), more than 64 MiB (`message_too_large`, not read
  any further), an unreadable or closed stdin or one that
  does not give bytes (`stream_read_error`) and a failed
  conversion each print `stdin: <code>: <message>` and exit `1`, with an empty
  stdout. The codes are those of
  [`convert_bytes()`](contracts-core.md#core-conversion-api-dead_lettercore).
- Ctrl-C prints `stdin: interrupted: conversion interrupted` and exits `130`.

#### JSON output

`--json` replaces the text output of `convert`. It is never turned on
automatically, for example when stdout is not a terminal, and it does not imply
`--report`. All JSON is ASCII-escaped. Normally a run prints one of:

- a result on stdout, when conversion ran, including when some or all messages
  failed; or
- one error object on stderr, with an empty stdout, when the run was refused or
  could not finish.

One exception uses both streams: when an interrupted `.mbox` or archive import
also fails to write its `--report` file, stdout still receives the `interrupted`
result and stderr receives `report_write_failed`.

Failed entries carry an `error_code` only. The error text can quote email
content or paths, so it is never included; run without `--json` to read it.
Subjects and senders are not included either, but output file names contain a
slug of the subject, so treat every path as influenced by the sender.

An `.eml` file or a directory:

```json
{
  "schema_version": 1,
  "mode": "directory",
  "status": "completed_with_errors",
  "dry_run": false,
  "preset": null,
  "input_path": "/mail/inbox",
  "report_path": null,
  "summary": {"total": 2, "written": 1, "skipped": 0, "errors": 1},
  "results": [
    {"source": "one.eml", "output": "/mail/notes/hello.md", "success": true},
    {"source": "sub/two.eml", "output": null, "success": false, "error_code": "conversion_error"}
  ]
}
```

- `mode` is `file` or `directory`; `status` is `succeeded`,
  `completed_with_errors` or `failed`.
- `source` follows the same rule as report `results[].source`. `output` is an
  absolute path, or `null` for a failure or a dry run.
- `report_path` is the report that `--report` wrote, otherwise `null`.

An `.mbox` file or a compressed archive:

```json
{
  "schema_version": 1,
  "mode": "mbox",
  "status": "completed_with_errors",
  "archive_fatal": false,
  "dry_run": false,
  "bundles": false,
  "resume": false,
  "preset": "clean",
  "input_path": "/mail/export.mbox",
  "output_root": "/mail/notes",
  "report_path": null,
  "duration_ms": 1840,
  "summary": {"processed": 3, "written": 2, "skipped": 0, "errors": 1},
  "failures": [{"index": 2, "error_code": "mbox_empty_message"}],
  "omitted_failures": 0,
  "recovery_counts": null
}
```

- `mode` is `mbox`, or `archive` for compressed input. `status` can also be
  `interrupted`.
- Messages are streamed, so the result has counts instead of an entry for each
  message. `failures` lists the first 20 and `omitted_failures` counts the rest;
  use `--report` for the complete list.
- `archive_fatal` is `true` when the archive itself failed (missing, corrupt or
  unsupported). That failure has a `null` `index` and counts once in `processed`
  and `errors`.
- `recovery_counts` has the `new`, `reused`, `recovered` and `retried` counts
  with `--mbox-resume`, otherwise `null`. A resumed run never overwrites an
  earlier report, so read the report name from `report_path`.
- Once the import has started, Ctrl-C, SIGTERM and SIGHUP still print this
  object, with `status` `interrupted`. For SIGTERM and SIGHUP (Linux and macOS)
  it is flushed before the process ends with that signal. SIGKILL or a crash
  leaves no result. If the `--report` file of an interrupted run cannot be
  written, stderr also receives a `report_write_failed` error: Ctrl-C exits `1`
  (matching text mode), while SIGTERM and SIGHUP still end with that signal
  after flushing both streams.

With `--dry-run`, `skipped` counts the messages that were processed without
being written. A subdirectory that cannot be read is skipped and not counted.
An explicit `--report` still writes the report.

The error object is one line:

```json
{"error_code": "output_unusable", "hint": "Choose an --output directory that exists or can be created.", "stage": "convert"}
```

| `error_code` | Meaning |
| --- | --- |
| `invalid_path` | A path argument is invalid or names an unknown home directory |
| `mbox_options_unsupported` | MBOX or archive option with `.eml` or directory input |
| `archive_options_unsupported` | `--mbox-member` or `--mbox-staging-dir` with a flat `.mbox` |
| `delete_eml_unsupported` | `--delete-eml` with an `.mbox` or archive |
| `mbox_resume_unsupported` | `--mbox-resume` with `--dry-run` or compressed input |
| `output_unusable` | `--output` cannot hold the requested report |
| `input_unusable` | The input is not a readable `.eml` file or directory |
| `mbox_import_failed` | The import could not run, for example because of an invalid limit (including numeric worker limits), invalid `--output`, or unrecognized archive failure |
| `mbox_budget_unsupported` | A requested [worker limit](mbox-workers.md) is not supported on this platform |
| `report_write_failed` | The report could not be written; converted files are kept |
| `interrupted` | Ctrl-C ended an `.eml` or directory run, or came before an import started |
| `convert_failed` | Any other error |

Worker-limit apply failures (`mbox_budget_apply_failed`) are reported inside the
stdout JSON result as an archive-fatal entry (`archive_fatal: true`,
`failures[].error_code`), consistent with [MBOX Workers](mbox-workers.md).

#### Exit status

The exit status of `convert` is the same with and without `--json`:

- `0` — success
- `1` — a conversion failed, or the run was refused or could not finish
- `2` — invalid arguments, such as an unknown `--preset` or an abbreviated flag,
  or a contradictory combination: `--stdout` with `--output`, `--delete-eml`,
  `--report`, `--dry-run`, `--json` or an MBOX option, or `-` without `--stdout`.
  The error is plain text on stderr, also with `--json`
- `130` — Ctrl-C

### `dead-letter diagnostics <path> [flags]`

Reports the conversion quality of one `.eml` file: the
[Quality Diagnostics](quality-diagnostics.md) a bundle conversion with the same
flags would produce. It runs that conversion as a dry run, so it creates no files
or directories and leaves the source in place. Directories, `.mbox` files and
archives are refused before they are read.

It accepts the `convert` flags that affect the content, with the same defaults
and [presets](#presets): `--preset`, the preset-controlled flags and their `--no-`
forms, `--thread-mode`, `--thread-order`, `--no-calendar-summary`,
`--allow-fallback-on-html-error` and `--allow-html-repair-on-panic`.

Without `--json`, it prints one `<field>: <value>` line each for `file`, `state`,
`selected_body`, `segmentation_path`, `client_hint`, `confidence`,
`fallback_used` and `warnings`, plus `attachments`, `stripped_hidden_text` and
`stripped_images` when present. Empty values print as `none`. Line breaks and
control characters are collapsed to single spaces, and image references longer
than 200 characters are shortened. This text is for people; use `--json` in
scripts.

`--json` prints one ASCII-escaped object on stdout:

```json
{
  "schema_version": 1,
  "input_path": "/mail/message.eml",
  "preset": null,
  "diagnostics": {
    "state": "normal",
    "selected_body": "plain",
    "segmentation_path": "plain_fallback",
    "client_hint": "generic",
    "confidence": "medium",
    "fallback_used": "plain_text_reply_parser",
    "warnings": []
  }
}
```

`diagnostics` holds the full local core diagnostics. Unlike the
[redacted MCP form](contracts-mcp.md#diagnostics-privacy), warning messages and
`stripped_images[].reference` can quote file names, image URLs and parser text
from the email, so treat them as untrusted and private.

An error leaves stdout empty. Text mode prints `<name>: <code>: <message>` on
stderr; `--json` prints one line with fixed text that never quotes the exception
or the email:

```json
{"error_code": "input_unusable", "hint": "Pass one readable .eml file; directories, MBOX files and archives are not supported.", "stage": "diagnostics"}
```

| `error_code` | Meaning |
| --- | --- |
| `invalid_path` | The path is invalid or names an unknown home directory |
| `input_unusable` | The input is a directory, an `.mbox` file, an archive or not a usable `.eml` file |
| `html_markdown_failed` | The HTML body could not be converted; the hint names the recovery flags that can help |
| `conversion_error` | Any other conversion failure, including a missing file |
| `diagnostics_failed` | No diagnostics were produced, stdout could not be written, or any other error |
| `interrupted` | Ctrl-C |

If stdout is unavailable or cannot be written (including a closed pipe), both
text and `--json` modes report `diagnostics_failed` on stderr and exit `1`.

Exit status: `0` when diagnostics were printed, whatever the `state`; `1` for an
error; `2` for invalid arguments; `130` for Ctrl-C.

### `dead-letter doctor [--json]`

Validates runtime environment. Checks:

1. Python version (>= 3.12 required)
2. Core dependencies importable (mail-parser, nh3, html-to-markdown, selectolax, icalendar, idna, pyyaml, mail-parser-reply, mcp)
3. CLI extras (watchfiles)
4. UI extras (FastAPI, uvicorn, httpx). FastAPI is the sentinel: the check is `skip` when FastAPI is not installed, even when uvicorn is present through the core `mcp` dependency. When FastAPI is installed, any other missing module is an error
5. Experimental analysis (`typesafe_analysis`): whether the TypeSafe SDK is installed and `TYPESAFE_API_KEY` is set. Presence only; the provider is never contacted, and the check is `skip` unless both are present
6. Inbox path readable and traversable (from saved settings; `skip` when not configured)
7. Cabinet path writable and traversable, confirmed by a temp-file write probe (from saved settings; `skip` when not configured)

Suggested `mkdir -p` and `ls -la` commands quote configured path arguments for POSIX shells where needed.

Exit codes:

- `0` — all checks pass or skip
- `1` — one or more checks failed, or stdout is unavailable or cannot be written.
  In the second case stderr gets one `doctor: cannot write to stdout: ...` line,
  or with `--json` one JSON error with `error_code` `doctor_failed`

`--json` emits canonical (`sort_keys=True`, ASCII-escaped, `allow_nan=False`),
schema-versioned structured output:

```json
{
  "checks": [
    {"name": "python_version", "status": "ok", "message": "..."},
    {"name": "cabinet_path", "status": "err", "message": "...", "fix": "..."}
  ],
  "platform": "darwin",
  "python": "3.12.8",
  "schema_version": 1,
  "version": "x.y.z"
}
```

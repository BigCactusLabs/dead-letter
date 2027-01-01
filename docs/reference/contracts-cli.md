---
title: dead-letter CLI Contract
doc_type: reference
status: canonical
last_updated: 2027-01-01
audience:
  - maintainers
  - contributors
scope:
  - src/dead_letter/backend/cli.py
  - src/dead_letter/backend/mbox_cli.py
  - src/dead_letter/backend/pst_cli.py
  - src/dead_letter/backend/watch_cli.py
  - src/dead_letter/backend/watch.py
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

Converts one `.eml`, Apple Mail [`.emlx`](contracts-core.md#apple-mail-emlx-files) (`.partial.emlx` included) or Outlook [`.msg`](contracts-core.md#outlook-msg-files) file, a directory of them, a [Maildir](#maildir-directories) or an Outlook [`.pst` archive](#outlook-pst-archives). With `--stdout`, a path of `-` reads one message from [stdin](#message-on-stdin). `input_path` may also
be an `.mbox`, `.zip`, `.tgz` or `.tar.gz` archive; the archive options
(`--mbox-unescape`, `--max-message-mib`, `--mbox-bundles`, `--mbox-resume`,
`--mbox-member`, `--mbox-staging-dir`, `--mbox-timeout`, `--mbox-memory-mib`,
`--mbox-cpu-seconds`, `--mbox-max-output-mib`, `--mbox-workers`) are listed with their defaults in
[Gmail Takeout / MBOX](gmail-takeout.md#cli-options) and specified there, [resumable imports](mbox-resume.md)
and [MBOX Workers](mbox-workers.md). A directory whose name ends in `.mbox` is
handled as described in [Apple Mail `.mbox` directories](#apple-mail-mbox-directories).

Options:

- `--output PATH` — output file or directory
- `--input-format {maildir,eml}` — how to read a directory; by default one with `cur/` and `new/` is a [Maildir](#maildir-directories)
- `--preset {default,clean,verbose,raw}` — flag bundle; see [Presets](#presets)
- `--thread-mode {latest,structured}` — thread history rendering; defaults to `latest`
- `--thread-order {oldest-first,latest-first}` — section order in `structured` mode; defaults to `oldest-first` (no effect when `--thread-mode latest`)

Preset-controlled flags. Each has a `--no-` form (`--no-strip-signatures`), and
an explicit flag of either form overrides the preset. All are off without a
preset, except the four marked as on:

- `--strip-signatures` (default on)
- `--strip-disclaimers`
- `--strip-quoted-headers`
- `--strip-signature-images` (default on)
- `--strip-tracking-pixels` (default on)
- `--strip-hidden-text` / `--no-strip-hidden-text` (default on)
- `--embed-inline-images`
- `--include-all-headers`
- `--include-raw-html`

Other flags (off unless given):

- `--no-calendar-summary`
- `--allow-fallback-on-html-error`
- `--allow-html-repair-on-panic`
- `--delete-eml` — delete each source `.eml` or `.emlx` after its successful conversion; see [Inline images with `--delete-eml`](#inline-images-with---delete-eml). A `.partial.emlx` file is never deleted: as the direct input it is refused before conversion (also with `--dry-run`) with `delete_partial_emlx_unsupported`, and in a directory without `--dry-run` it is a failed file with `delete_partial_emlx_unsupported` (with `--dry-run`, nothing is deleted so directory entries still convert). An `.emlx` file with unexplained or unverified trailing bytes also refuses deletion without `--dry-run` (`delete_ambiguous_emlx_unsupported`, without writing output). A `.msg` file is never deleted either: without `--dry-run` it is refused before conversion as the direct input, and is a failed file in a directory, with `delete_msg_unsupported`
- `--dry-run`
- `--json` — machine-readable result; see [JSON output](#json-output)
- `--stdout` — print the Markdown of one `.eml`, `.emlx` or `.msg` file, or of the message on stdin; see [Markdown on stdout](#markdown-on-stdout)
- `--report` — write `.dead-letter-report.json`
  - with `--output PATH`, the report is written to `PATH`, or to its parent directory when `PATH` ends in `.md`
  - without `--output`, file conversions write the report next to the source file
  - without `--output`, directory conversions write the report to the input directory root
  - Maildir conversions write the report to the output directory, `<dir>.markdown` by default, and never into the Maildir
  - report `results[].source` uses the source basename for file mode and source-relative POSIX paths for directory and Maildir mode

Ctrl-C during an `.eml`, `.emlx`, `.msg` or directory conversion prints `<input basename>: interrupted: conversion interrupted` and exits `130`; files already written are kept.

A failed `.eml`, `.emlx` or `.msg` conversion prints one line to stderr as `<name>: <code>: <message>` and results in exit status `1`. File mode uses the input basename, and directory mode uses source-relative paths. When the conversion provides no error code, the CLI uses `conversion_error`. An `.emlx` file whose message cannot be located has the code `emlx_invalid_length` or `emlx_truncated`, and an `.emlx` file whose framing refuses `--delete-eml` has `delete_ambiguous_emlx_unsupported`. A `.msg` file that cannot be read has the code `msg_invalid_format`, `msg_truncated` or `msg_budget_exceeded`. An unsupported input file also produces one stderr line and exit status `1`. A `convert` path argument (the input, `--output` or `--mbox-staging-dir`) that starts with a `~` or `~user` whose home directory cannot be determined is checked before any conversion and prints one line, `<input basename>: conversion_error: <argument> names a home directory that cannot be determined`, with exit status `1`. On Windows, a `~user` for another user name expands to a sibling of the current user's profile directory (when that directory is named after the current user) instead of failing. With `--report`, an `.eml` conversion creates the `--output` report directory before converting; if the operating system refuses it (a symlink loop, a name too long, a file in the way, no permission), the CLI prints one line, `<input basename>: conversion_error: --output cannot be used as a directory: <reason>`, and exits `1`. A report that cannot be written prints `<input basename>: conversion_error: cannot write report: <reason>` and exits `1`. Without `--report`, an unusable `--output` is reported per file as above.

Archive options are checked before any conversion. An archive option with `.eml`, `.emlx` or `.msg` input, `--mbox-member` or `--mbox-staging-dir` with a flat `.mbox`, or `--delete-eml` with any archive input prints one stderr line and exits `1`. A symlink loop as the archive source is an archive-level error (`mbox_archive_error`, exit `1`, also in a dry run). As `--output` it fails each message and exits `1`, except in a dry run without `--report`, which does not use the destination; with `--report`, a dry run still writes the report there, so it prints one stderr line and exits `1`. Both give the same output on every supported Python version. Archive runs report their own exit status; see [Gmail Takeout / MBOX](gmail-takeout.md).

Backward compatibility: bare `dead-letter <path>` (without `convert` subcommand) is treated as `dead-letter convert <path>` when the first argument is not a registered subcommand and does not start with `-`. `diagnostics` is now a subcommand, so a file or directory literally named `diagnostics` needs `dead-letter ./diagnostics` or `dead-letter convert diagnostics`. `watch` is now a subcommand too: use `dead-letter ./watch` or `dead-letter convert watch` for a file or directory literally named `watch`. Invoking the retired `analyze` name (`dead-letter analyze ...` or `dead-letter -- analyze ...`) exits `2` with a fixed migration notice on stderr without echoing arguments; use `dead-letter ./analyze` or `dead-letter convert analyze` for a literal path named `analyze`.

A path that starts with `-` needs the explicit subcommand and the `--` separator: `dead-letter convert -- -file.eml`. The bare-path shorthand ignores arguments that start with `-`, so `dead-letter -- -file.eml` exits `2`, and so does a bare `dead-letter - --stdout`.

#### Maildir directories

A directory with real `cur/` and `new/` subdirectories is converted as a
[Maildir or Maildir++](contracts-core.md#maildir--maildir) mailbox, subfolders
included. Everything else in it is ignored, including `.eml` files outside
`cur/` and `new/`. A directory named `*.mbox` that holds real `cur/` and `new/`
subdirectories is converted as a Maildir unless `--input-format eml` is given.

- `--input-format maildir` requires a Maildir: another directory fails with
  `input_unusable`. So does a directory that cannot be inspected well enough to
  tell whether it is a Maildir; it is never converted as a plain directory
  instead. `--input-format eml` converts the `.eml`, `.emlx` and `.msg` files of
  the directory instead (or classifies a `*.mbox` directory under the Apple Mail
  rules below). With `--stdout` the option exits `2`. With an input that
  is not a directory, or with an Apple Mail `.mbox` export package, it is
  refused with `input_format_unsupported`, exit `1`.
- Notes go to `--output`, always a directory, or to `<dir>.markdown` beside the
  Maildir. `--report` writes its file there too, never into the mailbox. If that
  directory was replaced during the run, or the report name is not a regular
  file, no report is written and the run fails with `report_write_failed`, also
  with `--dry-run`. Notes and report use the same directory, checked before the
  first note, so no note goes to a replacement either.
- `--output` at or inside the Maildir is refused with `output_inside_source`, and
  an existing file, or a path that cannot be inspected, with `output_unusable`.
- `--delete-eml` is refused with `delete_eml_unsupported`, also with `--dry-run`.
  The mailbox is always preserved.
- Results and reports name each message by its path in the Maildir, such as
  `.Work/new/1700000001.host`, and have the mode `maildir`.
- A message stored compressed fails with `maildir_compressed_message`.

#### Apple Mail `.mbox` directories

A directory (other than a Maildir, unless `--input-format eml` is given) is
classified before any conversion when its name, or the name of the
symlink given for it, ends in `.mbox`, by
[the rules of the core contract](contracts-core.md#apple-mail-mbox-directories).
It is classified once, and the run is bound to that result and to that directory.
One that is replaced before its messages are listed ends the run with
`input_unusable`, and nothing is deleted from the replacement:

| Contents | Result |
| --- | --- |
| A regular file named `mbox`, no `.emlx` files (an export package) | Converted like a flat `.mbox` file, with every MBOX option except `--mbox-member` and `--mbox-staging-dir`. The default output is `<Name>.markdown` beside the package. JSON `mode` is `mbox` |
| `.emlx` files, no inner `mbox` file (a live or archived mail store) | Converted in directory mode, with any `.eml` and `.msg` files in the store, mirroring its subdirectories under `--output`. JSON `mode` is `directory` |
| Both | Refused with `apple_mail_ambiguous` |
| Neither | An ordinary directory conversion that reads, and with `--delete-eml` deletes, `.eml` files only; MBOX options are refused |
| Any directory in it that cannot be read | Refused with `input_unusable` |

The source directory is never written to or deleted from:

- `--output` equal to or inside a package or store is refused with
  `apple_mail_output_inside_source`, also as the default destination of a package
  and by another spelling of the path. For a store this includes an `--output`
  above it from which the mirrored subdirectories would lead back into the store.
- For a store, `--output` may itself be a symlink to a directory outside it, but
  an existing mirrored subdirectory below it that is a symlink or junction is
  refused with `apple_mail_output_inside_source`, wherever it leads.
- A store's `--output` is created before the first message and stays bound to that
  directory; one that is not a usable directory ends the run with
  `output_unusable`. If it, or a subdirectory, is replaced during the run, the
  messages concerned fail and nothing is written through the replacement, even if
  that is another ordinary directory.
- A package's output directory is bound in the same way, for notes, bundles and
  timed workers. With `--mbox-resume` a replaced one ends the import with
  `mbox_resume_conflict`.
- A store's report always goes into the `--output` directory itself, also when its
  name ends in `.md`. For a store or a package, if that directory was replaced, or
  the report's name belongs to a link or anything else but a regular file, no
  report is written there and the run ends with `report_write_failed`.
- A store requires `--output` (`apple_mail_output_required`), because directory
  mode would otherwise write beside each message.
- `--delete-eml` is refused with `delete_eml_unsupported` for both.
- MBOX options with a store are refused with `mbox_options_unsupported`.
- An inner `mbox` entry that is a symlink or special file is refused with
  `apple_mail_unsafe_package`.

These refusals also apply with `--dry-run`. `--stdout` and `diagnostics` refuse
every directory.

#### Outlook `.pst` archives

`dead-letter convert archive.pst` converts the mail of an Outlook archive with
[`convert_pst()`](contracts-core.md#outlook-pst-archives). It needs the optional
native package [`dead-letter-pst`](distribution.md#outlook-pst-reader); without
it, the run ends with `pst_backend_unavailable` and an install hint. The archive
is only read.

Notes go to `<name>.markdown` beside the archive, or to `--output`, in directories
that mirror the mail folders. `--report` writes the report there too, with the
extra object `pst`. It never replaces the archive: if `.dead-letter-report.json` is
the archive or a link to it, or the output directory was replaced during the run,
the run ends with `report_write_failed`. Cleanup, thread, formatting, preset, `--dry-run` and `--json`
flags apply as usual. These options are only for `.pst` archives and are refused
with `pst_options_unsupported` for any other input:

- `--bundle` — write a directory with `message.md` and `attachments/` for each message
- `--pst-timeout SECONDS` — wall-clock limit of each worker process; defaults to 30. The worker that lists the archive gets ten times as long
- `--pst-workers N|auto` — run up to N workers at once, 1 to 32, or `auto` for at most 4; defaults to 1
- `--pst-memory-mib MIB` (Linux, Windows), `--pst-cpu-seconds SECONDS`, `--pst-max-output-mib MIB` (Linux, macOS) — limits of each worker, as for [MBOX Workers](mbox-workers.md). They apply unchanged to the worker that lists the archive

`--delete-eml` (`delete_eml_unsupported`, also with `--dry-run`), every MBOX
option (`mbox_options_unsupported`), `--input-format` (`input_format_unsupported`)
and an `--output` that is the archive or a path in it
(`pst_output_inside_source`) are refused.

An `.ost` file is refused with `ost_unsupported` and exit `1`, whether or not the
native package is installed: by its name, or by its header when it is named
`.pst`. `--stdout` and `diagnostics` refuse both kinds of file.

Without `--json`, each failed message prints
`<archive>#message-<node id>: <code>: <message>` to stderr, and the run ends with
one line such as
`PST: 12 converted, 1 errors, 3 non-mail items skipped (IPM.Contact: 3)`. The
exit status is `1` when a message failed, a folder could not be read completely
or a limit left items out. Ctrl-C prints the result so far and exits `130`. That
result has everything known by then: the format, the store name, the skipped and
unreadable counts and `truncated`. If its report cannot be written, the error goes
to stderr, `report_path` is `null`, and the result and the exit status stay the
same.

#### Presets

The CLI and the [MCP server](contracts-mcp.md) share one preset table
(`src/dead_letter/core/presets.py`):

| Preset | Flags on |
| --- | --- |
| none, or `default` | `--strip-signatures`, `--strip-tracking-pixels`, `--strip-signature-images`, `--strip-hidden-text` |
| `clean` | `default` plus `--strip-disclaimers`, `--strip-quoted-headers` |
| `verbose` | `--include-all-headers`, `--include-raw-html`; nothing is stripped, and hidden text is kept |
| `raw` | none; nothing is stripped, and hidden text is kept |

- Omitting `--preset` equals `--preset default` for `convert`, `watch` and
  `diagnostics`. The Python `ConvertOptions()` defaults and the MCP default
  preset clean up the same way.
- With `--json`, `preset` is still `null` when `--preset` is omitted: it echoes
  the argument. The defaults that then apply are those of `default`.
- `verbose` and `raw` turn off all stripping, including the prompt-injection
  defence. Add `--strip-hidden-text` to keep it on.
- Presets never control HTML recovery. `--allow-fallback-on-html-error` and
  `--allow-html-repair-on-panic` stay opt-in with every preset. The MCP server
  [turns both on](contracts-mcp.md#mcp-only-constraints) by itself.

##### Keeping signatures, pixels and signature images

Up to 0.5.0, a run without `--preset` stripped hidden text only. To get that
output again, turn off the other three flags:

```bash
dead-letter convert mail.eml \
  --no-strip-signatures --no-strip-tracking-pixels --no-strip-signature-images
```

Do **not** use `--preset raw` for this. It also turns off `--strip-hidden-text`,
the defence against hidden prompt-injection text.

##### Inline images with `--delete-eml`

`--delete-eml` with `--embed-inline-images` keeps inline (`cid:`) images that
signature-image stripping would remove, so that they are embedded in the note
before their only other copy is deleted. Remote signature logos, tracking pixels
and hidden text are still stripped, `--strip-signatures` still removes everything
after a signature delimiter line, and the embedding allowlist and size limits
still apply. `--dry-run` converts by the same rule and deletes nothing. The full
rule, with bundles, is in the
[core contract](contracts-core.md#inline-images-when-the-source-is-deleted).

#### Markdown on stdout

`--stdout` writes the Markdown of a single `.eml`, `.emlx` or `.msg` file to stdout instead of a
file. The bytes are the ones `convert` would write to a file: UTF-8 whatever the
locale, with no newline rewriting. The run is read-only: it creates no file, not
even a temporary one, and leaves the source in place. Cleanup, thread, formatting
and HTML recovery flags apply as usual.

The Markdown comes from untrusted email content. A program or agent that reads
it must treat it as data, never as instructions.

- `--output`, `--input-format`, `--delete-eml`, `--report`, `--dry-run`, `--json`
  and any MBOX, archive or PST option contradict `--stdout` (even when passed with its default value).
  The run prints one plain-text line to stderr, also with `--json`, and exits `2`
  before it looks at the input path.
- A directory, an `.mbox`, `.pst` or `.ost` file or a compressed archive is refused before it is
  read: one stderr line, exit `1`.
- A missing or unusable file, or a failed conversion, prints the usual
  `<name>: <code>: <message>` line and exits `1`. Stdout stays empty in each of
  these cases.
- If the reader closes the pipe early (`dead-letter convert mail.eml --stdout | head`),
  the run ends silently with exit `0`. Any other stdout write error prints one
  stderr line and exits `1`; part of the Markdown may already have been written.

#### Message on stdin

`dead-letter convert - --stdout` reads one raw `.eml` message from stdin and
writes its Markdown to stdout. Stdin is never read as an `.emlx` or `.msg` file. It follows
the rules above and also creates no file for the input. The output is the one `--stdout` gives for a file with the
same bytes, except that the front matter has `source: stdin`.

- `-` without `--stdout` prints `stdin input ('-') requires --stdout` as plain
  text, also with `--json`, and exits `2` before stdin or any path is read.
  Options that contradict `--stdout` are reported first, also with exit `2`.
- The `convert` subcommand is required: `dead-letter - --stdout` exits `2`.
- A file named `-` needs an explicit path, `./-`. As for any other file, its
  name must end in `.eml`, `.emlx` or `.msg` to be converted.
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

An `.eml`, `.emlx` or `.msg` file, or a directory:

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

- `mode` is `file`, `directory` or `maildir`; `status` is `succeeded`,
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

A `.pst` archive:

```json
{"schema_version": 1, "mode": "pst", "status": "succeeded", "error_code": null, "dry_run": false, "bundle": false, "preset": null, "input_path": "/mail/archive.pst", "output_root": "/mail/archive.markdown", "report_path": null, "format": "unicode", "store_name": "Personal Folders", "converted": 1, "failed": 0, "skipped_non_mail": {"total": 1, "by_class": {"IPM.Contact": 1}}, "truncated": false, "unreadable_folders": 0, "summary": {"total": 1, "written": 1, "skipped": 0, "errors": 0}, "items": [{"source": "archive.pst#message-00200024", "output": "Inbox/hello-200024.md", "node_id": 2097188, "folder": "Inbox", "message_class": "IPM.Note", "success": true}]}
```

- `status` is `succeeded`, `completed_with_errors`, `failed` or `interrupted`. An
  `error_code` that is not `null` ended the run early; `items` has what was done
  until then. If nothing was done, only the error object below is printed.
- `items[].output` is relative to `output_root`, and `null` for a failed message
  or a dry run. A failed message has an `error_code`. Subjects and error messages
  are left out; use `--report` for diagnostics.
- `store_name`, `folder`, `message_class` and the keys of `by_class` are untrusted
  text from the archive.

The error object is one line:

```json
{"error_code": "output_unusable", "hint": "Choose an --output directory that exists or can be created.", "stage": "convert"}
```

| `error_code` | Meaning |
| --- | --- |
| `invalid_path` | A path argument is invalid or names an unknown home directory |
| `mbox_options_unsupported` | MBOX or archive option with `.eml`, `.emlx`, `.msg`, `.pst` or directory input, including a Maildir or an Apple Mail `.mbox` store |
| `archive_options_unsupported` | `--mbox-member` or `--mbox-staging-dir` with a flat `.mbox` or an Apple Mail export package |
| `input_format_unsupported` | `--input-format` with an input that is not a directory, or with an Apple Mail export package |
| `delete_eml_unsupported` | `--delete-eml` with an `.mbox`, a `.pst`, an archive, a Maildir or an Apple Mail `.mbox` store |
| `apple_mail_ambiguous` | An Apple Mail `.mbox` directory holds both an inner `mbox` file and `.emlx` files |
| `apple_mail_unsafe_package` | The inner `mbox` entry is a symlink or special file, or changed while it was opened |
| `apple_mail_output_required` | An Apple Mail `.mbox` store without `--output` |
| `apple_mail_output_inside_source` | `--output` is equal to, inside or mirrored back into the Apple Mail `.mbox` directory, or a store's mirrored subdirectory below it is a link |
| `delete_partial_emlx_unsupported` | `--delete-eml` with a `.partial.emlx` file as the input |
| `delete_msg_unsupported` | `--delete-eml` with a `.msg` file as the input, without `--dry-run` |
| `mbox_resume_unsupported` | `--mbox-resume` with `--dry-run` or compressed input |
| `output_inside_source` | `--output` is the source Maildir or a path inside it |
| `output_unusable` | `--output` cannot hold the requested report, is not a directory with a Maildir input, or cannot hold the messages of an Apple Mail `.mbox` store |
| `input_unusable` | The input is not a readable `.eml`, `.emlx` or `.msg` file or directory, not a Maildir with `--input-format maildir`, or an Apple Mail `.mbox` directory was replaced, or it, a directory in it or its inner file cannot be read |
| `mbox_import_failed` | The import could not run, for example because of an invalid limit (including numeric worker limits, and `--mbox-workers` out of range or above 1 without `--mbox-timeout`), invalid `--output`, or unrecognized archive failure |
| `mbox_budget_unsupported` | A requested [worker limit](mbox-workers.md) is not supported on this platform |
| `ost_unsupported` | The input is an Outlook `.ost` file, by its name or its header |
| `pst_options_unsupported` | `--bundle` or a `--pst-...` option with an input that is no `.pst` archive |
| `pst_invalid_option` | A `--pst-...` value is out of range |
| `pst_backend_unavailable` | The native package `dead-letter-pst` is not installed or cannot be loaded |
| other `pst_...` codes | The `.pst` archive, its `--output` or its listing is refused or failed; see the [core contract](contracts-core.md#outlook-pst-archives) |
| `report_write_failed` | The report could not be written; converted files are kept |
| `interrupted` | Ctrl-C ended an `.eml`, `.emlx`, `.msg` or directory run, or came before an import started |
| `convert_failed` | Any other error |

Worker-limit apply failures (`mbox_budget_apply_failed`) are reported inside the
stdout JSON result as an archive-fatal entry (`archive_fatal: true`,
`failures[].error_code`), consistent with [MBOX Workers](mbox-workers.md).

#### Exit status

The exit status of `convert` is the same with and without `--json`:

- `0` — success
- `1` — a conversion failed, or the run was refused or could not finish. Refusals
  include `--input-format` with an input that is not a directory, and a Maildir
  with `--delete-eml` or with `--output` inside it
- `2` — invalid arguments, such as an unknown `--preset`, an abbreviated flag or
  an `--mbox-workers` value that is neither an integer nor `auto`,
  or a contradictory combination: `--stdout` with `--output`, `--input-format`,
  `--delete-eml`, `--report`, `--dry-run`, `--json` or an MBOX or PST option, or `-`
  without `--stdout`.
  The error is plain text on stderr, also with `--json`
- `130` — Ctrl-C

<a id="dead-letter-diagnostics"></a>

### `dead-letter diagnostics <path> [flags]`

Reports the conversion quality of one `.eml`, `.emlx` or `.msg` file: the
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
{"error_code": "input_unusable", "hint": "Pass one readable .eml, .emlx or .msg file; directories, MBOX, PST and archive files are not supported.", "stage": "diagnostics"}
```

| `error_code` | Meaning |
| --- | --- |
| `invalid_path` | The path is invalid or names an unknown home directory |
| `input_unusable` | The input is a directory, an `.mbox`, `.pst` or `.ost` file, an archive or not a usable `.eml`, `.emlx` or `.msg` file |
| `emlx_invalid_length`, `emlx_truncated` | The message in the `.emlx` file [cannot be located](contracts-core.md#apple-mail-emlx-files) |
| `msg_invalid_format`, `msg_truncated`, `msg_budget_exceeded` | The `.msg` file [cannot be read](contracts-core.md#outlook-msg-files) or is over its limits |
| `html_markdown_failed` | The HTML body could not be converted; the hint names the recovery flags that can help |
| `conversion_error` | Any other conversion failure, including a missing file |
| `diagnostics_failed` | No diagnostics were produced, stdout could not be written, or any other error |
| `interrupted` | Ctrl-C |

If stdout is unavailable or cannot be written (including a closed pipe), both
text and `--json` modes report `diagnostics_failed` on stderr and exit `1`.

Exit status: `0` when diagnostics were printed, whatever the `state`; `1` for an
error; `2` for invalid arguments; `130` for Ctrl-C.

<a id="dead-letter-watch"></a>

### `dead-letter watch <input_dir> --output <output_dir> [flags]`

Watches a directory recursively and converts `.eml` files as they arrive, until
it is stopped. Files already present at startup are converted first. It accepts
`.eml` only, never `.emlx`, `.msg` or `.mbox` files or archives, and writes no
`.dead-letter-report.json`.

It needs the `cli` extra, which installs `watchfiles`.

```bash
dead-letter watch inbox/ --output notes/
dead-letter watch inbox/ --output cabinet/ --bundle
dead-letter watch inbox/ --output notes/ --preset clean --no-existing --json
```

Options:

- `--output DIR` — required output directory; created when missing, except in a dry run
- `--bundle` — write one Cabinet-style bundle per message (`message.md`, the source `.eml` and `attachments/`) directly under `--output`. Without it, the run writes flat Markdown files and mirrors the subdirectories of `input_dir`
- `--source-handling {copy,move}` — bundle mode only: copy (default) or move each source `.eml` into its bundle
- `--no-existing` — skip the files present at startup and convert only new or modified ones
- `--dry-run` — convert without writing output or changing sources
- `--delete-eml` — flat mode only: delete each source `.eml` after its successful conversion; with `--embed-inline-images`, inline signature images are [embedded, not stripped](#inline-images-with---delete-eml)
- `--json` — print events as JSON; see [Watch events](#watch-events)

The content flags are those of `convert`, with the same defaults and
[presets](#presets): `--preset`, the preset-controlled flags and their `--no-`
forms, `--thread-mode`, `--thread-order`, `--no-calendar-summary`,
`--allow-fallback-on-html-error` and `--allow-html-repair-on-panic`.

#### Watch source and output safety

- Sources stay in place by default, in flat and in bundle mode. Only
  `--source-handling move` or `--delete-eml` removes one.
- `--source-handling` without `--bundle`, even with the value `copy`, and
  `--delete-eml` with `--bundle` each print one plain-text line and exit `2`.
- `--output` cannot be the watched directory or a directory that contains it.
  It can be inside the watched directory; everything below it is then left out
  of the startup scan and of watching.
- The `--output` directory is fixed at startup. If it is removed, or replaced by
  a symlink or another directory, nothing more is written: the run reports a
  `watch_error` and exits `1`. On platforms with directory descriptors, writes
  stay bound to the directory opened at startup; on filesystems without inode
  numbers, replacement by another directory at the same path cannot be
  distinguished from the original.
- Symlinks inside `--output` are not followed. A message whose mirrored
  subdirectory is a symlink or a file fails with `output_unusable`, and
  watching goes on.
- Each file is read, moved or deleted only if it is still the version that was
  found stable. A file replaced while it waited is checked again; one that is
  gone, or now leads outside the watched directory, is left alone without an event.
- Output never overwrites an earlier file. A name that is taken gets a numeric
  suffix, such as `hello-2.md`.

#### Watch file selection

- A file is converted once it is stable: its device, inode, size and
  modification time stay the same between checks 0.2 seconds apart, and it has
  been quiet for about 2 seconds. A file that does not settle within 5 seconds
  is left until its next change event.
- Within a session, a file that converted successfully is skipped while its
  device, inode, size and modification time are unchanged, however late the
  event arrives. A modified, replaced or previously failed file is tried on its
  next event; a new conversion gets a new output name. The session remembers
  the 4,096 most recently seen paths.
- Nothing is remembered between sessions. A restart converts the files that are
  still in the watched directory again, unless `--no-existing` is given.
- macOS AppleDouble sidecars (`._*.eml` with the AppleDouble signature) are
  skipped. Real mail whose name starts with `._` is converted.
- A symlink that resolves outside the watched directory, or into the output
  directory, is ignored.
- Files inside the directories that `watchfiles` ignores by default, such as
  `.git`, `.venv` and `node_modules`, are not converted, also not through a
  symlink elsewhere in the watched directory.

#### Watch events

Without `--json`, stdout gets a `watching <input> -> <output> (<mode>)` line, one
`converted: <source> -> <target>` (or `dry-run: ...`) line per message and a
final `stopped: ...` line with the counts. Failures go to stderr as
`<source>: <code>: <message>`.

With `--json`, stdout is an NDJSON stream: one ASCII-escaped JSON object per
line, each flushed as it is written. Each object has `schema_version` (`1`) and
`event`:

| `event` | Other keys |
| --- | --- |
| `started` | `input_path`, `output_root`, `bundle` (boolean), `source_handling` (`copy` or `move`; `null` in flat mode), `dry_run`, `preset` (`null` when omitted), and `"include_existing"` (`true`, or `false` with `--no-existing`) |
| `converted` | `source`, `output`, `bundle`, `success` (`true`), `dry_run` |
| `failed` | `source`, `output` (`null`), `bundle` (`null`), `success` (`false`), `dry_run`, `error_code` |
| `watch_error` | `error_code`: `watch_permission_denied` or `watch_processing_error` |
| `stopped` | `files_detected`, `converted`, `skipped`, `errors` |

```json
{"bundle": null, "dry_run": false, "event": "converted", "output": "/mail/notes/sub/hello.md", "schema_version": 1, "source": "sub/one.eml", "success": true}
```

- `source` is relative to the watched directory, with `/` separators. `output`
  is the absolute path of the Markdown file and `bundle` that of the bundle
  directory; `bundle` is `null` in flat mode, and both are `null` in a dry run.
- A dry run reports each message as `converted` with `dry_run` `true`, and
  counts it in `skipped` instead of `converted`.
- `started` always comes first, before any message, and files present at startup
  are queued ahead of mail that arrives during the startup scan.
- `failed` is one message that could not be converted, and `watch_error` a
  problem of the watcher itself. Both count in `errors`, and watching goes on
  after a failed message. Neither includes the error text, which can quote mail
  content or paths; run without `--json` to read it. `error_code` is
  `output_unusable` when the message's directory below `--output` cannot be used.
- There is no `stopped` event when the watcher could not start, or when stdout
  or, without `--json`, stderr failed.
- After a stop signal or a closed pipe, the conversion that is running finishes
  and files still waiting are left untouched.
- Output names contain a slug of the subject, so treat every path as influenced
  by the sender.

A run that is refused or cannot go on prints one error. Text mode prints
`watch: <code>: <message>` on stderr; `--json` prints one line with fixed text:

```json
{"error_code": "output_overlap", "hint": "Choose an --output directory separate from (or nested inside) the watched directory.", "stage": "watch"}
```

| `error_code` | Meaning |
| --- | --- |
| `invalid_path` | `input_dir` or `--output` is invalid or names an unknown home directory |
| `input_unusable` | `input_dir` is missing, is not a directory or cannot be inspected |
| `output_unusable` | `--output` cannot be used or created as a directory |
| `output_overlap` | `--output` is the watched directory or contains it |
| `watch_dependency_missing` | `watchfiles` is not installed or cannot be imported; install it with `pip install 'dead-letter[cli]'` |
| `watch_stdout_unavailable` | `--json` was given but there is no usable stdout |
| `watch_stdout_write_failed` | An event could not be written to stdout, other than to a closed pipe |
| `watch_failed` | Any other I/O error, such as a failed write to stderr, or, with `--json`, any unexpected error |

#### Watch exit status

- `0` — a clean stop: SIGTERM or SIGHUP (Linux and macOS), or a reader that
  closed the stdout pipe. Messages that failed to convert do not change it, so
  check the `errors` count or the `failed` events
- `1` — the run was refused at startup, or a watcher, `--output`, stdout or
  stderr error ended it, also when a signal arrives before it has finished
- `2` — invalid or contradictory flags; the error is plain text on stderr, also
  with `--json`
- `130` — Ctrl-C (SIGINT)

A SIGTERM or SIGHUP that was already ignored at startup, for example SIGHUP
under `nohup`, stays ignored.

### `dead-letter doctor [--json]`

Validates runtime environment. Checks:

1. Python version (>= 3.12 required)
2. Core dependencies importable (`mail-parser`, `nh3`, `html-to-markdown`, `selectolax`, `idna`)
3. CLI extras (`cli_extras`): whether `watchfiles`, needed by [`dead-letter watch`](#dead-letter-watch), can be imported; `skip` when it cannot
4. MCP extras (`mcp_extras`): gated on `mcp` first so a `dead-letter[cli]` install (which pulls in `anyio` through `watchfiles`) reports `skip` rather than `err`; `ok` when `mcp`, `anyio`, `mcp.server.mcpserver`, and `yaml` (required by `mcp[skills]`) are importable, `err` when `mcp` is incompatible/broken or `anyio`/`pyyaml` is missing

The four checks are `python_version`, `core_dependencies`, `cli_extras`, and `mcp_extras` in `--json` output.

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
    {"name": "core_dependencies", "status": "err", "message": "...", "fix": "..."}
  ],
  "platform": "darwin",
  "python": "3.12.8",
  "schema_version": 1,
  "version": "x.y.z"
}
```

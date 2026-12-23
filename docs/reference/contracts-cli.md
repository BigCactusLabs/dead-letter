---
title: dead-letter CLI Contract
doc_type: reference
status: canonical
last_updated: 2026-12-23
audience:
  - maintainers
  - contributors
scope:
  - src/dead_letter/backend/cli.py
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

Converts one `.eml` file or a directory of `.eml` files. `input_path` may also
be an `.mbox`, `.zip`, `.tgz` or `.tar.gz` archive; the archive options
(`--mbox-unescape`, `--max-message-mib`, `--mbox-bundles`, `--mbox-resume`,
`--mbox-member`, `--mbox-staging-dir`, `--mbox-timeout`, `--mbox-memory-mib`,
`--mbox-cpu-seconds`, `--mbox-max-output-mib`) are listed with their defaults in
[Gmail Takeout / MBOX](gmail-takeout.md#cli-options) and specified there, [resumable imports](mbox-resume.md)
and [MBOX Workers](mbox-workers.md). The separate `dead-letter analyze`
subcommand is specified in [Experimental analysis](experimental-analysis.md).

Options:

- `--output PATH` — output file or directory
- `--thread-mode {latest,structured}` — thread history rendering; defaults to `latest`
- `--thread-order {oldest-first,latest-first}` — section order in `structured` mode; defaults to `oldest-first` (no effect when `--thread-mode latest`)

Flags (`store_true`, default `false`, except `--strip-hidden-text`, which defaults on):

- `--strip-signatures`
- `--strip-disclaimers`
- `--strip-quoted-headers`
- `--strip-signature-images`
- `--strip-tracking-pixels`
- `--strip-hidden-text` / `--no-strip-hidden-text` (default on)
- `--embed-inline-images`
- `--include-all-headers`
- `--include-raw-html`
- `--no-calendar-summary`
- `--allow-fallback-on-html-error`
- `--allow-html-repair-on-panic`
- `--delete-eml`
- `--dry-run`
- `--report` — write `.dead-letter-report.json`
  - with `--output PATH`, the report is written to `PATH`, or to its parent directory when `PATH` ends in `.md`
  - without `--output`, file conversions write the report next to the source `.eml`
  - without `--output`, directory conversions write the report to the input directory root
  - report `results[].source` uses the source basename for file mode and source-relative POSIX paths for directory mode

A failed `.eml` conversion prints one line to stderr as `<name>: <code>: <message>` and results in exit status `1`. File mode uses the input basename, and directory mode uses source-relative paths. When the conversion provides no error code, the CLI uses `conversion_error`. An unsupported input file also produces one stderr line and exit status `1`. A `convert` path argument (the input, `--output` or `--mbox-staging-dir`) that starts with a `~` or `~user` whose home directory cannot be determined is checked before any conversion and prints one line, `<input basename>: conversion_error: <argument> names a home directory that cannot be determined`, with exit status `1`. On Windows, a `~user` for another user name expands to a sibling of the current user's profile directory (when that directory is named after the current user) instead of failing. With `--report`, an `.eml` conversion creates the `--output` report directory before converting; if the operating system refuses it (a symlink loop, a name too long, a file in the way, no permission), the CLI prints one line, `<input basename>: conversion_error: --output cannot be used as a directory: <reason>`, and exits `1`. A report that cannot be written prints `<input basename>: conversion_error: cannot write report: <reason>` and exits `1`. Without `--report`, an unusable `--output` is reported per file as above.

Archive options are checked before any conversion. An archive option with `.eml` input, `--mbox-member` or `--mbox-staging-dir` with a flat `.mbox`, or `--delete-eml` with any archive input prints one stderr line and exits `1`. A symlink loop as the archive source is an archive-level error (`mbox_archive_error`, exit `1`, also in a dry run). As `--output` it fails each message and exits `1`, except in a dry run without `--report`, which does not use the destination; with `--report`, a dry run still writes the report there, so it prints one stderr line and exits `1`. Both give the same output on every supported Python version. Archive runs report their own exit status; see [Gmail Takeout / MBOX](gmail-takeout.md).

Backward compatibility: bare `dead-letter <path>` (without `convert` subcommand) is treated as `dead-letter convert <path>` when the first argument is not a registered subcommand and does not start with `-`.

A path that starts with `-` needs the explicit subcommand and the `--` separator: `dead-letter convert -- -file.eml`. The bare-path shorthand ignores arguments that start with `-`, so `dead-letter -- -file.eml` exits `2`.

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
- `1` — one or more checks failed

`--json` emits structured output:

```json
{
  "version": "x.y.z",
  "python": "3.12.8",
  "platform": "darwin",
  "checks": [
    {"name": "python_version", "status": "ok", "message": "..."},
    {"name": "cabinet_path", "status": "err", "message": "...", "fix": "..."}
  ]
}
```

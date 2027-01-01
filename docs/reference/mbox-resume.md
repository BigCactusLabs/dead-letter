# Resumable MBOX imports

Opt-in CLI/Python resume supports one immutable, flat `.mbox` export with
either Markdown files or Cabinet-style bundles. Ordinary conversion keeps its
existing behavior. Python resume also accepts cooperative cancellation and
compressed `.zip`/`.tgz`/`.tar.gz` input through `convert_mbox_archive(...,
resume=True)`. The CLI's `--mbox-resume` takes a flat `.mbox` or an Apple Mail
`.mbox` [export package](#apple-mail-export-packages), not compressed input.
Dry runs and MCP resume are not supported. Other flags are listed in the
[MBOX CLI options](gmail-takeout.md#cli-options).

## Use

Choose a fresh output directory and enable resume on the **first** run, then
rerun the same command after interruption:

```bash
# Flat Markdown output.
dead-letter convert archive.mbox --output markdown/ --mbox-resume --report

# Markdown, source messages and retained attachments together.
dead-letter convert archive.mbox --output Cabinet/ --mbox-resume --mbox-bundles --report
```

```python
from contextlib import closing
from dead_letter.core.mbox_import import convert_mbox

with closing(convert_mbox(
    "archive.mbox", output="Cabinet", resume=True, bundles=True,
)) as results:
    for result in results:
        print(result.success, result.output, result.recovery, result.error)
```

Source files are never modified, moved or deleted. This mode does not adopt
outputs from earlier non-resume imports, deduplicate different exports, or
silently overwrite a file that happens to have the expected name. Conflicts
stop the import. Keep edited Markdown and attachments separately from managed
output while an import is still resumable.

Timed workers and their supported budgets work with both layouts. Select them
on the first run and retain the same settings on reruns:

```bash
dead-letter convert archive.mbox --output Cabinet/ --mbox-resume --mbox-bundles \
  --report --mbox-timeout 30
```

See [worker limits](mbox-workers.md) before choosing a timeout or resource budget.
The example value is not a performance recommendation. Worker crashes/timeouts
remain per-record failures; a later resume retries failed records.

`--mbox-workers` is the exception: it changes how many messages convert at once,
not the output, so it may differ on every run. After an interruption,
already-completed messages remain `reused`, messages that reached a `prepared`
receipt before publication finished are completed and reported as `recovered`,
and unprepared `started` attempts are reported as `retried`.

<a id="cancellation-and-compressed-input-0411"></a>

### Cancellation and compressed input

`convert_mbox(..., resume=True, cancel_requested=callable)` checks the callable
before the source is fingerprinted, after each 1 MiB of fingerprinting and
between records, then raises `MboxCancelled`. A cancel before or during
fingerprinting leaves no output or journal.
Completed records keep their receipts; the record in progress is retried by the
next run.

```python
from dead_letter.core import convert_mbox_archive

results = convert_mbox_archive(
    "Takeout.zip", member="Takeout/Mail/All mail.mbox", staging_dir="staging",
    output="Cabinet", bundles=True, resume=True,
)
```

Each run stages the selected member again to a new private path. The journal
binds the resolved archive path, the member name and its archive metadata, and
the staged member's SHA-256, never the random staging path, so a rerun of the
same archive and member reuses completed bundles. The member's SHA-256 is the one
computed while it was staged; resume does not read the staged member a second
time to hash it unless the staged file's device, nonzero inode, size or modification
time has changed since staging, in which case it hashes every byte again when
the current file has a verifiable nonzero inode.
Resume artifact hashing and bundle directory identity verification require
nonzero inode numbers and fail closed with `mbox_resume_unsupported` on a
filesystem that persistently reports inode `0`.
A different member, or the
same archive renamed or moved, is `mbox_resume_mismatch`. Provenance and output
bytes match a non-resumed import of the same member.

### Apple Mail export packages

`convert_mbox("Work.mbox", resume=True)` and `--mbox-resume` also accept an
[Apple Mail `.mbox` export package](contracts-core.md#apple-mail-mbox-directories).
The journal binds the resolved path of the inner `mbox` file, its size and its
SHA-256, plus the package kind and name. Exporting the mailbox again with other
contents, renaming the package, or importing the inner file under another name
into the same output is `mbox_resume_mismatch`. An inner file that is replaced,
removed or turned into a link, a link loop or a special file after the package was
classified is `mbox_resume_conflict`, also while it is being fingerprinted or
framed; the replacement's SHA-256 never enters the journal. So is an output or
`.dead-letter-resume` directory that is replaced or turned into a link during the
import: nothing is written through it, and the journal and finished outputs stay in
the original directory. An inner file that is not a valid
MBOX stream is still `mbox_archive_error`.

## Source and conversion identity

The journal is `output/.dead-letter-resume/journal.sqlite3`. Its versioned
contract binds the full source SHA-256 and size, resolved source/output paths,
conversion options, flat/bundle layout, quoting/framing policy, message/line
limits, worker settings except the worker count, Python version, dependency versions and a fingerprint
of the installed core Python sources. Editable-checkout changes invalidate reuse
too. Do not upgrade or edit the converter halfway through an import; use a fresh
destination for a changed contract. There is no force/ignore-mismatch switch.
A release that changes the default `ConvertOptions` values, such as the one that
turned signature, tracking-pixel and signature-image stripping on by default,
changes both the options and the source fingerprint. A journal written before it
is refused with `mbox_resume_mismatch`, and its outputs are left as they are.
Journals from the earlier flat-only development revision are incompatible with
this changed converter, not silently migrated.

Each record binds the scanner's ordinal, original stored-byte hash and offsets.
The archive is hashed with bounded reads before each run, then scanned in source
order; every completed output file is also hashed before reuse. A record with a
saved receipt is framed and hashed without writing its temporary EML; the EML is
staged from the same byte range, re-read and re-hashed, only if the receipt
cannot be reused. Resume saves MIME
conversion work, not the full-source verification/framing pass. It is not a
constant-time seek checkpoint. The source must remain immutable during a run;
metadata checks detect ordinary replacement/mutation, not adversarial restoration
of timestamps or an operating-system snapshot.

`--report` is excluded from the conversion identity. It can be added on a rerun
to rebuild a lost report without reconverting completed messages.

## Publication and recovery

The journal tracks `started`, `prepared`, `complete`, and `failed` records.
Before converting, it commits ownership of one private staging directory. The
existing converter writes there. On success the parent flushes the complete
output and records fingerprints and diagnostics as a prepared receipt. Only
then does it publish, sync directories where supported, and commit completion.

**Flat output** uses a same-filesystem, no-replace hard link. A destination that
appears during publication is accepted only when its bytes match the prepared
size/hash. There is no fallback to an overwriting rename or partially visible
copy when hard links are unavailable. Normal completion removes the private
staged copy, not final Markdown.

**Bundles** retain the usual `<index>-<hash>/message.md`, `source.eml` and optional
`attachments/` layout. A receipt inventories every retained file's relative name,
size and SHA-256, the presence of the attachment directory, and the staged bundle
directory's device/inode identity. Zero-byte attachments and empty attachment
directories remain distinguishable from absent ones. The complete directory is
published in one no-replace rename; final output is never assembled file by file.

| Platform | Bundle publication |
| --- | --- |
| Linux | `renameat2(RENAME_NOREPLACE)` through libc. |
| macOS | `renamex_np(RENAME_EXCL)` through libc. |
| Windows | `os.rename`, which refuses an existing destination. |

The actual filesystem is probed before message conversion, including refusal to
replace an **empty** destination directory. An unavailable primitive, unsupported
filesystem, or different staging/output filesystem fails with
`mbox_resume_unsupported`. No overwriting/copy fallback is used. Python rename
audit events are preserved for the libc calls.

| State found on restart | Action |
| --- | --- |
| Complete receipt and matching output | Return the existing Markdown path without invoking MIME conversion or a worker, writing the journal, or syncing directories. |
| Prepared receipt and matching final output | Commit the missing completion receipt; do not create a second output. |
| Prepared receipt, no final output, matching staged output | Publish the already-converted file or whole bundle and commit completion. |
| Failed/unprepared record, or a wholly missing completed output | Retry at the original stable name. |
| Modified output/staging, missing or added bundle members, unexpected contents, linked artifact or inconsistent receipt | Stop with a conflict; do not overwrite, suffix around, or patch the conflicting output. |

A replaced bundle directory is a conflict even if all its bytes match: it is not
the directory whose identity was recorded before publication. A missing *whole*
bundle can be retried; a missing attachment or `source.eml` inside an existing
bundle is treated as an edit, not permission to repair that directory. Symlinks,
junctions, nested attachment directories and special files are rejected.

Unprepared partial bundle staging is retained inside the private state directory
as `.abandoned-<record>-<attempt>` before retry, rather than recursively deleting
uncertain attachment data. An over-limit bundle is retained as
`.abandoned-<record>-limit` (see [Results and reports](#results-and-reports)).
Unexpected layout is a conflict. Successful publication moves the complete
bundle out and removes only its empty staging wrapper. Recovery
does not recursively delete final output. Retained abandoned attempts consume disk
space and can contain private mail; inspect them locally after stopping all imports
before any manual removal. Do not remove the active journal or lock to clear a conflict.

The SQLite database grows with record count; in serial mode only the current
record is loaded into Python, while with `--mbox-workers` above 1 a bounded
barrier batch (at most `max(workers * 4, 16)` buffered items and `workers`
in-flight worker jobs within 128 MiB, except that a single oversized message still
runs alone and one additional message may already be staged for the next batch)
is held at once. Receipts are capped at 1 MiB, bundle manifests at 4096 total files,
and the SQLite page cache is configured for approximately 2 MiB. Duplicate JSON
receipt keys are rejected. These bounds are not a cap on the existing MIME parser's
memory use. Reserve space for output, journal, one staged output/bundle, retained
abandoned attempts, existing message/worker staging, and report spooling.

## Results and reports

`MboxConversion.recovery` is `None` for ordinary imports. Resume results add:

```json
{"status": "reused", "attempt": 1}
```

Statuses are `new`, `reused`, `recovered`, or `retried`. `attempt` increments
before a new conversion attempt, including one interrupted before parsing.
`success` and `error` still determine whether that attempt succeeded; a `retried`
record can fail again. Report entries retain source order, output paths, original
`mbox` provenance and diagnostics, with this optional `recovery` object added.
Bundle output paths refer to `message.md`, not the directory or a receipt manifest.

For resume runs, `mbox_options` adds `resume: true` and `recovery_counts` for the
four statuses. The existing `summary.written` counts successful output references,
**including reused outputs**, not just newly written files. Use recovery status
and `success` together to measure fresh work.

Resume reports use collision-safe names: `.dead-letter-report.json`, then
`.dead-letter-report-2.json`, and so on. Earlier reports, including user edits,
are not overwritten. A report interrupted after a message's durable journal
commit may omit that message. Rerunning with `--report` rebuilds source-order
entries from verified receipts and new results. Neither a completed output nor a
report by itself is treated as a completion receipt.

A message whose receipt (mainly its diagnostics) would exceed 1 MiB is a
per-record failure with `mbox_resume_receipt_limit`, not a fatal error. Its
result has `success: false`, its `mbox` provenance and no output or diagnostics.
The staged Markdown is removed, nothing is published for that record, and the
import continues. A rerun retries the record at its stable name; with unchanged
options it fails the same way without blocking or overwriting other records.
With timed workers, the worker's own 1 MiB result cap reports such a message as
`mbox_worker_invalid_result` instead.

In bundle mode the same per-record failure covers a bundle with more than 4096
files (for example a message with thousands of attachments) or a bundle receipt
over 1 MiB. Both limits are checked before members are hashed. Nothing is
published for that record and later records continue. The converted bundle is
retained once, privately, as `.abandoned-<record>-limit`, not recursively
deleted. While that copy exists, a rerun records a new attempt (`retried`) and
fails it with the same code without reconverting the message, so reruns neither
block later records nor add another copy. Removing the retained copy (after
stopping all imports) makes the next run reconvert the message, which retains
one new copy if it is still over a limit.

The following stop the import. Conflicts use `mbox_resume_conflict`;
incompatible contracts use `mbox_resume_mismatch`, whose message directs you to a
new output directory; a competing writer uses
`mbox_resume_busy`. MBOX framing failures use `mbox_archive_error` with the same
fixed message as a non-resume import. Filesystem/database failures use
`mbox_resume_io_error` and retain state for inspection/retry. When hard-link
publication fails with `EPERM`, `ENOTSUP`, `EOPNOTSUPP` or `EXDEV`, the message
is "Output filesystem does not support hard links required for resume". Other
messages name only a known errno or SQLite result code, such as `ENOSPC`, never
paths or OS-provided text. Fatal resume errors, including an unreadable source,
are yielded with `mbox is None`, not raised and not given a fabricated message
identity. CLI success remains 0, errors 1, and Ctrl-C 130; on Linux and macOS, SIGTERM and SIGHUP end the CLI with that signal (shell status 143 or 129) unless already ignored or handled ([details](gmail-takeout.md#large-archives-and-failures)). Unsupported input
combinations are rejected before conversion. The bundle-publication probe runs
before the journal records its layout, so a failed probe leaves only the state
directory and its lock file, no converted message output, and the same output
can still be used for a flat resume.

## Concurrency, durability and limits

A persistent lock file is held for the iterator's lifetime: POSIX `flock`, or a
Windows nonblocking byte-range lock. A competing resume writer fails rather than
waiting indefinitely. The OS releases the lock when the process dies; **do not
delete the lock file** to clear it. Python callers must close an iterator they
stop consuming. Non-resume runs and external editors do not participate in this
lock, so do not write to the same output directory concurrently.

Every record transition (`started`, `prepared`, `complete`, `failed`) is its own
SQLite transaction, flushed before the next step starts. Transitions are never
combined, within one record or across records. Staged file contents are flushed
before the prepared receipt. Each newly converted record therefore costs several
file, directory and database flushes, so a first resume run is noticeably slower
than an ordinary import; reruns only hash and verify completed outputs, and do
not write the journal. The [journal durability](#journal-durability) section
describes the database settings. POSIX directory flush failures
stop the import; Windows has no portable directory-flush operation here, so its
power-loss durability is weaker. The database and output still are **not one
atomic filesystem transaction**; reconciliation bridges their process-crash gap.
This is not a universal power-loss guarantee. Hardware/filesystems can violate
flush or lock expectations. Use a trusted local filesystem with the appropriate
publication support, not a network share or synchronized/cloud folder. Hostile
concurrent filesystem mutation and edits to private journal state are outside
the contract. Do not relocate or restore managed bundles while retaining the old
journal: directory identity is part of bundle reuse. The recorded identity is the
bundle directory's inode number, not its device number, so remounting the same
volume or rebooting does not by itself make completed bundles conflict.

### Journal durability

The journal uses SQLite's write-ahead log (WAL). Opening it takes these steps,
in this order:

1. `journal.sqlite3` and its `-journal`, `-wal` and `-shm` companions must each be
   a regular file or absent. A link (also a dangling one), directory or special
   file is `mbox_resume_conflict`; SQLite is not started and the link's target is
   not read or changed.
2. `PRAGMA locking_mode=EXCLUSIVE` is set before anything reads the database,
   followed by `PRAGMA cache_size=-2048` (which reads the schema and recovers
   any `-wal` left by an interrupted run without creating a `-shm` file).
3. The saved contract is compared against the recovered database. A journal
   that belongs to another import is refused here without checkpointing or
   mutating its journal mode or `-wal` file.
4. `PRAGMA journal_mode=WAL` is requested and the returned mode is checked. In WAL
   mode `synchronous=FULL` flushes the log on every commit.
   `wal_autocheckpoint=1000`, SQLite's default, bounds the log during long imports.
5. If SQLite does not report `wal`, the journal uses `journal_mode=DELETE` with
   `synchronous=EXTRA`. `DELETE` is never combined with `FULL`, which would not
   flush the directory after a commit.

With exclusive locking set before WAL is first used, SQLite keeps the WAL index in
private memory, so an import creates no `-shm` file and needs no shared memory.
It also admits only one connection: while an import runs, any other program that
queries the journal gets `SQLITE_BUSY`. This is a second barrier behind the resume
lock. SQLite's WAL-reset defect needs two or more connections that write or
checkpoint at the same time, which this rules out.

A run that ends normally moves the log into the database with
`PRAGMA wal_checkpoint(TRUNCATE)` and closes it, which leaves only
`journal.sqlite3` and `lock`. If that checkpoint fails, the run ends with
`mbox_resume_io_error` even though every record was already returned; the receipts
stay in the `-wal`. On any abnormal exit (cancellation, `ENOSPC`, a replaced
output directory, a refused contract, or another error), `SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE`
keeps SQLite from running an implicit checkpoint or removing `-wal` on close,
and the original error is reported instead of a checkpoint error.

**After a crash or an error, `journal.sqlite3-wal` can hold the only copy of
committed receipts.** Do not delete it. To move or copy the state directory, first
let a rerun finish, or keep `journal.sqlite3` and `journal.sqlite3-wal` together.
Without the `-wal`, the journal goes back to its last checkpoint, which can be
empty. Outputs published since then have no receipt, so the next run stops with a
conflict and does not overwrite them.

**When the disk is full**, the failed transition is rolled back and the import
stops with `mbox_resume_io_error`. It names `SQLITE_FULL` if the database write
failed, or `ENOSPC` if writing or flushing an output failed. Other write errors are
named the same way, for example `SQLITE_IOERR`. The database, the `-wal`, staging and
published outputs are kept. Free some space and run the same command again: it
continues from the last committed transition.

### Private state

The state directory contains local source paths, hashes, conversion diagnostics
and bundle attachment filenames; leftover staging can contain message text and
attachment bytes. Treat the entire directory as private, not a model-safe summary.
Do not edit its database or copy it while an import is running. Deleting the
journal loses resumability; existing outputs then conflict rather than being
silently adopted. A hard-killed timed-worker parent can still leave the existing
worker's system-temporary files; resume does not change process-tree cleanup guarantees.

The automated tests use synthetic archives and actual process exits, including
partial attachment writes, output publication and the journal/report gap in direct
and worker modes. They do not simulate every hardware power-loss behavior.
Real multi-GB Takeout acceptance remains
[#138](https://github.com/BigCactusLabs/dead-letter/issues/138).

## Design references

- [SQLite atomic commit](https://sqlite.org/atomiccommit.html): journal ordering,
  locks and the limits of filesystem flush assumptions.
- [SQLite WAL without shared memory](https://sqlite.org/wal.html#use_of_wal_without_shared_memory):
  exclusive locking before the first WAL access keeps the WAL index out of a `-shm` file.
- [SQLite synchronous](https://sqlite.org/pragma.html#pragma_synchronous):
  `FULL` syncs the WAL after each commit; `EXTRA` adds a directory sync after
  rollback-journal unlink in `DELETE` mode.
- [Python file operations](https://docs.python.org/3/library/os.html#os.link):
  hard links and Windows rename behavior; ordinary Unix rename can replace destinations.
- [Linux rename](https://manpages.debian.org/bookworm/manpages-dev/rename.2.en.html):
  `RENAME_NOREPLACE` requires filesystem support.
- [Apple XNU rename manual](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/man/man2/rename.2):
  `RENAME_EXCL` rejects an existing destination.
- [Windows byte-range locks](https://docs.python.org/3/library/msvcrt.html#msvcrt.locking):
  nonblocking lock acquisition and explicit unlock.

These references explain the primitives, not proof of this implementation's
power-loss behavior. See [the Takeout guide](gmail-takeout.md) for framing and
source-preservation constraints.

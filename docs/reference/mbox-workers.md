# MBOX message workers: timeouts and crash containment

Install any CLI/Python route from the
[installation and distribution map](distribution.md). Flag names and defaults
for the whole importer are in the [MBOX CLI options](gmail-takeout.md#cli-options).

## Use

```bash
dead-letter convert archive.mbox --output markdown/ --report --mbox-timeout 30

dead-letter convert archive.mbox --output Cabinet/ --report \
  --mbox-bundles --thread-mode structured --mbox-timeout 30
```

`--mbox-timeout` takes a finite, positive number of seconds. It opts into a fresh
Python process for each message admitted by the existing source-byte/line limits.
There is no default timeout: without this flag, conversion remains in-process.
The illustrative 30-second budget is not a universal performance recommendation;
allow for interpreter startup, imports and the complexity of each message.

```python
from contextlib import closing
from dead_letter.core.mbox_import import convert_mbox

with closing(convert_mbox("archive.mbox", output="markdown", timeout_seconds=30)) as results:
    for result in results:
        print(result.source, result.success, result.error)
```

Python callers can pass `None` to disable the option. Zero, negative values,
booleans, NaN, and infinities are rejected. The flag is MBOX-specific; it cannot
silently change standalone EML or MCP conversion. `--dry-run` also uses the
worker when a timeout is selected, but does not publish message files.
`--dry-run --report` still explicitly writes the normal conversion report.

## What happens to one message

The parent frames and stages one EML exactly as before. It creates a private
worker workspace and a parent-generated JSON request containing the record
identity, staged EML path and conversion options. Email content cannot choose
an executable, shell command, provider, destination, or timeout.

A fresh interpreter invokes the **same `_convert_record` implementation** used
by ordinary MBOX conversion. Only its destination differs: it writes into its
private workspace, never the user's final output directory. This preserves
Gmail metadata, quoting policy, MIME selection, thread rendering and attachments
without a second conversion implementation.

After the worker exits successfully, the parent validates a JSON receipt capped
at 1 MiB. It checks the schema, message index/hash, status types and allowed error
codes; duplicate JSON fields and non-finite numeric values are rejected. The
receipt contains status and diagnostics, not a serialized MIME object or a path
for the parent to execute/follow. Actual publication paths come from the
parent's record identity. Expected artifact files must be regular files; bundle
members are restricted to the existing flat layout, with links and special
files rejected before publication.

The parent then copies completed artifacts with the existing collision-safe
writers. Temporary parser output is discarded on timeout or abnormal exit.
The worker is killed and reaped before its input EML is reused or its workspace
is removed; [precise limits](#precise-limits) covers Windows
virtual-environment launchers. By default only one worker is active at a time;
[parallel workers](#parallel-workers) are opt-in. There is never a shared result
queue or a reused worker process.

## Parallel workers

Starting a fresh interpreter for every message takes most of the time of a timed
import. `--mbox-workers` (`workers` in Python) runs several of them at once:

```bash
dead-letter convert archive.mbox --output markdown/ --report \
  --mbox-timeout 30 --mbox-workers 4
```

```python
convert_mbox("archive.mbox", output="markdown", timeout_seconds=30, workers="auto")
```

The value is an integer from 1 to 32, or `auto`, which uses one worker per CPU
up to 4. The default is 1. More than one worker, or `auto`, requires
`--mbox-timeout` (`timeout_seconds`) on every host; without it, or with a value
out of range, the import is refused before any archive staging or output. The
MCP tool has no such option.

**Output does not depend on the count.** Files, provenance, diagnostics, errors
and their order are those of a one-worker import.

**How a batch runs.** The importer stages up to N admitted messages, each in
its own private file, and runs one fresh worker for each at the same time. It
waits until every worker of the batch has exited and been reaped, and removes
the staged files. Then it publishes and yields one message at a time, in archive
order, before it frames the next batch. So no worker runs while the caller holds
a result, and stopping after a message leaves the later messages of its batch
unpublished. The slowest message of a batch decides how long that batch takes.

**Limits are per worker.** The timeout and every [resource
budget](#optional-resource-budgets) apply to each worker separately. Plan for N
times the memory, CPU and temporary disk space of one worker: with
`--mbox-memory-mib 2048 --mbox-workers 4`, workers may use up to 8 GiB together.
A batch also stops growing before its stored messages exceed 128 MiB
(`DEFAULT_MAX_INFLIGHT_BYTES`). One message always runs, even if it is larger
than that, and one more may already be staged for the next batch. This bounds the
stored input, not what workers allocate while parsing it.

**Failures.** A timeout, crash, invalid receipt or exceeded budget fails one
message and leaves the others of its batch alone. An error that ends the import
is reported where a one-worker import reports it:

| Event | Earlier messages of the batch | Later messages of the batch |
| --- | --- | --- |
| A worker cannot be started, or cannot apply its budget | Finish, and are published and yielded | Stopped and discarded |
| Malformed archive data or a resume conflict behind queued messages | Converted, published and yielded before the error | Not started |
| Cancellation or Ctrl-C | Already yielded ones stay; all others are discarded | Stopped and discarded |

On cancellation or Ctrl-C every worker of the batch is stopped, killed and
reaped at once, and all staged files and workspaces are removed.

With [`--mbox-resume`](mbox-resume.md), only the importer's own thread writes the
journal or publishes, in archive order. The worker count is not part of the
journal's contract, so a rerun may use another one.

## Errors and reports

Each failed worker still has its original `source` and `mbox` provenance, so it
can be located without leaking a private parser traceback. The following worker
errors use fixed messages and `stage: worker`:

| Code | Meaning |
| --- | --- |
| `mbox_message_timeout` | The worker exceeded its time budget. |
| `mbox_worker_crashed` | The interpreter exited abnormally, including without a normal receipt. This is not a diagnosis of a particular native-library bug. |
| `mbox_worker_invalid_result` | The receipt is missing, malformed, oversized, or inconsistent with the record. No output is published even if some temporary artifacts exist. |
| `conversion_error` / `html_markdown_failed` | The existing conversion pipeline returned a recoverable message error. |
| `mbox_publish_failed` | The worker completed but artifact validation or final copying failed. Newly created incomplete final output is cleaned up. |
| `mbox_storage_error` | Conversion or worker bookkeeping encountered storage exhaustion (`ENOSPC`/`EDQUOT`), or the worker returned the reserved storage-failure exit status. Private exception text is not exposed. |

The core yields these as record failures, allowing callers to decide whether
later records should continue. Empty/oversized records already
rejected by the scanner do not launch a worker and retain their existing error
codes. An OS-level failure to launch a process is archive-fatal instead of
repeatedly attempting the unavailable executable for every remaining message.

The report stores the effective setting in `mbox_options.timeout_seconds`, with
`null` meaning the default in-process path. Report layout and exit status are
otherwise the same as for in-process conversion
([reports and exit status](gmail-takeout.md#large-archives-and-failures)).
`mbox_options.workers` holds the number of workers used, also for `auto`, and is
`null` in-process.

**Storage transport:** a failure receipt carries
`mbox_storage_error` when conversion catches an actual `ENOSPC`/`EDQUOT`.
If storage exhaustion prevents writing even that receipt or budget control
status, the worker returns reserved exit status 5. That path deliberately needs
no writable control file. Unexpected Python `SystemExit(5)` is normalized to
an ordinary crash; a native `os._exit(5)` cannot be distinguished from the
reserved outcome and also yields `mbox_storage_error`. This is a fail-closed
worker protocol result, not proof of a particular native failure's cause.

<a id="cooperative-cancellation-0410"></a>

## Cooperative cancellation

`convert_mbox()` and `convert_mbox_archive()` accept a thread-safe
`cancel_requested` callback, with or without `resume=True`. The framer checks it between bounded reads and
writes; the timed-worker supervisor polls every 100 ms and kills/reaps its
direct child, or every worker of a [parallel batch](#parallel-workers), before raising `dead_letter.core.mbox.MboxCancelled`. Cancellation
before final publication withholds that message. Once publication starts, the
result is yielded before another cancellation check so the caller can count
any completed output. Close the iterator on every early exit.

This does not preempt blocked OS calls or an in-process MIME conversion.
With parallel workers the callback is also called from supervisor threads.
Without a callback, existing CLI/Python callers keep their behavior, and the MCP
tool does not gain cancellation implicitly. A resume run retries the record that was in
progress. See the [core runtime contract](contracts-core.md#streaming-mbox-conversion).

## Optional resource budgets

Budgets are opt-in and apply only in worker mode. Without them, worker conversion is unchanged.

```bash
# Linux and macOS: CPU time and per-file output size.
dead-letter convert archive.mbox --output markdown/ --report \
  --mbox-timeout 60 --mbox-cpu-seconds 30 --mbox-max-output-mib 256

# Linux: address space. Windows: committed memory, not RSS.
dead-letter convert archive.mbox --output markdown/ --report \
  --mbox-timeout 60 --mbox-cpu-seconds 30 --mbox-memory-mib 2048
```

```python
convert_mbox("archive.mbox", output="markdown", timeout_seconds=60,
             cpu_seconds=30, memory_limit_mib=2048)  # Linux / Windows
```

Each value is a positive integer. A budget without `--mbox-timeout`
(`timeout_seconds`) is a usage error, reported before any conversion or output.
The wall-clock timeout remains the universal backstop on every platform.
On Linux and macOS each worker also enforces its own deadline one second after the timeout (a worker ended by its own `SIGALRM` is reported as `mbox_message_timeout`), and exits when its parent's end of a stdin pipe closes or its parent pid changes (reparenting), so a worker does not outlive a stopped or killed parent even if a forked helper keeps the pipe open. Both bounds are armed before the worker imports `dead_letter` or its parsers. While native code holds the GIL, only that deadline applies.

| Control | CLI / Python | Linux | macOS | Windows | Mechanism and limitation |
| --- | --- | --- | --- | --- | --- |
| Memory | `--mbox-memory-mib` / `memory_limit_mib` | Supported | **Unavailable** | Supported | MiB of virtual address space with Linux `RLIMIT_AS`; MiB of committed memory with Windows `JOB_OBJECT_LIMIT_PROCESS_MEMORY`. Neither is an RSS ceiling. Linux counts interpreter/native-library mappings and reservations; Windows denies commits over its limit. The same numeric value does not mean the same accounting on both platforms. |
| CPU time | `--mbox-cpu-seconds` / `cpu_seconds` | Supported | Supported | Supported | POSIX `RLIMIT_CPU`: `SIGXCPU` at the limit, with the hard limit one second later. Windows `JOB_OBJECT_LIMIT_JOB_TIME`: user-mode CPU seconds, checked periodically by the OS, so termination may overshoot. Neither bounds blocked time; the wall timeout does. |
| Output size | `--mbox-max-output-mib` / `max_output_mib` | Supported | Supported | **Unavailable** | MiB **per file**, not total output or free disk. `RLIMIT_FSIZE` / `SIGXFSZ` bounds each Markdown file, attachment and bundle `source.eml` copy. A bundle whose source message exceeds the limit fails. |

The parent decides this matrix before the first message and never silently
drops a requested control. An unsupported control fails with
`mbox_budget_unsupported`, including Windows output size combined with otherwise
supported CPU/memory flags. Other platforms remain unsupported.

Every worker is launched by running the installed worker file as a script
(`python -I -B <path>/_mbox_worker.py`) rather than `python -m`. Importing a
module with `-m` would first import the `dead_letter` package and its MIME and
HTML libraries. As a script, the worker imports only the standard library, arms
its lifetime bounds, disables core dumps, and applies any requested resource
limits before importing `dead_letter`. `-I` keeps the script directory off
`sys.path`, and `-B` disables `.pyc` writes, so imports never write files
against an output limit. No `preexec_fn` is used; CPython documents it as
unsafe in threaded parents. Resource limits reach the worker as
parent-generated arguments; email content cannot set them. The
interpreter/stdlib bootstrap before limit application is not itself a
guaranteed bounded allocation phase.

### POSIX limits

After a best-effort attempt to disable core dumps, the worker lowers its own
soft and hard limits before package imports or reading the staged EML. Each
is the smaller of the requested value and the inherited one, so stricter host
limits are never raised. For example, an inherited CPU limit of (20 s,
unlimited) with `--mbox-cpu-seconds 30` becomes (20 s, 31 s). The receipt is
capped at 1 MiB and the smallest output budget is 1 MiB, so a valid receipt fits.

### Windows Job Objects

The parent creates a fresh job named with the per-launch random nonce, sets
its limits, then queries them back before starting a worker. It refuses an
already-existing name instead of adopting or modifying another job. The worker
opens this job with assignment rights only and joins before importing the
package. Its temporary handle is closed immediately; only the parent keeps a
job handle. No extra runtime dependency is added.

Before accepting a clean worker exit, the parent also verifies that the job's
lifetime `TotalProcesses` count is at least one. This includes terminated
members, whether the interpreter is the direct child or runs behind a virtual
environment launcher. An empty job or a failed accounting query aborts with
`mbox_budget_apply_failed`.

The job permits one active process and has kill-on-close enabled, with no
breakaway flags. This also rejects ordinary child-process creation by the
budgeted parser. Existing host/CI job policies remain in force: incompatible
nested-job assignment aborts instead of retrying without enforcement. The
parent closes the handle on launch failure, timeout, cancellation, query
failure and normal exit. Each [parallel worker](#parallel-workers) has its own
job. This is containment for a pipeline of one process per message, not a general hostile-process-tree or security-sandbox promise.

In a Windows virtual environment `sys.executable` can be a launcher that runs
the real interpreter as its child, so the direct worker the parent reaps is not
necessarily the process in the job. When the parent has to kill a running
worker (timeout, cancellation or a failure while it waits), it reaps the direct
worker, calls `TerminateJobObject`, and polls the job's `ActiveProcesses` count
every 10 ms until it is zero, for at most 5 seconds. Only then does it close
the handle and remove the workspace, which the exiting interpreter may still
hold open. Microsoft documents that count as decremented once a terminated
process has exited and all references to it are released. If the bound
expires, the handle is closed anyway (kill-on-close stays set) and the record
keeps its timeout or cancellation outcome. The drain cannot see an interpreter
killed before it joined the job, yet that interpreter's working directory and
open control file still lock the workspace. On Windows, workspace removal
therefore retries a sharing violation every 50 ms for at most 5 seconds; a
workspace still locked after that surfaces as an archive error. A worker that exits on
its own is not drained, because a launcher relays its interpreter's exit status
and so exits after it. A failure to query, terminate or close the job is
`mbox_budget_apply_failed`, except that a Ctrl-C, task cancellation or
cooperative MBOX cancellation (`MboxCancelled`) already in
progress is kept and carries the cleanup failure as an exception note.

CPU exhaustion is established from the **signaled job object** after the worker
exits, or, for a nonzero worker exit, from accounting `ThisPeriodTotalUserTime`
at or above the configured job CPU limit. This counts user time since the limit
was set. Both values use 100-nanosecond ticks; accounting
avoids depending on which handle Windows signals first. Windows exit code 1816
alone is ambiguous and remains an ordinary crash without that job evidence.
The committed-memory limit uses the same Python
`MemoryError` monitoring and nonce-authenticated outcome path as Linux.

### macOS memory decision

Memory is unsupported on macOS because it cannot be enforced; requesting it
fails with `mbox_budget_unsupported` before conversion. XNU's
`RLIMIT_AS` accounting includes a very large virtual-address-space baseline,
so substituting a typical RSS-sized number is not a usable memory ceiling.
Apple's archived `setrlimit(2)` description treats `RLIMIT_RSS` as a reclaim
preference under memory pressure, not a dependable hard allocation cap.

Parent-side RSS polling would be a **soft watchdog**, not an equivalent budget:
allocations can spike between samples and continue until the parent runs and
termination completes. It cannot promise prevention of host memory exhaustion.
A future watchdog would need a separately named control/report contract,
process-identity-safe sampling, a defined sampling interval, fail-closed handling
when counters are unavailable, and tests for spikes, blocked workers and
cancellation on supported macOS versions. None of that monitoring exists, and
no macOS hard-cap or polling performance result is claimed. An optional soft
watchdog is deferred to
[#220](https://github.com/BigCactusLabs/dead-letter/issues/220) until
real-corpus evidence (#138) shows it is needed.

### Budget failures

| Code | Scope | Meaning |
| --- | --- | --- |
| `mbox_budget_unsupported` | Usage error, before conversion | The control is unavailable on this platform (message names the control, flag and platform). CLI exit code 1, no output or report. |
| `mbox_budget_apply_failed` | Archive-fatal | A requested limit could not be configured or verified, or Windows job setup/join/state/cleanup failed. No unenforced retry; the import stops with an archive error entry. |
| `mbox_message_resource_limit` | One record | The worker exceeded a budget. The message names the limit when determined: CPU time (`SIGXCPU` or Windows job signal/accounting), per-file output (`SIGXFSZ`), or memory (a `MemoryError` observed under a memory budget). |

An exceeded budget is handled like a timeout: the worker is reaped, its private
workspace and any partial artifacts are discarded unpublished, and later
records continue. Outcomes that cannot be attributed to a budget stay
`mbox_worker_crashed`. That includes a native library aborting on allocation
failure under a memory budget, and the POSIX kernel `SIGKILL` backstop one
second after the CPU soft limit.

The worker reports apply-failed and memory-limit outcomes with a distinct exit
status. That status only counts if the worker also wrote a small control file,
`budget-status.json`, carrying a random nonce the parent issued for that launch.
The worker opens the control file and encodes its contents before any limit is
applied, so writing it later needs no allocation. Any other exit with the same
number, including a `SystemExit` raised during conversion, is
`mbox_worker_crashed`.

**Memory detection.** Parts of the EML pipeline recover from errors on purpose;
for example, an attachment that fails to decode is skipped. Under a memory
budget, such a recovery could publish a message with an attachment silently
missing. To prevent that, a memory-budgeted worker uses a `sys.monitoring`
`RAISE` callback (Python 3.12+) during conversion. The callback records every
`MemoryError` that reaches a Python frame, including one raised by a C function
such as a base64 decoder and later caught. If any was recorded, the whole
record is withheld as a memory-limit outcome. A worker that cannot get a free
monitoring tool ID treats this as a failure to apply the budget. Known gap: a
native library that hits and handles an allocation failure internally, without
raising into Python, is not observed.

The report records the requested values in `mbox_options.memory_limit_mib`,
`mbox_options.cpu_seconds` and `mbox_options.max_output_mib`, with `null` when a
control is not set. The same options reach workers for ZIP/TGZ input; archive
staging and parent framing are not covered by a per-worker resource budget.

**These are resource limits, not a sandbox.** They do not restrict filesystem
or network access, user privileges, or what native code can read. Existing
synthetic amplification measurements (parent RSS, staging and final disk use)
are in the [worker benchmark](https://github.com/BigCactusLabs/dead-letter/blob/v0.4.12/docs/project/2026-09-24-mbox-worker-benchmark.md);
they are not a recommendation for budget values.

## Precise limits

**This is process-lifetime containment, not a security sandbox.** Without the
opt-in [resource budgets](#optional-resource-budgets) it is not a memory cap.
The child runs with the user's normal privileges and inherited environment.
Python isolated mode (`-I`) excludes current-directory/PYTHONPATH import
shadowing; it does not deny filesystem or network access. The normal conversion
pipeline remains local and introduces no network calls. Host-level restrictions
are still needed for adversarial native code, memory ceilings where no budget
is available, disk quotas, or guaranteed isolation from other user data.

The wall-clock budget starts after process creation and covers worker
startup/imports, parsing, rendering and temporary output. It does **not**
time-limit archive framing, creating the process, parent-side receipt
validation/final copying, or report I/O. OS scheduling, process creation and
uninterruptible I/O can delay termination. Cleanup waits for the direct worker
to exit, rather than knowingly reusing an input while it is still running.
Under a Windows virtual-environment launcher the direct worker is the launcher:
a killed budgeted worker's interpreter is drained through its job, within the
bound described in [Windows Job Objects](#windows-job-objects), but an
unbudgeted worker has no parent-owned job, so the parent does not wait for that
interpreter beyond the bounded Windows workspace-removal retry. The current parser path has no child process tree; unbudgeted
workers and the POSIX supervisor do not promise to terminate hypothetical
future grandchildren.

Child stdout/stderr go to the OS null device rather than memory buffers or
normal logs. On POSIX, the worker makes a best-effort attempt to disable core
dumps before importing native parsers. External crash collectors and Windows
dump services remain host policy; this is not a universal no-dump guarantee.

One fresh interpreter per message adds startup overhead and an extra output-copy
step; [parallel workers](#parallel-workers) overlap the startup, not avoid it. In bundle mode, reserve disk space for the worker's temporary source and
attachment copies as well as final output. Worker-local allocations disappear
with the process, but without a supported memory budget a single message can
still exhaust host memory before its time budget expires. Do not interpret the
existing 64 MiB source limit as a 64 MiB resident-memory bound.

Parent publication still uses the existing writers: a file can be visible while
being copied, and ordinary exceptions trigger cleanup. Output plus report receipt
are **not one transaction**. Parent SIGKILL/power loss, repeated interruption
during cleanup, and a machine-wide resource failure remain outside recovery
guarantees; after a parent SIGKILL the worker still stops (on Linux and macOS), but temporary directories can remain. If the parent dies during worker interpreter startup while a forked helper holds the pipe open, only the worker's own deadline stops it. The CLI handles SIGTERM and SIGHUP like Ctrl-C unless they were already ignored or handled. Reruns remain collision-safe, not deduplicated or resumable, unless
you opt into the `--mbox-resume` journal (see
[resumable MBOX imports](mbox-resume.md)). See the
[base Takeout contract](gmail-takeout.md) for immutable-source and dialect limits.

### Measured synthetic amplification (2026-11-02)

The opt-in [measurement script](../../scripts/measure_mbox_amplification.py)
measures the actual `timeout_seconds=30` path (the Python equivalent of
`--mbox-timeout 30`). It generates six deterministic, single-message archives
and converts each once in flat and bundle modes. No resource budgets are set.
From a development checkout with locked development dependencies installed:

```bash
uv run --locked --no-sync python scripts/measure_mbox_amplification.py
```

This command emits raw JSON to stdout. The run below used macOS 27.0.1, arm64,
Python 3.14.5 (Clang 22.1.3), and an Apple M3 Max with 14 logical CPUs.
The complete matrix took 6.34 seconds on this host.

| Synthetic case | Mode | Input bytes | Output bytes | Temp checkpoint bytes | Child CPU s | Worker RSS MiB | Wall s |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| small-text | flat | 342 | 449 | 1,980 | 0.114 | 40.5 | 0.243 |
| small-text | bundles | 342 | 710 | 2,240 | 0.122 | 40.6 | 0.193 |
| base64-attachment | flat | 5,740,221 | 506 | 5,741,976 | 0.288 | 104.7 | 0.392 |
| base64-attachment | bundles | 5,740,221 | 9,934,993 | 15,676,462 | 0.291 | 104.1 | 0.444 |
| many-attachments | flat | 101,837 | 1,760 | 104,846 | 0.131 | 42.0 | 0.247 |
| many-attachments | bundles | 101,837 | 171,112 | 274,197 | 0.158 | 42.8 | 0.279 |
| nested-multipart | flat | 7,717 | 478 | 9,391 | 0.149 | 41.8 | 0.190 |
| nested-multipart | bundles | 7,717 | 8,108 | 17,020 | 0.152 | 41.8 | 0.248 |
| large-html | flat | 603,359 | 155,258 | 759,777 | 0.273 | 57.5 | 0.306 |
| large-html | bundles | 603,359 | 758,536 | 1,363,054 | 0.278 | 59.0 | 0.356 |
| quoted-printable | flat | 917,842 | 299,460 | 1,218,500 | 0.166 | 51.4 | 0.254 |
| quoted-printable | bundles | 917,842 | 1,217,215 | 2,136,254 | 0.165 | 50.3 | 0.255 |

The cases contain a small text body; one 4 MiB decoded base64 attachment;
64 attachments of 1 KiB each; 64 nested multipart containers; HTML with 32
nested divs, 512 table rows and repeated character references; and a
quoted-printable body with 4,096 lines of `=é` repeated 24 times per line.
Core has no explicit MIME nesting-depth limit: 64 is a bounded probe, not a
claimed parser ceiling. HTML uses ordinary character references, not recursive
XML entity definitions. Quoted-printable inflates the encoded wire size;
decoding it shrinks bytes, so this is not a decompression-bomb measurement.

**What this shows:** the benchmark observes the supervisor's real `waitpid`
reap through `os.wait4`, returning the same PID/status to `Popen.wait()`.
Each trial must observe exactly one reap or it fails. Child CPU is user plus
system CPU over the whole worker lifetime, including interpreter startup and
imports; the JSON also records the two CPU values separately. Worker RSS is
that child's kernel-reported peak, with macOS `ru_maxrss` bytes and Linux KiB
converted to bytes. It is neither importer RSS nor a simultaneous process-tree
peak. Wall time covers parent framing through publication and the disk
checkpoint, but excludes initial parent imports, corpus generation and the
trial interpreter's startup. CPU and wall time are different measurements.

Input includes the MBOX postmark. Output counts logical bytes in final Markdown,
attachments and bundle `source.eml` copies; no conversion report is requested.
Flat output writes no attachment files. JSON separates those byte totals and
records file hashes. The temp checkpoint sums the staged EML and private
worker files immediately after worker exit, before publication. It excludes
the original archive and final output. The 4 MiB attachment bundle therefore
wrote 1.73 times its input size as final output and had 2.73 times its input
size at this temporary checkpoint.

**What this does not show:** a true temporary-directory peak is not observable
without a production hook and is `null` in JSON. Earlier transient files may
be missed; private artifacts and final copies can coexist during publication.
These are logical file sizes, not allocated filesystem blocks, write volume,
cache writes outside the measured directories, or an aggregate disk quota.
This is one run on one otherwise uncontrolled host, not an adversarial-input
upper bound or a budget recommendation. Linux and Windows numbers were not
measured locally; the script supports Linux/macOS `wait4`, not Windows Job
Object accounting. No production monitoring or enforcement hook was added.

## Practitioner sources and design decisions

Original worker precedents reviewed September 18, 2026; Windows/macOS budget
contracts reviewed October 2, 2026. These are architectural precedents, not
claims of novel parser research or universal format conformance.

**Apache Tika's ForkParser** exposes a parse timeout that shuts down the server
on overrun and a files-per-server limit for parser memory leaks. This supports
separating parser lifetime from a long-running importer. This first slice uses
one file per fresh Python process for simple cleanup; it does not add Tika/Java
or claim the throughput of a recycled process pool.
[First-party ForkParser reference](https://tika.apache.org/3.0.0/api/org/apache/tika/fork/ForkParser.html).

**Python's process/queue contract** warns that terminating processes using pipes,
queues or locks can corrupt shared state or deadlock other processes, and that
`Connection.recv()` automatically unpickles. The decision here is a bounded JSON
receipt on disk after exit, with no shared queue or pickle deserialization.
[Multiprocessing reference](https://docs.python.org/3.12/library/multiprocessing.html).

**Python's subprocess contract** recommends `sys.executable` plus `-m` for the
current interpreter, documents process-creation timeout limits, and requires
care when killing/waiting or capturing output. The supervisor explicitly kills
and reaps in `finally`, discards noisy logs, uses no shell or `preexec_fn`, and
splits long waits into platform-safe intervals without changing the overall
budget. Merely using a `Popen` context manager would wait, not establish the
needed kill-on-timeout behavior.
[Subprocess reference](https://docs.python.org/3.12/library/subprocess.html).

**Microsoft's Job Object contracts** define job-time signaling, nesting,
kill-on-close, committed-memory accounting and the native structure fields.
The implementation queries back limits and uses the job signal rather than
assuming that an exit code or an ordinary completion-port message proves a CPU
limit event. After a kill it drains the job rather than assuming that
termination is synchronous. See [Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects),
[basic limits](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_basic_limit_information),
[extended limits](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_extended_limit_information),
[TerminateJobObject](https://learn.microsoft.com/en-us/windows/win32/api/jobapi2/nf-jobapi2-terminatejobobject)
and [basic accounting](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_basic_accounting_information).

**Apple's archived limit contract** is background for rejecting `RLIMIT_RSS`
as a hard ceiling, not a substitute for testing current macOS kernels.
[Archived setrlimit reference](https://developer.apple.com/library/archive/documentation/System/Conceptual/ManPages_iPhoneOS/man2/setrlimit.2.html).

## Validation and follow-through

The tests are included automatically by the existing Linux/macOS/Windows MBOX
matrix. They exercise real child processes for hangs, abrupt `os._exit`, noisy
output, invalid receipts and cancellation. Faults are injected by a **test-only
command builder**, not a production environment flag or an email instruction.
Abrupt exit is a controlled crash surrogate, not an observed native MIME bug.

Separate integration cases launch the actual installed module and compare all
produced bytes, metadata/provenance and diagnostics against direct conversion,
for flat/bundle output and dry/non-dry runs. Additional tests cover copy failure,
collision safety, receipt identity/types, non-finite/duplicate JSON fields, large
time budgets, archive continuation and unchanged default dispatch.

Resource-budget tests (`tests/core/test_mbox_budgets.py`) exercise the capability
matrix everywhere. Real workers test CPU exhaustion on Linux/macOS/Windows,
memory denial on Linux/Windows, and per-file output limits on Linux/macOS.
They verify withheld artifacts, later-record continuation, output parity,
pre-package limit application, nonce checks and swallowed decoder MemoryErrors.
POSIX inherited-limit cases keep their explicit platform restriction.

Windows-specific cases distinguish an ordinary native exit 1816 from a genuine
CPU-limit signal and request a 768 MiB allocation under a 512 MiB committed-memory
limit, rather than relying only on a 64 GiB request that could exhaust the host.
Another hangs a budgeted worker past its wall-clock timeout and requires the
next record to convert with every private workspace removed.
CLI/report integration covers both a flat MBOX and zipped Takeout input.
`tests/core/test_mbox_windows_job.py` adds platform-independent fake-API contracts
for ABI widths, units, verification and cleanup; these are not native Windows
enforcement evidence. PR check results and commit SHAs are the execution record.

No private email was used or uploaded, and a real authorized multi-GB Takeout
archive has not been tested; that remains
[#138](https://github.com/BigCactusLabs/dead-letter/issues/138). The
[synthetic worker benchmark](https://github.com/BigCactusLabs/dead-letter/blob/v0.4.12/docs/project/2026-09-24-mbox-worker-benchmark.md)
measures startup/copy overhead and defers reuse. An optional macOS memory
watchdog is deferred to #220. Durable resume is a separate opt-in mode; see
[resumable MBOX imports](mbox-resume.md).

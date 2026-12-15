---
title: dead-letter HTTP API Contract
doc_type: reference
status: canonical
last_updated: 2026-12-07
audience:
  - maintainers
  - contributors
scope:
  - src/dead_letter/backend
---

# HTTP API contract

Canonical contract for the local web UI's HTTP API: jobs, MBOX imports, uploads, watch, and their error and status mappings. Part of the [Runtime Contracts](v4-runtime-contracts.md).

## Backend API (`dead_letter.backend`)

### Status Enum

`queued | running | succeeded | completed_with_errors | failed | cancelled`

### Error Envelope

Non-2xx API responses use:

```json
{
  "errors": [
    {"path":"string|null","code":"string","message":"string","stage":"validation|backend|core"}
  ]
}
```

### Local API Session and CSRF

#### `GET /api/session`

Returns the per-process CSRF token required by mutating local UI requests.

Response (`200`):

```json
{
  "csrf_token": "string"
}
```

Rules:

- The token is generated once per `create_app()` process and changes after the local server restarts.
- All `/api/*` requests, including `GET /api/session`, require a trusted loopback `Host` (`localhost`, `127.0.0.1`, or `::1`).
- Untrusted `Host` failures use the standard error envelope with `code="host_validation_failed"`.
- `GET`, `HEAD`, and `OPTIONS` `/api/*` requests are not gated by CSRF.
- Every non-safe `/api/*` request (`POST`, `PUT`, `DELETE`, etc.) must include `X-Dead-Letter-CSRF: <csrf_token>`.
- Browser requests with `Sec-Fetch-Site: cross-site` are rejected with `403`.
- Requests with an `Origin` header that does not match the request origin are rejected with `403`.
- CSRF failures use the standard error envelope with `code="csrf_validation_failed"`.
- A response sent before the request body was read to the end (Host/CSRF rejections, body-limit `413`s, MBOX upload rejections) carries `Connection: close`, so the client stops sending and the server never drains the unread bytes.
- No CORS support is provided; the same-origin local UI is the only browser client. Script clients must call `/api/session` and include the CSRF header before using mutating endpoints.

#### `GET /api/about` (0.4.11)

Returns the running package version for the local UI's project footer.

Response (`200`):

```json
{
  "version": "string"
}
```

Rules:

- `version` is `dead_letter.__version__` of the process serving the API.
- The route is read-only, takes no parameters, and follows the same trusted loopback `Host` rule as every other `/api/*` route.

### Workflow Settings

#### `GET /api/settings`

Returns the saved Inbox/Cabinet workflow folders.

Response (`200`):

```json
{
  "configured": false,
  "inbox_path": null,
  "cabinet_path": null
}
```

Rules:

- First run returns `configured=false` with null folder paths.
- If the persisted settings file is malformed or unreadable, the backend treats settings as unconfigured and returns the same `configured=false` shape. It logs one warning per failed read.
- If a configured folder cannot be examined, loading the saved settings continues. A saved path that is relative, or that exists and is not a directory, makes the settings unconfigured.
- Once configured, `inbox_path` and `cabinet_path` are resolved absolute paths.
- `POST /api/jobs`, `POST /api/import`, `POST /api/import-batch`, and `POST /api/watch` return `409` until workflow folders have been saved.
- Settings are persisted to a platform-specific local config file:
  - macOS: `~/Library/Application Support/dead-letter/settings.json`
  - Windows: `~/AppData/Roaming/dead-letter/settings.json`
  - Linux/other Unix: `~/.config/dead-letter/settings.json`

#### `PUT /api/settings`

Persists workflow folders.

Request:

```json
{
  "inbox_path": "string",
  "cabinet_path": "string"
}
```

Response (`200`):

```json
{
  "configured": true,
  "inbox_path": "absolute Inbox path string",
  "cabinet_path": "absolute Cabinet path string"
}
```

Rules:

- Both paths must be absolute after home-directory expansion. Empty or relative paths return `400` and leave the saved settings unchanged.
- Inbox and Cabinet must resolve to separate directories.
- Cabinet cannot equal Inbox or be nested inside it.
- Inbox cannot be nested inside Cabinet.
- The separation checks recognize symlink aliases and filesystem aliases such as differently cased names on case-insensitive volumes. When a directory cannot be examined, the checks use the nearest ancestor they can inspect and compare the remaining components case-exactly. On a volume that reports no inode numbers, only the comparison of resolved paths applies. Saving settings checks separation again once the Inbox exists, so a rejected save can leave a newly created Inbox directory in place.
- Missing directories are created on save.
- Settings are persisted to the platform-specific dead-letter settings file.

### `POST /api/jobs`

Creates a conversion job.

Request:

```json
{
  "mode": "file|directory",
  "input_path": "string",
  "options": {
    "strip_signatures": "bool",
    "strip_disclaimers": "bool",
    "strip_quoted_headers": "bool",
    "strip_signature_images": "bool",
    "strip_tracking_pixels": "bool",
    "strip_hidden_text": "bool (default true)",
    "embed_inline_images": "bool",
    "include_all_headers": "bool",
    "include_raw_html": "bool",
    "no_calendar_summary": "bool",
    "allow_fallback_on_html_error": "bool",
    "allow_html_repair_on_panic": "bool",
    "delete_eml": "bool",
    "dry_run": "bool",
    "report": "bool",
    "thread_mode": "string  // 'latest' (default) or 'structured'",
    "thread_order": "string  // 'oldest-first' (default) or 'latest-first', only meaningful when thread_mode='structured'"
  }
}
```

Success response (`202`):

```json
{
  "id":"string",
  "status":"queued",
  "output_location": {
    "strategy": "cabinet",
    "cabinet_path": "absolute Cabinet path string",
    "bundle_path": "absolute bundle path string|null"
  }
}
```

Error responses:

- `400` for schema validation and semantic validation failures.
- `409` when workflow settings are not configured.
- `500` for unexpected backend failures.

Output placement is server-owned:

- All backend jobs write Cabinet bundles under the configured Cabinet root.
- Single-file create responses include an expected `bundle_path` derived from the source stem.
- Directory jobs report `bundle_path=null` because multiple bundles may be written.
- Terminal status responses update `bundle_path` to the actual resolved bundle directory for successful single-file jobs.
- Cabinet sources, including filesystem aliases, are rejected as job input. Directory jobs prune the Cabinet subtree before enumerating its files.
- Successful file jobs move the source `.eml` into the Cabinet bundle by default.
- `delete_eml=true` changes successful file handling to delete the source instead of retaining a `.eml` artifact in Cabinet.
- Failed file jobs leave the source at its original path.

<a id="post-apimboxjobs-0410"></a>

### `POST /api/mbox/jobs`

Starts an explicit local-path archive import. Configure Inbox/Cabinet first,
then use the same loopback Host, same-origin and CSRF protections as other
mutating API routes.

```json
{
  "input_path": "Downloads/Takeout/Mail/All mail.mbox",
  "options": {"thread_mode": "structured", "timeout_seconds": 30}
}
```

Admission and output rules:

- `input_path` is relative to the server's filesystem-browser root (the OS
  user's home directory by default). It selects one regular `.mbox` file or,
  from 0.4.11, a `.zip`, `.tgz` or `.tar.gz` archive (case-insensitive).
  Absolute paths, root escapes, symlinks escaping the root, Cabinet sources
  and directories are rejected.
  The file must already be present on the server; this endpoint is not an upload.
  To send an archive from the browser, use
  [`POST /api/mbox/uploads`](#post-apimboxuploads-0411).
- Archives larger than 16 GiB are rejected before staging; for compressed
  input this is the container file size. The admitted
  device/inode, size and modification/change timestamps are rechecked before
  work and at message boundaries, with the core reader's own handle checks.
  These are best-effort mutation checks, not a filesystem snapshot; use an
  immutable export. A detected source change fails the job even if cancellation
  was also requested.
- Queued and running MBOX jobs share one slot by default, reserved before
  output or temporary work begins. `JobManager(max_mbox_jobs=...)` can change
  that server-side limit. EML worker concurrency is a separate setting.
- Every job owns a new `<Cabinet>/mbox-<job-id>/` directory. Source bytes are
  always preserved; each completed message becomes a bundle with Markdown,
  retained attachments and `source.eml`. The create response uses the usual
  `id`/`status` fields and adds `output_location.job_path`; `bundle_path` is null.
  Completed bundles survive cancellation and later failures. From 0.4.11
  the job also writes the core resume journal and a job descriptor
  there, so a stopped job can continue in the same folder
  ([MBOX job resume](#mbox-job-resume-0411)).
- Options accept the conversion flags `strip_signatures`, `strip_disclaimers`,
  `strip_quoted_headers`, `strip_signature_images`, `strip_tracking_pixels`, `strip_hidden_text`,
  `embed_inline_images`, `include_all_headers`, `include_raw_html`,
  `no_calendar_summary`, `allow_fallback_on_html_error`,
  `allow_html_repair_on_panic`, `thread_mode` and `thread_order`, with their
  existing defaults. `timeout_seconds` is a finite JSON number in `(0, 300]`,
  default 30. From 0.4.11 the route also accepts optional `member`: the exact
  `.mbox` member name, as with CLI `--mbox-member`. Web member names are
  limited to 1024 characters and cannot contain NUL or control characters;
  violations return `422` on both the job and upload routes. One eligible member
  is selected automatically; several members without a selection fail before
  conversion with `mbox_archive_multiple_mbox`. Other archive errors retain
  their core `mbox_archive_*` codes. `member` on a flat `.mbox` returns `422`.
  Unknown request/option fields are rejected, including `delete_eml`,
  `dry_run`, `report`, `output`, `source_handling` and `resume`.
- Compressed jobs (0.4.11) use the core archive importer and default
  `ArchiveLimits`. They stage one member in a private, job-owned directory
  under `<Inbox>/mbox-uploads/`, separate from the selected source and Cabinet
  output. Admission creates this parent folder (and the Inbox if needed) when
  missing and checks that it is a real folder inside the Inbox before reserving
  a slot or creating Cabinet job output. An unsafe parent returns a clear
  `403 invalid_request` naming `mbox-uploads`. Private job staging is created
  only when the worker starts and removed before completion, failure or
  cancellation becomes terminal. Tasks cancelled before their first step create
  no private staging directory. Only job-owned temporary data is removed; the source archive is always kept.
- Jobs enforce a 1 GiB **free-space reserve**, not a total byte quota
  (0.4.11). Cabinet free space is checked before conversion and after each
  message result. Compressed jobs also check staging-volume free space before
  staging and at least every 64 MiB written. A low reading or inability to
  measure free space stops the job with fatal `mbox_disk_reserve`. Completed
  bundles and a partial report are kept, and staging is removed. Cancellation
  takes precedence only if it was requested before the reserve failure was
  detected. A later cancel, including during report publication, leaves the
  reserve failure as `failed`. Report errors always take precedence over
  cancellation, including after a reserve stop. Concurrent disk use and writes
  within a message/check interval can still exhaust storage; space is not reserved
  from other processes.
- The runner uses timed, sequential message workers, default `preserve`
  quoting, a 64 MiB stored-message cap and a 1 MiB physical-line cap. It does
  not pre-scan for a message count. Retained job state contains counters and
  at most 20 errors, with path/code/message lengths capped at 512/64/512
  characters. A terminal fatal reason remains in that sample even after many
  recoverable errors; `failures_omitted` counts errors outside the sample.

Success is `202`. Admission failures use `400` for invalid input/options,
`403` for path confinement failures, `409` for missing settings or occupied
archive slots (`mbox_busy`), and `413` for an oversized archive
(`mbox_too_large`). A flat-input `member`, an overlong member name or a member
containing control characters returns `422`; other schema failures remain `400`.
Validation and busy failures create no job output.

Poll the existing `GET /api/jobs/{id}` route. MBOX snapshots have `kind="mbox"`,
`diagnostics=null`, no retry actions, and an additive `mbox` object:

```json
{
  "source_path": "/home/user/Downloads/Takeout/Mail/All mail.mbox",
  "records_total": null,
  "records_processed": 12,
  "bytes_total": 1048576,
  "bytes_processed": 524288,
  "failures_omitted": 0,
  "phase": "converting"
}
```

Phases are `queued`, `converting`, `publishing` and `finished`. For compressed
input, `bytes_total` initially reports the container size, then switches to
the decompressed member size at the first message result. Member offsets and
hashes refer to decompressed bytes. Byte progress is
the last processed record's end offset, not a live read counter or a count of
successful messages. It can stay still while a message is framed/converted,
and reach the archive size before report publication finishes. Use `mbox` for
archive progress; legacy EML `progress.total` remains zero. `summary` counts
actual written/skipped results and errors, including archive-level failures.

Ordinary message failures, timeouts and generic worker crashes permit later
records and produce `completed_with_errors`. Archive-fatal results, source
changes, `mbox_publish_failed`, `mbox_storage_error`, `mbox_disk_reserve` and
report failures make the job `failed`. Error text does not include private exception tracebacks.
The [worker contract](mbox-workers.md#errors-and-reports) explains the reserved
storage-exhaustion outcome, including failure to write a receipt.

The runner spools report rows to disk and publishes
`<job_path>/.dead-letter-report.json`. A resumed run (0.4.11) publishes
the next free name, `.dead-letter-report-2.json` and so on, and never replaces
an earlier report. Its schema remains 1, with MBOX provenance,
`mbox_options` and terminal status. After the first compressed message result,
`archive` also includes the core container/member provenance and container size.
`archive.observed_summary` records the actual observed counts; `report.summary` counts committed report rows.
`archive.report_complete` means all observed outcomes were appended, not that
the whole source archive was imported. After an append failure, a completed
bundle may exist without a committed report row; the retained prefix report
has `report_complete=false`. A cancelled prefix can have `report_complete=true`.
If final report writing/rename fails, the job fails with `report_path=null`.
Report staging prevents an earlier success report from becoming canonical
while an accepted cancellation still requires a rewritten report.

`POST /api/jobs/{id}/cancel` returns `202` when accepted. The response
acknowledges the request; the job remains queued/running while the runner stops
the framer/worker, waits for direct-child termination and iterator cleanup, and
publishes the partial report before terminal `cancelled` is visible. A
fatal source/report error always takes precedence over cancellation. A cancel
requested before a disk-reserve failure was detected takes precedence over
that reserve stop; a later cancel does not change its failed status. Report
finalization eventually seals cancellation; a request after that point returns `409`, even if the
terminal snapshot has not yet been installed. Graceful server shutdown stops
new archive admission, signals active jobs and waits for this same cleanup.

The UI's **Import a local MBOX archive** action opens this path/timeout form
and displays byte progress, processed messages, cancellation state, retained
output and omitted errors. Its EML drag-and-drop/upload flow remains separate.
Archive jobs use the existing bounded, in-memory history and have no automatic
retry. From 0.4.11 a stopped job offers **Resume import**, and the idle
and done panels list stopped imports from the Cabinet, including ones from an
earlier server process ([MBOX job resume](#mbox-job-resume-0411)). The free-space reserve is not a total
output/temp-disk byte quota or worker-memory cap: allow space for staging,
bundles and the disk-backed report. Cancellation/timeouts cannot bound
blocked OS I/O, and a hard process kill cannot guarantee a final report or cleanup.

<a id="post-apimboxuploads-unreleased"></a>

### `POST /api/mbox/uploads` (0.4.11)

Sends one `.mbox`, `.zip`, `.tgz` or `.tar.gz` archive from the browser, stages
it under the Inbox and starts the same archive job as `POST /api/mbox/jobs`. Configure Inbox/Cabinet
first; the loopback Host, same-origin and CSRF rules apply. For an archive that
is already on the machine running dead-letter, the local-path route is faster
and needs no second copy.

The body is the raw archive bytes, not multipart form data:

```http
POST /api/mbox/uploads?options=%7B%22thread_mode%22%3A%22structured%22%7D
Content-Type: application/octet-stream
Content-Length: 1048576
X-Dead-Letter-Upload-Length: 1048576
X-Dead-Letter-Filename: All%20mail%20Including%20Spam%20and%20Trash.mbox
X-Dead-Letter-CSRF: <csrf_token>
```

- `Content-Length` is required and chunked bodies are refused.
  `X-Dead-Letter-Upload-Length` must repeat the same decimal byte count.
- `X-Dead-Letter-Filename` is the percent-encoded UTF-8 file name. The server
  keeps the part after the last `/` or `\`, requires a case-insensitive `.mbox`,
  `.zip`, `.tgz` or `.tar.gz` suffix, replaces `<>:"|?*` with `_`, drops leading
  dots and spaces, caps the stem at 200 UTF-8 bytes and uses `upload` for an empty stem. Invalid UTF-8
  and control characters are rejected.
- The optional `options` query parameter is one JSON object with the same
  fields, defaults and validation as `options` on `POST /api/mbox/jobs`.

Every check that does not need the body runs before the first body byte is
read, in this order. Each rejection uses the error envelope, reads no body and
closes the connection; a client that sent `Expect: 100-continue` never receives
`100 Continue`.

1. `409 invalid_request` (path `settings`): Inbox/Cabinet are not configured.
2. `411 mbox_upload_length_required`: no `Content-Length`, or a
   `Transfer-Encoding` header.
3. `400 mbox_upload_length_mismatch`: the declared length is missing, either
   length header is not a decimal byte count of at most 20 digits, or the
   declared length differs from `Content-Length`. Longer headers are refused
   before they are converted to a number. A `Content-Length` whose value is
   above 16 GiB + 1 MiB gets the body-limit backstop's plain `413` instead
   (see [HTTP Status Mapping](#http-status-mapping)).
4. `413 mbox_too_large`: the declared length is above 16 GiB.
5. `400 invalid_request`: the file name or `options` is invalid. A `member`
   option for a flat `.mbox`, a member longer than 1024 characters, or a member
   containing NUL/control characters returns `422 invalid_request`.
6. `415 mbox_upload_unsupported_media_type`: the content type is not
   `application/octet-stream`.
7. `409 mbox_busy`: the archive slot is occupied. The upload reserves the same
   single slot as `POST /api/mbox/jobs` before it reads the body, and the
   accepted job keeps it, so a path import cannot start while bytes arrive.
8. `403 invalid_request` (path `mbox-uploads`): `<Inbox>/mbox-uploads` is a
   symlink, is not a folder, or resolves outside the Inbox. The server creates
   the folder when it is missing and stages only under the checked path.
   For compressed input, this folder check runs before the slot check in step 7.
9. `507 mbox_upload_insufficient_storage`: the staging folder's free space,
   less the declared length, is below 1 GiB. The 1 GiB margin leaves room for
   the job's report spool and first bundles and for the host itself. Free space
   cannot be reserved, so this is a check, not a quota.

The body is written to `<Inbox>/mbox-uploads/.upload-<random>.part`, created
exclusively, in writes of about 1 MiB off the event loop. The server counts the
bytes it actually receives:

- more than the declared length: `413 mbox_upload_too_long`;
- fewer, because the body ended or the client disconnected:
  `400 mbox_upload_incomplete`;
- no data for 60 seconds: `408 mbox_upload_timeout`;
- free space rechecked every 256 MiB against the bytes still to come (and again
  before and during a fallback copy, which transiently needs roughly twice the
  archive size), and `ENOSPC`/`EDQUOT` while creating the staging folder or
  `.part` file, writing, flushing or publishing: `507 mbox_upload_insufficient_storage`
  (a verified partial copy created in `mbox-uploads/` is removed on space
  exhaustion so the disk is not left full; `message` names a retained artifact
  only if cleanup could not remove it, and never names another writer's
  replacement file as a partial);
- staging filesystem reporting inode `0` (cannot verify archive identity):
  rejected before streaming the body with `500 backend_error`;
- uncertain fallback-copy publication failure or mid-copy destination swap:
  `500 backend_error` (naming any retained partial path in `message`);
- any other staging failure: `500 backend_error`.

After the last byte the file is flushed to disk and published as `<stem><suffix>`,
or `<stem>-2<suffix>`, `<stem>-3<suffix>`, and so on when the name is taken
(capped at 10,000 attempts).
Compressed suffixes are preserved, including `.tar.gz` as a double suffix;
flat uploads retain the normalized `.mbox` suffix. Publication gives the name
to the complete `.part` file with a hard link (`os.link`) or, where hard links
are unavailable or refused (`EPERM`, `ENOTSUP`, `EOPNOTSUPP`, `ENOSYS`,
`EMLINK`, `EXDEV`, `EACCES` on POSIX, or any non-exists, non-space error on Windows), with
an atomic no-replace rename (`renameat2` `RENAME_NOREPLACE` on Linux,
`renamex_np` `RENAME_EXCL` on macOS, `rename` on Windows), so the final name
never holds a placeholder or partial archive and existing files are preserved.
Note that Samba SMB servers implement no-replace rename as an existence check
followed by a replacing rename, so two concurrent clients writing to the same
SMB share can still race. Where the filesystem supports neither hard links nor
no-replace rename (such as FAT or exFAT on macOS), the server claims the name
exclusively (`xb`), checks free space for the duplicate copy, copies and
`fsync`s the archive in a worker thread, verifies the destination inode still
matches before returning, and removes the `.part` file afterward; other
processes can see a partial file while the copy runs, and a crash during the
copy can leave a partial archive. If a fallback copy fails or is cancelled, the
server checks the claimed inode and renames an unchanged partial file aside to
a short hidden `.upload-partial-*.partial` name (re-checking the claimed inode
before removing that quarantined partial on `507`/space exhaustion, including
when overlapped by cancellation, and reporting any retained path on other
failures; if quarantine fails, the partial can remain at the original name). The `.part`
file is removed when created and not consumed by rename, and if job admission
fails or is cancelled after publication, the server checks the published device
and nonzero inode before removing the staged archive. As with `delete_eml` and
bundle `move`/`delete`, those identity checks and pathname operations are
separate calls, so a narrow check-then-act window remains against concurrent
local writers. Every failure releases the archive slot.

Success is `202` with the same body as `POST /api/mbox/jobs`. The job snapshot
has `origin="upload"`, and `mbox.source_path` is the staged archive. That
archive is the job's immutable source: it stays in `<Inbox>/mbox-uploads/`
after the job succeeds, fails or is cancelled, and is not deleted for you. The
Inbox watcher ignores it because it only picks up `.eml` files. Output follows
the local-path rules: a new `<Cabinet>/mbox-<job-id>/` of copy-only bundles,
each with its own `source.eml`. Compressed input uses separate, private
per-job member staging under the same upload area, with the cleanup and
1 GiB staging/Cabinet reserve rules described above.

Limits: an interrupted upload cannot be resumed and starts again from byte
zero. Once the upload has started its job, that job can be resumed like a
local-path job (0.4.11); resume reuses the kept copy in `mbox-uploads/` and
is refused if that copy was changed or removed. The upload's 507 check covers the
source copy only; the job then enforces its own staging and output reserve
with `mbox_disk_reserve`. Allow space for the decompressed member and bundles.
The reserve is not a total output/temp-disk byte quota. Browsers
can report an early rejection as a network error, because the server closes the
connection while the browser is still sending.

The app-wide request-body limit (see [HTTP Status Mapping](#http-status-mapping))
is raised to 16 GiB + 1 MiB on this route, so the endpoint's own checks answer
every request near the cap. A declared length above that limit gets the
middleware's plain `413` instead of `mbox_too_large`.

The archive form's **Upload archive** choice sends the chosen file to this
route with upload progress and a cancel button, then shows the job's progress
like a local-path import. Cancel is disabled once every byte is sent, because
the server may already be creating the job.

### MBOX job resume (0.4.11)

Web archive jobs (#272) run through the [core resume journal](mbox-resume.md)
from their first run. Before conversion the runner probes the Cabinet for
no-replace bundle publication; where it is unavailable, the job runs without
resume, as before, and can never be resumed.

Each job folder holds a private `.dead-letter-web-job.json` descriptor, written
atomically (temporary file, flush, rename) when a run starts and again when it
ends. A run holds the folder's `.dead-letter-web-job.lock` (an OS file lock,
released when the process exits or dies) from before it writes `running` until
after its final write, so only one server process at a time owns a job's
descriptor. A run that cannot take that lock, or finds the descriptor changed
since its resume request read it, fails with `mbox_resume_busy` and writes
nothing. It records the job id, origin (`manual` or `upload`), the request's
`input_path`, the resolved source, the source's device, inode, size and
modification time at admission, the validated options, the last state and stop
code, whether the job can be resumed, the count of processed records and the
number of runs. The server reads it only from a real file (not a link) of at most
64 KiB whose job id matches its folder, checked with `lstat` and a same-file
check so links are refused even where the platform has no `O_NOFOLLOW`. Do not edit it; a descriptor that fails
these checks makes the job unknown to resume.

| Outcome of the last run | Can be resumed |
| --- | --- |
| Cancelled, with no other fatal error | Yes (`reason: "cancelled"`) |
| Failed with only `mbox_disk_reserve` or `mbox_storage_error` | Yes (`reason: "disk_space"`) |
| Descriptor still `running` and no process holds the job lock | Yes (`reason: "interrupted"`; server stop or crash) |
| Succeeded or completed with errors | No |
| Source changed, report error, `mbox_resume_conflict`, `mbox_resume_mismatch`, `mbox_resume_io_error`, archive format errors | No |
| `mbox_resume_busy` (another server held the job, or another writer such as a CLI resume held the journal) | The earlier stop stays recorded; no report is written |

If the final descriptor write fails, the folder still says `running`. This
server process then neither lists nor resumes that job, even after it leaves
the retained job history. After a restart it is listed as interrupted; resuming it is safe, because completed bundles are reused and a
journal conflict stops the run again.

`GET /api/mbox/resumable` returns up to 20 resumable jobs in the current
Cabinet, newest first, whose source still has its recorded identity. It returns
an empty list before settings are configured.

```json
{
  "jobs": [{
    "id": "32 hex characters",
    "origin": "manual|upload",
    "source_name": "Takeout.zip",
    "member": "Takeout/Mail/All mail.mbox|null",
    "reason": "cancelled|disk_space|interrupted",
    "records_processed": 120,
    "updated_at": "ISO-8601 string",
    "job_path": "absolute MBOX job directory"
  }]
}
```

`records_processed` is null for an interrupted job, because the killed run never
wrote its final count.

`POST /api/mbox/jobs/{id}/resume` takes no body and applies the loopback Host,
same-origin and CSRF rules of other mutating routes. It re-admits the source
with the checks a new job gets: local-path jobs through the browser-root path
rules, upload jobs through the kept copy in `<Inbox>/mbox-uploads/`. The
resolved path and the device, nonzero inode, size and modification time must equal the
recorded ones (sources and descriptors on filesystems reporting inode `0` are refused). The resumed job reserves the same archive slot, enforces the
same 1 GiB reserve and, for compressed input, stages the recorded member again
in new private staging. It keeps the original job id and `job_path`, replaces
any retained in-memory snapshot of that id, and returns `202` with the usual
create response. Completed bundles are verified and reused, never written twice
or replaced; the record in progress when the job stopped is converted again.

| Status | Code | Meaning |
| --- | --- | --- |
| `404` | `invalid_request` | Not a job id, no such job folder, or no valid descriptor |
| `409` | `mbox_resume_unavailable` | The job is still running (here or in another server process), its last run cannot be resumed, its stop was not recorded, or another resume changed its descriptor after this request read it |
| `409` | `mbox_source_changed` | The source is missing, no longer admissible, or changed since the job started |
| `409` | `mbox_busy` | Another archive job holds the slot |
| `409` | `invalid_request` | Settings are not configured |

Admission errors from the upload area keep their own status and code.

While a job runs, the `mbox` object adds `resumed` (true for a resumed run) and
`records_reused` (completed records verified and reused). `GET /api/jobs/{id}`
adds top-level `resumable`, true for a terminal archive job that can be resumed.
`summary.written` counts reused bundles too, as in the core resume report, and
the report's `mbox_options` add `resume: true` and `recovery_counts`.

A resumed run fails with `mbox_resume_mismatch` when the converter changed
between runs, for example after a dead-letter upgrade, because the journal binds
the dependency versions and source fingerprint; start a new import then. A
server killed during compressed staging leaves that run's private
`mbox-job-*` staging directory under `<Inbox>/mbox-uploads/`; remove it only
when no import is running.

### `GET /api/jobs/{id}`

Returns job snapshot.

Response (`200`):

```json
{
  "id": "string",
  "status": "queued|running|succeeded|completed_with_errors|failed|cancelled",
  "kind": "eml|mbox",
  "origin": "manual|import|watch|upload",
  "cancel_requested": true,
  "resumable": false,
  "output_location": {
    "strategy": "cabinet",
    "cabinet_path": "absolute Cabinet path string",
    "bundle_path": "absolute bundle path string|null",
    "job_path": "absolute MBOX job directory string|null"
  },
  "progress": {"total": 0, "completed": 0, "failed": 0, "current": null},
  "mbox": null,
  "summary": {"written": 0, "skipped": 0, "errors": 0},
  "errors": [{"path": "string|null", "code": "string", "message": "string", "stage": "validation|backend|core"}],
  "recovery_actions": [
    {
      "kind": "retry_with_html_repair|retry_with_html_fallback",
      "label": "string",
      "message": "string"
    }
  ],
  "diagnostics": {
    "state": "normal|degraded|review_recommended",
    "selected_body": "html|plain",
    "segmentation_path": "html|plain_fallback",
    "client_hint": "gmail|outlook|front|proton|yahoo|generic|null",
    "confidence": "high|medium|low",
    "fallback_used": "plain_text_reply_parser|html_failure_plain_text_fallback|html_markdown_panic_repaired|null",
    "warnings": [{"code": "string", "message": "string", "severity": "warning"}],
    "stripped_images": [{"category": "signature_image|tracking_pixel", "reason": "string", "reference": "string"}],
    "stripped_hidden_text": {"count": 0, "reasons": ["string"]},
    "attachments": {"referenced": 0, "retained": 0}
  },
  "report_path": "string|null",
  "created_at": "ISO-8601 string",
  "started_at": "ISO-8601 string|null",
  "finished_at": "ISO-8601 string|null"
}
```

Directory-job variant:

```json
{
  "id": "string",
  "status": "queued|running|succeeded|completed_with_errors|failed|cancelled",
  "diagnostics": null
}
```

The example's null `mbox` is the EML variant; archive snapshots use the object
defined above. The following diagnostics/report rules describe EML jobs:

- `diagnostics` is populated for `mode="file"` jobs only.
- Directory jobs return `"diagnostics": null`.
- `diagnostics.attachments` is an object when the message has attachments eligible for retention, and `null` otherwise. `referenced` counts attachments before any filtering pass — `filter_images` exclusions and the unreferenced-inline-asset pass alike; `retained` counts those written to the output. A `retained < referenced` gap signals dropped attachments and is machine-detectable; see [quality-diagnostics.md](quality-diagnostics.md) for the associated warning codes.
- When `report=true` and report generation succeeds, `report_path` points to a per-job JSON artifact under Cabinet named `.dead-letter-report-<job_id>.json`.
- Report generation still occurs for successful zero-file jobs; those reports contain `total=0` and an empty `results` array.
- `recovery_actions` is empty by default.
- Eligible strict HTML panic failures expose `retry_with_html_repair` first when the backend detects the targeted repair path.
- If a repaired retry later fails and plain text exists, the replacement failed job can expose `retry_with_html_fallback`.
- `state="normal"` means conversion completed without low-confidence or warning flags.
- `state="degraded"` means conversion succeeded with recoverable quality warnings.
- `state="review_recommended"` means conversion succeeded, but the operator should inspect the Markdown before relying on it.
- `diagnostics` is an operator-safe summary, not the raw internal conversion trace.
- `diagnostics.stripped_images[].reason` is a detector label such as `gmail_signature_wrapper`, `front_signature_wrapper`, `dimension_heuristic`, or `hidden_image`.
- `diagnostics.stripped_hidden_text` is populated only when `strip_hidden_text` is enabled and at least one hidden-text block or Unicode tag character run was removed (returned as `null` by the job-status API when absent, matching `attachments`, and omitted from raw MCP diagnostics dicts and per-job reports). `reasons` is a sorted, de-duplicated list of labels such as `css_display_none`, `html_hidden_attr`, `css_mso_hide`, `css_opacity_zero`, `css_visibility_hidden`, `css_font_size_zero`, `css_zero_size_clip`, `css_clip_hidden`, `css_offscreen_indent`, `css_color_transparent`, `css_matching_bg_color`, `unicode_tag_smuggling`. It never contains the stripped text and does not affect `state`.

`404` means unknown job id or a previously terminal job that has been evicted from retention.

Cabinet bundle layout for successful conversions:

- `message.md`
- `<original filename>.eml` when the source was retained
- `attachments/` when retained extracted files were written

Failure behavior:

- Failed imported files remain in Inbox.
- Failed manual file jobs leave the source at its original path.

### `POST /api/jobs/{id}/cancel`

Requests cancellation.

Success response (`202` when accepted):

```json
{"id":"string","status":"queued|running|cancelled","accepted":true}
```

Other responses:

- `409` when the job is terminal or report finalization has sealed cancellation
  (standard top-level `errors` envelope). For a running EML job, the backend
  seals cancellation when it selects the terminal status, before it builds or
  writes the report. An earlier accepted cancellation is recorded in both the
  job snapshot and its report.
- `404` for unknown or evicted job id.

### `POST /api/jobs/{id}/retry`

Requests a new file job derived from the original job request plus an explicit recovery action.

Request body:

```json
{"action":"retry_with_html_repair"}
```

Success response (`202`):

```json
{
  "id": "string",
  "status": "queued",
  "output_location": {
    "strategy": "cabinet",
    "cabinet_path": "absolute Cabinet path string",
    "bundle_path": "absolute bundle path string|null"
  }
}
```

Notes:

- Reuses the original `mode="file"` input path and options.
- `retry_with_html_repair` forces `allow_html_repair_on_panic=true` for the new job only.
- `retry_with_html_fallback` forces `allow_fallback_on_html_error=true` for the new job only.
- Does not mutate the original job snapshot or saved UI options.
- Returns `409` when the retry action is not currently available for the referenced job.
- MBOX jobs do not expose retry actions; starting an archive again creates a new
  job and output directory. A stopped archive job can instead be resumed in its
  folder ([MBOX job resume](#mbox-job-resume-0411), from 0.4.11).

### `GET /api/jobs/history`

Returns terminal jobs and aggregate counters.

Query: `limit` (int, default 50, max 200)

Response (`200`):

```json
{
  "jobs": [ "...JobStatusResponse objects, newest first..." ],
  "totals": {
    "jobs_completed": 0,
    "total_written": 0,
    "total_skipped": 0,
    "total_errors": 0
  }
}
```

Rules:

- Returns only terminal jobs (`succeeded`, `completed_with_errors`, `failed`, `cancelled`).
- `jobs` is sorted by `finished_at` descending, truncated to `limit`.
- `totals` aggregates across all retained terminal jobs regardless of `limit`.
- Cancelled jobs contribute partial counts to totals.
- Each item in `jobs` uses the same shape as `GET /api/jobs/{id}` responses.

### `GET /api/fs/list`

Lists a directory under the configured filesystem root.

Query:

- `path`: root-relative directory path, default `""` for root
- `filter`: optional file suffix filter such as `.eml`

Response (`200`):

```json
{
  "path": "string",
  "entries": [
    {
      "name": "string",
      "path": "string",
      "input_path": "absolute path string",
      "type": "file|directory",
      "size": 0,
      "modified": "ISO-8601 string"
    }
  ]
}
```

Rules:

- `path` and entry `path` values are root-relative.
- `path` preserves the logical browser path the user clicked, including in-root symlink paths.
- `input_path` is an absolute resolved local path safe to submit to `POST /api/jobs`.
- Hidden entries whose names start with `.` are excluded.
- Directories are always included even when `filter` is present.
- Entries are sorted with directories first, then files, alphabetically within each group.
- The Brume frontend does not depend on this endpoint; it remains part of the backend contract for API/tooling clients.

Error responses:

- `403` for traversal/escape attempts
- `404` for missing paths
- `400` for non-directory targets

All non-2xx responses use the standard top-level error envelope.

### `POST /api/import`

Copies one uploaded `.eml` into the configured Inbox and immediately starts a file job.

Request:

- multipart form upload
- field name: `file`
- optional field name: `options` containing a JSON-serialized `JobOptions` object

Success response (`202`):

```json
{
  "imported_path":"absolute Inbox path string",
  "id":"string",
  "status":"queued",
  "output_location": {
    "strategy": "cabinet",
    "cabinet_path": "absolute Cabinet path string",
    "bundle_path": "absolute bundle path string"
  }
}
```

Rules:

- Workflow folders must already be configured, otherwise the endpoint returns `409`.
- Only `.eml` filenames are accepted. Filenames containing ASCII control characters (including NUL and DEL) are rejected before staging with `400 invalid_request` and `path="file"`.
- Invalid `options` payloads return `400` with the standard error envelope and `path="options"`.
- Uploaded files larger than 100 MB are rejected with `413`.
- The upload is streamed into a hidden `.upload-<id>.part` file in Inbox, which neither Watch nor directory scans pick up, then published under a collision-safe filename (`name.eml`, `name-2.eml`, ...) without replacing an existing file, capped at 10,000 attempts. Exceeding the cap returns `500` with `backend_error`. The `.eml` name is given to the complete upload with a hard link or, where hard links are unavailable or refused (`EPERM`, `ENOTSUP`, `EOPNOTSUPP`, `ENOSYS`, `EMLINK`, `EXDEV`, `EACCES` on POSIX, or any non-exists, non-space error on Windows), with an atomic rename that fails if the name exists (`renameat2` `RENAME_NOREPLACE` on Linux, `renamex_np` `RENAME_EXCL` on macOS, `rename` on Windows), so it never holds a partial file. Note that Samba SMB servers implement no-replace rename as an existence check followed by a replacing rename, so two concurrent clients writing to the same SMB share can still race.
- Where the filesystem supports neither operation (FAT and exFAT on macOS), the server claims the name exclusively and copies the upload in a worker thread. Watch suppresses the name for the entire copy and final close. Other processes can see a partial file. When the filesystem provides a nonzero inode, the server checks after a successful copy that the destination still has the claimed inode before publishing (failing with `500` rather than submitting another writer's replacement file); on filesystems reporting inode `0`, EML fallback copy skips mid-copy swap verification and still proceeds (unlike MBOX uploads, which reject zero-inode staging filesystems before streaming). If writing, closing, or request cancellation interrupts the fallback copy, the server waits for the worker to finish, checks the claimed inode, and renames an unchanged partial file aside to a short hidden `.upload-partial-*.partial` name (which Watch and directory scans ignore). If quarantine itself fails or the inode is unavailable, the file can remain visible at the original `.eml` name and Watch can discover it after a restart or dedupe-window expiry. On write or close failure, the server returns the outcome (and any retained path) in a `500 backend_error` and creates no import job. A process crash during the copy can still leave a partial `.eml` file.
- A cancelled or failed upload removes its `.part` file when created and not consumed by rename. A server crash during an upload can leave a stale `.upload-*.part` file in Inbox; nothing removes it automatically.
- Import immediately creates a file-mode job using the imported Inbox path and the provided options.
- If an active watcher already covers the imported path and supports suppression, that path is suppressed in the same step that publishes it, before the import job is created, so Watch does not also submit it. If no job is created, the suppression is withdrawn.
- Cancellation during the fallback copy waits for the writer to finish, renames an unchanged partial file aside to `.upload-partial-*.partial` before releasing Watch suppression, and propagates cancellation (even if the worker also raises an `OSError`) rather than returning `500`. If the request fails or is cancelled after the file is published but before the job is created, the server checks the published device and nonzero inode before removing the file and withdraws Watch suppression afterward. As with `delete_eml` and bundle `move`/`delete`, identity checks before rollback `unlink` and quarantine `rename` are best-effort against concurrent local writers and a narrow check-then-act window remains.
- With the default backend source-handling mode, the imported Inbox copy is moved into the resulting Cabinet bundle after successful conversion.
- If the import job fails, the copied Inbox file remains in Inbox.
- If job creation raises a backend error after successful publication, the unchanged copied Inbox file is removed (subject to the best-effort identity check above; a file without a nonzero inode or detected as replaced is left in place) and no watch suppression remains.

All non-2xx responses use the standard top-level error envelope.

### `POST /api/import-batch`

Copies multiple uploaded `.eml` files into a reserved Inbox batch directory and immediately starts one directory job.

Request:

- multipart form upload
- repeated field name: `files`
- optional field name: `options` containing a JSON-serialized `JobOptions` object

Success response (`202`):

```json
{
  "imported_paths": [
    "absolute Inbox batch file path string"
  ],
  "id":"string",
  "status":"queued",
  "output_location": {
    "strategy": "cabinet",
    "cabinet_path": "absolute Cabinet path string",
    "bundle_path": null
  }
}
```

Rules:

- Workflow folders must already be configured, otherwise the endpoint returns `409`.
- At least one uploaded file is required.
- Batch uploads accept at most 100 files. Larger batches are rejected with `413` before any batch directory is staged.
- Filenames containing ASCII control characters (including NUL and DEL) are rejected before staging with `400 invalid_request` and `path="files"`.
- Every uploaded filename must end with `.eml`; any non-`.eml` filename is rejected with `422`.
- Uploaded files larger than 100 MB are rejected with `413`.
- The aggregate staged batch payload is capped at 100 MB. If the total exceeds the cap after staging a file, the reserved `_batch-*` directory is removed and the endpoint returns `413`.
- Uploaded files are streamed through hidden part files into `Inbox/_batch-<uuid>/` and published under collision-safe filenames (`name.eml`, `name-2.eml`, ...) the same way as single imports, capped at 10,000 attempts. Exceeding the cap returns `500` with `backend_error`.
- Import immediately creates one directory-mode job using the reserved batch directory and the provided options. Directory-mode discovery skips confirmed macOS AppleDouble metadata sidecars (`._*.eml` starting with the AppleDouble magic) while keeping literal `._`-prefixed mail and unreadable or zero-inode `._*.eml` files eligible for conversion/per-file error reporting (entries that vanish, become non-regular, or change/escape while probing are dropped without reopening).
- Active watch sessions ignore `_batch-*` directories, so batch imports do not create duplicate watch-origin jobs.
- If batch import setup fails or is cancelled before the job is created, the server removes the `_batch-*` directory reserved by that request and its contents. If the generated directory name already exists, the server returns `500 backend_error` and leaves that directory untouched. A fallback-copy failure reports whether staging was removed and omits a deleted `.partial` path.
- After the batch job reaches a terminal state, the reserved `_batch-*` directory is removed only when it is empty. If retained source `.eml` files remain, the directory is preserved.

All non-2xx responses use the standard top-level error envelope.

### Watch API

#### `POST /api/watch`

Starts watching one directory target.

Request:

```json
{
  "path": "string",
  "options": { "...JobOptions": true }
}
```

Response (`200`):

```json
{
  "active": true,
  "path": "absolute path string",
  "files_detected": 0,
  "jobs_created": 0,
  "failed_events": 0,
  "latest_job_id": "string|null",
  "latest_job_status": "queued|running|succeeded|completed_with_errors|failed|cancelled|null",
  "last_error": {
    "path": "string|null",
    "code": "watch_processing_error",
    "message": "string",
    "stage": "backend"
  }
}
```

Rules:

- Workflow folders must already be configured, otherwise the endpoint returns `409`.
- `path=""` watches the configured Inbox by default.
- Non-empty `path` may be either an absolute path or a browser-root-relative path.
- Only one watch session is active at a time.
- Watch rejects Cabinet and any target inside it, including aliases. A target may contain Cabinet. Watch excludes that subtree from both the startup scan and live processing.
- Live event watching is registered before the start request returns; `.eml` files already present are then snapshotted and auto-submitted once alongside live events, so a file created during startup is not missed.
- New `.eml` files are auto-submitted as file-mode jobs using the provided options.
- Watch ignores paths inside `_batch-*` directories below the watch root. A matching name at or above the watch root is allowed.
- Watch skips macOS AppleDouble metadata files such as `._hello.eml` (including in-root `._`-named symlinks to AppleDouble targets) after checking the file header; if a `._` candidate disappears during stability polling or before its header is read, Watch ignores it without recording a failure. Email with a literal `._` prefix is still eligible.
- Symlinked `.eml` files whose resolved targets escape the active watch directory are ignored.
- Watch polls file identity, size and nanosecond modification time every 200 ms by default. Once a file's modification time is at least two seconds in the past according to the host clock, two consecutive matching samples suffice. Otherwise Watch waits for 11 consecutive matching samples spanning two seconds, including for future-dated files. A change or a missing file resets the count. On a volume whose clock lags the host by more than the quiet period, or whose timestamps are coarser than the quiet period, the file's apparent age can qualify it for the two-sample check before two seconds have actually elapsed since the last write. During the five-second dedupe window, repeat events for the observed file at a path are suppressed. A new file at that path remains eligible, including after an upload through `POST /api/import`. All paths in a live event batch use the time Watch
  received the batch, even if resolving the paths or queuing them takes longer
  than the window. Watch applies the same rule when it receives the startup scan.
- Watch processing failures are counted in `failed_events` and the latest failure is exposed as `last_error`.
- `files_detected`, `jobs_created`, and `latest_job_id` / `latest_job_status` include both the startup backlog sweep and later live watch events.
- `latest_job_id` / `latest_job_status` identify the most recently created watch job so clients can inspect its full snapshot through `GET /api/jobs/{id}`.

Error responses:

- `403` for traversal/escape attempts
- `404` for missing paths
- `400` for non-directory targets, targets inside Cabinet, or a path containing a NUL byte
- `409` when workflow settings are missing or a watch session is already active

All non-2xx responses use the standard top-level error envelope.

#### `GET /api/watch`

Returns current aggregate watch status:

```json
{
  "active": false,
  "path": "absolute path string|null",
  "files_detected": 0,
  "jobs_created": 0,
  "failed_events": 0,
  "latest_job_id": "string|null",
  "latest_job_status": "queued|running|succeeded|completed_with_errors|failed|cancelled|null",
  "last_error": null
}
```

#### `DELETE /api/watch`

Stops the active watch session and returns the same aggregate watch-status shape.

### `POST /api/open-folder`

Opens the configured Cabinet folder in the host operating system's file manager.

Request: empty body.

Response (`200`):

```json
{
  "path": "absolute Cabinet path string"
}
```

Rules:

- Workflow folders must already be configured, otherwise the endpoint returns `409`.
- The Cabinet directory is created if it does not already exist.
- This endpoint has a local OS side effect: macOS launches `open`, Windows launches `explorer`, and Linux/other Unix launches `xdg-open`.
- If Cabinet creation or file-manager launch fails, the endpoint returns `500` with `backend_error`.

All non-2xx responses use the standard top-level error envelope.

## Error Taxonomy

Common error codes:

- `validation_error`: request schema validation failure.
- `invalid_request`: semantic input validation failure.
- `host_validation_failed`: `/api/*` request used an untrusted non-loopback `Host`.
- `csrf_validation_failed`: mutating `/api/*` request failed CSRF, cross-site, or cross-origin validation.
- `backend_error`: unhandled API layer failure.
- `backend_exception`: worker-side exception around core conversion call.
- `conversion_error`: mapped core conversion failure (`ConvertResult.success=False`).
- `job_failure`: orchestration-level failure in runner. When an `ExceptionGroup` is raised from `TaskGroup`, each sub-exception produces its own `ErrorItem`.
- `watch_processing_error`: per-file or watcher-loop failure while watch mode is active.

## Cancellation Semantics

- MBOX jobs use the worker/partial-report lifecycle described under
  `POST /api/mbox/jobs`; the following queue rules describe EML jobs.
- Cancellation is cooperative and flag-based (`cancel_requested`).
- New queue items are not started after workers observe `cancel_requested=True`.
- In multi-worker mode, one or more files already in progress may still complete before terminal `cancelled`.

## Retention Semantics

- Job registry is in-memory.
- Terminal jobs are retained with a bounded cap (`max_retained_terminal_jobs`, default `2000`).
- Oldest terminal jobs are pruned first.
- Active jobs are not pruned.

## HTTP Status Mapping

- `200`: settings get/put, filesystem list, watch get/start/stop, job snapshot, open Cabinet folder
- `202`: job create accepted, import accepted, cancel accepted
- `400`: request rejected (schema or semantic validation), or an MBOX upload whose declared lengths disagree or whose body ended early
- `403`: untrusted API `Host`, CSRF validation failure, hostile browser-origin signal, filesystem/watch path escaping the configured browser root, or an `<Inbox>/mbox-uploads` entry that is a symlink, not a folder, or outside the Inbox
- `404`: unknown or evicted job id, or missing browse/watch target
- `408`: an MBOX upload sent no data for 60 seconds (`mbox_upload_timeout`)
- `409`: workflow settings missing, or invalid lifecycle/watch conflict, including an occupied archive slot (`mbox_busy`)
- `411`: an MBOX upload without `Content-Length` or with a chunked body
- `413`: import payload exceeds the 100 MB per-file limit, the 100-file batch limit, or the 100 MB aggregate batch limit; an MBOX archive or upload exceeds 16 GiB (`mbox_too_large`) or sends more than it declared (`mbox_upload_too_long`); or any API request body exceeds the app-wide 110 MiB backstop (16 GiB + 1 MiB on `POST /api/mbox/uploads`). The backstop answers before the route reads the rest of the body, with Starlette's plain `Content Too Large` (`{"detail": "Content Too Large"}` for a body without `Content-Length`) rather than the error envelope
- `415`: an MBOX upload that is not `application/octet-stream`
- `422`: batch import contains non-`.eml` files (`POST /api/import-batch` rejects any upload whose filename does not end in `.eml`; clients are expected to filter or confirm-and-skip before upload)
- `500`: unexpected backend failure
- `507`: not enough free space to stage an MBOX upload and keep 1 GiB free, or the disk or quota filled while staging it (`mbox_upload_insufficient_storage`)

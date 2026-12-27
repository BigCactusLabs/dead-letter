---
title: dead-letter v4 Frontend State Model
doc_type: reference
status: canonical
last_updated: 2026-12-26
audience:
  - maintainers
  - frontend contributors
scope:
  - src/dead_letter/frontend
  - src/dead_letter/backend
---

# dead-letter v4 Frontend State Model

This document describes runtime UI state management for the Brume Command Center interface. State is split between the `deadLetterApp` component in `src/dead_letter/frontend/static/app.js`, which holds only UI-local state, and five Alpine stores in `src/dead_letter/frontend/static/stores/` — `job`, `settings`, `watch`, `history`, and `about` — accessed via `$store.job`, `$store.settings`, `$store.watch`, `$store.history`, and `$store.about`. Store fields use unprefixed names (e.g. `$store.job.status`, not `jobStatus`; `$store.watch.active`, not `watchActive`). The one exception is `settingsOpen`: it looks store-prefixed but is a component-local field on `deadLetterApp`, not a settings-store field.

## Workspace State (Computed)

`workspaceState` is computed and never stored directly:

- `settings` when `settingsOpen` (component-local) is `true`
- `converting` when `$store.job.isSubmitting` is `true`, or `$store.job.id` exists and `$store.job.status` is non-terminal
- `done` when `$store.job.id` exists and `$store.job.status` is terminal
- `idle` otherwise

Priority order is fixed:

`settings > converting > done > idle`

## Primary State Shape

- settings store (`$store.settings`):
  - `configured`
  - `loading`
  - `saving`
  - `form`: `{inbox_path, cabinet_path}`
  - `_savedForm`: the last saved `{inbox_path, cabinet_path}`; `hasDirtyPaths()` compares `form` with it
  - `errors`
  - `needsSetup`
  - `showSetupModal`
  - `setupInboxPath`
  - `setupCabinetPath`
  - `setupErrors`
- input state (component-local on `deadLetterApp`):
  - `settingsOpen` — controls the settings takeover; component-local despite its prefix, NOT a settings-store field
  - `mode`: `file | directory | mbox`
  - `inputPath`
  - archive import inputs: `mboxSource` (`path | upload`), `mboxFile` (the selected upload), `mboxMember`, `mboxTimeout` (default `30`), `mboxUploadNotice`
  - `options`: conversion options (booleans plus the `thread_mode` and `thread_order` strings), persisted to `dead-letter:options` in localStorage. Organized in the UI into six domain sections (Content, Thread history, Images, Safety, Output, Behavior) with two meta toggle cards ("Strip junk", "Verbose output") that bulk-control related options:
    - Content (Strip junk): `strip_signatures`, `strip_disclaimers`, `strip_quoted_headers`
    - Images (Strip junk): `strip_signature_images`, `strip_tracking_pixels`
    - Images (Verbose output): `embed_inline_images`
    - Safety: `strip_hidden_text` (default `true`; not part of the Strip junk toggle)
    - Output (Verbose output): `include_all_headers`, `include_raw_html`
    - Output: `no_calendar_summary`
    - Behavior: `allow_fallback_on_html_error`, `delete_eml`, `dry_run`, `report`
    - Thread (non-boolean enum options, not part of the Strip junk / Verbose output meta toggles): `thread_mode` (`"latest"` default, or `"structured"`) and `thread_order` (`"oldest-first"` default, or `"latest-first"`; only meaningful when `thread_mode === "structured"`, and the row is hidden in the UI otherwise)
  - `_savedOptions`: snapshot of `options` captured when settings panel opens; restored together with saved folder paths via `cancelSettings()` on Cancel, `×`, or Escape
- workspace interaction state (component-local on `deadLetterApp`):
  - `dragActive`
  - `dragDepth`
  - `dragItemCount`
  - `batchConfirm`: `{show, emlFiles, skipped, totalBytes}`
  - `dropFeedback`
  - `setupBannerDismissed`
  - `errorsExpanded`
  - `liveAnnouncement`
- watch store (`$store.watch`):
  - `pathOverride`
  - `active`
  - `path`
  - `stats`: `{files_detected, jobs_created, failed_events}`
  - `lastError`
  - `latestJobId`
  - `latestJobStatus`
  - `pollHandle`
  - `pollPaused`: polling is wanted but its timer is stopped while the page is hidden
  - `sessionId`
  - `pollInFlight`
  - `pollErrorCount`
  - `actionInFlight`
  - `activePollController`
  - `activeActionController`
- job store (`$store.job`):
  - `id`
  - `origin`: `manual | import | watch | mbox | upload | ""`
  - `kind`: `eml | mbox`
  - `mbox`: the archive job's snapshot block, or `null`
  - `status`
  - `outputLocation`: `{strategy:"cabinet", cabinet_path, bundle_path|null, job_path?} | null` (archive jobs carry `job_path`)
  - `recoveryActions`: `[{kind, label, message}]`
  - `diagnostics`: `{state, selected_body, segmentation_path, client_hint, confidence, fallback_used, warnings, stripped_images, stripped_hidden_text} | null` (`stripped_hidden_text` is `{count, reasons} | null`) — `normalizeDiagnostics()` drops the backend response's `attachments`, so it is NOT part of frontend diagnostics state
  - `diagnosticsOpen`
  - `reportPath`: `string | null`
  - `cancelRequested`
  - `resumable`, `resumableImports`, `resumeError`, `resumeErrorId`, `resumedRun`: see [Resume Stopped Archive Import](#resume-stopped-archive-import)
  - `upload`: `{name, loaded, total, sent} | null` for an archive upload in flight, with `activeUpload`, `activeUploadProgressTimer`, and `uploadCancelled`; **Cancel upload** is disabled once `sent` is true, because the server may already be creating the job
  - `progress`: `{total, completed, failed, current}`
  - `summary`: `{written, skipped, errors}`
  - `errors`
  - `timestamps`: `{created_at, started_at, finished_at}`
- operation messaging (`$store.job`, except `formErrors`):
  - `isSubmitting` (`$store.job`)
  - `formErrors` (component-local on `deadLetterApp`)
  - `opErrors` (`$store.job`)
  - `opInfo` (`$store.job`)
- polling control (`$store.job`):
  - `pollHandle`
  - `pollPaused`: polling is wanted but its timer is stopped while the page is hidden
  - `pollingStopped`: polling stopped after repeated transient failures and can be manually resumed via **Resume Polling**
  - `pollSessionId`
  - `pollInFlight`
  - `pollErrorCount`
  - `activePollController`
- history store (`$store.history`):
  - `jobs`: array of terminal job snapshots (newest first)
  - `totals`: `{jobs_completed, total_written, total_skipped, total_errors}`
  - `loading`
  - `open`
- about store (`$store.about`):
  - `version`: running package version from `GET /api/about`; empty until it loads, when the request fails, or when the value is not 1–64 letters, digits, `.`, `+`, `!` or `-`; an empty value hides the footer version label
- watch handoff state (`$store.job`):
  - `pendingWatchJobId`
  - `pendingWatchJobStatus`
- cancellation control (`$store.job`):
  - `cancelInFlight`
  - `activeCancelController`

## Computed Getters

- `conversionGrade`: computed via `computeGrade($store.job.diagnostics, $store.job.status)` returning `"pass"` | `"review"` | `"fail"` | `null`
  - `"fail"` when `$store.job.status === "failed"`
  - `null` when diagnostics unavailable (directory jobs, cancelled jobs)
  - `"pass"` when `state === "normal"`
  - `"review"` when `state === "degraded"` or `state === "review_recommended"`
- `gradeLabel`: display text (`"Pass"`, `"Review"`, `"Fail"`, `""`)
- `gradeClass`: CSS class (`"grade-pass"`, `"grade-review"`, `"grade-fail"`, `""`)
- `strippedImagesSummary`: e.g. `"2 signature images, 1 tracking pixel stripped"` or `""`
- `stripJunkState`: `"all"` | `"some"` | `"none"` — derived from the 5 strip options (`strip_signatures`, `strip_disclaimers`, `strip_quoted_headers`, `strip_signature_images`, `strip_tracking_pixels`)
- `verboseOutputState`: `"all"` | `"some"` | `"none"` — derived from the 3 verbose options (`include_all_headers`, `include_raw_html`, `embed_inline_images`)
- Auto-expand: diagnostics disclosure opens automatically when `conversionGrade === "review"`

## Meta Toggle Methods

- `toggleStripJunk()`: if `stripJunkState === "all"`, unchecks all 5 strip options; otherwise checks all 5
- `toggleVerboseOutput()`: if `verboseOutputState === "all"`, unchecks all 3 verbose options; otherwise checks all 3

## Request Lifecycle

All mutating `/api/*` requests are sent through `static/lib/api.js`. The helper lazily calls `GET /api/session` on the first mutation, caches the returned per-process token, and injects `X-Dead-Letter-CSRF` into `POST`, `PUT`, and `DELETE` requests. Multipart uploads keep browser-managed `Content-Type` handling; the helper adds only the CSRF header. If a mutation returns `403 csrf_validation_failed` (e.g., the backend restarted and rotated its token), the helper clears the cached token, refetches `/api/session`, and retries the request once with the refreshed token before surfacing the failure.

### First-Run Setup

- `init()` calls, in order, `_loadOptions()`, `applyDryRunSafety()`, `$store.settings.load()`, `$store.watch.poll()`, `$store.history.load()`, `$store.job.loadResumable()`, and `$store.about.load()`. It then registers the `visibilitychange` listener and reloads resumable imports whenever `$store.settings.configured` becomes true.
- `GET /api/settings` with `configured=false` triggers the first-run setup flow.
- A full-page setup modal appears on first launch when unconfigured. The modal pre-fills `~/letters/Inbox` and `~/letters/Cabinet` as suggested defaults. The modal traps keyboard focus via `@keydown.tab` cycling and applies `inert` to `<main>` while visible.
- "Create & Get Started" calls `PUT /api/settings`, creates missing directories, dismisses the modal, and enables workflows.
- "Skip for now" or the close button dismisses the modal and persists `dead-letter:setup-dismissed` to localStorage. The modal does not reappear on subsequent launches unless `GET /api/settings` returns a `load_error` indicating that a saved settings file could not be used.
- When `GET /api/settings` includes `load_error`, the setup modal opens with the fixed `load_error.message` shown in place of the first-run blurb, and the unconfigured banner notes that saved workspace settings could not be used. Saving valid folders through either the setup modal or the regular Settings panel clears `loadError` and `needsSetup`.
- When the user skips setup, the UI enters a degraded state:
  - Watch card is disabled with a tooltip ("Configure inbox & cabinet to enable watch mode").
  - Import and manual job actions are gated by `ensureSettingsConfigured()`.
  - An unconfigured banner appears between the header and status strip: "Workspace not configured — Set up now". The banner's "Set up now" link re-opens the setup modal.
  - The banner is dismissable per session (`setupBannerDismissed` resets on page reload).
- Saving folders while default Inbox watch is active shows a restart-watch notice only when the saved Inbox path differs from the currently watched path.

### Start Manual Job

1. Guard duplicate submissions (`$store.job.isSubmitting`).
2. Require configured settings.
3. Validate manual form (`inputPath` required, mode must be valid).
4. Reset run state and close settings takeover (`settingsOpen=false`).
5. `POST /api/jobs`.
6. Validate required create response fields.
7. Start poll loop.

### Import Mail (File Input or Drop)

- Accepts one or more selected or dropped files.
- Uses `POST /api/import` for single `.eml` uploads and `POST /api/import-batch` for multi-file `.eml` uploads.
- Requires configured settings before upload starts.
- Sends the current `options` object as a JSON `options` multipart field.
- Partitions `.eml` files from non-`.eml` files before submitting anything.
- If zero `.eml` files remain after filtering, the frontend surfaces an actionable error and rejects the drop.
- If skipped non-`.eml` files are present, or the total `.eml` payload exceeds 100 MB, the frontend shows a confirmation overlay before submitting. The overlay inerts the idle drop zone behind it.
- Backend enforces a hard 100 MB per-file limit, a 100-file browser batch limit, and a 100 MB aggregate browser batch limit; oversized uploads are rejected with `413`.
- Confirmed single-file imports:
  - sets `inputPath` from `imported_path`
  - sets `mode="file"`
  - applies started job payload with `$store.job.origin="import"` and begins polling
- Confirmed batch imports:
  - leave manual `inputPath` untouched
  - apply started job payload with `$store.job.origin="import"` and begins polling
- Workspace drop handling is ignored while in `converting` or `settings` states.
- Escape dismissal priority: setup modal > batch confirmation overlay > settings takeover.

### Watch Inbox

- The status-strip Watch card is a button wired to `handleWatchToggle()` and reflects `$store.watch.active` / `$store.watch.actionInFlight`.
- `$store.watch.pathOverride=""` means "watch saved Inbox path".
- Non-empty override is sent as provided to `POST /api/watch`; backend resolves absolute or root-relative path.
- Cabinet paths are rejected by backend.
- Settings remain the place for editing watch path override and conversion options; the status-strip card only starts or stops watch.
- `GET /api/watch` updates active state, resolved path, counters, last error, and latest watch-created job metadata.
- When a latest watch job appears and no foreground job is running, the frontend adopts it into the main workspace polling flow (resetting prior job state, including stale resumable archive state, via `$store.job.resetState()`). A watch job that is already terminal is fetched once (`refreshFinished()`) without starting a poll timer.
- When a foreground job is still running, the latest watch job is queued and adopted after the foreground job reaches a terminal state.
- Session guards prevent stale start/stop/poll responses from overwriting current watch state.
- Failed stop requests preserve the current watch state, surface an operation error, and resume polling until the backend confirms the watcher has stopped.
- `destroy()` aborts active poll/watch/cancel controllers, aborts any in-flight archive upload and clears its progress timer (`$store.job.clearActiveUpload()`), clears timers, and removes the `visibilitychange` listener to avoid stale async writes after teardown.
- Watch status polls every 2000ms while the page is visible and pauses with the job poll when it is hidden (see Poll Job).

### Poll Job

- Poll interval: 800ms.
- While `document.hidden` is true, the job and watch poll timers are stopped (`pollPaused=true`); a `visibilitychange` back to visible polls immediately and restarts the timer, so a job that finished in the background shows its final state on return. A poll started on a hidden page fetches once and then waits.
- `GET /api/jobs/{id}`.
- Required keys: `status`, `cancel_requested`, `output_location`, `progress`, `summary`, `errors`.
- Optional keys: `diagnostics`, `recovery_actions`.
- Session/job-id guards reject stale responses.
- Overlapping poll calls are prevented with `$store.job.pollInFlight`.
- Polling stops on terminal status; reaching terminal triggers `$store.history.load()` to refresh aggregate counters and the job list.
- A poll keeps the existing object for `progress`, `summary`, `errors`, `timestamps`, `diagnostics`, `recoveryActions`, `mbox` and `outputLocation` when the new value is structurally equal (`keepIfSame()`), so watchers and bindings do not rerun on unchanged polls.
- File-job failures can populate `recoveryActions`; the current UI consumes `retry_with_html_repair` first and may later consume `retry_with_html_fallback` on a subsequent eligible failure.

Terminal statuses:

- `succeeded`
- `completed_with_errors`
- `failed`
- `cancelled`

### Poll Failure and Retry

- Network and 5xx failures use bounded retry (3 attempts). A one-off fetch with no poll timer (`refreshFinished()`) reports the failure without a retry.
- Non-retryable errors (missing keys, 404, 409) stop polling immediately.
- When polling stops after repeated transient failures, `$store.job.pollingStopped` becomes `true` and the converting and done panels render a **Resume Polling** button wired to `resumePolling()`. Manual `resumePolling()` re-enables polling for non-terminal jobs.

### Cancel Job

1. Guard overlapping requests (`$store.job.cancelInFlight`).
2. `POST /api/jobs/{id}/cancel`.
3. Ignore stale responses for changed job ids.
4. If accepted and non-terminal, set `$store.job.cancelRequested=true` with cooperative cancellation notice.
5. Continue polling until terminal.

### Retry Failed Job

1. Guard duplicate requests with `$store.job.isSubmitting`.
2. Only allow retry when the current terminal snapshot exposes a matching `$store.job.recoveryActions` entry.
3. `POST /api/jobs/{id}/retry` with `{action}`.
4. Preserve the current `$store.job.origin` when the replacement job starts so watched failures stay labeled as watch-origin.
5. Replacement job polling uses the normal create-job flow and clears the prior snapshot state.

<a id="resume-stopped-archive-import-0411"></a>

### Resume Stopped Archive Import

1. `$store.job.loadResumable()` reads `GET /api/mbox/resumable` on app init, when settings become configured, and when an archive job reaches terminal. It fills `$store.job.resumableImports`; a failed refresh keeps the previous list.
2. Polling sets `$store.job.resumable` from the snapshot's `resumable` flag for archive jobs. The done panel shows **Resume import** only while it is true; the idle and done panels list `resumableImports`, leaving out the job the done panel already offers.
3. `$store.job.resumeMbox(jobId)` refuses while any job is active or a request is in flight, then sends `POST /api/mbox/jobs/{id}/resume`.
4. On `202` it resets the snapshot, starts polling the same job id with origin `upload` or `mbox`, and sets `resumedRun` so the converting panel explains reuse before the first poll reports `mbox.resumed`.
5. On failure it sets `resumeError` and `resumeErrorId` (shown beside the matching control, without the job id). A `404` or `409` clears the current job's `resumable` flag and reloads the list.

## UI Messaging Rules by Workspace State

- Persistent readout below workspace:
  - always show current `inboxPathLabel` and `cabinetPathLabel`
  - read-only display; editing remains inside settings takeover
- `idle`:
  - show drop prompt ("Drop .eml files to convert")
  - allow click-to-browse file input
  - show a batch confirmation overlay when mixed files or large uploads need confirmation
- `converting`:
  - show progress bar, current file label, and running result counts
  - keep cancel action visible
- `done`:
  - show aggregate result counts from history (written/skipped/errors across all retained jobs), falling back to current job counts when history is empty
  - show status-colored Last Job filename and stable Cabinet output path
  - allow inline expansion for backend file errors and operation messages
  - show grade badge (Pass/Review/Fail) inline in header for file jobs with diagnostics
  - show grade message for non-Pass grades
  - show stripped images summary (clickable to expand diagnostics) when images were stripped
  - show report path row when `reportPath` is set, using the actual per-job backend report path returned by the API
  - show diagnostics panel toggle when diagnostics are available (auto-expanded for Review grade)
  - show history disclosure bar (collapsed by default) with scrollable job list and per-row drill-down when history has entries
  - provide drop hint for immediate next run
  - reuse the same batch confirmation overlay before starting the next job from a mixed or large drop
- `settings`:
  - settings takeover replaces other workspace content
  - two-column layout for paths/watch and options/manual job controls
  - Cancel button, `×` button, and Escape key call `cancelSettings()`, reverting both conversion options and folder paths to the saved snapshot
  - Escape closes takeover
- Setup modal overlay (outside `<main>`):
  - full-page overlay with onboarding blurb, editable path fields, and error display
  - shown once per install; dismissal persisted to localStorage
- Unconfigured banner (between header and status strip):
  - shown when `needsSetup && !setupBannerDismissed`
  - "Set up now" link re-opens setup modal; dismiss button hides banner for session
- Status strip:
  - Watch card is interactive and remains visible outside Settings; disabled with tooltip when unconfigured
  - active Watch state uses an accent edge plus animated perimeter trace

`liveAnnouncement` is updated on workspace transitions and in-progress polling updates to support aria-live feedback; it is written only when its text changes.

## Safety Rules

- `dry_run=true` forces `delete_eml=false`.
- Missing required poll fields stops polling and surfaces operation error.
- Drop imports reject when no `.eml` files are present.
- Batch confirmation is required before submitting mixed drops or `.eml` payloads larger than 100 MB.
- Oversized import files are rejected by backend with `413`.

## localStorage Persistence

| Key | Purpose |
|---|---|
| `dead-letter:setup-dismissed` | Suppresses setup modal on subsequent launches |
| `dead-letter:options` | Persists conversion options across page reloads |

Options are saved to localStorage when used (job submit, archive upload, import, batch import, watch start, settings save) and restored during `init()` before `applyDryRunSafety()`. A stored value is restored only for a current option key: a boolean for a boolean option, or a valid value for `thread_mode` and `thread_order`. Unknown keys and invalid values are ignored.

## Contract Dependencies

Frontend expects:

- `GET /api/settings` response with `configured`, `inbox_path`, and `cabinet_path`.
- `PUT /api/settings` response with configured settings shape.
- `POST /api/jobs` success response with `id`, `status`, and `output_location`.
- `GET /api/jobs/{id}` response with `status`, `origin`, `cancel_requested`, `output_location`, `progress`, `summary`, `errors`, optional `diagnostics`, and optional `report_path`.
  - when present, `report_path` is a job-specific backend artifact path rather than a shared latest-report alias
- `GET /api/jobs/history` response with `jobs` array and `totals` aggregate.
- `GET /api/about` response with a `version` string. Failure is silent; the project footer links still render.
- Error envelopes with top-level `errors`.
- `POST /api/import` success response with `imported_path`, `id`, `status`, and `output_location`.
- `POST /api/import-batch` success response with `imported_paths`, `id`, `status`, and `output_location`.
- `GET /api/watch` aggregate response with `active`, absolute `path`, `files_detected`, `jobs_created`, `failed_events`, `last_error`, `latest_job_id`, and `latest_job_status`. Those counters and latest-job fields may reflect startup backlog processing as well as live watch events.

The frontend does not call `GET /api/fs/list`.

import { CSRF_HEADER_NAME, apiFetch, clearCachedCsrfToken, getCsrfToken, isCsrfFailurePayload } from "../lib/api.js";
import {
  firstErrorMessage,
  isTerminalStatus,
  keepIfSame,
  mboxResumeErrorMessage,
  mboxUploadErrorMessage,
  mboxUploadUrl,
  normalizeDiagnostics,
  normalizeErrors,
  normalizeRecoveryActions,
  pageHidden,
} from "../lib/helpers.js";

const REQUIRED_JOB_KEYS = ["status", "cancel_requested", "output_location", "progress", "summary", "errors"];
const MAX_TRANSIENT_POLL_ERRORS = 3;
const POLL_INTERVAL_MS = 800;
const UPLOAD_PROGRESS_INTERVAL_MS = 100;
const RETRY_START_MESSAGES = Object.freeze({
  retry_with_html_repair: "Retry started with HTML repair enabled.",
  retry_with_html_fallback: "Retry started with plain-text fallback enabled.",
});

export function registerJobStore(Alpine) {
  Alpine.store("job", {
    id: "",
    origin: "",
    kind: "eml",
    mbox: null,
    status: "",
    outputLocation: null,
    diagnostics: null,
    recoveryActions: [],
    diagnosticsOpen: false,
    reportPath: null,
    cancelRequested: false,
    // The current archive job stopped in a way the server can continue in its original folder.
    resumable: false,
    // Stopped archive imports in the Cabinet, including ones from an earlier server process.
    resumableImports: [],
    resumeError: "",
    resumeErrorId: "",
    // Set when this page resumed the job, before the first poll reports mbox.resumed.
    resumedRun: false,
    progress: { total: 0, completed: 0, failed: 0, current: null },
    summary: { written: 0, skipped: 0, errors: 0 },
    errors: [],
    timestamps: { created_at: null, started_at: null, finished_at: null },
    pollHandle: null,
    // Polling is wanted but its timer is stopped while the page is hidden.
    pollPaused: false,
    // Polling stopped after repeated transient failures and can be manually resumed.
    pollingStopped: false,
    pollSessionId: 0,
    pollInFlight: false,
    activePollController: null,
    cancelInFlight: false,
    activeCancelController: null,
    pollErrorCount: 0,
    isSubmitting: false,
    opErrors: [],
    opInfo: [],
    pendingWatchJobId: "",
    pendingWatchJobStatus: "",
    // An archive upload in flight: { name, loaded, total, sent }. No job exists until the server accepts it.
    upload: null,
    activeUpload: null,
    activeUploadProgressTimer: null,
    // Set by cancelUpload() for the whole upload, including the CSRF token fetches before any request exists.
    uploadCancelled: false,

    applyOutputLocation(outputLocation) {
      if (
        outputLocation &&
        outputLocation.strategy === "cabinet" &&
        typeof outputLocation.cabinet_path === "string"
      ) {
        const next = {
          strategy: "cabinet",
          cabinet_path: outputLocation.cabinet_path,
          bundle_path: typeof outputLocation.bundle_path === "string" ? outputLocation.bundle_path : null,
        };
        if (typeof outputLocation.job_path === "string") {
          next.job_path = outputLocation.job_path;
        }
        this.outputLocation = keepIfSame(this.outputLocation, next);
        return;
      }
      this.outputLocation = null;
    },

    clearOpMessages() {
      this.opErrors = [];
      this.opInfo = [];
    },

    setOpError(message) {
      this.opErrors = [message];
    },

    setOpInfo(message) {
      this.opInfo = [message];
    },

    resetState() {
      if (this.activeCancelController) {
        this.activeCancelController.abort();
        this.activeCancelController = null;
      }
      this.cancelInFlight = false;
      this.clearOpMessages();
      this.id = "";
      this.origin = "";
      this.kind = "eml";
      this.mbox = null;
      this.status = "";
      this.outputLocation = null;
      this.diagnostics = null;
      this.recoveryActions = [];
      this.diagnosticsOpen = false;
      this.reportPath = null;
      this.cancelRequested = false;
      this.resumable = false;
      this.resumeError = "";
      this.resumeErrorId = "";
      this.resumedRun = false;
      this.progress = { total: 0, completed: 0, failed: 0, current: null };
      this.summary = { written: 0, skipped: 0, errors: 0 };
      this.errors = [];
      this.timestamps = { created_at: null, started_at: null, finished_at: null };
      this.pendingWatchJobId = "";
      this.pendingWatchJobStatus = "";
      this.pollingStopped = false;
    },

    applyStarted(payload, invalidResponseMessage, origin = "manual") {
      if (!payload || typeof payload.id !== "string" || typeof payload.status !== "string") {
        this.setOpError(invalidResponseMessage);
        return false;
      }

      this.id = payload.id;
      this.origin = origin;
      this.kind = payload.kind === "mbox" || origin === "mbox" || origin === "upload" ? "mbox" : "eml";
      this.mbox = payload.mbox || null;
      this.status = payload.status;
      this.applyOutputLocation(payload.output_location);
      this.diagnostics = normalizeDiagnostics(payload.diagnostics);
      this.recoveryActions = normalizeRecoveryActions(payload.recovery_actions);
      this.diagnosticsOpen = false;
      this.startPolling();
      return true;
    },

    noteTransientPollFailure(message) {
      if (!this.pollHandle && !this.pollPaused) {
        // A one-off fetch has no timer to retry it.
        this.setOpError(message);
        this.stopPolling();
        return;
      }
      this.pollErrorCount += 1;
      if (this.pollErrorCount < MAX_TRANSIENT_POLL_ERRORS) {
        this.setOpError(`${message} Retrying (${this.pollErrorCount}/${MAX_TRANSIENT_POLL_ERRORS - 1}).`);
        return;
      }
      this.pollingStopped = true;
      this.setOpError("Polling stopped after repeated failures. Use Resume Polling to retry.");
      this.stopPolling();
    },

    async start(payload, kind = "eml") {
      if (this.keepActiveArchive()) return { ok: false };
      if (this.isSubmitting) {
        return { ok: false };
      }

      this.clearOpMessages();
      this.stopPolling();
      this.resetState();
      this.isSubmitting = true;
      this.kind = kind;

      try {
        const response = await apiFetch(kind === "mbox" ? "/api/mbox/jobs" : "/api/jobs", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });

        if (!response.ok) {
          return await this.handleStartFailure(response);
        }

        const body = await response.json();
        if (this.applyStarted(body, "Backend returned an invalid create-job response.", kind === "mbox" ? "mbox" : "manual")) {
          return { ok: true };
        }
        return { ok: false };
      } catch (_err) {
        this.setOpError("Network error while creating job. Retry with the same form values.");
        return { ok: false };
      } finally {
        this.isSubmitting = false;
      }
    },

    async startMbox(payload) {
      if (this.id && !isTerminalStatus(this.status)) {
        this.setOpError("Wait for the current job to finish, or cancel it, before starting an archive import.");
        return { ok: false };
      }
      return this.start(payload, "mbox");
    },

    async uploadMbox(file, options) {
      if (this.keepActiveArchive() || this.isSubmitting || !file) return { ok: false };
      if (this.id && !isTerminalStatus(this.status)) {
        this.setOpError("Wait for the current job to finish, or cancel it, before starting an archive import.");
        return { ok: false };
      }

      this.clearOpMessages();
      this.stopPolling();
      this.resetState();
      this.isSubmitting = true;
      this.kind = "mbox";
      this.upload = { name: file.name, loaded: 0, total: file.size, sent: false };
      this.uploadCancelled = false;

      try {
        const token = await getCsrfToken();
        if (this.uploadCancelled) return { ok: false, cancelled: true };
        let result = await this.sendUpload(file, options, token);
        if (result.status === 403 && isCsrfFailurePayload(result.payload)) {
          // Token likely rotated (e.g., backend restarted). Refresh once and retry.
          clearCachedCsrfToken();
          const refreshed = await getCsrfToken();
          if (this.uploadCancelled) return { ok: false, cancelled: true };
          if (refreshed !== token) {
            this.upload = { ...this.upload, loaded: 0, sent: false };
            result = await this.sendUpload(file, options, refreshed);
          }
        }
        if (result.aborted) return { ok: false, cancelled: true };
        if (result.status === 202) {
          return { ok: this.applyStarted(result.payload, "Backend returned an invalid upload response.", "upload") };
        }
        return { ok: false, formErrors: [mboxUploadErrorMessage(result.status, result.payload, { sent: result.sent })] };
      } catch (_err) {
        return { ok: false, formErrors: ["Could not reach the local server to start the upload."] };
      } finally {
        this.upload = null;
        this.activeUpload = null;
        this.uploadCancelled = false;
        this.isSubmitting = false;
      }
    },

    sendUpload(file, options, token) {
      return new Promise((resolve) => {
        const xhr = new XMLHttpRequest();
        this.activeUpload = xhr;
        xhr.open("POST", mboxUploadUrl(options));
        xhr.setRequestHeader("Content-Type", "application/octet-stream");
        xhr.setRequestHeader(CSRF_HEADER_NAME, token);
        xhr.setRequestHeader("X-Dead-Letter-Filename", encodeURIComponent(file.name));
        xhr.setRequestHeader("X-Dead-Letter-Upload-Length", String(file.size));
        // Browsers fire progress many times a second; apply at most one update per interval and the latest value last.
        let pendingProgress = null;
        let progressTimer = null;
        let lastProgressAt = -Infinity;
        const flushProgress = () => {
          if (progressTimer !== null) {
            clearTimeout(progressTimer);
            progressTimer = null;
          }
          if (this.activeUploadProgressTimer !== null) {
            this.activeUploadProgressTimer = null;
          }
          if (!pendingProgress) return;
          const { loaded, total } = pendingProgress;
          pendingProgress = null;
          lastProgressAt = Date.now();
          if (this.upload) this.upload = { ...this.upload, loaded, total };
        };
        xhr.upload.onprogress = (event) => {
          if (!this.upload) return;
          pendingProgress = { loaded: event.loaded, total: event.lengthComputable ? event.total : file.size };
          const wait = UPLOAD_PROGRESS_INTERVAL_MS - (Date.now() - lastProgressAt);
          if (wait <= 0) {
            flushProgress();
          } else if (progressTimer === null) {
            progressTimer = setTimeout(flushProgress, wait);
            this.activeUploadProgressTimer = progressTimer;
          }
        };
        xhr.upload.onload = () => {
          flushProgress();
          // Every byte is sent; from here the server may already be starting the job.
          if (this.upload) this.upload = { ...this.upload, loaded: this.upload.total, sent: true };
        };
        xhr.onload = () => {
          flushProgress();
          let payload = null;
          try {
            payload = JSON.parse(xhr.responseText);
          } catch {
            payload = null;
          }
          resolve({ status: xhr.status, payload });
        };
        // After the last byte, a lost connection says nothing about whether the server started the job.
        xhr.onerror = () => {
          flushProgress();
          resolve({ status: 0, payload: null, sent: Boolean(this.upload?.sent) });
        };
        xhr.onabort = () => {
          flushProgress();
          resolve({ status: 0, payload: null, aborted: true });
        };
        xhr.send(file);
      });
    },

    clearActiveUpload() {
      if (this.activeUploadProgressTimer !== null) {
        clearTimeout(this.activeUploadProgressTimer);
        this.activeUploadProgressTimer = null;
      }
      if (this.activeUpload) {
        this.uploadCancelled = true;
        this.activeUpload.abort();
        this.activeUpload = null;
      }
    },

    cancelUpload() {
      if (!this.upload || this.upload.sent) return;
      this.uploadCancelled = true;
      if (this.activeUploadProgressTimer !== null) {
        clearTimeout(this.activeUploadProgressTimer);
        this.activeUploadProgressTimer = null;
      }
      this.activeUpload?.abort();
    },

    keepActiveArchive() {
      if (this.kind !== "mbox" || !this.id || isTerminalStatus(this.status)) return false;
      this.setOpError("Wait for the archive import to finish, or cancel it, before starting another job.");
      return true;
    },

    async handleStartFailure(response) {
      const payload = await response.json().catch(() => ({}));

      if (response.status === 400 || response.status === 422) {
        const errors = normalizeErrors(payload);
        return {
          ok: false,
          formErrors: errors.length
            ? errors.map((item) => `${item.path || "request"}: ${item.message}`)
            : [firstErrorMessage(payload, "Invalid request payload.")],
        };
      }

      if (response.status === 413) {
        const message = firstErrorMessage(payload, "Archive exceeds the maximum allowed size.");
        this.setOpError(message);
        return { ok: false, formErrors: [message] };
      }

      if (response.status === 404 || response.status === 409) {
        this.setOpError(firstErrorMessage(payload, "Operation rejected by backend."));
        return { ok: false };
      }

      this.setOpError(firstErrorMessage(payload, "Backend runtime error while creating job."));
      return { ok: false };
    },

    startPolling() {
      this.stopPolling();
      this.pollErrorCount = 0;
      this.pollingStopped = false;
      this.poll(this.pollSessionId);
      this.schedulePolling();
    },

    // Start the poll timer, or leave polling paused until the page is visible again.
    schedulePolling() {
      if (pageHidden()) {
        this.pollPaused = true;
        return;
      }
      const sessionId = this.pollSessionId;
      this.pollPaused = false;
      this.pollHandle = window.setInterval(() => this.poll(sessionId), POLL_INTERVAL_MS);
    },

    // A hidden page stops its poll timer; a visible one polls at once and resumes the timer.
    handleVisibilityChange(hidden) {
      if (hidden) {
        if (!this.pollHandle) return;
        window.clearInterval(this.pollHandle);
        this.pollHandle = null;
        this.pollPaused = true;
        return;
      }
      if (!this.pollPaused || this.pollHandle) return;
      this.poll(this.pollSessionId);
      this.schedulePolling();
    },

    // Fetch a finished job's details once; it has no further state to poll for.
    refreshFinished() {
      this.stopPolling();
      this.pollErrorCount = 0;
      this.poll(this.pollSessionId);
    },

    resumePolling() {
      if (!this.id || this.pollHandle || isTerminalStatus(this.status)) {
        return;
      }
      this.clearOpMessages();
      this.startPolling();
    },

    stopPolling() {
      this.pollSessionId += 1;
      if (this.pollHandle) {
        window.clearInterval(this.pollHandle);
        this.pollHandle = null;
      }
      this.pollPaused = false;
      if (this.activePollController) {
        this.activePollController.abort();
        this.activePollController = null;
      }
      this.pollInFlight = false;
    },

    async poll(sessionId = this.pollSessionId) {
      if (!this.id || this.pollInFlight || sessionId !== this.pollSessionId) {
        return;
      }

      const requestedJobId = this.id;
      this.pollInFlight = true;
      const controller = new AbortController();
      this.activePollController = controller;

      try {
        const response = await fetch(`/api/jobs/${requestedJobId}`, { signal: controller.signal });
        if (sessionId !== this.pollSessionId || this.id !== requestedJobId) {
          return;
        }

        if (!response.ok) {
          if (response.status === 404 || response.status === 409) {
            const payload = await response.json().catch(() => ({}));
            this.setOpError(firstErrorMessage(payload, "Job no longer available. Start a new run."));
            this.stopPolling();
            return;
          }
          if (response.status >= 500) {
            this.noteTransientPollFailure("Backend is temporarily unavailable.");
          } else {
            this.setOpError("Failed to poll job status.");
            this.stopPolling();
          }
          return;
        }

        const payload = await response.json();
        if (sessionId !== this.pollSessionId || this.id !== requestedJobId) {
          return;
        }

        this.pollErrorCount = 0;
        this.pollingStopped = false;
        this.opErrors = [];
        const missing = REQUIRED_JOB_KEYS.filter((key) => !(key in payload));
        if (missing.length) {
          this.setOpError(`Backend response missing required keys: ${missing.join(", ")}`);
          this.stopPolling();
          return;
        }

        this.status = payload.status;
        this.kind = payload.kind === "mbox" ? "mbox" : "eml";
        this.mbox = keepIfSame(this.mbox, this.kind === "mbox" && payload.mbox ? payload.mbox : null);
        this.cancelRequested = Boolean(payload.cancel_requested);
        this.resumable = this.kind === "mbox" && Boolean(payload.resumable);
        this.applyOutputLocation(payload.output_location);
        // Unchanged fields keep their reference so watchers and bindings do not rerun on every poll.
        this.progress = keepIfSame(this.progress, {
          total: Number(payload.progress.total || 0),
          completed: Number(payload.progress.completed || 0),
          failed: Number(payload.progress.failed || 0),
          current: payload.progress.current || null,
        });
        this.summary = keepIfSame(this.summary, {
          written: Number(payload.summary.written || 0),
          skipped: Number(payload.summary.skipped || 0),
          errors: Number(payload.summary.errors || 0),
        });
        this.errors = keepIfSame(this.errors, Array.isArray(payload.errors) ? payload.errors : []);
        this.timestamps = keepIfSame(this.timestamps, {
          created_at: payload.created_at || null,
          started_at: payload.started_at || null,
          finished_at: payload.finished_at || null,
        });
        this.diagnostics = keepIfSame(this.diagnostics, normalizeDiagnostics(payload.diagnostics));
        this.reportPath = typeof payload.report_path === "string" ? payload.report_path : null;
        this.recoveryActions = keepIfSame(this.recoveryActions, normalizeRecoveryActions(payload.recovery_actions));
        if (!this.diagnostics) {
          this.diagnosticsOpen = false;
        }

        if (isTerminalStatus(this.status)) {
          this.stopPolling();
          Alpine.store("history")?.load?.();
          if (this.kind === "mbox") this.loadResumable();
          if (this.pendingWatchJobId && this.pendingWatchJobId !== this.id) {
            Alpine.store("watch")?.adoptWatchJob?.(this.pendingWatchJobId, this.pendingWatchJobStatus);
          }
        }
      } catch (err) {
        if (err && err.name === "AbortError") {
          return;
        }
        if (sessionId !== this.pollSessionId || this.id !== requestedJobId) {
          return;
        }
        this.noteTransientPollFailure("Polling failed due to network interruption.");
      } finally {
        if (this.activePollController === controller) {
          this.activePollController = null;
        }
        if (sessionId === this.pollSessionId) {
          this.pollInFlight = false;
        }
      }
    },

    async importFile(file, options) {
      if (this.keepActiveArchive()) return null;
      if (!file || this.isSubmitting) {
        return null;
      }

      this.clearOpMessages();
      this.stopPolling();
      this.resetState();
      this.isSubmitting = true;

      const formData = new FormData();
      formData.append("file", file);
      formData.append(
        "options",
        JSON.stringify({
          ...options,
          delete_eml: Boolean(options.delete_eml && !options.dry_run),
        })
      );

      try {
        const response = await apiFetch("/api/import", { method: "POST", body: formData });
        if (!response.ok) {
          const payload = await response.json().catch(() => ({}));
          this.setOpError(firstErrorMessage(payload, "Import failed."));
          return null;
        }

        const payload = await response.json();
        const importedPath = typeof payload.imported_path === "string" ? payload.imported_path : "";
        if (!this.applyStarted(payload, "Backend returned an invalid import response.", "import")) {
          return null;
        }
        return { imported_path: importedPath };
      } catch (_err) {
        this.setOpError("Network error while importing file.");
        return null;
      } finally {
        this.isSubmitting = false;
      }
    },

    async importBatch(files, options) {
      if (this.keepActiveArchive()) return null;
      if (!files || !files.length || this.isSubmitting) {
        return null;
      }

      this.clearOpMessages();
      this.stopPolling();
      this.resetState();
      this.isSubmitting = true;

      const formData = new FormData();
      for (const file of files) {
        formData.append("files", file);
      }
      formData.append(
        "options",
        JSON.stringify({
          ...options,
          delete_eml: Boolean(options.delete_eml && !options.dry_run),
        })
      );

      try {
        const response = await apiFetch("/api/import-batch", { method: "POST", body: formData });
        if (!response.ok) {
          const payload = await response.json().catch(() => ({}));
          this.setOpError(firstErrorMessage(payload, "Batch import failed."));
          return null;
        }

        const payload = await response.json();
        if (!Array.isArray(payload.imported_paths)) {
          this.setOpError("Backend returned an invalid batch import response.");
          return null;
        }
        if (!this.applyStarted(payload, "Backend returned an invalid batch import response.", "import")) {
          return null;
        }
        return { imported_paths: payload.imported_paths };
      } catch (_err) {
        this.setOpError("Network error while importing batch.");
        return null;
      } finally {
        this.isSubmitting = false;
      }
    },

    async retry(action) {
      if (!this.id || this.isSubmitting || !isTerminalStatus(this.status)) {
        return;
      }
      if (!this.recoveryActions.some((item) => item.kind === action)) {
        return;
      }

      const requestedJobId = this.id;
      const preservedOrigin = this.origin || "manual";
      this.clearOpMessages();
      this.stopPolling();
      this.isSubmitting = true;

      try {
        const response = await apiFetch(`/api/jobs/${requestedJobId}/retry`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action }),
        });

        if (!response.ok) {
          const payload = await response.json().catch(() => ({}));
          this.setOpError(firstErrorMessage(payload, "Retry failed."));
          return;
        }

        const payload = await response.json();
        this.resetState();
        this.applyStarted(payload, "Backend returned an invalid retry response.", preservedOrigin);
        this.setOpInfo(RETRY_START_MESSAGES[action] || "Retry started.");
      } catch (_err) {
        this.setOpError("Network error while retrying job.");
      } finally {
        this.isSubmitting = false;
      }
    },

    async loadResumable() {
      try {
        const response = await fetch("/api/mbox/resumable");
        if (!response.ok) return;
        const payload = await response.json();
        this.resumableImports = Array.isArray(payload?.jobs)
          ? payload.jobs.filter((item) => item && typeof item.id === "string")
          : [];
      } catch (_err) {
        // The list is advisory; a failed refresh keeps the previous one.
      }
    },

    // Continue a stopped archive import under the same job id and folder.
    async resumeMbox(jobId) {
      if (!jobId || this.isSubmitting || this.keepActiveArchive()) return { ok: false };
      if (this.id && !isTerminalStatus(this.status)) {
        this.setResumeError(jobId, "Wait for the current job to finish, or cancel it, before resuming an archive import.");
        return { ok: false };
      }
      const listed = this.resumableImports.find((item) => item.id === jobId);
      const origin = listed?.origin === "upload" || (!listed && this.id === jobId && this.origin === "upload")
        ? "upload" : "mbox";

      this.clearOpMessages();
      this.setResumeError("", "");
      this.isSubmitting = true;
      try {
        const response = await apiFetch(`/api/mbox/jobs/${encodeURIComponent(jobId)}/resume`, { method: "POST" });
        if (!response.ok) {
          const payload = await response.json().catch(() => ({}));
          this.setResumeError(jobId, mboxResumeErrorMessage(response.status, payload));
          if (response.status === 404 || response.status === 409) {
            if (this.id === jobId) this.resumable = false;
            this.loadResumable();
          }
          return { ok: false };
        }
        const payload = await response.json();
        this.stopPolling();
        this.resetState();
        if (!this.applyStarted(payload, "Backend returned an invalid resume response.", origin)) return { ok: false };
        this.resumedRun = true;
        this.resumableImports = this.resumableImports.filter((item) => item.id !== jobId);
        return { ok: true };
      } catch (_err) {
        this.setResumeError(jobId, "Network error while resuming the archive import.");
        return { ok: false };
      } finally {
        this.isSubmitting = false;
      }
    },

    setResumeError(jobId, message) {
      this.resumeErrorId = jobId;
      this.resumeError = message;
    },

    async cancel() {
      if (!this.id || this.cancelInFlight) {
        return;
      }

      const requestedJobId = this.id;
      this.cancelInFlight = true;
      const controller = new AbortController();
      this.activeCancelController = controller;

      try {
        const response = await apiFetch(`/api/jobs/${requestedJobId}/cancel`, {
          method: "POST",
          signal: controller.signal,
        });
        if (this.id !== requestedJobId) {
          return;
        }

        if (response.status === 409) {
          const payload = await response.json().catch(() => ({}));
          this.setOpError(firstErrorMessage(payload, "Job is already terminal and cannot be cancelled."));
          return;
        }

        if (response.status === 404) {
          const payload = await response.json().catch(() => ({}));
          this.setOpError(firstErrorMessage(payload, "Job ID not found. Start a new run."));
          this.stopPolling();
          return;
        }

        if (!response.ok) {
          this.setOpError("Cancel request failed.");
          return;
        }

        const payload = await response.json();
        // Polling may already have recorded the final state; a late reply must not reopen it.
        if (this.id !== requestedJobId || isTerminalStatus(this.status)) {
          return;
        }

        this.status = payload.status;
        if (payload.accepted && !isTerminalStatus(this.status)) {
          this.cancelRequested = true;
          this.setOpInfo(this.kind === "mbox"
            ? "Cancellation requested. Waiting for the message worker to stop and the partial report to finish. Completed bundles are kept."
            : "Cancellation requested. In-progress files may still complete before the job becomes cancelled.");
        }
        if (isTerminalStatus(this.status)) {
          this.stopPolling();
        } else if (!this.pollHandle) {
          // Only polling can report the final state, so restart it if it had stopped.
          this.startPolling();
        }
      } catch (err) {
        if (err && err.name === "AbortError") {
          return;
        }
        if (this.id !== requestedJobId) {
          return;
        }
        this.setOpError("Network error while cancelling job.");
      } finally {
        if (this.activeCancelController === controller) {
          this.activeCancelController = null;
        }
        this.cancelInFlight = false;
      }
    },
  });
}

const TERMINAL_STATUSES = new Set([
  "succeeded",
  "completed_with_errors",
  "failed",
  "cancelled",
]);

export function isTerminalStatus(status) {
  return TERMINAL_STATUSES.has(status);
}

// True while the page is in a background tab or minimised window.
export function pageHidden() {
  return typeof document !== "undefined" && document.hidden === true;
}

// Structural equality for JSON-shaped data (plain objects, arrays, primitives).
export function sameData(a, b) {
  if (a === b) return true;
  if (!a || !b || typeof a !== "object" || typeof b !== "object") return false;
  if (Array.isArray(a) !== Array.isArray(b)) return false;
  const keys = Object.keys(a);
  if (keys.length !== Object.keys(b).length) return false;
  return keys.every((key) => Object.hasOwn(b, key) && sameData(a[key], b[key]));
}

// Keep the current reference when the next value is equal, so Alpine watchers and bindings stay quiet.
export function keepIfSame(current, next) {
  return sameData(current, next) ? current : next;
}

export function normalizeErrors(payload) {
  if (!payload) return [];
  if (Array.isArray(payload.errors)) return payload.errors;
  if (payload.detail && Array.isArray(payload.detail.errors)) return payload.detail.errors;
  return [];
}

export function firstErrorMessage(payload, fallback) {
  const errors = normalizeErrors(payload);
  if (!errors.length) return fallback;
  const first = errors[0];
  return first.path ? `${first.path}: ${first.message}` : first.message;
}

export function formatErrorItem(item) {
  if (!item) return "";
  return item.path ? `${item.path}: ${item.message}` : item.message;
}

export function normalizeDiagnostics(payload) {
  if (!payload || typeof payload !== "object") return null;
  if (
    typeof payload.state !== "string" ||
    typeof payload.selected_body !== "string" ||
    typeof payload.segmentation_path !== "string" ||
    typeof payload.confidence !== "string"
  ) {
    return null;
  }
  return {
    state: payload.state,
    selected_body: payload.selected_body,
    segmentation_path: payload.segmentation_path,
    client_hint: typeof payload.client_hint === "string" ? payload.client_hint : null,
    confidence: payload.confidence,
    fallback_used: typeof payload.fallback_used === "string" ? payload.fallback_used : null,
    warnings: Array.isArray(payload.warnings) ? payload.warnings : [],
    stripped_images: Array.isArray(payload.stripped_images) ? payload.stripped_images : [],
    stripped_hidden_text: normalizeStrippedHiddenText(payload.stripped_hidden_text),
  };
}

function normalizeStrippedHiddenText(value) {
  if (!value || typeof value !== "object") return null;
  if (!Number.isInteger(value.count) || value.count < 0) return null;
  if (!Array.isArray(value.reasons) || !value.reasons.every((r) => typeof r === "string")) return null;
  return { count: value.count, reasons: [...value.reasons] };
}

export function computeGrade(diagnostics, jobStatus) {
  if (jobStatus === "failed") return "fail";
  if (!diagnostics) return null;
  if (diagnostics.state === "normal") return "pass";
  if (diagnostics.state === "degraded" || diagnostics.state === "review_recommended") return "review";
  return null;
}

export function normalizeRecoveryActions(payload) {
  if (!Array.isArray(payload)) return [];
  return payload.filter(
    (item) =>
      item &&
      typeof item === "object" &&
      typeof item.kind === "string" &&
      typeof item.label === "string" &&
      typeof item.message === "string"
  );
}

export function buildPayload(mode, inputPath, options) {
  return {
    mode,
    input_path: inputPath.trim(),
    options: {
      ...options,
      delete_eml: Boolean(options.delete_eml && !options.dry_run),
    },
  };
}

const MBOX_OPTION_KEYS = [
  "strip_signatures", "strip_disclaimers", "strip_quoted_headers",
  "strip_signature_images", "strip_tracking_pixels", "strip_hidden_text", "embed_inline_images",
  "include_all_headers", "include_raw_html", "no_calendar_summary",
  "allow_fallback_on_html_error", "allow_html_repair_on_panic",
  "thread_mode", "thread_order",
];

export const MBOX_UPLOAD_MAX_BYTES = 16 * 1024 ** 3;

export function isCompressedMbox(source) {
  return /\.(zip|tgz|tar\.gz)$/i.test(String(source || "").trim());
}

export function buildMboxOptions(options, timeoutSeconds = 30, member = "") {
  const selected = Object.fromEntries(
    MBOX_OPTION_KEYS.filter((key) => key in options).map((key) => [key, options[key]])
  );
  return { ...selected, timeout_seconds: timeoutSeconds, ...(member ? { member } : {}) };
}

export function buildMboxPayload(inputPath, options, timeoutSeconds = 30, member = "") {
  return {
    input_path: inputPath.trim().replace(/\\/g, "/"),
    options: buildMboxOptions(options, timeoutSeconds, isCompressedMbox(inputPath) ? member : ""),
  };
}

function mboxTimeoutErrors(timeoutSeconds) {
  if (!Number.isFinite(timeoutSeconds) || timeoutSeconds <= 0 || timeoutSeconds > 300) {
    return ["The per-message time limit must be greater than 0 and at most 300 seconds."];
  }
  return [];
}

export function validateMboxForm({ inputPath, timeoutSeconds = 30 }) {
  const path = inputPath.trim().replace(/\\/g, "/");
  const errors = [];
  if (!path) errors.push("MBOX path is required.");
  else if (!path.toLowerCase().endsWith(".mbox") && !isCompressedMbox(path)) errors.push("Choose one .mbox, .zip, .tgz or .tar.gz file.");
  if (/^(\/|[a-z]:|~\/)/i.test(path) || path.split("/").includes("..")) {
    errors.push("Use a path within the file browser root, such as Downloads/Takeout.mbox.");
  }
  return [...errors, ...mboxTimeoutErrors(timeoutSeconds)];
}

export function validateMboxUpload({ file, timeoutSeconds = 30 }) {
  const errors = [];
  if (!file) errors.push("Choose an archive to upload.");
  else if (!String(file.name || "").toLowerCase().endsWith(".mbox") && !isCompressedMbox(file.name)) {
    errors.push("Choose one .mbox, .zip, .tgz or .tar.gz file.");
  } else if (file.size > MBOX_UPLOAD_MAX_BYTES) {
    errors.push("Archives larger than 16 GiB cannot be uploaded.");
  }
  return [...errors, ...mboxTimeoutErrors(timeoutSeconds)];
}

export function mboxUploadUrl(options) {
  return "/api/mbox/uploads?options=" + encodeURIComponent(JSON.stringify(options));
}

// Status 0 means the connection closed without a response. The server answers
// an early rejection and then closes, which some browsers report as a network error.
// Once every byte is sent (`sent`), the job may have started, so the outcome is unknown.
export function mboxUploadErrorMessage(status, payload, { sent = false } = {}) {
  const code = normalizeErrors(payload)[0]?.code || "";
  switch (status) {
    case 0:
      if (sent) {
        return "The connection closed after the whole archive was sent, so the import may have started. Check History before uploading again; while that import runs, a new upload is refused as busy.";
      }
      return "The connection closed before the server replied. The server may have refused the upload (another import running, or low disk space). Nothing was imported.";
    case 400:
      if (code === "mbox_upload_incomplete") return "The upload ended before the whole file arrived. Nothing was imported.";
      return firstErrorMessage(payload, "The server rejected this upload.");
    case 408:
      return "The upload stalled and the server stopped waiting. Nothing was imported.";
    case 409:
      if (code === "mbox_busy") return "Another archive import is running. Wait for it to finish, then upload again.";
      return firstErrorMessage(payload, "The server cannot accept an upload right now.");
    case 411:
      return "The browser sent the file without a length. Import the archive by path instead.";
    case 413:
      if (code === "mbox_upload_too_long") return "The browser sent more data than the file size. Nothing was imported.";
      return "Archives larger than 16 GiB cannot be uploaded.";
    case 415:
      return "The archive was not sent as raw bytes. Reload the page and try again.";
    case 507:
      return "Not enough free space in the Inbox for this archive; 1 GiB must stay free after the copy. Free some space or import the archive by path.";
    default:
      return firstErrorMessage(payload, "The server could not store this upload.");
  }
}

// Resume refusals name the job id as their path, which means nothing to the reader.
export function mboxResumeErrorMessage(status, payload) {
  const first = normalizeErrors(payload)[0];
  const code = first?.code || "";
  if (status === 404) return "This stopped import is no longer in the Cabinet. Start a new import.";
  if (code === "mbox_source_changed") {
    return "The source archive changed, moved or was removed after this import started, so it cannot be resumed. Start a new import.";
  }
  if (code === "mbox_busy") return "Another archive import is running. Wait for it to finish, then resume.";
  if (status === 507) return "Not enough free space to resume; 1 GiB must stay free. Free some space, then resume.";
  return first?.message || "The server could not resume this import.";
}

const MBOX_RESUME_REASONS = Object.freeze({
  cancelled: "Cancelled",
  disk_space: "Stopped for disk space",
  interrupted: "Interrupted by a server stop",
});

export function mboxResumableView(item) {
  const records = item?.records_processed;
  const name = String(item?.source_name || "archive");
  return {
    name: item?.member ? name + " \u203a " + item.member : name,
    meta: [
      MBOX_RESUME_REASONS[item?.reason] || "Stopped",
      Number.isInteger(records) ? records + (records === 1 ? " message processed" : " messages processed") : "",
      relativeTime(item?.updated_at),
    ].filter(Boolean).join(" \u00b7 "),
  };
}

export function formatBytes(value) {
  if (value < 1024) return value + " B";
  const unit = Math.min(3, Math.floor(Math.log(value) / Math.log(1024)));
  return (value / 1024 ** unit).toFixed(1) + " " + ["B", "KiB", "MiB", "GiB"][unit];
}

export function jobProgressView(job) {
  if (job.upload) {
    const total = Math.max(0, Number(job.upload.total || 0));
    const value = Math.min(total, Math.max(0, Number(job.upload.loaded || 0)));
    const fraction = total ? value / total : 0;
    return {
      value, max: total || 1, fraction,
      label: Math.floor(fraction * 100) + "% uploaded",
      detail: job.upload.sent ? "Upload complete. Waiting for the server to start the import."
        : formatBytes(value) + " of " + formatBytes(total) + " sent",
    };
  }
  if (job.kind === "mbox") {
    const total = Math.max(0, Number(job.mbox?.bytes_total || 0));
    const value = Math.min(total, Math.max(0, Number(job.mbox?.bytes_processed || 0)));
    const records = Number(job.mbox?.records_processed || 0);
    const reused = Number(job.mbox?.records_reused || 0);
    const bytes = formatBytes(value) + " of " + formatBytes(total) + " archive bytes processed";
    return {
      value, max: total || 1, fraction: total ? value / total : 0,
      label: records + (records === 1 ? " message processed" : " messages processed"),
      detail: !job.mbox ? "Waiting for archive metadata"
        : reused ? bytes + ", " + reused + " kept from the earlier run" : bytes,
    };
  }
  const progress = job.progress || {};
  const total = Math.max(0, Number(progress.total || 0));
  const done = Number(progress.completed || 0) + Number(progress.failed || 0);
  const value = Math.min(total, done);
  return { value, max: total || 1, fraction: value / (total || 1), label: done + " / " + total, detail: "" };
}

export const OPTION_ENUM_VALIDATORS = {
  thread_mode: (v) => v === "latest" || v === "structured",
  thread_order: (v) => v === "oldest-first" || v === "latest-first",
};

export function applyStoredOptions(saved, currentOptions) {
  const result = { ...currentOptions };
  if (!saved || typeof saved !== "object") return result;
  for (const key of Object.keys(result)) {
    const validator = OPTION_ENUM_VALIDATORS[key];
    if (validator) {
      if (typeof saved[key] === "string" && validator(saved[key])) {
        result[key] = saved[key];
      }
      continue;
    }
    if (typeof saved[key] === "boolean") {
      result[key] = saved[key];
    }
  }
  return result;
}

export function validateForm({ mode, inputPath }) {
  const errors = [];
  if (!inputPath.trim()) errors.push("Input path is required.");
  if (mode !== "file" && mode !== "directory") errors.push("Mode must be file or directory.");
  return errors;
}

export function relativeTime(isoString) {
  if (!isoString) return "";
  const then = new Date(isoString);
  const now = Date.now();
  const diffMs = now - then.getTime();
  if (Number.isNaN(diffMs)) return "";
  if (diffMs < -30000) return "";
  const seconds = Math.max(0, Math.floor(diffMs / 1000));
  if (seconds < 10) return "just now";
  if (seconds < 60) return `${seconds}s ago`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  return `${days}d ago`;
}

export function jobDisplayName(outputLocation) {
  if (!outputLocation) return "\u2014";
  const path = outputLocation.job_path || outputLocation.bundle_path || outputLocation.cabinet_path || "";
  const parts = path.replace(/\\/g, "/").split("/");
  const basename = parts[parts.length - 1] || "\u2014";
  const dot = basename.lastIndexOf(".");
  return dot > 0 ? basename.substring(0, dot) : basename;
}

export function jobStatusColor(status) {
  if (status === "succeeded") return "ok";
  if (status === "completed_with_errors") return "warn";
  return "err";
}

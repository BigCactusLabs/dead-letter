import { test } from "node:test";
import assert from "node:assert/strict";

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function makeResponse({ ok = true, status = 200, jsonData = {} } = {}) {
  return {
    ok,
    status,
    async json() {
      return jsonData;
    },
  };
}

function headerValue(headers, name) {
  if (headers instanceof Headers) {
    return headers.get(name) ?? undefined;
  }
  return headers?.[name] ?? headers?.[name.toLowerCase()];
}

async function createWatchStore(fetchImpl, requestLog = null) {
  const { registerWatchStore } = await import("../../src/dead_letter/frontend/static/stores/watch.js");
  const { resetCsrfTokenForTests } = await import("../../src/dead_letter/frontend/static/lib/api.js");
  const stores = {};
  const intervals = new Map();
  let nextIntervalId = 1;
  globalThis.window = {
    setInterval(callback, delay) {
      const id = nextIntervalId++;
      intervals.set(id, { callback, delay });
      return id;
    },
    clearInterval(id) {
      intervals.delete(id);
    },
  };

  const mockAlpine = {
    store(name, def) {
      if (def !== undefined) stores[name] = def;
      return stores[name];
    },
  };
  stores.job = {
    id: "",
    origin: "",
    status: "",
    pendingWatchJobId: "",
    pendingWatchJobStatus: "",
    outputLocation: null,
    diagnostics: null,
    recoveryActions: [],
    diagnosticsOpen: false,
    cancelRequested: false,
    progress: { total: 0, completed: 0, failed: 0, current: null },
    summary: { written: 0, skipped: 0, errors: 0 },
    errors: [],
    timestamps: { created_at: null, started_at: null, finished_at: null },
    activeCancelController: null,
    cancelInFlight: false,
    opErrors: [],
    opInfo: [],
    stopPolling() {},
    startPolling() {},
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
    },
    clearOpMessages() {},
    setOpError(message) {
      this.opErrors = [message];
    },
    setOpInfo(message) {
      this.opInfo = [message];
    },
    isSubmitting: false,
  };
  resetCsrfTokenForTests();
  globalThis.fetch = (url, options = {}) => {
    requestLog?.push({ url, options });
    if (url === "/api/session") {
      return Promise.resolve(makeResponse({ jsonData: { csrf_token: "csrf-test-token" } }));
    }
    return fetchImpl ? fetchImpl(url, options) : Promise.resolve(makeResponse());
  };
  registerWatchStore(mockAlpine);
  return { watch: stores.watch, stores, intervals };
}

test("stop() ignores stale poll responses", async () => {
  const poll = deferred();
  const stop = deferred();
  let callCount = 0;

  const { watch } = await createWatchStore(() => {
    callCount += 1;
    if (callCount === 1) {
      return poll.promise;
    }
    if (callCount === 2) {
      return stop.promise;
    }
    throw new Error(`unexpected fetch call ${callCount}`);
  });

  watch.active = true;
  watch.pollHandle = 42;

  const pollPromise = watch.poll();

  stop.resolve(
    makeResponse({
      jsonData: {
        active: false,
        path: null,
        files_detected: 0,
        jobs_created: 0,
        failed_events: 0,
        last_error: null,
      },
    })
  );
  await watch.stop();

  poll.resolve(
    makeResponse({
      jsonData: {
        active: true,
        path: "mail",
        files_detected: 1,
        jobs_created: 1,
        failed_events: 0,
        last_error: null,
      },
    })
  );
  await pollPromise;

  assert.equal(watch.active, false);
  assert.equal(watch.pollHandle, null);
  assert.equal(watch.path, "");
});

test("stop() preserves active watch state when backend stop fails", async () => {
  const { watch, stores } = await createWatchStore(() =>
    Promise.resolve(
      makeResponse({
        ok: false,
        status: 500,
        jsonData: {
          errors: [{ message: "watch stop failed" }],
        },
      })
    )
  );

  watch.active = true;
  watch.path = "/tmp/Inbox";
  watch.stats = { files_detected: 3, jobs_created: 2, failed_events: 1 };
  watch.startPolling();

  await watch.stop();

  assert.equal(watch.active, true);
  assert.equal(watch.path, "/tmp/Inbox");
  assert.notEqual(watch.pollHandle, null);
  assert.deepEqual(stores.job.opErrors, ["watch stop failed"]);
});

test("toggle() routes to start or stop", async () => {
  const { watch } = await createWatchStore();
  let started = 0;
  let stopped = 0;

  watch.start = async () => {
    started += 1;
  };
  watch.stop = async () => {
    stopped += 1;
  };

  watch.active = false;
  await watch.toggle({});

  watch.active = true;
  await watch.toggle({});

  assert.equal(started, 1);
  assert.equal(stopped, 1);
});

test("applyStatus() adopts latest watch job", async () => {
  const { watch, stores } = await createWatchStore();
  let startPollingCalls = 0;
  let stopPollingCalls = 0;
  let refreshCalls = 0;

  stores.job.startPolling = () => {
    startPollingCalls += 1;
  };
  stores.job.stopPolling = () => {
    stopPollingCalls += 1;
  };
  stores.job.refreshFinished = () => {
    refreshCalls += 1;
  };

  watch.applyStatus({
    active: true,
    path: "/tmp/Inbox",
    files_detected: 1,
    jobs_created: 1,
    failed_events: 0,
    last_error: null,
    latest_job_id: "watch-job-1",
    latest_job_status: "failed",
  });

  assert.equal(stores.job.id, "watch-job-1");
  assert.equal(stores.job.origin, "watch");
  assert.equal(stores.job.status, "failed");
  assert.equal(stores.job.opInfo[0], "New watch job detected.");
  assert.equal(stores.job.pendingWatchJobId, "");
  // A job that is already finished is fetched once; it needs no poll timer.
  assert.equal(startPollingCalls, 0);
  assert.equal(refreshCalls, 1);
  assert.equal(stopPollingCalls, 1);

  stores.job.status = "succeeded";
  watch.applyStatus({
    active: true,
    path: "/tmp/Inbox",
    files_detected: 2,
    jobs_created: 2,
    failed_events: 0,
    last_error: null,
    latest_job_id: "watch-job-2",
    latest_job_status: "running",
  });
  assert.equal(stores.job.id, "watch-job-2");
  assert.equal(startPollingCalls, 1);
  assert.equal(refreshCalls, 1);
});

test("applyStatus() queues when job running", async () => {
  const { watch, stores } = await createWatchStore();

  stores.job.id = "manual-job";
  stores.job.origin = "manual";
  stores.job.status = "running";

  watch.applyStatus({
    active: true,
    path: "/tmp/Inbox",
    files_detected: 1,
    jobs_created: 1,
    failed_events: 0,
    last_error: null,
    latest_job_id: "watch-job-2",
    latest_job_status: "queued",
  });

  assert.equal(stores.job.id, "manual-job");
  assert.equal(stores.job.pendingWatchJobId, "watch-job-2");
});

test("watch jobs wait for an archive and adoption clears archive-only state", async () => {
  const { watch, stores } = await createWatchStore();
  const job = stores.job;
  const archiveProgress = { bytes_total: 8192, bytes_processed: 2048, records_processed: 3 };
  const cancel = new AbortController();
  let starts = 0;
  let stops = 0;
  Object.assign(job, {
    id: "archive-1", kind: "mbox", origin: "mbox", status: "running",
    mbox: archiveProgress, reportPath: "/tmp/archive-1/report.json",
    outputLocation: { job_path: "/tmp/archive-1" },
    activeCancelController: cancel, cancelRequested: true, cancelInFlight: true,
    summary: { written: 2, skipped: 0, errors: 1 },
    startPolling() { starts += 1; }, stopPolling() { stops += 1; },
  });

  watch.applyStatus({
    active: true, path: "/tmp/Inbox", latest_job_id: "watch-next", latest_job_status: "queued",
  });
  assert.equal(job.id, "archive-1");
  assert.equal(job.kind, "mbox");
  assert.equal(job.mbox, archiveProgress);
  assert.equal(job.reportPath, "/tmp/archive-1/report.json");
  assert.equal(job.pendingWatchJobId, "watch-next");
  assert.equal(starts, 0);
  assert.equal(stops, 0);
  assert.equal(cancel.signal.aborted, false);

  job.status = "cancelled";
  watch.maybeSurfaceLatestWatchJob();

  assert.equal(job.id, "watch-next");
  assert.equal(job.kind, "eml");
  assert.equal(job.origin, "watch");
  assert.equal(job.status, "queued");
  assert.equal(job.mbox, null);
  assert.equal(job.reportPath, null);
  assert.equal(job.outputLocation, null);
  assert.equal(job.cancelRequested, false);
  assert.equal(job.cancelInFlight, false);
  assert.equal(cancel.signal.aborted, true);
  assert.deepEqual(job.summary, { written: 0, skipped: 0, errors: 0 });
  assert.equal(job.pendingWatchJobId, "");
  assert.equal(starts, 1);
  assert.equal(stops, 1);
});

test("start() sends empty path when no override", async () => {
  const requests = [];
  const { watch } = await createWatchStore((url, options = {}) => {
    requests.push({ url, options });
    return Promise.resolve(
      makeResponse({
        jsonData: {
          active: true,
          path: "/tmp/Inbox",
          files_detected: 0,
          jobs_created: 0,
          failed_events: 0,
          last_error: null,
          latest_job_id: null,
          latest_job_status: null,
        },
      })
    );
  });

  await watch.start({
    strip_signatures: false,
    strip_disclaimers: false,
    strip_quoted_headers: false,
    embed_inline_images: false,
    include_all_headers: false,
    include_raw_html: false,
    no_calendar_summary: false,
    allow_fallback_on_html_error: false,
    delete_eml: false,
    dry_run: false,
  });

  const body = JSON.parse(requests[0].options.body);
  assert.equal(requests[0].url, "/api/watch");
  assert.equal(body.path, "");
  assert.equal(watch.active, true);
  assert.equal(watch.path, "/tmp/Inbox");
});

test("start() fetches CSRF session before POST", async () => {
  const requests = [];
  const { watch } = await createWatchStore(
    () =>
      Promise.resolve(
        makeResponse({
          jsonData: {
            active: true,
            path: "/tmp/Inbox",
            files_detected: 0,
            jobs_created: 0,
            failed_events: 0,
            last_error: null,
            latest_job_id: null,
            latest_job_status: null,
          },
        })
      ),
    requests
  );

  await watch.start({ delete_eml: false, dry_run: false });

  assert.deepEqual(requests.map((request) => request.url), ["/api/session", "/api/watch"]);
  assert.equal(headerValue(requests[1].options.headers, "X-Dead-Letter-CSRF"), "csrf-test-token");
});

test("poll() surfaces repeated transient failures", async () => {
  const { watch, stores } = await createWatchStore(() =>
    Promise.resolve(
      makeResponse({
        ok: false,
        status: 503,
        jsonData: {},
      })
    )
  );

  await watch.poll();
  await watch.poll();
  await watch.poll();

  assert.equal(watch.pollErrorCount, 3);
  assert.deepEqual(stores.job.opErrors, ["Watch polling stopped after repeated failures. Toggle Watch to retry."]);
});

test("poll() reports non-transient failure and stops polling", async () => {
  const { watch, stores, intervals } = await createWatchStore(() =>
    Promise.resolve(
      makeResponse({
        ok: false,
        status: 400,
        jsonData: {},
      })
    )
  );

  watch.startPolling();
  const before = intervals.size;
  await watch.poll();

  assert.equal(before > 0, true);
  assert.equal(watch.pollHandle, null);
  assert.deepEqual(stores.job.opErrors, ["Failed to poll watch status."]);
});

test("watch jobs wait while an archive upload has no job id yet", async () => {
  const { watch, stores } = await createWatchStore();
  const job = stores.job;
  let starts = 0;
  Object.assign(job, {
    kind: "mbox", isSubmitting: true, upload: { name: "mail.mbox", loaded: 4, total: 10, sent: false },
    startPolling() { starts += 1; },
  });

  watch.applyStatus({ active: true, path: "/tmp/Inbox", latest_job_id: "watch-1", latest_job_status: "queued" });

  assert.equal(job.id, "");
  assert.equal(job.kind, "mbox");
  assert.equal(job.pendingWatchJobId, "watch-1");
  assert.equal(starts, 0);

  job.upload = null;
  job.isSubmitting = false;
  watch.maybeSurfaceLatestWatchJob();
  assert.equal(job.id, "watch-1");
  assert.equal(starts, 1);
});


async function settleWatch() {
  for (let turn = 0; turn < 5; turn += 1) {
    await new Promise((resolve) => setImmediate(resolve));
  }
}

const ACTIVE_WATCH = {
  active: true, path: "/tmp/Inbox", files_detected: 0, jobs_created: 0, failed_events: 0, last_error: null,
};

test("a hidden page stops the watch poll timer and a visible one polls at once and resumes it", async (t) => {
  globalThis.document = { hidden: false };
  t.after(() => { delete globalThis.document; });
  const requests = [];
  const { watch, intervals } = await createWatchStore(
    () => Promise.resolve(makeResponse({ jsonData: ACTIVE_WATCH })), requests
  );
  watch.active = true;
  watch.startPolling();
  assert.equal(intervals.size, 1);

  globalThis.document.hidden = true;
  watch.handleVisibilityChange(true);
  assert.equal(intervals.size, 0);
  assert.equal(watch.pollHandle, null);
  assert.equal(watch.pollPaused, true);

  globalThis.document.hidden = false;
  watch.handleVisibilityChange(false);
  await settleWatch();
  assert.equal(requests.filter(({ url }) => url === "/api/watch").length, 1, "returning to the page polls immediately");
  assert.equal(intervals.size, 1, "exactly one timer runs after the immediate poll");
  assert.equal([...intervals.values()][0].delay, 2000);
  assert.equal(watch.pollPaused, false);
});

test("the first watch poll on a hidden page starts no timer until the page is visible", async (t) => {
  globalThis.document = { hidden: true };
  t.after(() => { delete globalThis.document; });
  const requests = [];
  const { watch, intervals } = await createWatchStore(
    () => Promise.resolve(makeResponse({ jsonData: ACTIVE_WATCH })), requests
  );
  await watch.poll();
  assert.equal(watch.active, true);
  assert.equal(intervals.size, 0);
  assert.equal(watch.pollPaused, true);

  globalThis.document.hidden = false;
  watch.handleVisibilityChange(false);
  await settleWatch();
  assert.equal(requests.length, 2);
  assert.equal(intervals.size, 1);
});

test("a visible page does not restart watch polling that was stopped", async (t) => {
  globalThis.document = { hidden: false };
  t.after(() => { delete globalThis.document; });
  const requests = [];
  const { watch, intervals } = await createWatchStore(
    () => Promise.resolve(makeResponse({ jsonData: ACTIVE_WATCH })), requests
  );
  watch.active = true;
  watch.startPolling();
  watch.handleVisibilityChange(true);
  watch.stopPolling();
  watch.handleVisibilityChange(false);
  await settleWatch();
  assert.equal(requests.length, 0);
  assert.equal(intervals.size, 0);
});

test("adoptWatchJob() delegates reset to jobStore.resetState() so stale resumable state cannot leak", async () => {
  const { watch, stores } = await createWatchStore();
  let resetCalls = 0;
  let startedPolling = 0;
  stores.job.id = "mbox-old";
  stores.job.kind = "mbox";
  stores.job.status = "failed";
  stores.job.resumable = true;
  stores.job.resumeError = "disk full";
  stores.job.resumeErrorId = "mbox-old";
  stores.job.resumedRun = true;
  stores.job.resetState = function resetState() {
    resetCalls += 1;
    this.id = "";
    this.origin = "";
    this.kind = "eml";
    this.mbox = null;
    this.status = "";
    this.resumable = false;
    this.resumeError = "";
    this.resumeErrorId = "";
    this.resumedRun = false;
    this.pendingWatchJobId = "";
    this.pendingWatchJobStatus = "";
  };
  stores.job.startPolling = () => { startedPolling += 1; };

  watch.adoptWatchJob("watch-new", "queued");

  assert.equal(resetCalls, 1);
  assert.equal(stores.job.id, "watch-new");
  assert.equal(stores.job.origin, "watch");
  assert.equal(stores.job.kind, "eml");
  assert.equal(stores.job.status, "queued");
  assert.equal(stores.job.resumable, false);
  assert.equal(stores.job.resumeError, "");
  assert.equal(stores.job.resumeErrorId, "");
  assert.equal(stores.job.resumedRun, false);
  assert.equal(startedPolling, 1);
});

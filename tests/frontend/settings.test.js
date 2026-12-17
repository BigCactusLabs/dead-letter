import { test } from "node:test";
import assert from "node:assert/strict";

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

function createMockLocalStorage(initial = {}) {
  const store = { ...initial };
  return {
    getItem(key) { return store[key] ?? null; },
    setItem(key, value) { store[key] = String(value); },
    removeItem(key) { delete store[key]; },
  };
}

async function createSettingsStore(fetchImpl, requestLog = null) {
  const { registerSettingsStore } = await import(
    "../../src/dead_letter/frontend/static/stores/settings.js"
  );
  const { resetCsrfTokenForTests } = await import("../../src/dead_letter/frontend/static/lib/api.js");
  const stores = {};
  const mockAlpine = {
    store(name, def) {
      if (def !== undefined) stores[name] = def;
      return stores[name];
    },
  };

  stores.job = {
    opInfo: [],
    clearOpMessages() {
      this.opInfo = [];
    },
    setOpInfo(message) {
      this.opInfo = [message];
    },
  };
  stores.watch = { active: false, pathOverride: "" };
  resetCsrfTokenForTests();
  globalThis.fetch = (url, options = {}) => {
    requestLog?.push({ url, options });
    if (url === "/api/session") {
      return Promise.resolve(makeResponse({ jsonData: { csrf_token: "csrf-test-token" } }));
    }
    return fetchImpl ? fetchImpl(url, options) : Promise.resolve(makeResponse());
  };
  registerSettingsStore(mockAlpine);
  return { settings: stores.settings, stores };
}

test("load() seeds defaults when unconfigured", async () => {
  globalThis.localStorage = createMockLocalStorage();

  const { settings } = await createSettingsStore(() =>
    Promise.resolve(
      makeResponse({
        jsonData: {
          configured: false,
          inbox_path: null,
          cabinet_path: null,
        },
      })
    )
  );

  await settings.load();

  assert.equal(settings.configured, false);
  assert.deepEqual(settings.form, {
    inbox_path: "~/letters/Inbox",
    cabinet_path: "~/letters/Cabinet",
  });
});

test("save() persists folders and marks configured", async () => {
  const requests = [];
  const { settings } = await createSettingsStore((url, options = {}) => {
    requests.push({ url, options });
    return Promise.resolve(
      makeResponse({
        jsonData: {
          configured: true,
          inbox_path: "/tmp/Inbox",
          cabinet_path: "/tmp/Cabinet",
        },
      })
    );
  });

  settings.form.inbox_path = "/tmp/Inbox";
  settings.form.cabinet_path = "/tmp/Cabinet";

  await settings.save();

  assert.equal(settings.configured, true);
  assert.equal(settings.form.inbox_path, "/tmp/Inbox");
  assert.equal(settings.form.cabinet_path, "/tmp/Cabinet");
  assert.equal(requests[0].url, "/api/settings");
  assert.equal(requests[0].options.method, "PUT");
  assert.deepEqual(JSON.parse(requests[0].options.body), {
    inbox_path: "/tmp/Inbox",
    cabinet_path: "/tmp/Cabinet",
  });
});

test("save() fetches CSRF session before PUT", async () => {
  const requests = [];
  const { settings } = await createSettingsStore(
    () =>
      Promise.resolve(
        makeResponse({
          jsonData: {
            configured: true,
            inbox_path: "/tmp/Inbox",
            cabinet_path: "/tmp/Cabinet",
          },
        })
      ),
    requests
  );

  settings.form.inbox_path = "/tmp/Inbox";
  settings.form.cabinet_path = "/tmp/Cabinet";

  await settings.save();

  assert.deepEqual(requests.map((request) => request.url), ["/api/session", "/api/settings"]);
  assert.equal(headerValue(requests[1].options.headers, "X-Dead-Letter-CSRF"), "csrf-test-token");
  assert.equal(headerValue(requests[1].options.headers, "Content-Type"), "application/json");
});

test("applyResponse() rejects payloads missing required fields", async () => {
  const { settings } = await createSettingsStore();

  settings.applyResponse({
    configured: true,
    inbox_path: "/tmp/Inbox",
    cabinet_path: null,
  });

  assert.equal(settings.configured, false);
  assert.deepEqual(settings.form, {
    inbox_path: "~/letters/Inbox",
    cabinet_path: "~/letters/Cabinet",
  });
});

test("load() sets needsSetup and showSetupModal when unconfigured and not dismissed", async () => {
  // Clear any localStorage mock state
  globalThis.localStorage = createMockLocalStorage();

  const { settings } = await createSettingsStore(() =>
    Promise.resolve(
      makeResponse({
        jsonData: { configured: false, inbox_path: null, cabinet_path: null },
      })
    )
  );

  await settings.load();

  assert.equal(settings.needsSetup, true);
  assert.equal(settings.showSetupModal, true);
});

test("load() sets needsSetup but not showSetupModal when dismissed in localStorage", async () => {
  globalThis.localStorage = createMockLocalStorage({
    "dead-letter:setup-dismissed": "1",
  });

  const { settings } = await createSettingsStore(() =>
    Promise.resolve(
      makeResponse({
        jsonData: { configured: false, inbox_path: null, cabinet_path: null },
      })
    )
  );

  await settings.load();

  assert.equal(settings.needsSetup, true);
  assert.equal(settings.showSetupModal, false);
});

test("load() clears needsSetup when configured", async () => {
  globalThis.localStorage = createMockLocalStorage();

  const { settings } = await createSettingsStore(() =>
    Promise.resolve(
      makeResponse({
        jsonData: {
          configured: true,
          inbox_path: "/home/user/letters/Inbox",
          cabinet_path: "/home/user/letters/Cabinet",
        },
      })
    )
  );

  await settings.load();

  assert.equal(settings.needsSetup, false);
  assert.equal(settings.showSetupModal, false);
});

test("submitSetup() calls PUT /api/settings and clears modal on success", async () => {
  globalThis.localStorage = createMockLocalStorage();
  const requests = [];
  const { settings } = await createSettingsStore((url, options = {}) => {
    requests.push({ url, options });
    if (options.method === "PUT") {
      return Promise.resolve(
        makeResponse({
          jsonData: {
            configured: true,
            inbox_path: "/home/user/letters/Inbox",
            cabinet_path: "/home/user/letters/Cabinet",
          },
        })
      );
    }
    return Promise.resolve(
      makeResponse({
        jsonData: { configured: false, inbox_path: null, cabinet_path: null },
      })
    );
  });

  settings.setupInboxPath = "/home/user/letters/Inbox";
  settings.setupCabinetPath = "/home/user/letters/Cabinet";
  settings.showSetupModal = true;
  settings.needsSetup = true;

  await settings.submitSetup();

  assert.equal(settings.configured, true);
  assert.equal(settings.showSetupModal, false);
  assert.equal(settings.needsSetup, false);
  const putReq = requests.find((r) => r.options.method === "PUT");
  assert.ok(putReq);
  assert.deepEqual(JSON.parse(putReq.options.body), {
    inbox_path: "/home/user/letters/Inbox",
    cabinet_path: "/home/user/letters/Cabinet",
  });
});

test("submitSetup() keeps modal open on API error", async () => {
  globalThis.localStorage = createMockLocalStorage();
  const { settings } = await createSettingsStore((url, options = {}) => {
    if (options.method === "PUT") {
      return Promise.resolve(
        makeResponse({
          ok: false,
          status: 400,
          jsonData: { detail: { errors: [{ message: "Paths overlap" }] } },
        })
      );
    }
    return Promise.resolve(
      makeResponse({
        jsonData: { configured: false, inbox_path: null, cabinet_path: null },
      })
    );
  });

  settings.showSetupModal = true;
  settings.needsSetup = true;

  await settings.submitSetup();

  assert.equal(settings.showSetupModal, true);
  assert.equal(settings.needsSetup, true);
  assert.equal(settings.setupErrors.length > 0, true);
});

test("dismissSetup() hides modal and persists to localStorage", async () => {
  const storage = createMockLocalStorage();
  globalThis.localStorage = storage;

  const { settings } = await createSettingsStore(() =>
    Promise.resolve(
      makeResponse({
        jsonData: { configured: false, inbox_path: null, cabinet_path: null },
      })
    )
  );

  settings.showSetupModal = true;
  settings.needsSetup = true;

  settings.dismissSetup();

  assert.equal(settings.showSetupModal, false);
  assert.equal(settings.needsSetup, true);
  assert.equal(storage.getItem("dead-letter:setup-dismissed"), "1");
});

const LOAD_ERROR = Object.freeze({
  code: "settings_rejected",
  message: "Saved workflow settings nest Inbox and Cabinet inside each other. Choose separate folders again.",
});

test("load() stores load_error and opens setup even when previously dismissed", async () => {
  globalThis.localStorage = createMockLocalStorage({
    "dead-letter:setup-dismissed": "1",
  });

  const { settings } = await createSettingsStore(() =>
    Promise.resolve(
      makeResponse({
        jsonData: {
          configured: false,
          inbox_path: null,
          cabinet_path: null,
          load_error: { ...LOAD_ERROR },
        },
      })
    )
  );

  await settings.load();

  assert.equal(settings.configured, false);
  assert.deepEqual(settings.loadError, LOAD_ERROR);
  assert.equal(settings.needsSetup, true);
  assert.equal(settings.showSetupModal, true);

  settings.dismissSetup();
  assert.equal(settings.showSetupModal, false);
});

test("load() ignores a load_error without a string message", async () => {
  globalThis.localStorage = createMockLocalStorage({
    "dead-letter:setup-dismissed": "1",
  });

  const { settings } = await createSettingsStore(() =>
    Promise.resolve(
      makeResponse({
        jsonData: { configured: false, inbox_path: null, cabinet_path: null, load_error: { code: "x" } },
      })
    )
  );

  await settings.load();

  assert.equal(settings.loadError, null);
  assert.equal(settings.showSetupModal, false);
});

test("submitSetup() clears loadError after saving valid settings", async () => {
  globalThis.localStorage = createMockLocalStorage();
  let saved = false;
  const { settings } = await createSettingsStore((url, options = {}) => {
    if (options.method === "PUT") {
      saved = true;
      return Promise.resolve(
        makeResponse({ jsonData: { configured: true, inbox_path: "/tmp/Inbox", cabinet_path: "/tmp/Cabinet" } })
      );
    }
    return Promise.resolve(
      makeResponse({
        jsonData: saved
          ? { configured: true, inbox_path: "/tmp/Inbox", cabinet_path: "/tmp/Cabinet" }
          : { configured: false, inbox_path: null, cabinet_path: null, load_error: { ...LOAD_ERROR } },
      })
    );
  });

  await settings.load();
  assert.deepEqual(settings.loadError, LOAD_ERROR);

  settings.setupInboxPath = "/tmp/Inbox";
  settings.setupCabinetPath = "/tmp/Cabinet";
  await settings.submitSetup();

  assert.equal(settings.loadError, null);
  assert.equal(settings.configured, true);
  assert.equal(settings.showSetupModal, false);

  await settings.load();
  assert.equal(settings.loadError, null);
});

test("save() clears loadError and needsSetup after dismissing rejected setup dialog", async () => {
  globalThis.localStorage = createMockLocalStorage();
  const { settings } = await createSettingsStore((url, options = {}) => {
    if (options.method === "PUT") {
      return Promise.resolve(
        makeResponse({ jsonData: { configured: true, inbox_path: "/tmp/Inbox", cabinet_path: "/tmp/Cabinet" } })
      );
    }
    return Promise.resolve(
      makeResponse({
        jsonData: { configured: false, inbox_path: null, cabinet_path: null, load_error: { ...LOAD_ERROR } },
      })
    );
  });

  await settings.load();
  assert.equal(settings.needsSetup, true);
  assert.equal(settings.showSetupModal, true);

  settings.dismissSetup();
  assert.equal(settings.showSetupModal, false);
  assert.equal(settings.needsSetup, true);

  settings.form.inbox_path = "/tmp/Inbox";
  settings.form.cabinet_path = "/tmp/Cabinet";
  await settings.save();

  assert.equal(settings.configured, true);
  assert.equal(settings.loadError, null);
  assert.equal(settings.needsSetup, false);
  assert.equal(settings.showSetupModal, false);
});

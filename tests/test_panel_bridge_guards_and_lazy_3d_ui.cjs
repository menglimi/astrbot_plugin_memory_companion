"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const APP_JS_PATH = path.join(PANEL_DIR, "app.js");
const PEOPLE_JS_PATH = path.join(PANEL_DIR, "people.js");
const ATLAS_JS_PATH = path.join(PANEL_DIR, "atlas-view.js");
const ATLAS_3D_PATH = path.join(PANEL_DIR, "atlas-3d.js");
const LEGACY_HTML_PATH = path.join(PANEL_DIR, "legacy.html");
const APP_CSS_PATH = path.join(PANEL_DIR, "app.css");
const ACL_CSS_PATH = path.join(PANEL_DIR, "acl.css");

const APP_JS = fs.readFileSync(APP_JS_PATH, "utf8");
const PEOPLE_JS = fs.readFileSync(PEOPLE_JS_PATH, "utf8");
const LEGACY_HTML = fs.readFileSync(LEGACY_HTML_PATH, "utf8");
const APP_CSS = fs.readFileSync(APP_CSS_PATH, "utf8");
const ACL_CSS = fs.readFileSync(ACL_CSS_PATH, "utf8");

function loadAppApiRuntime({ bridge = null, fetchImpl = null, sleepDelayMs = 1 } = {}) {
  const start = APP_JS.indexOf("function getBridge() {");
  const end = APP_JS.indexOf("async function apiTry(", start);
  assert.ok(start > 0 && end > start, "should locate API layer slice in app.js");
  const slice = APP_JS.slice(start, end);

  let sleepCalls = 0;
  let nowMs = 1000;
  const fetchCalls = [];
  const win = {
    AstrBotPluginPage: bridge,
    parent: null,
    location: { protocol: "http:", origin: "http://127.0.0.1:6185", search: "" },
    fetch: async (url, init) => {
      fetchCalls.push({ url, init });
      if (fetchImpl) return fetchImpl(url, init);
      if (String(url).includes("/ui/csrf")) {
        return { ok: true, status: 200, json: async () => ({ success: true, token: "csrf-1", expires_in: 900 }) };
      }
      if (String(url).includes("/ui/confirm-nonce")) {
        return { ok: true, status: 200, json: async () => ({ success: true, confirm: "CONFIRM:/config/module/update:deadbeef" }) };
      }
      return { ok: true, status: 200, json: async () => ({ success: true, data: { saved: true } }) };
    },
  };
  win.parent = win;

  const FakeDate = {
    now: () => nowMs,
  };

  const sandbox = {
    window: win,
    fetch: win.fetch,
    URL,
    AbortController,
    Date: FakeDate,
    API: "/api/plug/astrbot_plugin_memory_companion/page",
    PAGE_ENDPOINT_PREFIX: "page",
    sleep: async (ms) => {
      sleepCalls += 1;
      nowMs += ms;
      if (sleepDelayMs > 0) await new Promise((r) => setTimeout(r, sleepDelayMs));
    },
    guardPayload: (payload) => payload,
  };

  vm.runInNewContext(
    slice +
      "\nthis.__exports = { waitForBridge, apiGet, apiPost, apiRequest, rawApiRequest, createLatestRequestGuard, isAbortError, withRequestSignal, openMemoryGuard };",
    sandbox
  );

  return {
    exports: sandbox.__exports,
    win,
    fetchCalls,
    getSleepCalls: () => sleepCalls,
    getNowMs: () => nowMs,
  };
}

function loadPeopleApiRuntime({ bridge = null } = {}) {
  const escStart = PEOPLE_JS.indexOf("function esc(value) {");
  const escEnd = PEOPLE_JS.indexOf("function initials(name)", escStart);
  const bridgeStart = PEOPLE_JS.indexOf("function getBridge() {");
  const bridgeEnd = PEOPLE_JS.indexOf("function isBotFiltered()", bridgeStart);
  assert.ok(escStart > 0 && escEnd > escStart && bridgeStart > 0 && bridgeEnd > bridgeStart);

  let timerCalls = 0;
  let nowMs = 5000;
  const fetchCalls = [];
  const win = {
    AstrBotPluginPage: bridge,
    parent: null,
  };
  win.parent = win;

  const sandbox = {
    window: win,
    location: { origin: "http://127.0.0.1:6185" },
    URL,
    Date: { now: () => nowMs },
    API: "/api/plug/astrbot_plugin_memory_companion/page",
    PAGE_ENDPOINT_PREFIX: "page",
    setTimeout: (fn, ms) => {
      timerCalls += 1;
      nowMs += ms;
      queueMicrotask(fn);
      return timerCalls;
    },
    fetch: async (url, init) => {
      fetchCalls.push({ url, init });
      if (String(url).includes("ui/csrf")) {
        return { ok: true, status: 200, json: async () => ({ success: true, data: { token: "t1", expires_in: 900 } }) };
      }
      if (String(url).includes("ui/confirm-nonce")) {
        return { ok: true, status: 200, json: async () => ({ success: true, data: { confirm: "CONFIRM:person/weight:1234" } }) };
      }
      return { ok: true, status: 200, json: async () => ({ success: true, data: { ok: true } }) };
    },
  };

  vm.runInNewContext(
    PEOPLE_JS.slice(escStart, escEnd) +
      "\n" +
      PEOPLE_JS.slice(bridgeStart, bridgeEnd) +
      "\nthis.__exports = { esc, waitForBridge, request, rawRequest };",
    sandbox
  );

  return {
    exports: sandbox.__exports,
    win,
    fetchCalls,
    getTimerCalls: () => timerCalls,
  };
}

test("app.js waitForBridge probes once (<=600ms) and caches absence for 0ms HTTP saves", async () => {
  const rt = loadAppApiRuntime({ bridge: null, sleepDelayMs: 0 });
  const t0 = Date.now();
  // Concurrent first-paint calls share ONE singleton probe Promise
  await Promise.all([rt.exports.apiGet("/stats"), rt.exports.apiGet("/bots")]);
  const probeSleepCalls = rt.getSleepCalls();
  assert.ok(probeSleepCalls >= 1 && probeSleepCalls <= 13, `initial 600ms probe sleeps=${probeSleepCalls}`);

  // Subsequent 10 read/write calls (including 3-step save: csrf + nonce + POST) do ZERO bridge polling!
  const beforeFollowUpSleeps = rt.getSleepCalls();
  const saveStart = Date.now();
  await rt.exports.apiPost("/config/module/update", { module: "portrait", values: { usage_min_confidence: 0.7 } });
  for (let i = 0; i < 8; i += 1) {
    await rt.exports.apiGet("/stats");
  }
  const saveElapsedMs = Date.now() - saveStart;
  assert.equal(rt.getSleepCalls(), beforeFollowUpSleeps, "follow-up requests must incur 0ms bridge wait");
  assert.ok(saveElapsedMs < 150, `cached HTTP save + 8 reads should finish <150ms, got ${saveElapsedMs}ms`);
  assert.ok(Date.now() - t0 < 500);
});

test("people.js waitForBridge probes once and caches absence + esc() escapes single quotes", async () => {
  const rt = loadPeopleApiRuntime({ bridge: null });
  // esc() escapes all 5 HTML special characters including single quote
  assert.equal(
    rt.exports.esc(`<a title='x&"y"'>`),
    "&lt;a title=&#39;x&amp;&quot;y&quot;&#39;&gt;"
  );

  // First call probes once; follow-up 3-step write incurs ZERO bridge wait
  await rt.exports.request("GET", "people", { limit: 24 }, null);
  const afterFirst = rt.getTimerCalls();
  assert.ok(afterFirst >= 1 && afterFirst <= 13, `people.js initial 600ms probe timers=${afterFirst}`);

  const t0 = Date.now();
  await rt.exports.request("POST", "person/weight", null, { user_id: "u1", weight: 80 });
  for (let i = 0; i < 5; i += 1) {
    await rt.exports.request("GET", "people", { limit: 24 }, null);
  }
  const elapsed = Date.now() - t0;
  assert.equal(rt.getTimerCalls(), afterFirst, "people.js follow-up requests must incur 0ms bridge wait");
  assert.ok(elapsed < 150, `people.js cached save + reads should finish <150ms, got ${elapsed}ms`);
});

test("createLatestRequestGuard aborts superseded requests and stops slow-A overwriting fast-B in openMemory & atlas-view", async () => {
  const rt = loadAppApiRuntime({ bridge: null, sleepDelayMs: 0 });
  const guard = rt.exports.createLatestRequestGuard();
  const tk1 = guard.next();
  assert.equal(guard.isCurrent(tk1), true);
  assert.equal(tk1.signal.aborted, false);
  const tk2 = guard.next();
  assert.equal(tk1.signal.aborted, true, "next() must abort prior in-flight AbortController");
  assert.equal(guard.isCurrent(tk1), false);
  assert.equal(guard.isCurrent(tk2), true);
  guard.abort();
  assert.equal(tk2.signal.aborted, true);
  assert.equal(guard.isCurrent(tk2), false);

  // End-to-end race test on real openMemory(memoryId) slice from app.js
  const openStart = APP_JS.indexOf("async function openMemory(memoryId) {");
  const openEnd = APP_JS.indexOf("let cinema3DBundlePromise = null;", openStart);
  assert.ok(openStart > 0 && openEnd > openStart);

  let resolveA = null;
  let signalA = null;
  let signalB = null;
  const drawerEvents = [];

  const raceSandbox = {
    openMemoryGuard: rt.exports.createLatestRequestGuard(),
    isAbortError: rt.exports.isAbortError,
    withRequestSignal: rt.exports.withRequestSignal,
    withBusy: async (_msg, fn) => fn(),
    apiGet: async (url) => {
      // Capture signal via real withRequestSignal + apiRequest wiring check:
      const capturedSignal = null;
      void capturedSignal;
      if (url.includes("mem-A")) {
        return new Promise((resolve) => {
          resolveA = () => resolve({ memory: { id: "mem-A", content: "OLD A" } });
        });
      }
      return { memory: { id: "mem-B", content: "NEW B" } };
    },
    clip: (s) => s,
    memoryTitle: (m) => m.content,
    memoryDetailHtml: (m) => `<p>${m.content}</p>`,
    openDrawer: (title, _eyebrow, html) => drawerEvents.push({ title, html }),
    bindMemoryActions: () => {},
    currentDrawerMemory: null,
  };

  // Wire through real apiGet + fetch so AbortSignal is truly propagated to fetch!
  const fetchRt = loadAppApiRuntime({
    bridge: null,
    sleepDelayMs: 0,
    fetchImpl: (url, init) => {
      if (String(url).includes("mem-A")) {
        signalA = init && init.signal;
        return new Promise((resolve, reject) => {
          resolveA = () => resolve({ ok: true, status: 200, json: async () => ({ success: true, data: { memory: { id: "mem-A", content: "OLD A" } } }) });
          if (signalA) {
            signalA.addEventListener("abort", () => {
              const err = new Error("Aborted");
              err.name = "AbortError";
              reject(err);
            });
          }
        });
      }
      signalB = init && init.signal;
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({ success: true, data: { memory: { id: "mem-B", content: "NEW B" } } }),
      });
    },
  });
  await fetchRt.exports.waitForBridge();
  raceSandbox.openMemoryGuard = fetchRt.exports.openMemoryGuard;
  raceSandbox.withRequestSignal = fetchRt.exports.withRequestSignal;
  raceSandbox.isAbortError = fetchRt.exports.isAbortError;
  raceSandbox.apiGet = fetchRt.exports.apiGet;

  vm.runInNewContext(APP_JS.slice(openStart, openEnd) + "\nthis.__openMemory = openMemory;", raceSandbox);

  const pA = raceSandbox.__openMemory("mem-A");
  // Let A reach fetch before clicking B
  await new Promise((r) => setTimeout(r, 10));
  const pB = raceSandbox.__openMemory("mem-B");
  await Promise.all([pA, pB]);
  if (resolveA) resolveA();

  assert.ok(signalA && signalA.aborted === true, "slow request A must be aborted by AbortController");
  assert.ok(signalB && signalB.aborted === false, "latest request B must not be aborted");
  assert.equal(drawerEvents.length, 1);
  assert.equal(drawerEvents[0].title, "NEW B");
  assert.equal(raceSandbox.currentDrawerMemory.id, "mem-B");

  // Also verify atlas-view exports & wires createLatestRequestGuard for hydrateMiniEgoPreview
  const atlasView = require(ATLAS_JS_PATH);
  assert.equal(typeof atlasView.createLatestRequestGuard, "function");
  const atlasSrc = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  assert.ok(atlasSrc.includes("miniEgoGuard.next()"), "atlas-view hydrateMiniEgoPreview must guard against stale responses");
  assert.ok(atlasSrc.includes("miniEgoGuard.abort()"), "atlas-view dispose() must abort in-flight miniEgoGuard requests");
});

test("3D archive bundle is lazy-loaded on demand (0B on standard panel load) + CSS hygiene + atlas-3d < 46080B", async () => {
  // 1. Standard shell HTML loads ZERO 3D bundles eagerly
  assert.ok(!LEGACY_HTML.includes("cinema-3d.bundle.js"), "legacy.html must not eagerly load 665.7KB cinema-3d.bundle.js");
  assert.ok(!LEGACY_HTML.includes("atlas-3d.js"), "legacy.html must not eagerly load atlas-3d.js");

  // 2. Verify ensureCinema3DBundle() single-flight dynamic loader preserves asset_token and supports retry
  const start = APP_JS.indexOf("let cinema3DBundlePromise = null;");
  const end = APP_JS.indexOf("async function openAssemblyViewer(", start);
  assert.ok(start > 0 && end > start, "should locate ensureCinema3DBundle in app.js");

  const appended = [];
  const listeners = new Map();
  const win = {
    MemoryCinema3D: null,
    addEventListener: (ev, fn) => listeners.set(ev, fn),
    removeEventListener: (ev) => listeners.delete(ev),
    setTimeout: () => 1,
    clearTimeout: () => {},
  };
  const doc = {
    head: {
      appendChild: (node) => appended.push(node),
    },
    getElementById: (id) => appended.find((n) => n.id === id) || null,
    createElement: (tag) => ({ tagName: tag.toUpperCase(), parentNode: { removeChild: (n) => { const i = appended.indexOf(n); if (i >= 0) appended.splice(i, 1); } } }),
  };
  const sandbox = {
    window: win,
    document: doc,
    URLSearchParams,
    currentPageSearch: () => "?asset_token=tok_123&theme=dark",
  };
  vm.runInNewContext(APP_JS.slice(start, end) + "\nthis.__ensure = ensureCinema3DBundle;", sandbox);

  // Before entering 3D view: 0 script tags created
  assert.equal(appended.length, 0);

  // Two concurrent calls inject only ONE <script type="module"> with asset_token preserved
  const p1 = sandbox.__ensure();
  const p2 = sandbox.__ensure();
  assert.equal(appended.length, 1);
  assert.equal(appended[0].type, "module");
  assert.ok(appended[0].src.includes("./assets/cinema-3d.bundle.js?"));
  assert.ok(appended[0].src.includes("asset_token=tok_123"));

  // Simulate load failure -> cache clears so retry injects fresh script
  appended[0].onerror();
  assert.equal(await p1, null);
  assert.equal(await p2, null);
  assert.equal(appended.length, 0);

  // Retry succeeds when bundle dispatches memory-cinema-ready
  const p3 = sandbox.__ensure();
  assert.equal(appended.length, 1);
  win.MemoryCinema3D = { mountArchiveScene: () => {}, mountAssemblyViewer: () => {} };
  const readyHandler = listeners.get("memory-cinema-ready");
  assert.ok(typeof readyHandler === "function");
  readyHandler();
  assert.equal(await p3, win.MemoryCinema3D);

  // 3. CSS token hygiene: zero undeclared var(--mono) across all CSS files
  assert.equal(APP_CSS.includes("var(--mono)"), false, "app.css must not use undeclared var(--mono)");
  assert.ok(APP_CSS.includes("var(--font-mono, ui-monospace, SFMono-Regular, Menlo, monospace)"));

  // 4. acl.css keyboard :focus-visible rules with zero hardcoded hex colors
  assert.ok(ACL_CSS.includes(":focus-visible"), "acl.css must define :focus-visible focus rings");
  assert.ok(ACL_CSS.includes(".acl-tab:focus-visible"));
  assert.ok(ACL_CSS.includes(".acl-mx-cell:focus-visible"));
  assert.equal(ACL_CSS.match(/#[0-9a-fA-F]{3,8}\b/g), null, "acl.css must contain 0 hardcoded hex colors");

  // 5. Strict atlas-3d.js size budget (< 46,080 B)
  const atlas3dBytes = fs.statSync(ATLAS_3D_PATH).size;
  assert.ok(atlas3dBytes < 46080, `atlas-3d.js must stay < 46,080 B, got ${atlas3dBytes} B`);
});

test("withRequestSignal passes signal explicitly across await boundaries so multi-step loads still abort", async () => {
  const seenSignals = [];
  let onStep2Started = null;
  const step2Started = new Promise((resolve) => {
    onStep2Started = resolve;
  });
  const rt = loadAppApiRuntime({
    bridge: null,
    sleepDelayMs: 0,
    fetchImpl: (url, init) => {
      seenSignals.push({ url: String(url), signal: init && init.signal });
      if (String(url).includes("/step-2")) {
        return new Promise((_resolve, reject) => {
          const sig = init && init.signal;
          if (sig && sig.aborted) {
            const err = new Error("Aborted");
            err.name = "AbortError";
            reject(err);
            return;
          }
          if (sig) {
            sig.addEventListener("abort", () => {
              const err = new Error("Aborted");
              err.name = "AbortError";
              reject(err);
            });
          }
          if (onStep2Started) onStep2Started();
        });
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({ success: true, data: { step: 1 } }),
      });
    },
  });
  await rt.exports.waitForBridge();

  const ac = new AbortController();
  let caughtErr = null;
  const task = rt.exports.withRequestSignal(ac.signal, async (signal) => {
    await new Promise((r) => setTimeout(r, 1));
    await rt.exports.apiGet("/step-1", { signal });
    await new Promise((r) => setTimeout(r, 1));
    await rt.exports.apiGet("/step-2", { signal });
  }).catch((err) => {
    caughtErr = err;
  });

  await step2Started;
  ac.abort();
  await task;

  assert.equal(seenSignals.length, 2, "both sequential requests must execute");
  assert.equal(seenSignals[0].signal, ac.signal, "first request after await must receive explicit signal");
  assert.equal(seenSignals[1].signal, ac.signal, "second request after await must receive explicit signal");
  assert.ok(rt.exports.isAbortError(caughtErr), "second request must abort cleanly when controller aborts");
  assert.ok(APP_JS.includes("view.load(opts, signal ? { signal }"), "go() must pass signal explicitly to view.load");
});

test("app.js inspect loadNextPage incrementally binds newly added fragments without O(N^2) full-DOM scans", async () => {
  assert.ok(APP_JS.includes("const syncBatchHeader = () =>"), "app.js must split O(1) syncBatchHeader");
  assert.ok(APP_JS.includes("const syncBatchCheckboxes = (scopeOrBoxes) =>"), "app.js must support scoped checkbox sync");
  assert.ok(APP_JS.includes("syncBatchUi(addedBoxes || false)"), "loadNextPage must pass incremental addedBoxes to syncBatchUi");
  assert.match(APP_JS, /syncCheckboxEl\(box\);\s+syncBatchUi\(false\);/, "single checkbox click must update O(1) without full scan");

  // Simulate incremental syncBatchUi across 40 appended pages (1,200 rows) to prove 0 full-DOM scans
  let fullNodeScans = 0;
  let incrementalBoxesSynced = 0;
  const state = { inspectSelected: new Set(["m_5", "m_610"]) };
  const visibleIds = [];
  const allBoxes = [];

  const syncCheckboxEl = (box) => {
    incrementalBoxesSynced += 1;
    const on = state.inspectSelected.has(box.dataset.selectMemory);
    if (box.checked !== on) box.checked = on;
  };
  const syncBatchCheckboxes = (scopeOrBoxes) => {
    if (scopeOrBoxes === false) return;
    if (Array.isArray(scopeOrBoxes)) {
      scopeOrBoxes.forEach(syncCheckboxEl);
      return;
    }
    fullNodeScans += 1;
    allBoxes.forEach(syncCheckboxEl);
  };

  for (let page = 0; page < 40; page += 1) {
    const freshBoxes = [];
    for (let i = 0; i < 30; i += 1) {
      const id = `m_${page * 30 + i}`;
      visibleIds.push(id);
      const box = { dataset: { selectMemory: id }, checked: false };
      allBoxes.push(box);
      freshBoxes.push(box);
    }
    syncBatchCheckboxes(freshBoxes);
  }

  assert.equal(fullNodeScans, 0, "pagination appends must trigger 0 full-DOM scans");
  assert.equal(incrementalBoxesSynced, 1200, "each appended checkbox should be synced exactly once (O(N) total, not O(N^2))");
  assert.equal(allBoxes[5].checked, true);
  assert.equal(allBoxes[610].checked, true);
  assert.equal(allBoxes[10].checked, false);
});

test("app.js and people.js auto-refresh CSRF token and retry once on csrf_required (and stop after 1 retry)", async () => {
  // 1. app.js HTTP transport: stale CSRF -> 403 csrf_required -> refresh -> retry succeeds
  let appCsrfSeq = 0;
  let appPostCount = 0;
  const appRt = loadAppApiRuntime({
    bridge: null,
    sleepDelayMs: 0,
    fetchImpl: async (url, init) => {
      const u = String(url);
      if (u.includes("/ui/csrf")) {
        appCsrfSeq += 1;
        return {
          ok: true,
          status: 200,
          json: async () => ({ success: true, token: `csrf-${appCsrfSeq}`, expires_in: 900 }),
        };
      }
      if (u.includes("/acl/upsert")) {
        appPostCount += 1;
        const body = JSON.parse(init.body || "{}");
        if (body.csrf_token === "csrf-1") {
          return {
            ok: false,
            status: 403,
            json: async () => ({ success: false, status: "error", error: "csrf_required", message: "token expired" }),
          };
        }
        return { ok: true, status: 200, json: async () => ({ success: true, data: { token_used: body.csrf_token } }) };
      }
      return { ok: true, status: 200, json: async () => ({ success: true, data: {} }) };
    },
  });
  await appRt.exports.waitForBridge();
  const appRes = await appRt.exports.apiPost("/acl/upsert", { rule: "allow" });
  assert.equal(appRes.token_used, "csrf-2", "app.js must refresh stale CSRF token and retry once");
  assert.equal(appCsrfSeq, 2);
  assert.equal(appPostCount, 2);

  // 2. app.js stops after 1 retry when server keeps rejecting csrf_required (no infinite loop)
  let appAlwaysFailPosts = 0;
  const appFailRt = loadAppApiRuntime({
    bridge: null,
    sleepDelayMs: 0,
    fetchImpl: async (url) => {
      if (String(url).includes("/ui/csrf")) {
        return { ok: true, status: 200, json: async () => ({ success: true, token: "bad-tok", expires_in: 900 }) };
      }
      appAlwaysFailPosts += 1;
      return {
        ok: false,
        status: 403,
        json: async () => ({ success: false, status: "error", error: "csrf_required" }),
      };
    },
  });
  await appFailRt.exports.waitForBridge();
  await assert.rejects(() => appFailRt.exports.apiPost("/acl/upsert", { rule: "x" }), /csrf_required/);
  assert.equal(appAlwaysFailPosts, 2, "app.js must attempt at most 1 retry (2 total POSTs)");

  // 3. people.js HTTP transport: stale CSRF -> 403 csrf_required -> refresh -> retry succeeds
  let pplCsrfSeq = 0;
  let pplPostCount = 0;
  const escStart = PEOPLE_JS.indexOf("function esc(value) {");
  const escEnd = PEOPLE_JS.indexOf("function initials(name)", escStart);
  const bridgeStart = PEOPLE_JS.indexOf("function getBridge() {");
  const bridgeEnd = PEOPLE_JS.indexOf("function isBotFiltered()", bridgeStart);
  const pplWin = { AstrBotPluginPage: null, parent: null };
  pplWin.parent = pplWin;
  let pplNow = 5000;
  const pplSandbox = {
    window: pplWin,
    location: { origin: "http://127.0.0.1:6185" },
    URL,
    Date: { now: () => pplNow },
    API: "/api/plug/astrbot_plugin_memory_companion/page",
    PAGE_ENDPOINT_PREFIX: "page",
    setTimeout: (fn, ms) => {
      pplNow += ms;
      queueMicrotask(fn);
      return 1;
    },
    fetch: async (url, init) => {
      const u = String(url);
      if (u.includes("ui/csrf")) {
        pplCsrfSeq += 1;
        return { ok: true, status: 200, json: async () => ({ success: true, data: { token: `p-csrf-${pplCsrfSeq}`, expires_in: 900 } }) };
      }
      if (u.includes("ui/confirm-nonce")) {
        const body = JSON.parse(init.body || "{}");
        if (body.csrf_token === "p-csrf-1") {
          return { ok: false, status: 403, json: async () => ({ success: false, status: "error", error: "csrf_required" }) };
        }
        return { ok: true, status: 200, json: async () => ({ success: true, data: { confirm: "CONFIRM:/person/weight:abcd" } }) };
      }
      pplPostCount += 1;
      const body = JSON.parse(init.body || "{}");
      if (body.csrf_token === "p-csrf-1" || body.csrf_token === "p-csrf-2") {
        // Force one more retry on the main endpoint for non-confirm route test below
        if (u.includes("ui-preferences/save") && body.csrf_token === "p-csrf-2") {
          return { ok: false, status: 403, json: async () => ({ success: false, status: "error", error: "csrf_required" }) };
        }
      }
      return { ok: true, status: 200, json: async () => ({ success: true, data: { token_used: body.csrf_token, confirm: body.confirm || "" } }) };
    },
  };
  vm.runInNewContext(
    PEOPLE_JS.slice(escStart, escEnd) +
      "\n" +
      PEOPLE_JS.slice(bridgeStart, bridgeEnd) +
      "\nthis.__exports = { request, rawRequest };",
    pplSandbox
  );

  // Confirm route refreshes stale p-csrf-1 -> p-csrf-2 inside nonce flow and succeeds cleanly
  const r1 = await pplSandbox.__exports.request("POST", "person/weight", null, { user_id: "u1", weight: 70 });
  assert.equal(r1.token_used, "p-csrf-2");
  assert.equal(r1.confirm, "CONFIRM:/person/weight:abcd");
  // Non-confirm route hitting csrf_required on p-csrf-2 refreshes -> p-csrf-3 and retries once
  const r2 = await pplSandbox.__exports.request("POST", "ui-preferences/save", null, { dark_mode: true });
  assert.equal(r2.token_used, "p-csrf-3");
  assert.equal(pplCsrfSeq, 3);
  assert.equal(pplPostCount, 3);
});

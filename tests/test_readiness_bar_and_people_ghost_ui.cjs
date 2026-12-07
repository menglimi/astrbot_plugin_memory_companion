"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const APP_JS = fs.readFileSync(path.join(PANEL_DIR, "app.js"), "utf8");
const APP_CSS = fs.readFileSync(path.join(PANEL_DIR, "app.css"), "utf8");
const PEOPLE_JS = fs.readFileSync(path.join(PANEL_DIR, "people.js"), "utf8");
const SEARCH_JS = fs.readFileSync(path.join(PANEL_DIR, "search-engine.js"), "utf8");
const TOUR_JS = fs.readFileSync(path.join(PANEL_DIR, "companion-tour.js"), "utf8");
const SCHEMA = JSON.parse(fs.readFileSync(path.join(ROOT, "_conf_schema.json"), "utf8"));
const engine = require(path.join(PANEL_DIR, "search-engine.js"));

function makeFakeElement(id = "") {
  const listeners = {};
  const attrs = {};
  const classes = new Set();
  return {
    id,
    hidden: false,
    disabled: false,
    textContent: "",
    innerHTML: "",
    value: "",
    dataset: {},
    attrs,
    style: {},
    classList: {
      add(...names) { names.forEach((n) => classes.add(n)); },
      remove(...names) { names.forEach((n) => classes.delete(n)); },
      toggle(name, force) {
        if (force === undefined) {
          if (classes.has(name)) { classes.delete(name); return false; }
          classes.add(name); return true;
        }
        if (force) classes.add(name); else classes.delete(name);
        return Boolean(force);
      },
      contains(name) { return classes.has(name); },
    },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    dispatch(type, evt) {
      const list = listeners[type] || [];
      return Promise.all(list.map((fn) => fn(evt || {})));
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k]; },
    scrollIntoView() { this.scrolled = true; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
}

function loadReadinessHelpers({ throwingStorage = false, initialDismissed = false } = {}) {
  const storageMap = new Map();
  const posts = [];
  const toasts = [];
  const goCalls = [];
  const tourCalls = [];

  const bar = makeFakeElement("mcReadinessBar");
  bar.hidden = initialDismissed;
  if (initialDismissed) bar.classList.add("is-dismissed");
  bar.classList.add("is-collapsed");
  const toggleBtn = makeFakeElement("mcReadinessToggle");
  const badge = makeFakeElement("studioReadinessStateBadge");
  const studioToggleBtn = makeFakeElement("studioReadinessToggleBtn");
  const studioRestartBtn = makeFakeElement("studioRestartTourBtn");

  const byId = {
    "#mcReadinessBar": bar,
    "#mcReadinessToggle": toggleBtn,
    "#studioReadinessStateBadge": badge,
    "#studioReadinessToggleBtn": studioToggleBtn,
    "#studioRestartTourBtn": studioRestartBtn,
  };

  const doc = {
    documentElement: { dataset: {} },
    querySelector(sel) { return byId[sel] || null; },
    querySelectorAll() { return []; },
    getElementById(id) { return byId["#" + id] || null; },
  };

  const win = {
    addEventListener() {},
    setTimeout(fn) { fn(); return 1; },
    clearTimeout() {},
    matchMedia() { return { matches: true }; },
    CompanionTour: {
      setSeenState(val) { tourCalls.push({ kind: "setSeenState", val }); },
      start(_steps, opts) {
        tourCalls.push({ kind: "start", barHiddenDuringStart: bar.hidden, barCollapsedDuringStart: bar.classList.contains("is-collapsed") });
        if (opts && typeof opts.onFinish === "function") opts.onFinish(true);
        return true;
      },
    },
  };
  if (throwingStorage) {
    Object.defineProperty(win, "localStorage", {
      get() { throw new Error("SecurityError: storage blocked in sandboxed iframe"); },
    });
  } else {
    win.localStorage = {
      getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
      setItem: (k, v) => storageMap.set(k, String(v)),
      removeItem: (k) => storageMap.delete(k),
    };
  }

  const startConsts = APP_JS.indexOf("const READINESS_DISMISSED_KEY");
  const endStorage = APP_JS.indexOf("/* ------------------------------------------------------------", startConsts);
  const startHelpers = APP_JS.indexOf("function syncAppearanceReadinessControls(");
  const endHelpers = APP_JS.indexOf("function downloadTextFile(", startHelpers);
  const startStudio = APP_JS.indexOf("function renderAppearanceStudioSection(");
  const endStudio = APP_JS.indexOf("function buildAppearanceExportBundle(", startStudio);
  assert.ok(startConsts > 0 && endStorage > startConsts);
  assert.ok(startHelpers > 0 && endHelpers > startHelpers);
  assert.ok(startStudio > 0 && endStudio > startStudio);

  const state = {
    view: "overview",
    density: "comfortable",
    customCss: "",
    readinessBarDismissed: initialDismissed,
    tourSeen: false,
    pendingViewFocus: null,
  };

  const ctx = vm.createContext({
    window: win,
    document: doc,
    state,
    $: (sel, root) => (root && typeof root.querySelector === "function" ? root.querySelector(sel) : doc.querySelector(sel)),
    $$: () => [],
    esc: (v) => String(v ?? ""),
    compact: (v) => String(v ?? "").trim(),
    fmtInt: (v) => String(v ?? 0),
    STUDIO_PALETTE_LIST: [{ key: "yuebai", name: "月白" }],
    prefersReducedMotion: () => true,
    toast: (msg, tone) => toasts.push({ msg, tone }),
    apiPost: async (endpoint, body) => { posts.push({ endpoint, body }); return { ok: true }; },
    go: async (viewId, opts) => { goCalls.push({ viewId, opts }); state.view = viewId; },
    Promise,
    Object,
    Boolean,
    String,
  });

  vm.runInContext(
    APP_JS.slice(startConsts, endStorage) +
      "\n" +
      APP_JS.slice(startHelpers, endHelpers) +
      "\n" +
      APP_JS.slice(startStudio, endStudio) +
      "\nthis.__exports = { safeStorageGet, safeStorageSet, syncAppearanceReadinessControls, applyReadinessBarDismissed, applyTourSeen, launchOverviewTour, applyPendingOverviewFocus, renderAppearanceStudioSection };",
    ctx
  );

  return { exports: ctx.__exports, state, bar, toggleBtn, badge, studioToggleBtn, posts, toasts, goCalls, tourCalls, storageMap };
}

test("readiness banner dismiss & restore persists to /ui-preferences/save and survives blocked localStorage", async () => {
  const rt = loadReadinessHelpers({ throwingStorage: true, initialDismissed: false });

  await rt.exports.applyReadinessBarDismissed(true, { persist: true });
  assert.equal(rt.state.readinessBarDismissed, true);
  assert.equal(rt.bar.hidden, true);
  assert.ok(rt.bar.classList.contains("is-dismissed"));
  assert.equal(rt.badge.textContent, "当前状态：已隐藏");
  assert.equal(rt.studioToggleBtn.textContent, "恢复总览就绪状态条");
  assert.deepEqual(JSON.parse(JSON.stringify(rt.posts[0])), {
    endpoint: "/ui-preferences/save",
    body: { readiness_bar_dismissed: true },
  });

  // Restore via Ctrl+K focus helper expands & restores state cleanly
  rt.state.pendingViewFocus = { viewId: "overview", target: "mcReadinessBar" };
  const handled = rt.exports.applyPendingOverviewFocus(null);
  assert.equal(handled, true);
  assert.equal(rt.state.readinessBarDismissed, false);
  assert.equal(rt.bar.hidden, false);
  assert.equal(rt.bar.classList.contains("is-collapsed"), false);
  assert.equal(rt.toggleBtn.textContent, "收起");
  assert.deepEqual(JSON.parse(JSON.stringify(rt.posts[1])), {
    endpoint: "/ui-preferences/save",
    body: { readiness_bar_dismissed: false },
  });
});

test("launching tour while readiness banner is dismissed temporarily reveals it, syncs tour_seen, and re-hides on finish", async () => {
  const rt = loadReadinessHelpers({ throwingStorage: true, initialDismissed: true });
  await rt.exports.launchOverviewTour();

  const startCall = rt.tourCalls.find((c) => c.kind === "start");
  assert.ok(startCall, "CompanionTour.start must be invoked");
  assert.equal(startCall.barHiddenDuringStart, false, "banner must temporarily reveal during tour");
  assert.equal(startCall.barCollapsedDuringStart, false, "banner must expand during tour");
  assert.equal(rt.bar.hidden, true, "banner must re-hide after tour finishes when user dismissed it");
  assert.equal(rt.state.tourSeen, true);
  assert.ok(
    rt.posts.some((p) => p.endpoint === "/ui-preferences/save" && p.body.tour_seen === true),
    "tour completion must persist tour_seen: true to server"
  );
});

test("appearance studio renders readiness & tour restore section reflecting dismissed state", () => {
  const hiddenRt = loadReadinessHelpers({ initialDismissed: true });
  const hiddenHtml = hiddenRt.exports.renderAppearanceStudioSection({ theme: "月白" }, {});
  assert.ok(hiddenHtml.includes("状态条与界面导览"));
  assert.ok(hiddenHtml.includes('id="studioReadinessToggleBtn"'));
  assert.ok(hiddenHtml.includes("恢复总览就绪状态条"));
  assert.ok(hiddenHtml.includes("重新开启 30 秒界面导览"));
  assert.ok(hiddenHtml.includes("当前状态：已隐藏"));

  const visibleRt = loadReadinessHelpers({ initialDismissed: false });
  const visibleHtml = visibleRt.exports.renderAppearanceStudioSection({ theme: "月白" }, {});
  assert.ok(visibleHtml.includes("隐藏总览就绪状态条"));
  assert.ok(visibleHtml.includes("当前状态：显示中"));
});

test("Ctrl+K search index discovers restore-banner and restart-tour aliases", () => {
  const built = engine.buildUnifiedSearchCatalog({ schema: SCHEMA });
  const idx = engine.prepare(built.catalog, {
    getTitle: (it) => it.title,
    getDesc: (it) => it.desc,
    getKey: (it) => it.key,
    getGroup: (it) => it.group,
    getAliases: (it) => it.aliases,
    getPriority: (it) => it.priority,
  });

  for (const [query, pattern] of [
    ["恢复状态条", /overview\.readiness/i],
    ["显示就绪状态条", /overview\.readiness/i],
    ["隐藏状态条", /overview\.readiness/i],
    ["重新开启导览", /overview\.(tour|readiness)/i],
    ["重新开启 30 秒界面导览", /overview\.tour/i],
    ["界面导览", /overview\.(tour|readiness)/i],
  ]) {
    const hits = engine.search(idx, query, { limit: 5 });
    assert.ok(hits.length > 0, `query「${query}」must return hits`);
    const top3 = hits.slice(0, 3).map((h) => h.item.key);
    assert.ok(
      top3.some((k) => pattern.test(k)),
      `query「${query}」top-3 expected ${pattern}, got: ${top3.join(", ")}`
    );
  }
});

test("CompanionTour syncs tour_seen via server callback and never throws in sandboxed iframe", () => {
  const persisted = [];
  const sandboxRoot = {};
  Object.defineProperty(sandboxRoot, "localStorage", {
    get() { throw new Error("SecurityError: blocked"); },
  });
  const ctx = vm.createContext({ window: sandboxRoot, globalThis: sandboxRoot, module: { exports: {} } });
  vm.runInContext(TOUR_JS, ctx);
  const tour = sandboxRoot.CompanionTour;
  assert.equal(typeof tour.configure, "function");
  assert.equal(tour.hasSeen(), false);

  tour.configure({
    initialSeen: false,
    persistSeen: (seen) => { persisted.push(seen); return Promise.resolve(); },
  });
  tour.markSeen();
  assert.equal(tour.hasSeen(), true);
  assert.deepEqual(persisted, [true]);

  tour.configure({ initialSeen: false });
  assert.equal(tour.hasSeen(), false);
});

test("people.js hides empty 0-person legacy buckets and reports pruned ghost rows in preview & toast", async () => {
  assert.ok(!PEOPLE_JS.includes("localStorage"), "people.js must never touch localStorage");
  assert.ok(!SEARCH_JS.includes("localStorage"), "search-engine.js must never touch localStorage");

  const nodes = {};
  const makeNode = (id) => {
    const listeners = {};
    return {
      id,
      hidden: false,
      disabled: false,
      innerHTML: "",
      textContent: "",
      value: "",
      attrs: {},
      classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
      addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
      dispatch(type, evt) { return Promise.all((listeners[type] || []).map((fn) => fn(evt || {}))); },
      setAttribute(k, v) { this.attrs[k] = String(v); },
      getAttribute(k) { return this.attrs[k]; },
      querySelector(sel) {
        if (sel === "#mergeLegacyBotsBtn") return nodes._mergeBtn || (nodes._mergeBtn = makeNode("mergeLegacyBotsBtn"));
        return null;
      },
      querySelectorAll() { return []; },
      focus() {},
    };
  };

  let lastConfirm = null;
  let lastToast = "";
  const postCalls = [];
  const bridge = {
    onContext() { return () => {}; },
    apiGet(endpoint) {
      if (endpoint === "page/people") {
        return Promise.resolve({
          success: true,
          data: {
            items: [
              { user_id: "u1", display_name: "测试联系人", bot_id: "bot-main", bot_ids: ["bot-main"], platform: "qq", platforms: ["qq"], weight: 75, band: "important", band_label: "重要的人", memory_count: 10, imprint_count: 1, top: [] },
            ],
            bots: [
              { bot_id: "bot-main", filter_value: "bot-main", label: "主角色（bot-main）", legacy: false, people: 1 },
              { bot_id: "", filter_value: "__empty__", label: "未归属历史记录（空来源）", legacy: true, people: 0 },
              { bot_id: "self", filter_value: "self", label: "旧版默认来源（self）", legacy: true, people: 1 },
            ],
            total: 1,
          },
        });
      }
      if (endpoint === "page/ui-preferences") return Promise.resolve({ success: true, data: {} });
      if (endpoint === "page/maintenance/summary_status") return Promise.resolve({ success: true, data: { status: null } });
      return Promise.resolve({ success: true, data: {} });
    },
    apiPost(endpoint, body) {
      postCalls.push({ endpoint, body });
      if (endpoint === "page/people/merge-legacy-bots" && body.dry_run) {
        return Promise.resolve({
          success: true,
          data: {
            dry_run: true,
            affected_weight_rows: 2,
            affected_people: 2,
            affected_memories: 1,
            pruned_ghost_rows: 1,
          },
        });
      }
      if (endpoint === "page/people/merge-legacy-bots" && !body.dry_run) {
        return Promise.resolve({
          success: true,
          data: {
            dry_run: false,
            moved_weight_rows: 1,
            merged_weight_rows: 0,
            pruned_ghost_rows: 1,
            updated_memories: 1,
          },
        });
      }
      return Promise.resolve({ success: true, data: {} });
    },
  };

  const ctx = vm.createContext({
    location: { search: "", origin: "null" },
    URLSearchParams,
    setTimeout,
    clearTimeout,
    document: {
      documentElement: { dataset: {} },
      getElementById(id) { return nodes[id] || (nodes[id] = makeNode(id)); },
      querySelector() { return null; },
      querySelectorAll() { return []; },
      addEventListener() {},
    },
    window: { AstrBotPluginPage: bridge, addEventListener() {} },
  });
  vm.runInContext(
    PEOPLE_JS +
      "\nthis.__setHooks = (confirmFn, toastFn) => { confirmPersonAction = confirmFn; toast = toastFn; };" +
      "\nthis.__runMerge = () => mergeLegacyBots(null);",
    ctx
  );
  await new Promise((r) => setTimeout(r, 40));

  // Empty 0-person legacy bucket must NOT appear in dropdown or summary
  assert.ok(!nodes.botFilter.innerHTML.includes("未归属历史记录（空来源）"));
  assert.ok(nodes.botFilter.innerHTML.includes("旧版默认来源（self）（1 人）"));
  assert.ok(!nodes.summary.innerHTML.includes("未归属历史记录（空来源）"));
  assert.ok(nodes.summary.innerHTML.includes("mergeLegacyBotsBtn"));

  ctx.__setHooks(
    async (title, message) => { lastConfirm = { title, message }; return true; },
    (msg) => { lastToast = msg; }
  );
  await ctx.__runMerge();

  assert.ok(lastConfirm && lastConfirm.message.includes("清理 1 条无记忆空分量记录"));
  assert.ok(lastToast.includes("清理 1 条空分量记录"));
  assert.equal(postCalls.filter((c) => c.endpoint === "page/people/merge-legacy-bots").length, 2);
});

test("app.css readiness dismiss & studio controls use only design tokens (zero #hex, zero backdrop-filter) and mobile overflow guards", () => {
  const start = APP_CSS.indexOf(".mc-readiness-bar");
  assert.ok(start > 0);
  const tail = APP_CSS.slice(start);
  assert.doesNotMatch(tail, /#[0-9a-fA-F]{3,8}\b/, "no hardcoded #hex colors in readiness CSS");
  assert.ok(!tail.toLowerCase().includes("backdrop-filter"), "no backdrop-filter in readiness CSS");
  assert.ok(tail.includes(".mc-readiness-bar.is-dismissed"));
  assert.ok(tail.includes(".studio-readiness-row"));
  assert.ok(tail.includes("grid-template-columns: minmax(0, 1fr);"), "mobile readiness steps must use minmax(0, 1fr) for 375px zero-overflow");
  assert.ok(tail.includes("min-width: 0;"), "readiness bar/items must declare min-width: 0 for zero horizontal overflow");
});

test("Mobile chrome bloat, toast circle-explosion, and AI sparkle icon eradication contracts", () => {
  const peopleCss = fs.readFileSync(path.join(PANEL_DIR, "people.css"), "utf8");

  // 1. #topbarConfigSearchBtn mounts inside .topbar-actions (never orphan 3rd grid row under display: contents)
  assert.ok(APP_JS.includes('const actions = $(".topbar-actions");'), "配置搜索按钮应优先挂载到 .topbar-actions 避免移动端隐式第三行");
  assert.ok(APP_CSS.includes("@media (max-width: 768px)"), "移动端主断点应对齐 <=768px 与星图一致");
  assert.ok(APP_CSS.includes("body.is-atlas-active .topbar-search") && APP_CSS.includes("min-height: 32px;"), "移动端星图模式应隐藏冗余搜索/副标题并收紧子导航");

  // 2. Non-pill multi-line-safe toast & badges across app.css and people.css
  const appToast = APP_CSS.match(/^\.toast\s*\{([^}]*)\}/m);
  assert.ok(appToast && appToast[1].includes("width: max-content;") && appToast[1].includes("border-radius: var(--mc-radius-md);") && !appToast[1].includes("99px") && !appToast[1].includes("--mc-radius-pill"), "app.css .toast 禁止 99px 大胶囊圆角爆圆");
  const peopleToast = peopleCss.match(/^\.toast\s*\{([^}]*)\}/m);
  assert.ok(peopleToast && peopleToast[1].includes("width: max-content;") && peopleToast[1].includes("border-radius: var(--mc-radius-md);") && !peopleToast[1].includes("999px") && !peopleToast[1].includes("--mc-radius-pill"), "people.css .toast 禁止 999px 大胶囊圆角爆圆");
  const legacyHint = peopleCss.match(/^\.legacy-bot-hint\s*\{([^}]*)\}/m);
  assert.ok(legacyHint && legacyHint[1].includes("border-radius: var(--mc-radius-md);") && !legacyHint[1].includes("999px") && !legacyHint[1].includes("--mc-radius-pill"), ".legacy-bot-hint 禁止 999px 多行胶囊爆圆");
  const batchSummary = APP_CSS.match(/^\.batch-bar-summary\s*\{([^}]*)\}/m);
  assert.ok(batchSummary && !batchSummary[1].includes("999px") && !batchSummary[1].includes("--mc-radius-pill"), ".batch-bar-summary 禁止 999px 胶囊爆圆");
  const tipBtn = APP_CSS.match(/^\.mc-tip-btn\s*\{([^}]*)\}/m);
  assert.ok(tipBtn && !tipBtn[1].includes("999px") && !tipBtn[1].includes("--mc-radius-pill"), ".mc-tip-btn 禁止 999px 胶囊爆圆");

  // 3. Zero 4-point AI sparkle icon on 洞察 bottom nav
  assert.ok(APP_JS.includes('icon: "compass"'), "洞察导航图标应改用几何罗盘/星象线框图标");
  assert.ok(!APP_JS.includes("M8 1.8l1.6 4.1 4.1 1.6"), "ICON_PATHS 不得残留四角 AI 星芒路径");
});

test("375px narrow viewport .mc-tip-pop prevents right overflow and light readiness bar meets WCAG AA >= 4.5:1", () => {
  // 1. Mobile <=640px .mc-tip-pop spans cleanly within .mc-glossary-row (no right viewport overflow)
  const readinessTail = APP_CSS.slice(APP_CSS.indexOf(".mc-readiness-bar"));
  const mobileTipMatch = readinessTail.match(/@media\s*\(max-width:\s*640px\)\s*\{([\s\S]*?)\r?\n\}/);
  assert.ok(mobileTipMatch, "app.css must define @media (max-width: 640px) guard for .mc-tip-pop");
  const mobileTipCss = mobileTipMatch[1];
  assert.ok(mobileTipCss.includes(".mc-tip-wrap") && mobileTipCss.includes("position: static;"), ".mc-tip-wrap must become position: static on narrow screens");
  assert.ok(mobileTipCss.includes(".mc-tip-pop") && mobileTipCss.includes("left: 0;") && mobileTipCss.includes("right: 0;") && mobileTipCss.includes("max-width: 100%;"), ".mc-tip-pop must span full width inside .mc-glossary-row without overflowing 375px viewport");

  // 2. WCAG 2.1 contrast calculation on light & dark default tokens used by readiness bar
  function relativeLuminance(hex) {
    const clean = hex.replace(/^#/, "");
    const lin = [0, 2, 4].map((i) => {
      const c = parseInt(clean.slice(i, i + 2), 16) / 255;
      return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
    });
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2];
  }
  function contrastRatio(a, b) {
    const la = relativeLuminance(a);
    const lb = relativeLuminance(b);
    return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05);
  }
  function parseBlock(pattern) {
    const m = pattern.exec(APP_CSS);
    assert.ok(m, `missing token block ${pattern}`);
    const out = {};
    const re = /(--[a-z0-9-]+)\s*:\s*([^;]+);/g;
    let pm;
    while ((pm = re.exec(m[1])) !== null) out[pm[1]] = pm[2].trim();
    return out;
  }

  const light = parseBlock(/\[data-theme="light"\]\s*\{([^}]*)\}/);
  const dark = parseBlock(/:root,\s*\[data-theme="dark"\]\s*\{([^}]*)\}/);
  for (const bgKey of ["--bg", "--surface", "--surface-2", "--surface-3"]) {
    for (const fgKey of ["--text", "--text-2", "--text-3", "--accent-2", "--ok", "--warn"]) {
      const lr = contrastRatio(light[fgKey], light[bgKey]);
      assert.ok(lr >= 4.5, `light ${fgKey}(${light[fgKey]}) on ${bgKey}(${light[bgKey]}) = ${lr.toFixed(2)} < 4.5`);
      const dr = contrastRatio(dark[fgKey], dark[bgKey]);
      assert.ok(dr >= 4.5, `dark ${fgKey}(${dark[fgKey]}) on ${bgKey}(${dark[bgKey]}) = ${dr.toFixed(2)} < 4.5`);
    }
  }
});

test("CompanionTour capture keydown guards Chinese IME composition, keyCode 229, Process, and 80ms Safari compositionend grace window", () => {
  let fakeNow = 1000;
  const docListeners = [];
  const winListeners = [];

  function makeDomNode(tag = "div") {
    const children = [];
    const el = {
      tagName: String(tag).toUpperCase(),
      id: "",
      className: "",
      textContent: "",
      innerHTML: "",
      style: {},
      offsetHeight: 160,
      parentNode: null,
      children,
      classList: {
        _set: new Set(),
        add(c) { this._set.add(c); },
        remove(c) { this._set.delete(c); },
        contains(c) { return this._set.has(c); },
      },
      setAttribute() {},
      appendChild(child) {
        child.parentNode = el;
        children.push(child);
        return child;
      },
      removeChild(child) {
        const idx = children.indexOf(child);
        if (idx >= 0) children.splice(idx, 1);
        child.parentNode = null;
        return child;
      },
      querySelector(sel) {
        if (!el._childrenBySel) el._childrenBySel = {};
        if (!el._childrenBySel[sel]) el._childrenBySel[sel] = makeDomNode("div");
        return el._childrenBySel[sel];
      },
      addEventListener() {},
      removeEventListener() {},
    };
    return el;
  }

  const fakeBody = makeDomNode("body");
  const fakeDoc = {
    body: fakeBody,
    createElement: (tag) => makeDomNode(tag),
    querySelector: (sel) => ({ hidden: false, selector: sel, getBoundingClientRect: () => ({ left: 12, top: 20, width: 120, height: 40 }) }),
    addEventListener(type, fn, capture) {
      docListeners.push({ type, fn, capture: Boolean(capture) });
    },
    removeEventListener(type, fn, capture) {
      const idx = docListeners.findIndex((item) => item.type === type && item.fn === fn && item.capture === Boolean(capture));
      if (idx >= 0) docListeners.splice(idx, 1);
    },
    dispatch(type, ev) {
      docListeners.filter((item) => item.type === type).forEach((item) => item.fn(ev));
    },
  };

  const sandboxRoot = {
    innerWidth: 375,
    innerHeight: 667,
    document: fakeDoc,
    performance: { now: () => fakeNow },
    addEventListener(type, fn) { winListeners.push({ type, fn }); },
    removeEventListener(type, fn) {
      const idx = winListeners.findIndex((item) => item.type === type && item.fn === fn);
      if (idx >= 0) winListeners.splice(idx, 1);
    },
  };

  const ctx = vm.createContext({ window: sandboxRoot, globalThis: sandboxRoot, module: { exports: {} }, Date });
  vm.runInContext(TOUR_JS, ctx);
  const tour = sandboxRoot.CompanionTour;
  assert.equal(tour.IME_POST_COMPOSITION_GRACE_MS, 80);

  const started = tour.start([
    { selector: "#s1", title: "Step 1", body: "Body 1" },
    { selector: "#s2", title: "Step 2", body: "Body 2" },
    { selector: "#s3", title: "Step 3", body: "Body 3" },
  ]);
  assert.equal(started, true);
  assert.equal(tour.isActive(), true);
  assert.equal(docListeners.filter((l) => l.capture).length, 3, "must attach capture listeners for keydown, compositionstart, compositionend");

  const makeKeyEv = (props) => {
    let prevented = false;
    return Object.assign({ preventDefault() { prevented = true; }, get prevented() { return prevented; } }, props);
  };

  // 1. isComposing=true -> Escape/Enter ignored
  const evCompEsc = makeKeyEv({ key: "Escape", isComposing: true });
  fakeDoc.dispatch("keydown", evCompEsc);
  assert.equal(tour.isActive(), true, "Escape with isComposing=true must NOT stop tour");
  assert.equal(evCompEsc.prevented, false);

  // 2. keyCode===229 -> Enter ignored
  const ev229 = makeKeyEv({ key: "Enter", keyCode: 229 });
  fakeDoc.dispatch("keydown", ev229);
  assert.equal(ev229.prevented, false, "Enter with keyCode=229 must NOT advance tour");

  // 3. key==="Process" -> ignored
  const evProcess = makeKeyEv({ key: "Process" });
  fakeDoc.dispatch("keydown", evProcess);
  assert.equal(evProcess.prevented, false);

  // 4. compositionstart -> Escape while composing ignored
  fakeDoc.dispatch("compositionstart", {});
  const evDuringComp = makeKeyEv({ key: "Escape", isComposing: false });
  fakeDoc.dispatch("keydown", evDuringComp);
  assert.equal(tour.isActive(), true, "Escape between compositionstart and compositionend must NOT stop tour");
  assert.equal(evDuringComp.prevented, false);

  // 5. Safari compositionend -> keydown(Enter/Escape) within 80ms grace window MUST be ignored
  fakeNow = 2000;
  fakeDoc.dispatch("compositionend", {});
  fakeNow = 2045;
  const evSafariEnter = makeKeyEv({ key: "Enter", isComposing: false, keyCode: 13 });
  fakeDoc.dispatch("keydown", evSafariEnter);
  assert.equal(evSafariEnter.prevented, false, "Enter within 80ms after compositionend must NOT advance tour");

  fakeNow = 2080;
  const evSafariEsc = makeKeyEv({ key: "Escape", isComposing: false, keyCode: 27 });
  fakeDoc.dispatch("keydown", evSafariEsc);
  assert.equal(tour.isActive(), true, "Escape at 80ms boundary after compositionend must NOT stop tour");
  assert.equal(evSafariEsc.prevented, false);

  // 6. After 80ms grace window expires (>80ms), Enter advances and Escape stops + cleans all listeners
  fakeNow = 2085;
  const evNormalEnter = makeKeyEv({ key: "Enter", isComposing: false, keyCode: 13 });
  fakeDoc.dispatch("keydown", evNormalEnter);
  assert.equal(evNormalEnter.prevented, true, "normal Enter after 80ms grace window must advance tour");
  assert.equal(tour.isActive(), true);

  fakeNow = 2200;
  const evNormalEsc = makeKeyEv({ key: "Escape", isComposing: false, keyCode: 27 });
  fakeDoc.dispatch("keydown", evNormalEsc);
  assert.equal(evNormalEsc.prevented, true, "normal Escape after grace window must stop tour");
  assert.equal(tour.isActive(), false);
  assert.equal(docListeners.length, 0, "stop() must remove all capture document listeners without leaks");
  assert.equal(winListeners.length, 0, "stop() must remove resize listener without leaks");
});

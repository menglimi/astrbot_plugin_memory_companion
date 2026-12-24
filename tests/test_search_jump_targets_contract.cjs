"use strict";

/**
 * Contract & regression suite for Memory Companion quick-action jump targets:
 * 1. Every quick action in search-engine.js has a resolvable focusTarget or explicit view landing.
 * 2. None of the fixed jump handlers hardcode `highlight: false` (external, acl, inspect, appearance, chatimport, view-level).
 * 3. `appearance.dark_mode` (`themeToggle`) resolves outside `#appearanceStudioCard` to document-level `#themeToggle`.
 * 4. `inspect.batch` routes through `scrollSearchTargetSettled` + `.is-search-hit`, and handles empty list with empty-state landing + Chinese toast.
 * 5. `go(viewId, { inPlace: true })` skips scroll/focus restore generically when a pending view focus or `preserveScroll: false` is active.
 * 6. `acl.scope` (`aclScopeSave`) keeps current ACL submode (e.g. stays in `"matrix"` mode) instead of forcing `"window"`.
 * 7. The 5 view-level actions (`performance.tuning`, `prompts.templates`, `chatimport.start`, `microscope.test`, `core.manage`)
 *    declare real anchors & primaryFocusSelector and land with `.is-search-hit` while respecting `prefers-reduced-motion`.
 */

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const SCHEMA_PATH = path.join(ROOT, "_conf_schema.json");
const SEARCH_ENGINE_PATH = path.join(PANEL_DIR, "search-engine.js");
const APP_JS_PATH = path.join(PANEL_DIR, "app.js");
const ACL_JS_PATH = path.join(PANEL_DIR, "acl-view.js");
const ATLAS_JS_PATH = path.join(PANEL_DIR, "atlas-view.js");
const LEGACY_HTML_PATH = path.join(PANEL_DIR, "legacy.html");

const APP_JS = fs.readFileSync(APP_JS_PATH, "utf8");
const ACL_JS = fs.readFileSync(ACL_JS_PATH, "utf8");
const ATLAS_JS = fs.readFileSync(ATLAS_JS_PATH, "utf8");
const LEGACY_HTML = fs.readFileSync(LEGACY_HTML_PATH, "utf8");
const REAL_SCHEMA = JSON.parse(fs.readFileSync(SCHEMA_PATH, "utf8"));
const engine = require(SEARCH_ENGINE_PATH);

function findMarker(src, label) {
  const crlf = src.indexOf("/* ============================================================\r\n   " + label);
  if (crlf >= 0) return crlf;
  const lf = src.indexOf("/* ============================================================\n   " + label);
  if (lf >= 0) return lf;
  const subCrlf = src.indexOf("/* ------------------------------------------------------------\r\n   " + label);
  if (subCrlf >= 0) return subCrlf;
  const subLf = src.indexOf("/* ------------------------------------------------------------\n   " + label);
  return subLf;
}

function makeMockEl(id, opts) {
  const o = opts || {};
  const classes = new Set(Array.isArray(o.classes) ? o.classes : []);
  const attrs = Object.assign({}, o.attrs || {});
  const scrollCalls = [];
  const focusCalls = [];
  const childMap = o.selectors || {};
  const el = {
    id: id || "",
    tagName: o.tagName || "DIV",
    disabled: Boolean(o.disabled),
    isConnected: o.isConnected !== false,
    offsetWidth: 100,
    scrollTop: 0,
    scrollHeight: 0,
    clientHeight: 0,
    parentElement: o.parentElement || null,
    dataset: Object.assign({}, o.dataset || {}),
    children: [],
    _scrollCalls: scrollCalls,
    _focusCalls: focusCalls,
    classList: {
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      toggle(c, force) {
        if (force === undefined) {
          if (classes.has(c)) classes.delete(c);
          else classes.add(c);
        } else if (force) {
          classes.add(c);
        } else {
          classes.delete(c);
        }
      },
      contains(c) { return classes.has(c); },
    },
    getAttribute(name) { return attrs[name] !== undefined ? attrs[name] : null; },
    setAttribute(name, val) { attrs[name] = String(val); },
    hasAttribute(name) { return Object.prototype.hasOwnProperty.call(attrs, name); },
    matches(sel) {
      if (typeof o.matches === "function") return o.matches(sel);
      if (sel.startsWith("#")) return sel.slice(1) === this.id;
      const m = sel.match(/^\[data-studio-section="([^"]+)"\]$/);
      if (m) return attrs["data-studio-section"] === m[1];
      return false;
    },
    closest() { return null; },
    querySelector(sel) {
      if (typeof o.querySelector === "function") return o.querySelector(sel);
      return childMap[sel] || null;
    },
    querySelectorAll(sel) {
      const hit = this.querySelector(sel);
      return hit ? [hit] : [];
    },
    getBoundingClientRect() { return { top: 200, bottom: 260, left: 0, right: 200, width: 200, height: 60 }; },
    addEventListener() {},
    scrollIntoView(arg) { scrollCalls.push(arg); },
    focus(arg) { focusCalls.push(arg); },
  };
  return el;
}

function loadConfigModuleSlice(overrides) {
  const sIdx = findMarker(APP_JS, "视图：模块配置");
  const eIdx = findMarker(APP_JS, "视图：权限拓扑");
  assert.ok(sIdx > 0 && eIdx > sIdx, "应定位 app.js 模块配置区块");
  const slice = APP_JS.slice(sIdx, eIdx);

  const views = {};
  const goCalls = [];
  const timers = [];
  let reducedMotion = false;
  const state = Object.assign({
    view: "overview",
    group: "overview",
    theme: "dark",
    mode: "standard",
    density: "comfortable",
    customCss: "",
    configSchema: { schema: REAL_SCHEMA, values: { appearance: { theme: "月白", ui_style: "人物" } } },
    configModule: "appearance",
    pendingViewFocus: null,
  }, (overrides && overrides.state) || {});

  const docById = (overrides && overrides.docById) || {};
  const dollarFn = (overrides && overrides.$) || ((sel, root) => {
    if (root && typeof root.querySelector === "function") return root.querySelector(sel);
    if (sel.startsWith("#") && docById[sel.slice(1)]) return docById[sel.slice(1)];
    return null;
  });

  const sandbox = {
    window: Object.assign({
      MemorySearchEngine: engine,
      setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
      clearTimeout: () => {},
      matchMedia: () => ({ matches: reducedMotion }),
      addEventListener: () => {},
      scrollBy: () => {},
    }, (overrides && overrides.window) || {}),
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: Object.assign({
      activeElement: null,
      documentElement: { dataset: { theme: "dark", palette: "yuebai", density: "comfortable" } },
      contains: () => true,
      getElementById: (id) => docById[id] || null,
      querySelector: (sel) => (sel.startsWith("#") ? docById[sel.slice(1)] || null : null),
      querySelectorAll: () => [],
      addEventListener: () => {},
      createElement: () => makeMockEl(""),
      body: { appendChild: () => {}, classList: { add: () => {}, remove: () => {}, toggle: () => {} } },
    }, (overrides && overrides.document) || {}),
    URLSearchParams,
    setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
    clearTimeout: () => {},
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => reducedMotion,
    state,
    NAV: [
      { id: "overview", label: "总览", icon: "gauge", views: ["overview"] },
      { id: "library", label: "记忆库", icon: "library", views: ["navigate", "inspect", "core", "botlife"] },
      { id: "insight", label: "洞察", icon: "compass", views: ["atlas", "microscope", "synergy"] },
      { id: "bridge", label: "联动", icon: "link", views: ["companion", "external"] },
      { id: "import", label: "导入", icon: "download", views: ["chatimport", "migrate"] },
      { id: "settings", label: "设置", icon: "sliders", views: ["config", "prompts", "performance", "acl"] },
    ],
    VIEWS: views,
    defineView: (id, cfg) => { views[id] = Object.assign({ id }, cfg); },
    $: dollarFn,
    $$: (overrides && overrides.$$) || ((sel, root) => (root && typeof root.querySelectorAll === "function" ? root.querySelectorAll(sel) : [])),
    esc: engine.escapeHtml,
    compact: (v, fb) => { const t = String(v ?? "").trim(); return t || (fb === undefined ? "" : fb); },
    clip: (v, max) => String(v ?? "").slice(0, max),
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    icon: (name) => `<i>${name}</i>`,
    card: (t, s, b, a, ex) => `<section class="card ${ex || ""}"><h3>${t}</h3>${b}${a || ""}</section>`,
    emptyState: (t, s) => `<div class="empty"><b>${t}</b><span>${s || ""}</span></div>`,
    apiGet: async () => state.configSchema,
    apiPost: async () => ({ ok: true }),
    withBusy: async (_t, fn) => fn(),
    toast: () => {},
    invalidatePool: () => {},
    syncPalette: () => {},
    sanitizeCustomCss: (css) => String(css || ""),
    go: async (view, opts) => {
      goCalls.push({ view, opts: opts ? Object.assign({}, opts) : undefined, module: state.configModule, focus: state.pendingViewFocus ? Object.assign({}, state.pendingViewFocus) : null });
      state.view = view;
    },
  };

  vm.runInNewContext(
    slice +
      "\nthis.__exports = { buildConfigSearchCatalog, activateConfigSearchHit, mountAppearanceStudioSection, scrollSearchTargetSettled, resolveSearchFocusTarget, focusSettledSearchTarget, applyPendingViewFocus, configSearchState };",
    sandbox
  );

  return {
    exports: sandbox.__exports,
    state,
    views,
    goCalls,
    timers,
    setReducedMotion: (v) => { reducedMotion = Boolean(v); },
  };
}

test("Contract 1: every quick action in search-engine.js has a resolvable focusTarget and the 5 view actions have explicit anchors + primaryFocusSelector", () => {
  const entries = engine.getPanelSearchEntries();
  const actions = entries.filter((e) => e && e.kind === "action");
  assert.ok(actions.length >= 59, `应至少包含 59 项快捷动作，实际 ${actions.length}`);

  const expectedViewActionAnchors = {
    "performance.tuning": { viewId: "performance", focusTarget: "perfTierGrid" },
    "prompts.templates": { viewId: "prompts", focusTarget: "promptsHeroCard" },
    "chatimport.start": { viewId: "chatimport", focusTarget: "chatImportPrimaryCard" },
    "microscope.test": { viewId: "microscope", focusTarget: "microConsoleCard" },
    "core.manage": { viewId: "core", focusTarget: "coreManageCard" },
  };
  for (const [key, spec] of Object.entries(expectedViewActionAnchors)) {
    const entry = actions.find((a) => a.key === key);
    assert.ok(entry, `快捷动作 ${key} 必须存在`);
    assert.equal(entry.viewId, spec.viewId);
    assert.equal(entry.focusTarget, spec.focusTarget, `${key} 必须声明真实焦点锚点 ${spec.focusTarget}`);
    assert.ok(
      APP_JS.includes(`id="${spec.focusTarget}"`),
      `app.js 必须渲染 ${key} 的真实锚点 id="${spec.focusTarget}"`
    );
    const viewDefMatch = APP_JS.match(new RegExp(`defineView\\("${spec.viewId}",\\s*\\{[\\s\\S]{0,600}primaryFocusSelector:`));
    assert.ok(viewDefMatch, `视图 ${spec.viewId} 必须声明 primaryFocusSelector 作为视图级落点规则`);
  }

  const combinedMarkupSources = APP_JS + "\n" + ACL_JS + "\n" + ATLAS_JS + "\n" + LEGACY_HTML;
  const unresolved = [];
  for (const action of actions) {
    const ft = String(action.focusTarget || "").trim();
    assert.ok(action.viewId, `快捷动作 ${action.key} 必须指定 viewId`);
    assert.ok(ft.length > 0, `快捷动作 ${action.key} 的 focusTarget 不得为空`);

    const isProtocolTarget =
      /^(tier|group|param|dim|tab|focus):/.test(ft) ||
      ft === "brand-icon" ||
      ft === "batch";
    if (isProtocolTarget) continue;

    const hasStudioAttr = combinedMarkupSources.includes(`data-studio-section="${ft}"`);
    const hasDomId =
      combinedMarkupSources.includes(`id="${ft}"`) ||
      combinedMarkupSources.includes(`id=\\"${ft}\\"`) ||
      combinedMarkupSources.includes(`id: "${ft}"`) ||
      combinedMarkupSources.includes(`input: "${ft}"`) ||
      combinedMarkupSources.includes(`["${ft}",`);
    if (!hasStudioAttr && !hasDomId) {
      unresolved.push(`${action.key} -> ${ft}`);
    }
  }
  assert.deepEqual(unresolved, [], `存在无法在 DOM 源码中解析的快捷动作 focusTarget: ${unresolved.join(", ")}`);
});

test("Contract 2: none of the fixed jump handlers pass highlight: false, and external + acl mount apply highlight: true", () => {
  assert.ok(
    !/scrollSearchTargetSettled\s*\([^)]*highlight\s*:\s*false/s.test(APP_JS),
    "app.js 中不应再对 scrollSearchTargetSettled 硬编码 highlight: false"
  );

  // Runtime check 1: external view mount with external_api.console (externalApiCard)
  const extStart = findMarker(APP_JS, "视图：外部接口");
  const extEnd = findMarker(APP_JS, "视图：历史聊天导入");
  assert.ok(extStart > 0 && extEnd > extStart, "应找到外部接口视图切片");
  const extCalls = [];
  const extCard = makeMockEl("externalApiCard", { tagName: "DIV" });
  const extViews = {};
  const extState = { pendingViewFocus: { viewId: "external", target: "externalApiCard" } };
  const extSb = {
    window: { setTimeout: () => 1, clearTimeout: () => {} },
    document: { getElementById: () => null, querySelector: () => null },
    state: extState,
    defineView: (id, cfg) => { extViews[id] = cfg; },
    compact: (v) => String(v ?? "").trim(),
    $: (sel, root) => (sel === "#externalApiCard" && root ? extCard : null),
    $$: () => [],
    prefersReducedMotion: () => false,
    mountExternalApiConsole: () => {},
    openMemory: () => {},
    resolveSearchFocusTarget: (id, root) => (id === "externalApiCard" && root ? extCard : null),
    scrollSearchTargetSettled: (el, opts) => {
      extCalls.push({ el, opts });
      if (opts && opts.highlight !== false) el.classList.add("is-search-hit");
    },
  };
  vm.runInNewContext(APP_JS.slice(extStart, extEnd), extSb);
  extViews.external.mount(makeMockEl("root", { selectors: { "#externalApiCard": extCard } }), {});
  assert.equal(extState.pendingViewFocus, null);
  assert.equal(extCalls.length, 1);
  assert.equal(extCalls[0].el, extCard);
  assert.equal(extCalls[0].opts.highlight, true, "external_api.console 跳转必须开启高亮");
  assert.equal(extCard.classList.contains("is-search-hit"), true);

  // Runtime check 2: acl view mount for acl.window, acl.matrix, and acl.scope
  const aclStart = findMarker(APP_JS, "视图：权限拓扑");
  const aclEnd = findMarker(APP_JS, "视图：性能调优");
  assert.ok(aclStart > 0 && aclEnd > aclStart, "应找到权限拓扑视图切片");
  for (const targetId of ["aclPickerSearch", "aclMxSearch", "aclScopeSave"]) {
    const aclTarget = makeMockEl(targetId, { tagName: targetId === "aclScopeSave" ? "BUTTON" : "INPUT" });
    const aclCalls = [];
    const aclViews = {};
    const aclState = { pendingViewFocus: { viewId: "acl", target: targetId } };
    const aclSb = {
      window: {
        MemoryAclView: { mount: () => {}, render: () => "", setMode: () => {} },
        setTimeout: () => 1,
      },
      document: { getElementById: () => null, querySelector: () => null },
      requestAnimationFrame: (fn) => fn(),
      state: aclState,
      defineView: (id, cfg) => { aclViews[id] = cfg; },
      compact: (v) => String(v ?? "").trim(),
      $: (sel, root) => (sel === "#" + targetId && root ? aclTarget : null),
      $$: () => [],
      prefersReducedMotion: () => false,
      kpi: () => "",
      badge: () => "",
      card: () => "",
      emptyState: () => "",
      fmtInt: (v) => String(v || 0),
      esc: engine.escapeHtml,
      apiGet: async () => ({}),
      apiPost: async () => ({}),
      apiTry: async (fn) => fn(),
      withBusy: async (_t, fn) => fn(),
      toast: () => {},
      go: async () => {},
      openDrawer: () => {},
      closeDrawer: () => {},
      bindSmoothDetails: () => {},
      registerViewCleanup: () => {},
      invalidatePool: () => {},
      resolveSearchFocusTarget: (id, root) => (id === targetId && root ? aclTarget : null),
      scrollSearchTargetSettled: (el, opts) => {
        aclCalls.push({ el, opts });
        if (opts && opts.highlight !== false) el.classList.add("is-search-hit");
        if (opts && typeof opts.onSettled === "function") opts.onSettled(el);
      },
    };
    vm.runInNewContext(APP_JS.slice(aclStart, aclEnd), aclSb);
    aclViews.acl.mount(makeMockEl("aclRoot", { selectors: { ["#" + targetId]: aclTarget } }), { windows: [] });
    assert.equal(aclState.pendingViewFocus, null);
    assert.equal(aclCalls.length, 1, `acl target ${targetId} 必须走 scrollSearchTargetSettled`);
    assert.equal(aclCalls[0].el, aclTarget);
    assert.equal(aclCalls[0].opts.highlight, true, `acl target ${targetId} 必须高亮`);
    assert.equal(aclTarget.classList.contains("is-search-hit"), true);
    assert.equal(aclTarget._focusCalls.length, 1, `acl target ${targetId} 应聚焦且不二次滚屏`);
    assert.deepEqual(Object.assign({}, aclTarget._focusCalls[0]), { preventScroll: true });
  }
});

test("Contract 3: appearance.dark_mode (themeToggle) resolves outside #appearanceStudioCard to document #themeToggle", () => {
  const themeToggle = makeMockEl("themeToggle", { tagName: "BUTTON" });
  const densitySection = makeMockEl("", { tagName: "DIV", attrs: { "data-studio-section": "density" } });
  const studioCard = makeMockEl("appearanceStudioCard", {
    tagName: "SECTION",
    attrs: { "data-studio-section": "studio" },
    selectors: {
      '[data-studio-section="density"]': densitySection,
    },
  });
  const viewNode = makeMockEl("configViewNode", {
    selectors: {
      "#appearanceStudioCard": studioCard,
    },
  });

  const rt = loadConfigModuleSlice({
    docById: { themeToggle },
    $: (sel, root) => {
      if (root && typeof root.querySelector === "function") return root.querySelector(sel);
      if (sel === "#themeToggle") return themeToggle;
      return null;
    },
  });

  // 1) themeToggle resolves outside studio card and highlights #themeToggle (NOT studioCard)
  rt.state.pendingViewFocus = { viewId: "config", target: "themeToggle" };
  rt.exports.mountAppearanceStudioSection(viewNode, rt.state.configSchema);
  assert.equal(rt.state.pendingViewFocus, null);
  assert.equal(themeToggle.classList.contains("is-search-hit"), true, "#themeToggle 必须获得 .is-search-hit 高亮");
  assert.equal(studioCard.classList.contains("is-search-hit"), false, "不应退化为高亮整个 #appearanceStudioCard");
  assert.equal(themeToggle._scrollCalls.length, 1);
  assert.deepEqual(Object.assign({}, themeToggle._scrollCalls[0]), { behavior: "smooth", block: "center" });
  assert.equal(themeToggle._focusCalls.length, 1);
  assert.deepEqual(Object.assign({}, themeToggle._focusCalls[0]), { preventScroll: true });

  // 2) prefers-reduced-motion uses behavior: "auto"
  rt.setReducedMotion(true);
  themeToggle.classList.remove("is-search-hit");
  rt.state.pendingViewFocus = { viewId: "config", target: "themeToggle" };
  rt.exports.mountAppearanceStudioSection(viewNode, rt.state.configSchema);
  assert.deepEqual(Object.assign({}, themeToggle._scrollCalls[themeToggle._scrollCalls.length - 1]), { behavior: "auto", block: "center" });

  // 3) studio sub-section (density) still resolves inside #appearanceStudioCard
  rt.setReducedMotion(false);
  themeToggle.classList.remove("is-search-hit");
  rt.state.pendingViewFocus = { viewId: "config", target: "density" };
  rt.exports.mountAppearanceStudioSection(viewNode, rt.state.configSchema);
  assert.equal(densitySection.classList.contains("is-search-hit"), true);
  assert.equal(themeToggle.classList.contains("is-search-hit"), false);

  // 4) studio itself resolves to #appearanceStudioCard
  rt.state.pendingViewFocus = { viewId: "config", target: "studio" };
  rt.exports.mountAppearanceStudioSection(viewNode, rt.state.configSchema);
  assert.equal(studioCard.classList.contains("is-search-hit"), true);
});

test("Contract 4: inspect.batch routes through scrollSearchTargetSettled + highlight when populated, and lands on empty-state + Chinese toast when empty", () => {
  const insStart = findMarker(APP_JS, "视图：记忆检视");
  const insEnd = findMarker(APP_JS, "视图：提示词模板管理");
  assert.ok(insStart > 0 && insEnd > insStart, "应找到记忆检视视图切片");

  function runInspectMount(hasItems, reducedMotion) {
    const bulkStrip = hasItems ? makeMockEl("inspectBulkStrip", { tagName: "DIV" }) : null;
    const emptyEl = !hasItems ? makeMockEl("", { tagName: "DIV", classes: ["empty"] }) : null;
    const listEl = makeMockEl("inspectList", { tagName: "DIV" });
    const cardEl = makeMockEl("", { tagName: "SECTION", classes: ["card"] });
    const settledCalls = [];
    const toasts = [];
    const views = {};
    const state = {
      filters: {},
      inspectSelected: new Set(),
      pendingViewFocus: { viewId: "inspect", target: "batch" },
    };
    const rootNode = makeMockEl("inspectRoot", {
      selectors: Object.assign(
        {
          "#inspectList": listEl,
          ".card": cardEl,
        },
        bulkStrip ? { "#inspectBulkStrip": bulkStrip } : {},
        emptyEl ? { "#inspectList .empty": emptyEl } : {}
      ),
    });

    const sb = {
      window: { setTimeout: () => 1, clearTimeout: () => {}, matchMedia: () => ({ matches: Boolean(reducedMotion) }) },
      document: {
        body: { querySelector: () => null, appendChild: () => {}, removeChild: () => {} },
        getElementById: () => null,
        querySelector: () => null,
      },
      requestAnimationFrame: (fn) => fn(),
      prefersReducedMotion: () => Boolean(reducedMotion),
      state,
      defineView: (id, cfg) => { views[id] = cfg; },
      compact: (v) => String(v ?? "").trim(),
      fmtInt: (v) => String(v),
      esc: engine.escapeHtml,
      $: (sel, root) => (root && typeof root.querySelector === "function" ? root.querySelector(sel) : null),
      $$: () => [],
      toast: (msg, tone) => toasts.push({ msg, tone }),
      go: async () => {},
      openMemory: () => {},
      removeFloatingBatchBar: () => {},
      registerViewCleanup: () => {},
      scrollSearchTargetSettled: (el, opts) => {
        settledCalls.push({ el, opts });
        el.scrollIntoView({ behavior: reducedMotion ? "auto" : "smooth", block: (opts && opts.block) || "center" });
        if (!opts || opts.highlight !== false) el.classList.add("is-search-hit");
      },
    };
    vm.runInNewContext(APP_JS.slice(insStart, insEnd), sb);
    views.inspect.mount(rootNode, { filters: {}, memories: hasItems ? [{ id: "m1" }] : [] });
    return { bulkStrip, emptyEl, listEl, settledCalls, toasts, state };
  }

  // Populated inspect list: lands on #inspectBulkStrip via scrollSearchTargetSettled with highlight
  const nonEmpty = runInspectMount(true, false);
  assert.equal(nonEmpty.state.pendingViewFocus, null);
  assert.equal(nonEmpty.settledCalls.length, 1);
  assert.equal(nonEmpty.settledCalls[0].el, nonEmpty.bulkStrip);
  assert.equal(nonEmpty.settledCalls[0].opts.highlight, true);
  assert.equal(nonEmpty.bulkStrip.classList.contains("is-search-hit"), true);
  assert.equal(nonEmpty.toasts.length, 0);

  // Reduced motion honored
  const nonEmptyRm = runInspectMount(true, true);
  assert.deepEqual(nonEmptyRm.bulkStrip._scrollCalls[0], { behavior: "auto", block: "center" });

  // Empty inspect list: lands + highlights empty-state area and emits clear Chinese guidance toast
  const emptyRun = runInspectMount(false, false);
  assert.equal(emptyRun.state.pendingViewFocus, null);
  assert.equal(emptyRun.settledCalls.length, 1);
  assert.equal(emptyRun.settledCalls[0].el, emptyRun.emptyEl);
  assert.equal(emptyRun.settledCalls[0].opts.highlight, true);
  assert.equal(emptyRun.emptyEl.classList.contains("is-search-hit"), true);
  assert.equal(emptyRun.toasts.length, 1, "列表为空时应弹出中文引导 Toast");
  assert.match(emptyRun.toasts[0].msg, /暂无可批量操作的记忆/);
});

test("Contract 5: go(viewId, { inPlace: true }) skips prevWinScrollY / scrollTop / prevActiveId restore generically when pendingViewFocus is active", async () => {
  const rStart = findMarker(APP_JS, "路由");
  const rEnd = findMarker(APP_JS, "组件片段");
  assert.ok(rStart > 0 && rEnd > rStart, "应找到 app.js 路由区块");

  let focusCalls = [];
  const makeRouteEl = (id) => {
    const classes = new Set();
    return {
      id: id || "",
      disabled: false,
      _html: "",
      children: [],
      get firstElementChild() { return this.children[0] || null; },
      get innerHTML() { return this._html; },
      set innerHTML(v) { this._html = String(v); if (this._html === "") this.children = []; },
      appendChild(child) { this.children.push(child); return child; },
      classList: { add(c) { classes.add(c); }, contains(c) { return classes.has(c); } },
      contains(target) { return Boolean(target && target.__insideHost); },
      scrollTop: 0,
      focus(opts) { focusCalls.push({ id: this.id, opts }); },
    };
  };

  const host = makeRouteEl("content");
  const prevBtn = makeRouteEl("prevFocusBtn");
  prevBtn.__insideHost = true;
  const scrollToCalls = [];
  const state = { view: "", group: "", mode: "standard", pendingViewFocus: null };

  const sandbox = {
    NAV_KEY: "mc_nav",
    VIEWS: {
      acl: {
        id: "acl",
        title: "权限拓扑",
        eyebrow: "Settings · ACL",
        hint: "hint",
        async load() { return { ok: true }; },
        render() { return '<div id="aclMxSearch"></div>'; },
        mount() {
          // Simulate acl.mount consuming pendingViewFocus and scrolling to target at y=1100
          if (state.pendingViewFocus && state.pendingViewFocus.viewId === "acl") {
            state.pendingViewFocus = null;
            host.scrollTop = 980;
            sandbox.window.scrollY = 1100;
          }
        },
      },
      performance: {
        id: "performance",
        title: "性能调优",
        eyebrow: "Settings · Performance",
        hint: "hint",
        async load() { return { ok: true }; },
        render() { return '<div id="perfTierGrid"></div>'; },
        mount() {
          if (state.pendingViewFocus && state.pendingViewFocus.viewId === "performance") {
            state.pendingViewFocus = null;
            host.scrollTop = 760;
          }
        },
      },
    },
    state,
    findGroupOf: () => "settings",
    renderRail: () => {},
    esc: engine.escapeHtml,
    toast: () => {},
    $: (sel, root) => {
      if (sel === "#content") return host;
      if (sel === "#prevFocusBtn" && root) return prevBtn;
      if (sel === "#viewEyebrow" || sel === "#viewTitle" || sel === "#viewHint") return { textContent: "" };
      return null;
    },
    document: { title: "", activeElement: null, createElement: () => makeRouteEl("") },
    window: {
      localStorage: { setItem() {} },
      scrollY: 0,
      scrollTo(x, y) { scrollToCalls.push([x, y]); this.scrollY = y; },
    },
  };
  vm.runInNewContext(APP_JS.slice(rStart, rEnd) + "\nthis.__go = go;", sandbox);

  // 1) Initial mount on acl
  await sandbox.__go("acl");

  // 2) Normal inPlace refresh (no pendingViewFocus): restores prevScrollTop, prevWinScrollY, and focus
  host.scrollTop = 320;
  sandbox.window.scrollY = 240;
  sandbox.document.activeElement = prevBtn;
  await sandbox.__go("acl", { inPlace: true });
  assert.equal(host.scrollTop, 320);
  assert.deepEqual(scrollToCalls[scrollToCalls.length - 1], [0, 240]);
  assert.equal(focusCalls.length, 1);

  // 3) inPlace search jump WITH pendingViewFocus: must NOT restore old scroll or old focus!
  scrollToCalls.length = 0;
  focusCalls.length = 0;
  host.scrollTop = 320;
  sandbox.window.scrollY = 240;
  sandbox.document.activeElement = prevBtn;
  state.pendingViewFocus = { viewId: "acl", target: "aclMxSearch" };
  await sandbox.__go("acl", { inPlace: true });
  assert.equal(scrollToCalls.length, 0, "带有 pendingViewFocus 的 inPlace 跳转不得调用 window.scrollTo(0, prevWinScrollY)");
  assert.equal(host.scrollTop, 980, "不得把 host.scrollTop 覆盖回旧值 320");
  assert.equal(sandbox.window.scrollY, 1100, "window.scrollY 应停留在搜索定位后的新位置");
  assert.equal(focusCalls.length, 0, "不得把焦点抢回 prevActiveId");

  // 4) Generic proof on a non-ACL view (performance) with pendingViewFocus
  await sandbox.__go("performance");
  scrollToCalls.length = 0;
  focusCalls.length = 0;
  host.scrollTop = 120;
  sandbox.window.scrollY = 400;
  sandbox.document.activeElement = prevBtn;
  state.pendingViewFocus = { viewId: "performance", target: "perfTierGrid" };
  await sandbox.__go("performance", { inPlace: true });
  assert.equal(scrollToCalls.length, 0, "非 ACL 视图带有 pendingViewFocus 时同样必须跳过旧滚动恢复（通用而非特判）");
  assert.equal(host.scrollTop, 760);
  assert.equal(focusCalls.length, 0);

  // 5) Explicit preserveScroll: false also skips restore
  scrollToCalls.length = 0;
  host.scrollTop = 150;
  sandbox.window.scrollY = 300;
  await sandbox.__go("performance", { inPlace: true, preserveScroll: false });
  assert.equal(scrollToCalls.length, 0);
});

test("Contract 6: acl.scope (aclScopeSave) keeps current ACL submode (stays in matrix mode), while acl.matrix / acl.window switch explicitly", async () => {
  // Load real acl-view.js so we verify real uiState.mode behavior too
  const aclSb = { window: {}, document: {}, console, Map, WeakMap, Set, Array, Object };
  vm.runInNewContext(ACL_JS, aclSb);
  const realAclMod = aclSb.window.MemoryAclView;
  assert.equal(typeof realAclMod.setMode, "function");

  const setModeCalls = [];
  const wrappedAclMod = Object.assign({}, realAclMod, {
    setMode(m) {
      setModeCalls.push(m);
      return realAclMod.setMode(m);
    },
  });

  const rt = loadConfigModuleSlice({
    state: { view: "acl" },
    window: { MemoryAclView: wrappedAclMod },
  });

  const entries = engine.getPanelSearchEntries();
  const aclScopeItem = entries.find((e) => e.key === "acl.scope");
  const aclMatrixItem = entries.find((e) => e.key === "acl.matrix");
  const aclWindowItem = entries.find((e) => e.key === "acl.window");
  assert.ok(aclScopeItem && aclMatrixItem && aclWindowItem);

  // Start in matrix mode
  realAclMod.setMode("matrix");
  setModeCalls.length = 0;

  // Activate acl.scope while in matrix mode -> must NOT call setMode("window") and must NOT pass submode: "window"
  await rt.exports.activateConfigSearchHit({ item: aclScopeItem });
  assert.deepEqual(setModeCalls, [], "矩阵模式下触发 acl.scope 不得强制调用 setMode('window')");
  assert.equal(rt.goCalls.length, 1);
  assert.equal(rt.goCalls[0].view, "acl");
  assert.equal(rt.goCalls[0].opts.inPlace, true);
  assert.equal(rt.goCalls[0].opts.preserveScroll, false);
  assert.equal(rt.goCalls[0].opts.submode, undefined, "acl.scope 不得向 go('acl') 传入 submode: 'window'");
  assert.equal(rt.goCalls[0].focus.target, "aclScopeSave");

  // Render real acl-view.js in matrix mode -> confirm matrix search box & scope button are both present (still in matrix mode!)
  const renderedHtml = realAclMod.render(
    { windows: [{ scope: "group", id: "g1", target_name: "测试群" }], rules: [], policies: [], visibility_defaults: {}, scope_control: {} },
    {
      fmtInt: (v) => String(v || 0),
      badge: (t) => `<span>${t}</span>`,
      card: (t, s, b, a) => `<section class="card"><h3>${t}</h3>${b || ""}${a || ""}</section>`,
      emptyState: (t) => `<div class="empty">${t}</div>`,
      kpi: (t, v) => `<div>${t}:${v}</div>`,
      esc: engine.escapeHtml,
    }
  );
  assert.ok(renderedHtml.includes('id="aclMxSearch"'), "触发 acl.scope 后仍必须保持在全局矩阵模式");
  assert.ok(renderedHtml.includes('id="aclScopeSave"'), "全局矩阵模式下也必须包含 #aclScopeSave");

  // Explicitly activating acl.window switches to window mode
  await rt.exports.activateConfigSearchHit({ item: aclWindowItem });
  assert.equal(setModeCalls[setModeCalls.length - 1], "window");
  assert.equal(rt.goCalls[rt.goCalls.length - 1].opts.submode, "window");

  // Activating acl.scope while in window mode keeps window mode without calling setMode
  setModeCalls.length = 0;
  await rt.exports.activateConfigSearchHit({ item: aclScopeItem });
  assert.deepEqual(setModeCalls, [], "单窗口模式下触发 acl.scope 同样保持当前模式");

  // Explicitly activating acl.matrix switches back to matrix mode
  await rt.exports.activateConfigSearchHit({ item: aclMatrixItem });
  assert.equal(setModeCalls[setModeCalls.length - 1], "matrix");
  assert.equal(rt.goCalls[rt.goCalls.length - 1].opts.submode, "matrix");
});

test("Contract 7: declarative applyPendingViewFocus lands and highlights the 5 view-level actions (both explicit anchor and empty fallback)", () => {
  const rt = loadConfigModuleSlice();

  const cases = [
    { viewId: "prompts", anchorId: "promptsHeroCard", primaryFocusSelector: "#promptsHeroCard, .card" },
    { viewId: "core", anchorId: "coreManageCard", primaryFocusSelector: "#coreManageCard, #coreForm, .card" },
    { viewId: "microscope", anchorId: "microConsoleCard", primaryFocusSelector: "#microConsoleCard, .micro-console-card, .card" },
    { viewId: "chatimport", anchorId: "chatImportPrimaryCard", primaryFocusSelector: "#chatImportPrimaryCard, .card" },
    { viewId: "performance", anchorId: "perfTierGrid", primaryFocusSelector: "#perfTierGrid, .card" },
  ];

  for (const c of cases) {
    // A) With explicit focusTarget anchor
    const anchorEl = makeMockEl(c.anchorId, { tagName: "DIV" });
    const scopeA = makeMockEl("viewScopeA", { selectors: { ["#" + c.anchorId]: anchorEl } });
    rt.state.pendingViewFocus = { viewId: c.viewId, target: c.anchorId };
    const handledA = rt.exports.applyPendingViewFocus({ id: c.viewId, primaryFocusSelector: c.primaryFocusSelector }, scopeA);
    assert.equal(handledA, true, `${c.viewId} 显式锚点 ${c.anchorId} 必须被通用着陆器命中`);
    assert.equal(rt.state.pendingViewFocus, null);
    assert.equal(anchorEl.classList.contains("is-search-hit"), true);
    assert.deepEqual(Object.assign({}, anchorEl._scrollCalls[0]), { behavior: "smooth", block: "center" });

    // B) With empty target (declarative view-level landing via primaryFocusSelector)
    const fallbackCard = makeMockEl("", { tagName: "SECTION", classes: ["card"] });
    const scopeB = makeMockEl("viewScopeB", { selectors: { ".card": fallbackCard } });
    rt.setReducedMotion(true);
    rt.state.pendingViewFocus = { viewId: c.viewId, target: "", isViewLanding: true };
    const handledB = rt.exports.applyPendingViewFocus({ id: c.viewId, primaryFocusSelector: c.primaryFocusSelector }, scopeB);
    assert.equal(handledB, true, `${c.viewId} 空焦点时也必须按 primaryFocusSelector 落到主卡片`);
    assert.equal(rt.state.pendingViewFocus, null);
    assert.equal(fallbackCard.classList.contains("is-search-hit"), true);
    assert.deepEqual(Object.assign({}, fallbackCard._scrollCalls[0]), { behavior: "auto", block: "center" });
    rt.setReducedMotion(false);
  }
});

test("Contract 8: end-to-end go() -> applyPendingViewFocus wires views without custom focus hooks (prompts/core/microscope) and performance.tuning lands on #perfTierGrid", async () => {
  // 1) Wire real go() with real applyPendingViewFocus()
  const rStart = findMarker(APP_JS, "路由");
  const rEnd = findMarker(APP_JS, "组件片段");
  const rt = loadConfigModuleSlice();

  const heroEl = makeMockEl("promptsHeroCard", { tagName: "SECTION", classes: ["card"] });
  const mountedNodes = [];
  const host = {
    id: "content",
    children: [],
    get firstElementChild() { return this.children[0] || null; },
    innerHTML: "",
    scrollTop: 0,
    appendChild(child) { this.children.push(child); mountedNodes.push(child); return child; },
    contains: () => false,
  };
  const routeSb = {
    NAV_KEY: "mc_nav",
    VIEWS: {
      prompts: {
        id: "prompts",
        title: "提示词模板",
        eyebrow: "Settings · Prompts",
        hint: "hint",
        primaryFocusSelector: "#promptsHeroCard, .card",
        async load() { return { templates: [] }; },
        render() { return '<section class="card is-tight" id="promptsHeroCard"></section>'; },
        mount() { /* no custom pendingViewFocus code needed */ },
      },
    },
    state: rt.state,
    findGroupOf: () => "settings",
    renderRail: () => {},
    esc: engine.escapeHtml,
    toast: () => {},
    applyPendingViewFocus: rt.exports.applyPendingViewFocus,
    $: (sel) => {
      if (sel === "#content") return host;
      if (sel === "#viewEyebrow" || sel === "#viewTitle" || sel === "#viewHint") return { textContent: "" };
      return null;
    },
    document: {
      title: "",
      activeElement: null,
      createElement: () => makeMockEl("", { selectors: { "#promptsHeroCard": heroEl, ".card": heroEl } }),
    },
    window: { localStorage: { setItem() {} }, scrollY: 0, scrollTo() {} },
  };
  vm.runInNewContext(APP_JS.slice(rStart, rEnd) + "\nthis.__go = go;", routeSb);

  rt.state.pendingViewFocus = { viewId: "prompts", target: "promptsHeroCard" };
  await routeSb.__go("prompts");
  assert.equal(rt.state.pendingViewFocus, null, "go() 挂载后必须由 applyPendingViewFocus 消费 pendingViewFocus");
  assert.equal(heroEl.classList.contains("is-search-hit"), true, "prompts.templates 必须高亮 #promptsHeroCard");

  // 2) Verify performance.tuning (both explicit perfTierGrid and empty view landing) highlights #perfTierGrid
  const perfStart = findMarker(APP_JS, "视图：性能调优");
  const bootStart = findMarker(APP_JS, "启动");
  assert.ok(perfStart > 0 && bootStart > perfStart);
  const perfGrid = makeMockEl("perfTierGrid", { tagName: "DIV" });
  const perfCalls = [];
  const perfState = { view: "performance", pendingViewFocus: { viewId: "performance", target: "perfTierGrid" }, configSchema: null };
  const perfSb = {
    window: { setTimeout: () => 1, clearTimeout: () => {} },
    document: { getElementById: () => null, querySelector: () => null },
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => false,
    state: perfState,
    defineView: () => {},
    compact: (v) => String(v ?? "").trim(),
    $: (sel, root) => (sel === "#perfTierGrid" && root ? perfGrid : null),
    $$: () => [],
    esc: engine.escapeHtml,
    fmtInt: (v) => String(v || 0),
    card: (t, s, b) => `<section class="card">${b}</section>`,
    badge: (t) => `<span>${t}</span>`,
    emptyState: (t) => `<div>${t}</div>`,
    apiGet: async () => ({}),
    apiPost: async () => ({}),
    withBusy: async (_t, fn) => fn(),
    toast: () => {},
    go: async () => {},
    bindSmoothDetails: () => {},
    scrollSearchTargetSettled: (el, opts) => {
      perfCalls.push({ el, opts });
      if (!opts || opts.highlight !== false) el.classList.add("is-search-hit");
    },
  };
  vm.runInNewContext(APP_JS.slice(perfStart, bootStart) + "\nthis.__applyPerf = applyPendingPerformanceFocus;", perfSb);

  const perfRoot = makeMockEl("perfRoot", { selectors: { "#perfTierGrid": perfGrid } });
  perfSb.__applyPerf(perfRoot, {});
  assert.equal(perfState.pendingViewFocus, null);
  assert.equal(perfCalls.length, 1);
  assert.equal(perfCalls[0].el, perfGrid);
  assert.equal(perfGrid.classList.contains("is-search-hit"), true);

  // Empty target on performance view also falls back to #perfTierGrid
  perfGrid.classList.remove("is-search-hit");
  perfState.pendingViewFocus = { viewId: "performance", target: "" };
  perfSb.__applyPerf(perfRoot, {});
  assert.equal(perfState.pendingViewFocus, null);
  assert.equal(perfCalls.length, 2);
  assert.equal(perfGrid.classList.contains("is-search-hit"), true);
});

test("Contract 9 (BUG-3): applyTheme syncs documentElement.style.colorScheme with dataset.theme in both light and dark modes", () => {
  const fnIdx = APP_JS.indexOf("function applyTheme(");
  const nextIdx = APP_JS.indexOf("function handleBridgeContext(", fnIdx);
  assert.ok(fnIdx > 0 && nextIdx > fnIdx, "应定位 app.js 中的 applyTheme 函数");
  const slice = APP_JS.slice(fnIdx, nextIdx);

  const rootEl = { dataset: { theme: "dark" }, style: { colorScheme: "dark" } };
  const topbarBtn = makeMockEl("topbarThemeBtn", { tagName: "BUTTON" });
  const toggleLabel = { textContent: "深色" };
  const metaEl = makeMockEl("metaThemeColor", { tagName: "META" });
  const state = { theme: "dark", manualThemeToggled: false, explicitTheme: "" };
  const events = [];

  const sb = {
    state,
    THEME_KEY: "memory_companion_theme",
    document: {
      documentElement: rootEl,
      querySelector: (sel) => (sel === 'meta[name="theme-color"]' ? metaEl : null),
    },
    window: {
      dispatchEvent: (ev) => events.push(ev),
    },
    CustomEvent: function CustomEvent(name, init) {
      this.type = name;
      this.detail = init && init.detail;
    },
    $: (sel) => {
      if (sel === "#themeToggleLabel") return toggleLabel;
      if (sel === "#topbarThemeBtn") return topbarBtn;
      if (sel === 'meta[name="theme-color"]') return metaEl;
      return null;
    },
    syncPeopleLinks: () => {},
    safeStorageSet: () => {},
    apiPost: () => Promise.resolve({ ok: true }),
  };

  vm.runInNewContext(slice + "\nthis.__applyTheme = applyTheme;", sb);

  sb.__applyTheme("light", { persist: false });
  assert.equal(rootEl.dataset.theme, "light");
  assert.equal(rootEl.style.colorScheme, "light", "切回浅色模式时必须同步更新 inline style.colorScheme，避免覆盖 [data-theme=light]");
  assert.equal(toggleLabel.textContent, "浅色");
  assert.equal(topbarBtn.getAttribute("aria-pressed"), "false");

  sb.__applyTheme("dark", { persist: false });
  assert.equal(rootEl.dataset.theme, "dark");
  assert.equal(rootEl.style.colorScheme, "dark");
  assert.equal(toggleLabel.textContent, "深色");
  assert.equal(topbarBtn.getAttribute("aria-pressed"), "true");
});

test("Contract 10 (BUG-4): mobile appearance.dark_mode picks visible #topbarThemeBtn and mobile config jump uses instant scroll + viewport clamp", () => {
  // Part A: Responsive theme button visibility resolution (mobile vs desktop)
  const hiddenRail = { nodeType: 1, parentElement: null, _display: "none" };
  const visibleTopbar = { nodeType: 1, parentElement: null, _display: "flex" };

  const desktopToggle = makeMockEl("themeToggle", { tagName: "BUTTON", parentElement: hiddenRail });
  desktopToggle.getClientRects = () => (hiddenRail._display === "none" ? [] : [{ width: 120, height: 34 }]);
  desktopToggle.getBoundingClientRect = () =>
    hiddenRail._display === "none"
      ? { top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0 }
      : { top: 640, bottom: 674, left: 16, right: 136, width: 120, height: 34 };

  const mobileTopbarBtn = makeMockEl("topbarThemeBtn", { tagName: "BUTTON", parentElement: visibleTopbar });
  mobileTopbarBtn.getClientRects = () => (visibleTopbar._display === "none" ? [] : [{ width: 34, height: 34 }]);
  mobileTopbarBtn.getBoundingClientRect = () =>
    visibleTopbar._display === "none"
      ? { top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0 }
      : { top: 12, bottom: 46, left: 320, right: 354, width: 34, height: 34 };

  const studioCard = makeMockEl("appearanceStudioCard", { tagName: "SECTION", attrs: { "data-studio-section": "studio" } });
  const viewNode = makeMockEl("configViewNode", { selectors: { "#appearanceStudioCard": studioCard } });

  const rt = loadConfigModuleSlice({
    docById: { themeToggle: desktopToggle, topbarThemeBtn: mobileTopbarBtn },
    window: {
      innerHeight: 812,
      getComputedStyle: (el) => ({ display: (el && el._display) || "block", visibility: "visible" }),
    },
    $: (sel, root) => {
      if (root && typeof root.querySelector === "function") return root.querySelector(sel);
      if (sel === "#themeToggle") return desktopToggle;
      if (sel === "#topbarThemeBtn") return mobileTopbarBtn;
      return null;
    },
  });

  // Mobile layout: rail hidden, topbarThemeBtn visible -> must pick & highlight #topbarThemeBtn
  rt.state.pendingViewFocus = { viewId: "config", target: "themeToggle" };
  rt.exports.mountAppearanceStudioSection(viewNode, rt.state.configSchema);
  assert.equal(mobileTopbarBtn.classList.contains("is-search-hit"), true, "移动端应高亮可见的 #topbarThemeBtn");
  assert.equal(desktopToggle.classList.contains("is-search-hit"), false, "移动端不应高亮隐藏的桌面 #themeToggle");

  // Desktop layout: rail visible, topbarThemeBtn hidden -> must pick & highlight #themeToggle
  mobileTopbarBtn.classList.remove("is-search-hit");
  hiddenRail._display = "flex";
  visibleTopbar._display = "none";
  rt.state.pendingViewFocus = { viewId: "config", target: "themeToggle" };
  rt.exports.mountAppearanceStudioSection(viewNode, rt.state.configSchema);
  assert.equal(desktopToggle.classList.contains("is-search-hit"), true, "桌面端应高亮可见的 #themeToggle");
  assert.equal(mobileTopbarBtn.classList.contains("is-search-hit"), false, "桌面端不应高亮隐藏的移动端 #topbarThemeBtn");

  // Part B: Deep mobile config field inside collapsed <details> uses instant scroll and clamps into viewport
  const scrollByCalls = [];
  let simulatedTop = 952; // still below 812px viewport after scrollIntoView if browser fell short
  const detailsEl = { open: false, parentElement: null, __cancelSmoothAnim: () => {} };
  const deepField = makeMockEl("", { tagName: "DIV", classes: ["config-field"] });
  deepField.offsetHeight = 156;
  deepField.closest = (sel) => (sel.includes("details") ? detailsEl : null);
  deepField.getBoundingClientRect = () => ({ top: simulatedTop, bottom: simulatedTop + 156, height: 156, width: 337 });

  const rtMob = loadConfigModuleSlice({
    state: { view: "config", configModule: "memory_summary" },
    window: {
      innerHeight: 812,
      scrollBy: (x, y) => {
        scrollByCalls.push({ x, y });
        simulatedTop -= y;
      },
      getComputedStyle: () => ({ getPropertyValue: (p) => (p === "--mc-sticky-clearance" ? "124px" : ""), overflowY: "visible" }),
    },
  });

  rtMob.exports.scrollSearchTargetSettled(deepField, { behavior: "instant", block: "center" });
  assert.equal(detailsEl.open, true, "深层高级配置跳转必须先展开折叠 <details>");
  assert.equal(deepField._scrollCalls.length, 1);
  assert.deepEqual(Object.assign({}, deepField._scrollCalls[0]), { behavior: "instant", block: "center" });
  assert.ok(scrollByCalls.length >= 1, "若元素仍落于移动视口下方，应二次微调拉入视口内");
  assert.ok(simulatedTop >= 124 && simulatedTop < 812, `调整后目标应位于可视区域内，实际 top=${simulatedTop}`);
  assert.equal(deepField.classList.contains("is-search-hit"), true);
});

test("Contract 11: ACL/.content scroll-lock, people.css desktop search floor, and card search-hit pulse guards", () => {
  const appCss = fs.readFileSync(path.join(PANEL_DIR, "app.css"), "utf8");
  const peopleCss = fs.readFileSync(path.join(PANEL_DIR, "people.css"), "utf8");

  assert.doesNotMatch(appCss, /\.acl-modal-backdrop\.is-open/, "app.css 不得保留失效选择器 .acl-modal-backdrop.is-open");
  assert.match(appCss, /html:has\(\.acl-modal-overlay\)/i, "app.css 应锁定 .acl-modal-overlay 的 html 滚动");
  assert.doesNotMatch(appCss, /body:has\(\.acl-modal-overlay\)\s*[,{]/i, "app.css 不得对 body 自身锁定 overflow:hidden，防止移动端弹窗跳顶");
  assert.match(
    appCss,
    /body:has\(\.acl-modal-overlay\)\s+\.content[\s\S]*?overflow\s*:\s*hidden/i,
    "app.css 应在 .acl-modal-overlay 打开时锁定桌面滚动容器 .content"
  );

  const desktopPeopleBody = peopleCss.match(/^\.cfg-search-body\s*\{([^}]*)\}/m);
  assert.ok(desktopPeopleBody, "people.css 应声明顶层 .cfg-search-body 规则");
  assert.match(desktopPeopleBody[1], /min-height\s*:\s*360px/i, "people.css 桌面端 .cfg-search-body 应保持 360px 防跳动下限");
  assert.match(
    peopleCss,
    /@media\s*\(max-height:\s*620px\)\s*\{[\s\S]*?\.cfg-search-body\s*\{[^}]*min-height\s*:\s*0\b/i,
    "people.css 矮屏下 .cfg-search-body 应回落至 min-height: 0"
  );

  const searchHitTargets = [
    "#promptsHeroCard",
    "#coreManageCard",
    "#microConsoleCard",
    "#chatImportPrimaryCard",
    "#externalApiCard",
    "#inspectBulkStrip",
    ".perf-group",
    ".ledger-card-wrap",
  ];
  for (const target of searchHitTargets) {
    const escaped = target.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    assert.match(
      appCss,
      new RegExp(`${escaped}\\.is-search-hit[\\s\\S]*?animation\\s*:\\s*mc-search-ring-pulse`, "i"),
      `app.css 应为 ${target} 提供 .is-search-hit 脉冲高亮动画`
    );
    assert.match(
      appCss,
      new RegExp(`@media\\s*\\(prefers-reduced-motion:\\s*reduce\\)\\s*\\{[\\s\\S]*?${escaped}\\.is-search-hit[\\s\\S]*?animation\\s*:\\s*none`, "i"),
      `app.css 应为 ${target}.is-search-hit 提供 reduced-motion 静态降级`
    );
  }
});


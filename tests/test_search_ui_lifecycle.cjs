"use strict";

/**
 * CI Guard Gates 4, 5, and 6 (frontend):
 * - Gate 4: 45+ colloquial Chinese Top-3 regression queries on BOTH legacy.html & people.html + decay-key dedup + prefixes/RouteIntent
 * - Gate 5: Atlas unmount/dispose zero listener leak, Ctrl+K & / shortcut sovereignty, overlay silence, IME guards, virtual scroll, in-place applyIntent, ACL setMode("matrix")
 * - Gate 6: people.js out-of-order AbortController race guard, safe inline quick controls, CSS & storage hygiene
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
const PEOPLE_JS_PATH = path.join(PANEL_DIR, "people.js");
const ATLAS_JS_PATH = path.join(PANEL_DIR, "atlas-view.js");
const ACL_JS_PATH = path.join(PANEL_DIR, "acl-view.js");
const ATLAS_CSS_PATH = path.join(PANEL_DIR, "atlas.css");
const PEOPLE_CSS_PATH = path.join(PANEL_DIR, "people.css");
const PEOPLE_HTML_PATH = path.join(PANEL_DIR, "people.html");
const LEGACY_HTML_PATH = path.join(PANEL_DIR, "legacy.html");

function loadSearchEngine() {
  const code = fs.readFileSync(SEARCH_ENGINE_PATH, "utf8");
  const win = {};
  const sb = { window: win, globalThis: win, self: win };
  vm.runInNewContext(code, sb);
  return win.MemorySearchEngine;
}

function loadLegacyAndPeopleCatalogBuilders(engine, realSchema) {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const peopleSource = fs.readFileSync(PEOPLE_JS_PATH, "utf8");

  const startIdx = appSource.indexOf("视图：模块配置");
  const endIdx = appSource.indexOf("视图：权限拓扑");
  assert.ok(startIdx > 0 && endIdx > startIdx);
  const appSlice = appSource.slice(appSource.lastIndexOf("/*", startIdx), appSource.lastIndexOf("/*", endIdx));

  const appState = {
    view: "overview",
    theme: "dark",
    density: "comfortable",
    configSchema: { schema: realSchema, values: {} },
    configModule: "",
    pendingViewFocus: null,
  };
  const appSb = {
    window: {
      MemorySearchEngine: engine,
      setTimeout,
      clearTimeout,
      requestAnimationFrame: (fn) => fn(),
      matchMedia: () => ({ matches: false }),
      addEventListener: () => {},
    },
    document: {
      documentElement: { dataset: { theme: "dark" } },
      querySelector: () => null,
      querySelectorAll: () => [],
      getElementById: () => null,
      addEventListener: () => {},
      body: {
        appendChild: () => {},
        classList: { add: () => {}, remove: () => {}, toggle: () => {}, contains: () => false },
      },
    },
    navigator: { platform: "Win32", userAgent: "Win64" },
    URLSearchParams,
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => false,
    state: appState,
    NAV: [
      { id: "overview", label: "总览", views: ["overview"] },
      { id: "insight", label: "洞察", views: ["atlas", "microscope", "synergy"] },
      { id: "settings", label: "设置", views: ["config", "prompts", "performance", "acl"] },
    ],
    VIEWS: {
      overview: { id: "overview", title: "总览" },
      inspect: { id: "inspect", title: "记忆检视" },
      core: { id: "core", title: "核心记忆" },
      review: { id: "review", title: "待复核" },
      atlas: { id: "atlas", title: "记忆星图" },
      microscope: { id: "microscope", title: "记忆显微镜" },
      chatimport: { id: "chatimport", title: "历史聊天导入" },
      migrate: { id: "migrate", title: "维护与迁移" },
      config: { id: "config", title: "模块配置" },
      prompts: { id: "prompts", title: "提示词模板" },
      performance: { id: "performance", title: "性能调优" },
      acl: { id: "acl", title: "权限拓扑" },
    },
    defineView: () => {},
    $: () => null,
    $$: () => [],
    esc: engine.escapeHtml,
    compact: (v, f) => String(v ?? "").trim() || (f === undefined ? "" : f),
    clip: (v) => String(v ?? ""),
    fmtInt: (v) => String(v),
    icon: () => "",
    card: () => "",
    emptyState: () => "",
    apiGet: async () => ({}),
    apiPost: async () => ({}),
    withBusy: async (_t, fn) => fn(),
    toast: () => {},
    invalidatePool: () => {},
    syncPalette: () => {},
    go: async () => {},
  };
  vm.runInNewContext(
    appSlice + "\nthis.__api = { buildConfigSearchCatalog, runConfigSearchQuery, configSearchState };",
    appSb
  );

  function mkDummy(id) {
    return {
      id,
      hidden: id === "drawer" || id === "scrim",
      open: false,
      value: "",
      innerHTML: "",
      textContent: "",
      dataset: {},
      style: {},
      classList: { add: () => {}, remove: () => {}, toggle: () => {}, contains: () => false },
      setAttribute: () => {},
      removeAttribute: () => {},
      addEventListener: () => {},
      querySelector: () => null,
      querySelectorAll: () => [],
      focus: () => {},
      select: () => {},
    };
  }
  const pNodes = {};
  const peopleSb = {
    Date,
    URLSearchParams,
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (fn) => fn(),
    navigator: { platform: "Win32", userAgent: "Win64" },
    location: { search: "?theme=dark", origin: "http://127.0.0.1:6185", pathname: "/people.html", hash: "" },
    document: {
      documentElement: { dataset: { theme: "dark" } },
      activeElement: null,
      contains: () => true,
      getElementById: (id) => pNodes[id] || (pNodes[id] = mkDummy(id)),
      querySelector: () => null,
      querySelectorAll: () => [],
      createElement: () => mkDummy("created"),
      body: {
        appendChild: () => {},
        classList: { add: () => {}, remove: () => {}, toggle: () => {}, contains: () => false },
      },
      addEventListener: () => {},
    },
    window: {
      MemorySearchEngine: engine,
      AstrBotPluginPage: {
        onContext: () => () => {},
        apiGet: async () => ({ success: true, data: { items: [], bots: [], total: 0 } }),
        apiPost: async () => ({ success: true, data: {} }),
      },
      matchMedia: () => ({ matches: false }),
      addEventListener: () => {},
    },
  };
  vm.runInNewContext(
    peopleSource + "\nthis.__api = { buildPeopleConfigCatalog, runPeopleConfigSearch, configSearch };",
    peopleSb
  );
  peopleSb.__api.configSearch.schema = { schema: realSchema, values: {} };

  const legacyBuilt = appSb.__api.buildConfigSearchCatalog({ schema: realSchema, values: {} });
  const peopleBuilt = peopleSb.__api.buildPeopleConfigCatalog({ schema: realSchema, values: {} });

  const mkIndex = (cat) =>
    engine.prepare(cat, {
      getTitle: (it) => it.title,
      getDesc: (it) => it.desc,
      getKey: (it) => it.key,
      getGroup: (it) => it.group,
      getAliases: (it) => it.aliases,
      getPriority: (it) => it.priority,
    });

  return {
    legacyIdx: mkIndex(legacyBuilt.catalog),
    peopleIdx: mkIndex(peopleBuilt.catalog),
    legacyCatalog: legacyBuilt.catalog,
    peopleCatalog: peopleBuilt.catalog,
  };
}

test("Gate 4: 45+ colloquial Chinese Top-3 regression queries on BOTH legacy.html and people.html + decay-key dedup + prefixes/RouteIntent", () => {
  const engine = loadSearchEngine();
  const realSchema = JSON.parse(fs.readFileSync(SCHEMA_PATH, "utf8"));
  const { legacyIdx, peopleIdx, legacyCatalog, peopleCatalog } = loadLegacyAndPeopleCatalogBuilders(engine, realSchema);
  assert.equal(
    legacyCatalog.some((it) => it.key === "conversation_memory.group_capture_engagement_only"),
    false,
    "legacy.html catalog must exclude invisible group_capture_engagement_only"
  );
  assert.equal(
    peopleCatalog.some((it) => it.key === "conversation_memory.group_capture_engagement_only"),
    false,
    "people.html catalog must exclude invisible group_capture_engagement_only"
  );

  const hasRecallGate = Boolean(realSchema && realSchema.recall_gate);
  const hasPortraitOverride = Boolean(
    realSchema &&
      realSchema.portrait &&
      realSchema.portrait.items &&
      realSchema.portrait.items.portrait_allow_owner_sensitivity_override
  );
  const hasThinkingMode = Boolean(
    realSchema &&
      realSchema.memory_summary &&
      realSchema.memory_summary.items &&
      realSchema.memory_summary.items.thinking_mode
  );
  const hasGroupCoalesce = Boolean(
    realSchema &&
      realSchema.memory_summary &&
      realSchema.memory_summary.items &&
      realSchema.memory_summary.items.group_coalesce_quiet_seconds &&
      realSchema.memory_summary.items.group_coalesce_max_wait_seconds
  );
  const hasReadinessTour = fs.existsSync(path.join(PANEL_DIR, "companion-tour.js"));
  const colloquialCases = [
    ...(hasRecallGate
      ? [
          ["闲聊跳过", ["recall_gate.mode", "recall_gate"]],
          ["短消息跳过", ["recall_gate.mode", "recall_gate.skip_short_threshold", "recall_gate"]],
          ["寒暄跳过", ["recall_gate.mode", "recall_gate.skip_greeting_patterns", "recall_gate"]],
        ]
      : []),
    ...(hasPortraitOverride
      ? [
          ["过敏不能记", ["portrait.portrait_allow_owner_sensitivity_override"]],
          ["私聊画像敏感度", ["portrait.portrait_allow_owner_sensitivity_override"]],
          ["放宽画像", ["portrait.portrait_allow_owner_sensitivity_override"]],
        ]
      : []),
    ...(hasThinkingMode
      ? [
          ["思考模式", ["memory_summary.thinking_mode"]],
          ["低思考", ["memory_summary.thinking_mode"]],
          ["省流思考", ["memory_summary.thinking_mode"]],
          ["reasoning", ["memory_summary.thinking_mode"]],
        ]
      : []),
    ...(hasGroupCoalesce
      ? [
          ["群聊合批", ["memory_summary.group_coalesce_quiet_seconds", "memory_summary.group_coalesce_max_wait_seconds"]],
          ["批量总结", ["memory_summary.group_coalesce_quiet_seconds", "memory_summary.group_coalesce_max_wait_seconds"]],
          ["合批等待", ["memory_summary.group_coalesce_quiet_seconds", "memory_summary.group_coalesce_max_wait_seconds"]],
        ]
      : []),
    ["星图默认设置", ["atlas.defaults"]],
    ["xtmrsz", ["atlas.defaults"]],
    ["星图默认配色", ["atlas_defaults.star_colorway"]],
    ["星图默认维度", ["atlas_defaults.dim_mode"]],
    ["星图默认视图", ["atlas_defaults.view_mode"]],
    ["流形投影", ["atlas_defaults.projection_mode"]],
    ["宏观关系", ["atlas_defaults.graph_tier"]],
    ["背景深空", ["atlas_defaults.stage_theme"]],
    ["默认着色维度", ["atlas_defaults.color_by"]],
    ["星云底雾", ["atlas_defaults.show_nebula"]],
    ["社群疆域", ["atlas_defaults.show_hulls"]],
    ["自动旋转", ["atlas_defaults.motion_enabled"]],
    ["连线密度", ["atlas_defaults.edge_style"]],
    ["星光亮度", ["atlas_defaults.edge_brightness"]],
    ["聚类标签", ["atlas_defaults.label_density"]],
    ["星图默认画质", ["atlas_defaults.perf_tier"]],
    ["半精度省空间", ["retrieval_advanced.vector_precision"]],
    ["xljd", ["retrieval_advanced.vector_precision"]],
    ["合并空来源", ["people.merge_legacy_bots"]],
    ["幽灵人物清理", ["people.merge_legacy_bots"]],
    ["hblsl", ["people.merge_legacy_bots"]],
    ["深色模式", ["appearance.dark_mode"]],
    ["护眼浅色", ["appearance.dark_mode"]],
    ["ssms", ["appearance.dark_mode"]],
    ["紧凑密度", ["appearance.density"]],
    ["授权矩阵", ["acl.matrix", "acl"]],
    ["窗口权限", ["acl.window", "acl"]],
    ["Telegram 导入", ["chatimport.telegram"]],
    ["性能档位", ["performance.profile", "performance", "performance.tuning"]],
    ["品牌图标", ["brand-icon.customize"]],
    ...(hasReadinessTour
      ? [
          ["恢复状态条", ["overview.readiness", "overview.tour"]],
          ["30 秒界面导览", ["overview.tour", "overview.readiness"]],
        ]
      : []),
    ["一键瘦身", ["maintenance.db_optimize"]],
    ["防出戏", ["maintenance.health_clinic"]],
    ["出戏", ["maintenance.health_clinic"]],
    ["一键归档", ["maintenance.health_clinic"]],
    ["元叙事", ["maintenance.health_clinic"]],
    ["meta_narrative_pollution", ["maintenance.health_clinic"]],
    ["跨群衔接", ["conversation_memory_advanced.cross_window_group_to_group_enabled", "conversation_memory_advanced", "conversation_memory"]],
    ["记忆星图", ["atlas.overview"]],
    ["时光轴回放", ["atlas.timeline"]],
    ["语义探针", ["atlas.probe"]],
    ["记忆明信片", ["atlas.postcard"]],
    ["脉络图谱", ["atlas.graph"]],
    ["召回显微镜", ["microscope.test", "microscope"]],
    ["提示词模板", ["prompts", "prompts.manage"]],
  ];

  for (const [query, expectedKeys] of colloquialCases) {
    const lHits = engine.deduplicateSearchHits(engine.search(legacyIdx, query, { limit: 10 }), query);
    const pHits = engine.deduplicateSearchHits(engine.search(peopleIdx, query, { limit: 10 }), query);
    assert.ok(
      lHits.slice(0, 3).some((h) => expectedKeys.includes(h.item.key)),
      `legacy.html 搜「${query}」Top-3 未命中 ${expectedKeys.join("|")}，实际: ${lHits.slice(0, 3).map((h) => h.item.key).join(", ")}`
    );
    assert.ok(
      pHits.slice(0, 3).some((h) => expectedKeys.includes(h.item.key)),
      `people.html 搜「${query}」Top-3 未命中 ${expectedKeys.join("|")}，实际: ${pHits.slice(0, 3).map((h) => h.item.key).join(", ")}`
    );
  }

  // Duplicate maintenance decay keys deduplicated to canonical maintenance_decay.*
  const decayRaw = engine.search(legacyIdx, "记忆衰减", { limit: 20 });
  const decayDedup = engine.deduplicateSearchHits(decayRaw, "记忆衰减");
  assert.equal(
    decayDedup.some((h) => h.item.key === "maintenance.memory_decay_scan_limit"),
    false,
    "Logical dedup should hide duplicate maintenance.memory_decay_scan_limit"
  );
  assert.equal(
    decayDedup.some((h) => h.item.key === "maintenance.memory_decay_include_bot_self"),
    false,
    "Logical dedup should hide duplicate maintenance.memory_decay_include_bot_self"
  );

  // Prefix parser (#/@/>/?)
  const plain = (o) => JSON.parse(JSON.stringify(o));
  assert.deepEqual(plain(engine.parseQueryPrefix("#mem_42")), { scope: "memory", prefix: "#", term: "mem_42", raw: "#mem_42" });
  assert.deepEqual(plain(engine.parseQueryPrefix("@阿哲")), { scope: "person", prefix: "@", term: "阿哲", raw: "@阿哲" });
  assert.deepEqual(plain(engine.parseQueryPrefix(">深色模式")), { scope: "action", prefix: ">", term: "深色模式", raw: ">深色模式" });
  assert.deepEqual(plain(engine.parseQueryPrefix("?闲聊跳过")), { scope: "config", prefix: "?", term: "闲聊跳过", raw: "?闲聊跳过" });

  // Orthogonal RouteIntent normalization
  const timelineIntent = engine.normalizeRouteIntent({ view: "atlas", focus: "focus:timeline" });
  assert.equal(timelineIntent.view, "atlas");
  assert.equal(timelineIntent.submode, "vector");
  assert.equal(timelineIntent.action, "timeline");
  const defaultsIntent = engine.normalizeRouteIntent({ view: "atlas", action: "defaults", atlasDefaultKey: "star_colorway" });
  assert.equal(defaultsIntent.action, "defaults");
  assert.equal(defaultsIntent.target.atlasDefaultKey, "star_colorway");
});

test("Gate 5: Atlas unmount/dispose zero listener leak, Ctrl+K & / shortcut sovereignty, overlay silence, IME guard, virtual scroll & in-place applyIntent", async () => {
  const engine = loadSearchEngine();
  const atlasCode = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  const docKeydownListeners = new Map();

  function makeEl(id, tagName = "DIV") {
    const listeners = {};
    const attrs = {};
    const children = [];
    const el = {
      id,
      tagName,
      value: "",
      hidden: [
        "atlasProbePanel",
        "atlasIndexPanel",
        "atlasDefaultsModal",
        "atlasPostcardModal",
        "atlasShortcuts",
        "atlasPopover",
        "atlasFilters",
        "atlasViewPopover",
        "atlasStatPopover",
        "atlasLegendPopover",
      ].includes(id),
      checked: false,
      disabled: false,
      scrollTop: 0,
      clientHeight: 160,
      offsetHeight: 160,
      innerHTML: "",
      textContent: "",
      dataset: {},
      style: { setProperty: () => {}, removeProperty: () => {} },
      classList: {
        _set: new Set(),
        add(...cs) { cs.forEach((c) => this._set.add(c)); },
        remove(...cs) { cs.forEach((c) => this._set.delete(c)); },
        toggle(c, f) { if (f === undefined) { if (this._set.has(c)) this._set.delete(c); else this._set.add(c); } else if (f) this._set.add(c); else this._set.delete(c); },
        contains(c) { return this._set.has(c); },
      },
      setAttribute(k, v) { attrs[k] = String(v); },
      getAttribute(k) { return attrs[k] ?? null; },
      removeAttribute(k) { delete attrs[k]; },
      addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
      removeEventListener(t, fn) { if (listeners[t]) listeners[t] = listeners[t].filter((x) => x !== fn); },
      fire(t, ev) { (listeners[t] || []).forEach((fn) => fn(ev || {})); },
      focus() { el._focused = (el._focused || 0) + 1; },
      blur() {},
      select() {},
      click() { el._clicked = (el._clicked || 0) + 1; },
      closest() { return null; },
      contains() { return false; },
      appendChild(c) { children.push(c); return c; },
      getBoundingClientRect: () => ({ width: 960, height: 600, top: 0, left: 0, right: 960, bottom: 600 }),
      getContext: () => ({
        save: () => {}, restore: () => {}, clearRect: () => {}, fillRect: () => {},
        beginPath: () => {}, arc: () => {}, fill: () => {}, stroke: () => {},
        moveTo: () => {}, lineTo: () => {}, closePath: () => {}, setTransform: () => {},
        translate: () => {}, scale: () => {}, fillText: () => {}, measureText: () => ({ width: 40 }),
        createRadialGradient: () => ({ addColorStop: () => {} }),
      }),
      querySelector: (sel) => queryOne(sel),
      querySelectorAll: (sel) => queryAll(sel),
    };
    return el;
  }

  const els = {};
  const getEl = (id, tag) => els[id] || (els[id] = makeEl(id, tag));
  let globalOverlayVisible = false;

  function queryOne(sel) {
    if (sel.includes("#configSearchModal:not([hidden])") || sel.includes("#drawer.is-open") || sel.includes("#mcBiOverlay:not([hidden])")) {
      return globalOverlayVisible ? { id: "configSearchModal", hidden: false } : null;
    }
    const idMatch = sel.match(/^#([A-Za-z0-9_-]+)$/);
    if (idMatch) return getEl(idMatch[1], idMatch[1].includes("Input") || idMatch[1].includes("Search") ? "INPUT" : "DIV");
    return null;
  }
  function queryAll() { return []; }

  const sb = {
    console,
    Math,
    Date,
    Set,
    Map,
    Float32Array,
    Int32Array,
    Uint8Array,
    Uint32Array,
    Array,
    Object,
    Number,
    String,
    Boolean,
    RegExp,
    JSON,
    Promise,
    URLSearchParams,
    setTimeout,
    clearTimeout,
    requestAnimationFrame: () => 1,
    cancelAnimationFrame: () => {},
    performance: { now: () => Date.now() },
    ResizeObserver: class { observe() {} disconnect() {} },
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: {
      documentElement: { dataset: { theme: "dark" } },
      activeElement: null,
      querySelector: (sel) => queryOne(sel),
      querySelectorAll: (sel) => queryAll(sel),
      getElementById: (id) => getEl(id),
      createElement: (tag) => makeEl(`dyn_${tag}`, tag.toUpperCase()),
      addEventListener(type, fn, opts) {
        if (type === "keydown") docKeydownListeners.set(fn, Boolean(opts && (opts === true || opts.capture)));
      },
      removeEventListener(type, fn) {
        if (type === "keydown") docKeydownListeners.delete(fn);
      },
      body: {
        appendChild: () => {},
        classList: { add: () => {}, remove: () => {}, toggle: () => {}, contains: () => false },
      },
    },
    window: {
      devicePixelRatio: 1,
      innerWidth: 1280,
      innerHeight: 800,
      MemorySearchEngine: engine,
      matchMedia: () => ({ matches: false }),
      getComputedStyle: () => ({ getPropertyValue: () => "" }),
      addEventListener: () => {},
      removeEventListener: () => {},
      setTimeout,
      clearTimeout,
      requestAnimationFrame: () => 1,
      cancelAnimationFrame: () => {},
    },
  };
  sb.self = sb.window;
  vm.runInNewContext(atlasCode, sb);

  const Atlas = sb.window.MemoryAtlasView;
  assert.equal(typeof Atlas.mount, "function");
  assert.equal(typeof Atlas.unmount, "function");

  let probeRequests = 0;
  const host = {
    apiGet: async (url) => {
      if (String(url).startsWith("/atlas/probe")) {
        probeRequests += 1;
        return { hits: [], mode: "fts" };
      }
      if (String(url).startsWith("/atlas/vector")) {
        const n = 30;
        return {
          count: n,
          scope_dict: ["private"],
          type_dict: ["fact"],
          columns: {
            id: Array.from({ length: n }, (_, i) => `m_${i}`),
            x: Array.from({ length: n }, (_, i) => (i - 15) * 0.05),
            y: Array.from({ length: n }, (_, i) => (i % 5) * 0.1),
            z: Array.from({ length: n }, () => 0),
            lbl: Array.from({ length: n }, (_, i) => `记忆条目 ${i}`),
            t: Array.from({ length: n }, () => 0),
            s: Array.from({ length: n }, () => 0),
            c: Array.from({ length: n }, () => 0),
            d: Array.from({ length: n }, () => 0),
            w: Array.from({ length: n }, () => 70),
            imp: Array.from({ length: n }, () => 0.7),
            ts: Array.from({ length: n }, (_, i) => 1750000000 + i * 3600),
          },
          clusters: [{ id: 0, label: "日常", count: n, cx: 0, cy: 0 }],
          knn_links: [],
          meta: { total_points: n },
        };
      }
      return { nodes: [], edges: [], meta: {} };
    },
    apiPost: async () => ({}),
    getTheme: () => "dark",
    getUiMode: () => "standard",
    getAtlasDefaults: () => ({}),
    saveAtlasDefaults: async (d) => d,
    toast: () => {},
    openMemory: () => {},
    openMicroscope: () => {},
    peopleHref: (extra) => `./people.html?user_id=${encodeURIComponent((extra && extra.user_id) || "")}`,
  };

  const container = makeEl("atlasRoot");
  sb.window.__MC_ATLAS_HOST__ = host;
  sb.__MC_ATLAS_HOST__ = host;
  const mountOpts = { tab: "vector", dim: "2d" };
  const ctrl1 = Atlas.mount(container, mountOpts);
  await new Promise((r) => setTimeout(r, 30));
  assert.equal(docKeydownListeners.size, 1, "Mounted Atlas registers exactly 1 document keydown listener");

  // Mounting a second time without manual dispose auto-disposes the first (zero leak!)
  const ctrl2 = Atlas.mount(container, mountOpts);
  await new Promise((r) => setTimeout(r, 30));
  assert.equal(docKeydownListeners.size, 1, "Re-mounting Atlas must auto-dispose prior listener (never 2)");

  const [atlasKeyHandler] = Array.from(docKeydownListeners.keys());
  const probeInput = getEl("atlasProbeInput", "INPUT");
  probeInput._focused = 0;

  // Ctrl+K must NOT be hijacked by Atlas
  let ctrlKPrevented = false;
  atlasKeyHandler({
    key: "k",
    ctrlKey: true,
    metaKey: false,
    altKey: false,
    target: { tagName: "BODY" },
    preventDefault: () => { ctrlKPrevented = true; },
    stopPropagation: () => {},
    stopImmediatePropagation: () => {},
  });
  assert.equal(ctrlKPrevented, false, "Atlas must NOT hijack Ctrl+K");
  assert.equal(probeInput._focused, 0, "Ctrl+K must NOT focus #atlasProbeInput");

  // "/" inside Atlas focuses #atlasProbeInput AND calls stopImmediatePropagation()
  let slashStoppedImmediate = false;
  let slashPrevented = false;
  atlasKeyHandler({
    key: "/",
    ctrlKey: false,
    metaKey: false,
    altKey: false,
    target: { tagName: "BODY" },
    preventDefault: () => { slashPrevented = true; },
    stopPropagation: () => {},
    stopImmediatePropagation: () => { slashStoppedImmediate = true; },
  });
  assert.equal(slashPrevented, true, "Atlas '/' must preventDefault");
  assert.equal(slashStoppedImmediate, true, "Atlas '/' must call stopImmediatePropagation()");
  assert.equal(probeInput._focused, 1, "Atlas '/' must focus #atlasProbeInput");

  // Overlay silence: when #configSearchModal is open, Atlas keydown returns immediately on line 1
  globalOverlayVisible = true;
  let overlaySlashPrevented = false;
  atlasKeyHandler({
    key: "/",
    ctrlKey: false,
    metaKey: false,
    altKey: false,
    target: { tagName: "BODY" },
    preventDefault: () => { overlaySlashPrevented = true; },
    stopPropagation: () => {},
    stopImmediatePropagation: () => {},
  });
  assert.equal(overlaySlashPrevented, false, "When #configSearchModal is open, Atlas must stay completely silent");
  globalOverlayVisible = false;

  // IME guard on #atlasProbeInput
  probeInput.value = "kafei";
  probeInput.fire("compositionstart");
  probeInput.fire("keydown", { key: "Enter", isComposing: true, keyCode: 229, preventDefault: () => {} });
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(probeRequests, 0, "IME composition Enter on #atlasProbeInput must NOT fire /atlas/probe");
  probeInput.fire("compositionend");

  // Virtual scroll sync in #atlasIndexPanel on ArrowDown
  const indexPanel = getEl("atlasIndexPanel");
  const indexViewport = getEl("atlasIndexViewport");
  const indexToggle = getEl("atlasIndexToggle");
  indexViewport.clientHeight = 120;
  indexViewport.scrollTop = 0;
  indexToggle.fire("click");
  assert.equal(indexPanel.hidden, false, "Clicking #atlasIndexToggle should open #atlasIndexPanel");
  for (let i = 0; i < 8; i += 1) {
    indexPanel.fire("keydown", { key: "ArrowDown", preventDefault: () => {} });
  }
  assert.ok(indexViewport.scrollTop > 0, `ArrowDown in #atlasIndexPanel must advance virtual scrollTop, got ${indexViewport.scrollTop}`);

  // In-place applyIntent opens defaults modal without tearing down controller or changing listener count
  assert.equal(typeof ctrl2.applyIntent, "function");
  ctrl2.applyIntent({ view: "atlas", action: "defaults", target: { atlasDefaultKey: "star_colorway" } });
  assert.equal(getEl("atlasDefaultsModal").hidden, false, "applyIntent(action:'defaults') must open #atlasDefaultsModal in place");
  assert.equal(docKeydownListeners.size, 1, "applyIntent must NOT leak or tear down Atlas controller");

  // dispose() & static unmount() drop listener count strictly to 0
  ctrl2.dispose();
  assert.equal(docKeydownListeners.size, 0, "ctrl.dispose() must remove document keydown listener (strictly 0 remaining)");

  Atlas.mount(container, mountOpts);
  assert.equal(docKeydownListeners.size, 1);
  Atlas.unmount();
  assert.equal(docKeydownListeners.size, 0, "Static MemoryAtlasView.unmount() must remove document keydown listener (strictly 0 remaining)");

  // ACL setMode("matrix") export check
  const aclCode = fs.readFileSync(ACL_JS_PATH, "utf8");
  const aclSb = { window: {}, document: {}, console, Map, WeakMap, Set, Array, Object };
  vm.runInNewContext(aclCode, aclSb);
  assert.equal(typeof aclSb.window.MemoryAclView.setMode, "function", "acl-view.js must export setMode(mode) for in-place acl.matrix switching");
});

test("Gate 6 (frontend): people.js out-of-order AbortController race guard + safe inline controls + CSS/storage invariants", async () => {
  const engine = loadSearchEngine();
  const peopleCode = fs.readFileSync(PEOPLE_JS_PATH, "utf8");

  function makeNode(id) {
    const listeners = {};
    return {
      id,
      hidden: id === "drawer" || id === "scrim" || id === "loading" || id === "empty",
      open: false,
      value: "",
      innerHTML: "",
      textContent: "",
      dataset: {},
      style: {},
      classList: { add: () => {}, remove: () => {}, toggle: () => {}, contains: () => false },
      setAttribute: () => {},
      removeAttribute: () => {},
      addEventListener: (t, fn) => { (listeners[t] = listeners[t] || []).push(fn); },
      fire: (t, ev) => (listeners[t] || []).forEach((fn) => fn(ev || {})),
      querySelector: () => null,
      querySelectorAll: () => [],
      focus: () => {},
      select: () => {},
    };
  }

  const nodes = {};
  const fullList = Array.from({ length: 60 }, (_, i) => ({
    user_id: `u_${i}`,
    display_name: `联系人${i}`,
    weight: 90 - i,
    band: "close",
    band_label: "亲近的人",
    memory_count: 3,
    imprint_count: 0,
    top: [],
  }));

  let resolveSlowFetch = null;
  let slowSignal = null;
  const fetchCalls = [];

  const ctx = vm.createContext({
    Date,
    URL,
    URLSearchParams,
    AbortController,
    performance,
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (fn) => fn(),
    navigator: { platform: "Win32", userAgent: "Win64" },
    location: { search: "?theme=dark", origin: "http://127.0.0.1:6185", pathname: "/people.html", hash: "" },
    fetch: (url, init) => {
      const u = new URL(url);
      fetchCalls.push({ path: u.pathname, q: u.searchParams.get("q") || "", signal: init && init.signal });
      if (u.pathname.endsWith("/people") && u.searchParams.get("q") === "slow_query") {
        slowSignal = init && init.signal;
        return new Promise((resolve) => {
          resolveSlowFetch = () =>
            resolve({
              ok: true,
              json: async () => ({
                success: true,
                data: {
                  items: [{ user_id: "u_stale", display_name: "过期幽灵结果", weight: 5, band: "stranger", band_label: "路过的人", memory_count: 1, top: [] }],
                  bots: [],
                  total: 1,
                },
              }),
            });
        });
      }
      if (u.pathname.endsWith("/people")) {
        return Promise.resolve({
          ok: true,
          json: async () => ({ success: true, data: { items: fullList.slice(0, 48), bots: [], total: 60 } }),
        });
      }
      return Promise.resolve({ ok: true, json: async () => ({ success: true, data: {} }) });
    },
    document: {
      documentElement: { dataset: { theme: "dark" } },
      activeElement: null,
      contains: () => true,
      getElementById: (id) => nodes[id] || (nodes[id] = makeNode(id)),
      querySelector: () => null,
      querySelectorAll: () => [],
      createElement: () => makeNode("created"),
      body: {
        appendChild: () => {},
        classList: { add: () => {}, remove: () => {}, toggle: () => {}, contains: () => false },
      },
      addEventListener: () => {},
    },
    window: {
      MemorySearchEngine: engine,
      matchMedia: () => ({ matches: false }),
      addEventListener: () => {},
    },
  });

  vm.runInContext(peopleCode + "\nthis.__test = { state, applyPeopleSearch };", ctx);
  // Wait for initial boot load (600ms bridge probe + fetch)
  await new Promise((r) => setTimeout(r, 720));
  assert.equal(ctx.__test.state.allItems.length, 48, "Initial boot should cache first page (48 of 60)");

  // User types a remote query (because total 60 > loaded 48, local search cannot satisfy -> hits network)
  nodes.search.value = "slow_query";
  ctx.__test.applyPeopleSearch();
  await new Promise((r) => setTimeout(r, 40));
  assert.ok(resolveSlowFetch, "Slow /people?q=slow_query request should be in-flight");
  assert.ok(slowSignal, "fetch() must receive an AbortSignal");
  assert.equal(slowSignal.aborted, false);

  // User immediately clears search input BEFORE slow response returns -> fast cache restore must abort old request!
  nodes.search.value = "";
  ctx.__test.applyPeopleSearch();
  assert.equal(slowSignal.aborted, true, "Clearing search box must immediately abort in-flight stale /people request");
  assert.equal(ctx.__test.state.items.length, 48);

  // Now the stale slow response resolves late — it MUST NOT overwrite the cleared full list!
  resolveSlowFetch();
  await new Promise((r) => setTimeout(r, 40));
  assert.equal(ctx.__test.state.items.length, 48, "Late stale response must NEVER overwrite cleared people list");
  assert.equal(ctx.__test.state.items.some((x) => x.user_id === "u_stale"), false);

  // Safety invariant: inlineControl is ONLY assigned to non-destructive UI prefs
  const allowedInlineControls = new Set(["dark_mode", "density", "readiness_bar", "atlas_dim_mode"]);
  for (const entry of engine.PANEL_NAV_ENTRIES) {
    if (entry.inlineControl) {
      assert.ok(
        allowedInlineControls.has(entry.inlineControl),
        `Unexpected inlineControl '${entry.inlineControl}' on ${entry.key}`
      );
    }
  }

  // Hard CSS & Storage & Bundle hygiene invariants
  const atlasCss = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  const peopleCss = fs.readFileSync(PEOPLE_CSS_PATH, "utf8");
  const peopleHtml = fs.readFileSync(PEOPLE_HTML_PATH, "utf8");
  const searchJs = fs.readFileSync(SEARCH_ENGINE_PATH, "utf8");
  const legacyHtml = fs.readFileSync(LEGACY_HTML_PATH, "utf8");

  assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(atlasCss), false, "atlas.css must contain 0 hardcoded #hex colors");
  assert.equal(/backdrop-filter\s*:/i.test(atlasCss), false, "atlas.css must contain 0 backdrop-filter rules");
  const peopleOverlayIdx = peopleCss.indexOf(".cfg-search-overlay");
  assert.ok(peopleOverlayIdx > 0, "people.css should define unified dual-modal .cfg-search-overlay");
  const peopleScopesIdx = peopleCss.indexOf(".cfg-search-scopes");
  assert.ok(peopleScopesIdx > 0, "people.css should define unified dual-modal .cfg-search-scopes");
  const peopleSearchCss = peopleCss.slice(peopleOverlayIdx);
  assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(peopleSearchCss), false, "Unified search styles in people.css must contain 0 hardcoded #hex colors");
  assert.equal(/rgba\s*\(/i.test(peopleSearchCss), false, "Unified search styles in people.css must contain 0 rgba() colors");
  assert.equal(
    /backdrop-filter\s*:/i.test(peopleCss.slice(peopleScopesIdx)),
    false,
    "Newly added dual-modal styles in people.css must contain 0 backdrop-filter rules"
  );
  for (const [name, src] of [["people.js", peopleCode], ["people.html", peopleHtml], ["search-engine.js", searchJs]]) {
    assert.equal(/localStorage|sessionStorage/.test(src), false, `${name} must contain 0 localStorage/sessionStorage references`);
  }
  assert.equal(/<script[^>]+atlas-3d/i.test(legacyHtml), false, "legacy.html must have 0 static atlas-3d script tags");
});

test("Wave E-2 regressions: unified 80ms IME grace window, acl-view modal listener cleanup, people.js empty/error/L0-modal/federated fixes, route confirmation parity, and CSS/XSS hygiene", async () => {
  const engine = loadSearchEngine();

  // 1) [P1-17] Unified MemorySearchEngine 80ms post-compositionend Safari grace window
  assert.equal(engine.IME_POST_COMPOSITION_GRACE_MS, 80);
  const imeSt = engine.createImeState();
  assert.equal(engine.isImeComposing({ key: "Enter", isComposing: false }, imeSt), false);
  engine.markImeCompositionStart(imeSt);
  assert.equal(engine.isImeComposing({ key: "Enter", isComposing: false }, imeSt), true);
  assert.equal(engine.isImeComposing({ key: "Escape", isComposing: false }, imeSt), true);
  assert.equal(engine.isImeComposing({ isComposing: false }, imeSt), true, "input during composition must be guarded");
  engine.markImeCompositionEnd(imeSt);
  assert.equal(engine.isImeComposing({ key: "Enter", isComposing: false }, imeSt), true, "Enter within 80ms of compositionend must be guarded for Safari");
  assert.equal(engine.isImeComposing({ key: "Escape", isComposing: false }, imeSt), true, "Escape within 80ms of compositionend must be guarded for Safari");
  assert.equal(engine.isImeComposing({ isComposing: false }, imeSt), false, "normal input event after compositionend must NOT be swallowed");
  assert.equal(engine.isImeComposing({ key: "Process", isComposing: false }, null), true);
  // Non-commit keydown clears grace window so subsequent Escape is not suppressed
  assert.equal(engine.isImeComposing({ key: "ArrowDown", isComposing: false }, imeSt), false);
  assert.equal(engine.isImeComposing({ key: "Escape", isComposing: false }, imeSt), false);
  // After >80ms grace window expires, Enter is released
  engine.markImeCompositionEnd(imeSt);
  imeSt.lastCompositionEndAt -= 120;
  assert.equal(engine.isImeComposing({ key: "Enter", isComposing: false }, imeSt), false);

  // 2) [P1-17] acl-view.js modal Escape listener cleanup & brand-icon.js IME + stopPropagation guard
  const aclCode = fs.readFileSync(ACL_JS_PATH, "utf8");
  assert.match(aclCode, /const activeModalClosers = new Set\(\)/);
  assert.match(aclCode, /isAclImeComposing\(ev, modalImeState\)/);
  assert.match(aclCode, /document\.removeEventListener\("keydown", onEsc\)/);
  const brandCode = fs.readFileSync(path.join(PANEL_DIR, "brand-icon.js"), "utf8");
  assert.match(brandCode, /if \(isBrandImeComposing\(event\)\) return;/);
  assert.match(brandCode, /event\.stopImmediatePropagation/);

  // 3) [P1-18] people.js: 0-hit search clears grid DOM, empty DB shows real subtitle (not "正在想…"),
  //    network failure shows explicit disconnect error card (not "她还没记住谁"), and L0 modal guards Ctrl+K
  const peopleCode = fs.readFileSync(PEOPLE_JS_PATH, "utf8");
  const appCode = fs.readFileSync(APP_JS_PATH, "utf8");
  let l0ModalOpen = false;
  const docListeners = {};
  const pNodes = {};
  function makePNode(id) {
    const ls = {};
    return {
      id,
      hidden: id === "drawer" || id === "scrim" || id === "loading" || id === "empty",
      open: false,
      value: "",
      innerHTML: "",
      textContent: "",
      dataset: {},
      style: {},
      classList: { add: () => {}, remove: () => {}, toggle: () => {}, contains: () => false },
      setAttribute: () => {},
      removeAttribute: () => {},
      addEventListener: (t, fn) => { (ls[t] = ls[t] || []).push(fn); },
      fire: (t, ev) => (ls[t] || []).forEach((fn) => fn(ev || {})),
      querySelector: () => null,
      querySelectorAll: () => [],
      focus: () => {},
      select: () => {},
    };
  }
  let failPeopleLoad = true;
  const pCtx = vm.createContext({
    Date,
    URL,
    URLSearchParams,
    AbortController,
    performance,
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (fn) => fn(),
    navigator: { platform: "Win32", userAgent: "Win64" },
    location: { search: "?theme=dark", origin: "http://127.0.0.1:6185", pathname: "/people.html", hash: "" },
    fetch: () => {
      if (failPeopleLoad) return Promise.reject(new Error("bridge disconnected"));
      return Promise.resolve({
        ok: true,
        json: async () => ({ success: true, data: { items: [], bots: [], total: 0 } }),
      });
    },
    document: {
      documentElement: { dataset: { theme: "dark" } },
      activeElement: null,
      contains: () => true,
      getElementById: (id) => pNodes[id] || (pNodes[id] = makePNode(id)),
      querySelector: (sel) => {
        if (l0ModalOpen && String(sel).includes("#mcBiOverlay:not([hidden])")) return { id: "mcBiOverlay", hidden: false };
        return null;
      },
      querySelectorAll: () => [],
      createElement: () => makePNode("created"),
      body: {
        appendChild: () => {},
        classList: { add: () => {}, remove: () => {}, toggle: () => {}, contains: () => false },
      },
      addEventListener: (t, fn) => { (docListeners[t] = docListeners[t] || []).push(fn); },
    },
    window: {
      MemorySearchEngine: engine,
      matchMedia: () => ({ matches: false }),
      addEventListener: () => {},
    },
  });
  vm.runInContext(
    peopleCode +
      "\nthis.__reg = { state, load, renderGrid, renderSummary, isPeopleTopLayerL0ModalOpen, configSearch, WRITE_CONFIRM_ROUTES };",
    pCtx
  );
  // Wait for initial boot load failure
  await new Promise((r) => setTimeout(r, 720));
  assert.ok(pCtx.__reg.state.loadError, "Network error should set state.loadError");
  assert.equal(pNodes.grid.innerHTML, "", "Failed load must clear grid DOM");
  assert.match(pNodes.empty.innerHTML, /retryPeopleLoadBtn/, "Failed load must show explicit disconnect retry button");
  assert.doesNotMatch(pNodes.empty.innerHTML, /她还没记住谁/, "Failed load must NOT misreport empty DB");
  assert.match(pNodes.subtitle.textContent, /暂时连不上记忆服务/, "Failed load subtitle must reflect disconnect");

  // Empty DB success: subtitle must NOT stay stuck on "正在想…"
  failPeopleLoad = false;
  pNodes.grid.innerHTML = "<article class='card'>stale</article>";
  await pCtx.__reg.load();
  assert.equal(pCtx.__reg.state.loadError, "");
  assert.equal(pNodes.grid.innerHTML, "", "0-item renderGrid must clear stale card DOM");
  assert.equal(pNodes.subtitle.textContent, "聊得越多，记住的人会自动出现在这里。");
  assert.doesNotMatch(pNodes.subtitle.textContent, /正在想/);

  // L0 modal guard blocks Ctrl+K from opening people config search
  l0ModalOpen = true;
  assert.equal(pCtx.__reg.isPeopleTopLayerL0ModalOpen(), true);
  let ctrlKPrevented = false;
  for (const fn of docListeners.keydown || []) {
    fn({ key: "k", ctrlKey: true, target: { tagName: "BODY" }, preventDefault: () => { ctrlKPrevented = true; } });
  }
  assert.equal(ctrlKPrevented, false, "When L0 modal (#mcBiOverlay) is open, people Ctrl+K must not hijack keyboard");
  assert.equal(pCtx.__reg.configSearch.open, false);

  // Federated search catch clears stale federated results in both app.js and people.js
  assert.match(appCode, /configSearchState\.federated = \{ memories: \[\], people: \[\], nodes: \[\], mode: "", exact_id_hit: false \};\s*configSearchState\.federatedQuery = "";/);
  assert.match(peopleCode, /configSearch\.federated = \{ memories: \[\], people: \[\], nodes: \[\], mode: "", exact_id_hit: false \};\s*configSearch\.federatedQuery = "";/);

  // 4) [P2-9] Dangerous confirmation route parity
  assert.match(appCode, /CONFIRMATION_ROUTES\s*=\s*new Set\(\[[\s\S]*?"\/people\/merge-legacy-bots"/);
  assert.equal(pCtx.__reg.WRITE_CONFIRM_ROUTES.has("memories/batch"), true);
  assert.equal(pCtx.__reg.WRITE_CONFIRM_ROUTES.has("maintenance/summary_orphans/resolve"), true);

  // 5) [P1-19 & P2-10] Zero var(--mono) across all panel CSS & auto-scroll.js escHtml escapes single quotes
  const cssFiles = fs.readdirSync(PANEL_DIR).filter((f) => f.endsWith(".css"));
  assert.ok(cssFiles.length >= 4);
  for (const cssFile of cssFiles) {
    const cssText = fs.readFileSync(path.join(PANEL_DIR, cssFile), "utf8");
    assert.equal(cssText.includes("var(--mono)"), false, `${cssFile} must not reference undefined var(--mono)`);
  }
  const autoScrollCode = fs.readFileSync(path.join(PANEL_DIR, "auto-scroll.js"), "utf8");
  assert.match(autoScrollCode, /"'"\s*:\s*"&#39;"/, "auto-scroll.js escHtml must escape single quotes");
});

test("P1-3: companion:navigate-memory trusted-origin navigation+ack, untrusted-origin rejection, URL deep-links, and zero wildcard postMessage audit", async () => {
  const engine = loadSearchEngine();
  const atlasCode = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  const appCode = fs.readFileSync(APP_JS_PATH, "utf8");

  // 1) Static security audit across ENTIRE pages/记忆面板/ tree: ZERO postMessage(..., "*") or '*'
  const walkFiles = (dir) => {
    const out = [];
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) out.push(...walkFiles(full));
      else if (/\.(js|cjs|mjs|html)$/i.test(entry.name)) out.push(full);
    }
    return out;
  };
  const panelFiles = walkFiles(PANEL_DIR);
  assert.ok(panelFiles.length >= 10, "Expected panel files to audit");
  const wildcardPostMsgRe = /\.postMessage\s*\([^)]*,\s*["']\*["']\s*\)/g;
  for (const filePath of panelFiles) {
    const src = fs.readFileSync(filePath, "utf8");
    const matches = src.match(wildcardPostMsgRe);
    assert.equal(matches, null, `Wildcard postMessage(..., "*") forbidden in ${path.relative(ROOT, filePath)}: ${matches}`);
  }

  // Redline check: atlas-3d.js stays strictly below 46,080 B
  const atlas3dSize = fs.statSync(path.join(PANEL_DIR, "atlas-3d.js")).size;
  assert.ok(atlas3dSize < 46080, `atlas-3d.js size ${atlas3dSize} must stay < 46080 B`);

  // 2) Test Atlas standalone companion:navigate-memory postMessage + origin whitelist + zero listener leak
  const winMessageListeners = new Set();
  const makeNode = (id, tag = "DIV") => {
    const listeners = {};
    const cls = new Set();
    return {
      id,
      tagName: tag,
      hidden: false,
      disabled: false,
      value: "",
      innerHTML: "",
      textContent: "",
      dataset: {},
      style: { setProperty: () => {}, removeProperty: () => {} },
      classList: {
        add: (...a) => a.forEach((x) => cls.add(x)),
        remove: (...a) => a.forEach((x) => cls.delete(x)),
        toggle: (x, f) => (f === undefined ? (cls.has(x) ? cls.delete(x) : cls.add(x)) : (f ? cls.add(x) : cls.delete(x))),
        contains: (x) => cls.has(x),
      },
      setAttribute: () => {},
      removeAttribute: () => {},
      getBoundingClientRect: () => ({ width: 960, height: 600, top: 0, left: 0, right: 960, bottom: 600 }),
      addEventListener: (t, fn) => { (listeners[t] = listeners[t] || []).push(fn); },
      removeEventListener: () => {},
      querySelector: () => null,
      querySelectorAll: () => [],
      appendChild: () => {},
      focus: () => {},
      select: () => {},
      click: () => {},
      getContext: () => ({
        setTransform: () => {},
        clearRect: () => {},
        save: () => {},
        restore: () => {},
        beginPath: () => {},
        arc: () => {},
        fill: () => {},
        stroke: () => {},
        moveTo: () => {},
        lineTo: () => {},
        fillText: () => {},
        measureText: (t) => ({ width: String(t || "").length * 8 }),
        createRadialGradient: () => ({ addColorStop: () => {} }),
      }),
    };
  };
  const elMap = {};
  const getEl = (id, tag) => elMap[id] || (elMap[id] = makeNode(id, tag));
  const sb = {
    console,
    Math,
    Date,
    Set,
    Map,
    Array,
    Object,
    Float32Array,
    Uint8Array,
    Int32Array,
    Promise,
    URL,
    URLSearchParams,
    AbortController,
    performance,
    setTimeout,
    clearTimeout,
    requestAnimationFrame: () => 1,
    cancelAnimationFrame: () => {},
    navigator: { platform: "Win32", userAgent: "Win64" },
    location: { origin: "https://panel.trusted.example", search: "?view=atlas", pathname: "/legacy.html", hash: "" },
    document: {
      documentElement: { dataset: { theme: "dark" }, clientWidth: 1280, clientHeight: 800 },
      activeElement: null,
      getElementById: (id) => getEl(id),
      querySelector: () => null,
      querySelectorAll: () => [],
      createElement: (tag) => makeNode("created_" + tag, String(tag || "DIV").toUpperCase()),
      body: { classList: { add: () => {}, remove: () => {}, toggle: () => {}, contains: () => false } },
      addEventListener: () => {},
      removeEventListener: () => {},
    },
    window: {
      location: { origin: "https://panel.trusted.example", search: "?view=atlas", pathname: "/legacy.html", hash: "" },
      devicePixelRatio: 1,
      innerWidth: 1280,
      innerHeight: 800,
      MemorySearchEngine: engine,
      matchMedia: () => ({ matches: false }),
      getComputedStyle: () => ({ getPropertyValue: () => "" }),
      addEventListener: (t, fn) => { if (t === "message") winMessageListeners.add(fn); },
      removeEventListener: (t, fn) => { if (t === "message") winMessageListeners.delete(fn); },
      setTimeout,
      clearTimeout,
      requestAnimationFrame: () => 1,
      cancelAnimationFrame: () => {},
    },
  };
  sb.self = sb.window;
  vm.runInNewContext(atlasCode, sb);
  const Atlas = sb.window.MemoryAtlasView;

  // Origin whitelist unit checks
  assert.equal(Atlas.isTrustedCompanionOrigin("https://panel.trusted.example"), true, "Same-origin must be allowed");
  assert.equal(Atlas.isTrustedCompanionOrigin("http://127.0.0.1:6185"), true, "127.0.0.1 loopback must be allowed");
  assert.equal(Atlas.isTrustedCompanionOrigin("http://localhost:5173"), true, "localhost loopback must be allowed");
  assert.equal(Atlas.isTrustedCompanionOrigin("http://[::1]:6185"), true, "IPv6 [::1] loopback must be allowed");
  assert.equal(
    Atlas.isTrustedCompanionOrigin("https://map.custom.example", { trustedOrigins: ["https://map.custom.example"] }),
    true,
    "Explicitly configured trustedOrigin must be allowed"
  );
  for (const evilOrigin of [
    "",
    "null",
    "*",
    "https://evil.example.com",
    "http://localhost.evil.com:6185",
    "http://127.0.0.1.evil.com:6185",
    "javascript:alert(1)",
    "file://",
  ]) {
    assert.equal(Atlas.isTrustedCompanionOrigin(evilOrigin), false, `Untrusted origin must be rejected: ${evilOrigin}`);
  }

  // URL deep-link helper check
  const parsedGeo = Atlas.parseGeoDeepLink("?memory_id=cap_kyoto_1&geo_place_id=place_kamo_01", "");
  assert.deepEqual({ ...parsedGeo }, { memoryId: "cap_kyoto_1", geoPlaceId: "place_kamo_01" });

  // Mount Atlas standalone and dispatch trusted vs untrusted message events
  const openedMemories = [];
  const unifiedQueries = [];
  const host = {
    apiGet: async (url) => {
      const u = String(url);
      if (u.startsWith("/search/unified")) {
        unifiedQueries.push(u);
        return { memories: [{ id: "cap_kyoto_1" }] };
      }
      if (u.startsWith("/memory?id=")) {
        return { memory: { id: "cap_kyoto_1", content: "京都鸭川夜景", scope: "private", tags: ["京都"] } };
      }
      if (u.startsWith("/atlas/vector")) {
        return {
          count: 2,
          scope_dict: ["private"],
          type_dict: ["event"],
          columns: {
            id: ["cap_kyoto_1", "mem_other_2"],
            x: [0.1, -0.2],
            y: [0.2, -0.1],
            z: [0.0, 0.0],
            lbl: ["京都鸭川夜景", "其他记忆"],
            t: [0, 0],
            s: [0, 0],
            c: [0, 0],
            d: [2, 2],
            w: [80, 50],
            sal: [80, 50],
            ts: [1750000000, 1750003600],
            em: [0, 0],
            b: [0, 0],
            p: [-1, -1],
            sess: [0, 0],
            st: [0, 0],
          },
          clusters: [{ id: 0, label: "京都旅行", count: 2, cx: 0, cy: 0 }],
          knn_links: [],
        };
      }
      return { nodes: [], edges: [] };
    },
    apiPost: async () => ({}),
    toast: () => {},
    openDrawer: () => {},
    closeDrawer: () => {},
    openMemory: (mid) => { openedMemories.push(mid); },
    state: {},
  };
  sb.window.__MC_ATLAS_HOST__ = host;
  sb.__MC_ATLAS_HOST__ = host;

  const ctrl = Atlas.mount(makeNode("atlasRoot"), null, {
    tab: "vector",
    dim: "2d",
    trustedOrigins: ["https://map.custom.example"],
  });
  await new Promise((r) => setTimeout(r, 35));
  assert.equal(winMessageListeners.size, 1, "Mounted Atlas must register 1 message listener");
  const [msgHandler] = Array.from(winMessageListeners);

  // 2a) Untrusted origin is silently rejected (no focus, no ACK)
  const evilAcks = [];
  await msgHandler({
    origin: "https://evil.example.com",
    data: { type: "companion:navigate-memory", memory_id: "cap_kyoto_1", geo_place_id: "place_kamo_01" },
    source: { postMessage: (msg, origin) => evilAcks.push({ msg, origin }) },
  });
  assert.equal(evilAcks.length, 0, "Untrusted origin must receive 0 ACK postMessages");
  assert.equal(ctrl.getState().selected, null, "Untrusted origin must not change Atlas selection");

  // 2b) Trusted loopback origin navigates to memory_id and replies ACK with exact verified origin
  const okAcks = [];
  await msgHandler({
    origin: "http://127.0.0.1:6185",
    data: { type: "companion:navigate-memory", memory_id: "cap_kyoto_1", geo_place_id: "place_kamo_01" },
    source: { postMessage: (msg, origin) => okAcks.push({ msg, origin }) },
  });
  assert.equal(okAcks.length, 1, "Trusted origin must receive exactly 1 ACK");
  assert.equal(okAcks[0].origin, "http://127.0.0.1:6185", "ACK targetOrigin must be exact verified origin, never '*'");
  assert.deepEqual({ ...okAcks[0].msg }, {
    type: "companion:navigate-memory-ack",
    ok: true,
    memory_id: "cap_kyoto_1",
    geo_place_id: "place_kamo_01",
  });
  assert.ok(ctrl.getState().selected && ctrl.getState().selected.id === "cap_kyoto_1", "Atlas must focus cap_kyoto_1");

  // 2c) Trusted configured origin with geo_place_id only resolves via /search/unified and replies ACK
  const geoAcks = [];
  await msgHandler({
    origin: "https://map.custom.example",
    data: { type: "companion:navigate-memory", geo_place_id: "place_kamo_01" },
    source: { postMessage: (msg, origin) => geoAcks.push({ msg, origin }) },
  });
  assert.equal(geoAcks.length, 1);
  assert.equal(geoAcks[0].origin, "https://map.custom.example");
  assert.deepEqual({ ...geoAcks[0].msg }, {
    type: "companion:navigate-memory-ack",
    ok: true,
    memory_id: "",
    geo_place_id: "place_kamo_01",
  });
  assert.ok(unifiedQueries.some((u) => u.includes("place_kamo_01")), "geo_place_id must query unified search when geo_index absent");

  // 2d) Dispose cleans up the window message listener completely
  ctrl.dispose();
  assert.equal(winMessageListeners.size, 0, "Atlas dispose() must remove window message listener (0 leak)");

  // 3) Test app.js parseUrlViewTarget (?memory_id / ?geo_place_id) + handleCompanionNavigateMessage
  const startMarker = "function currentPageHash()";
  const endMarker = "async function boot()";
  const appStart = appCode.indexOf(startMarker);
  const appEnd = appCode.indexOf(endMarker);
  assert.ok(appStart > 0 && appEnd > appStart);
  const appNavSlice = appCode.slice(appStart, appEnd);

  const goCalls = [];
  const appIntents = [];
  let appSearch = "?memory_id=cap_kyoto_99&geo_place_id=place_kiyomizu";
  const appCtx = {
    URL,
    URLSearchParams,
    compact: (v, f) => String(v ?? "").trim() || (f === undefined ? "" : f),
    currentPageSearch: () => appSearch,
    location: { origin: "https://panel.trusted.example", search: appSearch, hash: "", pathname: "/legacy.html" },
    window: {
      location: { origin: "https://panel.trusted.example", search: appSearch, hash: "", pathname: "/legacy.html" },
      addEventListener: () => {},
      removeEventListener: () => {},
      history: { replaceState: () => {} },
    },
    state: { view: "overview", configModule: "", pendingViewFocus: null },
    configSearchState: { pendingTarget: null },
    VIEWS: { overview: {}, atlas: { hidden: false }, inspect: { hidden: false }, config: { hidden: false } },
    activeAtlasController: null,
    go: async (view, opts) => { goCalls.push({ view, opts }); },
    openMemory: async () => {},
  };
  vm.runInNewContext(
    appNavSlice + "\nthis.__nav = { parseUrlViewTarget, handleCompanionNavigateMessage, isTrustedCompanionOrigin };",
    appCtx
  );

  // URL ?memory_id & ?geo_place_id auto-routes to atlas vector view
  const parsedUrl = appCtx.__nav.parseUrlViewTarget();
  assert.equal(parsedUrl.view, "atlas");
  assert.equal(parsedUrl.options.focusMemory, "cap_kyoto_99");
  assert.equal(parsedUrl.options.geoPlaceId, "place_kiyomizu");

  // Trusted origin message routes to Atlas + sends verified-origin ACK
  const appAcks = [];
  const okApp = await appCtx.__nav.handleCompanionNavigateMessage({
    origin: "http://localhost:6185",
    data: { type: "companion:navigate-memory", memory_id: "cap_kyoto_99", geo_place_id: "place_kiyomizu" },
    source: { postMessage: (msg, origin) => appAcks.push({ msg, origin }) },
  });
  assert.equal(okApp, true);
  assert.equal(goCalls.length, 1);
  assert.equal(goCalls[0].view, "atlas");
  assert.equal(goCalls[0].opts.focusMemory, "cap_kyoto_99");
  assert.equal(goCalls[0].opts.geoPlaceId, "place_kiyomizu");
  assert.equal(appAcks.length, 1);
  assert.equal(appAcks[0].origin, "http://localhost:6185");
  assert.deepEqual({ ...appAcks[0].msg }, {
    type: "companion:navigate-memory-ack",
    ok: true,
    memory_id: "cap_kyoto_99",
    geo_place_id: "place_kiyomizu",
  });

  // When already on Atlas, delegates in-place to activeAtlasController.applyIntent
  appCtx.state.view = "atlas";
  appCtx.activeAtlasController = { applyIntent: async (intent) => { appIntents.push(intent); return true; } };
  const inPlaceAcks = [];
  await appCtx.__nav.handleCompanionNavigateMessage({
    origin: "https://panel.trusted.example",
    data: { type: "companion:navigate-memory", memory_id: "cap_inplace_1" },
    source: { postMessage: (msg, origin) => inPlaceAcks.push({ msg, origin }) },
  });
  assert.equal(appIntents.length, 1);
  assert.equal(appIntents[0].target.memoryId, "cap_inplace_1");
  assert.equal(inPlaceAcks.length, 1);
  assert.equal(inPlaceAcks[0].origin, "https://panel.trusted.example");

  // Untrusted origin in app.js is silently rejected
  const blockedAppAcks = [];
  const blockedOk = await appCtx.__nav.handleCompanionNavigateMessage({
    origin: "https://evil.attacker.example",
    data: { type: "companion:navigate-memory", memory_id: "cap_kyoto_99" },
    source: { postMessage: (msg, origin) => blockedAppAcks.push({ msg, origin }) },
  });
  assert.equal(blockedOk, false);
  assert.equal(blockedAppAcks.length, 0);
  assert.equal(appIntents.length, 1, "Untrusted origin must not invoke applyIntent");
});

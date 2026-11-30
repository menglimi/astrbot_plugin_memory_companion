"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const SCHEMA_PATH = path.join(ROOT, "_conf_schema.json");
const ENGINE_PATH = path.join(PANEL_DIR, "search-engine.js");
const APP_JS = fs.readFileSync(path.join(PANEL_DIR, "app.js"), "utf8");
const APP_CSS = fs.readFileSync(path.join(PANEL_DIR, "app.css"), "utf8");
const PEOPLE_JS = fs.readFileSync(path.join(PANEL_DIR, "people.js"), "utf8");
const PEOPLE_CSS = fs.readFileSync(path.join(PANEL_DIR, "people.css"), "utf8");
const LEGACY_HTML = fs.readFileSync(path.join(PANEL_DIR, "legacy.html"), "utf8");

const engine = require(ENGINE_PATH);
const realSchema = JSON.parse(fs.readFileSync(SCHEMA_PATH, "utf8"));

function loadSanitizeCustomCssFromApp() {
  const start = APP_JS.indexOf("function sanitizeCustomCss(");
  const end = APP_JS.indexOf("function applyDensity(", start);
  assert.ok(start > 0 && end > start);
  const ctx = {};
  vm.runInNewContext(APP_JS.slice(start, end) + "\nthis.sanitizeCustomCss = sanitizeCustomCss;", ctx);
  return ctx.sanitizeCustomCss;
}

function loadConfigSlice() {
  const startMarker = APP_JS.includes("/* ============================================================\r\n   视图：模块配置")
    ? "/* ============================================================\r\n   视图：模块配置"
    : "/* ============================================================\n   视图：模块配置";
  const endMarker = APP_JS.includes("/* ============================================================\r\n   视图：权限拓扑")
    ? "/* ============================================================\r\n   视图：权限拓扑"
    : "/* ============================================================\n   视图：权限拓扑";
  const startIdx = APP_JS.indexOf(startMarker);
  const endIdx = APP_JS.indexOf(endMarker);
  assert.ok(startIdx > 0 && endIdx > startIdx);
  const slice = APP_JS.slice(startIdx, endIdx);
  const views = {};
  const goCalls = [];
  const state = {
    view: "overview",
    group: "overview",
    theme: "dark",
    mode: "standard",
    density: "comfortable",
    customCss: "",
    configSchema: { schema: realSchema, values: { appearance: { theme: "月白", ui_style: "人物" } } },
    configModule: "appearance",
    pendingViewFocus: null,
  };
  const sandbox = {
    window: { MemorySearchEngine: engine, setTimeout: () => 1, clearTimeout: () => {}, matchMedia: () => ({ matches: false }) },
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: {
      activeElement: null,
      documentElement: { dataset: { theme: "dark", palette: "yuebai", density: "comfortable" } },
      contains: () => true,
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener: () => {},
      createElement: () => ({ addEventListener: () => {}, classList: { add: () => {}, remove: () => {}, toggle: () => {} }, setAttribute: () => {} }),
      body: { appendChild: () => {} },
    },
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => false,
    state,
    NAV: [
      { id: "overview", label: "总览", icon: "gauge", views: ["overview"] },
      { id: "library", label: "记忆库", icon: "library", views: ["navigate", "inspect", "core", "botlife"] },
      { id: "settings", label: "设置", icon: "sliders", views: ["config", "prompts", "performance", "acl"] },
    ],
    VIEWS: views,
    defineView: (id, cfg) => { views[id] = Object.assign({ id }, cfg); },
    $: () => null,
    $$: () => [],
    esc: engine.escapeHtml,
    compact: (v, fb) => { const t = String(v ?? "").trim(); return t || (fb === undefined ? "" : fb); },
    clip: (v, max) => String(v ?? "").slice(0, max),
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    icon: (name) => `<i>${name}</i>`,
    card: (t, s, b, a) => `<section class="card"><h3>${t}</h3>${b}${a || ""}</section>`,
    emptyState: (t) => `<div class="empty">${t}</div>`,
    apiGet: async () => state.configSchema,
    apiPost: async () => ({ ok: true }),
    withBusy: async (_t, fn) => fn(),
    toast: () => {},
    invalidatePool: () => {},
    syncPalette: () => {},
    sanitizeCustomCss: loadSanitizeCustomCssFromApp(),
    go: async (view, opts) => { goCalls.push({ view, opts, module: state.configModule, focus: state.pendingViewFocus }); state.view = view; },
  };
  views.overview = { id: "overview", title: "总览", navLabel: "总览", hint: "总览" };
  views.inspect = { id: "inspect", title: "记忆检查", navLabel: "记忆检查", hint: "按范围筛选记忆" };
  views.prompts = { id: "prompts", title: "提示词模板", navLabel: "提示词模板", hint: "可视化微调总结与提取提示词" };
  views.performance = { id: "performance", title: "性能调优", navLabel: "性能调优", hint: "性能调优" };
  views.acl = { id: "acl", title: "权限拓扑", navLabel: "权限拓扑", hint: "权限拓扑" };

  vm.runInNewContext(
    slice + "\nthis.__exports = { buildConfigSearchCatalog, runConfigSearchQuery, activateConfigSearchHit, studioSanitizeCss, renderAppearanceStudioSection, STUDIO_PALETTE_LIST };",
    sandbox
  );
  return { exports: sandbox.__exports, views, state, goCalls };
}

test("Ctrl+K indexes prompt templates, batch operations, appearance studio, density, and custom CSS", async () => {
  const rt = loadConfigSlice();
  const data = rt.state.configSchema;
  const { catalog } = rt.exports.buildConfigSearchCatalog(data);
  const index = engine.prepare(catalog, {
    getTitle: (it) => it.title,
    getDesc: (it) => it.desc,
    getKey: (it) => it.key,
    getGroup: (it) => it.group,
    getAliases: (it) => it.aliases,
    getPriority: (it) => it.priority,
  });

  const queries = [
    ["提示词模板管理", "prompts.templates"],
    ["批量操作", "inspect.batch"],
    ["外观工坊", "appearance.studio"],
    ["紧凑密度", "appearance.density"],
    ["自定义 CSS", "appearance.custom_css"],
  ];
  for (const [q, expectedKey] of queries) {
    const hits = engine.search(index, q, { limit: 10 });
    assert.ok(hits.some((h) => h.item.key === expectedKey), `查询「${q}」应命中 ${expectedKey}`);
  }

  // Activating appearance.density switches configModule to appearance and records pending focus.
  const densityHit = engine.search(index, "紧凑密度", { limit: 5 }).find((h) => h.item.key === "appearance.density");
  assert.ok(densityHit);
  await rt.exports.activateConfigSearchHit(densityHit);
  assert.equal(rt.state.configModule, "appearance");
  assert.equal(rt.goCalls.length, 1);
  assert.equal(rt.goCalls[0].view, "config");
  assert.equal(rt.goCalls[0].focus.target, "density");
});

test("Appearance Studio Pro renders all 14 palettes, density toggle, import/export, and sanitized CSS editor", () => {
  const rt = loadConfigSlice();
  assert.equal(rt.exports.STUDIO_PALETTE_LIST.length, 14);
  const html = rt.views.config.render(rt.state.configSchema);
  assert.ok(html.includes('id="appearanceStudioCard"'));
  assert.ok(html.includes('data-studio-density="comfortable"'));
  assert.ok(html.includes('data-studio-density="compact"'));
  assert.ok(html.includes('id="studioExportBtn"'));
  assert.ok(html.includes('id="studioImportFileBtn"'));
  assert.ok(html.includes('id="studioCustomCssInput"'));
  assert.ok(html.includes('id="studioClearCssBtn"'));
  for (const p of rt.exports.STUDIO_PALETTE_LIST) {
    assert.ok(html.includes(`data-studio-palette="${p.key}"`), `外观工坊应保留色板 ${p.name} (${p.key})`);
  }

  // Custom CSS sanitizer uses true fixpoint loop & CSS escape decoding to neutralize obfuscations.
  const sanitized = rt.exports.studioSanitizeCss(
    "@import url('x'); @im/**/port url('y'); @\\69 mport url('z'); @im//**/*a*/**//port url('w'); " +
    ".a { color: var(--text); width: ex/**/pression(1); height: \\65 xpression(2); " +
    "background: url(\\6a avascript:alert(1)); list-style-image: url(data:image/svg+xml,<svg onload=alert(1)>); } " +
    "</</</</</stylestylestylestylestyle><script>x</script>"
  );
  assert.ok(!/@import/i.test(sanitized));
  assert.ok(!/javascript:/i.test(sanitized));
  assert.ok(!/expression\(/i.test(sanitized));
  assert.ok(!/data:image\/svg\+xml/i.test(sanitized));
  assert.ok(!/<\/style|<script/i.test(sanitized));
  assert.ok(sanitized.includes("color: var(--text)"));
});

test("Prompt draft client validator enforces JSON contract, allows plain JSON braces on non-placeholder templates, and guards placeholders", () => {
  const start = APP_JS.indexOf("function validatePromptDraftClient(");
  const end = APP_JS.indexOf('defineView("prompts",', start);
  assert.ok(start > 0 && end > start);
  const ctx = { int: (v) => Math.round(Number(v) || 0), fmtInt: (v) => String(v) };
  vm.runInNewContext(APP_JS.slice(start, end) + "\nthis.validate = validatePromptDraftClient;", ctx);

  const sysTpl = { id: "summary_system", requires_json: true, max_chars: 4000, allowed_placeholders: [] };
  assert.equal(ctx.validate("", sysTpl).ok, false);
  assert.equal(ctx.validate("不要 JSON，请输出普通文本", sysTpl).ok, false);
  // Plain single-brace JSON examples are allowed directly when template has no dynamic placeholders.
  const validSys = ctx.validate('你是长期记忆整理器，必须严格输出 JSON 对象，如 {"summary": "ok"}。', sysTpl);
  assert.equal(validSys.ok, true);
  assert.equal(validSys.warnings.length, 0);

  const guidanceTpl = {
    id: "summary_user_guidance",
    requires_json: true,
    max_chars: 4000,
    allowed_placeholders: ["{session_label}", "{timezone}"],
  };
  assert.equal(ctx.validate("包含未闭合 {brace", guidanceTpl).ok, false);
  assert.equal(ctx.validate("整理 {session_label} ({timezone}) 的回忆，{{保留字面括号}}。", guidanceTpl).ok, true);
  assert.equal(ctx.validate("非法占位符 {user_token}", guidanceTpl).ok, false);
});

test("applyDensity and applyCustomCss propagate persistence errors and /memories/batch is in CONFIRMATION_ROUTES", async () => {
  assert.ok(APP_JS.includes('"/memories/batch"'));
  const confStart = APP_JS.indexOf("const CONFIRMATION_ROUTES = new Set([");
  const confEnd = APP_JS.indexOf("]);", confStart);
  assert.ok(APP_JS.slice(confStart, confEnd).includes('"/memories/batch"'));

  const fnStart = APP_JS.indexOf("function sanitizeCustomCss(");
  const fnEnd = APP_JS.indexOf("function downloadTextFile(", fnStart);
  const state = { density: "comfortable", customCss: "" };
  const ctx = {
    state,
    DENSITY_KEY: "mc_density",
    CUSTOM_CSS_KEY: "mc_css",
    compact: (v) => String(v ?? "").trim(),
    document: {
      documentElement: { dataset: {} },
      head: { appendChild: () => {} },
      getElementById: () => null,
      createElement: () => ({ id: "", textContent: "" }),
    },
    window: { localStorage: { setItem: () => {}, removeItem: () => {} }, dispatchEvent: () => {} },
    CustomEvent: function CustomEvent(n, o) { this.type = n; this.detail = o && o.detail; },
    apiPost: async () => { throw new Error("HTTP 403 admin_required"); },
  };
  vm.runInNewContext(APP_JS.slice(fnStart, fnEnd) + "\nthis.applyDensity = applyDensity; this.applyCustomCss = applyCustomCss;", ctx);
  await assert.rejects(() => ctx.applyDensity("compact", { persist: true }), /403/);
  await assert.rejects(() => ctx.applyCustomCss(".a{font-size:13px}", { persist: true }), /403/);
});

test("people.js consumes density and sanitized custom CSS from /ui-preferences without localStorage", async () => {
  assert.ok(!PEOPLE_JS.includes("localStorage"));
  assert.ok(!PEOPLE_JS.includes("sessionStorage"));

  const styleNodes = new Map();
  const root = { dataset: { theme: "dark" } };
  const start = PEOPLE_JS.indexOf("function sanitizeCustomCss(");
  const end = PEOPLE_JS.indexOf("function esc(", start);
  assert.ok(start > 0 && end > start);

  const state = { theme: "dark", palette: "", density: "comfortable", customCss: "", explicitTheme: "", manualThemeToggled: false };
  const ctx = {
    state,
    document: {
      documentElement: root,
      head: { appendChild: (el) => { styleNodes.set(el.id, el); } },
      getElementById: (id) => styleNodes.get(id) || null,
      createElement: () => ({ id: "", textContent: "" }),
    },
    applyPalette: (p) => { state.palette = p; },
    applyTheme: (t) => { state.theme = t; },
    request: async () => ({
      palette: "qingming",
      dark_mode: false,
      dark_mode_saved: true,
      density: "compact",
      custom_css: "@import url('bad'); .card { letter-spacing: 0.01em; }",
    }),
  };
  vm.runInNewContext(PEOPLE_JS.slice(start, end) + "\nthis.loadPreferences = loadPreferences;", ctx);
  await ctx.loadPreferences();

  assert.equal(state.density, "compact");
  assert.equal(root.dataset.density, "compact");
  assert.equal(styleNodes.has("mcCustomUserCss"), true);
  const injected = styleNodes.get("mcCustomUserCss").textContent;
  assert.ok(!/@import/i.test(injected));
  assert.ok(injected.includes(".card { letter-spacing: 0.01em; }"));
});

test("legacy.html boot script restores density & sanitized custom CSS and new CSS has 0 #hex / 0 backdrop-filter / mobile safety", () => {
  assert.ok(LEGACY_HTML.includes("memory_companion_density"));
  assert.ok(LEGACY_HTML.includes("memory_companion_custom_css"));
  assert.ok(LEGACY_HTML.includes("mcCustomUserCss"));

  const sec9 = APP_CSS.slice(APP_CSS.indexOf("/* ---------- 9."));
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(sec9), "app.css 第 9 节不应出现硬编码 #hex");
  assert.ok(!/backdrop-filter/i.test(sec9), "app.css 第 9 节不应出现 backdrop-filter");
  assert.ok(sec9.includes("grid-template-columns: minmax(0, 1fr);"));
  assert.ok(sec9.includes("calc(64px + env(safe-area-inset-bottom))"));

  const peopleCompact = PEOPLE_CSS.slice(
    PEOPLE_CSS.indexOf(':root[data-density="compact"]'),
    PEOPLE_CSS.indexOf("@media (max-width: 720px)")
  );
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(peopleCompact));
  assert.ok(!/backdrop-filter/i.test(peopleCompact));
});

test("@keyframes shell-reveal ends with transform: none and #inspectBatchBar portals cleanly to document.body", () => {
  const revealMatch = APP_CSS.match(/@keyframes\s+shell-reveal\s*\{([\s\S]*?)\r?\n\}/);
  assert.ok(revealMatch, "应存在 @keyframes shell-reveal");
  const revealBody = revealMatch[1];
  assert.match(revealBody, /100%\s*\{[^}]*transform:\s*none\s*;/, "shell-reveal 结束帧必须为 transform: none，避免困住 position: fixed 后代");
  assert.ok(!/100%\s*\{[^}]*translateY\(0\)/.test(revealBody), "shell-reveal 100% 不得保留 translateY(0)");

  // Verify inspect.mount portals #inspectBatchBar directly under document.body & go() cleans it up on view switch.
  assert.ok(APP_JS.includes("function removeFloatingBatchBar("));
  assert.ok(APP_JS.includes('if (viewId !== "inspect" && typeof removeFloatingBatchBar === "function") removeFloatingBatchBar();'));
  assert.ok(APP_JS.includes("document.body.appendChild(batchBarEl);"));

  // Runtime check on removeFloatingBatchBar: removes only body-portaled #inspectBatchBar without touching other nodes.
  const fnStart = APP_JS.indexOf("function removeFloatingBatchBar(");
  const fnEnd = APP_JS.indexOf("async function go(", fnStart);
  assert.ok(fnStart > 0 && fnEnd > fnStart);
  const removed = [];
  const barNode = { id: "inspectBatchBar", parentNode: null };
  const body = {
    querySelector: (sel) => (sel === ":scope > #inspectBatchBar" ? barNode : null),
    removeChild: (el) => { removed.push(el); el.parentNode = null; },
  };
  barNode.parentNode = body;
  const ctx = { document: { body, getElementById: () => barNode } };
  vm.runInNewContext(APP_JS.slice(fnStart, fnEnd) + "\nthis.removeFloatingBatchBar = removeFloatingBatchBar;", ctx);
  ctx.removeFloatingBatchBar();
  assert.equal(removed.length, 1);
  assert.equal(removed[0], barNode);
  assert.equal(barNode.parentNode, null);
});

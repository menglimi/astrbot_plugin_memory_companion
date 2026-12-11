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
const APP_JS_PATH = path.join(PANEL_DIR, "app.js");
const APP_CSS_PATH = path.join(PANEL_DIR, "app.css");

const engine = require(ENGINE_PATH);
const realSchema = JSON.parse(fs.readFileSync(SCHEMA_PATH, "utf8"));

function loadConfigSlice() {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const startMarker = "/* ============================================================\r\n   视图：模块配置";
  const startAlt = "/* ============================================================\n   视图：模块配置";
  const startIdx = appSource.indexOf(startMarker) >= 0 ? appSource.indexOf(startMarker) : appSource.indexOf(startAlt);
  const endMarker = "/* ============================================================\r\n   视图：权限拓扑";
  const endAlt = "/* ============================================================\n   视图：权限拓扑";
  const endIdx = appSource.indexOf(endMarker) >= 0 ? appSource.indexOf(endMarker) : appSource.indexOf(endAlt);
  assert.ok(startIdx > 0 && endIdx > startIdx);
  const slice = appSource.slice(startIdx, endIdx);
  const views = {};
  const state = { view: "config", group: "settings", theme: "light", mode: "standard", configSchema: null, configModule: "memory_summary" };
  const sandbox = {
    window: { MemorySearchEngine: engine, setTimeout: () => 1, clearTimeout: () => {}, matchMedia: () => ({ matches: false }) },
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: { activeElement: null, contains: () => true, querySelector: () => null, querySelectorAll: () => [], addEventListener: () => {}, createElement: () => ({ addEventListener: () => {}, classList: { add: () => {}, remove: () => {}, toggle: () => {} }, setAttribute: () => {} }), body: { appendChild: () => {} } },
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => false,
    state,
    NAV: [{ id: "settings", label: "设置", icon: "sliders", views: ["config"] }],
    VIEWS: views,
    defineView: (id, cfg) => { views[id] = Object.assign({ id }, cfg); },
    $: () => null,
    $$: () => [],
    esc: engine.escapeHtml,
    compact: (v, fallback) => { const t = String(v ?? "").trim(); return t || (fallback === undefined ? "" : fallback); },
    clip: (v, max) => { const t = String(v ?? "").trim(); return t.length > max ? t.slice(0, max) + "…" : t; },
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    icon: (name, cls) => `<span class="${cls || "nav-icon"}">${name}</span>`,
    card: (title, sub, body, actions, extra) => `<section class="card ${extra || ""}"><h3>${engine.escapeHtml(title)}</h3>${body || ""}</section>`,
    emptyState: (t, s) => `<div class="empty"><b>${engine.escapeHtml(t)}</b><span>${engine.escapeHtml(s)}</span></div>`,
    apiGet: async () => state.configSchema,
    apiPost: async () => ({ ok: true }),
    withBusy: async (_t, fn) => fn(),
    toast: () => {},
    invalidatePool: () => {},
    syncPalette: () => {},
    go: async () => {},
  };
  vm.runInNewContext(
    slice + "\nthis.__exports = { CONFIG_COMMON_KEYS, CONFIG_CHOICE_CARDS, STRUCTURED_OUTPUT_MODE_CHOICES, THINKING_MODE_CHOICES, renderStructuredOutputStatusStrip, buildConfigSearchCatalog, runConfigSearchQuery };",
    sandbox
  );
  return { exports: sandbox.__exports, views, state };
}

test("memory_summary view renders structured_output_mode and thinking_mode choice cards and live per-provider resolved tier badges", () => {
  const { exports: ex, views, state } = loadConfigSlice();
  assert.ok(ex.CONFIG_COMMON_KEYS.memory_summary.includes("structured_output_mode"));
  assert.ok(ex.CONFIG_COMMON_KEYS.memory_summary.includes("thinking_mode"));
  assert.ok(ex.CONFIG_COMMON_KEYS.memory_capture.includes("write_gate_engine"));
  assert.ok(ex.CONFIG_COMMON_KEYS.maintenance_decay.includes("memory_decay_timeout_seconds"));
  assert.ok(ex.CONFIG_CHOICE_CARDS["memory_summary.structured_output_mode"]);
  assert.ok(ex.CONFIG_CHOICE_CARDS["memory_summary.thinking_mode"]);
  assert.equal(realSchema.memory_summary.items.thinking_mode.default, "inherit");

  state.configModule = "memory_summary";
  const html = views.config.render({
    schema: realSchema,
    values: { memory_summary: { structured_output_mode: "auto", thinking_mode: "inherit" } },
    protected_keys: [],
    protected_modules: [],
    structured_output_status: {
      mode: "auto",
      providers: [
        { provider_id: "oai-primary", model: "gpt-4o-mini", dialect: "openai", resolved_tier: "L1_json_schema", tier_label: "L1 严格 Schema", downgraded: false },
        { provider_id: "relay-<xss>", model: "deepseek-chat", dialect: "openai", resolved_tier: "L2_json_object", tier_label: "L2 JSON 对象", downgraded: true },
        { provider_id: "gem-backup", model: "", dialect: "compat", resolved_tier: "pending", tier_label: "待探测", downgraded: false },
      ],
    },
  });

  assert.match(html, /data-choice-group="structured_output_mode"/);
  assert.match(html, /data-choice-group="thinking_mode"/);
  assert.match(html, /跟随提供商设置/);
  assert.match(html, /智能省流/);
  assert.match(html, /data-structured-status-panel/);
  assert.match(html, /L1 严格 Schema/);
  assert.match(html, /L2 JSON 对象 · 已自动降级/);
  assert.match(html, /待探测/);
  assert.ok(!html.includes("<xss>"), "must escape XSS in provider_id");
  assert.ok(html.includes("relay-&lt;xss&gt;"));
});

test("Ctrl+K global search resolves structured_output_mode, write_gate_engine, and memory_decay_timeout_seconds", () => {
  const { exports: ex } = loadConfigSlice();
  const { catalog } = ex.buildConfigSearchCatalog({
    schema: realSchema,
    values: {},
    protected_keys: [],
    protected_modules: [],
  });
  const index = engine.prepare(catalog, {
    getTitle: (it) => it.title,
    getDesc: (it) => it.desc,
    getKey: (it) => it.key,
    getGroup: (it) => it.group,
    getAliases: (it) => it.aliases,
    getPriority: (it) => it.priority,
  });

  const checks = [
    ["结构化输出模式", "memory_summary.structured_output_mode"],
    ["json_schema", "memory_summary.structured_output_mode"],
    ["总结思考强度", "memory_summary.thinking_mode"],
    ["thinking_mode", "memory_summary.thinking_mode"],
    ["write_gate_engine", "memory_capture.write_gate_engine"],
    ["写入门控", "memory_capture.write_gate_engine"],
    ["衰减超时", "maintenance_decay.memory_decay_timeout_seconds"],
  ];
  for (const [query, expectedKey] of checks) {
    const hits = engine.search(index, query, { limit: 8 });
    assert.ok(
      hits.some((h) => h.item.key === expectedKey),
      `Ctrl+K 查询「${query}」应命中 ${expectedKey}，实际命中：${hits.map((h) => h.item.key).join(", ")}`
    );
  }
});

test("new .mc-structured-* and .mc-tier-badge CSS rules use design tokens only (0 #hex, 0 rgb/rgba, 0 backdrop-filter)", () => {
  const css = fs.readFileSync(APP_CSS_PATH, "utf8");
  const start = css.indexOf(".mc-structured-status-card");
  assert.ok(start > 0);
  const end = css.indexOf("/* ---------- 3.", start);
  const block = css.slice(start, end > start ? end : start + 2500);
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(block), "must not contain hardcoded hex colors");
  assert.ok(!/\brgba?\s*\(/i.test(block), "must not contain hardcoded rgb/rgba colors");
  assert.ok(!/backdrop-filter\s*:/i.test(block), "must not use backdrop-filter");
});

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
const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
const cssSource = fs.readFileSync(APP_CSS_PATH, "utf8");

function loadExternalConsoleSlice() {
  const start = appSource.indexOf("const EXTERNAL_API_KEY_PRESETS = {");
  const end = appSource.indexOf('defineView("external",');
  assert.ok(start > 0 && end > start, "应能在 app.js 中定位外部 API 控制台区块");
  const slice = appSource.slice(start, end);
  const sandbox = {
    window: { location: { protocol: "http:", origin: "http://127.0.0.1:6185" } },
    document: { activeElement: null, body: { appendChild: () => {} }, addEventListener: () => {} },
    esc: engine.escapeHtml,
    compact: (v, fallback) => {
      const t = String(v ?? "").trim();
      return t || (fallback === undefined ? "" : fallback);
    },
    int: (v) => Number.parseInt(v, 10) || 0,
    fmtDate: (v) => String(v || "-"),
    card: (title, sub, body, actions, extra) =>
      `<section class="card ${extra || ""}"><div class="card-head"><div><h3>${engine.escapeHtml(title)}</h3>` +
      `<div class="card-sub">${engine.escapeHtml(sub)}</div></div><div class="card-head-actions">${actions || ""}</div></div>${body || ""}</section>`,
    $: () => null,
    $$: () => [],
  };
  vm.runInNewContext(
    slice +
      "\nthis.__exports = { EXTERNAL_API_KEY_PRESETS, EXTERNAL_API_CONFIG_TABS, externalApiState, externalApiEndpointUrl, externalApiMcpUrl, externalApiOpenApiUrl, externalApiScriptPath, buildStreamableHttpMcpSnippet, buildMcpClientSnippet, buildCodexConfigSnippet, buildHttpCurlSnippet, buildHarnessAgentsRuleSnippet, buildHarnessConfigByTab, renderExternalApiSelfTest, renderExternalApiKeyRow, renderExternalApiAuditRow, renderExternalApiConsole };",
    sandbox
  );
  return sandbox.__exports;
}

function loadConfigSearchSlice() {
  const start =
    appSource.indexOf("/* ============================================================\r\n   视图：模块配置") >= 0
      ? appSource.indexOf("/* ============================================================\r\n   视图：模块配置")
      : appSource.indexOf("/* ============================================================\n   视图：模块配置");
  const end =
    appSource.indexOf("/* ============================================================\r\n   视图：权限拓扑") >= 0
      ? appSource.indexOf("/* ============================================================\r\n   视图：权限拓扑")
      : appSource.indexOf("/* ============================================================\n   视图：权限拓扑");
  assert.ok(start > 0 && end > start);
  const slice = appSource.slice(start, end);
  const views = {};
  const sandbox = {
    window: {
      MemorySearchEngine: engine,
      setTimeout: () => 1,
      clearTimeout: () => {},
      matchMedia: () => ({ matches: false }),
    },
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: {
      activeElement: null,
      contains: () => true,
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener: () => {},
    },
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => false,
    state: { view: "overview", configSchema: null, configModule: "appearance" },
    NAV: [
      { id: "bridge", label: "联动", icon: "link", views: ["companion", "external"] },
      { id: "settings", label: "设置", icon: "sliders", views: ["config", "performance", "acl"] },
    ],
    VIEWS: views,
    defineView: (id, cfg) => {
      views[id] = Object.assign({ id }, cfg);
    },
    $: () => null,
    $$: () => [],
    esc: engine.escapeHtml,
    compact: (v, fallback) => {
      const t = String(v ?? "").trim();
      return t || (fallback === undefined ? "" : fallback);
    },
    clip: (v, max) => String(v || "").slice(0, max),
    fmtInt: (v) => String(v || 0),
    icon: (name) => `<span>${name}</span>`,
    card: (t, s, b) => `<section>${t}${s}${b}</section>`,
    emptyState: (t) => `<div>${t}</div>`,
    apiGet: async () => ({}),
    apiPost: async () => ({}),
    withBusy: async (_t, fn) => fn(),
    toast: () => {},
    invalidatePool: () => {},
    syncPalette: () => {},
    go: async () => {},
  };
  views.external = {
    id: "external",
    title: "外部接口与 MCP 桥接",
    navLabel: "外部接口",
    hint: "外部 API 与 MCP 桥接",
  };
  vm.runInNewContext(
    slice + "\nthis.__exports = { MODULE_LABELS, CONFIG_COMMON_KEYS, buildConfigSearchCatalog };",
    sandbox
  );
  sandbox.__exports.CONFIG_SEARCH_SHORTCUTS = engine.getPanelSearchEntries();
  return sandbox.__exports;
}

test("external_api schema & Ctrl+K search index expose MCP bridge, loopback host/port, and pure-Chinese module label", () => {
  assert.ok(realSchema.external_api, "schema 应包含 external_api 模块");
  assert.equal(realSchema.external_api.items.enabled.default, false, "external_api.enabled 默认必须关闭");
  assert.equal(realSchema.external_api.items.listen_host.default, "127.0.0.1", "listen_host 默认必须为 127.0.0.1");
  assert.equal(realSchema.external_api.items.listen_port.default, 18765, "listen_port 默认必须为 18765");
  assert.equal(realSchema.external_api.items.allow_remote.default, false, "external_api.allow_remote 默认必须仅回环");
  assert.equal(realSchema.external_api.items.default_write_limit_rpm.default, 20, "default_write_limit_rpm 默认必须为 20");

  const cfg = loadConfigSearchSlice();
  assert.equal(cfg.MODULE_LABELS.external_api, "外部记忆接口");
  assert.doesNotMatch(cfg.MODULE_LABELS.external_api, /[A-Za-z_]/, "MODULE_LABELS 必须为纯中文");
  assert.deepEqual(Array.from(cfg.CONFIG_COMMON_KEYS.external_api), [
    "enabled",
    "listen_host",
    "listen_port",
    "allow_remote",
    "default_rate_limit_rpm",
    "default_write_limit_rpm",
    "audit_retention_days",
  ]);

  const built = cfg.buildConfigSearchCatalog({
    schema: realSchema,
    values: {},
    protected_keys: ["external_api.enabled", "external_api.allow_remote"],
    protected_modules: ["visibility"],
  });
  const index = engine.prepare(built.catalog, {
    getTitle: (it) => it.title,
    getDesc: (it) => it.desc,
    getKey: (it) => it.key,
    getGroup: (it) => it.group,
    getAliases: (it) => it.aliases,
    getPriority: (it) => it.priority,
  });

  for (const query of ["外部记忆 API", "MCP 桥接", "Streamable HTTP MCP", "写入限流", "OpenAPI", "Harness 协作规则", "default_write_limit_rpm", "API Key"]) {
    const hits = engine.search(index, query, { limit: 10 });
    assert.ok(
      hits.some((h) => h.item.key === "external_api.console" || h.item.key.startsWith("external_api")),
      `Ctrl+K 搜索 "${query}" 应命中外部记忆 API / MCP 桥接`
    );
  }
});

test("5 harness config tabs generate Streamable HTTP MCP, Stdio MCP, unified Codex TOML, HTTP/OpenAPI cURL, and AGENTS.md rules", () => {
  const ui = loadExternalConsoleSlice();
  assert.equal(ui.externalApiState.configTab, "mcp_http", "默认标签应为 Streamable HTTP MCP");
  assert.equal(ui.externalApiEndpointUrl(""), "http://127.0.0.1:18765/external/v1");
  assert.equal(ui.externalApiMcpUrl(""), "http://127.0.0.1:18765/mcp");
  assert.equal(ui.externalApiOpenApiUrl(""), "http://127.0.0.1:18765/external/v1/openapi.json");
  assert.equal(
    ui.externalApiEndpointUrl({ listener_url: "http://127.0.0.1:19999/external/v1" }),
    "http://127.0.0.1:19999/external/v1"
  );
  assert.equal(
    ui.externalApiMcpUrl({ mcp_http_url: "http://127.0.0.1:19999/mcp" }),
    "http://127.0.0.1:19999/mcp"
  );

  const endpoint = "http://127.0.0.1:18765/external/v1";
  const mcpUrl = "http://127.0.0.1:18765/mcp";
  const openapiUrl = "http://127.0.0.1:18765/external/v1/openapi.json";
  const token = "mc_sk_example_token_123456";
  const winPath = "D:\\AstrBot\\data\\plugins\\astrbot_plugin_memory_companion\\scripts\\memory_mcp_server.py";

  // Tab 1 (Default): Streamable HTTP MCP (zero script path needed)
  const rawHttpMcp = ui.buildStreamableHttpMcpSnippet(mcpUrl, token);
  const parsedHttpMcp = JSON.parse(rawHttpMcp);
  const httpServer = parsedHttpMcp.mcpServers["memory-companion"];
  assert.equal(httpServer.type, "http");
  assert.equal(httpServer.url, mcpUrl);
  assert.equal(httpServer.headers.Authorization, "Bearer " + token);

  // Tab 2: Stdio MCP (local python stdlib script) — unified MEMORY_COMPANION_API_URL
  const rawJson = ui.buildMcpClientSnippet(endpoint, token, winPath, { readOnly: true });
  const parsed = JSON.parse(rawJson);
  const server = parsed.mcpServers["memory-companion"];
  assert.equal(server.command, "python");
  assert.equal(server.args[0], "D:/AstrBot/data/plugins/astrbot_plugin_memory_companion/scripts/memory_mcp_server.py");
  assert.equal(server.args[1], "--read-only");
  assert.equal(server.env.MEMORY_COMPANION_API_URL, endpoint);
  assert.equal(server.env.MEMORY_COMPANION_API_KEY, token);

  // Tab 3: Codex config.toml — multi-line sub-table & unified MEMORY_COMPANION_API_URL (no legacy mismatch!)
  const toml = ui.buildCodexConfigSnippet(endpoint, token, winPath, { readOnly: false });
  assert.match(toml, /\[mcp_servers\.memory_companion\]/);
  assert.match(toml, /command = "python"/);
  assert.match(toml, /D:\/AstrBot\/data\/plugins\/astrbot_plugin_memory_companion\/scripts\/memory_mcp_server\.py/);
  assert.match(toml, /\[mcp_servers\.memory_companion\.env\]/);
  assert.doesNotMatch(toml, /^env\s*=\s*\{/m, "Codex TOML 应拆分为多行 [mcp_servers.memory_companion.env] 子表以避免横向溢出");
  assert.match(toml, /MEMORY_COMPANION_API_URL = "http:\/\/127\.0\.0\.1:18765\/external\/v1"/);
  assert.doesNotMatch(toml, /MEMORY_COMPANION_URL\s*=/, "环境变量名应全标签统一为 MEMORY_COMPANION_API_URL");
  assert.match(toml, /MEMORY_COMPANION_API_KEY = "mc_sk_example_token_123456"/);

  // Tab 4: HTTP / OpenAPI (DSH / cURL)
  const curl = ui.buildHttpCurlSnippet(endpoint, token, openapiUrl);
  assert.match(curl, /http:\/\/127\.0\.0\.1:18765\/external\/v1\/health/);
  assert.match(curl, /\/context/);
  assert.match(curl, /\/recall/);
  assert.match(curl, /http:\/\/127\.0\.0\.1:18765\/external\/v1\/openapi\.json/);
  assert.match(curl, /Authorization: Bearer mc_sk_example_token_123456/);

  // Tab 5: Harness collaboration rules (AGENTS.md / CLAUDE.md)
  const rulesFull = ui.buildHarnessAgentsRuleSnippet({ readOnly: false });
  assert.match(rulesFull, /memory_scopes/);
  assert.match(rulesFull, /memory_context/);
  assert.match(rulesFull, /memory_recall/);
  assert.match(rulesFull, /memory_timeline/);
  assert.match(rulesFull, /memory_get/);
  assert.match(rulesFull, /memory_remember/);
  assert.match(rulesFull, /memory_update/);
  assert.match(rulesFull, /memory_core_blocks/);
  const rulesRo = ui.buildHarnessAgentsRuleSnippet({ readOnly: true });
  assert.match(rulesRo, /只读模式/);

  // Dispatcher covers all 5 tabs
  assert.equal(ui.EXTERNAL_API_CONFIG_TABS.length, 5);
  assert.deepStrictEqual(
    Array.from(ui.EXTERNAL_API_CONFIG_TABS, (t) => t.id),
    ["mcp_http", "mcp_json", "codex_toml", "http_curl", "agents_md"]
  );
  assert.equal(ui.buildHarnessConfigByTab("mcp_http", endpoint, token, winPath, { mcpHttpUrl: mcpUrl }), rawHttpMcp);
  assert.equal(ui.buildHarnessConfigByTab("codex_toml", endpoint, token, winPath), toml);
  assert.equal(ui.buildHarnessConfigByTab("http_curl", endpoint, token, winPath, { openapiUrl }), curl);
  assert.equal(ui.buildHarnessConfigByTab("agents_md", endpoint, token, winPath, { readOnly: false }), rulesFull);
});

test("renderExternalApiConsole renders dual endpoints, reconcile button, write_limit_rpm, 5 tabs, keys, audits, and escapes XSS", () => {
  const ui = loadExternalConsoleSlice();
  assert.equal(ui.EXTERNAL_API_KEY_PRESETS.readonly.label, "外部只读助手（推荐）");
  assert.equal(ui.EXTERNAL_API_KEY_PRESETS.full.label, "全功能读写 Harness");
  assert.equal(ui.EXTERNAL_API_KEY_PRESETS.custom.label, "自定义");

  ui.externalApiState.createOpen = true;
  ui.externalApiState.configTab = "codex_toml";
  ui.externalApiState.selfTest = {
    ready: true,
    latency_ms: 4.2,
    summary: "本机外部记忆接口就绪 <script>alert(1)</script>",
    checks: [
      { id: "feature_switch", label: "接口总开关", status: "ok", detail: "已启用" },
    ],
  };

  const html = ui.renderExternalApiConsole(
    {
      enabled: true,
      allow_remote: false,
      listener_state: "running",
      listener_host: "127.0.0.1",
      listener_port: 18765,
      listener_url: "http://127.0.0.1:18765/external/v1",
      mcp_http_url: "http://127.0.0.1:18765/mcp",
      openapi_url: "http://127.0.0.1:18765/external/v1/openapi.json",
      listener_error: "",
      default_rate_limit_rpm: 60,
      default_write_limit_rpm: 20,
      default_max_results_cap: 20,
      endpoint_url: "http://127.0.0.1:18765/external/v1",
      endpoint_path: "/api/plug/astrbot_plugin_memory_companion/page/external/v1",
      script_path: "/opt/astrbot/plugins/astrbot_plugin_memory_companion/scripts/memory_mcp_server.py",
      keys: [
        {
          id: "ek_1",
          name: '<img src=x onerror="alert(1)">助手',
          key_prefix: "mc_sk_demo1234",
          scopes: ["read"],
          allowed_scopes: ["private"],
          allowed_personas: ["persona_a"],
          allowed_user_ids: ["u100"],
          rate_limit_rpm: 45,
          write_limit_rpm: 15,
          max_results_cap: 12,
          status: "active",
          last_used_at: "",
        },
        {
          id: "ek_2",
          name: "旧密钥",
          key_prefix: "mc_sk_old56789",
          scopes: ["read", "write"],
          allowed_scopes: [],
          allowed_personas: [],
          allowed_user_ids: [],
          rate_limit_rpm: 60,
          write_limit_rpm: 25,
          max_results_cap: 30,
          status: "revoked",
          revoked_at: "2026-01-01T00:00:00+00:00",
        },
      ],
      audit_logs: [
        {
          status_code: 403,
          method: "POST",
          endpoint: "/external/v1/recall",
          key_prefix: "mc_sk_demo1234",
          outcome: "disabled",
          latency_ms: 1.4,
          created_at: "2026-01-02T00:00:00+00:00",
        },
      ],
    },
    ""
  );

  assert.match(html, /id="externalApiCard"/);
  assert.match(html, /监听中 127\.0\.0\.1:18765 · 仅本机回环/);
  assert.match(html, /data-ext-mcp-url[^>]*>http:\/\/127\.0\.0\.1:18765\/mcp</);
  assert.match(html, /data-ext-rest-url[^>]*>http:\/\/127\.0\.0\.1:18765\/external\/v1</);
  assert.match(html, /data-ext-openapi-url[^>]*>http:\/\/127\.0\.0\.1:18765\/external\/v1\/openapi\.json</);
  assert.match(html, /data-ext-reconcile/);
  assert.match(html, /同步监听状态/);
  assert.match(html, /\[mcp_servers\.memory_companion\.env\]/);
  assert.match(html, /MEMORY_COMPANION_API_URL/);
  assert.match(html, /data-ext-self-test/);
  assert.match(html, /测试本机连通性/);
  assert.match(html, /data-ext-selftest-panel/);
  assert.match(html, /外部只读助手（推荐）/);
  assert.match(html, /全功能读写 Harness/);
  assert.match(html, /id="extKeyWriteRpm"/);
  assert.match(html, /写入限流（次\/分）/);
  assert.match(html, /读 45\/分 · 写 15\/分/);
  assert.match(html, /id="extKeyMaxResults"/);
  assert.match(html, /单次上限 12 条/);
  assert.match(html, /data-ext-config-tab="mcp_http"/);
  assert.match(html, /data-ext-config-tab="mcp_json"/);
  assert.match(html, /data-ext-config-tab="codex_toml"/);
  assert.match(html, /data-ext-config-tab="http_curl"/);
  assert.match(html, /data-ext-config-tab="agents_md"/);
  assert.match(html, /\/opt\/astrbot\/plugins\/astrbot_plugin_memory_companion\/scripts\/memory_mcp_server\.py/);
  assert.match(html, /data-ext-revoke="ek_1"/);
  assert.doesNotMatch(html, /data-ext-revoke="ek_2"/, "已吊销密钥不应再展示吊销按钮");
  assert.doesNotMatch(html, /<img src=x/, "Key 名称必须严格 HTML 转义");
  assert.doesNotMatch(html, /<script>alert\(1\)<\/script>/, "自检摘要必须严格 HTML 转义");
  assert.ok(appSource.includes('action: "reconcile"'), "前端应接线 POST /maintenance/external-api-keys { action: 'reconcile' }");
  assert.ok(appSource.includes("write_limit_rpm: writeRpm"), "创建密钥表单应提交 write_limit_rpm");

  // Port-conflict / bind error state renders clear badge + escaped error message.
  const errHtml = ui.renderExternalApiConsole(
    {
      enabled: true,
      allow_remote: false,
      listener_state: "error",
      listener_host: "127.0.0.1",
      listener_port: 18765,
      listener_url: "http://127.0.0.1:18765/external/v1",
      listener_error: "端口 18765 已被占用 <img src=x>",
      keys: [],
      audit_logs: [],
    },
    ""
  );
  assert.match(errHtml, /端口冲突 \/ 启动失败/);
  assert.match(errHtml, /data-ext-listener-error/);
  assert.doesNotMatch(errHtml, /<img src=x>/);
});

test("app.css .ext-api-* rules use 0 #hex, 0 rgb/rgba(), 0 backdrop-filter, mobile rules, and keep reduced-motion last", () => {
  const start = cssSource.indexOf("/* ---------- 外部记忆 API 与 MCP 桥接控制台 ---------- */");
  const end = cssSource.indexOf(".content > .is-inplace-refresh");
  assert.ok(start > 0 && end > start, "应能在 app.css 中定位外部 API 控制台样式区块");
  const extCss = cssSource.slice(start, end);

  assert.doesNotMatch(extCss, /#[0-9a-fA-F]{3,8}\b/, "新增 CSS 不得包含硬编码 #hex 色值");
  assert.doesNotMatch(extCss, /\brgba?\s*\(/i, "新增 CSS 不得包含硬编码 rgb/rgba()");
  assert.doesNotMatch(extCss, /backdrop-filter\s*:/i, "新增 CSS 不得使用 backdrop-filter");
  assert.match(extCss, /@media\s*\(max-width:\s*640px\)/, "应包含移动端 <=640px 自适应规则");
  assert.match(extCss, /overflow-x:\s*auto;/, "代码块应支持横向滚动防溢出");
  assert.match(extCss, /overflow-wrap:\s*anywhere;/, "长密钥/端点文本应防止窄屏撑爆");

  const rmIdx = cssSource.lastIndexOf("@media (prefers-reduced-motion: reduce)");
  assert.ok(rmIdx > end, "@media (prefers-reduced-motion: reduce) 必须保持在 app.css 最末尾");
});

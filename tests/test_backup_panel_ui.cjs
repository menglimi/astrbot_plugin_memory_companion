"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const APP_JS_PATH = path.join(PANEL_DIR, "app.js");
const APP_CSS_PATH = path.join(PANEL_DIR, "app.css");
const SEARCH_ENGINE_PATH = path.join(PANEL_DIR, "search-engine.js");
const SCHEMA_PATH = path.join(ROOT, "_conf_schema.json");

const engine = require(SEARCH_ENGINE_PATH);

function loadBackupRenderRuntime() {
  const source = fs.readFileSync(APP_JS_PATH, "utf8");
  const start = source.indexOf("const BACKUP_QUOTA_MIN_MB =");
  const end = source.indexOf("function renderMigrateOutputContent(");
  assert.ok(start > 0 && end > start, "应能在 app.js 中定位备份面板渲染代码段");

  const snippet = source.slice(start, end);
  const sandbox = {
    apiPost: async () => ({ ok: true, data: { backups: [], summary: {} } }),
    compact: (v, fallback) => {
      const t = String(v ?? "").trim();
      return t || (fallback === undefined ? "" : fallback);
    },
    int: (v) => {
      const n = Number(v);
      return Number.isFinite(n) ? Math.trunc(n) : 0;
    },
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    fmtBytes: (bytes) => {
      const n = Math.max(0, Number(bytes) || 0);
      if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(2) + " MB";
      if (n >= 1024) return (n / 1024).toFixed(1) + " KB";
      return n + " B";
    },
    fmtTime: (iso) => String(iso || "-"),
    esc: engine.escapeHtml,
    card: (title, sub, body, actions, extra) =>
      `<section class="card ${extra || ""}"><h3>${engine.escapeHtml(title)}</h3><div class="sub">${engine.escapeHtml(sub || "")}</div><div class="actions">${actions || ""}</div><div class="body">${body || ""}</div></section>`,
    emptyState: (t, s) =>
      `<div class="empty"><b>${engine.escapeHtml(t)}</b><span>${engine.escapeHtml(s)}</span></div>`,
  };
  vm.runInNewContext(
    `${snippet}\nthis.__exports = { BACKUP_QUOTA_MIN_MB, BACKUP_QUOTA_MAX_MB, BACKUP_TRIGGER_META, BACKUP_INTEGRITY_META, formatBackupMbLabel, computeBackupQuotaPresets, renderBackupManagerCard };`,
    sandbox
  );
  return sandbox.__exports;
}

function loadGlobalConfigSearchRuntime() {
  const source = fs.readFileSync(APP_JS_PATH, "utf8");
  const startMarker = "/* ============================================================\r\n   视图：模块配置";
  const startAlt = "/* ============================================================\n   视图：模块配置";
  const startIdx = source.indexOf(startMarker) >= 0 ? source.indexOf(startMarker) : source.indexOf(startAlt);
  const endMarker = "/* ============================================================\r\n   视图：权限拓扑";
  const endAlt = "/* ============================================================\n   视图：权限拓扑";
  const endIdx = source.indexOf(endMarker) >= 0 ? source.indexOf(endMarker) : source.indexOf(endAlt);
  assert.ok(startIdx > 0 && endIdx > startIdx, "应能定位 app.js 配置与全局搜索区块");

  const realSchema = JSON.parse(fs.readFileSync(SCHEMA_PATH, "utf8"));
  const state = {
    view: "overview",
    group: "overview",
    theme: "light",
    mode: "standard",
    configSchema: { schema: realSchema, values: {} },
    configModule: "maintenance",
  };
  const goCalls = [];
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
      createElement: () => ({
        addEventListener: () => {},
        classList: { add: () => {}, remove: () => {}, toggle: () => {} },
        setAttribute: () => {},
      }),
      body: { appendChild: () => {} },
    },
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => false,
    state,
    NAV: [{ id: "overview", label: "总览", icon: "gauge", views: ["overview"] }],
    VIEWS: {
      migrate: { id: "migrate", title: "维护与迁移", navLabel: "维护与迁移", hint: "备份与维护" },
    },
    defineView: () => {},
    $: () => null,
    $$: () => [],
    esc: engine.escapeHtml,
    compact: (v, fallback) => {
      const t = String(v ?? "").trim();
      return t || (fallback === undefined ? "" : fallback);
    },
    clip: (v, max) => String(v ?? "").slice(0, max),
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    icon: (name) => `<i>${name}</i>`,
    card: (t, s, b) => `<section>${t}${s}${b}</section>`,
    emptyState: (t, s) => `<div>${t}${s}</div>`,
    apiGet: async () => state.configSchema,
    apiPost: async () => ({ ok: true }),
    withBusy: async (_t, fn) => fn(),
    toast: () => {},
    invalidatePool: () => {},
    syncPalette: () => {},
    go: async (view, opts) => {
      goCalls.push({ view, opts });
      state.view = view;
    },
  };
  vm.runInNewContext(
    `${source.slice(startIdx, endIdx)}\nthis.__exports = { CONFIG_COMMON_KEYS, buildConfigSearchCatalog, activateConfigSearchHit };`,
    sandbox
  );
  sandbox.__exports.CONFIG_SEARCH_SHORTCUTS = engine.getPanelSearchEntries();
  return { ...sandbox.__exports, realSchema, state, goCalls };
}

test("app.js 与 search-engine.js 语法有效且包含总览快捷入口", () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const engineSource = fs.readFileSync(SEARCH_ENGINE_PATH, "utf8");
  new vm.Script(appSource, { filename: "app.js" });
  new vm.Script(engineSource, { filename: "search-engine.js" });

  assert.match(appSource, /backupManagerCard/, "应包含 #backupManagerCard 锚点");
  assert.match(appSource, /apiPost\("\/maintenance\/backups"/, "应使用桥接安全的 POST /maintenance/backups");
  assert.match(appSource, /data-focus-target=/, "总览快捷入口应支持跳转并定位至备份管理卡片");
});

test("新增 .backup-* CSS 严守设计令牌：0 #hex、0 rgb/rgba、0 backdrop-filter、含移动端响应式防溢出规则与 EOF reduced-motion", () => {
  const css = fs.readFileSync(APP_CSS_PATH, "utf8");
  const idx = css.indexOf(".backup-panel-wrap");
  assert.ok(idx > 0, "app.css 应包含 .backup-panel-wrap 样式区块");
  const backupCss = css.slice(idx);

  assert.doesNotMatch(backupCss, /#[0-9a-fA-F]{3,8}\b/, "新增备份 CSS 禁止硬编码 #hex 色值");
  assert.doesNotMatch(backupCss, /\brgba?\s*\(/i, "新增备份 CSS 禁止硬编码 rgb()/rgba()");
  assert.doesNotMatch(backupCss, /backdrop-filter\s*:/i, "新增备份 CSS 禁止使用 backdrop-filter");
  assert.match(backupCss, /@media\s*\(max-width:\s*640px\)/, "应包含 390px 移动端适配媒体查询");
  assert.match(backupCss, /\.backup-row\s*\{[\s\S]*flex-direction:\s*column/, "移动端快照行应垂直堆叠避免横向溢出");
  assert.match(backupCss, /\.backup-policy-grid\s*\{[\s\S]*grid-template-columns:\s*minmax\(0,\s*1fr\)/, "移动端策略输入栅格应单列堆叠");
  assert.match(backupCss, /\.backup-dir-input-row\s*\{[\s\S]*flex-direction:\s*column/, "移动端备份目录输入与按钮应垂直堆叠");
  assert.match(backupCss, /\.backup-policy-bar\.is-search-hit\s*\{[\s\S]*box-shadow:/, "Ctrl+K 跳转高亮必须覆盖 .backup-policy-bar.is-search-hit");
  assert.match(backupCss, /min-width:\s*0/, "长文件名与弹性行应具备 min-width: 0 防横向溢出");
  assert.match(css.trimEnd(), /@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{[\s\S]*\.backup-policy-bar[\s\S]*\}\s*$/, "EOF 应保留 prefers-reduced-motion 区块并覆盖备份策略过渡");
});

test("renderBackupManagerCard 正确渲染倒序快照列表、状态徽标与 XSS 转义", () => {
  const { renderBackupManagerCard } = loadBackupRenderRuntime();
  const html = renderBackupManagerCard({
    ok: true,
    data: {
      summary: {
        total_count: 2,
        total_bytes: 2 * 1024 * 1024,
        max_total_mb: 512,
        max_total_bytes: 512 * 1024 * 1024,
        retention_days: 7,
        daily_enabled: true,
        plugin_version: "2.6.10",
        last_backup_at: "2026-05-10T10:00:00+00:00",
      },
      backups: [
        {
          id: "memory_companion.version_upgrade.20260510T100000Z.ab12.db",
          filename: "memory_companion.version_upgrade.20260510T100000Z.ab12.db",
          trigger: "version_upgrade",
          created_at: "2026-05-10T10:00:00+00:00",
          plugin_version: "2.6.10",
          size_bytes: 1500000,
          integrity_status: "ok",
          pinned: true,
          note: '<img src=x onerror="alert(1)">',
        },
        {
          id: "memory_companion.daily_auto.20260509T030000Z.cd34.db",
          filename: "memory_companion.daily_auto.20260509T030000Z.cd34.db",
          trigger: "daily_auto",
          created_at: "2026-05-09T03:00:00+00:00",
          plugin_version: "2.6.9",
          size_bytes: 600000,
          integrity_status: "corrupted",
          pinned: false,
          note: "每日自动滚动备份",
        },
      ],
    },
  });

  assert.match(html, /id="backupManagerCard"/);
  assert.match(html, /id="backupCreateBtn"[^>]*>立即备份</);
  assert.match(html, /版本升级/);
  assert.match(html, /每日滚动/);
  assert.match(html, /v2\.6\.10/);
  assert.match(html, /校验通过/);
  assert.match(html, /校验失败/);
  assert.match(html, /已置顶/);
  assert.match(html, /data-backup-verify="memory_companion\.version_upgrade\.20260510T100000Z\.ab12\.db"/);
  assert.match(html, /data-backup-delete="memory_companion\.daily_auto\.20260509T030000Z\.cd34\.db"/);
  // Reverse-chronological order preserved in DOM output.
  assert.ok(
    html.indexOf("20260510T100000Z") < html.indexOf("20260509T030000Z"),
    "较新的快照应排在较旧的快照之前"
  );
  // Strict XSS escaping.
  assert.doesNotMatch(html, /<img src=x/i, "恶意 note 必须经过 HTML 转义");
  assert.match(html, /&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt;/);
});

test("renderBackupManagerCard 正确渲染空状态与管理员鉴权提示", () => {
  const { renderBackupManagerCard } = loadBackupRenderRuntime();

  const emptyHtml = renderBackupManagerCard({
    ok: true,
    data: { backups: [], summary: { total_bytes: 0, max_total_mb: 512, retention_days: 7 } },
  });
  assert.match(emptyHtml, /暂无受控备份快照/);

  const adminHtml = renderBackupManagerCard({
    ok: false,
    error: "admin_required: 需要管理员权限",
  });
  assert.match(adminHtml, /需要面板管理员身份/);
});

test("renderBackupManagerCard 渲染内联备份策略控件、超额引导提示与智能 3x 推荐配额预设", () => {
  const { renderBackupManagerCard, computeBackupQuotaPresets } = loadBackupRenderRuntime();
  const snapBytes = 600 * 1024 * 1024;
  const presets = computeBackupQuotaPresets(snapBytes, 512);
  const rec = presets.find((p) => p.recommended);
  assert.ok(rec, "600 MB 单库应给出智能推荐配额");
  assert.equal(2048, rec.mb, "600 MB 的 ≥3× 推荐配额应为 2048 MB (2 GB)");

  const overHtml = renderBackupManagerCard({
    ok: true,
    data: {
      summary: {
        total_count: 1,
        total_bytes: snapBytes,
        db_size_bytes: snapBytes,
        max_total_mb: 512,
        max_total_bytes: 512 * 1024 * 1024,
        max_total_mb_min: 64,
        max_total_mb_limit: 51200,
        retention_days: 7,
        retention_days_min: 1,
        retention_days_limit: 365,
        daily_enabled: true,
        plugin_version: "2.6.10",
      },
      backups: [
        {
          id: "memory_companion.daily_auto.20260510T060000Z.ab12.db",
          filename: "memory_companion.daily_auto.20260510T060000Z.ab12.db",
          trigger: "daily_auto",
          created_at: "2026-05-10T06:00:00+00:00",
          plugin_version: "2.6.10",
          size_bytes: snapBytes,
          integrity_status: "ok",
        },
      ],
    },
  });

  assert.match(overHtml, /id="backupPolicyForm"/);
  assert.match(overHtml, /id="backupDailyEnabledInput"[^>]*checked/);
  assert.match(overHtml, /id="backupRetentionDaysInput"[^>]*min="1"[^>]*max="365"[^>]*value="7"/);
  assert.match(overHtml, /id="backupMaxTotalMbInput"[^>]*min="64"[^>]*max="51200"[^>]*value="512"/);
  assert.match(overHtml, /id="backupDirInput"/);
  assert.match(overHtml, /默认目录/);
  assert.doesNotMatch(overHtml, /id="backupDirResetBtn"/, "默认目录状态下不显示恢复默认按钮");
  assert.match(overHtml, /id="backupPolicySaveBtn"[^>]*>保存备份策略</);
  assert.match(overHtml, /data-backup-quota-preset="2048"[^>]*>2 GB<em>推荐<\/em>/);
  assert.match(overHtml, /当前已超出滚动备份空间配额/);
  assert.match(overHtml, /超出配额时仍会安全保留最新 1 份/);
  assert.match(overHtml, /调高「滚动备份空间配额」并保存/);

  const healthyHtml = renderBackupManagerCard({
    ok: true,
    data: {
      summary: {
        total_count: 1,
        total_bytes: snapBytes,
        db_size_bytes: snapBytes,
        disk_free_bytes: 50 * 1024 * 1024 * 1024,
        using_custom_dir: true,
        configured_backup_dir: 'D:\\Backups\\<script>alert(1)</script>',
        max_total_mb: 2048,
        max_total_bytes: 2048 * 1024 * 1024,
        retention_days: 14,
        daily_enabled: true,
      },
      backups: [],
    },
  });
  assert.doesNotMatch(healthyHtml, /当前已超出滚动备份空间配额/, "未超配额时不应展示超额警告条");
  assert.match(healthyHtml, /data-backup-quota-preset="2048"[^>]*is-active|is-active[^>]*data-backup-quota-preset="2048"/);
  assert.match(healthyHtml, /自定义目录/);
  assert.match(healthyHtml, /磁盘可用/);
  assert.match(healthyHtml, /id="backupDirResetBtn"[^>]*>恢复默认目录</);
  assert.doesNotMatch(healthyHtml, /<script>alert\(1\)<\/script>/, "自定义路径值必须 HTML 转义");
});

test("migrate.mount 内联备份策略预设点击、范围校验与 POST /config/module/update 保存刷新闭环", async () => {
  const source = fs.readFileSync(APP_JS_PATH, "utf8");
  const migStart = source.indexOf("/* ============================================================\r\n   视图：维护与迁移");
  const migAlt = source.indexOf("/* ============================================================\n   视图：维护与迁移");
  const mStart = migStart >= 0 ? migStart : migAlt;
  const qStart = source.indexOf("/* ============================================================\r\n   视图：待修复批次");
  const qAlt = source.indexOf("/* ============================================================\n   视图：待修复批次");
  const mEnd = qStart >= 0 ? qStart : qAlt;
  assert.ok(mStart > 0 && mEnd > mStart, "应能定位 app.js 视图：维护与迁移 区块");

  const makeEl = (id, extras = {}) => {
    const listeners = {};
    const classes = new Set();
    return Object.assign(
      {
        id,
        tagName: "DIV",
        value: "",
        checked: false,
        disabled: false,
        innerHTML: "",
        textContent: "",
        dataset: {},
        focused: false,
        selected: false,
        scrolled: false,
        classList: {
          add: (c) => classes.add(c),
          remove: (c) => classes.delete(c),
          toggle: (c, force) => (force ? classes.add(c) : classes.delete(c)),
          contains: (c) => classes.has(c),
        },
        addEventListener(type, fn) {
          listeners[type] = fn;
        },
        async fire(type) {
          if (listeners[type]) await listeners[type]({ preventDefault() {} });
        },
        focus() {
          this.focused = true;
        },
        select() {
          this.selected = true;
        },
        scrollIntoView() {
          this.scrolled = true;
        },
        closest() {
          return this;
        },
      },
      extras
    );
  };

  const slot = makeEl("backupManagerSlot");
  const dailyInput = makeEl("backupDailyEnabledInput", { tagName: "INPUT", checked: true });
  const retentionInput = makeEl("backupRetentionDaysInput", { tagName: "INPUT", value: "7" });
  const quotaInput = makeEl("backupMaxTotalMbInput", { tagName: "INPUT", value: "512" });
  const dirInput = makeEl("backupDirInput", { tagName: "INPUT", value: "" });
  const dirResetBtn = makeEl("backupDirResetBtn", { tagName: "BUTTON" });
  const saveBtn = makeEl("backupPolicySaveBtn", { tagName: "BUTTON" });
  const preset2g = makeEl("preset2g", { tagName: "BUTTON", dataset: { backupQuotaPreset: "2048" } });

  const postCalls = [];
  const toasts = [];
  let failSave = false;
  let invalidated = 0;

  const state = {
    view: "migrate",
    pendingViewFocus: { viewId: "migrate", target: "backupMaxTotalMbInput" },
    configSchema: { values: { maintenance: { backup_max_total_mb: 512, backup_retention_days: 7, daily_backup_enabled: true, backup_dir: "" } } },
  };
  const migViews = {};
  vm.runInNewContext(source.slice(mStart, mEnd), {
    window: { setTimeout: () => 1, clearTimeout: () => {} },
    document: { activeElement: null },
    state,
    defineView: (id, cfg) => {
      migViews[id] = cfg;
    },
    $: (sel) => {
      if (sel === "#backupManagerSlot") return slot;
      if (sel === "#backupDailyEnabledInput") return dailyInput;
      if (sel === "#backupRetentionDaysInput") return retentionInput;
      if (sel === "#backupMaxTotalMbInput") return quotaInput;
      if (sel === "#backupDirInput") return dirInput;
      if (sel === "#backupDirResetBtn") return dirResetBtn;
      if (sel === "#backupPolicySaveBtn") return saveBtn;
      return null;
    },
    $$: (sel) => (sel === "[data-backup-quota-preset]" ? [preset2g] : []),
    esc: engine.escapeHtml,
    compact: (v, f) => String(v ?? "").trim() || (f === undefined ? "" : f),
    int: (v) => Math.round(Number(v) || 0),
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    fmtBytes: (b) => `${Math.round(Number(b) / 1048576)} MB`,
    fmtTime: (t) => String(t || "-"),
    jsonPreview: (o) => JSON.stringify(o),
    card: (t, s, b) => `<section>${t}${s}${b}</section>`,
    emptyState: (t, s) => `<div>${t}:${s}</div>`,
    apiTry: async (fn, fb) => fb,
    apiGet: async () => ({}),
    apiPost: async (route, body) => {
      postCalls.push({ route, body });
      if (route === "/config/module/update") {
        if (failSave) throw new Error("admin_required");
        return { module: "maintenance", values: body.values };
      }
      if (route === "/maintenance/backups") {
        return {
          data: {
            backups: [],
            summary: {
              total_bytes: 0,
              max_total_mb: Number(quotaInput.value) || 2048,
              retention_days: Number(retentionInput.value) || 14,
              daily_enabled: dailyInput.checked,
            },
          },
        };
      }
      return {};
    },
    withBusy: async (_t, fn) => fn(),
    showInlineConfirmation: async () => true,
    toast: (msg, tone) => toasts.push({ msg, tone }),
    invalidatePool: () => {
      invalidated += 1;
    },
    prefersReducedMotion: () => true,
    requestAnimationFrame: (fn) => fn(),
    go: async () => {},
  });

  migViews.migrate.mount({ isConnected: true });

  // Pending Ctrl+K focus focuses & selects #backupMaxTotalMbInput automatically!
  assert.equal(true, quotaInput.focused, "跳转至 backupMaxTotalMbInput 后应自动聚焦配额输入框");
  assert.equal(true, quotaInput.selected, "跳转至 backupMaxTotalMbInput 后应选中当前值便于直接输入");

  // Clicking 2 GB preset updates input & active chip state.
  await preset2g.fire("click");
  assert.equal("2048", quotaInput.value);
  assert.equal(true, preset2g.classList.contains("is-active"));

  // Out-of-range quota > 51200 rejected client-side without network call.
  quotaInput.value = "60000";
  await saveBtn.fire("click");
  assert.equal(0, postCalls.length, "超出 51200 MB 上限时不得发出保存请求");
  assert.equal("error", toasts[toasts.length - 1].tone);

  // Valid save posts /config/module/update (including backup_dir), updates configSchema, refreshes /maintenance/backups, and re-renders slot.
  quotaInput.value = "2048";
  retentionInput.value = "14";
  dailyInput.checked = false;
  dirInput.value = "D:\\Backups\\memory_companion";
  await saveBtn.fire("click");
  assert.equal("/config/module/update", postCalls[0].route);
  assert.deepEqual(
    JSON.parse(JSON.stringify(postCalls[0].body)),
    {
      module: "maintenance",
      values: {
        daily_backup_enabled: false,
        backup_retention_days: 14,
        backup_max_total_mb: 2048,
        backup_dir: "D:\\Backups\\memory_companion",
      },
    }
  );
  assert.equal("/maintenance/backups", postCalls[1].route);
  assert.equal(2048, state.configSchema.values.maintenance.backup_max_total_mb);
  assert.equal("D:\\Backups\\memory_companion", state.configSchema.values.maintenance.backup_dir);
  assert.equal(1, invalidated);
  assert.equal("ok", toasts[toasts.length - 1].tone);
  assert.match(slot.innerHTML, /value="2048"/);

  // Clicking 恢复默认目录 posts backup_dir: "" cleanly.
  await dirResetBtn.fire("click");
  assert.equal("", postCalls[2].body.values.backup_dir);
  assert.equal("ok", toasts[toasts.length - 1].tone);
  assert.match(toasts[toasts.length - 1].msg, /恢复默认备份目录/);

  // Save failure reports honest error toast (never false success).
  failSave = true;
  await saveBtn.fire("click");
  assert.equal("error", toasts[toasts.length - 1].tone);
});

test("Ctrl+K 索引包含「滚动备份空间配额」「配额」「备份上限」「保留天数」「备份路径」「备份目录」「自动备份」并精准定位", async () => {
  const {
    CONFIG_SEARCH_SHORTCUTS,
    CONFIG_COMMON_KEYS,
    buildConfigSearchCatalog,
    activateConfigSearchHit,
    realSchema,
    state,
    goCalls,
  } = loadGlobalConfigSearchRuntime();

  for (const key of ["daily_backup_enabled", "backup_max_total_mb", "backup_retention_days", "backup_dir"]) {
    assert.ok(realSchema.maintenance.items[key], `_conf_schema.json 应定义 maintenance.${key}`);
    assert.ok(
      CONFIG_COMMON_KEYS.maintenance.includes(key),
      `CONFIG_COMMON_KEYS.maintenance 应包含 ${key}`
    );
  }
  assert.equal(51200, realSchema.maintenance.items.backup_max_total_mb.max, "配额上限应提升至 51200 MB (50 GB)");
  assert.equal(64, realSchema.maintenance.items.backup_max_total_mb.min);
  assert.equal(365, realSchema.maintenance.items.backup_retention_days.max, "保留天数上限应为 365 天");
  assert.equal("string", realSchema.maintenance.items.backup_dir.type);
  assert.equal("", realSchema.maintenance.items.backup_dir.default);

  const backupEntry = CONFIG_SEARCH_SHORTCUTS.find((item) => item.key === "maintenance.backups");
  assert.ok(backupEntry, "CONFIG_SEARCH_SHORTCUTS 应包含 maintenance.backups 快捷入口");
  assert.equal("migrate", backupEntry.viewId);
  assert.equal("backupManagerCard", backupEntry.focusTarget);

  const quotaEntry = CONFIG_SEARCH_SHORTCUTS.find((item) => item.key === "maintenance.backup_quota");
  assert.ok(quotaEntry, "CONFIG_SEARCH_SHORTCUTS 应包含 maintenance.backup_quota 配额快捷入口");
  assert.equal("migrate", quotaEntry.viewId);
  assert.equal("backupMaxTotalMbInput", quotaEntry.focusTarget);

  const pathEntry = CONFIG_SEARCH_SHORTCUTS.find((item) => item.key === "maintenance.backup_path");
  assert.ok(pathEntry, "CONFIG_SEARCH_SHORTCUTS 应包含 maintenance.backup_path 保存目录快捷入口");
  assert.equal("migrate", pathEntry.viewId);
  assert.equal("backupDirInput", pathEntry.focusTarget);

  const { catalog } = buildConfigSearchCatalog({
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

  for (const query of ["自动备份", "滚动备份管理", "版本快照", "backup"]) {
    const hits = engine.search(index, query, { limit: 5 });
    assert.ok(
      hits.length > 0 && hits.slice(0, 3).some((h) => h.item.key === "maintenance.backups"),
      `搜索「${query}」Top-3 应命中 maintenance.backups，实际为 ${hits.map((h) => h.item.key).join(", ") || "无"}`
    );
  }

  for (const query of [
    "滚动备份空间配额",
    "空间配额",
    "配额",
    "备份上限",
    "保留天数",
    "每日自动备份",
    "backup_max_total_mb",
    "backup_retention_days",
    "daily_backup_enabled",
  ]) {
    const hits = engine.search(index, query, { limit: 5 });
    assert.ok(
      hits.length > 0 && hits.slice(0, 3).some((h) => h.item.key === "maintenance.backup_quota"),
      `搜索「${query}」Top-3 应命中 maintenance.backup_quota，实际为 ${hits.map((h) => h.item.key).join(", ") || "无"}`
    );
  }

  const quotaHit = engine.search(index, "滚动备份空间配额", { limit: 3 }).find((h) => h.item.key === "maintenance.backup_quota");
  assert.ok(quotaHit, "「滚动备份空间配额」应命中 maintenance.backup_quota");
  await activateConfigSearchHit(quotaHit);
  assert.equal(goCalls[goCalls.length - 1].view, "migrate");
  assert.equal(state.pendingViewFocus.viewId, "migrate");
  assert.equal(state.pendingViewFocus.target, "backupMaxTotalMbInput");

  for (const query of ["自动备份保存目录", "备份路径", "备份目录", "自定义备份路径", "backup_dir"]) {
    const hits = engine.search(index, query, { limit: 5 });
    assert.ok(
      hits.length > 0 && hits.slice(0, 3).some((h) => h.item.key === "maintenance.backup_path"),
      `搜索「${query}」Top-3 应命中 maintenance.backup_path，实际为 ${hits.map((h) => h.item.key).join(", ") || "无"}`
    );
  }
  const pathHit = engine.search(index, "备份路径", { limit: 3 }).find((h) => h.item.key === "maintenance.backup_path");
  assert.ok(pathHit, "「备份路径」应命中 maintenance.backup_path");
  await activateConfigSearchHit(pathHit);
  assert.equal(goCalls[goCalls.length - 1].view, "migrate");
  assert.equal(state.pendingViewFocus.viewId, "migrate");
  assert.equal(state.pendingViewFocus.target, "backupDirInput");

  const hit = engine.search(index, "滚动备份管理", { limit: 3 }).find((h) => h.item.key === "maintenance.backups");
  assert.ok(hit, "「滚动备份管理」应命中 maintenance.backups");
  await activateConfigSearchHit(hit);
  assert.equal(goCalls[goCalls.length - 1].view, "migrate");
  assert.equal(state.pendingViewFocus.viewId, "migrate");
  assert.equal(state.pendingViewFocus.target, "backupManagerCard");
});

test("renderBackupManagerCard 尊重后端 effective_max_total_bytes 与 dynamic_quota_applied，不误报红警", () => {
  const { renderBackupManagerCard } = loadBackupRenderRuntime();
  const html = renderBackupManagerCard({
    ok: true,
    data: {
      summary: {
        total_count: 2,
        total_bytes: 1200 * 1024 * 1024,
        db_size_bytes: 600 * 1024 * 1024,
        max_total_mb: 512,
        max_total_bytes: 512 * 1024 * 1024,
        effective_max_total_mb: 2070,
        effective_max_total_bytes: 2070 * 1024 * 1024,
        min_keep_copies: 3,
        dynamic_quota_applied: true,
        retention_days: 7,
        daily_enabled: true,
      },
      backups: [],
    },
  });
  assert.doesNotMatch(html, /当前已超出滚动备份空间配额/, "在动态保底配额内不应误报超额红警");
  assert.match(html, /已启用大库动态保底配额/);
  assert.match(html, /动态保底上限/);
  assert.match(html, /至少保留最近 3 份快照/);
});

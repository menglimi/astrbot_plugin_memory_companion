"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const APP_JS_PATH = path.join(PANEL_DIR, "app.js");
const ENGINE_PATH = path.join(PANEL_DIR, "search-engine.js");

const engine = require(ENGINE_PATH);

function sliceBlock(source, startHeader, endHeader) {
  const startCandidates = [
    `/* ============================================================\r\n   ${startHeader}`,
    `/* ============================================================\n   ${startHeader}`,
  ];
  const endCandidates = [
    `/* ============================================================\r\n   ${endHeader}`,
    `/* ============================================================\n   ${endHeader}`,
  ];
  const startIdx = startCandidates.map((m) => source.indexOf(m)).find((i) => i >= 0);
  const endIdx = endCandidates.map((m) => source.indexOf(m)).find((i) => i >= 0);
  assert.ok(startIdx >= 0 && endIdx > startIdx, `未能定位区块：${startHeader} -> ${endHeader}`);
  return source.slice(startIdx, endIdx);
}

test("migrate view renders proactiveIdentityRepairCard with preview/apply/revert buttons and binds POST /maintenance/repair-proactive-identity", async () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const migrateSlice = sliceBlock(appSource, "视图：维护与迁移", "视图：待修复批次");

  // Guard: zero hardcoded hex colors and zero backdrop-filter in our new card block
  const cardIdx = migrateSlice.indexOf("proactiveIdentityRepairCard");
  assert.ok(cardIdx > 0, "migrate 视图应包含 proactiveIdentityRepairCard");
  const cardSnippet = migrateSlice.slice(cardIdx, cardIdx + 900);
  assert.doesNotMatch(cardSnippet, /#[0-9a-fA-F]{3,8}\b/, "新增维护卡片不得包含硬编码 #hex 颜色");
  assert.doesNotMatch(cardSnippet, /backdrop-filter/i, "新增维护卡片不得包含 backdrop-filter");

  const views = {};
  const postCalls = [];
  const toastCalls = [];
  let confirmCalls = 0;
  let invalidated = 0;

  const listeners = new Map();
  const makeBtn = (id) => ({
    id,
    disabled: false,
    textContent: "",
    addEventListener: (ev, fn) => {
      if (ev === "click") listeners.set(`#${id}`, fn);
    },
  });
  const elements = new Map([
    ["#proactiveRepairPreviewBtn", makeBtn("proactiveRepairPreviewBtn")],
    ["#proactiveRepairApplyBtn", makeBtn("proactiveRepairApplyBtn")],
    ["#proactiveRepairRevertBtn", makeBtn("proactiveRepairRevertBtn")],
    ["#migrateOutputSlot", { innerHTML: "" }],
    ["#dbHealthSlot", { innerHTML: "", contains: () => false }],
  ]);

  vm.runInNewContext(migrateSlice, {
    window: { setTimeout: () => 1, clearTimeout: () => {} },
    document: { activeElement: null },
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => false,
    state: { view: "migrate", pendingViewFocus: null },
    defineView: (id, cfg) => {
      views[id] = cfg;
    },
    $: (sel) => elements.get(sel) || null,
    $$: () => [],
    esc: engine.escapeHtml,
    compact: (v, fallback) => {
      const t = String(v ?? "").trim();
      return t || (fallback === undefined ? "" : fallback);
    },
    int: (v) => Number.parseInt(String(v || "0"), 10) || 0,
    fmtBytes: (v) => `${Number(v) || 0} B`,
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    fmtTime: (v) => String(v || ""),
    jsonPreview: (v) => JSON.stringify(v),
    card: (t, s, b) => `<section><h3>${t}</h3>${b || ""}</section>`,
    emptyState: (t, s) => `<div>${t}:${s}</div>`,
    copyTextValue: async () => true,
    go: () => {},
    apiGet: async () => ({}),
    apiTry: async (_fn, fallback) => fallback,
    apiPost: async (url, payload) => {
      postCalls.push({ url, payload });
      if (payload.action === "preview") return { ok: true, affected_total: 4, repaired_total: 0 };
      if (payload.action === "apply") return { ok: true, repaired_total: 4 };
      if (payload.action === "revert") return { ok: true, reverted_total: 4 };
      return { ok: true };
    },
    withBusy: async (_label, fn) => fn(),
    toast: (msg, level) => toastCalls.push({ msg, level }),
    invalidatePool: () => {
      invalidated += 1;
    },
    showInlineConfirmation: async () => {
      confirmCalls += 1;
      return true;
    },
  });

  assert.ok(views.migrate, "migrate 视图应已注册");
  const html = views.migrate.render({
    preset: { preset: "balanced" },
    allowedRoots: {},
    dbHealth: { ok: false },
    output: null,
  });
  assert.match(html, /id="proactiveIdentityRepairCard"/);
  assert.match(html, /id="proactiveRepairPreviewBtn"/);
  assert.match(html, /id="proactiveRepairApplyBtn"/);
  assert.match(html, /id="proactiveRepairRevertBtn"/);
  assert.match(html, /预览受影响记录/);
  assert.match(html, /一键无损修复/);
  assert.match(html, /一键回滚/);

  views.migrate.mount({ isConnected: true });
  await listeners.get("#proactiveRepairPreviewBtn")();
  await listeners.get("#proactiveRepairApplyBtn")();
  await listeners.get("#proactiveRepairRevertBtn")();

  assert.equal(3, postCalls.length);
  assert.deepEqual(
    postCalls.map((c) => [c.url, c.payload && c.payload.action]),
    [
      ["/maintenance/repair-proactive-identity", "preview"],
      ["/maintenance/repair-proactive-identity", "apply"],
      ["/maintenance/repair-proactive-identity", "revert"],
    ]
  );
  assert.equal(2, confirmCalls, "执行修复与回滚操作均必须先弹窗确认");
  assert.equal(2, invalidated, "apply 与 revert 后应失效前端记忆缓存");
  assert.ok(toastCalls.some((t) => t.msg.includes("发现 4 条")));
  assert.ok(toastCalls.some((t) => t.msg.includes("已处理 4 条")));
  assert.ok(toastCalls.some((t) => t.msg.includes("已恢复 4 条")));
});

test("Ctrl+K quick search indexes and resolves proactive identity repair shortcut to migrate#proactiveIdentityRepairCard", () => {
  const entries = typeof engine.getPanelSearchEntries === "function"
    ? engine.getPanelSearchEntries()
    : engine.PANEL_NAV_ENTRIES || [];
  const repairEntry = entries.find((it) => it && it.key === "maintenance.repair_proactive_identity");
  assert.ok(repairEntry, "search-engine.js 应注册 maintenance.repair_proactive_identity 快捷入口");
  assert.equal(repairEntry.viewId, "migrate");
  assert.equal(repairEntry.focusTarget, "proactiveIdentityRepairCard");
  assert.equal(repairEntry.title, "主动消息身份与 unknown 记忆无损修复");

  const index = engine.prepare(entries, {
    getTitle: (it) => it.title,
    getDesc: (it) => it.desc,
    getKey: (it) => it.key,
    getGroup: (it) => it.group,
    getAliases: (it) => it.aliases,
    getPriority: (it) => it.priority,
  });

  for (const q of ["主动消息修复", "unknown记忆", "无损修复", "proactive", "repair-proactive-identity"]) {
    const hits = engine.search(index, q, { limit: 5 });
    assert.ok(hits.some((h) => h.item.key === "maintenance.repair_proactive_identity"), `查询「${q}」应命中修复卡片`);
  }
});

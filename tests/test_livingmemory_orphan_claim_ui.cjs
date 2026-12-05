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

test("LivingMemory orphan claim UI: preview -> claim -> undo closed loop, anti-double-click lock, AbortController, and zero hardcoded hex", async () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const cssSource = fs.readFileSync(APP_CSS_PATH, "utf8");
  const migrateSlice = sliceBlock(appSource, "视图：维护与迁移", "视图：待修复批次");

  // Guard 1: Zero hardcoded #hex colors and zero backdrop-filter in our new card block.
  const cardStart = migrateSlice.indexOf("function renderLivingMemoryOrphanCard");
  const cardEnd = migrateSlice.indexOf("function renderMigrateOutputContent");
  assert.ok(cardStart > 0 && cardEnd > cardStart, "应能定位 renderLivingMemoryOrphanCard 代码段");
  const cardSnippet = migrateSlice.slice(cardStart, cardEnd);
  assert.doesNotMatch(cardSnippet, /#[0-9a-fA-F]{3,8}\b/, "新增卡片 JS 不得包含硬编码 #hex 颜色");
  assert.doesNotMatch(cardSnippet, /backdrop-filter/i, "新增卡片 JS 不得包含 backdrop-filter");

  // Guard 2: CSS uses native variables, :focus-visible, and mobile responsive 375px layout.
  const cssStart = cssSource.indexOf("LivingMemory 孤儿与全局记忆一键认领卡片");
  assert.ok(cssStart > 0, "app.css 应包含孤儿认领卡片样式区块");
  const cssBlock = cssSource.slice(cssStart, cssStart + 5200);
  assert.doesNotMatch(cssBlock, /#[0-9a-fA-F]{3,8}\b/, "新增卡片 CSS 不得包含硬编码 #hex 颜色");
  assert.doesNotMatch(cssBlock, /backdrop-filter/i, "新增卡片 CSS 不得包含 backdrop-filter");
  assert.match(cssBlock, /:focus-visible/, "新增控件必须具备 :focus-visible 无障碍焦点环");
  assert.match(cssSource, /\.lm-orphan-metrics\s*\{\s*grid-template-columns:\s*repeat\(2,\s*minmax\(0,\s*1fr\)\);/, "移动端应自动折行避免 375px 横向溢出");

  const views = {};
  const apiCalls = [];
  const toasts = [];
  let confirmCalls = 0;
  let invalidated = 0;
  let abortedCount = 0;

  class FakeAbortController {
    constructor() {
      this.signal = { aborted: false };
    }
    abort() {
      this.signal.aborted = true;
      abortedCount += 1;
    }
  }

  let currentOrphanCount = 3;
  let currentBatches = [];
  let pendingClaimResolve = null;

  const targetItem = {
    target_key: "private:telegram:u_tg_1:telegram:FriendMessage:u_tg_1",
    scope: "private",
    visibility: "private_pair",
    user_id: "u_tg_1",
    identity_id: "u_tg_1",
    user_name: "阿宁",
    session_id: "telegram:FriendMessage:u_tg_1",
    platform: "telegram",
    owner_bot_id: "bot_1",
    persona_id: "persona_star",
    memory_count: 42,
    label: "阿宁 (u_tg_1) · telegram · 人格:persona_star · 42 条记忆",
  };

  let slotHtml = "";
  const handlers = new Map();
  let undoButtons = [];
  const makeEl = (id, extra = {}) => {
    const el = Object.assign(
      {
        id,
        value: "",
        disabled: false,
        hidden: false,
        innerHTML: "",
        dataset: {},
        addEventListener(ev, fn) {
          handlers.set(`#${id}:${ev}`, fn);
        },
      },
      extra
    );
    return el;
  };

  const targetSelect = makeEl("lmClaimTargetSelect", { value: targetItem.target_key });
  const importTargetSelect = makeEl("lmImportTargetSelect", { value: targetItem.target_key });
  const lmPathInput = makeEl("lmPath", { value: "/data/livingmemory.db" });
  const orphanSlot = {
    id: "livingMemoryOrphanSlot",
    get innerHTML() {
      return slotHtml;
    },
    set innerHTML(val) {
      slotHtml = String(val);
      undoButtons = [];
      const matches = slotHtml.matchAll(/data-lm-undo-batch="([^"]+)"/g);
      for (const m of matches) {
        undoButtons.push({
          dataset: { lmUndoBatch: m[1] },
          addEventListener(ev, fn) {
            if (ev === "click") handlers.set(`undo:${m[1]}`, fn);
          },
        });
      }
    },
  };

  const elements = new Map([
    ["#livingMemoryOrphanSlot", orphanSlot],
    ["#lmClaimTargetSelect", targetSelect],
    ["#lmImportTargetSelect", importTargetSelect],
    ["#lmPath", lmPathInput],
    ["#lmOrphanRefreshBtn", makeEl("lmOrphanRefreshBtn")],
    ["#lmClaimPreviewBtn", makeEl("lmClaimPreviewBtn")],
    ["#lmClaimApplyBtn", makeEl("lmClaimApplyBtn")],
    ["#lmRunBtn", makeEl("lmRunBtn")],
    ["#migrateOutputSlot", { innerHTML: "" }],
    ["#dbHealthSlot", { innerHTML: "", contains: () => false }],
    ["#backupManagerSlot", { innerHTML: "", contains: () => false }],
    ["#shadowEmbeddingSlot", { innerHTML: "", contains: () => false }],
  ]);

  const sandbox = {
    AbortController: FakeAbortController,
    window: { setTimeout: () => 1, clearTimeout: () => {} },
    document: { activeElement: null },
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => false,
    state: { view: "migrate", pendingViewFocus: null },
    defineView: (id, cfg) => {
      views[id] = cfg;
    },
    $: (sel) => elements.get(sel) || null,
    $$: (sel) => (sel === "[data-lm-undo-batch]" ? undoButtons : []),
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
    card: (t, s, b, a) => `<section><h3>${t}</h3><p>${s}</p>${b || ""}${a || ""}</section>`,
    emptyState: (t, s) => `<div>${t}:${s}</div>`,
    copyTextValue: async () => true,
    go: () => {},
    apiTry: async (_fn, fallback) => fallback,
    apiGet: async (url, opts) => {
      apiCalls.push({ method: "GET", url, hasSignal: Boolean(opts && opts.signal) });
      if (url === "/maintenance/livingmemory-orphans/status") {
        return {
          ok: true,
          orphan_status: {
            total_livingmemory: 5,
            orphan_total: currentOrphanCount,
            global_orphan_total: Math.min(2, currentOrphanCount),
            active_batch_count: currentBatches.filter((b) => b.status === "applied").length,
            claimed_batches: currentBatches,
          },
          binding_targets: [targetItem],
        };
      }
      return {};
    },
    apiPost: async (url, payload, opts) => {
      apiCalls.push({ method: "POST", url, payload, hasSignal: Boolean(opts && opts.signal) });
      if (url === "/maintenance/livingmemory-orphans/claim") {
        if (payload.dry_run) {
          return {
            ok: true,
            dry_run: true,
            candidate_count: currentOrphanCount,
            unaffected_count: 2,
            target: { summary: "私聊 阿宁 · telegram" },
            samples: [
              {
                id: "m_1",
                content_preview: "最喜欢热柚子茶",
                before: { scope: "unknown", visibility: "internal" },
                after: { scope: "private", visibility: "private_pair" },
              },
            ],
          };
        }
        if (pendingClaimResolve) {
          await new Promise((resolve) => {
            pendingClaimResolve = resolve;
          });
        }
        currentOrphanCount = 0;
        currentBatches = [
          {
            batch_id: "lmclaim_testbatch01",
            status: "applied",
            created_at: "2026-12-06T06:30:00+00:00",
            claimed_count: 3,
            target_summary: "私聊 阿宁 · telegram",
            backup_file: "memory.backup.before_livingmemory_claim.db",
          },
        ];
        return {
          ok: true,
          dry_run: false,
          batch_id: "lmclaim_testbatch01",
          claimed: 3,
          backup_file: "memory.backup.before_livingmemory_claim.db",
        };
      }
      if (url === "/maintenance/livingmemory-orphans/undo") {
        currentOrphanCount = 3;
        currentBatches = currentBatches.map((b) =>
          b.batch_id === payload.batch_id ? Object.assign({}, b, { status: "reverted" }) : b
        );
        return { ok: true, batch_id: payload.batch_id, status: "reverted", reverted: 3 };
      }
      if (url === "/import/livingmemory/run") {
        return { imported: 3, bound_orphans: 3 };
      }
      return { ok: true };
    },
    withBusy: async (_label, fn) => fn(),
    toast: (msg, level) => toasts.push({ msg, level }),
    invalidatePool: () => {
      invalidated += 1;
    },
    showInlineConfirmation: async () => {
      confirmCalls += 1;
      return true;
    },
  };

  vm.runInNewContext(migrateSlice, sandbox);
  assert.ok(views.migrate, "migrate 视图应已注册");

  // Error translator must produce plain Chinese with zero raw English error codes.
  assert.match(sandbox.translateLmOrphanError(new Error("admin_required")), /管理员/);
  assert.match(sandbox.translateLmOrphanError(new Error("Failed to fetch")), /网络/);
  assert.match(sandbox.translateLmOrphanError(new Error("file is not a database")), /已损坏/);

  const initialOrphanData = {
    ok: true,
    data: {
      orphan_status: {
        total_livingmemory: 5,
        orphan_total: 3,
        global_orphan_total: 2,
        active_batch_count: 0,
        claimed_batches: [],
      },
      binding_targets: [targetItem],
    },
  };

  const rendered = views.migrate.render({
    preset: { preset: "balanced" },
    allowedRoots: {},
    dbHealth: { ok: false },
    backups: { ok: false },
    shadowEmbed: { ok: false },
    lmOrphans: initialOrphanData,
    output: null,
  });
  assert.match(rendered, /id="livingMemoryOrphanCard"/);
  assert.match(rendered, /id="lmClaimTargetSelect"/);
  assert.match(rendered, /id="lmClaimPreviewBtn"/);
  assert.match(rendered, /id="lmClaimApplyBtn"/);
  assert.match(rendered, /id="lmImportTargetSelect"/);
  assert.match(rendered, /先预览影响/);
  assert.match(rendered, /一键认领/);
  assert.match(rendered, /待认领 · 3 条/);

  const cleanup = views.migrate.mount({ isConnected: true }, { lmOrphans: initialOrphanData });

  // 1) Preview impact (dry_run=true)
  await handlers.get("#lmClaimPreviewBtn:click")();
  assert.ok(slotHtml.includes("影响预览（未写入数据库）"));
  assert.ok(slotHtml.includes("预计认领 3 条孤儿/全局记忆"));
  assert.equal(0, invalidated, "预览不得失效池缓存");
  assert.ok(apiCalls.some((c) => c.url === "/maintenance/livingmemory-orphans/claim" && c.payload.dry_run === true && c.hasSignal));

  // 2) One-click claim with anti-double-click guard
  pendingClaimResolve = true;
  const firstClaimPromise = handlers.get("#lmClaimApplyBtn:click")();
  // Fire second rapid click while first is in-flight -> must be blocked by busy lock!
  await handlers.get("#lmClaimApplyBtn:click")();
  const claimPostCallsWhileInFlight = apiCalls.filter(
    (c) => c.url === "/maintenance/livingmemory-orphans/claim" && c.payload.dry_run === false
  );
  assert.equal(1, claimPostCallsWhileInFlight.length, "防连点锁应拦截重复认领提交");
  const release = pendingClaimResolve;
  pendingClaimResolve = null;
  if (typeof release === "function") release();
  await firstClaimPromise;

  assert.equal(1, invalidated, "认领完成后应失效池缓存");
  assert.ok(slotHtml.includes("lmclaim_testbatch01"), "认领完成后应展示新批次号");
  assert.ok(slotHtml.includes("撤销该批次"), "生效批次应渲染撤销按钮");
  assert.ok(toasts.some((t) => t.msg.includes("认领完成：已归属 3 条记忆")));

  // 3) Undo batch -> inline confirmation + POST undo
  assert.ok(handlers.has("undo:lmclaim_testbatch01"), "撤销按钮应绑定事件");
  await handlers.get("undo:lmclaim_testbatch01")();
  assert.equal(1, confirmCalls, "撤销批次必须使用非原生内联确认弹窗");
  assert.equal(2, invalidated, "撤销完成后应失效池缓存");
  assert.ok(
    apiCalls.some((c) => c.url === "/maintenance/livingmemory-orphans/undo" && c.payload.batch_id === "lmclaim_testbatch01" && c.hasSignal)
  );
  assert.ok(toasts.some((t) => t.msg.includes("撤销完成：已将 3 条记忆精确还原")));

  // 4) Tool 4 LivingMemory import passes binding_target when dropdown is selected
  await handlers.get("#lmRunBtn:click")();
  const importCall = apiCalls.find((c) => c.url === "/import/livingmemory/run");
  assert.ok(importCall, "点击执行导入应调用 /import/livingmemory/run");
  assert.equal(importCall.payload.binding_target.user_id, "u_tg_1");
  assert.equal(importCall.payload.binding_target.platform, "telegram");

  // 5) Unmount cleanup aborts in-flight AbortController
  const beforeAbort = abortedCount;
  cleanup();
  assert.ok(abortedCount > beforeAbort, "视图卸载清理函数应调用 AbortController.abort()");
});

test("Ctrl+K quick search indexes LivingMemory orphan claim card shortcut", () => {
  const entries = typeof engine.getPanelSearchEntries === "function"
    ? engine.getPanelSearchEntries()
    : engine.PANEL_NAV_ENTRIES || [];
  const entry = entries.find((it) => it && it.key === "maintenance.livingmemory_orphan_claim");
  assert.ok(entry, "search-engine.js 应注册 maintenance.livingmemory_orphan_claim 快捷入口");
  assert.equal(entry.viewId, "migrate");
  assert.equal(entry.focusTarget, "livingMemoryOrphanCard");

  const index = engine.prepare(entries, {
    getTitle: (it) => it.title,
    getDesc: (it) => it.desc,
    getKey: (it) => it.key,
    getGroup: (it) => it.group,
    getAliases: (it) => it.aliases,
    getPriority: (it) => it.priority,
  });

  for (const q of ["孤儿记忆", "global记忆", "一键认领", "撤销认领", "livingmemory-orphans"]) {
    const hits = engine.search(index, q, { limit: 5 });
    assert.ok(
      hits.some((h) => h.item.key === "maintenance.livingmemory_orphan_claim"),
      `快捷搜索「${q}」应命中 LivingMemory 孤儿认领卡片`
    );
  }
});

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

const appJs = fs.readFileSync(APP_JS_PATH, "utf8");
const appCss = fs.readFileSync(APP_CSS_PATH, "utf8");
const engine = require(SEARCH_ENGINE_PATH);

function sliceLedgerBlock(source) {
  const startMarker = "/* ---------- 记忆时光机 ---------- */";
  const endMarker = 'defineView("migrate", {';
  const startIdx = source.indexOf(startMarker);
  const endIdx = source.indexOf(endMarker, startIdx);
  assert.ok(startIdx >= 0 && endIdx > startIdx, "应能在 app.js 中定位记忆时光机区块");
  return source.slice(startIdx, endIdx);
}

function loadLedgerRuntime(overrides = {}) {
  const snippet = sliceLedgerBlock(appJs);
  const getCalls = [];
  const sandbox = {
    apiGet: async (url) => {
      getCalls.push(url);
      if (overrides.apiGet) return overrides.apiGet(url);
      return { ok: true, data: { items: [], total: 0, ttl_days: 30 } };
    },
    compact: (v, fallback) => {
      const t = String(v ?? "").trim();
      return t || (fallback === undefined ? "" : fallback);
    },
    int: (v) => {
      const n = Number(v);
      return Number.isFinite(n) ? Math.trunc(n) : 0;
    },
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    fmtTime: (iso) => String(iso || "-"),
    esc: engine.escapeHtml,
    card: (title, sub, body, actions, extra) =>
      `<section class="card ${extra || ""}"><h3>${engine.escapeHtml(title)}</h3><div class="sub">${engine.escapeHtml(sub || "")}</div><div class="actions">${actions || ""}</div><div class="body">${body || ""}</div></section>`,
    emptyState: (t, s) =>
      `<div class="empty"><b>${engine.escapeHtml(t)}</b><span>${engine.escapeHtml(s)}</span></div>`,
  };
  vm.runInNewContext(
    `${snippet}\nthis.__exports = { MUTATION_LEDGER_OP_META, MUTATION_LEDGER_STATUS_META, fetchMutationLedgerSnapshot, formatLedgerDateGroup, groupMutationLedgerByDate, renderMutationLedgerCard };`,
    sandbox
  );
  return { exports: sandbox.__exports, getCalls, snippet };
}

test("app.js has valid JavaScript syntax and registers rollback route in CONFIRMATION_ROUTES", () => {
  assert.doesNotThrow(() => new vm.Script(appJs, { filename: "app.js" }));
  const confStart = appJs.indexOf("const CONFIRMATION_ROUTES = new Set([");
  const confEnd = appJs.indexOf("]);", confStart);
  assert.ok(confStart >= 0 && confEnd > confStart);
  const confBlock = appJs.slice(confStart, confEnd);
  assert.match(confBlock, /"\/maintenance\/mutation-ledger\/rollback"/);
});

test("Time Machine block uses zero bare localStorage calls", () => {
  const { snippet } = loadLedgerRuntime();
  assert.doesNotMatch(snippet, /\blocalStorage\b/);
  const mountIdx = appJs.indexOf("const renderMutationLedgerSlot =");
  const mountEnd = appJs.indexOf("const bindDbHealthControls =", mountIdx);
  assert.ok(mountIdx >= 0 && mountEnd > mountIdx);
  const mountSlice = appJs.slice(mountIdx, mountEnd);
  assert.doesNotMatch(mountSlice, /\blocalStorage\b/);
});

test("renderMutationLedgerCard groups by date, shows Chinese copy, status badges, and rollback buttons", () => {
  const { exports: api } = loadLedgerRuntime();
  const nowRef = new Date(2026, 11, 6, 18, 0, 0);
  const todayIso = new Date(2026, 11, 6, 9, 30, 0).toISOString();
  const yestIso = new Date(2026, 11, 5, 22, 15, 0).toISOString();

  const sampleData = {
    ok: true,
    data: {
      ttl_days: 30,
      items: [
        {
          batch_id: "ml_decay_01",
          op_kind: "decay_archive",
          op_label: "睡眠衰减归档",
          actor: "sleep_decay",
          summary_text: "整理并归档了 12 条旧琐事，凝练成 1 条回忆",
          affected_count: 12,
          created_at: todayIso,
          status: "active",
          status_label: "可放回",
          can_rollback: true,
        },
        {
          batch_id: "ml_merge_02",
          op_kind: "dedup_merge",
          op_label: "记忆去重合并",
          actor: "maintenance_dedup",
          summary_text: "去重合并了 3 条重复记忆，保留了 1 条主记忆",
          affected_count: 3,
          created_at: yestIso,
          rolled_back_at: todayIso,
          status: "rolled_back",
          status_label: "已放回记忆",
          can_rollback: false,
        },
      ],
    },
  };

  const html = api.renderMutationLedgerCard(sampleData, "all", nowRef);
  assert.match(html, /记忆时光机/);
  assert.match(html, /今天 · 12月06日/);
  assert.match(html, /昨天 · 12月05日/);
  assert.match(html, /整理并归档了 12 条旧琐事，凝练成 1 条回忆/);
  assert.match(html, /影响 12 条/);
  assert.match(html, /data-ledger-rollback="ml_decay_01"/);
  assert.match(html, /放回记忆里/);
  assert.match(html, /已放回记忆/);
  // Rolled-back entry must NOT show another rollback button
  assert.doesNotMatch(html, /data-ledger-rollback="ml_merge_02"/);

  // Filter chip restricts rendered items cleanly
  const filteredHtml = api.renderMutationLedgerCard(sampleData, "dedup_merge", nowRef);
  assert.doesNotMatch(filteredHtml, /ml_decay_01/);
  assert.match(filteredHtml, /ml_merge_02/);
});

test("renderMutationLedgerCard strictly escapes XSS payloads and renders admin/empty notices gently", () => {
  const { exports: api } = loadLedgerRuntime();
  const xssPayload = '<script>alert("xss")</script><img src=x onerror=alert(1)>';
  const html = api.renderMutationLedgerCard(
    {
      ok: true,
      data: {
        ttl_days: 30,
        items: [
          {
            batch_id: 'ml_"><script>x()</script>',
            op_kind: "orphan_claim",
            op_label: xssPayload,
            actor: xssPayload,
            summary_text: xssPayload,
            affected_count: 2,
            created_at: "2026-12-06T08:00:00+00:00",
            status: "active",
            status_label: xssPayload,
            can_rollback: true,
          },
        ],
      },
    },
    "all"
  );
  assert.doesNotMatch(html, /<script>/i);
  assert.doesNotMatch(html, /<img\s+src=x/i);
  assert.match(html, /&lt;script&gt;alert\(&quot;xss&quot;\)&lt;\/script&gt;/);

  const adminErrHtml = api.renderMutationLedgerCard({ ok: false, error: "admin_required" }, "all");
  assert.match(adminErrHtml, /需要面板管理员身份/);

  const emptyHtml = api.renderMutationLedgerCard({ ok: true, data: { items: [], ttl_days: 30 } }, "all");
  assert.match(emptyHtml, /近 30 天还没有记忆整理变动/);
});

test("fetchMutationLedgerSnapshot queries /maintenance/mutation-ledger and handles errors", async () => {
  const { exports: api, getCalls } = loadLedgerRuntime({
    apiGet: async (url) => ({ data: { items: [{ batch_id: "ml_1" }], total: 1, ttl_days: 30, url } }),
  });
  const okRes = await api.fetchMutationLedgerSnapshot(30);
  assert.equal(okRes.ok, true);
  assert.equal(getCalls[0], "/maintenance/mutation-ledger?limit=30");
  assert.equal(okRes.data.items.length, 1);

  const errRt = loadLedgerRuntime({
    apiGet: async () => {
      throw new Error("admin_required");
    },
  });
  const errRes = await errRt.exports.fetchMutationLedgerSnapshot(50);
  assert.equal(errRes.ok, false);
  assert.equal(errRes.error, "admin_required");
});

test("migrate view rollback handler requires confirmation, posts rollback, invalidates pool, and refreshes", () => {
  const bindIdx = appJs.indexOf("const bindMutationLedgerControls = () => {");
  const bindEnd = appJs.indexOf("const runDbShrink =", bindIdx);
  assert.ok(bindIdx >= 0 && bindEnd > bindIdx);
  const block = appJs.slice(bindIdx, bindEnd);
  assert.match(block, /showInlineConfirmation\(/);
  assert.match(block, /apiPost\("\/maintenance\/mutation-ledger\/rollback",\s*\{\s*batch_id:\s*batchId\s*\}\)/);
  assert.match(block, /invalidatePool\(\)/);
  assert.match(block, /refreshMutationLedgerInPlace\(\{\s*showToast:\s*false\s*\}\)/);
  assert.match(block, /already_rolled_back/);
});

test("Time Machine CSS uses 0 hardcoded #hex colors, WCAG AA tokens, 375px responsiveness, and reduced motion", () => {
  const cssStart = appCss.indexOf("/* ---------- 记忆时光机时间轴 ---------- */");
  const cssEnd = appCss.indexOf("@media (max-width: 640px) {", cssStart);
  assert.ok(cssStart >= 0 && cssEnd > cssStart, "应能在 app.css 中定位记忆时光机样式区块");
  const ledgerCss = appCss.slice(cssStart, cssEnd);

  // Zero hardcoded hex colors
  assert.doesNotMatch(ledgerCss, /#[0-9a-fA-F]{3,8}\b/, "记忆时光机样式严禁硬编码 #hex 颜色");
  // Zero low-contrast --text-3 or broken --mono variable
  assert.doesNotMatch(ledgerCss, /var\(--text-3\)/, "记忆时光机样式不应使用低对比度 --text-3");
  assert.doesNotMatch(ledgerCss, /var\(--mono\)/, "应使用 var(--font-mono) 而非未定义的 var(--mono)");
  assert.match(ledgerCss, /var\(--font-mono\)/);
  assert.match(ledgerCss, /overflow-wrap:\s*anywhere;/);
  assert.match(ledgerCss, /min-width:\s*0;/);

  // Responsive <=640px block includes vertical stack & 44px touch target
  const mobileIdx = appCss.indexOf(".ledger-rewind-btn {", cssEnd);
  assert.ok(mobileIdx > cssEnd, "移动端媒体查询中应包含 .ledger-rewind-btn 规则");
  const mobileSlice = appCss.slice(cssEnd, appCss.indexOf("@media (prefers-reduced-motion: reduce)", cssEnd));
  assert.doesNotMatch(mobileSlice, /#[0-9a-fA-F]{3,8}\b/);
  assert.match(mobileSlice, /\.ledger-row\s*\{[^}]*flex-direction:\s*column;/);
  assert.match(mobileSlice, /\.ledger-rewind-btn\s*\{[^}]*min-height:\s*44px;/);

  // Reduced motion block includes ledger classes
  const reducedIdx = appCss.indexOf("@media (prefers-reduced-motion: reduce)");
  const reducedSlice = appCss.slice(reducedIdx);
  assert.match(reducedSlice, /\.ledger-card-wrap/);
  assert.match(reducedSlice, /\.ledger-row/);
});

test("Ctrl+K unified search indexes maintenance.mutation_ledger for both console and people homepage", () => {
  const entry = (engine.PANEL_NAV_ENTRIES || []).find((e) => e.key === "maintenance.mutation_ledger");
  assert.ok(entry, "PANEL_NAV_ENTRIES 必须注册 maintenance.mutation_ledger");
  assert.equal(entry.viewId, "migrate");
  assert.equal(entry.focusTarget, "mutationLedgerCard");

  const schema = JSON.parse(fs.readFileSync(path.join(ROOT, "_conf_schema.json"), "utf8"));
  const built = engine.buildUnifiedSearchCatalog({ schema, navEntries: engine.PANEL_NAV_ENTRIES });
  const index = engine.prepare(built.catalog);

  for (const query of ["记忆时光机", "时光机", "放回时间轴", "jysgj"]) {
    const hits = engine.search(index, query, { limit: 3 });
    assert.ok(hits.length > 0, `搜「${query}」应有命中结果`);
    assert.equal(
      hits[0].item.key,
      "maintenance.mutation_ledger",
      `搜「${query}」应首条命中 maintenance.mutation_ledger，实际: ${hits.map((h) => h.item.key).join(",")}`
    );
    assert.equal(hits[0].item.focusTarget, "mutationLedgerCard");
  }

  for (const query of ["可回滚审计", "撤回", "回滚"]) {
    const hits = engine.search(index, query, { limit: 5 });
    assert.ok(
      hits.some((h) => h.item.key === "maintenance.mutation_ledger"),
      `搜「${query}」Top-5 应包含 maintenance.mutation_ledger，实际: ${hits.map((h) => h.item.key).join(",")}`
    );
  }

  // Ensure migrate view pendingViewFocus supports .ledger-card-wrap highlighting
  assert.match(appJs, /\.closest\([^)]*\.ledger-card-wrap/);
});

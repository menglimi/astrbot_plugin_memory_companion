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

const engine = require(SEARCH_ENGINE_PATH);

function extractHealthClinicSnippet() {
  const source = fs.readFileSync(APP_JS_PATH, "utf8");
  const start = source.indexOf("/* ---------- 记忆健康诊所 ---------- */");
  const end = source.indexOf("/* ---------- 自动备份与滚动快照 ---------- */");
  assert.ok(start > 0 && end > start, "应能在 app.js 中定位记忆健康诊所代码段");
  return source.slice(start, end);
}

function loadHealthClinicRuntime(overrides) {
  const snippet = extractHealthClinicSnippet();
  const calls = [];
  const docListeners = new Map();
  const appended = [];

  const makeMockOverlay = () => {
    const elListeners = new Map();
    const classes = new Set();
    const el = {
      className: "",
      innerHTML: "",
      offsetWidth: 100,
      classList: {
        add: (c) => classes.add(c),
        remove: (c) => classes.delete(c),
        contains: (c) => classes.has(c),
      },
      addEventListener: (type, fn) => {
        if (!elListeners.has(type)) elListeners.set(type, new Set());
        elListeners.get(type).add(fn);
      },
      removeEventListener: (type, fn) => {
        if (elListeners.has(type)) elListeners.get(type).delete(fn);
      },
      dispatch: (type, ev) => {
        for (const fn of elListeners.get(type) || []) fn(ev);
      },
      querySelector: () => ({ focus: () => {} }),
      remove: () => {
        el.removed = true;
      },
      removed: false,
    };
    return el;
  };

  const sandbox = {
    window: {
      setTimeout: (fn) => {
        fn();
        return 1;
      },
      clearTimeout: () => {},
    },
    document: {
      activeElement: null,
      contains: () => false,
      createElement: () => makeMockOverlay(),
      addEventListener: (type, fn) => {
        if (!docListeners.has(type)) docListeners.set(type, new Set());
        docListeners.get(type).add(fn);
      },
      removeEventListener: (type, fn) => {
        if (docListeners.has(type)) docListeners.get(type).delete(fn);
      },
      body: {
        appendChild: (el) => {
          appended.push(el);
        },
      },
    },
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => true,
    apiGet: async (url) => {
      calls.push({ method: "GET", url });
      return { ok: true, scan: { probes: [], healthy_count: 6, issue_count: 0, total_probes: 6 } };
    },
    apiPost: async (url, body) => {
      calls.push({ method: "POST", url, body });
      return { ok: true };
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
    esc: engine.escapeHtml,
    card: (title, sub, body, actions, extra) =>
      `<section class="card ${extra || ""}"><h3>${engine.escapeHtml(title)}</h3><div class="sub">${engine.escapeHtml(sub || "")}</div><div class="actions">${actions || ""}</div><div class="body">${body || ""}</div></section>`,
    emptyState: (t, s) =>
      `<div class="empty"><b>${engine.escapeHtml(t)}</b><span>${engine.escapeHtml(s)}</span></div>`,
    ...(overrides || {}),
  };

  vm.runInNewContext(
    `${snippet}\nthis.__exports = { HEALTH_CLINIC_SEVERITY_META, HEALTH_CLINIC_IME_GRACE_MS, isHealthClinicImeEvent, fetchHealthClinicScan, previewHealthClinicProbe, repairHealthClinicProbe, renderHealthClinicPreviewHtml, showHealthClinicPreviewModal, renderHealthClinicCard };`,
    sandbox
  );
  return { ...sandbox.__exports, calls, docListeners, appended };
}

function parseHexColor(hex) {
  const clean = hex.replace("#", "").trim();
  const full = clean.length === 3 ? clean.split("").map((c) => c + c).join("") : clean;
  return [
    parseInt(full.slice(0, 2), 16),
    parseInt(full.slice(2, 4), 16),
    parseInt(full.slice(4, 6), 16),
  ];
}

function mixRgb(c1, pct1, c2) {
  const w1 = pct1 / 100;
  const w2 = 1 - w1;
  return [c1[0] * w1 + c2[0] * w2, c1[1] * w1 + c2[1] * w2, c1[2] * w1 + c2[2] * w2];
}

function relativeLuminance(rgb) {
  const lin = rgb.map((v) => {
    const s = v / 255;
    return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  });
  return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2];
}

function contrastRatio(rgbA, rgbB) {
  const l1 = relativeLuminance(rgbA);
  const l2 = relativeLuminance(rgbB);
  const hi = Math.max(l1, l2);
  const lo = Math.min(l1, l2);
  return (hi + 0.05) / (lo + 0.05);
}

function extractThemeTokens(css, blockHeader) {
  const idx = css.indexOf(blockHeader);
  assert.ok(idx >= 0, `未找到主题色块: ${blockHeader}`);
  const end = css.indexOf("}", idx);
  const block = css.slice(idx, end);
  const tokens = {};
  for (const m of block.matchAll(/(--[a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{3,6})\s*;/g)) {
    tokens[m[1]] = parseHexColor(m[2]);
  }
  return tokens;
}

test("app.js 与 search-engine.js 语法有效、接入全部 3 条诊所接口且 0 裸 localStorage", () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const engineSource = fs.readFileSync(SEARCH_ENGINE_PATH, "utf8");
  new vm.Script(appSource, { filename: "app.js" });
  new vm.Script(engineSource, { filename: "search-engine.js" });

  const clinicSnippet = extractHealthClinicSnippet();
  assert.doesNotMatch(clinicSnippet, /\blocalStorage\b/, "记忆健康诊所禁止裸用 localStorage");
  assert.match(clinicSnippet, /apiGet\("\/maintenance\/health-clinic\/scan"\s*[,)]/);
  assert.match(clinicSnippet, /apiPost\("\/maintenance\/health-clinic\/preview"/);
  assert.match(clinicSnippet, /apiPost\("\/maintenance\/health-clinic\/repair"/);
  assert.match(appSource, /id="healthClinicSlot"/);
});

test("健康诊所 CSS 严守纯设计令牌：0 #hex、0 rgb/rgba、0 backdrop-filter、375px 防溢出与深浅色 WCAG AA >= 4.5:1", () => {
  const css = fs.readFileSync(APP_CSS_PATH, "utf8");
  const start = css.indexOf(".health-clinic-wrap {");
  const reducedIdx = css.indexOf("@media (prefers-reduced-motion: reduce)", start);
  assert.ok(start > 0 && reducedIdx > start, "app.css 应包含 .health-clinic-wrap 样式区块");
  const clinicCss = css.slice(start, reducedIdx);

  assert.doesNotMatch(clinicCss, /#[0-9a-fA-F]{3,8}\b/, "健康诊所 CSS 禁止硬编码 #hex");
  assert.doesNotMatch(clinicCss, /\brgba?\s*\(/i, "健康诊所 CSS 禁止硬编码 rgb()/rgba()");
  assert.doesNotMatch(clinicCss, /backdrop-filter\s*:/i, "健康诊所 CSS 禁止 backdrop-filter");
  assert.doesNotMatch(clinicCss, /var\(--text-3\)/, "健康诊所文字禁用低对比度 --text-3");
  assert.match(clinicCss, /@media\s*\(max-width:\s*640px\)/, "应包含 375px 窄屏媒体查询");
  assert.match(clinicCss, /\.health-clinic-item-head\s*\{[\s\S]*flex-direction:\s*column/, "窄屏卡片头应垂直堆叠");
  assert.match(clinicCss, /\.health-clinic-actions\s*\{[\s\S]*flex-direction:\s*column/, "窄屏操作按钮应垂直堆叠");
  assert.match(clinicCss, /min-width:\s*0/, "弹性子项必须包含 min-width: 0 防止撑爆 375px");
  assert.match(clinicCss, /overflow-wrap:\s*anywhere/, "长 ID/SQL 必须支持任意处换行防止横向溢出");
  assert.match(
    css.slice(reducedIdx, css.indexOf("\n}", reducedIdx) + 2),
    /\.health-clinic-wrap[\s\S]*\.health-clinic-modal/,
    "诊所的 prefers-reduced-motion 区块应覆盖卡片和弹窗的过渡动画"
  );

  // 实算深浅两套主题下核心文字与徽标对比度 >= 4.5:1 (WCAG AA)
  const dark = extractThemeTokens(css, '[data-theme="dark"] {');
  const light = extractThemeTokens(css, '[data-theme="light"] {');
  for (const [themeName, t] of [["dark", dark], ["light", light]]) {
    assert.ok(
      contrastRatio(t["--text"], t["--surface-2"]) >= 4.5,
      `${themeName} 主文字在 --surface-2 上对比度须 >= 4.5:1`
    );
    assert.ok(
      contrastRatio(t["--text-2"], t["--surface-2"]) >= 4.5,
      `${themeName} 次级文字在 --surface-2 上对比度须 >= 4.5:1`
    );
    for (const [token, fgPct, bgPct] of [
      ["--ok", 40, 12],
      ["--warn", 38, 12],
      ["--danger", 40, 12],
    ]) {
      const fg = mixRgb(t[token], fgPct, t["--text"]);
      const bg = mixRgb(t[token], bgPct, t["--surface"]);
      const ratio = contrastRatio(fg, bg);
      assert.ok(
        ratio >= 4.5,
        `${themeName} ${token} 徽标对比度 ${ratio.toFixed(2)}:1 低于 WCAG AA 4.5:1`
      );
    }
  }
});

test("renderHealthClinicCard 正确展示 6/6 健康、动态探针数、第 6 探针防出戏归档与 XSS 严格转义", () => {
  const { renderHealthClinicCard } = loadHealthClinicRuntime();

  const healthyHtml = renderHealthClinicCard(
    {
      ok: true,
      scan: {
        overall_status: "healthy",
        healthy_count: 6,
        issue_count: 0,
        total_probes: 6,
        total_affected: 0,
        duration_ms: 2.4,
        probes: [
          {
            probe_id: "onebot_platform_alias_conflict",
            healthy: true,
            severity: "ok",
            title_zh: "OneBot 平台别名冲突",
            summary_zh: "未发现冲突",
            description_zh: "检查平台别名",
            action_hint_zh: "合并平台别名映射",
            affected_count: 0,
            sample_items: [],
            fixable: false,
          },
        ],
      },
    },
    null
  );
  assert.match(healthyHtml, /id="healthClinicCard"/);
  assert.match(healthyHtml, /6 项纯只读诊断探针/);
  assert.doesNotMatch(healthyHtml, /5 项纯只读/);
  assert.match(healthyHtml, /6\/6 项全部健康/);
  assert.match(healthyHtml, /data-clinic-preview="onebot_platform_alias_conflict"/);
  assert.match(healthyHtml, /修复方式：合并平台别名映射/);
  assert.match(healthyHtml, /当前健康<\/button>/);

  const dirtyHtml = renderHealthClinicCard(
    {
      ok: true,
      scan: {
        overall_status: "needs_attention",
        healthy_count: 4,
        issue_count: 2,
        total_probes: 6,
        total_affected: 3,
        duration_ms: 3.1,
        probes: [
          {
            probe_id: "ghost_person_weight_rows",
            healthy: false,
            severity: "warn",
            title_zh: '幽灵人物 <img src=x onerror="alert(1)">',
            summary_zh: '发现 2 条幽灵行 <script>evil()</script>',
            description_zh: "检查 memory_count=0",
            action_hint_zh: '清理残留 <script>hint()</script>',
            affected_count: 2,
            sample_items: [
              {
                label: '"><svg onload=alert(1)>',
                detail_zh: "自动残留行",
              },
            ],
            fixable: true,
          },
          {
            probe_id: "meta_narrative_pollution",
            healthy: false,
            severity: "warn",
            title_zh: "防出戏体检 · 出戏旧记忆扫描",
            summary_zh: "发现 1 条出戏旧摘要",
            description_zh: "自动排查跳出角色视角的出戏旧摘要，一键安全归档移出召回并完整保留原文。",
            action_hint_zh: "安全归档：将出戏旧摘要移出日常召回，原文与对话记录 100% 完整保留。",
            affected_count: 1,
            sample_items: [],
            fixable: true,
          },
        ],
      },
    },
    {
      ok: true,
      summary_zh: "已完成修复",
      backup: { filename: 'mem.<script>x</script>.db' },
    }
  );
  assert.match(dirtyHtml, /发现 2 项待处理（共 3 处）/);
  assert.match(dirtyHtml, /data-clinic-repair="ghost_person_weight_rows"/);
  assert.match(dirtyHtml, /自动备份并一键修复/);
  assert.match(dirtyHtml, /data-clinic-repair="meta_narrative_pollution"[^>]*>自动备份并一键归档<\/button>/);
  assert.match(dirtyHtml, /防出戏体检 · 出戏旧记忆扫描/);
  assert.match(dirtyHtml, /修复方式：安全归档：将出戏旧摘要移出日常召回/);
  assert.doesNotMatch(dirtyHtml, /<script>/i, "禁止未转义 script 标签");
  assert.doesNotMatch(dirtyHtml, /<img src=x/i, "禁止未转义 img 注入");
  assert.doesNotMatch(dirtyHtml, /<svg onload=/i, "禁止未转义 svg 注入");
  assert.match(dirtyHtml, /&lt;script&gt;/);
});

test("renderHealthClinicPreviewHtml 与 showHealthClinicPreviewModal 干跑展示、XSS 转义及 IME 安全", async () => {
  const rt = loadHealthClinicRuntime();

  const html = rt.renderHealthClinicPreviewHtml({
    probe_id: "legacy_partial_edge_index",
    title_zh: "知识图谱边索引退化检查",
    severity: "warn",
    already_healthy: false,
    affected_count: 1,
    summary_zh: "检测到局部索引",
    planned_actions_zh: ["DROP INDEX 后重建全量索引"],
    backup_plan_zh: "执行前自动冷备",
    affected_items: [
      {
        index_name: "idx_knowledge_edges_source_memory",
        detail_zh: '<img src=x onerror="pwn()"> 局部索引',
      },
    ],
  });
  assert.match(html, /纯只读干跑预览/);
  assert.match(html, /自动冷备前置保护/);
  assert.doesNotMatch(html, /<img src=x/i);

  // IME safety checks
  assert.equal(true, rt.isHealthClinicImeEvent({ key: "Escape", isComposing: true }));
  assert.equal(true, rt.isHealthClinicImeEvent({ key: "Escape", keyCode: 229 }));
  assert.equal(true, rt.isHealthClinicImeEvent({ key: "Process" }));
  assert.equal(true, rt.isHealthClinicImeEvent({ key: "Escape" }, { composing: false, lastEndAt: Date.now() }));
  assert.equal(
    false,
    rt.isHealthClinicImeEvent({ key: "Escape" }, { composing: false, lastEndAt: Date.now() - 500 })
  );

  // Modal Escape ignored during IME composition, closes on normal Escape and unregisters listener.
  const modalPromise = rt.showHealthClinicPreviewModal({
    probe_id: "ghost_person_weight_rows",
    title_zh: "幽灵人物权重行",
    already_healthy: false,
    affected_count: 1,
    summary_zh: "发现 1 条幽灵行",
  });
  assert.equal(1, rt.appended.length);
  const keyListeners = rt.docListeners.get("keydown");
  assert.equal(1, keyListeners.size);
  const [onKeyDown] = Array.from(keyListeners);

  // Composing Escape must NOT close modal.
  onKeyDown({ key: "Escape", isComposing: true, preventDefault: () => {} });
  assert.equal(1, keyListeners.size, "IME 组合态 Escape 不得关闭预览弹窗");

  // Normal Escape closes modal and removes document keydown listener.
  onKeyDown({ key: "Escape", isComposing: false, preventDefault: () => {} });
  const result = await modalPromise;
  assert.equal("close", result);
  assert.equal(0, keyListeners.size, "弹窗关闭后必须注销 keydown 监听防止泄漏");
  assert.equal(true, rt.appended[0].removed);
});

test("search-engine.js 收录记忆健康诊所 6 项探针（含防出戏/一键归档）且不抢占数据库体检首命中", () => {
  const entries = engine.getPanelSearchEntries();
  const clinicEntry = entries.find((item) => item.key === "maintenance.health_clinic");
  assert.ok(clinicEntry, "应注册 maintenance.health_clinic 快捷入口");
  assert.equal("migrate", clinicEntry.viewId);
  assert.equal("healthClinicCard", clinicEntry.focusTarget);
  assert.match(clinicEntry.desc, /6 项只读诊断探针/);
  assert.doesNotMatch(clinicEntry.desc, /5 项只读诊断探针/);

  const index = engine.prepare(entries);
  for (const query of [
    "记忆健康诊所",
    "健康诊所",
    "jkzs",
    "防出戏",
    "出戏",
    "戏内",
    "元叙事",
    "角色扮演污染",
    "一键归档",
    "meta_narrative_pollution",
    "fcx",
  ]) {
    const clinicHit = engine.search(index, query, { limit: 3 });
    assert.ok(clinicHit.length > 0, `搜「${query}」应有命中结果`);
    assert.equal("maintenance.health_clinic", clinicHit[0].item.key, `搜「${query}」应首条命中 maintenance.health_clinic`);
  }

  const dbHit = engine.search(index, "数据库体检", { limit: 3 });
  assert.equal("maintenance.db_optimize", dbHit[0].item.key, "不得破坏数据库体检首命中排序");

  const batchHit = engine.search(index, "批量操作", { limit: 3 });
  assert.equal("inspect.batch", batchHit[0].item.key, "不得破坏记忆批量操作首命中排序");

  // Repair flow refreshes shadow embedding card alongside backups & DB health
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const repairIdx = appSource.indexOf("const runHealthClinicRepair =");
  const repairEnd = appSource.indexOf("const runHealthClinicPreview =", repairIdx);
  assert.ok(repairIdx > 0 && repairEnd > repairIdx);
  assert.match(appSource.slice(repairIdx, repairEnd), /refreshShadowEmbedInPlace\(/);
});

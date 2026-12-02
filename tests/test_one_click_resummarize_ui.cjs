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

function sliceDrawerBlock(source) {
  const starts = [
    "/* ============================================================\r\n   记忆详情抽屉",
    "/* ============================================================\n   记忆详情抽屉",
  ];
  const ends = [
    "async function openAssemblyViewer(",
  ];
  const startIdx = starts.map((m) => source.indexOf(m)).find((i) => i >= 0);
  const endIdx = ends.map((m) => source.indexOf(m, startIdx)).find((i) => i > startIdx);
  assert.ok(startIdx >= 0 && endIdx > startIdx, "应能在 app.js 定位记忆详情抽屉区块");
  return source.slice(startIdx, endIdx);
}

function loadDrawerRuntime(overrides = {}) {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const slice = sliceDrawerBlock(appSource);
  const elements = overrides.elements || new Map();
  const postCalls = [];
  const toastCalls = [];
  const drawerCalls = [];
  let invalidated = 0;
  let refreshed = 0;
  let confirmCalls = 0;

  const sandbox = {
    TYPE_LABEL: { conversation_summary: "阶段总结" },
    SCOPE_META: { private: { label: "私聊" } },
    WEIGHT_LABEL: {},
    VISIBILITY_LABEL: { private_pair: "私聊可见" },
    REALITY_LABEL: { llm_summary: "模型总结" },
    LIFECYCLE_LABEL: { stable_memory: "稳定记忆" },
    VALIDITY_LABEL: { active: "有效" },
    DURABILITY_LABEL: { normal: "常规" },
    SENSITIVITY_LABEL: { internal: "内部" },
    esc: engine.escapeHtml,
    compact: (v, fallback) => {
      const t = String(v ?? "").trim();
      return t || (fallback === undefined ? "" : fallback);
    },
    clip: (v, n) => String(v ?? "").slice(0, n),
    int: (v) => Number.parseInt(String(v || "0"), 10) || 0,
    num: (v) => (Number.isFinite(Number(v)) ? Number(v).toFixed(2) : "-"),
    fmtTime: (v) => String(v || ""),
    badge: (text, tone) => `<span class="badge is-${tone || ""}">${engine.escapeHtml(text)}</span>`,
    memoryTone: () => "private",
    memoryTitle: (m) => (m && m.content) || "记忆",
    $: (sel) => elements.get(sel) || null,
    $$: () => [],
    microState: {},
    apiGet: async () => ({}),
    apiPost: async (url, payload) => {
      postCalls.push({ url, payload });
      if (overrides.apiPost) return overrides.apiPost(url, payload);
      return { ok: true };
    },
    withBusy: async (_label, fn) => fn(),
    invalidatePool: () => {
      invalidated += 1;
    },
    toast: (msg, tone) => toastCalls.push({ msg, tone }),
    closeDrawer: () => {},
    refresh: () => {
      refreshed += 1;
    },
    openDrawer: (title, sub, html) => drawerCalls.push({ title, sub, html }),
    openAssemblyViewer: () => {},
    showInlineConfirmation: async () => {
      confirmCalls += 1;
      return true;
    },
  };
  vm.runInNewContext(slice, sandbox);
  return {
    sandbox,
    postCalls,
    toastCalls,
    drawerCalls,
    getInvalidated: () => invalidated,
    getRefreshed: () => refreshed,
    getConfirmCalls: () => confirmCalls,
  };
}

test("memoryDetailHtml renders resummarize card only when eligible or revertible and shows source count badge", () => {
  const rt = loadDrawerRuntime();

  // Not eligible (1 source event, no revert history) -> card omitted
  const htmlIneligible = rt.sandbox.memoryDetailHtml({
    id: "mem_1",
    memory_type: "conversation_summary",
    scope: "private",
    content: "单条内容",
    source_event_count: 1,
    resummarize_eligible: false,
    can_revert_resummarize: false,
  });
  assert.doesNotMatch(htmlIneligible, /id="memoryResummarizeCard"/);

  // Explicitly ineligible from backend even when source_event_count >= 2 (e.g. bot_personal_bridge) -> card omitted
  const htmlExplicitFalse = rt.sandbox.memoryDetailHtml({
    id: "mem_bridge",
    memory_type: "persona_life",
    scope: "private",
    content: "桥接档案内容",
    source_event_count: 12,
    resummarize_eligible: false,
    can_revert_resummarize: false,
  });
  assert.doesNotMatch(htmlExplicitFalse, /id="memoryResummarizeCard"/);

  // Eligible with 12 preserved source events -> renders apply + preview buttons & badge
  const htmlEligible = rt.sandbox.memoryDetailHtml({
    id: "mem_12",
    memory_type: "conversation_summary",
    scope: "private",
    content: "旧版摘要内容",
    source_event_count: 12,
    resummarize_eligible: true,
    can_revert_resummarize: false,
  });
  assert.match(htmlEligible, /id="memoryResummarizeCard"/);
  assert.match(htmlEligible, /基于 12 条原文/);
  assert.match(htmlEligible, /id="resummarizeApplyBtn"/);
  assert.match(htmlEligible, /用原文重新总结/);
  assert.match(htmlEligible, /id="resummarizePreviewBtn"/);
  assert.doesNotMatch(htmlEligible, /id="resummarizeRevertBtn"/);

  // Revertible -> renders revert button and version count badge
  const htmlRevertible = rt.sandbox.memoryDetailHtml({
    id: "mem_12",
    memory_type: "conversation_summary",
    scope: "private",
    content: "新版摘要内容",
    source_event_count: 12,
    resummarize_eligible: true,
    can_revert_resummarize: true,
    resummarize_history_count: 2,
  });
  assert.match(htmlRevertible, /id="resummarizeRevertBtn"/);
  assert.match(htmlRevertible, /撤销重总结/);
  assert.match(htmlRevertible, /可撤销 · 2 版/);
});

test("bindMemoryActions wires preview diff, confirm apply with inline revert banner, and confirmed revert", async () => {
  const listeners = new Map();
  const makeBtn = (id) => ({
    id,
    disabled: false,
    addEventListener: (ev, fn) => {
      if (ev === "click") listeners.set(`#${id}`, fn);
    },
  });
  const slot = { innerHTML: "" };
  const elements = new Map([
    ["#memoryResummarizeCard", { dataset: { sourceCount: "12" } }],
    ["#resummarizeSlot", slot],
    ["#resummarizePreviewBtn", makeBtn("resummarizePreviewBtn")],
    ["#resummarizeApplyBtn", makeBtn("resummarizeApplyBtn")],
    ["#resummarizeRevertBtn", makeBtn("resummarizeRevertBtn")],
    ["#resummarizeConfirmApplyBtn", makeBtn("resummarizeConfirmApplyBtn")],
    ["#resummarizeCancelPreviewBtn", makeBtn("resummarizeCancelPreviewBtn")],
    ["#resummarizeInlineRevertBtn", makeBtn("resummarizeInlineRevertBtn")],
  ]);

  const rt = loadDrawerRuntime({
    elements,
    apiPost: async (_url, payload) => {
      if (payload.action === "preview") {
        return {
          ok: true,
          action: "preview",
          source_event_count: 12,
          provider_id: "strong_model",
          before: { content: "旧版摘要" },
          after: { content: "新版清晰摘要", key_facts: ["关键事实 A"] },
        };
      }
      if (payload.action === "apply") {
        return {
          ok: true,
          action: "apply",
          source_event_count: 12,
          can_revert_resummarize: true,
          memory: {
            id: "mem_12",
            content: "新版清晰摘要",
            source_event_count: 12,
            resummarize_eligible: true,
            can_revert_resummarize: true,
            resummarize_history_count: 1,
          },
        };
      }
      if (payload.action === "revert") {
        return {
          ok: true,
          action: "revert",
          source_event_count: 12,
          can_revert_resummarize: false,
          memory: {
            id: "mem_12",
            content: "旧版摘要",
            source_event_count: 12,
            resummarize_eligible: true,
            can_revert_resummarize: false,
            resummarize_history_count: 0,
          },
        };
      }
      return { ok: true };
    },
  });

  rt.sandbox.bindMemoryActions("mem_12");

  // 1) Click Preview -> renders before/after diff box & confirm button
  await listeners.get("#resummarizePreviewBtn")();
  assert.match(slot.innerHTML, /resummarizePreviewBox/);
  assert.match(slot.innerHTML, /旧版摘要/);
  assert.match(slot.innerHTML, /新版清晰摘要/);
  assert.match(slot.innerHTML, /关键事实 A/);

  // 2) Click Confirm Apply inside preview -> applies & renders inline revert banner
  await listeners.get("#resummarizeConfirmApplyBtn")();
  assert.equal(1, rt.getInvalidated());
  assert.equal(1, rt.drawerCalls.length);
  assert.match(slot.innerHTML, /resummarizeInlineRevertBtn/);
  assert.match(slot.innerHTML, /撤销重总结/);

  // 3) Click Inline Revert -> prompts inline confirmation & reverts cleanly
  await listeners.get("#resummarizeInlineRevertBtn")();
  assert.equal(1, rt.getConfirmCalls());
  assert.equal(2, rt.getInvalidated());
  assert.equal(2, rt.drawerCalls.length);
  assert.deepEqual(
    rt.postCalls.map((c) => [c.url, c.payload.id, c.payload.action]),
    [
      ["/memory/resummarize", "mem_12", "preview"],
      ["/memory/resummarize", "mem_12", "apply"],
      ["/memory/resummarize", "mem_12", "revert"],
    ]
  );
});

test("new .resummarize-* CSS obeys 0 #hex, 0 backdrop-filter, mobile single-column stacking, and reduced-motion override", () => {
  const css = fs.readFileSync(APP_CSS_PATH, "utf8");
  const startIdx = css.indexOf("/* ---------- 记忆详情抽屉：基于原文一键重新总结 ---------- */");
  assert.ok(startIdx > 0, "app.css 应包含 .resummarize-* 样式区块");
  const slice = css.slice(startIdx);

  assert.doesNotMatch(slice, /#[0-9a-fA-F]{3,8}\b/, "新增 CSS 不得包含硬编码 #hex 颜色");
  assert.doesNotMatch(slice, /backdrop-filter/i, "新增 CSS 不得包含 backdrop-filter");
  assert.match(slice, /@media \(max-width: 720px\)[\s\S]*\.resummarize-diff[\s\S]*grid-template-columns:\s*minmax\(0,\s*1fr\)/);

  const spinnerIdx = slice.indexOf(".resummarize-spinner");
  const reducedIdx = slice.indexOf("@media (prefers-reduced-motion: reduce)");
  assert.ok(reducedIdx > spinnerIdx, "prefers-reduced-motion 必须位于 .resummarize-spinner 之后以正确覆盖动画");
});

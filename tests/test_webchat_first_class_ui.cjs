"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const ACL_VIEW_PATH = path.join(PANEL_DIR, "acl-view.js");
const APP_JS_PATH = path.join(PANEL_DIR, "app.js");

const aclView = require(ACL_VIEW_PATH);

function escHtml(v) {
  return String(v ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function makeAclHost() {
  return {
    $: () => null,
    $$: () => [],
    kpi: (label, value, foot, tone) =>
      `<article class="kpi" data-tone="${escHtml(tone || "")}"><span>${escHtml(label)}</span><b>${escHtml(value)}</b><small>${escHtml(foot || "")}</small></article>`,
    badge: (text, tone) => `<span class="badge" data-tone="${escHtml(tone || "")}">${escHtml(text)}</span>`,
    card: (title, sub, body, actions, cls) =>
      `<section class="card ${escHtml(cls || "")}"><h3>${escHtml(title)}</h3><div class="sub">${escHtml(sub || "")}</div>${body || ""}${actions || ""}</section>`,
    emptyState: (t, s) => `<div class="empty"><b>${escHtml(t)}</b><span>${escHtml(s)}</span></div>`,
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    toast: () => {},
    withBusy: async (_m, fn) => fn(),
    bindSmoothDetails: () => {},
    registerCleanup: () => {},
    refreshInPlace: async () => {},
    rerenderLocal: () => {},
    api: {
      aclExplain: async () => ({}),
      aclUpsert: async () => ({}),
      aclDelete: async () => ({}),
      aclPolicy: async () => ({}),
      aclPolicyDelete: async () => ({}),
      aclBatch: async () => ({}),
      updateScopeControl: async () => ({}),
    },
  };
}

function loadMicroscopeSuggestions(buckets) {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const startMarker = "/* ============================================================\r\n   视图：记忆显微镜";
  const startAlt = "/* ============================================================\n   视图：记忆显微镜";
  const startIdx = appSource.indexOf(startMarker) >= 0 ? appSource.indexOf(startMarker) : appSource.indexOf(startAlt);
  const endMarker = "/* ============================================================\r\n   视图：互动协同";
  const endAlt = "/* ============================================================\n   视图：互动协同";
  const endIdx = appSource.indexOf(endMarker) >= 0 ? appSource.indexOf(endMarker) : appSource.indexOf(endAlt);
  assert.ok(startIdx > 0 && endIdx > startIdx);
  const slice = appSource.slice(startIdx, endIdx);
  const sandbox = {
    state: { buckets },
    VISIBILITY_LABEL: { private_pair: "私聊专属", group_public: "群内公开", global_shared: "全局共享" },
    defineView: () => {},
    esc: escHtml,
    compact: (v, fb) => {
      const t = String(v ?? "").trim();
      return t || (fb === undefined ? "" : fb);
    },
    clip: (v) => String(v ?? ""),
    int: (v) => parseInt(v, 10) || 0,
    num: (v) => Number(v || 0).toFixed(2),
    fmtTime: (v) => String(v || "-"),
    badge: (t) => `<span>${escHtml(t)}</span>`,
    card: (_t, _s, b) => b || "",
    memoryTone: () => "fact",
    typeLabel: () => "事实",
    memoryTitle: () => "",
    apiGet: async () => ({}),
    apiTry: async (fn, fb) => { try { return await fn(); } catch (_) { return fb; } },
    apiPost: async () => ({}),
    withBusy: async (_l, fn) => fn(),
    toast: () => {},
    go: () => {},
    openMemory: () => {},
    $: () => null,
    $$: () => [],
  };
  vm.createContext(sandbox);
  vm.runInContext(
    slice + "\n;globalThis.__ex = { microBucketSuggestions, hasExternalRealMicroBucket };",
    sandbox
  );
  return sandbox.__ex;
}

function baseAclData(windows, rules = [], policies = []) {
  return {
    scope_control: {
      private_capture_enabled: true,
      group_capture_enabled: true,
      private_recall_enabled: true,
      group_recall_enabled: true,
      private_topology_enabled: true,
      group_topology_enabled: true,
    },
    visibility_defaults: {
      enable_acl_rules: true,
      allow_group_public_in_private: true,
      allow_self_timeline_everywhere: true,
      hide_pending_review: true,
    },
    windows,
    rules,
    policies,
    effective_pairs: [],
    diagnostics: { redundant_rule_ids: [], open_group_warnings: [], real_pair_stats: {} },
  };
}

test("Scenario A (Pure WebChat user 小白金): active webchat! promoted in ACL Topology and Microscope", () => {
  const pureWebchatWindows = [
    {
      scope: "private",
      id: "webchat!小白金!11223344-5566-7788-99aa-bbccddeeff00",
      sample_session_id: "webchat:FriendMessage:webchat!小白金!11223344-5566-7788-99aa-bbccddeeff00",
      window_category: "private",
      is_system: false,
      display_name: "WebChat · 小白金",
      target_kind: "webchat",
      memory_count: 12,
    },
    {
      scope: "private",
      id: "bot_personal:aa11bb22",
      window_category: "bot_personal_archive",
      is_system: true,
      display_name: "Bot 自我日程归档 #aa11",
      memory_count: 3,
    },
  ];

  assert.equal(aclView.hasExternalRealWindows(pureWebchatWindows), false);
  const part = aclView.partitionWindows(pureWebchatWindows, []);
  assert.equal(part.realWindows.length, 1);
  assert.equal(part.realPrivates.length, 1);
  assert.equal(part.realPrivates[0].display_name, "WebChat · 小白金");
  assert.equal(part.webchatWindows.length, 0);
  assert.equal(part.nonWebchatSystem.length, 1);

  // Even when a legacy payload lacks is_system/display_name, pure WebChat still promotes cleanly
  const legacyPure = [
    { scope: "private", id: "webchat!小白金!11223344", memory_count: 5 },
    { scope: "private", id: "webchat!empty!00000000", memory_count: 0 },
  ];
  const partLegacy = aclView.partitionWindows(legacyPure, []);
  assert.equal(partLegacy.realWindows.length, 1);
  assert.equal(partLegacy.realWindows[0].display_name, "WebChat · 小白金");
  assert.equal(partLegacy.webchatWindows.length, 1);

  aclView.uiState.mode = "window";
  aclView.uiState.selected = "";
  const html = aclView.render(baseAclData(pureWebchatWindows), makeAclHost());
  assert.ok(html.includes("WebChat · 小白金"));
  assert.ok(html.includes("私聊 (1)"));
  assert.equal(html.includes("没有匹配的聊天窗口"), false);
  assert.equal(html.includes("网页临时对话"), false);

  // Microscope microBucketSuggestions includes 小白金 for Pure WebChat user
  const micro = loadMicroscopeSuggestions([
    {
      scope: "private",
      target_id: "webchat!小白金!11223344",
      display_name: "WebChat · 小白金",
      window_category: "private",
      is_system: false,
      target_kind: "webchat",
      memory_count: 12,
    },
    { scope: "private", target_id: "bot_personal:aa11", display_name: "归档", memory_count: 3 },
  ]);
  assert.equal(micro.hasExternalRealMicroBucket([
    { scope: "private", target_id: "webchat!小白金!11223344", memory_count: 12 },
  ]), false);
  const sug = JSON.parse(JSON.stringify(micro.microBucketSuggestions("private")));
  assert.deepEqual(sug, [
    { id: "webchat!小白金!11223344", label: "WebChat · 小白金 (webchat!小白金!11223344)" },
  ]);
});

test("Scenario B (Existing QQ user + stray webchat!admin!test): ZERO clutter in ACL Topology & Microscope", () => {
  const qqWithStray = [
    { scope: "group", id: "123", display_name: "日常主群", window_category: "group", is_system: false, memory_count: 100 },
    { scope: "private", id: "456", display_name: "老朋友", window_category: "private", is_system: false, memory_count: 40 },
    {
      scope: "private",
      id: "webchat!admin!test",
      display_name: "网页对话 · admin (test)",
      window_category: "webchat_ephemeral",
      is_system: true,
      target_kind: "webchat",
      memory_count: 2,
    },
  ];

  assert.equal(aclView.hasExternalRealWindows(qqWithStray), true);
  const part = aclView.partitionWindows(qqWithStray, []);
  assert.equal(part.realWindows.length, 2);
  assert.equal(part.webchatWindows.length, 1);
  assert.equal(part.webchatWindows[0].id, "webchat!admin!test");

  aclView.uiState.mode = "window";
  aclView.uiState.selected = "group:123";
  const html = aclView.render(baseAclData(qqWithStray), makeAclHost());
  assert.ok(html.includes("网页临时对话（1 个"));
  assert.ok(html.includes("全部 (2)"));

  const micro = loadMicroscopeSuggestions([
    { scope: "group", target_id: "123", display_name: "日常主群", window_category: "group", is_system: false, memory_count: 100 },
    { scope: "private", target_id: "456", display_name: "老朋友", window_category: "private", is_system: false, memory_count: 40 },
    { scope: "private", target_id: "webchat!admin!test", display_name: "网页对话 · admin (test)", window_category: "webchat_ephemeral", is_system: true, target_kind: "webchat", memory_count: 2 },
  ]);
  const privSug = JSON.parse(JSON.stringify(micro.microBucketSuggestions("private")));
  assert.deepEqual(privSug, [{ id: "456", label: "老朋友 (456)" }]);
});

test("Scenario C (Multi-platform + bound webchat! + stray webchat!): ONLY bound webchat! is visible", () => {
  const multiWithBound = [
    { scope: "group", id: "123", display_name: "主群", window_category: "group", is_system: false, memory_count: 80 },
    {
      scope: "private",
      id: "webchat!小白金!bound-01",
      display_name: "WebChat · 小白金",
      window_category: "private",
      is_system: false,
      webchat_bound: true,
      target_kind: "webchat",
      memory_count: 15,
    },
    {
      scope: "private",
      id: "webchat!admin!stray-99",
      display_name: "网页对话 · admin (stray-)",
      window_category: "webchat_ephemeral",
      is_system: true,
      target_kind: "webchat",
      memory_count: 2,
    },
  ];

  assert.equal(aclView.hasExternalRealWindows(multiWithBound), true);
  const part = aclView.partitionWindows(multiWithBound, []);
  assert.equal(part.realWindows.length, 2);
  assert.deepEqual(part.realPrivates.map((w) => w.id), ["webchat!小白金!bound-01"]);
  assert.deepEqual(part.webchatWindows.map((w) => w.id), ["webchat!admin!stray-99"]);

  const micro = loadMicroscopeSuggestions([
    { scope: "group", target_id: "123", display_name: "主群", window_category: "group", is_system: false, memory_count: 80 },
    { scope: "private", target_id: "webchat!小白金!bound-01", display_name: "WebChat · 小白金", window_category: "private", is_system: false, webchat_bound: true, target_kind: "webchat", memory_count: 15 },
    { scope: "private", target_id: "webchat!admin!stray-99", display_name: "网页对话 · admin (stray-)", window_category: "webchat_ephemeral", is_system: true, target_kind: "webchat", memory_count: 2 },
  ]);
  const privSug = JSON.parse(JSON.stringify(micro.microBucketSuggestions("private")));
  assert.deepEqual(privSug, [
    { id: "webchat!小白金!bound-01", label: "WebChat · 小白金 (webchat!小白金!bound-01)" },
  ]);
});

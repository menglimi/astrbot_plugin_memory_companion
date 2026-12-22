"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const ACL_VIEW_PATH = path.join(PANEL_DIR, "acl-view.js");
const ACL_CSS_PATH = path.join(PANEL_DIR, "acl.css");
const LEGACY_HTML_PATH = path.join(PANEL_DIR, "legacy.html");

const aclView = require(ACL_VIEW_PATH);

function makeHost() {
  const esc = (v) =>
    String(v ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  return {
    $: () => null,
    $$: () => [],
    kpi: (label, value, foot, tone) =>
      `<article class="kpi" data-tone="${esc(tone || "")}"><span>${esc(label)}</span><b>${esc(value)}</b><small>${esc(foot || "")}</small></article>`,
    badge: (text, tone) => `<span class="badge" data-tone="${esc(tone || "")}">${esc(text)}</span>`,
    card: (title, sub, body, actions, cls) =>
      `<section class="card ${esc(cls || "")}"><h3>${esc(title)}</h3><div class="sub">${esc(sub || "")}</div>${body || ""}${actions || ""}</section>`,
    emptyState: (t, s) => `<div class="empty"><b>${esc(t)}</b><span>${esc(s)}</span></div>`,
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

function makeSyntheticFixture() {
  const realWindows = [
    { scope: "group", id: "200001", display_name: "测试主群", target_name: "测试主群", window_category: "group", is_system: false, memory_count: 380 },
    { scope: "group", id: "200002", display_name: "读书交流群", target_name: "读书交流群", window_category: "group", is_system: false, memory_count: 350 },
    { scope: "private", id: "100001", display_name: "测试用户甲", target_name: "测试用户甲", window_category: "private", is_system: false, memory_count: 165 },
    { scope: "group", id: "200003", display_name: "项目协作群", target_name: "项目协作群", window_category: "group", is_system: false, memory_count: 45 },
    { scope: "group", id: "200004", display_name: "兴趣闲聊群", target_name: "兴趣闲聊群", window_category: "group", is_system: false, memory_count: 13 },
  ];
  const systemWindows = [
    { scope: "private", id: "bot_personal:aa11bb22cc33dd44ee55", display_name: "Bot 自我日程归档 #aa11", window_category: "bot_personal_archive", is_system: true, memory_count: 169 },
    { scope: "private", id: "private_companion_v2:proactive:100001", display_name: "主动陪伴通道 · 测试用户甲", window_category: "companion_bridge", is_system: true, memory_count: 16 },
    { scope: "private", id: "bot_personal:bb22cc33dd44ee55ff66", display_name: "Bot 自我日程归档 #bb22", window_category: "bot_personal_archive", is_system: true, memory_count: 13 },
  ];
  for (let i = 1; i <= 11; i += 1) {
    systemWindows.push({
      scope: "private",
      id: `webchat!DemoUser!0000000${i}-aaaa-bbbb-cccc-00000000000${i}`,
      display_name: `网页对话 · DemoUser (00000${i})`,
      window_category: "webchat_ephemeral",
      is_system: true,
      memory_count: 1,
    });
  }
  const rules = [
    { id: "r1", owner_scope: "group", owner_id: "200001", reader_scope: "group", reader_id: "200002", effect: "allow", enabled: true },
    { id: "r2", owner_scope: "group", owner_id: "200002", reader_scope: "group", reader_id: "200001", effect: "allow", enabled: true },
    { id: "r3", owner_scope: "group", owner_id: "200001", reader_scope: "private", reader_id: "100001", effect: "allow", enabled: true },
    { id: "r4", owner_scope: "private", owner_id: "bot_personal:aa11bb22cc33dd44ee55", reader_scope: "private", reader_id: "100001", effect: "allow", enabled: true },
    { id: "r5", owner_scope: "private", owner_id: "bot_personal:bb22cc33dd44ee55ff66", reader_scope: "private", reader_id: "100001", effect: "allow", enabled: true },
  ];
  const effective_pairs = [
    { owner_scope: "group", owner_id: "200001", reader_scope: "group", reader_id: "200002", effective_allowed: true, effective_state: "explicit_allow_redundant", explicit_effect: "allow", explicit_rule_id: "r1", redundant_rule: true, reason_code: "acl_allowed", reason_zh: "显式允许（但双方默认黑名单已互通，此规则冗余）" },
    { owner_scope: "group", owner_id: "200002", reader_scope: "group", reader_id: "200001", effective_allowed: true, effective_state: "explicit_allow_redundant", explicit_effect: "allow", explicit_rule_id: "r2", redundant_rule: true, reason_code: "acl_allowed", reason_zh: "显式允许（但双方默认黑名单已互通，此规则冗余）" },
    { owner_scope: "group", owner_id: "200003", reader_scope: "group", reader_id: "200001", effective_allowed: true, effective_state: "implicit_allow", explicit_effect: "", explicit_rule_id: "", redundant_rule: false, reason_code: "acl_blacklist_default", reason_zh: "群间默认互通（双方均为默认开放/黑名单模式）" },
    { owner_scope: "group", owner_id: "200001", reader_scope: "group", reader_id: "200003", effective_allowed: true, effective_state: "implicit_allow", explicit_effect: "", explicit_rule_id: "", redundant_rule: false, reason_code: "acl_blacklist_default", reason_zh: "群间默认互通（双方均为默认开放/黑名单模式）" },
    { owner_scope: "group", owner_id: "200001", reader_scope: "private", reader_id: "100001", effective_allowed: true, effective_state: "explicit_allow_redundant", explicit_effect: "allow", explicit_rule_id: "r3", redundant_rule: true, reason_code: "group_public_allowed_in_private", reason_zh: "全局「私聊可见群公共记忆」已放行（当前允许规则冗余）" },
    { owner_scope: "private", owner_id: "100001", reader_scope: "group", reader_id: "200001", effective_allowed: false, effective_state: "implicit_deny", explicit_effect: "", explicit_rule_id: "", redundant_rule: false, reason_code: "private_pair_not_current_private", reason_zh: "私聊默认隔离，不会进入群聊" },
  ];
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
      protected_by_config_file: true,
    },
    windows: realWindows.concat(systemWindows),
    rules,
    policies: [],
    effective_pairs,
    diagnostics: {
      redundant_rule_ids: ["r1", "r2", "r3", "r4", "r5"],
      open_group_warnings: [
        {
          scope: "group",
          id: "200003",
          display_name: "项目协作群",
          implicit_peer_count: 3,
          priority: "high",
          message_zh: "「项目协作群」虽未设置显式规则，但因群聊默认黑名单模式，当前正与其余 3 个群默认互通。",
        },
      ],
      real_pair_stats: {
        total_directed_pairs: 20,
        effective_allowed_pairs: 16,
        explicit_allow_pairs: 3,
        implicit_allow_pairs: 13,
        explicit_deny_pairs: 0,
        implicit_deny_pairs: 4,
      },
    },
  };
}

test("legacy.html loads versioned acl.css and acl-view.js in exact dependency order", () => {
  const html = fs.readFileSync(LEGACY_HTML_PATH, "utf8");
  const appCss = /href="\.\/app\.css\?v=([^"]+)"/.exec(html);
  const aclCss = /href="\.\/acl\.css\?v=([^"]+)"/.exec(html);
  const searchJs = /src="\.\/search-engine\.js\?v=([^"]+)"/.exec(html);
  const aclJs = /src="\.\/acl-view\.js\?v=([^"]+)"/.exec(html);
  const appJs = /src="\.\/app\.js\?v=([^"]+)"/.exec(html);
  assert.ok(appCss && aclCss && searchJs && aclJs && appJs, "ACL 资源和主脚本都必须带缓存版本");
  assert.equal(aclCss[1], appCss[1]);
  assert.equal(aclJs[1], appJs[1]);
  assert.ok(appCss.index < aclCss.index, "acl.css 必须在 app.css 之后加载");
  assert.ok(searchJs.index < aclJs.index && aclJs.index < appJs.index, "acl-view.js 必须在 search-engine.js 之后、app.js 之前加载");
});

test("acl.css uses zero hardcoded hex colors, opaque sticky matrix headers, and covers all 10 light-accent dark palettes + cinema + mobile", () => {
  const css = fs.readFileSync(ACL_CSS_PATH, "utf8");
  assert.equal(css.match(/#[0-9a-fA-F]{3,8}\b/g), null, "acl.css 不得硬编码十六进制颜色");
  for (const palette of [
    "huangbaiyou", "tianpiao", "haitianxia", "yingying", "oubi",
    "shanlan", "qielan", "tuihong", "yuebai", "gupiao",
  ]) {
    assert.ok(css.includes(`[data-palette="${palette}"]:not([data-theme="light"])`), `缺少浅强调色主题 ${palette} 的 --acl-accent-ink 适配`);
  }
  assert.ok(css.includes('html[data-ui-mode="cinema"]'), "缺少放映馆模式 cinema 适配");
  assert.ok(css.includes('html[data-ui-mode="cinema"] .acl-strategy-deck'), "缺少策略总控台 cinema 适配");
  assert.ok(css.includes("@media (max-width: 640px)"), "缺少 <=640px 移动端适配");

  // Sticky 1st column must stay 100% opaque (never translucent --accent-soft) and strictly above cells
  const selRowRule = /\.acl-mx-rh\.is-sel\s*\{([^}]*)\}/.exec(css);
  assert.ok(selRowRule, "缺少 .acl-mx-rh.is-sel 样式规则");
  assert.equal(selRowRule[1].includes("var(--accent-soft)"), false, "选中行首不得使用半透明 --accent-soft 导致横向滚动穿透");
  assert.ok(selRowRule[1].includes("color-mix(in srgb, var(--accent) 14%, var(--surface))"), "选中行首应使用不透明 color-mix 混色背景");
  const rhRule = /\.acl-mx-rh\s*\{([^}]*)\}/.exec(css);
  assert.ok(rhRule && rhRule[1].includes("z-index: 4") && rhRule[1].includes("-10px 0 0 var(--surface)"), "固定首列需 z-index:4 与不透明左边界遮罩");
  const cornerRule = /\.acl-mx-corner\s*\{([^}]*)\}/.exec(css);
  assert.ok(cornerRule && cornerRule[1].includes("z-index: 6") && cornerRule[1].includes("background: var(--surface)"), "矩阵左上角固定格需 z-index:6 与不透明背景");

  // Left picker search input must never stretch vertically in flex-column .acl-picker-card
  const pickerSearchRule = /\.acl-picker-search,\s*\.acl-picker-card\s+\.acl-search-input\s*\{([^}]*)\}/.exec(css);
  assert.ok(
    pickerSearchRule &&
      pickerSearchRule[1].includes("flex: 0 0 auto") &&
      pickerSearchRule[1].includes("height: 34px"),
    "左侧窗口搜索框必须设置 flex: 0 0 auto 与固定 34px 高度，防止受横向工具栏规则纵向拉伸"
  );
  assert.ok(css.includes('html[data-ui-mode="cinema"] .acl-picker-search'), "缺少左侧窗口搜索框 cinema 适配");

  // Mobile 360px-430px overflow prevention & touch ergonomics
  assert.match(css, /\.acl-root\s*\{[\s\S]*grid-template-columns:\s*minmax\(0,\s*1fr\)/, ".acl-root 必须使用 minmax(0, 1fr) 防止移动端横向撑出");
  assert.match(css, /\.acl-mx-scroll\s*\{[\s\S]*max-width:\s*100%[\s\S]*overscroll-behavior-x:\s*contain/, "矩阵容器必须限制 max-width:100% 并开启内部横向滚动");
  assert.match(css, /\.acl-copy-id\s*\{[\s\S]*max-width:\s*100%[\s\S]*text-overflow:\s*ellipsis/, "长会话 ID 按钮需防移动端溢出");
  assert.ok(css.includes(".acl-checker-row {\n    flex-direction: column;") || css.includes(".acl-checker-row {\r\n    flex-direction: column;"), "移动端自检器下拉应纵向堆叠防溢出");
  assert.ok(css.includes(".acl-toolbar .acl-search-input"), "矩阵工具栏搜索框需在移动端独占全宽");
});

test("acl-view.js avoids native dialogs and regex-based ID platform guessing", () => {
  const js = fs.readFileSync(ACL_VIEW_PATH, "utf8");
  assert.equal(/\b(?:confirm|alert|prompt)\s*\(/.test(js), false, "禁止调用原生对话框");
  assert.equal(js.includes("/^\\d+$/.test("), false, "禁止用纯数字正则猜平台");
});

test("tri-state conversion and dirty group name fallback cleaning work accurately", () => {
  assert.equal(aclView.valueToTriState(null), "inherit");
  assert.equal(aclView.valueToTriState(undefined), "inherit");
  assert.equal(aclView.valueToTriState(true), "on");
  assert.equal(aclView.valueToTriState(false), "off");
  assert.equal(aclView.triStateToValue("inherit"), null);
  assert.equal(aclView.triStateToValue("on"), true);
  assert.equal(aclView.triStateToValue("off"), false);

  assert.equal(
    aclView.windowDisplayName({ scope: "group", id: "200001", target_name: "200001 Name: 测试主群" }),
    "测试主群"
  );
});

test("window mode (default) surfaces 5 real chats, folds 14 system windows, shows baseline & diagnostics, and tri-state policy", () => {
  const data = makeSyntheticFixture();
  aclView.uiState.mode = "window";
  aclView.uiState.selected = "group:200001";
  aclView.uiState.diagDismissed = false;
  const html = aclView.render(data, makeHost());

  assert.ok(html.includes("按窗口配置"));
  assert.ok(html.includes('id="aclPickerSearch" class="acl-picker-search"'), "左侧窗口搜索框应使用专用 .acl-picker-search 类避免与旧横向工具栏类冲突");
  assert.ok(html.includes("私聊可读全部群公共记忆：已开启"));
  assert.ok(html.includes("系统与临时会话（14）"));
  assert.ok(html.includes("含 2 条旧规则"));
  assert.ok(html.includes("网页临时对话（11 个"));
  assert.ok(html.includes("检测到 <b>5 条显式允许规则</b>"));
  assert.ok(html.includes("项目协作群"));
  assert.ok(html.includes("在这里聊天时，她能想起哪些地方的事？"));
  assert.ok(html.includes("在别的地方聊天时，哪些窗口能想起这里的事？"));
  assert.ok(html.includes("仅随人可读 · 完整共享需允许"));
  assert.ok(html.includes("允许跨群共享"));
  assert.ok(html.includes("实际可读 · 显式允许（冗余）"));
  assert.ok(html.includes("实际不可读 · 默认隔离"));
  assert.ok(html.includes("沿用全局（开）"));
  assert.ok(html.includes("强制开启"));
  assert.ok(html.includes("强制关闭"));
  assert.equal(html.includes("200001 Name:"), false);
});

test("matrix mode renders connectivity checker, 6-state effective cells, and paginates >12 real windows without 16-window cutoff", () => {
  const data = makeSyntheticFixture();
  // Add 15 more real groups so total real windows = 20 (> 16!)
  for (let i = 1; i <= 15; i += 1) {
    data.windows.push({
      scope: "group",
      id: String(800000 + i),
      display_name: `测试群聊${i}`,
      window_category: "group",
      is_system: false,
      memory_count: 5,
    });
  }
  aclView.uiState.mode = "matrix";
  aclView.uiState.matrixIncludeSystem = false;
  aclView.uiState.matrixPage = 0;
  aclView.uiState.checkerReader = "group:200001";
  aclView.uiState.checkerOwner = "group:200003";
  aclView.uiState.checkerResult = {
    owner_scope: "group",
    owner_id: "200003",
    reader_scope: "group",
    reader_id: "200001",
    effective_allowed: true,
    effective_state: "implicit_allow",
    reason_code: "acl_blacklist_default",
    reason_zh: "群间默认互通（双方均为默认开放/黑名单模式）",
    steps: [
      { layer: 1, title_zh: "第 1 层 · 全局与单窗总开关", passed: true, matched: false, code: "switches_enabled", detail_zh: "通过" },
      { layer: 4, title_zh: "第 4 层 · 跨窗显式规则与窗口默认模式", passed: true, matched: true, code: "acl_blacklist_default", detail_zh: "双方黑名单互通" },
    ],
    suggested_actions: [{ action: "deny", label: "设为显式拒绝" }],
  };

  const page1 = aclView.render(data, makeHost());
  assert.ok(page1.includes("连通性自检器"));
  assert.ok(page1.includes("acl_blacklist_default"));
  assert.ok(page1.includes('data-eff="implicit_allow"'));
  assert.ok(page1.includes('data-eff="explicit_allow_redundant"'));
  assert.ok(page1.includes('data-eff="implicit_deny"'));
  assert.ok(page1.includes("第 1 / 2 页（共 20 个窗口）"));

  // Page 2 reaches windows 13..20 (including 17..20 which used to be unreachable!)
  aclView.uiState.matrixPage = 1;
  const page2 = aclView.render(data, makeHost());
  assert.ok(page2.includes("第 2 / 2 页（共 20 个窗口）"));
  assert.ok(page2.includes("测试群聊15"));
});

test("all 5 scenario presets build accurate batch plans while preserving tri-state null overrides", () => {
  const data = makeSyntheticFixture();

  // 1. cleanup_redundant
  const cleanPlan = aclView.buildPresetPlan("cleanup_redundant", { data });
  assert.deepEqual(cleanPlan.delete_rule_ids, ["r1", "r2", "r3", "r4", "r5"]);
  assert.equal(cleanPlan.upsert_rules.length, 0);

  // 2. isolate_window (group 200003 with blockPrivate=true when allow_group_public_in_private=true)
  const isoPlan = aclView.buildPresetPlan("isolate_window", {
    data,
    target: data.windows[3],
    blockPrivate: true,
  });
  assert.equal(isoPlan.upsert_policies.length, 1);
  assert.equal(isoPlan.upsert_policies[0].read_mode, "whitelist");
  assert.equal(isoPlan.upsert_policies[0].share_mode, "whitelist");
  assert.equal(isoPlan.upsert_policies[0].capture_enabled, null, "必须保留三态 null 而非写死 true");
  assert.equal(isoPlan.upsert_policies[0].recall_enabled, null, "必须保留三态 null 而非写死 true");
  assert.equal(isoPlan.upsert_rules.length, 1);
  assert.equal(isoPlan.upsert_rules[0].effect, "deny");
  assert.equal(isoPlan.upsert_rules[0].reader_id, "100001");

  // 3. group_circle (200001 + 200002)
  const circlePlan = aclView.buildPresetPlan("group_circle", {
    data,
    memberKeys: ["group:200001", "group:200002"],
  });
  assert.equal(circlePlan.upsert_policies.length, 2);
  assert.equal(circlePlan.upsert_rules.length, 2);
  circlePlan.upsert_policies.forEach((p) => {
    assert.equal(p.capture_enabled, null);
    assert.equal(p.recall_enabled, null);
  });

  // 4. private_read_groups (only allow 200001; with allow_group_public_in_private=true -> deny other 3 groups & drop redundant r3)
  const pReadPlan = aclView.buildPresetPlan("private_read_groups", {
    data,
    target: data.windows[2],
    groupKeys: ["group:200001"],
  });
  assert.ok(pReadPlan.delete_rule_ids.includes("r3"));
  assert.equal(pReadPlan.upsert_rules.length, 3);
  assert.ok(pReadPlan.upsert_rules.every((r) => r.effect === "deny"));

  // 5. private_to_groups (allow private 100001 -> group 200002)
  const pSharePlan = aclView.buildPresetPlan("private_to_groups", {
    data,
    target: data.windows[2],
    groupKeys: ["group:200002"],
  });
  assert.equal(pSharePlan.upsert_rules.length, 1);
  assert.equal(pSharePlan.upsert_rules[0].owner_scope, "private");
  assert.equal(pSharePlan.upsert_rules[0].reader_id, "200002");
  assert.equal(pSharePlan.upsert_rules[0].effect, "allow");
});

test("isSystemWindow falls back to prefix classification when backend omits is_system and window_category", () => {
  const legacyPayloadWindows = [
    { scope: "group", id: "200001", memory_count: 50 },
    { scope: "private", id: "100001", memory_count: 20 },
    { scope: "private", id: "bot_personal:aa11bb22cc33dd44ee55", memory_count: 100 },
    { scope: "private", id: "private_companion_v2:proactive:100001", memory_count: 10 },
    { scope: "private", id: "webchat!DemoUser!11111111-2222-3333-4444-555555555555", memory_count: 2 },
    { scope: "private", id: "ephemeral_session_id", sample_session_id: "webchat:FriendMessage:webchat!DemoUser!666", memory_count: 1 },
  ];
  assert.equal(aclView.isSystemWindow(legacyPayloadWindows[0]), false);
  assert.equal(aclView.isSystemWindow(legacyPayloadWindows[1]), false);
  assert.equal(aclView.isSystemWindow(legacyPayloadWindows[2]), true);
  assert.equal(aclView.isSystemWindow(legacyPayloadWindows[3]), true);
  assert.equal(aclView.isSystemWindow(legacyPayloadWindows[4]), true);
  assert.equal(aclView.isSystemWindow(legacyPayloadWindows[5]), true);

  const part = aclView.partitionWindows(legacyPayloadWindows, []);
  assert.equal(part.realWindows.length, 2, "旧后端缺少 is_system 时仍应只保留 2 个真实聊天窗口");
  assert.equal(part.systemWindows.length, 4);
  assert.equal(part.webchatWindows.length, 2);
});

test("top quick strategy deck, hero group isolation pill, bulk bar, and ghost webchat cleanup hint render accurately", () => {
  const data = makeSyntheticFixture();
  aclView.uiState.mode = "window";
  aclView.uiState.selected = "group:200001";
  const html1 = aclView.render(data, makeHost());

  // 3 core strategy cards rendered; 4th cross-private card hidden when only 1 real private chat exists
  assert.ok(html1.includes("快捷策略总控台"));
  assert.ok(html1.includes('data-strategy-card="g2g"'));
  assert.ok(html1.includes('data-strategy-card="g2p"'));
  assert.ok(html1.includes('data-strategy-card="p2g"'));
  assert.equal(html1.includes('data-strategy-card="p2p"'), false);
  assert.ok(html1.includes("群聊记忆全部互通"));
  assert.ok(html1.includes("私聊可读取全部群聊记忆"));
  assert.ok(html1.includes("群聊不可见私聊记忆"));

  // Hero isolation toggle + bulk bar + ghost webchat hint
  assert.ok(html1.includes("🔒 完全隔离本群"));
  assert.ok(html1.includes('data-acl-bulk-dir="in" data-acl-bulk-act="allow"'));
  assert.ok(html1.includes('data-acl-bulk-dir="out" data-acl-bulk-act="default"'));
  assert.ok(html1.includes("删除 AstrBot 聊天列表不会自动删除记忆库"));
  assert.ok(html1.includes('data-acl-open-inspect="webchat!"'));

  // Adding a 2nd real private chat reveals the 4th cross-private sharing card
  data.windows.push({
    scope: "private",
    id: "100002",
    display_name: "测试用户乙",
    target_name: "测试用户乙",
    window_category: "private",
    is_system: false,
    memory_count: 42,
  });
  const html2 = aclView.render(data, makeHost());
  assert.ok(html2.includes('data-strategy-card="p2p"'));
  assert.ok(html2.includes("跨私聊记忆共享"));
  assert.ok(html2.includes("全部私聊互相隔离"));
});

test("global quick-strategy plans and bulk window actions produce accurate dry-run batch payloads", () => {
  const data = makeSyntheticFixture();
  // Mark group 200003 as explicitly isolated (whitelist/whitelist) + denied to private 100001
  data.policies.push({
    window_scope: "group",
    window_id: "200003",
    read_mode: "whitelist",
    share_mode: "whitelist",
    capture_enabled: null,
    recall_enabled: null,
  });
  data.rules.push(
    { id: "r-deny-g3-p", owner_scope: "group", owner_id: "200003", reader_scope: "private", reader_id: "100001", effect: "deny", enabled: true },
    { id: "r-allow-p-g2", owner_scope: "private", owner_id: "100001", reader_scope: "group", reader_id: "200002", effect: "allow", enabled: true }
  );

  // 1. global_groups_all_open (keepIsolated=true preserves 200003 policy and keeps/upserts explicit g2g allow rules)
  const keepPlan = aclView.buildPresetPlan("global_groups_all_open", { data, keepIsolated: true });
  assert.equal(keepPlan.delete_policies.length, 0);
  assert.equal(keepPlan.delete_rule_ids.includes("r1"), false);
  assert.equal(keepPlan.delete_rule_ids.includes("r2"), false);
  assert.ok(keepPlan.upsert_rules.length >= 4);
  assert.ok(keepPlan.upsert_rules.every((r) => r.owner_scope === "group" && r.reader_scope === "group" && r.effect === "allow"));
  assert.equal(keepPlan.upsert_rules.some((r) => r.owner_id === "200003" || r.reader_id === "200003"), false);

  // 2. global_groups_all_open (keepIsolated=false deletes 200003 whitelist policy cleanly because tri-states are null)
  const openAllPlan = aclView.buildPresetPlan("global_groups_all_open", { data, keepIsolated: false });
  assert.deepEqual(openAllPlan.delete_policies, [{ window_scope: "group", window_id: "200003" }]);
  assert.ok(openAllPlan.upsert_rules.some((r) => r.owner_id === "200003" && r.effect === "allow"));

  // 3. global_groups_all_isolated sets remaining 3 open groups to whitelist/whitelist while keeping null tri-state
  const isoAllPlan = aclView.buildPresetPlan("global_groups_all_isolated", { data });
  assert.equal(isoAllPlan.upsert_policies.length, 3);
  isoAllPlan.upsert_policies.forEach((p) => {
    assert.equal(p.read_mode, "whitelist");
    assert.equal(p.share_mode, "whitelist");
    assert.equal(p.capture_enabled, null);
    assert.equal(p.recall_enabled, null);
  });

  // 4. global_private_read_all_groups clears r-deny-g3-p when allow_group_public_in_private=true
  const pReadAll = aclView.buildPresetPlan("global_private_read_all_groups", { data });
  assert.deepEqual(pReadAll.delete_rule_ids, ["r-deny-g3-p"]);
  assert.equal(pReadAll.upsert_rules.length, 0);

  // 5. global_private_read_no_groups denies remaining 3 groups to private 100001
  const pReadNone = aclView.buildPresetPlan("global_private_read_no_groups", { data });
  assert.equal(pReadNone.upsert_rules.length, 3);
  assert.ok(pReadNone.upsert_rules.every((r) => r.effect === "deny" && r.reader_id === "100001"));

  // 6. global_block_private_to_groups removes r-allow-p-g2
  const blockP2G = aclView.buildPresetPlan("global_block_private_to_groups", { data });
  assert.deepEqual(blockP2G.delete_rule_ids, ["r-allow-p-g2"]);

  // 7. unisolate_window restores 200003 default policy and removes its deny rule
  const uniso = aclView.buildPresetPlan("unisolate_window", { data, target: data.windows[3] });
  assert.deepEqual(uniso.delete_policies, [{ window_scope: "group", window_id: "200003" }]);
  assert.deepEqual(uniso.delete_rule_ids, ["r-deny-g3-p"]);

  // 8. window_bulk_direction (in + deny on group 200001 across 3 other real windows)
  const bulkDeny = aclView.buildPresetPlan("window_bulk_direction", {
    data,
    target: data.windows[0],
    direction: "in",
    action: "deny",
    peers: [data.windows[1], data.windows[2], data.windows[3]],
  });
  assert.equal(bulkDeny.upsert_rules.length, 3);
  assert.ok(bulkDeny.upsert_rules.every((r) => r.reader_id === "200001" && r.effect === "deny"));

  // 9. window_bulk_direction (out + default on group 200001 removes r1 and r3)
  const bulkReset = aclView.buildPresetPlan("window_bulk_direction", {
    data,
    target: data.windows[0],
    direction: "out",
    action: "default",
    peers: [data.windows[1], data.windows[2]],
  });
  assert.deepEqual(bulkReset.delete_rule_ids.sort(), ["r1", "r3"]);
});

test("acl-view.js UMD passes root into factory so mount() uses window.MemorySearchEngine IME guards with zero ReferenceError in strict mode", () => {
  const vm = require("node:vm");
  const searchEngine = require(path.join(PANEL_DIR, "search-engine.js"));
  const aclSrc = fs.readFileSync(ACL_VIEW_PATH, "utf8");

  const imeCalls = { create: 0, start: 0, end: 0, check: 0 };
  const spyEngine = Object.assign({}, searchEngine, {
    createImeState() {
      imeCalls.create += 1;
      return searchEngine.createImeState();
    },
    markImeCompositionStart(st) {
      imeCalls.start += 1;
      return searchEngine.markImeCompositionStart(st);
    },
    markImeCompositionEnd(st) {
      imeCalls.end += 1;
      return searchEngine.markImeCompositionEnd(st);
    },
    isImeComposing(ev, st) {
      imeCalls.check += 1;
      return searchEngine.isImeComposing(ev, st);
    },
  });

  const makeMockInput = (id) => {
    const listeners = new Map();
    return {
      id,
      value: "",
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
      dispatch(type, ev) {
        for (const fn of listeners.get(type) || []) fn(ev || {});
      },
    };
  };

  const sandbox = {
    window: { MemorySearchEngine: spyEngine, setTimeout, clearTimeout },
    document: { addEventListener() {}, removeEventListener() {} },
    console,
    performance,
    Date,
    Map,
    WeakMap,
    Set,
    Array,
    Object,
  };
  vm.runInNewContext('"use strict";\n' + aclSrc, sandbox);
  const mod = sandbox.window.MemoryAclView;
  assert.ok(mod && typeof mod.mount === "function", "MemoryAclView must attach onto root/window");

  const data = makeSyntheticFixture();
  for (const mode of ["window", "matrix"]) {
    mod.setMode(mode);
    const pickerInput = mode === "window" ? makeMockInput("aclPickerSearch") : null;
    const mxInput = mode === "matrix" ? makeMockInput("aclMxSearch") : null;
    const host = Object.assign(makeHost(), {
      $: (sel) => {
        if (sel === "#aclPickerSearch") return pickerInput;
        if (sel === "#aclMxSearch") return mxInput;
        return null;
      },
      $$: () => [],
    });
    const fakeNode = { addEventListener() {}, removeEventListener() {}, querySelector: () => null, querySelectorAll: () => [] };
    assert.doesNotThrow(() => mod.mount(fakeNode, data, host), `${mode} mode mount() must not throw ReferenceError: root is not defined`);
    const activeInput = mode === "window" ? pickerInput : mxInput;
    assert.ok(activeInput, `${mode} mode must have search input`);
    activeInput.dispatch("compositionstart", {});
    activeInput.dispatch("input", { target: activeInput });
    activeInput.dispatch("compositionend", { target: activeInput });
    activeInput.dispatch("keydown", { key: "Enter" });
  }

  assert.ok(imeCalls.create >= 2, `createImeState must run for both window and matrix search inputs, got ${imeCalls.create}`);
  assert.ok(imeCalls.start >= 2, `markImeCompositionStart must run via root.MemorySearchEngine, got ${imeCalls.start}`);
  assert.ok(imeCalls.end >= 2, `markImeCompositionEnd must run via root.MemorySearchEngine, got ${imeCalls.end}`);
  assert.ok(imeCalls.check >= 2, `isImeComposing must run via root.MemorySearchEngine, got ${imeCalls.check}`);
});

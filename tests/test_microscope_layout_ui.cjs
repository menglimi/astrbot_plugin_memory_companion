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

function escHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function loadMicroscopeRuntime(buckets = [], selectors = null, extras = null) {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const startMarker = "/* ============================================================\r\n   视图：记忆显微镜";
  const startAlt = "/* ============================================================\n   视图：记忆显微镜";
  const startIdx = appSource.indexOf(startMarker) >= 0 ? appSource.indexOf(startMarker) : appSource.indexOf(startAlt);
  const endMarker = "/* ============================================================\r\n   视图：互动协同";
  const endAlt = "/* ============================================================\n   视图：互动协同";
  const endIdx = appSource.indexOf(endMarker) >= 0 ? appSource.indexOf(endMarker) : appSource.indexOf(endAlt);
  assert.ok(startIdx > 0 && endIdx > startIdx, "应能在 app.js 中定位记忆显微镜视图区块");

  const slice = appSource.slice(startIdx, endIdx);
  const views = {};
  const state = Object.assign({ buckets }, (extras && extras.state) || {});
  const postCalls = [];
  const getCalls = [];
  const toastCalls = [];
  const goCalls = [];
  const openMemoryCalls = [];

  const sandbox = {
    state,
    VISIBILITY_LABEL: {
      private_pair: "私聊专属",
      group_public: "群内公开",
      global_shared: "全局共享",
    },
    defineView: (id, cfg) => {
      views[id] = Object.assign({ id }, cfg);
    },
    esc: escHtml,
    compact: (v, fallback) => {
      const t = String(v ?? "").trim();
      return t || (fallback === undefined ? "" : fallback);
    },
    clip: (v, max) => {
      const t = String(v ?? "").trim();
      return t.length > max ? t.slice(0, max).trimEnd() + "…" : t;
    },
    int: (v) => {
      const n = parseInt(v, 10);
      return Number.isFinite(n) ? n : 0;
    },
    num: (v) => {
      const n = Number(v);
      return Number.isFinite(n) ? n.toFixed(2) : "0.00";
    },
    fmtTime: (v) => String(v || "-"),
    badge: (text, tone) =>
      '<span class="badge' + (tone ? '" data-tone="' + escHtml(tone) : "") + '">' + escHtml(text) + "</span>",
    card: (title, sub, body, actions, extra) =>
      `<section class="card ${extra || ""}"><div class="card-head"><div><h3>${escHtml(title)}</h3>` +
      (sub ? `<div class="card-sub">${escHtml(sub)}</div>` : "") +
      `</div><div class="card-head-actions">${actions || ""}</div></div>${body || ""}</section>`,
    memoryTone: (m) => (m && m.memory_type) || "fact",
    typeLabel: (m) => (m && m.memory_type) || "事实",
    memoryTitle: (m) => (m && (m.content || m.title)) || "",
    apiGet: async (route) => {
      getCalls.push(route);
      if (extras && typeof extras.apiGet === "function") return extras.apiGet(route);
      return { bots: [], persona: "" };
    },
    apiTry: async (fn, fallback) => {
      try {
        return await fn();
      } catch (_) {
        return fallback;
      }
    },
    apiPost: async (route, payload) => {
      postCalls.push({ route, payload });
      return { results: [], blocked: [], retrieval: { top_k: payload.top_k } };
    },
    withBusy: async (_label, fn) => fn(),
    toast: (msg, tone) => toastCalls.push({ msg, tone }),
    go: (view, opts) => goCalls.push({ view, opts }),
    openMemory: (id) => openMemoryCalls.push(id),
    $: selectors ? selectors.$ : () => null,
    $$: selectors ? selectors.$$ : () => [],
  };

  vm.createContext(sandbox);
  vm.runInContext(
    slice +
      "\n;globalThis.__microExports = { explainMicroBlockedRule, classifyMicroBlockedReason, parseMicroPrefilterBreakdown, highlightMicroExcerpt, microBucketSuggestions, microBotSuggestions, renderMicroBlockedCard, MICRO_EXAMPLE_QUERIES, MICRO_TOPK_PRESETS, microState };",
    sandbox
  );

  return {
    slice,
    state,
    view: views.microscope,
    exports: sandbox.__microExports,
    postCalls,
    getCalls,
    toastCalls,
    goCalls,
    openMemoryCalls,
  };
}

test("记忆显微镜 CSS 遵循编辑室两栏布局且零硬编码色值与零 rgba 字面量", () => {
  const css = fs.readFileSync(APP_CSS_PATH, "utf8");
  const startMarker = "/* ============================================================\r\n   视图：记忆显微镜";
  const startAlt = "/* ============================================================\n   视图：记忆显微镜";
  const startIdx = css.indexOf(startMarker) >= 0 ? css.indexOf(startMarker) : css.indexOf(startAlt);
  const endMarker = "/* ============================================================\r\n   视图：Bot 日程与相册";
  const endAlt = "/* ============================================================\n   视图：Bot 日程与相册";
  const endIdx = css.indexOf(endMarker) >= 0 ? css.indexOf(endMarker) : css.indexOf(endAlt);
  assert.ok(startIdx > 0 && endIdx > startIdx, "应能在 app.css 中定位记忆显微镜样式区块");

  const microCss = css.slice(startIdx, endIdx);
  const hexMatches = microCss.match(/#[0-9a-fA-F]{3,8}\b/g) || [];
  assert.deepEqual(hexMatches, [], "记忆显微镜样式区块不应包含任何硬编码十六进制色值");
  const rgbaMatches = microCss.match(/\brgba?\s*\(/gi) || [];
  assert.deepEqual(rgbaMatches, [], "记忆显微镜样式区块不应包含硬编码 rgb/rgba 字面量");

  assert.match(microCss, /\.micro-grid\s*\{[\s\S]*grid-template-columns:\s*minmax\(0,\s*1\.55fr\)\s+minmax\(300px,\s*1fr\)/);
  assert.match(microCss, /align-items:\s*stretch/);
  assert.match(microCss, /@media\s*\(max-width:\s*1024px\)\s*\{\s*\.micro-grid\s*\{\s*grid-template-columns:\s*minmax\(0,\s*1fr\);/);
  assert.match(microCss, /html\[data-ui-mode="cinema"\]\s+\.micro-console-card/);
  assert.match(microCss, /html\[data-ui-mode="cinema"\]\s+\.micro-bot-field\s+select/);
  assert.match(microCss, /html\[data-ui-mode="cinema"\]\s+\.block-open-btn/);
  assert.match(microCss, /@media\s*\(max-width:\s*640px\)/);
  assert.match(microCss, /\.micro-lab\s*\{[\s\S]*max-width:\s*100%/);
  assert.match(microCss, /\.micro-example-chip\s*\{[\s\S]*min-height:\s*34px/);
  assert.match(microCss, /\.micro-topk-row\s*\{[\s\S]*flex-wrap:\s*wrap/);
  assert.match(microCss, /\.block-open-btn\s*\{[\s\S]*min-height:\s*36px/);
  assert.match(css, /prefers-reduced-motion[\s\S]*\.micro-scope-pill[\s\S]*\.block-open-btn/);
});

test("拦截原因分类器与中文规则翻译器全面覆盖各类规则码", () => {
  const { exports: ex } = loadMicroscopeRuntime();
  for (const reason of [
    "acl_denied:group:g_demo_1->private:u_demo_1",
    "other_private_pair",
    "private_pair_not_current_private",
    "topology_disabled",
    "other_group_public",
    "other_person",
  ]) {
    const res = ex.classifyMicroBlockedReason(reason);
    assert.equal(res.cat, "acl", reason);
    assert.equal(res.tone, "danger", reason);
    assert.equal(res.showAclLink, true, reason);
  }
  for (const reason of [
    "other_platform",
    "other_bot_owner",
    "owner_bot_context_missing",
    "persona_context_missing",
    "strict_session_mismatch",
    "time_window_filtered:12;range=2026-08-01..2026-08-02",
    "scope_mismatch",
  ]) {
    const res = ex.classifyMicroBlockedReason(reason);
    assert.equal(res.cat, "scope", reason);
    assert.equal(res.tone, "accent", reason);
    assert.equal(res.showAclLink, false, reason);
  }
  for (const reason of [
    "slot_capped",
    "pending_review",
    "low_score",
    "keyword_hit_too_weak hits=0/1",
    "validity=expired",
    "validity=open_loop_expired",
    "profile_state_missing",
    "deduped",
    "archived",
  ]) {
    const res = ex.classifyMicroBlockedReason(reason);
    assert.equal(res.cat, "policy", reason);
    assert.equal(res.tone, "warn", reason);
    assert.equal(res.showAclLink, false, reason);
  }

  const weak = ex.explainMicroBlockedRule("keyword_hit_too_weak hits=0/1");
  assert.match(weak.title, /词面与语义均未达阈值/);
  assert.match(weak.title, /0\/1/);
  assert.equal(weak.stageLabel, "评分与重排");

  const botMiss = ex.explainMicroBlockedRule("owner_bot_context_missing");
  assert.equal(botMiss.title, "缺少机器人上下文");
  assert.ok(botMiss.hint.includes("机器人"));

  const expired = ex.explainMicroBlockedRule("validity=expired");
  assert.equal(expired.title, "记忆已过有效期");
  assert.equal(expired.stageLabel, "生命周期校验");
});

test("前置筛选汇总解析同时支持 mc-22 结构化 breakdown 与旧版字符串回退", () => {
  const { exports: ex } = loadMicroscopeRuntime();

  // 1) 兼容旧版 main 字符串格式
  const legacyParsed = JSON.parse(
    JSON.stringify(
      ex.parseMicroPrefilterBreakdown(
        "prefiltered_out_of_search_range:1709;owner_bot_context_missing:1639,persona_context_missing:70",
        null
      )
    )
  );
  assert.equal(legacyParsed.total, 1709);
  assert.equal(legacyParsed.items.length, 2);
  assert.equal(legacyParsed.items[0].code, "owner_bot_context_missing");
  assert.equal(legacyParsed.items[0].count, 1639);
  assert.equal(legacyParsed.items[0].explained.title, "缺少机器人上下文");
  assert.equal(legacyParsed.items[1].code, "persona_context_missing");
  assert.equal(legacyParsed.items[1].count, 70);

  // 2) 优先消费 mc-22 结构化 breakdown 字段
  const structured = JSON.parse(
    JSON.stringify(
      ex.parseMicroPrefilterBreakdown("prefiltered_out_of_search_range:12", {
        breakdown: [
          { code: "validity=expired", count: 8 },
          { code: "other_platform", count: 4 },
        ],
      })
    )
  );
  assert.equal(structured.total, 12);
  assert.equal(structured.items[0].explained.title, "记忆已过有效期");
  assert.equal(structured.items[1].explained.title, "跨平台会话隔离");
});

test("关键词高亮严格防 XSS 且正确处理正则特殊字符", () => {
  const { exports: ex } = loadMicroscopeRuntime();
  const unsafe = '<script>alert("xss")</script> 喜欢喝拿铁 coffee';
  const html = ex.highlightMicroExcerpt(unsafe, "拿铁 coffee");
  assert.ok(!html.includes("<script>"), "必须转义原始 HTML 标签");
  assert.ok(html.includes("&lt;script&gt;"), "应输出转义后的标签文本");
  assert.ok(html.includes("<mark>拿铁</mark>"), "应高亮中文关键词");
  assert.ok(html.includes("<mark>coffee</mark>"), "应高亮英文关键词");

  assert.doesNotThrow(() => ex.highlightMicroExcerpt("测试 (a+b)? [x]*", "(a+b)? [x]*"));
  assert.equal(ex.highlightMicroExcerpt("<b>plain</b>", ""), "&lt;b&gt;plain&lt;/b&gt;");
});

test("窗口与机器人联想过滤系统合成桶与空/self 占位 ID", () => {
  const { exports: ex } = loadMicroscopeRuntime(
    [
      { scope: "private", target_id: "u_alpha_01", display_name: "测试用户甲" },
      { scope: "private", target_id: "u_alpha_01", display_name: "重复项" },
      { scope: "private", target_id: "bot_personal:abc123", display_name: "角色内在" },
      { scope: "private", target_id: "webchat!session_1", display_name: "临时页" },
      { scope: "private", target_id: "private_companion_1", display_name: "伴侣缓存" },
      { scope: "group", target_id: "g_club_01", display_name: "示例社团群" },
    ],
    null,
    {
      state: {
        bots: [
          { id: "bot_demo_01", name: "示例助手", count: 520 },
          { id: "self", name: "内置", count: 10 },
          { id: "", name: "未归属", count: 80 },
        ],
      },
    }
  );

  const users = JSON.parse(JSON.stringify(ex.microBucketSuggestions("private")));
  assert.deepEqual(users, [{ id: "u_alpha_01", label: "测试用户甲 (u_alpha_01)" }]);

  const groups = JSON.parse(JSON.stringify(ex.microBucketSuggestions("group")));
  assert.deepEqual(groups, [{ id: "g_club_01", label: "示例社团群 (g_club_01)" }]);

  const bots = JSON.parse(JSON.stringify(ex.microBotSuggestions()));
  assert.deepEqual(bots, [{ id: "bot_demo_01", count: 520, label: "示例助手 (bot_demo_01) · 520 条" }]);
});

test("记忆显微镜渲染空态、可展开被拦截诊断、完整记忆入口与排位差异提示", () => {
  const { view, slice } = loadMicroscopeRuntime(
    [
      { scope: "private", target_id: "u_demo_01", display_name: "示例用户" },
      { scope: "group", target_id: "g_demo_01", display_name: "示例群聊" },
    ],
    null,
    {
      state: {
        bots: [{ id: "bot_demo_01", name: "测试角色", count: 100 }],
        activePersona: "demo_persona",
      },
    }
  );

  assert.ok(!/\b(?:alert|confirm|prompt)\s*\(/.test(slice), "不得使用原生 alert/confirm/prompt");
  assert.ok(!/\/\^\\d\+\$\/\.test\(/.test(slice), "不得使用纯数字 ID 正则校验");

  const emptyHtml = view.render({
    form: { query: "", scope: "all", userId: "", groupId: "", botId: "", personaId: "", topK: 8 },
    result: null,
  });
  assert.ok(emptyHtml.includes('class="micro-lab"'));
  assert.ok(emptyHtml.includes('id="microQuery"'));
  assert.ok(emptyHtml.includes('id="microScope"'));
  assert.ok(emptyHtml.includes('id="microUser"'));
  assert.ok(emptyHtml.includes('id="microGroup"'));
  assert.ok(emptyHtml.includes('id="microBot"'));
  assert.ok(emptyHtml.includes('id="microPersona"'));
  assert.ok(emptyHtml.includes('id="microTopK"'));
  assert.ok(emptyHtml.includes('datalist id="microUserOptions"'));
  assert.ok(emptyHtml.includes('datalist id="microGroupOptions"'));
  assert.ok(emptyHtml.includes('datalist id="microPersonaOptions"'));
  assert.ok(emptyHtml.includes("bot_demo_01"));
  assert.ok(emptyHtml.includes('class="micro-empty"'));

  const blockedMany = [
    {
      id: "",
      reason: "prefiltered_out_of_search_range:1709;owner_bot_context_missing:1639,persona_context_missing:70",
      content: "",
    },
    {
      id: "m_blk_rich",
      reason: "keyword_hit_too_weak hits=0/1",
      rule_code: "keyword_hit_too_weak",
      stage: "scoring",
      scope: "private",
      memory_type: "event",
      occurred_at: "2026-08-02T12:00:00+08:00",
      vector_score: 0.281,
      keyword_hits: 0,
      keyword_total: 1,
      content: '<img src=x onerror=alert(1)> 完整候选记忆摘录用于展开查看详情',
    },
    ...Array.from({ length: 16 }, (_, i) => ({
      id: `m_blk_${i}`,
      reason: i < 10 ? "acl_denied" : i < 13 ? "other_platform" : "slot_capped",
      content: `被拦截条目 ${i}`,
    })),
  ];

  const filledHtml = view.render({
    form: { query: "抹茶蛋糕", scope: "private", userId: "u_demo_01", groupId: "", botId: "bot_demo_01", personaId: "demo_persona", topK: 12 },
    result: {
      search_context: { mode: "session", bot_id: "bot_demo_01", persona_id: "demo_persona", auto_resolved: true },
      retrieval: { orchestration_enabled: true, top_k: 12, slot_counts: { preference: 1 } },
      results: [
        {
          id: "m_hit_01",
          content: "用户平时很喜欢吃抹茶蛋糕",
          score: 0.92,
          memory_type: "preference",
          scope: "private",
          visibility: "private_pair",
          reason: "语义高相关",
        },
      ],
      blocked: blockedMany,
    },
  });

  assert.ok(filledHtml.includes('class="micro-telemetry"'));
  assert.ok(filledHtml.includes("bot_demo_01 (自动)"), "遥测应展示自动解析后的机器人标识");
  assert.ok(filledHtml.includes("demo_persona (自动)"), "遥测应展示自动解析后的人设标识");
  assert.ok(filledHtml.includes('class="micro-mode-note"'), "应展示记忆显微镜与记忆星图探针的排位差异说明");
  assert.ok(filledHtml.includes("记忆星图 · 探针"));
  assert.ok(filledHtml.includes("<mark>抹茶蛋糕</mark>"));
  assert.ok(filledHtml.includes("ACL 隔离 10"), "汇总计数应统计全部被拦截记录");
  assert.ok(filledHtml.includes("作用域/前置筛选 4"));
  assert.ok(filledHtml.includes("策略拦截 4"));
  assert.ok(filledHtml.includes("前置筛选排除 1,709 条候选"));
  assert.ok(filledHtml.includes("缺少机器人上下文"));
  assert.ok(filledHtml.includes("1,639"));
  assert.ok(filledHtml.includes("词面与语义均未达阈值（命中 0/1 词）"));
  assert.ok(filledHtml.includes("向量分 0.281"));
  assert.ok(filledHtml.includes('data-memory="m_blk_rich"'), "被拦截记忆卡片应提供直达记忆详情抽屉按钮");
  assert.ok(filledHtml.includes("查看完整记忆 ›"));
  assert.ok(!filledHtml.includes("<img src=x"), "被拦截卡片摘录必须严格防 XSS");
  assert.ok(filledHtml.includes("&lt;img src=x onerror=alert(1)&gt;"));
  assert.ok(filledHtml.includes('data-micro-go="acl"'));
  assert.ok(filledHtml.includes("共 18 条拦截记录"));
});

test("load 缓存 /bots 并在指定会话与全部模式间自动联动 Bot 与人设上下文", async () => {
  const listeners = {};
  const scopeBtns = [
    { dataset: { microScope: "all" }, classList: { toggle: () => {} }, setAttribute: () => {}, addEventListener: (ev, fn) => { if (ev === "click") listeners.scopeAll = fn; } },
    { dataset: { microScope: "private" }, classList: { toggle: () => {} }, setAttribute: () => {}, addEventListener: (ev, fn) => { if (ev === "click") listeners.scopePrivate = fn; } },
  ];
  const openBtn = { dataset: { memory: "m_blk_01" }, addEventListener: (ev, fn) => { if (ev === "click") listeners.openBlocked = fn; } };
  const fields = {
    "#microQuery": { value: "喜欢什么食物", addEventListener: () => {} },
    "#microScope": { value: "all", addEventListener: () => {} },
    "#microUser": { value: "", focused: false, focus() { this.focused = true; }, closest: () => null },
    "#microGroup": { value: "g_stale_99", focused: false, focus() { this.focused = true; }, closest: () => null },
    "#microBot": { value: "", options: [{ value: "", textContent: "全部机器人（不限）" }], addEventListener: (ev, fn) => { if (ev === "change") listeners.botChange = fn; } },
    "#microPersona": { value: "", addEventListener: (ev, fn) => { if (ev === "input") listeners.personaInput = fn; } },
    "#microTopK": { value: "12", addEventListener: () => {} },
    "#microRunBtn": { addEventListener: (ev, fn) => { if (ev === "click") listeners.run = fn; } },
    "#microClearBtn": { addEventListener: (ev, fn) => { if (ev === "click") listeners.clear = fn; } },
  };
  const { view, postCalls, getCalls, toastCalls, openMemoryCalls } = loadMicroscopeRuntime(
    [],
    {
      $: (sel) => fields[sel] || null,
      $$: (sel) => (sel === "[data-micro-scope]" ? scopeBtns : sel === "[data-memory]" ? [openBtn] : []),
    },
    {
      apiGet: async (route) => {
        if (route === "/bots") {
          return { bots: [{ id: "bot_main_01", name: "主角色", count: 320 }], persona: "persona_demo" };
        }
        return {};
      },
    }
  );

  // load() 拉取 /bots 一次并缓存，二次 load 不重复请求
  await view.load();
  await view.load();
  assert.deepEqual(getCalls, ["/bots"]);

  view.mount({});

  // 切换到指定私聊 -> 自动填入主 Bot 与活跃人设
  listeners.scopePrivate();
  assert.equal(fields["#microScope"].value, "private");
  assert.equal(fields["#microBot"].value, "bot_main_01");
  assert.equal(fields["#microPersona"].value, "persona_demo");

  // 1) 指定私聊但用户 ID 为空 -> 前端友好提示，不触发 /search 请求
  await listeners.run();
  assert.equal(postCalls.length, 0);
  assert.equal(fields["#microUser"].focused, true);
  assert.equal(toastCalls[toastCalls.length - 1].tone, "error");

  // 2) 指定私聊且存在遗留 groupId -> 只传 user_id + 自动填充的 bot_id / persona_id，清空 group_id
  fields["#microUser"].value = "u_demo_01";
  await listeners.run();
  assert.equal(postCalls.length, 1);
  assert.equal(postCalls[0].route, "/search");
  assert.deepEqual(JSON.parse(JSON.stringify(postCalls[0].payload)), {
    query: "喜欢什么食物",
    scope: "private",
    user_id: "u_demo_01",
    group_id: "",
    bot_id: "bot_main_01",
    persona_id: "persona_demo",
    top_k: 12,
    context_mode: "session",
  });

  // 3) 切回全部可检索 -> 非手动指定的自动 Bot/人设归空，保持全库范围
  listeners.scopeAll();
  assert.equal(fields["#microBot"].value, "");
  assert.equal(fields["#microPersona"].value, "");
  await listeners.run();
  assert.equal(postCalls.length, 2);
  assert.deepEqual(JSON.parse(JSON.stringify(postCalls[1].payload)), {
    query: "喜欢什么食物",
    scope: "unknown",
    user_id: "",
    group_id: "",
    bot_id: "",
    persona_id: "",
    top_k: 12,
    context_mode: "all",
  });

  // 4) 点击被拦截卡片中的「查看完整记忆」按钮直接打开记忆详情抽屉并阻止事件冒泡
  let stopped = false;
  listeners.openBlocked({ stopPropagation: () => { stopped = true; } });
  assert.equal(stopped, true);
  assert.deepEqual(openMemoryCalls, ["m_blk_01"]);
});

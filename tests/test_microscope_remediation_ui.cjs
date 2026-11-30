const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const APP_JS = path.join(ROOT, "pages", "记忆面板", "app.js");
const APP_CSS = path.join(ROOT, "pages", "记忆面板", "app.css");

function loadMicroscopeRemediationRuntime() {
  const source = fs.readFileSync(APP_JS, "utf8").replace(/\r\n/g, "\n");
  const drawerStart = source.indexOf("function memoryDetailHtml(memory) {");
  const drawerEnd = source.indexOf("async function openMemory(memoryId) {");
  assert.ok(drawerStart > 0 && drawerEnd > drawerStart, "应能定位 memoryDetailHtml 与 buildDrawerRemediationHtml");

  const startMarker = "/* ============================================================\n   视图：记忆显微镜";
  const endMarker = "/* ============================================================\n   视图：互动协同";
  const startIdx = source.indexOf(startMarker);
  const endIdx = source.indexOf(endMarker);
  assert.ok(startIdx > 0 && endIdx > startIdx, "应能定位记忆显微镜视图代码块");

  const drawerSnippet = source.slice(drawerStart, drawerEnd);
  const microSnippet = source.slice(startIdx, endIdx);

  const views = {};
  const calls = { apiGet: [], apiPost: [], go: [], openMemory: [], toast: [], invalidatePool: 0, closeDrawer: 0 };
  const state = {
    view: "microscope",
    buckets: [],
    bots: [{ id: "bot_alpha", name: "AlphaBot", count: 120 }],
    activePersona: "luna",
    stats: { by_owner_bot: {} },
    configModule: "appearance",
    configSchema: { schema: { retrieval: {}, visibility: {} } },
  };
  const configSearchState = { pendingTarget: null };
  let apiPostMock = async (url, body) => ({ ok: true, url, body });

  const sandbox = {
    console,
    Date,
    Math,
    Number,
    String,
    Array,
    Object,
    Set,
    Map,
    RegExp,
    JSON,
    Promise,
    setTimeout: (fn) => { fn(); return 1; },
    clearTimeout: () => {},
    window: {},
    document: { createElement: (tag) => ({ tag, value: "", textContent: "" }) },
    state,
    configSearchState,
    TYPE_LABEL: { stable_fact: "稳定事实", user_profile: "人物画像", open_loop: "待办约定" },
    SCOPE_META: { private: { label: "私聊" }, group: { label: "群聊" } },
    VISIBILITY_LABEL: { private_pair: "私聊专属", group_public: "群聊公开", internal: "内部" },
    REALITY_LABEL: { real_fact: "真实事实" },
    LIFECYCLE_LABEL: { stable_memory: "稳定记忆", archived: "已归档" },
    VALIDITY_LABEL: { active: "有效", expired: "已过期", archived: "已归档" },
    DURABILITY_LABEL: { normal: "常规", pinned: "免衰减钉选" },
    SENSITIVITY_LABEL: { private: "私密", restricted: "受限" },
    WEIGHT_LABEL: {},
    compact: (v, fallback = "") => {
      if (v === null || v === undefined) return fallback;
      const s = String(v).trim();
      return s || fallback;
    },
    int: (v) => {
      const n = Number(v);
      return Number.isFinite(n) ? Math.trunc(n) : 0;
    },
    num: (v) => {
      const n = Number(v);
      return Number.isFinite(n) ? n.toFixed(2) : "-";
    },
    clip: (v, max) => {
      const s = String(v || "");
      return s.length > max ? s.slice(0, max - 1) + "…" : s;
    },
    esc: (v) =>
      String(v ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;"),
    badge: (text, tone = "") =>
      '<span class="badge' + (tone ? " is-" + tone : "") + '">' + String(text) + "</span>",
    card: (title, sub, body, extra = "", cls = "") =>
      '<section class="card ' + cls + '" data-title="' + title + '">' + body + "</section>",
    fmtTime: (v) => String(v || ""),
    memoryTone: () => "fact",
    memoryTitle: (m) => (m && (m.content || m.title || m.id)) || "",
    typeLabel: (m) => (m && m.memory_type) || "memory",
    defineView: (name, def) => { views[name] = def; },
    $: () => null,
    $$: () => [],
    apiGet: async (url) => { calls.apiGet.push(url); return { bots: state.bots, persona: state.activePersona }; },
    apiTry: async (fn, fallback) => { try { return await fn(); } catch { return fallback; } },
    apiPost: async (url, body) => { calls.apiPost.push({ url, body }); return apiPostMock(url, body); },
    withBusy: async (_msg, fn) => fn(),
    toast: (msg, kind) => calls.toast.push({ msg, kind }),
    go: (name, opts) => calls.go.push({ name, opts }),
    openMemory: (id) => calls.openMemory.push(id),
    closeDrawer: () => { calls.closeDrawer += 1; },
    invalidatePool: () => { calls.invalidatePool += 1; },
    refresh: () => {},
    openAssemblyViewer: () => {},
    showInlineConfirmation: async () => true,
  };

  vm.createContext(sandbox);
  vm.runInContext(
    drawerSnippet +
      "\n" +
      microSnippet +
      "\nthis.__exports = { microState, trimMicroQueryNaturally, extractMemoryMicroContext, openMicroscopeWithContext, jumpToMicroConfig, parseMicroPrefilterBreakdown, renderMicroBlockedCard, renderMicroDrillItem, renderMicroFocusBanner, renderMicroRemediationBanner, buildDrawerRemediationHtml, memoryDetailHtml, setMicroResult: (v) => { microResult = v; }, getMicroResult: () => microResult };",
    sandbox
  );

  return {
    ex: sandbox.__exports,
    views,
    state,
    configSearchState,
    calls,
    window: sandbox.window,
    setApiPostMock: (fn) => { apiPostMock = fn; },
  };
}

test("trimMicroQueryNaturally 按自然标点/词边界裁剪，绝不在单词中间截断", () => {
  const { ex } = loadMicroscopeRemediationRuntime();
  const raw = "2025-05-12晚间21:10到21:35，助手与私聊对象聊了一段深夜心事。Bot在最后叮嘱早点休息并记录了下来。";
  const trimmed = ex.trimMicroQueryNaturally(raw, 42);
  assert.ok(trimmed.endsWith("。"), "应在中文句号处自然断句，实际为：" + trimmed);
  assert.ok(!trimmed.endsWith("B"), "绝不能把 Bot 截断成单个字母 B");

  const ascii = "Discussing deployment architecture for microservice_orchestrator_v2 in detail";
  const asciiTrim = ex.trimMicroQueryNaturally(ascii, 48);
  assert.ok(!asciiTrim.endsWith("micros"), "英文标识符不得半词截断：" + asciiTrim);
});

test("extractMemoryMicroContext 正确解析 AstrBot FriendMessage / PrivateMessage / GroupMessage 会话键", () => {
  const { ex } = loadMicroscopeRemediationRuntime();
  const privCtx = ex.extractMemoryMicroContext({
    scope: "private",
    session_id: "qq:FriendMessage:10001",
    subject: { kind: "bot", id: "bot_alpha" },
    owner_bot_id: "bot_alpha",
    persona_id: "luna",
  });
  assert.equal(privCtx.scope, "private");
  assert.equal(privCtx.userId, "10001");
  assert.equal(privCtx.botId, "bot_alpha");
  assert.equal(privCtx.personaId, "luna");

  const privMsgCtx = ex.extractMemoryMicroContext({
    scope: "private",
    session_id: "aiocqhttp:PrivateMessage:10002",
  });
  assert.equal(privMsgCtx.scope, "private");
  assert.equal(privMsgCtx.userId, "10002");

  const grpCtx = ex.extractMemoryMicroContext({
    scope: "group",
    session_id: "aiocqhttp:GroupMessage:20002",
    group_id: "",
  });
  assert.equal(grpCtx.scope, "group");
  assert.equal(grpCtx.groupId, "20002");
});

test("openMicroscopeWithContext 支持 Atlas/详情抽屉完整上下文交接并挂载全局入口", () => {
  const { ex, calls, window } = loadMicroscopeRemediationRuntime();
  assert.equal(typeof window.MemoryMicroscopeHandoff, "function");
  assert.equal(typeof ex.microState.openWithContext, "function");

  ex.openMicroscopeWithContext({
    query: "关于咖啡和手冲器具的偏好记录。另外还提到周末计划去公园散步。",
    scope: "private",
    user_id: "u_900",
    owner_bot_id: "bot_alpha",
    persona_id: "luna",
    focus_memory_id: "mem_star_01",
    auto_run: true,
  });

  assert.equal(ex.microState.scope, "private");
  assert.equal(ex.microState.userId, "u_900");
  assert.equal(ex.microState.botId, "bot_alpha");
  assert.equal(ex.microState.personaId, "luna");
  assert.equal(ex.microState.focusMemoryId, "mem_star_01");
  assert.equal(ex.microState.pendingAutoRun, true);
  assert.equal(calls.go[calls.go.length - 1].name, "microscope");
});

test("前置筛选汇总内每个子原因桶均渲染为可点击懒加载下钻详情且带分类与筛选栏", () => {
  const { ex } = loadMicroscopeRemediationRuntime();
  const agg = {
    id: "",
    rule_code: "prefiltered_out_of_search_range",
    stage: "prefilter",
    reason: "prefiltered_out_of_search_range:120;owner_bot_context_missing:85,persona_context_missing:24,validity=expired:6,profile_state_missing:5",
    breakdown: [
      { code: "owner_bot_context_missing", count: 85, stage: "lifecycle", indexed_count: 85, drillable: true, remediation_category: "context" },
      { code: "persona_context_missing", count: 24, stage: "lifecycle", indexed_count: 24, drillable: true, remediation_category: "context" },
      { code: "validity=expired", count: 6, stage: "lifecycle", indexed_count: 6, drillable: true, remediation_category: "lifecycle" },
      { code: "profile_state_missing", count: 5, stage: "visibility", indexed_count: 5, drillable: true, remediation_category: "lifecycle" },
    ],
  };

  const html = ex.renderMicroBlockedCard(agg, { searchId: "ms_test_001" });
  assert.match(html, /class="block-bd-drill"/);
  assert.match(html, /data-drill-code="owner_bot_context_missing"/);
  assert.match(html, /data-drill-code="persona_context_missing"/);
  assert.match(html, /data-drill-code="validity=expired"/);
  assert.match(html, /data-drill-code="profile_state_missing"/);
  assert.match(html, /data-drill-search-id="ms_test_001"/);
  assert.match(html, /data-drillable="1"/);
  assert.match(html, /展开记忆明细 ▾/);
  assert.match(html, /class="micro-drill-filter"/);
  assert.match(html, /上下文\/隔离/);
  assert.match(html, /生命周期\/属性/);
});

test("下钻条目卡片支持 A/B/C 三类修复动作、查看详情入口与严格 XSS 转义", () => {
  const { ex } = loadMicroscopeRemediationRuntime();

  const catAHtml = ex.renderMicroDrillItem({
    id: "mem_ctx_1",
    content: '<img src=x onerror=alert(1)> 私聊上下文测试',
    memory_type: "stable_fact",
    scope: "private",
    user_id: "u_101",
    owner_bot_id: "bot_alpha",
    persona_id: "luna",
    rule_code: "owner_bot_context_missing",
    suggested_actions: [
      {
        kind: "simulate_context",
        label: "按此记忆上下文重新模拟",
        tone: "primary",
        context: { scope: "private", user_id: "u_101", bot_id: "bot_alpha", persona_id: "luna" },
      },
      { kind: "open_acl", label: "前往权限拓扑 (ACL)", tone: "ghost" },
    ],
  });
  assert.match(catAHtml, /data-memory="mem_ctx_1"/);
  assert.match(catAHtml, /查看详情 ›/);
  assert.match(catAHtml, /data-micro-sim-bot="bot_alpha"/);
  assert.match(catAHtml, /data-micro-go="acl"/);
  assert.doesNotMatch(catAHtml, /<img\s+src=x/i, "必须对正文进行严格 HTML 转义");
  assert.match(catAHtml, /&lt;img src=x onerror=alert\(1\)&gt;/);

  const catBHtml = ex.renderMicroDrillItem({
    id: "mem_exp_1",
    content: "过期记忆条目",
    validity_status: "expired",
    rule_code: "validity=expired",
    suggested_actions: [
      { kind: "reactivate", label: "恢复有效", tone: "primary" },
      { kind: "promote_important", label: "提升为重要记忆（免衰减）", tone: "ghost" },
      { kind: "allow_direct_mention", label: "允许正常提及", tone: "ghost" },
    ],
  });
  assert.match(catBHtml, /data-micro-remediate="reactivate"/);
  assert.match(catBHtml, /data-micro-remediate="promote_important"/);
  assert.match(catBHtml, /data-micro-remediate="allow_direct_mention"/);

  const catCHtml = ex.renderMicroDrillItem({
    id: "mem_cap_1",
    content: "被分槽预算截断的条目",
    rule_code: "slot_capped:self_timeline",
    suggested_actions: [
      { kind: "promote_important", label: "提升重要度 / 钉选", tone: "primary" },
      { kind: "open_config", label: "前往分槽配额配置", tone: "ghost", module_id: "context_orchestration_advanced", field_key: "self_timeline_limit" },
    ],
  });
  assert.match(catCHtml, /data-micro-cfg-mod="context_orchestration_advanced"/);
  assert.match(catCHtml, /data-micro-cfg-field="self_timeline_limit"/);
});

test("记忆详情抽屉渲染快捷修复区、撤销条与在显微镜模拟按钮，配置直达正确定位字段", () => {
  const { ex, state, configSearchState, calls } = loadMicroscopeRemediationRuntime();
  const expiredMem = {
    id: "mem_drawer_01",
    content: "测试过期记忆",
    scope: "private",
    session_id: "qq:private:u_555",
    validity_status: "expired",
    lifecycle: "archived",
    durability: "normal",
    sensitivity: "restricted",
    mention_policy: "avoid_unless_asked",
    sayability: "indirect",
    visibility: "internal",
  };
  const detailHtml = ex.memoryDetailHtml(expiredMem);
  assert.match(detailHtml, /快捷修复与召回诊断/);
  assert.match(detailHtml, /data-drawer-remediate="reactivate"/);
  assert.match(detailHtml, /data-drawer-remediate="promote_important"/);
  assert.match(detailHtml, /data-drawer-remediate="allow_direct_mention"/);
  assert.match(detailHtml, /id="drawerSimulateMicroBtn"/);

  // 画像状态缺失（metadata.profile_state 缺失）的 active 规则画像也必须点亮「激活画像并恢复」
  const profileMissingMem = {
    id: "mem_drawer_profile_02",
    memory_type: "user_profile",
    content: "测试画像条目",
    scope: "private",
    session_id: "qq:FriendMessage:10001",
    validity_status: "active",
    lifecycle: "stable_memory",
    visibility: "private_pair",
    review_status: "auto",
    durability: "normal",
    sensitivity: "private",
    metadata: { extractor: "rule_profile_v1", profile_dimension: "preference" },
  };
  const profileHtml = ex.memoryDetailHtml(profileMissingMem);
  assert.match(profileHtml, /data-drawer-remediate="reactivate"[^>]*>激活画像并恢复</);
  assert.match(profileHtml, /画像状态未激活（profile_state_missing）/);

  ex.jumpToMicroConfig("context_orchestration_advanced", "self_timeline_limit");
  assert.equal(state.configModule, "context_orchestration_advanced");
  assert.equal(configSearchState.pendingTarget.fieldKey, "self_timeline_limit");
  assert.equal(calls.go[calls.go.length - 1].name, "config");
});

test("聚焦横幅与修复成功横幅提供一键重跑模拟与一键撤销", () => {
  const { ex } = loadMicroscopeRemediationRuntime();
  const focusBlocked = ex.renderMicroFocusBanner({
    focus_status: {
      memory_id: "mem_focus_1",
      outcome: "blocked",
      rule_code: "validity=expired",
      reason: "validity=expired",
      item: {
        id: "mem_focus_1",
        suggested_actions: [{ kind: "reactivate", label: "恢复有效", tone: "primary" }],
      },
    },
  });
  assert.match(focusBlocked, /目标记忆被拦截/);
  assert.match(focusBlocked, /data-micro-remediate="reactivate"/);
  assert.match(focusBlocked, /id="microClearFocusBtn"/);

  ex.microState.lastRemediation = {
    id: "mem_focus_1",
    action: "reactivate",
    summary: "已恢复为有效可召回状态",
    previousState: { validity_status: "expired" },
    title: "示例记忆",
  };
  const remBanner = ex.renderMicroRemediationBanner();
  assert.match(remBanner, /id="microRerunAfterFixBtn"/);
  assert.match(remBanner, /重新运行本次模拟/);
  assert.match(remBanner, /id="microUndoFixBtn"/);
  assert.match(remBanner, /撤销刚才修改/);
});

test("排除下钻与一键修复样式严格遵守零硬编码色值、零 rgb/rgba、零 backdrop-filter 与移动端适配", () => {
  const css = fs.readFileSync(APP_CSS, "utf8");
  const start = css.indexOf("显微镜：排除桶懒加载下钻 & 一键修复闭环");
  const end = css.indexOf("视图：Bot 日程与相册");
  assert.ok(start > 0 && end > start, "应定位排除下钻样式块");
  const block = css.slice(start, end);

  assert.doesNotMatch(block, /#[0-9a-fA-F]{3,8}\b/, "新增样式不得出现硬编码十六进制色值");
  assert.doesNotMatch(block, /\brgba?\s*\(/i, "新增样式不得出现 rgb/rgba 字面量");
  assert.doesNotMatch(block, /backdrop-filter/i, "新增样式不得引入 backdrop-filter");
  assert.match(block, /html\[data-ui-mode="cinema"\][\s\S]*\.block-bd-drill/);
  assert.match(block, /@media\s*\(prefers-reduced-motion:\s*reduce\)/);
  assert.match(block, /@media\s*\(max-width:\s*640px\)[\s\S]*\.micro-act-btn/);
});

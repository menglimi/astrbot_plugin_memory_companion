const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const APP_JS = path.join(ROOT, "pages", "记忆面板", "app.js");
const APP_CSS = path.join(ROOT, "pages", "记忆面板", "app.css");

function loadTraceMicroscopeRuntime() {
  const source = fs.readFileSync(APP_JS, "utf8").replace(/\r\n/g, "\n");
  const startMarker = "/* ============================================================\n   视图：记忆显微镜";
  const endMarker = "/* ============================================================\n   视图：互动协同";
  const startIdx = source.indexOf(startMarker);
  const endIdx = source.indexOf(endMarker);
  assert.ok(startIdx > 0 && endIdx > startIdx, "应能定位记忆显微镜视图代码块");

  const views = {};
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
    state: {
      view: "microscope",
      buckets: [],
      bots: [],
      activePersona: "",
      stats: { by_owner_bot: {} },
    },
    configSearchState: { pendingTarget: null },
    TYPE_LABEL: { stable_fact: "稳定事实" },
    SCOPE_META: { private: { label: "私聊" }, group: { label: "群聊" } },
    VISIBILITY_LABEL: { private_pair: "私聊专属", group_public: "群聊公开" },
    VALIDITY_LABEL: { active: "有效", expired: "已过期" },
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
      '<span class="badge' + (tone ? " is-" + tone : "") + '">' +
      String(text ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;") +
      "</span>",
    card: (title, sub, body, extra = "", cls = "") =>
      '<section class="card ' + cls + '" data-title="' + title + '">' + body + "</section>",
    fmtTime: (v) => String(v || ""),
    memoryTone: () => "fact",
    memoryTitle: (m) => (m && (m.content || m.title || m.id)) || "",
    typeLabel: (m) => (m && m.memory_type) || "memory",
    defineView: (name, def) => { views[name] = def; },
    $: () => null,
    $$: () => [],
    apiGet: async () => ({ bots: [], persona: "" }),
    apiTry: async (fn, fallback) => { try { return await fn(); } catch { return fallback; } },
    apiPost: async () => ({}),
    withBusy: async (_m, fn) => fn(),
    toast: () => {},
    go: () => {},
    openMemory: () => {},
    invalidatePool: () => {},
  };

  vm.createContext(sandbox);
  vm.runInContext(
    source.slice(startIdx, endIdx) +
      "\nthis.__exports = { fmtMicroMs, renderMicroScoreBreakdownHtml, renderMicroWaterfallHtml };",
    sandbox
  );
  return { ex: sandbox.__exports, views };
}

test("renderMicroScoreBreakdownHtml 渲染分段分路得分条、数值徽标并兼容无 score_breakdown 旧数据", () => {
  const { ex } = loadTraceMicroscopeRuntime();

  assert.equal(ex.renderMicroScoreBreakdownHtml({ id: "m_legacy", content: "无拆解字段" }), "");

  const html = ex.renderMicroScoreBreakdownHtml({
    id: "m_trace_1",
    score: 0.92,
    score_breakdown: {
      bm25: 0.34,
      vector: 0.28,
      graph: 0.12,
      rerank: 0.44,
      time_decay: 0.05,
      agreement_bonus: 0.15,
      intent_boost: 0.06,
      base_prior: 0.18,
      final_score: 0.92,
      decay_factor: 0.88,
      channels: ["bm25", "graph", "rerank", "vector"],
      intent: "person_relation",
    },
  });

  assert.match(html, /class="hit-sb-bar"/);
  assert.match(html, /class="hit-sb-seg is-bm25"/);
  assert.match(html, /class="hit-sb-seg is-vector"/);
  assert.match(html, /class="hit-sb-seg is-graph"/);
  assert.match(html, /class="hit-sb-seg is-rerank"/);
  assert.match(html, /class="hit-sb-seg is-time"/);
  assert.match(html, /class="hit-sb-seg is-agree"/);
  assert.match(html, /词面 BM25 0\.34/);
  assert.match(html, /向量语义 0\.28/);
  assert.match(html, /图谱关联 0\.12/);
  assert.match(html, /重排 0\.44/);
  assert.match(html, /时效 \+0\.05 · ×0\.88/);
  assert.match(html, /多路协同 \+0\.15/);
  assert.match(html, /意图加权 \+0\.06/);
});

test("renderMicroWaterfallHtml 渲染可折叠六阶段耗时瀑布图、意图徽标并严格防 XSS", () => {
  const { ex } = loadTraceMicroscopeRuntime();

  assert.equal(ex.renderMicroWaterfallHtml({ results: [] }), "");
  assert.equal(ex.fmtMicroMs(0), "0 ms");
  assert.equal(ex.fmtMicroMs(0.42), "0.42 ms");
  assert.equal(ex.fmtMicroMs(14.36), "14.4 ms");
  assert.equal(ex.fmtMicroMs(182.9), "183 ms");

  const html = ex.renderMicroWaterfallHtml({
    stage_timings_ms: {
      prefilter_ms: 1.4,
      fts_ms: 4.8,
      vector_ms: 9.2,
      graph_ms: 2.1,
      rerank_ms: 18.6,
      budget_ms: 0.7,
      total_ms: 32.0,
    },
    retrieval: {
      cache: "hit",
      intent_profile: {
        kind: "person_relation",
        label: '<script>alert(1)</script>人物与关系（图谱加权）',
        weights: { bm25: 1.0, vector: 1.0, graph: 1.35, time: 0.95 },
      },
    },
  });

  assert.match(html, /<details class="micro-waterfall-card" open>/);
  assert.match(html, /检索耗时瀑布图/);
  assert.match(html, /总耗时 <b>32\.0 ms<\/b>/);
  assert.match(html, /缓存复用/);
  for (const stage of ["前置筛选", "全文检索", "向量检索", "图谱扩展", "模型重排", "槽位编排"]) {
    assert.ok(html.includes(stage), "瀑布图应包含阶段：" + stage);
  }
  assert.match(html, /data-wf-stage="prefilter_ms"/);
  assert.match(html, /data-wf-stage="rerank_ms"/);
  assert.match(html, /图谱 ×1\.35/);
  assert.doesNotMatch(html, /<script>/i, "意图标签必须严格转义防 XSS");
  assert.match(html, /&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
  assert.doesNotMatch(html, /width:NaN/);
});

test("记忆显微镜主渲染将耗时瀑布图置于结果网格上方且每条命中附带分路得分条", () => {
  const { views } = loadTraceMicroscopeRuntime();
  const html = views.microscope.render({
    form: { query: "林知夏的关系", scope: "all", userId: "", groupId: "", botId: "", personaId: "", topK: 8 },
    result: {
      search_id: "ms_trace_demo",
      stage_timings_ms: {
        prefilter_ms: 0.9,
        fts_ms: 3.1,
        vector_ms: 0.0,
        graph_ms: 1.5,
        rerank_ms: 0.0,
        budget_ms: 0.4,
        total_ms: 5.9,
      },
      retrieval: {
        top_k: 8,
        orchestration_enabled: true,
        slot_counts: { stable_memory: 1 },
        intent_profile: { kind: "person_relation", label: "人物与关系（图谱加权）", weights: { bm25: 1, vector: 1, graph: 1.35, time: 0.95 } },
      },
      search_context: { mode: "all" },
      results: [
        {
          id: "mem_hit_1",
          content: "林知夏和朋友在画廊喝咖啡",
          memory_type: "stable_fact",
          scope: "private",
          visibility: "private_pair",
          score: 0.89,
          reason: "admin_search;bm25=1.20",
          score_breakdown: {
            bm25: 0.42,
            vector: 0.0,
            graph: 0.16,
            rerank: 0.0,
            time_decay: 0.04,
            agreement_bonus: 0.08,
            intent_boost: 0.05,
            base_prior: 0.14,
            final_score: 0.89,
            decay_factor: 0.97,
            channels: ["bm25", "graph"],
            intent: "person_relation",
          },
        },
      ],
      blocked: [],
    },
  });

  const wfPos = html.indexOf('class="micro-waterfall-card"');
  const gridPos = html.indexOf('class="micro-grid"');
  assert.ok(wfPos > 0 && gridPos > wfPos, "检索耗时瀑布图应展示在结果网格正上方");
  assert.match(html, /class="hit-sb-wrap"/);
  assert.match(html, /词面 BM25 0\.42/);
  assert.match(html, /图谱关联 0\.16/);
  assert.match(html, /多路协同 \+0\.08/);
});

test("分路得分条与耗时瀑布图 CSS 严格遵守零硬编码色值、零 rgb/rgba、零 backdrop-filter 与移动端单列", () => {
  const css = fs.readFileSync(APP_CSS, "utf8");
  const start = css.indexOf("显微镜：召回分路得分拆解 & 检索耗时瀑布图");
  const end = css.indexOf("视图：Bot 日程与相册");
  assert.ok(start > 0 && end > start, "应定位召回追踪样式块");
  const block = css.slice(start, end);

  assert.doesNotMatch(block, /#[0-9a-fA-F]{3,8}\b/, "新增样式不得出现硬编码十六进制色值");
  assert.doesNotMatch(block, /\brgba?\s*\(/i, "新增样式不得出现 rgb/rgba 字面量");
  assert.doesNotMatch(block, /backdrop-filter/i, "新增样式不得引入 backdrop-filter");
  assert.match(block, /html\[data-ui-mode="cinema"\][\s\S]*\.micro-waterfall-card/);
  assert.match(block, /@media\s*\(prefers-reduced-motion:\s*reduce\)[\s\S]*\.micro-wf-fill/);
  assert.match(block, /@media\s*\(max-width:\s*640px\)[\s\S]*\.micro-wf-rows/);
});

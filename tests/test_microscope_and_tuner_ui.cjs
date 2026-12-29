"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");

let playwright = null;
try {
  playwright = require("playwright");
} catch (_) {
  playwright = null;
}

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const LEGACY_HTML = fs.readFileSync(path.join(PANEL_DIR, "legacy.html"), "utf8");
const APP_CSS = fs.readFileSync(path.join(PANEL_DIR, "app.css"), "utf8");
const MICRO_LAB_CSS = fs.readFileSync(path.join(PANEL_DIR, "microscope-lab.css"), "utf8");
const MICRO_LAB_JS = require(path.join(PANEL_DIR, "microscope-lab.js"));
const APP_JS = fs.readFileSync(path.join(PANEL_DIR, "app.js"), "utf8");
const PEOPLE_CSS = fs.readFileSync(path.join(PANEL_DIR, "people.css"), "utf8");
const PEOPLE_JS = fs.readFileSync(path.join(PANEL_DIR, "people.js"), "utf8");

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".svg": "image/svg+xml",
  ".json": "application/json; charset=utf-8",
};

// ============================================================================
// 1. Static Aesthetic, Zero-Hex & Zero-Flash Theme-Swap Compliance Guards
// ============================================================================

test("Modular microscope-lab.css & people.css enforce 0 hardcoded hex, 0 rgb/rgba, 0 raw px border-radius, 0 transition: all, clean module loading, and double-rAF theme swap", () => {
  const appCssVer = /href="\.\/app\.css\?v=([^"]+)"/.exec(LEGACY_HTML);
  const labCssVer = /href="\.\/microscope-lab\.css\?v=([^"]+)"/.exec(LEGACY_HTML);
  const labJsVer = /src="\.\/microscope-lab\.js\?v=([^"]+)"/.exec(LEGACY_HTML);
  const appJsVer = /src="\.\/app\.js\?v=([^"]+)"/.exec(LEGACY_HTML);
  assert.ok(appCssVer && labCssVer && labJsVer && appJsVer, "legacy.html must load versioned microscope-lab.css and microscope-lab.js");
  assert.equal(labCssVer[1], appCssVer[1]);
  assert.equal(labJsVer[1], appJsVer[1]);
  assert.ok(appCssVer.index < labCssVer.index, "microscope-lab.css must load after app.css");
  assert.ok(labJsVer.index < appJsVer.index, "microscope-lab.js must load before app.js");

  const peopleMarker = "待确认新印象审阅条";
  const peopleMarkerIdx = PEOPLE_CSS.indexOf(peopleMarker);
  assert.ok(peopleMarkerIdx > 0, "people.css must contain pending-review section");
  const peopleReviewCss = PEOPLE_CSS.slice(Math.max(0, PEOPLE_CSS.lastIndexOf("/*", peopleMarkerIdx)));

  // Fallback query fingerprint in live trace must NOT double-escape special characters
  const escapedHtml = MICRO_LAB_JS.renderMicroLiveTracesHtml(
    [{ trace_id: "trc_<a&b>", kind: "auto_recall", scope: "private", query_sha256: "", query_preview: "" }],
    "all",
    true
  );
  assert.ok(!escapedHtml.includes("&amp;lt;"), "fallback trace fingerprint must not be double-escaped");
  assert.ok(escapedHtml.includes("&lt;a&amp;b&gt;"), "fallback trace fingerprint must still be HTML-escaped once");

  for (const [name, rawChunk] of [["microscope-lab.css", MICRO_LAB_CSS], ["people.css (pending-review)", peopleReviewCss]]) {
    const chunk = rawChunk.replace(/\/\*[\s\S]*?\*\//g, "");
    const hexHits = chunk.match(/#[0-9a-fA-F]{3,8}\b/g) || [];
    assert.deepEqual(hexHits, [], `${name} must have 0 hardcoded hex colors`);

    const rgbaHits = chunk.match(/\brgba?\s*\(/gi) || [];
    assert.deepEqual(rgbaHits, [], `${name} must have 0 hardcoded rgb/rgba literals`);

    const transAllHits = chunk.match(/\btransition\s*:\s*all\b/gi) || [];
    assert.deepEqual(transAllHits, [], `${name} must have 0 transition: all declarations`);

    const rawRadRe = /border(?:-(?:top|bottom)-(?:left|right))?-radius\s*:\s*([^;}\n]+)/gi;
    let m;
    const rawRads = [];
    while ((m = rawRadRe.exec(chunk)) !== null) {
      const stripped = m[1].replace(/var\([^)]*\)/g, "").trim();
      if (/\d+(?:\.\d+)?(?:px|rem|em)\b/i.test(stripped)) {
        rawRads.push(m[0]);
      }
    }
    assert.deepEqual(rawRads, [], `${name} must have 0 raw pixel border-radius`);
  }

  // Double-rAF zero-flash atomic theme swap preserved intact (app.js + people.js)
  assert.ok(APP_JS.includes('root.classList.add("is-theme-switching")'), "atomic theme switch guard must remain intact");
  assert.match(APP_CSS, /html\.is-theme-switching\s*,[\s\S]*?transition:\s*none\s*!important;/);
  assert.ok(PEOPLE_JS.includes('"is-theme-switching"'), "people.js must mirror is-theme-switching atomic guard");
  assert.match(PEOPLE_CSS, /html\.is-theme-switching[\s\S]*?transition:\s*none\s*!important;/);
  assert.match(PEOPLE_CSS, /::view-transition-old\(root\)\s*,\s*::view-transition-new\(root\)\s*\{[\s\S]*?animation:\s*none\s*!important;/);
  // TYPE_LABEL maps core_memory, conversation_summary, self_action, and all canonical memory types to Chinese labels
  const typeLabelBlock = /const TYPE_LABEL = \{([\s\S]*?)\};/.exec(APP_JS);
  assert.ok(typeLabelBlock, "app.js must define TYPE_LABEL");
  const typeLabelEntries = {};
  for (const m of typeLabelBlock[1].matchAll(/^\s*([a-z0-9_]+)\s*:\s*"([^"]+)"\s*,?\s*$/gm)) {
    typeLabelEntries[m[1]] = m[2];
  }
  assert.equal(typeLabelEntries.core_memory, "核心记忆", "TYPE_LABEL must map core_memory to Chinese 核心记忆");
  assert.equal(typeLabelEntries.conversation_summary, "对话摘要", "TYPE_LABEL must map conversation_summary to Chinese 对话摘要");
  assert.equal(typeLabelEntries.self_action, "自主行为", "TYPE_LABEL must map self_action to Chinese 自主行为");
  const requiredCanonicalTypes = [
    "conversation_summary",
    "self_action",
    "assertion",
    "observation",
    "raw_event",
    "episode",
    "external_event",
    "external_memory",
    "shared_experience",
    "shared_watch",
    "shared_call",
    "promise_memory",
    "open_loop",
    "todo_memory",
    "emotion_state",
    "emotional_debt",
    "memory_decay_summary",
    "image_observation",
    "search_action",
    "qzone_action",
    "proactive_message",
    "persona_life",
    "creative_work",
    "reading_memory",
    "tool_memory",
    "bot_schedule_plan",
    "bot_observed_activity",
    "bot_schedule_reconciliation",
    "bot_window_snapshot",
    "bot_daily_diary",
    "bot_creative_work",
    "bot_media_memory",
    "bot_subjective_memory",
    "bot_shared_activity",
    "bot_detail_fragment",
    "bot_calendar_event",
    "bot_proactive_message",
  ];
  for (const key of requiredCanonicalTypes) {
    const label = typeLabelEntries[key];
    assert.ok(
      typeof label === "string" && /[\u4e00-\u9fff]/.test(label),
      `TYPE_LABEL must provide a localized Chinese label for canonical memory_type "${key}", got ${JSON.stringify(label)}`
    );
  }
});

// ============================================================================
// Shared Chromium Contrast Helper (executed in browser context)
// ============================================================================

const BROWSER_CONTRAST_HELPER = `
function parseRgbaStr(str) {
  if (!str) return null;
  const s = String(str).trim();
  if (s === "transparent") return { r: 0, g: 0, b: 0, a: 0 };
  const m = /rgba?\\(\\s*([\\d.]+)[,\\s]+([\\d.]+)[,\\s]+([\\d.]+)(?:\\s*[,/]\\s*([\\d.]+%?))?\\s*\\)/i.exec(s);
  if (!m) return null;
  let a = 1;
  if (m[4] !== undefined) {
    a = m[4].endsWith("%") ? parseFloat(m[4]) / 100 : parseFloat(m[4]);
  }
  return { r: Number(m[1]), g: Number(m[2]), b: Number(m[3]), a: Number.isFinite(a) ? a : 1 };
}
function compositeOver(fg, bg) {
  const a = fg.a;
  return {
    r: fg.r * a + bg.r * (1 - a),
    g: fg.g * a + bg.g * (1 - a),
    b: fg.b * a + bg.b * (1 - a),
    a: 1,
  };
}
function effectiveBackground(el) {
  const stack = [];
  let cur = el;
  while (cur && cur.nodeType === 1) {
    const bg = parseRgbaStr(getComputedStyle(cur).backgroundColor);
    if (bg && bg.a > 0) stack.push(bg);
    cur = cur.parentElement;
  }
  const rootBg = parseRgbaStr(getComputedStyle(document.documentElement).backgroundColor) || { r: 255, g: 255, b: 255, a: 1 };
  let acc = { r: rootBg.r, g: rootBg.g, b: rootBg.b, a: 1 };
  for (let i = stack.length - 1; i >= 0; i -= 1) {
    acc = compositeOver(stack[i], acc);
  }
  return acc;
}
function relLum(c) {
  const chans = [c.r, c.g, c.b].map((v) => {
    const s = Math.max(0, Math.min(255, v)) / 255;
    return s <= 0.04045 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  });
  return 0.2126 * chans[0] + 0.7152 * chans[1] + 0.0722 * chans[2];
}
function measureContrast(selectorList) {
  const results = [];
  for (const sel of selectorList) {
    const el = document.querySelector(sel);
    if (!el) continue;
    const cs = getComputedStyle(el);
    const fgRaw = parseRgbaStr(cs.color);
    if (!fgRaw) continue;
    const bg = effectiveBackground(el);
    const fg = fgRaw.a < 1 ? compositeOver(fgRaw, bg) : fgRaw;
    const l1 = relLum(fg);
    const l2 = relLum(bg);
    const ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
    results.push({ selector: sel, ratio: Number(ratio.toFixed(2)), fg: cs.color, bg: "rgb(" + Math.round(bg.r) + "," + Math.round(bg.g) + "," + Math.round(bg.b) + ")" });
  }
  return results;
}
`;

// ============================================================================
// 2. Real Headless Chromium E2E: Microscope Live Traces + Lineage Drawer
//    + Performance Auto-Tuner + SQLite WAL Health Badge
// ============================================================================

function createLegacyMockServer(stateConfig) {
  const requests = [];
  const server = http.createServer((req, res) => {
    const parsed = new URL(req.url || "/", "http://127.0.0.1");
    const pathname = decodeURIComponent(parsed.pathname);
    let body = "";
    req.on("data", (chunk) => { body += chunk; });
    req.on("end", () => {
      requests.push({ method: req.method, pathname, search: parsed.search, body });
      const sendJson = (obj, status = 200) => {
        res.writeHead(status, { "Content-Type": "application/json; charset=utf-8" });
        res.end(JSON.stringify(obj));
      };

      if (pathname === "/api/plugin/page/bridge-sdk.js") {
        res.writeHead(200, { "Content-Type": "application/javascript; charset=utf-8" });
        res.end("/* stub */");
        return;
      }

      const prefix = "/api/plug/astrbot_plugin_memory_companion/page";
      if (pathname.startsWith(prefix)) {
        const route = pathname.slice(prefix.length);
        if (route === "/ui/csrf") {
          return sendJson({ success: true, token: "csrf_panel_tok", expires_in: 900 });
        }
        if (route === "/ui-preferences") {
          return sendJson({ success: true, palette: "", dark_mode: stateConfig.theme === "dark", dark_mode_saved: true, density: "comfortable" });
        }
        if (route === "/stats" || route === "/overview") {
          return sendJson({ success: true, total_memories: 248, identities: 12, by_owner_bot: { bot_main: 248 }, wal_health: stateConfig.walHealth });
        }
        if (route === "/bots") {
          return sendJson({ success: true, bots: [{ id: "bot_main", name: "主号", count: 248 }], persona: "default" });
        }
        if (route === "/buckets") {
          return sendJson({ success: true, buckets: [] });
        }
        if (route === "/memories") {
          return sendJson({
            success: true,
            has_more: false,
            memories: [
              {
                id: "mem_lin_root",
                memory_type: "core_memory",
                content: "现在改喝浅烘埃塞手冲咖啡，不喜欢太苦的深烘",
                scope: "private",
                visibility: "private_pair",
                lifecycle: "stable_memory",
                importance: 0.92,
                updated_at: "2026-12-26T18:00:00Z",
              },
              {
                id: "mem_conv_sum_1",
                memory_type: "conversation_summary",
                content: "周末聊到咖啡豆烘焙度与手冲器具选择",
                scope: "private",
                visibility: "private_pair",
                lifecycle: "stable_memory",
                importance: 0.78,
                updated_at: "2026-12-26T17:30:00Z",
              },
              {
                id: "mem_self_act_1",
                memory_type: "self_action",
                content: "推荐了附近几家主打浅烘耶加雪菲的精品咖啡馆",
                scope: "private",
                visibility: "private_pair",
                lifecycle: "raw_event",
                importance: 0.65,
                updated_at: "2026-12-26T17:45:00Z",
              },
            ],
          });
        }
        if (route === "/memory") {
          const mid = parsed.searchParams.get("id") || "mem_lin_root";
          return sendJson({
            success: true,
            memory: {
              id: mid,
              memory_type: "core_memory",
              content: "现在改喝浅烘埃塞手冲咖啡，不喜欢太苦的深烘",
              scope: "private",
              visibility: "private_pair",
              lifecycle: "stable_memory",
              importance: 0.92,
              confidence: 0.95,
              salience: 0.88,
            },
          });
        }
        if (route === "/recall-traces") {
          return sendJson({
            success: true,
            count: 2,
            traces: [
              {
                trace_id: "trc_live_01",
                kind: "auto_recall",
                session_id: "qq:FriendMessage:u1001",
                scope: "private",
                query_sha256: "a91f02b4c8d1e2f3",
                query_preview: "周末要不要去上次那家手冲咖啡店",
                created_at: "2026-12-26T20:50:12Z",
                selected_count: 2,
                blocked_count: 5,
                selected_ids: ["mem_lin_root", "mem_lin_prev"],
                total_ms: 21.4,
                stage_timings_ms: { embed_ms: 4.1, vector_ms: 5.8, fts_ms: 2.3, graph_ms: 3.4, rrf_ms: 1.2, budget_ms: 1.6, total_ms: 21.4 },
                stages: [
                  { id: "embedding", label_zh: "Embedding 语义编码", duration_ms: 4.1, candidates_in: 1, candidates_out: 1, detail_zh: "将本句转为 1024 维语义向量" },
                  { id: "sq8_rerank", label_zh: "SQ8 粗筛 → Top-64 精确重排", duration_ms: 5.8, candidates_in: 14640, candidates_out: 64, detail_zh: "8-bit 粗筛 14,640 条向量后浮点精确重排前 64 条" },
                  { id: "fts", label_zh: "FTS5 全文检索", duration_ms: 2.3, candidates_in: 248, candidates_out: 18, detail_zh: "命中关键词「手冲」「咖啡」" },
                  { id: "graph_ppr", label_zh: "图谱 PPR 扩散", duration_ms: 3.4, candidates_in: 18, candidates_out: 12, detail_zh: "围绕咖啡偏好话题展开 1 跳关联" },
                  { id: "rrf", label_zh: "RRF 多路融合", duration_ms: 1.2, candidates_in: 76, candidates_out: 10, detail_zh: "融合向量、全文与图谱三路排名" },
                  { id: "gate", label_zh: "门控与预算过滤", duration_ms: 1.6, candidates_in: 10, candidates_out: 2, detail_zh: "通过 EVT 相关性门槛并保留 2 条高置信记忆" },
                ],
                sq8: { active: true, mode: "sq8_rerank", total_vectors: 14640, coarse_candidates: 64, exact_reranked: 64 },
                evt_gate: { allow: true, reason: "high_relevance" },
                selected_items: [
                  { id: "mem_lin_root", memory_type: "core_memory", content_preview: "现在改喝浅烘埃塞手冲咖啡，不喜欢太苦的深烘", score: 0.94 },
                  { id: "mem_lin_prev", memory_type: "stable_fact", content_preview: "去年常去街角那家手冲馆点耶加雪菲", score: 0.81 },
                ],
              },
              {
                trace_id: "trc_live_02",
                kind: "tool_recall",
                session_id: "qq:GroupMessage:g2002",
                scope: "group",
                query_sha256: "b72e99a100ff2312",
                query_preview: "群里上次说好的周末桌游时间",
                created_at: "2026-12-26T20:42:05Z",
                selected_count: 1,
                blocked_count: 2,
                selected_ids: ["mem_lin_prev"],
                total_ms: 11.2,
                stage_timings_ms: { fts_ms: 3.1, vector_ms: 6.4, budget_ms: 1.7, total_ms: 11.2 },
                selected_items: [
                  { id: "mem_lin_prev", memory_type: "event", content_preview: "周六下午两点在老地方开桌游局", score: 0.88 },
                ],
              },
            ],
          });
        }
        if (route === "/memory/lineage") {
          const mid = parsed.searchParams.get("id") || "mem_lin_root";
          if (mid === "mem_lin_prev") {
            return sendJson({
              success: true,
              ok: true,
              memory: {
                id: "mem_lin_prev",
                memory_type: "stable_fact",
                content_preview: "早先习惯喝深烘美式和拿铁",
                lifecycle: "stable_memory",
                validity_status: "superseded",
                occurred_at: "2026-06-15T10:00:00Z",
              },
              source_events: [
                { id: "ev_old_1", event_type: "private_message", subject_id: "小陈", content_preview: "以前上班每天早上都要一杯深烘美式提神", occurred_at: "2026-06-15T09:50:00Z" },
              ],
              episodes: [],
              assertions: [],
              consolidated_from: [],
              supersedes_chain: [],
              superseded_by_chain: [
                { id: "mem_lin_root", memory_type: "core_memory", content_preview: "现在改喝浅烘埃塞手冲咖啡，不喜欢太苦的深烘", validity_status: "active", occurred_at: "2026-12-20T14:20:00Z" },
              ],
              portrait_links: [],
              knowledge_graph_edges: [],
              recent_injection_citations: [],
              version_history: [],
            });
          }
          return sendJson({
            success: true,
            ok: true,
            memory: {
              id: mid,
              memory_type: "core_memory",
              content_preview: "现在改喝浅烘埃塞手冲咖啡，不喜欢太苦的深烘",
              lifecycle: "stable_memory",
              validity_status: "active",
              occurred_at: "2026-12-20T14:20:00Z",
            },
            source_events: [
              { id: "ev_001", event_type: "private_message", subject_id: "小陈", content_preview: "最近彻底爱上浅烘埃塞手冲了，深烘现在觉得太苦", occurred_at: "2026-12-20T14:15:00Z" },
            ],
            episodes: [
              { id: "ep_001", title: "周末咖啡馆口味变化", summary: "聊到最近咖啡口味转向果酸花香的浅烘手冲", start_at: "2026-12-20T14:00:00Z", end_at: "2026-12-20T14:30:00Z", memory_count: 3 },
            ],
            assertions: [
              { id: "asrt_001", dimension: "饮食偏好", claim: "偏爱浅烘埃塞手冲，排斥苦味过重的深烘", status: "active", valid_to: "", expired: false },
            ],
            consolidated_from: [
              { id: "mem_lin_prev", memory_type: "stable_fact", content_preview: "早先习惯喝深烘美式和拿铁", validity_status: "superseded", occurred_at: "2026-06-15T10:00:00Z" },
            ],
            supersedes_chain: [
              { id: "mem_lin_prev", memory_type: "stable_fact", content_preview: "早先习惯喝深烘美式和拿铁", validity_status: "superseded", occurred_at: "2026-06-15T10:00:00Z" },
            ],
            superseded_by_chain: [],
            portrait_links: [
              { user_id: "u1001", display_name: "小陈", dimension: "个人偏好", claim: "喜欢浅烘花香调手冲咖啡" },
            ],
            knowledge_graph_edges: [
              { source: "小陈", relation: "偏爱", target: "浅烘手冲咖啡", confidence: 0.94 },
            ],
            recent_injection_citations: [
              { log_id: "inj_1", session_id: "qq:FriendMessage:u1001", scope: "private", created_at: "2026-12-26T20:50:12Z", query_preview: "周末要不要去上次那家手冲咖啡店" },
            ],
            version_history: [
              { version: 1, source: "initial" },
              { version: 2, source: "consolidator" },
            ],
          });
        }
        if (route === "/performance/tuning") {
          return sendJson({
            success: true,
            tuning: {
              profile: "balanced",
              profile_label: "均衡推荐",
              effective_tier: "balanced",
              effective_tier_label: "均衡推荐",
              override_count: 0,
              hardware: {
                effective_memory_mb: 16384,
                cpu_count: 8,
                memory_source: "windows",
                recommended_tier: "balanced",
                recommendation_reason: "16 GiB 可用内存 · 8 核处理器，推荐使用均衡或高性能档位。",
              },
              wal_health: stateConfig.walHealth,
              db_summary: {
                grand_total_bytes: 18 * 1024 * 1024,
                primary_db_bytes: 14 * 1024 * 1024,
                wal_bytes: 2 * 1024 * 1024,
                scoped_total_bytes: 2 * 1024 * 1024,
                wal_health: stateConfig.walHealth,
              },
              tiers: [
                { id: "auto", label: "智能自动", badge: "默认推荐", tagline: "自动识别机器与容器内存，按需分配缓存", target_scene: "省心默认", highlights: ["自动感知限额", "防溢出限幅"] },
                { id: "eco", label: "省资源", badge: "1–2G 云服", tagline: "压低内存占用，杜绝低配机器卡死", target_scene: "轻量云服", highlights: ["半精度省 75%", "低常驻内存"] },
                { id: "balanced", label: "均衡推荐", badge: "4–8G 主机", tagline: "速度、内存占用与稳定性三者兼顾", target_scene: "常规主机", highlights: ["SQ8 自动", "6 路读池"] },
                { id: "turbo", label: "高性能", badge: "16G+ 大库", tagline: "充分释放缓存、并发与大库检索吞吐", target_scene: "大库多群", highlights: ["2GB mmap", "12 路读池"] },
                { id: "compat", label: "慢盘 / 稳妥兼容", badge: "机械盘 / 弱网", tagline: "减少磁盘突刺并放宽等待预算", target_scene: "NAS / 弱网", highlights: ["严格落盘", "5 秒预算"] },
              ],
              groups: [],
              params: [],
              clamped_fields: [],
              overrides: {},
            },
          });
        }
        if (route === "/acl/matrix") {
          return sendJson({
            success: true,
            scope_control: {
              private_capture_enabled: true,
              group_capture_enabled: true,
              private_recall_enabled: true,
              group_recall_enabled: true,
              private_topology_enabled: true,
              group_topology_enabled: true,
              cross_window_recent_continuity_enabled: true,
              cross_window_group_to_private_enabled: true,
              cross_window_group_to_group_enabled: false,
              cross_window_recent_minutes: 30,
              trusted_group_recent_private_mode: "off",
              trusted_group_recent_private_owner_only: true,
              trusted_group_recent_private_redact: true,
            },
            visibility_defaults: {
              enable_acl_rules: true,
              allow_group_public_in_private: true,
              allow_self_timeline_everywhere: true,
              hide_pending_review: true,
              protected_by_config_file: true,
            },
            windows: [
              { scope: "group", id: "200001", display_name: "测试主群", target_name: "测试主群", window_category: "group", is_system: false, memory_count: 120 },
              { scope: "private", id: "100001", display_name: "测试用户甲", target_name: "测试用户甲", window_category: "private", is_system: false, memory_count: 80 },
            ],
            rules: [],
            policies: [],
            effective_pairs: [],
            diagnostics: { redundant_rule_ids: [], open_group_warnings: [], real_pair_stats: { total_directed_pairs: 2, effective_allowed_pairs: 1, explicit_allow_pairs: 0, implicit_allow_pairs: 1, explicit_deny_pairs: 0, implicit_deny_pairs: 1 } },
          });
        }
        if (route === "/performance/auto-tune") {
          if (stateConfig.tunerUnavailable) {
            return sendJson({ success: false, error: "not_found" }, 404);
          }
          if (req.method === "GET") {
            return sendJson({
              success: true,
              tuner: {
                available: true,
                running: false,
                can_rollback: Boolean(stateConfig.applied),
                active_preset: "standard",
                max_degradation_pct: 1.0,
                last_run: null,
                applied_snapshot: null,
              },
            });
          }
          const payload = JSON.parse(body || "{}");
          if (payload.action === "probe") {
            if (stateConfig.tunerVeto) {
              return sendJson({
                success: true,
                tuner: {
                  available: true,
                  run_id: "run_veto_01",
                  mode: payload.mode || "standard",
                  created_at: "2026-12-26T21:10:00Z",
                  before: { recall_at_5: 0.862, mrr: 0.795, quality_score: 0.841, p95_latency_ms: 42.5, sq8_mode: "off" },
                  after: { recall_at_5: 0.841, mrr: 0.778, quality_score: 0.822, p95_latency_ms: 24.0, sq8_mode: "sq8_rerank" },
                  delta: { recall_at_5_pct: -2.1, mrr_pct: -1.7, quality_pct: -1.9, latency_ms: -18.5, latency_pct: -43.5 },
                  sq8_status: { mode: "sq8_rerank", active: true, coarse_top_k: 32, label_zh: "SQ8 粗筛 Top-32（探测）" },
                  vetoed: true,
                  rolled_back: true,
                  applied: false,
                  can_apply: false,
                  can_rollback: false,
                  veto_reason: "quality_degradation_exceeded_1pct",
                  reason_zh: "质量退化超过 1% · 已自动拦截回滚（召回质量 -1.9% 触发安全红线）",
                  rollback_snapshot: null,
                },
              });
            }
            return sendJson({
              success: true,
              tuner: {
                available: true,
                run_id: "run_pass_01",
                mode: payload.mode || "standard",
                created_at: "2026-12-26T21:12:00Z",
                before: { recall_at_5: 0.842, mrr: 0.781, quality_score: 0.825, p95_latency_ms: 48.2, sq8_mode: "off" },
                after: { recall_at_5: 0.851, mrr: 0.788, quality_score: 0.833, p95_latency_ms: 27.4, sq8_mode: "sq8_rerank" },
                delta: { recall_at_5_pct: 0.9, mrr_pct: 0.7, quality_pct: 0.8, latency_ms: -20.8, latency_pct: -43.2 },
                sq8_status: { mode: "sq8_rerank", active: true, coarse_top_k: 64, label_zh: "SQ8 粗筛 → Top-64 精确重排" },
                vetoed: false,
                rolled_back: false,
                applied: false,
                can_apply: true,
                can_rollback: false,
                veto_reason: "",
                reason_zh: "召回质量提升 +0.8%，P95 延迟降低 43.2%，通过 1% 防退化护栏，可一键应用。",
                rollback_snapshot: { sq8_mode: "off" },
              },
            });
          }
          if (payload.action === "apply") {
            stateConfig.applied = true;
            return sendJson({
              success: true,
              tuner: {
                available: true,
                run_id: payload.run_id || "run_pass_01",
                mode: payload.mode || "standard",
                before: { recall_at_5: 0.842, mrr: 0.781, quality_score: 0.825, p95_latency_ms: 48.2, sq8_mode: "off" },
                after: { recall_at_5: 0.851, mrr: 0.788, quality_score: 0.833, p95_latency_ms: 27.4, sq8_mode: "sq8_rerank" },
                delta: { recall_at_5_pct: 0.9, mrr_pct: 0.7, quality_pct: 0.8, latency_ms: -20.8, latency_pct: -43.2 },
                sq8_status: { mode: "sq8_rerank", active: true, coarse_top_k: 64, label_zh: "SQ8 粗筛 → Top-64 精确重排" },
                vetoed: false,
                rolled_back: false,
                applied: true,
                can_apply: false,
                can_rollback: true,
                veto_reason: "",
                reason_zh: "优化配置已安全写入并立即热生效，随时可一键回滚。",
              },
            });
          }
          if (payload.action === "rollback") {
            stateConfig.applied = false;
            return sendJson({
              success: true,
              tuner: {
                available: true,
                run_id: payload.run_id || "run_pass_01",
                mode: payload.mode || "standard",
                before: { recall_at_5: 0.842, mrr: 0.781, quality_score: 0.825, p95_latency_ms: 48.2, sq8_mode: "off" },
                after: { recall_at_5: 0.842, mrr: 0.781, quality_score: 0.825, p95_latency_ms: 48.2, sq8_mode: "off" },
                delta: { recall_at_5_pct: 0.0, mrr_pct: 0.0, quality_pct: 0.0, latency_ms: 0.0, latency_pct: 0.0 },
                sq8_status: { mode: "off", active: false, coarse_top_k: 0, label_zh: "已恢复全精度浮点直算" },
                vetoed: false,
                rolled_back: true,
                applied: false,
                can_apply: true,
                can_rollback: false,
                veto_reason: "",
                reason_zh: "已一键回滚至调优前参数快照并热恢复。",
              },
            });
          }
          return sendJson({ success: true });
        }
        return sendJson({ success: true, data: {} });
      }

      const target = path.resolve(PANEL_DIR, pathname.replace(/^\/+/, ""));
      if (!target.startsWith(PANEL_DIR) || !fs.existsSync(target) || fs.statSync(target).isDirectory()) {
        res.writeHead(404);
        res.end("not found");
        return;
      }
      res.writeHead(200, { "Content-Type": MIME[path.extname(target).toLowerCase()] || "application/octet-stream" });
      fs.createReadStream(target).pipe(res);
    });
  });
  return { server, requests };
}

test("Chromium E2E: Microscope Live Recall-Trace Waterfall & Lineage Drawer across Desktop (1440x900) + Mobile (390x844) × Light & Dark with WCAG AA", { skip: !playwright, timeout: 60000 }, async () => {
  const cfg = {
    theme: "light",
    walHealth: { wal_mode: true, journal_mode: "WAL", healthy: true, filesystem: "NTFS", probe_ms: 1.4, label_zh: "WAL 高速并发模式", detail_zh: "已通过并发写入校验" },
  };
  const { server } = createLegacyMockServer(cfg);
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  let browser;
  try {
    browser = await playwright.chromium.launch({ headless: true });

    for (const theme of ["light", "dark"]) {
      cfg.theme = theme;
      const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
      const page = await context.newPage();
      const pageErrors = [];
      page.on("pageerror", (e) => pageErrors.push(e.message));
      await page.addInitScript(() => {
        try { sessionStorage.setItem("memory_companion_intro_shown", "1"); } catch (_) {}
      });

      page.on("console", (msg) => { if (msg.type() === "error") pageErrors.push("console.error: " + msg.text()); });
      await page.goto(`${baseUrl}/legacy.html?mode=standard&view=microscope&theme=${theme}`, { waitUntil: "domcontentloaded" });
      await page.waitForSelector('#microLiveTraceList [data-trace-id="trc_live_01"]', { timeout: 10000 });

      // Verify live recall-trace card & IDs exist EXACTLY ONCE (zero duplicate DOM)
      const dupAudit = await page.evaluate(() => ({
        cards: document.querySelectorAll("#microLiveTracesCard").length,
        lists: document.querySelectorAll("#microLiveTraceList").length,
        refreshBtns: document.querySelectorAll("#microRefreshTracesBtn").length,
      }));
      assert.deepEqual(dupAudit, { cards: 1, lists: 1, refreshBtns: 1 }, "Live recall-trace card & IDs must exist exactly once");

      // Verify live recall-trace waterfall stages, SQ8 strip, candidate->kept counts, tabular-nums
      const traceAudit = await page.evaluate(() => {
        const card = document.getElementById("microLiveTracesCard");
        const stageRows = Array.from(card.querySelectorAll(".micro-lt-stage-row"));
        const labels = stageRows.map((r) => r.querySelector(".micro-lt-stage-label")?.textContent || "");
        const flows = Array.from(card.querySelectorAll(".micro-lt-flow")).map((el) => el.textContent || "");
        const latStyle = getComputedStyle(card.querySelector(".micro-trace-latency")).fontVariantNumeric;
        const overflow = Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth);
        return {
          stageCount: stageRows.length,
          labels,
          flows,
          latStyle,
          sq8Text: card.querySelector(".micro-lt-sq8-strip")?.textContent || "",
          overflow,
        };
      });
      assert.ok(traceAudit.stageCount >= 6, `Expected >=6 waterfall stages, got ${traceAudit.stageCount}`);
      assert.ok(traceAudit.labels.some((l) => l.includes("SQ8")), "must display SQ8 coarse -> exact rerank stage");
      assert.ok(traceAudit.labels.some((l) => l.includes("FTS5")), "must display FTS5 stage");
      assert.ok(traceAudit.labels.some((l) => l.includes("PPR")), "must display Graph PPR stage");
      assert.ok(traceAudit.labels.some((l) => l.includes("RRF")), "must display RRF fusion stage");
      assert.ok(traceAudit.flows.some((f) => f.includes("14,640") && f.includes("64")), "must show candidate -> kept counts");
      assert.ok(traceAudit.latStyle.includes("tabular-nums"), "latencies must use tabular-nums");
      assert.ok(traceAudit.sq8Text.includes("零精度损失"), "must show SQ8 precision summary");
      assert.equal(traceAudit.overflow, 0, `Microscope desktop (${theme}) must have 0px horizontal overflow`);

      // Test kind filter pill switching
      await page.click('[data-trace-filter="tool_recall"]');
      const toolOnlyCount = await page.locator('#microLiveTraceList .micro-trace-item').count();
      assert.equal(toolOnlyCount, 1, "tool_recall filter should show only tool_recall trace");
      await page.click('[data-trace-filter="all"]');
      assert.equal(await page.locator('#microLiveTraceList .micro-trace-item').count(), 2);
      await page.click("#microRefreshTracesBtn");
      await page.waitForSelector('#microLiveTraceList [data-trace-id="trc_live_01"]', { timeout: 8000 });
      const postRefreshDup = await page.evaluate(() => ({
        cards: document.querySelectorAll("#microLiveTracesCard").length,
        lists: document.querySelectorAll("#microLiveTraceList").length,
        refreshBtns: document.querySelectorAll("#microRefreshTracesBtn").length,
      }));
      assert.deepEqual(postRefreshDup, { cards: 1, lists: 1, refreshBtns: 1 }, "Refresh must preserve exactly one live-trace card");

      // WCAG AA contrast check on Live Recall-Trace Waterfall
      const traceContrasts = await page.evaluate(`(() => { ${BROWSER_CONTRAST_HELPER} return measureContrast([
        ".micro-trace-query",
        ".micro-trace-latency",
        ".micro-trace-sq8-pill",
        ".micro-lt-sq8-strip",
        ".micro-lt-stage-label",
        ".micro-lt-stage-ms",
        ".micro-lt-stage-explain",
        ".micro-lt-mem-text",
        ".micro-lt-mem-cue"
      ]); })()`);
      for (const item of traceContrasts) {
        assert.ok(item.ratio >= 4.5, `[${theme}] Microscope ${item.selector} contrast ${item.ratio} < 4.5 (${item.fg} on ${item.bg})`);
      }

      // Click recalled memory item -> Lineage Drawer glides open with all 5 layers
      await page.click('#microLiveTraceList [data-lineage-memory="mem_lin_root"]');
      await page.waitForSelector('#drawer.is-open.is-lineage-drawer #memoryLineageView', { timeout: 8000 });
      const lineageAudit = await page.evaluate(() => {
        const view = document.getElementById("memoryLineageView");
        const closeRect = document.getElementById("drawerClose").getBoundingClientRect();
        return {
          text: view.textContent || "",
          stages: Array.from(view.querySelectorAll("[data-lineage-stage]")).map((el) => el.dataset.lineageStage),
          closeW: Math.round(closeRect.width),
          closeH: Math.round(closeRect.height),
        };
      });
      assert.deepEqual(lineageAudit.stages, ["raw", "extracted", "evolution", "portrait", "citations"]);
      assert.ok(lineageAudit.text.includes("原始对话片段"));
      assert.ok(lineageAudit.text.includes("周末咖啡馆口味变化"), "must render Episode");
      assert.ok(lineageAudit.text.includes("偏爱浅烘埃塞手冲"), "must render Assertion");
      assert.ok(lineageAudit.text.includes("早先习惯喝深烘美式"), "must render supersedes/merged chain");
      assert.ok(lineageAudit.text.includes("喜欢浅烘花香调手冲咖啡"), "must render portrait link");
      assert.ok(lineageAudit.closeW >= 44 && lineageAudit.closeH >= 44, `Lineage close button must be >=44x44, got ${lineageAudit.closeW}x${lineageAudit.closeH}`);

      // WCAG AA contrast check inside Lineage Drawer
      const lineageContrasts = await page.evaluate(`(() => { ${BROWSER_CONTRAST_HELPER} return measureContrast([
        ".lineage-stage-head h4",
        ".lineage-stage-head p",
        ".lineage-raw-text",
        ".lineage-node.is-current .lineage-node-text",
        ".lineage-role-tag.is-current",
        ".lineage-node-cue",
        ".lineage-kg-rel",
        ".lineage-portrait-who"
      ]); })()`);
      for (const item of lineageContrasts) {
        assert.ok(item.ratio >= 4.5, `[${theme}] Lineage Drawer ${item.selector} contrast ${item.ratio} < 4.5 (${item.fg} on ${item.bg})`);
      }

      // Traverse to ancestor node and navigate back
      await page.click('[data-lineage-jump="mem_lin_prev"]');
      await page.waitForSelector('#memoryLineageView[data-lineage-id="mem_lin_prev"]', { timeout: 8000 });
      await page.waitForSelector("#lineageBackBtn", { timeout: 5000 });
      await page.click("#lineageBackBtn");
      await page.waitForSelector('#memoryLineageView[data-lineage-id="mem_lin_root"]', { timeout: 8000 });

      // Escape closes Lineage Drawer cleanly
      await page.keyboard.press("Escape");
      await page.waitForFunction(() => !document.getElementById("drawer").classList.contains("is-open"), null, { timeout: 5000 });

      // Also open Lineage Drawer from Memory List (inspect) and close via scrim backdrop
      await page.goto(`${baseUrl}/legacy.html?mode=standard&view=inspect&theme=${theme}`, { waitUntil: "domcontentloaded" });
      await page.waitForSelector('#inspectList [data-lineage-memory="mem_lin_root"]', { timeout: 8000 });
      const inspectTypeLabels = await page.evaluate(() => {
        const list = document.getElementById("inspectList");
        return list ? list.textContent || "" : "";
      });
      assert.ok(inspectTypeLabels.includes("对话摘要 · 私聊"), `[${theme}] inspect list must localize conversation_summary as 对话摘要 · 私聊`);
      assert.ok(inspectTypeLabels.includes("自主行为 · 私聊"), `[${theme}] inspect list must localize self_action as 自主行为 · 私聊`);
      assert.ok(!inspectTypeLabels.includes("conversation_summary"), `[${theme}] inspect list must not render raw conversation_summary enum`);
      assert.ok(!inspectTypeLabels.includes("self_action"), `[${theme}] inspect list must not render raw self_action enum`);
      await page.click('#inspectList [data-lineage-memory="mem_lin_root"]');
      await page.waitForSelector('#drawer.is-open.is-lineage-drawer #memoryLineageView', { timeout: 8000 });
      await page.click("#scrim", { position: { x: 40, y: 40 } });
      await page.waitForFunction(() => !document.getElementById("drawer").classList.contains("is-open"), null, { timeout: 5000 });

      assert.deepEqual(pageErrors, [], `Zero pageerror expected on desktop (${theme})`);
      await context.close();
    }

    // Mobile 390x844 bottom sheet + >=44px touch targets + 0px horizontal overflow
    const mobCtx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });
    const mobPage = await mobCtx.newPage();
    const mobErrors = [];
    mobPage.on("pageerror", (e) => mobErrors.push(e.message));
    await mobPage.addInitScript(() => {
      try { sessionStorage.setItem("memory_companion_intro_shown", "1"); } catch (_) {}
    });
    mobPage.on("console", (msg) => { if (msg.type() === "error") mobErrors.push("console.error: " + msg.text()); });
    await mobPage.goto(`${baseUrl}/legacy.html?mode=standard&view=microscope&theme=light`, { waitUntil: "domcontentloaded" });
    await mobPage.waitForSelector('#microLiveTraceList [data-lineage-memory="mem_lin_root"]', { timeout: 10000 });

    const mobMetrics = await mobPage.evaluate(() => {
      const overflow = Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth);
      const targets = [
        "#microRefreshTracesBtn",
        '[data-trace-filter="all"]',
        '#microLiveTraceList [data-lineage-memory="mem_lin_root"]',
      ].map((sel) => {
        const el = document.querySelector(sel);
        const r = el.getBoundingClientRect();
        return { sel, h: Math.round(r.height) };
      });
      return { overflow, targets };
    });
    assert.equal(mobMetrics.overflow, 0, "Mobile Microscope must have 0px horizontal overflow");
    for (const t of mobMetrics.targets) {
      assert.ok(t.h >= 44, `Mobile target ${t.sel} height ${t.h}px < 44px`);
    }

    await mobPage.click('#microLiveTraceList [data-lineage-memory="mem_lin_root"]');
    await mobPage.waitForSelector('#drawer.is-open.is-lineage-drawer #memoryLineageView', { timeout: 8000 });
    await mobPage.waitForTimeout(350);
    const sheetAudit = await mobPage.evaluate(() => {
      const drawer = document.getElementById("drawer");
      const r = drawer.getBoundingClientRect();
      const closeR = document.getElementById("drawerClose").getBoundingClientRect();
      return {
        top: Math.round(r.top),
        bottom: Math.round(r.bottom),
        width: Math.round(r.width),
        closeW: Math.round(closeR.width),
        closeH: Math.round(closeR.height),
        overflow: Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth),
      };
    });
    assert.ok(sheetAudit.top >= 80 && sheetAudit.bottom >= 838 && sheetAudit.width >= 388, `Mobile Lineage Drawer must render as bottom sheet, got ${JSON.stringify(sheetAudit)}`);
    assert.ok(sheetAudit.closeW >= 44 && sheetAudit.closeH >= 44, "Mobile Lineage Drawer close must be >=44x44px");
    assert.equal(sheetAudit.overflow, 0, "Mobile Lineage Drawer must have 0px horizontal overflow");

    // Closing mobile Lineage sheet must keep .is-lineage-drawer during exit transition (no premature corner squaring) and strip it after transitionend
    const exitAudit = await mobPage.evaluate(() => {
      document.getElementById("drawerClose").click();
      const drawer = document.getElementById("drawer");
      return {
        isOpenImmediate: drawer.classList.contains("is-open"),
        keepsLineageDuringExit: drawer.classList.contains("is-lineage-drawer"),
      };
    });
    assert.equal(exitAudit.isOpenImmediate, false, "drawerClose must remove is-open immediately");
    assert.equal(exitAudit.keepsLineageDuringExit, true, "drawerClose must preserve is-lineage-drawer until exit transition completes");
    await mobPage.waitForFunction(() => !document.getElementById("drawer").classList.contains("is-lineage-drawer"), null, { timeout: 2000 });
    assert.deepEqual(mobErrors, []);
    await mobCtx.close();
  } finally {
    if (browser) await browser.close();
    await new Promise((resolve) => server.close(resolve));
  }
});

test("Chromium E2E: Performance Auto-Tuner (Pass/Apply/Rollback, >1% Veto, 404 Fallback) & SQLite WAL/DELETE Badges in Light/Dark & Mobile", { skip: !playwright, timeout: 60000 }, async () => {
  const cfg = {
    theme: "light",
    applied: false,
    tunerVeto: false,
    tunerUnavailable: false,
    walHealth: {
      wal_mode: true,
      journal_mode: "WAL",
      healthy: true,
      filesystem: "NTFS",
      probe_ms: 1.3,
      label_zh: "WAL 高速并发模式",
      detail_zh: "本地磁盘已通过 WAL 并发安全探测",
    },
  };
  const { server } = createLegacyMockServer(cfg);
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  let browser;
  try {
    browser = await playwright.chromium.launch({ headless: true });

    // A) Pass -> Apply -> Rollback + WAL Healthy in BOTH Light & Dark
    for (const theme of ["light", "dark"]) {
      cfg.theme = theme;
      cfg.applied = false;
      cfg.tunerVeto = false;
      cfg.tunerUnavailable = false;
      const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
      const page = await ctx.newPage();
      const pageErrors = [];
      page.on("pageerror", (e) => pageErrors.push(e.message));
      await page.addInitScript(() => {
        try { sessionStorage.setItem("memory_companion_intro_shown", "1"); } catch (_) {}
      });

      await page.goto(`${baseUrl}/legacy.html?mode=standard&view=performance&theme=${theme}`, { waitUntil: "domcontentloaded" });
      await page.waitForSelector("#perfWalHealthBadge", { timeout: 8000 });
      await page.waitForSelector("#perfAutoTuneRunBtn", { timeout: 8000 });

      const walInfo = await page.evaluate(() => {
        const b = document.getElementById("perfWalHealthBadge");
        return { text: b.textContent || "", mode: b.dataset.walMode, overflow: Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth) };
      });
      assert.ok(walInfo.text.includes("WAL 高速并发模式"));
      assert.equal(walInfo.mode, "wal");
      assert.equal(walInfo.overflow, 0);

      // Click probe -> verify before/after pills + apply -> rollback
      await page.click('[data-tuner-mode="deep"]');
      await page.click("#perfAutoTuneRunBtn");
      await page.waitForSelector('#perfAutoTunerResult[data-tuner-state="ready"]', { timeout: 8000 });

      const probeAudit = await page.evaluate(() => {
        const res = document.getElementById("perfAutoTunerResult");
        return {
          text: res.textContent || "",
          hasApply: Boolean(document.getElementById("perfAutoTuneApplyBtn")),
        };
      });
      assert.ok(probeAudit.text.includes("+0.8%"), "must show quality delta");
      assert.ok(probeAudit.text.includes("-43.2%"), "must show latency delta");
      assert.ok(probeAudit.text.includes("SQ8 粗筛 → Top-64 精确重排"), "must show SQ8 status");
      assert.equal(probeAudit.hasApply, true);

      // WCAG AA contrast check on WAL badge + Auto-Tuner card
      const contrasts = await page.evaluate(`(() => { ${BROWSER_CONTRAST_HELPER} return measureContrast([
        "#perfWalHealthBadge",
        "#perfAutoTuneRunBtn",
        ".perf-tuner-verdict-badge",
        ".perf-tuner-verdict p",
        '[data-tuner-metric="quality"] .perf-tuner-delta',
        '[data-tuner-metric="latency"] .perf-tuner-delta',
        '[data-tuner-metric="sq8"] .perf-tuner-sq8-state',
        "#perfAutoTuneApplyBtn"
      ]); })()`);
      for (const item of contrasts) {
        assert.ok(item.ratio >= 4.5, `[${theme}] Perf ${item.selector} contrast ${item.ratio} < 4.5 (${item.fg} on ${item.bg})`);
      }

      // Apply -> Rollback
      await page.click("#perfAutoTuneApplyBtn");
      await page.waitForSelector('#perfAutoTunerResult[data-tuner-state="applied"]', { timeout: 8000 });
      await page.waitForSelector("#perfAutoTuneRollbackBtn", { timeout: 5000 });
      await page.click("#perfAutoTuneRollbackBtn");
      await page.waitForFunction(
        () => (document.getElementById("perfAutoTunerResult")?.textContent || "").includes("已一键回滚"),
        null,
        { timeout: 8000 }
      );
      const manualRollbackAudit = await page.evaluate(() => {
        const res = document.getElementById("perfAutoTunerResult");
        return {
          state: res?.getAttribute("data-tuner-state") || "",
          text: res?.textContent || "",
          hasApply: Boolean(document.getElementById("perfAutoTuneApplyBtn")),
          hasRollback: Boolean(document.getElementById("perfAutoTuneRollbackBtn")),
        };
      });
      assert.equal(manualRollbackAudit.state, "ready", "manual rollback must NOT show red vetoed state");
      assert.ok(!manualRollbackAudit.text.includes("质量退化超过"), "manual rollback must NOT display >1% degradation banner");
      assert.ok(manualRollbackAudit.text.includes("已回滚至调优前配置"), "manual rollback must display manual rollback badge");
      assert.equal(manualRollbackAudit.hasApply, true, "manual rollback must allow re-applying the safe probed run");
      assert.equal(manualRollbackAudit.hasRollback, false, "manual rollback must hide rollback button once restored");
      assert.deepEqual(pageErrors, []);
      await ctx.close();
    }

    // B) >1% Veto Rollback + SQLite DELETE Fallback Badge (Light + Dark + Mobile 390x844)
    cfg.tunerVeto = true;
    cfg.walHealth = {
      wal_mode: false,
      journal_mode: "DELETE",
      healthy: false,
      filesystem: "nfs4",
      fallback_reason: "network_mount_wal_unsupported",
      probe_ms: 4.2,
      label_zh: "安全降级模式 (DELETE)",
      detail_zh: "检测到 NFS 网络文件系统不支持 WAL 共享内存锁，已自动降级为 DELETE 模式保护数据安全。",
    };
    for (const [theme, vp] of [["light", { width: 390, height: 844 }], ["dark", { width: 1440, height: 900 }]]) {
      cfg.theme = theme;
      const ctx = await browser.newContext({ viewport: vp });
      const page = await ctx.newPage();
      const pageErrors = [];
      page.on("pageerror", (e) => pageErrors.push(e.message));
      await page.addInitScript(() => {
        try { sessionStorage.setItem("memory_companion_intro_shown", "1"); } catch (_) {}
      });
      await page.goto(`${baseUrl}/legacy.html?mode=standard&view=performance&theme=${theme}`, { waitUntil: "domcontentloaded" });
      await page.waitForSelector('#perfWalHealthBadge[data-wal-mode="delete"]', { timeout: 8000 });
      await page.waitForSelector("#perfWalFallbackNotice", { timeout: 5000 });

      await page.click("#perfAutoTuneRunBtn");
      await page.waitForSelector('#perfAutoTunerResult[data-tuner-state="vetoed"]', { timeout: 8000 });

      const vetoAudit = await page.evaluate(() => {
        const walEl = document.getElementById("perfWalHealthBadge");
        const res = document.getElementById("perfAutoTunerResult");
        const runRect = document.getElementById("perfAutoTuneRunBtn").getBoundingClientRect();
        return {
          walText: walEl.textContent || "",
          walTitle: walEl.getAttribute("title") || "",
          resText: res.textContent || "",
          hasApply: Boolean(document.getElementById("perfAutoTuneApplyBtn")),
          runH: Math.round(runRect.height),
          overflow: Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth),
        };
      });
      assert.ok(vetoAudit.walText.includes("安全降级模式 (DELETE)"));
      assert.ok(vetoAudit.walTitle.includes("NFS"), "DELETE badge must expose plain Chinese reason tooltip");
      assert.ok(vetoAudit.resText.includes("质量退化超过 1% · 已自动拦截回滚"), "veto banner must state >1% auto-rollback");
      assert.equal(vetoAudit.hasApply, false, "vetoed run must NOT allow apply");
      assert.equal(vetoAudit.overflow, 0, `Perf veto (${theme} ${vp.width}px) must have 0px horizontal overflow`);
      if (vp.width <= 640) {
        assert.ok(vetoAudit.runH >= 44, `Mobile Auto-Tuner button must be >=44px, got ${vetoAudit.runH}`);
      }

      const vetoContrasts = await page.evaluate(`(() => { ${BROWSER_CONTRAST_HELPER} return measureContrast([
        "#perfWalHealthBadge",
        "#perfWalFallbackNotice p",
        ".perf-tuner-verdict.is-vetoed .perf-tuner-verdict-badge",
        '[data-tuner-metric="quality"] .perf-tuner-delta'
      ]); })()`);
      for (const item of vetoContrasts) {
        assert.ok(item.ratio >= 4.5, `[${theme}] Veto/DELETE ${item.selector} contrast ${item.ratio} < 4.5 (${item.fg} on ${item.bg})`);
      }
      assert.deepEqual(pageErrors, []);
      await ctx.close();
    }

    // C) Older backend 404 graceful fallback (zero JS errors!)
    cfg.tunerUnavailable = true;
    const ctx404 = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    const page404 = await ctx404.newPage();
    const errs404 = [];
    page404.on("pageerror", (e) => errs404.push(e.message));
    await page404.addInitScript(() => {
      try { sessionStorage.setItem("memory_companion_intro_shown", "1"); } catch (_) {}
    });
    await page404.goto(`${baseUrl}/legacy.html?mode=standard&view=performance&theme=light`, { waitUntil: "domcontentloaded" });
    await page404.waitForSelector("#perfAutoTunerCard.is-unavailable", { timeout: 8000 });
    assert.deepEqual(errs404, [], "404 on /performance/auto-tune must cause zero page errors");
    await ctx404.close();
  } finally {
    if (browser) await browser.close();
    await new Promise((resolve) => server.close(resolve));
  }
});

// ============================================================================
// 3. Real Headless Chromium E2E: People Pending Review Bar (Count > 0 & Count == 0)
//    + social_vibe & recurring_memes + Error Rollback + WCAG AA + Mobile 390x844
// ============================================================================

test("Chromium E2E: people.js pending review bar (approve/dismiss/rollback + 0-clutter empty state) & social_vibe/recurring_memes tags", { skip: !playwright, timeout: 60000 }, async () => {
  const reviewActions = [];
  let failNextReview = true;
  let pendingList = [
    {
      id: "pr_01",
      kind: "portrait_fact",
      dimension: "social_vibe",
      dimension_label: "相处氛围",
      content: "嘴上吐槽但其实很照顾人的傲娇搭子",
      confidence: 0.64,
      evidence_preview: "“行吧行吧顺路给你带一杯”",
      occurred_at: "2026-12-26T18:10:00Z",
    },
    {
      id: "pr_02",
      kind: "memory",
      dimension: "recurring_memes",
      dimension_label: "标志性旧梗",
      content: "每次熬夜都说“这局赢了就睡”",
      confidence: 0.58,
      evidence_preview: "“再开最后一把真的睡”",
      occurred_at: "2026-12-26T19:40:00Z",
    },
  ];

  const server = http.createServer((req, res) => {
    const parsed = new URL(req.url || "/", "http://127.0.0.1");
    const pathname = decodeURIComponent(parsed.pathname);
    let body = "";
    req.on("data", (chunk) => { body += chunk; });
    req.on("end", () => {
      const sendJson = (obj, status = 200) => {
        res.writeHead(status, { "Content-Type": "application/json; charset=utf-8" });
        res.end(JSON.stringify(obj));
      };
      if (pathname === "/api/plugin/page/bridge-sdk.js") {
        res.writeHead(200, { "Content-Type": "application/javascript; charset=utf-8" });
        res.end("/* stub */");
        return;
      }
      const prefix = "/api/plug/astrbot_plugin_memory_companion/page";
      if (pathname.startsWith(prefix)) {
        const route = pathname.slice(prefix.length);
        if (route === "/ui/csrf") return sendJson({ success: true, token: "csrf_ppl", expires_in: 900 });
        if (route === "/ui-preferences") return sendJson({ success: true, palette: "", dark_mode: false, dark_mode_saved: true, density: "comfortable" });
        if (route === "/maintenance/summary_status") {
          return sendJson({ success: true, status: { pending_batches: 0, waits: {}, wait_labels: {}, unbatched: {}, progress: { quarantined_batches: 0 } } });
        }
        if (route === "/people") {
          return sendJson({
            success: true,
            total: 2,
            bots: [{ bot_id: "bot_main", people: 2, label: "主号" }],
            items: [
              {
                user_id: "u_rich",
                display_name: "林晚舟",
                relation_label: "损友",
                weight: 92,
                band: "imprint",
                band_label: "刻骨的人",
                memory_count: 42,
                imprint_count: 5,
                days_since_last: 0.2,
                platform: "qq",
                bot_id: "bot_main",
                pending_review_count: pendingList.length,
                social_vibe: ["轻松互怼", "深夜树洞"],
                recurring_memes: ["下次一定早睡"],
                top: [{ id: "m1", tier: "imprint", link_role: "subject", content: "下雨天总约着去吃热腾腾的关东煮。" }],
              },
              {
                user_id: "u_clean",
                display_name: "沈清和",
                relation_label: "朋友",
                weight: 58,
                band: "close",
                band_label: "亲近的人",
                memory_count: 14,
                imprint_count: 0,
                days_since_last: 2,
                platform: "qq",
                bot_id: "bot_main",
                pending_review_count: 0,
                social_vibe: [],
                recurring_memes: [],
                top: [{ id: "m2", tier: "normal", link_role: "subject", content: "推荐过一张古典钢琴黑胶唱片。" }],
              },
            ],
          });
        }
        if (route === "/person") {
          const uid = parsed.searchParams.get("user_id");
          if (uid === "u_clean") {
            return sendJson({
              success: true,
              user_id: "u_clean",
              display_name: "沈清和",
              platform: "qq",
              revision: "rev_clean",
              selected_scope: { key: "qq:bot_main", platform: "qq", bot_id: "bot_main", scope: "private" },
              targets: [{ key: "qq:bot_main", platform: "qq", bot_id: "bot_main", scope: "private" }],
              profile: { relation_address: "清和", relation_label: "朋友", relation_note: "" },
              weight: { weight: 58, band: "close", band_label: "亲近的人" },
              pending_review: [],
              social_vibe: [],
              recurring_memes: [],
              total: 1,
              memories: [{ id: "m2", tier: "normal", scope: "private", memory_type: "fact", occurred_at: "2026-12-20", content: "推荐过一张古典钢琴黑胶唱片。" }],
            });
          }
          return sendJson({
            success: true,
            user_id: "u_rich",
            display_name: "林晚舟",
            platform: "qq",
            revision: "rev_rich",
            selected_scope: { key: "qq:bot_main", platform: "qq", bot_id: "bot_main", scope: "private" },
            targets: [{ key: "qq:bot_main", platform: "qq", bot_id: "bot_main", scope: "private" }],
            profile: { relation_address: "晚舟", relation_label: "损友", relation_note: "嘴硬心软" },
            weight: { weight: 92, band: "imprint", band_label: "刻骨的人" },
            pending_review: pendingList.slice(),
            social_vibe: ["轻松互怼", "深夜树洞"],
            recurring_memes: ["下次一定早睡"],
            total: 1,
            memories: [{ id: "m1", tier: "imprint", scope: "private", memory_type: "important_event", occurred_at: "2026-12-22", content: "下雨天总约着去吃热腾腾的关东煮。" }],
          });
        }
        if (route === "/person/pending-review") {
          const payload = JSON.parse(body || "{}");
          reviewActions.push(payload);
          if (failNextReview) {
            failNextReview = false;
            return sendJson({ success: false, error: "模拟写入繁忙，请稍后重试" }, 500);
          }
          pendingList = pendingList.filter((it) => it.id !== payload.id);
          return sendJson({
            success: true,
            id: payload.id,
            action: payload.action,
            review_status: payload.action === "approve" ? "approved" : "rejected",
            remaining_count: pendingList.length,
          });
        }
        return sendJson({ success: true, data: {} });
      }

      const target = path.resolve(PANEL_DIR, pathname.replace(/^\/+/, ""));
      if (!target.startsWith(PANEL_DIR) || !fs.existsSync(target) || fs.statSync(target).isDirectory()) {
        res.writeHead(404);
        res.end("not found");
        return;
      }
      res.writeHead(200, { "Content-Type": MIME[path.extname(target).toLowerCase()] || "application/octet-stream" });
      fs.createReadStream(target).pipe(res);
    });
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  let browser;
  try {
    browser = await playwright.chromium.launch({ headless: true });

    // Light + Dark contrast & desktop/mobile functional audit
    for (const [theme, vp] of [["light", { width: 1440, height: 900 }], ["dark", { width: 390, height: 844 }]]) {
      // Reset pending items for dark/mobile pass
      if (theme === "dark") {
        pendingList = [
          {
            id: "pr_mob_1",
            kind: "portrait_fact",
            dimension: "social_vibe",
            dimension_label: "相处氛围",
            content: "总爱在雨夜分享歌单的默契朋友",
            confidence: 0.61,
            evidence_preview: "“这首钢琴曲很适合今天的雨”",
            occurred_at: "2026-12-26T20:00:00Z",
          },
        ];
        failNextReview = false;
      }

      const ctx = await browser.newContext({ viewport: vp });
      const page = await ctx.newPage();
      const pageErrors = [];
      page.on("pageerror", (e) => pageErrors.push(e.message));

      await page.goto(`${baseUrl}/people.html?theme=${theme}`, { waitUntil: "domcontentloaded" });
      await page.waitForSelector('.card[data-user="u_rich"]', { timeout: 8000 });

      // 1) Grid cards: u_rich shows pending badge + vibe/meme tags; u_clean has ZERO ghost DOM!
      const gridAudit = await page.evaluate(() => {
        const richCard = document.querySelector('.card[data-user="u_rich"]');
        const cleanCard = document.querySelector('.card[data-user="u_clean"]');
        return {
          richHasPending: Boolean(richCard.querySelector(".chip-pending-review")),
          richVibes: Array.from(richCard.querySelectorAll(".vibe-tag")).map((el) => el.textContent || ""),
          cleanHasPending: Boolean(cleanCard.querySelector(".chip-pending-review")),
          cleanHasVibeRow: Boolean(cleanCard.querySelector(".card-vibe-row")),
          overflow: Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth),
        };
      });
      assert.equal(gridAudit.richHasPending, true, "u_rich card must show pending badge");
      assert.ok(gridAudit.richVibes.some((t) => t.includes("轻松互怼")), "u_rich card must show social_vibe tag");
      assert.ok(gridAudit.richVibes.some((t) => t.includes("下次一定早睡")), "u_rich card must show recurring_memes tag");
      assert.equal(gridAudit.cleanHasPending, false, "u_clean card (0 pending) must render ZERO pending chip");
      assert.equal(gridAudit.cleanHasVibeRow, false, "u_clean card (0 vibes/memes) must render ZERO vibe row");
      assert.equal(gridAudit.overflow, 0, `people.html (${theme} ${vp.width}px) must have 0px horizontal overflow`);

      // 2) Open u_clean drawer -> STRICT Zero-Clutter: #pendingReviewBar & #personVibeBlock MUST NOT EXIST
      await page.click('.card[data-user="u_clean"]');
      await page.waitForSelector("#drawer.is-open h2", { timeout: 8000 });
      const cleanDrawerAudit = await page.evaluate(() => ({
        hasPendingBar: Boolean(document.getElementById("pendingReviewBar")),
        hasVibeBlock: Boolean(document.getElementById("personVibeBlock")),
      }));
      assert.equal(cleanDrawerAudit.hasPendingBar, false, "0 pending_review MUST render 0 ghost DOM");
      assert.equal(cleanDrawerAudit.hasVibeBlock, false, "empty social_vibe/recurring_memes MUST render 0 ghost DOM");
      await page.click("#close");
      await page.waitForSelector("#drawer[hidden]", { state: "attached", timeout: 5000 });

      // 3) Open u_rich drawer -> Pending Review Bar + Vibe Block + WCAG AA + >=44px touch targets
      await page.click('.card[data-user="u_rich"]');
      await page.waitForSelector("#pendingReviewBar", { timeout: 8000 });
      const btnHeights = await page.evaluate(() => {
        const approve = document.querySelector(".pr-btn--approve").getBoundingClientRect();
        const dismiss = document.querySelector(".pr-btn--dismiss").getBoundingClientRect();
        const overflow = Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth);
        return { approveH: Math.round(approve.height), dismissH: Math.round(dismiss.height), overflow };
      });
      assert.ok(btnHeights.approveH >= 44, `approve button height ${btnHeights.approveH}px < 44px`);
      assert.ok(btnHeights.dismissH >= 44, `dismiss button height ${btnHeights.dismissH}px < 44px`);
      assert.equal(btnHeights.overflow, 0, `people drawer (${theme} ${vp.width}px) must have 0px horizontal overflow`);

      // Automated WCAG AA contrast check on pending review bar & vibe/meme tags
      const pplContrasts = await page.evaluate(`(() => { ${BROWSER_CONTRAST_HELPER} return measureContrast([
        ".chip-pending-review",
        ".vibe-tag.is-vibe",
        ".vibe-tag.is-meme",
        ".pr-head-title h3",
        ".pr-count-badge",
        ".pr-dim-badge",
        ".pr-item-content",
        ".pr-btn--approve",
        ".pr-btn--dismiss"
      ]); })()`);
      for (const item of pplContrasts) {
        assert.ok(item.ratio >= 4.5, `[${theme}] people.js ${item.selector} contrast ${item.ratio} < 4.5 (${item.fg} on ${item.bg})`);
      }

      if (theme === "light") {
        // 3a) Error rollback check: first click hits 500 -> item stays intact, button re-enabled, toast shown
        await page.click('[data-review-id="pr_01"][data-review-action="dismiss"]');
        await page.waitForFunction(
          () => (document.getElementById("toast")?.textContent || "").includes("已恢复"),
          null,
          { timeout: 6000 }
        );
        const stillThere = await page.evaluate(() => {
          const item = document.querySelector('[data-review-item="pr_01"]');
          const btn = document.querySelector('[data-review-id="pr_01"][data-review-action="approve"]');
          return {
            exists: Boolean(item),
            collapsing: Boolean(item && item.classList.contains("is-collapsing")),
            disabled: Boolean(btn && btn.disabled),
          };
        });
        assert.deepEqual(stillThere, { exists: true, collapsing: false, disabled: false }, "failed action must roll back cleanly");

        // 3b) Approve pr_01 -> collapses & removes item, count drops to 1, new vibe tag reflected
        await page.click('[data-review-id="pr_01"][data-review-action="approve"]');
        await page.waitForFunction(() => !document.querySelector('[data-review-item="pr_01"]'), null, { timeout: 6000 });
        const afterApprove = await page.evaluate(() => ({
          countText: document.getElementById("pendingReviewCount")?.textContent || "",
          vibeText: document.getElementById("personVibeBlock")?.textContent || "",
          cardBadge: document.querySelector('.card[data-user="u_rich"] [data-card-pending-badge]')?.textContent || "",
        }));
        assert.equal(afterApprove.countText, "1 条");
        assert.ok(afterApprove.vibeText.includes("嘴上吐槽但其实很照顾人的傲娇搭子"), "approved social_vibe should appear immediately");
        assert.equal(afterApprove.cardBadge, "待确认 1");

        // 3c) Dismiss last item pr_02 -> entire #pendingReviewBar removed (0 ghost DOM) & grid card chip removed
        await page.click('[data-review-id="pr_02"][data-review-action="dismiss"]');
        await page.waitForFunction(() => !document.getElementById("pendingReviewBar"), null, { timeout: 6000 });
        const cardBadgeGone = await page.evaluate(() => !document.querySelector('.card[data-user="u_rich"] [data-card-pending-badge]'));
        assert.equal(cardBadgeGone, true, "grid card pending badge must disappear when count reaches 0");
      } else {
        // Dark mobile pass: approve single item -> bar vanishes cleanly
        await page.click('[data-review-id="pr_mob_1"][data-review-action="approve"]');
        await page.waitForFunction(() => !document.getElementById("pendingReviewBar"), null, { timeout: 6000 });
      }

      assert.deepEqual(pageErrors, [], `Zero pageerror expected on people.html (${theme})`);
      await ctx.close();
    }

    assert.ok(reviewActions.some((a) => a.id === "pr_01" && a.action === "approve"));
    assert.ok(reviewActions.some((a) => a.id === "pr_02" && a.action === "dismiss"));
  } finally {
    if (browser) await browser.close();
    await new Promise((resolve) => server.close(resolve));
  }
});

test("Chromium E2E: mobile microscope & inspect >=44px controls & 360px topbar readability", async (t) => {
  if (!playwright) {
    t.skip("playwright package not installed");
    return;
  }
  const stateConfig = {
    theme: "dark",
    walHealth: {
      level: "ok",
      wal_bytes: 2 * 1024 * 1024,
      wal_mb: 2.0,
      wal_frames: 512,
      recommended_action: "WAL 体积正常，无需干预。",
    },
    autoTuner: {
      enabled: true,
      mode: "shadow",
      active_config: { rrf_k: 60 },
      last_eval: null,
      history: [],
    },
    tunerUnavailable: false,
  };
  const { server } = createLegacyMockServer(stateConfig);
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  const baseUrl = `http://127.0.0.1:${port}/legacy.html`;

  let browser = null;
  try {
    try {
      browser = await playwright.chromium.launch({ headless: true });
    } catch (err) {
      t.skip(`Chromium unavailable: ${err.message}`);
      return;
    }

    // Mobile 360x800 & 390x844 Microscope >=44px controls + 360px Topbar readability
    for (const vp of [
      { width: 360, height: 800 },
      { width: 390, height: 844 },
    ]) {
      const ctx = await browser.newContext({ viewport: vp, hasTouch: true });
      const page = await ctx.newPage();
      const pageErrors = [];
      page.on("pageerror", (e) => pageErrors.push(e.message));

      // Verify mobile microscope controls >=44px and single live-trace card
      await page.goto(`${baseUrl}#microscope`, { waitUntil: "networkidle" });
      await page.waitForSelector("#microRunBtn", { timeout: 8000 });
      await page.waitForSelector("#microLiveTracesCard", { timeout: 8000 });
      const mobCardCount = await page.evaluate(() => document.querySelectorAll("#microLiveTracesCard").length);
      assert.equal(mobCardCount, 1, `Mobile ${vp.width}px must render exactly 1 #microLiveTracesCard`);
      const microTouchAudit = await page.evaluate(() => {
        const measureAll = (sel) =>
          Array.from(document.querySelectorAll(sel)).map((el, idx) => {
            const r = el.getBoundingClientRect();
            return { sel: `${sel}[${idx}]`, h: Math.round(r.height), w: Math.round(r.width) };
          });
        const controls = [
          ...measureAll(".micro-example-chip"),
          ...measureAll("#microRunBtn"),
          ...measureAll("#microClearBtn"),
          ...measureAll(".micro-scope-pill"),
          ...measureAll(".micro-topk-step"),
        ];
        return {
          controls,
          overflow: Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth),
        };
      });
      assert.ok(microTouchAudit.controls.length >= 11, `Expected >=11 mobile microscope controls, got ${microTouchAudit.controls.length}`);
      for (const c of microTouchAudit.controls) {
        assert.ok(c.h >= 44, `Mobile ${vp.width}px ${c.sel} height ${c.h}px < 44px`);
      }
      assert.equal(microTouchAudit.overflow, 0, `0px overflow expected on mobile #microscope (${vp.width}px)`);

      // Verify mobile #inspect .inspect-lineage-btn >= 44x44px with 0px horizontal overflow
      await page.goto(`${baseUrl}?mode=standard&view=inspect&theme=dark`, { waitUntil: "networkidle" });
      await page.waitForSelector("#inspectList .inspect-lineage-btn", { timeout: 8000 });
      const inspectTouchAudit = await page.evaluate(() => {
        const btns = Array.from(document.querySelectorAll("#inspectList .inspect-lineage-btn")).map((el, idx) => {
          const r = el.getBoundingClientRect();
          return { idx, w: Math.round(r.width), h: Math.round(r.height) };
        });
        return {
          btns,
          overflow: Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth),
        };
      });
      assert.ok(inspectTouchAudit.btns.length >= 1, `Expected >=1 .inspect-lineage-btn on mobile (${vp.width}px)`);
      for (const b of inspectTouchAudit.btns) {
        assert.ok(b.w >= 44 && b.h >= 44, `Mobile ${vp.width}px .inspect-lineage-btn[${b.idx}] must be >=44x44, got ${b.w}x${b.h}`);
      }
      assert.equal(inspectTouchAudit.overflow, 0, `0px overflow expected on mobile #inspect (${vp.width}px)`);

      // Check 360px topbar readability across views (overview, microscope, performance)
      if (vp.width === 360) {
        for (const hash of ["#overview", "#microscope", "#performance"]) {
          await page.goto(`${baseUrl}${hash}`, { waitUntil: "networkidle" });
          await page.waitForSelector(".topbar", { timeout: 8000 });
          const topbarAudit = await page.evaluate(() => {
            const eyebrow = document.getElementById("viewEyebrow");
            const hint = document.getElementById("viewHint");
            const btns = Array.from(document.querySelectorAll(".topbar-actions .tool-btn"))
              .filter((el) => getComputedStyle(el).display !== "none")
              .map((el) => {
                const r = el.getBoundingClientRect();
                return { id: el.id, w: Math.round(r.width), h: Math.round(r.height) };
              });
            return {
              eyebrowTruncated: eyebrow ? eyebrow.scrollWidth > eyebrow.clientWidth + 1 : false,
              hintTruncated: hint ? hint.scrollWidth > hint.clientWidth + 1 : false,
              btns,
              overflow: Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth),
            };
          });
          assert.equal(topbarAudit.eyebrowTruncated, false, `360px topbar eyebrow must not truncate on ${hash}`);
          assert.equal(topbarAudit.hintTruncated, false, `360px topbar subtitle must not truncate on ${hash}`);
          assert.equal(topbarAudit.btns.length, 4, `360px non-atlas topbar should show 4 icon buttons on ${hash}`);
          for (const b of topbarAudit.btns) {
            assert.ok(b.w >= 44 && b.h >= 44, `360px topbar button #${b.id} must be >=44x44 (${b.w}x${b.h})`);
          }
          assert.equal(topbarAudit.overflow, 0, `360px page must have 0px horizontal overflow on ${hash}`);
        }
      }

      assert.deepEqual(pageErrors, [], `Zero pageerror expected on mobile ${vp.width}px`);
      await ctx.close();
    }
  } finally {
    if (browser) await browser.close();
    await new Promise((resolve) => server.close(resolve));
  }
});

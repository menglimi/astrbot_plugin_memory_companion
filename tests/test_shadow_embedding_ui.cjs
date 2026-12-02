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
const searchEngine = require(SEARCH_ENGINE_PATH);

function loadShadowCardHelpers() {
  const startMarker = "const SHADOW_STATUS_META = {";
  const endMarker = "function fetchShadowEmbeddingSnapshot()";
  const startIdx = appJs.indexOf(startMarker);
  const endIdx = appJs.indexOf(endMarker);
  assert.ok(startIdx >= 0 && endIdx > startIdx, "Expected shadow card helpers in app.js");
  const slice = appJs.slice(startIdx, endIdx);

  const sandbox = {
    esc: (v) =>
      String(v ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;"),
    compact: (v, fallback = "") => {
      const text = String(v ?? "").trim();
      return text || fallback;
    },
    int: (v, fallback = 0) => {
      const n = parseInt(v, 10);
      return Number.isFinite(n) ? n : fallback;
    },
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    card: (title, subtitle, body, actions, cls) =>
      `<section class="card ${cls || ""}"><header class="card-head"><h3>${title}</h3><p>${subtitle}</p><div class="card-head-actions">${actions || ""}</div></header><div class="card-body">${body}</div></section>`,
  };
  vm.createContext(sandbox);
  vm.runInContext(
    slice +
      "\nthis.__exports = { renderShadowEmbeddingCard, describeShadowMismatchReason, describeShadowAbortReason };",
    sandbox
  );
  sandbox.__exports.CONFIG_SEARCH_SHORTCUTS = searchEngine.getPanelSearchEntries();
  return sandbox.__exports;
}

const helpers = loadShadowCardHelpers();

test("renderShadowEmbeddingCard highlights same-dim model mismatch and controls", () => {
  const html = helpers.renderShadowEmbeddingCard({
    ok: true,
    data: {
      status: "idle",
      generation: 0,
      model_fingerprint_mismatch: true,
      mismatch_reason: "model_changed_same_dim",
      mismatch_detail: "检测到同维度模型切换（4096D：model-a → model-b）",
      active_fingerprint: {
        provider_id: "emb-1",
        model_name: "model-a",
        dim: 4096,
        normalized_key: "emb-1::model-a::4096",
      },
      live_fingerprint: {
        provider_id: "emb-1",
        model_name: "model-b",
        dim: 4096,
        normalized_key: "emb-1::model-b::4096",
      },
      active_vector_count: 120,
      eligible_memory_count: 120,
      shadow_vector_count: 0,
      dirty_pending_count: 0,
      dirty_replayed_count: 0,
      total_candidates: 0,
      processed_count: 0,
      succeeded_count: 0,
      failed_count: 0,
      failure_rate: 0,
      max_failure_rate: 0.02,
      progress_pct: 0,
      batch_size: 16,
      batch_delay_ms: 250,
      can_start: true,
      can_pause: false,
      can_resume: false,
      can_cancel: false,
    },
  });

  assert.match(html, /id="shadowEmbeddingCard"/);
  assert.match(html, /索引版本 · 初始版/);
  assert.match(html, /title="当前使用初始向量索引；每次完成影子重建并切换新模型后版本号 \+1，切库失败则自动保持原版"/);
  assert.doesNotMatch(html, /世代 G/);
  assert.match(html, /模型指纹不一致/);
  assert.match(html, /同维度模型切换/);
  assert.match(html, /emb-1::model-a::4096/);
  assert.match(html, /emb-1::model-b::4096/);
  assert.match(html, /id="shadowEmbedStartBtn"/);
  assert.match(html, /id="shadowBatchSize"/);
  assert.match(html, /id="shadowBatchDelayMs"/);
});

test("renderShadowEmbeddingCard renders running progress, interrupted resume, aborted safety, and admin guard", () => {
  const runningHtml = helpers.renderShadowEmbeddingCard({
    ok: true,
    data: {
      status: "running",
      generation: 3,
      model_fingerprint_mismatch: true,
      mismatch_reason: "provider_changed_same_dim",
      processed_count: 45,
      total_candidates: 100,
      succeeded_count: 44,
      failed_count: 1,
      failure_rate: 0.0222,
      max_failure_rate: 0.02,
      progress_pct: 45.0,
      shadow_vector_count: 44,
      dirty_pending_count: 3,
      dirty_replayed_count: 1,
      cursor_memory_id: "mem_045",
      can_start: false,
      can_pause: true,
      can_resume: false,
      can_cancel: true,
    },
  });
  assert.match(runningHtml, /影子构建中/);
  assert.match(runningHtml, /索引版本 · 第 3 版/);
  assert.doesNotMatch(runningHtml, /世代 G/);
  assert.match(runningHtml, /aria-valuenow="45"/);
  assert.match(runningHtml, /3 待重放/);
  assert.match(runningHtml, /mem_045/);
  assert.match(runningHtml, /id="shadowEmbedPauseBtn"/);
  assert.doesNotMatch(runningHtml, /id="shadowEmbedPauseBtn" disabled/);

  const interruptedHtml = helpers.renderShadowEmbeddingCard({
    ok: true,
    data: {
      status: "interrupted",
      generation: 4,
      model_fingerprint_mismatch: false,
      cursor_memory_id: "mem_088",
      can_start: false,
      can_pause: false,
      can_resume: true,
      can_cancel: true,
    },
  });
  assert.match(interruptedHtml, /检测到断点检查点/);
  assert.match(interruptedHtml, /id="shadowEmbedResumeBtn"/);
  assert.match(interruptedHtml, /继续重建/);

  const abortedHtml = helpers.renderShadowEmbeddingCard({
    ok: true,
    data: {
      status: "aborted",
      generation: 5,
      model_fingerprint_mismatch: false,
      abort_reason: "failure_rate_exceeded:0.0500>0.02",
      last_error: "upstream rate limit",
      failure_rate: 0.05,
      max_failure_rate: 0.02,
      can_start: true,
      can_pause: false,
      can_resume: false,
      can_cancel: false,
    },
  });
  assert.match(abortedHtml, /原活跃向量已 100% 完整保留/);
  assert.match(abortedHtml, /超过 2% 安全门槛/);
  assert.match(abortedHtml, /upstream rate limit/);

  const adminHtml = helpers.renderShadowEmbeddingCard({
    ok: false,
    error: "admin_required",
  });
  assert.match(adminHtml, /需要面板管理员身份/);
});

test("Ctrl+K search indexes shadow embedding rebuild & fingerprint shortcut cleanly", () => {
  const shortcut = helpers.CONFIG_SEARCH_SHORTCUTS.find(
    (item) => item.key === "maintenance.shadow_embedding"
  );
  assert.ok(shortcut, "maintenance.shadow_embedding shortcut must exist");
  assert.equal(shortcut.viewId, "migrate");
  assert.equal(shortcut.focusTarget, "shadowEmbeddingCard");

  const index = searchEngine.prepare(helpers.CONFIG_SEARCH_SHORTCUTS);
  for (const query of [
    "影子索引重建",
    "Embedding 模型指纹",
    "同维换模型",
    "shadow_embedding",
    "model_fingerprint_mismatch",
    "yzsy",
  ]) {
    const hits = searchEngine.search(index, query, { limit: 5 });
    assert.ok(hits.length > 0, `expected hits for ${query}`);
    assert.equal(
      hits[0].item.key,
      "maintenance.shadow_embedding",
      `expected maintenance.shadow_embedding first for query "${query}", got ${hits[0].item.key}`
    );
  }
});

test("shadow embedding CSS has zero hex colors, zero backdrop-filter, and responsive breakpoints", () => {
  const startIdx = appCss.indexOf(".shadow-embed-wrap {");
  assert.ok(startIdx >= 0, "Expected .shadow-embed-wrap CSS rules in app.css");
  const endIdx = appCss.indexOf(".content > .is-inplace-refresh", startIdx);
  assert.ok(endIdx > startIdx, "Expected end boundary after shadow CSS block");
  const block = appCss.slice(startIdx, endIdx);

  assert.equal(
    /#[0-9a-fA-F]{3,8}\b/.test(block),
    false,
    "New shadow CSS must not contain hardcoded #hex colors"
  );
  assert.equal(
    /backdrop-filter\s*:/i.test(block),
    false,
    "New shadow CSS must not use backdrop-filter"
  );
  assert.match(block, /scroll-margin-top\s*:/);
  assert.match(block, /@media\s*\(max-width:\s*720px\)/);
  assert.match(block, /@media\s*\(max-width:\s*640px\)/);
  assert.match(block, /@media\s*\(max-width:\s*520px\)/);
  assert.match(block, /@media\s*\(max-width:\s*340px\)/);
});

test("migrate view mounts shadow poll cleanup on view switch", () => {
  assert.match(appJs, /function registerViewCleanup\(fn\)/);
  assert.match(appJs, /registerViewCleanup\(cleanup\);/);
  assert.match(appJs, /runActiveViewCleanups\(\);/);
  assert.match(appJs, /stopShadowPoll\(\);/);
  assert.match(appJs, /apiPost\("\/maintenance\/shadow-embedding"/);
});

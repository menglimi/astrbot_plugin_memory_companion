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

const appJs = fs.readFileSync(APP_JS_PATH, "utf8");
const appCss = fs.readFileSync(APP_CSS_PATH, "utf8");

function loadCsrfRuntime({ bridgeApiGet, bridgeApiPost }) {
  const startIdx = appJs.indexOf("function invalidateCsrfTokenCache()");
  const endIdx = appJs.indexOf("async function bridgeRequest(", startIdx);
  assert.ok(startIdx > 0 && endIdx > startIdx, "应能在 app.js 中定位 CSRF 自动重试区块");
  const slice = appJs.slice(startIdx, endIdx);

  const bridge = {
    apiGet: bridgeApiGet,
    apiPost: bridgeApiPost,
  };
  const sandbox = {
    URL,
    Date,
    Object,
    String,
    Number,
    Boolean,
    Set,
    Error,
    JSON,
    activeScopedRequestSignal: null,
    PAGE_ENDPOINT_PREFIX: "/api/plugin-pages/astrbot_plugin_memory_companion",
    getBridge: () => bridge,
    waitForBridge: async () => bridge,
    canUseHttpFallback: () => false,
    guardPayload: (p) => p,
    bridgeRequest: async (b, reqPath, method, body) => {
      if (method === "GET") return b.apiGet(reqPath);
      return b.apiPost(reqPath, body || {});
    },
    httpRequest: async () => {
      throw new Error("should not call httpRequest");
    },
  };
  vm.runInNewContext(
    `${slice}\nthis.__exports = { invalidateCsrfTokenCache, isCsrfRequiredError, apiPost, ensureCsrfToken };`,
    sandbox
  );
  return sandbox.__exports;
}

test("app.js has valid syntax and fixes 2. 运维诊断 button schema to actions array", () => {
  assert.doesNotThrow(() => new vm.Script(appJs, { filename: "app.js" }));
  const diagIdx = appJs.indexOf('title: "2. 运维诊断"');
  assert.ok(diagIdx > 0);
  const diagSlice = appJs.slice(diagIdx, diagIdx + 260);
  assert.match(diagSlice, /actions:\s*\[\["diagnosticsBtn",\s*"生成诊断"\]\]/);
  assert.doesNotMatch(diagSlice, /\baction:\s*"diagnosticsBtn"/);
});

function resolveCssZIndex(cssText, selectorRegex) {
  const m = cssText.match(selectorRegex);
  if (!m) return null;
  const raw = m[1].trim();
  if (/^\d+$/.test(raw)) return Number(raw);
  const varMatch = raw.match(/^var\(\s*(--[a-z0-9-]+)(?:\s*,\s*(\d+))?\s*\)$/i);
  if (varMatch) {
    const tokenRe = new RegExp(`${varMatch[1]}\\s*:\\s*(\\d+)`);
    const rootMatch = cssText.match(tokenRe);
    if (rootMatch) return Number(rootMatch[1]);
    if (varMatch[2]) return Number(varMatch[2]);
  }
  return null;
}

test(".inline-confirm-overlay z-index is strictly above .busy-layer z-index", () => {
  const confirmZ = resolveCssZIndex(appCss, /\.inline-confirm-overlay\s*\{[^}]*z-index:\s*([^;]+)/);
  const busyZ = resolveCssZIndex(appCss, /\.busy-layer\s*\{[^}]*z-index:\s*([^;]+)/);
  assert.ok(confirmZ !== null, "应定义 .inline-confirm-overlay z-index");
  assert.ok(busyZ !== null, "应定义 .busy-layer z-index");
  assert.ok(
    confirmZ > busyZ,
    `确认弹窗 z-index (${confirmZ}) 必须大于 #busyLayer (${busyZ})`
  );
});

test("confirm dialogs on migrate and repair views run outside withBusy/run and cancel silently", () => {
  for (const selector of ["#releaseDiscardBtn", "#clearAllBtn", "#qRetryAllBtn", "#qDiscardAllBtn"]) {
    assert.doesNotMatch(
      appJs,
      new RegExp(`bind\\("${selector}",\\s*async\\s*\\(\\)\\s*=>\\s*\\{[\\s\\S]{0,400}showInlineConfirmation`),
      `${selector} 不得在 bind/withBusy 内部调用 showInlineConfirmation`
    );
    const idx = appJs.indexOf(`$("${selector}", node)`);
    assert.ok(idx > 0, `应直接绑定 ${selector} 点击事件`);
    const block = appJs.slice(idx, idx + 700);
    assert.match(block, /showInlineConfirmation\(/);
    assert.match(block, /if\s*\(!confirmed\)\s*return;/);
  }
  const discardIdx = appJs.indexOf('button.dataset.qAction === "discard"');
  assert.ok(discardIdx > 0);
  const discardBlock = appJs.slice(discardIdx, discardIdx + 500);
  assert.ok(
    discardBlock.indexOf("showInlineConfirmation(") < discardBlock.indexOf('run("放弃批次"'),
    "单批次放弃确认框必须在 run/withBusy 之前弹出"
  );
  assert.match(discardBlock, /if\s*\(!confirmed\)\s*return;/);
});

test("isCsrfRequiredError handles iframe-stripped Chinese CSRF messages and never misclassifies admin_required", () => {
  const rt = loadCsrfRuntime({
    bridgeApiGet: async () => ({ data: { token: "t1", expires_in: 900 } }),
    bridgeApiPost: async () => ({ success: true, data: {} }),
  });

  // Stripped English error code -> Chinese message only (AstrBot 4.30.3 PluginViewFrame.vue)
  assert.equal(true, rt.isCsrfRequiredError(new Error("写操作需要 CSRF 令牌：请先 GET /ui/csrf 获取，再放进 X-CSRF-Token 头。")));
  assert.equal(true, rt.isCsrfRequiredError(new Error("跨站请求校验失败")));
  assert.equal(true, rt.isCsrfRequiredError(Object.assign(new Error("令牌已失效，请刷新后重试"), { status: 403 })));
  assert.equal(true, rt.isCsrfRequiredError(null, { status: "error", message: "写操作需要 CSRF 令牌" }));

  // Must NOT misclassify admin_required (also HTTP 403)
  assert.equal(
    false,
    rt.isCsrfRequiredError(
      Object.assign(new Error("这个操作只允许 AstrBot 面板的管理员账号执行。"), { status: 403, code: "admin_required" })
    )
  );
  assert.equal(
    false,
    rt.isCsrfRequiredError(null, { error: "admin_required", message: "这个操作只允许 AstrBot 面板的管理员账号执行。" })
  );
});

test("apiPost automatically refreshes CSRF token and retries once under iframe bridge when error code is stripped", async () => {
  let csrfCalls = 0;
  let postCalls = 0;
  const seenTokens = [];
  const rt = loadCsrfRuntime({
    bridgeApiGet: async (url) => {
      if (url === "/ui/csrf") {
        csrfCalls += 1;
        return { data: { token: "tok_" + csrfCalls, expires_in: 900 } };
      }
      throw new Error("unexpected GET " + url);
    },
    bridgeApiPost: async (_url, body) => {
      postCalls += 1;
      seenTokens.push(body.csrf_token);
      if (postCalls === 1) {
        // Simulate AstrBot 4.30.3 PluginViewFrame.vue throwing Chinese message only (no `csrf_required` code)
        throw new Error("写操作需要 CSRF 令牌：请先 GET /ui/csrf 获取，再放进 X-CSRF-Token 头。");
      }
      return { success: true, data: { applied: true, used_token: body.csrf_token } };
    },
  });

  const res = await rt.apiPost("/operations/preset", { preset: "standard" });
  assert.equal(true, res.applied);
  assert.equal("tok_2", res.used_token);
  assert.equal(2, csrfCalls);
  assert.equal(2, postCalls);
  assert.deepEqual(["tok_1", "tok_2"], seenTokens);
});

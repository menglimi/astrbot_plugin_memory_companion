const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const PANEL_DIR = path.resolve(__dirname, "..", "pages", "记忆面板");
const APP_JS = fs.readFileSync(path.join(PANEL_DIR, "app.js"), "utf8");
const APP_CSS = fs.readFileSync(path.join(PANEL_DIR, "app.css"), "utf8");
const PEOPLE_JS = fs.readFileSync(path.join(PANEL_DIR, "people.js"), "utf8");
const PEOPLE_CSS = fs.readFileSync(path.join(PANEL_DIR, "people.css"), "utf8");
const ACL_JS = fs.readFileSync(path.join(PANEL_DIR, "acl-view.js"), "utf8");

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add(...names) { names.forEach((n) => set.add(n)); },
    remove(...names) { names.forEach((n) => set.delete(n)); },
    contains(name) { return set.has(name); },
    toggle(name, force) {
      if (force === undefined) {
        if (set.has(name)) { set.delete(name); return false; }
        set.add(name); return true;
      }
      if (force) set.add(name);
      else set.delete(name);
      return Boolean(force);
    },
    toArray() { return Array.from(set); },
  };
}

function loadAppRuntime(opts = {}) {
  const start = APP_JS.indexOf("function getBridge()");
  const end = APP_JS.indexOf("function openDrawer(");
  assert.ok(start > 0 && end > start, "无法定位 app.js 运行时切片");
  const apiAndBusySlice = APP_JS.slice(start, end);

  const confirmStart = APP_JS.indexOf("function showInlineConfirmation(");
  const confirmEnd = APP_JS.indexOf("const PALETTE_ENTRIES =");
  assert.ok(confirmStart > 0 && confirmEnd > confirmStart, "无法定位 showInlineConfirmation 切片");
  const confirmSlice = APP_JS.slice(confirmStart, confirmEnd);

  const busyLayer = {
    id: "busyLayer",
    classList: makeClassList(),
  };
  const busyText = { id: "busyText", textContent: "" };
  const toastNode = {
    id: "toast",
    textContent: "",
    dataset: {},
    classList: makeClassList(),
  };

  const docListeners = new Map();
  const bodyChildren = [];
  const activeFocus = { current: null };
  const warnings = [];
  const toastCalls = [];

  function makeMiniElement(tag) {
    const listeners = new Map();
    const el = {
      tagName: tag.toUpperCase(),
      className: "",
      classList: makeClassList(),
      _innerHTML: "",
      children: [],
      offsetWidth: 0,
      dataset: {},
      set innerHTML(v) {
        this._innerHTML = String(v || "");
        const cancelBtn = {
          tagName: "BUTTON",
          attrs: { "data-confirm-cancel": "" },
          className: "",
          focused: false,
          focus() { this.focused = true; activeFocus.current = this; },
          closest(sel) { return sel === "[data-confirm-cancel]" ? this : null; },
        };
        const okClassMatch = this._innerHTML.match(/class="([^"]*)"\s+data-confirm-ok/);
        const okBtn = {
          tagName: "BUTTON",
          attrs: { "data-confirm-ok": "" },
          className: okClassMatch ? okClassMatch[1] : "",
          focused: false,
          focus() { this.focused = true; activeFocus.current = this; },
          closest(sel) { return sel === "[data-confirm-ok]" ? this : null; },
        };
        this._cancelBtn = cancelBtn;
        this._okBtn = okBtn;
      },
      get innerHTML() { return this._innerHTML; },
      querySelector(sel) {
        if (sel === "[data-confirm-cancel]") return this._cancelBtn || null;
        if (sel === "[data-confirm-ok]") return this._okBtn || null;
        return null;
      },
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
      dispatch(type, event) {
        for (const fn of listeners.get(type) || []) fn(event);
      },
      remove() {
        const idx = bodyChildren.indexOf(this);
        if (idx >= 0) bodyChildren.splice(idx, 1);
      },
    };
    return el;
  }

  const documentObj = {
    documentElement: { dataset: { theme: "dark", initialMode: "standard", density: "comfortable" } },
    get activeElement() { return activeFocus.current; },
    body: {
      appendChild(el) { bodyChildren.push(el); return el; },
      children: bodyChildren,
    },
    contains(el) { return bodyChildren.includes(el); },
    createElement(tag) { return makeMiniElement(tag); },
    querySelector(sel) {
      if (sel === "#busyLayer") return busyLayer;
      if (sel === "#busyText") return busyText;
      if (sel === "#toast") return toastNode;
      if (sel === ".inline-confirm-overlay:not(.is-closing)") {
        return bodyChildren.find(
          (el) => el.className.includes("inline-confirm-overlay") && !el.classList.contains("is-closing")
        ) || null;
      }
      if (sel === ".inline-confirm-overlay") {
        return bodyChildren.find((el) => el.className.includes("inline-confirm-overlay")) || null;
      }
      return null;
    },
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const arr = docListeners.get(type) || [];
      const idx = arr.indexOf(fn);
      if (idx >= 0) arr.splice(idx, 1);
    },
  };

  const sandbox = {
    console: {
      warn: (...args) => warnings.push(args.join(" ")),
      error: () => {},
      log: () => {},
    },
    URL,
    Date,
    Set,
    Map,
    Promise,
    Error,
    Number,
    String,
    Boolean,
    Object,
    Array,
    Math,
    JSON,
    RegExp,
    AbortController,
    PAGE_ENDPOINT_PREFIX: "page",
    API: "/api",
    esc: (v) => String(v == null ? "" : v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"),
    compact: (v) => String(v == null ? "" : v).trim(),
    sleep: (ms) => new Promise((r) => setTimeout(r, ms)),
    $: (sel, root) => (root && typeof root.querySelector === "function" ? root.querySelector(sel) : documentObj.querySelector(sel)),
    document: documentObj,
    requestAnimationFrame: (cb) => cb(),
    setTimeout,
    clearTimeout,
    window: {
      location: { protocol: "https:" },
      fetch: opts.fetch,
      matchMedia: () => ({ matches: true }),
      setTimeout,
      clearTimeout,
      AstrBotPluginPage: opts.bridge || {
        apiGet: opts.bridgeApiGet || (async () => ({ data: { token: "tok_1", expires_in: 900 } })),
        apiPost: opts.bridgeApiPost || (async () => ({ success: true, data: {} })),
      },
    },
  };

  vm.runInNewContext(
    `${apiAndBusySlice}\n${confirmSlice}\nthis.__exports = { apiPost, apiGet, apiRequest, apiTimeoutMsFor, withRequestTimeout, isCsrfRequiredError, invalidateCsrfTokenCache, toast, busy, withBusy, withBusySafe, showInlineConfirmation, getBusyCount: () => busyCount };`,
    sandbox
  );

  const rawToast = sandbox.__exports.toast;
  sandbox.__exports.toast = (msg, tone) => {
    toastCalls.push({ msg, tone });
    return rawToast(msg, tone);
  };

  return {
    exports: sandbox.__exports,
    busyLayer,
    busyText,
    toastNode,
    bodyChildren,
    warnings,
    activeFocus,
    documentObj,
  };
}

function loadPeopleCsrfRuntime(opts = {}) {
  const start = PEOPLE_JS.indexOf("const WRITE_CONFIRM_ROUTES = new Set([");
  const end = PEOPLE_JS.indexOf("async function rawRequest(");
  assert.ok(start > 0 && end > start, "无法定位 people.js CSRF 切片");
  const slice = PEOPLE_JS.slice(start, end);
  const sandbox = {
    Date,
    Set,
    Object,
    String,
    Number,
    Boolean,
    Promise,
    Error,
    RegExp,
    rawRequest: opts.rawRequest,
  };
  vm.runInNewContext(
    `${slice}\nthis.__exports = { isCsrfRequiredError, invalidateCsrfTokenCache, ensureCsrfToken, request };`,
    sandbox
  );
  return sandbox.__exports;
}

test("all JS files under pages/记忆面板 parse cleanly and contain zero banned undefined calls or bad toast tones", () => {
  const jsFiles = fs.readdirSync(PANEL_DIR).filter((f) => f.endsWith(".js"));
  assert.ok(jsFiles.length >= 6);
  for (const file of jsFiles) {
    const src = fs.readFileSync(path.join(PANEL_DIR, file), "utf8");
    const isEsm = /^\s*(?:export|import)\s+/m.test(src);
    if (!isEsm) {
      assert.doesNotThrow(() => new vm.Script(src, { filename: file }), `${file} 存在语法错误`);
    }
    assert.doesNotMatch(src, /\bconfirmAction\s*\(/, `${file} 不得调用未定义的 confirmAction()`);
  }
  assert.doesNotMatch(APP_JS, /\btoast\s*\([^)]*,\s*"bad"\s*\)/, 'app.js 不得向 toast() 传入无效 tone "bad"');
  assert.doesNotMatch(APP_JS, /\baction:\s*"diagnosticsBtn"/, "运维诊断按钮必须使用 actions 数组");
  assert.match(APP_JS, /actions:\s*\[\["diagnosticsBtn",\s*"生成诊断"\]\]/);
});

test("semantic CSS z-index layering keeps toast > confirm modal > feature modals > busyLayer", () => {
  const getToken = (name) => {
    const m = APP_CSS.match(new RegExp(`--z-${name}\\s*:\\s*(\\d+)`));
    assert.ok(m, `缺少 --z-${name} 语义令牌`);
    return Number(m[1]);
  };
  const zBusy = getToken("busy-layer");
  const zFeature = getToken("feature-modal");
  const zBrand = getToken("brand-modal");
  const zConfirm = getToken("confirm-modal");
  const zToast = getToken("toast");
  assert.ok(zToast > zConfirm, `Toast(${zToast}) 必须高于确认弹窗(${zConfirm})`);
  assert.ok(zConfirm > zBrand, `确认弹窗(${zConfirm}) 必须高于品牌弹窗(${zBrand})`);
  assert.ok(zBrand > zFeature, `品牌弹窗(${zBrand}) 必须高于业务模态(${zFeature})`);
  assert.ok(zFeature > zBusy, `业务模态(${zFeature}) 必须高于加载遮罩(${zBusy})`);
  assert.match(APP_CSS, /\.busy-layer\.is-suspended\s*\{[^}]*pointer-events:\s*none/);
  assert.match(APP_CSS, /\.inline-confirm-actions button\.is-primary\b/);

  const peopleToastZ = PEOPLE_CSS.match(/\.toast\s*\{[^}]*z-index:\s*(\d+)/);
  assert.ok(peopleToastZ && Number(peopleToastZ[1]) >= 150, "people.css .toast z-index 应高于搜索遮罩");
});

test("showInlineConfirmation defaults focus to Cancel, supports primary/danger tone, blocks re-entry, and suspends active busyLayer", async () => {
  const rt = loadAppRuntime();
  const { showInlineConfirmation, busy } = rt.exports;

  // 1) Normal non-danger confirmation defaults focus to Cancel and uses is-primary
  const p1 = showInlineConfirmation("恢复默认提示词？", "确认恢复？", "恢复默认", false);
  assert.equal(rt.bodyChildren.length, 1);
  const overlay1 = rt.bodyChildren[0];
  assert.equal(rt.activeFocus.current, overlay1._cancelBtn, "默认焦点必须落在取消键以防误按回车删库");
  assert.equal(overlay1._okBtn.className, "is-primary");

  // 2) Single-instance re-entrancy guard rejects concurrent second dialog
  const duplicate = await showInlineConfirmation("重复弹窗", "不应叠窗", "确认");
  assert.equal(duplicate, false);
  assert.equal(rt.bodyChildren.length, 1);

  // Cancel first dialog
  overlay1.dispatch("click", { target: overlay1._cancelBtn });
  assert.equal(await p1, false);
  assert.equal(rt.bodyChildren.length, 0);

  // 3) Runtime anti-deadlock guard when busyCount > 0
  busy(true, "测试加载中…");
  assert.equal(rt.busyLayer.classList.contains("is-on"), true);
  const p2 = showInlineConfirmation("清空全部记忆", "确定继续？", "清空", true);
  assert.equal(rt.busyLayer.classList.contains("is-suspended"), true, "busyCount>0 时必须自动暂挂 #busyLayer");
  assert.ok(rt.warnings.some((w) => w.includes("showInlineConfirmation")));
  const overlay2 = rt.bodyChildren[0];
  assert.equal(overlay2._okBtn.className, "is-danger");
  overlay2.dispatch("click", { target: overlay2._okBtn });
  assert.equal(await p2, true);
  assert.equal(rt.busyLayer.classList.contains("is-suspended"), false, "弹窗关闭后应恢复 #busyLayer");
  busy(false);
  assert.equal(rt.exports.getBusyCount(), 0);
});

test("confirm dialogs on all 5 G9 buttons + 6 newly protected destructive buttons run outside bind/withBusy", () => {
  for (const selector of [
    "#clearAllBtn",
    "#releaseDiscardBtn",
    "#qRetryAllBtn",
    "#qDiscardAllBtn",
    "#portableImportBtn",
    "#lmRunBtn",
    "#auditApplyBtn",
    "#auditRollbackBtn",
  ]) {
    assert.doesNotMatch(
      APP_JS,
      new RegExp(`bind\\("${selector}",\\s*async\\s*\\(\\)\\s*=>\\s*\\{[\\s\\S]{0,400}showInlineConfirmation`),
      `${selector} 不得在 bind/withBusy 内部弹确认框`
    );
    const idx = APP_JS.indexOf(`$("${selector}", node)`);
    assert.ok(idx > 0, `应直接绑定 ${selector}`);
    const block = APP_JS.slice(idx, idx + 760);
    assert.match(block, /showInlineConfirmation\(/);
    assert.match(block, /if\s*\(!confirmed\)\s*return;/);
  }

  // Single-row discard in quarantine view
  const discardIdx = APP_JS.indexOf('button.dataset.qAction === "discard"');
  assert.ok(discardIdx > 0);
  const discardBlock = APP_JS.slice(discardIdx, discardIdx + 480);
  assert.ok(discardBlock.indexOf("showInlineConfirmation(") < discardBlock.indexOf('run("放弃批次"'));
  assert.match(discardBlock, /if\s*\(!confirmed\)\s*return;/);

  // Chat import rollback
  const impIdx = APP_JS.indexOf('if (action === "rollback")');
  assert.ok(impIdx > 0);
  const impBlock = APP_JS.slice(impIdx, impIdx + 500);
  assert.ok(impBlock.indexOf("showInlineConfirmation(") < impBlock.indexOf('withBusy("正在处理'));

  // Proactive identity repair apply & revert
  const proIdx = APP_JS.indexOf("const runProactiveIdentityRepair = async (action) =>");
  assert.ok(proIdx > 0);
  const proBlock = APP_JS.slice(proIdx, proIdx + 1050);
  assert.match(proBlock, /action === "apply"[\s\S]{0,400}showInlineConfirmation\(/);
  assert.ok(proBlock.indexOf('action === "apply"') < proBlock.indexOf("withBusy("));
});

test("withBusySafe clears busyLayer and surfaces error toast when action rejects; ACL handlers catch errors", async () => {
  const rt = loadAppRuntime();
  const res = await rt.exports.withBusySafe(
    "正在批量删除…",
    async () => { throw new Error("仅管理员可执行"); },
    "批量删除失败"
  );
  assert.equal(res, undefined);
  assert.equal(rt.exports.getBusyCount(), 0);
  assert.equal(rt.busyLayer.classList.contains("is-on"), false);
  assert.equal(rt.toastNode.dataset.tone, "error");
  assert.match(rt.toastNode.textContent, /批量删除失败：仅管理员可执行/);

  // Ensure acl-view.js has zero bare withBusy calls without catch
  assert.match(ACL_JS, /catch\s*\(err\)\s*\{\s*host\.toast\("应用权限变更失败：/);
  assert.match(ACL_JS, /catch\s*\(err\)\s*\{\s*host\.toast\("更新权限失败：/);
  assert.match(ACL_JS, /catch\s*\(err\)\s*\{\s*host\.toast\("保存窗口策略失败：/);
  assert.match(ACL_JS, /catch\s*\(err\)\s*\{\s*host\.toast\("恢复范围默认失败：/);
  assert.match(ACL_JS, /catch\s*\(err\)\s*\{\s*host\.toast\("保存范围开关失败：/);
});

test("apiRequest layered timeout releases busyLayer when bridge hangs forever", async () => {
  const rt = loadAppRuntime({
    bridgeApiGet: async () => ({ data: { token: "t1", expires_in: 900 } }),
    bridgeApiPost: () => new Promise(() => {}), // never resolves
  });
  assert.equal(rt.exports.apiTimeoutMsFor("/stats"), 45000);
  assert.equal(rt.exports.apiTimeoutMsFor("/maintenance/clear_all"), 300000);

  await assert.rejects(
    () => rt.exports.withBusy("清空记忆…", () => rt.exports.apiRequest("/stats", { method: "POST", body: {}, timeoutMs: 40 })),
    (err) => err && err.code === "REQUEST_TIMEOUT" && err.message.includes("操作响应超时")
  );
  assert.equal(rt.exports.getBusyCount(), 0, "超时后必须关闭 #busyLayer");
  assert.equal(rt.busyLayer.classList.contains("is-on"), false);
});

test("app.js and people.js both auto-retry AstrBot 4.30 Chinese-stripped CSRF 403 and never misclassify admin_required", async () => {
  let csrfCalls = 0;
  let postCalls = 0;
  const appRt = loadAppRuntime({
    bridgeApiGet: async (ep) => {
      if (ep.endsWith("/ui/csrf")) {
        csrfCalls += 1;
        return { data: { token: "tok_" + csrfCalls, expires_in: 900 } };
      }
      throw new Error("unexpected GET " + ep);
    },
    bridgeApiPost: async (_ep, body) => {
      postCalls += 1;
      if (postCalls === 1) {
        throw new Error("写操作需要 CSRF 令牌：请先 GET /ui/csrf 获取，再放进 X-CSRF-Token 头。");
      }
      return { success: true, data: { token_used: body.csrf_token } };
    },
  });

  assert.equal(
    appRt.exports.isCsrfRequiredError(new Error("这个操作只允许 AstrBot 面板的管理员账号执行。")),
    false
  );
  const appRes = await appRt.exports.apiPost("/operations/preset", { preset: "standard" });
  assert.equal(appRes.token_used, "tok_2");
  assert.equal(postCalls, 2);

  // people.js AstrBot 4.30 Chinese CSRF retry
  let pCsrf = 0;
  let pPost = 0;
  const peopleRt = loadPeopleCsrfRuntime({
    rawRequest: async (method, route, _params, body) => {
      if (method === "GET" && route === "ui/csrf") {
        pCsrf += 1;
        return { token: "ptok_" + pCsrf, expires_in: 900 };
      }
      if (method === "POST" && route === "ui/confirm-nonce") {
        return { confirm: "CONFIRM:/person/weight:n1" };
      }
      if (method === "POST" && route === "person/weight") {
        pPost += 1;
        if (pPost === 1) {
          throw new Error("写操作需要 CSRF 令牌：请先 GET /ui/csrf 获取，再放进 X-CSRF-Token 头。");
        }
        return { ok: true, used: body.csrf_token };
      }
      throw new Error("unexpected " + method + " " + route);
    },
  });

  assert.equal(
    peopleRt.isCsrfRequiredError(new Error("这个操作只允许 AstrBot 面板的管理员账号执行。")),
    false
  );
  const pRes = await peopleRt.request("POST", "person/weight", null, { user_id: "u1", weight: 80 });
  assert.equal(pRes.ok, true);
  assert.equal(pRes.used, "ptok_2");
  assert.equal(pPost, 2);
});

test("G8 batch delete & prompt reset click flows invoke showInlineConfirmation, handle cancel/confirm, and guard double-click", async () => {
  const batchIdx = APP_JS.indexOf("let batchBusy = false;");
  assert.ok(batchIdx > 0, "inspect 视图应具备 batchBusy 防双击锁");
  const batchBlock = APP_JS.slice(batchIdx, batchIdx + 4800);
  assert.match(batchBlock, /if \(action === "delete"\)[\s\S]{0,450}showInlineConfirmation\(/);
  assert.match(batchBlock, /confirm_delete:\s*true/);
  assert.match(batchBlock, /confirm_count:\s*ids\.length/);
  assert.match(batchBlock, /条未找到/);
  assert.match(batchBlock, /withBusy\("正在批量删除…"/);
  assert.match(batchBlock, /批量删除失败：/);

  const promptIdx = APP_JS.indexOf("let promptBusy = false;");
  assert.ok(promptIdx > 0, "prompts 视图应具备 promptBusy 防双击锁");
  const promptBlock = APP_JS.slice(promptIdx, promptIdx + 3600);
  assert.match(promptBlock, /data-prompt-reset[\s\S]{0,500}showInlineConfirmation\(/);
  assert.match(promptBlock, /promptResetAllBtn[\s\S]{0,500}showInlineConfirmation\(/);
  assert.match(promptBlock, /withBusy\("正在恢复默认…"/);
  assert.match(promptBlock, /withBusy\("正在重置全部模板…"/);
  assert.match(promptBlock, /恢复默认提示词失败：/);
  assert.match(promptBlock, /重置全部提示词失败：/);
});


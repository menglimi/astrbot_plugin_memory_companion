const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const PANEL_DIR = path.resolve(__dirname, "..", "pages", "记忆面板");
const APP_JS = fs.readFileSync(path.join(PANEL_DIR, "app.js"), "utf8");

function makeEventTarget(extra = {}) {
  const listeners = new Map();
  return Object.assign(
    {
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
      async trigger(type, event = {}) {
        const list = listeners.get(type) || [];
        let last;
        for (const fn of list) {
          last = await fn(event);
        }
        return last;
      },
    },
    extra
  );
}

function loadCoreViewHarness(opts = {}) {
  const start = APP_JS.indexOf("const CORE_KINDS =");
  const end = APP_JS.indexOf("let botLifeDate =");
  assert.ok(start > 0 && end > start, "无法定位核心记忆视图切片");
  const slice = APP_JS.slice(start, end);

  const views = {};
  const toasts = [];
  const confirms = [];
  const apiGets = [];
  const apiPosts = [];
  let busyCount = 0;
  let invalidated = 0;
  let refreshed = 0;

  const esc = (v) =>
    String(v == null ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  const compact = (v, fb = "") => {
    const s = String(v == null ? "" : v).trim();
    return s || fb;
  };
  const int = (v) => {
    const n = Number.parseInt(v, 10);
    return Number.isFinite(n) ? n : 0;
  };
  const clip = (v, max) => {
    const s = String(v == null ? "" : v);
    return s.length > max ? s.slice(0, max) + "…" : s;
  };
  const badge = (text, tone) =>
    '<span class="badge' + (tone ? '" data-tone="' + esc(tone) : "") + '">' + esc(text) + "</span>";
  const emptyState = (title, text) => '<div class="empty"><b>' + esc(title) + "</b><span>" + esc(text) + "</span></div>";
  const card = (title, sub, body) => '<section class="card"><h3>' + esc(title) + "</h3>" + body + "</section>";

  const sandbox = {
    Object,
    Array,
    String,
    Number,
    Boolean,
    Promise,
    Error,
    Math,
    JSON,
    Set,
    Map,
    esc,
    compact,
    int,
    clip,
    badge,
    emptyState,
    card,
    defineView(name, def) {
      views[name] = def;
    },
    $(sel, root) {
      return root && typeof root.querySelector === "function" ? root.querySelector(sel) : null;
    },
    $$(sel, root) {
      return root && typeof root.querySelectorAll === "function" ? root.querySelectorAll(sel) : [];
    },
    toast(msg, tone) {
      toasts.push({ msg, tone });
    },
    async withBusy(_text, fn) {
      busyCount += 1;
      try {
        return await fn();
      } finally {
        busyCount -= 1;
      }
    },
    async showInlineConfirmation(title, message, confirmLabel, options) {
      confirms.push({ title, message, confirmLabel, options });
      if (typeof opts.onConfirm === "function") {
        return opts.onConfirm({ title, message, confirmLabel, options });
      }
      return opts.confirmResult !== undefined ? opts.confirmResult : true;
    },
    async apiGet(url) {
      apiGets.push(url);
      if (typeof opts.onGet === "function") return opts.onGet(url);
      return {};
    },
    async apiPost(url, payload) {
      apiPosts.push({ url, payload });
      if (typeof opts.onPost === "function") return opts.onPost(url, payload);
      return { ok: true };
    },
    async apiTry(fn, fallback) {
      try {
        return await fn();
      } catch (_err) {
        return fallback;
      }
    },
    invalidatePool() {
      invalidated += 1;
    },
    refresh() {
      refreshed += 1;
    },
  };

  vm.runInNewContext(
    `${slice}\nthis.__exports = { CORE_KINDS, CORE_SCOPES, CORE_ERROR_TEXT, formatCoreError };`,
    sandbox
  );

  return {
    view: views.core,
    exports: sandbox.__exports,
    toasts,
    confirms,
    apiGets,
    apiPosts,
    getBusyCount: () => busyCount,
    getInvalidated: () => invalidated,
    getRefreshed: () => refreshed,
  };
}

function buildCoreDom(blocks) {
  const fields = {
    "#coreId": makeEventTarget({ value: "" }),
    "#coreRevision": makeEventTarget({ value: "0" }),
    "#coreLabel": makeEventTarget({ value: "" }),
    "#coreKind": makeEventTarget({ value: "fact" }),
    "#coreScope": makeEventTarget({ value: "global" }),
    "#coreTarget": makeEventTarget({ value: "", required: false, placeholder: "", focused: false, focus() { this.focused = true; } }),
    "#coreBot": makeEventTarget({ value: "" }),
    "#corePersona": makeEventTarget({ value: "" }),
    "#coreContent": makeEventTarget({ value: "" }),
    "#corePriority": makeEventTarget({ value: "50" }),
    "#coreEnabled": makeEventTarget({ checked: true }),
    "#coreDeleteBtn": makeEventTarget({ disabled: true }),
    "#coreResetBtn": makeEventTarget({}),
    "#coreForm": makeEventTarget({}),
    "#coreExtractBtn": makeEventTarget({ disabled: false }),
  };
  const rows = (blocks || []).map((b) => makeEventTarget({ dataset: { core: b.id } }));
  const node = {
    querySelector(sel) {
      return fields[sel] || null;
    },
    querySelectorAll(sel) {
      if (sel === "[data-core]") return rows;
      return [];
    },
  };
  return { node, fields, rows };
}

test("coreExtractBtn calls /core-memory/distill/preview -> non-danger confirm -> /core-memory/distill", async () => {
  const h = loadCoreViewHarness({
    onGet: async (url) => {
      assert.equal(url, "/core-memory/distill/preview");
      return {
        ok: true,
        skipped_memories: 2,
        summary: { writable: 2, create: 1, update: 1, unchanged: 1, skip_manual: 1, skipped_memories: 2 },
        candidates: [
          {
            action: "create",
            scope: "private",
            target_id: "u1",
            target_name: "小明",
            label: "提炼·私聊稳定事实",
            content: "喜欢手冲咖啡",
          },
          {
            action: "update",
            scope: "group",
            target_id: "g100",
            target_name: "",
            label: "提炼·群聊稳定事实",
            content: "周五晚开复盘会",
          },
          {
            action: "unchanged",
            scope: "global",
            target_id: "",
            label: "提炼·全局规则与偏好",
            content: "保持简洁",
          },
        ],
      };
    },
    onPost: async (url) => {
      assert.equal(url, "/core-memory/distill");
      return { ok: true, created: 1, updated: 1, unchanged: 1, skipped_manual: 1, failed: 0, errors: [] };
    },
    confirmResult: true,
  });

  const { node, fields } = buildCoreDom([]);
  h.view.mount(node, { blocks: [] });

  await fields["#coreExtractBtn"].trigger("click");

  assert.deepEqual(h.apiGets, ["/core-memory/distill/preview"]);
  assert.equal(h.confirms.length, 1);
  assert.equal(h.confirms[0].title, "从记忆提炼核心块");
  assert.equal(h.confirms[0].options && h.confirms[0].options.danger, false);
  assert.match(h.confirms[0].message, /\[私聊 · 小明 · 新建\] 喜欢手冲咖啡/);
  assert.match(h.confirms[0].message, /\[群聊 · g100 · 更新\] 周五晚开复盘会/);
  assert.equal(h.confirms[0].confirmLabel, "写入 2 个");

  assert.equal(h.apiPosts.length, 1);
  assert.equal(h.apiPosts[0].url, "/core-memory/distill");
  assert.equal(h.getInvalidated(), 1);
  assert.equal(h.getRefreshed(), 1);
  assert.equal(h.getBusyCount(), 0);
  assert.equal(fields["#coreExtractBtn"].disabled, false);
  assert.equal(h.toasts.at(-1).tone, "ok");
  assert.match(h.toasts.at(-1).msg, /新建 1 个/);
  assert.match(h.toasts.at(-1).msg, /更新 1 个/);
});

test("coreExtractBtn handles empty writable preview and cancel cleanly without posting", async () => {
  const h = loadCoreViewHarness({
    onGet: async () => ({
      ok: true,
      skipped_memories: 3,
      summary: { writable: 0, unchanged: 0, skip_manual: 0, skipped_memories: 3 },
      candidates: [],
    }),
  });
  const { node, fields } = buildCoreDom([]);
  h.view.mount(node, { blocks: [] });
  await fields["#coreExtractBtn"].trigger("click");

  assert.equal(h.confirms.length, 0);
  assert.equal(h.apiPosts.length, 0);
  assert.equal(h.toasts.at(-1).tone, "warn");
  assert.match(h.toasts.at(-1).msg, /已跳过 3 条/);

  // 取消确认时不应发起写请求
  const hCancel = loadCoreViewHarness({
    onGet: async () => ({
      ok: true,
      skipped_memories: 0,
      summary: { writable: 1, create: 1, update: 0, unchanged: 0, skip_manual: 0 },
      candidates: [{ action: "create", scope: "private", target_id: "u1", content: "测试" }],
    }),
    confirmResult: false,
  });
  const domCancel = buildCoreDom([]);
  hCancel.view.mount(domCancel.node, { blocks: [] });
  await domCancel.fields["#coreExtractBtn"].trigger("click");
  assert.equal(hCancel.confirms.length, 1);
  assert.equal(hCancel.apiPosts.length, 0);

  // 部分写入失败时应弹出 warn Toast 且如实展示新建与失败计数
  const hPartial = loadCoreViewHarness({
    onGet: async () => ({
      ok: true,
      skipped_memories: 0,
      summary: { writable: 2, create: 2, update: 0, unchanged: 0, skip_manual: 0 },
      candidates: [
        { action: "create", scope: "private", target_id: "u1", content: "正常事实" },
        { action: "create", scope: "private", target_id: "u2", content: "命中过滤事实" },
      ],
    }),
    onPost: async () => ({
      ok: true,
      created: 1,
      updated: 0,
      unchanged: 0,
      skipped_manual: 0,
      failed: 1,
      errors: [{ target_id: "u2", code: "content_filtered_empty" }],
    }),
    confirmResult: true,
  });
  const domPartial = buildCoreDom([]);
  hPartial.view.mount(domPartial.node, { blocks: [] });
  await domPartial.fields["#coreExtractBtn"].trigger("click");
  assert.equal(hPartial.toasts.at(-1).tone, "warn");
  assert.match(hPartial.toasts.at(-1).msg, /新建 1 个/);
  assert.match(hPartial.toasts.at(-1).msg, /失败 1 个/);
});

test("coreForm validates target_id for private/group, updates required/placeholder on scope change, and catches backend errors with Chinese text", async () => {
  const errCodes = ["missing_target_id", "revision_conflict", "label_conflict", "content_filtered_empty"];
  let callIndex = 0;

  const h = loadCoreViewHarness({
    onPost: async () => {
      const code = errCodes[callIndex++];
      const err = new Error(code);
      err.code = code;
      throw err;
    },
  });

  // 初始 HTML 默认选中 fact，与重置状态保持一致
  const html = h.view.render({ blocks: [] });
  assert.match(html, /<option value="fact" selected>事实<\/option>/);

  const { node, fields } = buildCoreDom([]);
  h.view.mount(node, { blocks: [] });
  assert.equal(fields["#coreKind"].value, "fact");
  assert.equal(fields["#coreTarget"].required, false);

  // 切换到 private -> 必填与占位符联动
  fields["#coreScope"].value = "private";
  await fields["#coreScope"].trigger("change");
  assert.equal(fields["#coreTarget"].required, true);
  assert.match(fields["#coreTarget"].placeholder, /私聊用户 ID/);

  // 空 target_id 提交 -> 前端直接拦截并中文报错
  fields["#coreLabel"].value = "pref";
  fields["#coreContent"].value = "早起";
  fields["#coreTarget"].value = "";
  await fields["#coreForm"].trigger("submit", { preventDefault() {} });
  assert.equal(h.apiPosts.length, 0);
  assert.equal(h.toasts.at(-1).tone, "error");
  assert.equal(h.toasts.at(-1).msg, "私聊或群聊作用域必须填写目标 ID");
  assert.equal(fields["#coreTarget"].focused, true);

  // 切换到 group 填上 target_id，验证后端各类错误码都被捕获且转中文，不抛未捕获异常
  fields["#coreScope"].value = "group";
  await fields["#coreScope"].trigger("change");
  assert.equal(fields["#coreTarget"].required, true);
  assert.match(fields["#coreTarget"].placeholder, /群聊 ID/);
  fields["#coreTarget"].value = "g1";

  for (const code of errCodes) {
    await fields["#coreForm"].trigger("submit", { preventDefault() {} });
    assert.equal(h.getBusyCount(), 0);
    assert.equal(h.toasts.at(-1).tone, "error");
    assert.equal(h.toasts.at(-1).msg, "保存失败：" + h.exports.CORE_ERROR_TEXT[code]);
  }
});

test("editing an existing block preserves hidden metadata fields (target_name, platform, session_id, valid_from, valid_to) and renders ownership/status badges", async () => {
  const existingBlocks = [
    {
      id: "core-1",
      revision: 3,
      label: "routine",
      kind: "state",
      scope: "private",
      target_id: "u1",
      target_name: "林林",
      bot_id: "bot_main",
      persona_id: "persona_a",
      platform: "qq",
      session_id: "qq:FriendMessage:u1",
      content: "早上八点起床",
      priority: 80,
      enabled: true,
      managed_by: "memory_panel_distill",
      source_plugin: "memory_companion_core",
      expired: true,
      not_yet_active: false,
      valid_from: "2025-01-01T00:00:00+00:00",
      valid_to: "2025-12-31T23:59:59+00:00",
    },
    {
      id: "core-auto",
      revision: 1,
      label: "长期记忆·群聊·qq",
      kind: "fact",
      scope: "group",
      target_id: "g88",
      target_name: "",
      bot_id: "bot_main",
      persona_id: "",
      platform: "qq",
      session_id: "qq:GroupMessage:g88",
      content: "群内固定活动",
      priority: 60,
      enabled: false,
      managed_by: "auto_distillation",
      source_plugin: "memory_companion_core_auto",
      expired: false,
      not_yet_active: true,
    },
  ];

  const h = loadCoreViewHarness({
    onPost: async () => ({ ok: true, id: "core-1", revision: 4 }),
  });

  // 列表行包含归属与状态徽章
  const rendered = h.view.render({ blocks: existingBlocks });
  assert.match(rendered, />林林</);
  assert.match(rendered, />Bot:bot_main</);
  assert.match(rendered, />人格:persona_a</);
  assert.match(rendered, />面板提炼</);
  assert.match(rendered, />已过期</);
  assert.match(rendered, />g88</);
  assert.match(rendered, />自动沉淀</);
  assert.match(rendered, />未生效</);
  assert.match(rendered, />已停用</);

  const { node, fields, rows } = buildCoreDom(existingBlocks);
  h.view.mount(node, { blocks: existingBlocks });

  // 点击选中已有块，修改内容并保存 -> 5 个隐藏字段完整保留
  await rows[0].trigger("click");
  fields["#coreContent"].value = "早上七点半起床";
  await fields["#coreForm"].trigger("submit", { preventDefault() {} });

  assert.equal(h.apiPosts.length, 1);
  const savedPayload = h.apiPosts[0].payload;
  assert.equal(savedPayload.id, "core-1");
  assert.equal(savedPayload.expected_revision, 3);
  assert.equal(savedPayload.content, "早上七点半起床");
  assert.equal(savedPayload.target_name, "林林");
  assert.equal(savedPayload.platform, "qq");
  assert.equal(savedPayload.session_id, "qq:FriendMessage:u1");
  assert.equal(savedPayload.valid_from, "2025-01-01T00:00:00+00:00");
  assert.equal(savedPayload.valid_to, "2025-12-31T23:59:59+00:00");

  // 变更 target_id 时不得把原对象的 target_name/platform/session_id 串写给新对象
  await rows[0].trigger("click");
  fields["#coreTarget"].value = "u2";
  await fields["#coreForm"].trigger("submit", { preventDefault() {} });
  const reboundPayload = h.apiPosts[1].payload;
  assert.equal(reboundPayload.target_id, "u2");
  assert.equal(reboundPayload.target_name, undefined);
  assert.equal(reboundPayload.platform, undefined);
  assert.equal(reboundPayload.session_id, undefined);
  assert.equal(reboundPayload.valid_from, "2025-01-01T00:00:00+00:00");
  assert.equal(reboundPayload.valid_to, "2025-12-31T23:59:59+00:00");
});

"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const LEGACY_HTML = path.join(PANEL_DIR, "legacy.html");
const PEOPLE_HTML = path.join(PANEL_DIR, "people.html");
const BRAND_CSS = path.join(PANEL_DIR, "brand-icon.css");
const BRAND_JS = path.join(PANEL_DIR, "brand-icon.js");
const APP_JS = path.join(PANEL_DIR, "app.js");

const brandIcon = require(BRAND_JS);

function createFakeElement(tag) {
  const attrs = {};
  const listeners = {};
  const classSet = new Set();
  const el = {
    tagName: String(tag || "div").toUpperCase(),
    id: "",
    get className() {
      return Array.from(classSet).join(" ");
    },
    set className(val) {
      classSet.clear();
      String(val || "")
        .split(/\s+/)
        .filter(Boolean)
        .forEach((c) => classSet.add(c));
    },
    hidden: false,
    disabled: false,
    textContent: "",
    innerHTML: "",
    value: "",
    checked: false,
    dataset: {},
    children: [],
    parentNode: null,
    get firstChild() {
      return this.children[0] || null;
    },
    classList: {
      add: (...cls) => cls.forEach((c) => classSet.add(c)),
      remove: (...cls) => cls.forEach((c) => classSet.delete(c)),
      contains: (c) => classSet.has(c),
    },
    setAttribute: (k, v) => {
      attrs[k] = String(v);
      if (k === "id") el.id = String(v);
    },
    getAttribute: (k) => (Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null),
    removeAttribute: (k) => {
      delete attrs[k];
    },
    appendChild: (child) => {
      child.parentNode = el;
      el.children.push(child);
      return child;
    },
    insertBefore: (child, ref) => {
      child.parentNode = el;
      const idx = ref ? el.children.indexOf(ref) : -1;
      if (idx >= 0) el.children.splice(idx, 0, child);
      else el.children.unshift(child);
      return child;
    },
    removeChild: (child) => {
      const idx = el.children.indexOf(child);
      if (idx >= 0) el.children.splice(idx, 1);
      child.parentNode = null;
      return child;
    },
    querySelector: (sel) => {
      for (const child of el.children) {
        if (sel === ".mc-brand-frame" && child.classList.contains("mc-brand-frame")) return child;
        if (sel === "img.mc-brand-img" && child.tagName === "IMG" && child.classList.contains("mc-brand-img")) return child;
        const deep = child.querySelector(sel);
        if (deep) return deep;
      }
      return null;
    },
    addEventListener: (ev, fn) => {
      listeners[ev] = listeners[ev] || [];
      listeners[ev].push(fn);
    },
    dispatch: (ev, payload) => {
      (listeners[ev] || []).forEach((fn) => fn(payload || {}));
    },
  };
  return el;
}

test("legacy.html 与 people.html 均按版本顺序加载 brand-icon.css 与 brand-icon.js", () => {
  const legacy = fs.readFileSync(LEGACY_HTML, "utf8");
  const people = fs.readFileSync(PEOPLE_HTML, "utf8");

  const legAppCss = /href="\.\/app\.css\?v=([^"]+)"/.exec(legacy);
  const legBiCss = /href="\.\/brand-icon\.css\?v=([^"]+)"/.exec(legacy);
  const legSearchJs = /src="\.\/search-engine\.js\?v=([^"]+)"/.exec(legacy);
  const legBiJs = /src="\.\/brand-icon\.js\?v=([^"]+)"/.exec(legacy);
  const legAppJs = /src="\.\/app\.js\?v=([^"]+)"/.exec(legacy);

  assert.ok(legAppCss && legBiCss && legSearchJs && legBiJs && legAppJs);
  assert.equal(legBiCss[1], legAppCss[1]);
  assert.equal(legBiJs[1], legAppJs[1]);
  assert.ok(legAppCss.index < legBiCss.index);
  assert.ok(legSearchJs.index < legBiJs.index && legBiJs.index < legAppJs.index);

  const pplCss = /href="\.\/people\.css\?v=([^"]+)"/.exec(people);
  const pplBiCss = /href="\.\/brand-icon\.css\?v=([^"]+)"/.exec(people);
  const pplBiJs = /src="\.\/brand-icon\.js\?v=([^"]+)"/.exec(people);
  const pplJs = /src="\.\/people\.js\?v=([^"]+)"/.exec(people);

  assert.ok(pplCss && pplBiCss && pplBiJs && pplJs);
  assert.equal(pplBiCss[1], pplCss[1]);
  assert.equal(pplBiJs[1], pplJs[1]);
  assert.ok(pplCss.index < pplBiCss.index);
  assert.ok(pplBiJs.index < pplJs.index);
});

test("brand-icon.css 零硬编码色值、零 rgba 字面量，完整覆盖 10 套浅强调暗色板、cinema 与移动端", () => {
  const css = fs.readFileSync(BRAND_CSS, "utf8");
  assert.deepEqual(css.match(/#[0-9a-fA-F]{3,8}\b/g) || [], [], "brand-icon.css 不得硬编码十六进制色值");
  assert.deepEqual(css.match(/\brgba?\s*\(/gi) || [], [], "brand-icon.css 不得使用硬编码 rgb/rgba 字面量");

  for (const palette of [
    "huangbaiyou", "tianpiao", "haitianxia", "yingying", "oubi",
    "shanlan", "qielan", "tuihong", "yuebai", "gupiao",
  ]) {
    assert.ok(css.includes(`[data-palette="${palette}"]:not([data-theme="light"])`), `缺少 ${palette} 浅强调色适配`);
  }
  assert.ok(css.includes('html[data-ui-mode="cinema"]'));
  assert.ok(css.includes("@media (max-width: 640px)"));
  assert.ok(css.includes("@media (prefers-reduced-motion: reduce)"));
  assert.ok(css.includes("touch-action: none"));
});

test("brand-icon.js 禁用原生弹窗与文件前置安全校验准确拦截 SVG/HTML/超限", () => {
  const src = fs.readFileSync(BRAND_JS, "utf8");
  assert.equal(/\b(?:alert|confirm|prompt)\s*\(/.test(src), false);

  assert.deepEqual(brandIcon.validatePickedFile({ name: "avatar.png", type: "image/png", size: 4096 }), {
    ok: true,
    isGif: false,
  });
  assert.deepEqual(brandIcon.validatePickedFile({ name: "anim.gif", type: "image/gif", size: 8192 }), {
    ok: true,
    isGif: true,
  });
  assert.equal(brandIcon.validatePickedFile({ name: "evil.svg", type: "image/svg+xml", size: 100 }).ok, false);
  assert.equal(brandIcon.validatePickedFile({ name: "page.html", type: "text/html", size: 100 }).ok, false);
  assert.equal(brandIcon.validatePickedFile({ name: "zero.png", type: "image/png", size: 0 }).ok, false);
  assert.equal(
    brandIcon.validatePickedFile({ name: "huge.png", type: "image/png", size: brandIcon.MAX_FILE_BYTES + 1 }).ok,
    false
  );
});

test("裁剪画布坐标与拖拽边界钳位在 1x-3x 缩放下始终严密覆盖选区", () => {
  // 400x200 landscape inside 240x240 stage at 1x -> scaled to 480x240, maxOffsetX = 120, maxOffsetY = 0
  const at1x = brandIcon.computeCropDrawRect(400, 200, 240, 1, 999, 999);
  assert.equal(at1x.drawW, 480);
  assert.equal(at1x.drawH, 240);
  assert.equal(at1x.panX, 120);
  assert.equal(at1x.panY, 0);
  assert.ok(at1x.x <= 0 && at1x.x + at1x.drawW >= 240);

  // At 2x zoom -> 960x480, maxOffsetX = 360, maxOffsetY = 120
  const at2x = brandIcon.computeCropDrawRect(400, 200, 240, 2, -500, -500);
  assert.equal(at2x.drawW, 960);
  assert.equal(at2x.drawH, 480);
  assert.equal(at2x.panX, -360);
  assert.equal(at2x.panY, -120);
  assert.ok(at2x.x <= 0 && at2x.x + at2x.drawW >= 240);
  assert.ok(at2x.y <= 0 && at2x.y + at2x.drawH >= 240);

  // Zoom clamped strictly within [1, 3]
  assert.equal(brandIcon.computeCropDrawRect(100, 100, 240, 0.2, 0, 0).zoom, 1);
  assert.equal(brandIcon.computeCropDrawRect(100, 100, 240, 9.5, 0, 0).zoom, 3);
});

test("Ctrl+K 搜索注册表与外观模块入口同时覆盖 legacy.html 与 people.html", () => {
  const legacyEntry = brandIcon.buildSearchEntry({ onPeople: false });
  assert.equal(legacyEntry.key, "brand-icon.customize");
  assert.equal(legacyEntry.focusTarget, "brand-icon");
  assert.ok(legacyEntry.aliases.includes("zdytb"));
  assert.ok(legacyEntry.aliases.includes("左上角图标"));

  const peopleEntry = brandIcon.buildSearchEntry({ onPeople: true });
  assert.equal(peopleEntry.kind, "page");
  assert.equal(peopleEntry.href, "./people.html#brand-icon");

  const appSrc = fs.readFileSync(APP_JS, "utf8");
  assert.ok(appSrc.includes('focusTarget === "brand-icon"'));
  assert.ok(appSrc.includes("data-open-brand-icon"));

  // 图片地址白名单校验：仅放行位图 data URL 与插件页 /api/plug/.../brand-icon 路径
  assert.equal(
    brandIcon.sanitizeBrandImageSrc("data:image/png;base64,iVBORw0KGgo="),
    "data:image/png;base64,iVBORw0KGgo="
  );
  assert.equal(
    brandIcon.sanitizeBrandImageSrc("/api/plug/astrbot_plugin_memory_companion/page/brand-icon?v=abc123"),
    "/api/plug/astrbot_plugin_memory_companion/page/brand-icon?v=abc123"
  );
  assert.equal(brandIcon.sanitizeBrandImageSrc("data:image/svg+xml;base64,PHN2Zz4="), "");
  assert.equal(brandIcon.sanitizeBrandImageSrc("javascript:alert(1)"), "");
  assert.equal(brandIcon.sanitizeBrandImageSrc("https://evil.example/icon.png"), "");
});

test("跨页图标水合、上传 POST 与重置 DELETE 正确携带 CSRF 并同步双端徽章", async () => {
  const src = fs.readFileSync(BRAND_JS, "utf8");
  const brandMark = createFakeElement("span");
  const heartOrb = createFakeElement("span");
  const fetchCalls = [];
  const registeredEntries = [];

  const sandbox = {
    location: { protocol: "http:", pathname: "/pages/legacy.html", search: "", hash: "" },
    localStorage: { store: {}, setItem(k, v) { this.store[k] = v; } },
    MemorySearchEngine: {
      registerPanelSearchEntries: (entries) => registeredEntries.push(...entries),
    },
    fetch: async (url, init) => {
      fetchCalls.push({ url, method: (init && init.method) || "GET", headers: (init && init.headers) || {}, body: init && init.body });
      if (url.endsWith("/ui/csrf")) {
        return { ok: true, status: 200, json: async () => ({ success: true, token: "tok_demo_123", expires_in: 900 }) };
      }
      if (url.includes("/brand-icon/meta")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            success: true,
            custom: true,
            updated_at: "2026-11-30T08:00:00Z",
            mime: "image/png",
            size: 1024,
            url: "/api/plug/astrbot_plugin_memory_companion/page/brand-icon?v=abc123",
          }),
        };
      }
      if (url.endsWith("/brand-icon") && init && init.method === "POST") {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            success: true,
            ok: true,
            custom: true,
            updated_at: "2026-11-30T08:05:00Z",
            mime: "image/png",
            size: 2048,
            url: "/api/plug/astrbot_plugin_memory_companion/page/brand-icon?v=def456",
          }),
        };
      }
      if (url.endsWith("/brand-icon") && init && init.method === "DELETE") {
        return { ok: true, status: 200, json: async () => ({ success: true, ok: true, custom: false }) };
      }
      return { ok: false, status: 404, json: async () => ({ success: false }) };
    },
    document: {
      readyState: "complete",
      activeElement: null,
      body: createFakeElement("body"),
      createElement: (tag) => createFakeElement(tag),
      querySelectorAll: (sel) => (sel.includes(".brand-mark") ? [brandMark, heartOrb] : []),
      getElementById: () => null,
      addEventListener: () => {},
    },
    addEventListener: () => {},
    setTimeout: () => 0,
    URLSearchParams,
    CustomEvent: function CustomEvent(name, init) { this.name = name; this.detail = init && init.detail; },
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(src, sandbox);

  const api = sandbox.MemoryBrandIcon;
  assert.ok(api, "应挂载 window.MemoryBrandIcon");
  assert.ok(registeredEntries.some((e) => e.key === "brand-icon.customize"), "启动时应注册全局 Ctrl+K 搜索项");

  // 1) Hydrate applies custom image to BOTH legacy .brand-mark and people .heart
  const meta = await api.hydrate();
  assert.equal(meta.custom, true);
  assert.equal(brandMark.classList.contains("has-custom-icon"), true);
  assert.equal(heartOrb.classList.contains("has-custom-icon"), true);
  assert.equal(brandMark.getAttribute("role"), "button");
  assert.equal(heartOrb.getAttribute("role"), "button");

  // 2) Save sends POST /brand-icon with CSRF token
  const saved = await api.saveBrandIcon("data:image/png;base64,iVBORw0KGgo=");
  assert.equal(saved.custom, true);
  const postCall = fetchCalls.find((c) => c.method === "POST" && c.url.endsWith("/brand-icon"));
  assert.ok(postCall);
  assert.equal(postCall.headers["X-CSRF-Token"], "tok_demo_123");

  // 3) Reset sends DELETE /brand-icon with CSRF token and clears emblem class
  const cleared = await api.deleteBrandIcon();
  assert.equal(cleared.custom, false);
  const delCall = fetchCalls.find((c) => c.method === "DELETE" && c.url.endsWith("/brand-icon"));
  assert.ok(delCall);
  assert.equal(delCall.headers["X-CSRF-Token"], "tok_demo_123");

  api.applyMetaToTargets(cleared);
  assert.equal(brandMark.classList.contains("has-custom-icon"), false);
  assert.equal(heartOrb.classList.contains("has-custom-icon"), false);
});

test("嵌入式桥接环境优先走 include_data=1 无 401 水合且重置走 bridge.apiPost action:delete；纯 HTTP 405 自动降级 POST", async () => {
  const src = fs.readFileSync(BRAND_JS, "utf8");

  // A) 桥接环境：即使 protocol === "http:"，hydrate 也要带 include_data=1，且 deleteBrandIcon 必须走 bridge.apiPost
  const bridgeGets = [];
  const bridgePosts = [];
  let rawFetchCalled = 0;
  const brandMark = createFakeElement("span");
  const bridgeSandbox = {
    location: { protocol: "http:", pathname: "/pages/legacy.html", search: "", hash: "" },
    localStorage: { setItem: () => {} },
    AstrBotPluginPage: {
      apiGet: async (ep, params) => {
        bridgeGets.push({ ep, params });
        if (ep === "page/ui/csrf") return { success: true, token: "csrf_bridge_1", expires_in: 900 };
        if (ep === "page/brand-icon/meta") {
          return {
            success: true,
            custom: true,
            updated_at: "2026-11-30T08:10:00Z",
            mime: "image/png",
            size: 512,
            url: "/api/plug/astrbot_plugin_memory_companion/page/brand-icon?v=bridge1",
            data_url: "data:image/png;base64,iVBORw0KGgo=",
          };
        }
        return { success: false };
      },
      apiPost: async (ep, body) => {
        bridgePosts.push({ ep, body });
        return { success: true, ok: true, custom: false };
      },
    },
    fetch: async () => {
      rawFetchCalled += 1;
      throw new Error("should not call raw fetch when bridge is present");
    },
    document: {
      readyState: "complete",
      activeElement: null,
      body: createFakeElement("body"),
      createElement: (tag) => createFakeElement(tag),
      querySelectorAll: (sel) => (sel.includes(".brand-mark") ? [brandMark] : []),
      getElementById: () => null,
      addEventListener: () => {},
    },
    addEventListener: () => {},
    setTimeout: () => 0,
    URLSearchParams,
    CustomEvent: function CustomEvent(name, init) { this.name = name; this.detail = init && init.detail; },
  };
  bridgeSandbox.window = bridgeSandbox;
  bridgeSandbox.globalThis = bridgeSandbox;
  vm.createContext(bridgeSandbox);
  vm.runInContext(src, bridgeSandbox);

  const bApi = bridgeSandbox.MemoryBrandIcon;
  const meta = await bApi.hydrate();
  assert.equal(meta.custom, true);
  assert.equal(meta.data_url, "data:image/png;base64,iVBORw0KGgo=");
  assert.ok(
    bridgeGets.some((c) => c.ep === "page/brand-icon/meta" && c.params && c.params.include_data === "1"),
    "桥接环境下 hydrate 必须请求 include_data=1，避免裸 <img> 产生 401 报错"
  );
  const imgEl = brandMark.querySelector("img.mc-brand-img");
  assert.ok(imgEl && imgEl.getAttribute("src") === "data:image/png;base64,iVBORw0KGgo=");

  await bApi.deleteBrandIcon();
  assert.equal(rawFetchCalled, 0, "有桥接时删除不得绕过桥接调裸 fetch DELETE");
  const delPost = bridgePosts.find((c) => c.ep === "page/brand-icon");
  assert.ok(delPost, "桥接删除必须走 bridge.apiPost('page/brand-icon')");
  assert.equal(delPost.body.action, "delete");
  assert.equal(delPost.body.csrf_token, "csrf_bridge_1");

  // B) 纯 HTTP 同源模式：DELETE 返回 405 时自动回退 POST + action:"delete"（保留 CSRF 头与体）
  const httpCalls = [];
  const httpSandbox = {
    location: { protocol: "http:", pathname: "/pages/people.html", search: "", hash: "" },
    localStorage: { setItem: () => {} },
    fetch: async (url, init) => {
      const method = (init && init.method) || "GET";
      httpCalls.push({ url, method, headers: (init && init.headers) || {}, body: init && init.body });
      if (url.endsWith("/ui/csrf")) {
        return { ok: true, status: 200, json: async () => ({ success: true, token: "csrf_http_405", expires_in: 900 }) };
      }
      if (url.endsWith("/brand-icon") && method === "DELETE") {
        return { ok: false, status: 405, json: async () => ({ detail: "Method Not Allowed" }) };
      }
      if (url.endsWith("/brand-icon") && method === "POST") {
        return { ok: true, status: 200, json: async () => ({ success: true, ok: true, custom: false }) };
      }
      return { ok: true, status: 200, json: async () => ({ success: true, custom: false }) };
    },
    document: {
      readyState: "complete",
      activeElement: null,
      body: createFakeElement("body"),
      createElement: (tag) => createFakeElement(tag),
      querySelectorAll: () => [],
      getElementById: () => null,
      addEventListener: () => {},
    },
    addEventListener: () => {},
    setTimeout: () => 0,
    URLSearchParams,
    CustomEvent: function CustomEvent(name, init) { this.name = name; this.detail = init && init.detail; },
  };
  httpSandbox.window = httpSandbox;
  httpSandbox.globalThis = httpSandbox;
  vm.createContext(httpSandbox);
  vm.runInContext(src, httpSandbox);

  const cleared405 = await httpSandbox.MemoryBrandIcon.deleteBrandIcon();
  assert.equal(cleared405.custom, false);
  const delAttempt = httpCalls.find((c) => c.method === "DELETE" && c.url.endsWith("/brand-icon"));
  const postFallback = httpCalls.find((c) => c.method === "POST" && c.url.endsWith("/brand-icon"));
  assert.ok(delAttempt && postFallback, "405 后应自动回退 POST /brand-icon");
  assert.equal(postFallback.headers["X-CSRF-Token"], "csrf_http_405");
  const parsedFallback = JSON.parse(postFallback.body);
  assert.equal(parsedFallback.action, "delete");
  assert.equal(parsedFallback.csrf_token, "csrf_http_405");
});

const BRAND_BOOT_JS = path.join(PANEL_DIR, "brand-icon-boot.js");
const brandBoot = require(BRAND_BOOT_JS);

function createMemoryStorage(initial) {
  const map = new Map(Object.entries(initial || {}));
  return {
    getItem(k) {
      return map.has(k) ? map.get(k) : null;
    },
    setItem(k, v) {
      map.set(String(k), String(v));
    },
    removeItem(k) {
      map.delete(String(k));
    },
    _dump() {
      return Object.fromEntries(map.entries());
    },
  };
}

function createFakeRootElement() {
  const props = new Map();
  return {
    dataset: {},
    style: {
      setProperty(k, v) {
        props.set(String(k), String(v));
      },
      getPropertyValue(k) {
        return props.get(String(k)) || "";
      },
      removeProperty(k) {
        props.delete(String(k));
      },
    },
  };
}

test("Layer 1 首帧预绘引导：legacy.html 与 people.html 在样式表之前建立 data-mc-brand-icon 且严守沙箱安全", () => {
  const legacy = fs.readFileSync(LEGACY_HTML, "utf8");
  const people = fs.readFileSync(PEOPLE_HTML, "utf8");
  const css = fs.readFileSync(BRAND_CSS, "utf8");

  // 1) legacy.html: 内联 <head> 脚本与 body 内同步挂载点均就位
  assert.ok(legacy.includes("mc_brand_icon_cache_v1"));
  assert.ok(legacy.includes("dataset.mcBrandIcon"));
  assert.ok(legacy.includes("__mcBrandIconBootHydrate"));
  assert.ok(
    legacy.indexOf("dataset.mcBrandIcon") < legacy.indexOf('./app.css?v='),
    "legacy.html 首帧图标状态必须在 app.css 之前同步写入"
  );

  // 2) people.html: 零 localStorage/sessionStorage 字面量，先设 loading 再加载同版本 brand-icon-boot.js
  assert.equal(people.includes("localStorage"), false);
  assert.equal(people.includes("sessionStorage"), false);
  const pplCss = /href="\.\/people\.css\?v=([^"]+)"/.exec(people);
  const pplBootJs = /src="\.\/brand-icon-boot\.js\?v=([^"]+)"/.exec(people);
  assert.ok(pplCss && pplBootJs, "people.html 必须加载带版本号的 brand-icon-boot.js");
  assert.equal(pplBootJs[1], pplCss[1], "brand-icon-boot.js 版本号必须与 people.css 严格一致");
  assert.ok(pplBootJs.index < pplCss.index, "brand-icon-boot.js 必须在样式表之前执行");
  assert.ok(people.includes('root.dataset.mcBrandIcon = "loading"'));
  assert.ok(people.includes("__mcBrandIconBootHydrate"));

  // 3) brand-icon.css 必须完整定义 loading / custom 首帧零闪烁与 160ms 显隐规则
  assert.ok(css.includes('html[data-mc-brand-icon="loading"]'));
  assert.ok(css.includes('html[data-mc-brand-icon="custom"]'));
  assert.ok(css.includes(".mc-brand-frame.is-ready"));
  assert.ok(css.includes(".mc-brand-frame.is-instant"));
  assert.ok(css.includes("@keyframes mc-brand-shimmer"));

  // 4) 在 VM 中直接运行 legacy.html 的 <head> 预绘脚本：覆盖 custom / default / cold / corrupt / SecurityError
  const headScriptMatch = legacy.match(/<head>[\s\S]*?<script>([\s\S]*?)<\/script>[\s\S]*?<\/head>/i);
  assert.ok(headScriptMatch, "应提取到 legacy.html 内联 head 引导脚本");
  const headScript = headScriptMatch[1];

  const samplePngData =
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";

  function runLegacyHead(storageImpl) {
    const rootEl = createFakeRootElement();
    const markEl = createFakeElement("span");
    const ctx = {
      location: { search: "" },
      URLSearchParams,
      document: {
        documentElement: rootEl,
        head: { appendChild: () => {} },
        createElement: (tag) => createFakeElement(tag),
        querySelector: (sel) => (sel === ".rail-brand .brand-mark" ? markEl : null),
      },
      window: {
        matchMedia: () => ({ matches: false }),
      },
    };
    Object.defineProperty(ctx.window, "localStorage", {
      configurable: true,
      get: typeof storageImpl === "function" ? storageImpl : () => storageImpl,
    });
    vm.createContext(ctx);
    vm.runInContext(headScript, ctx);
    const hydrated = ctx.window.__mcBrandIconBootHydrate();
    return { rootEl, markEl, boot: ctx.window.__MC_BRAND_ICON_BOOT__, hydrated };
  }

  // 4a) 命中 custom 缓存 -> Frame 1 直接 custom + 注入 <img>
  const customStore = createMemoryStorage({
    mc_brand_icon_cache_v1: JSON.stringify({
      v: 1,
      state: "custom",
      dataUrl: samplePngData,
      imageUrl: "/api/plug/astrbot_plugin_memory_companion/page/brand-icon?v=etag111",
      etag: "etag111",
      updatedAt: "2026-12-01T10:00:00Z",
      size: 67,
    }),
  });
  const warmCustom = runLegacyHead(customStore);
  assert.equal(warmCustom.rootEl.dataset.mcBrandIcon, "custom");
  assert.equal(warmCustom.hydrated, true);
  assert.equal(warmCustom.markEl.classList.contains("has-custom-icon"), true);
  const bootImg = warmCustom.markEl.querySelector("img.mc-brand-img");
  assert.ok(bootImg && bootImg.getAttribute("src") === samplePngData);
  assert.equal(bootImg.dataset.mcBiVersion, "etag111");
  assert.ok(warmCustom.rootEl.style.getPropertyValue("--mc-brand-icon-boot-img").includes(samplePngData));

  // 4b) 命中 default 缓存 -> Frame 1 直接 default，不注入自定义 <img>
  const defaultStore = createMemoryStorage({
    mc_brand_icon_cache_v1: JSON.stringify({ v: 1, state: "default" }),
  });
  const warmDefault = runLegacyHead(defaultStore);
  assert.equal(warmDefault.rootEl.dataset.mcBrandIcon, "default");
  assert.equal(warmDefault.hydrated, false);
  assert.equal(warmDefault.markEl.classList.contains("has-custom-icon"), false);

  // 4c) 冷启动无缓存 -> Frame 1 为 loading 占位，绝不展示默认图标
  const cold = runLegacyHead(createMemoryStorage({}));
  assert.equal(cold.rootEl.dataset.mcBrandIcon, "loading");
  assert.equal(cold.hydrated, false);

  // 4d) 损坏 JSON / XSS SVG 缓存 -> 自动清理脏缓存并安全退回 loading
  const corruptStore = createMemoryStorage({ mc_brand_icon_cache_v1: "{not-json" });
  const corruptRes = runLegacyHead(corruptStore);
  assert.equal(corruptRes.rootEl.dataset.mcBrandIcon, "loading");
  assert.equal(corruptStore.getItem("mc_brand_icon_cache_v1"), null);

  const svgPoisonStore = createMemoryStorage({
    mc_brand_icon_cache_v1: JSON.stringify({
      v: 1,
      state: "custom",
      dataUrl: "data:image/svg+xml;base64,PHN2Zz4=",
      imageUrl: "javascript:alert(1)",
    }),
  });
  const poisonRes = runLegacyHead(svgPoisonStore);
  assert.equal(poisonRes.rootEl.dataset.mcBrandIcon, "loading");
  assert.equal(svgPoisonStore.getItem("mc_brand_icon_cache_v1"), null);

  // 4e) 沙箱禁用 localStorage（SecurityError）-> 不抛错且安全进入 loading
  const sandboxBlocked = runLegacyHead(() => {
    throw new Error("SecurityError: storage blocked");
  });
  assert.equal(sandboxBlocked.rootEl.dataset.mcBrandIcon, "loading");
  assert.equal(sandboxBlocked.hydrated, false);

  // 5) brand-icon-boot.js（people.html 使用）同样完整通过 custom / default / corrupt / oversized 校验
  const peopleRoot = createFakeRootElement();
  const peopleHeart = createFakeElement("span");
  const peopleStorage = createMemoryStorage({
    mc_brand_icon_cache_v1: JSON.stringify({
      v: 1,
      state: "custom",
      dataUrl: samplePngData,
      imageUrl: "/api/plug/astrbot_plugin_memory_companion/page/brand-icon?v=p_etag",
      etag: "p_etag",
      size: 67,
    }),
  });
  const peopleDoc = {
    documentElement: peopleRoot,
    createElement: (tag) => createFakeElement(tag),
    querySelectorAll: () => [peopleHeart],
  };
  const peopleWin = { document: peopleDoc, localStorage: peopleStorage };
  const pBoot = brandBoot.bootstrapDocument(peopleDoc, peopleWin);
  assert.equal(pBoot.state, "custom");
  assert.equal(peopleRoot.dataset.mcBrandIcon, "custom");
  assert.equal(brandBoot.hydrateBootTargets(peopleDoc, peopleWin), true);
  assert.equal(peopleHeart.classList.contains("has-custom-icon"), true);
  assert.equal(peopleHeart.querySelector("img.mc-brand-img").getAttribute("src"), samplePngData);

  // 超大 dataUrl（>180KB）写入缓存时应自动降级仅存 imageUrl + etag，绝不撑爆 localStorage
  const hugeDataUrl = "data:image/png;base64," + "A".repeat(200000);
  const savedLight = brandBoot.writeCache(
    {
      custom: true,
      data_url: hugeDataUrl,
      url: "/api/plug/astrbot_plugin_memory_companion/page/brand-icon?v=biggif",
      size: 160000,
    },
    peopleWin
  );
  assert.ok(savedLight && savedLight.dataUrl === "" && savedLight.imageUrl.includes("v=biggif"));
});

test("Layer 2 零抖动 SWR：相同 etag 零 DOM/src 变更，新版本先离屏解码再切换，坏图回退默认无空白框", async () => {
  const src = fs.readFileSync(BRAND_JS, "utf8");
  const pngV1 =
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";
  const pngV2 =
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==";

  const rootEl = createFakeRootElement();
  const brandMark = createFakeElement("span");
  const storage = createMemoryStorage({
    mc_brand_icon_cache_v1: JSON.stringify({
      v: 1,
      state: "custom",
      dataUrl: pngV1,
      imageUrl: "/api/plug/astrbot_plugin_memory_companion/page/brand-icon?v=ver1",
      etag: "ver1",
      updatedAt: "2026-12-01T09:00:00Z",
      mime: "image/png",
      size: 67,
    }),
  });

  // 模拟 Frame 1 boot 阶段已经同步注入好的 DOM
  const bootDoc = {
    readyState: "complete",
    activeElement: null,
    documentElement: rootEl,
    body: createFakeElement("body"),
    createElement: (tag) => createFakeElement(tag),
    querySelectorAll: (sel) => (sel.includes(".brand-mark") ? [brandMark] : []),
    getElementById: () => null,
    addEventListener: () => {},
  };
  const bootWin = { document: bootDoc, localStorage: storage };
  brandBoot.bootstrapDocument(bootDoc, bootWin);
  brandBoot.hydrateBootTargets(bootDoc, bootWin);

  const bootImg = brandMark.querySelector("img.mc-brand-img");
  assert.ok(bootImg);
  let srcSetCount = 0;
  const origSetAttr = bootImg.setAttribute.bind(bootImg);
  bootImg.setAttribute = (k, v) => {
    if (k === "src") srcSetCount += 1;
    origSetAttr(k, v);
  };
  let removeChildCount = 0;
  const origRemoveChild = brandMark.removeChild.bind(brandMark);
  brandMark.removeChild = (child) => {
    removeChildCount += 1;
    return origRemoveChild(child);
  };

  let serverMeta = {
    success: true,
    custom: true,
    updated_at: "2026-12-01T09:00:00Z",
    mime: "image/png",
    size: 67,
    url: "/api/plug/astrbot_plugin_memory_companion/page/brand-icon?v=ver1",
  };
  const decodedLog = [];

  class FakeImage {
    constructor() {
      this.complete = false;
      this.naturalWidth = 0;
      this._src = "";
    }
    set src(val) {
      this._src = val;
      this.complete = true;
      this.naturalWidth = 1;
      decodedLog.push(val);
    }
    get src() {
      return this._src;
    }
    decode() {
      return Promise.resolve();
    }
  }

  const sandbox = {
    location: { protocol: "http:", pathname: "/pages/legacy.html", search: "", hash: "" },
    localStorage: storage,
    MemoryBrandIconBoot: brandBoot,
    Image: FakeImage,
    fetch: async (url) => {
      if (url.includes("/brand-icon/meta")) {
        return { ok: true, status: 200, json: async () => serverMeta };
      }
      return { ok: false, status: 404, json: async () => ({ success: false }) };
    },
    document: bootDoc,
    addEventListener: () => {},
    setTimeout: () => 0,
    URLSearchParams,
    CustomEvent: function CustomEvent(name, init) {
      this.name = name;
      this.detail = init && init.detail;
    },
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(src, sandbox);

  // 1) 同版本后台复验 -> 零 src 变更、零 removeChild 抖动，且保留缓存 dataUrl
  await sandbox.MemoryBrandIcon.hydrate();
  assert.equal(srcSetCount, 0, "同 etag 后台校验必须做到零 src 写入");
  assert.equal(removeChildCount, 0, "同 etag 后台校验必须做到零 DOM 卸载抖动");
  assert.equal(rootEl.dataset.mcBrandIcon, "custom");
  assert.equal(sandbox.MemoryBrandIcon.getState().meta.data_url, pngV1);

  // 2) 服务端更新为新版本 ver2 -> 先离屏解码再平滑切换，同时刷新 localStorage 缓存
  serverMeta = {
    success: true,
    custom: true,
    updated_at: "2026-12-01T10:30:00Z",
    mime: "image/png",
    size: 68,
    url: "/api/plug/astrbot_plugin_memory_companion/page/brand-icon?v=ver2",
    data_url: pngV2,
  };
  await sandbox.MemoryBrandIcon.hydrate();
  assert.ok(decodedLog.includes(pngV2), "切换新版本前必须完成离屏 decode");
  assert.equal(bootImg.getAttribute("src"), pngV2);
  assert.equal(bootImg.dataset.mcBiVersion, "ver2");
  const updatedCache = JSON.parse(storage.getItem("mc_brand_icon_cache_v1"));
  assert.equal(updatedCache.etag, "ver2");
  assert.equal(updatedCache.dataUrl, pngV2);

  // 3) 触发坏图 error 且服务端已回退默认 -> 清理脏缓存并优雅退回 default，无空白框
  serverMeta = { success: true, custom: false, updated_at: "", mime: "", size: 0, url: "" };
  bootImg.dispatch("error");
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(rootEl.dataset.mcBrandIcon, "default");
  assert.equal(brandMark.classList.contains("has-custom-icon"), false);
  assert.equal(brandMark.querySelector(".mc-brand-frame"), null);
  assert.equal(rootEl.style.getPropertyValue("--mc-brand-icon-boot-img"), "");
  const defaultCache = JSON.parse(storage.getItem("mc_brand_icon_cache_v1"));
  assert.equal(defaultCache.state, "default");
});

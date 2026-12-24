"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const vm = require("node:vm");

let playwright = null;
try {
  playwright = require("playwright");
} catch (_) {
  playwright = null;
}

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const APP_CSS_PATH = path.join(PANEL_DIR, "app.css");
const THEME_TOKENS_CSS_PATH = path.join(PANEL_DIR, "theme-tokens.css");
const PEOPLE_CSS_PATH = path.join(PANEL_DIR, "people.css");
const PEOPLE_HTML_PATH = path.join(PANEL_DIR, "people.html");
const PEOPLE_JS_PATH = path.join(PANEL_DIR, "people.js");
const LEGACY_HTML_PATH = path.join(PANEL_DIR, "legacy.html");
const ACL_CSS_PATH = path.join(PANEL_DIR, "acl.css");
const BOOT_JS_PATH = path.join(PANEL_DIR, "brand-icon-boot.js");

const bootApi = require(BOOT_JS_PATH);

const PALETTES = [
  "huangbaiyou",
  "tianpiao",
  "haitianxia",
  "yingying",
  "oubi",
  "qingming",
  "zipu",
  "shanlan",
  "qielan",
  "tuihong",
  "congqing",
  "yuebai",
  "mocan",
  "gupiao",
];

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

function relativeLuminance(hex) {
  const clean = hex.replace(/^#/, "");
  const parts = [0, 2, 4].map((idx) => parseInt(clean.slice(idx, idx + 2), 16) / 255);
  const lin = parts.map((c) => (c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4)));
  return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2];
}

function contrastRatio(hexA, hexB) {
  const l1 = relativeLuminance(hexA);
  const l2 = relativeLuminance(hexB);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

function parsePaletteBlocks(cssText, requireRootPrefix) {
  const re = requireRootPrefix
    ? /:root\[data-palette="([a-z]+)"\](\[data-theme="light"\])?\s*\{([^}]*)\}/g
    : /\[data-palette="([a-z]+)"\](\[data-theme="light"\])?\s*\{([^}]*)\}/g;
  const out = new Map();
  let m;
  while ((m = re.exec(cssText)) !== null) {
    const key = `${m[1]}:${m[2] ? "light" : "dark"}`;
    const props = {};
    const propRe = /(--[a-z0-9-]+)\s*:\s*([^;]+);/g;
    let pm;
    while ((pm = propRe.exec(m[3])) !== null) {
      props[pm[1]] = pm[2].trim();
    }
    out.set(key, props);
  }
  return out;
}

test("people.css has strictly 0 hardcoded hex/rgba colors and consumes shared theme-tokens.css", () => {
  const peopleCss = fs.readFileSync(PEOPLE_CSS_PATH, "utf8");
  const peopleHtml = fs.readFileSync(PEOPLE_HTML_PATH, "utf8");

  assert.equal(peopleCss.match(/#[0-9a-fA-F]{3,8}\b/g), null, "people.css 不得残留任何硬编码 #hex");
  assert.equal(peopleCss.match(/rgba?\s*\(/g), null, "people.css 不得残留任何硬编码 rgb/rgba");
  assert.equal(peopleCss.includes("0f1218"), false, "people.css 不得残留旧底色 0f1218");
  assert.equal(peopleHtml.includes("#0f1218"), false, "people.html 不得残留旧底色 #0f1218");
  assert.ok(peopleHtml.includes('content="#0b0d12"'), "people.html theme-color 默认暗底必须统一为 #0b0d12");
  assert.ok(peopleHtml.includes("color-scheme: dark"), "people.html 须在首帧样式设置 color-scheme: dark");
  assert.ok(peopleHtml.includes("color-scheme: light"), "people.html 须在首帧样式设置 color-scheme: light");

  const tokensMatch = /href="\.\/theme-tokens\.css\?v=([^"]+)"/.exec(peopleHtml);
  const peopleCssMatch = /href="\.\/people\.css\?v=([^"]+)"/.exec(peopleHtml);
  assert.ok(tokensMatch && peopleCssMatch, "people.html 必须加载同版本 theme-tokens.css 与 people.css");
  assert.equal(tokensMatch[1], peopleCssMatch[1]);
  assert.ok(tokensMatch.index < peopleCssMatch.index, "theme-tokens.css 必须在 people.css 之前加载");
});

test("theme-tokens.css is the single source of truth for all 14 Chinese palettes (deduplicated from app.css) with WCAG AA contrast", () => {
  const appCss = fs.readFileSync(APP_CSS_PATH, "utf8");
  const tokCss = fs.readFileSync(THEME_TOKENS_CSS_PATH, "utf8");
  const legacyHtml = fs.readFileSync(LEGACY_HTML_PATH, "utf8");

  const appPalettes = parsePaletteBlocks(appCss, false);
  const tokPalettes = parsePaletteBlocks(tokCss, true);
  assert.equal(appPalettes.size, 0, "app.css 不应重复定义 14 套色盘块（单一真相源位于 theme-tokens.css）");
  assert.equal(tokPalettes.size, 28, "theme-tokens.css 应含 14 套色盘 × 深浅双态共 28 块");

  const legacyTok = /href="\.\/theme-tokens\.css\?v=([^"]+)"/.exec(legacyHtml);
  const legacyApp = /href="\.\/app\.css\?v=([^"]+)"/.exec(legacyHtml);
  assert.ok(legacyTok && legacyApp && legacyTok.index < legacyApp.index, "legacy.html 必须在 app.css 之前加载 theme-tokens.css");

  // 1) All 14 palettes x dark/light WCAG AA checks + bootApi.PALETTE_BG parity
  for (const key of PALETTES) {
    for (const mode of ["dark", "light"]) {
      const id = `${key}:${mode}`;
      const tokBlock = tokPalettes.get(id);
      assert.ok(tokBlock, `theme-tokens.css 缺少色盘块 ${id}`);
      // Verify bootApi.PALETTE_BG matches CSS --bg
      assert.equal(bootApi.PALETTE_BG[key][mode], tokBlock["--bg"], `bootApi.PALETTE_BG[${key}][${mode}] 须与 --bg 一致`);

      const card = mode === "light" ? tokBlock["--surface"] : tokBlock["--surface-2"];
      const ink = mode === "light" ? tokBlock["--surface"] : tokBlock["--bg"];
      const accentText = mode === "light" ? tokBlock["--accent"] : tokBlock["--accent-2"];
      assert.ok(contrastRatio(tokBlock["--text"], tokBlock["--bg"]) >= 4.5, `${id} text/bg WCAG AA 失败`);
      assert.ok(contrastRatio(tokBlock["--text"], card) >= 4.5, `${id} text/card WCAG AA 失败`);
      assert.ok(contrastRatio(tokBlock["--text-2"], tokBlock["--bg"]) >= 4.5, `${id} dim/bg WCAG AA 失败`);
      assert.ok(contrastRatio(tokBlock["--text-2"], card) >= 4.5, `${id} dim/card WCAG AA 失败`);
      for (const surfaceKey of ["--bg", "--surface", "--surface-2", "--surface-3"]) {
        const ratio = contrastRatio(tokBlock["--text-3"], tokBlock[surfaceKey]);
        assert.ok(
          ratio >= 4.5,
          `${id} --text-3(${tokBlock["--text-3"]}) on ${surfaceKey}(${tokBlock[surfaceKey]}) WCAG AA 失败: ${ratio.toFixed(2)}:1`
        );
      }
      assert.ok(contrastRatio(ink, tokBlock["--accent"]) >= 4.6, `${id} accent-ink/accent WCAG AA >= 4.6:1 失败`);
      if (mode === "light") {
        assert.ok(
          contrastRatio(tokBlock["--bg"], tokBlock["--accent"]) >= 4.6,
          `${id} --bg(${tokBlock["--bg"]})/--accent(${tokBlock["--accent"]}) WCAG AA >= 4.6:1 失败`
        );
      }
      assert.ok(contrastRatio(accentText, card) >= 4.5, `${id} accent-text/card WCAG AA 失败`);
      assert.ok(contrastRatio(tokBlock["--accent"], card) >= 3.0, `${id} accent/card UI WCAG AA 失败`);
    }
  }

  // 2) Base default dark & light parity with app.css + strict WCAG AA contrast (>= 4.5:1)
  function parsePropsFromBlock(cssText, selectorPattern) {
    const match = selectorPattern.exec(cssText);
    assert.ok(match, `missing block ${selectorPattern}`);
    const props = {};
    const propRe = /(--[a-z0-9-]+)\s*:\s*([^;]+);/g;
    let pm;
    while ((pm = propRe.exec(match[1])) !== null) {
      props[pm[1]] = pm[2].trim();
    }
    return props;
  }

  const tokDark = parsePropsFromBlock(tokCss, /:root,\s*:root\[data-theme="dark"\]\s*\{([^}]*)\}/);
  const appDark = parsePropsFromBlock(appCss, /:root,\s*\[data-theme="dark"\]\s*\{([^}]*)\}/);
  const tokLight = parsePropsFromBlock(tokCss, /:root\[data-theme="light"\]\s*\{([^}]*)\}/);
  const appLight = parsePropsFromBlock(appCss, /\[data-theme="light"\]\s*\{([^}]*)\}/);

  for (const key of ["--bg", "--surface", "--surface-2", "--surface-3", "--text", "--text-2", "--text-3", "--accent", "--accent-2", "--ok", "--warn", "--danger"]) {
    assert.equal(tokDark[key], appDark[key], `default dark ${key} must match between theme-tokens.css and app.css`);
    assert.equal(tokLight[key], appLight[key], `default light ${key} must match between theme-tokens.css and app.css`);
  }

  for (const surfaceKey of ["--bg", "--surface", "--surface-2", "--surface-3"]) {
    for (const fgKey of ["--text", "--text-2", "--text-3", "--accent-2", "--ok", "--warn"]) {
      const darkRatio = contrastRatio(tokDark[fgKey], tokDark[surfaceKey]);
      assert.ok(
        darkRatio >= 4.5,
        `default dark ${fgKey}(${tokDark[fgKey]}) on ${surfaceKey}(${tokDark[surfaceKey]}) WCAG AA 失败: ${darkRatio.toFixed(2)}:1`
      );
      const lightRatio = contrastRatio(tokLight[fgKey], tokLight[surfaceKey]);
      assert.ok(
        lightRatio >= 4.5,
        `default light ${fgKey}(${tokLight[fgKey]}) on ${surfaceKey}(${tokLight[surfaceKey]}) WCAG AA 失败: ${lightRatio.toFixed(2)}:1`
      );
    }
  }

  for (const expected of [
    "--bg: #0b0d12;",
    "--surface: #101319;",
    "--surface-2: #151a23;",
    "--text: #f2f5fa;",
    "--accent: #7c6cf0;",
    "--bg: #f6f7fa;",
    "--surface: #ffffff;",
    "--text: #101319;",
    "--accent: #6a58e8;",
  ]) {
    assert.ok(tokCss.includes(expected), `theme-tokens.css 缺少基准令牌 ${expected}`);
  }
  assert.ok(contrastRatio("#0b0d12", "#7c6cf0") >= 4.5, "default dark accent-ink/accent WCAG AA 失败");
  assert.ok(contrastRatio("#ffffff", "#6a58e8") >= 4.5, "default light accent-ink/accent WCAG AA 失败");
});

test("MemoryThemeBoot synchronously applies memory_companion_theme/palette/density, sets color-scheme, and survives sandbox SecurityError", () => {
  function runBoot({ search = "", storage = {}, presetTheme = "", presetPalette = "", preferLight = false, blockStorage = false }) {
    const rootEl = {
      dataset: {},
      style: { colorScheme: "", setProperty() {}, removeProperty() {} },
    };
    if (presetTheme) rootEl.dataset.theme = presetTheme;
    if (presetPalette) rootEl.dataset.palette = presetPalette;
    let metaColor = "#0b0d12";
    const doc = {
      documentElement: rootEl,
      querySelector(sel) {
        if (sel === 'meta[name="theme-color"]') {
          return {
            setAttribute(k, v) {
              if (k === "content") metaColor = v;
            },
          };
        }
        return null;
      },
    };
    const win = {
      document: doc,
      location: { search },
      matchMedia: (q) => ({ matches: preferLight && String(q).includes("light") }),
    };
    if (blockStorage) {
      Object.defineProperty(win, "localStorage", {
        get() {
          throw new Error("SecurityError: blocked by sandbox");
        },
      });
    } else {
      win.localStorage = createMemoryStorage(storage);
    }
    const result = bootApi.bootstrapTheme(doc, win);
    return { result, rootEl, metaColor, win };
  }

  // 1) Console switched to light + yingying -> people.html without query params boots light + yingying immediately
  const fromConsole = runBoot({
    storage: {
      memory_companion_theme: "light",
      memory_companion_palette: "yingying",
      memory_companion_density: "compact",
    },
    presetTheme: "dark", // even if inline head fell back to dark before boot script ran
  });
  assert.equal(fromConsole.rootEl.dataset.theme, "light");
  assert.equal(fromConsole.rootEl.dataset.palette, "yingying");
  assert.equal(fromConsole.rootEl.dataset.density, "compact");
  assert.equal(fromConsole.rootEl.style.colorScheme, "light");
  assert.equal(fromConsole.metaColor, "#f6f3f5");

  // 2) URL ?theme=dark&palette=tianpiao overrides storage
  const urlOverride = runBoot({
    search: "?theme=dark&palette=tianpiao",
    storage: {
      memory_companion_theme: "light",
      memory_companion_palette: "yingying",
    },
  });
  assert.equal(urlOverride.rootEl.dataset.theme, "dark");
  assert.equal(urlOverride.rootEl.dataset.palette, "tianpiao");
  assert.equal(urlOverride.rootEl.style.colorScheme, "dark");
  assert.equal(urlOverride.metaColor, "#090e0c");

  // 3) Invalid / malicious palette in storage is rejected cleanly
  const badPalette = runBoot({
    storage: {
      memory_companion_theme: "dark",
      memory_companion_palette: '"><script>alert(1)</script>',
    },
  });
  assert.equal(badPalette.rootEl.dataset.palette, undefined);
  assert.equal(badPalette.metaColor, "#0b0d12");

  // 4) Sandboxed iframe where localStorage throws SecurityError -> zero error, falls back cleanly
  const sandboxed = runBoot({
    search: "?theme=light",
    blockStorage: true,
  });
  assert.equal(sandboxed.rootEl.dataset.theme, "light");
  assert.equal(sandboxed.rootEl.style.colorScheme, "light");
  assert.equal(sandboxed.metaColor, "#f6f7fa");

  // 5) writeTheme / writePalette / writeDensity round-trip safely and no-op under sandbox
  assert.equal(bootApi.writeTheme("light", sandboxed.win), false);
  assert.equal(bootApi.writePalette("yuebai", sandboxed.win), false);
  assert.equal(bootApi.writeDensity("compact", sandboxed.win), false);

  const writableWin = runBoot({}).win;
  assert.equal(bootApi.writeTheme("light", writableWin), true);
  assert.equal(bootApi.writePalette("yuebai", writableWin), true);
  assert.equal(bootApi.writeDensity("compact", writableWin), true);
  assert.equal(bootApi.readTheme(writableWin), "light");
  assert.equal(bootApi.readPalette(writableWin), "yuebai");
  assert.equal(bootApi.readDensity(writableWin), "compact");
  assert.equal(bootApi.writePalette("", writableWin), true);
  assert.equal(bootApi.readPalette(writableWin), "");
});

test("people.js syncs theme/palette/density via MemoryThemeBoot while keeping 0 raw localStorage/sessionStorage", async () => {
  const peopleHtml = fs.readFileSync(PEOPLE_HTML_PATH, "utf8");
  const peopleJs = fs.readFileSync(PEOPLE_JS_PATH, "utf8");
  assert.equal(peopleHtml.includes("localStorage"), false);
  assert.equal(peopleHtml.includes("sessionStorage"), false);
  assert.equal(peopleJs.includes("localStorage"), false);
  assert.equal(peopleJs.includes("sessionStorage"), false);

  const writes = [];
  const themeBootStub = {
    writeTheme(v) { writes.push(["theme", v]); },
    writePalette(v) { writes.push(["palette", v]); },
    writeDensity(v) { writes.push(["density", v]); },
  };
  const nodes = {};
  const makeNode = (id) => {
    const attrs = {};
    const listeners = {};
    return {
      id,
      hidden: false,
      innerHTML: "",
      textContent: "",
      value: "",
      attrs,
      addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
      dispatch(type, evt) { (listeners[type] || []).forEach((fn) => fn(evt || {})); },
      setAttribute(k, v) { attrs[k] = String(v); },
      getAttribute(k) { return attrs[k]; },
      querySelectorAll() { return []; },
      focus() {},
    };
  };
  const root = { dataset: { theme: "light", palette: "yingying", density: "compact" }, style: { colorScheme: "light" } };
  const bridge = {
    onContext() { return () => {}; },
    apiGet(endpoint) {
      if (endpoint === "page/ui-preferences") {
        return Promise.resolve({ success: true, data: { palette: "tianpiao", density: "compact", dark_mode: false, dark_mode_saved: true } });
      }
      if (endpoint === "page/ui/csrf") return Promise.resolve({ success: true, data: { token: "tok", expires_in: 900 } });
      if (endpoint === "page/people") return Promise.resolve({ success: true, data: { items: [], bots: [], total: 0 } });
      if (endpoint === "page/maintenance/summary_status") return Promise.resolve({ success: true, data: { status: null } });
      return Promise.resolve({ success: true, data: {} });
    },
    apiPost() { return Promise.resolve({ success: true, data: {} }); },
  };
  const ctx = vm.createContext({
    location: { search: "", origin: "null" },
    URLSearchParams,
    setTimeout,
    clearTimeout,
    document: {
      documentElement: root,
      getElementById(id) { return nodes[id] || (nodes[id] = makeNode(id)); },
      querySelector() { return null; },
      querySelectorAll() { return []; },
      addEventListener() {},
    },
    window: {
      AstrBotPluginPage: bridge,
      MemoryThemeBoot: themeBootStub,
      addEventListener() {},
    },
  });
  vm.runInContext(peopleJs, ctx);
  await new Promise((r) => setTimeout(r, 30));

  assert.equal(root.dataset.theme, "light");
  assert.equal(root.dataset.palette, "tianpiao");
  assert.equal(root.dataset.density, "compact");
  assert.equal(root.style.colorScheme, "light");
  assert.ok(writes.some(([k, v]) => k === "palette" && v === "tianpiao"));
  assert.ok(writes.some(([k, v]) => k === "theme" && v === "light"));

  // Manual toggle dark -> syncs theme to MemoryThemeBoot
  nodes.themeToggle.dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(root.dataset.theme, "dark");
  assert.equal(root.style.colorScheme, "dark");
  assert.ok(writes.some(([k, v]) => k === "theme" && v === "dark"));
});

test("acl.css defines prefers-reduced-motion and focus-visible rings with zero hardcoded hex colors", () => {
  const css = fs.readFileSync(ACL_CSS_PATH, "utf8");
  assert.equal(css.match(/#[0-9a-fA-F]{3,8}\b/g), null, "acl.css 不得硬编码十六进制颜色");
  assert.ok(css.includes("@media (prefers-reduced-motion: reduce)"), "acl.css 必须包含 prefers-reduced-motion 减动效规则");
  assert.ok(css.includes(".acl-mx-cell:hover {\n    transform: none;") || css.includes(".acl-mx-cell:hover {\r\n    transform: none;"), "减动效下矩阵悬停缩放必须归零");
  for (const sel of [
    ".acl-tab:focus-visible",
    ".acl-win-item:focus-visible",
    ".acl-seg-btn:focus-visible",
    ".acl-mx-cell:focus-visible",
    ".acl-strategy-btn:focus-visible",
    ".acl-isolate-toggle:focus-visible",
  ]) {
    assert.ok(css.includes(sel), `acl.css 缺少焦点可见性规则 ${sel}`);
  }
});

const MIME_BY_EXT = {
  ".html": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".json": "application/json; charset=utf-8",
};

function startPanelMockServer(config) {
  const samplePeople = [
    {
      user_id: "u1",
      display_name: "林晚舟",
      address: "晚舟",
      relation_label: "挚友",
      weight: 92,
      band: "imprint",
      band_label: "烙印在心",
      memory_count: 148,
      imprint_count: 12,
      days_since_last: 0.2,
      top: [
        { id: "m1", content: "那天在雨夜长廊下聊到天亮，约定明年秋天再去看银杏。", tier: "imprint" },
        { id: "m2", content: "偏爱无糖乌龙茶和慢节奏爵士乐。", tier: "important" },
      ],
    },
    {
      user_id: "u2",
      display_name: "非常非常长的测试昵称_SuperLongUsername_2026_CheckNoHorizontalOverflow",
      address: "阿澄",
      relation_label: "同行伙伴",
      weight: 74,
      band: "close",
      band_label: "亲近的人",
      memory_count: 64,
      imprint_count: 2,
      days_since_last: 2,
      top: [
        { id: "m3", content: "一起排查并修复了面板跨页首帧闪屏与色盘同步问题。", tier: "important" },
      ],
    },
  ];

  const server = http.createServer((req, res) => {
    const parsed = new URL(req.url || "/", "http://127.0.0.1");
    const pathname = decodeURIComponent(parsed.pathname);

    if (pathname === "/api/plugin/page/bridge-sdk.js") {
      res.writeHead(200, { "Content-Type": "application/javascript; charset=utf-8" });
      res.end("/* stub bridge-sdk */");
      return;
    }

    if (pathname === "/api/plug/astrbot_plugin_memory_companion/page/ui-preferences") {
      setTimeout(() => {
        res.writeHead(200, { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" });
        res.end(
          JSON.stringify({
            success: true,
            ui_style: "people",
            palette: config.palette,
            dark_mode: config.theme === "dark",
            dark_mode_saved: true,
            density: "comfortable",
            custom_css: "",
          })
        );
      }, Number(config.prefsDelayMs || 0));
      return;
    }

    if (pathname === "/api/plug/astrbot_plugin_memory_companion/page/ui-preferences/save") {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({ success: true }));
      return;
    }

    if (pathname === "/api/plug/astrbot_plugin_memory_companion/page/brand-icon/meta") {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" });
      res.end(JSON.stringify({ success: true, custom: false, updated_at: "", mime: "", size: 0, url: "" }));
      return;
    }

    if (pathname === "/api/plug/astrbot_plugin_memory_companion/page/people") {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({ success: true, state: "ok", items: samplePeople, total: samplePeople.length, bots: [] }));
      return;
    }

    if (pathname === "/api/plug/astrbot_plugin_memory_companion/page/person") {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(
        JSON.stringify({
          success: true,
          state: "ok",
          user_id: "u1",
          display_name: "林晚舟",
          platform: "qq",
          profile: { relation_address: "晚舟", relation_label: "挚友", relation_note: "长句测试备注" },
          weight: { weight: 92, band: "imprint", band_label: "烙印在心" },
          total: 2,
          memories: [
            { id: "m1", content: "那天在雨夜长廊下聊到天亮。", tier: "imprint", memory_type: "fact", occurred_at: "2026-12-01" },
            { id: "m2", content: "偏爱无糖乌龙茶。", tier: "important", memory_type: "fact", occurred_at: "2026-12-02" },
          ],
        })
      );
      return;
    }

    if (pathname === "/api/plug/astrbot_plugin_memory_companion/page/ui/csrf") {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({ success: true, token: "csrf_sync_test", expires_in: 900 }));
      return;
    }

    if (pathname.startsWith("/api/plug/astrbot_plugin_memory_companion/page/")) {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({ success: true, ok: true, items: [], data: {} }));
      return;
    }

    const rel = pathname.replace(/^\/+/, "");
    const abs = path.resolve(PANEL_DIR, rel);
    if (!abs.startsWith(PANEL_DIR) || !fs.existsSync(abs) || fs.statSync(abs).isDirectory()) {
      res.writeHead(404);
      res.end("not found");
      return;
    }
    const ext = path.extname(abs).toLowerCase();
    res.writeHead(200, { "Content-Type": MIME_BY_EXT[ext] || "application/octet-stream" });
    fs.createReadStream(abs).pipe(res);
  });

  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      resolve({ server, baseUrl: `http://127.0.0.1:${addr.port}` });
    });
  });
}

test(
  "Chromium E2E: legacy.html <-> people.html zero first-paint flash across light/dark + Chinese palettes and zero overflow at 1280px/375px",
  { skip: !playwright, timeout: 45000 },
  async () => {
    const config = { theme: "light", palette: "yingying", prefsDelayMs: 220 };
    const { server, baseUrl } = await startPanelMockServer(config);
    let browser = null;
    const pageErrors = [];

    try {
      browser = await playwright.chromium.launch({ headless: true });
      const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
      const page = await context.newPage();
      page.on("pageerror", (err) => pageErrors.push(err.message));

      // Install early frame probe to capture exact theme/palette/bg at DOMContentLoaded before delayed API returns
      await page.addInitScript(() => {
        window.__themeSyncProbe = { firstFrame: null };
        document.addEventListener("DOMContentLoaded", () => {
          const cs = window.getComputedStyle(document.documentElement);
          window.__themeSyncProbe.firstFrame = {
            theme: document.documentElement.dataset.theme || "",
            palette: document.documentElement.dataset.palette || "",
            colorScheme: cs.colorScheme || document.documentElement.style.colorScheme || "",
            bgColor: cs.backgroundColor,
            cssBg: cs.getPropertyValue("--bg").trim().toLowerCase(),
            cssAccent: cs.getPropertyValue("--accent").trim().toLowerCase(),
          };
        });
      });

      // 1) Open legacy.html first, simulate user selecting Light mode + yingying palette
      await page.goto(`${baseUrl}/legacy.html`, { waitUntil: "domcontentloaded" });
      await page.evaluate(() => {
        localStorage.setItem("memory_companion_theme", "light");
        localStorage.setItem("memory_companion_palette", "yingying");
      });
      await page.reload({ waitUntil: "domcontentloaded" });
      const legacyLightYingying = await page.evaluate(() => window.__themeSyncProbe.firstFrame);
      assert.equal(legacyLightYingying.theme, "light");
      assert.equal(legacyLightYingying.palette, "yingying");

      // 2) Navigate from legacy.html -> people.html (NO ?theme= query param) while /ui-preferences is delayed 220ms
      await page.goto(`${baseUrl}/people.html`, { waitUntil: "domcontentloaded" });
      const peopleFirstFrame = await page.evaluate(() => window.__themeSyncProbe.firstFrame);
      assert.equal(peopleFirstFrame.theme, "light", "浅色模式跳进 people.html 首帧必须即刻为 light，严禁闪黑");
      assert.equal(peopleFirstFrame.palette, "yingying", "首帧必须即刻命中 yingying 色盘");
      assert.ok(peopleFirstFrame.colorScheme.includes("light"), "首帧必须设置 light color-scheme");
      assert.equal(peopleFirstFrame.bgColor, legacyLightYingying.bgColor, "people.html 与 legacy.html 首帧底色必须 100% 一致");
      assert.equal(peopleFirstFrame.cssAccent, legacyLightYingying.cssAccent, "people.html 与 legacy.html 强调色必须 100% 一致");
      assert.equal(peopleFirstFrame.cssBg, "#f6f3f5");
      assert.equal(peopleFirstFrame.cssAccent, "#cf1c68");

      // Wait for cards to render and verify 1280px zero overflow
      await page.waitForSelector(".card", { timeout: 5000 });
      const overflow1280 = await page.evaluate(() => ({
        scrollW: document.documentElement.scrollWidth,
        clientW: document.documentElement.clientWidth,
      }));
      assert.ok(overflow1280.scrollW <= overflow1280.clientW, `1280px people.html 发生横向溢出: ${JSON.stringify(overflow1280)}`);

      // 3) Check default Dark mode (no palette): unified #0b0d12 & #7c6cf0 between legacy.html and people.html
      config.theme = "dark";
      config.palette = "";
      await page.evaluate(() => {
        localStorage.setItem("memory_companion_theme", "dark");
        localStorage.removeItem("memory_companion_palette");
      });
      await page.goto(`${baseUrl}/legacy.html`, { waitUntil: "domcontentloaded" });
      const legacyDefaultDark = await page.evaluate(() => window.__themeSyncProbe.firstFrame);
      await page.goto(`${baseUrl}/people.html`, { waitUntil: "domcontentloaded" });
      const peopleDefaultDark = await page.evaluate(() => window.__themeSyncProbe.firstFrame);
      assert.equal(peopleDefaultDark.theme, "dark");
      assert.equal(peopleDefaultDark.cssBg, "#0b0d12", "默认暗底必须统一为 #0b0d12");
      assert.equal(peopleDefaultDark.cssAccent, "#7c6cf0", "默认暗色强调色必须统一为 #7c6cf0");
      assert.equal(peopleDefaultDark.bgColor, legacyDefaultDark.bgColor);
      assert.equal(peopleDefaultDark.cssAccent, legacyDefaultDark.cssAccent);

      // 4) Check additional Chinese palettes (huangbaiyou dark, tianpiao light, yuebai dark) for 100% legacy <-> people parity
      for (const [theme, palette, expectedBg, expectedAccent] of [
        ["dark", "huangbaiyou", "#0e0d09", "#fff799"],
        ["light", "tianpiao", "#f3f6f5", "#3a795d"],
        ["dark", "yuebai", "#090c0e", "#d4e5ef"],
      ]) {
        config.theme = theme;
        config.palette = palette;
        await page.evaluate(
          ([t, p]) => {
            localStorage.setItem("memory_companion_theme", t);
            localStorage.setItem("memory_companion_palette", p);
          },
          [theme, palette]
        );
        await page.goto(`${baseUrl}/people.html`, { waitUntil: "domcontentloaded" });
        const snap = await page.evaluate(() => window.__themeSyncProbe.firstFrame);
        assert.equal(snap.theme, theme);
        assert.equal(snap.palette, palette);
        assert.equal(snap.cssBg, expectedBg, `${palette}/${theme} --bg 应为 ${expectedBg}`);
        assert.equal(snap.cssAccent, expectedAccent, `${palette}/${theme} --accent 应为 ${expectedAccent}`);
      }

      // 5) Reverse sync: click theme toggle on people.html (dark -> light), then navigate to legacy.html -> Frame 1 light!
      await page.waitForSelector("#themeToggle", { timeout: 5000 });
      await page.click("#themeToggle");
      const storedThemeAfterToggle = await page.evaluate(() => localStorage.getItem("memory_companion_theme"));
      assert.equal(storedThemeAfterToggle, "light", "people.html 切换主题必须同步回写安全存储供控制台零闪读取");
      config.theme = "light";
      await page.goto(`${baseUrl}/legacy.html`, { waitUntil: "domcontentloaded" });
      const legacyAfterReverse = await page.evaluate(() => window.__themeSyncProbe.firstFrame);
      assert.equal(legacyAfterReverse.theme, "light", "从 people.html 切浅色后返回 legacy.html 首帧必须为 light");

      // 6) Mobile 375px zero horizontal overflow on people.html (with cards + open drawer) and legacy.html
      await page.setViewportSize({ width: 375, height: 812 });
      await page.goto(`${baseUrl}/people.html`, { waitUntil: "domcontentloaded" });
      await page.waitForSelector(".card", { timeout: 5000 });
      const overflow375List = await page.evaluate(() => ({
        scrollW: document.documentElement.scrollWidth,
        clientW: document.documentElement.clientWidth,
      }));
      assert.ok(overflow375List.scrollW <= overflow375List.clientW, `375px people.html 列表发生横向溢出: ${JSON.stringify(overflow375List)}`);

      await page.click(".card");
      await page.waitForSelector("#drawer:not([hidden])", { timeout: 5000 });
      const overflow375Drawer = await page.evaluate(() => ({
        scrollW: document.documentElement.scrollWidth,
        clientW: document.documentElement.clientWidth,
      }));
      assert.ok(overflow375Drawer.scrollW <= overflow375Drawer.clientW, `375px people.html 抽屉发生横向溢出: ${JSON.stringify(overflow375Drawer)}`);

      await page.goto(`${baseUrl}/legacy.html`, { waitUntil: "domcontentloaded" });
      await page.waitForTimeout(150);
      const overflow375Legacy = await page.evaluate(() => ({
        scrollW: document.documentElement.scrollWidth,
        clientW: document.documentElement.clientWidth,
      }));
      assert.ok(overflow375Legacy.scrollW <= overflow375Legacy.clientW, `375px legacy.html 发生横向溢出: ${JSON.stringify(overflow375Legacy)}`);

      assert.deepEqual(pageErrors, [], `Chromium 实测产生未捕获 pageerror: ${pageErrors.join("; ")}`);
    } finally {
      if (browser) await browser.close();
      await new Promise((resolve) => server.close(resolve));
    }
  }
);

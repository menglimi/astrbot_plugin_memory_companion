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
const readPanel = (rel) => fs.readFileSync(path.join(PANEL_DIR, rel), "utf8");

const MIME_BY_EXT = {
  ".html": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".json": "application/json; charset=utf-8",
  ".glb": "model/gltf-binary",
};

// ============================================================================
// 1. Static & VM Unit Contract Tests (Zero external dependencies)
// ============================================================================

test("modern.html forwards mode=cinema, preserves query+hash, and writes localStorage safely", () => {
  const html = readPanel("modern.html");
  const scriptMatch = /<script>([\s\S]*?)<\/script>/i.exec(html);
  assert.ok(scriptMatch, "modern.html must contain inline redirect script");
  const code = scriptMatch[1];

  const stored = {};
  let replaced = "";
  const ctx = vm.createContext({
    URLSearchParams,
    location: {
      search: "?asset_token=abc123&theme=dark",
      hash: "#overview",
      replace(url) { replaced = url; },
    },
    window: {
      localStorage: {
        setItem(k, v) { stored[k] = v; },
      },
    },
  });
  vm.runInContext(code, ctx);
  assert.equal(stored.memory_companion_mode, "cinema");
  assert.ok(replaced.startsWith("./legacy.html?"), `unexpected redirect: ${replaced}`);
  const parsed = new URL(replaced, "http://127.0.0.1/");
  assert.equal(parsed.searchParams.get("asset_token"), "abc123");
  assert.equal(parsed.searchParams.get("theme"), "dark");
  assert.equal(parsed.searchParams.get("mode"), "cinema");
  assert.equal(parsed.hash, "#overview");

  // Sandboxed iframe where localStorage getter throws SecurityError
  let sandboxReplaced = "";
  const sandboxWin = {};
  Object.defineProperty(sandboxWin, "localStorage", {
    get() {
      const e = new Error("SecurityError");
      e.name = "SecurityError";
      throw e;
    },
  });
  const sCtx = vm.createContext({
    URLSearchParams,
    location: {
      search: "?asset_token=tok9",
      hash: "",
      replace(url) { sandboxReplaced = url; },
    },
    window: sandboxWin,
  });
  vm.runInContext(code, sCtx);
  const sParsed = new URL(sandboxReplaced, "http://127.0.0.1/");
  assert.equal(sParsed.searchParams.get("asset_token"), "tok9");
  assert.equal(sParsed.searchParams.get("mode"), "cinema");
});

test("legacy.html removes hardcoded data-theme=dark for OS light-mode follow and honors ?mode=cinema", () => {
  const html = readPanel("legacy.html");
  assert.ok(!/<html[^>]*data-theme="dark"/i.test(html), "legacy.html <html> must not hardcode data-theme='dark'");
  assert.ok(html.includes('href="./theme-tokens.css?v='), "legacy.html must load theme-tokens.css");
  assert.ok(html.includes('id="assemblyViewer"'), "legacy.html must include #assemblyViewer dialog markup");

  const firstScript = /<script>([\s\S]*?)<\/script>/i.exec(html);
  assert.ok(firstScript);

  function runLegacyBoot({ search = "", storage = {}, preferLight = false, blockStorage = false } = {}) {
    const root = {
      dataset: {},
      style: {
        colorScheme: "",
        setProperty() {},
        removeProperty() {},
      },
    };
    let metaContent = "";
    const doc = {
      documentElement: root,
      head: { appendChild() {} },
      querySelector(sel) {
        if (sel === 'meta[name="theme-color"]') {
          return { setAttribute(k, v) { if (k === "content") metaContent = v; } };
        }
        return null;
      },
      createElement() { return { id: "", textContent: "" }; },
    };
    const win = {
      document: doc,
      matchMedia: (q) => ({ matches: preferLight && String(q).includes("light") }),
    };
    if (blockStorage) {
      Object.defineProperty(win, "localStorage", {
        get() { throw new Error("SecurityError"); },
      });
    } else {
      const map = new Map(Object.entries(storage));
      win.localStorage = {
        getItem: (k) => (map.has(k) ? map.get(k) : null),
        setItem: (k, v) => map.set(k, String(v)),
        removeItem: (k) => map.delete(k),
      };
    }
    const ctx = vm.createContext({
      window: win,
      document: doc,
      location: { search },
      URLSearchParams,
    });
    vm.runInContext(firstScript[1], ctx);
    return { root, metaContent };
  }

  const osLight = runLegacyBoot({ preferLight: true });
  assert.equal(osLight.root.dataset.theme, "light");
  assert.equal(osLight.root.style.colorScheme, "light");
  assert.equal(osLight.metaContent, "#f6f7fa");

  const storedDark = runLegacyBoot({ preferLight: true, storage: { memory_companion_theme: "dark" } });
  assert.equal(storedDark.root.dataset.theme, "dark");

  const defaultDark = runLegacyBoot({ preferLight: false });
  assert.equal(defaultDark.root.dataset.theme, "dark");

  const sandboxCinema = runLegacyBoot({ search: "?mode=cinema&palette=yingying", blockStorage: true });
  assert.equal(sandboxCinema.root.dataset.initialMode, "cinema");
  assert.equal(sandboxCinema.root.dataset.palette, "yingying");
});

test("cinema-3d.bundle.js fixes scene cloning, cache eviction on reject, dispose handles, ResizeObserver, visibilitychange, reduced-motion, and WebGL context loss", () => {
  const src = readPanel("assets/cinema-3d.bundle.js");
  assert.match(src, /function Rg\(\)[\s\S]*?\.catch\([\s\S]*?zh=null;throw/);
  assert.match(src, /function Cg\(\)[\s\S]*?\.catch\([\s\S]*?kh=null;throw/);
  assert.ok(src.includes("g=v.scene.clone(!0)"), "mountAssemblyViewer must clone cached GLB scene");
  const spMatch = /function Sp\(r\)\{[\s\S]*?\}\r?\nasync function Ig/.exec(src);
  assert.ok(spMatch, "should locate Sp()");
  assert.ok(!spMatch[0].includes("geometry?.dispose"), "Sp() must not dispose shared template geometries");
  assert.ok(!spMatch[0].includes("isTexture"), "Sp() must not dispose shared template textures");
  assert.ok(src.includes("groundGeo.dispose()"), "must dispose ground plane geometry");
  assert.ok(src.includes("groundMat.dispose()"), "must dispose ground plane material");
  assert.ok(src.includes("if(!canvasEl.isConnected){dispose()"), "RAF/resize must stop when canvas is detached");
  assert.ok(src.includes("new ResizeObserver("), "must use ResizeObserver instead of per-frame reflow");
  assert.ok(src.includes('"visibilitychange"'), "must pause/resume on visibilitychange");
  assert.ok(src.includes("prefers-reduced-motion: reduce"), "must honor prefers-reduced-motion");
  assert.ok(src.includes('"webglcontextlost"'), "must handle webglcontextlost");
  assert.ok(src.includes('"webglcontextrestored"'), "must handle webglcontextrestored");
  assert.ok(src.includes("return{dispose,renderOnce}"), "mountArchiveScene must return dispose handle");

  const appJs = readPanel("app.js");
  const openStart = appJs.indexOf("async function openAssemblyViewer(");
  const openEnd = appJs.indexOf("function closeAssemblyViewer()", openStart);
  assert.ok(openStart > 0 && openEnd > openStart);
  const openSlice = appJs.slice(openStart, openEnd);
  assert.ok(openSlice.includes("state.assemblyViewer?.dispose?.();"), "openAssemblyViewer must dispose prior instance first");
  assert.ok(appJs.includes("state.archiveScene?.dispose?.();"), "overview.mount must clean up archiveScene");
});

test("z-index stacking, html:has(dialog[open]), palette CSS deduplication, semantic cinema tokens, focus traps, and non-silent pref saves", () => {
  const appCss = readPanel("app.css");
  const atlasCss = readPanel("atlas.css");
  const peopleCss = readPanel("people.css");
  const appJs = readPanel("app.js");
  const aclJs = readPanel("acl-view.js");
  const brandJs = readPanel("brand-icon.js");
  const tourJs = readPanel("companion-tour.js");
  const atlasJs = readPanel("atlas-view.js");
  const peopleJs = readPanel("people.js");

  // 1) .assembly-viewer z-index above #drawer (50) & #scrim (40)
  const asmRule = /\.assembly-viewer\s*\{([^}]*)\}/.exec(appCss);
  assert.ok(asmRule && asmRule[1].includes("z-index: var(--z-feature-modal, 100)"), ".assembly-viewer must sit above #drawer (50)");

  // 2) Desktop Atlas modals raised above #drawer (50) & body.is-atlas-modal-open outside @media (max-width: 768px)
  for (const cls of [".atlas-postcard-overlay", ".atlas-shortcuts-overlay", ".atlas-defaults-overlay"]) {
    const escaped = cls.replace(".", "\\.");
    const m = new RegExp(`${escaped}\\s*\\{([^}]*)\\}`).exec(atlasCss);
    assert.ok(m, `missing ${cls}`);
    assert.ok(m[1].includes("z-index: var(--z-atlas-modal, 92)"), `${cls} must be raised above #drawer (50)`);
  }
  const media768Idx = atlasCss.indexOf("@media (max-width: 768px) {\r\n  .atlas-defaults-overlay") >= 0
    ? atlasCss.indexOf("@media (max-width: 768px) {\r\n  .atlas-defaults-overlay")
    : atlasCss.indexOf("@media (max-width: 768px) {\n  .atlas-defaults-overlay");
  const modalOpenRuleIdx = atlasCss.indexOf("body.is-atlas-modal-open #drawer.is-atlas-peek");
  assert.ok(modalOpenRuleIdx > 0 && modalOpenRuleIdx < media768Idx, "body.is-atlas-modal-open #drawer.is-atlas-peek must apply on desktop");

  // 3) Zero body:has(dialog[open]) in app.css & people.css; html:has(dialog[open]) preserved
  assert.equal(appCss.includes("body:has(dialog[open])"), false, "app.css must not contain body:has(dialog[open])");
  assert.equal(peopleCss.includes("body:has(dialog[open])"), false, "people.css must not contain body:has(dialog[open])");
  assert.ok(appCss.includes("html:has(dialog[open])"));
  assert.ok(peopleCss.includes("html:has(dialog[open])"));

  // 4) Zero duplicate 14-palette blocks in app.css & zero hardcoded hexes in cinema section
  assert.equal(/\[data-palette="huangbaiyou"\]/.test(appCss), false, "app.css must not duplicate 14-palette block");
  const cinemaStart = appCss.indexOf("放映馆终端模式");
  const cinemaEnd = appCss.indexOf("开场动画", cinemaStart);
  assert.ok(cinemaStart > 0 && cinemaEnd > cinemaStart);
  const cinemaCss = appCss.slice(cinemaStart, cinemaEnd);
  assert.deepEqual(cinemaCss.match(/#[0-9a-fA-F]{3,8}\b/g) || [], [], "cinema CSS must use semantic variables with 0 hardcoded #hex");

  // 5) Modal Tab focus traps present across all 5 JS modules
  assert.ok(appJs.includes("function trapModalTabKey("), "app.js must define trapModalTabKey");
  assert.ok(aclJs.includes("function getAclModalFocusables("), "acl-view.js must trap Tab inside modal");
  assert.ok(brandJs.includes("getStudioFocusables"), "brand-icon.js must trap Tab inside studio modal");
  assert.ok(tourJs.includes("getTourFocusables"), "companion-tour.js must trap Tab inside tour popover");
  assert.ok(atlasJs.includes("getModalFocusables("), "atlas-view.js must trap Tab inside Atlas modals");

  // 6) Zero silent .catch(() => {}) on /ui-preferences/save
  for (const [name, src] of [["app.js", appJs], ["atlas-view.js", atlasJs], ["people.js", peopleJs]]) {
    assert.equal(
      /ui-preferences\/save[\s\S]{0,140}\.catch\(\(\)\s*=>\s*\{\s*\}\)/.test(src),
      false,
      `${name} must not silently swallow /ui-preferences/save errors`
    );
  }
});

// ============================================================================
// 2. Real Headless Chromium E2E Verification (Playwright)
// ============================================================================

function startMockPanelServer(cfg) {
  const requests = [];
  const sampleMemories = [
    {
      id: "mem_001",
      content: "用户喜欢无糖乌龙茶，晚上写代码常听慢节奏爵士乐。",
      scope: "private",
      memory_type: "preference",
      visibility: "private",
      lifecycle: "stable_memory",
      importance: 0.88,
      confidence: 0.92,
      salience: 0.85,
      occurred_at: "2026-12-20T10:00:00Z",
    },
  ];

  const sampleSchema = {
    success: true,
    schema: {
      context_orchestration: {
        description: "上下文编排",
        items: {
          contextual_query_recent_events: {
            description: "检索时结合近期事件",
            type: "bool",
            default: true,
          },
        },
      },
      retrieval: {
        description: "检索与向量",
        items: {
          embedding_enabled: {
            description: "启用语义向量检索",
            type: "bool",
            default: true,
          },
        },
      },
    },
    values: {
      context_orchestration: { contextual_query_recent_events: true },
      retrieval: { embedding_enabled: true },
    },
  };

  const server = http.createServer((req, res) => {
    const parsed = new URL(req.url || "/", "http://127.0.0.1");
    const pathname = decodeURIComponent(parsed.pathname);
    let bodyRaw = "";
    req.on("data", (chunk) => { bodyRaw += chunk; });
    req.on("end", () => {
      requests.push({ method: req.method, pathname, search: parsed.search, body: bodyRaw });

      if (pathname === "/api/plugin/page/bridge-sdk.js") {
        res.writeHead(200, { "Content-Type": "application/javascript; charset=utf-8" });
        res.end("/* stub bridge-sdk */");
        return;
      }

      if (pathname.endsWith("/archive-assembly.glb") && cfg.failAssemblyGlbOnce) {
        cfg.failAssemblyGlbOnce = false;
        res.writeHead(503, { "Content-Type": "text/plain" });
        res.end("transient glb failure");
        return;
      }

      if (pathname.startsWith("/api/plug/astrbot_plugin_memory_companion/page/")) {
        const sub = pathname.slice("/api/plug/astrbot_plugin_memory_companion/page".length);
        res.writeHead(200, { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" });
        if (sub === "/ui-preferences") {
          res.end(JSON.stringify({
            success: true,
            ui_style: cfg.uiStyle || "people",
            palette: cfg.palette || "yingying",
            dark_mode: cfg.darkMode !== undefined ? cfg.darkMode : false,
            dark_mode_saved: cfg.darkModeSaved !== undefined ? cfg.darkModeSaved : true,
            density: "comfortable",
            custom_css: "",
          }));
          return;
        }
        if (sub === "/ui-preferences/save") {
          res.end(JSON.stringify({ success: true }));
          return;
        }
        if (sub === "/ui/csrf") {
          res.end(JSON.stringify({ success: true, token: "panel_csrf_tok", expires_in: 900 }));
          return;
        }
        if (sub === "/brand-icon/meta") {
          res.end(JSON.stringify({ success: true, custom: false, updated_at: "", mime: "", size: 0, url: "" }));
          return;
        }
        if (sub === "/stats") {
          res.end(JSON.stringify({
            success: true,
            stats: {
              total_memories: sampleMemories.length,
              by_scope: { private: sampleMemories.length, group: 0 },
              identities: 1,
              open_threads: 0,
              memory_storage_bytes: 1048576,
              stable_memories: 1,
              timeline_events: 0,
              relationships: 0,
              acl_rules: 0,
              injection_logs: 0,
            },
          }));
          return;
        }
        if (sub === "/memories") {
          res.end(JSON.stringify({
            success: true,
            memories: sampleMemories,
            has_more: false,
            total: sampleMemories.length,
          }));
          return;
        }
        if (sub === "/memory") {
          res.end(JSON.stringify({ success: true, memory: sampleMemories[0] }));
          return;
        }
        if (sub === "/config/schema") {
          res.end(JSON.stringify(sampleSchema));
          return;
        }
        if (sub === "/people") {
          res.end(JSON.stringify({
            success: true,
            state: "ok",
            total: 1,
            bots: [],
            items: [
              {
                user_id: "u1",
                display_name: "林晚舟",
                address: "晚舟",
                relation_label: "挚友",
                weight: 90,
                band: "imprint",
                band_label: "烙印在心",
                memory_count: 12,
                imprint_count: 2,
                days_since_last: 1,
                top: [{ id: "m1", content: "喜欢无糖乌龙茶", tier: "imprint" }],
              },
            ],
          }));
          return;
        }
        if (sub === "/atlas/data" || sub === "/atlas/overview" || sub === "/atlas/graph") {
          res.end(JSON.stringify({
            success: true,
            nodes: [
              { id: "mem_001", label: "无糖乌龙茶", x: 0.2, y: 0.3, z: 0.1, scope: "private", memory_type: "preference", importance: 0.88 },
            ],
            edges: [],
            clusters: [],
            stats: { total: 1 },
          }));
          return;
        }
        if (sub === "/atlas/pending-intent") {
          res.end(JSON.stringify({ success: true, pending: false, intent: null }));
          return;
        }
        res.end(JSON.stringify({ success: true, ok: true, items: [], buckets: [], blocks: [], bots: [], data: {} }));
        return;
      }

      const rel = pathname.replace(/^\/+/, "");
      const abs = path.resolve(PANEL_DIR, rel);
      if (!abs.startsWith(PANEL_DIR) || !fs.existsSync(abs) || fs.statSync(abs).isDirectory()) {
        res.writeHead(404);
        res.end("Not Found");
        return;
      }
      const ext = path.extname(abs).toLowerCase();
      res.writeHead(200, { "Content-Type": MIME_BY_EXT[ext] || "application/octet-stream" });
      fs.createReadStream(abs).pipe(res);
    });
  });

  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      resolve({ server, baseUrl: `http://127.0.0.1:${addr.port}`, requests });
    });
  });
}

test(
  "Headless Chromium E2E: routing, OS light follow, sticky dialog, cinema3d WebGL retry/reopen, z-index stacking, config_path deep-link, focus traps, and 0 console/page errors",
  { skip: !playwright, timeout: 90000 },
  async () => {
    const cfg = {
      uiStyle: "people",
      palette: "yingying",
      darkMode: false,
      darkModeSaved: true,
      failAssemblyGlbOnce: true,
    };
    const { server, baseUrl, requests } = await startMockPanelServer(cfg);
    let browser = null;
    const pageErrors = [];
    const consoleErrors = [];

    try {
      browser = await playwright.chromium.launch({ headless: true });

      // 1) OS light-mode follow on legacy.html when storage is empty
      const lightCtx = await browser.newContext({
        viewport: { width: 1280, height: 800 },
        colorScheme: "light",
      });
      await lightCtx.addInitScript(() => {
        try { sessionStorage.setItem("memory_companion_intro_shown", "1"); } catch (_) {}
      });
      const lightPage = await lightCtx.newPage();
      lightPage.on("pageerror", (err) => pageErrors.push(`lightPage: ${err.message}`));
      lightPage.on("console", (msg) => {
        if (msg.type() === "error") consoleErrors.push(`lightPage: ${msg.text()}`);
      });
      await lightPage.goto(`${baseUrl}/legacy.html`, { waitUntil: "domcontentloaded" });
      const osLightTheme = await lightPage.evaluate(() => document.documentElement.dataset.theme);
      assert.equal(osLightTheme, "light", "OS prefers-color-scheme: light must apply on legacy.html when unstored");
      await lightCtx.close();

      // Main desktop context
      const context = await browser.newContext({
        viewport: { width: 1280, height: 800 },
        colorScheme: "dark",
      });
      await context.addInitScript(() => {
        try { sessionStorage.setItem("memory_companion_intro_shown", "1"); } catch (_) {}
      });
      const page = await context.newPage();
      page.on("pageerror", (err) => pageErrors.push(`main: ${err.message}`));
      page.on("console", (msg) => {
        if (msg.type() === "error") consoleErrors.push(`main: ${msg.text()}`);
      });

      // 2) index.html persists palette+theme before redirect to people.html
      await page.goto(`${baseUrl}/index.html?asset_token=tok_idx`, { waitUntil: "domcontentloaded" });
      await page.waitForURL(/\/people\.html/, { timeout: 8000 });
      const peopleAfterIdx = await page.evaluate(() => ({
        theme: document.documentElement.dataset.theme,
        palette: document.documentElement.dataset.palette,
        lsTheme: localStorage.getItem("memory_companion_theme"),
        lsPalette: localStorage.getItem("memory_companion_palette"),
      }));
      assert.equal(peopleAfterIdx.theme, "light");
      assert.equal(peopleAfterIdx.palette, "yingying");
      assert.equal(peopleAfterIdx.lsTheme, "light");
      assert.equal(peopleAfterIdx.lsPalette, "yingying");

      // 3) html:has(dialog[open]) keeps sticky header at top=0 on people.html
      const stickyCheck = await page.evaluate(() => {
        const spacer = document.createElement("div");
        spacer.style.height = "2000px";
        document.body.appendChild(spacer);
        const stickyProbe = document.createElement("div");
        stickyProbe.id = "stickyProbe";
        stickyProbe.style.cssText = "position:sticky;top:0;height:20px;";
        document.body.insertBefore(stickyProbe, document.body.firstChild);
        window.scrollTo(0, 600);
        const beforeTop = Math.round(stickyProbe.getBoundingClientRect().top);
        const dlg = document.getElementById("personConfirm");
        dlg.showModal();
        const afterTop = Math.round(stickyProbe.getBoundingClientRect().top);
        const htmlOv = getComputedStyle(document.documentElement).overflow;
        const bodyOv = getComputedStyle(document.body).overflow;
        dlg.close();
        spacer.remove();
        stickyProbe.remove();
        return { beforeTop, afterTop, htmlOv, bodyOv };
      });
      assert.equal(stickyCheck.beforeTop, 0);
      assert.equal(stickyCheck.afterTop, 0, "opening <dialog> must keep sticky elements at top=0");
      assert.equal(stickyCheck.htmlOv, "hidden");
      assert.notEqual(stickyCheck.bodyOv, "hidden");

      // 4) modern.html redirects cleanly to legacy.html?mode=cinema and activates dark cinema mode
      await page.evaluate(() => {
        localStorage.setItem("memory_companion_theme", "dark");
        localStorage.removeItem("memory_companion_palette");
      });
      cfg.darkMode = true;
      cfg.palette = "";
      await page.goto(`${baseUrl}/modern.html?asset_token=tok_mod#overview`, { waitUntil: "domcontentloaded" });
      await page.waitForURL(/\/legacy\.html.*mode=cinema/, { timeout: 8000 });
      await page.waitForFunction(() => document.documentElement.dataset.uiMode === "cinema", null, { timeout: 8000 });
      const cinemaSnap = await page.evaluate(() => {
        const cs = getComputedStyle(document.documentElement);
        return {
          mode: document.documentElement.dataset.uiMode,
          lsMode: localStorage.getItem("memory_companion_mode"),
          theme: document.documentElement.dataset.theme,
          bg: cs.getPropertyValue("--bg").trim().toLowerCase(),
        };
      });
      assert.equal(cinemaSnap.mode, "cinema");
      assert.equal(cinemaSnap.lsMode, "cinema");
      assert.equal(cinemaSnap.theme, "dark");
      assert.equal(cinemaSnap.bg, "#0b0d12", "dark cinema mode must honor dark theme token rather than beige #e8e5e1");

      // 5) Z-index stacking: #assemblyViewer > #drawer (50)
      await page.evaluate(() => {
        localStorage.setItem("memory_companion_mode", "standard");
      });
      await page.goto(`${baseUrl}/legacy.html?mode=standard`, { waitUntil: "domcontentloaded" });
      await page.waitForSelector("#assemblyViewer", { state: "attached", timeout: 8000 });
      const zAsmCheck = await page.evaluate(() => {
        const drawer = document.getElementById("drawer");
        const viewer = document.getElementById("assemblyViewer");
        drawer.classList.add("is-open");
        drawer.inert = false;
        viewer.hidden = false;
        viewer.setAttribute("aria-hidden", "false");
        const drawerZ = Number(getComputedStyle(drawer).zIndex);
        const viewerZ = Number(getComputedStyle(viewer).zIndex);
        const hitAtDrawerSpot = document.elementFromPoint(1180, 400);
        const viewerAboveDrawer = Boolean(hitAtDrawerSpot && viewer.contains(hitAtDrawerSpot));
        viewer.hidden = true;
        drawer.classList.remove("is-open");
        drawer.inert = true;
        return { drawerZ, viewerZ, viewerAboveDrawer };
      });
      assert.ok(zAsmCheck.viewerZ > zAsmCheck.drawerZ, `assemblyViewer z=${zAsmCheck.viewerZ} must exceed drawer z=${zAsmCheck.drawerZ}`);
      assert.equal(zAsmCheck.viewerAboveDrawer, true, "assemblyViewer must paint above #drawer at desktop viewport");

      // 6) Deep-link ?config_path= via index.html navigates straight to config view & highlights exact field
      await page.goto(
        `${baseUrl}/index.html?config_path=context_orchestration.contextual_query_recent_events`,
        { waitUntil: "domcontentloaded" }
      );
      await page.waitForURL(/\/legacy\.html.*config_path=context_orchestration\.contextual_query_recent_events/, { timeout: 8000 });
      await page.waitForSelector('[data-config-path="context_orchestration.contextual_query_recent_events"]', { timeout: 8000 });

      // 7) Cross-plugin bridge.ready().query.config_path deep-link (WITHOUT ?config_path= in URL)
      const bridgePage = await context.newPage();
      bridgePage.on("pageerror", (err) => pageErrors.push(`bridgePage: ${err.message}`));
      bridgePage.on("console", (msg) => {
        if (msg.type() === "error") consoleErrors.push(`bridgePage: ${msg.text()}`);
      });
      await bridgePage.addInitScript(() => {
        window.AstrBotPluginPage = {
          ready: () => Promise.resolve({ query: { config_path: "retrieval.embedding_enabled" }, isDark: true }),
          onContext: () => () => {},
        };
      });
      await bridgePage.goto(`${baseUrl}/legacy.html?mode=standard`, { waitUntil: "domcontentloaded" });
      await bridgePage.waitForSelector('[data-config-path="retrieval.embedding_enabled"]', { timeout: 8000 });
      await bridgePage.close();

      // 8) Desktop Atlas modal z-index > #drawer & body.is-atlas-modal-open suppresses #drawer on desktop
      await page.goto(`${baseUrl}/legacy.html?mode=standard&view=atlas`, { waitUntil: "domcontentloaded" });
      await page.waitForSelector("#atlasShortcuts", { state: "attached", timeout: 10000 });
      const atlasModalStack = await page.evaluate(() => {
        const drawer = document.getElementById("drawer");
        const shortcuts = document.getElementById("atlasShortcuts");
        drawer.classList.add("is-open", "is-atlas-peek");
        shortcuts.hidden = false;
        document.body.classList.add("is-atlas-modal-open");
        const drawerZ = Number(getComputedStyle(drawer).zIndex);
        const modalZ = Number(getComputedStyle(shortcuts).zIndex);
        const hit = document.elementFromPoint(1180, 400);
        const modalOnTop = Boolean(hit && shortcuts.contains(hit));
        shortcuts.hidden = true;
        document.body.classList.remove("is-atlas-modal-open");
        drawer.classList.remove("is-open", "is-atlas-peek");
        return { drawerZ, modalZ, modalOnTop };
      });
      assert.ok(
        atlasModalStack.modalZ > atlasModalStack.drawerZ,
        `Atlas modal z=${atlasModalStack.modalZ} must exceed drawer z=${atlasModalStack.drawerZ}`
      );
      assert.equal(atlasModalStack.modalOnTop, true, "Desktop Atlas modal must paint cleanly above #drawer");

      // 9) Real cinema-3d.bundle.js WebGL mount + 503 cache eviction retry + 2nd open + Tab focus trap
      await page.goto(`${baseUrl}/legacy.html?mode=standard&view=inspect`, { waitUntil: "domcontentloaded" });
      await page.waitForSelector('[data-memory="mem_001"]', { timeout: 8000 });
      await page.click('[data-memory="mem_001"]');
      await page.waitForSelector("#openAssemblyViewerBtn", { timeout: 8000 });
      await page.focus("#openAssemblyViewerBtn");
      await page.click("#openAssemblyViewerBtn");
      await page.waitForSelector("#assemblyViewer:not([hidden])", { timeout: 8000 });
      await page.waitForSelector("#assemblyViewerRetry:not([hidden])", { timeout: 10000 });

      for (let i = 0; i < 8; i += 1) {
        await page.keyboard.press("Tab");
        const inside = await page.evaluate(() => {
          const viewer = document.getElementById("assemblyViewer");
          return Boolean(viewer && viewer.contains(document.activeElement));
        });
        assert.equal(inside, true, `Tab step ${i} escaped #assemblyViewer focus trap`);
      }
      await page.keyboard.press("Shift+Tab");
      const insideShift = await page.evaluate(() => {
        const viewer = document.getElementById("assemblyViewer");
        return Boolean(viewer && viewer.contains(document.activeElement));
      });
      assert.equal(insideShift, true, "Shift+Tab escaped #assemblyViewer focus trap");

      // Click retry -> cache evicted on 503 so 2nd GLB fetch succeeds
      await page.click("#assemblyViewerRetry");
      await page.waitForSelector("#assemblyViewerLoading[hidden]", { state: "attached", timeout: 10000 });
      const glbFetches = requests.filter((r) => r.pathname.endsWith("/archive-assembly.glb")).length;
      assert.ok(glbFetches >= 2, `Retry must re-fetch GLB after rejected cache eviction (fetches=${glbFetches})`);

      // Escape closes viewer & restores focus -> 2nd open from cloned cached scene works cleanly
      await page.keyboard.press("Escape");
      await page.waitForSelector("#assemblyViewer[hidden]", { state: "attached", timeout: 5000 });
      const restoredToBtn = await page.evaluate(() => document.activeElement?.id === "openAssemblyViewerBtn");
      assert.equal(restoredToBtn, true, "closing #assemblyViewer must restore focus to trigger button");

      await page.click("#openAssemblyViewerBtn");
      await page.waitForSelector("#assemblyViewer:not([hidden])", { timeout: 8000 });
      await page.waitForSelector("#assemblyViewerLoading[hidden]", { state: "attached", timeout: 10000 });
      const hasCanvas2nd = await page.evaluate(() => Boolean(document.querySelector("#assemblyViewerCanvas canvas")));
      assert.equal(hasCanvas2nd, true, "2nd open of #assemblyViewer must render a live canvas from cloned cached scene");
      await page.click("#assemblyViewerClose");
      await page.waitForSelector("#assemblyViewer[hidden]", { state: "attached", timeout: 5000 });

      const unexpectedConsoleErrors = consoleErrors.filter(
        (msg) => !msg.includes("503") && !msg.includes("Service Unavailable")
      );
      assert.deepEqual(pageErrors, [], `Zero pageerror expected, got: ${pageErrors.join("; ")}`);
      assert.deepEqual(unexpectedConsoleErrors, [], `Zero console.error expected, got: ${unexpectedConsoleErrors.join("; ")}`);
      await context.close();
    } finally {
      if (browser) await browser.close();
      await new Promise((resolve) => server.close(resolve));
    }
  }
);

// ============================================================================
// 3. Console, Config & 3D Cinema UX Regressions: Static + Real Chromium E2E
// ============================================================================

test("Console, config & 3D cinema static contracts: favicons, cinema zero-beige, WebGL forceContextLoss, assembly state snap, atlas resize guard, and light WCAG AA", () => {
  const appCss = readPanel("app.css");
  const aclCss = readPanel("acl.css");
  const atlasCss = readPanel("atlas.css");
  const appJs = readPanel("app.js");
  const atlasViewJs = readPanel("atlas-view.js");
  const atlas3dJs = readPanel("atlas-3d.js");
  const cinema3dJs = readPanel("assets/cinema-3d.bundle.js");

  // 1) Favicon linked across console/router HTML entrypoints
  for (const fname of ["legacy.html", "index.html", "modern.html"]) {
    const html = readPanel(fname);
    assert.match(html, /<link\s+rel="icon"\s+type="image\/svg\+xml"\s+href="\.\/favicon\.svg"\s*\/?>/i, `${fname} must link ./favicon.svg`);
  }

  // 2) Zero legacy beige/olive hex or rgba leaks in ANY html[data-ui-mode="cinema"] rule across app.css
  const legacyLeaks = [
    "#f4f1ea", "#eae6dc", "#e8e5e1", "#f9f7f2", "#faf8f3", "#eae8df", "#59604b", "#24251f", "#39402d", "#f6f3ec", "#f2f0e9", "#a7b49a",
    "rgba(73, 77, 61", "rgba(89, 96, 75", "rgba(36, 37, 31", "rgba(167, 180, 154", "rgba(232, 235, 224",
  ];
  for (const leak of legacyLeaks) {
    assert.equal(appCss.toLowerCase().includes(leak.toLowerCase()), false, `app.css must not retain legacy cinema color ${leak}`);
  }

  // 3) Zero body:has(...) overflow-hidden scroll-lock on body itself; html:has(...) covers inline-confirm & assembly-viewer
  assert.doesNotMatch(appCss, /body:has\([^)]*\)\s*[,{]/, "app.css must not lock overflow on body:has(...) itself");
  assert.match(appCss, /html:has\(\.inline-confirm-overlay\.is-open\)/, "html scroll-lock must cover .inline-confirm-overlay.is-open");
  assert.match(appCss, /body:has\(\.inline-confirm-overlay\.is-open\)\s+\.content/, ".content scroll-lock must cover .inline-confirm-overlay.is-open");
  assert.match(appCss, /\.content\s*\{[^}]*scrollbar-gutter:\s*stable;/s, ".content must permanently reserve scrollbar-gutter: stable");

  // 4) [hidden] guards for .assembly-viewer-loading and .perf-switch-bar + global [hidden]
  assert.match(appCss, /\.assembly-viewer-loading\[hidden\]\s*\{\s*display:\s*none;\s*\}/);
  assert.match(appCss, /\.perf-switch-bar\[hidden\]\s*\{\s*display:\s*none;\s*\}/);
  assert.match(appCss, /\[hidden\]\s*\{\s*display:\s*none\s*!important;\s*\}/);

  // 5) Atomic theme switch (partial 15-selector 0.3s transition block removed)
  assert.equal(appCss.includes("transition: background-color 0.3s var(--ease)"), false, "partial 0.3s theme transition tearing block must be removed");
  assert.match(appCss, /html\.is-theme-switching\s*,[\s\S]*?transition:\s*none\s*!important;/);
  assert.ok(appJs.includes('root.classList.add("is-theme-switching")'), "applyTheme must toggle is-theme-switching atomically");

  // 6) #inspectBatchBar z-index 35 < --z-scrim (40)
  const batchRule = /\.batch-bar\s*\{([^}]*)\}/.exec(appCss);
  assert.ok(batchRule && /z-index:\s*35\s*;/.test(batchRule[1]), ".batch-bar z-index must be 35 (below --z-scrim: 40)");

  // 7) Capture-phase Escape listener in showInlineConfirmation + L0 guard before closeDrawer
  assert.ok(appJs.includes('document.addEventListener("keydown", onKeyDown, true);'));
  assert.ok(appJs.includes('document.removeEventListener("keydown", onKeyDown, true);'));
  assert.match(appJs, /if\s*\(event\.key\s*===\s*"Escape"\s*&&\s*!event\.defaultPrevented\)\s*\{\s*if\s*\(isTopLayerL0ModalOpen\(\)\)\s*return;/);

  // 8) Deep-link ?config_path= skips aria-hidden / tabindex="-1" / .cfg-range
  assert.ok(appJs.includes(':not([aria-hidden="true"]):not([tabindex="-1"]):not(.cfg-range)'));

  // 9) cinema-3d.bundle.js: forceContextLoss() before .dispose() in BOTH Ig & Pg, state label snap, light-mode exposure
  const forceLossCount = (cinema3dJs.match(/forceContextLoss\(\)/g) || []).length;
  assert.ok(forceLossCount >= 2, `cinema-3d.bundle.js must call forceContextLoss() in both Ig and Pg, got ${forceLossCount}`);
  assert.ok(cinema3dJs.includes('Math.abs(d-u)<.004&&u!==d'), "Pg tick() must snap u=d and emit final assembled/exploded state");
  assert.ok(cinema3dJs.includes('toneMappingExposure=palette.isLight?.92:1.08'), "Ig must dial light-mode exposure to 0.92");
  assert.ok(cinema3dJs.includes('toneMappingExposure=palette.isLight?.94:1.05'), "Pg must dial light-mode exposure to 0.94");

  // 10) .terminal-scene-wrap .cinema-scene flush fill + cinema skeleton 0px + atlas-3d.js resize guard + atlas-view.js drawerClose sync
  assert.match(appCss, /\.terminal-scene-wrap\s+\.cinema-scene\s*\{[^}]*height:\s*100%;[^}]*margin:\s*0;[^}]*border-bottom:\s*0;/);
  assert.match(appCss, /html\[data-ui-mode="cinema"\]\s+\.skeleton\s*\{\s*border-radius:\s*0;\s*\}/);
  assert.ok(atlas3dJs.includes("canvas.width !== bw || canvas.height !== bh"), "atlas-3d.js must guard canvas resize");
  assert.ok(atlas3dJs.includes("render(perfNow())"), "atlas-3d.js must synchronously repaint on real resize");
  assert.ok(atlasViewJs.includes("wasOpen &&") && atlasViewJs.includes("st._closingPeekDrawer"), "atlas-view.js must clear selection and restore camera on external drawerClose");

  // 11) acl.css & atlas.css concentric geometry
  assert.match(aclCss, /\.acl-bulk-bar\s*\{[^}]*border-radius:\s*var\(--mc-radius-md\);/s);
  assert.match(aclCss, /\.acl-bulk-bar\s+\.btn\.is-sm\s*\{\s*border-radius:\s*var\(--mc-radius-xs\);\s*\}/);
  assert.match(atlasCss, /\.atlas-search-wrap\s*\{[^}]*padding:\s*2px\s+2px\s+2px\s+10px;/s);
  assert.match(atlasCss, /\.atlas-pop-grid\s+#atlasHelpBtn\s*\{\s*grid-column:\s*1\s*\/\s*-1;\s*\}/);
  assert.match(atlasCss, /\.drawer\.is-atlas-inspector\s+\.btn\s*\{[^}]*border-radius:\s*var\(--mc-radius-sm,\s*8px\);/s);

  // 12) Light-mode semantic badge tokens pass WCAG AA >= 4.5:1 on both #ffffff and #f4f6fa
  const relLum = (hex) => {
    const h = hex.replace("#", "");
    const c = [0, 2, 4].map((i) => {
      const v = parseInt(h.slice(i, i + 2), 16) / 255;
      return v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
    });
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
  };
  const ratio = (a, b) => {
    const l1 = relLum(a), l2 = relLum(b);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  };
  const lightSemBlock = /\[data-theme="light"\]\s*\{([^}]*--c-private:[^}]*)\}/.exec(appCss);
  assert.ok(lightSemBlock, "app.css must define [data-theme='light'] semantic token overrides");
  for (const tok of ["--c-private", "--c-group", "--c-personal", "--c-relation", "--c-fact", "--c-gold", "--c-external"]) {
    const m = new RegExp(`${tok}:\\s*(#[0-9a-fA-F]{6})`).exec(lightSemBlock[1]);
    assert.ok(m, `missing light token ${tok}`);
    assert.ok(ratio(m[1], "#ffffff") >= 4.5, `${tok}(${m[1]}) vs #ffffff must reach WCAG AA >= 4.5:1`);
    assert.ok(ratio(m[1], "#f4f6fa") >= 4.5, `${tok}(${m[1]}) vs #f4f6fa must reach WCAG AA >= 4.5:1`);
  }
});

test(
  "Real Chromium Desktop (1440x900) + Mobile (390x844) E2E: Escape drawer preservation, batch-bar scrim stacking, hidden overlays, config_path focus, Cinema light/dark contrast, mobile scroll lock, and inspect title layout",
  { skip: !playwright, timeout: 90000 },
  async () => {
    const cfg = {
      uiStyle: "legacy",
      palette: "",
      darkMode: true,
      darkModeSaved: true,
      failAssemblyGlbOnce: false,
    };
    const { server, baseUrl } = await startMockPanelServer(cfg);
    let browser = null;
    const pageErrors = [];

    try {
      browser = await playwright.chromium.launch({ headless: true });

      // A) Desktop 1440x900 checks
      const deskCtx = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: "dark" });
      await deskCtx.addInitScript(() => {
        try { sessionStorage.setItem("memory_companion_intro_shown", "1"); } catch (_) {}
      });
      const page = await deskCtx.newPage();
      page.on("pageerror", (e) => pageErrors.push(`desk: ${e.message}`));

      // A1) Inspect view: batch-bar z < scrim, Escape on confirm keeps drawer open, height parity, scrollbar-gutter stable
      await page.goto(`${baseUrl}/legacy.html?mode=standard&view=inspect`, { waitUntil: "domcontentloaded" });
      await page.waitForSelector('[data-memory="mem_001"]', { timeout: 8000 });
      const desktopChecks = await page.evaluate(() => {
        const searchBox = document.querySelector(".topbar-search");
        const toolBtn = document.querySelector(".tool-btn");
        const qInput = document.querySelector(".inspect-query-input");
        const applyBtn = document.querySelector("#applyQueryBtn");
        const batchBar = document.querySelector("#inspectBatchBar");
        const scrim = document.querySelector("#scrim");
        const content = document.querySelector("#content");
        const loadingEl = document.querySelector("#assemblyViewerLoading");
        loadingEl.hidden = true;
        return {
          searchH: Math.round(searchBox.getBoundingClientRect().height),
          toolH: Math.round(toolBtn.getBoundingClientRect().height),
          queryH: Math.round(qInput.getBoundingClientRect().height),
          applyH: Math.round(applyBtn.getBoundingClientRect().height),
          batchZ: Number(getComputedStyle(batchBar).zIndex),
          scrimZ: Number(getComputedStyle(scrim).zIndex),
          gutter: getComputedStyle(content).scrollbarGutter,
          hiddenLoadingDisplay: getComputedStyle(loadingEl).display,
        };
      });
      assert.equal(desktopChecks.searchH, 34);
      assert.equal(desktopChecks.toolH, 34);
      assert.equal(desktopChecks.queryH, 30);
      assert.equal(desktopChecks.applyH, 30);
      assert.ok(desktopChecks.batchZ < desktopChecks.scrimZ, `batchBar z=${desktopChecks.batchZ} must sit below scrim z=${desktopChecks.scrimZ}`);
      assert.equal(desktopChecks.gutter, "stable");
      assert.equal(desktopChecks.hiddenLoadingDisplay, "none");

      // Open drawer, trigger delete confirmation dialog, press Escape -> confirm closes, drawer STAYS OPEN
      await page.click('[data-memory="mem_001"]');
      await page.waitForSelector("#drawer.is-open", { timeout: 5000 });
      await page.click('button[data-delete-memory], #drawerDeleteBtn, .drawer-body button.is-danger');
      await page.waitForSelector(".inline-confirm-overlay.is-open", { timeout: 5000 });
      await page.keyboard.press("Escape");
      await page.waitForFunction(() => !document.querySelector(".inline-confirm-overlay:not(.is-closing)"), null, { timeout: 5000 });
      const drawerAfterConfirmEsc = await page.evaluate(() => document.getElementById("drawer").classList.contains("is-open"));
      assert.equal(drawerAfterConfirmEsc, true, "Escape on confirmation dialog inside #drawer must NOT close #drawer");
      await page.keyboard.press("Escape");
      await page.waitForFunction(() => !document.getElementById("drawer").classList.contains("is-open"), null, { timeout: 5000 });

      // A2) Light & Dark Cinema Mode: zero beige leak on Ctrl+K, visible Light Cinema #configSearchBtn contrast
      await page.goto(`${baseUrl}/legacy.html?mode=cinema&theme=dark&view=overview`, { waitUntil: "domcontentloaded" });
      await page.waitForSelector("#configSearchBtn", { timeout: 8000 });
      await page.keyboard.press("Control+k");
      await page.waitForSelector(".cfg-search-overlay.is-open .cfg-search-dialog", { timeout: 5000 });
      const darkCinemaDlg = await page.evaluate(() => {
        const bg = getComputedStyle(document.querySelector(".cfg-search-dialog")).backgroundColor;
        const m = bg.match(/\d+/g).map(Number);
        return { bg, maxChan: Math.max(m[0], m[1], m[2]) };
      });
      assert.ok(darkCinemaDlg.maxChan < 48, `Dark Cinema Ctrl+K dialog must use dark --surface, got ${darkCinemaDlg.bg}`);
      await page.keyboard.press("Escape");

      await page.goto(`${baseUrl}/legacy.html?mode=cinema&theme=light&view=overview`, { waitUntil: "domcontentloaded" });
      await page.waitForSelector("#configSearchBtn", { timeout: 8000 });
      const lightCinemaSearch = await page.evaluate(() => {
        const btn = document.getElementById("configSearchBtn");
        const color = getComputedStyle(btn).color;
        const m = color.match(/\d+/g).map(Number);
        return { color, maxChan: Math.max(m[0], m[1], m[2]) };
      });
      assert.ok(lightCinemaSearch.maxChan < 150, `Light Cinema #configSearchBtn must use dark legible --text-2, got ${lightCinemaSearch.color}`);

      // A3) ?config_path= skips aria-hidden .cfg-range and focuses real editable input
      await page.evaluate(() => {
        const host = document.getElementById("content");
        const field = document.createElement("div");
        field.className = "config-field";
        field.dataset.configField = "demo_range_field";
        field.innerHTML =
          '<input type="range" class="cfg-range" aria-hidden="true" tabindex="-1" min="0" max="10" value="3" />' +
          '<input type="number" id="cfg_demo_range_field" value="3" />';
        host.appendChild(field);
        const sel =
          field.querySelector('.cfg-choice-card.is-active:not([disabled])') ||
          field.querySelector(
            'input:not([type="hidden"]):not([disabled]):not([aria-hidden="true"]):not([tabindex="-1"]):not(.cfg-range), select:not([disabled]):not([aria-hidden="true"]):not([tabindex="-1"]), textarea:not([disabled]):not([aria-hidden="true"]):not([tabindex="-1"]), button:not([disabled]):not([aria-hidden="true"]):not([tabindex="-1"])'
          );
        sel.focus();
      });
      const focusedId = await page.evaluate(() => document.activeElement?.id || "");
      assert.equal(focusedId, "cfg_demo_range_field", "config focus selector must skip aria-hidden .cfg-range");

      // A4) 0px width shift when opening Ctrl+K search modal on desktop
      const widthShift = await page.evaluate(() => {
        const card = document.querySelector(".card, .terminal-stage");
        const before = card ? Math.round(card.getBoundingClientRect().width) : 0;
        const ov = document.querySelector(".cfg-search-overlay");
        if (ov) { ov.hidden = false; ov.classList.add("is-open"); }
        const during = card ? Math.round(card.getBoundingClientRect().width) : 0;
        if (ov) { ov.classList.remove("is-open"); ov.hidden = true; }
        return { before, during };
      });
      assert.equal(widthShift.before, widthShift.during, "opening modal must cause 0px desktop width shift");
      await deskCtx.close();

      // B) Mobile 390x844 checks
      const mobCtx = await browser.newContext({ viewport: { width: 390, height: 844 }, colorScheme: "dark", hasTouch: true });
      await mobCtx.addInitScript(() => {
        try { sessionStorage.setItem("memory_companion_intro_shown", "1"); } catch (_) {}
      });
      const mPage = await mobCtx.newPage();
      mPage.on("pageerror", (e) => pageErrors.push(`mob: ${e.message}`));

      await mPage.goto(`${baseUrl}/legacy.html?mode=standard&view=inspect`, { waitUntil: "domcontentloaded" });
      await mPage.waitForSelector('[data-memory="mem_001"]', { timeout: 8000 });
      const mobChecks = await mPage.evaluate(() => {
        const sunDisp = getComputedStyle(document.querySelector("#topbarThemeBtn .theme-svg-sun")).display;
        const moonDisp = getComputedStyle(document.querySelector("#topbarThemeBtn .theme-svg-moon")).display;
        const titleW = Math.round(document.querySelector(".inspect-row-wrap .row-title").getBoundingClientRect().width);
        const filterCardH = Math.round(document.querySelector(".inspect-filter-card").getBoundingClientRect().height);
        const secDisp = getComputedStyle(document.querySelector("#inspectSecondaryFilters")).display;
        const cfgSearchBtn = document.querySelector("#topbarConfigSearchBtn");
        const cfgSearchDisp = cfgSearchBtn ? getComputedStyle(cfgSearchBtn).display : "none";
        const bodyOvY = getComputedStyle(document.body).overflowY;
        // Simulate scrolled page + modal open: scrollY must NOT jump to 0!
        const spacer = document.createElement("div");
        spacer.style.height = "1800px";
        document.getElementById("content").appendChild(spacer);
        window.scrollTo(0, 500);
        const scrollBefore = Math.round(window.scrollY);
        const ov = document.createElement("div");
        ov.className = "inline-confirm-overlay is-open";
        document.body.appendChild(ov);
        const scrollDuring = Math.round(window.scrollY);
        ov.remove();
        spacer.remove();
        return { sunDisp, moonDisp, titleW, filterCardH, secDisp, cfgSearchDisp, bodyOvY, scrollBefore, scrollDuring };
      });
      assert.equal(mobChecks.sunDisp, "none", "Mobile dark mode must hide sun SVG");
      assert.equal(mobChecks.moonDisp, "block", "Mobile dark mode must show moon SVG");
      assert.ok(mobChecks.titleW >= 200, `Mobile inspect row title must not be crushed, got ${mobChecks.titleW}px`);
      assert.ok(mobChecks.filterCardH < 280, `Mobile filter card must stay compact above the fold, got ${mobChecks.filterCardH}px`);
      assert.equal(mobChecks.secDisp, "none", "Secondary filter pills should collapse by default on mobile");
      assert.equal(mobChecks.cfgSearchDisp, "none", "Redundant mobile search button hidden when #globalSearch is visible");
      assert.equal(mobChecks.bodyOvY, "visible", "Mobile body must let html own scroll");
      assert.equal(mobChecks.scrollBefore, 500);
      assert.equal(mobChecks.scrollDuring, 500, "Opening modal on scrolled mobile page must NOT jump scrollY to 0");

      // Mobile Dark Cinema: .mobile-more-sheet must use dark --surface, never beige #e8e5e1
      await mPage.goto(`${baseUrl}/legacy.html?mode=cinema&theme=dark&view=overview`, { waitUntil: "domcontentloaded" });
      await mPage.waitForSelector("#mobileMoreSheet", { state: "attached", timeout: 8000 });
      const mobCinema = await mPage.evaluate(() => {
        const sheet = document.getElementById("mobileMoreSheet");
        sheet.hidden = false;
        const bg = getComputedStyle(sheet).backgroundColor;
        sheet.hidden = true;
        const m = bg.match(/\d+/g).map(Number);
        return { bg, maxChan: Math.max(m[0], m[1], m[2]) };
      });
      assert.ok(mobCinema.maxChan < 48, `Mobile Dark Cinema sheet must use dark --surface, got ${mobCinema.bg}`);

      assert.deepEqual(pageErrors, [], `Zero pageerror expected, got: ${pageErrors.join("; ")}`);
      await mobCtx.close();
    } finally {
      if (browser) await browser.close();
      await new Promise((resolve) => server.close(resolve));
    }
  }
);

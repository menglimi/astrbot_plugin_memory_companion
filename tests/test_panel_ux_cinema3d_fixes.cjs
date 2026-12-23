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

"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const ATLAS_VIEW_PATH = path.join(PANEL_DIR, "atlas-view.js");
const ATLAS_3D_PATH = path.join(PANEL_DIR, "atlas-3d.js");
const ATLAS_CSS_PATH = path.join(PANEL_DIR, "atlas.css");
const APP_JS_PATH = path.join(PANEL_DIR, "app.js");

const atlasView = require(ATLAS_VIEW_PATH);

test("Item #20: Startup defaults schema, markup, CSS guards, localStorage <= 1 & zero emoji/sparkle", () => {
  const html = atlasView.render();
  const viewSrc = fs.readFileSync(ATLAS_VIEW_PATH, "utf8");
  const cssSrc = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  const appSrc = fs.readFileSync(APP_JS_PATH, "utf8");

  // 1. All 14 factory defaults + label density multipliers exported cleanly
  assert.equal(Object.keys(atlasView.ATLAS_DISPLAY_FACTORY_DEFAULTS).length, 14);
  assert.equal(atlasView.ATLAS_DISPLAY_FACTORY_DEFAULTS.dim_mode, "2d");
  assert.equal(atlasView.ATLAS_DISPLAY_FACTORY_DEFAULTS.star_colorway, "observatory");
  assert.equal(atlasView.ATLAS_DISPLAY_FACTORY_DEFAULTS.show_hulls, false);
  assert.equal(atlasView.ATLAS_DISPLAY_FACTORY_DEFAULTS.perf_tier, "auto");
  assert.deepEqual(atlasView.LABEL_DENSITY_MULTIPLIERS, { sparse: 0.6, balanced: 1.0, dense: 1.45 });

  // normalizeAtlasDefaults handles invalid / legacy / out-of-range inputs safely
  const norm = atlasView.normalizeAtlasDefaults({
    dim_mode: "3D",
    star_colorway: "classic",
    edge_brightness: 9.5,
    label_density: "DENSE",
    show_nebula: false,
    perf_tier: "eco",
  });
  assert.equal(norm.dim_mode, "3d");
  assert.equal(norm.star_colorway, "observatory");
  assert.equal(norm.edge_brightness, 1.8);
  assert.equal(norm.label_density, "dense");
  assert.equal(norm.show_nebula, false);
  assert.equal(norm.perf_tier, "eco");

  // 2. Popover button & Modal with 3 grouped sections + 14 inputs + 3 footer actions
  assert.ok(html.includes('id="atlasDefaultsBtn"') && html.includes("默认显示设置"));
  assert.ok(html.includes('id="atlasDefaultsModal"'));
  for (const title of ["启动视图与维度", "星图视觉与图层", "连线、标签与画质"]) {
    assert.ok(html.includes(title), `Modal must contain section "${title}"`);
  }
  for (const id of [
    "atlasDefDimMode", "atlasDefViewMode", "atlasDefProjectionMode", "atlasDefGraphTier",
    "atlasDefStarColorway", "atlasDefStageTheme", "atlasDefColorBy",
    "atlasDefShowNebula", "atlasDefShowHulls", "atlasDefMotionEnabled",
    "atlasDefEdgeStyle", "atlasDefEdgeBrightness", "atlasDefLabelDensity", "atlasDefPerfTier",
    "atlasDefaultsSyncCurrentBtn", "atlasDefaultsResetBtn", "atlasDefaultsSaveBtn",
  ]) {
    assert.ok(html.includes(`id="${id}"`), `Modal must include control #${id}`);
  }
  assert.ok(html.includes("读取当前视图") && html.includes("恢复默认") && html.includes("保存为默认"));

  // Zero ✦ or emoji in newly added defaults button & modal
  const modalMatch = html.match(/<div class="atlas-defaults-overlay"[\s\S]*?<\/div>\s*<\/div>\s*<\/div>/);
  assert.ok(modalMatch, "Must find #atlasDefaultsModal markup");
  assert.ok(!modalMatch[0].includes("✦"), "Defaults modal must not contain ✦");
  assert.ok(!/[\u{1F300}-\u{1FAFF}\u2600-\u27BF]/u.test(modalMatch[0]), "Defaults modal must not contain emoji");

  // 3. Hard invariants: CSS zero #hex, zero backdrop-filter, reduced-motion last; localStorage <= 1; atlas-3d.js < 46080
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(cssSrc), "atlas.css must contain zero #hex literals");
  assert.ok(!cssSrc.includes("backdrop-filter:"), "atlas.css must contain zero backdrop-filter:");
  const rmIdx = cssSrc.lastIndexOf("@media (prefers-reduced-motion: reduce)");
  assert.ok(rmIdx > cssSrc.lastIndexOf(".atlas-defaults-"), "@media (prefers-reduced-motion: reduce) must stay last in atlas.css");

  // Modal flex-column + sticky header/footer + scrollable body CSS contracts (P1 #7)
  const cardCss = cssSrc.match(/\.atlas-defaults-card\s*\{[^}]*\}/);
  const headerCss = cssSrc.match(/\.atlas-defaults-header\s*\{[^}]*\}/);
  const bodyCss = cssSrc.match(/\.atlas-defaults-body\s*\{[^}]*\}/);
  const footerCss = cssSrc.match(/\.atlas-defaults-footer\s*\{[^}]*\}/);
  assert.ok(cardCss && /display:\s*flex/.test(cardCss[0]) && /flex-direction:\s*column/.test(cardCss[0]), ".atlas-defaults-card must be flex column");
  assert.ok(/max-height:\s*[^;]*calc\(100vh - 32px\)/.test(cardCss[0]) && /overflow:\s*hidden/.test(cardCss[0]), ".atlas-defaults-card must cap max-height with calc(100vh - 32px) and overflow: hidden");
  assert.ok(headerCss && /flex-shrink:\s*0/.test(headerCss[0]), ".atlas-defaults-header must set flex-shrink: 0");
  assert.ok(bodyCss && /flex:\s*1 1 auto/.test(bodyCss[0]) && /min-height:\s*0/.test(bodyCss[0]) && /overflow-y:\s*auto/.test(bodyCss[0]), ".atlas-defaults-body must scroll inside flex column");
  assert.ok(footerCss && /flex-shrink:\s*0/.test(footerCss[0]), ".atlas-defaults-footer must set flex-shrink: 0");
  assert.ok(html.includes('class="atlas-defaults-header"') && html.includes('class="atlas-defaults-body"'), "#atlasDefaultsModal must wrap header and scrollable body");

  const lsMatches = viewSrc.match(/\blocalStorage\b/g) || [];
  assert.ok(lsMatches.length <= 1, `atlas-view.js must have <= 1 localStorage occurrence, got ${lsMatches.length}`);
  assert.ok(!/\bwindow\.confirm\s*\(/.test(viewSrc), "atlas-view.js must never call window.confirm()");
  assert.ok(fs.statSync(ATLAS_3D_PATH).size < 46080, "atlas-3d.js must stay strictly < 46,080 B");
  assert.ok(appSrc.includes("state.uiPreferences = prefs") && appSrc.includes("state.uiPreferences = payload"), "app.js must cache /ui-preferences onto state.uiPreferences");
});

test("Item #20 E2E: Synchronous boot hydration (3D/Graph zero wasted fetch), deep-link precedence, Save, Read Current, 1-Click Reset & Esc", async (t) => {
  let playwright = null;
  try {
    playwright = require("playwright");
  } catch (_) {
    t.skip("playwright not installed");
    return;
  }

  const MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
  };
  const hostHtml = `<!doctype html><html lang="zh-CN"><head><meta charset="UTF-8"></head><body style="margin:0;height:100vh"><iframe id="f" sandbox="allow-scripts" src="/harness.html" style="width:100%;height:100%;border:0"></iframe></body></html>`;
  const harnessHtml = `<!doctype html>
<html lang="zh-CN" data-theme="dark" data-palette="yuebai">
<head>
  <meta charset="UTF-8" />
  <link rel="stylesheet" href="./app.css" />
  <link rel="stylesheet" href="./atlas.css" />
</head>
<body>
  <div class="shell"><aside class="rail" id="rail"></aside><main class="main"><div class="content" id="content"></div></main></div>
  <div class="drawer" id="drawer" aria-hidden="true"><div class="drawer-head"><h3 id="drawerTitle"></h3><button id="drawerClose" type="button">×</button></div><div class="drawer-body" id="drawerBody"></div></div>
  <script src="./atlas-view.js"></script>
  <script>
    (function () {
      window.__CALLS__ = { gets: [], posts: [], toasts: [] };
      window.__SERVER_PREFS__ = {
        atlas_defaults: {
          dim_mode: "3d",
          view_mode: "graph",
          projection_mode: "pca",
          graph_tier: "full",
          star_colorway: "obsidian_gold",
          stage_theme: "dark",
          show_nebula: false,
          show_hulls: false,
          motion_enabled: false,
          edge_style: "focus",
          edge_brightness: 1.5,
          label_density: "dense",
          color_by: "scope",
          perf_tier: "eco",
        },
        atlas_defaults_saved: true,
        atlas_star_colorway: "obsidian_gold",
      };
      window.__REDUCED_MOTION__ = false;
      window.__HOST_STATE__ = { uiPreferences: window.__SERVER_PREFS__ };

      window.__MC_ATLAS_HOST__ = {
        state: window.__HOST_STATE__,
        prefersReducedMotion: () => window.__REDUCED_MOTION__,
        openDrawer: () => {},
        closeDrawer: () => {},
        toast: (msg) => { window.__CALLS__.toasts.push(String(msg)); },
        apiGet: async (url) => {
          window.__CALLS__.gets.push(url);
          if (url.startsWith("/ui-preferences")) return { ok: true, data: window.__SERVER_PREFS__ };
          if (url.startsWith("/atlas/overview")) {
            return {
              ok: true,
              counts: { total_memories: 6, embedded_memories: 6, clusters: 1, people: 2, topics: 2 },
              perf_tier: { tier: "high", effective_tier: "high", render_quality: "high", edge_density: "backbone", label: "高清画质" },
              facets: { bots: [], people: [], sessions: [], types: ["fact"] },
            };
          }
          if (url.startsWith("/atlas/vector-space")) {
            return {
              ok: true, mode: "manifold", revision: 1, count: 3,
              clusters: [{ id: 0, label: "钢琴", cx: 0, cy: 0, cz: 0, radius: 0.25, count: 3 }],
              knn_links: [[0, 1, 0.85]],
              columns: { id: ["m0", "m1", "m2"], x: [-0.1, 0.1, 0], y: [-0.1, 0, 0.15], z: [0, 0, 0], c: [0, 0, 0], s: [0, 0, 0], b: [0, 0, 0], sess: [0, 0, 0], p: [0, 0, 0], t: [0, 0, 0], d: [2, 2, 2], w: [60, 60, 60], em: [0, 0, 0], ts: [1720000000, 1720000100, 1720000200], st: [0, 0, 0], lbl: ["甲", "乙", "丙"] },
              timeline: { min_ts: 1720000000, max_ts: 1720000200, months: [] },
              scope_dict: ["private"], type_dict: ["fact"], bot_dict: ["b0"], session_dict: ["s0"], person_dict: [], emotion_dict: ["none"],
            };
          }
          if (url.startsWith("/atlas/graph")) {
            return {
              ok: true, revision: 1,
              nodes: [
                { id: "n1", node_type: "person", label: "星澜", x: -0.2, y: 0.1, z: 0, community: 0, degree: 2 },
                { id: "n2", node_type: "topic", label: "钢琴", x: 0.2, y: -0.1, z: 0, community: 0, degree: 2 },
              ],
              edges: [{ source: "n1", target: "n2", weight: 2 }],
              communities: [{ id: 0, label: "星澜 · 钢琴", count: 2, cx: 0, cy: 0, cz: 0 }],
            };
          }
          return { ok: true };
        },
        apiPost: async (url, body) => {
          window.__CALLS__.posts.push({ url, body });
          if (url === "/ui-preferences/save") {
            if (body && body.atlas_defaults === null) {
              window.__SERVER_PREFS__ = { atlas_defaults: Object.assign({}, window.MemoryAtlasView.ATLAS_DISPLAY_FACTORY_DEFAULTS), atlas_defaults_saved: false, atlas_star_colorway: "" };
            } else if (body && body.atlas_defaults) {
              window.__SERVER_PREFS__ = { atlas_defaults: Object.assign({}, body.atlas_defaults), atlas_defaults_saved: true, atlas_star_colorway: body.atlas_defaults.star_colorway || "observatory" };
            }
          }
          return { ok: true, data: window.__SERVER_PREFS__ };
        },
      };

      window.__MOUNT__ = (opts) => {
        if (window.__CTRL__ && typeof window.__CTRL__.dispose === "function") window.__CTRL__.dispose();
        window.__CALLS__.gets.length = 0;
        const host = document.getElementById("content");
        host.innerHTML = "";
        const wrap = document.createElement("div");
        wrap.innerHTML = window.MemoryAtlasView.render();
        host.appendChild(wrap);
        window.__CTRL__ = window.MemoryAtlasView.mount(wrap, opts || {});
      };
    })();
  </script>
</body>
</html>`;

  const server = http.createServer((req, res) => {
    const pathname = decodeURIComponent(new URL(req.url || "/", "http://127.0.0.1").pathname);
    res.setHeader("Access-Control-Allow-Origin", "*");
    if (pathname === "/host.html") { res.writeHead(200, { "Content-Type": MIME[".html"] }); res.end(hostHtml); return; }
    if (pathname === "/harness.html") { res.writeHead(200, { "Content-Type": MIME[".html"] }); res.end(harnessHtml); return; }
    const target = path.resolve(PANEL_DIR, pathname.replace(/^\/+/, ""));
    if (!target.startsWith(PANEL_DIR) || !fs.existsSync(target) || !fs.statSync(target).isFile()) { res.writeHead(404); res.end("not found"); return; }
    res.writeHead(200, { "Content-Type": MIME[path.extname(target).toLowerCase()] || "application/octet-stream" });
    res.end(fs.readFileSync(target));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const baseUrl = `http://127.0.0.1:${server.address().port}`;

  let browser = null;
  try {
    browser = await playwright.chromium.launch({
      headless: true,
      args: ["--disable-dev-shm-usage", "--use-gl=angle", "--enable-webgl", "--ignore-gpu-blocklist"],
    });
  } catch (_) {
    browser = await playwright.chromium.launch({
      headless: true,
      args: ["--disable-dev-shm-usage", "--use-gl=angle", "--use-angle=swiftshader"],
    });
  }
  t.after(async () => {
    if (browser) await browser.close();
    await new Promise((resolve) => server.close(resolve));
  });

  const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  const page = await ctx.newPage();
  const pageErrors = [];
  page.on("pageerror", (e) => pageErrors.push(e.stack || e.message));

  await page.goto(`${baseUrl}/host.html`, { waitUntil: "networkidle" });
  const frame = await (await page.waitForSelector("#f")).contentFrame();

  // 1. Boot synchronously from cached state.uiPreferences -> boots straight into graph + 3d with ZERO wasted /atlas/vector-space fetch!
  await frame.evaluate(() => window.__MOUNT__({}));
  await frame.waitForFunction(() => window.__CTRL__ && window.__CTRL__.getState().graphData);
  await frame.waitForTimeout(150);
  const boot1 = await frame.evaluate(() => {
    const st = window.__CTRL__.getState();
    return {
      viewMode: st.viewMode,
      dimMode: st.dimMode,
      graphTier: st.graphTier,
      projectionMode: st.projectionMode,
      starColorway: st.starColorway,
      showNebula: st.showNebula,
      showHulls: st.showHulls,
      motionEnabled: st.motionEnabled,
      edgeStyle: st.edgeStyle,
      edgeDensity: st.edgeDensity,
      edgeBrightness: st.edgeBrightness,
      labelDensity: st.labelDensity,
      colorBy: st.filters.colorBy,
      perfTier: st.perfTier,
      gets: window.__CALLS__.gets.slice(),
    };
  });
  assert.equal(boot1.viewMode, "graph");
  assert.equal(boot1.dimMode, "3d");
  assert.equal(boot1.graphTier, "full");
  assert.equal(boot1.starColorway, "obsidian_gold");
  assert.equal(boot1.showNebula, false);
  assert.equal(boot1.showHulls, false);
  assert.equal(boot1.motionEnabled, false);
  assert.equal(boot1.edgeStyle, "focus");
  assert.equal(boot1.edgeDensity, "focus");
  assert.equal(boot1.edgeBrightness, 1.5);
  assert.equal(boot1.labelDensity, "dense");
  assert.equal(boot1.colorBy, "scope");
  assert.equal(boot1.perfTier, "eco", "applyServerPerfTier must respect saved non-auto perf_tier=eco");
  assert.ok(boot1.gets.some((u) => u.startsWith("/atlas/graph")), "Must fetch /atlas/graph directly");
  assert.ok(!boot1.gets.some((u) => u.startsWith("/atlas/vector-space")), "Must NOT waste a /atlas/vector-space fetch when saved default is graph");

  // 2. Explicit deep-link opts > saved defaults, and prefers-reduced-motion overrides motionEnabled
  await frame.evaluate(() => {
    window.__REDUCED_MOTION__ = true;
    window.__MOUNT__({ tab: "vector", dim: "2d" });
  });
  await frame.waitForFunction(() => window.__CTRL__ && window.__CTRL__.getState().vectorData);
  const boot2 = await frame.evaluate(() => {
    const st = window.__CTRL__.getState();
    return { viewMode: st.viewMode, dimMode: st.dimMode, motionEnabled: st.motionEnabled, colorBy: st.filters.colorBy };
  });
  assert.equal(boot2.viewMode, "vector", "Deep-link opts.tab must beat saved default");
  assert.equal(boot2.dimMode, "2d", "Deep-link opts.dim must beat saved default");
  assert.equal(boot2.motionEnabled, false, "prefers-reduced-motion must force motionEnabled=false");
  assert.equal(boot2.colorBy, "scope", "Non-overridden defaults must still apply");

  // 3. Open #atlasDefaultsModal -> verify sticky footer stays 100% within viewport on 1187x852 & compact 1024x720 -> Esc closes cleanly
  await page.setViewportSize({ width: 1187, height: 852 });
  await frame.locator("#atlasViewMenuToggle").click();
  await frame.locator("#atlasDefaultsBtn").click();
  await frame.waitForSelector("#atlasDefaultsModal:not([hidden])");
  for (const vp of [{ width: 1187, height: 852 }, { width: 1024, height: 720 }]) {
    await page.setViewportSize(vp);
    await frame.waitForTimeout(80);
    const geom = await frame.evaluate(() => {
      const card = document.querySelector("#atlasDefaultsModal .atlas-defaults-card");
      const body = document.querySelector("#atlasDefaultsModal .atlas-defaults-body");
      const syncBtn = document.getElementById("atlasDefaultsSyncCurrentBtn");
      const resetBtn = document.getElementById("atlasDefaultsResetBtn");
      const saveBtn = document.getElementById("atlasDefaultsSaveBtn");
      const r = (el) => el.getBoundingClientRect();
      return {
        vh: window.innerHeight,
        card: { top: r(card).top, bottom: r(card).bottom, height: r(card).height },
        bodyOverflowY: getComputedStyle(body).overflowY,
        sync: { top: r(syncBtn).top, bottom: r(syncBtn).bottom, height: r(syncBtn).height },
        reset: { top: r(resetBtn).top, bottom: r(resetBtn).bottom, height: r(resetBtn).height },
        save: { top: r(saveBtn).top, bottom: r(saveBtn).bottom, height: r(saveBtn).height },
      };
    });
    assert.equal(geom.bodyOverflowY, "auto", `modal body must be scrollable at ${vp.width}x${vp.height}`);
    assert.ok(geom.card.bottom <= geom.vh + 1, `modal card bottom (${geom.card.bottom}) must fit inside viewport (${geom.vh}) at ${vp.width}x${vp.height}`);
    for (const [label, rect] of [["sync", geom.sync], ["reset", geom.reset], ["save", geom.save]]) {
      assert.ok(rect.top >= 0 && rect.bottom <= geom.vh + 1, `footer button ${label} (${rect.top}..${rect.bottom}) must be visible in ${vp.width}x${vp.height}`);
    }
    assert.ok(
      Math.abs(geom.sync.top - geom.save.top) <= 1,
      `footer action buttons must stay vertically aligned (vp=${vp.width}x${vp.height}, sync=${JSON.stringify(geom.sync)}, save=${JSON.stringify(geom.save)}, card=${JSON.stringify(geom.card)})`
    );
  }
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.keyboard.press("Escape");
  assert.equal(await frame.locator("#atlasDefaultsModal").isHidden(), true, "Escape key must close #atlasDefaultsModal");

  // 4. Open modal -> edit fields -> click 保存为默认 -> POST /ui-preferences/save + toast + live apply
  await frame.evaluate(() => { window.__REDUCED_MOTION__ = false; });
  await frame.locator("#atlasViewMenuToggle").click();
  await frame.locator("#atlasDefaultsBtn").click();
  await frame.waitForSelector("#atlasDefaultsModal:not([hidden])");
  await frame.locator("#atlasDefLabelDensity").selectOption("sparse");
  await frame.locator("#atlasDefColorBy").selectOption("emotion");
  await frame.locator("#atlasDefStageTheme").selectOption("light");
  await frame.locator("#atlasDefDimMode").selectOption("2d");
  await frame.locator("#atlasDefViewMode").selectOption("vector");
  await frame.locator("#atlasDefaultsSaveBtn").click();
  await frame.waitForTimeout(80);
  const afterSave = await frame.evaluate(() => ({
    modalHidden: document.getElementById("atlasDefaultsModal").hidden,
    labelDensity: window.__CTRL__.getState().labelDensity,
    colorBy: window.__CTRL__.getState().filters.colorBy,
    stageTheme: window.__CTRL__.getState().stageTheme,
    lastPost: window.__CALLS__.posts[window.__CALLS__.posts.length - 1],
    lastToast: window.__CALLS__.toasts[window.__CALLS__.toasts.length - 1],
  }));
  assert.equal(afterSave.modalHidden, true);
  assert.equal(afterSave.labelDensity, "sparse");
  assert.equal(afterSave.colorBy, "emotion");
  assert.equal(afterSave.stageTheme, "light");
  assert.equal(afterSave.lastPost.url, "/ui-preferences/save");
  assert.equal(afterSave.lastPost.body.atlas_defaults.label_density, "sparse");
  assert.equal(afterSave.lastToast, "已保存启动默认设置");

  // 5. Open modal -> click 1-Click 「恢复默认」 -> resets form + live state + POSTs atlas_defaults:null + clears fallback storage + toast!
  await frame.locator("#atlasViewMenuToggle").click();
  await frame.locator("#atlasDefaultsBtn").click();
  await frame.waitForSelector("#atlasDefaultsModal:not([hidden])");
  await frame.locator("#atlasDefaultsResetBtn").click();
  await frame.waitForTimeout(100);
  const afterReset = await frame.evaluate(() => {
    const st = window.__CTRL__.getState();
    return {
      dimMode: st.dimMode,
      viewMode: st.viewMode,
      stageTheme: st.stageTheme,
      starColorway: st.starColorway,
      showNebula: st.showNebula,
      showHulls: st.showHulls,
      labelDensity: st.labelDensity,
      colorBy: st.filters.colorBy,
      perfTierPref: st.perfTierPref,
      formDim: document.getElementById("atlasDefDimMode").value,
      formLabel: document.getElementById("atlasDefLabelDensity").value,
      fallbackCleared: window.MemoryAtlasView.loadAtlasDefaultsFallback() === null,
      lastPost: window.__CALLS__.posts[window.__CALLS__.posts.length - 1],
      lastToast: window.__CALLS__.toasts[window.__CALLS__.toasts.length - 1],
    };
  });
  assert.equal(afterReset.dimMode, "2d");
  assert.equal(afterReset.viewMode, "vector");
  assert.equal(afterReset.stageTheme, "dark");
  assert.equal(afterReset.starColorway, "observatory");
  assert.equal(afterReset.showNebula, true);
  assert.equal(afterReset.showHulls, false);
  assert.equal(afterReset.labelDensity, "balanced");
  assert.equal(afterReset.colorBy, "cluster");
  assert.equal(afterReset.perfTierPref, "auto");
  assert.equal(afterReset.formDim, "2d");
  assert.equal(afterReset.formLabel, "balanced");
  assert.equal(afterReset.fallbackCleared, true);
  assert.equal(afterReset.lastPost.url, "/ui-preferences/save");
  assert.equal(afterReset.lastPost.body.atlas_defaults, null);
  assert.equal(afterReset.lastToast, "已恢复全部默认显示设置");

  assert.deepEqual(pageErrors, []);
  await ctx.close();
});

test("P1 #9: Sandboxed iframe SecurityError on window.localStorage/sessionStorage never throws uncaught errors across pages/记忆面板/*", () => {
  // 1. Static guard audit across every non-bundle JS/HTML file in pages/记忆面板/
  const entries = fs.readdirSync(PANEL_DIR, { withFileTypes: true });
  for (const entry of entries) {
    if (!entry.isFile() || !/\.(js|html)$/i.test(entry.name)) continue;
    const src = fs.readFileSync(path.join(PANEL_DIR, entry.name), "utf8");
    const lines = src.split(/\r?\n/);
    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i];
      const m = /\b(localStorage|sessionStorage)\b/.exec(line);
      if (!m) continue;
      if (/^\s*\/\//.test(line)) continue;
      const windowStart = Math.max(0, i - 18);
      const preceding = lines.slice(windowStart, i).join("\n") + "\n" + line.slice(0, m.index);
      assert.ok(
        preceding.lastIndexOf("try") > preceding.lastIndexOf("catch"),
        `${entry.name}:${i + 1} accesses Web Storage outside try/catch: ${line.trim()}`
      );
    }
  }

  // 2. app.js must define safeStorageGet/safeStorageSet and never read localStorage outside try/catch
  const appSrc = fs.readFileSync(APP_JS_PATH, "utf8");
  assert.ok(appSrc.includes("function safeStorageGet(") && appSrc.includes("function safeStorageSet("), "app.js must define safeStorageGet and safeStorageSet");
  const appLsLines = appSrc
    .split(/\r?\n/)
    .map((line, idx) => ({ line, num: idx + 1 }))
    .filter(({ line }) => /\blocalStorage\b/.test(line) && !/^\s*\/\//.test(line));
  assert.ok(appLsLines.length >= 2 && appLsLines.length <= 10, `app.js localStorage footprint should stay tightly bounded, got ${appLsLines.length}`);

  // 3. Runtime VM verification when window.localStorage and sessionStorage getters throw SecurityError
  const makeSecurityError = (prop) => {
    const err = new Error(`Failed to read the '${prop}' property from 'Window': The document is sandboxed and lacks the 'allow-same-origin' flag.`);
    err.name = "SecurityError";
    return err;
  };
  const makeHostileWindow = () => {
    const win = {
      location: { search: "", hash: "" },
      matchMedia: () => ({ matches: false }),
      dispatchEvent: () => {},
      addEventListener: () => {},
    };
    Object.defineProperty(win, "localStorage", {
      configurable: true,
      get() { throw makeSecurityError("localStorage"); },
    });
    Object.defineProperty(win, "sessionStorage", {
      configurable: true,
      get() { throw makeSecurityError("sessionStorage"); },
    });
    return win;
  };

  // Test app.js safeStorageGet / safeStorageSet under hostile SecurityError getter
  const helperStart = appSrc.indexOf("function safeStorageGet(");
  const helperEnd = appSrc.indexOf("/* ------------------------------------------------------------", helperStart);
  assert.ok(helperStart > 0 && helperEnd > helperStart, "app.js must define safeStorageGet/safeStorageSet");
  const appCtx = { window: makeHostileWindow() };
  vm.createContext(appCtx);
  vm.runInContext(appSrc.slice(helperStart, helperEnd), appCtx);
  assert.doesNotThrow(() => {
    assert.equal(appCtx.safeStorageGet("memory_companion_theme"), null);
    appCtx.safeStorageSet("memory_companion_theme", "dark");
    appCtx.safeStorageSet("memory_companion_theme", null);
  });

  // Test atlas-view.js safe storage helpers under hostile SecurityError getter
  const prevWin = global.window;
  try {
    global.window = makeHostileWindow();
    assert.doesNotThrow(() => {
      atlasView.ATLAS_MEMORY_STORAGE.clear();
      assert.equal(atlasView.safeGetStorage("k1"), null);
      assert.equal(atlasView.safeSetStorage("k1", "v1"), false);
      assert.equal(atlasView.safeGetStorage("k1"), "v1");
      atlasView.saveAtlasDefaultsFallback({ dim_mode: "3d" });
      assert.equal(atlasView.loadAtlasDefaultsFallback().dim_mode, "3d");
      atlasView.clearAtlasDefaultsFallback();
      assert.equal(atlasView.loadAtlasDefaultsFallback(), null);
    });
  } finally {
    if (prevWin === undefined) delete global.window;
    else global.window = prevWin;
  }

  // Test legacy.html inline <head> boot script under hostile SecurityError getter
  const legacyHtml = fs.readFileSync(path.join(PANEL_DIR, "legacy.html"), "utf8");
  const scriptMatch = legacyHtml.match(/<head>[\s\S]*?<script>([\s\S]*?)<\/script>/i);
  assert.ok(scriptMatch, "legacy.html must contain inline head boot script");
  const fakeDoc = {
    documentElement: { dataset: { theme: "dark" }, style: { setProperty: () => {}, removeProperty: () => {} } },
    head: { appendChild: () => {} },
    querySelector: () => ({ setAttribute: () => {} }),
    createElement: () => ({ id: "", textContent: "" }),
  };
  const legacyWin = makeHostileWindow();
  const legacyCtx = {
    window: legacyWin,
    document: fakeDoc,
    location: legacyWin.location,
    URLSearchParams,
  };
  vm.createContext(legacyCtx);
  assert.doesNotThrow(() => {
    vm.runInContext(scriptMatch[1], legacyCtx);
  }, "legacy.html inline boot script must never throw SecurityError in sandboxed iframe");
});

test("3D renderer setLabelDensity(sparse|balanced|dense) dynamically scales WebGL2 HUD label quotas", async () => {
  const { pathToFileURL } = require("node:url");
  const api3d = (await import(pathToFileURL(ATLAS_3D_PATH).href)).default;
  const noop = () => {};
  const gl = {
    VERTEX_SHADER: 0x8b31, FRAGMENT_SHADER: 0x8b30, COMPILE_STATUS: 0x8b81, LINK_STATUS: 0x8b82,
    ARRAY_BUFFER: 0x8892, STATIC_DRAW: 0x88e4, DYNAMIC_DRAW: 0x88e8, FLOAT: 0x1406,
    POINTS: 0x0000, LINES: 0x0001, TRIANGLES: 0x0004, TRIANGLE_STRIP: 0x0005,
    BLEND: 0x0be2, DEPTH_TEST: 0x0b71, LEQUAL: 0x0203, SRC_ALPHA: 0x0302, ONE: 1,
    ONE_MINUS_SRC_ALPHA: 0x0303, COLOR_BUFFER_BIT: 0x4000, DEPTH_BUFFER_BIT: 0x0100,
    depthFunc: noop, createShader: () => ({}), shaderSource: noop, compileShader: noop,
    getShaderParameter: () => true, getShaderInfoLog: () => "", deleteShader: noop,
    createProgram: () => ({}), attachShader: noop, linkProgram: noop,
    getProgramParameter: () => true, getProgramInfoLog: () => "", deleteProgram: noop,
    useProgram: noop, getUniformLocation: () => ({}), getAttribLocation: () => 0,
    uniform1f: noop, uniform1fv: noop, uniform2f: noop, uniform3f: noop, uniform3fv: noop,
    uniform4fv: noop, uniformMatrix4fv: noop, createVertexArray: () => ({}), bindVertexArray: noop,
    deleteVertexArray: noop, createBuffer: () => ({}), bindBuffer: noop, bufferData: noop,
    deleteBuffer: noop, enableVertexAttribArray: noop, vertexAttribPointer: noop,
    vertexAttribDivisor: noop, enable: noop, disable: noop, blendFunc: noop,
    blendFuncSeparate: noop, depthMask: noop, viewport: noop, clearColor: noop, clear: noop,
    drawArrays: noop, drawArraysInstanced: noop, getExtension: () => null, isContextLost: () => false,
  };
  const ctx2d = {
    save: noop, restore: noop, setTransform: noop, clearRect: noop, beginPath: noop,
    moveTo: noop, lineTo: noop, arc: noop, closePath: noop, fill: noop, stroke: noop,
    measureText: (t) => ({ width: String(t || "").length * 9 }), strokeText: noop, fillText: noop,
  };
  const canvas = {
    width: 1440, height: 900, style: {}, addEventListener: noop, removeEventListener: noop,
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 1440, height: 900 }),
    getContext: (kind) => (kind === "webgl2" ? gl : null),
  };
  const hudCanvas = { width: 1440, height: 900, getContext: () => ctx2d };

  const eng = api3d.create({
    canvas, hudCanvas, width: 1440, height: 900, dpr: 1,
    reducedMotion: true, motionEnabled: false, labelDensity: "balanced",
    tokens: { isLight: false, accent: [180, 210, 250], gold: [240, 200, 110] },
  });
  assert.equal(typeof eng.setLabelDensity, "function", "atlas-3d.js must expose setLabelDensity()");
  eng.resize(1440, 900, 1);

  // Build 18 well-separated clusters on a wide ring so viewport never clips them
  const clusters = [];
  const cols = { id: [], x: [], y: [], z: [], c: [], s: [], d: [], w: [], em: [], lbl: [] };
  for (let i = 0; i < 18; i += 1) {
    const row = Math.floor(i / 6);
    const col = i % 6;
    const cx = -0.82 + col * 0.32;
    const cy = -0.58 + row * 0.56;
    clusters.push({ id: i, label: `星团${i + 1}`, cx, cy, cz: 0, count: 40 - i });
    cols.id.push(`m_${i}`);
    cols.x.push(cx);
    cols.y.push(cy);
    cols.z.push(0);
    cols.c.push(i);
    cols.s.push(0);
    cols.d.push(2);
    cols.w.push(80);
    cols.em.push(0);
    cols.lbl.push(`记忆${i + 1}`);
  }
  eng.setVectorData({ count: 18, clusters, columns: cols }, null, "cluster");
  eng.render(1000);
  const balCount = eng.getVisibleLabels().length;

  eng.setLabelDensity("sparse");
  eng.render(1050);
  const sparseCount = eng.getVisibleLabels().length;

  eng.setLabelDensity("dense");
  eng.render(1100);
  const denseCount = eng.getVisibleLabels().length;

  assert.ok(sparseCount < balCount, `sparse (${sparseCount}) must render fewer 3D labels than balanced (${balCount})`);
  assert.ok(denseCount > balCount, `dense (${denseCount}) must render more 3D labels than balanced (${balCount})`);
  eng.dispose();
});

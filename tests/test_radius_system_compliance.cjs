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

const CSS_FILES = [
  "theme-tokens.css",
  "app.css",
  "people.css",
  "atlas.css",
  "acl.css",
  "brand-icon.css",
];

const CANONICAL_STANDARD = {
  "--mc-radius-micro": 4,
  "--mc-radius-xs": 6,
  "--mc-radius-sm": 8,
  "--mc-radius-md": 12,
  "--mc-radius-lg": 16,
  "--mc-radius-xl": 20,
  "--mc-radius-pill": 999,
};

const CANONICAL_COMPACT = {
  "--mc-radius-micro": 4,
  "--mc-radius-xs": 4,
  "--mc-radius-sm": 6,
  "--mc-radius-md": 10,
  "--mc-radius-lg": 12,
  "--mc-radius-xl": 16,
};

function stripCommentsPreserveLines(css) {
  return css.replace(/\/\*[\s\S]*?\*\//g, (m) => "\n".repeat((m.match(/\n/g) || []).length));
}

function parseLeafRules(css) {
  const cleaned = stripCommentsPreserveLines(css);
  const rules = [];
  const re = /([^{};]+)\{([^{}]+)\}/g;
  let m;
  while ((m = re.exec(cleaned)) !== null) {
    const selector = m[1].replace(/\s+/g, " ").trim();
    const body = m[2];
    const line = cleaned.slice(0, m.index).split("\n").length;
    rules.push({ selector, body, line });
  }
  return rules;
}

function readPanelFile(name) {
  return fs.readFileSync(path.join(PANEL_DIR, name), "utf8");
}

test("Single source of truth: theme-tokens.css loaded before app.css & people.css with even-grid monotonic tokens", () => {
  const tokensCss = readPanelFile("theme-tokens.css");
  const legacyHtml = readPanelFile("legacy.html");
  const peopleHtml = readPanelFile("people.html");
  const appCss = readPanelFile("app.css");
  const peopleCss = readPanelFile("people.css");

  const legacyTok = /href="\.\/theme-tokens\.css\?v=([^"]+)"/.exec(legacyHtml);
  const legacyApp = /href="\.\/app\.css\?v=([^"]+)"/.exec(legacyHtml);
  assert.ok(legacyTok && legacyApp, "legacy.html must load versioned theme-tokens.css and app.css");
  assert.equal(legacyTok[1], legacyApp[1], "legacy.html theme-tokens.css and app.css versions must match");
  assert.ok(legacyTok.index < legacyApp.index, "legacy.html must load theme-tokens.css before app.css");

  const peopleTok = /href="\.\/theme-tokens\.css\?v=([^"]+)"/.exec(peopleHtml);
  const peopleMain = /href="\.\/people\.css\?v=([^"]+)"/.exec(peopleHtml);
  assert.ok(peopleTok && peopleMain && peopleTok.index < peopleMain.index, "people.html must load theme-tokens.css before people.css");

  const rules = parseLeafRules(tokensCss);
  const rootRule = rules.find((r) => r.selector === ":root");
  const compactRule = rules.find((r) => r.selector === ':root[data-density="compact"]');
  assert.ok(rootRule, "theme-tokens.css must define :root");
  assert.ok(compactRule, 'theme-tokens.css must define :root[data-density="compact"]');

  for (const [token, expectedPx] of Object.entries(CANONICAL_STANDARD)) {
    const m = new RegExp(`${token}\\s*:\\s*(\\d+)px\\s*;`).exec(rootRule.body);
    assert.ok(m, `theme-tokens.css :root missing ${token}: ${expectedPx}px`);
    const val = Number(m[1]);
    assert.equal(val, expectedPx);
    if (token !== "--mc-radius-pill") {
      assert.equal(val % 2, 0, `${token} must sit on an even pixel grid`);
    }
  }
  const stdOrder = ["--mc-radius-micro", "--mc-radius-xs", "--mc-radius-sm", "--mc-radius-md", "--mc-radius-lg", "--mc-radius-xl"].map(
    (k) => CANONICAL_STANDARD[k]
  );
  for (let i = 1; i < stdOrder.length; i++) {
    assert.ok(stdOrder[i] > stdOrder[i - 1], "standard radius ladder must be strictly increasing");
  }

  for (const [token, expectedPx] of Object.entries(CANONICAL_COMPACT)) {
    const m = new RegExp(`${token}\\s*:\\s*(\\d+)px\\s*;`).exec(compactRule.body);
    assert.ok(m, `theme-tokens.css compact missing ${token}: ${expectedPx}px`);
    const val = Number(m[1]);
    assert.equal(val, expectedPx);
    assert.equal(val % 2, 0, `compact ${token} must sit on an even pixel grid`);
  }

  // Backward-compatible aliases must stay wired to canonical tokens
  for (const [alias, target] of [
    ["--r-xs", "--mc-radius-xs"],
    ["--r-sm", "--mc-radius-sm"],
    ["--r-md", "--mc-radius-md"],
    ["--r-lg", "--mc-radius-lg"],
    ["--r-xl", "--mc-radius-xl"],
    ["--radius", "--mc-radius-lg"],
  ]) {
    assert.ok(
      new RegExp(`${alias}\\s*:\\s*var\\(${target}\\)\\s*;`).test(rootRule.body),
      `alias ${alias} must point to var(${target})`
    );
  }

  // No duplicate radius token re-definitions in app.css or people.css
  assert.equal(/--r-(?:xs|sm|md|lg|xl)\s*:\s*\d+px/.test(appCss), false, "app.css must not redefine --r-* pixel literals");
  assert.equal(/--radius\s*:\s*\d+px/.test(peopleCss), false, "people.css must not redefine --radius pixel literals");
});

test("Zero raw-pixel border-radius, zero legacy 99px, and zero lying fallbacks across all panel CSS and JS", () => {
  const radRe = /(border(?:-(?:top|bottom)-(?:left|right))?-radius)\s*:\s*([^;}\n]+)/gi;
  const rawViolations = [];
  const fallbackViolations = [];
  const legacy99Hits = [];

  for (const file of CSS_FILES) {
    const src = readPanelFile(file);
    if (/(?<!\d)99px\b/.test(src)) {
      legacy99Hits.push(file);
    }
    if (file === "theme-tokens.css") continue;

    for (const { selector, body, line } of parseLeafRules(src)) {
      const isCinema = /data-ui-mode="cinema"/.test(selector);
      let m;
      radRe.lastIndex = 0;
      while ((m = radRe.exec(body)) !== null) {
        const val = m[2].replace(/\s+/g, " ").trim();
        if (val === "0" || val === "50%" || val === "inherit") continue;
        if (isCinema && val === "2px") continue;

        // Validate every var(--mc-radius-*, fallback) fallback matches canonical value
        const fbRe = /var\(\s*(--mc-radius-[a-z]+)\s*,\s*([^)]+)\)/g;
        let fm;
        while ((fm = fbRe.exec(val)) !== null) {
          const tok = fm[1];
          const fb = fm[2].trim();
          const expected = `${CANONICAL_STANDARD[tok]}px`;
          if (fb !== expected) {
            fallbackViolations.push(`${file}:${line} ${selector} -> ${tok} fallback ${fb} != ${expected}`);
          }
        }

        // Allow explicit concentric calc(var(--mc-radius-*) - Npx)
        const withoutConcentricCalc = val.replace(/calc\(\s*var\(--mc-radius-(?:xs|sm|md|lg|xl)\)\s*-\s*[24]px\s*\)/g, "");
        const withoutVars = withoutConcentricCalc.replace(/var\([^)]*\)/g, "");
        if (/\d+(?:\.\d+)?(?:px|rem|em)\b/i.test(withoutVars)) {
          rawViolations.push(`${file}:${line} ${selector} -> ${val}`);
        }
      }
    }
  }

  // Also scan JS inline styles for hardcoded border-radius
  for (const name of fs.readdirSync(PANEL_DIR)) {
    if (!name.endsWith(".js")) continue;
    const src = readPanelFile(name);
    const jsRe = /border-radius\s*:\s*(\d+(?:\.\d+)?(?:px|rem|em))/gi;
    let jm;
    while ((jm = jsRe.exec(src)) !== null) {
      const line = src.slice(0, jm.index).split("\n").length;
      rawViolations.push(`${name}:${line} inline -> ${jm[0]}`);
    }
  }

  assert.deepEqual(legacy99Hits, [], "zero legacy 99px allowed across panel CSS");
  assert.deepEqual(fallbackViolations, [], "zero mismatched radius fallbacks allowed");
  assert.deepEqual(rawViolations, [], "zero hardcoded pixel border-radius allowed in panel CSS/JS");
});

test("Unified non-pill control geometry, Atlas 0-pill Swiss guard, cinema 0-radius guard, and zero thick-border bevel distortion", () => {
  const appCss = readPanelFile("app.css");
  const peopleCss = readPanelFile("people.css");
  const atlasCss = readPanelFile("atlas.css");
  const aclCss = readPanelFile("acl.css");
  const biCss = readPanelFile("brand-icon.css");

  // 1. Atlas Swiss Editorial strict guards
  assert.equal(/999px/.test(atlasCss), false, "atlas.css must contain 0 999px");
  assert.equal(/--mc-radius-pill/.test(atlasCss), false, "atlas.css must contain 0 --mc-radius-pill");
  assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(atlasCss), false, "atlas.css must contain 0 #hex");
  assert.equal(/backdrop-filter\s*:/i.test(atlasCss), false, "atlas.css must contain 0 backdrop-filter");
  assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(peopleCss), false, "people.css must contain 0 #hex");
  assert.equal(/rgba?\s*\(/i.test(peopleCss), false, "people.css must contain 0 rgb/rgba");
  assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(aclCss), false, "acl.css must contain 0 #hex");

  // 2. Strict Apple HIG pill whitelist: --mc-radius-pill only on dots, switch tracks/knobs, slim bars, scrollbars, spinners, vertical ::before indicators, and true circular icon buttons
  const pillAllowedRe = /(?:dot|pip|track|knob|switch|bar|fill|meter|scrollbar|::before|::after|ring|spinner|lightbox-close|edit-badge|glyph-solid|glyph-ring|acl-node i|import-step i|mx-rh i|mx-ch i|mc-as-dots i)/i;
  const pillForbiddenRe = /(?:\.btn|\.tool-btn|\.topbar-search|\.rail-search-btn|\.theme-toggle|\.badge|\.pill|\.toast|kbd|\.mc-readiness-pill|\.mc-tip-btn|\.chip|\.atlas-pill-btn|\.mc-as-toggle|\.acl-isolate-toggle)(?![\w-])/i;
  for (const fname of CSS_FILES) {
    if (fname === "theme-tokens.css") continue;
    for (const { selector, body, line } of parseLeafRules(readPanelFile(fname))) {
      const isPseudoDotOrBar = /:{1,2}(?:before|after)\b/i.test(selector);
      if (/--mc-radius-pill/.test(body)) {
        assert.ok(
          pillAllowedRe.test(selector) && (isPseudoDotOrBar || !pillForbiddenRe.test(selector)),
          `${fname}:${line} ${selector} violates strict pill whitelist (only circles/dots/switches/slim bars/scrollbars allowed)`
        );
      }
      if (!isPseudoDotOrBar && pillForbiddenRe.test(selector)) {
        assert.equal(
          /--mc-radius-pill|999px|99px/.test(body),
          false,
          `${fname}:${line} ${selector} must use unified non-pill geometry`
        );
      }
    }
  }

  // 3. Cinema mode keeps brutalist 0px corners intact
  const cinemaZeroCount = [appCss, aclCss, biCss].reduce((acc, css) => {
    return acc + parseLeafRules(css).filter((r) => /data-ui-mode="cinema"/.test(r.selector) && /border-radius\s*:\s*0(?:\s*;|\s*$)/m.test(r.body)).length;
  }, 0);
  assert.ok(cinemaZeroCount >= 28, `cinema mode must keep >=28 zero-radius rules, got ${cinemaZeroCount}`);

  // 4. Zero thick-border (>=2px) bevel distortion inside rounded blocks
  const bevelViolations = [];
  for (const file of CSS_FILES) {
    if (file === "theme-tokens.css") continue;
    for (const { selector, body, line } of parseLeafRules(readPanelFile(file))) {
      const hasThickSide = /border-(?:left|top|right|bottom)\s*:\s*[2-9]\d*px/i.test(body);
      const radMatch = /border(?:-(?:top|bottom)-(?:left|right))?-radius\s*:\s*([^;}\n]+)/i.exec(body);
      if (hasThickSide && radMatch && radMatch[1].trim() !== "0") {
        bevelViolations.push(`${file}:${line} ${selector}`);
      }
    }
  }
  assert.deepEqual(bevelViolations, [], "zero thick-side border + border-radius bevel distortion allowed");

  // 5. Verify inset ::before replacements exist for .kpi, .block-row, .atlas-ins-quote, .acl-peer-row, .cinema-readout
  assert.ok(/\.kpi::before\s*\{[^}]*top:\s*10px;[^}]*bottom:\s*10px;/s.test(appCss), ".kpi::before must be inset away from card corners");
  assert.ok(/\.block-row::before\s*\{[^}]*border-radius:\s*var\(--mc-radius-pill\);/s.test(appCss), ".block-row::before must render inset vertical pill");
  assert.ok(/\.atlas-ins-quote::before\s*\{[^}]*border-radius:\s*var\(--mc-radius-micro,\s*4px\);/s.test(atlasCss), ".atlas-ins-quote::before must render inset bar with zero 999px");
  assert.ok(/\.acl-peer-row\.is-readable::before/.test(aclCss), ".acl-peer-row status indicators must use inset ::before bar instead of border-left");
  assert.equal(/\.acl-peer-row\.(?:is-readable|is-denied|is-isolated)\s*\{[^}]*border-left\s*:/s.test(aclCss), false, ".acl-peer-row modifiers must not use thick border-left on rounded row");
  assert.ok(/\.cinema-readout::before\s*\{[^}]*width:\s*2px;/s.test(appCss), ".cinema-readout must render accent indicator via ::before");
  assert.equal(/\.cinema-readout\s*\{[^}]*border-left\s*:/s.test(appCss), false, ".cinema-readout must not use thick border-left");

  // 6. Zero transition: all across all panel CSS files (60fps GPU-friendly animation hygiene)
  const transitionAllViolations = [];
  for (const file of CSS_FILES) {
    const src = readPanelFile(file);
    for (const { selector, body, line } of parseLeafRules(src)) {
      if (/\btransition\s*:\s*all\b/i.test(body)) {
        transitionAllViolations.push(`${file}:${line} ${selector}`);
      }
    }
  }
  assert.deepEqual(transitionAllViolations, [], "zero transition: all declarations allowed across panel CSS");

  // 7. All 14 light traditional palettes pass WCAG AA >= 4.6:1 for both --bg and --surface on --accent
  const tokensCss = readPanelFile("theme-tokens.css");
  const relLum = (hex) => {
    const h = hex.replace("#", "");
    const chans = [0, 2, 4].map((i) => {
      const c = parseInt(h.slice(i, i + 2), 16) / 255;
      return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
    });
    return 0.2126 * chans[0] + 0.7152 * chans[1] + 0.0722 * chans[2];
  };
  const contrastRatio = (c1, c2) => {
    const l1 = relLum(c1);
    const l2 = relLum(c2);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  };
  const lightPaletteRe = /:root\[data-palette="([^"]+)"\]\[data-theme="light"\]\s*\{([^}]+)\}/g;
  let checkedPalettes = 0;
  let pm;
  while ((pm = lightPaletteRe.exec(tokensCss)) !== null) {
    checkedPalettes += 1;
    const pname = pm[1];
    const body = pm[2];
    const bg = /--bg:\s*(#[0-9a-fA-F]{6})/.exec(body)[1];
    const surf = /--surface:\s*(#[0-9a-fA-F]{6})/.exec(body)[1];
    const acc = /--accent:\s*(#[0-9a-fA-F]{6})/.exec(body)[1];
    assert.ok(contrastRatio(bg, acc) >= 4.6, `${pname} light --bg(${bg}) on --accent(${acc}) must reach WCAG AA >= 4.6:1`);
    assert.ok(contrastRatio(surf, acc) >= 4.6, `${pname} light --surface(${surf}) on --accent(${acc}) must reach WCAG AA >= 4.6:1`);
  }
  assert.equal(checkedPalettes, 14, "all 14 light traditional palettes must be WCAG AA audited");
});

test("Real Chromium Playwright computed-style concentricity across legacy.html (comfortable/compact/cinema) and people.html", async (t) => {
  if (!playwright) {
    t.skip("playwright not available in current environment");
    return;
  }

  const mime = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
  };

  const server = http.createServer((req, res) => {
    const cleanPath = decodeURIComponent((req.url || "/").split("?")[0]);
    if (cleanPath === "/api/plugin/page/bridge-sdk.js") {
      res.writeHead(200, { "Content-Type": "application/javascript; charset=utf-8" });
      res.end("window.AstrBotPluginView = { apiFetch: async () => ({ ok: true, json: async () => ({}) }) };");
      return;
    }
    const target = path.join(PANEL_DIR, cleanPath.replace(/^\/+/, ""));
    if (!target.startsWith(PANEL_DIR) || !fs.existsSync(target) || fs.statSync(target).isDirectory()) {
      res.writeHead(404);
      res.end("not found");
      return;
    }
    const ext = path.extname(target).toLowerCase();
    res.writeHead(200, { "Content-Type": mime[ext] || "application/octet-stream" });
    fs.createReadStream(target).pipe(res);
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  const baseUrl = `http://127.0.0.1:${port}`;
  let browser;
  try {
    browser = await playwright.chromium.launch({ headless: true });
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });

    // Load a clean DOM harness backed by real theme-tokens.css + app.css + acl.css + atlas.css + brand-icon.css
    await page.setContent(`<!doctype html><html lang="zh-CN" data-theme="light" data-density="comfortable"><head>
      <link rel="stylesheet" href="${baseUrl}/theme-tokens.css" />
      <link rel="stylesheet" href="${baseUrl}/app.css" />
      <link rel="stylesheet" href="${baseUrl}/acl.css" />
      <link rel="stylesheet" href="${baseUrl}/atlas.css" />
      <link rel="stylesheet" href="${baseUrl}/brand-icon.css" />
    </head><body>
      <span class="brand-mark" id="brandMark"></span>
      <button class="nav-item" id="navItem"></button>
      <button class="rail-search-btn" id="railSearch"><kbd class="rail-search-kbd" id="railKbd">Ctrl K</kbd></button>
      <button class="theme-toggle" id="themeToggle"><span class="theme-toggle-track" id="themeTrack"></span></button>
      <div class="topbar-search" id="topSearch"></div>
      <button class="tool-btn" id="toolBtn"></button>
      <button class="btn" id="bodyBtn"></button>
      <section class="mc-readiness-bar" id="readinessBar"><span class="mc-readiness-pill" id="readinessPill">ok</span></section>
      <div class="kpi" id="kpiCard"></div>
      <section class="card" id="mainCard"><button class="row" id="innerRow"><span class="scope-icon" id="scopeIcon"></span><span class="badge" id="rowBadge">进入</span></button></section>
      <nav class="config-nav" id="cfgNav"><button id="cfgNavBtn">模块</button></nav>
      <div class="mc-structured-status-card" id="structCard"><div class="mc-structured-tier-row" id="structRow"><span class="mc-tier-badge" id="structBadge">T1</span></div></div>
      <div class="batch-bar" id="batchBar"><span class="batch-bar-summary" id="batchSummary">3</span><div class="batch-tune-panel" id="batchTune"><input class="batch-tune-input" id="batchInput" /></div></div>
      <div class="prompt-card" id="promptCard"><div class="prompt-contract-note" id="promptNote"></div><textarea class="prompt-editor" id="promptEditor"></textarea></div>
      <div class="studio-card" id="studioCard"><div class="studio-section" id="studioSection"><textarea class="studio-css-editor" id="studioEditor"></textarea></div></div>
      <div class="cfg-search-dialog" id="searchDialog"><button class="cfg-search-clear" id="searchClear">×</button></div>
      <div class="acl-modal" id="aclModal"></div>
      <div class="health-clinic-modal" id="clinicModal"><div class="health-clinic-backup-guard" id="clinicGuard"></div></div>
      <div class="mc-bi-overlay"><div class="mc-bi-modal" id="biModal"><div class="mc-bi-preview-card" id="biPreviewCard"><div class="mc-bi-mock-square" id="biMockSquare"></div></div></div></div>
      <div class="inline-confirm" id="confirmDialog"></div>
      <div class="toast" id="toastEl"></div>
      <div class="acl-tabs" id="aclTabs"><button class="acl-tab" id="aclTab"></button></div>
      <div class="acl-seg" id="aclSeg"><button class="acl-seg-btn" id="aclSegBtn"></button></div>
      <div class="atlas-seg" id="atlasSeg"><button class="atlas-seg-btn" id="atlasSegBtn"></button></div>
      <div class="atlas-filters" id="atlasFilters"><div class="atlas-filter-field"><select id="atlasFilterSelect"></select></div></div>
      <div class="atlas-index-panel" id="atlasIndexPanel"><div class="atlas-index-controls"><input id="atlasIndexInput" /></div></div>
      <div class="atlas-probe-panel" id="atlasProbePanel"><button class="atlas-probe-tool-btn" id="atlasProbeBtn"></button></div>
      <div class="atlas-postcard-card" id="atlasPostcard"><div class="atlas-postcard-preview-box" id="atlasPostcardBox"><div class="atlas-postcard-preview" id="atlasPostcardPreview"></div></div></div>
      <div class="atlas-label-chip" id="atlasChip"></div>
    </body></html>`, { waitUntil: "networkidle" });

    const measureLegacy = () =>
      page.evaluate(() => {
        const px = (id) => parseFloat(getComputedStyle(document.getElementById(id)).borderTopLeftRadius);
        const padMin = (id) => {
          const cs = getComputedStyle(document.getElementById(id));
          return Math.min(parseFloat(cs.paddingTop) || 0, parseFloat(cs.paddingLeft) || 0);
        };
        return {
          brandMark: px("brandMark"),
          navItem: px("navItem"),
          railSearch: px("railSearch"),
          railKbd: px("railKbd"),
          themeToggle: px("themeToggle"),
          themeTrack: px("themeTrack"),
          topSearch: px("topSearch"),
          toolBtn: px("toolBtn"),
          bodyBtn: px("bodyBtn"),
          readinessBar: px("readinessBar"),
          readinessPill: px("readinessPill"),
          kpiCard: px("kpiCard"),
          mainCard: px("mainCard"),
          innerRow: px("innerRow"),
          scopeIcon: px("scopeIcon"),
          rowBadge: px("rowBadge"),
          cfgNav: px("cfgNav"),
          cfgNavPad: padMin("cfgNav"),
          cfgNavBtn: px("cfgNavBtn"),
          structCard: px("structCard"),
          structRow: px("structRow"),
          structBadge: px("structBadge"),
          batchBar: px("batchBar"),
          batchBarPad: padMin("batchBar"),
          batchSummary: px("batchSummary"),
          batchTune: px("batchTune"),
          batchInput: px("batchInput"),
          promptCard: px("promptCard"),
          promptNote: px("promptNote"),
          promptEditor: px("promptEditor"),
          studioCard: px("studioCard"),
          studioSection: px("studioSection"),
          studioEditor: px("studioEditor"),
          searchDialog: px("searchDialog"),
          aclModal: px("aclModal"),
          clinicModal: px("clinicModal"),
          clinicGuard: px("clinicGuard"),
          biModal: px("biModal"),
          biPreviewCard: px("biPreviewCard"),
          biMockSquare: px("biMockSquare"),
          confirmDialog: px("confirmDialog"),
          toastEl: px("toastEl"),
          aclTabs: px("aclTabs"),
          aclTab: px("aclTab"),
          aclSeg: px("aclSeg"),
          aclSegBtn: px("aclSegBtn"),
          atlasSeg: px("atlasSeg"),
          atlasSegBtn: px("atlasSegBtn"),
          atlasFilters: px("atlasFilters"),
          atlasFilterSelect: px("atlasFilterSelect"),
          atlasIndexPanel: px("atlasIndexPanel"),
          atlasIndexInput: px("atlasIndexInput"),
          atlasProbePanel: px("atlasProbePanel"),
          atlasProbeBtn: px("atlasProbeBtn"),
          atlasPostcard: px("atlasPostcard"),
          atlasPostcardBox: px("atlasPostcardBox"),
          atlasPostcardPreview: px("atlasPostcardPreview"),
          atlasChip: px("atlasChip"),
        };
      });

    // 1. Comfortable mode checks
    const comfy = await measureLegacy();
    assert.equal(comfy.mainCard, 16);
    assert.equal(comfy.kpiCard, 16);
    assert.equal(comfy.readinessBar, 16);
    assert.equal(comfy.innerRow, 8);
    assert.equal(comfy.scopeIcon, 6);
    assert.equal(comfy.rowBadge, 6);
    assert.equal(comfy.readinessPill, 6);
    assert.ok(comfy.scopeIcon < comfy.innerRow && comfy.innerRow < comfy.mainCard, "strict concentric nesting: scopeIcon < row < card");

    // Unified 8px interactive controls & 6px kbd badges
    for (const k of ["brandMark", "navItem", "railSearch", "themeToggle", "topSearch", "toolBtn", "bodyBtn"]) {
      assert.equal(comfy[k], 8, `Unified control ${k} must compute to 8px`);
    }
    assert.equal(comfy.railKbd, 6, "rail-search-kbd must compute to 6px");
    assert.ok(comfy.railKbd < comfy.railSearch, "kbd must be strictly concentric inside search button");
    assert.equal(comfy.themeTrack, 999, "internal switch track stays pill");

    // All 4 major modals unified at 20px, inline confirm dialog at 16px, toast at 12px
    for (const m of ["searchDialog", "aclModal", "clinicModal", "biModal"]) {
      assert.equal(comfy[m], 20, `major modal ${m} must compute to 20px`);
    }
    assert.equal(comfy.confirmDialog, 16);
    assert.equal(comfy.toastEl, 12);

    // Exact Apple HIG concentric pairs (R_inner == max(4, R_outer - pad) & strict monotonicity)
    assert.equal(comfy.cfgNav - comfy.cfgNavPad, comfy.cfgNavBtn, "config-nav(16) - pad(8) == button(8)");
    assert.equal(comfy.batchBar - comfy.batchBarPad, comfy.batchSummary, "batch-bar(20) - pad(12) == summary(8)");
    assert.equal(comfy.batchBar - comfy.batchBarPad, comfy.batchTune, "batch-bar(20) - pad(12) == tune-panel(8)");
    assert.ok(comfy.batchInput < comfy.batchTune && comfy.batchTune < comfy.batchBar, "batch nesting: 6 < 8 < 20");
    assert.ok(comfy.structBadge < comfy.structRow && comfy.structRow < comfy.structCard && comfy.structCard < comfy.mainCard, "structured status nesting: 4 < 6 < 8 < 16");
    assert.ok(comfy.promptEditor < comfy.promptCard && comfy.promptNote < comfy.promptCard, "prompt card nesting: 8 < 16");
    assert.ok(comfy.studioEditor < comfy.studioSection && comfy.studioSection < comfy.studioCard, "studio nesting: 6 < 8 < 16");
    assert.ok(comfy.clinicGuard < comfy.clinicModal, "clinic modal nesting: 8 < 20");
    assert.ok(comfy.biMockSquare < comfy.biPreviewCard && comfy.biPreviewCard < comfy.biModal, "brand-icon studio nesting: 8 < 12 < 20");
    assert.equal(comfy.aclTabs - comfy.aclTab, 4, "acl-tabs(12) - acl-tab(8) == 4px padding exact concentricity");
    assert.equal(comfy.aclSeg - comfy.aclSegBtn, 2, "acl-seg(8) - acl-seg-btn(6) == 2px padding exact concentricity");
    assert.equal(comfy.atlasSeg - comfy.atlasSegBtn, 2, "atlas-seg(8) - atlas-seg-btn(6) == 2px padding exact concentricity");
    assert.ok(comfy.atlasFilterSelect < comfy.atlasFilters, "atlas-filters(12) > select(8)");
    assert.ok(comfy.atlasIndexInput < comfy.atlasIndexPanel, "atlas-index-panel(12) > input(8)");
    assert.ok(comfy.atlasProbeBtn < comfy.atlasProbePanel, "atlas-probe-panel(12) > tool-btn(8)");
    assert.ok(comfy.atlasPostcardPreview < comfy.atlasPostcardBox && comfy.atlasPostcardBox < comfy.atlasPostcard, "atlas postcard nesting: 6 < 8 < 16");
    assert.equal(comfy.atlasChip, 6);

    // 2. Compact mode checks (strict monotonicity across every nested pair!)
    await page.evaluate(() => {
      document.documentElement.dataset.density = "compact";
    });
    const compact = await measureLegacy();
    assert.equal(compact.mainCard, 12);
    assert.equal(compact.innerRow, 6);
    assert.equal(compact.scopeIcon, 4);
    assert.ok(compact.scopeIcon < compact.innerRow && compact.innerRow < compact.mainCard, "compact mode must preserve scopeIcon(4) < row(6) < card(12)");
    assert.ok(compact.structBadge <= compact.structRow && compact.structRow < compact.structCard && compact.structCard < compact.mainCard, "compact structured status: 4 <= 4 < 6 < 12");
    assert.ok(compact.studioEditor < compact.studioSection && compact.studioSection < compact.studioCard, "compact studio nesting: 6 < 10 < 12");
    assert.ok(compact.biMockSquare < compact.biPreviewCard && compact.biPreviewCard < compact.biModal, "compact brand-icon nesting: 6 < 10 < 16");
    assert.equal(compact.aclTabs - compact.aclTab, 4, "compact acl-tabs(10) - acl-tab(6) == 4px");
    assert.equal(compact.aclSeg - compact.aclSegBtn, 2, "compact acl-seg(6) - acl-seg-btn(4) == 2px");
    assert.equal(compact.searchDialog, 16);
    assert.equal(compact.toastEl, 10);

    // 3. Cinema mode checks (0px brutalism preserved)
    await page.evaluate(() => {
      document.documentElement.dataset.density = "comfortable";
      document.documentElement.dataset.uiMode = "cinema";
    });
    const cinema = await measureLegacy();
    assert.equal(cinema.mainCard, 0, "cinema .card must stay 0px");
    assert.equal(cinema.themeToggle, 0, "cinema .theme-toggle must stay 0px");
    assert.equal(cinema.railSearch, 0, "cinema .rail-search-btn must stay 0px");

    // 4. People page cross-page parity check (comfortable + compact)
    await page.setContent(`<!doctype html><html lang="zh-CN" data-theme="light" data-density="comfortable"><head>
      <link rel="stylesheet" href="${baseUrl}/theme-tokens.css" />
      <link rel="stylesheet" href="${baseUrl}/people.css" />
    </head><body>
      <div class="tools"><button class="search-trigger" id="pSearch"><kbd id="pKbd">Ctrl K</kbd></button></div>
      <article class="card" id="pCard"><div class="avatar" id="pAvatar"></div><span class="chip" id="pChip">tag</span></article>
      <div class="cfg-search-dialog" id="pDialog"></div>
      <div class="toast" id="pToast"></div>
    </body></html>`, { waitUntil: "networkidle" });

    const measurePeople = () =>
      page.evaluate(() => {
        const px = (id) => parseFloat(getComputedStyle(document.getElementById(id)).borderTopLeftRadius);
        return {
          pSearch: px("pSearch"),
          pKbd: px("pKbd"),
          pCard: px("pCard"),
          pAvatar: px("pAvatar"),
          pChip: px("pChip"),
          pDialog: px("pDialog"),
          pToast: px("pToast"),
        };
      });

    const pComfy = await measurePeople();
    assert.equal(pComfy.pCard, comfy.mainCard, "people .card must equal console .card (16px)");
    assert.equal(pComfy.pDialog, comfy.searchDialog, "people .cfg-search-dialog must equal console (20px)");
    assert.equal(pComfy.pToast, comfy.toastEl, "people .toast must equal console (12px)");
    assert.equal(pComfy.pSearch, comfy.railSearch, "people search button must equal console (8px)");
    assert.equal(pComfy.pKbd, 4, "people <kbd> inside 8px search trigger must step down to micro-concentric 4px");
    assert.ok(pComfy.pKbd < pComfy.pSearch, "people <kbd> must be strictly concentric inside search trigger");
    assert.ok(pComfy.pChip < pComfy.pAvatar && pComfy.pAvatar < pComfy.pCard, "people concentricity: chip(6) < avatar(8) < card(16)");

    await page.evaluate(() => {
      document.documentElement.dataset.density = "compact";
    });
    const pCompact = await measurePeople();
    assert.equal(pCompact.pCard, 12);
    assert.equal(pCompact.pAvatar, 6);
    assert.equal(pCompact.pChip, 4);
    assert.ok(pCompact.pChip < pCompact.pAvatar && pCompact.pAvatar < pCompact.pCard, "people compact concentricity: 4 < 6 < 12");
  } finally {
    if (browser) await browser.close();
    await new Promise((resolve) => server.close(resolve));
  }
});

"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const readPanel = (name) => fs.readFileSync(path.join(PANEL_DIR, name), "utf8");

function hexToRgb(hex) {
  const h = hex.replace("#", "");
  return [
    parseInt(h.slice(0, 2), 16),
    parseInt(h.slice(2, 4), 16),
    parseInt(h.slice(4, 6), 16),
  ];
}

function relLum(rgb) {
  const lin = rgb.map((c) => {
    const v = c / 255;
    return v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
  });
  return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2];
}

function contrastRatio(hexA, hexB) {
  const l1 = relLum(hexToRgb(hexA));
  const l2 = relLum(hexToRgb(hexB));
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

test("ACL hero layout separates heroActionPill from .acl-win-hero-main so mobile <=640px wraps cleanly", () => {
  const aclJs = readPanel("acl-view.js");
  const aclCss = readPanel("acl.css");

  assert.match(
    aclJs,
    /<div class="acl-win-hero">[\s\S]*?<div class="acl-win-hero-main">[\s\S]*?<\/div>\s*" \+\s*heroActionPill \+\s*"<\/div>"/,
    "heroActionPill must be a direct sibling child of .acl-win-hero outside .acl-win-hero-main"
  );
  assert.match(aclCss, /\.acl-win-hero-main\s*\{[^}]*flex:\s*1 1 200px;/s);
  assert.match(aclCss, /@media \(max-width:\s*640px\)\s*\{[\s\S]*?\.acl-win-hero-main\s*\{\s*flex:\s*1 1 100%;\s*\}/);
});

test("Light theme --danger (#b91c1c) and --c-group (#0c625b) pass WCAG AA >= 4.5:1 across tinted surfaces", () => {
  const tokensCss = readPanel("theme-tokens.css");
  const appCss = readPanel("app.css");

  const tokenLight = /:root\[data-theme="light"\]\s*\{([^}]*)\}/.exec(tokensCss);
  assert.ok(tokenLight, "theme-tokens.css must define :root[data-theme='light']");
  assert.match(tokenLight[1], /--danger:\s*#b91c1c;/);

  const appLight = /\[data-theme="light"\]\s*\{([^}]*--danger:[^}]*)\}/.exec(appCss);
  assert.ok(appLight, "app.css must define [data-theme='light'] base block");
  assert.match(appLight[1], /--danger:\s*#b91c1c;/);

  const appSem = /\[data-theme="light"\]\s*\{([^}]*--c-group:[^}]*)\}/.exec(appCss);
  assert.ok(appSem, "app.css must define [data-theme='light'] semantic block");
  assert.match(appSem[1], /--c-group:\s*#0c625b;/);

  for (const bg of ["#f3eaeb", "#fef4f4", "#f3f5f6", "#ffffff"]) {
    assert.ok(contrastRatio("#b91c1c", bg) >= 4.5, `#b91c1c on ${bg} must reach >= 4.5:1`);
  }
  for (const bg of ["#dae7e7", "#f4f6fa", "#ffffff"]) {
    assert.ok(contrastRatio("#0c625b", bg) >= 4.5, `#0c625b on ${bg} must reach >= 4.5:1`);
  }
});

test("Select copy, desktop config-field columns, inspect in-place filtering, non-blocking migrate clinic, bounded pre, mobile modals, concentric radii, and first-paint button reset", () => {
  const appJs = readPanel("app.js");
  const appCss = readPanel("app.css");
  const legacyHtml = readPanel("legacy.html");
  const peopleHtml = readPanel("people.html");
  const peopleCss = readPanel("people.css");

  assert.ok(appJs.includes('<option value="">暂不自动认领（导入后可再认领）</option>'));
  assert.ok(appJs.includes('engaged_window: "互动前后滑窗（推荐默认）"'));
  assert.match(appCss, /\.config-field\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1\.35fr\)\s+minmax\(280px,\s*1fr\);/s);

  assert.match(appJs, /go\("inspect",\s*\{\s*inPlace:\s*true,\s*preserveScroll:\s*false\s*\}\)/);
  assert.ok(appCss.includes("#inspectList.is-loading"));

  assert.ok(appJs.includes("healthClinic: { loading: true }"));
  assert.ok(appJs.includes("正在只读体检数据库…"));
  assert.ok(appJs.includes("abortHealthClinicRequests()"));
  assert.ok(appJs.includes("max-height:min(460px,58dvh);overflow:auto;"));

  assert.match(appCss, /\.cfg-search-head\s*\{[^}]*flex-wrap:\s*wrap;/s);
  assert.match(appCss, /\.cfg-search-count\s*\{[^}]*order:\s*5;[^}]*flex:\s*1 0 100%;/s);
  assert.match(appCss, /\.health-clinic-modal-body\s*\{[^}]*padding:\s*14px 16px 24px;/s);

  assert.match(appCss, /\.empty\s*\{[^}]*border-radius:\s*var\(--mc-radius-sm\);/s);
  assert.match(appCss, /\.mc-structured-status-card\s*\{[^}]*border-radius:\s*var\(--mc-radius-sm\);/s);

  assert.ok(legacyHtml.includes("button { background: transparent; border: 0; color: inherit; }"));
  assert.ok(peopleHtml.includes("button { background: transparent; border: 0; color: inherit; }"));
  assert.match(peopleCss, /\.card:active\s*\{\s*transform:\s*translateY\(0\)\s+scale\(0\.992\);\s*\}/);

  assert.match(appCss, /\.terminal-session\s*\{[^}]*white-space:\s*nowrap;[^}]*flex-shrink:\s*0;/);
  assert.match(appCss, /\.terminal-summary span\s*\{[^}]*white-space:\s*nowrap;[^}]*flex-shrink:\s*0;/);
  assert.match(appCss, /@media \(max-width:\s*760px\)[^\n]*\.terminal-summary\s*\{\s*flex-direction:\s*column;/);
});

test("Atlas modals release transform containing block, animate smoothly, avoid right-seam shift, close mobile drawer before popovers, dispose drawer on exit, reset 3D camera, and keep Escape/Tab working above open drawer", () => {
  const appCss = readPanel("app.css");
  const atlasCss = readPanel("atlas.css");
  const atlasJs = readPanel("atlas-view.js");

  assert.match(appCss, /\.content > \*\s*\{\s*animation:\s*viewIn 0\.36s var\(--ease-out\) backwards;\s*\}/);
  assert.match(atlasCss, /body\.is-atlas-active \.content > :has\(> \.atlas-root\)[\s\S]*?animation:\s*none;/);
  assert.equal(atlasCss.includes(".atlas-root.is-drawer-open .atlas-defaults-overlay"), false);

  assert.ok(atlasCss.includes("@keyframes atlasBackdropIn"));
  assert.ok(atlasCss.includes("@keyframes atlasModalIn"));
  assert.match(atlasCss, /\.drawer\.is-atlas-peek\s*\{[^}]*opacity 0\.18s/s);
  assert.match(atlasCss, /body\.is-atlas-modal-open #drawer\.is-atlas-peek\s*\{\s*opacity:\s*0;\s*\}/);

  assert.match(atlasJs, /function activateIndexRow\(pos\)[\s\S]{0,600}isNarrowViewport && els\.indexPanel && !els\.indexPanel\.hidden/);
  assert.match(atlasJs, /on\(els\.viewMenuToggle,\s*"click"[\s\S]{0,600}closePeekDrawer\(false\)/);
  assert.match(atlasJs, /const ownedByAtlas =[\s\S]{0,220}host\.closeDrawer\(\)/);
  assert.match(atlasJs, /st\.lastFittedViewKey = "";[\s\S]{0,180}closePeekDrawer\(false\)/);
  assert.match(atlasJs, /st\.renderer3d\.resetCamera\(false\)/);
  assert.match(atlasJs, /const activeModal = getActiveAtlasModal\(\);[\s\S]{0,600}else if \(isGlobalOverlayBlockingAtlas\(\)\)/);
});

test("Standalone cold-boot ?theme=dark|light URL query is not overwritten by server ui-preferences in app.js and people.js", async () => {
  const appJs = readPanel("app.js");
  const peopleJs = readPanel("people.js");

  assert.ok(appJs.includes("function readUrlTheme()"));
  assert.match(appJs, /const hasExplicitUrlTheme =[\s\S]{0,160}Boolean\(readUrlTheme\(\)\)[\s\S]{0,240}!hasExplicitUrlTheme/);
  assert.match(peopleJs, /const hasExplicitUrlTheme =[\s\S]{0,160}Boolean\(readUrlTheme\(\)\)[\s\S]{0,240}!hasExplicitUrlTheme/);

  const start = peopleJs.indexOf("function sanitizeCustomCss(");
  const end = peopleJs.indexOf("function esc(", start);
  const state = { theme: "dark", palette: "", density: "comfortable", customCss: "", explicitTheme: "", manualThemeToggled: false };
  const ctx = {
    state,
    readUrlTheme: () => "dark",
    getBridge: () => null,
    document: {
      documentElement: { dataset: { theme: "dark" } },
      head: { appendChild: () => {} },
      getElementById: () => null,
      createElement: () => ({ id: "", textContent: "" }),
    },
    applyPalette: () => {},
    applyTheme: (t) => { state.theme = t; },
    applyDensity: () => {},
    request: async () => ({ dark_mode: false, dark_mode_saved: true }),
  };
  vm.runInNewContext(peopleJs.slice(start, end) + "\nthis.loadPreferences = loadPreferences;", ctx);
  await ctx.loadPreferences();
  assert.equal(state.theme, "dark", "standalone explicit ?theme=dark URL query must not be overwritten by server dark_mode:false");
});

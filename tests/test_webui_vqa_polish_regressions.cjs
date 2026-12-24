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

test("Wave 9 VQA fixes: Atlas light/ivory --atlas-ink-3 AA, selected subtitle --text-2 AA, Atlas immersive hides overlays, mobile >=44px touch targets, Cinema Light backdrop + aria-hidden /, and Assembly 3D rAF yield", () => {
  const atlasCss = readPanel("atlas.css");
  const aclCss = readPanel("acl.css");
  const appCss = readPanel("app.css");
  const peopleCss = readPanel("people.css");
  const appJs = readPanel("app.js");

  const rgbContrast = (a, b) => {
    const l1 = relLum(a);
    const l2 = relLum(b);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  };

  // P1-1: Atlas Light & Archival Ivory --atlas-ink-3 contrast >= 5.2 / 5.5
  assert.match(atlasCss, /data-atlas-stage="light"[\s\S]*?--atlas-ink-3:\s*rgb\(86,\s*102,\s*126\);/);
  assert.match(atlasCss, /data-atlas-star-colorway="archival_ivory"[\s\S]*?--atlas-ink-3:\s*rgb\(98,\s*90,\s*79\);/);
  assert.ok(rgbContrast([86, 102, 126], [250, 252, 255]) >= 5.2, "Light --atlas-ink-3 on #fafcff must be >= 5.2:1");
  assert.ok(rgbContrast([86, 102, 126], [244, 247, 252]) >= 5.2, "Light --atlas-ink-3 on --atlas-glass-soft must be >= 5.2:1");
  assert.ok(rgbContrast([98, 90, 79], [249, 246, 240]) >= 5.5, "Archival Ivory --atlas-ink-3 on glass must be >= 5.5:1");
  assert.ok(rgbContrast([98, 90, 79], [239, 233, 222]) >= 5.5, "Archival Ivory --atlas-ink-3 on glass-soft must be >= 5.5:1");

  // P1-2: Selected item subtitles use --text-2 over --accent-soft
  assert.match(aclCss, /\.acl-win-item\.is-sel \.acl-win-sub\s*\{\s*color:\s*var\(--text-2\);\s*\}/);
  assert.match(appCss, /\.config-nav button\.is-active em\s*\{\s*color:\s*var\(--text-2\);\s*\}/);

  // P1-3: Atlas immersive mode hides floating probe panel, geo-spot pill, bottom popovers, and peek drawer
  const immBlock = /\.atlas-root\.is-immersive[\s\S]{0,600}?\{[\s\S]*?opacity:\s*0;\s*pointer-events:\s*none;\s*\}/.exec(atlasCss);
  assert.ok(immBlock, "atlas.css must define .atlas-root.is-immersive hide rule");
  for (const sel of [
    ".atlas-root.is-immersive .atlas-probe-panel",
    ".atlas-root.is-immersive .atlas-geo-spot-pill",
    ".atlas-root.is-immersive .atlas-bottom-popover",
    "body:has(.atlas-root.is-immersive) #drawer.is-atlas-peek",
  ]) {
    assert.ok(immBlock[0].includes(sel), `immersive rule must hide ${sel}`);
  }

  // P1-4: Mobile >=44px controls
  assert.match(appCss, /\.topbar-actions \.tool-btn\s*\{[^}]*min-width:\s*44px;[^}]*min-height:\s*44px;/s);
  assert.match(peopleCss, /@media \(max-width:\s*768px\)[\s\S]*?\.tools input\s*\{[^}]*min-height:\s*44px;/s);
  assert.match(peopleCss, /@media \(max-width:\s*768px\)[\s\S]*?\.recovery summary\s*\{[^}]*min-height:\s*44px;/s);
  assert.match(peopleCss, /@media \(max-width:\s*768px\)[\s\S]*?\.atlas-link\s*\{[^}]*min-height:\s*44px;/s);
  assert.match(aclCss, /@media \(max-width:\s*640px\)[\s\S]*?\.acl-strategy-btn\s*\{\s*min-height:\s*44px;\s*\}/s);
  assert.match(aclCss, /@media \(max-width:\s*640px\)[\s\S]*?\.acl-seg-btn\s*\{[^}]*min-height:\s*44px;/s);
  assert.match(atlasCss, /@media \(max-width:\s*768px\)[\s\S]*?\.atlas-seg-btn\s*\{[^}]*min-width:\s*44px;[^}]*min-height:\s*44px;/s);
  assert.match(atlasCss, /@media \(max-width:\s*768px\)[\s\S]*?#atlasViewMenuToggle\s*\{[^}]*min-width:\s*44px;[^}]*min-height:\s*44px;/s);

  // P2-1: Decorative "/" separators marked aria-hidden="true" & Light .terminal-scene-wrap backdrop deepened
  assert.ok(appJs.includes('<i aria-hidden="true">/</i>'));
  assert.ok(appJs.includes('通道 <span aria-hidden="true">/</span> <kbd>↑</kbd><kbd>↓</kbd> 档案 <span aria-hidden="true">/</span> <kbd>ENTER</kbd>'));
  assert.match(appCss, /\[data-theme="light"\] \.terminal-scene-wrap\s*\{[^}]*radial-gradient/);
  assert.match(appCss, /\.terminal-scene-wrap \.cinema-scene\s*\{[^}]*background:\s*transparent;/);

  // P2-2: openAssemblyViewer yields 1 requestAnimationFrame before mounting WebGL
  const openStart = appJs.indexOf("async function openAssemblyViewer(");
  const openEnd = appJs.indexOf("function closeAssemblyViewer(", openStart);
  assert.ok(openStart >= 0 && openEnd > openStart);
  const openBody = appJs.slice(openStart, openEnd);
  const hiddenIdx = openBody.indexOf("viewer.hidden = false;");
  const rafIdx = openBody.indexOf("window.requestAnimationFrame");
  const mountIdx = openBody.indexOf("mountAssemblyViewer(canvas");
  assert.ok(hiddenIdx > 0 && rafIdx > hiddenIdx && mountIdx > rafIdx, "openAssemblyViewer must yield rAF after viewer.hidden = false before mountAssemblyViewer");
});

test("Default Light (no data-palette) & all 14 palettes + Dark keep active/selected nav, badges, chips, and subtitles >= WCAG AA without shadowed :not([data-palette]) overrides", () => {
  const appCss = readPanel("app.css");
  const aclCss = readPanel("acl.css");
  const peopleCss = readPanel("people.css");
  const tokensCss = readPanel("theme-tokens.css");

  const parseColor = (str) => {
    const s = str.trim();
    if (s.startsWith("#")) return [...hexToRgb(s), 1];
    const m = /rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*,\s*([\d.]+))?\s*\)/.exec(s);
    assert.ok(m, `unexpected color format: ${str}`);
    return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] !== undefined ? Number(m[4]) : 1];
  };
  const composite = (fg, bg) => {
    const a = fg[3];
    return [fg[0] * a + bg[0] * (1 - a), fg[1] * a + bg[1] * (1 - a), fg[2] * a + bg[2] * (1 - a)];
  };
  const rgbContrast = (a, b) => {
    const l1 = relLum(a);
    const l2 = relLum(b);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  };
  const parseVars = (block) => {
    const vars = {};
    for (const line of block.split(/\r?\n/)) {
      const m = /(--[a-z0-9-]+)\s*:\s*([^;]+);/.exec(line);
      if (m) vars[m[1]] = m[2].trim();
    }
    return vars;
  };

  // High-specificity .config-nav button[data-module].is-active & em rules must not shadow Default Light to var(--accent)
  assert.match(
    appCss,
    /\.config-nav button\[data-module\]\.is-active em\s*\{\s*color:\s*var\(--text-2\);\s*font-weight:\s*620;\s*\}/
  );
  assert.match(
    appCss,
    /\[data-theme="light"\]:not\(\[data-palette\]\) \.config-nav button\[data-module\]\.is-active\s*\{\s*color:\s*var\(--accent-2\);\s*\}/
  );
  assert.match(
    appCss,
    /\[data-theme="light"\]:not\(\[data-palette\]\) \.config-nav button\[data-module\]\.is-active em\s*\{\s*color:\s*var\(--text-2\);\s*\}/
  );

  // Sibling sweep: zero [data-theme="light"]:not([data-palette]) rules may downgrade color/--search-accent-ink to var(--accent)
  assert.doesNotMatch(
    appCss,
    /\[data-theme="light"\]:not\(\[data-palette\]\)[^{]*\{[^}]*(?:color|--search-accent-ink)\s*:\s*var\(--accent\)\s*;/
  );
  assert.match(appCss, /\.row\.is-active \.row-sub\s*\{\s*color:\s*var\(--text-2\);\s*\}/);
  assert.match(appCss, /\.backup-preset-chip\.is-active\s*\{[^}]*color:\s*var\(--accent-2\);/s);
  assert.match(appCss, /\.backup-preset-chip em\s*\{[^}]*color:\s*var\(--accent-2\);/s);
  assert.match(appCss, /\.backup-pill\.is-accent\s*\{[^}]*color:\s*var\(--accent-2\);/s);
  assert.match(appCss, /\.ext-api-preset-btn\.is-active\s*\{[^}]*color:\s*var\(--accent-2\);/s);
  assert.match(appCss, /\.ext-api-tab\.is-active\s*\{[^}]*color:\s*var\(--accent-2\);/s);
  assert.match(appCss, /\.resummarize-diff-col\.is-after \.resummarize-diff-label\s*\{\s*color:\s*var\(--accent-2\);\s*\}/);
  assert.match(aclCss, /\.acl-mx-rh\.is-sel em\s*\{\s*color:\s*var\(--text-2\);\s*\}/);
  const peopleLight = /:root\[data-theme="light"\]\s*\{([^}]*)\}/.exec(peopleCss);
  assert.ok(peopleLight, "people.css must define :root[data-theme='light']");
  assert.match(peopleLight[1], /--accent-text:\s*var\(--accent-2\);/);

  // Exact WCAG contrast math for Default Light (NO data-palette) over BOTH --surface and --bg
  const defaultLightMatch = /:root\[data-theme="light"\]\s*\{([^}]*)\}/.exec(tokensCss);
  assert.ok(defaultLightMatch, "theme-tokens.css must define default light block");
  const dl = parseVars(defaultLightMatch[1]);
  const dlSurf = parseColor(dl["--surface"]);
  const dlBg = parseColor(dl["--bg"]);
  const dlSoft = parseColor(dl["--accent-soft"]);
  const dlAcc2 = parseColor(dl["--accent-2"]);
  const dlTxt2 = parseColor(dl["--text-2"]);

  assert.ok(rgbContrast(dlAcc2, composite(dlSoft, dlSurf)) >= 4.9, "Default Light active label on --surface must be >= 4.9:1");
  assert.ok(rgbContrast(dlAcc2, composite(dlSoft, dlBg)) >= 4.9, "Default Light active label on --bg must be >= 4.9:1");
  assert.ok(rgbContrast(dlTxt2, composite(dlSoft, dlSurf)) >= 4.9, "Default Light active em on --surface must be >= 4.9:1");
  assert.ok(rgbContrast(dlTxt2, composite(dlSoft, dlBg)) >= 4.9, "Default Light active em on --bg must be >= 4.9:1");

  // All 14 named Light palettes + Default Dark + all 14 named Dark palettes >= 4.5:1 on --surface
  const blockRe = /(:root(?:\[data-palette="([^"]+)"\])?(?:\[data-theme="([^"]+)"\])?(?:,\s*:root\[data-theme="dark"\])?)\s*\{([^}]+)\}/g;
  const themes = new Map();
  let bm;
  while ((bm = blockRe.exec(tokensCss)) !== null) {
    const pal = bm[2] || "default";
    const mode = bm[3] || (bm[1].includes('data-theme="dark"') ? "dark" : (bm[2] ? "dark" : "root"));
    if (mode === "root") continue;
    const key = `${mode}:${pal}`;
    themes.set(key, Object.assign(themes.get(key) || {}, parseVars(bm[4])));
  }
  assert.equal(themes.size, 30, "expected 2 default + 28 named theme blocks in theme-tokens.css");
  for (const [key, vars] of themes.entries()) {
    const surf = parseColor(vars["--surface"]);
    const soft = parseColor(vars["--accent-soft"]);
    const acc2 = parseColor(vars["--accent-2"]);
    const txt2 = parseColor(vars["--text-2"]);
    const activeBg = composite(soft, surf);
    assert.ok(rgbContrast(acc2, activeBg) >= 4.5, `${key} --accent-2 over --accent-soft/--surface must be >= 4.5:1`);
    assert.ok(rgbContrast(txt2, activeBg) >= 4.5, `${key} --text-2 over --accent-soft/--surface must be >= 4.5:1`);
  }
});

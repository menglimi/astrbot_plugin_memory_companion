"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const ATLAS_VIEW_PATH = path.join(PANEL_DIR, "atlas-view.js");
const ATLAS_3D_PATH = path.join(PANEL_DIR, "atlas-3d.js");
const ATLAS_CSS_PATH = path.join(PANEL_DIR, "atlas.css");
const APP_CSS_PATH = path.join(PANEL_DIR, "app.css");
const LEGACY_HTML_PATH = path.join(PANEL_DIR, "legacy.html");

const atlasView = require(ATLAS_VIEW_PATH);

function relLuminance(r, g, b) {
  const toLinear = (c) => {
    const s = c / 255;
    return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  };
  return 0.2126 * toLinear(r) + 0.7152 * toLinear(g) + 0.0722 * toLinear(b);
}

function contrastRatio(rgb1, rgb2) {
  const l1 = relLuminance(rgb1[0], rgb1[1], rgb1[2]);
  const l2 = relLuminance(rgb2[0], rgb2[1], rgb2[2]);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

function parseRgbVar(block, name) {
  const re = new RegExp(`${name}\\s*:\\s*rgb\\(\\s*(\\d+)\\s*,\\s*(\\d+)\\s*,\\s*(\\d+)\\s*\\)`);
  const m = block.match(re);
  assert.ok(m, `Expected rgb() token ${name} in drawer theme block`);
  return [Number(m[1]), Number(m[2]), Number(m[3])];
}

test("Hover tooltip clears immediately on node select, mode switch, pointerleave, and drawer hover", () => {
  const viewSrc = fs.readFileSync(ATLAS_VIEW_PATH, "utf8");
  const glSrc = fs.readFileSync(ATLAS_3D_PATH, "utf8");

  // 1. 3D engine clears hover + notifies onHover(null) on pointerleave, pointerdown, click-select, and exposes clearHover()
  assert.ok(glSrc.includes("const clearHoverState = (notify) =>"), "atlas-3d.js must define clearHoverState");
  assert.ok(glSrc.includes('listen(canvas, "pointerleave", () => {\n    clearHoverState(true);') || glSrc.includes('listen(canvas, "pointerleave", () => {\r\n    clearHoverState(true);'));
  assert.ok(glSrc.includes("clearHover() { clearHoverState(false); }"), "atlas-3d.js must expose clearHover()");

  // 2. atlas-view.js defines drawer-aware tooltip guards & clears hover on drawer open, selections, and mode switches
  assert.ok(viewSrc.includes("function clearHoverAndTooltip()"));
  assert.ok(viewSrc.includes("function getOpenDrawerWidth()"));
  assert.ok(viewSrc.includes("function isSameAsSelected(hit)"));
  assert.ok(viewSrc.includes("hoverPreviewGuard.next();"), "hideTooltip must invalidate in-flight preview requests");
  assert.match(viewSrc, /function openPeekDrawer\([\s\S]{0,120}clearHoverAndTooltip\(\);/);
  assert.match(viewSrc, /async function selectMemoryByIdx\([\s\S]{0,180}clearHoverAndTooltip\(\);/);
  assert.match(viewSrc, /async function selectGraphNode\([\s\S]{0,160}clearHoverAndTooltip\(\);/);
  assert.match(viewSrc, /async function selectGraphEdge\([\s\S]{0,160}clearHoverAndTooltip\(\);/);
  assert.match(viewSrc, /async function switchDimension\([\s\S]{0,120}clearHoverAndTooltip\(\);/);
  assert.match(viewSrc, /async function openEgoSubgraph\([\s\S]{0,120}clearHoverAndTooltip\(\);/);
  assert.ok(viewSrc.includes('on(drawerHoverEl, "pointerenter"'), "Moving cursor into #drawer must clear hover tooltip");
  assert.ok(viewSrc.includes("usableW = drawerW > 0 ? Math.max(0, w - drawerW - 14) : w"), "positionTooltip must clamp against open drawer");
});

test("Inspector drawer decouples host light/dark theme tokens and guarantees WCAG AA >= 4.5:1 across all stage themes", () => {
  const cssSrc = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  const viewSrc = fs.readFileSync(ATLAS_VIEW_PATH, "utf8");

  // Strict aesthetic invariants
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(cssSrc), "atlas.css must contain 0 #hex colors");
  assert.ok(!cssSrc.includes("backdrop-filter:"), "atlas.css must contain 0 backdrop-filter:");
  assert.ok(!/transition\s*:\s*all\b/.test(cssSrc), "atlas.css must contain 0 transition: all");
  assert.ok(
    cssSrc.lastIndexOf("@media (prefers-reduced-motion: reduce)") > cssSrc.lastIndexOf("body.is-atlas-active.is-drawer-open"),
    "@media (prefers-reduced-motion: reduce) must remain last in atlas.css"
  );

  // Scoped selectors cover both [data-theme="light"] and [data-theme="dark"] for dark, light, archival_ivory stages
  for (const sel of [
    '[data-theme="light"] .drawer.is-atlas-inspector[data-atlas-stage="dark"]',
    '[data-theme="dark"] .drawer.is-atlas-inspector[data-atlas-stage="light"]',
    '[data-theme="light"] .drawer.is-atlas-inspector[data-atlas-star-colorway="archival_ivory"]',
    ".drawer.is-atlas-inspector ::selection",
    ".atlas-root ::selection",
  ]) {
    assert.ok(cssSrc.includes(sel), `atlas.css must include theme-isolated selector ${sel}`);
  }

  // Extract each drawer theme block and verify host token isolation + WCAG AA >= 4.5:1 contrast
  const blockDefs = [
    { name: "dark", anchor: '[data-theme="dark"] .drawer.is-atlas-inspector[data-atlas-stage="dark"] {' },
    { name: "light", anchor: '[data-theme="dark"] .drawer.is-atlas-inspector[data-atlas-stage="light"] {' },
    { name: "archival_ivory", anchor: '[data-theme="dark"] .drawer.is-atlas-inspector[data-atlas-stage="light"][data-atlas-star-colorway="archival_ivory"] {' },
  ];

  for (const def of blockDefs) {
    const start = cssSrc.indexOf(def.anchor);
    assert.ok(start >= 0, `Missing drawer theme block: ${def.name}`);
    const end = cssSrc.indexOf("}", start);
    const block = cssSrc.slice(start, end);

    for (const isolatedVar of ["--text: var(--ins-ink);", "--text-2: var(--ins-ink-2);", "--text-3: var(--ins-ink-3);", "--surface: var(--ins-bg);", "--surface-2: var(--ins-card);"]) {
      assert.ok(block.includes(isolatedVar), `[${def.name}] drawer must re-bind ${isolatedVar}`);
    }

    const bg = parseRgbVar(block, "--ins-bg");
    const card = parseRgbVar(block, "--ins-card");
    const ink = parseRgbVar(block, "--ins-ink");
    const ink2 = parseRgbVar(block, "--ins-ink-2");
    const ink3 = parseRgbVar(block, "--ins-ink-3");
    const gold = parseRgbVar(block, "--ins-gold");

    for (const [label, fg] of [["--ins-ink", ink], ["--ins-ink-2", ink2], ["--ins-ink-3", ink3], ["--ins-gold", gold]]) {
      const cBg = contrastRatio(fg, bg);
      const cCard = contrastRatio(fg, card);
      assert.ok(cBg >= 4.5, `[${def.name}] ${label} vs --ins-bg contrast ${cBg.toFixed(2)} must be >= 4.5:1`);
      assert.ok(cCard >= 4.5, `[${def.name}] ${label} vs --ins-card contrast ${cCard.toFixed(2)} must be >= 4.5:1`);
    }
  }

  // refreshTokens keeps drawer stage attributes synced when host theme toggles
  assert.match(viewSrc, /const refreshTokens = \(\) => \{[\s\S]{0,360}activeDrawer\.dataset\.atlasStage = st\.stageTheme/);
});

test("Topbar search has full-text budget + drawer clearance, and bottom legend refits cleanly with zero sliver", () => {
  const htmlSrc = fs.readFileSync(LEGACY_HTML_PATH, "utf8");
  const appCss = fs.readFileSync(APP_CSS_PATH, "utf8");
  const atlasCss = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  const viewSrc = fs.readFileSync(ATLAS_VIEW_PATH, "utf8");

  // Topbar search placeholder & width + drawer padding clearance
  const phMatch = htmlSrc.match(/id="globalSearch"[^>]*placeholder="([^"]+)"/);
  assert.ok(phMatch, "legacy.html must define #globalSearch placeholder");
  assert.ok(phMatch[1].length <= 16, `topbar search placeholder should be concise to avoid clipping, got "${phMatch[1]}"`);
  assert.ok(appCss.includes("min-width: var(--mc-search-min-w, 256px);"), "app.css must give .topbar-search >= 256px room");
  assert.ok(atlasCss.includes("body.is-atlas-active.is-drawer-open .topbar"), "atlas.css must pad .topbar clear of #drawer");
  assert.ok(atlasCss.includes("body.is-atlas-active .topbar,"), "reduced-motion media query must include .topbar");

  // Bottom legend refit on drawer open/close with stageW > 768 DOM guard
  assert.match(viewSrc, /function syncDrawerOpenState\(\)[\s\S]{0,1800}fitLegendStrip\(\);/);
  assert.ok(viewSrc.includes("if (els.telemetryBar && els.bottomRow && els.dockBar && stageW > 768)"), "DOM guard must check stageW > 768 so drawer-shrunk desktop widths are still guarded");
  assert.ok(viewSrc.includes('on(hudBottomEl, "transitionend"'), "bottom HUD must refit legend after drawer transition ends");

  // Pure legend fitter: on 1440px viewport with 480px drawer open (~250px legend budget), packs complete chips only
  const items = [
    { key: "c1", label: "歇会儿·拍照互动", cnt: 1328, cntText: "1,328" },
    { key: "c2", label: "白色相簿2剧情讨论·白色相簿2角色讨论", cnt: 1286, cntText: "1,286" },
    { key: "c3", label: "随笔·短篇小说", cnt: 912, cntText: "912" },
  ];
  const narrowFit = atlasView.fitSingleRowLegendItems(items, 230, { moreBtnWidth: 58, gap: 2 });
  assert.equal(narrowFit.visible.length, 1, "Only complete chips fitting within drawer-reduced budget should render");
  assert.equal(narrowFit.overflowCount, 2, "Remaining chips must collapse cleanly into +N button");
});

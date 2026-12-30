"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const PAGE_DIR = path.resolve(__dirname, "..", "pages", "记忆面板");
const read = (file) => fs.readFileSync(path.join(PAGE_DIR, file), "utf8");

function extractBlock(css, selector) {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const re = new RegExp(`${escaped}\\s*\\{([^}]*)\\}`, "g");
  const matches = [];
  let m;
  while ((m = re.exec(css)) !== null) {
    matches.push(m[1]);
  }
  assert.ok(matches.length > 0, `Expected CSS rule for ${selector}`);
  return matches.join("\n");
}

// 1. All 5 scrollable-grid containers MUST declare grid-auto-rows: max-content
//    so CSS Grid items with min-height can never collapse and overlap vertically.
const gridTargets = [
  ["acl.css", ".acl-modal-body"],
  ["acl.css", ".acl-diff-list"],
  ["app.css", ".archive-array"],
  ["atlas.css", ".atlas-legend-grid"],
  ["brand-icon.css", ".mc-bi-body"],
];

for (const [file, selector] of gridTargets) {
  const block = extractBlock(read(file), selector);
  assert.match(block, /grid-auto-rows\s*:\s*max-content/i, `${file} ${selector} must lock grid-auto-rows: max-content`);
  assert.match(block, /align-content\s*:\s*start/i, `${file} ${selector} must set align-content: start`);
}

// 2. Search body MUST allow min-height: 0 under mobile/short viewports, while people.css keeps its desktop anti-jump floor.
for (const file of ["app.css", "people.css"]) {
  const css = read(file);
  const bodyBlock = extractBlock(css, ".cfg-search-body");
  assert.match(bodyBlock, /min-height\s*:\s*0\b/i, `${file} .cfg-search-body must set min-height: 0 for responsive viewports`);
  const itemBlock = extractBlock(css, ".cfg-search-item");
  assert.match(itemBlock, /flex\s*:\s*0\s+0\s+auto/i, `${file} .cfg-search-item must set flex: 0 0 auto`);

  // Modals use 86dvh progressive enhancement
  assert.match(css, /max-height\s*:\s*86dvh/i, `${file} must upgrade modal 86vh to 86dvh`);
  // Modal scroll-lock prevents background scroll chaining
  assert.match(css, /html:has\(\.cfg-search-overlay\.is-open\)[\s\S]*?overflow\s*:\s*hidden/i, `${file} must lock background scroll when modal is open`);
  // Touch-friendly coarse pointer rules: >=16px input (no iOS zoom) & hide desktop keyboard hints
  assert.match(css, /@media\s*\(hover:\s*none\),\s*\(pointer:\s*coarse\)[\s\S]*?font-size\s*:\s*max\(16px/i, `${file} must enforce >=16px input font-size on touch devices`);
  assert.match(css, /@media\s*\(hover:\s*none\),\s*\(pointer:\s*coarse\)[\s\S]*?\.cfg-search-foot\s*\{[\s\S]*?display\s*:\s*none/i, `${file} must hide keyboard hints on touch devices`);
}

// 3. Other modals in app.css / acl.css also upgrade vh -> dvh
const appCss = read("app.css");
const peopleCss = read("people.css");
const aclCss = read("acl.css");
const brandIconCss = read("brand-icon.css");
assert.match(extractBlock(appCss, ".ext-api-reveal-modal"), /max-height\s*:\s*86dvh/i);
assert.match(extractBlock(appCss, ".health-clinic-modal"), /max-height\s*:\s*86dvh/i);
assert.match(extractBlock(aclCss, ".acl-modal"), /max-height\s*:\s*min\(86dvh/i);

// 3b. Modal & drawer scroll-lock covers html, > body (overflow:clip to keep sticky intact), and desktop .content
for (const sel of [".acl-modal-overlay", ".mc-bi-overlay:not([hidden])", ".lightbox.is-open", ".drawer.is-open", ".mobile-more-sheet.is-open"]) {
  assert.ok(appCss.includes(`html:has(${sel})`), `app.css must lock html for ${sel}`);
  assert.ok(appCss.includes(`html:has(${sel}) > body`), `app.css must clip body for ${sel}`);
  assert.ok(appCss.includes(`body:has(${sel}) .content`), `app.css must lock .content for ${sel}`);
}
for (const sel of ["#drawer:not([hidden])", ".drawer.is-open", ".cfg-search-overlay.is-open", ".mc-bi-overlay:not([hidden])", "dialog[open]"]) {
  assert.ok(peopleCss.includes(`html:has(${sel})`), `people.css must lock html for ${sel}`);
  assert.ok(peopleCss.includes(`html:has(${sel}) > body`), `people.css must clip body for ${sel}`);
}

// 3c. All overlays/scrims/backdrops isolate touch scroll; scrollable modal bodies contain overscroll
const backdropRules = [
  ["app.css", appCss, ".scrim"],
  ["app.css", appCss, ".inline-confirm-overlay"],
  ["app.css", appCss, ".lightbox"],
  ["app.css", appCss, ".mobile-more-scrim"],
  ["app.css", appCss, ".cfg-search-overlay"],
  ["app.css", appCss, ".health-clinic-modal-overlay"],
  ["people.css", peopleCss, ".scrim"],
  ["people.css", peopleCss, ".person-confirm::backdrop"],
  ["people.css", peopleCss, ".cfg-search-overlay"],
  ["acl.css", aclCss, ".acl-modal-overlay"],
  ["brand-icon.css", brandIconCss, ".mc-bi-overlay"],
];
for (const [file, css, selector] of backdropRules) {
  const block = extractBlock(css, selector);
  assert.match(block, /touch-action\s*:\s*none/i, `${file} ${selector} must declare touch-action: none`);
  assert.match(block, /overscroll-behavior\s*:\s*none/i, `${file} ${selector} must declare overscroll-behavior: none`);
}
assert.match(extractBlock(appCss, ".health-clinic-modal-body"), /overscroll-behavior\s*:\s*contain/i, "app.css .health-clinic-modal-body must contain overscroll");
assert.match(extractBlock(peopleCss, ".drawer"), /overscroll-behavior\s*:\s*contain/i, "people.css .drawer must contain overscroll");

// 3d. High-viewport modal uncapping (92dvh / 85dvh) & coarse-pointer 44x44px close buttons
assert.match(extractBlock(appCss, ".mobile-more-sheet"), /max-height\s*:\s*85dvh/i, "app.css .mobile-more-sheet must uncap to 85dvh");
assert.doesNotMatch(extractBlock(appCss, ".mobile-more-sheet"), /560px/, "app.css .mobile-more-sheet must remove 560px cap");
assert.match(appCss, /@media\s*\(hover:\s*none\),\s*\(pointer:\s*coarse\)[\s\S]*?\.lightbox-close\s*\{[^}]*width:\s*44px[^}]*height:\s*44px/i);
assert.match(appCss, /@media\s*\(hover:\s*none\),\s*\(pointer:\s*coarse\)[\s\S]*?\.assembly-viewer-close\s*\{[^}]*min-width:\s*44px[^}]*min-height:\s*44px/i);
assert.match(peopleCss, /@media\s*\(hover:\s*none\),\s*\(pointer:\s*coarse\)[\s\S]*?\.drawer\s*>\s*\.close\s*\{[^}]*width:\s*44px[^}]*height:\s*44px/i);
assert.match(brandIconCss, /@media\s*\(hover:\s*none\),\s*\(pointer:\s*coarse\)[\s\S]*?\.mc-bi-modal\s*\{[^}]*max-height:\s*92dvh/i);
assert.match(brandIconCss, /@media\s*\(hover:\s*none\),\s*\(pointer:\s*coarse\)[\s\S]*?\.mc-bi-close\s*\{[^}]*width:\s*44px[^}]*height:\s*44px/i);
assert.match(aclCss, /@media\s*\(hover:\s*none\),\s*\(pointer:\s*coarse\)[\s\S]*?\.acl-modal\s*\{[^}]*max-height:\s*92dvh/i);
assert.match(aclCss, /@media\s*\(hover:\s*none\),\s*\(pointer:\s*coarse\)[\s\S]*?min-height:\s*44px/i);

// 4. All HTML entrypoints declare viewport-fit=cover for safe-area insets
for (const htmlFile of ["index.html", "legacy.html", "people.html", "modern.html"]) {
  assert.match(read(htmlFile), /viewport-fit=cover/i, `${htmlFile} must include viewport-fit=cover`);
}

console.log("PASS: test_webui_mobile_responsive_guards (all 5 scrollable grids, dvh modals, min-height:0, scroll-lock, touch ergonomics)");

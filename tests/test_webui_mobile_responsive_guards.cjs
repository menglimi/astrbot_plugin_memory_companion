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

// 2. Search body MUST allow min-height: 0 under mobile/short viewports (and desktop people.css), and items MUST set flex: 0 0 auto
for (const file of ["app.css", "people.css"]) {
  const css = read(file);
  const bodyBlock = extractBlock(css, ".cfg-search-body");
  assert.match(bodyBlock, /min-height\s*:\s*0\b/i, `${file} .cfg-search-body must set min-height: 0 for responsive viewports`);
  if (file === "people.css") {
    assert.doesNotMatch(bodyBlock, /min-height\s*:\s*(?:200|220|300|360)px/i, `${file} .cfg-search-body must not hardcode min-height px`);
  }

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
assert.match(extractBlock(appCss, ".ext-api-reveal-modal"), /max-height\s*:\s*86dvh/i);
assert.match(extractBlock(appCss, ".health-clinic-modal"), /max-height\s*:\s*86dvh/i);
assert.match(extractBlock(read("acl.css"), ".acl-modal"), /max-height\s*:\s*min\(86dvh/i);

// 4. All HTML entrypoints declare viewport-fit=cover for safe-area insets
for (const htmlFile of ["index.html", "legacy.html", "people.html", "modern.html"]) {
  assert.match(read(htmlFile), /viewport-fit=cover/i, `${htmlFile} must include viewport-fit=cover`);
}

console.log("PASS: test_webui_mobile_responsive_guards (all 5 scrollable grids, dvh modals, min-height:0, scroll-lock, touch ergonomics)");

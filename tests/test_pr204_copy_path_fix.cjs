const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const APP_JS = fs.readFileSync(
  path.resolve(__dirname, "..", "pages", "记忆面板", "app.js"),
  "utf8"
);

test("PR #204 chatimport copy-path button calls defined copyTextValue instead of copyTextWithFallback", () => {
  assert.doesNotThrow(() => new vm.Script(APP_JS, { filename: "app.js" }));
  assert.doesNotMatch(APP_JS, /\bcopyTextWithFallback\s*\(/);
  assert.match(APP_JS, /async function copyTextValue\s*\(/);
  const idx = APP_JS.indexOf('$$("[data-copy-path]", node)');
  assert.ok(idx > 0);
  const block = APP_JS.slice(idx, idx + 280);
  assert.match(block, /copyTextValue\s*\(\s*button\.dataset\.copyPath/);
});

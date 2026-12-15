"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const appJsPath = path.join(__dirname, "..", "pages", "记忆面板", "app.js");
const source = fs.readFileSync(appJsPath, "utf8");

function extractSnippet(startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.notEqual(start, -1, `Missing marker: ${startMarker}`);
  const end = source.indexOf(endMarker, start);
  assert.notEqual(end, -1, `Missing end marker: ${endMarker}`);
  return source.slice(start, end);
}

const helperSource = extractSnippet(
  "const BOT_LIFE_DEFAULT_RECENT_DATES = 14;",
  'defineView("botlife",'
);

const sandbox = {
  esc: (v) =>
    String(v == null ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;"),
  fmtDate: (v) => {
    const parts = String(v).split("-");
    return parts.length === 3 ? `${parts[1]}/${parts[2]}` : String(v);
  },
};
vm.createContext(sandbox);
vm.runInContext(helperSource, sandbox);

const { botLifeCollapsedDateCount, renderBotLifeDatePills } = sandbox;

// Build the exact 41-date scenario from Issue #265:
// 2 future dates (12-26, 12-25) + 39 past/recent dates (12-14 down to 11-06)
function buildDates() {
  const dates = ["2026-12-26", "2026-12-25"];
  const cursor = new Date("2026-12-14T00:00:00Z");
  for (let i = 0; i < 39; i += 1) {
    dates.push(cursor.toISOString().slice(0, 10));
    cursor.setUTCDate(cursor.getUTCDate() - 1);
  }
  return dates;
}

const allDates = buildDates();
assert.equal(allDates.length, 41);
assert.equal(allDates[allDates.length - 1], "2026-11-06");

// 1. Collapsed count includes the 2 future dates plus 14 non-future dates (12-14..12-01)
const collapsedCount = botLifeCollapsedDateCount(allDates, "2026-12-15");
assert.equal(collapsedCount, 16);
assert.equal(allDates[collapsedCount - 1], "2026-12-01");

// 2. Collapsed render shows 16 date pills + toggle button for the remaining 25 dates
const collapsedHtml = renderBotLifeDatePills(allDates, "2026-12-14", false, "2026-12-15");
const collapsedMatches = collapsedHtml.match(/data-date="/g) || [];
assert.equal(collapsedMatches.length, 16);
assert.match(collapsedHtml, /data-date="2026-12-01"/);
assert.doesNotMatch(collapsedHtml, /data-date="2026-11-06"/);
assert.match(collapsedHtml, /data-botlife-toggle-dates="1"/);
assert.match(collapsedHtml, /更多日期（\+25）/);

// 3. Expanded render shows all 41 dates (including 2026-11-06) + collapse button
const expandedHtml = renderBotLifeDatePills(allDates, "2026-12-14", true, "2026-12-15");
const expandedMatches = expandedHtml.match(/data-date="/g) || [];
assert.equal(expandedMatches.length, 41);
assert.match(expandedHtml, /data-date="2026-11-06"/);
assert.match(expandedHtml, /收起日期/);
assert.match(expandedHtml, /aria-expanded="true"/);

// 4. Selecting an older date while collapsed keeps that active date visible
const selectedOldCollapsed = renderBotLifeDatePills(allDates, "2026-11-06", false, "2026-12-15");
assert.match(selectedOldCollapsed, /class="pill is-active" type="button" data-date="2026-11-06"/);
assert.match(selectedOldCollapsed, /更多日期（\+24）/);

// 5. Short date list (<= 14) renders no toggle button
const shortHtml = renderBotLifeDatePills(allDates.slice(0, 10), "2026-12-14", false, "2026-12-15");
assert.doesNotMatch(shortHtml, /data-botlife-toggle-dates/);

console.log("PASS: test_issue_265_botlife_date_pills_ui (collapsed future-safe window, expand all 41 dates, active older date visibility)");

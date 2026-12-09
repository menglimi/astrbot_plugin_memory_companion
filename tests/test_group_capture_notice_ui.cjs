"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const PEOPLE_JS = fs.readFileSync(path.join(PANEL_DIR, "people.js"), "utf8");
const PEOPLE_CSS = fs.readFileSync(path.join(PANEL_DIR, "people.css"), "utf8");
const PEOPLE_HTML = fs.readFileSync(path.join(PANEL_DIR, "people.html"), "utf8");
const APP_JS = fs.readFileSync(path.join(PANEL_DIR, "app.js"), "utf8");
const SCHEMA = JSON.parse(fs.readFileSync(path.join(ROOT, "_conf_schema.json"), "utf8"));
const engine = require(path.join(PANEL_DIR, "search-engine.js"));

function makeFakeNode(id = "") {
  const listeners = {};
  const attrs = {};
  const classes = new Set();
  return {
    id,
    hidden: true,
    disabled: false,
    innerHTML: "",
    textContent: "",
    value: "",
    dataset: {},
    attrs,
    classList: {
      toggle(name, force) {
        if (force === undefined) {
          if (classes.has(name)) { classes.delete(name); return false; }
          classes.add(name); return true;
        }
        if (force) classes.add(name); else classes.delete(name);
        return Boolean(force);
      },
      add(name) { classes.add(name); },
      remove(name) { classes.delete(name); },
      contains(name) { return classes.has(name); },
    },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    dispatch(type, evt) { return Promise.all((listeners[type] || []).map((fn) => fn(evt || {}))); },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k]; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    focus() {},
  };
}

async function bootPeopleWithPayload(peoplePayload, initialSearch = "") {
  const nodes = {};
  const docListeners = {};
  const linkStubs = [];

  const bridge = {
    onContext() { return () => {}; },
    apiGet(endpoint) {
      if (endpoint === "page/people") {
        return Promise.resolve({ success: true, data: peoplePayload });
      }
      if (endpoint === "page/ui-preferences") {
        return Promise.resolve({ success: true, data: {} });
      }
      if (endpoint === "page/maintenance/summary_status") {
        return Promise.resolve({ success: true, data: { status: null } });
      }
      return Promise.resolve({ success: true, data: {} });
    },
    apiPost() {
      return Promise.resolve({ success: true, data: {} });
    },
  };

  const ctx = vm.createContext({
    location: { search: initialSearch, origin: "null" },
    URLSearchParams,
    setTimeout,
    clearTimeout,
    document: {
      documentElement: { dataset: { theme: "dark" }, style: {} },
      getElementById(id) { return nodes[id] || (nodes[id] = makeFakeNode(id)); },
      querySelector() { return null; },
      querySelectorAll(sel) {
        if (sel.includes("a[data-console-link]")) return linkStubs;
        return [];
      },
      addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
    },
    window: { AstrBotPluginPage: bridge, addEventListener() {} },
  });

  vm.runInContext(
    PEOPLE_JS +
      "\nthis.__exports = { state, syncConsoleLinks, configFieldHref, applyTheme, renderCaptureModeNotice };",
    ctx
  );
  await new Promise((r) => setTimeout(r, 40));

  return { nodes, docListeners, linkStubs, exports: ctx.__exports };
}

test("people.html & people.js show restrained directed_only notice only when group records exist and deep-link preserves query params", async () => {
  assert.ok(PEOPLE_HTML.includes('id="captureModeNotice"'), "people.html must declare #captureModeNotice container");

  const directed = await bootPeopleWithPayload(
    {
      items: [],
      bots: [],
      total: 0,
      group_capture_mode: "directed_only",
      capture_status: {
        group_capture_mode: "directed_only",
        capture_group_messages: true,
        group_capture_enabled: true,
        has_group_records: true,
      },
    },
    "?theme=dark&asset_token=abc"
  );

  const notice = directed.nodes.captureModeNotice;
  assert.ok(notice, "captureModeNotice element should be updated");
  assert.equal(notice.hidden, false, "directed_only with group records must show notice");
  assert.ok(notice.innerHTML.includes("仅直呼模式"), "notice copy must mention 仅直呼模式");
  assert.ok(notice.innerHTML.includes("互动前后滑窗"), "notice copy must suggest 互动前后滑窗");
  assert.ok(notice.innerHTML.includes('id="captureModeSettingsLink"'), "notice must render settings deep-link");
  assert.ok(
    notice.innerHTML.includes("view=config") &&
      notice.innerHTML.includes("module=conversation_memory") &&
      notice.innerHTML.includes("field=group_capture_mode"),
    "settings link must jump directly to conversation_memory.group_capture_mode"
  );

  // Theme sync & delegated click must preserve module/field query params instead of clobbering to bare ./legacy.html
  const settingsLink = makeFakeNode("captureModeSettingsLink");
  settingsLink.dataset = { configModule: "conversation_memory", configField: "group_capture_mode" };
  directed.linkStubs.push(settingsLink);

  directed.exports.applyTheme("light", { persist: false });
  assert.ok(settingsLink.attrs.href.includes("theme=light"), "theme toggle must update theme param");
  assert.ok(settingsLink.attrs.href.includes("view=config"), "theme toggle must preserve view=config");
  assert.ok(settingsLink.attrs.href.includes("module=conversation_memory"), "theme toggle must preserve module");
  assert.ok(settingsLink.attrs.href.includes("field=group_capture_mode"), "theme toggle must preserve field");

  const clickHandlers = directed.docListeners.click || [];
  for (const fn of clickHandlers) {
    fn({ target: { closest: () => settingsLink } });
  }
  assert.ok(
    settingsLink.attrs.href.includes("module=conversation_memory") &&
      settingsLink.attrs.href.includes("field=group_capture_mode"),
    "delegated click handler must preserve deep-link params"
  );

  // engaged_window mode -> hidden
  const engaged = await bootPeopleWithPayload({
    items: [],
    bots: [],
    total: 0,
    group_capture_mode: "engaged_window",
    capture_status: {
      group_capture_mode: "engaged_window",
      capture_group_messages: true,
      group_capture_enabled: true,
      has_group_records: true,
    },
  });
  assert.equal(engaged.nodes.captureModeNotice.hidden, true);
  assert.equal(engaged.nodes.captureModeNotice.innerHTML, "");

  // directed_only without any group records (private-only user) -> hidden
  const privateOnly = await bootPeopleWithPayload({
    items: [],
    bots: [],
    total: 0,
    group_capture_mode: "directed_only",
    capture_status: {
      group_capture_mode: "directed_only",
      capture_group_messages: true,
      group_capture_enabled: true,
      has_group_records: false,
    },
  });
  assert.equal(privateOnly.nodes.captureModeNotice.hidden, true);

  // directed_only with capture_group_messages disabled -> hidden
  const disabled = await bootPeopleWithPayload({
    items: [],
    bots: [],
    total: 0,
    group_capture_mode: "directed_only",
    capture_status: {
      group_capture_mode: "directed_only",
      capture_group_messages: false,
      group_capture_enabled: true,
      has_group_records: true,
    },
  });
  assert.equal(disabled.nodes.captureModeNotice.hidden, true);
});

test("people.css capture-mode-notice obeys token-only, radius-token, and responsive mobile contracts", () => {
  assert.equal(PEOPLE_CSS.match(/#[0-9a-fA-F]{3,8}\b/g), null, "people.css must keep zero hardcoded #hex");
  assert.equal(PEOPLE_CSS.match(/rgba?\s*\(/g), null, "people.css must keep zero hardcoded rgb/rgba");
  const blockMatch = PEOPLE_CSS.match(/\.capture-mode-notice\s*\{([^}]*)\}/);
  assert.ok(blockMatch, "people.css must define .capture-mode-notice");
  assert.ok(blockMatch[1].includes("var(--r-md"), "notice must use unified --r-md radius token");
  assert.ok(!blockMatch[1].includes("999px"), "multi-line notice must not use 999px pill radius");
  assert.ok(blockMatch[1].includes("min-width: 0;"), "notice must declare min-width: 0 for zero overflow");
  assert.ok(!blockMatch[1].toLowerCase().includes("backdrop-filter"), ".capture-mode-notice must avoid backdrop-filter");
  assert.ok(PEOPLE_CSS.includes(".capture-mode-link:focus-visible"), "settings link must provide keyboard focus ring");
});

test("schema & app.js expose Chinese group_capture_mode option labels and Ctrl+K discoverability", () => {
  const modeDef = SCHEMA.conversation_memory.items.group_capture_mode;
  assert.ok(modeDef, "_conf_schema.json must declare conversation_memory.group_capture_mode");
  assert.equal(modeDef.default, "engaged_window");
  assert.deepEqual(modeDef.options, ["engaged_window", "all_active", "directed_only"]);
  assert.equal(modeDef.labels.length, modeDef.options.length);
  assert.ok(APP_JS.includes('"conversation_memory.group_capture_mode"'), "app.js must register option labels");
  assert.ok(APP_JS.includes('"group_capture_mode"'), "app.js must surface group_capture_mode in common keys");

  const built = engine.buildUnifiedSearchCatalog({ schema: SCHEMA });
  const idx = engine.prepare(built.catalog, {
    getTitle: (it) => it.title,
    getDesc: (it) => it.desc,
    getKey: (it) => it.key,
    getGroup: (it) => it.group,
    getAliases: (it) => it.aliases,
    getPriority: (it) => it.priority,
  });
  for (const query of ["群聊采集模式", "互动前后滑窗", "仅直呼模式", "engaged_window"]) {
    const hits = engine.search(idx, query, { limit: 5 });
    assert.ok(hits.length > 0, `query「${query}」must return hits`);
    assert.ok(
      hits.slice(0, 3).some((h) => h.item.key === "conversation_memory.group_capture_mode"),
      `query「${query}」must surface conversation_memory.group_capture_mode in top-3, got: ${hits.slice(0, 3).map((h) => h.item.key).join(", ")}`
    );
  }
});

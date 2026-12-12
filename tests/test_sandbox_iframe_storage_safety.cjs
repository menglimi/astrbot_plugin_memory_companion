"use strict";

/**
 * Sandboxed opaque-origin <iframe> Web Storage safety regression test.
 *
 * AstrBot Desktop mounts plugin WebUIs in
 * `<iframe sandbox="allow-scripts allow-forms allow-downloads">` (without
 * `allow-same-origin`). Under an opaque origin, even reading the property
 * `window.localStorage` / `window.sessionStorage` or evaluating
 * `typeof sessionStorage` throws a DOMException (`SecurityError`).
 *
 * This test verifies:
 * 1. Static guard: EVERY non-comment reference to `localStorage` or
 *    `sessionStorage` across all `.js` and inline `<script>` blocks in
 *    `pages/记忆面板/` sits inside a `try { ... } catch` block.
 * 2. Dynamic runtime guard: all storage-touching JS modules and `legacy.html`
 *    inline boot scripts load and execute cleanly when `localStorage` and
 *    `sessionStorage` property getters unconditionally throw `SecurityError`.
 */

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const PAGE_DIR = path.resolve(__dirname, "..", "pages", "记忆面板");
const readPage = (name) => fs.readFileSync(path.join(PAGE_DIR, name), "utf8");

function makeSecurityError(prop) {
  const err = new Error(`SecurityError: Failed to read the '${prop}' property from 'Window': Access is denied for this document.`);
  err.name = "SecurityError";
  return err;
}

/**
 * Extract inline `<script>` blocks (ignoring external `<script src="...">`).
 */
function extractInlineScripts(html) {
  const scripts = [];
  const re = /<script\b([^>]*)>([\s\S]*?)<\/script>/gi;
  let m;
  while ((m = re.exec(html)) !== null) {
    if (/\bsrc\s*=/i.test(m[1])) continue;
    scripts.push({ attrs: m[1], code: m[2] });
  }
  return scripts;
}

/**
 * Lightweight JS lexer checking whether every identifier token matching
 * `localStorage` or `sessionStorage` occurs inside an active `try { ... }` block.
 * Skips comments (`//`, `/* ... *\/`) and string/template literals.
 */
function findUnguardedStorageRefs(source, label) {
  const unguarded = [];
  const n = source.length;
  let i = 0;
  let line = 1;
  let braceDepth = 0;
  let pendingTry = false;
  const tryBraceDepths = [];

  const isIdentStart = (ch) => /[A-Za-z_$]/.test(ch);
  const isIdentPart = (ch) => /[A-Za-z0-9_$]/.test(ch);

  while (i < n) {
    const ch = source[i];
    const next = i + 1 < n ? source[i + 1] : "";

    if (ch === "\n") {
      line += 1;
      i += 1;
      continue;
    }
    if (/\s/.test(ch)) {
      i += 1;
      continue;
    }

    // Line comment
    if (ch === "/" && next === "/") {
      i += 2;
      while (i < n && source[i] !== "\n") i += 1;
      continue;
    }
    // Block comment
    if (ch === "/" && next === "*") {
      i += 2;
      while (i < n && !(source[i] === "*" && source[i + 1] === "/")) {
        if (source[i] === "\n") line += 1;
        i += 1;
      }
      i += 2;
      continue;
    }

    // Single / double quoted strings
    if (ch === "'" || ch === '"') {
      const quote = ch;
      i += 1;
      while (i < n && source[i] !== quote) {
        if (source[i] === "\\") {
          if (source[i + 1] === "\n") line += 1;
          i += 2;
          continue;
        }
        if (source[i] === "\n") line += 1;
        i += 1;
      }
      i += 1;
      continue;
    }

    // Template literal (handle simple literals; expressions inside ${...} don't hold storage refs here,
    // and we still skip string segments cleanly)
    if (ch === "`") {
      i += 1;
      while (i < n && source[i] !== "`") {
        if (source[i] === "\\") {
          if (source[i + 1] === "\n") line += 1;
          i += 2;
          continue;
        }
        if (source[i] === "\n") line += 1;
        i += 1;
      }
      i += 1;
      continue;
    }

    if (ch === "{") {
      braceDepth += 1;
      if (pendingTry) {
        tryBraceDepths.push(braceDepth);
        pendingTry = false;
      }
      i += 1;
      continue;
    }

    if (ch === "}") {
      if (tryBraceDepths.length > 0 && tryBraceDepths[tryBraceDepths.length - 1] === braceDepth) {
        tryBraceDepths.pop();
      }
      braceDepth = Math.max(0, braceDepth - 1);
      i += 1;
      continue;
    }

    if (isIdentStart(ch)) {
      const start = i;
      i += 1;
      while (i < n && isIdentPart(source[i])) i += 1;
      const ident = source.slice(start, i);

      // Ignore property declarations / object keys after `try` or `localStorage`? No, check member access too:
      // `window.localStorage` has `.` right before `localStorage` and MUST be checked!
      if (ident === "try") {
        // Ensure `try` is not a property access like `foo.try`
        let back = start - 1;
        while (back >= 0 && /\s/.test(source[back])) back -= 1;
        if (back < 0 || source[back] !== ".") {
          pendingTry = true;
        }
      } else {
        if (pendingTry) pendingTry = false;
        if (ident === "localStorage" || ident === "sessionStorage") {
          if (tryBraceDepths.length === 0) {
            unguarded.push(`${label}:${line} (${ident})`);
          }
        }
      }
      continue;
    }

    if (pendingTry && !/\s/.test(ch)) {
      pendingTry = false;
    }
    i += 1;
  }

  return unguarded;
}

// ============================================================================
// 1. Static audit of EVERY .js and .html file under pages/记忆面板/
// ============================================================================
const entries = fs.readdirSync(PAGE_DIR, { withFileTypes: true });
let auditedFiles = 0;
let totalUnguarded = [];

for (const entry of entries) {
  if (!entry.isFile()) continue;
  if (entry.name.endsWith(".js")) {
    auditedFiles += 1;
    const src = readPage(entry.name);
    totalUnguarded.push(...findUnguardedStorageRefs(src, entry.name));
  } else if (entry.name.endsWith(".html")) {
    auditedFiles += 1;
    const html = readPage(entry.name);
    const scripts = extractInlineScripts(html);
    scripts.forEach((sc, idx) => {
      totalUnguarded.push(...findUnguardedStorageRefs(sc.code, `${entry.name}#script[${idx}]`));
    });
  }
}

assert.ok(auditedFiles >= 15, `Expected at least 15 JS/HTML files audited, got ${auditedFiles}`);
assert.deepEqual(
  totalUnguarded,
  [],
  `Found unguarded localStorage/sessionStorage references outside try/catch:\n  ${totalUnguarded.join("\n  ")}`
);

// ============================================================================
// 2. Dynamic sandboxed-iframe runtime verification
// ============================================================================
function createSandboxedWindow(options = {}) {
  const attrs = new Map();
  const cssProps = new Map();
  const styles = {
    setProperty: (k, v) => cssProps.set(k, String(v)),
    removeProperty: (k) => cssProps.delete(k),
    getPropertyValue: (k) => cssProps.get(k) || "",
  };
  const dataset = {};
  const classSet = new Set();

  const makeEl = (tag = "div") => {
    const elAttrs = new Map();
    const elClass = new Set();
    let removed = false;
    const el = {
      tagName: tag.toUpperCase(),
      dataset: {},
      style: {},
      textContent: "",
      innerHTML: "",
      children: [],
      classList: {
        add: (...cls) => cls.forEach((c) => elClass.add(c)),
        remove: (...cls) => cls.forEach((c) => elClass.delete(c)),
        contains: (c) => elClass.has(c),
        toggle: (c, force) => {
          const on = force === undefined ? !elClass.has(c) : Boolean(force);
          if (on) elClass.add(c);
          else elClass.delete(c);
          return on;
        },
      },
      setAttribute: (k, v) => elAttrs.set(k, String(v)),
      getAttribute: (k) => (elAttrs.has(k) ? elAttrs.get(k) : null),
      removeAttribute: (k) => elAttrs.delete(k),
      appendChild: (child) => {
        child.parentNode = el;
        el.children.push(child);
        return child;
      },
      removeChild: (child) => {
        const idx = el.children.indexOf(child);
        if (idx >= 0) el.children.splice(idx, 1);
        child.parentNode = null;
        if (typeof child._markRemoved === "function") child._markRemoved();
        return child;
      },
      remove: () => {
        removed = true;
      },
      _markRemoved: () => {
        removed = true;
      },
      parentNode: null,
      get _removed() {
        return removed;
      },
      addEventListener: () => {},
      removeEventListener: () => {},
      querySelector: () => null,
      querySelectorAll: () => [],
      closest: () => null,
      getBoundingClientRect: () => ({ top: 0, left: 0, width: 100, height: 40, right: 100, bottom: 40 }),
    };
    return el;
  };

  const head = makeEl("head");
  const body = makeEl("body");
  const introEl = makeEl("div");
  introEl.id = "intro";
  body.appendChild(introEl);
  const byId = new Map([["intro", introEl]]);

  const documentElement = {
    dataset,
    style: styles,
    classList: {
      add: (...cls) => cls.forEach((c) => classSet.add(c)),
      remove: (...cls) => cls.forEach((c) => classSet.delete(c)),
      contains: (c) => classSet.has(c),
    },
    setAttribute: (k, v) => attrs.set(k, String(v)),
    getAttribute: (k) => (attrs.has(k) ? attrs.get(k) : null),
    removeAttribute: (k) => attrs.delete(k),
  };

  const document = {
    readyState: options.readyState || "complete",
    documentElement,
    head,
    body,
    createElement: (tag) => makeEl(tag),
    getElementById: (id) => byId.get(id) || null,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {},
    removeEventListener: () => {},
  };

  const listeners = new Map();
  let storageAccessAttempts = 0;

  const ctx = {
    console,
    Date,
    Math,
    JSON,
    Map,
    Set,
    WeakMap,
    Promise,
    Error,
    TypeError,
    RegExp,
    Array,
    Object,
    String,
    Number,
    Boolean,
    URLSearchParams,
    encodeURIComponent,
    decodeURIComponent,
    setTimeout: (fn) => {
      void fn;
      return 1;
    },
    clearTimeout: () => {},
    setInterval: () => 1,
    clearInterval: () => {},
    requestAnimationFrame: (fn) => {
      void fn;
      return 1;
    },
    cancelAnimationFrame: () => {},
    document,
    location: { search: options.search || "", hash: "", href: "http://localhost/panel", origin: "null" },
    navigator: { userAgent: "SandboxTest/1.0", clipboard: null },
    matchMedia: () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }),
    CustomEvent: class CustomEvent {
      constructor(type, init = {}) {
        this.type = type;
        this.detail = init.detail;
      }
    },
    addEventListener: (type, fn) => {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener: () => {},
    dispatchEvent: (ev) => {
      const fns = listeners.get(ev.type) || [];
      fns.forEach((fn) => fn(ev));
      return true;
    },
    get _storageAccessAttempts() {
      return storageAccessAttempts;
    },
    _introEl: introEl,
  };

  ctx.window = ctx;
  ctx.self = ctx;
  ctx.globalThis = ctx;

  Object.defineProperty(ctx, "localStorage", {
    configurable: true,
    enumerable: true,
    get() {
      storageAccessAttempts += 1;
      throw makeSecurityError("localStorage");
    },
  });
  Object.defineProperty(ctx, "sessionStorage", {
    configurable: true,
    enumerable: true,
    get() {
      storageAccessAttempts += 1;
      throw makeSecurityError("sessionStorage");
    },
  });

  vm.createContext(ctx);
  return ctx;
}

// 2a. auto-scroll.js
{
  const ctx = createSandboxedWindow();
  vm.runInContext(readPage("auto-scroll.js"), ctx, { filename: "auto-scroll.js" });
  const api = ctx.MemoryAutoScroll;
  assert.ok(api, "MemoryAutoScroll must export cleanly under throwing localStorage");
  assert.equal(api.readPreference("k1", true), true);
  assert.equal(api.readPreference("k1", false), false);
  api.writePreference("k1", false);
  assert.equal(api.readPreference("k1", true), false, "auto-scroll.js must fall back to in-memory prefs");
  api.writePreference("k1", true);
  assert.equal(api.readPreference("k1", false), true);
  assert.ok(ctx._storageAccessAttempts > 0, "auto-scroll.js test must actually hit the throwing storage getter");
}

// 2b. brand-icon-boot.js
{
  const ctx = createSandboxedWindow();
  vm.runInContext(readPage("brand-icon-boot.js"), ctx, { filename: "brand-icon-boot.js" });
  const boot = ctx.MemoryBrandIconBoot;
  assert.ok(boot, "MemoryBrandIconBoot must export cleanly under throwing localStorage");
  assert.equal(boot.readCache(ctx), null);
  assert.equal(boot.writeCache({ state: "default" }, ctx), null);
  assert.doesNotThrow(() => boot.clearCache(ctx));
  assert.equal(boot.readTheme(ctx), "");
  assert.equal(boot.writeTheme("dark", ctx), false);
  assert.equal(boot.readPalette(ctx), "");
  assert.equal(boot.writePalette("ocean", ctx), false);
  assert.equal(boot.readDensity(ctx), "");
  assert.equal(boot.writeDensity("compact", ctx), false);
  assert.ok(ctx._storageAccessAttempts > 0, "brand-icon-boot.js test must actually hit the throwing storage getter");
}

// 2c. brand-icon.js (standalone without brand-icon-boot so its own getSafeStorage() runs)
{
  const ctx = createSandboxedWindow();
  vm.runInContext(readPage("brand-icon.js"), ctx, { filename: "brand-icon.js" });
  const bi = ctx.MemoryBrandIcon;
  assert.ok(bi, "MemoryBrandIcon must export cleanly under throwing localStorage");
  assert.equal(bi.readBrandIconCache(), null);
  assert.equal(bi.writeBrandIconCache({ state: "default" }), null);
  assert.doesNotThrow(() => bi.clearBrandIconCache());
  assert.ok(ctx._storageAccessAttempts > 0, "brand-icon.js test must hit throwing storage getter");
}

// 2d. companion-tour.js
{
  const ctx = createSandboxedWindow();
  vm.runInContext(readPage("companion-tour.js"), ctx, { filename: "companion-tour.js" });
  const tour = ctx.CompanionTour;
  assert.ok(tour, "CompanionTour must export cleanly under throwing localStorage");
  assert.equal(tour.hasSeen(), false);
  tour.setSeenState(true);
  assert.equal(tour.hasSeen(), true, "CompanionTour must retain in-memory seen state when storage throws");
  tour.setSeenState(false);
  assert.equal(tour.hasSeen(), false);
  tour.markSeen();
  assert.equal(tour.hasSeen(), true);
  assert.ok(ctx._storageAccessAttempts > 0, "companion-tour.js test must hit throwing storage getter");
}

// 2e. atlas-view.js
{
  const ctx = createSandboxedWindow();
  vm.runInContext(readPage("atlas-view.js"), ctx, { filename: "atlas-view.js" });
  const atlas = ctx.MemoryAtlasView;
  assert.ok(atlas, "MemoryAtlasView must export cleanly under throwing localStorage/sessionStorage");
  assert.equal(atlas.safeGetStorage("mc_sandbox_probe"), null);
  assert.doesNotThrow(() => atlas.safeSetStorage("mc_sandbox_probe", "ok"));
  assert.equal(atlas.safeGetStorage("mc_sandbox_probe"), "ok", "atlas-view.js must fall back to in-memory storage");
  assert.doesNotThrow(() => atlas.safeRemoveStorage("mc_sandbox_probe"));
  assert.equal(atlas.safeGetStorage("mc_sandbox_probe"), null);
  assert.doesNotThrow(() => atlas.stagePendingMapIntent({ entityId: "e-sandbox-1", view: "atlas" }));
  assert.doesNotThrow(() => atlas.readPendingMapIntent());
  assert.doesNotThrow(() => atlas.consumePendingMapIntent());
  assert.ok(ctx._storageAccessAttempts > 0, "atlas-view.js test must hit throwing localStorage/sessionStorage getters");
}

// 2f. app.js safeStorageGet / safeStorageSet helpers
{
  const appSrc = readPage("app.js");
  const m = appSrc.match(/function safeStorageGet\([\s\S]*?\n\}\s*\n\s*function safeStorageSet\([\s\S]*?\n\}/);
  assert.ok(m, "app.js must define safeStorageGet and safeStorageSet");
  const ctx = createSandboxedWindow();
  vm.runInContext(m[0] + "\nwindow.__safeStorageGet = safeStorageGet; window.__safeStorageSet = safeStorageSet;", ctx, {
    filename: "app.js#storage-helpers",
  });
  assert.equal(ctx.__safeStorageGet("memory_companion_theme"), null);
  assert.doesNotThrow(() => ctx.__safeStorageSet("memory_companion_theme", "dark"));
  assert.doesNotThrow(() => ctx.__safeStorageSet("memory_companion_theme", null));
  assert.ok(ctx._storageAccessAttempts >= 3, "app.js helpers must catch SecurityError on every read/write/remove");
}

// 2g. legacy.html inline boot + splash scripts
{
  const legacyHtml = readPage("legacy.html");
  const scripts = extractInlineScripts(legacyHtml);
  assert.ok(scripts.length >= 2, "legacy.html must have theme boot and splash inline scripts");
  const ctx = createSandboxedWindow({ search: "?theme=dark" });
  for (let i = 0; i < scripts.length; i += 1) {
    vm.runInContext(scripts[i].code, ctx, { filename: `legacy.html#script[${i}]` });
  }
  assert.equal(ctx.document.documentElement.dataset.theme, "dark");
  assert.equal(ctx.document.documentElement.style.colorScheme, "dark");
  assert.equal(ctx._introEl._removed, true, "legacy.html intro must drop gracefully when sessionStorage throws SecurityError");
  assert.equal(ctx.document.body.classList.contains("intro-played"), false, "intro-played must not be added when intro is skipped");
  assert.ok(ctx._storageAccessAttempts > 0, "legacy.html inline scripts must survive hitting throwing storage getters");
}

console.log(
  `PASS: test_sandbox_iframe_storage_safety (${auditedFiles} files statically audited, 0 unguarded refs, 7 runtime modules/scripts survived throwing localStorage+sessionStorage)`
);

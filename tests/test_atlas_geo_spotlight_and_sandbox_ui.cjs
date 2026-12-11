"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const ATLAS_CSS_PATH = path.join(PANEL_DIR, "atlas.css");
const ATLAS_JS_PATH = path.join(PANEL_DIR, "atlas-view.js");
const INDEX_HTML_PATH = path.join(PANEL_DIR, "index.html");
const LEGACY_HTML_PATH = path.join(PANEL_DIR, "legacy.html");
const APP_JS_PATH = path.join(PANEL_DIR, "app.js");
const PEOPLE_JS_PATH = path.join(PANEL_DIR, "people.js");
const ACL_JS_PATH = path.join(PANEL_DIR, "acl-view.js");
const BRAND_ICON_JS_PATH = path.join(PANEL_DIR, "brand-icon.js");
const SEARCH_ENGINE_PATH = path.join(PANEL_DIR, "search-engine.js");

const atlasView = require(ATLAS_JS_PATH);
const searchEngine = require(SEARCH_ENGINE_PATH);

test("atlas.css geo spotlight pill uses 100% semantic tokens (0 hardcoded hex, 0 backdrop-filter, drawer & mobile responsive)", () => {
  const css = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(css), "atlas.css must contain zero hardcoded hex colors");
  assert.ok(!/^\s*(?:-webkit-)?backdrop-filter\s*:/im.test(css), "atlas.css must contain zero backdrop-filter declarations");
  assert.ok(!/border-radius\s*:\s*999px/i.test(css), "atlas.css must contain zero 999px pill radius");
  assert.ok(css.includes(".atlas-geo-spot-pill"), "atlas.css must define .atlas-geo-spot-pill");
  assert.ok(css.includes(".atlas-root.is-drawer-open .atlas-geo-spot-pill"), "geo pill must avoid open drawer");
  assert.ok(css.includes(".atlas-root.is-geo-spot-active .atlas-banner"), "active geo pill must not overlap status banner");
  const geoBlockStart = css.indexOf("/* ---------- Geo Spotlight Filter Capsule");
  assert.ok(geoBlockStart > 0, "geo spotlight CSS section must exist");
  assert.ok(!/transition:[^;]*box-shadow/.test(css.slice(geoBlockStart)), "no box-shadow transition in geo pill");
});

test("parseGeoDeepLink & search-engine normalizeRouteIntent preserve geo_place_id, place_name, world_id, dim", () => {
  const parsed = atlasView.parseGeoDeepLink(
    "?view=atlas&tab=vector&dim=3d&geo_place_id=place_starport_01&place_name=%E6%98%9F%E6%B8%AF%E5%85%AC%E5%AF%93&world_id=w1",
    ""
  );
  assert.equal(parsed.geoPlaceId, "place_starport_01");
  assert.equal(parsed.placeName, "星港公寓");
  assert.equal(parsed.worldId, "w1");
  assert.equal(parsed.dim, "3d");

  const hashParsed = atlasView.parseGeoDeepLink(
    "",
    "#atlas?geo_place_id=place_starport_01&place_name=%E6%98%9F%E6%B8%AF%E5%85%AC%E5%AF%93&memory_id=m1"
  );
  assert.equal(hashParsed.geoPlaceId, "place_starport_01");
  assert.equal(hashParsed.placeName, "星港公寓");
  assert.equal(hashParsed.memoryId, "m1");

  const intent = searchEngine.parseRouteIntentFromUrl(
    "?view=atlas&geo_place_id=place_starport_01&place_name=%E6%98%9F%E6%B8%AF%E5%85%AC%E5%AF%93&world_id=w1",
    ""
  );
  assert.equal(intent.submode, "vector");
  assert.equal(intent.target.geoPlaceId, "place_starport_01");
  assert.equal(intent.target.placeName, "星港公寓");
  assert.equal(intent.target.worldId, "w1");
  const serialized = searchEngine.serializeRouteIntentToParams(intent);
  assert.equal(serialized.geo_place_id, "place_starport_01");
  assert.equal(serialized.place_name, "星港公寓");
  assert.equal(serialized.world_id, "w1");
});

test("3-stage resolveGeoPlaceMatches: geo_index -> geo_name_index -> local_label -> clean empty", () => {
  const vs = {
    geo_index: {
      place_starport_01: ["m1", "m2"],
    },
    geo_name_index: {
      "星港公寓": ["m1", "m2"],
      "镜月湖": ["m3"],
    },
    columns: {
      id: ["m1", "m2", "m3", "m4"],
      lbl: ["音乐室练曲后泡热茶", "窗台听雨计划旅行", "湖边看日落", "星光咖啡馆偶遇旧友"],
    },
  };
  const idToIdx = new Map([
    ["m1", 0],
    ["m2", 1],
    ["m3", 2],
    ["m4", 3],
  ]);

  // Stage 1: exact geo_index match
  const s1 = atlasView.resolveGeoPlaceMatches(vs, idToIdx, {
    geoPlaceId: "place_starport_01",
    placeName: "星港公寓",
  });
  assert.equal(s1.stage, "geo_index");
  assert.deepEqual(s1.memoryIds, ["m1", "m2"]);
  assert.deepEqual(s1.indices, [0, 1]);
  assert.equal(s1.displayLabel, "星港公寓");

  // Stage 2a: geo_name_index match when place_id misses
  const s2a = atlasView.resolveGeoPlaceMatches(vs, idToIdx, {
    geoPlaceId: "place_unknown_99",
    placeName: " 「镜月湖」 ",
  });
  assert.equal(s2a.stage, "geo_name_index");
  assert.deepEqual(s2a.memoryIds, ["m3"]);
  assert.deepEqual(s2a.indices, [2]);

  // Stage 2b: local label match when both indexes miss
  const s2b = atlasView.resolveGeoPlaceMatches(vs, idToIdx, {
    geoPlaceId: "place_cafe_88",
    placeName: "星光咖啡馆",
  });
  assert.equal(s2b.stage, "local_label");
  assert.deepEqual(s2b.memoryIds, ["m4"]);
  assert.deepEqual(s2b.indices, [3]);

  // Stage 3: clean miss (never treats opaque place_id as Chinese match)
  const s3 = atlasView.resolveGeoPlaceMatches(vs, idToIdx, {
    geoPlaceId: "place_nonexistent_uuid_42",
    placeName: "未探索之地",
  });
  assert.equal(s3.stage, "none");
  assert.deepEqual(s3.memoryIds, []);
  assert.deepEqual(s3.indices, []);
});

test("resolvePluginBridge prefers AstrBotPluginView and guards opaque sandbox parent access", () => {
  const viewBridge = { name: "view", apiGet: () => {} };
  const pageBridge = { name: "page", apiGet: () => {} };

  assert.equal(
    atlasView.resolvePluginBridge({ AstrBotPluginView: viewBridge, AstrBotPluginPage: pageBridge }),
    viewBridge
  );
  assert.equal(atlasView.resolvePluginBridge({ AstrBotPluginPage: pageBridge }), pageBridge);

  // Opaque sandbox origin ("null"): MUST NOT touch parent getter (which throws SecurityError)
  let parentTouched = false;
  const opaqueWin = {
    location: { origin: "null" },
    get parent() {
      parentTouched = true;
      throw new Error("SecurityError: blocked cross-origin frame access");
    },
  };
  assert.equal(atlasView.resolvePluginBridge(opaqueWin), null);
  assert.equal(parentTouched, false, "opaque sandbox must not touch window.parent");
});

test("navigateToCompanionMap uses navigatePluginView on modern host and degrades gracefully on legacy host", async () => {
  const calls = [];
  const toasts = [];
  const modernWin = {
    AstrBotPluginView: {
      navigatePluginView(plugin, page, query) {
        calls.push({ plugin, page, query });
        return Promise.resolve({ ok: true, navigated: true });
      },
    },
  };
  const r1 = atlasView.navigateToCompanionMap(
    { geoPlaceId: "place_starport_01", placeName: "星港公寓", memoryId: "m1", worldId: "w1" },
    { win: modernWin, onToast: (msg, tone) => toasts.push({ msg, tone }) }
  );
  await Promise.resolve();
  assert.equal(r1.dispatched, true);
  assert.equal(r1.mode, "host_bridge");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].plugin, "astrbot_plugin_map_companion");
  assert.equal(calls[0].page, "陪伴地图");
  assert.deepEqual(calls[0].query, {
    place_id: "place_starport_01",
    place_name: "星港公寓",
    memory_id: "m1",
    world_id: "w1",
  });
  assert.equal(toasts.length, 0);

  // Legacy AstrBot 4.29.x / stock 4.30.3 (no navigatePluginView): graceful guidance toast, 0 throw
  const legacyWin = { AstrBotPluginView: { apiGet: () => {} } };
  const r2 = atlasView.navigateToCompanionMap(
    { geoPlaceId: "place_starport_01", placeName: "星港公寓" },
    { win: legacyWin, onToast: (msg, tone) => toasts.push({ msg, tone }) }
  );
  assert.equal(r2.dispatched, false);
  assert.equal(r2.mode, "legacy_hint");
  assert.equal(toasts.length, 1);
  assert.ok(toasts[0].msg.includes("陪伴地图"));
  assert.ok(toasts[0].msg.includes("星港公寓"));
});

test("index.html, app.js, people.js, acl-view.js, brand-icon.js, legacy.html enforce pending-intent + sandbox hardening", () => {
  const indexHtml = fs.readFileSync(INDEX_HTML_PATH, "utf8");
  assert.ok(indexHtml.includes("window.AstrBotPluginView"), "index.html must prefer AstrBotPluginView");
  assert.ok(indexHtml.includes("atlas/pending-intent"), "index.html must peek pending atlas intent");
  assert.ok(indexHtml.includes("hasConsoleDeepLinkInUrl"), "index.html must route deep-link URLs to legacy.html");
  assert.ok(indexHtml.includes('origin !== "null"'), "index.html must guard opaque origin before accessing parent");

  const peopleJs = fs.readFileSync(PEOPLE_JS_PATH, "utf8");
  assert.ok(peopleJs.includes("window.AstrBotPluginView"), "people.js must prefer AstrBotPluginView");
  assert.ok(peopleJs.includes('"/atlas/pending-intent"'), "people.js must peek pending atlas intent");

  const brandJs = fs.readFileSync(BRAND_ICON_JS_PATH, "utf8");
  assert.ok(brandJs.includes("globalRoot.AstrBotPluginView"), "brand-icon.js must prefer AstrBotPluginView");
  assert.ok(brandJs.includes('origin !== "null"'), "brand-icon.js must guard opaque origin");

  const aclJs = fs.readFileSync(ACL_JS_PATH, "utf8");
  assert.ok(aclJs.includes('document.execCommand("copy")'), "acl-view.js copy button must have execCommand fallback");

  const appJs = fs.readFileSync(APP_JS_PATH, "utf8");
  assert.ok(appJs.includes("window.AstrBotPluginView"), "app.js must prefer AstrBotPluginView");
  assert.ok(appJs.includes('apiGet("/atlas/pending-intent")'), "app.js boot must consume /atlas/pending-intent");
  assert.ok(appJs.includes("execCommandCopyFallback"), "app.js must provide execCommand clipboard fallback");
  assert.ok(appJs.includes("safeCopyTextToClipboard"), "app.js downloadTextFile fallback must use safeCopyTextToClipboard");
  assert.ok(appJs.includes("place_name"), "app.js must parse and forward place_name");

  // Verify legacy.html boot script survives SecurityError from both localStorage & sessionStorage getters
  const legacyHtml = fs.readFileSync(LEGACY_HTML_PATH, "utf8");
  const scripts = [...legacyHtml.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]);
  assert.ok(scripts.length >= 2, "legacy.html should contain inline boot & intro scripts");

  const docEl = {
    dataset: { theme: "dark" },
    style: { colorScheme: "", setProperty() {}, removeProperty() {} },
  };
  const fakeIntro = {
    parentNode: { removeChild() {} },
    addEventListener() {},
  };
  const sandboxCtx = {
    window: null,
    location: { search: "?theme=dark", pathname: "/legacy.html", hash: "" },
    document: {
      documentElement: docEl,
      head: { appendChild() {} },
      body: { classList: { add() {} } },
      querySelector: () => null,
      getElementById: (id) => (id === "intro" ? fakeIntro : null),
      createElement: () => ({ textContent: "" }),
    },
    URLSearchParams,
    setTimeout,
  };
  sandboxCtx.window = sandboxCtx;
  Object.defineProperty(sandboxCtx, "localStorage", {
    get() {
      throw new Error("SecurityError: localStorage denied in opaque sandbox");
    },
  });
  Object.defineProperty(sandboxCtx, "sessionStorage", {
    get() {
      throw new Error("SecurityError: sessionStorage denied in opaque sandbox");
    },
  });
  for (const code of scripts) {
    assert.doesNotThrow(() => vm.runInNewContext(code, sandboxCtx), "legacy.html inline scripts must never crash in opaque sandbox");
  }
});

test("app.js safeCopyTextToClipboard falls back to execCommand when navigator.clipboard.writeText rejects", async () => {
  const appJs = fs.readFileSync(APP_JS_PATH, "utf8");
  const start = appJs.indexOf("function execCommandCopyFallback(");
  const end = appJs.indexOf("function downloadTextFile(");
  assert.ok(start > 0 && end > start, "clipboard helper block must exist in app.js");
  const snippet = appJs.slice(start, end);

  let execCalledWith = "";
  let appended = 0;
  let removed = 0;
  const fakeArea = {
    value: "",
    style: {},
    parentNode: null,
    setAttribute() {},
    focus() {},
    select() {},
  };
  const fakeBody = {
    appendChild(el) {
      appended += 1;
      el.parentNode = fakeBody;
    },
    removeChild(el) {
      removed += 1;
      el.parentNode = null;
    },
  };
  const ctx = {
    Promise,
    navigator: {
      clipboard: {
        writeText: () => Promise.reject(new Error("NotAllowedError: opaque sandbox")),
      },
    },
    document: {
      body: fakeBody,
      createElement: () => fakeArea,
      execCommand(cmd) {
        execCalledWith = cmd;
        return true;
      },
    },
  };
  vm.runInNewContext(snippet + "\nthis.__safeCopy = safeCopyTextToClipboard;", ctx);
  const ok = await ctx.__safeCopy("hello-sandbox-copy");
  assert.equal(ok, true);
  assert.equal(execCalledWith, "copy");
  assert.equal(fakeArea.value, "hello-sandbox-copy");
  assert.equal(appended, 1);
  assert.equal(removed, 1);
});

test("atlas-view.js renderAtlasMarkup contains geo spotlight capsule and reverse map jump hook", () => {
  const html = atlasView.render();
  assert.ok(html.includes('id="atlasGeoSpotPill"'), "render markup must include #atlasGeoSpotPill");
  assert.ok(html.includes('id="atlasGeoSpotLabel"'), "render markup must include #atlasGeoSpotLabel");
  assert.ok(html.includes('id="atlasGeoSpotPrev"'), "render markup must include #atlasGeoSpotPrev");
  assert.ok(html.includes('id="atlasGeoSpotNext"'), "render markup must include #atlasGeoSpotNext");
  assert.ok(html.includes('id="atlasGeoSpotClear"'), "render markup must include #atlasGeoSpotClear");

  const src = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  assert.ok(src.includes('id="atlasJumpMapBtn"'), "memory detail drawer must expose #atlasJumpMapBtn for geo memories");
  assert.ok(!src.includes("await runSemanticProbe(gid)"), "focusGeoPlaceSelfHealing must NEVER pass opaque place_id to semantic probe");
});

test("mounted Atlas geo spotlight lifecycle: highlight cluster -> step prev/next -> clear -> clean empty state (0 probeInput pollution)", async () => {
  const code = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  const nodeMap = new Map();
  const makeEl = (id) => {
    const listeners = new Map();
    const classes = new Set();
    const el = {
      id: id || "",
      hidden: id === "atlasGeoSpotPill" || id === "atlasGeoSpotNav",
      value: "",
      textContent: "",
      title: "",
      innerHTML: "",
      dataset: {},
      style: { setProperty() {}, removeProperty() {} },
      classList: {
        add(c) { classes.add(c); },
        remove(c) { classes.delete(c); },
        toggle(c, f) { if (f === undefined) { if (classes.has(c)) classes.delete(c); else classes.add(c); } else if (f) classes.add(c); else classes.delete(c); },
        contains(c) { return classes.has(c); },
      },
      setAttribute() {},
      removeAttribute() {},
      getBoundingClientRect: () => ({ width: 960, height: 640, left: 0, top: 0 }),
      getContext: () => ({
        save() {}, restore() {}, setTransform() {}, clearRect() {}, fillRect() {},
        beginPath() {}, arc() {}, fill() {}, stroke() {}, moveTo() {}, lineTo() {},
        createRadialGradient: () => ({ addColorStop() {} }),
        createLinearGradient: () => ({ addColorStop() {} }),
        measureText: () => ({ width: 32 }),
        fillText() {},
      }),
      addEventListener(ev, fn) {
        if (!listeners.has(ev)) listeners.set(ev, new Set());
        listeners.get(ev).add(fn);
      },
      removeEventListener(ev, fn) {
        if (listeners.has(ev)) listeners.get(ev).delete(fn);
      },
      async trigger(ev) {
        if (!listeners.has(ev)) return;
        for (const fn of Array.from(listeners.get(ev))) {
          await fn({ preventDefault() {}, stopPropagation() {}, stopImmediatePropagation() {} });
        }
      },
      querySelector(sel) {
        if (sel && sel.startsWith("#")) {
          const key = sel.slice(1);
          if (!nodeMap.has(key)) nodeMap.set(key, makeEl(key));
          return nodeMap.get(key);
        }
        return null;
      },
      querySelectorAll: () => [],
      appendChild() {},
      removeChild() {},
      focus() {},
    };
    if (id) nodeMap.set(id, el);
    return el;
  };

  const rootEl = makeEl("atlasRoot");
  const drawerBody = makeEl("drawerBody");
  const toasts = [];
  const sb = {
    URL,
    URLSearchParams,
    Map,
    Set,
    Float32Array,
    Int32Array,
    Uint8Array,
    Uint32Array,
    Math,
    Date,
    Promise,
    setTimeout,
    clearTimeout,
    requestAnimationFrame: () => 0,
    cancelAnimationFrame: () => {},
    performance: { now: () => Date.now() },
    getComputedStyle: () => ({ getPropertyValue: () => "" }),
    document: {
      body: makeEl("body"),
      documentElement: makeEl("html"),
      head: makeEl("head"),
      querySelector: (sel) => rootEl.querySelector(sel),
      querySelectorAll: () => [],
      getElementById: (id) => (id === "drawerBody" ? drawerBody : nodeMap.get(id) || makeEl(id)),
      createElement: (tag) => makeEl(tag),
    },
    location: { search: "", hash: "", origin: "http://127.0.0.1:6185" },
    addEventListener() {},
    removeEventListener() {},
  };
  sb.window = sb;
  sb.globalThis = sb;
  vm.runInNewContext(code, sb);
  const Atlas = sb.MemoryAtlasView;

  const host = {
    apiGet: async (url) => {
      const u = String(url);
      if (u.startsWith("/atlas/overview")) {
        return { vector_count: 3, graph_node_count: 0, person_count: 1, node_counts: {} };
      }
      if (u.startsWith("/atlas/vector")) {
        return {
          count: 3,
          revision: 7,
          scope_dict: ["private"],
          type_dict: ["event"],
          geo_index: { place_starport_01: ["m1", "m2"] },
          geo_name_index: { "星港公寓": ["m1", "m2"] },
          columns: {
            id: ["m1", "m2", "m3"],
            x: [0.1, 0.2, -0.5],
            y: [0.1, 0.15, -0.4],
            z: [0.05, 0.08, -0.2],
            lbl: ["音乐室练曲", "窗台听雨", "海边散步"],
            t: [0, 0, 0],
            s: [0, 0, 0],
            c: [0, 0, 1],
            d: [2, 2, 2],
            w: [80, 75, 50],
            sal: [80, 75, 50],
            ts: [1750000000, 1750003600, 1750007200],
            em: [0, 0, 0],
            b: [0, 0, 0],
            p: [-1, -1, -1],
            sess: [0, 0, 0],
            st: [0, 0, 0],
          },
          clusters: [{ id: 0, label: "日常", count: 2, cx: 0.15, cy: 0.12 }],
          knn_links: [],
        };
      }
      if (u.startsWith("/memory?id=")) {
        const mid = decodeURIComponent(u.split("id=")[1] || "m1");
        return {
          memory: {
            id: mid,
            content: mid === "m1" ? "音乐室练曲" : "窗台听雨",
            scope: "private",
            metadata: { geo_place_id: "place_starport_01", geo_place_name: "星港公寓" },
          },
        };
      }
      if (u.startsWith("/search/unified")) {
        return { memories: [] };
      }
      return {};
    },
    apiPost: async () => ({}),
    toast: (msg, tone) => toasts.push({ msg, tone }),
    openDrawer: () => {},
    closeDrawer: () => {},
    state: {},
  };
  sb.window.__MC_ATLAS_HOST__ = host;

  const ctrl = Atlas.mount(rootEl, null, { tab: "vector", dim: "2d" });
  await new Promise((r) => setTimeout(r, 40));

  // 1) Spotlight cluster for 星港公寓 (2 stars)
  await ctrl.focusGeoPlace({ geoPlaceId: "place_starport_01", placeName: "星港公寓" });
  const st = ctrl.getState();
  assert.ok(st.geoSpotFilter, "geoSpotFilter must be active");
  assert.deepEqual(Array.from(st.geoSpotFilter.memoryIds), ["m1", "m2"]);
  assert.equal(st.highlightMemoryIds.has("m1"), true);
  assert.equal(st.highlightMemoryIds.has("m2"), true);
  assert.equal(nodeMap.get("atlasGeoSpotPill").hidden, false);
  assert.equal(nodeMap.get("atlasGeoSpotLabel").textContent, "地点筛选：星港公寓 · 2 条");
  assert.equal(nodeMap.get("atlasGeoSpotCounter").textContent, "1/2");
  assert.equal(st.selected.id, "m1");

  // 2) Step next -> m2 (2/2), step prev -> m1 (1/2)
  await nodeMap.get("atlasGeoSpotNext").trigger("click");
  assert.equal(nodeMap.get("atlasGeoSpotCounter").textContent, "2/2");
  assert.equal(ctrl.getState().selected.id, "m2");
  await nodeMap.get("atlasGeoSpotPrev").trigger("click");
  assert.equal(nodeMap.get("atlasGeoSpotCounter").textContent, "1/2");
  assert.equal(ctrl.getState().selected.id, "m1");

  // 3) Clear geo spotlight cleanly
  await nodeMap.get("atlasGeoSpotClear").trigger("click");
  assert.equal(ctrl.getState().geoSpotFilter, null);
  assert.equal(ctrl.getState().highlightMemoryIds.size, 0);
  assert.equal(nodeMap.get("atlasGeoSpotPill").hidden, true);

  // 4) Unmatched opaque geo_place_id + placeName -> gentle toast, 0 probeInput pollution
  toasts.length = 0;
  await ctrl.focusGeoPlace({ geoPlaceId: "place_opaque_999", placeName: "雾岛灯塔" });
  assert.equal(nodeMap.get("atlasProbeInput").value, "", "must NEVER stuff opaque place_id into probeInput");
  assert.ok(toasts.some((t) => t.msg.includes("雾岛灯塔")), "empty state must show gentle placeName toast");

  ctrl.dispose();
});

test("navigateToCompanionMap stages pending_map_intent fallback across legacy host, sessionStorage, async rejection, TTL, and opaque sandbox", async () => {
  const makeMemStorage = () => {
    const map = new Map();
    return {
      getItem: (k) => (map.has(k) ? map.get(k) : null),
      setItem: (k, v) => map.set(k, String(v)),
      removeItem: (k) => map.delete(k),
      _map: map,
    };
  };

  // 1) Legacy AstrBot v4.30.3 (no navigatePluginView) with localStorage -> stages pending_map_intent + informs user
  const local = makeMemStorage();
  const legacyWin = { AstrBotPluginView: { apiGet: () => {} }, localStorage: local };
  const toasts = [];
  const res = atlasView.navigateToCompanionMap(
    { geoPlaceId: "place_starport_01", placeName: "星港公寓", memoryId: "m1", worldId: "w1" },
    { win: legacyWin, nowMs: 1_700_000_000_000, ttlMs: 120_000, onToast: (msg, tone) => toasts.push({ msg, tone }) }
  );
  assert.equal(res.dispatched, false);
  assert.equal(res.mode, "legacy_hint");
  assert.equal(res.pendingIntent.staged, true);
  assert.equal(res.pendingIntent.channel, "persistent");
  assert.equal(res.pendingIntent.key, "pending_map_intent");
  assert.ok(toasts[0].msg.includes("已暂存") && toasts[0].msg.includes("陪伴地图") && toasts[0].msg.includes("星港公寓"));

  const peeked = atlasView.readPendingMapIntent({ win: legacyWin, nowMs: 1_700_000_050_000 });
  assert.equal(peeked.place_id, "place_starport_01");
  assert.equal(peeked.place_name, "星港公寓");
  assert.equal(peeked.memory_id, "m1");
  assert.equal(peeked.world_id, "w1");
  assert.equal(peeked.source, "memory_companion");

  // One-shot consume removes storage key
  const consumed = atlasView.consumePendingMapIntent({ win: legacyWin, nowMs: 1_700_000_060_000 });
  assert.equal(consumed.place_id, "place_starport_01");
  assert.equal(atlasView.readPendingMapIntent({ win: legacyWin, nowMs: 1_700_000_060_001 }), null);

  // 2) TTL expiration auto-evicts stale pending_map_intent
  atlasView.stagePendingMapIntent(
    { place_id: "place_ttl", place_name: "镜月湖" },
    { win: legacyWin, nowMs: 1_000_000, ttlMs: 10_000 }
  );
  assert.equal(atlasView.readPendingMapIntent({ win: legacyWin, nowMs: 1_010_001 }), null);
  assert.equal(local.getItem("pending_map_intent"), null);

  // 3) localStorage throws SecurityError -> gracefully falls back to sessionStorage
  const sess = makeMemStorage();
  const sessOnlyWin = {
    AstrBotPluginView: { apiGet: () => {} },
    get localStorage() {
      throw new Error("SecurityError: localStorage blocked");
    },
    sessionStorage: sess,
  };
  const rSess = atlasView.navigateToCompanionMap(
    { geoPlaceId: "place_sess", placeName: "雾岛书屋" },
    { win: sessOnlyWin, nowMs: 2_000_000 }
  );
  assert.equal(rSess.pendingIntent.staged, true);
  assert.equal(rSess.pendingIntent.channel, "session");
  assert.equal(atlasView.readPendingMapIntent({ win: sessOnlyWin, nowMs: 2_001_000 }).place_id, "place_sess");

  // 4) Async navigatePluginView resolves { supported: false } -> stages pending_map_intent cleanly
  const localAsync = makeMemStorage();
  const asyncUnsupportedWin = {
    AstrBotPluginView: {
      navigatePluginView: () => Promise.resolve({ ok: false, supported: false }),
    },
    localStorage: localAsync,
  };
  const asyncToasts = [];
  atlasView.navigateToCompanionMap(
    { geoPlaceId: "place_async", placeName: "海风咖啡馆" },
    { win: asyncUnsupportedWin, nowMs: 3_000_000, onToast: (msg, tone) => asyncToasts.push({ msg, tone }) }
  );
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(atlasView.readPendingMapIntent({ win: asyncUnsupportedWin, nowMs: 3_001_000 }).place_id, "place_async");
  assert.equal(asyncToasts.length, 1);

  // 5) Opaque sandbox where BOTH localStorage and sessionStorage throw -> 0 crash, gentle fallback toast
  const opaqueWin = {
    location: { origin: "null" },
    get localStorage() {
      throw new Error("SecurityError");
    },
    get sessionStorage() {
      throw new Error("SecurityError");
    },
  };
  const opaqueToasts = [];
  const rOpaque = atlasView.navigateToCompanionMap(
    { geoPlaceId: "place_op", placeName: "旧钟楼" },
    { win: opaqueWin, onToast: (msg, tone) => opaqueToasts.push({ msg, tone }) }
  );
  assert.equal(rOpaque.pendingIntent.staged, false);
  assert.equal(rOpaque.pendingIntent.channel, "none");
  assert.equal(opaqueToasts.length, 1);
  assert.ok(opaqueToasts[0].msg.includes("陪伴地图") && opaqueToasts[0].msg.includes("旧钟楼"));
});

test("index.html skips opaque-origin relative fetch (0 CORS errors) while preserving bridge and same-origin fallback routing", async () => {
  const indexHtml = fs.readFileSync(INDEX_HTML_PATH, "utf8");
  const scripts = [...indexHtml.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]);
  assert.equal(scripts.length, 1, "index.html should contain its inline selector script");
  const inlineScript = scripts[0];

  async function runIndexSelector({ origin, href, bridge, fetchImpl }) {
    const fetchCalls = [];
    let replacedHref = "";
    let resolveNav;
    const navPromise = new Promise((r) => {
      resolveNav = r;
    });
    const loc = {
      origin,
      protocol: "http:",
      href: href || "http://127.0.0.1:6185/api/plug/astrbot_plugin_memory_companion/page/index.html?asset_token=abc",
      search: "?asset_token=abc",
      hash: "",
      replace(nextHref) {
        replacedHref = String(nextHref);
        resolveNav(replacedHref);
      },
    };
    const docEl = { dataset: {} };
    const ctx = {
      origin,
      location: loc,
      document: { documentElement: docEl },
      URL,
      URLSearchParams,
      Promise,
      setTimeout,
      clearTimeout,
      fetch: async (url, opts) => {
        fetchCalls.push({ url: String(url), opts });
        if (typeof fetchImpl === "function") {
          return fetchImpl(String(url), opts);
        }
        throw new Error("CORS blocked in opaque sandbox");
      },
    };
    if (bridge) ctx.AstrBotPluginView = bridge;
    ctx.window = ctx;
    vm.runInNewContext(inlineScript, ctx);
    await Promise.race([navPromise, new Promise((r) => setTimeout(r, 300))]);
    return { replacedHref, fetchCalls, palette: docEl.dataset.palette || "" };
  }

  // 1) Opaque sandbox iframe (origin === "null") with bridge returning pending:false -> redirects to people.html with ZERO fetch() calls
  const opaqueNoIntent = await runIndexSelector({
    origin: "null",
    bridge: {
      ready: () => Promise.resolve(),
      apiGet: async (path) => {
        if (path === "page/ui-preferences") return { data: { ui_style: "people", palette: "warm" } };
        if (path === "page/atlas/pending-intent") return { data: { pending: false, intent: null } };
        return {};
      },
    },
  });
  assert.equal(opaqueNoIntent.fetchCalls.length, 0, "opaque sandbox must NEVER invoke relative fetch()");
  assert.ok(opaqueNoIntent.replacedHref.includes("/people.html?asset_token=abc"), opaqueNoIntent.replacedHref);
  assert.equal(opaqueNoIntent.palette, "warm");

  // 2) Opaque sandbox iframe with bridge returning pending:true -> redirects to legacy.html with ZERO fetch() calls
  const opaqueWithIntent = await runIndexSelector({
    origin: "null",
    bridge: {
      ready: () => Promise.resolve(),
      apiGet: async (path) => {
        if (path === "page/ui-preferences") return { data: { ui_style: "people" } };
        if (path === "page/atlas/pending-intent") return { data: { pending: true, intent: { place_id: "p1" } } };
        return {};
      },
    },
  });
  assert.equal(opaqueWithIntent.fetchCalls.length, 0, "opaque sandbox with pending intent must NEVER invoke relative fetch()");
  assert.ok(opaqueWithIntent.replacedHref.includes("/legacy.html?asset_token=abc"), opaqueWithIntent.replacedHref);

  // 3) Opaque sandbox iframe with NO bridge (or bridge error) -> gracefully redirects to people.html with ZERO fetch() calls
  const opaqueNoBridge = await runIndexSelector({
    origin: "null",
    bridge: null,
  });
  assert.equal(opaqueNoBridge.fetchCalls.length, 0, "opaque sandbox without bridge must skip relative fetch()");
  assert.ok(opaqueNoBridge.replacedHref.includes("/people.html?asset_token=abc"), opaqueNoBridge.replacedHref);

  // 4) Same-origin desktop/browser WITHOUT bridge -> still uses relative fetch fallback cleanly!
  const sameOriginFallback = await runIndexSelector({
    origin: "http://127.0.0.1:6185",
    bridge: null,
    fetchImpl: async (url) => ({
      ok: true,
      json: async () =>
        url.includes("pending-intent")
          ? { data: { pending: true, intent: { place_id: "p2" } } }
          : { data: { ui_style: "people", palette: "sage" } },
    }),
  });
  assert.equal(sameOriginFallback.fetchCalls.length, 2, "same-origin without bridge should use direct fetch fallback");
  assert.ok(sameOriginFallback.replacedHref.includes("/legacy.html?asset_token=abc"), sameOriginFallback.replacedHref);
  assert.equal(sameOriginFallback.palette, "sage");
});

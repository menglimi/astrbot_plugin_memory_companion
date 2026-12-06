"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");

let playwright = null;
try {
  playwright = require("playwright");
} catch (_) {
  playwright = null;
}

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");

// Real 1x1 solid emerald PNG (68 bytes) & solid coral PNG (68 bytes)
const CUSTOM_PNG_V1 = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
  "base64"
);
const CUSTOM_PNG_V2 = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==",
  "base64"
);

const MIME_BY_EXT = {
  ".html": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".json": "application/json; charset=utf-8",
};

function startMockServer(config) {
  const server = http.createServer((req, res) => {
    const parsed = new URL(req.url || "/", "http://127.0.0.1");
    const pathname = decodeURIComponent(parsed.pathname);

    if (pathname === "/api/plugin/page/bridge-sdk.js") {
      res.writeHead(200, { "Content-Type": "application/javascript; charset=utf-8" });
      res.end("/* stub bridge-sdk */");
      return;
    }

    if (pathname === "/api/plug/astrbot_plugin_memory_companion/page/brand-icon/meta") {
      const delayMs = Number(config.metaDelayMs || 0);
      setTimeout(() => {
        if (!config.custom) {
          res.writeHead(200, { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" });
          res.end(
            JSON.stringify({
              success: true,
              custom: false,
              updated_at: "",
              mime: "",
              size: 0,
              url: "",
            })
          );
          return;
        }
        const buf = config.version === "v2" ? CUSTOM_PNG_V2 : CUSTOM_PNG_V1;
        const ver = config.version === "v2" ? "etag_v2_demo" : "etag_v1_demo";
        const includeData = parsed.searchParams.get("include_data") === "1";
        const payload = {
          success: true,
          custom: true,
          updated_at: config.version === "v2" ? "2026-12-01T12:00:00Z" : "2026-12-01T10:00:00Z",
          mime: "image/png",
          size: buf.length,
          url: `/api/plug/astrbot_plugin_memory_companion/page/brand-icon?v=${ver}`,
        };
        if (includeData) {
          payload.data_url = `data:image/png;base64,${buf.toString("base64")}`;
        }
        res.writeHead(200, { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" });
        res.end(JSON.stringify(payload));
      }, delayMs);
      return;
    }

    if (pathname === "/api/plug/astrbot_plugin_memory_companion/page/brand-icon") {
      if (!config.custom || config.brokenBinary) {
        res.writeHead(404, { "Content-Type": "application/json; charset=utf-8" });
        res.end(JSON.stringify({ success: false, message: "brand_icon_not_set" }));
        return;
      }
      const buf = config.version === "v2" ? CUSTOM_PNG_V2 : CUSTOM_PNG_V1;
      res.writeHead(200, {
        "Content-Type": "image/png",
        "Cache-Control": "private, max-age=0, must-revalidate",
        "X-Content-Type-Options": "nosniff",
      });
      res.end(buf);
      return;
    }

    // Minimal clean stubs for other panel endpoints so legacy.html & people.html produce 0 console errors
    if (pathname.startsWith("/api/plug/astrbot_plugin_memory_companion/page/")) {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      if (pathname.endsWith("/ui-preferences")) {
        res.end(JSON.stringify({ success: true, ui_style: "people", palette: "huangbaiyou", density: "comfortable", custom_css: "" }));
        return;
      }
      if (pathname.endsWith("/people")) {
        res.end(JSON.stringify({ success: true, items: [], total: 0, bots: [] }));
        return;
      }
      if (pathname.endsWith("/ui/csrf")) {
        res.end(JSON.stringify({ success: true, token: "pw_csrf_tok", expires_in: 900 }));
        return;
      }
      res.end(JSON.stringify({ success: true, ok: true, items: [], data: {} }));
      return;
    }

    const rel = pathname.replace(/^\/+/, "");
    const safePath = path.resolve(PANEL_DIR, rel);
    if (!safePath.startsWith(PANEL_DIR) || !fs.existsSync(safePath) || fs.statSync(safePath).isDirectory()) {
      res.writeHead(404);
      res.end("Not Found");
      return;
    }
    const ext = path.extname(safePath).toLowerCase();
    res.writeHead(200, { "Content-Type": MIME_BY_EXT[ext] || "application/octet-stream" });
    fs.createReadStream(safePath).pipe(res);
  });

  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      resolve({ server, baseUrl: `http://127.0.0.1:${addr.port}` });
    });
  });
}

async function installFrameProbe(page, targetSelector) {
  await page.addInitScript((sel) => {
    window.__foucProbe = {
      statesSeen: [],
      emblemSnapshots: [],
      srcMutations: 0,
      frameRemovals: 0,
      defaultGradientSeenWhileLoadingOrCustom: false,
      firstDomContentLoaded: null,
    };
    const recordState = (tag) => {
      const root = document.documentElement;
      const st = root && root.dataset ? root.dataset.mcBrandIcon || "" : "";
      window.__foucProbe.statesSeen.push({ tag, state: st });
    };
    recordState("initScript");

    let targetObserved = false;
    const inspectTarget = (tag) => {
      const el = document.querySelector(sel);
      if (!el) return false;
      const rootState = (document.documentElement.dataset && document.documentElement.dataset.mcBrandIcon) || "";
      const cs = window.getComputedStyle(el);
      const bgImg = cs ? cs.backgroundImage : "";
      if ((rootState === "loading" || rootState === "custom") && bgImg.includes("radial-gradient")) {
        window.__foucProbe.defaultGradientSeenWhileLoadingOrCustom = true;
      }
      const img = el.querySelector("img.mc-brand-img");
      const frame = el.querySelector(".mc-brand-frame");
      window.__foucProbe.emblemSnapshots.push({
        tag,
        rootState,
        bgImg,
        hasCustomClass: el.classList.contains("has-custom-icon"),
        hasImg: Boolean(img),
        imgSrcPrefix: img ? (img.getAttribute("src") || "").slice(0, 26) : "",
        imgComplete: Boolean(img && img.complete && img.naturalWidth > 0),
        frameReady: Boolean(frame && frame.classList.contains("is-ready")),
      });
      if (!targetObserved) {
        targetObserved = true;
        const mutObs = new MutationObserver((records) => {
          for (const rec of records) {
            if (rec.type === "attributes" && rec.attributeName === "src" && rec.target.matches("img.mc-brand-img")) {
              window.__foucProbe.srcMutations += 1;
            }
            if (rec.type === "childList") {
              for (const rem of rec.removedNodes) {
                if (rem && rem.nodeType === 1 && rem.classList && rem.classList.contains("mc-brand-frame")) {
                  window.__foucProbe.frameRemovals += 1;
                }
              }
            }
          }
        });
        mutObs.observe(el, { subtree: true, childList: true, attributes: true, attributeFilter: ["src"] });
      }
      return true;
    };

    const docObs = new MutationObserver(() => {
      if (inspectTarget("firstDomInsert")) {
        docObs.disconnect();
      }
    });
    docObs.observe(document, { childList: true, subtree: true });

    document.addEventListener("DOMContentLoaded", () => {
      recordState("DOMContentLoaded");
      inspectTarget("DOMContentLoaded");
      const el = document.querySelector(sel);
      const img = el && el.querySelector("img.mc-brand-img");
      const frame = el && el.querySelector(".mc-brand-frame");
      window.__foucProbe.firstDomContentLoaded = {
        theme: document.documentElement.dataset.theme || "",
        rootState: document.documentElement.dataset.mcBrandIcon || "",
        bgImg: el ? window.getComputedStyle(el).backgroundImage : "",
        hasCustomClass: Boolean(el && el.classList.contains("has-custom-icon")),
        hasImg: Boolean(img),
        imgSrcPrefix: img ? (img.getAttribute("src") || "").slice(0, 26) : "",
        imgComplete: Boolean(img && img.complete && img.naturalWidth > 0),
        frameReady: Boolean(frame && frame.classList.contains("is-ready")),
      };
    });
  }, targetSelector);
}

test("Real Chromium Zero-FOUC E2E: people.html & legacy.html cold boot -> warm reload -> cross-page -> default reset", async (t) => {
  if (!playwright || !playwright.chromium) {
    t.skip("playwright chromium unavailable");
    return;
  }

  const state = { custom: true, version: "v1", metaDelayMs: 220, brokenBinary: false };
  const { server, baseUrl } = await startMockServer(state);
  let browser = null;

  try {
    browser = await playwright.chromium.launch({ headless: true });
    const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });

    // Skip intro overlay on legacy.html so the rail is directly exposed during test
    await context.addInitScript(() => {
      try {
        sessionStorage.setItem("memory_companion_intro_shown", "1");
      } catch (_) {}
    });

    const page = await context.newPage();
    const pageErrors = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));

    // ---- 1) Cold uncached boot on people.html (meta delayed 220ms) ----
    await installFrameProbe(page, "header.top .brand .heart");
    await page.goto(`${baseUrl}/people.html`, { waitUntil: "domcontentloaded" });

    const coldDcl = await page.evaluate(() => ({
      rootState: document.documentElement.dataset.mcBrandIcon,
      bgImg: window.getComputedStyle(document.querySelector("header.top .brand .heart")).backgroundImage,
      hasCustom: document.querySelector("header.top .brand .heart").classList.contains("has-custom-icon"),
    }));
    assert.equal(coldDcl.rootState, "loading", "冷启动在 /brand-icon/meta 返回前必须保持 loading 占位态");
    assert.equal(coldDcl.bgImg.includes("radial-gradient"), false, "冷启动 loading 态绝不得闪现默认渐变图标");
    assert.equal(coldDcl.hasCustom, false);

    // Wait for async hydrate + offscreen decode + smooth reveal
    await page.waitForFunction(
      () =>
        document.documentElement.dataset.mcBrandIcon === "custom" &&
        Boolean(document.querySelector("header.top .brand .heart .mc-brand-frame.is-ready img.mc-brand-img")),
      null,
      { timeout: 5000 }
    );
    const afterColdCache = await page.evaluate(() => JSON.parse(localStorage.getItem("mc_brand_icon_cache_v1") || "null"));
    assert.ok(afterColdCache && afterColdCache.state === "custom", "冷启动解析后必须写入 localStorage 缓存");
    assert.ok(afterColdCache.dataUrl.startsWith("data:image/png;base64,"), "小图应转为 dataUrl 缓存实现零网络首帧");
    assert.equal(afterColdCache.etag, "etag_v1_demo");

    // ---- 2) Warm reload on people.html (meta still delayed 250ms, SAME etag) ----
    state.metaDelayMs = 250;
    await page.reload({ waitUntil: "domcontentloaded" });

    const warmPeopleDcl = await page.evaluate(() => window.__foucProbe.firstDomContentLoaded);
    assert.equal(warmPeopleDcl.rootState, "custom", "有缓存刷新 people.html 首帧必须直接为 custom");
    assert.equal(warmPeopleDcl.hasCustomClass, true, "首帧徽章必须已带 has-custom-icon");
    assert.equal(warmPeopleDcl.hasImg, true, "首帧必须已同步注入 custom <img>");
    assert.equal(warmPeopleDcl.imgSrcPrefix, "data:image/png;base64,iVBO", "首帧 <img> 必须直用本地缓存 dataUrl");
    assert.equal(warmPeopleDcl.frameReady, true, "有缓存首帧必须瞬时可见（is-ready）");

    // Let background /brand-icon/meta complete and assert ZERO churn + ZERO default gradient flash
    await page.waitForTimeout(420);
    const warmPeopleFinal = await page.evaluate(() => ({
      defaultFlash: window.__foucProbe.defaultGradientSeenWhileLoadingOrCustom,
      srcMutations: window.__foucProbe.srcMutations,
      frameRemovals: window.__foucProbe.frameRemovals,
      hydrated: document.documentElement.dataset.mcBrandIconHydrated,
      imgComplete: document.querySelector("header.top .brand .heart img.mc-brand-img").naturalWidth > 0,
    }));
    assert.equal(warmPeopleFinal.defaultFlash, false, "people.html 全程绝不得闪现默认渐变图标");
    assert.equal(warmPeopleFinal.hydrated, "1", "后台校验应完成");
    assert.equal(warmPeopleFinal.srcMutations, 0, "同 etag 后台复验必须实现 0 次 src 变更");
    assert.equal(warmPeopleFinal.frameRemovals, 0, "同 etag 后台复验必须实现 0 次 frame 卸载");
    assert.equal(warmPeopleFinal.imgComplete, true);

    // ---- 3) Cross-page navigation to legacy.html (shares localStorage cache -> Frame 1 custom!) ----
    const legacyPage = await context.newPage();
    legacyPage.on("pageerror", (err) => pageErrors.push(err.message));
    await installFrameProbe(legacyPage, ".rail-brand .brand-mark");
    await legacyPage.goto(`${baseUrl}/legacy.html`, { waitUntil: "domcontentloaded" });

    const warmLegacyDcl = await legacyPage.evaluate(() => window.__foucProbe.firstDomContentLoaded);
    assert.equal(warmLegacyDcl.rootState, "custom", "从 people.html 跳转 legacy.html 首帧必须直接为 custom");
    assert.equal(warmLegacyDcl.hasCustomClass, true);
    assert.equal(warmLegacyDcl.hasImg, true);
    assert.equal(warmLegacyDcl.imgSrcPrefix, "data:image/png;base64,iVBO");
    assert.equal(warmLegacyDcl.frameReady, true);

    await legacyPage.waitForTimeout(420);
    const warmLegacyFinal = await legacyPage.evaluate(() => ({
      defaultFlash: window.__foucProbe.defaultGradientSeenWhileLoadingOrCustom,
      srcMutations: window.__foucProbe.srcMutations,
      frameRemovals: window.__foucProbe.frameRemovals,
      hydrated: document.documentElement.dataset.mcBrandIconHydrated,
    }));
    assert.equal(warmLegacyFinal.defaultFlash, false, "legacy.html 全程绝不得闪现默认紫方徽章");
    assert.equal(warmLegacyFinal.hydrated, "1");
    assert.equal(warmLegacyFinal.srcMutations, 0, "legacy.html 同 etag 复验必须 0 次 src 变更");
    assert.equal(warmLegacyFinal.frameRemovals, 0, "legacy.html 同 etag 复验必须 0 次 frame 卸载");

    // ---- 4) Cold uncached legacy.html boot -> loading placeholder hides default purple badge ----
    await legacyPage.evaluate(() => localStorage.removeItem("mc_brand_icon_cache_v1"));
    state.metaDelayMs = 350;
    await legacyPage.reload({ waitUntil: "domcontentloaded" });

    const coldLegacyDcl = await legacyPage.evaluate(() => ({
      rootState: window.__foucProbe.firstDomContentLoaded.rootState,
      bgImg: window.__foucProbe.firstDomContentLoaded.bgImg,
      defaultFlash: window.__foucProbe.defaultGradientSeenWhileLoadingOrCustom,
    }));
    assert.equal(coldLegacyDcl.rootState, "loading", "legacy.html 冷启动未返回前应为 loading");
    assert.equal(coldLegacyDcl.bgImg.includes("radial-gradient"), false, "legacy.html 冷启动绝不得闪现默认渐变");
    assert.equal(coldLegacyDcl.defaultFlash, false);

    await legacyPage.waitForFunction(
      () =>
        document.documentElement.dataset.mcBrandIcon === "custom" &&
        Boolean(document.querySelector(".rail-brand .brand-mark .mc-brand-frame.is-ready img.mc-brand-img")),
      null,
      { timeout: 5000 }
    );

    // ---- 4b) Live icon upgrade v1 -> v2 in real Chromium (smooth in-place swap, 0 frame removals, updates cache) ----
    state.version = "v2";
    state.metaDelayMs = 60;
    await legacyPage.reload({ waitUntil: "domcontentloaded" });
    await legacyPage.waitForFunction(() => {
      const img = document.querySelector(".rail-brand .brand-mark img.mc-brand-img");
      return Boolean(img && img.dataset.mcBiVersion === "etag_v2_demo" && img.complete && img.naturalWidth > 0);
    }, null, { timeout: 5000 });
    const v2Check = await legacyPage.evaluate(() => ({
      defaultFlash: window.__foucProbe.defaultGradientSeenWhileLoadingOrCustom,
      frameRemovals: window.__foucProbe.frameRemovals,
      cache: JSON.parse(localStorage.getItem("mc_brand_icon_cache_v1") || "null"),
    }));
    assert.equal(v2Check.defaultFlash, false, "v1->v2 在线热更期间绝不得闪现默认图标");
    assert.equal(v2Check.frameRemovals, 0, "v1->v2 切换必须原位替换 src，不得卸载重插造成空白帧");
    assert.equal(v2Check.cache.etag, "etag_v2_demo");

    // ---- 4c) Light theme cold boot on people.html also suppresses default coral gradient ----
    const lightPage = await context.newPage();
    lightPage.on("pageerror", (err) => pageErrors.push(err.message));
    await lightPage.evaluate(() => {});
    await installFrameProbe(lightPage, "header.top .brand .heart");
    await lightPage.addInitScript(() => {
      try { localStorage.removeItem("mc_brand_icon_cache_v1"); } catch (_) {}
    });
    state.metaDelayMs = 350;
    await lightPage.goto(`${baseUrl}/people.html?theme=light`, { waitUntil: "domcontentloaded" });
    const lightCold = await lightPage.evaluate(() => ({
      theme: window.__foucProbe.firstDomContentLoaded.theme,
      rootState: window.__foucProbe.firstDomContentLoaded.rootState,
      bgImg: window.__foucProbe.firstDomContentLoaded.bgImg,
    }));
    assert.equal(lightCold.theme, "light");
    assert.equal(lightCold.rootState, "loading");
    assert.equal(lightCold.bgImg.includes("radial-gradient"), false, "浅色模式冷启动同样绝不得闪现默认星珠渐变");
    await lightPage.waitForFunction(
      () =>
        document.documentElement.dataset.mcBrandIcon === "custom" &&
        Boolean(document.querySelector("header.top .brand .heart .mc-brand-frame.is-ready img.mc-brand-img")),
      null,
      { timeout: 5000 }
    );
    await lightPage.close();

    // ---- 5) Server switches to default (custom=false) -> cleanly reveals default & caches state="default" ----
    state.custom = false;
    state.metaDelayMs = 40;
    await legacyPage.reload({ waitUntil: "domcontentloaded" });
    await legacyPage.waitForFunction(
      () => document.documentElement.dataset.mcBrandIcon === "default",
      null,
      { timeout: 5000 }
    );
    const defaultCached = await legacyPage.evaluate(() => JSON.parse(localStorage.getItem("mc_brand_icon_cache_v1") || "null"));
    assert.equal(defaultCached.state, "default");

    // Next reload with state="default" cached paints default immediately on Frame 1 (no loading delay)
    state.metaDelayMs = 250;
    await legacyPage.reload({ waitUntil: "domcontentloaded" });
    const cachedDefaultDcl = await legacyPage.evaluate(() => window.__foucProbe.firstDomContentLoaded);
    assert.equal(cachedDefaultDcl.rootState, "default", "默认图标缓存命中时首帧直接呈现 default");
    assert.equal(cachedDefaultDcl.hasImg, false);

    // ---- 6) Corrupt cache + broken image URL resilience -> never leaves a blank box ----
    await legacyPage.evaluate(() => {
      localStorage.setItem(
        "mc_brand_icon_cache_v1",
        JSON.stringify({
          v: 1,
          state: "custom",
          dataUrl: "",
          imageUrl: "/api/plug/astrbot_plugin_memory_companion/page/brand-icon?v=stale404",
          etag: "stale404",
        })
      );
    });
    state.custom = false;
    state.metaDelayMs = 60;
    await legacyPage.reload({ waitUntil: "domcontentloaded" });
    await legacyPage.waitForFunction(
      () =>
        document.documentElement.dataset.mcBrandIcon === "default" &&
        !document.querySelector(".rail-brand .brand-mark .mc-brand-frame"),
      null,
      { timeout: 5000 }
    );

    assert.deepEqual(pageErrors, [], `Chromium 运行期间不得产生未捕获页面错误: ${pageErrors.join("; ")}`);
  } finally {
    if (browser) await browser.close();
    await new Promise((resolve) => server.close(resolve));
  }
});

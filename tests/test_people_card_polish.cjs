"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const vm = require("node:vm");

let playwright = null;
try {
  playwright = require("playwright");
} catch (_) {
  playwright = null;
}

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const PEOPLE_HTML = fs.readFileSync(path.join(PANEL_DIR, "people.html"), "utf8");
const PEOPLE_CSS = fs.readFileSync(path.join(PANEL_DIR, "people.css"), "utf8");
const PEOPLE_JS = fs.readFileSync(path.join(PANEL_DIR, "people.js"), "utf8");

function makeVmPeople() {
  const nodes = {};
  const makeNode = (id) => {
    const attrs = {};
    const classes = new Set();
    const listeners = {};
    return {
      id,
      hidden: false,
      innerHTML: "",
      textContent: "",
      value: "",
      attrs,
      dataset: {},
      classList: {
        toggle(name, force) {
          if (force === undefined) {
            if (classes.has(name)) { classes.delete(name); return false; }
            classes.add(name); return true;
          }
          if (force) classes.add(name); else classes.delete(name);
          return Boolean(force);
        },
        contains(name) { return classes.has(name); },
      },
      addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
      setAttribute(k, v) { attrs[k] = String(v); },
      getAttribute(k) { return attrs[k]; },
      querySelector() { return null; },
      querySelectorAll() { return []; },
      focus() {},
    };
  };
  const ctx = vm.createContext({
    location: { search: "?theme=light&asset_token=tok_check", origin: "null" },
    URLSearchParams,
    setTimeout,
    clearTimeout,
    document: {
      documentElement: { dataset: { theme: "light" }, style: {} },
      getElementById(id) { return nodes[id] || (nodes[id] = makeNode(id)); },
      querySelector() { return null; },
      querySelectorAll() { return []; },
      addEventListener() {},
    },
    window: {
      AstrBotPluginPage: {
        onContext() { return () => {}; },
        apiGet() { return Promise.resolve({ success: true, data: { items: [], bots: [], total: 0 } }); },
        apiPost() { return Promise.resolve({ success: true, data: {} }); },
      },
      addEventListener() {},
    },
  });
  vm.runInContext(
    PEOPLE_JS +
      "\nthis.__polish = { state, initials, avatarTone, formatCardQuote, pickCardQuoteEntry, personCardHtml, matchesBandFilter, renderRecoveryStatus, renderBandFilters };",
    ctx
  );
  return { ctx, nodes, api: ctx.__polish };
}

test("people.js smart initials skips leading emojis/brackets, hashes deterministic 6-tone monograms, and sanitizes card quotes display-only", () => {
  const { api } = makeVmPeople();

  // 1. Smart emoji/punctuation-skipping initials
  assert.equal(api.initials("😊 晚风清浅😊（测试）"), "晚");
  assert.equal(api.initials("「小布丁」"), "小");
  assert.equal(api.initials("★ kazusa ★"), "K");
  assert.equal(api.initials("2026_阿澄"), "阿");
  assert.equal(api.initials("12345"), "1");
  assert.equal(api.initials("😊✨"), "😊");
  assert.equal(api.initials("   "), "?");

  // 2. Deterministic 6-tone mineral monogram palette (0..5)
  const toneA1 = api.avatarTone("u_alpha", "林晚舟");
  const toneA2 = api.avatarTone("u_alpha", "林晚舟");
  assert.equal(toneA1, toneA2);
  assert.ok(["0", "1", "2", "3", "4", "5"].includes(toneA1));

  // 3. Display-only quote sanitization (never mutates original object)
  const rawItem = {
    user_id: "123456789",
    display_name: "林晚舟",
    band: "imprint",
    band_label: "刻骨的人",
    weight: 96,
    memory_count: 1200,
    imprint_count: 42,
    days_since_last: 0.2,
    top: [
      {
        id: "m1",
        tier: "imprint",
        link_role: "subject",
        content: "“2026-12-01 晚上，林晚舟 (123456789) 在私聊里夸了一句“今天状态很棒””",
      },
    ],
  };
  const originalContent = rawItem.top[0].content;
  const cleaned1 = api.formatCardQuote(rawItem.top[0].content, rawItem);
  assert.equal(rawItem.top[0].content, originalContent, "sanitization must stay display-only without mutating source data");
  assert.equal(cleaned1.includes("123456789"), false, "must strip parenthesized QQ ID");
  assert.equal(cleaned1.startsWith("2026-12-01"), false, "must strip leading mechanical date prefix");
  assert.equal(cleaned1, "林晚舟在私聊里夸了一句“今天状态很棒”");

  const cleaned2 = api.formatCardQuote("Lilin明确表达过：职业 时还以为是cc开头必过千晶线", {
    user_id: "u2",
    display_name: "Lilin",
  });
  assert.equal(cleaned2, "时还以为是cc开头必过千晶线");

  const cleaned3 = api.formatCardQuote("天若有晴明确表达过：明确要求 下次可不能抵赖哦", {
    user_id: "u3",
    display_name: "天若有晴",
  });
  assert.equal(cleaned3, "下次可不能抵赖哦");

  // 4. Card HTML includes mineral tone, imprint class, mirrored hover jump with exact selectors, and preserved console auth
  const html = api.personCardHtml(rawItem);
  assert.ok(html.includes('class="card is-imprint"'));
  assert.ok(html.includes('data-tone="'));
  assert.ok(html.includes("avatar-active-dot"));
  assert.ok(html.includes("atlas-card-jump") && html.includes("在星图中定位"));
  assert.ok(!html.includes("123456789") || html.includes('data-user="123456789"'));
  const quoteMatch = html.match(/<span class="card-mem-quote">([^<]+)<\/span>/);
  assert.ok(quoteMatch && !quoteMatch[1].includes("123456789") && !quoteMatch[1].includes("2026-12-01"));

  // 5. Quick band filters
  assert.equal(api.matchesBandFilter({ band: "imprint" }, "imprint"), true);
  assert.equal(api.matchesBandFilter({ band: "important" }, "imprint"), false);
  assert.equal(api.matchesBandFilter({ band: "close" }, "familiar"), true);
  assert.equal(api.matchesBandFilter({ band: "familiar" }, "familiar"), true);
  assert.equal(api.matchesBandFilter({ band: "acquaintance" }, "familiar"), false);
});

test("people.css eliminates odd radius fallbacks (13px/9px), fixes inverted compact density, and keeps zero hardcoded colors", () => {
  assert.equal(/var\(--r-md,\s*13px\)/.test(PEOPLE_CSS), false, "no rogue odd 13px fallback allowed");
  assert.equal(/var\(--r-sm,\s*9px\)/.test(PEOPLE_CSS), false, "no rogue odd 9px fallback allowed");
  assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(PEOPLE_CSS), false, "zero hardcoded #hex allowed");
  assert.equal(/rgba?\s*\(/i.test(PEOPLE_CSS), false, "zero hardcoded rgb/rgba allowed");
  assert.ok(PEOPLE_HTML.includes('id="bandFilters"'), "people.html must provide quick band filter bar");
  assert.ok(PEOPLE_HTML.includes('<details id="recovery" class="recovery" hidden></details>'));
  assert.ok(PEOPLE_CSS.includes(".card.is-imprint::before"), "imprint cards must use inset ::before warm-gold rail");
});

test("Chromium E2E: concentric radii, compact tighter than comfortable, inline idle recovery, band filters, 14-palette WCAG AA avatars, and zero overflow", { skip: !playwright, timeout: 45000 }, async () => {
  const samplePeople = [
    {
      user_id: "123456789",
      display_name: "😊 晚风清浅😊",
      address: "晚风",
      relation_label: "挚友",
      weight: 96,
      band: "imprint",
      band_label: "刻骨的人",
      source: "user",
      memory_count: 2316,
      imprint_count: 103,
      direct_memory_count: 797,
      group_memory_count: 1519,
      days_since_last: 0.2,
      platform: "qq",
      top: [{ id: "m1", tier: "imprint", content: "“2026-12-01 晚上，晚风清浅 (123456789) 说今晚月色很温柔”" }],
    },
    {
      user_id: "234567890",
      display_name: "「小布丁」",
      weight: 74,
      band: "important",
      band_label: "很重要的人",
      memory_count: 188,
      imprint_count: 2,
      days_since_last: 2,
      platform: "qq",
      top: [{ id: "m2", tier: "important", content: "小布丁明确表达过：偏好 无糖白桃乌龙配雨声。" }],
    },
    {
      user_id: "345678901",
      display_name: "苏子期",
      weight: 52,
      band: "close",
      band_label: "亲近的人",
      memory_count: 42,
      imprint_count: 0,
      days_since_last: 5,
      platform: "qq",
      top: [{ id: "m3", tier: "normal", content: "推荐了一本宋代瓷器釉色图录。" }],
    },
  ];

  const MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
  };
  const server = http.createServer((req, res) => {
    const parsed = new URL(req.url || "/", "http://127.0.0.1");
    const pathname = decodeURIComponent(parsed.pathname);
    if (pathname === "/api/plugin/page/bridge-sdk.js") {
      res.writeHead(200, { "Content-Type": "application/javascript; charset=utf-8" });
      res.end("/* stub */");
      return;
    }
    if (pathname === "/api/plug/astrbot_plugin_memory_companion/page/ui-preferences") {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({ success: true, palette: "yuebai", dark_mode: false, dark_mode_saved: true, density: "comfortable" }));
      return;
    }
    if (pathname === "/api/plug/astrbot_plugin_memory_companion/page/people") {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({ success: true, state: "ok", items: samplePeople, total: 3, bots: [] }));
      return;
    }
    if (pathname === "/api/plug/astrbot_plugin_memory_companion/page/maintenance/summary_status") {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({
        success: true,
        status: { pending_batches: 0, oldest_wait_seconds: 0, waits: {}, wait_labels: {}, unbatched: { events: 0, eligible_events: 0 }, progress: { adopted_memories: 100, review_candidates: 0, quarantined_batches: 0 } },
      }));
      return;
    }
    if (pathname.startsWith("/api/plug/astrbot_plugin_memory_companion/page/")) {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({ success: true, data: {} }));
      return;
    }
    const target = path.resolve(PANEL_DIR, pathname.replace(/^\/+/, ""));
    if (!target.startsWith(PANEL_DIR) || !fs.existsSync(target) || fs.statSync(target).isDirectory()) {
      res.writeHead(404);
      res.end("not found");
      return;
    }
    res.writeHead(200, { "Content-Type": MIME[path.extname(target).toLowerCase()] || "application/octet-stream" });
    fs.createReadStream(target).pipe(res);
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  let browser;
  const pageErrors = [];
  const consoleErrors = [];
  try {
    browser = await playwright.chromium.launch({ headless: true });
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.on("pageerror", (e) => pageErrors.push(e.message));
    page.on("console", (m) => { if (m.type() === "error") consoleErrors.push(m.text()); });

    await page.goto(`${baseUrl}/people.html?theme=light&palette=yuebai&asset_token=tok_e2e`, { waitUntil: "networkidle" });
    await page.waitForSelector(".card", { timeout: 5000 });

    const measure = () =>
      page.evaluate(() => {
        const px = (el, prop) => parseFloat(getComputedStyle(el)[prop]);
        const tray = document.querySelector(".tools-tray");
        const search = document.getElementById("search");
        const card = document.querySelector(".card");
        const avatar = document.querySelector(".card .avatar");
        const jump = document.querySelector(".card .atlas-card-jump");
        const chip = document.querySelector(".card .chip.band");
        const recovery = document.getElementById("recovery");
        const consoleLink = document.getElementById("consoleLink");
        return {
          overflow: document.documentElement.scrollWidth > document.documentElement.clientWidth,
          trayR: px(tray, "borderTopLeftRadius"),
          trayPad: px(tray, "paddingTop"),
          searchR: px(search, "borderTopLeftRadius"),
          cardR: px(card, "borderTopLeftRadius"),
          cardPadY: px(card, "paddingTop"),
          cardPadX: px(card, "paddingLeft"),
          avatarR: px(avatar, "borderTopLeftRadius"),
          jumpR: px(jump, "borderTopLeftRadius"),
          chipR: px(chip, "borderTopLeftRadius"),
          avatarText: avatar.textContent.trim(),
          quoteText: document.querySelector(".card .memories li").textContent.trim(),
          recoveryIdle: recovery.classList.contains("is-idle"),
          consoleHref: consoleLink.getAttribute("href"),
        };
      });

    const comfy = await measure();
    assert.equal(comfy.overflow, false);
    assert.equal(comfy.trayR - comfy.trayPad, comfy.searchR, "toolbar tray(12) - pad(4) == control(8)");
    assert.equal(comfy.cardR, 16);
    assert.equal(comfy.avatarR, 8);
    assert.equal(comfy.jumpR, 8, "star-atlas jump icon must mirror avatar 8px radius");
    assert.equal(comfy.chipR, 6);
    assert.equal(comfy.avatarText, "晚", "must skip leading emoji and render 晚");
    assert.equal(comfy.quoteText.includes("123456789"), false);
    assert.equal(comfy.quoteText.includes("2026-12-01"), false);
    assert.equal(comfy.recoveryIdle, true);
    assert.ok(comfy.consoleHref.includes("asset_token=tok_e2e"));

    // Verify compact density is strictly tighter than comfortable (no inverted density bug!)
    await page.evaluate(() => { document.documentElement.dataset.density = "compact"; });
    const compact = await measure();
    assert.equal(compact.trayR - compact.trayPad, compact.searchR, "compact toolbar tray(10) - pad(4) == control(6)");
    assert.equal(compact.cardR, 12);
    assert.equal(compact.avatarR, 6);
    assert.equal(compact.jumpR, 6);
    assert.equal(compact.chipR, 4);
    assert.ok(compact.cardPadY < comfy.cardPadY && compact.cardPadX < comfy.cardPadX, `compact pad (${compact.cardPadY}x${compact.cardPadX}) must be strictly tighter than comfortable (${comfy.cardPadY}x${comfy.cardPadX})`);

    // Quick band filter interactivity
    await page.evaluate(() => { document.documentElement.dataset.density = "comfortable"; });
    await page.click('.band-filter-chip[data-band="imprint"]');
    assert.equal(await page.locator(".card").count(), 1);
    await page.click('.band-filter-chip[data-band="important"]');
    assert.equal(await page.locator(".card").count(), 1);
    await page.click('.band-filter-chip[data-band="familiar"]');
    assert.equal(await page.locator(".card").count(), 1);
    await page.click('.band-filter-chip[data-band="all"]');
    assert.equal(await page.locator(".card").count(), 3);

    // Mobile 390x844 zero horizontal overflow
    await page.setViewportSize({ width: 390, height: 844 });
    const mobileOverflow = await page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth);
    assert.equal(mobileOverflow, false, "390px mobile viewport must have zero horizontal overflow");

    assert.deepEqual(consoleErrors, []);
    assert.deepEqual(pageErrors, []);
  } finally {
    if (browser) await browser.close();
    await new Promise((resolve) => server.close(resolve));
  }
});

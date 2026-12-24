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

test("Chromium E2E: all 10 QA defects & polish regressions (atomic theme switch, 15-palette light WCAG AA, 390px compact density, imprint hover, Ctrl+K density persist, boot hygiene, mobile drawer bar & scroll lock, 1440px 1-row header, drawer/density motion, micro-concentric radii)", { skip: !playwright, timeout: 60000 }, async () => {
  const samplePeople = Array.from({ length: 12 }, (_, idx) => ({
    user_id: String(100000000 + idx),
    display_name: idx === 0 ? "林晚舟" : idx === 1 ? "沈清和" : `旅人${idx + 1}`,
    address: idx === 0 ? "晚舟" : "",
    relation_label: idx === 0 ? "挚友" : "朋友",
    weight: idx === 0 ? 96 : idx === 1 ? 88 : 54 - idx,
    band: idx < 2 ? "imprint" : idx < 5 ? "important" : "close",
    band_label: idx < 2 ? "刻骨的人" : idx < 5 ? "很重要的人" : "亲近的人",
    memory_count: 120 - idx * 5,
    imprint_count: idx < 2 ? 12 : 0,
    direct_memory_count: 60,
    group_memory_count: 40,
    days_since_last: idx * 0.5,
    platform: "qq",
    bot_id: idx % 2 === 0 ? "bot_main" : "bot_secondary_long_name_2026",
    top: [
      {
        id: `m_${idx}`,
        tier: idx < 2 ? "imprint" : "important",
        link_role: idx === 0 ? "fact_subject" : "subject",
        scope: idx === 0 ? "group" : "private",
        group_name: idx === 0 ? "夜航船" : "",
        content: `和第 ${idx + 1} 位朋友在雨夜聊起老唱片与城市微风。`,
      },
    ],
  }));

  const savedPrefs = [];
  const MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
  };
  let peopleDelayMs = 180;
  const server = http.createServer((req, res) => {
    const parsed = new URL(req.url || "/", "http://127.0.0.1");
    const pathname = decodeURIComponent(parsed.pathname);
    if (pathname === "/api/plugin/page/bridge-sdk.js") {
      res.writeHead(200, { "Content-Type": "application/javascript; charset=utf-8" });
      res.end("/* stub */");
      return;
    }
    if (pathname === "/api/plug/astrbot_plugin_memory_companion/page/ui/csrf") {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({ success: true, token: "csrf_polish", expires_in: 900 }));
      return;
    }
    if (pathname === "/api/plug/astrbot_plugin_memory_companion/page/ui-preferences") {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({ success: true, palette: "yuebai", dark_mode: false, dark_mode_saved: true, density: "comfortable" }));
      return;
    }
    if (pathname === "/api/plug/astrbot_plugin_memory_companion/page/ui-preferences/save") {
      let body = "";
      req.on("data", (chunk) => { body += chunk; });
      req.on("end", () => {
        try { savedPrefs.push(JSON.parse(body || "{}")); } catch (_) {}
        res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
        res.end(JSON.stringify({ success: true }));
      });
      return;
    }
    if (pathname === "/api/plug/astrbot_plugin_memory_companion/page/people") {
      setTimeout(() => {
        res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
        res.end(JSON.stringify({
          success: true,
          state: "ok",
          items: samplePeople,
          total: samplePeople.length,
          bots: [
            { bot_id: "bot_main", count: 6, label: "主号 · 晴昼" },
            { bot_id: "bot_secondary_long_name_2026", count: 6, label: "小号 · 超长实例名称测试截断" },
          ],
        }));
      }, peopleDelayMs);
      return;
    }
    if (pathname === "/api/plug/astrbot_plugin_memory_companion/page/person") {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({
        success: true,
        state: "ok",
        user_id: "100000000",
        display_name: "林晚舟",
        platform: "qq",
        profile: { relation_address: "晚舟", relation_label: "挚友", relation_note: "常聊摄影与咖啡" },
        weight: { weight: 96, band: "imprint", band_label: "刻骨的人" },
        total: 2,
        direct_count: 1,
        group_count: 1,
        memories: [
          {
            id: "m_direct",
            tier: "imprint",
            scope: "private",
            link_role: "subject",
            memory_type: "important_event",
            occurred_at: "2026-12-01",
            content: "在雨夜长廊下聊到天亮。",
          },
          {
            id: "m_group",
            tier: "important",
            scope: "group",
            link_role: "fact_subject",
            is_shared_group: true,
            group_name: "夜航船",
            memory_type: "conversation_summary",
            occurred_at: "2026-12-02",
            fact_excerpt: "提到最近换了新的手冲滤杯。",
            content: "完整群聊摘要：大家在夜航船群里讨论手冲咖啡器具，林晚舟提到最近换了新的陶瓷滤杯。",
          },
        ],
      }));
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
    if (pathname === "/api/plug/astrbot_plugin_memory_companion/page/config/schema") {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({ success: true, schema: {} }));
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
  const failed404s = [];

  try {
    browser = await playwright.chromium.launch({ headless: true });
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.on("pageerror", (e) => pageErrors.push(e.message));
    page.on("console", (m) => { if (m.type() === "error") consoleErrors.push(m.text()); });
    page.on("response", (r) => { if (r.status() === 404) failed404s.push(r.url()); });

    await page.addInitScript(() => {
      window.__bootProbe = {};
      document.addEventListener("DOMContentLoaded", () => {
        const lbl = document.getElementById("themeToggleLabel");
        const top = document.querySelector("header.top");
        const asWrap = document.querySelector("#peopleAutoScroll .mc-autoscroll");
        const loading = document.getElementById("loading");
        window.__bootProbe.domReadyThemeLabel = lbl ? lbl.textContent.trim() : "";
        window.__bootProbe.domReadyTopHeight = top ? top.getBoundingClientRect().height : 0;
        window.__bootProbe.loadingVisibleAtBoot = Boolean(loading && !loading.hidden);
        window.__bootProbe.autoScrollHiddenAtBoot = !asWrap || Boolean(asWrap.hidden);
      });
    });

    await page.goto(`${baseUrl}/people.html?theme=light&palette=yuebai&asset_token=tok_qa10`, { waitUntil: "domcontentloaded" });
    // Check while initial /people request is still in-flight (count === 0)
    const inflightBoot = await page.evaluate(() => {
      const asWrap = document.querySelector("#peopleAutoScroll .mc-autoscroll");
      const loading = document.getElementById("loading");
      const iconLink = document.querySelector('link[rel="icon"]');
      return {
        probe: window.__bootProbe,
        autoScrollHidden: !asWrap || Boolean(asWrap.hidden),
        loadingVisible: Boolean(loading && !loading.hidden),
        iconHref: iconLink ? iconLink.getAttribute("href") : "",
      };
    });
    assert.equal(inflightBoot.probe.domReadyThemeLabel, "浅色", "Frame-1 theme toggle label must already read 浅色 in light mode");
    assert.equal(inflightBoot.autoScrollHidden, true, "#peopleAutoScroll must stay hidden while count === 0 during initial boot");
    assert.equal(inflightBoot.iconHref, "./favicon.svg", "people.html must link ./favicon.svg to prevent /favicon.ico 404");

    await page.waitForSelector(".card", { timeout: 5000 });
    peopleDelayMs = 0;

    // P1-1: 1440px 1-row crisp header even after #botFilter appears (0px vertical CLS)
    const headerLayout = await page.evaluate(() => {
      const top = document.querySelector("header.top");
      const brand = document.querySelector(".brand");
      const tools = document.querySelector(".tools");
      const trays = Array.from(document.querySelectorAll(".tools-tray"));
      const botWrap = document.getElementById("botFilterWrap");
      return {
        beforeHeight: window.__bootProbe.domReadyTopHeight,
        afterHeight: top.getBoundingClientRect().height,
        botVisible: Boolean(botWrap && !botWrap.hidden),
        brandTop: brand.getBoundingClientRect().top,
        toolsTop: tools.getBoundingClientRect().top,
        tray0Top: trays[0].getBoundingClientRect().top,
        tray1Top: trays[1].getBoundingClientRect().top,
        overflow: document.documentElement.scrollWidth > document.documentElement.clientWidth,
      };
    });
    assert.equal(headerLayout.botVisible, true, "#botFilter should be visible with 2 bots");
    assert.equal(headerLayout.overflow, false);
    assert.ok(Math.abs(headerLayout.afterHeight - headerLayout.beforeHeight) <= 1.5, `1440px header CLS jump detected: ${headerLayout.beforeHeight} -> ${headerLayout.afterHeight}`);
    assert.ok(Math.abs(headerLayout.tray0Top - headerLayout.tray1Top) <= 2, "both tool trays must sit on 1 crisp row at 1440px");

    // P1-3: Micro-concentric radii (4px on .search-trigger kbd & .card-mem-tag) + .atlas-card-jump idle opacity 0.48
    const microMetrics = await page.evaluate(() => ({
      kbdR: parseFloat(getComputedStyle(document.querySelector(".search-trigger kbd")).borderTopLeftRadius),
      memTagR: parseFloat(getComputedStyle(document.querySelector(".card-mem-tag")).borderTopLeftRadius),
      jumpOpacity: parseFloat(getComputedStyle(document.querySelector(".card .atlas-card-jump")).opacity),
    }));
    assert.equal(microMetrics.kbdR, 4, ".search-trigger kbd must use --mc-radius-micro (4px)");
    assert.equal(microMetrics.memTagR, 4, ".card-mem-tag must use --mc-radius-micro (4px)");
    assert.ok(Math.abs(microMetrics.jumpOpacity - 0.48) < 0.02, `idle desktop .atlas-card-jump opacity should be 0.48, got ${microMetrics.jumpOpacity}`);

    // P0-4: .card.is-imprint:hover border-color must actually change
    const imprintIdleBorder = await page.evaluate(() => getComputedStyle(document.querySelector(".card.is-imprint")).borderTopColor);
    await page.hover(".card.is-imprint");
    await page.waitForTimeout(220);
    const imprintHoverBorder = await page.evaluate(() => getComputedStyle(document.querySelector(".card.is-imprint")).borderTopColor);
    assert.notEqual(imprintHoverBorder, imprintIdleBorder, ".card.is-imprint:hover border-color must not be swallowed by cascade");

    // P1-2: Smooth 200ms drawer + scrim entrance
    await page.click(".card.is-imprint");
    await page.waitForSelector("#drawer.is-open", { timeout: 3000 });
    await page.waitForSelector(".block.danger .actions button.danger", { timeout: 3000 });
    const drawerMotion = await page.evaluate(() => ({
      drawerDur: getComputedStyle(document.getElementById("drawer")).transitionDuration,
      scrimDur: getComputedStyle(document.getElementById("scrim")).transitionDuration,
      drawerOpen: document.getElementById("drawer").classList.contains("is-open"),
      scrimOpen: document.getElementById("scrim").classList.contains("is-open"),
      htmlOverflow: getComputedStyle(document.documentElement).overflow,
    }));
    assert.equal(drawerMotion.drawerOpen, true);
    assert.equal(drawerMotion.scrimOpen, true);
    assert.ok(drawerMotion.drawerDur.includes("0.2s"), `drawer transition should include 0.2s, got ${drawerMotion.drawerDur}`);
    assert.ok(drawerMotion.scrimDur.includes("0.2s"), `scrim transition should include 0.2s, got ${drawerMotion.scrimDur}`);
    assert.equal(drawerMotion.htmlOverflow, "hidden", "html:has(#drawer:not([hidden])) must lock root scroll");

    // P0-2: Light-mode WCAG AA >= 4.5:1 across default light + all 14 traditional palettes
    const palettes = [
      "", "huangbaiyou", "tianpiao", "haitianxia", "yingying", "oubi", "qingming",
      "zipu", "shanlan", "qielan", "tuihong", "congqing", "yuebai", "mocan", "gupiao",
    ];
    const contrastFailures = await page.evaluate((paletteList) => {
      const parseRgba = (str) => {
        const s = String(str || "");
        const m = s.match(/rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*,\s*([\d.]+))?\s*\)/);
        if (m) return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])];
        const srgb = s.match(/color\(\s*srgb\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)(?:\s*\/\s*([\d.]+))?\s*\)/);
        if (srgb) return [Number(srgb[1]) * 255, Number(srgb[2]) * 255, Number(srgb[3]) * 255, srgb[4] === undefined ? 1 : Number(srgb[4])];
        return [0, 0, 0, 0];
      };
      const composite = (fg, bg) => {
        const a = fg[3];
        return [
          fg[0] * a + bg[0] * (1 - a),
          fg[1] * a + bg[1] * (1 - a),
          fg[2] * a + bg[2] * (1 - a),
          1,
        ];
      };
      const effectiveBg = (el) => {
        const layers = [];
        let cur = el;
        while (cur && cur.nodeType === 1) {
          const rgba = parseRgba(getComputedStyle(cur).backgroundColor);
          if (rgba[3] > 0) layers.push(rgba);
          if (rgba[3] >= 0.999) break;
          cur = cur.parentElement;
        }
        let acc = [255, 255, 255, 1];
        for (let i = layers.length - 1; i >= 0; i -= 1) {
          acc = composite(layers[i], acc);
        }
        return acc;
      };
      const lum = ([r, g, b]) => {
        const ch = [r, g, b].map((v) => {
          const c = v / 255;
          return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
        });
        return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2];
      };
      const ratio = (el) => {
        const cs = getComputedStyle(el);
        const fg = parseRgba(cs.color);
        const bg = effectiveBg(el);
        const opacity = parseFloat(cs.opacity || "1");
        const effFg = composite([fg[0], fg[1], fg[2], fg[3] * opacity], bg);
        const l1 = lum(effFg);
        const l2 = lum(bg);
        return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
      };

      const selectors = [
        ".band-filter-chip.is-active",
        ".band-filter-chip.is-active .band-filter-count",
        ".band-filter-chip:not(.is-active) .band-filter-count",
        "#consoleLink",
        ".mem-filter-pill.is-active",
        ".mem-filter-pill.is-active span",
        ".mem-filter-pill:not(.is-active) span",
        ".mem-badge--private",
        ".block.danger h3",
        ".block.danger .actions button.danger",
      ];
      const failures = [];
      const root = document.documentElement;
      root.dataset.theme = "light";
      root.classList.add("mc-theme-switching");
      for (const p of paletteList) {
        if (p) root.dataset.palette = p;
        else delete root.dataset.palette;
        void root.offsetHeight;
        for (const sel of selectors) {
          const node = document.querySelector(sel);
          if (!node) {
            failures.push(`${p || "default"} missing ${sel}`);
            continue;
          }
          const r = ratio(node);
          if (r < 4.5) {
            failures.push(`${p || "default"} ${sel} contrast=${r.toFixed(2)}:1 (< 4.5)`);
          }
        }
      }
      root.dataset.palette = "yuebai";
      root.classList.remove("mc-theme-switching");
      return failures;
    }, palettes);
    assert.deepEqual(contrastFailures, [], `Light-mode WCAG AA failures:\n${contrastFailures.join("\n")}`);

    // P0-1: Atomic theme switch via startViewTransition + .mc-theme-switching fallback
    const themeSwitchProbe = await page.evaluate(async () => {
      let vtCalls = 0;
      let switchingDuringVt = false;
      const origVt = document.startViewTransition;
      document.startViewTransition = function (cb) {
        vtCalls += 1;
        cb();
        switchingDuringVt = document.documentElement.classList.contains("mc-theme-switching");
        return { ready: Promise.resolve(), finished: Promise.resolve() };
      };
      document.getElementById("themeToggle").click();
      await new Promise((r) => setTimeout(r, 30));
      const afterVtTheme = document.documentElement.dataset.theme;
      const cleanedAfterVt = !document.documentElement.classList.contains("mc-theme-switching");

      // Fallback when startViewTransition is unavailable
      document.startViewTransition = undefined;
      document.getElementById("themeToggle").click();
      const switchingImmediateFallback = document.documentElement.classList.contains("mc-theme-switching");
      await new Promise((r) => setTimeout(r, 60));
      const afterFallbackTheme = document.documentElement.dataset.theme;
      const cleanedAfterFallback = !document.documentElement.classList.contains("mc-theme-switching");
      document.startViewTransition = origVt;
      return {
        vtCalls,
        switchingDuringVt,
        afterVtTheme,
        cleanedAfterVt,
        switchingImmediateFallback,
        afterFallbackTheme,
        cleanedAfterFallback,
      };
    });
    assert.equal(themeSwitchProbe.vtCalls, 1, "theme toggle should invoke document.startViewTransition when available");
    assert.equal(themeSwitchProbe.switchingDuringVt, true, "mc-theme-switching must suppress laggy CSS transitions during atomic swap");
    assert.equal(themeSwitchProbe.afterVtTheme, "dark");
    assert.equal(themeSwitchProbe.cleanedAfterVt, true);
    assert.equal(themeSwitchProbe.switchingImmediateFallback, true, "fallback path must engage mc-theme-switching");
    assert.equal(themeSwitchProbe.afterFallbackTheme, "light");
    assert.equal(themeSwitchProbe.cleanedAfterFallback, true);

    // P1-2: Drawer smooth exit hides drawer after transition
    await page.click("#close");
    const closingState = await page.evaluate(() => ({
      stillNotHiddenImmediately: !document.getElementById("drawer").hidden,
      hasOpenClass: document.getElementById("drawer").classList.contains("is-open"),
    }));
    assert.equal(closingState.hasOpenClass, false, "closing drawer must remove .is-open immediately to trigger 200ms exit animation");
    await page.waitForTimeout(280);
    const closedState = await page.evaluate(() => ({
      drawerHidden: document.getElementById("drawer").hidden,
      scrimHidden: document.getElementById("scrim").hidden,
      htmlOverflow: getComputedStyle(document.documentElement).overflow,
    }));
    assert.equal(closedState.drawerHidden, true);
    assert.equal(closedState.scrimHidden, true);
    assert.notEqual(closedState.htmlOverflow, "hidden");

    // P0-5 + P1-2: Ctrl+K inline density toggle persists POST ui-preferences/save and animates glide
    await page.keyboard.press("Control+k");
    await page.waitForSelector("#peopleConfigSearchInput", { timeout: 3000 });
    await page.fill("#peopleConfigSearchInput", "界面密度");
    await page.waitForSelector('[data-inline-control="density"]', { timeout: 3000 });
    const densityGlide = await page.evaluate(() => {
      document.querySelector('[data-inline-control="density"]').click();
      return {
        density: document.documentElement.dataset.density,
        animating: document.documentElement.classList.contains("mc-density-animating"),
        cardTransition: getComputedStyle(document.querySelector(".card")).transitionProperty,
      };
    });
    assert.equal(densityGlide.density, "compact");
    assert.equal(densityGlide.animating, true, "density toggle should activate smooth .mc-density-animating glide");
    assert.ok(densityGlide.cardTransition.includes("padding") && densityGlide.cardTransition.includes("border-radius"));
    await page.waitForTimeout(260);
    await page.keyboard.press("Escape");
    await page.waitForTimeout(220);
    assert.ok(savedPrefs.some((p) => p && p.density === "compact"), `Ctrl+K density toggle must POST ui-preferences/save with density=compact, got ${JSON.stringify(savedPrefs)}`);

    // P0-3 & P0-7: Mobile 390x844 compact density strictly tighter than comfortable + >=36px jump + tap-highlight + sticky drawer bar & scroll lock
    await page.setViewportSize({ width: 390, height: 844 });
    const mobileCompact = await page.evaluate(() => {
      const px = (sel, prop) => parseFloat(getComputedStyle(document.querySelector(sel))[prop]);
      return {
        topPadTop: px(".top", "paddingTop"),
        topPadLeft: px(".top", "paddingLeft"),
        mainPadLeft: px("main", "paddingLeft"),
        cardPadTop: px(".card", "paddingTop"),
        jumpW: document.querySelector(".card .atlas-card-jump").getBoundingClientRect().width,
        jumpH: document.querySelector(".card .atlas-card-jump").getBoundingClientRect().height,
        tapHighlight: getComputedStyle(document.querySelector(".card")).webkitTapHighlightColor,
        overflow: document.documentElement.scrollWidth > document.documentElement.clientWidth,
      };
    });
    await page.evaluate(() => { document.documentElement.dataset.density = "comfortable"; });
    const mobileComfy = await page.evaluate(() => {
      const px = (sel, prop) => parseFloat(getComputedStyle(document.querySelector(sel))[prop]);
      return {
        topPadTop: px(".top", "paddingTop"),
        topPadLeft: px(".top", "paddingLeft"),
        mainPadLeft: px("main", "paddingLeft"),
        cardPadTop: px(".card", "paddingTop"),
      };
    });
    assert.equal(mobileCompact.overflow, false);
    assert.ok(mobileCompact.topPadTop < mobileComfy.topPadTop && mobileCompact.topPadLeft < mobileComfy.topPadLeft, `mobile compact .top (${mobileCompact.topPadTop}x${mobileCompact.topPadLeft}) must be tighter than comfortable (${mobileComfy.topPadTop}x${mobileComfy.topPadLeft})`);
    assert.ok(mobileCompact.mainPadLeft < mobileComfy.mainPadLeft, `mobile compact main paddingLeft (${mobileCompact.mainPadLeft}) must be tighter than comfortable (${mobileComfy.mainPadLeft})`);
    assert.ok(mobileCompact.cardPadTop < mobileComfy.cardPadTop, "mobile compact card padding must be tighter than comfortable");
    assert.ok(mobileCompact.jumpW >= 36 && mobileCompact.jumpH >= 36, `mobile compact .atlas-card-jump must stay >=36px, got ${mobileCompact.jumpW}x${mobileCompact.jumpH}`);
    assert.equal(mobileCompact.tapHighlight, "rgba(0, 0, 0, 0)", ".card must disable mobile blue tap-highlight flash");

    // Mobile drawer scroll preservation & sticky top bar non-overlap
    await page.evaluate(() => window.scrollTo(0, 260));
    const scrollBeforeDrawer = await page.evaluate(() => window.scrollY);
    assert.ok(scrollBeforeDrawer >= 200, `expected mobile page to scroll >= 200, got ${scrollBeforeDrawer}`);
    await page.locator(".card").nth(2).click();
    await page.waitForSelector("#drawer.is-open", { timeout: 3000 });
    await page.waitForSelector("#addressInput", { timeout: 3000 });
    const mobileDrawerCheck = await page.evaluate(() => {
      const drawer = document.getElementById("drawer");
      const closeBtn = document.getElementById("close");
      const beforeCs = getComputedStyle(drawer, "::before");
      drawer.scrollTop = 180;
      const closeRect = closeBtn.getBoundingClientRect();
      return {
        scrollYDuringDrawer: window.scrollY,
        htmlOverflow: getComputedStyle(document.documentElement).overflow,
        bodyOverflow: getComputedStyle(document.body).overflow,
        barPosition: beforeCs.position,
        barHeight: parseFloat(beforeCs.height),
        closeTop: closeRect.top,
        closeBottom: closeRect.bottom,
        closeWidth: closeRect.width,
        closeHeight: closeRect.height,
        drawerOverflowX: drawer.scrollWidth > drawer.clientWidth,
        docOverflowX: document.documentElement.scrollWidth > document.documentElement.clientWidth,
      };
    });
    assert.equal(mobileDrawerCheck.scrollYDuringDrawer, scrollBeforeDrawer, "opening mobile drawer must not jump page scrollY to 0");
    assert.equal(mobileDrawerCheck.htmlOverflow, "hidden", "html must lock scroll when drawer is open");
    assert.notEqual(mobileDrawerCheck.bodyOverflow, "hidden", "body must NOT use body:has(#drawer) overflow:hidden");
    assert.equal(mobileDrawerCheck.barPosition, "sticky", "mobile drawer must provide sticky backdrop header bar");
    assert.ok(mobileDrawerCheck.barHeight >= 52, `sticky drawer bar height should house 44px close button cleanly, got ${mobileDrawerCheck.barHeight}`);
    assert.ok(mobileDrawerCheck.closeTop >= 0 && mobileDrawerCheck.closeBottom <= mobileDrawerCheck.barHeight + 1, "mobile sticky close button must sit cleanly inside the sticky top bar");
    assert.ok(mobileDrawerCheck.closeWidth >= 44 && mobileDrawerCheck.closeHeight >= 44);
    assert.equal(mobileDrawerCheck.drawerOverflowX, false, "mobile drawer must not overflow horizontally");
    assert.equal(mobileDrawerCheck.docOverflowX, false, "mobile document must not overflow horizontally");

    assert.deepEqual(failed404s, [], `Unexpected 404 responses: ${failed404s.join(", ")}`);
    assert.deepEqual(consoleErrors, [], `Unexpected console errors: ${consoleErrors.join(", ")}`);
    assert.deepEqual(pageErrors, [], `Unexpected page errors: ${pageErrors.join(", ")}`);
  } finally {
    if (browser) await browser.close();
    await new Promise((resolve) => server.close(resolve));
  }
});

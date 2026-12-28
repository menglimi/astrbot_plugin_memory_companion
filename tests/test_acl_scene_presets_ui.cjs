"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const PANEL_DIR = path.resolve(__dirname, "..", "pages", "记忆面板");
const aclView = require(path.join(PANEL_DIR, "acl-view.js"));
const ACL_CSS = fs.readFileSync(path.join(PANEL_DIR, "acl.css"), "utf8");

function makeHost() {
  return {
    badge: (text, cls) => `<span class="badge ${cls || ""}">${text}</span>`,
    kpi: (label, val, sub, cls) => `<div class="kpi ${cls || ""}"><b>${label}</b><span>${val}</span><small>${sub}</small></div>`,
    card: (title, sub, body) => `<section class="card"><h3>${title}</h3><p>${sub || ""}</p>${body}</section>`,
    emptyState: (title, sub) => `<div class="empty"><b>${title}</b><span>${sub || ""}</span></div>`,
    fmtInt: (n) => String(Number(n || 0)),
    toast: () => {},
    withBusy: async (_msg, fn) => fn(),
    rerenderLocal: () => {},
    refreshInPlace: async () => {},
    api: {
      aclBatch: async () => ({ ok: true }),
      updateShortTermConfig: async () => ({ ok: true }),
    },
  };
}

function makeFixture(overrides = {}) {
  const base = {
    scope_control: {
      private_capture_enabled: true,
      group_capture_enabled: true,
      private_recall_enabled: true,
      group_recall_enabled: true,
      private_topology_enabled: true,
      group_topology_enabled: true,
    },
    visibility_defaults: {
      enable_acl_rules: true,
      allow_group_public_in_private: true,
      allow_self_timeline_everywhere: true,
      hide_pending_review: true,
    },
    short_term_context: {
      cross_window_recent_continuity_enabled: true,
      cross_window_recent_minutes: 120,
      cross_window_recent_event_limit: 6,
      cross_window_group_to_private_enabled: true,
      cross_window_group_to_group_enabled: true,
      trusted_group_recent_private_mode: "off",
      trusted_group_recent_private_owner_only: true,
      trusted_group_recent_private_redact: true,
      companion_v2_linked: true,
      companion_v2_handles_model_memory: true,
      companion_v2_dedup_enabled: true,
      companion_v2_dedup_strategy: "coverage_negotiated",
    },
    windows: [
      { scope: "group", id: "300001", display_name: "亲友小群", window_category: "group", is_system: false, memory_count: 60 },
      { scope: "group", id: "300002", display_name: "公开交流群", window_category: "group", is_system: false, memory_count: 40 },
      { scope: "private", id: "100001", display_name: "主人", window_category: "private", is_system: false, memory_count: 120 },
    ],
    rules: [],
    policies: [],
    effective_pairs: [
      { owner_scope: "group", owner_id: "300001", reader_scope: "private", reader_id: "100001", effective_allowed: true, effective_state: "implicit_allow" },
      { owner_scope: "group", owner_id: "300002", reader_scope: "private", reader_id: "100001", effective_allowed: true, effective_state: "implicit_allow" },
      { owner_scope: "private", owner_id: "100001", reader_scope: "group", reader_id: "300001", effective_allowed: false, effective_state: "implicit_deny" },
      { owner_scope: "private", owner_id: "100001", reader_scope: "group", reader_id: "300002", effective_allowed: false, effective_state: "implicit_deny" },
      { owner_scope: "group", owner_id: "300001", reader_scope: "group", reader_id: "300002", effective_allowed: true, effective_state: "implicit_allow" },
      { owner_scope: "group", owner_id: "300002", reader_scope: "group", reader_id: "300001", effective_allowed: true, effective_state: "implicit_allow" },
    ],
    diagnostics: { real_pair_stats: {}, redundant_rule_ids: [], open_group_warnings: [] },
  };
  return Object.assign(base, overrides);
}

test("Memory Topology renders 3 one-click scene preset cards, dual-track status pills, dual-plugin role note, and configurable trusted-group guardrails", () => {
  const data = makeFixture();
  aclView.uiState.mode = "window";
  const html = aclView.render(data, makeHost());

  // 3 Scene Preset Cards
  assert.ok(html.includes('data-scene-preset="recommended"'));
  assert.ok(html.includes('data-scene-preset="trusted_circle"'));
  assert.ok(html.includes('data-scene-preset="strict_isolated"'));
  assert.ok(html.includes("推荐：群 → 私单向全通，私 → 群严格隔离"));
  assert.ok(html.includes("亲友小群：选定群长短期双向互通"));
  assert.ok(html.includes("严格全隔离：群聊私聊互不串味"));

  // Dual-Track Status Strip & Dual-Plugin Role Explanation
  assert.ok(html.includes('data-track="long"'));
  assert.ok(html.includes('data-track="short"'));
  assert.ok(html.includes('data-track="plugin"'));
  assert.ok(html.includes("双插件已协同 · 按覆盖度协商去重"));
  assert.ok(html.includes("我会永远陪着你"));
  assert.ok(html.includes("我会牢牢记住你"));

  // Configurable guardrails with clear Chinese labels & risk warnings
  assert.ok(html.includes("信任群承接近期私聊档位"));
  assert.ok(html.includes("仅限主人本人发言时承接近期私聊"));
  assert.ok(html.includes("承接近期私聊时自动脱敏隐私信息"));
  assert.ok(html.includes('id="aclStOwnerRisk"'));
  assert.ok(html.includes('id="aclStRedactRisk"'));
  assert.ok(html.includes("风险提示"));

  // Dynamic gating: when private_companion is NOT installed/linked, hide dual-plugin track & role note (zero ghost UI)
  const standaloneData = makeFixture({
    short_term_context: Object.assign({}, data.short_term_context, { companion_v2_linked: false }),
  });
  const standaloneHtml = aclView.render(standaloneData, makeHost());
  assert.ok(standaloneHtml.includes('class="acl-dual-track-strip is-two-col"'));
  assert.equal(standaloneHtml.includes('data-track="plugin"'), false, "unlinked mode must hide dual-plugin status pill");
  assert.equal(standaloneHtml.includes("acl-dual-role-note"), false, "unlinked mode must hide dual-plugin role note");
  assert.equal(standaloneHtml.includes("我会永远陪着你"), false, "unlinked mode must not surface ghost companion references");

  // Default omitted short_term_context matches _conf_schema.json (g2g=true, minutes=120)
  const omittedStHtml = aclView.render(makeFixture({ short_term_context: {} }), makeHost());
  assert.ok(
    omittedStHtml.includes('id="aclStG2G" data-st-field="cross_window_group_to_group_enabled" checked'),
    "default omitted short_term_context must default cross_window_group_to_group_enabled to true"
  );
  assert.ok(omittedStHtml.includes('value="120"'), "default omitted short_term_context must default minutes to 120");
});

test("buildScenePresetBundle generates accurate long-term + short-term bundles and risk warnings", () => {
  const data = makeFixture();

  // 1. Recommended preset
  const rec = aclView.buildScenePresetBundle("recommended", { data });
  assert.equal(rec.shortTermValues.cross_window_recent_continuity_enabled, true);
  assert.equal(rec.shortTermValues.cross_window_group_to_private_enabled, true);
  assert.equal(rec.shortTermValues.trusted_group_recent_private_mode, "off");
  assert.equal(rec.riskWarnings.length, 0);

  // 2. Trusted circle preset with ownerOnly=false & redact=false -> respects choice + emits Chinese risk warnings
  const circle = aclView.buildScenePresetBundle("trusted_circle", {
    data,
    groupKeys: ["group:300001"],
    privateMode: "recent_turns",
    ownerOnly: false,
    redact: false,
  });
  assert.ok(
    circle.aclPlan.upsert_rules.some(
      (r) => r.owner_scope === "private" && r.reader_scope === "group" && r.reader_id === "300001" && r.effect === "allow"
    ),
    "trusted_circle must allow private -> selected group"
  );
  assert.equal(circle.shortTermValues.trusted_group_recent_private_mode, "recent_turns");
  assert.equal(circle.shortTermValues.trusted_group_recent_private_owner_only, false);
  assert.equal(circle.shortTermValues.trusted_group_recent_private_redact, false);
  assert.equal(circle.riskWarnings.length, 2, "turning off both guardrails must surface both Chinese risk warnings");

  // 3. Strict isolated preset preserves null tri-states and disables short-term continuity
  const strict = aclView.buildScenePresetBundle("strict_isolated", { data });
  assert.equal(strict.shortTermValues.cross_window_recent_continuity_enabled, false);
  assert.equal(strict.shortTermValues.trusted_group_recent_private_mode, "off");
  assert.equal(strict.aclPlan.upsert_policies.length, 2);
  strict.aclPlan.upsert_policies.forEach((p) => {
    assert.equal(p.read_mode, "whitelist");
    assert.equal(p.share_mode, "whitelist");
    assert.equal(p.capture_enabled, null);
    assert.equal(p.recall_enabled, null);
  });
});

test("detectActiveScenePreset accurately detects recommended, trusted_circle, and strict_isolated states", () => {
  const recData = makeFixture();
  assert.equal(aclView.detectActiveScenePreset({ data: recData, part: aclView.partitionWindows(recData.windows, []), effMap: aclView.indexEffectivePairs(recData.effective_pairs), ruleMap: {}, policyMap: {} }), "recommended");

  const trustedData = makeFixture({
    short_term_context: Object.assign({}, makeFixture().short_term_context, { trusted_group_recent_private_mode: "summary_only" }),
    effective_pairs: makeFixture().effective_pairs.map((p) =>
      p.owner_scope === "private" && p.reader_id === "300001"
        ? Object.assign({}, p, { effective_allowed: true, effective_state: "explicit_allow" })
        : p
    ),
  });
  assert.equal(aclView.detectActiveScenePreset({ data: trustedData, part: aclView.partitionWindows(trustedData.windows, []), effMap: aclView.indexEffectivePairs(trustedData.effective_pairs), ruleMap: {}, policyMap: {} }), "trusted_circle");

  const strictData = makeFixture({
    short_term_context: Object.assign({}, makeFixture().short_term_context, {
      cross_window_recent_continuity_enabled: false,
      trusted_group_recent_private_mode: "off",
    }),
    effective_pairs: makeFixture().effective_pairs.map((p) =>
      Object.assign({}, p, { effective_allowed: false, effective_state: "implicit_deny" })
    ),
  });
  assert.equal(aclView.detectActiveScenePreset({ data: strictData, part: aclView.partitionWindows(strictData.windows, []), effMap: aclView.indexEffectivePairs(strictData.effective_pairs), ruleMap: {}, policyMap: {} }), "strict_isolated");
});

test("acl.css scene preset styles enforce zero hex, >=44px touch targets, cinema zero-radius, and focus-visible", () => {
  assert.equal(ACL_CSS.match(/#[0-9a-fA-F]{3,8}\b/g), null, "acl.css must have zero hardcoded hex colors");
  assert.match(ACL_CSS, /\.acl-scene-btn\s*\{[\s\S]*?min-height:\s*44px/i);
  assert.match(ACL_CSS, /\.acl-shortterm-seg-btn\s*\{[\s\S]*?min-height:\s*44px/i);
  assert.match(ACL_CSS, /\.acl-toggle-row\s*\{[\s\S]*?min-height:\s*44px/i);
  assert.match(ACL_CSS, /\.acl-save-st-btn\s*\{[\s\S]*?min-height:\s*44px/i);
  assert.ok(ACL_CSS.includes('html[data-ui-mode="cinema"] .acl-scene-deck'));
  assert.ok(ACL_CSS.includes('html[data-ui-mode="cinema"] .acl-scene-card'));
  assert.ok(ACL_CSS.includes(".acl-scene-btn:focus-visible"));
});

let playwright = null;
try {
  playwright = require("playwright");
} catch (_) {
  playwright = null;
}

test("Real Chromium E2E: scene presets, risk-warning toggles, WCAG AA contrast (light+dark), and 390px mobile >=44px touch targets", async (t) => {
  if (!playwright) {
    t.skip("playwright not installed");
    return;
  }
  const tokensCss = fs.readFileSync(path.join(PANEL_DIR, "theme-tokens.css"), "utf8");
  const appCss = fs.readFileSync(path.join(PANEL_DIR, "app.css"), "utf8");
  const aclViewJs = fs.readFileSync(path.join(PANEL_DIR, "acl-view.js"), "utf8");
  const fixtureJson = JSON.stringify(makeFixture());

  const htmlDoc = `<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover" />
<style>${tokensCss}\n${appCss}\n${ACL_CSS}</style>
</head>
<body style="margin:0;padding:16px;background:var(--bg);color:var(--text);">
<main id="mountRoot" style="max-width:1280px;margin:0 auto;"></main>
<script>${aclViewJs}</script>
<script>
window.__savedShortTerm = [];
window.__aclBatches = [];
window.__fixture = ${fixtureJson};
window.__host = {
  $: (sel, root) => (root || document).querySelector(sel),
  $$: (sel, root) => Array.from((root || document).querySelectorAll(sel)),
  badge: (text, cls) => '<span class="badge ' + (cls || '') + '">' + text + '</span>',
  kpi: (l, v, s, c) => '<div class="kpi ' + (c || '') + '"><b>' + l + '</b><span>' + v + '</span><small>' + s + '</small></div>',
  card: (t, s, b) => '<section class="card"><h3>' + t + '</h3><p>' + (s || '') + '</p>' + b + '</section>',
  emptyState: (t, s) => '<div class="empty"><b>' + t + '</b><span>' + s + '</span></div>',
  fmtInt: (n) => String(Number(n || 0)),
  toast: () => {},
  withBusy: async (_m, fn) => fn(),
  registerCleanup: () => {},
  rerenderLocal: () => {},
  refreshInPlace: async () => {},
  api: {
    aclBatch: async (p) => { window.__aclBatches.push(p); return { summary: { upsert_rules: (p.upsert_rules||[]).length, delete_rules: (p.delete_rule_ids||[]).length, upsert_policies: (p.upsert_policies||[]).length, effective_access_changes: 1 }, affected_pairs: [] }; },
    updateShortTermConfig: async (vals) => { window.__savedShortTerm.push(vals); return { ok: true }; },
  },
};
const root = document.getElementById("mountRoot");
root.innerHTML = window.MemoryAclView.render(window.__fixture, window.__host);
window.MemoryAclView.mount(root, window.__fixture, window.__host);
</script>
</body>
</html>`;

  const browser = await playwright.chromium.launch({ headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.setContent(htmlDoc, { waitUntil: "load" });

    // Open short-term details panel & toggle guardrails OFF -> risk warnings appear + save persists exact choices
    await page.evaluate(() => {
      const det = document.querySelector(".acl-shortterm-details");
      if (det) det.open = true;
    });
    assert.equal(await page.locator("#aclStOwnerRisk").isVisible(), false, "owner risk hidden by default when enabled");
    assert.equal(await page.locator("#aclStRedactRisk").isVisible(), false, "redact risk hidden by default when enabled");

    await page.locator("#aclStOwnerOnly").uncheck();
    await page.locator("#aclStRedact").uncheck();
    assert.equal(await page.locator("#aclStOwnerRisk").isVisible(), true, "owner risk must become visible immediately when unchecked");
    assert.equal(await page.locator("#aclStRedactRisk").isVisible(), true, "redact risk must become visible immediately when unchecked");

    await page.locator('[data-st-mode="recent_turns"]').click();
    await page.locator("#aclShortTermSave").click();
    const saved = await page.evaluate(() => window.__savedShortTerm);
    assert.equal(saved.length, 1);
    assert.equal(saved[0].trusted_group_recent_private_mode, "recent_turns");
    assert.equal(saved[0].trusted_group_recent_private_owner_only, false);
    assert.equal(saved[0].trusted_group_recent_private_redact, false);
    assert.equal(saved[0].cross_window_group_to_group_enabled, true);
    assert.equal(saved[0].cross_window_recent_minutes, 120);

    // Blank #aclStMinutes must NOT coerce to 0; explicit "0" must save 0
    await page.locator("#aclStMinutes").fill("");
    await page.locator("#aclShortTermSave").click();
    await page.locator("#aclStMinutes").fill("0");
    await page.locator("#aclShortTermSave").click();
    const savedAfterBlankAndZero = await page.evaluate(() => window.__savedShortTerm);
    assert.equal(savedAfterBlankAndZero.length, 3);
    assert.equal(
      savedAfterBlankAndZero[1].cross_window_recent_minutes,
      120,
      "blank minutes input must fall back to 120 instead of silently coercing to 0"
    );
    assert.equal(
      savedAfterBlankAndZero[2].cross_window_recent_minutes,
      0,
      "explicit 0 minutes input must save 0 to disable bridge"
    );

    // Measure real WCAG AA contrast in both Light and Dark themes (using Canvas2D to resolve color-mix/oklab accurately)
    // Also verifies atomic theme switch: html.is-theme-switching eliminates 1-frame transition lag immediately!
    const measureContrast = async (theme) => {
      await page.evaluate((th) => {
        const root = document.documentElement;
        root.classList.add("is-theme-switching");
        root.dataset.theme = th;
        void root.offsetHeight;
      }, theme);
      return page.evaluate(() => {
        const cvs = document.createElement("canvas");
        cvs.width = 1;
        cvs.height = 1;
        const ctx = cvs.getContext("2d", { willReadFrequently: true });
        const parseColor = (str) => {
          if (!str || str === "transparent" || str === "rgba(0, 0, 0, 0)") return [0, 0, 0, 0];
          ctx.clearRect(0, 0, 1, 1);
          ctx.fillStyle = str;
          ctx.fillRect(0, 0, 1, 1);
          const d = ctx.getImageData(0, 0, 1, 1).data;
          return [d[0], d[1], d[2], d[3] / 255];
        };
        const blend = (fg, bg) => {
          const a = fg[3];
          return [
            fg[0] * a + bg[0] * (1 - a),
            fg[1] * a + bg[1] * (1 - a),
            fg[2] * a + bg[2] * (1 - a),
            1,
          ];
        };
        const rootBg = parseColor(getComputedStyle(document.body).backgroundColor);
        const effBg = (el) => {
          const stack = [];
          let cur = el;
          while (cur && cur.nodeType === 1) {
            const c = parseColor(getComputedStyle(cur).backgroundColor);
            if (c[3] > 0) stack.push(c);
            cur = cur.parentElement;
          }
          let acc = rootBg[3] > 0 ? [rootBg[0], rootBg[1], rootBg[2], 1] : [255, 255, 255, 1];
          for (let i = stack.length - 1; i >= 0; i--) acc = blend(stack[i], acc);
          return acc;
        };
        const lum = ([r, g, b]) => {
          const lin = [r, g, b].map((v) => {
            const s = v / 255;
            return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
          });
          return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2];
        };
        const ratio = (c1, c2) => {
          const l1 = lum(c1), l2 = lum(c2);
          return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
        };
        const sels = [
          "button.acl-tab.is-active",
          ".acl-scene-header-copy h3",
          ".acl-scene-title-wrap strong",
          ".acl-track-val",
          ".acl-scene-btn.is-active",
          ".acl-scene-btn",
          ".acl-shortterm-seg-btn.is-active",
          "#aclStOwnerRisk",
          "#aclShortTermSave",
        ];
        const out = {};
        for (const sel of sels) {
          const el = document.querySelector(sel);
          if (!el) continue;
          const bg = effBg(el);
          const fg = blend(parseColor(getComputedStyle(el).color), bg);
          out[sel] = {
            ratio: Number(ratio(fg, bg).toFixed(2)),
            fgRaw: getComputedStyle(el).color,
            bgRaw: getComputedStyle(el).backgroundColor,
            fg,
            bg,
          };
        }
        return {
          overflowX: document.documentElement.scrollWidth > document.documentElement.clientWidth,
          contrasts: out,
        };
      });
    };

    const lightAudit = await measureContrast("light");
    const darkAudit = await measureContrast("dark");
    assert.equal(lightAudit.overflowX, false, "1440px light mode must have zero horizontal overflow");
    assert.equal(darkAudit.overflowX, false, "1440px dark mode must have zero horizontal overflow");
    for (const [sel, info] of Object.entries(lightAudit.contrasts)) {
      assert.ok(info.ratio >= 4.5, `Light WCAG AA contrast failed for ${sel}: ${info.ratio}:1 < 4.5:1 (${info.fgRaw} on ${info.bgRaw})`);
    }
    for (const [sel, info] of Object.entries(darkAudit.contrasts)) {
      assert.ok(info.ratio >= 4.5, `Dark WCAG AA contrast failed for ${sel}: ${info.ratio}:1 < 4.5:1 (${info.fgRaw} on ${info.bgRaw})`);
    }

    // Mobile 390x844 touch target & zero overflow check
    await page.setViewportSize({ width: 390, height: 844 });
    const mobileAudit = await page.evaluate(() => {
      const targets = [
        ...document.querySelectorAll(".acl-scene-btn"),
        ...document.querySelectorAll(".acl-shortterm-seg-btn"),
        ...document.querySelectorAll(".acl-toggle-row"),
        document.querySelector("#aclShortTermSave"),
      ].filter(Boolean);
      const minH = Math.min(...targets.map((el) => Math.round(el.getBoundingClientRect().height)));
      return {
        overflowX: document.documentElement.scrollWidth > document.documentElement.clientWidth,
        minHeight: minH,
        count: targets.length,
      };
    });
    assert.equal(mobileAudit.overflowX, false, "390px mobile must have zero horizontal overflow");
    assert.ok(mobileAudit.count >= 10);
    assert.ok(mobileAudit.minHeight >= 44, `390px mobile touch target min height ${mobileAudit.minHeight}px < 44px`);

    // Interactive trusted_circle modal flow -> radio ARIA + risk confirmation visible in Dry-Run preview
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.locator('[data-acl-scene="trusted_circle"]').click();
    await page.waitForSelector("#aclModalOwnerOnly", { timeout: 2000 });
    const modalRadioAudit = await page.evaluate(() => {
      const btns = Array.from(document.querySelectorAll("[data-modal-st-mode]"));
      return btns.map((b) => ({
        mode: b.dataset.modalStMode,
        role: b.getAttribute("role"),
        checked: b.getAttribute("aria-checked"),
      }));
    });
    assert.equal(modalRadioAudit.length, 3);
    assert.ok(modalRadioAudit.every((b) => b.role === "radio"), "modal mode buttons must have role='radio'");
    await page.locator('[data-modal-st-mode="summary_only"]').click();
    const afterRadioClick = await page.evaluate(() =>
      Array.from(document.querySelectorAll("[data-modal-st-mode]")).map((b) => [b.dataset.modalStMode, b.getAttribute("aria-checked")])
    );
    assert.deepEqual(afterRadioClick, [["off", "false"], ["summary_only", "true"], ["recent_turns", "false"]]);
    await page.locator("#aclModalOwnerOnly").uncheck();
    assert.equal(await page.locator("#aclModalOwnerRisk").isVisible(), true, "modal owner risk banner must appear");
    await page.locator('input[name="aclSceneTrustedGrp"]').first().check();
    await page.locator("#aclSceneTrustedNext").click();
    await page.waitForSelector("#aclConfirmSceneApply", { timeout: 2000 });
    const modalText = await page.locator(".acl-modal").innerText();
    assert.ok(modalText.includes("风险确认"), "Dry-Run preview must carry explicit risk confirmation when guardrail is off");

    // Verify mobile >=44px touch targets for #perfSaveBtn (.perf-save-actions .btn.is-primary) & details.perf-advanced > summary
    await page.setViewportSize({ width: 360, height: 800 });
    const narrow360Overflow = await page.evaluate(
      () => document.documentElement.scrollWidth > document.documentElement.clientWidth
    );
    assert.equal(narrow360Overflow, false, "360px mobile must have zero horizontal overflow");
    await page.setViewportSize({ width: 390, height: 844 });
    const perfMobileAudit = await page.evaluate(() => {
      const box = document.createElement("div");
      box.innerHTML =
        '<div class="perf-save-actions"><button class="btn is-primary" id="perfSaveBtn">保存性能调优</button></div>' +
        '<details class="perf-advanced"><summary>高级参数</summary><div>x</div></details>';
      document.body.appendChild(box);
      const saveH = Math.round(document.getElementById("perfSaveBtn").getBoundingClientRect().height);
      const sumH = Math.round(box.querySelector("details.perf-advanced > summary").getBoundingClientRect().height);
      box.remove();
      return { saveH, sumH };
    });
    assert.ok(perfMobileAudit.saveH >= 44, `#perfSaveBtn mobile height ${perfMobileAudit.saveH}px < 44px`);
    assert.ok(perfMobileAudit.sumH >= 44, `details.perf-advanced > summary mobile height ${perfMobileAudit.sumH}px < 44px`);

    assert.deepEqual(errors, [], "Zero uncaught page errors");
  } finally {
    await browser.close();
  }
});

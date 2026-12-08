"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const ATLAS_VIEW_PATH = path.join(PANEL_DIR, "atlas-view.js");
const ATLAS_3D_PATH = path.join(PANEL_DIR, "atlas-3d.js");
const ATLAS_CSS_PATH = path.join(PANEL_DIR, "atlas.css");
const APP_JS_PATH = path.join(PANEL_DIR, "app.js");
const atlasView = require(ATLAS_VIEW_PATH);

test("atlas evidence sanitize: JS isomorphic sanitizeEvidencePreviewText covers protocol tiers & safe prose", () => {
  const fn = atlasView.sanitizeEvidencePreviewText;
  assert.equal(typeof fn, "function");

  const dirty =
    '<pc_history_media records="1" />' +
    "<pc_meta>{\"a\":1}</pc_meta>" +
    "<think>内部推理</think>" +
    "@爱你宝宝(3215751695) 早上好<<PRIVATE_COMPANION_SPLIT>>" +
    "@小花(猫)(12345678) 聊音乐 [引用链上下文] 直接被引用: [图片]；第2层引用: @天若有晴(1832355519) 问好" +
    "<pc_closing/><personality_sync>{}</personality_sync>[[TTSBLOCK:1]]";
  const clean = fn(dirty);
  for (const bad of ["<pc_", "PRIVATE_COMPANION_SPLIT", "3215751695", "12345678", "1832355519", "[引用链上下文]", "TTSBLOCK"]) {
    assert.ok(!clean.includes(bad), `Must strip ${bad}, got: ${clean}`);
  }
  assert.ok(clean.includes("@爱你宝宝 早上好"));
  assert.ok(clean.includes("@小花(猫) 聊音乐"));
  assert.ok(clean.includes("引用：[图片]"));
  assert.ok(clean.includes("更早引用：@天若有晴 问好"));

  // Unwrap dialogue shell tags & preserve user prose mentioning <think>
  const wrapped = "<" + "pc_reply slot=\"1\">第一句</" + "pc_reply><pc_seg>第二句</pc_seg>";
  assert.equal(fn(wrapped), "第一句\n第二句");

  const userProse = "DeepSeek 的 <think> 标签很好用，活动(10000) 和 <3 以及 <<白色相簿2>>";
  assert.equal(fn(userProse), userProse);

  // <pc_tts> fallback
  assert.equal(fn("正常正文<pc_tts>重复语音</pc_tts>"), "正常正文");
  assert.equal(fn("<pc_tts>仅语音正文</pc_tts>"), "仅语音正文");
});

test("atlas defaults: show_hulls defaults false across all 5 layers & localStorage v2 migration works", async () => {
  assert.equal(atlasView.ATLAS_DISPLAY_FACTORY_DEFAULTS.show_hulls, false);
  assert.equal(atlasView.ATLAS_DEFAULTS_SCHEMA_VERSION, 2);

  const html = atlasView.render();
  assert.ok(html.includes('id="atlasHullsBtn" aria-pressed="false"'));
  assert.ok(!html.includes('id="atlasDefShowHulls" checked'));

  // Mock legacy v1 fallback storage (show_hulls: true without _v)
  const mem = new Map();
  const fakeStorage = {
    getItem: (k) => (mem.has(k) ? mem.get(k) : null),
    setItem: (k, v) => mem.set(k, String(v)),
    removeItem: (k) => mem.delete(k),
  };
  fakeStorage.setItem(
    "memory_companion_atlas_defaults",
    JSON.stringify({ dim_mode: "3d", show_hulls: true })
  );
  const migrated = atlasView.loadAtlasDefaultsFallback(fakeStorage);
  assert.equal(migrated.dim_mode, "3d");
  assert.equal(migrated.show_hulls, false, "Legacy v1 fallback show_hulls=true must migrate to false");

  // Re-saving under v2 with show_hulls: true persists permanently
  atlasView.saveAtlasDefaultsFallback({ dim_mode: "3d", show_hulls: true }, fakeStorage);
  const reloaded = atlasView.loadAtlasDefaultsFallback(fakeStorage);
  assert.equal(reloaded.show_hulls, true, "Explicit v2 show_hulls=true must be preserved");

  // 3D engine constructor defaults hullsOn=false
  const mod3d = await import(pathToFileURL(ATLAS_3D_PATH).href);
  const src3d = fs.readFileSync(ATLAS_3D_PATH, "utf8");
  assert.ok(src3d.includes("hullsOn: Boolean(opts.showHulls)"), "atlas-3d.js must default hullsOn to false");
  assert.equal(typeof mod3d.create, "function");

  // CSS & app.js guards
  const cssSrc = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  const appSrc = fs.readFileSync(APP_JS_PATH, "utf8");
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(cssSrc), "atlas.css must contain zero #hex");
  assert.ok(!cssSrc.includes("backdrop-filter:"), "atlas.css must contain zero backdrop-filter:");
  assert.ok(cssSrc.includes(".atlas-ins-quote::before"), ".atlas-ins-quote must use Apple HIG inset ::before bar");
  const quoteRule = cssSrc.match(/\.atlas-ins-quote\s*\{[^}]*\}/);
  assert.ok(quoteRule && !quoteRule[0].includes("border-left:"), ".atlas-ins-quote must not use border-left on rounded box");
  assert.ok(appSrc.includes("sanitizeEvidencePreviewText"), "app.js must apply isomorphic evidence sanitization");
});

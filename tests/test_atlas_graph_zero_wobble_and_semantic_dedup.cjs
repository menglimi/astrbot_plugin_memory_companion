"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const ATLAS_3D_PATH = path.join(PANEL_DIR, "atlas-3d.js");
const ATLAS_HUD_PATH = path.join(PANEL_DIR, "atlas-3d-hud.js");
const ATLAS_VIEW_PATH = path.join(PANEL_DIR, "atlas-view.js");
const ATLAS_CSS_PATH = path.join(PANEL_DIR, "atlas.css");
const NOTICES_PATH = path.join(ROOT, "THIRD_PARTY_NOTICES.md");

function makeMockWebGL2() {
  const noop = () => {};
  const ctx = {
    VERTEX_SHADER: 0x8b31,
    FRAGMENT_SHADER: 0x8b30,
    COMPILE_STATUS: 0x8b81,
    LINK_STATUS: 0x8b82,
    ARRAY_BUFFER: 0x8892,
    STATIC_DRAW: 0x88e4,
    DYNAMIC_DRAW: 0x88e8,
    FLOAT: 0x1406,
    POINTS: 0x0000,
    LINES: 0x0001,
    TRIANGLES: 0x0004,
    TRIANGLE_STRIP: 0x0005,
    BLEND: 0x0be2,
    DEPTH_TEST: 0x0b71,
    LEQUAL: 0x0203,
    SRC_ALPHA: 0x0302,
    ONE: 1,
    ONE_MINUS_SRC_ALPHA: 0x0303,
    COLOR_BUFFER_BIT: 0x4000,
    DEPTH_BUFFER_BIT: 0x0100,
    depthFunc: noop,
    createShader: () => ({}),
    shaderSource: noop,
    compileShader: noop,
    getShaderParameter: () => true,
    getShaderInfoLog: () => "",
    deleteShader: noop,
    createProgram: () => ({}),
    attachShader: noop,
    linkProgram: noop,
    getProgramParameter: () => true,
    getProgramInfoLog: () => "",
    deleteProgram: noop,
    useProgram: noop,
    getUniformLocation: () => ({}),
    getAttribLocation: () => 0,
    uniform1f: noop,
    uniform1fv: noop,
    uniform2f: noop,
    uniform3f: noop,
    uniform3fv: noop,
    uniform4fv: noop,
    uniformMatrix4fv: noop,
    createVertexArray: () => ({}),
    bindVertexArray: noop,
    deleteVertexArray: noop,
    createBuffer: () => ({}),
    bindBuffer: noop,
    bufferData: noop,
    deleteBuffer: noop,
    enableVertexAttribArray: noop,
    vertexAttribPointer: noop,
    vertexAttribDivisor: noop,
    enable: noop,
    disable: noop,
    blendFunc: noop,
    blendFuncSeparate: noop,
    depthMask: noop,
    viewport: noop,
    clearColor: noop,
    clear: noop,
    drawArrays: noop,
    drawArraysInstanced: noop,
    getExtension: () => null,
    isContextLost: () => false,
  };
  return ctx;
}

function makeMockHudCanvas() {
  const strokes = [];
  const texts = [];
  const ctx2d = {
    save: () => {},
    restore: () => {},
    setTransform: () => {},
    clearRect: () => {},
    beginPath: () => {},
    moveTo: (x, y) => { ctx2d._lastMove = [x, y]; },
    lineTo: (x, y) => { ctx2d._lastLine = [x, y]; },
    arc: () => {},
    closePath: () => {},
    fill: () => {},
    stroke: () => {
      if (ctx2d._lastMove && ctx2d._lastLine) {
        strokes.push({
          from: ctx2d._lastMove.slice(),
          to: ctx2d._lastLine.slice(),
          len: Math.hypot(ctx2d._lastLine[0] - ctx2d._lastMove[0], ctx2d._lastLine[1] - ctx2d._lastMove[1]),
        });
      }
      ctx2d._lastMove = null;
      ctx2d._lastLine = null;
    },
    measureText: (t) => ({ width: String(t || "").length * 10 }),
    strokeText: () => {},
    fillText: (t, x, y) => { texts.push({ text: t, x, y }); },
  };
  return {
    width: 1280,
    height: 720,
    getContext: () => ctx2d,
    strokes,
    texts,
    reset() {
      strokes.length = 0;
      texts.length = 0;
    },
  };
}

function makeMockWebGLCanvas() {
  const gl = makeMockWebGL2();
  return {
    width: 1280,
    height: 720,
    style: {},
    addEventListener: () => {},
    removeEventListener: () => {},
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 1280, height: 720 }),
    getContext: (kind) => (kind === "webgl2" ? gl : null),
  };
}

test("Graph mode zero-wobble (serene idle orbit when drift on, 0.0px jitter when paused, 0 ambient leader lines, O(1) spatial grid)", async () => {
  const api3d = (await import(pathToFileURL(ATLAS_3D_PATH).href)).default;
  const hudMod = await import(pathToFileURL(ATLAS_HUD_PATH).href);

  // 1. ScreenLabelGrid O(1) collision rejection
  const grid = new hudMod.ScreenLabelGrid(140, 36);
  const b1 = { x1: 100, y1: 100, x2: 180, y2: 120 };
  const b2 = { x1: 140, y1: 105, x2: 220, y2: 125 };
  const b3 = { x1: 300, y1: 100, x2: 380, y2: 120 };
  assert.equal(grid.collides(b1), false);
  grid.insert(b1);
  assert.equal(grid.collides(b2), true, "overlapping box must be rejected by ScreenLabelGrid");
  assert.equal(grid.collides(b3), false, "disjoint box must pass ScreenLabelGrid");

  // 2. Graph mode engine: zero idle auto-orbit, zero ambient spokes, 0.0px idle label jitter
  const canvas = makeMockWebGLCanvas();
  const hudCanvas = makeMockHudCanvas();
  const eng = api3d.create({
    canvas,
    hudCanvas,
    width: 1280,
    height: 720,
    dpr: 1,
    motionEnabled: true,
    reducedMotion: false,
    tokens: { isLight: false, accent: [180, 210, 250], gold: [240, 200, 110] },
  });
  eng.resize(1280, 720, 1);
  const graphData = {
    nodes: [
      { id: "n1", label: "小茶", node_type: "person", x: 0.0, y: 0.0, z: 0.0, degree: 18, person_weight: 90 },
      { id: "n2", label: "咖啡馆", node_type: "topic", x: 0.01, y: 0.01, z: 0.0, degree: 12, person_weight: 0 },
      { id: "n3", label: "天文台", node_type: "topic", x: 0.55, y: 0.25, z: 0.0, degree: 10, person_weight: 0 },
      { id: "n4", label: "京都之旅", node_type: "topic", x: -0.55, y: -0.25, z: 0.0, degree: 9, person_weight: 0 },
      { id: "n5", label: "小茶", node_type: "topic", x: -0.45, y: 0.35, z: 0.0, degree: 4, person_weight: 0 },
    ],
    edges: [
      { id: "e1", source: "n1", target: "n2", relation_type: "mentions", confidence: 0.9, is_backbone: true },
      { id: "e2", source: "n1", target: "n3", relation_type: "likes", confidence: 0.85, is_backbone: true },
      { id: "e3", source: "n1", target: "n4", relation_type: "plans", confidence: 0.8, is_backbone: true },
    ],
  };
  eng.setGraphData(graphData, null);

  // Settle initial fade frames
  for (let t = 0; t < 30; t += 1) {
    eng.render(1000 + t * 16);
  }
  const orbit0 = eng.getOrbitState();
  const labels0 = eng.getVisibleLabels();
  assert.ok(labels0.length >= 2, "Graph mode should render anchored hub labels");

  // Deduplication: "小茶" appears at most once across ambient labels
  const xiaChaCount = labels0.filter((l) => l.text === "小茶").length;
  assert.equal(xiaChaCount, 1, "Duplicate ambient label '小茶' must be deduplicated");

  // Every ambient Graph label must be strictly anchored directly above its node (0 offset, 0 spokes!)
  for (const lbl of labels0) {
    const off = Math.hypot(lbl.sx - lbl.anchorSx, lbl.sy - lbl.anchorSy);
    assert.ok(off < 0.01, `Ambient graph label ${lbl.text} must have 0 radial push offset, got ${off.toFixed(2)}px`);
  }

  // Drift ON (「暂停漂移」 visible): Graph 3D MUST gently orbit like 语义分布 3D, labels stay anchored (0 spokes)!
  hudCanvas.reset();
  for (let t = 30; t < 120; t += 1) {
    eng.render(1000 + t * 50);
  }
  const orbit1 = eng.getOrbitState();
  const labels1 = eng.getVisibleLabels();
  assert.ok(orbit1.yaw > orbit0.yaw, "Graph 3D with drift enabled MUST orbit (was frozen before the fix)");
  assert.ok(orbit1.yaw - orbit0.yaw < 0.05, `Graph 3D drift must stay serene, got ${(orbit1.yaw - orbit0.yaw).toFixed(4)} rad in 4.5 s`);
  assert.equal(orbit1.pitch, orbit0.pitch, "Idle drift must never bob pitch");
  assert.equal(eng.isIdleOrbiting(), true, "isIdleOrbiting() must be true for settled Graph 3D drift (30fps idle pacing)");
  assert.equal(eng.needsFrame(), 33, "Graph 3D drift must keep a calm 30fps idle cadence");
  assert.ok(labels1.length >= 2);
  for (const lbl of labels1) {
    const off = Math.hypot(lbl.sx - lbl.anchorSx, lbl.sy - lbl.anchorSy);
    assert.ok(off < 0.01, `Drifting graph label ${lbl.text} must stay anchored, got ${off.toFixed(2)}px`);
  }
  assert.equal(hudCanvas.strokes.length, 0, "Graph mode must draw 0 ambient leader lines");

  // Drift PAUSED: yaw exact, zero idle frames, 0.0px label jitter (original zero-wobble contract)
  eng.setMotionEnabled(false);
  for (let t = 120; t < 140; t += 1) eng.render(1000 + t * 50);
  const orbitP = eng.getOrbitState();
  const labelsP = eng.getVisibleLabels();
  for (let t = 140; t < 230; t += 1) eng.render(1000 + t * 50);
  const orbitP2 = eng.getOrbitState();
  const labelsP2 = eng.getVisibleLabels();
  assert.equal(orbitP2.yaw, orbitP.yaw, "Paused Graph 3D yaw must stay exact");
  assert.equal(eng.needsFrame(), 0, "Paused Graph 3D must stop scheduling idle frames (needsFrame === 0)");
  assert.equal(labelsP2.length, labelsP.length);
  for (let i = 0; i < labelsP.length; i += 1) {
    assert.equal(labelsP2[i].sx, labelsP[i].sx, "Paused graph label sx must have 0.0px jitter");
    assert.equal(labelsP2[i].sy, labelsP[i].sy, "Paused graph label sy must have 0.0px jitter");
  }
  assert.equal(hudCanvas.strokes.length, 0, "Graph mode must draw 0 ambient leader lines");

  // Focus + neighbor collision micro-tether must stay strictly <= 28px
  hudCanvas.reset();
  eng.setSelection({ kind: "node", id: "n1" });
  for (let t = 0; t < 30; t += 1) eng.render(10000 + t * 16);
  const focLabels = eng.getVisibleLabels();
  for (const lbl of focLabels) {
    const off = Math.hypot(lbl.sx - lbl.anchorSx, lbl.sy - lbl.anchorSy);
    assert.ok(off <= 28.5, `Focus/neighbor graph tether must stay <= 28px, got ${off.toFixed(2)}px`);
  }
  eng.dispose();
});

test("Boilerplate stripping, global semantic dedup, and deep-zoom focal cluster breadcrumb (3D + 2D)", async () => {
  const api3d = (await import(pathToFileURL(ATLAS_3D_PATH).href)).default;
  const atlasView = require(ATLAS_VIEW_PATH);

  const cases = [
    ["Bot 主动向 小明 发送：今晚吃寿喜烧", "今晚吃寿喜烧", "Bot 主动向"],
    ["Bot 主动联系对方时说：出门记得带伞", "出门记得带伞", "Bot 主动联系"],
    ["Bot 在 2026-08-02 凌晨 01:15 向星野说：周末看天文展", "周末看天文展", "Bot 在 2026"],
    ["用户本轮图片视觉摘要：图片类型：猫咪趴在键盘上", "猫咪趴在键盘上", "图片视觉摘要"],
    ["我在 摄影交流群 群里看到：新镜头评测报告", "新镜头评测报告", "群里看到"],
  ];
  for (const fn of [api3d.cleanDisplayLabel, atlasView.cleanDisplayLabel]) {
    for (const [raw, want, forbid] of cases) {
      const cleaned = fn(raw);
      assert.ok(cleaned.includes(want), `expected "${want}" in "${cleaned}"`);
      assert.ok(!cleaned.includes(forbid), `forbidden boilerplate "${forbid}" leaked in "${cleaned}"`);
    }
  }

  // 3D Vector mode deep zoom: deduped ambient memory labels + focal cluster breadcrumb remains visible!
  const canvas = makeMockWebGLCanvas();
  const hudCanvas = makeMockHudCanvas();
  const eng = api3d.create({
    canvas,
    hudCanvas,
    width: 1280,
    height: 720,
    dpr: 1,
    motionEnabled: true,
    reducedMotion: true,
    tokens: { isLight: false, accent: [180, 210, 250], gold: [240, 200, 110] },
  });
  eng.resize(1280, 720, 1);
  eng.setVectorData({
    count: 3,
    clusters: [{ id: 0, label: "咖啡 · 手冲", cx: 0, cy: 0, cz: 0, count: 3 }],
    columns: {
      id: ["m1", "m2", "m3"],
      x: [0.0, 0.25, -0.25],
      y: [0.0, 0.15, -0.15],
      z: [0.0, 0.0, 0.0],
      c: [0, 0, 0],
      s: [0, 0, 0],
      d: [4, 4, 4],
      w: [95, 92, 88],
      em: [0, 0, 0],
      lbl: [
        "Bot 主动向 小明 发送：手冲耶加雪菲",
        "Bot 主动联系对方时说：手冲耶加雪菲",
        "用户本轮图片视觉摘要：图片类型：猫咖拿铁拉花",
      ],
    },
  }, null, "cluster");
  // Zoom into deep zoom (dist < 1.35)
  eng.flyTo(0, 0, 0, 3.6, { durationMs: 1 });
  eng.render(2000);
  eng.render(2050);
  const deepLabels = eng.getVisibleLabels();
  const bc = deepLabels.find((l) => l.tier === "breadcrumb");
  assert.ok(bc && bc.text.includes("咖啡"), `Deep zoom must keep focal cluster breadcrumb visible, got: ${JSON.stringify(deepLabels)}`);
  const yirgCount = deepLabels.filter((l) => l.text.includes("手冲耶加雪菲")).length;
  assert.equal(yirgCount, 1, "Duplicate semantic memory labels must be deduplicated in 3D deep zoom");
  assert.ok(deepLabels.some((l) => l.text.includes("猫咖拿铁拉花")), "Boilerplate-stripped unique label should appear");
  eng.dispose();

  // Budgets & Notices
  const size3d = fs.statSync(ATLAS_3D_PATH).size;
  assert.ok(size3d < 46080, `atlas-3d.js must stay strictly < 46,080 B, got ${size3d} B`);
  const css = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(css), false, "atlas.css must contain 0 hardcoded #hex colors");
  assert.equal(css.includes("backdrop-filter:"), false, "atlas.css must contain 0 backdrop-filter:");
  const viewSrc = fs.readFileSync(ATLAS_VIEW_PATH, "utf8");
  assert.ok((viewSrc.match(/\blocalStorage\b/g) || []).length <= 1, "atlas-view.js must keep localStorage <= 1");
  const notices = fs.readFileSync(NOTICES_PATH, "utf8");
  assert.ok(notices.includes("Sigma.js") && notices.includes("MIT"), "THIRD_PARTY_NOTICES.md must credit Sigma.js (MIT)");
  assert.ok(notices.includes("d3-force") && notices.includes("ISC"), "THIRD_PARTY_NOTICES.md must credit d3-force (ISC)");
});

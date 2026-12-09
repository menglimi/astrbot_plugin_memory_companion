"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const HULLS_EXPORT_PATH = path.join(PANEL_DIR, "atlas-hulls-export.js");
const ATLAS_VIEW_PATH = path.join(PANEL_DIR, "atlas-view.js");
const ATLAS_3D_PATH = path.join(PANEL_DIR, "atlas-3d.js");
const ATLAS_CSS_PATH = path.join(PANEL_DIR, "atlas.css");
const LEGACY_HTML_PATH = path.join(PANEL_DIR, "legacy.html");

const atlasView = require(ATLAS_VIEW_PATH);

/**
 * Lightweight strict XML 1.0 well-formedness validator (verifies XML decl,
 * illegal control characters, balanced tag stack, and clean attribute syntax).
 */
function assertWellFormedXml(xml, rootTag) {
  assert.equal(typeof xml, "string");
  assert.ok(xml.startsWith('<?xml version="1.0" encoding="UTF-8"?>'), "XML must start with UTF-8 declaration");
  assert.ok(
    !/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F\uFFFE\uFFFF]/.test(xml),
    "XML must not contain illegal XML 1.0 control characters"
  );
  const body = xml.replace(/^<\?xml[^>]*\?>\s*/, "");
  const stack = [];
  const tagRe = /<(\/?)([A-Za-z_][\w:.-]*)((?:\s+[A-Za-z_][\w:.-]*="[^"<]*")*)\s*(\/?)>/g;
  let lastIdx = 0;
  let match;
  let rootSeen = null;

  while ((match = tagRe.exec(body)) !== null) {
    const textBetween = body.slice(lastIdx, match.index);
    assert.ok(!/[<>]/.test(textBetween), `Unescaped angle bracket in XML text node: ${textBetween}`);
    // Ensure every '&' in text node is a valid XML entity reference
    const badAmpText = textBetween.replace(/&(amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);/g, "");
    assert.ok(!badAmpText.includes("&"), `Unescaped ampersand in XML text node: ${textBetween}`);

    const [, isClose, tagName, attrs, isSelfClose] = match;
    const badAmpAttr = attrs.replace(/&(amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);/g, "");
    assert.ok(!badAmpAttr.includes("&"), `Unescaped ampersand in XML attribute: ${attrs}`);

    if (isClose) {
      assert.ok(stack.length > 0, `Unexpected closing tag </${tagName}>`);
      const open = stack.pop();
      assert.equal(open, tagName, `Mismatched XML closing tag </${tagName}> for <${open}>`);
    } else {
      if (!rootSeen) rootSeen = tagName;
      if (!isSelfClose) stack.push(tagName);
    }
    lastIdx = tagRe.lastIndex;
  }
  const trailing = body.slice(lastIdx).trim();
  assert.equal(trailing, "", `Unexpected trailing XML content: ${trailing}`);
  assert.equal(stack.length, 0, `Unclosed XML tags remaining: ${stack.join(", ")}`);
  if (rootTag) assert.equal(rootSeen, rootTag, `Root XML tag must be <${rootTag}>`);
}

function makeMockWebGL2(record) {
  const rec = record || {};
  rec.createdBuffers = 0;
  rec.deletedBuffers = 0;
  rec.createdVaos = 0;
  rec.deletedVaos = 0;
  rec.createdPrograms = 0;
  rec.deletedPrograms = 0;
  rec.blendCalls = [];
  rec.draws = [];
  rec.uniforms = {};
  rec.depthMasks = [];

  const gl = {
    VERTEX_SHADER: 1,
    FRAGMENT_SHADER: 2,
    COMPILE_STATUS: 3,
    LINK_STATUS: 4,
    ARRAY_BUFFER: 5,
    STATIC_DRAW: 6,
    FLOAT: 7,
    BLEND: 8,
    DEPTH_TEST: 9,
    LEQUAL: 10,
    SRC_ALPHA: 11,
    ONE_MINUS_SRC_ALPHA: 12,
    ONE: 13,
    COLOR_BUFFER_BIT: 14,
    DEPTH_BUFFER_BIT: 15,
    POINTS: 0,
    LINES: 1,
    TRIANGLES: 4,
    createShader: () => ({}),
    shaderSource: () => {},
    compileShader: () => {},
    getShaderParameter: () => true,
    getShaderInfoLog: () => "",
    deleteShader: () => {},
    createProgram: () => { rec.createdPrograms += 1; return { id: rec.createdPrograms }; },
    attachShader: () => {},
    linkProgram: () => {},
    getProgramParameter: () => true,
    getProgramInfoLog: () => "",
    deleteProgram: () => { rec.deletedPrograms += 1; },
    getUniformLocation: (prog, name) => ({ prog: prog.id, name }),
    createVertexArray: () => { rec.createdVaos += 1; return {}; },
    bindVertexArray: () => {},
    deleteVertexArray: () => { rec.deletedVaos += 1; },
    createBuffer: () => { rec.createdBuffers += 1; return {}; },
    bindBuffer: () => {},
    bufferData: () => {},
    deleteBuffer: () => { rec.deletedBuffers += 1; },
    enableVertexAttribArray: () => {},
    vertexAttribPointer: () => {},
    viewport: () => {},
    clearColor: () => {},
    clear: () => {},
    enable: () => {},
    depthFunc: () => {},
    depthMask: (v) => { rec.depthMasks.push(v); },
    blendFunc: (src, dst) => { rec.blendCalls.push({ kind: "blendFunc", src, dst }); },
    blendFuncSeparate: (sr, dr, sa, da) => { rec.blendCalls.push({ kind: "blendFuncSeparate", sr, dr, sa, da }); },
    isContextLost: () => false,
    useProgram: () => {},
    uniformMatrix4fv: () => {},
    uniform3fv: () => {},
    uniform1f: (loc, v) => { if (loc && loc.name) rec.uniforms[loc.name] = v; },
    drawArrays: (mode, first, count) => { rec.draws.push({ mode, first, count }); },
    getExtension: () => ({ loseContext: () => {} }),
  };
  return gl;
}

test("computeConvexHull2D, expandHullPolygon & buildSmoothHullPath geometry and degenerate safety", async () => {
  const mod = await import(pathToFileURL(HULLS_EXPORT_PATH).href);

  // 1. Degenerate 0 / 1 / 2 / NaN point inputs never throw
  assert.deepEqual(mod.computeConvexHull2D([]), []);
  assert.deepEqual(mod.computeConvexHull2D([[NaN, 1], null, undefined]), []);
  assert.deepEqual(mod.computeConvexHull2D([[0.2, 0.3]]), [[0.2, 0.3]]);
  assert.deepEqual(mod.computeConvexHull2D([[0.2, 0.3], [0.2, 0.3]]), [[0.2, 0.3]]);
  assert.equal(mod.computeConvexHull2D([[0, 0], [1, 1]]).length, 2);
  assert.deepEqual(mod.expandHullPolygon([], 0.04), []);
  assert.deepEqual(mod.expandHullPolygon([[1, 2]], 0.04), [[1, 2]]);
  assert.deepEqual(mod.buildSmoothHullPath([], 8), []);
  assert.deepEqual(mod.buildSmoothHullPath([[1, 2]], 8), [[1, 2]]);
  assert.deepEqual(mod.buildSmoothHullPath([[0, 0], [1, 1]], 8), [[0, 0], [1, 1]]);

  // 2. Andrew monotone chain discards interior, duplicate, and collinear edge points
  const cloud = [
    [0, 0], [2, 0], [2, 2], [0, 2],       // square corners
    [1, 1], [0.5, 1.2], [1.4, 0.6],       // interior points
    [1, 0], [2, 1], [0, 1],               // collinear midpoints on edges
    [0, 0], [2, 2],                       // duplicates
  ];
  const hull = mod.computeConvexHull2D(cloud);
  assert.equal(hull.length, 4, "Square + interior + collinear points must yield exactly 4 hull vertices");
  // Verify CCW orientation (positive signed area)
  let signed2 = 0;
  for (let i = 0; i < hull.length; i += 1) {
    const a = hull[i];
    const b = hull[(i + 1) % hull.length];
    signed2 += a[0] * b[1] - b[0] * a[1];
  }
  assert.ok(signed2 > 0, "Convex hull vertices must be counter-clockwise");

  // 3. expandHullPolygon expands every vertex radially outward from centroid by exact pad
  const pad = 0.25;
  const expanded = mod.expandHullPolygon(hull, pad);
  assert.equal(expanded.length, 4);
  for (let i = 0; i < hull.length; i += 1) {
    const dBefore = Math.hypot(hull[i][0] - 1, hull[i][1] - 1);
    const dAfter = Math.hypot(expanded[i][0] - 1, expanded[i][1] - 1);
    assert.ok(Math.abs(dAfter - (dBefore + pad)) < 1e-6, `Vertex ${i} must expand outward by ${pad}`);
  }

  // 4. buildSmoothHullPath generates closed smooth Catmull-Rom contour for 3+ vertices
  const tri = [[0, 0], [1.2, 0.1], [0.4, 1.1]];
  const smoothTri = mod.buildSmoothHullPath(tri, 6);
  assert.equal(smoothTri.length, 18, "3 vertices * 6 samples/segment = 18 smooth points");
  assert.ok(smoothTri.every((p) => Number.isFinite(p[0]) && Number.isFinite(p[1])));
  // Passes through original control vertices at segment boundaries
  for (let k = 0; k < tri.length; k += 1) {
    const pt = smoothTri[k * 6];
    assert.ok(Math.hypot(pt[0] - tri[k][0], pt[1] - tri[k][1]) < 1e-6, `Spline must pass cleanly through vertex ${k}`);
  }
  // Exported bridge on atlas-view.js returns matching smooth contour
  assert.deepEqual(atlasView.buildSmoothHullPath(tri, 6), smoothTri);
});

test("drawTerritoryHulls2D enforces subtle Light/Dark alpha bounds, zero shadowBlur, and skips degenerate hulls", async () => {
  const mod = await import(pathToFileURL(HULLS_EXPORT_PATH).href);

  const makeMockCtx = () => {
    const fills = [];
    const strokes = [];
    let shadowBlurSet = 0;
    const ctx = {
      _shadowBlur: 0,
      get shadowBlur() { return this._shadowBlur; },
      set shadowBlur(v) { this._shadowBlur = v; if (v > 0) shadowBlurSet += 1; },
      fillStyle: "",
      strokeStyle: "",
      lineWidth: 1,
      lineJoin: "",
      lineCap: "",
      paths: 0,
      closed: 0,
      moves: 0,
      lines: 0,
      save() {},
      restore() {},
      beginPath() { this.paths += 1; },
      moveTo() { this.moves += 1; },
      lineTo() { this.lines += 1; },
      closePath() { this.closed += 1; },
      fill() { fills.push(this.fillStyle); },
      stroke() { strokes.push({ style: this.strokeStyle, width: this.lineWidth }); },
      getStats: () => ({ fills, strokes, shadowBlurSet }),
    };
    return ctx;
  };
  const parseAlpha = (rgbaStr) => Number((String(rgbaStr).match(/,\s*([0-9.]+)\)\s*$/) || [])[1] || 0);
  const projectFn = (wx, wy) => [400 + wx * 220, 300 + wy * 220];

  const clusters = [
    {
      id: 0,
      cx: 0,
      cy: 0,
      radius: 0.28,
      hull: [[-0.25, -0.2], [0.25, -0.2], [0.28, 0.22], [-0.22, 0.24]],
    },
    {
      // Community without precomputed hull: uses fallback convex hull from points
      id: 1,
      cx: 0.6,
      cy: 0.4,
      points: [[0.45, 0.25], [0.75, 0.28], [0.72, 0.56], [0.55, 0.42], [0.48, 0.52]],
    },
    {
      // Degenerate 2-point hull -> must be skipped
      id: 2,
      hull: [[0, 0], [0.1, 0.1]],
    },
    {
      // Collapsed microscopic hull (< 10px screen span) -> must be skipped
      id: 3,
      hull: [[0, 0], [0.001, 0], [0, 0.001]],
      radius: 0.001,
    },
  ];

  // Dark theme: even with caller trying oversized alpha, strictly clamped fill <= 0.06, stroke <= 0.26
  const darkCtx = makeMockCtx();
  const darkDrawn = mod.drawTerritoryHulls2D(darkCtx, clusters, projectFn, {
    isLight: false,
    fillAlpha: 0.5,
    strokeAlpha: 0.9,
    padWorld: 0.01,
    width: 1000,
    height: 700,
  });
  assert.equal(darkDrawn, 2, "Must draw 2 valid hulls (server hull + fallback convex hull) and skip 2 degenerate ones");
  const darkStats = darkCtx.getStats();
  assert.equal(darkStats.shadowBlurSet, 0, "2D territory hulls must never set shadowBlur > 0");
  assert.equal(darkCtx.closed, 2, "Every drawn hull path must be closed");
  for (const f of darkStats.fills) {
    const a = parseAlpha(f);
    assert.ok(a > 0 && a <= 0.06 + 1e-6, `Dark territory fill alpha must be <= 0.06, got ${a}`);
  }
  for (const s of darkStats.strokes) {
    const a = parseAlpha(s.style);
    assert.ok(a > 0 && a <= 0.26 + 1e-6, `Dark territory stroke alpha must be <= 0.26, got ${a}`);
  }

  // Light theme: strictly clamped fill <= 0.08, stroke <= 0.34
  const lightCtx = makeMockCtx();
  const lightDrawn = atlasView.drawTerritoryHulls2D(lightCtx, clusters, projectFn, {
    isLight: true,
    fillAlpha: 0.8,
    strokeAlpha: 0.9,
    padWorld: 0.01,
  });
  assert.equal(lightDrawn, 2);
  const lightStats = lightCtx.getStats();
  assert.equal(lightStats.shadowBlurSet, 0);
  for (const f of lightStats.fills) {
    const a = parseAlpha(f);
    assert.ok(a > 0 && a <= 0.08 + 1e-6, `Light territory fill alpha must be <= 0.08, got ${a}`);
  }
  for (const s of lightStats.strokes) {
    const a = parseAlpha(s.style);
    assert.ok(a > 0 && a <= 0.34 + 1e-6, `Light territory stroke alpha must be <= 0.34, got ${a}`);
  }
});

test("buildTerritoryRings3D, createTerritoryRingRenderer3D & atlas-3d.js enforce Porter-Duff alpha <= 0.24 and strict GPU dispose()", async () => {
  const mod = await import(pathToFileURL(HULLS_EXPORT_PATH).href);
  const mod3d = await import(pathToFileURL(ATLAS_3D_PATH).href);

  // 1. Shader headers & non-blowout opacity ceiling
  assert.ok(mod.TERRITORY_RING_VERT_SRC.startsWith("#version 300 es\n"));
  assert.ok(mod.TERRITORY_RING_FRAG_SRC.startsWith("#version 300 es\n"));
  assert.ok(mod.TERRITORY_RING_VERT_SRC.includes("0.24"), "3D ring shader must hard-cap opacity <= 0.24");

  // 2. buildTerritoryRings3D typed buffers, Z-plane mapping, and alpha <= 0.22
  const clusters3d = [
    {
      id: 0,
      cx: -0.3,
      cy: 0.1,
      cz: 0.25,
      radius: 0.22,
      hull: [[-0.5, -0.1], [-0.1, -0.1], [-0.1, 0.3], [-0.5, 0.3]],
    },
    {
      id: 1,
      cx: 0.4,
      cy: -0.2,
      cz: -0.15,
      points: [[0.2, -0.4], [0.6, -0.4], [0.5, 0.0]],
    },
    { id: 2, hull: [[0, 0], [0.1, 0.1]] }, // degenerate skipped
  ];
  const built = mod.buildTerritoryRings3D(clusters3d, { alpha: 0.99, samplesPerSegment: 5 });
  assert.ok(built.positions instanceof Float32Array);
  assert.ok(built.colors instanceof Float32Array);
  assert.equal(built.ranges.length, 2);
  assert.equal(built.vertexCount, built.positions.length / 3);
  assert.equal(built.colors.length, built.vertexCount * 4);
  // First ring stays on cz = 0.25 plane
  const r0 = built.ranges[0];
  for (let v = r0.offset; v < r0.offset + r0.count; v += 1) {
    assert.ok(Math.abs(built.positions[v * 3 + 2] - 0.25) < 1e-5, "3D hull ring must lie on cluster cz plane");
  }
  // Every vertex alpha strictly <= 0.22 (0.0000% white blowout)
  for (let v = 0; v < built.vertexCount; v += 1) {
    const a = built.colors[v * 4 + 3];
    assert.ok(a > 0 && a <= 0.22 + 1e-6, `3D ring vertex alpha must be <= 0.22, got ${a}`);
  }

  // 3. Standalone createTerritoryRingRenderer3D with blendFunc-only mock GL
  const recBasic = {};
  const glBasic = makeMockWebGL2(recBasic);
  delete glBasic.blendFuncSeparate; // exercise direct gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA)
  const ren = mod.createTerritoryRingRenderer3D(glBasic);
  const up = ren.update(clusters3d, { isLight: false, samplesPerSegment: 5 });
  assert.equal(up.vertexCount, built.vertexCount);
  const identity = new Float32Array([1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]);
  assert.equal(ren.draw(identity, { opacity: 1 }), true);
  assert.equal(recBasic.draws.length, 1);
  assert.equal(recBasic.draws[0].mode, glBasic.LINES);
  assert.equal(recBasic.draws[0].count, built.vertexCount);
  assert.ok(
    recBasic.blendCalls.length > 0 &&
      recBasic.blendCalls.every((b) => b.src === glBasic.SRC_ALPHA && b.dst === glBasic.ONE_MINUS_SRC_ALPHA),
    "3D territory rings must strictly use non-additive Porter-Duff SRC_ALPHA / ONE_MINUS_SRC_ALPHA"
  );
  ren.dispose();
  ren.dispose(); // idempotent double dispose
  assert.equal(recBasic.deletedBuffers, recBasic.createdBuffers, "All ring VBOs must be deleted on dispose()");
  assert.equal(recBasic.deletedVaos, recBasic.createdVaos, "Ring VAO must be deleted on dispose()");
  assert.equal(recBasic.deletedPrograms, recBasic.createdPrograms, "Ring shader program must be deleted on dispose()");

  // 4. Full atlas-3d.js integration: toggle showHulls ON/OFF, Porter-Duff only, zero GPU leaks
  const rec3d = {};
  const gl3d = makeMockWebGL2(rec3d);
  const canvas3d = {
    width: 0,
    height: 0,
    getContext: (k) => (k === "webgl2" ? gl3d : null),
    addEventListener: () => {},
    removeEventListener: () => {},
  };
  const eng = mod3d.create({
    canvas: canvas3d,
    overlayLabels: { innerHTML: "" },
    width: 960,
    height: 600,
    dpr: 1,
    reducedMotion: false,
    motionEnabled: false,
    showNebula: true,
    showHulls: true,
    hullsModule: mod,
  });
  eng.setVectorData(
    {
      count: 3,
      scope_dict: ["private"],
      emotion_dict: ["none"],
      clusters: [
        {
          id: 0,
          label: "钢琴 · 练习",
          cx: 0,
          cy: 0,
          cz: 0.1,
          radius: 0.25,
          count: 3,
          hull: [[-0.2, -0.2], [0.25, -0.15], [0.05, 0.25]],
        },
      ],
      knn_links: [[0, 1, 0.9]],
      columns: {
        id: ["m0", "m1", "m2"],
        x: [-0.2, 0.25, 0.05],
        y: [-0.2, -0.15, 0.25],
        z: [0.1, 0.1, 0.1],
        s: [0, 0, 0],
        d: [2, 2, 2],
        w: [60, 60, 60],
        c: [0, 0, 0],
        em: [0, 0, 0],
        lbl: ["甲", "乙", "丙"],
      },
    },
    new Uint8Array([1, 1, 1]),
    "cluster"
  );
  eng.render(1000);
  const drawsWithHulls = rec3d.draws.length;
  const lineDrawsWithHulls = rec3d.draws.filter((d) => d.mode === gl3d.LINES).length;
  assert.ok(drawsWithHulls >= 4 && lineDrawsWithHulls >= 1, "With hull present and showHulls=true, 3D engine must render territory ring pass");
  assert.ok(
    rec3d.blendCalls.every((b) => b.kind === "blendFuncSeparate" && b.sr === gl3d.SRC_ALPHA && b.dr === gl3d.ONE_MINUS_SRC_ALPHA && b.sa === gl3d.ONE && b.da === gl3d.ONE_MINUS_SRC_ALPHA),
    "3D engine (observatory default) + territory ring pass must use exact non-additive Porter-Duff blending"
  );

  // Toggle showHulls OFF -> fades to 0 and skips hull ring draw
  eng.setShowHulls(false);
  assert.equal(eng.needsFrame(), 1);
  for (let t = 1020; t <= 1450; t += 20) eng.render(t);
  assert.equal(eng.getOrbitState().hullAlpha, 0);
  assert.equal(eng.getOrbitState().showHulls, false);
  assert.equal(eng.needsFrame(), 0);
  rec3d.draws.length = 0;
  eng.render(1500);
  assert.equal(rec3d.draws.length, drawsWithHulls - 1, "With showHulls=false settled, territory ring pass must be skipped");
  assert.equal(rec3d.draws.filter((d) => d.mode === gl3d.LINES).length, lineDrawsWithHulls - 1, "Turning off showHulls must remove the territory ring LINES pass");

  // Toggle back ON & switch to Light theme
  eng.setShowHulls(true);
  eng.setTokens({ isLight: true, accent: [60, 124, 161], gold: [180, 130, 40], surface: [250, 252, 255], clusterPalette: [[46, 114, 182]] }, "light");
  for (let t = 1520; t <= 1950; t += 20) eng.render(t);
  assert.equal(eng.getOrbitState().hullAlpha, 1);

  eng.dispose();
  assert.equal(rec3d.deletedBuffers, rec3d.createdBuffers, "atlas-3d.js dispose() must clean up all VBOs including hull ring VBOs");
  assert.equal(rec3d.deletedVaos, rec3d.createdVaos, "atlas-3d.js dispose() must clean up all VAOs including hull ring VAO");
  assert.equal(rec3d.deletedPrograms, rec3d.createdPrograms, "atlas-3d.js dispose() must clean up all shader programs including hull ring program");

  // 5. Async lazy-import of ./atlas-hulls-export.js in graph community mode + dispose-before-resolve race safety
  const recLazy = {};
  const glLazy = makeMockWebGL2(recLazy);
  let wokeCount = 0;
  const engLazy = mod3d.create({
    canvas: {
      width: 0, height: 0,
      getContext: (k) => (k === "webgl2" ? glLazy : null),
      addEventListener: () => {}, removeEventListener: () => {},
    },
    overlayLabels: { innerHTML: "" },
    width: 800, height: 500, dpr: 1, reducedMotion: true, motionEnabled: false, showHulls: true,
    onNeedFrame: () => { wokeCount += 1; },
  });
  engLazy.setGraphData(
    {
      nodes: [
        { id: "n1", node_type: "person", label: "甲", x: -0.3, y: -0.2, z: 0.1, community: 0, degree: 2 },
        { id: "n2", node_type: "topic", label: "乙", x: 0.3, y: -0.1, z: 0.1, community: 0, degree: 2 },
        { id: "n3", node_type: "topic", label: "丙", x: 0.0, y: 0.35, z: 0.1, community: 0, degree: 2 },
      ],
      edges: [{ source: "n1", target: "n2" }, { source: "n2", target: "n3" }],
      communities: [{ id: 0, label: "甲 · 乙", count: 3, cx: 0, cy: 0.02, cz: 0.1 }],
    },
    new Set(["n1", "n2", "n3"])
  );
  // Allow dynamic import("./atlas-hulls-export.js") promise microtask to settle
  await new Promise((r) => setTimeout(r, 30));
  recLazy.draws.length = 0;
  engLazy.render(2000);
  const graphDrawsOn = recLazy.draws.length;
  engLazy.setShowHulls(false);
  recLazy.draws.length = 0;
  engLazy.render(2020);
  assert.equal(graphDrawsOn, recLazy.draws.length + 1, "Hull renderer must render 3D community perimeter ring in graph mode");
  assert.ok(wokeCount >= 1);
  engLazy.dispose();
  assert.equal(recLazy.deletedBuffers, recLazy.createdBuffers);
  assert.equal(recLazy.deletedVaos, recLazy.createdVaos);
  assert.equal(recLazy.deletedPrograms, recLazy.createdPrograms);

  // Dispose immediately before lazy import microtask runs -> zero leaked allocations
  const recRace = {};
  const glRace = makeMockWebGL2(recRace);
  const engRace = mod3d.create({
    canvas: {
      width: 0, height: 0,
      getContext: (k) => (k === "webgl2" ? glRace : null),
      addEventListener: () => {}, removeEventListener: () => {},
    },
    overlayLabels: { innerHTML: "" },
    width: 800, height: 500, dpr: 1, reducedMotion: true, motionEnabled: false, showHulls: true,
  });
  engRace.setVectorData(
    {
      count: 3, scope_dict: ["private"], emotion_dict: ["none"],
      clusters: [{ id: 0, cx: 0, cy: 0, cz: 0, count: 3, hull: [[0, 0], [0.4, 0], [0.2, 0.4]] }],
      knn_links: [],
      columns: { id: ["a", "b", "c"], x: [0, 0.4, 0.2], y: [0, 0, 0.4], z: [0, 0, 0], s: [0, 0, 0], d: [2, 2, 2], w: [50, 50, 50], c: [0, 0, 0], em: [0, 0, 0], lbl: ["a", "b", "c"] },
    },
    new Uint8Array([1, 1, 1]),
    "cluster"
  );
  engRace.dispose();
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(recRace.deletedBuffers, recRace.createdBuffers, "Dispose-before-settle must leak zero VBOs");
  assert.equal(recRace.deletedVaos, recRace.createdVaos, "Dispose-before-settle must leak zero VAOs");
  assert.equal(recRace.deletedPrograms, recRace.createdPrograms, "Dispose-before-settle must leak zero shader programs");
});

test("xmlEscape, buildAtlasGexf (GEXF 1.3) & buildAtlasGraphML (GraphML 1.0) handle vector, graph, special chars & empty payloads", async () => {
  const mod = await import(pathToFileURL(HULLS_EXPORT_PATH).href);

  // 1. xmlEscape escaping + invalid XML 1.0 control char stripping
  const rawDirty = 'A & B <tag> "quoted" \'single\' \u0000\u0007\u000B\u001F\uFFFEok\n\tline2';
  const escaped = mod.xmlEscape(rawDirty);
  assert.equal(escaped, "A &amp; B &lt;tag&gt; &quot;quoted&quot; &apos;single&apos; ok\n\tline2");
  assert.ok(!/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F\uFFFE\uFFFF]/.test(escaped));

  // 2. Graph mode payload (with special XML characters and a dangling edge whose target is missing)
  const graphPayload = {
    view_mode: "graph",
    nodes: [
      { id: 'n&1', label: '阿哲 <"手冲&咖啡">', node_type: "person", community: 0, scope: "private", person_weight: 88, degree: 5, x: 0.42, y: -0.18, z: 0.05, created_at: "2026-06-15T10:30:00Z" },
      { id: "n2", label: "钢琴\u0000独奏'练习'", node_type: "topic", community: 0, scope: "group", degree: 3, x: -0.35, y: 0.24, z: -0.1 },
    ],
    edges: [
      { id: "e1", source: 'n&1', target: "n2", relation_type: "talks_about & likes", weight: 2.5 },
      { id: "e_dangling", source: 'n&1', target: "missing_node", relation_type: "orphan", weight: 1 },
    ],
  };

  const gexfGraph = mod.buildAtlasGexf(graphPayload, { date: "2026-06-15" });
  assertWellFormedXml(gexfGraph, "gexf");
  assert.ok(gexfGraph.includes('xmlns="http://gexf.net/1.3"'));
  assert.ok(gexfGraph.includes('xmlns:viz="http://gexf.net/1.3/viz"'));
  assert.ok(gexfGraph.includes('<meta lastmodifieddate="2026-06-15">'));
  assert.ok(gexfGraph.includes('<attributes class="node">'));
  assert.ok(gexfGraph.includes('title="kind"') && gexfGraph.includes('title="cluster"') && gexfGraph.includes('title="scope"') && gexfGraph.includes('title="weight"') && gexfGraph.includes('title="importance"') && gexfGraph.includes('title="created_at"'));
  assert.ok(gexfGraph.includes('<attributes class="edge">') && gexfGraph.includes('title="relation"'));
  assert.ok(gexfGraph.includes('<viz:position x="0.42" y="-0.18" z="0.05"/>'));
  assert.ok(gexfGraph.includes("<viz:color r="));
  assert.ok(gexfGraph.includes('id="n&amp;1"'));
  assert.ok(gexfGraph.includes('label="阿哲 &lt;&quot;手冲&amp;咖啡&quot;&gt;"'));
  assert.ok(gexfGraph.includes('weight="2.5"'));
  assert.ok(!gexfGraph.includes("e_dangling"), "Dangling edges referencing missing nodes must be omitted");

  const graphmlGraph = mod.buildAtlasGraphML(graphPayload);
  assertWellFormedXml(graphmlGraph, "graphml");
  assert.ok(graphmlGraph.includes('xmlns="http://graphml.graphdrawing.org/xmlns"'));
  for (const attr of ["label", "kind", "cluster", "x", "y", "z", "weight", "relation"]) {
    assert.ok(graphmlGraph.includes(`attr.name="${attr}"`), `GraphML must declare <key> for ${attr}`);
  }
  assert.ok(graphmlGraph.includes('<data key="d_label">阿哲 &lt;&quot;手冲&amp;咖啡&quot;&gt;</data>'));
  assert.ok(graphmlGraph.includes('<data key="e_relation">talks_about &amp; likes</data>'));
  assert.ok(!graphmlGraph.includes("e_dangling"));

  // 3. Vector mode (both raw columnar vectorData and atlasView.buildExportGexf(state))
  const vectorState = {
    viewMode: "vector",
    projectionMode: "manifold",
    vectorData: {
      count: 3,
      revision: 7,
      scope_dict: ["private", "group"],
      type_dict: ["fact", "preference"],
      durability_dict: ["ephemeral", "short", "normal", "durable", "pinned"],
      clusters: [{ id: 0, label: "咖啡", cx: 0.1, cy: 0.2, cz: 0 }],
      knn_links: [[0, 1, 0.88], [1, 2, 0.72]],
      columns: {
        id: ["m0", "m1", "m2"],
        x: [0.1, 0.2, -0.5],
        y: [0.2, 0.25, -0.4],
        z: [0.05, -0.05, 0.2],
        s: [0, 1, 0],
        t: [0, 1, 0],
        d: [4, 2, 2],
        w: [92, 60, 40],
        c: [0, 0, 1],
        ts: [1700000000, 1710000000, 1720000000],
        lbl: ["手冲咖啡 <精品>", "拿铁 & 牛奶", "被筛选隐藏"],
      },
    },
    vectorMask: new Uint8Array([1, 1, 0]),
  };

  const gexfVec = atlasView.buildExportGexf(vectorState, { date: "2026-06-15" });
  assertWellFormedXml(gexfVec, "gexf");
  assert.ok(gexfVec.includes('id="m0"') && gexfVec.includes('id="m1"'));
  assert.ok(!gexfVec.includes('id="m2"'), "Masked-out vector stars must be excluded from GEXF export");
  assert.ok(gexfVec.includes('source="m0" target="m1" weight="0.88"'), "Visible semantic kNN edge must be exported");
  assert.ok(!gexfVec.includes('target="m2"'), "kNN edges touching hidden stars must be excluded");

  const graphmlVec = atlasView.buildExportGraphML(vectorState);
  assertWellFormedXml(graphmlVec, "graphml");
  assert.ok(graphmlVec.includes('<node id="m0">') && graphmlVec.includes('<node id="m1">'));
  assert.ok(!graphmlVec.includes('<node id="m2">'));
  assert.ok(graphmlVec.includes('<data key="e_relation">semantic_knn</data>'));

  // Raw columnar vectorData passed directly to buildAtlasGexf/buildAtlasGraphML
  const gexfRaw = mod.buildAtlasGexf(vectorState.vectorData, { mask: vectorState.vectorMask });
  assertWellFormedXml(gexfRaw, "gexf");
  assert.ok(gexfRaw.includes('id="m0"') && !gexfRaw.includes('id="m2"'));

  // 4. Empty / null payload safety
  const gexfEmpty = mod.buildAtlasGexf(null);
  const graphmlEmpty = mod.buildAtlasGraphML({});
  assertWellFormedXml(gexfEmpty, "gexf");
  assertWellFormedXml(graphmlEmpty, "graphml");
  assert.ok(gexfEmpty.includes("<nodes>") && gexfEmpty.includes("<edges>"));
  assert.ok(graphmlEmpty.includes('<graph id="memory_atlas"'));
});

test("HUD markup, size gates, lazy loading, and clean-room security invariants", () => {
  const html = atlasView.render();
  const viewSrc = fs.readFileSync(ATLAS_VIEW_PATH, "utf8");
  const src3d = fs.readFileSync(ATLAS_3D_PATH, "utf8");
  const hullsSrc = fs.readFileSync(HULLS_EXPORT_PATH, "utf8");
  const cssSrc = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  const legacyHtml = fs.readFileSync(LEGACY_HTML_PATH, "utf8");

  // 1. HUD markup contracts
  assert.ok(html.includes('id="atlasHullsBtn"'), "View popover must include #atlasHullsBtn");
  assert.ok(html.includes('id="atlasHullsBtn" aria-pressed="false"') && html.includes("社群疆域"), "#atlasHullsBtn must default aria-pressed=false with label 社群疆域");
  assert.ok(html.includes('id="atlasPcDownloadGexf"') && html.includes("导出图谱 (GEXF)"), "Export modal must include GEXF button");
  assert.ok(html.includes('id="atlasPcDownloadGraphml"') && html.includes("导出图谱 (GraphML)"), "Export modal must include GraphML button");
  assert.ok(!/<script/i.test(html), "render() must never include raw <script> tags");

  // Verify zero ✦ or emoji in newly added HUD controls
  const newBtnMatches = html.match(/<button[^>]+id="(atlasHullsBtn|atlasPcDownloadGexf|atlasPcDownloadGraphml)"[^>]*>[\s\S]*?<\/button>/g) || [];
  assert.equal(newBtnMatches.length, 3);
  for (const snippet of newBtnMatches) {
    assert.ok(!snippet.includes("✦"), `New control must not contain ✦: ${snippet}`);
    assert.ok(!/[\u{1F300}-\u{1FAFF}\u2600-\u27BF]/u.test(snippet), `New control must not contain emoji: ${snippet}`);
  }

  // 2. Wiring in atlas-view.js & atlas-3d.js
  assert.ok(viewSrc.includes("st.showHulls") && viewSrc.includes("st.renderer3d.setShowHulls(st.showHulls)"), "atlas-view.js must wire st.showHulls into 2D & 3D");
  assert.ok(viewSrc.includes("./atlas-hulls-export.js?"), "atlas-view.js must lazy-import ./atlas-hulls-export.js preserving query params");
  assert.ok(src3d.includes("./atlas-hulls-export.js") && src3d.includes("setShowHulls"), "atlas-3d.js must lazy-import ./atlas-hulls-export.js and expose setShowHulls");

  // 3. Hard size invariant: atlas-3d.js STRICTLY < 46,080 bytes (45 KiB)
  const size3d = fs.statSync(ATLAS_3D_PATH).size;
  assert.ok(size3d < 46080, `atlas-3d.js must stay strictly < 46,080 B (45 KiB), got ${size3d} B`);
  assert.ok(size3d < 45500, `atlas-3d.js should stay comfortably under 45,500 B, got ${size3d} B`);

  // 4. Zero additive blending on territory hulls & Porter-Duff enforced for observatory/archival_ivory
  assert.ok(!hullsSrc.includes("gl.SRC_ALPHA, gl.ONE)"), "atlas-hulls-export.js must never use additive gl.ONE blending");
  assert.ok(src3d.includes("gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA"), "atlas-3d.js must enforce Porter-Duff blending on observatory/archival_ivory & hulls");

  // 5. CSS, legacy.html lazy-load, and clean-room guards
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(cssSrc), "atlas.css must contain zero hardcoded #hex colors");
  assert.ok(!cssSrc.includes("backdrop-filter:"), "atlas.css must contain zero backdrop-filter:");
  const rmIdx = cssSrc.lastIndexOf("@media (prefers-reduced-motion: reduce)");
  assert.ok(rmIdx > 0 && cssSrc.trimEnd().endsWith("}"), "@media (prefers-reduced-motion: reduce) must stay at end of atlas.css");

  assert.ok(!legacyHtml.includes("atlas-view.js"));
  assert.ok(!legacyHtml.includes("atlas-3d.js"));
  assert.ok(!legacyHtml.includes("atlas-hulls-export.js"));
  assert.ok(!legacyHtml.includes("atlas.css"));

  for (const [name, content] of [
    ["atlas-hulls-export.js", hullsSrc],
    ["atlas-3d.js", src3d],
  ]) {
    assert.ok(!/\blocalStorage\b/.test(content), `${name} must have zero localStorage calls`);
  }
  const lsMatches = viewSrc.match(/\blocalStorage\b/g) || [];
  assert.ok(lsMatches.length <= 1, `atlas-view.js may only reference localStorage inside resolveSafeLocalStorage (found ${lsMatches.length})`);
  for (const [name, content] of [
    ["atlas-hulls-export.js", hullsSrc],
    ["atlas-3d.js", src3d],
    ["atlas-view.js", viewSrc],
  ]) {
    assert.ok(!/\bwindow\.confirm\s*\(/.test(content), `${name} must have zero window.confirm() calls`);
    assert.ok(!/https?:\/\/[^/\s]*(?:unpkg|jsdelivr|cdnjs|cloudflare)/i.test(content), `${name} must have zero external CDN links`);
  }
  assert.ok(!hullsSrc.includes("✦") && !/[\u{1F300}-\u{1FAFF}\u2600-\u27BF]/u.test(hullsSrc), "atlas-hulls-export.js must have zero ✦ or emoji");
});

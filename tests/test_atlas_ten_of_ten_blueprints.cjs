"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const { pathToFileURL } = require("node:url");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const ATLAS_3D_PATH = path.join(PANEL_DIR, "atlas-3d.js");
const BLOOM_PATH = path.join(PANEL_DIR, "atlas-3d-bloom.js");
const HUD_PATH = path.join(PANEL_DIR, "atlas-3d-hud.js");
const HULLS_PATH = path.join(PANEL_DIR, "atlas-hulls-export.js");
const ATLAS_VIEW_PATH = path.join(PANEL_DIR, "atlas-view.js");
const ATLAS_CSS_PATH = path.join(PANEL_DIR, "atlas.css");
const APP_JS_PATH = path.join(PANEL_DIR, "app.js");
const LEGACY_HTML_PATH = path.join(PANEL_DIR, "legacy.html");
const NOTICES_PATH = path.join(ROOT, "THIRD_PARTY_NOTICES.md");

const atlasView = require(ATLAS_VIEW_PATH);

function polygonArea(pts) {
  if (!Array.isArray(pts) || pts.length < 3) return 0;
  let s = 0;
  for (let i = 0; i < pts.length; i += 1) {
    const a = pts[i];
    const b = pts[(i + 1) % pts.length];
    s += a[0] * b[1] - b[0] * a[1];
  }
  return Math.abs(s) * 0.5;
}

function pointInPolygon(x, y, poly) {
  let inside = false;
  for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {
    const xi = poly[i][0], yi = poly[i][1];
    const xj = poly[j][0], yj = poly[j][1];
    const intersect = ((yi > y) !== (yj > y)) && (x < ((xj - xi) * (y - yi)) / ((yj - yi) || 1e-12) + xi);
    if (intersect) inside = !inside;
  }
  return inside;
}

function makeRichMockWebGL2(opts = {}) {
  const rec = {
    createdBuffers: 0, deletedBuffers: 0,
    createdVaos: 0, deletedVaos: 0,
    createdPrograms: 0, deletedPrograms: 0,
    createdFbos: 0, deletedFbos: 0,
    createdRbos: 0, deletedRbos: 0,
    createdTex: 0, deletedTex: 0,
    blitCalls: 0,
    uTimeValues: [],
    uClusterPhaseCalls: 0,
    viewportCalls: [],
  };
  let lost = false;
  const rendererStr = opts.rendererStr || "ANGLE (NVIDIA GeForce RTX 4080 Direct3D11)";
  const gl = {
    VERTEX_SHADER: 1, FRAGMENT_SHADER: 2, COMPILE_STATUS: 3, LINK_STATUS: 4,
    ARRAY_BUFFER: 5, STATIC_DRAW: 6, FLOAT: 7, BLEND: 8, DEPTH_TEST: 9,
    SRC_ALPHA: 11, ONE_MINUS_SRC_ALPHA: 12, ONE: 13,
    COLOR_BUFFER_BIT: 14, DEPTH_BUFFER_BIT: 15,
    POINTS: 0, LINES: 1, TRIANGLES: 4, TRIANGLE_STRIP: 5,
    FRAMEBUFFER: 36160, READ_FRAMEBUFFER: 36008, DRAW_FRAMEBUFFER: 36009,
    RENDERBUFFER: 36161, COLOR_ATTACHMENT0: 36064, FRAMEBUFFER_COMPLETE: 36053,
    TEXTURE_2D: 3553, TEXTURE0: 33984, TEXTURE1: 33985,
    TEXTURE_MIN_FILTER: 10241, TEXTURE_MAG_FILTER: 10240,
    TEXTURE_WRAP_S: 10242, TEXTURE_WRAP_T: 10243,
    LINEAR: 9729, NEAREST: 9728, CLAMP_TO_EDGE: 33071,
    RGBA: 6408, RGBA8: 32856, RGBA16F: 34842, HALF_FLOAT: 5131, UNSIGNED_BYTE: 5121,
    MAX_SAMPLES: 36183, RENDERER: 7937,
    _setLost: (v) => { lost = !!v; },
    isContextLost: () => lost,
    getParameter: (p) => {
      if (p === 36183) return opts.maxSamples !== undefined ? opts.maxSamples : 4;
      if (p === 37446 || p === 7937) return rendererStr;
      if (p === 37445) return opts.vendorStr || "Google Inc.";
      return 0;
    },
    getExtension: (name) => {
      if (name === "WEBGL_debug_renderer_info") return { UNMASKED_RENDERER_WEBGL: 37446, UNMASKED_VENDOR_WEBGL: 37445 };
      if (name === "EXT_color_buffer_float") return {};
      if (name === "OES_texture_half_float_linear") return {};
      if (name === "WEBGL_lose_context") return { loseContext: () => { lost = true; }, restoreContext: () => { lost = false; } };
      return null;
    },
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
    createFramebuffer: () => { rec.createdFbos += 1; return {}; },
    bindFramebuffer: () => {},
    framebufferTexture2D: () => {},
    framebufferRenderbuffer: () => {},
    checkFramebufferStatus: () => 36053,
    deleteFramebuffer: () => { rec.deletedFbos += 1; },
    createRenderbuffer: () => { rec.createdRbos += 1; return {}; },
    bindRenderbuffer: () => {},
    renderbufferStorageMultisample: () => {},
    deleteRenderbuffer: () => { rec.deletedRbos += 1; },
    blitFramebuffer: () => { rec.blitCalls += 1; },
    createTexture: () => { rec.createdTex += 1; return {}; },
    activeTexture: () => {},
    bindTexture: () => {},
    texParameteri: () => {},
    texImage2D: () => {},
    deleteTexture: () => { rec.deletedTex += 1; },
    enableVertexAttribArray: () => {},
    vertexAttribPointer: () => {},
    vertexAttribDivisor: () => {},
    viewport: (x, y, w, h) => { rec.viewportCalls.push([x, y, w, h]); },
    clearColor: () => {},
    clear: () => {},
    enable: () => {},
    disable: () => {},
    depthMask: () => {},
    blendFunc: () => {},
    blendFuncSeparate: () => {},
    useProgram: () => {},
    uniformMatrix4fv: () => {},
    uniform4fv: () => {},
    uniform3fv: () => {},
    uniform2f: () => {},
    uniform1i: () => {},
    uniform1fv: (loc) => { if (loc && loc.name === "uClusterPhase") rec.uClusterPhaseCalls += 1; },
    uniform1f: (loc, v) => { if (loc && loc.name === "uTime") rec.uTimeValues.push(v); },
    drawArrays: () => {},
    drawArraysInstanced: () => {},
  };
  return { gl, rec };
}

test("Blueprint A: WebGL2 context loss/restore self-healing, software GPU probe, low-FPS step-down, bloom MSAA/4K cap, reduced-motion uTime=0 & rotating 3D IAU rings", async () => {
  const bloomMod = await import(pathToFileURL(BLOOM_PATH).href);
  const hullsMod = await import(pathToFileURL(HULLS_PATH).href);
  const mod3d = await import(pathToFileURL(ATLAS_3D_PATH).href);

  // 1. Software renderer detection
  const swProbe = bloomMod.detectSoftwareRenderer(makeRichMockWebGL2({ rendererStr: "ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (Subzero)), SwiftShader driver)" }).gl);
  assert.equal(swProbe.isSoftware, true, "SwiftShader must be detected as software renderer");
  const llvProbe = bloomMod.detectSoftwareRenderer(makeRichMockWebGL2({ rendererStr: "llvmpipe (LLVM 15.0.7, 256 bits)" }).gl);
  assert.equal(llvProbe.isSoftware, true, "llvmpipe must be detected as software renderer");
  const hwProbe = bloomMod.detectSoftwareRenderer(makeRichMockWebGL2({ rendererStr: "ANGLE (NVIDIA GeForce RTX 4070 Direct3D11)" }).gl);
  assert.equal(hwProbe.isSoftware, false, "Hardware RTX GPU must NOT be flagged as software renderer");

  // 2. Sustained low-FPS adaptive downgrade (high -> balanced -> eco)
  const perfSt = { perfTier: "high", lowFpsStartMs: 0, lowFpsFrames: 0, locked: false };
  // Tab-switch pause (900ms) must be ignored
  assert.equal(atlasView.stepAdaptivePerfTier(perfSt, 900, 1000).downgraded, false);
  // 18 consecutive active frames at 52ms (~19fps) spanning >750ms triggers high -> balanced
  let stepped = false;
  for (let f = 1; f <= 18; f += 1) {
    const res = atlasView.stepAdaptivePerfTier(perfSt, 52, 2000 + f * 52);
    if (res.downgraded) stepped = true;
  }
  assert.equal(stepped, true);
  assert.equal(perfSt.perfTier, "balanced");
  // Next 18 sustained slow frames step balanced -> eco
  stepped = false;
  for (let f = 1; f <= 18; f += 1) {
    const res = atlasView.stepAdaptivePerfTier(perfSt, 55, 5000 + f * 55);
    if (res.downgraded) stepped = true;
  }
  assert.equal(stepped, true);
  assert.equal(perfSt.perfTier, "eco");

  // 3. Bloom shader calibration: tone-maps scene+bloom separately from spaceBg + 8-bit dither + 4K 1920px cap + MSAA resolve
  const compSrc = bloomMod.BLOOM_SHADER_SOURCES.COMPOSITE_FRAG_SRC;
  const bgSrc = bloomMod.BLOOM_SHADER_SOURCES.BACKDROP_FRAG_SRC;
  assert.ok(compSrc.includes("evalSpaceBackdrop") && bgSrc.includes("evalSpaceBackdrop"), "Composite & Backdrop must share identical spaceBg curve");
  assert.ok(compSrc.includes("triBlueDither8") && bgSrc.includes("triBlueDither8"), "Both dark passes must apply 8-bit triangular blue-noise dithering");
  assert.ok(!compSrc.includes("filmicToneMap(hdr)") && compSrc.includes("filmicToneMap((scene + bloom"), "Tone-mapping must NOT crush dark spaceBg");

  const { gl: gl4k, rec: rec4k } = makeRichMockWebGL2({ maxSamples: 4 });
  const bloom4k = bloomMod.createDualKawaseBloom(gl4k);
  bloom4k.resize(3840, 2160);
  const dims4k = bloom4k.getChainDims();
  assert.equal(dims4k.chainW, 1920, "4K Bloom chain width must cap at 1920px");
  assert.equal(dims4k.chainH, 1080, "4K Bloom chain height must preserve aspect ratio at 1080px");
  assert.equal(bloom4k.isMsaaActive(), true, "Bloom FBO must activate MSAA renderbuffer when WebGL2 supports MAX_SAMPLES >= 2");
  bloom4k.beginScene();
  bloom4k.endAndComposite(new Float32Array([0.04, 0.06, 0.10]), new Float32Array([0.02, 0.03, 0.05]), 0.24);
  assert.equal(rec4k.blitCalls, 1, "Bloom endAndComposite must resolve MSAA renderbuffer via blitFramebuffer");
  bloom4k.dispose();
  assert.equal(rec4k.deletedFbos, rec4k.createdFbos, "All FBOs (including MSAA) must be deleted on dispose()");
  assert.equal(rec4k.deletedRbos, rec4k.createdRbos, "All MSAA renderbuffers must be deleted on dispose()");
  assert.equal(rec4k.deletedTex, rec4k.createdTex, "All textures must be deleted on dispose()");

  // 4. WebGL2 context loss/restore self-healing + camera pose preservation (< 0.01 rad) + timeout fallback
  const { gl: glCtx, rec: recCtx } = makeRichMockWebGL2();
  const listeners = new Map();
  const mockCanvas = {
    width: 0, height: 0,
    getContext: (k) => (k === "webgl2" ? glCtx : null),
    addEventListener: (ev, fn) => listeners.set(ev, fn),
    removeEventListener: (ev) => listeners.delete(ev),
  };
  let lostFallbackCalls = 0;
  let restoredPose = null;
  const eng = mod3d.create({
    canvas: mockCanvas,
    overlayLabels: { innerHTML: "" },
    width: 960, height: 600, dpr: 1,
    reducedMotion: false, motionEnabled: false,
    hullsModule: hullsMod,
    contextRestoreTimeoutMs: 120,
    onContextLost: () => { lostFallbackCalls += 1; },
    onContextRestored: (pose) => { restoredPose = pose; },
  });
  eng.setVectorData({
    count: 4, scope_dict: ["private"], emotion_dict: ["none"],
    clusters: [{ id: 0, label: "星海", cx: 0, cy: 0, cz: 0, radius: 0.25, count: 4, plane_u: [1, 0, 0], plane_v: [0, 1, 0], plane_normal: [0, 0, 1] }],
    knn_links: [[0, 1, 0.9]],
    columns: { id: ["m0", "m1", "m2", "m3"], x: [-0.2, 0.2, 0.1, -0.1], y: [-0.1, -0.1, 0.2, 0.15], z: [0, 0, 0, 0], s: [0, 0, 0, 0], d: [2, 2, 2, 2], w: [60, 60, 60, 60], c: [0, 0, 0, 0], em: [0, 0, 0, 0], lbl: ["a", "b", "c", "d"] },
  }, null, "cluster");
  eng.nudgeOrbit(0.64, 0.22, 0.85);
  for (let i = 0; i < 40; i += 1) eng.render(i * 16);
  const beforePose = eng.getOrbitState();

  let prevented = false;
  glCtx._setLost(true);
  listeners.get("webglcontextlost")({ preventDefault: () => { prevented = true; } });
  assert.equal(prevented, true, "webglcontextlost must call preventDefault() to enable restoration");
  assert.equal(eng.getRenderStats().contextLost, true);
  assert.equal(lostFallbackCalls, 0, "Transient loss must NOT immediately kick user back to 2D");

  glCtx._setLost(false);
  listeners.get("webglcontextrestored")({});
  assert.ok(restoredPose, "webglcontextrestored must invoke onContextRestored");
  assert.equal(eng.getRenderStats().contextLost, false);
  assert.equal(eng.getRenderStats().restoreCount, 1);
  assert.ok(Math.abs(restoredPose.yaw - beforePose.yaw) < 0.01, "Restored yaw error must be < 0.01 rad");
  assert.ok(Math.abs(restoredPose.pitch - beforePose.pitch) < 0.01, "Restored pitch error must be < 0.01 rad");
  assert.equal(lostFallbackCalls, 0, "Successful restore must cancel 2D fallback timer");

  // 5. Reduced-motion freezes uTime to strictly 0 across 5 seconds
  recCtx.uTimeValues.length = 0;
  eng.setReducedMotion(true);
  eng.render(1000);
  eng.render(6000);
  assert.ok(recCtx.uTimeValues.length > 0 && recCtx.uTimeValues.every((v) => v === 0), `Reduced motion must freeze uTime === 0, got ${JSON.stringify(recCtx.uTimeValues)}`);

  // 6. 3D IAU territory rings rotate synchronously with galaxy via GALAXY_ROT_GLSL / uClusterPhase
  assert.ok(hullsMod.TERRITORY_RING_VERT_SRC.includes("rotateGalaxyRingPoint") && hullsMod.TERRITORY_RING_VERT_SRC.includes("aClusterSlot") && hullsMod.TERRITORY_RING_VERT_SRC.includes("uClusterPhase"));
  assert.ok(recCtx.uClusterPhaseCalls >= 1, "3D render must feed uClusterPhase to territory ring shader");

  // 7. Unrestored context loss triggers 2D fallback after timeout
  glCtx._setLost(true);
  listeners.get("webglcontextlost")({ preventDefault: () => {} });
  await new Promise((r) => setTimeout(r, 170));
  assert.equal(lostFallbackCalls, 1, "Unrestored context loss must gracefully fall back to 2D after timeout");
  eng.dispose();
});

test("Blueprint B: Swiss CJK HUD (--font-sans, measureText ellipsis with 0 maxWidth squishing, right-drawer clip) + WCAG 2.1.2 Tab + CSS tokens", async () => {
  const hudMod = await import(pathToFileURL(HUD_PATH).href);
  const hudSrc = fs.readFileSync(HUD_PATH, "utf8");
  const viewSrc = fs.readFileSync(ATLAS_VIEW_PATH, "utf8");
  const cssSrc = fs.readFileSync(ATLAS_CSS_PATH, "utf8");

  // 1. Font stack includes Windows Sarasa Gothic SC / Microsoft YaHei and reads --font-sans
  const stack = hudMod.resolveHudFontStack();
  assert.ok(stack.includes("Sarasa Gothic SC") && stack.includes("Microsoft YaHei"), `HUD font stack must support Windows CJK fonts: ${stack}`);
  assert.ok(hudSrc.includes('getPropertyValue("--font-sans")'), "HUD must dynamically inherit --font-sans");

  // 2. Zero 4th maxWidth parameter in ctx.fillText / ctx.strokeText (zero horizontal CJK squishing!)
  for (const m of hudSrc.matchAll(/ctx\.(?:fillText|strokeText)\(([^;\n]+)\);/g)) {
    let depth = 0;
    let commas = 0;
    for (const ch of m[1]) {
      if (ch === "(") depth += 1;
      else if (ch === ")") depth -= 1;
      else if (ch === "," && depth === 0) commas += 1;
    }
    assert.equal(commas, 2, `HUD must NEVER pass 4th maxWidth arg to squish CJK glyphs: ${m[0]}`);
  }

  // 3. 20-char Chinese cluster name truncates gracefully with ellipsis to <= 158px
  const longZh = "深夜漫步于江畔星河与旧城巷弄间的温柔回忆记录";
  const fitted = hudMod.fitHudTextToMaxWidth(longZh, 158, (s) => Array.from(s).length * 12.6);
  assert.equal(fitted.truncated, true);
  assert.ok(fitted.text.endsWith("…"), `Long CJK label must end with ellipsis, got: ${fitted.text}`);
  assert.ok(fitted.width <= 158.5, `Fitted CJK label width must be <= 158px, got ${fitted.width}`);

  // 4. Right-drawer dynamic clipping boundary keeps all 3D HUD labels out of drawer zone
  const eng = hudMod.createHudLabelEngine(hudMod.cleanDisplayLabel);
  const mockS = {
    w: 1280, h: 800, dpr: 1, hudDpr: 1, drawerRightPx: 440,
    mode: "vector", dist: 2.8, yaw: 0, pitch: 0, tgt: [0, 0, 0],
    tokens: { isLight: false, accent: [180, 214, 240] },
    starColorway: "observatory", lblDen: "balanced", redM: true,
    ptCnt: 0, ptPos: new Float32Array(0), ptMeta: [], clFrames: [], clPhases: new Float32Array(64),
    hCl: null, sel: null, hovId: "", probe: null,
    vData: {
      clusters: [
        { id: 0, label: longZh, cx: -0.4, cy: 0.0, cz: 0, count: 40 },
        { id: 1, label: "位于抽屉遮挡区右侧星团", cx: 0.85, cy: 0.0, cz: 0, count: 35 },
      ],
    },
  };
  const proj = (x, y) => ({ sx: 640 + x * 520, sy: 400 + y * 300, depth: 2.5 });
  eng.update(mockS, 100, 0.016, proj, () => [200, 220, 255], () => [200, 220, 255], null, null, {});
  const vis = eng.getVisibleLabels();
  assert.ok(vis.length >= 1, "Unobstructed cluster label should render");
  const visibleRightLimit = mockS.w - mockS.drawerRightPx;
  for (const lbl of vis) {
    assert.ok(lbl.sx + lbl.wb * 0.5 <= visibleRightLimit + 1, `Label "${lbl.text}" right edge ${(lbl.sx + lbl.wb * 0.5).toFixed(1)} must stay left of drawer boundary ${visibleRightLimit}`);
  }
  assert.ok(vis.every((l) => !l.text.includes("抽屉遮挡区")), "Label inside open right drawer zone must be clipped out");
  assert.ok(vis[0].text.endsWith("…"), "20-char Chinese cluster label must truncate with ellipsis");

  // 5. WCAG 2.1.2 & CSS token verification
  assert.ok(!viewSrc.includes("els.filterDrawer"), "Typo els.filterDrawer must be completely eliminated");
  assert.ok(viewSrc.includes('id="atlasCanvas2d" tabindex="0"') && viewSrc.includes('id="atlasCanvas3d" tabindex="0"'), "2D & 3D canvases must be keyboard focusable");
  assert.ok(!cssSrc.includes("--c-danger"), "atlas.css must never reference non-existent --c-danger");
  assert.ok(cssSrc.includes(".atlas-defaults-reset-btn") && cssSrc.includes("var(--danger)"), "Reset button must use real --danger token");
  assert.ok(cssSrc.includes("@media (min-width: 769px) and (max-width: 1024px)") && cssSrc.includes("min(360px, 44vw)"), "769-1024px split-screen must narrow drawer width");
});

test("Blueprint C: Clean-room concave hull (>=25% area reduction, >=60% neighbor overlap reduction) & 2D Voronoi 22px magnetic picking (100% hit rate, <0.5ms)", async () => {
  const hullsMod = await import(pathToFileURL(HULLS_PATH).href);

  // 1. L-shaped cluster + neighbor sitting inside the L elbow bay
  const lPts = [];
  for (let i = 0; i <= 14; i += 1) {
    const t = i / 14;
    lPts.push([t, 0.0], [t, 0.18], [t, 0.09]);
    lPts.push([0.0, t], [0.18, t], [0.09, t]);
  }
  const lConvex = hullsMod.computeConvexHull2D(lPts);
  const lConcave = hullsMod.computeConcaveHull2D(lPts);
  const lAreaConvex = polygonArea(lConvex);
  const lAreaConcave = polygonArea(lConcave);
  const lShrink = 1 - lAreaConcave / lAreaConvex;
  assert.ok(lShrink >= 0.25, `L-shaped cluster concave hull must shrink area >= 25%, got ${(lShrink * 100).toFixed(1)}%`);

  // 2. Crescent cluster + neighbor sitting inside the crescent bay
  const cresPts = [];
  for (let i = 0; i <= 20; i += 1) {
    const ang = -1.9 + (3.8 * i) / 20; // ~218 deg arc
    for (const r of [0.56, 0.68, 0.80]) {
      cresPts.push([Math.cos(ang) * r, Math.sin(ang) * r]);
    }
  }
  const cConvex = hullsMod.computeConvexHull2D(cresPts);
  const cConcave = hullsMod.computeConcaveHull2D(cresPts);
  const cAreaConvex = polygonArea(cConvex);
  const cAreaConcave = polygonArea(cConcave);
  const cShrink = 1 - cAreaConcave / cAreaConvex;
  assert.ok(cShrink >= 0.25, `Crescent cluster concave hull must shrink area >= 25%, got ${(cShrink * 100).toFixed(1)}%`);

  // Neighbor cluster inside crescent bay centered at (0.02, 0), radius 0.24
  let ovConvex = 0, ovConcave = 0, sampleTotal = 0;
  for (let gx = -10; gx <= 10; gx += 1) {
    for (let gy = -10; gy <= 10; gy += 1) {
      const px = 0.02 + gx * 0.022;
      const py = gy * 0.022;
      if (Math.hypot(px - 0.02, py) > 0.24) continue;
      sampleTotal += 1;
      if (pointInPolygon(px, py, cConvex)) ovConvex += 1;
      if (pointInPolygon(px, py, cConcave)) ovConcave += 1;
    }
  }
  assert.ok(ovConvex > 20, "Convex hull baseline must falsely overlap bay neighbor");
  const overlapDrop = 1 - ovConcave / ovConvex;
  assert.ok(overlapDrop >= 0.60, `Concave hull must reduce false neighbor overlap >= 60%, got ${(overlapDrop * 100).toFixed(1)}% (${ovConvex} -> ${ovConcave}/${sampleTotal})`);

  // Outward concave contour expansion stays valid and positive area
  const expanded = hullsMod.expandContourOutward2D(cConcave, 0.02);
  assert.equal(expanded.length, cConcave.length);
  assert.ok(polygonArea(expanded) > cAreaConcave * 0.95);

  // 3. 2D Voronoi Magnetic Picking: 500 stars, 100 random +-10px offset clicks -> 100% hit rate & < 0.5ms/query
  const grid = new atlasView.SpatialGrid(28);
  const stars = [];
  let seed = 1337;
  const rand = () => { seed = (seed * 1664525 + 1013904223) >>> 0; return seed / 4294967296; };
  for (let i = 0; i < 500; i += 1) {
    const x = 40 + rand() * 1160;
    const y = 60 + rand() * 680;
    stars.push({ id: i, x, y, r: 2.0 });
    grid.insert(i, x, y, 2.0);
  }

  let hits = 0;
  const t0 = performance.now();
  for (let k = 0; k < 100; k += 1) {
    const s = stars[k * 5];
    const ox = (rand() * 2 - 1) * 10;
    const oy = (rand() * 2 - 1) * 10;
    const res = grid.pickNearest(s.x + ox, s.y + oy, 22);
    if (res !== null && res.dist <= 22) {
      // Confirm Voronoi optimality: no star in the field is strictly closer than res.dist
      let trueMin = Infinity;
      for (let j = 0; j < stars.length; j += 1) {
        const d = Math.hypot(s.x + ox - stars[j].x, s.y + oy - stars[j].y);
        if (d < trueMin) trueMin = d;
      }
      assert.ok(Math.abs(res.dist - trueMin) < 1e-6, "pickNearest must return exact Voronoi nearest site");
      hits += 1;
    }
  }
  const avgMs = (performance.now() - t0) / 100;
  assert.equal(hits, 100, "100/100 +-10px offset clicks must hit within 22px Voronoi magnet radius");
  assert.ok(avgMs < 0.5, `Single Voronoi pick query must be < 0.5ms, got ${avgMs.toFixed(4)}ms`);
  assert.equal(grid.pickNearest(-200, -200, 22), null, "Outside 22px radius must return null");
});

test("Blueprint D & E: Client-side timeline histogram aggregation/topic stats, parallel modulepreload (0B 3D on standard panel), SPDX & size gates", async () => {
  // 1. Blueprint D pure client-side aggregation (even when backend timeline.months is omitted!)
  const baseTs = Date.UTC(2025, 0, 15) / 1000;
  const cols = { id: [], ts: [], c: [] };
  for (let i = 0; i < 600; i += 1) {
    const mo = i % 6;
    cols.id.push("m" + i);
    cols.ts.push(baseTs + mo * 30 * 86400 + (i % 20) * 3600);
    cols.c.push(mo < 3 ? 0 : 1);
  }
  const vsNoMonths = {
    count: 600,
    columns: cols,
    clusters: [{ id: 0, label: "寒假旅行回忆" }, { id: 1, label: "春日钢琴练习" }],
    timeline: {},
  };
  const agg = atlasView.aggregateTimelineDensityBuckets(vsNoMonths, null);
  assert.equal(agg.buckets.length, 6, "Must aggregate 6 monthly density buckets purely client-side with 0 backend changes");
  assert.equal(agg.buckets.reduce((s, b) => s + b.count, 0), 600);

  const rangeStats = atlasView.computeTimelineRangeTopicStats(vsNoMonths, null, 0.55, 1.0);
  assert.ok(rangeStats.count > 0 && rangeStats.count < 600);
  assert.equal(rangeStats.topTopics[0].label, "春日钢琴练习", "Brushed second half must surface top semantic topic accurately");

  // 2. Blueprint E: standard legacy.html still loads strictly 0 B of Atlas 3D modules
  const legacyHtml = fs.readFileSync(LEGACY_HTML_PATH, "utf8");
  assert.ok(!legacyHtml.includes("atlas-3d.js") && !legacyHtml.includes("atlas-3d-") && !legacyHtml.includes("modulepreload"), "Non-atlas console initial HTML must load strictly 0 B of Atlas 3D code");

  // Verify app.js ensureAtlasAssets injects all 6 modulepreload links preserving asset_token
  const appSrc = fs.readFileSync(APP_JS_PATH, "utf8");
  const start = appSrc.indexOf("let atlasAssetsPromise = null;");
  const end = appSrc.indexOf('defineView("atlas", {', start);
  assert.ok(start > 0 && end > start);
  const headNodes = [];
  const doc = {
    head: { appendChild: (n) => headNodes.push(n) },
    getElementById: (id) => headNodes.find((n) => n.id === id) || null,
    createElement: (tag) => ({ tagName: tag.toUpperCase() }),
  };
  const sb = {
    window: { MemoryAtlasView: { render: () => "" } },
    document: doc,
    URLSearchParams,
    currentPageSearch: () => "?asset_token=tok_e5",
    apiGet: async () => ({ ok: true }),
    apiPost: async () => ({ ok: true }),
    createLatestRequestGuard: () => {},
    isAbortError: () => false,
    esc: (s) => s, compact: (s) => s, clip: (s) => s, num: Number, fmtInt: String, fmtTime: String,
    toast: () => {}, showInlineConfirmation: () => {}, openDrawer: () => {}, closeDrawer: () => {},
    openMemory: () => {}, go: () => {}, prefersReducedMotion: () => false,
    state: { uiPreferences: {} },
    TYPE_LABEL: {}, SCOPE_META: {}, VISIBILITY_LABEL: {}, LIFECYCLE_LABEL: {}, DURABILITY_LABEL: {},
    invalidatePool: () => {}, peopleHref: () => "", microState: {},
  };
  vm.runInNewContext(appSrc.slice(start, end) + "\nthis.__run = () => { startAtlasDataPrefetch(); return ensureAtlasAssets(); };", sb);
  await sb.__run();
  const preloads = headNodes.filter((n) => n.rel === "modulepreload");
  assert.equal(preloads.length, 6, "Entering Atlas tab must modulepreload atlas-3d.js + all 5 submodules in parallel");
  assert.ok(preloads.every((l) => l.href.includes("asset_token=tok_e5")), "All modulepreload URLs must preserve asset_token");
  assert.ok(sb.window.__MC_ATLAS_PREFETCH__ && sb.window.__MC_ATLAS_PREFETCH__.promise, "Entering Atlas tab must prefetch /atlas/vector-space in parallel");

  // 3. Hard size, style, sandbox, and SPDX gates
  const raw3d = fs.readFileSync(ATLAS_3D_PATH);
  const lf3d = Buffer.byteLength(raw3d.toString("utf8").replace(/\r\n/g, "\n"), "utf8");
  assert.ok(raw3d.length < 45500 && lf3d < 45200, `atlas-3d.js must stay < 45,500 B CRLF / < 45,200 B LF, got ${raw3d.length}/${lf3d} B`);
  const cssSrc = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(cssSrc), false, "atlas.css must contain 0 #hex colors");
  assert.equal(cssSrc.includes("backdrop-filter:"), false, "atlas.css must contain 0 backdrop-filter:");
  assert.equal(/border-radius:\s*999px/.test(cssSrc), false, "atlas.css must contain 0 border-radius: 999px");
  const viewSrc = fs.readFileSync(ATLAS_VIEW_PATH, "utf8");
  assert.ok((viewSrc.match(/\blocalStorage\b/g) || []).length <= 1, "atlas-view.js must keep bare localStorage <= 1");
  const notices = fs.readFileSync(NOTICES_PATH, "utf8");
  assert.ok(notices.includes("concaveman") && notices.includes("d3-delaunay") && notices.includes("@cosmos.gl/graph"));
  const licenses = [...notices.matchAll(/\*\*License\*\*:\s*(.+)/g)].map((m) => m[1].trim());
  assert.ok(licenses.length >= 5 && licenses.every((l) => l === "MIT License" || l === "ISC License"), `All THIRD_PARTY_NOTICES entries must be strictly MIT/ISC, got ${JSON.stringify(licenses)}`);
});

test("Real Chromium Playwright E2E (All 5 Blueprints): WebGL2 context restore (<0.01 rad), bg invariance (<3/255), reduced-motion 0-diff, WCAG Tab traversal, 20-char CJK ellipsis + drawer clip, 2D magnet, 36px timeline brush (0 GPU uploads) & modulepreload", async (t) => {
  let playwright = null;
  try {
    playwright = require("playwright");
  } catch (_) {
    t.skip("playwright not installed");
    return;
  }

  const MIME = { ".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml" };
  const longZhName = "深夜漫步于江畔星河与旧城巷弄间的温柔回忆记录";
  const harnessHtml = `<!doctype html>
<html lang="zh-CN" data-theme="dark">
<head>
  <meta charset="UTF-8" />
  <link rel="stylesheet" href="./app.css" />
  <link rel="stylesheet" href="./atlas.css" />
  <style>
    html, body { margin: 0; width: 100%; height: 100vh; overflow: hidden; }
    .shell { display: flex; width: 100%; height: 100vh; }
    .rail { width: 160px; padding: 12px; display: flex; flex-direction: column; gap: 8px; }
    .main { flex: 1; position: relative; min-width: 0; height: 100vh; }
    #atlasMount { width: 100%; height: 100%; }
    #drawer { position: fixed; top: 0; right: 0; bottom: 0; width: 420px; display: none; z-index: 40; }
    #drawer.is-open { display: block; }
  </style>
</head>
<body>
  <div class="shell">
    <aside class="rail" aria-label="主导航">
      <button type="button" id="navOverview">总览</button>
      <button type="button" id="navAtlas">记忆星图</button>
    </aside>
    <main class="main"><div id="atlasMount"></div></main>
  </div>
  <aside class="drawer" id="drawer" aria-label="记忆详情">
    <button type="button" id="drawerCloseBtn">关闭详情</button>
  </aside>
  <script>
    window.__ACTIVE_GL__ = null;
    const _origGetCtx = HTMLCanvasElement.prototype.getContext;
    HTMLCanvasElement.prototype.getContext = function (type, attrs) {
      const ctx = _origGetCtx.call(this, type, attrs);
      if (type === "webgl2" && ctx) window.__ACTIVE_GL__ = ctx;
      return ctx;
    };
  </script>
  <script src="./atlas-view.js"></script>
  <script>
    (function () {
      const clusters = [
        { id: 0, label: ${JSON.stringify(longZhName)}, cx: -0.32, cy: -0.05, cz: 0.12, radius: 0.24, count: 48, plane_u: [1, 0, 0], plane_v: [0, 0.85, 0.52], plane_normal: [0, -0.52, 0.85] },
        { id: 1, label: "春日海风与手冲咖啡", cx: 0.42, cy: 0.14, cz: -0.10, radius: 0.22, count: 40, plane_u: [1, 0, 0], plane_v: [0, 0.9, -0.43], plane_normal: [0, 0.43, 0.9] },
        { id: 2, label: "秋夜吉他与书店漫游", cx: -0.05, cy: 0.36, cz: 0.18, radius: 0.20, count: 32, plane_u: [1, 0, 0], plane_v: [0, 0.8, 0.6], plane_normal: [0, -0.6, 0.8] },
      ];
      const baseTs = Date.UTC(2025, 0, 10) / 1000;
      const cols = { id: [], lbl: [], x: [], y: [], z: [], c: [], s: [], b: [], sess: [], p: [], t: [], d: [], w: [], em: [], ts: [], st: [] };
      for (let ci = 0; ci < clusters.length; ci += 1) {
        const cl = clusters[ci];
        for (let k = 0; k < 40; k += 1) {
          const idx = ci * 40 + k;
          const a = k * 2.39996;
          const r = 0.03 + (k / 40) * 0.17;
          cols.id.push("m_" + idx);
          cols.lbl.push("记录片段 " + idx);
          cols.x.push(cl.cx + Math.cos(a) * r);
          cols.y.push(cl.cy + Math.sin(a) * r);
          cols.z.push(cl.cz + Math.sin(a * 1.4) * r * 0.5);
          cols.c.push(ci); cols.s.push(0); cols.b.push(0); cols.sess.push(0); cols.p.push(0); cols.t.push(0);
          cols.d.push(k === 0 ? 4 : 2); cols.w.push(k === 0 ? 95 : 55); cols.em.push(0);
          const mo = idx % 6;
          cols.ts.push(baseTs + mo * 30 * 86400 + k * 4000);
          cols.st.push(0);
        }
      }
      const knnLinks = [];
      for (let i = 0; i < cols.id.length - 1; i += 1) knnLinks.push([i, i + 1, 0.85]);

      window.__MC_ATLAS_HOST__ = {
        prefersReducedMotion: () => window.matchMedia("(prefers-reduced-motion: reduce)").matches,
        openDrawer: () => { document.getElementById("drawer").classList.add("is-open"); },
        closeDrawer: () => { document.getElementById("drawer").classList.remove("is-open"); },
        toast: () => {},
        apiGet: async (url) => {
          if (url.startsWith("/atlas/overview")) return { ok: true, counts: { total_memories: cols.id.length, embedded_memories: cols.id.length, clusters: 3, people: 4, topics: 8 }, perf_tier: { tier: "high", effective_tier: "high", label: "高清画质" }, facets: { bots: [], people: [], sessions: [], types: ["fact"] } };
          if (url.startsWith("/atlas/vector-space")) return { ok: true, mode: "manifold", revision: 1, count: cols.id.length, columns: cols, clusters, knn_links: knnLinks, timeline: {}, scope_dict: ["private"], type_dict: ["fact"], bot_dict: ["b0"], session_dict: ["s0"], person_dict: [], emotion_dict: ["none"] };
          if (url.startsWith("/memory?id=")) return { ok: true, memory: { id: "m_0", content: "磁吸拾取测试记忆", scope: "private", memory_type: "fact", durability: "pinned", importance: 0.9 } };
          if (url.startsWith("/ui-preferences")) return { ok: true, data: {} };
          return { ok: true };
        },
        apiPost: async () => ({ ok: true }),
      };
      const mountEl = document.getElementById("atlasMount");
      mountEl.innerHTML = window.MemoryAtlasView.render();
      window.__CTRL__ = window.MemoryAtlasView.mount(mountEl, { tab: "vector", dim: "3d" });
    })();
  </script>
</body>
</html>`;

  const server = http.createServer((req, res) => {
    const pathname = decodeURIComponent(new URL(req.url || "/", "http://127.0.0.1").pathname);
    res.setHeader("Access-Control-Allow-Origin", "*");
    if (pathname === "/harness.html") { res.writeHead(200, { "Content-Type": MIME[".html"] }); res.end(harnessHtml); return; }
    const target = path.resolve(PANEL_DIR, pathname.replace(/^\/+/, ""));
    if (!target.startsWith(PANEL_DIR) || !fs.existsSync(target) || !fs.statSync(target).isFile()) { res.writeHead(404); res.end("not found"); return; }
    res.writeHead(200, { "Content-Type": MIME[path.extname(target).toLowerCase()] || "application/octet-stream" });
    res.end(fs.readFileSync(target));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const baseUrl = `http://127.0.0.1:${server.address().port}`;

  let browser = null;
  try {
    browser = await playwright.chromium.launch({
      headless: true,
      args: ["--disable-dev-shm-usage", "--use-gl=angle", "--enable-webgl", "--ignore-gpu-blocklist"],
    });
  } catch (_) {
    browser = await playwright.chromium.launch({
      headless: true,
      args: ["--disable-dev-shm-usage", "--use-gl=angle", "--use-angle=swiftshader"],
    });
  }
  t.after(async () => {
    if (browser) await browser.close();
    await new Promise((resolve) => server.close(resolve));
  });

  const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, deviceScaleFactor: 1 });
  const page = await ctx.newPage();
  const pageErrors = [];
  page.on("pageerror", (e) => pageErrors.push(e.stack || e.message));

  await page.goto(`${baseUrl}/harness.html`, { waitUntil: "networkidle" });
  await page.waitForFunction(() => {
    const st = window.__CTRL__ && window.__CTRL__.getState();
    return st && st.dimMode === "3d" && st.renderer3d && st.renderer3d.getRenderStats().pointCount === 120;
  }, { timeout: 15000 });

  // E: Verify all 6 modulepreload links were injected on atlas boot
  const preloadCount = await page.evaluate(() => document.querySelectorAll('link[rel="modulepreload"]').length);
  assert.equal(preloadCount, 6, `Atlas mount must inject 6 modulepreload tags, got ${preloadCount}`);

  // A1: Real WebGL2 WEBGL_lose_context -> restoreContext() auto-recovery with < 0.01 rad camera error
  const restoreAudit = await page.evaluate(async () => {
    const st = window.__CTRL__.getState();
    const eng = st.renderer3d;
    eng.setMotionEnabled(false);
    eng.nudgeOrbit(0.75, 0.28, 0.88);
    for (let i = 0; i < 45; i += 1) eng.render(performance.now() + i * 16);
    const before = eng.getOrbitState();
    const gl = window.__ACTIVE_GL__;
    const ext = gl && gl.getExtension("WEBGL_lose_context");
    if (!ext) return { skipped: true };
    const t0 = performance.now();
    ext.loseContext();
    await new Promise((r) => setTimeout(r, 90));
    const lostDuringWindow = eng.getRenderStats().contextLost;
    ext.restoreContext();
    await new Promise((r) => {
      const poll = () => {
        if (eng.getRenderStats().restoreCount >= 1) r();
        else setTimeout(poll, 15);
      };
      poll();
    });
    const elapsedMs = performance.now() - t0;
    const after = eng.getOrbitState();
    eng.render(performance.now());
    return {
      skipped: false,
      dimMode: st.dimMode,
      lostDuringWindow,
      restoreCount: eng.getRenderStats().restoreCount,
      elapsedMs,
      yawErr: Math.abs(after.yaw - before.yaw),
      pitchErr: Math.abs(after.pitch - before.pitch),
      distErr: Math.abs(after.distance - before.distance),
      glErr: gl.getError(),
    };
  });
  if (!restoreAudit.skipped) {
    assert.equal(restoreAudit.dimMode, "3d", "Transient WebGL2 context loss must self-heal back into 3D");
    assert.equal(restoreAudit.lostDuringWindow, true);
    assert.ok(restoreAudit.restoreCount >= 1);
    assert.ok(restoreAudit.elapsedMs < 1000, `Auto-recovery must finish < 1s, got ${restoreAudit.elapsedMs.toFixed(0)}ms`);
    assert.ok(restoreAudit.yawErr < 0.01 && restoreAudit.pitchErr < 0.01, `Camera angle drift must be < 0.01 rad, got yaw=${restoreAudit.yawErr}, pitch=${restoreAudit.pitchErr}`);
    assert.equal(restoreAudit.glErr, 0, "Zero WebGL errors after context restoration");
  }

  // A2: Background luminance invariance across observatory (non-bloom) <-> obsidian_gold (bloom) <-> eco (< 3/255)
  const bgAudit = await page.evaluate(() => {
    const st = window.__CTRL__.getState();
    const eng = st.renderer3d;
    const c3 = document.getElementById("atlasCanvas3d");
    const sampleCornerLum = (cw, tier) => {
      eng.setPerfTier(tier);
      eng.setStarColorway(cw);
      eng.setShowNebula(false);
      eng.render(performance.now());
      const tmp = document.createElement("canvas");
      tmp.width = 40; tmp.height = 40;
      const g2 = tmp.getContext("2d");
      g2.drawImage(c3, 0, 0, 40, 40, 0, 0, 40, 40);
      const d = g2.getImageData(0, 0, 40, 40).data;
      let sum = 0;
      for (let i = 0; i < d.length; i += 4) sum += 0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2];
      return sum / (40 * 40);
    };
    const lumObsv = sampleCornerLum("observatory", "high");
    const lumGold = sampleCornerLum("obsidian_gold", "high");
    const lumEco = sampleCornerLum("obsidian_gold", "eco");
    eng.setShowNebula(true);
    eng.setStarColorway("observatory");
    eng.setPerfTier("high");
    return { lumObsv, lumGold, lumEco, deltaGold: Math.abs(lumObsv - lumGold), deltaEco: Math.abs(lumObsv - lumEco) };
  });
  assert.ok(bgAudit.deltaGold < 3.0, `Observatory vs Obsidian Gold empty backdrop luminance jump must be < 3/255, got ${bgAudit.deltaGold.toFixed(2)}`);
  assert.ok(bgAudit.deltaEco < 3.0, `Observatory vs Eco empty backdrop luminance jump must be < 3/255, got ${bgAudit.deltaEco.toFixed(2)}`);

  // A3: prefers-reduced-motion: reduce dynamically freezes uTime with 0 pixel diff across 5 seconds
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.waitForTimeout(60);
  const rmAudit = await page.evaluate(() => {
    const eng = window.__CTRL__.getState().renderer3d;
    const c3 = document.getElementById("atlasCanvas3d");
    const grab = (t) => {
      eng.render(t);
      const tmp = document.createElement("canvas");
      tmp.width = 240; tmp.height = 150;
      const g2 = tmp.getContext("2d");
      g2.drawImage(c3, 0, 0, tmp.width, tmp.height);
      return g2.getImageData(0, 0, tmp.width, tmp.height).data;
    };
    const d0 = grab(10000);
    const d5 = grab(15000);
    let diffPx = 0;
    for (let i = 0; i < d0.length; i += 4) {
      if (d0[i] !== d5[i] || d0[i + 1] !== d5[i + 1] || d0[i + 2] !== d5[i + 2]) diffPx += 1;
    }
    return { diffPx };
  });
  assert.equal(rmAudit.diffPx, 0, `prefers-reduced-motion: reduce 5s frame diff must be strictly 0, got ${rmAudit.diffPx}`);
  await page.emulateMedia({ reducedMotion: "no-preference" });

  // B2: 20-char Chinese cluster ellipsis + open right drawer clips HUD labels cleanly + 769-1024px split-screen drawer width
  const cjkDrawerAudit = await page.evaluate(() => {
    const st = window.__CTRL__.getState();
    document.getElementById("drawer").classList.add("is-open");
    st.renderer3d.render(performance.now());
    const dRect = document.getElementById("drawer").getBoundingClientRect();
    const lbls = st.renderer3d.getVisibleLabels();
    const stageRect = document.getElementById("atlasStage").getBoundingClientRect();
    const drawerLocalLeft = dRect.left - stageRect.left;
    const truncated = lbls.find((l) => l.id === "cl:0");
    const maxRightEdge = lbls.reduce((mx, l) => Math.max(mx, l.sx + l.wb * 0.5), 0);
    return {
      drawerW: dRect.width,
      drawerLocalLeft,
      truncatedText: truncated ? truncated.text : "",
      maxRightEdge,
      labelCount: lbls.length,
    };
  });
  assert.ok(cjkDrawerAudit.truncatedText.endsWith("…"), `20-char Chinese cluster must truncate with ellipsis, got "${cjkDrawerAudit.truncatedText}"`);
  assert.ok(cjkDrawerAudit.maxRightEdge <= cjkDrawerAudit.drawerLocalLeft + 2, `HUD labels (maxRight=${cjkDrawerAudit.maxRightEdge.toFixed(1)}) must not bleed under open drawer (left=${cjkDrawerAudit.drawerLocalLeft.toFixed(1)})`);

  // Check 900px split-screen drawer width narrows cleanly
  await page.setViewportSize({ width: 900, height: 760 });
  await page.waitForTimeout(50);
  const splitDrawerW = await page.evaluate(() => document.getElementById("drawer").getBoundingClientRect().width);
  assert.ok(splitDrawerW <= 362, `769-1024px split-screen drawer width must narrow to <= 360px, got ${splitDrawerW}px`);
  await page.setViewportSize({ width: 1280, height: 800 });

  // B1: Pure keyboard Tab traversal across sidebar -> topbar -> canvas -> dock -> drawer -> defaults modal (0 traps!)
  await page.locator("#navOverview").focus();
  const visitedRegions = new Set();
  for (let step = 0; step < 32; step += 1) {
    await page.keyboard.press("Tab");
    const info = await page.evaluate(() => {
      const el = document.activeElement;
      if (!el) return "none";
      if (el.closest(".rail")) return "rail";
      if (el.id === "atlasCanvas3d" || el.id === "atlasCanvas2d") return "canvas";
      if (el.closest("#atlasHudTop")) return "topbar";
      if (el.closest("#atlasHudBottom")) return "bottom";
      if (el.closest("#drawer")) return "drawer";
      return el.id || el.tagName;
    });
    visitedRegions.add(info);
  }
  for (const r of ["rail", "canvas", "topbar", "bottom", "drawer"]) {
    assert.ok(visitedRegions.has(r), `Pure keyboard Tab traversal must reach "${r}" with 0 focus traps; visited=${JSON.stringify([...visitedRegions])}`);
  }

  // Open 14-item Defaults Modal -> Tab stays trapped inside modal & Escape restores focus
  await page.evaluate(() => document.getElementById("drawer").classList.remove("is-open"));
  await page.locator("#atlasViewMenuToggle").click();
  await page.locator("#atlasDefaultsBtn").click();
  await page.waitForSelector("#atlasDefaultsModal:not([hidden])");
  await page.waitForTimeout(30);
  const modalTabAudit = await page.evaluate(() => {
    const modal = document.getElementById("atlasDefaultsModal");
    return modal.contains(document.activeElement);
  });
  assert.equal(modalTabAudit, true, "Opening defaults modal must move focus inside the dialog");
  for (let i = 0; i < 20; i += 1) await page.keyboard.press("Tab");
  const stayedInModal = await page.evaluate(() => document.getElementById("atlasDefaultsModal").contains(document.activeElement));
  assert.equal(stayedInModal, true, "Tab must stay cleanly contained inside open defaults modal");
  await page.keyboard.press("Escape");
  await page.waitForSelector("#atlasDefaultsModal", { state: "hidden" });

  // D: 36px Timeline Mini-Histogram Bidirectional Drag Brush (0 GPU buffer uploads) + Double-Click Reset
  await page.locator("#atlasTimelineToggle").click();
  await page.waitForSelector("#atlasTimeline:not([hidden])");
  await page.waitForTimeout(40);
  const histCheck = await page.evaluate(() => {
    const c = document.getElementById("atlasTlHistCanvas");
    const r = c.getBoundingClientRect();
    const d = c.getContext("2d").getImageData(0, 0, c.width, c.height).data;
    let nonZero = 0;
    for (let i = 3; i < d.length; i += 4) if (d[i] > 10) nonZero += 1;
    return { cssH: Math.round(r.height), nonZero, bufBefore: window.__CTRL__.getState().renderer3d.getBufferUploadCount() };
  });
  assert.equal(histCheck.cssH, 36, `Mini-histogram canvas height must be 36px, got ${histCheck.cssH}px`);
  assert.ok(histCheck.nonZero > 40, `Mini-histogram must paint luminous bars, got ${histCheck.nonZero} px`);

  const tlBox = await page.locator("#atlasTlBars").boundingBox();
  await page.mouse.move(tlBox.x + tlBox.width * 0.22, tlBox.y + tlBox.height * 0.5);
  await page.mouse.down();
  await page.mouse.move(tlBox.x + tlBox.width * 0.72, tlBox.y + tlBox.height * 0.5, { steps: 6 });
  await page.mouse.up();
  await page.waitForTimeout(40);

  const brushedState = await page.evaluate(() => {
    const st = window.__CTRL__.getState();
    return {
      minNorm: st.tlMinNorm,
      maxNorm: st.tlCursorNorm,
      bufAfter: st.renderer3d.getBufferUploadCount(),
      hint: document.getElementById("atlasTlHoverHint").textContent,
    };
  });
  assert.ok(brushedState.minNorm > 0.15 && brushedState.maxNorm < 0.80, `Bidirectional drag must brush sub-range, got [${brushedState.minNorm.toFixed(2)}, ${brushedState.maxNorm.toFixed(2)}]`);
  assert.equal(brushedState.bufAfter, histCheck.bufBefore, "3D GPU timeline range brush must trigger strictly 0 vertex buffer re-uploads");
  assert.ok(brushedState.hint.includes("选中主题"), `Brushed range must display live topic stats, got "${brushedState.hint}"`);

  // Double-click histogram resets range to [0, 1] with 0 GPU uploads
  await page.mouse.dblclick(tlBox.x + tlBox.width * 0.5, tlBox.y + tlBox.height * 0.5);
  await page.waitForTimeout(40);
  const resetState = await page.evaluate(() => {
    const st = window.__CTRL__.getState();
    return { minNorm: st.tlMinNorm, maxNorm: st.tlCursorNorm, bufAfter: st.renderer3d.getBufferUploadCount() };
  });
  assert.ok(resetState.minNorm <= 0.002 && resetState.maxNorm >= 0.998, "Double-clicking histogram must reset full time range");
  assert.equal(resetState.bufAfter, histCheck.bufBefore, "Double-click timeline reset must still trigger 0 GPU buffer re-uploads");
  await page.locator("#atlasTlClose").click();

  // C: 2D Voronoi Magnetic Hover & +-10px Offset Click
  await page.locator('[data-atlas-dim="2d"]').click();
  await page.waitForFunction(() => window.__CTRL__.getState().dimMode === "2d");
  await page.waitForTimeout(60);
  const magResult = await page.evaluate(async () => {
    const st = window.__CTRL__.getState();
    const c2 = document.getElementById("atlasCanvas2d");
    const rect = c2.getBoundingClientRect();
    const sx = st.screenCoords[0];
    const sy = st.screenCoords[1];
    // Offset +9px, +9px (~12.7px away from star center, strictly inside 22px Voronoi magnet)
    const cx = rect.left + sx + 9;
    const cy = rect.top + sy + 9;
    c2.dispatchEvent(new PointerEvent("pointermove", { clientX: cx, clientY: cy, pointerType: "mouse", bubbles: true }));
    await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
    const hov = st.hovered ? { kind: st.hovered.kind, magnetic: st.hovered.magnetic, id: st.hovered.id } : null;
    c2.dispatchEvent(new PointerEvent("pointerdown", { clientX: cx, clientY: cy, pointerId: 1, pointerType: "mouse", bubbles: true }));
    c2.dispatchEvent(new PointerEvent("pointerup", { clientX: cx, clientY: cy, pointerId: 1, pointerType: "mouse", bubbles: true }));
    await new Promise((r) => setTimeout(r, 30));
    return { hov, selectedKind: st.selected ? st.selected.kind : null };
  });
  assert.ok(magResult.hov && magResult.hov.kind === "memory", `+-9px offset hover must magnetically snap to nearest star, got ${JSON.stringify(magResult.hov)}`);
  assert.equal(magResult.selectedKind, "memory", "+-9px offset click must select the Voronoi-nearest star");

  assert.deepEqual(pageErrors, [], `Zero pageerrors permitted: ${pageErrors.join("\n")}`);
  await ctx.close();

  // A4: Verify real SwiftShader software rasterizer auto-engages eco tier (WebGL DPR=1, Bloom off) while preserving 2x crisp HUD
  const swBrowser = await playwright.chromium.launch({
    headless: true,
    args: ["--disable-dev-shm-usage", "--use-gl=angle", "--use-angle=swiftshader"],
  });
  try {
    const swCtx = await swBrowser.newContext({ viewport: { width: 1280, height: 800 }, deviceScaleFactor: 2 });
    const swPage = await swCtx.newPage();
    const swErrors = [];
    swPage.on("pageerror", (e) => swErrors.push(e.stack || e.message));
    await swPage.goto(`${baseUrl}/harness.html`, { waitUntil: "networkidle" });
    await swPage.waitForFunction(() => {
      const st = window.__CTRL__ && window.__CTRL__.getState();
      return st && st.dimMode === "3d" && st.renderer3d && st.renderer3d.getRenderStats().pointCount === 120;
    }, { timeout: 15000 });
    const swAudit = await swPage.evaluate(() => {
      const st = window.__CTRL__.getState();
      const stats = st.renderer3d.getRenderStats();
      const c3 = document.getElementById("atlasCanvas3d");
      const hud = document.getElementById("atlasHudCanvas3d");
      const stageRect = document.getElementById("atlasStage").getBoundingClientRect();
      return {
        isSoftware: stats.isSoftwareRenderer,
        rendererName: stats.rendererName,
        softwareDetected: st.softwareRendererDetected,
        perfTier: st.perfTier,
        bloomActive: stats.bloomActive,
        canvas3dW: c3.width,
        hudW: hud.width,
        stageW: Math.round(stageRect.width),
      };
    });
    assert.equal(swAudit.isSoftware, true, `SwiftShader must report isSoftwareRenderer=true, got ${swAudit.rendererName}`);
    assert.equal(swAudit.softwareDetected, true);
    assert.equal(swAudit.perfTier, "eco", `SwiftShader must auto-step to eco tier, got ${swAudit.perfTier}`);
    assert.equal(swAudit.bloomActive, false, "SwiftShader eco tier must disable Bloom");
    assert.equal(swAudit.canvas3dW, swAudit.stageW, `SwiftShader eco must cap WebGL2 DPR=1 (canvas=${swAudit.canvas3dW}, stage=${swAudit.stageW})`);
    assert.ok(swAudit.hudW >= swAudit.stageW * 2 - 2, `2D typography HUD stays crisp 2x HiDPI (${swAudit.hudW}) even when WebGL2 drops to DPR=1`);
    assert.deepEqual(swErrors, []);
    await swCtx.close();
  } finally {
    await swBrowser.close();
  }
});

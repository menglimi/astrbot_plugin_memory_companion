/* Memory Atlas — Native WebGL2 3D Engine (Clean-Room MIT) */
const _metaUrl = typeof import.meta !== "undefined" && import.meta.url ? new URL(import.meta.url) : null;
const _rel = (f) => (_metaUrl ? new URL(f + (_metaUrl.search || ""), _metaUrl).href : f);
const [S3, H3, G3, B3, E3] = await Promise.all([
  import(_rel("./atlas-3d-shaders.js")),
  import(_rel("./atlas-3d-hud.js")),
  import(_rel("./atlas-3d-geometry.js")),
  import(_rel("./atlas-3d-bloom.js")),
  import(_rel("./atlas-hulls-export.js")).catch(() => null),
]);

export const { POINT_VERT_SRC, POINT_FRAG_SRC, DUST_VERT_SRC, DUST_FRAG_SRC, SILK_VERT_SRC, SILK_FRAG_SRC, LINE_VERT_SRC, LINE_FRAG_SRC, RIBBON_VERT_SRC, RIBBON_FRAG_SRC, NEBULA_VERT_SRC, NEBULA_FRAG_SRC } = S3;
export const { perspectiveMatrix, lookAtMatrix, mulMat4, projectPoint3D, selectGraphEdges3D, SpatialPickGrid3D, resolveClusterFrames3D, buildSilkTemplateStrip, buildProceduralSpiralDust3D, buildVectorSilkEdges3D, resolveObsidianGoldColor, rotatePointByFrame, SILK_INSTANCE_STRIDE } = G3;
export const { cleanDisplayLabel, ScreenLabelGrid } = H3;
const { createHudLabelEngine, relaxLabelsContinuous, writeDomFallbackLabels } = H3;
const { createDualKawaseBloom, BLOOM_SHADER_SOURCES } = B3;
const {
  createInline3DLayoutWorker, computeBezierControl3D, pushSilkInstance,
  buildVectorScene3D, buildGraphScene3D, buildVectorHoverFocus3D,
  appendProbeSilkInstances3D, updateClusterUniformBuffers3D, collectTerritoryHullItems3D,
} = G3;

const { abs, min, max, sin, cos, atan2, hypot, sqrt, tan, exp, log2, round, PI } = Math;
const F32 = Float32Array, isA = Array.isArray, isFin = Number.isFinite, isFn = (f) => typeof f === "function";
const DEF_PAL = [[246, 214, 138], [186, 210, 246], [236, 188, 168]];
const rgb01 = (a) => (isA(a) && a.length >= 3 ? [a[0] / 255, a[1] / 255, a[2] / 255] : [0.78, 0.86, 0.96]);
const rgba4 = (c, a) => [c[0], c[1], c[2], a], clamp = (v, lo, hi) => max(lo, min(hi, v));
const mix3 = (a, b, f) => [a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f];
const easeInOutQuint = (t) => { const x = clamp(t, 0, 1); return x < 0.5 ? 16 * x * x * x * x * x : 1 - Math.pow(-2 * x + 2, 5) * 0.5; };
const isLeafT = (n) => !!n && (n.node_type === "memory" || n.node_type === "cue");
const perfNow = () => (typeof performance !== "undefined" ? performance.now() : Date.now());
const normStyle = (s) => (s === "crisp" || s === "all" ? "crisp" : s === "focus" ? "focus" : "ribbon");
const normColorway = (c) => { const k = String(c || "").toLowerCase(); return k === "archival_ivory" || k === "ivory" || k === "paper" ? "archival_ivory" : k === "obsidian_gold" || k === "obsidian" ? "obsidian_gold" : k === "spectrum" ? "spectrum" : "observatory"; };
const shortAngleDelta = (from, to) => ((((to - from) % (PI * 2)) + PI * 3) % (PI * 2)) - PI;
const OBS_BG_CENTER = new F32([0.0431, 0.0588, 0.1059]), OBS_BG_EDGE = new F32([0.0196, 0.0275, 0.0510]);
const OBSV_BG_CENTER = OBS_BG_CENTER, OBSV_BG_EDGE = OBS_BG_EDGE;

function compileProgram(gl, vSrc, fSrc) {
  const warn = (m, ...a) => typeof console !== "undefined" && console.warn && console.warn(m, ...a);
  const mk = (tp, src) => {
    const sh = gl.createShader(tp);
    if (!sh) throw new Error("无法创建 WebGL2 着色器");
    gl.shaderSource(sh, src); gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      const info = String(gl.getShaderInfoLog(sh) || "").trim(), lost = isFn(gl.isContextLost) && gl.isContextLost();
      warn("[MemoryAtlas3D] shader compile failed:", tp === gl.VERTEX_SHADER ? "VERTEX" : "FRAGMENT", info || (lost ? "(context lost)" : "(empty log)"));
      gl.deleteShader(sh);
      throw new Error(lost ? "WebGL2 上下文已失效" : info || "shader compile error");
    }
    return sh;
  };
  const vs = mk(gl.VERTEX_SHADER, vSrc), fs = mk(gl.FRAGMENT_SHADER, fSrc), p = gl.createProgram();
  gl.attachShader(p, vs); gl.attachShader(p, fs); gl.linkProgram(p); gl.deleteShader(vs); gl.deleteShader(fs);
  if (!gl.getProgramParameter(p, gl.LINK_STATUS)) {
    const info = String(gl.getProgramInfoLog(p) || "").trim();
    warn("[MemoryAtlas3D] program link failed:", info || "(empty log)");
    gl.deleteProgram(p);
    throw new Error(info || "program link error");
  }
  return p;
}

function appendRibbon(outInst, a, b, cA, cB, bowF, hw, seed, sA = -1, sB = -1) {
  pushSilkInstance(outInst, a, computeBezierControl3D(a, b, bowF || 0.16, 0), b, cA, cB, hw || 0.85, seed, sA, sB);
}

export function create(options) {
  const opts = options || {}, canvas = opts.canvas;
  if (!canvas || !isFn(canvas.getContext)) throw new Error("WebGL2 画布不可用");
  const gl = canvas.getContext("webgl2", {
    antialias: true, alpha: true, depth: true, premultipliedAlpha: true,
    preserveDrawingBuffer: false, powerPreference: "high-performance",
  });
  if (!gl || (isFn(gl.isContextLost) && gl.isContextLost())) {
    throw new Error(gl ? "WebGL2 上下文已失效" : "当前浏览器或 WebView 未启用 WebGL2");
  }

  const hasInst = isFn(gl.drawArraysInstanced) && isFn(gl.vertexAttribDivisor);
  const ptProg = compileProgram(gl, POINT_VERT_SRC, POINT_FRAG_SRC);
  const dustProg = compileProgram(gl, DUST_VERT_SRC, DUST_FRAG_SRC);
  const lnProg = compileProgram(gl, LINE_VERT_SRC, LINE_FRAG_SRC);
  const silkProg = compileProgram(gl, SILK_VERT_SRC, SILK_FRAG_SRC);
  const nbProg = compileProgram(gl, NEBULA_VERT_SRC, NEBULA_FRAG_SRC);
  const bloom = createDualKawaseBloom(gl);

  const uLoc = (p, ns) => Object.fromEntries(ns.map((n) => [n, gl.getUniformLocation(p, n)]));
  const ptU = uLoc(ptProg, ["uMVP", "uDpr", "uTime", "uPointScale", "uViewportScale", "uIsLight", "uIsClassic", "uHdrScale", "uSpikeStrength", "uAccent", "uSurface", "uTimeMin", "uTimeCutoff", "uBirthWindow", "uFocalDist", "uSemanticLod", "uClusterCenter", "uClusterNormal", "uClusterPhase"]);
  const dustU = uLoc(dustProg, ["uMVP", "uDpr", "uDustAlpha", "uViewportScale", "uTime", "uCamDist", "uClusterCenter", "uClusterNormal", "uClusterPhase"]);
  const lnU = uLoc(lnProg, ["uMVP", "uCamPos", "uLodDist"]);
  const silkU = uLoc(silkProg, ["uMVP", "uCamPos", "uViewport", "uLodDist", "uTime", "uIsLight", "uPulseOn", "uAlphaScale", "uWidthScale", "uUseFilamentFade", "uHdrBoost", "uHaloScale", "uClusterCenter", "uClusterNormal", "uClusterPhase"]);
  const nbU = uLoc(nbProg, ["uProj", "uView", "uCamDist", "uIsLight", "uIsClassic", "uNebulaAlpha"]);

  const tpl36 = buildSilkTemplateStrip(36), tpl20 = buildSilkTemplateStrip(20), tpl48 = buildSilkTemplateStrip(48);
  const bufs = Array.from({ length: 17 }, () => gl.createBuffer());
  const [pBuf, cBuf, sBuf, aBuf, kBuf, tBuf, clSlotBuf, dustBuf, lpBuf, lcBuf, nbBuf, tpl36Buf, tpl20Buf, tpl48Buf, brInstBuf, filInstBuf, focInstBuf] = bufs;
  const vaos = Array.from({ length: 7 }, () => gl.createVertexArray());
  const [ptVao, dustVao, lnVao, nbVao, brSilkVao, filSilkVao, focSilkVao] = vaos;
  const bV = (v) => gl.bindVertexArray(v);
  const bindA = (b, loc, sz, st = 0, of = 0, div = 0) => {
    gl.bindBuffer(gl.ARRAY_BUFFER, b); gl.enableVertexAttribArray(loc); gl.vertexAttribPointer(loc, sz, gl.FLOAT, false, st, of);
    if (hasInst && div > 0) gl.vertexAttribDivisor(loc, div);
  };
  const setupSilkVao = (vao, tB, tD, iB) => {
    gl.bindBuffer(gl.ARRAY_BUFFER, tB); gl.bufferData(gl.ARRAY_BUFFER, tD, gl.STATIC_DRAW);
    bV(vao); bindA(tB, 0, 2, 8, 0, 0);
    const st = SILK_INSTANCE_STRIDE * 4;
    bindA(iB, 1, 3, st, 0, 1); bindA(iB, 2, 3, st, 12, 1); bindA(iB, 3, 3, st, 24, 1);
    bindA(iB, 4, 4, st, 36, 1); bindA(iB, 5, 4, st, 52, 1); bindA(iB, 6, 4, st, 68, 1);
  };

  bV(ptVao); bindA(pBuf, 0, 3); bindA(cBuf, 1, 3); bindA(sBuf, 2, 1); bindA(aBuf, 3, 1); bindA(kBuf, 4, 1); bindA(tBuf, 5, 1); bindA(clSlotBuf, 6, 1);
  bV(dustVao); bindA(dustBuf, 0, 3, 36, 0); bindA(dustBuf, 1, 3, 36, 12); bindA(dustBuf, 2, 3, 36, 24);
  bV(lnVao); bindA(lpBuf, 0, 3); bindA(lcBuf, 1, 4);
  bV(nbVao); bindA(nbBuf, 0, 4, 44, 0); bindA(nbBuf, 1, 4, 44, 16); bindA(nbBuf, 2, 3, 44, 32);
  setupSilkVao(brSilkVao, tpl36Buf, tpl36.data, brInstBuf);
  setupSilkVao(filSilkVao, tpl20Buf, tpl20.data, filInstBuf);
  setupSilkVao(focSilkVao, tpl48Buf, tpl48.data, focInstBuf);
  bV(null);

  const worker = createInline3DLayoutWorker(), pickGrid = new SpatialPickGrid3D(28), hudEngine = createHudLabelEngine(cleanDisplayLabel, rotatePointByFrame), seenTxt = new Set();
  const S = {
    disposed: false, w: max(200, opts.width || 800), h: max(200, opts.height || 560), dpr: opts.dpr || 1,
    stageTheme: opts.stageTheme || (opts.tokens && opts.tokens.isLight ? "light" : "dark"),
    starColorway: normColorway(opts.starColorway),
    tokens: opts.tokens || { isLight: false, accent: [188, 218, 245], gold: [244, 199, 107], surface: [15, 20, 34], space1: [5, 7, 13], clusterPalette: DEF_PAL },
    redM: !!opts.reducedMotion, mot: opts.motionEnabled !== false, nbOn: opts.showNebula !== false, nbA: opts.showNebula === false ? 0 : 1,
    hullsOn: opts.showHulls !== false, hullA: opts.showHulls === false ? 0 : 1, hullRen: null, hullMod: opts.hullsModule || E3 || null,
    tier: opts.perfTier || "balanced", eDen: "backbone", eSty: normStyle(opts.edgeStyle), eBri: clamp(Number(opts.edgeBrightness) || 1, 0.4, 1.8),
    hCl: null, hovId: "", hovIdx: -1, mode: "vector", vData: null, vMask: null, colorBy: "cluster", gData: null, visIds: null, sel: null, probe: null, pHov: "", wGen: 0,
    yaw: 0.48, pitch: 0.34, dist: 3.15, tYaw: 0.48, tPitch: 0.34, tDist: 3.15, tgt: [0, 0, 0],
    savedCam: null, velYaw: 0, velPitch: 0, velPanX: 0, velPanY: 0, lastDragMs: 0, lastInteractMs: perfNow(),
    fly: null, lastMs: 0, pMat: new F32(16), vMat: new F32(16), mvp: new F32(16),
    eye: new F32([0, 0, 3.15]), vp3: new F32([800, 560, 1]), up3: [0, 1, 0], acc3: new F32(3), surf3: new F32(3), bgC3: new F32(OBSV_BG_CENTER), bgE3: new F32(OBSV_BG_EDGE),
    drX: 0, drY: 0, tDrX: 0, tDrY: 0,
    ptCnt: 0, ptPos: new F32(0), ptTime: new F32(0), ptSlot: new F32(0), ptMeta: [], clVis: new Map(),
    clFrames: [], clIdToSlot: new Map(), clCenterBuf: new F32(256), clNormalBuf: new F32(256), clPhases: new F32(64),
    frozenSlot: -1, dustCnt: 0, lnCnt: 0, brCnt: 0, filCnt: 0, focCnt: 0, nbCnt: 0, connClCnt: 0, isoClCnt: 0,
    bufUploads: 0, dataStamp: 0, camStamp: "", instancedDrawCalls: 0, lastBloomActive: false, lastBloomStrength: 0, lastSpikeStrength: 0, lastBlendMode: "alpha",
    tlMin: -1, tlMax: 2.0, tlBirth: 0.0, focusWorldX: NaN, focusWorldY: NaN, focusWorldZ: NaN, focusClusterSlot: -1,
    pickMs: 0, lblPool: [], drag: false, hoveringHit: false, pan: false, moved: false,
    lx: 0, ly: 0, sx: 0, sy: 0, ptrs: new Map(), pDist: 0, lastCompYaw: NaN,
  };

  const wake = () => { if (isFn(opts.onNeedFrame)) opts.onNeedFrame(); };
  const touchInteract = () => { S.lastInteractMs = S.lastMs > 0 ? S.lastMs : perfNow(); };
  const syncTok = () => {
    S.acc3.set(rgb01(S.tokens.accent)); S.surf3.set(rgb01(S.tokens.surface));
    const bg = S.tokens.bg, s2 = S.tokens.space2, ok = (a) => isA(a) && a.length >= 3 && (S.tokens.isLight || a[0] + a[1] + a[2] < 90);
    S.bgE3.set(ok(bg) ? rgb01(bg) : OBSV_BG_EDGE);
    S.bgC3.set(ok(s2) ? rgb01(s2) : OBSV_BG_CENTER);
  };
  const palRgb255 = (id) => { const p = S.tokens.clusterPalette || DEF_PAL, c = p[abs(id || 0) % p.length]; return isA(c) && c.length >= 3 ? c : [244, 212, 138]; };
  const palCol = (id) => rgb01(palRgb255(id));
  const nodeRgb255 = (tp) => { const t = S.tokens, nc = t.nodeColors || {}; return nc[tp] || (tp === "person" ? t.gold : tp === "topic" ? t.relation : tp === "group" ? t.group : tp === "memory" ? t.private : t.accent) || [188, 218, 245]; };
  const filCol = (c, isL) => (isL ? mix3(c, [0.10, 0.16, 0.28], 0.14) : mix3(c, [0.97, 0.98, 1], 0.24));
  const proj = (x, y, z) => projectPoint3D(x, y, z, S.mvp, S.w, S.h);
  const cls = (k, on) => canvas.classList && canvas.classList.toggle(k, on);

  const saveCamVantage = () => { if (!S.savedCam) S.savedCam = { tgt: S.tgt.slice(), dist: S.dist, yaw: S.yaw, pitch: S.pitch }; };
  const setFly = (toT, toD, dur, optYaw, optPitch, savePrev) => {
    if (savePrev) saveCamVantage();
    touchInteract();
    let destYaw = S.yaw, destPitch = S.pitch;
    if (isFin(optYaw)) destYaw = S.yaw + shortAngleDelta(S.yaw, optYaw);
    else if (hypot(toT[0], toT[2]) > 0.08) destYaw = S.yaw + shortAngleDelta(S.yaw, atan2(toT[0], toT[2]) + 0.16);
    destPitch = isFin(optPitch) ? clamp(optPitch, -1.35, 1.35) : clamp(0.24 + toT[1] * 0.34, -0.52, 0.78);
    S.velYaw = S.velPitch = S.velPanX = S.velPanY = 0;
    if (S.redM) { S.fly = null; S.tgt = toT.slice(); S.dist = S.tDist = toD; S.yaw = S.tYaw = destYaw; S.pitch = S.tPitch = destPitch; }
    else S.fly = { fT: S.tgt.slice(), tT: toT.slice(), fD: S.dist, tD: toD, fY: S.yaw, tY: destYaw, fP: S.pitch, tP: destPitch, s: S.lastMs > 0 ? S.lastMs : perfNow(), d: dur || 680 };
    wake();
  };
  const restoreCamVantage = (animated = true) => {
    if (!S.savedCam) return false;
    const b = S.savedCam; S.savedCam = null;
    if (animated && !S.redM) setFly(b.tgt, b.dist, 640, b.yaw, b.pitch, false);
    else { S.fly = null; S.tgt = b.tgt.slice(); S.dist = S.tDist = b.dist; S.yaw = S.tYaw = b.yaw; S.pitch = S.tPitch = b.pitch; hudEngine.invalidate(); wake(); }
    return true;
  };
  syncTok();

  if (worker) {
    worker.onmessage = (ev) => {
      if (S.disposed) return;
      const m = ev.data || {};
      if (m.generation !== S.wGen || S.mode !== "graph" || !S.gData || !m.positions || !m.positions.length) return;
      const nodes = S.gData.nodes || [], ref = m.positions;
      for (let i = 0; i < nodes.length && i * 3 + 2 < ref.length; i++) { nodes[i].x = ref[i * 3]; nodes[i].y = ref[i * 3 + 1]; nodes[i].z = ref[i * 3 + 2]; }
      uploadGraph(); wake();
    };
  }

  function updateDrawerOff() {
    S.tDrX = S.tDrY = 0;
    const d = typeof document !== "undefined" ? document.getElementById("drawer") : null;
    if (!d || !d.classList.contains("is-open")) { if (S.redM) S.drX = S.drY = 0; return; }
    if (S.w >= 900) S.tDrX = ((d.getBoundingClientRect().width || 400) / S.w) * 0.55;
    else if (S.w < 768) S.tDrY = -((d.getBoundingClientRect().height || S.h * 0.5) / S.h) * 0.45;
    if (S.redM) { S.drX = S.tDrX; S.drY = S.tDrY; }
  }
  function resize(w, h, dpr) {
    S.w = max(200, round(w || S.w)); S.h = max(200, round(h || S.h));
    S.dpr = min(S.w < 768 ? 1.5 : 2, dpr || S.dpr || 1);
    const bw = round(S.w * S.dpr), bh = round(S.h * S.dpr);
    canvas.width = bw; canvas.height = bh;
    if (opts.hudCanvas) { opts.hudCanvas.width = bw; opts.hudCanvas.height = bh; }
    S.vp3[0] = S.w; S.vp3[1] = S.h; S.vp3[2] = S.dpr;
    gl.viewport(0, 0, bw, bh); bloom.resize(bw, bh);
    updateDrawerOff(); pickGrid.invalidate(); hudEngine.invalidate(); touchInteract(); wake();
  }
  resize(S.w, S.h, S.dpr);

  function camEye() {
    const cp = cos(S.pitch);
    S.eye[0] = S.tgt[0] + S.dist * cp * sin(S.yaw); S.eye[1] = S.tgt[1] + S.dist * sin(S.pitch); S.eye[2] = S.tgt[2] + S.dist * cp * cos(S.yaw);
    return S.eye;
  }

  function ptColor(vs, i, isCore, fInfo) {
    const t = S.tokens, c = vs.columns;
    if (S.colorBy === "cluster") {
      if (!t.isLight && S.starColorway === "obsidian_gold") {
        const cid = c.c ? c.c[i] : 0, idMap = (fInfo && fInfo.idToSlot) || S.clIdToSlot, fArr = (fInfo && fInfo.frames) || S.clFrames;
        const sl = idMap.get(cid), f = sl !== undefined ? fArr[sl] : null;
        const rN = f ? clamp(hypot((c.x[i] || 0) - f.cx, (c.y[i] || 0) - f.cy, (c.z[i] || 0) - f.cz) / max(0.04, f.diskRadius), 0, 1.1) : 0.45;
        return resolveObsidianGoldColor(rN, sl !== undefined ? sl : cid, isCore);
      }
      return palCol(c.c[i]);
    }
    if (S.colorBy === "time") {
      const lo = (vs.timeline && vs.timeline.min_ts) || 0, hi = (vs.timeline && vs.timeline.max_ts) || 0, ts = (c.ts && c.ts[i]) || 0;
      return mix3(rgb01(t.fact), rgb01(t.gold), hi > lo && ts > 0 ? clamp((ts - lo) / (hi - lo), 0, 1) : 0.5);
    }
    if (S.colorBy === "emotion") { const em = (vs.emotion_dict || [])[c.em[i]] || "none"; return rgb01(em === "warm" ? t.gold : em === "scar" ? t.danger : em === "vulnerable" ? t.external : t.text3); }
    const sc = (vs.scope_dict || [])[c.s[i]] || "unknown";
    return rgb01(sc === "private" ? t.private : sc === "group" ? t.group : sc === "personal" ? t.personal : t.external);
  }

  const upBuf = (b, arr) => { S.bufUploads += 1; gl.bindBuffer(gl.ARRAY_BUFFER, b); gl.bufferData(gl.ARRAY_BUFFER, arr, gl.STATIC_DRAW); };
  const upPts = (pos, col, sz, al, kd, tm, slotArr, meta) => {
    S.ptCnt = meta.length; S.ptPos = new F32(pos); S.ptTime = new F32(tm); S.ptSlot = new F32(slotArr); S.ptMeta = meta; S.dataStamp += 1;
    upBuf(pBuf, S.ptPos); upBuf(cBuf, new F32(col)); upBuf(sBuf, new F32(sz)); upBuf(aBuf, new F32(al)); upBuf(kBuf, new F32(kd)); upBuf(tBuf, S.ptTime); upBuf(clSlotBuf, S.ptSlot);
    pickGrid.invalidate(); hudEngine.invalidate();
  };
  const upDust = (d) => { S.dustCnt = d.count; upBuf(dustBuf, d.data); };
  const upLns = (lP, lC) => { S.lnCnt = (lP.length / 3) | 0; upBuf(lpBuf, new F32(lP)); upBuf(lcBuf, new F32(lC)); };
  const upSilk = (br, fil, foc) => {
    S.brCnt = (br.length / SILK_INSTANCE_STRIDE) | 0; S.filCnt = (fil.length / SILK_INSTANCE_STRIDE) | 0; S.focCnt = (foc.length / SILK_INSTANCE_STRIDE) | 0;
    upBuf(brInstBuf, new F32(br)); upBuf(filInstBuf, new F32(fil)); upBuf(focInstBuf, new F32(foc));
  };
  const upHoverFocus = () => {
    if (S.mode !== "vector" || !S.vData || S.sel || S.tlMin > -0.5 || S.tlMax < 1.5) return;
    const isL = !!S.tokens.isLight || S.starColorway === "archival_ivory", fInfo = { frames: S.clFrames, idToSlot: S.clIdToSlot };
    const foc = buildVectorHoverFocus3D(S.vData, S.vMask, fInfo, { isL, eco: S.tier === "eco", bri: S.eBri, hovI: S.hovIdx, colorway: S.starColorway }, { filCol, ptColor: (v, idx) => ptColor(v, idx, false, fInfo), rgba4 });
    appendProbeSilkInstances3D(foc, S.probe, S.vData, S.clIdToSlot, S.acc3, S.pHov);
    S.focCnt = (foc.length / SILK_INSTANCE_STRIDE) | 0;
    upBuf(focInstBuf, new F32(foc));
  };
  const upNb = (nV) => { S.nbCnt = (nV.length / 11) | 0; upBuf(nbBuf, new F32(nV)); };
  const syncHulls = () => {
    if (S.disposed || !S.hullMod || !isFn(S.hullMod.createTerritoryRingRenderer3D)) return;
    if (!S.hullRen) S.hullRen = S.hullMod.createTerritoryRingRenderer3D(gl);
    const isL = !!(S.tokens && S.tokens.isLight) || S.starColorway === "archival_ivory";
    S.hullRen.update(collectTerritoryHullItems3D(S), { isLight: isL, palette: S.tokens.clusterPalette || DEF_PAL });
  };

  function uploadVector() {
    S.focusWorldX = S.focusWorldY = S.focusWorldZ = NaN; S.focusClusterSlot = -1;
    const sc = buildVectorScene3D(S, { palCol, filCol, ptColor, rgba4, cleanDisplayLabel });
    if (!sc) { S.ptCnt = S.dustCnt = S.lnCnt = S.brCnt = S.filCnt = S.focCnt = S.nbCnt = S.connClCnt = S.isoClCnt = 0; S.ptPos = new F32(0); S.ptTime = new F32(0); S.ptSlot = new F32(0); S.ptMeta = []; S.clFrames = []; pickGrid.invalidate(); hudEngine.invalidate(); syncHulls(); return; }
    S.clFrames = sc.frameInfo.frames; S.clIdToSlot = sc.frameInfo.idToSlot; S.clVis = sc.clVis;
    S.focusWorldX = sc.focusX; S.focusWorldY = sc.focusY; S.focusWorldZ = sc.focusZ; S.focusClusterSlot = sc.focusSlot;
    S.connClCnt = sc.silk.connectedClusterCount || 0; S.isoClCnt = sc.silk.isolatedClusterCount || 0;
    upPts(sc.pos, sc.col, sc.sz, sc.al, sc.kd, sc.tm, sc.slotArr, sc.meta);
    upNb(sc.nV); upLns(sc.silk.lP, sc.silk.lC); upSilk(sc.silk.bridgeInst, sc.silk.filamentInst, sc.silk.focusInst); upDust(sc.dust); syncHulls();
  }

  function uploadGraph() {
    S.focusWorldX = S.focusWorldY = S.focusWorldZ = NaN; S.focusClusterSlot = -1; S.clFrames = []; S.dustCnt = 0;
    const sc = buildGraphScene3D(S, { palCol, filCol, rgb01, rgba4, cleanDisplayLabel });
    if (!sc) { S.ptCnt = S.lnCnt = S.brCnt = S.filCnt = S.focCnt = S.nbCnt = 0; S.ptPos = new F32(0); S.ptTime = new F32(0); S.ptSlot = new F32(0); S.ptMeta = []; pickGrid.invalidate(); hudEngine.invalidate(); syncHulls(); return; }
    S.focusWorldX = sc.focusX; S.focusWorldY = sc.focusY; S.focusWorldZ = sc.focusZ;
    upPts(sc.pos, sc.col, sc.sz, sc.al, sc.kd, sc.tm, sc.slotArr, sc.meta);
    upNb(sc.nV); upLns(sc.gSilk.lP, sc.gSilk.lC); upSilk(sc.gSilk.brInst, sc.gSilk.filInst, sc.gSilk.focInst); syncHulls();
  }

  const _lblXf = (x, y) => "translate3d(" + x.toFixed(1) + "px," + y.toFixed(1) + "px,0) translate(-50%,-100%)";
  const writeDomFallback = (visible) => writeDomFallbackLabels(opts.overlayLabels, S.lblPool, visible, _lblXf);

  function needsFrame() {
    if (S.disposed) return 0;
    const vel = abs(S.tYaw - S.yaw) + abs(S.tPitch - S.pitch) + abs(S.tDist - S.dist);
    const drVel = abs(S.tDrX - S.drX) + abs(S.tDrY - S.drY);
    const glide = abs(S.velYaw) + abs(S.velPitch) + abs(S.velPanX) + abs(S.velPanY);
    if (S.fly || S.drag || vel > 1e-5 || drVel > 1e-4 || glide > 1e-4 || abs((S.nbOn ? 1 : 0) - S.nbA) > 1e-3 || abs((S.hullsOn ? 1 : 0) - S.hullA) > 1e-3 || S.hudSettle) return 1;
    if (S.mode !== "vector" || !S.mot || S.redM) return 0;
    if (S.sel || S.hoveringHit) return S.clFrames.length > 1 ? 33 : 0;
    return 33;
  }

  const u1 = (u, v) => { if (u !== null && u !== undefined) gl.uniform1f(u, v); };
  const u1fv = (u, v) => { if (u !== null && u !== undefined && isFn(gl.uniform1fv)) gl.uniform1fv(u, v); };
  const u4fv = (u, v) => { if (u !== null && u !== undefined && isFn(gl.uniform4fv)) gl.uniform4fv(u, v); };
  const uM = (u, m) => { if (u !== null && u !== undefined) gl.uniformMatrix4fv(u, false, m); };
  const u3 = (u, v) => { if (u !== null && u !== undefined) gl.uniform3fv(u, v); };
  const drawVao = (v, mode, cnt) => { bV(v); gl.drawArrays(mode, 0, cnt); bV(null); };
  const drawSilk = (vao, vCnt, iCnt, filF, aSc, wSc, hdr) => {
    if (iCnt <= 0) return;
    u1(silkU.uUseFilamentFade, filF ? 1 : 0); u1(silkU.uAlphaScale, aSc); u1(silkU.uWidthScale, wSc); u1(silkU.uHdrBoost, hdr);
    bV(vao);
    const m = gl.TRIANGLE_STRIP !== undefined ? gl.TRIANGLE_STRIP : 5;
    if (hasInst) { gl.drawArraysInstanced(m, 0, vCnt, iCnt); S.instancedDrawCalls += 1; } else gl.drawArrays(m, 0, vCnt);
    bV(null);
  };

  function render(nowMs) {
    if (S.disposed) return;
    const dt = S.lastMs > 0 ? clamp((nowMs - S.lastMs) / 1000, 0, 0.05) : 0; S.lastMs = nowMs;
    const nbT = S.nbOn ? 1 : 0, hT = S.hullsOn ? 1 : 0;
    if (S.nbA !== nbT) { if (S.redM) S.nbA = nbT; else { const stp = max(dt, 0.016) / 0.26; S.nbA = nbT > S.nbA ? min(1, S.nbA + stp) : max(0, S.nbA - stp); } }
    if (S.hullA !== hT) { if (S.redM) S.hullA = hT; else { const stp = max(dt, 0.016) / 0.26; S.hullA = hT > S.hullA ? min(1, S.hullA + stp) : max(0, S.hullA - stp); } }
    const drD = S.redM ? 1 : 1 - exp(-max(dt, 0.016) * 11);
    S.drX += (S.tDrX - S.drX) * drD; S.drY += (S.tDrY - S.drY) * drD;
    if (abs(S.tDrX - S.drX) < 1e-4) S.drX = S.tDrX;
    if (abs(S.tDrY - S.drY) < 1e-4) S.drY = S.tDrY;

    if (S.fly) {
      const a = S.fly, p = clamp((nowMs - a.s) / a.d, 0, 1), e = easeInOutQuint(p);
      for (let k = 0; k < 3; k++) S.tgt[k] = a.fT[k] + (a.tT[k] - a.fT[k]) * e;
      S.dist = S.tDist = a.fD + (a.tD - a.fD) * e; S.yaw = S.tYaw = a.fY + (a.tY - a.fY) * e; S.pitch = S.tPitch = a.fP + (a.tP - a.fP) * e;
      if (p >= 1) S.fly = null;
    } else {
      if (!S.drag && !S.redM && dt > 0) {
        const isG = S.mode === "graph", gDecay = exp(-dt * (isG ? 9.5 : 6.5)), vMin = isG ? 1e-3 : 1e-4;
        if (abs(S.velYaw) > vMin || abs(S.velPitch) > vMin) {
          S.tYaw += S.velYaw * dt; S.tPitch = clamp(S.tPitch + S.velPitch * dt, -1.42, 1.42);
          S.velYaw *= gDecay; S.velPitch *= gDecay;
          if (abs(S.velYaw) <= vMin) S.velYaw = 0; if (abs(S.velPitch) <= vMin) S.velPitch = 0;
        } else if (isG) { S.velYaw = S.velPitch = 0; }
        if (abs(S.velPanX) > vMin || abs(S.velPanY) > vMin) {
          const ps = S.dist * 0.0019; S.tgt[0] -= cos(S.yaw) * S.velPanX * dt * ps; S.tgt[2] += sin(S.yaw) * S.velPanX * dt * ps; S.tgt[1] += S.velPanY * dt * ps;
          S.velPanX *= gDecay; S.velPanY *= gDecay;
          if (abs(S.velPanX) <= vMin) S.velPanX = 0; if (abs(S.velPanY) <= vMin) S.velPanY = 0;
        } else if (isG) { S.velPanX = S.velPanY = 0; }
      }
      const dm = S.redM ? 1 : 1 - exp(-max(dt, 0.016) * (S.mode === "graph" ? 13.5 : 10.5));
      S.yaw += (S.tYaw - S.yaw) * dm; S.pitch += (S.tPitch - S.pitch) * dm; S.dist += (S.tDist - S.dist) * dm;
      if (abs(S.tYaw - S.yaw) < 1e-6) S.yaw = S.tYaw; if (abs(S.tPitch - S.pitch) < 1e-6) S.pitch = S.tPitch; if (abs(S.tDist - S.dist) < 1e-6) S.dist = S.tDist;
      if (S.mode === "vector" && S.mot && !S.redM && !S.drag && !S.hoveringHit && !S.sel) { const dy = dt * 0.013; S.yaw += dy; S.tYaw += dy; }
    }

    const eye = camEye(), isL = !!(S.tokens && S.tokens.isLight) || S.starColorway === "archival_ivory";
    perspectiveMatrix(PI / 3.4, S.w / max(1, S.h), 0.02, 42, S.drX, S.drY, S.pMat);
    lookAtMatrix(eye, S.tgt, S.up3, S.vMat); mulMat4(S.pMat, S.vMat, S.mvp);
    updateClusterUniformBuffers3D(S, dt);
    S.camStamp = `${S.dataStamp}|${S.w}|${S.h}|${S.yaw.toFixed(4)}|${S.pitch.toFixed(4)}|${S.dist.toFixed(4)}|${S.tgt[0].toFixed(3)}|${S.tgt[1].toFixed(3)}|${S.tgt[2].toFixed(3)}|${S.tlMin.toFixed(3)}|${S.tlMax.toFixed(3)}|${S.clFrames.length ? S.clPhases[0].toFixed(3) : "0"}`;

    const isObsv = !isL && S.starColorway === "observatory";
    const isSpec = !isL && S.starColorway === "spectrum";
    const vpScale = clamp(sqrt((S.w * S.h) / 921600), 0.5, 1);
    const spikeStr = isL || isObsv ? 0.0 : (isSpec ? 0.45 : 0.85);
    const bloomBase = isL || isObsv ? 0.0 : isSpec ? (S.tier === "high" || S.tier === "turbo" ? 0.16 : 0.12) : (S.tier === "high" || S.tier === "turbo" ? 0.26 : 0.22);
    const bloomStr = bloomBase * (0.72 + 0.28 * vpScale);
    const useBloom = !isL && !isObsv && S.tier !== "eco" && bloom.isAvailable();
    const bgCen = isObsv ? S.bgC3 : OBS_BG_CENTER, bgEdg = isObsv ? S.bgE3 : OBS_BG_EDGE;
    S.lastBloomActive = useBloom; S.lastBloomStrength = useBloom ? bloomStr : 0; S.lastSpikeStrength = spikeStr;
    const bw = round(S.w * S.dpr), bh = round(S.h * S.dpr);
    if (useBloom) { bloom.resize(bw, bh); bloom.beginScene(); }
    else {
      gl.viewport(0, 0, bw, bh);
      if (isL) gl.clearColor(0, 0, 0, 0); else gl.clearColor(bgEdg[0], bgEdg[1], bgEdg[2], 1.0);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
      if (!isL && isFn(bloom.drawBackdrop)) bloom.drawBackdrop(bgCen, bgEdg);
    }

    gl.enable(gl.BLEND); if (isFn(gl.disable)) gl.disable(gl.DEPTH_TEST); gl.depthMask(false);
    const setAlphaBlend = () => { if (isFn(gl.blendFuncSeparate) && gl.ONE !== undefined) gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA); else gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA); };
    setAlphaBlend();

    const triMode = gl.TRIANGLES !== undefined ? gl.TRIANGLES : 4, tSec = nowMs * 0.001, pulseOn = !isL && !isObsv && S.mot && !S.redM && S.tier !== "eco" ? 1 : 0;
    if (S.nbCnt > 0 && S.nbA > 0.002) {
      gl.useProgram(nbProg); uM(nbU.uProj, S.pMat); uM(nbU.uView, S.vMat); u1(nbU.uCamDist, S.dist); u1(nbU.uIsLight, isL ? 1 : 0); u1(nbU.uIsClassic, isObsv ? 1 : 0); u1(nbU.uNebulaAlpha, S.nbA * S.nbA * (3 - 2 * S.nbA));
      drawVao(nbVao, triMode, S.nbCnt);
    }
    if (S.hullRen && S.hullA > 0.002) {
      S.hullRen.draw(S.mvp, { opacity: S.hullA * S.hullA * (3 - 2 * S.hullA), isLight: isL });
    }
    if (isL || isObsv) { S.lastBlendMode = "alpha"; }
    else { S.lastBlendMode = "additive"; gl.blendFunc(gl.SRC_ALPHA, gl.ONE); }
    if (S.lnCnt > 0) {
      gl.useProgram(lnProg); uM(lnU.uMVP, S.mvp); u3(lnU.uCamPos, eye); u1(lnU.uLodDist, max(2.8, S.dist * 2.5));
      drawVao(lnVao, gl.LINES, S.lnCnt);
    }
    if (S.brCnt > 0 || S.filCnt > 0 || S.focCnt > 0) {
      gl.useProgram(silkProg);
      uM(silkU.uMVP, S.mvp); u3(silkU.uCamPos, eye); u3(silkU.uViewport, S.vp3);
      u1(silkU.uLodDist, max(2.8, S.dist * 2.6)); u1(silkU.uTime, tSec); u1(silkU.uIsLight, isL ? 1 : 0); u1(silkU.uPulseOn, pulseOn); u1(silkU.uHaloScale, isL ? 0.15 : isObsv ? 0.32 : 1.0);
      u4fv(silkU.uClusterCenter, S.clCenterBuf); u4fv(silkU.uClusterNormal, S.clNormalBuf); u1fv(silkU.uClusterPhase, S.clPhases);
      const brProx = S.mode === "vector" ? clamp((S.dist - 0.55) / 1.45, 0.42, 1.0) : 1.0;
      const ambA = isObsv ? 0.88 : 1, ambW = isObsv ? 0.82 : 1;
      if (S.filCnt > 0) drawSilk(filSilkVao, tpl20.vertexCount, S.filCnt, S.mode === "vector", ambA, ambW, 1);
      if (S.brCnt > 0) drawSilk(brSilkVao, tpl36.vertexCount, S.brCnt, false, brProx * ambA, ambW, 1);
      if (S.focCnt > 0) drawSilk(focSilkVao, tpl48.vertexCount, S.focCnt, false, 1, isObsv ? 0.88 : 1, useBloom ? 1.42 : 1);
    }
    if (!isL && S.dustCnt > 0 && S.nbA > 0.002) {
      gl.useProgram(dustProg);
      uM(dustU.uMVP, S.mvp); u1(dustU.uDpr, S.dpr); u1(dustU.uDustAlpha, S.nbA * S.nbA * (3 - 2 * S.nbA)); u1(dustU.uViewportScale, vpScale); u1(dustU.uTime, tSec); u1(dustU.uCamDist, S.dist);
      u4fv(dustU.uClusterCenter, S.clCenterBuf); u4fv(dustU.uClusterNormal, S.clNormalBuf); u1fv(dustU.uClusterPhase, S.clPhases);
      drawVao(dustVao, gl.POINTS, S.dustCnt);
    }
    if (S.ptCnt > 0) {
      const semLod = S.mode === "graph" ? clamp((2.55 - S.dist) / 1.35, 0, 1) : 1.0;
      gl.useProgram(ptProg);
      uM(ptU.uMVP, S.mvp); u1(ptU.uDpr, S.dpr); u1(ptU.uTime, tSec); u1(ptU.uPointScale, isL ? 1.32 : 1.34); u1(ptU.uViewportScale, vpScale);
      u1(ptU.uIsLight, isL ? 1 : 0); u1(ptU.uIsClassic, isObsv ? 1 : 0); u1(ptU.uHdrScale, useBloom ? (isSpec ? 1.16 : 1.24) : 1); u1(ptU.uSpikeStrength, spikeStr);
      u3(ptU.uAccent, S.acc3); u3(ptU.uSurface, S.surf3);
      u1(ptU.uTimeMin, S.mode === "vector" ? S.tlMin : -1); u1(ptU.uTimeCutoff, S.mode === "vector" ? S.tlMax : 2);
      u1(ptU.uBirthWindow, S.mode === "vector" ? S.tlBirth : 0); u1(ptU.uFocalDist, S.dist); u1(ptU.uSemanticLod, semLod);
      u4fv(ptU.uClusterCenter, S.clCenterBuf); u4fv(ptU.uClusterNormal, S.clNormalBuf); u1fv(ptU.uClusterPhase, S.clPhases);
      drawVao(ptVao, gl.POINTS, S.ptCnt);
    }
    if (useBloom) bloom.endAndComposite(bgCen, bgEdg, bloomStr);
    gl.depthMask(true);

    S.hudSettle = !!hudEngine.update(S, nowMs, dt || 0.016, proj, palRgb255, nodeRgb255, opts.hudCanvas, writeDomFallback, { padX: S.mode === "graph" ? 10 : 8, seenTxt });
    if (isFn(opts.onCompassChange) && (abs((S.lastCompYaw || 0) - S.yaw) > 1e-4 || Number.isNaN(S.lastCompYaw))) { S.lastCompYaw = S.yaw; opts.onCompassChange(S.yaw, S.pitch); }
  }

  function pickAt(sx, sy, tol) {
    if (!S.ptCnt) return null;
    pickGrid.ensure(S.ptPos, S.ptCnt, S.mvp, S.w, S.h, S.camStamp, S.mode === "vector" ? S.tlMin : -1, S.mode === "vector" ? S.tlMax : 2, S.ptTime, S.ptSlot, S.clFrames, S.clPhases);
    return pickGrid.pick(sx, sy, tol || 14, S.ptMeta, S.ptPos);
  }
  function cursorAim(sx, sy) {
    const hit = pickAt(sx, sy, 22); if (hit && isFin(hit._wx)) return [hit._wx, hit._wy, hit._wz];
    if (S.mode === "vector" && S.vData && isA(S.vData.clusters)) {
      let bestCl = null, bd = 56;
      for (const cl of S.vData.clusters) { const p = proj(cl.cx, cl.cy, cl.cz || 0); if (p) { const d = hypot(p.sx - sx, p.sy - sy); if (d < bd) { bd = d; bestCl = cl; } } }
      if (bestCl) return [bestCl.cx, bestCl.cy, bestCl.cz || 0];
    }
    const nx = (sx / max(1, S.w)) * 2 - 1, ny = 1 - (sy / max(1, S.h)) * 2, hh = S.dist * tan(PI / 6.8), hw = hh * (S.w / max(1, S.h));
    const syw = sin(S.yaw), cyw = cos(S.yaw), sp = sin(S.pitch), cp = cos(S.pitch);
    const ax = S.tgt[0] + cyw * nx * hw - sp * syw * ny * hh, ay = S.tgt[1] + cp * ny * hh, az = S.tgt[2] - syw * nx * hw - sp * cyw * ny * hh, rad = hypot(ax, ay, az);
    return rad > 1.35 ? [ax * (1.35 / rad), ay * (1.35 / rad), az * (1.35 / rad)] : [ax, ay, az];
  }

  const cleanup = [];
  const listen = (el, ev, fn, o) => { if (!el || !isFn(el.addEventListener)) return; el.addEventListener(ev, fn, o); cleanup.push(() => el.removeEventListener(ev, fn, o)); };
  const relXY = (ev) => { const r = canvas.getBoundingClientRect ? canvas.getBoundingClientRect() : { left: 0, top: 0 }; return [ev.clientX - r.left, ev.clientY - r.top]; };
  const pVals = () => [...S.ptrs.values()], tolOf = (ev, d) => (ev.pointerType === "touch" ? 18 : d);
  const resetCam = (animated) => {
    S.savedCam = null; S.velYaw = S.velPitch = S.velPanX = S.velPanY = 0; touchInteract();
    if (animated && !S.redM) { setFly([0, 0, 0], 3.15, 600, 0.48, 0.34, false); return; }
    S.fly = null; S.tgt = [0, 0, 0]; S.dist = S.tDist = 3.15; S.yaw = S.tYaw = 0.48; S.pitch = S.tPitch = 0.34; hudEngine.invalidate(); wake();
  };

  listen(canvas, "webglcontextlost", (ev) => { ev.preventDefault(); if (isFn(opts.onContextLost)) opts.onContextLost(); });
  listen(canvas, "contextmenu", (ev) => ev.preventDefault());
  listen(canvas, "pointerleave", () => {
    let dirty = false;
    if (S.hoveringHit) { S.hoveringHit = false; cls("is-hovering", false); dirty = true; }
    if (S.hovId || S.hovIdx >= 0) { S.hovId = ""; S.hovIdx = -1; if (S.mode === "graph") uploadGraph(); else upHoverFocus(); hudEngine.invalidate(); dirty = true; }
    if (dirty) wake();
  });
  listen(canvas, "pointerdown", (ev) => {
    canvas.setPointerCapture && canvas.setPointerCapture(ev.pointerId); S.fly = null; S.velYaw = S.velPitch = S.velPanX = S.velPanY = 0; touchInteract();
    const [sx, sy] = relXY(ev); S.ptrs.set(ev.pointerId, { x: sx, y: sy });
    if (S.ptrs.size === 2) { const ps = pVals(); S.pDist = hypot(ps[0].x - ps[1].x, ps[0].y - ps[1].y); return; }
    S.drag = true; S.pan = ev.button === 2 || ev.shiftKey; S.moved = false; S.sx = S.lx = sx; S.sy = S.ly = sy; S.lastDragMs = perfNow(); cls("is-dragging", true);
  });
  listen(canvas, "pointermove", (ev) => {
    const [sx, sy] = relXY(ev);
    if (S.ptrs.has(ev.pointerId)) S.ptrs.set(ev.pointerId, { x: sx, y: sy });
    if (S.ptrs.size === 2) { const ps = pVals(), nd = hypot(ps[0].x - ps[1].x, ps[0].y - ps[1].y); if (S.pDist > 8 && nd > 8) { S.tDist = clamp(S.tDist * (S.pDist / nd), 0.1, 12); touchInteract(); wake(); } S.pDist = nd; S.moved = true; return; }
    if (S.drag) {
      const now = perfNow(), dtD = clamp((now - S.lastDragMs) / 1000, 0.004, 0.08), dx = sx - S.lx, dy = sy - S.ly;
      if (hypot(sx - S.sx, sy - S.sy) > 4) S.moved = true;
      if (S.pan) {
        const ps = S.dist * 0.0019; S.tgt[0] -= cos(S.yaw) * dx * ps; S.tgt[2] += sin(S.yaw) * dx * ps; S.tgt[1] += dy * ps;
        S.velPanX = S.velPanX * 0.6 + clamp(dx / dtD, -1400, 1400) * 0.4; S.velPanY = S.velPanY * 0.6 + clamp(dy / dtD, -1400, 1400) * 0.4;
      } else {
        const dyaw = -dx * 0.0042, dpitch = dy * 0.0042; S.tYaw += dyaw; S.tPitch = clamp(S.tPitch + dpitch, -1.42, 1.42);
        S.velYaw = S.velYaw * 0.55 + clamp(dyaw / dtD, -5.5, 5.5) * 0.45; S.velPitch = S.velPitch * 0.55 + clamp(dpitch / dtD, -4.5, 4.5) * 0.45;
      }
      S.lx = sx; S.ly = sy; S.lastDragMs = now; touchInteract(); wake(); return;
    }
    const now = perfNow(); if (now - S.pickMs < 24) return; S.pickMs = now;
    const hit = pickAt(sx, sy, tolOf(ev, 11)), was = S.hoveringHit; S.hoveringHit = !!hit;
    if (S.hoveringHit && !was) S.tYaw = S.yaw; else if (!S.hoveringHit && was) wake();
    const nextHov = hit && hit.id ? hit.id : "", nextHovIdx = hit && hit.kind === "memory" && isFin(hit.index) ? hit.index : -1;
    if (S.hovId !== nextHov || S.hovIdx !== nextHovIdx) {
      S.hovId = nextHov; S.hovIdx = nextHovIdx;
      if (S.mode === "graph") uploadGraph(); else upHoverFocus();
      hudEngine.invalidate(); touchInteract(); wake();
    }
    cls("is-hovering", S.hoveringHit); if (isFn(opts.onHover)) opts.onHover(hit, sx, sy);
  });
  const endPtr = (ev) => {
    S.ptrs.delete(ev.pointerId); if (S.ptrs.size < 2) S.pDist = 0; if (!S.drag) return;
    const moved = S.moved, [sx, sy] = relXY(ev); S.drag = false; cls("is-dragging", false);
    if (!moved || perfNow() - S.lastDragMs > 90) S.velYaw = S.velPitch = S.velPanX = S.velPanY = 0;
    if (!moved) {
      const hit = pickAt(sx, sy, tolOf(ev, 12));
      if (!hit && !S.sel && S.savedCam) restoreCamVantage(true);
      if (isFn(opts.onSelect)) opts.onSelect(hit);
    }
    touchInteract(); wake();
  };
  listen(canvas, "pointerup", endPtr); listen(canvas, "pointercancel", endPtr);
  listen(canvas, "wheel", (ev) => {
    ev.preventDefault(); S.fly = null; S.velYaw = S.velPitch = 0; touchInteract();
    const prevD = S.tDist, nextD = clamp(prevD * exp(ev.deltaY * 0.00105), 0.1, 12);
    if (ev.deltaY < 0 && nextD < prevD) { const [sx, sy] = relXY(ev), aim = cursorAim(sx, sy), pull = clamp((1 - nextD / prevD) * 0.68, 0.05, 0.34); for (let k = 0; k < 3; k++) S.tgt[k] += (aim[k] - S.tgt[k]) * pull; }
    S.tDist = nextD; wake();
  }, { passive: false });
  listen(canvas, "dblclick", (ev) => { const [sx, sy] = relXY(ev), hit = pickAt(sx, sy, 18); if (hit && isFin(hit._wx)) setFly([hit._wx, hit._wy, hit._wz], S.mode === "graph" ? 0.62 : 0.36, 620, undefined, undefined, true); else if (!restoreCamVantage(true)) resetCam(true); });

  const upActive = () => { if (S.mode === "vector") uploadVector(); else uploadGraph(); touchInteract(); wake(); };
  const upVec = () => { if (S.mode === "vector") uploadVector(); touchInteract(); wake(); };
  const safe = (f) => { try { f(); } catch (_) {} };

  return {
    resize, render, needsFrame, resetCamera: resetCam, saveCameraVantage: saveCamVantage, restoreCameraVantage: restoreCamVantage,
    hasSavedCameraVantage: () => !!S.savedCam,
    isIdleOrbiting: () => { const now = S.lastMs > 0 ? S.lastMs : perfNow(); return S.mode === "vector" && !S.fly && !S.drag && abs(S.velYaw) < 1e-4 && abs(S.velPitch) < 1e-4 && (now - S.lastInteractMs > 1800); },
    nudgeOrbit(dyaw, dpitch, ddist) { S.fly = null; touchInteract(); if (isFin(dyaw)) S.tYaw += dyaw; if (isFin(dpitch)) S.tPitch = clamp(S.tPitch + dpitch, -1.42, 1.42); if (isFin(ddist)) S.tDist = clamp(S.tDist * ddist, 0.1, 12); wake(); },
    setMotionEnabled(on) { S.mot = !!on; if (!S.mot) { S.tYaw = S.yaw; S.velYaw = S.velPitch = 0; } touchInteract(); wake(); },
    setShowNebula(on) { S.nbOn = !!on; if (S.redM) S.nbA = S.nbOn ? 1 : 0; touchInteract(); wake(); },
    setShowHulls(on) { S.hullsOn = !!on; if (S.redM) S.hullA = S.hullsOn ? 1 : 0; touchInteract(); wake(); },
    setPerfTier(t) { const nx = t || "balanced"; if (S.tier === nx) return; S.tier = nx; upActive(); },
    setStarColorway(cw) { const nx = normColorway(cw); if (S.starColorway === nx) return; S.starColorway = nx; hudEngine.invalidate(); upActive(); },
    setTimelineCutoff(minNorm, maxNorm, birthWindow) {
      const nMin = isFin(minNorm) ? minNorm : -1.0, nMax = isFin(maxNorm) ? maxNorm : 2.0, nB = isFin(birthWindow) ? max(0, birthWindow) : 0.0;
      if (S.tlMin === nMin && S.tlMax === nMax && S.tlBirth === nB) return;
      S.tlMin = nMin; S.tlMax = nMax; S.tlBirth = nB; pickGrid.invalidate(); hudEngine.invalidate(); touchInteract(); wake();
    },
    getOrbitState() { return { yaw: S.yaw, pitch: S.pitch, distance: S.dist, target: S.tgt.slice(), hoveringHit: S.hoveringHit, motionEnabled: S.mot, showNebula: S.nbOn, nebulaAlpha: S.nbA, showHulls: S.hullsOn, hullAlpha: S.hullA, starColorway: S.starColorway, savedVantage: !!S.savedCam, frozenClusterSlot: S.frozenSlot }; },
    getRenderStats() { return { drawMode: hasInst ? "instanced_bezier" : "strip_fallback", instancedDrawCalls: S.instancedDrawCalls, bridgeCount: S.brCnt, filamentCount: S.filCnt, focusCurveCount: S.focCnt, dustCount: S.dustCnt, pointCount: S.ptCnt, clusterFrameCount: S.clFrames.length, connectedClusterCount: S.connClCnt, isolatedClusterCount: S.isoClCnt, bloomAvailable: bloom.isAvailable(), bloomActive: S.lastBloomActive, bloomStrength: S.lastBloomStrength, spikeStrength: S.lastSpikeStrength, bloomFloatHdr: bloom.isFloatHdr(), blendMode: S.lastBlendMode, starColorway: S.starColorway, segments: { bridge: tpl36.segments, filament: tpl20.segments, focus: tpl48.segments }, savedVantage: !!S.savedCam, frozenClusterSlot: S.frozenSlot }; },
    getVisibleLabels() { return hudEngine.getVisibleLabels(); },
    getBufferUploadCount() { return S.bufUploads; },
    getHudCanvas() { return opts.hudCanvas || null; },
    setTokens(tokens, st) { S.tokens = tokens; S.stageTheme = st || (tokens && tokens.isLight ? "light" : "dark"); syncTok(); upActive(); },
    setEdgeDensity(d) { S.eDen = d || "backbone"; S.eSty = normStyle(d); upActive(); },
    setEdgeStyle(s) { S.eSty = normStyle(s); S.eDen = S.eSty === "focus" ? "focus" : S.eSty === "crisp" ? "all" : "backbone"; upActive(); },
    setEdgeBrightness(v) { S.eBri = clamp(Number(v) || 1, 0.4, 1.8); upActive(); },
    setClusterHover(cid) { const nx = cid === null || cid === undefined || !isFin(Number(cid)) ? null : Number(cid); if (S.hCl === nx) return; S.hCl = nx; upVec(); },
    setVectorData(vs, mask, cb) { S.mode = "vector"; S.vData = vs; S.vMask = mask; S.colorBy = cb || "cluster"; S.tlMin = -1; S.tlMax = 2; S.tlBirth = 0; S.clPhases.fill(0); hudEngine.clear(); uploadVector(); touchInteract(); wake(); },
    updateFilterMask(mask, cb) { S.vMask = mask; if (cb) S.colorBy = cb; upVec(); },
    setGraphData(g, vis) {
      S.mode = "graph"; S.gData = g; S.visIds = vis; S.hovId = ""; S.hovIdx = -1; hudEngine.clear(); uploadGraph(); touchInteract(); wake();
      if (worker && g && isA(g.nodes) && g.nodes.length >= 4 && g.nodes.length <= 2000) {
        const gen = ++S.wGen, n = g.nodes.length, pos = new F32(n * 3), idxM = new Map(), eI = [];
        for (let i = 0; i < n; i++) { pos[i * 3] = g.nodes[i].x || 0; pos[i * 3 + 1] = g.nodes[i].y || 0; pos[i * 3 + 2] = g.nodes[i].z || 0; idxM.set(g.nodes[i].id, i); }
        for (const e of g.edges || []) { const a = idxM.get(e.source), b = idxM.get(e.target); if (a !== undefined && b !== undefined) eI.push(a, b); }
        const ea = new Int32Array(eI); worker.postMessage({ generation: gen, positions: pos, edges: ea }, [pos.buffer, ea.buffer]);
      }
    },
    setSelection(sel) { S.sel = sel; if (sel) { S.tYaw = S.yaw; S.velYaw = S.velPitch = 0; } updateDrawerOff(); upActive(); },
    setProbeResult(pr) { S.probe = pr; if (!pr) S.pHov = ""; upVec(); },
    setProbeHover(id) { const nx = id || ""; if (S.pHov === nx) return; S.pHov = nx; hudEngine.invalidate(); upVec(); },
    flyTo(wx, wy, wz, tz, o) {
      const opt = o || {}; let tx = wx || 0, ty = wy || 0, tzW = wz || 0;
      if (S.focusClusterSlot >= 0 && S.focusClusterSlot < S.clFrames.length && abs(S.clPhases[S.focusClusterSlot]) > 1e-5 && opt.applyClusterPhase !== false) {
        const rp = rotatePointByFrame(tx, ty, tzW, S.clFrames[S.focusClusterSlot], S.clPhases[S.focusClusterSlot]);
        tx = rp[0]; ty = rp[1]; tzW = rp[2];
      }
      setFly([tx, ty, tzW], clamp(3.2 / max(0.5, tz || 1.8), 0.16, 6), opt.durationMs || 720, opt.yaw, opt.pitch, !!opt.savePrev);
    },
    dispose() {
      if (S.disposed) return; S.disposed = true;
      while (cleanup.length) safe(cleanup.pop());
      if (worker) safe(() => worker.terminate());
      hudEngine.clear(); S.lblPool = [];
      if (opts.overlayLabels) opts.overlayLabels.innerHTML = "";
      if (opts.hudCanvas && isFn(opts.hudCanvas.getContext)) safe(() => { const hc = opts.hudCanvas.getContext("2d"); hc && hc.clearRect(0, 0, opts.hudCanvas.width, opts.hudCanvas.height); });
      safe(() => { if (S.hullRen) { S.hullRen.dispose(); S.hullRen = null; } bloom.dispose(); bufs.forEach((b) => gl.deleteBuffer(b)); vaos.forEach((v) => gl.deleteVertexArray(v)); [ptProg, dustProg, lnProg, silkProg, nbProg].forEach((p) => gl.deleteProgram(p)); const ext = gl.getExtension("WEBGL_lose_context"); if (ext && isFn(ext.loseContext)) ext.loseContext(); });
      S.ptPos = new F32(0); S.ptTime = new F32(0); S.ptSlot = new F32(0); S.ptMeta = []; S.clFrames = []; S.vData = null; S.gData = null;
    },
  };
}

const MemoryAtlas3D = {
  create, perspectiveMatrix, lookAtMatrix, mulMat4, projectPoint3D, cleanDisplayLabel,
  ScreenLabelGrid, relaxLabelsContinuous, selectGraphEdges3D, SpatialPickGrid3D, resolveClusterFrames3D,
  buildSilkTemplateStrip, buildProceduralSpiralDust3D, buildVectorSilkEdges3D,
  resolveObsidianGoldColor, rotatePointByFrame, BLOOM_SHADER_SOURCES,
  POINT_VERT_SRC, POINT_FRAG_SRC, DUST_VERT_SRC, DUST_FRAG_SRC,
  SILK_VERT_SRC, SILK_FRAG_SRC, LINE_VERT_SRC, LINE_FRAG_SRC, RIBBON_VERT_SRC, RIBBON_FRAG_SRC, NEBULA_VERT_SRC, NEBULA_FRAG_SRC,
};
if (typeof window !== "undefined") window.MemoryAtlas3D = MemoryAtlas3D;
export default MemoryAtlas3D;

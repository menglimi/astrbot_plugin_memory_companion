"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const ATLAS_3D_PATH = path.join(PANEL_DIR, "atlas-3d.js");
const GEOM_PATH = path.join(PANEL_DIR, "atlas-3d-geometry.js");
const SHADERS_PATH = path.join(PANEL_DIR, "atlas-3d-shaders.js");
const HUD_PATH = path.join(PANEL_DIR, "atlas-3d-hud.js");
const VIEW_PATH = path.join(PANEL_DIR, "atlas-view.js");
const CSS_PATH = path.join(PANEL_DIR, "atlas.css");

function makeMockWebGL2() {
  let idSeq = 1;
  return {
    ARRAY_BUFFER: 34962, STATIC_DRAW: 35044, DYNAMIC_DRAW: 35048, FLOAT: 5126,
    POINTS: 0, LINES: 1, TRIANGLES: 4, TRIANGLE_STRIP: 5,
    BLEND: 3042, DEPTH_TEST: 2929, COLOR_BUFFER_BIT: 16384,
    SRC_ALPHA: 770, ONE_MINUS_SRC_ALPHA: 771, ONE: 1,
    VERTEX_SHADER: 35633, FRAGMENT_SHADER: 35632, COMPILE_STATUS: 35713, LINK_STATUS: 35714,
    TEXTURE_2D: 3553, RGBA: 6408, UNSIGNED_BYTE: 5121, LINEAR: 9729, LINEAR_MIPMAP_LINEAR: 9987,
    REPEAT: 10497, CLAMP_TO_EDGE: 33071, TEXTURE_MIN_FILTER: 10241, TEXTURE_MAG_FILTER: 10240,
    TEXTURE_WRAP_S: 10242, TEXTURE_WRAP_T: 10243, TEXTURE0: 33984,
    RENDERER: 7937, VENDOR: 7936,
    getParameter: (k) => (k === 7937 ? "ANGLE Mock GPU" : "Mock"),
    getExtension: () => null,
    isContextLost: () => false,
    createShader: () => ({ id: idSeq++ }),
    shaderSource: () => {}, compileShader: () => {},
    getShaderParameter: () => true, getShaderInfoLog: () => "", deleteShader: () => {},
    createProgram: () => ({ id: idSeq++ }),
    attachShader: () => {}, linkProgram: () => {},
    getProgramParameter: () => true, getProgramInfoLog: () => "", deleteProgram: () => {},
    useProgram: () => {},
    getUniformLocation: (_p, n) => ({ n }),
    uniform1f: () => {}, uniform1i: () => {}, uniform1fv: () => {}, uniform3fv: () => {},
    uniform4fv: () => {}, uniformMatrix4fv: () => {},
    createBuffer: () => ({ id: idSeq++ }), bindBuffer: () => {}, bufferData: () => {}, deleteBuffer: () => {},
    createVertexArray: () => ({ id: idSeq++ }), bindVertexArray: () => {}, deleteVertexArray: () => {},
    enableVertexAttribArray: () => {}, vertexAttribPointer: () => {}, vertexAttribDivisor: () => {},
    createTexture: () => ({ id: idSeq++ }), bindTexture: () => {}, texImage2D: () => {},
    texParameteri: () => {}, generateMipmap: () => {}, activeTexture: () => {}, deleteTexture: () => {},
    viewport: () => {}, clearColor: () => {}, clear: () => {},
    enable: () => {}, disable: () => {}, depthMask: () => {},
    blendFunc: () => {}, blendFuncSeparate: () => {},
    drawArrays: () => {}, drawArraysInstanced: () => {},
    getError: () => 0,
  };
}

function makeMockCanvas(gl, w, h) {
  return {
    width: w, height: h,
    classList: { toggle: () => {} },
    getContext: (k) => (k === "webgl2" ? gl : null),
    getBoundingClientRect: () => ({ left: 0, top: 0, right: w, bottom: h, width: w, height: h }),
    addEventListener: () => {}, removeEventListener: () => {},
  };
}

function countOverlaps(labels) {
  let n = 0;
  for (let i = 0; i < labels.length; i += 1) {
    const a = labels[i];
    const ax1 = a.sx - a.wb * 0.5, ax2 = a.sx + a.wb * 0.5, ay1 = a.sy - a.hb, ay2 = a.sy;
    for (let j = i + 1; j < labels.length; j += 1) {
      const b = labels[j];
      const bx1 = b.sx - b.wb * 0.5, bx2 = b.sx + b.wb * 0.5, by1 = b.sy - b.hb, by2 = b.sy;
      if (!(ax2 <= bx1 || ax1 >= bx2 || ay2 <= by1 || ay1 >= by2)) n += 1;
    }
  }
  return n;
}

function relLuma01(rgb) {
  const lin = (c) => (c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4));
  return 0.2126 * lin(rgb[0]) + 0.7152 * lin(rgb[1]) + 0.0722 * lin(rgb[2]);
}

function contrastRatio(rgbA, rgbB) {
  const la = relLuma01(rgbA), lb = relLuma01(rgbB);
  return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05);
}

test("atlas 3D flyTo: Rodrigues centering <= 2px (820px + 1280px + mobile), camStamp & hud camDelta", async () => {
  const geom = await import(pathToFileURL(GEOM_PATH).href);
  const mod3d = await import(pathToFileURL(ATLAS_3D_PATH).href);
  const viewSrc = fs.readFileSync(VIEW_PATH, "utf8");
  const hudSrc = fs.readFileSync(HUD_PATH, "utf8");

  // 1. Transactional order in atlas-view.js: openPeekDrawer -> sync3DSelection -> flyToWorld
  const selMemBlock = viewSrc.slice(viewSrc.indexOf("async function selectMemoryByIdx"), viewSrc.indexOf("function renderMemoryPeekDrawer"));
  const iOpenM = selMemBlock.indexOf("openPeekDrawer(");
  const iSyncM = selMemBlock.indexOf("sync3DSelection()");
  const iFlyM = selMemBlock.indexOf("flyToWorld(");
  assert.ok(iOpenM > 0 && iSyncM > iOpenM && iFlyM > iSyncM, "selectMemoryByIdx must enforce openPeekDrawer -> sync3DSelection -> flyToWorld");

  const selNodeBlock = viewSrc.slice(viewSrc.indexOf("async function selectGraphNode"), viewSrc.indexOf("async function selectGraphEdge"));
  const iOpenG = selNodeBlock.indexOf("openPeekDrawer(");
  const iSyncG = selNodeBlock.indexOf("sync3DSelection()");
  const iFlyG = selNodeBlock.indexOf("flyToWorld(");
  assert.ok(iOpenG > 0 && iSyncG > iOpenG && iFlyG > iSyncG, "selectGraphNode must enforce openPeekDrawer -> sync3DSelection -> flyToWorld");

  // 2. Exact off-axis projection math at W=820 (former 768-899 dead-zone!), W=1280, and mobile W=390
  const prevDoc = global.document;
  const prevWin = global.window;
  try {
    for (const cfg of [
      { label: "820px dead-zone", winW: 820, winH: 640, w: 820, h: 640, dw: 360, dh: 0, expectAxis: "x" },
      { label: "1280px desktop", winW: 1280, winH: 800, w: 1000, h: 680, dw: 440, dh: 0, expectAxis: "x" },
      { label: "390px mobile", winW: 390, winH: 760, w: 390, h: 700, dw: 0, dh: 310, expectAxis: "y" },
    ]) {
      global.window = { innerWidth: cfg.winW, innerHeight: cfg.winH, devicePixelRatio: 1, addEventListener: () => {}, removeEventListener: () => {} };
      global.document = {
        documentElement: { clientWidth: cfg.winW, clientHeight: cfg.winH },
        getElementById: (id) => (id === "drawer" ? {
          classList: { contains: (c) => c === "is-open" },
          offsetWidth: cfg.dw,
          offsetHeight: cfg.dh,
          getBoundingClientRect: () => ({ width: cfg.dw, height: cfg.dh }),
        } : null),
      };
      const canvas = makeMockCanvas(makeMockWebGL2(), cfg.w, cfg.h);
      // Place canvas right-aligned against window right edge as in real AstrBot layout
      canvas.getBoundingClientRect = () => ({ left: cfg.winW - cfg.w, top: 0, right: cfg.winW, bottom: cfg.h, width: cfg.w, height: cfg.h });
      const ov = geom.measureDrawerOverlap3D(canvas, cfg.w, cfg.h);
      if (cfg.expectAxis === "x") {
        assert.ok(Math.abs(ov.ox - cfg.dw / cfg.w) < 1e-6, `[${cfg.label}] m[8] must equal +D_overlap/W`);
        assert.equal(ov.oy, 0);
        // Project S.tgt through perspectiveMatrix(ox=+D/W) * lookAtMatrix and check <= 2px centering!
        const pMat = new Float32Array(16), vMat = new Float32Array(16), mvp = new Float32Array(16);
        geom.perspectiveMatrix(Math.PI / 3.4, cfg.w / cfg.h, 0.02, 42, ov.ox, ov.oy, pMat);
        geom.lookAtMatrix([0.5, 0.4, 2.2], [0.2, -0.1, 0.3], [0, 1, 0], vMat);
        geom.mulMat4(pMat, vMat, mvp);
        const proj = geom.projectPoint3D(0.2, -0.1, 0.3, mvp, cfg.w, cfg.h);
        const goalX = (cfg.w - cfg.dw) * 0.5;
        const goalY = cfg.h * 0.5;
        assert.ok(Math.abs(proj.sx - goalX) <= 2.0, `[${cfg.label}] target sx=${proj.sx.toFixed(2)} must hit ${goalX.toFixed(2)} +/- 2px`);
        assert.ok(Math.abs(proj.sy - goalY) <= 2.0, `[${cfg.label}] target sy=${proj.sy.toFixed(2)} must hit ${goalY.toFixed(2)} +/- 2px`);
      } else {
        const expectedOverlapY = Math.max(0, cfg.h - (cfg.winH - cfg.dh));
        assert.ok(Math.abs(ov.oy - (-(expectedOverlapY / cfg.h))) < 1e-6, `[${cfg.label}] m[9] must equal -H_overlap/H`);
        const pMat = new Float32Array(16), vMat = new Float32Array(16), mvp = new Float32Array(16);
        geom.perspectiveMatrix(Math.PI / 3.4, cfg.w / cfg.h, 0.02, 42, ov.ox, ov.oy, pMat);
        geom.lookAtMatrix([0.5, 0.4, 2.2], [0.2, -0.1, 0.3], [0, 1, 0], vMat);
        geom.mulMat4(pMat, vMat, mvp);
        const proj = geom.projectPoint3D(0.2, -0.1, 0.3, mvp, cfg.w, cfg.h);
        const goalY = (cfg.h - expectedOverlapY) * 0.5;
        assert.ok(Math.abs(proj.sy - goalY) <= 2.0, `[${cfg.label}] mobile target sy=${proj.sy.toFixed(2)} must hit ${goalY.toFixed(2)} +/- 2px`);
      }
    }

    // 3. Rotating multi-cluster Rodrigues flyTo + preserveAngles + no-zoom-out + camStamp invalidation
    let drawerOpen = true;
    global.window = { innerWidth: 820, innerHeight: 620, devicePixelRatio: 1, addEventListener: () => {}, removeEventListener: () => {} };
    global.document = {
      documentElement: { clientWidth: 820, clientHeight: 620 },
      getElementById: (id) => (id === "drawer" ? {
        classList: { contains: (c) => c === "is-open" && drawerOpen },
        offsetWidth: 340,
        offsetHeight: 0,
        getBoundingClientRect: () => ({ width: 340, height: 620 }),
      } : null),
    };
    const gl = makeMockWebGL2();
    const eng = mod3d.create({
      canvas: makeMockCanvas(gl, 820, 620),
      width: 820, height: 620, dpr: 1, reducedMotion: false, motionEnabled: true,
    });
    const vs = {
      count: 6,
      clusters: [
        { id: 0, label: "星团甲", cx: -0.4, cy: 0.1, cz: 0.0, disk_radius: 0.22, spin_dir: 1, spin_speed: 0.5, plane_u: [1, 0, 0], plane_v: [0, 1, 0], plane_normal: [0, 0, 1] },
        { id: 1, label: "星团乙", cx: 0.45, cy: -0.05, cz: 0.1, disk_radius: 0.24, spin_dir: 1, spin_speed: 0.8, plane_u: [1, 0, 0], plane_v: [0, 0.8, 0.6], plane_normal: [0, -0.6, 0.8] },
      ],
      knn_links: [[0, 1, 0.9], [3, 4, 0.92], [3, 5, 0.88], [3, 0, 0.84]],
      columns: {
        id: ["m0", "m1", "m2", "m3", "m4", "m5"],
        x: [-0.45, -0.35, -0.40, 0.58, 0.42, 0.36],
        y: [0.12, 0.08, 0.15, 0.04, -0.10, -0.02],
        z: [0.0, 0.01, -0.01, 0.16, 0.08, 0.12],
        s: [0, 0, 0, 0, 0, 0], d: [2, 2, 2, 2, 2, 2], w: [50, 50, 50, 65, 55, 50],
        c: [0, 0, 0, 1, 1, 1], em: [0, 0, 0, 0, 0, 0],
        lbl: ["甲一", "甲二", "甲三", "乙目标星", "乙邻星一", "乙邻星二"],
      },
    };
    eng.setVectorData(vs, new Uint8Array(6).fill(1), "cluster");
    // Spin galaxies for ~2.2 seconds so clPhases[1] rotates significantly!
    for (let t = 100; t <= 2300; t += 40) eng.render(t);
    const beforeYaw = eng.getOrbitState().yaw;
    const beforePitch = eng.getOrbitState().pitch;

    // Select m3 (in cluster 1) & flyTo with instant=false, then animate to completion
    eng.setSelection({ kind: "memory", id: "m3", index: 3, neighbors: [4, 5, 0], hopDepth: 1 });
    eng.flyTo(vs.columns.x[3], vs.columns.y[3], vs.columns.z[3], 2.8, { clusterId: 1, savePrev: true, drawerOffset: true, preserveAngles: true });
    for (let t = 2340; t <= 3200; t += 20) eng.render(t);
    const afterFly = eng.getOrbitState();
    assert.equal(afterFly.frozenClusterSlot, 1, "Target cluster slot 1 must be frozen on selection/flyTo");
    assert.ok(Math.abs(afterFly.yaw - beforeYaw) < 0.08, `preserveAngles must not whip yaw: before=${beforeYaw.toFixed(3)}, after=${afterFly.yaw.toFixed(3)}`);
    assert.ok(Math.abs(afterFly.pitch - beforePitch) < 0.08, `preserveAngles must not whip pitch`);
    assert.ok(Math.abs(afterFly.drX - 340 / 820) < 0.01, `drX must converge to +340/820 in 820px viewport, got ${afterFly.drX}`);

    // Clicking while already close zoomed (dist=0.45) must NOT zoom back out to 1.05!
    eng.flyTo(vs.columns.x[3], vs.columns.y[3], vs.columns.z[3], 2.8, { targetDist: 0.45, instant: true });
    eng.render(3240);
    assert.ok(eng.getOrbitState().distance <= 0.46);
    eng.flyTo(vs.columns.x[4], vs.columns.y[4], vs.columns.z[4], 2.8, { clusterId: 1, instant: true });
    eng.render(3260);
    assert.ok(eng.getOrbitState().distance <= 0.46, `Close-zoom click must never bounce camera backward, got dist=${eng.getOrbitState().distance}`);

    // camStamp MUST change when drX/drY changes OR when non-zero cluster phases spin
    const sMock = { dataStamp: 1, w: 820, h: 620, yaw: 0.5, pitch: 0.3, dist: 1.5, tgt: [0, 0, 0], drX: 0, drY: 0, tlMin: -1, tlMax: 2, phaseHash: 0 };
    const st0 = geom.computeCamStamp3D(sMock);
    sMock.drX = 0.41;
    const st1 = geom.computeCamStamp3D(sMock);
    assert.notEqual(st0, st1, "camStamp must invalidate pick grid when drX changes on drawer toggle!");
    sMock.phaseHash = 1.25;
    const st2 = geom.computeCamStamp3D(sMock);
    assert.notEqual(st1, st2, "camStamp must invalidate pick grid when multi-cluster phaseHash advances!");
    assert.ok(hudSrc.includes("abs(drX - (lastCam.drX || 0)) * 400") && hudSrc.includes("abs(phaseHash - (lastCam.phaseHash || 0)) * 180"), "hud.update() camDelta must track drX/drY and phaseHash");
    eng.dispose();
  } finally {
    global.document = prevDoc;
    global.window = prevWin;
  }
});

test("atlas 3D selection: aKind=4.0 shader precedence, 1-hop closed endpoints (0 dark void lines), 100% neighbor labels & offscreen capsules", async () => {
  const shaders = await import(pathToFileURL(SHADERS_PATH).href);
  const geom = await import(pathToFileURL(GEOM_PATH).href);
  const mod3d = await import(pathToFileURL(ATLAS_3D_PATH).href);

  // POINT_VERT_SRC masks isTopic away from aKind=4.0, and POINT_FRAG_SRC handles vKind>3.5 BEFORE vKind>2.5 in all 3 branches
  assert.ok(shaders.POINT_VERT_SRC.includes("float isNbr1=step(3.5,aKind);"), "POINT_VERT_SRC must detect isNbr1=step(3.5,aKind)");
  assert.ok(shaders.POINT_VERT_SRC.includes("float isTopic=step(2.5,aKind)*(1.0-isNbr1);"), "POINT_VERT_SRC must exclude isNbr1 from isTopic");
  assert.ok(shaders.POINT_VERT_SRC.includes("max(max(isFocus,isNbr1),step(0.91,aAlpha))"), "POINT_VERT_SRC must exempt isNbr1 & alpha>=0.91 from clDim");

  const fSrc = shaders.POINT_FRAG_SRC;
  const iLight = fSrc.indexOf("if(L>0.5){");
  const iObsv = fSrc.indexOf("}else if(uIsClassic>0.5){");
  const iAdd = fSrc.indexOf("// Dark Stage Additive");
  assert.ok(iLight > 0 && iObsv > iLight && iAdd > iObsv, "POINT_FRAG_SRC must have Light, Observatory, and Dark Additive branches");
  const branches = [
    ["Light", fSrc.slice(iLight, iObsv)],
    ["Observatory", fSrc.slice(iObsv, iAdd)],
    ["Additive", fSrc.slice(iAdd)],
  ];
  for (const [bName, body] of branches) {
    const idx35 = body.indexOf("if(vKind>3.5)");
    const idx25 = body.indexOf("vKind>2.5");
    assert.ok(idx35 >= 0 && idx25 > idx35, `POINT_FRAG_SRC ${bName} branch must place if(vKind>3.5) strictly BEFORE vKind>2.5`);
  }

  // Build vector scene with 1-hop neighbors + 2-hop links + far offscreen cross-cluster neighbor
  const vs = {
    count: 10,
    clusters: [
      { id: 0, label: "主星团", cx: 0, cy: 0, cz: 0, disk_radius: 0.25 },
      { id: 1, label: "远方星团", cx: 4.5, cy: 2.2, cz: 0, disk_radius: 0.25 },
    ],
    knn_links: [
      [0, 1, 0.95], [0, 2, 0.92], [0, 3, 0.90], [0, 4, 0.88], [0, 9, 0.85], // 1-hop (9 is far offscreen!)
      [1, 5, 0.94], [2, 6, 0.91], [3, 7, 0.89], [4, 8, 0.86],               // 2-hop links
    ],
    columns: {
      id: ["n0", "n1", "n2", "n3", "n4", "n5", "n6", "n7", "n8", "n9"],
      x: [0.0, 0.08, -0.09, 0.05, -0.06, 0.22, -0.24, 0.18, -0.20, 4.5],
      y: [0.0, 0.06, 0.05, -0.07, -0.08, 0.14, 0.12, -0.15, -0.16, 2.2],
      z: [0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
      s: new Array(10).fill(0), d: new Array(10).fill(2), w: new Array(10).fill(50),
      c: [0, 0, 0, 0, 0, 0, 0, 0, 0, 1], em: new Array(10).fill(0),
      lbl: ["主星", "邻星甲", "邻星乙", "邻星丙", "邻星丁", "二跳甲", "二跳乙", "二跳丙", "二跳丁", "跨团远邻"],
    },
  };
  const helpers = {
    palCol: () => [0.45, 0.74, 1.0],
    filCol: (c) => c,
    ptColor: () => [0.55, 0.80, 1.0],
    rgba4: (c, a) => [c[0], c[1], c[2], a],
    cleanDisplayLabel: (s) => String(s || ""),
  };
  const baseS = {
    vData: vs, vMask: new Uint8Array(10).fill(1), colorBy: "cluster", starColorway: "observatory",
    tokens: { isLight: false }, tier: "high", eSty: "ribbon", eDen: "backbone", eBri: 1.0,
    hCl: null, hovIdx: -1, probe: null, pHov: "", w: 1280, h: 720, acc3: [0.7, 0.85, 1.0],
    sel: { kind: "memory", id: "n0", index: 0, neighbors: [1, 2, 3, 4, 9], hopDepth: 1 },
  };
  const sc1 = geom.buildVectorScene3D(baseS, helpers);
  // In hopDepth=1: STRICTLY 5 focus edges (to 1-hop only), 0 unlit 2-hop lines!
  assert.equal(sc1.silk.focusCount, 5, `hopDepth=1 must emit strictly 5 1-hop edges (0 unlit 2-hop lines), got ${sc1.silk.focusCount}`);
  const alphaById1 = new Map();
  const kindById1 = new Map();
  for (let i = 0; i < sc1.meta.length; i += 1) {
    alphaById1.set(sc1.meta[i].id, sc1.al[i]);
    kindById1.set(sc1.meta[i].id, sc1.kd[i]);
  }
  for (const nbId of ["n1", "n2", "n3", "n4", "n9"]) {
    assert.equal(kindById1.get(nbId), 4, `1-hop neighbor ${nbId} must carry aKind=4.0`);
    assert.ok(alphaById1.get(nbId) >= 0.95, `1-hop neighbor ${nbId} must be lit >= 0.95 (immune to clDim)`);
  }

  // In hopDepth=2: 2-hop endpoints are ALSO lit >= 0.92 (>= 0.91 clDim immunity!)
  baseS.sel = { kind: "memory", id: "n0", index: 0, neighbors: [1, 2, 3, 4, 9], hopDepth: 2 };
  const sc2 = geom.buildVectorScene3D(baseS, helpers);
  assert.ok(sc2.silk.focusCount > 5, "hopDepth=2 should include 2-hop pathways");
  const alphaById2 = new Map();
  for (let i = 0; i < sc2.meta.length; i += 1) alphaById2.set(sc2.meta[i].id, sc2.al[i]);
  for (const h2Id of ["n5", "n6", "n7", "n8"]) {
    assert.ok(alphaById2.get(h2Id) >= 0.91, `hopDepth=2 endpoint ${h2Id} must have alpha >= 0.91 (clDim immune), got ${alphaById2.get(h2Id)}`);
  }

  // Verify 100% of in-viewport 1-hop neighbors appear in getVisibleLabels() + far neighbor n9 produces an offscreen capsule!
  const gl = makeMockWebGL2();
  const eng = mod3d.create({ canvas: makeMockCanvas(gl, 1280, 720), overlayLabels: { innerHTML: "" }, width: 1280, height: 720, dpr: 1, reducedMotion: true, motionEnabled: false });
  eng.setVectorData(vs, new Uint8Array(10).fill(1), "cluster");
  eng.setSelection({ kind: "memory", id: "n0", index: 0, neighbors: [1, 2, 3, 4, 9], hopDepth: 1 });
  eng.flyTo(0, 0, 0, 3.0, { clusterId: 0, targetDist: 0.72, instant: true });
  eng.render(100);
  const visLabels = eng.getVisibleLabels();
  const labelIds = new Set(visLabels.map((l) => l.id));
  assert.ok(labelIds.has("m:n0"), "Selected focus node must be labeled");
  for (const nbId of ["m:n1", "m:n2", "m:n3", "m:n4"]) {
    assert.ok(labelIds.has(nbId), `In-viewport 1-hop neighbor ${nbId} must be 100% labeled`);
  }
  assert.equal(countOverlaps(visLabels), 0, "Selected 1-hop labels must have zero AABB overlaps");
  assert.ok(eng.getOrbitState().offscreenCapsules >= 1, "Offscreen cross-cluster 1-hop neighbor n9 must generate an edge navigation capsule");
  eng.dispose();
});

test("atlas 3D edges: ribbon vs crisp vs focus separation across Dark Observatory AND Light Archival Ivory", async () => {
  const geom = await import(pathToFileURL(GEOM_PATH).href);
  const clusters = [
    { id: 0, label: "甲", cx: -0.5, cy: 0.1, cz: 0, disk_radius: 0.25 },
    { id: 1, label: "乙", cx: 0.5, cy: 0.1, cz: 0, disk_radius: 0.25 },
    { id: 2, label: "丙", cx: 0.0, cy: -0.5, cz: 0.1, disk_radius: 0.25 },
  ];
  const n = 90;
  const cols = { id: [], x: [], y: [], z: [], c: [], s: [], d: [], w: [], em: [], lbl: [] };
  const links = [];
  for (let i = 0; i < n; i += 1) {
    const cid = Math.floor(i / 30);
    const cl = clusters[cid];
    const k = i % 30;
    const a = (k / 30) * Math.PI * 2;
    const r = 0.06 + (k % 5) * 0.035;
    cols.id.push("v" + i);
    cols.x.push(cl.cx + Math.cos(a) * r);
    cols.y.push(cl.cy + Math.sin(a) * r);
    cols.z.push(cl.cz);
    cols.c.push(cid); cols.s.push(0); cols.d.push(2); cols.w.push(50); cols.em.push(0); cols.lbl.push("记忆" + i);
    if (k > 0) links.push([i, i - 1, 0.85]);
    if (k > 2) links.push([i, i - 3, 0.78]);
  }
  // Cross-cluster links (2+ per pair)
  links.push([0, 30, 0.92], [1, 31, 0.89], [30, 60, 0.91], [31, 61, 0.87], [0, 60, 0.88], [2, 62, 0.85]);
  const vs = { count: n, clusters, knn_links: links, columns: cols };
  const mask = new Uint8Array(n).fill(1);
  const frameInfo = geom.resolveClusterFrames3D(clusters, cols, n);
  const helpers = {
    palCol: (cid) => [[0.35, 0.68, 0.98], [0.92, 0.54, 0.72], [0.36, 0.82, 0.64]][cid % 3],
    filCol: (c) => c,
    ptColor: () => [0.5, 0.75, 1.0],
    rgba4: (c, a) => [c[0], c[1], c[2], a],
    acc3: [0.30, 0.48, 0.74],
  };

  // Focus mode (non-selected): strictly 0 bridges and 0 filaments
  const sFoc = geom.buildVectorSilkEdges3D(vs, mask, frameInfo, { isL: false, eco: false, isCr: false, isFoc: true, bri: 1, dim: false, hCl: null, selI: -1, hovI: -1, nbrs: [], colorway: "observatory" }, helpers);
  assert.equal(sFoc.bridgeCount, 0);
  assert.equal(sFoc.filamentCount, 0);

  // Dark Observatory: ribbon vs crisp
  const sRibD = geom.buildVectorSilkEdges3D(vs, mask, frameInfo, { isL: false, eco: false, isCr: false, isFoc: false, bri: 1, dim: false, hCl: null, selI: -1, hovI: -1, nbrs: [], colorway: "observatory" }, helpers);
  const sCrD = geom.buildVectorSilkEdges3D(vs, mask, frameInfo, { isL: false, eco: false, isCr: true, isFoc: false, bri: 1, dim: false, hCl: null, selI: -1, hovI: -1, nbrs: [], colorway: "observatory" }, helpers);
  const avgBridgeAlpha = (inst) => {
    const stride = geom.SILK_INSTANCE_STRIDE;
    let sum = 0, cnt = inst.length / stride;
    for (let i = 0; i < cnt; i += 1) sum += inst[i * stride + 12];
    return sum / Math.max(1, cnt);
  };
  const maxBridgeHw = (inst) => {
    const stride = geom.SILK_INSTANCE_STRIDE;
    let mx = 0, cnt = inst.length / stride;
    for (let i = 0; i < cnt; i += 1) mx = Math.max(mx, inst[i * stride + 17]);
    return mx;
  };
  assert.ok(sCrD.bridgeCount > sRibD.bridgeCount, "crisp must emit multi-strand trunks (> ribbon single-strand arcs)");
  const aRibD = avgBridgeAlpha(sRibD.bridgeInst);
  const aCrD = avgBridgeAlpha(sCrD.bridgeInst);
  assert.ok(aCrD / aRibD >= 1.65, `Dark crisp bridge alpha (${aCrD.toFixed(3)}) must clearly beat ribbon (${aRibD.toFixed(3)})`);

  // Panorama uniform filAlpha: 0.0 in ribbon, >= 0.90 in crisp!
  const mockUniS = {
    clFrames: frameInfo.frames, clIdToSlot: frameInfo.idToSlot, clCenterBuf: new Float32Array(256), clNormalBuf: new Float32Array(256),
    clPhases: new Float32Array(64), tokens: { isLight: false }, starColorway: "observatory",
    sel: null, hCl: null, hovIdx: -1, probe: null, focusClusterSlot: -1, mot: false, redM: true, mode: "vector",
    dist: 3.15, tgt: [0, 0, 0], eye: [0, 0, 3.15], eSty: "ribbon", eDen: "backbone",
  };
  geom.updateClusterUniformBuffers3D(mockUniS, 0);
  assert.equal(mockUniS.clCenterBuf[3], 0.0, "ribbon panorama MUST have strictly 0.0 intra-cluster filament alpha");
  mockUniS.eSty = "crisp";
  geom.updateClusterUniformBuffers3D(mockUniS, 0);
  assert.ok(mockUniS.clCenterBuf[3] >= 0.90, `crisp panorama MUST illuminate intra-cluster skeleton (got ${mockUniS.clCenterBuf[3]})`);

  // Light Archival Ivory crisp trunk color MUST have WCAG contrast >= 5.5:1 against paper rgb(244,239,230) & hw <= 1.00px
  const sCrL = geom.buildVectorSilkEdges3D(vs, mask, frameInfo, { isL: true, eco: false, isCr: true, isFoc: false, bri: 1, dim: false, hCl: null, selI: -1, hovI: -1, nbrs: [], colorway: "archival_ivory" }, helpers);
  const ivoryPaper = [244 / 255, 239 / 255, 230 / 255];
  const trunkRgb = [sCrL.bridgeInst[9], sCrL.bridgeInst[10], sCrL.bridgeInst[11]];
  const crRatio = contrastRatio(trunkRgb, ivoryPaper);
  assert.ok(crRatio >= 5.5, `Light Archival Ivory crisp trunk must use high-contrast dark ink/ochre (>=5.5:1), got ${crRatio.toFixed(2)}:1`);
  const lightHwMax = maxBridgeHw(sCrL.bridgeInst);
  assert.ok(lightHwMax >= 0.60 && lightHwMax <= 1.00 + 1e-6, `Light crisp hw must stay strictly <= 1.00px (avoid thick web), got ${lightHwMax.toFixed(3)}px`);
  assert.ok(sCrL.filamentCount <= 1150, `Light crisp filament budget must be <= 1150, got ${sCrL.filamentCount}`);
});

test("atlas 3D LOD: 10,000-node continuous zoom micro labels, liveCap<=36, zero shadowBlur on micro, fast setSelection & size/CSS gates", async () => {
  const mod3d = await import(pathToFileURL(ATLAS_3D_PATH).href);
  const hudSrc = fs.readFileSync(HUD_PATH, "utf8");
  const cssSrc = fs.readFileSync(CSS_PATH, "utf8");

  // Performance guards + hard byte-size & CSS invariants
  assert.ok(hudSrc.includes("const liveCap = S.w < 768 ? (S.dist < 1.35 || S.sel ? 10 : 6) : 36;"), "Desktop liveCap must be capped at 36");
  assert.ok(hudSrc.includes("ctx.shadowBlur = isMicro ? 0 :"), "micro labels must set ctx.shadowBlur = 0");
  assert.ok(!hudSrc.includes("Math.exp(-"), "Foveal weight must use rational approximation without Math.exp() in 10k loop");

  const size3d = fs.statSync(ATLAS_3D_PATH).size;
  assert.ok(size3d < 45500, `atlas-3d.js must stay strictly < 45,500 B, got ${size3d} B`);
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(cssSrc), "atlas.css must contain zero #hex");
  assert.ok(!cssSrc.includes("backdrop-filter:"), "atlas.css must contain zero backdrop-filter:");

  // Build 10,000-node + 40-pinned-hero dataset
  const N = 10000;
  const cols = {
    id: new Array(N), x: new Float32Array(N), y: new Float32Array(N), z: new Float32Array(N),
    c: new Int32Array(N), s: new Uint8Array(N), d: new Uint8Array(N), w: new Uint8Array(N),
    em: new Uint8Array(N), lbl: new Array(N),
  };
  const clusters = [
    { id: 0, label: "中央主题星系", cx: 0, cy: 0, cz: 0, disk_radius: 0.45 },
    { id: 1, label: "远方边缘星系", cx: 1.4, cy: 0.9, cz: -0.6, disk_radius: 0.35 },
  ];
  for (let i = 0; i < N; i += 1) {
    const isFarPin = i < 40;
    cols.id[i] = "m" + i;
    cols.c[i] = isFarPin ? 1 : 0;
    cols.d[i] = isFarPin ? 4 : 2;
    cols.w[i] = isFarPin ? 96 : 32;
    if (isFarPin) {
      const a = (i / 40) * Math.PI * 2;
      cols.x[i] = 1.4 + Math.cos(a) * 0.25;
      cols.y[i] = 0.9 + Math.sin(a) * 0.25;
      cols.z[i] = -0.6;
      cols.lbl[i] = "远方置顶锚点" + i;
    } else {
      const g = i - 40;
      const gx = ((g % 100) - 50) * 0.008;
      const gy = (Math.floor(g / 100) - 50) * 0.008;
      cols.x[i] = gx;
      cols.y[i] = gy;
      cols.z[i] = ((g * 7) % 11 - 5) * 0.004;
      cols.lbl[i] = "中央微星记忆#" + i;
    }
  }
  const vs = { count: N, clusters, knn_links: [[5040, 5041, 0.92], [5040, 5042, 0.90]], columns: cols };
  const gl = makeMockWebGL2();
  const eng = mod3d.create({
    canvas: makeMockCanvas(gl, 1280, 760),
    overlayLabels: { innerHTML: "" },
    width: 1280, height: 760, dpr: 1, reducedMotion: true, motionEnabled: false,
  });
  eng.setVectorData(vs, new Uint8Array(N).fill(1), "cluster");

  // Panorama (dist=3.15): 0 ordinary sentence labels!
  eng.render(100);
  const panLbls = eng.getVisibleLabels();
  assert.equal(panLbls.filter((l) => l.kind === "normal").length, 0, "Panorama must leak 0 single-memory sentences");

  // Deep zoom into center (dist=0.55): ordinary center micro stars beat far pinned anchors, count in [20, 36], 0 overlaps!
  eng.flyTo(0, 0, 0, 5.8, { targetDist: 0.55, instant: true });
  const t0 = performance.now();
  eng.render(200);
  const layoutMs = performance.now() - t0;
  const deepLbls = eng.getVisibleLabels();
  const microLbls = deepLbls.filter((l) => l.tier === "micro");
  assert.ok(microLbls.length >= 16, `Deep zoom dist=0.55 must surface >= 16 center micro labels, got ${microLbls.length}`);
  assert.ok(deepLbls.length >= 20 && deepLbls.length <= 36, `Deep zoom label count must be in [20, 36], got ${deepLbls.length}`);
  assert.equal(countOverlaps(deepLbls), 0, "Deep zoom micro labels must have strictly 0 AABB overlaps");
  assert.ok(layoutMs < 40, `10,000-node deep zoom layout pass should stay fast (<40ms in JS mock), got ${layoutMs.toFixed(2)}ms`);

  // Fast incremental setSelection updates ONLY point + focus VBOs (<= 2 uploads, not full scene rebuilds)
  const upBefore = eng.getBufferUploadCount();
  const s0 = performance.now();
  eng.setSelection({ kind: "memory", id: "m5040", index: 5040, neighbors: [5041, 5042], hopDepth: 1 });
  const selMs = performance.now() - s0;
  const upDelta = eng.getBufferUploadCount() - upBefore;
  assert.ok(upDelta <= 2, `Fast incremental setSelection must upload <= 2 VBOs (pt + focus), got ${upDelta}`);
  assert.ok(selMs < 35, `Fast 10,000-node setSelection must avoid 80-180ms rebuild stutter, got ${selMs.toFixed(2)}ms`);
  eng.dispose();
});

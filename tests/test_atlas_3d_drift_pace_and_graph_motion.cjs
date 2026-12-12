"use strict";

// 记忆星图 3D 漂移：dt 归一化舒缓速度 + 关系图谱 3D 漂移不再冻结（MIT clean-room）

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const ATLAS_3D_PATH = path.join(PANEL_DIR, "atlas-3d.js");
const GEOM_PATH = path.join(PANEL_DIR, "atlas-3d-geometry.js");

const PREV_YAW_RAD_S = 0.013; // legacy vector-only camera yaw drift
const PREV_SPIN_MAX_RAD_S = 0.078; // legacy backend galaxy swirl upper bound

function makeMockWebGL2() {
  const noop = () => {};
  return new Proxy(
    {
      POINTS: 0, LINES: 1, TRIANGLES: 4, TRIANGLE_STRIP: 5, ONE: 1, SRC_ALPHA: 0x0302, ONE_MINUS_SRC_ALPHA: 0x0303,
      COMPILE_STATUS: 0x8b81, LINK_STATUS: 0x8b82, COLOR_BUFFER_BIT: 0x4000,
      createShader: () => ({}), createProgram: () => ({}), createBuffer: () => ({}), createVertexArray: () => ({}),
      getShaderParameter: () => true, getProgramParameter: () => true, getShaderInfoLog: () => "", getProgramInfoLog: () => "",
      getUniformLocation: () => ({}), getAttribLocation: () => 0, getExtension: () => null, isContextLost: () => false,
    },
    { get: (t, k) => (k in t ? t[k] : typeof k === "string" && /^[a-z]/.test(k) ? noop : undefined) },
  );
}

function makeCanvas() {
  const gl = makeMockWebGL2();
  const listeners = new Map();
  return {
    width: 1280, height: 720, style: {},
    listeners,
    addEventListener: (e, fn) => listeners.set(e, fn),
    removeEventListener: (e) => listeners.delete(e),
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 1280, height: 720 }),
    getContext: (kind) => (kind === "webgl2" ? gl : null),
  };
}

const VECTOR_DATA = () => ({
  count: 6,
  clusters: [
    { id: 0, label: "星团甲", cx: -0.4, cy: 0.1, cz: 0.0, disk_radius: 0.22, spin_dir: 1, spin_speed: 0.078, plane_u: [1, 0, 0], plane_v: [0, 1, 0], plane_normal: [0, 0, 1] },
    { id: 1, label: "星团乙", cx: 0.45, cy: -0.05, cz: 0.1, disk_radius: 0.24, spin_dir: -1, spin_speed: 0.14, plane_u: [1, 0, 0], plane_v: [0, 0.8, 0.6], plane_normal: [0, -0.6, 0.8] },
  ],
  knn_links: [],
  columns: {
    id: ["m0", "m1", "m2", "m3", "m4", "m5"],
    x: [-0.45, -0.35, -0.40, 0.58, 0.42, 0.36], y: [0.12, 0.08, 0.15, 0.04, -0.10, -0.02], z: [0.0, 0.01, -0.01, 0.16, 0.08, 0.12],
    s: [0, 0, 0, 0, 0, 0], d: [2, 2, 2, 2, 2, 2], w: [50, 50, 50, 65, 55, 50], c: [0, 0, 0, 1, 1, 1], em: [0, 0, 0, 0, 0, 0],
    lbl: ["甲一", "甲二", "甲三", "乙一", "乙二", "乙三"],
  },
});

const GRAPH_DATA = () => ({
  nodes: [
    { id: "n1", label: "小茶", node_type: "person", x: 0.0, y: 0.0, z: 0.0, degree: 18, person_weight: 90 },
    { id: "n2", label: "咖啡馆", node_type: "topic", x: 0.3, y: 0.1, z: 0.1, degree: 12, person_weight: 0 },
    { id: "n3", label: "天文台", node_type: "topic", x: 0.55, y: 0.25, z: -0.2, degree: 10, person_weight: 0 },
    { id: "n4", label: "京都之旅", node_type: "topic", x: -0.55, y: -0.25, z: 0.2, degree: 9, person_weight: 0 },
  ],
  edges: [
    { id: "e1", source: "n1", target: "n2", relation_type: "mentions", confidence: 0.9, is_backbone: true },
    { id: "e2", source: "n1", target: "n3", relation_type: "likes", confidence: 0.85, is_backbone: true },
  ],
});

async function makeEngine(mode, extra) {
  const api3d = (await import(pathToFileURL(ATLAS_3D_PATH).href)).default;
  const canvas = makeCanvas();
  const eng = api3d.create(Object.assign({ canvas, width: 1280, height: 720, dpr: 1, motionEnabled: true, reducedMotion: false, tokens: { isLight: false, accent: [180, 210, 250], gold: [240, 200, 110] } }, extra || {}));
  if (mode === "graph") eng.setGraphData(GRAPH_DATA(), null);
  else eng.setVectorData(VECTOR_DATA(), new Uint8Array(6).fill(1), "cluster");
  return { eng, canvas };
}

// Render from t0 for `seconds` at a given refresh rate; returns final timestamp.
function run(eng, t0, seconds, hz) {
  const step = 1000 / hz;
  const n = Math.round((seconds * 1000) / step);
  for (let k = 1; k <= n; k += 1) eng.render(t0 + k * step);
  return t0 + n * step;
}

test("dt-normalized drift constants are serene and significantly slower than before", async () => {
  const geom = await import(pathToFileURL(GEOM_PATH).href);
  assert.ok(geom.DRIFT_YAW_RAD_S > 0 && geom.DRIFT_YAW_RAD_S <= PREV_YAW_RAD_S * 0.6, `yaw drift must be >=40% slower than ${PREV_YAW_RAD_S}, got ${geom.DRIFT_YAW_RAD_S}`);
  assert.ok(geom.DRIFT_YAW_RAD_S * (180 / Math.PI) < 0.5, "yaw drift must stay below 0.5 deg/s (labels readable)");
  assert.ok(geom.serenSpinSpeed3D(PREV_SPIN_MAX_RAD_S) <= PREV_SPIN_MAX_RAD_S * 0.3 + 1e-9, "galaxy swirl must be >=70% slower than the legacy 0.078 rad/s peak");
  assert.ok(geom.serenSpinSpeed3D(0.14) <= geom.DRIFT_SPIN_MAX && geom.DRIFT_SPIN_MAX <= 0.02, "client clamp (0.14) must never exceed the 0.02 rad/s serene cap");
  assert.ok(geom.serenSpinSpeed3D(0.022) >= geom.DRIFT_SPIN_MIN && geom.DRIFT_SPIN_MIN > 0, "slowest galaxies keep a living, non-zero swirl");
  assert.equal(geom.DRIFT_DT_MAX, 0.05, "dt must be clamped at 0.05 s");
  // Ease ramp: 0 -> exactly 1 at 1.5 s, strictly increasing, gentle first frame (no jerk, no frozen plateau)
  assert.equal(geom.driftEase3D(0), 0);
  assert.equal(geom.driftEase3D(geom.DRIFT_EASE_S), 1);
  assert.equal(geom.driftEase3D(99), 1);
  let prevE = 0;
  for (let s = 0.05; s <= geom.DRIFT_EASE_S; s += 0.05) { const e = geom.driftEase3D(s); assert.ok(e > prevE, "ease must be strictly increasing"); prevE = e; }
  assert.ok(geom.driftEase3D(1 / 60) > 0 && geom.driftEase3D(1 / 60) < 0.05, "first 60Hz frame after resume must barely (but visibly) move");
  assert.ok(Math.abs(geom.driftEase3D(geom.DRIFT_EASE_S - 1e-6) - 1) < 1e-3, "ramp end must be continuous");
});

test("stepIdleDrift3D is frame-rate independent and dt-clamped", async () => {
  const geom = await import(pathToFileURL(GEOM_PATH).href);
  const mk = () => ({ mot: true, redM: false, drag: false, fly: null, hoveringHit: false, sel: null, velYaw: 0, velPitch: 0, yaw: 0, tYaw: 0 });
  const yawAt = (hz, sec) => { const S = mk(); const n = Math.round(sec * hz); for (let i = 0; i < n; i += 1) geom.stepIdleDrift3D(S, 1 / hz); return S.yaw; };
  const y60 = yawAt(60, 10), y120 = yawAt(120, 10), y144 = yawAt(144, 10), y165 = yawAt(165, 10), y30 = yawAt(30, 10);
  for (const [hz, y] of [[30, y30], [120, y120], [144, y144], [165, y165]]) {
    assert.ok(Math.abs(y - y60) / y60 < 0.01, `${hz}Hz drift must equal 60Hz drift within 1%: ${y} vs ${y60}`);
  }
  // Steady state after ease: exactly DRIFT_YAW_RAD_S per real second
  let rampDeficit = 0;
  for (let i = 0; i < 15000; i += 1) rampDeficit += (1 - geom.driftEase3D((i + 0.5) * 1e-4)) * 1e-4;
  const expected = geom.DRIFT_YAW_RAD_S * (10 - rampDeficit);
  assert.ok(Math.abs(y60 - expected) / expected < 0.01, `10 s drift ${y60} must match ${expected}`);
  // A 10 s tab-hidden gap only advances one clamped 0.05 s step
  const S = mk(); S.driftT = geom.DRIFT_EASE_S;
  const dy = geom.stepIdleDrift3D(S, 10);
  assert.ok(Math.abs(dy - geom.DRIFT_YAW_RAD_S * 0.05) < 1e-12, "dt must be clamped to 0.05 s");
  // Pitch is never touched
  assert.equal(S.pitch, undefined);
});

test("语义分布 3D: dt-normalized serene camera orbit identical at 60Hz vs 144Hz", async () => {
  const a = await makeEngine("vector");
  const b = await makeEngine("vector");
  a.eng.render(1000); b.eng.render(1000);
  const ya0 = a.eng.getOrbitState().yaw, yb0 = b.eng.getOrbitState().yaw, p0 = a.eng.getOrbitState().pitch;
  run(a.eng, 1000, 6, 60);
  run(b.eng, 1000, 6, 144);
  const da = a.eng.getOrbitState().yaw - ya0, db = b.eng.getOrbitState().yaw - yb0;
  assert.ok(da > 0, "semantic 3D must drift when enabled");
  assert.ok(Math.abs(da - db) / da < 0.02, `60Hz vs 144Hz yaw must match: ${da} vs ${db}`);
  assert.ok(da < PREV_YAW_RAD_S * 6 * 0.6, `6 s yaw ${da.toFixed(4)} must be far below legacy ${(PREV_YAW_RAD_S * 6).toFixed(3)}`);
  assert.equal(a.eng.getOrbitState().pitch, p0, "drift must not bob pitch");
  assert.equal(a.eng.needsFrame(), 33);
  assert.equal(a.eng.isIdleOrbiting(), true);
  a.eng.dispose(); b.eng.dispose();
});

test("关系图谱 3D: drift enabled orbits (was frozen), pause freezes, resume eases in", async () => {
  const { eng } = await makeEngine("graph");
  eng.render(1000);
  const y0 = eng.getOrbitState().yaw;
  let t = run(eng, 1000, 5, 60);
  const y1 = eng.getOrbitState().yaw;
  assert.ok(y1 > y0, `graph 3D must orbit when drift is enabled, yaw ${y0} -> ${y1}`);
  assert.ok(eng.needsFrame() > 0, "graph 3D drift must keep scheduling frames (was 0 => frozen)");
  assert.equal(eng.isIdleOrbiting(), true, "graph 3D idle drift must use the calm 30fps idle cadence");

  eng.setMotionEnabled(false);
  t = run(eng, t, 0.2, 60);
  const yP = eng.getOrbitState().yaw;
  assert.equal(eng.needsFrame(), 0, "paused graph 3D must request zero frames");
  t = run(eng, t, 3, 60);
  assert.equal(eng.getOrbitState().yaw, yP, "paused graph 3D yaw must stay exact");

  // Resume: normalized exponential ease-in, no jerk
  eng.setMotionEnabled(true);
  const incs = [];
  let prev = eng.getOrbitState().yaw;
  for (let k = 1; k <= 120; k += 1) { t += 1000 / 60; eng.render(t); const y = eng.getOrbitState().yaw; incs.push(y - prev); prev = y; }
  const geom = await import(pathToFileURL(GEOM_PATH).href);
  const steady = geom.DRIFT_YAW_RAD_S / 60;
  assert.ok(incs[0] > 0 && incs[0] < steady * 0.06, `first resumed frame must barely move: ${incs[0]} vs steady ${steady}`);
  for (let k = 1; k < incs.length; k += 1) assert.ok(incs[k] >= incs[k - 1] - 1e-12, "resume ramp must be monotonic (no jerk)");
  assert.ok(Math.abs(incs[incs.length - 1] - steady) / steady < 0.02, "ramp must reach steady serene speed within ~1.5 s");
  eng.dispose();
});

test("语义分布 3D: pause freezes yaw; reduced-motion freezes everything", async () => {
  const { eng } = await makeEngine("vector");
  eng.render(1000);
  let t = run(eng, 1000, 3, 60);
  eng.setMotionEnabled(false);
  t = run(eng, t, 0.1, 60);
  const yP = eng.getOrbitState().yaw;
  t = run(eng, t, 2, 60);
  assert.equal(eng.getOrbitState().yaw, yP, "paused semantic 3D yaw must stay exact");
  assert.equal(eng.needsFrame(), 0);
  eng.setMotionEnabled(true);
  eng.setReducedMotion(true);
  t = run(eng, t, 0.1, 60);
  const yR = eng.getOrbitState().yaw;
  run(eng, t, 2, 60);
  assert.equal(eng.getOrbitState().yaw, yR, "prefers-reduced-motion must freeze drift");
  assert.equal(eng.needsFrame(), 0, "prefers-reduced-motion must request zero idle frames");
  eng.dispose();
});

test("drift eases back in after pointer drag + inertial glide (no snap)", async () => {
  const { eng, canvas } = await makeEngine("graph");
  eng.render(1000);
  let t = run(eng, 1000, 3, 60);
  const L = canvas.listeners;
  L.get("pointerdown")({ pointerId: 1, button: 0, clientX: 400, clientY: 300 });
  L.get("pointermove")({ pointerId: 1, clientX: 470, clientY: 300 });
  t += 16; eng.render(t);
  L.get("pointerup")({ pointerId: 1, clientX: 470, clientY: 300 });
  // Drag yaw is negative (dx > 0); drift is positive. Track per-frame yaw increments for 4 s after release.
  const geom = await import(pathToFileURL(GEOM_PATH).href);
  const steady = geom.DRIFT_YAW_RAD_S / 60;
  const incs = [];
  let prev = eng.getOrbitState().yaw;
  for (let k = 0; k < 240; k += 1) { t += 1000 / 60; eng.render(t); const y = eng.getOrbitState().yaw; incs.push(y - prev); prev = y; }
  assert.ok(incs[0] < 0, "inertial glide must continue the drag direction first");
  const k0 = incs.findIndex((d) => d >= 0);
  assert.ok(k0 > 0, "drift must resume after the glide settles");
  assert.ok(incs[k0] < steady * 0.5, `first post-glide drift step must be gentle, got ${incs[k0]} vs steady ${steady}`);
  for (let k = k0 + 1; k < incs.length; k += 1) {
    assert.ok(incs[k] >= incs[k - 1] - 1e-9, `post-glide ramp must be monotonic (frame ${k})`);
    assert.ok(incs[k] <= steady * 1.02, `post-glide ramp must never overshoot/snap (frame ${k})`);
  }
  assert.ok(Math.abs(incs[incs.length - 1] - steady) / steady < 0.02, "drift must settle at the serene steady speed");
  eng.dispose();
});

test("galaxy swirl: serene clamp, frame-rate independent phase, freezes on pause", async () => {
  const geom = await import(pathToFileURL(GEOM_PATH).href);
  const vs = VECTOR_DATA();
  const { frames, idToSlot } = geom.resolveClusterFrames3D(vs.clusters, vs.columns, vs.count);
  assert.equal(frames.length, 2);
  for (const f of frames) assert.ok(f.spinSpeed <= geom.DRIFT_SPIN_MAX && f.spinSpeed >= geom.DRIFT_SPIN_MIN, `frame spinSpeed ${f.spinSpeed} must be serene`);
  const mkS = () => ({
    mot: true, redM: false, drag: false, fly: null, hoveringHit: false, sel: null, velYaw: 0, velPitch: 0, yaw: 0, tYaw: 0,
    mode: "vector", clFrames: frames, clIdToSlot: idToSlot, hCl: null, hovIdx: -1, focusClusterSlot: -1, probe: null, vData: vs,
    clCenterBuf: new Float32Array(256), clNormalBuf: new Float32Array(256), clPhases: new Float32Array(64),
    tgt: [0, 0, 0], eye: new Float32Array([0, 0, 3.15]), dist: 3.15, eSty: "ribbon", eDen: "backbone", tokens: { isLight: false },
  });
  const spin = (hz, sec, S0) => {
    const S = S0 || mkS(); const n = Math.round(sec * hz);
    for (let i = 0; i < n; i += 1) { geom.stepIdleDrift3D(S, 1 / hz); geom.updateClusterUniformBuffers3D(S, 1 / hz); }
    return S;
  };
  const s60 = spin(60, 8), s144 = spin(144, 8);
  for (let i = 0; i < 2; i += 1) {
    assert.ok(Math.abs(s60.clPhases[i]) > 0, "galaxies must keep a living swirl");
    assert.ok(Math.abs(s60.clPhases[i] - s144.clPhases[i]) < 1e-3, `galaxy ${i} phase must match at 60Hz vs 144Hz`);
    assert.ok(Math.abs(s60.clPhases[i]) <= geom.DRIFT_SPIN_MAX * 8 + 1e-6, "swirl must respect the serene cap");
    assert.ok(Math.abs(s60.clPhases[i]) < PREV_SPIN_MAX_RAD_S * 8 * 0.3, "swirl must be far slower than legacy");
  }
  assert.ok(Math.sign(s60.clPhases[0]) !== Math.sign(s60.clPhases[1]), "spin_dir is still honoured");
  s60.mot = false;
  const frozen = Array.from(s60.clPhases.slice(0, 2));
  spin(60, 2, s60);
  assert.deepEqual(Array.from(s60.clPhases.slice(0, 2)), frozen, "paused drift must freeze galaxy swirl");
});

test("atlas-3d.js stays within size budget and drift logic is mode-agnostic", () => {
  const raw = fs.readFileSync(ATLAS_3D_PATH);
  const lf = Buffer.byteLength(raw.toString("utf8").replace(/\r\n/g, "\n"), "utf8");
  assert.ok(lf < 45200, `atlas-3d.js LF size must stay < 45,200 B, got ${lf}`);
  const src = raw.toString("utf8");
  assert.ok(src.includes("stepIdleDrift3D(S, dt)"), "render loop must delegate to stepIdleDrift3D");
  assert.ok(!src.includes("dt * 0.013"), "legacy vector-only per-render yaw increment must be gone");
  assert.ok(!/S\.mode !== "vector" \|\| !S\.mot/.test(src), "needsFrame must not gate drift on vector mode");
});

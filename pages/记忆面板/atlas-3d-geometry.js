/* ============================================================
   记忆星图 · Memory Atlas — 3D Instanced Silk-Curve Geometry,
   Local-PCA Spiral Galaxy Frames, Procedural GPU Star-Dust,
   Graph Backbone De-Hairballing & Zero-Alloc Spatial Pick Grid
   100% Original Clean-Room MIT Implementation
   ============================================================ */

const { abs, min, max, sin, cos, tan, hypot, sqrt, log, log2, pow, exp, floor, ceil, PI } = Math;
const F32 = Float32Array;
const isA = Array.isArray;
const isFin = Number.isFinite;
const clamp = (v, lo, hi) => max(lo, min(hi, v));
const mix3 = (a, b, f) => [a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f];
const isLeafType = (n) => !!n && (n.node_type === "memory" || n.node_type === "cue");
const QUAD = [-1, -1, 1, -1, 1, 1, -1, -1, 1, 1, -1, 1];

// Curated 「鎏金星河 · Obsidian Gold」 core-to-arm color stops (0..1 linear-ish sRGB)
const GOLD_CORE_HOT = [1.0, 0.969, 0.875];     // #FFF7DF incandescent ivory-gold
const GOLD_BULGE = [0.957, 0.780, 0.420];      // #F4C76B champagne gold
const SILVER_ARM_INNER = [0.863, 0.910, 1.0];  // #DCE8FF ice-silver
const SILVER_ARM_OUTER = [0.612, 0.722, 0.902];// #9CB8E6 pale cerulean-periwinkle

// Subtle ±16° per-galaxy temperature nuances for Obsidian Gold colorway (warm champagne / rose-gold / pale-ice)
const GALAXY_TEMP_NUANCES = [
  [1.00, 0.96, 0.86], // Pure champagne ivory
  [0.95, 0.97, 1.03], // Cool silver-ice
  [1.03, 0.92, 0.88], // Subtle rose-champagne
  [0.93, 0.96, 1.05], // Pale moonstone blue
  [1.02, 0.95, 0.83], // Honey-amber champagne
  [0.97, 0.95, 1.03], // Soft quartz-periwinkle
  [1.03, 0.94, 0.86], // Warm apricot-gold
  [0.92, 0.98, 1.02], // Glaze ice-cyan
];

function mulberry32(seed) {
  let a = (seed | 0) + 0x6d2b79f5;
  return function rand() {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

// Fast quasi-Gaussian bell curve in [-1, 1] using sum of 3 uniforms (Central Limit Theorem)
function bellRand(rng) {
  return (rng() + rng() + rng() - 1.5) * 0.6667;
}

function norm3(v, fb) {
  const l = hypot(v[0], v[1], v[2]);
  if (l < 1e-6) return fb ? fb.slice() : [1, 0, 0];
  return [v[0] / l, v[1] / l, v[2] / l];
}

function cross3(a, b) {
  return [
    a[1] * b[2] - a[2] * b[1],
    a[2] * b[0] - a[0] * b[2],
    a[0] * b[1] - a[1] * b[0],
  ];
}

function dot3(a, b) {
  return a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
}

function isVec3(v) {
  return isA(v) && v.length >= 3 && isFin(v[0]) && isFin(v[1]) && isFin(v[2]) && hypot(v[0], v[1], v[2]) > 1e-5;
}

export function perspectiveMatrix(fov, asp, near, far, ox = 0, oy = 0, out) {
  const f = 1 / tan(fov * 0.5), nf = 1 / (near - far), m = out || new F32(16);
  if (out) m.fill(0);
  m[0] = f / max(0.05, asp); m[5] = f; m[8] = ox; m[9] = oy;
  m[10] = (far + near) * nf; m[11] = -1; m[14] = 2 * far * near * nf;
  return m;
}
export function lookAtMatrix(eye, tgt, up, out) {
  let zx = eye[0] - tgt[0], zy = eye[1] - tgt[1], zz = eye[2] - tgt[2], l = hypot(zx, zy, zz) || 1;
  zx /= l; zy /= l; zz /= l;
  let xx = up[1] * zz - up[2] * zy, xy = up[2] * zx - up[0] * zz, xz = up[0] * zy - up[1] * zx;
  l = hypot(xx, xy, xz) || 1; xx /= l; xy /= l; xz /= l;
  const yx = zy * xz - zz * xy, yy = zz * xx - zx * xz, yz = zx * xy - zy * xx, m = out || new F32(16);
  m.set([xx, yx, zx, 0, xy, yy, zy, 0, xz, yz, zz, 0,
    -(xx * eye[0] + xy * eye[1] + xz * eye[2]),
    -(yx * eye[0] + yy * eye[1] + yz * eye[2]),
    -(zx * eye[0] + zy * eye[1] + zz * eye[2]), 1]);
  return m;
}
export function mulMat4(a, b, target) {
  const o = target || new F32(16);
  for (let c = 0; c < 16; c += 4) for (let r = 0; r < 4; r++) o[c + r] = a[r] * b[c] + a[r + 4] * b[c + 1] + a[r + 8] * b[c + 2] + a[r + 12] * b[c + 3];
  return o;
}
export function projectPoint3D(x, y, z, mvp, w, h) {
  const cw = mvp[3] * x + mvp[7] * y + mvp[11] * z + mvp[15];
  if (cw <= 0.02) return null;
  const ndcZ = (mvp[2] * x + mvp[6] * y + mvp[10] * z + mvp[14]) / cw;
  if (ndcZ < -1 || ndcZ > 1) return null;
  return {
    sx: (((mvp[0] * x + mvp[4] * y + mvp[8] * z + mvp[12]) / cw) * 0.5 + 0.5) * w,
    sy: (0.5 - ((mvp[1] * x + mvp[5] * y + mvp[9] * z + mvp[13]) / cw) * 0.5) * h,
    depth: cw,
  };
}

/**
 * Rodrigues CPU rotation matching GALAXY_ROT_GLSL in atlas-3d-shaders.js
 * so screen-space picking stays 100% aligned with rotating spiral galaxies!
 */
export function rotatePointByFrame(x, y, z, frame, angle) {
  if (!frame || abs(angle) < 1e-5) return [x, y, z];
  const rx = x - frame.cx, ry = y - frame.cy, rz = z - frame.cz;
  const kx = frame.n[0], ky = frame.n[1], kz = frame.n[2];
  const c = cos(angle), s = sin(angle), oneC = 1 - c;
  const kdotr = kx * rx + ky * ry + kz * rz;
  const cx = ky * rz - kz * ry, cy = kz * rx - kx * rz, cz = kx * ry - ky * rx;
  return [
    frame.cx + rx * c + cx * s + kx * kdotr * oneC,
    frame.cy + ry * c + cy * s + ky * kdotr * oneC,
    frame.cz + rz * c + cz * s + kz * kdotr * oneC,
  ];
}

/**
 * Exact 3x3 symmetric Jacobi eigensolver for local-PCA plane extraction
 * when optional backend spiral fields (plane_u, plane_v, plane_normal) are absent.
 */
function jacobiEigen3x3(xx, xy, xz, yy, yz, zz) {
  const a = [xx, xy, xz, xy, yy, yz, xz, yz, zz];
  const v = [1, 0, 0, 0, 1, 0, 0, 0, 1];
  for (let iter = 0; iter < 12; iter += 1) {
    let p = 0, q = 1, maxOff = abs(a[1]);
    if (abs(a[2]) > maxOff) { maxOff = abs(a[2]); p = 0; q = 2; }
    if (abs(a[5]) > maxOff) { maxOff = abs(a[5]); p = 1; q = 2; }
    if (maxOff < 1e-9) break;
    const app = a[p * 3 + p], aqq = a[q * 3 + q], apq = a[p * 3 + q];
    const tau = (aqq - app) / (2 * apq);
    const t = tau >= 0 ? 1 / (tau + sqrt(1 + tau * tau)) : -1 / (-tau + sqrt(1 + tau * tau));
    const c = 1 / sqrt(1 + t * t), s = t * c;
    a[p * 3 + p] = app - t * apq;
    a[q * 3 + q] = aqq + t * apq;
    a[p * 3 + q] = a[q * 3 + p] = 0;
    const r = 3 - p - q;
    const apr = a[p * 3 + r], aqr = a[q * 3 + r];
    a[p * 3 + r] = a[r * 3 + p] = c * apr - s * aqr;
    a[q * 3 + r] = a[r * 3 + q] = s * apr + c * aqr;
    for (let k = 0; k < 3; k += 1) {
      const vp = v[k * 3 + p], vq = v[k * 3 + q];
      v[k * 3 + p] = c * vp - s * vq;
      v[k * 3 + q] = s * vp + c * vq;
    }
  }
  const vals = [
    { val: a[0], vec: [v[0], v[3], v[6]] },
    { val: a[4], vec: [v[1], v[4], v[7]] },
    { val: a[8], vec: [v[2], v[5], v[8]] },
  ].sort((u, w) => w.val - u.val);
  return vals;
}

function deterministicTiltedFrame(idx, seedId) {
  // Varied cinematic 3D inclinations (25°–68°); primary galaxy at crisp three-quarter viewing tilt
  const tilt = idx === 0 ? 0.68 : 0.46 + (((abs(seedId) * 0.6180339) % 1) * 0.72);
  const az = idx === 0 ? 0.42 : (idx * 2.3999632 + 0.35);
  const nx = sin(tilt) * cos(az);
  const ny = cos(tilt);
  const nz = sin(tilt) * sin(az);
  const n = norm3([nx, ny, nz], [0, 1, 0]);
  const ref = abs(n[1]) < 0.9 ? [0, 1, 0] : [1, 0, 0];
  const u = norm3(cross3(ref, n), [1, 0, 0]);
  const v = norm3(cross3(n, u), [0, 0, 1]);
  return { u, v, n };
}

/**
 * Resolve per-galaxy 3D orthonormal frames & spiral parameters (max 64 GPU slots):
 * - Gracefully consumes optional backend fields (plane_u, plane_v, plane_normal,
 *   morphology, arm_count, winding_k, core_radius, disk_radius, spin_dir, spin_speed)
 * - Falls back cleanly to exact 3x3 local-PCA covariance eigendecomposition + deterministic
 *   cinematic inclination when backend metadata is absent!
 */
export function resolveClusterFrames3D(clusters, columns, count) {
  const list = isA(clusters) ? clusters : [];
  const frames = [];
  const idToSlot = new Map();
  const hasCols = !!(columns && columns.x && columns.y && columns.c && count > 0);

  // Pre-accumulate local covariance per cluster only when needed (single O(N) pass)
  const covMap = new Map();
  const needsPca = list.some((cl) => cl && (!isVec3(cl.plane_u) || !isVec3(cl.plane_v) || !isVec3(cl.plane_normal)));
  if (needsPca && hasCols) {
    const cxArr = columns.x, cyArr = columns.y, czArr = columns.z || [], ccArr = columns.c;
    const centerById = new Map();
    for (let i = 0; i < list.length; i += 1) {
      const cl = list[i];
      if (cl) centerById.set(cl.id, [cl.cx || 0, cl.cy || 0, cl.cz || 0]);
    }
    const stride = count > 6000 ? 2 : 1;
    for (let i = 0; i < count; i += stride) {
      const cid = ccArr[i];
      const cen = centerById.get(cid);
      if (!cen) continue;
      let st = covMap.get(cid);
      if (!st) { st = { n: 0, xx: 0, xy: 0, xz: 0, yy: 0, yz: 0, zz: 0, maxR2: 0 }; covMap.set(cid, st); }
      const dx = (cxArr[i] || 0) - cen[0];
      const dy = (cyArr[i] || 0) - cen[1];
      const dz = (czArr[i] || 0) - cen[2];
      st.n += 1;
      st.xx += dx * dx; st.xy += dx * dy; st.xz += dx * dz;
      st.yy += dy * dy; st.yz += dy * dz; st.zz += dz * dz;
      const r2 = dx * dx + dy * dy + dz * dz;
      if (r2 > st.maxR2) st.maxR2 = r2;
    }
  }

  const morphCycle = ["spiral_2", "barred_spiral", "spiral_3", "flocculent_4", "spiral_2", "ring"];
  const limit = min(64, list.length);
  for (let i = 0; i < limit; i += 1) {
    const cl = list[i];
    if (!cl) continue;
    let u, v, n, source = "backend";
    if (isVec3(cl.plane_u) && isVec3(cl.plane_v) && isVec3(cl.plane_normal)) {
      u = norm3(cl.plane_u, [1, 0, 0]);
      n = norm3(cl.plane_normal, [0, 1, 0]);
      // Strict Gram-Schmidt orthonormalization
      const du = dot3(u, n);
      u = norm3([u[0] - n[0] * du, u[1] - n[1] * du, u[2] - n[2] * du], [1, 0, 0]);
      v = norm3(cross3(n, u), [0, 0, 1]);
    } else {
      source = "local_pca";
      const st = covMap.get(cl.id);
      if (st && st.n >= 6) {
        const eig = jacobiEigen3x3(st.xx / st.n, st.xy / st.n, st.xz / st.n, st.yy / st.n, st.yz / st.n, st.zz / st.n);
        const flatRatio = eig[0].val > 1e-6 ? eig[2].val / eig[0].val : 1;
        if (flatRatio < 0.72) {
          u = norm3(eig[0].vec, [1, 0, 0]);
          const rawV = norm3(eig[1].vec, [0, 1, 0]);
          n = norm3(cross3(u, rawV), [0, 0, 1]);
          v = norm3(cross3(n, u), [0, 1, 0]);
        } else {
          const det = deterministicTiltedFrame(i, cl.id || i);
          u = det.u; v = det.v; n = det.n;
        }
      } else {
        const det = deterministicTiltedFrame(i, cl.id || i);
        u = det.u; v = det.v; n = det.n;
      }
    }

    const cnt = max(1, Number(cl.count) || 1);
    const estR = covMap.get(cl.id) && covMap.get(cl.id).maxR2 > 1e-4 ? sqrt(covMap.get(cl.id).maxR2) : 0;
    const diskR = clamp(
      isFin(cl.disk_radius) && cl.disk_radius > 0.02
        ? cl.disk_radius
        : max(Number(cl.radius) || 0.18, estR * 0.92),
      0.08,
      0.62
    );
    const coreR = clamp(
      isFin(cl.core_radius) && cl.core_radius > 0.008 ? cl.core_radius : diskR * 0.16,
      0.02,
      diskR * 0.55
    );
    const morph = typeof cl.morphology === "string" && cl.morphology.trim()
      ? cl.morphology.trim().toLowerCase()
      : (cnt < 18 ? "globular_cluster" : morphCycle[i % morphCycle.length]);
    const isGlobMorph = morph.startsWith("globular");
    const armCount = isFin(cl.arm_count) && cl.arm_count >= 0
      ? clamp(Math.round(cl.arm_count), 0, 6)
      : (morph.includes("3") ? 3 : morph.includes("4") ? 4 : isGlobMorph ? 0 : 2);
    const windingK = isFin(cl.winding_k) && cl.winding_k > 0.2
      ? clamp(cl.winding_k, 0.8, 6.5)
      : (morph === "flocculent_4" || morph === "spiral_4arm" ? 2.75 : morph === "barred_spiral" ? 3.0 : 3.15);
    const spiralLogC = isFin(cl.spiral_log_c) && cl.spiral_log_c > 0.2
      ? clamp(cl.spiral_log_c, 0.5, 12.0)
      : 4.0;
    const spinDir = isFin(cl.spin_dir) && cl.spin_dir !== 0 ? (cl.spin_dir > 0 ? 1 : -1) : (i % 2 === 0 ? 1 : -1);
    const spinSpeed = serenSpinSpeed3D(isFin(cl.spin_speed) && cl.spin_speed > 0
      ? clamp(cl.spin_speed, 0.008, 0.14)
      : clamp(0.044 / (0.65 + diskR * 2.1), 0.016, 0.052));

    const frame = {
      slot: frames.length,
      id: cl.id,
      label: cl.label || "",
      count: cnt,
      cx: cl.cx || 0,
      cy: cl.cy || 0,
      cz: cl.cz || 0,
      u, v, n,
      morphology: morph,
      armCount,
      windingK,
      spiralLogC,
      coreRadius: coreR,
      diskRadius: diskR,
      spinDir,
      spinSpeed,
      source,
    };
    idToSlot.set(cl.id, frame.slot);
    frames.push(frame);
  }
  return { frames, idToSlot };
}

/**
 * Build a static TRIANGLE_STRIP template (t in [0,1], side in {-1,+1})
 * for WebGL2 gl.drawArraysInstanced analytic Bezier silk curves.
 * T=36 (bridges/probes), T=20 (intra-galaxy filaments), T=48 (focus ignition).
 */
export function buildSilkTemplateStrip(segments) {
  const T = max(8, Math.round(segments || 36));
  const arr = new F32((T + 1) * 4);
  for (let s = 0; s <= T; s += 1) {
    const t = s / T;
    const off = s * 4;
    arr[off] = t;
    arr[off + 1] = -1.0;
    arr[off + 2] = t;
    arr[off + 3] = 1.0;
  }
  return { data: arr, vertexCount: (T + 1) * 2, segments: T };
}

/**
 * Compute graceful outward-bowing 3D quadratic Bezier control point
 * with deterministic lateral strand separation for multi-strand inter-galaxy bridges.
 */
export function computeBezierControl3D(a, b, bowF, strandOffset, galacticCenter) {
  const [ax, ay, az] = a;
  const [bx, by, bz] = b;
  const mx = (ax + bx) * 0.5, my = (ay + by) * 0.5, mz = (az + bz) * 0.5;
  const dx = bx - ax, dy = by - ay, dz = bz - az;
  const dist = hypot(dx, dy, dz) || 1;
  const bow = min(0.36, dist * (bowF || 0.19));
  const gx = galacticCenter ? galacticCenter[0] : 0;
  const gy = galacticCenter ? galacticCenter[1] : 0;
  const gz = galacticCenter ? galacticCenter[2] : 0;
  const rx = mx - gx, ry = my - gy, rz = mz - gz;
  const rl = hypot(rx, ry, rz);
  let ox = rl > 0.06 ? rx / rl : 0;
  let oy = rl > 0.06 ? ry / rl : 1;
  let oz = rl > 0.06 ? rz / rl : 0;
  // Orthogonalize outward bow direction against chord so arc never collapses lengthwise
  const uChord = [dx / dist, dy / dist, dz / dist];
  const proj = ox * uChord[0] + oy * uChord[1] + oz * uChord[2];
  ox -= uChord[0] * proj; oy -= uChord[1] * proj; oz -= uChord[2] * proj;
  const ol = hypot(ox, oy, oz);
  if (ol > 1e-4) { ox /= ol; oy /= ol; oz /= ol; }
  else {
    const tmp = abs(uChord[1]) < 0.85 ? [0, 1, 0] : [1, 0, 0];
    const cr = norm3(cross3(uChord, tmp), [0, 1, 0]);
    ox = cr[0]; oy = cr[1]; oz = cr[2];
  }
  let sx = 0, sy = 0, sz = 0;
  if (strandOffset) {
    const lat = norm3(cross3(uChord, [ox, oy, oz]), [0, 0, 1]);
    const sDist = min(0.11, dist * 0.095) * strandOffset;
    sx = lat[0] * sDist; sy = lat[1] * sDist; sz = lat[2] * sDist;
  }
  return [mx + ox * bow + sx, my + oy * bow + sy, mz + oz * bow + sz];
}

// 21 floats per curve instance: p0(3) + ctrl(3) + p1(3) + colA(4) + colB(4) + spec(4)
export const SILK_INSTANCE_STRIDE = 21;

export function pushSilkInstance(out, p0, ctrl, p1, cA, cB, halfWidthPx, pulseSeed, slotA, slotB) {
  out.push(
    p0[0], p0[1], p0[2],
    ctrl[0], ctrl[1], ctrl[2],
    p1[0], p1[1], p1[2],
    cA[0], cA[1], cA[2], cA[3],
    cB[0], cB[1], cB[2], cB[3],
    max(0.28, halfWidthPx || 0.72),
    isFin(pulseSeed) ? pulseSeed : -1.0,
    isFin(slotA) ? slotA : -1.0,
    isFin(slotB) ? slotB : -1.0
  );
}

/**
 * Curated 「鎏金星河 · Obsidian Gold」 radial starlight color:
 * - Warm incandescent ivory-gold cores -> ice-silver / pale-cerulean outer spiral arms
 * - Subtle ±16° per-galaxy temperature nuance
 */
export function resolveObsidianGoldColor(rNorm, clusterSlot, isCoreStar) {
  const nu = GALAXY_TEMP_NUANCES[abs(clusterSlot || 0) % GALAXY_TEMP_NUANCES.length];
  let base;
  if (isCoreStar || rNorm < 0.30) {
    base = mix3(GOLD_CORE_HOT, GOLD_BULGE, clamp(rNorm / 0.30, 0, 1) * 0.85);
  } else if (rNorm < 0.68) {
    base = mix3(GOLD_BULGE, SILVER_ARM_INNER, clamp((rNorm - 0.30) / 0.38, 0, 1));
  } else {
    base = mix3(SILVER_ARM_INNER, SILVER_ARM_OUTER, clamp((rNorm - 0.68) / 0.40, 0, 1));
  }
  return [
    clamp(base[0] * nu[0], 0, 1),
    clamp(base[1] * nu[1], 0, 1),
    clamp(base[2] * nu[2], 0, 1),
  ];
}

/**
 * Build static GPU Procedural Spiral Star-Dust VBO (9 floats per particle: pos3 + color3 + spec3[size, alpha, clusterSlot]):
 * - 6,000–16,000 pinpoint 1–3px micro-stars (4,000 in eco)
 * - Oblate incandescent champagne-gold galactic bulge at each galaxy core
 * - Anisotropic tangent-aligned spiral arm dust in exact (plane_u, plane_v, plane_normal)
 * - Subtle additive tidal star-stream particles scattered along major inter-galaxy bridges!
 */
export function buildProceduralSpiralDust3D(frameInfo, majorBridges, opts, helpers) {
  const { frames } = frameInfo || { frames: [] };
  const { isL, tier, colorway } = opts || {};
  const { palCol } = helpers || {};
  if (isL || colorway === "archival_ivory" || colorway === "classic" || !frames.length) return { data: new F32(0), count: 0 };

  const isObsidian = colorway === "obsidian_gold";
  const isObservatory = colorway === "observatory";
  const vpScale = clamp(Number(opts && opts.vpScale) || 1, 0.5, 1);
  const targetBudget = tier === "eco" ? 4200 : (tier === "high" || tier === "turbo" ? 12400 : 8800);
  // Tidal bridge dust reduced by 75% so galaxies stay the unmistakable visual hero
  const bridgeStreamBudget = isA(majorBridges) && majorBridges.length ? min(160, majorBridges.length * 4) : 0;
  const galaxyBudget = max(1200, targetBudget - bridgeStreamBudget);

  let sumWeight = 0;
  const weights = new F32(frames.length);
  for (let i = 0; i < frames.length; i += 1) {
    const w = sqrt(max(4, frames[i].count));
    weights[i] = w;
    sumWeight += w;
  }

  const out = [];
  for (let fi = 0; fi < frames.length; fi += 1) {
    const f = frames[fi];
    const rng = mulberry32((f.id + 17) * 2654435761);
    const nGal = max(120, Math.round((weights[fi] / max(1e-4, sumWeight)) * galaxyBudget));
    const nBulge = Math.round(nGal * 0.14);
    const nArms = Math.round(nGal * 0.78);
    const nHalo = max(8, nGal - nBulge - nArms);
    const clRgb = palCol ? palCol(f.id) : GOLD_BULGE;
    const isGlob = f.morphology.startsWith("globular") || f.armCount <= 0;
    const isBarred = f.morphology === "barred_spiral";
    const isRing = f.morphology === "ring" || f.morphology === "lenticular";
    const arms = max(2, f.armCount || 2);
    const coreRNorm = clamp(f.coreRadius / max(0.02, f.diskRadius), 0.10, 0.45);
    const armStartR = isBarred ? 0.28 : coreRNorm;
    const spiralLogC = isFin(f.spiralLogC) && f.spiralLogC > 0.2 ? f.spiralLogC : 4.0;
    const barTipPhase = isBarred ? (f.spinDir * 0.24) : 0.0;
    const barHalf = f.diskRadius * 0.28;

    const pushDust = (lx, ly, lz, rNorm, sz, al, isCore) => {
      const wx = f.cx + f.u[0] * lx + f.v[0] * ly + f.n[0] * lz;
      const wy = f.cy + f.u[1] * lx + f.v[1] * ly + f.n[1] * lz;
      const wz = f.cz + f.u[2] * lx + f.v[2] * ly + f.n[2] * lz;
      let col;
      if (isObsidian) {
        col = resolveObsidianGoldColor(rNorm, f.slot, isCore);
      } else if (isObservatory) {
        col = isCore ? mix3(clRgb, [0.98, 0.95, 0.86], 0.22) : mix3(clRgb, [0.84, 0.92, 0.99], clamp(rNorm * 0.08, 0, 0.10));
      } else {
        col = isCore ? mix3(clRgb, GOLD_CORE_HOT, 0.34) : mix3(clRgb, SILVER_ARM_INNER, clamp(rNorm * 0.20, 0, 0.24));
      }
      const sizeOut = isObservatory ? sz * 0.78 : sz;
      const alphaOut = (isObservatory ? al * 0.55 : al) * vpScale;
      out.push(wx, wy, wz, col[0], col[1], col[2], sizeOut, alphaOut, f.slot);
    };

    // 1. Restrained Oblate Galactic Bulge (14% share, alpha 0.03-0.09 -> ZERO core white-out!)
    for (let k = 0; k < nBulge; k += 1) {
      const uR = pow(rng(), 1.85);
      const r = uR * f.coreRadius * 1.12;
      const ang = rng() * PI * 2;
      const rNorm = clamp(r / max(0.02, f.diskRadius), 0, 1);
      const zSpread = f.coreRadius * (0.36 * exp(-uR * uR * 2.4) + 0.07);
      const lz = bellRand(rng) * zSpread;
      const sz = 1.0 + (1 - uR) * 0.85 + rng() * 0.3;
      const al = clamp((0.03 + (1 - uR) * 0.06) * (0.75 + rng() * 0.5), 0.03, 0.09);
      pushDust(cos(ang) * r, sin(ang) * r, lz, rNorm, sz, al, true);
    }

    // 2. Synchronized M51 Logarithmic Spiral Arm Dust (78% share, exact backend ln(1 + spiralLogC * rArm) law!)
    for (let k = 0; k < nArms; k += 1) {
      if (isGlob) {
        const uR = pow(rng(), 1.35);
        const r = uR * f.diskRadius * 0.88;
        const th = rng() * PI * 2;
        const cosPh = rng() * 2 - 1;
        const sinPh = sqrt(max(0, 1 - cosPh * cosPh));
        pushDust(r * sinPh * cos(th), r * sinPh * sin(th), r * cosPh * 0.82, uR, 0.95 + rng() * 0.9, 0.04 + (1 - uR) * 0.06, uR < 0.22);
        continue;
      }
      if (isRing) {
        const ringR = clamp(0.72 + bellRand(rng) * 0.16, 0.22, 1.04);
        const r = ringR * f.diskRadius;
        const ang = rng() * PI * 2;
        const lz = bellRand(rng) * f.diskRadius * 0.034;
        pushDust(cos(ang) * r, sin(ang) * r, lz, ringR, 0.95 + rng() * 0.95, 0.04 + rng() * 0.06, false);
        continue;
      }
      const armIdx = k % arms;
      const armBase = (armIdx * PI * 2) / arms;
      if (isBarred && k < nArms * 0.14) {
        // Slender inner galactic bar aligned along armBase (0 / PI)
        const along = (rng() * 2 - 1) * barHalf;
        const across = bellRand(rng) * f.coreRadius * 0.28;
        const lz = bellRand(rng) * f.coreRadius * 0.14;
        const rNorm = clamp(hypot(along, across) / max(0.02, f.diskRadius), 0, 1);
        pushDust(along, across, lz, rNorm, 1.0 + rng() * 0.85, 0.04 + (1 - rNorm) * 0.055, rNorm < 0.18);
        continue;
      }
      const rArm = pow(rng(), 0.88);
      const rNorm = armStartR + (1.0 - armStartR) * rArm;
      const r = rNorm * f.diskRadius;
      const windTheta = f.spinDir * f.windingK * log(1 + spiralLogC * rArm);
      // Tightened angular dispersion (angJitter * 0.55) keeps inter-arm dark lanes unmistakably sharp!
      const angJitter = bellRand(rng) * (0.14 + 0.34 * rNorm) * 0.55 * (f.morphology === "flocculent_4" || f.morphology === "spiral_4arm" ? 1.22 : 1.0);
      const theta = armBase + barTipPhase + windTheta + angJitter;
      // Wafer-thin galactic disk thickness matching astronomical spirals
      const zThick = f.diskRadius * (0.028 + 0.072 * exp(-4.2 * rNorm * rNorm));
      const lz = bellRand(rng) * zThick;
      const armCoreBoost = exp(-angJitter * angJitter * 14.0);
      const sz = 0.95 + armCoreBoost * 0.95 + rng() * 0.55;
      const al = clamp((0.034 + armCoreBoost * 0.078) * (1.06 - rNorm * 0.42), 0.025, 0.12);
      pushDust(cos(theta) * r, sin(theta) * r, lz, rNorm, sz, al, false);
    }

    // 3. Delicate Outer Star Halo
    for (let k = 0; k < nHalo; k += 1) {
      const rNorm = 0.56 + rng() * 0.54;
      const r = rNorm * f.diskRadius;
      const th = rng() * PI * 2;
      const lz = bellRand(rng) * f.diskRadius * 0.11;
      pushDust(cos(th) * r, sin(th) * r, lz, rNorm, 0.9 + rng() * 0.75, 0.025 + rng() * 0.04, false);
    }
  }

  // 4. Whisper-Subtle Tidal Star-Stream Particles (75% reduced so bridges never compete with galaxies)
  if (bridgeStreamBudget > 0 && isA(majorBridges)) {
    const rng = mulberry32(90125);
    const maxBr = min(majorBridges.length, 20);
    const perBridge = max(3, Math.floor(bridgeStreamBudget / max(1, maxBr)));
    for (let bi = 0; bi < maxBr; bi += 1) {
      const br = majorBridges[bi];
      const [ax, ay, az] = br.p0;
      const [cx, cy, cz] = br.ctrl;
      const [bx, by, bz] = br.p1;
      for (let k = 0; k < perBridge; k += 1) {
        const t = 0.09 + rng() * 0.82;
        const u = 1 - t;
        const px = u * u * ax + 2 * u * t * cx + t * t * bx;
        const py = u * u * ay + 2 * u * t * cy + t * t * by;
        const pz = u * u * az + 2 * u * t * cz + t * t * bz;
        const scatter = 0.008 + 0.009 * sin(t * PI);
        const wx = px + bellRand(rng) * scatter;
        const wy = py + bellRand(rng) * scatter;
        const wz = pz + bellRand(rng) * scatter;
        const col = isObsidian
          ? mix3(GOLD_BULGE, SILVER_ARM_INNER, t * 0.65 + 0.15)
          : mix3(br.cA, br.cB, t);
        const midEnv = sin(t * PI);
        out.push(wx, wy, wz, col[0], col[1], col[2], 0.9 + rng() * 0.7, (0.025 + midEnv * 0.045) * (0.7 + rng() * 0.4) * vpScale, -1.0);
      }
    }
  }

  return { data: new F32(out), count: (out.length / 9) | 0 };
}

export function createInline3DLayoutWorker() {
  if (typeof Worker !== "function" || typeof Blob !== "function" || typeof URL === "undefined" || typeof URL.createObjectURL !== "function") return null;
  // Clean-room d3-force-inspired velocity-decay cooling (alpha -> alphaMin -> exact v = 0 rest).
  const code = `self.onmessage=function(ev){var m=ev.data||{},g=m.generation||0,p=m.positions,e=m.edges;if(!p||!p.length){self.postMessage({generation:g,positions:p});return;}var n=Math.floor(p.length/3),o=new Float32Array(p),v=new Float32Array(n*3),st=n<=400?20:12,ec=e?Math.floor(e.length/2):0,alpha=1.0,alphaMin=0.001,alphaDecay=1-Math.pow(alphaMin,1/Math.max(1,st)),velDecay=0.6;for(var s=0;s<st&&alpha>=alphaMin;s++){var lr=0.14*alpha;for(var k=0;k<ec;k++){var a=e[k*2]*3,b=e[k*2+1]*3,dx=o[b]-o[a],dy=o[b+1]-o[a+1],dz=o[b+2]-o[a+2],d=Math.sqrt(dx*dx+dy*dy+dz*dz)+0.01,pl=(d-0.36)*0.052*lr,fx=dx/d*pl,fy=dy/d*pl,fz=dz/d*pl;v[a]+=fx;v[a+1]+=fy;v[a+2]+=fz;v[b]-=fx;v[b+1]-=fy;v[b+2]-=fz;}var sk=Math.min(12,Math.max(1,n-1));for(var i=0;i<n;i++){var ix=o[i*3],iy=o[i*3+1],iz=o[i*3+2],rx=0,ry=0,rz=0;for(var q=0;q<sk;q++){var j=q<4?((i+q+1)%n):((i*37+q*97+s*13+1)%n);if(j===i)continue;var ddx=ix-o[j*3],ddy=iy-o[j*3+1],ddz=iz-o[j*3+2],iv=0.020/(ddx*ddx+ddy*ddy+ddz*ddz+0.022);rx+=ddx*iv;ry+=ddy*iv;rz+=ddz*iv;}v[i*3]=(v[i*3]+Math.max(-0.08,Math.min(0.08,rx*lr)))*velDecay;v[i*3+1]=(v[i*3+1]+Math.max(-0.08,Math.min(0.08,ry*lr)))*velDecay;v[i*3+2]=(v[i*3+2]+Math.max(-0.08,Math.min(0.08,rz*lr)))*velDecay;o[i*3]=(ix+v[i*3])*0.996;o[i*3+1]=(iy+v[i*3+1])*0.996;o[i*3+2]=(iz+v[i*3+2])*0.996;}alpha+=(0-alpha)*alphaDecay;}v.fill(0);self.postMessage({generation:g,positions:o},[o.buffer]);};`;
  try {
    const u = URL.createObjectURL(new Blob([code], { type: "application/javascript" }));
    const w = new Worker(u);
    URL.revokeObjectURL(u);
    return w;
  } catch (_) {
    return null;
  }
}

export function pushSeg(p, c, ax, ay, az, bx, by, bz, col, a) {
  p.push(ax, ay, az, bx, by, bz);
  c.push(col[0], col[1], col[2], a, col[0], col[1], col[2], a);
}
export function appendArc(oP, oC, a, b, cA, cB, segs, bowF) {
  const n = max(2, segs || 5), [ax, ay, az] = a, [bx, by, bz] = b;
  const [cx, cy, cz] = computeBezierControl3D(a, b, bowF || 0.17, 0);
  let px = ax, py = ay, pz = az, pr = cA[0], pg = cA[1], pb = cA[2], pa = cA[3];
  for (let s = 1; s <= n; s++) {
    const t = s / n, iv = 1 - t, i2 = iv * iv, m2 = 2 * iv * t, t2 = t * t;
    const qx = i2 * ax + m2 * cx + t2 * bx, qy = i2 * ay + m2 * cy + t2 * by, qz = i2 * az + m2 * cz + t2 * bz;
    const qr = cA[0] + (cB[0] - cA[0]) * t, qg = cA[1] + (cB[1] - cA[1]) * t, qb = cA[2] + (cB[2] - cA[2]) * t, qa = cA[3] + (cB[3] - cA[3]) * t;
    oP.push(px, py, pz, qx, qy, qz);
    oC.push(pr, pg, pb, pa, qr, qg, qb, qa);
    px = qx; py = qy; pz = qz; pr = qr; pg = qg; pb = qb; pa = qa;
  }
}
export function addRings3D(oP, oC, isL, accRgb) {
  const rc = isL ? [0.28, 0.37, 0.54] : mix3(accRgb, [0.78, 0.84, 0.94], 0.35);
  const a = isL ? 0.065 : 0.042, n = 72, r = 1.24;
  for (let i = 0; i < n; i++) {
    const a0 = (PI * 2 * i) / n, a1 = (PI * 2 * (i + 1)) / n, c0 = cos(a0) * r, s0 = sin(a0) * r, c1 = cos(a1) * r, s1 = sin(a1) * r;
    pushSeg(oP, oC, c0, 0, s0, c1, 0, s1, rc, a);
    pushSeg(oP, oC, c0, s0, 0, c1, s1, 0, rc, a * 0.55);
  }
}
function pushPuff(o, x, y, z, rad, c, al, sd) {
  for (let k = 0; k < 12; k += 2) o.push(x, y, z, rad, c[0], c[1], c[2], al, QUAD[k], QUAD[k + 1], sd);
}
export function pushCloud3D(o, cx, cy, cz, br, rgb, al, id, isL, eco, acc3, isObsv, frame) {
  if (al <= 0.002) return;
  const sd = abs(id || 0) * 1.61803 + 0.37;
  const R = clamp(br * (isL ? 1.44 : 1.12), 0.11, 0.36);
  const maxAl = isL ? 0.24 : 0.18;
  const coreA = clamp(al * (eco ? 1.06 : 1.0), 0.004, maxAl);
  // Dark Observatory avoids grey-white wash; retain pure deep-space jewel chroma.
  const coreCol = isL ? rgb : (isObsv ? mix3(rgb, acc3 || rgb, 0.08) : mix3(rgb, GOLD_BULGE, 0.12));
  pushPuff(o, cx, cy, cz, R * 0.92, coreCol, coreA, sd);

  let ux, uy, uz, vx, vy, vz;
  if (frame && Array.isArray(frame.u) && Array.isArray(frame.v)) {
    [ux, uy, uz] = frame.u;
    [vx, vy, vz] = frame.v;
  } else {
    const th = sd * 2.39996, ph = ((sd * 1.31) % PI) - PI * 0.5, cp = cos(ph);
    ux = cos(th) * cp; uy = sin(ph); uz = sin(th) * cp;
    const tx = -sin(th), ty = cp * 0.45, tz = cos(th), tl = hypot(tx, ty, tz) || 1;
    vx = tx / tl; vy = ty / tl; vz = tz / tl;
  }
  const f1 = br * 0.28, f2 = br * 0.12;
  const wisp1Col = isL ? rgb : mix3(rgb, acc3 || rgb, isObsv ? 0.12 : 0.18);
  pushPuff(o, cx + ux * f1 + vx * f2, cy + uy * f1 + vy * f2, cz + uz * f1 + vz * f2, R * 0.76, wisp1Col, clamp(al * 0.64, 0.004, maxAl * 0.85), sd + 1.73);
  // Dark space themes stop at 2 transparent layers to prevent muddy grey-white overlap haze.
  if (eco || !isL) return;
  const wisp2Col = mix3(rgb, [0.46, 0.56, 0.72], 0.14);
  pushPuff(o, cx - ux * (br * 0.26) - vx * (br * 0.14), cy - uy * (br * 0.26) - vy * (br * 0.14), cz - uz * (br * 0.26) - vz * (br * 0.14), R * 0.72, wisp2Col, clamp(al * 0.58, 0.004, maxAl * 0.78), sd + 3.41);
}

const _csrCache = new WeakMap();
const _frameCache = new WeakMap();
const _cleanLblCache = new WeakMap();

/**
 * Measure exact screen-space overlap of the open inspector drawer (#drawer) using
 * layout offsetWidth/offsetHeight so slide-in CSS transforms never distort centering.
 * Returns OpenGL column-major off-axis frustum offsets:
 *   m[8] = +D_overlap / W (desktop >= 769px right drawer)
 *   m[9] = -H_overlap / H (mobile  <  769px bottom drawer)
 */
export function measureDrawerOverlap3D(canvas, w, h) {
  const d = typeof document !== "undefined" ? document.getElementById("drawer") : null;
  if (!d || !d.classList || !d.classList.contains("is-open")) {
    return { ox: 0, oy: 0, rightPx: 0, bottomPx: 0 };
  }
  const safeW = max(1, w || 800);
  const safeH = max(1, h || 560);
  const docEl = typeof document !== "undefined" ? document.documentElement : null;
  const winW = (docEl && docEl.clientWidth > 0 ? docEl.clientWidth : 0)
    || (typeof window !== "undefined" && window.innerWidth > 0 ? window.innerWidth : 0)
    || safeW;
  const cRect = canvas && typeof canvas.getBoundingClientRect === "function"
    ? canvas.getBoundingClientRect()
    : null;
  const hasRectW = !!(cRect && isFin(cRect.width) && cRect.width > 0);
  const hasRectH = !!(cRect && isFin(cRect.height) && cRect.height > 0);

  if (winW >= 769) {
    const rectW = typeof d.getBoundingClientRect === "function" ? (d.getBoundingClientRect().width || 0) : 0;
    const dw = (d.offsetWidth > 0 ? d.offsetWidth : 0)
      || rectW
      || (winW <= 1024 ? min(360, winW * 0.44) : min(480, winW * 0.92));
    const drawerLeft = winW - dw;
    const rawOverlap = hasRectW ? (cRect.right - drawerLeft) : dw;
    const overlap = clamp(rawOverlap, 0, safeW * 0.65);
    return { ox: overlap / safeW, oy: 0, rightPx: overlap, bottomPx: 0 };
  }
  const winH = (docEl && docEl.clientHeight > 0 ? docEl.clientHeight : 0)
    || (typeof window !== "undefined" && window.innerHeight > 0 ? window.innerHeight : 0)
    || safeH;
  const dRect = typeof d.getBoundingClientRect === "function" ? d.getBoundingClientRect() : null;
  const rectH = dRect && isFin(dRect.height) && dRect.height > 0 ? dRect.height : 0;
  const rawH = (d.offsetHeight > 0 ? d.offsetHeight : 0) || rectH || safeH * 0.5;
  let dh = rawH;
  const isAtlasPeek = Boolean(d.classList && d.classList.contains("is-atlas-peek"));
  const detent = (d.dataset && d.dataset.atlasDetent) || "";
  if (dRect && isFin(dRect.top)) {
    const visibleH = clamp(winH - dRect.top, 0, rawH);
    if (isAtlasPeek && detent === "peek" && visibleH < winH * 0.2) {
      dh = min(rawH, winH * 0.56);
    } else if (visibleH > 1) {
      dh = visibleH;
    } else if (isAtlasPeek) {
      dh = min(rawH, winH * 0.56);
    }
  } else if (isAtlasPeek && detent === "peek") {
    dh = min(rawH, winH * 0.56);
  }
  const rawOverlapY = hasRectH ? (cRect.bottom - (winH - dh)) : dh;
  const overlapY = clamp(rawOverlapY, 0, safeH * 0.65);
  return { ox: 0, oy: -(overlapY / safeH), rightPx: 0, bottomPx: overlapY };
}

export function resolveFlyTarget3D(S, wx, wy, wz, tz, opt) {
  const o = opt || {};
  let tx = wx || 0, ty = wy || 0, tzW = wz || 0;
  let slot = isFin(o.clusterSlot)
    ? o.clusterSlot
    : (o.clusterId !== undefined && S.clIdToSlot.has(o.clusterId) ? S.clIdToSlot.get(o.clusterId) : -1);
  if (slot < 0 && S.sel && S.sel.kind === "memory" && S.vData && S.vData.columns && S.vData.columns.c && isFin(S.sel.index)) {
    slot = S.clIdToSlot.get(S.vData.columns.c[S.sel.index]) ?? -1;
  }
  if (slot < 0) slot = S.focusClusterSlot;
  if (slot >= 0 && slot < S.clFrames.length) {
    S.focusClusterSlot = S.frozenSlot = slot;
    if (abs(S.clPhases[slot]) > 1e-5 && o.applyClusterPhase !== false) {
      const rp = rotatePointByFrame(tx, ty, tzW, S.clFrames[slot], S.clPhases[slot]);
      tx = rp[0]; ty = rp[1]; tzW = rp[2];
    }
  }
  const idealD = isFin(o.targetDist) ? clamp(o.targetDist, 0.16, 6) : clamp(3.2 / max(0.5, tz || 2.8), 0.36, 1.05);
  const destD = o.allowZoomOut ? idealD : min(S.dist, idealD);
  return { target: [tx, ty, tzW], dist: destD, dur: o.durationMs || 620, keepAng: o.preserveAngles !== false };
}

export function hitOffscreenCapsule3D(S, sx, sy) {
  const caps = S && S.offscreenCapsules;
  if (!isA(caps) || !caps.length) return null;
  for (let i = 0; i < caps.length; i += 1) {
    const c = caps[i];
    if (sx >= c.x1 && sx <= c.x2 && sy >= c.y1 && sy <= c.y2) {
      return { kind: c.kind, id: c.id, index: c.index, data: c.data };
    }
  }
  return null;
}

export function computeCamStamp3D(S) {
  return `${S.dataStamp}|${S.w}|${S.h}|${S.yaw.toFixed(4)}|${S.pitch.toFixed(4)}|${S.dist.toFixed(4)}|${S.tgt[0].toFixed(3)}|${S.tgt[1].toFixed(3)}|${S.tgt[2].toFixed(3)}|${S.drX.toFixed(4)}|${S.drY.toFixed(4)}|${S.tlMin.toFixed(3)}|${S.tlMax.toFixed(3)}|${(S.phaseHash || 0).toFixed(4)}`;
}

function getCachedClusterFrames3D(vs) {
  if (!vs) return resolveClusterFrames3D([], null, 0);
  const prev = _frameCache.get(vs);
  if (prev && prev.clusters === vs.clusters && prev.count === vs.count) return prev.frameInfo;
  const frameInfo = resolveClusterFrames3D(vs.clusters, vs.columns, vs.count);
  _frameCache.set(vs, { clusters: vs.clusters, count: vs.count, frameInfo });
  return frameInfo;
}

function getCachedCleanLabels3D(vs, cleanDisplayLabel) {
  if (!vs || !vs.columns) return [];
  const prev = _cleanLblCache.get(vs);
  if (prev && prev.lbl === vs.columns.lbl && prev.count === vs.count) return prev.cleaned;
  const c = vs.columns, n = vs.count | 0;
  const cleaned = new Array(n);
  for (let i = 0; i < n; i += 1) {
    cleaned[i] = cleanDisplayLabel((c.lbl && c.lbl[i]) || (c.id && c.id[i]) || "");
  }
  _cleanLblCache.set(vs, { lbl: vs.columns.lbl, count: vs.count, cleaned });
  return cleaned;
}

export function collectVectorHop2Nodes3D(vs, mask, activeIdx, hop1, hopDepth, cap) {
  const hop2List = [];
  const hop2Set = new Set();
  const hop2Pairs = [];
  if (!vs || !vs.knn_links || !vs.knn_links.length || !hop1 || !hop1.length || (hopDepth || 1) < 2) {
    return { hop2List, hop2Set, hop2Pairs };
  }
  const csr = ensureVectorCsr3D(vs);
  if (!csr || !csr.nbr.length) return { hop2List, hop2Set, hop2Pairs };
  const hop1Set = new Set([activeIdx, ...hop1]);
  const maxNodes = max(1, cap || 12);
  const seenPair = new Set();
  const top1N = min(5, hop1.length);
  for (let h = 0; h < top1N && hop2List.length < maxNodes; h += 1) {
    const mid = hop1[h];
    if (mid < 0 || mid >= csr.count) continue;
    const start = csr.head[mid], end = csr.head[mid + 1];
    for (let p = start; p < end && hop2List.length < maxNodes; p += 1) {
      const dst = csr.nbr[p];
      if (hop1Set.has(dst) || (mask && !mask[dst])) continue;
      const pk = mid < dst ? mid + ":" + dst : dst + ":" + mid;
      if (seenPair.has(pk)) continue;
      seenPair.add(pk);
      if (!hop2Set.has(dst)) {
        hop2Set.add(dst);
        hop2List.push(dst);
      }
      hop2Pairs.push([mid, dst]);
    }
  }
  return { hop2List, hop2Set, hop2Pairs };
}

/**
 * Build & cache a compact Int32Array/Float32Array CSR adjacency graph for vs.knn_links
 * so hover/selection 1-hop & 2-hop neighborhood queries run in O(degree) (<0.03ms vs 2.2ms).
 */
export function ensureVectorCsr3D(vs) {
  if (!vs || !vs.count) return null;
  const links = vs.knn_links;
  const n = vs.count | 0;
  const prev = _csrCache.get(vs);
  if (prev && prev.links === links && prev.count === n) return prev;
  const head = new Int32Array(n + 1);
  if (!isA(links) || !links.length) {
    const empty = { links, count: n, head, nbr: new Int32Array(0), sim: new F32(0) };
    _csrCache.set(vs, empty);
    return empty;
  }
  const len = links.length;
  for (let i = 0; i < len; i += 1) {
    const l = links[i];
    if (!l) continue;
    const a = l[0] | 0, b = l[1] | 0;
    if (a < 0 || b < 0 || a >= n || b >= n || a === b) continue;
    head[a + 1] += 1;
    head[b + 1] += 1;
  }
  for (let i = 1; i <= n; i += 1) head[i] += head[i - 1];
  const total = head[n];
  const nbr = new Int32Array(total);
  const sim = new F32(total);
  const cur = new Int32Array(head);
  for (let i = 0; i < len; i += 1) {
    const l = links[i];
    if (!l) continue;
    const a = l[0] | 0, b = l[1] | 0;
    if (a < 0 || b < 0 || a >= n || b >= n || a === b) continue;
    const w = Number(l[2]) || 0.55;
    const pa = cur[a]++;
    nbr[pa] = b;
    sim[pa] = w;
    const pb = cur[b]++;
    nbr[pb] = a;
    sim[pb] = w;
  }
  const csr = { links, count: n, head, nbr, sim };
  _csrCache.set(vs, csr);
  return csr;
}

/**
 * Pack 7 star-point attribute arrays into a single cache-aligned interleaved Float32Array
 * (11 floats / 44 B per star: pos3, col3, size, alpha, kind, timeNorm, clusterSlot).
 */
export function packInterleavedPoints3D(pos, col, sz, al, kd, tm, slotArr, count) {
  const n = count | 0;
  const out = new F32(n * 11);
  for (let i = 0; i < n; i += 1) {
    const i3 = i * 3;
    const o = i * 11;
    out[o] = pos[i3];
    out[o + 1] = pos[i3 + 1];
    out[o + 2] = pos[i3 + 2];
    out[o + 3] = col[i3];
    out[o + 4] = col[i3 + 1];
    out[o + 5] = col[i3 + 2];
    out[o + 6] = sz[i];
    out[o + 7] = al[i];
    out[o + 8] = kd[i];
    out[o + 9] = tm[i];
    out[o + 10] = slotArr[i];
  }
  return out;
}

export function resolveNbrs3D(vs, mask, selI, provided) {
  const c = vs.columns, out = [], seen = new Set([selI]);
  const add = (i) => { if (i >= 0 && i < vs.count && !seen.has(i) && (!mask || mask[i])) { seen.add(i); out.push(i); } };
  if (isA(provided) && provided.length > 0) {
    provided.forEach(add);
    if (out.length > 0) return out;
  }
  if (out.length < 6) {
    const csr = ensureVectorCsr3D(vs);
    if (csr && selI >= 0 && selI < csr.count) {
      const start = csr.head[selI], end = csr.head[selI + 1];
      for (let p = start; p < end && out.length < 10; p += 1) add(csr.nbr[p]);
    }
  }
  if (out.length < 6 && vs.count > 1) {
    // Zero-allocation insertion-sorted top-8 fallback (eliminates 10k temporary arrays + Array.sort!)
    const fx = c.x[selI], fy = c.y[selI], fz = c.z[selI] || 0, fc = c.c[selI];
    const need = 8 - out.length;
    const bestD = [Infinity, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity];
    const bestI = [-1, -1, -1, -1, -1, -1, -1, -1];
    let filled = 0;
    let worstD = Infinity;
    const cx = c.x, cy = c.y, cz = c.z, cc = c.c;
    const n = vs.count;
    for (let i = 0; i < n; i += 1) {
      if (seen.has(i) || (mask && !mask[i])) continue;
      const dx = cx[i] - fx, dy = cy[i] - fy, dz = (cz[i] || 0) - fz;
      const d = dx * dx + dy * dy + dz * dz + (cc[i] === fc ? 0 : 0.35);
      if (filled >= need && d >= worstD) continue;
      let pos = filled < need ? filled : need - 1;
      while (pos > 0 && d < bestD[pos - 1]) {
        bestD[pos] = bestD[pos - 1];
        bestI[pos] = bestI[pos - 1];
        pos -= 1;
      }
      bestD[pos] = d;
      bestI[pos] = i;
      if (filled < need) filled += 1;
      worstD = bestD[filled - 1];
    }
    for (let i = 0; i < filled && out.length < 8; i += 1) {
      if (bestI[i] >= 0) add(bestI[i]);
    }
  }
  return out;
}

/**
 * 3-Tier Zoom-Adaptive Instanced Analytic Bezier Silk-Curve Topology for Vector 3D:
 * - Tier 1 (Macro): 60–120 inter-galaxy silk bridges (up to 3 strands/pair, 0.55–1.15px half-width, T=36)
 * - Tier 2 (Galaxy Proximity Zoom): 500–1,200 whisper-fine intra-galaxy filaments (0.35–0.65px, alpha 0.08–0.18, T=20)
 * - Tier 3 (Hover/Selection/Probe): full 1-hop & 2-hop ignited semantic pathways (T=48, golden HDR pulse!)
 */
export function buildVectorSilkEdges3D(vs, mask, frameInfo, opts, helpers) {
  const { isL, eco, isCr, isFoc, bri, dim, hCl, selI, hovI, nbrs, hopDepth, hop2Pairs, colorway } = opts;
  const { palCol, filCol, ptColor, rgba4, acc3 } = helpers;
  const c = vs.columns, { x: cx, y: cy, z: cz } = c;
  const cc = c.c || [];
  const idToSlot = (frameInfo && frameInfo.idToSlot) || new Map();
  const frames = (frameInfo && frameInfo.frames) || [];
  const lP = [], lC = [];
  const bridgeInst = [];
  const filamentInst = [];
  const focusInst = [];
  const majorBridges = [];
  const links = vs.knn_links || [];
  const isObsidian = !isL && colorway === "obsidian_gold";
  const isArchival = colorway === "archival_ivory";

  // Compute global center for outward bowing
  let gx = 0, gy = 0, gz = 0;
  if (frames.length) {
    for (let i = 0; i < frames.length; i += 1) { gx += frames[i].cx; gy += frames[i].cy; gz += frames[i].cz; }
    gx /= frames.length; gy /= frames.length; gz /= frames.length;
  }
  const gCenter = [gx, gy, gz];

  addRings3D(lP, lC, isL, acc3);

  const slotOf = (idx) => {
    if (!cc.length) return -1;
    const s = idToSlot.get(cc[idx]);
    return s !== undefined ? s : -1;
  };
  // Dual-track color system for light vs dark readability:
  // - crisp Dark: star-silver / cool-gold trunk; crisp Light/Ivory: high-contrast deep ink / dark ochre!
  // - ribbon: graceful source->target cluster color gradient (deepened slightly on light paper).
  const lightTrunkStart = isArchival ? [68 / 255, 58 / 255, 46 / 255] : mix3(acc3 || [0.22, 0.42, 0.64], [28 / 255, 42 / 255, 66 / 255], 0.58);
  const lightTrunkEnd = isArchival ? [96 / 255, 76 / 255, 54 / 255] : mix3(acc3 || [0.22, 0.42, 0.64], [38 / 255, 54 / 255, 82 / 255], 0.48);
  const darkTrunkStart = isObsidian ? GOLD_BULGE : [0.84, 0.91, 1.0];
  const darkTrunkEnd = isObsidian ? SILVER_ARM_INNER : [0.96, 0.85, 0.60];

  const bridgeColor = (cid, isEnd) => {
    if (isCr) {
      if (isL) return isEnd ? lightTrunkEnd : lightTrunkStart;
      return isEnd ? darkTrunkEnd : darkTrunkStart;
    }
    if (isObsidian) {
      return isEnd ? mix3(SILVER_ARM_INNER, GOLD_BULGE, 0.38) : mix3(GOLD_BULGE, SILVER_ARM_INNER, 0.22);
    }
    const base = filCol(palCol(cid), isL);
    return isL ? mix3(base, [0.14, 0.18, 0.26], 0.26) : base;
  };

  let isolatedClusterCount = 0;
  let connectedClusterCount = 0;

  if ((!isFoc || hCl !== null) && (links.length || frames.length >= 2)) {
    // 1. Collect candidate cross-cluster bridge strands AND balanced intra-galaxy filaments
    const pairMap = new Map();
    const intraByCluster = new Map();

    for (let i = 0; i < links.length; i += 1) {
      const l = links[i];
      const a = l[0], b = l[1], sim = Number(l[2]) || 0.55;
      if (a < 0 || b < 0 || a >= vs.count || b >= vs.count) continue;
      if (mask && (!mask[a] || !mask[b])) continue;
      const ca = cc.length ? cc[a] : 0;
      const cb = cc.length ? cc[b] : 0;
      if (ca !== cb) {
        const lo = ca < cb ? ca : cb, hi = ca < cb ? cb : ca;
        const key = lo + ":" + hi;
        let grp = pairMap.get(key);
        if (!grp) { grp = { ca: lo, cb: hi, cnt: 0, maxSim: 0, strands: [], synthetic: false }; pairMap.set(key, grp); }
        grp.cnt += 1;
        if (sim > grp.maxSim) grp.maxSim = sim;
        const u = ca === lo ? a : b, v = ca === lo ? b : a;
        if (grp.strands.length < 8) {
          grp.strands.push({ u, v, sim });
        } else {
          let minIdx = 0;
          for (let k = 1; k < grp.strands.length; k += 1) if (grp.strands[k].sim < grp.strands[minIdx].sim) minIdx = k;
          if (sim > grp.strands[minIdx].sim) grp.strands[minIdx] = { u, v, sim };
        }
      } else {
        let list = intraByCluster.get(ca);
        if (!list) { list = []; intraByCluster.set(ca, list); }
        const dx = cx[b] - cx[a], dy = cy[b] - cy[a], dz = (cz[b] || 0) - (cz[a] || 0);
        const span = hypot(dx, dy, dz);
        list.push({ a, b, sim, span });
      }
    }

    // 2. Guarantee EVERY visible cluster has >= 1 bridge candidate via closest-component 3D fallback
    const frameById = new Map();
    for (let i = 0; i < frames.length; i += 1) frameById.set(frames[i].id, frames[i]);
    const repByCid = new Map();
    if (cc.length && frames.length >= 2) {
      for (let i = 0; i < vs.count; i += 1) {
        if (mask && !mask[i]) continue;
        const cid = cc[i];
        const f = frameById.get(cid);
        if (!f) continue;
        const d2 = (cx[i] - f.cx) ** 2 + (cy[i] - f.cy) ** 2 + ((cz[i] || 0) - f.cz) ** 2;
        const prev = repByCid.get(cid);
        if (!prev || d2 < prev.d2) repByCid.set(cid, { idx: i, d2, cnt: (prev ? prev.cnt : 0) + 1 });
        else prev.cnt += 1;
      }
    }
    const visClusterIds = [...repByCid.keys()];
    if (visClusterIds.length >= 2) {
      const uf = new Map(visClusterIds.map((id) => [id, id]));
      const findRoot = (x) => {
        let r = x;
        while (uf.get(r) !== r) r = uf.get(r);
        let cur = x;
        while (uf.get(cur) !== r) { const nx = uf.get(cur); uf.set(cur, r); cur = nx; }
        return r;
      };
      for (const grp of pairMap.values()) {
        if (uf.has(grp.ca) && uf.has(grp.cb)) {
          const ra = findRoot(grp.ca), rb = findRoot(grp.cb);
          if (ra !== rb) uf.set(ra, rb);
        }
      }
      const countComps = () => {
        const s = new Set();
        for (let i = 0; i < visClusterIds.length; i += 1) s.add(findRoot(visClusterIds[i]));
        return s.size;
      };
      while (countComps() > 1) {
        let bestPair = null, bestDist = Infinity;
        for (let i = 0; i < visClusterIds.length; i += 1) {
          const ca = visClusterIds[i], ra = findRoot(ca), fa = frameById.get(ca);
          for (let j = i + 1; j < visClusterIds.length; j += 1) {
            const cb = visClusterIds[j];
            if (ra === findRoot(cb)) continue;
            const fb = frameById.get(cb);
            const d = hypot(fa.cx - fb.cx, fa.cy - fb.cy, fa.cz - fb.cz);
            if (d < bestDist) { bestDist = d; bestPair = [ca, cb]; }
          }
        }
        if (!bestPair) break;
        const lo = min(bestPair[0], bestPair[1]), hi = max(bestPair[0], bestPair[1]);
        const key = lo + ":" + hi;
        if (!pairMap.has(key)) {
          pairMap.set(key, {
            ca: lo, cb: hi, cnt: 1, maxSim: 0.24, synthetic: true,
            strands: [{ u: repByCid.get(lo).idx, v: repByCid.get(hi).idx, sim: 0.24 }],
          });
        }
        uf.set(findRoot(lo), findRoot(hi));
      }
    }

    // Tier 1: Orthogonal Dual-Mode Bridges:
    // - ribbon (主题连线): MST + Top 24 single-strand sweeping arcs (bowF=0.24)
    // - crisp  (完整骨架): MST + Top 64 dual-strand architectural trunks (bowF=0.06)
    const pairs = [...pairMap.values()].sort(
      (u, v) => (v.maxSim * 0.72 + log2(1 + v.cnt) * 0.14) - (u.maxSim * 0.72 + log2(1 + u.cnt) * 0.14)
    );
    const maxStrandsPerPair = isCr ? 2 : 1;
    const preparedPairs = [];
    for (let pi = 0; pi < pairs.length; pi += 1) {
      const pr = pairs[pi];
      const hitB = hCl !== null && (pr.ca === hCl || pr.cb === hCl);
      if (isFoc && !hitB) continue;
      pr.strands.sort((u, v) => v.sim - u.sim);
      const chosenStrands = [];
      const usedEndpoints = new Set();
      const capS = pr.synthetic ? 1 : maxStrandsPerPair;
      for (let si = 0; si < pr.strands.length && chosenStrands.length < capS; si += 1) {
        const st = pr.strands[si];
        if (chosenStrands.length > 0 && (usedEndpoints.has(st.u) || usedEndpoints.has(st.v)) && pr.strands.length - si > capS - chosenStrands.length) {
          continue;
        }
        chosenStrands.push(st);
        usedEndpoints.add(st.u);
        usedEndpoints.add(st.v);
      }
      if (chosenStrands.length) preparedPairs.push({ pr, hitB, strands: chosenStrands, rankIdx: preparedPairs.length });
    }

    // Pass 1: Kruskal MST across all visible clusters (guarantees 0 disconnected clusters!)
    const mstPicked = [];
    const mstPrimaryKeys = new Set();
    const ufMst = new Map(visClusterIds.map((id) => [id, id]));
    const findMst = (x) => {
      if (!ufMst.has(x)) ufMst.set(x, x);
      let r = x;
      while (ufMst.get(r) !== r) r = ufMst.get(r);
      return r;
    };
    for (let i = 0; i < preparedPairs.length; i += 1) {
      const item = preparedPairs[i];
      const ra = findMst(item.pr.ca), rb = findMst(item.pr.cb);
      if (ra !== rb) {
        ufMst.set(ra, rb);
        mstPicked.push({ item, si: 0, st: item.strands[0] });
        mstPrimaryKeys.add(item.pr.ca + ":" + item.pr.cb);
      }
    }

    // Pass 2: Mode-differentiated bridge budget (ribbon <= 34 single arcs, crisp <= 64 trunks)
    const maxBridges = max(mstPicked.length, isCr ? (eco ? 44 : 64) : (eco ? 22 : min(34, mstPicked.length + 24)));
    const finalBridgeEntries = mstPicked.slice();
    for (let si = 0; si < maxStrandsPerPair && finalBridgeEntries.length < maxBridges; si += 1) {
      for (let i = 0; i < preparedPairs.length && finalBridgeEntries.length < maxBridges; i += 1) {
        const item = preparedPairs[i];
        if (si >= item.strands.length) continue;
        const pk = item.pr.ca + ":" + item.pr.cb;
        if (si === 0 && mstPrimaryKeys.has(pk)) continue;
        finalBridgeEntries.push({ item, si, st: item.strands[si] });
      }
    }

    const connectedSet = new Set();
    let emittedBridges = 0;
    const bridgeBow = isCr ? 0.06 : 0.24;
    for (let bi = 0; bi < finalBridgeEntries.length; bi += 1) {
      const { item, si, st } = finalBridgeEntries[bi];
      const { pr, hitB, rankIdx } = item;
      const pairWeight = pr.synthetic
        ? 0.24
        : clamp(1 - (rankIdx / max(1, min(preparedPairs.length, 40))) * 0.68, 0.24, 1.0);
      const c1 = bridgeColor(pr.ca, false);
      const c2 = bridgeColor(pr.cb, true);
      const p0 = [cx[st.u], cy[st.u], cz[st.u] || 0];
      const p1 = [cx[st.v], cy[st.v], cz[st.v] || 0];
      const strandOff = si === 0 ? 0 : (si === 1 ? 0.72 : -0.72);
      const ctrl = computeBezierControl3D(p0, p1, bridgeBow + si * 0.015, strandOff, gCenter);
      const strandDecay = si === 0 ? 1.0 : 0.74;
      // Calibrated dual-mode alpha & half-width (crisp in both Dark & Light/Ivory themes):
      let baseAlpha, maxAlpha, hw;
      if (isCr) {
        baseAlpha = isL
          ? (0.38 + pairWeight * 0.18) * strandDecay
          : (0.52 + pairWeight * 0.22) * strandDecay;
        maxAlpha = isL ? 0.56 : 0.76;
        hw = isL
          ? clamp((0.68 + pairWeight * 0.32) * (si === 0 ? 1.0 : 0.82), 0.58, 1.00)
          : clamp((0.85 + pairWeight * 0.40) * (si === 0 ? 1.0 : 0.84), 0.72, 1.25);
      } else {
        baseAlpha = isL
          ? (0.19 + pairWeight * 0.10) * strandDecay
          : (0.21 + pairWeight * 0.11) * strandDecay;
        maxAlpha = isL ? 0.34 : 0.38;
        hw = isL
          ? clamp(0.52 + pairWeight * 0.30, 0.52, 0.82)
          : clamp(0.60 + pairWeight * 0.35, 0.60, 0.95);
      }
      const alB = hitB
        ? clamp((isL ? 0.62 : 0.72) * strandDecay, 0.28, 0.78)
        : clamp(baseAlpha * bri * (dim ? 0.18 : 1.0), 0.04, maxAlpha);
      if (hitB) hw = clamp(hw * 1.12, 0.62, isL ? 1.08 : 1.32);
      const pulseSeed = !eco && (hitB || (si === 0 && emittedBridges < 8 && !dim)) ? (((emittedBridges * 0.318309) % 1) + 1) % 1 : -1.0;
      pushSilkInstance(bridgeInst, p0, ctrl, p1, rgba4(c1, alB), rgba4(c2, alB), hw, pulseSeed, slotOf(st.u), slotOf(st.v));
      if (si === 0 && majorBridges.length < 20) {
        majorBridges.push({ p0, ctrl, p1, cA: c1, cB: c2, weight: pairWeight });
      }
      connectedSet.add(pr.ca);
      connectedSet.add(pr.cb);
      emittedBridges += 1;
    }
    connectedClusterCount = connectedSet.size;
    isolatedClusterCount = visClusterIds.length >= 2
      ? visClusterIds.filter((cid) => !connectedSet.has(cid)).length
      : 0;

    // Tier 2: Intra-Galaxy Constellation Skeleton
    // - crisp: ALWAYS visible at panorama (baseFilFloor=0.92), <= 1,350 dark / <= 1,150 light
    // - ribbon: 0 visibility at panorama (baseFilFloor=0.0 in uniform), gentle reveal only at close zoom < 1.15 or hover
    const totalFilBudget = eco
      ? (isCr ? 420 : 320)
      : (isCr ? (isL ? 1150 : 1350) : 640);
    const nClusters = max(1, intraByCluster.size);
    const basePerCl = max(24, Math.floor(totalFilBudget / nClusters));
    let emittedFil = 0;

    for (const [cid, list] of intraByCluster.entries()) {
      if (emittedFil >= totalFilBudget) break;
      const slot = idToSlot.get(cid);
      const frame = slot !== undefined ? frames[slot] : null;
      const diskR = frame ? frame.diskRadius : 0.22;
      const idealLo = diskR * 0.14;
      const idealHi = diskR * 1.15;

      for (let k = 0; k < list.length; k += 1) {
        const it = list[k];
        const spanScore = it.span < idealLo
          ? (it.span / max(1e-4, idealLo)) * 0.55
          : it.span > idealHi
            ? max(0.15, 1.0 - (it.span - idealHi) / max(0.05, diskR))
            : 1.0;
        it.score = it.sim * 0.68 + spanScore * 0.32;
      }
      list.sort((u, v) => v.score - u.score);

      const clCap = min(list.length, max(basePerCl, Math.round(totalFilBudget * 0.24)), totalFilBudget - emittedFil);
      const deg = new Map();
      const hitC = hCl !== null && cid === hCl;
      const filRgb = isL
        ? mix3(palCol(cid), [0.12, 0.16, 0.24], 0.32)
        : (isObsidian ? mix3(SILVER_ARM_INNER, GOLD_BULGE, 0.38) : filCol(palCol(cid), false));
      const clSlot = slot !== undefined ? slot : -1;
      const clCen = frame ? [frame.cx, frame.cy, frame.cz] : gCenter;
      const filBow = isCr ? 0.05 : 0.14;
      let pickedCl = 0;

      for (let k = 0; k < list.length && pickedCl < clCap; k += 1) {
        const it = list[k];
        const da = deg.get(it.a) || 0, db = deg.get(it.b) || 0;
        if (da >= 4 || db >= 4) continue;
        deg.set(it.a, da + 1);
        deg.set(it.b, db + 1);
        const p0 = [cx[it.a], cy[it.a], cz[it.a] || 0];
        const p1 = [cx[it.b], cy[it.b], cz[it.b] || 0];
        const ctrl = computeBezierControl3D(p0, p1, filBow, 0, clCen);
        const simNorm = clamp((it.sim - 0.35) / 0.65, 0, 1);
        let alF, hw;
        if (isCr) {
          alF = hitC
            ? clamp((isL ? 0.24 : 0.38) + simNorm * 0.12, 0.18, isL ? 0.36 : 0.52)
            : clamp(((isL ? 0.18 : 0.24) + simNorm * (isL ? 0.10 : 0.16)) * min(1.35, bri) * (dim ? 0.22 : 1.0), 0.05, isL ? 0.30 : 0.44);
          hw = isL ? clamp(0.32 + simNorm * 0.16, 0.32, 0.48) : clamp(0.38 + simNorm * 0.20, 0.38, 0.58);
        } else {
          alF = hitC
            ? clamp((isL ? 0.16 : 0.20) + simNorm * 0.08, 0.12, 0.28)
            : clamp(((isL ? 0.11 : 0.14) + simNorm * 0.06) * min(1.35, bri) * (dim ? 0.22 : 1.0), 0.04, 0.22);
          hw = isL ? clamp(0.30 + simNorm * 0.14, 0.30, 0.44) : clamp(0.32 + simNorm * 0.18, 0.32, 0.50);
        }
        pushSilkInstance(filamentInst, p0, ctrl, p1, rgba4(filRgb, alF), rgba4(filRgb, alF), hw, -1.0, clSlot, clSlot);
        pickedCl += 1;
        emittedFil += 1;
      }
    }
  }

  // Tier 3: Closed-Endpoint Constellation Ignition (Invariant I2: NEVER emit edges to unlit dark nodes!)
  const activeIdx = selI >= 0 ? selI : (hovI >= 0 ? hovI : -1);
  if (activeIdx >= 0) {
    const hop1 = (selI >= 0 && isA(nbrs) && nbrs.length) ? nbrs : resolveNbrs3D(vs, mask, activeIdx, null).slice(0, 8);
    const f3 = [cx[activeIdx], cy[activeIdx], cz[activeIdx] || 0];
    const slot0 = slotOf(activeIdx);
    const cFocus = isObsidian ? GOLD_CORE_HOT : (isL ? mix3(ptColor(vs, activeIdx), [0.14, 0.18, 0.26], 0.25) : filCol(ptColor(vs, activeIdx), false));

    for (let i = 0; i < hop1.length; i += 1) {
      const nb = hop1[i];
      const p1 = [cx[nb], cy[nb], cz[nb] || 0];
      const ctrl = computeBezierControl3D(f3, p1, 0.16, 0, gCenter);
      const cT = isObsidian ? GOLD_BULGE : (isL ? mix3(ptColor(vs, nb), [0.14, 0.18, 0.26], 0.22) : filCol(ptColor(vs, nb), false));
      const al1 = clamp((0.90 - i * 0.045) * min(1.2, bri), 0.54, 0.96);
      const hw1 = clamp(1.22 - i * 0.05, 0.78, 1.32);
      pushSilkInstance(focusInst, f3, ctrl, p1, rgba4(cFocus, al1), rgba4(cT, al1 * 0.88), hw1, !eco ? ((i * 0.23) % 1) : -1.0, slot0, slotOf(nb));
    }

    // 2-hop pathways ONLY when hopDepth >= 2 AND endpoints are simultaneously lit in hop2Set!
    const effHopDepth = hopDepth || 1;
    if (effHopDepth >= 2 && links.length && hop1.length) {
      const pairs2 = isA(hop2Pairs)
        ? hop2Pairs
        : collectVectorHop2Nodes3D(vs, mask, activeIdx, hop1, effHopDepth, eco ? 8 : 12).hop2Pairs;
      for (let h = 0; h < pairs2.length; h += 1) {
        const [mid, dst] = pairs2[h];
        const pM = [cx[mid], cy[mid], cz[mid] || 0];
        const pD = [cx[dst], cy[dst], cz[dst] || 0];
        const ctrl = computeBezierControl3D(pM, pD, 0.14, 0, gCenter);
        const c2A = isObsidian ? GOLD_BULGE : filCol(ptColor(vs, mid), isL);
        const c2B = isObsidian ? SILVER_ARM_INNER : filCol(ptColor(vs, dst), isL);
        pushSilkInstance(focusInst, pM, ctrl, pD, rgba4(c2A, 0.54), rgba4(c2B, 0.44), 0.66, !eco && h < 8 ? ((h * 0.17 + 0.4) % 1) : -1.0, slotOf(mid), slotOf(dst));
      }
    }
  }

  return {
    lP,
    lC,
    bridgeInst,
    filamentInst,
    focusInst,
    majorBridges,
    bridgeCount: (bridgeInst.length / SILK_INSTANCE_STRIDE) | 0,
    filamentCount: (filamentInst.length / SILK_INSTANCE_STRIDE) | 0,
    focusCount: (focusInst.length / SILK_INSTANCE_STRIDE) | 0,
    connectedClusterCount,
    isolatedClusterCount,
  };
}

/**
 * Lightweight hover-only 1-hop focus pathway builder (Invariant I2: 0 unlit 2-hop dark lines!).
 */
export function buildVectorHoverFocus3D(vs, mask, frameInfo, opts, helpers) {
  const { isL, eco, bri, hovI, colorway } = opts;
  const { filCol, ptColor, rgba4 } = helpers;
  const focusInst = [];
  if (!vs || !vs.columns || hovI < 0 || hovI >= vs.count) return focusInst;
  const c = vs.columns, { x: cx, y: cy, z: cz } = c, cc = c.c || [];
  const idToSlot = (frameInfo && frameInfo.idToSlot) || new Map();
  const frames = (frameInfo && frameInfo.frames) || [];
  const isObsidian = !isL && colorway === "obsidian_gold";
  let gx = 0, gy = 0, gz = 0;
  if (frames.length) {
    for (let i = 0; i < frames.length; i += 1) { gx += frames[i].cx; gy += frames[i].cy; gz += frames[i].cz; }
    gx /= frames.length; gy /= frames.length; gz /= frames.length;
  }
  const gCenter = [gx, gy, gz];
  const slotOf = (idx) => (cc.length ? (idToSlot.get(cc[idx]) ?? -1) : -1);
  const hop1 = resolveNbrs3D(vs, mask, hovI, null).slice(0, 8);
  const f3 = [cx[hovI], cy[hovI], cz[hovI] || 0];
  const slot0 = slotOf(hovI);
  const cFocus = isObsidian ? GOLD_CORE_HOT : (isL ? mix3(ptColor(vs, hovI), [0.14, 0.18, 0.26], 0.25) : filCol(ptColor(vs, hovI), false));
  for (let i = 0; i < hop1.length; i += 1) {
    const nb = hop1[i], p1 = [cx[nb], cy[nb], cz[nb] || 0];
    const ctrl = computeBezierControl3D(f3, p1, 0.16, 0, gCenter);
    const cT = isObsidian ? GOLD_BULGE : (isL ? mix3(ptColor(vs, nb), [0.14, 0.18, 0.26], 0.22) : filCol(ptColor(vs, nb), false));
    const al1 = clamp((0.88 - i * 0.05) * min(1.2, bri), 0.50, 0.96);
    pushSilkInstance(focusInst, f3, ctrl, p1, rgba4(cFocus, al1), rgba4(cT, al1 * 0.88), clamp(1.22 - i * 0.05, 0.78, 1.32), !eco ? ((i * 0.23) % 1) : -1.0, slot0, slotOf(nb));
  }
  return focusInst;
}

/**
 * Backward-compatible helper retained for existing imports.
 */
export function buildVectorEdges3D(vs, mask, opts, helpers) {
  const res = buildVectorSilkEdges3D(vs, mask, null, opts, helpers);
  return { lP: res.lP, lC: res.lC, rV: res.bridgeInst };
}

/**
 * Backward-compatible ribbon quad helper retained for existing imports.
 */
export function appendRibbonQuad3D(out, a, b, cA, cB, segs, bowF, halfWidthPx, pulseSeed) {
  const ctrl = computeBezierControl3D(a, b, bowF || 0.16, 0);
  pushSilkInstance(out, a, ctrl, b, cA, cB, halfWidthPx || 0.9, pulseSeed, -1, -1);
}

/**
 * Select & de-hairball 3D Graph edges:
 * - Sorts all candidates by strength BEFORE truncating (reading optional `is_backbone` gracefully)
 * - Caps ambient edges per super-hub (Top 12-16 strongest backbone edges)
 * - Applies inverse-degree alpha attenuation 1 / sqrt(min(degA, degB))
 * - Unfurls full Ego constellation (1-hop + 2-hop) when a node is selected or hovered!
 */
export function selectGraphEdges3D(edges, nPos, nMap, options) {
  const o = options || {};
  const selId = o.selId || "";
  const hovId = o.hovId || "";
  const activeId = selId || hovId;
  const isFocOnly = !!o.isFocusOnly;
  const isCrisp = !!o.isCrisp;
  const isEco = !!o.isEco;
  const perHubCap = isEco ? 12 : (isCrisp ? 16 : 14);
  const maxAmbient = isEco ? 240 : (isCrisp ? 680 : 480);
  const maxDust = isEco ? 140 : (isCrisp ? 520 : 280);

  const degMap = new Map();
  const focus = [];
  const focusHop2 = [];
  const hubCands = [];
  const dustCands = [];
  const hop1Ids = new Set();

  for (let i = 0; i < edges.length; i += 1) {
    const e = edges[i];
    const a = nPos.get(e.source);
    const b = nPos.get(e.target);
    if (!a || !b) continue;
    degMap.set(e.source, (degMap.get(e.source) || 0) + 1);
    degMap.set(e.target, (degMap.get(e.target) || 0) + 1);
    if (activeId) {
      if (e.source === activeId) hop1Ids.add(e.target);
      else if (e.target === activeId) hop1Ids.add(e.source);
    }
  }

  for (let i = 0; i < edges.length; i += 1) {
    const e = edges[i];
    const a = nPos.get(e.source);
    const b = nPos.get(e.target);
    if (!a || !b) continue;
    const nA = nMap.get(e.source);
    const nB = nMap.get(e.target);
    const isF = !!(activeId && (e.source === activeId || e.target === activeId));
    const isF2 = !!(activeId && !isF && (hop1Ids.has(e.source) || hop1Ids.has(e.target)));
    const wVal = max(0, Number(e.weight || 1));
    const wN = clamp(log2(1 + wVal) / 3.5, 0.2, 1.0);
    const bbBoost = e.is_backbone === true ? 1.55 : (e.is_backbone === false ? -0.25 : 0);
    const tA = (nA && nA.node_type) || "topic";
    const tB = (nB && nB.node_type) || "topic";
    const relBoost =
      (tA === "person" && tB === "person") || (tA === "bot" && tB === "person") || (tB === "bot" && tA === "person")
        ? 0.45
        : (tA === "group" || tB === "group" ? 0.20 : 0);
    const degA = max(1, degMap.get(e.source) || 0, Number(nA && nA.degree) || 0);
    const degB = max(1, degMap.get(e.target) || 0, Number(nB && nB.degree) || 0);
    const minDeg = min(degA, degB);
    const degAtten = clamp(1 / sqrt(minDeg), 0.18, 1.0);
    const rank = wN + bbBoost + relBoost + (e.relation_type === "knows" ? 0.22 : 0);

    if (isF) {
      focus.push({ e, a, b, nA, nB, wN, rank, degAtten, idx: i });
      continue;
    }
    if (isF2 && focusHop2.length < 48) {
      focusHop2.push({ e, a, b, nA, nB, wN, rank, degAtten, idx: i });
    }
    if (isFocOnly) continue;
    if (isLeafType(nA) || isLeafType(nB)) {
      dustCands.push({ e, a, b, nA, nB, wN, rank, degAtten, idx: i });
    } else {
      hubCands.push({ e, a, b, nA, nB, wN, rank, degAtten, idx: i });
    }
  }

  focus.sort((u, v) => v.rank - u.rank);
  focusHop2.sort((u, v) => v.rank - u.rank);
  hubCands.sort((u, v) => v.rank - u.rank);
  dustCands.sort((u, v) => v.rank - u.rank);

  const hubCount = new Map();
  const ambientRibbons = [];
  const pickedEdgeIdx = new Set();

  // Pass 1: Kruskal MST across communities so ZERO graph communities ever float disconnected
  const commUf = new Map();
  const findComm = (cid) => {
    if (!commUf.has(cid)) commUf.set(cid, cid);
    let r = cid;
    while (commUf.get(r) !== r) r = commUf.get(r);
    return r;
  };
  for (let i = 0; i < hubCands.length && ambientRibbons.length < maxAmbient; i += 1) {
    const c = hubCands[i];
    const cmA = c.nA && c.nA.community !== undefined ? c.nA.community : null;
    const cmB = c.nB && c.nB.community !== undefined ? c.nB.community : null;
    if (cmA === null || cmB === null || cmA === cmB) continue;
    const ra = findComm(cmA), rb = findComm(cmB);
    if (ra !== rb) {
      commUf.set(ra, rb);
      hubCount.set(c.e.source, (hubCount.get(c.e.source) || 0) + 1);
      hubCount.set(c.e.target, (hubCount.get(c.e.target) || 0) + 1);
      pickedEdgeIdx.add(c.idx);
      ambientRibbons.push(c);
    }
  }

  // Pass 2: Top secondary backbone edges strictly respecting perHubCap
  for (let i = 0; i < hubCands.length && ambientRibbons.length < maxAmbient; i += 1) {
    const c = hubCands[i];
    if (pickedEdgeIdx.has(c.idx)) continue;
    const ca = hubCount.get(c.e.source) || 0;
    const cb = hubCount.get(c.e.target) || 0;
    if (ca >= perHubCap || cb >= perHubCap) continue;
    hubCount.set(c.e.source, ca + 1);
    hubCount.set(c.e.target, cb + 1);
    ambientRibbons.push(c);
  }

  const ambientDust = [];
  const dustHubCap = max(4, Math.floor(perHubCap * 0.5));
  const dustHubCount = new Map();
  for (let i = 0; i < dustCands.length && ambientDust.length < maxDust; i += 1) {
    const c = dustCands[i];
    const ca = dustHubCount.get(c.e.source) || 0;
    const cb = dustHubCount.get(c.e.target) || 0;
    if (ca >= dustHubCap || cb >= dustHubCap) continue;
    dustHubCount.set(c.e.source, ca + 1);
    dustHubCount.set(c.e.target, cb + 1);
    ambientDust.push(c);
  }

  return { focus, focusHop2, ambientRibbons, ambientDust, degMap };
}

/**
 * Append probe ray silk curve instances (T = 48 golden HDR rays) cleanly from probe origin to hits.
 */
export function appendProbeSilkInstances3D(outFoc, probe, vs, idToSlot, acc3, pHov) {
  if (!probe || !probe.probe_point || !isA(probe.hits)) return;
  const pp = probe.probe_point;
  const p3 = [pp.x, pp.y, pp.z || 0];
  const gold = [0.96, 0.80, 0.44];
  const idToIdx = new Map();
  if (vs && vs.columns && isA(vs.columns.id)) {
    const ids = vs.columns.id;
    for (let k = 0; k < probe.hits.length; k += 1) {
      const ix = ids.indexOf(probe.hits[k].memory_id);
      if (ix >= 0) idToIdx.set(probe.hits[k].memory_id, ix);
    }
  }
  for (let i = 0; i < probe.hits.length; i += 1) {
    const h = probe.hits[i];
    const isH = !!(pHov && h.memory_id === pHov);
    const dm = pHov && !isH ? 0.34 : 1;
    const hitIdx = idToIdx.get(h.memory_id);
    const hitSlot = hitIdx !== undefined && vs.columns.c && idToSlot ? (idToSlot.get(vs.columns.c[hitIdx]) ?? -1) : -1;
    const dst = [h.x, h.y, h.z || 0];
    const ctrl = computeBezierControl3D(p3, dst, isH ? 0.17 : 0.14, 0);
    pushSilkInstance(
      outFoc, p3, ctrl, dst,
      isH ? [1, 0.96, 0.84, 0.98] : [gold[0], gold[1], gold[2], 0.90 * dm],
      isH ? [gold[0], gold[1], gold[2], 0.84] : [acc3[0], acc3[1], acc3[2], 0.42 * dm],
      isH ? 1.45 : 1.02, (i * 0.19) % 1, -1, hitSlot
    );
  }
}

/**
 * Build 3-tier instanced silk curve buffers for 3D Graph mode (backbone T=36, dust T=20, 1-hop & 2-hop focus T=48).
 */
export function buildGraphSilkEdges3D(edges, nPos, nMap, opts, helpers) {
  const { selId, hovId, isL, eco, isCr, isFoc, bri, hopDepth, litHop2Set, colorway } = opts;
  const { nodeCol, filCol, rgba4, acc3 } = helpers;
  const lP = [], lC = [], brInst = [], filInst = [], focInst = [];
  const activeId = selId || hovId;
  const dimF = activeId ? 0.14 : 1.0;
  const isArchival = colorway === "archival_ivory";
  const dustC = isL ? mix3(nodeCol("memory"), [0.12, 0.16, 0.24], 0.30) : filCol(nodeCol("memory"), false);
  const lightTrunk = isArchival ? [68 / 255, 58 / 255, 46 / 255] : mix3(acc3 || [0.22, 0.42, 0.64], [28 / 255, 42 / 255, 66 / 255], 0.58);

  addRings3D(lP, lC, isL, acc3);
  const picked = selectGraphEdges3D(edges, nPos, nMap, { selId, hovId, isFocusOnly: isFoc, isCrisp: isCr, isEco: eco });

  const addCurve = (arr, a, b, cA, cB, bowF, hw, seed) => {
    pushSilkInstance(arr, a, computeBezierControl3D(a, b, bowF, 0), b, cA, cB, hw, seed, -1, -1);
  };
  const maxFocusRib = min(picked.focus.length, eco ? 20 : 48);
  for (let i = 0; i < maxFocusRib; i += 1) {
    const it = picked.focus[i];
    const cA = filCol(nodeCol((it.nA && it.nA.node_type) || "topic"), isL);
    const cB = filCol(nodeCol((it.nB && it.nB.node_type) || "topic"), isL);
    addCurve(focInst, it.a, it.b, rgba4(cA, clamp((0.88 - i * 0.014) * min(1.25, bri), 0.48, 0.94)), rgba4(cB, clamp((0.80 - i * 0.012) * min(1.25, bri), 0.42, 0.90)), 0.15, clamp(1.24 - i * 0.014, 0.72, 1.32), !eco && i < 20 ? ((i * 0.23) % 1) : -1);
  }
  // Invariant I2: 2-hop graph focus edges ONLY when hopDepth >= 2 AND both endpoints are lit!
  if ((hopDepth || 1) >= 2) {
    const maxHop2 = min(picked.focusHop2.length, eco ? 10 : 16);
    for (let i = 0; i < maxHop2; i += 1) {
      const it = picked.focusHop2[i];
      if (litHop2Set && (!litHop2Set.has(it.e.source) && !litHop2Set.has(it.e.target))) continue;
      const cA = filCol(nodeCol((it.nA && it.nA.node_type) || "topic"), isL);
      const cB = filCol(nodeCol((it.nB && it.nB.node_type) || "topic"), isL);
      addCurve(focInst, it.a, it.b, rgba4(cA, 0.48), rgba4(cB, 0.40), 0.13, 0.60, !eco && i < 8 ? ((i * 0.31) % 1) : -1);
    }
  }
  const graphBow = isCr ? 0.06 : 0.22;
  for (let i = 0; i < picked.ambientRibbons.length; i += 1) {
    const it = picked.ambientRibbons[i];
    const cA = isCr && isL ? lightTrunk : filCol(nodeCol((it.nA && it.nA.node_type) || "topic"), isL);
    const cB = isCr && isL ? lightTrunk : filCol(nodeCol((it.nB && it.nB.node_type) || "topic"), isL);
    const baseAl = isCr
      ? (isL ? 0.26 + it.wN * 0.16 : 0.34 + it.wN * 0.22)
      : (isL ? 0.16 + it.wN * 0.12 : 0.18 + it.wN * 0.14);
    const alH = clamp(baseAl * max(0.50, it.degAtten * 1.25) * bri * dimF, 0.05, isCr ? (isL ? 0.46 : 0.62) : (isL ? 0.30 : 0.36));
    const hw = isCr
      ? clamp((isL ? 0.62 + it.wN * 0.34 : 0.78 + it.wN * 0.38) * max(0.82, it.degAtten * 1.08), 0.56, isL ? 0.98 : 1.18)
      : clamp((isL ? 0.48 + it.wN * 0.28 : 0.54 + it.wN * 0.30) * max(0.82, it.degAtten * 1.08), 0.46, isL ? 0.80 : 0.88);
    addCurve(brInst, it.a, it.b, rgba4(cA, alH), rgba4(cB, alH), graphBow, hw, !eco && !activeId && i < 8 ? ((i * 0.371) % 1) : -1);
  }
  // Nearest-community fallback for any graph community lacking cross-community bridges
  if (!isFoc && nMap.size >= 2) {
    const commHub = new Map();
    for (const [id, nd] of nMap.entries()) {
      const cid = nd && nd.community;
      if (cid === undefined) continue;
      const prev = commHub.get(cid);
      const score = (Number(nd.degree) || 0) + (isLeafType(nd) ? -10 : 10);
      if (!prev || score > prev.score) commHub.set(cid, { id, nd, pos: nPos.get(id), score });
    }
    const cIds = [...commHub.keys()];
    if (cIds.length >= 2) {
      const uf = new Map(cIds.map((c) => [c, c]));
      const fR = (x) => { let r = x; while (uf.get(r) !== r) r = uf.get(r); return r; };
      for (let i = 0; i < picked.ambientRibbons.length; i += 1) {
        const it = picked.ambientRibbons[i];
        const ca = it.nA && it.nA.community, cb = it.nB && it.nB.community;
        if (uf.has(ca) && uf.has(cb) && fR(ca) !== fR(cb)) uf.set(fR(ca), fR(cb));
      }
      const nComps = () => new Set(cIds.map(fR)).size;
      while (nComps() > 1) {
        let best = null, bestD = Infinity;
        for (let i = 0; i < cIds.length; i += 1) {
          const ha = commHub.get(cIds[i]), ra = fR(cIds[i]);
          for (let j = i + 1; j < cIds.length; j += 1) {
            if (ra === fR(cIds[j])) continue;
            const hb = commHub.get(cIds[j]);
            const d = hypot(ha.pos[0] - hb.pos[0], ha.pos[1] - hb.pos[1], ha.pos[2] - hb.pos[2]);
            if (d < bestD) { bestD = d; best = [cIds[i], cIds[j]]; }
          }
        }
        if (!best) break;
        const ha = commHub.get(best[0]), hb = commHub.get(best[1]);
        const cA = filCol(nodeCol((ha.nd && ha.nd.node_type) || "topic"), isL);
        const cB = filCol(nodeCol((hb.nd && hb.nd.node_type) || "topic"), isL);
        const alFb = clamp((isCr ? (isL ? 0.24 : 0.30) : (isL ? 0.16 : 0.18)) * bri * dimF, 0.05, 0.34);
        addCurve(brInst, ha.pos, hb.pos, rgba4(cA, alFb), rgba4(cB, alFb), graphBow, isCr ? 0.68 : 0.54, -1);
        uf.set(fR(best[0]), fR(best[1]));
      }
    }
  }
  if (isCr) {
    for (let i = 0; i < picked.ambientDust.length; i += 1) {
      const it = picked.ambientDust[i];
      const c4 = rgba4(dustC, clamp((isL ? 0.14 : 0.19) * it.degAtten * 1.25 * bri * dimF, 0.05, isL ? 0.22 : 0.30));
      addCurve(filInst, it.a, it.b, c4, c4, 0.06, isL ? 0.38 : 0.44, -1);
    }
  }
  return { lP, lC, brInst, filInst, focInst };
}

/**
 * Serene idle drift (shared by 语义分布 3D AND 关系图谱 3D).
 * All speeds are rad per REAL elapsed second (dt clamped <= 0.05 s), so 60/120/144/165 Hz displays drift at the same pace.
 *   - Camera yaw orbit: 0.0075 rad/s (~0.43 deg/s, ~14 min per revolution; was 0.013 rad/s, vector mode only).
 *   - Galaxy swirl: layout spin_speed x 0.3, clamped to [0.005, 0.02] rad/s (was raw 0.022-0.078, clamp up to 0.14).
 *   - Resume after drag / glide / hover / selection / fly / pause: normalized exponential ramp (tau 0.45 s) reaching exactly 1 at 1.5 s
 *     (first 60Hz frame ~4% speed: never jerks, never a dead frozen plateau).
 * Pitch is never touched (no nausea-inducing bobbing).
 */
export const DRIFT_YAW_RAD_S = 0.0075;
export const DRIFT_SPIN_SCALE = 0.3;
export const DRIFT_SPIN_MIN = 0.005;
export const DRIFT_SPIN_MAX = 0.02;
export const DRIFT_EASE_S = 1.5;
export const DRIFT_EASE_TAU = 0.45;
export const DRIFT_DT_MAX = 0.05;
const DRIFT_EASE_NORM = 1 - exp(-DRIFT_EASE_S / DRIFT_EASE_TAU);
export const driftEase3D = (sec) => { const t = isFin(sec) ? clamp(sec, 0, DRIFT_EASE_S) : 0; return t >= DRIFT_EASE_S ? 1 : (1 - exp(-t / DRIFT_EASE_TAU)) / DRIFT_EASE_NORM; };
export const serenSpinSpeed3D = (raw) => clamp((isFin(raw) ? raw : 0) * DRIFT_SPIN_SCALE, DRIFT_SPIN_MIN, DRIFT_SPIN_MAX);

/**
 * Advance idle drift by dt seconds. Mode-agnostic: works for S.mode "vector" and "graph" alike.
 * Updates S.driftT/S.driftGain (camera) and S.spinT/S.spinGain (galaxy swirl). Returns the yaw delta applied.
 */
export function stepIdleDrift3D(S, dt) {
  const d = isFin(dt) ? clamp(dt, 0, DRIFT_DT_MAX) : 0;
  const live = !!S.mot && !S.redM;
  const glide = abs(S.velYaw || 0) + abs(S.velPitch || 0) > 1e-4;
  const camOk = live && !S.drag && !S.fly && !S.hoveringHit && !S.sel && !glide;
  S.driftT = camOk ? min(DRIFT_EASE_S, (S.driftT || 0) + d) : 0;
  S.spinT = live ? min(DRIFT_EASE_S, (S.spinT || 0) + d) : 0;
  S.driftGain = driftEase3D(S.driftT);
  S.spinGain = driftEase3D(S.spinT);
  if (!camOk || d <= 0) return 0;
  const dy = d * DRIFT_YAW_RAD_S * S.driftGain;
  S.yaw += dy; S.tYaw += dy;
  return dy;
}

/**
 * Update per-galaxy uniform buffers (differential spin phase, proximity filament cross-fade, unrelated galaxy dim).
 * Zero per-frame VBO upload!
 */
export function updateClusterUniformBuffers3D(S, dt) {
  const frames = S.clFrames;
  const isL = !!(S.tokens && S.tokens.isLight) || S.starColorway === "archival_ivory";
  const hasFocus = !!(S.sel || S.hCl !== null || S.hovIdx >= 0 || (S.probe && S.probe.hits && S.probe.hits.length));
  let activeSlot = -1;
  if (S.hCl !== null && S.clIdToSlot.has(S.hCl)) activeSlot = S.clIdToSlot.get(S.hCl);
  else if (S.focusClusterSlot >= 0) activeSlot = S.focusClusterSlot;
  else if (S.hovIdx >= 0 && S.vData && S.vData.columns && S.vData.columns.c) {
    const hs = S.clIdToSlot.get(S.vData.columns.c[S.hovIdx]);
    if (hs !== undefined) activeSlot = hs;
  }
  S.frozenSlot = activeSlot;

  const isCr = S.eSty === "crisp";
  const isFoc = S.eSty === "focus" || S.eDen === "focus";
  // In ribbon mode: strictly 0 intra-cluster clutter at panorama (S.dist >= 1.15); soft reveal only when zoomed inside!
  // In crisp  mode: panorama ALWAYS renders crisp intra-cluster bone skeleton (baseFilFloor = 0.92)!
  const zoomFactor = isCr
    ? clamp((2.45 - S.dist) / 1.0, 0, 1)
    : clamp((1.15 - S.dist) / 0.55, 0, 1);

  let phaseHash = 0;
  for (let i = 0; i < 64; i += 1) {
    const off = i * 4;
    if (i >= frames.length) {
      S.clCenterBuf[off] = S.clCenterBuf[off + 1] = S.clCenterBuf[off + 2] = S.clCenterBuf[off + 3] = 0;
      S.clNormalBuf[off] = 0; S.clNormalBuf[off + 1] = 1; S.clNormalBuf[off + 2] = 0; S.clNormalBuf[off + 3] = 1;
      continue;
    }
    const f = frames[i];
    if (S.mot && !S.redM && dt > 0 && S.mode === "vector" && frames.length > 0 && i !== activeSlot) {
      S.clPhases[i] = (S.clPhases[i] + min(dt, DRIFT_DT_MAX) * f.spinSpeed * f.spinDir * (isFin(S.spinGain) ? S.spinGain : 1)) % (PI * 2);
    }
    phaseHash += S.clPhases[i] * (1 + i * 0.37);
    const dTgt = hypot(S.tgt[0] - f.cx, S.tgt[1] - f.cy, S.tgt[2] - f.cz);
    const dEye = hypot(S.eye[0] - f.cx, S.eye[1] - f.cy, S.eye[2] - f.cz);
    const proxTgt = clamp(1 - (dTgt - f.diskRadius * 0.9) / max(0.35, f.diskRadius * 2.4), 0, 1);
    const proxEye = clamp(1 - (dEye - f.diskRadius * 1.4) / max(0.65, f.diskRadius * 3.8), 0, 1);
    const baseFilFloor = isCr ? 0.92 : 0.0;
    let filAlpha = isFoc ? 0.0 : max(baseFilFloor, zoomFactor * max(proxTgt, proxEye * 0.85));
    if (S.hCl !== null && i === activeSlot && !isFoc) filAlpha = max(filAlpha, 0.85);

    let clDim = 1.0;
    if (hasFocus && activeSlot >= 0 && i !== activeSlot) clDim = isL ? 0.24 : 0.18;
    else if (hasFocus && activeSlot < 0 && S.probe) clDim = isL ? 0.28 : 0.24;

    S.clCenterBuf[off] = f.cx; S.clCenterBuf[off + 1] = f.cy; S.clCenterBuf[off + 2] = f.cz; S.clCenterBuf[off + 3] = filAlpha;
    S.clNormalBuf[off] = f.n[0]; S.clNormalBuf[off + 1] = f.n[1]; S.clNormalBuf[off + 2] = f.n[2]; S.clNormalBuf[off + 3] = clDim;
  }
  S.phaseHash = phaseHash;
}

/**
 * Pack all vector-mode GPU buffers (stars, whisper core haze / light watercolor nebula,
 * 3-tier instanced Bezier silk curves, probe rays, and GPU procedural spiral star-dust).
 * Caches cluster frames & cleaned display labels per dataset so selection never re-runs PCA or 10k regexes!
 */
export function buildVectorScene3D(S, helpers) {
  const vs = S.vData;
  const { palCol, filCol, ptColor, rgba4, cleanDisplayLabel } = helpers;
  if (!vs || !vs.count) return null;

  const frameInfo = getCachedClusterFrames3D(vs);
  const cleanedLabels = getCachedCleanLabels3D(vs, cleanDisplayLabel);
  const c = vs.columns, { x: cx, y: cy, z: cz, w: cw, d: cd, id: cid } = c, mask = S.vMask, n = vs.count;
  const pos = [], col = [], sz = [], al = [], kd = [], tm = [], slotArr = [], meta = [];
  const hasSel = !!(S.sel && S.sel.kind === "memory"), selId = hasSel ? S.sel.id : "";
  let selI = hasSel && isFin(S.sel.index) ? S.sel.index : -1;
  if (hasSel && (selI < 0 || selI >= n || cid[selI] !== selId)) selI = cid.indexOf(selId);
  let focusX = NaN, focusY = NaN, focusZ = NaN, focusSlot = -1;
  if (selI >= 0) {
    focusX = cx[selI]; focusY = cy[selI]; focusZ = cz[selI] || 0;
    focusSlot = c.c ? (frameInfo.idToSlot.get(c.c[selI]) ?? -1) : -1;
  }
  const hopDepth = (S.sel && Number(S.sel.hopDepth)) || S.hopDepth || 1;
  const nbrs = selI >= 0 ? resolveNbrs3D(vs, mask, selI, S.sel.neighbors).slice(0, 8) : [], nbrSet = new Set(nbrs);
  const hop2Info = selI >= 0 ? collectVectorHop2Nodes3D(vs, mask, selI, nbrs, hopDepth, S.tier === "eco" ? 8 : 12) : { hop2List: [], hop2Set: new Set(), hop2Pairs: [] };
  const hop2Set = hop2Info.hop2Set;
  const pSet = S.probe ? S.probe.hitSet : null, hCl = S.hCl !== null && isFin(S.hCl) ? S.hCl : null;
  const isL = !!S.tokens.isLight || S.starColorway === "archival_ivory";
  const isObsv = !isL && S.starColorway === "observatory";
  const isSpec = !isL && S.starColorway === "spectrum";
  const dim = !!(selI >= 0 || (pSet && pSet.size) || hCl !== null), gold = isObsv ? [0.97, 0.88, 0.62] : [1.0, 0.94, 0.78], pHov = S.pHov;
  const densityFade = n > 3000 ? clamp(1.0 - log2(n / 3000) * 0.14, 0.62, 1.0) : 1.0;
  const baseA = n > 3000
    ? (isL ? 0.52 : (isObsv ? clamp(0.78 * densityFade, 0.66, 0.78) : clamp(0.36 * densityFade, 0.26, 0.36)))
    : (isL ? 0.62 : (isObsv ? 0.84 : 0.48));
  const heroes = [], clVis = new Map();
  const minTs = (vs.timeline && vs.timeline.min_ts) || 0, maxTs = (vs.timeline && vs.timeline.max_ts) || 0, spanTs = maxTs > minTs ? (maxTs - minTs) : 0;

  // Compact per-emitted-vertex base cache for <1.5ms fast incremental selection updates
  const origIdx = [];
  const baseCol = [];
  const baseSz = [];
  const baseAl = [];
  const baseKd = [];
  const basePri = [];

  const emit = (i, isPin, isSel, isNbr, isNbr2, isPH, isPHov, isMag) => {
    const mid = cid[i], hi = isSel || isPHov, foc = hi || isPH, star = isPin || isMag, inH = hCl !== null && c.c && c.c[i] === hCl;
    const baseRgb = ptColor(vs, i, star, frameInfo);
    const rgb = hi ? gold : (isNbr ? ptColor(vs, i, true, frameInfo) : baseRgb);
    const imp = (cw[i] || 30) / 100, isMid = !star && (cd[i] === 3 || imp >= 0.62);
    const rawTs = c.ts ? Number(c.ts[i] || 0) : 0, clSlot = c.c ? (frameInfo.idToSlot.get(c.c[i]) ?? -1) : -1;
    const bSz = isPin ? 7.0 : isMag ? 5.6 : isMid ? 3.8 : (isObsv ? 2.4 + imp * 0.95 : 2.0 + imp * 0.85);
    const bAl = star ? (isL || isObsv ? 0.96 : 0.80) : isMid ? (isL ? 0.78 : (isObsv ? 0.88 : 0.52)) : baseA;
    const bKd = star ? 1 : 0;
    const bPri = (isPin ? 86 : 28) + (cw[i] || 0) * 0.4;

    origIdx.push(i);
    baseCol.push(baseRgb[0], baseRgb[1], baseRgb[2]);
    baseSz.push(bSz);
    baseAl.push(bAl);
    baseKd.push(bKd);
    basePri.push(bPri);

    pos.push(cx[i], cy[i], cz[i] || 0); col.push(rgb[0], rgb[1], rgb[2]);
    sz.push(hi ? 13.5 : isPH ? 9.2 : isNbr ? 9.2 : isNbr2 ? 6.2 : bSz);
    // 1-hop gets aKind=4.0 + alpha=0.98 (immune to clDim!); 2-hop gets alpha=0.92 (>=0.91 clDim immune!)
    al.push(foc ? 1.0 : isNbr ? 0.98 : isNbr2 ? 0.92 : inH ? 0.94 : dim ? (isL ? 0.16 : 0.14) : bAl);
    kd.push(hi ? 2 : isNbr ? 4 : isNbr2 ? 1 : bKd);
    tm.push(spanTs > 0 && rawTs > 0 ? clamp((rawTs - minTs) / spanTs, 0, 1) : -1);
    slotArr.push(clSlot);
    meta.push({
      kind: "memory", id: mid, index: i, label: cleanedLabels[i], labelCleaned: true,
      role: foc ? "focus" : isNbr ? "neighbor" : isNbr2 ? "neighbor2" : "normal",
      priority: isSel ? 240 : isPHov ? 235 : isPH ? 210 : isNbr ? 185 : isNbr2 ? 152 : bPri,
    });
  };
  const heroCap = min(140, max(12, Math.round(n * 0.05))); let magH = 0;
  for (let i = 0; i < n; i += 1) {
    if (mask && !mask[i]) continue;
    if (c.c) clVis.set(c.c[i], (clVis.get(c.c[i]) || 0) + 1);
    const mid = cid[i], isPin = cd[i] === 4, isSel = i === selI, isNbr = nbrSet.has(i), isNbr2 = hop2Set.has(i), isPH = !!(pSet && pSet.has(mid)), isPHov = !!(pHov && mid === pHov);
    const isMag = !isPin && (cw[i] || 0) >= 84 && magH < heroCap; if (isMag) magH += 1;
    if (isSel || isPHov || isPH || isNbr || isNbr2 || isPin || isMag) heroes.push([i, isPin, isSel, isNbr, isNbr2, isPH, isPHov, isMag]); else emit(i, false, false, false, false, false, false, false);
  }
  for (const h of heroes) emit(...h);

  const focusEndpoints = [];
  for (let k = 0; k < nbrs.length; k += 1) {
    const ni = nbrs[k];
    focusEndpoints.push({
      kind: "memory",
      id: cid[ni],
      index: ni,
      label: cleanedLabels[ni],
      wx: cx[ni],
      wy: cy[ni],
      wz: cz[ni] || 0,
      clSlot: c.c ? (frameInfo.idToSlot.get(c.c[ni]) ?? -1) : -1,
      cid: c.c ? c.c[ni] : 0,
    });
  }

  const nV = [], selCid = selI >= 0 && c.c ? c.c[selI] : hCl, eco = S.tier === "eco";
  const hazeBase = isL ? 0.18 : (isObsv ? 0.11 : isSpec ? 0.15 : 0.13);
  for (const cl of vs.clusters || []) {
    const vc = clVis.get(cl.id) || 0; if (mask && c.c && vc <= 0) continue;
    const vf = mask && c.c ? 0.55 + 0.45 * clamp(vc / max(1, cl.count || 1), 0, 1) : 1;
    const fm = selCid !== null ? (cl.id === selCid ? 0.94 : 0.34) : (dim ? 0.48 : 1);
    const colorMul = S.colorBy === "cluster" ? 1 : (isL ? 0.85 : 0.88);
    const hazeAl = clamp(hazeBase * vf * fm * colorMul, 0.004, isL ? 0.24 : 0.18);
    const slot = frameInfo.idToSlot.get(cl.id);
    const fr = slot !== undefined ? frameInfo.frames[slot] : null;
    pushCloud3D(nV, cl.cx || 0, cl.cy || 0, cl.cz || 0, clamp(cl.disk_radius || cl.radius || 0.20, 0.14, 0.40), palCol(cl.id), hazeAl, cl.id, isL, eco, S.acc3, isObsv, fr);
  }

  const silk = buildVectorSilkEdges3D(vs, mask, frameInfo, { isL, eco, isCr: S.eSty === "crisp", isFoc: S.eSty === "focus" || S.eDen === "focus", bri: S.eBri, dim, hCl, selI, hovI: S.hovIdx, nbrs, hopDepth, hop2Pairs: hop2Info.hop2Pairs, colorway: S.starColorway }, { palCol, filCol, ptColor: (v, idx) => ptColor(v, idx, false, frameInfo), rgba4, acc3: S.acc3 });
  appendProbeSilkInstances3D(silk.focusInst, S.probe, vs, frameInfo.idToSlot, S.acc3, S.pHov);
  const vpScale = clamp(sqrt((max(200, S.w || 1280) * max(200, S.h || 720)) / 921600), 0.5, 1);
  const dust = buildProceduralSpiralDust3D(frameInfo, silk.majorBridges, { isL, tier: S.tier, colorway: S.starColorway, vpScale }, { palCol });
  const baseCache = {
    vs, mask, colorBy: S.colorBy, starColorway: S.starColorway, isL, hCl, hasProbe: !!(pSet && pSet.size),
    origIdx: new Int32Array(origIdx),
    baseCol: new F32(baseCol),
    baseSz: new F32(baseSz),
    baseAl: new F32(baseAl),
    baseKd: new F32(baseKd),
    basePri: new F32(basePri),
    interleaved: null,
  };
  return { frameInfo, focusX, focusY, focusZ, focusSlot, focusEndpoints, clVis, pos, col, sz, al, kd, tm, slotArr, meta, nV, silk, dust, baseCache };
}

/**
 * Fast incremental vector selection patch (<1.5ms on 10,785 stars vs 80-180ms full scene rebuild!).
 * Updates ONLY aColor/aSize/aAlpha/aKind in the cached interleaved Float32Array + rebuilds focus silk curves!
 */
export function applyVectorSelectionFast3D(S, helpers) {
  const bc = S._vecBaseCache;
  const vs = S.vData;
  const isL = !!S.tokens.isLight || S.starColorway === "archival_ivory";
  if (
    !bc || !bc.interleaved || !vs || bc.vs !== vs || bc.mask !== S.vMask ||
    bc.colorBy !== S.colorBy || bc.starColorway !== S.starColorway || bc.isL !== isL ||
    bc.hCl !== S.hCl || bc.hasProbe || (S.probe && S.probe.hitSet && S.probe.hitSet.size)
  ) {
    return null;
  }
  const { filCol, ptColor, rgba4, cleanDisplayLabel } = helpers;
  const frameInfo = { frames: S.clFrames, idToSlot: S.clIdToSlot };
  const cleanedLabels = getCachedCleanLabels3D(vs, cleanDisplayLabel);
  const c = vs.columns, { x: cx, y: cy, z: cz, id: cid } = c, cc = c.c || [], mask = S.vMask, n = vs.count;
  const hasSel = !!(S.sel && S.sel.kind === "memory"), selId = hasSel ? S.sel.id : "";
  let selI = hasSel && isFin(S.sel.index) ? S.sel.index : -1;
  if (hasSel && (selI < 0 || selI >= n || cid[selI] !== selId)) selI = cid.indexOf(selId);
  let focusX = NaN, focusY = NaN, focusZ = NaN, focusSlot = -1;
  if (selI >= 0) {
    focusX = cx[selI]; focusY = cy[selI]; focusZ = cz[selI] || 0;
    focusSlot = cc.length ? (S.clIdToSlot.get(cc[selI]) ?? -1) : -1;
  }
  const hopDepth = (S.sel && Number(S.sel.hopDepth)) || S.hopDepth || 1;
  const nbrs = selI >= 0 ? resolveNbrs3D(vs, mask, selI, S.sel.neighbors).slice(0, 8) : [];
  const nbrSet = new Set(nbrs);
  const hop2Info = selI >= 0 ? collectVectorHop2Nodes3D(vs, mask, selI, nbrs, hopDepth, S.tier === "eco" ? 8 : 12) : { hop2List: [], hop2Set: new Set(), hop2Pairs: [] };
  const hop2Set = hop2Info.hop2Set;
  const isObsv = !isL && S.starColorway === "observatory";
  const isObsidian = !isL && S.starColorway === "obsidian_gold";
  const gold = isObsv ? [0.97, 0.88, 0.62] : [1.0, 0.94, 0.78];
  const dim = selI >= 0;
  const dimA = isL ? 0.16 : 0.14;
  const buf = bc.interleaved;
  const oIdx = bc.origIdx, bCol = bc.baseCol, bSz = bc.baseSz, bAl = bc.baseAl, bKd = bc.baseKd, bPri = bc.basePri;
  const meta = S.ptMeta;
  const ptCnt = S.ptCnt;

  for (let v = 0; v < ptCnt; v += 1) {
    const i = oIdx[v];
    const o = v * 11;
    const c3 = v * 3;
    const isSel = i === selI;
    const isNbr = dim && nbrSet.has(i);
    const isNbr2 = dim && hop2Set.has(i);
    if (isSel) {
      buf[o + 3] = gold[0]; buf[o + 4] = gold[1]; buf[o + 5] = gold[2];
      buf[o + 6] = 13.5; buf[o + 7] = 1.0; buf[o + 8] = 2;
      meta[v].role = "focus"; meta[v].priority = 240;
    } else if (isNbr) {
      const nc = ptColor(vs, i, true, frameInfo);
      buf[o + 3] = nc[0]; buf[o + 4] = nc[1]; buf[o + 5] = nc[2];
      buf[o + 6] = 9.2; buf[o + 7] = 0.98; buf[o + 8] = 4;
      meta[v].role = "neighbor"; meta[v].priority = 185;
    } else if (isNbr2) {
      buf[o + 3] = bCol[c3]; buf[o + 4] = bCol[c3 + 1]; buf[o + 5] = bCol[c3 + 2];
      buf[o + 6] = 6.2; buf[o + 7] = 0.92; buf[o + 8] = 1;
      meta[v].role = "neighbor2"; meta[v].priority = 152;
    } else {
      buf[o + 3] = bCol[c3]; buf[o + 4] = bCol[c3 + 1]; buf[o + 5] = bCol[c3 + 2];
      buf[o + 6] = bSz[v]; buf[o + 7] = dim ? dimA : bAl[v]; buf[o + 8] = bKd[v];
      meta[v].role = "normal"; meta[v].priority = bPri[v];
    }
  }

  const focusEndpoints = [];
  const focusInst = [];
  if (selI >= 0) {
    let gx = 0, gy = 0, gz = 0;
    const frames = S.clFrames;
    if (frames.length) {
      for (let i = 0; i < frames.length; i += 1) { gx += frames[i].cx; gy += frames[i].cy; gz += frames[i].cz; }
      gx /= frames.length; gy /= frames.length; gz /= frames.length;
    }
    const gCenter = [gx, gy, gz];
    const slotOf = (idx) => (cc.length ? (S.clIdToSlot.get(cc[idx]) ?? -1) : -1);
    const f3 = [cx[selI], cy[selI], cz[selI] || 0];
    const slot0 = slotOf(selI);
    const cFocus = isObsidian ? GOLD_CORE_HOT : (isL ? mix3(ptColor(vs, selI, false, frameInfo), [0.14, 0.18, 0.26], 0.25) : filCol(ptColor(vs, selI, false, frameInfo), false));
    const eco = S.tier === "eco", bri = S.eBri;
    for (let k = 0; k < nbrs.length; k += 1) {
      const nb = nbrs[k];
      const p1 = [cx[nb], cy[nb], cz[nb] || 0];
      const ctrl = computeBezierControl3D(f3, p1, 0.16, 0, gCenter);
      const cT = isObsidian ? GOLD_BULGE : (isL ? mix3(ptColor(vs, nb, false, frameInfo), [0.14, 0.18, 0.26], 0.22) : filCol(ptColor(vs, nb, false, frameInfo), false));
      const al1 = clamp((0.90 - k * 0.045) * min(1.2, bri), 0.54, 0.96);
      const hw1 = clamp(1.22 - k * 0.05, 0.78, 1.32);
      pushSilkInstance(focusInst, f3, ctrl, p1, rgba4(cFocus, al1), rgba4(cT, al1 * 0.88), hw1, !eco ? ((k * 0.23) % 1) : -1.0, slot0, slotOf(nb));
      focusEndpoints.push({
        kind: "memory", id: cid[nb], index: nb, label: cleanedLabels[nb],
        wx: cx[nb], wy: cy[nb], wz: cz[nb] || 0, clSlot: slotOf(nb), cid: cc.length ? cc[nb] : 0,
      });
    }
    if (hopDepth >= 2) {
      for (let h = 0; h < hop2Info.hop2Pairs.length; h += 1) {
        const [mid, dst] = hop2Info.hop2Pairs[h];
        const pM = [cx[mid], cy[mid], cz[mid] || 0], pD = [cx[dst], cy[dst], cz[dst] || 0];
        const ctrl = computeBezierControl3D(pM, pD, 0.14, 0, gCenter);
        const c2A = isObsidian ? GOLD_BULGE : filCol(ptColor(vs, mid, false, frameInfo), isL);
        const c2B = isObsidian ? SILVER_ARM_INNER : filCol(ptColor(vs, dst, false, frameInfo), isL);
        pushSilkInstance(focusInst, pM, ctrl, pD, rgba4(c2A, 0.54), rgba4(c2B, 0.44), 0.66, !eco && h < 8 ? ((h * 0.17 + 0.4) % 1) : -1.0, slotOf(mid), slotOf(dst));
      }
    }
  }
  return { interleaved: buf, focusInst, focusX, focusY, focusZ, focusSlot, focusEndpoints };
}

/**
 * Pack all graph-mode GPU buffers (nodes, community haze/nebula, 3-tier instanced Bezier silk edges).
 */
export function buildGraphScene3D(S, helpers) {
  const g = S.gData;
  const { palCol, filCol, rgb01, rgba4, cleanDisplayLabel } = helpers;
  if (!g || !isA(g.nodes) || !g.nodes.length) return null;

  const vis = S.visIds, t = S.tokens, nc = t.nodeColors || {}, selId = S.sel && S.sel.kind === "node" ? S.sel.id : "", activeId = selId || S.hovId, sNbr = new Set(), sNbr2 = new Set();
  const hopDepth = (S.sel && Number(S.sel.hopDepth)) || S.hopDepth || 1;
  if (activeId) {
    for (const e of g.edges || []) {
      if (e.source === activeId) sNbr.add(e.target);
      else if (e.target === activeId) sNbr.add(e.source);
    }
    if (hopDepth >= 2) {
      for (const e of g.edges || []) {
        if (sNbr2.size >= 16) break;
        if (e.source === activeId || e.target === activeId) continue;
        if (sNbr.has(e.source) && !sNbr.has(e.target)) sNbr2.add(e.target);
        else if (sNbr.has(e.target) && !sNbr.has(e.source)) sNbr2.add(e.source);
      }
    }
  }
  const pos = [], col = [], sz = [], al = [], kd = [], tm = [], slotArr = [], meta = [], nPos = new Map(), nMap = new Map(), fNodes = [], cmMap = new Map(), denseG = g.nodes.length > 500, isL = !!t.isLight || S.starColorway === "archival_ivory", eco = S.tier === "eco";
  const isObs = !isL && S.starColorway === "obsidian_gold";
  const isObsv = !isL && S.starColorway === "observatory";
  const isSpec = !isL && S.starColorway === "spectrum";
  const nodeCol = (tp) => isObs
    ? (tp === "bot" ? [1, 0.96, 0.85] : tp === "person" ? [0.96, 0.79, 0.44] : tp === "group" || tp === "window" ? [0.88, 0.86, 0.78] : tp === "topic" ? [0.80, 0.88, 1] : [0.62, 0.74, 0.92])
    : rgb01(nc[tp] || (tp === "person" ? t.gold : tp === "topic" ? t.relation : tp === "group" ? t.group : tp === "memory" ? t.private : t.accent));

  // Pre-compute per-community node counts for leaf density energy conservation
  const commCnt = new Map();
  for (const n of g.nodes) {
    if (vis && !vis.has(n.id)) continue;
    const cid = n.community;
    if (cid !== undefined) commCnt.set(cid, (commCnt.get(cid) || 0) + 1);
  }

  const focusEndpoints = [];
  const emit = (n, isSel, isNbr, isNbr2) => {
    const dg = Number(n.degree || 0), pw = n.person_weight || 0, ld = log2(1 + max(0, dg)), tp = n.node_type || "topic", baseRgb = nodeCol(tp), isDust = isLeafType(n);
    const hasComm = n.community !== undefined;
    const cCnt = hasComm ? (commCnt.get(n.community) || 1) : 1;
    const rgb = isDust && hasComm
      ? mix3(baseRgb, palCol(n.community), 0.35)
      : (tp === "topic" && hasComm && !isObs ? mix3(baseRgb, palCol(n.community), 0.22) : baseRgb);
    let k = isDust ? -1 : 0, s = 3.8 + ld * 0.7;
    if (tp === "bot") { k = 2; s = isL ? 11.4 : 11.2; }
    else if (tp === "person") { k = isL || pw >= 35 ? 2 : 1; s = (isL ? 6.8 : 6.2) + (pw / 100) * 3.8 + ld * 0.45; }
    else if (tp === "topic") { k = 3; s = isL ? 2.6 + ld * 0.42 : 2.8 + ld * 0.45; }
    else if (tp === "group" || tp === "window") { k = 2; s = 7.4 + ld * 0.45; }
    else if (isDust) s = (isL ? 1.8 : isObsv ? 3.4 : 2.0) + min(0.7, ld * 0.18);
    const leafAlpha = clamp(0.28 / sqrt(max(1, cCnt / 16)), 0.06, 0.24);
    const obsvLeafAlpha = clamp(1.18 / sqrt(max(1, cCnt / 18)), 0.68, 0.84);
    const baseA = isDust
      ? (isL ? clamp(leafAlpha * 1.15, 0.08, 0.30) : isObsv ? obsvLeafAlpha : (denseG ? min(leafAlpha, 0.20) : leafAlpha))
      : (tp === "topic" ? (isL ? 0.56 : 0.55) : (isObsv ? 0.96 : 0.92));
    pos.push(n.x || 0, n.y || 0, n.z || 0); col.push(rgb[0], rgb[1], rgb[2]);
    sz.push(isSel ? max(s * 1.32, 12.0) : isNbr ? max(s * 1.20, 8.6) : isNbr2 ? max(s * 1.05, 6.2) : s);
    al.push(activeId ? (isSel ? 1 : isNbr ? 0.98 : isNbr2 ? 0.92 : isDust ? 0.08 : 0.16) : baseA);
    kd.push(isSel ? 2 : isNbr ? 4 : isNbr2 ? 1 : k); tm.push(-1); slotArr.push(-1);
    const cleaned = cleanDisplayLabel(n.label || n.id);
    if (selId && isNbr && focusEndpoints.length < 12) {
      focusEndpoints.push({ kind: "node", id: n.id, data: n, label: cleaned, wx: n.x || 0, wy: n.y || 0, wz: n.z || 0, clSlot: -1, nodeType: tp });
    }
    meta.push({ kind: "node", id: n.id, data: n, label: cleaned, labelCleaned: true, role: isSel ? "focus" : isNbr ? "neighbor" : isNbr2 ? "neighbor2" : "normal", priority: (isSel ? 240 : isNbr ? 185 : isNbr2 ? 152 : isDust ? 18 : 62) + pw * 0.4 + dg });
  };

  let hasCm = 0, focusX = NaN, focusY = NaN, focusZ = NaN;
  for (const n of g.nodes) {
    const cid = n.community; if (cid !== undefined) hasCm = 1;
    if (vis && !vis.has(n.id)) continue;
    const p3 = [n.x || 0, n.y || 0, n.z || 0], isSel = n.id === activeId, isNbr = sNbr.has(n.id), isNbr2 = sNbr2.has(n.id);
    if (selId && n.id === selId) { focusX = p3[0]; focusY = p3[1]; focusZ = p3[2]; }
    nPos.set(n.id, p3); nMap.set(n.id, n);
    if (cid !== undefined) {
      let st = cmMap.get(cid); if (!st) { st = { cnt: 0, sx: 0, sy: 0, sz: 0, sel: false }; cmMap.set(cid, st); }
      st.cnt += 1; st.sx += p3[0]; st.sy += p3[1]; st.sz += p3[2]; if (isSel) st.sel = true;
    }
    if (isSel || isNbr || isNbr2 || !isLeafType(n)) fNodes.push([n, isSel, isNbr, isNbr2]); else emit(n, false, false, false);
  }
  for (const f of fNodes) emit(...f);

  const nV = [];
  const gHazeBase = isL ? 0.18 : (isObsv ? 0.11 : isSpec ? 0.15 : 0.13);
  if (!vis || vis.size) for (const cm of g.communities || []) {
    const st = cmMap.get(cm.id), cnt = hasCm ? (st ? st.cnt : 0) : (cm.count || 0); if (cnt < 2) continue;
    const cx = st ? st.sx / st.cnt : (cm.cx || 0), cy = st ? st.sy / st.cnt : (cm.cy || 0), cz = st ? st.sz / st.cnt : (cm.cz || 0);
    const fMul = activeId ? (st && st.sel ? 0.92 : 0.34) : 1;
    const hazeAl = clamp(gHazeBase * fMul, 0.004, isL ? 0.24 : 0.18);
    pushCloud3D(nV, cx, cy, cz, clamp(0.14 + sqrt(cnt) * 0.042, 0.18, 0.42), palCol(cm.id), hazeAl, cm.id, isL, eco, S.acc3, isObsv, null);
  }
  const gSilk = buildGraphSilkEdges3D(g.edges || [], nPos, nMap, { selId, hovId: S.hovId, isL, eco, isCr: S.eSty === "crisp", isFoc: S.eSty === "focus" || S.eDen === "focus", bri: S.eBri, hopDepth, litHop2Set: sNbr2, colorway: S.starColorway }, { nodeCol, filCol, rgba4, acc3: S.acc3 });
  return { focusX, focusY, focusZ, focusEndpoints, pos, col, sz, al, kd, tm, slotArr, meta, nV, gSilk };
}

/**
 * Zero-allocation screen-space spatial grid for O(1) 3D star picking.
 * Supports optional per-galaxy differential rotation alignment via frames + phases!
 */
export class SpatialPickGrid3D {
  constructor(cellSize = 28) {
    this.cell = max(12, cellSize || 28);
    this.cols = 0;
    this.rows = 0;
    this.heads = new Int32Array(0);
    this.next = new Int32Array(0);
    this.sx = new Float32Array(0);
    this.sy = new Float32Array(0);
    this.depth = new Float32Array(0);
    this.wx = new Float32Array(0);
    this.wy = new Float32Array(0);
    this.wz = new Float32Array(0);
    this.stamp = "";
    this.count = 0;
    this.rotC = new Float64Array(64);
    this.rotS = new Float64Array(64);
    this.rotOn = new Uint8Array(64);
  }

  invalidate() {
    this.stamp = "";
  }

  ensure(ptPos, ptCnt, mvp, w, h, stamp, timeMin, timeCutoff, ptTime, ptSlot, frames, phases) {
    if (this.stamp === stamp && this.count === ptCnt) return;
    this.stamp = stamp;
    this.count = ptCnt;

    const cols = max(1, ceil(w / this.cell));
    const rows = max(1, ceil(h / this.cell));
    const cells = cols * rows;
    this.cols = cols;
    this.rows = rows;

    if (this.heads.length < cells) this.heads = new Int32Array(cells);
    this.heads.fill(-1, 0, cells);
    if (this.next.length < ptCnt) {
      this.next = new Int32Array(ptCnt);
      this.sx = new Float32Array(ptCnt);
      this.sy = new Float32Array(ptCnt);
      this.depth = new Float32Array(ptCnt);
      this.wx = new Float32Array(ptCnt);
      this.wy = new Float32Array(ptCnt);
      this.wz = new Float32Array(ptCnt);
    }

    const m0 = mvp[0], m1 = mvp[1], m2 = mvp[2], m3 = mvp[3];
    const m4 = mvp[4], m5 = mvp[5], m6 = mvp[6], m7 = mvp[7];
    const m8 = mvp[8], m9 = mvp[9], m10 = mvp[10], m11 = mvp[11];
    const m12 = mvp[12], m13 = mvp[13], m14 = mvp[14], m15 = mvp[15];
    const invCell = 1 / this.cell;
    const checkTime = !!(ptTime && ptTime.length >= ptCnt && (timeMin > 0 || timeCutoff < 1.5));
    const nFrames = ptSlot && frames && frames.length && phases ? min(64, frames.length) : 0;
    let anyRot = false;
    const rotC = this.rotC, rotS = this.rotS, rotOn = this.rotOn;
    for (let s = 0; s < nFrames; s += 1) {
      const ang = phases[s];
      if (abs(ang) > 1e-5) {
        rotC[s] = cos(ang);
        rotS[s] = sin(ang);
        rotOn[s] = 1;
        anyRot = true;
      } else {
        rotOn[s] = 0;
      }
    }

    const heads = this.heads, next = this.next;
    const outSx = this.sx, outSy = this.sy, outDepth = this.depth;
    const outWx = this.wx, outWy = this.wy, outWz = this.wz;

    for (let i = 0; i < ptCnt; i += 1) {
      if (checkTime) {
        const tn = ptTime[i];
        if (tn >= 0 && (tn < timeMin || tn > timeCutoff)) continue;
      }
      const i3 = i * 3;
      let x = ptPos[i3];
      let y = ptPos[i3 + 1];
      let z = ptPos[i3 + 2];
      if (anyRot) {
        const sl = ptSlot[i];
        if (sl >= 0 && sl < nFrames && rotOn[sl]) {
          const f = frames[sl];
          const rx = x - f.cx, ry = y - f.cy, rz = z - f.cz;
          const kx = f.n[0], ky = f.n[1], kz = f.n[2];
          const rc = rotC[sl], rs = rotS[sl], oneC = 1 - rc;
          const kdr = kx * rx + ky * ry + kz * rz;
          x = f.cx + rx * rc + (ky * rz - kz * ry) * rs + kx * kdr * oneC;
          y = f.cy + ry * rc + (kz * rx - kx * rz) * rs + ky * kdr * oneC;
          z = f.cz + rz * rc + (kx * ry - ky * rx) * rs + kz * kdr * oneC;
        }
      }
      const cw = m3 * x + m7 * y + m11 * z + m15;
      if (cw <= 0.02) continue;
      const ndcZ = (m2 * x + m6 * y + m10 * z + m14) / cw;
      if (ndcZ < -1 || ndcZ > 1) continue;
      const sx = (((m0 * x + m4 * y + m8 * z + m12) / cw) * 0.5 + 0.5) * w;
      const sy = (0.5 - ((m1 * x + m5 * y + m9 * z + m13) / cw) * 0.5) * h;
      if (sx < -24 || sx > w + 24 || sy < -24 || sy > h + 24) continue;
      const cx = clamp(floor(sx * invCell), 0, cols - 1);
      const cy = clamp(floor(sy * invCell), 0, rows - 1);
      const ci = cy * cols + cx;
      outSx[i] = sx;
      outSy[i] = sy;
      outDepth[i] = cw;
      outWx[i] = x;
      outWy[i] = y;
      outWz[i] = z;
      next[i] = heads[ci];
      heads[ci] = i;
    }
  }

  pick(sx, sy, tol, ptMeta, ptPos) {
    if (!this.count || !this.cols || !this.rows) return null;
    const r = tol || 14;
    const radCells = max(1, ceil(r / this.cell));
    const cx0 = clamp(floor(sx / this.cell) - radCells, 0, this.cols - 1);
    const cx1 = clamp(floor(sx / this.cell) + radCells, 0, this.cols - 1);
    const cy0 = clamp(floor(sy / this.cell) - radCells, 0, this.rows - 1);
    const cy1 = clamp(floor(sy / this.cell) + radCells, 0, this.rows - 1);

    let bestIdx = -1;
    let bestScore = Infinity;
    for (let cy = cy0; cy <= cy1; cy += 1) {
      const rowOff = cy * this.cols;
      for (let cx = cx0; cx <= cx1; cx += 1) {
        let idx = this.heads[rowOff + cx];
        while (idx !== -1) {
          const dx = this.sx[idx] - sx;
          const dy = this.sy[idx] - sy;
          const d = hypot(dx, dy);
          if (d <= r) {
            const sc = d + this.depth[idx] * 0.6;
            if (sc < bestScore) {
              bestScore = sc;
              bestIdx = idx;
            }
          }
          idx = this.next[idx];
        }
      }
    }
    if (bestIdx < 0) return null;
    const best = ptMeta[bestIdx];
    if (best) {
      best._wx = this.wx.length > bestIdx ? this.wx[bestIdx] : ptPos[bestIdx * 3];
      best._wy = this.wy.length > bestIdx ? this.wy[bestIdx] : ptPos[bestIdx * 3 + 1];
      best._wz = this.wz.length > bestIdx ? this.wz[bestIdx] : ptPos[bestIdx * 3 + 2];
    }
    return best || null;
  }
}

export function collectTerritoryHullItems3D(S) {
  const items = [];
  if (S.mode === "vector" && S.vData && Array.isArray(S.vData.clusters)) {
    const cols = S.vData.columns || null;
    const mask = S.vMask || null;
    const byCl = new Map();
    if (cols && cols.x && cols.y && cols.c) {
      const n = S.vData.count || 0;
      const step = n > 2400 ? Math.max(1, Math.floor(n / 1800)) : 1;
      for (let i = 0; i < n; i += step) {
        if (mask && !mask[i]) continue;
        const cid = cols.c[i];
        let arr = byCl.get(cid);
        if (!arr) { arr = []; byCl.set(cid, arr); }
        arr.push([cols.x[i] || 0, cols.y[i] || 0, (cols.z && cols.z[i]) || 0]);
      }
    }
    let focCid = S.hCl !== null && isFin(Number(S.hCl)) ? Number(S.hCl) : null;
    if (focCid === null && S.sel && S.sel.kind === "memory" && cols && cols.c && isFin(S.sel.index)) {
      const ci = cols.c[S.sel.index];
      if (isFin(Number(ci))) focCid = Number(ci);
    }
    const frames = Array.isArray(S.clFrames) ? S.clFrames : [];
    const idToSlot = S.clIdToSlot instanceof Map ? S.clIdToSlot : null;
    for (const cl of S.vData.clusters) {
      if (S.clVis && S.clVis.size > 0 && !(S.clVis.get(cl.id) > 0)) continue;
      const pts3 = byCl.get(cl.id) || null;
      const hasH = Array.isArray(cl.hull) && cl.hull.length >= 3;
      if (!hasH && (!pts3 || pts3.length < 3)) continue;
      const slot = idToSlot ? idToSlot.get(cl.id) : undefined;
      const fr = slot !== undefined && frames[slot] ? frames[slot] : null;
      const isFoc = focCid !== null && cl.id === focCid;
      const alphaScale = focCid !== null ? (isFoc ? 1.0 : 0.28) : 1.0;
      items.push({
        id: cl.id,
        slot: slot !== undefined ? slot : -1,
        cx: cl.cx,
        cy: cl.cy,
        cz: cl.cz || 0,
        radius: cl.disk_radius || cl.radius,
        hull: hasH ? cl.hull : undefined,
        points3d: pts3 && pts3.length >= 3 ? pts3 : undefined,
        frame: fr ? { cx: fr.cx, cy: fr.cy, cz: fr.cz, u: fr.u, v: fr.v, n: fr.n } : undefined,
        focused: isFoc,
        alphaScale,
      });
    }
  } else if (S.mode === "graph" && S.gData && Array.isArray(S.gData.communities)) {
    const byC = new Map();
    const activeId = (S.sel && S.sel.kind === "node" ? S.sel.id : "") || S.hovId || "";
    let focCid = null;
    for (const nd of S.gData.nodes || []) {
      if ((S.visIds && !S.visIds.has(nd.id)) || nd.community === undefined) continue;
      if (activeId && nd.id === activeId) focCid = nd.community;
      let e = byC.get(nd.community);
      if (!e) { e = { pts: [], sz: 0 }; byC.set(nd.community, e); }
      e.pts.push([nd.x || 0, nd.y || 0]);
      e.sz += nd.z || 0;
    }
    for (const cm of S.gData.communities) {
      const e = byC.get(cm.id);
      const hasH = Array.isArray(cm.hull) && cm.hull.length >= 3;
      if (!hasH && (!e || e.pts.length < 3)) continue;
      const isFoc = focCid !== null && cm.id === focCid;
      items.push({
        id: cm.id,
        cx: cm.cx || 0,
        cy: cm.cy || 0,
        cz: e && e.pts.length ? e.sz / e.pts.length : (cm.cz || 0),
        radius: cm.radius || 0.2,
        hull: hasH ? cm.hull : undefined,
        points: e && e.pts.length >= 3 ? e.pts : undefined,
        focused: isFoc,
        alphaScale: focCid !== null ? (isFoc ? 1.0 : 0.28) : 1.0,
      });
    }
  }
  return items;
}

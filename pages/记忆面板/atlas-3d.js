/* ============================================================
   记忆星图 · Memory Atlas — Native WebGL2 3D Engine (Clean-Room MIT)
   ============================================================ */

const POINT_VERT_SRC = `#version 300 es
precision highp float;
layout(location = 0) in vec3 aPos;
layout(location = 1) in vec3 aColor;
layout(location = 2) in float aSize;
layout(location = 3) in float aAlpha;
layout(location = 4) in float aKind;
uniform mat4 uMVP;
uniform float uDpr;
uniform float uTime;
uniform float uPointScale;
out vec3 vColor;
out float vAlpha;
out float vKind;
out float vDepth;
void main() {
  vec4 clip = uMVP * vec4(aPos, 1.0);
  gl_Position = clip;
  float wSafe = max(0.32, clip.w);
  float pulse = (aKind > 0.5 && aKind < 2.5)
    ? (1.0 + 0.07 * sin(uTime * 2.8 + aPos.x * 5.0 + aPos.y * 3.0))
    : 1.0;
  float px = (aSize * uPointScale * uDpr * pulse) / wSafe;
  gl_PointSize = clamp(px, 2.2 * uDpr, 42.0 * uDpr);
  vColor = aColor;
  vAlpha = aAlpha;
  vKind = aKind;
  vDepth = clamp(1.08 - (wSafe - 0.6) * 0.13, 0.32, 1.0);
}`;

const POINT_FRAG_SRC = `#version 300 es
precision highp float;
in vec3 vColor;
in float vAlpha;
in float vKind;
in float vDepth;
uniform float uIsLight;
uniform vec3 uAccent;
uniform vec3 uSurface;
out vec4 outColor;
void main() {
  if (vAlpha <= 0.01) discard;
  vec2 uv = gl_PointCoord * 2.0 - 1.0;
  float d = length(uv);
  if (d > 1.0) discard;
  vec3 col = vColor;
  float alpha = 0.0;
  if (vKind > 2.5) {
    if (uIsLight > 0.5) {
      float fill = 1.0 - smoothstep(0.44, 0.68, d);
      float rim = (1.0 - smoothstep(0.66, 0.76, d)) * smoothstep(0.46, 0.58, d);
      col = mix(vColor, uAccent, rim * 0.35);
      alpha = max(fill * 0.94, rim * 0.55) * vAlpha * vDepth;
    } else {
      float core = exp(-d * d * 16.0), halo = exp(-d * d * 4.2) * 0.52;
      float glint = (exp(-abs(uv.x) * 13.0 - abs(uv.y) * 3.0) + exp(-abs(uv.y) * 13.0 - abs(uv.x) * 3.0)) * 0.38;
      col = mix(vColor, vec3(1.0, 0.99, 0.94), clamp(core * 0.76, 0.0, 1.0));
      alpha = clamp(core + halo + glint * (1.0 - smoothstep(0.15, 0.95, d)), 0.0, 1.0) * vAlpha * vDepth;
    }
  } else if (vKind > 1.5) {
    float core = uIsLight > 0.5 ? (1.0 - smoothstep(0.24, 0.44, d)) : exp(-d * d * 16.0);
    float r1 = (1.0 - smoothstep(0.60, 0.68, d)) * smoothstep(0.50, 0.57, d);
    float r2 = (1.0 - smoothstep(0.88, 0.96, d)) * smoothstep(0.78, 0.85, d);
    float halo = uIsLight > 0.5 ? 0.0 : exp(-d * d * 3.8) * 0.34;
    col = mix(vColor, uIsLight > 0.5 ? uAccent : vec3(1.0, 0.97, 0.88), clamp(core * 0.6 + r1 * 0.35, 0.0, 1.0));
    alpha = clamp(max(core, max(r1 * 0.92, r2 * 0.62)) + halo, 0.0, 1.0) * vAlpha * vDepth;
  } else if (vKind > 0.5) {
    float needle = exp(-min(abs(uv.x), abs(uv.y)) * 15.0 - d * 2.4);
    float core = uIsLight > 0.5 ? (1.0 - smoothstep(0.18, 0.44, d)) : exp(-d * d * 20.0);
    float halo = uIsLight > 0.5 ? 0.0 : exp(-d * d * 4.8) * 0.38;
    float shape = clamp(max(core, needle * 0.88) + halo, 0.0, 1.0);
    if (shape < 0.025) discard;
    col = mix(vColor, uIsLight > 0.5 ? uAccent : vec3(1.0, 0.98, 0.90), clamp(core * 0.65, 0.0, 1.0));
    alpha = shape * vAlpha * vDepth;
  } else {
    if (uIsLight > 0.5) {
      float fill = 1.0 - smoothstep(0.44, 0.68, d);
      float rim = (1.0 - smoothstep(0.66, 0.76, d)) * smoothstep(0.48, 0.60, d);
      col = mix(vColor, uSurface, rim * 0.28);
      alpha = max(fill * 0.94, rim * 0.42) * vAlpha * vDepth;
    } else {
      float core = exp(-d * d * 20.0), halo = exp(-d * d * 4.8) * 0.46;
      col = mix(vColor, vec3(1.0, 0.99, 0.95), clamp(core * 0.64, 0.0, 1.0));
      alpha = clamp(core + halo, 0.0, 1.0) * vAlpha * vDepth;
    }
  }
  outColor = vec4(col, clamp(alpha, 0.0, 1.0));
}`;

const LINE_VERT_SRC = `#version 300 es
precision highp float;
layout(location = 0) in vec3 aPos;
layout(location = 1) in vec4 aColor;
uniform mat4 uMVP;
uniform vec3 uCamPos;
uniform float uLodDist;
out vec4 vColor;
void main() {
  gl_Position = uMVP * vec4(aPos, 1.0);
  float dist = distance(aPos, uCamPos);
  float lodFade = clamp(1.24 - dist / max(1.0, uLodDist), 0.22, 1.0);
  vColor = vec4(aColor.rgb, aColor.a * lodFade);
}`;

const LINE_FRAG_SRC = `#version 300 es
precision highp float;
in vec4 vColor;
out vec4 outColor;
void main() {
  if (vColor.a <= 0.01) discard;
  outColor = vColor;
}`;

export function perspectiveMatrix(fovRad, aspect, near, far, offsetX = 0, offsetY = 0, out) {
  const f = 1.0 / Math.tan(fovRad * 0.5), nf = 1.0 / (near - far), m = out || new Float32Array(16);
  if (out) m.fill(0);
  m[0] = f / Math.max(0.05, aspect); m[5] = f; m[8] = offsetX; m[9] = offsetY;
  m[10] = (far + near) * nf; m[11] = -1.0; m[14] = 2.0 * far * near * nf;
  return m;
}

export function lookAtMatrix(eye, target, up, out) {
  let zx = eye[0] - target[0], zy = eye[1] - target[1], zz = eye[2] - target[2];
  let len = Math.hypot(zx, zy, zz) || 1;
  zx /= len; zy /= len; zz /= len;
  let xx = up[1] * zz - up[2] * zy, xy = up[2] * zx - up[0] * zz, xz = up[0] * zy - up[1] * zx;
  len = Math.hypot(xx, xy, xz) || 1;
  xx /= len; xy /= len; xz /= len;
  const yx = zy * xz - zz * xy, yy = zz * xx - zx * xz, yz = zx * xy - zy * xx;
  const m = out || new Float32Array(16);
  m[0] = xx; m[1] = yx; m[2] = zx; m[3] = 0;
  m[4] = xy; m[5] = yy; m[6] = zy; m[7] = 0;
  m[8] = xz; m[9] = yz; m[10] = zz; m[11] = 0;
  m[12] = -(xx * eye[0] + xy * eye[1] + xz * eye[2]);
  m[13] = -(yx * eye[0] + yy * eye[1] + yz * eye[2]);
  m[14] = -(zx * eye[0] + zy * eye[1] + zz * eye[2]);
  m[15] = 1;
  return m;
}

export function mulMat4(a, b, target) {
  const out = target || new Float32Array(16);
  for (let col = 0; col < 4; col += 1) {
    const b0 = b[col * 4], b1 = b[col * 4 + 1], b2 = b[col * 4 + 2], b3 = b[col * 4 + 3];
    out[col * 4] = a[0] * b0 + a[4] * b1 + a[8] * b2 + a[12] * b3;
    out[col * 4 + 1] = a[1] * b0 + a[5] * b1 + a[9] * b2 + a[13] * b3;
    out[col * 4 + 2] = a[2] * b0 + a[6] * b1 + a[10] * b2 + a[14] * b3;
    out[col * 4 + 3] = a[3] * b0 + a[7] * b1 + a[11] * b2 + a[15] * b3;
  }
  return out;
}

export function projectPoint3D(x, y, z, mvp, width, height) {
  const cw = mvp[3] * x + mvp[7] * y + mvp[11] * z + mvp[15];
  if (cw <= 0.05) return null;
  const cx = mvp[0] * x + mvp[4] * y + mvp[8] * z + mvp[12];
  const cy = mvp[1] * x + mvp[5] * y + mvp[9] * z + mvp[13];
  const cz = mvp[2] * x + mvp[6] * y + mvp[10] * z + mvp[14];
  const ndcZ = cz / cw;
  if (ndcZ < -1 || ndcZ > 1) return null;
  return { sx: ((cx / cw) * 0.5 + 0.5) * width, sy: (0.5 - (cy / cw) * 0.5) * height, depth: cw };
}

function createInline3DLayoutWorker() {
  if (typeof Worker !== "function" || typeof Blob !== "function" || typeof URL === "undefined" || typeof URL.createObjectURL !== "function") return null;
  const workerCode = `self.onmessage=function(ev){var m=ev.data||{},g=m.generation||0,p=m.positions,e=m.edges;if(!p||!p.length){self.postMessage({generation:g,positions:p});return;}var n=Math.floor(p.length/3),o=new Float32Array(p),st=n<=400?16:9,ec=e?Math.floor(e.length/2):0;for(var s=0;s<st;s++){var lr=0.14*(1-s/(st+2));for(var k=0;k<ec;k++){var a=e[k*2]*3,b=e[k*2+1]*3,dx=o[b]-o[a],dy=o[b+1]-o[a+1],dz=o[b+2]-o[a+2],d=Math.sqrt(dx*dx+dy*dy+dz*dz)+0.01,pl=(d-0.3)*0.055*lr,fx=dx/d*pl,fy=dy/d*pl,fz=dz/d*pl;o[a]+=fx;o[a+1]+=fy;o[a+2]+=fz;o[b]-=fx;o[b+1]-=fy;o[b+2]-=fz;}var sk=Math.min(8,Math.max(1,n-1));for(var i=0;i<n;i++){var ix=o[i*3],iy=o[i*3+1],iz=o[i*3+2],rx=0,ry=0,rz=0;for(var q=0;q<sk;q++){var j=(i*37+q*97+s*13+1)%n;if(j===i)continue;var ddx=ix-o[j*3],ddy=iy-o[j*3+1],ddz=iz-o[j*3+2],iv=0.014/(ddx*ddx+ddy*ddy+ddz*ddz+0.05);rx+=ddx*iv;ry+=ddy*iv;rz+=ddz*iv;}o[i*3]=(ix+rx*lr)*0.992;o[i*3+1]=(iy+ry*lr)*0.992;o[i*3+2]=(iz+rz*lr)*0.992;}}self.postMessage({generation:g,positions:o},[o.buffer]);};`;
  try { const u = URL.createObjectURL(new Blob([workerCode], { type: "application/javascript" })), w = new Worker(u); URL.revokeObjectURL(u); return w; } catch (_) { return null; }
}

function compileProgram(gl, vertSrc, fragSrc) {
  const compile = (type, src) => {
    const sh = gl.createShader(type);
    if (!sh) throw new Error("无法创建 WebGL2 着色器");
    gl.shaderSource(sh, src); gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      const info = String(gl.getShaderInfoLog(sh) || "").trim(), lost = typeof gl.isContextLost === "function" && gl.isContextLost();
      if (typeof console !== "undefined" && console.warn) console.warn("[MemoryAtlas3D] shader compile failed:", type === gl.VERTEX_SHADER ? "VERTEX" : "FRAGMENT", info || (lost ? "(context lost)" : "(empty log)"));
      gl.deleteShader(sh);
      throw new Error(lost ? "WebGL2 上下文已失效" : info || "shader compile error");
    }
    return sh;
  };
  const vs = compile(gl.VERTEX_SHADER, vertSrc), fs = compile(gl.FRAGMENT_SHADER, fragSrc), prog = gl.createProgram();
  gl.attachShader(prog, vs); gl.attachShader(prog, fs); gl.linkProgram(prog);
  gl.deleteShader(vs); gl.deleteShader(fs);
  if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
    const info = String(gl.getProgramInfoLog(prog) || "").trim();
    if (typeof console !== "undefined" && console.warn) console.warn("[MemoryAtlas3D] program link failed:", info || "(empty log)");
    gl.deleteProgram(prog);
    throw new Error(info || "program link error");
  }
  return prog;
}
const rgb01 = (a) => (Array.isArray(a) && a.length >= 3 ? [a[0] / 255, a[1] / 255, a[2] / 255] : [0.78, 0.86, 0.96]);
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
const easeOutQuint = (t) => { const i = 1 - clamp(t, 0, 1); return 1 - i * i * i * i * i; };
const stripLeadingDate = (s) => String(s || "").replace(/^(?:[\[\(【]?\s*(?:在\s*)?(?:\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}[日号]?|\d{1,2}[-/.月]\d{1,2}[日号]?)(?:\s*(?:凌晨|清晨|早上|上午|中午|下午|傍晚|晚上|深夜|半夜|夜间|晚间))?(?:\s*\d{1,2}(?::\d{2}(?::\d{2})?|[点时](?:\d{1,2}分?|半|多|左右)?))?\s*[\]\)】]?[\s,，:：、\-—·]+)+/u, "").trim() || String(s || "").trim();

function appendCurved3DArc(outPos, outCol, ax, ay, az, bx, by, bz, cA, cB, segments, bowFactor) {
  const segs = Math.max(2, segments || 5);
  const mx = (ax + bx) * 0.5, my = (ay + by) * 0.5, mz = (az + bz) * 0.5;
  const span = Math.hypot(bx - ax, by - ay, bz - az), midLen = Math.hypot(mx, my, mz) || 1;
  const bow = Math.min(0.28, span * (bowFactor || 0.16));
  const cx = mx + (midLen > 0.08 ? (mx / midLen) * bow : 0);
  const cy = my + (midLen > 0.08 ? (my / midLen) * bow : bow);
  const cz = mz + (midLen > 0.08 ? (mz / midLen) * bow : 0);
  let px = ax, py = ay, pz = az, pr = cA[0], pg = cA[1], pb = cA[2], pa = cA[3];
  for (let s = 1; s <= segs; s += 1) {
    const t = s / segs, inv = 1 - t, i2 = inv * inv, m2 = 2 * inv * t, t2 = t * t;
    const qx = i2 * ax + m2 * cx + t2 * bx, qy = i2 * ay + m2 * cy + t2 * by, qz = i2 * az + m2 * cz + t2 * bz;
    const qr = cA[0] + (cB[0] - cA[0]) * t, qg = cA[1] + (cB[1] - cA[1]) * t;
    const qb = cA[2] + (cB[2] - cA[2]) * t, qa = cA[3] + (cB[3] - cA[3]) * t;
    outPos.push(px, py, pz, qx, qy, qz);
    outCol.push(pr, pg, pb, pa, qr, qg, qb, qa);
    px = qx; py = qy; pz = qz; pr = qr; pg = qg; pb = qb; pa = qa;
  }
}

export function create(options) {
  const opts = options || {}, canvas = opts.canvas;
  if (!canvas || typeof canvas.getContext !== "function") throw new Error("WebGL2 画布不可用");
  // premultipliedAlpha: true + blendFuncSeparate gives exact Porter-Duff compositing on Light stage (zero washout)
  const gl = canvas.getContext("webgl2", { antialias: true, alpha: true, depth: true, premultipliedAlpha: true, preserveDrawingBuffer: true, powerPreference: "high-performance" });
  if (!gl || (typeof gl.isContextLost === "function" && gl.isContextLost())) throw new Error(gl ? "WebGL2 上下文已失效" : "当前浏览器或 WebView 未启用 WebGL2");
  const pointProg = compileProgram(gl, POINT_VERT_SRC, POINT_FRAG_SRC), lineProg = compileProgram(gl, LINE_VERT_SRC, LINE_FRAG_SRC);
  const uLoc = (p, names) => Object.fromEntries(names.map((n) => [n, gl.getUniformLocation(p, n)]));
  const pointLocs = uLoc(pointProg, ["uMVP", "uDpr", "uTime", "uPointScale", "uIsLight", "uAccent", "uSurface"]);
  const lineLocs = uLoc(lineProg, ["uMVP", "uCamPos", "uLodDist"]);
  const pointVao = gl.createVertexArray(), pointPosBuf = gl.createBuffer(), pointColBuf = gl.createBuffer(), pointSizeBuf = gl.createBuffer(), pointAlphaBuf = gl.createBuffer(), pointKindBuf = gl.createBuffer();
  const bindAttr = (buf, loc, size) => { gl.bindBuffer(gl.ARRAY_BUFFER, buf); gl.enableVertexAttribArray(loc); gl.vertexAttribPointer(loc, size, gl.FLOAT, false, 0, 0); };
  gl.bindVertexArray(pointVao);
  bindAttr(pointPosBuf, 0, 3); bindAttr(pointColBuf, 1, 3); bindAttr(pointSizeBuf, 2, 1); bindAttr(pointAlphaBuf, 3, 1); bindAttr(pointKindBuf, 4, 1);
  gl.bindVertexArray(null);
  const lineVao = gl.createVertexArray(), linePosBuf = gl.createBuffer(), lineColBuf = gl.createBuffer();
  gl.bindVertexArray(lineVao);
  bindAttr(linePosBuf, 0, 3); bindAttr(lineColBuf, 1, 4);
  gl.bindVertexArray(null);
  const worker = createInline3DLayoutWorker();

  const state = {
    disposed: false, width: Math.max(200, opts.width || 800), height: Math.max(200, opts.height || 560), dpr: opts.dpr || 1,
    stageTheme: opts.stageTheme || (opts.tokens && opts.tokens.isLight ? "light" : "dark"),
    tokens: opts.tokens || { isLight: false, accent: [188, 218, 245], gold: [254, 222, 134], surface: [15, 20, 34], space1: [7, 10, 20], clusterPalette: [[254, 222, 134], [118, 188, 255], [74, 222, 206]] },
    reducedMotion: Boolean(opts.reducedMotion), motionEnabled: opts.motionEnabled !== false,
    edgeDensity: "backbone", mode: "vector", vectorData: null, vectorMask: null, colorBy: "cluster",
    graphData: null, visibleNodeIds: null, selection: null, probeResult: null, probeHoverId: "", workerGen: 0,
    yaw: 0.48, pitch: 0.34, distance: 3.15, targetYaw: 0.48, targetPitch: 0.34, targetDist: 3.15, target: [0, 0, 0],
    flyAnim: null, lastRenderMs: 0,
    projMat: new Float32Array(16), viewMat: new Float32Array(16), mvp: new Float32Array(16),
    eye: new Float32Array([0, 0, 3.15]), up3: [0, 1, 0], accent3: new Float32Array(3), surface3: new Float32Array(3),
    drawerOffX: 0, drawerOffY: 0,
    pointCount: 0, pointPos: new Float32Array(0), pointMeta: [], lineVertexCount: 0,
    lastLabelMs: 0, lastPickMs: 0, labelPool: [],
    dragging: false, hoveringHit: false, panMode: false, moved: false,
    lastX: 0, lastY: 0, startX: 0, startY: 0, activePointers: new Map(), pinchDist: 0,
  };

  const wake = () => { if (typeof opts.onNeedFrame === "function") opts.onNeedFrame(); };
  function syncTokenUniforms() {
    const a = rgb01(state.tokens.accent), s = rgb01(state.tokens.surface);
    state.accent3[0] = a[0]; state.accent3[1] = a[1]; state.accent3[2] = a[2];
    state.surface3[0] = s[0]; state.surface3[1] = s[1]; state.surface3[2] = s[2];
  }
  syncTokenUniforms();

  if (worker) {
    worker.onmessage = (ev) => {
      if (state.disposed) return;
      const msg = ev.data || {};
      if (msg.generation !== state.workerGen || state.mode !== "graph" || !state.graphData) return;
      const refined = msg.positions;
      if (!refined || !refined.length) return;
      const nodes = state.graphData.nodes || [];
      for (let i = 0; i < nodes.length && i * 3 + 2 < refined.length; i += 1) {
        nodes[i].x = refined[i * 3]; nodes[i].y = refined[i * 3 + 1]; nodes[i].z = refined[i * 3 + 2];
      }
      uploadGraphBuffers();
      wake();
    };
  }

  function updateDrawerOffset() {
    state.drawerOffX = 0; state.drawerOffY = 0;
    const d = typeof document !== "undefined" ? document.getElementById("drawer") : null;
    if (!d || !d.classList.contains("is-open")) return;
    if (state.width >= 900) state.drawerOffX = ((d.getBoundingClientRect().width || 400) / state.width) * 0.55;
    else if (state.width < 768) state.drawerOffY = -((d.getBoundingClientRect().height || state.height * 0.5) / state.height) * 0.45;
  }

  function resize(w, h, dpr) {
    state.width = Math.max(200, Math.round(w || state.width));
    state.height = Math.max(200, Math.round(h || state.height));
    const cap = state.width < 768 ? 1.25 : 1.5;
    state.dpr = Math.min(cap, dpr || state.dpr || 1);
    canvas.width = Math.round(state.width * state.dpr);
    canvas.height = Math.round(state.height * state.dpr);
    gl.viewport(0, 0, canvas.width, canvas.height);
    updateDrawerOffset();
    wake();
  }
  resize(state.width, state.height, state.dpr);

  function computeCameraEye() {
    const cp = Math.cos(state.pitch), sp = Math.sin(state.pitch), cy = Math.cos(state.yaw), sy = Math.sin(state.yaw);
    state.eye[0] = state.target[0] + state.distance * cp * sy;
    state.eye[1] = state.target[1] + state.distance * sp;
    state.eye[2] = state.target[2] + state.distance * cp * cy;
    return state.eye;
  }

  function pickPointColor(vs, idx) {
    const t = state.tokens, cols = vs.columns;
    if (state.colorBy === "cluster") {
      const pal = t.clusterPalette || [[254, 222, 134]];
      return rgb01(pal[Math.abs(cols.c[idx] || 0) % pal.length]);
    }
    if (state.colorBy === "time") {
      const minTs = (vs.timeline && vs.timeline.min_ts) || 0, maxTs = (vs.timeline && vs.timeline.max_ts) || 0;
      const ts = (cols.ts && cols.ts[idx]) || 0;
      const r = maxTs > minTs && ts > 0 ? clamp((ts - minTs) / (maxTs - minTs), 0, 1) : 0.5;
      const a = rgb01(t.fact), b = rgb01(t.gold);
      return [a[0] + (b[0] - a[0]) * r, a[1] + (b[1] - a[1]) * r, a[2] + (b[2] - a[2]) * r];
    }
    if (state.colorBy === "emotion") {
      const em = (vs.emotion_dict || [])[cols.em[idx]] || "none";
      return rgb01(em === "warm" ? t.gold : em === "scar" ? t.danger : em === "vulnerable" ? t.external : t.text3);
    }
    const sc = (vs.scope_dict || [])[cols.s[idx]] || "unknown";
    return rgb01(sc === "private" ? t.private : sc === "group" ? t.group : sc === "personal" ? t.personal : t.external);
  }

  function resolveVectorNeighborIndices(vs, selIdx, providedNeighbors) {
    const mask = state.vectorMask, cols = vs.columns, out = [], seen = new Set([selIdx]);
    const pushIf = (idx) => {
      if (idx >= 0 && idx < vs.count && !seen.has(idx) && (!mask || mask[idx])) { seen.add(idx); out.push(idx); }
    };
    if (Array.isArray(providedNeighbors)) providedNeighbors.forEach(pushIf);
    if (out.length < 6 && Array.isArray(vs.knn_links)) {
      for (let i = 0; i < vs.knn_links.length && out.length < 8; i += 1) {
        const lk = vs.knn_links[i];
        pushIf(lk[0] === selIdx ? lk[1] : lk[1] === selIdx ? lk[0] : -1);
      }
    }
    if (out.length < 6 && vs.count > 1) {
      const fx = cols.x[selIdx], fy = cols.y[selIdx], fz = cols.z[selIdx] || 0, fc = cols.c[selIdx], cands = [];
      for (let i = 0; i < vs.count; i += 1) {
        if (seen.has(i) || (mask && !mask[i])) continue;
        const dx = cols.x[i] - fx, dy = cols.y[i] - fy, dz = (cols.z[i] || 0) - fz;
        cands.push([dx * dx + dy * dy + dz * dz + (cols.c[i] === fc ? 0 : 0.35), i]);
      }
      cands.sort((a, b) => a[0] - b[0]);
      for (let i = 0; i < cands.length && out.length < 8; i += 1) pushIf(cands[i][1]);
    }
    return out;
  }

  function buildAstrolabeRingSegments(outPos, outCol) {
    const t = state.tokens, rc = rgb01(t.accent), a = t.isLight ? 0.13 : 0.085, segs = 64, r = 1.20;
    for (let i = 0; i < segs; i += 1) {
      const a0 = (Math.PI * 2 * i) / segs, a1 = (Math.PI * 2 * (i + 1)) / segs;
      const c0 = Math.cos(a0) * r, s0 = Math.sin(a0) * r, c1 = Math.cos(a1) * r, s1 = Math.sin(a1) * r;
      outPos.push(c0, 0, s0, c1, 0, s1, c0, s0, 0, c1, s1, 0);
      outCol.push(rc[0], rc[1], rc[2], a, rc[0], rc[1], rc[2], a, rc[0], rc[1], rc[2], a * 0.65, rc[0], rc[1], rc[2], a * 0.65);
    }
  }

  function appendProbeSegments(outPos, outCol) {
    const pr = state.probeResult;
    if (!pr || !pr.probe_point || !Array.isArray(pr.hits)) return;
    const pp = pr.probe_point, gold = rgb01(state.tokens.gold), acc = rgb01(state.tokens.accent), hovId = state.probeHoverId;
    for (let i = 0; i < pr.hits.length; i += 1) {
      const h = pr.hits[i], isH = Boolean(hovId && h.memory_id === hovId), dim = hovId && !isH ? 0.32 : 1.0;
      const cA = isH ? [1, 0.96, 0.82, 0.98] : [gold[0], gold[1], gold[2], 0.94 * dim];
      const cB = isH ? [gold[0], gold[1], gold[2], 0.85] : [acc[0], acc[1], acc[2], 0.36 * dim];
      appendCurved3DArc(outPos, outCol, pp.x, pp.y, pp.z || 0, h.x, h.y, h.z || 0, cA, cB, isH ? 8 : 6, isH ? 0.17 : 0.14);
    }
  }

  function uploadPointBuffers(pos, col, sizes, alphas, kinds, meta) {
    state.pointCount = meta.length;
    state.pointPos = new Float32Array(pos);
    state.pointMeta = meta;
    [[pointPosBuf, state.pointPos], [pointColBuf, new Float32Array(col)], [pointSizeBuf, new Float32Array(sizes)], [pointAlphaBuf, new Float32Array(alphas)], [pointKindBuf, new Float32Array(kinds)]].forEach(([b, d]) => {
      gl.bindBuffer(gl.ARRAY_BUFFER, b); gl.bufferData(gl.ARRAY_BUFFER, d, gl.STATIC_DRAW);
    });
  }

  function uploadLineBuffers(lPos, lCol) {
    state.lineVertexCount = (lPos.length / 3) | 0;
    gl.bindBuffer(gl.ARRAY_BUFFER, linePosBuf); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(lPos), gl.STATIC_DRAW);
    gl.bindBuffer(gl.ARRAY_BUFFER, lineColBuf); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(lCol), gl.STATIC_DRAW);
  }

  function uploadVectorBuffers() {
    const vs = state.vectorData;
    if (!vs || !vs.count) { state.pointCount = 0; state.lineVertexCount = 0; return; }
    const cols = vs.columns, mask = state.vectorMask, n = vs.count, pos = [], col = [], sizes = [], alphas = [], kinds = [], meta = [];
    const hasSel = Boolean(state.selection && state.selection.kind === "memory"), selId = hasSel ? state.selection.id : "";
    let selIdx = hasSel && Number.isFinite(state.selection.index) ? state.selection.index : -1;
    if (hasSel && (selIdx < 0 || selIdx >= n || cols.id[selIdx] !== selId)) selIdx = cols.id.indexOf(selId);
    const focusNbrs = selIdx >= 0 ? resolveVectorNeighborIndices(vs, selIdx, state.selection.neighbors).slice(0, 6) : [];
    const nbrSet = new Set(focusNbrs), probeSet = state.probeResult ? state.probeResult.hitSet : null;
    const dimMode = Boolean(selIdx >= 0 || (probeSet && probeSet.size)), gold = rgb01(state.tokens.gold), isL = Boolean(state.tokens.isLight), pHov = state.probeHoverId;
    for (let i = 0; i < n; i += 1) {
      if (mask && !mask[i]) continue;
      const mid = cols.id[i], rgb = pickPointColor(vs, i), isPin = cols.d[i] === 4, isSel = i === selIdx, isNbr = nbrSet.has(i), isPH = Boolean(probeSet && probeSet.has(mid)), isPHov = Boolean(pHov && mid === pHov), imp = (cols.w[i] || 30) / 100;
      pos.push(cols.x[i], cols.y[i], cols.z[i] || 0);
      const c = isSel || isPHov ? gold : rgb;
      col.push(c[0], c[1], c[2]);
      sizes.push(isSel || isPHov ? 15.0 : isPH ? 11.5 : isNbr ? 8.2 : isPin ? 7.8 : 3.4 + imp * 3.2);
      alphas.push(isSel || isPHov || isPH ? 1.0 : isNbr ? 0.96 : dimMode ? (isL ? 0.20 : 0.17) : (isL ? 0.90 : 0.84));
      kinds.push(isSel || isPHov ? 2.0 : isPin ? 1.0 : 0.0);
      meta.push({ kind: "memory", id: mid, index: i, label: stripLeadingDate((cols.lbl && cols.lbl[i]) || mid), role: isSel || isPHov || isPH ? "focus" : isNbr ? "neighbor" : "normal", priority: isSel ? 240 : isPHov ? 235 : isPH ? 210 : isNbr ? 170 : (isPin ? 86 : 28) + (cols.w[i] || 0) * 0.4 });
    }
    uploadPointBuffers(pos, col, sizes, alphas, kinds, meta);
    const lPos = [], lCol = [];
    buildAstrolabeRingSegments(lPos, lCol);
    const links = vs.knn_links || [], acc = rgb01(state.tokens.accent);
    if (state.edgeDensity !== "focus" && links.length) {
      const lim = Math.min(links.length, state.edgeDensity === "all" ? 2600 : 700), la = (isL ? 0.14 : 0.11) * (dimMode ? 0.25 : 1.0);
      for (let i = 0; i < lim; i += 1) {
        const a = links[i][0], b = links[i][1];
        if (mask && (!mask[a] || !mask[b])) continue;
        lPos.push(cols.x[a], cols.y[a], cols.z[a] || 0, cols.x[b], cols.y[b], cols.z[b] || 0);
        lCol.push(acc[0], acc[1], acc[2], la, acc[0], acc[1], acc[2], la);
      }
    }
    if (selIdx >= 0 && focusNbrs.length) {
      const fx = cols.x[selIdx], fy = cols.y[selIdx], fz = cols.z[selIdx] || 0;
      const rH = isL ? [acc[0], acc[1], acc[2], 0.82] : [gold[0], gold[1], gold[2], 0.90];
      const rT = isL ? [acc[0], acc[1], acc[2], 0.34] : [acc[0], acc[1], acc[2], 0.42];
      for (let i = 0; i < focusNbrs.length; i += 1) {
        const nb = focusNbrs[i];
        appendCurved3DArc(lPos, lCol, fx, fy, fz, cols.x[nb], cols.y[nb], cols.z[nb] || 0, rH, rT, 7, 0.16);
      }
    }
    appendProbeSegments(lPos, lCol);
    uploadLineBuffers(lPos, lCol);
  }

  function uploadGraphBuffers() {
    const g = state.graphData;
    if (!g || !Array.isArray(g.nodes) || !g.nodes.length) { state.pointCount = 0; state.lineVertexCount = 0; return; }
    const vis = state.visibleNodeIds, t = state.tokens, selId = state.selection && state.selection.kind === "node" ? state.selection.id : "", selNbrs = new Set();
    if (selId) for (const e of g.edges || []) { if (e.source === selId) selNbrs.add(e.target); else if (e.target === selId) selNbrs.add(e.source); }
    const pos = [], col = [], sizes = [], alphas = [], kinds = [], meta = [], nodePos = new Map();
    for (const n of g.nodes) {
      if (vis && !vis.has(n.id)) continue;
      const x = n.x || 0, y = n.y || 0, z = n.z || 0;
      nodePos.set(n.id, [x, y, z]);
      const ld = Math.log2(1 + Math.max(0, Number(n.degree || 0)));
      let rgb = rgb01(t.accent), kind = 0.0, sz = 5.6 + ld * 1.1;
      if (n.node_type === "bot") { kind = 2.0; sz = 13.5; }
      else if (n.node_type === "person") { rgb = rgb01((n.person_weight || 0) >= 65 ? t.gold : t.personal); kind = (n.person_weight || 0) >= 35 ? 2.0 : 0.0; sz = 7.2 + ((n.person_weight || 0) / 100) * 5.2 + ld * 0.6; }
      else if (n.node_type === "topic") { rgb = rgb01(t.gold); kind = 3.0; sz = 5.4 + ld * 1.25; }
      else if (n.node_type === "group") { rgb = rgb01(t.group); kind = 2.0; sz = 9.8 + ld * 0.6; }
      else { rgb = rgb01(t.fact); sz = 5.0 + ld * 0.7; }
      const isSel = n.id === selId, isNbr = selNbrs.has(n.id);
      pos.push(x, y, z); col.push(rgb[0], rgb[1], rgb[2]);
      sizes.push(isSel ? Math.max(sz * 1.38, 14.5) : isNbr ? sz * 1.15 : sz);
      alphas.push(selId ? (isSel ? 1.0 : isNbr ? 0.96 : 0.18) : 0.92);
      kinds.push(isSel ? 2.0 : kind);
      meta.push({ kind: "node", id: n.id, data: n, label: stripLeadingDate(n.label || n.id), role: isSel ? "focus" : isNbr ? "neighbor" : "normal", priority: (isSel ? 240 : isNbr ? 172 : 58) + (n.person_weight || 0) * 0.4 + (n.degree || 0) });
    }
    uploadPointBuffers(pos, col, sizes, alphas, kinds, meta);
    const lPos = [], lCol = [];
    buildAstrolabeRingSegments(lPos, lCol);
    const gold = rgb01(t.gold), acc = rgb01(t.accent), muted = rgb01(t.isLight ? t.text2 : t.accent);
    let fRay = 0;
    for (const e of g.edges || []) {
      const a = nodePos.get(e.source), b = nodePos.get(e.target);
      if (!a || !b) continue;
      const isF = Boolean(selId && (e.source === selId || e.target === selId));
      if (state.edgeDensity === "focus" && !isF) continue;
      if (isF && fRay < 16) {
        fRay += 1;
        appendCurved3DArc(lPos, lCol, a[0], a[1], a[2], b[0], b[1], b[2], t.isLight ? [acc[0], acc[1], acc[2], 0.84] : [gold[0], gold[1], gold[2], 0.90], t.isLight ? [acc[0], acc[1], acc[2], 0.44] : [acc[0], acc[1], acc[2], 0.50], 6, 0.14);
      } else {
        const la = (t.isLight ? 0.16 : 0.12) * (selId ? 0.22 : 1.0);
        appendCurved3DArc(lPos, lCol, a[0], a[1], a[2], b[0], b[1], b[2], [muted[0], muted[1], muted[2], la], [muted[0], muted[1], muted[2], la], 3, 0.10);
      }
    }
    uploadLineBuffers(lPos, lCol);
  }

  function updateDomLabels(nowMs) {
    const layer = opts.overlayLabels;
    if (!layer || nowMs - state.lastLabelMs < 110) return;
    state.lastLabelMs = nowMs;
    const hasFocus = Boolean(state.selection || (state.probeResult && state.probeResult.hits && state.probeResult.hits.length));
    const candidates = [];
    if (state.mode === "vector" && state.vectorData && Array.isArray(state.vectorData.clusters)) {
      for (const cl of state.vectorData.clusters) {
        const p = projectPoint3D(cl.cx, cl.cy, cl.cz || 0, state.mvp, state.width, state.height);
        if (p) candidates.push({ text: cl.label, sx: p.sx, sy: p.sy - 8, priority: (hasFocus ? 60 : 125) + Math.min(25, cl.count / 12), cls: "is-cluster", opacity: hasFocus ? 0.32 : 0.94 });
      }
    }
    const stride = state.pointCount > 480 ? Math.ceil(state.pointCount / 360) : 1, maxCh = state.mode === "graph" ? 12 : 14;
    for (let i = 0; i < state.pointCount; i += 1) {
      const m = state.pointMeta[i];
      if (!m || (m.role === "normal" && (state.selection || i % stride !== 0 || m.priority < 64))) continue;
      const p = projectPoint3D(state.pointPos[i * 3], state.pointPos[i * 3 + 1], state.pointPos[i * 3 + 2], state.mvp, state.width, state.height);
      if (!p) continue;
      const txt = m.label.length > maxCh ? m.label.slice(0, maxCh) + "…" : m.label;
      candidates.push({ text: txt, sx: p.sx, sy: p.sy - 11, priority: m.priority, cls: m.role === "focus" ? "is-focus" : m.role === "neighbor" ? "is-neighbor" : "", opacity: m.role === "normal" && hasFocus ? 0.28 : 1.0 });
    }
    candidates.sort((a, b) => b.priority - a.priority);
    const placed = [], chosen = [], maxLabels = state.selection ? (state.mode === "graph" ? 16 : 7) : (state.width < 640 ? 12 : 18);
    for (let i = 0; i < candidates.length && placed.length < maxLabels; i += 1) {
      const c = candidates[i];
      if (c.sx < 40 || c.sx > state.width - 40 || c.sy < 60 || c.sy > state.height - 60) continue;
      const wBox = Math.min(156, c.text.length * 10 + 20);
      const tryPlace = (yPos) => {
        const box = { x1: c.sx - wBox * 0.5 - 4, y1: yPos - 21, x2: c.sx + wBox * 0.5 + 4, y2: yPos + 4 };
        return placed.some((p) => !(box.x2 < p.x1 || box.x1 > p.x2 || box.y2 < p.y1 || box.y1 > p.y2)) ? null : box;
      };
      let drawY = c.sy, box = tryPlace(drawY);
      if (!box && c.cls === "is-neighbor") {
        for (const off of [28, -22, 46]) { drawY = c.sy + off; box = tryPlace(drawY); if (box) break; }
      }
      if (!box) continue;
      placed.push(box);
      chosen.push({ text: c.text, cls: c.cls, sx: c.sx, sy: drawY, op: c.opacity.toFixed(2) });
    }
    // Pooled GPU-composited translate3d spans (ZERO innerHTML thrashing & ZERO layout reads!)
    if (typeof document !== "undefined" && typeof layer.appendChild === "function") {
      const pool = state.labelPool;
      for (let i = 0; i < chosen.length; i += 1) {
        const ch = chosen[i];
        let slot = pool[i];
        if (!slot) {
          const el = document.createElement("span");
          layer.appendChild(el);
          slot = { el, text: "", cls: "", rx: -9999, ry: -9999, op: "", vis: false };
          pool.push(slot);
        }
        const fullCls = "atlas-label-chip" + (ch.cls ? " " + ch.cls : "");
        if (slot.cls !== fullCls) { slot.el.className = fullCls; slot.cls = fullCls; }
        if (slot.text !== ch.text) { slot.el.textContent = ch.text; slot.text = ch.text; }
        if (slot.op !== ch.op) { slot.el.style.opacity = ch.op; slot.op = ch.op; }
        if (!slot.vis) { slot.el.style.display = ""; slot.vis = true; }
        if (Math.abs(ch.sx - slot.rx) >= 0.75 || Math.abs(ch.sy - slot.ry) >= 0.75) {
          slot.rx = ch.sx; slot.ry = ch.sy;
          slot.el.style.transform = "translate3d(" + ch.sx.toFixed(1) + "px," + ch.sy.toFixed(1) + "px,0) translate(-50%,-100%)";
        }
      }
      for (let i = chosen.length; i < pool.length; i += 1) {
        if (pool[i].vis) { pool[i].el.style.display = "none"; pool[i].vis = false; }
      }
      return;
    }
    const frag = [];
    for (let i = 0; i < chosen.length; i += 1) {
      const ch = chosen[i];
      const safe = String(ch.text || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
      frag.push('<span class="atlas-label-chip' + (ch.cls ? " " + ch.cls : "") + '" style="transform:translate3d(' + ch.sx.toFixed(1) + "px," + ch.sy.toFixed(1) + "px,0) translate(-50%,-100%);opacity:" + ch.op + '">' + safe + "</span>");
    }
    layer.innerHTML = frag.join("");
  }

  function needsFrame() {
    if (state.disposed) return 0;
    const vel = Math.abs(state.targetYaw - state.yaw) + Math.abs(state.targetPitch - state.pitch) + Math.abs(state.targetDist - state.distance);
    if (state.flyAnim || state.dragging || vel > 1e-5) return 1;
    if (state.motionEnabled && !state.reducedMotion && !state.hoveringHit && !state.selection) return 33;
    return 0;
  }

  function render(nowMs) {
    if (state.disposed) return;
    const dt = state.lastRenderMs > 0 ? clamp((nowMs - state.lastRenderMs) / 1000, 0, 0.05) : 0;
    state.lastRenderMs = nowMs;
    if (state.flyAnim) {
      const a = state.flyAnim, p = clamp((nowMs - a.startMs) / a.durationMs, 0, 1), e = easeOutQuint(p);
      state.target[0] = a.fromT[0] + (a.toT[0] - a.fromT[0]) * e;
      state.target[1] = a.fromT[1] + (a.toT[1] - a.fromT[1]) * e;
      state.target[2] = a.fromT[2] + (a.toT[2] - a.fromT[2]) * e;
      state.distance = state.targetDist = a.fromD + (a.toD - a.fromD) * e;
      if (p >= 1) state.flyAnim = null;
    } else {
      const damp = state.reducedMotion ? 1 : 1 - Math.exp(-Math.max(dt, 0.016) * 10.5);
      state.yaw += (state.targetYaw - state.yaw) * damp;
      state.pitch += (state.targetPitch - state.pitch) * damp;
      state.distance += (state.targetDist - state.distance) * damp;
      if (Math.abs(state.targetYaw - state.yaw) < 1e-6) state.yaw = state.targetYaw;
      if (Math.abs(state.targetPitch - state.pitch) < 1e-6) state.pitch = state.targetPitch;
      if (Math.abs(state.targetDist - state.distance) < 1e-6) state.distance = state.targetDist;
      if (state.motionEnabled && !state.reducedMotion && !state.dragging && !state.hoveringHit && !state.selection) {
        const dYaw = dt * 0.013;
        state.yaw += dYaw;
        state.targetYaw += dYaw;
      }
    }
    const eye = computeCameraEye(), isLight = Boolean(state.tokens && state.tokens.isLight);
    perspectiveMatrix(Math.PI / 3.4, state.width / Math.max(1, state.height), 0.05, 40.0, state.drawerOffX, state.drawerOffY, state.projMat);
    lookAtMatrix(eye, state.target, state.up3, state.viewMat);
    mulMat4(state.projMat, state.viewMat, state.mvp);
    gl.clearColor(0, 0, 0, 0);
    gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    gl.enable(gl.BLEND); gl.enable(gl.DEPTH_TEST); gl.depthFunc(gl.LEQUAL);
    const hasSep = typeof gl.blendFuncSeparate === "function" && gl.ONE !== undefined;
    const setNormalBlend = () => hasSep ? gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA) : gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
    if (state.lineVertexCount > 0) {
      gl.depthMask(false); setNormalBlend(); gl.useProgram(lineProg);
      gl.uniformMatrix4fv(lineLocs.uMVP, false, state.mvp); gl.uniform3fv(lineLocs.uCamPos, eye); gl.uniform1f(lineLocs.uLodDist, Math.max(3.8, state.distance * 2.3));
      gl.bindVertexArray(lineVao); gl.drawArrays(gl.LINES, 0, state.lineVertexCount); gl.bindVertexArray(null); gl.depthMask(true);
    }
    if (state.pointCount > 0) {
      gl.depthMask(false);
      if (!isLight) { if (hasSep) gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE, gl.ONE, gl.ONE_MINUS_SRC_ALPHA); else if (gl.ONE !== undefined) gl.blendFunc(gl.SRC_ALPHA, gl.ONE); else setNormalBlend(); } else setNormalBlend();
      gl.useProgram(pointProg);
      gl.uniformMatrix4fv(pointLocs.uMVP, false, state.mvp); gl.uniform1f(pointLocs.uDpr, state.dpr); gl.uniform1f(pointLocs.uTime, nowMs * 0.001);
      gl.uniform1f(pointLocs.uPointScale, isLight ? 1.68 : 1.88); gl.uniform1f(pointLocs.uIsLight, isLight ? 1.0 : 0.0);
      gl.uniform3fv(pointLocs.uAccent, state.accent3); gl.uniform3fv(pointLocs.uSurface, state.surface3);
      gl.bindVertexArray(pointVao); gl.drawArrays(gl.POINTS, 0, state.pointCount); gl.bindVertexArray(null); gl.depthMask(true);
    }
    updateDomLabels(nowMs);
  }

  function pickAtScreen(sx, sy, tol) {
    const r = tol || 14;
    let best = null, bestSc = Infinity;
    for (let i = 0; i < state.pointCount; i += 1) {
      const p = projectPoint3D(state.pointPos[i * 3], state.pointPos[i * 3 + 1], state.pointPos[i * 3 + 2], state.mvp, state.width, state.height);
      if (!p) continue;
      const d = Math.hypot(p.sx - sx, p.sy - sy);
      if (d <= r && d + p.depth * 0.6 < bestSc) { bestSc = d + p.depth * 0.6; best = state.pointMeta[i]; }
    }
    return best;
  }

  const cleanup = [];
  const listen = (el, evt, fn, o) => { if (!el || typeof el.addEventListener !== "function") return; el.addEventListener(evt, fn, o); cleanup.push(() => el.removeEventListener(evt, fn, o)); };
  const relXY = (ev) => { const r = canvas.getBoundingClientRect ? canvas.getBoundingClientRect() : { left: 0, top: 0 }; return [ev.clientX - r.left, ev.clientY - r.top]; };

  listen(canvas, "webglcontextlost", (ev) => { ev.preventDefault(); if (typeof opts.onContextLost === "function") opts.onContextLost(); });
  listen(canvas, "contextmenu", (ev) => ev.preventDefault());
  listen(canvas, "pointerleave", () => { if (state.hoveringHit) { state.hoveringHit = false; canvas.classList && canvas.classList.remove("is-hovering"); wake(); } });
  listen(canvas, "pointerdown", (ev) => {
    canvas.setPointerCapture && canvas.setPointerCapture(ev.pointerId);
    state.flyAnim = null;
    const [sx, sy] = relXY(ev);
    state.activePointers.set(ev.pointerId, { x: sx, y: sy });
    if (state.activePointers.size === 2) {
      const pts = Array.from(state.activePointers.values());
      state.pinchDist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
      return;
    }
    state.dragging = true; state.panMode = ev.button === 2 || ev.shiftKey; state.moved = false;
    state.startX = state.lastX = sx; state.startY = state.lastY = sy;
    canvas.classList && canvas.classList.add("is-dragging");
  });
  listen(canvas, "pointermove", (ev) => {
    const [sx, sy] = relXY(ev);
    if (state.activePointers.has(ev.pointerId)) state.activePointers.set(ev.pointerId, { x: sx, y: sy });
    if (state.activePointers.size === 2) {
      const pts = Array.from(state.activePointers.values()), nd = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
      if (state.pinchDist > 8 && nd > 8) { state.targetDist = clamp(state.targetDist * (state.pinchDist / nd), 0.55, 12.0); wake(); }
      state.pinchDist = nd; state.moved = true; return;
    }
    if (state.dragging) {
      const dx = sx - state.lastX, dy = sy - state.lastY;
      if (Math.hypot(sx - state.startX, sy - state.startY) > 4) state.moved = true;
      if (state.panMode) {
        const ps = state.distance * 0.0019;
        state.target[0] -= Math.cos(state.yaw) * dx * ps; state.target[2] += Math.sin(state.yaw) * dx * ps; state.target[1] += dy * ps;
      } else {
        state.targetYaw -= dx * 0.0042; state.targetPitch = clamp(state.targetPitch + dy * 0.0042, -1.42, 1.42);
      }
      state.lastX = sx; state.lastY = sy; wake(); return;
    }
    const now = typeof performance !== "undefined" ? performance.now() : Date.now();
    if (now - state.lastPickMs < 36) return;
    state.lastPickMs = now;
    const hit = pickAtScreen(sx, sy, ev.pointerType === "touch" ? 18 : 11);
    const wasHit = state.hoveringHit;
    state.hoveringHit = Boolean(hit);
    if (state.hoveringHit && !wasHit) state.targetYaw = state.yaw;
    else if (!state.hoveringHit && wasHit) wake();
    canvas.classList && canvas.classList.toggle("is-hovering", state.hoveringHit);
    if (typeof opts.onHover === "function") opts.onHover(hit, sx, sy);
  });
  const endPtr = (ev) => {
    state.activePointers.delete(ev.pointerId);
    if (state.activePointers.size < 2) state.pinchDist = 0;
    if (!state.dragging) return;
    const moved = state.moved, [sx, sy] = relXY(ev);
    state.dragging = false;
    canvas.classList && canvas.classList.remove("is-dragging");
    if (!moved && typeof opts.onSelect === "function") opts.onSelect(pickAtScreen(sx, sy, ev.pointerType === "touch" ? 18 : 12));
    wake();
  };
  listen(canvas, "pointerup", endPtr);
  listen(canvas, "pointercancel", endPtr);
  listen(canvas, "wheel", (ev) => {
    ev.preventDefault(); state.flyAnim = null;
    state.targetDist = clamp(state.targetDist * Math.exp(ev.deltaY * 0.00085), 0.55, 12.0);
    wake();
  }, { passive: false });

  const uploadActive = () => { if (state.mode === "vector") uploadVectorBuffers(); else uploadGraphBuffers(); wake(); };
  return {
    resize, render, needsFrame,
    setMotionEnabled(enabled) { state.motionEnabled = Boolean(enabled); if (!state.motionEnabled) state.targetYaw = state.yaw; wake(); },
    getOrbitState() { return { yaw: state.yaw, pitch: state.pitch, distance: state.distance, hoveringHit: state.hoveringHit, motionEnabled: state.motionEnabled }; },
    setTokens(tokens, stageTheme) {
      state.tokens = tokens;
      if (stageTheme) state.stageTheme = stageTheme;
      else if (tokens) state.stageTheme = tokens.isLight ? "light" : "dark";
      syncTokenUniforms(); uploadActive();
    },
    setEdgeDensity(d) { state.edgeDensity = d || "backbone"; uploadActive(); },
    setVectorData(vs, mask, colorBy) { state.mode = "vector"; state.vectorData = vs; state.vectorMask = mask; state.colorBy = colorBy || "cluster"; uploadVectorBuffers(); wake(); },
    updateFilterMask(mask, colorBy) { state.vectorMask = mask; if (colorBy) state.colorBy = colorBy; if (state.mode === "vector") uploadVectorBuffers(); wake(); },
    setGraphData(graph, visibleIds) {
      state.mode = "graph"; state.graphData = graph; state.visibleNodeIds = visibleIds;
      uploadGraphBuffers(); wake();
      if (worker && graph && Array.isArray(graph.nodes) && graph.nodes.length >= 4 && graph.nodes.length <= 2000) {
        const gen = ++state.workerGen, n = graph.nodes.length, pos = new Float32Array(n * 3), idxMap = new Map(), eIdx = [];
        for (let i = 0; i < n; i += 1) { pos[i * 3] = graph.nodes[i].x || 0; pos[i * 3 + 1] = graph.nodes[i].y || 0; pos[i * 3 + 2] = graph.nodes[i].z || 0; idxMap.set(graph.nodes[i].id, i); }
        for (const e of graph.edges || []) { const a = idxMap.get(e.source), b = idxMap.get(e.target); if (a !== undefined && b !== undefined) eIdx.push(a, b); }
        const ea = new Int32Array(eIdx);
        worker.postMessage({ generation: gen, positions: pos, edges: ea }, [pos.buffer, ea.buffer]);
      }
    },
    setSelection(sel) { state.selection = sel; if (sel) state.targetYaw = state.yaw; updateDrawerOffset(); uploadActive(); },
    setProbeResult(pr) { state.probeResult = pr; if (!pr) state.probeHoverId = ""; if (state.mode === "vector") uploadVectorBuffers(); wake(); },
    setProbeHover(memId) { const next = memId || ""; if (state.probeHoverId === next) return; state.probeHoverId = next; state.lastLabelMs = 0; if (state.mode === "vector") uploadVectorBuffers(); wake(); },
    flyTo(wx, wy, wz, targetZoom) {
      const td = clamp(3.2 / Math.max(0.5, targetZoom || 1.8), 0.72, 6.0);
      if (state.reducedMotion) { state.flyAnim = null; state.target = [wx || 0, wy || 0, wz || 0]; state.distance = state.targetDist = td; wake(); return; }
      state.flyAnim = { fromT: state.target.slice(), toT: [wx || 0, wy || 0, wz || 0], fromD: state.distance, toD: td, startMs: performance.now(), durationMs: 720 };
      wake();
    },
    resetCamera() { state.flyAnim = null; state.target = [0, 0, 0]; state.distance = state.targetDist = 3.15; state.yaw = state.targetYaw = 0.48; state.pitch = state.targetPitch = 0.34; wake(); },
    dispose() {
      if (state.disposed) return;
      state.disposed = true;
      while (cleanup.length) { try { cleanup.pop()(); } catch (_) {} }
      if (worker) { try { worker.terminate(); } catch (_) {} }
      state.labelPool = [];
      if (opts.overlayLabels) opts.overlayLabels.innerHTML = "";
      try {
        [pointPosBuf, pointColBuf, pointSizeBuf, pointAlphaBuf, pointKindBuf, linePosBuf, lineColBuf].forEach((b) => gl.deleteBuffer(b));
        gl.deleteVertexArray(pointVao); gl.deleteVertexArray(lineVao); gl.deleteProgram(pointProg); gl.deleteProgram(lineProg);
        const ext = gl.getExtension("WEBGL_lose_context");
        if (ext && typeof ext.loseContext === "function") ext.loseContext();
      } catch (_) {}
      state.pointPos = new Float32Array(0); state.pointMeta = []; state.vectorData = null; state.graphData = null;
    },
  };
}

const MemoryAtlas3D = { create, perspectiveMatrix, lookAtMatrix, mulMat4, projectPoint3D, POINT_VERT_SRC, POINT_FRAG_SRC, LINE_VERT_SRC, LINE_FRAG_SRC };
if (typeof window !== "undefined") window.MemoryAtlas3D = MemoryAtlas3D;
export default MemoryAtlas3D;

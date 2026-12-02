/* ============================================================
   记忆星图 · Memory Atlas — Native WebGL2 3D Engine (Clean-Room MIT)
   ============================================================ */

const POINT_VERT_SRC = `#version 300 es
precision highp float;
layout(location=0) in vec3 aPos;
layout(location=1) in vec3 aColor;
layout(location=2) in float aSize;
layout(location=3) in float aAlpha;
layout(location=4) in float aKind;
uniform mat4 uMVP;
uniform float uDpr,uTime,uPointScale;
out vec3 vColor;
out float vAlpha,vKind,vDepth;
void main(){
  vec4 clip=uMVP*vec4(aPos,1.0);
  gl_Position=clip;
  float w=max(0.08,clip.w);
  float pulse=(aKind>0.5&&aKind<2.5)?(1.0+0.06*sin(uTime*2.8+aPos.x*5.0+aPos.y*3.0)):1.0;
  float px=aSize*uPointScale*uDpr*pulse*clamp(pow(2.6/w,0.28),0.58,1.68);
  float lo=(aKind>1.5&&aKind<2.5)?5.5*uDpr:(aKind>0.5?3.8*uDpr:2.0*uDpr);
  float hi=(aKind>1.5&&aKind<2.5)?17.5*uDpr:(aKind>0.5?11.5*uDpr:6.2*uDpr);
  gl_PointSize=clamp(px,lo,hi);
  vColor=aColor;
  vAlpha=aAlpha*smoothstep(0.03,0.14,clip.w);
  vKind=aKind;
  vDepth=clamp(1.06-(w-0.5)*0.11,0.34,1.0);
}`;

const POINT_FRAG_SRC = `#version 300 es
precision highp float;
in vec3 vColor;
in float vAlpha,vKind,vDepth;
uniform float uIsLight;
uniform vec3 uAccent,uSurface;
out vec4 outColor;
void main(){
  if(vAlpha<=0.01)discard;
  vec2 uv=gl_PointCoord*2.0-1.0;
  float d=length(uv);
  if(d>1.0)discard;
  vec3 col=vColor,warm=vec3(1.0,0.98,0.92);
  float a=0.0,L=uIsLight;
  if(vKind>2.5){
    if(L>0.5){
      float f=1.0-smoothstep(0.32,0.72,d),rm=(1.0-smoothstep(0.68,0.82,d))*smoothstep(0.50,0.64,d);
      col=mix(vColor,uSurface,clamp((1.0-smoothstep(0.0,0.34,d))*0.28,0.0,1.0));a=max(f*0.78,rm*0.36);
    }else{
      float c=1.0-smoothstep(0.24,0.54,d),h=exp(-d*d*9.5)*0.24;
      float g=(exp(-abs(uv.x)*14.0-abs(uv.y)*3.4)+exp(-abs(uv.y)*14.0-abs(uv.x)*3.4))*0.34;
      col=mix(vColor,warm,clamp(c*0.52,0.0,1.0));
      a=max(c*0.96,h+g*(1.0-smoothstep(0.18,0.92,d)));
    }
  }else if(vKind>1.5){
    if(L>0.5){
      float c=1.0-smoothstep(0.38,0.56,d),w1=(1.0-smoothstep(0.52,0.62,d))*smoothstep(0.36,0.46,d),r2=(1.0-smoothstep(0.84,0.96,d))*smoothstep(0.70,0.80,d);
      col=mix(mix(vColor,uAccent,r2*0.18),uSurface,clamp(w1*0.92,0.0,1.0));a=max(c*0.96,max(w1*0.94,r2*0.44));
    }else{
      float c=1.0-smoothstep(0.24,0.44,d),h=exp(-d*d*8.0)*0.22;
      float r1=(1.0-smoothstep(0.60,0.68,d))*smoothstep(0.50,0.57,d);
      float r2=(1.0-smoothstep(0.88,0.96,d))*smoothstep(0.78,0.85,d);
      col=mix(vColor,warm,clamp(c*0.52+r1*0.35,0.0,1.0));
      a=max(c,max(r1*0.92,r2*0.62))+h;
    }
  }else if(vKind>0.5){
    float nd=exp(-min(abs(uv.x),abs(uv.y))*16.0-d*2.8),c=1.0-smoothstep(0.18,0.44,d),h=L>0.5?exp(-d*d*5.5)*0.12:exp(-d*d*9.5)*0.22;
    a=clamp(max(c,nd*0.85)+h,0.0,1.0);
    if(a<0.025)discard;
    col=mix(vColor,L>0.5?uSurface:warm,clamp(c*(L>0.5?0.62:0.56),0.0,1.0));
  }else{
    if(L>0.5){
      float f=1.0-smoothstep(0.32,0.72,d),sp=(1.0-smoothstep(0.0,0.34,d))*0.38;
      col=mix(vColor,uSurface,sp);a=f*0.86;
    }else{
      float c=1.0-smoothstep(0.24,0.56,d),h=exp(-d*d*11.5)*0.22;
      col=mix(vColor,warm,clamp(c*0.42,0.0,1.0));
      a=max(c*0.94,h);
    }
  }
  outColor=vec4(col,clamp(a*vAlpha*vDepth,0.0,1.0));
}`;

const LINE_VERT_SRC = `#version 300 es
precision highp float;
layout(location=0) in vec3 aPos;
layout(location=1) in vec4 aColor;
uniform mat4 uMVP;
uniform vec3 uCamPos;
uniform float uLodDist;
out vec4 vColor;
void main(){
  gl_Position=uMVP*vec4(aPos,1.0);
  float lod=clamp(1.24-distance(aPos,uCamPos)/max(1.0,uLodDist),0.22,1.0);
  vColor=vec4(aColor.rgb,aColor.a*lod);
}`;

const LINE_FRAG_SRC = `#version 300 es
precision highp float;
in vec4 vColor;
out vec4 outColor;
void main(){if(vColor.a<=0.01)discard;outColor=vColor;}`;

export function perspectiveMatrix(fovRad, aspect, near, far, offsetX = 0, offsetY = 0, out) {
  const f = 1 / Math.tan(fovRad * 0.5), nf = 1 / (near - far), m = out || new Float32Array(16);
  if (out) m.fill(0);
  m[0] = f / Math.max(0.05, aspect); m[5] = f; m[8] = offsetX; m[9] = offsetY;
  m[10] = (far + near) * nf; m[11] = -1; m[14] = 2 * far * near * nf;
  return m;
}

export function lookAtMatrix(eye, target, up, out) {
  let zx = eye[0] - target[0], zy = eye[1] - target[1], zz = eye[2] - target[2], l = Math.hypot(zx, zy, zz) || 1;
  zx /= l; zy /= l; zz /= l;
  let xx = up[1] * zz - up[2] * zy, xy = up[2] * zx - up[0] * zz, xz = up[0] * zy - up[1] * zx;
  l = Math.hypot(xx, xy, xz) || 1; xx /= l; xy /= l; xz /= l;
  const yx = zy * xz - zz * xy, yy = zz * xx - zx * xz, yz = zx * xy - zy * xx, m = out || new Float32Array(16);
  m[0] = xx; m[1] = yx; m[2] = zx; m[3] = 0; m[4] = xy; m[5] = yy; m[6] = zy; m[7] = 0;
  m[8] = xz; m[9] = yz; m[10] = zz; m[11] = 0;
  m[12] = -(xx * eye[0] + xy * eye[1] + xz * eye[2]);
  m[13] = -(yx * eye[0] + yy * eye[1] + yz * eye[2]);
  m[14] = -(zx * eye[0] + zy * eye[1] + zz * eye[2]);
  m[15] = 1;
  return m;
}

export function mulMat4(a, b, target) {
  const o = target || new Float32Array(16);
  for (let c = 0; c < 4; c += 1) {
    const k = c * 4, b0 = b[k], b1 = b[k + 1], b2 = b[k + 2], b3 = b[k + 3];
    o[k] = a[0] * b0 + a[4] * b1 + a[8] * b2 + a[12] * b3;
    o[k + 1] = a[1] * b0 + a[5] * b1 + a[9] * b2 + a[13] * b3;
    o[k + 2] = a[2] * b0 + a[6] * b1 + a[10] * b2 + a[14] * b3;
    o[k + 3] = a[3] * b0 + a[7] * b1 + a[11] * b2 + a[15] * b3;
  }
  return o;
}

export function projectPoint3D(x, y, z, mvp, width, height) {
  const cw = mvp[3] * x + mvp[7] * y + mvp[11] * z + mvp[15];
  if (cw <= 0.02) return null;
  const cx = mvp[0] * x + mvp[4] * y + mvp[8] * z + mvp[12];
  const cy = mvp[1] * x + mvp[5] * y + mvp[9] * z + mvp[13];
  const ndcZ = (mvp[2] * x + mvp[6] * y + mvp[10] * z + mvp[14]) / cw;
  if (ndcZ < -1 || ndcZ > 1) return null;
  return { sx: ((cx / cw) * 0.5 + 0.5) * width, sy: (0.5 - (cy / cw) * 0.5) * height, depth: cw };
}

function createInline3DLayoutWorker() {
  if (typeof Worker !== "function" || typeof Blob !== "function" || typeof URL === "undefined" || typeof URL.createObjectURL !== "function") return null;
  const code = `self.onmessage=function(ev){var m=ev.data||{},g=m.generation||0,p=m.positions,e=m.edges;if(!p||!p.length){self.postMessage({generation:g,positions:p});return;}var n=Math.floor(p.length/3),o=new Float32Array(p),st=n<=400?16:9,ec=e?Math.floor(e.length/2):0;for(var s=0;s<st;s++){var lr=0.14*(1-s/(st+2));for(var k=0;k<ec;k++){var a=e[k*2]*3,b=e[k*2+1]*3,dx=o[b]-o[a],dy=o[b+1]-o[a+1],dz=o[b+2]-o[a+2],d=Math.sqrt(dx*dx+dy*dy+dz*dz)+0.01,pl=(d-0.3)*0.055*lr,fx=dx/d*pl,fy=dy/d*pl,fz=dz/d*pl;o[a]+=fx;o[a+1]+=fy;o[a+2]+=fz;o[b]-=fx;o[b+1]-=fy;o[b+2]-=fz;}var sk=Math.min(8,Math.max(1,n-1));for(var i=0;i<n;i++){var ix=o[i*3],iy=o[i*3+1],iz=o[i*3+2],rx=0,ry=0,rz=0;for(var q=0;q<sk;q++){var j=(i*37+q*97+s*13+1)%n;if(j===i)continue;var ddx=ix-o[j*3],ddy=iy-o[j*3+1],ddz=iz-o[j*3+2],iv=0.014/(ddx*ddx+ddy*ddy+ddz*ddz+0.05);rx+=ddx*iv;ry+=ddy*iv;rz+=ddz*iv;}o[i*3]=(ix+rx*lr)*0.992;o[i*3+1]=(iy+ry*lr)*0.992;o[i*3+2]=(iz+rz*lr)*0.992;}}self.postMessage({generation:g,positions:o},[o.buffer]);};`;
  try { const u = URL.createObjectURL(new Blob([code], { type: "application/javascript" })), w = new Worker(u); URL.revokeObjectURL(u); return w; } catch (_) { return null; }
}

function compileProgram(gl, vSrc, fSrc) {
  const mk = (tp, src) => {
    const sh = gl.createShader(tp);
    if (!sh) throw new Error("无法创建 WebGL2 着色器");
    gl.shaderSource(sh, src); gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      const info = String(gl.getShaderInfoLog(sh) || "").trim(), lost = typeof gl.isContextLost === "function" && gl.isContextLost();
      if (typeof console !== "undefined" && console.warn) console.warn("[MemoryAtlas3D] shader compile failed:", tp === gl.VERTEX_SHADER ? "VERTEX" : "FRAGMENT", info || (lost ? "(context lost)" : "(empty log)"));
      gl.deleteShader(sh);
      throw new Error(lost ? "WebGL2 上下文已失效" : info || "shader compile error");
    }
    return sh;
  };
  const vs = mk(gl.VERTEX_SHADER, vSrc), fs = mk(gl.FRAGMENT_SHADER, fSrc), p = gl.createProgram();
  gl.attachShader(p, vs); gl.attachShader(p, fs); gl.linkProgram(p);
  gl.deleteShader(vs); gl.deleteShader(fs);
  if (!gl.getProgramParameter(p, gl.LINK_STATUS)) {
    const info = String(gl.getProgramInfoLog(p) || "").trim();
    if (typeof console !== "undefined" && console.warn) console.warn("[MemoryAtlas3D] program link failed:", info || "(empty log)");
    gl.deleteProgram(p);
    throw new Error(info || "program link error");
  }
  return p;
}

const rgb01 = (a) => (Array.isArray(a) && a.length >= 3 ? [a[0] / 255, a[1] / 255, a[2] / 255] : [0.78, 0.86, 0.96]);
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
const easeOutQuint = (t) => { const i = 1 - clamp(t, 0, 1); return 1 - i * i * i * i * i; };
const cleanDisplayLabel = (s) => { const b = String(s || "").replace(/^(?:[\[\(【]?\s*(?:在\s*)?(?:\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}[日号]?|\d{1,2}[-/.月]\d{1,2}[日号]?)(?:\s*(?:凌晨|清晨|早上|上午|中午|下午|傍晚|晚上|深夜|半夜|夜间|晚间))?(?:\s*\d{1,2}(?::\d{2}(?::\d{2})?|[点时](?:\d{1,2}分?|半|多|左右)?))?\s*[\]\)】]?[\s,，:：、\-—·]+)+/u, "").trim(); return b.replace(/\s*[\(（]\s*\d{5,}(?:[….·]*|\s*)\s*[\)）]\s*/g, " ").replace(/\s{2,}/g, " ").trim() || b || String(s || "").trim(); };

function appendArc(oP, oC, ax, ay, az, bx, by, bz, cA, cB, segs, bowF) {
  const n = Math.max(2, segs || 5), mx = (ax + bx) * 0.5, my = (ay + by) * 0.5, mz = (az + bz) * 0.5;
  const bow = Math.min(0.28, Math.hypot(bx - ax, by - ay, bz - az) * (bowF || 0.16)), ml = Math.hypot(mx, my, mz) || 1;
  const cx = mx + (ml > 0.08 ? (mx / ml) * bow : 0), cy = my + (ml > 0.08 ? (my / ml) * bow : bow), cz = mz + (ml > 0.08 ? (mz / ml) * bow : 0);
  let px = ax, py = ay, pz = az, pr = cA[0], pg = cA[1], pb = cA[2], pa = cA[3];
  for (let s = 1; s <= n; s += 1) {
    const t = s / n, iv = 1 - t, i2 = iv * iv, m2 = 2 * iv * t, t2 = t * t;
    const qx = i2 * ax + m2 * cx + t2 * bx, qy = i2 * ay + m2 * cy + t2 * by, qz = i2 * az + m2 * cz + t2 * bz;
    const qr = cA[0] + (cB[0] - cA[0]) * t, qg = cA[1] + (cB[1] - cA[1]) * t, qb = cA[2] + (cB[2] - cA[2]) * t, qa = cA[3] + (cB[3] - cA[3]) * t;
    oP.push(px, py, pz, qx, qy, qz); oC.push(pr, pg, pb, pa, qr, qg, qb, qa);
    px = qx; py = qy; pz = qz; pr = qr; pg = qg; pb = qb; pa = qa;
  }
}

export function create(options) {
  const opts = options || {}, canvas = opts.canvas;
  if (!canvas || typeof canvas.getContext !== "function") throw new Error("WebGL2 画布不可用");
  const gl = canvas.getContext("webgl2", { antialias: true, alpha: true, depth: true, premultipliedAlpha: true, preserveDrawingBuffer: true, powerPreference: "high-performance" });
  if (!gl || (typeof gl.isContextLost === "function" && gl.isContextLost())) throw new Error(gl ? "WebGL2 上下文已失效" : "当前浏览器或 WebView 未启用 WebGL2");
  const ptProg = compileProgram(gl, POINT_VERT_SRC, POINT_FRAG_SRC), lnProg = compileProgram(gl, LINE_VERT_SRC, LINE_FRAG_SRC);
  const uLoc = (p, ns) => Object.fromEntries(ns.map((n) => [n, gl.getUniformLocation(p, n)]));
  const ptU = uLoc(ptProg, ["uMVP", "uDpr", "uTime", "uPointScale", "uIsLight", "uAccent", "uSurface"]);
  const lnU = uLoc(lnProg, ["uMVP", "uCamPos", "uLodDist"]);
  const ptVao = gl.createVertexArray(), pBuf = gl.createBuffer(), cBuf = gl.createBuffer(), sBuf = gl.createBuffer(), aBuf = gl.createBuffer(), kBuf = gl.createBuffer();
  const bindA = (b, loc, sz) => { gl.bindBuffer(gl.ARRAY_BUFFER, b); gl.enableVertexAttribArray(loc); gl.vertexAttribPointer(loc, sz, gl.FLOAT, false, 0, 0); };
  gl.bindVertexArray(ptVao);
  bindA(pBuf, 0, 3); bindA(cBuf, 1, 3); bindA(sBuf, 2, 1); bindA(aBuf, 3, 1); bindA(kBuf, 4, 1);
  gl.bindVertexArray(null);
  const lnVao = gl.createVertexArray(), lpBuf = gl.createBuffer(), lcBuf = gl.createBuffer();
  gl.bindVertexArray(lnVao); bindA(lpBuf, 0, 3); bindA(lcBuf, 1, 4); gl.bindVertexArray(null);
  const worker = createInline3DLayoutWorker();

  const S = {
    disposed: false, w: Math.max(200, opts.width || 800), h: Math.max(200, opts.height || 560), dpr: opts.dpr || 1,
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
    ptCount: 0, ptPos: new Float32Array(0), ptMeta: [], lnCount: 0,
    lastLabelMs: 0, lastPickMs: 0, labelPool: [],
    dragging: false, hoveringHit: false, panMode: false, moved: false,
    lastX: 0, lastY: 0, startX: 0, startY: 0, ptrs: new Map(), pinchDist: 0,
  };

  const wake = () => { if (typeof opts.onNeedFrame === "function") opts.onNeedFrame(); };
  function syncTok() {
    const a = rgb01(S.tokens.accent), s = rgb01(S.tokens.surface);
    S.accent3.set(a); S.surface3.set(s);
  }
  syncTok();

  if (worker) {
    worker.onmessage = (ev) => {
      if (S.disposed) return;
      const m = ev.data || {};
      if (m.generation !== S.workerGen || S.mode !== "graph" || !S.graphData || !m.positions || !m.positions.length) return;
      const nodes = S.graphData.nodes || [], ref = m.positions;
      for (let i = 0; i < nodes.length && i * 3 + 2 < ref.length; i += 1) {
        nodes[i].x = ref[i * 3]; nodes[i].y = ref[i * 3 + 1]; nodes[i].z = ref[i * 3 + 2];
      }
      uploadGraph(); wake();
    };
  }

  function updateDrawerOff() {
    S.drawerOffX = 0; S.drawerOffY = 0;
    const d = typeof document !== "undefined" ? document.getElementById("drawer") : null;
    if (!d || !d.classList.contains("is-open")) return;
    if (S.w >= 900) S.drawerOffX = ((d.getBoundingClientRect().width || 400) / S.w) * 0.55;
    else if (S.w < 768) S.drawerOffY = -((d.getBoundingClientRect().height || S.h * 0.5) / S.h) * 0.45;
  }

  function resize(w, h, dpr) {
    S.w = Math.max(200, Math.round(w || S.w)); S.h = Math.max(200, Math.round(h || S.h));
    S.dpr = Math.min(S.w < 768 ? 1.25 : 1.5, dpr || S.dpr || 1);
    canvas.width = Math.round(S.w * S.dpr); canvas.height = Math.round(S.h * S.dpr);
    gl.viewport(0, 0, canvas.width, canvas.height); updateDrawerOff(); wake();
  }
  resize(S.w, S.h, S.dpr);

  function camEye() {
    const cp = Math.cos(S.pitch), sp = Math.sin(S.pitch), cy = Math.cos(S.yaw), sy = Math.sin(S.yaw);
    S.eye[0] = S.target[0] + S.distance * cp * sy; S.eye[1] = S.target[1] + S.distance * sp; S.eye[2] = S.target[2] + S.distance * cp * cy;
    return S.eye;
  }

  function ptColor(vs, i) {
    const t = S.tokens, c = vs.columns;
    if (S.colorBy === "cluster") { const p = t.clusterPalette || [[254, 222, 134]]; return rgb01(p[Math.abs(c.c[i] || 0) % p.length]); }
    if (S.colorBy === "time") {
      const lo = (vs.timeline && vs.timeline.min_ts) || 0, hi = (vs.timeline && vs.timeline.max_ts) || 0, ts = (c.ts && c.ts[i]) || 0;
      const r = hi > lo && ts > 0 ? clamp((ts - lo) / (hi - lo), 0, 1) : 0.5, a = rgb01(t.fact), b = rgb01(t.gold);
      return [a[0] + (b[0] - a[0]) * r, a[1] + (b[1] - a[1]) * r, a[2] + (b[2] - a[2]) * r];
    }
    if (S.colorBy === "emotion") {
      const em = (vs.emotion_dict || [])[c.em[i]] || "none";
      return rgb01(em === "warm" ? t.gold : em === "scar" ? t.danger : em === "vulnerable" ? t.external : t.text3);
    }
    const sc = (vs.scope_dict || [])[c.s[i]] || "unknown";
    return rgb01(sc === "private" ? t.private : sc === "group" ? t.group : sc === "personal" ? t.personal : t.external);
  }

  function resolveNbrs(vs, selI, provided) {
    const mask = S.vectorMask, c = vs.columns, out = [], seen = new Set([selI]);
    const add = (i) => { if (i >= 0 && i < vs.count && !seen.has(i) && (!mask || mask[i])) { seen.add(i); out.push(i); } };
    if (Array.isArray(provided)) provided.forEach(add);
    if (out.length < 6 && Array.isArray(vs.knn_links)) {
      for (let i = 0; i < vs.knn_links.length && out.length < 8; i += 1) {
        const l = vs.knn_links[i]; add(l[0] === selI ? l[1] : l[1] === selI ? l[0] : -1);
      }
    }
    if (out.length < 6 && vs.count > 1) {
      const fx = c.x[selI], fy = c.y[selI], fz = c.z[selI] || 0, fc = c.c[selI], cands = [];
      for (let i = 0; i < vs.count; i += 1) {
        if (seen.has(i) || (mask && !mask[i])) continue;
        const dx = c.x[i] - fx, dy = c.y[i] - fy, dz = (c.z[i] || 0) - fz;
        cands.push([dx * dx + dy * dy + dz * dz + (c.c[i] === fc ? 0 : 0.35), i]);
      }
      cands.sort((a, b) => a[0] - b[0]);
      for (let i = 0; i < cands.length && out.length < 8; i += 1) add(cands[i][1]);
    }
    return out;
  }

  function addRings(oP, oC) {
    const isL = Boolean(S.tokens.isLight), rc = isL ? [0.28, 0.37, 0.54] : rgb01(S.tokens.accent), a = isL ? 0.085 : 0.08, n = 64, r = 1.2;
    for (let i = 0; i < n; i += 1) {
      const a0 = (Math.PI * 2 * i) / n, a1 = (Math.PI * 2 * (i + 1)) / n;
      const c0 = Math.cos(a0) * r, s0 = Math.sin(a0) * r, c1 = Math.cos(a1) * r, s1 = Math.sin(a1) * r;
      oP.push(c0, 0, s0, c1, 0, s1, c0, s0, 0, c1, s1, 0);
      oC.push(rc[0], rc[1], rc[2], a, rc[0], rc[1], rc[2], a, rc[0], rc[1], rc[2], a * 0.65, rc[0], rc[1], rc[2], a * 0.65);
    }
  }

  function addProbe(oP, oC) {
    const pr = S.probeResult;
    if (!pr || !pr.probe_point || !Array.isArray(pr.hits)) return;
    const pp = pr.probe_point, gold = rgb01(S.tokens.gold), acc = rgb01(S.tokens.accent), hov = S.probeHoverId;
    for (let i = 0; i < pr.hits.length; i += 1) {
      const h = pr.hits[i], isH = Boolean(hov && h.memory_id === hov), dm = hov && !isH ? 0.32 : 1;
      appendArc(oP, oC, pp.x, pp.y, pp.z || 0, h.x, h.y, h.z || 0, isH ? [1, 0.96, 0.82, 0.98] : [gold[0], gold[1], gold[2], 0.94 * dm], isH ? [gold[0], gold[1], gold[2], 0.85] : [acc[0], acc[1], acc[2], 0.36 * dm], isH ? 8 : 6, isH ? 0.17 : 0.14);
    }
  }

  function upPts(pos, col, sz, al, kd, meta) {
    S.ptCount = meta.length; S.ptPos = new Float32Array(pos); S.ptMeta = meta;
    [[pBuf, S.ptPos], [cBuf, new Float32Array(col)], [sBuf, new Float32Array(sz)], [aBuf, new Float32Array(al)], [kBuf, new Float32Array(kd)]].forEach(([b, d]) => {
      gl.bindBuffer(gl.ARRAY_BUFFER, b); gl.bufferData(gl.ARRAY_BUFFER, d, gl.STATIC_DRAW);
    });
  }

  function upLns(lP, lC) {
    S.lnCount = (lP.length / 3) | 0;
    gl.bindBuffer(gl.ARRAY_BUFFER, lpBuf); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(lP), gl.STATIC_DRAW);
    gl.bindBuffer(gl.ARRAY_BUFFER, lcBuf); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(lC), gl.STATIC_DRAW);
  }

  function uploadVector() {
    const vs = S.vectorData;
    if (!vs || !vs.count) { S.ptCount = 0; S.lnCount = 0; return; }
    const c = vs.columns, mask = S.vectorMask, n = vs.count, pos = [], col = [], sz = [], al = [], kd = [], meta = [];
    const hasSel = Boolean(S.selection && S.selection.kind === "memory"), selId = hasSel ? S.selection.id : "";
    let selI = hasSel && Number.isFinite(S.selection.index) ? S.selection.index : -1;
    if (hasSel && (selI < 0 || selI >= n || c.id[selI] !== selId)) selI = c.id.indexOf(selId);
    const nbrs = selI >= 0 ? resolveNbrs(vs, selI, S.selection.neighbors).slice(0, 6) : [], nbrSet = new Set(nbrs);
    const pSet = S.probeResult ? S.probeResult.hitSet : null, dim = Boolean(selI >= 0 || (pSet && pSet.size));
    const gold = rgb01(S.tokens.gold), isL = Boolean(S.tokens.isLight), pHov = S.probeHoverId;
    const baseA = n > 3000 ? (isL ? 0.52 : 0.68) : (isL ? 0.62 : 0.80), heroes = [];
    const emit = (i, isPin, isSel, isNbr, isPH, isPHov, isMagHero) => {
      const mid = c.id[i], rgb = ptColor(vs, i), imp = (c.w[i] || 30) / 100, cl = isSel || isPHov ? gold : rgb;
      const isMid = !isPin && !isMagHero && (c.d[i] === 3 || imp >= 0.62);
      pos.push(c.x[i], c.y[i], c.z[i] || 0); col.push(cl[0], cl[1], cl[2]);
      sz.push(isSel || isPHov ? 11.5 : isPH ? 8.8 : isNbr ? 6.6 : isPin ? 6.8 : isMagHero ? 5.6 : isMid ? 3.8 : 2.2 + imp * 0.9);
      al.push(isSel || isPHov || isPH ? 1.0 : isNbr ? 0.96 : isPin || isMagHero ? (isL ? 0.92 : 0.94) : dim ? (isL ? 0.16 : 0.15) : isMid ? (isL ? 0.78 : 0.88) : baseA);
      kd.push(isSel || isPHov ? 2.0 : isPin || isMagHero ? 1.0 : 0.0);
      meta.push({ kind: "memory", id: mid, index: i, label: cleanDisplayLabel((c.lbl && c.lbl[i]) || mid), role: isSel || isPHov || isPH ? "focus" : isNbr ? "neighbor" : "normal", priority: isSel ? 240 : isPHov ? 235 : isPH ? 210 : isNbr ? 170 : (isPin ? 86 : 28) + (c.w[i] || 0) * 0.4 });
    };
    const heroCap = Math.min(140, Math.max(12, Math.round(n * 0.05)));
    let magHeroes = 0;
    for (let i = 0; i < n; i += 1) {
      if (mask && !mask[i]) continue;
      const mid = c.id[i], isPin = c.d[i] === 4, isSel = i === selI, isNbr = nbrSet.has(i), isPH = Boolean(pSet && pSet.has(mid)), isPHov = Boolean(pHov && mid === pHov);
      const isMagHero = !isPin && (c.w[i] || 0) >= 84 && magHeroes < heroCap;
      if (isMagHero) magHeroes += 1;
      if (isSel || isPHov || isPH || isNbr || isPin || isMagHero) heroes.push([i, isPin, isSel, isNbr, isPH, isPHov, isMagHero]);
      else emit(i, false, false, false, false, false, false);
    }
    for (let k = 0; k < heroes.length; k += 1) emit(...heroes[k]);
    upPts(pos, col, sz, al, kd, meta);
    const lP = [], lC = [], links = vs.knn_links || [], acc = rgb01(S.tokens.accent);
    addRings(lP, lC);
    if (S.edgeDensity !== "focus" && links.length) {
      const lim = Math.min(links.length, S.edgeDensity === "all" ? 2600 : 700), la = (isL ? 0.11 : 0.09) * (dim ? 0.24 : 1), lc = isL ? [0.29, 0.38, 0.56] : acc;
      for (let i = 0; i < lim; i += 1) {
        const a = links[i][0], b = links[i][1];
        if (mask && (!mask[a] || !mask[b])) continue;
        lP.push(c.x[a], c.y[a], c.z[a] || 0, c.x[b], c.y[b], c.z[b] || 0);
        lC.push(lc[0], lc[1], lc[2], la, lc[0], lc[1], lc[2], la);
      }
    }
    if (selI >= 0 && nbrs.length) {
      const fx = c.x[selI], fy = c.y[selI], fz = c.z[selI] || 0;
      const rH = isL ? [acc[0], acc[1], acc[2], 0.82] : [gold[0], gold[1], gold[2], 0.90], rT = isL ? [acc[0], acc[1], acc[2], 0.34] : [acc[0], acc[1], acc[2], 0.42];
      for (let i = 0; i < nbrs.length; i += 1) { const nb = nbrs[i]; appendArc(lP, lC, fx, fy, fz, c.x[nb], c.y[nb], c.z[nb] || 0, rH, rT, 7, 0.16); }
    }
    addProbe(lP, lC); upLns(lP, lC);
  }

  function uploadGraph() {
    const g = S.graphData;
    if (!g || !Array.isArray(g.nodes) || !g.nodes.length) { S.ptCount = 0; S.lnCount = 0; return; }
    const vis = S.visibleNodeIds, t = S.tokens, nc = t.nodeColors || {}, selId = S.selection && S.selection.kind === "node" ? S.selection.id : "", sNbr = new Set();
    if (selId) for (const e of g.edges || []) { if (e.source === selId) sNbr.add(e.target); else if (e.target === selId) sNbr.add(e.source); }
    const pos = [], col = [], sz = [], al = [], kd = [], meta = [], nPos = new Map(), nMap = new Map(), fNodes = [], denseG = g.nodes.length > 500, isL = Boolean(t.isLight);
    const nodeCol = (tp) => rgb01(nc[tp] || (tp === "person" ? t.gold : tp === "topic" ? t.relation : tp === "group" ? t.group : tp === "memory" ? t.private : t.accent));
    const emit = (n, isSel, isNbr) => {
      const ld = Math.log2(1 + Math.max(0, Number(n.degree || 0))), tp = n.node_type || "topic";
      const rgb = nodeCol(tp), isDust = tp === "memory" || tp === "cue";
      let k = 0.0, s = 3.8 + ld * 0.7;
      if (tp === "bot") { k = 2.0; s = isL ? 11.4 : 10.8; }
      else if (tp === "person") { k = isL || (n.person_weight || 0) >= 35 ? 2.0 : 0.0; s = (isL ? 6.8 : 5.8) + ((n.person_weight || 0) / 100) * 3.8 + ld * 0.45; }
      else if (tp === "topic") { k = 3.0; s = isL ? 3.2 + ld * 0.48 : 4.6 + ld * 0.9; }
      else if (tp === "group" || tp === "window") { k = 2.0; s = 7.2 + ld * 0.45; }
      else if (isDust) { s = (isL ? 1.7 : 2.0) + Math.min(0.7, ld * 0.18); }
      const baseA = isDust ? (isL ? (denseG ? 0.28 : 0.36) : (denseG ? 0.34 : 0.46)) : (isL && tp === "topic" ? 0.64 : 0.94);
      pos.push(n.x || 0, n.y || 0, n.z || 0); col.push(rgb[0], rgb[1], rgb[2]);
      sz.push(isSel ? Math.max(s * 1.32, 11.2) : isNbr ? s * 1.15 : s);
      al.push(selId ? (isSel ? 1.0 : isNbr ? 0.96 : isDust ? 0.09 : 0.18) : baseA);
      kd.push(isSel ? 2.0 : k);
      meta.push({ kind: "node", id: n.id, data: n, label: cleanDisplayLabel(n.label || n.id), role: isSel ? "focus" : isNbr ? "neighbor" : "normal", priority: (isSel ? 240 : isNbr ? 172 : isDust ? 18 : 62) + (n.person_weight || 0) * 0.4 + (n.degree || 0) });
    };
    for (const n of g.nodes) {
      if (vis && !vis.has(n.id)) continue;
      nPos.set(n.id, [n.x || 0, n.y || 0, n.z || 0]); nMap.set(n.id, n);
      const isSel = n.id === selId, isNbr = sNbr.has(n.id);
      if (isSel || isNbr || (n.node_type !== "memory" && n.node_type !== "cue")) fNodes.push([n, isSel, isNbr]);
      else emit(n, false, false);
    }
    for (let k = 0; k < fNodes.length; k += 1) emit(...fNodes[k]);
    upPts(pos, col, sz, al, kd, meta);
    const lP = [], lC = [], edges = g.edges || [], denseE = edges.length > 350;
    addRings(lP, lC);
    const gold = rgb01(t.gold), acc = rgb01(t.accent), muted = isL ? [0.29, 0.38, 0.56] : rgb01(t.accent), dustC = nodeCol("memory");
    let fRay = 0, dustE = 0;
    for (const e of edges) {
      const a = nPos.get(e.source), b = nPos.get(e.target);
      if (!a || !b) continue;
      const isF = Boolean(selId && (e.source === selId || e.target === selId));
      if (S.edgeDensity === "focus" && !isF) continue;
      if (isF && fRay < 16) {
        fRay += 1;
        appendArc(lP, lC, a[0], a[1], a[2], b[0], b[1], b[2], t.isLight ? [acc[0], acc[1], acc[2], 0.84] : [gold[0], gold[1], gold[2], 0.90], t.isLight ? [acc[0], acc[1], acc[2], 0.44] : [acc[0], acc[1], acc[2], 0.50], 6, 0.14);
      } else {
        const na = nMap.get(e.source), nb = nMap.get(e.target);
        const isLeaf = (na && (na.node_type === "memory" || na.node_type === "cue")) || (nb && (nb.node_type === "memory" || nb.node_type === "cue"));
        if (isLeaf && denseE) {
          if (dustE >= (S.edgeDensity === "all" ? 1200 : 320)) continue;
          dustE += 1;
          const la = 0.045 * (selId ? 0.20 : 1);
          appendArc(lP, lC, a[0], a[1], a[2], b[0], b[1], b[2], [dustC[0], dustC[1], dustC[2], la], [dustC[0], dustC[1], dustC[2], la], 2, 0.08);
        } else {
          const la = (denseE ? (isL ? 0.16 : 0.095) : (isL ? 0.21 : 0.12)) * (selId ? 0.22 : 1);
          appendArc(lP, lC, a[0], a[1], a[2], b[0], b[1], b[2], [muted[0], muted[1], muted[2], la], [muted[0], muted[1], muted[2], la], 3, 0.10);
        }
      }
    }
    upLns(lP, lC);
  }

  function labelW(txt) {
    let w = 24;
    for (let i = 0; i < txt.length; i += 1) w += txt.charCodeAt(i) > 255 ? 12.6 : 7.0;
    return w;
  }

  function updateDomLabels(nowMs) {
    const layer = opts.overlayLabels;
    if (!layer || nowMs - S.lastLabelMs < 110) return;
    S.lastLabelMs = nowMs;
    const hasFocus = Boolean(S.selection || (S.probeResult && S.probeResult.hits && S.probeResult.hits.length));
    const deep = S.distance < 0.85, cands = [];
    if (S.mode === "vector" && S.vectorData && Array.isArray(S.vectorData.clusters) && !deep) {
      for (const cl of S.vectorData.clusters) {
        const p = projectPoint3D(cl.cx, cl.cy, cl.cz || 0, S.mvp, S.w, S.h);
        if (p) cands.push({ text: cleanDisplayLabel(cl.label), sx: p.sx, sy: p.sy - 9, priority: (hasFocus ? 58 : 125) + Math.min(25, cl.count / 12), cls: "is-cluster", op: hasFocus ? 0.34 : 0.96 });
      }
    }
    const stride = deep ? 1 : (S.ptCount > 480 ? Math.ceil(S.ptCount / 360) : 1), maxCh = S.mode === "graph" ? 12 : 13;
    for (let i = 0; i < S.ptCount; i += 1) {
      const m = S.ptMeta[i];
      if (!m || (m.role === "normal" && (S.selection || (!deep && (i % stride !== 0 || m.priority < 64))))) continue;
      const p = projectPoint3D(S.ptPos[i * 3], S.ptPos[i * 3 + 1], S.ptPos[i * 3 + 2], S.mvp, S.w, S.h);
      if (!p || p.sx < 44 || p.sx > S.w - 44 || p.sy < 64 || p.sy > S.h - 64) continue;
      if (deep && m.role === "normal" && p.depth > S.distance * 2.2) continue;
      const txt = m.label.length > maxCh ? m.label.slice(0, maxCh) + "…" : m.label;
      cands.push({ text: txt, sx: p.sx, sy: p.sy - 11, priority: m.role === "normal" && deep ? m.priority + Math.max(0, 48 - p.depth * 24) : m.priority, cls: m.role === "focus" ? "is-focus" : m.role === "neighbor" ? "is-neighbor" : "", op: m.role === "normal" && hasFocus ? 0.30 : 1.0 });
    }
    cands.sort((a, b) => b.priority - a.priority);
    const placed = [], chosen = [], seenTxt = new Set(), isG = S.mode === "graph";
    const maxL = S.selection ? (isG ? 16 : 7) : (S.w < 640 ? 11 : deep ? 20 : 16);
    const padX = isG ? 10 : 6, padY = isG ? 6 : 4;
    for (let i = 0; i < cands.length && placed.length < maxL; i += 1) {
      const c = cands[i];
      if (c.sx < 44 || c.sx > S.w - 44 || c.sy < 64 || c.sy > S.h - 64) continue;
      if (isG && !S.selection && !deep && c.cls === "") {
        const tk = c.text.replace(/[…\s]+$/g, "").toLowerCase();
        if (seenTxt.has(tk)) continue;
        seenTxt.add(tk);
      }
      const wb = labelW(c.text);
      const tryP = (y) => {
        const b = { x1: c.sx - wb * 0.5 - padX, y1: y - 24 - padY, x2: c.sx + wb * 0.5 + padX, y2: y + padY };
        return placed.some((p) => !(b.x2 <= p.x1 || b.x1 >= p.x2 || b.y2 <= p.y1 || b.y1 >= p.y2)) ? null : b;
      };
      let dy = c.sy, box = tryP(dy);
      if (!box && c.cls === "is-neighbor") for (const o of [28, -24, 48]) { dy = c.sy + o; box = tryP(dy); if (box) break; }
      if (!box) continue;
      placed.push(box); chosen.push({ text: c.text, cls: c.cls, sx: c.sx, sy: dy, op: c.op.toFixed(2) });
    }
    if (typeof document !== "undefined" && typeof layer.appendChild === "function") {
      const pool = S.labelPool;
      for (let i = 0; i < chosen.length; i += 1) {
        const ch = chosen[i];
        let sl = pool[i];
        if (!sl) { const el = document.createElement("span"); layer.appendChild(el); sl = { el, text: "", cls: "", rx: -9999, ry: -9999, op: "", vis: false }; pool.push(sl); }
        const fc = "atlas-label-chip" + (ch.cls ? " " + ch.cls : "");
        if (sl.cls !== fc) { sl.el.className = fc; sl.cls = fc; }
        if (sl.text !== ch.text) { sl.el.textContent = ch.text; sl.text = ch.text; }
        if (sl.op !== ch.op) { sl.el.style.opacity = ch.op; sl.op = ch.op; }
        if (!sl.vis) { sl.el.style.display = ""; sl.vis = true; }
        if (Math.abs(ch.sx - sl.rx) >= 0.75 || Math.abs(ch.sy - sl.ry) >= 0.75) {
          sl.rx = ch.sx; sl.ry = ch.sy;
          sl.el.style.transform = "translate3d(" + ch.sx.toFixed(1) + "px," + ch.sy.toFixed(1) + "px,0) translate(-50%,-100%)";
        }
      }
      for (let i = chosen.length; i < pool.length; i += 1) if (pool[i].vis) { pool[i].el.style.display = "none"; pool[i].vis = false; }
      return;
    }
    layer.innerHTML = chosen.map((ch) => '<span class="atlas-label-chip' + (ch.cls ? " " + ch.cls : "") + '" style="transform:translate3d(' + ch.sx.toFixed(1) + "px," + ch.sy.toFixed(1) + "px,0) translate(-50%,-100%);opacity:" + ch.op + '">' + String(ch.text || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;") + "</span>").join("");
  }

  function needsFrame() {
    if (S.disposed) return 0;
    const vel = Math.abs(S.targetYaw - S.yaw) + Math.abs(S.targetPitch - S.pitch) + Math.abs(S.targetDist - S.distance);
    if (S.flyAnim || S.dragging || vel > 1e-5) return 1;
    if (S.motionEnabled && !S.reducedMotion && !S.hoveringHit && !S.selection) return 33;
    return 0;
  }

  function render(nowMs) {
    if (S.disposed) return;
    const dt = S.lastRenderMs > 0 ? clamp((nowMs - S.lastRenderMs) / 1000, 0, 0.05) : 0;
    S.lastRenderMs = nowMs;
    if (S.flyAnim) {
      const a = S.flyAnim, p = clamp((nowMs - a.startMs) / a.durationMs, 0, 1), e = easeOutQuint(p);
      S.target[0] = a.fromT[0] + (a.toT[0] - a.fromT[0]) * e;
      S.target[1] = a.fromT[1] + (a.toT[1] - a.fromT[1]) * e;
      S.target[2] = a.fromT[2] + (a.toT[2] - a.fromT[2]) * e;
      S.distance = S.targetDist = a.fromD + (a.toD - a.fromD) * e;
      if (p >= 1) S.flyAnim = null;
    } else {
      const dm = S.reducedMotion ? 1 : 1 - Math.exp(-Math.max(dt, 0.016) * 10.5);
      S.yaw += (S.targetYaw - S.yaw) * dm; S.pitch += (S.targetPitch - S.pitch) * dm; S.distance += (S.targetDist - S.distance) * dm;
      if (Math.abs(S.targetYaw - S.yaw) < 1e-6) S.yaw = S.targetYaw;
      if (Math.abs(S.targetPitch - S.pitch) < 1e-6) S.pitch = S.targetPitch;
      if (Math.abs(S.targetDist - S.distance) < 1e-6) S.distance = S.targetDist;
      if (S.motionEnabled && !S.reducedMotion && !S.dragging && !S.hoveringHit && !S.selection) { const dy = dt * 0.013; S.yaw += dy; S.targetYaw += dy; }
    }
    const eye = camEye(), isL = Boolean(S.tokens && S.tokens.isLight);
    perspectiveMatrix(Math.PI / 3.4, S.w / Math.max(1, S.h), 0.02, 42.0, S.drawerOffX, S.drawerOffY, S.projMat);
    lookAtMatrix(eye, S.target, S.up3, S.viewMat);
    mulMat4(S.projMat, S.viewMat, S.mvp);
    gl.clearColor(0, 0, 0, 0); gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    gl.enable(gl.BLEND); gl.enable(gl.DEPTH_TEST); gl.depthFunc(gl.LEQUAL);
    const hasSep = typeof gl.blendFuncSeparate === "function" && gl.ONE !== undefined;
    const setBlend = () => hasSep ? gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA) : gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
    if (S.lnCount > 0) {
      gl.depthMask(false); setBlend(); gl.useProgram(lnProg);
      gl.uniformMatrix4fv(lnU.uMVP, false, S.mvp); gl.uniform3fv(lnU.uCamPos, eye); gl.uniform1f(lnU.uLodDist, Math.max(2.4, S.distance * 2.1));
      gl.bindVertexArray(lnVao); gl.drawArrays(gl.LINES, 0, S.lnCount); gl.bindVertexArray(null); gl.depthMask(true);
    }
    if (S.ptCount > 0) {
      gl.depthMask(false); setBlend(); gl.useProgram(ptProg);
      gl.uniformMatrix4fv(ptU.uMVP, false, S.mvp); gl.uniform1f(ptU.uDpr, S.dpr); gl.uniform1f(ptU.uTime, nowMs * 0.001);
      gl.uniform1f(ptU.uPointScale, isL ? 1.32 : 1.38); gl.uniform1f(ptU.uIsLight, isL ? 1.0 : 0.0);
      gl.uniform3fv(ptU.uAccent, S.accent3); gl.uniform3fv(ptU.uSurface, S.surface3);
      gl.bindVertexArray(ptVao); gl.drawArrays(gl.POINTS, 0, S.ptCount); gl.bindVertexArray(null); gl.depthMask(true);
    }
    updateDomLabels(nowMs);
  }

  function pickAt(sx, sy, tol) {
    const r = tol || 14;
    let best = null, bestSc = Infinity, bi = -1;
    for (let i = 0; i < S.ptCount; i += 1) {
      const p = projectPoint3D(S.ptPos[i * 3], S.ptPos[i * 3 + 1], S.ptPos[i * 3 + 2], S.mvp, S.w, S.h);
      if (!p) continue;
      const d = Math.hypot(p.sx - sx, p.sy - sy);
      if (d <= r && d + p.depth * 0.6 < bestSc) { bestSc = d + p.depth * 0.6; best = S.ptMeta[i]; bi = i; }
    }
    if (best && bi >= 0) { best._wx = S.ptPos[bi * 3]; best._wy = S.ptPos[bi * 3 + 1]; best._wz = S.ptPos[bi * 3 + 2]; }
    return best;
  }

  function cursorAim(sx, sy) {
    const hit = pickAt(sx, sy, 22);
    if (hit && Number.isFinite(hit._wx)) return [hit._wx, hit._wy, hit._wz];
    if (S.mode === "vector" && S.vectorData && Array.isArray(S.vectorData.clusters)) {
      let bestCl = null, bd = 56;
      for (const cl of S.vectorData.clusters) {
        const p = projectPoint3D(cl.cx, cl.cy, cl.cz || 0, S.mvp, S.w, S.h);
        if (!p) continue;
        const d = Math.hypot(p.sx - sx, p.sy - sy);
        if (d < bd) { bd = d; bestCl = cl; }
      }
      if (bestCl) return [bestCl.cx, bestCl.cy, bestCl.cz || 0];
    }
    const nx = (sx / Math.max(1, S.w)) * 2 - 1, ny = 1 - (sy / Math.max(1, S.h)) * 2;
    const hh = S.distance * Math.tan(Math.PI / 6.8), hw = hh * (S.w / Math.max(1, S.h));
    const syw = Math.sin(S.yaw), cyw = Math.cos(S.yaw), sp = Math.sin(S.pitch), cp = Math.cos(S.pitch);
    const ax = S.target[0] + cyw * (nx * hw) - sp * syw * (ny * hh), ay = S.target[1] + cp * (ny * hh), az = S.target[2] - syw * (nx * hw) - sp * cyw * (ny * hh);
    const rad = Math.hypot(ax, ay, az);
    if (rad > 1.35) { const s = 1.35 / rad; return [ax * s, ay * s, az * s]; }
    return [ax, ay, az];
  }

  const cleanup = [];
  const listen = (el, ev, fn, o) => { if (!el || typeof el.addEventListener !== "function") return; el.addEventListener(ev, fn, o); cleanup.push(() => el.removeEventListener(ev, fn, o)); };
  const relXY = (ev) => { const r = canvas.getBoundingClientRect ? canvas.getBoundingClientRect() : { left: 0, top: 0 }; return [ev.clientX - r.left, ev.clientY - r.top]; };
  const resetCam = () => { S.flyAnim = null; S.target = [0, 0, 0]; S.distance = S.targetDist = 3.15; S.yaw = S.targetYaw = 0.48; S.pitch = S.targetPitch = 0.34; wake(); };

  listen(canvas, "webglcontextlost", (ev) => { ev.preventDefault(); if (typeof opts.onContextLost === "function") opts.onContextLost(); });
  listen(canvas, "contextmenu", (ev) => ev.preventDefault());
  listen(canvas, "pointerleave", () => { if (S.hoveringHit) { S.hoveringHit = false; canvas.classList && canvas.classList.remove("is-hovering"); wake(); } });
  listen(canvas, "pointerdown", (ev) => {
    canvas.setPointerCapture && canvas.setPointerCapture(ev.pointerId);
    S.flyAnim = null;
    const [sx, sy] = relXY(ev);
    S.ptrs.set(ev.pointerId, { x: sx, y: sy });
    if (S.ptrs.size === 2) { const ps = Array.from(S.ptrs.values()); S.pinchDist = Math.hypot(ps[0].x - ps[1].x, ps[0].y - ps[1].y); return; }
    S.dragging = true; S.panMode = ev.button === 2 || ev.shiftKey; S.moved = false;
    S.startX = S.lastX = sx; S.startY = S.lastY = sy;
    canvas.classList && canvas.classList.add("is-dragging");
  });
  listen(canvas, "pointermove", (ev) => {
    const [sx, sy] = relXY(ev);
    if (S.ptrs.has(ev.pointerId)) S.ptrs.set(ev.pointerId, { x: sx, y: sy });
    if (S.ptrs.size === 2) {
      const ps = Array.from(S.ptrs.values()), nd = Math.hypot(ps[0].x - ps[1].x, ps[0].y - ps[1].y);
      if (S.pinchDist > 8 && nd > 8) { S.targetDist = clamp(S.targetDist * (S.pinchDist / nd), 0.10, 12.0); wake(); }
      S.pinchDist = nd; S.moved = true; return;
    }
    if (S.dragging) {
      const dx = sx - S.lastX, dy = sy - S.lastY;
      if (Math.hypot(sx - S.startX, sy - S.startY) > 4) S.moved = true;
      if (S.panMode) { const ps = S.distance * 0.0019; S.target[0] -= Math.cos(S.yaw) * dx * ps; S.target[2] += Math.sin(S.yaw) * dx * ps; S.target[1] += dy * ps; }
      else { S.targetYaw -= dx * 0.0042; S.targetPitch = clamp(S.targetPitch + dy * 0.0042, -1.42, 1.42); }
      S.lastX = sx; S.lastY = sy; wake(); return;
    }
    const now = typeof performance !== "undefined" ? performance.now() : Date.now();
    if (now - S.lastPickMs < 36) return;
    S.lastPickMs = now;
    const hit = pickAt(sx, sy, ev.pointerType === "touch" ? 18 : 11), was = S.hoveringHit;
    S.hoveringHit = Boolean(hit);
    if (S.hoveringHit && !was) S.targetYaw = S.yaw;
    else if (!S.hoveringHit && was) wake();
    canvas.classList && canvas.classList.toggle("is-hovering", S.hoveringHit);
    if (typeof opts.onHover === "function") opts.onHover(hit, sx, sy);
  });
  const endPtr = (ev) => {
    S.ptrs.delete(ev.pointerId);
    if (S.ptrs.size < 2) S.pinchDist = 0;
    if (!S.dragging) return;
    const moved = S.moved, [sx, sy] = relXY(ev);
    S.dragging = false; canvas.classList && canvas.classList.remove("is-dragging");
    if (!moved && typeof opts.onSelect === "function") opts.onSelect(pickAt(sx, sy, ev.pointerType === "touch" ? 18 : 12));
    wake();
  };
  listen(canvas, "pointerup", endPtr);
  listen(canvas, "pointercancel", endPtr);
  listen(canvas, "wheel", (ev) => {
    ev.preventDefault(); S.flyAnim = null;
    const prevD = S.targetDist, nextD = clamp(prevD * Math.exp(ev.deltaY * 0.00105), 0.10, 12.0);
    if (ev.deltaY < 0 && nextD < prevD) {
      const [sx, sy] = relXY(ev), aim = cursorAim(sx, sy), pull = clamp((1 - nextD / prevD) * 0.68, 0.05, 0.34);
      S.target[0] += (aim[0] - S.target[0]) * pull; S.target[1] += (aim[1] - S.target[1]) * pull; S.target[2] += (aim[2] - S.target[2]) * pull;
    }
    S.targetDist = nextD; wake();
  }, { passive: false });
  listen(canvas, "dblclick", (ev) => {
    const [sx, sy] = relXY(ev), hit = pickAt(sx, sy, 18);
    if (hit && Number.isFinite(hit._wx)) {
      const td = S.mode === "graph" ? 0.62 : 0.36;
      if (S.reducedMotion) { S.flyAnim = null; S.target = [hit._wx, hit._wy, hit._wz]; S.distance = S.targetDist = td; }
      else S.flyAnim = { fromT: S.target.slice(), toT: [hit._wx, hit._wy, hit._wz], fromD: S.distance, toD: td, startMs: performance.now(), durationMs: 560 };
      wake();
    } else resetCam();
  });

  const upActive = () => { if (S.mode === "vector") uploadVector(); else uploadGraph(); wake(); };
  return {
    resize, render, needsFrame, resetCamera: resetCam,
    setMotionEnabled(on) { S.motionEnabled = Boolean(on); if (!S.motionEnabled) S.targetYaw = S.yaw; wake(); },
    getOrbitState() { return { yaw: S.yaw, pitch: S.pitch, distance: S.distance, target: S.target.slice(), hoveringHit: S.hoveringHit, motionEnabled: S.motionEnabled }; },
    setTokens(tokens, st) { S.tokens = tokens; S.stageTheme = st || (tokens && tokens.isLight ? "light" : "dark"); syncTok(); upActive(); },
    setEdgeDensity(d) { S.edgeDensity = d || "backbone"; upActive(); },
    setVectorData(vs, mask, cb) { S.mode = "vector"; S.vectorData = vs; S.vectorMask = mask; S.colorBy = cb || "cluster"; uploadVector(); wake(); },
    updateFilterMask(mask, cb) { S.vectorMask = mask; if (cb) S.colorBy = cb; if (S.mode === "vector") uploadVector(); wake(); },
    setGraphData(g, vis) {
      S.mode = "graph"; S.graphData = g; S.visibleNodeIds = vis; uploadGraph(); wake();
      if (worker && g && Array.isArray(g.nodes) && g.nodes.length >= 4 && g.nodes.length <= 2000) {
        const gen = ++S.workerGen, n = g.nodes.length, pos = new Float32Array(n * 3), idxM = new Map(), eI = [];
        for (let i = 0; i < n; i += 1) { pos[i * 3] = g.nodes[i].x || 0; pos[i * 3 + 1] = g.nodes[i].y || 0; pos[i * 3 + 2] = g.nodes[i].z || 0; idxM.set(g.nodes[i].id, i); }
        for (const e of g.edges || []) { const a = idxM.get(e.source), b = idxM.get(e.target); if (a !== undefined && b !== undefined) eI.push(a, b); }
        const ea = new Int32Array(eI); worker.postMessage({ generation: gen, positions: pos, edges: ea }, [pos.buffer, ea.buffer]);
      }
    },
    setSelection(sel) { S.selection = sel; if (sel) S.targetYaw = S.yaw; updateDrawerOff(); upActive(); },
    setProbeResult(pr) { S.probeResult = pr; if (!pr) S.probeHoverId = ""; if (S.mode === "vector") uploadVector(); wake(); },
    setProbeHover(id) { const nx = id || ""; if (S.probeHoverId === nx) return; S.probeHoverId = nx; S.lastLabelMs = 0; if (S.mode === "vector") uploadVector(); wake(); },
    flyTo(wx, wy, wz, tz) {
      const td = clamp(3.2 / Math.max(0.5, tz || 1.8), 0.16, 6.0);
      if (S.reducedMotion) { S.flyAnim = null; S.target = [wx || 0, wy || 0, wz || 0]; S.distance = S.targetDist = td; wake(); return; }
      S.flyAnim = { fromT: S.target.slice(), toT: [wx || 0, wy || 0, wz || 0], fromD: S.distance, toD: td, startMs: performance.now(), durationMs: 720 };
      wake();
    },
    dispose() {
      if (S.disposed) return;
      S.disposed = true;
      while (cleanup.length) { try { cleanup.pop()(); } catch (_) {} }
      if (worker) { try { worker.terminate(); } catch (_) {} }
      S.labelPool = [];
      if (opts.overlayLabels) opts.overlayLabels.innerHTML = "";
      try {
        [pBuf, cBuf, sBuf, aBuf, kBuf, lpBuf, lcBuf].forEach((b) => gl.deleteBuffer(b));
        gl.deleteVertexArray(ptVao); gl.deleteVertexArray(lnVao); gl.deleteProgram(ptProg); gl.deleteProgram(lnProg);
        const ext = gl.getExtension("WEBGL_lose_context"); if (ext && typeof ext.loseContext === "function") ext.loseContext();
      } catch (_) {}
      S.ptPos = new Float32Array(0); S.ptMeta = []; S.vectorData = null; S.graphData = null;
    },
  };
}

const MemoryAtlas3D = { create, perspectiveMatrix, lookAtMatrix, mulMat4, projectPoint3D, cleanDisplayLabel, POINT_VERT_SRC, POINT_FRAG_SRC, LINE_VERT_SRC, LINE_FRAG_SRC };
if (typeof window !== "undefined") window.MemoryAtlas3D = MemoryAtlas3D;
export default MemoryAtlas3D;

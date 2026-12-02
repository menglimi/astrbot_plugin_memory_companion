/* ============================================================
   记忆星图 · Memory Atlas — Native WebGL2 3D Engine (Clean-Room MIT)
   ============================================================ */
const { abs, min, max, sin, cos, hypot, sqrt, tan, exp, log2, round, ceil, PI } = Math;
const F32 = Float32Array, isA = Array.isArray, isFin = Number.isFinite, isFn = (f) => typeof f === "function";

const POINT_VERT_SRC = `#version 300 es
precision highp float;
layout(location=0) in vec3 aPos;layout(location=1) in vec3 aColor;layout(location=2) in float aSize;layout(location=3) in float aAlpha;layout(location=4) in float aKind;
uniform mat4 uMVP;uniform float uDpr,uTime,uPointScale;
out vec3 vColor;out float vAlpha,vKind,vDepth;
void main(){
vec4 clip=uMVP*vec4(aPos,1.0);gl_Position=clip;
float w=max(0.08,clip.w),pulse=(aKind>0.5&&aKind<2.5)?(1.0+0.06*sin(uTime*2.8+aPos.x*5.0+aPos.y*3.0)):1.0;
float px=aSize*uPointScale*uDpr*pulse*clamp(pow(2.6/w,0.28),0.58,1.68);
float lo=(aKind>1.5&&aKind<2.5)?5.5*uDpr:(aKind>0.5?3.8*uDpr:2.0*uDpr);
float hi=(aKind>1.5&&aKind<2.5)?17.5*uDpr:(aKind>0.5?11.5*uDpr:6.2*uDpr);
gl_PointSize=clamp(px,lo,hi);vColor=aColor;vAlpha=aAlpha*smoothstep(0.03,0.14,clip.w);vKind=aKind;vDepth=clamp(1.06-(w-0.5)*0.11,0.34,1.0);
}`;

const POINT_FRAG_SRC = `#version 300 es
precision highp float;
in vec3 vColor;in float vAlpha,vKind,vDepth;
uniform float uIsLight;uniform vec3 uAccent,uSurface;
out vec4 outColor;
void main(){
if(vAlpha<=0.01)discard;
vec2 uv=gl_PointCoord*2.0-1.0;float d=length(uv);if(d>1.0)discard;
vec3 col=vColor,warm=vec3(1.0,0.98,0.92);float a=0.0,L=uIsLight,d2=d*d;
if(vKind>2.5){
if(L>0.5){float f=1.0-smoothstep(0.32,0.72,d),rm=(1.0-smoothstep(0.68,0.82,d))*smoothstep(0.50,0.64,d);col=mix(vColor,uSurface,(1.0-smoothstep(0.0,0.34,d))*0.28);a=max(f*0.78,rm*0.36);}
else{float c=1.0-smoothstep(0.24,0.54,d),h=exp(-d2*9.5)*0.24,g=(exp(-abs(uv.x)*14.0-abs(uv.y)*3.4)+exp(-abs(uv.y)*14.0-abs(uv.x)*3.4))*0.34;col=mix(vColor,warm,c*0.52);a=max(c*0.96,h+g*(1.0-smoothstep(0.18,0.92,d)));}
}else if(vKind>1.5){
if(L>0.5){float c=1.0-smoothstep(0.38,0.56,d),w1=(1.0-smoothstep(0.52,0.62,d))*smoothstep(0.36,0.46,d),r2=(1.0-smoothstep(0.84,0.96,d))*smoothstep(0.70,0.80,d);col=mix(mix(vColor,uAccent,r2*0.18),uSurface,w1*0.92);a=max(c*0.96,max(w1*0.94,r2*0.44));}
else{float c=1.0-smoothstep(0.24,0.44,d),r1=(1.0-smoothstep(0.60,0.68,d))*smoothstep(0.50,0.57,d),r2=(1.0-smoothstep(0.88,0.96,d))*smoothstep(0.78,0.85,d);col=mix(vColor,warm,clamp(c*0.52+r1*0.35,0.0,1.0));a=max(c,max(r1*0.92,r2*0.62))+exp(-d2*8.0)*0.22;}
}else if(vKind>0.5){
float nd=exp(-min(abs(uv.x),abs(uv.y))*16.0-d*2.8),c=1.0-smoothstep(0.18,0.44,d),h=L>0.5?exp(-d2*5.5)*0.12:exp(-d2*9.5)*0.22;
a=clamp(max(c,nd*0.85)+h,0.0,1.0);if(a<0.025)discard;col=mix(vColor,L>0.5?uSurface:warm,c*(L>0.5?0.62:0.56));
}else{
if(L>0.5){col=mix(vColor,uSurface,(1.0-smoothstep(0.0,0.34,d))*0.38);a=(1.0-smoothstep(0.32,0.72,d))*0.86;}
else{float c=1.0-smoothstep(0.24,0.56,d);col=mix(vColor,warm,c*0.42);a=max(c*0.94,exp(-d2*11.5)*0.22);}
}
outColor=vec4(col,clamp(a*vAlpha*vDepth,0.0,1.0));
}`;

const LINE_VERT_SRC = `#version 300 es
precision highp float;
layout(location=0) in vec3 aPos;layout(location=1) in vec4 aColor;
uniform mat4 uMVP;uniform vec3 uCamPos;uniform float uLodDist;
out vec4 vColor;
void main(){gl_Position=uMVP*vec4(aPos,1.0);vColor=vec4(aColor.rgb,aColor.a*clamp(1.24-distance(aPos,uCamPos)/max(1.0,uLodDist),0.22,1.0));}`;

const LINE_FRAG_SRC = `#version 300 es
precision highp float;
in vec4 vColor;out vec4 outColor;
void main(){if(vColor.a<=0.01)discard;outColor=vColor;}`;

const NEBULA_VERT_SRC = `#version 300 es
precision highp float;
layout(location=0) in vec4 aPosRad;layout(location=1) in vec4 aColAlp;layout(location=2) in vec3 aCorner;
uniform mat4 uProj,uView;uniform float uCamDist;
out vec2 vUv;out vec3 vColor;out float vAlpha,vSeed;
void main(){
vec4 vp=uView*vec4(aPosRad.xyz,1.0);float cd=-vp.z;
vp.xy+=aCorner.xy*aPosRad.w*step(0.12,cd);gl_Position=uProj*vp;
vUv=aCorner.xy;vColor=aColAlp.rgb;vSeed=aCorner.z;
vAlpha=aColAlp.a*smoothstep(0.26,1.18,cd)*smoothstep(0.42,1.35,uCamDist);
}`;

const NEBULA_FRAG_SRC = `#version 300 es
precision highp float;
in vec2 vUv;in vec3 vColor;in float vAlpha,vSeed;
uniform float uIsLight,uNebulaAlpha;out vec4 outColor;
void main(){
float a0=vAlpha*uNebulaAlpha;if(a0<=0.004)discard;
float r2=dot(vUv,vUv);if(r2>=1.0)discard;
float r=sqrt(r2),ang=r>1e-4?atan(vUv.y,vUv.x):0.0;
float w1=sin(ang*2.0+vSeed*6.283+r*2.2),w2=cos(ang*3.0-vSeed*11.3+r*3.1),w3=sin(ang*5.0+vSeed*4.7-r*1.8);
float d=r*(1.22+(w1*0.11+w2*0.07+w3*0.04)*smoothstep(0.08,0.65,r));if(d>=1.0)discard;
float d2=d*d,edge=1.0-smoothstep(0.58,1.0,d),core=exp(-d2*4.2),veil=exp(-d2*1.65)*0.42;
float wisp=1.0+(0.14*w1+0.08*w2)*smoothstep(0.12,0.55,d)*(1.0-smoothstep(0.62,0.98,d));
float den=clamp((core*0.72+veil)*edge*wisp,0.0,1.0);
vec3 col=uIsLight>0.5?mix(vColor,vec3(0.98,0.99,1.0),smoothstep(0.45,0.95,d)*0.14):mix(vColor*0.88,min(vec3(1.0),vColor*1.16+vec3(0.06,0.05,0.04)),core*0.55);
float oa=clamp(den*a0,0.0,uIsLight>0.5?0.34:0.44);if(oa<=0.003)discard;
outColor=vec4(col,oa);
}`;

const QUAD = [-1, -1, 1, -1, 1, 1, -1, -1, 1, 1, -1, 1], DEF_PAL = [[254, 222, 134], [118, 188, 255], [74, 222, 206]];
const rgb01 = (a) => (isA(a) && a.length >= 3 ? [a[0] / 255, a[1] / 255, a[2] / 255] : [0.78, 0.86, 0.96]);
const rgba4 = (c, a) => [c[0], c[1], c[2], a], clamp = (v, lo, hi) => max(lo, min(hi, v));
const mix3 = (a, b, f) => [a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f];
const easeOutQuint = (t) => { const i = 1 - clamp(t, 0, 1); return 1 - i * i * i * i * i; };
const isLeafT = (n) => !!n && (n.node_type === "memory" || n.node_type === "cue");
const perfNow = () => (typeof performance !== "undefined" ? performance.now() : Date.now());
const cleanDisplayLabel = (s) => { const b = String(s || "").replace(/^(?:[\[\(【]?\s*(?:在\s*)?(?:\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}[日号]?|\d{1,2}[-/.月]\d{1,2}[日号]?)(?:\s*(?:凌晨|清晨|早上|上午|中午|下午|傍晚|晚上|深夜|半夜|夜间|晚间))?(?:\s*\d{1,2}(?::\d{2}(?::\d{2})?|[点时](?:\d{1,2}分?|半|多|左右)?))?\s*[\]\)】]?[\s,，:：、\-—·]+)+/u, "").trim(); return b.replace(/\s*[\(（]\s*\d{5,}(?:[….·]*|\s*)\s*[\)）]\s*/g, " ").replace(/\s{2,}/g, " ").trim() || b || String(s || "").trim(); };

export function perspectiveMatrix(fov, asp, near, far, ox = 0, oy = 0, out) {
  const f = 1 / tan(fov * 0.5), nf = 1 / (near - far), m = out || new F32(16);
  if (out) m.fill(0);
  m[0] = f / max(0.05, asp); m[5] = f; m[8] = ox; m[9] = oy; m[10] = (far + near) * nf; m[11] = -1; m[14] = 2 * far * near * nf;
  return m;
}
export function lookAtMatrix(eye, tgt, up, out) {
  let zx = eye[0] - tgt[0], zy = eye[1] - tgt[1], zz = eye[2] - tgt[2], l = hypot(zx, zy, zz) || 1;
  zx /= l; zy /= l; zz /= l;
  let xx = up[1] * zz - up[2] * zy, xy = up[2] * zx - up[0] * zz, xz = up[0] * zy - up[1] * zx;
  l = hypot(xx, xy, xz) || 1; xx /= l; xy /= l; xz /= l;
  const yx = zy * xz - zz * xy, yy = zz * xx - zx * xz, yz = zx * xy - zy * xx, m = out || new F32(16);
  m.set([xx, yx, zx, 0, xy, yy, zy, 0, xz, yz, zz, 0, -(xx * eye[0] + xy * eye[1] + xz * eye[2]), -(yx * eye[0] + yy * eye[1] + yz * eye[2]), -(zx * eye[0] + zy * eye[1] + zz * eye[2]), 1]);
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
  return { sx: (((mvp[0] * x + mvp[4] * y + mvp[8] * z + mvp[12]) / cw) * 0.5 + 0.5) * w, sy: (0.5 - ((mvp[1] * x + mvp[5] * y + mvp[9] * z + mvp[13]) / cw) * 0.5) * h, depth: cw };
}

function createInline3DLayoutWorker() {
  if (typeof Worker !== "function" || typeof Blob !== "function" || typeof URL === "undefined" || !isFn(URL.createObjectURL)) return null;
  const code = `self.onmessage=function(ev){var m=ev.data||{},g=m.generation||0,p=m.positions,e=m.edges;if(!p||!p.length){self.postMessage({generation:g,positions:p});return;}var n=Math.floor(p.length/3),o=new Float32Array(p),st=n<=400?16:9,ec=e?Math.floor(e.length/2):0;for(var s=0;s<st;s++){var lr=0.14*(1-s/(st+2));for(var k=0;k<ec;k++){var a=e[k*2]*3,b=e[k*2+1]*3,dx=o[b]-o[a],dy=o[b+1]-o[a+1],dz=o[b+2]-o[a+2],d=Math.sqrt(dx*dx+dy*dy+dz*dz)+0.01,pl=(d-0.3)*0.055*lr,fx=dx/d*pl,fy=dy/d*pl,fz=dz/d*pl;o[a]+=fx;o[a+1]+=fy;o[a+2]+=fz;o[b]-=fx;o[b+1]-=fy;o[b+2]-=fz;}var sk=Math.min(8,Math.max(1,n-1));for(var i=0;i<n;i++){var ix=o[i*3],iy=o[i*3+1],iz=o[i*3+2],rx=0,ry=0,rz=0;for(var q=0;q<sk;q++){var j=(i*37+q*97+s*13+1)%n;if(j===i)continue;var ddx=ix-o[j*3],ddy=iy-o[j*3+1],ddz=iz-o[j*3+2],iv=0.014/(ddx*ddx+ddy*ddy+ddz*ddz+0.05);rx+=ddx*iv;ry+=ddy*iv;rz+=ddz*iv;}o[i*3]=(ix+rx*lr)*0.992;o[i*3+1]=(iy+ry*lr)*0.992;o[i*3+2]=(iz+rz*lr)*0.992;}}self.postMessage({generation:g,positions:o},[o.buffer]);};`;
  try { const u = URL.createObjectURL(new Blob([code], { type: "application/javascript" })), w = new Worker(u); URL.revokeObjectURL(u); return w; } catch (_) { return null; }
}

function compileProgram(gl, vSrc, fSrc) {
  const warn = (m, ...a) => typeof console !== "undefined" && console.warn && console.warn(m, ...a);
  const mk = (tp, src) => {
    const sh = gl.createShader(tp);
    if (!sh) throw new Error("无法创建 WebGL2 着色器");
    gl.shaderSource(sh, src); gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      const info = String(gl.getShaderInfoLog(sh) || "").trim(), lost = isFn(gl.isContextLost) && gl.isContextLost();
      warn("[MemoryAtlas3D] shader compile failed:", tp === gl.VERTEX_SHADER ? "VERTEX" : "FRAGMENT", info || (lost ? "(context lost)" : "(empty log)"));
      gl.deleteShader(sh); throw new Error(lost ? "WebGL2 上下文已失效" : info || "shader compile error");
    }
    return sh;
  };
  const vs = mk(gl.VERTEX_SHADER, vSrc), fs = mk(gl.FRAGMENT_SHADER, fSrc), p = gl.createProgram();
  gl.attachShader(p, vs); gl.attachShader(p, fs); gl.linkProgram(p); gl.deleteShader(vs); gl.deleteShader(fs);
  if (!gl.getProgramParameter(p, gl.LINK_STATUS)) {
    const info = String(gl.getProgramInfoLog(p) || "").trim();
    warn("[MemoryAtlas3D] program link failed:", info || "(empty log)");
    gl.deleteProgram(p); throw new Error(info || "program link error");
  }
  return p;
}

const pushSeg = (p, c, ax, ay, az, bx, by, bz, col, a) => { p.push(ax, ay, az, bx, by, bz); c.push(col[0], col[1], col[2], a, col[0], col[1], col[2], a); };
function appendArc(oP, oC, a, b, cA, cB, segs, bowF) {
  const n = max(2, segs || 5), [ax, ay, az] = a, [bx, by, bz] = b, mx = (ax + bx) * 0.5, my = (ay + by) * 0.5, mz = (az + bz) * 0.5;
  const bow = min(0.28, hypot(bx - ax, by - ay, bz - az) * (bowF || 0.16)), ml = hypot(mx, my, mz) || 1;
  const cx = mx + (ml > 0.08 ? (mx / ml) * bow : 0), cy = my + (ml > 0.08 ? (my / ml) * bow : bow), cz = mz + (ml > 0.08 ? (mz / ml) * bow : 0);
  let px = ax, py = ay, pz = az, pr = cA[0], pg = cA[1], pb = cA[2], pa = cA[3];
  for (let s = 1; s <= n; s++) {
    const t = s / n, iv = 1 - t, i2 = iv * iv, m2 = 2 * iv * t, t2 = t * t;
    const qx = i2 * ax + m2 * cx + t2 * bx, qy = i2 * ay + m2 * cy + t2 * by, qz = i2 * az + m2 * cz + t2 * bz;
    const qr = cA[0] + (cB[0] - cA[0]) * t, qg = cA[1] + (cB[1] - cA[1]) * t, qb = cA[2] + (cB[2] - cA[2]) * t, qa = cA[3] + (cB[3] - cA[3]) * t;
    oP.push(px, py, pz, qx, qy, qz); oC.push(pr, pg, pb, pa, qr, qg, qb, qa);
    px = qx; py = qy; pz = qz; pr = qr; pg = qg; pb = qb; pa = qa;
  }
}

export function create(options) {
  const opts = options || {}, canvas = opts.canvas;
  if (!canvas || !isFn(canvas.getContext)) throw new Error("WebGL2 画布不可用");
  const gl = canvas.getContext("webgl2", { antialias: true, alpha: true, depth: true, premultipliedAlpha: true, preserveDrawingBuffer: true, powerPreference: "high-performance" });
  if (!gl || (isFn(gl.isContextLost) && gl.isContextLost())) throw new Error(gl ? "WebGL2 上下文已失效" : "当前浏览器或 WebView 未启用 WebGL2");
  const ptProg = compileProgram(gl, POINT_VERT_SRC, POINT_FRAG_SRC), lnProg = compileProgram(gl, LINE_VERT_SRC, LINE_FRAG_SRC), nbProg = compileProgram(gl, NEBULA_VERT_SRC, NEBULA_FRAG_SRC);
  const uLoc = (p, ns) => Object.fromEntries(ns.map((n) => [n, gl.getUniformLocation(p, n)]));
  const ptU = uLoc(ptProg, ["uMVP", "uDpr", "uTime", "uPointScale", "uIsLight", "uAccent", "uSurface"]);
  const lnU = uLoc(lnProg, ["uMVP", "uCamPos", "uLodDist"]);
  const nbU = uLoc(nbProg, ["uProj", "uView", "uCamDist", "uIsLight", "uNebulaAlpha"]);
  const bufs = Array.from({ length: 8 }, () => gl.createBuffer()), [pBuf, cBuf, sBuf, aBuf, kBuf, lpBuf, lcBuf, nbBuf] = bufs;
  const vaos = Array.from({ length: 3 }, () => gl.createVertexArray()), [ptVao, lnVao, nbVao] = vaos;
  const bV = (v) => gl.bindVertexArray(v), bindA = (b, loc, sz, st = 0, of = 0) => { gl.bindBuffer(gl.ARRAY_BUFFER, b); gl.enableVertexAttribArray(loc); gl.vertexAttribPointer(loc, sz, gl.FLOAT, false, st, of); };
  bV(ptVao); bindA(pBuf, 0, 3); bindA(cBuf, 1, 3); bindA(sBuf, 2, 1); bindA(aBuf, 3, 1); bindA(kBuf, 4, 1);
  bV(lnVao); bindA(lpBuf, 0, 3); bindA(lcBuf, 1, 4);
  bV(nbVao); bindA(nbBuf, 0, 4, 44, 0); bindA(nbBuf, 1, 4, 44, 16); bindA(nbBuf, 2, 3, 44, 32);
  bV(null);
  const worker = createInline3DLayoutWorker();

  const S = {
    disposed: false, w: max(200, opts.width || 800), h: max(200, opts.height || 560), dpr: opts.dpr || 1,
    stageTheme: opts.stageTheme || (opts.tokens && opts.tokens.isLight ? "light" : "dark"),
    tokens: opts.tokens || { isLight: false, accent: [188, 218, 245], gold: [254, 222, 134], surface: [15, 20, 34], space1: [7, 10, 20], clusterPalette: DEF_PAL },
    redM: !!opts.reducedMotion, mot: opts.motionEnabled !== false, nbOn: opts.showNebula !== false, nbA: opts.showNebula === false ? 0 : 1, tier: opts.perfTier || "balanced",
    eDen: "backbone", mode: "vector", vData: null, vMask: null, colorBy: "cluster",
    gData: null, visIds: null, sel: null, probe: null, pHov: "", wGen: 0,
    yaw: 0.48, pitch: 0.34, dist: 3.15, tYaw: 0.48, tPitch: 0.34, tDist: 3.15, tgt: [0, 0, 0],
    fly: null, lastMs: 0, pMat: new F32(16), vMat: new F32(16), mvp: new F32(16),
    eye: new F32([0, 0, 3.15]), up3: [0, 1, 0], acc3: new F32(3), surf3: new F32(3),
    drX: 0, drY: 0, ptCnt: 0, ptPos: new F32(0), ptMeta: [], lnCnt: 0, nbCnt: 0,
    lblMs: 0, pickMs: 0, lblPool: [], drag: false, hoveringHit: false, pan: false, moved: false,
    lx: 0, ly: 0, sx: 0, sy: 0, ptrs: new Map(), pDist: 0,
  };
  const wake = () => { if (isFn(opts.onNeedFrame)) opts.onNeedFrame(); };
  const syncTok = () => { S.acc3.set(rgb01(S.tokens.accent)); S.surf3.set(rgb01(S.tokens.surface)); };
  const palCol = (id) => { const p = S.tokens.clusterPalette || DEF_PAL; return rgb01(p[abs(id || 0) % p.length]); };
  const proj = (x, y, z) => projectPoint3D(x, y, z, S.mvp, S.w, S.h);
  const cls = (k, on) => canvas.classList && canvas.classList.toggle(k, on);
  const setFly = (toT, toD, dur) => { if (S.redM) { S.fly = null; S.tgt = toT; S.dist = S.tDist = toD; } else S.fly = { fT: S.tgt.slice(), tT: toT, fD: S.dist, tD: toD, s: perfNow(), d: dur }; wake(); };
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
    S.drX = S.drY = 0;
    const d = typeof document !== "undefined" ? document.getElementById("drawer") : null;
    if (!d || !d.classList.contains("is-open")) return;
    if (S.w >= 900) S.drX = ((d.getBoundingClientRect().width || 400) / S.w) * 0.55;
    else if (S.w < 768) S.drY = -((d.getBoundingClientRect().height || S.h * 0.5) / S.h) * 0.45;
  }

  function resize(w, h, dpr) {
    S.w = max(200, round(w || S.w)); S.h = max(200, round(h || S.h)); S.dpr = min(S.w < 768 ? 1.25 : 1.5, dpr || S.dpr || 1);
    canvas.width = round(S.w * S.dpr); canvas.height = round(S.h * S.dpr); gl.viewport(0, 0, canvas.width, canvas.height); updateDrawerOff(); wake();
  }
  resize(S.w, S.h, S.dpr);

  function camEye() {
    const cp = cos(S.pitch);
    S.eye[0] = S.tgt[0] + S.dist * cp * sin(S.yaw); S.eye[1] = S.tgt[1] + S.dist * sin(S.pitch); S.eye[2] = S.tgt[2] + S.dist * cp * cos(S.yaw);
    return S.eye;
  }

  function ptColor(vs, i) {
    const t = S.tokens, c = vs.columns;
    if (S.colorBy === "cluster") return palCol(c.c[i]);
    if (S.colorBy === "time") {
      const lo = (vs.timeline && vs.timeline.min_ts) || 0, hi = (vs.timeline && vs.timeline.max_ts) || 0, ts = (c.ts && c.ts[i]) || 0;
      return mix3(rgb01(t.fact), rgb01(t.gold), hi > lo && ts > 0 ? clamp((ts - lo) / (hi - lo), 0, 1) : 0.5);
    }
    if (S.colorBy === "emotion") { const em = (vs.emotion_dict || [])[c.em[i]] || "none"; return rgb01(em === "warm" ? t.gold : em === "scar" ? t.danger : em === "vulnerable" ? t.external : t.text3); }
    const sc = (vs.scope_dict || [])[c.s[i]] || "unknown";
    return rgb01(sc === "private" ? t.private : sc === "group" ? t.group : sc === "personal" ? t.personal : t.external);
  }

  function resolveNbrs(vs, selI, provided) {
    const mask = S.vMask, c = vs.columns, out = [], seen = new Set([selI]);
    const add = (i) => { if (i >= 0 && i < vs.count && !seen.has(i) && (!mask || mask[i])) { seen.add(i); out.push(i); } };
    if (isA(provided)) provided.forEach(add);
    if (out.length < 6 && isA(vs.knn_links)) for (let i = 0; i < vs.knn_links.length && out.length < 8; i++) { const l = vs.knn_links[i]; add(l[0] === selI ? l[1] : l[1] === selI ? l[0] : -1); }
    if (out.length < 6 && vs.count > 1) {
      const fx = c.x[selI], fy = c.y[selI], fz = c.z[selI] || 0, fc = c.c[selI], cands = [];
      for (let i = 0; i < vs.count; i++) {
        if (seen.has(i) || (mask && !mask[i])) continue;
        const dx = c.x[i] - fx, dy = c.y[i] - fy, dz = (c.z[i] || 0) - fz;
        cands.push([dx * dx + dy * dy + dz * dz + (c.c[i] === fc ? 0 : 0.35), i]);
      }
      cands.sort((a, b) => a[0] - b[0]);
      for (let i = 0; i < cands.length && out.length < 8; i++) add(cands[i][1]);
    }
    return out;
  }

  function addRings(oP, oC) {
    const isL = !!S.tokens.isLight, rc = isL ? [0.28, 0.37, 0.54] : rgb01(S.tokens.accent), a = isL ? 0.085 : 0.08, n = 64, r = 1.2;
    for (let i = 0; i < n; i++) {
      const a0 = (PI * 2 * i) / n, a1 = (PI * 2 * (i + 1)) / n, c0 = cos(a0) * r, s0 = sin(a0) * r, c1 = cos(a1) * r, s1 = sin(a1) * r;
      pushSeg(oP, oC, c0, 0, s0, c1, 0, s1, rc, a); pushSeg(oP, oC, c0, s0, 0, c1, s1, 0, rc, a * 0.65);
    }
  }

  function addProbe(oP, oC) {
    const pr = S.probe;
    if (!pr || !pr.probe_point || !isA(pr.hits)) return;
    const pp = pr.probe_point, p3 = [pp.x, pp.y, pp.z || 0], gold = rgb01(S.tokens.gold), acc = rgb01(S.tokens.accent), hov = S.pHov;
    for (const h of pr.hits) {
      const isH = !!(hov && h.memory_id === hov), dm = hov && !isH ? 0.32 : 1;
      appendArc(oP, oC, p3, [h.x, h.y, h.z || 0], isH ? [1, 0.96, 0.82, 0.98] : rgba4(gold, 0.94 * dm), isH ? rgba4(gold, 0.85) : rgba4(acc, 0.36 * dm), isH ? 8 : 6, isH ? 0.17 : 0.14);
    }
  }

  function pushPuff(o, x, y, z, rad, c, al, sd) { for (let k = 0; k < 12; k += 2) o.push(x, y, z, rad, c[0], c[1], c[2], al, QUAD[k], QUAD[k + 1], sd); }
  function pushCloud(o, cx, cy, cz, br, rgb, al, id, isL) {
    if (al <= 0.005) return;
    const eco = S.tier === "eco", R = br * (isL ? 2.12 : 2.28), sd = abs(id || 0) * 1.61803 + 0.37;
    pushPuff(o, cx, cy, cz, R, rgb, al * (eco ? 1.15 : 1), sd);
    if (eco) return;
    const th = sd * 2.39996, ph = ((sd * 1.31) % PI) - PI * 0.5, cp = cos(ph), ux = cos(th) * cp, uy = sin(ph), uz = sin(th) * cp;
    const vx = -sin(th), vy = cp * 0.45, vz = cos(th), vl = hypot(vx, vy, vz) || 1, f = br * 0.58;
    pushPuff(o, cx + ux * f, cy + uy * f, cz + uz * f, R * 0.78, isL ? rgb : mix3(rgb, [1, 0.96, 0.88], 0.14), al * 0.64, sd + 1.73);
    pushPuff(o, cx + (vx / vl * 0.44 - ux * 0.42) * br, cy + (vy / vl * 0.44 - uy * 0.42) * br, cz + (vz / vl * 0.44 - uz * 0.42) * br, R * 0.72, mix3(rgb, S.acc3, 0.18), al * 0.56, sd + 3.41);
  }

  const upBuf = (b, arr) => { gl.bindBuffer(gl.ARRAY_BUFFER, b); gl.bufferData(gl.ARRAY_BUFFER, arr, gl.STATIC_DRAW); };
  const upPts = (pos, col, sz, al, kd, meta) => { S.ptCnt = meta.length; S.ptPos = new F32(pos); S.ptMeta = meta; upBuf(pBuf, S.ptPos); upBuf(cBuf, new F32(col)); upBuf(sBuf, new F32(sz)); upBuf(aBuf, new F32(al)); upBuf(kBuf, new F32(kd)); };
  const upLns = (lP, lC) => { S.lnCnt = (lP.length / 3) | 0; upBuf(lpBuf, new F32(lP)); upBuf(lcBuf, new F32(lC)); };
  const upNb = (nV) => { S.nbCnt = (nV.length / 11) | 0; upBuf(nbBuf, new F32(nV)); };
  function uploadVector() {
    const vs = S.vData;
    if (!vs || !vs.count) { S.ptCnt = S.lnCnt = S.nbCnt = 0; return; }
    const c = vs.columns, { x: cx, y: cy, z: cz, w: cw, d: cd, id: cid } = c, mask = S.vMask, n = vs.count, pos = [], col = [], sz = [], al = [], kd = [], meta = [];
    const hasSel = !!(S.sel && S.sel.kind === "memory"), selId = hasSel ? S.sel.id : "";
    let selI = hasSel && isFin(S.sel.index) ? S.sel.index : -1;
    if (hasSel && (selI < 0 || selI >= n || cid[selI] !== selId)) selI = cid.indexOf(selId);
    const nbrs = selI >= 0 ? resolveNbrs(vs, selI, S.sel.neighbors).slice(0, 6) : [], nbrSet = new Set(nbrs);
    const pSet = S.probe ? S.probe.hitSet : null, dim = !!(selI >= 0 || (pSet && pSet.size));
    const gold = rgb01(S.tokens.gold), isL = !!S.tokens.isLight, pHov = S.pHov;
    const baseA = n > 3000 ? (isL ? 0.52 : 0.68) : (isL ? 0.62 : 0.80), heroes = [], clVis = new Map();
    const emit = (i, isPin, isSel, isNbr, isPH, isPHov, isMag) => {
      const mid = cid[i], hi = isSel || isPHov, foc = hi || isPH, star = isPin || isMag;
      const rgb = hi ? gold : ptColor(vs, i), imp = (cw[i] || 30) / 100, isMid = !star && (cd[i] === 3 || imp >= 0.62);
      pos.push(cx[i], cy[i], cz[i] || 0); col.push(rgb[0], rgb[1], rgb[2]);
      sz.push(hi ? 11.5 : isPH ? 8.8 : isNbr ? 6.6 : isPin ? 6.8 : isMag ? 5.6 : isMid ? 3.8 : 2.2 + imp * 0.9);
      al.push(foc ? 1 : isNbr ? 0.96 : star ? (isL ? 0.92 : 0.94) : dim ? (isL ? 0.16 : 0.15) : isMid ? (isL ? 0.78 : 0.88) : baseA);
      kd.push(hi ? 2 : star ? 1 : 0);
      meta.push({ kind: "memory", id: mid, index: i, label: cleanDisplayLabel((c.lbl && c.lbl[i]) || mid), role: foc ? "focus" : isNbr ? "neighbor" : "normal", priority: isSel ? 240 : isPHov ? 235 : isPH ? 210 : isNbr ? 170 : (isPin ? 86 : 28) + (cw[i] || 0) * 0.4 });
    };
    const heroCap = min(140, max(12, round(n * 0.05)));
    let magH = 0;
    for (let i = 0; i < n; i++) {
      if (mask && !mask[i]) continue;
      if (c.c) clVis.set(c.c[i], (clVis.get(c.c[i]) || 0) + 1);
      const mid = cid[i], isPin = cd[i] === 4, isSel = i === selI, isNbr = nbrSet.has(i), isPH = !!(pSet && pSet.has(mid)), isPHov = !!(pHov && mid === pHov);
      const isMag = !isPin && (cw[i] || 0) >= 84 && magH < heroCap;
      if (isMag) magH++;
      if (isSel || isPHov || isPH || isNbr || isPin || isMag) heroes.push([i, isPin, isSel, isNbr, isPH, isPHov, isMag]); else emit(i, false, false, false, false, false, false);
    }
    for (const h of heroes) emit(...h);
    upPts(pos, col, sz, al, kd, meta);
    const nV = [], selCid = selI >= 0 && c.c ? c.c[selI] : null;
    for (const cl of vs.clusters || []) {
      const vc = clVis.get(cl.id) || 0;
      if (mask && c.c && vc <= 0) continue;
      const vf = mask && c.c ? 0.55 + 0.45 * clamp(vc / max(1, cl.count || 1), 0, 1) : 1;
      const fm = selCid !== null ? (cl.id === selCid ? 0.86 : 0.30) : (dim ? 0.44 : 1);
      pushCloud(nV, cl.cx || 0, cl.cy || 0, cl.cz || 0, clamp(cl.radius || 0.20, 0.14, 0.42), palCol(cl.id), (isL ? 0.21 : 0.30) * vf * fm * (S.colorBy === "cluster" ? 1 : 0.85), cl.id, isL);
    }
    upNb(nV);
    const lP = [], lC = [], links = vs.knn_links || [], acc = rgb01(S.tokens.accent);
    addRings(lP, lC);
    if (S.eDen !== "focus" && links.length) {
      const lim = min(links.length, S.eDen === "all" ? 2600 : 700), la = (isL ? 0.11 : 0.09) * (dim ? 0.24 : 1), lc = isL ? [0.29, 0.38, 0.56] : acc;
      for (let i = 0; i < lim; i++) { const [a, b] = links[i]; if (!mask || (mask[a] && mask[b])) pushSeg(lP, lC, cx[a], cy[a], cz[a] || 0, cx[b], cy[b], cz[b] || 0, lc, la); }
    }
    if (selI >= 0 && nbrs.length) {
      const f3 = [cx[selI], cy[selI], cz[selI] || 0], rH = isL ? rgba4(acc, 0.82) : rgba4(gold, 0.90), rT = rgba4(acc, isL ? 0.34 : 0.42);
      for (const nb of nbrs) appendArc(lP, lC, f3, [cx[nb], cy[nb], cz[nb] || 0], rH, rT, 7, 0.16);
    }
    addProbe(lP, lC); upLns(lP, lC);
  }
  function uploadGraph() {
    const g = S.gData;
    if (!g || !isA(g.nodes) || !g.nodes.length) { S.ptCnt = S.lnCnt = S.nbCnt = 0; return; }
    const vis = S.visIds, t = S.tokens, nc = t.nodeColors || {}, selId = S.sel && S.sel.kind === "node" ? S.sel.id : "", sNbr = new Set();
    if (selId) for (const e of g.edges || []) { if (e.source === selId) sNbr.add(e.target); else if (e.target === selId) sNbr.add(e.source); }
    const pos = [], col = [], sz = [], al = [], kd = [], meta = [], nPos = new Map(), nMap = new Map(), fNodes = [], cmMap = new Map(), denseG = g.nodes.length > 500, isL = !!t.isLight;
    const nodeCol = (tp) => rgb01(nc[tp] || (tp === "person" ? t.gold : tp === "topic" ? t.relation : tp === "group" ? t.group : tp === "memory" ? t.private : t.accent));
    const emit = (n, isSel, isNbr) => {
      const dg = Number(n.degree || 0), pw = n.person_weight || 0, ld = log2(1 + max(0, dg)), tp = n.node_type || "topic", rgb = nodeCol(tp), isDust = isLeafT(n);
      let k = 0, s = 3.8 + ld * 0.7;
      if (tp === "bot") { k = 2; s = isL ? 11.4 : 10.8; }
      else if (tp === "person") { k = isL || pw >= 35 ? 2 : 0; s = (isL ? 6.8 : 5.8) + (pw / 100) * 3.8 + ld * 0.45; }
      else if (tp === "topic") { k = 3; s = isL ? 3.2 + ld * 0.48 : 4.6 + ld * 0.9; }
      else if (tp === "group" || tp === "window") { k = 2; s = 7.2 + ld * 0.45; }
      else if (isDust) s = (isL ? 1.7 : 2.0) + min(0.7, ld * 0.18);
      const baseA = isDust ? (isL ? (denseG ? 0.28 : 0.36) : (denseG ? 0.34 : 0.46)) : (isL && tp === "topic" ? 0.64 : 0.94);
      pos.push(n.x || 0, n.y || 0, n.z || 0); col.push(rgb[0], rgb[1], rgb[2]);
      sz.push(isSel ? max(s * 1.32, 11.2) : isNbr ? s * 1.15 : s);
      al.push(selId ? (isSel ? 1 : isNbr ? 0.96 : isDust ? 0.09 : 0.18) : baseA); kd.push(isSel ? 2 : k);
      meta.push({ kind: "node", id: n.id, data: n, label: cleanDisplayLabel(n.label || n.id), role: isSel ? "focus" : isNbr ? "neighbor" : "normal", priority: (isSel ? 240 : isNbr ? 172 : isDust ? 18 : 62) + pw * 0.4 + dg });
    };
    let hasCm = 0;
    for (const n of g.nodes) {
      const cid = n.community; if (cid !== undefined) hasCm = 1;
      if (vis && !vis.has(n.id)) continue;
      const p3 = [n.x || 0, n.y || 0, n.z || 0], isSel = n.id === selId, isNbr = sNbr.has(n.id);
      nPos.set(n.id, p3); nMap.set(n.id, n);
      if (cid !== undefined) {
        let st = cmMap.get(cid);
        if (!st) { st = { cnt: 0, sx: 0, sy: 0, sz: 0, sel: false }; cmMap.set(cid, st); }
        st.cnt++; st.sx += p3[0]; st.sy += p3[1]; st.sz += p3[2]; if (isSel) st.sel = true;
      }
      if (isSel || isNbr || !isLeafT(n)) fNodes.push([n, isSel, isNbr]); else emit(n, false, false);
    }
    for (const f of fNodes) emit(...f);
    upPts(pos, col, sz, al, kd, meta);
    const nV = [];
    if (!vis || vis.size) for (const cm of g.communities || []) {
      const st = cmMap.get(cm.id), cnt = hasCm ? (st ? st.cnt : 0) : (cm.count || 0);
      if (cnt < 2) continue;
      const cx = st ? st.sx / st.cnt : (cm.cx || 0), cy = st ? st.sy / st.cnt : (cm.cy || 0), cz = st ? st.sz / st.cnt : (cm.cz || 0);
      pushCloud(nV, cx, cy, cz, clamp(0.14 + sqrt(cnt) * 0.045, 0.18, 0.46), palCol(cm.id), (isL ? 0.20 : 0.28) * (selId ? (st && st.sel ? 0.84 : 0.34) : 1), cm.id, isL);
    }
    upNb(nV);
    const lP = [], lC = [], edges = g.edges || [], denseE = edges.length > 350;
    addRings(lP, lC);
    const gold = rgb01(t.gold), acc = rgb01(t.accent), muted = isL ? [0.29, 0.38, 0.56] : acc, dustC = nodeCol("memory");
    let fRay = 0, dustE = 0;
    for (const e of edges) {
      const a = nPos.get(e.source), b = nPos.get(e.target);
      if (!a || !b) continue;
      const isF = !!(selId && (e.source === selId || e.target === selId));
      if (S.eDen === "focus" && !isF) continue;
      if (isF && fRay < 16) { fRay++; appendArc(lP, lC, a, b, isL ? rgba4(acc, 0.84) : rgba4(gold, 0.90), rgba4(acc, isL ? 0.44 : 0.50), 6, 0.14); }
      else if (denseE && (isLeafT(nMap.get(e.source)) || isLeafT(nMap.get(e.target)))) {
        if (dustE >= (S.eDen === "all" ? 1200 : 320)) continue;
        dustE++; const c4 = rgba4(dustC, 0.045 * (selId ? 0.20 : 1)); appendArc(lP, lC, a, b, c4, c4, 2, 0.08);
      } else {
        const c4 = rgba4(muted, (denseE ? (isL ? 0.16 : 0.095) : (isL ? 0.21 : 0.12)) * (selId ? 0.22 : 1)); appendArc(lP, lC, a, b, c4, c4, 3, 0.10);
      }
    }
    upLns(lP, lC);
  }

  const labelW = (txt) => { let w = 24; for (let i = 0; i < txt.length; i++) w += txt.charCodeAt(i) > 255 ? 12.6 : 7; return w; };
  function updateDomLabels(nowMs) {
    const layer = opts.overlayLabels;
    if (!layer || nowMs - S.lblMs < 110) return;
    S.lblMs = nowMs;
    const hasFocus = !!(S.sel || (S.probe && S.probe.hits && S.probe.hits.length)), deep = S.dist < 0.85, cands = [];
    const inB = (x, y) => x >= 44 && x <= S.w - 44 && y >= 64 && y <= S.h - 64;
    if (S.mode === "vector" && S.vData && isA(S.vData.clusters) && !deep) {
      for (const cl of S.vData.clusters) { const p = proj(cl.cx, cl.cy, cl.cz || 0); if (p) cands.push({ text: cleanDisplayLabel(cl.label), sx: p.sx, sy: p.sy - 9, pri: (hasFocus ? 58 : 125) + min(25, cl.count / 12), cls: "is-cluster", op: hasFocus ? 0.34 : 0.96 }); }
    }
    const stride = deep ? 1 : (S.ptCnt > 480 ? ceil(S.ptCnt / 360) : 1), maxCh = S.mode === "graph" ? 12 : 13;
    for (let i = 0; i < S.ptCnt; i++) {
      const m = S.ptMeta[i];
      if (!m || (m.role === "normal" && (S.sel || (!deep && (i % stride !== 0 || m.priority < 64))))) continue;
      const p = proj(S.ptPos[i * 3], S.ptPos[i * 3 + 1], S.ptPos[i * 3 + 2]);
      if (!p || !inB(p.sx, p.sy) || (deep && m.role === "normal" && p.depth > S.dist * 2.2)) continue;
      const txt = m.label.length > maxCh ? m.label.slice(0, maxCh) + "…" : m.label;
      cands.push({ text: txt, sx: p.sx, sy: p.sy - 11, pri: m.role === "normal" && deep ? m.priority + max(0, 48 - p.depth * 24) : m.priority, cls: m.role === "focus" ? "is-focus" : m.role === "neighbor" ? "is-neighbor" : "", op: m.role === "normal" && hasFocus ? 0.30 : 1 });
    }
    cands.sort((a, b) => b.pri - a.pri);
    const placed = [], chosen = [], seenTxt = new Set(), isG = S.mode === "graph", maxL = S.sel ? (isG ? 16 : 7) : (S.w < 640 ? 11 : deep ? 20 : 16), padX = isG ? 10 : 6, padY = isG ? 6 : 4;
    for (let i = 0; i < cands.length && placed.length < maxL; i++) {
      const c = cands[i];
      if (!inB(c.sx, c.sy)) continue;
      if (isG && !S.sel && !deep && !c.cls) { const tk = c.text.replace(/[…\s]+$/g, "").toLowerCase(); if (seenTxt.has(tk)) continue; seenTxt.add(tk); }
      const wb = labelW(c.text), tryP = (y) => { const b = { x1: c.sx - wb * 0.5 - padX, y1: y - 24 - padY, x2: c.sx + wb * 0.5 + padX, y2: y + padY }; return placed.some((p) => !(b.x2 <= p.x1 || b.x1 >= p.x2 || b.y2 <= p.y1 || b.y1 >= p.y2)) ? null : b; };
      let dy = c.sy, box = tryP(dy);
      if (!box && c.cls === "is-neighbor") for (const o of [28, -24, 48]) { dy = c.sy + o; box = tryP(dy); if (box) break; }
      if (!box) continue;
      placed.push(box); chosen.push({ text: c.text, cls: c.cls, sx: c.sx, sy: dy, op: c.op.toFixed(2) });
    }
    const clsOf = (cl) => "atlas-label-chip" + (cl ? " " + cl : ""), xf = (x, y) => "translate3d(" + x.toFixed(1) + "px," + y.toFixed(1) + "px,0) translate(-50%,-100%)";
    if (typeof document !== "undefined" && isFn(layer.appendChild)) {
      const pool = S.lblPool;
      for (let i = 0; i < chosen.length; i++) {
        const ch = chosen[i]; let sl = pool[i];
        if (!sl) { const el = document.createElement("span"); layer.appendChild(el); sl = { el, t: "", c: "", x: -9e3, y: -9e3, o: "", v: false }; pool.push(sl); }
        const fc = clsOf(ch.cls), { el } = sl;
        if (sl.c !== fc) el.className = sl.c = fc;
        if (sl.t !== ch.text) el.textContent = sl.t = ch.text;
        if (sl.o !== ch.op) el.style.opacity = sl.o = ch.op;
        if (!sl.v) { el.style.display = ""; sl.v = true; }
        if (abs(ch.sx - sl.x) >= 0.75 || abs(ch.sy - sl.y) >= 0.75) { sl.x = ch.sx; sl.y = ch.sy; el.style.transform = xf(ch.sx, ch.sy); }
      }
      for (let i = chosen.length; i < pool.length; i++) if (pool[i].v) { pool[i].el.style.display = "none"; pool[i].v = false; }
      return;
    }
    layer.innerHTML = chosen.map((ch) => `<span class="${clsOf(ch.cls)}" style="transform:${xf(ch.sx, ch.sy)};opacity:${ch.op}">${String(ch.text || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")}</span>`).join("");
  }
  function needsFrame() {
    if (S.disposed) return 0;
    const vel = abs(S.tYaw - S.yaw) + abs(S.tPitch - S.pitch) + abs(S.tDist - S.dist);
    if (S.fly || S.drag || vel > 1e-5 || abs((S.nbOn ? 1 : 0) - S.nbA) > 1e-3) return 1;
    return S.mot && !S.redM && !S.hoveringHit && !S.sel ? 33 : 0;
  }
  const u1 = (u, v) => gl.uniform1f(u, v), uM = (u, m) => gl.uniformMatrix4fv(u, false, m), u3 = (u, v) => gl.uniform3fv(u, v);
  const drawVao = (v, mode, cnt) => { bV(v); gl.drawArrays(mode, 0, cnt); bV(null); };
  function render(nowMs) {
    if (S.disposed) return;
    const dt = S.lastMs > 0 ? clamp((nowMs - S.lastMs) / 1000, 0, 0.05) : 0;
    S.lastMs = nowMs;
    const nbT = S.nbOn ? 1 : 0;
    if (S.nbA !== nbT) {
      if (S.redM) S.nbA = nbT;
      else { const stp = max(dt, 0.016) / 0.26; S.nbA = nbT > S.nbA ? min(1, S.nbA + stp) : max(0, S.nbA - stp); }
    }
    if (S.fly) {
      const a = S.fly, p = clamp((nowMs - a.s) / a.d, 0, 1), e = easeOutQuint(p);
      for (let k = 0; k < 3; k++) S.tgt[k] = a.fT[k] + (a.tT[k] - a.fT[k]) * e;
      S.dist = S.tDist = a.fD + (a.tD - a.fD) * e;
      if (p >= 1) S.fly = null;
    } else {
      const dm = S.redM ? 1 : 1 - exp(-max(dt, 0.016) * 10.5);
      S.yaw += (S.tYaw - S.yaw) * dm; S.pitch += (S.tPitch - S.pitch) * dm; S.dist += (S.tDist - S.dist) * dm;
      if (abs(S.tYaw - S.yaw) < 1e-6) S.yaw = S.tYaw;
      if (abs(S.tPitch - S.pitch) < 1e-6) S.pitch = S.tPitch;
      if (abs(S.tDist - S.dist) < 1e-6) S.dist = S.tDist;
      if (S.mot && !S.redM && !S.drag && !S.hoveringHit && !S.sel) { const dy = dt * 0.013; S.yaw += dy; S.tYaw += dy; }
    }
    const eye = camEye(), isL = !!(S.tokens && S.tokens.isLight);
    perspectiveMatrix(PI / 3.4, S.w / max(1, S.h), 0.02, 42, S.drX, S.drY, S.pMat);
    lookAtMatrix(eye, S.tgt, S.up3, S.vMat); mulMat4(S.pMat, S.vMat, S.mvp);
    gl.clearColor(0, 0, 0, 0); gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    gl.enable(gl.BLEND); gl.enable(gl.DEPTH_TEST); gl.depthFunc(gl.LEQUAL); gl.depthMask(false);
    if (isFn(gl.blendFuncSeparate) && gl.ONE !== undefined) gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
    else gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
    if (S.nbCnt > 0 && S.nbA > 0.002) {
      gl.useProgram(nbProg); uM(nbU.uProj, S.pMat); uM(nbU.uView, S.vMat); u1(nbU.uCamDist, S.dist); u1(nbU.uIsLight, isL ? 1 : 0); u1(nbU.uNebulaAlpha, S.nbA * S.nbA * (3 - 2 * S.nbA));
      drawVao(nbVao, gl.TRIANGLES !== undefined ? gl.TRIANGLES : 4, S.nbCnt);
    }
    if (S.lnCnt > 0) { gl.useProgram(lnProg); uM(lnU.uMVP, S.mvp); u3(lnU.uCamPos, eye); u1(lnU.uLodDist, max(2.4, S.dist * 2.1)); drawVao(lnVao, gl.LINES, S.lnCnt); }
    if (S.ptCnt > 0) { gl.useProgram(ptProg); uM(ptU.uMVP, S.mvp); u1(ptU.uDpr, S.dpr); u1(ptU.uTime, nowMs * 0.001); u1(ptU.uPointScale, isL ? 1.32 : 1.38); u1(ptU.uIsLight, isL ? 1 : 0); u3(ptU.uAccent, S.acc3); u3(ptU.uSurface, S.surf3); drawVao(ptVao, gl.POINTS, S.ptCnt); }
    gl.depthMask(true); updateDomLabels(nowMs);
  }

  function pickAt(sx, sy, tol) {
    const r = tol || 14; let best = null, bestSc = Infinity, bi = -1;
    for (let i = 0; i < S.ptCnt; i++) {
      const p = proj(S.ptPos[i * 3], S.ptPos[i * 3 + 1], S.ptPos[i * 3 + 2]);
      if (!p) continue;
      const d = hypot(p.sx - sx, p.sy - sy);
      if (d <= r && d + p.depth * 0.6 < bestSc) { bestSc = d + p.depth * 0.6; best = S.ptMeta[i]; bi = i; }
    }
    if (best && bi >= 0) { best._wx = S.ptPos[bi * 3]; best._wy = S.ptPos[bi * 3 + 1]; best._wz = S.ptPos[bi * 3 + 2]; }
    return best;
  }

  function cursorAim(sx, sy) {
    const hit = pickAt(sx, sy, 22);
    if (hit && isFin(hit._wx)) return [hit._wx, hit._wy, hit._wz];
    if (S.mode === "vector" && S.vData && isA(S.vData.clusters)) {
      let bestCl = null, bd = 56;
      for (const cl of S.vData.clusters) { const p = proj(cl.cx, cl.cy, cl.cz || 0); if (p) { const d = hypot(p.sx - sx, p.sy - sy); if (d < bd) { bd = d; bestCl = cl; } } }
      if (bestCl) return [bestCl.cx, bestCl.cy, bestCl.cz || 0];
    }
    const nx = (sx / max(1, S.w)) * 2 - 1, ny = 1 - (sy / max(1, S.h)) * 2, hh = S.dist * tan(PI / 6.8), hw = hh * (S.w / max(1, S.h));
    const syw = sin(S.yaw), cyw = cos(S.yaw), sp = sin(S.pitch), cp = cos(S.pitch);
    const ax = S.tgt[0] + cyw * nx * hw - sp * syw * ny * hh, ay = S.tgt[1] + cp * ny * hh, az = S.tgt[2] - syw * nx * hw - sp * cyw * ny * hh;
    const rad = hypot(ax, ay, az);
    return rad > 1.35 ? [ax * (1.35 / rad), ay * (1.35 / rad), az * (1.35 / rad)] : [ax, ay, az];
  }

  const cleanup = [];
  const listen = (el, ev, fn, o) => { if (!el || !isFn(el.addEventListener)) return; el.addEventListener(ev, fn, o); cleanup.push(() => el.removeEventListener(ev, fn, o)); };
  const relXY = (ev) => { const r = canvas.getBoundingClientRect ? canvas.getBoundingClientRect() : { left: 0, top: 0 }; return [ev.clientX - r.left, ev.clientY - r.top]; };
  const pVals = () => [...S.ptrs.values()], tolOf = (ev, d) => (ev.pointerType === "touch" ? 18 : d);
  const resetCam = () => { S.fly = null; S.tgt = [0, 0, 0]; S.dist = S.tDist = 3.15; S.yaw = S.tYaw = 0.48; S.pitch = S.tPitch = 0.34; wake(); };

  listen(canvas, "webglcontextlost", (ev) => { ev.preventDefault(); if (isFn(opts.onContextLost)) opts.onContextLost(); });
  listen(canvas, "contextmenu", (ev) => ev.preventDefault());
  listen(canvas, "pointerleave", () => { if (S.hoveringHit) { S.hoveringHit = false; cls("is-hovering", false); wake(); } });
  listen(canvas, "pointerdown", (ev) => {
    canvas.setPointerCapture && canvas.setPointerCapture(ev.pointerId); S.fly = null;
    const [sx, sy] = relXY(ev); S.ptrs.set(ev.pointerId, { x: sx, y: sy });
    if (S.ptrs.size === 2) { const ps = pVals(); S.pDist = hypot(ps[0].x - ps[1].x, ps[0].y - ps[1].y); return; }
    S.drag = true; S.pan = ev.button === 2 || ev.shiftKey; S.moved = false; S.sx = S.lx = sx; S.sy = S.ly = sy; cls("is-dragging", true);
  });
  listen(canvas, "pointermove", (ev) => {
    const [sx, sy] = relXY(ev);
    if (S.ptrs.has(ev.pointerId)) S.ptrs.set(ev.pointerId, { x: sx, y: sy });
    if (S.ptrs.size === 2) {
      const ps = pVals(), nd = hypot(ps[0].x - ps[1].x, ps[0].y - ps[1].y);
      if (S.pDist > 8 && nd > 8) { S.tDist = clamp(S.tDist * (S.pDist / nd), 0.1, 12); wake(); }
      S.pDist = nd; S.moved = true; return;
    }
    if (S.drag) {
      const dx = sx - S.lx, dy = sy - S.ly;
      if (hypot(sx - S.sx, sy - S.sy) > 4) S.moved = true;
      if (S.pan) { const ps = S.dist * 0.0019; S.tgt[0] -= cos(S.yaw) * dx * ps; S.tgt[2] += sin(S.yaw) * dx * ps; S.tgt[1] += dy * ps; }
      else { S.tYaw -= dx * 0.0042; S.tPitch = clamp(S.tPitch + dy * 0.0042, -1.42, 1.42); }
      S.lx = sx; S.ly = sy; wake(); return;
    }
    const now = perfNow();
    if (now - S.pickMs < 36) return;
    S.pickMs = now;
    const hit = pickAt(sx, sy, tolOf(ev, 11)), was = S.hoveringHit;
    S.hoveringHit = !!hit;
    if (S.hoveringHit && !was) S.tYaw = S.yaw; else if (!S.hoveringHit && was) wake();
    cls("is-hovering", S.hoveringHit);
    if (isFn(opts.onHover)) opts.onHover(hit, sx, sy);
  });
  const endPtr = (ev) => {
    S.ptrs.delete(ev.pointerId); if (S.ptrs.size < 2) S.pDist = 0;
    if (!S.drag) return;
    const moved = S.moved, [sx, sy] = relXY(ev);
    S.drag = false; cls("is-dragging", false);
    if (!moved && isFn(opts.onSelect)) opts.onSelect(pickAt(sx, sy, tolOf(ev, 12)));
    wake();
  };
  listen(canvas, "pointerup", endPtr); listen(canvas, "pointercancel", endPtr);
  listen(canvas, "wheel", (ev) => {
    ev.preventDefault(); S.fly = null;
    const prevD = S.tDist, nextD = clamp(prevD * exp(ev.deltaY * 0.00105), 0.1, 12);
    if (ev.deltaY < 0 && nextD < prevD) {
      const [sx, sy] = relXY(ev), aim = cursorAim(sx, sy), pull = clamp((1 - nextD / prevD) * 0.68, 0.05, 0.34);
      for (let k = 0; k < 3; k++) S.tgt[k] += (aim[k] - S.tgt[k]) * pull;
    }
    S.tDist = nextD; wake();
  }, { passive: false });
  listen(canvas, "dblclick", (ev) => {
    const [sx, sy] = relXY(ev), hit = pickAt(sx, sy, 18);
    if (hit && isFin(hit._wx)) setFly([hit._wx, hit._wy, hit._wz], S.mode === "graph" ? 0.62 : 0.36, 560); else resetCam();
  });

  const upActive = () => { if (S.mode === "vector") uploadVector(); else uploadGraph(); wake(); };
  const upVec = () => { if (S.mode === "vector") uploadVector(); wake(); };
  const safe = (f) => { try { f(); } catch (_) {} };
  return {
    resize, render, needsFrame, resetCamera: resetCam,
    setMotionEnabled(on) { S.mot = !!on; if (!S.mot) S.tYaw = S.yaw; wake(); },
    setShowNebula(on) { S.nbOn = !!on; if (S.redM) S.nbA = S.nbOn ? 1 : 0; wake(); },
    setPerfTier(t) { const nx = t || "balanced"; if (S.tier === nx) return; S.tier = nx; upActive(); },
    getOrbitState() { return { yaw: S.yaw, pitch: S.pitch, distance: S.dist, target: S.tgt.slice(), hoveringHit: S.hoveringHit, motionEnabled: S.mot, showNebula: S.nbOn, nebulaAlpha: S.nbA }; },
    setTokens(tokens, st) { S.tokens = tokens; S.stageTheme = st || (tokens && tokens.isLight ? "light" : "dark"); syncTok(); upActive(); },
    setEdgeDensity(d) { S.eDen = d || "backbone"; upActive(); },
    setVectorData(vs, mask, cb) { S.mode = "vector"; S.vData = vs; S.vMask = mask; S.colorBy = cb || "cluster"; uploadVector(); wake(); },
    updateFilterMask(mask, cb) { S.vMask = mask; if (cb) S.colorBy = cb; upVec(); },
    setGraphData(g, vis) {
      S.mode = "graph"; S.gData = g; S.visIds = vis; uploadGraph(); wake();
      if (worker && g && isA(g.nodes) && g.nodes.length >= 4 && g.nodes.length <= 2000) {
        const gen = ++S.wGen, n = g.nodes.length, pos = new F32(n * 3), idxM = new Map(), eI = [];
        for (let i = 0; i < n; i++) { pos[i * 3] = g.nodes[i].x || 0; pos[i * 3 + 1] = g.nodes[i].y || 0; pos[i * 3 + 2] = g.nodes[i].z || 0; idxM.set(g.nodes[i].id, i); }
        for (const e of g.edges || []) { const a = idxM.get(e.source), b = idxM.get(e.target); if (a !== undefined && b !== undefined) eI.push(a, b); }
        const ea = new Int32Array(eI); worker.postMessage({ generation: gen, positions: pos, edges: ea }, [pos.buffer, ea.buffer]);
      }
    },
    setSelection(sel) { S.sel = sel; if (sel) S.tYaw = S.yaw; updateDrawerOff(); upActive(); },
    setProbeResult(pr) { S.probe = pr; if (!pr) S.pHov = ""; upVec(); },
    setProbeHover(id) { const nx = id || ""; if (S.pHov === nx) return; S.pHov = nx; S.lblMs = 0; upVec(); },
    flyTo(wx, wy, wz, tz) { setFly([wx || 0, wy || 0, wz || 0], clamp(3.2 / max(0.5, tz || 1.8), 0.16, 6), 720); },
    dispose() {
      if (S.disposed) return;
      S.disposed = true;
      while (cleanup.length) safe(cleanup.pop());
      if (worker) safe(() => worker.terminate());
      S.lblPool = [];
      if (opts.overlayLabels) opts.overlayLabels.innerHTML = "";
      safe(() => {
        bufs.forEach((b) => gl.deleteBuffer(b)); vaos.forEach((v) => gl.deleteVertexArray(v)); [ptProg, lnProg, nbProg].forEach((p) => gl.deleteProgram(p));
        const ext = gl.getExtension("WEBGL_lose_context"); if (ext && isFn(ext.loseContext)) ext.loseContext();
      });
      S.ptPos = new F32(0); S.ptMeta = []; S.vData = null; S.gData = null;
    },
  };
}

const MemoryAtlas3D = { create, perspectiveMatrix, lookAtMatrix, mulMat4, projectPoint3D, cleanDisplayLabel, POINT_VERT_SRC, POINT_FRAG_SRC, LINE_VERT_SRC, LINE_FRAG_SRC, NEBULA_VERT_SRC, NEBULA_FRAG_SRC };
if (typeof window !== "undefined") window.MemoryAtlas3D = MemoryAtlas3D;
export default MemoryAtlas3D;

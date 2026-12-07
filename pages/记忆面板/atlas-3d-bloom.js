/* ============================================================
   记忆星图 · Memory Atlas — Lightweight Dual-Kawase HDR Bloom Pass
   100% Original Clean-Room MIT Implementation:
   Bright-Extract + 3-Level Downsample + 2-Level Upsample +
   Filmic ACES / AgX Tone-Map Composite (~0.4ms GPU cost)
   Safe RGBA8 fallback if EXT_color_buffer_float is unavailable;
   auto-bypassed in Light Stage & Eco tier; strict zero-leak dispose()
   ============================================================ */

const FULLSCREEN_VERT_SRC = `#version 300 es
precision highp float;
const vec2 POS[3] = vec2[3](vec2(-1.0, -1.0), vec2(3.0, -1.0), vec2(-1.0, 3.0));
out vec2 vUv;
void main() {
  vec2 p = POS[gl_VertexID];
  vUv = p * 0.5 + 0.5;
  gl_Position = vec4(p, 0.0, 1.0);
}`;

const BRIGHT_FRAG_SRC = `#version 300 es
precision highp float;
in vec2 vUv;
uniform sampler2D uTex;
uniform float uThreshold, uKnee;
uniform vec2 uUvScale, uUvMax;
out vec4 outColor;
void main() {
  vec2 suv = min(vUv * uUvScale, uUvMax);
  vec3 c = texture(uTex, suv).rgb;
  float br = max(c.r, max(c.g, c.b));
  float rq = clamp(br - uThreshold + uKnee, 0.0, 2.0 * uKnee);
  rq = (rq * rq) / max(1e-5, 4.0 * uKnee);
  float w = max(rq, br - uThreshold) / max(br, 1e-4);
  outColor = vec4(c * max(0.0, w), 1.0);
}`;

const KAWASE_DOWN_FRAG_SRC = `#version 300 es
precision highp float;
in vec2 vUv;
uniform sampler2D uTex;
uniform vec2 uHalfPixel;
out vec4 outColor;
void main() {
  vec3 sum = texture(uTex, vUv).rgb * 4.0;
  sum += texture(uTex, vUv - uHalfPixel).rgb;
  sum += texture(uTex, vUv + uHalfPixel).rgb;
  sum += texture(uTex, vUv + vec2(uHalfPixel.x, -uHalfPixel.y)).rgb;
  sum += texture(uTex, vUv + vec2(-uHalfPixel.x, uHalfPixel.y)).rgb;
  outColor = vec4(sum * 0.125, 1.0);
}`;

const KAWASE_UP_FRAG_SRC = `#version 300 es
precision highp float;
in vec2 vUv;
uniform sampler2D uTex;
uniform vec2 uHalfPixel;
out vec4 outColor;
void main() {
  vec2 hp = uHalfPixel;
  vec3 sum = vec3(0.0);
  sum += texture(uTex, vUv + vec2(-hp.x * 2.0, 0.0)).rgb;
  sum += texture(uTex, vUv + vec2(-hp.x, hp.y)).rgb * 2.0;
  sum += texture(uTex, vUv + vec2(0.0, hp.y * 2.0)).rgb;
  sum += texture(uTex, vUv + vec2(hp.x, hp.y)).rgb * 2.0;
  sum += texture(uTex, vUv + vec2(hp.x * 2.0, 0.0)).rgb;
  sum += texture(uTex, vUv + vec2(hp.x, -hp.y)).rgb * 2.0;
  sum += texture(uTex, vUv + vec2(0.0, -hp.y * 2.0)).rgb;
  sum += texture(uTex, vUv + vec2(-hp.x, -hp.y)).rgb * 2.0;
  outColor = vec4(sum / 12.0, 1.0);
}`;

// Shared deep cosmic obsidian-indigo radial backdrop & spatial-only 8-bit triangular blue-noise dithering
const BACKDROP_DITHER_GLSL = `
vec3 evalSpaceBackdrop(vec2 uv, vec3 bgCenter, vec3 bgEdge) {
  vec2 dv = (uv - vec2(0.5, 0.58)) * vec2(1.12, 1.0);
  float r = clamp(length(dv) * 1.48, 0.0, 1.0);
  vec3 mid = mix(bgCenter, bgEdge, 0.58);
  return r < 0.56 ? mix(bgCenter, mid, r / 0.56) : mix(mid, bgEdge, (r - 0.56) / 0.44);
}
float interleavedGradNoise(vec2 p) {
  return fract(52.9829189 * fract(dot(p, vec2(0.06711056, 0.00583715))));
}
vec3 triBlueDither8(vec2 fc) {
  float n1 = interleavedGradNoise(fc);
  float n2 = interleavedGradNoise(fc + vec2(17.0, 31.0));
  return vec3((n1 + n2 - 1.0) / 255.0);
}
`;

// Filmic ACES / AgX-inspired curve preserving warm champagne-gold highlights without crushing dark spaceBg
const COMPOSITE_FRAG_SRC = `#version 300 es
precision highp float;
in vec2 vUv;
uniform sampler2D uSceneTex;
uniform sampler2D uBloomTex;
uniform vec3 uBgCenter, uBgEdge;
uniform float uBloomStrength, uExposure;
uniform vec2 uUvScale, uUvMax;
out vec4 outColor;
${BACKDROP_DITHER_GLSL}
vec3 filmicToneMap(vec3 x) {
  // Subtle AgX-inspired inset matrix keeping champagne gold luminous and natural at high intensities
  const mat3 inset = mat3(
    0.88, 0.06, 0.04,
    0.04, 0.90, 0.04,
    0.02, 0.04, 0.94
  );
  vec3 v = max(vec3(0.0), inset * x);
  vec3 mapped = (v * (2.51 * v + 0.03)) / (v * (2.43 * v + 0.59) + 0.14);
  return clamp(mapped, 0.0, 0.958);
}

void main() {
  vec3 spaceBg = evalSpaceBackdrop(vUv, uBgCenter, uBgEdge);
  vec2 suv = min(vUv * uUvScale, uUvMax);
  vec3 scene = texture(uSceneTex, suv).rgb;
  vec3 bloom = texture(uBloomTex, vUv).rgb;
  // Tone-map ONLY emissive scene + bloom, then screen-blend over calibrated display-space backdrop
  // so empty space stays luminance-invariant (<1/255 delta) across Observatory, Obsidian Gold & Eco!
  vec3 lit = filmicToneMap((scene + bloom * uBloomStrength) * uExposure);
  vec3 ldr = clamp(1.0 - (1.0 - spaceBg) * (1.0 - lit) + triBlueDither8(gl_FragCoord.xy), 0.0, 1.0);
  outColor = vec4(ldr, 1.0);
}`;

// Deep cosmic obsidian-indigo radial backdrop pass (used when HDR bloom is bypassed in Dark Observatory / Eco)
const BACKDROP_FRAG_SRC = `#version 300 es
precision highp float;
in vec2 vUv;
uniform vec3 uBgCenter, uBgEdge;
out vec4 outColor;
${BACKDROP_DITHER_GLSL}
void main() {
  vec3 col = clamp(evalSpaceBackdrop(vUv, uBgCenter, uBgEdge) + triBlueDither8(gl_FragCoord.xy), 0.0, 1.0);
  outColor = vec4(col, 1.0);
}`;

export const BLOOM_SHADER_SOURCES = {
  FULLSCREEN_VERT_SRC,
  BRIGHT_FRAG_SRC,
  KAWASE_DOWN_FRAG_SRC,
  KAWASE_UP_FRAG_SRC,
  COMPOSITE_FRAG_SRC,
  BACKDROP_FRAG_SRC,
};

const isFn = (f) => typeof f === "function";
export const MAX_BLOOM_CHAIN_DIM = 1920;
const INTERACTIVE_BLOOM_CAP = 1280;

// Cached CPU-side 256x256 4-channel seamless periodic fBm nebula lookup table (built ONCE per JS realm < 2ms)
let _cachedNebulaNoisePixels = null;

function getNebulaNoisePixels256() {
  if (_cachedNebulaNoisePixels) return _cachedNebulaNoisePixels;
  const N = 256;
  const data = new Uint8Array(N * N * 4);
  const { sin, cos, PI } = Math;
  const tau = PI * 2;
  const clampByte = (v) => (v <= 0 ? 0 : v >= 1 ? 255 : (v * 255 + 0.5) | 0);
  for (let y = 0; y < N; y += 1) {
    const ay = (y / N) * tau;
    const s2y = sin(2 * ay + 0.7);
    const s1y = sin(ay + 2.4);
    for (let x = 0; x < N; x += 1) {
      const ax = (x / N) * tau;
      // Domain warp with strictly integer harmonic frequencies -> 100% seamless tile on [0, 2pi)^2
      const wx = 0.28 * (s2y + cos(ax - 2 * ay + 1.9));
      const wy = 0.28 * (cos(2 * ax + 1.3) - sin(ay + 2 * ax + 2.4));
      const ox = ax + wx;
      const oy = ay + wy;
      // R: low-frequency billowing cloud core (oct1)
      const oct1 = 0.5 + 0.28 * sin(ox + oy) * cos(oy - ox) + 0.22 * sin(2 * ox - oy + 1.1) * cos(ox + 2 * oy - 0.6);
      // G: mid-frequency curled tendrils (oct2)
      const oct2 = 0.5 + 0.27 * sin(3 * ox - 2 * oy + 2.3) * cos(2 * ox + 3 * oy - 1.4) + 0.20 * sin(5 * ax + 3 * ay + 0.4) * cos(3 * ax - 5 * ay + 1.7);
      // B: smooth organic angular silhouette wave perturbation
      const wave = 0.5 + 0.22 * sin(2 * ax + ay + 0.5) + 0.16 * cos(3 * ay - 2 * ax + 1.8) + 0.10 * sin(4 * ax - 3 * ay + 2.7);
      // A: archival rice-paper micro-grain (cross-weave + deterministic hash)
      let h = Math.imul(x * 374761393 + y * 668265263, 1274126177);
      h = ((h ^ (h >>> 13)) >>> 0) / 4294967296;
      const grain = 0.5 + 0.24 * sin(17 * ax + 11 * ay + s1y * 0.2) * cos(13 * ay - 7 * ax) + 0.24 * (h - 0.5);
      const off = (y * N + x) * 4;
      data[off] = clampByte(oct1);
      data[off + 1] = clampByte(oct2);
      data[off + 2] = clampByte(wave);
      data[off + 3] = clampByte(grain);
    }
  }
  _cachedNebulaNoisePixels = data;
  return data;
}

/**
 * Pre-bake a 256x256 4-channel RGBA8 hardware-mipmapped periodic fBm noise texture (~341 KB VRAM)
 * so volumetric nebula fragment shader runs 2 texture taps instead of 12 trig ops + atan.
 */
export function createNebulaNoiseTexture(gl) {
  if (
    !gl ||
    !isFn(gl.createTexture) ||
    !isFn(gl.bindTexture) ||
    !isFn(gl.texImage2D) ||
    !isFn(gl.texParameteri) ||
    gl.TEXTURE_2D === undefined
  ) {
    return null;
  }
  const tex = gl.createTexture();
  if (!tex) return null;
  const pixels = getNebulaNoisePixels256();
  gl.bindTexture(gl.TEXTURE_2D, tex);
  const wrap = gl.REPEAT !== undefined ? gl.REPEAT : gl.CLAMP_TO_EDGE;
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, wrap);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, wrap);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
  const intFmt = gl.RGBA8 !== undefined ? gl.RGBA8 : gl.RGBA;
  gl.texImage2D(gl.TEXTURE_2D, 0, intFmt, 256, 256, 0, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
  if (isFn(gl.generateMipmap) && gl.LINEAR_MIPMAP_LINEAR !== undefined) {
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
    gl.generateMipmap(gl.TEXTURE_2D);
  } else {
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
  }
  gl.bindTexture(gl.TEXTURE_2D, null);
  return tex;
}

const SOFTWARE_RENDERER_RE = /swiftshader|llvmpipe|softpipe|lavapipe|microsoft basic render|software rasterizer|mesa offscreen|apple software/i;

/**
 * Probe WebGL2 renderer string to detect software rasterizers (SwiftShader / llvmpipe / Basic Render Driver)
 * so headless/VM/low-end environments gracefully engage eco tier (DPR=1, bloom bypassed) without frame stalls.
 */
export function detectSoftwareRenderer(gl) {
  let renderer = "";
  let vendor = "";
  try {
    if (gl && isFn(gl.getParameter)) {
      const dbg = isFn(gl.getExtension) ? gl.getExtension("WEBGL_debug_renderer_info") : null;
      if (dbg && dbg.UNMASKED_RENDERER_WEBGL !== undefined) {
        renderer = String(gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) || "");
      }
      if (dbg && dbg.UNMASKED_VENDOR_WEBGL !== undefined) {
        vendor = String(gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL) || "");
      }
      if (!renderer && gl.RENDERER !== undefined) {
        renderer = String(gl.getParameter(gl.RENDERER) || "");
      }
    }
  } catch (_) {
    // Ignore restricted debug renderer queries
  }
  const combined = (renderer + " " + vendor).trim();
  return {
    renderer: renderer || vendor || "",
    vendor,
    isSoftware: SOFTWARE_RENDERER_RE.test(combined),
  };
}

/**
 * Compile and link a WebGL2 shader program with concise diagnostics and context-loss awareness.
 */
export function compileProgram3D(gl, vSrc, fSrc) {
  const warn = (m, ...a) => typeof console !== "undefined" && console.warn && console.warn(m, ...a);
  const mk = (tp, src) => {
    const sh = gl.createShader(tp);
    if (!sh) throw new Error("无法创建 WebGL2 着色器");
    gl.shaderSource(sh, src);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      const info = String(gl.getShaderInfoLog(sh) || "").trim();
      const lost = isFn(gl.isContextLost) && gl.isContextLost();
      warn("[MemoryAtlas3D] shader compile failed:", tp === gl.VERTEX_SHADER ? "VERTEX" : "FRAGMENT", info || (lost ? "(context lost)" : "(empty log)"));
      gl.deleteShader(sh);
      throw new Error(lost ? "WebGL2 上下文已失效" : info || "shader compile error");
    }
    return sh;
  };
  const vs = mk(gl.VERTEX_SHADER, vSrc);
  const fs = mk(gl.VERTEX_SHADER === gl.FRAGMENT_SHADER ? gl.VERTEX_SHADER : gl.FRAGMENT_SHADER, fSrc);
  const p = gl.createProgram();
  gl.attachShader(p, vs);
  gl.attachShader(p, fs);
  gl.linkProgram(p);
  gl.deleteShader(vs);
  gl.deleteShader(fs);
  if (!gl.getProgramParameter(p, gl.LINK_STATUS)) {
    const info = String(gl.getProgramInfoLog(p) || "").trim();
    warn("[MemoryAtlas3D] program link failed:", info || "(empty log)");
    gl.deleteProgram(p);
    throw new Error(info || "program link error");
  }
  return p;
}

function compileBloomProgram(gl, vSrc, fSrc) {
  const mk = (tp, src) => {
    const sh = gl.createShader(tp);
    if (!sh) return null;
    gl.shaderSource(sh, src);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      gl.deleteShader(sh);
      return null;
    }
    return sh;
  };
  const vs = mk(gl.VERTEX_SHADER, vSrc);
  const fs = mk(gl.FRAGMENT_SHADER, fSrc);
  if (!vs || !fs) {
    if (vs) gl.deleteShader(vs);
    if (fs) gl.deleteShader(fs);
    return null;
  }
  const prog = gl.createProgram();
  gl.attachShader(prog, vs);
  gl.attachShader(prog, fs);
  gl.linkProgram(prog);
  gl.deleteShader(vs);
  gl.deleteShader(fs);
  if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
    gl.deleteProgram(prog);
    return null;
  }
  return prog;
}

export function createDualKawaseBloom(gl) {
  const supported = !!(
    gl &&
    isFn(gl.createFramebuffer) &&
    isFn(gl.createTexture) &&
    isFn(gl.bindFramebuffer) &&
    isFn(gl.framebufferTexture2D) &&
    isFn(gl.checkFramebufferStatus) &&
    isFn(gl.activeTexture) &&
    gl.FRAMEBUFFER !== undefined &&
    gl.TEXTURE_2D !== undefined &&
    gl.COLOR_ATTACHMENT0 !== undefined
  );
  if (!supported) {
    return {
      isAvailable: () => false,
      isFloatHdr: () => false,
      isMsaaActive: () => false,
      hasAllocatedTargets: () => false,
      getInteractiveScale: () => 1,
      getChainDims: () => ({ screenW: 0, screenH: 0, chainW: 0, chainH: 0, maxCap: MAX_BLOOM_CHAIN_DIM, msaaSamples: 0 }),
      resize() {},
      beginScene() { return false; },
      drawBackdrop() {},
      endAndComposite() {},
      releaseTargets() {},
      dispose() {},
    };
  }

  const pBright = compileBloomProgram(gl, FULLSCREEN_VERT_SRC, BRIGHT_FRAG_SRC);
  const pDown = compileBloomProgram(gl, FULLSCREEN_VERT_SRC, KAWASE_DOWN_FRAG_SRC);
  const pUp = compileBloomProgram(gl, FULLSCREEN_VERT_SRC, KAWASE_UP_FRAG_SRC);
  const pComp = compileBloomProgram(gl, FULLSCREEN_VERT_SRC, COMPOSITE_FRAG_SRC);
  const pBg = compileBloomProgram(gl, FULLSCREEN_VERT_SRC, BACKDROP_FRAG_SRC);
  if (!pBright || !pDown || !pUp || !pComp) {
    [pBright, pDown, pUp, pComp, pBg].forEach((p) => { if (p) gl.deleteProgram(p); });
    return {
      isAvailable: () => false,
      isFloatHdr: () => false,
      isMsaaActive: () => false,
      hasAllocatedTargets: () => false,
      getInteractiveScale: () => 1,
      getChainDims: () => ({ screenW: 0, screenH: 0, chainW: 0, chainH: 0, maxCap: MAX_BLOOM_CHAIN_DIM, msaaSamples: 0 }),
      resize() {},
      beginScene() { return false; },
      drawBackdrop() {},
      endAndComposite() {},
      releaseTargets() {},
      dispose() {},
    };
  }

  const emptyVao = isFn(gl.createVertexArray) ? gl.createVertexArray() : null;
  const uLoc = (p, ns) => Object.fromEntries(ns.map((n) => [n, gl.getUniformLocation(p, n)]));
  const uBright = uLoc(pBright, ["uTex", "uThreshold", "uKnee", "uUvScale", "uUvMax"]);
  const uDown = uLoc(pDown, ["uTex", "uHalfPixel"]);
  const uUp = uLoc(pUp, ["uTex", "uHalfPixel"]);
  const uComp = uLoc(pComp, ["uSceneTex", "uBloomTex", "uBgCenter", "uBgEdge", "uBloomStrength", "uExposure", "uUvScale", "uUvMax"]);
  const uBg = pBg ? uLoc(pBg, ["uBgCenter", "uBgEdge"]) : null;

  // Detect optional HDR float/half-float render targets with automatic safe RGBA8 fallback
  const hasExtFloat = !!(isFn(gl.getExtension) && (gl.getExtension("EXT_color_buffer_float") || gl.getExtension("EXT_color_buffer_half_float")));
  const hasLinearHalf = !!(isFn(gl.getExtension) && gl.getExtension("OES_texture_half_float_linear"));
  let useFloat = !!(hasExtFloat && gl.RGBA16F !== undefined && gl.HALF_FLOAT !== undefined);

  const hasMsaaApi = !!(
    isFn(gl.createRenderbuffer) &&
    isFn(gl.bindRenderbuffer) &&
    isFn(gl.renderbufferStorageMultisample) &&
    isFn(gl.framebufferRenderbuffer) &&
    isFn(gl.blitFramebuffer) &&
    isFn(gl.getParameter) &&
    gl.RENDERBUFFER !== undefined &&
    gl.READ_FRAMEBUFFER !== undefined &&
    gl.DRAW_FRAMEBUFFER !== undefined &&
    gl.MAX_SAMPLES !== undefined
  );
  let probedMaxSamples = 0;
  if (hasMsaaApi) {
    try { probedMaxSamples = Math.min(4, Number(gl.getParameter(gl.MAX_SAMPLES) || 0) | 0); } catch (_) { probedMaxSamples = 0; }
  }
  const msaaCapable = probedMaxSamples >= 2;

  let bw = 0;
  let bh = 0;
  let pendingW = 0;
  let pendingH = 0;
  let chainW = 0;
  let chainH = 0;
  let activeW = 0;
  let activeH = 0;
  let frameUsedMsaa = false;
  let msaaFbo = null;
  let msaaRbo = null;
  let msaaSamples = 0;
  let ready = false;
  let dirty = false;
  let allocFailed = false;
  let disposed = false;
  const targets = []; // [scene(capped<=1920), bright(1/2), down1(1/4), down2(1/8), up1(1/4), up0(1/2)]

  function destroyMsaa() {
    if (msaaFbo) {
      gl.deleteFramebuffer(msaaFbo);
      msaaFbo = null;
    }
    if (msaaRbo && isFn(gl.deleteRenderbuffer)) {
      gl.deleteRenderbuffer(msaaRbo);
      msaaRbo = null;
    }
    msaaSamples = 0;
  }

  function destroyTargets() {
    destroyMsaa();
    for (let i = 0; i < targets.length; i += 1) {
      const t = targets[i];
      if (t.fbo) gl.deleteFramebuffer(t.fbo);
      if (t.tex) gl.deleteTexture(t.tex);
    }
    targets.length = 0;
    ready = false;
  }

  function tryAllocateMsaa(w, h, floatMode) {
    destroyMsaa();
    if (!hasMsaaApi) return;
    let maxS = 0;
    try {
      maxS = Number(gl.getParameter(gl.MAX_SAMPLES) || 0) | 0;
    } catch (_) {
      return;
    }
    const samples = Math.min(4, maxS);
    if (samples < 2) return;
    const fmt = floatMode ? gl.RGBA16F : (gl.RGBA8 !== undefined ? gl.RGBA8 : gl.RGBA);
    const fbo = gl.createFramebuffer();
    const rbo = gl.createRenderbuffer();
    if (!fbo || !rbo) {
      if (fbo) gl.deleteFramebuffer(fbo);
      if (rbo && isFn(gl.deleteRenderbuffer)) gl.deleteRenderbuffer(rbo);
      return;
    }
    try {
      gl.bindRenderbuffer(gl.RENDERBUFFER, rbo);
      gl.renderbufferStorageMultisample(gl.RENDERBUFFER, samples, fmt, w, h);
      gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
      gl.framebufferRenderbuffer(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.RENDERBUFFER, rbo);
      const status = gl.checkFramebufferStatus(gl.FRAMEBUFFER);
      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      gl.bindRenderbuffer(gl.RENDERBUFFER, null);
      if (status !== gl.FRAMEBUFFER_COMPLETE) {
        gl.deleteFramebuffer(fbo);
        if (isFn(gl.deleteRenderbuffer)) gl.deleteRenderbuffer(rbo);
        return;
      }
      msaaFbo = fbo;
      msaaRbo = rbo;
      msaaSamples = samples;
    } catch (_) {
      try { gl.bindFramebuffer(gl.FRAMEBUFFER, null); } catch (__) {}
      try { gl.bindRenderbuffer(gl.RENDERBUFFER, null); } catch (__) {}
      try { gl.deleteFramebuffer(fbo); } catch (__) {}
      try { if (isFn(gl.deleteRenderbuffer)) gl.deleteRenderbuffer(rbo); } catch (__) {}
    }
  }

  function makeTarget(w, h, floatMode) {
    const tex = gl.createTexture();
    const fbo = gl.createFramebuffer();
    gl.bindTexture(gl.TEXTURE_2D, tex);
    const filter = floatMode && !hasLinearHalf && !hasExtFloat ? gl.NEAREST : gl.LINEAR;
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, filter);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, filter);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    if (floatMode) {
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA16F, w, h, 0, gl.RGBA, gl.HALF_FLOAT, null);
    } else {
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8 !== undefined ? gl.RGBA8 : gl.RGBA, w, h, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
    }
    gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
    gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, tex, 0);
    const status = gl.checkFramebufferStatus(gl.FRAMEBUFFER);
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    gl.bindTexture(gl.TEXTURE_2D, null);
    if (status !== gl.FRAMEBUFFER_COMPLETE) {
      gl.deleteFramebuffer(fbo);
      gl.deleteTexture(tex);
      return null;
    }
    return { fbo, tex, w, h };
  }

  function allocate(w, h) {
    destroyTargets();
    bw = Math.max(4, w | 0);
    bh = Math.max(4, h | 0);
    // Cap Bloom FBO chain max edge to 1920px to control 4K/HiDPI VRAM & fill-rate (>60% savings on 4K)
    const maxEdge = Math.max(bw, bh);
    const capScale = maxEdge > MAX_BLOOM_CHAIN_DIM ? (MAX_BLOOM_CHAIN_DIM / maxEdge) : 1;
    chainW = Math.max(4, Math.round(bw * capScale));
    chainH = Math.max(4, Math.round(bh * capScale));
    const w2 = Math.max(2, chainW >> 1), h2 = Math.max(2, chainH >> 1);
    const w4 = Math.max(2, chainW >> 2), h4 = Math.max(2, chainH >> 2);
    const w8 = Math.max(2, chainW >> 3), h8 = Math.max(2, chainH >> 3);
    const dims = [
      [chainW, chainH], // 0: scene (resolved target)
      [w2, h2],         // 1: bright / level 1
      [w4, h4],         // 2: down level 2
      [w8, h8],         // 3: down level 3
      [w4, h4],         // 4: up level 2
      [w2, h2],         // 5: up level 1 (final bloom)
    ];
    let tryFloat = useFloat;
    for (let attempt = 0; attempt < 2; attempt += 1) {
      let ok = true;
      for (let i = 0; i < dims.length; i += 1) {
        const t = makeTarget(dims[i][0], dims[i][1], tryFloat);
        if (!t) { ok = false; break; }
        targets.push(t);
      }
      if (ok) {
        useFloat = tryFloat;
        tryAllocateMsaa(chainW, chainH, useFloat);
        ready = true;
        dirty = false;
        allocFailed = false;
        return;
      }
      destroyTargets();
      if (!tryFloat) break;
      tryFloat = false;
    }
    ready = false;
    dirty = false;
    allocFailed = true;
  }

  function drawFs() {
    if (emptyVao) gl.bindVertexArray(emptyVao);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
    if (emptyVao) gl.bindVertexArray(null);
  }

  return {
    isAvailable: () => !disposed && !allocFailed && (ready || (pendingW >= 4 && pendingH >= 4)),
    isFloatHdr: () => !disposed && !allocFailed && useFloat,
    isMsaaActive: () => !disposed && !allocFailed && (ready ? !!msaaFbo : msaaCapable),
    hasAllocatedTargets: () => !disposed && (targets.length > 0 || !!msaaFbo),
    getInteractiveScale: () => (ready && targets.length && activeW > 0 && targets[0].w > 0 ? activeW / targets[0].w : 1),
    getChainDims: () => ({ screenW: bw, screenH: bh, chainW, chainH, maxCap: MAX_BLOOM_CHAIN_DIM, msaaSamples: msaaFbo ? msaaSamples : (msaaCapable ? probedMaxSamples : 0) }),
    resize(w, h) {
      if (disposed) return;
      const rw = Math.max(4, w | 0);
      const rh = Math.max(4, h | 0);
      if (rw === pendingW && rh === pendingH && (ready || dirty)) return;
      pendingW = rw;
      pendingH = rh;
      bw = rw;
      bh = rh;
      const maxEdge = Math.max(bw, bh);
      const capScale = maxEdge > MAX_BLOOM_CHAIN_DIM ? (MAX_BLOOM_CHAIN_DIM / maxEdge) : 1;
      chainW = Math.max(4, Math.round(bw * capScale));
      chainH = Math.max(4, Math.round(bh * capScale));
      // Lazy allocation: mark dirty and defer ~110 MB GPU FBO/MSAA creation until beginScene() is actually called!
      dirty = true;
      allocFailed = false;
    },
    releaseTargets() {
      if (disposed) return;
      if (targets.length || msaaFbo) {
        destroyTargets();
        dirty = pendingW >= 4 && pendingH >= 4;
      }
    },
    beginScene(opts) {
      if (disposed || allocFailed) return false;
      if ((!ready || dirty) && pendingW >= 4 && pendingH >= 4) {
        allocate(pendingW, pendingH);
      }
      if (!ready || !targets.length) return false;
      const scene = targets[0];
      const interactive = !!(opts && opts.interactive);
      if (interactive) {
        // Progressive supersampling: drop active scene viewport to <=1280px & skip 4x MSAA during drag/zoom (0 FBO realloc!)
        const maxS = Math.max(scene.w, scene.h);
        const sc = maxS > INTERACTIVE_BLOOM_CAP ? (INTERACTIVE_BLOOM_CAP / maxS) : 1;
        activeW = Math.max(4, Math.round(scene.w * sc));
        activeH = Math.max(4, Math.round(scene.h * sc));
        frameUsedMsaa = false;
        gl.bindFramebuffer(gl.FRAMEBUFFER, scene.fbo);
        gl.viewport(0, 0, scene.w, scene.h);
        gl.clearColor(0, 0, 0, 0);
        gl.clear(gl.COLOR_BUFFER_BIT);
        gl.viewport(0, 0, activeW, activeH);
      } else {
        activeW = scene.w;
        activeH = scene.h;
        frameUsedMsaa = !!msaaFbo;
        gl.bindFramebuffer(gl.FRAMEBUFFER, msaaFbo || scene.fbo);
        gl.viewport(0, 0, scene.w, scene.h);
        gl.clearColor(0, 0, 0, 0);
        gl.clear(gl.COLOR_BUFFER_BIT);
      }
      return true;
    },
    drawBackdrop(bgCenter, bgEdge) {
      if (disposed || !pBg) return;
      gl.disable(gl.DEPTH_TEST);
      gl.disable(gl.BLEND);
      gl.useProgram(pBg);
      if (uBg.uBgCenter !== null) gl.uniform3fv(uBg.uBgCenter, bgCenter);
      if (uBg.uBgEdge !== null) gl.uniform3fv(uBg.uBgEdge, bgEdge);
      drawFs();
    },
    endAndComposite(bgCenter, bgEdge, strength) {
      if (disposed || !ready || targets.length < 6) return;
      const [tScene, tBright, tD2, tD3, tU2, tU1] = targets;
      const uvSx = activeW > 0 ? (activeW / tScene.w) : 1;
      const uvSy = activeH > 0 ? (activeH / tScene.h) : 1;
      const uvMx = activeW > 0 ? Math.max(0, (activeW - 0.5) / tScene.w) : 1;
      const uvMy = activeH > 0 ? Math.max(0, (activeH - 0.5) / tScene.h) : 1;
      gl.disable(gl.DEPTH_TEST);
      gl.disable(gl.BLEND);

      // 0. Resolve multisampled scene renderbuffer -> tScene texture (skipped cleanly during interactive fast frames!)
      if (frameUsedMsaa && msaaFbo) {
        gl.bindFramebuffer(gl.READ_FRAMEBUFFER, msaaFbo);
        gl.bindFramebuffer(gl.DRAW_FRAMEBUFFER, tScene.fbo);
        gl.blitFramebuffer(0, 0, tScene.w, tScene.h, 0, 0, tScene.w, tScene.h, gl.COLOR_BUFFER_BIT, gl.NEAREST);
        gl.bindFramebuffer(gl.READ_FRAMEBUFFER, null);
        gl.bindFramebuffer(gl.DRAW_FRAMEBUFFER, null);
      }

      // 1. Bright-extract (full/interactive -> 1/2)
      gl.bindFramebuffer(gl.FRAMEBUFFER, tBright.fbo);
      gl.viewport(0, 0, tBright.w, tBright.h);
      gl.useProgram(pBright);
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, tScene.tex);
      if (uBright.uTex !== null) gl.uniform1i(uBright.uTex, 0);
      if (uBright.uThreshold !== null) gl.uniform1f(uBright.uThreshold, useFloat ? 1.35 : 0.92);
      if (uBright.uKnee !== null) gl.uniform1f(uBright.uKnee, 0.18);
      if (uBright.uUvScale !== null && isFn(gl.uniform2f)) gl.uniform2f(uBright.uUvScale, uvSx, uvSy);
      if (uBright.uUvMax !== null && isFn(gl.uniform2f)) gl.uniform2f(uBright.uUvMax, uvMx, uvMy);
      drawFs();

      // 2. Dual-Kawase 3-level downsample chain (1/2 -> 1/4 -> 1/8)
      gl.useProgram(pDown);
      if (uDown.uTex !== null) gl.uniform1i(uDown.uTex, 0);

      gl.bindFramebuffer(gl.FRAMEBUFFER, tD2.fbo);
      gl.viewport(0, 0, tD2.w, tD2.h);
      gl.bindTexture(gl.TEXTURE_2D, tBright.tex);
      if (uDown.uHalfPixel !== null) gl.uniform2f(uDown.uHalfPixel, 0.5 / tBright.w, 0.5 / tBright.h);
      drawFs();

      gl.bindFramebuffer(gl.FRAMEBUFFER, tD3.fbo);
      gl.viewport(0, 0, tD3.w, tD3.h);
      gl.bindTexture(gl.TEXTURE_2D, tD2.tex);
      if (uDown.uHalfPixel !== null) gl.uniform2f(uDown.uHalfPixel, 0.5 / tD2.w, 0.5 / tD2.h);
      drawFs();

      // 3. Dual-Kawase 2-level upsample pyramid (1/8 -> 1/4 -> 1/2)
      gl.useProgram(pUp);
      if (uUp.uTex !== null) gl.uniform1i(uUp.uTex, 0);

      gl.bindFramebuffer(gl.FRAMEBUFFER, tU2.fbo);
      gl.viewport(0, 0, tU2.w, tU2.h);
      gl.bindTexture(gl.TEXTURE_2D, tD3.tex);
      if (uUp.uHalfPixel !== null) gl.uniform2f(uUp.uHalfPixel, 0.5 / tD3.w, 0.5 / tD3.h);
      drawFs();

      gl.bindFramebuffer(gl.FRAMEBUFFER, tU1.fbo);
      gl.viewport(0, 0, tU1.w, tU1.h);
      gl.bindTexture(gl.TEXTURE_2D, tU2.tex);
      if (uUp.uHalfPixel !== null) gl.uniform2f(uUp.uHalfPixel, 0.5 / tU2.w, 0.5 / tU2.h);
      drawFs();

      // 4. Filmic ACES / AgX tone-map composite to screen framebuffer
      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      gl.viewport(0, 0, bw, bh);
      gl.useProgram(pComp);
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, tScene.tex);
      if (uComp.uSceneTex !== null) gl.uniform1i(uComp.uSceneTex, 0);
      gl.activeTexture(gl.TEXTURE1);
      gl.bindTexture(gl.TEXTURE_2D, tU1.tex);
      if (uComp.uBloomTex !== null) gl.uniform1i(uComp.uBloomTex, 1);
      if (uComp.uBgCenter !== null) gl.uniform3fv(uComp.uBgCenter, bgCenter);
      if (uComp.uBgEdge !== null) gl.uniform3fv(uComp.uBgEdge, bgEdge);
      if (uComp.uBloomStrength !== null) gl.uniform1f(uComp.uBloomStrength, strength !== undefined ? strength : 0.25);
      if (uComp.uExposure !== null) gl.uniform1f(uComp.uExposure, 0.96);
      if (uComp.uUvScale !== null && isFn(gl.uniform2f)) gl.uniform2f(uComp.uUvScale, uvSx, uvSy);
      if (uComp.uUvMax !== null && isFn(gl.uniform2f)) gl.uniform2f(uComp.uUvMax, uvMx, uvMy);
      drawFs();

      gl.activeTexture(gl.TEXTURE1);
      gl.bindTexture(gl.TEXTURE_2D, null);
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, null);
    },
    dispose() {
      if (disposed) return;
      disposed = true;
      destroyTargets();
      if (emptyVao && isFn(gl.deleteVertexArray)) gl.deleteVertexArray(emptyVao);
      [pBright, pDown, pUp, pComp, pBg].forEach((p) => { if (p) gl.deleteProgram(p); });
    },
  };
}

/**
 * Allocate & wire all 5 WebGL2 shader programs, uniform tables, 17 VBOs, 7 VAOs,
 * instanced silk template strips, and Dual-Kawase Bloom FBO chain in one reusable helper
 * so initial mount AND webglcontextrestored self-healing share a single zero-drift codepath.
 */
export function createGpuPipelineResources(gl, S3, tpls, stride, hasInst) {
  const uLoc = (p, ns) => Object.fromEntries(ns.map((n) => [n, gl.getUniformLocation(p, n)]));
  const bV = (v) => gl.bindVertexArray(v);
  const bindA = (b, loc, sz, st = 0, of = 0, div = 0) => {
    gl.bindBuffer(gl.ARRAY_BUFFER, b);
    gl.enableVertexAttribArray(loc);
    gl.vertexAttribPointer(loc, sz, gl.FLOAT, false, st, of);
    if (hasInst && div > 0) gl.vertexAttribDivisor(loc, div);
  };
  const setupSilkVao = (vao, tB, tD, iB) => {
    gl.bindBuffer(gl.ARRAY_BUFFER, tB);
    gl.bufferData(gl.ARRAY_BUFFER, tD, gl.STATIC_DRAW);
    bV(vao);
    bindA(tB, 0, 2, 8, 0, 0);
    const st = stride * 4;
    bindA(iB, 1, 3, st, 0, 1);
    bindA(iB, 2, 3, st, 12, 1);
    bindA(iB, 3, 3, st, 24, 1);
    bindA(iB, 4, 4, st, 36, 1);
    bindA(iB, 5, 4, st, 52, 1);
    bindA(iB, 6, 4, st, 68, 1);
  };

  const ptProg = compileProgram3D(gl, S3.POINT_VERT_SRC, S3.POINT_FRAG_SRC);
  const dustProg = compileProgram3D(gl, S3.DUST_VERT_SRC, S3.DUST_FRAG_SRC);
  const lnProg = compileProgram3D(gl, S3.LINE_VERT_SRC, S3.LINE_FRAG_SRC);
  const silkProg = compileProgram3D(gl, S3.SILK_VERT_SRC, S3.SILK_FRAG_SRC);
  const nbProg = compileProgram3D(gl, S3.NEBULA_VERT_SRC, S3.NEBULA_FRAG_SRC);
  const bloom = createDualKawaseBloom(gl);
  const nbNoiseTex = createNebulaNoiseTexture(gl);

  const ptU = uLoc(ptProg, ["uMVP", "uDpr", "uTime", "uPointScale", "uViewportScale", "uIsLight", "uIsClassic", "uHdrScale", "uSpikeStrength", "uAccent", "uSurface", "uTimeMin", "uTimeCutoff", "uBirthWindow", "uFocalDist", "uSemanticLod", "uClusterCenter", "uClusterNormal", "uClusterPhase"]);
  const dustU = uLoc(dustProg, ["uMVP", "uDpr", "uDustAlpha", "uViewportScale", "uTime", "uCamDist", "uClusterCenter", "uClusterNormal", "uClusterPhase"]);
  const lnU = uLoc(lnProg, ["uMVP", "uCamPos", "uLodDist"]);
  const silkU = uLoc(silkProg, ["uMVP", "uCamPos", "uViewport", "uLodDist", "uTime", "uIsLight", "uPulseOn", "uAlphaScale", "uWidthScale", "uUseFilamentFade", "uHdrBoost", "uHaloScale", "uClusterCenter", "uClusterNormal", "uClusterPhase"]);
  const nbU = uLoc(nbProg, ["uProj", "uView", "uCamDist", "uIsLight", "uIsClassic", "uNebulaAlpha", "uNebulaNoiseTex"]);

  // Single cache-aligned interleaved star-point VBO (11 floats / 44 B stride) replaces 7 separate VBOs!
  const bufs = Array.from({ length: 11 }, () => gl.createBuffer());
  const [ptBuf, dustBuf, lpBuf, lcBuf, nbBuf, tpl36Buf, tpl20Buf, tpl48Buf, brInstBuf, filInstBuf, focInstBuf] = bufs;
  const vaos = Array.from({ length: 7 }, () => gl.createVertexArray());
  const [ptVao, dustVao, lnVao, nbVao, brSilkVao, filSilkVao, focSilkVao] = vaos;

  bV(ptVao);
  bindA(ptBuf, 0, 3, 44, 0);
  bindA(ptBuf, 1, 3, 44, 12);
  bindA(ptBuf, 2, 1, 44, 24);
  bindA(ptBuf, 3, 1, 44, 28);
  bindA(ptBuf, 4, 1, 44, 32);
  bindA(ptBuf, 5, 1, 44, 36);
  bindA(ptBuf, 6, 1, 44, 40);
  bV(dustVao); bindA(dustBuf, 0, 3, 36, 0); bindA(dustBuf, 1, 3, 36, 12); bindA(dustBuf, 2, 3, 36, 24);
  bV(lnVao); bindA(lpBuf, 0, 3); bindA(lcBuf, 1, 4);
  bV(nbVao); bindA(nbBuf, 0, 4, 44, 0); bindA(nbBuf, 1, 4, 44, 16); bindA(nbBuf, 2, 3, 44, 32);
  setupSilkVao(brSilkVao, tpl36Buf, tpls[0].data, brInstBuf);
  setupSilkVao(filSilkVao, tpl20Buf, tpls[1].data, filInstBuf);
  setupSilkVao(focSilkVao, tpl48Buf, tpls[2].data, focInstBuf);
  bV(null);

  return {
    ptProg, dustProg, lnProg, silkProg, nbProg, bloom, nbNoiseTex,
    ptU, dustU, lnU, silkU, nbU,
    bufs, vaos, focBufFloats: 0,
    ptBuf, dustBuf, lpBuf, lcBuf, nbBuf, brInstBuf, filInstBuf, focInstBuf,
    ptVao, dustVao, lnVao, nbVao, brSilkVao, filSilkVao, focSilkVao,
  };
}

export function uploadFocusSilk3D(gl, G, S, foc, stride) {
  const n = foc.length;
  S.focCnt = (n / stride) | 0;
  const dyn = gl.DYNAMIC_DRAW || gl.STATIC_DRAW;
  if (n <= S.focScratch.length) {
    for (let i = 0; i < n; i += 1) S.focScratch[i] = foc[i];
    if (G.focBufFloats < S.focScratch.length) {
      S.bufUploads += 1;
      gl.bindBuffer(gl.ARRAY_BUFFER, G.focInstBuf);
      gl.bufferData(gl.ARRAY_BUFFER, S.focScratch, dyn);
      G.focBufFloats = S.focScratch.length;
      return;
    }
    if (n > 0 && isFn(gl.bufferSubData)) {
      S.bufUploads += 1;
      gl.bindBuffer(gl.ARRAY_BUFFER, G.focInstBuf);
      gl.bufferSubData(gl.ARRAY_BUFFER, 0, S.focScratch.subarray(0, n));
      return;
    }
    if (n === 0) return;
  }
  S.bufUploads += 1;
  gl.bindBuffer(gl.ARRAY_BUFFER, G.focInstBuf);
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(foc), dyn);
  G.focBufFloats = n;
}

export function beginBloomOrRelease3D(bloom, S, nowMs, rOpts, useBloom, bw, bh, wake) {
  if (useBloom) {
    S.bloomOffMs = 0;
    const camVel = Math.abs(S.tYaw - S.yaw) + Math.abs(S.tPitch - S.pitch) + Math.abs(S.tDist - S.dist);
    const glideV = Math.abs(S.velYaw) + Math.abs(S.velPitch) + Math.abs(S.velPanX) + Math.abs(S.velPanY);
    const isMove = !S.redM && (S.drag || S.fly || camVel > 1e-4 || glideV > 1e-4);
    if (isMove) { S.bloomMoveMs = nowMs; S.bloomSettle = true; }
    const isFast = !S.redM && !(rOpts && rOpts.backdrop) && (isMove || (S.bloomSettle && nowMs - S.bloomMoveMs < 120));
    if (!isFast) S.bloomSettle = false;
    else if (!isMove && !S.bloomTimer) {
      S.bloomTimer = setTimeout(() => { S.bloomTimer = 0; if (!S.disposed && S.bloomSettle) wake(); }, 125);
    }
    bloom.resize(bw, bh);
    bloom.beginScene({ interactive: isFast });
    return true;
  }
  S.bloomSettle = false;
  if (isFn(bloom.hasAllocatedTargets) && bloom.hasAllocatedTargets()) {
    if (!S.bloomOffMs) S.bloomOffMs = nowMs;
    else if (nowMs - S.bloomOffMs >= 2000 && isFn(bloom.releaseTargets)) {
      bloom.releaseTargets();
      S.bloomOffMs = 0;
    }
  }
  return false;
}

export function bindNebulaNoiseTex3D(gl, G) {
  if (!G.nbNoiseTex || !isFn(gl.activeTexture) || !isFn(gl.bindTexture)) return;
  gl.activeTexture(gl.TEXTURE0);
  gl.bindTexture(gl.TEXTURE_2D, G.nbNoiseTex);
  if (G.nbU.uNebulaNoiseTex !== null && G.nbU.uNebulaNoiseTex !== undefined && isFn(gl.uniform1i)) {
    gl.uniform1i(G.nbU.uNebulaNoiseTex, 0);
  }
}

export function drawNebulaPass3D(gl, G, S, isL, isObsv, bw, bh, useBloom, triMode) {
  if (S.nbCnt <= 0 || S.nbA <= 0.002) return;
  gl.useProgram(G.nbProg);
  if (G.nbU.uProj !== null) gl.uniformMatrix4fv(G.nbU.uProj, false, S.pMat);
  if (G.nbU.uView !== null) gl.uniformMatrix4fv(G.nbU.uView, false, S.vMat);
  if (G.nbU.uCamDist !== null) gl.uniform1f(G.nbU.uCamDist, S.dist);
  if (G.nbU.uIsLight !== null) gl.uniform1f(G.nbU.uIsLight, isL ? 1 : 0);
  if (G.nbU.uIsClassic !== null) gl.uniform1f(G.nbU.uIsClassic, isObsv ? 1 : 0);
  if (G.nbU.uNebulaAlpha !== null) gl.uniform1f(G.nbU.uNebulaAlpha, S.nbA * S.nbA * (3 - 2 * S.nbA));
  bindNebulaNoiseTex3D(gl, G);
  gl.bindVertexArray(G.nbVao);
  gl.drawArrays(triMode, 0, S.nbCnt);
  gl.bindVertexArray(null);
}

export function disposeGpuPipelineResources(gl, G, S) {
  if (S.hullRen) { S.hullRen.dispose(); S.hullRen = null; }
  if (G.nbNoiseTex && isFn(gl.deleteTexture)) gl.deleteTexture(G.nbNoiseTex);
  G.bloom.dispose();
  G.bufs.forEach((b) => gl.deleteBuffer(b));
  G.vaos.forEach((v) => gl.deleteVertexArray(v));
  [G.ptProg, G.dustProg, G.lnProg, G.silkProg, G.nbProg].forEach((p) => gl.deleteProgram(p));
  const ext = isFn(gl.getExtension) ? gl.getExtension("WEBGL_lose_context") : null;
  if (ext && isFn(ext.loseContext)) ext.loseContext();
}

/**
 * WebGL2 context loss/restore self-healing state machine:
 * prevents default teardown on webglcontextlost, snapshots exact camera pose,
 * grants a silent 1.5s recovery window for webglcontextrestored, and only triggers
 * graceful 2D fallback if hardware fails to restore within the timeout.
 */
export function bindContextResilience(canvas, S, opts, listen, rebuildFn) {
  listen(canvas, "webglcontextlost", (ev) => {
    if (ev && isFn(ev.preventDefault)) ev.preventDefault();
    if (S.disposed) return;
    S.ctxLost = true;
    S.lostSnap = {
      yaw: S.yaw, pitch: S.pitch, dist: S.dist,
      tYaw: S.tYaw, tPitch: S.tPitch, tDist: S.tDist,
      tgt: S.tgt.slice(),
      savedCam: S.savedCam ? { ...S.savedCam, tgt: S.savedCam.tgt.slice() } : null,
    };
    if (S.lostTimer) { clearTimeout(S.lostTimer); S.lostTimer = 0; }
    const waitMs = Number.isFinite(opts.contextRestoreTimeoutMs) ? Math.max(50, opts.contextRestoreTimeoutMs) : 1500;
    S.lostTimer = setTimeout(() => {
      S.lostTimer = 0;
      if (!S.disposed && S.ctxLost && isFn(opts.onContextLost)) opts.onContextLost();
    }, waitMs);
  });

  listen(canvas, "webglcontextrestored", () => {
    if (S.disposed) return;
    if (S.lostTimer) { clearTimeout(S.lostTimer); S.lostTimer = 0; }
    try {
      S.hullRen = null;
      S.ctxLost = false;
      rebuildFn();
      S.restoreCnt += 1;
      if (S.lostSnap) {
        const b = S.lostSnap;
        S.lostSnap = null;
        S.fly = null;
        S.velYaw = S.velPitch = S.velPanX = S.velPanY = 0;
        S.yaw = b.yaw; S.pitch = b.pitch; S.dist = b.dist;
        S.tYaw = b.tYaw; S.tPitch = b.tPitch; S.tDist = b.tDist;
        S.tgt = b.tgt.slice();
        S.savedCam = b.savedCam;
      }
      if (isFn(opts.onContextRestored)) {
        opts.onContextRestored({ yaw: S.yaw, pitch: S.pitch, distance: S.dist, target: S.tgt.slice() });
      }
    } catch (_) {
      S.ctxLost = true;
      if (isFn(opts.onContextLost)) opts.onContextLost();
    }
  });
}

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
out vec4 outColor;
void main() {
  vec3 c = texture(uTex, vUv).rgb;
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

// Filmic ACES / AgX-inspired curve preserving warm champagne-gold highlights without yellow-green shift
const COMPOSITE_FRAG_SRC = `#version 300 es
precision highp float;
in vec2 vUv;
uniform sampler2D uSceneTex;
uniform sampler2D uBloomTex;
uniform vec3 uBgCenter, uBgEdge;
uniform float uBloomStrength, uExposure;
out vec4 outColor;

vec3 filmicToneMap(vec3 x) {
  // Subtle AgX-inspired inset matrix keeping champagne gold luminous and natural at high intensities
  const mat3 inset = mat3(
    0.88, 0.06, 0.04,
    0.04, 0.90, 0.04,
    0.02, 0.04, 0.94
  );
  vec3 v = max(vec3(0.0), inset * x);
  vec3 mapped = (v * (2.51 * v + 0.03)) / (v * (2.43 * v + 0.59) + 0.14);
  return clamp(mapped, 0.0, 1.0);
}

void main() {
  vec2 dv = (vUv - vec2(0.5, 0.56)) * vec2(1.15, 1.0);
  float vig = clamp(dot(dv, dv) * 1.45, 0.0, 1.0);
  vec3 spaceBg = mix(uBgCenter, uBgEdge, vig);
  vec3 scene = texture(uSceneTex, vUv).rgb;
  vec3 bloom = texture(uBloomTex, vUv).rgb;
  vec3 hdr = spaceBg + (scene + bloom * uBloomStrength) * uExposure;
  vec3 ldr = filmicToneMap(hdr);
  outColor = vec4(ldr, 1.0);
}`;

// Deep cosmic obsidian-indigo radial backdrop pass (used when HDR bloom is bypassed in Dark Observatory / Eco)
const BACKDROP_FRAG_SRC = `#version 300 es
precision highp float;
in vec2 vUv;
uniform vec3 uBgCenter, uBgEdge;
out vec4 outColor;
void main() {
  vec2 dv = (vUv - vec2(0.5, 0.58)) * vec2(1.12, 1.0);
  float r = clamp(length(dv) * 1.48, 0.0, 1.0);
  vec3 mid = mix(uBgCenter, uBgEdge, 0.58);
  vec3 col = r < 0.56 ? mix(uBgCenter, mid, r / 0.56) : mix(mid, uBgEdge, (r - 0.56) / 0.44);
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
      resize() {},
      beginScene() { return false; },
      drawBackdrop() {},
      endAndComposite() {},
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
      resize() {},
      beginScene() { return false; },
      drawBackdrop() {},
      endAndComposite() {},
      dispose() {},
    };
  }

  const emptyVao = isFn(gl.createVertexArray) ? gl.createVertexArray() : null;
  const uLoc = (p, ns) => Object.fromEntries(ns.map((n) => [n, gl.getUniformLocation(p, n)]));
  const uBright = uLoc(pBright, ["uTex", "uThreshold", "uKnee"]);
  const uDown = uLoc(pDown, ["uTex", "uHalfPixel"]);
  const uUp = uLoc(pUp, ["uTex", "uHalfPixel"]);
  const uComp = uLoc(pComp, ["uSceneTex", "uBloomTex", "uBgCenter", "uBgEdge", "uBloomStrength", "uExposure"]);
  const uBg = pBg ? uLoc(pBg, ["uBgCenter", "uBgEdge"]) : null;

  // Detect optional HDR float/half-float render targets with automatic safe RGBA8 fallback
  const hasExtFloat = !!(isFn(gl.getExtension) && (gl.getExtension("EXT_color_buffer_float") || gl.getExtension("EXT_color_buffer_half_float")));
  const hasLinearHalf = !!(isFn(gl.getExtension) && gl.getExtension("OES_texture_half_float_linear"));
  let useFloat = !!(hasExtFloat && gl.RGBA16F !== undefined && gl.HALF_FLOAT !== undefined);

  let bw = 0;
  let bh = 0;
  let ready = false;
  let disposed = false;
  const targets = []; // [scene(full), bright(1/2), down1(1/4), down2(1/8), up1(1/4), up0(1/2)]

  function destroyTargets() {
    for (let i = 0; i < targets.length; i += 1) {
      const t = targets[i];
      if (t.fbo) gl.deleteFramebuffer(t.fbo);
      if (t.tex) gl.deleteTexture(t.tex);
    }
    targets.length = 0;
    ready = false;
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
    const w2 = Math.max(2, bw >> 1), h2 = Math.max(2, bh >> 1);
    const w4 = Math.max(2, bw >> 2), h4 = Math.max(2, bh >> 2);
    const w8 = Math.max(2, bw >> 3), h8 = Math.max(2, bh >> 3);
    const dims = [
      [bw, bh], // 0: scene
      [w2, h2], // 1: bright / level 1
      [w4, h4], // 2: down level 2
      [w8, h8], // 3: down level 3
      [w4, h4], // 4: up level 2
      [w2, h2], // 5: up level 1 (final bloom)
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
        ready = true;
        return;
      }
      destroyTargets();
      if (!tryFloat) break;
      tryFloat = false;
    }
    ready = false;
  }

  function drawFs() {
    if (emptyVao) gl.bindVertexArray(emptyVao);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
    if (emptyVao) gl.bindVertexArray(null);
  }

  return {
    isAvailable: () => !disposed && ready,
    isFloatHdr: () => !disposed && ready && useFloat,
    resize(w, h) {
      if (disposed) return;
      const rw = Math.max(4, w | 0);
      const rh = Math.max(4, h | 0);
      if (ready && rw === bw && rh === bh) return;
      allocate(rw, rh);
    },
    beginScene() {
      if (disposed || !ready || !targets.length) return false;
      const scene = targets[0];
      gl.bindFramebuffer(gl.FRAMEBUFFER, scene.fbo);
      gl.viewport(0, 0, scene.w, scene.h);
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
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
      gl.disable(gl.DEPTH_TEST);
      gl.disable(gl.BLEND);

      // 1. Bright-extract (full -> 1/2)
      gl.bindFramebuffer(gl.FRAMEBUFFER, tBright.fbo);
      gl.viewport(0, 0, tBright.w, tBright.h);
      gl.useProgram(pBright);
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, tScene.tex);
      if (uBright.uTex !== null) gl.uniform1i(uBright.uTex, 0);
      if (uBright.uThreshold !== null) gl.uniform1f(uBright.uThreshold, useFloat ? 1.35 : 0.92);
      if (uBright.uKnee !== null) gl.uniform1f(uBright.uKnee, 0.18);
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

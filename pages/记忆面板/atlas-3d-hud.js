/* ============================================================
   记忆星图 · Memory Atlas — 60/120fps Frameless Zoom-LOD 3D HUD Engine
   100% Original Clean-Room MIT Implementation:
   - Pure Frameless Astronomical Typography in Dark Mode (0 Dark Pill Clutter!)
   - Hierarchical Zoom LOD (Panorama Major Galaxies -> Mid Sub-Clusters -> Deep Hub Memories)
   - Decoupled ~10Hz Hysteresis Collision + Exponential Damping + Continuous Vector Repulsion
   - Strict 0-Collision Live Frame Guard + 1px Leader Lines + Offscreen Focus Indicator
   ============================================================ */

const { abs, min, max, hypot, exp, ceil, floor, atan2, cos, sin, PI } = Math;
const clamp = (v, lo, hi) => max(lo, min(hi, v));
const isA = Array.isArray;
const isFin = Number.isFinite;

const _LEADING_DATETIME_RE = /^(?:[\[\(【]?\s*(?:在\s*)?(?:\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}[日号]?|\d{1,2}[-/.月]\d{1,2}[日号]?)(?:\s*(?:凌晨|清晨|早上|上午|中午|下午|傍晚|晚上|深夜|半夜|夜间|晚间))?(?:\s*\d{1,2}(?::\d{2}(?::\d{2})?|[点时](?:\d{1,2}分?|半|多|左右)?))?\s*[\]\)】]?[\s,，:：、\-—·]+)+/u;
const _BOILERPLATE_PREFIX_RES = [
  /^(?:bot|机器人|助手)\s*主动(?:向|给|对)\s*[^:：，,\n]{1,32}?\s*(?:发送|发消息|发去|说|留言|表示|汇报|分享)(?:了|说|道)?\s*[:：]?\s*/iu,
  /^(?:bot|机器人|助手)\s*主动(?:联系|私聊|找|问候)\s*[^:：，,\n]{0,24}?(?:时|后)?(?:说|表示|提到|写道|发消息说)?\s*[:：]\s*/iu,
  /^(?:bot|机器人|助手)\s*在\s*(?:\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}[日号]?|\d{1,2}[-/.月]\d{1,2}[日号]?)[^:：\n]{0,48}[:：]\s*/iu,
  /^(?:用户本轮)?(?:图片|图像|照片)?视觉摘要\s*[:：]\s*(?:图片类型\s*[:：]\s*)?/iu,
  /^图片类型\s*[:：]\s*/iu,
  /^我在\s*[^:：，,\n]{1,32}?(?:群里|群聊里|群聊中|群中|频道里|房间里)\s*(?:看到|观察到|旁观了|注意到|听到|见到了|发现)(?:了)?\s*[:：，,]?\s*/iu,
  /^(?:事实|摘要|记录|对话摘要)\s*[:：]\s*/iu,
];

/**
 * Strip timestamps, repetitive narrative boilerplate prefixes, and raw parenthesized
 * numeric ID suffixes BEFORE truncation so labels show meaningful semantic content.
 */
export function cleanDisplayLabel(s) {
  let cur = String(s || "").trim();
  const orig = cur;
  for (let pass = 0; pass < 3; pass += 1) {
    const prev = cur;
    cur = cur.replace(_LEADING_DATETIME_RE, "").trim();
    for (let i = 0; i < _BOILERPLATE_PREFIX_RES.length; i += 1) {
      const next = cur.replace(_BOILERPLATE_PREFIX_RES[i], "").trim();
      if (next) cur = next;
    }
    if (cur === prev) break;
  }
  const base = cur || orig;
  const stripped = base
    .replace(/\s*[\(（]\s*\d{5,}(?:[….·]*|\s*)\s*[\)）]\s*/g, " ")
    .replace(/\s{2,}/g, " ")
    .trim();
  return stripped || base || orig;
}

/**
 * Priority-ordered O(1) amortized screen-space spatial-grid label collider
 * (clean-room MIT implementation inspired by Sigma.js label grid culling).
 */
export class ScreenLabelGrid {
  constructor(cellW = 140, cellH = 36) {
    this.cellW = max(24, Number(cellW) || 140);
    this.cellH = max(16, Number(cellH) || 36);
    this.cells = new Map();
    this.count = 0;
  }

  clear() {
    this.cells.clear();
    this.count = 0;
  }

  _span(b) {
    return [
      floor(b.x1 / this.cellW),
      floor(b.x2 / this.cellW),
      floor(b.y1 / this.cellH),
      floor(b.y2 / this.cellH),
    ];
  }

  collides(b) {
    const [gx1, gx2, gy1, gy2] = this._span(b);
    for (let gx = gx1; gx <= gx2; gx += 1) {
      for (let gy = gy1; gy <= gy2; gy += 1) {
        const bucket = this.cells.get((gx << 16) ^ gy);
        if (!bucket) continue;
        for (let i = 0; i < bucket.length; i += 1) {
          const p = bucket[i];
          if (!(b.x2 <= p.x1 || b.x1 >= p.x2 || b.y2 <= p.y1 || b.y1 >= p.y2)) return true;
        }
      }
    }
    return false;
  }

  insert(b) {
    const [gx1, gx2, gy1, gy2] = this._span(b);
    for (let gx = gx1; gx <= gx2; gx += 1) {
      for (let gy = gy1; gy <= gy2; gy += 1) {
        const key = (gx << 16) ^ gy;
        let bucket = this.cells.get(key);
        if (!bucket) {
          bucket = [];
          this.cells.set(key, bucket);
        }
        bucket.push(b);
      }
    }
    this.count += 1;
  }
}

function mixRgb(a, b, f) {
  return [
    Math.round(a[0] + (b[0] - a[0]) * f),
    Math.round(a[1] + (b[1] - a[1]) * f),
    Math.round(a[2] + (b[2] - a[2]) * f),
  ];
}

function rgbaStr(rgb, a) {
  return `rgba(${rgb[0]},${rgb[1]},${rgb[2]},${clamp(a, 0, 1).toFixed(3)})`;
}

const DEFAULT_HUD_FONT_STACK = 'Inter, "Sarasa Gothic SC", "PingFang SC", "Microsoft YaHei", "Segoe UI", system-ui, -apple-system, sans-serif';
let _cachedHudFontStack = "";
let _measureCtx = null;
const _measureLru = new Map();
const MEASURE_LRU_MAX = 4096;
const _fitLru = new Map();
const FIT_LRU_MAX = 4096;
let _drawerEl = null;
let _lastDrawerOpen = false;
let _lastDrawerVw = 0;
let _cachedDrawerW = 0;
const _rotC = new Float64Array(64);
const _rotS = new Float64Array(64);
const _rotOn = new Uint8Array(64);

function prepGalaxyRotCache(frames, phases) {
  const n = frames && phases ? min(64, frames.length) : 0;
  let any = false;
  for (let i = 0; i < n; i += 1) {
    const ang = phases[i];
    if (abs(ang) > 1e-5) {
      _rotC[i] = cos(ang);
      _rotS[i] = sin(ang);
      _rotOn[i] = 1;
      any = true;
    } else {
      _rotOn[i] = 0;
    }
  }
  return any ? n : 0;
}

export function resolveHudFontStack(forceRefresh = false) {
  if (!forceRefresh && _cachedHudFontStack) return _cachedHudFontStack;
  let stack = "";
  if (typeof document !== "undefined" && typeof getComputedStyle === "function" && document.documentElement) {
    try {
      stack = String(getComputedStyle(document.documentElement).getPropertyValue("--font-sans") || "").trim();
      if (!stack && document.body) {
        stack = String(getComputedStyle(document.body).getPropertyValue("--font-sans") || "").trim();
      }
    } catch (_) {
      stack = "";
    }
  }
  _cachedHudFontStack = stack || DEFAULT_HUD_FONT_STACK;
  return _cachedHudFontStack;
}

function getMeasureContext(preferredCtx) {
  if (preferredCtx && typeof preferredCtx.measureText === "function") return preferredCtx;
  if (_measureCtx) return _measureCtx;
  if (typeof document !== "undefined" && typeof document.createElement === "function") {
    try {
      const c = document.createElement("canvas");
      const ctx = c && typeof c.getContext === "function" ? c.getContext("2d") : null;
      if (ctx && typeof ctx.measureText === "function") {
        _measureCtx = ctx;
        return _measureCtx;
      }
    } catch (_) { /* ignore */ }
  }
  return null;
}

function approxGlyphWidth(txt, fontSize, letterSpacingPx) {
  const chars = Array.from(String(txt || ""));
  const sz = isFin(fontSize) && fontSize > 0 ? fontSize : 11;
  const ls = isFin(letterSpacingPx) ? letterSpacingPx : 0;
  let w = 0;
  for (let i = 0; i < chars.length; i += 1) {
    const cp = chars[i].codePointAt(0) || 0;
    const wide = cp > 0x2e7f || cp > 0xffff;
    w += (wide ? sz * 1.02 : sz * 0.58) + ls;
  }
  return w;
}

function measureTextCached(ctx, fontStr, letterSpacingStr, txt, fontSize) {
  const s = String(txt || "");
  if (!s) return 0;
  const mctx = getMeasureContext(ctx);
  if (!mctx) {
    const emVal = parseFloat(letterSpacingStr) || 0;
    return approxGlyphWidth(s, fontSize, emVal * (fontSize || 11));
  }
  const key = fontStr + "|" + (letterSpacingStr || "") + "|" + s;
  const cached = _measureLru.get(key);
  if (cached !== undefined) {
    _measureLru.delete(key);
    _measureLru.set(key, cached);
    return cached;
  }
  if (mctx.font !== fontStr) mctx.font = fontStr;
  if ("letterSpacing" in mctx && letterSpacingStr !== undefined) {
    try { mctx.letterSpacing = letterSpacingStr; } catch (_) { /* ignore */ }
  }
  const w = Number(mctx.measureText(s).width) || 0;
  if (_measureLru.size >= MEASURE_LRU_MAX) {
    const oldest = _measureLru.keys().next().value;
    if (oldest !== undefined) _measureLru.delete(oldest);
  }
  _measureLru.set(key, w);
  return w;
}

/**
 * Pixel-exact binary-search ellipsis truncation (zero CJK horizontal squishing!).
 * Splits by Unicode code points via Array.from so CJK glyphs and surrogate pairs never corrupt.
 */
export function fitHudTextToMaxWidth(text, maxWidthPx, measureFn) {
  const raw = String(text || "");
  const limit = max(24, Number(maxWidthPx) || 158);
  const meas = typeof measureFn === "function" ? measureFn : (s) => approxGlyphWidth(s, 11.5, 0.45);
  const fullW = meas(raw);
  if (fullW <= limit + 0.5) return { text: raw, width: fullW, truncated: false };
  const chars = Array.from(raw);
  if (chars.length <= 1) return { text: raw, width: min(fullW, limit), truncated: false };

  const ell = "…";
  let lo = 1;
  let hi = chars.length - 1;
  let bestStr = chars[0] + ell;
  let bestW = meas(bestStr);
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    const cand = chars.slice(0, mid).join("").trimEnd() + ell;
    const cw = meas(cand);
    if (cw <= limit + 0.25) {
      bestStr = cand;
      bestW = cw;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return { text: bestStr, width: bestW, truncated: true };
}

function fitHudTextCached(ctx, fontStr, lsStr, raw, maxWidthPx, fontSize) {
  const s = String(raw || "");
  if (!s) return { text: "", width: 0, truncated: false };
  const limit = max(24, Number(maxWidthPx) || 158);
  const mctx = getMeasureContext(ctx);
  const fKey = (mctx ? "1|" : "0|") + fontStr + "|" + (lsStr || "") + "|" + Math.round(limit * 2) + "|" + s;
  const hit = _fitLru.get(fKey);
  if (hit !== undefined) {
    _fitLru.delete(fKey);
    _fitLru.set(fKey, hit);
    return hit;
  }
  const res = fitHudTextToMaxWidth(s, limit, (sub) => measureTextCached(ctx, fontStr, lsStr, sub, fontSize));
  if (_fitLru.size >= FIT_LRU_MAX) {
    const oldest = _fitLru.keys().next().value;
    if (oldest !== undefined) _fitLru.delete(oldest);
  }
  _fitLru.set(fKey, res);
  return res;
}

function resolveDrawerRightInset(S) {
  if (S && isFin(S.drawerRightPx) && S.drawerRightPx > 0) {
    return clamp(S.drawerRightPx + 10, 0, max(0, (S.w || 800) - 180));
  }
  if (!S || S.w < 769 || typeof document === "undefined") return 0;
  if (!_drawerEl || !_drawerEl.isConnected) {
    _drawerEl = document.getElementById("drawer");
    _lastDrawerOpen = false;
    _cachedDrawerW = 0;
  }
  const d = _drawerEl;
  if (!d || !d.classList || !d.classList.contains("is-open")) {
    _lastDrawerOpen = false;
    return 0;
  }
  if (!_lastDrawerOpen || _lastDrawerVw !== S.w || _cachedDrawerW <= 0) {
    let rw = 0;
    if (typeof d.getBoundingClientRect === "function") {
      const rect = d.getBoundingClientRect();
      if (rect && isFin(rect.width) && rect.width > 0) rw = rect.width;
    }
    if (rw <= 0) rw = S.w <= 1024 ? min(360, S.w * 0.44) : min(480, S.w * 0.45);
    _cachedDrawerW = rw;
    _lastDrawerOpen = true;
    _lastDrawerVw = S.w;
  }
  return clamp(_cachedDrawerW + 10, 0, max(0, S.w - 180));
}

function measureHudLabelBox(txt, isMajorCluster, isHub, isCluster, isFocus, ctx, isMicro) {
  const fontFamily = resolveHudFontStack();
  const fontSize = isCluster ? (isMajorCluster ? 12.0 : 10.5) : isFocus ? 11.8 : isMicro ? 9.6 : 10.4;
  const fontWeight = isFocus ? "600" : (isCluster && isMajorCluster ? "500" : "400");
  const fontStr = `${fontWeight} ${fontSize.toFixed(2)}px ${fontFamily}`;
  const lsStr = isCluster ? (isMajorCluster ? "0.06em" : "0.04em") : (isFocus ? "0.03em" : isMicro ? "0.01em" : "0.015em");
  const maxTextW = isCluster ? 158 : (isFocus ? 154 : isMicro ? 116 : 148);
  const fitted = fitHudTextCached(ctx, fontStr, lsStr, txt, maxTextW, fontSize);
  const pad = isCluster ? (isMajorCluster ? 26 : 22) : (isHub ? 20 : isMicro ? 12 : 16);
  return {
    text: fitted.text,
    textW: fitted.width,
    wb: min(isMicro ? 132 : 196, ceil(fitted.width + pad)),
  };
}

function drawPillRect(ctx, x, y, w, h, r) {
  const rad = min(r, w * 0.5, h * 0.5);
  ctx.beginPath();
  if (typeof ctx.roundRect === "function") {
    ctx.roundRect(x, y, w, h, rad);
  } else {
    ctx.moveTo(x + rad, y);
    ctx.lineTo(x + w - rad, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + rad);
    ctx.lineTo(x + w, y + h - rad);
    ctx.quadraticCurveTo(x + w, y + h, x + w - rad, y + h);
    ctx.lineTo(x + rad, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - rad);
    ctx.lineTo(x, y + rad);
    ctx.quadraticCurveTo(x, y, x + rad, y);
    ctx.closePath();
  }
}

/**
 * Continuous vector repulsion relaxation (ZERO 90-degree axis-flip jumps!).
 * Pushes overlapping label pairs smoothly along a continuous elliptical separation vector.
 */
export function relaxLabelsContinuous(items, w, h, padX, padY, iterations) {
  const n = items.length;
  if (n <= 1) return items;
  const iters = iterations || 20;
  const edgeX = w < 640 ? 18 : 48;
  const leftB = edgeX;
  const rightB = max(leftB + 20, w - edgeX);
  const topB = w < 640 ? 52 : 64;
  const botB = max(topB + 20, h - (w < 640 ? 56 : 62));

  const clampItem = (it) => {
    const hw = it.wb * 0.5;
    it.sx = clamp(it.sx, max(leftB, hw + 12), max(max(leftB, hw + 12), min(rightB, w - hw - 12)));
    it.sy = clamp(it.sy, topB + it.hb, max(topB + it.hb, botB));
  };

  for (let it = 0; it < iters; it += 1) {
    let moved = false;
    for (let i = 0; i < n; i += 1) {
      const a = items[i];
      const aCy = a.sy - a.hb * 0.5;
      for (let j = i + 1; j < n; j += 1) {
        const b = items[j];
        const bCy = b.sy - b.hb * 0.5;
        const dx = b.sx - a.sx;
        const dy = bCy - aCy;
        const reqX = (a.wb + b.wb) * 0.5 + padX;
        const reqY = (a.hb + b.hb) * 0.5 + padY;
        const ox = reqX - abs(dx);
        const oy = reqY - abs(dy);
        if (ox <= 0 || oy <= 0) continue;

        moved = true;
        const shareA = a.pri >= b.pri ? 0.36 : 0.64;
        const shareB = 1 - shareA;
        const nx = dx / max(1, reqX);
        const ny = dy / max(1, reqY);
        let ux, uy;
        if (hypot(nx, ny) < 1e-4) {
          const ang = ((i * 1.61803 + j * 0.75487) % 1) * PI * 2;
          ux = cos(ang) * 0.55;
          uy = sin(ang) * 1.15;
        } else {
          const bx = nx;
          const by = ny * 1.45;
          const bl = hypot(bx, by) || 1;
          ux = bx / bl;
          uy = by / bl;
        }
        const pushMag = min(ox, oy) * 0.58 + 0.50;
        const stepX = ux * min(ox * 0.68 + 0.35, pushMag * 1.38);
        const stepY = uy * min(oy * 0.68 + 0.35, pushMag * 1.28);
        a.sx -= stepX * shareA;
        a.sy -= stepY * shareA;
        b.sx += stepX * shareB;
        b.sy += stepY * shareB;
        clampItem(a);
        clampItem(b);
      }
    }
    if (!moved) break;
    if (it < iters - 6) {
      const k = 0.055 * (1 - it / iters);
      for (let i = 0; i < n; i += 1) {
        const nd = items[i];
        const prevX = nd.sx, prevY = nd.sy;
        nd.sx += (nd.anchorSx - nd.sx) * k;
        nd.sy += (nd.anchorSy - nd.sy) * k;
        clampItem(nd);
        let hit = false;
        const nCy = nd.sy - nd.hb * 0.5;
        for (let j = 0; j < n; j += 1) {
          if (j === i) continue;
          const o = items[j];
          const oCy = o.sy - o.hb * 0.5;
          if (abs(nd.sx - o.sx) < (nd.wb + o.wb) * 0.5 + padX * 0.85 && abs(nCy - oCy) < (nd.hb + o.hb) * 0.5 + padY * 0.85) {
            hit = true;
            break;
          }
        }
        if (hit) { nd.sx = prevX; nd.sy = prevY; }
      }
    }
  }
  return items;
}

export function createHudLabelEngine(cleanLabelFn, rotatePointByFrame) {
  const cleanLabel = typeof cleanLabelFn === "function" ? cleanLabelFn : cleanDisplayLabel;
  const rotPt = typeof rotatePointByFrame === "function" ? rotatePointByFrame : (x, y, z) => [x, y, z];
  const slots = new Map();
  const labelGrid = new ScreenLabelGrid(140, 36);
  let prevLabelIds = new Set();
  let lastLayoutMs = -1e9;
  let lastVisibleList = [];
  let layoutDirty = true;
  let softDirty = false;
  let lastCam = null;
  let lastHudSnap = "";
  let lastHudCtx = null;
  let lastHudCw = 0;
  let lastHudCh = 0;
  let lastHudDraw = null;

  function invalidate(opts) {
    const o = opts || null;
    const fontDirty = !o || o.fontDirty !== false;
    const soft = !!(o && o.soft);
    if (fontDirty) {
      _cachedHudFontStack = "";
      _fitLru.clear();
      lastHudSnap = "";
      lastHudDraw = null;
    }
    layoutDirty = true;
    if (soft) {
      softDirty = true;
    } else {
      softDirty = false;
      lastLayoutMs = -1e9;
      lastCam = null;
      lastHudSnap = "";
      lastHudDraw = null;
    }
  }

  function clear() {
    slots.clear();
    labelGrid.clear();
    prevLabelIds = new Set();
    lastVisibleList = [];
    layoutDirty = true;
    softDirty = false;
    lastLayoutMs = -1e9;
    lastCam = null;
    lastHudSnap = "";
    lastHudDraw = null;
  }

  function runLayoutPass(S, proj, palRgb255, nodeRgb255, opts, measureCtx) {
    const hasFocus = !!(S.sel || S.hovId || (S.probe && S.probe.hits && S.probe.hits.length));
    // Continuous Zoom LOD factors:
    // Panorama: S.dist >= 2.15 (major galaxies only)
    // Mid-zoom: 1.35 <= S.dist < 2.15 (major + sub-clusters)
    // Deep/Micro: S.dist < 1.35 (foveal-weighted ordinary stars smoothly surface as dist -> 0.50!)
    const deep = S.dist < 1.35;
    const midZoom = S.dist < 2.15;
    const midT = clamp((2.15 - S.dist) / 0.80, 0, 1);
    const microT = clamp((1.35 - S.dist) / 0.85, 0, 1);
    const isG = S.mode === "graph";
    const cands = [];
    const rightInset = resolveDrawerRightInset(S);
    const bottomInset = isFin(S.drawerBottomPx) && S.drawerBottomPx > 0 ? clamp(S.drawerBottomPx, 0, max(0, S.h - 180)) : 0;
    const visRight = max(160, S.w - rightInset);
    const visBottom = max(160, S.h - bottomInset);
    const inB = (x, y) => x >= 24 && x <= visRight - 16 && y >= 54 && y <= visBottom - 48;
    const padX = isFin(opts && opts.padX) ? opts.padX : (isG ? 10 : 8);
    const padY = isG ? 6 : 5;
    const isObsidian = !(S.tokens && S.tokens.isLight) && S.starColorway === "obsidian_gold";

    if (S.mode === "vector" && S.vData && isA(S.vData.clusters) && !deep) {
      // Rank clusters descending by size so panorama surfaces clean major galaxies first
      const sortedCl = S.vData.clusters
        .filter((cl) => cl && !(S.vMask && S.vData.columns && S.vData.columns.c && S.clVis && (S.clVis.get(cl.id) || 0) <= 0))
        .slice()
        .sort((a, b) => (b.count || 0) - (a.count || 0));
      const denMul = S.lblDen === "sparse" ? 0.6 : S.lblDen === "dense" ? 1.45 : 1.0;
      const majorQuota = max(4, Math.round((S.w < 768 ? 6 : 10) * denMul));
      const clC = [];
      for (let rank = 0; rank < sortedCl.length; rank += 1) {
        const cl = sortedCl[rank];
        const isMajor = rank < majorQuota;
        const isHCl = S.hCl !== null && cl.id === S.hCl;
        // Sub-clusters smoothly appear once user zooms into mid-range (< 2.15) or hovers them
        if (!isMajor && !midZoom && !isHCl) continue;
        const p = proj(cl.cx || 0, cl.cy || 0, cl.cz || 0);
        if (!p || !inB(p.sx, p.sy)) continue;
        const tx = cleanLabel(cl.label);
        if (!tx) continue;
        const fitted = measureHudLabelBox(tx, isMajor, false, true, isHCl, measureCtx);
        const id = "cl:" + cl.id;
        const hyst = prevLabelIds.has(id) ? 8 : 0;
        const subFade = isMajor || isHCl ? 1.0 : clamp((2.15 - S.dist) / 0.55, 0.25, 0.92);
        const baseRgb = isObsidian
          ? (isMajor ? [246, 224, 174] : [206, 222, 246])
          : palRgb255(cl.id);
        clC.push({
          id,
          text: fitted.text,
          wx: cl.cx || 0,
          wy: cl.cy || 0,
          wz: cl.cz || 0,
          clSlot: -1,
          anchorOffY: isMajor ? 12 : 9,
          anchorSx: p.sx,
          anchorSy: p.sy - (isMajor ? 12 : 9),
          sx: p.sx,
          sy: p.sy - (isMajor ? 12 : 9),
          depth: p.depth,
          wb: fitted.wb,
          hb: isMajor ? 22 : 19,
          pri: (isHCl ? 205 : (hasFocus ? 58 : (isMajor ? 136 : 92))) + min(26, (cl.count || 0) / 14) + hyst,
          cls: isHCl ? "is-cluster is-focus" : (isMajor ? "is-cluster is-major" : "is-cluster is-sub"),
          kind: isHCl ? "focus" : "cluster",
          tier: isMajor ? "major" : "sub",
          rgb: baseRgb,
          op: (isHCl ? 1.0 : (hasFocus ? 0.34 : (isMajor ? 0.96 : 0.80))) * subFade,
        });
      }
      if (clC.length > 1) {
        relaxLabelsContinuous(clC, visRight, S.h, padX * 2 + 4, padY * 2 + 4, 24);
      }
      for (let i = 0; i < clC.length; i += 1) cands.push(clC[i]);
    } else if (S.mode === "vector" && S.vData && isA(S.vData.clusters) && deep) {
      // Deep-zoom focal cluster breadcrumb title: keeps the active galaxy name visible!
      const tgt = S.tgt || [0, 0, 0];
      let focalCl = null;
      let bestDistSq = Infinity;
      let selClusterId = null;
      if (S.sel && S.sel.kind === "memory" && S.vData.columns && S.vData.columns.c && isFin(S.sel.index)) {
        selClusterId = S.vData.columns.c[S.sel.index];
      }
      for (let i = 0; i < S.vData.clusters.length; i += 1) {
        const cl = S.vData.clusters[i];
        if (!cl) continue;
        if (S.vMask && S.vData.columns && S.vData.columns.c && S.clVis && (S.clVis.get(cl.id) || 0) <= 0) continue;
        if (S.hCl !== null && cl.id === S.hCl) { focalCl = cl; break; }
        if (selClusterId !== null && cl.id === selClusterId) { focalCl = cl; break; }
        const dx = (cl.cx || 0) - tgt[0];
        const dy = (cl.cy || 0) - tgt[1];
        const dz = (cl.cz || 0) - tgt[2];
        const d2 = dx * dx + dy * dy + dz * dz;
        if (d2 < bestDistSq) { bestDistSq = d2; focalCl = cl; }
      }
      if (focalCl) {
        const tx = cleanLabel(focalCl.label);
        if (tx) {
          const fitted = measureHudLabelBox(tx, true, false, true, false, measureCtx);
          const bcX = visRight * 0.5;
          const bcY = S.w < 768 ? 72 : 76;
          cands.push({
            id: "cl-bc:" + focalCl.id,
            text: fitted.text,
            wx: focalCl.cx || 0,
            wy: focalCl.cy || 0,
            wz: focalCl.cz || 0,
            clSlot: -1,
            fixedScreen: true,
            anchorOffY: 0,
            anchorSx: bcX,
            anchorSy: bcY,
            sx: bcX,
            sy: bcY,
            depth: 0.1,
            wb: fitted.wb,
            hb: 22,
            // When a star is selected, breadcrumb yields priority to Focus (240) and 1-hop Neighbors (185)
            pri: S.sel ? 172 : 215,
            cls: "is-cluster is-major is-breadcrumb",
            kind: "cluster",
            tier: "breadcrumb",
            rgb: isObsidian ? [246, 224, 174] : palRgb255(focalCl.id),
            op: 0.94,
          });
        }
      }
    }

    const isCompactVp = S.w < 768;
    const lblMul = S.lblDen === "sparse" ? 0.6 : S.lblDen === "dense" ? 1.45 : 1.0;
    const activeNbrCount = isA(S.focusEndpointCoords) ? S.focusEndpointCoords.length : 8;
    const baseMaxL = S.sel
      ? (isCompactVp ? max(8, 2 + activeNbrCount) : max(14, 2 + activeNbrCount))
      : (isCompactVp
        ? (!deep ? 6 : Math.round(6 + microT * 4))
        : Math.round(12 + midT * 6 + microT * 16));
    const maxL = S.sel
      ? min(isCompactVp ? 12 : 34, max(isCompactVp ? 8 : 14, baseMaxL))
      : (isCompactVp && lblMul <= 1.0 && !deep
        ? Math.min(6, max(4, Math.round(baseMaxL * lblMul)))
        : min(isCompactVp ? 10 : 36, max(4, Math.round(baseMaxL * lblMul))));

    const stride = deep ? 1 : (S.ptCnt > 480 ? ceil(S.ptCnt / 360) : 1);
    const checkTime = S.mode === "vector" && S.ptTime && S.ptTime.length >= S.ptCnt && (S.tlMin > 0 || S.tlMax < 1.5);
    const frames = S.clFrames || [];
    const phases = S.clPhases || null;
    const ptSlots = S.ptSlot || null;
    const rotN = prepGalaxyRotCache(frames, phases);
    const topK = min(140, max(64, maxL * 4));
    const rawPts = [];
    let minRawPri = -1e9;
    // O(1) spatial-cell winner selection for deep-zoom normal stars (12x8 = 96 screen cells):
    // eliminates repeated Top-K sorts & prevents 140 tightly-packed center stars from starving the rest of the galaxy!
    const useDeepCells = deep && !isG && !S.sel;
    const cellCols = 12, cellRows = 8, cellCount = cellCols * cellRows;
    const cellBest = useDeepCells ? new Array(cellCount) : null;
    const cellBestPri = useDeepCells ? new Float32Array(cellCount) : null;
    if (cellBestPri) cellBestPri.fill(-1e9);
    const invCellW = cellCols / max(1, visRight);
    const invCellH = cellRows / max(1, visBottom);
    const useInlineProj = !!(opts && opts.inlineProj && S.mvp && S.mvp.length >= 16);
    const mvp = useInlineProj ? S.mvp : null;
    const m0 = mvp ? mvp[0] : 0, m1 = mvp ? mvp[1] : 0, m2 = mvp ? mvp[2] : 0, m3 = mvp ? mvp[3] : 0;
    const m4 = mvp ? mvp[4] : 0, m5 = mvp ? mvp[5] : 0, m6 = mvp ? mvp[6] : 0, m7 = mvp ? mvp[7] : 0;
    const m8 = mvp ? mvp[8] : 0, m9 = mvp ? mvp[9] : 0, m10 = mvp ? mvp[10] : 0, m11 = mvp ? mvp[11] : 0;
    const m12 = mvp ? mvp[12] : 0, m13 = mvp ? mvp[13] : 0, m14 = mvp ? mvp[14] : 0, m15 = mvp ? mvp[15] : 0;
    const vw = S.w, vh = S.h, deepDepthMax = S.dist * 2.15;
    const visCx = visRight * 0.5, visCy = visBottom * 0.5;
    const invRx = 1 / max(80, 0.40 * visRight), invRy = 1 / max(80, 0.40 * visBottom);
    const nearDenom = max(0.35, S.dist * 1.45);
    const microKeepW = 1 - 0.58 * microT;
    const foveaGain = 112 * microT;
    const nearGain = 90 * microT;
    const maxFovealBonus = foveaGain + nearGain + 14;
    const ptPos = S.ptPos;
    const ptMeta = S.ptMeta;
    const hovId = S.hovId;
    const hasSelFlag = !!S.sel;
    const idPrefix = isG ? "g:" : "m:";

    // Phase 1: Zero-allocation frustum cull + spatial-cell / Top-K pre-filtering
    for (let i = 0; i < S.ptCnt; i += 1) {
      const m = ptMeta[i];
      if (!m) continue;
      if (checkTime) {
        const tn = S.ptTime[i];
        if (tn >= 0 && (tn < S.tlMin || tn > S.tlMax)) continue;
      }
      const isHovNode = !!(hovId && m.id === hovId);
      const role = isHovNode ? "focus" : m.role;
      // STRICT MACRO SENTENCE LEAK GUARD: single-memory labels NEVER appear when S.dist >= 1.35!
      if (S.mode === "vector" && role === "normal" && !deep) continue;
      if (role === "normal") {
        if (hasSelFlag) continue;
        if (isG && m.data && (m.data.node_type === "memory" || m.data.node_type === "cue") && !deep) continue;
        if (!deep && ((!isG && i % stride !== 0) || m.priority < 58)) continue;
        if (!useDeepCells) {
          const upperPri = deep ? (m.priority * microKeepW + maxFovealBonus) : (m.priority + 14);
          if (rawPts.length >= topK && upperPri < minRawPri) continue;
        }
      }
      const i3 = i * 3;
      let wx = ptPos[i3], wy = ptPos[i3 + 1], wz = ptPos[i3 + 2];
      const clSlot = ptSlots && ptSlots.length > i ? ptSlots[i] : -1;
      if (rotN > 0 && clSlot >= 0 && clSlot < rotN && _rotOn[clSlot]) {
        const f = frames[clSlot];
        const rx = wx - f.cx, ry = wy - f.cy, rz = wz - f.cz;
        const kx = f.n[0], ky = f.n[1], kz = f.n[2];
        const rc = _rotC[clSlot], rs = _rotS[clSlot], oneC = 1 - rc;
        const kdr = kx * rx + ky * ry + kz * rz;
        wx = f.cx + rx * rc + (ky * rz - kz * ry) * rs + kx * kdr * oneC;
        wy = f.cy + ry * rc + (kz * rx - kx * rz) * rs + ky * kdr * oneC;
        wz = f.cz + rz * rc + (kx * ry - ky * rx) * rs + kz * kdr * oneC;
      }
      let sx, sy, depth;
      if (useInlineProj) {
        const cw = m3 * wx + m7 * wy + m11 * wz + m15;
        if (cw <= 0.02) continue;
        const ndcZ = (m2 * wx + m6 * wy + m10 * wz + m14) / cw;
        if (ndcZ < -1 || ndcZ > 1) continue;
        sx = (((m0 * wx + m4 * wy + m8 * wz + m12) / cw) * 0.5 + 0.5) * vw;
        sy = (0.5 - ((m1 * wx + m5 * wy + m9 * wz + m13) / cw) * 0.5) * vh;
        depth = cw;
      } else {
        const p = proj(wx, wy, wz);
        if (!p) continue;
        sx = p.sx; sy = p.sy; depth = p.depth;
      }
      if (!inB(sx, sy)) continue;
      if (deep && role === "normal" && depth > deepDepthMax) continue;

      const id = idPrefix + m.id;
      const hyst = prevLabelIds.has(id) ? 14 : 0;
      let wFovea = 1.0;
      let basePri;
      if (role === "focus") {
        basePri = max(240, m.priority);
      } else if (role === "neighbor") {
        basePri = max(185, m.priority);
      } else if (role === "neighbor2") {
        basePri = max(152, m.priority);
      } else if (deep) {
        // Rational foveal weight (zero Math.exp()!) + near-depth weight lets center micro stars beat far anchors
        const du = (sx - visCx) * invRx;
        const dv = (sy - visCy) * invRy;
        wFovea = 1 / (1 + du * du + dv * dv);
        const wNear = clamp(1 - depth / nearDenom, 0, 1);
        basePri = m.priority * microKeepW + wFovea * foveaGain + wNear * nearGain;
      } else {
        basePri = m.priority;
      }
      const pri = basePri + hyst;
      if (role === "normal" && useDeepCells) {
        const cxCell = clamp((sx * invCellW) | 0, 0, cellCols - 1);
        const cyCell = clamp((sy * invCellH) | 0, 0, cellRows - 1);
        const cIdx = cyCell * cellCols + cxCell;
        if (pri > cellBestPri[cIdx]) {
          cellBestPri[cIdx] = pri;
          cellBest[cIdx] = { i, m, id, role, sx, sy, depth, pri, clSlot, wFovea };
        }
        continue;
      }
      if (role === "normal" && rawPts.length >= topK && pri < minRawPri) continue;

      rawPts.push({ i, m, id, role, sx, sy, depth, pri, clSlot, wFovea });
      if (rawPts.length >= topK * 2) {
        rawPts.sort((a, b) => b.pri - a.pri);
        rawPts.length = topK;
        minRawPri = rawPts[topK - 1].pri;
      }
    }
    if (useDeepCells) {
      for (let cIdx = 0; cIdx < cellCount; cIdx += 1) {
        if (cellBest[cIdx]) rawPts.push(cellBest[cIdx]);
      }
    }

    // Phase 2: Measure text ONLY for the Top-K highest-priority in-viewport candidates!
    if (rawPts.length > 1) rawPts.sort((a, b) => b.pri - a.pri);
    const ptLimit = min(rawPts.length, topK);
    for (let k = 0; k < ptLimit; k += 1) {
      const rp = rawPts[k];
      const m = rp.m;
      const role = rp.role;
      const cleanedTxt = m.labelCleaned ? m.label : cleanLabel(m.label);
      if (!cleanedTxt) continue;
      const isHubNode = isG && role === "normal";
      const isMicroNode = !isG && role === "normal" && deep && m.priority < 78;
      const fittedNode = measureHudLabelBox(cleanedTxt, false, isHubNode, false, role === "focus", measureCtx, isMicroNode);
      const txt = fittedNode.text;
      if (!txt) continue;
      const rgb = isG
        ? nodeRgb255(m.data && m.data.node_type)
        : isObsidian
          ? (role === "focus" ? [255, 240, 196] : [220, 232, 252])
          : (S.vData && S.vData.columns && S.vData.columns.c ? palRgb255(S.vData.columns.c[m.index]) : (S.tokens.accent || [188, 218, 245]));
      const nodeR = isG
        ? clamp(
            role === "focus"
              ? 7
              : m.data && (m.data.node_type === "bot" || (m.data.person_weight || 0) >= 60)
                ? 6.5
                : m.data && m.data.node_type === "person"
                  ? 5.5
                  : 4.5,
            4,
            10
          )
        : (role === "focus" ? 7 : role === "neighbor" ? 6 : 5);
      const anchorOffY = nodeR + 6;
      const baseAnchorY = rp.sy - anchorOffY;
      const i3 = rp.i * 3;
      const isNbrRole = role === "neighbor" || role === "neighbor2";
      const microFade = clamp((microT - 0.04) / 0.36, 0.25, 1.0);
      const microOp = clamp(0.46 + 0.48 * rp.wFovea, 0.46, 0.94) * microFade;
      cands.push({
        id: rp.id,
        text: txt,
        wx: ptPos[i3],
        wy: ptPos[i3 + 1],
        wz: ptPos[i3 + 2],
        clSlot: rp.clSlot,
        anchorOffY,
        anchorSx: rp.sx,
        anchorSy: baseAnchorY,
        sx: rp.sx,
        sy: baseAnchorY,
        depth: rp.depth,
        wb: fittedNode.wb,
        hb: role === "focus" ? 21 : isMicroNode ? 16 : 18,
        pri: rp.pri,
        cls: role === "focus" ? "is-focus" : isNbrRole ? "is-neighbor" : (isMicroNode ? "is-micro" : ""),
        kind: role === "focus" ? "focus" : isNbrRole ? "neighbor" : (isG ? "hub" : "normal"),
        tier: role === "focus" ? "focus" : isMicroNode ? "micro" : "detail",
        rgb,
        op: role === "normal" && hasFocus ? 0.28 : (isMicroNode ? microOp : 1.0),
      });
    }

    cands.sort((a, b) => b.pri - a.pri);

    // O(1) priority-ordered screen-space spatial-grid label culling (Sigma.js pattern):
    // Focus & 1-hop neighbors get 12-direction micro-tether (<=42px) + compact padding for 100% visibility!
    labelGrid.clear();
    const chosen = [];
    const seenTxt = (opts && opts.seenTxt) || new Set();
    seenTxt.clear();

    for (let i = 0; i < cands.length && labelGrid.count < maxL; i += 1) {
      const c = cands[i];
      if (!inB(c.sx, c.sy)) continue;
      const isFocusOrNbr = c.kind === "focus" || c.kind === "neighbor";
      if (!isFocusOrNbr && c.tier !== "breadcrumb") {
        const tk = c.text.replace(/[…\s·•]+$/g, "").trim().toLowerCase();
        if (!tk || seenTxt.has(tk)) continue;
        seenTxt.add(tk);
      }
      const wb = c.wb;
      const hb = c.hb;
      const effPadX = isFocusOrNbr ? 4 : padX;
      const effPadY = isFocusOrNbr ? 3 : padY;
      const tryP = (x, y) => {
        if (x - wb * 0.5 < 10 || x + wb * 0.5 > visRight - 10 || y - hb < 46 || y > visBottom - 44) return null;
        const b = { x1: x - wb * 0.5 - effPadX, y1: y - hb - effPadY, x2: x + wb * 0.5 + effPadX, y2: y + effPadY };
        return labelGrid.collides(b) ? null : b;
      };
      let dxPos = c.sx;
      let dyPos = c.sy;
      let box = tryP(dxPos, dyPos);
      if (!box && isFocusOrNbr) {
        // 12-direction compact micro-tether ONLY for focus + 1-hop neighbors (<= 9 labels, O(1) grid!)
        const tries = isG
          ? [[0, -22], [0, 24], [24, -12], [-24, -12], [22, 16], [-22, 16]]
          : [
              [0, -24], [0, 26], [28, 0], [-28, 0],
              [24, -20], [-24, -20], [24, 22], [-24, 22],
              [0, -40], [0, 42], [40, -10], [-40, -10],
            ];
        for (const [ox, oy] of tries) {
          dxPos = clamp(c.sx + ox, wb * 0.5 + 10, max(wb * 0.5 + 10, visRight - wb * 0.5 - 10));
          dyPos = clamp(c.sy + oy, 46 + hb, max(46 + hb, visBottom - 44));
          box = tryP(dxPos, dyPos);
          if (box) break;
        }
      }
      if (!box) continue;
      labelGrid.insert(box);
      c.sx = dxPos;
      c.sy = dyPos;
      chosen.push(c);
    }

    const wasEmpty = slots.size === 0;
    const nextIds = new Set();
    for (const slot of slots.values()) slot.active = false;

    for (let i = 0; i < chosen.length; i += 1) {
      const c = chosen[i];
      nextIds.add(c.id);
      const tOx = c.sx - c.anchorSx;
      const tOy = c.sy - c.anchorSy;
      let sl = slots.get(c.id);
      if (!sl) {
        sl = {
          id: c.id,
          text: c.text,
          cls: c.cls,
          kind: c.kind,
          tier: c.tier || "major",
          wx: c.wx,
          wy: c.wy,
          wz: c.wz,
          clSlot: c.clSlot !== undefined ? c.clSlot : -1,
          anchorOffY: isFin(c.anchorOffY) ? c.anchorOffY : 11,
          fixedScreen: !!c.fixedScreen,
          rgb: c.rgb,
          ox: tOx,
          oy: tOy,
          targetOx: tOx,
          targetOy: tOy,
          visAlpha: S.redM || wasEmpty ? 1 : 0.14,
          active: true,
          baseOp: c.op,
          pri: c.pri,
          wb: c.wb,
          hb: c.hb,
          sx: c.sx,
          sy: c.sy,
          anchorSx: c.anchorSx,
          anchorSy: c.anchorSy,
          depth: c.depth,
        };
        slots.set(c.id, sl);
      } else {
        sl.text = c.text;
        sl.cls = c.cls;
        sl.kind = c.kind;
        sl.tier = c.tier || "major";
        sl.wx = c.wx;
        sl.wy = c.wy;
        sl.wz = c.wz;
        sl.clSlot = c.clSlot !== undefined ? c.clSlot : -1;
        sl.anchorOffY = isFin(c.anchorOffY) ? c.anchorOffY : 11;
        sl.fixedScreen = !!c.fixedScreen;
        sl.rgb = c.rgb;
        sl.targetOx = tOx;
        sl.targetOy = tOy;
        sl.active = true;
        sl.baseOp = c.op;
        sl.pri = c.pri;
        sl.wb = c.wb;
        sl.hb = c.hb;
      }
    }
    prevLabelIds = nextIds;
  }

  function computeOffscreenFocusArrow(S, tokens) {
    if (!S.sel || !isFin(S.focusWorldX) || !S.mvp) return null;
    let x = S.focusWorldX, y = S.focusWorldY, z = S.focusWorldZ;
    const fSlot = S.focusClusterSlot;
    if (fSlot >= 0 && S.clFrames && fSlot < S.clFrames.length && S.clPhases && abs(S.clPhases[fSlot]) > 1e-5) {
      const rp = rotPt(x, y, z, S.clFrames[fSlot], S.clPhases[fSlot]);
      x = rp[0]; y = rp[1]; z = rp[2];
    }
    const m = S.mvp;
    const cw = m[3] * x + m[7] * y + m[11] * z + m[15];
    const ndcX = (m[0] * x + m[4] * y + m[8] * z + m[12]) / (abs(cw) < 1e-4 ? 1e-4 : cw);
    const ndcY = (m[1] * x + m[5] * y + m[9] * z + m[13]) / (abs(cw) < 1e-4 ? 1e-4 : cw);
    const sx = (ndcX * 0.5 + 0.5) * S.w;
    const sy = (0.5 - ndcY * 0.5) * S.h;
    const marginX = 28, marginTop = 64, marginBot = 60;
    const visRight = max(160, S.w - resolveDrawerRightInset(S));
    if (cw > 0.02 && sx >= marginX && sx <= visRight - marginX && sy >= marginTop && sy <= S.h - marginBot) return null;

    const cx = visRight * 0.5, cy = S.h * 0.5;
    let dx = sx - cx, dy = sy - cy;
    if (cw <= 0.02) { dx = -dx; dy = -dy; }
    const len = hypot(dx, dy) || 1;
    dx /= len; dy /= len;

    const halfW = max(60, visRight * 0.5 - 38);
    const halfH = max(60, S.h * 0.5 - 78);
    const dist = min(abs(dx) > 1e-4 ? halfW / abs(dx) : 1e6, abs(dy) > 1e-4 ? halfH / abs(dy) : 1e6);
    const ax = clamp(cx + dx * dist, 32, visRight - 32);
    const ay = clamp(cy + dy * dist, 74, S.h - 70);
    const ang = atan2(dy, dx);
    const isL = !!(tokens && tokens.isLight);
    const col = isL ? (tokens.accent || [46, 114, 182]) : [244, 199, 107];
    return { ax, ay, ang, isL, col };
  }

  function drawOffscreenFocusArrow(ctx, arrow) {
    if (!arrow) return;
    ctx.save();
    ctx.translate(arrow.ax, arrow.ay);
    ctx.rotate(arrow.ang);
    ctx.beginPath();
    ctx.moveTo(9, 0); ctx.lineTo(-6, -6); ctx.lineTo(-3, 0); ctx.lineTo(-6, 6);
    ctx.closePath();
    ctx.fillStyle = rgbaStr(arrow.col, 0.94);
    ctx.fill();
    ctx.strokeStyle = arrow.isL ? "rgba(255,255,255,0.92)" : "rgba(5,7,13,0.90)";
    ctx.lineWidth = 1.1;
    ctx.stroke();
    ctx.restore();
  }

  function computeOffscreenNeighborCapsules(S, visRight, visBottom, palRgb255, nodeRgb255, ctx) {
    const out = [];
    if (!S.sel || !isA(S.focusEndpointCoords) || !S.focusEndpointCoords.length || !S.mvp) {
      S.offscreenCapsules = out;
      return out;
    }
    const m = S.mvp;
    const projectRaw = (x, y, z, clSlot) => {
      let wx = x, wy = y, wz = z;
      if (clSlot >= 0 && S.clFrames && clSlot < S.clFrames.length && S.clPhases && abs(S.clPhases[clSlot]) > 1e-5) {
        const rp = rotPt(wx, wy, wz, S.clFrames[clSlot], S.clPhases[clSlot]);
        wx = rp[0]; wy = rp[1]; wz = rp[2];
      }
      const cw = m[3] * wx + m[7] * wy + m[11] * wz + m[15];
      const safeCw = abs(cw) < 1e-4 ? (cw < 0 ? -1e-4 : 1e-4) : cw;
      const sx = (((m[0] * wx + m[4] * wy + m[8] * wz + m[12]) / safeCw) * 0.5 + 0.5) * S.w;
      const sy = (0.5 - ((m[1] * wx + m[5] * wy + m[9] * wz + m[13]) / safeCw) * 0.5) * S.h;
      return { sx, sy, cw };
    };

    const marginX = 20, marginTop = 64, marginBot = 56;
    const minX = marginX, maxX = max(minX + 60, visRight - marginX);
    const minY = marginTop, maxY = max(minY + 60, visBottom - marginBot);
    let fx = visRight * 0.5, fy = visBottom * 0.5;
    if (isFin(S.focusWorldX)) {
      const fp = projectRaw(S.focusWorldX, S.focusWorldY, S.focusWorldZ, S.focusClusterSlot);
      if (fp.cw > 0.02) {
        fx = clamp(fp.sx, minX + 12, maxX - 12);
        fy = clamp(fp.sy, minY + 12, maxY - 12);
      }
    }

    const fontFamily = resolveHudFontStack();
    const capFont = `500 9.60px ${fontFamily}`;
    const placed = [];
    for (let i = 0; i < S.focusEndpointCoords.length && out.length < 6; i += 1) {
      const ep = S.focusEndpointCoords[i];
      if (!ep) continue;
      const np = projectRaw(ep.wx, ep.wy, ep.wz, ep.clSlot);
      if (np.cw > 0.02 && np.sx >= minX && np.sx <= maxX && np.sy >= minY && np.sy <= maxY) continue;
      let dx = np.sx - fx, dy = np.sy - fy;
      if (np.cw <= 0.02) { dx = -dx; dy = -dy; }
      const len = hypot(dx, dy) || 1;
      dx /= len; dy /= len;
      const txPos = dx > 1e-4 ? (maxX - fx) / dx : (dx < -1e-4 ? (minX - fx) / dx : 1e6);
      const tyPos = dy > 1e-4 ? (maxY - fy) / dy : (dy < -1e-4 ? (minY - fy) / dy : 1e6);
      const tHit = max(0, min(txPos, tyPos));
      const ang = atan2(dy, dx);
      const dirArrows = ["→", "↘", "↓", "↙", "←", "↖", "↑", "↗"];
      const arrowGlyph = dirArrows[((Math.round((ang / (PI * 2)) * 8) % 8) + 8) % 8];
      const rawLbl = ep.label || ep.id || "";
      const fitted = fitHudTextCached(ctx, capFont, "0.01em", `${arrowGlyph} ${rawLbl}`, 112, 9.6);
      const pillW = ceil(fitted.width + 16);
      const pillH = 20;
      let cx = clamp(fx + dx * tHit, minX + pillW * 0.5, max(minX + pillW * 0.5, maxX - pillW * 0.5));
      let cy = clamp(fy + dy * tHit, minY + pillH * 0.5, max(minY + pillH * 0.5, maxY - pillH * 0.5));
      // Nudge away from any already-placed boundary capsule
      for (let tries = 0; tries < 5; tries += 1) {
        const hit = placed.some((b) => !(cx + pillW * 0.5 + 4 <= b.x1 || cx - pillW * 0.5 - 4 >= b.x2 || cy + pillH * 0.5 + 3 <= b.y1 || cy - pillH * 0.5 - 3 >= b.y2));
        if (!hit) break;
        if (abs(dx) >= abs(dy)) cy = clamp(cy + (tries % 2 === 0 ? 24 : -24) * (1 + (tries >> 1)), minY + pillH * 0.5, maxY - pillH * 0.5);
        else cx = clamp(cx + (tries % 2 === 0 ? pillW + 8 : -(pillW + 8)), minX + pillW * 0.5, maxX - pillW * 0.5);
      }
      const box = { x1: cx - pillW * 0.5, y1: cy - pillH * 0.5, x2: cx + pillW * 0.5, y2: cy + pillH * 0.5 };
      if (placed.some((b) => !(box.x2 + 2 <= b.x1 || box.x1 - 2 >= b.x2 || box.y2 + 2 <= b.y1 || box.y1 - 2 >= b.y2))) continue;
      placed.push(box);
      const rgb = ep.kind === "node"
        ? (typeof nodeRgb255 === "function" ? nodeRgb255(ep.nodeType) : [188, 218, 245])
        : (typeof palRgb255 === "function" ? palRgb255(ep.cid || 0) : [188, 218, 245]);
      out.push({
        id: ep.id, kind: ep.kind, index: ep.index, data: ep.data,
        text: fitted.text, cx, cy, w: pillW, h: pillH,
        x1: box.x1, y1: box.y1, x2: box.x2, y2: box.y2, rgb,
      });
    }
    S.offscreenCapsules = out;
    return out;
  }

  function drawOffscreenNeighborCapsules(ctx, capsules, isL, isArchivalIvory) {
    if (!capsules || !capsules.length) return;
    const fontFamily = resolveHudFontStack();
    ctx.save();
    ctx.font = `500 9.60px ${fontFamily}`;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.shadowBlur = 0;
    ctx.shadowOffsetY = 0;
    for (let i = 0; i < capsules.length; i += 1) {
      const cap = capsules[i];
      drawPillRect(ctx, cap.x1, cap.y1, cap.w, cap.h, cap.h * 0.5);
      ctx.fillStyle = isL
        ? (isArchivalIvory ? "rgba(249,246,240,0.95)" : "rgba(255,255,255,0.95)")
        : "rgba(12,16,26,0.90)";
      ctx.fill();
      ctx.strokeStyle = rgbaStr(cap.rgb, isL ? 0.62 : 0.72);
      ctx.lineWidth = 1.0;
      ctx.stroke();
      ctx.fillStyle = isL
        ? (isArchivalIvory ? "rgba(31,28,24,0.94)" : "rgba(22,34,56,0.94)")
        : "rgba(242,246,255,0.94)";
      ctx.fillText(cap.text, cap.cx, cap.cy + 0.5);
    }
    ctx.restore();
  }

  function drawHudCanvas(ctx, w, h, dpr, S, visible, palRgb255, nodeRgb255) {
    const tokens = S.tokens || {};
    const isArchivalIvory = !!tokens.isArchivalIvory || S.starColorway === "archival_ivory";
    const isL = !!tokens.isLight || isArchivalIvory;
    const isObsv = !isL && S.starColorway === "observatory";
    const arrow = computeOffscreenFocusArrow(S, tokens);
    const visRight = max(160, w - resolveDrawerRightInset(S));
    const visBottom = max(160, h - (isFin(S.drawerBottomPx) && S.drawerBottomPx > 0 ? clamp(S.drawerBottomPx, 0, max(0, h - 180)) : 0));
    const capsules = computeOffscreenNeighborCapsules(S, visRight, visBottom, palRgb255, nodeRgb255, ctx);

    // Dirty snapshot guard: skip full-canvas clearRect + redraw (saves ~16MB/frame 2D texture upload)
    // whenever backing canvas is unchanged and every label, capsule & focus arrow moved <0.25px!
    const hasBacking = !!(ctx.canvas && ctx.canvas.width > 0 && ctx.canvas.height > 0);
    if (hasBacking) {
      const cW = ctx.canvas.width;
      const cH = ctx.canvas.height;
      const capKey = capsules.length
        ? capsules.map((c) => `${c.id}:${Math.round(c.cx)},${Math.round(c.cy)}`).join(";")
        : "0";
      const metaKey = `${w}|${h}|${dpr}|${isL ? 1 : 0}|${isObsv ? 1 : 0}|${isArchivalIvory ? 1 : 0}|${S.mode}|${arrow ? `${Math.round(arrow.ax * 4)},${Math.round(arrow.ay * 4)},${Math.round(arrow.ang * 40)}` : "0"}|${capKey}`;
      if (ctx === lastHudCtx && cW === lastHudCw && cH === lastHudCh && metaKey === lastHudSnap && lastHudDraw && lastHudDraw.length === visible.length) {
        let same = true;
        for (let i = 0; i < visible.length; i += 1) {
          const it = visible[i];
          const prev = lastHudDraw[i];
          if (
            it.id !== prev.id || it.text !== prev.text || it.kind !== prev.kind || it.tier !== prev.tier ||
            abs(it.sx - prev.sx) >= 0.25 || abs(it.sy - prev.sy) >= 0.25 ||
            abs(it.anchorSx - prev.anchorSx) >= 0.25 || abs(it.anchorSy - prev.anchorSy) >= 0.25 ||
            abs(it.opacity - prev.opacity) >= 0.015 || abs(it.dofScale - prev.dofScale) >= 0.025
          ) {
            same = false;
            break;
          }
        }
        if (same) return;
      }
      lastHudCtx = ctx;
      lastHudCw = cW;
      lastHudCh = cH;
      lastHudSnap = metaKey;
      const nextDraw = new Array(visible.length);
      for (let i = 0; i < visible.length; i += 1) {
        const it = visible[i];
        nextDraw[i] = { id: it.id, text: it.text, kind: it.kind, tier: it.tier, sx: it.sx, sy: it.sy, anchorSx: it.anchorSx, anchorSy: it.anchorSy, opacity: it.opacity, dofScale: it.dofScale };
      }
      lastHudDraw = nextDraw;
    }

    ctx.save();
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const gold = isObsv ? [222, 195, 146] : [244, 199, 107];
    const ivory = isObsv ? [236, 234, 228] : [255, 247, 223];
    const accent = tokens.accent || [188, 218, 245];

    ctx.textAlign = "center";
    ctx.textBaseline = "middle";

    // Pass 1: Whisper-fine hairline leader lines.
    // Graph mode: 0 ambient leader lines; allow ONLY a subtle <=28px micro-tether on focus/neighbor collision!
    const isGraphMode = S.mode === "graph";
    for (let i = 0; i < visible.length; i += 1) {
      const it = visible[i];
      if (it.tier === "breadcrumb" || it.opacity < 0.08) continue;
      const offDist = hypot(it.sx - it.anchorSx, it.sy - it.anchorSy);
      if (isGraphMode) {
        if (it.kind !== "focus" && it.kind !== "neighbor") continue;
        if (offDist <= 12 || offDist > 28.5) continue;
      } else if (offDist <= 14) {
        continue;
      }
      const col = it.rgb || accent;
      const lineY = it.sy - it.hb * 0.5;
      ctx.save();
      ctx.beginPath();
      ctx.moveTo(it.anchorSx, it.anchorSy + 10);
      ctx.lineTo(it.sx, lineY + (it.anchorSy + 10 > lineY ? it.hb * 0.44 : -it.hb * 0.44));
      ctx.strokeStyle = rgbaStr(
        isArchivalIvory ? mixRgb(col, [58, 49, 38], 0.42) : isL ? mixRgb(col, [42, 60, 92], 0.35) : mixRgb(col, ivory, 0.30),
        (isL ? 0.30 : isObsv ? 0.22 : 0.28) * it.opacity
      );
      ctx.lineWidth = isObsv || isArchivalIvory ? 0.75 : 0.85;
      ctx.stroke();
      ctx.beginPath();
      ctx.arc(it.anchorSx, it.anchorSy + 10, 1.4, 0, PI * 2);
      ctx.fillStyle = rgbaStr(col, 0.72 * it.opacity);
      ctx.fill();
      ctx.restore();
    }

    // Pass 2: Frameless Observatory & Archival Editorial Typography
    const fontFamily = resolveHudFontStack();
    for (let i = 0; i < visible.length; i += 1) {
      const it = visible[i];
      if (it.opacity < 0.03) continue;
      const isCluster = it.kind === "cluster";
      const isFocus = it.kind === "focus";
      const isNbr = it.kind === "neighbor";
      const isHub = it.kind === "hub";
      const isMajor = it.tier === "major";
      const isMicro = it.tier === "micro";
      const col = it.rgb || accent;
      const sc = Math.round(it.dofScale * 20) / 20;
      const fontSize = (isCluster ? (isMajor ? 12.0 : 10.5) : isFocus ? 11.8 : isMicro ? 9.6 : 10.4) * sc;
      const fontWeight = isFocus ? "600" : (isCluster && isMajor ? "500" : "400");
      const fontStr = `${fontWeight} ${fontSize.toFixed(2)}px ${fontFamily}`;
      const lsStr = isCluster ? (isMajor ? "0.06em" : "0.04em") : (isFocus ? "0.03em" : isMicro ? "0.01em" : "0.015em");
      ctx.font = fontStr;
      if ("letterSpacing" in ctx) {
        ctx.letterSpacing = lsStr;
      }
      // Pixel-exact ellipsis truncation via cached measureText (NEVER pass maxWidth to fillText to squish CJK!)
      const maxTextW = (isCluster ? 158 : isFocus ? 154 : isMicro ? 116 : 148) * sc;
      const fitted = fitHudTextCached(ctx, fontStr, lsStr, it.text, maxTextW, fontSize);
      const drawTxt = fitted.text;
      const textW = fitted.width;
      const pillH = (isCluster ? (isMajor ? 21 : 18) : isFocus ? 21 : isMicro ? 16 : 18) * sc;
      const padX = isCluster ? 18 * sc : (isFocus ? 14 * sc : 10 * sc);
      const pillW = textW + padX;
      const pillX = it.sx - pillW * 0.5;
      const pillY = it.sy - pillH;
      const cyMid = pillY + pillH * 0.5;

      ctx.save();
      ctx.globalAlpha = clamp(it.opacity, 0, 1);

      if (isL) {
        // Light & Archival Ivory Stage: crisp museum-print typography
        const paperBgFocus = isArchivalIvory ? "rgba(249,246,240,0.97)" : "rgba(255,255,255,0.96)";
        const paperBgNbr = isArchivalIvory ? "rgba(249,246,240,0.92)" : "rgba(255,255,255,0.90)";
        const paperHalo = isArchivalIvory ? "rgba(244,239,230,0.95)" : "rgba(255,255,255,0.94)";
        const inkMain = isArchivalIvory ? "rgba(31,28,24,0.95)" : "rgba(22,34,56,0.94)";
        const inkSub = isArchivalIvory ? "rgba(74,66,56,0.86)" : "rgba(52,68,94,0.84)";
        const tagRad = isArchivalIvory ? 4 : pillH * 0.5;

        if (isFocus || isNbr) {
          ctx.shadowColor = isArchivalIvory ? "rgba(42,34,24,0.08)" : "rgba(24,42,72,0.09)";
          ctx.shadowBlur = isArchivalIvory ? 3 : 7;
          ctx.shadowOffsetY = 1;
          drawPillRect(ctx, pillX, pillY, pillW, pillH, tagRad);
          ctx.fillStyle = isFocus ? paperBgFocus : paperBgNbr;
          ctx.fill();
          ctx.shadowBlur = 0; ctx.shadowOffsetY = 0;
          ctx.strokeStyle = isArchivalIvory
            ? rgbaStr(isFocus ? col : [58, 49, 38], isFocus ? 0.56 : 0.24)
            : rgbaStr(isFocus ? accent : col, isFocus ? 0.54 : 0.34);
          ctx.lineWidth = isFocus ? 1.0 : 0.8;
          ctx.stroke();
          ctx.fillStyle = inkMain;
          ctx.fillText(drawTxt, it.sx, cyMid + 0.5);
        } else if (isCluster) {
          const dmR = 2.6 * sc;
          const dmX = it.sx - textW * 0.5 - 6 * sc;
          ctx.shadowColor = paperHalo;
          ctx.shadowBlur = isArchivalIvory ? 4 : 5;
          ctx.beginPath();
          ctx.moveTo(dmX, cyMid - dmR); ctx.lineTo(dmX + dmR, cyMid); ctx.lineTo(dmX, cyMid + dmR); ctx.lineTo(dmX - dmR, cyMid);
          ctx.closePath();
          ctx.fillStyle = rgbaStr(col, 0.94);
          ctx.fill();
          ctx.fillStyle = isMajor ? inkMain : inkSub;
          ctx.fillText(drawTxt, it.sx + 4 * sc, cyMid + 0.5);
        } else {
          // Disable expensive CPU shadowBlur on micro LOD labels to keep HUD draw <= 1.8ms
          ctx.shadowColor = paperHalo;
          ctx.shadowBlur = isMicro ? 0 : (isArchivalIvory ? 4 : 5);
          if (isHub) {
            ctx.beginPath();
            ctx.arc(it.sx - textW * 0.5 - 5 * sc, cyMid, 2.0 * sc, 0, PI * 2);
            ctx.fillStyle = rgbaStr(col, 0.90);
            ctx.fill();
          }
          ctx.fillStyle = isMicro ? inkSub : inkMain;
          ctx.fillText(drawTxt, it.sx + (isHub ? 3 * sc : 0), cyMid + 0.5);
        }
      } else {
        // Dark Stage: frameless astronomical catalog typography with crisp dark halo stroke
        const drawDarkText = (txt, tx, ty) => {
          if (typeof ctx.strokeText === "function") {
            ctx.save();
            ctx.shadowBlur = 0;
            ctx.shadowOffsetY = 0;
            ctx.lineJoin = "round";
            ctx.miterLimit = 2;
            ctx.lineWidth = isMicro ? 2.0 : 2.5;
            ctx.strokeStyle = "rgba(10,12,18,0.88)";
            ctx.strokeText(txt, tx, ty);
            ctx.restore();
          }
          ctx.fillText(txt, tx, ty);
        };
        // Micro labels strictly set shadowBlur=0 to keep 60fps across dense CJK label sets
        ctx.shadowColor = isObsv ? "rgba(10,11,14,0.92)" : "rgba(5,7,13,0.96)";
        ctx.shadowBlur = isMicro ? 0 : (isObsv ? 4 : (isFocus ? 8 : 6));
        ctx.shadowOffsetY = isMicro ? 0 : 1;

        if (isFocus) {
          const lineHalf = min(textW * 0.52, 68 * sc);
          ctx.fillStyle = rgbaStr(ivory, 0.98);
          drawDarkText(drawTxt, it.sx, cyMid);
          ctx.shadowBlur = isObsv ? 2 : 4;
          ctx.beginPath();
          ctx.moveTo(it.sx - lineHalf, cyMid + fontSize * 0.68);
          ctx.lineTo(it.sx + lineHalf, cyMid + fontSize * 0.68);
          ctx.strokeStyle = rgbaStr(gold, isObsv ? 0.68 : 0.72);
          ctx.lineWidth = 1.0;
          ctx.stroke();
        } else if (isNbr) {
          ctx.fillStyle = rgbaStr(mixRgb(col, ivory, 0.68), 0.94);
          drawDarkText(drawTxt, it.sx, cyMid);
        } else if (isCluster) {
          const dmR = (isMajor ? 2.4 : 1.8) * sc;
          const dmX = it.sx - textW * 0.5 - 7 * sc;
          ctx.beginPath();
          ctx.moveTo(dmX, cyMid - dmR);
          ctx.lineTo(dmX + dmR, cyMid);
          ctx.lineTo(dmX, cyMid + dmR);
          ctx.lineTo(dmX - dmR, cyMid);
          ctx.closePath();
          ctx.fillStyle = rgbaStr(isMajor && !isObsv ? mixRgb(col, gold, 0.35) : col, isMajor ? 0.90 : 0.76);
          ctx.fill();

          ctx.fillStyle = rgbaStr(
            mixRgb(col, ivory, isObsv ? (isMajor ? 0.78 : 0.64) : (isMajor ? 0.70 : 0.58)),
            isMajor ? 0.94 : 0.78
          );
          drawDarkText(drawTxt, it.sx + 4 * sc, cyMid);
        } else {
          const dotX = it.sx - textW * 0.5 - 5 * sc;
          if (isHub) {
            ctx.beginPath();
            ctx.arc(dotX, cyMid, 1.9 * sc, 0, PI * 2);
            ctx.fillStyle = rgbaStr(col, 0.88);
            ctx.fill();
          }
          ctx.fillStyle = rgbaStr(mixRgb(col, ivory, 0.74), 0.90);
          drawDarkText(drawTxt, it.sx + (isHub ? 3 * sc : 0), cyMid);
        }
      }
      ctx.restore();
    }

    if ("letterSpacing" in ctx) ctx.letterSpacing = "0px";
    drawOffscreenNeighborCapsules(ctx, capsules, isL, isArchivalIvory);
    drawOffscreenFocusArrow(ctx, arrow);
    ctx.restore();
  }

  function update(S, nowMs, dt, proj, palRgb255, nodeRgb255, hudCanvas, fallbackDomWriter, opts) {
    // 1. Freeze layout when camera is settled (0.0px idle label jitter!):
    // Include drX/drY off-axis drawer animation & full multi-cluster phaseHash in camDelta
    const phaseHash = isFin(S.phaseHash) ? S.phaseHash : ((S.clPhases && S.clPhases.length) ? S.clPhases[0] : 0);
    const drX = S.drX || 0;
    const drY = S.drY || 0;
    const tx0 = S.tgt ? (S.tgt[0] || 0) : 0;
    const ty0 = S.tgt ? (S.tgt[1] || 0) : 0;
    const tz0 = S.tgt ? (S.tgt[2] || 0) : 0;
    const camDelta = !lastCam
      ? Infinity
      : abs((S.yaw || 0) - lastCam.yaw) * 400
        + abs((S.pitch || 0) - lastCam.pitch) * 400
        + abs((S.dist || 0) - lastCam.dist) * 260
        + abs(tx0 - lastCam.tx) * 300
        + abs(ty0 - lastCam.ty) * 300
        + abs(tz0 - lastCam.tz) * 300
        + abs(drX - (lastCam.drX || 0)) * 400
        + abs(drY - (lastCam.drY || 0)) * 400
        + abs(phaseHash - (lastCam.phaseHash || 0)) * 180;
    const rightInset = resolveDrawerRightInset(S);
    const visRight = max(160, S.w - rightInset);
    const hctx = hudCanvas && typeof hudCanvas.getContext === "function" ? hudCanvas.getContext("2d") : null;
    const hardStateChanged = !lastCam
      || S.w !== lastCam.w || S.h !== lastCam.h
      || abs(rightInset - (lastCam.rightInset || 0)) > 1
      || S.mode !== lastCam.mode
      || S.sel !== lastCam.sel
      || S.hCl !== lastCam.hCl;
    const hovChanged = !!(lastCam && S.hovId !== lastCam.hovId);
    const cameraMoved = hardStateChanged || camDelta > 0.35;
    const elapsedLayout = nowMs - lastLayoutMs;
    const shouldRunHard = (layoutDirty && !softDirty) || hardStateChanged;
    const shouldRunSoft = (softDirty || hovChanged) && elapsedLayout >= 48;
    const shouldRunCam = cameraMoved && elapsedLayout >= 96;
    let deferredSoft = (softDirty || hovChanged) && !shouldRunHard && !shouldRunSoft;
    if (shouldRunHard || shouldRunSoft || shouldRunCam) {
      lastLayoutMs = nowMs;
      layoutDirty = false;
      softDirty = false;
      deferredSoft = false;
      lastCam = {
        yaw: S.yaw || 0,
        pitch: S.pitch || 0,
        dist: S.dist || 0,
        tx: tx0,
        ty: ty0,
        tz: tz0,
        drX,
        drY,
        w: S.w,
        h: S.h,
        rightInset,
        mode: S.mode,
        sel: S.sel,
        hovId: S.hovId,
        hCl: S.hCl,
        phaseHash,
      };
      runLayoutPass(S, proj, palRgb255, nodeRgb255, opts, hctx);
    }

    // 2. EVERY FRAME (60/120fps) subpixel camera projection + exponential time-damped offset tracking!
    const damp = S.redM ? 1 : (1 - exp(-max(dt, 0.001) * 14));
    const rawVisible = [];
    let settling = deferredSoft;
    const frames = S.clFrames || [];
    const phases = S.clPhases || null;
    const rotN = prepGalaxyRotCache(frames, phases);

    for (const [id, sl] of slots.entries()) {
      let anchorSx;
      let anchorSy;
      let pDepth;
      if (sl.fixedScreen) {
        anchorSx = visRight * 0.5;
        anchorSy = S.w < 768 ? 72 : 76;
        pDepth = 0.1;
      } else {
        let wx = sl.wx, wy = sl.wy, wz = sl.wz;
        if (rotN > 0 && sl.clSlot >= 0 && sl.clSlot < rotN && _rotOn[sl.clSlot]) {
          const f = frames[sl.clSlot];
          const rx = wx - f.cx, ry = wy - f.cy, rz = wz - f.cz;
          const kx = f.n[0], ky = f.n[1], kz = f.n[2];
          const rc = _rotC[sl.clSlot], rs = _rotS[sl.clSlot], oneC = 1 - rc;
          const kdr = kx * rx + ky * ry + kz * rz;
          wx = f.cx + rx * rc + (ky * rz - kz * ry) * rs + kx * kdr * oneC;
          wy = f.cy + ry * rc + (kz * rx - kx * rz) * rs + ky * kdr * oneC;
          wz = f.cz + rz * rc + (kx * ry - ky * rx) * rs + kz * kdr * oneC;
        }
        const p = proj(wx, wy, wz);
        if (!p) {
          if (!sl.active) slots.delete(id);
          continue;
        }
        anchorSx = p.sx;
        anchorSy = p.sy - (isFin(sl.anchorOffY) ? sl.anchorOffY : 11);
        pDepth = p.depth;
      }
      sl.ox += (sl.targetOx - sl.ox) * damp;
      sl.oy += (sl.targetOy - sl.oy) * damp;
      const targetVis = sl.active ? 1 : 0;
      sl.visAlpha += (targetVis - sl.visAlpha) * damp;

      if (!sl.active && sl.visAlpha < 0.02) {
        slots.delete(id);
        continue;
      }
      if (abs(sl.targetOx - sl.ox) <= 0.15) sl.ox = sl.targetOx;
      if (abs(sl.targetOy - sl.oy) <= 0.15) sl.oy = sl.targetOy;
      if (abs(targetVis - sl.visAlpha) <= 0.015) sl.visAlpha = targetVis;
      if (abs(sl.targetOx - sl.ox) > 0.15 || abs(sl.targetOy - sl.oy) > 0.15 || abs(targetVis - sl.visAlpha) > 0.015) {
        settling = true;
      }

      const hw = sl.wb * 0.5;
      if (rightInset > 0 && anchorSx > visRight - 8) continue;
      const sx = clamp(anchorSx + sl.ox, hw + 10, max(hw + 10, visRight - hw - 10));
      const sy = clamp(anchorSy + sl.oy, 58 + sl.hb, max(58 + sl.hb, S.h - 54));
      const relD = pDepth / max(0.85, S.dist);
      const rawDofScale = sl.kind === "focus" || sl.tier === "breadcrumb" ? 1.04 : clamp(1.12 - relD * 0.18, 0.82, 1.06);
      const dofScale = Math.round(rawDofScale * 20) / 20;
      const dofAlpha = sl.kind === "focus" || sl.tier === "breadcrumb" ? 1.0 : clamp(1.22 - relD * 0.26, 0.44, 1.0);
      const opacity = clamp(sl.baseOp * sl.visAlpha * dofAlpha, 0, 1);

      sl.anchorSx = anchorSx;
      sl.anchorSy = anchorSy;
      sl.sx = sx;
      sl.sy = sy;
      sl.depth = pDepth;

      rawVisible.push({
        id: sl.id,
        text: sl.text,
        cls: sl.cls,
        kind: sl.kind,
        tier: sl.tier,
        active: !!sl.active,
        pri: sl.pri || 0,
        rgb: sl.rgb,
        sx,
        sy,
        anchorSx,
        anchorSy,
        depth: pDepth,
        wb: sl.wb,
        hb: sl.hb,
        dofScale,
        opacity,
      });
    }

    // 3. Strict 0-Collision Live Frame Guard (active labels always take priority over fading-out labels!)
    rawVisible.sort((a, b) => {
      if (a.active !== b.active) return a.active ? -1 : 1;
      const pa = a.kind === "focus" ? 3 : a.kind === "neighbor" ? 2 : (a.tier === "major" ? 1 : 0);
      const pb = b.kind === "focus" ? 3 : b.kind === "neighbor" ? 2 : (b.tier === "major" ? 1 : 0);
      if (pa !== pb) return pb - pa;
      return (b.pri - a.pri) || (a.depth - b.depth);
    });
    const visible = [];
    const acceptedBoxes = [];
    // Cap desktop dynamic label count at 36 to keep HUD rendering within 60fps frame budget
    const liveCap = S.w < 768 ? (S.dist < 1.35 || S.sel ? 10 : 6) : 36;
    for (let i = 0; i < rawVisible.length && visible.length < liveCap; i += 1) {
      const it = rawVisible[i];
      if (it.opacity < 0.03) continue;
      const b = {
        x1: it.sx - it.wb * 0.5 - 2,
        y1: it.sy - it.hb - 2,
        x2: it.sx + it.wb * 0.5 + 2,
        y2: it.sy + 2,
      };
      let hit = false;
      for (let j = 0; j < acceptedBoxes.length; j += 1) {
        const p = acceptedBoxes[j];
        if (!(b.x2 <= p.x1 || b.x1 >= p.x2 || b.y2 <= p.y1 || b.y1 >= p.y2)) {
          hit = true;
          break;
        }
      }
      if (!hit) {
        acceptedBoxes.push(b);
        visible.push(it);
      }
    }

    // Draw far labels first so closer / focus labels sit cleanly on top
    visible.sort((a, b) => {
      const pa = a.kind === "focus" ? 2 : a.kind === "neighbor" ? 1 : 0;
      const pb = b.kind === "focus" ? 2 : b.kind === "neighbor" ? 1 : 0;
      if (pa !== pb) return pa - pb;
      return b.depth - a.depth;
    });
    lastVisibleList = visible;

    const drawDpr = isFin(S.hudDpr) && S.hudDpr > 0 ? S.hudDpr : (S.dpr || 1);
    if (hctx) {
      drawHudCanvas(hctx, S.w, S.h, drawDpr, S, visible, palRgb255, nodeRgb255);
    } else if (typeof fallbackDomWriter === "function") {
      computeOffscreenNeighborCapsules(S, visRight, max(160, S.h - (isFin(S.drawerBottomPx) ? S.drawerBottomPx : 0)), palRgb255, nodeRgb255, null);
      fallbackDomWriter(visible);
    }
    return settling;
  }

  return {
    invalidate,
    clear,
    update,
    drawHudCanvas,
    getVisibleLabels: () => lastVisibleList.map((it) => ({
      id: it.id,
      text: it.text,
      kind: it.kind,
      tier: it.tier,
      sx: it.sx,
      sy: it.sy,
      wb: it.wb,
      hb: it.hb,
      anchorSx: it.anchorSx,
      anchorSy: it.anchorSy,
      depth: it.depth,
      opacity: it.opacity,
    })),
  };
}

export function writeDomFallbackLabels(layer, pool, visible, xfFn) {
  if (!layer) return;
  const clsOf = (cl) => "atlas-label-chip" + (cl ? " " + cl : "");
  const xf = xfFn || ((x, y) => "translate3d(" + x.toFixed(1) + "px," + y.toFixed(1) + "px,0) translate(-50%,-100%)");
  if (typeof document !== "undefined" && typeof layer.appendChild === "function") {
    for (let i = 0; i < visible.length; i++) {
      const ch = visible[i];
      let sl = pool[i];
      if (!sl) {
        const el = document.createElement("span");
        layer.appendChild(el);
        sl = { el, t: "", c: "", x: -9e3, y: -9e3, o: "", v: false };
        pool.push(sl);
      }
      const fc = clsOf(ch.cls);
      const { el } = sl;
      const op = ch.opacity.toFixed(2);
      if (sl.c !== fc) el.className = sl.c = fc;
      if (sl.t !== ch.text) el.textContent = sl.t = ch.text;
      if (sl.o !== op) el.style.opacity = sl.o = op;
      if (!sl.v) { el.style.display = ""; sl.v = true; }
      sl.x = ch.sx;
      sl.y = ch.sy;
      el.style.transform = xf(ch.sx, ch.sy);
    }
    for (let i = visible.length; i < pool.length; i++) {
      if (pool[i].v) { pool[i].el.style.display = "none"; pool[i].v = false; }
    }
    return;
  }
  layer.innerHTML = visible
    .map((ch) => `<span class="${clsOf(ch.cls)}" style="transform:${xf(ch.sx, ch.sy)};opacity:${ch.opacity.toFixed(2)}">${String(ch.text || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")}</span>`)
    .join("");
}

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

function approxLabelWidth(txt, isMajorCluster, isHub) {
  const pad = isMajorCluster ? 32 : (isHub ? 30 : 24);
  const ls = isMajorCluster ? 0.9 : 0.45;
  let w = pad;
  for (let i = 0; i < txt.length; i += 1) {
    w += (txt.charCodeAt(i) > 255 ? 13.6 : 7.8) + ls;
  }
  return min(196, ceil(w * 1.06));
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
  let lastCam = null;

  function invalidate() {
    layoutDirty = true;
    lastLayoutMs = -1e9;
    lastCam = null;
  }

  function clear() {
    slots.clear();
    labelGrid.clear();
    prevLabelIds = new Set();
    lastVisibleList = [];
    layoutDirty = true;
    lastLayoutMs = -1e9;
    lastCam = null;
  }

  function runLayoutPass(S, proj, palRgb255, nodeRgb255, opts) {
    const hasFocus = !!(S.sel || S.hovId || (S.probe && S.probe.hits && S.probe.hits.length));
    // Hierarchical Zoom LOD thresholds:
    // Panorama: S.dist >= 2.15 (top major galaxies)
    // Mid-zoom: 1.35 <= S.dist < 2.15 (major galaxies + smoothly revealed sub-clusters)
    // Deep-zoom: S.dist < 1.35 (key hub / high-salience memories inside focal galaxy)
    const deep = S.dist < 1.35;
    const midZoom = S.dist < 2.15;
    const isG = S.mode === "graph";
    const cands = [];
    const inB = (x, y) => x >= 32 && x <= S.w - 32 && y >= 56 && y <= S.h - 52;
    const padX = isFin(opts && opts.padX) ? opts.padX : (isG ? 10 : 8);
    const padY = isG ? 6 : 5;
    const isObsidian = !(S.tokens && S.tokens.isLight) && S.starColorway === "obsidian_gold";

    if (S.mode === "vector" && S.vData && isA(S.vData.clusters) && !deep) {
      // Rank clusters descending by size so panorama surfaces clean major galaxies first
      const sortedCl = S.vData.clusters
        .filter((cl) => cl && !(S.vMask && S.vData.columns && S.vData.columns.c && S.clVis && (S.clVis.get(cl.id) || 0) <= 0))
        .slice()
        .sort((a, b) => (b.count || 0) - (a.count || 0));
      const majorQuota = S.w < 768 ? 6 : 10;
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
        const id = "cl:" + cl.id;
        const hyst = prevLabelIds.has(id) ? 8 : 0;
        const subFade = isMajor || isHCl ? 1.0 : clamp((2.15 - S.dist) / 0.55, 0.25, 0.92);
        const baseRgb = isObsidian
          ? (isMajor ? [246, 224, 174] : [206, 222, 246])
          : palRgb255(cl.id);
        clC.push({
          id,
          text: tx,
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
          wb: approxLabelWidth(tx, isMajor),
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
        relaxLabelsContinuous(clC, S.w, S.h, padX * 2 + 4, padY * 2 + 4, 24);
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
          const bcX = S.w * 0.5;
          const bcY = S.w < 768 ? 72 : 76;
          cands.push({
            id: "cl-bc:" + focalCl.id,
            text: tx,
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
            wb: approxLabelWidth(tx, true),
            hb: 22,
            pri: 215,
            cls: "is-cluster is-major is-breadcrumb",
            kind: "cluster",
            tier: "breadcrumb",
            rgb: isObsidian ? [246, 224, 174] : palRgb255(focalCl.id),
            op: 0.94,
          });
        }
      }
    }

    const stride = deep ? 1 : (S.ptCnt > 480 ? ceil(S.ptCnt / 360) : 1);
    const maxCh = isG ? 12 : 13;
    const checkTime = S.mode === "vector" && S.ptTime && S.ptTime.length >= S.ptCnt && (S.tlMin > 0 || S.tlMax < 1.5);
    const frames = S.clFrames || [];
    const phases = S.clPhases || null;
    const ptSlots = S.ptSlot || null;

    for (let i = 0; i < S.ptCnt; i += 1) {
      const m = S.ptMeta[i];
      if (!m) continue;
      if (checkTime) {
        const tn = S.ptTime[i];
        if (tn >= 0 && (tn < S.tlMin || tn > S.tlMax)) continue;
      }
      const isHovNode = !!(S.hovId && m.id === S.hovId);
      const role = isHovNode ? "focus" : m.role;
      // STRICT MACRO SENTENCE LEAK GUARD: single-memory labels NEVER appear when S.dist >= 1.35!
      if (S.mode === "vector" && role === "normal" && !deep) continue;
      if (role === "normal") {
        if (S.sel) continue;
        if (isG && m.data && (m.data.node_type === "memory" || m.data.node_type === "cue") && !deep) continue;
        if (!deep && ((!isG && i % stride !== 0) || m.priority < 64)) continue;
      }
      let wx = S.ptPos[i * 3], wy = S.ptPos[i * 3 + 1], wz = S.ptPos[i * 3 + 2];
      const clSlot = ptSlots && ptSlots.length > i ? ptSlots[i] : -1;
      if (clSlot >= 0 && clSlot < frames.length && phases && abs(phases[clSlot]) > 1e-5) {
        const rp = rotPt(wx, wy, wz, frames[clSlot], phases[clSlot]);
        wx = rp[0]; wy = rp[1]; wz = rp[2];
      }
      const p = proj(wx, wy, wz);
      if (!p || !inB(p.sx, p.sy)) continue;
      if (deep && role === "normal" && p.depth > S.dist * 2.15) continue;

      const cleanedTxt = cleanLabel(m.label);
      const txt = cleanedTxt.length > maxCh ? cleanedTxt.slice(0, maxCh) + "…" : cleanedTxt;
      if (!txt) continue;
      const id = (isG ? "g:" : "m:") + m.id;
      const hyst = prevLabelIds.has(id) ? 8 : 0;
      const basePri = role === "focus"
        ? max(224, m.priority)
        : (role === "normal" && deep ? m.priority + max(0, 52 - p.depth * 24) : m.priority);
      const rgb = isG
        ? nodeRgb255(m.data && m.data.node_type)
        : isObsidian
          ? (role === "focus" ? [255, 240, 196] : [220, 232, 252])
          : (S.vData && S.vData.columns && S.vData.columns.c ? palRgb255(S.vData.columns.c[m.index]) : (S.tokens.accent || [188, 218, 245]));
      const isHubNode = isG && role === "normal";
      // Graph mode: anchor each node label directly above its node at (p.sx, p.sy - r - 6)
      // with ZERO radial shoulder push and ZERO unbounded relaxation (MIT Sigma.js pattern).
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
        : 5;
      const anchorOffY = nodeR + 6;
      const baseAnchorY = p.sy - anchorOffY;
      cands.push({
        id,
        text: txt,
        wx: S.ptPos[i * 3],
        wy: S.ptPos[i * 3 + 1],
        wz: S.ptPos[i * 3 + 2],
        clSlot,
        anchorOffY,
        anchorSx: p.sx,
        anchorSy: baseAnchorY,
        sx: p.sx,
        sy: baseAnchorY,
        depth: p.depth,
        wb: approxLabelWidth(txt, false, isHubNode),
        hb: role === "focus" ? 21 : 18,
        pri: basePri + hyst,
        cls: role === "focus" ? "is-focus" : role === "neighbor" ? "is-neighbor" : "",
        kind: role === "focus" ? "focus" : role === "neighbor" ? "neighbor" : (isG ? "hub" : "normal"),
        tier: role === "focus" ? "focus" : "detail",
        rgb,
        op: role === "normal" && hasFocus ? 0.28 : 1.0,
      });
    }

    cands.sort((a, b) => b.pri - a.pri);

    const isCompactVp = S.w < 768;
    const maxL = S.sel ? (isCompactVp ? 6 : (isG ? 16 : 8)) : (isCompactVp ? 6 : deep ? 18 : (midZoom ? 16 : 12));

    // O(1) priority-ordered screen-space spatial-grid label culling (Sigma.js pattern):
    // In Graph mode, ambient labels sit strictly anchored above their nodes and reject
    // cleanly on overlap; ONLY hovered/selected focus+neighbor collisions allow <=28px micro-tether.
    labelGrid.clear();
    const chosen = [];
    const seenTxt = (opts && opts.seenTxt) || new Set();
    seenTxt.clear();

    for (let i = 0; i < cands.length && labelGrid.count < maxL; i += 1) {
      const c = cands[i];
      if (!inB(c.sx, c.sy)) continue;
      if (c.kind !== "focus" && c.kind !== "neighbor" && c.tier !== "breadcrumb") {
        const tk = c.text.replace(/[…\s·•]+$/g, "").trim().toLowerCase();
        if (!tk || seenTxt.has(tk)) continue;
        seenTxt.add(tk);
      }
      const wb = c.wb;
      const hb = c.hb;
      const tryP = (x, y) => {
        if (x - wb * 0.5 < 10 || x + wb * 0.5 > S.w - 10 || y - hb < 46 || y > S.h - 46) return null;
        const b = { x1: x - wb * 0.5 - padX, y1: y - hb - padY, x2: x + wb * 0.5 + padX, y2: y + padY };
        return labelGrid.collides(b) ? null : b;
      };
      let dxPos = c.sx;
      let dyPos = c.sy;
      let box = tryP(dxPos, dyPos);
      if (!box && (c.cls === "is-neighbor" || c.cls === "is-focus")) {
        // Strictly <= 28px micro-offsets ONLY on hovered/selected focus+neighbor collision!
        const tries = isG
          ? [[0, -22], [0, 24], [24, -12], [-24, -12], [22, 16], [-22, 16]]
          : [[0, 28], [0, -24], [0, 48], [0, -44]];
        for (const [ox, oy] of tries) {
          dxPos = c.sx + ox;
          dyPos = c.sy + oy;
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

  function drawOffscreenFocusArrow(ctx, S, tokens) {
    if (!S.sel || !isFin(S.focusWorldX)) return;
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
    if (cw > 0.02 && sx >= marginX && sx <= S.w - marginX && sy >= marginTop && sy <= S.h - marginBot) return;

    const cx = S.w * 0.5, cy = S.h * 0.5;
    let dx = sx - cx, dy = sy - cy;
    if (cw <= 0.02) { dx = -dx; dy = -dy; }
    const len = hypot(dx, dy) || 1;
    dx /= len; dy /= len;

    const halfW = max(60, S.w * 0.5 - 38);
    const halfH = max(60, S.h * 0.5 - 78);
    const dist = min(abs(dx) > 1e-4 ? halfW / abs(dx) : 1e6, abs(dy) > 1e-4 ? halfH / abs(dy) : 1e6);
    const ax = clamp(cx + dx * dist, 32, S.w - 32);
    const ay = clamp(cy + dy * dist, 74, S.h - 70);
    const ang = atan2(dy, dx);
    const isL = !!(tokens && tokens.isLight);
    const col = isL ? (tokens.accent || [46, 114, 182]) : [244, 199, 107];

    ctx.save();
    ctx.translate(ax, ay);
    ctx.rotate(ang);
    ctx.beginPath();
    ctx.moveTo(9, 0); ctx.lineTo(-6, -6); ctx.lineTo(-3, 0); ctx.lineTo(-6, 6);
    ctx.closePath();
    ctx.fillStyle = rgbaStr(col, 0.94);
    ctx.fill();
    ctx.strokeStyle = isL ? "rgba(255,255,255,0.92)" : "rgba(5,7,13,0.90)";
    ctx.lineWidth = 1.1;
    ctx.stroke();
    ctx.restore();
  }

  function drawHudCanvas(ctx, w, h, dpr, S, visible) {
    ctx.save();
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const tokens = S.tokens || {};
    const isArchivalIvory = !!tokens.isArchivalIvory || S.starColorway === "archival_ivory";
    const isL = !!tokens.isLight || isArchivalIvory;
    const isObsv = !isL && S.starColorway === "observatory";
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
    for (let i = 0; i < visible.length; i += 1) {
      const it = visible[i];
      if (it.opacity < 0.03) continue;
      const isCluster = it.kind === "cluster";
      const isFocus = it.kind === "focus";
      const isNbr = it.kind === "neighbor";
      const isHub = it.kind === "hub";
      const isMajor = it.tier === "major";
      const col = it.rgb || accent;
      const sc = it.dofScale;
      const fontSize = (isCluster ? (isMajor ? 12.0 : 10.5) : isFocus ? 11.8 : 10.4) * sc;
      const fontWeight = isFocus ? "600" : (isCluster && isMajor ? "500" : "400");
      ctx.font = `${fontWeight} ${fontSize.toFixed(2)}px system-ui, -apple-system, "PingFang SC", sans-serif`;
      if ("letterSpacing" in ctx) {
        ctx.letterSpacing = isCluster ? (isMajor ? "0.06em" : "0.04em") : (isFocus ? "0.03em" : "0.015em");
      }
      const textW = min(158 * sc, ctx.measureText(it.text).width);
      const pillH = (isCluster ? (isMajor ? 21 : 18) : isFocus ? 21 : 18) * sc;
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
          ctx.fillText(it.text, it.sx, cyMid + 0.5, textW + 4);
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
          ctx.fillText(it.text, it.sx + 4 * sc, cyMid + 0.5, textW + 4);
        } else {
          ctx.shadowColor = paperHalo;
          ctx.shadowBlur = isArchivalIvory ? 4 : 5;
          if (isHub) {
            ctx.beginPath();
            ctx.arc(it.sx - textW * 0.5 - 5 * sc, cyMid, 2.0 * sc, 0, PI * 2);
            ctx.fillStyle = rgbaStr(col, 0.90);
            ctx.fill();
          }
          ctx.fillStyle = inkMain;
          ctx.fillText(it.text, it.sx + (isHub ? 3 * sc : 0), cyMid + 0.5, textW + 4);
        }
      } else {
        // Dark Stage: frameless astronomical catalog typography with crisp 2.5px dark halo stroke
        const drawDarkText = (txt, tx, ty, mw) => {
          if (typeof ctx.strokeText === "function") {
            ctx.save();
            ctx.shadowBlur = 0;
            ctx.shadowOffsetY = 0;
            ctx.lineJoin = "round";
            ctx.miterLimit = 2;
            ctx.lineWidth = 2.5;
            ctx.strokeStyle = "rgba(10,12,18,0.88)";
            ctx.strokeText(txt, tx, ty, mw);
            ctx.restore();
          }
          ctx.fillText(txt, tx, ty, mw);
        };
        ctx.shadowColor = isObsv ? "rgba(10,11,14,0.92)" : "rgba(5,7,13,0.96)";
        ctx.shadowBlur = isObsv ? 4 : (isFocus ? 8 : 6);
        ctx.shadowOffsetY = 1;

        if (isFocus) {
          const lineHalf = min(textW * 0.52, 68 * sc);
          ctx.fillStyle = rgbaStr(ivory, 0.98);
          drawDarkText(it.text, it.sx, cyMid, textW + 4);
          ctx.shadowBlur = isObsv ? 2 : 4;
          ctx.beginPath();
          ctx.moveTo(it.sx - lineHalf, cyMid + fontSize * 0.68);
          ctx.lineTo(it.sx + lineHalf, cyMid + fontSize * 0.68);
          ctx.strokeStyle = rgbaStr(gold, isObsv ? 0.68 : 0.72);
          ctx.lineWidth = 1.0;
          ctx.stroke();
        } else if (isNbr) {
          ctx.fillStyle = rgbaStr(mixRgb(col, ivory, 0.68), 0.94);
          drawDarkText(it.text, it.sx, cyMid, textW + 4);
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
          drawDarkText(it.text, it.sx + 4 * sc, cyMid, textW + 4);
        } else {
          const dotX = it.sx - textW * 0.5 - 5 * sc;
          if (isHub) {
            ctx.beginPath();
            ctx.arc(dotX, cyMid, 1.9 * sc, 0, PI * 2);
            ctx.fillStyle = rgbaStr(col, 0.88);
            ctx.fill();
          }
          ctx.fillStyle = rgbaStr(mixRgb(col, ivory, 0.74), 0.90);
          drawDarkText(it.text, it.sx + (isHub ? 3 * sc : 0), cyMid, textW + 4);
        }
      }
      ctx.restore();
    }

    if ("letterSpacing" in ctx) ctx.letterSpacing = "0px";
    drawOffscreenFocusArrow(ctx, S, tokens);
    ctx.restore();
  }

  function update(S, nowMs, dt, proj, palRgb255, nodeRgb255, hudCanvas, fallbackDomWriter, opts) {
    // 1. Freeze layout when camera is settled (0.0px idle label jitter!):
    // ONLY re-run runLayoutPass when layoutDirty or camera/state delta exceeds hysteresis threshold.
    const phase0 = (S.clPhases && S.clPhases.length) ? S.clPhases[0] : 0;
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
        + abs(phase0 - lastCam.phase0) * 180;
    const stateChanged = !lastCam
      || S.w !== lastCam.w || S.h !== lastCam.h
      || S.mode !== lastCam.mode
      || S.sel !== lastCam.sel
      || S.hovId !== lastCam.hovId
      || S.hCl !== lastCam.hCl;
    const cameraMoved = stateChanged || camDelta > 0.35;
    if (layoutDirty || (cameraMoved && nowMs - lastLayoutMs >= 96)) {
      lastLayoutMs = nowMs;
      layoutDirty = false;
      lastCam = {
        yaw: S.yaw || 0,
        pitch: S.pitch || 0,
        dist: S.dist || 0,
        tx: tx0,
        ty: ty0,
        tz: tz0,
        w: S.w,
        h: S.h,
        mode: S.mode,
        sel: S.sel,
        hovId: S.hovId,
        hCl: S.hCl,
        phase0,
      };
      runLayoutPass(S, proj, palRgb255, nodeRgb255, opts);
    }

    // 2. EVERY FRAME (60/120fps) subpixel camera projection + exponential time-damped offset tracking!
    const damp = S.redM ? 1 : (1 - exp(-max(dt, 0.001) * 14));
    const rawVisible = [];
    let settling = false;
    const frames = S.clFrames || [];
    const phases = S.clPhases || null;

    for (const [id, sl] of slots.entries()) {
      let anchorSx;
      let anchorSy;
      let pDepth;
      if (sl.fixedScreen) {
        anchorSx = S.w * 0.5;
        anchorSy = S.w < 768 ? 72 : 76;
        pDepth = 0.1;
      } else {
        let wx = sl.wx, wy = sl.wy, wz = sl.wz;
        if (sl.clSlot >= 0 && sl.clSlot < frames.length && phases && abs(phases[sl.clSlot]) > 1e-5) {
          const rp = rotPt(wx, wy, wz, frames[sl.clSlot], phases[sl.clSlot]);
          wx = rp[0]; wy = rp[1]; wz = rp[2];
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
      const sx = clamp(anchorSx + sl.ox, hw + 10, max(hw + 10, S.w - hw - 10));
      const sy = clamp(anchorSy + sl.oy, 58 + sl.hb, max(58 + sl.hb, S.h - 54));
      const relD = pDepth / max(0.85, S.dist);
      const dofScale = sl.kind === "focus" || sl.tier === "breadcrumb" ? 1.04 : clamp(1.12 - relD * 0.18, 0.82, 1.06);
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
    const liveCap = S.w < 768 ? 6 : 32;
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

    const hctx = hudCanvas && typeof hudCanvas.getContext === "function" ? hudCanvas.getContext("2d") : null;
    if (hctx) {
      drawHudCanvas(hctx, S.w, S.h, S.dpr, S, visible);
    } else if (typeof fallbackDomWriter === "function") {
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

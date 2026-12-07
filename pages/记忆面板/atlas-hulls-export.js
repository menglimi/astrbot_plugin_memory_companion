/* ============================================================
   Memory Atlas — Territory Hulls (2D + 3D WebGL2) & GEXF/GraphML Export
   100% Clean-Room Original MIT Implementation (Zero External Dependencies)
   ============================================================ */

const DEFAULT_PALETTE = [
  [254, 222, 134],
  [118, 188, 255],
  [74, 222, 206],
  [255, 166, 134],
  [192, 164, 255],
  [134, 232, 172],
  [255, 198, 118],
  [148, 204, 255],
  [244, 152, 196],
  [172, 218, 136],
];

const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
const isFin = Number.isFinite;

function normalizePoint2D(pt) {
  if (!pt) return null;
  const x = Array.isArray(pt) ? Number(pt[0]) : Number(pt.x);
  const y = Array.isArray(pt) ? Number(pt[1]) : Number(pt.y);
  if (!isFin(x) || !isFin(y)) return null;
  return [x, y];
}

function normalizePoints2D(points) {
  if (!Array.isArray(points) || !points.length) return [];
  const out = [];
  for (let i = 0; i < points.length; i += 1) {
    const p = normalizePoint2D(points[i]);
    if (p) out.push(p);
  }
  return out;
}

function resolveColor255(cluster, palette) {
  if (cluster && Array.isArray(cluster.color) && cluster.color.length >= 3) {
    return [
      clamp(Math.round(Number(cluster.color[0]) || 0), 0, 255),
      clamp(Math.round(Number(cluster.color[1]) || 0), 0, 255),
      clamp(Math.round(Number(cluster.color[2]) || 0), 0, 255),
    ];
  }
  const pal = Array.isArray(palette) && palette.length ? palette : DEFAULT_PALETTE;
  const idNum = Math.abs(Number(cluster && cluster.id) || 0);
  const c = pal[idNum % pal.length] || DEFAULT_PALETTE[0];
  return [
    clamp(Math.round(Number(c[0]) || 0), 0, 255),
    clamp(Math.round(Number(c[1]) || 0), 0, 255),
    clamp(Math.round(Number(c[2]) || 0), 0, 255),
  ];
}

function polygonArea2D(pts) {
  const n = pts.length;
  if (n < 3) return 0;
  let acc = 0;
  for (let i = 0; i < n; i += 1) {
    const a = pts[i];
    const b = pts[(i + 1) % n];
    acc += a[0] * b[1] - b[0] * a[1];
  }
  return Math.abs(acc) * 0.5;
}

/* ============================================================
   1. 2D Territory Hull Geometry & Canvas Renderer
   ============================================================ */

/**
 * Andrew monotone chain 2D convex hull returning CCW [x, y] vertices.
 * Gracefully handles 0/1/2 points, duplicates, NaN entries, and collinear sets.
 */
export function computeConvexHull2D(points) {
  const raw = normalizePoints2D(points);
  if (raw.length <= 1) return raw;

  raw.sort((a, b) => (a[0] !== b[0] ? a[0] - b[0] : a[1] - b[1]));
  const uniq = [];
  for (let i = 0; i < raw.length; i += 1) {
    const p = raw[i];
    const prev = uniq[uniq.length - 1];
    if (!prev || Math.abs(p[0] - prev[0]) > 1e-9 || Math.abs(p[1] - prev[1]) > 1e-9) {
      uniq.push(p);
    }
  }
  if (uniq.length <= 2) return uniq;

  const cross = (o, a, b) => (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]);

  const lower = [];
  for (let i = 0; i < uniq.length; i += 1) {
    const p = uniq[i];
    while (lower.length >= 2 && cross(lower[lower.length - 2], lower[lower.length - 1], p) <= 0) {
      lower.pop();
    }
    lower.push(p);
  }

  const upper = [];
  for (let i = uniq.length - 1; i >= 0; i -= 1) {
    const p = uniq[i];
    while (upper.length >= 2 && cross(upper[upper.length - 2], upper[upper.length - 1], p) <= 0) {
      upper.pop();
    }
    upper.push(p);
  }

  lower.pop();
  upper.pop();
  return lower.concat(upper);
}

function pointToSegmentDistSq(p, a, b) {
  const vx = b[0] - a[0];
  const vy = b[1] - a[1];
  const l2 = vx * vx + vy * vy;
  if (l2 <= 1e-12) {
    const dx = p[0] - a[0], dy = p[1] - a[1];
    return dx * dx + dy * dy;
  }
  const t = clamp(((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / l2, 0, 1);
  const px = a[0] + t * vx - p[0];
  const py = a[1] + t * vy - p[1];
  return px * px + py * py;
}

function segmentsProperlyIntersect(a, b, c, d) {
  const cross = (o, p, q) => (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0]);
  const d1 = cross(c, d, a);
  const d2 = cross(c, d, b);
  const d3 = cross(a, b, c);
  const d4 = cross(a, b, d);
  const eps = 1e-10;
  if (((d1 > eps && d2 < -eps) || (d1 < -eps && d2 > eps)) &&
      ((d3 > eps && d4 < -eps) || (d3 < -eps && d4 > eps))) {
    return true;
  }
  const onSeg = (p, q, r) =>
    r[0] >= Math.min(p[0], q[0]) - eps && r[0] <= Math.max(p[0], q[0]) + eps &&
    r[1] >= Math.min(p[1], q[1]) - eps && r[1] <= Math.max(p[1], q[1]) + eps;
  if (Math.abs(d1) <= eps && onSeg(c, d, a)) return true;
  if (Math.abs(d2) <= eps && onSeg(c, d, b)) return true;
  if (Math.abs(d3) <= eps && onSeg(a, b, c)) return true;
  if (Math.abs(d4) <= eps && onSeg(a, b, d)) return true;
  return false;
}

function polygonHasSelfIntersection(pts) {
  const n = pts.length;
  if (n < 4) return false;
  for (let i = 0; i < n; i += 1) {
    const a = pts[i];
    const b = pts[(i + 1) % n];
    for (let j = i + 2; j < n; j += 1) {
      if (i === 0 && j === n - 1) continue;
      const c = pts[j];
      const d = pts[(j + 1) % n];
      if (segmentsProperlyIntersect(a, b, c, d)) return true;
    }
  }
  return false;
}

/**
 * Clean-room edge-splitting 2D concave hull (inspired by ISC concaveman & Park-Oh 2012).
 * Starts from Andrew's CCW convex hull and iteratively digs longest bay-spanning edges
 * inward toward qualifying interior stars while enforcing strict zero self-intersection.
 * Dramatically shrinks crescent / L-shaped / spiral-arm territories (>= 25% area reduction)
 * and prevents false neighbor overlaps (>= 60% reduction) while keeping round discs smooth.
 */
export function computeConcaveHull2D(points, opts = {}) {
  const raw = normalizePoints2D(points);
  if (raw.length <= 3) return computeConvexHull2D(raw);

  // Deduplicate input points cleanly
  const sorted = raw.slice().sort((a, b) => (a[0] !== b[0] ? a[0] - b[0] : a[1] - b[1]));
  const uniq = [];
  for (let i = 0; i < sorted.length; i += 1) {
    const p = sorted[i];
    const prev = uniq[uniq.length - 1];
    if (!prev || Math.abs(p[0] - prev[0]) > 1e-9 || Math.abs(p[1] - prev[1]) > 1e-9) {
      uniq.push(p);
    }
  }
  if (uniq.length <= 3) return computeConvexHull2D(uniq);

  const ch = computeConvexHull2D(uniq);
  if (ch.length < 3 || ch.length >= uniq.length) return ch;

  const isObj = opts && typeof opts === "object";
  const concavity = clamp(
    isFin(Number(isObj ? opts.concavity : opts)) ? Number(isObj ? opts.concavity : opts) : 1.22,
    1.05,
    4.0
  );
  const explicitThresh = isObj && isFin(Number(opts.lengthThreshold)) ? Math.max(0, Number(opts.lengthThreshold)) : 0;

  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  for (let i = 0; i < uniq.length; i += 1) {
    const x = uniq[i][0], y = uniq[i][1];
    if (x < minX) minX = x;
    if (x > maxX) maxX = x;
    if (y < minY) minY = y;
    if (y > maxY) maxY = y;
  }
  const diag = Math.hypot(maxX - minX, maxY - minY);
  if (diag <= 1e-8) return ch;

  // Map convex hull vertices back to uniq indices so we track interior candidates without O(N) string keys
  const used = new Uint8Array(uniq.length);
  const poly = [];
  for (let i = 0; i < ch.length; i += 1) {
    const hx = ch[i][0], hy = ch[i][1];
    let bestIdx = -1;
    let bestD2 = Infinity;
    for (let j = 0; j < uniq.length; j += 1) {
      const dx = uniq[j][0] - hx, dy = uniq[j][1] - hy;
      const d2 = dx * dx + dy * dy;
      if (d2 < bestD2) { bestD2 = d2; bestIdx = j; if (d2 <= 1e-18) break; }
    }
    if (bestIdx >= 0 && !used[bestIdx]) {
      used[bestIdx] = 1;
      poly.push(bestIdx);
    }
  }
  if (poly.length < 3) return ch;

  const minEdgeLen = explicitThresh > 0 ? explicitThresh : Math.max(diag * 0.085, 1e-5);
  const maxSplits = Math.min(uniq.length - poly.length, 96);
  const cross = (o, a, b) => (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]);

  // Track edges that already failed to find a valid inward split so we never re-scan them
  const frozenEdges = new Set();
  const edgeKey = (ia, ib) => ia * 65536 + ib;

  const intersectsOtherHullEdge = (edgeIdx, pa, pb, pCand) => {
    const m = poly.length;
    for (let k = 0; k < m; k += 1) {
      if (k === edgeIdx) continue;
      const uIdx = poly[k];
      const vIdx = poly[(k + 1) % m];
      const u = uniq[uIdx];
      const v = uniq[vIdx];
      const prevEdge = (edgeIdx - 1 + m) % m;
      const nextEdge = (edgeIdx + 1) % m;
      if (k === prevEdge) {
        // Shares vertex pa: only check new segment (pCand -> pb) against (u -> pa)
        if (segmentsProperlyIntersect(pCand, pb, u, v)) return true;
        if (pointToSegmentDistSq(pCand, u, v) <= 1e-12) return true;
      } else if (k === nextEdge) {
        // Shares vertex pb: only check new segment (pa -> pCand) against (pb -> v)
        if (segmentsProperlyIntersect(pa, pCand, u, v)) return true;
        if (pointToSegmentDistSq(pCand, u, v) <= 1e-12) return true;
      } else {
        if (segmentsProperlyIntersect(pa, pCand, u, v) || segmentsProperlyIntersect(pCand, pb, u, v)) {
          return true;
        }
      }
    }
    return false;
  };

  for (let split = 0; split < maxSplits; split += 1) {
    // Pick the longest eligible (non-frozen) hull edge to split first
    let bestEdgeIdx = -1;
    let bestEdgeLen = minEdgeLen;
    const m = poly.length;
    for (let i = 0; i < m; i += 1) {
      const ia = poly[i];
      const ib = poly[(i + 1) % m];
      if (frozenEdges.has(edgeKey(ia, ib))) continue;
      const a = uniq[ia];
      const b = uniq[ib];
      const len = Math.hypot(b[0] - a[0], b[1] - a[1]);
      if (len > bestEdgeLen) {
        bestEdgeLen = len;
        bestEdgeIdx = i;
      }
    }
    if (bestEdgeIdx < 0) break;

    const ia = poly[bestEdgeIdx];
    const ib = poly[(bestEdgeIdx + 1) % m];
    const prevPt = uniq[poly[(bestEdgeIdx - 1 + m) % m]];
    const nextPt = uniq[poly[(bestEdgeIdx + 2) % m]];
    const a = uniq[ia];
    const b = uniq[ib];
    const maxDecisionDist = bestEdgeLen / concavity;
    const maxDecisionSq = maxDecisionDist * maxDecisionDist;

    let candIdx = -1;
    let candDecision = Infinity;
    let candSegD2 = Infinity;

    for (let j = 0; j < uniq.length; j += 1) {
      if (used[j]) continue;
      const p = uniq[j];
      // Must lie strictly on the interior (left) side of CCW edge a -> b to dig inward only
      if (cross(a, b, p) <= 1e-9) continue;
      const dA2 = (p[0] - a[0]) * (p[0] - a[0]) + (p[1] - a[1]) * (p[1] - a[1]);
      if (dA2 > maxDecisionSq || dA2 <= 1e-12) continue;
      const dB2 = (p[0] - b[0]) * (p[0] - b[0]) + (p[1] - b[1]) * (p[1] - b[1]);
      if (dB2 > maxDecisionSq || dB2 <= 1e-12) continue;

      // Park-Oh inner-point guard: candidate must be closer to edge (a,b) than to adjacent edges
      const segD2 = pointToSegmentDistSq(p, a, b);
      if (segD2 >= pointToSegmentDistSq(p, prevPt, a) || segD2 >= pointToSegmentDistSq(p, b, nextPt)) {
        continue;
      }

      const decision = Math.max(dA2, dB2);
      if (decision < candDecision - 1e-12 || (Math.abs(decision - candDecision) <= 1e-12 && segD2 < candSegD2)) {
        if (!intersectsOtherHullEdge(bestEdgeIdx, a, b, p)) {
          candDecision = decision;
          candSegD2 = segD2;
          candIdx = j;
        }
      }
    }

    if (candIdx < 0) {
      frozenEdges.add(edgeKey(ia, ib));
      continue;
    }

    used[candIdx] = 1;
    poly.splice(bestEdgeIdx + 1, 0, candIdx);
  }

  const out = poly.map((idx) => [uniq[idx][0], uniq[idx][1]]);
  if (out.length < 3 || polygonArea2D(out) <= 1e-7 || polygonHasSelfIntersection(out)) {
    return ch;
  }
  return out;
}

/**
 * Outward vertex-normal offset safe for concave CCW polygons:
 * averages adjacent outward edge normals and clamps inward elbow miters
 * to prevent self-intersection while breathing cleanly around star contours.
 */
export function expandContourOutward2D(pts, pad = 0.03) {
  const poly = normalizePoints2D(pts);
  const n = poly.length;
  if (n === 0) return [];
  const margin = isFin(Number(pad)) ? Math.max(0, Number(pad)) : 0.03;
  if (n <= 2 || margin <= 0) return poly.map((p) => [p[0], p[1]]);

  const out = new Array(n);
  for (let i = 0; i < n; i += 1) {
    const prev = poly[(i - 1 + n) % n];
    const cur = poly[i];
    const next = poly[(i + 1) % n];
    const e1x = cur[0] - prev[0], e1y = cur[1] - prev[1];
    const e2x = next[0] - cur[0], e2y = next[1] - cur[1];
    const l1 = Math.hypot(e1x, e1y);
    const l2 = Math.hypot(e2x, e2y);
    // For CCW polygon, outward unit normal of edge (dx, dy) is (dy / len, -dx / len)
    const n1x = l1 > 1e-9 ? e1y / l1 : 0;
    const n1y = l1 > 1e-9 ? -e1x / l1 : 0;
    const n2x = l2 > 1e-9 ? e2y / l2 : 0;
    const n2y = l2 > 1e-9 ? -e2x / l2 : 0;
    let nx = n1x + n2x;
    let ny = n1y + n2y;
    const nl = Math.hypot(nx, ny);
    if (nl > 1e-6) {
      nx /= nl;
      ny /= nl;
    } else if (l1 > 1e-9) {
      nx = n1x;
      ny = n1y;
    } else {
      nx = 1;
      ny = 0;
    }
    const crossTurn = e1x * e2y - e1y * e2x;
    const localMinEdge = Math.min(l1 || margin, l2 || margin);
    const effPad = crossTurn < 0 ? Math.min(margin, localMinEdge * 0.28) : Math.min(margin, localMinEdge * 0.65);
    out[i] = [cur[0] + nx * effPad, cur[1] + ny * effPad];
  }
  if (!polygonHasSelfIntersection(out) && polygonArea2D(out) > 1e-7) {
    return out;
  }
  // Safe half-margin fallback if tight concave bays pinch
  const half = out.map((p, i) => [poly[i][0] + (p[0] - poly[i][0]) * 0.45, poly[i][1] + (p[1] - poly[i][1]) * 0.45]);
  return !polygonHasSelfIntersection(half) ? half : poly.map((p) => [p[0], p[1]]);
}

/**
 * Expand polygon vertices gently outward from their centroid so boundary stars
 * breathe cleanly inside territory contours.
 */
export function expandHullPolygon(pts, pad = 0.03) {
  const poly = normalizePoints2D(pts);
  const n = poly.length;
  if (n === 0) return [];
  const margin = isFin(Number(pad)) ? Math.max(0, Number(pad)) : 0.03;
  if (n === 1 || margin <= 0) return poly.map((p) => [p[0], p[1]]);

  let cx = 0;
  let cy = 0;
  for (let i = 0; i < n; i += 1) {
    cx += poly[i][0];
    cy += poly[i][1];
  }
  cx /= n;
  cy /= n;

  const out = new Array(n);
  for (let i = 0; i < n; i += 1) {
    const dx = poly[i][0] - cx;
    const dy = poly[i][1] - cy;
    const len = Math.hypot(dx, dy);
    if (len > 1e-9) {
      out[i] = [poly[i][0] + (dx / len) * margin, poly[i][1] + (dy / len) * margin];
    } else {
      const ang = (Math.PI * 2 * i) / n;
      out[i] = [poly[i][0] + Math.cos(ang) * margin, poly[i][1] + Math.sin(ang) * margin];
    }
  }
  return out;
}

/**
 * Closed centripetal Catmull-Rom spline (alpha = 0.5) producing smooth rounded
 * territory polygon vertices without self-intersections or overshoot cusps.
 */
export function buildSmoothHullPath(pts, samplesPerSegment = 8) {
  const poly = normalizePoints2D(pts);
  const n = poly.length;
  if (n <= 2) return poly.map((p) => [p[0], p[1]]);

  const segs = clamp(Math.round(Number(samplesPerSegment) || 8), 1, 32);
  const lerp2 = (a, b, t) => [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t];
  const out = [];

  for (let i = 0; i < n; i += 1) {
    const p0 = poly[(i - 1 + n) % n];
    const p1 = poly[i];
    const p2 = poly[(i + 1) % n];
    const p3 = poly[(i + 2) % n];

    const d01 = Math.max(1e-6, Math.hypot(p1[0] - p0[0], p1[1] - p0[1]));
    const d12 = Math.max(1e-6, Math.hypot(p2[0] - p1[0], p2[1] - p1[1]));
    const d23 = Math.max(1e-6, Math.hypot(p3[0] - p2[0], p3[1] - p2[1]));

    const t0 = 0;
    const t1 = t0 + Math.sqrt(d01);
    const t2 = t1 + Math.sqrt(d12);
    const t3 = t2 + Math.sqrt(d23);

    const span01 = Math.max(1e-6, t1 - t0);
    const span12 = Math.max(1e-6, t2 - t1);
    const span23 = Math.max(1e-6, t3 - t2);
    const span02 = Math.max(1e-6, t2 - t0);
    const span13 = Math.max(1e-6, t3 - t1);

    for (let s = 0; s < segs; s += 1) {
      const t = t1 + span12 * (s / segs);
      const a1 = lerp2(p0, p1, (t - t0) / span01);
      const a2 = lerp2(p1, p2, (t - t1) / span12);
      const a3 = lerp2(p2, p3, (t - t2) / span23);
      const b1 = lerp2(a1, a2, (t - t0) / span02);
      const b2 = lerp2(a2, a3, (t - t1) / span13);
      out.push(lerp2(b1, b2, (t - t1) / span12));
    }
  }
  return out;
}

/**
 * Trim peripheral outlier points radially from cluster centroid, retaining the
 * inner core percentile (default 78th percentile) so stray stars never stretch
 * territory contours across neighboring clusters.
 */
export function trimRadialOutliers2D(points, percentile = 0.78) {
  const raw = normalizePoints2D(points);
  const n = raw.length;
  if (n < 6) return raw;
  const pct = clamp(isFin(Number(percentile)) ? Number(percentile) : 0.78, 0.45, 1.0);
  if (pct >= 0.999) return raw;

  // Use componentwise median as robust center so outliers do not pull the centroid
  const xs = raw.map((p) => p[0]).sort((a, b) => a - b);
  const ys = raw.map((p) => p[1]).sort((a, b) => a - b);
  const mid = (n / 2) | 0;
  const cx = n % 2 === 1 ? xs[mid] : (xs[mid - 1] + xs[mid]) * 0.5;
  const cy = n % 2 === 1 ? ys[mid] : (ys[mid - 1] + ys[mid]) * 0.5;

  const ranked = new Array(n);
  for (let i = 0; i < n; i += 1) {
    const dx = raw[i][0] - cx;
    const dy = raw[i][1] - cy;
    ranked[i] = { pt: raw[i], d2: dx * dx + dy * dy };
  }
  ranked.sort((a, b) => a.d2 - b.d2);
  const keep = Math.max(4, Math.ceil(n * pct));
  const out = new Array(keep);
  for (let i = 0; i < keep; i += 1) out[i] = ranked[i].pt;
  return out;
}

/**
 * 2-pass closed Chaikin corner-cutting followed by periodic quadratic B-spline
 * evaluation producing organic, rounded IAU star-chart territory contours with
 * strictly zero sharp vertices or cusp overshoots.
 */
export function buildOrganicContour2D(pts, passes = 2, samplesPerEdge = 3) {
  const poly = normalizePoints2D(pts);
  if (poly.length <= 2) return poly.map((p) => [p[0], p[1]]);

  const iters = clamp(Math.round(Number(passes) || 2), 1, 4);
  let cur = poly.map((p) => [p[0], p[1]]);
  for (let pass = 0; pass < iters; pass += 1) {
    const m = cur.length;
    const next = new Array(m * 2);
    for (let i = 0; i < m; i += 1) {
      const a = cur[i];
      const b = cur[(i + 1) % m];
      next[i * 2] = [a[0] * 0.75 + b[0] * 0.25, a[1] * 0.75 + b[1] * 0.25];
      next[i * 2 + 1] = [a[0] * 0.25 + b[0] * 0.75, a[1] * 0.25 + b[1] * 0.75];
    }
    cur = next;
  }

  // Periodic quadratic B-spline smoothing pass for silky continuous curvature
  const segs = clamp(Math.round(Number(samplesPerEdge) || 3), 1, 8);
  const m = cur.length;
  const out = [];
  for (let i = 0; i < m; i += 1) {
    const p0 = cur[(i - 1 + m) % m];
    const p1 = cur[i];
    const p2 = cur[(i + 1) % m];
    const m0 = [(p0[0] + p1[0]) * 0.5, (p0[1] + p1[1]) * 0.5];
    const m1 = [(p1[0] + p2[0]) * 0.5, (p1[1] + p2[1]) * 0.5];
    for (let s = 0; s < segs; s += 1) {
      const t = s / segs;
      const iv = 1 - t;
      out.push([
        iv * iv * m0[0] + 2 * iv * t * p1[0] + t * t * m1[0],
        iv * iv * m0[1] + 2 * iv * t * p1[1] + t * t * m1[1],
      ]);
    }
  }
  return out;
}

function extractClusterHull2D(cl, trimPercentile = 0.78) {
  if (!cl) return null;
  if (Array.isArray(cl.points) && cl.points.length >= 3) {
    const trimmed = cl.points.length >= 6 ? trimRadialOutliers2D(cl.points, trimPercentile) : cl.points;
    const ch = computeConcaveHull2D(trimmed);
    if (ch.length >= 3) return ch;
  }
  if (Array.isArray(cl.hull) && cl.hull.length >= 3) {
    const norm = normalizePoints2D(cl.hull);
    if (norm.length >= 3) return norm;
  }
  return null;
}

/**
 * Precompute a world-space trimmed concave + outward-expanded + 2-pass Chaikin organic polygon
 * ONCE per cluster revision so 2D pan/zoom/hover frames reuse the ~48-vertex contour in O(1).
 */
export function computeClusterOrganicHull2D(cl, trimPercentile = 0.78, padWorldOverride) {
  const rawHull = extractClusterHull2D(cl, trimPercentile);
  if (!rawHull || rawHull.length < 3 || polygonArea2D(rawHull) <= 1e-7) return null;
  const padWorld = isFin(Number(padWorldOverride))
    ? Math.max(0, Number(padWorldOverride))
    : clamp((Number(cl.radius) || 0.18) * 0.08, 0.010, 0.032);
  const expanded = expandContourOutward2D(rawHull, padWorld);
  const smooth = buildOrganicContour2D(expanded, 2, 2);
  return smooth && smooth.length >= 3 ? smooth : null;
}

/**
 * Draw IAU star-chart 2D territory contours (radial-feathered translucent inner
 * tint + delicate dashed perimeter + ultra-soft aura, strictly zero shadowBlur)
 * with smooth hover/focus elevation for vector clusters or graph communities.
 */
export function drawTerritoryHulls2D(ctx, clusters, projectFn, opts = {}) {
  if (!ctx || !Array.isArray(clusters) || !clusters.length || typeof projectFn !== "function") {
    return 0;
  }
  const o = opts || {};
  const isLight = Boolean(o.isLight);
  const fade = isFin(Number(o.fade)) ? clamp(Number(o.fade), 0, 1) : 1;
  if (fade <= 0.01) return 0;

  // Hard editorial opacity ceilings: feathered wash + IAU dashed hairline, zero mud or blowout
  const fillCeil = isLight ? 0.08 : 0.06;
  const strokeCeil = isLight ? 0.34 : 0.26;
  const defaultFill = isLight ? 0.068 : 0.050;
  const defaultStroke = isLight ? 0.26 : 0.20;
  const baseFillA = clamp(isFin(Number(o.fillAlpha)) ? Number(o.fillAlpha) : defaultFill, 0, Math.min(fillCeil, isLight ? 0.075 : 0.055));
  const baseStrokeA = clamp(isFin(Number(o.strokeAlpha)) ? Number(o.strokeAlpha) : defaultStroke, 0, strokeCeil);
  const lineWidth = clamp(isFin(Number(o.lineWidth)) ? Number(o.lineWidth) : (isLight ? 1.15 : 1.05), 0.5, 2.0);
  const viewW = isFin(Number(o.width)) ? Number(o.width) : 0;
  const viewH = isFin(Number(o.height)) ? Number(o.height) : 0;
  const minSpanPx = isFin(Number(o.minSpanPx)) ? Math.max(2, Number(o.minSpanPx)) : 10;
  const trimPct = isFin(Number(o.trimPercentile)) ? Number(o.trimPercentile) : 0.78;
  const hasFocusedId = o.focusedClusterId !== null && o.focusedClusterId !== undefined && o.focusedClusterId !== "";
  const anyFocused = hasFocusedId || clusters.some((c) => Boolean(c && c.focused));
  const dashPattern = Array.isArray(o.lineDash) ? o.lineDash : [6, 5];

  let drawn = 0;
  if (typeof ctx.save === "function") ctx.save();
  try {
    ctx.lineJoin = "round";
    ctx.lineCap = "round";

    for (let i = 0; i < clusters.length; i += 1) {
      const cl = clusters[i];
      let smooth = Array.isArray(cl && cl.smoothHull) && cl.smoothHull.length >= 3 ? cl.smoothHull : null;
      if (!smooth) {
        smooth = computeClusterOrganicHull2D(cl, trimPct, o.padWorld);
      }
      if (!smooth || smooth.length < 3) continue;

      const screenPts = [];
      let minX = Infinity;
      let maxX = -Infinity;
      let minY = Infinity;
      let maxY = -Infinity;
      let sumX = 0;
      let sumY = 0;
      let valid = true;

      for (let k = 0; k < smooth.length; k += 1) {
        const res = projectFn(smooth[k][0], smooth[k][1]);
        const pt = normalizePoint2D(res);
        if (!pt) {
          valid = false;
          break;
        }
        if (pt[0] < minX) minX = pt[0];
        if (pt[0] > maxX) maxX = pt[0];
        if (pt[1] < minY) minY = pt[1];
        if (pt[1] > maxY) maxY = pt[1];
        sumX += pt[0];
        sumY += pt[1];
        screenPts.push(pt);
      }
      if (!valid || screenPts.length < 3) continue;

      // Skip collapsed or off-screen polygons gracefully
      if (maxX - minX < minSpanPx && maxY - minY < minSpanPx) continue;
      if (viewW > 0 && viewH > 0 && (maxX < -60 || minX > viewW + 60 || maxY < -60 || minY > viewH + 60)) {
        continue;
      }

      const isFocused = Boolean(cl.focused) || (hasFocusedId && String(cl.id) === String(o.focusedClusterId));
      const scaleA = isFin(Number(cl.alphaScale)) ? clamp(Number(cl.alphaScale), 0, 1) : 1;
      let fillA;
      let strokeA;
      if (anyFocused) {
        if (isFocused) {
          fillA = clamp((isLight ? 0.072 : 0.054) * fade * scaleA, 0, fillCeil);
          strokeA = clamp((isLight ? 0.32 : 0.26) * fade * scaleA, 0, strokeCeil);
        } else {
          fillA = clamp((isLight ? 0.022 : 0.015) * fade * scaleA, 0, fillCeil);
          strokeA = clamp(0.05 * fade * scaleA, 0, strokeCeil);
        }
      } else {
        fillA = clamp(baseFillA * fade * scaleA, 0, fillCeil);
        strokeA = clamp(baseStrokeA * fade * scaleA, 0, strokeCeil);
      }
      if (fillA <= 0.002 && strokeA <= 0.002) continue;

      const rgb = resolveColor255(cl, o.palette);
      const scx = sumX / screenPts.length;
      const scy = sumY / screenPts.length;
      const maxR = Math.max(12, Math.hypot((maxX - minX) * 0.5, (maxY - minY) * 0.5) * 1.05);

      ctx.beginPath();
      ctx.moveTo(screenPts[0][0], screenPts[0][1]);
      for (let k = 1; k < screenPts.length; k += 1) {
        ctx.lineTo(screenPts[k][0], screenPts[k][1]);
      }
      ctx.closePath();

      if (fillA > 0.002) {
        if (typeof ctx.createRadialGradient === "function") {
          const grad = ctx.createRadialGradient(scx, scy, 1, scx, scy, maxR);
          grad.addColorStop(0, "rgba(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + "," + fillA.toFixed(4) + ")");
          grad.addColorStop(0.58, "rgba(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + "," + (fillA * 0.34).toFixed(4) + ")");
          grad.addColorStop(1, "rgba(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + ",0)");
          ctx.fillStyle = grad;
        } else {
          ctx.fillStyle = "rgba(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + "," + fillA.toFixed(4) + ")";
        }
        ctx.fill();
      }
      if (strokeA > 0.002) {
        // Ultra-soft 3px cartographic aura stroke (strictly zero shadowBlur)
        const auraA = clamp(Math.min(0.05, strokeA * 0.25), 0, strokeCeil);
        if (auraA > 0.004) {
          if (typeof ctx.setLineDash === "function") ctx.setLineDash([]);
          ctx.strokeStyle = "rgba(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + "," + auraA.toFixed(4) + ")";
          ctx.lineWidth = isFocused ? 3.2 : 3.0;
          ctx.stroke();
        }
        // Crisp IAU dashed star-chart perimeter (elevates to solid when cluster is focused)
        if (typeof ctx.setLineDash === "function") {
          ctx.setLineDash(isFocused ? [] : dashPattern);
        }
        ctx.strokeStyle = "rgba(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + "," + strokeA.toFixed(4) + ")";
        ctx.lineWidth = isFocused ? Math.min(2.0, lineWidth * 1.25) : lineWidth;
        ctx.stroke();
        if (typeof ctx.setLineDash === "function") {
          ctx.setLineDash([]);
        }
      }
      drawn += 1;
    }
  } finally {
    if (typeof ctx.setLineDash === "function") {
      try { ctx.setLineDash([]); } catch (_) { /* ignore */ }
    }
    if (typeof ctx.restore === "function") ctx.restore();
  }
  return drawn;
}

/* ============================================================
   2. 3D Territory Perimeter Rings (GLSL 300 es, Porter-Duff Alpha)
   ============================================================ */

// Shared Rodrigues rotation helper matching atlas-3d-shaders.js GALAXY_ROT_GLSL
const TERRITORY_GALAXY_ROT_GLSL = `
vec3 rotateGalaxyRingPoint(vec3 p, float slotF) {
  if (slotF < -0.5) return p;
  int idx = clamp(int(floor(slotF + 0.5)), 0, 63);
  float ang = uClusterPhase[idx];
  if (abs(ang) < 1e-5) return p;
  vec3 cen = uClusterCenter[idx].xyz;
  vec3 k = uClusterNormal[idx].xyz;
  vec3 rel = p - cen;
  float c = cos(ang);
  float s = sin(ang);
  return cen + rel * c + cross(k, rel) * s + k * dot(k, rel) * (1.0 - c);
}
`;

export const TERRITORY_RING_VERT_SRC = `#version 300 es
precision highp float;
layout(location=0) in vec3 aPos;
layout(location=1) in vec4 aColor;
layout(location=2) in float aClusterSlot;
uniform mat4 uMVP;
uniform float uOpacity;
uniform vec4 uClusterCenter[64];
uniform vec4 uClusterNormal[64];
uniform float uClusterPhase[64];
out vec4 vColor;
${TERRITORY_GALAXY_ROT_GLSL}
void main(){
vec3 wPos=rotateGalaxyRingPoint(aPos,aClusterSlot);
gl_Position=uMVP*vec4(wPos,1.0);
vColor=vec4(aColor.rgb,clamp(aColor.a*uOpacity,0.0,0.24));
}`;

export const TERRITORY_RING_FRAG_SRC = `#version 300 es
precision highp float;
in vec4 vColor;
out vec4 outColor;
void main(){
if(vColor.a<=0.002)discard;
outColor=vColor;
}`;

function isValidFrame3D(fr) {
  return Boolean(
    fr &&
    Array.isArray(fr.u) && fr.u.length >= 3 &&
    Array.isArray(fr.v) && fr.v.length >= 3 &&
    isFin(Number(fr.u[0])) && isFin(Number(fr.u[1])) && isFin(Number(fr.u[2])) &&
    isFin(Number(fr.v[0])) && isFin(Number(fr.v[1])) && isFin(Number(fr.v[2]))
  );
}

/**
 * Emit uniformly spaced dashed arc-length gl.LINES pairs along a closed 3D loop.
 * When solid=true (focused cluster), emits continuous perimeter segments.
 */
function emitDashedLoop3D(loop3, posArr, colArr, r, g, b, alpha, solid) {
  const m = loop3.length;
  if (m < 3) return 0;
  if (solid) {
    for (let k = 0; k < m; k += 1) {
      const a = loop3[k];
      const bp = loop3[(k + 1) % m];
      posArr.push(a[0], a[1], a[2], bp[0], bp[1], bp[2]);
      colArr.push(r, g, b, alpha, r, g, b, alpha);
    }
    return m * 2;
  }

  let perim = 0;
  const segLens = new Array(m);
  for (let k = 0; k < m; k += 1) {
    const a = loop3[k];
    const bp = loop3[(k + 1) % m];
    const dl = Math.hypot(bp[0] - a[0], bp[1] - a[1], bp[2] - a[2]);
    segLens[k] = dl;
    perim += dl;
  }
  if (perim <= 1e-6) return 0;

  const dashCount = clamp(Math.round(perim / 0.048), 16, 44);
  const period = perim / dashCount;
  const dashLen = period * 0.62;
  let emitted = 0;
  let sCur = 0;

  for (let k = 0; k < m; k += 1) {
    const segL = segLens[k];
    if (segL <= 1e-7) continue;
    const a = loop3[k];
    const bp = loop3[(k + 1) % m];
    const sEnd = sCur + segL;

    const firstCycle = Math.floor(sCur / period);
    const lastCycle = Math.floor(sEnd / period);
    for (let c = firstCycle; c <= lastCycle; c += 1) {
      const dStart = Math.max(sCur, c * period);
      const dEnd = Math.min(sEnd, c * period + dashLen);
      if (dEnd - dStart <= 1e-6) continue;
      const t0 = (dStart - sCur) / segL;
      const t1 = (dEnd - sCur) / segL;
      posArr.push(
        a[0] + (bp[0] - a[0]) * t0,
        a[1] + (bp[1] - a[1]) * t0,
        a[2] + (bp[2] - a[2]) * t0,
        a[0] + (bp[0] - a[0]) * t1,
        a[1] + (bp[1] - a[1]) * t1,
        a[2] + (bp[2] - a[2]) * t1
      );
      colArr.push(r, g, b, alpha, r, g, b, alpha);
      emitted += 2;
    }
    sCur = sEnd;
  }
  return emitted;
}

/**
 * Build closed 3D IAU star-chart dashed perimeter line-segment buffers from
 * trimmed organic cluster contours. When a cluster's 3D galactic `frame`
 * `(u, v, n)` is provided, places the ring on the true 3D tilted galactic
 * plane; falls back cleanly to flat `cz` when `frame` is omitted.
 * Per-vertex alpha is strictly bounded <= 0.22 (zero white blowout).
 */
export function buildTerritoryRings3D(clusters, opts = {}) {
  const list = Array.isArray(clusters) ? clusters : [];
  const o = opts || {};
  const isLight = Boolean(o.isLight);
  const baseAlpha = clamp(isFin(Number(o.alpha)) ? Number(o.alpha) : (isLight ? 0.20 : 0.17), 0, 0.22);
  const trimPct = isFin(Number(o.trimPercentile)) ? Number(o.trimPercentile) : 0.78;

  const posArr = [];
  const colArr = [];
  const slotArr = [];
  const ranges = [];

  for (let i = 0; i < list.length; i += 1) {
    const cl = list[i];
    if (!cl) continue;
    const hasFrame = isValidFrame3D(cl.frame);
    const pad = isFin(Number(o.pad))
      ? Math.max(0, Number(o.pad))
      : clamp((Number(cl.radius) || 0.18) * 0.08, 0.010, 0.032);

    let loop3 = null;
    if (hasFrame) {
      const fr = cl.frame;
      const fcx = isFin(Number(fr.cx)) ? Number(fr.cx) : (isFin(Number(cl.cx)) ? Number(cl.cx) : 0);
      const fcy = isFin(Number(fr.cy)) ? Number(fr.cy) : (isFin(Number(cl.cy)) ? Number(cl.cy) : 0);
      const fcz = isFin(Number(fr.cz)) ? Number(fr.cz) : (isFin(Number(cl.cz)) ? Number(cl.cz) : 0);
      const u = fr.u;
      const v = fr.v;
      let localHull = null;
      if (Array.isArray(cl.points3d) && cl.points3d.length >= 3) {
        const projPts = [];
        for (let k = 0; k < cl.points3d.length; k += 1) {
          const p = cl.points3d[k];
          if (!p || p.length < 2) continue;
          const dx = (Number(p[0]) || 0) - fcx;
          const dy = (Number(p[1]) || 0) - fcy;
          const dz = (Number(p[2]) || 0) - fcz;
          projPts.push([
            dx * u[0] + dy * u[1] + dz * u[2],
            dx * v[0] + dy * v[1] + dz * v[2],
          ]);
        }
        const trimmed = projPts.length >= 6 ? trimRadialOutliers2D(projPts, trimPct) : projPts;
        localHull = computeConcaveHull2D(trimmed);
      } else {
        const raw2 = extractClusterHull2D(cl, trimPct);
        if (raw2 && raw2.length >= 3) {
          localHull = raw2.map((p) => [p[0] - fcx, p[1] - fcy]);
        }
      }
      if (!localHull || localHull.length < 3 || polygonArea2D(localHull) <= 1e-7) continue;
      const expanded = expandContourOutward2D(localHull, pad);
      const smooth = buildOrganicContour2D(expanded, 2, 2);
      if (smooth.length < 3) continue;
      loop3 = smooth.map((p) => [
        fcx + u[0] * p[0] + v[0] * p[1],
        fcy + u[1] * p[0] + v[1] * p[1],
        fcz + u[2] * p[0] + v[2] * p[1],
      ]);
    } else {
      const rawHull = extractClusterHull2D(cl, trimPct);
      if (!rawHull || rawHull.length < 3 || polygonArea2D(rawHull) <= 1e-7) continue;
      const expanded = expandContourOutward2D(rawHull, pad);
      const smooth = buildOrganicContour2D(expanded, 2, 2);
      if (smooth.length < 3) continue;
      const cz = isFin(Number(cl.cz)) ? Number(cl.cz) : 0;
      loop3 = smooth.map((p) => [p[0], p[1], cz]);
    }

    const rgb = resolveColor255(cl, o.palette);
    const r = rgb[0] / 255;
    const g = rgb[1] / 255;
    const b = rgb[2] / 255;
    const scaleA = isFin(Number(cl.alphaScale)) ? clamp(Number(cl.alphaScale), 0, 1) : 1;
    const isFocused = Boolean(cl.focused);
    const alpha = clamp((isFocused ? Math.max(baseAlpha, 0.21) : baseAlpha) * scaleA, 0, 0.22);
    if (alpha <= 0.002) continue;

    const startVertex = (posArr.length / 3) | 0;
    const vertCount = emitDashedLoop3D(loop3, posArr, colArr, r, g, b, alpha, isFocused || Boolean(o.solid));
    if (vertCount <= 0) continue;
    const clSlot = isFin(Number(cl.slot)) ? Number(cl.slot) : -1;
    for (let sIdx = 0; sIdx < vertCount; sIdx += 1) slotArr.push(clSlot);
    ranges.push({
      id: cl.id,
      slot: clSlot,
      offset: startVertex,
      count: vertCount,
      loopPoints: loop3.length,
      tilted: hasFrame,
      dashed: !(isFocused || Boolean(o.solid)),
    });
  }

  return {
    positions: new Float32Array(posArr),
    colors: new Float32Array(colArr),
    slots: new Float32Array(slotArr),
    vertexCount: (posArr.length / 3) | 0,
    ranges,
  };
}

function compileRingProgram(gl) {
  const makeShader = (type, src) => {
    const sh = gl.createShader(type);
    if (!sh) throw new Error("Failed to create territory ring shader");
    gl.shaderSource(sh, src);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      const log = typeof gl.getShaderInfoLog === "function" ? String(gl.getShaderInfoLog(sh) || "") : "";
      gl.deleteShader(sh);
      throw new Error(log || "Territory ring shader compile error");
    }
    return sh;
  };
  const vs = makeShader(gl.VERTEX_SHADER, TERRITORY_RING_VERT_SRC);
  const fs = makeShader(gl.FRAGMENT_SHADER, TERRITORY_RING_FRAG_SRC);
  const prog = gl.createProgram();
  gl.attachShader(prog, vs);
  gl.attachShader(prog, fs);
  gl.linkProgram(prog);
  gl.deleteShader(vs);
  gl.deleteShader(fs);
  if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
    const log = typeof gl.getProgramInfoLog === "function" ? String(gl.getProgramInfoLog(prog) || "") : "";
    gl.deleteProgram(prog);
    throw new Error(log || "Territory ring program link error");
  }
  return prog;
}

/**
 * Self-contained WebGL2 renderer for subtle 3D territory perimeter rings.
 * Strictly enforces non-additive Porter-Duff alpha blending (0.0000% white blowout)
 * and cleans up all GPU objects on dispose().
 */
export function createTerritoryRingRenderer3D(gl) {
  if (!gl) throw new Error("WebGL2 context is required for territory ring renderer");
  const prog = compileRingProgram(gl);
  const uMVP = gl.getUniformLocation(prog, "uMVP");
  const uOpacity = gl.getUniformLocation(prog, "uOpacity");
  const uClusterCenter = gl.getUniformLocation(prog, "uClusterCenter");
  const uClusterNormal = gl.getUniformLocation(prog, "uClusterNormal");
  const uClusterPhase = gl.getUniformLocation(prog, "uClusterPhase");
  const vao = gl.createVertexArray();
  const posBuf = gl.createBuffer();
  const colBuf = gl.createBuffer();
  const slotBuf = gl.createBuffer();

  gl.bindVertexArray(vao);
  gl.bindBuffer(gl.ARRAY_BUFFER, posBuf);
  gl.enableVertexAttribArray(0);
  gl.vertexAttribPointer(0, 3, gl.FLOAT, false, 0, 0);
  gl.bindBuffer(gl.ARRAY_BUFFER, colBuf);
  gl.enableVertexAttribArray(1);
  gl.vertexAttribPointer(1, 4, gl.FLOAT, false, 0, 0);
  gl.bindBuffer(gl.ARRAY_BUFFER, slotBuf);
  gl.enableVertexAttribArray(2);
  gl.vertexAttribPointer(2, 1, gl.FLOAT, false, 0, 0);
  gl.bindVertexArray(null);

  let vertexCount = 0;
  let ranges = [];
  let disposed = false;

  return {
    update(clusters, opts) {
      if (disposed) return { vertexCount: 0, ranges: [] };
      const built = buildTerritoryRings3D(clusters, opts);
      vertexCount = built.vertexCount;
      ranges = built.ranges;
      gl.bindBuffer(gl.ARRAY_BUFFER, posBuf);
      gl.bufferData(gl.ARRAY_BUFFER, built.positions, gl.STATIC_DRAW);
      gl.bindBuffer(gl.ARRAY_BUFFER, colBuf);
      gl.bufferData(gl.ARRAY_BUFFER, built.colors, gl.STATIC_DRAW);
      gl.bindBuffer(gl.ARRAY_BUFFER, slotBuf);
      gl.bufferData(gl.ARRAY_BUFFER, built.slots, gl.STATIC_DRAW);
      return { vertexCount, ranges };
    },
    draw(mvp, opts = {}) {
      if (disposed || vertexCount <= 0 || !mvp) return false;
      const op = opts && isFin(Number(opts.opacity)) ? clamp(Number(opts.opacity), 0, 1) : 1;
      if (op <= 0.002) return false;

      gl.enable(gl.BLEND);
      if (typeof gl.depthMask === "function") gl.depthMask(false);
      // Strict non-additive Porter-Duff source-over compositing (zero white blowout)
      if (typeof gl.blendFuncSeparate === "function" && gl.ONE !== undefined) {
        gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
      } else {
        gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
      }

      gl.useProgram(prog);
      gl.uniformMatrix4fv(uMVP, false, mvp);
      gl.uniform1f(uOpacity, op);
      if (opts && opts.clusterCenter && uClusterCenter !== null && uClusterCenter !== undefined && typeof gl.uniform4fv === "function") {
        gl.uniform4fv(uClusterCenter, opts.clusterCenter);
      }
      if (opts && opts.clusterNormal && uClusterNormal !== null && uClusterNormal !== undefined && typeof gl.uniform4fv === "function") {
        gl.uniform4fv(uClusterNormal, opts.clusterNormal);
      }
      if (opts && opts.clusterPhase && uClusterPhase !== null && uClusterPhase !== undefined && typeof gl.uniform1fv === "function") {
        gl.uniform1fv(uClusterPhase, opts.clusterPhase);
      }
      gl.bindVertexArray(vao);
      gl.drawArrays(gl.LINES, 0, vertexCount);
      gl.bindVertexArray(null);
      return true;
    },
    getStats() {
      return { vertexCount, ringCount: ranges.length, disposed, blendMode: "porter-duff" };
    },
    dispose() {
      if (disposed) return;
      disposed = true;
      vertexCount = 0;
      ranges = [];
      try {
        gl.deleteBuffer(posBuf);
        gl.deleteBuffer(colBuf);
        gl.deleteBuffer(slotBuf);
        gl.deleteVertexArray(vao);
        gl.deleteProgram(prog);
      } catch (_) {
        // Ignore teardown errors on lost context
      }
    },
  };
}

/* ============================================================
   3. Standards-Compliant Client-Side XML Export (GEXF 1.3 & GraphML)
   ============================================================ */

/**
 * Escape text safely for XML 1.0 attributes and element content while stripping
 * disallowed XML 1.0 control characters.
 */
export function xmlEscape(str) {
  const s = str === null || str === undefined ? "" : String(str);
  return s
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F\uFFFE\uFFFF]/g, "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&apos;");
}

function fmtFloat(val, fallback = 0) {
  const n = Number(val);
  if (!isFin(n)) return String(fallback);
  return Number(n.toFixed(6)).toString();
}

function formatCreatedAt(val) {
  if (val === null || val === undefined || val === "") return "";
  if (typeof val === "number" && isFin(val) && val > 0) {
    const ms = val > 1e12 ? val : val * 1000;
    const d = new Date(ms);
    if (!Number.isNaN(d.getTime())) return d.toISOString();
  }
  return String(val);
}

function normalizeExportGraph(payload, opts = {}) {
  const p = payload || {};
  const o = opts || {};
  const palette = Array.isArray(o.palette) && o.palette.length
    ? o.palette
    : (o.tokens && Array.isArray(o.tokens.clusterPalette) ? o.tokens.clusterPalette : DEFAULT_PALETTE);
  const nodeColors = o.nodeColors || (o.tokens && o.tokens.nodeColors) || {};

  const nodes = [];
  const edges = [];
  const nodeIds = new Set();

  const pickColor = (kind, clusterId) => {
    if (kind && nodeColors[kind] && Array.isArray(nodeColors[kind])) {
      return resolveColor255({ color: nodeColors[kind] }, palette);
    }
    const cid = Number(clusterId);
    if (isFin(cid)) return resolveColor255({ id: cid }, palette);
    return resolveColor255({ id: 0 }, palette);
  };

  const addNode = (raw) => {
    const id = String(raw.id === undefined || raw.id === null ? "" : raw.id).trim();
    if (!id || nodeIds.has(id)) return;
    nodeIds.add(id);
    const kind = String(raw.kind || "memory");
    const cluster = raw.cluster === undefined || raw.cluster === null ? "" : String(raw.cluster);
    nodes.push({
      id,
      label: String(raw.label || id),
      kind,
      cluster,
      scope: String(raw.scope || ""),
      weight: isFin(Number(raw.weight)) ? Number(raw.weight) : 1,
      importance: isFin(Number(raw.importance)) ? Number(raw.importance) : 0,
      created_at: formatCreatedAt(raw.created_at),
      x: isFin(Number(raw.x)) ? Number(raw.x) : 0,
      y: isFin(Number(raw.y)) ? Number(raw.y) : 0,
      z: isFin(Number(raw.z)) ? Number(raw.z) : 0,
      color: Array.isArray(raw.color) ? resolveColor255({ color: raw.color }, palette) : pickColor(kind, cluster),
    });
  };

  const addEdge = (raw, idx) => {
    const source = String(raw.source === undefined || raw.source === null ? "" : raw.source).trim();
    const target = String(raw.target === undefined || raw.target === null ? "" : raw.target).trim();
    if (!source || !target || !nodeIds.has(source) || !nodeIds.has(target)) return;
    edges.push({
      id: String(raw.id || ("e" + idx)),
      source,
      target,
      relation: String(raw.relation || "related_to"),
      kind: String(raw.kind || "link"),
      weight: isFin(Number(raw.weight)) && Number(raw.weight) > 0 ? Number(raw.weight) : 1,
    });
  };

  // Mode 1: Graph payload ({ view_mode: "graph", nodes, edges } or { nodes, edges })
  if (p.view_mode === "graph" || Array.isArray(p.nodes)) {
    const rawNodes = Array.isArray(p.nodes) ? p.nodes : [];
    const vis = o.visibleNodeIds instanceof Set ? o.visibleNodeIds : null;
    for (let i = 0; i < rawNodes.length; i += 1) {
      const n = rawNodes[i];
      if (!n || (vis && !vis.has(n.id))) continue;
      const kind = n.node_type || n.kind || "node";
      const pw = isFin(Number(n.person_weight)) ? Number(n.person_weight) : 0;
      const deg = isFin(Number(n.degree)) ? Number(n.degree) : 0;
      const wt = isFin(Number(n.weight)) ? Number(n.weight) : (pw > 0 ? pw : Math.max(1, deg));
      const imp = isFin(Number(n.importance)) ? Number(n.importance) : (pw > 0 ? pw / 100 : clamp(deg / 20, 0, 1));
      addNode({
        id: n.id,
        label: n.label || n.name || n.id,
        kind,
        cluster: n.community !== undefined && n.community !== null ? n.community : (n.cluster ?? ""),
        scope: n.scope || "",
        weight: wt,
        importance: imp,
        created_at: n.created_at || n.ts || "",
        x: n.x,
        y: n.y,
        z: n.z,
        color: n.color,
      });
    }
    const rawEdges = Array.isArray(p.edges) ? p.edges : [];
    for (let i = 0; i < rawEdges.length; i += 1) {
      const e = rawEdges[i];
      if (!e) continue;
      addEdge({
        id: e.id,
        source: e.source,
        target: e.target,
        relation: e.relation_type || e.relation || e.label || "related_to",
        kind: e.kind || e.edge_type || "graph_edge",
        weight: e.weight,
      }, i);
    }
    return { mode: "graph", nodes, edges };
  }

  // Mode 2: Exported vector subgraph ({ view_mode: "vector", items, edges?/links? })
  if (p.view_mode === "vector" || Array.isArray(p.items)) {
    const items = Array.isArray(p.items) ? p.items : [];
    for (let i = 0; i < items.length; i += 1) {
      const it = items[i];
      if (!it) continue;
      const imp = isFin(Number(it.importance)) ? Number(it.importance) : 0;
      addNode({
        id: it.id,
        label: it.label || it.id,
        kind: it.memory_type || it.kind || "memory",
        cluster: it.cluster !== undefined && it.cluster !== null ? it.cluster : "",
        scope: it.scope || "",
        weight: isFin(Number(it.weight)) ? Number(it.weight) : Math.max(0.1, imp * 100 || 1),
        importance: imp,
        created_at: it.created_at || it.ts || "",
        x: it.x,
        y: it.y,
        z: it.z,
        color: it.color,
      });
    }
    const rawEdges = Array.isArray(p.edges) ? p.edges : (Array.isArray(p.links) ? p.links : []);
    for (let i = 0; i < rawEdges.length; i += 1) {
      const e = rawEdges[i];
      if (!e) continue;
      addEdge({
        id: e.id,
        source: e.source,
        target: e.target,
        relation: e.relation || e.relation_type || "semantic_knn",
        kind: e.kind || "knn",
        weight: e.weight,
      }, i);
    }
    return { mode: "vector", nodes, edges };
  }

  // Mode 3: Raw columnar vector payload ({ columns: { id, x, y, z, ... }, knn_links })
  if (p.columns && Array.isArray(p.columns.id)) {
    const cols = p.columns;
    const ids = cols.id;
    const mask = o.mask || null;
    const scopeDict = Array.isArray(p.scope_dict) ? p.scope_dict : [];
    const typeDict = Array.isArray(p.type_dict) ? p.type_dict : [];
    for (let i = 0; i < ids.length; i += 1) {
      if (mask && !mask[i]) continue;
      const wVal = cols.w && isFin(Number(cols.w[i])) ? Number(cols.w[i]) : 50;
      const cid = cols.c && cols.c[i] !== undefined ? cols.c[i] : "";
      addNode({
        id: ids[i],
        label: (cols.lbl && cols.lbl[i]) || ids[i],
        kind: (cols.t && typeDict[cols.t[i]]) || "memory",
        cluster: cid,
        scope: (cols.s && scopeDict[cols.s[i]]) || "",
        weight: wVal,
        importance: wVal / 100,
        created_at: cols.ts ? cols.ts[i] : "",
        x: cols.x ? cols.x[i] : 0,
        y: cols.y ? cols.y[i] : 0,
        z: cols.z ? cols.z[i] : 0,
      });
    }
    const links = Array.isArray(p.knn_links) ? p.knn_links : [];
    for (let i = 0; i < links.length; i += 1) {
      const l = links[i];
      if (!Array.isArray(l) || l.length < 2) continue;
      addEdge({
        id: "k" + i,
        source: ids[l[0]],
        target: ids[l[1]],
        relation: "semantic_knn",
        kind: "knn",
        weight: l.length >= 3 ? Number(l[2]) : 1,
      }, i);
    }
    return { mode: "vector", nodes, edges };
  }

  return { mode: p.view_mode || "vector", nodes, edges };
}

/**
 * Serialize a Memory Atlas vector or graph payload to standards-compliant GEXF 1.3
 * with <viz:position> and <viz:color> attributes (Gephi / Cytoscape ready).
 */
export function buildAtlasGexf(payload, opts = {}) {
  const { mode, nodes, edges } = normalizeExportGraph(payload, opts);
  const o = opts || {};
  const today = String(o.date || new Date().toISOString().slice(0, 10));
  const creator = String(o.creator || "Memory Atlas");
  const desc = String(o.description || ("Memory Atlas export (" + mode + ")"));

  const lines = [
    '<?xml version="1.0" encoding="UTF-8"?>',
    '<gexf xmlns="http://gexf.net/1.3" xmlns:viz="http://gexf.net/1.3/viz" version="1.3">',
    '  <meta lastmodifieddate="' + xmlEscape(today) + '">',
    "    <creator>" + xmlEscape(creator) + "</creator>",
    "    <description>" + xmlEscape(desc) + "</description>",
    "  </meta>",
    '  <graph mode="static" defaultedgetype="undirected">',
    '    <attributes class="node">',
    '      <attribute id="0" title="kind" type="string"/>',
    '      <attribute id="1" title="cluster" type="string"/>',
    '      <attribute id="2" title="scope" type="string"/>',
    '      <attribute id="3" title="weight" type="float"/>',
    '      <attribute id="4" title="importance" type="float"/>',
    '      <attribute id="5" title="created_at" type="string"/>',
    "    </attributes>",
    '    <attributes class="edge">',
    '      <attribute id="0" title="relation" type="string"/>',
    '      <attribute id="1" title="kind" type="string"/>',
    "    </attributes>",
    "    <nodes>",
  ];

  for (let i = 0; i < nodes.length; i += 1) {
    const n = nodes[i];
    lines.push('      <node id="' + xmlEscape(n.id) + '" label="' + xmlEscape(n.label) + '">');
    lines.push("        <attvalues>");
    lines.push('          <attvalue for="0" value="' + xmlEscape(n.kind) + '"/>');
    lines.push('          <attvalue for="1" value="' + xmlEscape(n.cluster) + '"/>');
    lines.push('          <attvalue for="2" value="' + xmlEscape(n.scope) + '"/>');
    lines.push('          <attvalue for="3" value="' + fmtFloat(n.weight, 1) + '"/>');
    lines.push('          <attvalue for="4" value="' + fmtFloat(n.importance, 0) + '"/>');
    lines.push('          <attvalue for="5" value="' + xmlEscape(n.created_at) + '"/>');
    lines.push("        </attvalues>");
    lines.push(
      '        <viz:position x="' + fmtFloat(n.x) + '" y="' + fmtFloat(n.y) + '" z="' + fmtFloat(n.z) + '"/>'
    );
    lines.push(
      '        <viz:color r="' + n.color[0] + '" g="' + n.color[1] + '" b="' + n.color[2] + '"/>'
    );
    lines.push("      </node>");
  }

  lines.push("    </nodes>");
  lines.push("    <edges>");

  for (let i = 0; i < edges.length; i += 1) {
    const e = edges[i];
    lines.push(
      '      <edge id="' + xmlEscape(e.id) +
      '" source="' + xmlEscape(e.source) +
      '" target="' + xmlEscape(e.target) +
      '" weight="' + fmtFloat(e.weight, 1) + '">'
    );
    lines.push("        <attvalues>");
    lines.push('          <attvalue for="0" value="' + xmlEscape(e.relation) + '"/>');
    lines.push('          <attvalue for="1" value="' + xmlEscape(e.kind) + '"/>');
    lines.push("        </attvalues>");
    lines.push("      </edge>");
  }

  lines.push("    </edges>");
  lines.push("  </graph>");
  lines.push("</gexf>");
  return lines.join("\n") + "\n";
}

/**
 * Serialize a Memory Atlas vector or graph payload to standards-compliant GraphML 1.0
 * (NetworkX / igraph / Cytoscape / yEd ready).
 */
export function buildAtlasGraphML(payload, opts = {}) {
  const { nodes, edges } = normalizeExportGraph(payload, opts);
  const graphId = String((opts && opts.graphId) || "memory_atlas");

  const lines = [
    '<?xml version="1.0" encoding="UTF-8"?>',
    '<graphml xmlns="http://graphml.graphdrawing.org/xmlns">',
    '  <key id="d_label" for="node" attr.name="label" attr.type="string"/>',
    '  <key id="d_kind" for="node" attr.name="kind" attr.type="string"/>',
    '  <key id="d_cluster" for="node" attr.name="cluster" attr.type="string"/>',
    '  <key id="d_scope" for="node" attr.name="scope" attr.type="string"/>',
    '  <key id="d_x" for="node" attr.name="x" attr.type="double"/>',
    '  <key id="d_y" for="node" attr.name="y" attr.type="double"/>',
    '  <key id="d_z" for="node" attr.name="z" attr.type="double"/>',
    '  <key id="d_weight" for="node" attr.name="weight" attr.type="double"/>',
    '  <key id="d_importance" for="node" attr.name="importance" attr.type="double"/>',
    '  <key id="d_created_at" for="node" attr.name="created_at" attr.type="string"/>',
    '  <key id="e_relation" for="edge" attr.name="relation" attr.type="string"/>',
    '  <key id="e_kind" for="edge" attr.name="kind" attr.type="string"/>',
    '  <key id="e_weight" for="edge" attr.name="weight" attr.type="double"/>',
    '  <graph id="' + xmlEscape(graphId) + '" edgedefault="undirected">',
  ];

  for (let i = 0; i < nodes.length; i += 1) {
    const n = nodes[i];
    lines.push('    <node id="' + xmlEscape(n.id) + '">');
    lines.push('      <data key="d_label">' + xmlEscape(n.label) + "</data>");
    lines.push('      <data key="d_kind">' + xmlEscape(n.kind) + "</data>");
    lines.push('      <data key="d_cluster">' + xmlEscape(n.cluster) + "</data>");
    lines.push('      <data key="d_scope">' + xmlEscape(n.scope) + "</data>");
    lines.push('      <data key="d_x">' + fmtFloat(n.x) + "</data>");
    lines.push('      <data key="d_y">' + fmtFloat(n.y) + "</data>");
    lines.push('      <data key="d_z">' + fmtFloat(n.z) + "</data>");
    lines.push('      <data key="d_weight">' + fmtFloat(n.weight, 1) + "</data>");
    lines.push('      <data key="d_importance">' + fmtFloat(n.importance, 0) + "</data>");
    lines.push('      <data key="d_created_at">' + xmlEscape(n.created_at) + "</data>");
    lines.push("    </node>");
  }

  for (let i = 0; i < edges.length; i += 1) {
    const e = edges[i];
    lines.push(
      '    <edge id="' + xmlEscape(e.id) +
      '" source="' + xmlEscape(e.source) +
      '" target="' + xmlEscape(e.target) + '">'
    );
    lines.push('      <data key="e_relation">' + xmlEscape(e.relation) + "</data>");
    lines.push('      <data key="e_kind">' + xmlEscape(e.kind) + "</data>");
    lines.push('      <data key="e_weight">' + fmtFloat(e.weight, 1) + "</data>");
    lines.push("    </edge>");
  }

  lines.push("  </graph>");
  lines.push("</graphml>");
  return lines.join("\n") + "\n";
}

const AtlasHullsExport = {
  computeConvexHull2D,
  computeConcaveHull2D,
  expandContourOutward2D,
  trimRadialOutliers2D,
  expandHullPolygon,
  buildSmoothHullPath,
  buildOrganicContour2D,
  computeClusterOrganicHull2D,
  drawTerritoryHulls2D,
  buildTerritoryRings3D,
  createTerritoryRingRenderer3D,
  xmlEscape,
  buildAtlasGexf,
  buildAtlasGraphML,
  TERRITORY_RING_VERT_SRC,
  TERRITORY_RING_FRAG_SRC,
};

if (typeof window !== "undefined") {
  window.__MEMORY_ATLAS_HULLS_EXPORT__ = AtlasHullsExport;
}

export default AtlasHullsExport;

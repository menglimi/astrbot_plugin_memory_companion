"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const HULLS_PATH = path.join(PANEL_DIR, "atlas-hulls-export.js");
const GEOM_PATH = path.join(PANEL_DIR, "atlas-3d-geometry.js");
const SHADERS_PATH = path.join(PANEL_DIR, "atlas-3d-shaders.js");
const ATLAS_3D_PATH = path.join(PANEL_DIR, "atlas-3d.js");
const ATLAS_VIEW_PATH = path.join(PANEL_DIR, "atlas-view.js");
const ATLAS_CSS_PATH = path.join(PANEL_DIR, "atlas.css");

const atlasView = require(ATLAS_VIEW_PATH);

test("Item #19b: 78th-percentile radial outlier trimming & 2-pass Chaikin organic IAU contours", async () => {
  const mod = await import(pathToFileURL(HULLS_PATH).href);

  // 1. 78th-percentile core trimming drops extreme outlier spikes that would drag hulls across neighbors
  const pts = [];
  for (let i = 0; i < 18; i += 1) {
    const a = (i / 18) * Math.PI * 2;
    const r = 0.12 + (i % 3) * 0.03;
    pts.push([Math.cos(a) * r, Math.sin(a) * r]);
  }
  // Inject 2 far-flung outliers (beyond 78th percentile)
  pts.push([2.4, 1.9], [-2.1, -1.8]);
  const trimmed = mod.trimRadialOutliers2D(pts, 0.78);
  assert.equal(trimmed.length, Math.ceil(20 * 0.78));
  const maxR = Math.max(...trimmed.map((p) => Math.hypot(p[0], p[1])));
  assert.ok(maxR < 0.25, `Trimmed 78th-percentile core must exclude distant outliers, got maxR=${maxR}`);
  assert.deepEqual(atlasView.trimRadialOutliers2D(pts, 0.78), trimmed);

  // 2. buildOrganicContour2D smooths acute triangle corners with zero sharp cusps
  const acuteTri = [[0, 0], [1.4, 0.05], [0.2, 0.95]];
  const organic = mod.buildOrganicContour2D(acuteTri, 2, 2);
  assert.ok(organic.length >= 24, `Organic contour must have >= 24 smooth samples, got ${organic.length}`);
  assert.ok(organic.every((p) => Number.isFinite(p[0]) && Number.isFinite(p[1])));
  // Verify maximum turning angle between consecutive segments is gently rounded (< 40 deg)
  let maxTurnDeg = 0;
  for (let i = 0; i < organic.length; i += 1) {
    const prev = organic[(i - 1 + organic.length) % organic.length];
    const cur = organic[i];
    const next = organic[(i + 1) % organic.length];
    const v1x = cur[0] - prev[0], v1y = cur[1] - prev[1];
    const v2x = next[0] - cur[0], v2y = next[1] - cur[1];
    const l1 = Math.hypot(v1x, v1y), l2 = Math.hypot(v2x, v2y);
    if (l1 > 1e-7 && l2 > 1e-7) {
      const cosA = Math.max(-1, Math.min(1, (v1x * v2x + v1y * v2y) / (l1 * l2)));
      const deg = (Math.acos(cosA) * 180) / Math.PI;
      if (deg > maxTurnDeg) maxTurnDeg = deg;
    }
  }
  assert.ok(maxTurnDeg < 40, `2-pass Chaikin + B-spline contour must have zero sharp corners (<40°), got ${maxTurnDeg.toFixed(1)}°`);
  assert.deepEqual(atlasView.buildOrganicContour2D(acuteTri, 2, 2), organic);

  // 3. Backward-compatible buildSmoothHullPath still passes through original vertices verbatim
  const legacy = mod.buildSmoothHullPath(acuteTri, 6);
  assert.equal(legacy.length, 18);
  for (let k = 0; k < acuteTri.length; k += 1) {
    assert.ok(Math.hypot(legacy[k * 6][0] - acuteTri[k][0], legacy[k * 6][1] - acuteTri[k][1]) < 1e-6);
  }
});

test("Item #19b: 2D IAU star-chart feathered fill, dashed perimeter, aura stroke & focus elevation", async () => {
  const mod = await import(pathToFileURL(HULLS_PATH).href);

  const makeRichCtx = () => {
    const gradients = [];
    const strokes = [];
    let currentDash = [];
    let shadowBlurCalls = 0;
    return {
      _shadowBlur: 0,
      get shadowBlur() { return this._shadowBlur; },
      set shadowBlur(v) { this._shadowBlur = v; if (v > 0) shadowBlurCalls += 1; },
      fillStyle: null,
      strokeStyle: "",
      lineWidth: 1,
      lineJoin: "",
      lineCap: "",
      save() {},
      restore() {},
      beginPath() {},
      moveTo() {},
      lineTo() {},
      closePath() {},
      setLineDash(d) { currentDash = Array.isArray(d) ? d.slice() : []; },
      createRadialGradient(x0, y0, r0, x1, y1, r1) {
        const stops = [];
        const g = { x0, y0, r0, x1, y1, r1, stops, addColorStop(t, c) { stops.push({ t, c }); } };
        gradients.push(g);
        return g;
      },
      fill() {},
      stroke() { strokes.push({ style: this.strokeStyle, width: this.lineWidth, dash: currentDash.slice() }); },
      getStats: () => ({ gradients, strokes, shadowBlurCalls }),
    };
  };
  const parseAlpha = (s) => Number((String(s).match(/,\s*([0-9.]+)\)\s*$/) || [])[1] || 0);
  const projectFn = (wx, wy) => [400 + wx * 240, 300 + wy * 240];
  const clusters = [
    { id: 0, cx: -0.3, cy: 0, radius: 0.24, hull: [[-0.5, -0.2], [-0.1, -0.2], [-0.1, 0.2], [-0.5, 0.2]] },
    { id: 1, cx: 0.35, cy: 0.05, radius: 0.22, hull: [[0.15, -0.15], [0.55, -0.15], [0.55, 0.25], [0.15, 0.25]] },
  ];

  // Unfocused panorama: radial feathered fill fading to 0 at edge + 3px aura + dashed [6, 5] perimeter
  const ctx = makeRichCtx();
  const drawn = mod.drawTerritoryHulls2D(ctx, clusters, projectFn, { isLight: false, width: 900, height: 600 });
  assert.equal(drawn, 2);
  const st = ctx.getStats();
  assert.equal(st.shadowBlurCalls, 0, "Must never use shadowBlur");
  assert.equal(st.gradients.length, 2, "Must paint radial-feathered inner tint per cluster");
  for (const g of st.gradients) {
    assert.equal(g.stops.length, 3);
    assert.ok(parseAlpha(g.stops[0].c) <= 0.055 + 1e-6, "Dark inner center fill must be <= 0.055");
    assert.equal(parseAlpha(g.stops[2].c), 0, "Radial feathered tint must fade cleanly to 0.0 at edge");
  }
  const dashedStrokes = st.strokes.filter((s) => s.dash.length === 2 && s.dash[0] === 6 && s.dash[1] === 5);
  const auraStrokes = st.strokes.filter((s) => s.width >= 2.8);
  assert.equal(dashedStrokes.length, 2, "Each unfocused territory must stroke an IAU [6, 5] dashed perimeter");
  assert.equal(auraStrokes.length, 2, "Each territory must include a subtle 3px aura stroke");
  for (const a of auraStrokes) {
    assert.ok(parseAlpha(a.style) <= 0.05 + 1e-6, "Aura stroke alpha must be <= 0.05");
  }

  // Focused cluster 0: elevates to crisp solid 0.26 while dimming cluster 1 to 0.05 dashed
  const ctxFoc = makeRichCtx();
  mod.drawTerritoryHulls2D(ctxFoc, clusters, projectFn, { isLight: false, focusedClusterId: 0, width: 900, height: 600 });
  const stFoc = ctxFoc.getStats();
  const primaryStrokes = stFoc.strokes.filter((s) => s.width < 2.5);
  assert.equal(primaryStrokes.length, 2);
  assert.deepEqual(primaryStrokes[0].dash, [], "Focused territory must elevate to crisp solid perimeter");
  assert.ok(Math.abs(parseAlpha(primaryStrokes[0].style) - 0.26) < 0.005, "Focused dark territory stroke must elevate to 0.26");
  assert.deepEqual(primaryStrokes[1].dash, [6, 5], "Non-focused territory stays softly dashed");
  assert.ok(parseAlpha(primaryStrokes[1].style) <= 0.055, "Non-focused territory must softly dim to ~0.05");
});

test("Item #19b: 3D tilted galactic-plane dashed territory rings + flat cz fallback", async () => {
  const mod = await import(pathToFileURL(HULLS_PATH).href);

  // Tilted galactic plane normal n = [0, 0.6, 0.8], u = [1, 0, 0], v = [0, 0.8, -0.6]
  const u = [1, 0, 0];
  const v = [0, 0.8, -0.6];
  const n = [0, 0.6, 0.8];
  const center = [0.2, -0.1, 0.3];
  const pts3d = [];
  for (let i = 0; i < 24; i += 1) {
    const a = (i / 24) * Math.PI * 2;
    const r = i >= 20 ? 1.8 : 0.22; // 4 extreme outliers to be trimmed
    const lu = Math.cos(a) * r;
    const lv = Math.sin(a) * r;
    pts3d.push([
      center[0] + u[0] * lu + v[0] * lv,
      center[1] + u[1] * lu + v[1] * lv,
      center[2] + u[2] * lu + v[2] * lv,
    ]);
  }
  const built = mod.buildTerritoryRings3D(
    [
      { id: 0, cx: center[0], cy: center[1], cz: center[2], radius: 0.22, points3d: pts3d, frame: { cx: center[0], cy: center[1], cz: center[2], u, v, n } },
      { id: 1, cx: -0.4, cy: 0.2, cz: -0.18, radius: 0.2, hull: [[-0.6, 0], [-0.2, 0], [-0.2, 0.4], [-0.6, 0.4]] },
    ],
    { isLight: false }
  );
  assert.equal(built.ranges.length, 2);
  assert.equal(built.ranges[0].tilted, true);
  assert.equal(built.ranges[0].dashed, true);
  assert.equal(built.ranges[1].tilted, false);

  // Verify every vertex of ring 0 lies strictly on the 3D tilted plane (dot(p - c, n) == 0) AND z varies across vertices!
  const r0 = built.ranges[0];
  let minZ = Infinity, maxZ = -Infinity;
  for (let i = r0.offset; i < r0.offset + r0.count; i += 1) {
    const x = built.positions[i * 3];
    const y = built.positions[i * 3 + 1];
    const z = built.positions[i * 3 + 2];
    const planeDist = Math.abs((x - center[0]) * n[0] + (y - center[1]) * n[1] + (z - center[2]) * n[2]);
    assert.ok(planeDist < 1e-5, `3D tilted ring vertex must lie strictly on galactic plane, got dist=${planeDist}`);
    if (z < minZ) minZ = z;
    if (z > maxZ) maxZ = z;
    const alpha = built.colors[i * 4 + 3];
    assert.ok(alpha > 0 && alpha <= 0.22 + 1e-6, `3D ring vertex alpha must be <= 0.22, got ${alpha}`);
  }
  assert.ok(maxZ - minZ > 0.12, `Tilted galactic ring must span real 3D Z depth, got zSpan=${(maxZ - minZ).toFixed(4)}`);

  // Verify ring 1 (no frame) falls back cleanly to flat cz = -0.18
  const r1 = built.ranges[1];
  for (let i = r1.offset; i < r1.offset + r1.count; i += 1) {
    assert.ok(Math.abs(built.positions[i * 3 + 2] - (-0.18)) < 1e-5, "Flat fallback ring must stay on cz = -0.18");
  }
});

test("Item #19a: Hubble volumetric pushCloud3D, fixed observatory branch, shader tokens & 2D covariance", async () => {
  const geomMod = await import(pathToFileURL(GEOM_PATH).href);
  const shaderMod = await import(pathToFileURL(SHADERS_PATH).href);
  const geomSrc = fs.readFileSync(GEOM_PATH, "utf8");
  const src3d = fs.readFileSync(ATLAS_3D_PATH, "utf8");
  const cssSrc = fs.readFileSync(ATLAS_CSS_PATH, "utf8");

  // Dead isClassic branch removed
  assert.ok(!geomSrc.includes('starColorway === "classic"'), "Dead starColorway === 'classic' branch must be eliminated");

  // pushCloud3D emits 2 transparent deep-space layers (12 vertices * 11 floats = 132 floats) in dark Observatory mode
  const nV = [];
  const frame = { u: [1, 0, 0], v: [0, 0.8, -0.6], n: [0, 0.6, 0.8] };
  geomMod.pushCloud3D(nV, 0.1, 0.2, 0.3, 0.24, [0.45, 0.74, 1.0], 0.11, 2, false, false, [0.55, 0.8, 1.0], true, frame);
  assert.equal(nV.length, 2 * 6 * 11, "Dark Observatory pushCloud3D must emit 2 transparent layers along cluster plane");
  // Verify alpha is in the clean transparent 0.08-0.18 range (no grey-white haze buildup!)
  assert.ok(nV[7] >= 0.08 && nV[7] <= 0.18, `Core nebula alpha must be in [0.08, 0.18], got ${nV[7]}`);
  // Verify billboard centers lie in the cluster's 3D (u, v) plane
  for (let p = 0; p < 2; p += 1) {
    const off = p * 6 * 11;
    const dx = nV[off] - 0.1, dy = nV[off + 1] - 0.2, dz = nV[off + 2] - 0.3;
    const planeErr = Math.abs(dx * frame.n[0] + dy * frame.n[1] + dz * frame.n[2]);
    assert.ok(planeErr < 1e-5, `Volumetric nebula puff ${p} must lie on cluster 3D (u,v) plane`);
  }

  // Shader invariants: preserve mineral & paperGrain, smoothstep(e0 < e1), no 0.018 dark crush
  assert.ok(shaderMod.NEBULA_FRAG_SRC.includes("mineral") && shaderMod.NEBULA_FRAG_SRC.includes("paperGrain"));
  assert.ok(!shaderMod.NEBULA_FRAG_SRC.includes("0.018"), "NEBULA_FRAG_SRC must no longer crush dark alpha to 0.018");
  assert.ok(shaderMod.NEBULA_FRAG_SRC.includes("exp(-d2*2.4)*0.68") && shaderMod.NEBULA_FRAG_SRC.includes("exp(-d2*0.95)*0.34"));
  for (const m of (shaderMod.NEBULA_VERT_SRC + "\n" + shaderMod.NEBULA_FRAG_SRC).matchAll(/smoothstep\(\s*([0-9.]+)\s*,\s*([0-9.]+)\s*,/g)) {
    assert.ok(Number(m[1]) < Number(m[2]), `Invalid smoothstep order: ${m[0]}`);
  }

  // 2D O(N) covariance orientation check: elongated horizontal cluster yields rx > ry & theta ~ 0
  const horizPts = [];
  for (let i = 0; i < 20; i += 1) {
    horizPts.push([300 + (i - 9.5) * 14, 200 + ((i % 3) - 1) * 12]);
  }
  const cov = atlasView.computeClusterCovariance2D(horizPts, 300, 200, 70, 0);
  assert.ok(cov.rx > cov.ry * 1.4, `Elongated cluster must yield anisotropic rx > 1.4*ry, got rx=${cov.rx.toFixed(1)} ry=${cov.ry.toFixed(1)}`);
  assert.ok(Math.abs(cov.theta) < 0.25, `Horizontal cluster angle should be near 0 rad, got ${cov.theta.toFixed(3)}`);

  // Hard invariants: atlas-3d.js < 45,500 B, CSS clean
  const size3d = fs.statSync(ATLAS_3D_PATH).size;
  assert.ok(size3d < 45500, `atlas-3d.js must stay < 45,500 B, got ${size3d} B`);
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(cssSrc) && !cssSrc.includes("backdrop-filter:"));
  assert.ok(src3d.includes("setAlphaBlend"), "atlas-3d.js must apply Porter-Duff alpha blending to nebula pass across all 4 colorways");
});

test("Real Headless Chrome WebGL2 GPU + 2D E2E: >=18 RGB nebula ON/OFF contrast, 0.000% white blowout & instant 2D toggle", async (t) => {
  let playwright = null;
  try {
    playwright = require("playwright");
  } catch (_) {
    t.skip("playwright not installed");
    return;
  }

  const MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
  };

  const hostHtml = `<!doctype html><html lang="zh-CN"><head><meta charset="UTF-8"></head><body style="margin:0;height:100vh;background:#05070d"><iframe id="f" sandbox="allow-scripts" src="/harness.html" style="width:100%;height:100%;border:0"></iframe></body></html>`;
  const harnessHtml = `<!doctype html>
<html lang="zh-CN" data-theme="dark" data-palette="yuebai">
<head>
  <meta charset="UTF-8" />
  <link rel="stylesheet" href="./app.css" />
  <link rel="stylesheet" href="./atlas.css" />
</head>
<body>
  <div class="shell"><main class="main"><div class="content" id="content"></div></main></div>
  <div class="drawer" id="drawer" aria-hidden="true"><div class="drawer-head"><h3 id="drawerTitle"></h3><button id="drawerClose" type="button">×</button></div><div class="drawer-body" id="drawerBody"></div></div>
  <script>
    window.__ACTIVE_GL__ = null;
    const origGetCtx = HTMLCanvasElement.prototype.getContext;
    HTMLCanvasElement.prototype.getContext = function (type, attrs) {
      const ctx = origGetCtx.call(this, type, attrs);
      if (type === "webgl2" && ctx) window.__ACTIVE_GL__ = ctx;
      return ctx;
    };
  </script>
  <script src="./atlas-view.js"></script>
  <script>
    (function () {
      const specs = [
        { id: 0, label: "美食 · 加餐", cx: -0.45, cy: 0.15, cz: 0.08, r: 0.28, u: [1, 0, 0], v: [0, 0.85, 0.52], n: [0, -0.52, 0.85] },
        { id: 1, label: "钢琴 · 练习", cx: 0.45, cy: 0.12, cz: -0.10, r: 0.27, u: [0.92, 0.39, 0], v: [-0.31, 0.74, 0.59], n: [0.23, -0.54, 0.81] },
        { id: 2, label: "夜航 · 灵感", cx: 0.02, cy: -0.36, cz: 0.12, r: 0.26, u: [0.88, -0.47, 0], v: [0.36, 0.67, 0.65], n: [-0.30, -0.57, 0.76] },
      ];
      const cols = { id: [], lbl: [], x: [], y: [], z: [], c: [], s: [], b: [], sess: [], p: [], t: [], d: [], w: [], em: [], ts: [], st: [] };
      const clusters = [];
      let gid = 0;
      for (const sp of specs) {
        const hull = [];
        for (let k = 0; k < 6; k += 1) {
          const a = (k / 6) * Math.PI * 2;
          hull.push([sp.cx + Math.cos(a) * sp.r * 0.9, sp.cy + Math.sin(a) * sp.r * 0.75]);
        }
        clusters.push({
          id: sp.id, label: sp.label, cx: sp.cx, cy: sp.cy, cz: sp.cz,
          radius: sp.r, disk_radius: sp.r, core_radius: sp.r * 0.18,
          plane_u: sp.u, plane_v: sp.v, plane_normal: sp.n,
          morphology: "spiral_2", arm_count: 2, winding_k: 3.1, spiral_log_c: 4.0,
          spin_dir: 1, spin_speed: 0.03, count: 60, hull,
        });
        for (let k = 0; k < 60; k += 1) {
          const a = (k / 60) * Math.PI * 2 + sp.id;
          const rr = (0.15 + ((k * 37) % 85) / 100) * sp.r * 0.82;
          const lu = Math.cos(a) * rr, lv = Math.sin(a) * rr * 0.68;
          cols.id.push("m" + gid);
          cols.lbl.push(sp.label + " #" + k);
          cols.x.push(sp.cx + sp.u[0] * lu + sp.v[0] * lv);
          cols.y.push(sp.cy + sp.u[1] * lu + sp.v[1] * lv);
          cols.z.push(sp.cz + sp.u[2] * lu + sp.v[2] * lv);
          cols.c.push(sp.id); cols.s.push(0); cols.b.push(0); cols.sess.push(0); cols.p.push(0);
          cols.t.push(0); cols.d.push(2); cols.w.push(45); cols.em.push(0); cols.ts.push(1720000000 + gid * 3600); cols.st.push(0);
          gid += 1;
        }
      }
      window.__MC_ATLAS_HOST__ = {
        prefersReducedMotion: () => true,
        openDrawer: () => {},
        closeDrawer: () => {},
        toast: () => {},
        apiGet: async (url) => {
          if (url.startsWith("/atlas/overview")) {
            return { ok: true, counts: { total_memories: gid, embedded_memories: gid, clusters: clusters.length, people: 3, topics: 6 }, perf_tier: { tier: "high", effective_tier: "high", label: "高清画质" }, facets: { bots: [], people: [], sessions: [], types: ["fact"] } };
          }
          if (url.startsWith("/atlas/vector-space")) {
            return { ok: true, mode: "manifold", revision: 1, count: gid, columns: cols, clusters, knn_links: [[0, 60, 0.85], [60, 120, 0.82]], timeline: { min_ts: 1720000000, max_ts: 1721000000, months: [] }, scope_dict: ["private"], type_dict: ["fact"], bot_dict: ["b0"], session_dict: ["s0"], person_dict: [], emotion_dict: ["none"] };
          }
          if (url.startsWith("/ui-preferences")) return { ok: true, data: {} };
          return { ok: true };
        },
        apiPost: async () => ({ ok: true }),
      };
      const host = document.getElementById("content");
      const wrap = document.createElement("div");
      wrap.innerHTML = window.MemoryAtlasView.render();
      host.appendChild(wrap);
      window.__CTRL__ = window.MemoryAtlasView.mount(wrap, { tab: "vector", dim: "3d" });
    })();
  </script>
</body>
</html>`;

  const server = http.createServer((req, res) => {
    const pathname = decodeURIComponent(new URL(req.url || "/", "http://127.0.0.1").pathname);
    res.setHeader("Access-Control-Allow-Origin", "*");
    if (pathname === "/host.html") { res.writeHead(200, { "Content-Type": MIME[".html"] }); res.end(hostHtml); return; }
    if (pathname === "/harness.html") { res.writeHead(200, { "Content-Type": MIME[".html"] }); res.end(harnessHtml); return; }
    const target = path.resolve(PANEL_DIR, pathname.replace(/^\/+/, ""));
    if (!target.startsWith(PANEL_DIR) || !fs.existsSync(target) || !fs.statSync(target).isFile()) { res.writeHead(404); res.end("not found"); return; }
    res.writeHead(200, { "Content-Type": MIME[path.extname(target).toLowerCase()] || "application/octet-stream" });
    res.end(fs.readFileSync(target));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const baseUrl = `http://127.0.0.1:${server.address().port}`;

  let browser = null;
  try {
    browser = await playwright.chromium.launch({
      headless: true,
      args: ["--disable-dev-shm-usage", "--use-gl=angle", "--enable-webgl", "--ignore-gpu-blocklist"],
    });
  } catch (_) {
    browser = await playwright.chromium.launch({
      headless: true,
      args: ["--disable-dev-shm-usage", "--use-gl=angle", "--use-angle=swiftshader"],
    });
  }
  t.after(async () => {
    if (browser) await browser.close();
    await new Promise((resolve) => server.close(resolve));
  });

  const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, deviceScaleFactor: 1 });
  const page = await ctx.newPage();
  const pageErrors = [];
  const consoleErrors = [];
  page.on("pageerror", (e) => pageErrors.push(e.stack || e.message));
  page.on("console", (m) => { if (m.type() === "error") consoleErrors.push(m.text()); });

  await page.goto(`${baseUrl}/host.html`, { waitUntil: "networkidle" });
  const frame = await (await page.waitForSelector("#f")).contentFrame();
  await frame.waitForFunction(() => {
    const st = window.__CTRL__ && window.__CTRL__.getState();
    return st && st.dimMode === "3d" && st.renderer3d && st.renderer3d.getRenderStats().pointCount === 180;
  }, { timeout: 15000 });

  // Measure 3D Nebula ON vs OFF across colorways + white blowout %
  const measure3D = async (colorway) => frame.evaluate(async (cw) => {
    const st = window.__CTRL__.getState();
    const eng = st.renderer3d;
    eng.setStarColorway(cw);
    eng.setShowNebula(true);
    eng.render(performance.now());
    const c3 = document.getElementById("atlasCanvas3d");
    const capture = () => {
      const tmp = document.createElement("canvas");
      tmp.width = 320; tmp.height = 200;
      const g2 = tmp.getContext("2d");
      g2.fillStyle = cw === "archival_ivory" ? "rgb(244,239,230)" : "rgb(5,7,13)";
      g2.fillRect(0, 0, tmp.width, tmp.height);
      g2.drawImage(c3, 0, 0, tmp.width, tmp.height);
      return g2.getImageData(0, 0, tmp.width, tmp.height).data;
    };
    const onData = capture();

    eng.setShowNebula(false);
    eng.render(performance.now() + 20);
    const offData = capture();

    eng.setShowNebula(true);
    eng.render(performance.now() + 40);

    let pureWhite = 0;
    const total = 320 * 200;
    const deltas = [];
    for (let i = 0; i < onData.length; i += 4) {
      const r = onData[i], g = onData[i + 1], b = onData[i + 2];
      if (cw !== "archival_ivory" && r >= 248 && g >= 248 && b >= 248) pureWhite += 1;
      const dr = Math.abs(r - offData[i]);
      const dg = Math.abs(g - offData[i + 1]);
      const db = Math.abs(b - offData[i + 2]);
      const dMax = Math.max(dr, dg, db);
      if (dMax >= 6) deltas.push(dMax);
    }
    deltas.sort((a, b) => b - a);
    const topSlice = deltas.slice(0, Math.max(1, Math.min(400, deltas.length)));
    const topMeanDelta = topSlice.reduce((s, v) => s + v, 0) / topSlice.length;
    const peakDelta = deltas.length ? deltas[0] : 0;
    return {
      colorway: cw,
      whitePct: (pureWhite / total) * 100,
      changedPixels: deltas.length,
      peakDelta,
      topMeanDelta,
      glErr: window.__ACTIVE_GL__ ? window.__ACTIVE_GL__.getError() : 0,
    };
  }, colorway);

  const obsv3d = await measure3D("observatory");
  const spec3d = await measure3D("spectrum");
  const gold3d = await measure3D("obsidian_gold");

  for (const res of [obsv3d, spec3d, gold3d]) {
    assert.equal(res.glErr, 0, `${res.colorway} WebGL2 gl.getError() must be 0`);
    assert.ok(res.whitePct < 0.01, `${res.colorway} white blowout must be < 0.01%, got ${res.whitePct.toFixed(4)}%`);
    assert.ok(res.topMeanDelta >= 18, `${res.colorway} 3D nebula ON vs OFF RGB delta around clusters must be >= 18, got ${res.topMeanDelta.toFixed(1)} (peak ${res.peakDelta}, changed ${res.changedPixels}px)`);
    assert.ok(res.changedPixels >= 400, `${res.colorway} 3D nebula must tint broad cluster region (>=400px), got ${res.changedPixels}px`);
  }

  // Verify close-zoom nebula visibility (uCamDist < 0.9)
  const closeZoom3d = await frame.evaluate(() => {
    const eng = window.__CTRL__.getState().renderer3d;
    eng.setStarColorway("observatory");
    eng.flyTo(-0.45, 0.15, 0.08, 4.0, { durationMs: 1 });
    eng.setShowNebula(true);
    eng.render(performance.now() + 60);
    const c3 = document.getElementById("atlasCanvas3d");
    const cap = () => {
      const tmp = document.createElement("canvas");
      tmp.width = 240; tmp.height = 150;
      const g2 = tmp.getContext("2d");
      g2.fillStyle = "rgb(5,7,13)";
      g2.fillRect(0, 0, 240, 150);
      g2.drawImage(c3, 0, 0, 240, 150);
      return g2.getImageData(0, 0, 240, 150).data;
    };
    const onD = cap();
    eng.setShowNebula(false);
    eng.render(performance.now() + 80);
    const offD = cap();
    eng.setShowNebula(true);
    eng.resetCamera(false);
    eng.render(performance.now() + 100);
    const deltas = [];
    for (let i = 0; i < onD.length; i += 4) {
      const d = Math.max(Math.abs(onD[i] - offD[i]), Math.abs(onD[i + 1] - offD[i + 1]), Math.abs(onD[i + 2] - offD[i + 2]));
      if (d >= 6) deltas.push(d);
    }
    deltas.sort((a, b) => b - a);
    const top = deltas.slice(0, Math.max(1, Math.min(300, deltas.length)));
    return { dist: eng.getOrbitState().distance, topMean: top.reduce((s, v) => s + v, 0) / top.length, count: deltas.length };
  });
  assert.ok(closeZoom3d.topMean >= 18, `Close-zoom 3D nebula must remain richly visible (>=18 RGB delta), got ${closeZoom3d.topMean.toFixed(1)}`);

  // Switch to 2D and verify instant #atlasNebulaBtn toggle (invalidateBaseLayer) & >= 18 RGB contrast delta!
  await frame.locator('[data-atlas-dim="2d"]').click();
  await frame.waitForFunction(() => window.__CTRL__ && window.__CTRL__.getState().dimMode === "2d");
  await frame.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));

  const toggle2D = await frame.evaluate(async () => {
    const c2 = document.getElementById("atlasCanvas2d");
    const cap = () => {
      const tmp = document.createElement("canvas");
      tmp.width = 320; tmp.height = 200;
      const g2 = tmp.getContext("2d");
      g2.drawImage(c2, 0, 0, 320, 200);
      return g2.getImageData(0, 0, 320, 200).data;
    };
    const onD = cap();
    // Click #atlasNebulaBtn directly to verify invalidateBaseLayer() triggers immediate 2D repaint
    document.getElementById("atlasNebulaBtn").click();
    await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
    const offD = cap();
    const deltas = [];
    let pureWhite = 0;
    for (let i = 0; i < onD.length; i += 4) {
      if (onD[i] >= 248 && onD[i + 1] >= 248 && onD[i + 2] >= 248) pureWhite += 1;
      const d = Math.max(Math.abs(onD[i] - offD[i]), Math.abs(onD[i + 1] - offD[i + 1]), Math.abs(onD[i + 2] - offD[i + 2]));
      if (d >= 6) deltas.push(d);
    }
    deltas.sort((a, b) => b - a);
    const top = deltas.slice(0, Math.max(1, Math.min(400, deltas.length)));
    return {
      showNebulaAfterClick: window.__CTRL__.getState().showNebula,
      whitePct: (pureWhite / (320 * 200)) * 100,
      changedPixels: deltas.length,
      peakDelta: deltas.length ? deltas[0] : 0,
      topMeanDelta: top.reduce((s, v) => s + v, 0) / top.length,
    };
  });
  assert.equal(toggle2D.showNebulaAfterClick, false);
  assert.ok(toggle2D.whitePct < 0.01, `2D white blowout must be < 0.01%, got ${toggle2D.whitePct.toFixed(4)}%`);
  assert.ok(toggle2D.topMeanDelta >= 18, `2D nebula ON vs OFF RGB delta around clusters must be >= 18, got ${toggle2D.topMeanDelta.toFixed(1)} (peak ${toggle2D.peakDelta}, changed ${toggle2D.changedPixels}px)`);

  t.diagnostic(
    `Nebula Contrast Audit: 3D observatory delta=${obsv3d.topMeanDelta.toFixed(1)} (peak ${obsv3d.peakDelta}, white=${obsv3d.whitePct.toFixed(4)}%) | ` +
    `spectrum delta=${spec3d.topMeanDelta.toFixed(1)} (white=${spec3d.whitePct.toFixed(4)}%) | ` +
    `obsidian_gold delta=${gold3d.topMeanDelta.toFixed(1)} (white=${gold3d.whitePct.toFixed(4)}%) | ` +
    `closeZoom delta=${closeZoom3d.topMean.toFixed(1)} | 2D delta=${toggle2D.topMeanDelta.toFixed(1)} (peak ${toggle2D.peakDelta}, white=${toggle2D.whitePct.toFixed(4)}%)`
  );

  assert.deepEqual(pageErrors, []);
  assert.deepEqual(consoleErrors, []);
  await ctx.close();
});

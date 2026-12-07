"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const ATLAS_3D_PATH = path.join(PANEL_DIR, "atlas-3d.js");
const ATLAS_VIEW_PATH = path.join(PANEL_DIR, "atlas-view.js");
const ATLAS_CSS_PATH = path.join(PANEL_DIR, "atlas.css");
const APP_JS_PATH = path.join(PANEL_DIR, "app.js");
const PEOPLE_JS_PATH = path.join(PANEL_DIR, "people.js");

const DEFAULT_SCRATCH_PARENT = path.resolve(ROOT, "..", "..", "scratch");
const SCREENSHOT_DIR = process.env.ATLAS_VERIFY_SHOT_DIR ||
  (fs.existsSync(DEFAULT_SCRATCH_PARENT) ? path.join(DEFAULT_SCRATCH_PARENT, "atlas-spiral-verify-v2") : "");

const atlasView = require(ATLAS_VIEW_PATH);

function countLabelOverlaps(labels) {
  let overlaps = 0;
  for (let i = 0; i < labels.length; i += 1) {
    const a = labels[i];
    if (!a || (a.opacity !== undefined && a.opacity < 0.05)) continue;
    const aw = a.wb || 74;
    const ah = a.hb || 20;
    const ax1 = a.sx - aw * 0.5;
    const ay1 = a.sy - ah;
    const ax2 = a.sx + aw * 0.5;
    const ay2 = a.sy;
    for (let j = i + 1; j < labels.length; j += 1) {
      const b = labels[j];
      if (!b || (b.opacity !== undefined && b.opacity < 0.05)) continue;
      const bw = b.wb || 74;
      const bh = b.hb || 20;
      const bx1 = b.sx - bw * 0.5;
      const by1 = b.sy - bh;
      const bx2 = b.sx + bw * 0.5;
      const by2 = b.sy;
      if (!(ax2 <= bx1 || ax1 >= bx2 || ay2 <= by1 || ay1 >= by2)) {
        overlaps += 1;
      }
    }
  }
  return overlaps;
}

test("Local-PCA fallback, instanced Bezier templates, Obsidian-Gold radial palette, multi-route probe chips & reverse jump contracts", async () => {
  const mod3d = await import(pathToFileURL(ATLAS_3D_PATH).href);
  const api3d = mod3d.default || mod3d;

  // 1. Static Bezier strip templates T=36, T=20, T=48
  const t36 = api3d.buildSilkTemplateStrip(36);
  const t20 = api3d.buildSilkTemplateStrip(20);
  const t48 = api3d.buildSilkTemplateStrip(48);
  assert.equal(t36.vertexCount, 74);
  assert.equal(t20.vertexCount, 42);
  assert.equal(t48.vertexCount, 98);
  assert.equal(t36.data[0], 0);
  assert.equal(t36.data[1], -1);
  assert.equal(t36.data[t36.data.length - 2], 1);
  assert.equal(t36.data[t36.data.length - 1], 1);

  // 2. Local-PCA fallback when backend omits optional plane_u / plane_v / plane_normal / morphology
  const xs = [], ys = [], zs = [], cs = [];
  for (let i = 0; i < 60; i += 1) {
    const a = (i / 60) * Math.PI * 2;
    const r = 0.05 + (i % 12) * 0.014;
    // Tilted disk in plane x = y (normal ~ [1, -1, 0] / sqrt(2))
    const u = Math.cos(a) * r;
    const v = Math.sin(a) * r;
    xs.push(0.2 + u * 0.7071);
    ys.push(-0.1 + u * 0.7071);
    zs.push(0.1 + v);
    cs.push(0);
  }
  const fallback = api3d.resolveClusterFrames3D(
    [{ id: 0, label: "星河样本", cx: 0.2, cy: -0.1, cz: 0.1, radius: 0.22, count: 60 }],
    { x: xs, y: ys, z: zs, c: cs },
    60
  );
  assert.equal(fallback.frames.length, 1);
  const f0 = fallback.frames[0];
  assert.equal(f0.source, "local_pca");
  assert.ok(Math.abs(Math.hypot(...f0.u) - 1) < 1e-5);
  assert.ok(Math.abs(Math.hypot(...f0.v) - 1) < 1e-5);
  assert.ok(Math.abs(Math.hypot(...f0.n) - 1) < 1e-5);
  // Orthonormal check: u·v = 0, u·n = 0, v·n = 0
  const dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
  assert.ok(Math.abs(dot(f0.u, f0.v)) < 1e-5);
  assert.ok(Math.abs(dot(f0.u, f0.n)) < 1e-5);
  assert.ok(Math.abs(dot(f0.v, f0.n)) < 1e-5);

  // 3. Backend optional spiral metadata consumed verbatim when present (including spiral_log_c & globular_cluster arm_count=0)
  const explicit = api3d.resolveClusterFrames3D(
    [{
      id: 7, label: "棒旋星系", cx: 0, cy: 0, cz: 0, count: 400,
      plane_u: [1, 0, 0], plane_v: [0, 0.8, 0.6], plane_normal: [0, -0.6, 0.8],
      morphology: "barred_spiral", arm_count: 2, winding_k: 3.1, spiral_log_c: 4.0, core_radius: 0.055, disk_radius: 0.34, spin_dir: -1, spin_speed: 0.035,
    }, {
      id: 8, label: "球状星团", cx: 0.4, cy: 0.1, cz: -0.2, count: 14,
      plane_u: [1, 0, 0], plane_v: [0, 1, 0], plane_normal: [0, 0, 1],
      morphology: "globular_cluster", arm_count: 0, winding_k: 1.0, spiral_log_c: 4.0, core_radius: 0.04, disk_radius: 0.12,
    }],
    null,
    0
  );
  assert.equal(explicit.frames[0].source, "backend");
  assert.equal(explicit.frames[0].morphology, "barred_spiral");
  assert.equal(explicit.frames[0].armCount, 2);
  assert.equal(explicit.frames[0].spiralLogC, 4.0);
  assert.equal(explicit.frames[0].spinDir, -1);
  assert.equal(explicit.frames[1].morphology, "globular_cluster");
  assert.equal(explicit.frames[1].armCount, 0);

  // 3b. MST Zero-Isolated-Cluster Guarantee: even when a cluster has ZERO cross-cluster knn_links, MST connects every cluster
  const isoClusters = [
    { id: 0, label: "星系A", cx: 0, cy: 0, cz: 0, radius: 0.2, count: 4 },
    { id: 1, label: "星系B", cx: 0.5, cy: 0, cz: 0, radius: 0.2, count: 4 },
    { id: 2, label: "星系C", cx: -0.5, cy: 0.2, cz: 0, radius: 0.2, count: 4 },
    { id: 3, label: "孤立球团D", cx: 0.9, cy: -0.4, cz: 0.3, radius: 0.12, count: 4 },
  ];
  const isoCols = { x: [], y: [], z: [], c: [] };
  for (const cl of isoClusters) {
    for (let k = 0; k < 4; k += 1) {
      isoCols.x.push(cl.cx + (k - 1.5) * 0.02);
      isoCols.y.push(cl.cy + ((k % 2) - 0.5) * 0.02);
      isoCols.z.push(cl.cz);
      isoCols.c.push(cl.id);
    }
  }
  const isoFrameInfo = api3d.resolveClusterFrames3D(isoClusters, isoCols, 16);
  const isoSilk = api3d.buildVectorSilkEdges3D(
    { count: 16, columns: isoCols, clusters: isoClusters, knn_links: [[0, 4, 0.88]] }, // ONLY A-B linked; C & D have 0 cross-links!
    null,
    isoFrameInfo,
    { isL: false, eco: false, isCr: false, isFoc: false, bri: 1.0, dim: false, hCl: null, selI: -1, hovI: -1, nbrs: [], colorway: "spectrum" },
    { palCol: () => [0.6, 0.8, 1], filCol: (c) => c, ptColor: () => [0.6, 0.8, 1], rgba4: (c, a) => [...c, a], acc3: [0.6, 0.8, 1] }
  );
  assert.equal(isoSilk.isolatedClusterCount, 0, "MST 必须保证 0 个孤立星团");
  assert.equal(isoSilk.connectedClusterCount, 4, "所有 4 个星团均须连入单一连通分量");
  assert.ok(isoSilk.bridgeCount >= 3, `4 个星团的最小生成树至少包含 3 条桥接游丝，实测 ${isoSilk.bridgeCount}`);

  // 4. 4-Way Curated Editorial & Observatory Presets (observatory DEFAULT / archival_ivory / spectrum / obsidian_gold + classic alias)
  const defTok = atlasView.readThemeTokens(null, "dark");
  const obsvTok = atlasView.readThemeTokens(null, "dark", "observatory");
  const ivoryTok = atlasView.readThemeTokens(null, "dark", "archival_ivory");
  const specTok = atlasView.readThemeTokens(null, "dark", "spectrum");
  const obsTok = atlasView.readThemeTokens(null, "dark", "obsidian_gold");
  const clsTok = atlasView.readThemeTokens(null, "dark", "classic");
  assert.equal(defTok.starColorway, "observatory", "默认画面风格应为「天文星表 · observatory」");
  assert.equal(obsvTok.starColorway, "observatory");
  assert.equal(ivoryTok.starColorway, "archival_ivory");
  assert.equal(ivoryTok.isLight, true, "宣纸图版必须强制激活浅色纸本舞台");
  assert.equal(ivoryTok.isArchivalIvory, true);
  assert.ok(ivoryTok.bg[0] >= 240 && ivoryTok.bg[1] >= 235 && ivoryTok.bg[2] <= 234, `宣纸图版底色应为温润暖宣纸 (#f4efe6)，实测 ${ivoryTok.bg}`);
  assert.equal(specTok.starColorway, "spectrum");
  assert.equal(obsTok.starColorway, "obsidian_gold");
  assert.equal(clsTok.starColorway, "observatory", "classic 历史别名应平滑映射至 observatory");
  assert.ok(obsTok.bg[0] <= 12 && obsTok.bg[1] <= 14 && obsTok.bg[2] <= 24, "鎏金星河深空底色应为纯正曜石黑");
  assert.ok(obsvTok.bg[0] <= 18 && obsvTok.bg[1] <= 19 && obsvTok.bg[2] <= 24, "天文星表深色底应为沉静暖黑曜石墨色");
  assert.notDeepEqual(obsTok.clusterPalette[2], specTok.clusterPalette[2], "鎏金星河与语义星彩应提供截然不同的视觉调色板");
  assert.notDeepEqual(obsvTok.clusterPalette[2], specTok.clusterPalette[2], "天文星表低饱和矿彩应区别于高彩语义星彩");
  assert.deepEqual(clsTok.clusterPalette[2], obsvTok.clusterPalette[2], "classic 别名应与 observatory 共用沉静矿彩调色板");

  const routeHtml = atlasView.renderProbeRouteChipsHtml({
    vector_score: 0.88,
    lexical_score: 0.64,
    graph_score: 0.52,
    person_weight: 75,
    final_score: 0.84,
  });
  assert.ok(routeHtml.includes("向量 88%") && routeHtml.includes("关键词 64%") && routeHtml.includes("图谱 52%") && routeHtml.includes("人物 75%"));

  const appJs = fs.readFileSync(APP_JS_PATH, "utf8");
  const peopleJs = fs.readFileSync(PEOPLE_JS_PATH, "utf8");
  const atlasCss = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  assert.ok(appJs.includes("data-locate-atlas-memory") && appJs.includes("在星图中定位"), "记忆卡片行应提供「在星图中定位」直达按钮");
  assert.ok(peopleJs.includes("atlas-card-jump") && peopleJs.includes("在星图中定位"), "人物卡片应提供「在星图中定位」直达入口");
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(atlasCss) && !atlasCss.includes("backdrop-filter:"), "atlas.css 必须保持零 #hex 与零 backdrop-filter:");
  assert.ok(fs.statSync(ATLAS_3D_PATH).size < 46080, `atlas-3d.js 必须严格 < 45 KiB，实测 ${fs.statSync(ATLAS_3D_PATH).size} B`);
});

test("Real Headless Chrome WebGL2 GPU E2E (10,353 nodes): Instanced Bezier Silk, Additive Needle Starlight, Procedural Spiral Dust, Dual-Kawase Bloom, Colorways, Zoom-LOD 0 Overlaps, Camera Memory & Disposal", async (t) => {
  let playwright = null;
  try {
    playwright = require("playwright");
  } catch (_) {
    t.skip("未安装 playwright，跳过真实 Headless Chrome WebGL2 GPU 验证");
    return;
  }

  if (SCREENSHOT_DIR) fs.mkdirSync(SCREENSHOT_DIR, { recursive: true });
  const saveShot = async (pageObj, fileName) => {
    if (SCREENSHOT_DIR) await pageObj.screenshot({ path: path.join(SCREENSHOT_DIR, fileName) });
  };
  const MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
  };

  // Run inside AstrBot-style sandboxed iframe (allow-scripts WITHOUT allow-same-origin!)
  const hostHtml = `<!doctype html><html lang="zh-CN"><head><meta charset="UTF-8"></head><body style="margin:0;height:100vh;background:#05070d"><iframe id="f" sandbox="allow-scripts" src="/harness.html" style="width:100%;height:100%;border:0"></iframe></body></html>`;

  const harnessHtml = `<!doctype html>
<html lang="zh-CN" data-theme="dark" data-palette="yuebai">
<head>
  <meta charset="UTF-8" />
  <link rel="stylesheet" href="./app.css" />
  <link rel="stylesheet" href="./atlas.css" />
</head>
<body>
  <div class="shell" id="shell">
    <aside class="rail" aria-label="主导航">
      <div class="rail-brand"><span class="brand-mark"></span><span class="brand-copy"><b>记忆面板</b><small>Memory Atlas</small></span></div>
    </aside>
    <main class="main" id="main">
      <header class="topbar">
        <div class="topbar-copy"><p class="eyebrow">Memory Companion</p><h1>记忆星图</h1><p class="topbar-hint">高维向量星海与知识关系星图</p></div>
      </header>
      <div class="content" id="content"></div>
    </main>
  </div>
  <div class="drawer" id="drawer" aria-hidden="true"><div class="drawer-head"><h3 id="drawerTitle"></h3><button id="drawerClose" type="button">×</button></div><div class="drawer-body" id="drawerBody"></div></div>
  <script>
    // Instrument WebGL2 shader compile/link/GL error monitoring BEFORE atlas-3d.js runs
    window.__GL_AUDIT__ = { shaderErrors: [], linkErrors: [], glErrors: [], contextLostCount: 0, instancedCalls: 0 };
    const origGetCtx = HTMLCanvasElement.prototype.getContext;
    HTMLCanvasElement.prototype.getContext = function (type, attrs) {
      const ctx = origGetCtx.call(this, type, attrs);
      if (type === "webgl2" && ctx && !ctx.__mcAudited) {
        ctx.__mcAudited = true;
        const origCompile = ctx.compileShader.bind(ctx);
        ctx.compileShader = function (sh) {
          origCompile(sh);
          if (!ctx.getShaderParameter(sh, ctx.COMPILE_STATUS)) {
            window.__GL_AUDIT__.shaderErrors.push(String(ctx.getShaderInfoLog(sh) || "compile fail"));
          }
        };
        const origLink = ctx.linkProgram.bind(ctx);
        ctx.linkProgram = function (p) {
          origLink(p);
          if (!ctx.getProgramParameter(p, ctx.LINK_STATUS)) {
            window.__GL_AUDIT__.linkErrors.push(String(ctx.getProgramInfoLog(p) || "link fail"));
          }
        };
        const origDrawInst = ctx.drawArraysInstanced.bind(ctx);
        ctx.drawArraysInstanced = function () {
          window.__GL_AUDIT__.instancedCalls += 1;
          return origDrawInst.apply(ctx, arguments);
        };
        const origGetExt = ctx.getExtension.bind(ctx);
        ctx.getExtension = function (name) {
          const ext = origGetExt(name);
          if (name === "WEBGL_lose_context" && ext && !ext.__mcWrapped) {
            ext.__mcWrapped = true;
            const origLose = ext.loseContext.bind(ext);
            ext.loseContext = function () {
              window.__GL_AUDIT__.contextLostCount += 1;
              return origLose();
            };
          }
          return ext;
        };
        window.__ACTIVE_GL__ = ctx;
      }
      return ctx;
    };
  </script>
  <script src="./atlas-view.js"></script>
  <script>
    (function () {
      // Deterministic PRNG for reproducible 10,353-node 16-galaxy astronomical spiral starfield
      let seed = 42015;
      const rand = () => {
        seed = (seed + 0x6d2b79f5) | 0;
        let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
        t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
        return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
      };
      const bell = () => (rand() + rand() + rand() - 1.5) * 0.6667;
      const norm3 = (v) => { const l = Math.hypot(v[0], v[1], v[2]) || 1; return [v[0]/l, v[1]/l, v[2]/l]; };
      const cross3 = (a, b) => [a[1]*b[2]-a[2]*b[1], a[2]*b[0]-a[0]*b[2], a[0]*b[1]-a[1]*b[0]];

      const TOTAL_NODES = 10353;
      const GALAXY_SPECS = [
        { label: "观星 · 天文", morph: "spiral_2", arms: 2, k: 3.5, count: 1480, pos: [0.0, 0.02, 0.0], r: 0.36, tilt: 0.62, az: 0.35 },
        { label: "器乐 · 协奏", morph: "barred_spiral", arms: 2, k: 3.1, count: 1120, pos: [-0.72, 0.24, 0.28], r: 0.31, tilt: 0.88, az: 1.42 },
        { label: "手冲 · 烘培", morph: "spiral_3", arms: 3, k: 3.3, count: 980, pos: [0.74, -0.18, 0.24], r: 0.29, tilt: 0.54, az: 2.35 },
        { label: "山海 · 纪行", morph: "flocculent_4", arms: 4, k: 2.6, count: 890, pos: [-0.46, -0.52, -0.34], r: 0.28, tilt: 1.05, az: 3.12 },
        { label: "胶片 · 光影", morph: "spiral_2", arms: 2, k: 3.4, count: 820, pos: [0.42, 0.54, -0.32], r: 0.27, tilt: 0.72, az: 4.08 },
        { label: "书海 · 随笔", morph: "ring", arms: 2, k: 2.8, count: 740, pos: [0.16, -0.58, 0.44], r: 0.25, tilt: 0.94, az: 5.10 },
        { label: "代码 · 架构", morph: "barred_spiral", arms: 2, k: 3.2, count: 680, pos: [-0.68, -0.06, -0.56], r: 0.25, tilt: 0.66, az: 0.95 },
        { label: "雨夜 · 灵感", morph: "spiral_3", arms: 3, k: 3.1, count: 620, pos: [0.68, 0.32, 0.54], r: 0.24, tilt: 1.12, az: 2.05 },
        { label: "园艺 · 四季", morph: "spiral_2", arms: 2, k: 3.0, count: 560, pos: [-0.20, 0.68, 0.38], r: 0.23, tilt: 0.58, az: 3.60 },
        { label: "茶叙 · 闲谈", morph: "flocculent_4", arms: 4, k: 2.5, count: 510, pos: [0.24, 0.14, -0.78], r: 0.22, tilt: 0.82, az: 4.65 },
        { label: "画室 · 色彩", morph: "spiral_2", arms: 2, k: 3.3, count: 460, pos: [-0.88, 0.44, -0.18], r: 0.21, tilt: 1.02, az: 5.55 },
        { label: "晨跑 · 节律", morph: "ring", arms: 2, k: 2.7, count: 410, pos: [0.92, -0.44, -0.22], r: 0.20, tilt: 0.74, az: 1.18 },
        { label: "厨房 · 烟火", morph: "spiral_3", arms: 3, k: 2.9, count: 360, pos: [-0.34, -0.72, 0.32], r: 0.19, tilt: 0.64, az: 2.85 },
        { label: "剧场 · 乐评", morph: "spiral_2", arms: 2, k: 3.1, count: 310, pos: [0.46, -0.48, -0.68], r: 0.18, tilt: 0.96, az: 4.18 },
        { label: "星轨 · 笔记", morph: "barred_spiral", arms: 2, k: 3.0, count: 253, pos: [-0.14, 0.38, 0.82], r: 0.17, tilt: 0.50, az: 0.52 },
        { label: "拾遗 · 星簇", morph: "globular", arms: 0, k: 1.5, count: 160, pos: [0.06, -0.16, 0.92], r: 0.13, tilt: 0.78, az: 1.88 },
      ];

      const clusters = [];
      const cols = { id: [], lbl: [], x: [], y: [], z: [], c: [], s: [], b: [], sess: [], p: [], t: [], d: [], w: [], em: [], ts: [], st: [] };
      const clusterNodeIndices = [];
      const baseTs = 1715000000;
      let gid = 0;

      for (let ci = 0; ci < GALAXY_SPECS.length; ci += 1) {
        const sp = GALAXY_SPECS[ci];
        const nVec = norm3([Math.sin(sp.tilt) * Math.cos(sp.az), Math.cos(sp.tilt), Math.sin(sp.tilt) * Math.sin(sp.az)]);
        const ref = Math.abs(nVec[1]) < 0.9 ? [0, 1, 0] : [1, 0, 0];
        const uVec = norm3(cross3(ref, nVec));
        const vVec = norm3(cross3(nVec, uVec));
        const spinDir = ci % 2 === 0 ? 1 : -1;
        clusters.push({
          id: ci,
          label: sp.label,
          cx: sp.pos[0], cy: sp.pos[1], cz: sp.pos[2],
          radius: sp.r, core_radius: sp.r * 0.16, disk_radius: sp.r,
          morphology: sp.morph, arm_count: sp.arms, winding_k: sp.k, spiral_log_c: 4.0,
          plane_u: uVec, plane_v: vVec, plane_normal: nVec,
          spin_dir: spinDir, spin_speed: 0.036,
          count: sp.count,
        });
        const idxs = [];
        for (let k = 0; k < sp.count; k += 1) {
          const isBulge = k < sp.count * 0.12;
          let lx = 0, ly = 0, lz = 0;
          if (sp.morph === "globular") {
            const rr = Math.pow(rand(), 1.4) * sp.r * 0.85;
            const th = rand() * Math.PI * 2;
            const cph = rand() * 2 - 1;
            const sph = Math.sqrt(Math.max(0, 1 - cph * cph));
            lx = rr * sph * Math.cos(th); ly = rr * sph * Math.sin(th); lz = rr * cph * 0.85;
          } else if (isBulge) {
            const uR = Math.pow(rand(), 1.7);
            const rr = uR * sp.r * 0.16;
            const th = rand() * Math.PI * 2;
            lx = Math.cos(th) * rr; ly = Math.sin(th) * rr;
            lz = bell() * sp.r * 0.085 * Math.exp(-uR * uR * 2.4);
          } else if (sp.morph === "ring") {
            const rn = Math.min(1.02, Math.max(0.25, 0.72 + bell() * 0.16));
            const rr = rn * sp.r;
            const th = rand() * Math.PI * 2;
            lx = Math.cos(th) * rr; ly = Math.sin(th) * rr;
            lz = bell() * sp.r * 0.032;
          } else {
            const armIdx = k % Math.max(2, sp.arms);
            const armBase = (armIdx * Math.PI * 2) / Math.max(2, sp.arms);
            const armStart = sp.morph === "barred_spiral" ? 0.28 : 0.16;
            const rArm = Math.pow(rand(), 0.88);
            const rn = armStart + (1 - armStart) * rArm;
            const rr = rn * sp.r;
            const jitterAmp = (sp.arms === 2 ? 0.085 : 0.11) + 0.16 * rArm;
            const theta = armBase + spinDir * sp.k * Math.log(1 + 4.0 * rArm) + bell() * jitterAmp;
            lx = Math.cos(theta) * rr; ly = Math.sin(theta) * rr;
            lz = bell() * sp.r * (0.030 + 0.08 * Math.exp(-4.0 * rn * rn));
          }
          const wx = sp.pos[0] + uVec[0] * lx + vVec[0] * ly + nVec[0] * lz;
          const wy = sp.pos[1] + uVec[1] * lx + vVec[1] * ly + nVec[1] * lz;
          const wz = sp.pos[2] + uVec[2] * lx + vVec[2] * ly + nVec[2] * lz;
          cols.id.push("mem_" + gid);
          cols.lbl.push(k < 4 ? sp.label + "核心星点 #" + (k + 1) : sp.label + "记忆片段 " + gid);
          cols.x.push(wx); cols.y.push(wy); cols.z.push(wz);
          cols.c.push(ci); cols.s.push(k % 2); cols.b.push(0); cols.sess.push(0); cols.p.push(0); cols.t.push(k % 2);
          cols.d.push(k < 2 ? 4 : (k < 18 ? 3 : 2));
          cols.w.push(k < 3 ? 95 : (isBulge ? 66 + (k % 24) : 28 + (k % 48)));
          cols.em.push(k % 7 === 0 ? 1 : 0);
          cols.ts.push(baseTs + (gid % 3600) * 8640);
          cols.st.push(0);
          idxs.push(gid);
          gid += 1;
        }
        clusterNodeIndices.push(idxs);
      }

      // Rich multi-strand inter-galaxy bridges (40+ pairs × 3 strands = 120+ bridges) + intra-galaxy constellation filaments (2,400+ links)
      const knnLinks = [];
      for (let ci = 0; ci < clusters.length; ci += 1) {
        const list = clusterNodeIndices[ci];
        const step = Math.max(1, Math.floor(list.length / 150));
        for (let i = 0; i < list.length - step * 3; i += step) {
          const a = list[i];
          const b = list[(i + step * 2) % list.length];
          const c2 = list[(i + step * 5) % list.length];
          knnLinks.push([a, b, 0.72 + (i % 20) * 0.012]);
          knnLinks.push([a, c2, 0.64 + (i % 15) * 0.015]);
        }
      }
      // Inter-galaxy semantic bridges across neighboring galaxy pairs (intentionally leave galaxy #15 with 0 cross-links so MST guarantees 0 isolated clusters!)
      for (let ci = 0; ci < clusters.length - 1; ci += 1) {
        for (let offset = 1; offset <= 3; offset += 1) {
          const cj = (ci + offset) % (clusters.length - 1);
          if (cj <= ci) continue;
          const la = clusterNodeIndices[ci], lb = clusterNodeIndices[cj];
          for (let s = 0; s < 3; s += 1) {
            const u = la[(s * 17 + ci * 3) % la.length];
            const v = lb[(s * 19 + cj * 5) % lb.length];
            knnLinks.push([u, v, 0.93 - offset * 0.04 - s * 0.03]);
          }
        }
      }

      const months = [];
      for (let m = 0; m < 6; m += 1) {
        months.push({ ym: "2026-0" + (m + 1), start_ts: baseTs + m * 2592000, end_ts: baseTs + (m + 1) * 2592000 - 1, count: Math.round(TOTAL_NODES / 6) });
      }

      const drawer = document.getElementById("drawer");
      window.__MC_ATLAS_HOST__ = {
        prefersReducedMotion: () => false,
        openDrawer: (title, _eyebrow, html) => {
          document.getElementById("drawerTitle").textContent = title || "";
          document.getElementById("drawerBody").innerHTML = html || "";
          drawer.classList.add("is-open");
        },
        closeDrawer: () => {
          drawer.classList.remove("is-open");
        },
        toast: () => {},
        apiGet: async (url) => {
          if (url.startsWith("/atlas/overview")) {
            return {
              ok: true,
              counts: { total_memories: TOTAL_NODES, embedded_memories: TOTAL_NODES, clusters: clusters.length, people: 24, topics: 48 },
              perf_tier: { tier: "high", effective_tier: "high", label: "高清画质", policy_fingerprint: "spiral-e2e-v15" },
              facets: { bots: [], people: [], sessions: [], types: ["episode", "fact"] },
            };
          }
          if (url.startsWith("/atlas/vector-space")) {
            return {
              ok: true, mode: "manifold", revision: 15, count: TOTAL_NODES,
              columns: cols, clusters, knn_links: knnLinks,
              timeline: { min_ts: baseTs, max_ts: baseTs + 6 * 2592000, months },
              scope_dict: ["private", "group"], type_dict: ["episode", "fact"],
              bot_dict: ["bot0"], session_dict: ["s0"], person_dict: [{ id: "u1", name: "星友" }], emotion_dict: ["none", "warm"],
            };
          }
          if (url.startsWith("/atlas/graph")) {
            const gNodes = [];
            const gEdges = [];
            const gComms = [];
            const commCenters = [
              [-0.78, 0.34, 0.08], [0.02, 0.42, -0.06], [0.76, 0.30, 0.10],
              [-0.68, -0.34, -0.08], [0.06, -0.36, 0.06], [0.72, -0.32, -0.04],
            ];
            const commNames = ["日常陪伴", "美食探店", "观星夜话", "游戏联机", "旅行计划", "音乐歌单"];
            const hubIds = [];
            for (let ci = 0; ci < commCenters.length; ci += 1) {
              const [cx, cy, cz] = commCenters[ci];
              const botId = "bot_" + ci;
              const personId = "person_" + ci;
              hubIds.push(personId);
              gNodes.push({ id: botId, node_type: "bot", label: commNames[ci], community: ci, degree: 48, person_weight: 95, x: cx, y: cy, z: cz });
              gNodes.push({ id: personId, node_type: "person", label: "好友" + commNames[ci].slice(0, 2), community: ci, degree: 36, person_weight: 84 - ci * 5, x: cx + 0.08, y: cy + 0.06, z: cz + 0.02 });
              gEdges.push({ source: botId, target: personId, weight: 3.5 });
              for (let ti = 0; ti < 4; ti += 1) {
                const tid = "topic_" + ci + "_" + ti;
                const ang = (ti * Math.PI) / 2 + ci * 0.4;
                gNodes.push({ id: tid, node_type: "topic", label: commNames[ci] + "·主题" + (ti + 1), community: ci, degree: 14, x: cx + Math.cos(ang) * 0.14, y: cy + Math.sin(ang) * 0.11, z: cz + (ti - 1.5) * 0.02 });
                gEdges.push({ source: personId, target: tid, weight: 2.0 });
              }
              // Dense 150-leaf mini-spiral per community (stress-tests zero pure-white additive hurricane blowout!)
              for (let mi = 0; mi < 150; mi += 1) {
                const mid = "gmem_" + ci + "_" + mi;
                const rArm = Math.pow((mi + 0.5) / 150, 0.85);
                const rLoc = 0.22 * (0.28 + 0.72 * Math.sqrt(rArm));
                const th = (mi % 2) * Math.PI + 2.6 * Math.log1p(4.0 * rArm) + (((mi * 37) % 100) / 100 - 0.5) * 0.42;
                gNodes.push({
                  id: mid, node_type: mi % 5 === 0 ? "cue" : "memory",
                  label: commNames[ci] + "记忆" + mi, community: ci, degree: 1,
                  x: cx + Math.cos(th) * rLoc, y: cy + Math.sin(th) * rLoc, z: cz + (((mi * 19) % 100) / 100 - 0.5) * 0.04,
                });
                gEdges.push({ source: personId, target: mid, weight: 1.0 });
              }
              gComms.push({ id: ci, label: commNames[ci], count: 156, cx, cy, cz });
            }
            for (let ci = 0; ci < hubIds.length - 1; ci += 1) {
              gEdges.push({ source: hubIds[ci], target: hubIds[ci + 1], weight: 1.8 });
            }
            return { ok: true, revision: 15, nodes: gNodes, edges: gEdges, communities: gComms };
          }
          if (url.startsWith("/atlas/probe")) {
            const hitIndices = [0, clusterNodeIndices[1][0], clusterNodeIndices[2][0], clusterNodeIndices[4][0], clusterNodeIndices[0][5]];
            return {
              ok: true, mode: "vector", dimension: 1024,
              probe_point: { x: 0.04, y: 0.06, z: 0.04 },
              hits: hitIndices.map((idx, rank) => ({
                rank: rank + 1,
                memory_id: cols.id[idx],
                snippet: cols.lbl[idx],
                score: 0.94 - rank * 0.06,
                final_score: 0.94 - rank * 0.06,
                vector_score: 0.92 - rank * 0.05,
                lexical_score: 0.78 - rank * 0.07,
                graph_score: 0.66 - rank * 0.06,
                person_weight: 82 - rank * 9,
                scope: "private",
                durability: rank === 0 ? "pinned" : "normal",
                x: cols.x[idx], y: cols.y[idx], z: cols.z[idx],
              })),
            };
          }
          if (url.startsWith("/memory?id=")) {
            const mid = decodeURIComponent(url.split("id=")[1] || "mem_0");
            return {
              ok: true,
              memory: {
                id: mid, content: "星河观测笔记：高维语义螺旋星系实测样本",
                canonical_summary: "语义螺旋星系观测笔记",
                scope: "private", memory_type: "fact", durability: "pinned",
                importance: 0.92, confidence: 0.95, tags: ["天文", "星轨"],
              },
            };
          }
          if (url.startsWith("/ui-preferences")) return { ok: true, data: {} };
          return { ok: true };
        },
        apiPost: async () => ({ ok: true }),
      };

      window.__MOUNT_ATLAS__ = () => {
        const host = document.getElementById("content");
        host.innerHTML = "";
        // Mirror real legacy.html + app.js: mount <section id="atlasRoot"> inside an anonymous <div> child of #content.content
        const wrapper = document.createElement("div");
        wrapper.innerHTML = window.MemoryAtlasView.render();
        host.appendChild(wrapper);
        window.__CTRL__ = window.MemoryAtlasView.mount(wrapper, { tab: "vector", dim: "3d" });
      };
      window.__UNMOUNT_ATLAS__ = () => {
        if (window.__CTRL__ && typeof window.__CTRL__.dispose === "function") {
          window.__CTRL__.dispose();
          window.__CTRL__ = null;
        }
      };
      window.__MOUNT_ATLAS__();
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

  // Prefer hardware GPU ANGLE on Windows when available; fall back cleanly to SwiftShader WebGL2
  let browser = null;
  let gpuBackend = "hardware-angle";
  try {
    browser = await playwright.chromium.launch({
      headless: true,
      args: ["--disable-dev-shm-usage", "--use-gl=angle", "--enable-webgl", "--ignore-gpu-blocklist"],
    });
  } catch (_) {
    gpuBackend = "swiftshader";
    browser = await playwright.chromium.launch({
      headless: true,
      args: ["--disable-dev-shm-usage", "--use-gl=angle", "--use-angle=swiftshader"],
    });
  }
  t.after(async () => {
    if (browser) await browser.close();
    await new Promise((resolve) => server.close(resolve));
  });

  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1.5 });
  const page = await ctx.newPage();
  const pageErrors = [];
  const consoleErrors = [];
  page.on("pageerror", (e) => pageErrors.push(e.stack || e.message));
  page.on("console", (m) => { if (m.type() === "error") consoleErrors.push(m.text()); });

  await page.goto(`${baseUrl}/host.html`, { waitUntil: "networkidle" });
  const frame = await (await page.waitForSelector("#f")).contentFrame();
  await frame.waitForSelector("#atlasRoot");
  await frame.waitForFunction(() => {
    const st = window.__CTRL__ && window.__CTRL__.getState();
    return st && st.dimMode === "3d" && st.renderer3d && st.renderer3d.getRenderStats().pointCount === 10353;
  }, { timeout: 15000 });

  // Wait a few frames for initial HDR render + HUD labels to settle cleanly
  await frame.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(r)))));

  // Helper: strict non-collapse (>=480px) + 0px bottom HUD clipping & 36px baseline alignment check across viewports
  const assertZeroBottomClipping = async (label) => {
    const geom = await frame.evaluate(() => {
      const vpH = window.innerHeight;
      const content = document.getElementById("content");
      const root = document.getElementById("atlasRoot");
      const wrapper = root ? root.parentElement : null;
      const stage = document.getElementById("atlasStage");
      const canvas3d = document.getElementById("atlasCanvas3d");
      const hudBottom = document.querySelector(".atlas-hud-bottom");
      const tel = document.querySelector(".atlas-telemetry-bar");
      const dock = document.querySelector(".atlas-dock-bar");
      const r = (el) => (el ? el.getBoundingClientRect() : null);
      const cr = r(content), wr = r(wrapper), rr = r(root), sr = r(stage), c3r = r(canvas3d), hr = r(hudBottom), tr = r(tel), dr = r(dock);
      return {
        vpH,
        contentBottom: cr ? cr.bottom : -1,
        wrapperHeight: wr ? wr.height : -1,
        rootHeight: rr ? rr.height : -1,
        stageHeight: sr ? sr.height : -1,
        canvas3dHeight: c3r ? c3r.height : -1,
        rootBottom: rr ? rr.bottom : -1,
        hudBottom: hr ? hr.bottom : -1,
        telBottom: tr ? tr.bottom : -1,
        telHeight: tr ? tr.height : -1,
        dockBottom: dr ? dr.bottom : -1,
        dockHeight: dr ? dr.height : -1,
      };
    });
    assert.ok(geom.wrapperHeight >= 480, `[${label}] 匿名外层 <div> 不得塌缩为 0px，实测 height=${geom.wrapperHeight}`);
    assert.ok(geom.rootHeight >= 480, `[${label}] #atlasRoot 高度必须 >= 480px（严禁 0px 塌缩），实测 ${geom.rootHeight}`);
    assert.ok(geom.stageHeight >= 480, `[${label}] #atlasStage 高度必须 >= 480px（严禁 0px 塌缩），实测 ${geom.stageHeight}`);
    assert.ok(geom.canvas3dHeight >= 480, `[${label}] #atlasCanvas3d 高度必须 >= 480px（严禁 0px 塌缩），实测 ${geom.canvas3dHeight}`);
    assert.ok(geom.rootBottom <= geom.vpH + 0.5, `[${label}] atlas-root 不得超出视口底边: rootBottom=${geom.rootBottom} vpH=${geom.vpH}`);
    assert.ok(geom.rootBottom <= geom.contentBottom + 0.5, `[${label}] atlas-root 不得超出 .content 裁切盒: rootBottom=${geom.rootBottom} contentBottom=${geom.contentBottom}`);
    assert.ok(geom.hudBottom <= geom.vpH - 8, `[${label}] .atlas-hud-bottom 必须满足 bottom <= viewportHeight - 8: hudBottom=${geom.hudBottom} vpH=${geom.vpH}`);
    assert.ok(geom.hudBottom <= geom.rootBottom - 6, `[${label}] 底部 HUD 必须完整可见且 0px 裁切: hudBottom=${geom.hudBottom} rootBottom=${geom.rootBottom}`);
    assert.ok(geom.telBottom <= geom.vpH && geom.dockBottom <= geom.vpH, `[${label}] 遥测条与控制坞必须 100% 在视口内: telBottom=${geom.telBottom} dockBottom=${geom.dockBottom} vpH=${geom.vpH}`);
    assert.ok(Math.abs(geom.telBottom - geom.dockBottom) <= 1.5, `[${label}] 遥测条与控制坞底边必须严格齐平: tel=${geom.telBottom} dock=${geom.dockBottom}`);
    return geom;
  };

  // 1. Verify Default Dark 「语义星彩 · Semantic Spectrum」 + MST 0 Disconnected Clusters + Instanced Bezier Silk + Dust + Bloom + 0px Bottom Clipping (1440x900)
  const clip1440 = await assertZeroBottomClipping("1440x900");
  const darkCheck = await frame.evaluate(() => {
    const st = window.__CTRL__.getState();
    const stats = st.renderer3d.getRenderStats();
    const gl = window.__ACTIVE_GL__;
    const glErr = gl ? gl.getError() : -1;
    const rendererStr = gl ? gl.getParameter(gl.RENDERER) : "unknown";
    const labels = st.renderer3d.getVisibleLabels();
    return {
      stats,
      glErr,
      rendererStr,
      audit: window.__GL_AUDIT__,
      labels,
    };
  });

  assert.deepEqual(darkCheck.audit.shaderErrors, [], `WebGL2 着色器编译不得有任何错误: ${darkCheck.audit.shaderErrors.join("; ")}`);
  assert.deepEqual(darkCheck.audit.linkErrors, [], `WebGL2 着色器链接不得有任何错误: ${darkCheck.audit.linkErrors.join("; ")}`);
  assert.equal(darkCheck.glErr, 0, `gl.getError() 必须为 0 (NO_ERROR)，实测 ${darkCheck.glErr}`);
  assert.equal(darkCheck.stats.pointCount, 10353, "必须完整渲染 10,353 颗记忆星点");
  assert.equal(darkCheck.stats.drawMode, "instanced_bezier", "必须启用 WebGL2 drawArraysInstanced 解析贝塞尔丝带通路");
  assert.ok(darkCheck.audit.instancedCalls >= 1 && darkCheck.stats.instancedDrawCalls >= 1, "真实 WebGL2 帧必须实际调用 gl.drawArraysInstanced");
  assert.equal(darkCheck.stats.isolatedClusterCount, 0, `MST 必须保证 0 个孤立星团，实测 ${darkCheck.stats.isolatedClusterCount}`);
  assert.equal(darkCheck.stats.connectedClusterCount, 16, `全部 16 个星系必须连通，实测 ${darkCheck.stats.connectedClusterCount}`);
  assert.ok(darkCheck.stats.bridgeCount >= 15 && darkCheck.stats.bridgeCount <= 60, `全景星系间游丝桥应精炼受控 [15, 60] 条，实测 ${darkCheck.stats.bridgeCount}`);
  assert.ok(darkCheck.stats.filamentCount >= 500, `星系内部微细星座丝应 >= 500 条，实测 ${darkCheck.stats.filamentCount}`);
  assert.deepEqual(darkCheck.stats.segments, { bridge: 36, filament: 20, focus: 48 }, "解析贝塞尔模板分段数应为 36/20/48（零 segs<=6 折线锯齿）");
  assert.ok(darkCheck.stats.dustCount >= 6000 && darkCheck.stats.dustCount <= 16000, `程序化旋臂星尘微粒数应在 [6000, 16000]，实测 ${darkCheck.stats.dustCount}`);
  assert.equal(darkCheck.stats.blendMode, "alpha", "天文星表深色画布应使用非加法 Porter-Duff 透明混合彻底杜绝纯白过曝");
  assert.equal(darkCheck.stats.starColorway, "observatory", "默认画面风格应为「天文星表 · observatory」");
  assert.equal(darkCheck.stats.bloomActive, false, "天文星表应彻底旁路 Kawase Bloom 避免移动端高密星团白糊");
  assert.equal(darkCheck.stats.bloomStrength, 0, "天文星表默认 HDR Bloom 强度必须严格为 0");
  assert.equal(darkCheck.stats.spikeStrength, 0, "天文星表默认四向衍射星芒必须为 0（锐利星点零眩光）");
  assert.equal(countLabelOverlaps(darkCheck.labels), 0, "全景 Zoom-LOD 标签碰撞重叠数必须严格为 0");

  await saveShot(page, "01_dark_observatory_default_1440x900.png");

  // 1a. Light-host ([data-theme="light"]) 3D Observatory sky isolation: deep velvety cosmos (RGB < 22, NEVER smoky #3e3f46) + 0.000% blowout!
  const lightHost3dCheck = await frame.evaluate(async () => {
    const htmlEl = document.documentElement;
    const prevTheme = htmlEl.dataset.theme;
    htmlEl.dataset.theme = "light";
    await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
    const st = window.__CTRL__.getState();
    const eng = st.renderer3d;
    eng.render(performance.now());
    const rootBg = getComputedStyle(document.getElementById("atlasRoot")).backgroundColor;
    const c3 = document.getElementById("atlasCanvas3d");
    const tmp = document.createElement("canvas");
    tmp.width = 240; tmp.height = 150;
    const g2 = tmp.getContext("2d");
    // Paint bright light-host color underneath to verify opaque deep WebGL2 cosmos prevents ANY bleed-through!
    g2.fillStyle = "rgb(238,241,247)";
    g2.fillRect(0, 0, tmp.width, tmp.height);
    g2.drawImage(c3, 0, 0, tmp.width, tmp.height);
    const data = g2.getImageData(0, 0, tmp.width, tmp.height).data;
    const rs = [], gs = [], bs = [];
    let pureWhite = 0;
    for (let i = 0; i < data.length; i += 4) {
      const r = data[i], g = data[i + 1], b = data[i + 2];
      rs.push(r); gs.push(g); bs.push(b);
      if (r >= 248 && g >= 248 && b >= 248) pureWhite += 1;
    }
    rs.sort((a, b) => a - b); gs.sort((a, b) => a - b); bs.sort((a, b) => a - b);
    const mid = Math.floor(rs.length * 0.35);
    htmlEl.dataset.theme = prevTheme;
    await new Promise((r) => requestAnimationFrame(r));
    return {
      rootBg,
      skyRgb: [rs[mid], gs[mid], bs[mid]],
      whiteRatio: pureWhite / Math.max(1, rs.length),
      glErr: window.__ACTIVE_GL__ ? window.__ACTIVE_GL__.getError() : 0,
    };
  });
  assert.equal(lightHost3dCheck.glErr, 0, "浅色宿主下 3D 天文星表渲染 gl.getError() 必须为 0");
  assert.equal(lightHost3dCheck.rootBg, "rgb(5, 7, 13)", `浅色宿主下 .atlas-root 深空底色必须锁定 rgb(5, 7, 13)，实测 ${lightHost3dCheck.rootBg}`);
  assert.ok(
    lightHost3dCheck.skyRgb[0] < 22 && lightHost3dCheck.skyRgb[1] < 22 && lightHost3dCheck.skyRgb[2] < 22,
    `浅色宿主下 3D 深空背景必须保持纯正深空 RGB < 22（严禁灰蒙蒙 #3e3f46），实测 ${JSON.stringify(lightHost3dCheck.skyRgb)}`
  );
  assert.equal(lightHost3dCheck.whiteRatio, 0, `浅色宿主下 3D 天文星表纯白过曝必须严格 0.0000%，实测 ${(lightHost3dCheck.whiteRatio * 100).toFixed(4)}%`);

  // 1b. Laptop DPI 1280x620 viewport: assert strict 0px bottom HUD clipping!
  await page.setViewportSize({ width: 1280, height: 620 });
  await frame.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(r)))));
  const clip1280 = await assertZeroBottomClipping("1280x620-laptop-dpi");
  await saveShot(page, "02_laptop_1280x620_zero_clip.png");
  t.diagnostic(`Bottom HUD clipping audit: 1440x900 hudBottom=${clip1440.hudBottom.toFixed(1)}/${clip1440.vpH} | 1280x620 hudBottom=${clip1280.hudBottom.toFixed(1)}/${clip1280.vpH} (0px clipped!)`);

  // 1c. Mobile 390x844 (语义 + 3D & 图谱 + 3D) + Desktop 1440x900 (图谱 + 3D): zero pure-white hurricane blowout & <=6 non-overlapping labels!
  const sampleCanvasBlowout = async () => frame.evaluate(() => {
    const st = window.__CTRL__.getState();
    const eng = st.renderer3d;
    const c3 = document.getElementById("atlasCanvas3d");
    eng.render(performance.now());
    const tmp = document.createElement("canvas");
    tmp.width = Math.max(1, Math.min(320, c3.width));
    tmp.height = Math.max(1, Math.min(320, c3.height));
    const g2 = tmp.getContext("2d");
    g2.fillStyle = "rgb(13,14,17)";
    g2.fillRect(0, 0, tmp.width, tmp.height);
    g2.drawImage(c3, 0, 0, tmp.width, tmp.height);
    const data = g2.getImageData(0, 0, tmp.width, tmp.height).data;
    const total = tmp.width * tmp.height;
    let pureWhite = 0;
    let luminous = 0;
    for (let i = 0; i < data.length; i += 4) {
      const r = data[i], g = data[i + 1], b = data[i + 2];
      if (r >= 248 && g >= 248 && b >= 248) pureWhite += 1;
      if (r > 36 || g > 36 || b > 36) luminous += 1;
    }
    return {
      total,
      pureWhite,
      whiteRatio: pureWhite / Math.max(1, total),
      luminous,
      stats: eng.getRenderStats(),
      labels: eng.getVisibleLabels(),
      glErr: window.__ACTIVE_GL__ ? window.__ACTIVE_GL__.getError() : 0,
    };
  });

  await page.setViewportSize({ width: 390, height: 844 });
  await frame.waitForTimeout(120);
  await frame.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(r)))));
  const mobileVec = await sampleCanvasBlowout();
  assert.equal(mobileVec.glErr, 0, "移动端 390x844 语义 + 3D gl.getError() 必须为 0");
  assert.equal(countLabelOverlaps(mobileVec.labels), 0, "移动端 390x844 语义 + 3D 标签重叠数必须为 0");
  assert.ok(mobileVec.labels.length <= 6, `移动端 390x844 语义 + 3D 标签数量必须收敛 <= 6，实测 ${mobileVec.labels.length}`);
  assert.ok(mobileVec.whiteRatio < 0.005, `移动端 390x844 语义 + 3D 不得出现纯白过曝斑块，实测 ${(mobileVec.whiteRatio * 100).toFixed(3)}%`);
  await saveShot(page, "08_mobile_390x844_vector_3d.png");

  // Switch to 图谱 + 3D on mobile 390x844 (dense 936-node 6-community spiral constellations!)
  await frame.locator('button[data-atlas-mode="graph"]').click();
  await frame.waitForFunction(() => {
    const st = window.__CTRL__ && window.__CTRL__.getState();
    return st && st.viewMode === "graph" && st.renderer3d && st.renderer3d.getRenderStats().pointCount >= 900;
  }, { timeout: 10000 });
  await frame.waitForTimeout(160);
  await frame.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(r)))));
  const mobileGraph = await sampleCanvasBlowout();
  assert.equal(mobileGraph.glErr, 0, "移动端 390x844 图谱 + 3D gl.getError() 必须为 0");
  assert.equal(mobileGraph.stats.blendMode, "alpha", "图谱 + 3D 天文星表必须保持非加法 Porter-Duff 混合");
  assert.equal(mobileGraph.stats.bloomActive, false, "图谱 + 3D 天文星表必须禁用 Kawase Bloom");
  assert.equal(countLabelOverlaps(mobileGraph.labels), 0, "移动端 390x844 图谱 + 3D 枢纽标签碰撞重叠数必须严格为 0");
  assert.ok(mobileGraph.labels.length >= 1 && mobileGraph.labels.length <= 6, `移动端 390x844 图谱 + 3D 标签数量必须在 [1, 6]，实测 ${mobileGraph.labels.length}`);
  assert.ok(mobileGraph.luminous >= 40, `移动端 390x844 图谱 + 3D 应渲染清晰可见的矿彩星团，实测亮像素 ${mobileGraph.luminous}`);
  assert.ok(mobileGraph.whiteRatio < 0.005, `移动端 390x844 图谱 + 3D 严禁出现纯白飓风过曝，实测纯白占比 ${(mobileGraph.whiteRatio * 100).toFixed(3)}%`);
  await saveShot(page, "09_mobile_390x844_graph_3d.png");

  // Verify Desktop 1440x900 图谱 + 3D as well!
  await page.setViewportSize({ width: 1440, height: 900 });
  await frame.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(r)))));
  const desktopGraph = await sampleCanvasBlowout();
  assert.equal(desktopGraph.glErr, 0, "桌面端 1440x900 图谱 + 3D gl.getError() 必须为 0");
  assert.equal(countLabelOverlaps(desktopGraph.labels), 0, "桌面端 1440x900 图谱 + 3D 标签重叠数必须为 0");
  assert.ok(desktopGraph.whiteRatio < 0.005, `桌面端 1440x900 图谱 + 3D 不得出现纯白过曝，实测 ${(desktopGraph.whiteRatio * 100).toFixed(3)}%`);
  await saveShot(page, "10_desktop_1440x900_graph_3d.png");
  t.diagnostic(`Blowout & Mobile Label Audit: mobileVec white=${(mobileVec.whiteRatio * 100).toFixed(3)}% lbls=${mobileVec.labels.length} | mobileGraph white=${(mobileGraph.whiteRatio * 100).toFixed(3)}% lbls=${mobileGraph.labels.length} lum=${mobileGraph.luminous} | desktopGraph white=${(desktopGraph.whiteRatio * 100).toFixed(3)}% lbls=${desktopGraph.labels.length}`);

  // Switch back to 语义 + 3D for interactive orbit FPS, zoom, probe, and preset checks
  await frame.locator('button[data-atlas-mode="vector"]').click();
  await frame.waitForFunction(() => {
    const st = window.__CTRL__ && window.__CTRL__.getState();
    return st && st.viewMode === "vector" && st.renderer3d && st.renderer3d.getRenderStats().pointCount === 10353;
  }, { timeout: 10000 });
  await frame.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));

  // 2. Measure Interactive Orbit FPS on 10,353 nodes + GPU dust + instanced silk + Dual-Kawase Bloom
  const orbitBench = await frame.evaluate(() => new Promise((resolve) => {
    const st = window.__CTRL__.getState();
    const eng = st.renderer3d;
    const frameDeltas = [];
    let last = performance.now();
    let idx = 0;
    function step(now) {
      eng.nudgeOrbit(0.035, 0.004 * Math.sin(idx * 0.25), 1.0);
      eng.render(now);
      if (idx > 0) frameDeltas.push(now - last);
      last = now;
      idx += 1;
      if (idx <= 28) requestAnimationFrame(step);
      else {
        frameDeltas.sort((a, b) => a - b);
        const avgMs = frameDeltas.reduce((s, v) => s + v, 0) / frameDeltas.length;
        const p50Ms = frameDeltas[Math.floor(frameDeltas.length * 0.5)];
        const fps = 1000 / Math.max(1, avgMs);
        resolve({ avgMs, p50Ms, fps, samples: frameDeltas.length, glErr: window.__ACTIVE_GL__ ? window.__ACTIVE_GL__.getError() : 0 });
      }
    }
    requestAnimationFrame(step);
  }));
  assert.equal(orbitBench.glErr, 0, "连续 3D 旋转交互后 gl.getError() 必须仍为 0");
  t.diagnostic(`WebGL2 10,353-node Interactive Orbit (${gpuBackend} / ${darkCheck.rendererStr}): avg=${orbitBench.avgMs.toFixed(2)}ms/frame, p50=${orbitBench.p50Ms.toFixed(2)}ms, FPS=${orbitBench.fps.toFixed(1)}`);

  // 3. Galaxy Proximity Zoom + Zoom-LOD 0 Overlaps + Selection 1-Hop/2-Hop Ignition + Camera Memory Return
  await frame.evaluate(() => {
    const st = window.__CTRL__.getState();
    const eng = st.renderer3d;
    eng.flyTo(0, 0.02, 0, 3.6, { durationMs: 1, savePrev: true });
    eng.render(performance.now() + 50);
    eng.render(performance.now() + 120);
    eng.render(performance.now() + 240);
  });
  await frame.waitForTimeout(120);
  const zoomCheck = await frame.evaluate(() => {
    const st = window.__CTRL__.getState();
    const eng = st.renderer3d;
    const labels = eng.getVisibleLabels();
    const orb = eng.getOrbitState();
    return { labels, dist: orb.distance, savedVantage: orb.savedVantage };
  });
  assert.ok(zoomCheck.dist < 1.35, `拉近星系后相机距离应 < 1.35，实测 ${zoomCheck.dist.toFixed(2)}`);
  assert.equal(zoomCheck.savedVantage, true, "飞入星系时应自动记录相机全景记忆点");
  assert.equal(countLabelOverlaps(zoomCheck.labels), 0, "星系近景 Zoom-LOD 标签碰撞重叠数必须严格为 0");
  await saveShot(page, "03_dark_spectrum_zoom_filaments.png");

  // Camera Memory Return: restore back to saved panorama vantage cleanly
  const camReturn = await frame.evaluate(() => {
    const eng = window.__CTRL__.getState().renderer3d;
    const beforeD = eng.getOrbitState().distance;
    const restored = eng.restoreCameraVantage(false);
    eng.render(performance.now() + 300);
    const afterD = eng.getOrbitState().distance;
    return { beforeD, afterD, restored, hasSavedAfter: eng.hasSavedCameraVantage() };
  });
  assert.equal(camReturn.restored, true, "点击空白深空应触发相机记忆平滑归位");
  assert.ok(camReturn.afterD > camReturn.beforeD + 1.2, `归位后相机应回到全景距离，before=${camReturn.beforeD.toFixed(2)} after=${camReturn.afterD.toFixed(2)}`);
  assert.equal(camReturn.hasSavedAfter, false);

  // 4. 3D Semantic Probe Multi-Route Score Breakdown Chips (向量 / 关键词 / 图谱 / 人物) + Golden HDR Rays
  await frame.locator("#atlasProbeInput").fill("观星与天文星轨");
  await frame.locator("#atlasProbeBtn").click();
  await frame.waitForSelector("#atlasProbePanel:not([hidden])");
  await frame.waitForTimeout(140);
  const probeCheck = await frame.evaluate(() => {
    const st = window.__CTRL__.getState();
    const panelHtml = document.getElementById("atlasProbeList").innerHTML;
    const stats = st.renderer3d.getRenderStats();
    return { panelHtml, focusCurveCount: stats.focusCurveCount };
  });
  assert.ok(probeCheck.panelHtml.includes("向量 ") && probeCheck.panelHtml.includes("关键词 ") && probeCheck.panelHtml.includes("图谱 ") && probeCheck.panelHtml.includes("人物 "), "3D 探针浮动检视卡应透明展示向量/关键词/图谱/人物四路得分微标");
  assert.ok(probeCheck.focusCurveCount >= 5, `探针命中应点亮高分段 (T=48) 鎏金星光射线，实测 ${probeCheck.focusCurveCount}`);
  await saveShot(page, "04_dark_probe_multiroute_rays.png");
  await frame.locator("#atlasProbeClearBtn").click();

  // 5. Instant 1-Click Switch across all 4 Curated Presets: 「鎏金星河 · obsidian_gold」, 「语义星彩 · spectrum」 & 「宣纸图版 · archival_ivory」
  await frame.locator("#atlasViewMenuToggle").click();
  await frame.waitForSelector("#atlasViewPopover:not([hidden])");
  await frame.locator('button[data-atlas-colorway="obsidian_gold"]').click();
  await frame.waitForTimeout(120);
  const obsCheck = await frame.evaluate(() => {
    const st = window.__CTRL__.getState();
    const stats = st.renderer3d.getRenderStats();
    return {
      colorway: st.starColorway,
      stats,
      ariaChecked: document.querySelector('button[data-atlas-colorway="obsidian_gold"]').getAttribute("aria-checked"),
      labels: st.renderer3d.getVisibleLabels(),
    };
  });
  assert.equal(obsCheck.colorway, "obsidian_gold");
  assert.equal(obsCheck.stats.starColorway, "obsidian_gold");
  assert.equal(obsCheck.stats.blendMode, "additive");
  assert.equal(obsCheck.stats.bloomActive, true);
  assert.ok(obsCheck.stats.spikeStrength > 0.5, "鎏金星河应开启克制四向星芒");
  assert.ok(obsCheck.stats.dustCount >= 6000, "鎏金星河模式应启用程序化旋臂星尘");
  assert.equal(obsCheck.ariaChecked, "true");
  assert.equal(countLabelOverlaps(obsCheck.labels), 0);
  await saveShot(page, "05_dark_obsidian_gold_10353.png");

  // 5b. Switch to 「语义星彩 · spectrum」: tempered multi-hue clusters, restrained spikeStrength & bloom
  await frame.locator('button[data-atlas-colorway="spectrum"]').click();
  await frame.waitForTimeout(120);
  const specCheck = await frame.evaluate(() => {
    const st = window.__CTRL__.getState();
    const stats = st.renderer3d.getRenderStats();
    return {
      colorway: st.starColorway,
      stats,
      ariaChecked: document.querySelector('button[data-atlas-colorway="spectrum"]').getAttribute("aria-checked"),
      labels: st.renderer3d.getVisibleLabels(),
    };
  });
  assert.equal(specCheck.colorway, "spectrum");
  assert.equal(specCheck.stats.starColorway, "spectrum");
  assert.equal(specCheck.stats.blendMode, "additive");
  assert.equal(specCheck.stats.bloomActive, true);
  assert.ok(specCheck.stats.spikeStrength > 0 && specCheck.stats.spikeStrength < obsCheck.stats.spikeStrength, "语义星彩衍射星芒应弱于鎏金星河");
  assert.equal(specCheck.ariaChecked, "true");
  assert.equal(countLabelOverlaps(specCheck.labels), 0);

  // 5c. Switch to 「宣纸图版 · archival_ivory」: warm paper plate, Porter-Duff alpha, 0 bloom, 0 spikes, 0 additive dust!
  await frame.locator('button[data-atlas-colorway="archival_ivory"]').click();
  await frame.waitForTimeout(120);
  const ivoryCheck = await frame.evaluate(() => {
    const st = window.__CTRL__.getState();
    const stats = st.renderer3d.getRenderStats();
    return {
      colorway: st.starColorway,
      stageTheme: st.stageTheme,
      stats,
      ariaChecked: document.querySelector('button[data-atlas-colorway="archival_ivory"]').getAttribute("aria-checked"),
      labels: st.renderer3d.getVisibleLabels(),
      glErr: window.__ACTIVE_GL__ ? window.__ACTIVE_GL__.getError() : 0,
    };
  });
  assert.equal(ivoryCheck.colorway, "archival_ivory");
  assert.equal(ivoryCheck.stageTheme, "light", "宣纸图版必须自动切换至浅色纸本舞台");
  assert.equal(ivoryCheck.stats.starColorway, "archival_ivory");
  assert.equal(ivoryCheck.stats.blendMode, "alpha", "宣纸图版必须使用非加法 Porter-Duff 透明混合防止浅底泛白");
  assert.equal(ivoryCheck.stats.bloomActive, false, "宣纸图版必须严格零 Bloom 辉光");
  assert.equal(ivoryCheck.stats.spikeStrength, 0, "宣纸图版必须零四向星芒");
  assert.equal(ivoryCheck.stats.dustCount, 0, "宣纸图版必须关闭加法星尘");
  assert.equal(ivoryCheck.ariaChecked, "true");
  assert.equal(ivoryCheck.glErr, 0);
  assert.equal(countLabelOverlaps(ivoryCheck.labels), 0);
  await frame.locator("#atlasViewMenuToggle").click();
  await saveShot(page, "06_archival_ivory_plate_10353.png");

  // 6. Toggle stage button from Archival Ivory back to Dark Observatory -> then Light Porcelain cleanly
  await frame.locator("#atlasStageThemeBtn").click();
  await frame.waitForTimeout(100);
  await frame.locator("#atlasStageThemeBtn").click();
  await frame.waitForTimeout(120);
  const lightCheck = await frame.evaluate(() => {
    const st = window.__CTRL__.getState();
    const stats = st.renderer3d.getRenderStats();
    return { stageTheme: st.stageTheme, blendMode: stats.blendMode, bloomActive: stats.bloomActive, labels: st.renderer3d.getVisibleLabels() };
  });
  assert.equal(lightCheck.stageTheme, "light");
  assert.equal(lightCheck.blendMode, "alpha", "浅色画布必须自动切回精细 Porter-Duff 混合");
  assert.equal(lightCheck.bloomActive, false, "浅色画布必须自动旁路 HDR Bloom");
  assert.equal(countLabelOverlaps(lightCheck.labels), 0, "浅色画布标签重叠数必须为 0");
  await saveShot(page, "07_light_porcelain_watercolor_10353.png");

  // 7. Clean WebGL Context Disposal on 2D Switch & Tab Unmount + Re-Mount Persistence (Sandboxed iframe!)
  await frame.locator('[data-atlas-dim="2d"]').click();
  await frame.waitForTimeout(80);
  const after2d = await frame.evaluate(() => ({
    dim: window.__CTRL__.getState().dimMode,
    renderer3d: window.__CTRL__.getState().renderer3d,
    lostCount: window.__GL_AUDIT__.contextLostCount,
  }));
  assert.equal(after2d.dim, "2d");
  assert.equal(after2d.renderer3d, null, "切回 2D 时必须彻底释放 3D 引擎引用");
  assert.ok(after2d.lostCount >= 1, "离开 3D 或切出页面时必须调用 WEBGL_lose_context 释放显存");

  // Re-enter 3D -> select non-default archival_ivory -> unmount completely -> re-mount inside sandboxed iframe -> retains archival_ivory & light stage via memory fallback!
  await frame.locator('[data-atlas-dim="3d"]').click();
  await frame.waitForFunction(() => window.__CTRL__ && window.__CTRL__.getState().renderer3d);
  await frame.locator("#atlasViewMenuToggle").click();
  await frame.waitForSelector("#atlasViewPopover:not([hidden])");
  await frame.locator('button[data-atlas-colorway="archival_ivory"]').click();
  await frame.waitForTimeout(80);
  await frame.evaluate(() => {
    window.__UNMOUNT_ATLAS__();
    window.__MOUNT_ATLAS__();
  });
  await frame.waitForFunction(() => window.__CTRL__ && window.__CTRL__.getState().renderer3d);
  const afterRemount = await frame.evaluate(() => ({
    colorway: window.__CTRL__.getState().starColorway,
    stageTheme: window.__CTRL__.getState().stageTheme,
    lostCount: window.__GL_AUDIT__.contextLostCount,
    glErr: window.__ACTIVE_GL__ ? window.__ACTIVE_GL__.getError() : 0,
  }));
  assert.equal(afterRemount.colorway, "archival_ivory", "沙箱 iframe 重进星图应保留宣纸图版风格偏好（零裸 localStorage）");
  assert.equal(afterRemount.stageTheme, "light", "沙箱 iframe 重进星图恢复宣纸图版时应同步浅色纸本舞台");
  assert.ok(afterRemount.lostCount >= 2, "标签页卸载必须触发干净的 WebGL 上下文销毁");
  assert.equal(afterRemount.glErr, 0);

  assert.deepEqual(pageErrors, [], `不允许任何 pageerror: ${pageErrors.join("\n")}`);
  assert.deepEqual(consoleErrors, [], `不允许任何 console.error: ${consoleErrors.join("\n")}`);
  await ctx.close();
});

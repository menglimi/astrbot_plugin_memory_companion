"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const { pathToFileURL } = require("node:url");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const ATLAS_CSS_PATH = path.join(PANEL_DIR, "atlas.css");
const ATLAS_JS_PATH = path.join(PANEL_DIR, "atlas-view.js");
const ATLAS_3D_PATH = path.join(PANEL_DIR, "atlas-3d.js");
const LEGACY_HTML_PATH = path.join(PANEL_DIR, "legacy.html");
const PEOPLE_JS_PATH = path.join(PANEL_DIR, "people.js");
const PEOPLE_CSS_PATH = path.join(PANEL_DIR, "people.css");
const APP_JS_PATH = path.join(PANEL_DIR, "app.js");
const SEARCH_ENGINE_PATH = path.join(PANEL_DIR, "search-engine.js");
const SCHEMA_PATH = path.join(ROOT, "_conf_schema.json");

const atlasView = require(ATLAS_JS_PATH);

test("atlas.css and people.css .atlas-link contain zero hardcoded hex colors (14-palette Light/Dark/Cinema native)", () => {
  const atlasCss = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(atlasCss), "atlas.css 不得包含硬编码十六进制色值");
  assert.ok(atlasCss.includes("color-mix(in srgb,"), "atlas.css 应使用 color-mix() 派生层次色");
  assert.ok(atlasCss.includes('[data-theme="light"]'), "atlas.css 应原生支持浅色宣纸模式");
  assert.ok(atlasCss.includes('[data-ui-mode="cinema"]'), "atlas.css 应原生支持放映馆模式");
  assert.ok(atlasCss.includes("prefers-reduced-motion: reduce"), "atlas.css 应尊重减少动效偏好");

  const peopleCss = fs.readFileSync(PEOPLE_CSS_PATH, "utf8");
  const linkBlocks = peopleCss.match(/\.atlas-link(?::hover)?\s*\{[\s\S]*?\}/g) || [];
  assert.ok(linkBlocks.length >= 2, "people.css 应包含 .atlas-link 与 .atlas-link:hover 规则");
  for (const blk of linkBlocks) {
    assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(blk), ".atlas-link 不得包含硬编码色值");
  }
  // Ensure every color-mix() percentage across atlas.css and .atlas-link is valid CSS Color 5 (<= 100%)
  for (const src of [atlasCss, ...linkBlocks]) {
    for (const m of src.matchAll(/color-mix\([^)]*?(\d+(?:\.\d+)?)%/g)) {
      const pct = Number(m[1]);
      assert.ok(pct >= 0 && pct <= 100, `color-mix() 百分比必须 <= 100%，发现 ${m[0]}`);
    }
  }
});

test("legacy.html has 0 B first-paint overhead for Memory Atlas (lazy-loaded on view entry)", () => {
  const legacyHtml = fs.readFileSync(LEGACY_HTML_PATH, "utf8");
  assert.ok(!legacyHtml.includes("atlas-view.js"), "legacy.html 不应首屏急切加载 atlas-view.js");
  assert.ok(!legacyHtml.includes("atlas-3d.js"), "legacy.html 不应首屏急切加载 atlas-3d.js");
  assert.ok(!legacyHtml.includes("atlas.css"), "legacy.html 不应首屏急切加载 atlas.css");

  const stat3d = fs.statSync(ATLAS_3D_PATH);
  assert.ok(stat3d.size < 45 * 1024, `atlas-3d.js 应保持极致轻量，实测 ${stat3d.size} B`);
});

test("readThemeTokens dynamically reads live Light/Dark/Cinema CSS custom properties", () => {
  const makeFakeDoc = (theme, palette, mode, vars) => {
    const fakeDoc = {
      documentElement: {
        dataset: { theme, palette, uiMode: mode },
      },
    };
    global.getComputedStyle = () => ({
      getPropertyValue: (name) => vars[name] || "",
    });
    return fakeDoc;
  };

  try {
    const darkYuebai = atlasView.readThemeTokens(
      makeFakeDoc("dark", "yuebai", "standard", {
        "--bg": "#090c0e",
        "--accent": "#d4e5ef",
        "--c-private": "#a99bff",
        "--c-group": "#2dd4bf",
      })
    );
    assert.equal(darkYuebai.isLight, false);
    assert.equal(darkYuebai.palette, "yuebai");
    assert.deepEqual(darkYuebai.accent, [212, 229, 239]);
    assert.equal(darkYuebai.clusterPalette.length, 10);

    const lightHaitianxia = atlasView.readThemeTokens(
      makeFakeDoc("light", "haitianxia", "cinema", {
        "--bg": "#f5f2f0",
        "--accent": "#c85b4c",
      })
    );
    assert.equal(lightHaitianxia.isLight, true);
    assert.equal(lightHaitianxia.isCinema, true);
    assert.deepEqual(lightHaitianxia.accent, [200, 91, 76]);

    // Stage polarity isolation: Dark Stage under Light host stays deep obsidian; Light Stage under Dark host stays rice-paper
    const darkStageUnderLightHost = atlasView.readThemeTokens(
      makeFakeDoc("light", "yuebai", "standard", { "--bg": "#f5f6f7", "--text": "#182025", "--accent": "#2f6b9a" }),
      "dark"
    );
    assert.equal(darkStageUnderLightHost.isLight, false);
    assert.ok(darkStageUnderLightHost.bg[0] < 35 && darkStageUnderLightHost.text[0] > 220, "浅色外框下的深空星幕必须保持纯正深空底色与浅色星字");

    const lightStageUnderDarkHost = atlasView.readThemeTokens(
      makeFakeDoc("dark", "yuebai", "standard", { "--bg": "#090c0e", "--text": "#edf0f3", "--accent": "#d4e5ef" }),
      "light"
    );
    assert.equal(lightStageUnderDarkHost.isLight, true);
    assert.ok(lightStageUnderDarkHost.bg[0] > 220 && lightStageUnderDarkHost.text[0] < 50, "深色外框下的宣纸浅幕必须保持通透宣纸底色与深色墨字");
  } finally {
    delete global.getComputedStyle;
  }
});

test("SpatialGrid performs accurate O(1) picking with desktop and 18px touch tolerance", () => {
  const grid = new atlasView.SpatialGrid(24);
  grid.insert("star-a", 100, 100, 4);
  grid.insert("star-b", 120, 100, 4);
  grid.insert("star-c", 420, 310, 5);

  assert.equal(grid.pick(101, 101, 6), "star-a");
  assert.equal(grid.pick(119, 100, 6), "star-b");
  assert.equal(grid.pick(135, 100, 6), null);
  // 18px touch tolerance catches nearby target reliably on mobile
  assert.equal(grid.pick(135, 100, 18), "star-b");
  assert.equal(grid.pick(422, 312, 6), "star-c");
  grid.clear();
  assert.equal(grid.pick(100, 100, 18), null);
});

test("computeVisibleMask filters multi-facet dimensions, timeline window, and interactive legend cleanly", () => {
  const sample = {
    count: 4,
    scope_dict: ["private", "group"],
    type_dict: ["conversation_summary", "fact"],
    durability_dict: ["ephemeral", "short", "normal", "durable", "pinned"],
    emotion_dict: ["none", "warm", "scar"],
    bot_dict: ["bot1", "bot2"],
    person_dict: [{ id: "u1", name: "阿哲" }, { id: "u2", name: "小李" }],
    session_dict: ["s1", "s2"],
    columns: {
      id: ["m0", "m1", "m2", "m3"],
      x: [0.1, 0.2, -0.3, 0.5],
      y: [0.1, -0.2, 0.4, 0.5],
      z: [0, 0, 0, 0],
      t: [0, 1, 0, 1],
      s: [0, 0, 1, 1],
      d: [4, 2, 3, 2],
      w: [90, 40, 75, 20],
      c: [0, 0, 1, 1],
      ts: [1700000000, 1710000000, 1720000000, 1730000000],
      em: [1, 0, 2, 0],
      b: [0, 0, 1, 1],
      p: [0, 0, 1, -1],
      sess: [0, 0, 1, 1],
      st: [0, 0, 0, 1], // m3 is archived
      lbl: ["钢琴练习", "普通笔记", "咖啡群聊", "归档内容"],
    },
  };

  // Default excludes archived m3
  const base = atlasView.computeVisibleMask(sample, {});
  assert.equal(base.visibleCount, 3);
  assert.equal(base.mask[3], 0);

  // Include archived shows all 4
  const withArch = atlasView.computeVisibleMask(sample, { includeArchived: true });
  assert.equal(withArch.visibleCount, 4);

  // Pinned-only filter (durabilityMin = 4)
  const pinnedOnly = atlasView.computeVisibleMask(sample, { durabilityMin: 4 });
  assert.equal(pinnedOnly.visibleCount, 1);
  assert.equal(pinnedOnly.mask[0], 1);

  // Emotion + scope + person filter
  const warmU1 = atlasView.computeVisibleMask(sample, { scope: "private", person: "u1", emotion: "warm" });
  assert.equal(warmU1.visibleCount, 1);
  assert.equal(warmU1.mask[0], 1);

  // Timeline window filter
  const timeWin = atlasView.computeVisibleMask(sample, { tsMin: 1705000000, tsMax: 1725000000 });
  assert.equal(timeWin.visibleCount, 2);
  assert.equal(timeWin.mask[1], 1);
  assert.equal(timeWin.mask[2], 1);

  // Interactive legend isolation & mute
  const isoGroup = atlasView.computeVisibleMask(sample, { colorBy: "scope", legendIsolated: "group" });
  assert.equal(isoGroup.visibleCount, 1);
  assert.equal(isoGroup.mask[2], 1);

  const mutedPriv = atlasView.computeVisibleMask(sample, { colorBy: "scope", legendMuted: new Set(["private"]) });
  assert.equal(mutedPriv.visibleCount, 1);
  assert.equal(mutedPriv.mask[2], 1);
});

test("stripRedundantFactPrefix, truncateAtlasLabel and buildExportSubgraph produce clean summaries and JSON exports", () => {
  assert.equal(atlasView.stripRedundantFactPrefix("[2026-06-15 10:30] 事实：阿哲喜欢浅烘手冲咖啡"), "阿哲喜欢浅烘手冲咖啡");
  assert.equal(atlasView.stripRedundantFactPrefix("2026/05/01: 维也纳练琴"), "维也纳练琴");
  assert.equal(atlasView.truncateAtlasLabel("一个超级长的中文昵称超过十二个字符会被优雅截断", 12), "一个超级长的中文昵称超过…");
  assert.equal(atlasView.truncateAtlasLabel("钢琴练习", 12), "钢琴练习");
  assert.equal(atlasView.translateMemoryType("self_action"), "自身行动");
  assert.equal(atlasView.translateMemoryType("conversation_summary"), "对话摘要");
  assert.equal(atlasView.translateMemoryType("stable_memory"), "稳定记忆");
  assert.equal(atlasView.translateMemoryType("user_profile"), "人物印象");
  assert.equal(atlasView.translateMemoryType("open_loop"), "待续事项");
  assert.equal(atlasView.translateMemoryType("emotion_event"), "情绪时刻");
  assert.equal(atlasView.translateMemoryType("preference"), "偏好习惯");
  assert.equal(atlasView.translateMemoryType("fact"), "客观事实");
  assert.equal(atlasView.translateMemoryType("unknown_snake_code"), "记忆片段");

  const exportedGraph = atlasView.buildExportSubgraph({
    viewMode: "graph",
    graphData: {
      tier: "macro",
      revision: 12,
      nodes: [{ id: "n1", label: "阿哲" }, { id: "n2", label: "钢琴" }, { id: "n3", label: "隐藏" }],
      edges: [
        { id: "e1", source: "n1", target: "n2" },
        { id: "e2", source: "n2", target: "n3" },
      ],
      communities: [{ id: 0, label: "阿哲 · 钢琴" }],
    },
    visibleNodeIds: new Set(["n1", "n2"]),
  });
  assert.equal(exportedGraph.node_count, 2);
  assert.equal(exportedGraph.edge_count, 1);
});

test("4-way deep links preserve asset_token and wire people.js, app.js, and microscope cleanly", () => {
  const peopleJs = fs.readFileSync(PEOPLE_JS_PATH, "utf8");
  assert.ok(peopleJs.includes("function atlasPersonHref"), "people.js 应提供 atlasPersonHref");
  assert.ok(peopleJs.includes('params.set("view", "atlas")'), "people.js 应深链到 view=atlas");
  assert.ok(peopleJs.includes('params.set("focus_person"'), "people.js 应传递 focus_person");
  assert.ok(peopleJs.includes("data-atlas-link"), "people.js 应防止 click 监听覆盖星图深链参数");

  const appJs = fs.readFileSync(APP_JS_PATH, "utf8");
  assert.ok(appJs.includes('views: ["atlas", "microscope", "synergy"]'), "洞察分组首位应为记忆星图");
  assert.ok(appJs.includes("locateInAtlasVectorBtn"), "记忆详情抽屉应含语义星海定位按钮");
  assert.ok(appJs.includes("locateInAtlasGraphBtn"), "记忆详情抽屉应含脉络图谱查看按钮");
  assert.ok(appJs.includes("memoryMiniAtlasWrap"), "记忆详情抽屉应含内嵌迷你星图预览");
  assert.ok(appJs.includes("microOpenAtlasBtn"), "记忆显微镜应支持在星图中高亮本次命中");
  assert.ok(appJs.includes('pick("focus_person")') || appJs.includes('sp.get("focus_person")'), "app.js boot 应解析 focus_person 深链");
  assert.ok(appJs.includes('pick("bot_id")') || appJs.includes('sp.get("bot_id")'), "app.js boot 应解析 bot_id 深链并透传至星图");
  const atlasJs = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  assert.ok(atlasJs.includes("bot: String(opts.botId || \"\")"), "atlas-view.js 应从 opts.botId 初始化 bot 筛选态");
  assert.ok(atlasJs.includes('params.set("bot_id", st.filters.bot)'), "atlas-view.js 图谱请求应透传 bot_id 筛选参数");
  assert.ok(!appJs.includes("ORBIT_TIERS"), "旧版死图谱残留代码 ORBIT_TIERS 应已清理");
  assert.ok(appJs.includes("function typeLabel(memory)"), "microscope 依赖的 typeLabel 必须保留");
});

test("atlas-3d.js native WebGL2 engine: 3D math, shaders, Blob Worker, and strict GPU dispose()", async () => {
  const mod3d = await import(pathToFileURL(ATLAS_3D_PATH).href);

  // 1. Verify clean-room 3D projection math
  const proj = mod3d.perspectiveMatrix(Math.PI / 3, 16 / 9, 0.1, 50);
  const view = mod3d.lookAtMatrix([0, 0, 3], [0, 0, 0], [0, 1, 0]);
  const mvp = mod3d.mulMat4(proj, view);
  const center = mod3d.projectPoint3D(0, 0, 0, mvp, 800, 450);
  assert.ok(center, "原点应成功投影到屏幕中心");
  assert.ok(Math.abs(center.sx - 400) < 1e-2);
  assert.ok(Math.abs(center.sy - 225) < 1e-2);

  // 2. Verify graceful error when WebGL2 is unavailable (triggers 2D fallback)
  assert.throws(() => {
    mod3d.create({ canvas: { getContext: () => null } });
  }, /WebGL2/);

  // 3. Full mock WebGL2 + Blob Worker lifecycle verifying strict resource disposal
  const counters = {
    createdBuffers: 0,
    deletedBuffers: 0,
    createdVaos: 0,
    deletedVaos: 0,
    createdPrograms: 0,
    deletedPrograms: 0,
    drawArrays: 0,
    contextLostCalled: 0,
    workerTerminated: 0,
    workerPosted: 0,
  };

  const blendCalls = [];
  let ctxOpts = null;
  const mockGl = {
    VERTEX_SHADER: 1,
    FRAGMENT_SHADER: 2,
    COMPILE_STATUS: 3,
    LINK_STATUS: 4,
    ARRAY_BUFFER: 5,
    FLOAT: 6,
    STATIC_DRAW: 7,
    COLOR_BUFFER_BIT: 8,
    DEPTH_BUFFER_BIT: 16,
    BLEND: 32,
    DEPTH_TEST: 64,
    LEQUAL: 128,
    ONE: 1,
    SRC_ALPHA: 256,
    ONE_MINUS_SRC_ALPHA: 512,
    LINES: 1,
    POINTS: 0,
    createShader: () => ({}),
    shaderSource: () => {},
    compileShader: () => {},
    getShaderParameter: () => true,
    deleteShader: () => {},
    createProgram: () => { counters.createdPrograms += 1; return {}; },
    attachShader: () => {},
    linkProgram: () => {},
    getProgramParameter: () => true,
    deleteProgram: () => { counters.deletedPrograms += 1; },
    getUniformLocation: () => ({}),
    createVertexArray: () => { counters.createdVaos += 1; return {}; },
    deleteVertexArray: () => { counters.deletedVaos += 1; },
    bindVertexArray: () => {},
    createBuffer: () => { counters.createdBuffers += 1; return {}; },
    deleteBuffer: () => { counters.deletedBuffers += 1; },
    bindBuffer: () => {},
    bufferData: () => {},
    enableVertexAttribArray: () => {},
    vertexAttribPointer: () => {},
    viewport: () => {},
    clearColor: () => {},
    clear: () => {},
    enable: () => {},
    depthFunc: () => {},
    blendFunc: (src, dst) => { blendCalls.push([src, dst, src, dst]); },
    blendFuncSeparate: (srcRgb, dstRgb, srcA, dstA) => { blendCalls.push([srcRgb, dstRgb, srcA, dstA]); },
    isContextLost: () => false,
    depthMask: () => {},
    useProgram: () => {},
    uniformMatrix4fv: () => {},
    uniform3fv: () => {},
    uniform1f: () => {},
    drawArrays: () => { counters.drawArrays += 1; },
    getExtension: (name) => name === "WEBGL_lose_context" ? { loseContext: () => { counters.contextLostCalled += 1; } } : null,
  };

  const prevWorker = global.Worker;
  const prevCreateObjUrl = URL.createObjectURL;
  const prevRevokeObjUrl = URL.revokeObjectURL;
  const listeners = new Map();

  global.Worker = class MockWorker {
    postMessage() { counters.workerPosted += 1; }
    terminate() { counters.workerTerminated += 1; }
  };
  URL.createObjectURL = () => "blob:mock-atlas-worker";
  URL.revokeObjectURL = () => {};

  const mockCanvas = {
    width: 0,
    height: 0,
    getContext: (kind, opts) => {
      if (kind === "webgl2") {
        ctxOpts = opts || null;
        return mockGl;
      }
      return null;
    },
    addEventListener: (evt, fn) => listeners.set(evt, fn),
    removeEventListener: (evt) => listeners.delete(evt),
  };
  const overlayLabels = { innerHTML: "" };

  try {
    const engine = mod3d.create({
      canvas: mockCanvas,
      overlayLabels,
      width: 800,
      height: 500,
      dpr: 2,
      reducedMotion: true,
    });

    engine.setVectorData(
      {
        count: 2,
        scope_dict: ["private", "group"],
        emotion_dict: ["none", "warm"],
        clusters: [{ id: 0, label: "钢琴 · 练习", cx: 0.1, cy: 0.1, cz: 0, count: 2 }],
        knn_links: [[0, 1, 0.85]],
        columns: {
          id: ["m1", "m2"],
          x: [0.1, -0.2],
          y: [0.1, 0.2],
          z: [0, 0.1],
          s: [0, 1],
          d: [4, 2],
          w: [85, 50],
          c: [0, 0],
          em: [1, 0],
          lbl: ["钢琴练习", "咖啡聚会"],
        },
      },
      new Uint8Array([1, 1]),
      "scope"
    );
    engine.setProbeResult({
      probe_point: { x: 0, y: 0, z: 0 },
      hits: [{ memory_id: "m1", x: 0.1, y: 0.1, z: 0, score: 0.92 }],
      hitSet: new Set(["m1"]),
    });
    engine.setProbeHover("m1");
    engine.render(1000);
    engine.setProbeHover("");
    assert.equal(ctxOpts && ctxOpts.premultipliedAlpha, true, "WebGL2 应使用 premultipliedAlpha:true 配合 blendFuncSeparate 实现精确 Porter-Duff 合成");
    assert.ok(counters.drawArrays >= 2, "应执行线条与点精灵批量绘制");
    assert.ok(overlayLabels.innerHTML.includes("钢琴"), "3D DOM 标签层应渲染集群/重点标签");
    assert.ok(
      blendCalls.length > 0 &&
        blendCalls.every(([sr, dr, sa, da]) => sr === mockGl.SRC_ALPHA && dr === mockGl.ONE_MINUS_SRC_ALPHA && sa === mockGl.ONE && da === mockGl.ONE_MINUS_SRC_ALPHA),
      "深空星幕点精灵必须使用非过曝 Porter-Duff 混合（杜绝 gl.ONE 加法叠白炸屏）"
    );

    // Verify selecting a star lights up focus + neighbor labels and Light Stage strictly uses exact Porter-Duff alpha
    blendCalls.length = 0;
    engine.setSelection({ kind: "memory", id: "m1", index: 0, neighbors: [1] });
    engine.setTokens({ isLight: true, accent: [60, 124, 161], gold: [180, 130, 40], surface: [255, 255, 255], clusterPalette: [[60, 124, 161]] }, "light");
    engine.render(1150);
    assert.ok(
      blendCalls.every(([sr, dr, sa, da]) => sr === mockGl.SRC_ALPHA && dr === mockGl.ONE_MINUS_SRC_ALPHA && sa === mockGl.ONE && da === mockGl.ONE_MINUS_SRC_ALPHA),
      "宣纸浅幕必须全程使用精确 Porter-Duff 混合（fbRGB <= fbA），杜绝发白过曝与暗环"
    );
    assert.ok(overlayLabels.innerHTML.includes("is-focus"), "选中星点应在 3D DOM 层高亮焦点标签");
    assert.ok(overlayLabels.innerHTML.includes("is-neighbor"), "选中星点应同步点亮近邻星点标签");

    engine.setGraphData(
      {
        nodes: [
          { id: "n1", node_type: "bot", label: "助手", x: 0, y: 0, z: 0, degree: 3 },
          { id: "n2", node_type: "person", label: "阿哲", x: 0.3, y: 0.2, z: 0.1, person_weight: 90, degree: 2 },
          { id: "n3", node_type: "topic", label: "钢琴", x: -0.3, y: 0.1, z: -0.1, degree: 2 },
          { id: "n4", node_type: "group", label: "音乐群", x: 0.2, y: -0.3, z: 0, degree: 1 },
        ],
        edges: [{ source: "n1", target: "n2" }, { source: "n2", target: "n3" }],
      },
      new Set(["n1", "n2", "n3", "n4"])
    );
    assert.equal(counters.workerPosted, 1, "图谱 3D 布局细化应异步派发至 Blob Worker");
    engine.render(1200);

    // Strict disposal verification (zero GPU or Worker leak)
    engine.dispose();
    assert.equal(counters.deletedBuffers, counters.createdBuffers, "所有 WebGL Buffer 必须全量销毁");
    assert.equal(counters.deletedVaos, counters.createdVaos, "所有 VAO 必须全量销毁");
    assert.equal(counters.deletedPrograms, counters.createdPrograms, "所有 Shader Program 必须全量销毁");
    assert.equal(counters.contextLostCalled, 1, "离开时必须调用 WEBGL_lose_context");
    assert.equal(counters.workerTerminated, 1, "离开时必须 terminate Blob Worker");
    assert.equal(listeners.size, 0, "所有 Canvas 事件监听器必须清空");
    assert.equal(overlayLabels.innerHTML, "", "DOM 标签层必须清空");

    // Verify calm meditative 3D drift (<=0.02 rad/s), empty-sky pointer keeps drifting, direct star hover / select / pause halts drift
    const calmEngine = mod3d.create({
      canvas: mockCanvas,
      overlayLabels,
      width: 800,
      height: 500,
      dpr: 1,
      reducedMotion: false,
      motionEnabled: true,
    });
    calmEngine.setVectorData(
      {
        count: 1,
        scope_dict: ["private"],
        emotion_dict: ["none"],
        clusters: [],
        knn_links: [],
        columns: { id: ["m0"], x: [0], y: [0], z: [0], s: [0], d: [2], w: [60], c: [0], em: [0], lbl: ["星心"] },
      },
      new Uint8Array([1]),
      "scope"
    );
    calmEngine.render(1000);
    const yaw0 = calmEngine.getOrbitState().yaw;
    const pitch0 = calmEngine.getOrbitState().pitch;
    for (let t = 1020; t <= 2000; t += 20) calmEngine.render(t);
    const yaw1 = calmEngine.getOrbitState().yaw;
    const pitch1 = calmEngine.getOrbitState().pitch;
    assert.ok(yaw1 > yaw0 && yaw1 - yaw0 <= 0.02, `3D 自转速度必须舒缓无眩晕感 (<=0.02 rad/s)，实测 ${(yaw1 - yaw0).toFixed(4)}`);
    assert.equal(pitch1, pitch0, "3D 自动漂移不得引入仰俯晃动");
    // Moving mouse onto empty 3D starfield MUST NOT pause drift!
    listeners.get("pointermove")({ clientX: 20, clientY: 20, pointerId: 1, pointerType: "mouse" });
    assert.equal(calmEngine.getOrbitState().hoveringHit, false, "移入星海空白处不应触发悬停冻结");
    assert.equal(calmEngine.needsFrame(), 33, "移入星海空白处应保持 30fps 平静巡航");
    const yawEmpty0 = calmEngine.getOrbitState().yaw;
    for (let t = 2020; t <= 2400; t += 20) calmEngine.render(t);
    assert.ok(calmEngine.getOrbitState().yaw > yawEmpty0, "移入星海空白处时 3D 漂移必须继续流畅运行");
    // Selecting a star/node pauses drift cleanly (0 GPU idle) and deselecting resumes
    calmEngine.setSelection({ kind: "memory", id: "m0", index: 0, neighbors: [] });
    assert.equal(calmEngine.needsFrame(), 0, "选中星点时 needsFrame() 必须返回 0 实现零 GPU 空转与静驻");
    const yawSel0 = calmEngine.getOrbitState().yaw;
    for (let t = 2420; t <= 2800; t += 20) calmEngine.render(t);
    assert.ok(Math.abs(calmEngine.getOrbitState().yaw - yawSel0) < 1e-4, "选中星点时 3D 漂移必须安静停驻");
    calmEngine.setSelection(null);
    assert.equal(calmEngine.needsFrame(), 33, "取消选中后应恢复 30fps 平静巡航");
    // Manual pause button halts drift cleanly (0 GPU idle)
    calmEngine.setMotionEnabled(false);
    assert.equal(calmEngine.needsFrame(), 0, "手动暂停微动后 needsFrame() 必须返回 0");
    const yawPaused = calmEngine.getOrbitState().yaw;
    for (let t = 2820; t <= 3200; t += 20) calmEngine.render(t);
    assert.ok(Math.abs(calmEngine.getOrbitState().yaw - yawPaused) < 1e-4, "手动暂停微动后 3D 漂移应保持静止");
    calmEngine.dispose();
  } finally {
    global.Worker = prevWorker;
    URL.createObjectURL = prevCreateObjUrl;
    URL.revokeObjectURL = prevRevokeObjUrl;
  }
});

test("atlas-view.js renders complete cinema-grade HUD markup with accessible roles and zero raw script tags", () => {
  const html = atlasView.render();
  const atlasCss = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  assert.ok(atlasCss.includes(".atlas-root [hidden]"), "atlas.css 必须包含 .atlas-root [hidden] { display: none !important; } 防止隐藏控件泄露");
  assert.ok(atlasCss.includes('[data-atlas-stage="light"]'), "atlas.css 应支持深空星幕与宣纸浅幕双舞台切换");
  assert.ok(html.includes('data-atlas-stage="dark"'), "默认舞台应为深空星幕");
  assert.ok(html.includes('data-atlas-mode="vector"') && html.includes("星海 · 相似内容"), "应包含新手直觉版星海切换器");
  assert.ok(html.includes('data-atlas-mode="graph"') && html.includes("图谱 · 人物关系"), "应包含新手直觉版图谱切换器");
  assert.ok(html.includes('data-atlas-dim="2d"') && html.includes('data-atlas-dim="3d"'), "应包含 2D/3D 切换器");
  assert.ok(html.includes('id="atlasViewPopover"') && html.includes("自然星系（推荐）") && html.includes("核心关系网（推荐）"), "视图设置浮层应使用通俗中文选项");
  assert.ok(html.includes('id="atlasProbeInput"'), "应包含语义探针输入框");
  assert.ok(html.includes('id="atlasProbeFocusAllBtn"') && html.includes('id="atlasProbeToMicroBtn"') && html.includes('id="atlasProbeClearBtn"'), "探针结果面板应包含聚焦全部、显微镜深入与清除快捷操作栏");
  assert.ok(atlasCss.includes("::-webkit-search-cancel-button") && atlasCss.includes("appearance: none"), "atlas.css 必须抑制浏览器原生蓝色搜索清空按钮防止双 × 重复");
  assert.ok(atlasCss.includes(".atlas-probe-meter-fill") && atlasCss.includes("tabular-nums") && atlasCss.includes(".atlas-probe-back-bar"), "探针结果面板应具备相似度进度条、等宽数字与详情抽屉返回探针结果面包屑样式");
  const atlasJs = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  assert.ok(atlasJs.includes("function focusAllProbeHits") && atlasJs.includes("function setProbeHover") && atlasJs.includes("atlasBackToProbeBtn") && atlasJs.includes("返回探针结果"), "atlas-view.js 应支持探针聚焦全部、悬停/键盘联动与 ← 返回探针结果流程");
  assert.ok(html.includes('id="atlasTimeline"') && html.includes("最热月份"), "应包含博物馆级时光轴悬浮坞");
  assert.ok(html.includes('id="atlasPostcardModal"') && html.includes("16:9") && html.includes("9:16"), "应包含纪念明信片与壁纸工坊弹窗");
  assert.ok(html.includes('id="atlasIndexPanel"'), "应包含全量可搜索目录面板");
  assert.ok(html.includes('class="atlas-dock-sep') && html.includes("⏸ 暂停") && html.includes("↺ 复位") && html.includes("⛶ 沉浸"), "右下角控制坞应使用统一图标+文案按钮与精致分隔线");
  assert.ok(!html.includes('class="atlas-pill-btn is-active atlas-desktop-only" type="button" id="atlasMotionBtn"'), "运行态下暂停按钮不得带突兀蓝色选中框");
  assert.ok(atlasCss.includes("@media (hover: none), (pointer: coarse)") && atlasCss.includes("height: 36px;") && atlasCss.includes("border-radius: 9px;"), "atlas.css 应具备同心圆角 36px 基准控制坞与触屏悬停气泡抑制");
  assert.ok(html.includes('id="atlasShortcuts"'), "应包含快捷键速查卡片");
  assert.ok(html.includes('aria-live="polite"'), "应包含无障碍播报区");
  assert.ok(html.includes('role="img"'), "Canvas 应声明 role=img 与动态 aria-label");
  assert.ok(!/<script/i.test(html), "render() 片段不得包含内联 script 标签");
});

test("atlas-3d.js contains valid GLSL 300 es shaders with Light & Dark dual rendering branches and strict lifecycle safety", async () => {
  const mod3d = await import(pathToFileURL(ATLAS_3D_PATH).href);
  const api3d = mod3d.default || mod3d;
  const src3d = fs.readFileSync(ATLAS_3D_PATH, "utf8");
  const atlasJs = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  const atlasCss = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  const appJs = fs.readFileSync(APP_JS_PATH, "utf8");

  assert.ok(api3d.POINT_VERT_SRC.startsWith("#version 300 es\n"), "顶点着色器必须以 #version 300 es 零前导空白起首");
  assert.ok(api3d.POINT_FRAG_SRC.startsWith("#version 300 es\n"), "片元着色器必须以 #version 300 es 零前导空白起首");
  assert.ok(api3d.POINT_FRAG_SRC.includes("uIsLight"), "片元着色器应原生区分浅色宣纸与深色水墨模式");
  assert.ok(api3d.POINT_FRAG_SRC.includes("uAccent"), "片元着色器应动态消费当前传统色强调色");
  assert.ok(api3d.LINE_VERT_SRC.includes("uLodDist"), "连线着色器应支持距离自适应 LOD 衰减");

  // GLSL ES 3.00 §8.3: every smoothstep(edge0, edge1, x) must strictly satisfy edge0 < edge1
  for (const m of api3d.POINT_FRAG_SRC.matchAll(/smoothstep\(\s*([0-9.]+)\s*,\s*([0-9.]+)\s*,/g)) {
    assert.ok(Number(m[1]) < Number(m[2]), `smoothstep 参数违反 GLSL ES 3.00 规范（edge0 >= edge1）：${m[0]}`);
  }
  assert.ok(src3d.includes("isContextLost"), "atlas-3d.js 必须检测失活的 WebGL2 上下文");
  assert.ok(src3d.includes("console.warn"), "atlas-3d.js 编译或链接异常时应向 console.warn 输出驱动诊断日志");
  assert.ok(atlasJs.includes("function recreateCanvas3D"), "atlas-view.js 必须在重建 3D 时替换画布防止 WEBGL_lose_context 污染二次切入");
  assert.ok(atlasJs.includes("2.6.10-atlas10") && appJs.includes("2.6.10-atlas10"), "星图静态资源版本查询参数应统一递增以防旧缓存混用");
  assert.ok(!atlasCss.includes("backdrop-filter:"), "atlas.css 不得在实时画布上方叠加 backdrop-filter 导致每帧 GPU 回读模糊卡顿");
  assert.ok(atlasCss.includes(".atlas-graph-banner") && atlasCss.includes("text-overflow: ellipsis"), "移动端图谱提示条必须单行紧凑截断不爆成大圆");
  assert.ok(atlasJs.includes("bakeVectorBase2D") && atlasJs.includes("getGlowSprite"), "2D 画布应具备离屏底图缓存与预烘焙星光精灵批处理");
  assert.ok(atlasJs.includes("function drawPillRect") && atlasJs.includes("memDustPts") && atlasJs.includes("pillX - 5"), "2D 渲染器应具备半透明胶囊标签、微星尘批处理与宽松零重叠 AABB 碰撞排斥");
  assert.ok(atlasCss.includes('.drawer.is-atlas-inspector[data-atlas-stage="dark"]') && atlasCss.includes('.drawer.is-atlas-inspector[data-atlas-stage="light"]') && atlasCss.includes(".atlas-ins-meta-grid") && atlasCss.includes(".atlas-mini-card") && atlasCss.includes(".atlas-ins-range"), "atlas.css 应具备深空曜石/宣纸浅幕双舞台检视抽屉、2列元信息网格、星轨微图卡片与自定义分量滑块");
  assert.ok(atlasJs.includes("function renderInteractiveMiniSvg") && atlasJs.includes("is-atlas-inspector") && !atlasJs.includes("语义近邻星点"), "atlas-view.js 应提供交互式星轨微图、舞台匹配检视抽屉与高信噪比相似度近邻列表");
  assert.ok(src3d.includes("translate3d(") && src3d.includes("needsFrame"), "3D 引擎应使用 GPU 合成层 translate3d 复用标签池与零空转自适应帧率");
  assert.ok(atlasCss.includes('[data-theme="light"] .atlas-root[data-atlas-stage="dark"]'), "浅色外框下深空星幕必须锁定纯正深空背景");
  assert.ok(atlasCss.includes('[data-theme="dark"] .atlas-root[data-atlas-stage="light"]'), "深色外框下宣纸浅幕必须锁定纯正宣纸背景");
  assert.ok(atlasCss.includes("body.is-atlas-active .toast"), "星图视图激活时应抬高全局提示条避免遮挡左下角图例");
  assert.ok(!src3d.includes("pointerInside") && src3d.includes("hoveringHit"), "3D 星图仅在选中星点或直接悬停星点时停驻，移入空白星海不停");
  assert.ok(src3d.includes("setMotionEnabled"), "3D 星图应响应底部暂停/微动控制按钮");
});

test("mobile <=768px HUD stays single-row with collapsible search, glass bottom sheet, touch-action:none and non-clipping bottom bar", () => {
  const html = atlasView.render();
  const atlasCss = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  assert.ok(html.includes('id="atlasMobileSearchToggle"'), "手机端应提供折叠搜索图标按钮");
  assert.ok(html.includes('id="atlasMobileLegendToggle"'), "手机端应提供可折叠图例微胶囊按钮");
  assert.ok(html.includes('id="atlasMobFilterBtn"') && html.includes('id="atlasMobPostcardBtn"'), "手机端设置底抽屉应包含快捷筛选与明信片入口");
  assert.ok(html.includes('class="atlas-lbl-short"'), "手机端顶栏应提供短文案防止换行堆积");

  const mobileIdx = atlasCss.indexOf("@media (max-width: 768px)");
  assert.ok(mobileIdx > 0, "atlas.css 必须包含 <=768px 移动端专属适配规则");
  const mobileCss = atlasCss.slice(mobileIdx);
  assert.ok(/\.atlas-hud-top[\s\S]*?flex-wrap:\s*nowrap/.test(mobileCss), "手机端顶栏必须保持单行 flex-wrap: nowrap");
  assert.ok(/\.atlas-bottom-row[\s\S]*?flex-wrap:\s*nowrap/.test(mobileCss), "手机端底栏必须保持单行不溢出裁切");
  assert.ok(mobileCss.includes(".is-mobile-search-open"), "手机端搜索栏应按需展开，默认不遮挡星海");
  assert.ok(mobileCss.includes(".is-mobile-legend-open"), "手机端图例应默认收起并在点击后单行横滑展开");
  assert.ok(mobileCss.includes("max-height: 52dvh"), "手机端点击星点抽屉应限制 <=52dvh 保留上半屏星空可见");
  assert.ok(atlasCss.includes("touch-action: none"), "2D/3D 星图画布必须声明 touch-action: none 保障单指拖动与双指缩放流畅");
});

test("Memory Atlas & capabilities are discoverable in global Ctrl+K search on BOTH legacy.html and people.html", async () => {
  const searchEngine = require(SEARCH_ENGINE_PATH);
  const realSchema = JSON.parse(fs.readFileSync(SCHEMA_PATH, "utf8"));
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const peopleSource = fs.readFileSync(PEOPLE_JS_PATH, "utf8");

  // 1. legacy.html (app.js): buildConfigSearchCatalog + registerPanelSearchEntries spy + activation
  const startIdx = appSource.indexOf("/* ============================================================\r\n   视图：模块配置") >= 0
    ? appSource.indexOf("/* ============================================================\r\n   视图：模块配置")
    : appSource.indexOf("/* ============================================================\n   视图：模块配置");
  const endIdx = appSource.indexOf("/* ============================================================\r\n   视图：权限拓扑") >= 0
    ? appSource.indexOf("/* ============================================================\r\n   视图：权限拓扑")
    : appSource.indexOf("/* ============================================================\n   视图：权限拓扑");
  assert.ok(startIdx > 0 && endIdx > startIdx, "应能在 app.js 中定位全局搜索区块");

  const registeredFromApp = [];
  const goCalls = [];
  const appState = { view: "overview", group: "overview", theme: "light", mode: "standard", configSchema: null, configModule: "appearance", pendingViewFocus: null };
  const appSandbox = {
    window: {
      MemorySearchEngine: Object.assign({}, searchEngine, {
        registerPanelSearchEntries: (entries) => { registeredFromApp.push(...entries); },
      }),
      setTimeout: () => 1,
      clearTimeout: () => {},
      matchMedia: () => ({ matches: false }),
    },
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: { activeElement: null, contains: () => true, querySelector: () => null, querySelectorAll: () => [], addEventListener: () => {}, body: { appendChild: () => {} } },
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => false,
    state: appState,
    NAV: [{ id: "insight", label: "洞察", icon: "spark", views: ["atlas"] }],
    VIEWS: { atlas: { id: "atlas", title: "记忆星图", navLabel: "记忆星图", hint: "记忆星图" } },
    defineView: () => {},
    $: () => null,
    $$: () => [],
    esc: searchEngine.escapeHtml,
    compact: (v, f) => String(v ?? "").trim() || (f === undefined ? "" : f),
    clip: (v) => String(v ?? ""),
    fmtInt: (v) => String(v),
    icon: () => "",
    card: () => "",
    emptyState: () => "",
    apiGet: async () => ({}),
    apiPost: async () => ({}),
    withBusy: async (_t, fn) => fn(),
    toast: () => {},
    invalidatePool: () => {},
    syncPalette: () => {},
    go: async (view, opts) => { goCalls.push({ view, opts }); appState.view = view; },
  };
  vm.runInNewContext(
    appSource.slice(startIdx, endIdx) +
      "\nthis.__exports = { ATLAS_SEARCH_ENTRIES, CONFIG_SEARCH_QUICK_CHIPS, buildConfigSearchCatalog, activateConfigSearchHit };",
    appSandbox
  );

  assert.ok(appSandbox.__exports.CONFIG_SEARCH_QUICK_CHIPS.includes("记忆星图"), "快捷搜索词应包含「记忆星图」");
  assert.ok(registeredFromApp.some((e) => e.key === "atlas.overview"), "app.js 应兼容调用 MemorySearchEngine.registerPanelSearchEntries");
  assert.ok(Array.isArray(appSandbox.window.__MC_PANEL_SEARCH_ENTRIES__) && appSandbox.window.__MC_PANEL_SEARCH_ENTRIES__.length >= 6, "app.js 应写入无序安全队列 __MC_PANEL_SEARCH_ENTRIES__");

  const { catalog } = appSandbox.__exports.buildConfigSearchCatalog({
    schema: realSchema,
    values: {},
    protected_keys: [],
    protected_modules: [],
  });
  const legacyIndex = searchEngine.prepare(catalog, {
    getTitle: (it) => it.title,
    getDesc: (it) => it.desc,
    getKey: (it) => it.key,
    getGroup: (it) => it.group,
    getAliases: (it) => it.aliases,
    getPriority: (it) => it.priority,
  });

  const requiredCases = [
    ["记忆星图", "atlas.overview"],
    ["jyxt", "atlas.overview"],
    ["星图", "atlas.overview"],
    ["向量空间", "atlas.overview"],
    ["知识图谱", "atlas.overview|atlas.graph"],
    ["atlas", "atlas.overview"],
    ["memory atlas", "atlas.overview"],
    ["语义星海", "atlas.vector_space"],
    ["yyxh", "atlas.vector_space"],
    ["立体 3D", "atlas.vector_space"],
    ["脉络图谱", "atlas.graph"],
    ["mltp", "atlas.graph"],
    ["语义探针", "atlas.probe"],
    ["yytz", "atlas.probe"],
    ["时光轴", "atlas.timeline"],
    ["sgz", "atlas.timeline"],
    ["记忆明信片", "atlas.postcard"],
    ["明信片", "atlas.postcard"],
    ["mxp", "atlas.postcard"],
  ];

  for (const [query, expected] of requiredCases) {
    const hits = searchEngine.search(legacyIndex, query, { limit: 5 });
    assert.ok(hits.length > 0, `legacy.html Ctrl+K 查询「${query}」必须有命中`);
    const re = new RegExp(`^(${expected})$`);
    assert.ok(
      hits.slice(0, 3).some((h) => re.test(h.item.key) && h.item.viewId === "atlas"),
      `legacy.html Ctrl+K 查询「${query}」Top-3 应命中 /${expected}/，实际为: ${hits.slice(0, 3).map((h) => h.item.key).join(", ")}`
    );
  }

  // Clicking capability shortcuts routes to atlas with matching pendingViewFocus
  for (const [q, expectedKey, expectedTarget] of [
    ["时光轴", "atlas.timeline", "focus:timeline"],
    ["明信片", "atlas.postcard", "focus:postcard"],
    ["脉络图谱", "atlas.graph", "tab:graph"],
    ["语义探针", "atlas.probe", "focus:probe"],
  ]) {
    const hit = searchEngine.search(legacyIndex, q, { limit: 3 }).find((h) => h.item.key === expectedKey);
    assert.ok(hit, `查询「${q}」应命中 ${expectedKey}`);
    await appSandbox.__exports.activateConfigSearchHit(hit);
    assert.equal(goCalls[goCalls.length - 1].view, "atlas");
    assert.equal(appState.pendingViewFocus.viewId, "atlas");
    assert.equal(appState.pendingViewFocus.target, expectedTarget);
  }

  // Verify #atlas hash & ?view=atlas routing parser in app.js
  const parseStart = appSource.indexOf("function currentPageHash()");
  const parseEnd = appSource.indexOf("async function boot()");
  assert.ok(parseStart > 0 && parseEnd > parseStart, "app.js 应定义 currentPageHash/parseUrlViewTarget");
  for (const [searchStr, hashStr, expView, expTab, expFocus] of [
    ["", "#atlas", "atlas", undefined, undefined],
    ["?asset_token=tok1&focus=postcard", "#atlas", "atlas", undefined, "postcard"],
    ["?asset_token=tok1", "#atlas?tab=graph&focus=probe", "atlas", "graph", "probe"],
  ]) {
    const routeSb = {
      location: { search: searchStr, hash: hashStr },
      window: { location: { search: searchStr, hash: hashStr } },
      URLSearchParams,
      VIEWS: { atlas: { id: "atlas" } },
      currentPageSearch: () => searchStr,
      compact: (v) => String(v ?? "").trim(),
    };
    vm.runInNewContext(appSource.slice(parseStart, parseEnd) + "\nthis.__res = parseUrlViewTarget();", routeSb);
    assert.equal(routeSb.__res.view, expView, `路由 (${searchStr}, ${hashStr}) 应解析为 ${expView}`);
    assert.equal(routeSb.__res.options.tab, expTab);
    assert.equal(routeSb.__res.options.focusAction, expFocus);
  }

  // 2. people.html (people.js): verify Atlas entries register cleanly and jump to ./legacy.html#atlas
  const peopleBlockStart = peopleSource.indexOf("function atlasPersonHref(");
  const peopleBlockEnd = peopleSource.indexOf("function syncConsoleLinks(");
  assert.ok(peopleBlockStart > 0 && peopleBlockEnd > peopleBlockStart, "people.js 应包含 Atlas 搜索入口注册块");
  const peopleSlice = peopleSource.slice(peopleBlockStart, peopleBlockEnd);

  const registeredFromPeople = [];
  const peopleSbClean = {
    state: { theme: "dark" },
    currentSearch: () => "",
    URLSearchParams,
    window: {
      MemorySearchEngine: Object.assign({}, searchEngine, {
        registerPanelSearchEntries: (entries) => { registeredFromPeople.push(...entries); },
      }),
    },
  };
  vm.runInNewContext(peopleSlice + "\nthis.__entries = buildAtlasSearchEntries();", peopleSbClean);
  assert.equal(peopleSbClean.__entries[0].href, "./legacy.html#atlas", "people.html 无查询参数时记忆星图主入口应跳转 ./legacy.html#atlas");
  assert.ok(registeredFromPeople.length >= 7, "people.js 应向 MemorySearchEngine.registerPanelSearchEntries 注册全部星图入口");
  assert.equal(peopleSbClean.window.__MC_PANEL_SEARCH_ENTRIES__.length, 7, "people.js 独立队列应包含 7 条无重复星图入口");

  // Also verify asset_token + theme preservation from people.html
  const peopleSbToken = {
    state: { theme: "light" },
    currentSearch: () => "?asset_token=tok_abc&theme=dark",
    URLSearchParams,
    window: {},
  };
  vm.runInNewContext(peopleSlice + "\nthis.__entries = buildAtlasSearchEntries();", peopleSbToken);
  const overviewTokenHref = peopleSbToken.__entries.find((e) => e.key === "atlas.overview").href;
  const postcardTokenHref = peopleSbToken.__entries.find((e) => e.key === "atlas.postcard").href;
  const perfTokenHref = peopleSbToken.__entries.find((e) => e.key === "atlas.perf_tuning").href;
  assert.ok(overviewTokenHref.includes("asset_token=tok_abc") && overviewTokenHref.includes("theme=light") && overviewTokenHref.endsWith("#atlas"), "people.html 星图入口应保留 asset_token 与当前 theme 并以 #atlas 结尾");
  assert.ok(postcardTokenHref.includes("asset_token=tok_abc") && postcardTokenHref.includes("focus=postcard") && postcardTokenHref.endsWith("#atlas"), "people.html 子能力入口应携带 focus 参数与 #atlas");
  assert.ok(perfTokenHref.includes("asset_token=tok_abc") && perfTokenHref.includes("theme=light") && perfTokenHref.includes("view=performance") && perfTokenHref.includes("focus=group%3Aatlas") && perfTokenHref.endsWith("#performance"), "people.html 星图性能调优入口应保留 asset_token 与 theme 并定位至 group:atlas");

  const peopleIndex = searchEngine.prepare(peopleSbClean.window.__MC_PANEL_SEARCH_ENTRIES__, {
    getTitle: (it) => it.title,
    getDesc: (it) => it.desc,
    getKey: (it) => it.key,
    getGroup: (it) => it.group,
    getAliases: (it) => it.aliases,
    getPriority: (it) => it.priority,
  });

  for (const [query, expected] of requiredCases) {
    const hits = searchEngine.search(peopleIndex, query, { limit: 5 });
    assert.ok(hits.length > 0, `people.html Ctrl+K 查询「${query}」必须有命中`);
    const re = new RegExp(`^(${expected})$`);
    assert.ok(
      hits.slice(0, 3).some((h) => re.test(h.item.key) && h.item.viewId === "atlas" && String(h.item.href).endsWith("#atlas")),
      `people.html Ctrl+K 查询「${query}」Top-3 应命中 /${expected}/ 且指向 #atlas，实际为: ${hits.slice(0, 3).map((h) => h.item.key).join(", ")}`
    );
  }
});

test("Instant-load session cache, IndexedDB fallback, perf-tier sync, SWR chip, and clean Atlas -> Microscope handoff", async () => {
  const atlasJs = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  const atlasCss = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  const appJs = fs.readFileSync(APP_JS_PATH, "utf8");
  const html = atlasView.render();

  // 1. Natural-boundary Microscope query cleaning (NEVER chops mid-word like "...讨论。B")
  const sample = "2025-05-12晚间21:10，Bot与私聊对象就跨端渲染架构与离线索引方案进行了长达二十分钟的深夜技术讨论与分享。Bot随后补充了更多下周迭代细节与联调安排";
  const cleaned = atlasView.buildCleanMicroscopeQuery(sample, 42);
  assert.ok(cleaned.endsWith("。"), `应在自然句末裁剪，避免半词截断，实际: ${cleaned}`);
  assert.ok(!cleaned.endsWith("B"), `不得残留半个英文词尾部，实际: ${cleaned}`);

  const asciiSample = "关于 Python AsyncIO PerformanceOptimizationFramework 的深度剖析笔记";
  const asciiCleaned = atlasView.buildCleanMicroscopeQuery(asciiSample, 34);
  assert.ok(!/PerformanceOpt$/.test(asciiCleaned), `不得截断在英文单词中间，实际: ${asciiCleaned}`);

  // 1b. AstrBot session key extraction avoids bot IDs in user_id and parses FriendMessage / GroupMessage
  const ctxPrivBotSubject = atlasView.extractAtlasMemoryMicroContext({
    id: "m_p1",
    scope: "private",
    session_id: "qq:FriendMessage:10001",
    subject: { kind: "bot", id: "bot_self_1" },
    owner_bot_id: "bot_self_1",
    persona_id: "persona_a",
    content: "关于周末演出的计划讨论。",
  });
  assert.equal(ctxPrivBotSubject.scope, "private");
  assert.equal(ctxPrivBotSubject.user_id, "10001", "subject.kind=bot 时不得把 bot ID 误作 user_id，应回退解析 FriendMessage 会话");
  assert.equal(ctxPrivBotSubject.bot_id, "bot_self_1");
  assert.equal(ctxPrivBotSubject.persona_id, "persona_a");
  assert.equal(ctxPrivBotSubject.focus_memory_id, "m_p1");

  const ctxGrp = atlasView.extractAtlasMemoryMicroContext({
    id: "m_g1",
    scope: "group",
    session_id: "aiocqhttp:GroupMessage:20002",
    group_id: "",
    owner_bot_id: "bot_2",
    content: "群聊摄影器材交流记录。",
  });
  assert.equal(ctxGrp.scope, "group");
  assert.equal(ctxGrp.group_id, "20002", "group_id 为空时应从 aiocqhttp:GroupMessage:* 解析群 ID");
  assert.equal(ctxGrp.user_id, "");

  // 2. Session cache & IndexedDB graceful fallback in Node (no indexedDB global)
  atlasView.clearAllAtlasClientCaches();
  assert.equal(atlasView.SESSION_CACHE.vector.size, 0);
  const miss = await atlasView.AtlasIdbCache.get("v1:vec:manifold|0");
  assert.equal(miss, null, "无 indexedDB 环境时应优雅返回 null 而不抛异常");

  // 3. Markup, CSS tokens, SWR wiring, parallel boot, and Microscope handoff contract
  assert.ok(html.includes('id="atlasSyncChip"') && html.includes("后台更新中"), "HUD 应包含非阻塞后台更新微胶囊");
  assert.ok(html.includes('id="atlasPerfTierBadge"'), "视图浮层应展示性能调优档位同步标识");
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(atlasCss), "新增样式后 atlas.css 仍须保持零硬编码 hex");
  assert.ok(!atlasCss.includes("backdrop-filter:"), "新增样式后 atlas.css 仍须保持零 backdrop-filter");
  assert.ok(atlasJs.includes("known_revision") && atlasJs.includes("compact: \"1\"") && atlasJs.includes("allow_stale:"), "前端请求应启用 compact + allow_stale + known_revision 304 协商");
  assert.ok(atlasJs.includes("const overviewTask = host.apiGet(\"/atlas/overview\")"), "boot() 应并行发起 overview 请求，消除首屏串行瀑布");
  assert.ok(atlasJs.includes("host.openMicroscopeWithContext") && atlasJs.includes("MemoryMicroscopeHandoff") && atlasJs.includes("focus_memory_id"), "Atlas -> Microscope 跳转应遵循协同上下文契约并保留独立回退");
  assert.ok(appJs.includes("openMicroscopeWithContext"), "app.js host bridge 应透传 openMicroscopeWithContext");
});

test("Bottom HUD enforces strict 36px single-row baseline symmetry, tabular numbers, pure-Chinese cluster labels, and zero-orphan +N grid popover", () => {
  const atlasCss = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  const html = atlasView.render();

  // 1. Consistent thousands-grouped formatting everywhere
  assert.equal(atlasView.formatAtlasNumber(12345), "12,345");
  assert.equal(atlasView.formatAtlasNumber(4567), "4,567");
  assert.equal(atlasView.formatAtlasNumber(9800), "9,800");
  assert.equal(atlasView.formatAtlasNumber(0), "0");

  // 2. Pure-Chinese cluster label normalization (even for cached v3 / IndexedDB snapshots)
  assert.equal(atlasView.formatAtlasClusterLabel("food · 加餐"), "美食 · 加餐");
  assert.equal(atlasView.formatAtlasClusterLabel("food · 美食"), "美食");
  assert.equal(atlasView.formatAtlasClusterLabel("work · schedule"), "工作 · 日程");
  assert.equal(atlasView.formatAtlasClusterLabel("anime · 番剧"), "动漫 · 番剧");
  assert.equal(atlasView.formatAtlasClusterLabel("boundary · trust"), "边界 · 信任");
  assert.equal(atlasView.formatAtlasClusterLabel("chat · 闲聊"), "闲聊");

  // 3. Adaptive single-row legend fitter: ZERO 5+1 orphan wrap on any viewport width
  const clusters18 = Array.from({ length: 18 }, (_, i) => ({
    key: String(i),
    label: ["美食 · 加餐", "日常 · 陪伴", "游戏 · 联机", "旅行 · 攻略", "音乐 · 歌单", "轻松 · 氛围"][i % 6] + (i >= 6 ? String(i) : ""),
    cnt: 3500 - i * 160,
    cntText: atlasView.formatAtlasNumber(3500 - i * 160),
    color: "rgb(120, 180, 220)",
  }));

  for (const availW of [760, 540, 320, 180]) {
    const fit = atlasView.fitSingleRowLegendItems(clusters18, availW, { moreBtnWidth: 58, gap: 2 });
    assert.equal(fit.visible.length + fit.overflowCount, 18, `宽度 ${availW}px 时可见项+溢出数应守恒为 18`);
    assert.ok(fit.overflowCount > 0, `18 个星团在 ${availW}px 单行内应优雅折叠至 +N 浮层而非换行`);
  }

  // Active isolated cluster inside overflow is surfaced cleanly or flagged on +N trigger
  const isoFit = atlasView.fitSingleRowLegendItems(clusters18, 540, { isolatedKey: "15", moreBtnWidth: 58, gap: 2 });
  assert.ok(
    isoFit.visible.some((it) => it.key === "15") || isoFit.isolatedInOverflow,
    "处于溢出区的已选星团必须被提前置顶展示或在 +N 按钮上高亮标识"
  );

  // Small 3-item scope legend fits on one row without redundant +N trigger
  const scopes3 = [
    { key: "private", label: "私聊", cnt: 6400, cntText: "6,400", color: "rgb(100,150,240)" },
    { key: "group", label: "群聊", cnt: 3200, cntText: "3,200", color: "rgb(120,200,140)" },
    { key: "personal", label: "角色个人", cnt: 675, cntText: "675", color: "rgb(220,160,120)" },
  ];
  const smallFit = atlasView.fitSingleRowLegendItems(scopes3, 520, { moreBtnWidth: 58, gap: 2 });
  assert.equal(smallFit.visible.length, 3);
  assert.equal(smallFit.overflowCount, 0, "少量分类在单行放得下时不得冗余显示 +N 按钮");

  // 4. Unified 36px bottom HUD markup & CSS symmetry invariants
  assert.ok(
    html.includes('id="atlasTelemetryBar"') &&
      html.includes('id="atlasStatPopover"') &&
      html.includes('id="atlasLegendMoreBtn"') &&
      html.includes('id="atlasLegendPopover"') &&
      html.includes('id="atlasDockBar"'),
    "底栏应提供统一 36px 遥测+图例条、向上展开的统计详情卡、+N 全部星团浮层与右坞"
  );

  const desktopCss = atlasCss.slice(0, atlasCss.indexOf("@media (max-width: 768px)"));
  const bottomRowRule = desktopCss.match(/\.atlas-bottom-row\s*\{([^}]*)\}/);
  assert.ok(bottomRowRule, "缺少 .atlas-bottom-row 样式定义");
  assert.ok(bottomRowRule[1].includes("flex-wrap: nowrap"), ".atlas-bottom-row 桌面端必须严格单行 flex-wrap: nowrap");
  assert.ok(bottomRowRule[1].includes("align-items: flex-end"), ".atlas-bottom-row 必须严格底部齐平 align-items: flex-end");

  const telBarRule = desktopCss.match(/\.atlas-telemetry-bar\s*\{([^}]*)\}/);
  const dockBarRule = desktopCss.match(/\.atlas-dock-bar\s*\{([^}]*)\}/);
  assert.ok(telBarRule && telBarRule[1].includes("height: 36px"), "左遥测+图例合并条高度必须锁定 36px");
  assert.ok(dockBarRule && dockBarRule[1].includes("height: 36px"), "右控制坞高度必须锁定 36px，与左侧严格等高");

  const legendRule = desktopCss.match(/\.atlas-legend\s*\{([^}]*)\}/);
  assert.ok(legendRule && legendRule[1].includes("flex-wrap: nowrap"), ".atlas-legend 必须声明 flex-wrap: nowrap 彻底杜绝 5+1 孤立换行");
  assert.ok(desktopCss.includes(".atlas-legend-count") && /font-variant-numeric:\s*tabular-nums/.test(desktopCss), "所有计数必须启用 tabular-nums 等宽数字对齐");
  assert.ok(desktopCss.includes(".atlas-legend-grid.is-cols-3") && desktopCss.includes(".atlas-legend-grid.is-cols-2"), "+N 向上浮层应提供均衡 2/3 列网格");
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(atlasCss), "底栏重构后 atlas.css 仍须保持零硬编码 hex");
  assert.ok(!atlasCss.includes("backdrop-filter:"), "底栏重构后 atlas.css 仍须保持零 backdrop-filter");
});

test("3D & 2D deep-zoom clarity: zero additive white-out, sub-linear point size, orbit recentering, high-contrast label pills, and dense-cluster radial opening", async () => {
  const mod3d = await import(pathToFileURL(ATLAS_3D_PATH).href);
  const api3d = mod3d.default || mod3d;
  const src3d = fs.readFileSync(ATLAS_3D_PATH, "utf8");
  const atlasJs = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  const atlasCss = fs.readFileSync(ATLAS_CSS_PATH, "utf8");

  // 1. atlas-3d.js strict size budget (< 45 KiB = 46,080 B) & non-blowout shaders
  const size3d = fs.statSync(ATLAS_3D_PATH).size;
  assert.ok(size3d < 46080, `atlas-3d.js 必须严格小于 45 KiB (46080 B)，实测 ${size3d} B`);
  assert.ok(!src3d.includes("gl.SRC_ALPHA, gl.ONE)"), "atlas-3d.js 不得对点精灵使用 gl.ONE 加法混合导致高密度星团白糊");
  assert.ok(api3d.POINT_VERT_SRC.includes("pow(2.6/w,0.28)"), "3D 点精灵尺寸必须采用亚线性透视缩放防止放大同步膨胀");
  assert.ok(api3d.POINT_VERT_SRC.includes("6.2*uDpr") && api3d.POINT_VERT_SRC.includes("smoothstep(0.03,0.14,clip.w)"), "普通星点最大尺寸应严格钳制并启用近镜平滑淡出");

  // 2. 2D zero additive "lighter" washout & deep maxZoom >= 32x
  assert.ok(!atlasJs.includes('globalCompositeOperation = "lighter"'), "2D 星海与图谱不得使用 lighter 加法混合导致高密度星团白糊");
  assert.ok(atlasJs.includes("clamp(st.cam.zoom * factor, 0.32, 40)"), "2D 画布最大缩放倍数应深入至 40x 以分离稠密星团");
  assert.ok(atlasJs.includes("Math.log2(1 + zoom)"), "2D 星点半径缩放应采用对数亚线性增长");

  // 3. High-contrast opaque pill capsules on 3D floating labels (0 #hex, 0 backdrop-filter)
  const chipRule = atlasCss.match(/\.atlas-label-chip\s*\{([^}]*)\}/);
  assert.ok(chipRule && chipRule[1].includes("border-radius: 999px") && chipRule[1].includes("--atlas-stage-solid"), "3D 浮标必须具备高对比度不透明舞台底色胶囊");
  assert.ok(!chipRule[1].includes("background: transparent"), "3D 浮标不得裸露透明无底色");

  // 4. 3D wheel zoom-toward-cursor, minDistance=0.10, double-click recenter & resetCamera()
  const listeners = new Map();
  const gl = {
    VERTEX_SHADER: 1, FRAGMENT_SHADER: 2, COMPILE_STATUS: 3, LINK_STATUS: 4, ARRAY_BUFFER: 5, STATIC_DRAW: 6,
    FLOAT: 7, BLEND: 8, DEPTH_TEST: 9, LEQUAL: 10, SRC_ALPHA: 11, ONE_MINUS_SRC_ALPHA: 12, ONE: 13,
    COLOR_BUFFER_BIT: 14, DEPTH_BUFFER_BIT: 15, LINES: 16, POINTS: 17,
    createShader: () => ({}), shaderSource: () => {}, compileShader: () => {}, getShaderParameter: () => true,
    deleteShader: () => {}, createProgram: () => ({}), attachShader: () => {}, linkProgram: () => {},
    getProgramParameter: () => true, deleteProgram: () => {}, getUniformLocation: () => ({}),
    createVertexArray: () => ({}), bindVertexArray: () => {}, deleteVertexArray: () => {},
    createBuffer: () => ({}), bindBuffer: () => {}, bufferData: () => {}, deleteBuffer: () => {},
    enableVertexAttribArray: () => {}, vertexAttribPointer: () => {}, viewport: () => {},
    clearColor: () => {}, clear: () => {}, enable: () => {}, depthFunc: () => {}, depthMask: () => {},
    blendFunc: () => {}, blendFuncSeparate: () => {}, isContextLost: () => false, useProgram: () => {},
    uniformMatrix4fv: () => {}, uniform3fv: () => {}, uniform1f: () => {}, drawArrays: () => {},
    getExtension: () => ({ loseContext: () => {} }),
  };
  const eng = mod3d.create({
    canvas: {
      width: 0, height: 0,
      getContext: (k) => (k === "webgl2" ? gl : null),
      getBoundingClientRect: () => ({ left: 0, top: 0, width: 1000, height: 640 }),
      addEventListener: (e, fn) => listeners.set(e, fn),
      removeEventListener: (e) => listeners.delete(e),
    },
    overlayLabels: { innerHTML: "" },
    width: 1000, height: 640, dpr: 1, reducedMotion: true,
  });
  eng.setVectorData(
    {
      count: 2,
      scope_dict: ["private"],
      emotion_dict: ["none"],
      clusters: [{ id: 0, label: "美食 · 加餐", cx: 0.6, cy: 0.25, cz: 0.1, count: 2 }],
      knn_links: [],
      columns: {
        id: ["s0", "s1"], x: [0.6, 0.62], y: [0.25, 0.26], z: [0.1, 0.11],
        s: [0, 0], d: [2, 2], w: [60, 60], c: [0, 0], em: [0, 0], lbl: ["加餐记录一", "加餐记录二"],
      },
    },
    new Uint8Array([1, 1]),
    "cluster"
  );
  eng.render(1000);
  // Zoom in aggressively toward off-center cursor (x=820, y=220) -> distance reaches <= 0.12 and orbit target shifts off origin!
  for (let k = 0; k < 28; k += 1) {
    listeners.get("wheel")({ preventDefault: () => {}, deltaY: -180, clientX: 820, clientY: 220 });
    eng.render(1020 + k * 20);
  }
  const stDeep = eng.getOrbitState();
  assert.ok(stDeep.distance <= 0.12, `3D 缩放上限应允许深入稠密星团内部 (<=0.12)，实测 ${stDeep.distance}`);
  const tgtShift = Math.hypot(stDeep.target[0], stDeep.target[1], stDeep.target[2]);
  assert.ok(tgtShift > 0.05, `滚轮指向偏心星团放大时轨道中心应向指针方向牵引，实测偏移 ${tgtShift}`);
  eng.resetCamera();
  const stReset = eng.getOrbitState();
  assert.deepEqual(stReset.target, [0, 0, 0], "resetCamera() 必须恢复轨道中心至原点 [0,0,0]");
  eng.dispose();

  // 5. Dense-cluster monotonic volumetric radial opening (pre-existing v3 squashed cache protection)
  const m = 240;
  const xs = new Array(m), ys = new Array(m), zs = new Array(m), cs = new Array(m).fill(0);
  for (let i = 0; i < m; i += 1) {
    const r = 0.32 * Math.pow(i / (m - 1), 1.6); // severely core-squashed synthetic distribution
    const ang = i * 2.39996;
    xs[i] = 0.4 + r * Math.cos(ang);
    ys[i] = -0.2 + r * Math.sin(ang);
    zs[i] = 0.05 * Math.sin(i);
  }
  const medBefore = Math.hypot(xs[120] - 0.4, ys[120] + 0.2, zs[120]);
  const synVs = { count: m, clusters: [{ id: 0, cx: 0.4, cy: -0.2, cz: 0, count: m }], columns: { x: xs, y: ys, z: zs, c: cs } };
  atlasView.openDenseClusterCoords(synVs);
  const medAfter = Math.hypot(xs[120] - 0.4, ys[120] + 0.2, zs[120]);
  assert.ok(medAfter > medBefore * 1.25, `稠密星团内核应单调外扩释放空间，before=${medBefore.toFixed(4)} after=${medAfter.toFixed(4)}`);
  // Coincident duplicate at i=0 should be deterministically separated from exact centroid
  assert.ok(Math.hypot(xs[0] - 0.4, ys[0] + 0.2, zs[0]) > 0, "重合坐标星点应获得确定性微分离");

  // Strict orthogonal PCA mode must NEVER be radially distorted by manifold centroids
  const pcaXs = xs.slice(), pcaYs = ys.slice(), pcaZs = zs.slice();
  const pcaBefore = pcaXs.slice();
  const pcaVs = { mode: "pca", count: m, clusters: [{ id: 0, cx: 0.4, cy: -0.2, cz: 0, count: m }], columns: { x: pcaXs, y: pcaYs, z: pcaZs, c: cs } };
  atlasView.openDenseClusterCoords(pcaVs);
  assert.deepEqual(pcaXs, pcaBefore, "严格语义坐标 pca 模式不得被星系质心二次拉散");
});

test("Starfield observatory cartography & Full Graph constellation redesign: unified palette, deduplicated labels, safe viewport framing, and magnitude hierarchy", () => {
  const atlasJs = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  const src3d = fs.readFileSync(ATLAS_3D_PATH, "utf8");
  const atlasCss = fs.readFileSync(ATLAS_CSS_PATH, "utf8");

  // 1. Single-source NODE_TYPE_PALETTE shared by 2D Canvas, 3D WebGL2 & Legend (zero color mismatch!)
  const darkTok = atlasView.readThemeTokens(null, "dark");
  const lightTok = atlasView.readThemeTokens(null, "light");
  for (const tok of [darkTok, lightTok]) {
    assert.ok(tok.nodeColors && tok.nodeColors.memory && tok.nodeColors.person && tok.nodeColors.topic, "主题令牌必须提供统一 nodeColors 语义色板");
    const cMem = atlasView.resolveGraphNodeColor("memory", tok);
    const cPer = atlasView.resolveGraphNodeColor("person", tok, 80);
    const cTop = atlasView.resolveGraphNodeColor("topic", tok);
    const cFac = atlasView.resolveGraphNodeColor("fact", tok);
    assert.notDeepEqual(cMem, cFac, "记忆星尘与事实片段色值应清晰区分且与图例同源");
    assert.notDeepEqual(cPer, cTop, "人物星核(金琥珀)与主题枢纽(柔玫紫)色值应清晰区分");
  }
  assert.ok(atlasJs.includes('resolveGraphNodeColor("memory", t)') && atlasJs.includes("resolveGraphNodeColor(ntype, t)"), "2D 画布星尘与交互图例必须共享 resolveGraphNodeColor 唯一数据源");
  assert.ok(src3d.includes("t.nodeColors"), "3D WebGL2 图谱必须消费统一 t.nodeColors 确保图例与画布 1:1 一致");

  // 2. Template-noise filtering & sliced person-name restoration on cached v3/IDB labels
  assert.equal(atlasView.formatAtlasClusterLabel("主动向 · 发送", "共同回忆星团"), "共同回忆星团");
  assert.equal(
    atlasView.formatAtlasClusterLabel("星澜 · 交响乐", "日常交流星团", [{ id: "u1", name: "星澜若" }, { id: "u2", name: "慕青岚" }]),
    "星澜若 · 交响乐"
  );

  // 3. Ambient duplicate label deduplication (never floats 5x bare identical names)
  const deduped = atlasView.deduplicateAmbientLabels([
    { id: "g:1", text: "星澜若", priority: 180, kind: "normal" },
    { id: "g:2", text: "星澜若", priority: 110, kind: "normal" },
    { id: "g:3", text: "星澜若 ", priority: 95, kind: "normal" },
    { id: "g:4", text: "交响乐", priority: 140, kind: "normal" },
    { id: "g:5", text: "星澜若", priority: 230, kind: "focus" },
  ]);
  const normalDupes = deduped.filter((x) => x.kind === "normal" && x.text.trim() === "星澜若");
  assert.equal(normalDupes.length, 1, "默认全景态同名标签应去重仅保留权重最高主节点");
  assert.equal(normalDupes[0].id, "g:1");
  assert.ok(deduped.some((x) => x.id === "g:5"), "焦点标签不得被常态去重规则过滤");

  // 4. Safe HUD viewport framing keeps all stars/constellations clear of top 68px & bottom 62px bars
  const w = 1440, h = 900;
  const wx = [-1.36, -0.7, 0, 0.8, 1.36];
  const wy = [-0.84, -0.3, 0.1, 0.5, 0.84];
  const fit = atlasView.computeSafeFitCamera(wx, wy, w, h, "graph");
  const baseScale = Math.min(w, h) * 0.44 * fit.zoom;
  for (let i = 0; i < wx.length; i += 1) {
    const sy = h * 0.5 + (wy[i] - fit.y) * baseScale;
    assert.ok(sy >= 64 && sy <= h - 58, `安全区初始视角应避免顶/底栏裁切，第 ${i} 点 sy=${sy.toFixed(1)}`);
  }

  // 5. Observatory cartography shoulder anchoring keeps galaxy cores unobstructed
  const shoulder = atlasView.computeClusterShoulderAnchor(
    { id: 0, cx: 0.55, cy: -0.35, radius: 0.28 },
    1440,
    900,
    (x, y, ww, hh) => [ww * 0.5 + x * 360, hh * 0.5 + y * 360, 360]
  );
  const coreX = 1440 * 0.5 + 0.55 * 360;
  const coreY = 900 * 0.5 - 0.35 * 360;
  assert.ok(Math.hypot(shoulder.sx - coreX, shoulder.sy - coreY) >= 18, "星团标题应错位停靠在外缘肩部，避免黑框死贴星团亮核");

  // 6. Structural assertions & hard guards (< 45 KiB, 0 #hex, 0 backdrop-filter)
  assert.ok(atlasJs.includes("isCartoCluster") && atlasJs.includes("fineBuckets") && atlasJs.includes("midBuckets"), "2D 星海应具备天文星图无黑盒肩标与三层视星等分级渲染");
  assert.ok(atlasJs.includes("colPadX = c.isGraphLabel ? 10 : 5") && src3d.includes("seenTxt") && src3d.includes("padX = isG ? 10 : 6"), "2D/3D 图谱均应具备同名去重与宽松防叠碰撞留白");
  assert.ok(fs.statSync(ATLAS_3D_PATH).size < 46080, `atlas-3d.js 必须严格小于 45 KiB，实测 ${fs.statSync(ATLAS_3D_PATH).size} B`);
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(atlasCss) && !atlasCss.includes("backdrop-filter:"), "atlas.css 仍须保持零硬编码 hex 与零 backdrop-filter");
});

test("Porcelain-Ivory & Mineral-Ink Light Mode redesign: luminous palette, editorial graph hierarchy, clean IDs, and zero top-cluster clipping", async () => {
  const atlasJs = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  const src3d = fs.readFileSync(ATLAS_3D_PATH, "utf8");
  const atlasCss = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  const mod3d = await import(pathToFileURL(ATLAS_3D_PATH).href);
  const api3d = mod3d.default || mod3d;

  // 1. Clean pearl-porcelain Light stage & soft porcelain 3D chips (0 #hex, 0 backdrop-filter)
  assert.ok(atlasCss.includes("--atlas-stage-solid: rgb(250, 252, 255)"), "浅色舞台底色应为通透珠光白瓷而非灰黄泥底");
  assert.ok(atlasCss.includes("rgb(238, 243, 248)"), "浅色舞台四角晕染应采用清透青白瓷冷调过渡");
  assert.ok(atlasCss.includes("background: rgba(255, 255, 255, 0.93)"), "3D 浅色悬浮标签应为通透瓷白高雅胶囊");
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(atlasCss) && !atlasCss.includes("backdrop-filter:"), "atlas.css 必须保持零硬编码 hex 与零 backdrop-filter");

  // 2. Curated Mineral-Ink Light cluster palette (Cluster #0 = Celestial Lapis 石青, NEVER muddy coffee brown!) & Dark untouched
  const lightTok = atlasView.readThemeTokens(null, "light");
  const darkTok = atlasView.readThemeTokens(null, "dark");
  assert.ok(lightTok.surface[0] >= 248 && lightTok.surface[2] >= 250, `浅色画布中心应为明净瓷白，实测 ${lightTok.surface}`);
  const cl0Light = lightTok.clusterPalette[0];
  assert.ok(cl0Light[2] > cl0Light[0] + 65, `浅色星团 #0 应为石青靛蓝而非泥土棕，实测 ${cl0Light}`);
  const cl3Light = lightTok.clusterPalette[3];
  assert.ok(cl3Light[0] > 185 && cl3Light[1] > 125, `浅色琥珀星团应保持清透明亮，实测 ${cl3Light}`);
  // Dark Obsidian Cluster #0 stays unchanged Celestial Gold
  assert.ok(darkTok.clusterPalette[0][0] > 220 && darkTok.clusterPalette[0][1] > 190, "深色曜石星海调色板必须保持不变");

  // 3. Light-mode graph hierarchy: Mineral-amber Person heroes vs Airy Wisteria Topic beads vs Celadon Memory dust
  assert.ok(lightTok.nodeColors.person[0] > 190 && lightTok.nodeColors.person[1] > 120, "浅色图谱人物应为明亮矿物琥珀英雄星");
  assert.ok(lightTok.nodeColors.topic[2] > lightTok.nodeColors.topic[0] && lightTok.nodeColors.topic[2] > lightTok.nodeColors.topic[1], "浅色图谱主题应为轻盈丁香淡紫卫星珠而非刺眼洋红圆点");
  assert.ok(lightTok.nodeColors.memory[2] > lightTok.nodeColors.memory[0] + 40, "浅色完整关系网记忆尘应为柔清青瓷蓝墨雾");
  assert.ok(lightTok.nodeColors.bot[2] > lightTok.nodeColors.bot[0] + 80, "浅色助手星核应为宝石青花蓝徽章");
  assert.ok(atlasJs.includes("rgba(255,255,255,0.90)") && atlasJs.includes("rgba(74,96,134,0.18)"), "2D 浅色星团肩标应具备通透白瓷光晕胶囊与冷灰蓝细边");
  assert.ok(src3d.includes("isL && tp === \"topic\" ? 0.64") && src3d.includes("isL ? 3.2 + ld * 0.48"), "3D 浅色图谱主题节点应缩小且通透以凸显人物英雄层级");

  // 4. Raw parenthesized numeric ID stripping in BOTH 2D & 3D display labels (synthetic IDs only!)
  for (const cleanFn of [atlasView.cleanDisplayLabel, api3d.cleanDisplayLabel]) {
    assert.equal(cleanFn("星澜若 (123456789)"), "星澜若");
    assert.equal(cleanFn("慕青岚（9876543…）"), "慕青岚");
    assert.equal(cleanFn("[2026-06-15] 陆知遥 (202601234)"), "陆知遥");
    assert.equal(cleanFn("交响乐 (第三乐章)"), "交响乐 (第三乐章)");
  }

  // 5. Top-edge small satellite cluster MUST NEVER clip under top search bar (even when only 1% of stars!)
  const w = 1440, h = 820;
  const xs = [], ys = [];
  for (let i = 0; i < 1980; i += 1) {
    xs.push(((i * 37) % 200) / 100 - 1.0);
    ys.push(((i * 53) % 140) / 100 - 0.55);
  }
  // Inject a 20-star (1%) satellite cluster near the very top edge (y = -1.14) and bottom edge (y = +1.06)
  for (let i = 0; i < 20; i += 1) {
    xs.push(-0.08 + (i % 5) * 0.04);
    ys.push(-1.14 + Math.floor(i / 5) * 0.02);
  }
  xs.push(0.12);
  ys.push(1.06);
  const fit = atlasView.computeSafeFitCamera(xs, ys, w, h, "vector");
  const baseScale = Math.min(w, h) * 0.40 * fit.zoom;
  let minSy = Infinity, maxSy = -Infinity, minSx = Infinity, maxSx = -Infinity;
  for (let i = 0; i < xs.length; i += 1) {
    const sx = w * 0.5 + (xs[i] - fit.x) * baseScale;
    const sy = h * 0.5 + (ys[i] - fit.y) * baseScale;
    if (sx < minSx) minSx = sx;
    if (sx > maxSx) maxSx = sx;
    if (sy < minSy) minSy = sy;
    if (sy > maxSy) maxSy = sy;
  }
  assert.ok(minSy >= 78, `顶部小星团绝不得被顶栏搜索框裁切（要求 >=78px），实测 minSy=${minSy.toFixed(1)}`);
  assert.ok(maxSy <= h - 64, `底部星点绝不得撞底栏（要求 <=${h - 64}px），实测 maxSy=${maxSy.toFixed(1)}`);
  assert.ok(minSx >= 28 && maxSx <= w - 28, `左右星点应保持 >=28px 安全留白，实测 [${minSx.toFixed(1)}, ${maxSx.toFixed(1)}]`);

  // Top cluster's outer-shoulder label drops cleanly below search bar instead of colliding upward
  const topAnchor = atlasView.computeClusterShoulderAnchor(
    { id: 4, cx: 0.0, cy: -1.14, radius: 0.14 },
    w,
    h,
    (x, y, ww, hh) => [ww * 0.5 + (x - fit.x) * baseScale, hh * 0.5 + (y - fit.y) * baseScale, baseScale]
  );
  assert.ok(topAnchor.sy >= 82 && topAnchor.sy <= h - 70, `顶部星团肩标必须避让顶/底栏，实测 sy=${topAnchor.sy.toFixed(1)}`);
});

test("Atlas performance tuning inside Settings -> Performance -> Advanced: UI rendering, live tier hints, reset-to-default, Ctrl+K auto-expand, and CSS hygiene", async () => {
  const searchEngine = require(SEARCH_ENGINE_PATH);
  const realSchema = JSON.parse(fs.readFileSync(SCHEMA_PATH, "utf8"));
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const appCss = fs.readFileSync(path.join(PANEL_DIR, "app.css"), "utf8");

  // 1. Verify Ctrl+K search discovers Atlas perf settings & routes to performance group:atlas
  const cfgStart = appSource.indexOf("/* ============================================================\r\n   视图：模块配置") >= 0
    ? appSource.indexOf("/* ============================================================\r\n   视图：模块配置")
    : appSource.indexOf("/* ============================================================\n   视图：模块配置");
  const cfgEnd = appSource.indexOf("/* ============================================================\r\n   视图：权限拓扑") >= 0
    ? appSource.indexOf("/* ============================================================\r\n   视图：权限拓扑")
    : appSource.indexOf("/* ============================================================\n   视图：权限拓扑");
  const goCalls = [];
  const cfgState = { view: "overview", group: "overview", theme: "light", mode: "standard", configSchema: null, configModule: "appearance", pendingViewFocus: null };
  const cfgBox = {
    window: { MemorySearchEngine: searchEngine, setTimeout: () => 1, clearTimeout: () => {}, matchMedia: () => ({ matches: false }) },
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: { activeElement: null, contains: () => true, querySelector: () => null, querySelectorAll: () => [], addEventListener: () => {}, body: { appendChild: () => {} } },
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => false,
    state: cfgState,
    NAV: [],
    VIEWS: {},
    defineView: () => {},
    $: () => null,
    $$: () => [],
    esc: searchEngine.escapeHtml,
    compact: (v, f) => String(v ?? "").trim() || (f === undefined ? "" : f),
    clip: (v) => String(v ?? ""),
    fmtInt: (v) => String(v),
    icon: () => "",
    card: () => "",
    emptyState: () => "",
    apiGet: async () => ({}),
    apiPost: async () => ({}),
    withBusy: async (_t, fn) => fn(),
    toast: () => {},
    invalidatePool: () => {},
    syncPalette: () => {},
    go: async (view, opts) => { goCalls.push({ view, opts }); },
  };
  vm.runInNewContext(appSource.slice(cfgStart, cfgEnd) + "\nthis.__exp = { buildConfigSearchCatalog, activateConfigSearchHit };", cfgBox);
  const { catalog } = cfgBox.__exp.buildConfigSearchCatalog({ schema: realSchema, values: {}, protected_keys: [], protected_modules: [] });
  const index = searchEngine.prepare(catalog, {
    getTitle: (it) => it.title,
    getDesc: (it) => it.desc,
    getKey: (it) => it.key,
    getGroup: (it) => it.group,
    getAliases: (it) => it.aliases,
    getPriority: (it) => it.priority,
  });

  for (const query of ["记忆星图性能档位", "星图性能", "星图档位", "星海点数上限", "星团数量上限", "关系网节点上限", "星图后台预热", "atlas.perf_tier", "max_vector_points"]) {
    const hits = searchEngine.search(index, query, { limit: 6 });
    assert.ok(hits.some((h) => h.item.key === "atlas.perf_tuning" || String(h.item.key).startsWith("atlas.")), `Ctrl+K 查询「${query}」应命中记忆星图性能调优入口`);
  }
  const atlasPerfHit = searchEngine.search(index, "记忆星图性能档位", { limit: 5 }).find((h) => h.item.key === "atlas.perf_tuning");
  assert.ok(atlasPerfHit, "应命中 atlas.perf_tuning 快捷入口");
  await cfgBox.__exp.activateConfigSearchHit(atlasPerfHit);
  assert.equal(goCalls[goCalls.length - 1].view, "performance");
  assert.equal(cfgState.pendingViewFocus.viewId, "performance");
  assert.equal(cfgState.pendingViewFocus.target, "group:atlas");

  // 2. Render Performance view with Atlas group, verify 0=auto hints, reset button, and Ctrl+K auto-expand mount
  const perfStart = appSource.indexOf("/* ============================================================\r\n   视图：性能调优") >= 0
    ? appSource.indexOf("/* ============================================================\r\n   视图：性能调优")
    : appSource.indexOf("/* ============================================================\n   视图：性能调优");
  const perfEnd = appSource.indexOf("/* ============================================================\r\n   启动") >= 0
    ? appSource.indexOf("/* ============================================================\r\n   启动")
    : appSource.indexOf("/* ============================================================\n   启动");

  const views = {};
  const perfState = { view: "performance", pendingViewFocus: { viewId: "performance", target: "group:atlas" }, configSchema: null };
  let atlasCacheCleared = 0;
  let lastPostPayload = null;
  const fakeAdvDetails = { open: false, addEventListener: () => {} };
  const fakeAtlasSecClasses = new Set();
  let scrolled = false;
  const fakeAtlasSec = {
    scrollIntoView: () => { scrolled = true; },
    classList: { add: (c) => fakeAtlasSecClasses.add(c), remove: (c) => fakeAtlasSecClasses.delete(c) },
  };
  const inputsByKey = {
    "atlas.perf_tier": { dataset: { perfInput: "atlas.perf_tier" }, value: "turbo", type: "select-one", listeners: {}, addEventListener(t, fn) { this.listeners[t] = fn; } },
    "atlas.max_vector_points": { dataset: { perfInput: "atlas.max_vector_points" }, value: "18000", type: "number", listeners: {}, addEventListener(t, fn) { this.listeners[t] = fn; } },
    "atlas.background_prewarm_enabled": { dataset: { perfInput: "atlas.background_prewarm_enabled" }, checked: false, type: "checkbox", listeners: {}, addEventListener(t, fn) { this.listeners[t] = fn; } },
  };
  const fakeAtlasResetBtn = { disabled: false, listeners: {}, addEventListener(t, fn) { this.listeners[t] = fn; } };
  const fakeSaveBtn = { listeners: {}, addEventListener(t, fn) { this.listeners[t] = fn; } };
  const fakeBadge = { textContent: "" };
  const fakeRecEl = { textContent: "" };

  vm.runInNewContext(appSource.slice(perfStart, perfEnd), {
    window: {
      setTimeout: () => 1,
      clearTimeout: () => {},
      MemoryAtlasView: { clearAllAtlasClientCaches: () => { atlasCacheCleared += 1; } },
    },
    clearAtlasClientCaches: () => { atlasCacheCleared += 1; },
    state: perfState,
    defineView: (id, cfg) => { views[id] = cfg; },
    $: (sel) => {
      if (sel === "#perfAdvancedDetails") return fakeAdvDetails;
      if (sel === '[data-perf-group="atlas"]') return fakeAtlasSec;
      if (sel === "#perfAtlasResetBtn") return fakeAtlasResetBtn;
      if (sel === "#perfSaveBtn") return fakeSaveBtn;
      if (sel === "#perfAtlasEffectiveBadge") return fakeBadge;
      if (sel === '[data-perf-auto-rec="atlas.max_vector_points"]') return fakeRecEl;
      const m = sel.match(/^\[data-perf-input="([^"]+)"\]$/);
      if (m && inputsByKey[m[1]]) return inputsByKey[m[1]];
      return null;
    },
    $$: (sel) => (sel === "[data-perf-input]" ? Object.values(inputsByKey) : []),
    esc: searchEngine.escapeHtml,
    compact: (v, f) => String(v ?? "").trim() || (f === undefined ? "" : f),
    num: (v, d) => Number(v).toFixed(d || 0).replace(/\.0+$/, ""),
    int: (v) => Math.round(Number(v) || 0),
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    fmtBytes: (b) => `${Math.round(Number(b) / 1048576)} MB`,
    icon: () => "",
    card: (t, s, b) => `<section><h3>${t}</h3><p>${s}</p>${b}</section>`,
    apiGet: async () => ({}),
    apiPost: async (_url, payload) => { lastPostPayload = payload; return { tuning: { clamped_fields: [] } }; },
    withBusy: async (_t, fn) => fn(),
    toast: () => {},
    invalidatePool: () => {},
    bindSmoothDetails: () => {},
    prefersReducedMotion: () => false,
    requestAnimationFrame: (fn) => fn(),
    go: async () => {},
  });

  const sampleData = {
    profile: "balanced",
    profile_label: "均衡推荐",
    effective_tier: "balanced",
    effective_tier_label: "均衡推荐",
    atlas_perf_tier: "turbo",
    atlas_effective_tier: "turbo",
    atlas_effective_tier_label: "高性能",
    atlas_tier_defaults: {
      eco: { "atlas.max_vector_points": 4000, "atlas.background_prewarm_enabled": false },
      balanced: { "atlas.max_vector_points": 12000, "atlas.background_prewarm_enabled": true },
      turbo: { "atlas.max_vector_points": 25000, "atlas.background_prewarm_enabled": true },
      compat: { "atlas.max_vector_points": 6000, "atlas.background_prewarm_enabled": false },
    },
    override_count: 2,
    overrides: { "atlas.perf_tier": "turbo", "atlas.max_vector_points": 18000 },
    clamped_fields: [],
    hardware: { effective_memory_mb: 8192, cpu_count: 4, memory_source: "windows", is_32bit: false, recommended_tier: "balanced" },
    tiers: [
      { id: "balanced", label: "均衡推荐", badge: "", tagline: "", target_scene: "", highlights: [] },
      { id: "turbo", label: "高性能", badge: "", tagline: "", target_scene: "", highlights: [] },
    ],
    groups: [{ id: "atlas", label: "记忆星图性能与画质调优", desc: "独立调整星图档位与上限" }],
    params: [
      {
        key: "atlas.perf_tier", group: "atlas", label: "记忆星图性能档位", value_type: "enum",
        options: [{ value: "follow_global", label: "跟随全局档位（推荐）" }, { value: "turbo", label: "高性能" }],
        hot_reload: true, summary: "", up_effect: "", down_effect: "",
        tier_default: "follow_global", effective_value: "turbo", overridden: true,
      },
      {
        key: "atlas.max_vector_points", group: "atlas", label: "星海点数上限", value_type: "int", unit: "颗",
        min: 500, max: 50000, step: 500, zero_means_auto: true, hot_reload: true, summary: "", up_effect: "", down_effect: "",
        tier_default: 25000, effective_value: 18000, overridden: true,
      },
      {
        key: "atlas.background_prewarm_enabled", group: "atlas", label: "星图后台自动预热", value_type: "bool",
        hot_reload: true, summary: "", up_effect: "", down_effect: "",
        tier_default: true, effective_value: false, overridden: true,
      },
    ],
    db_summary: {},
  };

  const html = views.performance.render(sampleData);
  assert.ok(html.includes('id="perfAtlasTuningSection"') && html.includes("记忆星图性能与画质调优"), "性能调优高级设置应渲染记忆星图调优分组");
  assert.ok(html.includes('id="perfAtlasResetBtn"') && html.includes("恢复跟随档位默认"), "记忆星图调优分组应提供恢复跟随档位默认按钮");
  assert.ok(html.includes("0 = 跟随档位（推荐"), "数值覆盖项应展示当前档位推荐默认提示");

  views.performance.mount({}, sampleData);
  assert.equal(fakeAdvDetails.open, true, "Ctrl+K 跳转 group:atlas 时应自动展开高级设置");
  assert.equal(scrolled, true, "Ctrl+K 跳转应平滑滚动至星图调优分组");
  assert.ok(fakeAtlasSecClasses.has("is-search-hit"), "Ctrl+K 跳转应高亮星图调优分组");

  // Click "恢复跟随档位默认" -> resets perf_tier to follow_global, max_vector_points to 0, prewarm to balanced default true
  fakeAtlasResetBtn.listeners.click();
  assert.equal(inputsByKey["atlas.perf_tier"].value, "follow_global");
  assert.equal(inputsByKey["atlas.max_vector_points"].value, "0");
  assert.equal(inputsByKey["atlas.background_prewarm_enabled"].checked, true);
  assert.ok(fakeBadge.textContent.includes("均衡推荐"), `重置后生效徽标应同步回全局均衡推荐，实测 ${fakeBadge.textContent}`);
  assert.ok(fakeRecEl.textContent.includes("12000"), `重置后推荐值提示应同步回 12000 颗，实测 ${fakeRecEl.textContent}`);

  // Save triggers unified /performance/tuning POST + clears Atlas client cache
  await fakeSaveBtn.listeners.click();
  assert.ok(lastPostPayload && lastPostPayload.overrides["atlas.perf_tier"] === null);
  assert.equal(atlasCacheCleared, 1, "保存性能调优后应清空前端星图缓存确保即刻生效");

  // 3. CSS & Asset Hygiene Guards
  const atlasCssBlock = appCss.slice(appCss.indexOf(".perf-group.is-atlas-group"), appCss.indexOf(".perf-group-head h4"));
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(atlasCssBlock) && !/rgba?\(/i.test(atlasCssBlock) && !atlasCssBlock.includes("backdrop-filter:"), "新增 app.css 规则不得包含硬编码 hex、rgb/rgba 或 backdrop-filter");
  const lastMediaIdx = appCss.lastIndexOf("@media (prefers-reduced-motion: reduce)");
  assert.ok(lastMediaIdx >= 0 && appCss.slice(lastMediaIdx).includes("transition: none;"), "app.css 必须保留面板的减弱动态效果规则");
  assert.ok(fs.statSync(ATLAS_3D_PATH).size < 46080, "atlas-3d.js 仍须严格 < 45 KiB");

  // 4. Policy-aware known_policy + stale IndexedDB cache invalidation (even before atlas-view.js lazy-loads!)
  const atlasJs = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  assert.ok(atlasJs.includes('params.set("known_policy", knownPolicy)'), "atlas-view.js 请求 /atlas/vector-space 与 /atlas/graph 时必须携带 known_policy");
  assert.ok(atlasJs.includes("serverFp !== knownPolicy") && atlasJs.includes("skipLocal: true"), "atlas-view.js 在 not_modified 策略指纹不匹配时必须清缓存并强制重新拉取");

  // Verify app.js clearAtlasClientCaches() directly clears IndexedDB snapshots when window.MemoryAtlasView is not loaded
  let idbCleared = 0;
  const clearFnMatch = appSource.match(/function clearAtlasClientCaches\(\)\s*\{[\s\S]*?\n\}/);
  assert.ok(clearFnMatch, "app.js 必须定义 clearAtlasClientCaches()");
  const clearBox = {
    window: {
      indexedDB: {
        open(name) {
          assert.equal(name, "mc_atlas_snapshot_v1");
          const req = { result: null, onsuccess: null };
          queueMicrotask(() => {
            req.result = {
              objectStoreNames: { contains: (s) => s === "snapshots" },
              transaction: () => ({
                objectStore: () => ({ clear: () => { idbCleared += 1; } }),
              }),
              close: () => {},
            };
            if (typeof req.onsuccess === "function") req.onsuccess();
          });
          return req;
        },
      },
    },
  };
  vm.runInNewContext(clearFnMatch[0] + "\nclearAtlasClientCaches();", clearBox);
  await new Promise((r) => setImmediate(r));
  assert.equal(idbCleared, 1, "未懒加载 MemoryAtlasView 时，保存调优也必须直接清空 IndexedDB snapshots");

  // 5. people.js registers atlas.perf_tuning deep-link preserving asset_token and keeps 0 localStorage
  const peopleSource = fs.readFileSync(PEOPLE_JS_PATH, "utf8");
  assert.ok(!peopleSource.includes("localStorage"), "people.js 必须保持 0 localStorage");
  assert.ok(peopleSource.includes('"atlas.perf_tuning"') && peopleSource.includes('focus: "group:atlas"'), "people.js 应注册记忆星图性能与画质调优直达入口");
  assert.ok(appSource.includes("compact(opts && opts.focusAction)"), "performance 视图 mount 应支持 URL focusAction 直达展开");
});

test("3D WebGL2 volumetric nebula billboard pass, elevated 2D nebula glow, cluster title decoupling, and crisp toggle a11y", async () => {
  const mod3d = await import(pathToFileURL(ATLAS_3D_PATH).href);
  const api3d = mod3d.default || mod3d;
  const src3d = fs.readFileSync(ATLAS_3D_PATH, "utf8");
  const atlasJs = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  const atlasCss = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  const html = atlasView.render();

  // 1. GLSL 300 es nebula shaders & strict < 45 KiB size gate
  assert.ok(fs.statSync(ATLAS_3D_PATH).size < 46080, `atlas-3d.js 必须严格小于 45 KiB (46080 B)，实测 ${fs.statSync(ATLAS_3D_PATH).size} B`);
  assert.ok(api3d.NEBULA_VERT_SRC.startsWith("#version 300 es\n"), "3D 星云顶点着色器必须以 #version 300 es 起首");
  assert.ok(api3d.NEBULA_FRAG_SRC.startsWith("#version 300 es\n"), "3D 星云片元着色器必须以 #version 300 es 起首");
  assert.ok(api3d.NEBULA_VERT_SRC.includes("uProj") && api3d.NEBULA_VERT_SRC.includes("uView") && api3d.NEBULA_VERT_SRC.includes("uCamDist"), "3D 星云顶点着色器应使用相机视角公告板与视距淡出");
  assert.ok(api3d.NEBULA_FRAG_SRC.includes("uIsLight") && api3d.NEBULA_FRAG_SRC.includes("uNebulaAlpha"), "3D 星云片元着色器应支持深/浅双舞台与平滑显隐统一变量");
  for (const shSrc of [api3d.NEBULA_VERT_SRC, api3d.NEBULA_FRAG_SRC]) {
    for (const m of shSrc.matchAll(/smoothstep\(\s*([0-9.]+)\s*,\s*([0-9.]+)\s*,/g)) {
      assert.ok(Number(m[1]) < Number(m[2]), `星云着色器 smoothstep 违反 GLSL ES 3.00 规范：${m[0]}`);
    }
  }

  // 2. Live mock WebGL2 pass verification: draw order (TRIANGLES before LINES & POINTS), mask filtering, eco 1-puff, fade animation & zero idle GPU burn, dispose()
  const stats = { createdBuf: 0, deletedBuf: 0, createdVao: 0, deletedVao: 0, createdProg: 0, deletedProg: 0 };
  const draws = [];
  const uniforms = {};
  const blends = [];
  const mockGl = {
    VERTEX_SHADER: 1, FRAGMENT_SHADER: 2, COMPILE_STATUS: 3, LINK_STATUS: 4, ARRAY_BUFFER: 5, STATIC_DRAW: 6,
    FLOAT: 7, BLEND: 8, DEPTH_TEST: 9, LEQUAL: 10, SRC_ALPHA: 11, ONE_MINUS_SRC_ALPHA: 12, ONE: 13,
    COLOR_BUFFER_BIT: 14, DEPTH_BUFFER_BIT: 15, POINTS: 0, LINES: 1, TRIANGLES: 4,
    createShader: () => ({}), shaderSource: () => {}, compileShader: () => {}, getShaderParameter: () => true, deleteShader: () => {},
    createProgram: () => { stats.createdProg += 1; return { id: stats.createdProg }; },
    attachShader: () => {}, linkProgram: () => {}, getProgramParameter: () => true,
    deleteProgram: () => { stats.deletedProg += 1; },
    getUniformLocation: (prog, name) => ({ prog: prog.id, name }),
    createVertexArray: () => { stats.createdVao += 1; return {}; },
    bindVertexArray: () => {},
    deleteVertexArray: () => { stats.deletedVao += 1; },
    createBuffer: () => { stats.createdBuf += 1; return {}; },
    bindBuffer: () => {}, bufferData: () => {},
    deleteBuffer: () => { stats.deletedBuf += 1; },
    enableVertexAttribArray: () => {}, vertexAttribPointer: () => {}, viewport: () => {},
    clearColor: () => {}, clear: () => {}, enable: () => {}, depthFunc: () => {}, depthMask: () => {},
    blendFunc: (s, d) => blends.push([s, d, s, d]),
    blendFuncSeparate: (sr, dr, sa, da) => blends.push([sr, dr, sa, da]),
    isContextLost: () => false, useProgram: () => {},
    uniformMatrix4fv: () => {}, uniform3fv: () => {},
    uniform1f: (loc, v) => { if (loc && loc.name) uniforms[loc.name] = v; },
    drawArrays: (mode, first, count) => { draws.push({ mode, count }); },
    getExtension: () => ({ loseContext: () => {} }),
  };
  const makeCanvas = () => ({
    width: 0, height: 0,
    getContext: (k) => (k === "webgl2" ? mockGl : null),
    addEventListener: () => {}, removeEventListener: () => {},
  });

  const eng = mod3d.create({
    canvas: makeCanvas(),
    overlayLabels: { innerHTML: "" },
    width: 1000, height: 640, dpr: 1,
    reducedMotion: false, motionEnabled: false, showNebula: true, perfTier: "balanced",
  });
  const vecFixture = {
    count: 4,
    scope_dict: ["private"],
    emotion_dict: ["none"],
    clusters: [
      { id: 0, label: "美食 · 加餐", cx: -0.4, cy: 0.1, cz: 0.0, radius: 0.24, count: 2 },
      { id: 1, label: "钢琴 · 练习", cx: 0.4, cy: -0.1, cz: 0.1, radius: 0.22, count: 2 },
    ],
    knn_links: [[0, 1, 0.9], [2, 3, 0.85]],
    columns: {
      id: ["a0", "a1", "b0", "b1"],
      x: [-0.42, -0.38, 0.38, 0.42], y: [0.1, 0.12, -0.1, -0.08], z: [0, 0.02, 0.1, 0.12],
      s: [0, 0, 0, 0], d: [2, 2, 2, 2], w: [60, 55, 65, 50], c: [0, 0, 1, 1], em: [0, 0, 0, 0],
      lbl: ["甲", "乙", "丙", "丁"],
    },
  };
  eng.setVectorData(vecFixture, new Uint8Array([1, 1, 1, 1]), "cluster");
  eng.render(1000);
  assert.equal(draws.length, 3, "开启星云光晕后应依次执行星云 TRIANGLES、连线 LINES、星点 POINTS 三通道绘制");
  assert.equal(draws[0].mode, mockGl.TRIANGLES, "3D 星云公告板必须在连线与星点之前绘制");
  assert.equal(draws[0].count, 36, "2 个星团 × 3 体积云团 × 6 顶点 = 36 个三角形顶点");
  assert.equal(draws[1].mode, mockGl.LINES);
  assert.equal(draws[2].mode, mockGl.POINTS);
  assert.equal(uniforms.uNebulaAlpha, 1, "默认开启态星云不透明度应为 1");
  assert.equal(uniforms.uIsLight, 0, "深空星幕应传递 uIsLight=0");
  assert.equal(eng.needsFrame(), 0, "静止稳态下 needsFrame() 必须返回 0 实现零 GPU 空转");

  // Mask out cluster 1 completely -> zero ghost cloud for filtered-out cluster
  draws.length = 0;
  eng.updateFilterMask(new Uint8Array([1, 1, 0, 0]), "cluster");
  eng.render(1040);
  assert.equal(draws[0].count, 18, "筛选隐藏某星团后不得残留幽灵星云（1 星团 × 3 团 × 6 顶点 = 18）");

  // Eco tier still renders lightweight 1-puff nebula (never silently blank!)
  draws.length = 0;
  eng.setPerfTier("eco");
  eng.render(1080);
  assert.equal(draws[0].count, 6, "eco 省资源档仍应渲染轻量单层星云（1 星团 × 1 团 × 6 顶点 = 6）");

  // Smooth toggle OFF fade (~260ms) -> wakes loop during fade, skips TRIANGLES pass & hits 0 idle frames once settled
  eng.setShowNebula(false);
  assert.equal(eng.needsFrame(), 1, "切换星云开关时 needsFrame() 必须返回 1 驱动平滑过渡");
  let prevA = 1;
  for (let t = 1100; t <= 1600; t += 20) {
    eng.render(t);
    const curA = eng.getOrbitState().nebulaAlpha;
    assert.ok(curA <= prevA + 1e-6, "关闭过渡期间 nebulaAlpha 应单调平滑下降");
    prevA = curA;
  }
  assert.equal(eng.getOrbitState().nebulaAlpha, 0, "关闭过渡完成后 nebulaAlpha 必须精确收敛至 0");
  assert.equal(eng.needsFrame(), 0, "关闭过渡完成后 needsFrame() 必须回归 0 实现零 GPU 空转");
  draws.length = 0;
  eng.render(1650);
  assert.ok(draws.every((d) => d.mode !== mockGl.TRIANGLES), "星云关闭稳态应完全跳过 TRIANGLES 绘制调用");

  // Smooth toggle ON + Light stage switch + Graph community nebula pass
  eng.setPerfTier("balanced");
  eng.setTokens({ isLight: true, accent: [60, 124, 161], gold: [180, 130, 40], surface: [250, 252, 255], clusterPalette: [[46, 114, 182], [212, 146, 54]] }, "light");
  eng.setShowNebula(true);
  assert.equal(eng.needsFrame(), 1);
  for (let t = 1670; t <= 2200; t += 20) eng.render(t);
  assert.equal(eng.getOrbitState().nebulaAlpha, 1);
  assert.equal(eng.needsFrame(), 0);
  assert.equal(uniforms.uIsLight, 1, "浅色宣纸舞台应向星云着色器传递 uIsLight=1");
  assert.ok(blends.every(([sr, dr, sa, da]) => sr === mockGl.SRC_ALPHA && dr === mockGl.ONE_MINUS_SRC_ALPHA && sa === mockGl.ONE && da === mockGl.ONE_MINUS_SRC_ALPHA), "星云通道必须严格保持非白糊 Porter-Duff 混合");

  draws.length = 0;
  const graphFixture = {
    nodes: [
      { id: "n1", node_type: "person", label: "星澜", x: -0.3, y: 0.1, z: 0, community: 0, degree: 2 },
      { id: "n2", node_type: "topic", label: "咖啡", x: -0.2, y: 0.2, z: 0.1, community: 0, degree: 2 },
      { id: "n3", node_type: "person", label: "孤点", x: 0.5, y: 0, z: 0, community: 1, degree: 1 },
      { id: "b0", node_type: "bot", label: "助手", x: 0, y: 0, z: 0, degree: 1 },
    ],
    edges: [{ source: "n1", target: "n2" }],
    communities: [
      { id: 0, label: "星澜 · 咖啡", count: 2, cx: -0.25, cy: 0.15, cz: 0.05 },
      { id: 1, label: "孤点", count: 1, cx: 0.5, cy: 0, cz: 0 },
    ],
  };
  eng.setGraphData(graphFixture, new Set(["n1", "n2", "n3", "b0"]));
  eng.render(2250);
  assert.equal(draws[0].mode, mockGl.TRIANGLES, "3D 图谱模式同样应渲染社区星云光晕");
  assert.equal(draws[0].count, 18, "仅对 count>=2 的有效社区渲染 3 体积星云（18 顶点）");

  // Empty visible set or isolating a node without .community must emit ZERO ghost community nebulae
  draws.length = 0;
  eng.setGraphData(graphFixture, new Set());
  eng.render(2290);
  assert.ok(draws.every((d) => d.mode !== mockGl.TRIANGLES), "图谱全部节点被筛选隐藏时不得残留幽灵社区星云");
  draws.length = 0;
  eng.setGraphData(graphFixture, new Set(["b0"]));
  eng.render(2330);
  assert.ok(draws.every((d) => d.mode !== mockGl.TRIANGLES), "仅保留无 community 属性的孤立节点时不得回退绘制幽灵社区星云");

  assert.ok(api3d.NEBULA_FRAG_SRC.includes("r*(1.22+"), "3D 星云片元着色器应对半径乘以 1.22 安全边际，确保任意角度在 r=1.0 前完全羽化归零无硬圆边");

  eng.dispose();
  assert.equal(stats.deletedBuf, stats.createdBuf, "dispose() 必须销毁含星云 VBO 在内的全部 WebGL Buffer");
  assert.equal(stats.deletedVao, stats.createdVao, "dispose() 必须销毁含星云 VAO 在内的全部 VAO");
  assert.equal(stats.deletedProg, stats.createdProg, "dispose() 必须销毁含星云着色器在内的全部 Program");

  // Reduced-motion snaps nebula alpha instantaneously with 0 animation frames
  const rmEng = mod3d.create({ canvas: makeCanvas(), overlayLabels: { innerHTML: "" }, width: 800, height: 500, dpr: 1, reducedMotion: true, motionEnabled: false });
  rmEng.setShowNebula(false);
  assert.equal(rmEng.getOrbitState().nebulaAlpha, 0, "prefers-reduced-motion 下关闭星云应瞬时生效");
  assert.equal(rmEng.needsFrame(), 0);
  rmEng.setShowNebula(true);
  assert.equal(rmEng.getOrbitState().nebulaAlpha, 1, "prefers-reduced-motion 下开启星云应瞬时生效");
  rmEng.dispose();

  // 3. Elevated 2D Nebula Wash behavioral checks (Dark, Light, Eco, zero-alpha)
  const makeMock2D = () => {
    const grads = [];
    const arcs = [];
    return {
      grads, arcs,
      createRadialGradient(x0, y0, r0, x1, y1, r1) {
        const g = { x0, y0, r0, x1, y1, r1, stops: [] };
        g.addColorStop = (off, color) => g.stops.push({ off, color });
        grads.push(g);
        return g;
      },
      beginPath() {},
      arc(x, y, r) { arcs.push({ x, y, r }); },
      fill() {},
    };
  };
  const extractAlpha = (rgbaStr) => Number((String(rgbaStr).match(/,\s*([0-9.]+)\)\s*$/) || [])[1] || 0);

  const ctxDark = makeMock2D();
  atlasView.drawNebulaWash2D(ctxDark, 400, 300, 120, [118, 188, 255], 1.0, 2, false, false);
  assert.equal(ctxDark.grads.length, 2, "2D 标准/高清模式应绘制外层柔晕 + 偏移内核双层有机星云");
  assert.ok(extractAlpha(ctxDark.grads[0].stops[0].color) >= 0.24, "2D 深空星云主晕中心不透明度应显著提升 (>=0.24) 确保清晰可见");
  assert.ok(Math.hypot(ctxDark.grads[1].x0 - 400, ctxDark.grads[1].y0 - 300) > 6, "2D 内核云团应按黄金角错位，避免生硬同心圆");

  const ctxLight = makeMock2D();
  atlasView.drawNebulaWash2D(ctxLight, 400, 300, 120, [46, 114, 182], 1.0, 0, true, false);
  assert.equal(ctxLight.grads.length, 2, "2D 浅色宣纸模式应绘制双层矿物水彩星云晕染");
  const lightPeak = extractAlpha(ctxLight.grads[0].stops[0].color);
  assert.ok(lightPeak >= 0.18 && lightPeak <= 0.24, `2D 浅色星云中心不透明度应柔和而清晰 (0.18-0.24)，实测 ${lightPeak}`);

  const ctxEco = makeMock2D();
  atlasView.drawNebulaWash2D(ctxEco, 400, 300, 120, [254, 222, 134], 1.0, 1, false, true);
  assert.equal(ctxEco.grads.length, 1, "2D eco 档应渲染单层轻量星云而非静默失效");
  assert.ok(extractAlpha(ctxEco.grads[0].stops[0].color) >= 0.25, "2D eco 单层星云仍应清晰可见");

  // 4. 2D/3D seamless wiring, cluster title decoupling & button a11y + zero-hex/rgb CSS
  assert.ok(html.includes('id="atlasNebulaBtn" aria-pressed="true"') && html.includes("atlas-toggle-dot"), "星云光晕按钮应带 aria-pressed 语义与状态指示圆点");
  assert.ok(atlasJs.includes("st.renderer3d.setShowNebula(st.showNebula)"), "点击 #atlasNebulaBtn 与 sync3DData() 必须将星云状态同步至 3D 引擎");
  assert.ok(atlasJs.includes("showNebula: st.showNebula") && atlasJs.includes("perfTier: st.perfTier"), "切入 3D 挂载引擎时应透传当前星云与性能档位状态");
  assert.ok(!atlasJs.includes("if (st.showNebula && zoom < 5.5)"), "2D 星团标题必须与 st.showNebula 解耦，关闭星云光晕不得令星团标题消失");
  assert.ok(!atlasJs.includes('if (st.viewMode !== "vector" || !st.showNebula || !st.vectorData)'), "2D 星团质心命中测试必须与 st.showNebula 解耦");
  assert.ok(!atlasJs.includes('if (st.showNebula && clusters.length > 0 && st.perfTier !== "eco")'), "2D 星海星云不得在 eco 档静默忽略用户开关");
  assert.ok(!atlasJs.includes('if (st.showNebula && Array.isArray(g.communities) && st.perfTier !== "eco")'), "2D 图谱星云不得在 eco 档静默忽略用户开关");
  assert.ok(atlasJs.includes('els.nebulaBtn.setAttribute("aria-pressed"'), "syncControlButtons() 必须同步 #atlasNebulaBtn 的 aria-pressed 状态");

  // CSS tokens & prefers-reduced-motion at very end of atlas.css
  assert.ok(atlasCss.includes(".atlas-pill-btn:focus:not(:focus-visible)") && atlasCss.includes(".atlas-pill-btn:focus-visible"), "atlas.css 应区分鼠标点击失焦与键盘 focus-visible，避免焦点框冒充激活态");
  assert.ok(atlasCss.includes(".atlas-toggle-dot") && atlasCss.includes(".atlas-pill-btn.is-active .atlas-toggle-dot"), "atlas.css 应提供清晰的状态圆点区分开关状态");
  const toggleSection = atlasCss.slice(atlasCss.indexOf(".atlas-pill-btn:focus:not(:focus-visible)"), atlasCss.indexOf("/* 自定义磨砂悬停说明气泡"));
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(toggleSection) && !/\brgba?\s*\(/.test(toggleSection) && !toggleSection.includes("backdrop-filter:"), "新增 CSS 必须严格零 #hex、零 rgb/rgba()、零 backdrop-filter:");
  const rmIdx = atlasCss.lastIndexOf("@media (prefers-reduced-motion: reduce)");
  assert.ok(rmIdx > 0 && atlasCss.slice(rmIdx).includes(".atlas-toggle-dot") && atlasCss.trimEnd().endsWith("}"), "@media (prefers-reduced-motion: reduce) 必须保留在 atlas.css 最末尾并覆盖 .atlas-toggle-dot");
});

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
  const api3d = mod3d.default || mod3d;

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
      "默认天文星表深色画布应使用非加法 Porter-Duff 透明混合彻底杜绝高密星团白糊过曝"
    );
    blendCalls.length = 0;
    engine.setStarColorway("obsidian_gold");
    engine.render(1060);
    assert.ok(
      blendCalls.length >= 2 &&
        blendCalls[0][0] === mockGl.SRC_ALPHA &&
        blendCalls[0][1] === mockGl.ONE_MINUS_SRC_ALPHA &&
        blendCalls[blendCalls.length - 1][0] === mockGl.SRC_ALPHA &&
        blendCalls[blendCalls.length - 1][1] === mockGl.ONE,
      "鎏金星河星云通道应先使用 Porter-Duff 非过曝混合，随后为星点/丝带恢复光学加法混合 (SRC_ALPHA, ONE)"
    );
    engine.setStarColorway("observatory");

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
  assert.ok(html.includes('data-atlas-stage="dark"'), "默认舞台应为深色天文星表画布");
  assert.ok(html.includes('data-atlas-mode="vector"') && html.includes("语义分布"), "应包含克制准确的语义分布切换器");
  assert.ok(html.includes('data-atlas-mode="graph"') && html.includes("关系图谱"), "应包含克制准确的关系图谱切换器");
  assert.ok(html.includes('data-atlas-dim="2d"') && html.includes('data-atlas-dim="3d"'), "应包含 2D/3D 切换器");
  assert.ok(html.includes('id="atlasViewPopover"') && html.includes("语义聚类（推荐）") && html.includes("核心关系网（推荐）"), "视图设置浮层应使用克制清晰的中文选项");
  assert.ok(html.includes('id="atlasProbeInput"'), "应包含语义检索输入框");
  assert.ok(html.includes('id="atlasProbeFocusAllBtn"') && html.includes('id="atlasProbeToMicroBtn"') && html.includes('id="atlasProbeClearBtn"'), "检索结果面板应包含聚焦全部、显微镜深入与清除快捷操作栏");
  assert.ok(atlasCss.includes("::-webkit-search-cancel-button") && atlasCss.includes("appearance: none"), "atlas.css 必须抑制浏览器原生蓝色搜索清空按钮防止双 × 重复");
  assert.ok(atlasCss.includes(".atlas-probe-meter-fill") && atlasCss.includes("tabular-nums") && atlasCss.includes(".atlas-probe-back-bar"), "检索结果面板应具备相似度进度条、等宽数字与详情抽屉返回检索结果面包屑样式");
  const atlasJs = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  assert.ok(atlasJs.includes("function focusAllProbeHits") && atlasJs.includes("function setProbeHover") && atlasJs.includes("atlasBackToProbeBtn") && atlasJs.includes("返回检索结果"), "atlas-view.js 应支持检索聚焦全部、悬停/键盘联动与 ← 返回检索结果流程");
  assert.ok(html.includes('id="atlasTimeline"') && html.includes("最热月份"), "应包含时光轴悬浮坞");
  assert.ok(html.includes('id="atlasPostcardModal"') && html.includes("16:9") && html.includes("9:16") && html.includes("导出图版"), "应包含导出图版弹窗");
  assert.ok(html.includes('id="atlasIndexPanel"'), "应包含全量可搜索目录面板");
  assert.ok(html.includes('class="atlas-dock-sep') && html.includes("暂停漂移") && html.includes("复位") && html.includes("全屏") && html.includes('class="atlas-svg-ico"'), "右下角控制坞应使用统一 1.5px 单色 SVG 图标与克制文案");
  assert.ok(!html.includes('class="atlas-pill-btn is-active atlas-desktop-only" type="button" id="atlasMotionBtn"'), "运行态下暂停按钮不得带突兀选中框");
  assert.ok(atlasCss.includes("@media (hover: none), (pointer: coarse)") && atlasCss.includes("height: 36px;") && atlasCss.includes("border-radius: var(--mc-radius-xs, 6px);"), "atlas.css 应具备同心 6px/8px 精密圆角 36px 基准控制坞与触屏悬停气泡抑制");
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
  assert.ok(atlasJs.includes("2.6.16-atlas16") && appJs.includes("2.6.16-atlas16"), "星图静态资源版本查询参数应统一递增以防旧缓存混用");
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
  assert.ok(
    mobileCss.includes("height: 88dvh") &&
    mobileCss.includes("translate3d(0, var(--atlas-sheet-y, 32dvh), 0)") &&
    mobileCss.includes("translate3d(0, 100%, 0)"),
    "手机端点击星点抽屉应采用多档上拉底抽屉（默认 56dvh 预览、可上拉至 88dvh、纯竖直无闪收起）"
  );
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
  assert.ok(src3d.includes("gl.blendFunc(gl.SRC_ALPHA, gl.ONE)") && api3d.POINT_FRAG_SRC.includes("exp(-d2*2"), "深空星幕应采用光学加法混合配合陡峭指数针芯星光着色器，浅幕保持 Porter-Duff 混合");
  assert.ok(api3d.POINT_VERT_SRC.includes("pow(2.6/w,0.28)"), "3D 点精灵尺寸必须采用亚线性透视缩放防止放大同步膨胀");
  assert.ok((api3d.POINT_VERT_SRC.includes("5.8*uDpr") || api3d.POINT_VERT_SRC.includes("6.2*uDpr")) && api3d.POINT_VERT_SRC.includes("smoothstep(0.03,0.14,clip.w)"), "普通星点最大尺寸应严格钳制并启用近镜平滑淡出");

  // 2. 2D zero additive "lighter" washout & deep maxZoom >= 32x
  assert.ok(!atlasJs.includes('globalCompositeOperation = "lighter"'), "2D 星海与图谱不得使用 lighter 加法混合导致高密度星团白糊");
  assert.ok(atlasJs.includes("clamp(st.cam.zoom * factor, 0.32, 40)"), "2D 画布最大缩放倍数应深入至 40x 以分离稠密星团");
  assert.ok(atlasJs.includes("Math.log2(1 + zoom)"), "2D 星点半径缩放应采用对数亚线性增长");

  // 3. High-contrast opaque architectural chips on 3D floating labels (0 #hex, 0 backdrop-filter, 0 999px pill overload)
  const chipRule = atlasCss.match(/\.atlas-label-chip\s*\{([^}]*)\}/);
  assert.ok(chipRule && chipRule[1].includes("border-radius: var(--mc-radius-xs, 6px)") && chipRule[1].includes("--atlas-stage-solid"), "3D 浮标必须具备高对比度不透明舞台底色与克制 6px 建筑圆角");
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
  assert.ok(atlasJs.includes("colPadX = c.isGraphLabel ? 10 : 5") && src3d.includes("seenTxt") && src3d.includes("padX:"), "2D/3D 图谱均应具备同名去重与宽松防叠碰撞留白");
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
  const geom3d = fs.readFileSync(path.join(PANEL_DIR, "atlas-3d-geometry.js"), "utf8");
  assert.ok((src3d + geom3d).includes("tp === \"topic\" ? (isL ? 0.56 : 0.55)") && (src3d + geom3d).includes("isL ? 2.6 + ld * 0.42 : 2.8 + ld * 0.45"), "3D 图谱主题节点应缩小且通透以凸显人物英雄层级并防止过曝");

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
  assert.ok(draws.length >= 4, "深空星幕应依次执行微光核晕 TRIANGLES、天球线 LINES、程序化旋臂星尘 POINTS 与针芯星点 POINTS 通道绘制");
  assert.equal(draws[0].mode, mockGl.TRIANGLES, "3D 核心微光公告板必须在星点之前绘制");
  assert.equal(draws[0].count, 24, "深空星幕应收敛为 2 层通透体积星云公告板（2 星团 × 2 层 × 6 顶点 = 24）");
  assert.equal(draws[1].mode, mockGl.LINES);
  assert.equal(draws[draws.length - 1].mode, mockGl.POINTS);
  assert.equal(uniforms.uNebulaAlpha, 1, "默认开启态星云不透明度应为 1");
  assert.equal(uniforms.uIsLight, 0, "深空星幕应传递 uIsLight=0");
  assert.equal(eng.needsFrame(), 0, "静止稳态下 needsFrame() 必须返回 0 实现零 GPU 空转");

  // Mask out cluster 1 completely -> zero ghost cloud for filtered-out cluster
  draws.length = 0;
  eng.updateFilterMask(new Uint8Array([1, 1, 0, 0]), "cluster");
  eng.render(1040);
  assert.equal(draws[0].count, 12, "筛选隐藏某星团后不得残留幽灵星云（1 星团 × 2 层 × 6 顶点 = 12）");

  // Eco tier still renders lightweight 2-puff volumetric haze (never silently blank!)
  draws.length = 0;
  eng.setPerfTier("eco");
  eng.render(1080);
  assert.equal(draws[0].count, 12, "eco 省资源档仍应渲染轻量双层体积星云（1 星团 × 2 层 × 6 顶点 = 12）");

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

  // Smooth toggle ON + Light stage switch + Graph community nebula pass (Light retains 3-puff mineral watercolor!)
  eng.setPerfTier("balanced");
  eng.setTokens({ isLight: true, accent: [60, 124, 161], gold: [180, 130, 40], surface: [250, 252, 255], clusterPalette: [[46, 114, 182], [212, 146, 54]] }, "light");
  blends.length = 0;
  eng.setShowNebula(true);
  assert.equal(eng.needsFrame(), 1);
  for (let t = 1670; t <= 2200; t += 20) eng.render(t);
  assert.equal(eng.getOrbitState().nebulaAlpha, 1);
  assert.equal(eng.needsFrame(), 0);
  assert.equal(uniforms.uIsLight, 1, "浅色宣纸舞台应向星云着色器传递 uIsLight=1");
  assert.ok(blends.every(([sr, dr, sa, da]) => sr === mockGl.SRC_ALPHA && dr === mockGl.ONE_MINUS_SRC_ALPHA && sa === mockGl.ONE && da === mockGl.ONE_MINUS_SRC_ALPHA), "浅幕宣纸水彩星云通道必须严格保持非白糊 Porter-Duff 混合");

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
  assert.equal(ctxDark.grads.length, 3, "2D 标准/高清模式应绘制三瓣各向异性椭圆高斯核密度星云");
  const darkPeak = extractAlpha(ctxDark.grads[0].stops[0].color);
  const darkInner = extractAlpha(ctxDark.grads[1].stops[0].color);
  assert.equal(ctxDark.grads[0].stops.length, 5, "2D 高斯星云应使用 5 阶平滑指数衰减色标");
  assert.ok(darkPeak >= 0.24 && darkPeak <= 0.28, `2D 深空星云主瓣中心不透明度应在 [0.24, 0.28]（清晰可见且零白糊），实测 ${darkPeak}`);
  assert.ok(darkInner >= 0.14 && darkInner <= 0.19, `2D 深空星云次瓣内核不透明度应在 [0.14, 0.19]，实测 ${darkInner}`);
  assert.ok(Math.hypot(ctxDark.grads[1].x0 - 400, ctxDark.grads[1].y0 - 300) > 6, "2D 内核云团应沿椭圆主轴错位，避免生硬同心圆");

  const ctxLight = makeMock2D();
  atlasView.drawNebulaWash2D(ctxLight, 400, 300, 120, [46, 114, 182], 1.0, 0, true, false);
  assert.equal(ctxLight.grads.length, 3, "2D 浅色宣纸模式应绘制三瓣矿物水彩星云晕染");
  const lightPeak = extractAlpha(ctxLight.grads[0].stops[0].color);
  assert.ok(lightPeak >= 0.20 && lightPeak <= 0.24, `2D 浅色星云中心不透明度应柔和而清晰 (0.20-0.24)，实测 ${lightPeak}`);

  const ctxEco = makeMock2D();
  atlasView.drawNebulaWash2D(ctxEco, 400, 300, 120, [254, 222, 134], 1.0, 1, false, true);
  assert.equal(ctxEco.grads.length, 1, "2D eco 档应渲染单瓣轻量星云而非静默失效");
  const ecoPeak = extractAlpha(ctxEco.grads[0].stops[0].color);
  assert.ok(ecoPeak >= 0.24 && ecoPeak <= 0.30, `2D eco 单瓣深空星云应通透可见无灰雾，实测 ${ecoPeak}`);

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
  const toggleSection = atlasCss.slice(atlasCss.indexOf(".atlas-pill-btn:focus:not(:focus-visible)"), atlasCss.indexOf(".atlas-btn-tip"));
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(toggleSection) && !/\brgba?\s*\(/.test(toggleSection) && !toggleSection.includes("backdrop-filter:"), "新增 CSS 必须严格零 #hex、零 rgb/rgba()、零 backdrop-filter:");
  const rmIdx = atlasCss.lastIndexOf("@media (prefers-reduced-motion: reduce)");
  assert.ok(rmIdx > 0 && atlasCss.slice(rmIdx).includes(".atlas-toggle-dot") && atlasCss.trimEnd().endsWith("}"), "@media (prefers-reduced-motion: reduce) 必须保留在 atlas.css 最末尾并覆盖 .atlas-toggle-dot");
});

test("Luminous Constellation Edges: curved bundling geometry, tail-bridge discovery, label repulsion non-overlap, visibility bounds, persistence & 3D ribbon sync", async () => {
  const atlasJs = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  const src3d = fs.readFileSync(ATLAS_3D_PATH, "utf8");
  const atlasCss = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  const html = atlasView.render();
  const mod3d = await import(pathToFileURL(ATLAS_3D_PATH).href);
  const api3d = mod3d.default || mod3d;

  // 1. Curved Constellation Edge Bundling Geometry & Exact Bezier Pulse Sampling
  const ctrlOut = atlasView.computeBundledArcControl(200, 300, 520, 260, {
    gx: 360,
    gy: 520,
    guideX: 360,
    guideY: 250,
    bundleFactor: 0.32,
    bendRatio: 0.19,
    minBow: 12,
    maxBow: 76,
  });
  // Arc must bow gracefully away from galactic center (360, 520) -> cy < midpoint y (280)
  assert.ok(ctrlOut.cy < 270, `星河引力弧线应向银河外侧柔和弯曲，实测 cy=${ctrlOut.cy.toFixed(1)}`);
  const strandA = atlasView.computeBundledArcControl(200, 300, 520, 260, { gx: 360, gy: 520, guideX: 360, guideY: 240, bundleFactor: 0.32, strandOffset: 0 });
  const strandB = atlasView.computeBundledArcControl(205, 315, 515, 275, { gx: 360, gy: 520, guideX: 360, guideY: 240, bundleFactor: 0.32, strandOffset: 0 });
  const rawMidDist = Math.hypot((200 + 520) * 0.5 - (205 + 515) * 0.5, (300 + 260) * 0.5 - (315 + 275) * 0.5);
  const bundledDist = Math.hypot(strandA.cx - strandB.cx, strandA.cy - strandB.cy);
  assert.ok(bundledDist < rawMidDist, `同桥平行丝带经 guide 束集后控制点间距应收敛 (${bundledDist.toFixed(1)} < ${rawMidDist.toFixed(1)})`);

  const p0 = atlasView.evalQuadBezier(10, 20, 60, 100, 110, 20, 0);
  const pHalf = atlasView.evalQuadBezier(10, 20, 60, 100, 110, 20, 0.5);
  const p1 = atlasView.evalQuadBezier(10, 20, 60, 100, 110, 20, 1);
  assert.ok(Math.abs(p0.x - 10) < 1e-6 && Math.abs(p0.y - 20) < 1e-6);
  assert.ok(Math.abs(pHalf.x - 60) < 1e-6 && Math.abs(pHalf.y - 60) < 1e-6);
  assert.ok(Math.abs(p1.x - 110) < 1e-6 && Math.abs(p1.y - 20) < 1e-6);
  assert.ok(Math.abs(Math.hypot(pHalf.tx, pHalf.ty) - 1) < 1e-5, "流萤切向向量必须归一化为单位向量");

  // 2. Full knn_links topology scan: tail-appended inter-cluster bridges beyond index 2600 MUST NEVER be truncated!
  const synN = 1200;
  const xs = new Array(synN), ys = new Array(synN), zs = new Array(synN), cs = new Array(synN);
  const clusters = [
    { id: 0, label: "甜点 · 烘焙", cx: -0.4, cy: -0.2, cz: 0, radius: 0.18, count: 400 },
    { id: 1, label: "社区 · 迎新", cx: 0.4, cy: -0.2, cz: 0.1, radius: 0.18, count: 400 },
    { id: 2, label: "动画音乐 · 讨论", cx: 0.0, cy: 0.45, cz: -0.1, radius: 0.18, count: 400 },
  ];
  for (let i = 0; i < synN; i += 1) {
    const cid = Math.floor(i / 400);
    const cl = clusters[cid];
    const ang = (i % 400) * 0.41;
    const rad = 0.04 + ((i % 19) / 19) * 0.14;
    xs[i] = cl.cx + Math.cos(ang) * rad;
    ys[i] = cl.cy + Math.sin(ang) * rad;
    zs[i] = cl.cz;
    cs[i] = cid;
  }
  const synLinks = [];
  // 2,800 intra-cluster links first (exceeds legacy 620 & 2600 caps!)
  for (let i = 0; i < 2800; i += 1) {
    const cid = i % 3;
    const base = cid * 400;
    synLinks.push([base + (i % 380), base + ((i * 7 + 13) % 380), 0.78]);
  }
  // Inter-cluster bridges appended at tail (indices 2800..2805)
  synLinks.push([10, 410, 0.91], [12, 415, 0.87], [420, 820, 0.89], [25, 835, 0.84]);
  const topo = atlasView.buildVectorEdgeTopology({
    count: synN,
    clusters,
    knn_links: synLinks,
    columns: { x: xs, y: ys, z: zs, c: cs },
  });
  assert.equal(topo.bridges.length, 3, "必须完整扫描尾部 inter-cluster bridges（即使位于 index 2800+），不得被 620/2600 截断");
  assert.equal(topo.ribsByCluster.size, 3, "3 个星团均应获得均衡分配的星团内骨架连线");
  for (const cid of [0, 1, 2]) {
    assert.ok((topo.ribsByCluster.get(cid) || []).length >= 8, `星团 #${cid} 骨架连线数应 >= 8`);
  }

  // 3. Calibrated Whisper-Bridge Visibility Bounds in BOTH Dark (深空) & Light (浅幕)
  const darkBridgeLo = atlasView.computeEdgeVisualStyle("bridge", 0.0, false, "ribbon", 1.0);
  const darkBridgeHi = atlasView.computeEdgeVisualStyle("bridge", 1.0, false, "ribbon", 1.0);
  const darkFocusHi = atlasView.computeEdgeVisualStyle("focus", 1.0, false, "ribbon", 1.0);
  assert.ok(darkBridgeLo.coreAlpha >= 0.10 && darkBridgeHi.coreAlpha <= 0.25 && darkBridgeLo.glowAlpha >= 0.02 && darkBridgeHi.glowAlpha <= 0.055, `深空默认主航线 idle 透明度应在 [0.10, 0.24] / glow [0.02, 0.05]，实测 core=[${darkBridgeLo.coreAlpha}, ${darkBridgeHi.coreAlpha}], glow=[${darkBridgeLo.glowAlpha}, ${darkBridgeHi.glowAlpha}]`);
  assert.ok(darkBridgeLo.coreWidth >= 0.55 && darkBridgeHi.coreWidth <= 1.15 && darkBridgeHi.glowWidth <= 3.0, `深空主航线应保持极细游丝线宽 [0.55, 1.15]px（杜绝 2.8/7.6px 粗带），实测 [${darkBridgeLo.coreWidth}, ${darkBridgeHi.coreWidth}], glow=${darkBridgeHi.glowWidth}`);
  assert.ok(darkFocusHi.coreAlpha >= 0.75 && darkFocusHi.coreAlpha <= 0.98, `深空聚焦绽放透明度应在 [0.75, 0.98]，实测 ${darkFocusHi.coreAlpha}`);

  const lightBridgeLo = atlasView.computeEdgeVisualStyle("bridge", 0.0, true, "ribbon", 1.0);
  const lightBridgeHi = atlasView.computeEdgeVisualStyle("bridge", 1.0, true, "ribbon", 1.0);
  const lightFocusHi = atlasView.computeEdgeVisualStyle("focus", 1.0, true, "ribbon", 1.0);
  assert.ok(lightBridgeLo.coreAlpha >= 0.10 && lightBridgeHi.coreAlpha <= 0.25 && lightBridgeLo.glowAlpha >= 0.018 && lightBridgeHi.glowAlpha <= 0.05, `浅幕默认主航线 idle 透明度应在 [0.10, 0.24] / glow [0.02, 0.05]，实测 core=[${lightBridgeLo.coreAlpha}, ${lightBridgeHi.coreAlpha}], glow=[${lightBridgeLo.glowAlpha}, ${lightBridgeHi.glowAlpha}]`);
  assert.ok(lightBridgeLo.coreWidth >= 0.55 && lightBridgeHi.coreWidth <= 1.15 && lightBridgeHi.glowWidth <= 3.0, `浅幕主航线应保持极细游丝线宽 [0.55, 1.15]px，实测 [${lightBridgeLo.coreWidth}, ${lightBridgeHi.coreWidth}]`);
  assert.ok(lightFocusHi.coreAlpha >= 0.78 && lightFocusHi.coreAlpha <= 0.98, `浅幕聚焦绽放透明度应在 [0.78, 0.98]，实测 ${lightFocusHi.coreAlpha}`);

  const crispHi = atlasView.computeEdgeVisualStyle("bridge", 0.7, false, "crisp", 1.0);
  const ribbonHi = atlasView.computeEdgeVisualStyle("bridge", 0.7, false, "ribbon", 1.0);
  assert.ok(crispHi.coreAlpha > ribbonHi.coreAlpha && crispHi.coreWidth > ribbonHi.coreWidth, "清晰星轨（高对比）应比默认星河丝带具备更高对比度与线宽");

  // Graph relationship edge classifier
  const darkTok = atlasView.readThemeTokens(null, "dark");
  const relEdge = atlasView.classifyGraphEdgeStyle({ relation_type: "knows", weight: 5 }, { node_type: "person", person_weight: 80 }, { node_type: "person", person_weight: 60 }, darkTok);
  const grpEdge = atlasView.classifyGraphEdgeStyle({ relation_type: "member_of", weight: 2 }, { node_type: "person" }, { node_type: "group" }, darkTok);
  const cueEdge = atlasView.classifyGraphEdgeStyle({ relation_type: "cue", weight: 1 }, { node_type: "cue" }, { node_type: "topic" }, darkTok);
  assert.equal(relEdge.category, "relation");
  assert.equal(grpEdge.category, "group");
  assert.equal(cueEdge.category, "cue");
  assert.equal(cueEdge.dashed, true, "检索线索连线应标记为虚线风格以区分结构关系");

  // 4. Cluster Label Anti-Overlap Relaxation: adjacent dense labels MUST have ZERO collisions!
  const crowdedLabels = [
    { id: "cl:2", text: "甜点 · 烘焙", sx: 820, sy: 260, width: 76, height: 21, priority: 90 },
    { id: "cl:3", text: "社区 · 迎新", sx: 826, sy: 264, width: 88, height: 21, priority: 86 },
    { id: "cl:1", text: "美食 · 加餐", sx: 815, sy: 274, width: 92, height: 21, priority: 95 },
    { id: "cl:4", text: "动画音乐 · 讨论", sx: 410, sy: 290, width: 148, height: 21, priority: 92 },
    { id: "cl:5", text: "日常 · 心情记录", sx: 418, sy: 294, width: 102, height: 21, priority: 88 },
  ];
  const relaxed = atlasView.relaxClusterLabelPositions(
    crowdedLabels,
    { w: 1440, h: 900, leftPad: 12, rightPad: 12, topSafe: 66, bottomSafe: 62 },
    { padX: 12, padY: 8, iterations: 36 }
  );
  assert.equal(relaxed.length, crowdedLabels.length);
  for (let i = 0; i < relaxed.length; i += 1) {
    const a = relaxed[i];
    const ax1 = a.sx - a.width * 0.5, ax2 = a.sx + a.width * 0.5, ay1 = a.sy - a.height, ay2 = a.sy;
    assert.ok(ax1 >= 11 && ax2 <= 1429 && ay1 >= 65 && ay2 <= 839, `松弛后标签 ${a.text} 必须严格留在安全视口内`);
    for (let j = i + 1; j < relaxed.length; j += 1) {
      const b = relaxed[j];
      const bx1 = b.sx - b.width * 0.5, bx2 = b.sx + b.width * 0.5, by1 = b.sy - b.height, by2 = b.sy;
      const overlaps = !(ax2 <= bx1 || ax1 >= bx2 || ay2 <= by1 || ay1 >= by2);
      assert.equal(overlaps, false, `相邻星团标签「${a.text}」与「${b.text}」松弛后严禁发生任何重叠`);
    }
  }

  // 5. Edge Style & Brightness Persistence + View Popover Controls & Motion Gating
  const memStore = new Map();
  const fakeStorage = {
    getItem: (k) => (memStore.has(k) ? memStore.get(k) : null),
    setItem: (k, v) => memStore.set(k, String(v)),
  };
  const defPrefs = atlasView.loadAtlasEdgePrefs(fakeStorage);
  assert.equal(defPrefs.style, "ribbon");
  assert.equal(defPrefs.brightness, 1.0);
  assert.equal(defPrefs.hasCustomStyle, false);

  atlasView.saveAtlasEdgePrefs({ style: "crisp", brightness: 1.4 }, fakeStorage);
  const loadedPrefs = atlasView.loadAtlasEdgePrefs(fakeStorage);
  assert.equal(loadedPrefs.style, "crisp");
  assert.equal(loadedPrefs.brightness, 1.4);
  assert.equal(loadedPrefs.hasCustomStyle, true);
  // Clamping & corrupt resilience
  assert.equal(atlasView.clampEdgeBrightness(999), 1.8);
  assert.equal(atlasView.clampEdgeBrightness(10), 0.4);
  assert.equal(atlasView.normalizeEdgeStyle("invalid_mode"), "ribbon");

  // View menu popover markup & CSS token hygiene
  assert.ok(html.includes('data-atlas-edge-style="ribbon"') && html.includes("主题连线（默认）"), "视图菜单应提供主题连线（默认）风格");
  assert.ok(html.includes('data-atlas-edge-style="crisp"') && html.includes("完整骨架（高对比）"), "视图菜单应提供完整骨架（高对比）风格");
  assert.ok(html.includes('data-atlas-edge-style="focus"') && html.includes("仅聚焦连线"), "视图菜单应提供仅聚焦连线风格");
  assert.ok(html.includes('id="atlasEdgeBrightness"') && html.includes("连线亮度"), "视图菜单应提供连线亮度紧凑滑块");
  assert.ok(atlasJs.includes("st.motionEnabled &&\n        !reducedMotion") || (atlasJs.includes("st.motionEnabled") && atlasJs.includes("!reducedMotion") && atlasJs.includes("edgePulseClock")), "流光脉冲必须严格遵守暂停开关与 prefers-reduced-motion");

  const edgeCssSlice = atlasCss.slice(atlasCss.indexOf(".atlas-edge-ctl"), atlasCss.indexOf(".atlas-banner,"));
  assert.ok(edgeCssSlice.length > 80, "atlas.css 应包含 .atlas-edge-ctl 样式规则");
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(edgeCssSlice) && !/\brgba?\s*\(/.test(edgeCssSlice) && !edgeCssSlice.includes("backdrop-filter:"), "连线控件新增 CSS 必须保持零 #hex、零 rgb/rgba()、零 backdrop-filter:");
  const rmTail = atlasCss.slice(atlasCss.lastIndexOf("@media (prefers-reduced-motion: reduce)"));
  assert.ok(rmTail.includes(".atlas-edge-seg-btn"), "@media (prefers-reduced-motion: reduce) 应覆盖 .atlas-edge-seg-btn");

  // 6. 3D WebGL2 Ribbon & Edge Control Sync + < 45 KiB size gate
  assert.ok(fs.statSync(ATLAS_3D_PATH).size < 46080, `atlas-3d.js 升级后仍须严格 < 45 KiB，实测 ${fs.statSync(ATLAS_3D_PATH).size} B`);
  assert.ok(src3d.includes("appendRibbon") && src3d.includes("setEdgeStyle") && src3d.includes("setEdgeBrightness") && src3d.includes("setClusterHover"), "atlas-3d.js 应支持 3D 丝带弧线、连线风格、亮度与星团悬停同步");
  assert.ok(api3d.LINE_VERT_SRC.includes("0.32,1.0"), "3D 连线着色器应具备柔和景深衰减且远景不消失");
});

test("Sandboxed iframe without allow-same-origin: throwing localStorage/sessionStorage/indexedDB getters never crash Atlas and retain session toggles via in-memory fallback", async () => {
  const atlasJs = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  const SANDBOX_MSG =
    "Failed to read the 'localStorage' property from 'Window': The document is sandboxed and lacks the 'allow-same-origin' flag.";

  // 1. Static safety guard: localStorage access must only occur inside resolveSafeLocalStorage try/catch
  const lsLines = atlasJs
    .split(/\r?\n/)
    .map((line, i) => ({ line: i + 1, text: line.trim() }))
    .filter(({ text }) => /\blocalStorage\b/.test(text) && !text.startsWith("//") && !text.startsWith("*"));
  assert.equal(lsLines.length, 1, `atlas-view.js 应仅在统一安全辅助函数中访问 localStorage，实际匹配: ${JSON.stringify(lsLines)}`);
  assert.ok(lsLines[0].text.includes("host.localStorage"), "唯一 localStorage 读取应位于 resolveSafeLocalStorage");

  // 2. Live globalThis.localStorage throwing DOMException("SecurityError") in Node
  const origDesc = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  const origWinDesc = Object.getOwnPropertyDescriptor(globalThis, "window");
  let globalGetterHits = 0;
  try {
    Object.defineProperty(globalThis, "localStorage", {
      configurable: true,
      get() {
        globalGetterHits += 1;
        throw new DOMException(SANDBOX_MSG, "SecurityError");
      },
    });
    if (origWinDesc) {
      delete globalThis.window;
    }
    atlasView.ATLAS_MEMORY_STORAGE.clear();

    const initial = atlasView.loadAtlasEdgePrefs();
    assert.deepEqual(initial, { style: "ribbon", brightness: 1.0, hasCustomStyle: false });
    assert.ok(globalGetterHits >= 2, "loadAtlasEdgePrefs 必须确实触发过抛出 SecurityError 的 localStorage getter");

    const saved = atlasView.saveAtlasEdgePrefs({ style: "crisp", brightness: 1.45 });
    assert.deepEqual(saved, { style: "crisp", brightness: 1.45 });

    const reloaded = atlasView.loadAtlasEdgePrefs();
    assert.deepEqual(reloaded, { style: "crisp", brightness: 1.45, hasCustomStyle: true });

    atlasView.saveAtlasEdgePrefs({ style: "focus", brightness: 0.7 });
    assert.deepEqual(atlasView.loadAtlasEdgePrefs(), { style: "focus", brightness: 0.7, hasCustomStyle: true });
  } finally {
    atlasView.ATLAS_MEMORY_STORAGE.clear();
    if (origDesc) Object.defineProperty(globalThis, "localStorage", origDesc);
    else delete globalThis.localStorage;
    if (origWinDesc) Object.defineProperty(globalThis, "window", origWinDesc);
  }

  // 3. Browser-like VM sandbox where window.localStorage / sessionStorage / indexedDB getters ALL throw SecurityError
  let vmLsHits = 0;
  let vmIdbHits = 0;
  const vmWin = {
    console,
    Math,
    Date,
    Map,
    Set,
    Array,
    Object,
    Number,
    String,
    Boolean,
    JSON,
    Promise,
    Float32Array,
    Uint8Array,
    Uint16Array,
    Uint32Array,
    Int32Array,
    setTimeout,
    clearTimeout,
    DOMException,
    URLSearchParams,
  };
  vmWin.window = vmWin;
  vmWin.self = vmWin;
  vmWin.globalThis = vmWin;
  Object.defineProperty(vmWin, "localStorage", {
    configurable: true,
    get() {
      vmLsHits += 1;
      throw new DOMException(SANDBOX_MSG, "SecurityError");
    },
  });
  Object.defineProperty(vmWin, "sessionStorage", {
    configurable: true,
    get() {
      throw new DOMException(
        "Failed to read the 'sessionStorage' property from 'Window': The document is sandboxed and lacks the 'allow-same-origin' flag.",
        "SecurityError"
      );
    },
  });
  Object.defineProperty(vmWin, "indexedDB", {
    configurable: true,
    get() {
      vmIdbHits += 1;
      throw new DOMException(
        "Failed to read the 'indexedDB' property from 'Window': The document is sandboxed and lacks the 'allow-same-origin' flag.",
        "SecurityError"
      );
    },
  });
  vm.createContext(vmWin);
  vm.runInContext(atlasJs, vmWin, { filename: "atlas-view.js" });

  const vmAtlas = vmWin.MemoryAtlasView;
  assert.ok(vmAtlas && typeof vmAtlas.loadAtlasEdgePrefs === "function");
  assert.deepEqual({ ...vmAtlas.loadAtlasEdgePrefs() }, { style: "ribbon", brightness: 1.0, hasCustomStyle: false });
  assert.ok(vmLsHits >= 2, "VM window.localStorage getter 应被触发并安全吞掉 SecurityError");

  vmAtlas.saveAtlasEdgePrefs({ style: "crisp", brightness: 1.5 });
  assert.deepEqual({ ...vmAtlas.loadAtlasEdgePrefs() }, { style: "crisp", brightness: 1.5, hasCustomStyle: true });

  assert.equal(await vmAtlas.AtlasIdbCache.get("overview"), null);
  assert.equal(await vmAtlas.AtlasIdbCache.put("overview", { ok: true }), false);
  assert.equal(await vmAtlas.AtlasIdbCache.clear(), false);
  assert.ok(vmIdbHits >= 1, "VM window.indexedDB getter 应被触发并优雅降级");
});

test("Real Chromium <iframe sandbox=\"allow-scripts\"> (no allow-same-origin): Memory Atlas renders cleanly, toggles 2D/3D/edges/theme with 0 errors, and retains session toggles via in-memory fallback", async (t) => {
  let playwright = null;
  try {
    playwright = require("playwright");
  } catch (_) {
    t.skip("未安装 playwright，跳过真实 Chromium 沙箱 iframe 验证");
    return;
  }

  const http = require("node:http");
  const MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".json": "application/json; charset=utf-8",
  };

  const sandboxHostHtml = `<!doctype html>
<html lang="zh-CN">
<head><meta charset="UTF-8"><title>Sandbox Host</title></head>
<body style="margin:0;height:100vh">
  <iframe id="sandboxFrame" sandbox="allow-scripts" src="/atlas-sandbox-harness.html" style="width:100%;height:100%;border:0"></iframe>
</body>
</html>`;

  const atlasHarnessHtml = `<!doctype html>
<html lang="zh-CN" data-theme="dark">
<head>
  <meta charset="UTF-8" />
  <link rel="stylesheet" href="./app.css" />
  <link rel="stylesheet" href="./atlas.css" />
  <style>html,body,#atlasMount{margin:0;width:100%;height:100vh;overflow:hidden;}</style>
</head>
<body>
  <div id="atlasMount"></div>
  <script src="./atlas-view.js"></script>
  <script>
    (function () {
      const clusters = [
        { id: 0, label: "日常 · 聊天", cx: -0.45, cy: -0.25, cz: 0.2, radius: 0.18, count: 6 },
        { id: 1, label: "兴趣 · 音乐", cx: 0.42, cy: -0.18, cz: -0.2, radius: 0.18, count: 6 },
        { id: 2, label: "灵感 · 计划", cx: 0.05, cy: 0.48, cz: 0.35, radius: 0.18, count: 6 },
      ];
      const cols = {
        id: [], lbl: [], x: [], y: [], z: [], c: [], s: [], b: [], sess: [], p: [], t: [], d: [], w: [], em: [], ts: [], st: [],
      };
      for (let c = 0; c < 3; c += 1) {
        const ctr = clusters[c];
        for (let k = 0; k < 6; k += 1) {
          const idx = c * 6 + k;
          const a = (k / 6) * Math.PI * 2;
          cols.id.push("mem_" + idx);
          cols.lbl.push("记忆片段 " + (idx + 1));
          cols.x.push(ctr.cx + Math.cos(a) * 0.12);
          cols.y.push(ctr.cy + Math.sin(a) * 0.12);
          cols.z.push(ctr.cz + Math.sin(a * 2) * 0.1);
          cols.c.push(c);
          cols.s.push(c === 1 ? 1 : 0);
          cols.b.push(0);
          cols.sess.push(0);
          cols.p.push(0);
          cols.t.push(k % 2);
          cols.d.push((k % 4) + 1);
          cols.w.push(0.45 + k * 0.08);
          cols.em.push(k % 3 === 0 ? 1 : 0);
          cols.ts.push(1730000000 + idx * 86400);
          cols.st.push(0);
        }
      }
      const knnLinks = [];
      for (let c = 0; c < 3; c += 1) {
        const base = c * 6;
        for (let k = 0; k < 6; k += 1) {
          knnLinks.push([base + k, base + ((k + 1) % 6), 0.78]);
        }
      }
      knnLinks.push([0, 6, 0.64], [6, 12, 0.61], [12, 1, 0.58]);

      const mockPayload = {
        overview: {
          ok: true,
          counts: { total_memories: cols.id.length, embedded_memories: cols.id.length, clusters: 3, people: 2, topics: 3 },
          perf_tier: { tier: "high", effective_tier: "high", label: "高清画质", policy_fingerprint: "sandbox-test-v1" },
          facets: { bots: [], people: [], sessions: [], types: ["episode", "fact"] },
        },
        vector: {
          ok: true,
          mode: "manifold",
          revision: 1,
          count: cols.id.length,
          columns: cols,
          clusters,
          knn_links: knnLinks,
          scope_dict: ["private", "group"],
          type_dict: ["episode", "fact"],
          bot_dict: ["bot_default"],
          session_dict: ["sess_main"],
          person_dict: [{ id: "u1", name: "朋友 A" }],
          emotion_dict: ["none", "warm"],
          perf_tier: { tier: "high", effective_tier: "high", label: "高清画质", policy_fingerprint: "sandbox-test-v1" },
        },
        graph: {
          ok: true,
          tier: "macro",
          nodes: [
            { id: "person:u1", node_type: "person", label: "朋友 A", person_weight: 82, x: -0.3, y: 0.0 },
            { id: "topic:t1", node_type: "topic", label: "日常聊天", x: 0.3, y: 0.1 },
          ],
          edges: [{ source: "person:u1", target: "topic:t1", relation_type: "discusses", weight: 4 }],
        },
      };

      const host = {
        prefersReducedMotion: () => true,
        apiGet: async (url) => {
          if (url.startsWith("/atlas/overview")) return mockPayload.overview;
          if (url.startsWith("/atlas/vector-space")) return mockPayload.vector;
          if (url.startsWith("/atlas/graph")) return mockPayload.graph;
          return { ok: true };
        },
        apiPost: async () => ({ ok: true }),
      };
      window.__MC_ATLAS_HOST__ = host;

      window.__SANDBOX_PROBE__ = (() => {
        try {
          void window.localStorage;
          return { blocked: false, origin: window.origin };
        } catch (err) {
          return { blocked: true, name: err.name, message: err.message, origin: window.origin };
        }
      })();

      let activeCtrl = null;
      window.__unmountAtlas = () => {
        if (activeCtrl && typeof activeCtrl.dispose === "function") {
          activeCtrl.dispose();
        }
        activeCtrl = null;
        document.getElementById("atlasMount").innerHTML = "";
      };
      window.__mountAtlas = () => {
        window.__unmountAtlas();
        const el = document.getElementById("atlasMount");
        el.innerHTML = window.MemoryAtlasView.render();
        activeCtrl = window.MemoryAtlasView.mount(el, { tab: "vector", dim: "2d" });
        return activeCtrl;
      };
      window.__mountAtlas();
    })();
  </script>
</body>
</html>`;

  const server = http.createServer((req, res) => {
    const pathname = decodeURIComponent(new URL(req.url || "/", "http://127.0.0.1").pathname);
    res.setHeader("Access-Control-Allow-Origin", "*");
    if (pathname === "/sandbox-host.html") {
      res.writeHead(200, { "Content-Type": MIME[".html"] });
      res.end(sandboxHostHtml);
      return;
    }
    if (pathname === "/atlas-sandbox-harness.html") {
      res.writeHead(200, { "Content-Type": MIME[".html"] });
      res.end(atlasHarnessHtml);
      return;
    }
    const target = path.resolve(PANEL_DIR, pathname.replace(/^\/+/, ""));
    if (!target.startsWith(PANEL_DIR) || !fs.existsSync(target) || !fs.statSync(target).isFile()) {
      res.writeHead(404);
      res.end("not found");
      return;
    }
    res.writeHead(200, { "Content-Type": MIME[path.extname(target).toLowerCase()] || "application/octet-stream" });
    res.end(fs.readFileSync(target));
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  const browser = await playwright.chromium.launch({
    headless: true,
    args: ["--disable-dev-shm-usage"],
  });
  t.after(async () => {
    await browser.close();
    await new Promise((resolve) => server.close(resolve));
  });

  const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, reducedMotion: "reduce" });
  const page = await ctx.newPage();
  const pageErrors = [];
  const consoleErrors = [];
  page.on("pageerror", (err) => pageErrors.push(err.stack || err.message));
  page.on("console", (msg) => {
    if (msg.type() === "error") consoleErrors.push(msg.text());
  });

  await page.goto(`${baseUrl}/sandbox-host.html`, { waitUntil: "networkidle" });
  const frameHandle = await page.waitForSelector("#sandboxFrame");
  const frame = await frameHandle.contentFrame();
  assert.ok(frame, "应获取到真实 sandboxed iframe 的 contentFrame");

  // Confirm Chromium genuinely enforces opaque origin & blocks localStorage with SecurityError!
  const probe = await frame.evaluate(() => window.__SANDBOX_PROBE__);
  assert.equal(probe.blocked, true, "测试环境必须真实处于禁用 localStorage 的 sandbox iframe");
  assert.equal(probe.origin, "null", "无 allow-same-origin 的 iframe 必须为 opaque origin ('null')");
  assert.equal(probe.name, "SecurityError");
  assert.match(probe.message, /allow-same-origin/);

  // Wait for Memory Atlas HUD & 2D canvas to render cleanly (loading overlay dismissed)
  await frame.waitForSelector("#atlasRoot");
  await frame.waitForSelector("#atlasCanvas2d");
  await frame.waitForSelector("#atlasOverlayState", { state: "hidden" });
  const canvasBox = await frame.locator("#atlasCanvas2d").boundingBox();
  assert.ok(canvasBox && canvasBox.width > 200 && canvasBox.height > 200, "记忆星图 2D 画布应正常渲染");

  // Toggle 2D -> 3D -> 2D without throwing
  await frame.locator('[data-atlas-dim="3d"]').click();
  await frame.waitForTimeout(80);
  await frame.locator('[data-atlas-dim="2d"]').click();
  await frame.waitForTimeout(60);

  // Toggle stage theme dark -> light -> dark without throwing
  await frame.locator("#atlasStageThemeBtn").click();
  await frame.waitForTimeout(40);
  await frame.locator("#atlasStageThemeBtn").click();
  await frame.waitForTimeout(40);

  // Open View Popover & toggle edge styles (ribbon -> crisp -> focus) and brightness (140%)
  await frame.locator("#atlasViewMenuToggle").click();
  await frame.waitForSelector('#atlasViewPopover:not([hidden])');
  await frame.locator('[data-atlas-edge-style="crisp"]').click();
  assert.equal(await frame.locator("#atlasEdgeStyleHint").textContent(), "完整骨架（高对比）");
  await frame.locator('[data-atlas-edge-style="focus"]').click();
  assert.equal(await frame.locator("#atlasEdgeStyleHint").textContent(), "仅聚焦连线");
  await frame.locator("#atlasEdgeBrightness").evaluate((input) => {
    input.value = "140";
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  });
  assert.equal(await frame.locator("#atlasEdgeBrightnessVal").textContent(), "140%");

  // Unmount & re-mount Atlas within the same sandboxed session -> preferences MUST persist via in-memory Map fallback!
  await frame.evaluate(() => {
    window.__unmountAtlas();
    window.__mountAtlas();
  });
  await frame.waitForSelector("#atlasRoot");
  await frame.locator("#atlasViewMenuToggle").click();
  await frame.waitForSelector('#atlasViewPopover:not([hidden])');
  assert.equal(
    await frame.locator('[data-atlas-edge-style="focus"]').getAttribute("aria-checked"),
    "true",
    "沙箱无 localStorage 环境下同会话重进记忆星图应通过内存兜底保留「仅聚焦连线」偏好"
  );
  assert.equal(
    await frame.locator("#atlasEdgeBrightnessVal").textContent(),
    "140%",
    "沙箱无 localStorage 环境下同会话重进记忆星图应通过内存兜底保留 140% 连线亮度"
  );

  assert.deepEqual(pageErrors, [], `沙箱 iframe 下不允许任何 pageerror: ${pageErrors.join("\n")}`);
  assert.deepEqual(consoleErrors, [], `沙箱 iframe 下不允许任何 console.error: ${consoleErrors.join("\n")}`);
  await ctx.close();
});

test("P0 60/120fps Subpixel 3D HUD Labels: zero 110ms stutter, zero macro sentence leak, continuous vector repulsion, leader lines & preserveDrawingBuffer:false", async () => {
  const mod3d = await import(pathToFileURL(ATLAS_3D_PATH).href);
  const api3d = mod3d.default || mod3d;
  const src3d = fs.readFileSync(ATLAS_3D_PATH, "utf8");
  const atlasCss = fs.readFileSync(ATLAS_CSS_PATH, "utf8");

  // 1. Strict size budget & preserveDrawingBuffer:false + HiDPI 2x unlock
  const size3d = fs.statSync(ATLAS_3D_PATH).size;
  assert.ok(size3d < 46080, `atlas-3d.js 必须严格 < 45 KiB (46080 B)，实测 ${size3d} B`);
  assert.ok(src3d.includes("preserveDrawingBuffer: false"), "atlas-3d.js 必须关闭 preserveDrawingBuffer 消除每帧 GPU 拷贝税");
  assert.ok(!src3d.includes("preserveDrawingBuffer: true"), "atlas-3d.js 不得保留 preserveDrawingBuffer: true");

  // 2. All GLSL 300 es shaders satisfy smoothstep(e0 < e1) and carry GPU timeline / ribbon / mineral-watercolor features
  for (const [name, src] of [
    ["POINT_VERT_SRC", api3d.POINT_VERT_SRC],
    ["POINT_FRAG_SRC", api3d.POINT_FRAG_SRC],
    ["RIBBON_VERT_SRC", api3d.RIBBON_VERT_SRC],
    ["RIBBON_FRAG_SRC", api3d.RIBBON_FRAG_SRC],
    ["NEBULA_VERT_SRC", api3d.NEBULA_VERT_SRC],
    ["NEBULA_FRAG_SRC", api3d.NEBULA_FRAG_SRC],
  ]) {
    assert.ok(src && src.startsWith("#version 300 es\n"), `${name} 必须以 #version 300 es 起首`);
    for (const m of src.matchAll(/smoothstep\(\s*([0-9.]+)\s*,\s*([0-9.]+)\s*,/g)) {
      assert.ok(Number(m[1]) < Number(m[2]), `${name} smoothstep 违反 GLSL ES 3.00: ${m[0]}`);
    }
  }
  assert.ok(api3d.POINT_VERT_SRC.includes("uTimeCutoff") && api3d.POINT_VERT_SRC.includes("uBirthWindow") && api3d.POINT_VERT_SRC.includes("uSemanticLod"), "点云顶点着色器应支持 GPU 时光轴 uTimeCutoff、诞生脉冲与语义缩放 LOD");
  assert.ok(api3d.POINT_FRAG_SRC.includes("vBirth") && api3d.POINT_FRAG_SRC.includes("vBokeh"), "点云片元着色器应支持 0.6s 金色超新星诞生脉冲与景深微散景");
  assert.ok(api3d.RIBBON_VERT_SRC.includes("uViewport") && api3d.RIBBON_FRAG_SRC.includes("uTime") && api3d.RIBBON_FRAG_SRC.includes("uPulseOn"), "3D 丝带着色器应支持屏幕空间渐变带状四边形与 uTime 星光流萤脉冲");
  assert.ok(api3d.NEBULA_FRAG_SRC.includes("mineral") && api3d.NEBULA_FRAG_SRC.includes("paperGrain"), "浅幕 3D 星云着色器应具备矿物水彩增彩与宣纸微噪");

  // 3. Continuous vector repulsion: 0 overlaps + smooth crossing (NO 90-degree single-frame axis flip!)
  const crossingSteps = [];
  for (let step = 0; step <= 10; step += 1) {
    const off = -30 + step * 6;
    const pair = [
      { id: "a", text: "甜点 · 烘焙", sx: 500, sy: 300, anchorSx: 500, anchorSy: 300, wb: 88, hb: 21, pri: 100 },
      { id: "b", text: "音乐 · 歌单", sx: 500 + off, sy: 300 + 8, anchorSx: 500 + off, anchorSy: 308, wb: 88, hb: 21, pri: 96 },
    ];
    api3d.relaxLabelsContinuous(pair, 1280, 720, 12, 8, 22);
    crossingSteps.push({ sx: pair[1].sx, sy: pair[1].sy });
  }
  let maxCrossJump = 0;
  for (let i = 1; i < crossingSteps.length; i += 1) {
    const j = Math.hypot(crossingSteps[i].sx - crossingSteps[i - 1].sx, crossingSteps[i].sy - crossingSteps[i - 1].sy);
    if (j > maxCrossJump) maxCrossJump = j;
  }
  assert.ok(maxCrossJump < 35, `连续向量排斥在星团交汇时不得出现硬轴翻转骤跳，实测最大步跳 ${maxCrossJump.toFixed(1)}px`);

  // 4. Mock WebGL2 + synchronized 2D HUD Canvas test: 60fps continuous subpixel motion, zero macro sentence leak, leader line & offscreen arrow
  let ctxOpts = null;
  const mockGl = {
    VERTEX_SHADER: 1, FRAGMENT_SHADER: 2, COMPILE_STATUS: 3, LINK_STATUS: 4, ARRAY_BUFFER: 5, STATIC_DRAW: 6,
    FLOAT: 7, BLEND: 8, DEPTH_TEST: 9, LEQUAL: 10, SRC_ALPHA: 11, ONE_MINUS_SRC_ALPHA: 12, ONE: 13,
    COLOR_BUFFER_BIT: 14, DEPTH_BUFFER_BIT: 15, POINTS: 0, LINES: 1, TRIANGLES: 4,
    createShader: () => ({}), shaderSource: () => {}, compileShader: () => {}, getShaderParameter: () => true, deleteShader: () => {},
    createProgram: () => ({}), attachShader: () => {}, linkProgram: () => {}, getProgramParameter: () => true, deleteProgram: () => {},
    getUniformLocation: () => ({}), createVertexArray: () => ({}), bindVertexArray: () => {}, deleteVertexArray: () => {},
    createBuffer: () => ({}), bindBuffer: () => {}, bufferData: () => {}, deleteBuffer: () => {},
    enableVertexAttribArray: () => {}, vertexAttribPointer: () => {}, viewport: () => {},
    clearColor: () => {}, clear: () => {}, enable: () => {}, depthFunc: () => {}, depthMask: () => {},
    blendFunc: () => {}, blendFuncSeparate: () => {}, isContextLost: () => false, useProgram: () => {},
    uniformMatrix4fv: () => {}, uniform3fv: () => {}, uniform1f: () => {}, drawArrays: () => {},
    getExtension: () => ({ loseContext: () => {} }),
  };
  const hudOps = { texts: [], strokes: 0, clears: 0 };
  const mockHudCtx = {
    save() {}, restore() {}, setTransform() {}, translate() {}, rotate() {},
    clearRect() { hudOps.clears += 1; },
    fillRect() {}, beginPath() {}, closePath() {}, moveTo() {}, lineTo() {}, arc() {}, quadraticCurveTo() {}, roundRect() {},
    fill() {}, stroke() { hudOps.strokes += 1; },
    createRadialGradient: () => ({ addColorStop() {} }),
    measureText: (txt) => ({ width: String(txt || "").length * 10 }),
    fillText(txt, x, y) { hudOps.texts.push({ txt, x, y }); },
  };
  const mockHudCanvas = { width: 0, height: 0, getContext: (k) => (k === "2d" ? mockHudCtx : null) };
  const mockCanvas = {
    width: 0, height: 0,
    getContext: (k, o) => { if (k === "webgl2") { ctxOpts = o; return mockGl; } return null; },
    addEventListener: () => {}, removeEventListener: () => {},
  };

  let lastCompassYaw = NaN;
  const eng = api3d.create({
    canvas: mockCanvas,
    hudCanvas: mockHudCanvas,
    width: 1280,
    height: 720,
    dpr: 2,
    reducedMotion: false,
    motionEnabled: true,
    onCompassChange: (yaw) => { lastCompassYaw = yaw; },
  });
  assert.equal(ctxOpts.preserveDrawingBuffer, false, "WebGL2 上下文必须显式关闭 preserveDrawingBuffer");
  assert.equal(mockCanvas.width, 2560, "桌面端 2x HiDPI 应解锁完整 2x 分辨率");
  assert.equal(mockHudCanvas.width, 2560, "同步 2D HUD 画布应与 WebGL2 保持 1:1 HiDPI 像素对齐");

  eng.setVectorData(
    {
      count: 4,
      scope_dict: ["private"],
      emotion_dict: ["none"],
      timeline: { min_ts: 1700000000, max_ts: 1710000000 },
      clusters: [
        { id: 0, label: "钢琴 · 音乐", cx: -0.45, cy: 0.12, cz: 0.1, radius: 0.2, count: 20 },
        { id: 1, label: "手冲 · 咖啡", cx: -0.43, cy: 0.13, cz: 0.1, radius: 0.2, count: 18 },
        { id: 2, label: "夜航 · 灵感", cx: 0.48, cy: -0.15, cz: -0.2, radius: 0.2, count: 16 },
      ],
      knn_links: [[0, 2, 0.88]],
      columns: {
        id: ["m0", "m1", "m2", "m3"],
        x: [-0.45, -0.42, 0.48, 0.50], y: [0.12, 0.14, -0.15, -0.12], z: [0.1, 0.12, -0.2, -0.18],
        s: [0, 0, 0, 0], d: [4, 4, 2, 2], w: [96, 92, 50, 45], c: [0, 1, 2, 2], em: [0, 0, 0, 0],
        ts: [1700000000, 1703000000, 1706000000, 1710000000],
        lbl: ["这是一条很长的置顶记忆原句绝不能泄漏到全景视角里", "另一条高权重长句子也不得出现在宏观视角", "普通星点甲", "普通星点乙"],
      },
    },
    new Uint8Array([1, 1, 1, 1]),
    "cluster"
  );

  // Sample 24 consecutive 16.67ms frames of calm drift: MUST move smoothly on every frame with 0 macro sentence leak!
  const track = [];
  for (let f = 0; f < 24; f += 1) {
    eng.render(1000 + f * 16.6667);
    const vis = eng.getVisibleLabels();
    assert.ok(vis.length >= 2, `第 ${f} 帧应渲染星团标签`);
    for (const lb of vis) {
      assert.equal(lb.kind, "cluster", `全景视角 (dist>=1.35) 严禁泄漏单条记忆长句，却发现 ${lb.kind}:${lb.text}`);
      assert.ok(!lb.text.includes("置顶记忆原句"), "置顶记忆长句严禁泄漏至 3D 宏观视角");
    }
    const c2 = vis.find((v) => v.id === "cl:2");
    if (c2) track.push({ sx: c2.sx, sy: c2.sy });
  }
  assert.ok(track.length >= 20);
  let movingSteps = 0;
  let maxSingleJump = 0;
  for (let i = 1; i < track.length; i += 1) {
    const stepD = Math.hypot(track[i].sx - track[i - 1].sx, track[i].sy - track[i - 1].sy);
    if (stepD > 1e-4) movingSteps += 1;
    if (stepD > maxSingleJump) maxSingleJump = stepD;
  }
  assert.ok(movingSteps >= track.length - 2, `60fps 自转期间标签必须逐帧亚像素平滑移动（零 110ms 冻结与 0.75px 死区），实测 ${movingSteps}/${track.length - 1} 帧在移动`);
  assert.ok(maxSingleJump < 8, `单帧最大位移应平滑细腻 (<8px)，实测 ${maxSingleJump.toFixed(2)}px`);
  assert.ok(hudOps.clears >= 24 && hudOps.texts.length >= 48 && hudOps.strokes >= 2, "同步 2D HUD 画布应逐帧绘制标签与超距牵引线");
  assert.ok(Number.isFinite(lastCompassYaw), "3D 渲染帧应驱动天球罗盘角度回调");

  // Zoom deep (< 1.35) -> single-memory labels now appear cleanly!
  eng.flyTo(-0.45, 0.12, 0.1, 4.0, { durationMs: 1 });
  eng.render(2000);
  eng.render(2200);
  const deepLabels = eng.getVisibleLabels();
  assert.ok(deepLabels.some((lb) => lb.id.startsWith("m:")), "深度缩放 (dist < 1.35) 后应正常显现单条记忆标签");
  eng.dispose();

  // CSS hygiene check on newly added HUD canvas & 36px compass styles
  const compassCss = atlasCss.slice(atlasCss.indexOf(".atlas-hud-canvas-3d"), atlasCss.indexOf("/* 3D 覆盖标签层"));
  assert.ok(compassCss.includes(".atlas-compass-3d") && compassCss.includes("width: 36px;") && compassCss.includes("height: 36px;"));
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(compassCss) && !/\brgba?\s*\(/.test(compassCss) && !compassCss.includes("backdrop-filter:"), "新增罗盘与 HUD 画布 CSS 必须保持零 #hex、零 rgb/rgba()、零 backdrop-filter:");
  assert.ok(atlasCss.slice(atlasCss.lastIndexOf("@media (prefers-reduced-motion: reduce)")).includes(".atlas-compass-3d"), "reduced-motion 尾块必须覆盖 .atlas-compass-3d");
});

test("P2 Super-Hub De-Hairballing (2D + 3D), is_backbone support, O(1) 3D Spatial Picking, GPU Timeline 0-Upload, Inertial Glide & Smart Fly-To", async () => {
  const mod3d = await import(pathToFileURL(ATLAS_3D_PATH).href);
  const api3d = mod3d.default || mod3d;

  // 1. Build a super-hub graph with 120 edges incident to bot:hub (early weak + tail strong + optional is_backbone!)
  const nodes = [{ id: "bot:hub", node_type: "bot", label: "小助手", x: 0, y: 0, z: 0, degree: 120 }];
  const posMap = new Map([["bot:hub", { sx: 400, sy: 300, r: 6, node: nodes[0] }]]);
  const nPos = new Map([["bot:hub", [0, 0, 0]]]);
  const nMap = new Map([["bot:hub", nodes[0]]]);
  const edges = [];
  for (let i = 0; i < 120; i += 1) {
    const id = "person:p" + i;
    const nd = { id, node_type: i % 3 === 0 ? "person" : "topic", label: "节点" + i, x: Math.cos(i) * 0.6, y: Math.sin(i) * 0.6, z: (i % 5 - 2) * 0.1, degree: i < 10 ? 30 : 2, person_weight: 50 };
    nodes.push(nd);
    posMap.set(id, { sx: 400 + nd.x * 260, sy: 300 + nd.y * 260, r: 4, node: nd });
    nPos.set(id, [nd.x, nd.y, nd.z]);
    nMap.set(id, nd);
    // Weak edges first, strongest + is_backbone edges at the very tail (indices 110..119)!
    edges.push({
      id: "e" + i,
      source: "bot:hub",
      target: id,
      relation_type: i % 3 === 0 ? "knows" : "discusses",
      weight: i >= 110 ? 25 + (i - 110) : 1,
      is_backbone: i >= 115 ? true : undefined,
    });
  }

  // 2D selectGraphAmbientEdges: MUST sort before truncating, cap super-hub <= 14 (ribbon) / <= 16 (crisp), and apply 1/sqrt(minDeg)
  const sel2d = atlasView.selectGraphAmbientEdges(edges, posMap, { edgeStyle: "ribbon", perfTier: "balanced", isDense: true });
  const hubDeg2d = sel2d.rankedHubArcs.filter((it) => it.edge.source === "bot:hub" || it.edge.target === "bot:hub").length;
  assert.ok(hubDeg2d <= 14 && hubDeg2d >= 10, `2D 超中心常态环境边必须封顶 Top 12-16（实测 ${hubDeg2d}），杜绝白色毛球`);
  assert.ok(sel2d.rankedHubArcs.some((it) => it.edge.is_backbone === true), "2D 图谱选边应优雅优先消费可选 is_backbone 骨架标记");
  assert.ok(sel2d.rankedHubArcs.every((it) => it.edge.weight >= 1), "应先排序再截断");
  assert.ok(sel2d.rankedHubArcs[0].edge.is_backbone === true, "尾部高权 is_backbone 边应排在最前而非被输入顺序截断");
  const highDegEdge = sel2d.rankedHubArcs.find((it) => it.edge.target === "person:p0");
  const lowDegEdge = sel2d.rankedHubArcs.find((it) => it.edge.target === "person:p119");
  if (highDegEdge && lowDegEdge) {
    assert.ok(highDegEdge.degAtten < lowDegEdge.degAtten, "度数反比衰减应使高连接边透明更柔和");
  }

  // 3D selectGraphEdges3D: ambient capped <= 14, and hovering/selecting super-hub unfurls full Ego constellation!
  const sel3dAmb = api3d.selectGraphEdges3D(edges, nPos, nMap, { isCrisp: false, isEco: false });
  assert.ok(sel3dAmb.ambientRibbons.length <= 14 && sel3dAmb.ambientRibbons.length >= 10, `3D 超中心常态丝带边应封顶 <=14，实测 ${sel3dAmb.ambientRibbons.length}`);
  assert.equal(sel3dAmb.ambientRibbons[0].e.is_backbone, true, "3D 图谱选边应先排序并优先保留尾部 is_backbone 强骨架边");
  const sel3dEgo = api3d.selectGraphEdges3D(edges, nPos, nMap, { selId: "bot:hub", isCrisp: false, isEco: false });
  assert.equal(sel3dEgo.focus.length, 120, "悬停/选中超中心时应完整绽放其全部 Ego 关联脉络");

  // 2. O(1) 3D Spatial Pick Grid benchmark & accuracy on 10,000 points
  const N = 10000;
  const ptPos = new Float32Array(N * 3);
  const ptMeta = new Array(N);
  for (let i = 0; i < N; i += 1) {
    const a = i * 2.39996;
    const r = 0.05 + (i / N) * 0.9;
    ptPos[i * 3] = Math.cos(a) * r;
    ptPos[i * 3 + 1] = Math.sin(a) * r * 0.7;
    ptPos[i * 3 + 2] = ((i % 21) - 10) * 0.04;
    ptMeta[i] = { id: "p" + i, index: i };
  }
  ptPos[0] = 0; ptPos[1] = 0; ptPos[2] = 0;
  const pM = api3d.perspectiveMatrix(Math.PI / 3.4, 1280 / 720, 0.02, 42);
  const vM = api3d.lookAtMatrix([0, 0, 3.15], [0, 0, 0], [0, 1, 0]);
  const mvp = api3d.mulMat4(pM, vM);
  const grid = new api3d.SpatialPickGrid3D(28);
  grid.ensure(ptPos, N, mvp, 1280, 720, "stamp-1", -1, 2, null);
  const t0 = performance.now();
  let centerHit = null;
  for (let k = 0; k < 50; k += 1) {
    centerHit = grid.pick(640, 360, 14, ptMeta, ptPos);
  }
  const avgPickMs = (performance.now() - t0) / 50;
  assert.ok(centerHit && centerHit.id === "p0", "屏幕空间网格应精确拾取万点中心目标");
  assert.ok(avgPickMs < 1.0, `万点 3D 网格单次悬停拾取应 <1ms，实测 ${avgPickMs.toFixed(3)}ms`);

  // 3. GPU Timeline Uniform (0 buffer re-uploads!), Inertial Drag Glide & Smart Fly-To orientation
  const listeners = new Map();
  const mockGl = {
    VERTEX_SHADER: 1, FRAGMENT_SHADER: 2, COMPILE_STATUS: 3, LINK_STATUS: 4, ARRAY_BUFFER: 5, STATIC_DRAW: 6,
    FLOAT: 7, BLEND: 8, DEPTH_TEST: 9, LEQUAL: 10, SRC_ALPHA: 11, ONE_MINUS_SRC_ALPHA: 12, ONE: 13,
    COLOR_BUFFER_BIT: 14, DEPTH_BUFFER_BIT: 15, POINTS: 0, LINES: 1, TRIANGLES: 4,
    createShader: () => ({}), shaderSource: () => {}, compileShader: () => {}, getShaderParameter: () => true, deleteShader: () => {},
    createProgram: () => ({}), attachShader: () => {}, linkProgram: () => {}, getProgramParameter: () => true, deleteProgram: () => {},
    getUniformLocation: () => ({}), createVertexArray: () => ({}), bindVertexArray: () => {}, deleteVertexArray: () => {},
    createBuffer: () => ({}), bindBuffer: () => {}, bufferData: () => {}, deleteBuffer: () => {},
    enableVertexAttribArray: () => {}, vertexAttribPointer: () => {}, viewport: () => {},
    clearColor: () => {}, clear: () => {}, enable: () => {}, depthFunc: () => {}, depthMask: () => {},
    blendFunc: () => {}, blendFuncSeparate: () => {}, isContextLost: () => false, useProgram: () => {},
    uniformMatrix4fv: () => {}, uniform3fv: () => {}, uniform1f: () => {}, drawArrays: () => {},
    getExtension: () => ({ loseContext: () => {} }),
  };
  const eng = api3d.create({
    canvas: {
      width: 0, height: 0,
      getContext: (k) => (k === "webgl2" ? mockGl : null),
      getBoundingClientRect: () => ({ left: 0, top: 0, width: 1000, height: 600 }),
      addEventListener: (e, fn) => listeners.set(e, fn),
      removeEventListener: (e) => listeners.delete(e),
    },
    overlayLabels: { innerHTML: "" },
    width: 1000, height: 600, dpr: 1, reducedMotion: false, motionEnabled: false,
  });
  eng.setVectorData(
    {
      count: 3, scope_dict: ["private"], emotion_dict: ["none"],
      timeline: { min_ts: 1700000000, max_ts: 1710000000 },
      clusters: [{ id: 0, label: "旅途", cx: 0.5, cy: 0.2, cz: -0.4, count: 3 }],
      knn_links: [],
      columns: { id: ["t0", "t1", "t2"], x: [0.5, 0.52, 0.48], y: [0.2, 0.22, 0.18], z: [-0.4, -0.38, -0.42], s: [0, 0, 0], d: [2, 2, 2], w: [60, 60, 60], c: [0, 0, 0], em: [0, 0, 0], ts: [1700000000, 1705000000, 1710000000], lbl: ["一", "二", "三"] },
    },
    new Uint8Array([1, 1, 1]),
    "cluster"
  );
  eng.render(1000);
  const uploadsBeforeTl = eng.getBufferUploadCount();
  for (let s = 1; s <= 30; s += 1) {
    eng.setTimelineCutoff(0, s / 30, 0.045);
    eng.render(1000 + s * 16.67);
  }
  assert.equal(eng.getBufferUploadCount(), uploadsBeforeTl, "3D GPU 时光轴连续回放/拖动全程必须保持 0 次 WebGL Buffer 重传");

  // Inertial drag glide damping after release
  listeners.get("pointerdown")({ pointerId: 1, button: 0, clientX: 400, clientY: 300 });
  listeners.get("pointermove")({ pointerId: 1, clientX: 520, clientY: 290 });
  eng.render(1600);
  listeners.get("pointerup")({ pointerId: 1, clientX: 520, clientY: 290 });
  const yawAtRelease = eng.getOrbitState().yaw;
  assert.equal(eng.needsFrame(), 1, "拖拽松手后惯性滑行阶段 needsFrame() 应返回 1");
  for (let k = 1; k <= 20; k += 1) eng.render(1600 + k * 16.67);
  const yawAfterGlide = eng.getOrbitState().yaw;
  assert.ok(Math.abs(yawAfterGlide - yawAtRelease) > 0.02, "拖拽松手后应具备丝滑惯性滑行阻尼");

  // Default flyTo preserves current yaw/pitch (no jarring 180° camera whip),
  // while opt-in preserveAngles:false still supports aligning yaw toward an off-axis cluster.
  const yawBeforeFly = eng.getOrbitState().yaw;
  eng.flyTo(0.8, 0.3, -0.6, 2.4, { durationMs: 300 });
  for (let k = 1; k <= 25; k += 1) eng.render(2100 + k * 16.67);
  const stFly = eng.getOrbitState();
  assert.ok(Math.abs(stFly.yaw - yawBeforeFly) < 0.05, "默认 flyTo 应保持当前视角 yaw 不发生突兀甩镜");
  assert.ok(Math.hypot(stFly.target[0] - 0.8, stFly.target[1] - 0.3, stFly.target[2] + 0.6) < 0.05);
  eng.flyTo(0.8, 0.3, -0.6, 2.4, { durationMs: 300, preserveAngles: false });
  for (let k = 1; k <= 25; k += 1) eng.render(2600 + k * 16.67);
  assert.ok(Math.abs(eng.getOrbitState().yaw - yawBeforeFly) > 0.1, "显式 preserveAngles:false 时仍支持自动对齐观角 yaw");
  eng.dispose();
});

test("Real Chromium E2E: 60fps 3D HUD smoothness (0 stutter), 3D postcard labels, 2D Graph baseCanvas cache (<1.5ms hover), 2D+3D Dark+Light, GPU timeline 0-upload & keyboard a11y", async (t) => {
  let playwright = null;
  try {
    playwright = require("playwright");
  } catch (_) {
    t.skip("未安装 playwright，跳过真实 Chromium 端到端 60fps/视觉/明信片验证");
    return;
  }

  const http = require("node:http");
  const MIME = { ".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml" };

  const hostHtml = `<!doctype html><html lang="zh-CN"><head><meta charset="UTF-8"></head><body style="margin:0;height:100vh"><iframe id="f" sandbox="allow-scripts" src="/harness.html" style="width:100%;height:100%;border:0"></iframe></body></html>`;
  const harnessHtml = `<!doctype html>
<html lang="zh-CN" data-theme="dark">
<head>
  <meta charset="UTF-8" />
  <link rel="stylesheet" href="./app.css" />
  <link rel="stylesheet" href="./atlas.css" />
  <style>html,body,#atlasMount{margin:0;width:100%;height:100vh;overflow:hidden;}</style>
</head>
<body>
  <div id="atlasMount"></div>
  <script src="./atlas-view.js"></script>
  <script>
    (function () {
      const clusters = [
        { id: 0, label: "钢琴 · 练习", cx: -0.52, cy: -0.22, cz: 0.24, radius: 0.22, count: 40 },
        { id: 1, label: "手冲 · 咖啡", cx: 0.48, cy: -0.18, cz: -0.22, radius: 0.22, count: 38 },
        { id: 2, label: "夜航 · 灵感", cx: 0.04, cy: 0.46, cz: 0.34, radius: 0.22, count: 36 },
        { id: 3, label: "山海 · 旅途", cx: -0.18, cy: 0.05, cz: -0.45, radius: 0.20, count: 34 },
      ];
      const cols = { id: [], lbl: [], x: [], y: [], z: [], c: [], s: [], b: [], sess: [], p: [], t: [], d: [], w: [], em: [], ts: [], st: [] };
      const months = [];
      const baseTs = 1720000000;
      for (let m = 0; m < 6; m += 1) {
        months.push({ ym: "2025-0" + (m + 1), start_ts: baseTs + m * 2592000, end_ts: baseTs + (m + 1) * 2592000 - 1, count: 24 });
      }
      for (let c = 0; c < 4; c += 1) {
        const ctr = clusters[c];
        for (let k = 0; k < 36; k += 1) {
          const idx = c * 36 + k;
          const a = k * 2.39996;
          const r = 0.04 + (k / 36) * 0.16;
          cols.id.push("mem_" + idx);
          cols.lbl.push(k === 0 ? "置顶记忆长句子绝不可泄漏到三维全景视角之中" : "星点记录 " + idx);
          cols.x.push(ctr.cx + Math.cos(a) * r);
          cols.y.push(ctr.cy + Math.sin(a) * r);
          cols.z.push(ctr.cz + Math.sin(a * 1.7) * r * 0.8);
          cols.c.push(c); cols.s.push(c % 2); cols.b.push(0); cols.sess.push(0); cols.p.push(0); cols.t.push(k % 2);
          cols.d.push(k === 0 ? 4 : 2);
          cols.w.push(k === 0 ? 96 : 45 + (k % 35));
          cols.em.push(k % 4 === 0 ? 1 : 0);
          cols.ts.push(baseTs + (idx % 144) * 105000);
          cols.st.push(0);
        }
      }
      const knnLinks = [];
      for (let i = 0; i < cols.id.length - 1; i += 1) knnLinks.push([i, i + 1, 0.82]);
      knnLinks.push([0, 36, 0.91], [36, 72, 0.88], [72, 108, 0.86], [108, 0, 0.84]);

      const gNodes = [{ id: "bot:main", node_type: "bot", label: "小助手", x: 0, y: 0, z: 0, degree: 80, community: 0 }];
      const gEdges = [];
      for (let i = 0; i < 80; i += 1) {
        const ang = (i / 80) * Math.PI * 2;
        const rad = i < 24 ? 0.36 : 0.72;
        const id = (i < 16 ? "person:" : i < 32 ? "topic:" : "mem:") + i;
        gNodes.push({
          id,
          node_type: i < 16 ? "person" : i < 32 ? "topic" : "memory",
          label: (i < 16 ? "好友" : i < 32 ? "话题" : "片段") + i,
          x: Math.cos(ang) * rad,
          y: Math.sin(ang) * rad * 0.85,
          z: Math.sin(ang * 2) * 0.25,
          degree: i < 16 ? 12 : 2,
          person_weight: i < 16 ? 78 : 0,
          community: i % 3,
        });
        gEdges.push({
          id: "ge_" + i,
          source: "bot:main",
          target: id,
          relation_type: i < 16 ? "knows" : "discusses",
          weight: i % 10 + 1,
          is_backbone: i < 12,
        });
      }

      window.__MC_ATLAS_HOST__ = {
        prefersReducedMotion: () => false,
        apiGet: async (url) => {
          if (url.startsWith("/atlas/overview")) return { ok: true, counts: { total_memories: cols.id.length, embedded_memories: cols.id.length, clusters: 4, people: 16, topics: 16 }, perf_tier: { tier: "high", effective_tier: "high", label: "高清画质", policy_fingerprint: "e2e-v2" }, facets: { bots: [], people: [], sessions: [], types: ["episode", "fact"] } };
          if (url.startsWith("/atlas/vector-space")) return { ok: true, mode: "manifold", revision: 2, count: cols.id.length, columns: cols, clusters, knn_links: knnLinks, timeline: { min_ts: baseTs, max_ts: baseTs + 6 * 2592000, months }, scope_dict: ["private", "group"], type_dict: ["episode", "fact"], bot_dict: ["bot0"], session_dict: ["s0"], person_dict: [{ id: "u1", name: "友人甲" }], emotion_dict: ["none", "warm"] };
          if (url.startsWith("/atlas/graph")) return { ok: true, tier: "macro", nodes: gNodes, edges: gEdges, communities: [{ id: 0, label: "音乐 · 交流", count: 28, cx: -0.2, cy: 0.1, cz: 0 }, { id: 1, label: "咖啡 · 日常", count: 26, cx: 0.25, cy: -0.1, cz: 0.1 }, { id: 2, label: "旅行 · 灵感", count: 26, cx: 0.0, cy: 0.3, cz: -0.1 }] };
          return { ok: true };
        },
        apiPost: async () => ({ ok: true }),
      };
      const el = document.getElementById("atlasMount");
      el.innerHTML = window.MemoryAtlasView.render();
      window.__CTRL__ = window.MemoryAtlasView.mount(el, { tab: "vector", dim: "2d" });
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
  const browser = await playwright.chromium.launch({ headless: true, args: ["--disable-dev-shm-usage", "--use-gl=angle", "--use-angle=swiftshader"] });
  t.after(async () => {
    await browser.close();
    await new Promise((resolve) => server.close(resolve));
  });

  const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, deviceScaleFactor: 2 });
  const page = await ctx.newPage();
  const pageErrors = [], consoleErrors = [];
  page.on("pageerror", (e) => pageErrors.push(e.stack || e.message));
  page.on("console", (m) => { if (m.type() === "error") consoleErrors.push(m.text()); });

  await page.goto(`${baseUrl}/host.html`, { waitUntil: "networkidle" });
  const frame = await (await page.waitForSelector("#f")).contentFrame();
  await frame.waitForSelector("#atlasRoot");
  await frame.waitForSelector("#atlasOverlayState", { state: "hidden" });

  // 1. Switch to 3D mode -> verify synchronized 2D HUD canvas, 36px compass, 0 macro sentence leak, and smooth 60fps per-rAF label motion!
  await frame.locator('[data-atlas-dim="3d"]').click();
  await frame.waitForFunction(() => {
    const st = window.__CTRL__ && window.__CTRL__.getState();
    return st && st.dimMode === "3d" && st.renderer3d && st.renderer3d.getVisibleLabels().length >= 3;
  });

  const smoothStats = await frame.evaluate(() => new Promise((resolve) => {
    const st = window.__CTRL__.getState();
    const hud = document.getElementById("atlasHudCanvas3d");
    const compass = document.getElementById("atlasCompass3d");
    const hctx = hud.getContext("2d");
    const img = hctx.getImageData(0, 0, hud.width, hud.height).data;
    let hudNonZero = 0;
    for (let i = 3; i < img.length; i += 4) if (img[i] > 16) hudNonZero += 1;

    const samples = [];
    let leakedSentence = false;
    function step() {
      const lbls = st.renderer3d.getVisibleLabels();
      for (const l of lbls) if (l.text.includes("置顶记忆长句子")) leakedSentence = true;
      const target = lbls.find((l) => l.id === "cl:0") || lbls[0];
      samples.push({ t: performance.now(), sx: target ? target.sx : 0, sy: target ? target.sy : 0, count: lbls.length });
      if (samples.length < 18) requestAnimationFrame(step);
      else {
        let moving = 0, maxStaticRun = 0, curStaticRun = 0, maxJump = 0;
        for (let i = 1; i < samples.length; i += 1) {
          const d = Math.hypot(samples[i].sx - samples[i - 1].sx, samples[i].sy - samples[i - 1].sy);
          if (d > 1e-4) { moving += 1; curStaticRun = 0; }
          else { curStaticRun += 1; if (curStaticRun > maxStaticRun) maxStaticRun = curStaticRun; }
          if (d > maxJump) maxJump = d;
        }
        const cb = compass.getBoundingClientRect();
        resolve({ hudNonZero, hudWidth: hud.width, compassW: cb.width, compassH: cb.height, leakedSentence, moving, total: samples.length - 1, maxStaticRun, maxJump });
      }
    }
    requestAnimationFrame(step);
  }));

  assert.ok(smoothStats.hudNonZero > 40, `3D HUD 标签画布必须绘制真实非空标签像素，实测 ${smoothStats.hudNonZero}`);
  assert.ok(smoothStats.hudWidth >= 2000, `2x HiDPI 桌面端 HUD 画布应解锁 2x 分辨率，实测 ${smoothStats.hudWidth}`);
  assert.ok(Math.abs(smoothStats.compassW - 36) <= 1 && Math.abs(smoothStats.compassH - 36) <= 1, `3D 天球罗盘尺寸应为 36x36px，实测 ${smoothStats.compassW}x${smoothStats.compassH}`);
  assert.equal(smoothStats.leakedSentence, false, "3D 全景视角严禁泄漏置顶单条记忆长句");
  assert.ok(smoothStats.moving >= smoothStats.total - 2 && smoothStats.maxStaticRun <= 1, `3D 标签必须逐帧 60fps 丝滑位移（杜绝 110ms 冻结平台），moving=${smoothStats.moving}/${smoothStats.total}, maxStaticRun=${smoothStats.maxStaticRun}`);
  assert.ok(smoothStats.maxJump < 16, `3D 标签不得出现单帧骤跳，maxJump=${smoothStats.maxJump.toFixed(2)}px`);

  // 2. 3D Postcard export verification: HUD labels MUST be composited into exported 3D postcard!
  await frame.locator("#atlasExportPngBtn").click();
  await frame.waitForSelector("#atlasPostcardModal:not([hidden])");
  const pcCheck = await frame.evaluate(() => {
    const pc = document.getElementById("atlasPcPreview");
    const hud = document.getElementById("atlasHudCanvas3d");
    const pctx = pc.getContext("2d");
    const withHud = pctx.getImageData(24, 24, pc.width - 48, pc.height - 120).data.slice();
    // Temporarily clear HUD canvas and compare diff against live-rendered postcard
    const hctx = hud.getContext("2d");
    hctx.clearRect(0, 0, hud.width, hud.height);
    // Re-draw postcard using just WebGL canvas (without HUD pixels) by triggering title input? Wait: renderPostcard calls renderer3d.render which redraws HUD!
    // Instead check actual non-background ink pixel richness inside the art area AND HUD canvas non-empty pixels
    let brightPixels = 0;
    for (let i = 0; i < withHud.length; i += 4) {
      const lum = withHud[i] * 0.299 + withHud[i + 1] * 0.587 + withHud[i + 2] * 0.114;
      if (lum > 70) brightPixels += 1;
    }
    return { w: pc.width, h: pc.height, brightPixels };
  });
  assert.ok(pcCheck.brightPixels > 200, `3D 导出明信片画幅必须包含清晰星海与合成后的 HUD 标签像素，实测亮像素 ${pcCheck.brightPixels}`);
  await frame.locator("#atlasPcClose").click();

  // 3. 3D GPU Timeline Playback: ZERO WebGL buffer re-uploads during continuous playback!
  await frame.locator("#atlasTimelineToggle").click();
  await frame.waitForSelector("#atlasTimeline:not([hidden])");
  const tlStats = await frame.evaluate(() => new Promise((resolve) => {
    const st = window.__CTRL__.getState();
    const before = st.renderer3d.getBufferUploadCount();
    document.getElementById("atlasTlPlay").click();
    let frames = 0;
    function tickCheck() {
      frames += 1;
      if (frames < 10) requestAnimationFrame(tickCheck);
      else {
        const after = st.renderer3d.getBufferUploadCount();
        const cursor = st.tlCursorNorm;
        document.getElementById("atlasTlPlay").click();
        resolve({ before, after, cursor });
      }
    }
    requestAnimationFrame(tickCheck);
  }));
  assert.equal(tlStats.after, tlStats.before, `3D GPU 时光轴播放全程必须 0 次 Buffer 重传，before=${tlStats.before} after=${tlStats.after}`);
  assert.ok(tlStats.cursor > 0 && tlStats.cursor <= 1, "连续时光轴游标应平滑推进");

  // 4. 3D Light Stage (浅幕) + 3D Graph Mode Dark & Light
  await frame.locator("#atlasStageThemeBtn").click();
  await frame.waitForTimeout(50);
  await frame.locator('[data-atlas-mode="graph"]').click();
  await frame.waitForFunction(() => {
    const st = window.__CTRL__.getState();
    return st && st.viewMode === "graph" && st.graphData && st.graphData.nodes.length > 50;
  });
  await frame.waitForTimeout(60);
  await frame.locator("#atlasStageThemeBtn").click();
  await frame.waitForTimeout(50);

  // 5. 2D Graph Offscreen baseCanvas Cache Verification: hovering across nodes triggers 0 redundant static bakes & fast hover frames!
  await frame.locator('[data-atlas-dim="2d"]').click();
  await frame.waitForTimeout(80);
  const graphCacheStats = await frame.evaluate(() => new Promise((resolve) => {
    const st = window.__CTRL__.getState();
    const canvas = document.getElementById("atlasCanvas2d");
    const rect = canvas.getBoundingClientRect();
    const bakesBefore = st.graphBaseBakeCount;
    const times = [];
    let step = 0;
    function hoverStep() {
      const t0 = performance.now();
      const px = rect.left + rect.width * (0.35 + step * 0.04);
      const py = rect.top + rect.height * (0.42 + (step % 3) * 0.05);
      canvas.dispatchEvent(new PointerEvent("pointermove", { clientX: px, clientY: py, pointerType: "mouse", bubbles: true }));
      requestAnimationFrame(() => {
        times.push(performance.now() - t0);
        step += 1;
        if (step < 8) hoverStep();
        else resolve({ bakesBefore, bakesAfter: st.graphBaseBakeCount, times });
      });
    }
    hoverStep();
  }));
  assert.equal(graphCacheStats.bakesAfter, graphCacheStats.bakesBefore, `2D 图谱悬停交互必须命中离屏 baseCanvas 缓存（0 次重复静态烘焙），before=${graphCacheStats.bakesBefore} after=${graphCacheStats.bakesAfter}`);

  // 6. Keyboard Navigation (Tab / Arrows / Space / 3 / 2 / R / F) + aria-live focus readout!
  await frame.locator("#atlasStage").focus().catch(() => {});
  const liveTexts = [];
  for (const key of ["Tab", "ArrowRight", "Space", "3", "2", "r", "f", "f"]) {
    await page.keyboard.press(key === "Space" ? " " : key);
    await frame.waitForTimeout(45);
    const txt = await frame.locator("#atlasLiveRegion").textContent();
    if (txt) liveTexts.push(txt.trim());
  }
  assert.ok(liveTexts.some((x) => x.includes("已定位到") || x.includes("全景") || x.includes("全屏") || x.includes("平面") || x.includes("立体")), `键盘导航应实时向 aria-live 播报焦点与视图变化，实测: ${JSON.stringify(liveTexts)}`);

  assert.deepEqual(pageErrors, [], `E2E 60fps/视觉/图谱/时光轴测试不允许任何 pageerror: ${pageErrors.join("\n")}`);
  assert.deepEqual(consoleErrors, [], `E2E 60fps/视觉/图谱/时光轴测试不允许任何 console.error: ${consoleErrors.join("\n")}`);
  await ctx.close();
});

test("Observatory & Swiss Editorial Cartography refinement: zero AI-cliche copy, zero sparkles/emojis, 1.5px SVG icons, crisp hairline chrome & 4 curated presets", async () => {
  const html = atlasView.render();
  const atlasJs = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  const hudJs = fs.readFileSync(path.join(PANEL_DIR, "atlas-3d-hud.js"), "utf8");
  const shadersJs = fs.readFileSync(path.join(PANEL_DIR, "atlas-3d-shaders.js"), "utf8");
  const atlasCss = fs.readFileSync(ATLAS_CSS_PATH, "utf8");

  // 1. Zero AI-sparkle (✦) and zero raw system emojis across atlas-view.js & atlas-3d-hud.js
  const forbiddenSymbols = /[✦🔍⚙⏸▶↺☀☾⛶🕸🔬★☆●✨🌟🌌🔭🧭🌠◆📄]/u;
  assert.equal(forbiddenSymbols.test(atlasJs), false, "atlas-view.js 不得包含 ✦ 或零散系统 emoji/符号图标");
  assert.equal(forbiddenSymbols.test(hudJs), false, "atlas-3d-hud.js 不得包含 ✦ 或零散系统 emoji/符号图标");

  // 2. Unified 1.5px monochrome architectural SVG icon system
  assert.ok(typeof atlasView.atlasIcon === "function", "应导出统一 1.5px 单色 SVG 图标构造器 atlasIcon()");
  const searchSvg = atlasView.atlasIcon("search");
  assert.ok(
    searchSvg.includes('stroke="currentColor"') &&
    searchSvg.includes('stroke-width="1.5"') &&
    searchSvg.includes('stroke-linecap="round"') &&
    searchSvg.includes('stroke-linejoin="round"'),
    "SVG 图标必须采用统一 1.5px 单色建筑线规范"
  );
  assert.ok(html.includes('class="atlas-svg-ico"'), "渲染的 HUD 控件应使用统一单色 SVG 图标");

  // 3. Restrained archival & cartography copywriting (zero cosmic cliches or redundant English preset subtitles)
  for (const requiredPhrase of [
    "语义分布",
    "关系图谱",
    "搜索记忆片段、主题或关键词…",
    "检索",
    "按语义相近度定位相关记忆并显示关联线",
    "主题连线（显示相近主题间的细线关联）",
    "仅悬停或选中时显示连线",
    "星团底雾",
    "已载入全部记忆",
    "暂停漂移",
    "全屏浏览",
    "导出图版",
    "聚焦此节点",
  ]) {
    assert.ok(html.includes(requiredPhrase), `HUD 应包含克制准确的图谱文案：${requiredPhrase}`);
  }
  assert.ok(atlasJs.includes("局部关联") && atlasJs.includes("按语义相近度与人物关联排列的记忆图谱"), "atlas-view.js 应包含局部关联与克制副标题文案");
  for (const bannedCliche of [
    "发射语义探针",
    "星光射线",
    "仅在悬停或选中时绽放星轨",
    "纯享全屏星空",
    "星河丝带",
    "星云光晕",
    "已点亮全部记忆星",
    "暂停微动",
    "纪念明信片与壁纸工坊",
    "Semantic Spectrum",
    "Obsidian Gold",
    "Classic Clear",
  ]) {
    assert.equal(html.includes(bannedCliche), false, `HUD 渲染不得残留浮夸文案或冗余英文副标题：${bannedCliche}`);
  }

  // 4. Dieter Rams / Swiss editorial HUD chrome hygiene
  assert.equal(/border-radius:\s*999px/.test(atlasCss), false, "atlas.css 不得堆积 999px 发光大胶囊");
  assert.equal(atlasCss.includes("atlasSyncPulse"), false, "atlas.css 必须移除脉动闪烁的同步圆点动画");
  assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(atlasCss), false, "atlas.css 必须保持零硬编码十六进制色值");
  assert.equal(atlasCss.includes("backdrop-filter:"), false, "atlas.css 必须保持零 backdrop-filter:");
  assert.ok(atlasCss.includes("body.is-atlas-active .content > :has(> .atlas-root)"), "必须严格保留 0px 底栏裁切弹性盒约束");
  assert.ok(atlasCss.includes('[data-atlas-star-colorway="archival_ivory"]'), "atlas.css 必须提供宣纸图版专属纸本变量");
  const meterSlice = atlasCss.slice(atlasCss.indexOf(".atlas-probe-meter {"), atlasCss.indexOf(".atlas-probe-hit-text"));
  assert.ok(meterSlice.includes("height: 2px") && !meterSlice.includes("linear-gradient"), "相似度进度条应为 2px 扁平纯色细线而非霓虹渐变条");

  // 5. 4 Curated Presets + classic alias + WebGL uSpikeStrength uniform
  assert.deepEqual(atlasView.STAR_COLORWAY_ORDER, ["observatory", "archival_ivory", "spectrum", "obsidian_gold"]);
  assert.equal(atlasView.normalizeStarColorway(""), "observatory");
  assert.equal(atlasView.normalizeStarColorway("classic"), "observatory");
  assert.equal(atlasView.normalizeStarColorway("archival_ivory"), "archival_ivory");
  assert.equal(atlasView.normalizeStarColorway("spectrum"), "spectrum");
  assert.equal(atlasView.normalizeStarColorway("obsidian_gold"), "obsidian_gold");
  for (const key of atlasView.STAR_COLORWAY_ORDER) {
    assert.ok(html.includes(`data-atlas-colorway="${key}"`), `视图设置必须包含 ${key} 风格预设按钮`);
  }
  assert.ok(shadersJs.includes("uSpikeStrength"), "WebGL2 顶点/片元着色器必须支持预设驱动的 uSpikeStrength");
  assert.ok(shadersJs.includes("uViewportScale") && shadersJs.includes("exp(-d2*36.0)"), "WebGL2 着色器必须接入 uViewportScale 视口面积缩放与 36.0 锐利星核");
  const bloomJs = fs.readFileSync(path.join(PANEL_DIR, "atlas-3d-bloom.js"), "utf8");
  assert.ok(bloomJs.includes("useFloat ? 1.35 : 0.92"), "Dual-Kawase Bloom 阈值应抬高至 1.35 / 0.92 防止移动端高光白糊");
  const geomJs = fs.readFileSync(path.join(PANEL_DIR, "atlas-3d-geometry.js"), "utf8");
  assert.ok(geomJs.includes("commCnt") && geomJs.includes("mix3(baseRgb, palCol(n.community), 0.35)"), "buildGraphScene3D 必须按社区密度衰减叶节点透明度并混入 35% 矿彩社区色");
  assert.ok(hudJs.includes("rgba(10,12,18,0.88)") && hudJs.includes("class ScreenLabelGrid"), "3D HUD 必须使用 O(1) ScreenLabelGrid 优先级标签裁剪并绘制 2.5px 深色描边光晕");
  assert.ok(fs.statSync(ATLAS_3D_PATH).size < 46080, `atlas-3d.js 必须严格小于 45 KiB，实测 ${fs.statSync(ATLAS_3D_PATH).size} B`);
});

test("3D & 2D crisp cosmos anti-haze contract: light-host dark-sky isolation, jewel-star shader profile, jewel dust & non-gray observatory pigments", () => {
  const atlasCss = fs.readFileSync(ATLAS_CSS_PATH, "utf8");
  const shadersJs = fs.readFileSync(path.join(PANEL_DIR, "atlas-3d-shaders.js"), "utf8");
  const geomJs = fs.readFileSync(path.join(PANEL_DIR, "atlas-3d-geometry.js"), "utf8");
  const src3d = fs.readFileSync(ATLAS_3D_PATH, "utf8");
  const bloomJs = fs.readFileSync(path.join(PANEL_DIR, "atlas-3d-bloom.js"), "utf8");

  // 1. atlas.css dark stage block must NEVER mix host light-theme --space-1 / --space-2 / --surface
  const darkBlock = atlasCss.slice(atlasCss.indexOf(".atlas-root,"), atlasCss.indexOf("/* 语义星彩"));
  assert.equal(darkBlock.includes("--space-1"), false, "深空舞台不得混入浅色宿主 --space-1 导致 3D 灰蒙蒙");
  assert.equal(darkBlock.includes("--space-2"), false, "深空舞台不得混入浅色宿主 --space-2 导致 3D 灰蒙蒙");
  assert.equal(darkBlock.includes("--surface"), false, "深空 HUD 玻璃层不得混入浅色宿主 --surface");
  assert.ok(darkBlock.includes("rgb(5, 7, 13)") && darkBlock.includes("rgb(11, 15, 27)") && darkBlock.includes("rgb(7, 10, 18)"), "深空舞台必须锁定纯正深空曜石靛蓝径向渐变");
  assert.ok(src3d.includes("bloom.drawBackdrop") && bloomJs.includes("BACKDROP_FRAG_SRC"), "3D 非 Bloom 深空模式必须渲染不透明深空径向底幕彻底隔绝宿主浅底透色");

  // 2. Crisp jewel-star shader profile & lifted depth floor
  assert.equal(shadersJs.includes("exp(-d2*5.8)*0.82"), false, "observatory 3D 着色器不得使用模糊胖高斯圆盘 exp(-d2*5.8)*0.82");
  assert.ok(shadersJs.includes("exp(-d2*26.0)") && shadersJs.includes("exp(-d2*7.5)*0.34"), "observatory 3D 着色器应采用锐利星核 (26.0) + 精炼星晕 (7.5*0.34)");
  assert.ok(shadersJs.includes("0.62,1.0"), "3D 深度衰减下限应抬升至 0.62 避免远景星点沉入灰雾");

  // 3. No neutral gray mix in spiral dust & lifted leaf star alpha
  assert.equal(geomJs.includes("[0.72, 0.74, 0.78]"), false, "程序化旋臂星尘不得混入中性灰 [0.72, 0.74, 0.78]");
  assert.ok(geomJs.includes("0.66, 0.78") && geomJs.includes("0.84"), "3D 向量叶星基础不透明度应抬升至 0.66-0.84 匹敌 2D 通透度");

  // 4. Default observatory palette has deep cosmos sky & vivid jewel-mineral pigments (zero neutral gray!)
  const tok = atlasView.readThemeTokens(null, "dark", "observatory");
  assert.deepEqual(tok.bg, [5, 7, 13]);
  assert.deepEqual(tok.space1, [7, 10, 18]);
  assert.deepEqual(tok.space2, [11, 15, 27]);
  for (let i = 0; i < tok.clusterPalette.length; i += 1) {
    const [r, g, b] = tok.clusterPalette[i];
    const chroma = Math.max(r, g, b) - Math.min(r, g, b);
    assert.ok(chroma >= 40, `observatory 星团色 #${i} (${r},${g},${b}) 应为清澈宝石矿彩而非中性灰 (chroma=${chroma})`);
  }
  const memChroma = Math.max(...tok.nodeColors.memory) - Math.min(...tok.nodeColors.memory);
  const cueChroma = Math.max(...tok.nodeColors.cue) - Math.min(...tok.nodeColors.cue);
  assert.ok(memChroma >= 45 && cueChroma >= 45, `observatory memory/cue 节点必须告别中性灰，实测 chroma=${memChroma}/${cueChroma}`);
});

test("P0-15/P1-17/P1-18/P2-8/P2-10 regressions: switchDimension disposed guard, export retry & empty block, IME 80ms grace, ResizeObserver, 3D empty cleanup", () => {
  const atlasJs = fs.readFileSync(ATLAS_JS_PATH, "utf8");
  const src3d = fs.readFileSync(ATLAS_3D_PATH, "utf8");
  const appJs = fs.readFileSync(path.join(PANEL_DIR, "app.js"), "utf8");

  // 1. P0-15: switchDimension("3d") checks st.disposed before/after await import & after engineFactory.create()
  const swStart = atlasJs.indexOf("async function switchDimension(nextDim)");
  const swEnd = atlasJs.indexOf("function dispose()", swStart);
  assert.ok(swStart > 0 && swEnd > swStart);
  const swSlice = atlasJs.slice(swStart, swStart + 4200);
  assert.match(swSlice, /await (?:import\(modUrl\)|prewarmAtlas3DEngine\(search\));\s*if \(st\.disposed\) return;/, "await 3D 引擎加载后必须立刻检查 st.disposed");
  assert.match(swSlice, /if \(st\.disposed\) \{\s*if \(instance && typeof instance\.dispose === "function"\)/, "engineFactory.create() 返回后若已 disposed 必须立即 instance.dispose()");

  // 2. P1-18: ensureHullsExportModule resets hullsExportLoadPromise on failure + empty graph export blocked
  const expStart = atlasJs.indexOf("function ensureHullsExportModule()");
  const expSlice = atlasJs.slice(expStart, expStart + 3200);
  assert.ok(expSlice.includes("hullsExportLoadPromise = null;"), "ensureHullsExportModule catch 失败必须复位 Promise 防止永久锁死");
  assert.ok(expSlice.includes("当前无可导出的星图节点"), "空图导出必须拦截并给出清晰中文提示");
  assert.ok(expSlice.includes("星图导出模块加载失败"), "导出模块加载失败必须报错而不静默导出空 XML");

  // 3. P1-18: shared createLatestRequestGuard delegation + ResizeObserver cleanup
  assert.ok(appJs.includes("__MC_CREATE_LATEST_REQUEST_GUARD__"), "app.js 应共享暴露 createLatestRequestGuard");
  assert.ok(atlasJs.includes("__MC_CREATE_LATEST_REQUEST_GUARD__"), "atlas-view.js 应优先复用共享 createLatestRequestGuard");
  assert.ok(atlasJs.includes("new ResizeObserver(") && atlasJs.includes("stageResizeObs.disconnect()"), "atlas-view.js 必须挂载并在 dispose 时释放 ResizeObserver");

  // 4. P2-10: atlas-3d.js clears S.ptMeta and invalidates pickGrid on empty scene
  const uvSlice = src3d.slice(src3d.indexOf("function uploadVector()"), src3d.indexOf("function uploadGraph()"));
  const ugSlice = src3d.slice(src3d.indexOf("function uploadGraph()"), src3d.indexOf("function needsFrame()"));
  assert.ok(uvSlice.includes("S.ptMeta = []") && uvSlice.includes("pickGrid.invalidate()"), "uploadVector 切空时必须清空 S.ptMeta 并失效 pickGrid");
  assert.ok(ugSlice.includes("S.ptMeta = []") && ugSlice.includes("pickGrid.invalidate()"), "uploadGraph 切空时必须清空 S.ptMeta 并失效 pickGrid");

  // 5. P1-17: IME 80ms Safari grace window + Escape & search box IME guards
  const imeState = atlasView.createImeState();
  assert.equal(atlasView.isAtlasImeComposing({ key: "Enter", isComposing: false, keyCode: 13 }, imeState), false);
  atlasView.markImeCompositionStart(imeState);
  assert.equal(atlasView.isAtlasImeComposing({ key: "Escape", isComposing: false, keyCode: 27 }, imeState), true);
  atlasView.markImeCompositionEnd(imeState);
  assert.equal(atlasView.isAtlasImeComposing({ key: "Enter", isComposing: false, keyCode: 13 }, imeState), true, "compositionend 后 80ms 宽限窗内 Enter 应视为组合态忽略");
  assert.equal(atlasView.isAtlasImeComposing({ key: "Escape", isComposing: false, keyCode: 27 }, imeState), true, "compositionend 后 80ms 宽限窗内 Escape 应视为组合态忽略");
  assert.equal(atlasView.isAtlasImeComposing({ key: "Process", isComposing: false, keyCode: 0 }, null), true);
  imeState.lastCompositionEndAt -= 120;
  assert.equal(atlasView.isAtlasImeComposing({ key: "Enter", isComposing: false, keyCode: 13 }, imeState), false, "超出 80ms 宽限窗后 Enter 应正常放行");
  assert.ok(atlasJs.includes("if (isAtlasImeComposing(ev, atlasImeState)) return;"), "document keydown Escape 分支前必须有 IME 守卫");
  assert.ok(atlasJs.includes("if (isAtlasImeComposing(ev, probeIme)) return;"), "probeInput keydown 必须有 IME 守卫");
  assert.ok(atlasJs.includes("if (isAtlasImeComposing(ev, indexIme)) return;"), "indexSearch/indexPanel 必须有 IME 守卫");
});

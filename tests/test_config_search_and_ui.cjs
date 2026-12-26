"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const PANEL_DIR = path.join(ROOT, "pages", "记忆面板");
const SCHEMA_PATH = path.join(ROOT, "_conf_schema.json");
const ENGINE_PATH = path.join(PANEL_DIR, "search-engine.js");
const APP_JS_PATH = path.join(PANEL_DIR, "app.js");
const LEGACY_HTML_PATH = path.join(PANEL_DIR, "legacy.html");

const engine = require(ENGINE_PATH);
const realSchema = JSON.parse(fs.readFileSync(SCHEMA_PATH, "utf8"));

function cpuMillisecondsSince(start) {
  const { user, system } = process.cpuUsage(start);
  return (user + system) / 1000;
}

function cloneSchemaWithVectorPrecision(optionsKey = "options") {
  const schema = JSON.parse(JSON.stringify(realSchema));
  const fieldDef = {
    type: "string",
    default: "float32",
    description: "向量存储精度",
    hint: "控制记忆向量在数据库与内存快照中的保存精度。标准精度 float32 精度无损，半精度 float16 空间直降 75%。",
  };
  fieldDef[optionsKey] = ["float32", "float16"];
  schema.retrieval_advanced.items.vector_precision = fieldDef;
  return schema;
}

function loadAppConfigRuntime() {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const startMarker = "/* ============================================================\r\n   视图：模块配置";
  const startAlt = "/* ============================================================\n   视图：模块配置";
  const startIdx = appSource.indexOf(startMarker) >= 0 ? appSource.indexOf(startMarker) : appSource.indexOf(startAlt);
  const endMarker = "/* ============================================================\r\n   视图：权限拓扑";
  const endAlt = "/* ============================================================\n   视图：权限拓扑";
  const endIdx = appSource.indexOf(endMarker) >= 0 ? appSource.indexOf(endMarker) : appSource.indexOf(endAlt);
  assert.ok(startIdx > 0 && endIdx > startIdx, "应能在 app.js 中定位模块配置与全局配置搜索区块");

  const slice = appSource.slice(startIdx, endIdx);
  const views = {};
  const timers = [];
  const state = {
    view: "overview",
    group: "overview",
    theme: "light",
    mode: "standard",
    configSchema: null,
    configModule: "appearance",
  };
  const goCalls = [];
  const sandbox = {
    window: {
      MemorySearchEngine: engine,
      setTimeout: (fn, ms) => {
        timers.push({ fn, ms, cleared: false });
        return timers.length;
      },
      clearTimeout: (id) => {
        if (id > 0 && timers[id - 1]) timers[id - 1].cleared = true;
      },
      matchMedia: () => ({ matches: false }),
    },
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: {
      activeElement: null,
      contains: () => true,
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener: () => {},
      createElement: () => ({
        addEventListener: () => {},
        classList: { add: () => {}, remove: () => {}, toggle: () => {} },
        setAttribute: () => {},
      }),
      body: { appendChild: () => {} },
    },
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => false,
    state,
    NAV: [
      { id: "overview", label: "总览", icon: "gauge", views: ["overview"] },
      { id: "settings", label: "设置", icon: "sliders", views: ["config", "acl"] },
    ],
    VIEWS: views,
    defineView: (id, cfg) => {
      views[id] = Object.assign({ id }, cfg);
    },
    $: () => null,
    $$: () => [],
    esc: engine.escapeHtml,
    compact: (v, fallback) => {
      const t = String(v ?? "").trim();
      return t || (fallback === undefined ? "" : fallback);
    },
    clip: (v, max) => {
      const t = String(v ?? "").trim();
      return t.length > max ? t.slice(0, max) + "…" : t;
    },
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    icon: (name, cls) => `<span class="${cls || "nav-icon"}">${name}</span>`,
    card: (title, sub, body, actions, extra) =>
      `<section class="card ${extra || ""}"><div class="card-head"><div><h3>${engine.escapeHtml(title)}</h3>` +
      (sub ? `<div class="card-sub">${engine.escapeHtml(sub)}</div>` : "") +
      `</div><div class="card-head-actions">${actions || ""}</div></div>${body || ""}</section>`,
    emptyState: (t, s) => `<div class="empty"><b>${engine.escapeHtml(t)}</b><span>${engine.escapeHtml(s)}</span></div>`,
    apiGet: async () => state.configSchema,
    apiPost: async () => ({ ok: true }),
    withBusy: async (_t, fn) => fn(),
    toast: () => {},
    invalidatePool: () => {},
    syncPalette: () => {},
    go: async (view, opts) => {
      goCalls.push({ view, opts, module: state.configModule });
      state.view = view;
    },
  };
  views.overview = { id: "overview", title: "总览", navLabel: "总览", hint: "记忆库整体状态" };
  views.acl = { id: "acl", title: "权限拓扑", navLabel: "权限拓扑", hint: "窗口授权矩阵" };

  vm.runInNewContext(
    slice +
      "\nthis.__exports = { MODULE_LABELS, moduleLabel, moduleSubtitle, CONFIG_COMMON_KEYS, CONFIG_OPTION_LABELS, CONFIG_CHOICE_CARDS, PERFORMANCE_TUNING_PARAM_ALIASES, orderedCommonKeys, renderChoiceCards, buildConfigSearchCatalog, runConfigSearchQuery, applyPendingConfigFocus, configSearchState, activateConfigSearchHit, openConfigSearch, closeConfigSearch, bindSmoothDetails, ensureConfigSearchModal, flushConfigSearchRender, renderConfigSearchResults };",
    sandbox
  );

  return {
    exports: sandbox.__exports,
    views,
    state,
    goCalls,
    timers,
  };
}

test("search-engine: 5-layer fuzzy search covers exact, synonym, pinyin, bigram, and 1-char typo", () => {
  const schema = cloneSchemaWithVectorPrecision("options");
  const rt = loadAppConfigRuntime();
  const data = {
    schema,
    values: {},
    protected_keys: ["visibility.allow_group_public_in_private"],
    protected_modules: ["visibility"],
  };
  const { catalog, moduleCount, fieldCount } = rt.exports.buildConfigSearchCatalog(data);
  const schemaModules = Object.keys(schema).filter((m) => !(schema[m] && schema[m].invisible === true));
  const expectedFields = schemaModules.reduce(
    (n, m) =>
      n +
      Object.values(schema[m].items || {}).filter((it) => !(it && typeof it === "object" && it.invisible === true))
        .length,
    0
  );

  assert.equal(moduleCount, schemaModules.length);
  assert.equal(fieldCount, expectedFields);
  assert.ok(moduleCount >= 29);
  assert.ok(fieldCount >= 280);
  assert.equal(
    catalog.some((it) => it.key === "conversation_memory.group_capture_engagement_only"),
    false,
    "invisible: true 废弃键 conversation_memory.group_capture_engagement_only 不得进入全局搜索目录"
  );

  const t0 = process.cpuUsage();
  const index = engine.prepare(catalog, {
    getTitle: (it) => it.title,
    getDesc: (it) => it.desc,
    getKey: (it) => it.key,
    getGroup: (it) => it.group,
    getAliases: (it) => it.aliases,
    getPriority: (it) => it.priority,
  });
  const prepMs = cpuMillisecondsSince(t0);
  // Shared runners vary in CPU speed and can deschedule this process mid-test.
  assert.ok(prepMs < 350, `索引构建 CPU 开销过高: ${prepMs.toFixed(1)}ms`);

  const cases = [
    ["向量精度", "retrieval_advanced.vector_precision"],
    ["float16", "retrieval_advanced.vector_precision"],
    ["省内存", "retrieval_advanced.vector_precision"],
    ["xljd", "retrieval_advanced.vector_precision"],
    ["xiangliangjingdu", "retrieval_advanced.vector_precision"],
    ["向良精度", "retrieval_advanced.vector_precision"],
    ["flaot16", "retrieval_advanced.vector_precision"],
    ["拟人化", "memory_humanization"],
    ["模糊记忆", "memory_humanization"],
    ["nrh", "memory_humanization"],
    ["拟人华", "memory_humanization"],
    ["跨群", "conversation_memory_advanced.cross_window_group_to_group_enabled"],
    ["群聊衔接", "conversation_memory_advanced.cross_window_group_to_group_enabled"],
    ["kuaqun", "conversation_memory_advanced.cross_window_group_to_group_enabled"],
    ["跨群街接", "conversation_memory_advanced.cross_window_group_to_group_enabled"],
    ["小黑屋", "hide_pending_review|quarantine|pending"],
    ["待复核", "pending"],
    ["dfh", "pending"],
    ["LivingMemory", "livingmemory_migration"],
    ["旧版迁移", "livingmemory_migration"],
    ["记得这个人", "persona_memory"],
    ["jdzgr", "persona_memory"],
    ["跨平台", "identity"],
    ["合并账号", "identity"],
    ["chongpai", "retrieval"],
    ["cp", "retrieval"],
    ["shuaidian", "decay"],
  ];

  for (const [query, expectedPattern] of cases) {
    const s0 = process.cpuUsage();
    const hits = engine.search(index, query, { limit: 5 });
    const elapsed = cpuMillisecondsSince(s0);
    assert.ok(hits.length > 0, `查询「${query}」应有命中结果`);
    assert.ok(elapsed < 80, `查询「${query}」CPU 开销过高: ${elapsed.toFixed(2)}ms`);
    const re = new RegExp(expectedPattern, "i");
    const top3Keys = hits.slice(0, 3).map((h) => h.item.key);
    assert.ok(
      top3Keys.some((k) => re.test(k)),
      `查询「${query}」Top-3 应包含 /${expectedPattern}/，实际为: ${top3Keys.join(", ")}`
    );
  }
});

test("search-engine: highlight() is strictly XSS-safe and merges overlapping/adjacent terms cleanly", () => {
  const malicious = '<img src=x onerror="alert(1)"> 向量存储精度 & <script>evil()</script>';
  const html = engine.highlight(malicious, ["向量", "存储精度", "<script>", "onerror"]);
  assert.ok(!html.includes("<img"), "未转义 <img> 标签");
  assert.ok(!html.includes("<script>"), "未转义 <script> 标签");
  assert.ok(html.includes("&lt;img"), "应转义 HTML 尖括号");
  assert.ok(
    html.includes('<mark class="cfg-search-mark">向量存储精度</mark>'),
    "相邻/重叠命中词应合并为单个整洁 <mark> 高亮块"
  );
  assert.ok(
    html.includes('<mark class="cfg-search-mark">&lt;script&gt;</mark>'),
    "匹配到尖括号标签时也必须严格 HTML 转义后再包 <mark>"
  );
  assert.equal((html.match(/<mark\b/g) || []).length, (html.match(/<\/mark>/g) || []).length, "mark 标签必须成对闭合");

  const separated = engine.highlight("检索进阶中的向量存储精度开关", ["检索", "精度"]);
  assert.ok(separated.includes('<mark class="cfg-search-mark">检索</mark>'));
  assert.ok(separated.includes('<mark class="cfg-search-mark">精度</mark>'));
});

test("module config mount: choice cards update hidden input and support keyboard radio navigation", () => {
  const rt = loadAppConfigRuntime();
  const schema = cloneSchemaWithVectorPrecision("options");
  rt.state.configModule = "retrieval_advanced";

  const hiddenInput = { value: "float32" };
  function makeCard(val, active) {
    const listeners = {};
    const classes = new Set(active ? ["is-active"] : []);
    const attrs = { "aria-checked": active ? "true" : "false" };
    return {
      disabled: false,
      focused: false,
      dataset: { choiceKey: "vector_precision", choiceVal: val },
      classList: {
        toggle: (cls, force) => (force ? classes.add(cls) : classes.delete(cls)),
        contains: (cls) => classes.has(cls),
      },
      setAttribute: (k, v) => { attrs[k] = v; },
      getAttribute: (k) => attrs[k],
      focus: function () { this.focused = true; },
      addEventListener: (type, fn) => { listeners[type] = fn; },
      fire: (type, ev) => listeners[type] && listeners[type](ev || {}),
    };
  }
  const card32 = makeCard("float32", true);
  const card16 = makeCard("float16", false);
  const group = { dataset: { choiceGroup: "vector_precision" } };

  const listenersBySel = {
    ".cfg-choice-group": [group],
    ".cfg-choice-card": [card32, card16],
  };
  const origQuery = {
    $: (sel, root) => (sel === "#cfg_vector_precision" && root === group ? hiddenInput : null),
    $$: (sel, root) => (root === group && sel === ".cfg-choice-card" ? [card32, card16] : listenersBySel[sel] || []),
  };
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const mountStart = appSource.indexOf("/* ============================================================\r\n   视图：模块配置");
  const mountAlt = appSource.indexOf("/* ============================================================\n   视图：模块配置");
  const sIdx = mountStart >= 0 ? mountStart : mountAlt;
  const endM = appSource.indexOf("/* ============================================================\r\n   视图：权限拓扑");
  const endAlt = appSource.indexOf("/* ============================================================\n   视图：权限拓扑");
  const eIdx = endM >= 0 ? endM : endAlt;
  const views2 = {};
  const state2 = { view: "config", group: "settings", theme: "light", mode: "standard", configSchema: null, configModule: "retrieval_advanced" };
  vm.runInNewContext(appSource.slice(sIdx, eIdx), {
    window: { MemorySearchEngine: engine, setTimeout: () => 1, clearTimeout: () => {}, matchMedia: () => ({ matches: false }) },
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: { activeElement: null, contains: () => true, querySelector: () => null, querySelectorAll: () => [], addEventListener: () => {}, body: { appendChild: () => {} } },
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => false,
    state: state2,
    NAV: [],
    VIEWS: views2,
    defineView: (id, cfg) => { views2[id] = Object.assign({ id }, cfg); },
    $: origQuery.$,
    $$: origQuery.$$,
    esc: engine.escapeHtml,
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
    go: async () => {},
  });

  views2.config.mount({}, { schema, values: { retrieval_advanced: { vector_precision: "float32" } } });

  card16.fire("click");
  assert.equal(hiddenInput.value, "float16");
  assert.equal(card16.getAttribute("aria-checked"), "true");
  assert.equal(card32.getAttribute("aria-checked"), "false");

  let prevented = false;
  card16.fire("keydown", { key: "ArrowLeft", preventDefault: () => { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(hiddenInput.value, "float32");
  assert.equal(card32.getAttribute("aria-checked"), "true");
  assert.equal(card32.focused, true);
});

test("module config: all 31 schema modules have pure-Chinese labels and fallback helper works", () => {
  const rt = loadAppConfigRuntime();
  const { MODULE_LABELS, moduleLabel, moduleSubtitle, CONFIG_COMMON_KEYS } = rt.exports;
  const moduleIds = Object.keys(realSchema);

  assert.ok(moduleIds.length >= 30);
  for (const modId of moduleIds) {
    const label = moduleLabel(modId, realSchema[modId]);
    assert.ok(MODULE_LABELS[modId], `MODULE_LABELS 缺少模块: ${modId}`);
    assert.ok(/[\u4e00-\u9fff]/.test(label), `模块 ${modId} 标题应包含中文: ${label}`);
    assert.ok(!/[A-Za-z_]/.test(label), `模块 ${modId} 侧栏中文名不应夹带英文或下划线: ${label}`);
  }

  assert.equal(moduleLabel("performance", realSchema.performance), "性能调优");
  assert.equal(moduleLabel("atlas", realSchema.atlas), "记忆星图");
  assert.equal(moduleLabel("memory_humanization", realSchema.memory_humanization), "拟人化记忆");
  assert.equal(moduleLabel("persona_memory", realSchema.persona_memory), "记得这个人");
  assert.equal(moduleLabel("identity", realSchema.identity), "跨平台身份");
  assert.equal(moduleLabel("livingmemory_migration", realSchema.livingmemory_migration), "旧版记忆迁移");
  assert.equal(moduleLabel("unmapped_future_mod", { description: "未来新模块" }), "未来新模块");
  assert.equal(moduleLabel("unmapped_bare_mod", {}), "unmapped_bare_mod");

  // 副标题优先 hint，无 hint 时不再回落暴露英文 key
  assert.equal(moduleSubtitle("memory_humanization", realSchema.memory_humanization), realSchema.memory_humanization.hint);
  assert.equal(moduleSubtitle("identity", realSchema.identity), realSchema.identity.hint);
  assert.equal(moduleSubtitle("identity", { description: "跨平台身份" }), "");

  // 全部含英文枚举值的下拉项必须配备等长中文 labels 数组（AstrBot 原生配置页免猜英文）
  let englishEnumCount = 0;
  for (const [modId, modDef] of Object.entries(realSchema)) {
    assert.ok(String(modDef.hint || "").trim().length > 0, `模块 ${modId} 缺少中文 hint`);
    for (const [fieldKey, fieldDef] of Object.entries(modDef.items || {})) {
      if (!Array.isArray(fieldDef.options) || fieldDef.options.length === 0) continue;
      const hasAsciiOption = fieldDef.options.some((opt) => /[A-Za-z_]/.test(String(opt)));
      if (!hasAsciiOption) continue;
      englishEnumCount += 1;
      assert.ok(
        Array.isArray(fieldDef.labels) && fieldDef.labels.length === fieldDef.options.length,
        `_conf_schema.json ${modId}.${fieldKey} 含英文 options，必须配齐等长中文 labels`
      );
      for (const lbl of fieldDef.labels) {
        assert.ok(/[\u4e00-\u9fff]/.test(String(lbl)), `${modId}.${fieldKey} 的 labels 条目应含中文: ${lbl}`);
      }
    }
  }
  assert.ok(englishEnumCount >= 12, `预期至少校验 12 个英文枚举项，实际为 ${englishEnumCount}`);

  // CONFIG_COMMON_KEYS 补齐核验
  assert.ok(CONFIG_COMMON_KEYS.identity.includes("merge_platform_accounts"));
  assert.ok(CONFIG_COMMON_KEYS.conversation_memory_advanced.includes("cross_window_group_to_group_enabled"));
  assert.equal(CONFIG_COMMON_KEYS.retrieval_advanced[0], "vector_precision");
});

test("module config render: Chinese card title, no bottom section-note, and intuitive vector_precision choice cards for both options and enum", () => {
  for (const keyKind of ["options", "enum"]) {
    const rt = loadAppConfigRuntime();
    const schema = cloneSchemaWithVectorPrecision(keyKind);
    rt.state.configModule = "retrieval_advanced";
    const html = rt.views.config.render({
      schema,
      values: { retrieval_advanced: { vector_precision: "float16" } },
      protected_keys: [],
      protected_modules: [],
    });

    assert.ok(html.includes("<h3>检索进阶</h3>"), "主标题应为中文模块名");
    assert.ok(html.includes(schema.retrieval_advanced.hint), "副标题应展示模块大白话说明");
    assert.ok(!html.includes('class="section-note"'), "不应再渲染底部重复的孤立 section-note");
    assert.ok(html.includes('aria-current="page"'), "当前选中模块应带 aria-current");
    assert.ok(html.includes('data-open-config-search'), "模块导航顶部应含全局配置快搜入口");

    // 向量存储精度应位于明面常规项（在 <details class="config-advanced"> 之前）并渲染分段单选卡
    const advPos = html.indexOf('<details class="config-advanced">');
    const vpPos = html.indexOf('data-config-field="vector_precision"');
    assert.ok(vpPos > 0 && vpPos < advPos, `(${keyKind}) 向量存储精度应直接位于明面区域而非折叠高级项中`);
    assert.ok(html.includes('role="radiogroup" data-choice-group="vector_precision"'), `(${keyKind}) 应渲染分段单选组`);
    assert.ok(html.includes("标准精度"), `(${keyKind}) 应展示 float32 标准精度大白话卡片`);
    assert.ok(html.includes("半精度省流"), `(${keyKind}) 应展示 float16 半精度省流大白话卡片`);
    assert.ok(
      html.includes('data-choice-val="float16"') && html.includes('aria-checked="true"'),
      `(${keyKind}) 当前值 float16 应处于选中态`
    );

    // 侧栏中 0 裸露英文 key
    for (const rawId of ["memory_humanization", "persona_memory", "identity", "LivingMemory 迁移"]) {
      assert.ok(!html.includes("<span>" + rawId + "</span>"), `侧栏不应再出现 ${rawId}`);
    }
  }
});

test("config search jump: expands collapsed advanced details, scrolls to target field, and clears pulse timer cleanly", async () => {
  const rt = loadAppConfigRuntime();
  const schema = cloneSchemaWithVectorPrecision("options");
  rt.state.configSchema = { schema, values: {}, protected_keys: [], protected_modules: [] };

  // 选一个位于「高级项」折叠区内的真实字段
  await rt.exports.activateConfigSearchHit({
    item: {
      kind: "field",
      moduleId: "retrieval_advanced",
      fieldKey: "vector_snapshot_cache_mb",
      isAdvanced: true,
    },
  });

  assert.equal(rt.state.configModule, "retrieval_advanced");
  assert.equal(rt.goCalls.length, 1);
  assert.equal(rt.goCalls[0].view, "config");

  const classes = new Set();
  const detailsNode = { open: false };
  let scrolled = null;
  let focused = false;
  const focusControl = { focus: () => { focused = true; } };
  const fieldNode = {
    offsetWidth: 100,
    closest: (sel) => (sel === "details.config-advanced" ? detailsNode : null),
    scrollIntoView: (opts) => { scrolled = opts; },
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
    },
    querySelector: () => focusControl,
  };
  const fakeRoot = {
    querySelector: (sel) => (sel.includes("vector_snapshot_cache_mb") ? fieldNode : null),
  };

  rt.exports.applyPendingConfigFocus(fakeRoot);

  assert.equal(detailsNode.open, true, "跳向高级项时必须自动展开 details.config-advanced");
  assert.ok(scrolled && scrolled.block === "center", "必须平滑滚动居中");
  assert.equal(focused, true, "必须自动聚焦可编辑控件");
  assert.ok(classes.has("is-search-hit"), "必须施加脉冲高亮类");
  assert.equal(rt.timers.length, 1);
  assert.equal(rt.timers[0].ms, 2200);
  rt.timers[0].fn();
  assert.ok(!classes.has("is-search-hit"), "2.2s 后应自动移除脉冲高亮类");
});

test("search-engine: punctuation-only queries return empty results and punctuation tokens do not break multi-term search", () => {
  const schema = cloneSchemaWithVectorPrecision("options");
  const rt = loadAppConfigRuntime();
  const { catalog } = rt.exports.buildConfigSearchCatalog({
    schema,
    values: {},
    protected_keys: [],
    protected_modules: [],
  });
  const index = engine.prepare(catalog, {
    getTitle: (it) => it.title,
    getDesc: (it) => it.desc,
    getKey: (it) => it.key,
    getGroup: (it) => it.group,
    getAliases: (it) => it.aliases,
    getPriority: (it) => it.priority,
  });

  for (const raw of [".", "-", "（", "___", "···", "  -  ", "？！", "()"]) {
    assert.deepEqual(engine.search(index, raw), [], `纯标点查询 ${JSON.stringify(raw)} 必须返回空数组`);
  }

  const hits = engine.search(index, "检索 · 精度", { limit: 3 });
  assert.ok(hits.length > 0 && hits[0].item.key === "retrieval_advanced.vector_precision", "夹带标点的多词查询应正常命中向量存储精度");
});

test("module config save: immediately syncs state.configSchema.values before module switch", async () => {
  const schema = cloneSchemaWithVectorPrecision("options");
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const sIdx = appSource.indexOf("/* ============================================================\r\n   视图：模块配置");
  const sAlt = appSource.indexOf("/* ============================================================\n   视图：模块配置");
  const start = sIdx >= 0 ? sIdx : sAlt;
  const eIdx = appSource.indexOf("/* ============================================================\r\n   视图：权限拓扑");
  const eAlt = appSource.indexOf("/* ============================================================\n   视图：权限拓扑");
  const end = eIdx >= 0 ? eIdx : eAlt;

  const views = {};
  const state = {
    view: "config",
    group: "settings",
    theme: "light",
    mode: "standard",
    configSchema: { schema, values: { retrieval_advanced: { vector_precision: "float32" } } },
    configModule: "retrieval_advanced",
  };
  let saveClickHandler = null;
  let goAwaited = false;
  const saveBtn = { addEventListener: (t, fn) => { if (t === "click") saveClickHandler = fn; } };
  const vpInput = { type: "hidden", value: "float16" };

  vm.runInNewContext(appSource.slice(start, end), {
    window: { MemorySearchEngine: engine, setTimeout: () => 1, clearTimeout: () => {}, matchMedia: () => ({ matches: false }) },
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: { activeElement: null, contains: () => true, querySelector: () => null, querySelectorAll: () => [], addEventListener: () => {}, body: { appendChild: () => {} } },
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => false,
    state,
    NAV: [],
    VIEWS: views,
    defineView: (id, cfg) => { views[id] = Object.assign({ id }, cfg); },
    $: (sel) => (sel === "#configSaveBtn" ? saveBtn : sel === "#cfg_vector_precision" ? vpInput : null),
    $$: () => [],
    esc: engine.escapeHtml,
    compact: (v, f) => String(v ?? "").trim() || (f === undefined ? "" : f),
    clip: (v) => String(v ?? ""),
    fmtInt: (v) => String(v),
    icon: () => "",
    card: () => "",
    emptyState: () => "",
    apiGet: async () => state.configSchema,
    apiPost: async (_path, payload) => ({ values: payload.values }),
    withBusy: async (_t, fn) => fn(),
    toast: () => {},
    invalidatePool: () => {},
    syncPalette: () => {},
    go: async () => { goAwaited = true; },
  });

  views.config.mount({}, state.configSchema);
  assert.ok(typeof saveClickHandler === "function");
  await saveClickHandler();
  assert.equal(state.configSchema.values.retrieval_advanced.vector_precision, "float16", "保存后必须立即同步本地 configSchema 缓存值");
  assert.equal(goAwaited, true, "保存后必须 await go('config')");
});

test("config search modal: smooth open/close transition respects reduced motion and cancels stale close timer on reopen", () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const sIdx = appSource.indexOf("/* ============================================================\r\n   视图：模块配置");
  const sAlt = appSource.indexOf("/* ============================================================\n   视图：模块配置");
  const start = sIdx >= 0 ? sIdx : sAlt;
  const eIdx = appSource.indexOf("/* ============================================================\r\n   视图：权限拓扑");
  const eAlt = appSource.indexOf("/* ============================================================\n   视图：权限拓扑");
  const end = eIdx >= 0 ? eIdx : eAlt;

  let reducedMotion = false;
  const timers = [];
  const modalClasses = new Set();
  const fakeModal = {
    hidden: true,
    offsetWidth: 840,
    classList: {
      add: (c) => modalClasses.add(c),
      remove: (c) => modalClasses.delete(c),
      contains: (c) => modalClasses.has(c),
    },
  };
  const fakeInput = { value: "", focus: () => {}, select: () => {} };
  const fakeBody = { innerHTML: "" };
  const fakeCount = { textContent: "" };
  const fakeClear = { hidden: true };

  const sandbox = {
    window: {
      MemorySearchEngine: engine,
      setTimeout: (fn, ms) => {
        timers.push({ fn, ms, cleared: false });
        return timers.length;
      },
      clearTimeout: (id) => {
        if (id > 0 && timers[id - 1]) timers[id - 1].cleared = true;
      },
      matchMedia: () => ({ matches: reducedMotion }),
    },
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: { activeElement: null, contains: () => true, addEventListener: () => {}, body: { appendChild: () => {} } },
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => reducedMotion,
    state: { view: "overview", group: "overview", theme: "light", mode: "standard", configSchema: { schema: realSchema, values: {} }, configModule: "appearance" },
    NAV: [],
    VIEWS: {},
    defineView: () => {},
    $: (sel) => {
      if (sel === "#configSearchModal") return fakeModal;
      if (sel === "#configSearchInput") return fakeInput;
      if (sel === "#configSearchBody") return fakeBody;
      if (sel === "#configSearchCount") return fakeCount;
      if (sel === "#configSearchClear") return fakeClear;
      return null;
    },
    $$: () => [],
    esc: engine.escapeHtml,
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
    go: async () => {},
  };

  vm.runInNewContext(
    appSource.slice(start, end) + "\nthis.__api = { openConfigSearch, closeConfigSearch };",
    sandbox
  );

  // 正常动效：打开即显示并加 is-open；关闭移除 is-open 并在 180ms 后隐藏
  sandbox.__api.openConfigSearch();
  assert.equal(fakeModal.hidden, false);
  assert.equal(modalClasses.has("is-open"), true);

  sandbox.__api.closeConfigSearch();
  assert.equal(modalClasses.has("is-open"), false);
  assert.equal(fakeModal.hidden, false, "退场动画期间暂不立即 hidden");
  assert.equal(timers.length, 1);
  assert.equal(timers[0].ms, 180);

  // 关闭动画中途重新打开：必须取消旧定时器，保持可见
  sandbox.__api.openConfigSearch();
  assert.equal(timers[0].cleared, true);
  assert.equal(fakeModal.hidden, false);
  assert.equal(modalClasses.has("is-open"), true);

  // 再次关闭并让定时器走完后隐藏
  sandbox.__api.closeConfigSearch();
  timers[1].fn();
  assert.equal(fakeModal.hidden, true);

  // 减少动效时关闭立即 hidden，不挂定时器
  reducedMotion = true;
  sandbox.__api.openConfigSearch();
  assert.equal(modalClasses.has("is-open"), true);
  const beforeTimers = timers.length;
  sandbox.__api.closeConfigSearch();
  assert.equal(fakeModal.hidden, true);
  assert.equal(timers.length, beforeTimers);
});

test("config advanced collapsible: smooth bidirectional open/close clears inline height/overflow and cancels cleanly on jump", () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const sIdx = appSource.indexOf("/* ============================================================\r\n   视图：模块配置");
  const sAlt = appSource.indexOf("/* ============================================================\n   视图：模块配置");
  const start = sIdx >= 0 ? sIdx : sAlt;
  const eIdx = appSource.indexOf("/* ============================================================\r\n   视图：权限拓扑");
  const eAlt = appSource.indexOf("/* ============================================================\n   视图：权限拓扑");
  const end = eIdx >= 0 ? eIdx : eAlt;

  const timers = [];
  let clickFn = null;
  let currentRenderedHeight = 0;
  const detailsClasses = new Set();
  const bodyStyle = { height: "", opacity: "", overflow: "", transition: "" };
  const fakeBody = {
    style: bodyStyle,
    scrollHeight: 320,
    offsetHeight: 320,
    getBoundingClientRect: () => ({ height: currentRenderedHeight }),
  };
  const fakeSummary = { addEventListener: (t, fn) => { if (t === "click") clickFn = fn; } };
  const fakeDetails = {
    open: false,
    classList: {
      add: (...cs) => cs.forEach((c) => detailsClasses.add(c)),
      remove: (...cs) => cs.forEach((c) => detailsClasses.delete(c)),
      contains: (c) => detailsClasses.has(c),
    },
    querySelector: (sel) => (sel.includes("summary") ? fakeSummary : fakeBody),
  };

  const sandbox = {
    window: {
      MemorySearchEngine: engine,
      setTimeout: (fn, ms) => {
        timers.push({ fn, ms, cleared: false });
        return timers.length;
      },
      clearTimeout: (id) => {
        if (id > 0 && timers[id - 1]) timers[id - 1].cleared = true;
      },
      matchMedia: () => ({ matches: false }),
    },
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: { activeElement: null, contains: () => true, addEventListener: () => {}, body: { appendChild: () => {} } },
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => false,
    state: { view: "config", group: "settings", theme: "light", mode: "standard", configSchema: null, configModule: "retrieval_advanced" },
    NAV: [],
    VIEWS: {},
    defineView: () => {},
    $: () => null,
    $$: (sel) => (sel === "details.config-advanced" ? [fakeDetails] : []),
    esc: engine.escapeHtml,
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
    go: async () => {},
  };

  vm.runInNewContext(appSource.slice(start, end) + "\nthis.__bind = bindSmoothDetails;", sandbox);
  sandbox.__bind({});
  assert.ok(typeof clickFn === "function");

  // 1) 展开动画
  let prevented = false;
  clickFn({ preventDefault: () => { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(fakeDetails.open, true);
  assert.equal(bodyStyle.height, "320px");
  assert.equal(bodyStyle.opacity, "1");
  assert.equal(timers.length, 1);
  // 动画结束后必须清空 height 和 overflow，保证绝不裁切内容
  timers[0].fn();
  assert.equal(bodyStyle.height, "");
  assert.equal(bodyStyle.overflow, "");

  // 2) 收起动画中途（is-closing）再次点击：必须立即反向重开，而不是再次误关
  currentRenderedHeight = 320;
  clickFn({ preventDefault: () => {} });
  assert.equal(fakeDetails.open, true, "收起退场期间暂保 open 以呈现平滑高度收缩");
  assert.equal(detailsClasses.has("is-closing"), true);
  assert.equal(bodyStyle.height, "0px");
  assert.equal(bodyStyle.opacity, "0");

  // 模拟收起至 140px 时用户立即再点展开
  currentRenderedHeight = 140;
  clickFn({ preventDefault: () => {} });
  assert.equal(timers[1].cleared, true, "收起中途重开必须取消旧收起定时器");
  assert.equal(detailsClasses.has("is-closing"), false, "收起中途重开必须移除 is-closing");
  assert.equal(fakeDetails.open, true);
  assert.equal(bodyStyle.height, "320px", "应从当前渲染高度平滑展开至目标 scrollHeight");
  assert.equal(bodyStyle.opacity, "1");
  timers[2].fn();
  assert.equal(bodyStyle.height, "");
  assert.equal(bodyStyle.overflow, "");

  // 3) 完整收起流程
  currentRenderedHeight = 320;
  clickFn({ preventDefault: () => {} });
  timers[3].fn();
  assert.equal(fakeDetails.open, false);
  assert.equal(bodyStyle.height, "");
  assert.equal(bodyStyle.overflow, "");
});

test("drawer and confirmation dialog: blur/inert on drawer close and restore focus cleanly", async () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const start = appSource.indexOf("let toastTimer = 0;");
  const end = appSource.indexOf("/* ------------------------------------------------------------\r\n   主题");
  const endAlt = appSource.indexOf("/* ------------------------------------------------------------\n   主题");
  const sliceEnd = end >= 0 ? end : endAlt;
  assert.ok(start > 0 && sliceEnd > start);

  const timers = [];
  const drawerClasses = new Set();
  const scrimClasses = new Set();
  const drawerAttrs = { "aria-hidden": "true" };
  let blurred = false;
  let triggerFocused = false;
  const triggerBtn = { focus: () => { triggerFocused = true; } };
  const insideBtn = { blur: () => { blurred = true; } };
  const fakeDrawer = {
    inert: true,
    classList: {
      add: (c) => drawerClasses.add(c),
      remove: (c) => drawerClasses.delete(c),
      contains: (c) => drawerClasses.has(c),
    },
    setAttribute: (k, v) => { drawerAttrs[k] = v; },
    contains: (el) => el === insideBtn,
  };
  const fakeScrim = {
    hidden: true,
    offsetWidth: 100,
    classList: {
      add: (c) => scrimClasses.add(c),
      remove: (c) => scrimClasses.delete(c),
    },
  };
  const docListeners = {};
  const fakeDoc = {
    activeElement: triggerBtn,
    contains: () => true,
    addEventListener: (t, fn) => { docListeners[t] = fn; },
    removeEventListener: (t) => { delete docListeners[t]; },
    createElement: () => {
      const ovClasses = new Set();
      const ov = {
        className: "",
        innerHTML: "",
        offsetWidth: 420,
        removed: false,
        classList: {
          add: (c) => ovClasses.add(c),
          remove: (c) => ovClasses.delete(c),
          contains: (c) => ovClasses.has(c),
        },
        addEventListener: () => {},
        remove: function () { this.removed = true; },
      };
      return ov;
    },
    body: { appendChild: () => {} },
  };
  const nodes = {
    "#drawer": fakeDrawer,
    "#scrim": fakeScrim,
    "#drawerEyebrow": { textContent: "" },
    "#drawerTitle": { textContent: "" },
    "#drawerBody": { innerHTML: "" },
  };
  const sandbox = {
    window: {
      setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
      clearTimeout: () => {},
      matchMedia: () => ({ matches: false }),
    },
    document: fakeDoc,
    requestAnimationFrame: (fn) => fn(),
    $: (sel) => nodes[sel] || null,
    esc: engine.escapeHtml,
  };
  vm.runInNewContext(
    appSource.slice(start, sliceEnd) + "\nthis.__api = { openDrawer, closeDrawer, showInlineConfirmation };",
    sandbox
  );

  // 打开抽屉：inert=false，记录焦点
  sandbox.__api.openDrawer("记忆标题", "记忆详情", "<p>正文</p>");
  assert.equal(fakeDrawer.inert, false);
  assert.equal(drawerAttrs["aria-hidden"], "false");
  assert.equal(fakeScrim.hidden, false);

  // 关闭抽屉：若内部按钮有焦点必须先 blur，设 inert=true 并归还焦点
  fakeDoc.activeElement = insideBtn;
  sandbox.__api.closeDrawer();
  assert.equal(blurred, true, "关闭抽屉设置 aria-hidden 前必须 blur 内部焦点");
  assert.equal(fakeDrawer.inert, true);
  assert.equal(drawerAttrs["aria-hidden"], "true");
  assert.equal(triggerFocused, true, "关闭抽屉后应归还触发元素焦点");

  // 确认弹窗：Escape 取消并归还焦点
  let confirmTriggerFocused = false;
  fakeDoc.activeElement = { focus: () => { confirmTriggerFocused = true; } };
  const p = sandbox.__api.showInlineConfirmation("删除确认", "确定删除？", "删除");
  assert.ok(typeof docListeners.keydown === "function");
  docListeners.keydown({ key: "Escape", preventDefault: () => {} });
  const res = await p;
  assert.equal(res, false);
  assert.equal(confirmTriggerFocused, true, "关闭确认弹窗后应归还触发元素焦点");
});

test("legacy.html loads the versioned search engine before the panel app", () => {
  const html = fs.readFileSync(LEGACY_HTML_PATH, "utf8");
  const search = /src="\.\/search-engine\.js\?v=([^"]+)"/.exec(html);
  const app = /src="\.\/app\.js\?v=([^"]+)"/.exec(html);
  assert.ok(search && app, "搜索脚本和面板脚本都必须带缓存版本");
  assert.equal(search[1], app[1], "搜索脚本和面板脚本的缓存版本必须一致");
  assert.ok(search.index < app.index, "search-engine.js 必须在 app.js 之前加载");
});

test("search-engine: performance tuning tiers and DB health/slimming shortcuts are discoverable via plain-Chinese aliases", async () => {
  const rt = loadAppConfigRuntime();
  const { catalog } = rt.exports.buildConfigSearchCatalog({
    schema: realSchema,
    values: {},
    protected_keys: [],
    protected_modules: [],
  });
  const index = engine.prepare(catalog, {
    getTitle: (it) => it.title,
    getDesc: (it) => it.desc,
    getKey: (it) => it.key,
    getGroup: (it) => it.group,
    getAliases: (it) => it.aliases,
    getPriority: (it) => it.priority,
  });

  const perfAndDbCases = [
    ["性能调优", "performance"],
    ["低配机", "performance"],
    ["机械硬盘", "performance"],
    ["卡顿", "performance|budget"],
    ["瘦身", "maintenance\\.db_optimize"],
    ["体检", "maintenance\\.db_optimize"],
    ["释放空间", "maintenance\\.db_optimize"],
    ["VACUUM", "maintenance\\.db_optimize"],
    ["压缩", "maintenance\\.db_optimize"],
  ];

  for (const [query, pattern] of perfAndDbCases) {
    const hits = engine.search(index, query, { limit: 5 });
    assert.ok(hits.length > 0, `查询「${query}」应有命中结果`);
    const re = new RegExp(pattern, "i");
    const top3 = hits.slice(0, 3).map((h) => h.item.key);
    assert.ok(
      top3.some((k) => re.test(k)),
      `查询「${query}」Top-3 应包含 /${pattern}/，实际为: ${top3.join(", ")}`
    );
  }

  // Clicking DB health shortcut routes cleanly to migrate view with target anchor
  const dbHit = engine.search(index, "数据库体检", { limit: 3 }).find((h) => h.item.key === "maintenance.db_optimize");
  assert.ok(dbHit, "「数据库体检」应命中 maintenance.db_optimize 快捷入口");
  await rt.exports.activateConfigSearchHit(dbHit);
  assert.equal(rt.goCalls[rt.goCalls.length - 1].view, "migrate");
  assert.equal(rt.state.pendingViewFocus.viewId, "migrate");
  assert.equal(rt.state.pendingViewFocus.target, "dbHealthCard");
});

test("performance view and migrate DB health card: render semantic markup and zero hardcoded hex in new CSS", () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const cssSource = fs.readFileSync(path.join(PANEL_DIR, "app.css"), "utf8");

  // 1) Verify performance view renders hero, clamp banner, 5 tiers, collapsible 12 params, and DB strip
  const perfStart = appSource.indexOf("/* ============================================================\r\n   视图：性能调优");
  const perfAlt = appSource.indexOf("/* ============================================================\n   视图：性能调优");
  const pStart = perfStart >= 0 ? perfStart : perfAlt;
  const bootStart = appSource.indexOf("/* ============================================================\r\n   启动");
  const bootAlt = appSource.indexOf("/* ============================================================\n   启动");
  const pEnd = bootStart >= 0 ? bootStart : bootAlt;
  assert.ok(pStart > 0 && pEnd > pStart, "应在 app.js 中找到 视图：性能调优 区块");

  const views = {};
  const perfCtx = {
    window: { setTimeout: () => 1, clearTimeout: () => {} },
    state: { view: "performance", pendingViewFocus: null, configSchema: null },
    defineView: (id, cfg) => { views[id] = cfg; },
    $: () => null,
    $$: () => [],
    esc: engine.escapeHtml,
    compact: (v, f) => String(v ?? "").trim() || (f === undefined ? "" : f),
    num: (v, d) => Number(v).toFixed(d || 0).replace(/\.0+$/, ""),
    int: (v) => Math.round(Number(v) || 0),
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    fmtBytes: (b) => `${Math.round(Number(b) / 1048576)} MB`,
    icon: (name) => `<i>${name}</i>`,
    card: (t, s, b, a, ex) => `<section class="card ${ex || ""}"><h3>${t}</h3><p>${s}</p>${b}${a || ""}</section>`,
    apiGet: async () => ({}),
    apiPost: async () => ({}),
    withBusy: async (_t, fn) => fn(),
    toast: () => {},
    invalidatePool: () => {},
    bindSmoothDetails: () => {},
    prefersReducedMotion: () => false,
    requestAnimationFrame: (fn) => fn(),
    go: async () => {},
  };
  vm.runInNewContext(
    appSource.slice(pStart, pEnd) +
      "\nthis.__isPerfZeroAutoParam = isPerfZeroAutoParam;\nthis.__parseInputToRawValue = parseInputToRawValue;",
    perfCtx
  );

  const sampleTuning = {
    profile: "eco",
    profile_label: "省资源",
    effective_tier: "eco",
    effective_tier_label: "省资源",
    override_count: 1,
    overrides: { "performance.sqlite_cache_size_mb": 102 },
    clamped_fields: [
      { key: "performance.sqlite_cache_size_mb", label: "数据库页缓存", reason: "防爆内存保护：已限幅至 102 MB" },
    ],
    hardware: {
      effective_memory_mb: 1024,
      cpu_count: 2,
      memory_source: "cgroup_v2",
      is_32bit: false,
      recommended_tier: "eco",
      recommendation_reason: "检测到容器内存 1.0 GiB，推荐省资源档位。",
    },
    tiers: [
      { id: "auto", label: "智能自动", badge: "默认推荐", tagline: "自动识别", target_scene: "通用", highlights: ["自动识别"] },
      { id: "eco", label: "省资源", badge: "1–2G", tagline: "低内存", target_scene: "小服", highlights: ["float16"] },
      { id: "balanced", label: "均衡推荐", badge: "4–8G", tagline: "均衡", target_scene: "常规", highlights: ["float32"] },
      { id: "turbo", label: "高性能", badge: "16G+", tagline: "高并发", target_scene: "大库", highlights: ["mmap"] },
      { id: "compat", label: "慢盘兼容", badge: "HDD", tagline: "稳妥", target_scene: "机械盘", highlights: ["FULL"] },
    ],
    groups: [{ id: "sqlite", label: "数据库引擎", desc: "引擎参数" }],
    params: [
      {
        key: "performance.sqlite_cache_size_mb",
        group: "sqlite",
        label: "数据库页缓存",
        value_type: "int",
        unit: "MB",
        display_scale: 1,
        min: 4,
        max: 256,
        step: 4,
        hot_reload: true,
        effect_scope: "保存后立即生效",
        summary: "热页缓存",
        up_effect: "调大：读盘更少",
        down_effect: "调小：更省内存",
        tier_default: 8,
        effective_value: 102,
        overridden: true,
        clamped: { key: "performance.sqlite_cache_size_mb", reason: "已限幅" },
      },
    ],
    db_summary: { primary_db_bytes: 52428800, wal_bytes: 1048576, scoped_total_bytes: 2097152, grand_total_bytes: 55574528 },
  };
  const perfHtml = views.performance.render(sampleTuning);
  assert.ok(perfHtml.includes("基于「省资源」· 已微调 1 项"));
  assert.ok(perfHtml.includes("已触发防爆内存安全限幅"));
  assert.ok(perfHtml.includes('data-perf-tier="compat"'));
  assert.ok(perfHtml.includes("展开高级性能微调"));
  assert.ok(perfHtml.includes("调大：读盘更少"));
  assert.ok(perfHtml.includes("前往数据库体检与一键瘦身"));

  // Verify range_bound clamping does NOT mislabel as RAM OOM, and mixed clamping separates both banners
  const rangeOnlyHtml = views.performance.render({
    ...sampleTuning,
    clamped_fields: [
      {
        key: "memory_injection.hook_request_budget_seconds",
        label: "回复前记忆等待上限",
        kind: "range_bound",
        reason: "「回复前记忆等待上限」已从 0.05 秒自动限幅为 0.1 秒（低于安全下限，已调整至最小值）",
      },
    ],
  });
  assert.ok(rangeOnlyHtml.includes("已触发参数安全范围自动调整"));
  assert.ok(!rangeOnlyHtml.includes("已触发防爆内存安全限幅"));

  const mixedClampHtml = views.performance.render({
    ...sampleTuning,
    clamped_fields: [
      {
        key: "performance.sqlite_cache_size_mb",
        label: "数据库页缓存",
        kind: "ram_oom",
        reason: "防爆内存保护：已限幅至 102 MB",
      },
      {
        key: "memory_injection.hook_request_budget_seconds",
        label: "回复前记忆等待上限",
        kind: "range_bound",
        reason: "「回复前记忆等待上限」已从 0.05 秒自动限幅为 0.1 秒",
      },
    ],
  });
  assert.ok(mixedClampHtml.includes("已触发防爆内存安全限幅（1 项）"));
  assert.ok(mixedClampHtml.includes("已触发参数安全范围自动调整（1 项）"));

  // Verify float & int zero_means_auto helpers treat <= 0 / blank as follow-tier sentinel (null)
  const floatBudgetParam = {
    key: "memory_injection.hook_request_budget_seconds",
    value_type: "float",
    display_scale: 1,
    zero_means_auto: true,
  };
  assert.equal(perfCtx.__isPerfZeroAutoParam(floatBudgetParam), true);
  assert.equal(perfCtx.__parseInputToRawValue(floatBudgetParam, { value: "0" }), null);
  assert.equal(perfCtx.__parseInputToRawValue(floatBudgetParam, { value: "0.0" }), null);
  assert.equal(perfCtx.__parseInputToRawValue(floatBudgetParam, { value: "-1" }), null);
  assert.equal(perfCtx.__parseInputToRawValue(floatBudgetParam, { value: "   " }), null);
  assert.equal(perfCtx.__parseInputToRawValue(floatBudgetParam, { value: "0.05" }), 0.05);
  assert.equal(perfCtx.__parseInputToRawValue(floatBudgetParam, { value: "2.5" }), 2.5);
  assert.equal(
    (appSource.match(/function\s+isPerfZeroAutoParam\s*\(/g) || []).length,
    1,
    "isPerfZeroAutoParam 在 app.js 中应仅有唯一定义"
  );

  // 2) Verify migrate view renderDbHealthCard renders KPIs, vector bar, recommendations, preflight warning, and shrink report
  const migStart = appSource.indexOf("/* ============================================================\r\n   视图：维护与迁移");
  const migAlt = appSource.indexOf("/* ============================================================\n   视图：维护与迁移");
  const mStart = migStart >= 0 ? migStart : migAlt;
  const qStart = appSource.indexOf("/* ============================================================\r\n   视图：待修复批次");
  const qAlt = appSource.indexOf("/* ============================================================\n   视图：待修复批次");
  const mEnd = qStart >= 0 ? qStart : qAlt;
  assert.ok(mStart > 0 && mEnd > mStart, "应在 app.js 中找到 视图：维护与迁移 区块");

  const migViews = {};
  vm.runInNewContext(appSource.slice(mStart, mEnd) + "\nthis.__renderDbHealthCard = renderDbHealthCard;", {
    window: { setTimeout: () => 1, clearTimeout: () => {} },
    state: { view: "migrate", pendingViewFocus: null },
    defineView: (id, cfg) => { migViews[id] = cfg; },
    $: () => null,
    $$: () => [],
    esc: engine.escapeHtml,
    compact: (v, f) => String(v ?? "").trim() || (f === undefined ? "" : f),
    int: (v) => Math.round(Number(v) || 0),
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    fmtBytes: (b) => `${Math.round(Number(b) / 1048576)} MB`,
    jsonPreview: (o) => JSON.stringify(o),
    card: (t, s, b, a, ex) => `<section class="card ${ex || ""}"><h3>${t}</h3><p>${s}</p>${b}${a || ""}</section>`,
    emptyState: (t, s) => `<div>${t}:${s}</div>`,
    apiTry: async (fn, fb) => fb,
    apiGet: async () => ({}),
    apiPost: async () => ({}),
    withBusy: async (_t, fn) => fn(),
    showInlineConfirmation: async () => true,
    toast: () => {},
    invalidatePool: () => {},
    prefersReducedMotion: () => false,
    requestAnimationFrame: (fn) => fn(),
    go: async () => {},
  });

  const migHtml = migViews.migrate.render({
    preset: { preset: "standard" },
    dbHealth: {
      ok: true,
      health: {
        configured_vector_precision: "float32",
        primary: {
          total_bytes: 104857600,
          files: { db_bytes: 94371840, wal_bytes: 10485760 },
          freelist_bytes: 12582912,
          freelist_count: 3072,
          auto_vacuum: 2,
          vector_precision: "float32",
          embeddings: {
            total_rows: 1000,
            float64_rows: 400,
            float32_rows: 500,
            float16_rows: 100,
            json_rows: 0,
            archived_orphan_rows: 15,
            vector_bytes: 20971520,
            estimated_transcode_savings_bytes: 5242880,
          },
          disk_preflight: { ok: false, message: "磁盘剩余空间不足 2.2 倍主库大小" },
          recommendations: ["检测到 400 条旧版 float64 向量"],
        },
        scoped: { total_bytes: 4194304 },
      },
    },
    dbShrinkReport: {
      ok: true,
      primary: {
        before_bytes: 104857600,
        after_bytes: 73400320,
        bytes_reclaimed: 31457280,
        vacuum_mode: "incremental_vacuum",
        transcode: { transcoded: 400, purged_orphans: 15 },
      },
      notice: "",
    },
    output: null,
  });
  assert.ok(migHtml.includes("数据库体检与一键瘦身"));
  assert.ok(migHtml.includes("一键常规无损瘦身（推荐）"));
  assert.ok(migHtml.includes("深度整理压缩（全量 VACUUM）"));
  assert.ok(migHtml.includes("磁盘剩余空间不足 2.2 倍主库大小"));
  assert.ok(migHtml.includes("最近一次瘦身结果"));
  assert.ok(migHtml.includes("增量无损回收"));
  assert.ok(
    migHtml.includes("仅整理向量存储、清理已归档/无主向量索引与超期内部回执，绝不删除任何记忆、聊天原文、人物关系或配置"),
    "体检卡瘦身说明必须明确提示绝不删除任何业务数据"
  );

  // Also verify scoped disk_preflight warning renders when primary preflight passes
  const scopedWarnHtml = migViews.migrate.render({
    preset: { preset: "standard" },
    dbHealth: {
      ok: true,
      health: {
        configured_vector_precision: "float32",
        primary: {
          total_bytes: 10485760,
          files: { db_bytes: 10485760, wal_bytes: 0 },
          freelist_bytes: 0,
          freelist_count: 0,
          auto_vacuum: 2,
          vector_precision: "float32",
          embeddings: { total_rows: 0, float64_rows: 0, float32_rows: 0, float16_rows: 0, json_rows: 0, archived_orphan_rows: 0, vector_bytes: 0, estimated_transcode_savings_bytes: 0 },
          disk_preflight: { ok: true, available_free_bytes: 512 * 1048576, required_free_bytes: 96 * 1048576 },
          recommendations: [],
        },
        scoped: {
          total_bytes: 4194304,
          disk_preflight: { ok: false, reason: "disk_usage_unavailable", message: "无法读取副库磁盘剩余空间，已安全阻断副库全量 VACUUM。" },
        },
      },
    },
    dbShrinkReport: null,
    output: null,
  });
  assert.ok(scopedWarnHtml.includes("副库深度压缩空间预检未通过"));
  assert.ok(scopedWarnHtml.includes("无法读取副库磁盘剩余空间"));

  // 3) Verify new CSS section 8 has ZERO hardcoded hex colors and covers mobile touch & narrow-screen rules
  const sec8Idx = cssSource.indexOf("/* ---------- 8. 性能调优视图与数据库体检瘦身卡片");
  assert.ok(sec8Idx > 0, "app.css 应包含第 8 节性能调优与数据库体检样式");
  const sec8Css = cssSource.slice(sec8Idx);
  assert.equal(sec8Css.match(/#[0-9a-fA-F]{3,8}\b/g), null, "新增性能调优与数据库体检 CSS 严禁包含硬编码色值");
  assert.ok(sec8Css.includes("@media (max-width: 520px)") && sec8Css.includes("repeat(2, minmax(0, 1fr))"), "<=520px .db-kpi-grid 应为 2 列网格");
  assert.ok(sec8Css.includes("@media (max-width: 340px)") && sec8Css.includes("grid-template-columns: minmax(0, 1fr)"), "<=340px .db-kpi-grid 应退化为单列");
  assert.ok(sec8Css.includes(".db-action-btns .btn") && sec8Css.includes("min-height: 38px"), "移动端长文案瘦身按钮应允许换行且触控高 >=38px");
  assert.ok(sec8Css.includes(".perf-param-ctrl select") && sec8Css.includes("min-height: 36px"), "移动端参数下拉与输入框应满宽且触控高 >=36px");
  assert.ok(sec8Css.includes(".db-health-card .card-head-actions"), "移动端数据库体检卡片按钮组应允许折行");
  assert.ok(sec8Css.includes(".content > .is-inplace-refresh") && sec8Css.includes("animation: none"), "原地局部刷新容器应禁用 viewIn 滑入动画重播");
});

test("go(viewId, { inPlace: true }) skips skeleton flash, suppresses viewIn animation, and preserves scroll & focus", async () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const routeStart = appSource.indexOf("/* ------------------------------------------------------------\r\n   路由");
  const routeAlt = appSource.indexOf("/* ------------------------------------------------------------\n   路由");
  const rStart = routeStart >= 0 ? routeStart : routeAlt;
  const compStart = appSource.indexOf("/* ------------------------------------------------------------\r\n   组件片段");
  const compAlt = appSource.indexOf("/* ------------------------------------------------------------\n   组件片段");
  const rEnd = compStart >= 0 ? compStart : compAlt;
  assert.ok(rStart > 0 && rEnd > rStart, "应在 app.js 中找到 路由 区块");

  const skeletonWrites = [];
  let innerHtmlHistory = [];
  let mountedNode = null;
  let focusCalls = [];
  const makeFakeEl = (id) => {
    const classes = new Set();
    return {
      id: id || "",
      disabled: false,
      _html: "",
      children: [],
      get firstElementChild() { return this.children[0] || null; },
      get innerHTML() { return this._html; },
      set innerHTML(v) {
        this._html = String(v);
        if (this.id === "content") {
          innerHtmlHistory.push(this._html);
          if (this._html.includes("skeleton")) skeletonWrites.push(this._html);
        }
        if (this._html === "") this.children = [];
      },
      appendChild(child) { this.children.push(child); mountedNode = child; return child; },
      classList: {
        add(c) { classes.add(c); },
        contains(c) { return classes.has(c); },
      },
      contains(target) { return Boolean(target && target.__insideHost); },
      scrollTop: 0,
      focus(opts) { focusCalls.push({ id: this.id, opts }); },
    };
  };

  const host = makeFakeEl("content");
  const saveBtn = makeFakeEl("perfSaveBtn");
  saveBtn.__insideHost = true;
  const toasts = [];
  let loadCount = 0;
  let failNext = false;
  let scrollToCalls = [];

  const sandbox = {
    NAV_KEY: "mc_nav",
    VIEWS: {
      performance: {
        title: "性能调优",
        eyebrow: "Settings · Performance",
        hint: "hint",
        async load() {
          loadCount += 1;
          if (failNext) throw new Error("network down");
          return { rev: loadCount };
        },
        render(payload) { return `<div data-rev="${payload.rev}">rev ${payload.rev}</div>`; },
        mount() {},
      },
    },
    state: { view: "", group: "", mode: "standard" },
    findGroupOf: () => "settings",
    renderRail: () => {},
    esc: engine.escapeHtml,
    toast: (msg, tone) => toasts.push({ msg, tone }),
    $: (sel, root) => {
      if (sel === "#content") return host;
      if (sel === "#perfSaveBtn" && root) return saveBtn;
      if (sel === "#viewEyebrow" || sel === "#viewTitle" || sel === "#viewHint") return { textContent: "" };
      return null;
    },
    document: {
      title: "",
      activeElement: null,
      createElement: () => makeFakeEl(""),
    },
    window: {
      localStorage: { setItem() {} },
      scrollY: 0,
      scrollTo(x, y) { scrollToCalls.push([x, y]); },
    },
  };
  vm.runInNewContext(appSource.slice(rStart, rEnd) + "\nthis.__go = go;", sandbox);

  // 1) Initial navigation shows skeleton and does NOT tag is-inplace-refresh
  await sandbox.__go("performance");
  assert.equal(skeletonWrites.length, 1);
  assert.equal(mountedNode.classList.contains("is-inplace-refresh"), false);

  // 2) In-place refresh on the same view: zero skeleton write, tagged is-inplace-refresh, restores scroll & focus
  host.scrollTop = 345;
  sandbox.window.scrollY = 180;
  sandbox.document.activeElement = saveBtn;
  await sandbox.__go("performance", { inPlace: true });
  assert.equal(skeletonWrites.length, 1, "inPlace 刷新不得写入 220px skeleton 骨架屏");
  assert.equal(mountedNode.classList.contains("is-inplace-refresh"), true, "inPlace 刷新容器必须带 is-inplace-refresh");
  assert.equal(host.scrollTop, 345, "inPlace 刷新必须保留 #content scrollTop");
  assert.deepEqual(scrollToCalls[scrollToCalls.length - 1], [0, 180], "inPlace 刷新在移动端应保留 window.scrollY");
  assert.equal(focusCalls.length, 1);
  assert.equal(focusCalls[0].id, "perfSaveBtn");

  // 3) Reload failure during inPlace preserves existing DOM and emits an error toast
  const prevChild = host.firstElementChild;
  failNext = true;
  await sandbox.__go("performance", { inPlace: true });
  assert.equal(host.firstElementChild, prevChild, "inPlace 刷新失败时不得销毁当前页面");
  assert.ok(toasts.some((t) => t.tone === "error" && t.msg.includes("network down")));
});

test("performance save triggers inPlace refresh; migrate DB health & shrink update in place without clearing form inputs", async () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");

  // --- Part 1: performance view applyTuning calls go('performance', { inPlace: true }) ---
  const perfStart = appSource.indexOf("/* ============================================================\r\n   视图：性能调优");
  const perfAlt = appSource.indexOf("/* ============================================================\n   视图：性能调优");
  const pStart = perfStart >= 0 ? perfStart : perfAlt;
  const bootStart = appSource.indexOf("/* ============================================================\r\n   启动");
  const bootAlt = appSource.indexOf("/* ============================================================\n   启动");
  const pEnd = bootStart >= 0 ? bootStart : bootAlt;

  const perfGoCalls = [];
  const perfListeners = {};
  const makeBtn = (id) => ({
    id,
    disabled: false,
    textContent: "",
    addEventListener(type, fn) { perfListeners[`${id}:${type}`] = fn; },
  });
  const perfViews = {};
  vm.runInNewContext(appSource.slice(pStart, pEnd), {
    window: { setTimeout: () => 1, clearTimeout: () => {} },
    state: { view: "performance", pendingViewFocus: null, configSchema: {} },
    defineView: (id, cfg) => { perfViews[id] = cfg; },
    $: (sel) => {
      if (sel === "#perfSaveBtn") return makeBtn("perfSaveBtn");
      if (sel === "#perfResetAllBtn") return makeBtn("perfResetAllBtn");
      return null;
    },
    $$: () => [],
    esc: engine.escapeHtml,
    compact: (v, f) => String(v ?? "").trim() || (f === undefined ? "" : f),
    num: (v) => String(v),
    int: (v) => Math.round(Number(v) || 0),
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    fmtBytes: (b) => `${b} B`,
    icon: () => "",
    card: (_t, _s, b) => b,
    apiGet: async () => ({}),
    apiPost: async () => ({ tuning: { hot_reload: { read_pool_generation: 2 }, clamped_fields: [] } }),
    withBusy: async (_t, fn) => fn(),
    toast: () => {},
    invalidatePool: () => {},
    bindSmoothDetails: () => {},
    prefersReducedMotion: () => false,
    requestAnimationFrame: (fn) => fn(),
    go: async (viewId, opts) => { perfGoCalls.push({ viewId, opts }); },
  });
  perfViews.performance.mount({}, { profile: "balanced", override_count: 0, overrides: {}, params: [] });
  await perfListeners["perfSaveBtn:click"]();
  await perfListeners["perfResetAllBtn:click"]();
  assert.equal(perfGoCalls.length, 2);
  assert.equal(perfGoCalls[0].viewId, "performance");
  assert.equal(Boolean(perfGoCalls[0].opts && perfGoCalls[0].opts.inPlace), true, "性能调优保存必须使用 inPlace 刷新");
  assert.equal(Boolean(perfGoCalls[1].opts && perfGoCalls[1].opts.inPlace), true, "恢复档位默认必须使用 inPlace 刷新");

  // --- Part 2: migrate view DB health refresh / shrink / preview preserve #portablePath, #lmPath, #releaseBatchId ---
  const migStart = appSource.indexOf("/* ============================================================\r\n   视图：维护与迁移");
  const migAlt = appSource.indexOf("/* ============================================================\n   视图：维护与迁移");
  const mStart = migStart >= 0 ? migStart : migAlt;
  const qStart = appSource.indexOf("/* ============================================================\r\n   视图：待修复批次");
  const qAlt = appSource.indexOf("/* ============================================================\n   视图：待修复批次");
  const mEnd = qStart >= 0 ? qStart : qAlt;

  const migViews = {};
  const migGoCalls = [];
  const migToasts = [];
  const confirmCalls = [];
  let healthFetchCount = 0;
  let optimizePayloads = [];

  const makeSlotEl = (id) => ({
    id,
    innerHTML: "",
    contains: () => false,
  });
  const dbHealthSlot = makeSlotEl("dbHealthSlot");
  const migrateOutputSlot = makeSlotEl("migrateOutputSlot");
  const portablePathInput = { id: "portablePath", value: "/data/my_export.jsonl" };
  const lmPathInput = { id: "lmPath", value: "/data/livingmemory.db" };
  const releaseBatchInput = { id: "releaseBatchId", value: "sb_keep_me_99" };

  let slotButtons = {};
  const makeSlotButton = (id) => {
    const btn = {
      id,
      disabled: false,
      textContent: id === "dbHealthRefreshBtn" ? "刷新体检" : id,
      handlers: {},
      addEventListener(type, fn) { this.handlers[type] = fn; },
    };
    slotButtons[id] = btn;
    return btn;
  };
  let staticButtons = {};
  const makeStaticButton = (id) => {
    if (!staticButtons[id]) {
      staticButtons[id] = {
        id,
        handlers: {},
        addEventListener(type, fn) { this.handlers[type] = fn; },
      };
    }
    return staticButtons[id];
  };
  const resetSlotButtons = () => {
    slotButtons = {};
    makeSlotButton("dbHealthRefreshBtn");
    makeSlotButton("dbGoPerfBtn");
    makeSlotButton("dbShrinkRegularBtn");
    makeSlotButton("dbShrinkFullBtn");
  };
  resetSlotButtons();
  const origSlotDesc = { value: "" };
  Object.defineProperty(dbHealthSlot, "innerHTML", {
    get() { return origSlotDesc.value; },
    set(v) {
      origSlotDesc.value = String(v);
      resetSlotButtons();
    },
  });

  vm.runInNewContext(appSource.slice(mStart, mEnd), {
    window: { setTimeout: () => 1, clearTimeout: () => {} },
    document: { activeElement: portablePathInput },
    state: { view: "migrate", pendingViewFocus: null },
    defineView: (id, cfg) => { migViews[id] = cfg; },
    $: (sel, root) => {
      if (sel === "#dbHealthSlot") return dbHealthSlot;
      if (sel === "#migrateOutputSlot") return migrateOutputSlot;
      if (sel === "#portablePath") return portablePathInput;
      if (sel === "#lmPath") return lmPathInput;
      if (sel === "#releaseBatchId") return releaseBatchInput;
      if (sel === "#dbHealthRefreshBtn") return slotButtons.dbHealthRefreshBtn;
      if (sel === "#dbGoPerfBtn") return slotButtons.dbGoPerfBtn;
      if (sel === "#dbShrinkRegularBtn") return slotButtons.dbShrinkRegularBtn;
      if (sel === "#dbShrinkFullBtn") return slotButtons.dbShrinkFullBtn;
      if (sel.startsWith("#")) return makeStaticButton(sel.slice(1));
      return null;
    },
    $$: () => [],
    esc: engine.escapeHtml,
    compact: (v, f) => String(v ?? "").trim() || (f === undefined ? "" : f),
    int: (v) => Math.round(Number(v) || 0),
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    fmtBytes: (b) => `${Math.round(Number(b) / 1048576)} MB`,
    jsonPreview: (o) => JSON.stringify(o),
    card: (t, s, b, a, ex) => `<section class="card ${ex || ""}"><h3>${t}</h3><p>${s}</p>${b}${a || ""}</section>`,
    emptyState: (t, s) => `<div>${t}:${s}</div>`,
    apiTry: async (fn, fb) => fb,
    apiGet: async (url) => {
      if (url === "/maintenance/db_health") {
        healthFetchCount += 1;
        return {
          health: {
            configured_vector_precision: "float16",
            primary: {
              total_bytes: (100 - healthFetchCount * 10) * 1048576,
              files: { db_bytes: 80 * 1048576, wal_bytes: 2 * 1048576 },
              freelist_bytes: 0,
              freelist_count: 0,
              auto_vacuum: 2,
              vector_precision: "float16",
              embeddings: { total_rows: 10, float64_rows: 0, float32_rows: 0, float16_rows: 10, json_rows: 0, archived_orphan_rows: 0, vector_bytes: 1024, estimated_transcode_savings_bytes: 0 },
              recommendations: [],
            },
            scoped: { total_bytes: 0 },
          },
        };
      }
      if (url.startsWith("/data/import/preview")) {
        return { preview: true, count: 7 };
      }
      return {};
    },
    apiPost: async (url, body) => {
      if (url === "/maintenance/db_optimize") {
        optimizePayloads.push(body);
        return {
          ok: true,
          primary: {
            before_bytes: 90 * 1048576,
            after_bytes: 60 * 1048576,
            bytes_reclaimed: 30 * 1048576,
            vacuum_mode: body.run_full_vacuum ? "full_vacuum_incremental_enabled" : "incremental_vacuum",
            transcode: { transcoded: 12, purged_orphans: 2 },
          },
        };
      }
      return { ok: true };
    },
    withBusy: async (_t, fn) => fn(),
    showInlineConfirmation: async (title, msg, confirmLabel) => {
      confirmCalls.push({ title, msg, confirmLabel });
      return true;
    },
    toast: (msg, tone) => migToasts.push({ msg, tone }),
    invalidatePool: () => {},
    prefersReducedMotion: () => false,
    requestAnimationFrame: (fn) => fn(),
    go: async (viewId, opts) => { migGoCalls.push({ viewId, opts }); },
  });

  const rootNode = { isConnected: true };
  migViews.migrate.mount(rootNode);

  // 1) Click 刷新体检 -> partial update of #dbHealthSlot only, zero go() call, form values untouched
  await slotButtons.dbHealthRefreshBtn.handlers.click();
  assert.equal(migGoCalls.length, 0, "点击刷新体检不得触发整页 go('migrate')");
  assert.equal(healthFetchCount, 1);
  assert.ok(dbHealthSlot.innerHTML.includes("90 MB"), "体检卡应原地刷新为最新体积");
  assert.equal(portablePathInput.value, "/data/my_export.jsonl");
  assert.equal(lmPathInput.value, "/data/livingmemory.db");
  assert.equal(releaseBatchInput.value, "sb_keep_me_99");

  // 2) Click 一键常规无损瘦身 (on the rebound button!) -> partial update of output & health slot, zero go()
  await slotButtons.dbShrinkRegularBtn.handlers.click();
  assert.equal(migGoCalls.length, 0, "常规瘦身不得触发整页 go('migrate')");
  assert.equal(optimizePayloads.length, 1);
  assert.equal(optimizePayloads[0].run_full_vacuum, false);
  assert.ok(dbHealthSlot.innerHTML.includes("最近一次瘦身结果"), "瘦身后体检卡应原地展示瘦身报告");
  assert.ok(migrateOutputSlot.innerHTML.includes("incremental_vacuum"), "输出区应原地更新瘦身 JSON");
  assert.equal(portablePathInput.value, "/data/my_export.jsonl");
  assert.equal(lmPathInput.value, "/data/livingmemory.db");
  assert.equal(releaseBatchInput.value, "sb_keep_me_99");

  // 3) Click 深度整理压缩 -> partial update, zero go(), form values still intact, confirmation explicitly states non-destructive
  await slotButtons.dbShrinkFullBtn.handlers.click();
  assert.equal(migGoCalls.length, 0, "深度压缩不得触发整页 go('migrate')");
  assert.equal(confirmCalls.length, 1);
  assert.ok(
    confirmCalls[0].msg.includes("仅整理向量存储、清理已归档/无主向量索引与超期内部回执，绝不删除任何记忆、聊天原文、人物关系或配置"),
    "深度压缩确认弹窗必须明确注明绝不删除任何业务数据"
  );
  assert.equal(optimizePayloads.length, 2);
  assert.equal(optimizePayloads[1].run_full_vacuum, true);
  assert.ok(migrateOutputSlot.innerHTML.includes("full_vacuum_incremental_enabled"));
  assert.equal(portablePathInput.value, "/data/my_export.jsonl");
  assert.equal(lmPathInput.value, "/data/livingmemory.db");
  assert.equal(releaseBatchInput.value, "sb_keep_me_99");

  // 4) Click 预览导入 -> output updates in place without wiping #portablePath / #lmPath / #releaseBatchId
  await staticButtons.portablePreviewBtn.handlers.click();
  assert.equal(migGoCalls.length, 0, "预览导入不得触发整页 go('migrate')");
  assert.ok(migrateOutputSlot.innerHTML.includes("&quot;count&quot;:7"));
  assert.equal(portablePathInput.value, "/data/my_export.jsonl");
  assert.equal(lmPathInput.value, "/data/livingmemory.db");
  assert.equal(releaseBatchInput.value, "sb_keep_me_99");
});

test("migrate view displays allowed server directories with one-click copy buttons", async () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const start = appSource.indexOf("const PRESET_LABELS =");
  const end = appSource.indexOf("/* ============================================================\r\n   视图：待修复批次", start);
  const endAlt = appSource.indexOf("/* ============================================================\n   视图：待修复批次", start);
  const sliceEnd = end >= 0 ? end : endAlt;
  assert.ok(start > 0 && sliceEnd > start, "应定位到维护与迁移视图区块");

  const views = {};
  const loadedRoutes = [];
  const copied = [];
  const toasts = [];
  const sandbox = {
    navigator: {
      clipboard: {
        writeText: async (text) => {
          copied.push(text);
        },
      },
    },
    document: { createElement: () => ({}), body: { appendChild: () => {}, removeChild: () => {} } },
    defineView: (id, cfg) => { views[id] = cfg; },
    state: {},
    apiTry: async (fn, fallback) => { try { return await fn(); } catch (_) { return fallback; } },
    apiGet: async (url) => {
      loadedRoutes.push(url);
      if (url === "/maintenance/db_health") return { health: {} };
      if (url === "/maintenance/livingmemory-orphans/status") {
        return { ok: true, orphan_status: { total_livingmemory: 0, orphan_total: 0 }, binding_targets: [] };
      }
      if (url.startsWith("/maintenance/mutation-ledger")) return { data: { items: [], total: 0, ttl_days: 30 } };
      if (url === "/maintenance/health-clinic/scan") {
        return { scan: { probes: [], healthy_count: 5, issue_count: 0, total_probes: 5 } };
      }
      assert.equal(url, "/operations/preset");
      return {
        preset: { preset: "standard" },
        allowed_import_roots: {
          memory_data_dir: "/AstrBot/data/plugin_data/astrbot_plugin_memory_companion",
          portable_export_dir: "/AstrBot/data/plugin_data/astrbot_plugin_memory_companion/exports",
          plugin_data_dir: "/AstrBot/data/plugin_data",
        },
      };
    },
    apiPost: async () => ({ ok: true }),
    compact: (v, fallback) => {
      const t = String(v ?? "").trim();
      return t || (fallback === undefined ? "" : fallback);
    },
    esc: engine.escapeHtml,
    fmtBytes: (v) => `${Number(v) || 0} B`,
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    card: (_t, _s, body) => `<section>${body}</section>`,
    emptyState: (t, s) => `<div>${t}:${s}</div>`,
    jsonPreview: (v) => JSON.stringify(v),
    withBusy: async (_l, fn) => fn(),
    toast: (msg, tone) => { toasts.push({ msg, tone }); },
    go: () => {},
    $: () => null,
    $$: (sel) => {
      if (sel === "[data-copy-path]") {
        const listeners = {};
        return [{
          dataset: { copyPath: "/AstrBot/data/plugin_data" },
          addEventListener: (ev, fn) => { listeners[ev] = fn; },
          triggerClick: () => listeners.click && listeners.click(),
        }];
      }
      return [];
    },
    int: (v) => parseInt(v, 10) || 0,
    showInlineConfirmation: async () => false,
  };
  vm.runInNewContext(appSource.slice(start, sliceEnd), sandbox);

  const loaded = await views.migrate.load();
  assert.deepEqual(loadedRoutes.sort(), [
    "/maintenance/db_health",
    "/maintenance/livingmemory-orphans/status",
    "/maintenance/mutation-ledger?limit=50",
    "/operations/preset",
  ]);
  assert.equal(loaded.healthClinic && loaded.healthClinic.loading, true, "migrate.load must not block on slow health-clinic scan");
  const html = views.migrate.render(loaded);
  assert.ok(html.includes("正在只读体检数据库"), "initial migrate render must show non-blocking health-clinic loading state");
  assert.ok(html.includes("主库总占用"));
  assert.ok(html.includes("/AstrBot/data/plugin_data/astrbot_plugin_memory_companion/exports"));
  assert.ok(html.includes("/AstrBot/data/plugin_data"));
  assert.ok(html.includes("data-copy-path="));
  assert.ok(html.includes("复制路径"));
  assert.ok(html.includes('class="allowed-path-hint"'));
  assert.ok(html.includes('class="allowed-path-hint-text"'));
  assert.ok(html.includes('class="allowed-path-hint-code"'));
  assert.ok(html.includes('class="btn is-sm allowed-path-hint-btn"'));
  assert.ok(!/<div class="allowed-path-hint"[^>]*style=/.test(html), "允许目录提示应使用语义类而非内联样式");
  assert.ok(!/#[0-9a-fA-F]{3,8}\b/.test(html), "渲染片段中不应包含硬编码十六进制色值");

  const appCss = fs.readFileSync(path.join(PANEL_DIR, "app.css"), "utf8");
  assert.ok(appCss.includes(".allowed-path-hint {"), "app.css 应定义 .allowed-path-hint");
  assert.ok(appCss.includes("min-width: min(180px, 100%);"), "允许目录文案应支持窄屏防溢出");
  assert.ok(appCss.includes("font-family: var(--font-mono);"), "路径代码应使用 --font-mono 令牌");
  assert.ok(
    /@media\s*\(max-width:\s*640px\)\s*\{\s*\.allowed-path-hint-btn\s*\{\s*min-height:\s*34px;/.test(appCss),
    "移动端复制按钮应保证至少 34px 触控高度"
  );

  let copyButton = null;
  sandbox.$$ = (sel) => {
    if (sel === "[data-copy-path]") {
      const listeners = {};
      copyButton = {
        dataset: { copyPath: "/AstrBot/data/plugin_data" },
        addEventListener: (ev, fn) => { listeners[ev] = fn; },
        click: () => listeners.click(),
      };
      return [copyButton];
    }
    return [];
  };
  views.migrate.mount({});
  assert.ok(copyButton, "mount 应绑定复制路径按钮");
  await copyButton.click();
  assert.deepEqual(copied, ["/AstrBot/data/plugin_data"]);
  assert.equal(toasts[0].tone, "ok");
});

test("schema hygiene: zero stale vector_storage_precision keys, 100% real schema keys, and aligned people.html search-engine asset", () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const engineSource = fs.readFileSync(ENGINE_PATH, "utf8");
  const peopleJsSource = fs.readFileSync(path.join(PANEL_DIR, "people.js"), "utf8");
  const peopleHtmlSource = fs.readFileSync(path.join(PANEL_DIR, "people.html"), "utf8");
  const perfPySource = fs.readFileSync(path.join(ROOT, "core", "performance_tuning.py"), "utf8");

  assert.equal(appSource.includes("vector_storage_precision"), false, "app.js 不应残留过期键 vector_storage_precision");
  assert.equal(engineSource.includes("vector_storage_precision"), false, "search-engine.js 不应残留过期键 vector_storage_precision");
  assert.equal(peopleJsSource.includes("vector_storage_precision"), false, "people.js 不应残留过期键 vector_storage_precision");
  assert.equal(engineSource.includes("function scoreSingleToken("), false, "search-engine.js 应移除未使用的死函数 scoreSingleToken");

  const rt = loadAppConfigRuntime();
  const { CONFIG_COMMON_KEYS, CONFIG_OPTION_LABELS, CONFIG_CHOICE_CARDS, PERFORMANCE_TUNING_PARAM_ALIASES } = rt.exports;

  const OPTIONAL_FORWARD_SCHEMA_KEYS = new Set(["memory_summary.thinking_mode"]);
  for (const [modId, keys] of Object.entries(CONFIG_COMMON_KEYS)) {
    assert.ok(realSchema[modId], `CONFIG_COMMON_KEYS 引用了不存在的模块: ${modId}`);
    for (const k of keys) {
      const fullKey = `${modId}.${k}`;
      if (OPTIONAL_FORWARD_SCHEMA_KEYS.has(fullKey) && !(realSchema[modId].items && realSchema[modId].items[k])) {
        continue;
      }
      assert.ok(realSchema[modId].items && realSchema[modId].items[k], `CONFIG_COMMON_KEYS 引用了不存在的键: ${fullKey}`);
    }
  }
  for (const fullKey of [...Object.keys(CONFIG_OPTION_LABELS), ...Object.keys(CONFIG_CHOICE_CARDS), ...Object.keys(PERFORMANCE_TUNING_PARAM_ALIASES)]) {
    const [modId, fieldKey] = fullKey.split(".");
    if (OPTIONAL_FORWARD_SCHEMA_KEYS.has(fullKey) && !(realSchema[modId] && realSchema[modId].items && realSchema[modId].items[fieldKey])) {
      continue;
    }
    assert.ok(realSchema[modId] && realSchema[modId].items && realSchema[modId].items[fieldKey], `配置元数据引用了不存在的 schema 键: ${fullKey}`);
  }

  // 核对前端 19 个性能调优参数键与 core/performance_tuning.py 严格一致
  const pyPerfKeys = Array.from(perfPySource.matchAll(/PerformanceParamSpec\(\s*key="([^"]+)"/g), (m) => m[1]).sort();
  assert.equal(pyPerfKeys.length, 19, "performance_tuning.py 应定义 19 个调优参数");
  assert.deepEqual(Object.keys(PERFORMANCE_TUNING_PARAM_ALIASES).sort(), pyPerfKeys, "app.js 性能参数清单应与后端 19 项严格一致");

  // 核对 people.html 以一致版本号在 people.js 之前加载 search-engine.js
  const pSearch = /src="\.\/search-engine\.js\?v=([^"]+)"/.exec(peopleHtmlSource);
  const pApp = /src="\.\/people\.js\?v=([^"]+)"/.exec(peopleHtmlSource);
  assert.ok(pSearch && pApp, "people.html 必须带版本加载 search-engine.js 与 people.js");
  assert.equal(pSearch[1], pApp[1], "people.html 的 search-engine.js 与 people.js 版本号必须一致");
  assert.ok(pSearch.index < pApp.index, "people.html 必须在 people.js 之前加载 search-engine.js");
});

test("search-engine ranking & highlight precision: no weight cross-pollution, strict multi-token, tight initials, fuzzy matchedTerms, polyphone offsets", () => {
  const rt = loadAppConfigRuntime();
  const { catalog } = rt.exports.buildConfigSearchCatalog({
    schema: realSchema,
    values: {},
    protected_keys: [],
    protected_modules: [],
  });
  const index = engine.prepare(catalog, {
    getTitle: (it) => it.title,
    getDesc: (it) => it.desc,
    getKey: (it) => it.key,
    getGroup: (it) => it.group,
    getAliases: (it) => it.aliases,
    getPriority: (it) => it.priority,
  });

  // 1) 同义词去污染：「她记得的人」命中人物面板与 persona_memory，不得串扰出 mmr_redundancy_weight / source_surface_weights
  const personHits = engine.search(index, "她记得的人", { limit: 10 });
  assert.ok(personHits.length > 0 && personHits.slice(0, 3).some((h) => h.item.key === "persona_memory"), "「她记得的人」Top-3 应包含 persona_memory");
  assert.ok(personHits.slice(0, 3).some((h) => h.item.key === "people.panel"), "「她记得的人」Top-3 应包含返回人物面板快捷入口");
  assert.ok(
    !personHits.some((h) => h.item.key === "retrieval_advanced.mmr_redundancy_weight" || h.item.key === "retrieval_advanced.source_surface_weights"),
    "「她记得的人」不得被泛用词 weight 串扰出检索权重配置"
  );

  // 2) 多词严格过滤：含胡乱词的双词查询必须返回空
  const bogusMulti = engine.search(index, "向量 随便乱打不存在的词", { limit: 5 });
  assert.deepEqual(bogusMulti, [], "含不存在词的双词查询不得高分误命中");

  // 3) 首字母紧缩子序列收紧：「xljd」首位为向量精度，不得跨 7 字拉丝误命「查询时可保留简短理解」
  const xljdHits = engine.search(index, "xljd", { limit: 10 });
  assert.ok(xljdHits.length > 0 && xljdHits[0].item.key === "retrieval_advanced.vector_precision", "xljd 第 1 名应为向量存储精度");
  assert.ok(
    !xljdHits.some((h) => h.item.key === "memory_tools.enable_query_notes"),
    "xljd 不得跨 7 字拉丝误命 memory_tools.enable_query_notes"
  );

  // 4) 拼音模糊层：beilu 不得误命「每轮...」(meilun)；shuaidian 命中衰减且必须回填 matchedTerms
  const beiluHits = engine.search(index, "beilu", { limit: 10 });
  assert.ok(beiluHits.length > 0 && beiluHits[0].item.key === "retrieval.rerank_candidate_multiplier");
  assert.ok(
    !beiluHits.some((h) => String(h.item.title || "").includes("每轮")),
    "beilu 不得通过跨音节编辑距离误命「每轮」相关项"
  );
  const shuaidianHits = engine.search(index, "shuaidian", { limit: 5 });
  assert.ok(shuaidianHits.length > 0 && shuaidianHits.some((h) => /decay/i.test(h.item.key)));
  for (const hit of shuaidianHits) {
    assert.ok(hit.matchedTerms.length > 0, `拼音容错命中 ${hit.item.key} 必须回填 matchedTerms 以便界面高亮`);
  }
  assert.ok(shuaidianHits[0].matchedTerms.some((t) => t.includes("衰减")), "shuaidian 命中应反标中文词「衰减」");

  // 5) 多音字变体高亮偏移精确：双/三多音字长度不同时仍精准反标对应汉字
  const polyIdx = engine.prepare([
    { title: "重排读取次数测试", desc: "", key: "poly.a", group: "测试", aliases: [], priority: 0 },
    { title: "率读数测试", desc: "", key: "poly.b", group: "测试", aliases: [], priority: 0 },
  ]);
  const douqu = engine.search(polyIdx, "douqu", { limit: 2 });
  assert.equal(douqu.length, 1);
  assert.ok(douqu[0].matchedTerms.includes("读取"), `douqu 应精准反标「读取」，实际: ${JSON.stringify(douqu[0].matchedTerms)}`);
  assert.ok(!douqu[0].matchedTerms.includes("取次"), "douqu 不得因多音字长度偏移错标「取次」");

  const doushu = engine.search(polyIdx, "doushu", { limit: 2 });
  assert.equal(doushu.length, 1);
  assert.ok(doushu[0].matchedTerms.includes("读数"), `doushu 应精准反标「读数」，实际: ${JSON.stringify(doushu[0].matchedTerms)}`);

  const shuaidu = engine.search(polyIdx, "shuaidu", { limit: 2 });
  assert.equal(shuaidu.length, 1);
  assert.ok(shuaidu[0].matchedTerms.includes("率读"), `shuaidu 应支持「率」第三读音 shuai 并精准反标「率读」，实际: ${JSON.stringify(shuaidu[0].matchedTerms)}`);

  // 6) 高频口语同义词与运维快捷入口
  for (const [q, re] of [
    ["忘记", /decay|遗忘|forget/i],
    ["连库", /sqlite|performance/i],
    ["设置", /appearance|config|memory_capture/i],
    ["导出", /migrate\.export|maintenance/i],
  ]) {
    const res = engine.search(index, q, { limit: 5 });
    assert.ok(res.length > 0 && res.some((h) => re.test(h.item.key + " " + h.item.title)), `高频词「${q}」应有精准命中`);
  }
});

test("config search IME safety, 90ms debounce, Escape isolation, mousemove guard, and static index availability without schema", () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const sIdx = appSource.indexOf("/* ============================================================\r\n   视图：模块配置");
  const sAlt = appSource.indexOf("/* ============================================================\n   视图：模块配置");
  const start = sIdx >= 0 ? sIdx : sAlt;
  const eIdx = appSource.indexOf("/* ============================================================\r\n   视图：权限拓扑");
  const eAlt = appSource.indexOf("/* ============================================================\n   视图：权限拓扑");
  const end = eIdx >= 0 ? eIdx : eAlt;

  const timers = [];
  const goCalls = [];
  const docListeners = {};

  function makeEl(id) {
    const listeners = {};
    const attrs = {};
    const classes = new Set();
    return {
      id,
      hidden: false,
      value: "",
      innerHTML: "",
      textContent: "",
      offsetWidth: 800,
      dataset: {},
      classList: {
        add: (c) => classes.add(c),
        remove: (c) => classes.delete(c),
        toggle: (c, f) => (f ? classes.add(c) : classes.delete(c)),
        contains: (c) => classes.has(c),
      },
      setAttribute: (k, v) => { attrs[k] = String(v); },
      getAttribute: (k) => attrs[k],
      removeAttribute: (k) => { delete attrs[k]; },
      addEventListener: (t, fn) => { (listeners[t] = listeners[t] || []).push(fn); },
      fire: (t, ev) => (listeners[t] || []).forEach((fn) => fn(ev || {})),
      focus: () => {},
      select: () => {},
      scrollIntoView: () => {},
    };
  }

  let modalNode = null;
  const inputNode = makeEl("configSearchInput");
  const bodyNode = makeEl("configSearchBody");
  const countNode = makeEl("configSearchCount");
  const clearNode = makeEl("configSearchClear");
  const closeNode = makeEl("configSearchClose");
  let rowNodes = [];

  const views = {
    overview: { id: "overview", title: "总览", navLabel: "总览", hint: "记忆库整体状态" },
    acl: { id: "acl", title: "权限拓扑", navLabel: "权限拓扑", hint: "窗口授权矩阵" },
    performance: { id: "performance", title: "性能调优", navLabel: "性能调优", hint: "5 档性能策略" },
    migrate: { id: "migrate", title: "维护与迁移", navLabel: "维护与迁移", hint: "数据库体检瘦身" },
  };
  const state = { view: "overview", group: "overview", theme: "dark", mode: "cinema", configSchema: null, configModule: "appearance" };

  const sandbox = {
    Date,
    window: {
      MemorySearchEngine: engine,
      setTimeout: (fn, ms) => { timers.push({ fn, ms, cleared: false }); return timers.length; },
      clearTimeout: (id) => { if (id > 0 && timers[id - 1]) timers[id - 1].cleared = true; },
      matchMedia: () => ({ matches: false }),
    },
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: {
      activeElement: null,
      contains: () => true,
      addEventListener: (t, fn) => { (docListeners[t] = docListeners[t] || []).push(fn); },
      createElement: () => {
        modalNode = makeEl("configSearchModal");
        return modalNode;
      },
      body: { appendChild: () => {} },
    },
    requestAnimationFrame: (fn) => fn(),
    prefersReducedMotion: () => false,
    state,
    NAV: [
      { id: "overview", label: "总览", icon: "gauge", views: ["overview"] },
      { id: "import", label: "导入", icon: "download", views: ["migrate"] },
      { id: "settings", label: "设置", icon: "sliders", views: ["config", "performance", "acl"] },
    ],
    VIEWS: views,
    defineView: (id, cfg) => { views[id] = Object.assign({ id }, cfg); },
    $: (sel) => {
      if (sel === "#configSearchModal") return modalNode;
      if (sel === "#configSearchInput") return inputNode;
      if (sel === "#configSearchBody") return bodyNode;
      if (sel === "#configSearchCount") return countNode;
      if (sel === "#configSearchClear") return clearNode;
      if (sel === "#configSearchClose") return closeNode;
      return null;
    },
    $$: (sel) => (sel === "[data-search-hit]" ? rowNodes : []),
    esc: engine.escapeHtml,
    compact: (v, f) => String(v ?? "").trim() || (f === undefined ? "" : f),
    clip: (v) => String(v ?? ""),
    fmtInt: (v) => String(v),
    icon: () => "",
    card: () => "",
    emptyState: () => "",
    apiGet: async () => new Promise(() => {}), // 故意永不返回，模拟 /config/schema 加载中
    apiPost: async () => ({}),
    withBusy: async (_t, fn) => fn(),
    toast: () => {},
    invalidatePool: () => {},
    syncPalette: () => {},
    go: async (view, opts) => { goCalls.push({ view, opts }); state.view = view; },
  };

  vm.runInNewContext(
    appSource.slice(start, end) + "\nthis.__api = { openConfigSearch, closeConfigSearch, configSearchState, runConfigSearchQuery, initConfigSearch };",
    sandbox
  );

  // 1) /config/schema 尚未返回时（state.configSchema === null），静态快捷入口与面板视图依然完全可搜！
  sandbox.__api.openConfigSearch();
  assert.equal(sandbox.__api.configSearchState.open, true);
  assert.ok(bodyNode.innerHTML.includes("快捷入口与面板视图已可直接搜索"), "加载中应显示非阻塞提示");
  const staticHits = sandbox.__api.runConfigSearchQuery("性能调优");
  assert.ok(staticHits.length > 0 && staticHits[0].item.viewId === "performance", "schema 加载中应可搜出性能调优");
  const staticViewHits = sandbox.__api.runConfigSearchQuery("权限拓扑");
  assert.ok(staticViewHits.length > 0 && staticViewHits.some((h) => h.item.viewId === "acl"), "schema 加载中应可搜出静态视图");

  // 2) IME 组词保护：compositionstart 后 input/Enter/Escape 全部被安全放行给输入法，不误触发搜索/跳转/关闭
  inputNode.fire("compositionstart");
  inputNode.value = "xing'neng";
  inputNode.fire("input", { isComposing: true });
  assert.equal(timers.filter((t) => t.ms === 90).length, 0, "IME 组词期间不得触发防抖搜索");

  let enterPrevented = false;
  inputNode.fire("keydown", { key: "Enter", isComposing: true, keyCode: 229, preventDefault: () => { enterPrevented = true; } });
  assert.equal(enterPrevented, false, "IME 上屏 Enter 不得被搜索弹窗劫持");
  assert.equal(sandbox.__api.configSearchState.open, true);
  assert.equal(goCalls.length, 0);

  let escPrevented = false;
  inputNode.fire("keydown", { key: "Escape", isComposing: true, keyCode: 229, preventDefault: () => { escPrevented = true; } });
  assert.equal(escPrevented, false, "IME 取消候选 Escape 不得关闭搜索弹窗");
  assert.equal(sandbox.__api.configSearchState.open, true);

  // compositionend 后立即刷新结果
  inputNode.value = "性能调优";
  inputNode.fire("compositionend");
  assert.ok(sandbox.__api.configSearchState.hits.length >= 2, "compositionend 后应立即刷新搜索结果");

  // 3) 90ms 防抖与按键前 flush
  inputNode.value = "瘦身";
  inputNode.fire("input", { isComposing: false });
  assert.ok(timers.some((t) => t.ms === 90 && !t.cleared), "普通输入应走 90ms 防抖");
  // 未满 90ms 直接按 ArrowDown -> 必须先 flush 最新查询再移动选中项
  rowNodes = [makeEl("opt0"), makeEl("opt1")];
  let arrowStopped = false;
  inputNode.fire("keydown", {
    key: "ArrowDown",
    preventDefault: () => {},
    stopPropagation: () => { arrowStopped = true; },
  });
  assert.equal(arrowStopped, true, "ArrowDown 应阻止冒泡避免 cinema 模式劫持");
  assert.equal(sandbox.__api.configSearchState.hits[0].item.key, "maintenance.db_optimize", "按键前必须先 flush 待渲染的查询");

  // 4) mousemove 无坐标位移 / 键盘冷却期不得抢回焦点
  const prevIdx = sandbox.__api.configSearchState.selectedIndex;
  const fakeRow0 = { dataset: { searchHit: "0" } };
  modalNode.fire("mousemove", { clientX: 200, clientY: 200, target: { closest: () => fakeRow0 } });
  assert.equal(sandbox.__api.configSearchState.selectedIndex, prevIdx, "键盘导航后 180ms 冷却期内 mousemove 不得抢夺选区");
  // 冷却期过后，静止坐标也不抢；移动坐标才切选
  sandbox.__api.configSearchState.lastKeyboardNavAt = Date.now() - 300;
  modalNode.fire("mousemove", { clientX: 200, clientY: 200, target: { closest: () => fakeRow0 } });
  assert.equal(sandbox.__api.configSearchState.selectedIndex, prevIdx, "鼠标坐标未变化时不得抢夺选区");
  modalNode.fire("mousemove", { clientX: 215, clientY: 220, target: { closest: () => fakeRow0 } });
  assert.equal(sandbox.__api.configSearchState.selectedIndex, 0, "鼠标真实移动后应正常切选");

  // 5) Home/End 在输入框有内容时不劫持光标
  let homePrevented = false;
  inputNode.fire("keydown", { key: "Home", preventDefault: () => { homePrevented = true; } });
  assert.equal(homePrevented, false, "输入框非空时 Home 应保留给文本光标移动");

  // 6) Escape 关闭弹窗时必须 stopPropagation + stopImmediatePropagation，防止穿透双关抽屉/灯箱
  let escStopped = false;
  let escImmStopped = false;
  inputNode.fire("keydown", {
    key: "Escape",
    preventDefault: () => {},
    stopPropagation: () => { escStopped = true; },
    stopImmediatePropagation: () => { escImmStopped = true; },
  });
  assert.equal(sandbox.__api.configSearchState.open, false);
  assert.equal(escStopped, true);
  assert.equal(escImmStopped, true);
});

test("19 performance tuning params jump directly to performance view and auto-expand #perfAdvancedDetails", async () => {
  const rt = loadAppConfigRuntime();
  const data = { schema: realSchema, values: {}, protected_keys: [], protected_modules: [] };
  const { catalog } = rt.exports.buildConfigSearchCatalog(data);
  const perfKeys = Object.keys(rt.exports.PERFORMANCE_TUNING_PARAM_ALIASES);
  assert.equal(perfKeys.length, 19);

  for (const key of perfKeys) {
    const entry = catalog.find((it) => it.kind === "field" && it.key === key);
    assert.ok(entry, `catalog 应包含性能调优参数 ${key}`);
    assert.equal(entry.perfParamKey, key, `${key} 必须标记 perfParamKey`);
    rt.goCalls.length = 0;
    rt.state.pendingViewFocus = null;
    await rt.exports.activateConfigSearchHit({ item: entry });
    assert.equal(rt.goCalls.length, 1);
    assert.equal(rt.goCalls[0].view, "performance", `点击性能参数 ${key} 应直达 performance 视图`);
    assert.equal(rt.state.pendingViewFocus.viewId, "performance");
    assert.equal(rt.state.pendingViewFocus.target, "param:" + key);
  }

  // 验证 performance 视图 mount / applyPendingPerformanceFocus 自动展开 #perfAdvancedDetails 并高亮聚焦目标参数
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const perfStart = appSource.indexOf("/* ============================================================\r\n   视图：性能调优");
  const perfAlt = appSource.indexOf("/* ============================================================\n   视图：性能调优");
  const pStart = perfStart >= 0 ? perfStart : perfAlt;
  const bootStart = appSource.indexOf("/* ============================================================\r\n   启动");
  const bootAlt = appSource.indexOf("/* ============================================================\n   启动");
  const pEnd = bootStart >= 0 ? bootStart : bootAlt;

  const timers = [];
  const advDetails = { open: false, addEventListener: () => {}, __cancelSmoothAnim: () => {} };
  const paramClasses = new Set();
  let scrolled = null;
  let inputFocused = false;
  const paramEl = {
    offsetWidth: 400,
    scrollIntoView: (opts) => { scrolled = opts; },
    classList: {
      add: (c) => paramClasses.add(c),
      remove: (c) => paramClasses.delete(c),
    },
    querySelector: () => ({ focus: () => { inputFocused = true; } }),
  };
  const perfViews = {};
  const perfState = {
    view: "performance",
    pendingViewFocus: { viewId: "performance", target: "param:retrieval_advanced.vector_precision" },
    configSchema: null,
  };
  vm.runInNewContext(appSource.slice(pStart, pEnd), {
    window: {
      setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
      clearTimeout: () => {},
    },
    state: perfState,
    defineView: (id, cfg) => { perfViews[id] = cfg; },
    $: (sel) => {
      if (sel === "#perfAdvancedDetails") return advDetails;
      if (sel.includes("retrieval_advanced.vector_precision")) return paramEl;
      return null;
    },
    $$: () => [],
    esc: engine.escapeHtml,
    compact: (v, f) => String(v ?? "").trim() || (f === undefined ? "" : f),
    num: (v) => String(v),
    int: (v) => Math.round(Number(v) || 0),
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    fmtBytes: (b) => `${b} B`,
    icon: () => "",
    card: (_t, _s, b) => b,
    apiGet: async () => ({}),
    apiPost: async () => ({}),
    withBusy: async (_t, fn) => fn(),
    toast: () => {},
    invalidatePool: () => {},
    bindSmoothDetails: () => {},
    prefersReducedMotion: () => false,
    requestAnimationFrame: (fn) => fn(),
    go: async () => {},
  });

  perfViews.performance.mount({}, { profile: "balanced", override_count: 0, overrides: {}, params: [] });
  assert.equal(advDetails.open, true, "param:* 跳转必须自动展开 #perfAdvancedDetails");
  assert.ok(scrolled && scrolled.block === "center", "必须平滑居中滚动至目标参数");
  assert.equal(paramClasses.has("is-search-hit"), true, "目标性能参数必须施加脉冲高亮");
  assert.equal(inputFocused, true, "必须自动聚焦参数控件");
  assert.equal(timers[0].ms, 2200);
  timers[0].fn();
  assert.equal(paramClasses.has("is-search-hit"), false, "2.2s 后应清除高亮类");
});

test("people.js: IME guard, local pinyin person search, Ctrl+K config search modal, deep-link URLs, and Escape isolation from drawer", async () => {
  const peopleSource = fs.readFileSync(path.join(PANEL_DIR, "people.js"), "utf8");
  const nodes = {};
  const docListeners = {};
  const apiGetCalls = [];
  const assignedHrefs = [];

  function makeNode(id) {
    const attrs = {};
    const listeners = {};
    const classes = new Set();
    return {
      id,
      hidden: id === "drawer" || id === "scrim",
      open: false,
      value: "",
      innerHTML: "",
      textContent: "",
      offsetWidth: 640,
      dataset: {},
      attrs,
      classList: {
        add: (c) => classes.add(c),
        remove: (c) => classes.delete(c),
        toggle: (c, f) => (f ? classes.add(c) : classes.delete(c)),
        contains: (c) => classes.has(c),
      },
      setAttribute: (k, v) => { attrs[k] = String(v); },
      getAttribute: (k) => attrs[k],
      removeAttribute: (k) => { delete attrs[k]; },
      addEventListener: (t, fn) => { (listeners[t] = listeners[t] || []).push(fn); },
      fire: (t, ev) => (listeners[t] || []).forEach((fn) => fn(ev || {})),
      querySelectorAll: () => [],
      focus: () => {},
      select: () => {},
      scrollIntoView: () => {},
    };
  }

  const samplePeople = [
    { user_id: "u1", display_name: "小王", address: "阿哲", relation_label: "恋人", weight: 90, band: "imprint", band_label: "刻骨的人", memory_count: 5, imprint_count: 1, top: [{ content: "一起看过海" }] },
    { user_id: "u2", display_name: "陈思远", address: "老陈", relation_label: "同事", weight: 40, band: "acquaintance", band_label: "熟人", memory_count: 2, imprint_count: 0, top: [] },
  ];

  const bridge = {
    onContext: () => () => {},
    apiGet: async (endpoint, query) => {
      apiGetCalls.push({ endpoint, query });
      if (endpoint === "page/people") return { success: true, data: { items: samplePeople, bots: [], total: 2 } };
      if (endpoint === "page/config/schema") return { success: true, data: { schema: realSchema, values: {} } };
      if (endpoint === "page/ui-preferences") return { success: true, data: { palette: "yuebai", dark_mode: false, dark_mode_saved: true } };
      if (endpoint === "page/maintenance/summary_status") return { success: true, data: { status: null } };
      return { success: true, data: {} };
    },
    apiPost: async () => ({ success: true, data: {} }),
  };

  let createdModal = null;
  const ctx = vm.createContext({
    Date,
    location: {
      search: "?theme=light&asset_token=tok123",
      origin: "null",
      assign: (href) => assignedHrefs.push(href),
    },
    URLSearchParams,
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (fn) => fn(),
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: {
      documentElement: { dataset: { theme: "light" } },
      activeElement: null,
      contains: () => true,
      getElementById: (id) => {
        if (id === "peopleConfigSearchModal") return createdModal;
        return nodes[id] || (nodes[id] = makeNode(id));
      },
      querySelector: () => null,
      querySelectorAll: () => [],
      createElement: () => {
        createdModal = makeNode("peopleConfigSearchModal");
        return createdModal;
      },
      body: { appendChild: () => {} },
      addEventListener: (t, fn) => { (docListeners[t] = docListeners[t] || []).push(fn); },
    },
    window: {
      AstrBotPluginPage: bridge,
      MemorySearchEngine: engine,
      matchMedia: () => ({ matches: false }),
      addEventListener: () => {},
    },
  });

  vm.runInContext(
    peopleSource + "\nthis.__test = { state, configSearch, resolvePeopleConfigHitHref, consoleTargetHref, openPeopleConfigSearch, closePeopleConfigSearch };",
    ctx
  );
  await new Promise((r) => setTimeout(r, 40));

  // 1) IME 组词时输入拼音不触发人物搜索请求
  const beforeSearchApi = apiGetCalls.filter((c) => c.endpoint === "page/people").length;
  nodes.search.fire("compositionstart");
  nodes.search.value = "xiao";
  nodes.search.fire("input", { isComposing: true });
  await new Promise((r) => setTimeout(r, 120));
  assert.equal(apiGetCalls.filter((c) => c.endpoint === "page/people").length, beforeSearchApi, "IME 组词期间不得向 /people 发请求");

  // 2) compositionend 后本地拼音秒搜：「azhe」「xw」命中「小王（阿哲）」，零额外后端请求
  nodes.search.value = "azhe";
  nodes.search.fire("compositionend");
  await new Promise((r) => setTimeout(r, 120));
  assert.deepEqual(ctx.__test.state.items.map((x) => x.user_id), ["u1"], "拼音 azhe 应命中称呼「阿哲」");
  assert.equal(apiGetCalls.filter((c) => c.endpoint === "page/people").length, beforeSearchApi, "全量已缓存时应本地拼音秒搜，不发多余请求");

  nodes.search.value = "csy";
  nodes.search.fire("input", { isComposing: false });
  await new Promise((r) => setTimeout(r, 120));
  assert.deepEqual(ctx.__test.state.items.map((x) => x.user_id), ["u2"], "拼音首字母 csy 应命中「陈思远」");

  // 3) Ctrl+K 在 people.html 拉起全局配置搜索弹窗，且 Escape 不穿透关闭下方人物抽屉
  nodes.drawer.hidden = false;
  (docListeners.keydown || []).forEach((fn) =>
    fn({ key: "k", ctrlKey: true, preventDefault: () => {}, stopPropagation: () => {} })
  );
  await new Promise((r) => setTimeout(r, 30));
  assert.equal(ctx.__test.configSearch.open, true, "Ctrl+K 应在 people.html 打开全局配置搜索弹窗");
  assert.ok(apiGetCalls.some((c) => c.endpoint === "page/config/schema"), "首次打开弹窗应懒加载 /config/schema");

  // 按 Escape 仅关闭配置搜索弹窗，人物抽屉保持打开
  let escStopped = false;
  (docListeners.keydown || []).forEach((fn) =>
    fn({
      key: "Escape",
      preventDefault: () => {},
      stopPropagation: () => { escStopped = true; },
      stopImmediatePropagation: () => {},
    })
  );
  assert.equal(ctx.__test.configSearch.open, false);
  assert.equal(escStopped, true);
  assert.equal(nodes.drawer.hidden, false, "按 Esc 关闭搜索弹窗时不得连带关闭人物详情抽屉");

  // 4) 校验直达 legacy.html 深链 URL（保留 theme 与 asset_token，并区分性能调优参数与普通配置项）
  const perfHref = ctx.__test.resolvePeopleConfigHitHref({
    kind: "field",
    moduleId: "retrieval_advanced",
    fieldKey: "vector_precision",
    perfParamKey: "retrieval_advanced.vector_precision",
  });
  assert.equal(
    perfHref,
    "./legacy.html?theme=light&asset_token=tok123&view=performance&focus=param%3Aretrieval_advanced.vector_precision"
  );
  const cfgHref = ctx.__test.resolvePeopleConfigHitHref({
    kind: "field",
    moduleId: "memory_humanization",
    fieldKey: "vivid_full_days",
    perfParamKey: "",
  });
  assert.equal(
    cfgHref,
    "./legacy.html?theme=light&asset_token=tok123&view=config&module=memory_humanization&field=vivid_full_days"
  );
});

test("app.js shell: cinema keyboard isolation, globalSearch IME guard, deep-link boot parsing, and clean peopleHref back-link", async () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const docListeners = {};
  const nodeMap = {};
  let drawerClosed = 0;
  let terminalFocusCount = 0;
  let prevColClicked = 0;
  let nextRecClicked = 0;
  const goCalls = [];

  function makeShellEl(id) {
    const listeners = {};
    return {
      id,
      value: "",
      hidden: true,
      inert: false,
      textContent: "",
      innerHTML: "",
      classList: { contains: () => false, add: () => {}, remove: () => {}, toggle: () => {} },
      setAttribute: () => {},
      addEventListener: (t, fn) => { (listeners[t] = listeners[t] || []).push(fn); },
      fire: (t, ev) => (listeners[t] || []).forEach((fn) => fn(ev || {})),
      focus: () => { if (id === "terminalSearch") terminalFocusCount += 1; },
      click: () => {
        if (id === "prevCol") prevColClicked += 1;
        if (id === "nextRec") nextRecClicked += 1;
      },
      insertBefore: () => {},
      appendChild: () => {},
    };
  }

  ["themeToggle", "drawer", "drawerClose", "scrim", "refreshBtn", "modeToggle", "globalSearch", "railNav", "terminalSearch", "prevCol", "nextRec"].forEach((id) => {
    nodeMap[id] = makeShellEl(id);
  });

  const ctx = vm.createContext({
    location: { search: "?theme=dark&asset_token=tok9&view=performance&focus=param%3Aretrieval_advanced.vector_precision" },
    URLSearchParams,
    CustomEvent: function CustomEvent(type, init) { this.type = type; this.detail = init && init.detail; },
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (fn) => fn(),
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: {
      documentElement: { dataset: { theme: "dark" } },
      readyState: "loading",
      activeElement: null,
      contains: () => true,
      body: { appendChild: () => {} },
      createElement: () => makeShellEl("created"),
      addEventListener: (t, fn) => { (docListeners[t] = docListeners[t] || []).push(fn); },
      querySelector: (sel) => {
        if (sel === "#themeToggle") return nodeMap.themeToggle;
        if (sel === "#drawer") return nodeMap.drawer;
        if (sel === "#drawerClose") return nodeMap.drawerClose;
        if (sel === "#scrim") return nodeMap.scrim;
        if (sel === "#refreshBtn") return nodeMap.refreshBtn;
        if (sel === "#modeToggle") return nodeMap.modeToggle;
        if (sel === "#globalSearch") return nodeMap.globalSearch;
        if (sel === "#railNav") return nodeMap.railNav;
        if (sel === "#terminalSearch") return nodeMap.terminalSearch;
        if (sel === "[data-terminal-column-prev]") return nodeMap.prevCol;
        if (sel === "[data-terminal-next]") return nodeMap.nextRec;
        return null;
      },
      querySelectorAll: () => [],
    },
    window: {
      MemorySearchEngine: engine,
      addEventListener: () => {},
      dispatchEvent: () => {},
      setTimeout,
      clearTimeout,
      matchMedia: () => ({ matches: false }),
    },
  });

  vm.runInContext(appSource, ctx);
  vm.runInContext(
    `closeDrawer = () => { __drawerClosed(); };
     go = async (v, o) => { __go(v, o); };
     bindShell();`,
    Object.assign(ctx, {
      __drawerClosed: () => { drawerClosed += 1; },
      __go: (v, o) => goCalls.push({ v, o }),
    })
  );

  // 1) deep-link URL 解析 & peopleHref 返回链接剥离瞬态深链参数但保留 theme/asset_token
  const parsed = vm.runInContext("parseDeepLinkParams()", ctx);
  assert.equal(parsed.view, "performance");
  assert.equal(parsed.focus, "param:retrieval_advanced.vector_precision");
  const backHref = vm.runInContext("peopleHref()", ctx);
  assert.equal(backHref, "./people.html?theme=dark&asset_token=tok9", "返回人物页链接应剥离 view/focus 等瞬态深链参数");

  // 2) #globalSearch IME 保护：isComposing Enter 以及 compositionend 后 80ms 宽限窗内 Enter 均不触发跳转
  nodeMap.globalSearch.value = "向量";
  nodeMap.globalSearch.fire("compositionstart");
  nodeMap.globalSearch.fire("keydown", { key: "Enter", isComposing: true, keyCode: 229 });
  assert.equal(goCalls.length, 0, "globalSearch IME 组词回车不得误跳转");
  nodeMap.globalSearch.fire("compositionend");
  nodeMap.globalSearch.fire("keydown", { key: "Enter", isComposing: false });
  assert.equal(goCalls.length, 0, "Safari compositionend 后 80ms 宽限窗内 Enter 不得误跳转");
  await new Promise((r) => setTimeout(r, 95));
  nodeMap.globalSearch.fire("keydown", { key: "Enter", isComposing: false });
  assert.equal(goCalls.length, 1);
  assert.equal(goCalls[0].v, "inspect");

  // 3) cinema + overview 下，当 configSearchState.open === true 或焦点在可编辑输入框时，不劫持 / 和方向键，也不双关抽屉
  vm.runInContext('state.mode = "cinema"; state.view = "overview"; configSearchState.open = true;', ctx);
  const keyListeners = docListeners.keydown || [];
  // 模拟在配置搜索打开时按键（bindShell 的监听器是最后一个注册的 keydown）
  const shellKeydown = keyListeners[keyListeners.length - 1];
  shellKeydown({ key: "/", target: { tagName: "INPUT" }, preventDefault: () => {} });
  shellKeydown({ key: "ArrowLeft", target: { tagName: "INPUT" }, preventDefault: () => {} });
  shellKeydown({ key: "ArrowDown", target: { tagName: "INPUT" }, preventDefault: () => {} });
  shellKeydown({ key: "Escape", target: { tagName: "INPUT" }, preventDefault: () => {} });
  assert.equal(terminalFocusCount, 0, "配置搜索打开时 cinema 不得抢走 /");
  assert.equal(prevColClicked, 0, "配置搜索打开时 cinema 不得抢走 ArrowLeft");
  assert.equal(nextRecClicked, 0, "配置搜索打开时 cinema 不得抢走 ArrowDown");
  assert.equal(drawerClosed, 0, "配置搜索打开时 Esc 不得触发底层 closeDrawer");

  // 关闭配置搜索，但焦点在可编辑输入框时，cinema 同样不劫持 / 与方向键
  vm.runInContext("configSearchState.open = false;", ctx);
  shellKeydown({ key: "/", target: { tagName: "INPUT" }, preventDefault: () => {} });
  shellKeydown({ key: "ArrowLeft", target: { tagName: "TEXTAREA" }, preventDefault: () => {} });
  assert.equal(terminalFocusCount, 0, "输入框内按 / 不得被 cinema 劫持");
  assert.equal(prevColClicked, 0, "输入框内按 ArrowLeft 不得被 cinema 劫持");

  // 焦点不在输入框且搜索框关闭时，cinema 快捷键正常工作
  shellKeydown({ key: "/", target: { tagName: "BODY" }, preventDefault: () => {} });
  shellKeydown({ key: "ArrowLeft", target: { tagName: "BODY" }, preventDefault: () => {} });
  assert.equal(terminalFocusCount, 1);
  assert.equal(prevColClicked, 1);
});

test("permanent coverage gate: 100% of sidebar NAV views & major sections are searchable by Chinese title and pinyin initials in BOTH legacy.html and people.html", async () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const peopleSource = fs.readFileSync(path.join(PANEL_DIR, "people.js"), "utf8");
  const legacyHtml = fs.readFileSync(LEGACY_HTML_PATH, "utf8");

  function makeDummyNode(id) {
    return {
      id,
      hidden: id === "drawer" || id === "scrim",
      open: false,
      value: "",
      innerHTML: "",
      textContent: "",
      dataset: {},
      classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
      setAttribute() {},
      getAttribute() { return ""; },
      removeAttribute() {},
      addEventListener() {},
      querySelectorAll() { return []; },
      focus() {},
      select() {},
      insertBefore() {},
      appendChild() {},
    };
  }

  // 1) 启动完整 app.js 上下文（legacy.html）
  const appCtx = vm.createContext({
    Date,
    URLSearchParams,
    CustomEvent: function CustomEvent(type, init) { this.type = type; this.detail = init && init.detail; },
    location: { search: "", hash: "" },
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (fn) => fn(),
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: {
      documentElement: { dataset: { theme: "dark" } },
      readyState: "loading",
      activeElement: null,
      contains: () => true,
      body: { appendChild: () => {} },
      createElement: () => makeDummyNode("created"),
      addEventListener: () => {},
      querySelector: () => null,
      querySelectorAll: () => [],
    },
    window: {
      MemorySearchEngine: engine,
      addEventListener: () => {},
      dispatchEvent: () => {},
      setTimeout,
      clearTimeout,
      matchMedia: () => ({ matches: false }),
    },
  });
  vm.runInContext(appSource, appCtx);

  // 2) 启动完整 people.js 上下文（people.html，挂接即时 mock bridge 避免轮询等待）
  const peopleNodes = {};
  const mockBridge = {
    onContext: () => () => {},
    apiGet: async (endpoint) => {
      if (endpoint === "page/people") return { success: true, data: { items: [], bots: [], total: 0 } };
      if (endpoint === "page/config/schema") return { success: true, data: { schema: realSchema, values: {} } };
      if (endpoint === "page/ui-preferences") return { success: true, data: { palette: "yuebai", dark_mode: true, dark_mode_saved: true } };
      if (endpoint === "page/maintenance/summary_status") return { success: true, data: { status: null } };
      return { success: true, data: {} };
    },
    apiPost: async () => ({ success: true, data: {} }),
  };
  const peopleCtx = vm.createContext({
    Date,
    URLSearchParams,
    location: { search: "?theme=dark&asset_token=tok_gate", origin: "null", assign: () => {} },
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (fn) => fn(),
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: {
      documentElement: { dataset: { theme: "dark" } },
      activeElement: null,
      contains: () => true,
      getElementById: (id) => peopleNodes[id] || (peopleNodes[id] = makeDummyNode(id)),
      querySelector: () => null,
      querySelectorAll: () => [],
      createElement: () => makeDummyNode("modal"),
      body: { appendChild: () => {} },
      addEventListener: () => {},
    },
    window: {
      AstrBotPluginPage: mockBridge,
      MemorySearchEngine: engine,
      matchMedia: () => ({ matches: false }),
      addEventListener: () => {},
    },
  });
  vm.runInContext(
    peopleSource + "\nthis.__gate = { runPeopleConfigSearch, configSearch, resolvePeopleConfigHitHref };",
    peopleCtx
  );
  await new Promise((r) => setTimeout(r, 20));

  // 3) 动态提取 legacy.html 与 app.js 中全部非隐藏侧栏视图（NAV + defineView + 静态 data-v/data-view）
  const navViews = vm.runInContext(
    "NAV.flatMap(g => (g.views || []).map(v => ({ id: v, title: (VIEWS[v] && (VIEWS[v].title || VIEWS[v].navLabel)) || v, hidden: Boolean(VIEWS[v] && VIEWS[v].hidden) })))",
    appCtx
  );
  const domNavIds = Array.from(
    legacyHtml.matchAll(/\bdata-(?:view|v)="([a-z0-9_-]+)"/gi),
    (m) => m[1]
  );
  const allViewMap = new Map();
  for (const v of navViews) {
    if (!v.hidden) allViewMap.set(v.id, v.title);
  }
  for (const id of domNavIds) {
    if (!allViewMap.has(id)) {
      const vw = vm.runInContext(`VIEWS[${JSON.stringify(id)}]`, appCtx);
      if (!vw || !vw.hidden) allViewMap.set(id, (vw && (vw.title || vw.navLabel)) || id);
    }
  }
  assert.ok(allViewMap.size >= 17, `应至少提取到 17 个侧栏视图，实际: ${allViewMap.size}`);
  assert.ok(allViewMap.has("config"), "模块配置视图 config 必须纳入全量视图覆盖守卫");

  // 4) 在「schema 未载入（静态模式）」与「完整 schema 载入」两种状态下，校验 100% 侧栏视图在两端均可用中文名与拼音首字母搜到
  const phases = [
    { label: "static-only", schemaData: null },
    { label: "full-schema", schemaData: { schema: realSchema, values: {}, protected_keys: [], protected_modules: [] } },
  ];

  for (const phase of phases) {
    vm.runInContext("state.configSchema = __s;", Object.assign(appCtx, { __s: phase.schemaData }));
    peopleCtx.__gate.configSearch.schema = phase.schemaData;

    for (const [viewId, title] of allViewMap.entries()) {
      const appTitleHits = vm.runInContext(`runConfigSearchQuery(${JSON.stringify(title)})`, appCtx);
      const pplTitleHits = peopleCtx.__gate.runPeopleConfigSearch(title);
      assert.ok(
        appTitleHits.slice(0, 3).some((h) => h.item.viewId === viewId),
        `[${phase.label}] legacy.html 搜索视图中文名「${title}」Top-3 必须命中 ${viewId}`
      );
      assert.ok(
        pplTitleHits.slice(0, 3).some((h) => h.item.viewId === viewId),
        `[${phase.label}] people.html 搜索视图中文名「${title}」Top-3 必须命中 ${viewId}`
      );

      // 提取中文片段计算拼音首字母（如「Bot 日程与相册」->「日程与相册」-> rcyxc）
      const cjkOnly = String(title).replace(/[^\u4e00-\u9fff]/g, "");
      if (cjkOnly.length >= 2) {
        const py = engine.toPinyin(cjkOnly);
        const initials = (py.initialsList && py.initialsList[0]) || py.initials;
        assert.ok(initials.length >= 2, `视图「${title}」应可生成有效拼音首字母`);
        const appPyHits = vm.runInContext(`runConfigSearchQuery(${JSON.stringify(initials)})`, appCtx);
        const pplPyHits = peopleCtx.__gate.runPeopleConfigSearch(initials);
        assert.ok(
          appPyHits.slice(0, 5).some((h) => h.item.viewId === viewId),
          `[${phase.label}] legacy.html 搜索拼音首字母「${initials}」(视图 ${title}) Top-5 必须命中 ${viewId}`
        );
        assert.ok(
          pplPyHits.slice(0, 5).some((h) => h.item.viewId === viewId),
          `[${phase.label}] people.html 搜索拼音首字母「${initials}」(视图 ${title}) Top-5 必须命中 ${viewId}`
        );
      }

      // 校验 people.html 深链跳转 URL 同时携带 view=<id> 与 #<id> 且保留 theme/asset_token
      const viewHref = peopleCtx.__gate.resolvePeopleConfigHitHref({ kind: "view", viewId });
      assert.equal(
        viewHref,
        `./legacy.html?theme=dark&asset_token=tok_gate&view=${encodeURIComponent(viewId)}#${encodeURIComponent(viewId)}`,
        `people.html 跳转到视图 ${viewId} 的深链格式应规范`
      );
    }
  }

  // 5) 核心功能区与高频简称/拼音覆盖守卫（两端 Top-3 必须命中）
  const sectionCases = [
    ["总览", /^(overview)$/],
    ["zl", /^(overview)$/],
    ["记忆库", /^(navigate|inspect|core)$/],
    ["jyk", /^(navigate|inspect|core)$/],
    ["记忆显微镜", /^(microscope)$/],
    ["jyxwj", /^(microscope)$/],
    ["互动协同", /^(synergy)$/],
    ["hdxt", /^(synergy)$/],
    ["联动状态", /^(companion)$/],
    ["ldzt", /^(companion)$/],
    ["导入", /^(chatimport|migrate)$/],
    ["模块配置", /^(config)$/],
    ["mkpz", /^(config)$/],
    ["性能调优", /^(performance)$/],
    ["xnty", /^(performance)$/],
    ["权限拓扑", /^(acl)$/],
    ["qxtp", /^(acl)$/],
    ["她记得的人", /^(people\.panel|persona_memory)$/],
    ["tjddr", /^(people\.panel|persona_memory)$/],
    ["一键瘦身", /^(migrate|maintenance\.db_optimize)$/],
    ["yjss", /^(migrate|maintenance\.db_optimize)$/],
    ["核心记忆", /^(core|core_memory)$/],
    ["hxjy", /^(core|core_memory)$/],
    ["排队处理", /^(queue)$/],
    ["总结队列", /^(queue)$/],
    ["zjdl", /^(queue)$/],
  ];
  for (const [query, re] of sectionCases) {
    const aHits = vm.runInContext(`runConfigSearchQuery(${JSON.stringify(query)})`, appCtx);
    const pHits = peopleCtx.__gate.runPeopleConfigSearch(query);
    assert.ok(
      aHits.slice(0, 3).some((h) => re.test(h.item.viewId || h.item.key)),
      `legacy.html 搜索「${query}」Top-3 应匹配 ${re}`
    );
    assert.ok(
      pHits.slice(0, 3).some((h) => re.test(h.item.viewId || h.item.key)),
      `people.html 搜索「${query}」Top-3 应匹配 ${re}`
    );
  }
});

test("permanent registry gate: registerPanelSearchEntries surfaces new views (记忆星图/atlas) in BOTH pages, app.js auto-harvests unregistered NAV views, and hash+query deep-links work", async () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const peopleSource = fs.readFileSync(path.join(PANEL_DIR, "people.js"), "utf8");
  const engineSource = fs.readFileSync(ENGINE_PATH, "utf8");

  function makeDummyNode(id) {
    return {
      id,
      hidden: id === "drawer" || id === "scrim",
      open: false,
      value: "",
      innerHTML: "",
      textContent: "",
      dataset: {},
      classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
      setAttribute() {},
      getAttribute() { return ""; },
      removeAttribute() {},
      addEventListener() {},
      querySelectorAll() { return []; },
      focus() {},
      select() {},
      insertBefore() {},
      appendChild() {},
    };
  }

  const appLoc = { search: "", hash: "#atlas" };
  const appCtx = vm.createContext({
    Date,
    URLSearchParams,
    CustomEvent: function CustomEvent(type, init) { this.type = type; this.detail = init && init.detail; },
    location: appLoc,
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (fn) => fn(),
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: {
      documentElement: { dataset: { theme: "dark" } },
      readyState: "loading",
      activeElement: null,
      contains: () => true,
      body: { appendChild: () => {} },
      createElement: () => makeDummyNode("created"),
      addEventListener: () => {},
      querySelector: () => null,
      querySelectorAll: () => [],
    },
    window: {
      MemorySearchEngine: engine,
      addEventListener: () => {},
      dispatchEvent: () => {},
      setTimeout,
      clearTimeout,
      matchMedia: () => ({ matches: false }),
    },
  });
  vm.runInContext(appSource, appCtx);

  const peopleNodes = {};
  const mockBridge = {
    onContext: () => () => {},
    apiGet: async (endpoint) => {
      if (endpoint === "page/people") return { success: true, data: { items: [], bots: [], total: 0 } };
      if (endpoint === "page/config/schema") return { success: true, data: { schema: realSchema, values: {} } };
      return { success: true, data: {} };
    },
    apiPost: async () => ({ success: true, data: {} }),
  };
  const peopleCtx = vm.createContext({
    Date,
    URLSearchParams,
    location: { search: "?theme=light&asset_token=tok_atlas", origin: "null", assign: () => {} },
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (fn) => fn(),
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: {
      documentElement: { dataset: { theme: "light" } },
      activeElement: null,
      contains: () => true,
      getElementById: (id) => peopleNodes[id] || (peopleNodes[id] = makeDummyNode(id)),
      querySelector: () => null,
      querySelectorAll: () => [],
      createElement: () => makeDummyNode("modal"),
      body: { appendChild: () => {} },
      addEventListener: () => {},
    },
    window: {
      AstrBotPluginPage: mockBridge,
      MemorySearchEngine: engine,
      matchMedia: () => ({ matches: false }),
      addEventListener: () => {},
    },
  });
  vm.runInContext(
    peopleSource + "\nthis.__gate = { runPeopleConfigSearch, configSearch, resolvePeopleConfigHitHref };",
    peopleCtx
  );
  await new Promise((r) => setTimeout(r, 20));

  // 先预热两端索引缓存，验证动态注册后的自动失效机制
  vm.runInContext('runConfigSearchQuery("总览")', appCtx);
  peopleCtx.__gate.runPeopleConfigSearch("总览");

  try {
    const atlasEntries = [
      {
        key: "atlas",
        kind: "view",
        view: "atlas",
        title: "记忆星图",
        group: "面板视图 · 洞察",
        desc: "在真实向量语义星海与人物话题脉络中漫游记忆",
        aliases: ["记忆星图", "星图", "语义星海", "脉络图谱", "立体 3D", "语义探针", "时光轴", "记忆明信片", "知识图谱", "向量空间", "atlas", "memory atlas"],
        priority: 6,
      },
      {
        key: "atlas.postcard",
        kind: "action",
        viewId: "atlas",
        focusTarget: "postcard",
        title: "记忆明信片导出",
        group: "快捷入口 · 记忆星图",
        desc: "一键生成当前记忆星图明信片",
        aliases: ["记忆明信片", "明信片", "mxp", "postcard"],
        priority: 8,
      },
    ];
    engine.registerPanelSearchEntries(atlasEntries);
    // 重复注册必须幂等去重
    engine.registerPanelSearchEntries(atlasEntries[0]);

    for (const q of ["记忆星图", "jyxt", "语义星海", "yyxh", "脉络图谱", "mltp", "语义探针", "yytz", "时光轴", "sgz", "记忆明信片", "明信片", "mxp", "atlas"]) {
      const appHits = vm.runInContext(`runConfigSearchQuery(${JSON.stringify(q)})`, appCtx);
      const pplHits = peopleCtx.__gate.runPeopleConfigSearch(q);
      assert.ok(appHits.length > 0 && appHits.slice(0, 3).some((h) => h.item.viewId === "atlas"), `legacy.html 动态注册后搜「${q}」Top-3 应命中 atlas`);
      assert.ok(pplHits.length > 0 && pplHits.slice(0, 3).some((h) => h.item.viewId === "atlas"), `people.html 动态注册后搜「${q}」Top-3 应命中 atlas`);
    }

    // 校验重复注册未产生两条重复 view:atlas
    const exactAtlasApp = vm.runInContext('runConfigSearchQuery("记忆星图")', appCtx).filter((h) => h.item.kind === "view" && h.item.viewId === "atlas");
    const exactAtlasPpl = peopleCtx.__gate.runPeopleConfigSearch("记忆星图").filter((h) => h.item.kind === "view" && h.item.viewId === "atlas");
    assert.equal(exactAtlasApp.length, 1, "legacy.html 重复注册 view:atlas 必须去重为 1 条");
    assert.equal(exactAtlasPpl.length, 1, "people.html 重复注册 view:atlas 必须去重为 1 条");

    // 校验 people.html -> legacy.html 跳转深链（含自定义子视图参数如 tab=vector&dim=3d 保留当前 theme/asset_token）
    assert.equal(
      peopleCtx.__gate.resolvePeopleConfigHitHref(exactAtlasPpl[0].item),
      "./legacy.html?theme=light&asset_token=tok_atlas&view=atlas#atlas"
    );
    assert.equal(
      peopleCtx.__gate.resolvePeopleConfigHitHref({
        kind: "action",
        viewId: "atlas",
        focusTarget: "dim:3d",
        href: "./legacy.html?theme=dark&tab=vector&dim=3d#atlas",
      }),
      "./legacy.html?theme=light&asset_token=tok_atlas&view=atlas&tab=vector&dim=3d&focus=dim%3A3d#atlas",
      "people.html 跳转应保留子功能 URL 参数并用当前页面 theme 与 asset_token 刷新"
    );

    // 校验 app.js parseDeepLinkParams 同时支持纯 #atlas、#/atlas?focus=postcard、?view=atlas 以及 hashchange 优先 hash
    assert.equal(vm.runInContext("parseDeepLinkParams().view", appCtx), "atlas");
    appLoc.hash = "#/atlas?focus=postcard";
    const hashWithFocus = vm.runInContext("parseDeepLinkParams()", appCtx);
    assert.equal(hashWithFocus.view, "atlas");
    assert.equal(hashWithFocus.focus, "postcard");
    appLoc.search = "?view=performance&focus=tier%3Aeco";
    appLoc.hash = "#atlas";
    assert.equal(vm.runInContext("parseDeepLinkParams().view", appCtx), "performance", "初始加载时显式 query view 优先");
    const hashPreferred = vm.runInContext("parseDeepLinkParams({ preferHash: true })", appCtx);
    assert.equal(hashPreferred.view, "atlas", "hashchange 时新 hash 必须覆盖旧 query view");
    assert.equal(hashPreferred.focus, "");

    // 校验 app.js 零配置自动收割：新增 NAV + defineView（含 aliases 字段）即使不调用 registerPanelSearchEntries 也可被 legacy.html 立刻搜到
    vm.runInContext(
      `NAV[2].views.push("quantum_lab");
       defineView("quantum_lab", { title: "量子实验室", navLabel: "量子实验室", eyebrow: "Insight · Lab", hint: "自动收割测试视图", aliases: ["粒子回廊"] });`,
      appCtx
    );
    const autoZh = vm.runInContext('runConfigSearchQuery("量子实验室")', appCtx);
    const autoPy = vm.runInContext('runConfigSearchQuery("lzsys")', appCtx);
    const autoAlias = vm.runInContext('runConfigSearchQuery("粒子回廊")', appCtx);
    assert.ok(autoZh.length > 0 && autoZh[0].item.viewId === "quantum_lab", "app.js 应自动收割未手写注册的新 NAV 视图（中文名）");
    assert.ok(autoPy.length > 0 && autoPy[0].item.viewId === "quantum_lab", "app.js 应自动收割未手写注册的新 NAV 视图（拼音首字母）");
    assert.ok(autoAlias.length > 0 && autoAlias[0].item.viewId === "quantum_lab", "app.js 应自动收割 defineView.aliases");

    // 校验 __MC_PANEL_SEARCH_QUEUE__ 与 __MC_PANEL_SEARCH_ENTRIES__（跨 PR 兼容全局数组）均自动消费
    const queueCtx = vm.createContext({
      __MC_PANEL_SEARCH_QUEUE__: [{ view: "preloaded_view", title: "预加载扩展视图", aliases: ["预加载扩展"] }],
      __MC_PANEL_SEARCH_ENTRIES__: [{ key: "ext.bridge_entry", kind: "action", view: "atlas", title: "外部桥接星图入口", aliases: ["桥接星图"] }],
    });
    vm.runInContext(engineSource, queueCtx);
    const queuedEntries = queueCtx.MemorySearchEngine.getPanelSearchEntries();
    assert.ok(
      queuedEntries.some((e) => e.viewId === "preloaded_view" && e.title === "预加载扩展视图"),
      "search-engine.js 启动时应自动消费 __MC_PANEL_SEARCH_QUEUE__"
    );
    assert.ok(
      queuedEntries.some((e) => e.key === "ext.bridge_entry" && e.title === "外部桥接星图入口"),
      "search-engine.js 应自动兼容并读取 __MC_PANEL_SEARCH_ENTRIES__"
    );
  } finally {
    engine.clearDynamicPanelSearchEntries();
  }
});

test("CI Gates 1–4: 100% _conf_schema.json leaf coverage, legacy↔people exact parity, UI heading Top-3 hits, and config+focus deep-link", async () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const peopleSource = fs.readFileSync(path.join(PANEL_DIR, "people.js"), "utf8");

  function collectLeafEntries(obj, prefix = "") {
    const out = [];
    for (const [k, v] of Object.entries(obj || {})) {
      if (!v || typeof v !== "object") continue;
      if (v.invisible === true) continue;
      const full = prefix ? `${prefix}.${k}` : k;
      if (v.type === "object" && v.items && typeof v.items === "object") {
        out.push(...collectLeafEntries(v.items, full));
      } else {
        out.push({ key: full, description: String(v.description || "").trim() });
      }
    }
    return out;
  }

  function loadPeopleRuntime(schemaObj) {
    const nodes = {};
    const makeDummy = (id) => ({
      id,
      hidden: false,
      value: "",
      innerHTML: "",
      textContent: "",
      dataset: {},
      classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
      addEventListener() {},
      setAttribute() {},
      getAttribute: () => "",
      removeAttribute() {},
      querySelector: () => null,
      querySelectorAll: () => [],
      focus() {},
      select() {},
      scrollIntoView() {},
    });
    const ctx = vm.createContext({
      Date,
      URLSearchParams,
      location: { search: "?theme=light&asset_token=tok_gate", origin: "null", assign() {} },
      setTimeout,
      clearTimeout,
      requestAnimationFrame: (fn) => fn(),
      navigator: { platform: "Win32", userAgent: "Win64" },
      document: {
        documentElement: { dataset: { theme: "light" } },
        activeElement: null,
        contains: () => true,
        getElementById: (id) => nodes[id] || (nodes[id] = makeDummy(id)),
        querySelector: () => null,
        querySelectorAll: () => [],
        createElement: () => makeDummy("modal"),
        body: { appendChild() {} },
        addEventListener() {},
      },
      window: {
        AstrBotPluginPage: {
          onContext: () => () => {},
          apiGet: async (ep) => {
            if (ep === "page/people") return { success: true, data: { items: [], bots: [], total: 0 } };
            if (ep === "page/config/schema") return { success: true, data: { schema: schemaObj, values: {} } };
            return { success: true, data: {} };
          },
          apiPost: async () => ({ success: true, data: {} }),
        },
        MemorySearchEngine: engine,
        matchMedia: () => ({ matches: false }),
        addEventListener() {},
      },
    });
    vm.runInContext(
      peopleSource + "\nthis.__api = { buildPeopleConfigCatalog, resolvePeopleConfigHitHref, peopleModuleLabel };",
      ctx
    );
    return ctx.__api;
  }

  const rt = loadAppConfigRuntime();
  const peopleApi = loadPeopleRuntime(realSchema);
  const schemaData = { schema: realSchema, values: {}, protected_keys: [], protected_modules: [] };

  const legacyBuilt = rt.exports.buildConfigSearchCatalog(schemaData);
  const peopleBuilt = peopleApi.buildPeopleConfigCatalog(schemaData);

  const mkIndex = (cat) =>
    engine.prepare(cat, {
      getTitle: (it) => it.title,
      getDesc: (it) => it.desc,
      getKey: (it) => it.key,
      getGroup: (it) => it.group,
      getAliases: (it) => it.aliases,
      getPriority: (it) => it.priority,
    });
  const legacyIdx = mkIndex(legacyBuilt.catalog);
  const peopleIdx = mkIndex(peopleBuilt.catalog);

  // Gate 1: EVERY _conf_schema.json leaf key exists and self-ranks on BOTH legacy.html and people.html
  const allLeaves = collectLeafEntries(realSchema);
  assert.ok(allLeaves.length >= 250, `leaf count unexpected: ${allLeaves.length}`);
  const legacyFieldSet = new Set(legacyBuilt.catalog.filter((it) => it.kind === "field").map((it) => it.key));
  const peopleFieldSet = new Set(peopleBuilt.catalog.filter((it) => it.kind === "field").map((it) => it.key));
  assert.equal(legacyFieldSet.has("conversation_memory.group_capture_engagement_only"), false);
  assert.equal(peopleFieldSet.has("conversation_memory.group_capture_engagement_only"), false);

  for (const leaf of allLeaves) {
    assert.ok(legacyFieldSet.has(leaf.key), `legacy.html 遗漏配置项: ${leaf.key}`);
    assert.ok(peopleFieldSet.has(leaf.key), `people.html 遗漏配置项: ${leaf.key}`);

    const lDescHits = engine.search(legacyIdx, leaf.description, { limit: 15 });
    const pDescHits = engine.search(peopleIdx, leaf.description, { limit: 15 });
    assert.ok(
      lDescHits.some((h) => h.item.key === leaf.key),
      `legacy.html 按中文名「${leaf.description}」未在 Top 15 命中 ${leaf.key}`
    );
    assert.ok(
      pDescHits.some((h) => h.item.key === leaf.key),
      `people.html 按中文名「${leaf.description}」未在 Top 15 命中 ${leaf.key}`
    );

    const lKeyHits = engine.search(legacyIdx, leaf.key, { limit: 10 });
    const pKeyHits = engine.search(peopleIdx, leaf.key, { limit: 10 });
    assert.ok(
      lKeyHits.some((h) => h.item.key === leaf.key),
      `legacy.html 按键名「${leaf.key}」未在 Top 10 命中自身`
    );
    assert.ok(
      pKeyHits.some((h) => h.item.key === leaf.key),
      `people.html 按键名「${leaf.key}」未在 Top 10 命中自身`
    );
  }

  // Gate 1B: 递归支持任意深度嵌套 object schema
  const nestedSchema = {
    maintenance: {
      type: "object",
      description: "维护",
      items: {
        nested_group: {
          type: "object",
          description: "嵌套子组",
          items: {
            deep_toggle: { type: "bool", description: "深层嵌套开关测试项", hint: "验证多层级递归索引" },
          },
        },
      },
    },
  };
  const nestedUnified = engine.buildUnifiedSearchCatalog({ schema: nestedSchema });
  assert.ok(
    nestedUnified.catalog.some((it) => it.kind === "field" && it.key === "maintenance.nested_group.deep_toggle"),
    "buildUnifiedSearchCatalog 必须递归索引任意深度嵌套叶配置项"
  );

  // Gate 2: legacy.html 与 people.html 非人物条目（module/field/view/action/page）100% 键集合一致
  const nonPersonKeys = (cat) =>
    Array.from(new Set(cat.filter((it) => it.kind !== "person").map((it) => `${it.kind}:${it.key}`))).sort();
  assert.deepEqual(
    nonPersonKeys(legacyBuilt.catalog),
    nonPersonKeys(peopleBuilt.catalog),
    "legacy.html 与 people.html 的 Ctrl+K 非人物条目集合必须 100% 一致"
  );

  // Gate 4A: 真实 UI 卡片标题与核心能力在两端均命中 Top 3
  const coreHeadings = [
    ["数据库体检与一键瘦身", ["maintenance.db_optimize"]],
    ["性能调优", ["performance", "performance.tuning"]],
    ["跨窗口授权矩阵", ["acl.matrix", "acl"]],
    ["召回显微镜", ["microscope.test", "microscope"]],
    ["分路瀑布图", ["microscope.test"]],
    ["召回分数", ["microscope.test"]],
    ["历史聊天记录导入", ["chatimport.start", "chatimport"]],
    ["可回滚记忆审计", ["migrate.audit", "maintenance_audit"]],
    ["核心记忆", ["core", "core.manage", "core_memory"]],
    ["用原文重新总结", ["inspect"]],
    ["半精度省流", ["retrieval_advanced.vector_precision"]],
  ];
  for (const [query, expectedKeys] of coreHeadings) {
    const lh = engine.search(legacyIdx, query, { limit: 3 });
    const ph = engine.search(peopleIdx, query, { limit: 3 });
    assert.ok(
      lh.some((h) => expectedKeys.includes(h.item.key)),
      `legacy.html 搜「${query}」Top-3 未命中 ${expectedKeys.join("|")}，实际: ${lh.map((x) => x.item.key).join(",")}`
    );
    assert.ok(
      ph.some((h) => expectedKeys.includes(h.item.key)),
      `people.html 搜「${query}」Top-3 未命中 ${expectedKeys.join("|")}，实际: ${ph.map((x) => x.item.key).join(",")}`
    );
  }

  // Gate 4A-ext: 若当前仓库 _conf_schema.json 已包含扩展维护/外部接口/星图配置，自动对真实 live 目录强制门禁
  const liveConditionalChecks = [
    ["maintenance.backup_max_total_mb", ["滚动备份空间配额", "备份空间配额", "空间配额"]],
    ["maintenance.backup_dir", ["自动备份保存目录", "备份路径", "备份目录"]],
    ["external_api.default_write_limit_rpm", ["默认每分钟写入上限", "写入限流"]],
    ["atlas.perf_tier", ["记忆星图性能档位", "星图性能", "渲染档位"]],
  ];
  for (const [liveKey, queries] of liveConditionalChecks) {
    if (!legacyFieldSet.has(liveKey)) continue;
    for (const q of queries) {
      const lh = engine.search(legacyIdx, q, { limit: 3 });
      const ph = engine.search(peopleIdx, q, { limit: 3 });
      assert.ok(
        lh.some((h) => h.item.key === liveKey || (liveKey === "maintenance.backup_max_total_mb" && h.item.key === "maintenance.backup_quota")),
        `live legacy.html 搜「${q}」Top-3 未命中 ${liveKey}，实际: ${lh.map((x) => x.item.key).join(",")}`
      );
      assert.ok(
        ph.some((h) => h.item.key === liveKey || (liveKey === "maintenance.backup_max_total_mb" && h.item.key === "maintenance.backup_quota")),
        `live people.html 搜「${q}」Top-3 未命中 ${liveKey}，实际: ${ph.map((x) => x.item.key).join(",")}`
      );
    }
  }

  // Gate 4B: 模拟扩展配置（备份空间配额/自定义备份路径/写入限流/星图性能档位）验证两端均命中 Top 3
  const extendedSchema = JSON.parse(JSON.stringify(realSchema));
  extendedSchema.maintenance.items.backup_max_total_mb = {
    type: "int",
    description: "备份总容量上限（MB）",
    hint: "自动滚动清理时保留的备份目录总容量上限。",
  };
  extendedSchema.maintenance.items.backup_dir = {
    type: "string",
    description: "自动备份保存目录",
    hint: "留空则保存在默认插件数据目录 backups/ 下。",
  };
  extendedSchema.external_api = {
    type: "object",
    description: "外部记忆接口",
    items: {
      enabled: { type: "bool", description: "启用外部记忆接口", hint: "开启本机外部记忆接口与 MCP 桥接。" },
      default_write_limit_rpm: { type: "int", description: "默认每分钟写入上限", hint: "每分钟写入令牌桶上限。" },
    },
  };
  extendedSchema.atlas = {
    type: "object",
    description: "记忆星图",
    items: {
      perf_tier: { type: "string", description: "记忆星图性能档位", hint: "控制星图渲染点数与画质档位。" },
    },
  };
  const wLegacyIdx = mkIndex(rt.exports.buildConfigSearchCatalog({ schema: extendedSchema, values: {} }).catalog);
  const wPeopleIdx = mkIndex(peopleApi.buildPeopleConfigCatalog({ schema: extendedSchema, values: {} }).catalog);

  for (const [query, expectedKey] of [
    ["滚动备份空间配额", "maintenance.backup_max_total_mb"],
    ["备份空间配额", "maintenance.backup_max_total_mb"],
    ["空间配额", "maintenance.backup_max_total_mb"],
    ["自动备份保存目录", "maintenance.backup_dir"],
    ["备份路径", "maintenance.backup_dir"],
    ["写入限流", "external_api.default_write_limit_rpm"],
    ["默认每分钟写入上限", "external_api.default_write_limit_rpm"],
    ["星图性能", "atlas.perf_tier"],
    ["渲染档位", "atlas.perf_tier"],
  ]) {
    const lh = engine.search(wLegacyIdx, query, { limit: 3 });
    const ph = engine.search(wPeopleIdx, query, { limit: 3 });
    assert.ok(
      lh.some((h) => h.item.key === expectedKey),
      `legacy.html 搜「${query}」Top-3 未命中 ${expectedKey}，实际: ${lh.map((x) => x.item.key).join(",")}`
    );
    assert.ok(
      ph.some((h) => h.item.key === expectedKey),
      `people.html 搜「${query}」Top-3 未命中 ${expectedKey}，实际: ${ph.map((x) => x.item.key).join(",")}`
    );
  }

  // Gate 3B: 校验 people.js 深链携带 moduleId + focusTarget，且 app.js applyDeepLinkState 保留 view=config 的 focus
  const studioHref = peopleApi.resolvePeopleConfigHitHref({
    kind: "action",
    viewId: "config",
    moduleId: "appearance",
    focusTarget: "studio",
  });
  assert.equal(
    studioHref,
    "./legacy.html?theme=light&asset_token=tok_gate&view=config&module=appearance&focus=studio#config"
  );

  const deepState = { configModule: "", pendingViewFocus: null };
  const deepSearchState = { pendingTarget: null };
  const deepFnMatch = appSource.match(/function applyDeepLinkState\([\s\S]*?\n\}/);
  assert.ok(deepFnMatch, "expected applyDeepLinkState in app.js");
  const deepCtx = vm.createContext({
    state: deepState,
    configSearchState: deepSearchState,
    VIEWS: { config: { hidden: false }, migrate: { hidden: false } },
  });
  vm.runInContext(deepFnMatch[0], deepCtx);
  const landed = vm.runInContext(
    'applyDeepLinkState({ view: "config", module: "appearance", field: "", focus: "studio" })',
    deepCtx
  );
  assert.equal(landed, "config");
  assert.equal(deepState.configModule, "appearance");
  assert.deepEqual(Object.assign({}, deepState.pendingViewFocus), { viewId: "config", target: "studio" });
});

test("search jump contract: 100% renderConfig DOM parity, thinking/coalesce Top-3 aliases, thinking_mode common view, and double-rAF sticky clearance nudge", async () => {
  // 1) 100% visible schema fields match [data-config-field] in views.config.render() and 0 invisible entries leak
  const rt = loadAppConfigRuntime();
  const { catalog } = rt.exports.buildConfigSearchCatalog({ schema: realSchema, values: {} });
  const catalogFields = catalog.filter((it) => it.kind === "field");
  assert.equal(
    catalogFields.some((it) => it.key === "conversation_memory.group_capture_engagement_only"),
    false,
    "group_capture_engagement_only (invisible: true) must be excluded from catalog"
  );

  const renderedByMod = new Map();
  for (const modId of Object.keys(realSchema)) {
    rt.state.configModule = modId;
    const html = rt.views.config.render({ schema: realSchema, values: {}, protected_keys: [], protected_modules: [] });
    const fields = new Set();
    for (const m of html.matchAll(/data-config-field="([^"]+)"/g)) {
      fields.add(m[1]);
    }
    renderedByMod.set(modId, fields);
  }
  for (const f of catalogFields) {
    assert.ok(
      renderedByMod.get(f.moduleId) && renderedByMod.get(f.moduleId).has(f.fieldKey),
      `catalog field ${f.key} missing [data-config-field="${f.fieldKey}"] in renderConfig()`
    );
  }
  assert.equal(
    renderedByMod.get("conversation_memory").has("group_capture_engagement_only"),
    false,
    "invisible field must not render in views.config.render()"
  );

  // 2) memory_summary thinking/coalesce keys: thinking_mode promoted to commonKeys + choice cards, group_coalesce_* in advanced drawer, all 7 aliases Top-3
  assert.ok(rt.exports.CONFIG_COMMON_KEYS.memory_summary.includes("thinking_mode"));
  const p2Schema = JSON.parse(JSON.stringify(realSchema));
  p2Schema.memory_summary.items.thinking_mode = p2Schema.memory_summary.items.thinking_mode || {
    description: "总结思考强度",
    hint: "控制阶段性记忆总结的推理思考档位：low（推荐）、off（关闭思考）、inherit（沿用默认）。",
    type: "string",
    default: "low",
    options: ["low", "off", "inherit"],
    labels: ["低档思考（推荐，兼顾质量与省流）", "关闭思考（最低延迟）", "沿用模型默认配置"],
  };
  p2Schema.memory_summary.items.group_coalesce_quiet_seconds = p2Schema.memory_summary.items.group_coalesce_quiet_seconds || {
    description: "活跃群静默合批等待（秒）",
    hint: "活跃群聊达到门槛后等待静默该秒数再合批总结；0 表示关闭。",
    type: "int",
    default: 180,
  };
  p2Schema.memory_summary.items.group_coalesce_max_wait_seconds = p2Schema.memory_summary.items.group_coalesce_max_wait_seconds || {
    description: "活跃群合批最长等待（秒）",
    hint: "活跃群动态合批最长等待时间，超时强制总结。",
    type: "int",
    default: 600,
  };

  rt.state.configModule = "memory_summary";
  const msHtml = rt.views.config.render({
    schema: p2Schema,
    values: { memory_summary: { thinking_mode: "low" } },
    protected_keys: [],
    protected_modules: [],
  });
  const advIdx = msHtml.indexOf('<details class="config-advanced">');
  const tmIdx = msHtml.indexOf('data-config-field="thinking_mode"');
  const gcQuietIdx = msHtml.indexOf('data-config-field="group_coalesce_quiet_seconds"');
  const gcMaxIdx = msHtml.indexOf('data-config-field="group_coalesce_max_wait_seconds"');
  assert.ok(tmIdx > 0 && tmIdx < advIdx, "thinking_mode must appear in visible commonKeys before collapsed advanced details");
  assert.ok(msHtml.includes('data-choice-group="thinking_mode"'), "thinking_mode should render segmented choice cards");
  assert.ok(gcQuietIdx > advIdx && gcMaxIdx > advIdx, "group_coalesce_* keys should render inside collapsed advanced details");

  const p2Catalog = rt.exports.buildConfigSearchCatalog({ schema: p2Schema, values: {} }).catalog;
  const p2Index = engine.prepare(p2Catalog, {
    getTitle: (it) => it.title,
    getDesc: (it) => it.desc,
    getKey: (it) => it.key,
    getGroup: (it) => it.group,
    getAliases: (it) => it.aliases,
    getPriority: (it) => it.priority,
  });
  for (const [q, expected] of [
    ["思考模式", ["memory_summary.thinking_mode"]],
    ["低思考", ["memory_summary.thinking_mode"]],
    ["省流思考", ["memory_summary.thinking_mode"]],
    ["reasoning", ["memory_summary.thinking_mode"]],
    ["群聊合批", ["memory_summary.group_coalesce_quiet_seconds", "memory_summary.group_coalesce_max_wait_seconds"]],
    ["批量总结", ["memory_summary.group_coalesce_quiet_seconds", "memory_summary.group_coalesce_max_wait_seconds"]],
    ["合批等待", ["memory_summary.group_coalesce_quiet_seconds", "memory_summary.group_coalesce_max_wait_seconds"]],
  ]) {
    const top3 = engine.search(p2Index, q, { limit: 5 }).slice(0, 3).map((h) => h.item.key);
    assert.ok(
      top3.some((k) => expected.includes(k)),
      `Query "${q}" Top-3 must include ${expected.join("|")}, got ${top3.join(", ")}`
    );
  }

  // 3) Double-rAF layout settle + mobile sticky clearance nudge (rect.top < stickyBottom -> window.scrollBy) in applyPendingConfigFocus
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const sIdx = appSource.indexOf("视图：模块配置");
  const eIdx = appSource.indexOf("视图：权限拓扑");
  const cfgSlice = appSource.slice(appSource.lastIndexOf("/*", sIdx), appSource.lastIndexOf("/*", eIdx));

  const rafQueue = [];
  const scrollByCalls = [];
  const hitTimers = [];
  const cfgState = { view: "config", configModule: "memory_summary", configSchema: null };
  const cfgSb = {
    window: {
      MemorySearchEngine: engine,
      setTimeout: (fn, ms) => { hitTimers.push({ fn, ms }); return hitTimers.length; },
      clearTimeout: () => {},
      matchMedia: () => ({ matches: false }),
      getComputedStyle: (el) => ({
        getPropertyValue: (prop) => (prop === "--mc-sticky-clearance" ? "124px" : ""),
        overflowY: el && el.id === "content" ? "auto" : "visible",
      }),
      scrollBy: (x, y) => scrollByCalls.push({ x, y }),
    },
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: {
      documentElement: {},
      activeElement: null,
      contains: () => true,
      querySelector: (sel) => (sel === ".topbar" ? { getBoundingClientRect: () => ({ top: 0, bottom: 112, height: 112 }) } : null),
      querySelectorAll: () => [],
      addEventListener: () => {},
      body: { appendChild: () => {} },
    },
    requestAnimationFrame: (fn) => rafQueue.push(fn),
    prefersReducedMotion: () => false,
    state: cfgState,
    NAV: [],
    VIEWS: {},
    defineView: () => {},
    $: () => null,
    $$: () => [],
    esc: engine.escapeHtml,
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
    go: async () => {},
  };
  vm.runInNewContext(cfgSlice + "\nthis.__api = { applyPendingConfigFocus, configSearchState };", cfgSb);

  let cancelCount = 0;
  let scrollCalls = 0;
  let focusArgs = null;
  let simulatedTop = 44; // clipped under 124px mobile sticky bar
  const cls = new Set();
  const detailsEl = { open: false, __cancelSmoothAnim: () => { cancelCount += 1; } };
  const fieldEl = {
    offsetWidth: 320,
    isConnected: true,
    closest: (sel) => (sel.includes("details") ? detailsEl : null),
    scrollIntoView: () => { scrollCalls += 1; },
    getBoundingClientRect: () => ({ top: simulatedTop, bottom: simulatedTop + 60, height: 60 }),
    classList: { add: (c) => cls.add(c), remove: (c) => cls.delete(c) },
    querySelector: () => ({ focus: (opts) => { focusArgs = opts; } }),
  };
  cfgSb.__api.configSearchState.pendingTarget = { moduleId: "memory_summary", fieldKey: "group_coalesce_quiet_seconds", isAdvanced: true };
  cfgSb.__api.applyPendingConfigFocus({ querySelector: () => fieldEl });

  // Immediately cancels smooth anim & opens ancestor <details>, waits 2 rAFs before scrolling
  assert.equal(cancelCount, 1);
  assert.equal(detailsEl.open, true);
  assert.equal(scrollCalls, 0, "must wait for double-rAF layout settle before scrollIntoView");
  assert.equal(rafQueue.length, 1);

  // Frame 1 schedules Frame 2 without scrolling yet
  rafQueue.shift()();
  assert.equal(scrollCalls, 0, "frame 1 must defer to frame 2 for layout settle");
  assert.equal(rafQueue.length, 1);

  // Frame 2 scrolls, detects rect.top (44) < stickyBottom (124), nudges window by -80, highlights & focuses without scroll
  rafQueue.shift()();
  assert.equal(scrollCalls, 1);
  assert.deepEqual(scrollByCalls, [{ x: 0, y: -80 }]);
  assert.equal(cls.has("is-search-hit"), true);
  assert.equal(Boolean(focusArgs && focusArgs.preventScroll === true), true);
  assert.equal(hitTimers.length, 1);
  assert.equal(hitTimers[0].ms, 2200);

  // Desktop scrollable #content container nudge: rect.top (70) < safeTop (max(124, topbar 120, host 98)) -> nudges scrollHost.scrollTop
  const scrollHost = {
    id: "content",
    scrollHeight: 1600,
    clientHeight: 600,
    scrollTop: 300,
    classList: { contains: (c) => c === "content" },
    getBoundingClientRect: () => ({ top: 90, bottom: 690, height: 600 }),
    parentElement: null,
  };
  const desktopField = {
    offsetWidth: 500,
    isConnected: true,
    parentElement: scrollHost,
    closest: () => null,
    scrollIntoView: () => {},
    getBoundingClientRect: () => ({ top: 70, bottom: 130, height: 60 }),
    classList: { add: () => {}, remove: () => {} },
    querySelector: () => null,
  };
  scrollByCalls.length = 0;
  cfgSb.__api.configSearchState.pendingTarget = { moduleId: "memory_summary", fieldKey: "thinking_mode", isAdvanced: false };
  cfgSb.__api.applyPendingConfigFocus({ querySelector: () => desktopField });
  rafQueue.shift()();
  rafQueue.shift()();
  assert.equal(scrollHost.scrollTop, 246, "desktop scrollable container should nudge scrollTop up by 54px so rect.top reaches stickyBottom (124px)");
  assert.deepEqual(scrollByCalls, [], "desktop scrollContainer nudge should not call window.scrollBy");

  // 4) Double-rAF + sticky clearance nudge in applyPendingPerformanceFocus (isolated performance slice)
  const perfStartM = appSource.indexOf("/* ============================================================\r\n   视图：性能调优");
  const perfStartAlt = appSource.indexOf("/* ============================================================\n   视图：性能调优");
  const pStart = perfStartM >= 0 ? perfStartM : perfStartAlt;
  const bootStartM = appSource.indexOf("/* ============================================================\r\n   启动");
  const bootStartAlt = appSource.indexOf("/* ============================================================\n   启动");
  const pEnd = bootStartM >= 0 ? bootStartM : bootStartAlt;
  assert.ok(pStart > 0 && pEnd > pStart, "expected performance view slice in app.js");
  const perfRafQueue = [];
  const perfScrollBy = [];
  const perfViews = {};
  const perfState = { view: "performance", pendingViewFocus: { viewId: "performance", target: "param:retrieval_advanced.vector_precision" } };
  let perfScrolled = 0;
  let perfFocusArgs = null;
  const perfCls = new Set();
  const perfAdv = { open: false, addEventListener: () => {}, __cancelSmoothAnim: () => {} };
  const perfParamEl = {
    offsetWidth: 320,
    isConnected: true,
    scrollIntoView: () => { perfScrolled += 1; },
    getBoundingClientRect: () => ({ top: 36, bottom: 96, height: 60 }),
    classList: { add: (c) => perfCls.add(c), remove: (c) => perfCls.delete(c) },
    querySelector: () => ({ focus: (opts) => { perfFocusArgs = opts; } }),
  };
  vm.runInNewContext(appSource.slice(pStart, pEnd), {
    window: {
      setTimeout: () => 1,
      clearTimeout: () => {},
      getComputedStyle: () => ({ getPropertyValue: (p) => (p === "--mc-sticky-clearance" ? "124px" : "") }),
      scrollBy: (x, y) => perfScrollBy.push({ x, y }),
    },
    document: {
      documentElement: {},
      querySelector: (sel) => (sel === ".topbar" ? { getBoundingClientRect: () => ({ top: 0, bottom: 110, height: 110 }) } : null),
    },
    state: perfState,
    defineView: (id, cfg) => { perfViews[id] = cfg; },
    $: (sel) => (sel === "#perfAdvancedDetails" ? perfAdv : sel.includes("vector_precision") ? perfParamEl : null),
    $$: () => [],
    esc: engine.escapeHtml,
    compact: (v, f) => String(v ?? "").trim() || (f === undefined ? "" : f),
    num: (v) => String(v),
    int: (v) => Math.round(Number(v) || 0),
    fmtInt: (v) => String(Math.round(Number(v) || 0)),
    fmtBytes: (b) => `${b} B`,
    icon: () => "",
    card: (_t, _s, b) => b,
    apiGet: async () => ({}),
    apiPost: async () => ({}),
    withBusy: async (_t, fn) => fn(),
    toast: () => {},
    invalidatePool: () => {},
    bindSmoothDetails: () => {},
    prefersReducedMotion: () => false,
    requestAnimationFrame: (fn) => perfRafQueue.push(fn),
    go: async () => {},
  });
  perfViews.performance.mount({}, { profile: "balanced", override_count: 0, overrides: {}, params: [] });
  assert.equal(perfAdv.open, true);
  assert.equal(perfScrolled, 0);
  perfRafQueue.shift()();
  assert.equal(perfScrolled, 0);
  perfRafQueue.shift()();
  assert.equal(perfScrolled, 1);
  assert.deepEqual(perfScrollBy, [{ x: 0, y: -88 }]);
  assert.equal(perfCls.has("is-search-hit"), true);
  assert.equal(Boolean(perfFocusArgs && perfFocusArgs.preventScroll === true), true);
});

test("配置面板深链与交互：支持 #config?config_path=... Hash深链、单段别名、长侧栏滚动、未命中保留导航、数值 min/max/step 滑块及 data-motion=off", () => {
  const appSource = fs.readFileSync(APP_JS_PATH, "utf8");
  const loc = { search: "", hash: "#config?config_path=memory_summary.group_coalesce_quiet_seconds", href: "http://127.0.0.1/#config?config_path=memory_summary.group_coalesce_quiet_seconds" };
  const docEl = { dataset: {} };
  const ctx = vm.createContext({
    console, URL, URLSearchParams,
    setTimeout: () => 1,
    clearTimeout: () => {},
    requestAnimationFrame: (fn) => fn(),
    location: loc,
    navigator: { platform: "Win32", userAgent: "Win64" },
    document: {
      readyState: "loading",
      documentElement: docEl,
      body: { classList: { add: () => {}, remove: () => {}, toggle: () => {} }, appendChild: () => {} },
      addEventListener: () => {},
      querySelector: () => null,
      querySelectorAll: () => [],
      createElement: () => ({ addEventListener: () => {}, classList: { add: () => {}, remove: () => {}, toggle: () => {} }, setAttribute: () => {} }),
    },
    window: {
      MemorySearchEngine: engine,
      location: loc,
      addEventListener: () => {},
      dispatchEvent: () => {},
      setTimeout: () => 1,
      clearTimeout: () => {},
      requestAnimationFrame: (fn) => fn(),
      matchMedia: () => ({ matches: false }),
    },
  });
  vm.runInContext(appSource, ctx);

  // 1) Hash #config?config_path=... works
  const pHash = vm.runInContext("parseDeepLinkParams()", ctx);
  assert.equal(pHash.view, "config");
  assert.equal(pHash.module, "memory_summary");
  assert.equal(pHash.field, "group_coalesce_quiet_seconds");

  // 2) Single-segment key ?config_path=group_coalesce_quiet_seconds resolves cleanly
  loc.hash = "";
  loc.search = "?config_path=group_coalesce_quiet_seconds";
  const pSingle = vm.runInContext("parseDeepLinkParams()", ctx);
  assert.equal(pSingle.view, "config");
  assert.equal(pSingle.module, "");
  assert.equal(pSingle.field, "group_coalesce_quiet_seconds");
  assert.equal(pSingle.rawConfigPath, "group_coalesce_quiet_seconds");

  // 3) config.render resolves single-segment key, renders min/max/step + slider, and keeps nav on miss
  vm.runInContext(`state.configSchema = { schema: ${JSON.stringify(realSchema)}, values: {} };`, ctx);
  vm.runInContext("applyDeepLinkState(parseDeepLinkParams())", ctx);
  const resolvedHtml = vm.runInContext("VIEWS.config.render(state.configSchema)", ctx);
  assert.match(resolvedHtml, /data-config-field="group_coalesce_quiet_seconds"/);
  assert.match(resolvedHtml, /id="cfg_group_coalesce_quiet_seconds"[^>]*min="0"[^>]*max="1800"[^>]*step="10"/);
  assert.match(resolvedHtml, /type="range"[^>]*data-range-for="cfg_group_coalesce_quiet_seconds"/);

  // Missing config_path preserves .config-layout left sidebar nav and shows soft banner
  loc.search = "?config_path=nonexistent.missing_key";
  vm.runInContext("applyDeepLinkState(parseDeepLinkParams())", ctx);
  const missHtml = vm.runInContext("VIEWS.config.render(state.configSchema)", ctx);
  assert.match(missHtml, /class="config-layout"/);
  assert.match(missHtml, /class="config-nav"/);
  assert.match(missHtml, /class="config-miss-banner"/);
  assert.match(missHtml, /data-open-config-search/);

  // 4) config.mount scrolls .config-nav container to active module even when pendingTarget is set
  const fakeNav = { scrollHeight: 1200, clientHeight: 400, scrollTop: 0, scrollWidth: 220, clientWidth: 220, scrollLeft: 0 };
  const fakeActiveNavItem = { offsetTop: 850, offsetHeight: 40, offsetLeft: 0, offsetWidth: 200 };
  const fakeNode = {
    querySelector: (sel) => {
      if (sel === ".config-nav") return fakeNav;
      if (sel === ".config-nav button.is-active") return fakeActiveNavItem;
      return null;
    },
    querySelectorAll: () => [],
  };
  ctx.__fakeNode = fakeNode;
  vm.runInContext('configSearchState.pendingTarget = { moduleId: "memory_summary", fieldKey: "group_coalesce_quiet_seconds" }; VIEWS.config.mount(__fakeNode, state.configSchema);', ctx);
  assert.ok(fakeNav.scrollTop > 500, "long config-nav sidebar must scroll to active module even with pendingTarget");

  // 5) prefersReducedMotion honors data-motion="off"
  assert.equal(vm.runInContext("prefersReducedMotion()", ctx), false);
  docEl.dataset.motion = "off";
  assert.equal(vm.runInContext("prefersReducedMotion()", ctx), true);
});

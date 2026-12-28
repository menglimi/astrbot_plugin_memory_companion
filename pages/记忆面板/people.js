/* 她记得的人：以人为主的面板。
   打开先看人，点开一个人能改称呼、纠正分量、让她忘掉某件事，
   也可以把她对这个人的一切整个擦掉（需要输入确认词）。
   数据来自 /people /person /person/weight /person/erase，
   动作复用 /memory/update 与 /memory/delete。 */
const API = "/api/plug/astrbot_plugin_memory_companion/page";
const PAGE_ENDPOINT_PREFIX = "page";
const BOT_FILTER_ALL = "__all__";
const BOT_FILTER_EMPTY = "__empty__";
const PALETTE_KEYS = new Set([
  "huangbaiyou", "tianpiao", "haitianxia", "yingying", "oubi", "qingming",
  "zipu", "shanlan", "qielan", "tuihong", "congqing", "yuebai", "mocan", "gupiao",
]);
const THEME_META_COLORS = { dark: "#0b0d12", light: "#f6f7fa" };

function getThemeBoot() {
  if (typeof window !== "undefined" && window && window.MemoryThemeBoot) {
    return window.MemoryThemeBoot;
  }
  return null;
}

function resolveInitialPalette() {
  const root = typeof document !== "undefined" && document ? document.documentElement : null;
  const preset = root && root.dataset && typeof root.dataset.palette === "string"
    ? root.dataset.palette.trim().toLowerCase()
    : "";
  return PALETTE_KEYS.has(preset) ? preset : "";
}

function resolveInitialDensity() {
  const root = typeof document !== "undefined" && document ? document.documentElement : null;
  const preset = root && root.dataset && typeof root.dataset.density === "string"
    ? root.dataset.density.trim().toLowerCase()
    : "";
  return preset === "compact" ? "compact" : "comfortable";
}

function currentSearch() {
  return typeof location !== "undefined" && location && typeof location.search === "string"
    ? location.search
    : "";
}

function readUrlTheme() {
  try {
    const searchText = currentSearch();
    if (!searchText || typeof URLSearchParams !== "function") return "";
    const value = new URLSearchParams(searchText).get("theme");
    return value === "light" || value === "dark" ? value : "";
  } catch (_) {
    return "";
  }
}

function resolveInitialTheme() {
  const fromUrl = readUrlTheme();
  if (fromUrl) return fromUrl;
  const root = typeof document !== "undefined" && document ? document.documentElement : null;
  const preset = root && root.dataset ? root.dataset.theme : "";
  if (preset === "light" || preset === "dark") return preset;
  try {
    if (typeof window !== "undefined" && window && typeof window.matchMedia === "function") {
      if (window.matchMedia("(prefers-color-scheme: light)").matches) return "light";
    }
  } catch (_) {}
  return "dark";
}

const PEOPLE_PAGE_SIZE = 48;

const state = {
  items: [],
  allItems: [],
  allTotal: 0,
  allOffset: 0,
  allBotId: "",
  personIndex: null,
  bots: [],
  total: 0,
  offset: 0,
  hasMore: false,
  loadingMore: false,
  loadError: "",
  loadEpoch: 0,
  query: "",
  sort: "weight",
  botId: BOT_FILTER_ALL,
  bandFilter: "all",
  selected: null,
  selectedScope: { platform: "", bot_id: "" },
  drawerMemoryFilter: "all",
  loading: false,
  theme: resolveInitialTheme(),
  palette: resolveInitialPalette(),
  density: resolveInitialDensity(),
  customCss: "",
  hasHostTheme: Boolean(readUrlTheme()),
  lastHostIsDark: null,
  explicitTheme: "",
  manualThemeToggled: false,
  manualDensityToggled: false,
  drawerClosing: false,
  atlasDefaults: null,
  readinessBarDismissed: false,
  captureStatus: null,
};
let peopleAutoScroll = null;

function createPeopleLatestRequestGuard() {
  let seq = 0;
  let controller = null;
  return {
    next() {
      seq += 1;
      if (controller) {
        try { controller.abort(); } catch (_) {}
      }
      controller = typeof AbortController === "function" ? new AbortController() : null;
      return { seq, signal: controller ? controller.signal : undefined };
    },
    isCurrent(ticket) {
      return Boolean(ticket && ticket.seq === seq);
    },
    abort() {
      seq += 1;
      if (controller) {
        try { controller.abort(); } catch (_) {}
        controller = null;
      }
    },
  };
}
const peopleLoadGuard = createPeopleLatestRequestGuard();
const peopleFederatedGuard = createPeopleLatestRequestGuard();

const el = (id) => document.getElementById(id);
const grid = el("grid");
const empty = el("empty");
const loading = el("loading");
const summary = el("summary");
const subtitle = el("subtitle");
const search = el("search");
const sortSelect = el("sort");
const botFilter = el("botFilter");
const drawer = el("drawer");
const drawerBody = el("drawerBody");
const scrim = el("scrim");
const themeToggle = el("themeToggle");
const themeToggleLabel = el("themeToggleLabel");

function pageHref(targetPath) {
  const searchText = currentSearch();
  if (!searchText) return targetPath;
  const hashIndex = targetPath.indexOf("#");
  const base = hashIndex >= 0 ? targetPath.slice(0, hashIndex) : targetPath;
  const hash = hashIndex >= 0 ? targetPath.slice(hashIndex) : "";
  if (base.includes("?")) return targetPath;
  try {
    if (typeof URLSearchParams === "function") {
      const params = new URLSearchParams(searchText);
      if (params.has("theme") && (state.theme === "light" || state.theme === "dark")) {
        params.set("theme", state.theme);
        const serialized = params.toString();
        return `${base}${serialized ? `?${serialized}` : ""}${hash}`;
      }
    }
  } catch (_) {}
  return `${base}${searchText}${hash}`;
}

function consoleTargetHref(extraParams, options) {
  const baseHref = pageHref("./legacy.html");
  const extra = extraParams && typeof extraParams === "object" ? extraParams : {};
  const opts = options && typeof options === "object" ? options : {};
  const rawHash = String(opts.hash || "").trim().replace(/^#/, "");
  const hashSuffix = rawHash ? `#${encodeURIComponent(rawHash)}` : "";
  const keys = Object.keys(extra).filter((k) => extra[k] !== "" && extra[k] != null);
  const hashIdx = baseHref.indexOf("#");
  const withoutHash = hashIdx >= 0 ? baseHref.slice(0, hashIdx) : baseHref;
  if (!keys.length) return `${withoutHash}${hashSuffix}`;
  const qIdx = withoutHash.indexOf("?");
  const base = qIdx >= 0 ? withoutHash.slice(0, qIdx) : withoutHash;
  const existingSearch = qIdx >= 0 ? withoutHash.slice(qIdx) : "";
  try {
    if (typeof URLSearchParams === "function") {
      const params = new URLSearchParams(existingSearch);
      keys.forEach((k) => params.set(k, String(extra[k])));
      const serialized = params.toString();
      return `${base}${serialized ? `?${serialized}` : ""}${hashSuffix}`;
    }
  } catch (_) {}
  const pairs = keys.map((k) => `${encodeURIComponent(k)}=${encodeURIComponent(String(extra[k]))}`);
  return `${base}${existingSearch ? `${existingSearch}&` : "?"}${pairs.join("&")}${hashSuffix}`;
}

function atlasPersonHref(userId, botId) {
  const base = "./legacy.html";
  try {
    if (typeof URLSearchParams === "function") {
      const params = new URLSearchParams(currentSearch());
      if (state.theme === "light" || state.theme === "dark") {
        params.set("theme", state.theme);
      }
      params.set("view", "atlas");
      params.set("tab", "graph");
      if (userId) params.set("focus_person", String(userId));
      if (botId) params.set("bot_id", String(botId));
      return `${base}?${params.toString()}`;
    }
  } catch (_) {}
  return `${base}?view=atlas&tab=graph&focus_person=${encodeURIComponent(String(userId || ""))}`;
}

function configFieldHref(moduleId, fieldKey) {
  return consoleTargetHref({
    view: "config",
    module: String(moduleId || ""),
    field: String(fieldKey || ""),
  });
}

function legacyViewHref(viewHash, extraParams) {
  const base = "./legacy.html";
  const hash = viewHash ? `#${String(viewHash).replace(/^#/, "")}` : "";
  const extras = extraParams && typeof extraParams === "object" ? extraParams : null;
  try {
    if (typeof URLSearchParams === "function") {
      const params = new URLSearchParams(currentSearch());
      if (params.has("theme") && (state.theme === "light" || state.theme === "dark")) {
        params.set("theme", state.theme);
      }
      if (extras) {
        for (const [k, v] of Object.entries(extras)) {
          if (v !== undefined && v !== null && String(v) !== "") params.set(k, String(v));
        }
      }
      const serialized = params.toString();
      return `${base}${serialized ? `?${serialized}` : ""}${hash}`;
    }
  } catch (_) {}
  if (extras) {
    const pairs = Object.entries(extras)
      .filter(([, v]) => v !== undefined && v !== null && String(v) !== "")
      .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(String(v))}`);
    if (pairs.length) return `${base}?${pairs.join("&")}${hash}`;
  }
  return `${base}${hash}`;
}

function atlasViewHref(extraParams) {
  return legacyViewHref("atlas", extraParams);
}

function buildAtlasSearchEntries() {
  const overviewHref = atlasViewHref();
  const vectorHref = atlasViewHref({ tab: "vector", dim: "3d" });
  const graphHref = atlasViewHref({ tab: "graph" });
  const probeHref = atlasViewHref({ focus: "probe", action: "probe" });
  const timelineHref = atlasViewHref({ tab: "vector", focus: "timeline", action: "timeline" });
  const postcardHref = atlasViewHref({ focus: "postcard", action: "postcard" });
  const perfTuningHref = legacyViewHref("performance", { view: "performance", focus: "group:atlas" });
  const hrefByKey = {
    "atlas.overview": { href: overviewHref, hash: "#atlas", view: "atlas", viewId: "atlas" },
    "atlas.vector_space": { href: vectorHref, hash: "#atlas", view: "atlas", viewId: "atlas" },
    "atlas.graph": { href: graphHref, hash: "#atlas", view: "atlas", viewId: "atlas" },
    "atlas.probe": { href: probeHref, hash: "#atlas", view: "atlas", viewId: "atlas" },
    "atlas.timeline": { href: timelineHref, hash: "#atlas", view: "atlas", viewId: "atlas" },
    "atlas.postcard": { href: postcardHref, hash: "#atlas", view: "atlas", viewId: "atlas" },
    "atlas.perf_tuning": { href: perfTuningHref, hash: "#performance", view: "performance", viewId: "performance" },
  };
  const engine =
    typeof window !== "undefined" && window && window.MemorySearchEngine ? window.MemorySearchEngine : null;
  if (engine && typeof engine.getAtlasSearchEntries === "function") {
    return engine.getAtlasSearchEntries({ includePerf: true }).map((entry) => {
      const route = hrefByKey[entry.key] || { href: overviewHref, hash: "#atlas", view: "atlas", viewId: "atlas" };
      return Object.assign({}, entry, {
        view: route.view,
        viewId: route.viewId,
        hash: route.hash,
        href: route.href,
        url: route.href,
      });
    });
  }
  return [
    { key: "atlas.overview", kind: "view", view: "atlas", viewId: "atlas", hash: "#atlas", href: overviewHref, url: overviewHref, focusTarget: "", title: "记忆星图", group: "快捷入口 · 洞察", desc: "在向量语义星海与脉络图谱中漫游记忆。", aliases: ["记忆星图", "星图", "atlas"], priority: 110 },
    { key: "atlas.vector_space", kind: "action", view: "atlas", viewId: "atlas", hash: "#atlas", href: vectorHref, url: vectorHref, focusTarget: "dim:3d", title: "记忆星图 · 语义星海与立体 3D", group: "记忆星图 · 洞察", desc: "2D 与 WebGL2 立体 3D 语义星海。", aliases: ["语义星海", "立体3D", "3D", "atlas"], priority: 18 },
    { key: "atlas.graph", kind: "action", view: "atlas", viewId: "atlas", hash: "#atlas", href: graphHref, url: graphHref, focusTarget: "tab:graph", title: "记忆星图 · 脉络图谱", group: "记忆星图 · 洞察", desc: "人物、话题与关系脉络图谱。", aliases: ["脉络图谱", "知识图谱", "graph", "atlas"], priority: 18 },
    { key: "atlas.probe", kind: "action", view: "atlas", viewId: "atlas", hash: "#atlas", href: probeHref, url: probeHref, focusTarget: "focus:probe", title: "记忆星图 · 语义探针", group: "记忆星图 · 洞察", desc: "在向量星海中发射语义探针。", aliases: ["语义探针", "探针", "probe", "atlas"], priority: 18 },
    { key: "atlas.timeline", kind: "action", view: "atlas", viewId: "atlas", hash: "#atlas", href: timelineHref, url: timelineHref, focusTarget: "focus:timeline", title: "记忆星图 · 时光轴回放", group: "记忆星图 · 洞察", desc: "按时间回放记忆星空成长轨迹。", aliases: ["时光轴", "时间轴", "timeline", "atlas"], priority: 18 },
    { key: "atlas.postcard", kind: "action", view: "atlas", viewId: "atlas", hash: "#atlas", href: postcardHref, url: postcardHref, focusTarget: "focus:postcard", title: "记忆星图 · 记忆明信片与导出", group: "记忆星图 · 洞察", desc: "导出高清记忆明信片 PNG 或子图 JSON。", aliases: ["记忆明信片", "明信片", "postcard", "atlas"], priority: 18 },
    { key: "atlas.perf_tuning", kind: "action", view: "performance", viewId: "performance", hash: "#performance", href: perfTuningHref, url: perfTuningHref, focusTarget: "group:atlas", title: "记忆星图 · 性能与画质调优", group: "性能调优 · 高级设置", desc: "调整星图性能档位、点数与预热参数。", aliases: ["星图性能", "星图档位", "atlas.perf_tier"], priority: 22 },
  ];
}

function registerPeopleAtlasSearchEntries() {
  if (typeof window === "undefined" || !window) return;
  const entries = buildAtlasSearchEntries();
  window.__MC_ATLAS_SEARCH_ENTRIES__ = entries.slice();
  const queue = Array.isArray(window.__MC_PANEL_SEARCH_ENTRIES__) ? window.__MC_PANEL_SEARCH_ENTRIES__ : [];
  const indexByKey = new Map();
  for (let i = 0; i < queue.length; i += 1) {
    if (queue[i] && queue[i].key) indexByKey.set(queue[i].key, i);
  }
  for (let i = 0; i < entries.length; i += 1) {
    const entry = entries[i];
    if (!entry || !entry.key) continue;
    if (indexByKey.has(entry.key)) queue[indexByKey.get(entry.key)] = entry;
    else {
      indexByKey.set(entry.key, queue.length);
      queue.push(entry);
    }
  }
  window.__MC_PANEL_SEARCH_ENTRIES__ = queue;
  if (window.MemorySearchEngine && typeof window.MemorySearchEngine.registerPanelSearchEntries === "function") {
    try { window.MemorySearchEngine.registerPanelSearchEntries(entries); } catch (_) {}
  } else if (typeof window.registerPanelSearchEntries === "function") {
    try { window.registerPanelSearchEntries(entries); } catch (_) {}
  }
}

registerPeopleAtlasSearchEntries();

function syncConsoleLinks() {
  registerPeopleAtlasSearchEntries();
  if (typeof document === "undefined" || !document || typeof document.querySelectorAll !== "function") return;
  const href = pageHref("./legacy.html");
  document.querySelectorAll('a[data-console-link], a[href^="./legacy.html"]').forEach((link) => {
    if (!link || typeof link.setAttribute !== "function") return;
    if (link.dataset && link.dataset.atlasLink !== undefined) {
      link.setAttribute("href", atlasPersonHref(link.dataset.atlasPerson || "", link.dataset.atlasBot || ""));
      return;
    }
    if (link.dataset && link.dataset.configModule) {
      link.setAttribute("href", configFieldHref(link.dataset.configModule, link.dataset.configField || ""));
      return;
    }
    link.setAttribute("href", href);
  });
}

function resolveThemeMetaColor(theme) {
  const fallback = theme === "light" ? THEME_META_COLORS.light : THEME_META_COLORS.dark;
  const root = typeof document !== "undefined" && document ? document.documentElement : null;
  if (root && typeof window !== "undefined" && window && typeof window.getComputedStyle === "function") {
    try {
      const bg = String(window.getComputedStyle(root).getPropertyValue("--bg") || "").trim();
      if (/^#[0-9a-f]{3,8}$/i.test(bg)) return bg;
    } catch (_) {}
  }
  return fallback;
}

function syncThemeChrome(theme) {
  const isLight = theme === "light";
  const meta =
    typeof document !== "undefined" && document && typeof document.querySelector === "function"
      ? document.querySelector('meta[name="theme-color"]')
      : null;
  if (meta && typeof meta.setAttribute === "function") {
    meta.setAttribute("content", resolveThemeMetaColor(theme));
  }
  if (themeToggle && typeof themeToggle.setAttribute === "function") {
    themeToggle.setAttribute("aria-pressed", isLight ? "false" : "true");
    themeToggle.setAttribute("title", isLight ? "当前浅色，点击切换为深色主题" : "当前深色，点击切换为浅色主题");
  }
  if (themeToggleLabel) {
    themeToggleLabel.textContent = isLight ? "浅色" : "深色";
  }
  syncConsoleLinks();
}

function applyPalette(key, options) {
  const opts = options && typeof options === "object" ? options : {};
  const value = String(key || "").trim().toLowerCase();
  const root = typeof document !== "undefined" && document ? document.documentElement : null;
  const boot = getThemeBoot();
  if (PALETTE_KEYS.has(value)) {
    state.palette = value;
    if (root && root.dataset) root.dataset.palette = value;
    else if (root && typeof root.setAttribute === "function") root.setAttribute("data-palette", value);
    if (opts.syncStorage !== false && boot && typeof boot.writePalette === "function") {
      boot.writePalette(value);
    }
    syncThemeChrome(state.theme);
    return value;
  }
  state.palette = "";
  if (root && root.dataset) delete root.dataset.palette;
  else if (root && typeof root.removeAttribute === "function") root.removeAttribute("data-palette");
  if (opts.syncStorage !== false && boot && typeof boot.writePalette === "function") {
    boot.writePalette("");
  }
  syncThemeChrome(state.theme);
  return "";
}

let themeSwitchToken = 0;

function applyTheme(theme, options) {
  const opts = options && typeof options === "object" ? options : {};
  const next = theme === "light" ? "light" : "dark";
  const root = typeof document !== "undefined" && document ? document.documentElement : null;
  const prevTheme =
    root && root.dataset && (root.dataset.theme === "light" || root.dataset.theme === "dark")
      ? root.dataset.theme
      : state.theme;
  state.theme = next;
  if (opts.persist === true || opts.syncStorage === true) {
    const boot = getThemeBoot();
    if (boot && typeof boot.writeTheme === "function") {
      boot.writeTheme(next);
    }
  }
  if (opts.persist === true) {
    state.manualThemeToggled = true;
    state.explicitTheme = next;
    request("POST", "ui-preferences/save", null, { dark_mode: next === "dark" }).catch(() => {
      toast("主题已切换，但保存偏好到服务端失败");
    });
  }

  const commitDom = () => {
    if (root && root.dataset) root.dataset.theme = next;
    else if (root && typeof root.setAttribute === "function") root.setAttribute("data-theme", next);
    if (root && root.style) root.style.colorScheme = next;
    syncThemeChrome(next);
  };

  const themeChanged = prevTheme !== next;
  if (!themeChanged || opts.animate === false) {
    commitDom();
    return;
  }

  const atomicCommit = () => {
    const token = ++themeSwitchToken;
    if (root && root.classList && typeof root.classList.add === "function") {
      root.classList.add("mc-theme-switching", "is-theme-switching");
      commitDom();
      if (typeof root.offsetHeight === "number") void root.offsetHeight;
      let released = false;
      const release = () => {
        if (released) return;
        released = true;
        if (token === themeSwitchToken && root && root.classList && typeof root.classList.remove === "function") {
          root.classList.remove("mc-theme-switching", "is-theme-switching");
        }
      };
      if (typeof requestAnimationFrame === "function") {
        requestAnimationFrame(() => requestAnimationFrame(release));
        setTimeout(release, 48);
      } else {
        setTimeout(release, 0);
      }
      return;
    }
    commitDom();
  };

  if (
    typeof document !== "undefined" &&
    document &&
    typeof document.startViewTransition === "function" &&
    !prefersReducedMotionPeople()
  ) {
    const token = ++themeSwitchToken;
    const cleanup = () => {
      if (token === themeSwitchToken && root && root.classList && typeof root.classList.remove === "function") {
        root.classList.remove("mc-theme-switching");
        if (typeof requestAnimationFrame === "function") {
          requestAnimationFrame(() => requestAnimationFrame(() => {
            if (token === themeSwitchToken && root && root.classList && typeof root.classList.remove === "function") {
              root.classList.remove("is-theme-switching");
            }
          }));
        } else {
          root.classList.remove("is-theme-switching");
        }
      }
    };
    try {
      const vt = document.startViewTransition(() => {
        if (root && root.classList && typeof root.classList.add === "function") {
          root.classList.add("mc-theme-switching", "is-theme-switching");
        }
        commitDom();
        if (root && typeof root.offsetHeight === "number") void root.offsetHeight;
      });
      if (vt && vt.finished && typeof vt.finished.then === "function") {
        vt.finished.then(cleanup, cleanup);
      } else if (vt && vt.ready && typeof vt.ready.then === "function") {
        vt.ready.then(cleanup, cleanup);
      } else {
        cleanup();
      }
      return;
    } catch (_) {
      cleanup();
    }
  }

  atomicCommit();
}

function handleBridgeContext(ctx) {
  if (!ctx || typeof ctx !== "object" || typeof ctx.isDark !== "boolean") return;
  const hostTheme = ctx.isDark ? "dark" : "light";
  const prevHostIsDark = state.lastHostIsDark;
  state.lastHostIsDark = ctx.isDark;
  state.hasHostTheme = true;

  // 宿主实时切换主题：立即跟随宿主当前深浅模式。
  if (prevHostIsDark !== null && prevHostIsDark !== ctx.isDark) {
    state.explicitTheme = "";
    applyTheme(hostTheme, { persist: false });
    return;
  }

  // 首次收到宿主上下文：若用户已手动切换或后端已有显式偏好，恢复该偏好。
  if (state.manualThemeToggled || state.explicitTheme) {
    applyTheme(state.explicitTheme || state.theme, { persist: false });
    return;
  }
  applyTheme(hostTheme, { persist: false });
}

async function bindBridgeContext() {
  const bridge = getBridge() || (await waitForBridge());
  if (!bridge) return;
  if (typeof bridge.onContext === "function") {
    bridge.onContext(handleBridgeContext);
  } else if (typeof bridge.getContext === "function") {
    handleBridgeContext(bridge.getContext());
  }
}

function sanitizeCustomCss(raw) {
  if (typeof raw !== "string") return "";
  let cleaned = raw
    .replace(/[\x00-\x08\x0b\x0c\x0e-\x1f]/g, "")
    .replace(/\r\n?/g, "\n")
    .slice(0, 16384);
  for (;;) {
    const next = cleaned
      .replace(/\/\*[\s\S]*?(?:\*\/|$)/g, "")
      .replace(/\\([0-9a-fA-F]{1,6})[\t \r\n\f]?/g, (_, hex) => {
        const cp = parseInt(hex, 16);
        return cp > 0x1f && cp <= 0x10ffff && !(cp >= 0xd800 && cp <= 0xdfff) ? String.fromCodePoint(cp) : "";
      })
      .replace(/\\([^\n\r\f0-9a-fA-F])/g, "$1")
      .replace(/[\x00-\x08\x0b\x0c\x0e-\x1f]/g, "")
      .replace(/@\s*import\b[^;\n]*;?/gi, "")
      .replace(/@\s*charset\b[^;\n]*;?/gi, "")
      .replace(/javascript\s*:/gi, "")
      .replace(/vbscript\s*:/gi, "")
      .replace(/data\s*:\s*(?:text\/html|image\/svg\+xml|application\/xhtml\+xml)/gi, "")
      .replace(/expression\s*\(/gi, "")
      .replace(/behavior\s*:/gi, "")
      .replace(/-moz-binding\s*:/gi, "")
      .replace(/<\/\s*style/gi, "")
      .replace(/<\s*script/gi, "")
      .replace(/<\s*iframe/gi, "");
    if (next === cleaned) break;
    cleaned = next;
  }
  return cleaned.trim().slice(0, 16384);
}

function applyDensity(density, options) {
  const opts = options && typeof options === "object" ? options : {};
  const next = String(density || "").trim().toLowerCase() === "compact" ? "compact" : "comfortable";
  const root = typeof document !== "undefined" && document ? document.documentElement : null;
  const prevDensity =
    root && root.dataset && root.dataset.density === "compact"
      ? "compact"
      : root && root.dataset && root.dataset.density === "comfortable"
        ? "comfortable"
        : state.density;
  state.density = next;
  const reducedMotion =
    typeof prefersReducedMotionPeople === "function" ? prefersReducedMotionPeople() : false;
  const shouldAnimate =
    prevDensity !== next &&
    opts.animate !== false &&
    !reducedMotion &&
    Boolean(root && root.classList && typeof root.classList.add === "function") &&
    typeof requestAnimationFrame === "function";
  if (shouldAnimate) {
    const token = (applyDensity._animToken = (applyDensity._animToken || 0) + 1);
    clearTimeout(applyDensity._animTimer);
    root.classList.add("mc-density-animating");
    if (typeof root.offsetHeight === "number") void root.offsetHeight;
    applyDensity._animTimer = setTimeout(() => {
      if (token === applyDensity._animToken && root && root.classList && typeof root.classList.remove === "function") {
        root.classList.remove("mc-density-animating");
      }
    }, 220);
  }
  if (root && root.dataset) root.dataset.density = next;
  else if (root && typeof root.setAttribute === "function") root.setAttribute("data-density", next);
  if (opts.syncStorage !== false) {
    const boot = typeof window !== "undefined" && window && window.MemoryThemeBoot ? window.MemoryThemeBoot : null;
    if (boot && typeof boot.writeDensity === "function") {
      boot.writeDensity(next);
    }
  }
  if (opts.persist === true) {
    state.manualDensityToggled = true;
    request("POST", "ui-preferences/save", null, { density: next }).catch(() => {
      toast("密度已切换，但保存偏好到服务端失败");
    });
  }
  return next;
}

function applyCustomCss(rawCss) {
  const safeCss = sanitizeCustomCss(rawCss);
  state.customCss = safeCss;
  if (typeof document === "undefined" || !document) return safeCss;
  let styleEl = typeof document.getElementById === "function" ? document.getElementById("mcCustomUserCss") : null;
  if (!safeCss) {
    if (styleEl) styleEl.textContent = "";
    return "";
  }
  if (!styleEl && typeof document.createElement === "function" && document.head && typeof document.head.appendChild === "function") {
    styleEl = document.createElement("style");
    styleEl.id = "mcCustomUserCss";
    document.head.appendChild(styleEl);
  }
  if (styleEl) styleEl.textContent = safeCss;
  return safeCss;
}

async function loadPreferences() {
  try {
    const prefs = await request("GET", "ui-preferences");
    if (!prefs || typeof prefs !== "object") return;
    if (typeof prefs.palette === "string") {
      applyPalette(prefs.palette);
    }
    if (typeof prefs.density === "string" && !state.manualDensityToggled) {
      applyDensity(prefs.density, { persist: false, animate: false });
    }
    if (typeof prefs.custom_css === "string") {
      applyCustomCss(prefs.custom_css);
    }
    if (prefs.atlas_defaults && typeof prefs.atlas_defaults === "object") {
      state.atlasDefaults = Object.assign({}, prefs.atlas_defaults);
    }
    if (typeof prefs.readiness_bar_dismissed === "boolean") {
      state.readinessBarDismissed = prefs.readiness_bar_dismissed;
    }
    const hasExplicitUrlTheme =
      typeof readUrlTheme === "function" &&
      Boolean(readUrlTheme()) &&
      !(typeof getBridge === "function" && getBridge());
    if (typeof prefs.dark_mode === "boolean" && prefs.dark_mode_saved !== false && !hasExplicitUrlTheme) {
      const want = prefs.dark_mode ? "dark" : "light";
      state.explicitTheme = want;
      if (!state.manualThemeToggled) {
        applyTheme(want, { persist: false, syncStorage: true });
      }
    }
  } catch (_) {}
}

function esc(value) {
  return String(value == null ? "" : value).replace(
    /[&<>"']/g,
    (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[ch]
  );
}

function initials(name) {
  const text = String(name || "").trim();
  if (!text) return "?";
  const chars = Array.from(text);
  for (let i = 0; i < chars.length; i += 1) {
    const ch = chars[i];
    if (/[\u3400-\u9FFF\uF900-\uFAFF\u3040-\u30FF\uAC00-\uD7AF]/.test(ch)) return ch;
    if (/[a-zA-Z]/.test(ch)) return ch.toUpperCase();
  }
  for (let i = 0; i < chars.length; i += 1) {
    if (/[0-9]/.test(chars[i])) return chars[i];
  }
  for (let i = 0; i < chars.length; i += 1) {
    if (!/\s/.test(chars[i])) return chars[i];
  }
  return "?";
}

function avatarTone(userId, displayName) {
  const seed = String(userId || displayName || "");
  let h = 2166136261;
  for (let i = 0; i < seed.length; i += 1) {
    h ^= seed.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return String((h >>> 0) % 6);
}

function formatCount(value) {
  const n = safeInt(value);
  return n.toString().replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

function escapeRegExp(text) {
  return String(text || "").replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function unwrapOuterQuotes(rawText) {
  let text = String(rawText || "").trim();
  const pairs = [["“", "”"], ["\"", "\""], ["「", "」"], ["『", "』"], ["'", "'"]];
  for (let pass = 0; pass < 3; pass += 1) {
    let changed = false;
    for (let i = 0; i < pairs.length; i += 1) {
      const [open, close] = pairs[i];
      if (text.startsWith(open) && text.endsWith(close) && text.length > open.length + close.length) {
        text = text.slice(open.length, text.length - close.length).trim();
        changed = true;
      }
    }
    if (!changed) break;
  }
  return text;
}

function stripParenthesizedId(text, regex) {
  return text.replace(regex, (match, offset, source) => {
    const prev = offset > 0 ? source[offset - 1] : "";
    const next = offset + match.length < source.length ? source[offset + match.length] : "";
    const prevWord = /[A-Za-z0-9]/.test(prev);
    const nextWord = /[A-Za-z0-9]/.test(next);
    return prevWord && nextWord ? " " : "";
  });
}

function formatCardQuote(raw, item) {
  let text = String(raw == null ? "" : raw).replace(/[\r\n\t]+/g, " ").replace(/\s{2,}/g, " ").trim();
  if (!text) return "";

  const uid = item && item.user_id ? String(item.user_id).trim() : "";
  const displayName = item && item.display_name ? String(item.display_name).trim() : "";

  // 0. 先解包外层冗余引号（避免引号挡住句首时间戳或提取前缀）
  text = unwrapOuterQuotes(text);
  text = text.replace(/^[“"「『']+/, (m) => (m.length === 1 && /[”"」』']/.test(text.slice(1)) ? m : "")).trim();

  // 1. 剥离句首机械时间戳前缀（如 "2026-12-01 晚上，" / "[2026-12-01 22:30]"）
  text = text.replace(
    /^(?:\[\s*)?\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?:[T\s]+\d{1,2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?\s*(?:凌晨|早上|清晨|上午|中午|下午|傍晚|晚上|夜里|深夜)?(?:\s*\])?[，,、：:\s]*/,
    ""
  ).trim();

  // 2. 剥离括号内的原始数字 QQ / 平台 ID（纯展示层净化，不改库）
  if (uid && /^\d{5,20}$/.test(uid)) {
    text = stripParenthesizedId(
      text,
      new RegExp(`\\s*[（(]\\s*(?:(?:qq|u?id)\\s*[:：]?\\s*)?${escapeRegExp(uid)}\\s*[)）]\\s*`, "gi")
    );
  }
  text = stripParenthesizedId(text, /\s*[（(]\s*(?:(?:qq|u?id)\s*[:：]?\s*)?\d{5,15}\s*[)）]\s*/gi);
  text = stripParenthesizedId(text, /\s*[（(]\s*(?:u?id|qq)\s*[:：]\s*[A-Za-z0-9_-]{4,24}\s*[)）]\s*/gi);

  // 3. 剥离记忆提取器产生的机械句首模板前缀（如 "Lilin明确表达过：职业 ..."）
  const extractorCore = "(?:曾?明确表达过|明确表示过|明确表示|明确要求过|明确要求|明确提到过|表达过|提到过)\\s*[：:]\\s*";
  let strippedExtractor = false;
  if (displayName) {
    const namedRe = new RegExp(`^${escapeRegExp(displayName)}\\s*${extractorCore}`);
    if (namedRe.test(text)) {
      text = text.replace(namedRe, "").trim();
      strippedExtractor = true;
    }
  }
  if (!strippedExtractor) {
    const genericNamedRe = new RegExp(`^(?:[\\u4e00-\\u9fffA-Za-z0-9_·-]{1,16}\\s*)?${extractorCore}`);
    if (genericNamedRe.test(text)) {
      text = text.replace(genericNamedRe, "").trim();
      strippedExtractor = true;
    }
  }
  if (strippedExtractor) {
    const subTagRe = /^(?:职业|明确要求|个人偏好|个人习惯|偏好|习惯|性格|关系|事件|画像|事实|边界|承诺)\s+(?=.{4,})/;
    text = text.replace(subTagRe, "").trim();
  }

  // 4. 再次清理剥离后残留的外层引号与多余空格
  text = unwrapOuterQuotes(text);
  text = text.replace(/^[“"「『']+/, (m) => (m.length === 1 && /[”"」』']/.test(text.slice(1)) ? m : ""));
  text = text.replace(/\s{2,}/g, " ").trim();
  return text;
}

function fmtDays(days) {
  if (days == null) return "还没说过话";
  if (days < 1) return "今天说过话";
  if (days < 2) return "昨天说过话";
  if (days < 31) return `${Math.round(days)} 天前说过话`;
  if (days < 365) return `${Math.round(days / 30)} 个月前说过话`;
  return `${Math.round(days / 365)} 年前说过话`;
}

function bandClass(band) {
  return ["imprint", "important", "close"].includes(band) ? band : "";
}

function toast(message) {
  const node = el("toast");
  node.textContent = message;
  node.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { node.hidden = true; }, 2600);
}

function getBridge() {
  if (typeof window === "undefined" || !window) return null;
  if (window.AstrBotPluginView) return window.AstrBotPluginView;
  if (window.AstrBotPluginPage) return window.AstrBotPluginPage;
  try {
    if (
      window.location &&
      window.location.origin &&
      window.location.origin !== "null" &&
      window.parent &&
      window.parent !== window
    ) {
      return window.parent.AstrBotPluginView || window.parent.AstrBotPluginPage || null;
    }
  } catch (_) {}
  return null;
}

function hasNativeBridge(bridge) {
  return Boolean(bridge && typeof bridge.apiGet === "function");
}

let bridgeProbePromise = null;
let bridgeProbeSettled = false;

async function waitForBridge() {
  const immediate = getBridge();
  if (hasNativeBridge(immediate)) return immediate;
  if (bridgeProbeSettled) return null;
  if (!bridgeProbePromise) {
    bridgeProbePromise = (async () => {
      const deadline = Date.now() + 600;
      while (Date.now() < deadline) {
        const current = getBridge();
        if (hasNativeBridge(current)) return current;
        await new Promise((resolve) => setTimeout(resolve, 50));
      }
      const finalBridge = getBridge();
      if (hasNativeBridge(finalBridge)) return finalBridge;
      bridgeProbeSettled = true;
      return null;
    })();
  }
  return bridgeProbePromise;
}

function unwrap(payload) {
  if (payload && typeof payload === "object" && payload.status === "error") {
    const err = new Error(payload.message || payload.error || "请求失败");
    if (payload.error) err.code = payload.error;
    throw err;
  }
  if (payload && typeof payload === "object" && payload.success === false) {
    const err = new Error(payload.error || "请求失败");
    if (payload.error) err.code = payload.error;
    throw err;
  }
  if (payload && typeof payload === "object" && payload.data !== undefined && payload.data !== null && typeof payload.data === "object") {
    return payload.data;
  }
  return payload;
}

// P13/P9：写操作统一补 CSRF 令牌与一次性确认 nonce。
// rawRequest 是底层通道，取令牌/取 nonce 时不能再次触发注入逻辑。
const WRITE_CONFIRM_ROUTES = new Set([
  "person/card-link",
  "person/weight",
  "person/erase",
  "people/merge-legacy-bots",
  "memory/delete",
  "memories/batch",
  "core-memory/delete",
  "maintenance/clear_all",
  "maintenance/clear_scope",
  "maintenance/summary_orphans/resolve",
  "import/livingmemory/run",
  "data/import/run",
  "portrait/govern",
  "maintenance/audit/apply",
  "maintenance/audit/rollback",
  "conversation-import/rollback",
  "config/module/update",
]);

let csrfTokenCache = { token: "", expiresAt: 0 };

function invalidateCsrfTokenCache() {
  csrfTokenCache = { token: "", expiresAt: 0 };
}

function isCsrfRequiredError(error, data) {
  const matchesCsrfText = (text, status) => {
    const raw = String(text || "");
    if (!raw) return false;
    if (/admin_required|只允许.*管理员|面板的管理员/i.test(raw)) return false;
    if (/csrf_required|csrf\s*令牌|跨站|x-csrf-token/i.test(raw)) return true;
    if (Number(status) === 403 && /(请刷新|令牌)/.test(raw)) return true;
    return false;
  };
  if (data && typeof data === "object") {
    if (data.error === "csrf_required" || data.code === "csrf_required") return true;
    if (data.error === "admin_required" || data.code === "admin_required") return false;
    const st = data.status_code || data.http_status || 0;
    if (matchesCsrfText(data.message, st) || matchesCsrfText(data.error, st)) return true;
  }
  if (error && typeof error === "object") {
    if (error.code === "csrf_required" || error.error === "csrf_required") return true;
    if (error.code === "admin_required" || error.error === "admin_required") return false;
    const st = error.status || error.statusCode || 0;
    if (matchesCsrfText(error.message, st)) return true;
  }
  return false;
}

async function ensureCsrfToken(force) {
  const now = Date.now();
  if (!force && csrfTokenCache.token && csrfTokenCache.expiresAt > now + 5000) {
    return csrfTokenCache.token;
  }
  try {
    const data = await rawRequest("GET", "ui/csrf", null, null);
    if (data && typeof data.token === "string" && data.token) {
      const ttl = Number(data.expires_in) > 0 ? Number(data.expires_in) : 900;
      csrfTokenCache = { token: data.token, expiresAt: now + ttl * 1000 };
      return data.token;
    }
  } catch (error) {
    return "";
  }
  return "";
}

async function requestNonce(route, payload, token, forceRefresh) {
  let currentToken = token || "";
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      if (attempt > 0 || (forceRefresh && !currentToken)) {
        currentToken = await ensureCsrfToken(true);
      }
      const body = { route: "/" + route, payload: payload || {} };
      if (currentToken) body.csrf_token = currentToken;
      const data = await rawRequest("POST", "ui/confirm-nonce", null, body);
      if (attempt === 0 && isCsrfRequiredError(null, data)) {
        invalidateCsrfTokenCache();
        continue;
      }
      return data && typeof data.confirm === "string" ? data.confirm : "";
    } catch (error) {
      if (attempt === 0 && isCsrfRequiredError(error)) {
        invalidateCsrfTokenCache();
        continue;
      }
      return "";
    }
  }
  return "";
}

async function secureWriteBody(path, body, forceRefresh) {
  const route = String(path || "").replace(/^\/+/, "");
  const payload = Object.assign({}, body || {});
  const token = await ensureCsrfToken(Boolean(forceRefresh));
  if (token) payload.csrf_token = token;
  if (WRITE_CONFIRM_ROUTES.has(route)) {
    const nonce = await requestNonce(route, payload, token, forceRefresh);
    if (csrfTokenCache.token) payload.csrf_token = csrfTokenCache.token;
    if (nonce) payload.confirm = nonce;
  }
  return payload;
}

function isAbortError(error) {
  return Boolean(error && (error.name === "AbortError" || error.code === "ABORT_ERR"));
}

async function request(method, path, params, body, options) {
  const verb = String(method || "GET").toUpperCase();
  if (verb === "GET") {
    return rawRequest(verb, path, params, body, options);
  }
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const payload = await secureWriteBody(path, body, attempt > 0);
    try {
      const data = await rawRequest(verb, path, params, payload, options);
      if (attempt === 0 && isCsrfRequiredError(null, data)) {
        invalidateCsrfTokenCache();
        continue;
      }
      return data;
    } catch (error) {
      if (attempt === 0 && isCsrfRequiredError(error)) {
        invalidateCsrfTokenCache();
        continue;
      }
      throw error;
    }
  }
}

async function rawRequest(method, path, params, body, options) {
  const signal = options && options.signal ? options.signal : undefined;
  if (signal && signal.aborted) {
    const abortErr = new Error("Aborted");
    abortErr.name = "AbortError";
    throw abortErr;
  }
  const bridge = getBridge() || (await waitForBridge());
  if (signal && signal.aborted) {
    const abortErr = new Error("Aborted");
    abortErr.name = "AbortError";
    throw abortErr;
  }
  if (bridge && typeof bridge.apiGet === "function") {
    if (method === "GET") {
      const query = params && Object.keys(params).length ? params : undefined;
      const data = await bridge.apiGet(`${PAGE_ENDPOINT_PREFIX}/${path}`, query);
      if (signal && signal.aborted) {
        const abortErr = new Error("Aborted");
        abortErr.name = "AbortError";
        throw abortErr;
      }
      return unwrap(data);
    }
    const data = await bridge.apiPost(`${PAGE_ENDPOINT_PREFIX}/${path}`, body || {});
    return unwrap(data);
  }
  const url = new URL(`${API}/${path}`, location.origin);
  Object.entries(params || {}).forEach(([key, value]) => {
    if (value !== "" && value != null) url.searchParams.set(key, value);
  });
  const fetchOpts = {
    method,
    credentials: "same-origin",
    cache: "no-store",
    headers: method === "GET" ? undefined : { "Content-Type": "application/json" },
    body: method === "GET" ? undefined : JSON.stringify(body || {}),
  };
  if (signal) fetchOpts.signal = signal;
  const response = await fetch(url.toString(), fetchOpts);
  let data = null;
  try {
    data = await response.json();
  } catch (_) {
    data = null;
  }
  if (!response.ok) {
    const errCode = data && typeof data === "object" && typeof data.error === "string" ? data.error : "";
    const errMsg =
      (data && typeof data === "object" && (data.message || data.error)) || `HTTP ${response.status}`;
    const err = new Error(errMsg);
    err.status = response.status;
    if (errCode) err.code = errCode;
    throw err;
  }
  return unwrap(data);
}

function isBotFiltered() {
  return Boolean(state.botId && state.botId !== BOT_FILTER_ALL);
}

function botOptionValue(bot) {
  if (bot && typeof bot.filter_value === "string" && bot.filter_value) {
    return bot.filter_value;
  }
  const raw = bot && typeof bot.bot_id === "string" ? bot.bot_id.trim() : "";
  return raw || BOT_FILTER_EMPTY;
}

function botOptionLabel(bot) {
  if (bot && typeof bot.label === "string" && bot.label.trim()) {
    return bot.label.trim();
  }
  const raw = bot && typeof bot.bot_id === "string" ? bot.bot_id.trim() : "";
  if (!raw) return "未归属历史记录（空来源）";
  if (raw === "self") return "旧版默认来源（self）";
  return raw;
}

function isLegacyBotItem(bot) {
  if (!bot || typeof bot !== "object") return false;
  if (typeof bot.legacy === "boolean") return bot.legacy;
  const raw = typeof bot.bot_id === "string" ? bot.bot_id.trim() : "";
  return raw === "" || raw === "self";
}

function personParams(extra) {
  const params = Object.assign({}, extra || {});
  if (isBotFiltered()) params.bot_id = state.botId;
  return params;
}

function getSearchEngine() {
  return typeof window !== "undefined" && window && window.MemorySearchEngine ? window.MemorySearchEngine : null;
}

function ensurePeopleSearchIndex() {
  const engine = getSearchEngine();
  if (!engine || typeof engine.prepare !== "function") return null;
  if (state.personIndex && state.personIndex.sourceRef === state.allItems) {
    return state.personIndex.index;
  }
  const index = engine.prepare(state.allItems, {
    getTitle: (it) => String((it && (it.display_name || it.user_id)) || ""),
    getDesc: (it) => {
      const tops = Array.isArray(it && it.top) ? it.top.map((t) => String((t && t.content) || "")).join(" ") : "";
      return [it && it.relation_note ? String(it.relation_note) : "", tops].filter(Boolean).join(" ");
    },
    getKey: (it) => String((it && it.user_id) || ""),
    getGroup: (it) => String((it && (it.relation_label || it.band_label)) || ""),
    getAliases: (it) => {
      const out = [];
      if (it && it.address) out.push(String(it.address));
      if (it && it.relation_label) out.push(String(it.relation_label));
      if (it && it.relation_note) out.push(String(it.relation_note));
      if (it && Array.isArray(it.aliases)) {
        it.aliases.forEach((a) => { if (a) out.push(String(a)); });
      }
      if (it && it.user_id) out.push(String(it.user_id));
      return out;
    },
    getPriority: (it) => Math.round((Number(it && it.weight) || 0) / 10),
  });
  state.personIndex = { sourceRef: state.allItems, index };
  return index;
}

function searchPeopleLocally(query) {
  const q = String(query || "").trim();
  if (!q) return state.allItems.slice();
  const engine = getSearchEngine();
  const idx = ensurePeopleSearchIndex();
  if (engine && idx && typeof engine.search === "function") {
    return engine.search(idx, q, { limit: Math.max(120, state.allItems.length) }).map((h) => h.item);
  }
  const needle = q.toLowerCase();
  return state.allItems.filter((it) => {
    const hay = [
      it.display_name,
      it.address,
      it.relation_label,
      it.relation_note,
      it.user_id,
      ...(Array.isArray(it.aliases) ? it.aliases : []),
    ]
      .filter(Boolean)
      .join(" ")
      .toLowerCase();
    return hay.includes(needle);
  });
}

function canUseLocalPeopleSearch() {
  return (
    state.allBotId === state.botId &&
    state.allItems.length > 0 &&
    state.allTotal <= state.allItems.length &&
    Boolean(getSearchEngine())
  );
}

function personCardMetaText(item) {
  const total = safeInt(item.memory_count);
  const direct = safeInt(item.direct_memory_count);
  const group = safeInt(item.group_memory_count);
  const imprint = safeInt(item.imprint_count);
  const parts = [`${formatCount(total)} 件事`];
  if (imprint > 0) parts.push(`${formatCount(imprint)} 刻骨`);
  else if (group > 0 && direct === 0) parts.push("群聊记忆");
  return parts.join(" · ");
}

function personCardMetaTitle(item) {
  const total = safeInt(item.memory_count);
  const direct = safeInt(item.direct_memory_count);
  const group = safeInt(item.group_memory_count);
  const imprint = safeInt(item.imprint_count);
  const detail = [];
  if (direct > 0) detail.push(`私聊 ${formatCount(direct)}`);
  if (group > 0) detail.push(`群聊 ${formatCount(group)}`);
  if (imprint > 0) detail.push(`刻骨 ${formatCount(imprint)}`);
  return detail.length ? `共 ${formatCount(total)} 条记忆（${detail.join(" · ")}）` : `共 ${formatCount(total)} 条记忆`;
}

function pickCardQuoteEntry(item) {
  const tops = Array.isArray(item && item.top) ? item.top : [];
  const tierScore = { imprint: 3, important: 2, normal: 1 };
  let best = null;
  let bestScore = -1;
  for (let i = 0; i < tops.length; i += 1) {
    const entry = tops[i];
    if (!entry || typeof entry !== "object") continue;
    const role = String(entry.link_role || "subject");
    const rawText = role === "fact_subject" && entry.fact_excerpt ? entry.fact_excerpt : entry.content;
    const cleaned = formatCardQuote(rawText, item);
    if (!cleaned) continue;
    const score = (tierScore[entry.tier] || 0) * 10 + (cleaned.length >= 6 ? 5 : 0) - i;
    if (score > bestScore) {
      bestScore = score;
      best = { entry, text: cleaned };
    }
  }
  if (best) return best;
  const note = formatCardQuote(item && item.relation_note, item);
  if (note) return { entry: { link_role: "subject", content: note }, text: note };
  return null;
}

function personCardTopHtml(picked) {
  const entry = picked && picked.entry ? picked.entry : picked;
  const display = picked && typeof picked.text === "string" ? picked.text : formatCardQuote(entry && entry.content, null);
  const role = String((entry && entry.link_role) || "subject");
  const isGroup = role === "fact_subject" || role === "participant";
  const groupLabel = entry && entry.group_name ? `群 · ${entry.group_name}` : "群聊";
  const tag = isGroup ? `<span class="card-mem-tag">${esc(groupLabel)}</span>` : "";
  return `<li${isGroup ? ' class="has-origin-tag"' : ""}>${tag}<span class="card-mem-quote">${esc(display)}</span></li>`;
}

function personCardSubText(item) {
  const parts = [fmtDays(item.days_since_last)];
  if (item.address) parts.push(`叫她「${item.address}」`);
  if (item.relation_label) parts.push(item.relation_label);
  return parts.join(" · ");
}

function normalizeProfileTagList(raw) {
  if (!Array.isArray(raw)) return [];
  const out = [];
  const seen = new Set();
  for (let i = 0; i < raw.length; i += 1) {
    const val = String(raw[i] == null ? "" : raw[i]).trim();
    if (!val || seen.has(val)) continue;
    seen.add(val);
    out.push(val);
  }
  return out;
}

function renderCardVibeTagsHtml(item) {
  const vibes = normalizeProfileTagList(item && item.social_vibe).slice(0, 2);
  const memes = normalizeProfileTagList(item && item.recurring_memes).slice(0, 2);
  if (!vibes.length && !memes.length) return "";
  const pills = vibes
    .map((tag) => `<span class="vibe-tag is-vibe" title="相处氛围：${esc(tag)}"><span class="vibe-tag-glyph" aria-hidden="true">✦</span>${esc(tag)}</span>`)
    .concat(
      memes.map((tag) => `<span class="vibe-tag is-meme" title="标志性旧梗：${esc(tag)}"><span class="vibe-tag-glyph" aria-hidden="true">#</span>${esc(tag)}</span>`)
    );
  return `<div class="card-vibe-row" aria-label="熟人相处氛围与标志性旧梗">${pills.join("")}</div>`;
}

function personCardHtml(item) {
  const pickedQuote = pickCardQuoteEntry(item);
  const bandKey = bandClass(item.band);
  const cardBandMod = bandKey ? ` is-${bandKey}` : "";
  const chips = [`<span class="chip band ${bandKey}">${esc(item.band_label)}</span>`];
  if (item.source === "user") {
    chips.push('<span class="chip chip-anchor" title="已手动设定分量">定锚</span>');
  }
  const pendingCount = safeInt(item.pending_review_count);
  if (pendingCount > 0) {
    chips.push(`<span class="chip chip-pending-review" data-card-pending-badge="1" title="有 ${pendingCount} 条待你确认的新印象">待确认 ${pendingCount}</span>`);
  }
  const vibeTagsHtml = renderCardVibeTagsHtml(item);
  // 一张卡代表一个人：这个人要是在多个 bot / 平台下都被记过，点开时
  // 不能再按主行的 bot/平台过滤，不然详情只显示其中一份。
  const spansRows =
    (Array.isArray(item.platforms) ? item.platforms.length : 0) > 1 ||
    (Array.isArray(item.bot_ids) ? item.bot_ids.length : 0) > 1;
  const platform = spansRows ? "" : item.platform || "";
  const botId = spansRows
    ? ""
    : state.botId === BOT_FILTER_EMPTY && !item.bot_id
      ? BOT_FILTER_EMPTY
      : item.bot_id || "";
  const cardAtlasUrl = atlasPersonHref(item.user_id, botId);
  const tone = avatarTone(item.user_id, item.display_name);
  const isRecentActive = item.days_since_last != null && Number(item.days_since_last) < 1;
  const meterWidth = Math.max(6, Math.min(100, Number(item.weight) || 0));
  return `<div class="card${cardBandMod}" role="button" tabindex="0" data-user="${esc(item.user_id)}" data-platform="${esc(platform)}" data-bot="${esc(botId)}" data-band="${esc(item.band || "")}">
    <div class="card-head">
      <span class="avatar" data-tone="${esc(tone)}">${esc(initials(item.display_name))}${isRecentActive ? '<span class="avatar-active-dot" aria-hidden="true"></span>' : ""}</span>
      <div class="who"><div class="name">${esc(item.display_name)}</div><div class="sub">${esc(personCardSubText(item))}</div></div>
      <a class="atlas-link atlas-card-jump" data-atlas-link="1" data-atlas-person="${esc(item.user_id)}" data-atlas-bot="${esc(botId)}" href="${esc(cardAtlasUrl)}" title="在星图中定位" aria-label="在星图中定位"><span class="atlas-glyph" aria-hidden="true">✦</span><span class="sr-only">在星图中定位</span></a>
    </div>
    ${pickedQuote ? `<ul class="memories">${personCardTopHtml(pickedQuote)}</ul>` : ""}
    ${vibeTagsHtml}
    <div class="card-foot">
      <div class="card-tier-group">
        <div class="chips">${chips.join("")}</div>
        <div class="bar" title="分量 ${esc(item.weight)} / 100"><span style="width:${meterWidth}%"></span></div>
      </div>
      <div class="meta" title="${esc(personCardMetaTitle(item))}">${esc(personCardMetaText(item))}</div>
    </div>
  </div>`;
}

function bindCardElements(cards) {
  if (!cards || typeof cards.forEach !== "function") return;
  cards.forEach((card) => {
    if (!card || card._mcCardBound) return;
    card._mcCardBound = true;
    card.addEventListener("click", (ev) => {
      if (ev && ev.target && typeof ev.target.closest === "function" && ev.target.closest("[data-atlas-link]")) return;
      openPerson(card.dataset.user, card.dataset.platform, card.dataset.bot);
    });
    card.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        if (ev.target && typeof ev.target.closest === "function" && ev.target.closest("[data-atlas-link]")) return;
        ev.preventDefault();
        openPerson(card.dataset.user, card.dataset.platform, card.dataset.bot);
      }
    });
  });
}

function refreshPeopleAutoScroll() {
  if (peopleAutoScroll && typeof peopleAutoScroll.refresh === "function") {
    peopleAutoScroll.refresh();
  }
}

function resetPeopleAutoScroll() {
  if (peopleAutoScroll && typeof peopleAutoScroll.reset === "function") {
    peopleAutoScroll.reset();
  }
}

async function fetchPeopleSlice(limit, offset, queryOverride, signal) {
  return request(
    "GET",
    "people",
    personParams({
      q: queryOverride !== undefined ? queryOverride : state.query,
      sort: state.sort,
      limit,
      offset,
    }),
    null,
    signal ? { signal } : undefined
  );
}

async function load(options) {
  const silent = Boolean(options && options.silent);
  if (state.loading && silent) return;
  const ticket = peopleLoadGuard.next();
  const epoch = ++state.loadEpoch;
  state.loading = true;
  state.loadingMore = false;
  state.loadError = "";
  if (!silent) {
    state.items = [];
    state.offset = 0;
    state.hasMore = false;
    resetPeopleAutoScroll();
    loading.hidden = false;
    empty.hidden = true;
    grid.innerHTML = "";
  }
  try {
    const activeQuery = state.query;
    const targetCount = silent ? Math.max(PEOPLE_PAGE_SIZE, state.items.length) : PEOPLE_PAGE_SIZE;
    const collected = [];
    const seen = new Set();
    let fetchedRaw = 0;
    let total = 0;
    let bots = state.bots;
    let captureStatus = state.captureStatus;
    while (fetchedRaw < targetCount) {
      const chunkLimit = Math.min(120, targetCount - fetchedRaw);
      const data = await fetchPeopleSlice(chunkLimit, fetchedRaw, activeQuery, ticket.signal);
      if (epoch !== state.loadEpoch || !peopleLoadGuard.isCurrent(ticket)) return;
      const batch = Array.isArray(data.items) ? data.items : [];
      if (fetchedRaw === 0) {
        total = Number(data.total || batch.length);
        bots = Array.isArray(data.bots) ? data.bots : [];
        if (data.capture_status && typeof data.capture_status === "object") {
          captureStatus = data.capture_status;
        } else if (typeof data.group_capture_mode === "string" && data.group_capture_mode) {
          captureStatus = {
            group_capture_mode: data.group_capture_mode,
            capture_group_messages: true,
            group_capture_enabled: true,
            has_group_records: false,
          };
        }
      } else if (data.total != null && Number.isFinite(Number(data.total))) {
        total = Number(data.total);
      }
      for (const item of batch) {
        const uid = String((item && item.user_id) || "");
        if (uid && seen.has(uid)) continue;
        if (uid) seen.add(uid);
        collected.push(item);
      }
      fetchedRaw += batch.length;
      if (batch.length < chunkLimit || fetchedRaw >= total) break;
    }
    if (epoch !== state.loadEpoch || !peopleLoadGuard.isCurrent(ticket)) return;
    let items = collected;
    let resolvedTotal = Math.max(collected.length, total);
    let resolvedOffset = fetchedRaw;
    let hasMore = resolvedOffset < resolvedTotal && fetchedRaw > 0;
    if (!activeQuery) {
      state.allItems = items.slice();
      state.allTotal = resolvedTotal;
      state.allOffset = resolvedOffset;
      state.allBotId = state.botId;
      state.personIndex = null;
    } else if (!items.length && state.allBotId === state.botId && state.allItems.length > 0 && getSearchEngine()) {
      const pinyinHits = searchPeopleLocally(activeQuery);
      if (pinyinHits.length) {
        items = pinyinHits;
        resolvedTotal = pinyinHits.length;
        resolvedOffset = pinyinHits.length;
        hasMore = false;
      }
    }
    state.items = items;
    state.total = resolvedTotal;
    state.bots = bots;
    state.captureStatus = captureStatus;
    state.offset = resolvedOffset;
    state.hasMore = hasMore;
    state.loadError = "";
    state.loading = false;
    renderSummary();
    renderBandFilters();
    renderCaptureModeNotice();
    renderBotFilter();
    renderGrid();
    refreshPeopleAutoScroll();
  } catch (error) {
    if (isAbortError(error) || epoch !== state.loadEpoch || !peopleLoadGuard.isCurrent(ticket)) return;
    loading.hidden = true;
    state.loadError = String((error && error.message) || error || "无法连接到记忆服务");
    if (!silent || !state.items.length) {
      subtitle.textContent = "暂时连不上记忆服务，数据没有丢失。";
      grid.innerHTML = "";
      empty.hidden = false;
      empty.innerHTML =
        `<h2>暂时连不上记忆服务</h2>` +
        `<p>当前页面未能连接到 AstrBot 后端或页面桥接（${esc(state.loadError)}），并不是记忆被清空。</p>` +
        `<p><button id="retryPeopleLoadBtn" class="btn is-primary" type="button">重新连接</button></p>`;
      if (typeof empty.querySelector === "function") {
        const retryBtn = empty.querySelector("#retryPeopleLoadBtn");
        if (retryBtn && typeof retryBtn.addEventListener === "function") {
          retryBtn.addEventListener("click", () => load());
        }
      }
    }
    toast(`翻记忆失败：${error.message || error}`);
  } finally {
    if (epoch === state.loadEpoch && peopleLoadGuard.isCurrent(ticket)) {
      state.loading = false;
      loading.hidden = true;
      refreshPeopleAutoScroll();
    }
  }
}

async function loadMore() {
  if (state.loading || state.loadingMore || !state.hasMore) return;
  const epoch = state.loadEpoch;
  const reqOffset = state.offset;
  state.loadingMore = true;
  state.loadError = "";
  try {
    const data = await fetchPeopleSlice(PEOPLE_PAGE_SIZE, reqOffset);
    if (epoch !== state.loadEpoch) return;
    const batch = Array.isArray(data.items) ? data.items : [];
    const seen = new Set(state.items.map((item) => String((item && item.user_id) || "")).filter(Boolean));
    const fresh = [];
    for (const item of batch) {
      const uid = String((item && item.user_id) || "");
      if (uid && seen.has(uid)) continue;
      if (uid) seen.add(uid);
      fresh.push(item);
    }
    if (data.total != null && Number.isFinite(Number(data.total))) {
      state.total = Math.max(state.items.length + fresh.length, Number(data.total));
    }
    if (fresh.length) {
      state.items = state.items.concat(fresh);
      const visibleFresh = fresh.filter((item) => matchesBandFilter(item, state.bandFilter));
      if (visibleFresh.length) {
        if (empty && !empty.hidden) {
          renderGrid();
        } else {
          appendGridCards(visibleFresh);
        }
      }
    }
    state.offset = reqOffset + batch.length;
    state.hasMore = state.offset < state.total && batch.length > 0;
    if (!state.query && state.allBotId === state.botId) {
      state.allItems = state.items.slice();
      state.allTotal = state.total;
      state.allOffset = state.offset;
      state.personIndex = null;
    }
    renderSummary();
    renderBandFilters();
  } catch (error) {
    if (epoch !== state.loadEpoch) return;
    state.loadError = error && error.message ? error.message : String(error || "请求失败");
    toast(`加载更多人物失败：${state.loadError}`);
    throw error;
  } finally {
    if (epoch === state.loadEpoch) {
      state.loadingMore = false;
      refreshPeopleAutoScroll();
    }
  }
}

let recoveryTicket = 0;

async function loadRecoveryStatus() {
  const ticket = ++recoveryTicket;
  const node = el("recovery");
  try {
    const payload = await request("GET", "maintenance/summary_status");
    if (ticket !== recoveryTicket) return;
    renderRecoveryStatus(payload && payload.status);
  } catch (_error) {
    if (ticket !== recoveryTicket) return;
    if (node) node.hidden = true;
  }
}

function safeInt(value) {
  const n = Number(value);
  return Number.isFinite(n) ? Math.max(0, Math.round(n)) : 0;
}

function formatWaitDuration(seconds) {
  const value = safeInt(seconds);
  if (value === 0) return "无";
  if (value < 60) return "不足 1 分钟";
  if (value >= 86400) return `${Math.floor(value / 86400)} 天 ${Math.floor((value % 86400) / 3600)} 小时`;
  if (value >= 3600) return `${Math.floor(value / 3600)} 小时 ${Math.floor((value % 3600) / 60)} 分钟`;
  return `${Math.floor(value / 60)} 分钟`;
}

function renderRecoveryStatus(status) {
  const node = el("recovery");
  if (!node || !status || typeof status !== "object") {
    if (node) node.hidden = true;
    return;
  }
  const progress = status.progress && typeof status.progress === "object" ? status.progress : {};
  const originals = status.unbatched && typeof status.unbatched === "object" ? status.unbatched : {};
  const labels = status.wait_labels && typeof status.wait_labels === "object" ? status.wait_labels : {};
  const waitsMap = status.waits && typeof status.waits === "object" ? status.waits : {};
  const waits = Object.keys(labels)
    .filter((key) => safeInt(waitsMap[key]) > 0)
    .map((key) => `${esc(labels[key])} ${safeInt(waitsMap[key])} 批`)
    .join(" · ");
  const blockedWindows = Array.isArray(status.blocked_windows) ? status.blocked_windows : [];
  const blockedCount = Math.max(blockedWindows.length, safeInt((originals.waits || {}).identity));
  const blockedAge = safeInt(status.oldest_blocked_seconds);
  const blockedLine = blockedCount > 0 || blockedAge > 0
    ? `<p>另有 <b>${blockedCount}</b> 个历史窗口因来源身份受阻滞留（最久 ${formatWaitDuration(blockedAge)}），不影响正常对话记忆整理。</p>`
    : "";
  const pendingBatches = safeInt(status.pending_batches);
  const quarantinedBatches = safeInt(progress.quarantined_batches);
  const isIdle = pendingBatches === 0 && blockedCount === 0 && blockedAge === 0 && quarantinedBatches === 0;
  if (node.classList && typeof node.classList.toggle === "function") {
    node.classList.toggle("is-idle", isIdle);
  }
  const summaryHtml = isIdle
    ? `<summary><span class="recovery-dot is-ok" aria-hidden="true"></span><span>整理就绪</span><span class="recovery-sub">0 待处理</span></summary>`
    : `<summary><span class="recovery-dot is-active" aria-hidden="true"></span><span>记忆整理：待处理 <b>${pendingBatches}</b> 批</span></summary>`;
  node.hidden = false;
  node.innerHTML = `${summaryHtml}
    <p>全局状态，包含所有机器人。最老等待 ${formatWaitDuration(status.oldest_wait_seconds)}。
    ${waits || "没有有效待处理批次"}。</p>
    ${blockedLine}
    <p>未分批原文 ${safeInt(originals.events)} 条，下一轮达到条件且身份有效 ${safeInt(originals.eligible_events)} 条。
    正式会话记忆 ${safeInt(progress.adopted_memories)} 条，待审候选 ${safeInt(progress.review_candidates)} 条，隔离批次 ${quarantinedBatches} 批。</p>
    <p>查看状态不会调用模型或通过候选。<a data-console-link href="${esc(pageHref("./legacy.html"))}">在完整控制台查看详细等待原因</a></p>`;
}

function visibleBots() {
  return state.bots.filter((bot) => !isLegacyBotItem(bot) || safeInt(bot.people) > 0);
}

function findLegacyMergeCandidate() {
  const legacyBots = state.bots.filter((bot) => isLegacyBotItem(bot) && safeInt(bot.people) > 0);
  const realBots = state.bots.filter((bot) => !isLegacyBotItem(bot) && safeInt(bot.people) > 0);
  if (!legacyBots.length || !realBots.length) return null;
  const target = realBots[0];
  const legacyPeople = legacyBots.reduce((sum, bot) => sum + safeInt(bot.people), 0);
  return {
    legacyBots,
    legacyPeople,
    sourceBotIds: legacyBots.map((bot) => (bot.bot_id ? bot.bot_id : BOT_FILTER_EMPTY)),
    targetBotId: target.bot_id,
    targetLabel: botOptionLabel(target),
  };
}

async function mergeLegacyBots(button) {
  const candidate = findLegacyMergeCandidate();
  if (!candidate) return;
  if (button) button.disabled = true;
  try {
    const preview = await request("POST", "people/merge-legacy-bots", null, {
      target_bot_id: candidate.targetBotId,
      source_bot_ids: candidate.sourceBotIds,
      dry_run: true,
      confirm: "CONFIRM:/people/merge-legacy-bots",
    });
    const rowsCount = safeInt(preview.affected_weight_rows);
    const peopleCount = safeInt(preview.affected_people);
    const memCount = safeInt(preview.affected_memories);
    const prunedPreview = safeInt(preview.pruned_ghost_rows);
    const mergeRowsCount = Math.max(0, rowsCount - prunedPreview);
    if (!rowsCount && !memCount && !prunedPreview) {
      toast("没有需要归并的历史记录");
      return;
    }
    const confirmBody = prunedPreview > 0 && mergeRowsCount === 0 && memCount === 0
      ? `检测到 ${prunedPreview} 条无记忆空分量记录（0 件事），将直接安全清理而不迁移到「${candidate.targetLabel}」，不会影响任何真实记忆。是否继续？`
      : prunedPreview > 0
        ? `将把 ${peopleCount} 位人物（${mergeRowsCount} 条有效分量记录，${memCount} 条关联记忆）安全归并到「${candidate.targetLabel}」，并自动清理 ${prunedPreview} 条无记忆空分量记录；保留已有手动称呼与较高分量，不删除任何聊天记录。是否继续？`
        : `将把 ${peopleCount} 位人物（${rowsCount} 条分量记录，${memCount} 条关联记忆）安全归并到「${candidate.targetLabel}」，保留已有手动称呼与较高分量，不删除任何聊天记录。是否继续？`;
    const confirmed = await confirmPersonAction(
      "归并历史未归属/旧版来源",
      confirmBody,
      prunedPreview > 0 && mergeRowsCount === 0 && memCount === 0 ? "确认清理" : "确认归并",
    );
    if (!confirmed) return;
    const result = await request("POST", "people/merge-legacy-bots", null, {
      target_bot_id: candidate.targetBotId,
      source_bot_ids: candidate.sourceBotIds,
      dry_run: false,
      confirm: "CONFIRM:/people/merge-legacy-bots",
    });
    const moved = safeInt(result.moved_weight_rows) + safeInt(result.merged_weight_rows);
    const memUpdated = safeInt(result.updated_memories);
    const pruned = safeInt(result.pruned_ghost_rows);
    if (pruned > 0 && moved === 0 && memUpdated === 0) {
      toast(`已清理 ${pruned} 条无记忆空分量记录`);
    } else if (pruned > 0) {
      toast(`已归并 ${moved} 条人物分量、${memUpdated} 条记忆到「${candidate.targetLabel}」，并清理 ${pruned} 条空分量记录`);
    } else {
      toast(`已归并 ${moved} 条人物分量、${memUpdated} 条记忆到「${candidate.targetLabel}」`);
    }
    state.botId = BOT_FILTER_ALL;
    await load();
  } catch (error) {
    toast(`归并失败：${error.message || error}`);
  } finally {
    if (button) button.disabled = false;
  }
}

function renderSummary() {
  const imprint = state.items.filter((item) => item.band === "imprint").length;
  summary.hidden = false;
  const baseText = state.total
    ? `<span>她心里记着 <b>${state.total}</b> 个人${imprint ? `，其中 <b>${imprint}</b> 个是刻骨的` : ""}。</span>`
    : "";
  const candidate = findLegacyMergeCandidate();
  const legacyHtml = candidate
    ? `<span class="legacy-bot-hint">含历史未归属/旧版来源记录（${candidate.legacyBots.map((b) => `${esc(botOptionLabel(b))} ${safeInt(b.people)} 人`).join(" · ")}）<button id="mergeLegacyBotsBtn" class="legacy-bot-btn" type="button">归并到 ${esc(candidate.targetLabel)}</button></span>`
    : "";
  summary.innerHTML = `${baseText}${legacyHtml}`;
  if (candidate && typeof summary.querySelector === "function") {
    const btn = summary.querySelector("#mergeLegacyBotsBtn");
    if (btn && typeof btn.addEventListener === "function") {
      btn.addEventListener("click", () => mergeLegacyBots(btn));
    }
  }
  subtitle.textContent = state.total
    ? "点开任何一个人，都能改她怎么叫、怎么想这个人。"
    : (state.loading ? "正在想…" : "聊得越多，记住的人会自动出现在这里。");
}

function renderCaptureModeNotice() {
  const node = el("captureModeNotice");
  if (!node) return;
  const status = state.captureStatus && typeof state.captureStatus === "object"
    ? state.captureStatus
    : null;
  const shouldShow = Boolean(
    status &&
    String(status.group_capture_mode || "").trim().toLowerCase() === "directed_only" &&
    status.has_group_records === true &&
    status.capture_group_messages !== false &&
    status.group_capture_enabled !== false
  );
  if (!shouldShow) {
    node.hidden = true;
    node.innerHTML = "";
    return;
  }
  const settingsHref = configFieldHref("conversation_memory", "group_capture_mode");
  node.hidden = false;
  node.innerHTML =
    `<div class="capture-mode-main">` +
      `<span class="capture-mode-dot" aria-hidden="true"></span>` +
      `<span class="capture-mode-text">当前群聊采集处于<b>「仅直呼模式」</b>，仅记录 @ 或回复她的发言；可在设置中切为<b>「互动前后滑窗」</b>记录完整群聊语境。</span>` +
    `</div>` +
    `<a id="captureModeSettingsLink" class="capture-mode-link" data-config-module="conversation_memory" data-config-field="group_capture_mode" href="${esc(settingsHref)}">前往设置切换</a>`;
}

const BAND_FILTER_SPECS = [
  { id: "all", label: "全部" },
  { id: "imprint", label: "刻骨" },
  { id: "important", label: "很重要" },
  { id: "familiar", label: "熟悉" },
];

function matchesBandFilter(item, filterKey) {
  const key = String(filterKey || "all");
  if (key === "all") return true;
  const band = String((item && item.band) || "");
  if (key === "imprint") return band === "imprint";
  if (key === "important") return band === "important";
  if (key === "familiar") return band === "close" || band === "familiar";
  return true;
}

function visibleFilteredItems() {
  if (!state.bandFilter || state.bandFilter === "all") return state.items;
  return state.items.filter((item) => matchesBandFilter(item, state.bandFilter));
}

function renderBandFilters() {
  const host = el("bandFilters");
  if (!host) return;
  if (!state.items.length) {
    host.hidden = true;
    host.innerHTML = "";
    return;
  }
  const counts = {
    all: state.total || state.items.length,
    imprint: 0,
    important: 0,
    familiar: 0,
  };
  for (let i = 0; i < state.items.length; i += 1) {
    const band = String((state.items[i] && state.items[i].band) || "");
    if (band === "imprint") counts.imprint += 1;
    else if (band === "important") counts.important += 1;
    else if (band === "close" || band === "familiar") counts.familiar += 1;
  }
  host.hidden = false;
  host.innerHTML = BAND_FILTER_SPECS.map((spec) => {
    const active = state.bandFilter === spec.id;
    const count = counts[spec.id] || 0;
    const zeroCls = spec.id !== "all" && count === 0 ? " is-zero" : "";
    return `<button type="button" class="band-filter-chip${active ? " is-active" : ""}${zeroCls}" data-band="${esc(spec.id)}" aria-pressed="${active ? "true" : "false"}"><span>${esc(spec.label)}</span><span class="band-filter-count">${esc(formatCount(count))}</span></button>`;
  }).join("");
  if (typeof host.querySelectorAll === "function") {
    host.querySelectorAll("[data-band]").forEach((btn) => {
      if (!btn || typeof btn.addEventListener !== "function") return;
      btn.addEventListener("click", () => {
        const nextBand = (btn.dataset && btn.dataset.band) || btn.getAttribute("data-band") || "all";
        if (state.bandFilter === nextBand) return;
        state.bandFilter = nextBand;
        renderBandFilters();
        renderGrid();
      });
    });
  }
}

function renderBotFilter() {
  const bots = visibleBots();
  const wrap = el("botFilterWrap");
  if (bots.length <= 1 && !isBotFiltered()) {
    botFilter.hidden = true;
    if (wrap) wrap.hidden = true;
    return;
  }
  botFilter.hidden = false;
  if (wrap) wrap.hidden = false;
  botFilter.innerHTML = [
    `<option value="${BOT_FILTER_ALL}"${!isBotFiltered() ? " selected" : ""}>所有来源（合并视图）</option>`,
  ].concat(
    bots.map((bot) => {
      const value = botOptionValue(bot);
      const label = botOptionLabel(bot);
      return `<option value="${esc(value)}"${value === state.botId ? " selected" : ""}>${esc(label)}（${safeInt(bot.people)} 人）</option>`;
    }),
  ).join("");
  botFilter.value = isBotFiltered() ? state.botId : BOT_FILTER_ALL;
}

function appendGridCards(items) {
  if (!items || !items.length) return;
  const html = items.map(personCardHtml).join("");
  if (typeof document !== "undefined" && typeof document.createElement === "function" && typeof grid.appendChild === "function") {
    const bucket = document.createElement("div");
    bucket.innerHTML = html;
    const nodes = Array.from(bucket.children || []);
    bindCardElements(nodes);
    for (const card of nodes) grid.appendChild(card);
    return;
  }
  if (typeof grid.insertAdjacentHTML === "function") {
    grid.insertAdjacentHTML("beforeend", html);
  } else {
    grid.innerHTML += html;
  }
  if (typeof grid.querySelectorAll === "function") {
    bindCardElements(grid.querySelectorAll(".card"));
  }
}

function renderGrid() {
  const list = visibleFilteredItems();
  if (!list.length) {
    grid.innerHTML = "";
    const hasBandFilter = Boolean(state.bandFilter && state.bandFilter !== "all");
    const hasQuery = Boolean(state.query || isBotFiltered());
    empty.hidden = false;
    if (hasBandFilter && state.items.length > 0) {
      empty.innerHTML =
        `<h2>当前已载入的名单里还没有这一档的人</h2>` +
        `<p>${state.hasMore ? "可以继续加载更多人物，或者切回全部查看。" : "可以切回全部查看她记得的所有人。"}</p>` +
        `<div class="empty-actions">` +
          `<button id="resetBandFilterBtn" class="empty-action-btn" type="button">查看全部</button>` +
          (state.hasMore ? `<button id="loadMoreBandBtn" class="empty-action-btn" type="button">加载更多再找找</button>` : "") +
        `</div>`;
      if (typeof empty.querySelector === "function") {
        const resetBtn = empty.querySelector("#resetBandFilterBtn");
        if (resetBtn && typeof resetBtn.addEventListener === "function") {
          resetBtn.addEventListener("click", () => {
            state.bandFilter = "all";
            renderBandFilters();
            renderGrid();
          });
        }
        const moreBtn = empty.querySelector("#loadMoreBandBtn");
        if (moreBtn && typeof moreBtn.addEventListener === "function") {
          moreBtn.addEventListener("click", () => { loadMore().catch(() => {}); });
        }
      }
      return;
    }
    empty.innerHTML = hasQuery
      ? "<h2>这个人她还没记住</h2><p>换个名字试试，或者清掉筛选。她只会记住真的聊过的人。</p>"
      : `<h2>她还没记住谁</h2><p>等有人跟她多聊几次，人就会自己长出来。这里不用配置，她本来就在记。</p><p class="dim">想看她把每句话记成了什么？去 <a data-console-link href="${esc(pageHref("./legacy.html"))}">完整控制台</a> 翻记忆库。</p>`;
    return;
  }
  empty.hidden = true;
  grid.innerHTML = list.map(personCardHtml).join("");
  bindCardElements(grid.querySelectorAll(".card"));
}

let drawerRequestSeq = 0;
let drawerAnimSeq = 0;
let drawerCloseTimer = 0;

function openDrawerSurface() {
  clearTimeout(drawerCloseTimer);
  drawerCloseTimer = 0;
  const animSeq = ++drawerAnimSeq;
  const wasClosed = Boolean(drawer.hidden || state.drawerClosing);
  state.drawerClosing = false;
  drawer.hidden = false;
  scrim.hidden = false;
  const hasClassList = Boolean(
    drawer.classList && typeof drawer.classList.add === "function" &&
    scrim.classList && typeof scrim.classList.add === "function"
  );
  if (!hasClassList) return;
  if (wasClosed && !prefersReducedMotionPeople() && typeof requestAnimationFrame === "function") {
    drawer.classList.remove("is-open");
    scrim.classList.remove("is-open");
    if (typeof drawer.offsetWidth === "number") void drawer.offsetWidth;
    requestAnimationFrame(() => {
      if (animSeq !== drawerAnimSeq || drawer.hidden || state.drawerClosing) return;
      drawer.classList.add("is-open");
      scrim.classList.add("is-open");
    });
    return;
  }
  drawer.classList.add("is-open");
  scrim.classList.add("is-open");
}

function closeDrawer() {
  drawerRequestSeq += 1;
  state.selected = null;
  state.selectedScope = { platform: "", bot_id: "" };
  clearTimeout(drawerCloseTimer);
  drawerCloseTimer = 0;
  const animSeq = ++drawerAnimSeq;
  const hasClassList = Boolean(
    drawer.classList && typeof drawer.classList.remove === "function" &&
    scrim.classList && typeof scrim.classList.remove === "function"
  );
  if (!drawer.hidden && hasClassList && !prefersReducedMotionPeople() && typeof requestAnimationFrame === "function") {
    state.drawerClosing = true;
    drawer.classList.remove("is-open");
    scrim.classList.remove("is-open");
    drawerCloseTimer = setTimeout(() => {
      if (animSeq !== drawerAnimSeq) return;
      drawerCloseTimer = 0;
      state.drawerClosing = false;
      drawer.hidden = true;
      scrim.hidden = true;
    }, 210);
    return;
  }
  state.drawerClosing = false;
  if (hasClassList) {
    drawer.classList.remove("is-open");
    scrim.classList.remove("is-open");
  }
  drawer.hidden = true;
  scrim.hidden = true;
}

async function openPerson(userId, platform, botId, options) {
  const opts = options || {};
  const nextPlatform = platform || "";
  const nextBotId = botId || "";
  const prevScope = state.selectedScope || {};
  const sameOpenPerson =
    !drawer.hidden &&
    !state.drawerClosing &&
    state.selected &&
    String(state.selected.user_id || "") === String(userId || "") &&
    (prevScope.platform || "") === nextPlatform &&
    (prevScope.bot_id || "") === nextBotId;
  const silent = Boolean(opts.silent) || sameOpenPerson;
  const preserveScroll = Boolean(opts.preserveScroll || silent);
  const prevScrollTop = preserveScroll ? (drawer.scrollTop || 0) : 0;
  const activeEl = silent && typeof document !== "undefined" ? document.activeElement : null;
  const prevActiveId =
    activeEl && activeEl.id && typeof drawer.contains === "function" && drawer.contains(activeEl)
      ? activeEl.id
      : "";
  const eraseInputEl = silent ? el("eraseConfirmInput") : null;
  const prevEraseDraft = eraseInputEl ? (eraseInputEl.value || "") : "";

  const reqSeq = drawerRequestSeq + 1;
  drawerRequestSeq = reqSeq;
  openDrawerSurface();
  if (!silent) {
    state.drawerMemoryFilter = "all";
    drawerBody.innerHTML = `<p class="loading">正在翻开她的记忆…</p>`;
    drawer.scrollTop = 0;
  }
  // 记住这次是从哪个范围点开的：合并卡点开时是空的，表示「这个人」，
  // 后续改分量、擦除都该按人算，而不是按详情回填的某个平台。
  state.selectedScope = { platform: nextPlatform, bot_id: nextBotId };
  try {
    const data = await request("GET", "person", { user_id: userId, platform: nextPlatform, bot_id: nextBotId });
    if (reqSeq !== drawerRequestSeq || drawer.hidden || state.drawerClosing) return;
    state.selected = data;
    renderDrawer(data);
    if (silent && prevEraseDraft) {
      const nextErase = el("eraseConfirmInput");
      if (nextErase) nextErase.value = prevEraseDraft;
    }
    if (preserveScroll) {
      drawer.scrollTop = prevScrollTop;
    }
    if (prevActiveId) {
      const nextActive = el(prevActiveId);
      if (nextActive && !nextActive.disabled && typeof nextActive.focus === "function") {
        try { nextActive.focus({ preventScroll: true }); } catch (_) { nextActive.focus(); }
      }
    }
  } catch (error) {
    if (reqSeq !== drawerRequestSeq || drawer.hidden || state.drawerClosing) return;
    if (silent) {
      toast(`没刷新上：${error.message || error}`);
      return;
    }
    drawerBody.innerHTML = `<p class="loading">翻不开了：${esc(error.message || error)}</p>`;
  }
}

function personScope() {
  const scope = state.selectedScope || {};
  return { platform: scope.platform || "", bot_id: scope.bot_id || "" };
}

function weightText(weight) {
  const value = Number(weight) || 0;
  return value >= 85 ? "刻骨的人" : value >= 65 ? "很重要的人" : value >= 45 ? "亲近的人" : value >= 25 ? "熟人" : value >= 10 ? "认识的人" : "路过的人";
}

const MEMORY_TYPE_LABELS = {
  conversation_summary: "对话摘要",
  assertion: "长期断言",
  user_preference: "个人偏好",
  user_habit: "个人习惯",
  user_profile: "个人画像",
  relationship_claim: "关系印记",
  important_event: "重要事件",
  manual_memory: "显式记住",
  explicit_memory: "显式记住",
};

function memoryTypeLabel(rawType) {
  const key = String(rawType || "").trim();
  return MEMORY_TYPE_LABELS[key] || key || "记忆";
}

function isSharedGroupMemoryItem(item) {
  if (!item || typeof item !== "object") return false;
  if (typeof item.is_shared_group === "boolean") return item.is_shared_group;
  const role = String(item.link_role || "subject");
  return role === "fact_subject" || role === "participant";
}

function memoryOriginBadgesHtml(item) {
  const role = String((item && item.link_role) || "subject");
  const scope = String((item && item.scope) || "");
  const groupName = String((item && item.group_name) || "").trim();
  const groupLabel = groupName ? `群聊 · ${groupName}` : "群聊";
  const badges = [];
  if (role === "fact_subject") {
    badges.push(`<span class="mem-badge mem-badge--group">${esc(groupLabel)}</span>`);
    badges.push(`<span class="mem-badge mem-badge--fact">群聊事实</span>`);
  } else if (role === "participant") {
    badges.push(`<span class="mem-badge mem-badge--group">${esc(groupLabel)}</span>`);
    badges.push(`<span class="mem-badge mem-badge--participant">共同聊过</span>`);
  } else if (item && item.memory_type === "assertion") {
    badges.push(`<span class="mem-badge mem-badge--assertion">断言</span>`);
    if (scope === "group") {
      badges.push(`<span class="mem-badge mem-badge--group">${esc(groupLabel)}</span>`);
    } else {
      badges.push(`<span class="mem-badge mem-badge--private">私聊</span>`);
    }
  } else if (scope === "group") {
    badges.push(`<span class="mem-badge mem-badge--group">${esc(groupLabel)}</span>`);
  } else {
    badges.push(`<span class="mem-badge mem-badge--private">私聊</span>`);
  }
  return `<div class="mem-origin-row">${badges.join("")}</div>`;
}

function drawerMemoryItemHtml(item) {
  const tier = item.tier === "imprint" ? "刻骨" : item.tier === "important" ? "重要" : "普通";
  const role = String(item.link_role || "subject");
  const excerpt = String(item.fact_excerpt || "").trim();
  const content = String(item.content || "").trim();
  const sharedGroup = isSharedGroupMemoryItem(item);
  const showExcerpt = role === "fact_subject" && Boolean(excerpt);
  const showFullSummary = showExcerpt && Boolean(content) && content !== excerpt;
  const bodyHtml = showExcerpt
    ? `<div class="text fact-excerpt">${esc(excerpt)}</div>${
      showFullSummary
        ? `<details class="summary-fold"><summary>展开完整群聊摘要</summary><div class="summary-full">${esc(content)}</div></details>`
        : ""
    }`
    : `<div class="text">${esc(item.content)}</div>`;
  const forgetTitle = sharedGroup
    ? "仅解除此人与该群聊记录的关联，不影响群里其他人"
    : "把这条记忆放轻，不再主动想起";
  return `<li class="mem-item${sharedGroup ? " mem-item--group" : ""}" data-mem-scope="${sharedGroup ? "group" : "direct"}">
    ${memoryOriginBadgesHtml(item)}
    ${bodyHtml}
    <div class="line"><span>${esc(tier)}</span><span>·</span><span>${esc(memoryTypeLabel(item.memory_type))}</span><span>·</span><span>${esc(item.occurred_at || "")}</span>
      <button type="button" data-forget="${esc(item.id)}" data-shared-group="${sharedGroup ? "1" : "0"}" title="${esc(forgetTitle)}">让她忘掉这条</button>
    </div>
  </li>`;
}

function renderDrawerMemoryList(data) {
  const memories = Array.isArray(data.memories) ? data.memories : [];
  const activeFilter = state.drawerMemoryFilter || "all";
  const filtered = activeFilter === "direct"
    ? memories.filter((item) => !isSharedGroupMemoryItem(item))
    : activeFilter === "group"
      ? memories.filter((item) => isSharedGroupMemoryItem(item))
      : memories;
  if (!filtered.length) {
    const emptyMsg = activeFilter === "group"
      ? "这个筛选项下还没有群聊记录。"
      : activeFilter === "direct"
        ? "这个筛选项下还没有私聊或断言记录。"
        : "她还没给这个人写下什么。";
    return `<li class="mem-empty"><div class="text">${esc(emptyMsg)}</div></li>`;
  }
  return filtered.map(drawerMemoryItemHtml).join("");
}

function privateCardOptions(data) {
  const options = data.private_card_options;
  if (!Array.isArray(options) || !options.length) return "";
  const rows = options.map((option, index) => {
    const status = option.active ? "共用中" : option.created_at ? "映射已停用" : "可共用";
    const target = option.display_name || option.target_user;
    const label = option.created_at ? "解除共用" : "共用私聊主卡";
    const fields = [
      option.address && "称呼 " + option.address,
      option.relation && "关系 " + option.relation,
      option.weight != null && "分量 " + option.weight,
    ].filter(Boolean).join(" · ");
    return `<div class="block">
      <h3>私聊主卡 · ${esc(status)}</h3>
      <p class="tip">${esc(option.source_platform || "旧平台")} → ${esc(target)}（${esc(option.target_platform || "旧平台")} / ${esc(option.target_user)}）</p>
      <p class="tip">Bot ${esc(option.bot_id)} · ${esc(fields)}</p>
      <div class="actions"><button type="button" class="quiet" data-card-link="${index}">${label}</button></div>
    </div>`;
  });
  return rows.join("");
}

async function changePrivateCard(data, button) {
  const item = data.private_card_options[Number(button.dataset.cardLink)];
  if (!item || state.selected !== data || button.disabled) return;
  const unlink = Boolean(item.created_at);
  const label = unlink ? "解除共用" : "确认共用";
  const detail = unlink
    ? "下次私聊将使用原账号的档案和分量。"
    : "系统将先备份数据库。此后旧账号的私聊使用主卡的称呼、关系和分量。群聊、记忆正文与读取权限沿用各自设置。";
  const summary = `${item.source_platform || "旧平台"} / ${data.user_id} → ${item.target_platform || "旧平台"} / ${item.target_user}（Bot ${item.bot_id}）。`;
  const confirmed = await confirmPersonAction("私聊人物卡", summary + detail, label);
  if (!confirmed || state.selected !== data) return;
  button.disabled = true;
  try {
    await request("POST", "person/card-link", null, {
      user_id: data.user_id,
      source_id: item.source_id,
      target_id: item.target_id,
      bot_id: item.bot_id,
      action: unlink ? "unlink" : "link",
      confirm: "CONFIRM:/person/card-link",
    });
    toast(unlink ? "已解除私聊主卡共用" : "已共用私聊主卡");
    if (state.selected === data && !drawer.hidden && !state.drawerClosing) {
      const scope = personScope();
      await openPerson(data.user_id, scope.platform, scope.bot_id, { silent: true });
    }
  } catch (error) {
    toast(error.message || "未能更改私聊主卡");
  } finally {
    button.disabled = false;
  }
}

const PENDING_REVIEW_DIM_LABELS = {
  social_vibe: "相处氛围",
  recurring_memes: "标志性旧梗",
  user_preference: "个人偏好",
  user_habit: "生活习惯",
  user_profile: "人物印象",
  personality: "性格特质",
  relationship: "关系印象",
  fact: "待确认事实",
  assertion: "待确认断言",
};

function pendingReviewDimLabel(item) {
  if (!item || typeof item !== "object") return "新印象";
  const explicit = String(item.dimension_label || "").trim();
  if (explicit) return explicit;
  const dim = String(item.dimension || item.kind || "").trim().toLowerCase();
  return PENDING_REVIEW_DIM_LABELS[dim] || (dim || "新印象");
}

function formatPendingConfidence(val) {
  const n = Number(val);
  if (!Number.isFinite(n) || n <= 0) return "";
  const pct = n <= 1.0001 ? Math.round(n * 100) : Math.round(n);
  return `置信度 ${Math.max(1, Math.min(100, pct))}%`;
}

function renderPendingReviewBarHtml(data) {
  const items = Array.isArray(data && data.pending_review)
    ? data.pending_review.filter((it) => it && typeof it === "object" && String(it.id || "").trim())
    : [];
  // Zero-Clutter Rule: 0 pending items => render NOTHING (0 ghost DOM).
  if (!items.length) return "";
  const rows = items.map((item) => {
    const id = String(item.id || "").trim();
    const kind = String(item.kind || "memory").trim();
    const dimText = pendingReviewDimLabel(item);
    const confText = formatPendingConfidence(item.confidence);
    const occurred = String(item.occurred_at || "").trim();
    const evidence = String(item.evidence_preview || "").trim();
    return `<li class="pending-review-item" data-review-item="${esc(id)}" data-review-kind="${esc(kind)}">
      <div class="pr-item-inner">
        <div class="pr-item-meta">
          <span class="pr-dim-badge">${esc(dimText)}</span>
          ${confText ? `<span class="pr-conf-pill">${esc(confText)}</span>` : ""}
          ${occurred ? `<span class="pr-time">${esc(occurred.slice(0, 16).replace("T", " "))}</span>` : ""}
        </div>
        <div class="pr-item-content">${esc(String(item.content || "").trim())}</div>
        ${evidence ? `<div class="pr-item-evidence">来源摘录：${esc(evidence)}</div>` : ""}
        <div class="pr-item-actions">
          <button type="button" class="pr-btn pr-btn--approve" data-review-action="approve" data-review-id="${esc(id)}" data-review-kind="${esc(kind)}">确认记下</button>
          <button type="button" class="pr-btn pr-btn--dismiss" data-review-action="dismiss" data-review-id="${esc(id)}" data-review-kind="${esc(kind)}">忽略</button>
        </div>
      </div>
    </li>`;
  }).join("");
  return `<section class="pending-review-bar" id="pendingReviewBar" aria-label="待你确认的新印象">
    <div class="pr-head">
      <div class="pr-head-title">
        <span class="pr-dot" aria-hidden="true"></span>
        <h3>待你确认的新印象</h3>
        <span class="pr-count-badge" id="pendingReviewCount">${items.length} 条</span>
      </div>
      <p class="pr-subtitle">她从最近聊天里感应到一些把握还不够高的新印象，确认后才会正式记进档案。</p>
    </div>
    <ul class="pending-review-list" id="pendingReviewList">${rows}</ul>
  </section>`;
}

function renderDrawerVibeBlockHtml(data) {
  const profile = data && data.profile && typeof data.profile === "object" ? data.profile : {};
  const vibes = normalizeProfileTagList(
    Array.isArray(data && data.social_vibe) ? data.social_vibe : profile.social_vibe
  );
  const memes = normalizeProfileTagList(
    Array.isArray(data && data.recurring_memes) ? data.recurring_memes : profile.recurring_memes
  );
  if (!vibes.length && !memes.length) return "";
  return `<div class="block person-vibe-block" id="personVibeBlock">
    <h3>熟人相处氛围与标志性旧梗</h3>
    ${vibes.length ? `<div class="vibe-group">
      <span class="vibe-group-label">相处氛围</span>
      <div class="vibe-tags">${vibes.map((t) => `<span class="vibe-tag is-vibe"><span class="vibe-tag-glyph" aria-hidden="true">✦</span>${esc(t)}</span>`).join("")}</div>
    </div>` : ""}
    ${memes.length ? `<div class="vibe-group">
      <span class="vibe-group-label">标志性旧梗</span>
      <div class="vibe-tags">${memes.map((t) => `<span class="vibe-tag is-meme"><span class="vibe-tag-glyph" aria-hidden="true">#</span>${esc(t)}</span>`).join("")}</div>
    </div>` : ""}
  </div>`;
}

function syncPersonPendingCountInGrid(userId, nextCount) {
  const uid = String(userId || "");
  if (!uid) return;
  const count = Math.max(0, safeInt(nextCount));
  [state.items, state.allItems].forEach((arr) => {
    if (!Array.isArray(arr)) return;
    for (let i = 0; i < arr.length; i += 1) {
      if (arr[i] && String(arr[i].user_id || "") === uid) {
        arr[i].pending_review_count = count;
      }
    }
  });
  if (!grid || typeof grid.querySelectorAll !== "function") return;
  grid.querySelectorAll(".card").forEach((cardEl) => {
    if (!cardEl || cardEl.dataset?.user !== uid) return;
    const existing = cardEl.querySelector?.("[data-card-pending-badge]");
    if (count <= 0) {
      if (existing && existing.parentNode) existing.parentNode.removeChild(existing);
    } else if (existing) {
      existing.textContent = `待确认 ${count}`;
      existing.setAttribute("title", `有 ${count} 条待你确认的新印象`);
    }
  });
}

function renderDrawer(data) {
  const profile = data.profile && typeof data.profile === "object" ? data.profile : {};
  const weight = data.weight && typeof data.weight === "object" ? data.weight : {};
  const memories = Array.isArray(data.memories) ? data.memories : [];
  const name = data.display_name || data.user_id;
  const chips = [`<span class="chip band ${bandClass(weight.band)}">${esc(weight.band_label || weightText(weight.weight))}</span>`];
  if (profile.relation_label) chips.push(`<span class="chip">${esc(profile.relation_label)}</span>`);
  const directCount = Number.isFinite(Number(data.direct_count))
    ? Number(data.direct_count)
    : memories.filter((item) => !isSharedGroupMemoryItem(item)).length;
  const groupCount = Number.isFinite(Number(data.group_count))
    ? Number(data.group_count)
    : memories.filter((item) => isSharedGroupMemoryItem(item)).length;
  const totalCount = Number(data.total) || memories.length;
  const activeFilter = groupCount > 0 ? (state.drawerMemoryFilter || "all") : "all";
  if (groupCount === 0) state.drawerMemoryFilter = "all";
  const filterBarHtml = groupCount > 0
    ? `<div class="mem-filter-bar" role="group" aria-label="按来源筛选记忆">
        <button type="button" class="mem-filter-pill${activeFilter === "all" ? " is-active" : ""}" data-mem-filter="all" aria-pressed="${activeFilter === "all" ? "true" : "false"}">全部 <span>${totalCount}</span></button>
        <button type="button" class="mem-filter-pill${activeFilter === "direct" ? " is-active" : ""}" data-mem-filter="direct" aria-pressed="${activeFilter === "direct" ? "true" : "false"}">私聊 / 断言 <span>${directCount}</span></button>
        <button type="button" class="mem-filter-pill${activeFilter === "group" ? " is-active" : ""}" data-mem-filter="group" aria-pressed="${activeFilter === "group" ? "true" : "false"}">群聊记录 <span>${groupCount}</span></button>
      </div>`
    : "";
  const memoryItems = renderDrawerMemoryList(data);
  const atlasUrl = atlasPersonHref(data.user_id, personScope().bot_id || "");
  const drawerTone = avatarTone(data.user_id, name);
  const pendingReviewHtml = renderPendingReviewBarHtml(data);
  const vibeBlockHtml = renderDrawerVibeBlockHtml(data);
  drawerBody.innerHTML = `
    <div class="person-head">
      <span class="avatar" data-tone="${esc(drawerTone)}">${esc(initials(name))}</span>
      <div><h2>${esc(name)}</h2><div class="sub">${esc(data.user_id)}${data.platform ? ` · ${esc(data.platform)}` : ""}</div></div>
    </div>
    <div class="chips">${chips.join("")}<a class="atlas-link" id="openAtlasPersonLink" data-atlas-link="1" data-atlas-person="${esc(data.user_id)}" data-atlas-bot="${esc(personScope().bot_id || "")}" href="${esc(atlasUrl)}" title="在记忆星图中查看 TA 的关系脉络">在记忆星图中查看脉络 ↗</a></div>
    ${pendingReviewHtml}
    ${privateCardOptions(data)}
    ${vibeBlockHtml}
    <div class="block">
      <h3>她心里的分量</h3>
      <div class="weight-row">
        <input id="weightInput" type="range" min="0" max="100" step="1" value="${Math.max(0, Math.min(100, Number(weight.weight) || 0))}" />
        <span id="weightValue" class="weight-value">${Number(weight.weight) || 0} · ${esc(weightText(weight.weight))}</span>
      </div>
      <p class="tip">这是她私下掂量的，不会挂在嘴边。你觉得不对，就直接改，她会记住你的判断。</p>
    </div>
    <div class="block">
      <h3>她怎么称呼这个人</h3>
      <div class="form">
        <div class="row"><label for="addressInput">称呼</label><input id="addressInput" type="text" maxlength="40" placeholder="比如：阿哲、老板、他" value="${esc(profile.relation_address || "")}" /></div>
        <div class="row"><label for="relationInput">关系</label><input id="relationInput" type="text" maxlength="40" placeholder="比如：恋人、老同学、同事" value="${esc(profile.relation_label || "")}" /></div>
        <div class="row"><label for="noteInput">备注</label><input id="noteInput" type="text" maxlength="80" placeholder="只准叫他名字之类" value="${esc(profile.relation_note || "")}" /></div>
      </div>
      <div class="actions">
        <button id="saveBtn" class="primary" type="button">记住这些</button>
        <button id="resetWeightBtn" class="quiet" type="button">分量交还给她自己算</button>
      </div>
    </div>
    <div class="block">
      <h3>她记得这个人的事（${totalCount} 条）</h3>
      ${filterBarHtml}
      <ul id="drawerMemoryList" class="detail-list">${memoryItems}</ul>
      <p class="tip">${groupCount > 0
        ? "私聊/断言点击「让她忘掉这条」会把这条放轻（不再主动想起）；群聊记录则会仅解绑 TA 的关联，绝不影响其他群友。"
        : "「让她忘掉这条」只是把这条放轻（不再主动想起），原文还在记忆库里，随时能翻回来。"}</p>
    </div>
    <div class="block danger">
      <h3>擦掉这个人</h3>
      <p class="tip">会把她对 ${esc(name)} 的分量、称呼、关系、备注和相关记忆一起删掉，删了找不回来（共享群聊摘要仅解除与 TA 的关联，不影响其他群友）。要是只想让她少提，用上面「让她忘掉这条」就够了。</p>
      <div class="form">
        <div class="row"><label for="eraseConfirmInput">确认词</label><input id="eraseConfirmInput" type="text" placeholder="输入：擦掉" autocomplete="off" /></div>
      </div>
      <div class="actions">
        <button id="erasePersonBtn" class="danger" type="button">擦掉这个人的一切</button>
      </div>
      <p id="eraseHint" class="tip" hidden></p>
    </div>
  `;
  const weightInput = el("weightInput");
  const weightValue = el("weightValue");
  weightInput.addEventListener("input", () => {
    weightValue.textContent = `${weightInput.value} · ${weightText(weightInput.value)}`;
  });
  drawerBody.querySelectorAll("[data-review-action]").forEach((button) => {
    button.addEventListener("click", async () => {
      if (state.selected !== data || button.disabled) return;
      const reviewId = String(button.dataset.reviewId || "").trim();
      const action = button.dataset.reviewAction === "dismiss" ? "dismiss" : "approve";
      const kind = String(button.dataset.reviewKind || "memory").trim();
      if (!reviewId) return;
      const itemEl = typeof button.closest === "function" ? button.closest("[data-review-item]") : null;
      const barEl = el("pendingReviewBar");
      const actionBtns = itemEl && typeof itemEl.querySelectorAll === "function"
        ? Array.from(itemEl.querySelectorAll("[data-review-action]"))
        : [button];
      actionBtns.forEach((b) => { b.disabled = true; });

      const reduced = prefersReducedMotionPeople();
      if (itemEl && itemEl.style && !reduced) {
        const measured = itemEl.scrollHeight || itemEl.offsetHeight || 0;
        if (measured > 0) itemEl.style.maxHeight = `${measured}px`;
        if (typeof itemEl.offsetHeight === "number") void itemEl.offsetHeight;
        if (itemEl.classList) itemEl.classList.add("is-collapsing");
        itemEl.style.maxHeight = "0px";
      } else if (itemEl && itemEl.classList) {
        itemEl.classList.add("is-collapsing");
      }

      try {
        const res = await request("POST", "person/pending-review", null, {
          id: reviewId,
          action,
          kind,
          user_id: data.user_id,
        });
        if (state.selected !== data) return;
        const listArr = Array.isArray(data.pending_review) ? data.pending_review : [];
        const resolvedIdx = listArr.findIndex((it) => String(it && it.id || "") === reviewId);
        const resolvedItem = resolvedIdx >= 0 ? listArr[resolvedIdx] : null;
        if (resolvedIdx >= 0) listArr.splice(resolvedIdx, 1);
        const remaining = res && Number.isFinite(Number(res.remaining_count))
          ? Math.max(0, Math.min(listArr.length, Number(res.remaining_count)))
          : listArr.length;
        syncPersonPendingCountInGrid(data.user_id, remaining);

        if (action === "approve" && resolvedItem && resolvedItem.content) {
          const dim = String(resolvedItem.dimension || "").trim().toLowerCase();
          const contentVal = String(resolvedItem.content || "").trim();
          if (dim === "social_vibe" || dim === "recurring_memes") {
            const arr = Array.isArray(data[dim]) ? data[dim] : (data[dim] = []);
            if (contentVal && !arr.includes(contentVal)) arr.push(contentVal);
            const existingVibe = el("personVibeBlock");
            const nextVibeHtml = renderDrawerVibeBlockHtml(data);
            if (existingVibe && nextVibeHtml) {
              existingVibe.outerHTML = nextVibeHtml;
            } else if (!existingVibe && nextVibeHtml && drawerBody && typeof drawerBody.querySelector === "function") {
              const firstBlock = drawerBody.querySelector(".block");
              if (firstBlock && typeof firstBlock.insertAdjacentHTML === "function") {
                firstBlock.insertAdjacentHTML("beforebegin", nextVibeHtml);
              }
            }
          }
        }

        const finishDomRemoval = () => {
          if (itemEl && itemEl.parentNode) itemEl.parentNode.removeChild(itemEl);
          const countNode = el("pendingReviewCount");
          if (listArr.length <= 0) {
            if (barEl && barEl.parentNode) barEl.parentNode.removeChild(barEl);
          } else if (countNode) {
            countNode.textContent = `${listArr.length} 条`;
          }
        };
        if (reduced) {
          finishDomRemoval();
        } else {
          setTimeout(finishDomRemoval, 240);
        }
        toast(action === "approve" ? "已确认记下这条新印象" : "已忽略这条待确认印象");
      } catch (error) {
        if (itemEl) {
          if (itemEl.classList) itemEl.classList.remove("is-collapsing");
          if (itemEl.style) itemEl.style.maxHeight = "";
        }
        actionBtns.forEach((b) => { b.disabled = false; });
        toast(`操作没成功，已恢复：${error && error.message ? error.message : String(error || "请稍后重试")}`);
      }
    });
  });
  drawerBody.querySelectorAll("[data-card-link]").forEach((button) => {
    button.addEventListener("click", () => changePrivateCard(data, button));
  });
  el("saveBtn").addEventListener("click", savePerson);
  el("resetWeightBtn").addEventListener("click", resetWeight);
  el("erasePersonBtn").addEventListener("click", erasePerson);
  el("eraseConfirmInput").addEventListener("keydown", (event) => {
    if (event && (event.isComposing || event.keyCode === 229)) return;
    if (event.key === "Enter") erasePerson();
  });
  function bindForgetButtons() {
    drawerBody.querySelectorAll("[data-forget]").forEach((button) => {
      button.addEventListener("click", () =>
        forgetMemory(button.dataset.forget, button.dataset.sharedGroup === "1")
      );
    });
  }
  bindForgetButtons();
  drawerBody.querySelectorAll("[data-mem-filter]").forEach((pill) => {
    pill.addEventListener("click", () => {
      const next = pill.dataset.memFilter || "all";
      if (state.drawerMemoryFilter === next) return;
      state.drawerMemoryFilter = next;
      drawerBody.querySelectorAll("[data-mem-filter]").forEach((btn) => {
        const active = btn.dataset.memFilter === next;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-pressed", active ? "true" : "false");
      });
      const list = el("drawerMemoryList");
      if (list) {
        list.innerHTML = renderDrawerMemoryList(data);
        bindForgetButtons();
      }
    });
  });
}

async function savePerson() {
  const data = state.selected;
  if (!data) return;
  const weight = Number(el("weightInput").value);
  const scope = personScope();
  const payload = {
    user_id: data.user_id,
    platform: scope.platform,
    bot_id: scope.bot_id,
    weight,
    // 危险路由的确认口令：后端按 CONFIRM:<route> 校验。
    confirm: "CONFIRM:/person/weight",
  };
  const profile = data.profile || {};
  for (const [field, inputId] of [["address", "addressInput"], ["label", "relationInput"], ["note", "noteInput"]]) {
    const value = el(inputId).value.trim();
    if (value !== (profile[`relation_${field}`] || "")) payload[field] = value;
  }
  try {
    await request("POST", "person/weight", null, payload);
    toast("记住了");
    if (state.query) { state.allItems = []; state.personIndex = null; }
    await Promise.all([
      load({ silent: true }),
      openPerson(data.user_id, scope.platform, scope.bot_id, { silent: true, preserveScroll: true }),
    ]);
  } catch (error) {
    toast(`没存上：${error.message || error}`);
  }
}

async function resetWeight() {
  const data = state.selected;
  if (!data) return;
  const scope = personScope();
  try {
    await request("POST", "person/weight", null, { user_id: data.user_id, platform: scope.platform, bot_id: scope.bot_id, weight: null, confirm: "CONFIRM:/person/weight" });
    toast("分量交回给她自己算");
    if (state.query) { state.allItems = []; state.personIndex = null; }
    await Promise.all([
      load({ silent: true }),
      openPerson(data.user_id, scope.platform, scope.bot_id, { silent: true, preserveScroll: true }),
    ]);
  } catch (error) {
    toast(`没改成功：${error.message || error}`);
  }
}

function confirmPersonAction(title, message, confirmLabel, danger = false) {
  const dialog = el("personConfirm");
  if (dialog.open) return Promise.resolve(false);
  el("personConfirmTitle").textContent = title;
  el("personConfirmMessage").textContent = message;
  const action = el("personConfirmAction");
  action.textContent = confirmLabel;
  action.className = danger ? "danger" : "primary";
  dialog.returnValue = "";
  dialog.showModal();
  el("personConfirmCancel").focus();
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), { once: true });
  });
}

async function erasePerson() {
  const data = state.selected;
  if (!data) return;
  const hint = el("eraseHint");
  // 第一步：输入确认词；第二步：再确认一次。两道都过了才真的删。
  const typed = (el("eraseConfirmInput").value || "").trim();
  if (typed !== "擦掉") {
    hint.hidden = false;
    hint.textContent = "还差一步：在确认词里输入「擦掉」，才会真的删。";
    el("eraseConfirmInput").focus();
    return;
  }
  const name = data.display_name || data.user_id;
  const scope = personScope();
  const confirmed = await confirmPersonAction(
    "擦掉这个人的一切",
    `擦掉「${name}」后，分量、称呼和记得的事都无法恢复。`,
    "擦掉",
    true,
  );
  if (state.selected !== data) return;
  hint.hidden = false;
  if (!confirmed) {
    hint.textContent = "好，那就先不擦。";
    return;
  }
  hint.textContent = "正在擦，别关面板…";
  try {
    await request("POST", "person/erase", null, {
      user_id: data.user_id,
      platform: scope.platform,
      bot_id: scope.bot_id,
      confirm: `ERASE:${data.user_id}`,
    });
    toast(`已经把「${name}」擦掉了`);
    state.allItems = [];
    state.personIndex = null;
    closeDrawer();
    await load();
  } catch (error) {
    hint.textContent = `没擦成：${error.message || error}`;
    toast("没擦成，她还记得这个人");
  }
}

async function forgetMemory(memoryId, isSharedGroup) {
  if (!memoryId) return;
  const data = state.selected;
  const scope = personScope();
  if (isSharedGroup && data && data.user_id) {
    const confirmed = await confirmPersonAction(
      "从 TA 的档案解绑这条群聊记录",
      "只会解除这条群聊摘要与 TA 的关联，不会影响群里其他成员看到的记忆，也不会再被自动重新关联。",
      "解除关联",
    );
    if (!confirmed || state.selected !== data) return;
    try {
      await request("POST", "person/unlink", null, {
        user_id: data.user_id,
        memory_id: memoryId,
        bot_id: scope.bot_id,
      });
      toast("已从 TA 的档案中解绑（不影响群里其他人）");
      await Promise.all([
        load({ silent: true }),
        openPerson(data.user_id, scope.platform, scope.bot_id, { silent: true, preserveScroll: true }),
      ]);
    } catch (error) {
      toast(`没解绑成：${error.message || error}`);
    }
    return;
  }
  const confirmed = await confirmPersonAction(
    "放轻记忆",
    "她以后不会再主动想起这条，仍可在控制台查看原文。",
    "放轻记忆",
  );
  if (!confirmed || state.selected !== data) return;
  try {
    await request("POST", "memory/update", null, { id: memoryId, durability: "short" });
    toast("这条放轻了");
    if (data) await openPerson(data.user_id, scope.platform, scope.bot_id, { silent: true, preserveScroll: true });
  } catch (error) {
    toast(`没改成：${error.message || error}`);
  }
}

let searchTimer = null;
let searchComposing = false;
function applyPeopleSearch() {
  state.query = search.value.trim();
  if (!state.query && state.allBotId === state.botId && state.allItems.length > 0) {
    peopleLoadGuard.abort();
    state.loadEpoch += 1;
    state.loading = false;
    loading.hidden = true;
    state.items = state.allItems.slice();
    state.total = state.allTotal;
    state.offset = Math.max(state.allItems.length, state.allOffset || 0);
    state.hasMore = state.offset < state.total;
    state.loadError = "";
    renderSummary();
    renderBandFilters();
    renderGrid();
    refreshPeopleAutoScroll();
    return;
  }
  if (state.query && canUseLocalPeopleSearch()) {
    peopleLoadGuard.abort();
    state.loadEpoch += 1;
    state.loading = false;
    loading.hidden = true;
    const matched = searchPeopleLocally(state.query);
    state.items = matched;
    state.total = matched.length;
    state.offset = matched.length;
    state.hasMore = false;
    state.loadError = "";
    renderSummary();
    renderBandFilters();
    renderGrid();
    refreshPeopleAutoScroll();
    return;
  }
  load();
}
function schedulePeopleSearch() {
  clearTimeout(searchTimer);
  const delay = canUseLocalPeopleSearch() ? 90 : 260;
  searchTimer = setTimeout(applyPeopleSearch, delay);
}
const peopleSearchIme = createPeopleImeState();
search.addEventListener("compositionstart", () => {
  searchComposing = true;
  markPeopleImeStart(peopleSearchIme);
  clearTimeout(searchTimer);
});
search.addEventListener("compositionend", () => {
  searchComposing = false;
  markPeopleImeEnd(peopleSearchIme);
  schedulePeopleSearch();
});
search.addEventListener("input", (event) => {
  if (isPeopleImeEvent(event, peopleSearchIme)) return;
  schedulePeopleSearch();
});
search.addEventListener("keydown", (event) => {
  if (isPeopleImeEvent(event, peopleSearchIme)) return;
  if (event && event.key === "Enter") {
    clearTimeout(searchTimer);
    applyPeopleSearch();
  }
});

/* ============================================================
   全站统一双模态命令面板（Ctrl+K / Cmd+K / / 快捷键 + 顶栏入口）
   与 legacy.html 共用 search-engine.js 单一真相源 + /search/unified 实时联邦检索
   ============================================================ */
const PEOPLE_SEARCH_SCOPES = [
  { id: "all", label: "全部" },
  { id: "config", label: "配置与设置" },
  { id: "memory", label: "记忆内容" },
  { id: "person", label: "人物" },
  { id: "atlas", label: "星图节点" },
];

const PEOPLE_QUICK_CHIPS = [
  "合并历史来源",
  "记忆星图",
  "星图默认设置",
  "闲聊跳过",
  "私聊画像敏感度",
  "深色模式",
  "性能调优",
  "一键瘦身",
  "向量存储精度",
  "跨群衔接",
  "拟人化记忆",
  "配色主题",
];

function getPeoplePerfParamAliases() {
  const engine = getSearchEngine();
  return (engine && engine.PANEL_PERF_PARAM_ALIASES) || {};
}

function getPeopleSharedPanelEntries() {
  const engine = getSearchEngine();
  if (engine && typeof engine.getPanelSearchEntries === "function") {
    return engine.getPanelSearchEntries();
  }
  if (engine && Array.isArray(engine.PANEL_NAV_ENTRIES)) {
    return engine.PANEL_NAV_ENTRIES.slice();
  }
  return [];
}

function getPeopleSearchRegistryVersion() {
  const engine = getSearchEngine();
  if (engine && typeof engine.getPanelSearchRegistryVersion === "function") {
    return engine.getPanelSearchRegistryVersion();
  }
  return 0;
}

const configSearch = {
  open: false,
  query: "",
  scope: "all",
  selectedIndex: 0,
  loading: false,
  error: "",
  schema: null,
  schemaRef: null,
  peopleRef: null,
  registryVersion: -1,
  moduleCount: 0,
  fieldCount: 0,
  catalog: [],
  index: null,
  hits: [],
  composing: false,
  imeState: { composing: false, lastCompositionEndAt: 0 },
  debounceTimer: 0,
  federatedTimer: 0,
  federatedLoading: false,
  federatedQuery: "",
  federatedError: "",
  federated: { memories: [], people: [], nodes: [], mode: "", exact_id_hit: false },
  serverCatalog: null,
  serverCatalogPromise: null,
  renderPending: false,
  closeTimer: 0,
  lastPointerX: null,
  lastPointerY: null,
  lastKeyboardNavAt: 0,
  lastFocus: null,
  fetchPromise: null,
};

function isPeopleMacPlatform() {
  try {
    const p = (typeof navigator !== "undefined" && navigator && (navigator.platform || navigator.userAgent)) || "";
    return /mac|iphone|ipad|ipod/i.test(p);
  } catch (_) {
    return false;
  }
}

function peopleShortcutText() {
  return isPeopleMacPlatform() ? "⌘ K" : "Ctrl K";
}

function isPeopleEditableTarget(target) {
  if (!target || typeof target !== "object") return false;
  const tag = String(target.tagName || "").toUpperCase();
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (target.isContentEditable) return true;
  return false;
}

function peopleImeNowMs() {
  return typeof performance !== "undefined" && typeof performance.now === "function"
    ? performance.now()
    : Date.now();
}

function createPeopleImeState() {
  const engine = getSearchEngine();
  if (engine && typeof engine.createImeState === "function") return engine.createImeState();
  return { composing: false, lastCompositionEndAt: 0 };
}

function markPeopleImeStart(imeState) {
  const engine = getSearchEngine();
  if (engine && typeof engine.markImeCompositionStart === "function") return engine.markImeCompositionStart(imeState);
  if (imeState && typeof imeState === "object") imeState.composing = true;
}

function markPeopleImeEnd(imeState) {
  const engine = getSearchEngine();
  if (engine && typeof engine.markImeCompositionEnd === "function") return engine.markImeCompositionEnd(imeState);
  if (imeState && typeof imeState === "object") {
    imeState.composing = false;
    imeState.lastCompositionEndAt = peopleImeNowMs();
  }
}

function isPeopleImeEvent(event, stateOrFlag) {
  const engine = getSearchEngine();
  if (engine && typeof engine.isImeComposing === "function") {
    return engine.isImeComposing(event, stateOrFlag);
  }
  if (event && (event.isComposing || event.keyCode === 229 || event.key === "Process")) return true;
  if (!stateOrFlag) return false;
  if (typeof stateOrFlag === "boolean") return stateOrFlag;
  if (stateOrFlag.composing) return true;
  if (stateOrFlag.lastCompositionEndAt > 0) {
    const key = String((event && event.key) || "");
    if (key === "Enter" || key === "Escape") {
      if (peopleImeNowMs() - stateOrFlag.lastCompositionEndAt <= 80) {
        return true;
      }
      stateOrFlag.lastCompositionEndAt = 0;
    } else if (key) {
      stateOrFlag.lastCompositionEndAt = 0;
    }
  }
  return false;
}

function isPeopleTopLayerL0ModalOpen() {
  if (typeof document === "undefined" || !document) return false;
  try {
    const confirmDialog = el("personConfirm");
    if (confirmDialog && confirmDialog.open) return true;
    if (typeof document.querySelector === "function") {
      if (document.querySelector(".inline-confirm-overlay")) return true;
      if (document.querySelector("#mcBiOverlay:not([hidden])")) return true;
      if (document.querySelector(".mc-bi-overlay.is-open")) return true;
      if (document.querySelector("#assemblyViewer:not([hidden])")) return true;
    }
  } catch (_) {}
  return false;
}

function prefersReducedMotionPeople() {
  try {
    return Boolean(typeof window !== "undefined" && window && typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  } catch (_) {
    return false;
  }
}

function peopleModuleLabel(id, modSchema) {
  const engine = getSearchEngine();
  if (engine && typeof engine.resolvePanelModuleLabel === "function") {
    return engine.resolvePanelModuleLabel(id, modSchema);
  }
  const labels = (engine && engine.PANEL_MODULE_LABELS) || {};
  if (labels[id]) return labels[id];
  const desc = String((modSchema && modSchema.description) || "").trim();
  return desc || String(id || "");
}

function buildPeopleConfigCatalog(schemaData) {
  const schema = (schemaData && schemaData.schema) || {};
  const engine = getSearchEngine();
  const personItems = [];
  if (Array.isArray(state.allItems) && state.allItems.length) {
    state.allItems.forEach((person) => {
      const spansRows =
        (Array.isArray(person.platforms) ? person.platforms.length : 0) > 1 ||
        (Array.isArray(person.bot_ids) ? person.bot_ids.length : 0) > 1;
      personItems.push({
        kind: "person",
        userId: person.user_id,
        platform: spansRows ? "" : person.platform || "",
        botId: spansRows ? "" : person.bot_id || "",
        title: person.display_name || person.user_id,
        group: "她记得的人",
        desc: [person.address ? `叫她「${person.address}」` : "", person.relation_label || "", person.relation_note || ""].filter(Boolean).join(" · "),
        key: `person.${person.user_id}`,
        aliases: [person.address, person.relation_label, person.relation_note, person.user_id, ...(Array.isArray(person.aliases) ? person.aliases : [])].filter(Boolean),
        priority: -6,
      });
    });
  }

  if (engine && typeof engine.buildUnifiedSearchCatalog === "function") {
    const unified = engine.buildUnifiedSearchCatalog({
      schema,
      perfParamAliases: getPeoplePerfParamAliases(),
      fieldPriority: ({ isPerf }) => (isPerf ? 16 : 6),
      perfFieldGroup: () => "性能调优 · 高级微调",
      sharedEntries: getPeopleSharedPanelEntries(),
      extraItems: personItems,
    });
    return {
      catalog: unified.catalog,
      moduleCount: unified.moduleCount,
      fieldCount: unified.fieldCount,
    };
  }

  const moduleIds = Object.keys(schema);
  const catalog = [];
  let fieldCount = 0;
  for (let m = 0; m < moduleIds.length; m += 1) {
    const moduleId = moduleIds[m];
    const modSchema = schema[moduleId] || {};
    const modLabel = peopleModuleLabel(moduleId, modSchema);
    const items = modSchema.items || {};
    const fieldKeys = Object.keys(items);
    catalog.push({
      kind: "module",
      moduleId,
      moduleLabel: modLabel,
      fieldKey: "",
      title: modLabel,
      group: "模块配置",
      desc: `包含 ${fieldKeys.length} 个配置项`,
      key: moduleId,
      aliases: [moduleId, modSchema.description || ""].filter(Boolean),
      fieldCount: fieldKeys.length,
      priority: 22,
    });
    for (let f = 0; f < fieldKeys.length; f += 1) {
      const fieldKey = fieldKeys[f];
      const item = items[fieldKey] || {};
      fieldCount += 1;
      const fullKey = `${moduleId}.${fieldKey}`;
      catalog.push({
        kind: "field",
        moduleId,
        moduleLabel: modLabel,
        fieldKey,
        perfParamKey: "",
        title: String(item.description || "").trim() || fieldKey,
        group: modLabel,
        desc: String(item.hint || "").trim(),
        key: fullKey,
        aliases: [moduleId, fieldKey, fullKey],
        priority: 6,
      });
    }
  }
  const sharedEntries = getPeopleSharedPanelEntries();
  for (let s = 0; s < sharedEntries.length; s += 1) {
    const entry = sharedEntries[s];
    if (!entry || !entry.title) continue;
    catalog.push({
      kind: entry.kind || "action",
      href: entry.href || "",
      viewId: entry.viewId || "",
      focusTarget: entry.focusTarget || "",
      queryParams: entry.queryParams ? Object.assign({}, entry.queryParams) : null,
      moduleId: entry.moduleId || "",
      moduleLabel: entry.group,
      fieldKey: "",
      title: entry.title,
      group: entry.group,
      desc: entry.desc || "",
      key: entry.key || entry.viewId || entry.title,
      aliases: Array.isArray(entry.aliases) ? entry.aliases.slice() : [],
      priority: entry.priority != null ? entry.priority : entry.kind === "view" ? -4 : 10,
    });
  }
  personItems.forEach((it) => catalog.push(it));
  return { catalog, moduleCount: moduleIds.length, fieldCount };
}

function ensurePeopleConfigIndex() {
  const schemaMarker = configSearch.schema && configSearch.schema.schema ? configSearch.schema : "__static_only__";
  const peopleMarker = state.allItems;
  const regVersion = getPeopleSearchRegistryVersion();
  if (
    configSearch.schemaRef === schemaMarker &&
    configSearch.peopleRef === peopleMarker &&
    configSearch.registryVersion === regVersion &&
    configSearch.index
  ) {
    return configSearch.index;
  }
  const built = buildPeopleConfigCatalog(configSearch.schema || { schema: {} });
  configSearch.schemaRef = schemaMarker;
  configSearch.peopleRef = peopleMarker;
  configSearch.registryVersion = regVersion;
  configSearch.catalog = built.catalog;
  configSearch.moduleCount = built.moduleCount;
  configSearch.fieldCount = built.fieldCount;
  const engine = getSearchEngine();
  if (engine && typeof engine.prepare === "function") {
    configSearch.index = engine.prepare(built.catalog, {
      getTitle: (it) => it.title,
      getDesc: (it) => it.desc,
      getKey: (it) => it.key,
      getGroup: (it) => it.group,
      getAliases: (it) => it.aliases,
      getPriority: (it) => it.priority,
    });
  } else {
    configSearch.index = { fallback: true, items: built.catalog };
  }
  return configSearch.index;
}

function resolvePeopleSearchContext(rawQuery) {
  const engine = getSearchEngine();
  const parsed =
    engine && typeof engine.parseQueryPrefix === "function"
      ? engine.parseQueryPrefix(rawQuery)
      : { scope: "all", prefix: "", term: String(rawQuery || "").trim(), raw: String(rawQuery || "").trim() };
  const effectiveScope = parsed.prefix
    ? parsed.scope === "action"
      ? "config"
      : parsed.scope
    : configSearch.scope || "all";
  return {
    raw: parsed.raw,
    prefix: parsed.prefix,
    term: parsed.term,
    scope: effectiveScope,
  };
}

function runPeopleConfigSearch(rawQuery, options) {
  const opts = options && typeof options === "object" ? options : {};
  const ctx = resolvePeopleSearchContext(rawQuery);
  const query = ctx.term;
  const index = ensurePeopleConfigIndex();
  if (!query || !index) return [];
  const engine = getSearchEngine();
  let hits = [];
  if (engine && typeof engine.search === "function" && !index.fallback) {
    hits = engine.search(index, query, { limit: 48 });
  } else {
    const lower = query.toLowerCase();
    hits = (index.items || [])
      .filter((it) => [it.group, it.title, it.key, it.desc].concat(it.aliases || []).join(" ").toLowerCase().includes(lower))
      .slice(0, 48)
      .map((item) => ({ item, score: 100, matchKind: "exact", reason: "", matchedAlias: "", matchedTerms: [query] }));
  }
  if (engine && typeof engine.deduplicateSearchHits === "function") {
    hits = engine.deduplicateSearchHits(hits, query);
  }
  const scope = opts.scope || ctx.scope;
  if (ctx.prefix === ">") {
    hits = hits.filter((h) => h.item && (h.item.kind === "action" || h.item.kind === "view" || h.item.kind === "page"));
  } else if (ctx.prefix === "?") {
    hits = hits.filter((h) => h.item && (h.item.kind === "field" || h.item.kind === "module"));
  } else if (scope === "config") {
    hits = hits.filter((h) => h.item && h.item.kind !== "person");
  } else if (scope === "person") {
    hits = hits.filter((h) => h.item && h.item.kind === "person");
  } else if (scope === "atlas") {
    hits = hits.filter((h) => {
      const it = h.item;
      if (!it) return false;
      const k = String(it.key || "");
      return it.viewId === "atlas" || k.startsWith("atlas.") || k.startsWith("atlas_defaults.");
    });
  }
  return hits.slice(0, 36);
}

function resetPeopleFederatedSearchState() {
  clearTimeout(configSearch.federatedTimer);
  configSearch.federatedTimer = 0;
  peopleFederatedGuard.abort();
  configSearch.federatedLoading = false;
  configSearch.federatedQuery = "";
  configSearch.federated = { memories: [], people: [], nodes: [], mode: "", exact_id_hit: false };
}

function schedulePeopleFederatedSearch(rawQuery) {
  const ctx = resolvePeopleSearchContext(rawQuery);
  clearTimeout(configSearch.federatedTimer);
  configSearch.federatedTimer = 0;
  if (!ctx.term || ctx.scope === "config" || ctx.prefix === ">" || ctx.prefix === "?") {
    resetPeopleFederatedSearchState();
    return;
  }
  const typesList =
    ctx.scope === "memory"
      ? "memory"
      : ctx.scope === "person"
      ? "person"
      : ctx.scope === "atlas"
      ? "node,memory"
      : "memory,person,node";
  const reqSig = `${typesList}::${ctx.raw}`;
  if (configSearch.federatedQuery === reqSig && !configSearch.federatedLoading) return;

  configSearch.federatedLoading = true;
  configSearch.federatedTimer = setTimeout(async () => {
    configSearch.federatedTimer = 0;
    if (!configSearch.open) return;
    const ticket = peopleFederatedGuard.next();
    try {
      const qParam = ctx.prefix === "#" ? `#${ctx.term}` : ctx.term;
      const res = await request(
        "GET",
        "search/unified",
        { q: qParam, types: typesList, limit: 6 },
        null,
        { signal: ticket.signal }
      );
      if (!peopleFederatedGuard.isCurrent(ticket) || !configSearch.open) return;
      let people = Array.isArray(res && res.people) ? res.people.slice() : [];
      const pinyinPool = Array.isArray(res && res.people_pinyin_candidates) ? res.people_pinyin_candidates : [];
      const engine = getSearchEngine();
      if (people.length < 6 && pinyinPool.length && engine && typeof engine.prepare === "function" && typeof engine.search === "function") {
        try {
          const pIdx = engine.prepare(pinyinPool, {
            getTitle: (p) => p.display_name || p.user_id || "",
            getDesc: (p) => [p.address, p.relation_label, p.relation_note].filter(Boolean).join(" "),
            getKey: (p) => p.user_id || "",
            getAliases: (p) => [p.address, p.relation_label].concat(Array.isArray(p.aliases) ? p.aliases : []).filter(Boolean),
          });
          const pHits = engine.search(pIdx, ctx.term, { limit: 6 - people.length });
          const seenUids = new Set(people.map((p) => p.user_id));
          for (let i = 0; i < pHits.length; i += 1) {
            const p = pHits[i].item;
            if (p && !seenUids.has(p.user_id)) {
              seenUids.add(p.user_id);
              people.push(p);
            }
          }
        } catch (_) {}
      }
      configSearch.federated = {
        memories: Array.isArray(res && res.memories) ? res.memories : [],
        people,
        nodes: Array.isArray(res && res.nodes) ? res.nodes : [],
        mode: String((res && res.mode) || ""),
        exact_id_hit: Boolean(res && res.exact_id_hit),
      };
      configSearch.federatedQuery = reqSig;
      configSearch.federatedError = "";
      configSearch.federatedLoading = false;
      renderPeopleConfigSearchResults();
    } catch (error) {
      if (isAbortError(error) || !peopleFederatedGuard.isCurrent(ticket)) return;
      configSearch.federated = { memories: [], people: [], nodes: [], mode: "", exact_id_hit: false };
      configSearch.federatedQuery = "";
      configSearch.federatedError = String((error && error.message) || error || "联邦搜索暂不可用");
      configSearch.federatedLoading = false;
      if (configSearch.open) renderPeopleConfigSearchResults();
    }
  }, 180);
}

function getPeopleInlineControlLabel(controlId) {
  if (controlId === "dark_mode") return state.theme === "dark" ? "切至浅色" : "切至深色";
  if (controlId === "density") return state.density === "compact" ? "切至舒展" : "切至紧凑";
  if (controlId === "readiness_bar") return state.readinessBarDismissed ? "恢复显示" : "已显示";
  if (controlId === "atlas_dim_mode") {
    const curDim = (state.atlasDefaults && state.atlasDefaults.dim_mode) || "2d";
    return curDim === "3d" ? "默认改 2D" : "默认改 3D";
  }
  return "";
}

async function runPeopleInlineQuickControl(controlId) {
  if (controlId === "dark_mode") {
    const nextTheme = state.theme === "dark" ? "light" : "dark";
    applyTheme(nextTheme, { persist: true });
    toast(`已切换为${nextTheme === "dark" ? "深色模式" : "护眼浅色模式"}`);
    renderPeopleConfigSearchResults();
    return;
  }
  if (controlId === "density") {
    const nextDensity = state.density === "compact" ? "comfortable" : "compact";
    applyDensity(nextDensity, { persist: true });
    toast(`已切换为${nextDensity === "compact" ? "紧凑密度" : "舒展密度"}`);
    renderPeopleConfigSearchResults();
    return;
  }
  if (controlId === "readiness_bar") {
    state.readinessBarDismissed = false;
    try {
      await request("POST", "ui-preferences/save", null, { readiness_bar_dismissed: false });
      toast("总览就绪状态条已恢复显示");
    } catch (error) {
      toast(`恢复失败：${(error && error.message) || error}`);
    }
    renderPeopleConfigSearchResults();
    return;
  }
  if (controlId === "atlas_dim_mode") {
    const curDim = (state.atlasDefaults && state.atlasDefaults.dim_mode) || "2d";
    const nextDim = curDim === "3d" ? "2d" : "3d";
    try {
      const res = await request("POST", "ui-preferences/save", null, { atlas_defaults: { dim_mode: nextDim } });
      state.atlasDefaults =
        (res && res.atlas_defaults) || Object.assign({}, state.atlasDefaults, { dim_mode: nextDim });
      toast(`已将星图启动默认维度设为 ${nextDim.toUpperCase()}`);
    } catch (error) {
      toast(`保存星图默认维度失败：${(error && error.message) || error}`);
    }
    renderPeopleConfigSearchResults();
  }
}

function highlightPeopleSearchText(text, matchedTerms) {
  const engine = getSearchEngine();
  if (engine && typeof engine.highlight === "function") {
    return engine.highlight(text, matchedTerms, { markClass: "cfg-search-mark" });
  }
  return esc(text);
}

async function ensurePeopleConfigSchemaLoaded() {
  if (!configSearch.serverCatalog && !configSearch.serverCatalogPromise) {
    configSearch.serverCatalogPromise = request("GET", "ui-search-catalog")
      .then((cat) => {
        if (cat && typeof cat === "object") configSearch.serverCatalog = cat;
        return cat;
      })
      .catch(() => null)
      .finally(() => {
        configSearch.serverCatalogPromise = null;
      });
  }
  if (configSearch.schema && configSearch.schema.schema) return configSearch.schema;
  if (!configSearch.fetchPromise) {
    configSearch.loading = true;
    configSearch.error = "";
    renderPeopleConfigSearchResults();
    configSearch.fetchPromise = request("GET", "config/schema")
      .then((result) => {
        configSearch.schema = result;
        configSearch.error = "";
        return result;
      })
      .catch((error) => {
        configSearch.error = (error && error.message) || "配置索引加载失败";
        return null;
      })
      .finally(() => {
        configSearch.loading = false;
        configSearch.fetchPromise = null;
        if (configSearch.open) renderPeopleConfigSearchResults();
      });
  }
  return configSearch.fetchPromise;
}

function schedulePeopleConfigRender(delayMs) {
  clearTimeout(configSearch.debounceTimer);
  configSearch.debounceTimer = 0;
  configSearch.renderPending = true;
  const ms = Number.isFinite(delayMs) ? Math.max(0, delayMs) : 90;
  if (ms === 0) {
    configSearch.renderPending = false;
    renderPeopleConfigSearchResults();
    return;
  }
  configSearch.debounceTimer = setTimeout(() => {
    configSearch.debounceTimer = 0;
    configSearch.renderPending = false;
    if (configSearch.open) renderPeopleConfigSearchResults();
  }, ms);
}

function flushPeopleConfigRender() {
  if (!configSearch.renderPending && !configSearch.debounceTimer) return;
  clearTimeout(configSearch.debounceTimer);
  configSearch.debounceTimer = 0;
  configSearch.renderPending = false;
  renderPeopleConfigSearchResults();
}

function syncPeopleConfigSearchScopeTabs(modal) {
  if (!modal || typeof modal.querySelectorAll !== "function") return;
  const ctx = resolvePeopleSearchContext(configSearch.query);
  modal.querySelectorAll("[data-search-scope]").forEach((btn) => {
    const active = btn.dataset && btn.dataset.searchScope === ctx.scope;
    if (btn.classList) btn.classList.toggle("is-active", active);
    if (typeof btn.setAttribute === "function") btn.setAttribute("aria-selected", active ? "true" : "false");
  });
}

function ensurePeopleConfigSearchModal() {
  if (typeof document === "undefined" || !document || typeof document.createElement !== "function" || !document.body) {
    return null;
  }
  let modal = el("peopleConfigSearchModal");
  if (modal) return modal;
  modal = document.createElement("div");
  modal.id = "peopleConfigSearchModal";
  modal.className = "cfg-search-overlay";
  modal.hidden = true;
  const scopePillsHtml = PEOPLE_SEARCH_SCOPES.map(
    (sc) =>
      `<button type="button" class="cfg-search-scope-pill${sc.id === "all" ? " is-active" : ""}" data-search-scope="${esc(sc.id)}" role="tab" aria-selected="${sc.id === "all" ? "true" : "false"}">${esc(sc.label)}</button>`
  ).join("");
  modal.innerHTML =
    '<div class="cfg-search-dialog" role="dialog" aria-modal="true" aria-labelledby="peopleCfgSearchTitle">' +
      '<div class="cfg-search-head">' +
        '<span class="cfg-search-icon" aria-hidden="true">' +
          '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">' +
            '<circle cx="7.2" cy="7.2" r="4.5"/><path d="M10.6 10.6L14 14"/>' +
          "</svg>" +
        "</span>" +
        '<input id="peopleConfigSearchInput" class="cfg-search-input" type="search" role="combobox" aria-autocomplete="list" aria-expanded="true" aria-controls="peopleConfigSearchBody" placeholder="搜配置、星图设置、人物，或直接搜记忆 / #ID / @人名（支持拼音与同义词）" autocomplete="off" spellcheck="false" aria-label="全站统一双模态搜索" />' +
        '<button type="button" class="cfg-search-clear" id="peopleConfigSearchClear" aria-label="清空搜索" hidden>×</button>' +
        '<span class="cfg-search-count" id="peopleConfigSearchCount"></span>' +
        '<button type="button" class="cfg-search-esc" id="peopleConfigSearchClose" aria-label="关闭搜索">Esc</button>' +
      "</div>" +
      '<div class="cfg-search-scopes" id="peopleConfigSearchScopes" role="tablist" aria-label="搜索范围">' +
        scopePillsHtml +
        '<span class="cfg-search-prefix-hint">#ID · @人名 · &gt;动作 · ?配置</span>' +
      "</div>" +
      '<span id="peopleCfgSearchTitle" class="sr-only">全站统一双模态搜索</span>' +
      '<div class="cfg-search-body" id="peopleConfigSearchBody" role="listbox" aria-label="搜索结果"></div>' +
      '<div class="cfg-search-foot">' +
        '<span><kbd>↑</kbd><kbd>↓</kbd> 选择</span>' +
        '<span><kbd>Tab</kbd> 切范围</span>' +
        '<span><kbd>Enter</kbd> 执行/详情</span>' +
        '<span><kbd>Alt+Enter</kbd> 星图飞镜</span>' +
        '<span class="cfg-search-foot-right">双模态：0ms 配置 + 实时全量人物与记忆</span>' +
      "</div>" +
    "</div>";

  modal.addEventListener("click", (event) => {
    if (event.target === modal) {
      closePeopleConfigSearch();
      return;
    }
    const inlineBtn = event.target && typeof event.target.closest === "function" ? event.target.closest("[data-inline-control]") : null;
    if (inlineBtn) {
      event.preventDefault();
      if (typeof event.stopPropagation === "function") event.stopPropagation();
      runPeopleInlineQuickControl(inlineBtn.dataset.inlineControl);
      return;
    }
    const flyBtn = event.target && typeof event.target.closest === "function" ? event.target.closest("[data-search-atlas-fly]") : null;
    if (flyBtn) {
      event.preventDefault();
      if (typeof event.stopPropagation === "function") event.stopPropagation();
      const idx = Number(flyBtn.dataset.searchAtlasFly);
      if (Number.isFinite(idx) && configSearch.hits[idx]) {
        activatePeopleConfigSearchHit(configSearch.hits[idx], { atlasFly: true });
      }
      return;
    }
    const scopeBtn = event.target && typeof event.target.closest === "function" ? event.target.closest("[data-search-scope]") : null;
    if (scopeBtn) {
      configSearch.scope = scopeBtn.dataset.searchScope || "all";
      configSearch.selectedIndex = 0;
      syncPeopleConfigSearchScopeTabs(modal);
      schedulePeopleConfigRender(0);
      schedulePeopleFederatedSearch(configSearch.query);
      const input = el("peopleConfigSearchInput");
      if (input && typeof input.focus === "function") input.focus();
      return;
    }
    const chip = event.target && typeof event.target.closest === "function" ? event.target.closest("[data-search-chip]") : null;
    if (chip) {
      const input = el("peopleConfigSearchInput");
      if (input) {
        input.value = chip.dataset.searchChip || "";
        configSearch.query = input.value;
        configSearch.selectedIndex = 0;
        schedulePeopleConfigRender(0);
        schedulePeopleFederatedSearch(configSearch.query);
        input.focus();
      }
      return;
    }
    const retry = event.target && typeof event.target.closest === "function" ? event.target.closest("[data-search-retry]") : null;
    if (retry) {
      ensurePeopleConfigSchemaLoaded();
      return;
    }
    const row = event.target && typeof event.target.closest === "function" ? event.target.closest("[data-search-hit]") : null;
    if (row) {
      const idx = Number(row.dataset.searchHit);
      if (Number.isFinite(idx) && configSearch.hits[idx]) {
        activatePeopleConfigSearchHit(configSearch.hits[idx], { atlasFly: Boolean(event.altKey) });
      }
      return;
    }
    const modBtn = event.target && typeof event.target.closest === "function" ? event.target.closest("[data-search-module]") : null;
    if (modBtn) {
      activatePeopleConfigSearchHit({ item: { kind: "module", moduleId: modBtn.dataset.searchModule } });
    }
  });

  modal.addEventListener("mousemove", (event) => {
    const cx = Number(event.clientX);
    const cy = Number(event.clientY);
    if (Number.isFinite(cx) && Number.isFinite(cy) && cx === configSearch.lastPointerX && cy === configSearch.lastPointerY) {
      return;
    }
    if (Number.isFinite(cx) && Number.isFinite(cy)) {
      configSearch.lastPointerX = cx;
      configSearch.lastPointerY = cy;
    }
    if (Date.now() - configSearch.lastKeyboardNavAt < 180) return;
    const row = event.target && typeof event.target.closest === "function" ? event.target.closest("[data-search-hit]") : null;
    if (!row) return;
    const idx = Number(row.dataset.searchHit);
    if (Number.isFinite(idx) && idx !== configSearch.selectedIndex) {
      configSearch.selectedIndex = idx;
      syncPeopleConfigSearchSelection(modal, false);
    }
  });

  document.body.appendChild(modal);

  const input = el("peopleConfigSearchInput");
  const clearBtn = el("peopleConfigSearchClear");
  const closeBtn = el("peopleConfigSearchClose");

  if (input) {
    input.addEventListener("compositionstart", () => {
      configSearch.composing = true;
      markPeopleImeStart(configSearch.imeState);
      clearTimeout(configSearch.debounceTimer);
      configSearch.debounceTimer = 0;
    });
    input.addEventListener("compositionend", () => {
      configSearch.composing = false;
      markPeopleImeEnd(configSearch.imeState);
      configSearch.query = input.value;
      configSearch.selectedIndex = 0;
      schedulePeopleConfigRender(0);
      schedulePeopleFederatedSearch(configSearch.query);
    });
    input.addEventListener("input", (event) => {
      configSearch.query = input.value;
      configSearch.selectedIndex = 0;
      if (clearBtn) clearBtn.hidden = !input.value;
      if (isPeopleImeEvent(event, configSearch.imeState)) return;
      schedulePeopleConfigRender(90);
      schedulePeopleFederatedSearch(configSearch.query);
    });
    input.addEventListener("keydown", (event) => {
      if (isPeopleImeEvent(event, configSearch.imeState)) return;
      const key = String(event.key || "");
      if (key === "Tab") {
        event.preventDefault();
        if (typeof event.stopPropagation === "function") event.stopPropagation();
        const curIdx = PEOPLE_SEARCH_SCOPES.findIndex((s) => s.id === configSearch.scope);
        const delta = event.shiftKey ? -1 : 1;
        const nextIdx = (Math.max(0, curIdx) + delta + PEOPLE_SEARCH_SCOPES.length) % PEOPLE_SEARCH_SCOPES.length;
        configSearch.scope = PEOPLE_SEARCH_SCOPES[nextIdx].id;
        configSearch.selectedIndex = 0;
        syncPeopleConfigSearchScopeTabs(modal);
        schedulePeopleConfigRender(0);
        schedulePeopleFederatedSearch(configSearch.query);
        return;
      }
      if (key === "ArrowDown") {
        flushPeopleConfigRender();
        if (!configSearch.hits.length) return;
        event.preventDefault();
        if (typeof event.stopPropagation === "function") event.stopPropagation();
        configSearch.lastKeyboardNavAt = Date.now();
        configSearch.selectedIndex = (configSearch.selectedIndex + 1) % configSearch.hits.length;
        syncPeopleConfigSearchSelection(modal, true);
      } else if (key === "ArrowUp") {
        flushPeopleConfigRender();
        if (!configSearch.hits.length) return;
        event.preventDefault();
        if (typeof event.stopPropagation === "function") event.stopPropagation();
        configSearch.lastKeyboardNavAt = Date.now();
        configSearch.selectedIndex = (configSearch.selectedIndex - 1 + configSearch.hits.length) % configSearch.hits.length;
        syncPeopleConfigSearchSelection(modal, true);
      } else if (key === "PageDown") {
        flushPeopleConfigRender();
        if (!configSearch.hits.length) return;
        event.preventDefault();
        if (typeof event.stopPropagation === "function") event.stopPropagation();
        configSearch.lastKeyboardNavAt = Date.now();
        configSearch.selectedIndex = Math.min(configSearch.hits.length - 1, configSearch.selectedIndex + 5);
        syncPeopleConfigSearchSelection(modal, true);
      } else if (key === "PageUp") {
        flushPeopleConfigRender();
        if (!configSearch.hits.length) return;
        event.preventDefault();
        if (typeof event.stopPropagation === "function") event.stopPropagation();
        configSearch.lastKeyboardNavAt = Date.now();
        configSearch.selectedIndex = Math.max(0, configSearch.selectedIndex - 5);
        syncPeopleConfigSearchSelection(modal, true);
      } else if (key === "Enter") {
        flushPeopleConfigRender();
        const hit = configSearch.hits[configSearch.selectedIndex];
        if (hit) {
          event.preventDefault();
          if (typeof event.stopPropagation === "function") event.stopPropagation();
          activatePeopleConfigSearchHit(hit, { atlasFly: Boolean(event.altKey) });
        }
      } else if (key === "Escape") {
        event.preventDefault();
        if (typeof event.stopPropagation === "function") event.stopPropagation();
        if (typeof event.stopImmediatePropagation === "function") event.stopImmediatePropagation();
        closePeopleConfigSearch();
      }
    });
  }
  if (clearBtn) {
    clearBtn.addEventListener("click", () => {
      if (input) input.value = "";
      configSearch.query = "";
      configSearch.selectedIndex = 0;
      resetPeopleFederatedSearchState();
      schedulePeopleConfigRender(0);
      if (input) input.focus();
    });
  }
  if (closeBtn) {
    closeBtn.addEventListener("click", () => closePeopleConfigSearch());
  }
  return modal;
}

function syncPeopleConfigSearchSelection(modal, shouldScroll) {
  if (!modal || typeof modal.querySelectorAll !== "function") return;
  const rows = modal.querySelectorAll("[data-search-hit]");
  const input = el("peopleConfigSearchInput");
  let activeId = "";
  rows.forEach((row, idx) => {
    const active = idx === configSearch.selectedIndex;
    if (row.classList) row.classList.toggle("is-selected", active);
    if (typeof row.setAttribute === "function") row.setAttribute("aria-selected", active ? "true" : "false");
    if (active) {
      activeId = row.id || `peopleCfgOpt-${idx}`;
      if (shouldScroll && typeof row.scrollIntoView === "function") {
        try { row.scrollIntoView({ block: "nearest" }); } catch (_) {}
      }
    }
  });
  if (input && typeof input.setAttribute === "function") {
    if (activeId) input.setAttribute("aria-activedescendant", activeId);
    else if (typeof input.removeAttribute === "function") input.removeAttribute("aria-activedescendant");
  }
}

function renderPeopleConfigSearchResults() {
  const modal = el("peopleConfigSearchModal");
  if (!modal) return;
  const body = el("peopleConfigSearchBody");
  const countEl = el("peopleConfigSearchCount");
  const clearBtn = el("peopleConfigSearchClear");
  const input = el("peopleConfigSearchInput");
  if (!body) return;
  const query = String(configSearch.query || "").trim();
  if (clearBtn) clearBtn.hidden = !configSearch.query;
  syncPeopleConfigSearchScopeTabs(modal);

  ensurePeopleConfigIndex();
  const hasSchema = Boolean(configSearch.schema && configSearch.schema.schema);
  const statusBanner =
    !hasSchema && configSearch.loading
      ? '<div class="cfg-search-status-banner" role="status"><span>正在载入全部模块配置项… 快捷入口、面板视图与全量人物/记忆已可搜索</span></div>'
      : !hasSchema && configSearch.error
      ? `<div class="cfg-search-status-banner is-error" role="status"><span>模块配置暂未就绪（${esc(configSearch.error)}），仍可搜索快捷入口、人物与记忆</span><button type="button" class="cfg-search-retry" data-search-retry>重试</button></div>`
      : "";

  if (!query) {
    configSearch.hits = [];
    if (input && typeof input.removeAttribute === "function") input.removeAttribute("aria-activedescendant");
    if (countEl) {
      countEl.textContent = hasSchema
        ? `${configSearch.moduleCount} 模块 · ${configSearch.fieldCount} 项`
        : configSearch.loading
        ? "快捷入口可用 · 索引中…"
        : `快捷入口 · ${configSearch.catalog.length} 项`;
    }
    const engine = getSearchEngine();
    const recentItems = engine && typeof engine.getRecentSearches === "function" ? engine.getRecentSearches() : [];
    const recentHtml = recentItems.length
      ? '<div class="cfg-search-sec-label">最近访问</div><div class="cfg-search-chips">' +
        recentItems
          .map((r) => `<button type="button" class="cfg-search-chip is-recent" data-search-chip="${esc(r.query || r.title)}">${esc(r.title)}</button>`)
          .join("") +
        "</div>"
      : "";
    const chipsHtml = PEOPLE_QUICK_CHIPS
      .map((label) => `<button type="button" class="cfg-search-chip" data-search-chip="${esc(label)}">${esc(label)}</button>`)
      .join("");
    const schema = (configSearch.schema && configSearch.schema.schema) || {};
    const featuredIds = [
      "retrieval_advanced",
      "recall_gate",
      "conversation_memory_advanced",
      "memory_humanization",
      "persona_memory",
      "appearance",
      "portrait",
      "livingmemory_migration",
    ].filter((id) => Object.prototype.hasOwnProperty.call(schema, id));
    const modGrid = featuredIds
      .map((id) => {
        const mod = schema[id] || {};
        const count = Object.keys(mod.items || {}).length;
        const sub = String(mod.hint || mod.description || "点击直达该模块配置").trim();
        return `<button type="button" class="cfg-search-modcard" data-search-module="${esc(id)}"><b>${esc(peopleModuleLabel(id, mod))}</b><em>${count} 项</em><span>${esc(sub.length > 34 ? sub.slice(0, 34) + "…" : sub)}</span></button>`;
      })
      .join("");
    body.innerHTML =
      statusBanner +
      '<div class="cfg-search-welcome">' +
        recentHtml +
        `<div class="cfg-search-sec-label"${recentHtml ? ' style="margin-top:12px"' : ""}>人物页推荐 · 快捷直达</div>` +
        `<div class="cfg-search-chips">${chipsHtml}</div>` +
        (modGrid ? `<div class="cfg-search-sec-label" style="margin-top:14px">常用配置模块</div><div class="cfg-search-modgrid">${modGrid}</div>` : "") +
      "</div>";
    return;
  }

  const ctx = resolvePeopleSearchContext(query);
  const showLocalZone = ctx.scope !== "memory";
  const localHits = showLocalZone && ctx.term ? runPeopleConfigSearch(query, { scope: ctx.scope }) : [];
  const showFedZone = ctx.scope !== "config" && ctx.prefix !== ">" && ctx.prefix !== "?" && Boolean(ctx.term);
  const fed = showFedZone ? configSearch.federated : { memories: [], people: [], nodes: [] };
  const localPersonUids = new Set(
    localHits.filter((h) => h.item && h.item.kind === "person" && h.item.userId).map((h) => String(h.item.userId))
  );
  const fedPeople = (ctx.scope === "all" || ctx.scope === "person" ? (fed.people || []) : []).filter(
    (p) => p && !localPersonUids.has(String(p.user_id || ""))
  );
  const fedMemories = ctx.scope === "all" || ctx.scope === "memory" || ctx.scope === "atlas" ? (fed.memories || []) : [];
  const fedNodes = ctx.scope === "all" || ctx.scope === "atlas" ? (fed.nodes || []) : [];

  const combinedHits = [];
  const localCap = showFedZone && (fedPeople.length || fedMemories.length || fedNodes.length) ? 14 : 36;
  const shownLocal = localHits.slice(0, localCap);
  for (let i = 0; i < shownLocal.length; i += 1) combinedHits.push(shownLocal[i]);

  for (let i = 0; i < fedPeople.length; i += 1) {
    const p = fedPeople[i];
    combinedHits.push({
      item: {
        kind: "person_hit",
        userId: p.user_id,
        platform: p.platform || "",
        botId: p.bot_id || "",
        title: p.display_name || p.user_id,
        group: "实时联邦 · 全量人物",
        desc: [p.band_label ? `分量 ${p.weight || 0}（${p.band_label}）` : "", p.memory_count ? `${p.memory_count} 条记忆` : "", p.relation_label || "", p.address ? `称呼「${p.address}」` : ""].filter(Boolean).join(" · "),
        key: `person.${p.user_id}`,
      },
      matchedTerms: [ctx.term],
      matchKind: "federated",
    });
  }
  for (let i = 0; i < fedMemories.length; i += 1) {
    const m = fedMemories[i];
    combinedHits.push({
      item: {
        kind: "memory_hit",
        memoryId: m.id,
        inAtlasVector: Boolean(m.in_atlas_vector),
        title: m.snippet || m.id,
        group: "实时联邦 · 记忆",
        desc: [m.scope === "private" ? "私聊" : m.scope === "group" ? "群聊" : m.scope || "", m.durability === "pinned" ? "刻骨" : "", m.subject_name || "", m.occurred_at ? String(m.occurred_at).slice(0, 10) : ""].filter(Boolean).join(" · "),
        key: m.id,
        matchSource: m.match_source || "",
      },
      matchedTerms: [ctx.term],
      matchKind: "federated",
    });
  }
  for (let i = 0; i < fedNodes.length; i += 1) {
    const nd = fedNodes[i];
    combinedHits.push({
      item: {
        kind: "node_hit",
        nodeId: nd.node_id,
        nodeType: nd.node_type || "topic",
        title: nd.label || nd.node_id,
        group: "实时联邦 · 星图节点",
        desc: [nd.node_type || "", nd.degree ? `关联度 ${nd.degree}` : ""].filter(Boolean).join(" · "),
        key: `node.${nd.node_id}`,
      },
      matchedTerms: [ctx.term],
      matchKind: "federated",
    });
  }
  if (showFedZone && ctx.term && (ctx.scope === "all" || ctx.scope === "memory")) {
    combinedHits.push({
      item: {
        kind: "inspect_all",
        query: ctx.prefix === "#" ? `#${ctx.term}` : ctx.term,
        title: `在控制台记忆检视页查看「${ctx.term}」的全部匹配`,
        group: "记忆库 · 全量检索",
        desc: "前往记忆检视页按多词分词与标签筛选完整记忆列表",
        key: `inspect.q=${ctx.term}`,
      },
      matchedTerms: [ctx.term],
      matchKind: "action",
    });
  }

  configSearch.hits = combinedHits;
  if (configSearch.selectedIndex >= combinedHits.length) configSearch.selectedIndex = 0;
  if (countEl) {
    const totalShown = combinedHits.length - (combinedHits.some((h) => h.item.kind === "inspect_all") ? 1 : 0);
    countEl.textContent = configSearch.federatedLoading ? `命中 ${totalShown} 项 · 检索记忆中…` : `命中 ${totalShown} 项`;
  }

  if (!combinedHits.length) {
    if (input && typeof input.removeAttribute === "function") input.removeAttribute("aria-activedescendant");
    const chipsHtml = PEOPLE_QUICK_CHIPS.slice(0, 5)
      .map((label) => `<button type="button" class="cfg-search-chip" data-search-chip="${esc(label)}">${esc(label)}</button>`)
      .join("");
    body.innerHTML =
      statusBanner +
      '<div class="cfg-search-empty">' +
        `<b>未找到与「${esc(query)}」匹配的设置、人物或记忆</b>` +
        "<span>可以尝试中文简称、同义词（如 闲聊跳过 / 星图默认配色 / 合并历史来源）、拼音首字母（如 xljd / nrh）或 #记忆ID / @人名</span>" +
        `<div class="cfg-search-chips" style="justify-content:center;margin-top:10px">${chipsHtml}</div>` +
      "</div>";
    return;
  }

  const htmlParts = [statusBanner];
  let renderedFedHeader = false;
  for (let idx = 0; idx < combinedHits.length; idx += 1) {
    const hit = combinedHits[idx];
    const it = hit.item;
    const isFed = it.kind === "person_hit" || it.kind === "memory_hit" || it.kind === "node_hit" || it.kind === "inspect_all";
    if (idx === 0 && !isFed && showFedZone) {
      htmlParts.push('<div class="cfg-search-zone-label">瞬时直达 · 配置 / 星图默认 / 本页人物</div>');
    }
    if (isFed && !renderedFedHeader) {
      renderedFedHeader = true;
      htmlParts.push(
        `<div class="cfg-search-zone-label">实时全量联邦检索${configSearch.federatedLoading ? ' <span class="cfg-search-zone-spin">同步中…</span>' : ""}</div>`
      );
    }
    const selected = idx === configSearch.selectedIndex;
    const tags = [];
    if (hit.matchKind === "alias" && hit.reason) {
      tags.push(`<span class="cfg-search-tag is-alias">${esc(hit.reason)}</span>`);
    } else if (hit.matchKind === "pinyin") {
      tags.push('<span class="cfg-search-tag is-pinyin">拼音</span>');
    } else if (hit.matchKind === "fuzzy") {
      tags.push('<span class="cfg-search-tag is-fuzzy">容错</span>');
    }
    if (it.kind === "person" || it.kind === "person_hit") {
      tags.push('<span class="cfg-search-tag">人物</span>');
    } else if (it.kind === "memory_hit") {
      if (it.matchSource === "exact_id") tags.push('<span class="cfg-search-tag is-alias">精确 ID</span>');
      tags.push('<span class="cfg-search-tag">记忆</span>');
    } else if (it.kind === "node_hit") {
      tags.push('<span class="cfg-search-tag is-perf">星图节点</span>');
    } else if (it.kind === "inspect_all") {
      tags.push('<span class="cfg-search-tag">全量列表</span>');
    } else if (it.kind === "module") {
      tags.push(`<span class="cfg-search-tag">模块 · ${esc(it.fieldCount)} 项</span>`);
    } else if (it.kind === "page") {
      tags.push('<span class="cfg-search-tag">页面</span>');
    } else if (it.kind === "action") {
      tags.push(`<span class="cfg-search-tag">${it.atlasDefaultKey ? "星图默认" : "直达"}</span>`);
    } else if (it.kind === "view") {
      tags.push('<span class="cfg-search-tag">视图</span>');
    } else {
      if (it.perfParamKey || it.redirectView === "performance") {
        tags.push('<span class="cfg-search-tag is-perf">性能调优</span>');
      }
      if (it.locked) {
        tags.push('<span class="cfg-search-tag is-lock">🔒 配置文件只读</span>');
      } else if (it.hotReload === false) {
        tags.push('<span class="cfg-search-tag is-restart">需重启</span>');
      } else if (it.kind === "field") {
        tags.push('<span class="cfg-search-tag is-hot">热生效</span>');
      }
    }

    let quickActionHtml = "";
    if (it.inlineControl) {
      quickActionHtml = `<span class="cfg-search-inline-btn" role="button" tabindex="-1" data-inline-control="${esc(it.inlineControl)}">⚡ ${esc(getPeopleInlineControlLabel(it.inlineControl))}</span>`;
    } else if (it.kind === "memory_hit") {
      quickActionHtml = `<span class="cfg-search-inline-btn" role="button" tabindex="-1" data-search-atlas-fly="${idx}" title="Alt+Enter 直接在星图飞镜定位">✦ 星图飞镜</span>`;
    } else if (it.kind === "person" || it.kind === "person_hit") {
      quickActionHtml = `<span class="cfg-search-inline-btn" role="button" tabindex="-1" data-search-atlas-fly="${idx}" title="Alt+Enter 在星图脉络中查看 TA">✦ 星图脉络</span>`;
    }

    const crumb =
      `<span class="cfg-search-mod">${highlightPeopleSearchText(it.kind === "field" ? it.moduleLabel : it.group, hit.matchedTerms)}</span>` +
      '<span class="cfg-search-sep" aria-hidden="true">›</span>' +
      `<strong class="cfg-search-title">${highlightPeopleSearchText(it.title, hit.matchedTerms)}</strong>`;
    htmlParts.push(
      `<button type="button" id="peopleCfgOpt-${idx}" class="cfg-search-item${selected ? " is-selected" : ""}" role="option" aria-selected="${selected ? "true" : "false"}" data-search-hit="${idx}">` +
      `<div class="cfg-search-row-top"><div class="cfg-search-crumb">${crumb}</div><div class="cfg-search-tags">${quickActionHtml}${tags.join("")}</div></div>` +
      (it.desc ? `<div class="cfg-search-desc">${highlightPeopleSearchText(it.desc, hit.matchedTerms)}</div>` : "") +
      `<div class="cfg-search-key">${highlightPeopleSearchText(it.key, hit.matchedTerms)}</div>` +
      "</button>"
    );
  }
  body.innerHTML = htmlParts.join("");

  if (input && typeof input.setAttribute === "function") {
    input.setAttribute("aria-activedescendant", `peopleCfgOpt-${configSearch.selectedIndex}`);
  }
}

function openPeopleConfigSearch(initialQuery) {
  const modal = ensurePeopleConfigSearchModal();
  if (!modal) return;
  clearTimeout(configSearch.closeTimer);
  configSearch.closeTimer = 0;
  clearTimeout(configSearch.debounceTimer);
  configSearch.debounceTimer = 0;
  configSearch.renderPending = false;
  configSearch.composing = false;
  configSearch.lastPointerX = null;
  configSearch.lastPointerY = null;
  configSearch.lastKeyboardNavAt = 0;
  if (!configSearch.open && typeof document !== "undefined") {
    configSearch.lastFocus = document.activeElement;
  }
  configSearch.open = true;
  modal.hidden = false;
  if (prefersReducedMotionPeople()) {
    if (modal.classList) modal.classList.add("is-open");
  } else {
    void modal.offsetWidth;
    if (typeof requestAnimationFrame === "function") {
      requestAnimationFrame(() => { if (configSearch.open && modal.classList) modal.classList.add("is-open"); });
    } else if (modal.classList) {
      modal.classList.add("is-open");
    }
  }
  const input = el("peopleConfigSearchInput");
  if (typeof initialQuery === "string") {
    configSearch.query = initialQuery;
    if (input) input.value = initialQuery;
  } else if (input) {
    input.value = configSearch.query;
  }
  if (input && typeof input.setAttribute === "function") input.setAttribute("aria-expanded", "true");
  configSearch.selectedIndex = 0;
  renderPeopleConfigSearchResults();
  if (String(configSearch.query || "").trim()) {
    schedulePeopleFederatedSearch(configSearch.query);
  }
  if (!configSearch.schema || !configSearch.schema.schema) {
    ensurePeopleConfigSchemaLoaded();
  }
  if (input && typeof input.focus === "function") {
    input.focus();
    if (input.value && typeof input.select === "function") input.select();
  }
}

function closePeopleConfigSearch(options) {
  const modal = el("peopleConfigSearchModal");
  if (!modal || !configSearch.open) return;
  configSearch.open = false;
  configSearch.composing = false;
  clearTimeout(configSearch.debounceTimer);
  configSearch.debounceTimer = 0;
  configSearch.renderPending = false;
  resetPeopleFederatedSearchState();
  clearTimeout(configSearch.closeTimer);
  configSearch.closeTimer = 0;
  if (modal.classList) modal.classList.remove("is-open");
  const input = el("peopleConfigSearchInput");
  if (input && typeof input.setAttribute === "function") input.setAttribute("aria-expanded", "false");
  if (prefersReducedMotionPeople() || (options && options.immediate)) {
    modal.hidden = true;
  } else {
    configSearch.closeTimer = setTimeout(() => {
      configSearch.closeTimer = 0;
      if (!configSearch.open) modal.hidden = true;
    }, 180);
  }
  if (!options || options.restoreFocus !== false) {
    const prev = configSearch.lastFocus;
    configSearch.lastFocus = null;
    if (prev && typeof prev.focus === "function" && (typeof document.contains !== "function" || document.contains(prev))) {
      try { prev.focus({ preventScroll: true }); } catch (_) { prev.focus(); }
    }
  } else {
    configSearch.lastFocus = null;
  }
}

function resolvePeopleConfigHitHref(item, options) {
  if (!item || typeof item !== "object") return "";
  const opts = options && typeof options === "object" ? options : {};
  if (item.kind === "memory_hit" && item.memoryId) {
    if (opts.atlasFly) {
      return consoleTargetHref({ view: "atlas", tab: "vector", dim: "3d", focus_memory: item.memoryId }, { hash: "atlas" });
    }
    return consoleTargetHref({ view: "inspect", focus_memory: item.memoryId }, { hash: "inspect" });
  }
  if (item.kind === "node_hit" && item.nodeId) {
    return consoleTargetHref({ view: "atlas", tab: "graph", focus_node: item.nodeId }, { hash: "atlas" });
  }
  if (item.kind === "inspect_all" && item.query) {
    return consoleTargetHref({ view: "inspect", q: item.query }, { hash: "inspect" });
  }
  if (item.atlasDefaultKey) {
    return consoleTargetHref(
      { view: "atlas", action: "defaults", focus: "defaults", setting: item.atlasDefaultKey },
      { hash: "atlas" }
    );
  }
  if (item.perfParamKey) {
    return consoleTargetHref({ view: "performance", focus: `param:${item.perfParamKey}` });
  }
  if (item.redirectView === "performance") {
    return consoleTargetHref({ view: "performance", focus: item.focusTarget || "perfTierGrid" }, { hash: "performance" });
  }
  if (item.kind === "page" && item.href) {
    return item.href === "./people.html" ? "" : pageHref(item.href);
  }
  if ((item.kind === "view" || item.kind === "action") && item.viewId) {
    const params = { view: item.viewId };
    if (typeof item.href === "string" && item.href.startsWith("./legacy.html") && item.href.includes("?")) {
      try {
        const noHash = item.href.split("#")[0];
        const qPart = noHash.slice(noHash.indexOf("?") + 1);
        if (qPart && typeof URLSearchParams === "function") {
          const parsed = new URLSearchParams(qPart);
          parsed.forEach((v, k) => {
            if (k && k !== "theme" && k !== "asset_token" && v !== "") params[k] = v;
          });
        }
      } catch (_) {}
    }
    if (item.queryParams && typeof item.queryParams === "object") {
      Object.assign(params, item.queryParams);
    }
    if (item.moduleId && !params.module) params.module = item.moduleId;
    if (item.focusTarget && !params.focus) params.focus = item.focusTarget;
    if (item.intent && typeof item.intent === "object") {
      if (item.intent.submode && !params.tab) params.tab = item.intent.submode;
      if (item.intent.dim && !params.dim) params.dim = item.intent.dim;
      if (item.intent.action && !params.action) params.action = item.intent.action;
    }
    return consoleTargetHref(params, { hash: item.viewId });
  }
  if (item.moduleId) {
    return consoleTargetHref({ view: "config", module: item.moduleId, field: item.fieldKey || "" });
  }
  return "";
}

function activatePeopleConfigSearchHit(hit, options) {
  const item = hit && hit.item;
  if (!item) return;
  const opts = options && typeof options === "object" ? options : {};
  const engine = getSearchEngine();
  if (engine && typeof engine.recordRecentSearch === "function") {
    engine.recordRecentSearch({ query: configSearch.query, title: item.title || item.key || "", key: item.key || "" });
  }
  closePeopleConfigSearch({ restoreFocus: false, immediate: true });
  if ((item.kind === "person" || item.kind === "person_hit") && item.userId) {
    if (opts.atlasFly) {
      const targetHref = atlasPersonHref(item.userId, item.botId || "");
      if (typeof location !== "undefined" && location) {
        if (typeof location.assign === "function") location.assign(targetHref);
        else location.href = targetHref;
      }
      return;
    }
    openPerson(item.userId, item.platform || "", item.botId || "");
    return;
  }
  if (item.key === "people.merge_legacy_bots") {
    if (findLegacyMergeCandidate()) {
      mergeLegacyBots();
    } else {
      toast("当前没有需要归并的历史空来源或旧版记录");
    }
    return;
  }
  if (item.key === "brand-icon.customize" && typeof window !== "undefined" && window.MemoryBrandIcon && typeof window.MemoryBrandIcon.openStudio === "function") {
    window.MemoryBrandIcon.openStudio();
    return;
  }
  if (item.kind === "page" && item.href === "./people.html") {
    if (!drawer.hidden) closeDrawer();
    if (search && typeof search.focus === "function") {
      try { search.focus({ preventScroll: true }); } catch (_) { search.focus(); }
    }
    return;
  }
  const href = resolvePeopleConfigHitHref(item, opts);
  if (!href) return;
  if (typeof location !== "undefined" && location) {
    if (typeof location.assign === "function") location.assign(href);
    else location.href = href;
  }
}

const configSearchBtn = el("configSearchBtn");
const configSearchKbd = el("configSearchKbd");
if (configSearchKbd) {
  configSearchKbd.textContent = peopleShortcutText();
}
if (configSearchBtn && typeof configSearchBtn.addEventListener === "function") {
  configSearchBtn.addEventListener("click", () => openPeopleConfigSearch());
}

sortSelect.addEventListener("change", () => { state.sort = sortSelect.value; state.allItems = []; state.personIndex = null; load(); });
botFilter.addEventListener("change", () => { state.botId = botFilter.value || BOT_FILTER_ALL; state.allItems = []; state.personIndex = null; load(); });
el("refresh").addEventListener("click", () => {
  state.allItems = [];
  state.personIndex = null;
  load();
  loadRecoveryStatus();
});
if (themeToggle && typeof themeToggle.addEventListener === "function") {
  themeToggle.addEventListener("click", () => {
    applyTheme(state.theme === "dark" ? "light" : "dark", { persist: true });
  });
}
document.addEventListener("click", (event) => {
  const target = event && event.target && typeof event.target.closest === "function"
    ? event.target.closest('a[data-console-link], a[href^="./legacy.html"]')
    : null;
  if (target && typeof target.setAttribute === "function") {
    if (target.dataset && target.dataset.atlasLink !== undefined) {
      target.setAttribute("href", atlasPersonHref(target.dataset.atlasPerson || "", target.dataset.atlasBot || ""));
    } else if (target.dataset && target.dataset.configModule) {
      target.setAttribute("href", configFieldHref(target.dataset.configModule, target.dataset.configField || ""));
    } else {
      target.setAttribute("href", pageHref("./legacy.html"));
    }
  }
});
el("close").addEventListener("click", closeDrawer);
scrim.addEventListener("click", closeDrawer);
document.addEventListener("keydown", (event) => {
  const key = String((event && event.key) || "");
  if ((event && (event.ctrlKey || event.metaKey)) && !event.altKey && key.toLowerCase() === "k") {
    if (isPeopleTopLayerL0ModalOpen()) return;
    event.preventDefault();
    if (typeof event.stopPropagation === "function") event.stopPropagation();
    if (configSearch.open) {
      const input = el("peopleConfigSearchInput");
      if (input && typeof input.focus === "function") {
        input.focus();
        if (typeof input.select === "function") input.select();
      }
    } else {
      openPeopleConfigSearch();
    }
    return;
  }
  if (key === "Escape" && configSearch.open) {
    if (isPeopleImeEvent(event, configSearch.imeState)) return;
    if (isPeopleTopLayerL0ModalOpen()) return;
    event.preventDefault();
    if (typeof event.stopPropagation === "function") event.stopPropagation();
    if (typeof event.stopImmediatePropagation === "function") event.stopImmediatePropagation();
    closePeopleConfigSearch();
    return;
  }
  if (
    key === "/" &&
    !isPeopleImeEvent(event, false) &&
    !event.ctrlKey &&
    !event.metaKey &&
    !event.altKey &&
    !configSearch.open &&
    (drawer.hidden || state.drawerClosing) &&
    !isPeopleTopLayerL0ModalOpen() &&
    !isPeopleEditableTarget(event.target)
  ) {
    event.preventDefault();
    openPeopleConfigSearch();
    return;
  }
  if (key === "Escape" && !isPeopleImeEvent(event, false) && !isPeopleTopLayerL0ModalOpen()) {
    if (!drawer.hidden && !state.drawerClosing) closeDrawer();
  }
});

function initPeopleAutoScroll() {
  const host = el("peopleAutoScroll");
  if (!host || typeof window === "undefined" || !window.MemoryAutoScroll || typeof window.MemoryAutoScroll.mount !== "function") {
    return;
  }
  peopleAutoScroll = window.MemoryAutoScroll.mount({
    host,
    scrollRoot: null,
    itemLabel: "人",
    getCursor: () => state.offset,
    hasMore: () => state.hasMore,
    isLoading: () => state.loading || state.loadingMore,
    hasError: () => Boolean(state.loadError),
    getErrorMessage: () => state.loadError,
    getCount: () => state.items.length,
    getTotal: () => state.total,
    onLoadMore: loadMore,
  });
}

function parsePeopleBootDeepLink() {
  const out = { userId: "", platform: "", botId: "", action: "" };
  try {
    const searchText = currentSearch();
    if (!searchText || typeof URLSearchParams !== "function") return out;
    const sp = new URLSearchParams(searchText);
    out.userId = String(sp.get("user_id") || "").trim();
    out.platform = String(sp.get("platform") || "").trim();
    out.botId = String(sp.get("bot_id") || "").trim();
    out.action = String(sp.get("action") || "").trim();
    const transient = ["user_id", "platform", "bot_id", "action"];
    let removed = false;
    for (let i = 0; i < transient.length; i += 1) {
      if (sp.has(transient[i])) {
        sp.delete(transient[i]);
        removed = true;
      }
    }
    if (
      removed &&
      typeof window !== "undefined" &&
      window.history &&
      typeof window.history.replaceState === "function" &&
      typeof location !== "undefined" &&
      location
    ) {
      const qs = sp.toString();
      const nextUrl = `${location.pathname || "./people.html"}${qs ? `?${qs}` : ""}${location.hash || ""}`;
      window.history.replaceState(null, "", nextUrl);
    }
  } catch (_) {}
  return out;
}

const initialPeopleDeepLink = parsePeopleBootDeepLink();
applyTheme(state.theme, { persist: false });
bindBridgeContext();
loadPreferences();
initPeopleAutoScroll();
request("GET", "/atlas/pending-intent", { peek: "1" })
  .then((res) => {
    const body = res && res.data && typeof res.data === "object" ? res.data : res;
    if (body && body.pending && body.intent && typeof location !== "undefined" && location) {
      const target = new URL("./legacy.html", location.href);
      target.search = location.search;
      target.hash = location.hash;
      location.replace(target.href);
    }
  })
  .catch(() => {});
load().then(() => {
  if (initialPeopleDeepLink.userId) {
    openPerson(initialPeopleDeepLink.userId, initialPeopleDeepLink.platform, initialPeopleDeepLink.botId);
  } else if (initialPeopleDeepLink.action === "merge-legacy-bots") {
    if (findLegacyMergeCandidate()) mergeLegacyBots();
    else toast("当前没有需要归并的历史空来源或旧版记录");
  }
});
loadRecoveryStatus();

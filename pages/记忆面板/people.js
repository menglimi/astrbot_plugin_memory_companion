/* 她记得的人：以人为主的面板。
   打开先看人，点开一个人能改称呼、纠正分量、让她忘掉某件事，
   也可以把她对这个人的一切整个擦掉（需要输入确认词）。
   数据来自 /people /person /person/weight /person/erase，
   动作复用 /memory/update 与 /memory/delete。 */
const API = "/api/plug/astrbot_plugin_memory_companion/page";
const PAGE_ENDPOINT_PREFIX = "page";
const PALETTE_KEYS = new Set([
  "huangbaiyou", "tianpiao", "haitianxia", "yingying", "oubi", "qingming",
  "zipu", "shanlan", "qielan", "tuihong", "congqing", "yuebai", "mocan", "gupiao",
]);
const THEME_META_COLORS = { dark: "#0f1218", light: "#f6f7fa" };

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

const state = {
  items: [],
  allItems: [],
  allTotal: 0,
  allBotId: "",
  personIndex: null,
  bots: [],
  total: 0,
  query: "",
  sort: "weight",
  botId: "",
  selected: null,
  selectedScope: { platform: "", bot_id: "" },
  loading: false,
  theme: resolveInitialTheme(),
  palette: "",
  hasHostTheme: Boolean(readUrlTheme()),
  lastHostIsDark: null,
  explicitTheme: "",
  manualThemeToggled: false,
};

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

function consoleTargetHref(extraParams) {
  const baseHref = pageHref("./legacy.html");
  const extra = extraParams && typeof extraParams === "object" ? extraParams : {};
  const keys = Object.keys(extra).filter((k) => extra[k] !== "" && extra[k] != null);
  if (!keys.length) return baseHref;
  const qIdx = baseHref.indexOf("?");
  const base = qIdx >= 0 ? baseHref.slice(0, qIdx) : baseHref;
  const existingSearch = qIdx >= 0 ? baseHref.slice(qIdx) : "";
  try {
    if (typeof URLSearchParams === "function") {
      const params = new URLSearchParams(existingSearch);
      keys.forEach((k) => params.set(k, String(extra[k])));
      const serialized = params.toString();
      return `${base}${serialized ? `?${serialized}` : ""}`;
    }
  } catch (_) {}
  const pairs = keys.map((k) => `${encodeURIComponent(k)}=${encodeURIComponent(String(extra[k]))}`);
  return `${base}${existingSearch ? `${existingSearch}&` : "?"}${pairs.join("&")}`;
}

function syncConsoleLinks() {
  if (typeof document === "undefined" || !document || typeof document.querySelectorAll !== "function") return;
  const href = pageHref("./legacy.html");
  document.querySelectorAll('a[data-console-link], a[href^="./legacy.html"]').forEach((link) => {
    if (link && typeof link.setAttribute === "function") link.setAttribute("href", href);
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

function applyPalette(key) {
  const value = String(key || "").trim().toLowerCase();
  const root = typeof document !== "undefined" && document ? document.documentElement : null;
  if (PALETTE_KEYS.has(value)) {
    state.palette = value;
    if (root && root.dataset) root.dataset.palette = value;
    else if (root && typeof root.setAttribute === "function") root.setAttribute("data-palette", value);
    syncThemeChrome(state.theme);
    return value;
  }
  state.palette = "";
  if (root && root.dataset) delete root.dataset.palette;
  else if (root && typeof root.removeAttribute === "function") root.removeAttribute("data-palette");
  syncThemeChrome(state.theme);
  return "";
}

function applyTheme(theme, options) {
  const opts = options && typeof options === "object" ? options : {};
  const next = theme === "light" ? "light" : "dark";
  state.theme = next;
  const root = typeof document !== "undefined" && document ? document.documentElement : null;
  if (root && root.dataset) root.dataset.theme = next;
  else if (root && typeof root.setAttribute === "function") root.setAttribute("data-theme", next);
  syncThemeChrome(next);
  if (opts.persist === true) {
    state.manualThemeToggled = true;
    state.explicitTheme = next;
    request("POST", "ui-preferences/save", null, { dark_mode: next === "dark" }).catch(() => {});
  }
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

async function loadPreferences() {
  try {
    const prefs = await request("GET", "ui-preferences");
    if (!prefs || typeof prefs !== "object") return;
    if (typeof prefs.palette === "string") {
      applyPalette(prefs.palette);
    }
    if (typeof prefs.dark_mode === "boolean" && prefs.dark_mode_saved !== false) {
      const want = prefs.dark_mode ? "dark" : "light";
      state.explicitTheme = want;
      if (!state.manualThemeToggled) {
        applyTheme(want, { persist: false });
      }
    }
  } catch (_) {}
}

function esc(value) {
  return String(value == null ? "" : value).replace(/[&<>"]/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[ch]);
}

function initials(name) {
  const text = String(name || "").trim();
  if (!text) return "?";
  const ch = Array.from(text)[0];
  return /[a-zA-Z]/.test(ch) ? ch.toUpperCase() : ch;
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
  if (window.AstrBotPluginPage) return window.AstrBotPluginPage;
  try {
    if (window.parent && window.parent !== window && window.parent.AstrBotPluginPage) return window.parent.AstrBotPluginPage;
  } catch (_) {}
  return null;
}

async function waitForBridge() {
  for (let index = 0; index < 40; index += 1) {
    const bridge = getBridge();
    if (bridge) return bridge;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  return null;
}

function unwrap(payload) {
  if (payload && typeof payload === "object" && payload.status === "error") {
    throw new Error(payload.message || payload.error || "请求失败");
  }
  if (payload && typeof payload === "object" && payload.success === false) {
    throw new Error(payload.error || "请求失败");
  }
  if (payload && typeof payload === "object" && payload.data !== undefined && payload.data !== null && typeof payload.data === "object") {
    return payload.data;
  }
  return payload;
}

// P13/P9：写操作统一补 CSRF 令牌与一次性确认 nonce。
// rawRequest 是底层通道，取令牌/取 nonce 时不能再次触发注入逻辑。
const WRITE_CONFIRM_ROUTES = new Set([
  "person/weight",
  "person/erase",
  "memory/delete",
  "core-memory/delete",
  "maintenance/clear_all",
  "maintenance/clear_scope",
  "import/livingmemory/run",
  "data/import/run",
  "portrait/govern",
  "maintenance/audit/apply",
  "maintenance/audit/rollback",
  "conversation-import/rollback",
  "config/module/update",
]);

let csrfTokenCache = { token: "", expiresAt: 0 };

async function ensureCsrfToken() {
  const now = Date.now();
  if (csrfTokenCache.token && csrfTokenCache.expiresAt > now + 5000) {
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

async function requestNonce(route, payload, token) {
  try {
    const body = { route: "/" + route, payload: payload || {} };
    if (token) body.csrf_token = token;
    const data = await rawRequest("POST", "ui/confirm-nonce", null, body);
    return data && typeof data.confirm === "string" ? data.confirm : "";
  } catch (error) {
    return "";
  }
}

async function secureWriteBody(path, body) {
  const route = String(path || "").replace(/^\/+/, "");
  const payload = Object.assign({}, body || {});
  const token = await ensureCsrfToken();
  if (token) payload.csrf_token = token;
  if (WRITE_CONFIRM_ROUTES.has(route)) {
    const nonce = await requestNonce(route, payload, token);
    if (nonce) payload.confirm = nonce;
  }
  return payload;
}

async function request(method, path, params, body) {
  const payload = method === "GET" ? body : await secureWriteBody(path, body);
  return rawRequest(method, path, params, payload);
}

async function rawRequest(method, path, params, body) {
  const bridge = getBridge() || (await waitForBridge());
  if (bridge && typeof bridge.apiGet === "function") {
    if (method === "GET") {
      const query = params && Object.keys(params).length ? params : undefined;
      const data = await bridge.apiGet(`${PAGE_ENDPOINT_PREFIX}/${path}`, query);
      return unwrap(data);
    }
    const data = await bridge.apiPost(`${PAGE_ENDPOINT_PREFIX}/${path}`, body || {});
    return unwrap(data);
  }
  const url = new URL(`${API}/${path}`, location.origin);
  Object.entries(params || {}).forEach(([key, value]) => {
    if (value !== "" && value != null) url.searchParams.set(key, value);
  });
  const response = await fetch(url.toString(), {
    method,
    credentials: "same-origin",
    cache: "no-store",
    headers: method === "GET" ? undefined : { "Content-Type": "application/json" },
    body: method === "GET" ? undefined : JSON.stringify(body || {}),
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return unwrap(await response.json());
}

function personParams(extra) {
  const params = Object.assign({}, extra || {});
  if (state.botId) params.bot_id = state.botId;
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

async function load(options) {
  const silent = Boolean(options && options.silent);
  if (state.loading) return;
  state.loading = true;
  if (!silent) {
    loading.hidden = false;
    empty.hidden = true;
    grid.innerHTML = "";
  }
  try {
    const activeQuery = state.query;
    const data = await request("GET", "people", personParams({ q: activeQuery, sort: state.sort, limit: 120 }));
    let items = Array.isArray(data.items) ? data.items : [];
    let total = Number(data.total || items.length);
    state.bots = Array.isArray(data.bots) ? data.bots : [];
    if (!activeQuery) {
      state.allItems = items.slice();
      state.allTotal = total;
      state.allBotId = state.botId;
      state.personIndex = null;
    } else if (!items.length && state.allBotId === state.botId && state.allItems.length > 0 && getSearchEngine()) {
      const pinyinHits = searchPeopleLocally(activeQuery);
      if (pinyinHits.length) {
        items = pinyinHits;
        total = pinyinHits.length;
      }
    }
    state.items = items;
    state.total = total;
    renderSummary();
    renderBotFilter();
    renderGrid();
  } catch (error) {
    loading.hidden = true;
    if (!silent || !state.items.length) {
      subtitle.textContent = "没连上她…";
      empty.hidden = false;
    }
    toast(`翻记忆失败：${error.message || error}`);
  } finally {
    state.loading = false;
    loading.hidden = true;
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
  node.hidden = false;
  node.innerHTML = `<summary>记忆整理：待处理 <b>${safeInt(status.pending_batches)}</b> 批</summary>
    <p>全局状态，包含所有机器人。最老等待 ${formatWaitDuration(status.oldest_wait_seconds)}。
    ${waits || "没有有效待处理批次"}。</p>
    <p>未分批原文 ${safeInt(originals.events)} 条，下一轮达到条件且身份有效 ${safeInt(originals.eligible_events)} 条。
    正式会话记忆 ${safeInt(progress.adopted_memories)} 条，待审候选 ${safeInt(progress.review_candidates)} 条，隔离批次 ${safeInt(progress.quarantined_batches)} 批。</p>
    <p>查看状态不会调用模型或通过候选。<a data-console-link href="${esc(pageHref("./legacy.html"))}">在完整控制台查看详细等待原因</a></p>`;
}

function renderSummary() {
  const imprint = state.items.filter((item) => item.band === "imprint").length;
  summary.hidden = false;
  summary.innerHTML = state.total
    ? `她心里记着 <b>${state.total}</b> 个人${imprint ? `，其中 <b>${imprint}</b> 个是刻骨的` : ""}。`
    : "";
  subtitle.textContent = state.total ? "点开任何一个人，都能改她怎么叫、怎么想这个人。" : "正在想…";
}

function renderBotFilter() {
  if (state.bots.length <= 1) {
    botFilter.hidden = true;
    return;
  }
  botFilter.hidden = false;
  botFilter.innerHTML = [`<option value="">所有 bot</option>`].concat(
    state.bots.map((bot) => `<option value="${esc(bot.bot_id)}"${bot.bot_id === state.botId ? " selected" : ""}>${esc(bot.bot_id)}（${bot.people} 人）</option>`),
  ).join("");
}

function renderGrid() {
  if (!state.items.length) {
    const hasQuery = Boolean(state.query || state.botId);
    empty.hidden = false;
    empty.innerHTML = hasQuery
      ? "<h2>这个人她还没记住</h2><p>换个名字试试，或者清掉筛选。她只会记住真的聊过的人。</p>"
      : `<h2>她还没记住谁</h2><p>等有人跟她多聊几次，人就会自己长出来。这里不用配置，她本来就在记。</p><p class="dim">想看她把每句话记成了什么？去 <a data-console-link href="${esc(pageHref("./legacy.html"))}">完整控制台</a> 翻记忆库。</p>`;
    return;
  }
  empty.hidden = true;
  grid.innerHTML = state.items.map((item) => {
    const top = Array.isArray(item.top) ? item.top.slice(0, 1) : [];
    const chips = [`<span class="chip band ${bandClass(item.band)}">${esc(item.band_label)}</span>`];
    if (item.address) chips.push(`<span class="chip">叫她「${esc(item.address)}」</span>`);
    if (item.relation_label) chips.push(`<span class="chip">${esc(item.relation_label)}</span>`);
    // 一张卡代表一个人：这个人要是在多个 bot / 平台下都被记过，点开时
    // 不能再按主行的 bot/平台过滤，不然详情只显示其中一份。
    const spansRows =
      (Array.isArray(item.platforms) ? item.platforms.length : 0) > 1 ||
      (Array.isArray(item.bot_ids) ? item.bot_ids.length : 0) > 1;
    const platform = spansRows ? "" : item.platform || "";
    const botId = spansRows ? "" : item.bot_id || "";
    return `<button class="card" type="button" data-user="${esc(item.user_id)}" data-platform="${esc(platform)}" data-bot="${esc(botId)}">
      <div class="card-head">
        <span class="avatar">${esc(initials(item.display_name))}</span>
        <div class="who"><div class="name">${esc(item.display_name)}</div><div class="sub">${esc(fmtDays(item.days_since_last))}</div></div>
      </div>
      <div class="chips">${chips.join("")}</div>
      <div class="bar" title="分量 ${esc(item.weight)}"><span style="width:${Math.max(3, Math.min(100, Number(item.weight) || 0))}%"></span></div>
      <div class="meta">${item.memory_count} 件事${item.imprint_count ? ` · ${item.imprint_count} 件刻骨` : ""}</div>
      ${top.length ? `<ul class="memories">${top.map((entry) => `<li>${esc(entry.content)}</li>`).join("")}</ul>` : ""}
    </button>`;
  }).join("");
  grid.querySelectorAll(".card").forEach((card) => {
    card.addEventListener("click", () => openPerson(card.dataset.user, card.dataset.platform, card.dataset.bot));
  });
}

let drawerRequestSeq = 0;

function closeDrawer() {
  drawerRequestSeq += 1;
  drawer.hidden = true;
  scrim.hidden = true;
  state.selected = null;
  state.selectedScope = { platform: "", bot_id: "" };
}

async function openPerson(userId, platform, botId, options) {
  const opts = options || {};
  const nextPlatform = platform || "";
  const nextBotId = botId || "";
  const prevScope = state.selectedScope || {};
  const sameOpenPerson =
    !drawer.hidden &&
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
  drawer.hidden = false;
  scrim.hidden = false;
  if (!silent) {
    drawerBody.innerHTML = `<p class="loading">正在翻开她的记忆…</p>`;
    drawer.scrollTop = 0;
  }
  // 记住这次是从哪个范围点开的：合并卡点开时是空的，表示「这个人」，
  // 后续改分量、擦除都该按人算，而不是按详情回填的某个平台。
  state.selectedScope = { platform: nextPlatform, bot_id: nextBotId };
  try {
    const data = await request("GET", "person", { user_id: userId, platform: nextPlatform, bot_id: nextBotId });
    if (reqSeq !== drawerRequestSeq || drawer.hidden) return;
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
    if (reqSeq !== drawerRequestSeq || drawer.hidden) return;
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

function renderDrawer(data) {
  const profile = data.profile && typeof data.profile === "object" ? data.profile : {};
  const weight = data.weight && typeof data.weight === "object" ? data.weight : {};
  const memories = Array.isArray(data.memories) ? data.memories : [];
  const name = data.display_name || data.user_id;
  const chips = [`<span class="chip band ${bandClass(weight.band)}">${esc(weight.band_label || weightText(weight.weight))}</span>`];
  if (profile.relation_label) chips.push(`<span class="chip">${esc(profile.relation_label)}</span>`);
  const memoryItems = memories.length
    ? memories.map((item) => {
      const tier = item.tier === "imprint" ? "刻骨" : item.tier === "important" ? "重要" : "普通";
      return `<li>
        <div class="text">${esc(item.content)}</div>
        <div class="line"><span>${esc(tier)}</span><span>·</span><span>${esc(item.memory_type || "")}</span><span>·</span><span>${esc(item.occurred_at || "")}</span>
          <button type="button" data-forget="${esc(item.id)}">让她忘掉这条</button>
        </div>
      </li>`;
    }).join("")
    : `<li><div class="text">她还没给这个人写下什么。</div></li>`;
  drawerBody.innerHTML = `
    <div class="person-head">
      <span class="avatar">${esc(initials(name))}</span>
      <div><h2>${esc(name)}</h2><div class="sub">${esc(data.user_id)}${data.platform ? ` · ${esc(data.platform)}` : ""}</div></div>
    </div>
    <div class="chips">${chips.join("")}</div>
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
      <h3>她记得这个人的事（${Number(data.total) || memories.length} 条）</h3>
      <ul class="detail-list">${memoryItems}</ul>
      <p class="tip">「让她忘掉这条」只是把这条放轻（不再主动想起），原文还在记忆库里，随时能翻回来。</p>
    </div>
    <div class="block danger">
      <h3>擦掉这个人</h3>
      <p class="tip">会把她对 ${esc(name)} 的分量、称呼、关系、备注和相关记忆一起删掉，删了找不回来。要是只想让她少提，用上面「让她忘掉这条」就够了。</p>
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
  el("saveBtn").addEventListener("click", savePerson);
  el("resetWeightBtn").addEventListener("click", resetWeight);
  el("erasePersonBtn").addEventListener("click", erasePerson);
  el("eraseConfirmInput").addEventListener("keydown", (event) => {
    if (event && (event.isComposing || event.keyCode === 229)) return;
    if (event.key === "Enter") erasePerson();
  });
  drawerBody.querySelectorAll("[data-forget]").forEach((button) => {
    button.addEventListener("click", () => forgetMemory(button.dataset.forget));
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

async function forgetMemory(memoryId) {
  if (!memoryId) return;
  const data = state.selected;
  const scope = personScope();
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
    state.items = state.allItems.slice();
    state.total = state.allTotal;
    renderSummary();
    renderGrid();
    return;
  }
  if (state.query && canUseLocalPeopleSearch()) {
    const matched = searchPeopleLocally(state.query);
    state.items = matched;
    state.total = matched.length;
    renderSummary();
    renderGrid();
    return;
  }
  load();
}
function schedulePeopleSearch() {
  clearTimeout(searchTimer);
  const delay = canUseLocalPeopleSearch() ? 90 : 260;
  searchTimer = setTimeout(applyPeopleSearch, delay);
}
search.addEventListener("compositionstart", () => {
  searchComposing = true;
  clearTimeout(searchTimer);
});
search.addEventListener("compositionend", () => {
  searchComposing = false;
  schedulePeopleSearch();
});
search.addEventListener("input", (event) => {
  if (searchComposing || (event && event.isComposing)) return;
  schedulePeopleSearch();
});
search.addEventListener("keydown", (event) => {
  if (searchComposing || (event && (event.isComposing || event.keyCode === 229))) return;
  if (event && event.key === "Enter") {
    clearTimeout(searchTimer);
    applyPeopleSearch();
  }
});

/* ============================================================
   全局配置与视图快搜（Ctrl+K / Cmd+K / / 快捷键 + 顶栏入口）
   ============================================================ */
const PEOPLE_MODULE_LABELS = {
  appearance: "外观",
  memory_capture: "记忆捕获",
  scope_control: "范围控制",
  portrait: "统一画像",
  memory_assertions: "记忆断言",
  memory_summary: "记忆摘要",
  historical_chat_import: "历史聊天导入",
  retrieval: "检索",
  retrieval_advanced: "检索进阶",
  source_semantic: "原文语义",
  memory_injection: "记忆注入",
  memory_humanization: "拟人化记忆",
  conversation_memory: "对话记忆",
  conversation_memory_advanced: "对话记忆进阶",
  core_memory: "核心记忆",
  context_orchestration: "上下文编排",
  context_orchestration_advanced: "上下文编排进阶",
  persona_memory: "记得这个人",
  private_companion_bridge: "陪伴桥接",
  visibility: "可见性",
  memory_tools: "记忆工具",
  memory_reconstruction: "记忆重建",
  knowledge_graph: "知识图谱",
  livingmemory_migration: "旧版记忆迁移",
  maintenance: "维护",
  maintenance_audit: "记忆审计",
  maintenance_decay: "记忆衰减",
  startup: "启动",
  performance: "性能调优",
  identity: "跨平台身份",
};

const PEOPLE_PERF_PARAM_ALIASES = {
  "performance.sqlite_cache_size_mb": ["页缓存", "cache_size", "sqlite缓存", "省内存", "低配机", "数据库缓存"],
  "performance.sqlite_mmap_size_mb": ["内存映射", "mmap", "mmap_size", "机械硬盘", "NAS", "卡顿"],
  "performance.sqlite_read_pool_size": ["连接池", "读连接池", "并发读", "read_pool", "多群卡顿"],
  "performance.sqlite_synchronous": ["落盘", "同步策略", "synchronous", "机械硬盘", "防断电", "写盘"],
  "retrieval_advanced.vector_precision": ["向量精度", "半精度", "float16", "float32", "省内存", "瘦身"],
  "retrieval_advanced.vector_snapshot_cache_mb": ["向量缓存", "快照缓存", "vector_snapshot_cache_mb", "省内存", "大内存"],
  "retrieval_advanced.startup_vector_warmup_enabled": ["启动预热", "向量预热", "冷启动", "开机卡顿"],
  "retrieval_advanced.embedding_background_concurrency": ["向量并发", "补索引并发", "限流"],
  "memory_injection.hook_request_budget_seconds": ["钩子预算", "超时预算", "等待上限", "卡顿", "漏记忆"],
  "retrieval_advanced.recall_latency_budget_ms": ["召回预算", "精排预算", "延迟", "卡顿"],
  "maintenance.wal_checkpoint_min_bytes": ["WAL", "wal截断", "日志阈值", "释放空间"],
  "startup.background_grace_seconds": ["启动宽限期", "错峰启动", "开机卡顿"],
};

const PEOPLE_QUICK_CHIPS = [
  "性能调优",
  "一键瘦身",
  "向量存储精度",
  "跨群衔接",
  "拟人化记忆",
  "记得这个人",
  "配色主题",
  "总结模型",
  "待复核",
  "旧版记忆迁移",
];

const PEOPLE_STATIC_SHORTCUTS = [
  {
    key: "performance.tuning",
    viewId: "performance",
    focusTarget: "",
    title: "性能调优（5 档一键配置）",
    group: "快捷入口 · 设置",
    desc: "自动识别本机/Docker 内存，在智能自动、省资源、均衡推荐、高性能、慢盘兼容间一键切换，也可展开微调 12 项底层参数。",
    aliases: ["性能调优", "性能档位", "省资源", "均衡推荐", "高性能", "慢盘兼容", "智能自动", "低配机", "机械硬盘", "NAS", "卡顿", "OOM", "performance"],
    priority: 24,
  },
  {
    key: "performance.tier.auto",
    viewId: "performance",
    focusTarget: "tier:auto",
    title: "性能档位 · 智能自动（默认推荐）",
    group: "性能调优",
    desc: "自动探测物理内存与容器 cgroup 内存上限，自动选择最稳妥档位并开启防爆限幅。",
    aliases: ["智能自动", "自动档", "自动识别", "容器内存", "cgroup", "auto"],
    priority: 10,
  },
  {
    key: "performance.tier.eco",
    viewId: "performance",
    focusTarget: "tier:eco",
    title: "性能档位 · 省资源（1–2G 低配云服 / 容器）",
    group: "性能调优",
    desc: "向量半精度省 75% 空间、关闭 mmap 与启动预热、缩小页缓存与并发读连接池，防止低配机器 OOM。",
    aliases: ["省资源", "低配机", "低内存", "省内存", "容器", "Docker", "eco", "OOM"],
    priority: 10,
  },
  {
    key: "performance.tier.balanced",
    viewId: "performance",
    focusTarget: "tier:balanced",
    title: "性能档位 · 均衡推荐（4–8G 日常主机）",
    group: "性能调优",
    desc: "标准精度无损召回，32MB 页缓存 + 256MB mmap + 3–6 路并发读池，速度与内存兼顾。",
    aliases: ["均衡推荐", "均衡", "常规", "balanced"],
    priority: 10,
  },
  {
    key: "performance.tier.turbo",
    viewId: "performance",
    focusTarget: "tier:turbo",
    title: "性能档位 · 高性能（16G+ 桌面机 / 大记忆库）",
    group: "性能调优",
    desc: "64MB 页缓存 + 最高 1GB 内存映射 + 6–12 路并行读连接池，海量记忆与多群高并发依然丝滑。",
    aliases: ["高性能", "大内存", "大库", "多群", "turbo"],
    priority: 10,
  },
  {
    key: "performance.tier.compat",
    viewId: "performance",
    focusTarget: "tier:compat",
    title: "性能档位 · 慢盘 / 稳妥兼容（机械硬盘 / NAS / 弱网）",
    group: "性能调优",
    desc: "关闭 mmap、开启 FULL 严格落盘保护，并将回复前记忆等待上限放宽至 5 秒减少偶发超时。",
    aliases: ["慢盘", "慢盘兼容", "稳妥兼容", "机械硬盘", "HDD", "NAS", "弱网", "防断电", "compat"],
    priority: 10,
  },
  {
    key: "maintenance.db_optimize",
    viewId: "migrate",
    focusTarget: "dbHealthCard",
    title: "数据库体检与一键瘦身",
    group: "快捷入口 · 维护与迁移",
    desc: "查看主库 / WAL / 副库体积、可回收空闲页与向量精度分布；支持一键常规无损瘦身与深度整理压缩（全量 VACUUM）。",
    aliases: ["数据库体检", "一键瘦身", "数据库瘦身", "瘦身", "体检", "压缩", "深度压缩", "释放空间", "空闲页", "VACUUM", "freelist", "db_health", "db_optimize"],
    priority: 24,
  },
  {
    key: "migrate.export",
    viewId: "migrate",
    focusTarget: "portableExportBtn",
    title: "导出可移植记忆数据（JSONL）",
    group: "快捷入口 · 维护与迁移",
    desc: "一键导出记忆、身份、关系、时间线与 ACL 为 UTF-8 JSONL 备份文件。",
    aliases: ["导出", "导出记忆", "备份记忆", "jsonl", "可移植数据", "export"],
    priority: 14,
  },
  {
    key: "migrate.import",
    viewId: "migrate",
    focusTarget: "portablePath",
    title: "导入 JSONL 记忆数据",
    group: "快捷入口 · 维护与迁移",
    desc: "预览并导入允许目录内的可移植 JSONL 备份文件。",
    aliases: ["导入", "导入记忆", "导入jsonl", "恢复备份", "import"],
    priority: 12,
  },
  {
    key: "migrate.livingmemory",
    viewId: "migrate",
    focusTarget: "lmPath",
    title: "LivingMemory 旧库预览与迁移",
    group: "快捷入口 · 维护与迁移",
    desc: "扫描或指定 LivingMemory 数据库路径，预览可导入数量并执行迁移或内容修复。",
    aliases: ["livingmemory", "旧库迁移", "旧版迁移", "导入旧库", "内容修复"],
    priority: 14,
  },
  {
    key: "migrate.maintenance",
    viewId: "migrate",
    focusTarget: "maintenanceBtn",
    title: "手动运行维护检查",
    group: "快捷入口 · 维护与迁移",
    desc: "修复索引、刷新统计并整理数据库状态。",
    aliases: ["运行维护", "维护检查", "修复索引", "手动维护"],
    priority: 10,
  },
  {
    key: "migrate.audit",
    viewId: "migrate",
    focusTarget: "auditPreviewBtn",
    title: "可回滚记忆审计（预览 / 应用 / 回滚）",
    group: "快捷入口 · 维护与迁移",
    desc: "生成证据约束的审计预览，确认后应用，已应用批次支持随时回滚。",
    aliases: ["记忆审计", "审计预览", "回滚", "audit", "rollback"],
    priority: 10,
  },
  {
    key: "migrate.clear_all",
    viewId: "migrate",
    focusTarget: "clearAllBtn",
    title: "清空全部记忆（先自动备份）",
    group: "快捷入口 · 维护与迁移",
    desc: "清空前自动备份数据库，再删除记忆、权限规则、时间线、关系、身份与注入日志。",
    aliases: ["清空记忆", "清空全部记忆", "重置记忆", "删库", "clear_all"],
    priority: 8,
  },
  {
    key: "acl.matrix",
    viewId: "acl",
    focusTarget: "aclQuery",
    title: "跨窗口授权矩阵与单窗口策略",
    group: "快捷入口 · 权限拓扑",
    desc: "可视化管理私聊与群聊窗口之间的跨窗口读取授权（允许 / 拒绝）与窗口读写策略。",
    aliases: ["授权矩阵", "权限拓扑", "跨窗口权限", "窗口策略", "隔离", "acl"],
    priority: 12,
  },
  {
    key: "acl.scope",
    viewId: "acl",
    focusTarget: "aclScopeSave",
    title: "私聊 / 群聊范围快捷开关",
    group: "快捷入口 · 权限拓扑",
    desc: "集中开关私聊与群聊的捕获、召回及参与拓扑能力，关闭不删除已有记忆。",
    aliases: ["范围开关", "私聊开关", "群聊开关", "范围控制", "scope_control"],
    priority: 10,
  },
];

const PEOPLE_CONSOLE_VIEWS = [
  { viewId: "overview", title: "总览", group: "面板视图 · 总览", desc: "记忆库、范围与联动的整体状态" },
  { viewId: "navigate", title: "记忆导航", group: "面板视图 · 记忆库", desc: "按范围与对象快速定位记忆" },
  { viewId: "inspect", title: "记忆检视", group: "面板视图 · 记忆库", desc: "筛选、查看与编辑每条记忆原文与证据" },
  { viewId: "core", title: "核心记忆", group: "面板视图 · 记忆库", desc: "新建、编辑与提炼常驻核心记忆块" },
  { viewId: "botlife", title: "Bot 日程与相册", group: "面板视图 · 记忆库", desc: "查看她的日程片段与个人相册" },
  { viewId: "microscope", title: "记忆显微镜", group: "面板视图 · 洞察", desc: "输入问句测试记忆召回排序与命中细节" },
  { viewId: "synergy", title: "互动协同", group: "面板视图 · 洞察", desc: "查看各模块之间的记忆协同状态" },
  { viewId: "companion", title: "陪伴插件联动", group: "面板视图 · 联动", desc: "查看与「我会永远陪着你」的桥接联动状态" },
  { viewId: "external", title: "外部接口记忆", group: "面板视图 · 联动", desc: "浏览其他插件写入的外部记忆记录" },
  { viewId: "chatimport", title: "历史聊天导入", group: "面板视图 · 导入", desc: "从 QQ 历史记录或聊天文件整理导入长期记忆" },
  { viewId: "migrate", title: "维护与迁移", group: "面板视图 · 导入", desc: "数据库体检瘦身、功能预设、导入导出与 LivingMemory 迁移" },
  { viewId: "queue", title: "总结队列", group: "面板视图 · 导入", desc: "查看待整理的对话摘要批次队列" },
  { viewId: "quarantine", title: "待修复批次", group: "面板视图 · 导入", desc: "复核被隔离或待审核的记忆批次" },
  { viewId: "processed", title: "已处理批次", group: "面板视图 · 导入", desc: "回看历史已完成的记忆总结批次" },
  { viewId: "config", title: "模块配置", group: "面板视图 · 设置", desc: "按模块调整全部插件配置项，保存后立即生效" },
  { viewId: "performance", title: "性能调优", group: "面板视图 · 设置", desc: "按机器配置选择 5 档统一性能策略，或展开微调 12 项底层参数" },
  { viewId: "acl", title: "权限拓扑", group: "面板视图 · 设置", desc: "可视化配置跨窗口读写授权与范围开关" },
];

const configSearch = {
  open: false,
  query: "",
  selectedIndex: 0,
  loading: false,
  error: "",
  schema: null,
  schemaRef: null,
  peopleRef: null,
  moduleCount: 0,
  fieldCount: 0,
  catalog: [],
  index: null,
  hits: [],
  composing: false,
  debounceTimer: 0,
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

function isPeopleImeEvent(event, composingFlag) {
  return Boolean(composingFlag || (event && (event.isComposing || event.keyCode === 229)));
}

function prefersReducedMotionPeople() {
  try {
    return Boolean(typeof window !== "undefined" && window && typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  } catch (_) {
    return false;
  }
}

function peopleModuleLabel(id, modSchema) {
  if (PEOPLE_MODULE_LABELS[id]) return PEOPLE_MODULE_LABELS[id];
  const desc = String((modSchema && modSchema.description) || "").trim();
  return desc || String(id || "");
}

function buildPeopleConfigCatalog(schemaData) {
  const schema = (schemaData && schemaData.schema) || {};
  const moduleIds = Object.keys(schema);
  const catalog = [];
  let fieldCount = 0;

  for (let m = 0; m < moduleIds.length; m += 1) {
    const moduleId = moduleIds[m];
    const modSchema = schema[moduleId] || {};
    const modLabel = peopleModuleLabel(moduleId, modSchema);
    const modSub = String(modSchema.hint || modSchema.description || "").trim();
    const items = modSchema.items || {};
    const fieldKeys = Object.keys(items);

    catalog.push({
      kind: "module",
      moduleId,
      moduleLabel: modLabel,
      fieldKey: "",
      title: modLabel,
      group: "模块配置",
      desc: modSub && modSub !== modLabel ? modSub : `包含 ${fieldKeys.length} 个配置项`,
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
      const title = String(item.description || "").trim() || fieldKey;
      const hint = String(item.hint || "").trim();
      const perfAliases = PEOPLE_PERF_PARAM_ALIASES[fullKey] || null;
      const aliases = [moduleId, fieldKey, fullKey];
      const opts = Array.isArray(item.options) ? item.options : Array.isArray(item.enum) ? item.enum : [];
      opts.forEach((o) => aliases.push(String(o)));
      if (perfAliases) perfAliases.forEach((a) => aliases.push(a));

      catalog.push({
        kind: "field",
        moduleId,
        moduleLabel: modLabel,
        fieldKey,
        perfParamKey: perfAliases ? fullKey : "",
        title,
        group: perfAliases ? "性能调优 · 高级微调" : modLabel,
        desc: hint,
        key: fullKey,
        aliases,
        priority: perfAliases ? 16 : 6,
      });
    }
  }

  PEOPLE_STATIC_SHORTCUTS.forEach((sc) => {
    catalog.push({
      kind: "action",
      viewId: sc.viewId,
      focusTarget: sc.focusTarget || "",
      moduleId: "",
      moduleLabel: sc.group,
      fieldKey: "",
      title: sc.title,
      group: sc.group,
      desc: sc.desc,
      key: sc.key,
      aliases: sc.aliases || [],
      priority: sc.priority || 10,
    });
  });

  PEOPLE_CONSOLE_VIEWS.forEach((vw) => {
    catalog.push({
      kind: "view",
      viewId: vw.viewId,
      focusTarget: "",
      moduleId: "",
      moduleLabel: vw.group,
      fieldKey: "",
      title: vw.title,
      group: vw.group,
      desc: vw.desc,
      key: vw.viewId,
      aliases: [vw.group, vw.viewId],
      priority: -4,
    });
  });

  if (Array.isArray(state.allItems) && state.allItems.length) {
    state.allItems.forEach((person) => {
      const spansRows =
        (Array.isArray(person.platforms) ? person.platforms.length : 0) > 1 ||
        (Array.isArray(person.bot_ids) ? person.bot_ids.length : 0) > 1;
      catalog.push({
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

  return { catalog, moduleCount: moduleIds.length, fieldCount };
}

function ensurePeopleConfigIndex() {
  const schemaMarker = configSearch.schema && configSearch.schema.schema ? configSearch.schema : "__static_only__";
  const peopleMarker = state.allItems;
  if (configSearch.schemaRef === schemaMarker && configSearch.peopleRef === peopleMarker && configSearch.index) {
    return configSearch.index;
  }
  const built = buildPeopleConfigCatalog(configSearch.schema || { schema: {} });
  configSearch.schemaRef = schemaMarker;
  configSearch.peopleRef = peopleMarker;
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

function runPeopleConfigSearch(rawQuery) {
  const query = String(rawQuery || "").trim();
  const index = ensurePeopleConfigIndex();
  if (!query || !index) return [];
  const engine = getSearchEngine();
  if (engine && typeof engine.search === "function" && !index.fallback) {
    return engine.search(index, query, { limit: 36 });
  }
  const lower = query.toLowerCase();
  return (index.items || [])
    .filter((it) => [it.group, it.title, it.key, it.desc].concat(it.aliases || []).join(" ").toLowerCase().includes(lower))
    .slice(0, 36)
    .map((item) => ({ item, score: 100, matchKind: "exact", reason: "", matchedAlias: "", matchedTerms: [query] }));
}

function highlightPeopleSearchText(text, matchedTerms) {
  const engine = getSearchEngine();
  if (engine && typeof engine.highlight === "function") {
    return engine.highlight(text, matchedTerms, { markClass: "cfg-search-mark" });
  }
  return esc(text);
}

async function ensurePeopleConfigSchemaLoaded() {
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
  modal.innerHTML =
    '<div class="cfg-search-dialog" role="dialog" aria-modal="true" aria-labelledby="peopleCfgSearchTitle">' +
      '<div class="cfg-search-head">' +
        '<span class="cfg-search-icon" aria-hidden="true">' +
          '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">' +
            '<circle cx="7.2" cy="7.2" r="4.5"/><path d="M10.6 10.6L14 14"/>' +
          "</svg>" +
        "</span>" +
        '<input id="peopleConfigSearchInput" class="cfg-search-input" type="search" role="combobox" aria-autocomplete="list" aria-expanded="true" aria-controls="peopleConfigSearchBody" placeholder="搜索全部配置项、性能调优、面板视图或人物（如 向量精度 / xljd / 一键瘦身）" autocomplete="off" spellcheck="false" aria-label="全局配置与视图搜索" />' +
        '<button type="button" class="cfg-search-clear" id="peopleConfigSearchClear" aria-label="清空搜索" hidden>×</button>' +
        '<span class="cfg-search-count" id="peopleConfigSearchCount"></span>' +
        '<button type="button" class="cfg-search-esc" id="peopleConfigSearchClose" aria-label="关闭搜索">Esc</button>' +
      "</div>" +
      '<span id="peopleCfgSearchTitle" class="sr-only">全局配置与视图搜索</span>' +
      '<div class="cfg-search-body" id="peopleConfigSearchBody" role="listbox" aria-label="配置搜索结果"></div>' +
      '<div class="cfg-search-foot">' +
        '<span><kbd>↑</kbd><kbd>↓</kbd> 选择</span>' +
        '<span><kbd>Enter</kbd> 直达控制台对应项</span>' +
        '<span><kbd>Esc</kbd> 关闭</span>' +
        '<span class="cfg-search-foot-right">支持同义词 · 拼音首字母 · 错字容错</span>' +
      "</div>" +
    "</div>";

  modal.addEventListener("click", (event) => {
    if (event.target === modal) {
      closePeopleConfigSearch();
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
        activatePeopleConfigSearchHit(configSearch.hits[idx]);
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
      clearTimeout(configSearch.debounceTimer);
      configSearch.debounceTimer = 0;
    });
    input.addEventListener("compositionend", () => {
      configSearch.composing = false;
      configSearch.query = input.value;
      configSearch.selectedIndex = 0;
      schedulePeopleConfigRender(0);
    });
    input.addEventListener("input", (event) => {
      configSearch.query = input.value;
      configSearch.selectedIndex = 0;
      if (clearBtn) clearBtn.hidden = !input.value;
      if (isPeopleImeEvent(event, configSearch.composing)) return;
      schedulePeopleConfigRender(90);
    });
    input.addEventListener("keydown", (event) => {
      if (isPeopleImeEvent(event, configSearch.composing)) return;
      const key = String(event.key || "");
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
          activatePeopleConfigSearchHit(hit);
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

  ensurePeopleConfigIndex();
  const hasSchema = Boolean(configSearch.schema && configSearch.schema.schema);
  const statusBanner =
    !hasSchema && configSearch.loading
      ? '<div class="cfg-search-status-banner" role="status"><span>正在载入全部模块配置项… 快捷入口、面板视图与人物已可搜索</span></div>'
      : !hasSchema && configSearch.error
      ? `<div class="cfg-search-status-banner is-error" role="status"><span>模块配置暂未就绪（${esc(configSearch.error)}），仍可搜索快捷入口与视图</span><button type="button" class="cfg-search-retry" data-search-retry>重试</button></div>`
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
    const chipsHtml = PEOPLE_QUICK_CHIPS
      .map((label) => `<button type="button" class="cfg-search-chip" data-search-chip="${esc(label)}">${esc(label)}</button>`)
      .join("");
    const schema = (configSearch.schema && configSearch.schema.schema) || {};
    const featuredIds = [
      "retrieval_advanced",
      "conversation_memory_advanced",
      "memory_humanization",
      "persona_memory",
      "appearance",
      "memory_summary",
      "identity",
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
        '<div class="cfg-search-sec-label">快捷直达</div>' +
        `<div class="cfg-search-chips">${chipsHtml}</div>` +
        (modGrid ? `<div class="cfg-search-sec-label" style="margin-top:14px">常用配置模块</div><div class="cfg-search-modgrid">${modGrid}</div>` : "") +
      "</div>";
    return;
  }

  const hits = runPeopleConfigSearch(query);
  configSearch.hits = hits;
  if (configSearch.selectedIndex >= hits.length) configSearch.selectedIndex = 0;
  if (countEl) countEl.textContent = `命中 ${hits.length} 项`;

  if (!hits.length) {
    if (input && typeof input.removeAttribute === "function") input.removeAttribute("aria-activedescendant");
    const chipsHtml = PEOPLE_QUICK_CHIPS.slice(0, 5)
      .map((label) => `<button type="button" class="cfg-search-chip" data-search-chip="${esc(label)}">${esc(label)}</button>`)
      .join("");
    body.innerHTML =
      statusBanner +
      '<div class="cfg-search-empty">' +
        `<b>未找到与「${esc(query)}」匹配的设置或人物</b>` +
        "<span>可以尝试中文简称、同义词（如 省内存 / 跨群 / 一键瘦身）、拼音首字母（如 xljd / nrh）或英文键名</span>" +
        `<div class="cfg-search-chips" style="justify-content:center;margin-top:10px">${chipsHtml}</div>` +
      "</div>";
    return;
  }

  body.innerHTML =
    statusBanner +
    hits
      .map((hit, idx) => {
        const it = hit.item;
        const selected = idx === configSearch.selectedIndex;
        const tags = [];
        if (hit.matchKind === "alias" && hit.reason) {
          tags.push(`<span class="cfg-search-tag is-alias">${esc(hit.reason)}</span>`);
        } else if (hit.matchKind === "pinyin") {
          tags.push('<span class="cfg-search-tag is-pinyin">拼音</span>');
        } else if (hit.matchKind === "fuzzy") {
          tags.push('<span class="cfg-search-tag is-fuzzy">容错</span>');
        }
        if (it.perfParamKey) {
          tags.push('<span class="cfg-search-tag is-perf">性能调优</span>');
        } else if (it.kind === "person") {
          tags.push('<span class="cfg-search-tag">人物</span>');
        } else if (it.kind === "module") {
          tags.push(`<span class="cfg-search-tag">模块 · ${esc(it.fieldCount)} 项</span>`);
        } else if (it.kind === "action") {
          tags.push('<span class="cfg-search-tag">直达</span>');
        } else if (it.kind === "view") {
          tags.push('<span class="cfg-search-tag">视图</span>');
        }
        const crumb =
          `<span class="cfg-search-mod">${highlightPeopleSearchText(it.kind === "field" ? it.moduleLabel : it.group, hit.matchedTerms)}</span>` +
          '<span class="cfg-search-sep" aria-hidden="true">›</span>' +
          `<strong class="cfg-search-title">${highlightPeopleSearchText(it.title, hit.matchedTerms)}</strong>`;
        return (
          `<button type="button" id="peopleCfgOpt-${idx}" class="cfg-search-item${selected ? " is-selected" : ""}" role="option" aria-selected="${selected ? "true" : "false"}" data-search-hit="${idx}">` +
          `<div class="cfg-search-row-top"><div class="cfg-search-crumb">${crumb}</div>${tags.length ? `<div class="cfg-search-tags">${tags.join("")}</div>` : ""}</div>` +
          (it.desc ? `<div class="cfg-search-desc">${highlightPeopleSearchText(it.desc, hit.matchedTerms)}</div>` : "") +
          `<div class="cfg-search-key">${highlightPeopleSearchText(it.key, hit.matchedTerms)}</div>` +
          "</button>"
        );
      })
      .join("");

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

function resolvePeopleConfigHitHref(item) {
  if (!item || typeof item !== "object") return "";
  if (item.perfParamKey) {
    return consoleTargetHref({ view: "performance", focus: `param:${item.perfParamKey}` });
  }
  if ((item.kind === "view" || item.kind === "action") && item.viewId) {
    return consoleTargetHref({ view: item.viewId, focus: item.focusTarget || "" });
  }
  if (item.moduleId) {
    return consoleTargetHref({ view: "config", module: item.moduleId, field: item.fieldKey || "" });
  }
  return "";
}

function activatePeopleConfigSearchHit(hit) {
  const item = hit && hit.item;
  if (!item) return;
  closePeopleConfigSearch({ restoreFocus: false, immediate: true });
  if (item.kind === "person" && item.userId) {
    openPerson(item.userId, item.platform || "", item.botId || "");
    return;
  }
  const href = resolvePeopleConfigHitHref(item);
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
botFilter.addEventListener("change", () => { state.botId = botFilter.value; state.allItems = []; state.personIndex = null; load(); });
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
    target.setAttribute("href", pageHref("./legacy.html"));
  }
});
el("close").addEventListener("click", closeDrawer);
scrim.addEventListener("click", closeDrawer);
document.addEventListener("keydown", (event) => {
  const key = String((event && event.key) || "");
  if ((event && (event.ctrlKey || event.metaKey)) && !event.altKey && key.toLowerCase() === "k") {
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
    if (isPeopleImeEvent(event, configSearch.composing)) return;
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
    drawer.hidden &&
    !(el("personConfirm") && el("personConfirm").open) &&
    !isPeopleEditableTarget(event.target)
  ) {
    event.preventDefault();
    openPeopleConfigSearch();
    return;
  }
  if (key === "Escape" && !isPeopleImeEvent(event, false) && !(el("personConfirm") && el("personConfirm").open)) {
    closeDrawer();
  }
});

applyTheme(state.theme, { persist: false });
bindBridgeContext();
loadPreferences();
load();
loadRecoveryStatus();

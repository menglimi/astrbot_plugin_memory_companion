/* ============================================================
   记忆面板 · 我会牢牢记住你 · UI v2
   核心层：API / 状态 / 路由 / 主题 / 骨架
   ============================================================ */
"use strict";

// Keep the fallback on AstrBot's authenticated extension API.  The legacy
// /api/plug route is available across dashboard versions and does not depend
// on a dashboard cookie inside mobile WebViews; the page bridge remains the
// preferred transport when the page is embedded by AstrBot.
const API = "/api/plug/astrbot_plugin_memory_companion/page";
const PAGE_ENDPOINT_PREFIX = "page";
const TRANSPARENT_IMAGE = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==";
const THEME_KEY = "memory_companion_theme";
const NAV_KEY = "memory_companion_nav";
const MODE_KEY = "memory_companion_mode";
const PALETTE_KEY = "memory_companion_palette";
const DENSITY_KEY = "memory_companion_density";
const CUSTOM_CSS_KEY = "memory_companion_custom_css";
const READINESS_DISMISSED_KEY = "memory_companion_readiness_dismissed_v1";
const TOUR_SEEN_KEY = "memory_companion_tour_seen_v1";

function safeStorageGet(key) {
  try {
    const store = typeof window !== "undefined" && window ? window.localStorage : null;
    if (store && typeof store.getItem === "function") {
      return store.getItem(key);
    }
  } catch (error) { /* 忽略沙箱存储禁用 */ }
  return null;
}

function safeStorageSet(key, value) {
  try {
    const store = typeof window !== "undefined" && window ? window.localStorage : null;
    if (!store) return;
    if (value === null || value === undefined || value === "") {
      if (typeof store.removeItem === "function") store.removeItem(key);
    } else if (typeof store.setItem === "function") {
      store.setItem(key, String(value));
    }
  } catch (error) { /* 忽略沙箱存储禁用 */ }
}

function readUrlTheme() {
  try {
    if (typeof location === "undefined" || !location || typeof location.search !== "string") return "";
    if (typeof URLSearchParams !== "function") return "";
    const value = new URLSearchParams(location.search).get("theme");
    return value === "light" || value === "dark" ? value : "";
  } catch (error) {
    return "";
  }
}

/* ------------------------------------------------------------
   基础工具
   ------------------------------------------------------------ */
const $ = (sel, root) => {
  const target = root || (typeof document !== "undefined" ? document : null);
  return target && typeof target.querySelector === "function" ? target.querySelector(sel) : null;
};
const $$ = (sel, root) => {
  const target = root || (typeof document !== "undefined" ? document : null);
  return target && typeof target.querySelectorAll === "function" ? Array.from(target.querySelectorAll(sel)) : [];
};

function esc(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function compact(value, fallback) {
  const text = String(value ?? "").trim();
  return text || (fallback === undefined ? "" : fallback);
}

function num(value, digits) {
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return "-";
  const fixed = digits === undefined ? parsed.toFixed(2) : parsed.toFixed(digits);
  return fixed.replace(/\.0+$/, "").replace(/(\.\d*?)0+$/, "$1");
}

function int(value) {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? Math.round(parsed) : 0;
}

function fmtInt(value) {
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return "-";
  return Math.round(parsed).toLocaleString("zh-CN");
}

function fmtBytes(bytes) {
  const value = Number(bytes);
  if (!Number.isFinite(value) || value < 0) return "-";
  if (value === 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let idx = 0;
  let current = value;
  while (current >= 1024 && idx < units.length - 1) {
    current /= 1024;
    idx += 1;
  }
  const digits = idx === 0 ? 0 : current >= 100 ? 0 : current >= 10 ? 1 : 2;
  return num(current, digits) + " " + units[idx];
}

function fmtTime(value) {
  const text = compact(value);
  if (!text) return "-";
  const date = new Date(text);
  if (Number.isNaN(date.getTime())) return text;
  return date.toLocaleString("zh-CN", {
    year: "2-digit",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function fmtDate(value) {
  const text = compact(value);
  if (!text) return "-";
  const date = new Date(text);
  if (Number.isNaN(date.getTime())) return text;
  return date.toLocaleDateString("zh-CN", { month: "2-digit", day: "2-digit" });
}

function shortId(value) {
  const text = compact(value);
  if (!text) return "-";
  if (text.length <= 16) return text;
  return text.slice(0, 8) + "…" + text.slice(-4);
}

function clip(value, max) {
  const text = compact(value);
  if (!text) return "-";
  return text.length > max ? text.slice(0, max).trimEnd() + "…" : text;
}

function sleep(ms) {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

function clamp(value, min, max) {
  return Math.max(min, Math.min(max, value));
}

function arraysEqual(a, b) {
  if (!Array.isArray(a) || !Array.isArray(b)) return false;
  if (a.length !== b.length) return false;
  return a.every((item, index) => item === b[index]);
}

/* ------------------------------------------------------------
   图标
   ------------------------------------------------------------ */
const ICON_PATHS = {
  gauge: '<circle cx="8" cy="8" r="6"/><path d="M8 5.4v2.9l2 1.2"/>',
  library: '<path d="M3 3.4h3.4v11H3z"/><path d="M8 3.4h3v11H8z"/><path d="M11.6 4.6l2.8-.7v8.5l-2.8.7z"/>',
  compass: '<circle cx="8" cy="8" r="5.8"/><polygon points="10.8,5.2 9.2,9.2 5.2,10.8 6.8,6.8"/><circle cx="8" cy="8" r="0.75" fill="currentColor" stroke="none"/>',
  spark: '<circle cx="4.2" cy="11.2" r="1.4"/><circle cx="8.2" cy="4.4" r="1.4"/><circle cx="12.2" cy="9.4" r="1.4"/><path d="M5.1 10l2.4-4.3M9.2 5.5l2.2 2.8M5.6 11l5.2-1.2"/>',
  link: '<path d="M6.6 9.4l2.8-2.8"/><path d="M9.2 4.4l1.1-1.1a2.6 2.6 0 013.7 3.7l-1.1 1.1"/><path d="M6.8 11.6l-1.1 1.1a2.6 2.6 0 01-3.7-3.7l1.1-1.1"/>',
  download: '<path d="M8 2.4v7.2"/><path d="M4.9 6.7L8 9.8l3.1-3.1"/><path d="M2.6 12.2h10.8"/>',
  sliders: '<path d="M3 4.6h10M3 8h10M3 11.4h10"/><circle cx="6.2" cy="4.6" r="1.5"/><circle cx="10.4" cy="8" r="1.5"/><circle cx="5.4" cy="11.4" r="1.5"/>',
  chat: '<path d="M13.4 8.4c0 2.5-2.4 4.5-5.4 4.5-.7 0-1.4-.1-2-.3L2.6 13.6l.9-2.3A4.3 4.3 0 012.6 8.4c0-2.5 2.4-4.5 5.4-4.5s5.4 2 5.4 4.5z"/>',
  users: '<circle cx="6" cy="5.6" r="2.2"/><path d="M2.2 13.2c.3-2 1.9-3.2 3.8-3.2s3.5 1.2 3.8 3.2"/><path d="M11 3.6a2.2 2.2 0 010 4.2M12 10.4c1.5.3 2.5 1.4 2.7 2.8"/>',
  user: '<circle cx="8" cy="5.6" r="2.6"/><path d="M3.2 13.4c.5-2.2 2.4-3.5 4.8-3.5s4.3 1.3 4.8 3.5"/>',
  sun: '<circle cx="8" cy="8" r="2.8"/><path d="M8 1.6v1.6M8 12.8v1.6M1.6 8h1.6M12.8 8h1.6M3.5 3.5l1.1 1.1M11.4 11.4l1.1 1.1M12.5 3.5l-1.1 1.1M4.6 11.4l-1.1 1.1"/>',
  camera: '<path d="M2.4 5.6h2.2l1-1.6h4.8l1 1.6h2.2v7.2H2.4z"/><circle cx="8" cy="9" r="2.2"/>',
  star: '<path d="M8 2.2l1.8 3.9 4.2.5-3.1 2.9.8 4.2L8 11.6l-3.7 2.1.8-4.2L2 6.6l4.2-.5z"/>',
  scope: '<circle cx="8" cy="8" r="5.4"/><circle cx="8" cy="8" r="1.4"/><path d="M8 1.4v2M8 12.6v2M1.4 8h2M12.6 8h2"/>',
  shield: '<path d="M8 2.2l4.6 1.8v4c0 3-1.9 5-4.6 5.8C5.3 12.9 3.4 11 3.4 8v-4z"/><path d="M6.1 8l1.4 1.4 2.6-2.8"/>',
  plug: '<path d="M6 2.4v3.2M10 2.4v3.2"/><path d="M4 5.6h8v2.2a4 4 0 01-8 0z"/><path d="M8 11.8v1.8"/>',
  box: '<path d="M2.6 5.4L8 2.6l5.4 2.8v5.2L8 13.4 2.6 10.6z"/><path d="M2.6 5.4L8 8.2l5.4-2.8M8 8.2v5.2"/>',
  heart: '<path d="M8 13.2S2.6 10 2.6 6.2A2.9 2.9 0 018 4.9a2.9 2.9 0 015.4 1.3c0 3.8-5.4 7-5.4 7z"/>',
  clock: '<circle cx="8" cy="8" r="5.6"/><path d="M8 4.8V8l2.4 1.5"/>',
  tag: '<path d="M8.6 2.6H13v4.4l-6 6-4.4-4.4z"/><circle cx="10.4" cy="5.2" r="0.9"/>',
  db: '<ellipse cx="8" cy="4.2" rx="5" ry="2"/><path d="M3 4.2v7.6c0 1.1 2.2 2 5 2s5-.9 5-2V4.2"/><path d="M3 8c0 1.1 2.2 2 5 2s5-.9 5-2"/>',
  search: '<circle cx="7.2" cy="7.2" r="4.5"/><path d="M10.6 10.6L14 14"/>',
  more: '<rect x="2.6" y="2.6" width="4.4" height="4.4" rx="1.1"/><rect x="9" y="2.6" width="4.4" height="4.4" rx="1.1"/><rect x="2.6" y="9" width="4.4" height="4.4" rx="1.1"/><rect x="9" y="9" width="4.4" height="4.4" rx="1.1"/>',
};

function icon(name, cls) {
  const path = ICON_PATHS[name] || ICON_PATHS.box;
  return (
    '<span class="' + (cls || "nav-icon") + '" aria-hidden="true">' +
    '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" ' +
    'stroke-linecap="round" stroke-linejoin="round">' + path + "</svg></span>"
  );
}

/* ------------------------------------------------------------
   API 层
   ------------------------------------------------------------ */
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
  } catch (error) {
    return null;
  }
  return null;
}

function canUseHttpFallback() {
  return ["http:", "https:"].includes(window.location.protocol) && typeof window.fetch === "function";
}

function hasNativeBridge(bridge) {
  return Boolean(bridge && typeof bridge.apiGet === "function" && typeof bridge.apiPost === "function");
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
        await sleep(50);
      }
      const finalBridge = getBridge();
      if (hasNativeBridge(finalBridge)) return finalBridge;
      bridgeProbeSettled = true;
      return null;
    })();
  }
  return bridgeProbePromise;
}

function createLatestRequestGuard() {
  let seq = 0;
  let activeController = null;
  return {
    next() {
      seq += 1;
      if (activeController) {
        try {
          activeController.abort();
        } catch (error) { /* 忽略已中止异常 */ }
      }
      activeController = typeof AbortController === "function" ? new AbortController() : null;
      return {
        seq,
        signal: activeController ? activeController.signal : undefined,
      };
    },
    isCurrent(ticket) {
      return Boolean(ticket && ticket.seq === seq);
    },
    abort() {
      seq += 1;
      if (activeController) {
        try {
          activeController.abort();
        } catch (error) { /* 忽略已中止异常 */ }
        activeController = null;
      }
    },
    currentSeq() {
      return seq;
    },
  };
}
if (typeof window !== "undefined") {
  window.__MC_CREATE_LATEST_REQUEST_GUARD__ = createLatestRequestGuard;
}

const DEFAULT_API_TIMEOUT_MS = 45000;
const LONG_API_TIMEOUT_MS = 300000;
const LONG_API_TIMEOUT_ROUTES = new Set([
  "/maintenance/clear_all",
  "/maintenance/clear_scope",
  "/maintenance",
  "/maintenance/db-shrink",
  "/maintenance/backups/create",
  "/maintenance/backups/restore",
  "/maintenance/backups/verify",
  "/data/export",
  "/data/import/run",
  "/import/livingmemory/run",
  "/maintenance/repair_livingmemory_content",
  "/conversation-import/upload",
  "/conversation-import/start",
  "/conversation-import/rollback",
]);

function apiTimeoutMsFor(path) {
  const route = String(path || "").split("?")[0];
  return LONG_API_TIMEOUT_ROUTES.has(route) ? LONG_API_TIMEOUT_MS : DEFAULT_API_TIMEOUT_MS;
}

function withRequestTimeout(promise, timeoutMs, onTimeout, signal) {
  const ms = Number(timeoutMs);
  const hasTimeout = Number.isFinite(ms) && ms > 0;
  const setTimer = hasTimeout
    ? (typeof window !== "undefined" && window && typeof window.setTimeout === "function"
      ? window.setTimeout.bind(window)
      : typeof setTimeout === "function"
        ? setTimeout
        : null)
    : null;
  const clearTimer = hasTimeout
    ? (typeof window !== "undefined" && window && typeof window.clearTimeout === "function"
      ? window.clearTimeout.bind(window)
      : typeof clearTimeout === "function"
        ? clearTimeout
        : null)
    : null;
  if (!setTimer) {
    if (!signal) return promise;
    if (signal.aborted) return Promise.reject(makeAbortError());
    return new Promise((resolve, reject) => {
      const onAbort = () => reject(makeAbortError());
      if (typeof signal.addEventListener === "function") {
        signal.addEventListener("abort", onAbort, { once: true });
      }
      Promise.resolve(promise).then(resolve, reject).finally(() => {
        if (typeof signal.removeEventListener === "function") {
          try { signal.removeEventListener("abort", onAbort); } catch (_err) { /* 忽略清理异常 */ }
        }
      });
    });
  }
  let timer = null;
  let onAbort = null;
  const timeoutPromise = new Promise((_, reject) => {
    timer = setTimer(() => {
      if (typeof onTimeout === "function") {
        try { onTimeout(); } catch (_err) { /* 忽略中止异常 */ }
      }
      const err = new Error("操作响应超时，后台可能仍在处理，请稍后刷新页面核对状态");
      err.code = "REQUEST_TIMEOUT";
      reject(err);
    }, ms);
    if (timer && typeof timer.unref === "function") timer.unref();
    if (signal) {
      if (signal.aborted) {
        reject(makeAbortError());
      } else if (typeof signal.addEventListener === "function") {
        onAbort = () => reject(makeAbortError());
        signal.addEventListener("abort", onAbort, { once: true });
      }
    }
  });
  return Promise.race([promise, timeoutPromise]).finally(() => {
    if (timer !== null && clearTimer) clearTimer(timer);
    if (signal && onAbort && typeof signal.removeEventListener === "function") {
      try { signal.removeEventListener("abort", onAbort); } catch (_err) { /* 忽略清理异常 */ }
    }
  });
}

function isAbortError(error) {
  return Boolean(error && (error.name === "AbortError" || error.code === 20));
}

const openMemoryGuard = createLatestRequestGuard();
const viewNavigationGuard = createLatestRequestGuard();

let activeScopedRequestSignal = null;

function makeAbortError() {
  const err = new Error("Aborted");
  err.name = "AbortError";
  return err;
}

function createScopedApiGet(signal) {
  if (!signal) return apiGet;
  return (path, reqOptions) => apiGet(path, Object.assign({ signal }, reqOptions || {}));
}

function withRequestSignal(signal, fn) {
  const activeSignal = signal || undefined;
  const scopedGet = createScopedApiGet(activeSignal);
  const prev = activeScopedRequestSignal;
  activeScopedRequestSignal = activeSignal || null;
  try {
    return fn(activeSignal, scopedGet);
  } finally {
    activeScopedRequestSignal = prev;
  }
}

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

async function apiGet(path, options) {
  return apiRequest(path, Object.assign({ method: "GET" }, options || {}));
}

async function apiPost(path, payload, options) {
  return apiRequest(path, Object.assign({ method: "POST", body: payload || {} }, options || {}));
}

async function apiRequest(path, options) {
  options = options || {};
  const signal = options.signal || activeScopedRequestSignal || undefined;
  const method = (options.method || "GET").toUpperCase();
  const timeoutMs =
    options.timeoutMs !== undefined
      ? options.timeoutMs
      : typeof apiTimeoutMsFor === "function"
        ? apiTimeoutMsFor(path)
        : 0;
  const baseBody = method !== "GET" ? Object.assign({}, options.body || {}) : options.body;
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const forceCsrfRefresh = attempt > 0;
    if (signal && signal.aborted) throw makeAbortError();
    // 2.6.0：危险动作的确认口令与写操作的 CSRF 令牌统一在这里补齐，调用点保持原样。
    if (method !== "GET") {
      options.body = await withCsrfToken(baseBody, forceCsrfRefresh);
      options.body = await withConfirmation(path, options.body, forceCsrfRefresh);
    }
    if (signal && signal.aborted) throw makeAbortError();
    const httpAvailable = canUseHttpFallback();
    const bridge = getBridge() || await waitForBridge();
    if (signal && signal.aborted) throw makeAbortError();
    let data;
    try {
      if (bridge && typeof bridge.apiGet === "function" && typeof bridge.apiPost === "function") {
        data = await bridgeRequest(bridge, path, method, options.body, timeoutMs);
      } else if (httpAvailable) {
        data = await httpRequest(path, method, options.body, signal, timeoutMs);
      } else {
        throw new Error("未检测到 AstrBot 页面桥接，且当前页面不能使用同源 Web API");
      }
    } catch (error) {
      if (method !== "GET" && attempt === 0 && isCsrfRequiredError(error)) {
        invalidateCsrfTokenCache();
        continue;
      }
      throw error;
    }
    if (signal && signal.aborted) throw makeAbortError();
    if (typeof data === "string") {
      try {
        data = JSON.parse(data);
      } catch (error) {
        throw new Error(data);
      }
    }
    if (method !== "GET" && attempt === 0 && isCsrfRequiredError(null, data)) {
      invalidateCsrfTokenCache();
      continue;
    }
    if (data && data.status === "error") {
      const err = new Error(data.message || data.error || "请求失败");
      if (typeof data.error === "string") err.code = data.error;
      throw err;
    }
    if (!data || data.success === false) {
      const err = new Error(data && (data.message || data.error) ? (data.message || data.error) : "请求失败");
      if (data && typeof data.error === "string") err.code = data.error;
      throw err;
    }
    return guardPayload(data.data !== undefined ? data.data : data, path);
  }
}

// 与后端 _wrap_route 的确认口径一一对应：
// 删除类 DELETE:<id>、清空类 CLEAR:<scope>、擦人类 ERASE:<user_id>、
// 其余危险路由 CONFIRM:<route>。只有危险路由才注入，普通写入不受影响。
const CONFIRMATION_ROUTES = new Set([
  "/memory/delete",
  "/memories/batch",
  "/core-memory/delete",
  "/person/erase",
  "/person/weight",
  "/people/merge-legacy-bots",
  "/portrait/govern",
  "/maintenance/audit/apply",
  "/maintenance/audit/rollback",
  "/maintenance/mutation-ledger/rollback",
  "/data/import/run",
  "/conversation-import/rollback",
  "/maintenance/clear_all",
  "/maintenance/clear_scope",
  "/import/livingmemory/run",
  "/config/module/update",
  "/maintenance/summary_orphans/resolve",
]);

function canonicalConfirmation(route, payload) {
  if (route === "/memory/delete" || route === "/core-memory/delete") {
    return "DELETE:" + (payload.id || "");
  }
  if (route === "/person/erase") {
    return "ERASE:" + (payload.user_id || "");
  }
  if (route === "/maintenance/clear_all") {
    return "CLEAR:all";
  }
  if (route === "/maintenance/clear_scope") {
    return "CLEAR:" + (payload.target_type || payload.type || payload.scope || "");
  }
  return "CONFIRM:" + route;
}

// P13：写操作要带 CSRF 令牌。令牌由 GET /ui/csrf 下发（15 分钟有效）；
// 桥接通道无法自定义请求头，所以统一放进 body.csrf_token，服务端两种都收。
let csrfTokenCache = { token: "", expiresAt: 0 };

function payloadOf(data) {
  return data && data.data !== undefined ? data.data : data;
}

// 不经过 apiRequest 的底层请求：取令牌/取 nonce 时不能再次触发注入逻辑。
async function rawApiRequest(path, method, body) {
  const bridge = getBridge() || await waitForBridge();
  if (bridge && typeof bridge.apiGet === "function" && typeof bridge.apiPost === "function") {
    return bridgeRequest(bridge, path, method, body);
  }
  if (canUseHttpFallback()) return httpRequest(path, method, body);
  return null;
}

async function ensureCsrfToken(force) {
  const now = Date.now();
  if (!force && csrfTokenCache.token && csrfTokenCache.expiresAt > now + 5000) {
    return csrfTokenCache.token;
  }
  let data = null;
  try {
    data = await rawApiRequest("/ui/csrf", "GET", null);
  } catch (error) {
    return "";
  }
  const body = payloadOf(data);
  const token = body && typeof body.token === "string" ? body.token : "";
  if (!token) return "";
  const ttl = Number(body.expires_in) > 0 ? Number(body.expires_in) : 900;
  csrfTokenCache = { token: token, expiresAt: now + ttl * 1000 };
  return token;
}

async function withCsrfToken(body, forceRefresh) {
  const payload = Object.assign({}, body || {});
  const token = await ensureCsrfToken(Boolean(forceRefresh));
  if (token) payload.csrf_token = token;
  return payload;
}

async function requestConfirmationNonce(route, payload, forceRefresh) {
  for (let attempt = 0; attempt < 2; attempt += 1) {
    let data = null;
    try {
      const shouldForce = attempt > 0 || (Boolean(forceRefresh) && !csrfTokenCache.token);
      const token = await ensureCsrfToken(shouldForce);
      const requestBody = { route: route, payload: payload || {} };
      if (token) requestBody.csrf_token = token;
      data = await rawApiRequest("/ui/confirm-nonce", "POST", requestBody);
    } catch (error) {
      if (attempt === 0 && isCsrfRequiredError(error)) {
        invalidateCsrfTokenCache();
        continue;
      }
      return "";
    }
    if (attempt === 0 && isCsrfRequiredError(null, data)) {
      invalidateCsrfTokenCache();
      continue;
    }
    const body = payloadOf(data);
    return body && typeof body.confirm === "string" ? body.confirm : "";
  }
  return "";
}

// P9：确认串改为一次性 nonce——先向服务端要 "<canonical>:<nonce>"，取不到时
// 回退到固定串（非浏览器上下文仍然接受，便于本地脚本与排查）。
async function withConfirmation(path, body, forceRefresh) {
  const route = String(path || "").split("?")[0];
  if (!CONFIRMATION_ROUTES.has(route)) return body;
  const payload = Object.assign({}, body || {});
  const canonical = canonicalConfirmation(route, payload);
  const nonce = await requestConfirmationNonce(route, payload, forceRefresh);
  if (csrfTokenCache.token) payload.csrf_token = csrfTokenCache.token;
  payload.confirm = nonce || canonical;
  return payload;
}

async function bridgeRequest(bridge, path, method, body, timeoutMs, signal) {
  const url = new URL(String(path || ""), "https://astrbot-plugin-page.local/");
  const endpoint = (PAGE_ENDPOINT_PREFIX + "/" + url.pathname.replace(/^\/+/, ""))
    .replace(/\/{2,}/g, "/");
  const reqPromise = method === "GET"
    ? (() => {
        const params = Object.fromEntries(url.searchParams.entries());
        return bridge.apiGet(endpoint, Object.keys(params).length ? params : undefined);
      })()
    : bridge.apiPost(endpoint, body || {});
  const effectiveTimeout =
    timeoutMs !== undefined
      ? timeoutMs
      : typeof apiTimeoutMsFor === "function"
        ? apiTimeoutMsFor(path)
        : 0;
  const effectiveSignal = signal || activeScopedRequestSignal || undefined;
  return typeof withRequestTimeout === "function"
    ? withRequestTimeout(reqPromise, effectiveTimeout, null, effectiveSignal)
    : reqPromise;
}

async function httpRequest(path, method, body, signal, timeoutMs) {
  const effectiveTimeout =
    timeoutMs !== undefined
      ? timeoutMs
      : typeof apiTimeoutMsFor === "function"
        ? apiTimeoutMsFor(path)
        : 0;
  const controller = !signal && typeof AbortController === "function" ? new AbortController() : null;
  const fetchInit = {
    method,
    cache: "no-store",
    credentials: "same-origin",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  };
  if (signal) fetchInit.signal = signal;
  else if (controller) fetchInit.signal = controller.signal;
  const fetchPromise = fetch(API + path, fetchInit);
  const response = await (
    typeof withRequestTimeout === "function"
      ? withRequestTimeout(fetchPromise, effectiveTimeout, () => {
          if (controller) controller.abort();
        }, signal)
      : fetchPromise
  );
  let data = null;
  try {
    data = await response.json();
  } catch (error) {
    if (!response.ok) throw new Error("请求失败（HTTP " + response.status + "）");
    throw new Error("页面 API 返回了无效 JSON");
  }
  if (!response.ok || (data && data.success === false)) {
    const error = new Error((data && (data.message || data.error)) || "请求失败（HTTP " + response.status + "）");
    error.status = response.status;
    if (data && typeof data.error === "string") error.code = data.error;
    throw error;
  }
  return data;
}

async function apiTry(fn, fallback) {
  try {
    return await fn();
  } catch (error) {
    if (typeof isAbortError === "function" && isAbortError(error)) throw error;
    return fallback;
  }
}

/* ------------------------------------------------------------
   字段护栏（只检测，不阻止）
   开发模式下用 Proxy 包装 apiRequest 的返回值，读取响应里不存在的字段时
   console.error 并上报，把「静默显示错误值」变成「可见错误」。开启方式：
   window.__MC_FIELD_GUARD__ = true。它不阻止错误发生；编译期强制需要
   JSDoc + tsc --checkJs 或迁移 TypeScript，成本远超收益，明确不做。
   ------------------------------------------------------------ */
const guardedFieldReads = new Set();

function guardPayload(payload, path) {
  if (typeof window === "undefined" || window.__MC_FIELD_GUARD__ !== true) return payload;
  if (payload === null || typeof payload !== "object") return payload;
  const endpoint = String(path || "").split("?")[0];
  return new Proxy(payload, {
    get(target, key, receiver) {
      if (typeof key === "string" && !(key in target)) {
        const marker = endpoint + " · " + key;
        if (!guardedFieldReads.has(marker)) {
          guardedFieldReads.add(marker);
          console.error(
            "[记忆面板] 读取了响应中不存在的字段：" + marker +
            "；字段归属以 page_api.ENDPOINT_FIELD_CONTRACT 为准。"
          );
          if (typeof window.__MC_FIELD_REPORT__ === "function") window.__MC_FIELD_REPORT__(marker);
        }
      }
      return Reflect.get(target, key, receiver);
    },
  });
}

/* ------------------------------------------------------------
   陪伴插件联动状态的唯一取数入口
   每个字段只从声明了它的端点读取，视图不再直接摸 caps.* / personal.*：
     installed        ← /capabilities/bot-personal · companion_installed
     pluginName       ← /companion/personal-memory · plugin_name
     dailyPlanEnabled ← /companion/personal-memory · daily_plan_enabled
     detailEnabled    ← /companion/personal-memory · detail_enabled
     reason           ← /companion/personal-memory · reason / bridge_reason

   **installed 不能读 caps.available。** 那个字段的含义是「记忆侧自己的 contract
   自检通过」，也就是「我准备好了、可以跟陪伴侧对话」，跟对方装没装毫无关系，
   它恒为 true。过去面板拿它当「已安装」显示，于是根本没装
   astrbot_plugin_private_companion 的宿主上也显示「已连接」。
   installed 只认 companion_installed —— 那个字段由后端真的去 import 陪伴插件的
   运行时入口 get_private_companion_api() 得到，答的是「现在真的能用」。
   ------------------------------------------------------------ */
const REASON_TEXT = {
  bridge_status_unavailable: "联动状态读取失败",
  bridge_config_unavailable: "无法读取插件配置",
  bridge_config_unreadable: "配置读取出错",
  bridge_config_invalid: "配置格式不正确",
  bridge_disabled: "联动已在配置中关闭",
  companion_api_unavailable: "未检测到陪伴插件 astrbot_plugin_private_companion",
  companion_p6_producer_unavailable: "陪伴插件未提供状态接口",
  companion_p6_producer_unreadable: "陪伴插件状态接口读取失败",
  companion_p6_producer_stale: "陪伴插件状态已过期",
  companion_p6_unverifiable: "陪伴插件状态无法核实",
  companion_bridge_available: "联动正常",
  manifest_registry_unavailable: "扩展清单不可用",
  coordination_input_unverifiable: "部分联动项无法核实",
  coordination_degraded: "部分联动项降级",
  coordination_ready: "联动正常",
  runtime_compatible: "契约完全兼容",
  runtime_degraded: "契约降级运行",
  runtime_unsupported: "契约版本不受支持",
  runtime_status_unavailable: "运行时状态不可读",
};

/* 内部原因码是给日志看的，直接甩到面板上等于让用户猜。认不出来的码原样返回，
   宁可难看也不能吞掉——那说明后端又加了新码。 */
function bridgeReasonText(code) {
  const key = compact(code);
  if (!key) return "";
  return REASON_TEXT[key] || key;
}

const HEALTH_TEXT = { ready: "正常", degraded: "降级", unverifiable: "无法核实" };

/* health 同样是内部词（ready/degraded/unverifiable），直接显示等于让用户查字典。
   原始码仍保留在联动的 title 里，排查时看得到。 */
function healthText(value) {
  const key = compact(value);
  return HEALTH_TEXT[key] || key || "未知";
}

function bridgeHealthText(bridge) {
  if (!bridge || typeof bridge !== "object") return "未知";
  return healthText(bridge.health);
}

function runtimeHealthText(runtime) {
  if (!runtime || typeof runtime !== "object") return "未知";
  const reason = bridgeReasonText(runtime.reason_code);
  return reason ? healthText(runtime.health) + " · " + reason : healthText(runtime.health);
}

function companionStatus(capsPayload, personalPayload) {
  const caps = capsPayload && typeof capsPayload === "object" ? capsPayload : {};
  const personal = personalPayload && typeof personalPayload === "object" ? personalPayload : {};
  const installed = caps.companion_installed === true;
  const linked = personal.available === true;
  return {
    installed: installed,
    available: installed && linked,
    pluginName: compact(personal.plugin_name) || (installed ? compact(caps.companion_plugin_name) : ""),
    dailyPlanEnabled: installed && linked && personal.daily_plan_enabled === true,
    detailEnabled: installed && linked && personal.detail_enabled === true,
    roleStateManaged: installed && linked && personal.role_state_managed === true,
    reason: !installed
      ? "未安装陪伴插件 astrbot_plugin_private_companion"
      : compact(personal.reason) || bridgeReasonText(personal.bridge_reason) || (linked ? "" : "陪伴插件已安装，桥接尚未就绪"),
  };
}

/* ------------------------------------------------------------
   全局状态
   ------------------------------------------------------------ */
const state = {
  view: "overview",
  group: "overview",
  theme: document.documentElement.dataset.theme || "dark",
  mode: (() => {
    if (document.documentElement.dataset.initialMode === "cinema") return "cinema";
    try {
      const m = String(new URLSearchParams(location.search || "").get("mode") || "").trim().toLowerCase();
      if (m === "cinema") return "cinema";
    } catch (_) {}
    return "standard";
  })(),
  density: document.documentElement.dataset.density === "compact" ? "compact" : "comfortable",
  customCss: "",
  readinessBarDismissed: false,
  tourSeen: false,
  ready: false,
  stats: null,
  buckets: [],
  filters: { scope: "", q: "", visibility: "", lifecycle: "", memoryType: "", ownerBot: "", sourcePlugin: "" },
  inspectSelected: new Set(),
  inspectLastIndex: -1,
  inspectItems: [],
  promptGroupFilter: "",
  selected: null,
  configSchema: null,
  configModule: "appearance",
  companion: null,
  acl: null,
  archiveScene: null,
  assemblyViewer: null,
  lastHostIsDark: null,
  explicitTheme: "",
  manualThemeToggled: false,
};

/* ------------------------------------------------------------
   提示 / 忙碌 / 抽屉
   ------------------------------------------------------------ */
let toastTimer = 0;
let scrimTimer = 0;
let drawerCleanupTimer = 0;
let drawerCloseSeq = 0;
let drawerCleanupListener = null;
let drawerLastFocus = null;
let mobileMoreLastFocus = null;
let assemblyViewerLastFocus = null;
let assemblyViewerTicket = 0;
let cachedBridgeReadyQuery = null;

function getModalFocusables(container) {
  if (!container || typeof container.querySelectorAll !== "function") return [];
  const sel = 'button:not([disabled]), [href], input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
  return Array.from(container.querySelectorAll(sel)).filter((el) => {
    if (!el || el.hidden) return false;
    if (typeof el.closest === "function" && el.closest("[hidden]")) return false;
    return true;
  });
}

function trapModalTabKey(event, container) {
  if (!event || event.key !== "Tab" || !container) return false;
  const focusables = getModalFocusables(container);
  if (!focusables.length) return false;
  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  const cur = typeof document !== "undefined" ? document.activeElement : null;
  if (event.shiftKey) {
    if (!cur || cur === first || !container.contains(cur)) {
      event.preventDefault();
      try { last.focus({ preventScroll: true }); } catch (_) { last.focus(); }
      return true;
    }
  } else if (!cur || cur === last || !container.contains(cur)) {
    event.preventDefault();
    try { first.focus({ preventScroll: true }); } catch (_) { first.focus(); }
    return true;
  }
  return false;
}

function prefersReducedMotion() {
  try {
    if (typeof document !== "undefined" && document.documentElement && document.documentElement.dataset && document.documentElement.dataset.motion === "off") {
      return true;
    }
    return Boolean(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  } catch (error) {
    return false;
  }
}

function toast(message, tone) {
  const node = $("#toast");
  if (!node) return;
  const normalizedTone = tone === "bad" ? "error" : (tone || "");
  node.textContent = message;
  node.dataset.tone = normalizedTone;
  node.classList.add("is-on");
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => node.classList.remove("is-on"), 2600);
}

let busyCount = 0;

function busy(on, text) {
  busyCount = Math.max(0, busyCount + (on ? 1 : -1));
  const layer = $("#busyLayer");
  if (!layer) return;
  if (text) $("#busyText").textContent = text;
  layer.classList.toggle("is-on", busyCount > 0);
}

async function withBusy(text, fn, minMs) {
  busy(true, text);
  const startedAt = Date.now();
  try {
    return await fn();
  } finally {
    const remaining = (Number(minMs) || 0) - (Date.now() - startedAt);
    if (remaining > 0) await new Promise((resolve) => window.setTimeout(resolve, remaining));
    busy(false);
  }
}

async function withBusySafe(text, fn, errorPrefix, minMs) {
  try {
    return await withBusy(text, fn, minMs);
  } catch (error) {
    const msg = (error && error.message) || String(error || "请稍后重试");
    toast((errorPrefix ? errorPrefix + "：" : "操作失败：") + msg, "error");
    return undefined;
  }
}

function setBusyText(text) {
  const el = $("#busyText");
  if (el && text) el.textContent = text;
}

function openDrawer(title, eyebrow, html, options) {
  const drawer = $("#drawer");
  const scrim = $("#scrim");
  const nonModal = Boolean(options && options.nonModal);
  drawerCloseSeq += 1;
  cancelDrawerCleanup(drawer);
  if (drawer && !drawer.classList.contains("is-open")) {
    drawerLastFocus = document.activeElement;
  }
  $("#drawerEyebrow").textContent = eyebrow || "记忆";
  $("#drawerTitle").textContent = title || "未选择";
  $("#drawerBody").innerHTML = html;
  window.clearTimeout(scrimTimer);
  scrimTimer = 0;
  if (scrim) {
    if (nonModal) {
      scrim.classList.remove("is-open");
      scrim.hidden = true;
    } else {
      scrim.hidden = false;
      if (prefersReducedMotion()) {
        scrim.classList.add("is-open");
      } else {
        void scrim.offsetWidth;
        requestAnimationFrame(() => {
          if (drawer && drawer.classList.contains("is-open")) scrim.classList.add("is-open");
        });
      }
    }
  }
  if (drawer) {
    const wasOpen = Boolean(drawer.classList && drawer.classList.contains("is-open"));
    const wasAtlasPeek = Boolean(drawer.classList && drawer.classList.contains("is-atlas-peek"));
    const wasLineage = Boolean(drawer.classList && drawer.classList.contains("is-lineage-drawer"));
    drawer.inert = false;
    const isLineage = Boolean(options && options.lineageDrawer);
    if (nonModal) {
      if (options && options.atlasInspector && drawer.classList) {
        drawer.classList.add("is-atlas-inspector");
      }
      if (options && options.atlasStage && drawer.dataset) {
        drawer.dataset.atlasStage = String(options.atlasStage);
      }
      if (options && options.atlasStarColorway && drawer.dataset) {
        drawer.dataset.atlasStarColorway = String(options.atlasStarColorway);
      }
      if (options && options.atlasDetent && drawer.dataset) {
        drawer.dataset.atlasDetent = String(options.atlasDetent);
      }
      if (options && typeof options.atlasSheetY === "string" && drawer.style && typeof drawer.style.setProperty === "function") {
        if (options.atlasSheetY) drawer.style.setProperty("--atlas-sheet-y", options.atlasSheetY);
        else drawer.style.removeProperty("--atlas-sheet-y");
      }
      drawer.classList.add("is-atlas-peek");
      if (!wasOpen && !wasAtlasPeek) {
        const prevTransition = drawer.style ? drawer.style.transition : "";
        if (drawer.style) drawer.style.transition = "none";
        void drawer.offsetWidth;
        if (drawer.style) drawer.style.transition = prevTransition;
      }
    } else {
      clearAtlasDrawerState(drawer);
    }
    if (drawer.classList) {
      if (isLineage) {
        drawer.classList.add("is-lineage-drawer");
        if (!wasOpen && !wasLineage) {
          const prevTransition = drawer.style ? drawer.style.transition : "";
          if (drawer.style) drawer.style.transition = "none";
          void drawer.offsetWidth;
          if (drawer.style) drawer.style.transition = prevTransition;
        }
      } else {
        drawer.classList.remove("is-lineage-drawer");
      }
    }
    if (typeof drawer.setAttribute === "function") {
      drawer.setAttribute("aria-label", isLineage ? "记忆血缘抽屉" : "记忆详情");
    }
    drawer.classList.add("is-open");
    drawer.setAttribute("aria-hidden", "false");
    if (document.body && document.body.classList && typeof document.body.classList.add === "function") {
      document.body.classList.add("is-drawer-open");
    }
  }
}

function cancelDrawerCleanup(drawer) {
  window.clearTimeout(drawerCleanupTimer);
  drawerCleanupTimer = 0;
  if (drawer && drawerCleanupListener && typeof drawer.removeEventListener === "function") {
    drawer.removeEventListener("transitionend", drawerCleanupListener);
  }
  drawerCleanupListener = null;
}

function clearAtlasDrawerState(drawer) {
  if (!drawer) return;
  if (drawer.classList) {
    drawer.classList.remove("is-atlas-peek", "is-atlas-inspector", "is-dragging", "is-lineage-drawer");
  }
  if (drawer.dataset) {
    delete drawer.dataset.atlasStage;
    delete drawer.dataset.atlasStarColorway;
    delete drawer.dataset.atlasDetent;
  }
  if (drawer.style && typeof drawer.style.removeProperty === "function") {
    drawer.style.removeProperty("--atlas-sheet-y");
  }
}

function closeDrawer() {
  if (typeof openMemoryGuard !== "undefined" && openMemoryGuard) openMemoryGuard.abort();
  const drawer = $("#drawer");
  const scrim = $("#scrim");
  const closeSeq = ++drawerCloseSeq;
  cancelDrawerCleanup(drawer);
  if (drawer) {
    const active = document.activeElement;
    if (active && typeof drawer.contains === "function" && drawer.contains(active) && typeof active.blur === "function") {
      active.blur();
    }
    const hasAtlasState = Boolean(
      (drawer.classList && (
        drawer.classList.contains("is-atlas-peek") ||
        drawer.classList.contains("is-atlas-inspector") ||
        drawer.classList.contains("is-dragging")
      )) ||
      (drawer.dataset && (drawer.dataset.atlasStage || drawer.dataset.atlasStarColorway || drawer.dataset.atlasDetent))
    );
    const hasLineageState = Boolean(drawer.classList && drawer.classList.contains("is-lineage-drawer"));
    if (drawer.classList) {
      drawer.classList.remove("is-dragging");
      drawer.classList.remove("is-open");
    }
    drawer.setAttribute("aria-label", "记忆详情");
    drawer.setAttribute("aria-hidden", "true");
    drawer.inert = true;
    if (hasAtlasState || hasLineageState) {
      const finishAtlasCleanup = () => {
        if (closeSeq !== drawerCloseSeq) return;
        cancelDrawerCleanup(drawer);
        if (!drawer.classList || !drawer.classList.contains("is-open")) {
          clearAtlasDrawerState(drawer);
        }
      };
      if (prefersReducedMotion()) {
        finishAtlasCleanup();
      } else {
        if (typeof drawer.addEventListener === "function") {
          drawerCleanupListener = (event) => {
            if (event && event.target !== drawer) return;
            if (event && event.propertyName && event.propertyName !== "transform") return;
            finishAtlasCleanup();
          };
          drawer.addEventListener("transitionend", drawerCleanupListener);
        }
        drawerCleanupTimer = window.setTimeout(finishAtlasCleanup, 320);
      }
    }
  }
  if (document.body && document.body.classList && typeof document.body.classList.remove === "function") {
    document.body.classList.remove("is-drawer-open");
  }
  if (scrim) {
    window.clearTimeout(scrimTimer);
    scrimTimer = 0;
    scrim.classList.remove("is-open");
    if (prefersReducedMotion()) {
      scrim.hidden = true;
    } else {
      scrimTimer = window.setTimeout(() => {
        scrimTimer = 0;
        if (!drawer || !drawer.classList.contains("is-open")) scrim.hidden = true;
      }, 240);
    }
  }
  const prev = drawerLastFocus;
  drawerLastFocus = null;
  if (prev && typeof prev.focus === "function" && document.contains(prev)) {
    try { prev.focus({ preventScroll: true }); } catch (error) { /* 忽略 */ }
  }
}

function showInlineConfirmation(title, message, confirmLabel, options) {
  // 单实例防重入：已有确认弹窗处于打开态时拒绝重复叠窗
  if (typeof document !== "undefined" && document.querySelector && document.querySelector(".inline-confirm-overlay:not(.is-closing)")) {
    return Promise.resolve(false);
  }
  const opts = typeof options === "boolean" ? { danger: options } : (options && typeof options === "object" ? options : {});
  const isDanger = opts.danger !== false;
  const confirmBtnClass = isDanger ? "is-danger" : "is-primary";
  return new Promise((resolve) => {
    const prevFocus = document.activeElement;
    // 运行时防死锁护栏：若意外在 withBusy 内部调起确认框，自动暂挂 #busyLayer 避免遮挡锁死
    let suspendedBusyLayer = null;
    if (busyCount > 0) {
      const layer = $("#busyLayer");
      if (layer && layer.classList) {
        layer.classList.add("is-suspended");
        suspendedBusyLayer = layer;
      }
      if (typeof console !== "undefined" && typeof console.warn === "function") {
        console.warn("[记忆面板] showInlineConfirmation 不应在 withBusy 内部调用，已自动暂挂加载遮罩以防死锁");
      }
    }
    const overlay = document.createElement("div");
    overlay.className = "inline-confirm-overlay";
    overlay.innerHTML =
      '<section class="inline-confirm" role="dialog" aria-modal="true" aria-labelledby="inlineConfirmTitle">' +
      '<h2 id="inlineConfirmTitle">' + esc(title || "请确认") + "</h2>" +
      '<p>' + esc(message || "确认继续此操作？") + "</p>" +
      '<div class="inline-confirm-actions"><button type="button" data-confirm-cancel>取消</button><button type="button" class="' +
      confirmBtnClass + '" data-confirm-ok>' +
      esc(confirmLabel || "继续") + "</button></div></section>";
    let settled = false;
    const onKeyDown = (event) => {
      if (event && (event.isComposing || event.keyCode === 229)) return;
      if (event.key === "Escape") {
        event.preventDefault();
        if (typeof event.stopPropagation === "function") event.stopPropagation();
        if (typeof event.stopImmediatePropagation === "function") event.stopImmediatePropagation();
        finish(false);
        return;
      }
      trapModalTabKey(event, overlay);
    };
    const finish = (value) => {
      if (settled) return;
      settled = true;
      document.removeEventListener("keydown", onKeyDown, true);
      if (suspendedBusyLayer && suspendedBusyLayer.classList) {
        suspendedBusyLayer.classList.remove("is-suspended");
        suspendedBusyLayer = null;
      }
      overlay.classList.add("is-closing");
      overlay.classList.remove("is-open");
      if (prefersReducedMotion()) {
        overlay.remove();
      } else {
        window.setTimeout(() => overlay.remove(), 180);
      }
      if (prevFocus && typeof prevFocus.focus === "function" && document.contains(prevFocus)) {
        try { prevFocus.focus({ preventScroll: true }); } catch (error) { /* 忽略 */ }
      }
      resolve(value);
    };
    overlay.addEventListener("click", (event) => {
      if (event.target === overlay || event.target.closest("[data-confirm-cancel]")) finish(false);
      if (event.target.closest("[data-confirm-ok]")) finish(true);
    });
    document.addEventListener("keydown", onKeyDown, true);
    document.body.appendChild(overlay);
    if (prefersReducedMotion()) {
      overlay.classList.add("is-open");
    } else {
      void overlay.offsetWidth;
      requestAnimationFrame(() => {
        if (!settled) overlay.classList.add("is-open");
      });
    }
    // 危险确认弹窗默认聚焦「取消」键，杜绝误按 Enter/Space 误删数据
    const cancelBtn = $("[data-confirm-cancel]", overlay);
    if (cancelBtn) cancelBtn.focus();
  });
}

/* ------------------------------------------------------------
   主题
   ------------------------------------------------------------ */
/* appearance.theme 过去是纯死配置：后端把 14 个中国传统色名映射成 key 传给前端，
   前端谁都没读，配了也不变色。这里把 key 打到 <html> 上，由 app.css 的
   [data-palette="…"] 规则接管。index.html 在跳转前也会打一次，避免首帧闪色。 */
const PALETTE_ENTRIES = [
  { name: "月白", key: "yuebai" },
  { name: "天缥", key: "tianpiao" },
  { name: "青冥", key: "qingming" },
  { name: "窃蓝", key: "qielan" },
  { name: "欧碧", key: "oubi" },
  { name: "葱倩", key: "congqing" },
  { name: "山岚", key: "shanlan" },
  { name: "海天霞", key: "haitianxia" },
  { name: "盈盈", key: "yingying" },
  { name: "退红", key: "tuihong" },
  { name: "紫蒲", key: "zipu" },
  { name: "黄白游", key: "huangbaiyou" },
  { name: "骨缥", key: "gupiao" },
  { name: "墨黪", key: "mocan" },
];
const PALETTE_KEYS = new Set(PALETTE_ENTRIES.map((item) => item.key));
const PALETTE_NAME_TO_KEY = Object.fromEntries(PALETTE_ENTRIES.map((item) => [item.name, item.key]));
const PALETTE_KEY_TO_NAME = Object.fromEntries(PALETTE_ENTRIES.map((item) => [item.key, item.name]));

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

function applyDensity(density, options = {}) {
  const next = compact(density).toLowerCase() === "compact" ? "compact" : "comfortable";
  state.density = next;
  document.documentElement.dataset.density = next;
  if (typeof safeStorageSet === "function") safeStorageSet(DENSITY_KEY, next);
  else { try { const store = typeof window !== "undefined" && window ? window.localStorage : null; if (store && typeof store.setItem === "function") store.setItem(DENSITY_KEY, next); } catch (error) { /* 忽略存储禁用 */ } }
  window.dispatchEvent(new CustomEvent("mc:density", { detail: next }));
  if (options.persist === true) {
    return apiPost("/ui-preferences/save", { density: next });
  }
  return next;
}

function applyCustomCss(rawCss, options = {}) {
  const safeCss = sanitizeCustomCss(rawCss);
  state.customCss = safeCss;
  let styleEl = document.getElementById("mcCustomUserCss");
  if (!safeCss) {
    if (styleEl) styleEl.textContent = "";
  } else {
    if (!styleEl && document.head) {
      styleEl = document.createElement("style");
      styleEl.id = "mcCustomUserCss";
      document.head.appendChild(styleEl);
    }
    if (styleEl) styleEl.textContent = safeCss;
  }
  if (typeof safeStorageSet === "function") safeStorageSet(CUSTOM_CSS_KEY, safeCss || null);
  else { try { const store = typeof window !== "undefined" && window ? window.localStorage : null; if (store) { if (safeCss && typeof store.setItem === "function") store.setItem(CUSTOM_CSS_KEY, safeCss); else if (typeof store.removeItem === "function") store.removeItem(CUSTOM_CSS_KEY); } } catch (error) { /* 忽略存储禁用 */ } }
  if (options.persist === true) {
    return apiPost("/ui-preferences/save", { custom_css: safeCss });
  }
  return safeCss;
}

function syncAppearanceReadinessControls(rootNode) {
  const scope = rootNode || (typeof document !== "undefined" ? document : null);
  if (!scope || typeof scope.querySelector !== "function") return;
  const dismissed = Boolean(state.readinessBarDismissed);
  const badge = scope.querySelector("#studioReadinessStateBadge");
  if (badge) {
    badge.textContent = dismissed ? "当前状态：已隐藏" : "当前状态：显示中";
    if (badge.classList) {
      badge.classList.toggle("is-hidden", dismissed);
      badge.classList.toggle("is-visible", !dismissed);
    }
  }
  const toggleBtn = scope.querySelector("#studioReadinessToggleBtn");
  if (toggleBtn) {
    toggleBtn.textContent = dismissed ? "恢复总览就绪状态条" : "隐藏总览就绪状态条";
    if (toggleBtn.classList) {
      toggleBtn.classList.toggle("is-primary", dismissed);
    }
    if (typeof toggleBtn.setAttribute === "function") {
      toggleBtn.setAttribute("aria-pressed", dismissed ? "true" : "false");
    }
  }
}

function applyReadinessBarDismissed(dismissed, options = {}) {
  const next = Boolean(dismissed);
  state.readinessBarDismissed = next;
  safeStorageSet(READINESS_DISMISSED_KEY, next ? "1" : "0");
  const bar = typeof document !== "undefined" ? $("#mcReadinessBar") : null;
  if (bar) {
    if (bar.classList) {
      bar.classList.remove("is-dismissing");
      bar.classList.toggle("is-dismissed", next);
    }
    bar.hidden = next;
    if (typeof bar.setAttribute === "function") {
      bar.setAttribute("aria-hidden", next ? "true" : "false");
    }
  }
  syncAppearanceReadinessControls();
  if (options.persist === true) {
    return apiPost("/ui-preferences/save", { readiness_bar_dismissed: next });
  }
  return next;
}

function applyTourSeen(seen, options = {}) {
  const next = Boolean(seen);
  state.tourSeen = next;
  safeStorageSet(TOUR_SEEN_KEY, next ? "1" : "0");
  if (typeof window !== "undefined" && window.CompanionTour && typeof window.CompanionTour.setSeenState === "function") {
    window.CompanionTour.setSeenState(next, { skipStorage: true, skipPersist: true });
  }
  if (options.persist === true) {
    return apiPost("/ui-preferences/save", { tour_seen: next });
  }
  return next;
}

async function launchOverviewTour(options = {}) {
  const opts = options && typeof options === "object" ? options : {};
  if (state.view !== "overview") {
    state.pendingViewFocus = { viewId: "overview", target: "mcStartTourBtn" };
    await go("overview");
    return;
  }
  const bar = $("#mcReadinessBar");
  const toggle = $("#mcReadinessToggle");
  if (!window.CompanionTour || typeof window.CompanionTour.start !== "function") {
    toast("导览脚本尚未加载，请刷新页面后重试");
    return;
  }
  const wasDismissed = Boolean(state.readinessBarDismissed);
  if (bar) {
    if (wasDismissed) {
      bar.hidden = false;
      bar.classList.remove("is-dismissed", "is-dismissing");
      bar.setAttribute("aria-hidden", "false");
    }
    if (bar.classList.contains("is-collapsed")) {
      bar.classList.remove("is-collapsed");
      if (toggle) {
        toggle.setAttribute("aria-expanded", "true");
        toggle.textContent = "收起";
      }
    }
  }
  window.CompanionTour.start(opts.steps, {
    onFinish: (completed) => {
      if (completed) {
        Promise.resolve(applyTourSeen(true, { persist: true })).catch(() => {});
      }
      if (wasDismissed && state.readinessBarDismissed && bar) {
        bar.hidden = true;
        bar.classList.add("is-dismissed");
        bar.setAttribute("aria-hidden", "true");
      }
    },
  });
}

function applyPendingOverviewFocus(rootNode) {
  const pending = state.pendingViewFocus;
  if (!pending || compact(pending.viewId) !== "overview") return false;
  const targetId = compact(pending.target);
  state.pendingViewFocus = null;
  if (targetId === "mcStartTourBtn") {
    void launchOverviewTour();
    return true;
  }
  if (targetId === "mcReadinessBar") {
    const scope = rootNode || $("#content") || document;
    const bar = $("#mcReadinessBar", scope);
    const toggle = $("#mcReadinessToggle", scope);
    if (state.readinessBarDismissed) {
      Promise.resolve(applyReadinessBarDismissed(false, { persist: true })).catch(() => {});
    } else if (bar) {
      bar.hidden = false;
      bar.classList.remove("is-dismissed", "is-dismissing");
      bar.setAttribute("aria-hidden", "false");
    }
    if (bar) {
      bar.classList.remove("is-collapsed");
      if (toggle) {
        toggle.setAttribute("aria-expanded", "true");
        toggle.textContent = "收起";
      }
      if (typeof bar.scrollIntoView === "function") {
        try {
          bar.scrollIntoView({ behavior: prefersReducedMotion() ? "auto" : "smooth", block: "center" });
        } catch (error) { /* 忽略 */ }
      }
      if (bar.classList) {
        bar.classList.add("is-search-hit");
        window.setTimeout(() => bar.classList.remove("is-search-hit"), 2200);
      }
    }
    return true;
  }
  return false;
}

function execCommandCopyFallback(text) {
  const value = String(text ?? "");
  if (!value || typeof document === "undefined" || !document.body) return false;
  let area = null;
  try {
    area = document.createElement("textarea");
    area.value = value;
    area.setAttribute("readonly", "readonly");
    area.style.position = "fixed";
    area.style.top = "-9999px";
    area.style.left = "-9999px";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.focus();
    area.select();
    const ok = typeof document.execCommand === "function" && Boolean(document.execCommand("copy"));
    document.body.removeChild(area);
    return ok;
  } catch (error) {
    if (area && area.parentNode) {
      try { area.parentNode.removeChild(area); } catch (_) {}
    }
    return false;
  }
}

function safeCopyTextToClipboard(text) {
  const value = String(text ?? "");
  if (!value) return Promise.resolve(false);
  try {
    if (typeof navigator !== "undefined" && navigator && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      return Promise.resolve(navigator.clipboard.writeText(value)).then(
        () => true,
        () => execCommandCopyFallback(value)
      );
    }
  } catch (error) { /* 沙箱禁用 Clipboard API 时降级 execCommand */ }
  return Promise.resolve(execCommandCopyFallback(value));
}

function downloadTextFile(filename, content, mime) {
  const text = String(content ?? "");
  try {
    if (typeof Blob === "function" && typeof URL !== "undefined" && typeof URL.createObjectURL === "function") {
      const blob = new Blob([text], { type: mime || "text/plain;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename || "export.txt";
      link.style.display = "none";
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      window.setTimeout(() => URL.revokeObjectURL(url), 1500);
      return true;
    }
  } catch (error) { /* 回退剪贴板 */ }
  void safeCopyTextToClipboard(text);
  return false;
}

function applyPalette(key) {
  const value = compact(key).toLowerCase();
  if (PALETTE_KEYS.has(value)) {
    document.documentElement.dataset.palette = value;
    safeStorageSet(PALETTE_KEY, value);
    if (typeof window !== "undefined" && typeof window.dispatchEvent === "function" && typeof CustomEvent === "function") {
      window.dispatchEvent(new CustomEvent("mc:palette", { detail: value }));
    }
    return value;
  }
  delete document.documentElement.dataset.palette;
  safeStorageSet(PALETTE_KEY, null);
  if (typeof window !== "undefined" && typeof window.dispatchEvent === "function" && typeof CustomEvent === "function") {
    window.dispatchEvent(new CustomEvent("mc:palette", { detail: "" }));
  }
  return "";
}

async function syncPalette() {
  const payload = await apiTry(() => apiGet("/ui-preferences"), null);
  if (payload) {
    state.uiPreferences = payload;
    applyPalette(payload.palette);
    return;
  }
  // 后端暂时不可达时退回上次缓存，避免面板莫名变回默认紫色
  const cached = safeStorageGet(PALETTE_KEY);
  if (cached) applyPalette(cached);
}

function currentPageSearch() {
  let raw = "";
  if (typeof location !== "undefined" && location && typeof location.search === "string") {
    raw = location.search;
  } else if (typeof window !== "undefined" && window && window.location && typeof window.location.search === "string") {
    raw = window.location.search;
  }
  const bridgeQuery =
    typeof cachedBridgeReadyQuery !== "undefined" && cachedBridgeReadyQuery && typeof cachedBridgeReadyQuery === "object"
      ? cachedBridgeReadyQuery
      : null;
  if (!bridgeQuery || typeof URLSearchParams !== "function") return raw;
  try {
    const params = new URLSearchParams(raw || "");
    let changed = false;
    Object.keys(bridgeQuery).forEach((key) => {
      const val = compact(bridgeQuery[key]);
      if (val && !params.has(key)) {
        params.set(key, val);
        changed = true;
      }
    });
    if (!changed) return raw;
    const serialized = params.toString();
    return serialized ? "?" + serialized : raw;
  } catch (error) {
    return raw;
  }
}

function peopleHref(extraParams) {
  const search = currentPageSearch();
  const hasExtra = Boolean(extraParams && typeof extraParams === "object" && Object.keys(extraParams).length > 0);
  if (!search && !hasExtra) return "./people.html";
  try {
    if (typeof URLSearchParams === "function") {
      const params = new URLSearchParams(search || "");
      ["view", "module", "field", "focus", "tab", "submode", "dim", "action", "setting", "focus_person", "focus_memory", "focus_node", "probe", "bot_id", "source_plugin"].forEach((k) => params.delete(k));
      if (params.has("theme") && (state.theme === "light" || state.theme === "dark")) {
        params.set("theme", state.theme);
      }
      if (hasExtra) {
        Object.keys(extraParams).forEach((k) => {
          const val = compact(extraParams[k]);
          if (val) params.set(k, val);
        });
      }
      const serialized = params.toString();
      return "./people.html" + (serialized ? "?" + serialized : "");
    }
  } catch (error) { /* 忽略非法查询串 */ }
  return "./people.html" + (search || "");
}

function syncPeopleLinks() {
  if (typeof document === "undefined" || !document || typeof document.querySelectorAll !== "function") return;
  const href = peopleHref();
  $$('a[data-people-link], a[href^="./people.html"]').forEach((link) => {
    if (link && typeof link.setAttribute === "function") link.setAttribute("href", href);
  });
}

let themeSwitchRaf = 0;
let themeSwitchTimer = 0;

function applyTheme(theme, options = {}) {
  const nextTheme = theme === "light" ? "light" : "dark";
  const root = typeof document !== "undefined" ? document.documentElement : null;
  const changed = Boolean(root && root.dataset && root.dataset.theme && root.dataset.theme !== nextTheme);
  state.theme = nextTheme;
  if (changed && root && root.classList && typeof root.classList.add === "function") {
    if (themeSwitchRaf && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(themeSwitchRaf);
      themeSwitchRaf = 0;
    }
    if (themeSwitchTimer && typeof clearTimeout === "function") {
      clearTimeout(themeSwitchTimer);
      themeSwitchTimer = 0;
    }
    root.classList.add("is-theme-switching");
  }
  if (root && root.dataset) root.dataset.theme = state.theme;
  if (root && root.style) {
    root.style.colorScheme = state.theme;
  }
  if (changed && root && root.classList && typeof root.classList.remove === "function") {
    void root.offsetHeight;
    const clearSwitch = () => {
      if (themeSwitchRaf && typeof cancelAnimationFrame === "function") {
        cancelAnimationFrame(themeSwitchRaf);
        themeSwitchRaf = 0;
      }
      if (themeSwitchTimer && typeof clearTimeout === "function") {
        clearTimeout(themeSwitchTimer);
        themeSwitchTimer = 0;
      }
      root.classList.remove("is-theme-switching");
    };
    if (typeof requestAnimationFrame === "function") {
      themeSwitchRaf = requestAnimationFrame(() => {
        themeSwitchRaf = 0;
        clearSwitch();
      });
    }
    if (typeof setTimeout === "function") {
      themeSwitchTimer = setTimeout(clearSwitch, 80);
    } else if (!themeSwitchRaf) {
      clearSwitch();
    }
  }
  const label = $("#themeToggleLabel");
  if (label) label.textContent = state.theme === "dark" ? "深色" : "浅色";
  const topbarThemeBtn = $("#topbarThemeBtn");
  if (topbarThemeBtn && typeof topbarThemeBtn.setAttribute === "function") {
    topbarThemeBtn.setAttribute("aria-pressed", state.theme === "dark" ? "true" : "false");
    topbarThemeBtn.setAttribute("title", state.theme === "dark" ? "切换到浅色主题" : "切换到深色主题");
  }
  const meta = typeof document.querySelector === "function" ? $('meta[name="theme-color"]') : null;
  if (meta && typeof meta.setAttribute === "function") {
    meta.setAttribute("content", state.theme === "light" ? "#f6f7fa" : "#0b0d12");
  }
  syncPeopleLinks();
  safeStorageSet(THEME_KEY, state.theme);
  window.dispatchEvent(new CustomEvent("mc:theme", { detail: state.theme }));
  // 2.6.6：localStorage 在部分 WebView 里会被清掉，主题再落一份到插件数据目录
  if (options.persist !== false) {
    state.manualThemeToggled = true;
    state.explicitTheme = state.theme;
    apiPost("/ui-preferences/save", { dark_mode: state.theme === "dark" }).catch(() => {
      toast("主题已切换，但保存偏好到服务端失败", "warn");
    });
  }
}

function handleBridgeContext(ctx) {
  if (!ctx || typeof ctx !== "object" || typeof ctx.isDark !== "boolean") return;
  const hostTheme = ctx.isDark ? "dark" : "light";
  const prevHostIsDark = state.lastHostIsDark;
  state.lastHostIsDark = ctx.isDark;
  if (prevHostIsDark !== null && prevHostIsDark !== ctx.isDark) {
    state.explicitTheme = "";
    applyTheme(hostTheme, { persist: false });
    return;
  }
  if (state.manualThemeToggled || state.explicitTheme) {
    applyTheme(state.explicitTheme || state.theme, { persist: false });
    return;
  }
  if (hostTheme !== state.theme) {
    applyTheme(hostTheme, { persist: false });
  }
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

/* ------------------------------------------------------------
   导航结构
   ------------------------------------------------------------ */
const NAV = [
  { id: "overview", label: "总览", icon: "gauge", views: ["overview"] },
  {
    id: "library",
    label: "记忆库",
    icon: "library",
    views: ["navigate", "inspect", "core", "botlife"],
  },
  {
    id: "insight",
    label: "洞察",
    icon: "compass",
    views: ["atlas", "microscope", "synergy"],
  },
  {
    id: "bridge",
    label: "联动",
    icon: "link",
    views: ["companion", "external"],
  },
  {
    id: "import",
    label: "导入",
    icon: "download",
    views: ["chatimport", "migrate", "queue", "quarantine", "processed"],
  },
  {
    id: "settings",
    label: "设置",
    icon: "sliders",
    views: ["config", "prompts", "performance", "acl"],
  },
];

const VIEWS = {};

function defineView(id, config) {
  VIEWS[id] = Object.assign({ id }, config);
}

function findGroupOf(viewId) {
  for (const group of NAV) {
    if (group.views.includes(viewId)) return group.id;
  }
  return "overview";
}

/* ------------------------------------------------------------
   侧栏与移动端导航渲染
   ------------------------------------------------------------ */
const MOBILE_MORE_GROUPS = new Set(["import", "bridge"]);
let mobileMoreOpen = false;

function renderMobileSubnav() {
  const host = $("#mobileSubnav");
  if (!host) return;
  const groupObj = NAV.find((item) => item.id === state.group) || null;
  const visibleViews = groupObj
    ? groupObj.views.filter((viewId) => {
        const view = VIEWS[viewId];
        return Boolean(view && !view.hidden);
      })
    : [];
  if (visibleViews.length <= 1) {
    host.hidden = true;
    host.innerHTML = "";
    return;
  }
  host.hidden = false;
  host.innerHTML = visibleViews
    .map((viewId) => {
      const view = VIEWS[viewId];
      const active = state.view === viewId;
      return (
        '<button class="mobile-subnav-pill' + (active ? " is-active" : "") + '" type="button" data-view="' +
        esc(viewId) + '"' + (active ? ' aria-current="page"' : "") + ">" +
        esc(view.navLabel || view.title) +
        "</button>"
      );
    })
    .join("");
  const activePill = $(".mobile-subnav-pill.is-active", host);
  if (activePill && typeof activePill.scrollIntoView === "function") {
    try {
      activePill.scrollIntoView({ block: "nearest", inline: "center", behavior: "auto" });
    } catch (_) {
      /* 忽略旧 WebView */
    }
  }
}

function renderMobileMoreSheet() {
  const sheet = $("#mobileMoreSheet");
  if (!sheet) return;
  const groupsHtml = ["import", "bridge"]
    .map((groupId) => {
      const groupObj = NAV.find((item) => item.id === groupId);
      if (!groupObj) return "";
      const items = groupObj.views
        .map((viewId) => {
          const view = VIEWS[viewId];
          if (!view || view.hidden) return "";
          const active = state.view === viewId ? " is-active" : "";
          return (
            '<button class="mobile-more-item' + active + '" type="button" data-more-view="' + esc(viewId) + '">' +
            '<span>' + esc(view.navLabel || view.title) + "</span>" +
            "<small>" + esc(clip(view.hint || view.title, 24)) + "</small>" +
            "</button>"
          );
        })
        .join("");
      if (!items) return "";
      return (
        '<div class="mobile-more-sec">' +
        '<div class="mobile-more-sec-title">' + icon(groupObj.icon, "mobile-more-sec-icon") + "<span>" + esc(groupObj.label) + "</span></div>" +
        '<div class="mobile-more-grid">' + items + "</div>" +
        "</div>"
      );
    })
    .join("");
  sheet.innerHTML =
    '<div class="mobile-more-head">' +
      '<div><p class="eyebrow">Navigation</p><h3>更多工作区</h3></div>' +
      '<button class="icon-btn mobile-more-close" type="button" id="mobileMoreClose" aria-label="关闭更多菜单">' +
        '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 4l8 8M12 4l-8 8"/></svg>' +
      "</button>" +
    "</div>" +
    '<div class="mobile-more-body">' +
      groupsHtml +
      '<div class="mobile-more-sec">' +
        '<div class="mobile-more-sec-title">' + icon("search", "mobile-more-sec-icon") + "<span>快捷工具</span></div>" +
        '<div class="mobile-more-actions">' +
          '<button class="mobile-more-action" type="button" data-more-action="config-search">' + icon("search", "mobile-more-sec-icon") + "<span>搜索全部配置项</span></button>" +
          '<a class="mobile-more-action" data-people-link href="' + esc(peopleHref()) + '">' + icon("heart", "mobile-more-sec-icon") + "<span>前往「她记得的人」</span></a>" +
        "</div>" +
      "</div>" +
    "</div>";
}

function setMobileMoreOpen(open) {
  const sheet = $("#mobileMoreSheet");
  const scrim = $("#mobileMoreScrim");
  const btn = $("#mobileMoreBtn");
  const wasOpen = Boolean(mobileMoreOpen);
  mobileMoreOpen = Boolean(open);
  if (!sheet || !scrim) return;
  if (mobileMoreOpen) {
    if (!wasOpen) {
      mobileMoreLastFocus = typeof document !== "undefined" ? document.activeElement : null;
    }
    renderMobileMoreSheet();
    scrim.hidden = false;
    sheet.hidden = false;
    void sheet.offsetWidth;
    scrim.classList.add("is-open");
    sheet.classList.add("is-open");
    if (btn) btn.setAttribute("aria-expanded", "true");
    const closeBtn = $("#mobileMoreClose", sheet) || getModalFocusables(sheet)[0];
    if (closeBtn && typeof closeBtn.focus === "function") {
      try { closeBtn.focus({ preventScroll: true }); } catch (_) { closeBtn.focus(); }
    }
  } else {
    scrim.classList.remove("is-open");
    sheet.classList.remove("is-open");
    if (btn) btn.setAttribute("aria-expanded", "false");
    const hide = () => {
      if (mobileMoreOpen) return;
      scrim.hidden = true;
      sheet.hidden = true;
    };
    if (prefersReducedMotion()) {
      hide();
    } else {
      window.setTimeout(hide, 260);
    }
    const prev = mobileMoreLastFocus;
    mobileMoreLastFocus = null;
    if (prev && typeof prev.focus === "function" && (typeof document === "undefined" || !document.contains || document.contains(prev))) {
      try { prev.focus({ preventScroll: true }); } catch (_) { prev.focus(); }
    }
  }
}

function wrapResponsiveTables(root) {
  if (!root || typeof root.querySelectorAll !== "function") return;
  $$("table.table", root).forEach((tbl) => {
    if (!tbl.parentElement || tbl.parentElement.classList.contains("table-scroll")) return;
    const wrap = document.createElement("div");
    wrap.className = "table-scroll";
    tbl.parentElement.insertBefore(wrap, tbl);
    wrap.appendChild(tbl);
  });
}

function renderRail() {
  const host = $("#railNav");
  if (!host) return;
  const peopleEntry =
    '<div class="nav-people-wrap">' +
    '<a class="nav-item nav-people" id="railPeopleLink" data-people-link href="' + esc(peopleHref()) + '" title="返回「她记得的人」人物面板">' +
    icon("heart") +
    '<span class="nav-label">她记得的人</span>' +
    '<span class="nav-ext" aria-hidden="true">↗</span>' +
    "</a></div>";
  const moreActive = mobileMoreOpen || MOBILE_MORE_GROUPS.has(state.group);
  const moreBtn =
    '<button class="nav-item mobile-more-btn' + (moreActive ? " is-active" : "") + '" id="mobileMoreBtn" type="button" ' +
    'aria-haspopup="dialog" aria-expanded="' + (mobileMoreOpen ? "true" : "false") + '" aria-label="更多功能">' +
    icon("more") +
    '<span class="nav-label">更多</span>' +
    "</button>";
  host.innerHTML = peopleEntry + NAV.map((group) => {
    const isOpen = group.id === state.group;
    const groupIcon = icon(group.icon);
    const subs = group.views
      .map((viewId) => {
        const view = VIEWS[viewId];
        if (!view || view.hidden) return "";
        const active = state.view === viewId ? " is-active" : "";
        return (
          '<button class="nav-sub' + active + '" type="button" data-view="' + viewId + '">' +
          esc(view.navLabel || view.title) +
          "</button>"
        );
      })
      .join("");
    const hasSubs = subs.trim().length > 0;
    const item =
      '<button class="nav-item' + (group.id === state.group ? " is-active" : "") + '" type="button" ' +
      'data-group="' + group.id + '" data-view="' + group.views[0] + '">' +
      groupIcon +
      '<span class="nav-label">' + esc(group.label) + "</span>" +
      (hasSubs
        ? '<span class="nav-chevron" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M6 3.5L10.5 8 6 12.5"/></svg></span>'
        : "") +
      "</button>";
    return (
      '<div class="nav-group' + (isOpen ? " is-open" : "") + '" data-group-wrap="' + group.id + '">' +
      item +
      (hasSubs ? '<div class="nav-subs"><div class="nav-subs-inner">' + subs + "</div></div>" : "") +
      "</div>"
    );
  }).join("") + moreBtn;
  renderMobileSubnav();
  if (mobileMoreOpen) renderMobileMoreSheet();
}

function setRailStatus(kind, text) {
  const node = $("#railStatus");
  if (!node) return;
  node.className = "rail-status" + (kind ? " is-" + kind : "");
  const label = $("#railStatusText");
  if (label) label.textContent = text;
}

/* ------------------------------------------------------------
   路由
   ------------------------------------------------------------ */
let renderToken = 0;
let activeViewCleanups = [];

function registerViewCleanup(fn) {
  if (typeof fn === "function") activeViewCleanups.push(fn);
}

function runActiveViewCleanups() {
  const fns = activeViewCleanups;
  activeViewCleanups = [];
  for (const fn of fns) {
    try { fn(); } catch (_) {}
  }
}

function removeFloatingBatchBar() {
  if (typeof document === "undefined" || !document.body) return;
  const existing = document.body.querySelector(":scope > #inspectBatchBar") || document.getElementById("inspectBatchBar");
  if (existing && existing.parentNode === document.body) {
    document.body.removeChild(existing);
  }
}

function hasPendingFocusForView(targetView) {
  if (state.pendingViewFocus && String(state.pendingViewFocus.viewId || "").trim() === targetView) {
    return true;
  }
  return Boolean(
    typeof configSearchState !== "undefined" &&
    configSearchState &&
    configSearchState.pendingTarget &&
    targetView === "config"
  );
}

async function go(viewId, options) {
  const view = VIEWS[viewId];
  if (!view || view.hidden) return;
  if (viewId !== "inspect" && typeof removeFloatingBatchBar === "function") removeFloatingBatchBar();
  const opts = options || {};
  const host = $("#content");
  const prevView = VIEWS[state.view];
  const isSameView = state.view === viewId;
  const hasMountedChild = Boolean(host && (host.firstElementChild || (host.children && host.children.length > 0)));
  const canInPlace = Boolean(opts.inPlace) && isSameView && hasMountedChild;
  const hadPendingFocusAtStart = Boolean(
    opts.preserveScroll === false || hasPendingFocusForView(viewId)
  );
  if (!canInPlace && prevView && typeof prevView.unmount === "function") {
    try { prevView.unmount(); } catch (error) { /* 忽略卸载异常 */ }
  }
  const prevScrollTop = canInPlace ? (host.scrollTop || 0) : 0;
  const prevWinScrollY = canInPlace && typeof window !== "undefined" ? (window.scrollY || 0) : 0;
  const activeEl = canInPlace && typeof document !== "undefined" ? document.activeElement : null;
  const prevActiveId =
    activeEl && activeEl.id && host && typeof host.contains === "function" && host.contains(activeEl)
      ? activeEl.id
      : "";

  state.view = viewId;
  state.group = findGroupOf(viewId);
  if (typeof safeStorageSet === "function") safeStorageSet(NAV_KEY, viewId);
  else { try { const store = typeof window !== "undefined" && window ? window.localStorage : null; if (store && typeof store.setItem === "function") store.setItem(NAV_KEY, viewId); } catch (error) { /* 忽略 */ } }

  const cinemaOverview = state.mode === "cinema" && viewId === "overview";
  $("#viewEyebrow").textContent = cinemaOverview ? "MEMORY COMPANION / ARCHIVE OS" : (view.eyebrow || "Memory Companion");
  $("#viewTitle").textContent = cinemaOverview ? "记忆终端" : view.title;
  $("#viewHint").textContent = cinemaOverview ? "档案阵列、通道筛选与实时记忆状态" : (view.hint || "");
  document.title = (cinemaOverview ? "记忆终端" : view.title) + " · 记忆面板";
  renderRail();

  const token = renderToken + 1;
  renderToken = token;
  const navGuard = typeof viewNavigationGuard !== "undefined" ? viewNavigationGuard : null;
  const navTicket = navGuard ? navGuard.next() : null;
  if (!canInPlace) {
    runActiveViewCleanups();
    host.innerHTML = '<div class="skeleton" style="height:220px;border-radius:var(--mc-radius-lg)"></div>';
  }

  try {
    const loadSignal = navTicket ? navTicket.signal : undefined;
    const runLoad = (signal) => view.load(opts, signal ? { signal } : (loadSignal ? { signal: loadSignal } : {}));
    const payload = await (
      typeof withRequestSignal === "function" && navTicket
        ? withRequestSignal(loadSignal, runLoad)
        : runLoad(loadSignal)
    );
    if (token !== renderToken || (navGuard && !navGuard.isCurrent(navTicket))) return;
    runActiveViewCleanups();
    host.innerHTML = "";
    const node = document.createElement("div");
    if (canInPlace && node.classList && typeof node.classList.add === "function") {
      node.classList.add("is-inplace-refresh");
    }
    const skipInPlaceScrollRestore = Boolean(
      hadPendingFocusAtStart || hasPendingFocusForView(viewId)
    );
    node.innerHTML = view.render(payload, opts);
    if (typeof wrapResponsiveTables === "function") wrapResponsiveTables(node);
    host.appendChild(node);
    if (typeof view.mount === "function") {
      const cleanup = view.mount(node, payload, opts);
      registerViewCleanup(cleanup);
    }
    if (typeof applyPendingViewFocus === "function") {
      applyPendingViewFocus(view, node, opts);
    }
    if (canInPlace && !skipInPlaceScrollRestore) {
      host.scrollTop = prevScrollTop;
      if (prevWinScrollY && typeof window !== "undefined" && typeof window.scrollTo === "function") {
        window.scrollTo(0, prevWinScrollY);
      }
      if (prevActiveId) {
        const nextActive = $("#" + prevActiveId.replace(/[^a-zA-Z0-9_-]/g, "\\$&"), node);
        if (nextActive && !nextActive.disabled && typeof nextActive.focus === "function") {
          try { nextActive.focus({ preventScroll: true }); } catch (err) { nextActive.focus(); }
        }
      }
    }
  } catch (error) {
    if (
      token !== renderToken
      || (navGuard && !navGuard.isCurrent(navTicket))
      || (typeof isAbortError === "function" && isAbortError(error))
    ) return;
    if (canInPlace) {
      toast("刷新视图失败：" + (error.message || "未知错误"), "error");
      return;
    }
    host.innerHTML =
      '<div class="empty"><b>这个视图没能加载出来</b><span>' + esc(error.message || "未知错误") + "</span></div>";
  }
}

function refresh() {
  go(state.view, { silent: true });
}

/* ------------------------------------------------------------
   组件片段
   ------------------------------------------------------------ */
function kpi(label, value, foot, tone, goto, iconName, filter) {
  const inner =
    (iconName ? icon(iconName, "kpi-icon") : "") +
    '<span class="kpi-label">' + esc(label) + "</span>" +
    '<span class="kpi-value">' + esc(value) + "</span>" +
    (foot ? '<span class="kpi-foot">' + esc(foot) + "</span>" : "");
  const toneAttr = tone ? ' data-tone="' + esc(tone) + '"' : "";
  if (goto) {
    return (
      '<button class="kpi is-link" type="button"' + toneAttr +
      ' data-goto="' + esc(goto) + '"' +
      (filter ? ' data-filter="' + esc(filter) + '"' : "") + ">" +
      inner +
      '<span class="kpi-go" aria-hidden="true">›</span></button>'
    );
  }
  return '<article class="kpi"' + toneAttr + ">" + inner + "</article>";
}

function badge(text, tone) {
  return '<span class="badge' + (tone ? '" data-tone="' + esc(tone) : "") + '">' + esc(text) + "</span>";
}

function emptyState(title, text) {
  return '<div class="empty"><b>' + esc(title) + "</b><span>" + esc(text) + "</span></div>";
}

function card(title, sub, bodyHtml, actionsHtml, extraClass) {
  return (
    '<section class="card ' + (extraClass || "") + '">' +
    '<div class="card-head"><div><h3>' + esc(title) + "</h3>" +
    (sub ? '<div class="card-sub">' + esc(sub) + "</div>" : "") +
    "</div>" +
    (actionsHtml ? '<div class="card-head-actions">' + actionsHtml + "</div>" : "") +
    "</div>" +
    (bodyHtml || "") +
    "</section>"
  );
}

function meter(label, value, max) {
  const pct = clamp(((Number(value) || 0) / (Number(max) || 1)) * 100, 0, 100);
  return (
    '<div class="meter"><div class="meter-head"><span>' + esc(label) + "</span><b>" + esc(num(value)) + "</b></div>" +
    '<div class="meter-track"><div class="meter-fill" style="width:' + pct.toFixed(1) + '%"></div></div></div>'
  );
}

const SCOPE_META = {
  private: { label: "私聊", tone: "private", icon: "chat", desc: "一对一会话中沉淀的记忆" },
  group: { label: "群聊", tone: "group", icon: "users", desc: "群窗口内的公共与成员记忆" },
  profile: { label: "用户档案", tone: "relation", icon: "user", desc: "画像 / 偏好 / 关系的统一档案" },
  personal: { label: "Bot 个人记忆", tone: "personal", icon: "sun", desc: "Bot 自身日程、相册与主观记忆" },
  core: { label: "核心记忆", tone: "gold", icon: "star", desc: "强制注入的稳定事实与规则" },
  external: { label: "外部接口", tone: "external", icon: "plug", desc: "由其他插件经 bridge 写入" },
};

const TYPE_LABEL = {
  core_memory: "核心记忆",
  profile: "画像",
  user_profile: "画像",
  user_habit: "习惯",
  preference: "偏好",
  user_preference: "偏好",
  relationship: "关系",
  relationship_claim: "关系",
  relationship_phase_summary: "关系阶段",
  fact: "事实",
  stable_fact: "稳定事实",
  user_fact: "用户事实",
  assertion: "长期断言",
  observation: "观察记录",
  manual_memory: "手动记忆",
  explicit_memory: "明确记忆",
  event: "事件",
  raw_event: "原始事件",
  episode: "事件片段",
  conversation_event: "会话事件",
  important_event: "重要事件",
  timeline_event: "时间线事件",
  external_event: "外部事件",
  external_memory: "外部记忆",
  shared_experience: "共同经历",
  shared_watch: "一起看",
  shared_call: "一起通话",
  state: "稳定状态",
  current_state: "当前状态",
  stable_state: "稳定状态",
  plan: "计划",
  promise: "承诺",
  promise_memory: "承诺记忆",
  open_loop: "待续事项",
  todo_memory: "待办事项",
  emotion: "情绪",
  emotion_state: "情绪状态",
  emotional_debt: "情绪羁绊",
  schedule: "日程",
  schedule_fragment: "日程片段",
  daily_digest: "每日摘要",
  conversation_summary: "对话摘要",
  memory_decay_summary: "归档摘要",
  action: "行为",
  self_action: "自主行为",
  image_action: "图像行为",
  image_observation: "图像观察",
  search_action: "检索行为",
  qzone_action: "动态行为",
  proactive_message: "主动消息",
  persona_life: "角色生活",
  creative_work: "创作记录",
  reading_memory: "阅读记忆",
  tool_memory: "工具记忆",
  bot_schedule_plan: "日程计划",
  bot_observed_activity: "实际活动",
  bot_schedule_reconciliation: "日程核对",
  bot_window_snapshot: "时段快照",
  bot_daily_diary: "每日日记",
  bot_creative_work: "创作档案",
  bot_media_memory: "影像记忆",
  bot_subjective_memory: "主观记忆",
  bot_shared_activity: "共同活动",
  bot_detail_fragment: "生活细节",
  bot_calendar_event: "日历事件",
  bot_proactive_message: "主动发言",
  thought: "想法",
  companion_note: "陪伴想法",
  internal_note: "内部想法",
  summary: "摘要",
  note: "备注",
  rule: "规则",
  boundary: "边界",
};

const VISIBILITY_LABEL = {
  public: "公开",
  private: "私有",
  group_shared: "群内共享",
  bot_self: "仅 Bot 自身",
  restricted: "受限",
};

const LIFECYCLE_LABEL = {
  active: "活跃",
  stable: "稳定",
  fading: "淡出",
  archived: "归档",
  expired: "过期",
};

const VALIDITY_LABEL = {
  current: "当前有效",
  historical: "历史有效",
  unknown: "待确认",
  superseded: "已被取代",
};

const DURABILITY_LABEL = { permanent: "永久", durable: "长期", transient: "短期" };
const SENSITIVITY_LABEL = { low: "低", normal: "普通", high: "高", critical: "敏感" };
const REALITY_LABEL = { real: "真实", fictional: "虚构", uncertain: "不确定" };

const WEIGHT_LABEL = {
  persona_importance: "人格重要性",
  relationship_weight: "关系",
  emotional_weight: "情绪",
  promise_weight: "承诺",
  open_loop_weight: "未完成",
  creative_weight: "创作",
  preference_weight: "偏好",
  self_continuity_weight: "自我连续",
  freshness_weight: "新鲜度",
  scar_weight: "伤痕",
  emotional_debt_weight: "情绪债",
  intimacy_weight: "亲密度",
  vulnerability_weight: "脆弱",
};

function memoryTone(memory) {
  const scope = compact(memory.scope);
  if (scope === "private") return "private";
  if (scope === "group") return "group";
  const type = compact(memory.memory_type);
  if (type === "relationship") return "relation";
  if (type === "preference" || type === "profile") return "relation";
  if (type === "fact" || type === "state") return "fact";
  if (compact(memory.source_plugin) && compact(memory.source_plugin) !== "self") return "external";
  return "";
}

function memoryTitle(memory) {
  const summary = compact(memory.canonical_summary);
  if (summary) return summary;
  const content = compact(memory.content);
  if (!content) return "（空内容）";
  const firstLine = content.split(/\r?\n/)[0].trim();
  return firstLine || content.slice(0, 60);
}

function memoryRow(memory, index) {
  const tone = memoryTone(memory);
  const title = memoryTitle(memory);
  const typeLabel = TYPE_LABEL[compact(memory.memory_type)] || compact(memory.memory_type) || "记忆";
  const scopeLabel = SCOPE_META[compact(memory.scope)] ? SCOPE_META[compact(memory.scope)].label : compact(memory.scope) || "未分类";
  const parts = [typeLabel, scopeLabel];
  if (compact(memory.subject && memory.subject.name)) parts.push(compact(memory.subject.name));
  if (compact(memory.updated_at_local)) parts.push(compact(memory.updated_at_local));
  return (
    '<button class="row" type="button" data-memory="' + esc(memory.id) + '">' +
    '<div class="row-main"><div class="row-title">' + esc(clip(title, 96)) + "</div>" +
    '<div class="row-sub">' + esc(parts.join(" · ")) + "</div></div>" +
    '<div class="row-meta">' +
    (tone ? badge(scopeLabel, tone) : "") +
    badge("重要 " + num(compact(memory.importance, 0)), "accent") +
    "</div></button>"
  );
}

/* ============================================================
   记忆详情抽屉
   ============================================================ */
function memoryDetailHtml(memory) {
  const type = compact(memory.memory_type);
  const scope = compact(memory.scope);
  const tone = memoryTone(memory);
  const weights = memory.persona_weights && typeof memory.persona_weights === "object" ? memory.persona_weights : {};
  const weightKeys = Object.keys(weights).filter((key) => Number.isFinite(Number(weights[key])));
  const tags = Array.isArray(memory.tags) ? memory.tags : [];
  const topics = Array.isArray(memory.topics) ? memory.topics : [];
  const facts = Array.isArray(memory.key_facts) ? memory.key_facts : [];
  const range = memory.time_range && typeof memory.time_range === "object" ? memory.time_range : {};

  const section = (title, body) =>
    body ? '<div class="drawer-section"><h4>' + esc(title) + "</h4>" + body + "</div>" : "";

  const kv = (pairs) =>
    '<dl class="kv">' +
    pairs
      .filter((pair) => compact(pair[1]) !== "")
      .map((pair) => "<dt>" + esc(pair[0]) + "</dt><dd>" + esc(pair[1]) + "</dd>")
      .join("") +
    "</dl>";

  const cleanEvidenceText = (raw) => {
    const atlasApi = typeof window !== "undefined" ? window.MemoryAtlasView : null;
    if (atlasApi && typeof atlasApi.sanitizeEvidencePreviewText === "function") {
      return atlasApi.sanitizeEvidencePreviewText(raw);
    }
    if (raw === null || raw === undefined) return "";
    return String(raw)
      .replace(/<!--\s*private_companion_[\s\S]*?-->/gi, "")
      .replace(/<(?:think|thinking|reasoning)\b[^>]*>[\s\S]*?<\/(?:think|thinking|reasoning)\s*>/gi, "")
      .replace(/<(?:think|thinking|reasoning)\b[^>]*\/>/gi, "")
      .replace(/<(pc_(?:meta|instr|reaction_expression|boundary_flag|member_safety|history_media|turn_done|closing|no_reply))\b[^>]*>[\s\S]*?<\/\1\s*>/gi, "")
      .replace(/<\/?pc_(?:meta|instr|reaction_expression|boundary_flag|member_safety|history_media|turn_done|closing|no_reply)\b[^>]*\/?>/gi, "")
      .replace(/<\/?pc_(?:reply|seg|voice|tts)\b[^>]*\/?>/gi, "")
      .replace(/<personality_sync\b[^>]*>[\s\S]*?<\/personality_sync\s*>/gi, "")
      .replace(/\[\[(?:TTSBLOCK|PCTTS):[^\]]*\]\]/gi, "")
      .replace(/<<\s*PRIVATE_COMPANION_SPLIT\s*>>/gi, "\n")
      .replace(/@([^\s@()（）][^\s@]{0,39}?)\s*[(（]\s*\d{5,15}\s*[)）]/g, "@$1")
      .replace(/\s*\[引用链上下文\]\s*直接被引用\s*[:：]\s*/g, "\n引用：")
      .replace(/[\s;；]*第\s*\d+\s*层引用\s*[:：]\s*/g, "\n更早引用：")
      .trim();
  };
  const evidencePreviewSafe = cleanEvidenceText(memory.evidence_preview);
  const rows = [
    section(
      "内容",
      '<div class="drawer-content">' + esc(compact(memory.content, "（空）")) + "</div>"
    ),
    section(
      "摘要",
      compact(memory.canonical_summary)
        ? '<div class="drawer-content">' + esc(memory.canonical_summary) + "</div>"
        : ""
    ),
    facts.length
      ? section(
          "关键事实",
          '<div class="row-list">' +
            facts.map((fact) => '<div class="row" style="cursor:default"><div class="row-main"><div class="row-title" style="white-space:normal">' + esc(fact) + "</div></div></div>").join("") +
            "</div>"
        )
      : "",
    section("证据", compact(evidencePreviewSafe) ? '<div class="drawer-content">' + esc(evidencePreviewSafe) + "</div>" : ""),
    section(
      "分类与来源",
      kv([
        ["记忆 ID", compact(memory.id)],
        ["类型", (TYPE_LABEL[type] || type || "-") + (type ? "（" + type + "）" : "")],
        ["范围", (SCOPE_META[scope] ? SCOPE_META[scope].label : scope || "-")],
        ["会话", compact(memory.session_id)],
        ["群 ID", compact(memory.group_id)],
        ["来源插件", compact(memory.source_plugin) || "本插件"],
        ["导入批次", compact(memory.import_batch_id)],
        ["主体", compact(memory.subject && memory.subject.name) + (compact(memory.subject && memory.subject.role) ? "（" + compact(memory.subject.role) + "）" : "")],
        ["客体", compact(memory.object && memory.object.name)],
        ["人格 ID", compact(memory.persona_id)],
        ["归属 Bot", compact(memory.owner_bot_id)],
      ])
    ),
    section(
      "权重",
      kv([
        ["重要性", num(memory.importance)],
        ["置信度", num(memory.confidence)],
        ["显著性", num(memory.salience)],
        ["强化分", num(memory.reinforcement_score)],
        ["注入次数", String(int(memory.injection_count))],
        ["最近注入", fmtTime(memory.last_injected_at)],
      ]) +
        (weightKeys.length
          ? '<div class="tag-row" style="margin-top:9px">' +
            weightKeys
              .slice(0, 12)
              .map((key) => badge((WEIGHT_LABEL[key] || key) + " " + num(weights[key]), "accent"))
              .join("") +
            "</div>"
          : "")
    ),
    section(
      "生命周期",
      kv([
        ["可见性", (VISIBILITY_LABEL[compact(memory.visibility)] || compact(memory.visibility) || "-")],
        ["可说性", compact(memory.sayability)],
        ["现实层级", (REALITY_LABEL[compact(memory.reality_level)] || compact(memory.reality_level) || "-")],
        ["生命周期", (LIFECYCLE_LABEL[compact(memory.lifecycle)] || compact(memory.lifecycle) || "-")],
        ["时效状态", (VALIDITY_LABEL[compact(memory.validity_status)] || compact(memory.validity_status) || "-")],
        ["有效区间", (compact(memory.valid_from) || "…") + " → " + (compact(memory.valid_to) || "…")],
        ["持久度", (DURABILITY_LABEL[compact(memory.durability)] || compact(memory.durability) || "-")],
        ["敏感度", (SENSITIVITY_LABEL[compact(memory.sensitivity)] || compact(memory.sensitivity) || "-")],
        ["记忆理由", compact(memory.memory_reason)],
        ["提及策略", compact(memory.mention_policy)],
        ["可提及分", memory.mentionability_score === null || memory.mentionability_score === undefined ? "" : num(memory.mentionability_score)],
        ["关系阶段", compact(memory.relationship_phase)],
        ["衰减模式", compact(memory.decay_mode)],
        ["时间范围", compact(range.start_at_local) ? compact(range.start_at_local) + " → " + compact(range.end_at_local) : ""],
      ])
    ),
    section(
      "时间",
      kv([
        ["创建", fmtTime(memory.created_at) + "（" + compact(memory.created_at_local) + "）"],
        ["更新", fmtTime(memory.updated_at) + "（" + compact(memory.updated_at_local) + "）"],
        ["发生", fmtTime(memory.occurred_at) + "（" + compact(memory.occurred_at_local) + "）"],
      ])
    ),
    section(
      "标签与主题",
      (tags.length ? '<div class="tag-row">' + tags.map((tag) => badge(tag, "fact")).join("") + "</div>" : "") +
        (topics.length ? '<div class="tag-row" style="margin-top:6px">' + topics.map((tag) => badge(tag, "gold")).join("") + "</div>" : "")
    ),
    section(
      "去重与合并",
      kv([
        ["规范键", compact(memory.canonical_key)],
        ["合并条数", String(int(memory.merged_count))],
        ["内容指纹", compact(memory.content_fingerprint)],
        ["复核状态", compact(memory.review_status)],
      ])
    ),
  ].join("");

  const remStrip = buildDrawerRemediationHtml(memory);
  const sourceEventCount = int(memory.source_event_count);
  const resummarizeEligible =
    typeof memory.resummarize_eligible === "boolean"
      ? memory.resummarize_eligible
      : sourceEventCount >= 2;
  const rawResummarizeHistory =
    memory.metadata && Array.isArray(memory.metadata.resummarize_history)
      ? memory.metadata.resummarize_history
      : [];
  const resummarizeHistoryCount = Math.max(
    int(memory.resummarize_history_count),
    rawResummarizeHistory.length
  );
  const canRevertResummarize =
    Boolean(memory.can_revert_resummarize) || resummarizeHistoryCount > 0;

  const resummarizeCard =
    resummarizeEligible || canRevertResummarize
      ? '<div class="resummarize-card" id="memoryResummarizeCard" data-source-count="' +
        String(sourceEventCount) +
        '">' +
        '<div class="resummarize-head">' +
          '<div class="resummarize-title">' +
            '<b>用原文重新总结</b>' +
            (sourceEventCount >= 2
              ? badge("基于 " + sourceEventCount + " 条原文", "accent")
              : "") +
            (canRevertResummarize
              ? badge("可撤销 · " + resummarizeHistoryCount + " 版", "gold")
              : "") +
          "</div>" +
          '<p class="resummarize-desc">用当前配置的总结模型与提示词重跑原始聊天记录，严格保留归属、时间、可见性与手动权重，并保存可回滚快照。</p>' +
        "</div>" +
        '<div class="resummarize-actions">' +
          (resummarizeEligible
            ? '<button class="btn is-sm is-primary" type="button" id="resummarizeApplyBtn">用原文重新总结</button>' +
              '<button class="btn is-sm" type="button" id="resummarizePreviewBtn">预览对比</button>'
            : "") +
          (canRevertResummarize
            ? '<button class="btn is-sm" type="button" id="resummarizeRevertBtn">撤销重总结</button>'
            : "") +
        "</div>" +
        '<div class="resummarize-slot" id="resummarizeSlot" aria-live="polite"></div>' +
        "</div>"
      : "";

  const actions =
    remStrip +
    '<div class="drawer-section"><h4>血缘脉络与星图定位</h4>' +
    '<div class="card is-tight" style="background:var(--surface-2);display:grid;gap:10px">' +
      '<div class="pill-row">' +
        '<button class="btn is-sm is-primary" type="button" id="openMemoryLineageBtn" data-lineage-memory="' + esc(compact(memory.id)) + '">查看记忆血缘链</button>' +
        '<button class="btn is-sm" type="button" id="locateInAtlasVectorBtn">在语义星海定位</button>' +
        '<button class="btn is-sm" type="button" id="locateInAtlasGraphBtn">在脉络图谱查看</button>' +
      "</div>" +
      '<div id="memoryMiniAtlasWrap" class="section-note">正在读取关联星图预览…</div>' +
    "</div></div>" +
    '<div class="drawer-section"><h4>操作</h4>' +
    resummarizeCard +
    '<div class="card is-tight" style="background:var(--surface-2)">' +
    '<div class="config-form">' +
    '<button class="btn is-sm assembly-open-btn" type="button" id="openAssemblyViewerBtn">打开三维结构</button>' +
    '<div class="field"><span>内容</span><textarea id="editContent" rows="5">' + esc(compact(memory.content)) + "</textarea></div>" +
    '<div class="field is-inline"><span>重要性</span><input id="editImportance" type="number" step="0.01" min="0" max="1" value="' + esc(num(memory.importance, 2) === "-" ? "0.5" : num(memory.importance, 2)) + '" /></div>' +
    '<div class="field is-inline"><span>置信度</span><input id="editConfidence" type="number" step="0.01" min="0" max="1" value="' + esc(num(memory.confidence, 2) === "-" ? "0.5" : num(memory.confidence, 2)) + '" /></div>' +
    '<div class="field is-inline"><span>显著性</span><input id="editSalience" type="number" step="0.01" min="0" max="1" value="' + esc(num(memory.salience, 2) === "-" ? "0.5" : num(memory.salience, 2)) + '" /></div>' +
    '<div class="field is-inline"><span>可见性</span><select id="editVisibility">' +
      Object.keys(VISIBILITY_LABEL).map((key) => '<option value="' + key + '"' + (compact(memory.visibility) === key ? " selected" : "") + ">" + VISIBILITY_LABEL[key] + "</option>").join("") +
    "</select></div>" +
    '<div class="field is-inline"><span>生命周期</span><select id="editLifecycle">' +
      Object.keys(LIFECYCLE_LABEL).map((key) => '<option value="' + key + '"' + (compact(memory.lifecycle) === key ? " selected" : "") + ">" + LIFECYCLE_LABEL[key] + "</option>").join("") +
    "</select></div>" +
    '<div class="pill-row" style="justify-content:flex-end;margin-top:4px">' +
      '<button class="btn is-sm is-danger" type="button" id="deleteMemoryBtn">删除</button>' +
      '<button class="btn is-sm is-primary" type="button" id="saveMemoryBtn">保存修改</button>' +
    "</div></div></div></div>";

  return rows + actions;
}

function renderResummarizePreviewHtml(result) {
  const beforeText = compact(result && result.before && result.before.content, "（空）");
  const afterText = compact(result && result.after && result.after.content, "（空）");
  const afterFacts =
    result && result.after && Array.isArray(result.after.key_facts)
      ? result.after.key_facts.filter((item) => compact(item))
      : [];
  const providerId = compact(result && (result.provider_id || (result.after && result.after.summary_provider_id)));
  const count = int(result && result.source_event_count);
  return (
    '<div class="resummarize-preview" id="resummarizePreviewBox">' +
      '<div class="resummarize-preview-head">' +
        '<span>重总结预览（基于 ' + String(count) + " 条原文" + (providerId ? " · " + esc(providerId) : "") + "）</span>" +
      "</div>" +
      '<div class="resummarize-diff">' +
        '<div class="resummarize-diff-col">' +
          '<div class="resummarize-diff-label">原内容</div>' +
          '<div class="resummarize-diff-body">' + esc(beforeText) + "</div>" +
        "</div>" +
        '<div class="resummarize-diff-col is-after">' +
          '<div class="resummarize-diff-label">新总结预览</div>' +
          '<div class="resummarize-diff-body">' + esc(afterText) + "</div>" +
          (afterFacts.length
            ? '<ul class="resummarize-fact-list">' +
              afterFacts.slice(0, 6).map((fact) => "<li>" + esc(fact) + "</li>").join("") +
              "</ul>"
            : "") +
        "</div>" +
      "</div>" +
      '<div class="resummarize-preview-actions">' +
        '<button class="btn is-sm" type="button" id="resummarizeCancelPreviewBtn">取消</button>' +
        '<button class="btn is-sm is-primary" type="button" id="resummarizeConfirmApplyBtn">确认应用重总结</button>' +
      "</div>" +
    "</div>"
  );
}

function buildDrawerRemediationHtml(memory) {
  if (!memory || typeof memory !== "object" || !compact(memory.id)) return "";
  const meta = memory.metadata && typeof memory.metadata === "object" ? memory.metadata : {};
  const memType = compact(memory.memory_type).toLowerCase();
  const validity = compact(memory.validity_status).toLowerCase();
  const lifecycle = compact(memory.lifecycle).toLowerCase();
  const visibility = compact(memory.visibility).toLowerCase();
  const durability = compact(memory.durability).toLowerCase();
  const sensitivity = compact(memory.sensitivity).toLowerCase();
  const mentionPolicy = compact(memory.mention_policy || meta.mention_policy).toLowerCase();
  const sayability = compact(memory.sayability).toLowerCase();
  const reviewStatus = compact(memory.review_status).toLowerCase();
  const profileState = compact(memory.profile_state || meta.profile_state || meta.status).toLowerCase();
  const extractor = compact(meta.extractor).toLowerCase();
  const producerKind = compact(meta.producer_kind).toLowerCase();
  const isProfileType =
    memType === "user_profile" ||
    memType === "user_preference" ||
    memType === "user_habit" ||
    memType === "person_profile" ||
    memType === "relationship_state" ||
    memType === "relationship_claim";
  const isRuleProfile =
    (extractor.indexOf("rule_") === 0 || producerKind.indexOf("rule_") === 0) &&
    (isProfileType || Boolean(compact(meta.profile_dimension)) || Boolean(profileState));
  const needsProfileActivation =
    (Boolean(profileState) && profileState !== "active") ||
    (isRuleProfile && profileState !== "active");
  const validTo = compact(memory.valid_to);
  const validToMs = validTo ? Date.parse(validTo) : NaN;
  const isExpiredByTime = Number.isFinite(validToMs) && validToMs <= Date.now();
  const needsReactivate =
    needsProfileActivation ||
    isExpiredByTime ||
    (validity && validity !== "active") ||
    lifecycle === "archived" ||
    lifecycle === "raw_event" ||
    reviewStatus === "pending" ||
    reviewStatus === "rejected" ||
    visibility === "internal";
  const needsMentionRelax =
    sensitivity === "restricted" ||
    mentionPolicy === "avoid_unless_asked" ||
    mentionPolicy === "tone_only" ||
    sayability === "indirect";
  const isPinned = durability === "pinned";

  const btns = [];
  if (needsReactivate) {
    btns.push(
      '<button class="btn is-sm is-primary" type="button" data-drawer-remediate="reactivate">' +
        (needsProfileActivation ? "激活画像并恢复" : "恢复有效") +
      "</button>"
    );
  }
  if (!isPinned) {
    btns.push(
      '<button class="btn is-sm' + (needsReactivate ? "" : " is-primary") + '" type="button" data-drawer-remediate="promote_important">提升为重要记忆（免衰减）</button>'
    );
  }
  if (needsMentionRelax) {
    btns.push(
      '<button class="btn is-sm" type="button" data-drawer-remediate="allow_direct_mention">允许正常提及</button>'
    );
  }
  btns.push(
    '<button class="btn is-sm is-ghost" type="button" id="drawerSimulateMicroBtn">按此记忆上下文模拟召回</button>'
  );

  const statusHints = [];
  if (needsProfileActivation) statusHints.push("画像状态未激活（" + (profileState || "profile_state_missing") + "）");
  if (isExpiredByTime || (validity && validity !== "active")) statusHints.push("当前状态不可直接召回");
  if (lifecycle === "archived") statusHints.push("已归档");
  if (sensitivity === "restricted") statusHints.push("受限敏感度");
  if (mentionPolicy === "avoid_unless_asked" || mentionPolicy === "tone_only") {
    statusHints.push("提及策略：" + mentionPolicy);
  }
  if (isPinned) statusHints.push("已钉选免衰减");

  const undo = microState.lastRemediation && microState.lastRemediation.id === compact(memory.id)
    ? microState.lastRemediation
    : null;
  const undoStrip = undo
    ? '<div class="micro-rem-feedback is-ok" id="drawerRemFeedback">' +
        "<span>已执行：" + esc(undo.summary) + "</span>" +
        '<div class="micro-rem-feedback-actions">' +
          (compact(microState.query)
            ? '<button class="btn is-xs is-primary" type="button" id="drawerRerunMicroBtn">重新运行本次模拟</button>'
            : "") +
          (undo.previousState
            ? '<button class="btn is-xs is-ghost" type="button" id="drawerUndoRemBtn">撤销刚才修改</button>'
            : "") +
        "</div>" +
      "</div>"
    : "";

  return (
    '<div class="drawer-section"><h4>快捷修复与召回诊断</h4>' +
    '<div class="card is-tight micro-drawer-rem-card">' +
      (statusHints.length
        ? '<div class="micro-drawer-rem-status">' + esc(statusHints.join(" · ")) + "</div>"
        : '<div class="micro-drawer-rem-status">所有修复均支持一键撤销，修改后可立即在显微镜验证效果。</div>') +
      '<div class="micro-drawer-rem-actions">' + btns.join("") + "</div>" +
      undoStrip +
    "</div></div>"
  );
}

let currentDrawerMemory = null;

function bindMemoryActions(memoryId, initialBannerHtml) {
  const memory = currentDrawerMemory && compact(currentDrawerMemory.id) === compact(memoryId) ? currentDrawerMemory : null;
  const vecBtn = $("#locateInAtlasVectorBtn");
  if (vecBtn) {
    vecBtn.addEventListener("click", () => {
      closeDrawer();
      go("atlas", { tab: "vector", focusMemory: memoryId });
    });
  }
  const graphBtn = $("#locateInAtlasGraphBtn");
  if (graphBtn) {
    graphBtn.addEventListener("click", () => {
      closeDrawer();
      go("atlas", { tab: "graph", focusMemory: memoryId });
    });
  }
  const miniWrap = $("#memoryMiniAtlasWrap");
  if (miniWrap) {
    apiGet("/atlas/ego?memory_id=" + encodeURIComponent(memoryId) + "&hops=1&max_nodes=14&max_edges=18")
      .then((ego) => {
        const cur = $("#memoryMiniAtlasWrap");
        if (!cur || cur !== miniWrap) return;
        const nodes = (ego && ego.nodes) || [];
        const edges = (ego && ego.edges) || [];
        if (!nodes.length) {
          cur.textContent = "该记忆暂无直接知识图谱连边，可点击上方在语义星海中查看语义近邻。";
          return;
        }
        const W = 280;
        const H = 128;
        const pos = new Map();
        const centers = new Set(ego.center_ids || []);
        const pts = nodes.map((n, i) => {
          const isCenter = centers.has(n.id) || i === 0;
          const ang = (Math.PI * 2 * i) / Math.max(1, nodes.length);
          const x = W * 0.5 + (isCenter ? 0 : Math.cos(ang) * 96);
          const y = H * 0.5 + (isCenter ? 0 : Math.sin(ang) * 44);
          pos.set(n.id, { x, y, n, isCenter });
          return { x, y, n, isCenter };
        });
        const lines = edges
          .map((e) => {
            const a = pos.get(e.source);
            const b = pos.get(e.target);
            if (!a || !b) return "";
            return '<line x1="' + a.x.toFixed(1) + '" y1="' + a.y.toFixed(1) + '" x2="' + b.x.toFixed(1) + '" y2="' + b.y.toFixed(1) + '" stroke="var(--accent-line)" stroke-width="1.2" />';
          })
          .join("");
        const circles = pts
          .map(
            (p) =>
              '<circle cx="' + p.x.toFixed(1) + '" cy="' + p.y.toFixed(1) + '" r="' + (p.isCenter ? 6 : 4) + '" fill="' + (p.isCenter ? "var(--accent)" : "var(--c-fact)") + '" />' +
              '<text x="' + p.x.toFixed(1) + '" y="' + (p.y - (p.isCenter ? 9 : 7)).toFixed(1) + '" text-anchor="middle" fill="var(--text-2)" font-size="9.5">' + esc(clip(p.n.label || p.n.id, 9)) + "</text>"
          )
          .join("");
        cur.innerHTML =
          '<svg viewBox="0 0 ' + W + " " + H + '" style="width:100%;height:128px;display:block;border-radius:var(--mc-radius-xs);background:var(--space-1)" aria-hidden="true">' +
          lines + circles + "</svg>";
      })
      .catch(() => {
        const cur = $("#memoryMiniAtlasWrap");
        if (cur && cur === miniWrap) cur.textContent = "关联星图预览暂不可用。";
      });
  }
  const lineageBtn = $("#openMemoryLineageBtn");
  if (lineageBtn) {
    lineageBtn.addEventListener("click", () => {
      if (typeof openLineageDrawer === "function") openLineageDrawer(memoryId);
    });
  }
  const viewerBtn = $("#openAssemblyViewerBtn");
  if (viewerBtn) viewerBtn.addEventListener("click", () => openAssemblyViewer(memoryId));

  $$("[data-drawer-remediate]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const action = compact(btn.dataset.drawerRemediate);
      if (!action) return;
      try {
        await withBusy("正在修复记忆…", async () => {
          const res = await apiPost("/memory/remediate", { id: memoryId, action });
          microState.lastRemediation = {
            id: memoryId,
            action,
            summary: compact(res && res.summary) || "记忆已修复",
            previousState: (res && res.previous_state) || null,
            title: memory ? clip(memoryTitle(memory), 42) : memoryId,
          };
          invalidatePool();
          toast(microState.lastRemediation.summary, "ok");
          await openMemory(memoryId);
        });
      } catch (error) {
        toast("修复记忆失败：" + ((error && error.message) || "请稍后重试"), "error");
      }
    });
  });

  const undoBtn = $("#drawerUndoRemBtn");
  if (undoBtn) {
    undoBtn.addEventListener("click", async () => {
      const undo = microState.lastRemediation;
      if (!undo || undo.id !== memoryId || !undo.previousState) return;
      try {
        await withBusy("正在撤销修改…", async () => {
          const res = await apiPost("/memory/remediate", {
            id: memoryId,
            action: "revert",
            previous_state: undo.previousState,
          });
          microState.lastRemediation = null;
          invalidatePool();
          toast(compact(res && res.summary) || "已撤销修复", "ok");
          await openMemory(memoryId);
        });
      } catch (error) {
        toast("撤销修改失败：" + ((error && error.message) || "请稍后重试"), "error");
      }
    });
  }

  const rerunBtn = $("#drawerRerunMicroBtn");
  if (rerunBtn) {
    rerunBtn.addEventListener("click", () => {
      closeDrawer();
      openMicroscopeWithContext({
        query: microState.query,
        scope: microState.scope,
        user_id: microState.userId,
        group_id: microState.groupId,
        bot_id: microState.botId,
        persona_id: microState.personaId,
        focus_memory_id: memoryId,
        auto_run: true,
      });
    });
  }

  const simBtn = $("#drawerSimulateMicroBtn");
  if (simBtn && memory) {
    simBtn.addEventListener("click", () => {
      const ctx = extractMemoryMicroContext(memory);
      closeDrawer();
      openMicroscopeWithContext({
        query: compact(memory.canonical_summary) || compact(memory.content) || microState.query,
        scope: ctx.scope,
        user_id: ctx.userId,
        group_id: ctx.groupId,
        bot_id: ctx.botId,
        persona_id: ctx.personaId,
        focus_memory_id: memoryId,
        auto_run: true,
      });
    });
  }

  const resummarizeCard = $("#memoryResummarizeCard");
  if (resummarizeCard) {
    let resummarizeBusy = false;
    const slot = $("#resummarizeSlot");
    const sourceCount = int(resummarizeCard.dataset ? resummarizeCard.dataset.sourceCount : 0);
    const setCardBusy = (busy, message) => {
      resummarizeBusy = busy;
      ["#resummarizeApplyBtn", "#resummarizePreviewBtn", "#resummarizeRevertBtn", "#resummarizeConfirmApplyBtn", "#resummarizeInlineRevertBtn"].forEach((sel) => {
        const btn = $(sel);
        if (btn) btn.disabled = busy;
      });
      if (busy && slot) {
        slot.innerHTML =
          '<div class="resummarize-loading">' +
            '<span class="resummarize-spinner" aria-hidden="true"></span>' +
            "<span>" + esc(message || "正在处理…") + "</span>" +
          "</div>";
      }
    };

    const runResummarize = async (action) => {
      if (resummarizeBusy) return;
      if (action === "revert") {
        const confirmed = await showInlineConfirmation(
          "撤销重新总结",
          "将把这条记忆的正文、摘要、关键事实与标签逐字节恢复到本次重总结之前的版本。确定撤销？",
          "确认撤销"
        );
        if (!confirmed) return;
      }
      const loadingLabel =
        action === "preview"
          ? "正在基于 " + (sourceCount || 2) + " 条原文生成重总结预览…"
          : action === "revert"
            ? "正在撤销重总结并恢复原版本…"
            : "正在基于 " + (sourceCount || 2) + " 条原文重新总结…";
      setCardBusy(true, loadingLabel);
      try {
        const res = await apiPost("/memory/resummarize", { id: memoryId, action });
        if (action === "preview") {
          setCardBusy(false);
          if (slot) {
            slot.innerHTML = renderResummarizePreviewHtml(res);
            const cancelBtn = $("#resummarizeCancelPreviewBtn");
            if (cancelBtn) {
              cancelBtn.addEventListener("click", () => {
                slot.innerHTML = "";
              });
            }
            const confirmBtn = $("#resummarizeConfirmApplyBtn");
            if (confirmBtn) {
              confirmBtn.addEventListener("click", () => runResummarize("apply"));
            }
          }
          toast("已生成原文重总结预览", "ok");
          return;
        }

        invalidatePool();
        const updatedMemory = res && res.memory && typeof res.memory === "object" ? res.memory : null;
        if (action === "apply") {
          const appliedCount = int((res && res.source_event_count) || sourceCount);
          toast("已基于 " + appliedCount + " 条原文完成重新总结", "ok");
          const bannerHtml =
            '<div class="resummarize-banner is-ok">' +
              '<span>已基于 ' + String(appliedCount) + " 条原文完成重新总结，并已保存回滚快照。</span>" +
              '<button class="btn is-sm" type="button" id="resummarizeInlineRevertBtn">撤销重总结</button>' +
            "</div>";
          if (updatedMemory) {
            openDrawer(clip(memoryTitle(updatedMemory), 42), "记忆详情", memoryDetailHtml(updatedMemory));
            bindMemoryActions(memoryId, bannerHtml);
          } else {
            setCardBusy(false);
            if (slot) slot.innerHTML = bannerHtml;
          }
        } else {
          toast("已撤销重总结，记忆已恢复至原版本", "ok");
          const bannerHtml =
            '<div class="resummarize-banner is-ok">' +
              "<span>已撤销重总结，内容与摘要已逐字节恢复。</span>" +
            "</div>";
          if (updatedMemory) {
            openDrawer(clip(memoryTitle(updatedMemory), 42), "记忆详情", memoryDetailHtml(updatedMemory));
            bindMemoryActions(memoryId, bannerHtml);
          } else {
            setCardBusy(false);
            if (slot) slot.innerHTML = bannerHtml;
          }
        }
        if (typeof refresh === "function") refresh();
      } catch (error) {
        setCardBusy(false);
        const msg = (error && error.message) || "操作失败";
        if (slot) {
          slot.innerHTML = '<div class="resummarize-banner is-error"><span>' + esc(msg) + "</span></div>";
        }
        toast(msg, "error");
      }
    };

    if (initialBannerHtml && slot) {
      slot.innerHTML = initialBannerHtml;
      const inlineRevertBtn = $("#resummarizeInlineRevertBtn");
      if (inlineRevertBtn) {
        inlineRevertBtn.addEventListener("click", () => runResummarize("revert"));
      }
    }
    const applyBtn = $("#resummarizeApplyBtn");
    if (applyBtn) applyBtn.addEventListener("click", () => runResummarize("apply"));
    const previewBtn = $("#resummarizePreviewBtn");
    if (previewBtn) previewBtn.addEventListener("click", () => runResummarize("preview"));
    const revertBtn = $("#resummarizeRevertBtn");
    if (revertBtn) revertBtn.addEventListener("click", () => runResummarize("revert"));
  }

  const saveBtn = $("#saveMemoryBtn");
  if (saveBtn) {
    saveBtn.addEventListener("click", async () => {
      const payload = {
        id: memoryId,
        content: $("#editContent").value,
        importance: Number($("#editImportance").value),
        confidence: Number($("#editConfidence").value),
        salience: Number($("#editSalience").value),
        visibility: $("#editVisibility").value,
        lifecycle: $("#editLifecycle").value,
      };
      try {
        await withBusy("正在保存…", async () => {
          await apiPost("/memory/update", payload);
          invalidatePool();
          toast("记忆已更新", "ok");
          closeDrawer();
          refresh();
        });
      } catch (error) {
        toast("保存记忆失败：" + ((error && error.message) || "请稍后重试"), "error");
      }
    });
  }
  const delBtn = $("#deleteMemoryBtn");
  if (delBtn) {
    delBtn.addEventListener("click", async () => {
      const confirmed = await showInlineConfirmation("删除记忆", "确定删除这条记忆？该操作不可撤销。", "删除");
      if (!confirmed) return;
      try {
        await withBusy("正在删除…", async () => {
          await apiPost("/memory/delete", { id: memoryId });
          invalidatePool();
          toast("记忆已删除", "ok");
          closeDrawer();
          refresh();
        });
      } catch (error) {
        toast("删除记忆失败：" + ((error && error.message) || "请稍后重试"), "error");
      }
    });
  }
}

async function openMemory(memoryId) {
  const ticket = openMemoryGuard.next();
  try {
    await withBusy("正在读取记忆…", async () => {
      let response;
      try {
        response = await withRequestSignal(ticket.signal, (_scopedSignal, scopedApiGet) => {
          const apiGet = scopedApiGet;
          const req = (async () => {
            const response = await apiGet("/memory?id=" + encodeURIComponent(memoryId));
            return response;
          })();
          return req;
        });
      } catch (error) {
        if (isAbortError(error) || !openMemoryGuard.isCurrent(ticket)) return;
        throw error;
      }
      if (!openMemoryGuard.isCurrent(ticket)) return;
      // The page API wraps detail responses as { memory: ... }; normalize it
      // here so all detail renderers receive the actual memory object.
      const memory = response && response.memory ? response.memory : response;
      if (!memory || typeof memory !== "object") throw new Error("记忆详情为空");
      currentDrawerMemory = memory;
      openDrawer(clip(memoryTitle(memory), 42), "记忆详情", memoryDetailHtml(memory));
      bindMemoryActions(memoryId);
    });
  } catch (error) {
    if (isAbortError(error) || !openMemoryGuard.isCurrent(ticket)) return;
    toast("读取记忆失败：" + ((error && error.message) || "请稍后重试"), "error");
  }
}

let _microLabConfigured = false;
function getMicroscopeLab() {
  const mod =
    (typeof window !== "undefined" && window.MemoryMicroscopeLab) ||
    (typeof globalThis !== "undefined" && globalThis.MemoryMicroscopeLab) ||
    null;
  if (mod && !_microLabConfigured && typeof mod.configure === "function") {
    _microLabConfigured = true;
    mod.configure({
      $,
      $$,
      esc,
      compact,
      clip,
      int,
      badge,
      card,
      fmtTime,
      fmtMicroMs,
      TYPE_LABEL,
      LIFECYCLE_LABEL,
      VALIDITY_LABEL,
      apiGet,
      apiPost,
      apiTry,
      toast,
      openDrawer,
      openMemory,
      openMemoryGuard,
      withRequestSignal,
      isAbortError,
      invalidateConfigAndPool: () => {
        state.configSchema = null;
        invalidatePool();
      },
    });
  }
  return mod;
}

function openLineageDrawer(memoryId, options) {
  const lab = getMicroscopeLab();
  if (lab && typeof lab.openLineageDrawer === "function") {
    return lab.openLineageDrawer(memoryId, options);
  }
  return openMemory(memoryId);
}

let cinema3DBundlePromise = null;
const CINEMA_3D_BUNDLE_VERSION = "2.7.0-r310";

function buildCinema3DBundleUrl() {
  const relPath = "./assets/cinema-3d.bundle.js";
  const search = currentPageSearch();
  try {
    const params = new URLSearchParams(search);
    params.set("v", CINEMA_3D_BUNDLE_VERSION);
    return relPath + "?" + params.toString();
  } catch (error) {
    return relPath + "?v=" + CINEMA_3D_BUNDLE_VERSION;
  }
}

function ensureCinema3DBundle() {
  if (window.MemoryCinema3D && typeof window.MemoryCinema3D.mountArchiveScene === "function") {
    return Promise.resolve(window.MemoryCinema3D);
  }
  if (cinema3DBundlePromise) return cinema3DBundlePromise;
  cinema3DBundlePromise = new Promise((resolve) => {
    let settled = false;
    let timer = 0;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      if (timer) window.clearTimeout(timer);
      window.removeEventListener("memory-cinema-ready", onReady);
      if (!value) cinema3DBundlePromise = null;
      resolve(value || null);
    };
    const onReady = () => finish(window.MemoryCinema3D || null);
    window.addEventListener("memory-cinema-ready", onReady, { once: true });
    timer = window.setTimeout(() => finish(window.MemoryCinema3D || null), 8000);
    if (typeof document !== "undefined" && document.head) {
      const existing = document.getElementById("mcCinema3DScript");
      if (!existing) {
        const script = document.createElement("script");
        script.id = "mcCinema3DScript";
        script.type = "module";
        script.src = buildCinema3DBundleUrl();
        script.onerror = () => {
          if (script.parentNode) script.parentNode.removeChild(script);
          finish(null);
        };
        document.head.appendChild(script);
      }
    } else {
      finish(window.MemoryCinema3D || null);
    }
  });
  return cinema3DBundlePromise;
}

let assemblyViewerCloseTimer = 0;

async function openAssemblyViewer(memoryId) {
  const viewer = $("#assemblyViewer");
  const canvas = $("#assemblyViewerCanvas");
  if (!viewer || !canvas) return;
  if (assemblyViewerCloseTimer) {
    window.clearTimeout(assemblyViewerCloseTimer);
    assemblyViewerCloseTimer = 0;
  }
  if (viewer.classList) viewer.classList.remove("is-closing");
  const ticket = ++assemblyViewerTicket;
  // 先彻底销毁可能残存的上一轮三维实例，杜绝僵尸 60FPS WebGLRenderer / OrbitControls 泄漏
  state.assemblyViewer?.dispose?.();
  state.assemblyViewer = null;
  if (viewer.hidden) {
    assemblyViewerLastFocus = typeof document !== "undefined" ? document.activeElement : null;
  }
  const title = $("#drawerTitle")?.textContent || "档案结构";
  $("#assemblyViewerTitle").textContent = title;
  $("#assemblyViewerFile").textContent = "FILE " + compact(memoryId) + " / INTERNAL DATABASE";
  viewer.hidden = false;
  viewer.setAttribute("aria-hidden", "false");
  document.body.classList.add("assembly-viewer-open");
  $("#assemblyViewerLoading").hidden = false;
  $("#assemblyViewerRetry").hidden = true;
  const explodeBtn = $("#assemblyExplode");
  const assembleBtn = $("#assemblyAssemble");
  if (explodeBtn) explodeBtn.setAttribute("aria-pressed", "false");
  if (assembleBtn) assembleBtn.setAttribute("aria-pressed", "true");
  const closeBtn = $("#assemblyViewerClose");
  if (closeBtn && typeof closeBtn.focus === "function") {
    try { closeBtn.focus({ preventScroll: true }); } catch (_) { closeBtn.focus(); }
  }
  // 让出一帧确保 #assemblyViewer 实底遮罩先提交到合成器，再执行同步 WebGL 初始化，避免二次打开闪露底层抽屉
  if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
    await new Promise((resolve) => window.requestAnimationFrame(resolve));
    if (ticket !== assemblyViewerTicket || viewer.hidden) return;
  }
  const mount = () => window.MemoryCinema3D?.mountAssemblyViewer(canvas, {
    onState: (value) => { const node = $("#assemblyViewerState"); if (node) node.textContent = value; },
    onError: () => { const node = $("#assemblyViewerRetry"); if (node) node.hidden = false; },
  });
  let mounted;
  if (window.MemoryCinema3D?.mountAssemblyViewer) mounted = await mount();
  else {
    await ensureCinema3DBundle();
    if (ticket !== assemblyViewerTicket || viewer.hidden) return;
    if (!window.MemoryCinema3D?.mountAssemblyViewer) {
      canvas.innerHTML = '<span class="scene-loading">ASSEMBLY VIEWER / UNAVAILABLE</span>';
      $("#assemblyViewerLoading").hidden = false;
      $("#assemblyViewerRetry").hidden = false;
      return;
    }
    mounted = await mount();
  }
  if (ticket !== assemblyViewerTicket || viewer.hidden) {
    mounted?.dispose?.();
    return;
  }
  state.assemblyViewer = mounted;
  if (mounted) {
    $("#assemblyViewerLoading").hidden = true;
  } else {
    $("#assemblyViewerLoading").hidden = false;
    $("#assemblyViewerRetry").hidden = false;
  }
}

function closeAssemblyViewer() {
  assemblyViewerTicket += 1;
  if (assemblyViewerCloseTimer) {
    window.clearTimeout(assemblyViewerCloseTimer);
    assemblyViewerCloseTimer = 0;
  }
  state.assemblyViewer?.dispose?.();
  state.assemblyViewer = null;
  const viewer = $("#assemblyViewer");
  if (viewer) {
    viewer.setAttribute("aria-hidden", "true");
    if (prefersReducedMotion() || viewer.hidden || !viewer.classList) {
      if (viewer.classList) viewer.classList.remove("is-closing");
      viewer.hidden = true;
    } else {
      viewer.classList.add("is-closing");
      assemblyViewerCloseTimer = window.setTimeout(() => {
        assemblyViewerCloseTimer = 0;
        if (viewer.classList.contains("is-closing")) {
          viewer.classList.remove("is-closing");
          viewer.hidden = true;
        }
      }, 170);
    }
  }
  document.body.classList.remove("assembly-viewer-open");
  const prev = assemblyViewerLastFocus;
  assemblyViewerLastFocus = null;
  if (prev && typeof prev.focus === "function" && (typeof document === "undefined" || !document.contains || document.contains(prev))) {
    try { prev.focus({ preventScroll: true }); } catch (_) { prev.focus(); }
  }
}

function applyMode(mode) {
  state.mode = mode === "cinema" ? "cinema" : "standard";
  document.documentElement.dataset.uiMode = state.mode;
  const button = $("#modeToggle");
  const label = $("#modeToggleLabel");
  if (button) button.setAttribute("aria-pressed", state.mode === "cinema" ? "true" : "false");
  if (label) label.textContent = state.mode === "cinema" ? "标准模式" : "终端模式";
  safeStorageSet(MODE_KEY, state.mode);
  if (typeof window !== "undefined" && typeof window.dispatchEvent === "function" && typeof CustomEvent === "function") {
    window.dispatchEvent(new CustomEvent("mc:mode", { detail: state.mode }));
  }
}

/* ============================================================
   视图：总览
   ============================================================ */
function summaryWaitDuration(seconds) {
  const value = Math.max(0, int(seconds));
  if (value === 0) return "无";
  if (value < 60) return "不足 1 分钟";
  if (value >= 86400) return Math.floor(value / 86400) + " 天 " + Math.floor(value % 86400 / 3600) + " 小时";
  if (value >= 3600) return Math.floor(value / 3600) + " 小时 " + Math.floor(value % 3600 / 60) + " 分钟";
  return Math.floor(value / 60) + " 分钟";
}

function summaryWaitTone(key) {
  if (key === "identity" || key === "retry" || key === "paused" || key === "disabled" || key === "daily_budget") return "warn";
  if (key === "call_limit" || key === "circuit_open") return "danger";
  if (key === "running") return "ok";
  return "fact";
}

function summaryRecoveryCard(status) {
  if (!status || typeof status !== "object") {
    return card("记忆整理进度", "只读状态", emptyState("状态暂不可用", "请使用已登录的管理员面板刷新。"), "", "recovery-card");
  }
  const waits = status.waits || {};
  const originals = status.unbatched || {};
  const progress = status.progress || {};
  const labels = status.wait_labels || {};
  const rows = Object.keys(labels).filter((key) => int(waits[key]) > 0).map((key) =>
    '<div class="row"><div class="row-main"><div class="row-title" title="' + esc(labels[key]) + '">' + esc(labels[key]) +
    '</div></div><div class="row-meta">' + badge(fmtInt(waits[key]) + " 批", summaryWaitTone(key)) + "</div></div>"
  ).join("");
  const originalWaits = Object.keys(labels).filter((key) => int((originals.waits || {})[key]) > 0)
    .map((key) => labels[key] + " " + fmtInt(originals.waits[key]) + " 个窗口").join(" · ");
  const blockedWindows = Array.isArray(status.blocked_windows) ? status.blocked_windows : [];
  const blockedAge = int(status.oldest_blocked_seconds);
  const identityBlockedWindows = Math.max(blockedWindows.length, int((originals.waits || {}).identity));
  const reconcilableCount = blockedWindows.filter((item) => item && item.reconcilable).length;
  const scopeLabel = (scope) => (scope === "private" ? "私聊窗口" : scope === "group" ? "群聊窗口" : "历史窗口");
  const blockedCallout = identityBlockedWindows > 0 || blockedAge > 0
    ? '<div class="recovery-blocked-callout" data-recovery-blocked>' +
        '<div class="recovery-blocked-head">' +
          '<div class="recovery-blocked-title">' +
            badge("历史受阻 " + fmtInt(identityBlockedWindows) + " 个窗口", "warn") +
            (blockedAge > 0 ? '<span class="recovery-blocked-age">最久滞留 ' + esc(summaryWaitDuration(blockedAge)) + "</span>" : "") +
          "</div>" +
          '<div class="recovery-blocked-actions">' +
            '<button class="btn is-sm" type="button" data-orphan-action="preview">预览并核对</button>' +
            (reconcilableCount > 0
              ? '<button class="btn is-sm" type="button" data-orphan-action="reconcile">尝试修复可合并窗口 (' + fmtInt(reconcilableCount) + ")</button>"
              : "") +
            '<button class="btn is-sm" type="button" data-orphan-action="archive">归档跳过受阻历史</button>' +
          "</div>" +
        "</div>" +
        '<p class="section-note">这些历史未分批原文因旧版或跨插件来源身份缺失/冲突，不会进入常规排队，也不会影响当前正常聊天的记忆整理。归档跳过仅标记退出积压统计，不删除原始记录。</p>' +
        (blockedWindows.length
          ? '<details class="recovery-blocked-details"><summary>查看受阻窗口摘要（' + fmtInt(blockedWindows.length) + ' 个，已脱敏）</summary><div class="recovery-blocked-list">' +
              blockedWindows.map((item) =>
                '<div class="recovery-blocked-item">' +
                  '<span class="recovery-blocked-scope">' + esc(scopeLabel(item.scope)) + " · " + fmtInt(item.event_count) + " 条</span>" +
                  '<span class="recovery-blocked-reason">' + esc(item.detail_label || labels.identity || "来源身份缺失或冲突") +
                    (item.reconcilable ? " · 可自动修正" : "") + "</span>" +
                  '<span class="recovery-blocked-meta">' + esc(summaryWaitDuration(item.age_seconds)) + "</span>" +
                "</div>"
              ).join("") +
            "</div></details>"
          : "") +
        '<div class="recovery-orphan-preview" data-orphan-preview hidden></div>' +
      "</div>"
    : "";
  const mode = !status.summary_enabled ? "自动总结已关闭"
    : status.admission !== "normal" ? "已暂停常规整理"
    : status.state === "circuit_open" || status.dispatcher_state === "circuit_open" ? "模型接口熔断冷却中（已暂停后台整理）"
    : status.state === "daily_budget_reached" || status.dispatcher_state === "daily_budget_reached" ? "已达每日总结安全上限（次日自动恢复）"
    : !status.recovery_enabled ? "后台恢复已关闭，聊天仍可触发整理"
    : status.dispatcher_state === "degraded" ? "后台恢复已开启（调度器异常）"
    : "后台恢复已开启";
  return card("记忆整理进度", mode,
    '<div class="pill-row">' +
      badge("待处理 " + fmtInt(status.pending_batches) + " 批", "accent") +
      badge("最老等待 " + summaryWaitDuration(status.oldest_wait_seconds), "fact") +
      badge("每会话每小时 " + ((status.limits || {}).calls_per_session_hour === 0 ? "不限" : fmtInt((status.limits || {}).calls_per_session_hour) + " 次")) +
      badge("全局并发 " + fmtInt((status.limits || {}).global_concurrency)) +
    '</div><div class="row-list">' + (rows || emptyState("没有有效待处理批次", "空白历史行不计入积压。")) + '</div>' +
    blockedCallout +
    '<p class="section-note">未分批原文 ' + fmtInt(originals.events) + " 条；下一轮达到条件且身份有效 " +
      fmtInt(originals.eligible_events) + " 条（" + fmtInt(originals.eligible_windows) + " 个窗口）。这些原文尚未计入批次。" +
      (originalWaits ? " 当前：" + esc(originalWaits) + "。" : "") + '</p>' +
    '<p class="section-note">正式会话记忆 ' + fmtInt(progress.adopted_memories) + " 条 · 待审候选 " +
      fmtInt(progress.review_candidates) + " 条 · 已处理批次 " + fmtInt(progress.completed_batches) +
      " 批 · 无新增记忆 " + fmtInt(progress.no_memory_batches) + " 批 · 隔离批次 " +
      fmtInt(progress.quarantined_batches) + ' 批。</p>' +
    '<p class="section-note">可以尝试整理表示队列条件已满足；模型是否可用会在实际整理时检查。查看状态不会发起模型调用或通过候选。</p>',
    "", "recovery-card");
}

function bindSummaryRecoveryCard(node, onReload) {
  if (!node) return;
  const host = $("[data-recovery-blocked]", node);
  if (!host) return;
  const previewBox = $("[data-orphan-preview]", host);
  const scopeLabel = (scope) => (scope === "private" ? "私聊窗口" : scope === "group" ? "群聊窗口" : "历史窗口");
  $$("[data-orphan-action]", host).forEach((button) => {
    button.addEventListener("click", async () => {
      const action = button.dataset.orphanAction;
      if (action === "preview") {
        button.disabled = true;
        try {
          const result = await apiGet("/maintenance/summary_orphans/preview");
          const preview = result && result.preview ? result.preview : result || {};
          const windows = Array.isArray(preview.windows) ? preview.windows : [];
          if (previewBox) {
            previewBox.hidden = false;
            const previewRows = windows.map((item) =>
              '<div class="recovery-blocked-item">' +
                '<span class="recovery-blocked-scope">' + esc(scopeLabel(item.scope)) + " · " + fmtInt(item.event_count) + " 条</span>" +
                '<span class="recovery-blocked-reason">' + esc(item.detail_label || "来源身份缺失或冲突") +
                  (item.reconcilable && item.ready ? " · 可修复" : "") +
                  (!item.ready ? " · 尚未达到归档条件" : "") + "</span>" +
                '<span class="recovery-blocked-meta">' + esc(summaryWaitDuration(item.age_seconds)) + "</span>" +
              "</div>"
            ).join("");
            previewBox.innerHTML = windows.length
              ? '<p class="section-note">干跑核对结果：共 <b>' + fmtInt(preview.total_windows) +
                "</b> 个身份受阻窗口（共 " + fmtInt(preview.total_events) + " 条未分批原文；其中可自动修正 " +
                fmtInt(preview.reconcilable_windows) + " 个，可直接归档跳过 " + fmtInt(preview.archivable_windows) + " 个）。</p>" +
                '<div class="recovery-blocked-list">' + previewRows + "</div>"
              : '<p class="section-note">当前没有发现来源身份受阻的未分批历史窗口。</p>';
          }
          toast("已核对受阻窗口：" + fmtInt(preview.total_windows) + " 个", "ok");
        } catch (error) {
          toast("核对受阻窗口失败：" + (error && error.message ? error.message : String(error)), "error");
        } finally {
          button.disabled = false;
        }
        return;
      }
      if (action === "reconcile" || action === "archive") {
        const isReconcile = action === "reconcile";
        const title = isReconcile ? "修复可合并的身份受阻窗口" : "归档跳过全部身份受阻窗口";
        const detail = isReconcile
          ? "仅对窗口内部已存在唯一有效平台与机器人身份的历史记录补齐冲突标记，修正后将交回常规总结流程；无法判定的窗口保持不动。确定继续？"
          : "将为所有因来源身份缺失或冲突而永久受阻的历史未分批窗口写入归档跳过标记，使其退出积压与滞留统计，但不会删除任何原始聊天记录。确定继续？";
        const confirmed = await showInlineConfirmation(title, detail, isReconcile ? "确认修复" : "确认归档跳过");
        if (!confirmed) return;
        await withBusy(title + "…", async () => {
          try {
            const result = await apiPost("/maintenance/summary_orphans/resolve", { action, all: true });
            const payload = result && result.data ? result.data : result || {};
            toast(
              (isReconcile ? "已修正窗口 " : "已归档跳过窗口 ") +
              fmtInt(payload.resolved_windows) + " 个（" + fmtInt(payload.affected_events) + " 条原文）",
              "ok"
            );
            if (typeof onReload === "function") onReload();
          } catch (error) {
            toast(title + "失败：" + (error && error.message ? error.message : String(error)), "error");
          }
        }, 400);
      }
    });
  });
}

function renderCinemaOverview(data) {
  const stats = data.stats || {};
  const memories = Array.isArray(data.memories) ? data.memories : [];
  const coreRecords = (data.core || []).map((block) => ({
    id: block.id,
    scope: "core",
    memory_type: block.kind || "fact",
    canonical_summary: block.label || "核心记忆",
    content: block.content,
    isCore: true,
  }));
  const buckets = Array.isArray(data.buckets) ? data.buckets : [];
  const records = memories.length ? memories.slice(0, 32).concat(coreRecords.slice(0, 8)) : buckets.slice(0, 24).map((bucket, index) => ({
    id: "bucket-" + index,
    scope: bucket.scope,
    target_id: bucket.target_id,
    canonical_summary: bucket.label || bucket.target_name || bucket.target_id,
    content: bucket.sample_session_id || "此档案窗口暂未提供摘要",
    memory_count: bucket.memory_count,
    updated_at_local: bucket.last_activity_at || bucket.updated_at,
    isBucket: true,
  }));
  const cinemaChannel = (memory) => {
    const scope = compact(memory.scope);
    const type = compact(memory.memory_type);
    const visibility = compact(memory.visibility);
    if (scope === "core") return "core";
    if (scope === "personal" || visibility === "bot_self" || type === "companion_note" || type === "schedule") return "personal";
    if (scope === "profile" || type === "profile" || type === "preference" || type === "user_profile") return "profile";
    if (type === "relationship" || type === "relationship_claim" || type === "relationship_phase_summary") return "relationship";
    return "session";
  };
  const channelLabels = { session: "会话存档", profile: "用户画像", relationship: "关系脉络", core: "核心记忆", personal: "Bot 生活" };
  const recordButtons = records.map((memory, index) => {
    const scope = compact(memory.scope) || "private";
    const channel = cinemaChannel(memory);
    const type = compact(memory.memory_type) || (memory.isBucket ? "archive" : "memory");
    const title = memoryTitle(memory);
    const detail = memory.isBucket
      ? (compact(memory.target_id) || "未命名窗口") + " · " + fmtInt(memory.memory_count) + " 条记录"
      : (TYPE_LABEL[type] || type) + " · " + (SCOPE_META[scope] ? SCOPE_META[scope].label : scope);
    return '<button class="terminal-record" type="button" data-terminal-index="' + index + '" data-memory="' + esc(memory.isBucket || memory.isCore ? "" : memory.id) + '" data-core="' + esc(memory.isCore ? memory.id : "") + '" data-terminal-channel="' + esc(channel) + '" data-terminal-text="' + esc(title + " " + detail) + '">' +
      '<span class="terminal-record-id mono">' + String(index + 1).padStart(3, "0") + '</span><span class="terminal-record-channel">' + esc(channelLabels[channel] || channel) + '</span><strong>' + esc(clip(title, 72)) + '</strong><span class="terminal-record-meta">' + esc(detail) + '</span><i class="terminal-record-signal">●</i></button>';
  }).join("");
  return '<section class="terminal-stage" aria-label="Rhine Lab 记忆终端">' +
    '<div class="terminal-stage-top"><span class="terminal-kicker">RHINE LAB / MEMORY ARCHIVE</span><span class="terminal-session mono">SESSION M-' + String(int(stats.total_memories)).padStart(6, "0") + ' <i></i> AUTHORIZED</span></div>' +
    '<div class="terminal-scene-wrap"><div class="cinema-scene" id="cinemaScene" aria-label="三维档案阵列"><span class="scene-loading">ARCHIVE SCENE / LOADING</span></div><div class="terminal-scanline" aria-hidden="true"></div></div>' +
    '<div class="terminal-callout"><div class="terminal-label">INTERNAL DATABASE <span aria-hidden="true">/</span> <b id="terminalCategory">记忆档案</b></div><button class="terminal-file-title" id="terminalFileTitle" type="button"><span>FILE NUMBER: </span><strong id="terminalFileId">M-001</strong><span>↗</span></button><div class="terminal-rule"><i></i></div><div class="terminal-summary"><strong id="terminalSelectedTitle">等待档案</strong><span id="terminalSelectedMeta">MEMORY CHANNEL</span></div><button class="terminal-access" id="terminalAccess" type="button">ACCESS MEMORY <span>→</span></button></div>' +
    '<div class="terminal-feed-head"><span class="terminal-label">ARCHIVE STREAM / 记录带</span><label><span aria-hidden="true">/</span><input id="terminalSearch" type="search" placeholder="检索记录" autocomplete="off" /></label><b id="terminalResultCount">' + fmtInt(records.length) + ' RECORDS</b></div>' +
    '<div class="terminal-feed" id="terminalFeed">' + (recordButtons || emptyState("暂无记录", "连接后会在这里展开记忆流。")) + '</div>' +
    '<div class="terminal-controls"><div class="terminal-counter"><span>ARCHIVE / SELECT</span><strong><b id="terminalSelectedNumber">01</b><i aria-hidden="true">/</i><b>' + String(Math.max(records.length, 1)).padStart(2, "0") + '</b></strong></div><div class="terminal-arrows"><button type="button" data-terminal-prev aria-label="上一个记忆">↑</button><button type="button" data-terminal-next aria-label="下一个记忆">↓</button></div><div class="terminal-column"><button type="button" data-terminal-column-prev aria-label="上一记忆通道">←</button><span><small>MEMORY CHANNEL</small><b id="terminalChannel">ALL RECORDS</b></span><button type="button" data-terminal-column-next aria-label="下一记忆通道">→</button></div><span class="terminal-hint"><kbd>←</kbd><kbd>→</kbd> 通道 <span aria-hidden="true">/</span> <kbd>↑</kbd><kbd>↓</kbd> 档案 <span aria-hidden="true">/</span> <kbd>ENTER</kbd> 读取</span></div>' +
    '<div class="terminal-marquee"><span>ARCHIVE CHANNEL CONNECTED</span><i>●</i><span>PERSONAL CONTEXT READY</span><i>●</i><span>RECALL ENGINE STANDBY</span><i>●</i><span>ARCHIVE CHANNEL CONNECTED</span></div>' +
    '</section>' + summaryRecoveryCard(data.recovery);
}

defineView("overview", {
  title: "总览",
  navLabel: "总览",
  eyebrow: "Overview",
  hint: "记忆库规模、范围分布与联动状态的整体快照",
  async load(_opts, reqCtx) {
    const reqOpts = reqCtx && reqCtx.signal ? { signal: reqCtx.signal } : undefined;
    const [statsPayload, buckets, core, caps, coord, memories, personal, injectionLogs, botsPayload, recoveryPayload, ctxConfig] = await Promise.all([
      apiGet("/stats", reqOpts),
      apiTry(() => apiGet("/buckets?limit=160", reqOpts), { buckets: [] }),
      apiTry(() => apiGet("/core-memory", reqOpts), { blocks: [] }),
      apiTry(() => apiGet("/capabilities/bot-personal", reqOpts), {}),
      apiTry(() => apiGet("/coordination/status", reqOpts), { status: {} }),
      // 列表接口必须带范围；总览用显式的 scope=all 表示“所有范围”。
      apiTry(() => apiGet("/memories?scope=all&limit=80", reqOpts), { memories: [] }),
      apiTry(() => apiGet("/companion/personal-memory?limit=1", reqOpts), null),
      apiTry(() => apiGet("/logs?limit=12", reqOpts), { items: [] }),
      apiTry(() => apiGet("/bots", reqOpts), { bots: [] }),
      apiTry(() => apiGet("/maintenance/summary_status", reqOpts), null),
      apiTry(() => apiGet("/context/config", reqOpts), null),
    ]);
    const stats = (statsPayload && statsPayload.stats) || {};
    state.stats = stats;
    state.buckets = Array.isArray(buckets.buckets) ? buckets.buckets : [];
    return {
      stats,
      recovery: recoveryPayload && recoveryPayload.status,
      buckets: state.buckets,
      core: core.blocks || [],
      caps,
      personal,
      coord: coord.status || {},
      memories: memories.memories || [],
      injectionLogs: Array.isArray(injectionLogs.items) ? injectionLogs.items : [],
      bots: Array.isArray(botsPayload.bots) ? botsPayload.bots : [],
      ctxConfig: ctxConfig || {},
    };
  },
  render(data) {
    if (state.mode === "cinema") return renderCinemaOverview(data);
    const stats = data.stats || {};
    const byScope = stats.by_scope || {};
    const recovery = data.recovery && typeof data.recovery === "object" ? data.recovery : null;
    const recoveryProgress = recovery && recovery.progress && typeof recovery.progress === "object" ? recovery.progress : null;
    const storageMb = (int(stats.memory_storage_bytes) / 1048576).toFixed(1);
    const privateCount = int(byScope.private);
    const groupCount = int(byScope.group);

    const kpis = [
      kpi("记忆总量", fmtInt(stats.total_memories), storageMb + " MB 存储", "accent", "inspect", "db"),
      kpi("私聊记忆", fmtInt(privateCount), "一对一会话", "private", "inspect", "user", "scope:private"),
      kpi("群聊记忆", fmtInt(groupCount), "群窗口沉淀", "group", "inspect", "users", "scope:group"),
      kpi("用户档案", fmtInt(stats.identities), "已识别身份", "relation", "inspect", "tag", "profile"),
      kpi("核心记忆", fmtInt((data.core || []).length), "强制注入块", "gold", "core", "star"),
      kpi("开放线程", fmtInt(stats.open_threads), "跨窗口续接", "fact", "navigate", "link"),
      kpi("原文已记录", recoveryProgress ? fmtInt(recoveryProgress.raw_events) : "—", "不含空白历史行", "group", "inspect", "library"),
      kpi("正式会话记忆", recoveryProgress ? fmtInt(recoveryProgress.adopted_memories) : "—", "待审候选另列", "fact", "inspect", "chat"),
      kpi("待处理批次", recovery ? fmtInt(recovery.pending_batches) : "—", "等待原因见整理进度", "accent", "queue", "clock"),
      kpi("待修复批次", recoveryProgress ? fmtInt(recoveryProgress.quarantined_batches) : "—", "总结失败被隔离", "gold", "quarantine", "shield"),
      kpi("已处理，无新增记忆", recoveryProgress ? fmtInt(recoveryProgress.no_memory_batches) : "—", "原文保留，不重复总结", "private", "processed", "box"),
    ].join("");

    const peopleEntry =
      '<a class="row" data-people-link href="' + esc(peopleHref()) + '">' +
      icon("heart", "scope-icon") +
      '<div class="row-main"><div class="row-title">她记得的人</div>' +
      '<div class="row-sub">按人查看分量、称呼与她记得的事</div></div>' +
      '<div class="row-meta"><span class="badge">前往 ↗</span></div></a>';

    const entries = peopleEntry + [
      ["navigate", "记忆导航", "按私聊 / 群聊 / 个人等范围进入", "scope"],
      ["inspect", "记忆检视", "逐条查看并修正记忆参数", "db"],
      ["microscope", "记忆显微镜", "模拟一次真实召回", "scope"],
      ["botlife", "Bot 日程与相册", "Bot 自身的生活记录", "camera"],
      ["migrate", "自动备份与维护", "版本快照、每日滚动备份与数据库体检", "shield", "backupManagerCard"],
      ["config", "模块配置", "按模块调整检索与注入策略", "sliders"],
    ]
      .map(
        (item) =>
          '<button class="row" type="button" data-goto="' + item[0] + '"' +
          (item[4] ? ' data-focus-target="' + esc(item[4]) + '"' : "") +
          ">" +
          icon(item[3], "scope-icon") +
          '<div class="row-main"><div class="row-title">' + esc(item[1]) + "</div>" +
          '<div class="row-sub">' + esc(item[2]) + "</div></div>" +
          '<div class="row-meta"><span class="badge">进入 ›</span></div></button>'
      )
      .join("");

    const recent = (data.buckets || [])
      .slice()
      .sort((a, b) => String(b.last_activity_at || b.updated_at || "").localeCompare(String(a.last_activity_at || a.updated_at || "")))
      .slice(0, 8)
      .map((bucket) => {
        const scope = compact(bucket.scope);
        const meta = SCOPE_META[scope] || { label: scope || "未分类", tone: "" };
        return (
          '<button class="row" type="button" data-goto="inspect" data-scope="' + esc(scope) + '" data-target="' + esc(compact(bucket.target_id)) + '">' +
          '<div class="row-main"><div class="row-title">' + esc(compact(bucket.label) || compact(bucket.target_name) || compact(bucket.target_id) || "未命名窗口") + "</div>" +
          '<div class="row-sub">' + esc(compact(bucket.sample_session_id) || compact(bucket.target_id) || "-") + "</div></div>" +
          '<div class="row-meta">' + badge(meta.label, meta.tone) + badge(fmtInt(bucket.memory_count) + " 条") + "</div></button>"
        );
      })
      .join("");

    const bridges = [];
    const coordStatus = data.coord || {};
    const personalStatus = companionStatus(data.caps, data.personal);
    const bridgeHealth = compact(coordStatus.bridge && coordStatus.bridge.health) || "unknown";
    /* 联动要分三态，别把「没装」画成「坏了」：没装是与用户无关的中性灰点，
       装了但桥接降级才是需要去看的黄点，全红留给真出错。 */
    bridges.push([
      !personalStatus.installed ? "is-off" : bridgeHealth === "ready" ? "is-ok" : bridgeHealth === "degraded" ? "is-warn" : "is-bad",
      "陪伴插件联动",
      !personalStatus.installed
        ? "未安装陪伴插件"
        : bridgeHealth === "ready" ? "已连接" : bridgeReasonText(coordStatus.bridge && coordStatus.bridge.reason_code) || "未连接",
    ]);
    bridges.push([
      !personalStatus.installed ? "is-off" : personalStatus.available ? "is-ok" : "is-warn",
      "Bot 个人记忆",
      !personalStatus.installed
        ? "装上陪伴插件后可用"
        : personalStatus.available
          ? (personalStatus.dailyPlanEnabled ? "日程已启用" : "日程未启用") +
            " · " +
            (personalStatus.detailEnabled
              ? "细化已启用"
              : personalStatus.roleStateManaged
                ? "V2 角色状态接管"
                : "细化未启用")
          : personalStatus.reason || "不可用",
    ]);
    const injectionLogCount = Number(stats.injection_logs) || 0;
    bridges.push([
      injectionLogCount > 0 ? "is-ok" : "is-off",
      "外部写入接口",
      injectionLogCount > 0 ? injectionLogCount + " 条注入日志" : "暂无注入日志",
    ]);
    const linkageNote = personalStatus.installed
      ? ""
      : '<p class="section-note">未检测到 astrbot_plugin_private_companion。<b>记忆功能不受影响</b>，'
        + '装上陪伴插件后这里会显示它的日程、相册与表达权威归属。'
        + '<button class="btn is-sm" type="button" data-goto="companion" style="margin-left:8px">查看联动页</button></p>';

    const injectionLogs = Array.isArray(data.injectionLogs) ? data.injectionLogs : [];
    const injectionRows = injectionLogs
      .slice(0, 12)
      .map((item) => {
        const selected = Array.isArray(item.selected_memories) ? item.selected_memories : [];
        const blocked = Array.isArray(item.blocked_reasons) ? item.blocked_reasons : [];
        const retrieval = item.retrieval_info && typeof item.retrieval_info === "object" ? item.retrieval_info : {};
        const slotCounts = retrieval.slot_counts && typeof retrieval.slot_counts === "object" ? retrieval.slot_counts : {};
        const slotLimits = retrieval.slot_limits && typeof retrieval.slot_limits === "object" ? retrieval.slot_limits : {};
        const slotSummary = Object.keys(slotCounts)
          .map((slot) => slot + " " + Number(slotCounts[slot] || 0) + "/" +
            (slotLimits[slot] == null ? "-" : Number(slotLimits[slot] || 0)))
          .join(" · ");
        const capped = Array.isArray(retrieval.capped_slots) ? retrieval.capped_slots : [];
        const cappedCandidates = blocked
          .filter((entry) => String(entry.reason || "").startsWith("slot_capped:"))
          .map((entry) => String(entry.id || "") + (entry.score == null ? "" : " (" + entry.score + ")"))
          .filter(Boolean)
          .slice(0, 3);
        const query = compact(item.query) || "无检索词";
        const scopeTag = (memory) => {
          const key = compact(memory.scope);
          if (key === "group") return "群聊·";
          if (key === "private") return "私聊·";
          if (key === "profile") return "档案·";
          if (key === "personal") return "Bot·";
          return "";
        };
        const selectedText = selected.length
          ? selected
              .slice(0, 2)
              .map((memory) => {
                const logSession = compact(item.session_id);
                const memorySession = compact(memory.session_id);
                const cross = logSession && memorySession && logSession !== memorySession ? "↔跨窗口 " : "";
                return cross + scopeTag(memory) + memoryTitle(memory);
              })
              .join("；")
          : blocked.length
            ? "未注入记忆 · 过滤 " + blocked.length + " 项"
            : "未注入记忆";
        const detailText = [
          selectedText,
          slotSummary ? "槽位 " + slotSummary : "",
          capped.length ? "受限 " + capped.join(", ") : "",
          cappedCandidates.length ? "限流候选 " + cappedCandidates.join(", ") : "",
        ].filter(Boolean).join(" · ");
        return (
          '<div class="row" style="cursor:default;align-items:flex-start">' +
            '<div class="row-main" style="min-width:0">' +
              '<div class="row-title" title="' + esc(query) + '">' + esc(clip(query, 72)) + "</div>" +
              '<div class="row-sub">' + esc(fmtTime(item.created_at)) + " · " +
                esc(selected.length + " 条记忆 · " + int(item.injection_chars) + " 字") + "</div>" +
              '<div class="section-note" style="margin-top:5px;white-space:normal">' + esc(clip(detailText, 280)) + "</div>" +
            "</div>" +
            '<div class="row-meta">' +
              badge(selected.length ? "已注入" : "未注入", selected.length ? "ok" : "warn") +
              (blocked.length ? badge("过滤 " + blocked.length, "") : "") +
            "</div>" +
          "</div>"
        );
      })
      .join("");
    const fallbackOwners = (stats && stats.by_owner_bot) || {};
    const botOwners = Array.isArray(data.bots) && data.bots.length
      ? data.bots
      : Object.keys(fallbackOwners).map((key) => ({
          id: key === "<empty>" ? "" : key,
          name: "",
          count: int(fallbackOwners[key]),
        }));
    const personaName = compact(data.persona);
    const botTotal = botOwners.reduce((sum, item) => sum + int(item.count), 0) || 1;
    const botRows = botOwners
      .map((item) => {
        const count = int(item.count);
        const botId = compact(item.id);
        const ownerKey = botId || "__empty__";
        const title = compact(item.name) || personaName || (botId ? "Bot " + botId : "未标记归属");
        const sub = botId && compact(item.name) ? botId : "";
        return (
          '<button class="row is-clickable" type="button" data-goto="inspect" data-owner-bot="' + esc(ownerKey) + '">' +
            '<div class="row-main" style="min-width:0">' +
              '<div class="row-title">' + esc(title) + (sub ? ' <span class="bot-id">' + esc(sub) + "</span>" : "") + "</div>" +
              '<div class="bot-bar"><span style="width:' + Math.max(3, Math.round((count / botTotal) * 100)) + '%"></span></div>' +
            "</div>" +
            '<div class="row-meta">' + badge(fmtInt(count) + " 条", "fact") + "</div>" +
          "</button>"
        );
      })
      .join("");
    const botCard = botOwners.length
      ? card("Bot 记忆分布", "共 " + botOwners.length + " 个归属 · 点名字看这个 Bot 的记忆", '<div class="row-list">' + botRows + "</div>", '<button class="btn is-sm is-ghost" type="button" data-goto="inspect" data-filter="all">全部记忆</button>')
      : card("Bot 记忆分布", "还没有归属数据", emptyState("暂无归属", "记忆写入后会按 Bot 归属统计。"));

    const drainInfo = (stats && stats.summary_drain) || {};
    const drainLabel =
      drainInfo.state === "running" ? "正在消化积压"
      : drainInfo.state === "degraded" ? "上一轮出错"
      : drainInfo.state === "scheduled" ? "等待下一轮"
      : "未启动";
    const drainCard = card(
      "自动消化",
      "后台定时扫未总结的原文",
      '<div class="row-list">' +
        '<div class="row"><div class="row-main"><div class="row-title">' + esc(drainLabel) + "</div>" +
          '<div class="row-sub">' + esc(compact(drainInfo.last_result) || "还没有跑过") + "</div></div>" +
          '<div class="row-meta">' + esc(compact(drainInfo.last_completed_at) || "—") + "</div></div>" +
        (compact(drainInfo.last_error)
          ? '<div class="row"><div class="row-main"><div class="row-title">最近错误</div><div class="row-sub">' + esc(drainInfo.last_error) + "</div></div></div>"
          : "") +
      "</div>",
      '<button class="btn is-sm is-ghost" type="button" data-goto="queue">看排队中</button>'
    );

    const injectionCard = card(
      "最近注入",
      injectionLogs.length ? "最近 12 轮主链注入记录" : "暂无可展示的注入记录",
      injectionRows || emptyState("暂无注入记录", "开启记忆注入并产生请求后，这里会显示最近轮次。"),
      '<button class="btn is-sm is-ghost" type="button" data-refresh-injection>刷新</button>'
    );

    const ctxCfg = data.ctxConfig && typeof data.ctxConfig === "object" ? data.ctxConfig : {};
    const retrievalCfg = ctxCfg.retrieval && typeof ctxCfg.retrieval === "object" ? ctxCfg.retrieval : {};
    const summaryCfg =
      (ctxCfg.memory_summary && typeof ctxCfg.memory_summary === "object" && ctxCfg.memory_summary) ||
      (ctxCfg.summary && typeof ctxCfg.summary === "object" && ctxCfg.summary) ||
      {};
    const quarantinedCount = recoveryProgress ? int(recoveryProgress.quarantined_batches) : 0;
    const summaryConfigured = Boolean(
      compact(summaryCfg.provider_id) ||
      compact(summaryCfg.summary_provider_id) ||
      compact(summaryCfg.private_provider_id) ||
      compact(summaryCfg.group_provider_id) ||
      (recoveryProgress && int(recoveryProgress.adopted_memories) > 0) ||
      drainInfo.state === "scheduled" ||
      drainInfo.state === "running"
    );
    const step1State = quarantinedCount > 0 ? "warn" : summaryConfigured ? "ok" : "warn";
    const step1Desc = quarantinedCount > 0
      ? "有 " + quarantinedCount + " 个隔离批次待处理"
      : summaryConfigured
        ? "总结链路已就绪"
        : "建议指定摘要模型（避免影响主对话）";

    const embEnabled = Boolean(retrievalCfg.embedding_enabled);
    const embProviderId = compact(retrievalCfg.embedding_provider_id);
    const step2State = !embEnabled ? "neutral" : embProviderId ? "ok" : "warn";
    const step2Desc = !embEnabled
      ? "当前为关键词检索（可按需开启向量）"
      : embProviderId
        ? "语义向量检索已就绪"
        : "已开启向量检索，建议指定 Embedding 模型";

    const step3State = !personalStatus.installed ? "neutral" : bridgeHealth === "ready" ? "ok" : "warn";
    const step3Desc = !personalStatus.installed
      ? "未安装陪伴插件（记忆独立可用）"
      : bridgeHealth === "ready"
        ? "陪伴小屋桥接已联通"
        : bridgeReasonText(coordStatus.bridge && coordStatus.bridge.reason_code) || "桥接降级，建议检查";

    const allReady = step1State === "ok" && (step2State === "ok" || step2State === "neutral") && (step3State === "ok" || step3State === "neutral");
    const readinessStepsHtml = [
      {
        num: "①",
        title: "总结模型",
        state: step1State,
        desc: step1Desc,
        goto: quarantinedCount > 0 ? "quarantine" : "config",
        module: quarantinedCount > 0 ? "" : "memory_summary",
        action: quarantinedCount > 0 ? "去处理" : "配置摘要",
      },
      {
        num: "②",
        title: "向量检索",
        state: step2State,
        desc: step2Desc,
        goto: "config",
        module: "retrieval",
        action: "查看设置",
      },
      {
        num: "③",
        title: "陪伴联动",
        state: step3State,
        desc: step3Desc,
        goto: "companion",
        module: "",
        action: "查看联动",
      },
    ]
      .map(
        (step) =>
          '<button class="mc-readiness-step is-' + step.state + '" type="button" data-goto="' + esc(step.goto) + '"' +
          (step.module ? ' data-config-module="' + esc(step.module) + '"' : "") + ">" +
          '<span class="mc-readiness-dot" aria-hidden="true"></span>' +
          '<span class="mc-readiness-copy"><b>' + step.num + " " + esc(step.title) + "</b><small>" + esc(step.desc) + "</small></span>" +
          '<span class="mc-readiness-act">' + esc(step.action) + " ›</span></button>"
      )
      .join("");

    const glossaryItems = [
      ["MMR", "最大边际相关性：召回时自动剔除高度重复的相似记忆，把有限额度留给新信息。"],
      ["float16", "半精度向量存储：相比 float32 节省约 75% 空间，低内存机器推荐开启。"],
      ["隔离区", "总结模型连续失败或解析异常时，系统会先冻结该批原文放入隔离区，防止反复报错丢原文。"],
      ["人物分量", "0–100 刻骨值：决定角色对某人的重视程度与召回加权。"],
      ["ACL", "跨窗口读写权限规则：控制私聊与群聊之间能否互相看到记忆。"],
      ["核心记忆", "始终优先注入的常驻记忆块，用于保存关键边界、偏好与稳定事实。"],
      ["LivingMemory", "旧版记忆插件数据库：可在「维护与迁移」中一键预览、导入与核验。"],
    ];
    const glossaryHtml =
      '<div class="mc-glossary-row" aria-label="常用术语小贴士">' +
      '<span class="mc-glossary-label">术语速查</span>' +
      glossaryItems
        .map(
          (g) =>
            '<span class="mc-tip-wrap"><button class="mc-tip-btn" type="button" title="' +
            esc(g[1]) +
            '" aria-label="' +
            esc(g[0] + "：" + g[1]) +
            '">' +
            esc(g[0]) +
            ' <i aria-hidden="true">?</i></button><span class="mc-tip-pop" role="tooltip">' +
            esc(g[1]) +
            "</span></span>"
        )
        .join("") +
      "</div>";

    const isDismissed = Boolean(state.readinessBarDismissed);
    const readinessBar =
      '<section class="mc-readiness-bar' +
        (allReady ? " is-collapsed" : "") +
        (isDismissed ? " is-dismissed" : "") +
        '" id="mcReadinessBar" aria-label="3 步就绪自检"' +
        (isDismissed ? ' hidden aria-hidden="true"' : "") +
      ">" +
        '<div class="mc-readiness-head">' +
          '<div class="mc-readiness-title">' +
            '<span class="mc-readiness-pill is-' + (allReady ? "ok" : "warn") + '">' +
              (allReady ? "记忆系统已就绪 ✓" : "3 步就绪自检") +
            "</span>" +
            '<span class="mc-readiness-sub">' +
              (allReady ? "核心链路运行正常，可随时展开复核或启动导览" : "按序完成以下检查，快速排查常见配置遗漏") +
            "</span>" +
          "</div>" +
          '<div class="mc-readiness-tools">' +
            '<button class="btn is-sm is-ghost" id="mcStartTourBtn" type="button">30 秒界面导览</button>' +
            '<button class="btn is-sm is-ghost" id="mcReadinessToggle" type="button" aria-expanded="' + (allReady ? "false" : "true") + '">' +
              (allReady ? "展开详情" : "收起") +
            "</button>" +
            '<button class="btn is-sm is-ghost mc-readiness-dismiss" id="mcReadinessDismissBtn" type="button" aria-label="隐藏就绪状态条" title="隐藏此条（可在设置 → 外观或 Ctrl+K 中随时恢复）">隐藏 <span aria-hidden="true">×</span></button>' +
          "</div>" +
        "</div>" +
        '<div class="mc-readiness-body">' +
          '<div class="mc-readiness-steps">' + readinessStepsHtml + "</div>" +
          glossaryHtml +
        "</div>" +
      "</section>";

    return (
      '<div class="grid" style="gap:16px">' +
      readinessBar +
      '<div class="kpi-row">' + kpis + "</div>" +
      '<div class="grid split-2">' +
        card("功能入口", "七个常用工作区", '<div class="row-list">' + entries + "</div>") +
        '<div style="display:grid;gap:16px">' +
          card("最近活跃范围", (data.buckets || []).length + " 个窗口", '<div class="row-list">' + (recent || emptyState("暂无范围", "还没有可展示的记忆窗口。")) + "</div>") +
          card(
            "联动状态",
            "陪伴插件与外部接口",
            '<div class="row-list" style="gap:6px">' +
              bridges.map((item) => renderLinkItem(item[0], item[1], item[2])).join("") +
              "</div>" + linkageNote
          ) +
        "</div>" +
      "</div>" +
      botCard +
      drainCard +
      summaryRecoveryCard(recovery) +
      '<div class="grid g4">' +
        kpi("稳定记忆", fmtInt(stats.stable_memories), "lifecycle=stable_memory", "fact", "inspect", "heart") +
        kpi("时间线事件", fmtInt(stats.timeline_events), "结构化事件流", "group", "navigate", "clock") +
        kpi("关系边", fmtInt(stats.relationships), "实体间关系", "relation", "navigate", "link") +
        kpi("ACL 规则", fmtInt(stats.acl_rules), "跨窗口读写授权", "gold", "acl", "shield") +
      "</div>" +
      injectionCard +
      "</div>"
    );
  },
  mount(node) {
    $("[data-refresh-injection]", node)?.addEventListener("click", () => refresh());
    bindSummaryRecoveryCard(node, () => refresh());
    const readinessBar = $("#mcReadinessBar", node);
    const readinessToggle = $("#mcReadinessToggle", node);
    if (readinessBar && readinessToggle) {
      readinessToggle.addEventListener("click", () => {
        const collapsed = readinessBar.classList.toggle("is-collapsed");
        readinessToggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
        readinessToggle.textContent = collapsed ? "展开详情" : "收起";
      });
    }
    const readinessDismiss = $("#mcReadinessDismissBtn", node);
    if (readinessBar && readinessDismiss) {
      readinessDismiss.addEventListener("click", () => {
        const finishDismiss = () => {
          Promise.resolve(applyReadinessBarDismissed(true, { persist: true }))
            .then(() => {
              toast("已隐藏状态条，可在「设置 → 外观」或 Ctrl+K 中随时恢复", "ok");
            })
            .catch(() => {
              toast("已隐藏状态条（仅本地生效，同步偏好到服务端失败）", "warn");
            });
        };
        if (prefersReducedMotion()) {
          finishDismiss();
        } else {
          readinessBar.classList.add("is-dismissing");
          window.setTimeout(finishDismiss, 180);
        }
      });
    }
    const tourBtn = $("#mcStartTourBtn", node);
    if (tourBtn) {
      tourBtn.addEventListener("click", () => {
        void launchOverviewTour();
      });
    }
    applyPendingOverviewFocus(node);
    let overviewDisposed = false;
    state.archiveScene?.dispose?.();
    state.archiveScene = null;
    const sceneRoot = $("#cinemaScene", node);
    if (sceneRoot) {
      const mountScene = async (cinema3D) => {
        if (!cinema3D || typeof cinema3D.mountArchiveScene !== "function") {
          if (!overviewDisposed && sceneRoot.isConnected) {
            sceneRoot.innerHTML = '<span class="scene-loading">ARCHIVE SCENE / UNAVAILABLE</span>';
          }
          return;
        }
        delete sceneRoot.dataset.waitingForScene;
        const handle = await cinema3D.mountArchiveScene(sceneRoot);
        if (overviewDisposed || !sceneRoot.isConnected) {
          handle?.dispose?.();
          return;
        }
        state.archiveScene?.dispose?.();
        state.archiveScene = handle || null;
      };
      if (window.MemoryCinema3D) {
        void mountScene(window.MemoryCinema3D);
      } else {
        sceneRoot.dataset.waitingForScene = "true";
        ensureCinema3DBundle().then((cinema3D) => {
          if (overviewDisposed || !sceneRoot.isConnected) return;
          void mountScene(cinema3D);
        });
      }
    }
    const records = $$(".terminal-record", node);
    const search = $("#terminalSearch", node);
    const resultCount = $("#terminalResultCount", node);
    const channels = ["all", "session", "profile", "relationship", "core", "personal"];
    let selectedIndex = 0;
    let channelIndex = 0;
    const select = (index, focus = false) => {
      if (!records.length) return;
      selectedIndex = (index + records.length) % records.length;
      const record = records[selectedIndex];
      records.forEach((item) => item.classList.toggle("is-selected", item === record));
      if (sceneRoot) sceneRoot.dataset.selectedIndex = String(selectedIndex);
      const title = $("#terminalSelectedTitle", node);
      const meta = $("#terminalSelectedMeta", node);
      const id = $("#terminalFileId", node);
      const number = $("#terminalSelectedNumber", node);
      const category = $("#terminalCategory", node);
      const channel = $("#terminalChannel", node);
      if (title) title.textContent = $("strong", record)?.textContent || "等待档案";
      if (meta) meta.textContent = $(".terminal-record-meta", record)?.textContent || "MEMORY CHANNEL";
      if (id) id.textContent = "M-" + String(selectedIndex + 1).padStart(3, "0");
      if (number) number.textContent = String(selectedIndex + 1).padStart(2, "0");
      if (category) category.textContent = $(".terminal-record-channel", record)?.textContent || "记忆档案";
      if (channel) channel.textContent = $(".terminal-record-channel", record)?.textContent || "ALL RECORDS";
      if (focus) record.focus({ preventScroll: true });
    };
    const applySearch = () => {
      const query = compact(search?.value).toLowerCase();
      let visible = 0;
      records.forEach((record) => {
        const shown = !query || compact(record.dataset.terminalText).toLowerCase().includes(query);
        record.hidden = !shown;
        if (shown) visible += 1;
      });
      if (resultCount) resultCount.textContent = visible + " RECORDS";
    };
    const terminalSearchIme = createAppImeState();
    search?.addEventListener("compositionstart", () => markAppImeStart(terminalSearchIme));
    search?.addEventListener("compositionend", () => {
      markAppImeEnd(terminalSearchIme);
      applySearch();
    });
    search?.addEventListener("input", (event) => {
      if (isImeComposing(event, terminalSearchIme)) return;
      applySearch();
    });
    records.forEach((record, index) => record.addEventListener("click", () => {
      select(index);
      if (record.dataset.memory) openMemory(record.dataset.memory);
      else if (record.dataset.core) go("core");
      else go("inspect");
    }));
    $("#terminalFileTitle", node)?.addEventListener("click", () => records[selectedIndex]?.click());
    $("#terminalAccess", node)?.addEventListener("click", () => records[selectedIndex]?.click());
    $("[data-terminal-prev]", node)?.addEventListener("click", () => select(selectedIndex - 1, true));
    $("[data-terminal-next]", node)?.addEventListener("click", () => select(selectedIndex + 1, true));
    $("[data-terminal-column-prev]", node)?.addEventListener("click", () => {
      channelIndex = (channelIndex + channels.length - 1) % channels.length;
      const target = channels[channelIndex];
      const index = target === "all" ? 0 : records.findIndex((record) => record.dataset.terminalChannel === target);
      if (index >= 0) select(index, true);
    });
    $("[data-terminal-column-next]", node)?.addEventListener("click", () => {
      channelIndex = (channelIndex + 1) % channels.length;
      const target = channels[channelIndex];
      const index = target === "all" ? 0 : records.findIndex((record) => record.dataset.terminalChannel === target);
      if (index >= 0) select(index, true);
    });
    applySearch();
    select(0);
    return () => {
      overviewDisposed = true;
      state.archiveScene?.dispose?.();
      state.archiveScene = null;
    };
  },
});

/* ============================================================
   视图：记忆导航
   ============================================================ */
async function loadPool(reqOptions) {
  if (state.pool) return state.pool;
  const result = await apiGet("/memories?scope=all&limit=200", reqOptions);
  state.pool = Array.isArray(result.memories) ? result.memories : [];
  return state.pool;
}

function invalidatePool() {
  state.pool = null;
}

defineView("navigate", {
  title: "记忆导航",
  navLabel: "记忆导航",
  eyebrow: "Library · Navigate",
  hint: "按记忆归属进入：私聊、群聊、用户档案、Bot 个人、核心记忆与外部接口",
  async load(_opts, reqCtx) {
    const reqOpts = reqCtx && reqCtx.signal ? { signal: reqCtx.signal } : undefined;
    await withBusy("正在读取记忆分布…", async () => {});
    const [statsPayload, core, pool, buckets] = await Promise.all([
      apiGet("/stats", reqOpts),
      apiTry(() => apiGet("/core-memory", reqOpts), { blocks: [] }),
      apiTry(() => loadPool(reqOpts), []),
      apiTry(() => apiGet("/buckets?limit=160", reqOpts), { buckets: [] }),
    ]);
    const statsData = (statsPayload && statsPayload.stats) || {};
    const byScope = statsData.by_scope || {};
    const personalCount = pool.filter((m) => compact(m.visibility) === "bot_self").length;
    const externalCount = pool.filter((m) => {
      const source = compact(m.source_plugin);
      return source && source !== "self" && source !== "astrbot_plugin_memory_companion";
    }).length;
    const externalCapped = externalCount >= pool.length && pool.length >= 800;
    const personalCapped = personalCount >= pool.length && pool.length >= 800;
    return {
      counts: {
        private: int(byScope.private),
        group: int(byScope.group),
        profile: int(statsData.identities),
        personal: int(personalCount),
        core: int((core.blocks || []).length),
        external: int(externalCount),
      },
      capped: { personal: personalCapped, external: externalCapped },
      poolSize: pool.length,
      buckets: Array.isArray(buckets.buckets) ? buckets.buckets : [],
      pool,
    };
  },
  render(data) {
    const counts = data.counts || {};
    const max = Math.max(1, ...Object.values(counts).map((v) => int(v)));

    const scopes = [
      { key: "private", meta: SCOPE_META.private, jump: "inspect", filter: "scope:private", exact: true },
      { key: "group", meta: SCOPE_META.group, jump: "inspect", filter: "scope:group", exact: true },
      { key: "profile", meta: SCOPE_META.profile, jump: "inspect", filter: "profile", exact: true },
      { key: "personal", meta: SCOPE_META.personal, jump: "botlife", filter: "", exact: false },
      { key: "core", meta: SCOPE_META.core, jump: "core", filter: "", exact: true },
      { key: "external", meta: SCOPE_META.external, jump: "external", filter: "", exact: false },
    ];

    const cards = scopes
      .map((item) => {
        const count = int(counts[item.key]);
        const capped = Boolean(data.capped && data.capped[item.key]);
        const note = item.exact ? "精确统计" : capped ? "≥ " + fmtInt(count) + "（抽样下限）" : "基于 " + fmtInt(data.poolSize) + " 条抽样";
        return (
          '<button class="scope-card" type="button" data-tone="' + item.meta.tone + '" data-goto="' + item.jump + '" data-filter="' + esc(item.filter) + '">' +
          '<div class="scope-top">' + icon(item.meta.icon, "scope-icon") +
          '<span class="scope-count">' + fmtInt(count) + " 条</span></div>" +
          '<div class="scope-body"><div class="scope-name">' + esc(item.meta.label) + "</div>" +
          '<div class="scope-desc">' + esc(item.meta.desc) + "</div></div>" +
          '<div class="scope-bar"><i style="width:' + ((count / max) * 100).toFixed(1) + '%"></i></div>' +
          '<div class="scope-foot"><span>' + esc(note) + "</span>" +
          "<span>进入 ›</span></div></button>"
        );
      })
      .join("");

    const recent = (data.buckets || [])
      .slice()
      .sort((a, b) => int(b.memory_count) - int(a.memory_count))
      .slice(0, 10)
      .map((bucket) => {
        const scope = compact(bucket.scope);
        const meta = SCOPE_META[scope] || { label: scope || "未分类", tone: "" };
        return (
          '<button class="row" type="button" data-goto="inspect" data-scope="' + esc(scope) + '" data-target="' + esc(compact(bucket.target_id)) + '">' +
          '<div class="row-main"><div class="row-title">' + esc(compact(bucket.label) || compact(bucket.target_name) || compact(bucket.target_id) || "未命名窗口") + "</div>" +
          '<div class="row-sub">' + esc(compact(bucket.target_kind) || "window") + " · " + esc(compact(bucket.sample_session_id) || "-") + "</div></div>" +
          '<div class="row-meta">' + badge(meta.label, meta.tone) + badge(fmtInt(bucket.memory_count) + " 条") + "</div></button>"
        );
      })
      .join("");

    const typeBreakdown = {};
    (data.pool || []).forEach((memory) => {
      const key = compact(memory.memory_type) || "unknown";
      typeBreakdown[key] = (typeBreakdown[key] || 0) + 1;
    });
    const typeRows = Object.entries(typeBreakdown)
      .sort((a, b) => b[1] - a[1])
      .slice(0, 8)
      .map((entry) => meter(TYPE_LABEL[entry[0]] || entry[0], fmtInt(entry[1]), Math.max(1, data.pool.length)))
      .join("");

    const visBreakdown = {};
    (data.pool || []).forEach((memory) => {
      const key = compact(memory.visibility) || "unknown";
      visBreakdown[key] = (visBreakdown[key] || 0) + 1;
    });
    const visRows = Object.entries(visBreakdown)
      .sort((a, b) => b[1] - a[1])
      .map((entry) => meter(VISIBILITY_LABEL[entry[0]] || entry[0], fmtInt(entry[1]), Math.max(1, data.pool.length)))
      .join("");

    return (
      '<div class="grid" style="gap:16px">' +
      '<div class="section-label"><h2>记忆归属</h2><span class="section-note">点击任一范围进入对应检视视图</span></div>' +
      '<div class="grid g3">' + cards + "</div>" +
      '<div class="grid split-2">' +
        card("最近活跃范围", (data.buckets || []).length + " 个窗口 · 按记忆量排序", '<div class="row-list">' + (recent || emptyState("暂无范围", "还没有可展示的记忆窗口。")) + "</div>") +
        '<div style="display:grid;gap:16px">' +
          card("记忆类型构成", "基于最近 " + fmtInt(data.poolSize) + " 条抽样", '<div style="display:grid;gap:9px">' + (typeRows || "—") + "</div>") +
          card("可见性构成", "决定谁能读到这条记忆", '<div style="display:grid;gap:9px">' + (visRows || "—") + "</div>") +
        "</div>" +
      "</div>" +
      "</div>"
    );
  },
});

/* ============================================================
   视图：记忆检视
   ============================================================ */
const INSPECT_PAGE_SIZE = 60;
const PROFILE_SCOPE_TYPES = new Set([
  "profile", "user_profile", "user_habit",
  "preference", "user_preference",
  "relationship", "relationship_claim", "relationship_phase_summary",
]);

function buildInspectParams(filters, offset, limit, cursor) {
  const f = filters || {};
  const pageLimit = Math.max(1, int(limit) || INSPECT_PAGE_SIZE);
  const pageOffset = Math.max(0, int(offset));
  const cursorToken = compact(cursor);
  const params = cursorToken
    ? ["limit=" + pageLimit, "cursor=" + encodeURIComponent(cursorToken)]
    : ["limit=" + pageLimit, "offset=" + pageOffset];
  if (f.scope) params.push("scope=" + encodeURIComponent(f.scope));
  if (f.visibility) params.push("visibility=" + encodeURIComponent(f.visibility));
  if (f.lifecycle) params.push("lifecycle=" + encodeURIComponent(f.lifecycle));
  if (f.memoryType) params.push("memory_type=" + encodeURIComponent(f.memoryType));
  if (f.q) params.push("q=" + encodeURIComponent(f.q));
  if (f.ownerBot) params.push("owner_bot=" + encodeURIComponent(f.ownerBot));
  if (f.sourcePlugin) params.push("source_plugin=" + encodeURIComponent(f.sourcePlugin));
  if (f.target) {
    if (f.scope === "group") params.push("group_id=" + encodeURIComponent(f.target));
    else params.push("entity_id=" + encodeURIComponent(f.target));
  }
  // 没有指定范围时用显式 scope=all，而不是让后端默认放开全量。
  if (!f.scope && !f.target) params.push("scope=all");
  return params.join("&");
}

function filterInspectMemories(list, filters) {
  const items = Array.isArray(list) ? list : [];
  if (filters && filters.scope === "profile") {
    return items.filter((m) => PROFILE_SCOPE_TYPES.has(compact(m.memory_type)));
  }
  return items;
}

function inspectSelectableRow(memory, index) {
  const mid = compact(memory.id);
  const checked = state.inspectSelected.has(mid);
  return (
    '<div class="inspect-row-wrap' + (checked ? " is-selected" : "") + '" data-row-wrap="' + esc(mid) + '">' +
      '<label class="inspect-check-label" title="勾选以进行批量操作">' +
        '<input type="checkbox" class="inspect-check" data-select-memory="' + esc(mid) + '" data-select-index="' + index + '"' + (checked ? " checked" : "") + ' aria-label="勾选此条记忆" />' +
      "</label>" +
      memoryRow(memory, index) +
      '<div class="inspect-row-tools">' +
        '<button class="btn is-xs is-ghost inspect-lineage-btn" type="button" data-lineage-memory="' + esc(mid) + '" title="查看原始对话 → 提炼事件 → 融合摘要的完整血缘链" aria-label="查看记忆血缘"><span class="inspect-lineage-icon" aria-hidden="true">⊶</span><span class="inspect-lineage-label">血缘</span></button>' +
        '<button class="btn is-xs is-ghost inspect-atlas-jump-btn" type="button" data-locate-atlas-memory="' + esc(mid) + '" title="切换到记忆星图并飞向此星点" aria-label="在星图中定位"><span class="inspect-atlas-jump-icon" aria-hidden="true">✦</span><span class="inspect-atlas-jump-label">在星图中定位</span></button>' +
      "</div>" +
    "</div>"
  );
}

defineView("inspect", {
  title: "记忆检视",
  navLabel: "记忆检视",
  eyebrow: "Library · Inspect",
  hint: "按范围、类型、可见性和生命周期筛选，逐条核对 46 项记忆参数",
  primaryFocusSelector: "#inspectBulkStrip, #inspectList .empty, #inspectList, .card",
  async load(options, reqCtx) {
    const opts = options || {};
    const reqOpts = reqCtx && reqCtx.signal ? { signal: reqCtx.signal } : undefined;
    if (opts.scope) state.filters.scope = opts.scope;
    if (opts.target) state.filters.target = opts.target;
    const filters = Object.assign({}, state.filters);
    const [botsPayload, result] = await Promise.all([
      apiTry(() => apiGet("/bots", reqOpts), { bots: [], persona: "" }),
      apiGet("/memories?" + buildInspectParams(filters, 0, INSPECT_PAGE_SIZE), reqOpts),
    ]);
    const rawList = Array.isArray(result.memories) ? result.memories : [];
    const memories = filterInspectMemories(rawList, filters);
    const visibleIds = new Set(memories.map((m) => compact(m.id)));
    for (const id of state.inspectSelected) {
      if (!visibleIds.has(id)) state.inspectSelected.delete(id);
    }
    state.inspectLastIndex = -1;
    const hasMore = typeof result.has_more === "boolean"
      ? result.has_more
      : rawList.length >= INSPECT_PAGE_SIZE;
    const nextOffset =
      result.next_offset != null && Number.isFinite(Number(result.next_offset))
        ? Math.max(0, Number(result.next_offset))
        : rawList.length;
    const nextCursor = typeof result.next_cursor === "string" ? result.next_cursor : "";
    return {
      memories,
      filters,
      hasMore,
      nextOffset,
      nextCursor,
      bots: Array.isArray(botsPayload.bots) ? botsPayload.bots : [],
      persona: botsPayload.persona || "",
    };
  },
  render(data) {
    const filters = data.filters || {};
    const memories = data.memories || [];

    const scopePills = ["", "private", "group", "profile", "external"]
      .map((key) => {
        const label = key === "" ? "全部" : key === "external" ? "外部接口" : (SCOPE_META[key] ? SCOPE_META[key].label : key);
        return '<button class="pill' + ((filters.scope || "") === key ? " is-active" : "") + '" type="button" data-filter-key="scope" data-filter-value="' + esc(key) + '">' + esc(label) + "</button>";
      })
      .join("");

    const typePills = ["", "profile", "preference", "relationship", "fact", "event", "state", "promise", "schedule", "thought"]
      .map((key) => {
        const label = key === "" ? "全部类型" : TYPE_LABEL[key] || key;
        return '<button class="pill' + ((filters.memoryType || "") === key ? " is-active" : "") + '" type="button" data-filter-key="memoryType" data-filter-value="' + esc(key) + '">' + esc(label) + "</button>";
      })
      .join("");

    const visPills = ["", "public", "private", "group_shared", "bot_self", "restricted"]
      .map((key) => {
        const label = key === "" ? "全部可见性" : VISIBILITY_LABEL[key] || key;
        return '<button class="pill' + ((filters.visibility || "") === key ? " is-active" : "") + '" type="button" data-filter-key="visibility" data-filter-value="' + esc(key) + '">' + esc(label) + "</button>";
      })
      .join("");

    const lifePills = ["", "active", "stable", "fading", "archived", "expired"]
      .map((key) => {
        const label = key === "" ? "全部生命周期" : LIFECYCLE_LABEL[key] || key;
        return '<button class="pill' + ((filters.lifecycle || "") === key ? " is-active" : "") + '" type="button" data-filter-key="lifecycle" data-filter-value="' + esc(key) + '">' + esc(label) + "</button>";
      })
      .join("");

    const botPills = (data.bots || []).length
      ? '<div class="pill-row">' +
        '<button class="pill' + (!filters.ownerBot ? " is-active" : "") + '" type="button" data-filter-key="ownerBot" data-filter-value="">全部 Bot</button>' +
        (data.bots || []).map((bot) => {
          const key = compact(bot.id) || "__empty__";
          const name = compact(bot.name) || compact(data.persona) || (compact(bot.id) ? "Bot " + bot.id : "未标记归属");
          return '<button class="pill' + (filters.ownerBot === key ? " is-active" : "") + '" type="button" data-filter-key="ownerBot" data-filter-value="' + esc(key) + '">' + esc(name) + " · " + fmtInt(bot.count) + "</button>";
        }).join("") +
        "</div>"
      : "";

    const activeChips = [];
    if (filters.q) activeChips.push("关键词：" + filters.q);
    if (filters.target) activeChips.push("目标：" + filters.target);
    if (filters.ownerBot) activeChips.push("Bot：" + (filters.ownerBot === "__empty__" ? "未标记归属" : filters.ownerBot));
    const countLabel = (data.hasMore ? "已加载 " : "共 ") + fmtInt(memories.length) + " 条" + (data.hasMore ? "+" : "") + (activeChips.length ? " · " + activeChips.join(" · ") : "");

    const selectedCount = state.inspectSelected.size;
    const allSelected = memories.length > 0 && selectedCount === memories.length;
    const rows = memories.length
      ? memories
          .map(inspectSelectableRow)
          .join("")
      : emptyState("没有匹配的记忆", "试着放宽筛选条件，或清空关键词后重新加载。");

    const bulkStrip = memories.length
      ? '<div class="inspect-bulk-strip" id="inspectBulkStrip">' +
          '<label class="inspect-select-all">' +
            '<input type="checkbox" class="inspect-check" id="inspectSelectAll"' + (allSelected ? " checked" : "") + ' />' +
            "<span>全选当前页</span>" +
          "</label>" +
          '<span class="inspect-bulk-stat" id="inspectBulkStat">已选 <b>' + fmtInt(selectedCount) + "</b> / " + fmtInt(memories.length) + " 条</span>" +
          '<button class="btn is-sm is-ghost" type="button" id="inspectClearSelectBtn"' + (selectedCount ? "" : " hidden") + ">清空勾选</button>" +
          '<span class="inspect-bulk-tip">勾选记忆可在底部批量归档、调重要度、导出或删除<span class="inspect-shift-hint">（支持 Shift 连选）</span></span>' +
        "</div>"
      : "";

    const batchBar =
      '<div class="batch-bar' + (selectedCount ? " is-open" : "") + '" id="inspectBatchBar" role="region" aria-label="记忆批量操作工具栏">' +
        '<div class="batch-bar-main">' +
          '<span class="batch-bar-summary">已选 <b id="batchSelectedCount">' + fmtInt(selectedCount) + "</b> 条</span>" +
          '<button class="btn is-sm is-ghost" type="button" data-batch-action="clear">取消</button>' +
          '<div class="batch-bar-actions">' +
            '<button class="btn is-sm" type="button" data-batch-action="archive">批量归档</button>' +
            '<button class="btn is-sm" type="button" data-batch-action="toggle-tune">调整重要度 / 层级</button>' +
            '<button class="btn is-sm" type="button" data-batch-action="export-json">导出 JSON</button>' +
            '<button class="btn is-sm" type="button" data-batch-action="export-md">导出 Markdown</button>' +
            '<button class="btn is-sm is-danger" type="button" data-batch-action="delete">批量删除</button>' +
          "</div>" +
        "</div>" +
        '<div class="batch-tune-panel" id="batchTunePanel" hidden>' +
          '<div class="batch-tune-group">' +
            '<span class="batch-tune-label">重要度：</span>' +
            '<button class="pill" type="button" data-batch-imp-preset="0.95">0.95 核心</button>' +
            '<button class="pill" type="button" data-batch-imp-preset="0.80">0.80 重要</button>' +
            '<button class="pill" type="button" data-batch-imp-preset="0.55">0.55 常规</button>' +
            '<button class="pill" type="button" data-batch-imp-preset="0.25">0.25 次要</button>' +
            '<input id="batchImpInput" class="batch-tune-input" type="number" min="0" max="1" step="0.05" placeholder="不修改" aria-label="目标重要度（0到1）" />' +
          "</div>" +
          '<div class="batch-tune-group">' +
            '<span class="batch-tune-label">生命周期层级：</span>' +
            '<select id="batchLifecycleSelect" class="batch-tune-select" aria-label="目标生命周期">' +
              '<option value="">保持不变</option>' +
              '<option value="stable_memory">稳定记忆（stable_memory）</option>' +
              '<option value="active">活跃（active）</option>' +
              '<option value="recent">近期（recent）</option>' +
              '<option value="archived">已归档（archived）</option>' +
            "</select>" +
          "</div>" +
          '<button class="btn is-sm is-primary" type="button" data-batch-action="apply-tune">应用批量调整</button>' +
        "</div>" +
      "</div>";

    const secondaryFilterCount = [filters.memoryType, filters.visibility, filters.lifecycle].filter(Boolean).length;
    const hasSecondaryFilter = secondaryFilterCount > 0;

    return (
      '<div class="grid" style="gap:14px">' +
      '<section class="card is-tight inspect-filter-card">' +
        (botPills ? '<div class="inspect-filter-row" style="margin-bottom:10px">' + botPills + "</div>" : "") +
        '<div class="inspect-filter-row inspect-filter-primary">' +
          '<div class="pill-row">' + scopePills + "</div>" +
          '<button class="btn is-sm is-ghost inspect-more-filters-btn' + (hasSecondaryFilter ? " is-active" : "") + '" type="button" id="inspectMoreFiltersBtn" aria-expanded="' + (hasSecondaryFilter ? "true" : "false") + '" aria-controls="inspectSecondaryFilters">更多筛选' + (secondaryFilterCount ? " (" + secondaryFilterCount + ")" : "") + "</button>" +
        "</div>" +
        '<div class="inspect-filter-secondary' + (hasSecondaryFilter ? " is-expanded" : "") + '" id="inspectSecondaryFilters">' +
          '<div class="inspect-filter-row">' +
            '<div class="pill-row">' + typePills + "</div>" +
          "</div>" +
          '<div class="inspect-filter-row">' +
            '<div class="pill-row">' + visPills + "</div>" +
            '<div class="pill-row">' + lifePills + "</div>" +
          "</div>" +
        "</div>" +
        '<div class="inspect-search-bar">' +
          '<input id="inspectQuery" class="inspect-query-input" type="search" placeholder="按内容或证据过滤" value="' + esc(filters.q || "") + '" />' +
          '<button class="btn is-sm" type="button" id="applyQueryBtn">应用</button>' +
          '<button class="btn is-sm is-ghost" type="button" id="clearFiltersBtn">清空筛选</button>' +
          '<span id="inspectCount" class="inspect-count">' + esc(countLabel) + "</span>" +
        "</div>" +
      "</section>" +
      bulkStrip +
      '<div class="row-list' + (selectedCount ? " inspect-list-has-bar" : "") + '" id="inspectList">' + rows + "</div>" +
      batchBar +
      '<div id="inspectAutoScroll"></div>' +
      "</div>"
    );
  },
  mount(node, data) {
    const initial = data || {};
    const filters = Object.assign({}, initial.filters || state.filters);
    const activeChips = [];
    if (filters.q) activeChips.push("关键词：" + filters.q);
    if (filters.target) activeChips.push("目标：" + filters.target);
    if (filters.ownerBot) activeChips.push("Bot：" + (filters.ownerBot === "__empty__" ? "未标记归属" : filters.ownerBot));
    if (filters.sourcePlugin) activeChips.push("来源插件：" + filters.sourcePlugin);
    const chipSuffix = activeChips.length ? " · " + activeChips.join(" · ") : "";
    const topGlobalSearch = $("#globalSearch");
    if (topGlobalSearch && typeof filters.q === "string" && topGlobalSearch.value !== filters.q) {
      topGlobalSearch.value = filters.q;
    }

    const listEl = $("#inspectList", node);
    const countEl = $("#inspectCount", node);
    const asHost = $("#inspectAutoScroll", node);

    const seenIds = new Set();
    let loadedCount = 0;
    for (const item of (Array.isArray(initial.memories) ? initial.memories : [])) {
      const id = compact(item && item.id);
      if (id) seenIds.add(id);
      loadedCount += 1;
    }
    let nextOffset = Number.isFinite(Number(initial.nextOffset)) ? Number(initial.nextOffset) : loadedCount;
    let nextCursor = typeof initial.nextCursor === "string" ? initial.nextCursor : "";
    let hasMore = Boolean(initial.hasMore);
    let loadingMore = false;
    let loadError = "";
    let disposed = false;
    const inspectPageGuard = typeof createLatestRequestGuard === "function"
      ? createLatestRequestGuard()
      : { next: () => ({ seq: 1, signal: undefined }), isCurrent: () => true, abort: () => {} };

    const updateCount = () => {
      if (!countEl) return;
      countEl.textContent = (hasMore ? "已加载 " : "共 ") + fmtInt(loadedCount) + " 条" + (hasMore ? "+" : "") + chipSuffix;
    };

    const memories = (data && data.memories) || [];
    const visibleIds = memories.map((m) => compact(m.id)).filter(Boolean);

    // 将底部浮动批量操作栏挂载到 document.body，彻底规避任何祖先 transform 形成 containing block 导致 fixed 失效
    removeFloatingBatchBar();
    const batchBarEl = $("#inspectBatchBar", node);
    if (batchBarEl && typeof document !== "undefined" && document.body && typeof document.body.appendChild === "function") {
      document.body.appendChild(batchBarEl);
    }
    const barScope = batchBarEl || node;

    const syncCheckboxEl = (box) => {
      if (!box || !box.dataset) return;
      const mid = compact(box.dataset.selectMemory);
      const on = state.inspectSelected.has(mid);
      if (box.checked !== on) box.checked = on;
      const wrap = typeof box.closest === "function" ? box.closest("[data-row-wrap]") : null;
      if (wrap && wrap.classList) wrap.classList.toggle("is-selected", on);
    };

    const syncBatchHeader = () => {
      const count = state.inspectSelected.size;
      const total = visibleIds.length;
      const selectAll = $("#inspectSelectAll", node);
      if (selectAll) {
        selectAll.checked = total > 0 && count === total;
        selectAll.indeterminate = count > 0 && count < total;
      }
      const stat = $("#inspectBulkStat", node);
      if (stat) stat.innerHTML = "已选 <b>" + fmtInt(count) + "</b> / " + fmtInt(total) + " 条";
      const clearSelectBtn = $("#inspectClearSelectBtn", node);
      if (clearSelectBtn) clearSelectBtn.hidden = count === 0;
      const bar = batchBarEl || $("#inspectBatchBar", node);
      const countNode = $("#batchSelectedCount", barScope);
      if (countNode) countNode.textContent = fmtInt(count);
      if (bar) bar.classList.toggle("is-open", count > 0);
      const listElRef = $("#inspectList", node);
      if (listElRef) listElRef.classList.toggle("inspect-list-has-bar", count > 0);
      if (count === 0) {
        const tune = $("#batchTunePanel", barScope);
        if (tune) tune.hidden = true;
      }
    };

    const syncBatchCheckboxes = (scopeOrBoxes) => {
      if (scopeOrBoxes === false) return;
      if (Array.isArray(scopeOrBoxes)) {
        scopeOrBoxes.forEach(syncCheckboxEl);
        return;
      }
      const rootScope = scopeOrBoxes && typeof scopeOrBoxes.querySelectorAll === "function" ? scopeOrBoxes : node;
      $$("[data-select-memory]", rootScope).forEach(syncCheckboxEl);
    };

    const syncBatchUi = (incrementalScope) => {
      syncBatchHeader();
      if (incrementalScope === false) return;
      syncBatchCheckboxes(incrementalScope);
    };

    const moreFiltersBtn = $("#inspectMoreFiltersBtn", node);
    const secondaryFilters = $("#inspectSecondaryFilters", node);
    if (moreFiltersBtn && secondaryFilters) {
      moreFiltersBtn.addEventListener("click", () => {
        const expanded = secondaryFilters.classList.toggle("is-expanded");
        moreFiltersBtn.setAttribute("aria-expanded", expanded ? "true" : "false");
        moreFiltersBtn.classList.toggle("is-active", expanded || Boolean(filters.memoryType || filters.visibility || filters.lifecycle));
      });
    }

    const reloadInspectInPlace = () => {
      if (listEl && listEl.classList) listEl.classList.add("is-loading");
      Promise.resolve(go("inspect", { inPlace: true, preserveScroll: false })).finally(() => {
        if (listEl && listEl.isConnected && listEl.classList) listEl.classList.remove("is-loading");
      });
    };

    $$("[data-filter-key]", node).forEach((button) => {
      button.addEventListener("click", () => {
        const key = button.dataset.filterKey;
        const value = button.dataset.filterValue;
        state.filters[key] = value;
        if (key === "scope") state.filters.target = "";
        reloadInspectInPlace();
      });
    });
    const applyBtn = $("#applyQueryBtn", node);
    if (applyBtn) {
      applyBtn.addEventListener("click", () => {
        state.filters.q = $("#inspectQuery", node).value.trim();
        reloadInspectInPlace();
      });
      const inspectInput = $("#inspectQuery", node);
      if (inspectInput) {
        const inspectIme = createAppImeState();
        inspectInput.addEventListener("compositionstart", () => markAppImeStart(inspectIme));
        inspectInput.addEventListener("compositionend", () => markAppImeEnd(inspectIme));
        inspectInput.addEventListener("keydown", (event) => {
          if (isImeComposing(event, inspectIme)) return;
          if (event.key === "Enter") applyBtn.click();
        });
      }
    }
    const clearBtn = $("#clearFiltersBtn", node);
    if (clearBtn) {
      clearBtn.addEventListener("click", () => {
        state.filters = { scope: "", q: "", visibility: "", lifecycle: "", memoryType: "", target: "", ownerBot: "", sourcePlugin: "" };
        const topGlobalSearch = $("#globalSearch");
        if (topGlobalSearch) topGlobalSearch.value = "";
        reloadInspectInPlace();
      });
    }
    if (listEl) {
      listEl.addEventListener("click", (event) => {
        const lineageBtn = event && event.target && typeof event.target.closest === "function"
          ? event.target.closest("[data-lineage-memory]")
          : null;
        if (lineageBtn && lineageBtn.dataset && lineageBtn.dataset.lineageMemory) {
          event.stopPropagation();
          if (typeof openLineageDrawer === "function") {
            openLineageDrawer(lineageBtn.dataset.lineageMemory, { resetStack: true });
          }
          return;
        }
        const jumpBtn = event && event.target && typeof event.target.closest === "function"
          ? event.target.closest("[data-locate-atlas-memory]")
          : null;
        if (jumpBtn && jumpBtn.dataset && jumpBtn.dataset.locateAtlasMemory) {
          event.stopPropagation();
          go("atlas", { tab: "vector", dim: "3d", focusMemory: jumpBtn.dataset.locateAtlasMemory });
          return;
        }
        const row = event && event.target && typeof event.target.closest === "function"
          ? event.target.closest("[data-memory]")
          : null;
        if (row && row.dataset && row.dataset.memory) openMemory(row.dataset.memory);
      });
    }

    const loadNextPage = async () => {
      if (disposed || loadingMore || !hasMore) return;
      const reqOffset = nextOffset;
      const reqCursor = nextCursor;
      const ticket = inspectPageGuard.next();
      loadingMore = true;
      loadError = "";
      try {
        const result = await apiGet(
          "/memories?" + buildInspectParams(filters, reqOffset, INSPECT_PAGE_SIZE, reqCursor),
          { signal: ticket.signal }
        );
        if (disposed || !inspectPageGuard.isCurrent(ticket)) return;
        const rawList = Array.isArray(result.memories) ? result.memories : [];
        const filtered = filterInspectMemories(rawList, filters);
        const fresh = [];
        for (const item of filtered) {
          const id = compact(item && item.id);
          if (id && seenIds.has(id)) continue;
          if (id) seenIds.add(id);
          fresh.push(item);
        }
        if (fresh.length && listEl) {
          const startIndex = loadedCount;
          const html = fresh.map((memory, idx) => inspectSelectableRow(memory, startIndex + idx)).join("");
          let addedBoxes = null;
          if (
            typeof document !== "undefined"
            && typeof document.createElement === "function"
            && typeof listEl.appendChild === "function"
          ) {
            const tpl = document.createElement("template");
            if (tpl && tpl.content && typeof tpl.content.querySelectorAll === "function") {
              tpl.innerHTML = html;
              addedBoxes = Array.from(tpl.content.querySelectorAll("[data-select-memory]"));
              listEl.appendChild(tpl.content);
            } else {
              const tmp = document.createElement("div");
              tmp.innerHTML = html;
              addedBoxes = typeof tmp.querySelectorAll === "function"
                ? Array.from(tmp.querySelectorAll("[data-select-memory]"))
                : [];
              while (tmp.firstChild) listEl.appendChild(tmp.firstChild);
            }
          } else if (typeof listEl.insertAdjacentHTML === "function") {
            const prevLen = listEl.children ? listEl.children.length : 0;
            listEl.insertAdjacentHTML("beforeend", html);
            if (listEl.children) {
              addedBoxes = [];
              for (let i = prevLen; i < listEl.children.length; i += 1) {
                const child = listEl.children[i];
                if (child && typeof child.querySelectorAll === "function") {
                  addedBoxes.push(...child.querySelectorAll("[data-select-memory]"));
                }
              }
            }
          } else {
            listEl.innerHTML += html;
          }
          loadedCount += fresh.length;
          visibleIds.push(...fresh.map((item) => compact(item.id)).filter(Boolean));
          syncBatchUi(addedBoxes || false);
        }
        const apiHasMore = typeof result.has_more === "boolean"
          ? result.has_more
          : rawList.length >= INSPECT_PAGE_SIZE;
        nextOffset =
          result.next_offset != null && Number.isFinite(Number(result.next_offset))
            ? Math.max(reqOffset + rawList.length, Number(result.next_offset))
            : reqOffset + rawList.length;
        nextCursor = typeof result.next_cursor === "string" ? result.next_cursor : "";
        hasMore = apiHasMore && rawList.length > 0;
        updateCount();
      } catch (err) {
        if (disposed || isAbortError(err) || !inspectPageGuard.isCurrent(ticket)) return;
        loadError = err && err.message ? err.message : String(err || "请求失败");
        toast("加载更多记忆失败：" + loadError, "error");
        throw err;
      } finally {
        loadingMore = false;
      }
    };

    let autoCtrl = null;
    if (asHost && typeof window !== "undefined" && window.MemoryAutoScroll && typeof window.MemoryAutoScroll.mount === "function") {
      autoCtrl = window.MemoryAutoScroll.mount({
        host: asHost,
        scrollRoot: () => $("#content"),
        itemLabel: "条",
        getCursor: () => nextOffset,
        hasMore: () => hasMore,
        isLoading: () => loadingMore,
        hasError: () => Boolean(loadError),
        getErrorMessage: () => loadError,
        getCount: () => loadedCount,
        getTotal: () => null,
        onLoadMore: loadNextPage,
      });
    }

    registerViewCleanup(() => {
      disposed = true;
      inspectPageGuard.abort();
      if (autoCtrl && typeof autoCtrl.destroy === "function") autoCtrl.destroy();
    });

    const selectAllBox = $("#inspectSelectAll", node);
    if (selectAllBox) {
      selectAllBox.addEventListener("change", () => {
        if (selectAllBox.checked) {
          visibleIds.forEach((id) => state.inspectSelected.add(id));
        } else {
          state.inspectSelected.clear();
        }
        state.inspectLastIndex = -1;
        syncBatchUi();
      });
    }
    const clearSelectBtn = $("#inspectClearSelectBtn", node);
    if (clearSelectBtn) {
      clearSelectBtn.addEventListener("click", () => {
        state.inspectSelected.clear();
        state.inspectLastIndex = -1;
        syncBatchUi();
      });
    }

    if (listEl) listEl.addEventListener("click", (event) => {
      const box = event.target && typeof event.target.closest === "function"
        ? event.target.closest("[data-select-memory]")
        : null;
      if (!box) return;
      event.stopPropagation();
      const mid = compact(box.dataset.selectMemory);
      const idx = Number(box.dataset.selectIndex);
      const want = Boolean(box.checked);
      const isRangeToggle = Boolean(event.shiftKey && state.inspectLastIndex >= 0 && Number.isInteger(idx));
      if (isRangeToggle) {
        const lo = Math.min(state.inspectLastIndex, idx);
        const hi = Math.max(state.inspectLastIndex, idx);
        for (let i = lo; i <= hi; i += 1) {
          const rangeId = visibleIds[i];
          if (!rangeId) continue;
          if (want) state.inspectSelected.add(rangeId);
          else state.inspectSelected.delete(rangeId);
        }
      } else if (mid) {
        if (want) state.inspectSelected.add(mid);
        else state.inspectSelected.delete(mid);
      }
      if (Number.isInteger(idx)) state.inspectLastIndex = idx;
      if (isRangeToggle) {
        syncBatchUi();
      } else {
        syncCheckboxEl(box);
        syncBatchUi(false);
      }
    });

    $$("[data-batch-imp-preset]", barScope).forEach((pill) => {
      pill.addEventListener("click", () => {
        const input = $("#batchImpInput", barScope);
        if (input) input.value = pill.dataset.batchImpPreset || "";
      });
    });

    let batchBusy = false;
    $$("[data-batch-action]", barScope).forEach((btn) => {
      btn.addEventListener("click", async () => {
        const action = compact(btn.dataset.batchAction);
        const ids = Array.from(state.inspectSelected);
        if (action === "clear") {
          state.inspectSelected.clear();
          syncBatchUi();
          return;
        }
        if (action === "toggle-tune") {
          const tune = $("#batchTunePanel", barScope);
          if (tune) tune.hidden = !tune.hidden;
          return;
        }
        if (!ids.length) {
          toast("请先勾选至少一条记忆", "warn");
          return;
        }
        if (batchBusy) return;
        batchBusy = true;
        try {
          if (action === "archive") {
            try {
              await withBusy("正在批量归档…", async () => {
                const res = await apiPost("/memories/batch", { action: "archive", ids });
                toast("已归档 " + fmtInt(res.succeeded) + " 条记忆" + (res.failed ? "（" + fmtInt(res.failed) + " 条未找到）" : ""), "ok");
                state.inspectSelected.clear();
                invalidatePool();
                await go("inspect");
              });
            } catch (error) {
              toast("批量归档失败：" + ((error && error.message) || "请稍后重试"), "error");
            }
            return;
          }
          if (action === "apply-tune") {
            const rawImp = compact($("#batchImpInput", barScope)?.value);
            const lifecycle = compact($("#batchLifecycleSelect", barScope)?.value);
            const body = { action: "set_importance", ids };
            if (rawImp !== "") {
              const val = Number(rawImp);
              if (!Number.isFinite(val) || val < 0 || val > 1) {
                toast("重要度需在 0.00 到 1.00 之间", "error");
                return;
              }
              body.importance = val;
            }
            if (lifecycle) body.lifecycle = lifecycle;
            if (body.importance === undefined && !body.lifecycle) {
              toast("请填写目标重要度或选择目标生命周期", "warn");
              return;
            }
            try {
              await withBusy("正在批量调整…", async () => {
                const res = await apiPost("/memories/batch", { ...body });
                toast("已调整 " + fmtInt(res.succeeded) + " 条记忆" + (res.failed ? "（" + fmtInt(res.failed) + " 条未找到）" : ""), "ok");
                state.inspectSelected.clear();
                invalidatePool();
                await go("inspect");
              });
            } catch (error) {
              toast("批量调整失败：" + ((error && error.message) || "请稍后重试"), "error");
            }
            return;
          }
          if (action === "export-json" || action === "export-md") {
            const fmt = action === "export-md" ? "markdown" : "json";
            try {
              await withBusy("正在导出勾选记忆…", async () => {
                const res = await apiPost("/memories/batch", { action: "export", ids, format: fmt });
                const downloaded = downloadTextFile(res.filename || ("memories." + (fmt === "markdown" ? "md" : "json")), res.content || "", res.mime);
                toast(
                  downloaded
                    ? "已导出 " + fmtInt(res.count) + " 条记忆（" + (fmt === "markdown" ? "Markdown" : "JSON") + "）"
                    : "导出内容已复制到剪贴板（" + fmtInt(res.count) + " 条）",
                  "ok"
                );
              });
            } catch (error) {
              toast("导出勾选记忆失败：" + ((error && error.message) || "请稍后重试"), "error");
            }
            return;
          }
          if (action === "delete") {
            const confirmed = await showInlineConfirmation(
              "确认批量删除 " + fmtInt(ids.length) + " 条记忆？",
              "此操作将永久删除当前勾选的 " + fmtInt(ids.length) + " 条长期记忆及其索引记录，不可撤销。建议先点击「导出 JSON」留档。",
              "确认永久删除",
              true
            );
            if (!confirmed) return;
            try {
              await withBusy("正在批量删除…", async () => {
                const res = await apiPost("/memories/batch", {
                  action: "delete",
                  ids,
                  confirm_delete: true,
                  confirm_count: ids.length,
                });
                toast(
                  "已删除 " + fmtInt(res.succeeded) + " 条记忆" + (res.failed ? "（" + fmtInt(res.failed) + " 条未找到）" : ""),
                  "ok"
                );
                state.inspectSelected.clear();
                invalidatePool();
                await go("inspect");
              });
            } catch (error) {
              toast("批量删除失败：" + ((error && error.message) || "请稍后重试"), "error");
            }
          }
        } finally {
          batchBusy = false;
        }
      });
    });


    if (state.pendingViewFocus && state.pendingViewFocus.viewId === "inspect") {
      const target = compact(state.pendingViewFocus.target);
      state.pendingViewFocus = null;
      const settleInspectHit = (el) => {
        if (!el) return;
        if (typeof scrollSearchTargetSettled === "function") {
          scrollSearchTargetSettled(el, { block: "center", highlight: true, scope: node });
          return;
        }
        const run = () => {
          if (el.isConnected === false) return;
          if (typeof el.scrollIntoView === "function") {
            try {
              el.scrollIntoView({ behavior: prefersReducedMotion() ? "auto" : "smooth", block: "center" });
            } catch (error) { /* 忽略 */ }
          }
          if (el.classList) {
            el.classList.remove("is-search-hit");
            void el.offsetWidth;
            el.classList.add("is-search-hit");
            if (typeof window !== "undefined" && window && typeof window.setTimeout === "function") {
              window.setTimeout(() => el.classList.remove("is-search-hit"), 2200);
            }
          }
        };
        if (typeof requestAnimationFrame === "function") requestAnimationFrame(() => requestAnimationFrame(run));
        else run();
      };
      if (target === "batch") {
        const strip = $("#inspectBulkStrip", node);
        if (strip) {
          settleInspectHit(strip);
        } else {
          const emptyTarget = $("#inspectList .empty", node) || $("#inspectList", node) || $(".card", node);
          settleInspectHit(emptyTarget);
          if (typeof toast === "function") {
            toast("暂无可批量操作的记忆，先勾选或筛选出记忆后再批量处理", "info");
          }
        }
      } else {
        const targetEl =
          typeof resolveSearchFocusTarget === "function"
            ? resolveSearchFocusTarget(target, node, {
                fallbackSelectors: ["#inspectBulkStrip", "#inspectList .empty", "#inspectList", ".card"],
              })
            : (target ? $("#" + target.replace(/[^a-zA-Z0-9_-]/g, "\\$&"), node) : null) ||
              $("#inspectBulkStrip", node) ||
              $("#inspectList .empty", node) ||
              $("#inspectList", node) ||
              $(".card", node);
        settleInspectHit(targetEl);
      }
    }
    syncBatchUi();
  },
});

/* ============================================================
   视图：提示词模板管理（总结与提取）
   ============================================================ */
function validatePromptDraftClient(text, template) {
  const raw = String(text || "").replace(/\r\n?/g, "\n").trim();
  const maxChars = int(template.max_chars) || 8000;
  const allowed = Array.isArray(template.allowed_placeholders) ? template.allowed_placeholders : [];
  if (!raw) return { ok: false, error: "提示词内容不能为空；如需还原请点击「恢复默认」。", warnings: [] };
  if (raw.length > maxChars) {
    return { ok: false, error: "内容超出上限（" + fmtInt(raw.length) + " / " + fmtInt(maxChars) + " 字）。", warnings: [] };
  }
  if (allowed.length) {
    const allowedNames = new Set(allowed.map((ph) => String(ph).replace(/^\{|\}$/g, "")));
    let idx = 0;
    while (idx < raw.length) {
      const ch = raw[idx];
      if (ch === "{") {
        if (raw[idx + 1] === "{") { idx += 2; continue; }
        const end = raw.indexOf("}", idx + 1);
        if (end < 0) return { ok: false, error: "大括号语法不平衡：存在未闭合的 {（字面大括号请写为 {{ 与 }}）。", warnings: [] };
        const inner = raw.slice(idx + 1, end).trim();
        if (!/^[a-zA-Z_][a-zA-Z0-9_]*$/.test(inner)) {
          return { ok: false, error: "包含非法占位符：{" + inner + "}（字面大括号请写为 {{ 与 }}）。", warnings: [] };
        }
        if (!allowedNames.has(inner)) {
          return {
            ok: false,
            error: "未支持的占位符 {" + inner + "}；当前模板仅支持 " + allowed.join("、") + "。",
            warnings: [],
          };
        }
        idx = end + 1;
        continue;
      }
      if (ch === "}") {
        if (raw[idx + 1] === "}") { idx += 2; continue; }
        return { ok: false, error: "大括号语法不平衡：存在多余的 }（字面大括号请写为 {{ 与 }}）。", warnings: [] };
      }
      idx += 1;
    }
  }
  const warnings = [];
  if (template.requires_json) {
    if (/(?:不要|禁止|无需|不用)\s*json/i.test(raw)) {
      return { ok: false, error: "该模板要求严格 JSON 输出，不能包含「不要 JSON / 禁止 JSON」等冲突指令。", warnings: [] };
    }
    if (template.id === "summary_system" && !/\bjson\b/i.test(raw)) {
      warnings.push("建议保留明确的 JSON 输出约束，防止模型输出 Markdown 或解释文本导致解析失败。");
    }
  }
  if (raw.length < 20) warnings.push("提示词较短，可能削弱长期记忆提取质量。");
  return { ok: true, error: "", warnings };
}

defineView("prompts", {
  title: "提示词模板",
  navLabel: "提示词模板",
  eyebrow: "Settings · Prompts",
  hint: "可视化微调总结与提取提示词，覆盖内容独立保存在插件数据目录，升级插件不丢失",
  primaryFocusSelector: "#promptsHeroCard, .card",
  async load(_opts, reqCtx) {
    const reqOpts = reqCtx && reqCtx.signal ? { signal: reqCtx.signal } : undefined;
    const result = await apiPost("/maintenance/prompt-templates", { action: "list" }, reqOpts);
    return {
      templates: Array.isArray(result.templates) ? result.templates : [],
      overriddenCount: int(result.overridden_count),
      storageFile: compact(result.storage_file) || "prompt_overrides.json",
    };
  },
  render(data) {
    const allTemplates = data.templates || [];
    const groups = Array.from(new Set(allTemplates.map((t) => compact(t.group)).filter(Boolean)));
    const activeGroup = state.promptGroupFilter && groups.includes(state.promptGroupFilter) ? state.promptGroupFilter : "";
    const templates = activeGroup ? allTemplates.filter((t) => compact(t.group) === activeGroup) : allTemplates;

    const groupPills =
      '<div class="pill-row">' +
      '<button class="pill' + (!activeGroup ? " is-active" : "") + '" type="button" data-prompt-group="">全部模板（' + fmtInt(allTemplates.length) + "）</button>" +
      groups
        .map((g) => {
          const cnt = allTemplates.filter((t) => compact(t.group) === g).length;
          return '<button class="pill' + (activeGroup === g ? " is-active" : "") + '" type="button" data-prompt-group="' + esc(g) + '">' + esc(g) + " · " + fmtInt(cnt) + "</button>";
        })
        .join("") +
      "</div>";

    const cards = templates.length
      ? templates
          .map((tpl) => {
            const phChips = Array.isArray(tpl.allowed_placeholders) && tpl.allowed_placeholders.length
              ? '<div class="prompt-placeholders"><span>可用占位符（点击插入）：</span>' +
                tpl.allowed_placeholders
                  .map((ph) => '<button type="button" class="prompt-ph-chip" data-insert-ph="' + esc(ph) + '" data-for-tpl="' + esc(tpl.id) + '">' + esc(ph) + "</button>")
                  .join("") +
                "</div>"
              : "";
            return (
              '<article class="prompt-card' + (tpl.overridden ? " is-overridden" : "") + '" data-prompt-card="' + esc(tpl.id) + '">' +
                '<div class="prompt-card-head">' +
                  '<div class="prompt-card-title-wrap">' +
                    '<h3 class="prompt-card-title">' + esc(tpl.title) + '<span class="mono" style="font-size:11.5px;color:var(--text-3);font-weight:400">' + esc(tpl.id) + "</span></h3>" +
                    '<p class="prompt-card-desc">' + esc(tpl.description) + "</p>" +
                  "</div>" +
                  '<div class="prompt-card-badges">' +
                    (tpl.requires_json
                      ? '<span class="prompt-json-badge" title="该模板须遵守 JSON 输出契约">要求 JSON 输出</span>'
                      : '<span class="prompt-text-badge">自然语言输出</span>') +
                    (tpl.overridden ? badge("已自定义", "accent") : badge("默认模板", "fact")) +
                  "</div>" +
                "</div>" +
                '<div class="prompt-contract-note">' + esc(tpl.json_contract_note) + "</div>" +
                phChips +
                '<textarea class="prompt-editor" data-prompt-editor="' + esc(tpl.id) + '" rows="6" spellcheck="false" aria-label="' + esc(tpl.title) + '">' + esc(tpl.content) + "</textarea>" +
                '<div class="prompt-guard-msg" data-prompt-guard="' + esc(tpl.id) + '" hidden></div>' +
                '<div class="prompt-card-foot">' +
                  '<div class="prompt-char-meta">' +
                    '<span data-prompt-count="' + esc(tpl.id) + '">字数 ' + fmtInt(tpl.char_count) + " / " + fmtInt(tpl.max_chars) + "</span>" +
                    (tpl.updated_at ? "<span>最近修改 " + esc(fmtTime(tpl.updated_at)) + "</span>" : "") +
                  "</div>" +
                  '<div class="prompt-card-actions">' +
                    '<button class="btn is-sm is-ghost" type="button" data-prompt-reset="' + esc(tpl.id) + '"' + (tpl.overridden ? "" : " disabled") + ">恢复默认</button>" +
                    '<button class="btn is-sm is-primary" type="button" data-prompt-save="' + esc(tpl.id) + '">保存覆盖</button>' +
                  "</div>" +
                "</div>" +
                '<details class="prompt-default-ref"><summary>查看内置默认模板（' + fmtInt(tpl.default_char_count) + ' 字）</summary><pre class="prompt-default-pre">' + esc(tpl.default_content) + "</pre></details>" +
              "</article>"
            );
          })
          .join("")
      : emptyState("暂无匹配的提示词模板", "切换到「全部模板」即可查看所有可编辑项。");

    return (
      '<div class="grid" style="gap:14px">' +
        '<section class="card is-tight" id="promptsHeroCard">' +
          '<div class="prompt-hero">' +
            '<div class="prompt-hero-meta">' +
              groupPills +
              '<span class="prompt-storage-pill mono">数据目录 / ' + esc(data.storageFile) + " · 升级不覆盖</span>" +
              badge("已自定义 " + fmtInt(data.overriddenCount) + " 项", data.overriddenCount ? "accent" : "fact") +
            "</div>" +
            (data.overriddenCount
              ? '<button class="btn is-sm is-ghost" type="button" id="promptResetAllBtn">全部恢复默认</button>'
              : "") +
          "</div>" +
        "</section>" +
        '<div class="prompt-list">' + cards + "</div>" +
      "</div>"
    );
  },
  mount(node, data) {
    const byId = Object.fromEntries((data.templates || []).map((t) => [t.id, t]));

    $$("[data-prompt-group]", node).forEach((pill) => {
      pill.addEventListener("click", () => {
        state.promptGroupFilter = compact(pill.dataset.promptGroup);
        go("prompts");
      });
    });

    const updateGuard = (tplId) => {
      const tpl = byId[tplId];
      const editor = $('[data-prompt-editor="' + tplId + '"]', node);
      const countEl = $('[data-prompt-count="' + tplId + '"]', node);
      const guardEl = $('[data-prompt-guard="' + tplId + '"]', node);
      const saveBtn = $('[data-prompt-save="' + tplId + '"]', node);
      if (!tpl || !editor) return { ok: false };
      const text = editor.value || "";
      const check = validatePromptDraftClient(text, tpl);
      if (countEl) {
        const over = text.trim().length > (int(tpl.max_chars) || 8000);
        countEl.innerHTML = '字数 <span class="' + (over ? "is-over" : "") + '">' + fmtInt(text.trim().length) + "</span> / " + fmtInt(tpl.max_chars);
      }
      editor.classList.toggle("has-error", !check.ok);
      if (saveBtn) saveBtn.disabled = !check.ok;
      if (guardEl) {
        if (!check.ok) {
          guardEl.hidden = false;
          guardEl.className = "prompt-guard-msg is-error";
          guardEl.textContent = check.error;
        } else if (check.warnings && check.warnings.length) {
          guardEl.hidden = false;
          guardEl.className = "prompt-guard-msg is-warn";
          guardEl.textContent = check.warnings.join(" ");
        } else {
          guardEl.hidden = true;
          guardEl.textContent = "";
        }
      }
      return check;
    };

    $$("[data-prompt-editor]", node).forEach((editor) => {
      const tplId = compact(editor.dataset.promptEditor);
      editor.addEventListener("input", () => updateGuard(tplId));
      updateGuard(tplId);
    });

    $$("[data-insert-ph]", node).forEach((chip) => {
      chip.addEventListener("click", () => {
        const tplId = compact(chip.dataset.forTpl);
        const ph = chip.dataset.insertPh || "";
        const editor = $('[data-prompt-editor="' + tplId + '"]', node);
        if (!editor || !ph) return;
        const start = typeof editor.selectionStart === "number" ? editor.selectionStart : editor.value.length;
        const end = typeof editor.selectionEnd === "number" ? editor.selectionEnd : editor.value.length;
        editor.value = editor.value.slice(0, start) + ph + editor.value.slice(end);
        editor.focus();
        if (typeof editor.setSelectionRange === "function") {
          editor.setSelectionRange(start + ph.length, start + ph.length);
        }
        updateGuard(tplId);
      });
    });

    let promptBusy = false;
    $$("[data-prompt-save]", node).forEach((btn) => {
      btn.addEventListener("click", async () => {
        const tplId = compact(btn.dataset.promptSave);
        const editor = $('[data-prompt-editor="' + tplId + '"]', node);
        if (!editor) return;
        const check = updateGuard(tplId);
        if (!check.ok) {
          toast(check.error || "提示词校验未通过", "error");
          return;
        }
        if (promptBusy) return;
        promptBusy = true;
        try {
          await withBusy("正在保存提示词模板…", async () => {
            const res = await apiPost("/maintenance/prompt-templates", {
              action: "save",
              template_id: tplId,
              content: editor.value,
            });
            const warnCount = Array.isArray(res.warnings) ? res.warnings.length : 0;
            toast(warnCount ? "提示词已保存（含 " + warnCount + " 条契约提醒）" : "提示词模板已保存并生效", "ok");
            await go("prompts");
          });
        } catch (error) {
          toast("保存提示词模板失败：" + ((error && error.message) || "请稍后重试"), "error");
        } finally {
          promptBusy = false;
        }
      });
    });

    $$("[data-prompt-reset]", node).forEach((btn) => {
      btn.addEventListener("click", async () => {
        if (promptBusy) return;
        const tplId = compact(btn.dataset.promptReset);
        const tpl = byId[tplId];
        promptBusy = true;
        try {
          const ok = await showInlineConfirmation(
            "恢复默认提示词？",
            "将清除「" + (tpl ? tpl.title : tplId) + "」的自定义覆盖并恢复插件内置默认模板。",
            "恢复默认",
            false
          );
          if (!ok) return;
          await withBusy("正在恢复默认…", async () => {
            await apiPost("/maintenance/prompt-templates", { action: "reset", template_id: tplId });
            toast("已恢复默认提示词模板", "ok");
            await go("prompts");
          });
        } catch (error) {
          toast("恢复默认提示词失败：" + ((error && error.message) || "请稍后重试"), "error");
        } finally {
          promptBusy = false;
        }
      });
    });

    const resetAllBtn = $("#promptResetAllBtn", node);
    if (resetAllBtn) {
      resetAllBtn.addEventListener("click", async () => {
        if (promptBusy) return;
        promptBusy = true;
        try {
          const ok = await showInlineConfirmation(
            "全部提示词恢复默认？",
            "将清除 prompt_overrides.json 中的全部自定义覆盖内容。",
            "全部恢复默认",
            true
          );
          if (!ok) return;
          await withBusy("正在重置全部模板…", async () => {
            await apiPost("/maintenance/prompt-templates", { action: "reset", reset_all: true });
            toast("已恢复全部默认提示词模板", "ok");
            await go("prompts");
          });
        } catch (error) {
          toast("重置全部提示词失败：" + ((error && error.message) || "请稍后重试"), "error");
        } finally {
          promptBusy = false;
        }
      });
    }
  },
});

/* ============================================================
   视图：核心记忆
   ============================================================ */
const CORE_KINDS = { rule: "规则", boundary: "边界", preference: "偏好", profile: "画像", fact: "事实", state: "稳定状态" };
const CORE_SCOPES = { global: "全局 / Bot", private: "私聊用户", group: "群聊" };
const CORE_ERROR_TEXT = {
  missing_target_id: "私聊或群聊作用域必须填写目标 ID",
  missing_label: "Label 不能为空",
  missing_content: "内容不能为空",
  invalid_scope: "作用域无效，请选择全局、私聊或群聊",
  invalid_kind: "核心块类型无效",
  invalid_priority: "优先级须为 0–100 的整数",
  invalid_expected_revision: "版本校验参数无效，请刷新后重试",
  label_conflict: "同作用域下已存在相同 Label 的核心块，请更换 Label 或先选中原块编辑",
  revision_conflict: "该核心块已被其他操作修改，请刷新列表后再保存",
  memory_type_conflict: "目标 ID 对应记录不是核心记忆块",
  content_filtered_empty: "内容全部命中过滤规则，过滤后为空无法写入",
  invalid_valid_from: "生效时间（valid_from）格式无效",
  invalid_valid_to: "过期时间（valid_to）格式无效",
  invalid_validity_window: "生效时间不能晚于过期时间",
  not_found: "未找到该核心记忆块，可能已被删除",
  database_unavailable: "记忆库当前不可写，请稍后重试",
  database_error: "记忆库读写异常，请稍后重试",
};

function formatCoreError(errorOrCode) {
  if (errorOrCode && typeof errorOrCode === "object") {
    const code = compact(errorOrCode.code);
    if (code && CORE_ERROR_TEXT[code]) return CORE_ERROR_TEXT[code];
    const msg = compact(errorOrCode.message);
    if (msg && CORE_ERROR_TEXT[msg]) return CORE_ERROR_TEXT[msg];
    return msg || code || "请稍后重试";
  }
  const raw = compact(errorOrCode);
  return (raw && CORE_ERROR_TEXT[raw]) || raw || "请稍后重试";
}

defineView("core", {
  title: "核心记忆",
  navLabel: "核心记忆",
  eyebrow: "Library · Core",
  hint: "始终参与注入的稳定事实、规则与边界，按作用域与优先级排序",
  primaryFocusSelector: "#coreManageCard, #coreForm, .card",
  async load(_opts, reqCtx) {
    const reqOpts = reqCtx && reqCtx.signal ? { signal: reqCtx.signal } : undefined;
    const result = await apiTry(() => apiGet("/core-memory", reqOpts), { blocks: [] });
    const blocks = Array.isArray(result.blocks) ? result.blocks : [];
    blocks.sort((a, b) => int(b.priority) - int(a.priority));
    return { blocks };
  },
  render(data) {
    const blocks = data.blocks || [];
    const rows = blocks.length
      ? blocks
          .map((block) => {
            const scopeKey = compact(block.scope) || "global";
            const scopeTone = scopeKey === "private" ? "private" : scopeKey === "group" ? "group" : "fact";
            const targetText = scopeKey !== "global" ? (compact(block.target_name) || compact(block.target_id)) : "";
            const botText = compact(block.bot_id);
            const personaText = compact(block.persona_id);
            const managedBy = compact(block.managed_by);
            const sourcePlugin = compact(block.source_plugin);
            const sourceBadge =
              managedBy === "auto_distillation" || sourcePlugin === "memory_companion_core_auto"
                ? badge("自动沉淀", "personal")
                : managedBy === "memory_panel_distill"
                  ? badge("面板提炼", "ok")
                  : "";
            const timeBadge = block.expired
              ? badge("已过期", "danger")
              : block.not_yet_active
                ? badge("未生效", "warn")
                : "";
            return (
              '<button class="row" type="button" data-core="' + esc(block.id) + '">' +
              '<div class="row-main"><div class="row-title">' + esc(compact(block.label) || "未命名块") + "</div>" +
              '<div class="row-sub">' + esc(clip(compact(block.content), 84)) + "</div></div>" +
              '<div class="row-meta">' +
                badge(CORE_KINDS[compact(block.kind)] || compact(block.kind) || "事实", "gold") +
                badge(CORE_SCOPES[scopeKey] || scopeKey || "全局", scopeTone) +
                (targetText ? badge(clip(targetText, 24), scopeTone) : "") +
                (botText ? badge("Bot:" + clip(botText, 18)) : "") +
                (personaText ? badge("人格:" + clip(personaText, 18), "relation") : "") +
                sourceBadge +
                badge("P" + int(block.priority), "accent") +
                timeBadge +
                (block.enabled ? "" : badge("已停用", "warn")) +
              "</div></button>"
            );
          })
          .join("")
      : emptyState("还没有核心记忆块", "核心记忆会在每次对话时优先注入，适合放稳定的人设规则与长期事实。");

    const form =
      '<form id="coreForm" class="config-form" autocomplete="off">' +
      '<input type="hidden" name="id" id="coreId" />' +
      '<input type="hidden" name="expected_revision" id="coreRevision" value="0" />' +
      '<div class="grid g3" style="gap:10px">' +
        '<label class="field"><span>Label</span><input name="label" id="coreLabel" type="text" maxlength="80" placeholder="例如 preferred_address" required /></label>' +
        '<label class="field"><span>类型</span><select name="kind" id="coreKind">' + Object.keys(CORE_KINDS).map((k) => '<option value="' + k + '"' + (k === "fact" ? " selected" : "") + ">" + CORE_KINDS[k] + "</option>").join("") + "</select></label>" +
        '<label class="field"><span>作用域</span><select name="scope" id="coreScope">' + Object.keys(CORE_SCOPES).map((k) => '<option value="' + k + '">' + CORE_SCOPES[k] + "</option>").join("") + "</select></label>" +
        '<label class="field"><span>目标 ID</span><input name="target_id" id="coreTarget" type="text" maxlength="160" placeholder="全局作用域无需填写" /></label>' +
        '<label class="field"><span>Bot ID</span><input name="bot_id" id="coreBot" type="text" maxlength="120" placeholder="留空表示全部 Bot" /></label>' +
        '<label class="field"><span>人格 ID</span><input name="persona_id" id="corePersona" type="text" maxlength="120" placeholder="留空表示全部人格" /></label>' +
      "</div>" +
      '<label class="field"><span>内容</span><textarea name="content" id="coreContent" rows="4" maxlength="4000" placeholder="要长期记住的内容" required></textarea></label>' +
      '<div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">' +
        '<label class="field is-inline" style="width:auto"><span>优先级</span><input name="priority" id="corePriority" type="number" min="0" max="100" step="1" value="50" style="width:88px" /></label>' +
        '<label class="switch"><input type="checkbox" id="coreEnabled" checked /><span class="switch-track"></span><span>启用注入</span></label>' +
        '<div class="pill-row" style="margin-left:auto">' +
          '<button class="btn is-sm is-danger" type="button" id="coreDeleteBtn" disabled>删除此块</button>' +
          '<button class="btn is-sm is-ghost" type="button" id="coreResetBtn">重置</button>' +
          '<button class="btn is-sm is-primary" type="submit">保存核心块</button>' +
        "</div>" +
      "</div>" +
      "</form>";

    return (
      '<div class="grid split-2">' +
        '<div id="coreManageCard" style="display:grid">' +
        card(
          "核心记忆块",
          (data.blocks || []).length + " 个 · 按优先级排序",
          '<div class="row-actions" style="margin-bottom:10px">' +
            '<button class="btn is-sm" type="button" id="coreExtractBtn">从记忆提炼核心块</button>' +
            '<span class="cf-desc" style="margin-left:8px">按私聊 / 群聊 / 全局隔离窗口汇总稳定事实</span>' +
          "</div>" +
          '<div class="row-list">' + rows + "</div>"
        ) +
        "</div>" +
        card("编辑核心块", "留空 ID 表示新建", form) +
      "</div>"
    );
  },
  mount(node, data) {
    const blocks = (data.blocks || []).reduce((acc, block) => {
      acc[block.id] = block;
      return acc;
    }, {});
    let preservedMeta = null;

    const scopeSelect = $("#coreScope", node);
    const targetInput = $("#coreTarget", node);
    const syncTargetField = () => {
      if (!scopeSelect || !targetInput) return;
      const scope = compact(scopeSelect.value) || "global";
      const needsTarget = scope === "private" || scope === "group";
      targetInput.required = needsTarget;
      if (scope === "private") {
        targetInput.placeholder = "必填：私聊用户 ID";
      } else if (scope === "group") {
        targetInput.placeholder = "必填：群聊 ID";
      } else {
        targetInput.placeholder = "全局作用域无需填写";
      }
    };

    const fill = (block) => {
      $("#coreId", node).value = block ? compact(block.id) : "";
      $("#coreRevision", node).value = block ? int(block.revision) : 0;
      $("#coreLabel", node).value = block ? compact(block.label) : "";
      $("#coreKind", node).value = block ? compact(block.kind) || "fact" : "fact";
      $("#coreScope", node).value = block ? compact(block.scope) || "global" : "global";
      $("#coreTarget", node).value = block ? compact(block.target_id) : "";
      $("#coreBot", node).value = block ? compact(block.bot_id) : "";
      $("#corePersona", node).value = block ? compact(block.persona_id) : "";
      $("#coreContent", node).value = block ? compact(block.content) : "";
      $("#corePriority", node).value = block ? int(block.priority) : 50;
      $("#coreEnabled", node).checked = block ? block.enabled !== false : true;
      preservedMeta = block
        ? {
            id: compact(block.id),
            scope: compact(block.scope) || "global",
            target_id: compact(block.target_id),
            target_name: compact(block.target_name),
            platform: compact(block.platform),
            session_id: compact(block.session_id),
            valid_from: compact(block.valid_from),
            valid_to: compact(block.valid_to),
          }
        : null;
      syncTargetField();
      const deleteBtn = $("#coreDeleteBtn", node);
      if (deleteBtn) deleteBtn.disabled = !block;
    };

    if (scopeSelect) {
      scopeSelect.addEventListener("change", syncTargetField);
    }
    fill(null);

    $$("[data-core]", node).forEach((row) => {
      row.addEventListener("click", () => fill(blocks[row.dataset.core]));
    });

    $("#coreResetBtn", node).addEventListener("click", () => fill(null));
    $("#coreDeleteBtn", node).addEventListener("click", async () => {
      const id = $("#coreId", node).value.trim();
      if (!id) {
        toast("先选中一个核心记忆块", "warn");
        return;
      }
      const confirmed = await showInlineConfirmation("删除核心记忆块", "删除后该块不再参与注入，且不可恢复。确定删除？", "删除");
      if (!confirmed) return;
      try {
        await withBusy("正在删除…", async () => {
          const result = await apiPost("/core-memory/delete", { id: id });
          if (result && result.ok === false) {
            toast("删除失败：" + formatCoreError(result.code), "error");
            return;
          }
          invalidatePool();
          toast("核心记忆块已删除", "ok");
          fill(null);
          refresh();
        }, 3000);
      } catch (error) {
        toast("删除核心记忆块失败：" + formatCoreError(error), "error");
      }
    });

    $("#coreForm", node).addEventListener("submit", async (event) => {
      event.preventDefault();
      const id = $("#coreId", node).value.trim();
      const scope = $("#coreScope", node).value;
      const targetId = scope === "global" ? "" : $("#coreTarget", node).value.trim();
      const payload = {
        id: id,
        expected_revision: int($("#coreRevision", node).value),
        label: $("#coreLabel", node).value.trim(),
        kind: $("#coreKind", node).value,
        scope: scope,
        target_id: targetId,
        bot_id: $("#coreBot", node).value.trim(),
        persona_id: $("#corePersona", node).value.trim(),
        content: $("#coreContent", node).value.trim(),
        priority: int($("#corePriority", node).value),
        enabled: $("#coreEnabled", node).checked,
      };
      if (!payload.label || !payload.content) {
        toast("Label 与内容都不能为空", "error");
        return;
      }
      if ((payload.scope === "private" || payload.scope === "group") && !payload.target_id) {
        toast(CORE_ERROR_TEXT.missing_target_id, "error");
        if (targetInput && typeof targetInput.focus === "function") targetInput.focus();
        return;
      }
      if (preservedMeta && id && preservedMeta.id === id) {
        if (preservedMeta.valid_from) payload.valid_from = preservedMeta.valid_from;
        if (preservedMeta.valid_to) payload.valid_to = preservedMeta.valid_to;
        if (preservedMeta.scope === payload.scope && preservedMeta.target_id === payload.target_id) {
          if (preservedMeta.target_name) payload.target_name = preservedMeta.target_name;
          if (preservedMeta.platform) payload.platform = preservedMeta.platform;
          if (preservedMeta.session_id) payload.session_id = preservedMeta.session_id;
        }
      }
      try {
        await withBusy("正在保存…", async () => {
          const result = await apiPost("/core-memory/upsert", payload);
          if (result && result.ok === false) {
            toast("保存失败：" + formatCoreError(result.code), "error");
            return;
          }
          invalidatePool();
          toast("核心记忆已保存", "ok");
          fill(null);
          refresh();
        });
      } catch (error) {
        toast("保存失败：" + formatCoreError(error), "error");
      }
    });

    const extractBtn = $("#coreExtractBtn", node);
    if (extractBtn) {
      extractBtn.addEventListener("click", async () => {
        extractBtn.disabled = true;
        try {
          const preview = await apiGet("/core-memory/distill/preview");
          const candidates = Array.isArray(preview && preview.candidates) ? preview.candidates : [];
          const summary = (preview && preview.summary && typeof preview.summary === "object") ? preview.summary : {};
          const writable = candidates.filter((item) => item && (item.action === "create" || item.action === "update"));
          const skippedMemories = int(
            preview && preview.skipped_memories !== undefined ? preview.skipped_memories : summary.skipped_memories
          );
          const unchangedCount = int(summary.unchanged);
          const skipManualCount = int(summary.skip_manual);

          if (!writable.length) {
            if (unchangedCount > 0 || skipManualCount > 0) {
              const notes = [];
              if (unchangedCount > 0) notes.push(unchangedCount + " 个已是最新");
              if (skipManualCount > 0) notes.push(skipManualCount + " 个手工块已保留");
              toast("当前无需写入新的核心块（" + notes.join("，") + "）", "ok");
            } else if (skippedMemories > 0) {
              toast("暂无可安全提炼的记忆（已跳过 " + skippedMemories + " 条归属未明、受限或非活跃记忆）", "warn");
            } else {
              toast("还没有可提炼的记忆，先聊几轮或导入历史", "warn");
            }
            return;
          }

          const scopeShort = { private: "私聊", group: "群聊", global: "全局" };
          const previewLines = writable.map((item) => {
            const scopeText = scopeShort[compact(item.scope)] || compact(item.scope) || "全局";
            const targetText = compact(item.target_name) || compact(item.target_id) || "Bot 全局";
            const actionText = item.action === "update" ? "更新" : "新建";
            return "[" + scopeText + " · " + clip(targetText, 24) + " · " + actionText + "] " + clip(compact(item.content), 46);
          });
          const headerParts = ["将写入 " + writable.length + " 个隔离核心块"];
          if (unchangedCount > 0) headerParts.push("跳过 " + unchangedCount + " 个无变化块");
          if (skipManualCount > 0) headerParts.push("保留 " + skipManualCount + " 个手工块");
          if (skippedMemories > 0) headerParts.push("已过滤 " + skippedMemories + " 条不适合提炼的记忆");
          const confirmMessage = headerParts.join("，") + "：\n" + previewLines.join("\n");

          const confirmed = await showInlineConfirmation(
            "从记忆提炼核心块",
            confirmMessage,
            "写入 " + writable.length + " 个",
            { danger: false }
          );
          if (!confirmed) return;

          await withBusy("正在提炼并写入…", async () => {
            const result = await apiPost("/core-memory/distill", {});
            const created = int(result && result.created);
            const updated = int(result && result.updated);
            const failed = int(result && result.failed);
            const manual = int(result && result.skipped_manual);
            const unchanged = int(result && result.unchanged);
            invalidatePool();
            const parts = [];
            if (created > 0) parts.push("新建 " + created + " 个");
            if (updated > 0) parts.push("更新 " + updated + " 个");
            if (unchanged > 0) parts.push("无变化 " + unchanged + " 个");
            if (manual > 0) parts.push("保留手工 " + manual + " 个");
            if (failed > 0) parts.push("失败 " + failed + " 个");
            const summaryText = parts.length ? parts.join("，") : "无变更";
            if (failed > 0 && created === 0 && updated === 0) {
              const firstErr =
                Array.isArray(result && result.errors) && result.errors[0]
                  ? formatCoreError(result.errors[0].code)
                  : "";
              toast("提炼写入失败：" + (firstErr || summaryText), "error");
            } else if (failed > 0) {
              toast("提炼部分完成（" + summaryText + "）", "warn");
            } else if (created > 0 || updated > 0) {
              toast("核心记忆提炼完成：" + summaryText, "ok");
            } else {
              toast("核心记忆已是最新（" + summaryText + "）", "ok");
            }
            refresh();
          }, 900);
        } catch (error) {
          toast("提炼失败：" + formatCoreError(error), "error");
        } finally {
          extractBtn.disabled = false;
        }
      });
    }
  },
});

/* ============================================================
   视图：Bot 日程与相册
   ============================================================ */
let botLifeDate = "";
let botLifeDatesExpanded = false;
const BOT_LIFE_DEFAULT_RECENT_DATES = 14;

function botLifeLocalTodayIso() {
  const now = new Date();
  const y = now.getFullYear();
  const m = String(now.getMonth() + 1).padStart(2, "0");
  const d = String(now.getDate()).padStart(2, "0");
  return y + "-" + m + "-" + d;
}

function botLifeCollapsedDateCount(dates, todayIso) {
  const list = Array.isArray(dates) ? dates : [];
  if (list.length <= BOT_LIFE_DEFAULT_RECENT_DATES) return list.length;
  let nonFuture = 0;
  let count = 0;
  for (let i = 0; i < list.length; i += 1) {
    count += 1;
    if (!todayIso || list[i] <= todayIso) {
      nonFuture += 1;
      if (nonFuture >= BOT_LIFE_DEFAULT_RECENT_DATES) break;
    }
  }
  return count;
}

function renderBotLifeDatePills(dates, selectedDate, expanded, todayIso) {
  const list = Array.isArray(dates) ? dates : [];
  if (!list.length) return '<span class="badge">仅此一天</span>';
  const anchorToday = todayIso === undefined ? botLifeLocalTodayIso() : todayIso;
  const collapsedCount = botLifeCollapsedDateCount(list, anchorToday);
  const hasMore = list.length > collapsedCount;
  const showAll = !hasMore || Boolean(expanded);
  const visible = showAll ? list.slice() : list.slice(0, collapsedCount);
  if (!showAll && selectedDate && list.indexOf(selectedDate) >= collapsedCount) {
    visible.push(selectedDate);
  }
  const pills = visible
    .map(
      (d) =>
        '<button class="pill' +
        (d === selectedDate ? " is-active" : "") +
        '" type="button" data-date="' +
        esc(d) +
        '" title="' +
        esc(d) +
        '">' +
        esc(fmtDate(d)) +
        "</button>"
    )
    .join("");
  if (!hasMore) return pills;
  const hiddenCount = Math.max(0, list.length - visible.length);
  const toggleLabel = showAll ? "收起日期" : "更多日期（+" + hiddenCount + "）";
  return (
    pills +
    '<button class="pill botlife-dates-toggle" type="button" data-botlife-toggle-dates="1" aria-expanded="' +
    (showAll ? "true" : "false") +
    '">' +
    esc(toggleLabel) +
    "</button>"
  );
}

defineView("botlife", {
  title: "Bot 日程与相册",
  navLabel: "Bot 日程与相册",
  eyebrow: "Library · Bot Self",
  hint: "Bot 自己的一天：日程安排、每日状态、相册、主观记忆与细化片段",
  async load(options, reqCtx) {
    const opts = options || {};
    const apiGet = createScopedApiGet(reqCtx && reqCtx.signal);
    if (opts.date) botLifeDate = opts.date;
    const params = botLifeDate ? "?date=" + encodeURIComponent(botLifeDate) + "&limit=80" : "?limit=80";
    const result = await apiTry(() => apiGet("/companion/personal-memory" + params), { available: false });
    if (result.available === false) {
      const caps = await apiTry(() => apiGet("/capabilities/bot-personal"), null);
      return { available: false, reason: compact(result.reason) || "未检测到主动陪伴插件", caps };
    }
    if (result.selected_date) botLifeDate = result.selected_date;
    return Object.assign({ available: true }, result);
  },
  render(data) {
    if (!data.available) {
      return (
        '<div class="grid g3">' +
        card(
          "Bot 个人记忆不可用",
          "需要主动陪伴插件",
          emptyState("未检测到陪伴插件", compact(data.reason) || "安装并启用 astrbot_plugin_private_companion 后，这里会显示 Bot 的日程、相册与主观记忆。")
        ) +
        "</div>"
      );
    }
    const snap = data.snapshot || {};
    const plan = snap.plan || {};
    const items = Array.isArray(plan.items) ? plan.items : [];
    const current = snap.current_item || {};
    const dailyState = snap.daily_state || {};
    const album = Array.isArray(snap.album) ? snap.album : [];
    const subjective = Array.isArray(snap.subjective_memories) ? snap.subjective_memories : [];
    const details = Array.isArray(snap.details) ? snap.details : [];
    const dates = Array.isArray(data.dates) ? data.dates : [];

    const datePills = renderBotLifeDatePills(dates, data.selected_date, botLifeDatesExpanded);

    const schedule = items.length
      ? '<div class="schedule-list">' +
        items
          .map((item) => {
            const isNow = compact(item.time) && compact(current.time) === compact(item.time);
            return (
              '<div class="schedule-item' + (isNow ? " is-now" : "") + '">' +
              '<div class="schedule-time">' + esc(compact(item.time) || "--:--") + "</div>" +
              "<div><div class=\"schedule-title\">" + esc(compact(item.activity) || "未安排") +
              (compact(item.mood) ? " · " + esc(item.mood) : "") + "</div>" +
              (compact(item.message_seed) ? '<div class="schedule-note">' + esc(clip(item.message_seed, 80)) + "</div>" : "") +
              "</div></div>"
            );
          })
          .join("") +
        "</div>"
      : emptyState("这一天还没有日程", "陪伴插件未生成当日计划，或该日期尚无记录。");

    const stateRows = [
      ["日期", compact(dailyState.date) || data.selected_date],
      ["精力", compact(dailyState.energy)],
      ["心情倾向", compact(dailyState.mood_bias)],
      ["睡眠", compact(dailyState.sleep)],
      ["天气", compact(dailyState.weather)],
      ["备注", compact(dailyState.note)],
    ].filter((row) => row[1]);

    const albumHtml = album.length
      ? '<div class="album-grid">' +
        album
          .map(
            (photo) =>
              photo.exists
                ? '<figure class="album-shot" data-cap="' + esc(compact(photo.title) + " · " + compact(photo.generated_at)) + '" style="margin:0">' +
                  '<img src="' + TRANSPARENT_IMAGE + '" data-album-image-src="' + esc(compact(photo.image_data_url) || compact(photo.url)) + '" alt="' + esc(compact(photo.title)) + '" loading="lazy" />' +
                  '<figcaption class="shot-cap"><b>' + esc(compact(photo.title)) + "</b><span>" + esc(compact(photo.generated_at) || compact(photo.date)) + "</span></figcaption></figure>"
                : '<div class="album-shot is-missing">' + esc(compact(photo.error) || "图片不可用") + "</div>"
          )
          .join("") +
        "</div>"
      : emptyState("相册还是空的", "Bot 生成每日穿搭图或生活分享图后，会出现在这里。");

    const subjectiveHtml = subjective.length
      ? '<div class="row-list">' +
        subjective
          .map(
            (item) =>
              '<div class="row" style="cursor:default;align-items:flex-start"><div class="row-main">' +
              '<div class="row-title">' + esc(compact(item.summary) || "主观记忆") + "</div>" +
              '<div class="row-sub" style="white-space:normal">' + esc(clip(compact(item.body), 150)) + "</div>" +
              (Array.isArray(item.tags) && item.tags.length ? '<div class="tag-row" style="margin-top:6px">' + item.tags.map((tag) => badge(tag, "personal")).join("") + "</div>" : "") +
              "</div></div>"
          )
          .join("") +
        "</div>"
      : emptyState("暂无主观记忆", "Bot 的日记与梦境碎片会汇总在这里。");

    const detailsHtml = details.length
      ? '<div class="row-list">' +
        details
          .map(
            (item) =>
              '<div class="row" style="cursor:default;align-items:flex-start"><div class="row-main">' +
              '<div class="row-title">' + esc(compact(item.time) || compact(item.key) || "片段") + " · " + esc(compact(item.status) || "进行中") + "</div>" +
              '<div class="row-sub" style="white-space:normal">' + esc(clip(compact(item.summary) || (item.today_events || []).join(" / "), 150)) + "</div>" +
              "</div></div>"
          )
          .join("") +
        "</div>"
      : emptyState("暂无细化片段", "启用陪伴插件的细化增强后，会按时间段记录 Bot 的具体经历。");

    return (
      '<div class="grid" style="gap:16px">' +
      '<div class="section-label"><h2>' + esc(compact(snap.bot_name) || "Bot") + " 的这一天</h2>" +
        '<span class="section-note">' + esc(compact(data.selected_date) || "") + (compact(plan.source) ? " · 来源 " + compact(plan.source) : "") + "</span></div>" +
      '<div class="pill-row botlife-date-pills' + (botLifeDatesExpanded ? " is-expanded" : "") + '" data-botlife-dates="1">' + datePills + "</div>" +
      '<div class="grid split-2">' +
        card("当日日程", items.length + " 个时段" + (compact(current.activity) ? " · 当前：" + compact(current.activity) : ""), schedule) +
        '<div style="display:grid;gap:16px">' +
          card("每日状态", "Bot 自身状态快照", stateRows.length ? '<dl class="kv">' + stateRows.map((row) => "<dt>" + esc(row[0]) + "</dt><dd>" + esc(row[1]) + "</dd>").join("") + "</dl>" : emptyState("暂无状态", "陪伴插件尚未写入当日状态。")) +
          card("相册", album.length + " 张", albumHtml) +
        "</div>" +
      "</div>" +
      '<div class="grid g2">' +
        card("主观记忆", "日记 · 梦境 · 感受", subjectiveHtml) +
        card("细化片段", details.length + " 段", detailsHtml) +
      "</div>" +
      "</div>"
    );
  },
  mount(node, data) {
    hydratePersonalAlbumImages(node);
    const bindDateBar = () => {
      const bar = $("[data-botlife-dates]", node);
      if (!bar) return;
      $$("[data-date]", bar).forEach((button) => {
        button.addEventListener("click", () => go("botlife", { date: button.dataset.date }));
      });
      const toggleBtn = $("[data-botlife-toggle-dates]", bar);
      if (toggleBtn && data && Array.isArray(data.dates)) {
        toggleBtn.addEventListener("click", () => {
          botLifeDatesExpanded = !botLifeDatesExpanded;
          bar.classList.toggle("is-expanded", botLifeDatesExpanded);
          bar.innerHTML = renderBotLifeDatePills(data.dates, data.selected_date, botLifeDatesExpanded);
          bindDateBar();
        });
      }
    };
    bindDateBar();
    $$(".album-shot:not(.is-missing)", node).forEach((figure) => {
      figure.addEventListener("click", () => {
        const image = $("img", figure);
        const source = image && image.dataset.loaded === "1" ? image.currentSrc || image.src : "";
        if (source) openLightbox(source, figure.dataset.cap);
      });
    });
  },
});

function albumImageDataPath(source) {
  const raw = String(source || "");
  if (!raw || raw.startsWith("data:")) return raw;
  try {
    const url = new URL(raw, window.location.origin);
    if (url.pathname.endsWith("/companion/personal-photo-data")) return "/companion/personal-photo-data" + url.search;
    if (url.pathname.endsWith("/companion/personal-photo")) return "/companion/personal-photo-data" + url.search;
  } catch (error) {
    const marker = "/companion/personal-photo";
    const index = raw.indexOf(marker);
    if (index >= 0) return "/companion/personal-photo-data" + raw.slice(index + marker.length);
  }
  return raw;
}

async function hydratePersonalAlbumImages(root) {
  const images = $$("img[data-album-image-src]", root);
  await Promise.all(images.map(async (img) => {
    const source = img.dataset.albumImageSrc || "";
    if (!source || img.dataset.loaded === "1") return;
    img.dataset.loading = "1";
    try {
      const endpoint = albumImageDataPath(source);
      if (endpoint.startsWith("data:")) {
        img.src = endpoint;
      } else if (endpoint.startsWith("/companion/personal-photo-data")) {
        const result = await apiGet(endpoint);
        if (!result || !result.data_url) throw new Error("图片数据为空");
        img.src = result.data_url;
      } else {
        img.src = source;
      }
      img.dataset.loaded = "1";
    } catch (error) {
      img.dataset.loaded = "0";
      const fallback = document.createElement("div");
      fallback.className = "album-photo-error";
      fallback.textContent = "图片加载失败";
      const figure = img.closest(".album-shot");
      if (figure) figure.classList.add("is-missing");
      img.replaceWith(fallback);
    } finally {
      img.dataset.loading = "0";
    }
  }));
}

function closeLightbox(box) {
  if (!box || box.dataset.closing === "1") return;
  box.dataset.closing = "1";
  if (typeof box._lbKeyDown === "function") {
    document.removeEventListener("keydown", box._lbKeyDown);
    box._lbKeyDown = null;
  }
  const prevFocus = box._lbPrevFocus || null;
  box._lbPrevFocus = null;
  box.classList.remove("is-open");
  if (prefersReducedMotion()) {
    box.remove();
  } else {
    window.setTimeout(() => box.remove(), 180);
  }
  if (prevFocus && typeof prevFocus.focus === "function" && (typeof document === "undefined" || !document.contains || document.contains(prevFocus))) {
    try { prevFocus.focus({ preventScroll: true }); } catch (_) { prevFocus.focus(); }
  }
}

function openLightbox(src, caption) {
  const prevFocus = typeof document !== "undefined" ? document.activeElement : null;
  const box = document.createElement("div");
  box.className = "lightbox";
  box.setAttribute("role", "dialog");
  box.setAttribute("aria-modal", "true");
  box.setAttribute("aria-label", caption || "查看图片");
  box._lbPrevFocus = prevFocus;
  box.innerHTML =
    '<button class="lightbox-close" type="button" aria-label="关闭大图">×</button>' +
    '<img src="' + esc(src) + '" alt="" />' +
    '<div class="lightbox-cap">' + esc(caption || "") + "</div>";
  const onKeyDown = (event) => {
    if (event && (event.isComposing || event.keyCode === 229)) return;
    if (event.key === "Escape") {
      event.preventDefault();
      closeLightbox(box);
      return;
    }
    trapModalTabKey(event, box);
  };
  box._lbKeyDown = onKeyDown;
  document.addEventListener("keydown", onKeyDown);
  box.addEventListener("click", (event) => {
    if (event.target.closest(".lightbox-close") || event.target === box) {
      closeLightbox(box);
    }
  });
  document.body.appendChild(box);
  if (prefersReducedMotion()) {
    box.classList.add("is-open");
  } else {
    void box.offsetWidth;
    requestAnimationFrame(() => {
      if (box.dataset.closing !== "1") box.classList.add("is-open");
    });
  }
  const closeBtn = $(".lightbox-close", box);
  if (closeBtn && typeof closeBtn.focus === "function") {
    try { closeBtn.focus({ preventScroll: true }); } catch (_) { closeBtn.focus(); }
  }
}

/* ============================================================
   知识星图 · 星系模型
   中央恒星 = 选中的核心记忆；卫星 = 关联记忆，按关联强度落在
   内 / 中 / 外三条星轨上，带透视与流动尾迹。
   ============================================================ */
function typeLabel(memory) {
  const type = compact(memory.memory_type);
  return TYPE_LABEL[type] || type || "记忆";
}

/* ============================================================
   视图：记忆星图 · Memory Atlas（按需懒加载 atlas.css + atlas-view.js）
   ============================================================ */
let atlasAssetsPromise = null;

const ATLAS_ASSET_VERSION = "2.7.0-atlas18";
const ATLAS_3D_PRELOAD_MODULES = [
  "./atlas-3d.js",
  "./atlas-3d-shaders.js",
  "./atlas-3d-hud.js",
  "./atlas-3d-geometry.js",
  "./atlas-3d-bloom.js",
  "./atlas-hulls-export.js",
];

function buildAtlasAssetUrl(relPath) {
  const search = currentPageSearch();
  try {
    const params = new URLSearchParams(search);
    params.set("v", ATLAS_ASSET_VERSION);
    return relPath + "?" + params.toString();
  } catch (error) {
    return relPath + "?v=" + ATLAS_ASSET_VERSION;
  }
}

/**
 * Dynamically inject <link rel="modulepreload"> hints for atlas-3d.js & all 5 WebGL2 submodules
 * ONLY when entering the Memory Atlas tab (strictly 0 B 3D fetched on standard console initial load!).
 */
function prewarmAtlas3DModules() {
  if (typeof document === "undefined" || !document.head) return;
  for (let i = 0; i < ATLAS_3D_PRELOAD_MODULES.length; i += 1) {
    const rel = ATLAS_3D_PRELOAD_MODULES[i];
    const id = "mcAtlasModPreload_" + i;
    if (document.getElementById(id)) continue;
    const link = document.createElement("link");
    link.id = id;
    link.rel = "modulepreload";
    link.href = buildAtlasAssetUrl(rel);
    document.head.appendChild(link);
  }
}

/**
 * Kick off parallel vector-space + overview prefetch when switching into the Atlas tab
 * so backend starfield data & ES module graph download concurrently (collapsing 3-hop waterfall to 1-2 hops).
 */
function startAtlasDataPrefetch() {
  if (typeof window === "undefined" || typeof apiGet !== "function") return;
  const prefs = state && state.uiPreferences && state.uiPreferences.atlas_defaults;
  const viewMode = prefs && prefs.view_mode === "graph" ? "graph" : "vector";
  if (viewMode !== "vector") return;
  const projMode = prefs && prefs.projection_mode === "pca" ? "pca" : "manifold";
  const key = projMode + "|0";
  const existing = window.__MC_ATLAS_PREFETCH__;
  if (existing && existing.key === key && Date.now() - existing.startedAt < 12000) return;
  const qs = "mode=" + encodeURIComponent(projMode) + "&compact=1&allow_stale=1";
  const promise = Promise.resolve(apiGet("/atlas/vector-space?" + qs)).catch(() => null);
  window.__MC_ATLAS_PREFETCH__ = { key, startedAt: Date.now(), promise };
}

function ensureAtlasHostBridge() {
  if (typeof window === "undefined") return;
  const microHandoff =
    typeof window.MemoryMicroscopeHandoff === "function"
      ? window.MemoryMicroscopeHandoff
      : null;
  window.__MC_ATLAS_HOST__ = {
    apiGet,
    apiPost,
    createLatestRequestGuard,
    isAbortError,
    esc,
    compact,
    clip,
    num,
    fmtInt,
    fmtTime,
    toast,
    showInlineConfirmation,
    openDrawer,
    closeDrawer,
    openMemory,
    go,
    prefersReducedMotion,
    state,
    TYPE_LABEL,
    SCOPE_META,
    VISIBILITY_LABEL,
    LIFECYCLE_LABEL,
    DURABILITY_LABEL,
    invalidatePool,
    currentPageSearch,
    peopleHref,
    microState,
    openMicroscopeWithContext: microHandoff,
    __handlesCompanionNavigateMessage: true,
  };
}

function ensureAtlasAssets() {
  ensureAtlasHostBridge();
  prewarmAtlas3DModules();
  if (typeof window !== "undefined" && window.MemoryAtlasView) {
    return Promise.resolve(window.MemoryAtlasView);
  }
  if (atlasAssetsPromise) return atlasAssetsPromise;
  atlasAssetsPromise = new Promise((resolve, reject) => {
    if (typeof document === "undefined" || !document.head) {
      reject(new Error("当前环境不支持动态加载星图模块"));
      return;
    }
    if (!document.getElementById("mcAtlasStylesheet")) {
      const link = document.createElement("link");
      link.id = "mcAtlasStylesheet";
      link.rel = "stylesheet";
      link.href = buildAtlasAssetUrl("./atlas.css");
      document.head.appendChild(link);
    }
    const script = document.createElement("script");
    script.id = "mcAtlasScript";
    script.src = buildAtlasAssetUrl("./atlas-view.js");
    script.async = true;
    script.onload = () => {
      if (window.MemoryAtlasView) resolve(window.MemoryAtlasView);
      else reject(new Error("记忆星图模块未正确导出"));
    };
    script.onerror = () => {
      atlasAssetsPromise = null;
      reject(new Error("无法加载记忆星图脚本 atlas-view.js"));
    };
    document.head.appendChild(script);
  });
  return atlasAssetsPromise;
}

let activeAtlasController = null;

function disposeActiveAtlasController() {
  if (activeAtlasController && typeof activeAtlasController.dispose === "function") {
    try { activeAtlasController.dispose(); } catch (error) { /* 忽略卸载异常 */ }
  }
  activeAtlasController = null;
  if (typeof window !== "undefined" && window.MemoryAtlasView && typeof window.MemoryAtlasView.unmount === "function") {
    try { window.MemoryAtlasView.unmount(); } catch (error) { /* 忽略兼容卸载异常 */ }
  }
}

function buildAtlasMountOptions(opts) {
  const mergedOpts = Object.assign({}, opts || {});
  let rawPendingTarget = "";
  let rawPendingIntent = null;
  if (state.pendingViewFocus && state.pendingViewFocus.viewId === "atlas") {
    rawPendingTarget = compact(state.pendingViewFocus.target);
    rawPendingIntent = state.pendingViewFocus.intent || null;
    state.pendingViewFocus = null;
  }
  const engine = typeof window !== "undefined" && window ? window.MemorySearchEngine : null;
  const intentInput = Object.assign(
    { view: "atlas", focus: rawPendingTarget },
    rawPendingIntent && typeof rawPendingIntent === "object" ? rawPendingIntent : {},
    mergedOpts
  );
  if (engine && typeof engine.normalizeRouteIntent === "function") {
    const intent = engine.normalizeRouteIntent(intentInput);
    if (intent.submode === "vector" || intent.submode === "graph") mergedOpts.tab = intent.submode;
    if (intent.dim === "2d" || intent.dim === "3d") mergedOpts.dim = intent.dim;
    if (intent.action) mergedOpts.focusAction = intent.action;
    if (intent.target.atlasDefaultKey) {
      mergedOpts.atlasDefaultKey = intent.target.atlasDefaultKey;
      mergedOpts.focusAction = "defaults";
    }
    if (intent.target.memoryId) mergedOpts.focusMemory = intent.target.memoryId;
    if (intent.target.geoPlaceId) mergedOpts.geoPlaceId = intent.target.geoPlaceId;
    if (intent.target.placeName) mergedOpts.placeName = intent.target.placeName;
    if (intent.target.worldId) mergedOpts.worldId = intent.target.worldId;
    if (intent.target.userId) mergedOpts.focusPerson = intent.target.userId;
    if (intent.target.nodeId) mergedOpts.focusNode = intent.target.nodeId;
    if (intent.target.probeQuery) mergedOpts.probeQuery = intent.target.probeQuery;
  } else {
    const target = rawPendingTarget || compact(mergedOpts.focusAction);
    if (target === "tab:graph") mergedOpts.tab = "graph";
    else if (target === "tab:vector") mergedOpts.tab = "vector";
    else if (target === "dim:3d") { mergedOpts.tab = "vector"; mergedOpts.dim = "3d"; }
    else if (target === "focus:probe" || target === "probe") mergedOpts.focusAction = "probe";
    else if (target === "focus:timeline" || target === "timeline") { mergedOpts.tab = "vector"; mergedOpts.focusAction = "timeline"; }
    else if (target === "focus:postcard" || target === "postcard") mergedOpts.focusAction = "postcard";
    else if (target === "focus:defaults" || target === "defaults" || target.startsWith("atlasDef")) {
      mergedOpts.focusAction = "defaults";
      if (target.startsWith("atlasDef")) mergedOpts.atlasDefaultKey = target;
    }
  }
  if (rawPendingTarget && rawPendingTarget.startsWith("atlasDef") && !mergedOpts.atlasDefaultKey) {
    mergedOpts.atlasDefaultKey = rawPendingTarget;
    mergedOpts.focusAction = "defaults";
  }
  return mergedOpts;
}

defineView("atlas", {
  title: "记忆星图",
  navLabel: "记忆星图",
  eyebrow: "Insight · Memory Atlas",
  hint: "在真实向量语义星海与人物话题脉络中漫游记忆",
  aliases: [
    "记忆星图",
    "星图",
    "知识图谱",
    "向量空间",
    "语义星海",
    "脉络图谱",
    "立体 3D",
    "语义探针",
    "时光轴",
    "记忆明信片",
    "明信片",
    "atlas",
    "memory atlas",
    "jyxt",
    "yyxh",
    "mltp",
    "yytz",
    "sgz",
    "mxp",
  ],
  async load() {
    startAtlasDataPrefetch();
    const mod = await ensureAtlasAssets();
    return { ready: Boolean(mod) };
  },
  render() {
    if (typeof window !== "undefined" && window.MemoryAtlasView) {
      return window.MemoryAtlasView.render();
    }
    return emptyState("记忆星图准备中", "正在加载星图画布…");
  },
  mount(node, payload, opts) {
    ensureAtlasHostBridge();
    disposeActiveAtlasController();
    const mergedOpts = buildAtlasMountOptions(opts);
    if (typeof window !== "undefined" && window.MemoryAtlasView) {
      const ctrl = window.MemoryAtlasView.mount(node, payload, mergedOpts);
      activeAtlasController = ctrl || null;
      return () => {
        if (ctrl && typeof ctrl.dispose === "function") {
          try { ctrl.dispose(); } catch (error) { /* 忽略卸载异常 */ }
        }
        if (activeAtlasController === ctrl) activeAtlasController = null;
      };
    }
    return undefined;
  },
  unmount() {
    disposeActiveAtlasController();
  },
});






/* ============================================================
   视图：记忆显微镜
   ============================================================ */
const microState = {
  query: "",
  scope: "all",
  userId: "",
  groupId: "",
  botId: "",
  personaId: "",
  topK: 8,
  botExplicit: false,
  personaExplicit: false,
  focusMemoryId: "",
  pendingAutoRun: false,
  lastRemediation: null,
  drillCache: {},
  liveTraces: [],
  liveTracesLoaded: false,
  liveTracesAvailable: true,
  liveTraceFilter: "all",
};
let microResult = null;

function trimMicroQueryNaturally(rawText, maxLen) {
  const limit = Math.max(16, int(maxLen) || 72);
  const text = compact(rawText).replace(/\s+/g, " ");
  if (!text || text.length <= limit) return text;
  const floor = Math.max(12, Math.floor(limit * 0.55));
  const slice = text.slice(0, limit);
  const boundaryRe = /[。！？；.!?;，,、\s]/g;
  let lastBoundary = -1;
  let match;
  while ((match = boundaryRe.exec(slice)) !== null) {
    if (match.index >= floor) lastBoundary = match.index;
  }
  if (lastBoundary >= floor) {
    const ch = slice.charAt(lastBoundary);
    return slice.slice(0, /[。！？.!?]/.test(ch) ? lastBoundary + 1 : lastBoundary).trim();
  }
  // Avoid chopping inside an ASCII/alphanumeric token at the cut boundary.
  let cut = limit;
  if (/[A-Za-z0-9_-]/.test(text.charAt(cut - 1)) && /[A-Za-z0-9_-]/.test(text.charAt(cut))) {
    while (cut > floor && /[A-Za-z0-9_-]/.test(text.charAt(cut - 1))) cut -= 1;
  }
  return text.slice(0, Math.max(floor, cut)).trim();
}

function extractMemoryMicroContext(memory) {
  const obj = memory && typeof memory === "object" ? memory : {};
  const rawScope = compact(obj.scope).toLowerCase();
  const sessionId = compact(obj.session_id);
  let userId = compact(obj.user_id);
  if (!userId && rawScope === "private") {
    const m = /(?:friendmessage|privatemessage|private|friend)[:_!/-]([^:_!/-]+)$/i.exec(sessionId);
    if (m) userId = compact(m[1]);
    if (!userId && obj.subject && compact(obj.subject.kind).toLowerCase() === "user") {
      userId = compact(obj.subject.id);
    }
    if (!userId && obj.object && compact(obj.object.kind).toLowerCase() === "user") {
      userId = compact(obj.object.id);
    }
  }
  let groupId = compact(obj.group_id);
  if (!groupId && rawScope === "group") {
    const m = /(?:groupmessage|group)[:_!/-]([^:_!/-]+)$/i.exec(sessionId);
    if (m) groupId = compact(m[1]);
  }
  const scope = rawScope === "private" && userId
    ? "private"
    : rawScope === "group" && groupId
      ? "group"
      : "all";
  let botId = compact(obj.owner_bot_id || obj.bot_id);
  if (botId === "self") botId = "";
  let personaId = compact(obj.persona_id);
  if (personaId === "legacy") personaId = "";
  return { scope, userId, groupId, botId, personaId };
}

function openMicroscopeWithContext(opts) {
  const cfg = opts && typeof opts === "object" ? opts : {};
  const nextQuery = trimMicroQueryNaturally(cfg.query !== undefined ? cfg.query : microState.query, 72);
  if (nextQuery) microState.query = nextQuery;

  const rawScope = compact(cfg.scope).toLowerCase();
  const nextUser = compact(cfg.user_id !== undefined ? cfg.user_id : cfg.userId);
  const nextGroup = compact(cfg.group_id !== undefined ? cfg.group_id : cfg.groupId);
  if (rawScope === "private" && nextUser) {
    microState.scope = "private";
    microState.userId = nextUser;
  } else if (rawScope === "group" && nextGroup) {
    microState.scope = "group";
    microState.groupId = nextGroup;
  } else if (rawScope === "all" || rawScope === "unknown") {
    microState.scope = "all";
  }

  const nextBot = compact(
    cfg.bot_id !== undefined ? cfg.bot_id : cfg.owner_bot_id !== undefined ? cfg.owner_bot_id : cfg.botId
  );
  if (cfg.bot_id !== undefined || cfg.owner_bot_id !== undefined || cfg.botId !== undefined) {
    microState.botId = nextBot === "self" ? "" : nextBot;
    microState.botExplicit = Boolean(microState.botId);
  }

  const nextPersona = compact(cfg.persona_id !== undefined ? cfg.persona_id : cfg.personaId);
  if (cfg.persona_id !== undefined || cfg.personaId !== undefined) {
    microState.personaId = nextPersona === "legacy" ? "" : nextPersona;
    microState.personaExplicit = Boolean(microState.personaId);
  }

  const nextFocus = compact(cfg.focus_memory_id !== undefined ? cfg.focus_memory_id : cfg.focusMemoryId);
  if (cfg.focus_memory_id !== undefined || cfg.focusMemoryId !== undefined) {
    microState.focusMemoryId = nextFocus;
  }

  microState.pendingAutoRun = Boolean(cfg.auto_run !== false && microState.query);
  if (typeof go === "function") {
    return go("microscope", { inPlace: state && state.view === "microscope" });
  }
  return null;
}

microState.openWithContext = openMicroscopeWithContext;
if (typeof window !== "undefined") {
  window.MemoryMicroscopeHandoff = openMicroscopeWithContext;
}

function jumpToMicroConfig(moduleId, fieldKey) {
  const mod = compact(moduleId);
  if (!mod) return;
  state.configModule = mod;
  if (typeof configSearchState === "object" && configSearchState) {
    configSearchState.pendingTarget = compact(fieldKey)
      ? { moduleId: mod, fieldKey: compact(fieldKey), isAdvanced: true }
      : null;
  }
  go("config", { useCachedSchema: Boolean(state.configSchema && state.configSchema.schema) });
}

function jsonPreview(value, maxDepth) {
  try {
    const text = JSON.stringify(value, null, 2);
    return text.length > 4200 ? text.slice(0, 4200) + "\n…（已截断）" : text;
  } catch (error) {
    return String(value);
  }
}

const MICRO_EXAMPLE_QUERIES = [
  "你最近记住我喜欢什么？",
  "之前约好要做的事有哪些？",
  "今天在群里聊了什么？",
  "关于我的称呼和习惯",
];

const MICRO_TOPK_PRESETS = [4, 8, 12, 20];

const MICRO_STAGE_LABELS = {
  prefilter: "前置筛选",
  visibility: "可见性与权限",
  lifecycle: "生命周期校验",
  scoring: "评分与重排",
  budget: "分槽与预算",
};

const MICRO_REM_CATEGORY_LABELS = {
  context: { label: "上下文/隔离", tone: "accent" },
  lifecycle: { label: "生命周期/属性", tone: "warn" },
  ranking: { label: "评分/预算", tone: "fact" },
};

const MICRO_WATERFALL_STAGES = [
  { key: "prefilter_ms", label: "前置筛选", cls: "is-prefilter" },
  { key: "fts_ms", label: "全文检索", cls: "is-fts" },
  { key: "vector_ms", label: "向量检索", cls: "is-vector" },
  { key: "graph_ms", label: "图谱扩展", cls: "is-graph" },
  { key: "rerank_ms", label: "模型重排", cls: "is-rerank" },
  { key: "budget_ms", label: "槽位编排", cls: "is-budget" },
];

const MICRO_SCORE_CHANNELS = [
  { key: "bm25", label: "词面 BM25", cls: "is-bm25" },
  { key: "vector", label: "向量语义", cls: "is-vector" },
  { key: "graph", label: "图谱关联", cls: "is-graph" },
  { key: "rerank", label: "重排", cls: "is-rerank" },
  { key: "time_decay", label: "时效", cls: "is-time" },
  { key: "agreement_bonus", label: "多路协同", cls: "is-agree" },
  { key: "base_prior", label: "基础先验", cls: "is-prior" },
];

function fmtMicroMs(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n < 0) return "0 ms";
  if (n === 0) return "0 ms";
  if (n < 1) return n.toFixed(2) + " ms";
  if (n < 100) return n.toFixed(1) + " ms";
  return Math.round(n) + " ms";
}

function renderMicroScoreBreakdownHtml(memory) {
  const sb = memory && typeof memory === "object" && memory.score_breakdown && typeof memory.score_breakdown === "object"
    ? memory.score_breakdown
    : null;
  if (!sb) return "";

  const segments = MICRO_SCORE_CHANNELS
    .map((spec) => ({
      key: spec.key,
      label: spec.label,
      cls: spec.cls,
      val: Math.max(0, Number(sb[spec.key]) || 0),
    }))
    .filter((seg) => seg.val > 0.0005);

  const sum = segments.reduce((acc, seg) => acc + seg.val, 0);
  const barHtml = sum > 0
    ? '<span class="hit-sb-bar" role="img" aria-label="' +
        esc(segments.map((seg) => seg.label + " " + seg.val.toFixed(2)).join("，")) +
      '">' +
        segments
          .map((seg) => {
            const share = Math.max(2, (seg.val / sum) * 100);
            return (
              '<i class="hit-sb-seg ' + seg.cls + '" style="flex-grow:' + share.toFixed(2) +
              '" title="' + esc(seg.label + "：" + seg.val.toFixed(3) + "（占比 " + Math.round((seg.val / sum) * 100) + "%）") + '"></i>'
            );
          })
          .join("") +
      "</span>"
    : "";

  const pills = [];
  const addPill = (cls, text, title) => {
    pills.push(
      '<span class="hit-sb-pill ' + cls + '"' + (title ? ' title="' + esc(title) + '"' : "") + ">" +
        esc(text) +
      "</span>"
    );
  };
  const bm25Val = Math.max(0, Number(sb.bm25) || 0);
  const vecVal = Math.max(0, Number(sb.vector) || 0);
  const graphVal = Math.max(0, Number(sb.graph) || 0);
  const rerankVal = Math.max(0, Number(sb.rerank) || 0);
  const timeVal = Math.max(0, Number(sb.time_decay) || 0);
  const agreeVal = Math.max(0, Number(sb.agreement_bonus) || 0);
  const intentBoost = Number(sb.intent_boost) || 0;
  const decayFactor = Number(sb.decay_factor);

  if (bm25Val > 0.0005) addPill("is-bm25", "词面 BM25 " + bm25Val.toFixed(2), "词面与 BM25 贡献分");
  if (vecVal > 0.0005) addPill("is-vector", "向量语义 " + vecVal.toFixed(2), "向量语义相似度贡献分");
  if (graphVal > 0.0005) addPill("is-graph", "图谱关联 " + graphVal.toFixed(2), "知识图谱扩展锚点命中贡献分");
  if (rerankVal > 0.0005) addPill("is-rerank", "重排 " + rerankVal.toFixed(2), "模型重排融合贡献分");
  if (timeVal > 0.0005 || (Number.isFinite(decayFactor) && decayFactor > 0 && decayFactor < 0.995)) {
    const timeText = Number.isFinite(decayFactor) && decayFactor > 0
      ? "时效 " + (timeVal > 0.0005 ? "+" + timeVal.toFixed(2) + " · " : "") + "×" + decayFactor.toFixed(2)
      : "时效 +" + timeVal.toFixed(2);
    addPill("is-time", timeText, "时间新鲜度加分与半衰期衰减系数");
  }
  if (agreeVal > 0.0005) {
    addPill("is-agree", "多路协同 +" + agreeVal.toFixed(2), "多条独立召回通道共同命中同一记忆的共识奖励");
  }
  if (Math.abs(intentBoost) >= 0.005) {
    const sign = intentBoost >= 0 ? "+" : "";
    addPill("is-intent", "意图加权 " + sign + intentBoost.toFixed(2), "查询意图自适应通道加权净增益");
  }

  if (!barHtml && !pills.length) return "";
  return (
    '<span class="hit-sb-wrap">' +
      barHtml +
      (pills.length ? '<span class="hit-sb-pills">' + pills.join("") + "</span>" : "") +
    "</span>"
  );
}

function renderMicroWaterfallHtml(result) {
  if (!result || typeof result !== "object") return "";
  const retrieval = result.retrieval && typeof result.retrieval === "object" ? result.retrieval : {};
  const timings =
    (result.stage_timings_ms && typeof result.stage_timings_ms === "object" && Object.keys(result.stage_timings_ms).length
      ? result.stage_timings_ms
      : retrieval.stage_timings_ms && typeof retrieval.stage_timings_ms === "object"
        ? retrieval.stage_timings_ms
        : null);
  if (!timings || !Object.keys(timings).length) return "";

  const totalMs = Math.max(0, Number(timings.total_ms) || 0);
  const stageRows = MICRO_WATERFALL_STAGES.map((stage) => ({
    key: stage.key,
    label: stage.label,
    cls: stage.cls,
    ms: Math.max(0, Number(timings[stage.key]) || 0),
  }));
  const scaleMax = Math.max(
    totalMs,
    stageRows.reduce((mx, row) => Math.max(mx, row.ms), 0),
    0.1
  );

  const intent = retrieval.intent_profile && typeof retrieval.intent_profile === "object"
    ? retrieval.intent_profile
    : null;
  const intentLabel = compact(intent && intent.label);
  const intentKind = compact(intent && intent.kind);
  const isCacheHit = compact(retrieval.cache).toLowerCase() === "hit";

  const rowsHtml = stageRows
    .map((row) => {
      const pct = row.ms > 0 ? Math.max(2, Math.min(100, (row.ms / scaleMax) * 100)) : 0;
      const shareText = totalMs > 0 && row.ms > 0
        ? Math.min(100, Math.round((row.ms / totalMs) * 100)) + "%"
        : "0%";
      return (
        '<div class="micro-wf-row' + (row.ms <= 0 ? " is-idle" : "") + '" data-wf-stage="' + esc(row.key) + '">' +
          '<span class="micro-wf-label">' + esc(row.label) + "</span>" +
          '<span class="micro-wf-track">' +
            '<i class="micro-wf-fill ' + row.cls + '" style="width:' + pct.toFixed(1) + '%"></i>' +
          "</span>" +
          '<span class="micro-wf-val">' + esc(fmtMicroMs(row.ms)) + "</span>" +
          '<span class="micro-wf-share">' + esc(shareText) + "</span>" +
        "</div>"
      );
    })
    .join("");

  const weights = intent && intent.weights && typeof intent.weights === "object" ? intent.weights : null;
  const weightNote = weights && intentKind && intentKind !== "balanced"
    ? " · 意图权重：词面 ×" + Number(weights.bm25 || 1).toFixed(2) +
      " / 向量 ×" + Number(weights.vector || 1).toFixed(2) +
      " / 图谱 ×" + Number(weights.graph || 1).toFixed(2) +
      " / 时效 ×" + Number(weights.time || 1).toFixed(2)
    : "";

  return (
    '<details class="micro-waterfall-card" open>' +
      '<summary class="micro-waterfall-summary">' +
        '<span class="micro-wf-head-left">' +
          '<strong class="micro-wf-title">检索耗时瀑布图</strong>' +
          '<span class="micro-wf-total">总耗时 <b>' + esc(fmtMicroMs(totalMs)) + "</b></span>" +
          (intentLabel ? badge(intentLabel, intentKind === "balanced" ? "" : "accent") : "") +
          (isCacheHit ? badge("缓存复用", "ok") : "") +
        "</span>" +
        '<span class="micro-wf-cue">展开 / 收起 ▾</span>' +
      "</summary>" +
      '<div class="micro-wf-body">' +
        '<div class="micro-wf-rows">' + rowsHtml + "</div>" +
        '<div class="micro-wf-note">注：全文检索与向量检索并行执行，总耗时为串行阶段与较慢一路的合集' + esc(weightNote) + "。</div>" +
      "</div>" +
    "</details>"
  );
}

function explainMicroBlockedRule(rawReason, item) {
  const obj = item && typeof item === "object" ? item : {};
  const raw = compact(rawReason || obj.reason);
  const explicitCode = compact(obj.rule_code);
  const codeBasis = explicitCode || raw;
  const lower = codeBasis.toLowerCase();
  const stageRaw = compact(obj.stage).toLowerCase();

  let cat = "policy";
  let catLabel = "策略拦截";
  let tone = "warn";
  let showAclLink = false;
  let stage = stageRaw || "scoring";
  let title = "规则拦截";
  let summary = "这条候选记忆未满足当前召回规则条件，因此没有进入最终结果。";
  let hint = "";

  if (lower.indexOf("prefiltered_out_of_search_range") === 0) {
    cat = "scope";
    catLabel = "前置筛选";
    tone = "accent";
    stage = stageRaw || "prefilter";
    const totalMatch = /^prefiltered_out_of_search_range:(\d+)/i.exec(raw);
    const totalNum = totalMatch ? int(totalMatch[1]) : 0;
    title = totalNum ? "前置筛选排除 " + totalNum.toLocaleString("zh-CN") + " 条候选" : "前置筛选阶段已排除";
    summary = "在进入打分前，这批记忆因检索范围、机器人/人设上下文或生命周期规则被批量跳过。";
  } else if (lower.indexOf("time_window_filtered") === 0) {
    cat = "scope";
    catLabel = "作用域过滤";
    tone = "accent";
    stage = stageRaw || "prefilter";
    const rangeMatch = /range=([^;]+)/i.exec(raw);
    const countMatch = /^time_window_filtered:(\d+)/i.exec(raw);
    title = countMatch ? "时间窗口过滤 " + int(countMatch[1]).toLocaleString("zh-CN") + " 条" : "超出提问时间窗口";
    summary = rangeMatch && compact(rangeMatch[1])
      ? "提问指向特定时间范围（" + compact(rangeMatch[1]) + "），发生时间落在该区间之外的记忆已被过滤。"
      : "提问包含时间限定词，记忆发生时间落在目标时间窗口之外。";
  } else if (lower.indexOf("owner_bot_context_missing") >= 0) {
    cat = "scope";
    catLabel = "作用域过滤";
    tone = "accent";
    stage = stageRaw || "lifecycle";
    title = "缺少机器人上下文";
    summary = "这条记忆归属于指定机器人（Bot），当前检索未携带对应机器人身份，系统为防串号将其隔离。";
    hint = "在上方召回控制台选择对应的「机器人 (Bot)」后再试。";
  } else if (lower.indexOf("owner_bot_mismatch") >= 0 || lower.indexOf("other_bot_owner") >= 0) {
    cat = "scope";
    catLabel = "作用域过滤";
    tone = "accent";
    stage = stageRaw || "visibility";
    title = "归属其他机器人";
    summary = "这条记忆由另一位机器人账号记录，与当前指定的机器人身份不一致。";
    hint = "可在上方控制台切换「机器人 (Bot)」或选择「全部机器人」。";
  } else if (lower.indexOf("ambiguous_bot_owner") >= 0) {
    cat = "scope";
    catLabel = "作用域过滤";
    tone = "accent";
    stage = stageRaw || "visibility";
    title = "历史群摘要归属不明";
    summary = "旧版群聊摘要未标记所属机器人，指定特定机器人检索时为防误召自动跳过。";
  } else if (lower.indexOf("persona_context_missing") >= 0) {
    cat = "scope";
    catLabel = "作用域过滤";
    tone = "accent";
    stage = stageRaw || "lifecycle";
    title = "缺少人设上下文";
    summary = "这条记忆绑定了特定角色人设，当前检索未指定人设标识，因此被隔离。";
    hint = "在上方召回控制台填写对应的「人设」标识后再试。";
  } else if (lower.indexOf("persona_mismatch") >= 0) {
    cat = "scope";
    catLabel = "作用域过滤";
    tone = "accent";
    stage = stageRaw || "lifecycle";
    title = "归属其他人设";
    summary = "这条记忆属于另一个角色人设，与当前指定的人设标识不一致。";
  } else if (lower.indexOf("acl_") >= 0) {
    cat = "acl";
    catLabel = "ACL 隔离";
    tone = "danger";
    showAclLink = true;
    stage = stageRaw || "visibility";
    title = "ACL 跨窗隔离拦截";
    summary = "权限拓扑规则禁止当前窗口读取来源窗口的记忆。";
    hint = "如需跨窗共享，可点击「去权限拓扑调整」放行对应窗口。";
  } else if (lower.indexOf("topology_disabled") >= 0) {
    cat = "acl";
    catLabel = "ACL 隔离";
    tone = "danger";
    showAclLink = true;
    stage = stageRaw || "visibility";
    title = "跨窗记忆拓扑已关闭";
    summary = "当前作用域的跨窗口拓扑总开关未开启，禁止跨窗口读取。";
  } else if (lower.indexOf("private_pair_not_current_private") >= 0) {
    cat = "acl";
    catLabel = "ACL 隔离";
    tone = "danger";
    showAclLink = true;
    stage = stageRaw || "visibility";
    title = "私聊记忆不进入群聊";
    summary = "私聊专属记忆受隐私护栏保护，默认不会跨入群聊窗口。";
  } else if (lower.indexOf("other_private_pair") >= 0 || lower.indexOf("other_person") >= 0) {
    cat = "acl";
    catLabel = "ACL 隔离";
    tone = "danger";
    showAclLink = true;
    stage = stageRaw || "visibility";
    title = "其他私聊对象专属记忆";
    summary = "这条记忆属于另一位私聊对象，默认按人隔离防止隐私泄露。";
  } else if (lower.indexOf("other_group_public") >= 0) {
    cat = "acl";
    catLabel = "ACL 隔离";
    tone = "danger";
    showAclLink = true;
    stage = stageRaw || "visibility";
    title = "其他群聊窗口隔离";
    summary = "来源群聊当前未对目标会话开放读取权限。";
  } else if (lower.indexOf("other_platform") >= 0 || lower.indexOf("other_legacy_together_session") >= 0) {
    cat = "scope";
    catLabel = "作用域过滤";
    tone = "accent";
    stage = stageRaw || "visibility";
    title = "跨平台会话隔离";
    summary = "记忆来自其他聊天平台或未关联的旧会话，为防跨平台串话自动屏蔽。";
  } else if (lower.indexOf("strict_session") >= 0) {
    cat = "scope";
    catLabel = "作用域过滤";
    tone = "accent";
    stage = stageRaw || "visibility";
    title = "严格单会话锁定";
    summary = "当前处于严格单会话模式，仅允许召回本会话自身产生的记忆。";
  } else if (lower.indexOf("scope_") >= 0) {
    cat = "scope";
    catLabel = "作用域过滤";
    tone = "accent";
    stage = stageRaw || "visibility";
    title = "作用域不匹配";
    summary = "记忆所属的私聊/群聊作用域与本次模拟检索条件不一致。";
  } else if (lower.indexOf("keyword_hit_too_weak") >= 0) {
    cat = "policy";
    catLabel = "策略拦截";
    tone = "warn";
    stage = stageRaw || "scoring";
    const hitsMatch = /hits=(\d+)\/(\d+)/i.exec(raw);
    const hitNum = obj.keyword_hits !== undefined && obj.keyword_hits !== null ? int(obj.keyword_hits) : hitsMatch ? int(hitsMatch[1]) : null;
    const totalHits = obj.keyword_total !== undefined && obj.keyword_total !== null ? int(obj.keyword_total) : hitsMatch ? int(hitsMatch[2]) : null;
    title = hitNum !== null && totalHits !== null
      ? "词面与语义均未达阈值（命中 " + hitNum + "/" + totalHits + " 词）"
      : "词面与语义均未达阈值";
    summary = "这条候选既未命中足够多的提问关键词，语义向量相似度也未达到语义直通门槛，因此未进入召回列表。";
  } else if (lower.indexOf("no_query_terms") >= 0) {
    cat = "policy";
    catLabel = "策略拦截";
    tone = "warn";
    stage = stageRaw || "scoring";
    title = "提问缺少有效关键词";
    summary = "当前提问提取不到有效检索词，无法完成词面相关性匹配。";
  } else if (lower.indexOf("validity=open_loop_expired") >= 0) {
    cat = "policy";
    catLabel = "策略拦截";
    tone = "warn";
    stage = stageRaw || "lifecycle";
    title = "待办/约定已过期";
    summary = "这条待办事项或约定已超过有效提醒窗口，不再主动召回。";
  } else if (lower.indexOf("validity=expired") >= 0) {
    cat = "policy";
    catLabel = "策略拦截";
    tone = "warn";
    stage = stageRaw || "lifecycle";
    title = "记忆已过有效期";
    summary = "该记忆的有效期已结束，生命周期校验已将其拦截。";
  } else if (lower.indexOf("validity=not_started") >= 0) {
    cat = "policy";
    catLabel = "策略拦截";
    tone = "warn";
    stage = stageRaw || "lifecycle";
    title = "记忆尚未生效";
    summary = "该记忆的生效时间晚于当前时刻，暂不参与召回。";
  } else if (lower.indexOf("validity=") >= 0) {
    cat = "policy";
    catLabel = "策略拦截";
    tone = "warn";
    stage = stageRaw || "lifecycle";
    title = "生命周期状态不可召回";
    summary = "该记忆处于非活跃（失效、合并或停用）状态，已被生命周期校验拦截。";
  } else if (lower === "archived" || lower.indexOf("archived") >= 0) {
    cat = "policy";
    catLabel = "策略拦截";
    tone = "warn";
    stage = stageRaw || "lifecycle";
    title = "记忆已归档";
    summary = "已归档记忆保存在历史库中，不参与常规对话召回。";
  } else if (lower.indexOf("pending_review") >= 0) {
    cat = "policy";
    catLabel = "策略拦截";
    tone = "warn";
    stage = stageRaw || "visibility";
    title = "待审阅记忆暂未放行";
    summary = "系统已开启「隐藏待审阅记忆」，需在审阅后才会进入对话召回。";
  } else if (lower.indexOf("sensitivity=restricted") >= 0 || lower === "internal") {
    cat = "policy";
    catLabel = "策略拦截";
    tone = "warn";
    stage = stageRaw || "lifecycle";
    title = "内部或受限记忆";
    summary = "该条目标记为系统内部或受限敏感级别，不会直接注入回复上下文。";
  } else if (lower.indexOf("profile_state_missing") >= 0) {
    cat = "policy";
    catLabel = "策略拦截";
    tone = "warn";
    stage = stageRaw || "scoring";
    title = "画像状态上下文缺失";
    summary = "当前会话缺少匹配的用户画像状态信息，该画像类候选被跳过。";
  } else if (lower.indexOf("placeholder_memory") >= 0 || lower.indexOf("raw_event_disabled") >= 0) {
    cat = "policy";
    catLabel = "策略拦截";
    tone = "warn";
    stage = stageRaw || "visibility";
    title = lower.indexOf("placeholder") >= 0 ? "占位记忆跳过" : "原始事件不直接召回";
    summary = "该条目属于内部占位符或未摘要原始事件，不会作为长期记忆直接注入。";
  } else if (lower.indexOf("slot_capped") >= 0) {
    cat = "policy";
    catLabel = "策略拦截";
    tone = "warn";
    stage = stageRaw || "scoring";
    title = "分槽配额已满";
    summary = "对应记忆分槽已达到本轮上限，同槽较低分候选被编排截断。";
  } else if (lower.indexOf("dedup") >= 0) {
    cat = "policy";
    catLabel = "策略拦截";
    tone = "warn";
    stage = stageRaw || "scoring";
    title = "内容重复已去重";
    summary = "与更高分命中记忆内容高度重复，已由去重机制合并折叠。";
  } else if (lower.indexOf("low_score") >= 0) {
    cat = "policy";
    catLabel = "策略拦截";
    tone = "warn";
    stage = stageRaw || "scoring";
    title = "综合得分低于阈值";
    summary = "综合词面匹配、语义相似度与时间衰减后，最终得分未达到入选门槛。";
  } else if (lower.indexOf("graph") >= 0 || lower.indexOf("livingmemory") >= 0) {
    cat = "policy";
    catLabel = "策略拦截";
    tone = "warn";
    stage = stageRaw || "scoring";
    title = "图谱相关性守卫拦截";
    summary = "导入的图谱/外部记忆未达到额外的相关性守卫要求，已被过滤。";
  }

  return {
    cat,
    label: catLabel,
    tone,
    showAclLink,
    stage,
    stageLabel: MICRO_STAGE_LABELS[stage] || "召回过滤",
    title,
    summary,
    hint,
    rawCode: raw || explicitCode,
  };
}

function classifyMicroBlockedReason(rawReason, item) {
  const explained = explainMicroBlockedRule(rawReason, item);
  return {
    cat: explained.cat,
    label: explained.label,
    tone: explained.tone,
    showAclLink: explained.showAclLink,
  };
}

function parseMicroPrefilterBreakdown(rawReason, item) {
  const obj = item && typeof item === "object" ? item : {};
  const raw = compact(rawReason || obj.reason);
  const totalMatch = /^prefiltered_out_of_search_range:(\d+)/i.exec(raw);
  let total = totalMatch ? int(totalMatch[1]) : 0;
  let pairs = [];

  if (Array.isArray(obj.breakdown) && obj.breakdown.length) {
    pairs = obj.breakdown
      .map((entry) => ({
        code: compact(entry && (entry.code || entry.reason)),
        count: int(entry && entry.count),
        indexedCount: entry && entry.indexed_count !== undefined ? int(entry.indexed_count) : null,
        drillable: entry && entry.drillable !== undefined ? Boolean(entry.drillable) : null,
        remediationCategory: compact(entry && entry.remediation_category),
      }))
      .filter((entry) => entry.code && entry.count > 0);
  } else if (raw.indexOf(";") >= 0) {
    const tail = raw.slice(raw.indexOf(";") + 1);
    pairs = tail
      .split(/[;,]/)
      .map((part) => compact(part))
      .filter(Boolean)
      .map((part) => {
        const idx = part.lastIndexOf(":");
        if (idx <= 0) return { code: part, count: 0, indexedCount: null, drillable: null, remediationCategory: "" };
        const count = int(part.slice(idx + 1));
        return { code: compact(part.slice(0, idx)), count, indexedCount: null, drillable: null, remediationCategory: "" };
      })
      .filter((entry) => entry.code);
  }

  if (!total && pairs.length) {
    total = pairs.reduce((sum, entry) => sum + int(entry.count), 0);
  }

  return {
    total,
    items: pairs.map((entry) => ({
      code: entry.code,
      count: entry.count,
      indexedCount: entry.indexedCount,
      drillable: entry.drillable,
      remediationCategory: entry.remediationCategory,
      explained: explainMicroBlockedRule(entry.code),
    })),
  };
}

function highlightMicroExcerpt(text, query) {
  const source = String(text || "");
  const q = compact(query);
  if (!source || !q) return esc(source);
  const tokens = Array.from(
    new Set(
      (q.match(/[A-Za-z0-9_]{2,}|[\u4e00-\u9fff]{2,}/g) || [])
        .map((t) => t.trim())
        .filter((t) => t.length >= 2)
    )
  )
    .sort((a, b) => b.length - a.length)
    .slice(0, 6);
  if (!tokens.length) return esc(source);
  const escapedTokens = tokens.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  const re = new RegExp("(" + escapedTokens.join("|") + ")", "gi");
  let out = "";
  let last = 0;
  let match;
  while ((match = re.exec(source)) !== null) {
    if (match.index > last) out += esc(source.slice(last, match.index));
    out += "<mark>" + esc(match[0]) + "</mark>";
    last = match.index + match[0].length;
    if (match[0].length === 0) re.lastIndex += 1;
  }
  if (last < source.length) out += esc(source.slice(last));
  return out;
}

function isMicroSyntheticBucket(b) {
  if (!b || typeof b !== "object") return false;
  const tid = compact(b.target_id).toLowerCase();
  const sess = compact(b.sample_session_id).toLowerCase();
  const cat = compact(b.window_category).toLowerCase();
  return (
    cat === "bot_personal_archive" ||
    cat === "companion_bridge" ||
    tid.indexOf("bot_personal:") === 0 ||
    tid.indexOf("private_companion") === 0 ||
    tid.indexOf("together_companion") === 0 ||
    sess.indexOf("bot_personal:") === 0 ||
    sess.indexOf("private_companion") === 0 ||
    sess.indexOf("together_companion") === 0
  );
}

function isMicroWebchatBucket(b) {
  if (!b || typeof b !== "object" || isMicroSyntheticBucket(b)) return false;
  const tid = compact(b.target_id).toLowerCase();
  const sess = compact(b.sample_session_id).toLowerCase();
  const kind = compact(b.target_kind).toLowerCase();
  return (
    kind === "webchat" ||
    tid.indexOf("webchat!") >= 0 ||
    tid.indexOf("webchat:") === 0 ||
    sess.indexOf("webchat:") === 0 ||
    sess.indexOf("webchat!") >= 0
  );
}

function hasExternalRealMicroBucket(list) {
  return list.some((b) => {
    if (!b || typeof b !== "object") return false;
    const sc = compact(b.scope).toLowerCase();
    if (sc !== "private" && sc !== "group") return false;
    const tid = compact(b.target_id);
    if (!tid || isMicroSyntheticBucket(b) || isMicroWebchatBucket(b)) return false;
    if (/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(tid)) return false;
    if (typeof b.is_system === "boolean") return !b.is_system;
    return true;
  });
}

function formatMicroWebchatLabel(b) {
  const tid = compact(b && b.target_id);
  const rawLabel = compact((b && (b.display_name || b.target_name || b.label)) || "");
  if (rawLabel && rawLabel !== tid && rawLabel.toLowerCase().indexOf("webchat!") !== 0 && rawLabel.indexOf("网页对话 · ") !== 0) {
    return rawLabel;
  }
  const idx = tid.toLowerCase().indexOf("webchat!");
  if (idx >= 0) {
    const parts = tid.slice(idx + 8).split("!");
    const userPart = compact(parts[0]);
    if (userPart) return "WebChat · " + userPart;
  }
  return tid;
}

function microBucketSuggestions(scope) {
  const list = Array.isArray(state.buckets) ? state.buckets : [];
  const hasExternal = hasExternalRealMicroBucket(list);
  const seen = new Set();
  const options = [];
  list.forEach((b) => {
    if (!b || compact(b.scope).toLowerCase() !== scope) return;
    const tid = compact(b.target_id);
    if (!tid || seen.has(tid)) return;
    if (isMicroSyntheticBucket(b)) return;
    if (isMicroWebchatBucket(b)) {
      const explicitPromoted =
        b.webchat_bound === true ||
        b.is_system === false ||
        (compact(b.window_category).toLowerCase() === "private" && b.is_system !== true);
      const activeCount = b.memory_count === undefined || Number(b.memory_count) > 0;
      if (hasExternal) {
        if (!explicitPromoted) return;
      } else if (!explicitPromoted && !activeCount) {
        return;
      }
    } else if (b.is_system === true) {
      return;
    }
    seen.add(tid);
    const label = isMicroWebchatBucket(b)
      ? formatMicroWebchatLabel(b)
      : compact(b.display_name || b.target_name || b.label);
    options.push({ id: tid, label: label && label !== tid ? label + " (" + tid + ")" : tid });
  });
  return options.slice(0, 30);
}

function microBotSuggestions() {
  const rawList = Array.isArray(state.bots) && state.bots.length
    ? state.bots
    : Object.keys((state.stats && state.stats.by_owner_bot) || {}).map((key) => ({
        id: key === "<empty>" ? "" : key,
        name: "",
        count: int(((state.stats && state.stats.by_owner_bot) || {})[key]),
      }));
  const seen = new Set();
  const options = [];
  rawList.forEach((item) => {
    if (!item || typeof item !== "object") return;
    const id = compact(item.id);
    if (!id || id === "self" || seen.has(id)) return;
    seen.add(id);
    const name = compact(item.label || item.name);
    const count = int(item.count);
    const base = name && name !== id ? name + " (" + id + ")" : "Bot " + id;
    options.push({
      id,
      count,
      label: count > 0 ? base + " · " + count.toLocaleString("zh-CN") + " 条" : base,
    });
  });
  return options;
}

function microPersonaSuggestions() {
  const list = [];
  const seen = new Set();
  const push = (val) => {
    const clean = compact(val);
    if (!clean || clean === "legacy" || seen.has(clean)) return;
    seen.add(clean);
    list.push(clean);
  };
  push(state.activePersona);
  if (microResult && microResult.search_context) push(microResult.search_context.persona_id);
  return list;
}

function inferMicroRemCategory(ruleCode) {
  const lower = compact(ruleCode).toLowerCase();
  if (
    lower.indexOf("owner_bot_") === 0 ||
    lower.indexOf("other_bot_owner") === 0 ||
    lower.indexOf("ambiguous_bot_owner") === 0 ||
    lower.indexOf("persona_") === 0 ||
    lower.indexOf("acl_") === 0 ||
    lower.indexOf("topology_disabled") === 0 ||
    lower.indexOf("private_pair_") === 0 ||
    lower.indexOf("other_private_pair") === 0 ||
    lower.indexOf("other_person") === 0 ||
    lower.indexOf("other_group_public") === 0 ||
    lower.indexOf("other_platform") === 0 ||
    lower.indexOf("strict_session") === 0 ||
    lower.indexOf("scope_") === 0 ||
    lower.indexOf("time_window_filtered") === 0 ||
    lower.indexOf("not_visible") === 0 ||
    lower === "bot_self"
  ) {
    return "context";
  }
  if (
    lower.indexOf("validity=") === 0 ||
    lower.indexOf("archived") === 0 ||
    lower.indexOf("superseded") === 0 ||
    lower.indexOf("pending_review") === 0 ||
    lower.indexOf("raw_event_disabled") === 0 ||
    lower === "internal" ||
    lower.indexOf("sensitivity=") === 0 ||
    lower.indexOf("profile_state_") === 0 ||
    lower.indexOf("profile_review_") === 0 ||
    lower.indexOf("profile_quality_") === 0 ||
    lower.indexOf("mention_policy") === 0 ||
    lower.indexOf("avoid_unless_asked") === 0 ||
    lower.indexOf("tone_only") === 0
  ) {
    return "lifecycle";
  }
  return "ranking";
}

function renderMicroRemediationButtons(actions, item, ruleCode) {
  const list = Array.isArray(actions) ? actions : [];
  const memId = item && typeof item === "object" ? compact(item.id) : "";
  const code = compact(ruleCode || (item && item.rule_code) || (item && item.reason));
  if (!list.length) return "";
  return list
    .map((act) => {
      if (!act || typeof act !== "object") return "";
      const kind = compact(act.kind);
      const label = compact(act.label);
      if (!kind || !label) return "";
      const toneCls = act.tone === "primary" ? " is-primary" : " is-ghost";
      if (kind === "simulate_context") {
        const ctx = act.context && typeof act.context === "object" ? act.context : {};
        const scope = compact(ctx.scope || (item && item.scope)) || "all";
        const userId = compact(ctx.user_id || (item && item.user_id));
        const groupId = compact(ctx.group_id || (item && item.group_id));
        const botId = compact(ctx.bot_id || (item && item.owner_bot_id));
        const personaId = compact(ctx.persona_id || (item && item.persona_id));
        return (
          '<button class="micro-act-btn' + toneCls + '" type="button"' +
            ' data-micro-sim-scope="' + esc(scope) + '"' +
            ' data-micro-sim-user="' + esc(userId) + '"' +
            ' data-micro-sim-group="' + esc(groupId) + '"' +
            ' data-micro-sim-bot="' + esc(botId) + '"' +
            ' data-micro-sim-persona="' + esc(personaId) + '"' +
            (memId ? ' data-micro-sim-focus="' + esc(memId) + '"' : "") +
          ">" + esc(label) + "</button>"
        );
      }
      if (kind === "open_acl") {
        return '<button class="micro-act-btn' + toneCls + '" type="button" data-micro-go="acl">' + esc(label) + "</button>";
      }
      if (kind === "open_config") {
        const mod = compact(act.module_id);
        const field = compact(act.field_key);
        if (!mod) return "";
        return (
          '<button class="micro-act-btn' + toneCls + '" type="button"' +
            ' data-micro-cfg-mod="' + esc(mod) + '"' +
            (field ? ' data-micro-cfg-field="' + esc(field) + '"' : "") +
          ">" + esc(label) + "</button>"
        );
      }
      if (
        memId &&
        (kind === "reactivate" || kind === "promote_important" || kind === "allow_direct_mention")
      ) {
        return (
          '<button class="micro-act-btn' + toneCls + '" type="button"' +
            ' data-micro-remediate="' + esc(kind) + '"' +
            ' data-rem-id="' + esc(memId) + '"' +
            ' data-rem-code="' + esc(code) + '"' +
          ">" + esc(label) + "</button>"
        );
      }
      return "";
    })
    .filter(Boolean)
    .join("");
}

function renderMicroDrillItem(entry) {
  const item = entry && typeof entry === "object" ? entry : {};
  const memId = compact(item.id);
  const scopeRaw = compact(item.scope).toLowerCase();
  const scopeLabel = scopeRaw === "group" ? "群聊" : scopeRaw === "private" ? "私聊" : "";
  const memType = compact(item.memory_type);
  const typeText = TYPE_LABEL[memType] || memType;
  const ownerBot = compact(item.owner_bot_id);
  const personaId = compact(item.persona_id);
  const validity = compact(item.validity_status).toLowerCase();
  const durability = compact(item.durability).toLowerCase();
  const sensitivity = compact(item.sensitivity).toLowerCase();
  const mentionPolicy = compact(item.mention_policy).toLowerCase();
  const occurred = compact(item.occurred_at || item.created_at);
  const excerpt = compact(item.content) || ("记忆 ID：" + memId);
  const remBtns = renderMicroRemediationButtons(item.suggested_actions, item, item.rule_code);

  const pills = [
    typeText ? badge(typeText, "fact") : "",
    scopeLabel ? badge(scopeLabel, scopeRaw === "group" ? "group" : "private") : "",
    ownerBot ? '<span class="block-meta-chip is-mono">Bot ' + esc(clip(ownerBot, 20)) + "</span>" : "",
    personaId ? '<span class="block-meta-chip">人设 ' + esc(clip(personaId, 18)) + "</span>" : "",
    validity && validity !== "active" ? badge(VALIDITY_LABEL[validity] || validity, "warn") : "",
    durability === "pinned" ? badge("免衰减钉选", "ok") : "",
    sensitivity === "restricted" ? badge("受限", "danger") : "",
    mentionPolicy === "avoid_unless_asked" || mentionPolicy === "tone_only"
      ? badge("提及:" + mentionPolicy, "warn")
      : "",
    occurred ? '<span class="block-meta-chip is-mono">' + esc(fmtTime(occurred)) + "</span>" : "",
  ].filter(Boolean).join("");

  return (
    '<div class="micro-drill-item" data-drill-memory-id="' + esc(memId) + '">' +
      '<div class="micro-drill-item-top">' +
        '<div class="micro-drill-item-content">' + esc(clip(excerpt, 160)) + "</div>" +
        (memId
          ? '<button class="block-open-btn is-compact" type="button" data-memory="' + esc(memId) + '">查看详情 ›</button>'
          : "") +
      "</div>" +
      (pills ? '<div class="micro-drill-item-meta">' + pills + "</div>" : "") +
      (remBtns ? '<div class="micro-drill-item-actions">' + remBtns + "</div>" : "") +
      '<div class="micro-drill-item-status" hidden></div>' +
    "</div>"
  );
}

function renderMicroDrillBoxHtml(code, count, searchId, opts) {
  const cfg = opts && typeof opts === "object" ? opts : {};
  const countText = count > 0 ? count.toLocaleString("zh-CN") + " 条" : "";
  const cat = cfg.category || inferMicroRemCategory(code);
  const catMeta = MICRO_REM_CATEGORY_LABELS[cat] || MICRO_REM_CATEGORY_LABELS.ranking;
  const explained = cfg.explained || explainMicroBlockedRule(code);
  const canDrill = Boolean(searchId && cfg.drillable !== false);
  const cls = cfg.inlineMore ? "block-bd-drill is-inline-more" : "block-bd-drill";
  const summaryTitle = cfg.inlineMore
    ? "展开查看全部同类排除记忆"
    : explained.title;
  return (
    '<details class="' + cls + '"' +
      ' data-drill-code="' + esc(code) + '"' +
      ' data-drill-count="' + int(count) + '"' +
      ' data-drill-search-id="' + esc(searchId || "") + '"' +
      (canDrill ? ' data-drillable="1"' : ' data-drillable="0"') +
    ">" +
      '<summary class="block-bd-drill-summary">' +
        '<div class="block-bd-item-head">' +
          '<span class="block-bd-head-left">' +
            "<strong>" + esc(summaryTitle) + "</strong>" +
            (countText ? badge(countText, explained.tone) : "") +
            (!cfg.inlineMore ? badge(catMeta.label, catMeta.tone) : "") +
          "</span>" +
          '<span class="block-bd-cue">' + (canDrill ? "展开记忆明细 ▾" : "规则说明 ▾") + "</span>" +
        "</div>" +
        (!cfg.inlineMore
          ? '<div class="block-bd-item-desc">' + esc(explained.summary) + "</div>"
          : "") +
      "</summary>" +
      '<div class="block-bd-drill-body">' +
        '<div class="block-bd-drill-code-row">' +
          '<code class="block-raw-code">' + esc(code) + "</code>" +
          (explained.hint ? '<span class="block-bd-drill-hint">💡 ' + esc(explained.hint) + "</span>" : "") +
        "</div>" +
        (canDrill
          ? '<div class="micro-drill-toolbar">' +
              '<input class="micro-drill-filter" type="search" data-drill-filter="' + esc(code) + '" placeholder="按关键词、记忆 ID、Bot 或会话筛选…" aria-label="筛选排除记忆" />' +
              '<span class="micro-drill-counter" data-drill-counter="' + esc(code) + '">展开后按需加载明细</span>' +
            "</div>" +
            '<div class="micro-drill-list" data-drill-list="' + esc(code) + '">' +
              '<div class="micro-drill-placeholder">点击展开即可分页查看实际被排除的记忆与一键修复选项。</div>' +
            "</div>" +
            '<div class="micro-drill-footer" data-drill-footer="' + esc(code) + '" hidden></div>'
          : '<div class="micro-drill-placeholder">本次快照未记录单条明细，点击上方「开始检索」可生成可下钻快照。</div>') +
      "</div>" +
    "</details>"
  );
}

function renderMicroFocusBanner(result) {
  const focus = result && result.focus_status && typeof result.focus_status === "object" ? result.focus_status : null;
  if (!focus || !compact(focus.memory_id)) return "";
  const mid = compact(focus.memory_id);
  const outcome = compact(focus.outcome);
  if (outcome === "hit") {
    return (
      '<div class="micro-focus-banner is-ok">' +
        '<div class="micro-focus-main">' +
          "<strong>🎯 目标记忆已命中</strong>" +
          "<span>排名第 #" + int(focus.rank) + " · 综合召回得分 " + esc(num(focus.score)) + "</span>" +
        "</div>" +
        '<div class="micro-focus-actions">' +
          '<button class="micro-act-btn is-primary" type="button" data-memory="' + esc(mid) + '">查看完整记忆 ›</button>' +
          '<button class="micro-act-btn is-ghost" type="button" id="microClearFocusBtn">清除聚焦</button>' +
        "</div>" +
      "</div>"
    );
  }
  const focusItem = focus.item && typeof focus.item === "object" ? focus.item : null;
  const explained = outcome === "blocked" ? explainMicroBlockedRule(focus.reason || focus.rule_code, focus) : null;
  const remBtns = focusItem ? renderMicroRemediationButtons(focusItem.suggested_actions, focusItem, focus.rule_code) : "";
  const headline = outcome === "blocked"
    ? "🎯 目标记忆被拦截：" + (explained ? explained.title : compact(focus.rule_code))
    : "🎯 目标记忆未进入本次召回候选集";
  const desc = outcome === "blocked" && explained
    ? explained.summary
    : "该记忆可能归属于其他机器人/会话，或当前提问词面与语义相关度偏低。可一键按该记忆上下文重新模拟或提升重要度。";
  return (
    '<div class="micro-focus-banner is-warn">' +
      '<div class="micro-focus-main">' +
        "<strong>" + esc(headline) + "</strong>" +
        "<span>" + esc(desc) + "</span>" +
      "</div>" +
      '<div class="micro-focus-actions">' +
        remBtns +
        '<button class="micro-act-btn is-ghost" type="button" data-memory="' + esc(mid) + '">查看完整记忆 ›</button>' +
        '<button class="micro-act-btn is-ghost" type="button" id="microClearFocusBtn">清除聚焦</button>' +
      "</div>" +
    "</div>"
  );
}

function renderMicroRemediationBanner() {
  const rec = microState.lastRemediation;
  if (!rec || !compact(rec.id)) return "";
  return (
    '<div class="micro-rem-banner" id="microRemBanner">' +
      '<div class="micro-rem-banner-main">' +
        "<strong>✅ " + esc(compact(rec.summary) || "已修复记忆") + "</strong>" +
        (rec.title ? "<span>" + esc(rec.title) + "</span>" : "") +
      "</div>" +
      '<div class="micro-rem-banner-actions">' +
        '<button class="micro-act-btn is-primary" type="button" id="microRerunAfterFixBtn">重新运行本次模拟</button>' +
        (rec.previousState
          ? '<button class="micro-act-btn is-ghost" type="button" id="microUndoFixBtn">撤销刚才修改</button>'
          : "") +
        '<button class="micro-act-btn is-ghost" type="button" id="microDismissFixBtn">关闭提示</button>' +
      "</div>" +
    "</div>"
  );
}

function renderMicroBlockedCard(item, opts) {
  const options = opts && typeof opts === "object" ? opts : {};
  const searchId = compact(options.searchId || (microResult && microResult.search_id));
  const isObj = typeof item === "object" && item !== null;
  const rawText = typeof item === "string"
    ? item
    : compact(item.reason) || compact(item.rule_code) || compact(item.memory_type) || jsonPreview(item);
  const memId = isObj ? compact(item.id) : "";
  const fullContent = isObj ? compact(item.content) || compact(item.title) : "";
  const explained = explainMicroBlockedRule(rawText, isObj ? item : null);
  const lowerRaw = rawText.toLowerCase();
  const isPrefilterAgg = !memId && (
    lowerRaw.indexOf("prefiltered_out_of_search_range") === 0 ||
    lowerRaw.indexOf("time_window_filtered") === 0
  );

  if (isPrefilterAgg) {
    const parsed = parseMicroPrefilterBreakdown(rawText, item);
    const hasCtxMissing = parsed.items.some(
      (entry) =>
        entry.code.toLowerCase().indexOf("owner_bot_context_missing") >= 0 ||
        entry.code.toLowerCase().indexOf("persona_context_missing") >= 0
    );
    const topChips = parsed.items
      .slice(0, 3)
      .map(
        (entry) =>
          '<span class="block-bd-chip" title="' + esc(entry.code) + '">' +
            esc(entry.explained.title) +
            (entry.count > 0 ? " <b>" + entry.count.toLocaleString("zh-CN") + "</b>" : "") +
          "</span>"
      )
      .join("");
    const breakdownList = parsed.items.length
      ? '<div class="block-bd-list">' +
          parsed.items
            .map((entry) =>
              renderMicroDrillBoxHtml(entry.code, entry.count, searchId, {
                explained: entry.explained,
                category: entry.remediationCategory || inferMicroRemCategory(entry.code),
                drillable: entry.drillable !== null ? entry.drillable : Boolean(searchId),
              })
            )
            .join("") +
        "</div>"
      : "";
    return (
      '<details class="block-row is-expandable is-aggregate" data-block-cat="' + explained.cat + '">' +
        '<summary class="block-row-summary">' +
          '<div class="block-row-top">' +
            '<span class="block-row-badges">' +
              badge(explained.label, explained.tone) +
              '<span class="block-row-rule-title">' + esc(explained.title) + "</span>" +
            "</span>" +
            '<span class="block-expand-cue">查看原因明细 ▾</span>' +
          "</div>" +
          (topChips ? '<div class="block-bd-chips">' + topChips + "</div>" : "") +
        "</summary>" +
        '<div class="block-row-detail">' +
          '<p class="block-detail-desc">' + esc(explained.summary) + "</p>" +
          breakdownList +
          (hasCtxMissing
            ? '<div class="block-detail-hint">💡 如需检索特定机器人或人设的记忆，可展开上方任意原因桶点击「按此记忆上下文重新模拟」，或在「召回控制台」选择对应「机器人 (Bot)」/「人设」后重新检索。</div>'
            : "") +
          '<div class="block-detail-meta">' +
            '<span class="block-meta-chip">阶段：' + esc(explained.stageLabel) + "</span>" +
            '<code class="block-raw-code" title="原始规则码">' + esc(clip(explained.rawCode, 140)) + "</code>" +
          "</div>" +
        "</div>" +
      "</details>"
    );
  }

  const previewText = fullContent ? clip(fullContent, 92) : memId ? "记忆 ID：" + memId : "";
  const scopeRaw = isObj ? compact(item.scope).toLowerCase() : "";
  const scopeLabel = scopeRaw === "group" ? "群聊" : scopeRaw === "private" ? "私聊" : scopeRaw;
  const memType = isObj ? compact(item.memory_type) : "";
  const occurred = isObj ? compact(item.occurred_at) : "";
  const vecScore = isObj && item.vector_score !== undefined && item.vector_score !== null && Number.isFinite(Number(item.vector_score))
    ? Number(item.vector_score)
    : null;
  const kwHits = isObj && item.keyword_hits !== undefined && item.keyword_hits !== null ? int(item.keyword_hits) : null;
  const kwTotal = isObj && item.keyword_total !== undefined && item.keyword_total !== null ? int(item.keyword_total) : null;
  const ruleCode = isObj ? compact(item.rule_code) || explained.rawCode : explained.rawCode;
  const indexedCount = isObj && item.indexed_count ? int(item.indexed_count) : 0;
  const remBtns = isObj ? renderMicroRemediationButtons(item.suggested_actions, item, ruleCode) : "";

  const metaChips = [
    '<span class="block-meta-chip">阶段：' + esc(explained.stageLabel) + "</span>",
    scopeLabel ? '<span class="block-meta-chip">范围：' + esc(scopeLabel) + "</span>" : "",
    memType ? '<span class="block-meta-chip">类型：' + esc(memType) + "</span>" : "",
    vecScore !== null ? '<span class="block-meta-chip is-mono">向量分 ' + esc(vecScore.toFixed(3)) + "</span>" : "",
    kwHits !== null && kwTotal !== null ? '<span class="block-meta-chip is-mono">词面 ' + kwHits + "/" + kwTotal + "</span>" : "",
    occurred ? '<span class="block-meta-chip is-mono">' + esc(fmtTime(occurred)) + "</span>" : "",
  ].filter(Boolean).join("");

  const inlineMoreDrill = searchId && indexedCount > 1 && ruleCode
    ? renderMicroDrillBoxHtml(ruleCode, indexedCount, searchId, {
        explained,
        category: (isObj && compact(item.remediation_category)) || inferMicroRemCategory(ruleCode),
        drillable: true,
        inlineMore: true,
      })
    : "";

  return (
    '<details class="block-row is-expandable" data-block-cat="' + explained.cat + '"' + (memId ? ' data-block-id="' + esc(memId) + '"' : "") + ">" +
      '<summary class="block-row-summary">' +
        '<div class="block-row-top">' +
          '<span class="block-row-badges">' +
            badge(explained.label, explained.tone) +
            '<span class="block-row-rule-title" title="' + esc(explained.rawCode) + '">' + esc(explained.title) + "</span>" +
          "</span>" +
          '<span class="block-row-top-right">' +
            (explained.showAclLink
              ? '<button class="block-acl-link" type="button" data-micro-go="acl">去权限拓扑调整 ›</button>'
              : "") +
            '<span class="block-expand-cue">详情 ▾</span>' +
          "</span>" +
        "</div>" +
        (previewText ? '<div class="block-row-title">' + esc(previewText) + "</div>" : "") +
      "</summary>" +
      '<div class="block-row-detail">' +
        '<p class="block-detail-desc">' + esc(explained.summary) + "</p>" +
        (explained.hint ? '<div class="block-detail-hint">💡 ' + esc(explained.hint) + "</div>" : "") +
        (fullContent ? '<div class="block-detail-excerpt">' + esc(fullContent) + "</div>" : "") +
        '<div class="block-detail-meta">' +
          metaChips +
          (explained.rawCode ? '<code class="block-raw-code" title="原始规则码">' + esc(explained.rawCode) + "</code>" : "") +
        "</div>" +
        (memId || remBtns || explained.showAclLink
          ? '<div class="block-detail-actions">' +
              (memId
                ? '<button class="block-open-btn" type="button" data-memory="' + esc(memId) + '">查看完整记忆 ›</button>'
                : "") +
              remBtns +
              (!remBtns && explained.showAclLink
                ? '<button class="block-acl-link" type="button" data-micro-go="acl">去权限拓扑调整 ›</button>'
                : "") +
            "</div>"
          : "") +
        inlineMoreDrill +
      "</div>" +
    "</details>"
  );
}

function renderMicroLiveTracesHtml(traces, activeFilter, available) {
  const lab = typeof getMicroscopeLab === "function" ? getMicroscopeLab() : null;
  return lab && typeof lab.renderMicroLiveTracesHtml === "function"
    ? lab.renderMicroLiveTracesHtml(traces, activeFilter, available)
    : "";
}

defineView("microscope", {
  title: "记忆显微镜",
  navLabel: "记忆显微镜",
  eyebrow: "Insight · Microscope",
  hint: "模拟一次真实召回：看哪些记忆被选中、拿到多少分，以及哪些被过滤掉",
  primaryFocusSelector: "#microConsoleCard, .micro-console-card, .card",
  async load(_opts, reqCtx) {
    const reqOpts = reqCtx && reqCtx.signal ? { signal: reqCtx.signal } : undefined;
    if (!Array.isArray(state.bots) && typeof apiTry === "function" && typeof apiGet === "function") {
      const botPayload = await apiTry(() => apiGet("/bots", reqOpts), { bots: [], persona: "" });
      state.bots = Array.isArray(botPayload && botPayload.bots) ? botPayload.bots : [];
      if (botPayload && compact(botPayload.persona)) {
        state.activePersona = compact(botPayload.persona);
      }
    }
    return {
      result: microResult,
      form: microState,
      liveTraces: microState.liveTraces,
      liveTracesAvailable: microState.liveTracesAvailable,
      liveTraceFilter: microState.liveTraceFilter,
    };
  },
  render(data) {
    const form = data.form || microState;
    const result = data.result;
    const currentScope = form.scope === "private" || form.scope === "group" ? form.scope : "all";
    const currentTopK = int(form.topK || 8) || 8;
    const currentBotId = compact(form.botId);
    const currentPersonaId = compact(form.personaId);
    const scopeChoices = [
      ["all", "全部可检索记忆（管理检索）"],
      ["private", "指定私聊窗口"],
      ["group", "指定群聊窗口"],
    ];
    const scopeShort = {
      all: "全部可检索",
      private: "指定私聊",
      group: "指定群聊",
    };

    const userSuggestions = microBucketSuggestions("private");
    const groupSuggestions = microBucketSuggestions("group");
    const botSuggestions = microBotSuggestions();
    const personaSuggestions = microPersonaSuggestions();

    const userDatalist = userSuggestions.length
      ? '<datalist id="microUserOptions">' +
        userSuggestions.map((item) => '<option value="' + esc(item.id) + '" label="' + esc(item.label) + '"></option>').join("") +
        "</datalist>"
      : "";
    const groupDatalist = groupSuggestions.length
      ? '<datalist id="microGroupOptions">' +
        groupSuggestions.map((item) => '<option value="' + esc(item.id) + '" label="' + esc(item.label) + '"></option>').join("") +
        "</datalist>"
      : "";
    const personaDatalist = personaSuggestions.length
      ? '<datalist id="microPersonaOptions">' +
        personaSuggestions.map((name) => '<option value="' + esc(name) + '"></option>').join("") +
        "</datalist>"
      : "";

    const botDefaultLabel = currentScope === "all" ? "全部机器人（不限）" : "自动识别当前机器人";
    const hasCurrentBotInList = !currentBotId || botSuggestions.some((b) => b.id === currentBotId);
    const botOptionsHtml =
      '<option value=""' + (!currentBotId ? " selected" : "") + ">" + esc(botDefaultLabel) + "</option>" +
      botSuggestions
        .map(
          (b) =>
            '<option value="' + esc(b.id) + '"' + (currentBotId === b.id ? " selected" : "") + ">" +
              esc(b.label) +
            "</option>"
        )
        .join("") +
      (!hasCurrentBotInList
        ? '<option value="' + esc(currentBotId) + '" selected>' + esc(currentBotId) + "</option>"
        : "");

    const examplesRow = !compact(form.query)
      ? '<div class="micro-examples">' +
        '<span class="micro-examples-label">试试示例：</span>' +
        MICRO_EXAMPLE_QUERIES.map(
          (text) => '<button class="micro-example-chip" type="button" data-micro-example="' + esc(text) + '">' + esc(text) + "</button>"
        ).join("") +
        "</div>"
      : "";

    let telemetryHtml = "";
    let modeNoteHtml = "";
    let hits =
      '<div class="micro-empty">' +
        '<span class="micro-empty-icon" aria-hidden="true">🔬</span>' +
        "<strong>还没有检索结果</strong>" +
        "<p>在上方输入一句模拟提问（或点一个示例词），即可观察每条记忆的命中得分、分槽归属与排序依据。</p>" +
      "</div>";
    let blocked =
      '<div class="micro-empty">' +
        '<span class="micro-empty-icon is-ok" aria-hidden="true">🛡️</span>' +
        "<strong>暂无过滤记录</strong>" +
        "<p>召回过程中被 ACL 隔离、作用域过滤或策略拦截的候选记忆会按中文规则说明整理在这里，点击可展开详情并查看完整记忆。</p>" +
      "</div>";
    let hitSubtitle = "待运行 · 尚未执行模拟检索";
    let blockedSubtitle = "被拦截的候选记忆与中文规则诊断";

    if (result) {
      const rows = Array.isArray(result.results) ? result.results : [];
      const blockedRows = Array.isArray(result.blocked) ? result.blocked : [];
      const maxScore = rows.reduce((mx, m) => Math.max(mx, Number(m && m.score) || 0), 0) || 1;
      hitSubtitle = rows.length
        ? "命中 " + rows.length + " 条 · 点击任意条目查看完整记忆详情"
        : "本次检索命中 0 条";

      hits = rows.length
        ? rows
            .map((memory, index) => {
              const tone = memoryTone(memory);
              const scoreVal = Number(memory && memory.score) || 0;
              const pct = Math.max(8, Math.min(100, Math.round((scoreVal / maxScore) * 100)));
              const scopeText = compact(memory.scope) === "group" ? "群聊" : compact(memory.scope) === "private" ? "私聊" : compact(memory.scope);
              const visLabel = VISIBILITY_LABEL[compact(memory.visibility)] || compact(memory.visibility) || "-";
              const rawReason = compact(memory.reason);
              const breakdownHtml = renderMicroScoreBreakdownHtml(memory);
              return (
                '<div class="hit-wrap">' +
                  '<button class="hit" type="button" data-memory="' + esc(memory.id) + '" data-rank="' + (index + 1) + '">' +
                    '<span class="hit-rank">' + (index + 1) + "</span>" +
                    '<span class="hit-main">' +
                      '<span class="hit-head">' +
                        '<span class="hit-content">' + highlightMicroExcerpt(clip(memoryTitle(memory), 140), form.query) + "</span>" +
                        '<span class="hit-score-wrap" title="综合召回得分 ' + esc(num(memory.score)) + '">' +
                          '<span class="hit-score">' + esc(num(memory.score)) + "</span>" +
                          '<span class="hit-meter"><i style="width:' + pct + '%"></i></span>' +
                        "</span>" +
                      "</span>" +
                      breakdownHtml +
                      '<span class="hit-meta">' +
                        badge(typeLabel(memory), tone || "fact") +
                        (scopeText ? badge(scopeText, compact(memory.scope) === "group" ? "group" : "private") : "") +
                        badge(visLabel) +
                        (rawReason ? '<span class="badge" title="' + esc(rawReason) + '">' + esc(clip(rawReason, 32)) + "</span>" : "") +
                        '<span class="hit-open-cue">查看详情 ›</span>' +
                      "</span>" +
                    "</span>" +
                  "</button>" +
                  '<button class="btn is-xs is-ghost hit-lineage-btn" type="button" data-lineage-memory="' + esc(memory.id) + '" title="查看原始对话 → 提炼事件 → 融合摘要的记忆血缘" aria-label="查看记忆血缘"><span aria-hidden="true">⊶</span><span>血缘</span></button>' +
                "</div>"
              );
            })
            .join("")
        : '<div class="micro-empty">' +
            '<span class="micro-empty-icon" aria-hidden="true">🔍</span>' +
            "<strong>没有召回任何记忆</strong>" +
            "<p>这句话在当前上下文中没有命中可见记忆，可展开右侧被拦截诊断排查具体规则，或调整范围/机器人/人设再试。</p>" +
          "</div>";

      blockedSubtitle = blockedRows.length
        ? "共记录 " + blockedRows.length + " 条拦截诊断 · 点击任意卡片展开规则详解"
        : "本次召回无拦截记录";

      if (blockedRows.length) {
        const counts = { acl: 0, scope: 0, policy: 0 };
        blockedRows.forEach((item) => {
          const text = typeof item === "string"
            ? item
            : compact(item && item.reason) || compact(item && item.rule_code) || compact(item && item.memory_type);
          const cls = classifyMicroBlockedReason(text, typeof item === "object" ? item : null);
          counts[cls.cat] += 1;
        });
        const searchId = compact(result.search_id);
        const renderedBlocked = blockedRows
          .slice(0, 16)
          .map((item) => renderMicroBlockedCard(item, { searchId }))
          .join("");
        const summaryChips =
          '<div class="micro-blocked-summary">' +
            (counts.acl ? badge("ACL 隔离 " + counts.acl, "danger") : "") +
            (counts.scope ? badge("作用域/前置筛选 " + counts.scope, "accent") : "") +
            (counts.policy ? badge("策略拦截 " + counts.policy, "warn") : "") +
          "</div>";
        const moreNote = blockedRows.length > 16
          ? '<div class="micro-blocked-more">已展示前 16 条，共 ' + blockedRows.length + " 条拦截记录</div>"
          : "";
        blocked = summaryChips + renderedBlocked + moreNote;
      } else {
        blocked =
          '<div class="micro-empty">' +
            '<span class="micro-empty-icon is-ok" aria-hidden="true">✅</span>' +
            "<strong>没有过滤记录</strong>" +
            "<p>本次模拟召回中，没有候选记忆被 ACL、作用域或策略拦截。</p>" +
          "</div>";
      }

      const info = result.retrieval || {};
      const slotCounts = info.slot_counts || {};
      const sctx = result.search_context || {};
      const modeText = compact(sctx.mode) || (currentScope === "all" ? "all" : "session");
      const effBot = compact(sctx.bot_id);
      const effPersona = compact(sctx.persona_id);
      const autoTag = sctx.auto_resolved ? " (自动)" : "";
      telemetryHtml =
        '<div class="micro-telemetry">' +
          '<div class="micro-telemetry-metrics">' +
            "<span>模式 <b>" + esc(modeText) + "</b></span>" +
            "<span>编排 <b>" + (info.orchestration_enabled ? "已启用" : "未启用") + "</b></span>" +
            "<span>Top K <b>" + int(info.top_k || currentTopK) + "</b></span>" +
            "<span>命中 <b>" + rows.length + " 条</b></span>" +
            "<span>过滤 <b>" + blockedRows.length + " 条</b></span>" +
            (effBot ? "<span>机器人 <b>" + esc(effBot) + esc(autoTag) + "</b></span>" : "") +
            (effPersona ? "<span>人设 <b>" + esc(effPersona) + esc(autoTag) + "</b></span>" : "") +
          "</div>" +
          (Object.keys(slotCounts).length || (info.capped_slots || []).length
            ? '<div class="micro-telemetry-slots">' +
                Object.keys(slotCounts).map((slot) => badge(slot + " " + int(slotCounts[slot]), "accent")).join("") +
                (info.capped_slots || []).map((slot) => badge("受限 " + slot, "warn")).join("") +
              "</div>"
            : "") +
        "</div>";
      modeNoteHtml =
        '<div class="micro-mode-note">' +
          "说明：<b>记忆显微镜</b> 模拟真实对话综合召回（多路召回 + 时间衰减 + 重排 + 槽位编排）；如需按纯向量余弦相似度直搜，可前往 <b>记忆星图 · 探针</b>。" +
        "</div>";
    }

    const atlasHighlightBtn =
      result && Array.isArray(result.results) && result.results.length
        ? '<button class="btn is-sm is-primary" type="button" id="microOpenAtlasBtn">在记忆星图中高亮本次命中</button>'
        : "";

    const consoleBody =
      '<div class="micro-console">' +
        '<div class="micro-prompt-row">' +
          '<div class="micro-prompt-box">' +
            '<textarea id="microQuery" rows="2" placeholder="输入一句模拟提问，例如：你最近记住我喜欢什么？ / 之前约好要做的事（Ctrl + Enter 快速检索）">' +
              esc(form.query) +
            "</textarea>" +
            examplesRow +
          "</div>" +
          '<div class="micro-prompt-actions">' +
            '<button class="btn is-primary" type="button" id="microRunBtn">开始检索</button>' +
            '<button class="btn is-ghost" type="button" id="microClearBtn">清空结果</button>' +
          "</div>" +
        "</div>" +
        '<div class="micro-params">' +
          '<div class="micro-param micro-scope-field">' +
            '<span class="micro-param-label">检索范围</span>' +
            '<div class="micro-scope-seg" role="radiogroup" aria-label="检索范围">' +
              scopeChoices
                .map(
                  (row) =>
                    '<button class="micro-scope-pill' + (currentScope === row[0] ? " is-active" : "") +
                    '" type="button" role="radio" aria-checked="' + (currentScope === row[0] ? "true" : "false") +
                    '" data-micro-scope="' + row[0] + '">' +
                      esc(scopeShort[row[0]] || row[1]) +
                    "</button>"
                )
                .join("") +
            "</div>" +
            '<select id="microScope" class="micro-scope-native" aria-label="检索范围选择">' +
              scopeChoices
                .map((row) => '<option value="' + row[0] + '"' + (currentScope === row[0] ? " selected" : "") + ">" + row[1] + "</option>")
                .join("") +
            "</select>" +
          "</div>" +
          '<label class="micro-param micro-id-field ' + (currentScope === "private" ? "is-active" : "is-muted") + '">' +
            '<span class="micro-param-label">用户 ID<span class="micro-param-req" data-req-for="private"' + (currentScope === "private" ? "" : " hidden") + '>私聊必填</span></span>' +
            '<input id="microUser" type="text" list="microUserOptions" value="' + esc(form.userId) + '" placeholder="' +
              (currentScope === "private" ? "输入或选择私聊用户 ID" : "切换「指定私聊」后填写") + '" />' +
          "</label>" +
          '<label class="micro-param micro-id-field ' + (currentScope === "group" ? "is-active" : "is-muted") + '">' +
            '<span class="micro-param-label">群 ID<span class="micro-param-req" data-req-for="group"' + (currentScope === "group" ? "" : " hidden") + '>群聊必填</span></span>' +
            '<input id="microGroup" type="text" list="microGroupOptions" value="' + esc(form.groupId) + '" placeholder="' +
              (currentScope === "group" ? "输入或选择群 ID" : "切换「指定群聊」后填写") + '" />' +
          "</label>" +
          '<label class="micro-param micro-bot-field">' +
            '<span class="micro-param-label">机器人 (Bot)</span>' +
            '<select id="microBot" aria-label="机器人选择">' + botOptionsHtml + "</select>" +
          "</label>" +
          '<label class="micro-param micro-persona-field">' +
            '<span class="micro-param-label">人设（可选）</span>' +
            '<input id="microPersona" type="text" list="microPersonaOptions" value="' + esc(currentPersonaId) + '" placeholder="' +
              (state.activePersona ? "默认不限，如：" + esc(state.activePersona) : "留空则不限人设") + '" />' +
          "</label>" +
          '<div class="micro-param micro-topk-field">' +
            '<span class="micro-param-label">召回条数</span>' +
            '<div class="micro-topk-row">' +
              '<input id="microTopK" class="micro-topk-input" type="number" min="1" max="50" value="' + currentTopK + '" aria-label="召回条数" />' +
              MICRO_TOPK_PRESETS.map(
                (n) =>
                  '<button class="micro-topk-step' + (currentTopK === n ? " is-active" : "") + '" type="button" data-micro-topk="' + n + '">' + n + "</button>"
              ).join("") +
            "</div>" +
          "</div>" +
        "</div>" +
        userDatalist +
        groupDatalist +
        personaDatalist +
        telemetryHtml +
        modeNoteHtml +
      "</div>";

    const focusBannerHtml = result ? renderMicroFocusBanner(result) : "";
    const remBannerHtml = renderMicroRemediationBanner();
    const waterfallHtml = result ? renderMicroWaterfallHtml(result) : "";
    const liveTracesList = Array.isArray(data.liveTraces) ? data.liveTraces : microState.liveTraces;
    const liveTracesAvail = data.liveTracesAvailable !== undefined ? data.liveTracesAvailable : microState.liveTracesAvailable;
    const liveTraceFilter = data.liveTraceFilter || microState.liveTraceFilter || "all";
    const liveTracesHtml = renderMicroLiveTracesHtml(liveTracesList, liveTraceFilter, liveTracesAvail);

    return (
      '<div class="micro-lab">' +
        '<div id="microConsoleCard">' +
        card(
          "召回控制台",
          "模拟一次真实提问 · 观察评分、槽位编排与权限拦截链路",
          consoleBody,
          badge("Ctrl + Enter 快速检索", ""),
          "micro-console-card"
        ) +
        "</div>" +
        liveTracesHtml +
        remBannerHtml +
        focusBannerHtml +
        waterfallHtml +
        '<div class="micro-grid">' +
          card("命中记忆", hitSubtitle, '<div class="micro-pane-body">' + hits + "</div>", atlasHighlightBtn, "micro-results-card") +
          card("过滤原因 · 被拦截诊断", blockedSubtitle, '<div class="micro-pane-body">' + blocked + "</div>", "", "micro-blocked-card") +
        "</div>" +
      "</div>"
    );
  },
  mount(node) {
    const botSel = $("#microBot", node);
    const personaInput = $("#microPersona", node);

    const syncScopeUi = (nextScope) => {
      const scopeSel = $("#microScope", node);
      if (scopeSel && scopeSel.value !== nextScope) scopeSel.value = nextScope;
      microState.scope = nextScope;
      $$("[data-micro-scope]", node).forEach((btn) => {
        const active = btn.dataset.microScope === nextScope;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-checked", active ? "true" : "false");
      });
      const userInput = $("#microUser", node);
      const groupInput = $("#microGroup", node);
      const userField = userInput && userInput.closest(".micro-id-field");
      const groupField = groupInput && groupInput.closest(".micro-id-field");
      if (userField) {
        userField.classList.toggle("is-active", nextScope === "private");
        userField.classList.toggle("is-muted", nextScope !== "private");
      }
      if (groupField) {
        groupField.classList.toggle("is-active", nextScope === "group");
        groupField.classList.toggle("is-muted", nextScope !== "group");
      }
      if (userInput) {
        userInput.placeholder = nextScope === "private" ? "输入或选择私聊用户 ID" : "切换「指定私聊」后填写";
      }
      if (groupInput) {
        groupInput.placeholder = nextScope === "group" ? "输入或选择群 ID" : "切换「指定群聊」后填写";
      }
      $$("[data-req-for]", node).forEach((badgeEl) => {
        badgeEl.hidden = badgeEl.dataset.reqFor !== nextScope;
      });
      if (botSel) {
        const firstOpt = botSel.options && botSel.options[0];
        if (firstOpt && firstOpt.value === "") {
          firstOpt.textContent = nextScope === "all" ? "全部机器人（不限）" : "自动识别当前机器人";
        }
        if (nextScope === "all") {
          if (!microState.botExplicit) {
            microState.botId = "";
            botSel.value = "";
          }
        } else if (!microState.botExplicit && !microState.botId) {
          const suggestions = microBotSuggestions();
          if (suggestions.length) {
            microState.botId = suggestions[0].id;
            botSel.value = suggestions[0].id;
          }
        }
      }
      if (personaInput) {
        if (nextScope === "all") {
          if (!microState.personaExplicit) {
            microState.personaId = "";
            personaInput.value = "";
          }
        } else if (!microState.personaExplicit && !microState.personaId && compact(state.activePersona)) {
          microState.personaId = compact(state.activePersona);
          personaInput.value = microState.personaId;
        }
      }
    };

    const run = async () => {
      microState.query = $("#microQuery", node).value.trim();
      microState.scope = $("#microScope", node).value;
      microState.userId = $("#microUser", node).value.trim();
      microState.groupId = $("#microGroup", node).value.trim();
      microState.botId = botSel ? botSel.value.trim() : microState.botId;
      microState.personaId = personaInput ? personaInput.value.trim() : microState.personaId;
      microState.topK = Math.max(1, Math.min(50, int($("#microTopK", node).value) || 8));
      if (!microState.query) {
        toast("请先输入一句模拟提问", "error");
        return;
      }
      if (microState.scope === "private" && !microState.userId) {
        toast("指定私聊窗口时请先填写用户 ID", "error");
        $("#microUser", node).focus();
        return;
      }
      if (microState.scope === "group" && !microState.groupId) {
        toast("指定群聊窗口时请先填写群 ID", "error");
        $("#microGroup", node).focus();
        return;
      }
      try {
        await withBusy("正在召回…", async () => {
          const searchBody = {
            query: microState.query,
            scope: microState.scope === "all" ? "unknown" : microState.scope,
            user_id: microState.scope === "private" ? microState.userId : "",
            group_id: microState.scope === "group" ? microState.groupId : "",
            bot_id: microState.botId,
            persona_id: microState.personaId,
            top_k: microState.topK,
            context_mode: microState.scope === "all" ? "all" : "session",
          };
          if (compact(microState.focusMemoryId)) {
            searchBody.focus_memory_id = compact(microState.focusMemoryId);
          }
          microState.drillCache = {};
          microResult = await apiPost("/search", searchBody);
          toast("召回完成", "ok");
          go("microscope", { inPlace: true });
        });
      } catch (error) {
        toast("召回测试失败：" + ((error && error.message) || "请稍后重试"), "error");
      }
    };

    const runUndoRemediation = async (undoRec) => {
      const rec = undoRec || microState.lastRemediation;
      if (!rec || !compact(rec.id) || !rec.previousState) return;
      try {
        await withBusy("正在撤销修改…", async () => {
          const res = await apiPost("/memory/remediate", {
            id: rec.id,
            action: "revert",
            previous_state: rec.previousState,
          });
          microState.lastRemediation = null;
          invalidatePool();
          toast(compact(res && res.summary) || "已撤销刚才修改", "ok");
          go("microscope", { inPlace: true });
        });
      } catch (error) {
        toast("撤销修改失败：" + ((error && error.message) || "请稍后重试"), "error");
      }
    };

    const loadDrillPage = async (drillEl, opts) => {
      if (!drillEl) return;
      const code = compact(drillEl.dataset.drillCode);
      const searchId = compact(drillEl.dataset.drillSearchId || (microResult && microResult.search_id));
      if (!code || !searchId) return;
      const listEl = drillEl.querySelector(".micro-drill-list");
      const counterEl = drillEl.querySelector(".micro-drill-counter");
      const footerEl = drillEl.querySelector(".micro-drill-footer");
      if (!listEl) return;

      const offset = Math.max(0, int(opts && opts.offset));
      const limit = 15;
      const q = compact(opts && opts.q);
      const append = Boolean(opts && opts.append);
      const reqSeq = (int(drillEl.dataset.drillSeq) || 0) + 1;
      drillEl.dataset.drillSeq = String(reqSeq);

      if (!append) {
        listEl.innerHTML = '<div class="micro-drill-placeholder">正在加载排除记忆明细…</div>';
        if (footerEl) footerEl.hidden = true;
      } else if (footerEl) {
        const moreBtn = footerEl.querySelector("[data-drill-more]");
        if (moreBtn) {
          moreBtn.disabled = true;
          moreBtn.textContent = "加载中…";
        }
      }

      try {
        const res = await apiPost("/search/blocked-items", {
          search_id: searchId,
          rule_code: code,
          offset,
          limit,
          q,
        });
        if (int(drillEl.dataset.drillSeq) !== reqSeq) return;
        if (res && res.expired_snapshot) {
          listEl.innerHTML =
            '<div class="micro-drill-placeholder">' +
              "当前排查快照已过期，请重新运行检索以刷新排除明细。" +
              ' <button class="micro-act-btn is-primary" type="button" data-drill-refresh="1">重新运行检索</button>' +
            "</div>";
          if (counterEl) counterEl.textContent = "快照已过期";
          if (footerEl) footerEl.hidden = true;
          return;
        }
        const items = Array.isArray(res && res.items) ? res.items : [];
        const total = int(res && res.total);
        const matched = int(res && res.matched_total);
        const hasMore = Boolean(res && res.has_more);
        const html = items.map((entry) => renderMicroDrillItem(entry)).join("");

        if (!append) {
          listEl.innerHTML = html || (
            '<div class="micro-drill-placeholder">' +
              (q ? "未找到包含「" + esc(q) + "」的排除记忆。" : "当前原因桶暂无可展示的记忆记录。") +
            "</div>"
          );
        } else if (html) {
          listEl.insertAdjacentHTML("beforeend", html);
        }

        const loadedCount = listEl.querySelectorAll(".micro-drill-item").length;
        drillEl.dataset.drillLoaded = String(loadedCount);
        drillEl.dataset.drillQuery = q;
        if (counterEl) {
          counterEl.textContent = q
            ? "筛选命中 " + matched.toLocaleString("zh-CN") + " 条（已载入 " + loadedCount + " / 原桶 " + total.toLocaleString("zh-CN") + " 条）"
            : "已载入 " + loadedCount.toLocaleString("zh-CN") + " / 共 " + total.toLocaleString("zh-CN") + " 条";
        }
        if (footerEl) {
          if (hasMore) {
            const remaining = Math.max(0, (q ? matched : total) - (offset + items.length));
            footerEl.hidden = false;
            footerEl.innerHTML =
              '<button class="btn is-sm is-ghost" type="button" data-drill-more="' + (offset + items.length) + '">' +
                "加载更多（剩余 " + remaining.toLocaleString("zh-CN") + " 条）" +
              "</button>";
          } else {
            footerEl.hidden = true;
            footerEl.innerHTML = "";
          }
        }
      } catch (err) {
        if (int(drillEl.dataset.drillSeq) !== reqSeq) return;
        listEl.innerHTML =
          '<div class="micro-drill-placeholder">加载排除明细失败：' + esc(err && err.message ? err.message : "请求异常") + "</div>";
      }
    };

    $("#microRunBtn", node).addEventListener("click", run);
    $("#microClearBtn", node).addEventListener("click", () => {
      microState.query = "";
      microState.focusMemoryId = "";
      microState.lastRemediation = null;
      microState.drillCache = {};
      microResult = null;
      go("microscope", { inPlace: true });
    });

    const _microImeCreate = () => (typeof createAppImeState === "function" ? createAppImeState() : { composing: false, lastCompositionEndAt: 0 });
    const _microImeStart = (s) => (typeof markAppImeStart === "function" ? markAppImeStart(s) : (s && (s.composing = true)));
    const _microImeEnd = (s) => (typeof markAppImeEnd === "function" ? markAppImeEnd(s) : (s && ((s.composing = false), (s.lastCompositionEndAt = Date.now()))));
    const _microImeCheck = (ev, s) => (
      typeof isImeComposing === "function"
        ? isImeComposing(ev, s)
        : Boolean(ev && (ev.isComposing || ev.keyCode === 229 || ev.key === "Process")) || Boolean(s && s.composing)
    );

    const queryInput = $("#microQuery", node);
    if (queryInput) {
      const microQueryIme = _microImeCreate();
      queryInput.addEventListener("compositionstart", () => _microImeStart(microQueryIme));
      queryInput.addEventListener("compositionend", () => _microImeEnd(microQueryIme));
      queryInput.addEventListener("keydown", (event) => {
        if (_microImeCheck(event, microQueryIme)) return;
        if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
          event.preventDefault();
          run();
        }
      });
    }

    const scopeSel = $("#microScope", node);
    if (scopeSel) {
      scopeSel.addEventListener("change", () => syncScopeUi(scopeSel.value));
    }
    $$("[data-micro-scope]", node).forEach((btn) => {
      btn.addEventListener("click", () => {
        const next = btn.dataset.microScope || "all";
        syncScopeUi(next);
        if (next === "private" && $("#microUser", node)) $("#microUser", node).focus();
        if (next === "group" && $("#microGroup", node)) $("#microGroup", node).focus();
      });
    });
    const atlasBtn = $("#microOpenAtlasBtn", node);
    if (atlasBtn && microResult && Array.isArray(microResult.results)) {
      atlasBtn.addEventListener("click", () => {
        go("atlas", {
          tab: "vector",
          probeQuery: microState.query,
          highlightIds: microResult.results.map((item) => item.id).filter(Boolean),
        });
      });
    }

    if (botSel) {
      botSel.addEventListener("change", () => {
        microState.botId = botSel.value.trim();
        microState.botExplicit = Boolean(microState.botId);
      });
    }
    if (personaInput) {
      personaInput.addEventListener("input", () => {
        microState.personaId = personaInput.value.trim();
        microState.personaExplicit = Boolean(microState.personaId);
      });
    }

    const topKInput = $("#microTopK", node);
    const syncTopKPills = (val) => {
      $$("[data-micro-topk]", node).forEach((el) => {
        el.classList.toggle("is-active", int(el.dataset.microTopk) === val);
      });
    };
    if (topKInput) {
      topKInput.addEventListener("input", () => {
        const val = int(topKInput.value);
        if (val >= 1 && val <= 50) microState.topK = val;
        syncTopKPills(val);
      });
    }
    $$("[data-micro-topk]", node).forEach((btn) => {
      btn.addEventListener("click", () => {
        const val = int(btn.dataset.microTopk) || 8;
        microState.topK = val;
        if (topKInput) topKInput.value = String(val);
        syncTopKPills(val);
      });
    });

    $$("[data-micro-example]", node).forEach((btn) => {
      btn.addEventListener("click", () => {
        const text = btn.dataset.microExample || "";
        if (queryInput) queryInput.value = text;
        microState.query = text;
        run();
      });
    });

    $$("details.block-bd-drill[data-drillable='1']", node).forEach((drillEl) => {
      drillEl.addEventListener("toggle", () => {
        if (!drillEl.open) return;
        if (drillEl.dataset.drillLoaded) return;
        const filterInput = drillEl.querySelector(".micro-drill-filter");
        loadDrillPage(drillEl, { offset: 0, append: false, q: filterInput ? filterInput.value : "" });
      });
      const filterInput = drillEl.querySelector(".micro-drill-filter");
      if (filterInput) {
        let timer = null;
        const drillIme = _microImeCreate();
        const scheduleDrill = (delay) => {
          if (timer) clearTimeout(timer);
          timer = setTimeout(() => {
            loadDrillPage(drillEl, { offset: 0, append: false, q: filterInput.value });
          }, delay);
        };
        filterInput.addEventListener("compositionstart", () => {
          _microImeStart(drillIme);
          if (timer) clearTimeout(timer);
        });
        filterInput.addEventListener("compositionend", () => {
          _microImeEnd(drillIme);
          scheduleDrill(0);
        });
        filterInput.addEventListener("input", (event) => {
          if (_microImeCheck(event, drillIme)) return;
          scheduleDrill(220);
        });
      }
    });

    const clearFocusBtn = $("#microClearFocusBtn", node);
    if (clearFocusBtn) {
      clearFocusBtn.addEventListener("click", () => {
        microState.focusMemoryId = "";
        if (microResult && typeof microResult === "object") {
          microResult = Object.assign({}, microResult, { focus_status: null });
        }
        go("microscope", { inPlace: true });
      });
    }
    const rerunFixBtn = $("#microRerunAfterFixBtn", node);
    if (rerunFixBtn) rerunFixBtn.addEventListener("click", run);
    const undoFixBtn = $("#microUndoFixBtn", node);
    if (undoFixBtn) undoFixBtn.addEventListener("click", () => runUndoRemediation());
    const dismissFixBtn = $("#microDismissFixBtn", node);
    if (dismissFixBtn) {
      dismissFixBtn.addEventListener("click", () => {
        microState.lastRemediation = null;
        const banner = $("#microRemBanner", node);
        if (banner) banner.remove();
      });
    }

    // Delegated actions across static cards, focus banners, and lazy-loaded drill-down items.
    if (node && typeof node.addEventListener === "function") {
      node.addEventListener("click", async (event) => {
        const target = event && event.target && typeof event.target.closest === "function" ? event.target : null;
        if (!target) return;

        const moreBtn = target.closest("[data-drill-more]");
        if (moreBtn) {
          event.stopPropagation();
          const drillEl = moreBtn.closest("details.block-bd-drill");
          if (drillEl) {
            const filterInput = drillEl.querySelector(".micro-drill-filter");
            loadDrillPage(drillEl, {
              offset: int(moreBtn.dataset.drillMore),
              append: true,
              q: filterInput ? filterInput.value : "",
            });
          }
          return;
        }

        const refreshBtn = target.closest("[data-drill-refresh]");
        if (refreshBtn) {
          event.stopPropagation();
          run();
          return;
        }

        const goBtn = target.closest("[data-micro-go]");
        if (goBtn) {
          event.stopPropagation();
          event.preventDefault();
          if (goBtn.dataset.microGo) go(goBtn.dataset.microGo);
          return;
        }

        const cfgBtn = target.closest("[data-micro-cfg-mod]");
        if (cfgBtn) {
          event.stopPropagation();
          event.preventDefault();
          jumpToMicroConfig(cfgBtn.dataset.microCfgMod, cfgBtn.dataset.microCfgField || "");
          return;
        }

        const simBtn = target.closest("[data-micro-sim-scope]");
        if (simBtn) {
          event.stopPropagation();
          event.preventDefault();
          const nextScope = compact(simBtn.dataset.microSimScope) || "all";
          const nextUser = compact(simBtn.dataset.microSimUser);
          const nextGroup = compact(simBtn.dataset.microSimGroup);
          const nextBot = compact(simBtn.dataset.microSimBot);
          const nextPersona = compact(simBtn.dataset.microSimPersona);
          const nextFocus = compact(simBtn.dataset.microSimFocus);
          const effectiveScope =
            nextScope === "private" && nextUser
              ? "private"
              : nextScope === "group" && nextGroup
                ? "group"
                : "all";
          microState.botId = nextBot;
          microState.botExplicit = Boolean(nextBot);
          microState.personaId = nextPersona;
          microState.personaExplicit = Boolean(nextPersona);
          if (nextUser) microState.userId = nextUser;
          if (nextGroup) microState.groupId = nextGroup;
          if (nextFocus) microState.focusMemoryId = nextFocus;

          syncScopeUi(effectiveScope);
          const userEl = $("#microUser", node);
          const groupEl = $("#microGroup", node);
          if (userEl && nextUser) userEl.value = nextUser;
          if (groupEl && nextGroup) groupEl.value = nextGroup;
          if (botSel) {
            if (nextBot && !Array.from(botSel.options || []).some((opt) => opt.value === nextBot)) {
              const opt = document.createElement("option");
              opt.value = nextBot;
              opt.textContent = nextBot;
              botSel.appendChild(opt);
            }
            botSel.value = nextBot;
          }
          if (personaInput) personaInput.value = nextPersona;
          run();
          return;
        }

        const undoInlineBtn = target.closest("[data-micro-inline-undo]");
        if (undoInlineBtn) {
          event.stopPropagation();
          event.preventDefault();
          runUndoRemediation();
          return;
        }

        const remBtn = target.closest("[data-micro-remediate]");
        if (remBtn) {
          event.stopPropagation();
          event.preventDefault();
          const action = compact(remBtn.dataset.microRemediate);
          const memId = compact(remBtn.dataset.remId);
          const reasonCode = compact(remBtn.dataset.remCode);
          if (!action || !memId) return;
          const cardEl = remBtn.closest(".micro-drill-item") || remBtn.closest(".block-row");
          remBtn.disabled = true;
          try {
            const res = await apiPost("/memory/remediate", {
              id: memId,
              action,
              reason_code: reasonCode,
            });
            const summary = compact(res && res.summary) || "记忆已修复";
            const excerptEl = cardEl && cardEl.querySelector(".micro-drill-item-content, .block-row-title");
            microState.lastRemediation = {
              id: memId,
              action,
              summary,
              previousState: (res && res.previous_state) || null,
              title: excerptEl ? clip(excerptEl.textContent, 42) : memId,
            };
            microState.focusMemoryId = memId;
            invalidatePool();
            toast(summary + "，点击「重新运行本次模拟」验证效果", "ok");
            if (cardEl) {
              cardEl.classList.add("is-remediated");
              const statusEl = cardEl.querySelector(".micro-drill-item-status");
              if (statusEl) {
                statusEl.hidden = false;
                statusEl.innerHTML =
                  '<span class="micro-rem-done-text">✅ ' + esc(summary) + "</span>" +
                  '<button class="micro-act-btn is-primary" type="button" data-drill-refresh="1">重新运行本次模拟</button>' +
                  (microState.lastRemediation.previousState
                    ? '<button class="micro-act-btn is-ghost" type="button" data-micro-inline-undo="1">撤销刚才修改</button>'
                    : "");
              }
            }
            const existingBanner = $("#microRemBanner", node);
            const nextBannerHtml = renderMicroRemediationBanner();
            if (existingBanner) {
              existingBanner.outerHTML = nextBannerHtml;
            } else {
              const consoleCard = $(".micro-console-card", node);
              if (consoleCard && nextBannerHtml) {
                consoleCard.insertAdjacentHTML("afterend", nextBannerHtml);
              }
            }
            const freshRerun = $("#microRerunAfterFixBtn", node);
            if (freshRerun) freshRerun.addEventListener("click", run);
            const freshUndo = $("#microUndoFixBtn", node);
            if (freshUndo) freshUndo.addEventListener("click", () => runUndoRemediation());
            const freshDismiss = $("#microDismissFixBtn", node);
            if (freshDismiss) {
              freshDismiss.addEventListener("click", () => {
                microState.lastRemediation = null;
                const b = $("#microRemBanner", node);
                if (b) b.remove();
              });
            }
          } catch (err) {
            toast("修复失败：" + (err && err.message ? err.message : "请重试"), "error");
          } finally {
            remBtn.disabled = false;
          }
          return;
        }

        const lab = typeof getMicroscopeLab === "function" ? getMicroscopeLab() : null;
        if (lab && typeof lab.handleMicroLiveTraceClick === "function") {
          const handled = await lab.handleMicroLiveTraceClick(target, node, microState);
          if (handled) {
            event.stopPropagation();
            if (target.closest("[data-lineage-memory]")) event.preventDefault();
            return;
          }
        }

        const memRow = target.closest("[data-memory]");
        if (memRow) {
          event.stopPropagation();
          openMemory(memRow.dataset.memory);
        }
      });
    } else {
      $$("[data-micro-go]", node).forEach((btn) => {
        btn.addEventListener("click", (event) => {
          if (event && typeof event.stopPropagation === "function") event.stopPropagation();
          if (event && typeof event.preventDefault === "function") event.preventDefault();
          if (btn.dataset.microGo) go(btn.dataset.microGo);
        });
      });
      $$("[data-memory]", node).forEach((row) => {
        row.addEventListener("click", (event) => {
          if (event && typeof event.stopPropagation === "function") event.stopPropagation();
          openMemory(row.dataset.memory);
        });
      });
    }

    if (microState.pendingAutoRun) {
      microState.pendingAutoRun = false;
      if (compact(microState.query)) {
        setTimeout(() => run(), 0);
      }
    }

    const lab = typeof getMicroscopeLab === "function" ? getMicroscopeLab() : null;
    if (lab && typeof lab.hydrateMicroLiveTraces === "function") {
      lab.hydrateMicroLiveTraces(node, microState);
    }
  },
});

/* ============================================================
   视图：互动协同
   ============================================================ */
defineView("synergy", {
  title: "互动协同",
  navLabel: "互动协同",
  eyebrow: "Insight · Synergy",
  hint: "表达权威归属、记忆触动趋势与情绪连续性 —— 只读，由陪伴插件主导",
  async load(_opts, reqCtx) {
    const reqOpts = reqCtx && reqCtx.signal ? { signal: reqCtx.signal } : undefined;
    const [persona, coord] = await Promise.all([
      apiTry(() => apiGet("/persona-state", reqOpts), null),
      apiTry(() => apiGet("/coordination/status", reqOpts), { status: {} }),
    ]);
    return { persona, coord: (coord && coord.status) || {} };
  },
  render(data) {
    const persona = data.persona;
    if (!persona) {
      return card("互动协同不可用", "读取失败", emptyState("无法读取互动协同数据", "请确认插件运行正常后重试。"));
    }
    const expr = persona.expression_coordination || {};
    const trends = Array.isArray(persona.memory_touch_trends) ? persona.memory_touch_trends : [];
    const events = Array.isArray(persona.memory_touch_events) ? persona.memory_touch_events : [];
    const cross = persona.cross_window_emotional_state || {};
    const legacyLabels = persona.legacy_context_labels || {};
    const todLabels = persona.time_of_day_labels || {};

    const authority =
      '<dl class="kv">' +
      "<dt>契约</dt><dd>" + esc(compact(expr.contract) || "-") + "</dd>" +
      "<dt>模式</dt><dd>" + esc(compact(expr.mode) || "-") + "</dd>" +
      "<dt>表达权威</dt><dd>" + badge(compact(expr.expression_authority) || "-", "accent") + "</dd>" +
      "<dt>记忆角色</dt><dd>" + esc(compact(expr.memory_role) || "-") + "</dd>" +
      "<dt>是否持久化</dt><dd>" + (expr.persistent ? "是" : "否（请求级只读）") + "</dd>" +
      "</dl>";

    const trendRows = trends.length
      ? trends
          .slice(0, 10)
          .map((item) => {
            const tone = item.trend_band === "rising" ? "ok" : item.trend_band === "cooling" ? "warn" : "";
            const bandLabel = item.trend_band === "rising" ? "升温" : item.trend_band === "cooling" ? "降温" : "平稳";
            return (
              '<button class="row" type="button" style="cursor:default">' +
              '<div class="row-main"><div class="row-title">' + esc(clip(compact(item.session_label), 46)) + "</div>" +
              '<div class="row-sub">' + esc(legacyLabels[compact(item.legacy_context)] || compact(item.legacy_context) || "未定阶段") +
              " · 触动 " + int(item.touch_count) + " 次</div></div>" +
              '<div class="row-meta">' + badge(bandLabel, tone) + badge(fmtTime(item.updated_at)) + "</div></button>"
            );
          })
          .join("")
      : emptyState("暂无触动趋势", "还没有记录到记忆被表达层触动的趋势。");

    const eventRows = events.length
      ? events
          .slice(0, 10)
          .map(
            (item) =>
              '<div class="row" style="cursor:default;align-items:flex-start"><div class="row-main">' +
              '<div class="row-title">' + esc(compact(item.event_type) || "情绪事件") + " · " + esc(compact(item.mood_hint) || "—") + "</div>" +
              '<div class="row-sub">' + esc(clip(compact(item.content_preview), 56)) + (compact(item.energy_delta) ? " · 能量 " + num(item.energy_delta) : "") + "</div>" +
              "</div>" + badge(shortId(item.session_id)) + "</div>"
          )
          .join("")
      : emptyState("暂无情绪事件", "近期没有记录到情绪事件。");

    const crossCards = [
      kpi("跨窗口总量", fmtInt(cross.total), "", "accent"),
      kpi("伤痕", fmtInt(cross.scar_count), "scar", "relation"),
      kpi("温暖", fmtInt(cross.warm_count), "warm", "personal"),
      kpi("脆弱", fmtInt(cross.vulnerable_count), "vulnerable", "fact"),
    ].join("");

    const coordStatus = data.coord || {};
    const bridge = coordStatus.bridge || {};
    const links = [
      bridge.health === "ready" ? "is-ok" : bridge.health === "degraded" ? "is-warn" : "is-bad",
      "陪伴桥接",
      compact(bridge.reason_code) || compact(bridge.health) || "未知",
    ];

    return (
      '<div class="grid" style="gap:16px">' +
      '<div class="section-label"><h2>表达协同</h2><span class="section-note">当前时段：' + esc(todLabels[compact(persona.time_of_day)] || compact(persona.time_of_day) || "未知") + "</span></div>" +
      '<div class="grid split-2">' +
        card("表达权威", "谁决定怎么说话", authority) +
        '<div style="display:grid;gap:16px">' +
          card("记忆触动趋势", trends.length + " 个窗口", '<div class="row-list">' + trendRows + "</div>") +
          card("联动状态", "", '<div class="row-list">' + renderLinkItem(links[0], links[1], links[2]) + "</div>") +
        "</div>" +
      "</div>" +
      '<div class="kpi-row">' + crossCards + "</div>" +
      card("近期情绪事件", events.length + " 条 · 只读投影", '<div class="row-list">' + eventRows + "</div>") +
      "</div>"
    );
  },
});

function renderLinkItem(tone, label, value) {
  const safeTone = compact(tone) || "is-off";
  const text = compact(value) || "-";
  return (
    '<div class="link-item ' + esc(safeTone) + '">' +
    '<span class="link-dot" aria-hidden="true"></span>' +
    '<span class="link-label">' + esc(label) + "</span>" +
    '<span class="link-value" title="' + esc(text) + '">' + esc(text) + "</span>" +
    "</div>"
  );
}

function renderP6StatusCard(p6) {
  if (!p6 || typeof p6 !== "object") return "";
  const counts = p6.counts && typeof p6.counts === "object" ? p6.counts : {};
  const health = compact(p6.health);
  const healthTone = health === "ready" ? "ok" : health === "degraded" ? "warn" : "";
  const tiles = [
    ["统一档案", counts.profiles],
    ["身份映射", counts.identity_links],
    ["审计事件", counts.audit_events],
    ["运维记录", counts.operations],
  ];
  const kpiGrid =
    '<div class="p6-kpi-grid">' +
    tiles
      .map(
        (tile) =>
          '<div class="p6-kpi-tile">' +
          '<span class="p6-kpi-label">' + esc(tile[0]) + "</span>" +
          '<span class="p6-kpi-value">' + esc(health === "ready" ? fmtInt(tile[1]) : "—") + "</span>" +
          "</div>"
      )
      .join("") +
    "</div>";
  const rawDetails =
    '<details class="p6-raw-details">' +
    "<summary>查看原始契约 JSON</summary>" +
    '<pre class="p6-raw-pre">' + esc(jsonPreview(p6)) + "</pre>" +
    "</details>";
  return card(
    "P6 只读状态",
    health === "ready" ? "陪伴插件提供的状态" : "暂无法核实陪伴插件状态",
    kpiGrid + rawDetails,
    badge("状态：" + healthText(health), healthTone)
  );
}

/* ============================================================
   视图：陪伴插件联动
   ============================================================ */
defineView("companion", {
  title: "陪伴插件联动",
  navLabel: "陪伴插件",
  eyebrow: "Bridge · Companion",
  hint: "主动陪伴插件的桥接状态、能力开关与个人记忆产出",
  async load(_opts, reqCtx) {
    const reqOpts = reqCtx && reqCtx.signal ? { signal: reqCtx.signal } : undefined;
    const [caps, coord, personal] = await Promise.all([
      apiTry(() => apiGet("/capabilities/bot-personal", reqOpts), null),
      apiTry(() => apiGet("/coordination/status", reqOpts), { status: {} }),
      apiTry(() => apiGet("/companion/personal-memory?limit=40", reqOpts), null),
    ]);
    return { caps, coord: (coord && coord.status) || {}, personal };
  },
  render(data) {
    const coord = data.coord || {};
    const bridge = coord.bridge || {};
    const status = companionStatus(data.caps, data.personal);

    const installed = status.installed;
    const offOr = (ok, warn) => (installed ? (ok ? "is-ok" : warn ? "is-warn" : "is-bad") : "is-off");

    const items = [];
    items.push([
      installed ? (status.available ? "is-ok" : "is-warn") : "is-off",
      "插件安装",
      installed ? status.pluginName || "已安装" : "未安装 astrbot_plugin_private_companion",
    ]);
    items.push([
      !installed ? "is-off" : bridge.health === "ready" ? "is-ok" : bridge.health === "degraded" ? "is-warn" : "is-bad",
      "桥接状态",
      !installed ? "需先安装陪伴插件" : bridgeHealthText(bridge),
    ]);
    items.push([
      offOr(status.dailyPlanEnabled, true),
      "每日日程",
      installed ? (status.dailyPlanEnabled ? "已启用" : "未启用") : "不可用",
    ]);
    items.push([
      !status.available ? "is-off" : status.detailEnabled ? "is-ok" : status.roleStateManaged ? "is-off" : "is-warn",
      "细化增强",
      !status.available
        ? "不可用"
        : status.detailEnabled
          ? "已启用"
          : status.roleStateManaged
            ? "V2 已由角色状态统一接管"
            : "未启用",
    ]);
    if (installed && data.personal && data.personal.available) {
      const dateCount = (data.personal.dates || []).length;
      const albumCount = ((data.personal.snapshot || {}).album || []).length;
      items.push([
        dateCount > 0 ? "is-ok" : "is-off",
        "可选日期",
        dateCount > 0 ? fmtInt(dateCount) + " 天有记录" : "暂无记录",
      ]);
      items.push([
        albumCount > 0 ? "is-ok" : "is-off",
        "相册",
        albumCount > 0 ? fmtInt(albumCount) + " 张" : "0 张（当前日期暂无导出）",
      ]);
    }

    const bridgeReason = compact(bridge.reason_code);
    const p6 = coord.p6 || null;
    const runtime = coord.runtime || {};
    const runtimeLabel = runtimeHealthText(runtime);

    return (
      '<div class="grid" style="gap:16px">' +
      '<div class="grid split-2">' +
        card(
          "联动状态",
          !installed ? "未安装陪伴插件" : status.available ? "已连接" : "已安装但未连通",
          '<div class="row-list" style="gap:6px">' +
            items.map((item) => renderLinkItem(item[0], item[1], item[2])).join("") +
            "</div>" +
            (bridgeReason && installed
              ? '<p class="section-note"' + (REASON_TEXT[bridgeReason] ? ' title="' + esc(bridgeReason) + '"' : "") + ">"
                + esc(REASON_TEXT[bridgeReason] || bridgeReason) + "</p>"
              : !installed ? '<p class="section-note">未安装陪伴插件 astrbot_plugin_private_companion。记忆与注入照常工作，日程、相册与表达权威归属需要它。安装并启用后本页会自动显示真实状态。</p>' : "") +
            (installed
              ? '<div class="pill-row" style="margin-top:12px"><button class="btn is-sm" type="button" data-goto="botlife">查看 Bot 日程与相册</button></div>'
              : "")
        ) +
        card(
          "协调契约",
          "只读投影 · 不在本插件持久化",
          '<dl class="kv">' +
            "<dt>契约版本</dt><dd>" + esc(compact(coord.schema_version) || "-") + "</dd>" +
            "<dt>契约指纹</dt><dd>" + esc(compact(coord.contract_fingerprint) || "-") + "</dd>" +
            "<dt>兼容等级</dt><dd>" + esc(runtimeLabel) + "</dd>" +
            "<dt>桥接状态</dt><dd>" + esc(bridgeHealthText(bridge)) + "</dd>" +
            (installed
              ? "<dt>表达权威</dt><dd>private_companion</dd>"
              : "<dt>表达权威</dt><dd>无（未安装陪伴插件）</dd>") +
            "<dt>记忆角色</dt><dd>召回可见性与提及上限</dd>" +
            (p6 ? "<dt>P6 状态</dt><dd>" + esc(healthText(compact(p6.health) || compact(p6.state))) + "</dd>" : "") +
            "</dl>"
        ) +
      "</div>" +
      renderP6StatusCard(p6) +
      "</div>"
    );
  },
});

/* ============================================================
   视图：外部接口记忆 & 外部记忆 API / MCP 桥接控制台
   ============================================================ */
const EXTERNAL_API_KEY_PRESETS = {
  readonly: {
    id: "readonly",
    label: "外部只读助手（推荐）",
    hint: "适合 Antigravity / Claude Code / Codex / Cursor / OpenClaw 只读查记忆与人物画像",
    scopes: ["read"],
    rate_limit_rpm: 60,
    write_limit_rpm: 20,
    max_results_cap: 20,
  },
  full: {
    id: "full",
    label: "全功能读写 Harness",
    hint: "允许读取并幂等写入/更新记忆、结案未闭环与维护核心记忆块（独立写限流 + 强制脱敏）",
    scopes: ["read", "write"],
    rate_limit_rpm: 120,
    write_limit_rpm: 30,
    max_results_cap: 30,
  },
  custom: {
    id: "custom",
    label: "自定义",
    hint: "自由调整读写权限、人设/用户白名单、读写独立限流与单次返回上限",
    scopes: ["read"],
    rate_limit_rpm: 60,
    write_limit_rpm: 20,
    max_results_cap: 20,
  },
};

const EXTERNAL_API_CONFIG_TABS = [
  { id: "mcp_http", label: "Streamable HTTP MCP（零脚本直连 · 推荐）" },
  { id: "mcp_json", label: "Stdio MCP（本地脚本）" },
  { id: "codex_toml", label: "Codex（config.toml）" },
  { id: "http_curl", label: "HTTP / OpenAPI（DSH / cURL）" },
  { id: "agents_md", label: "Harness 记忆协作规则（AGENTS.md / CLAUDE.md）" },
];

const externalApiState = {
  createOpen: false,
  preset: "readonly",
  configTab: "mcp_http",
  selfTest: null,
  selfTestBusy: false,
  reconcileBusy: false,
  data: null,
  error: "",
};

const DEFAULT_EXTERNAL_LOOPBACK_URL = "http://127.0.0.1:18765/external/v1";
const DEFAULT_EXTERNAL_MCP_URL = "http://127.0.0.1:18765/mcp";
const DEFAULT_EXTERNAL_OPENAPI_URL = "http://127.0.0.1:18765/external/v1/openapi.json";

function externalApiEndpointUrl(infoOrUrl) {
  if (infoOrUrl && typeof infoOrUrl === "object") {
    const direct = compact(infoOrUrl.listener_url || infoOrUrl.endpoint_url);
    if (direct && /^https?:\/\//i.test(direct)) {
      return direct.replace(/\/+$/, "");
    }
    const rawHost = compact(infoOrUrl.listener_host || infoOrUrl.listen_host) || "127.0.0.1";
    const host = rawHost === "0.0.0.0" || rawHost === "*" ? "127.0.0.1" : rawHost === "::" ? "::1" : rawHost;
    const fmtHost = host.includes(":") && !host.startsWith("[") ? "[" + host + "]" : host;
    const port = int(infoOrUrl.listener_port || infoOrUrl.listen_port) || 18765;
    return "http://" + fmtHost + ":" + port + "/external/v1";
  }
  const raw = compact(infoOrUrl);
  if (!raw) {
    return DEFAULT_EXTERNAL_LOOPBACK_URL;
  }
  if (/^https?:\/\//i.test(raw)) {
    return raw.replace(/\/+$/, "");
  }
  let origin = "http://127.0.0.1:6185";
  try {
    if (window.location && ["http:", "https:"].includes(window.location.protocol) && window.location.origin) {
      origin = window.location.origin;
    }
  } catch (error) { /* 使用默认回环地址 */ }
  return origin.replace(/\/+$/, "") + raw;
}

function externalApiMcpUrl(infoOrUrl) {
  if (infoOrUrl && typeof infoOrUrl === "object") {
    const direct = compact(infoOrUrl.mcp_http_url);
    if (direct && /^https?:\/\//i.test(direct)) {
      return direct.replace(/\/+$/, "");
    }
  }
  const endpoint = externalApiEndpointUrl(infoOrUrl);
  if (!endpoint) return DEFAULT_EXTERNAL_MCP_URL;
  return endpoint.replace(/\/external\/v1\/?$/i, "") + "/mcp";
}

function externalApiOpenApiUrl(infoOrUrl) {
  if (infoOrUrl && typeof infoOrUrl === "object") {
    const direct = compact(infoOrUrl.openapi_url);
    if (direct && /^https?:\/\//i.test(direct)) {
      return direct.replace(/\/+$/, "");
    }
  }
  const endpoint = externalApiEndpointUrl(infoOrUrl);
  if (!endpoint) return DEFAULT_EXTERNAL_OPENAPI_URL;
  return endpoint.replace(/\/+$/, "") + "/openapi.json";
}

function externalApiScriptPath(rawPath) {
  const cleaned = compact(rawPath).replace(/\\/g, "/");
  return cleaned || "<ASTRBOT_PLUGIN_DIR>/astrbot_plugin_memory_companion/scripts/memory_mcp_server.py";
}

function escapeTomlString(value) {
  return String(value == null ? "" : value).replace(/\\/g, "\\\\").replace(/"/g, '\\"');
}

function buildStreamableHttpMcpSnippet(mcpHttpUrl, apiKey) {
  const url = compact(mcpHttpUrl) || DEFAULT_EXTERNAL_MCP_URL;
  const key = compact(apiKey) || "<YOUR_MEMORY_API_KEY>";
  return JSON.stringify(
    {
      mcpServers: {
        "memory-companion": {
          type: "http",
          url,
          headers: {
            Authorization: "Bearer " + key,
          },
        },
      },
    },
    null,
    2
  );
}

function buildMcpClientSnippet(endpointUrl, apiKey, scriptPath, opts) {
  const url = compact(endpointUrl) || externalApiEndpointUrl("");
  const key = compact(apiKey) || "<YOUR_MEMORY_API_KEY>";
  const script = externalApiScriptPath(scriptPath);
  const args = [script];
  if (opts && opts.readOnly) {
    args.push("--read-only");
  }
  return JSON.stringify(
    {
      mcpServers: {
        "memory-companion": {
          command: "python",
          args,
          env: {
            MEMORY_COMPANION_API_URL: url,
            MEMORY_COMPANION_API_KEY: key,
          },
        },
      },
    },
    null,
    2
  );
}

function buildCodexConfigSnippet(endpointUrl, apiKey, scriptPath, opts) {
  const url = compact(endpointUrl) || externalApiEndpointUrl("");
  const key = compact(apiKey) || "<YOUR_MEMORY_API_KEY>";
  const script = externalApiScriptPath(scriptPath);
  const argsList = [script];
  if (opts && opts.readOnly) {
    argsList.push("--read-only");
  }
  const argsToml = argsList.map((item) => '"' + escapeTomlString(item) + '"').join(", ");
  return [
    "# 粘贴到 ~/.codex/config.toml",
    "[mcp_servers.memory_companion]",
    'command = "python"',
    "args = [" + argsToml + "]",
    "",
    "[mcp_servers.memory_companion.env]",
    'MEMORY_COMPANION_API_URL = "' + escapeTomlString(url) + '"',
    'MEMORY_COMPANION_API_KEY = "' + escapeTomlString(key) + '"',
  ].join("\n");
}

function buildHttpCurlSnippet(endpointUrl, apiKey, openapiUrl) {
  const base = (compact(endpointUrl) || externalApiEndpointUrl("")).replace(/\/+$/, "");
  const specUrl = compact(openapiUrl) || (base + "/openapi.json");
  const key = compact(apiKey) || "<YOUR_MEMORY_API_KEY>";
  const safeKey = key.replace(/'/g, "'\\''");
  const safeBase = base.replace(/'/g, "'\\''");
  const safeSpec = specUrl.replace(/'/g, "'\\''");
  return [
    "# 1) 健康检查与权限自检（GET /health）",
    "curl -sS '" + safeBase + "/health' \\",
    "  -H 'Authorization: Bearer " + safeKey + "'",
    "",
    "# 2) 轮次启动上下文包（POST /context，单次获取核心记忆 + 人物 + 未闭环 + 召回）",
    "curl -sS -X POST '" + safeBase + "/context' \\",
    "  -H 'Authorization: Bearer " + safeKey + "' \\",
    "  -H 'Content-Type: application/json' \\",
    "  -d '{\"query\":\"最近聊了什么\",\"max_chars\":4000,\"format\":\"both\"}'",
    "",
    "# 3) 精准记忆召回（POST /recall）",
    "curl -sS -X POST '" + safeBase + "/recall' \\",
    "  -H 'Authorization: Bearer " + safeKey + "' \\",
    "  -H 'Content-Type: application/json' \\",
    "  -d '{\"query\":\"咖啡偏好\",\"top_k\":5,\"format\":\"both\"}'",
    "",
    "# 4) OpenAPI 3.1 规范导入（Dify / n8n / DSH / OpenAI Agents）",
    "curl -sS '" + safeSpec + "' \\",
    "  -H 'Authorization: Bearer " + safeKey + "'",
  ].join("\n");
}

function buildHarnessAgentsRuleSnippet(opts) {
  const isReadOnly = Boolean(opts && opts.readOnly);
  const writeRule = isReadOnly
    ? "- 当前密钥为**只读模式**，仅检索与参考长期记忆，不调用写入工具。"
    : "- **沉淀与维护**：仅当用户给出长期稳定偏好、明确纠错或完成约定事项时，调用 `memory_remember`（必填 `idempotency_key` 防重）、`memory_update`（修正内容、传 `resolve_open_loop: true` 结案未闭环或 `archive: true` 软归档）或 `memory_core_blocks`；绝不写入密钥、Token 或临时寒暄。";
  return [
    "## 长期记忆协作规范（MemoryCompanion MCP）",
    "",
    "- **首次会话探测**：不确定可用人设/作用域时，先调用 `memory_scopes` 获取当前密钥允许的 `personas`、`scopes`、`users` 与 `groups`，不要猜测 ID。",
    "- **轮次启动加载**：每轮新话题开始时优先调用一次 `memory_context`（带 `query` 与预算 `max_chars`），单次获取核心记忆块、人物档案、未闭环约定与高相关召回。",
    "- **按需深查与核实原文**：需要追查细节、近期连续对话或核对原话证据时，按需调用 `memory_recall`、`memory_timeline`、`memory_get` 或 `memory_people`，不要编造未检索到的经历。",
    writeRule,
    "- **隐私边界**：严格遵守返回结果的私聊/群聊作用域与人设边界，不跨用户或跨群转述私密记忆。",
  ].join("\n");
}

function buildHarnessConfigByTab(tabId, endpointUrl, apiKey, scriptPath, opts) {
  const options = opts && typeof opts === "object" ? opts : {};
  if (tabId === "mcp_http") {
    const mcpUrl = compact(options.mcpHttpUrl) || externalApiMcpUrl(endpointUrl);
    return buildStreamableHttpMcpSnippet(mcpUrl, apiKey);
  }
  if (tabId === "codex_toml") {
    return buildCodexConfigSnippet(endpointUrl, apiKey, scriptPath, options);
  }
  if (tabId === "http_curl") {
    const specUrl = compact(options.openapiUrl) || externalApiOpenApiUrl(endpointUrl);
    return buildHttpCurlSnippet(endpointUrl, apiKey, specUrl);
  }
  if (tabId === "agents_md") {
    return buildHarnessAgentsRuleSnippet(options);
  }
  return buildMcpClientSnippet(endpointUrl, apiKey, scriptPath, options);
}

function renderHarnessTabsHtml(activeTabId, scopeAttr) {
  return (
    '<div class="ext-api-tabs" role="tablist">' +
    EXTERNAL_API_CONFIG_TABS.map((tab) => {
      const active = tab.id === activeTabId;
      return (
        '<button type="button" role="tab" class="ext-api-tab' +
        (active ? " is-active" : "") +
        '" aria-selected="' +
        (active ? "true" : "false") +
        '" ' +
        scopeAttr +
        '="' +
        esc(tab.id) +
        '">' +
        esc(tab.label) +
        "</button>"
      );
    }).join("") +
    "</div>"
  );
}

function openExternalKeyRevealModal(created, endpointUrl, scriptPath, extraUrls) {
  const keyObj = (created && created.key) || {};
  const plaintext = compact(created && created.plaintext_key);
  const warning =
    compact(created && created.warning) ||
    "明文 API Key 仅此一次显示，数据库仅保存 SHA-256 哈希，关闭后无法找回。";
  const resolvedScript = externalApiScriptPath((created && created.script_path) || scriptPath);
  const resolvedMcpUrl = externalApiMcpUrl(
    (created && created.mcp_http_url) || (extraUrls && extraUrls.mcpHttpUrl) || endpointUrl
  );
  const resolvedOpenApiUrl = externalApiOpenApiUrl(
    (created && created.openapi_url) || (extraUrls && extraUrls.openapiUrl) || endpointUrl
  );
  const scopes = Array.isArray(keyObj.scopes) ? keyObj.scopes : ["read"];
  const tabOpts = {
    readOnly: !scopes.includes("write"),
    mcpHttpUrl: resolvedMcpUrl,
    openapiUrl: resolvedOpenApiUrl,
  };
  let activeModalTab = externalApiState.configTab || "mcp_http";
  const currentSnippet = () =>
    buildHarnessConfigByTab(activeModalTab, endpointUrl, plaintext, resolvedScript, tabOpts);
  const prevFocus = document.activeElement;

  const overlay = document.createElement("div");
  overlay.className = "inline-confirm-overlay ext-api-modal-overlay";
  overlay.innerHTML =
    '<section class="inline-confirm ext-api-reveal-modal" role="dialog" aria-modal="true" aria-labelledby="extKeyRevealTitle">' +
    '<h2 id="extKeyRevealTitle">API Key 已创建 · 请立即妥善保存</h2>' +
    '<div class="ext-api-warning-banner" role="alert">' + esc(warning) + "</div>" +
    '<div class="ext-api-reveal-meta">' +
      "<span>名称：<b>" + esc(compact(keyObj.name) || "-") + "</b></span>" +
      "<span>权限：<b>" + esc(scopes.join(" / ") || "read") + "</b></span>" +
      "<span>限流：<b>读 " + esc(String(keyObj.rate_limit_rpm || 60)) + "/分 · 写 " + esc(String(keyObj.write_limit_rpm || 20)) + "/分</b></span>" +
      "<span>单次上限：<b>" + esc(String(keyObj.max_results_cap || 20)) + " 条</b></span>" +
    "</div>" +
    '<label class="ext-api-field-label">一次性明文密钥</label>' +
    '<div class="ext-api-secret-box">' +
      '<code class="mono ext-api-secret-code" data-ext-secret-text>' + esc(plaintext) + "</code>" +
      '<button type="button" class="btn is-sm is-primary" data-ext-copy-secret>复制密钥</button>' +
    "</div>" +
    '<label class="ext-api-field-label" style="margin-top:12px">即用客户端配置（已自动填入本次密钥与本机路径）</label>' +
    renderHarnessTabsHtml(activeModalTab, "data-ext-modal-tab") +
    '<pre class="ext-api-code-block mono' + (activeModalTab === "agents_md" ? " is-prose" : "") + '" data-ext-modal-mcp>' + esc(currentSnippet()) + "</pre>" +
    '<div class="inline-confirm-actions ext-api-modal-actions">' +
      '<button type="button" class="btn is-sm" data-ext-copy-modal-mcp>复制当前标签配置</button>' +
      '<button type="button" class="btn is-sm is-primary" data-ext-close-reveal>我已安全保存，关闭</button>' +
    "</div></section>";

  const closeModal = () => {
    document.removeEventListener("keydown", onKeyDown);
    const codeEl = $("[data-ext-secret-text]", overlay);
    if (codeEl) codeEl.textContent = "";
    const mcpEl = $("[data-ext-modal-mcp]", overlay);
    if (mcpEl) mcpEl.textContent = "";
    overlay.classList.remove("is-open");
    if (prefersReducedMotion()) {
      overlay.remove();
    } else {
      window.setTimeout(() => overlay.remove(), 180);
    }
    if (prevFocus && typeof prevFocus.focus === "function" && document.contains(prevFocus)) {
      try { prevFocus.focus({ preventScroll: true }); } catch (error) { /* 忽略 */ }
    }
  };

  const onKeyDown = (event) => {
    if (event && (event.isComposing || event.keyCode === 229)) return;
    if (event.key === "Escape") {
      event.preventDefault();
      closeModal();
      return;
    }
    trapModalTabKey(event, overlay);
  };

  $$("[data-ext-modal-tab]", overlay).forEach((tabBtn) => {
    tabBtn.addEventListener("click", () => {
      activeModalTab = tabBtn.dataset.extModalTab || "mcp_http";
      $$("[data-ext-modal-tab]", overlay).forEach((el) => {
        const isOn = (el.dataset.extModalTab || "") === activeModalTab;
        el.classList.toggle("is-active", isOn);
        el.setAttribute("aria-selected", isOn ? "true" : "false");
      });
      const mcpEl = $("[data-ext-modal-mcp]", overlay);
      if (mcpEl) {
        mcpEl.classList.toggle("is-prose", activeModalTab === "agents_md");
        mcpEl.textContent = currentSnippet();
      }
    });
  });

  $("[data-ext-copy-secret]", overlay).addEventListener("click", async () => {
    const ok = await copyTextValue(plaintext);
    toast(ok ? "已复制一次性明文 API Key" : "复制失败，请手动选中复制");
  });
  $("[data-ext-copy-modal-mcp]", overlay).addEventListener("click", async () => {
    const ok = await copyTextValue(currentSnippet());
    toast(ok ? "已复制含本次密钥的客户端配置" : "复制失败，请手动选中复制");
  });
  $("[data-ext-close-reveal]", overlay).addEventListener("click", closeModal);
  overlay.addEventListener("click", (event) => {
    if (event.target === overlay) closeModal();
  });

  document.addEventListener("keydown", onKeyDown);
  document.body.appendChild(overlay);
  if (prefersReducedMotion()) {
    overlay.classList.add("is-open");
  } else {
    void overlay.offsetWidth;
    requestAnimationFrame(() => overlay.classList.add("is-open"));
  }
  const copyBtn = $("[data-ext-copy-secret]", overlay);
  if (copyBtn) copyBtn.focus();
}

function renderExternalApiKeyRow(item) {
  const status = compact(item.status) || "revoked";
  const statusLabel = status === "active" ? "有效" : status === "expired" ? "已过期" : "已吊销";
  const statusCls = status === "active" ? "is-ok" : status === "expired" ? "is-warn" : "is-off";
  const scopes = Array.isArray(item.scopes) && item.scopes.length ? item.scopes : ["read"];
  const aclBadges = [];
  if (Array.isArray(item.allowed_scopes) && item.allowed_scopes.length) {
    aclBadges.push("范围:" + item.allowed_scopes.join("/"));
  }
  if (Array.isArray(item.allowed_personas) && item.allowed_personas.length) {
    aclBadges.push("人设:" + item.allowed_personas.join(","));
  }
  if (Array.isArray(item.allowed_user_ids) && item.allowed_user_ids.length) {
    aclBadges.push("用户:" + item.allowed_user_ids.join(","));
  }
  if (!aclBadges.length) {
    aclBadges.push("未限定人设/用户");
  }
  return (
    '<div class="ext-api-key-row" data-ext-key-id="' + esc(item.id) + '">' +
      '<div class="ext-api-key-main">' +
        '<div class="ext-api-key-title-row">' +
          '<b class="ext-api-key-name">' + esc(item.name || item.id) + "</b>" +
          '<span class="ext-api-badge ' + statusCls + '">' + esc(statusLabel) + "</span>" +
          scopes.map((sc) => '<span class="ext-api-pill mono">' + esc(sc) + "</span>").join("") +
        "</div>" +
        '<div class="ext-api-key-meta">' +
          '<span class="mono">' + esc(item.key_prefix || "mc_sk_…") + "…</span>" +
          "<span>读 " + esc(String(item.rate_limit_rpm || 60)) + "/分 · 写 " + esc(String(item.write_limit_rpm || 20)) + "/分</span>" +
          "<span>单次上限 " + esc(String(item.max_results_cap || 20)) + " 条</span>" +
          "<span>" + esc(aclBadges.join(" · ")) + "</span>" +
          "<span>最近使用：" + esc(item.last_used_at ? fmtDate(item.last_used_at) : "未使用") + "</span>" +
          (item.expires_at ? "<span>到期：" + esc(fmtDate(item.expires_at)) + "</span>" : "") +
        "</div>" +
      "</div>" +
      '<div class="ext-api-key-actions">' +
        (status === "active"
          ? '<button type="button" class="btn is-sm is-danger" data-ext-revoke="' + esc(item.id) + '" data-ext-revoke-name="' + esc(item.name || item.key_prefix) + '">吊销</button>'
          : '<span class="ext-api-muted">' + esc(item.revoked_at ? fmtDate(item.revoked_at) : statusLabel) + "</span>") +
      "</div>" +
    "</div>"
  );
}

function renderExternalApiAuditRow(log) {
  const code = int(log.status_code || 0);
  const tone = code >= 200 && code < 300 ? "is-ok" : code === 429 ? "is-warn" : "is-bad";
  return (
    '<div class="ext-api-audit-row">' +
      '<span class="ext-api-badge mono ' + tone + '">' + esc(String(code || "-")) + "</span>" +
      '<span class="mono ext-api-audit-ep">' + esc((log.method || "POST") + " " + (log.endpoint || "")) + "</span>" +
      '<span class="mono ext-api-audit-key">' + esc(log.key_prefix || "anonymous") + "</span>" +
      '<span class="ext-api-audit-outcome">' + esc(log.outcome || "-") + "</span>" +
      '<span class="mono ext-api-audit-ms">' + esc(String(Math.round(Number(log.latency_ms) || 0))) + "ms</span>" +
      '<span class="ext-api-audit-ts">' + esc(fmtDate(log.created_at)) + "</span>" +
    "</div>"
  );
}

function renderExternalApiSelfTest(report) {
  if (!report || typeof report !== "object") return "";
  const checks = Array.isArray(report.checks) ? report.checks : [];
  const overallCls = report.ready ? "is-ok" : "is-warn";
  const overallLabel = report.ready ? "本机连通就绪" : "连通正常 · 需完成配置";
  return (
    '<div class="ext-api-selftest" data-ext-selftest-panel>' +
      '<div class="ext-api-selftest-head">' +
        '<span class="ext-api-badge ' + overallCls + '">' + esc(overallLabel) + "</span>" +
        '<span class="ext-api-selftest-summary">' + esc(compact(report.summary) || "") + "</span>" +
        '<span class="mono ext-api-muted">' + esc(String(report.latency_ms != null ? report.latency_ms : 0)) + "ms</span>" +
      "</div>" +
      (checks.length
        ? '<div class="ext-api-selftest-checks">' +
          checks.map((item) => {
            const st = compact(item.status) || "warn";
            const cls = st === "ok" ? "is-ok" : st === "error" ? "is-bad" : "is-warn";
            const badge = st === "ok" ? "正常" : st === "error" ? "异常" : "提示";
            return (
              '<div class="ext-api-selftest-row">' +
                '<span class="ext-api-badge ' + cls + '">' + esc(badge) + "</span>" +
                '<b class="ext-api-selftest-label">' + esc(item.label || item.id) + "</b>" +
                '<span class="ext-api-selftest-detail">' + esc(item.detail || "") + "</span>" +
              "</div>"
            );
          }).join("") +
          "</div>"
        : "") +
    "</div>"
  );
}

function renderExternalApiConsole(apiData, apiError) {
  const info = apiData && typeof apiData === "object" ? apiData : null;
  const enabled = Boolean(info && info.enabled);
  const allowRemote = Boolean(info && info.allow_remote);
  const defaultRpm = (info && info.default_rate_limit_rpm) || 60;
  const defaultWriteRpm = (info && info.default_write_limit_rpm) || 20;
  const defaultCap = (info && info.default_max_results_cap) || 20;
  const endpointUrl = externalApiEndpointUrl(info);
  const mcpHttpUrl = externalApiMcpUrl(info);
  const openapiUrl = externalApiOpenApiUrl(info);
  const listenerState = compact(info && info.listener_state) || (enabled ? "running" : "disabled");
  const listenerHost = compact(info && (info.listener_host || info.listen_host)) || "127.0.0.1";
  const listenerPort = int(info && (info.listener_port || info.listen_port)) || 18765;
  const listenerError = compact(info && info.listener_error);
  const scriptPath = externalApiScriptPath(info && info.script_path);
  const keys = (info && Array.isArray(info.keys)) ? info.keys : [];
  const auditLogs = (info && Array.isArray(info.audit_logs)) ? info.audit_logs : [];
  const activeTab = externalApiState.configTab || "mcp_http";
  const activePreset = EXTERNAL_API_KEY_PRESETS[externalApiState.preset] || EXTERNAL_API_KEY_PRESETS.readonly;
  const activeSnippet = buildHarnessConfigByTab(
    activeTab,
    endpointUrl,
    "<YOUR_MEMORY_API_KEY>",
    scriptPath,
    { readOnly: false, mcpHttpUrl, openapiUrl }
  );

  const statusTone =
    listenerState === "error"
      ? "is-bad"
      : enabled
        ? (allowRemote ? "is-warn" : "is-ok")
        : "is-off";
  const statusText =
    listenerState === "error"
      ? "端口冲突 / 启动失败"
      : enabled
        ? (allowRemote
          ? "监听中 " + listenerHost + ":" + listenerPort + " · 允许远程访问"
          : "监听中 " + listenerHost + ":" + listenerPort + " · 仅本机回环")
        : "已关闭 · 默认安全模式（未监听端口）";

  const actions =
    '<button class="btn is-sm is-primary" type="button" data-ext-toggle-create>' +
      (externalApiState.createOpen ? "收起表单" : "+ 创建 API Key") +
    "</button>" +
    '<button class="btn is-sm" type="button" data-ext-reconcile' +
      (externalApiState.reconcileBusy ? " disabled" : "") + ">" +
      (externalApiState.reconcileBusy ? "同步中…" : "同步监听状态") +
    "</button>" +
    '<button class="btn is-sm" type="button" data-ext-self-test' +
      (externalApiState.selfTestBusy ? " disabled" : "") + ">" +
      (externalApiState.selfTestBusy ? "检测中…" : "测试本机连通性") +
    "</button>" +
    '<button class="btn is-sm" type="button" data-ext-open-config>接口开关配置</button>' +
    '<button class="btn is-sm" type="button" data-ext-refresh>刷新</button>';

  const presetRpm = activePreset.id === "custom" ? defaultRpm : activePreset.rate_limit_rpm;
  const presetWriteRpm = activePreset.id === "custom" ? defaultWriteRpm : (activePreset.write_limit_rpm || defaultWriteRpm);
  const presetCap = activePreset.id === "custom" ? defaultCap : activePreset.max_results_cap;
  const presetReadChecked = activePreset.scopes.includes("read");
  const presetWriteChecked = activePreset.scopes.includes("write");

  const createFormHtml =
    '<form class="ext-api-create-form' + (externalApiState.createOpen ? " is-open" : "") + '" id="extApiCreateForm"' +
      (externalApiState.createOpen ? "" : " hidden") + ">" +
      '<div class="ext-api-preset-bar">' +
        '<span class="ext-api-preset-title">角色预设</span>' +
        '<div class="ext-api-preset-group" role="group" aria-label="API Key 角色预设">' +
          Object.keys(EXTERNAL_API_KEY_PRESETS).map((pid) => {
            const p = EXTERNAL_API_KEY_PRESETS[pid];
            const isOn = activePreset.id === pid;
            return (
              '<button type="button" class="ext-api-preset-btn' + (isOn ? " is-active" : "") +
              '" aria-pressed="' + (isOn ? "true" : "false") +
              '" data-ext-preset="' + esc(pid) + '">' + esc(p.label) + "</button>"
            );
          }).join("") +
        "</div>" +
        '<p class="ext-api-preset-hint" data-ext-preset-hint>' + esc(activePreset.hint) + "</p>" +
      "</div>" +
      '<div class="ext-api-form-grid">' +
        '<div class="ext-api-form-field">' +
          '<label for="extKeyName">Key 名称</label>' +
          '<input id="extKeyName" name="name" type="text" maxlength="80" placeholder="例如：Antigravity / Claude Code 只读助手" required />' +
        "</div>" +
        '<div class="ext-api-form-field">' +
          "<label>权限范围</label>" +
          '<div class="ext-api-check-row">' +
            '<label class="ext-api-check"><input type="checkbox" name="scope_read" value="read"' + (presetReadChecked ? " checked" : "") + " /> 只读 (read)</label>" +
            '<label class="ext-api-check"><input type="checkbox" name="scope_write" value="write"' + (presetWriteChecked ? " checked" : "") + " /> 可写 (write)</label>" +
          "</div>" +
        "</div>" +
        '<div class="ext-api-form-field">' +
          "<label>允许记忆范围（全不选 = 不限）</label>" +
          '<div class="ext-api-check-row">' +
            '<label class="ext-api-check"><input type="checkbox" name="mem_private" value="private" /> 私聊 (private)</label>' +
            '<label class="ext-api-check"><input type="checkbox" name="mem_group" value="group" /> 群聊 (group)</label>' +
          "</div>" +
        "</div>" +
        '<div class="ext-api-form-field">' +
          '<label for="extKeyPersonas">限定人设 ID（逗号分隔，留空不限）</label>' +
          '<input id="extKeyPersonas" name="allowed_personas" type="text" placeholder="例如：default, assistant_a" />' +
        "</div>" +
        '<div class="ext-api-form-field">' +
          '<label for="extKeyUsers">限定用户 ID（逗号分隔，留空不限）</label>' +
          '<input id="extKeyUsers" name="allowed_user_ids" type="text" placeholder="例如：10001, 10002" />' +
        "</div>" +
        '<div class="ext-api-form-field">' +
          '<label for="extKeyRpm">读取/总限流（次/分）</label>' +
          '<input id="extKeyRpm" name="rate_limit_rpm" type="number" min="1" max="600" value="' + esc(String(presetRpm)) + '" />' +
        "</div>" +
        '<div class="ext-api-form-field">' +
          '<label for="extKeyWriteRpm">写入限流（次/分）</label>' +
          '<input id="extKeyWriteRpm" name="write_limit_rpm" type="number" min="1" max="600" value="' + esc(String(presetWriteRpm)) + '" />' +
        "</div>" +
        '<div class="ext-api-form-field">' +
          '<label for="extKeyMaxResults">单次最多返回条数 (1–50)</label>' +
          '<input id="extKeyMaxResults" name="max_results_cap" type="number" min="1" max="50" value="' + esc(String(presetCap)) + '" />' +
        "</div>" +
        '<div class="ext-api-form-field">' +
          '<label for="extKeyExpires">有效期天数（留空 = 永不过期）</label>' +
          '<input id="extKeyExpires" name="expires_in_days" type="number" min="1" max="3650" placeholder="例如：90" />' +
        "</div>" +
      "</div>" +
      '<div class="ext-api-form-foot">' +
        '<span class="ext-api-muted">创建后明文密钥仅显示一次，数据库仅保存 SHA-256 哈希，读写采用独立限流桶互不阻塞。</span>' +
        '<button type="submit" class="btn is-sm is-primary">生成并显示一次性密钥</button>' +
      "</div>" +
    "</form>";

  const body =
    '<div class="ext-api-status-bar">' +
      '<div class="ext-api-status-main">' +
        '<span class="ext-api-badge ' + statusTone + '">' + esc(statusText) + "</span>" +
      "</div>" +
      '<div class="ext-api-endpoints">' +
        '<span class="ext-api-endpoint-item"><span class="ext-api-pill mono">MCP</span><code class="ext-api-endpoint mono" data-ext-mcp-url>' + esc(mcpHttpUrl) + "</code></span>" +
        '<span class="ext-api-endpoint-item"><span class="ext-api-pill mono">REST</span><code class="ext-api-endpoint mono" data-ext-rest-url>' + esc(endpointUrl) + "</code></span>" +
        '<span class="ext-api-endpoint-item"><span class="ext-api-pill mono">OpenAPI</span><code class="ext-api-endpoint mono" data-ext-openapi-url>' + esc(openapiUrl) + "</code></span>" +
      "</div>" +
      (!enabled
        ? '<p class="ext-api-hint">出于默认安全策略，外部记忆 API 初始处于关闭状态（不监听任何端口）。你可以在此处预先创建/管理限定权限的 API Key，并在 AstrBot 插件配置中将 <code class="mono">external_api.enabled</code> 设为开启后点击「同步监听状态」即可免重启启用独立本机回环服务。</p>'
        : "") +
      (listenerError
        ? '<p class="ext-api-hint ext-api-err" data-ext-listener-error>' + esc(listenerError) + "</p>"
        : "") +
      (apiError
        ? '<p class="ext-api-hint ext-api-err">' + esc(apiError) + "</p>"
        : "") +
      renderExternalApiSelfTest(externalApiState.selfTest) +
    "</div>" +
    createFormHtml +
    '<div class="ext-api-section">' +
      '<div class="ext-api-section-head"><h4>API Key 列表</h4><span class="ext-api-muted">' +
        esc(String(keys.filter((k) => k.status === "active").length)) + " 个有效 · 共 " + esc(String(keys.length)) + " 个" +
      "</span></div>" +
      (keys.length
        ? '<div class="ext-api-key-list">' + keys.map(renderExternalApiKeyRow).join("") + "</div>"
        : '<div class="ext-api-empty">尚未创建外部 API Key。点击右上角「+ 创建 API Key」即可生成限定范围与独立读写限流的本机访问密钥。</div>') +
    "</div>" +
    '<div class="ext-api-section">' +
      '<div class="ext-api-section-head">' +
        "<h4>一键接入配置（Streamable HTTP / Stdio MCP · 11 端点 REST / OpenAPI · Harness 协作规则）</h4>" +
        '<button type="button" class="btn is-sm" data-ext-copy-mcp>一键复制当前配置</button>' +
      "</div>" +
      renderHarnessTabsHtml(activeTab, "data-ext-config-tab") +
      '<pre class="ext-api-code-block mono' + (activeTab === "agents_md" ? " is-prose" : "") + '" data-ext-mcp-snippet>' + esc(activeSnippet) + "</pre>" +
    "</div>" +
    '<div class="ext-api-section">' +
      '<div class="ext-api-section-head"><h4>最近调用审计</h4><span class="ext-api-muted">仅记录前缀、路径、状态码与耗时，异步批量落盘不阻塞读请求</span></div>' +
      (auditLogs.length
        ? '<div class="ext-api-audit-list">' + auditLogs.map(renderExternalApiAuditRow).join("") + "</div>"
        : '<div class="ext-api-empty">暂无外部 API 调用记录。</div>') +
    "</div>";

  return (
    '<div id="externalApiCard" class="ext-api-wrap">' +
    card(
      "外部记忆 API 与 MCP 桥接",
      "默认关闭 · 仅回环 + DNS Origin 防护 · 原生 Streamable HTTP /mcp + 11 端点 OpenAPI · 读写独立限流与审计",
      body,
      actions,
      "ext-api-card"
    ) +
    "</div>"
  );
}

function mountExternalApiConsole(node, data) {
  const slot = $("#externalApiSlot", node);
  if (!slot) return;

  const rerender = () => {
    slot.innerHTML = renderExternalApiConsole(externalApiState.data, externalApiState.error);
    bind();
  };

  const refreshFromServer = async () => {
    try {
      externalApiState.data = await apiPost("/maintenance/external-api-keys", { action: "list", audit_limit: 25 });
      externalApiState.error = "";
    } catch (error) {
      externalApiState.error = (error && error.message) || "外部 API 控制台加载失败";
    }
    rerender();
  };

  const runSelfTest = async () => {
    externalApiState.selfTestBusy = true;
    rerender();
    try {
      const report = await apiPost("/maintenance/external-api-keys", { action: "self_test" });
      externalApiState.selfTest = report;
      toast(report && report.ready ? "本机外部记忆接口连通就绪" : "连通自检完成，请查看诊断提示");
    } catch (error) {
      externalApiState.selfTest = {
        ready: false,
        latency_ms: 0,
        summary: (error && error.message) || "连通性测试请求失败",
        checks: [],
      };
      toast("本机连通性测试失败");
    } finally {
      externalApiState.selfTestBusy = false;
      rerender();
    }
  };

  const runReconcile = async () => {
    externalApiState.reconcileBusy = true;
    rerender();
    try {
      const res = await apiPost("/maintenance/external-api-keys", { action: "reconcile" });
      const act = compact(res && res.action);
      const msg =
        act === "started"
          ? "已启动独立本机回环监听"
          : act === "restarted"
            ? "已按最新配置热重启本机监听"
            : act === "stopped"
              ? "已按最新配置停止本机监听"
              : act === "error"
                ? compact(res && res.listener_error) || "同步监听状态失败"
                : "监听状态已与当前配置一致";
      toast(msg);
      await refreshFromServer();
    } catch (error) {
      toast((error && error.message) || "同步监听状态失败");
    } finally {
      externalApiState.reconcileBusy = false;
      rerender();
    }
  };

  const bind = () => {
    const toggleBtn = $("[data-ext-toggle-create]", slot);
    if (toggleBtn) {
      toggleBtn.addEventListener("click", () => {
        externalApiState.createOpen = !externalApiState.createOpen;
        rerender();
        if (externalApiState.createOpen) {
          const input = $("#extKeyName", slot);
          if (input) input.focus();
        }
      });
    }

    const reconcileBtn = $("[data-ext-reconcile]", slot);
    if (reconcileBtn) {
      reconcileBtn.addEventListener("click", runReconcile);
    }

    const selfTestBtn = $("[data-ext-self-test]", slot);
    if (selfTestBtn) {
      selfTestBtn.addEventListener("click", runSelfTest);
    }

    const cfgBtn = $("[data-ext-open-config]", slot);
    if (cfgBtn) {
      cfgBtn.addEventListener("click", () => {
        state.configModule = "external_api";
        go("config");
      });
    }

    const refreshBtn = $("[data-ext-refresh]", slot);
    if (refreshBtn) {
      refreshBtn.addEventListener("click", async () => {
        try {
          await withBusy("刷新外部 API 状态…", refreshFromServer);
        } catch (error) {
          toast("刷新外部 API 状态失败：" + ((error && error.message) || "请稍后重试"), "error");
        }
      });
    }

    $$("[data-ext-config-tab]", slot).forEach((tabBtn) => {
      tabBtn.addEventListener("click", () => {
        externalApiState.configTab = tabBtn.dataset.extConfigTab || "mcp_http";
        rerender();
      });
    });

    const copyMcpBtn = $("[data-ext-copy-mcp]", slot);
    if (copyMcpBtn) {
      copyMcpBtn.addEventListener("click", async () => {
        const snippetEl = $("[data-ext-mcp-snippet]", slot);
        const text = snippetEl ? snippetEl.textContent || "" : "";
        const ok = await copyTextValue(text);
        toast(ok ? "已复制当前接入配置" : "复制失败，请手动选中复制");
      });
    }

    const form = $("#extApiCreateForm", slot);
    if (form) {
      const applyPresetToForm = (presetId) => {
        const p = EXTERNAL_API_KEY_PRESETS[presetId] || EXTERNAL_API_KEY_PRESETS.readonly;
        externalApiState.preset = p.id;
        $$("[data-ext-preset]", form).forEach((btn) => {
          const isOn = (btn.dataset.extPreset || "") === p.id;
          btn.classList.toggle("is-active", isOn);
          btn.setAttribute("aria-pressed", isOn ? "true" : "false");
        });
        const hintEl = $("[data-ext-preset-hint]", form);
        if (hintEl) hintEl.textContent = p.hint;
        if (p.id !== "custom") {
          const readEl = $('input[name="scope_read"]', form);
          const writeEl = $('input[name="scope_write"]', form);
          const rpmEl = $("#extKeyRpm", form);
          const writeRpmEl = $("#extKeyWriteRpm", form);
          const capEl = $("#extKeyMaxResults", form);
          if (readEl) readEl.checked = p.scopes.includes("read");
          if (writeEl) writeEl.checked = p.scopes.includes("write");
          if (rpmEl) rpmEl.value = String(p.rate_limit_rpm);
          if (writeRpmEl) writeRpmEl.value = String(p.write_limit_rpm || 20);
          if (capEl) capEl.value = String(p.max_results_cap);
        }
      };

      $$("[data-ext-preset]", form).forEach((btn) => {
        btn.addEventListener("click", () => applyPresetToForm(btn.dataset.extPreset || "readonly"));
      });

      const markCustom = () => {
        if (externalApiState.preset !== "custom") {
          applyPresetToForm("custom");
        }
      };
      ['input[name="scope_read"]', 'input[name="scope_write"]', "#extKeyRpm", "#extKeyWriteRpm", "#extKeyMaxResults"].forEach((sel) => {
        const el = $(sel, form);
        if (el) el.addEventListener("change", markCustom);
      });

      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const name = compact($("#extKeyName", form) && $("#extKeyName", form).value);
        if (!name) {
          toast("请先填写 API Key 名称");
          return;
        }
        const scopes = [];
        if ($('input[name="scope_read"]', form) && $('input[name="scope_read"]', form).checked) scopes.push("read");
        if ($('input[name="scope_write"]', form) && $('input[name="scope_write"]', form).checked) scopes.push("write");
        if (!scopes.length) {
          toast("请至少勾选 read 或 write 权限");
          return;
        }
        const allowedScopes = [];
        if ($('input[name="mem_private"]', form) && $('input[name="mem_private"]', form).checked) allowedScopes.push("private");
        if ($('input[name="mem_group"]', form) && $('input[name="mem_group"]', form).checked) allowedScopes.push("group");
        const allowedPersonas = compact($("#extKeyPersonas", form) && $("#extKeyPersonas", form).value);
        const allowedUsers = compact($("#extKeyUsers", form) && $("#extKeyUsers", form).value);
        const rpm = int($("#extKeyRpm", form) && $("#extKeyRpm", form).value) || 60;
        const writeRpm = int($("#extKeyWriteRpm", form) && $("#extKeyWriteRpm", form).value) || 20;
        const maxResultsCap = int($("#extKeyMaxResults", form) && $("#extKeyMaxResults", form).value) || 20;
        const expiresRaw = compact($("#extKeyExpires", form) && $("#extKeyExpires", form).value);
        const payload = {
          action: "create",
          name,
          scopes,
          allowed_scopes: allowedScopes,
          allowed_personas: allowedPersonas,
          allowed_user_ids: allowedUsers,
          rate_limit_rpm: rpm,
          write_limit_rpm: writeRpm,
          max_results_cap: maxResultsCap,
        };
        if (expiresRaw) payload.expires_in_days = int(expiresRaw);

        try {
          await withBusy("创建 API Key…", async () => {
            const created = await apiPost("/maintenance/external-api-keys", payload);
            externalApiState.createOpen = false;
            await refreshFromServer();
            openExternalKeyRevealModal(
              created,
              externalApiEndpointUrl(created || externalApiState.data),
              (created && created.script_path) || (externalApiState.data && externalApiState.data.script_path),
              {
                mcpHttpUrl: externalApiMcpUrl(created || externalApiState.data),
                openapiUrl: externalApiOpenApiUrl(created || externalApiState.data),
              }
            );
          });
        } catch (error) {
          toast("创建 API Key 失败：" + ((error && error.message) || "请稍后重试"), "error");
        }
      });
    }

    $$("[data-ext-revoke]", slot).forEach((btn) => {
      btn.addEventListener("click", async () => {
        const keyId = btn.dataset.extRevoke || "";
        const keyName = btn.dataset.extRevokeName || keyId;
        const confirmed = await showInlineConfirmation(
          "吊销 API Key",
          "确定吊销密钥「" + keyName + "」？吊销后立即失效且不可恢复。",
          "确认吊销"
        );
        if (!confirmed) return;
        try {
          await withBusy("吊销 API Key…", async () => {
            await apiPost("/maintenance/external-api-keys", { action: "revoke", key_id: keyId });
            toast("已吊销密钥 " + keyName);
            await refreshFromServer();
          });
        } catch (error) {
          toast("吊销 API Key 失败：" + ((error && error.message) || "请稍后重试"), "error");
        }
      });
    });
  };

  externalApiState.data = data.externalApi || null;
  externalApiState.error = data.externalApiError || "";
  bind();
}

defineView("external", {
  title: "外部接口与 MCP 桥接",
  navLabel: "外部接口",
  eyebrow: "Bridge · External & MCP",
  hint: "管理本机受限外部记忆 API Key / MCP 桥接，并按来源查看外部写入的记忆",
  primaryFocusSelector: "#externalApiCard, .card",
  async load(_opts, reqCtx) {
    const reqOpts = reqCtx && reqCtx.signal ? { signal: reqCtx.signal } : undefined;
    let externalApi = null;
    let externalApiError = "";
    const [pool] = await Promise.all([
      loadPool(reqOpts),
      apiPost("/maintenance/external-api-keys", { action: "list", audit_limit: 25 }, reqOpts)
        .then((res) => {
          externalApi = res;
        })
        .catch((err) => {
          externalApiError = (err && err.message) || "外部 API 控制台暂不可用";
        }),
    ]);
    const external = pool.filter((memory) => {
      const source = compact(memory.source_plugin);
      return source && source !== "self" && source !== "astrbot_plugin_memory_companion";
    });
    const bySource = {};
    external.forEach((memory) => {
      const source = compact(memory.source_plugin);
      bySource[source] = bySource[source] || { count: 0, types: {}, latest: "" };
      bySource[source].count += 1;
      const type = compact(memory.memory_type) || "unknown";
      bySource[source].types[type] = (bySource[source].types[type] || 0) + 1;
      const ts = compact(memory.created_at);
      if (ts > bySource[source].latest) bySource[source].latest = ts;
    });
    return {
      external,
      bySource,
      poolSize: pool.length,
      capped: external.length >= pool.length && pool.length >= 800,
      externalApi,
      externalApiError,
    };
  },
  render(data) {
    const external = data.external || [];
    const bySource = data.bySource || {};
    const sources = Object.keys(bySource).sort((a, b) => bySource[b].count - bySource[a].count);

    const sourceCards = sources.length
      ? sources
          .map((source) => {
            const info = bySource[source];
            const types = Object.entries(info.types)
              .sort((a, b) => b[1] - a[1])
              .slice(0, 3)
              .map((entry) => (TYPE_LABEL[entry[0]] || entry[0]) + " " + entry[1])
              .join(" · ");
            return (
              '<button class="scope-card" type="button" data-tone="external" data-goto="inspect" data-filter="external:' + esc(source) + '">' +
              '<div class="scope-top">' + icon("plug", "scope-icon") + '<span class="scope-count">' + fmtInt(info.count) + " 条</span></div>" +
              '<div class="scope-body"><div class="scope-name">' + esc(source) + "</div>" +
              '<div class="scope-desc">' + esc(types || "无类型信息") + "</div></div>" +
              '<div class="scope-bar"><i style="width:' + ((info.count / Math.max(1, external.length)) * 100).toFixed(1) + '%"></i></div>' +
              '<div class="scope-foot"><span>最近 ' + esc(fmtDate(info.latest)) + "</span><span>查看 ›</span></div></button>"
            );
          })
          .join("")
      : emptyState("没有外部写入的记忆", "其他插件或外部 MCP 客户端写入记忆后，会按来源归类显示在这里。");

    const rows = external.length
      ? external
          .slice(0, 60)
          .map((memory) => memoryRow(memory))
          .join("")
      : "";

    return (
      '<div class="grid" style="gap:16px">' +
      '<div id="externalApiSlot">' + renderExternalApiConsole(data.externalApi, data.externalApiError) + "</div>" +
      (data.capped
        ? card("抽样提示", "", '<p style="font-size:12px;color:var(--text-2)">当前统计基于最近 ' + fmtInt(data.poolSize) + " 条记忆抽样，实际数量可能更多。</p>")
        : "") +
      '<div class="section-label"><h2>来源插件与外部写入</h2><span class="section-note">' + sources.length + " 个来源 · 共 " + fmtInt(external.length) + " 条</span></div>" +
      '<div class="grid g3">' + sourceCards + "</div>" +
      (rows ? card("最近写入", "最多显示 60 条", '<div class="row-list">' + rows + "</div>") : "") +
      "</div>"
    );
  },
  mount(node, data) {
    mountExternalApiConsole(node, data);
    $$("[data-memory]", node).forEach((row) => {
      row.addEventListener("click", () => openMemory(row.dataset.memory));
    });
    if (state.pendingViewFocus && state.pendingViewFocus.viewId === "external") {
      const targetId = compact(state.pendingViewFocus.target);
      state.pendingViewFocus = null;
      const el =
        typeof resolveSearchFocusTarget === "function"
          ? resolveSearchFocusTarget(targetId, node, { fallbackSelectors: ["#externalApiCard", ".card"] })
          : (targetId ? $("#" + targetId.replace(/[^a-zA-Z0-9_-]/g, "\\$&"), node) : null) || $("#externalApiCard", node) || $(".card", node);
      if (el) {
        if (typeof scrollSearchTargetSettled === "function") {
          scrollSearchTargetSettled(el, { block: "start", highlight: true, scope: node });
        } else {
          if (typeof el.scrollIntoView === "function") {
            try {
              el.scrollIntoView({ behavior: prefersReducedMotion() ? "auto" : "smooth", block: "start" });
            } catch (error) { /* 忽略 */ }
          }
          if (el.classList) {
            el.classList.remove("is-search-hit");
            void el.offsetWidth;
            el.classList.add("is-search-hit");
            if (typeof window !== "undefined" && window && typeof window.setTimeout === "function") {
              window.setTimeout(() => el.classList.remove("is-search-hit"), 2200);
            }
          }
        }
      }
    }
  },
});

/* ============================================================
   视图：历史聊天导入
   ============================================================ */
const importState = { tab: "qq", caps: null, importCaps: null, preview: null, telegramSelection: null, status: null, batchId: "", selectedFile: null, uploadController: null, uploadError: "" };

function previewSummary(result) {
  if (!result || typeof result !== "object") return "";
  const stats = result.stats && typeof result.stats === "object" ? result.stats : {};
  const speakers = Array.isArray(stats.speakers) ? stats.speakers : Object.keys(stats.speakers || {});
  const firstTime = compact(stats.first_at || stats.first_time);
  const lastTime = compact(stats.last_at || stats.last_time);
  const kindLabels = {
    telegram_export: "Telegram Desktop 导出",
    qq_chat_exporter: "QQChatExporter JSON",
    qq_history_reader: "QQ 好友历史读取",
    text_file: "文本记录文件",
  };
  const pairs = [
    ["来源", compact(result.source_name)],
    ["类型", kindLabels[compact(result.source_kind)] || compact(result.source_kind)],
    ["消息数", int(stats.message_count ?? stats.messages ?? stats.total ?? 0)],
    ["说话人", speakers.length ? speakers.join(" / ") : "-"],
    ["时间跨度", firstTime && lastTime ? firstTime + " → " + lastTime : "-"],
    ["截断", result.truncated ? "是" : "否"],
  ].filter((row) => row[1] !== "" && row[1] !== "-" || row[0] === "截断");
  return '<dl class="kv">' + pairs.map((row) => "<dt>" + esc(row[0]) + "</dt><dd>" + esc(row[1]) + "</dd>").join("") + "</dl>";
}

function telegramChatTypeLabel(chatType) {
  const labels = {
    personal_chat: "私聊",
    bot_chat: "Bot 私聊",
    saved_messages: "收藏夹",
    private_group: "私密群组",
    public_group: "公开群组",
    private_supergroup: "超级群组",
    public_supergroup: "公开超级群组",
    private_channel: "私密频道",
    public_channel: "公开频道",
  };
  return labels[compact(chatType).toLowerCase()] || compact(chatType) || "会话";
}

function telegramSelectionHtml(selection) {
  const chats = Array.isArray(selection && selection.chats) ? selection.chats : [];
  const options = chats
    .map((chat) => {
      const id = compact(chat.chat_id);
      const name = compact(chat.name) || id;
      const typeText = telegramChatTypeLabel(chat.chat_type);
      const count = int(chat.message_count);
      const suffix = chat.is_private === false ? " · 非私聊" : "";
      return (
        '<option value="' + esc(id) + '">' +
        esc(name + "（" + typeText + " · " + count + " 条" + suffix + "）") +
        "</option>"
      );
    })
    .join("");
  return (
    '<div class="config-form">' +
    '<p class="tg-picker-meta">检测到 Telegram 全量多会话导出，共 ' + fmtInt(chats.length) + " 个会话。请选择一个私聊会话继续解析（无需重新上传文件）：</p>" +
    '<label class="field"><span>筛选会话</span><input id="tgChatFilter" type="search" placeholder="按会话名称或 ID 过滤" autocomplete="off" /></label>' +
    '<label class="field"><span>目标会话</span><select id="tgChatSelect" class="tg-chat-select">' +
      (options || '<option value="">未找到可选会话</option>') +
    "</select></label>" +
    '<div class="pill-row">' +
      '<button class="btn is-primary" type="button" id="tgSelectConfirmBtn"' + (chats.length ? "" : " disabled") + ">解析所选会话</button>" +
      '<button class="btn is-ghost" type="button" id="tgSelectCancelBtn">取消</button>' +
    "</div>" +
    "</div>"
  );
}

function speakerConfirmHtml(result) {
  const stats = (result && result.stats && typeof result.stats === "object" ? result.stats : {});
  const speakers = Array.isArray(stats.speakers) ? stats.speakers : Object.keys(stats.speakers || {});
  const suggestions = Array.isArray(result.speaker_suggestions) ? result.speaker_suggestions : [];
  const identity = (result && result.identity_context && typeof result.identity_context === "object") ? result.identity_context : {};
  const matches = identity.matches && typeof identity.matches === "object" ? identity.matches : {};
  const botInfo = identity.bot && typeof identity.bot === "object" ? identity.bot : {};
  const targetUsers = Array.isArray(identity.target_users) ? identity.target_users : [];
  const firstTargetUser = targetUsers[0] && typeof targetUsers[0] === "object" ? targetUsers[0] : {};
  const defaultPlatform = compact(result && result.source_kind) === "telegram_export" ? "telegram" : "qq";

  const rows = speakers
    .map((speaker) => {
      const suggestion = suggestions.find((item) => compact(item.speaker) === compact(speaker));
      const suggestedRole = compact(suggestion && (suggestion.suggested_role || suggestion.role));
      const role = suggestedRole === "bot" || suggestedRole === "user"
        ? suggestedRole
        : (matches[speaker] ? "bot" : "user");
      const entity =
        compact(suggestion && suggestion.entity_id) ||
        compact(matches[speaker] && (matches[speaker].entity_id || matches[speaker].id)) ||
        "";
      return (
        '<div class="acl-row speaker-map-row">' +
        '<div class="acl-node"><b>' + esc(speaker) + "</b></div>" +
        '<select data-speaker="' + esc(speaker) + '" class="speaker-role">' +
          '<option value="user"' + (role === "bot" ? "" : " selected") + ">用户</option>" +
          '<option value="bot"' + (role === "bot" ? " selected" : "") + ">Bot</option>" +
        "</select>" +
        '<input data-speaker-id="' + esc(speaker) + '" class="speaker-entity" type="text" value="' + esc(entity) + '" placeholder="实体 ID（可留空）" />' +
        "</div>"
      );
    })
    .join("");

  return (
    '<div class="section-label" style="margin-top:4px"><h2>确认身份</h2><span class="section-note">必须恰好一个 Bot，至少一个用户</span></div>' +
    (rows || '<p class="section-note">未能解析出说话人。</p>') +
    '<div class="grid g3" style="margin-top:12px">' +
      '<label class="field"><span>目标用户 ID</span><input id="impUserId" type="text" value="' + esc(compact(firstTargetUser.user_id)) + '" placeholder="例如 QQ 号或 Telegram 用户 ID" /></label>' +
      '<label class="field"><span>目标用户名称</span><input id="impUserName" type="text" value="' + esc(compact(firstTargetUser.name)) + '" placeholder="可留空" /></label>' +
      '<label class="field"><span>目标 Bot ID</span><input id="impBotId" type="text" placeholder="多 Bot 时必填" value="' + esc(compact(botInfo.bot_id) || compact(botInfo.id)) + '" /></label>' +
      '<label class="field"><span>平台</span><input id="impPlatform" type="text" value="' + esc(defaultPlatform) + '" /></label>' +
      '<label class="field"><span>会话 ID</span><input id="impSession" type="text" placeholder="留空自动推断" /></label>' +
      '<label class="field"><span>关联人物 ID</span><input id="impPersonId" type="text" placeholder="person_...（可留空）" /></label>' +
    "</div>" +
    '<div class="pill-row" style="margin-top:12px">' +
      '<button class="btn is-primary" type="button" id="impStartBtn">开始生成记忆</button>' +
      '<button class="btn is-ghost" type="button" id="impDiscardBtn">放弃预览</button>' +
    "</div>"
  );
}

defineView("chatimport", {
  title: "历史聊天导入",
  navLabel: "历史聊天",
  eyebrow: "Import · Chat",
  hint: "支持 QQ 直接读取、TXT/LOG/Markdown、QQChatExporter JSON、Telegram Desktop result.json 与 data/ 白名单本地直读",
  primaryFocusSelector: "#chatImportPrimaryCard, .card",
  async load(options, reqCtx) {
    const apiGet = createScopedApiGet(reqCtx && reqCtx.signal);
    const opts = options || {};
    const pendingTarget = state.pendingViewFocus && state.pendingViewFocus.viewId === "chatimport"
      ? compact(state.pendingViewFocus.target)
      : "";
    if (opts.submode === "file" || opts.tab === "file" || pendingTarget === "fileDrop") {
      importState.tab = "file";
    } else if (opts.submode === "qq" || opts.tab === "qq") {
      importState.tab = "qq";
    }
    importState.importCaps = await apiTry(() => apiGet("/conversation-import/capabilities"), importState.importCaps);
    if (importState.tab === "qq" && !importState.caps) {
      importState.caps = await apiTry(() => apiGet("/conversation-import/qq/capabilities"), null);
    }
    if (importState.batchId) {
      importState.status = await apiTry(
        () => apiGet("/conversation-import/status?batch_id=" + encodeURIComponent(importState.batchId)),
        null
      );
    }
    return {
      caps: importState.caps,
      importCaps: importState.importCaps,
      preview: importState.preview,
      telegramSelection: importState.telegramSelection,
      status: importState.status,
      tab: importState.tab,
      uploadError: importState.uploadError,
    };
  },
  render(data) {
    const caps = data.caps || {};
    const importCaps = data.importCaps || {};
    const maxUploadMb = int(importCaps.max_upload_mb) || 32;
    const chunkThresholdMb = ((int(importCaps.chunk_threshold_bytes) || 4194304) / 1048576).toFixed(0);
    const adapters = Array.isArray(caps.adapters) ? caps.adapters : [];
    const available = caps.available === true;
    const adapterError = adapters.map((item) => compact(item.error)).find((value) => value) || "";

    const qqPanel =
      '<div class="config-form">' +
      '<label class="field"><span>当前 Bot 连接</span><select id="qqPlatform"' + (available ? "" : " disabled") + ">" +
        (adapters.length
          ? adapters.map((p) => '<option value="' + esc(compact(p.platform_id)) + '">' + esc(compact(p.platform_name) || compact(p.platform_id)) + "</option>").join("")
          : '<option value="">等待能力检测</option>') +
      "</select></label>" +
      '<label class="field"><span>目标好友 QQ</span><input id="qqUserId" type="text" inputmode="numeric" placeholder="输入纯数字 QQ 号" /></label>' +
      '<div class="grid g2" style="gap:10px">' +
        '<label class="field"><span>开始时间</span><input id="qqStart" type="datetime-local" /></label>' +
        '<label class="field"><span>结束时间</span><input id="qqEnd" type="datetime-local" /></label>' +
      "</div>" +
      '<div class="pill-row">' +
        '<button class="btn is-sm is-ghost" type="button" id="qqCapBtn">重新检测</button>' +
        '<button class="btn is-primary" type="button" id="qqPreviewBtn">读取并生成预览</button>' +
      "</div>" +
      (caps.available === false ? '<p class="section-note">' + esc(adapterError || "当前连接不支持读取历史") + "</p>" : "") +
      "</div>";

    const localDirHint = renderAllowedPathHint(
      "白名单本地导入目录（填写相对此目录的路径）",
      compact(importCaps.default_local_dir) || compact(importCaps.allowed_local_root)
    );

    const filePanel =
      '<div class="config-form">' +
      '<label class="dropzone" id="fileDrop" for="fileInput">' +
        '<span aria-hidden="true" style="font-size:20px">＋</span>' +
        "<b>拖入聊天记录，或点击选择文件</b>" +
        "<small>支持 TXT、LOG、Markdown、QQChatExporter JSON 与 Telegram Desktop result.json，最大 " + esc(maxUploadMb) + " MiB（超过 " + esc(chunkThresholdMb) + " MiB 自动分片）</small>" +
      "</label>" +
      '<input id="fileInput" type="file" accept=".txt,.log,.md,.json,text/plain,text/markdown,application/json" style="display:none" />' +
      '<label class="field is-inline"><span>缺失年份</span><input id="fileBaseYear" type="number" min="1970" max="2200" placeholder="通常留空" /></label>' +
      '<div class="pill-row"><button class="btn is-primary" type="button" id="filePreviewBtn" disabled>解析并预览</button></div>' +
      '<p class="section-note" id="fileMeta">尚未选择文件</p>' +
      '<div class="import-progress-card" id="fileProgressCard" hidden aria-live="polite">' +
        '<div class="import-progress-head">' +
          '<span class="import-progress-name" id="fileProgressName">-</span>' +
          '<span class="import-progress-pct" id="fileProgressPct">0%</span>' +
        "</div>" +
        '<div class="import-progress-track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0" id="fileProgressTrack">' +
          '<div class="import-progress-fill" id="fileProgressFill"></div>' +
        "</div>" +
        '<div class="import-progress-foot">' +
          '<span class="import-progress-detail" id="fileProgressDetail">准备上传…</span>' +
          '<button class="btn is-sm is-danger" type="button" id="fileCancelBtn">取消上传</button>' +
        "</div>" +
      "</div>" +
      '<div class="import-error-box" id="fileUploadError"' + (data.uploadError ? "" : " hidden") + ">" + esc(data.uploadError) + "</div>" +
      '<hr class="import-local-divider" />' +
      '<details class="import-local-block tool-block" id="localDirectBlock">' +
        '<summary><span>服务器本地白名单直读（推荐用于超大文件，零浏览器内存）</span><span class="badge">inbox 白名单</span></summary>' +
        '<div class="import-local-body">' +
          localDirHint +
          '<label class="field"><span>相对文件路径</span><input id="localImportPath" type="text" placeholder="例如：result.json 或 telegram/result.json" autocomplete="off" /></label>' +
          '<p class="section-note">文件需放在上述白名单目录内；仅接受相对路径，自动拦截 ..、绝对路径与符号链接越权。</p>' +
          '<div class="pill-row"><button class="btn is-sm is-primary" type="button" id="localPreviewBtn">本地直读并预览</button></div>' +
        "</div>" +
      "</details>" +
      "</div>";

    const recentPanel =
      '<div class="config-form">' +
      '<div class="pill-row"><button class="btn is-sm" type="button" id="recentRefreshBtn">刷新状态</button></div>' +
      '<div id="recentList"><p class="section-note">点击刷新读取当前导入状态。</p></div>' +
      "</div>";

    const tabs = [
      ["qq", "QQ 直接读取"],
      ["file", "文件 / Telegram 导入"],
      ["recent", "最近任务"],
    ]
      .map((item) => '<button class="pill' + (data.tab === item[0] ? " is-active" : "") + '" type="button" data-tab="' + item[0] + '">' + esc(item[1]) + "</button>")
      .join("");

    const output = data.telegramSelection
      ? card(
          "选择 Telegram 会话",
          compact(data.telegramSelection.source_name),
          telegramSelectionHtml(data.telegramSelection)
        )
      : data.preview
        ? card(
            "预览结果",
            compact(data.preview.source_name),
            previewSummary(data.preview) +
              ((data.preview.warnings || []).length
                ? '<div class="tag-row" style="margin-top:8px">' + data.preview.warnings.map((w) => badge(clip(w, 48), "warn")).join("") + "</div>"
                : "") +
              speakerConfirmHtml(data.preview)
          )
        : emptyState("预览会显示在这里", "先选择 QQ 时段、聊天导出文件（含 Telegram result.json）或本地白名单路径。系统只会在你确认身份后开始生成记忆。");

    const statusCard = data.status
      ? card("导入进度", compact(data.status.state) || "进行中", '<pre style="margin:0;font-size:11.5px;line-height:1.6;color:var(--text-2);white-space:pre-wrap;word-break:break-all">' + esc(jsonPreview(data.status.result || data.status)) + "</pre>" +
          (importState.batchId
            ? '<div class="pill-row" style="margin-top:12px">' +
              '<button class="btn is-sm" type="button" id="impPauseBtn">暂停</button>' +
              '<button class="btn is-sm" type="button" id="impResumeBtn">继续</button>' +
              '<button class="btn is-sm is-danger" type="button" id="impRollbackBtn">回滚批次</button>' +
              "</div>"
            : ""))
      : "";

    return (
      '<div class="grid" style="gap:16px">' +
      '<div class="section-label"><h2>选择来源</h2><span class="section-note">QQ、Telegram 与文本文件共用身份确认与记忆整理流程</span></div>' +
      '<div class="pill-row">' + tabs + "</div>" +
      '<div class="grid split-2">' +
        '<div id="chatImportPrimaryCard" style="display:grid">' +
        card(
          data.tab === "qq" ? "QQ 直接读取" : data.tab === "file" ? "文件 / Telegram 导入" : "最近任务",
          data.tab === "qq" ? "通过 NapCat / aiocqhttp 好友历史接口读取" : data.tab === "file" ? "支持大文件自动分片上传与 data/ 本地直读" : "查看、继续或回滚批次",
          data.tab === "qq" ? qqPanel : data.tab === "file" ? filePanel : recentPanel
        ) +
        "</div>" +
        '<div style="display:grid;gap:16px">' + output + statusCard + "</div>" +
      "</div>" +
      "</div>"
    );
  },
  mount(node) {
    const applyImportPreviewResponse = (rawResult) => {
      const body = rawResult && rawResult.result ? rawResult.result : rawResult;
      importState.uploadError = "";
      if (body && body.needs_chat_selection === true) {
        importState.preview = null;
        importState.telegramSelection = body;
        toast("检测到 Telegram 多会话导出，请选择目标会话", "ok");
      } else {
        importState.telegramSelection = null;
        importState.preview = body;
        toast("预览已生成", "ok");
      }
      go("chatimport");
    };

    $$("[data-tab]", node).forEach((button) => {
      button.addEventListener("click", () => {
        importState.tab = button.dataset.tab;
        go("chatimport");
      });
    });

    $$("[data-copy-path]", node).forEach((button) => {
      button.addEventListener("click", async () => {
        const ok = await copyTextValue(button.dataset.copyPath || "");
        toast(ok ? "目录路径已复制" : "复制失败，请手动选中复制", ok ? "ok" : "warn");
      });
    });

    const qqCap = $("#qqCapBtn", node);
    if (qqCap) {
      qqCap.addEventListener("click", async () => {
        await withBusy("正在检测能力…", async () => {
          importState.caps = await apiTry(() => apiGet("/conversation-import/qq/capabilities"), null);
          toast("能力检测完成", "ok");
          go("chatimport");
        });
      });
    }

    const qqPreview = $("#qqPreviewBtn", node);
    if (qqPreview) {
      qqPreview.addEventListener("click", async () => {
        const payload = {
          platform_id: $("#qqPlatform", node).value,
          user_id: $("#qqUserId", node).value.trim(),
          start_at: $("#qqStart", node).value,
          end_at: $("#qqEnd", node).value,
        };
        if (!payload.user_id) {
          toast("请填写目标好友 QQ", "error");
          return;
        }
        await withBusy("正在读取历史…", async () => {
          try {
            const result = await apiPost("/conversation-import/qq/preview", payload);
            const preview = result.result || result;
            const previewStats = preview && preview.stats && typeof preview.stats === "object" ? preview.stats : {};
            const messageCount = int(previewStats.message_count ?? previewStats.messages ?? 0);
            if (!preview || messageCount <= 0) {
              toast("没读到这个 QQ 号的历史消息：确认号是否填对、时间范围覆盖到聊天、当前连接支持读取历史", "warn");
              return;
            }
            importState.telegramSelection = null;
            importState.preview = preview;
            toast("预览已生成：" + messageCount + " 条消息", "ok");
            go("chatimport");
          } catch (error) {
            toast("读取失败：" + (error.message || error), "error");
          }
        }, 1200);
      });
    }

    const fileInput = $("#fileInput", node);
    const fileDrop = $("#fileDrop", node);
    const fileMeta = $("#fileMeta", node);
    const filePreview = $("#filePreviewBtn", node);
    const fileProgressCard = $("#fileProgressCard", node);
    const fileProgressName = $("#fileProgressName", node);
    const fileProgressPct = $("#fileProgressPct", node);
    const fileProgressTrack = $("#fileProgressTrack", node);
    const fileProgressFill = $("#fileProgressFill", node);
    const fileProgressDetail = $("#fileProgressDetail", node);
    const fileCancelBtn = $("#fileCancelBtn", node);
    const fileUploadError = $("#fileUploadError", node);

    const setUploadError = (msg) => {
      const cleanMsg = compact(msg);
      importState.uploadError = cleanMsg;
      if (!fileUploadError) return;
      fileUploadError.textContent = cleanMsg;
      fileUploadError.hidden = !cleanMsg;
    };

    const setSelectedFile = (file) => {
      importState.selectedFile = file || null;
      setUploadError("");
      if (!file) {
        if (fileMeta) fileMeta.textContent = "尚未选择文件";
        if (filePreview) filePreview.disabled = true;
        return;
      }
      const importCaps = importState.importCaps || {};
      const threshold = int(importCaps.chunk_threshold_bytes) || 4194304;
      const modeHint = file.size > threshold ? "将自动分片上传" : "直传模式";
      if (fileMeta) {
        fileMeta.textContent = file.name + " · " + (file.size / 1048576).toFixed(2) + " MiB · " + modeHint;
      }
      if (filePreview) filePreview.disabled = false;
    };

    if (fileInput) {
      fileInput.addEventListener("change", () => {
        const file = fileInput.files && fileInput.files[0];
        if (!file) return;
        setSelectedFile(file);
      });
    }

    if (fileDrop) {
      ["dragenter", "dragover"].forEach((evName) => {
        fileDrop.addEventListener(evName, (event) => {
          event.preventDefault();
          fileDrop.classList.add("is-over");
        });
      });
      ["dragleave", "drop"].forEach((evName) => {
        fileDrop.addEventListener(evName, (event) => {
          event.preventDefault();
          fileDrop.classList.remove("is-over");
        });
      });
      fileDrop.addEventListener("drop", (event) => {
        const dropped = event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files[0];
        if (dropped) setSelectedFile(dropped);
      });
    }

    if (fileCancelBtn) {
      fileCancelBtn.addEventListener("click", () => {
        if (importState.uploadController) {
          importState.uploadController.abort();
        }
      });
    }

    if (filePreview) {
      filePreview.addEventListener("click", async () => {
        const file = importState.selectedFile || (fileInput && fileInput.files && fileInput.files[0]);
        if (!file) return;
        const uploader = window.MemoryChatImportUploader;
        const importCaps = importState.importCaps || {};
        const baseYear = int($("#fileBaseYear", node).value) || 0;
        const controller = typeof AbortController === "function" ? new AbortController() : null;
        importState.uploadController = controller;
        setUploadError("");
        filePreview.disabled = true;

        const updateProgressUi = (info) => {
          if (!fileProgressCard) return;
          fileProgressCard.hidden = false;
          const pct = clamp(int(info.percent), 0, 100);
          if (fileProgressName) fileProgressName.textContent = file.name;
          if (fileProgressPct) fileProgressPct.textContent = pct + "%";
          if (fileProgressTrack) fileProgressTrack.setAttribute("aria-valuenow", String(pct));
          if (fileProgressFill) {
            fileProgressFill.style.width = pct + "%";
            fileProgressFill.classList.toggle("is-done", info.phase === "done");
          }
          if (fileProgressDetail) {
            const upMb = (Number(info.uploadedBytes || 0) / 1048576).toFixed(2);
            const totMb = (Number(info.totalBytes || file.size) / 1048576).toFixed(2);
            if (info.phase === "completing") {
              fileProgressDetail.textContent = totMb + " / " + totMb + " MiB · 正在校验 SHA-256 并流式解析…";
            } else if (info.phase === "done") {
              fileProgressDetail.textContent = totMb + " / " + totMb + " MiB · 上传与解析完成";
            } else if (info.mode === "chunked") {
              fileProgressDetail.textContent =
                upMb + " / " + totMb + " MiB · 分片 " + int(info.chunkIndex) + " / " + int(info.totalChunks);
            } else {
              fileProgressDetail.textContent = totMb + " MiB · 正在直传并解析…";
            }
          }
          if (fileCancelBtn) {
            fileCancelBtn.disabled = info.phase === "completing" || info.phase === "done";
          }
        };

        try {
          if (uploader && typeof uploader.uploadChatFile === "function") {
            const result = await uploader.uploadChatFile({
              file,
              baseYear,
              config: importCaps,
              signal: controller ? controller.signal : null,
              onProgress: updateProgressUi,
              transport: {
                directUpload: (body) => apiPost("/conversation-import/upload", {
                  filename: body.filename,
                  content_base64: body.content_base64,
                  base_year: body.base_year,
                  chat_id: body.chat_id,
                }),
                initUpload: (body) => apiPost("/conversation-import/upload/init", body),
                uploadChunk: (body) => apiPost("/conversation-import/upload/chunk", body),
                completeUpload: (body) => apiPost("/conversation-import/upload/complete", body),
                abortUpload: (body) => apiPost("/conversation-import/upload/abort", body),
              },
            });
            applyImportPreviewResponse(result);
          } else {
            const buffer = await file.arrayBuffer();
            let binary = "";
            const bytes = new Uint8Array(buffer);
            for (let i = 0; i < bytes.length; i += 1) binary += String.fromCharCode(bytes[i]);
            await withBusy("正在解析文件…", async () => {
              const result = await apiPost("/conversation-import/upload", {
                filename: file.name,
                content_base64: window.btoa(binary),
                base_year: baseYear,
              });
              applyImportPreviewResponse(result);
            });
          }
        } catch (error) {
          if (uploader && typeof uploader.isAbortError === "function" && uploader.isAbortError(error)) {
            if (fileProgressCard) fileProgressCard.hidden = true;
            toast("已取消上传并清理临时分片", "warn");
          } else {
            const msg = (error && error.message) || String(error || "上传失败");
            setUploadError(msg);
            toast("上传失败：" + msg, "error");
          }
        } finally {
          importState.uploadController = null;
          if (filePreview) filePreview.disabled = !importState.selectedFile;
        }
      });
    }

    const localPreviewBtn = $("#localPreviewBtn", node);
    if (localPreviewBtn) {
      localPreviewBtn.addEventListener("click", async () => {
        const pathInput = $("#localImportPath", node);
        const relPath = pathInput ? pathInput.value.trim() : "";
        if (!relPath) {
          setUploadError("请填写白名单目录内的相对路径，例如 result.json");
          toast("请填写本地相对路径", "error");
          return;
        }
        setUploadError("");
        await withBusy("正在服务端流式直读…", async () => {
          try {
            const result = await apiPost("/conversation-import/local/preview", {
              path: relPath,
              base_year: int($("#fileBaseYear", node).value) || 0,
            });
            applyImportPreviewResponse(result);
          } catch (error) {
            const msg = (error && error.message) || String(error || "本地直读失败");
            setUploadError(msg);
            toast("本地直读失败：" + msg, "error");
          }
        });
      });
    }

    const tgFilter = $("#tgChatFilter", node);
    const tgSelect = $("#tgChatSelect", node);
    if (tgFilter && tgSelect && importState.telegramSelection) {
      const allChats = Array.isArray(importState.telegramSelection.chats) ? importState.telegramSelection.chats : [];
      tgFilter.addEventListener("input", () => {
        const q = tgFilter.value.trim().toLowerCase();
        const filtered = q
          ? allChats.filter((chat) =>
              (compact(chat.name) + " " + compact(chat.chat_id) + " " + telegramChatTypeLabel(chat.chat_type))
                .toLowerCase()
                .includes(q)
            )
          : allChats;
        tgSelect.innerHTML = filtered.length
          ? filtered
              .map((chat) => {
                const id = compact(chat.chat_id);
                const label = (compact(chat.name) || id) + "（" + telegramChatTypeLabel(chat.chat_type) + " · " + int(chat.message_count) + " 条" + (chat.is_private === false ? " · 非私聊" : "") + "）";
                return '<option value="' + esc(id) + '">' + esc(label) + "</option>";
              })
              .join("")
          : '<option value="">没有匹配的会话</option>';
      });
    }

    const tgConfirmBtn = $("#tgSelectConfirmBtn", node);
    if (tgConfirmBtn && importState.telegramSelection) {
      tgConfirmBtn.addEventListener("click", async () => {
        const selectedChatId = tgSelect ? tgSelect.value.trim() : "";
        if (!selectedChatId) {
          toast("请选择一个会话", "error");
          return;
        }
        const sel = importState.telegramSelection;
        await withBusy("正在解析所选 Telegram 会话…", async () => {
          try {
            const result = await apiPost("/conversation-import/telegram/select", {
              selection_token: compact(sel.selection_token),
              local_path: compact(sel.local_path),
              chat_id: selectedChatId,
            });
            applyImportPreviewResponse(result);
          } catch (error) {
            toast("解析会话失败：" + ((error && error.message) || error), "error");
          }
        });
      });
    }

    const tgCancelBtn = $("#tgSelectCancelBtn", node);
    if (tgCancelBtn) {
      tgCancelBtn.addEventListener("click", () => {
        importState.telegramSelection = null;
        go("chatimport");
      });
    }

    if (state.pendingViewFocus && state.pendingViewFocus.viewId === "chatimport") {
      const focusId = compact(state.pendingViewFocus.target);
      state.pendingViewFocus = null;
      const focusEl =
        typeof resolveSearchFocusTarget === "function"
          ? resolveSearchFocusTarget(focusId, node, { fallbackSelectors: ["#chatImportPrimaryCard", ".card"] })
          : (focusId ? $("#" + focusId.replace(/[^a-zA-Z0-9_-]/g, "\\$&"), node) : null) ||
            $("#chatImportPrimaryCard", node) ||
            $(".card", node);
      if (focusEl) {
        if (typeof scrollSearchTargetSettled === "function") {
          scrollSearchTargetSettled(focusEl, { block: "center", highlight: true, scope: node });
        } else {
          requestAnimationFrame(() => {
            if (!focusEl.isConnected) return;
            try { focusEl.scrollIntoView({ behavior: prefersReducedMotion() ? "auto" : "smooth", block: "center" }); } catch (_) {}
            focusEl.classList.add("is-search-hit");
            window.setTimeout(() => focusEl.classList.remove("is-search-hit"), 2200);
          });
        }
      }
    }
    const recentRefresh = $("#recentRefreshBtn", node);
    if (recentRefresh) {
      recentRefresh.addEventListener("click", async () => {
        try {
          await withBusy("正在读取状态…", async () => {
            const result = await apiTry(() => apiGet("/conversation-import/status"), null);
            const list = $("#recentList", node);
            const payload = result && result.result ? result.result : result;
            list.innerHTML =
              '<pre style="margin:0;font-size:11.5px;line-height:1.6;color:var(--text-2);white-space:pre-wrap;word-break:break-all">' +
              esc(jsonPreview(payload)) +
              "</pre>";
          });
        } catch (error) {
          toast("读取导入状态失败：" + ((error && error.message) || "请稍后重试"), "error");
        }
      });
    }

    const startBtn = $("#impStartBtn", node);
    if (startBtn) {
      startBtn.addEventListener("click", async () => {
        const speakerMap = {};
        $$(".speaker-role", node).forEach((select) => {
          const idInput = $('[data-speaker-id="' + CSS.escape(select.dataset.speaker) + '"]', node);
          speakerMap[select.dataset.speaker] = {
            role: select.value,
            entity_id: idInput ? idInput.value.trim() : "",
            display_name: select.dataset.speaker,
          };
        });
        const payload = {
          upload_id: compact(importState.preview.upload_id),
          speaker_map: speakerMap,
          user_id: $("#impUserId", node).value.trim(),
          user_name: $("#impUserName", node).value.trim(),
          bot_id: $("#impBotId", node).value.trim(),
          bot_name: "Bot",
          platform: $("#impPlatform", node).value.trim() || "qq",
          session_id: $("#impSession", node).value.trim(),
          subject_person_id: $("#impPersonId", node).value.trim(),
        };
        if (!payload.user_id || !payload.bot_id) {
          toast("请填写目标用户 ID 与 Bot ID", "error");
          return;
        }
        try {
          await withBusy("正在生成记忆…", async () => {
            const result = await apiPost("/conversation-import/start", payload);
            const body = result.result || result;
            importState.batchId = compact(body.batch_id) || compact(body.id);
            importState.preview = null;
            invalidatePool();
            toast("导入已启动", "ok");
            go("chatimport");
          });
        } catch (error) {
          toast("启动导入失败：" + ((error && error.message) || "请稍后重试"), "error");
        }
      });
    }

    const discard = $("#impDiscardBtn", node);
    if (discard) {
      discard.addEventListener("click", () => {
        importState.preview = null;
        go("chatimport");
      });
    }

    const bindBatch = (id, action) => {
      const button = $(id, node);
      if (!button) return;
      button.addEventListener("click", async () => {
        if (action === "rollback") {
          const confirmed = await showInlineConfirmation(
            "回滚导入批次",
            "将撤销该聊天导入批次生成的全部记忆记录，且无法自动还原。确定回滚？",
            "确认回滚",
            true
          );
          if (!confirmed) return;
        }
        try {
          await withBusy("正在处理…", async () => {
            await apiPost("/conversation-import/" + action, { batch_id: importState.batchId });
            invalidatePool();
            toast(action === "rollback" ? "导入批次已回滚" : "操作已提交", "ok");
            go("chatimport");
          });
        } catch (error) {
          toast(
            (action === "rollback" ? "回滚批次失败：" : "批次操作失败：") + ((error && error.message) || "请稍后重试"),
            "error"
          );
        }
      });
    };
    bindBatch("#impPauseBtn", "pause");
    bindBatch("#impResumeBtn", "resume");
    bindBatch("#impRollbackBtn", "rollback");
  },
});

/* ============================================================
   视图：维护与迁移
   ============================================================ */
const PRESET_LABELS = { light: "轻量", standard: "标准", companion: "陪伴" };
let migrateOutput = null;
let migrateDbShrinkReport = null;
let migrateHealthClinicRepair = null;

function describeAutoVacuum(mode) {
  const n = Number(mode);
  if (n === 2) return "增量回收已开启";
  if (n === 1) return "全量自动回收";
  return "未开启增量回收";
}

function describeVacuumMode(mode) {
  const text = compact(mode);
  if (!text || text === "none") return "无须回收";
  if (text === "incremental_vacuum") return "增量无损回收";
  if (text === "full_vacuum_incremental_enabled") return "深度压缩（全量 VACUUM）并开启增量回收";
  if (text.indexOf("disk_usage_unavailable") >= 0) return "无法读取磁盘余量已安全取消深度压缩";
  if (text.indexOf("insufficient_disk_space") >= 0) return "磁盘剩余空间不足已取消深度压缩";
  return text;
}

function renderDbHealthCard(dbHealthRes, shrinkReport) {
  const actions =
    '<button class="btn is-sm" type="button" id="dbHealthRefreshBtn">刷新体检</button>' +
    '<button class="btn is-sm" type="button" id="dbGoPerfBtn">前往性能调优 →</button>';

  if (!dbHealthRes || !dbHealthRes.ok) {
    const errText = compact(dbHealthRes && dbHealthRes.error) || "无法读取数据库体检信息";
    const isAdminErr = /admin_required|管理员/i.test(errText);
    const body =
      '<div class="db-health-notice">' +
        '<b>' + esc(isAdminErr ? "需要面板管理员身份" : "暂未获取到体检快照") + "</b>" +
        "<p>" + esc(isAdminErr ? "请以 AstrBot 面板管理员账号登录后查看数据库体积体检与执行一键瘦身。" : errText) + "</p>" +
      "</div>";
    return '<div id="dbHealthCard" class="db-health-wrap">' + card("数据库体检与一键瘦身", "查看主库 / WAL / 副库占用与向量精度分布，无损释放空闲空间", body, actions, "db-health-card") + "</div>";
  }

  const health = dbHealthRes.health || {};
  const primary = health.primary || {};
  const files = primary.files || {};
  const scoped = health.scoped || {};
  const emb = primary.embeddings || {};
  const preflight = primary.disk_preflight || null;
  const recs = Array.isArray(primary.recommendations) ? primary.recommendations : [];
  const targetPrecision = compact(primary.vector_precision || health.configured_vector_precision, "float32");

  const kpis =
    '<div class="db-kpi-grid">' +
      '<div class="db-kpi">' +
        '<span class="db-kpi-label">主库总占用</span>' +
        '<strong class="db-kpi-val">' + esc(fmtBytes(primary.total_bytes)) + "</strong>" +
        '<span class="db-kpi-sub">主库 ' + esc(fmtBytes(files.db_bytes)) + " · WAL " + esc(fmtBytes(files.wal_bytes)) + "</span>" +
      "</div>" +
      '<div class="db-kpi">' +
        '<span class="db-kpi-label">副库占用</span>' +
        '<strong class="db-kpi-val">' + esc(fmtBytes(scoped.total_bytes || 0)) + "</strong>" +
        '<span class="db-kpi-sub">范围状态与操作副库</span>' +
      "</div>" +
      '<div class="db-kpi">' +
        '<span class="db-kpi-label">可回收空闲页</span>' +
        '<strong class="db-kpi-val">' + esc(fmtBytes(primary.freelist_bytes || 0)) + "</strong>" +
        '<span class="db-kpi-sub">' + esc(fmtInt(primary.freelist_count || 0)) + " 页 · " + esc(describeAutoVacuum(primary.auto_vacuum)) + "</span>" +
      "</div>" +
      '<div class="db-kpi">' +
        '<span class="db-kpi-label">预计转码可省</span>' +
        '<strong class="db-kpi-val' + (Number(emb.estimated_transcode_savings_bytes || 0) > 0 ? " is-highlight" : "") + '">' + esc(fmtBytes(emb.estimated_transcode_savings_bytes || 0)) + "</strong>" +
        '<span class="db-kpi-sub">当前配置精度：' + esc(targetPrecision) + "</span>" +
      "</div>" +
    "</div>";

  const totalRows = Math.max(0, int(emb.total_rows));
  const f64 = Math.max(0, int(emb.float64_rows));
  const f32 = Math.max(0, int(emb.float32_rows));
  const f16 = Math.max(0, int(emb.float16_rows));
  const jsonRows = Math.max(0, int(emb.json_rows));
  const orphans = Math.max(0, int(emb.archived_orphan_rows));
  const pct = (n) => (totalRows > 0 ? Math.max(n > 0 ? 2 : 0, Math.round((n / totalRows) * 1000) / 10) : 0);

  const vecBar =
    '<div class="db-vec-section">' +
      '<div class="db-vec-head">' +
        '<span class="db-vec-title">向量存储精度分布（共 ' + esc(fmtInt(totalRows)) + " 条 · 约 " + esc(fmtBytes(emb.vector_bytes || 0)) + "）</span>" +
        (orphans > 0 ? '<span class="db-vec-orphan">含 ' + esc(fmtInt(orphans)) + " 条已归档/孤儿向量可清理</span>" : '<span class="db-vec-clean">无孤儿向量残留</span>') +
      "</div>" +
      '<div class="db-vec-bar" aria-label="向量存储精度占比">' +
        (totalRows > 0
          ? (f64 > 0 ? '<i class="seg-f64" style="width:' + pct(f64) + '%" title="float64: ' + f64 + '"></i>' : "") +
            (f32 > 0 ? '<i class="seg-f32" style="width:' + pct(f32) + '%" title="float32: ' + f32 + '"></i>' : "") +
            (f16 > 0 ? '<i class="seg-f16" style="width:' + pct(f16) + '%" title="float16: ' + f16 + '"></i>' : "") +
            (jsonRows > 0 ? '<i class="seg-json" style="width:' + pct(jsonRows) + '%" title="JSON: ' + jsonRows + '"></i>' : "")
          : '<i class="seg-empty" style="width:100%"></i>') +
      "</div>" +
      '<div class="db-vec-legend">' +
        '<span><em class="dot-f64"></em>旧版 float64：' + esc(fmtInt(f64)) + "</span>" +
        '<span><em class="dot-f32"></em>标准 float32：' + esc(fmtInt(f32)) + "</span>" +
        '<span><em class="dot-f16"></em>半精度 float16：' + esc(fmtInt(f16)) + "</span>" +
        '<span><em class="dot-json"></em>旧 JSON：' + esc(fmtInt(jsonRows)) + "</span>" +
      "</div>" +
    "</div>";

  const recHtml = recs.length
    ? '<ul class="db-rec-list">' + recs.map((item) => "<li>" + esc(item) + "</li>").join("") + "</ul>"
    : '<div class="db-rec-ok">数据库体积与索引状态健康，当前无需强制整理。</div>';

  const scopedPreflight = scoped.disk_preflight || null;
  let preflightHtml = "";
  if (preflight && preflight.ok === false) {
    preflightHtml =
      '<div class="db-preflight-warn">' +
        "<b>深度压缩空间预检未通过</b>" +
        "<span>" + esc(preflight.message || "磁盘剩余空间不足 2.2 倍主库大小 + 64 MiB 或无法读取余量，已安全阻断全量 VACUUM。") + "</span>" +
      "</div>";
  } else if (scopedPreflight && scopedPreflight.ok === false) {
    preflightHtml =
      '<div class="db-preflight-warn">' +
        "<b>副库深度压缩空间预检未通过</b>" +
        "<span>" + esc(scopedPreflight.message || "副库磁盘剩余空间不足 2.2 倍副库大小 + 64 MiB 或无法读取余量，已安全阻断副库全量 VACUUM。") + "</span>" +
      "</div>";
  } else if (preflight && preflight.available_free_bytes != null) {
    preflightHtml =
      '<div class="db-preflight-ok">' +
        "磁盘当前剩余约 " + esc(fmtBytes(preflight.available_free_bytes)) +
        "（满足深度压缩 2.2× 安全门槛 " + esc(fmtBytes(preflight.required_free_bytes)) + "）" +
      "</div>";
  }

  let reportHtml = "";
  if (shrinkReport && shrinkReport.ok) {
    const pRes = shrinkReport.primary || {};
    const tc = pRes.transcode || {};
    reportHtml =
      '<div class="db-shrink-report">' +
        '<b>最近一次瘦身结果：' + esc(fmtBytes(pRes.before_bytes)) + " → " + esc(fmtBytes(pRes.after_bytes)) +
        "（释放 " + esc(fmtBytes(pRes.bytes_reclaimed)) + "）</b>" +
        "<span>转码向量 " + esc(fmtInt(tc.transcoded || 0)) + " 条 · 清理已归档/无主向量索引 " + esc(fmtInt(tc.purged_orphans || 0)) +
        " 条 · 回收方式：" + esc(describeVacuumMode(pRes.vacuum_mode)) + "</span>" +
        (shrinkReport.notice ? '<span class="db-shrink-notice">' + esc(shrinkReport.notice) + "</span>" : "") +
      "</div>";
  }

  const actionBar =
    '<div class="db-action-bar">' +
      '<div class="db-action-btns">' +
        '<button class="btn is-primary" type="button" id="dbShrinkRegularBtn">一键常规无损瘦身（推荐）</button>' +
        '<button class="btn is-warn-outline" type="button" id="dbShrinkFullBtn">深度整理压缩（全量 VACUUM）</button>' +
      "</div>" +
      '<div class="db-action-hint">常规瘦身在线执行不卡聊天：仅整理向量存储、清理已归档/无主向量索引与超期内部回执，绝不删除任何记忆、聊天原文、人物关系或配置；深度压缩会重建主库文件彻底归还硬盘空间（同样绝不删除任何业务数据），期间写入短暂暂停数秒。</div>' +
    "</div>";

  return (
    '<div id="dbHealthCard" class="db-health-wrap">' +
    card(
      "数据库体检与一键瘦身",
      "实时查看主库、WAL、副库占用与向量精度分布，一键安全释放冗余体积",
      kpis + vecBar + recHtml + preflightHtml + reportHtml + actionBar,
      actions,
      "db-health-card"
    ) +
    "</div>"
  );
}

function fetchDbHealthSnapshot() {
  return apiGet("/maintenance/db_health", arguments[0])
    .then((res) => ({ ok: true, health: (res && res.health) || res || null }))
    .catch((err) => ({ ok: false, error: (err && err.message) || "数据库体检读取失败" }));
}

/* ---------- 记忆健康诊所 ---------- */
const HEALTH_CLINIC_SEVERITY_META = {
  ok: { label: "健康", tone: "ok" },
  warn: { label: "建议处理", tone: "warn" },
  high: { label: "建议优先处理", tone: "danger" },
};

const HEALTH_CLINIC_IME_GRACE_MS = 80;

function isHealthClinicImeEvent(event, imeState) {
  if (!event) return false;
  if (event.isComposing || event.keyCode === 229 || event.key === "Process") {
    return true;
  }
  if (imeState) {
    if (imeState.composing) return true;
    const endedAt = Number(imeState.lastEndAt || 0);
    if (endedAt > 0 && Date.now() - endedAt < HEALTH_CLINIC_IME_GRACE_MS) {
      return true;
    }
  }
  return false;
}

function fetchHealthClinicScan(options) {
  return apiGet("/maintenance/health-clinic/scan", options)
    .then((res) => ({ ok: true, scan: (res && (res.scan || res.data)) || res || null }))
    .catch((err) => ({ ok: false, error: (err && err.message) || "记忆健康诊所诊断失败" }));
}

function previewHealthClinicProbe(probeId) {
  return apiPost("/maintenance/health-clinic/preview", { probe_id: compact(probeId) });
}

function repairHealthClinicProbe(probeId) {
  return apiPost("/maintenance/health-clinic/repair", { probe_id: compact(probeId) });
}

function renderHealthClinicPreviewHtml(preview) {
  const data = preview && typeof preview === "object" ? preview : {};
  const actions = Array.isArray(data.planned_actions_zh) ? data.planned_actions_zh : [];
  const items = Array.isArray(data.affected_items) ? data.affected_items : [];
  const alreadyHealthy = Boolean(data.already_healthy);
  const affectedCount = Math.max(0, int(data.affected_count));

  const badgeHtml = alreadyHealthy
    ? '<span class="health-clinic-pill is-ok"><i class="health-clinic-dot"></i>当前已健康 · 无需修改</span>'
    : '<span class="health-clinic-pill is-' +
      esc((HEALTH_CLINIC_SEVERITY_META[compact(data.severity)] || HEALTH_CLINIC_SEVERITY_META.warn).tone) +
      '"><i class="health-clinic-dot"></i>待处理 ' + esc(fmtInt(affectedCount)) + " 项</span>";

  const planHtml = actions.length
    ? '<div class="health-clinic-preview-section">' +
        '<h4 class="health-clinic-preview-heading">预计执行动作</h4>' +
        '<ul class="health-clinic-preview-list">' +
          actions.map((line) => "<li>" + esc(line) + "</li>").join("") +
        "</ul>" +
      "</div>"
    : "";

  const backupNoticeHtml =
    '<div class="health-clinic-backup-guard">' +
      "<b>自动冷备前置保护</b>" +
      "<span>" + esc(compact(data.backup_plan_zh) || "修复前会自动生成并校验 SQLite 冷备份，备份失败将自动中止且不改动数据库。") + "</span>" +
    "</div>";

  const itemsHtml = items.length
    ? '<div class="health-clinic-preview-section">' +
        '<h4 class="health-clinic-preview-heading">受影响明细（展示前 ' + esc(fmtInt(items.length)) + " 条）</h4>" +
        '<ul class="health-clinic-affected-list">' +
          items
            .map((item) => {
              const title = compact(
                item && (item.label || item.session_id || item.memory_id || item.index_name || item.user_id || item.kind)
              );
              const detail = compact(item && item.detail_zh);
              return (
                '<li class="health-clinic-affected-row">' +
                  (title ? '<code class="health-clinic-code">' + esc(title) + "</code>" : "") +
                  (detail ? '<span class="health-clinic-affected-detail">' + esc(detail) + "</span>" : "") +
                "</li>"
              );
            })
            .join("") +
        "</ul>" +
      "</div>"
    : '<div class="health-clinic-preview-empty">' +
        esc(alreadyHealthy ? "当前数据库在此项检查下完全健康，没有需要修改的记录或索引。" : "暂无逐条明细。") +
      "</div>";

  return (
    '<div class="health-clinic-preview-top">' +
      '<span class="health-clinic-pill is-neutral">纯只读干跑预览 · 未修改数据库</span>' +
      badgeHtml +
    "</div>" +
    '<p class="health-clinic-preview-summary">' + esc(compact(data.summary_zh) || "已完成干跑影响评估。") + "</p>" +
    planHtml +
    backupNoticeHtml +
    itemsHtml
  );
}

function showHealthClinicPreviewModal(preview) {
  const data = preview && typeof preview === "object" ? preview : {};
  const canRepair = !Boolean(data.already_healthy);
  return new Promise((resolve) => {
    const prevFocus = document.activeElement;
    const overlay = document.createElement("div");
    overlay.className = "health-clinic-modal-overlay";
    overlay.innerHTML =
      '<section class="health-clinic-modal" role="dialog" aria-modal="true" aria-labelledby="healthClinicPreviewTitle">' +
        '<header class="health-clinic-modal-head">' +
          '<div class="health-clinic-modal-title-group">' +
            '<span class="health-clinic-modal-eyebrow">记忆健康诊所 · 影响预览</span>' +
            '<h2 id="healthClinicPreviewTitle" class="health-clinic-modal-title">' + esc(compact(data.title_zh) || "干跑影响预览") + "</h2>" +
          "</div>" +
          '<button class="btn is-sm" type="button" data-clinic-modal-close aria-label="关闭预览">关闭</button>' +
        "</header>" +
        '<div class="health-clinic-modal-body">' +
          renderHealthClinicPreviewHtml(data) +
        "</div>" +
        '<footer class="health-clinic-modal-foot">' +
          '<button class="btn is-sm" type="button" data-clinic-modal-close>暂不处理</button>' +
          (canRepair
            ? '<button class="btn is-sm is-primary" type="button" data-clinic-modal-repair>自动备份并一键修复</button>'
            : "") +
        "</footer>" +
      "</section>";

    let settled = false;
    const imeState = { composing: false, lastEndAt: 0 };
    const onCompositionStart = () => {
      imeState.composing = true;
    };
    const onCompositionEnd = () => {
      imeState.composing = false;
      imeState.lastEndAt = Date.now();
    };
    const onKeyDown = (event) => {
      if (isHealthClinicImeEvent(event, imeState)) return;
      if (event.key === "Escape") {
        event.preventDefault();
        if (typeof event.stopPropagation === "function") event.stopPropagation();
        if (typeof event.stopImmediatePropagation === "function") event.stopImmediatePropagation();
        finish("close");
        return;
      }
      trapModalTabKey(event, overlay);
    };
    const finish = (choice) => {
      if (settled) return;
      settled = true;
      document.removeEventListener("keydown", onKeyDown, true);
      overlay.removeEventListener("compositionstart", onCompositionStart);
      overlay.removeEventListener("compositionend", onCompositionEnd);
      overlay.classList.remove("is-open");
      if (typeof prefersReducedMotion === "function" && prefersReducedMotion()) {
        overlay.remove();
      } else {
        window.setTimeout(() => overlay.remove(), 180);
      }
      if (prevFocus && typeof prevFocus.focus === "function" && document.contains(prevFocus)) {
        try {
          prevFocus.focus({ preventScroll: true });
        } catch (error) {
          /* 忽略 */
        }
      }
      resolve(choice);
    };
    overlay.addEventListener("compositionstart", onCompositionStart);
    overlay.addEventListener("compositionend", onCompositionEnd);
    overlay.addEventListener("click", (event) => {
      if (event.target === overlay || (event.target && event.target.closest && event.target.closest("[data-clinic-modal-close]"))) {
        finish("close");
      } else if (event.target && event.target.closest && event.target.closest("[data-clinic-modal-repair]")) {
        finish("repair");
      }
    });
    document.addEventListener("keydown", onKeyDown, true);
    document.body.appendChild(overlay);
    if (typeof prefersReducedMotion === "function" && prefersReducedMotion()) {
      overlay.classList.add("is-open");
    } else {
      void overlay.offsetWidth;
      requestAnimationFrame(() => {
        if (!settled) overlay.classList.add("is-open");
      });
    }
    const focusBtn = overlay.querySelector(canRepair ? "[data-clinic-modal-repair]" : "[data-clinic-modal-close]");
    if (focusBtn && typeof focusBtn.focus === "function") {
      try {
        focusBtn.focus({ preventScroll: true });
      } catch (error) {
        focusBtn.focus();
      }
    }
  });
}

function renderHealthClinicCard(scanRes, lastRepair) {
  if (scanRes && scanRes.loading) {
    const loadingActions =
      '<button class="btn is-sm" type="button" id="healthClinicRefreshBtn" disabled>体检中…</button>';
    const loadingBody =
      '<div class="health-clinic-notice is-loading" role="status" aria-live="polite">' +
        '<span class="health-clinic-loading-head"><i class="health-clinic-loading-dot" aria-hidden="true"></i><b>正在只读体检数据库…</b></span>' +
        "<p>后台扫描隐性数据债务中，下方数据库体检、备份、时光机与迁移工具已可直接操作。</p>" +
      "</div>";
    return (
      '<div id="healthClinicCard" class="health-clinic-wrap">' +
      card(
        "记忆健康诊所",
        "开箱毫秒级自检隐性数据债务，干跑预览、自动冷备后一键幂等自愈",
        loadingBody,
        loadingActions,
        "health-clinic-card"
      ) +
      "</div>"
    );
  }

  const actions =
    '<button class="btn is-sm" type="button" id="healthClinicRefreshBtn">重新诊断</button>';

  if (!scanRes || !scanRes.ok) {
    const errText = compact(scanRes && scanRes.error) || "暂无法读取记忆健康诊所诊断结果";
    const isAdminErr = /admin_required|管理员/i.test(errText);
    const body =
      '<div class="health-clinic-notice">' +
        "<b>" + esc(isAdminErr ? "需要面板管理员身份" : "暂未获取到健康诊断结果") + "</b>" +
        "<p>" + esc(isAdminErr ? "请以 AstrBot 面板管理员账号登录后查看记忆健康诊所诊断并执行自动备份自愈。" : errText) + "</p>" +
      "</div>";
    return (
      '<div id="healthClinicCard" class="health-clinic-wrap">' +
      card(
        "记忆健康诊所",
        "开箱毫秒级自检隐性数据债务，干跑预览、自动冷备后一键幂等自愈",
        body,
        actions,
        "health-clinic-card"
      ) +
      "</div>"
    );
  }

  const scan = scanRes.scan || {};
  const probes = Array.isArray(scan.probes) ? scan.probes : [];
  const totalProbes = Math.max(probes.length, int(scan.total_probes || 0));
  const issueCount = Math.max(0, int(scan.issue_count));
  const healthyCount = Math.max(0, int(scan.healthy_count != null ? scan.healthy_count : totalProbes - issueCount));
  const totalAffected = Math.max(0, int(scan.total_affected));
  const durationMs = Number(scan.duration_ms);
  const durationText = Number.isFinite(durationMs) && durationMs >= 0 ? durationMs.toFixed(1) + " ms" : "";

  const overallTone = issueCount === 0 ? "ok" : (probes.some((p) => !p.healthy && p.severity === "high") ? "danger" : "warn");
  const overallText =
    issueCount === 0
      ? healthyCount + "/" + totalProbes + " 项全部健康"
      : "发现 " + issueCount + " 项待处理（共 " + fmtInt(totalAffected) + " 处）";

  const summaryBar =
    '<div class="health-clinic-summary">' +
      '<div class="health-clinic-summary-main">' +
        '<span class="health-clinic-pill is-' + esc(overallTone) + '"><i class="health-clinic-dot"></i>' + esc(overallText) + "</span>" +
        '<span class="health-clinic-summary-meta">已通过 ' + esc(fmtInt(healthyCount)) + "/" + esc(fmtInt(totalProbes)) + " 项检查" +
        (durationText ? " · 只读扫描 " + esc(durationText) : "") + "</span>" +
      "</div>" +
      '<span class="health-clinic-summary-guard">所有修复均强制先自动冷备，重复执行严格幂等</span>' +
    "</div>";

  let repairBanner = "";
  if (lastRepair && lastRepair.ok) {
    const backup = lastRepair.backup && typeof lastRepair.backup === "object" ? lastRepair.backup : null;
    const backupLabel = backup ? compact(backup.filename || backup.id) : "";
    repairBanner =
      '<div class="health-clinic-repair-banner">' +
        "<b>" + esc(compact(lastRepair.summary_zh) || "已完成自愈并重新复检") + "</b>" +
        (backupLabel ? '<span class="health-clinic-repair-meta">前置冷备快照：<code class="health-clinic-code">' + esc(backupLabel) + "</code></span>" : "") +
      "</div>";
  }

  const listHtml = probes.length
    ? '<div class="health-clinic-list">' +
      probes
        .map((probe) => {
          const probeId = compact(probe && probe.probe_id);
          const healthy = Boolean(probe && probe.healthy);
          const affected = Math.max(0, int(probe && probe.affected_count));
          const sevKey = healthy ? "ok" : compact(probe && probe.severity, "warn");
          const sevMeta = HEALTH_CLINIC_SEVERITY_META[sevKey] || HEALTH_CLINIC_SEVERITY_META.warn;
          const statusLabel = healthy ? "健康" : ("待处理 " + fmtInt(affected) + " 处");
          const samples = Array.isArray(probe && probe.sample_items) ? probe.sample_items.slice(0, 3) : [];
          const samplesHtml = !healthy && samples.length
            ? '<ul class="health-clinic-samples">' +
              samples
                .map((sample) => {
                  const sLabel = compact(sample && sample.label);
                  const sDetail = compact(sample && sample.detail_zh);
                  return (
                    '<li class="health-clinic-sample-row">' +
                      (sLabel ? '<code class="health-clinic-code">' + esc(sLabel) + "</code>" : "") +
                      (sDetail ? "<span>" + esc(sDetail) + "</span>" : "") +
                    "</li>"
                  );
                })
                .join("") +
              "</ul>"
            : "";

          const repairLabel =
            probeId === "meta_narrative_pollution" ? "自动备份并一键归档" : "自动备份并一键修复";
          const repairBtn = !healthy && probe && probe.fixable !== false
            ? '<button class="btn is-sm is-primary" type="button" data-clinic-repair="' + esc(probeId) + '">' + esc(repairLabel) + "</button>"
            : '<button class="btn is-sm" type="button" disabled>当前健康</button>';
          const actionHintText = compact(probe && probe.action_hint_zh);

          return (
            '<article class="health-clinic-item is-' + esc(sevMeta.tone) + '" data-clinic-probe="' + esc(probeId) + '">' +
              '<div class="health-clinic-item-head">' +
                '<div class="health-clinic-item-title-wrap">' +
                  '<span class="health-clinic-pill is-' + esc(sevMeta.tone) + '"><i class="health-clinic-dot"></i>' + esc(statusLabel) + "</span>" +
                  '<h4 class="health-clinic-item-title">' + esc(compact(probe && probe.title_zh) || probeId) + "</h4>" +
                "</div>" +
                '<div class="health-clinic-actions">' +
                  '<button class="btn is-sm" type="button" data-clinic-preview="' + esc(probeId) + '">预览影响</button>' +
                  repairBtn +
                "</div>" +
              "</div>" +
              '<p class="health-clinic-item-summary">' + esc(compact(probe && probe.summary_zh)) + "</p>" +
              (compact(probe && probe.description_zh)
                ? '<p class="health-clinic-item-desc">' + esc(compact(probe && probe.description_zh)) + "</p>"
                : "") +
              (actionHintText
                ? '<p class="health-clinic-item-hint">修复方式：' + esc(actionHintText) + "</p>"
                : "") +
              samplesHtml +
            "</article>"
          );
        })
        .join("") +
      "</div>"
    : emptyState("暂无诊断项", "点击右上角「重新诊断」触发健康自检。");

  return (
    '<div id="healthClinicCard" class="health-clinic-wrap">' +
    card(
      "记忆健康诊所",
      fmtInt(totalProbes) + " 项纯只读诊断探针：先干跑预览、再自动冷备并一键幂等自愈",
      summaryBar + repairBanner + listHtml,
      actions,
      "health-clinic-card"
    ) +
    "</div>"
  );
}

/* ---------- 自动备份与滚动快照 ---------- */

const BACKUP_QUOTA_MIN_MB = 64;
const BACKUP_QUOTA_MAX_MB = 51200;
const BACKUP_RETENTION_MIN_DAYS = 1;
const BACKUP_RETENTION_MAX_DAYS = 365;

const BACKUP_TRIGGER_META = {
  version_upgrade: { label: "版本升级", tone: "accent" },
  pre_migration: { label: "迁移前快照", tone: "warn" },
  daily_auto: { label: "每日滚动", tone: "ok" },
  manual: { label: "手动快照", tone: "" },
};

const BACKUP_INTEGRITY_META = {
  ok: { label: "校验通过", tone: "ok" },
  corrupted: { label: "校验失败", tone: "danger" },
  unchecked: { label: "未校验", tone: "" },
};

function formatBackupMbLabel(mb) {
  const value = Math.max(0, Math.round(Number(mb) || 0));
  if (value >= 1024) {
    if (value % 1024 === 0) return (value / 1024) + " GB";
    return (value / 1024).toFixed(1) + " GB";
  }
  return value + " MB";
}

function computeBackupQuotaPresets(referenceBytes, currentMaxMb) {
  const refBytes = Math.max(0, Number(referenceBytes) || 0);
  const refMb = refBytes > 0 ? Math.ceil(refBytes / (1024 * 1024)) : 0;
  let recommendedMb = 0;
  if (refMb > 0) {
    const raw3x = refMb * 3;
    recommendedMb =
      raw3x >= 1024
        ? Math.min(BACKUP_QUOTA_MAX_MB, Math.ceil(raw3x / 1024) * 1024)
        : Math.max(512, Math.ceil(raw3x / 256) * 256);
  }
  const values = [1024, 2048, 4096, 8192];
  if (recommendedMb > 0 && values.indexOf(recommendedMb) === -1) {
    values.push(recommendedMb);
    values.sort((a, b) => a - b);
  }
  return values.map((mb) => ({
    mb,
    label: formatBackupMbLabel(mb),
    recommended: refMb > 0 && mb === recommendedMb,
    active: mb === currentMaxMb,
  }));
}

function fetchBackupsSnapshot() {
  return apiPost("/maintenance/backups", { action: "list" }, arguments[0])
    .then((res) => ({ ok: true, data: (res && res.data) || res || { backups: [], summary: {} } }))
    .catch((err) => ({ ok: false, error: (err && err.message) || "备份列表读取失败" }));
}

function renderBackupManagerCard(backupsRes) {
  const actions =
    '<button class="btn is-sm" type="button" id="backupRefreshBtn">刷新列表</button>' +
    '<button class="btn is-sm is-primary" type="button" id="backupCreateBtn">立即备份</button>';

  if (!backupsRes || !backupsRes.ok) {
    const errText = compact(backupsRes && backupsRes.error) || "无法读取备份快照列表";
    const isAdminErr = /admin_required|管理员/i.test(errText);
    const body =
      '<div class="db-health-notice">' +
        "<b>" + esc(isAdminErr ? "需要面板管理员身份" : "暂未获取到备份列表") + "</b>" +
        "<p>" + esc(isAdminErr ? "请以 AstrBot 面板管理员账号登录后查看版本快照、执行手动备份或校验。" : errText) + "</p>" +
      "</div>";
    return (
      '<div id="backupManagerCard" class="backup-panel-wrap">' +
      card("自动版本与每日滚动备份", "版本升级与迁移前强制快照，日常按容量与天数自动滚动留存", body, actions, "backup-manager-card") +
      "</div>"
    );
  }

  const payload = backupsRes.data || {};
  const list = Array.isArray(payload.backups) ? payload.backups : [];
  const summary = payload.summary || {};
  const totalBytes = Math.max(0, int(summary.total_bytes));
  const maxMb = Math.max(0, int(summary.max_total_mb || 512));
  const maxMbMin = Math.max(1, int(summary.max_total_mb_min || BACKUP_QUOTA_MIN_MB));
  const maxMbLimit = Math.max(maxMbMin, int(summary.max_total_mb_limit || BACKUP_QUOTA_MAX_MB));
  const maxBytes = Math.max(0, int(summary.max_total_bytes || maxMb * 1024 * 1024));
  const rawEffectiveMaxBytes = int(summary.effective_max_total_bytes);
  const rawEffectiveMaxMb = int(summary.effective_max_total_mb);
  const dynamicQuotaApplied = Boolean(summary.dynamic_quota_applied) && rawEffectiveMaxBytes > maxBytes;
  const effectiveMaxBytes = dynamicQuotaApplied ? rawEffectiveMaxBytes : maxBytes;
  const effectiveMaxMb = dynamicQuotaApplied ? Math.max(maxMb, rawEffectiveMaxMb || Math.ceil(rawEffectiveMaxBytes / (1024 * 1024))) : maxMb;
  const minKeepCopies = Math.max(1, int(summary.min_keep_copies || 3));
  const retentionDays = Math.max(1, int(summary.retention_days || 7));
  const retentionMin = Math.max(1, int(summary.retention_days_min || BACKUP_RETENTION_MIN_DAYS));
  const retentionLimit = Math.max(retentionMin, int(summary.retention_days_limit || BACKUP_RETENTION_MAX_DAYS));
  const dailyEnabled = summary.daily_enabled !== false;
  const protectedVer = compact(summary.plugin_version || summary.last_backup_plugin_version, "-");
  const usingCustomDir = Boolean(summary.using_custom_dir);
  const configuredBackupDir = compact(summary.configured_backup_dir);
  const diskFreeBytes = Math.max(0, int(summary.disk_free_bytes));
  const usagePct = effectiveMaxBytes > 0 ? Math.min(100, Math.round((totalBytes / effectiveMaxBytes) * 1000) / 10) : 0;
  const isOverQuota = effectiveMaxBytes > 0 && totalBytes > effectiveMaxBytes;
  const latestSnapBytes =
    (list[0] && int(list[0].size_bytes) > 0 ? int(list[0].size_bytes) : 0) ||
    int(summary.db_size_bytes) ||
    totalBytes;
  const fillTone = isOverQuota || usagePct >= 95 ? " is-danger" : usagePct >= 80 ? " is-warn" : "";
  const maxDisplayLabel = effectiveMaxMb > 0 ? (effectiveMaxMb >= 1024 ? formatBackupMbLabel(effectiveMaxMb) + "（" + effectiveMaxMb + " MB）" : effectiveMaxMb + " MB") : "不限";

  const kpis =
    '<div class="db-kpi-grid">' +
      '<div class="db-kpi">' +
        '<span class="db-kpi-label">受控快照数</span>' +
        '<strong class="db-kpi-val">' + esc(fmtInt(list.length)) + " 份</strong>" +
        '<span class="db-kpi-sub">' + esc(summary.last_backup_at ? "最新：" + fmtTime(summary.last_backup_at) : "暂无快照记录") + "</span>" +
      "</div>" +
      '<div class="db-kpi">' +
        '<span class="db-kpi-label">备份总占用</span>' +
        '<strong class="db-kpi-val">' + esc(fmtBytes(totalBytes)) + "</strong>" +
        '<span class="db-kpi-sub">' + esc(dynamicQuotaApplied ? "动态保底上限 " + formatBackupMbLabel(effectiveMaxMb) : ("上限 " + (maxMb > 0 ? formatBackupMbLabel(maxMb) : "不限"))) + "</span>" +
      "</div>" +
      '<div class="db-kpi">' +
        '<span class="db-kpi-label">每日滚动策略</span>' +
        '<strong class="db-kpi-val' + (dailyEnabled ? " is-highlight" : "") + '">' + esc(dailyEnabled ? "已开启" : "已关闭") + "</strong>" +
        '<span class="db-kpi-sub">保留 ' + esc(fmtInt(retentionDays)) + " 天 · 自动清理旧快照</span>" +
      "</div>" +
      '<div class="db-kpi">' +
        '<span class="db-kpi-label">已保护版本</span>' +
        '<strong class="db-kpi-val">' + esc(protectedVer === "-" ? "-" : "v" + protectedVer) + "</strong>" +
        '<span class="db-kpi-sub">升级 / 迁移前强制一致性备份</span>' +
      "</div>" +
    "</div>";

  const overQuotaNotice = isOverQuota
    ? '<div class="backup-over-quota-note" role="status">' +
        "<b>当前已超出滚动备份空间配额</b>" +
        "<span>当前单份快照约 " + esc(fmtBytes(latestSnapBytes)) + "，超出配额时仍会安全保留最新 1 份；如需保留多天历史快照，请直接在下方调高「滚动备份空间配额」并保存。</span>" +
      "</div>"
    : dynamicQuotaApplied
      ? '<div class="backup-dynamic-quota-note" role="status">' +
          "<b>已启用大库动态保底配额</b>" +
          "<span>当前数据库较大，系统已自动将实际生效配额放宽至 " + esc(formatBackupMbLabel(effectiveMaxMb)) + "（原配置 " + esc(formatBackupMbLabel(maxMb)) + "），确保滚动备份至少保留最近 " + esc(fmtInt(minKeepCopies)) + " 份快照。</span>" +
        "</div>"
      : "";

  const capBox =
    '<div class="backup-cap-box">' +
      '<div class="backup-cap-head">' +
        '<span class="backup-cap-title">滚动备份空间配额</span>' +
        '<span class="backup-cap-meta">' + esc(fmtBytes(totalBytes)) + " / " + esc(maxDisplayLabel) + "（" + esc(usagePct) + "%）</span>" +
      "</div>" +
      '<div class="backup-cap-bar" aria-label="备份空间占用比例"><i class="backup-cap-fill' + fillTone + '" style="width:' + usagePct + '%"></i></div>' +
      overQuotaNotice +
      '<div class="backup-cap-note">所有快照统一通过 SQLite 在线备份 API 与 PRAGMA integrity_check 校验后落盘至' + (usingCustomDir ? "自定义备份目录" : " backups/ 目录") + "；超出配额或保留期时自动清理最旧非置顶快照，并始终保留最新一份校验通过的备份。</div>" +
    "</div>";

  const presets = computeBackupQuotaPresets(latestSnapBytes, maxMb);
  const presetChipsHtml = presets
    .map(
      (preset) =>
        '<button type="button" class="backup-preset-chip' +
        (preset.active ? " is-active" : "") +
        (preset.recommended ? " is-recommended" : "") +
        '" data-backup-quota-preset="' + esc(preset.mb) + '">' +
        esc(preset.label) +
        (preset.recommended ? "<em>推荐</em>" : "") +
        "</button>"
    )
    .join("");

  const policyBar =
    '<div class="backup-policy-bar" id="backupPolicyForm">' +
      '<div class="backup-policy-head">' +
        '<div class="backup-policy-title-group">' +
          '<span class="backup-policy-title">滚动备份策略</span>' +
          '<span class="backup-policy-sub">修改后立即生效，无需离开当前页面</span>' +
        "</div>" +
        '<label class="switch backup-policy-toggle" for="backupDailyEnabledInput">' +
          '<input type="checkbox" id="backupDailyEnabledInput"' + (dailyEnabled ? " checked" : "") + " />" +
          '<span class="switch-track"></span>' +
          '<span class="backup-policy-toggle-text">每日自动滚动备份</span>' +
        "</label>" +
      "</div>" +
      '<div class="backup-policy-grid">' +
        '<label class="backup-policy-field" for="backupRetentionDaysInput">' +
          '<span class="backup-policy-label">保留天数（天）</span>' +
          '<input type="number" id="backupRetentionDaysInput" min="' + esc(retentionMin) + '" max="' + esc(retentionLimit) + '" step="1" value="' + esc(retentionDays) + '" />' +
          '<span class="backup-policy-hint">' + esc(retentionMin) + "–" + esc(retentionLimit) + " 天 · 超期自动清理最旧非置顶快照</span>" +
        "</label>" +
        '<label class="backup-policy-field" for="backupMaxTotalMbInput">' +
          '<span class="backup-policy-label">滚动备份空间配额（MB）</span>' +
          '<input type="number" id="backupMaxTotalMbInput" min="' + esc(maxMbMin) + '" max="' + esc(maxMbLimit) + '" step="64" value="' + esc(maxMb || 512) + '" />' +
          '<span class="backup-policy-hint">' + esc(maxMbMin) + "–" + esc(maxMbLimit) + " MB（最大 50 GB）" + (latestSnapBytes > 0 ? " · 建议 ≥ 3× 单库体积" : "") + "</span>" +
        "</label>" +
      "</div>" +
      '<div class="backup-dir-field">' +
        '<div class="backup-dir-head">' +
          '<label class="backup-policy-label" for="backupDirInput">自动备份保存目录</label>' +
          '<div class="backup-dir-meta">' +
            '<span class="backup-pill' + (usingCustomDir ? " is-accent" : "") + '">' + esc(usingCustomDir ? "自定义目录" : "默认目录") + "</span>" +
            (diskFreeBytes > 0 ? '<span class="backup-pill">磁盘可用 ' + esc(fmtBytes(diskFreeBytes)) + "</span>" : "") +
          "</div>" +
        "</div>" +
        '<div class="backup-dir-input-row">' +
          '<input type="text" id="backupDirInput" value="' + esc(configuredBackupDir) + '" placeholder="留空使用默认 backups/ 目录，可填绝对路径如 D:\\Backups\\memory_companion" autocomplete="off" spellcheck="false" />' +
          (usingCustomDir ? '<button class="btn is-sm" type="button" id="backupDirResetBtn">恢复默认目录</button>' : "") +
        "</div>" +
        '<span class="backup-policy-hint">支持将快照保存到其他本地磁盘以节省系统盘空间；切换后立即生效，原目录中的历史快照会被完整保留、不会被删除。</span>' +
      "</div>" +
      '<div class="backup-policy-foot">' +
        '<div class="backup-preset-chips" aria-label="快捷空间配额预设">' +
          '<span class="backup-preset-label">快捷配额</span>' +
          presetChipsHtml +
        "</div>" +
        '<button class="btn is-sm is-primary" type="button" id="backupPolicySaveBtn">保存备份策略</button>' +
      "</div>" +
    "</div>";

  const rowsHtml = list.length
    ? '<div class="backup-list">' +
      list
        .map((item) => {
          const triggerMeta = BACKUP_TRIGGER_META[item.trigger] || BACKUP_TRIGGER_META.manual;
          const integrityMeta = BACKUP_INTEGRITY_META[item.integrity_status] || BACKUP_INTEGRITY_META.unchecked;
          const versionText = compact(item.plugin_version) ? "v" + compact(item.plugin_version) : "";
          const noteText = compact(item.note);
          const idAttr = esc(item.id || item.filename || "");
          return (
            '<div class="backup-row" data-backup-id="' + idAttr + '">' +
              '<div class="backup-row-main">' +
                '<div class="backup-row-head">' +
                  '<span class="backup-row-time">' + esc(fmtTime(item.created_at)) + "</span>" +
                  '<span class="backup-pill' + (triggerMeta.tone ? " is-" + triggerMeta.tone : "") + '">' + esc(triggerMeta.label) + "</span>" +
                  (versionText ? '<span class="backup-pill">' + esc(versionText) + "</span>" : "") +
                  '<span class="backup-pill' + (integrityMeta.tone ? " is-" + integrityMeta.tone : "") + '">' + esc(integrityMeta.label) + "</span>" +
                  (item.pinned ? '<span class="backup-pill is-accent">已置顶</span>' : "") +
                "</div>" +
                '<div class="backup-row-sub">' +
                  "<span>" + esc(fmtBytes(item.size_bytes || 0)) + "</span>" +
                  '<span>·</span>' +
                  '<code class="backup-row-file">' + esc(item.filename || item.id || "") + "</code>" +
                  (noteText ? "<span>· " + esc(noteText) + "</span>" : "") +
                "</div>" +
              "</div>" +
              '<div class="backup-row-actions">' +
                '<button class="btn is-sm" type="button" data-backup-verify="' + idAttr + '">校验</button>' +
                '<button class="btn is-sm is-danger" type="button" data-backup-delete="' + idAttr + '">删除</button>' +
              "</div>" +
            "</div>"
          );
        })
        .join("") +
      "</div>"
    : emptyState("暂无受控备份快照", "点击右上角「立即备份」生成首份经过完整性校验的 SQLite 快照。");

  return (
    '<div id="backupManagerCard" class="backup-panel-wrap">' +
    card(
      "自动版本与每日滚动备份",
      "按时间倒序查看全部一致性快照，支持在线调优配额与保留策略、一键备份、完整性校验与安全删除",
      kpis + capBox + policyBar + rowsHtml,
      actions,
      "backup-manager-card"
    ) +
    "</div>"
  );
}

const SHADOW_STATUS_META = {
  idle: { label: "空闲待命", tone: "idle" },
  running: { label: "影子构建中", tone: "running" },
  replaying: { label: "重放增量中", tone: "running" },
  paused: { label: "已暂停", tone: "warn" },
  interrupted: { label: "中断待续", tone: "warn" },
  completed: { label: "已完成切换", tone: "ok" },
  aborted: { label: "已中止（原库完好）", tone: "danger" },
  cancelled: { label: "已取消（原库完好）", tone: "idle" },
};

function describeShadowMismatchReason(reason) {
  const code = compact(reason);
  if (code === "model_changed_same_dim") return "同维度模型切换（必须影子重建）";
  if (code === "provider_changed_same_dim") return "同维度 Provider 切换（必须影子重建）";
  if (code === "provider_and_model_changed") return "Provider 与模型均已变更";
  if (code === "provider_changed") return "Embedding Provider 已变更";
  if (code === "model_changed") return "Embedding 模型已变更";
  if (code === "model_and_dimension_changed") return "模型与向量维度均已变更";
  if (code === "dimension_changed") return "向量维度已变更";
  if (code === "legacy_provider_changed") return "历史向量来源 Provider 不一致";
  if (code === "legacy_dimension_changed") return "历史向量维度不一致";
  if (code === "mixed_active_dimensions") return "活跃索引存在多维度混存";
  if (code === "matched") return "模型指纹一致";
  if (code === "empty_index") return "活跃索引为空";
  if (code === "uninitialized") return "待登记完整指纹";
  if (code === "provider_unavailable") return "无可用 Embedding Provider";
  return code || "状态未知";
}

function describeShadowAbortReason(reason) {
  const text = compact(reason);
  if (!text) return "";
  if (text.indexOf("failure_rate_exceeded:") === 0) {
    return "嵌入失败率超过 2% 安全门槛（" + text.slice("failure_rate_exceeded:".length) + "），已自动中止并完整保留原有活跃向量。";
  }
  if (text === "cancelled_by_operator") return "已由管理员手动取消，原有活跃向量保持 100% 完好。";
  if (text === "embedding_provider_unavailable") return "Embedding Provider 不可用，重建已安全中止。";
  return "重建中止原因：" + text;
}

function formatFingerprintMeta(fp, emptyText) {
  if (!fp || (!compact(fp.provider_id) && !compact(fp.model_name) && !int(fp.dim))) {
    return '<div class="shadow-fp-empty">' + esc(emptyText || "尚未记录") + "</div>";
  }
  const provider = compact(fp.provider_id) || "-";
  const model = compact(fp.model_name) || "（Provider 未声明模型名）";
  const dim = int(fp.dim) > 0 ? int(fp.dim) + "D" : "待探测";
  const key = compact(fp.normalized_key) || "-";
  return (
    '<dl class="shadow-fp-dl">' +
      '<div><dt>Provider</dt><dd>' + esc(provider) + "</dd></div>" +
      '<div><dt>模型名</dt><dd>' + esc(model) + "</dd></div>" +
      '<div><dt>维度</dt><dd>' + esc(dim) + "</dd></div>" +
      '<div><dt>指纹键</dt><dd><code class="shadow-fp-code">' + esc(key) + "</code></dd></div>" +
    "</dl>"
  );
}

function renderShadowEmbeddingCard(shadowRes, draftInputs) {
  const actions =
    '<button class="btn is-sm" type="button" id="shadowEmbedRefreshBtn">刷新状态</button>';

  if (!shadowRes || !shadowRes.ok) {
    const errText = compact(shadowRes && shadowRes.error) || "无法读取影子索引重建状态";
    const isAdminErr = /admin_required|管理员/i.test(errText);
    const body =
      '<div class="db-health-notice">' +
        "<b>" + esc(isAdminErr ? "需要面板管理员身份" : "暂未获取到影子重建状态") + "</b>" +
        "<p>" + esc(isAdminErr ? "请以 AstrBot 面板管理员账号登录后查看 Embedding 模型指纹与控制影子索引重建。" : errText) + "</p>" +
      "</div>";
    return (
      '<div id="shadowEmbeddingCard" class="shadow-embed-wrap">' +
      card(
        "影子索引重建与 Embedding 模型指纹",
        "同维度换模型零污染检测、断点续建、增量重放与 ≤ 2% 失败率原子切换",
        body,
        actions,
        "shadow-embed-card"
      ) +
      "</div>"
    );
  }

  const st = shadowRes.data || {};
  const statusCode = compact(st.status) || "idle";
  const meta = SHADOW_STATUS_META[statusCode] || { label: statusCode, tone: "idle" };
  const mismatch = Boolean(st.model_fingerprint_mismatch);
  const progressPct = Math.max(0, Math.min(100, Number(st.progress_pct || 0)));
  const failurePct = (Number(st.failure_rate || 0) * 100).toFixed(2);
  const maxFailurePct = (Number(st.max_failure_rate || 0.02) * 100).toFixed(0);
  const generation = Math.max(0, int(st.generation));
  const batchSizeVal =
    draftInputs && draftInputs.batchSize !== "" && draftInputs.batchSize != null
      ? draftInputs.batchSize
      : Math.max(1, int(st.batch_size || 16));
  const batchDelayVal =
    draftInputs && draftInputs.batchDelayMs !== "" && draftInputs.batchDelayMs != null
      ? draftInputs.batchDelayMs
      : Math.max(0, int(st.batch_delay_ms != null ? st.batch_delay_ms : 250));

  let bannerHtml = "";
  if (mismatch) {
    bannerHtml =
      '<div class="shadow-embed-banner is-mismatch" role="alert">' +
        '<div class="shadow-banner-head">' +
          '<span class="shadow-pill is-warn">模型指纹不一致</span>' +
          "<b>" + esc(describeShadowMismatchReason(st.mismatch_reason)) + "</b>" +
        "</div>" +
        "<p>" + esc(compact(st.mismatch_detail) || "当前活跃向量与实时配置模型指纹不匹配，请启动影子索引重建。") + "</p>" +
      "</div>";
  } else if (statusCode === "aborted") {
    bannerHtml =
      '<div class="shadow-embed-banner is-danger" role="alert">' +
        '<div class="shadow-banner-head">' +
          '<span class="shadow-pill is-danger">切换已安全中止</span>' +
          "<b>原活跃向量已 100% 完整保留</b>" +
        "</div>" +
        "<p>" + esc(describeShadowAbortReason(st.abort_reason) || "本次影子构建未满足切换门槛，活跃索引未受任何影响。") + "</p>" +
        (compact(st.last_error) ? '<p class="shadow-err-detail">最近错误：' + esc(st.last_error) + "</p>" : "") +
      "</div>";
  } else if (statusCode === "interrupted") {
    bannerHtml =
      '<div class="shadow-embed-banner is-mismatch">' +
        '<div class="shadow-banner-head">' +
          '<span class="shadow-pill is-warn">检测到断点检查点</span>' +
          "<b>第 " + esc(fmtInt(generation)) + " 版索引重建因进程重启暂停</b>" +
        "</div>" +
        "<p>已保存进度与已生成影子向量完好保留，点击「继续重建」即可从检查点续跑，无需从头消耗额度。</p>" +
      "</div>";
  } else if (statusCode === "completed") {
    bannerHtml =
      '<div class="shadow-embed-banner is-ok">' +
        '<div class="shadow-banner-head">' +
          '<span class="shadow-pill is-ok">指纹一致</span>' +
          "<b>第 " + esc(fmtInt(generation)) + " 版影子索引已原子切换生效</b>" +
        "</div>" +
        "<p>" + esc(compact(st.mismatch_detail) || "活跃向量索引已与当前模型指纹完全同步。") + "</p>" +
      "</div>";
  } else {
    bannerHtml =
      '<div class="shadow-embed-banner is-neutral">' +
        '<div class="shadow-banner-head">' +
          '<span class="shadow-pill is-' + esc(meta.tone) + '">' + esc(describeShadowMismatchReason(st.mismatch_reason)) + "</span>" +
          "<b>" + esc(compact(st.mismatch_detail) || "活跃向量索引状态正常。") + "</b>" +
        "</div>" +
      "</div>";
  }

  const fpGrid =
    '<div class="shadow-fp-grid">' +
      '<div class="shadow-fp-box">' +
        '<div class="shadow-fp-head">' +
          "<b>当前活跃索引指纹</b>" +
          '<span class="shadow-fp-count">活跃向量 ' + esc(fmtInt(st.active_vector_count || 0)) + " 条</span>" +
        "</div>" +
        formatFingerprintMeta(st.active_fingerprint, "尚未登记活跃模型指纹") +
      "</div>" +
      '<div class="shadow-fp-box' + (mismatch ? " is-mismatch" : "") + '">' +
        '<div class="shadow-fp-head">' +
          "<b>实时配置 Provider 指纹</b>" +
          '<span class="shadow-fp-count">候选记忆 ' + esc(fmtInt(st.eligible_memory_count || 0)) + " 条</span>" +
        "</div>" +
        formatFingerprintMeta(st.live_fingerprint, "未检测到可用 Embedding Provider") +
      "</div>" +
    "</div>";

  const progressTone =
    statusCode === "aborted"
      ? "is-danger"
      : statusCode === "completed"
      ? "is-ok"
      : statusCode === "paused" || statusCode === "interrupted"
      ? "is-warn"
      : "is-accent";

  const genVersionLabel =
    generation > 0 ? "索引版本 · 第 " + fmtInt(generation) + " 版" : "索引版本 · 初始版";
  const genVersionTooltip =
    "当前使用初始向量索引；每次完成影子重建并切换新模型后版本号 +1，切库失败则自动保持原版";

  const progressBox =
    '<div class="shadow-progress-box">' +
      '<div class="shadow-progress-head">' +
        '<div class="shadow-progress-title">' +
          '<span class="shadow-pill is-' + esc(meta.tone) + '">' + esc(meta.label) + "</span>" +
          '<span class="shadow-gen-tag" title="' + esc(genVersionTooltip) + '">' + esc(genVersionLabel) + "</span>" +
        "</div>" +
        '<span class="shadow-progress-num">' +
          esc(fmtInt(st.processed_count || 0)) + " / " + esc(fmtInt(st.total_candidates || 0)) +
          "（" + esc(progressPct.toFixed(1)) + "%）" +
        "</span>" +
      "</div>" +
      '<div class="shadow-progress-track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="' + esc(String(Math.round(progressPct))) + '">' +
        '<div class="shadow-progress-fill ' + progressTone + '" style="width:' + esc(String(progressPct)) + '%"></div>' +
      "</div>" +
      '<div class="shadow-kpi-row">' +
        '<div class="shadow-kpi">' +
          '<span class="shadow-kpi-label">已写入影子</span>' +
          '<strong>' + esc(fmtInt(st.succeeded_count || 0)) + "</strong>" +
          '<span class="shadow-kpi-sub">暂存 ' + esc(fmtInt(st.shadow_vector_count || 0)) + " 条</span>" +
        "</div>" +
        '<div class="shadow-kpi">' +
          '<span class="shadow-kpi-label">失败 / 失败率</span>' +
          '<strong' + (Number(st.failure_rate || 0) > Number(st.max_failure_rate || 0.02) ? ' class="is-danger"' : "") + ">" +
            esc(fmtInt(st.failed_count || 0)) + "（" + esc(failurePct) + "%）" +
          "</strong>" +
          '<span class="shadow-kpi-sub">切库门槛 ≤ ' + esc(maxFailurePct) + "%</span>" +
        "</div>" +
        '<div class="shadow-kpi">' +
          '<span class="shadow-kpi-label">增量重放队列</span>' +
          "<strong>" + esc(fmtInt(st.dirty_pending_count || 0)) + " 待重放</strong>" +
          '<span class="shadow-kpi-sub">已重放 ' + esc(fmtInt(st.dirty_replayed_count || 0)) + " 条</span>" +
        "</div>" +
        '<div class="shadow-kpi">' +
          '<span class="shadow-kpi-label">检查点游标</span>' +
          '<strong class="shadow-cursor-val">' + esc(compact(st.cursor_memory_id) || "—") + "</strong>" +
          '<span class="shadow-kpi-sub">重启后支持断点续建</span>' +
        "</div>" +
      "</div>" +
    "</div>";

  const canStart = Boolean(st.can_start);
  const canPause = Boolean(st.can_pause);
  const canResume = Boolean(st.can_resume);
  const canCancel = Boolean(st.can_cancel);

  const actionBar =
    '<div class="shadow-action-bar">' +
      '<div class="shadow-rate-controls">' +
        '<label class="shadow-rate-field" for="shadowBatchSize">' +
          "<span>每批条数</span>" +
          '<input id="shadowBatchSize" type="number" min="1" max="200" value="' + esc(String(batchSizeVal)) + '" />' +
        "</label>" +
        '<label class="shadow-rate-field" for="shadowBatchDelayMs">' +
          "<span>批次间隔 (ms)</span>" +
          '<input id="shadowBatchDelayMs" type="number" min="0" max="30000" step="50" value="' + esc(String(batchDelayVal)) + '" />' +
        "</label>" +
      "</div>" +
      '<div class="shadow-action-btns">' +
        (canResume
          ? '<button class="btn is-primary" type="button" id="shadowEmbedResumeBtn">继续重建</button>'
          : '<button class="btn is-primary" type="button" id="shadowEmbedStartBtn"' + (canStart ? "" : " disabled") + ">启动影子重建</button>") +
        '<button class="btn" type="button" id="shadowEmbedPauseBtn"' + (canPause ? "" : " disabled") + ">暂停</button>" +
        '<button class="btn is-warn-outline" type="button" id="shadowEmbedCancelBtn"' + (canCancel ? "" : " disabled") + ">取消重建</button>" +
      "</div>" +
      '<div class="db-action-hint">影子重建在独立表分批限速生成新向量，期间日常聊天、记忆写入与旧向量召回零中断；主扫描完成后自动重放期间新增/编辑/删除记录，仅当失败率 ≤ 2% 时单事务原子切换并刷新缓存，超阈值或取消时原有活跃向量 100% 完好保留。</div>' +
    "</div>";

  return (
    '<div id="shadowEmbeddingCard" class="shadow-embed-wrap">' +
    card(
      "影子索引重建与 Embedding 模型指纹",
      "检测同维度换模型等指纹变更，在独立影子表限速分批重建并在 ≤ 2% 失败率门槛内原子切库",
      bannerHtml + fpGrid + progressBox + actionBar,
      actions,
      "shadow-embed-card"
    ) +
    "</div>"
  );
}

function fetchShadowEmbeddingSnapshot() {
  return apiPost("/maintenance/shadow-embedding", { action: "status" }, arguments[0])
    .then((res) => ({ ok: true, data: (res && res.data) || res || {} }))
    .catch((err) => ({ ok: false, error: (err && err.message) || "影子索引状态读取失败" }));
}

const LM_ORPHAN_MANUAL_VALUE = "__manual__";

function isLmAbortError(err) {
  return Boolean(err && (err.name === "AbortError" || /aborted|请求已取消/i.test(String(err.message || ""))));
}

function translateLmOrphanError(err, fallbackText) {
  const raw = compact(err && err.message) || compact(err);
  if (!raw) return fallbackText || "操作暂时没有成功，请稍后重试。";
  if (/admin_required/i.test(raw)) return "需要以 AstrBot 面板管理员账号登录后才能执行此操作。";
  if (/csrf_required/i.test(raw)) return "页面安全校验已过期，请刷新页面后再试。";
  if (/confirm_required/i.test(raw)) return "操作确认校验未通过，请重新点击按钮确认。";
  if (/failed to fetch|networkerror|load failed/i.test(raw)) return "网络连接暂时中断，请检查服务是否在线后重试。";
  if (/database is locked|sqlite/i.test(raw)) return "记忆库正在忙，请等待几秒后重试。";
  if (/file is not a database/i.test(raw)) return "所选 LivingMemory 数据库文件已损坏或格式无效，请核对文件后重试。";
  if (/^[a-z0-9_.:-]+$/i.test(raw)) return fallbackText || "操作未完成，请核对所选目标后重试。";
  return raw;
}

function formatLmScopeLabel(scope) {
  const s = compact(scope).toLowerCase();
  if (s === "private" || s === "private_pair") return "私聊";
  if (s === "group" || s === "group_public") return "群聊";
  if (s === "global") return "全局 (global)";
  return "未归属 (unknown)";
}

function formatLmVisibilityLabel(vis) {
  const v = compact(vis).toLowerCase();
  if (v === "private_pair") return "仅私聊双方可见";
  if (v === "group_public") return "群聊公开可见";
  if (v === "shareable") return "跨窗可共享";
  return "隐藏（不参与召回）";
}

function formatLmTimestamp(raw) {
  const text = compact(raw);
  if (!text) return "-";
  if (typeof fmtTime === "function") return fmtTime(text);
  return text.replace("T", " ").slice(0, 19);
}

function fetchLmOrphanStatusSnapshot(signal) {
  const opts = signal ? { signal } : undefined;
  return apiGet("/maintenance/livingmemory-orphans/status", opts)
    .then((res) => ({ ok: true, data: (res && res.data) || res || {} }))
    .catch((err) => {
      if (isLmAbortError(err)) return { ok: false, aborted: true, error: "请求已取消" };
      return { ok: false, error: translateLmOrphanError(err, "暂时无法读取孤儿记忆体检状态") };
    });
}

function renderLmImportTargetSelectOptions(targets, selectedKey) {
  const list = Array.isArray(targets) ? targets : [];
  const opts = [
    '<option value="">暂不自动认领（导入后可再认领）</option>',
  ];
  list.forEach((item) => {
    const key = compact(item && item.target_key);
    if (!key) return;
    const label = compact(item.label) || compact(item.user_name) || compact(item.user_id) || key;
    opts.push(
      '<option value="' + esc(key) + '"' + (selectedKey === key ? " selected" : "") + ">" +
      esc(label) +
      "</option>"
    );
  });
  return opts.join("");
}

function renderLmClaimPreviewBox(previewData) {
  if (!previewData) return "";
  const count = int(previewData.candidate_count);
  const unaffected = int(previewData.unaffected_count);
  const targetSummary = compact(previewData.target && previewData.target.summary) || "已选目标私聊";
  const samples = Array.isArray(previewData.samples) ? previewData.samples : [];
  const summaryHtml =
    '<div class="lm-orphan-preview-head">' +
      '<span class="shadow-pill ' + (count > 0 ? "is-warn" : "is-ok") + '">影响预览（未写入数据库）</span>' +
      "<b>" +
        (count > 0
          ? "预计认领 " + esc(fmtInt(count)) + " 条孤儿/全局记忆 → " + esc(targetSummary)
          : "当前没有需要认领的孤儿记忆") +
      "</b>" +
    "</div>" +
    '<p class="lm-orphan-preview-note">' +
      "其余 " + esc(fmtInt(unaffected)) + " 条已有明确归属的用户或群聊记忆将原样保留，绝不改动；点击「一键认领」前会自动备份数据库。" +
    "</p>";

  const sampleRows = samples.length
    ? '<ul class="lm-orphan-sample-list">' +
      samples.slice(0, 5).map((item) => {
        const beforeScope = formatLmScopeLabel(item.before && item.before.scope);
        const beforeVis = formatLmVisibilityLabel(item.before && item.before.visibility);
        const afterScope = formatLmScopeLabel(item.after && item.after.scope);
        const afterVis = formatLmVisibilityLabel(item.after && item.after.visibility);
        return (
          '<li class="lm-orphan-sample-item">' +
            '<div class="lm-orphan-sample-text">' + esc(compact(item.content_preview) || "（无摘要正文）") + "</div>" +
            '<div class="lm-orphan-sample-diff">' +
              '<span class="lm-diff-chip is-before">' + esc(beforeScope + " · " + beforeVis) + "</span>" +
              '<span class="lm-diff-arrow" aria-hidden="true">→</span>' +
              '<span class="lm-diff-chip is-after">' + esc(afterScope + " · " + afterVis) + "</span>" +
            "</div>" +
          "</li>"
        );
      }).join("") +
      "</ul>"
    : "";

  return '<div id="lmClaimPreviewBox" class="lm-orphan-preview-box">' + summaryHtml + sampleRows + "</div>";
}

function renderLivingMemoryOrphanCard(orphanRes, uiState) {
  const stUi = uiState || {};
  const busy = Boolean(stUi.busy);
  const actions =
    '<button class="btn is-sm" type="button" id="lmOrphanRefreshBtn"' + (busy ? " disabled" : "") + ">刷新体检</button>";

  if (!orphanRes || !orphanRes.ok) {
    const errText = compact(orphanRes && orphanRes.error) || "正在等待读取 LivingMemory 孤儿记忆体检状态";
    const isAdminErr = /管理员/.test(errText);
    const body =
      '<div class="db-health-notice">' +
        "<b>" + esc(isAdminErr ? "需要面板管理员身份" : "暂未获取到孤儿记忆体检状态") + "</b>" +
        "<p>" + esc(errText) + "</p>" +
      "</div>";
    return (
      '<div id="livingMemoryOrphanCard" class="lm-orphan-wrap">' +
      card(
        "LivingMemory 孤儿与全局记忆一键认领",
        "体检未归属的 global / unknown 旧库记忆，先预览影响再一键认领，支持按批次无损撤销",
        body,
        actions,
        "lm-orphan-card"
      ) +
      "</div>"
    );
  }

  const payload = orphanRes.data || {};
  const status = payload.orphan_status || {};
  const targets = Array.isArray(payload.binding_targets) ? payload.binding_targets : [];
  const totalLm = int(status.total_livingmemory);
  const orphanTotal = int(status.orphan_total);
  const globalTotal = int(status.global_orphan_total);
  const batches = Array.isArray(status.claimed_batches) ? status.claimed_batches : [];
  const activeBatchCount = int(status.active_batch_count);

  const defaultSelectedKey = targets.length > 0 ? compact(targets[0].target_key) : LM_ORPHAN_MANUAL_VALUE;
  const selectedKey = stUi.selectedKey !== undefined ? stUi.selectedKey : defaultSelectedKey;
  const showManual = selectedKey === LM_ORPHAN_MANUAL_VALUE || targets.length === 0;
  const manual = stUi.manual || {};

  const bannerHtml =
    orphanTotal > 0
      ? '<div class="shadow-embed-banner is-mismatch" role="status">' +
          '<div class="shadow-banner-head">' +
            '<span class="shadow-pill is-warn">待认领 · ' + esc(fmtInt(orphanTotal)) + " 条</span>" +
            "<b>发现未归属的 LivingMemory 全局 / 孤儿记忆（当前聊天不会被想起）</b>" +
          "</div>" +
          "<p>这些记忆因旧库标记为 global 或缺少会话归属而被暂时隐藏。选择下方目标私聊，先点「先预览影响」确认条数与样本，再点「一键认领」即可立即恢复召回；认领前自动备份，随时可按批次撤销。</p>" +
        "</div>"
      : '<div class="shadow-embed-banner is-ok" role="status">' +
          '<div class="shadow-banner-head">' +
            '<span class="shadow-pill is-ok">状态健康</span>' +
            "<b>" +
              (totalLm > 0
                ? "全部 " + esc(fmtInt(totalLm)) + " 条 LivingMemory 记忆均已具备清晰归属"
                : "当前没有待认领的 LivingMemory 孤儿或全局记忆") +
            "</b>" +
          "</div>" +
          "<p>若后续从旧库导入新数据，可直接在下方「4. LivingMemory 导入」中选好目标私聊，或导入后回到这里一键认领。</p>" +
        "</div>";

  const metricsHtml =
    '<div class="lm-orphan-metrics">' +
      '<div class="lm-metric"><span class="lm-metric-label">LivingMemory 总计</span><b class="lm-metric-val mono">' + esc(fmtInt(totalLm)) + "</b></div>" +
      '<div class="lm-metric' + (orphanTotal > 0 ? " is-warn" : "") + '"><span class="lm-metric-label">待认领孤儿</span><b class="lm-metric-val mono">' + esc(fmtInt(orphanTotal)) + "</b></div>" +
      '<div class="lm-metric"><span class="lm-metric-label">global 来源</span><b class="lm-metric-val mono">' + esc(fmtInt(globalTotal)) + "</b></div>" +
      '<div class="lm-metric"><span class="lm-metric-label">可撤销批次</span><b class="lm-metric-val mono">' + esc(fmtInt(activeBatchCount)) + "</b></div>" +
    "</div>";

  const targetOptions = targets
    .map((item) => {
      const key = compact(item && item.target_key);
      const label = compact(item && item.label) || compact(item && item.user_id) || key;
      return '<option value="' + esc(key) + '"' + (selectedKey === key ? " selected" : "") + ">" + esc(label) + "</option>";
    })
    .join("") +
    '<option value="' + LM_ORPHAN_MANUAL_VALUE + '"' + (showManual ? " selected" : "") + ">" +
      (targets.length > 0 ? "手动填写目标私聊（适用于刚切平台尚未建会话的新身份）" : "暂未检测到已有私聊窗口 — 点此手动填写目标私聊") +
    "</option>";

  const manualBoxHtml =
    '<div id="lmClaimManualBox" class="lm-orphan-manual-grid"' + (showManual ? "" : " hidden") + ">" +
      '<label class="lm-field"><span>目标用户 ID / 身份 ID（必填）</span>' +
        '<input id="lmManualUserId" class="migrate-inline-input" type="text" placeholder="例如 Telegram 或 QQ 的用户 ID" value="' + esc(compact(manual.user_id)) + '" />' +
      "</label>" +
      '<label class="lm-field"><span>目标平台（建议填写）</span>' +
        '<input id="lmManualPlatform" class="migrate-inline-input" type="text" placeholder="例如 telegram / aiocqhttp" value="' + esc(compact(manual.platform)) + '" />' +
      "</label>" +
      '<label class="lm-field"><span>人格 ID（可选）</span>' +
        '<input id="lmManualPersonaId" class="migrate-inline-input" type="text" placeholder="留空则不限制人格" value="' + esc(compact(manual.persona_id)) + '" />' +
      "</label>" +
      '<label class="lm-field"><span>完整会话 ID（可选）</span>' +
        '<input id="lmManualSessionId" class="migrate-inline-input" type="text" placeholder="留空将按平台与用户自动推导" value="' + esc(compact(manual.session_id)) + '" />' +
      "</label>" +
    "</div>";

  const selectorHtml =
    '<div class="lm-orphan-control-box">' +
      '<label class="lm-field lm-field-full" for="lmClaimTargetSelect">' +
        "<span>目标私聊身份 / 会话（孤儿记忆将归属到该私聊，绝不污染其他用户或群聊）</span>" +
        '<select id="lmClaimTargetSelect" class="acl-select lm-claim-select"' + (busy ? " disabled" : "") + ">" +
          targetOptions +
        "</select>" +
      "</label>" +
      manualBoxHtml +
      '<div class="lm-orphan-actions">' +
        '<button class="btn is-sm" type="button" id="lmClaimPreviewBtn"' + (busy ? " disabled" : "") + ">" +
          (busy && stUi.busyAction === "preview" ? "正在预览…" : "先预览影响") +
        "</button>" +
        '<button class="btn is-sm is-primary" type="button" id="lmClaimApplyBtn"' + (busy || orphanTotal <= 0 ? " disabled" : "") + ">" +
          (busy && stUi.busyAction === "apply" ? "正在备份并认领…" : "一键认领") +
        "</button>" +
        '<span class="lm-orphan-safe-hint">执行前自动备份数据库 · 支持按批次 100% 撤销</span>' +
      "</div>" +
    "</div>";

  const previewHtml = renderLmClaimPreviewBox(stUi.previewData || null);

  const batchesHtml = batches.length
    ? '<div id="lmClaimBatchList" class="lm-orphan-batches">' +
        '<div class="lm-orphan-batches-head"><b>最近认领批次（可无损撤销）</b><span>共 ' + esc(fmtInt(batches.length)) + " 条记录</span></div>" +
        '<ul class="lm-batch-list">' +
        batches.slice(0, 8).map((batch) => {
          const bid = compact(batch.batch_id);
          const isApplied = compact(batch.status) === "applied";
          const targetLabel = compact(batch.target_summary) || compact(batch.target && batch.target.summary) || "-";
          const backupFile = compact(batch.backup_file);
          return (
            '<li class="lm-batch-item' + (isApplied ? "" : " is-reverted") + '">' +
              '<div class="lm-batch-info">' +
                '<div class="lm-batch-top">' +
                  '<span class="shadow-pill ' + (isApplied ? "is-ok" : "is-idle") + '">' + (isApplied ? "已生效" : "已撤销") + "</span>" +
                  '<code class="lm-batch-id mono">' + esc(bid) + "</code>" +
                  '<span class="lm-batch-count">' + esc(fmtInt(batch.claimed_count || 0)) + " 条记忆</span>" +
                "</div>" +
                '<div class="lm-batch-meta">' +
                  "<span>目标：" + esc(targetLabel) + "</span>" +
                  "<span>时间：" + esc(formatLmTimestamp(batch.created_at)) + "</span>" +
                  (backupFile ? "<span>备份：" + esc(backupFile) + "</span>" : "") +
                "</div>" +
              "</div>" +
              (isApplied
                ? '<button class="btn is-sm lm-undo-btn" type="button" data-lm-undo-batch="' + esc(bid) + '"' + (busy ? " disabled" : "") + ">撤销该批次</button>"
                : '<span class="lm-batch-done-note">已还原</span>') +
            "</li>"
          );
        }).join("") +
        "</ul>" +
      "</div>"
    : "";

  return (
    '<div id="livingMemoryOrphanCard" class="lm-orphan-wrap">' +
    card(
      "LivingMemory 孤儿与全局记忆一键认领",
      "体检未归属的 global / unknown 旧库记忆，先预览影响再一键认领，支持按批次无损撤销",
      bannerHtml + metricsHtml + selectorHtml + previewHtml + batchesHtml,
      actions,
      "lm-orphan-card"
    ) +
    "</div>"
  );
}

function renderMigrateOutputContent(output) {
  return output
    ? '<pre style="margin:0;max-height:min(460px,58dvh);overflow:auto;font-size:11.5px;line-height:1.6;color:var(--text-2);white-space:pre-wrap;word-break:break-all">' + esc(jsonPreview(output)) + "</pre>"
    : emptyState("还没有输出", "执行任一操作后，结果会显示在这里。");
}

async function copyTextValue(text) {
  const value = String(text || "").trim();
  if (!value) return false;
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(value);
      return true;
    } catch (_) {
      // Fallback to execCommand below for insecure contexts / embedded WebViews.
    }
  }
  try {
    const area = document.createElement("textarea");
    area.value = value;
    area.setAttribute("readonly", "readonly");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand && document.execCommand("copy");
    document.body.removeChild(area);
    return !!ok;
  } catch (_) {
    return false;
  }
}

function renderAllowedPathHint(label, dirPath) {
  const cleanPath = compact(dirPath);
  if (!cleanPath) return "";
  return (
    '<div class="allowed-path-hint">' +
    '<span class="allowed-path-hint-text">' +
    esc(label) +
    '：<code class="allowed-path-hint-code">' +
    esc(cleanPath) +
    "</code></span>" +
    '<button class="btn is-sm allowed-path-hint-btn" type="button" data-copy-path="' +
    esc(cleanPath) +
    '">复制路径</button>' +
    "</div>"
  );
}

/* ---------- 记忆时光机 ---------- */
const MUTATION_LEDGER_OP_META = {
  decay_archive: { label: "睡眠衰减归档", shortLabel: "衰减归档", tone: "sleep" },
  orphan_claim: { label: "孤儿记忆认领", shortLabel: "孤儿认领", tone: "claim" },
  dedup_merge: { label: "记忆去重合并", shortLabel: "去重合并", tone: "merge" },
  resummarize: { label: "一键重总结", shortLabel: "重总结", tone: "resummarize" },
};

const MUTATION_LEDGER_STATUS_META = {
  active: { label: "可放回", tone: "active" },
  rolled_back: { label: "已放回记忆", tone: "restored" },
  expired: { label: "已过保留期", tone: "expired" },
};

function fetchMutationLedgerSnapshot(limit) {
  const safeLimit = Math.max(1, Math.min(200, int(limit) || 50));
  return apiGet("/maintenance/mutation-ledger?limit=" + encodeURIComponent(String(safeLimit)))
    .then((res) => ({ ok: true, data: (res && res.data) || res || { items: [], total: 0, ttl_days: 30 } }))
    .catch((err) => ({ ok: false, error: (err && err.message) || "时光机账本读取失败" }));
}

function formatLedgerDateGroup(iso, nowDate) {
  const raw = compact(iso);
  if (!raw) return { key: "unknown", label: "较早记录", clock: "-" };
  const parsed = new Date(raw);
  if (Number.isNaN(parsed.getTime())) {
    const fallbackDay = raw.slice(0, 10) || "unknown";
    return { key: fallbackDay, label: fallbackDay, clock: raw.slice(11, 16) || raw };
  }
  const pad2 = (n) => (n < 10 ? "0" + n : String(n));
  const y = parsed.getFullYear();
  const m = pad2(parsed.getMonth() + 1);
  const d = pad2(parsed.getDate());
  const hh = pad2(parsed.getHours());
  const mm = pad2(parsed.getMinutes());
  const key = y + "-" + m + "-" + d;
  const ref =
    nowDate && typeof nowDate.getTime === "function" && !Number.isNaN(nowDate.getTime())
      ? nowDate
      : new Date();
  const todayKey = ref.getFullYear() + "-" + pad2(ref.getMonth() + 1) + "-" + pad2(ref.getDate());
  const yestDate = new Date(ref.getFullYear(), ref.getMonth(), ref.getDate() - 1);
  const yestKey = yestDate.getFullYear() + "-" + pad2(yestDate.getMonth() + 1) + "-" + pad2(yestDate.getDate());
  let label = y + "年" + m + "月" + d + "日";
  if (key === todayKey) label = "今天 · " + m + "月" + d + "日";
  else if (key === yestKey) label = "昨天 · " + m + "月" + d + "日";
  return { key, label, clock: hh + ":" + mm };
}

function groupMutationLedgerByDate(items, nowDate) {
  const groups = [];
  const byKey = new Map();
  (Array.isArray(items) ? items : []).forEach((item) => {
    if (!item || typeof item !== "object") return;
    const info = formatLedgerDateGroup(item.created_at, nowDate);
    let group = byKey.get(info.key);
    if (!group) {
      group = { key: info.key, label: info.label, items: [] };
      byKey.set(info.key, group);
      groups.push(group);
    }
    group.items.push(Object.assign({}, item, { _clock: info.clock }));
  });
  return groups;
}

function renderMutationLedgerCard(ledgerRes, activeFilter, nowDate) {
  const currentFilter = compact(activeFilter) || "all";
  const actions =
    '<button class="btn is-sm" type="button" id="mutationLedgerRefreshBtn">刷新时间轴</button>';

  if (!ledgerRes || !ledgerRes.ok) {
    const errText = compact(ledgerRes && ledgerRes.error) || "无法读取记忆时光机账本";
    const isAdminErr = /admin_required|管理员/i.test(errText);
    const body =
      '<div class="db-health-notice">' +
        "<b>" + esc(isAdminErr ? "需要面板管理员身份" : "暂未获取到记忆时光机记录") + "</b>" +
        "<p>" + esc(isAdminErr ? "请以 AstrBot 面板管理员账号登录后查看近 30 天的记忆整理时间轴与执行放回操作。" : errText) + "</p>" +
      "</div>";
    return (
      '<div id="mutationLedgerCard" class="ledger-card-wrap">' +
      card(
        "记忆时光机",
        "近 30 天内归档整理、去重合并、孤儿认领与重总结均有完整快照，随时可一键放回记忆里",
        body,
        actions,
        "mutation-ledger-card"
      ) +
      "</div>"
    );
  }

  const payload = ledgerRes.data || {};
  const allItems = Array.isArray(payload.items) ? payload.items : [];
  const ttlDays = Math.max(1, int(payload.ttl_days) || 30);
  const activeCount = allItems.filter((it) => it && it.can_rollback).length;
  const restoredCount = allItems.filter((it) => it && it.status === "rolled_back").length;
  const filteredItems =
    currentFilter === "all"
      ? allItems
      : allItems.filter((it) => it && compact(it.op_kind) === currentFilter);

  const countByKind = { all: allItems.length };
  Object.keys(MUTATION_LEDGER_OP_META).forEach((k) => {
    countByKind[k] = 0;
  });
  allItems.forEach((it) => {
    const k = compact(it && it.op_kind);
    if (k && Object.prototype.hasOwnProperty.call(countByKind, k)) {
      countByKind[k] += 1;
    }
  });

  const filterChips = [
    { key: "all", label: "全部" },
    { key: "decay_archive", label: MUTATION_LEDGER_OP_META.decay_archive.shortLabel },
    { key: "dedup_merge", label: MUTATION_LEDGER_OP_META.dedup_merge.shortLabel },
    { key: "resummarize", label: MUTATION_LEDGER_OP_META.resummarize.shortLabel },
    { key: "orphan_claim", label: MUTATION_LEDGER_OP_META.orphan_claim.shortLabel },
  ]
    .map((chip) => {
      const isActive = currentFilter === chip.key;
      const chipCount = int(countByKind[chip.key]);
      return (
        '<button type="button" class="ledger-filter-chip' + (isActive ? " is-active" : "") + '"' +
        ' data-ledger-filter="' + esc(chip.key) + '"' +
        ' aria-pressed="' + (isActive ? "true" : "false") + '">' +
        '<span>' + esc(chip.label) + "</span>" +
        '<span class="ledger-filter-count">' + esc(fmtInt(chipCount)) + "</span>" +
        "</button>"
      );
    })
    .join("");

  const overviewBar =
    '<div class="ledger-overview-bar">' +
      '<div class="ledger-stats-row">' +
        '<span class="ledger-stat-pill">近 ' + esc(fmtInt(ttlDays)) + ' 天共 <strong>' + esc(fmtInt(allItems.length)) + "</strong> 次变动</span>" +
        '<span class="ledger-stat-pill is-active">可放回 <strong>' + esc(fmtInt(activeCount)) + "</strong> 次</span>" +
        '<span class="ledger-stat-pill is-restored">已放回 <strong>' + esc(fmtInt(restoredCount)) + "</strong> 次</span>" +
      "</div>" +
      '<div class="ledger-filter-bar" role="group" aria-label="按变动类型筛选">' +
        filterChips +
      "</div>" +
    "</div>";

  const groups = groupMutationLedgerByDate(filteredItems, nowDate);
  const timelineHtml = groups.length
    ? '<div class="ledger-timeline">' +
      groups
        .map((group) => {
          const rowsHtml = group.items
            .map((item) => {
              const opKind = compact(item.op_kind);
              const opMeta = MUTATION_LEDGER_OP_META[opKind] || {
                label: compact(item.op_label) || opKind || "记忆变动",
                shortLabel: compact(item.op_short_label) || "变动",
                tone: "default",
              };
              const statusCode = compact(item.status) || (item.rolled_back_at ? "rolled_back" : "active");
              const statusMeta = MUTATION_LEDGER_STATUS_META[statusCode] || {
                label: compact(item.status_label) || statusCode,
                tone: "default",
              };
              const batchId = compact(item.batch_id);
              const summaryText = compact(item.summary_text) || "记录了一次记忆整理变动";
              const affectedCount = Math.max(0, int(item.affected_count));
              const canRollback = Boolean(item.can_rollback) && statusCode === "active";
              const safeTone = /^(sleep|claim|merge|resummarize|default)$/.test(opMeta.tone)
                ? opMeta.tone
                : "default";
              const safeStatusTone = /^(active|restored|expired|default)$/.test(statusMeta.tone)
                ? statusMeta.tone
                : "default";
              const actionHtml = canRollback
                ? '<button class="btn is-sm ledger-rewind-btn" type="button" data-ledger-rollback="' +
                  esc(batchId) +
                  '" data-ledger-summary="' +
                  esc(summaryText) +
                  '">放回记忆里</button>'
                : '<span class="ledger-done-note">' +
                  esc(
                    statusCode === "rolled_back"
                      ? (item.rolled_back_at ? "已放回 · " + fmtTime(item.rolled_back_at) : "已放回记忆")
                      : "已过 30 天保留期"
                  ) +
                  "</span>";

              return (
                '<article class="ledger-row is-' + safeStatusTone + '" data-ledger-batch="' + esc(batchId) + '">' +
                  '<div class="ledger-row-main">' +
                    '<div class="ledger-row-head">' +
                      '<span class="ledger-row-clock">' + esc(item._clock || fmtTime(item.created_at)) + "</span>" +
                      '<span class="ledger-pill is-kind-' + safeTone + '">' + esc(compact(item.op_label) || opMeta.label) + "</span>" +
                      '<span class="ledger-pill">影响 ' + esc(fmtInt(affectedCount)) + " 条</span>" +
                      '<span class="ledger-pill is-status-' + safeStatusTone + '">' + esc(compact(item.status_label) || statusMeta.label) + "</span>" +
                    "</div>" +
                    '<p class="ledger-row-summary">' + esc(summaryText) + "</p>" +
                    '<div class="ledger-row-meta">' +
                      '<code class="ledger-batch-code">' + esc(batchId) + "</code>" +
                      (compact(item.actor) ? '<span>· 触发：' + esc(item.actor) + "</span>" : "") +
                    "</div>" +
                  "</div>" +
                  '<div class="ledger-row-actions">' +
                    actionHtml +
                  "</div>" +
                "</article>"
              );
            })
            .join("");

          return (
            '<section class="ledger-date-group" data-ledger-date="' + esc(group.key) + '">' +
              '<header class="ledger-date-head">' +
                '<span class="ledger-date-dot" aria-hidden="true"></span>' +
                '<h4 class="ledger-date-title">' + esc(group.label) + "</h4>" +
                '<span class="ledger-date-count">' + esc(fmtInt(group.items.length)) + " 条记录</span>" +
              "</header>" +
              '<div class="ledger-date-items">' + rowsHtml + "</div>" +
            "</section>"
          );
        })
        .join("") +
      "</div>"
    : emptyState(
        currentFilter === "all" ? "近 30 天还没有记忆整理变动" : "当前分类下暂无变动记录",
        currentFilter === "all"
          ? "当她夜间归档旧琐事、去重合并、认领记忆或重新总结后，这里会自动留存可随时一键放回的完整快照。"
          : "切换回「全部」可查看其他类型的记忆变动时间轴。"
      );

  return (
    '<div id="mutationLedgerCard" class="ledger-card-wrap">' +
    card(
      "记忆时光机",
      "近 " + fmtInt(ttlDays) + " 天内归档整理、去重合并、孤儿认领与重总结均有完整快照，随时可一键安稳放回记忆里",
      overviewBar + timelineHtml,
      actions,
      "mutation-ledger-card"
    ) +
    "</div>"
  );
}

defineView("migrate", {
  title: "维护与迁移",
  navLabel: "维护与迁移",
  eyebrow: "Import · Maintenance",
  hint: "记忆健康诊所、记忆时光机、数据库体检瘦身、影子向量重建、功能预设、运维诊断、可移植数据、LivingMemory 迁移与可回滚审计",
  async load(_opts, reqCtx) {
    const reqOpts = reqCtx && reqCtx.signal ? { signal: reqCtx.signal } : undefined;
    const [preset, dbHealth, backups, mutationLedger, shadowEmbed, lmOrphans] = await Promise.all([
      apiTry(() => apiGet("/operations/preset", reqOpts), { preset: {}, allowed_import_roots: {} }),
      fetchDbHealthSnapshot(reqOpts),
      fetchBackupsSnapshot(reqOpts),
      fetchMutationLedgerSnapshot(50),
      fetchShadowEmbeddingSnapshot(reqOpts),
      fetchLmOrphanStatusSnapshot(reqOpts && reqOpts.signal),
    ]);
    return {
      preset: preset.preset || {},
      healthClinic: { loading: true },
      clinicLastRepair: migrateHealthClinicRepair,
      dbHealth,
      backups,
      mutationLedger,
      shadowEmbed,
      lmOrphans,
      dbShrinkReport: migrateDbShrinkReport,
      allowedRoots: preset.allowed_import_roots || {},
      output: migrateOutput,
    };
  },
  render(data) {
    const preset = data.preset || {};
    const allowedRoots = data.allowedRoots || {};
    const current = compact(preset.preset) || compact(preset.current) || "-";
    const lmTargets = (data.lmOrphans && data.lmOrphans.ok && data.lmOrphans.data && Array.isArray(data.lmOrphans.data.binding_targets))
      ? data.lmOrphans.data.binding_targets
      : [];

    const healthClinicCard = renderHealthClinicCard(data.healthClinic, data.clinicLastRepair);
    const dbHealthCard = renderDbHealthCard(data.dbHealth, data.dbShrinkReport);
    const backupCard = renderBackupManagerCard(data.backups);
    const mutationLedgerCard = renderMutationLedgerCard(data.mutationLedger, "all");
    const shadowEmbedCard = renderShadowEmbeddingCard(data.shadowEmbed, null);
    const lmOrphanCard = renderLivingMemoryOrphanCard(data.lmOrphans, null);

    const presets =
      '<div class="tool-block"><b>1. 功能预设（轻量 / 标准 / 陪伴）</b>' +
      "<p>控制「记多少、用哪些能力」：轻量关闭外部检索调用；标准平衡功能与成本；陪伴提高关系与连续性记忆预算。与「设置 → 性能调优」互不冲突，已有 Provider 选择不会被覆盖。</p>" +
      '<div class="tool-actions">' +
      Object.keys(PRESET_LABELS)
        .map((key) => '<button class="btn is-sm' + (current === key ? " is-primary" : "") + '" type="button" data-preset="' + key + '">' + PRESET_LABELS[key] + "</button>")
        .join("") +
      '<span class="badge" style="margin-left:auto">当前：' + esc(PRESET_LABELS[current] || current) + "</span>" +
      "</div></div>";

    const tools = [
      {
        title: "2. 运维诊断",
        desc: "查看检索路径、缓存命中率、模型 Token 与耗时。",
        actions: [["diagnosticsBtn", "生成诊断"]],
      },
      {
        title: "3. 可移植数据",
        desc: "仅用于本插件导出的 UTF-8 JSONL，包含记忆、身份、关系、时间线与 ACL。",
        pathHint: renderAllowedPathHint(
          "当前允许存放目录",
          allowedRoots.portable_export_dir || allowedRoots.memory_data_dir
        ),
        input: "portablePath",
        placeholder: "导入时填写允许目录内的 JSONL 路径；导出无需填写",
        actions: [
          ["portableExportBtn", "导出"],
          ["portablePreviewBtn", "预览"],
          ["portableImportBtn", "导入"],
        ],
      },
      {
        title: "4. LivingMemory 导入",
        desc: "先预览可导入数量和跳过原因，再执行导入。支持填 .db 文件或所在目录路径，留空自动扫描；如旧库含 global/无归属记忆，可在下方顺手选好归属私聊。",
        pathHint: renderAllowedPathHint(
          "当前允许存放目录（plugin_data）",
          allowedRoots.plugin_data_dir || allowedRoots.memory_data_dir
        ),
        input: "lmPath",
        placeholder: "LivingMemory 数据库文件或目录路径，可留空自动扫描",
        extraHtml:
          '<label class="lm-field lm-import-bind-row" for="lmImportTargetSelect">' +
            "<span>导入时自动认领 global / 无归属记忆（可选）</span>" +
            '<select id="lmImportTargetSelect" class="acl-select lm-claim-select">' +
              renderLmImportTargetSelectOptions(lmTargets, "") +
            "</select>" +
          "</label>",
        actions: [
          ["lmPreviewBtn", "预览导入"],
          ["lmRunBtn", "执行导入"],
        ],
      },
      {
        title: "5. 内容修复",
        desc: "修复早期导入后只剩旧库编号的记忆。",
        input: "lmRepairPath",
        placeholder: "LivingMemory 数据库文件或目录路径，可留空自动扫描",
        actions: [["lmRepairBtn", "修复内容"]],
      },
      {
        title: "6. 维护检查",
        desc: "修复索引、刷新统计并整理数据库状态。",
        actions: [["maintenanceBtn", "运行维护"]],
      },
      {
        title: "7. 汇总批次释放",
        desc: "被证据门禁隔离的批次会永远持有其时间线事件，那些原文不会再进入任何后续批次。填批次 ID 后由人工复核决定：重新排队（事件交还，可被新批次消费）或放弃（永久删除原文，无法通过重新排队恢复）。",
        input: "releaseBatchId",
        placeholder: "sb_... 批次 ID",
        actions: [
          ["releaseRetryBtn", "重新排队"],
          ["releaseDiscardBtn", "放弃并关闭"],
        ],
      },
      {
        title: "8. 可回滚记忆审计",
        desc: "先生成证据约束的预览，再明确应用；已应用批次可回滚。",
        audits: true,
        actions: [
          ["auditPreviewBtn", "生成预览"],
          ["auditStatusBtn", "读取状态"],
          ["auditApplyBtn", "应用"],
          ["auditRollbackBtn", "回滚"],
        ],
      },
      {
        id: "proactiveIdentityRepairCard",
        title: "9. 主动消息身份与 unknown 记忆无损修复",
        desc: "无损修复历史主动消息合成会话的身份归属，并将未在原文出现的 unknown 称呼替换为真实昵称；保留完整逐行快照，支持预览与一键回滚，不删除正常总结。",
        actions: [
          ["proactiveRepairPreviewBtn", "预览受影响记录"],
          ["proactiveRepairApplyBtn", "一键无损修复"],
          ["proactiveRepairRevertBtn", "一键回滚"],
        ],
      },
      {
        title: "10. 危险清理",
        desc: "清空会先备份数据库，再删除记忆、权限规则、时间线、关系、身份与注入日志。",
        danger: true,
        actions: [["clearAllBtn", "清空全部记忆"]],
      },
    ]
      .map((tool) => {
        const input = tool.input
          ? '<input id="' + tool.input + '" class="migrate-inline-input" type="text" placeholder="' + esc(tool.placeholder || "") + '" />'
          : "";
        const audits = tool.audits
          ? '<div class="audit-input-row">' +
            '<input id="auditLimit" class="audit-limit-input" type="number" min="0" max="100" value="0" />' +
            '<input id="auditBatch" class="audit-batch-input" type="text" placeholder="audit_..." />' +
            "</div>"
          : "";
        return (
          '<div class="tool-block"' + (tool.id ? ' id="' + esc(tool.id) + '"' : "") + '><b>' + esc(tool.title) + "</b><p>" + esc(tool.desc) + "</p>" +
          (tool.pathHint || "") + input + (tool.extraHtml || "") + audits +
          '<div class="tool-actions">' +
          (tool.actions || [])
            .map((row) => '<button class="btn is-sm' + (tool.danger ? " is-danger" : "") + '" type="button" id="' + row[0] + '">' + esc(row[1]) + "</button>")
            .join("") +
          "</div></div>"
        );
      })
      .join("");

    return (
      '<div id="healthClinicSlot">' + healthClinicCard + "</div>" +
      '<div id="dbHealthSlot">' + dbHealthCard + "</div>" +
      '<div id="backupManagerSlot">' + backupCard + "</div>" +
      '<div id="mutationLedgerSlot">' + mutationLedgerCard + "</div>" +
      '<div id="shadowEmbeddingSlot">' + shadowEmbedCard + "</div>" +
      '<div id="livingMemoryOrphanSlot">' + lmOrphanCard + "</div>" +
      '<div class="grid split-2">' +
      card("维护工具", "按顺序执行更稳妥", presets + tools) +
      card(
        "输出",
        "最近一次操作结果",
        '<div id="migrateOutputSlot">' + renderMigrateOutputContent(data.output) + "</div>"
      ) +
      "</div>"
    );
  },
  mount(node, data) {
    let healthClinicBusy = false;
    let healthClinicController = null;
    const abortHealthClinicRequests = () => {
      if (healthClinicController && typeof healthClinicController.abort === "function") {
        try { healthClinicController.abort(); } catch (_err) { /* 忽略 */ }
      }
      healthClinicController = null;
    };
    let dbHealthRefreshBusy = false;
    let backupBusy = false;
    let ledgerBusy = false;
    let ledgerFilter = "all";
    let latestLedgerRes = data && data.mutationLedger ? data.mutationLedger : null;
    let shadowRefreshBusy = false;
    let shadowPollTimer = 0;
    const shadowDraft = { batchSize: "", batchDelayMs: "" };
    let lmOrphanSnapshot = (data && data.lmOrphans) || null;
    let lmOrphanUi = {
      busy: false,
      busyAction: "",
      selectedKey: undefined,
      manual: { user_id: "", platform: "", persona_id: "", session_id: "" },
      previewData: null,
    };
    let lmOrphanController = null;

    const createLmAbortController = () => {
      if (lmOrphanController && typeof lmOrphanController.abort === "function") {
        try { lmOrphanController.abort(); } catch (_err) { /* 忽略 */ }
      }
      lmOrphanController = typeof AbortController === "function" ? new AbortController() : null;
      return lmOrphanController ? lmOrphanController.signal : undefined;
    };

    const abortLmOrphanRequests = () => {
      if (lmOrphanController && typeof lmOrphanController.abort === "function") {
        try { lmOrphanController.abort(); } catch (_err) { /* 忽略 */ }
      }
      lmOrphanController = null;
    };

    const getLmBindingTargets = () => (
      lmOrphanSnapshot && lmOrphanSnapshot.ok && lmOrphanSnapshot.data && Array.isArray(lmOrphanSnapshot.data.binding_targets)
        ? lmOrphanSnapshot.data.binding_targets
        : []
    );

    const syncLmImportTargetDropdown = () => {
      const importSel = $("#lmImportTargetSelect", node);
      if (!importSel) return;
      const prevVal = compact(importSel.value);
      importSel.innerHTML = renderLmImportTargetSelectOptions(getLmBindingTargets(), prevVal);
    };

    const syncLmManualDraftFromDom = () => {
      const uidEl = $("#lmManualUserId", node);
      const platEl = $("#lmManualPlatform", node);
      const personaEl = $("#lmManualPersonaId", node);
      const sessEl = $("#lmManualSessionId", node);
      if (uidEl) lmOrphanUi.manual.user_id = compact(uidEl.value);
      if (platEl) lmOrphanUi.manual.platform = compact(platEl.value);
      if (personaEl) lmOrphanUi.manual.persona_id = compact(personaEl.value);
      if (sessEl) lmOrphanUi.manual.session_id = compact(sessEl.value);
    };

    const resolveSelectedLmTarget = () => {
      const sel = $("#lmClaimTargetSelect", node);
      const key = sel ? compact(sel.value) : compact(lmOrphanUi.selectedKey);
      lmOrphanUi.selectedKey = key;
      const targets = getLmBindingTargets();
      if (key && key !== LM_ORPHAN_MANUAL_VALUE) {
        const matched = targets.find((it) => compact(it && it.target_key) === key);
        if (matched) {
          return {
            scope: compact(matched.scope) || "private",
            visibility: compact(matched.visibility) || "private_pair",
            user_id: compact(matched.user_id),
            identity_id: compact(matched.identity_id),
            user_name: compact(matched.user_name),
            session_id: compact(matched.session_id),
            platform: compact(matched.platform),
            owner_bot_id: compact(matched.owner_bot_id),
            persona_id: compact(matched.persona_id),
          };
        }
      }
      syncLmManualDraftFromDom();
      const userId = compact(lmOrphanUi.manual.user_id);
      const sessionId = compact(lmOrphanUi.manual.session_id);
      if (!userId && !sessionId) {
        return null;
      }
      return {
        scope: "private",
        visibility: "private_pair",
        user_id: userId,
        identity_id: userId,
        platform: compact(lmOrphanUi.manual.platform),
        persona_id: compact(lmOrphanUi.manual.persona_id),
        session_id: sessionId,
      };
    };

    const resolveLmImportBindingTarget = () => {
      const importSel = $("#lmImportTargetSelect", node);
      const key = importSel ? compact(importSel.value) : "";
      if (!key) return null;
      const matched = getLmBindingTargets().find((it) => compact(it && it.target_key) === key);
      if (!matched) return null;
      return {
        scope: compact(matched.scope) || "private",
        visibility: compact(matched.visibility) || "private_pair",
        user_id: compact(matched.user_id),
        identity_id: compact(matched.identity_id),
        user_name: compact(matched.user_name),
        session_id: compact(matched.session_id),
        platform: compact(matched.platform),
        owner_bot_id: compact(matched.owner_bot_id),
        persona_id: compact(matched.persona_id),
      };
    };

    const renderLmOrphanSlotInPlace = () => {
      const slot = $("#livingMemoryOrphanSlot", node);
      if (!slot) return;
      syncLmManualDraftFromDom();
      slot.innerHTML = renderLivingMemoryOrphanCard(lmOrphanSnapshot, lmOrphanUi);
      bindLmOrphanControls();
      syncLmImportTargetDropdown();
    };

    const refreshLmOrphansInPlace = async (opts) => {
      const showToast = Boolean(opts && opts.showToast);
      const silent = Boolean(opts && opts.silent);
      if (lmOrphanUi.busy && !silent) return;
      const signal = createLmAbortController();
      if (!silent) {
        lmOrphanUi.busy = true;
        lmOrphanUi.busyAction = "refresh";
        renderLmOrphanSlotInPlace();
      }
      try {
        const fresh = await fetchLmOrphanStatusSnapshot(signal);
        if (fresh && fresh.aborted) return;
        if (!node.isConnected) return;
        lmOrphanSnapshot = fresh;
        lmOrphanUi.busy = false;
        lmOrphanUi.busyAction = "";
        renderLmOrphanSlotInPlace();
        if (showToast) {
          if (fresh.ok) {
            const cnt = int(fresh.data && fresh.data.orphan_status && fresh.data.orphan_status.orphan_total);
            toast(cnt > 0 ? "体检完成：发现 " + cnt + " 条待认领孤儿记忆" : "体检完成：当前无待认领孤儿记忆", "ok");
          } else {
            toast(translateLmOrphanError(fresh.error, "体检刷新失败"), "error");
          }
        }
      } finally {
        if (!silent && lmOrphanUi.busy) {
          lmOrphanUi.busy = false;
          lmOrphanUi.busyAction = "";
          if (node.isConnected) renderLmOrphanSlotInPlace();
        }
      }
    };

    const runLmOrphanClaim = async (dryRun) => {
      if (lmOrphanUi.busy) return;
      const target = resolveSelectedLmTarget();
      if (!target) {
        toast("请先在下拉框选择目标私聊，或在手动输入框填写目标用户 ID / 会话 ID。", "error");
        return;
      }
      const signal = createLmAbortController();
      lmOrphanUi.busy = true;
      lmOrphanUi.busyAction = dryRun ? "preview" : "apply";
      renderLmOrphanSlotInPlace();
      try {
        const res = await apiPost(
          "/maintenance/livingmemory-orphans/claim",
          { target, dry_run: Boolean(dryRun), create_backup: true, sample_limit: 8 },
          signal ? { signal } : undefined
        );
        if (!node.isConnected) return;
        migrateOutput = res;
        syncMigrateOutputSlot();
        if (dryRun) {
          lmOrphanUi.previewData = res;
          const cnt = int(res && res.candidate_count);
          toast(
            cnt > 0
              ? "预览完成：预计认领 " + cnt + " 条孤儿记忆（尚未写入数据库）"
              : "预览完成：当前没有需要认领的孤儿记忆",
            "ok"
          );
        } else {
          lmOrphanUi.previewData = null;
          const claimed = int(res && res.claimed);
          const batchId = compact(res && res.batch_id);
          if (claimed > 0) {
            toast("认领完成：已归属 " + claimed + " 条记忆（批次 " + batchId + "，已自动备份并可随时撤销）", "ok");
            invalidatePool();
          } else {
            toast("当前没有需要认领的孤儿记忆。", "ok");
          }
          const fresh = await fetchLmOrphanStatusSnapshot(signal);
          if (fresh && !fresh.aborted && node.isConnected) {
            lmOrphanSnapshot = fresh;
          }
          await refreshDbHealthInPlace({ showToast: false });
          await refreshBackupsInPlace({ showToast: false });
        }
      } catch (err) {
        if (isLmAbortError(err)) return;
        const msg = translateLmOrphanError(err, dryRun ? "影响预览失败，请重试。" : "一键认领未完成，请重试。");
        migrateOutput = { error: msg };
        syncMigrateOutputSlot();
        toast(msg, "error");
      } finally {
        lmOrphanUi.busy = false;
        lmOrphanUi.busyAction = "";
        if (node.isConnected) renderLmOrphanSlotInPlace();
      }
    };

    const runLmOrphanUndo = async (batchId) => {
      const cleanedId = compact(batchId);
      if (!cleanedId || lmOrphanUi.busy) return;
      const confirmed = await showInlineConfirmation(
        "确认撤销该认领批次",
        "将按批次 " + cleanedId + " 把本次认领的所有孤儿记忆完整还原回认领前的原始作用域与隐藏状态，并同步刷新本地检索索引。确定撤销？",
        "确认撤销"
      );
      if (!confirmed) return;
      const signal = createLmAbortController();
      lmOrphanUi.busy = true;
      lmOrphanUi.busyAction = "undo";
      renderLmOrphanSlotInPlace();
      try {
        const res = await apiPost(
          "/maintenance/livingmemory-orphans/undo",
          { batch_id: cleanedId },
          signal ? { signal } : undefined
        );
        if (!node.isConnected) return;
        lmOrphanUi.previewData = null;
        migrateOutput = res;
        syncMigrateOutputSlot();
        const reverted = int(res && res.reverted);
        toast("撤销完成：已将 " + reverted + " 条记忆精确还原为认领前状态", "ok");
        invalidatePool();
        const fresh = await fetchLmOrphanStatusSnapshot(signal);
        if (fresh && !fresh.aborted && node.isConnected) {
          lmOrphanSnapshot = fresh;
        }
        await refreshDbHealthInPlace({ showToast: false });
      } catch (err) {
        if (isLmAbortError(err)) return;
        const msg = translateLmOrphanError(err, "撤销认领批次失败，请重试。");
        migrateOutput = { error: msg };
        syncMigrateOutputSlot();
        toast(msg, "error");
      } finally {
        lmOrphanUi.busy = false;
        lmOrphanUi.busyAction = "";
        if (node.isConnected) renderLmOrphanSlotInPlace();
      }
    };

    const bindLmOrphanControls = () => {
      const refreshBtn = $("#lmOrphanRefreshBtn", node);
      if (refreshBtn) {
        refreshBtn.addEventListener("click", () => refreshLmOrphansInPlace({ showToast: true }));
      }
      const targetSel = $("#lmClaimTargetSelect", node);
      if (targetSel) {
        targetSel.addEventListener("change", () => {
          lmOrphanUi.selectedKey = compact(targetSel.value);
          lmOrphanUi.previewData = null;
          const manualBox = $("#lmClaimManualBox", node);
          if (manualBox) {
            manualBox.hidden = lmOrphanUi.selectedKey !== LM_ORPHAN_MANUAL_VALUE;
          }
          const previewBox = $("#lmClaimPreviewBox", node);
          if (previewBox && previewBox.parentNode) {
            previewBox.parentNode.removeChild(previewBox);
          }
        });
      }
      const previewBtn = $("#lmClaimPreviewBtn", node);
      if (previewBtn) {
        previewBtn.addEventListener("click", () => runLmOrphanClaim(true));
      }
      const applyBtn = $("#lmClaimApplyBtn", node);
      if (applyBtn) {
        applyBtn.addEventListener("click", () => runLmOrphanClaim(false));
      }
      $$("[data-lm-undo-batch]", node).forEach((btn) => {
        btn.addEventListener("click", () => runLmOrphanUndo(btn.dataset.lmUndoBatch || ""));
      });
    };

    const stopShadowPoll = () => {
      if (shadowPollTimer) {
        window.clearTimeout(shadowPollTimer);
        shadowPollTimer = 0;
      }
    };

    const scheduleShadowPollIfActive = (shadowRes) => {
      stopShadowPoll();
      const st = shadowRes && shadowRes.ok && shadowRes.data ? shadowRes.data : null;
      const statusCode = st ? compact(st.status) : "";
      if (statusCode === "running" || statusCode === "replaying") {
        shadowPollTimer = window.setTimeout(() => {
          shadowPollTimer = 0;
          if (node.isConnected === false || state.view !== "migrate") return;
          refreshShadowEmbedInPlace({ showToast: false, silent: true });
        }, 1200);
      }
    };

    const readShadowDraftInputs = () => {
      const slot = $("#shadowEmbeddingSlot", node) || node;
      const bsInput = $("#shadowBatchSize", slot);
      const bdInput = $("#shadowBatchDelayMs", slot);
      if (bsInput) shadowDraft.batchSize = bsInput.value;
      if (bdInput) shadowDraft.batchDelayMs = bdInput.value;
    };

    const controlShadowEmbed = async (action, label) => {
      readShadowDraftInputs();
      if (action === "cancel") {
        const confirmed = await showInlineConfirmation(
          "确认取消影子索引重建",
          "将停止本次影子构建并清理暂存的影子向量；原有活跃向量与模型指纹将保持 100% 完好不受任何影响。确定取消？",
          "确认取消"
        );
        if (!confirmed) return;
      }
      const payload = { action };
      if (action === "start" || action === "resume") {
        const parsedBatch = parseInt(shadowDraft.batchSize, 10);
        const parsedDelay = parseInt(shadowDraft.batchDelayMs, 10);
        if (Number.isFinite(parsedBatch) && parsedBatch > 0) payload.batch_size = parsedBatch;
        if (Number.isFinite(parsedDelay) && parsedDelay >= 0) payload.batch_delay_ms = parsedDelay;
      }
      await withBusy(label + "中…", async () => {
        try {
          const res = await apiPost("/maintenance/shadow-embedding", payload);
          const dataObj = (res && res.data) || res || {};
          migrateOutput = dataObj;
          toast(label + "成功", "ok");
          const nextRes = { ok: true, data: dataObj };
          const slot = $("#shadowEmbeddingSlot", node);
          if (slot && node.isConnected !== false && state.view === "migrate") {
            slot.innerHTML = renderShadowEmbeddingCard(nextRes, shadowDraft);
            bindShadowEmbedControls();
            scheduleShadowPollIfActive(nextRes);
          }
          if (dataObj.status === "completed") {
            invalidatePool();
            await refreshDbHealthInPlace({ showToast: false });
          }
        } catch (error) {
          migrateOutput = { error: error.message };
          toast(label + "失败：" + error.message, "error");
          await refreshShadowEmbedInPlace({ showToast: false, silent: true });
        }
        syncMigrateOutputSlot();
      });
    };

    const bindShadowEmbedControls = () => {
      const slot = $("#shadowEmbeddingSlot", node) || node;
      const bsInput = $("#shadowBatchSize", slot);
      const bdInput = $("#shadowBatchDelayMs", slot);
      if (bsInput) bsInput.addEventListener("input", () => { shadowDraft.batchSize = bsInput.value; });
      if (bdInput) bdInput.addEventListener("input", () => { shadowDraft.batchDelayMs = bdInput.value; });
      const refreshBtn = $("#shadowEmbedRefreshBtn", slot);
      if (refreshBtn) refreshBtn.addEventListener("click", () => refreshShadowEmbedInPlace({ showToast: true }));
      const startBtn = $("#shadowEmbedStartBtn", slot);
      if (startBtn) startBtn.addEventListener("click", () => controlShadowEmbed("start", "启动影子重建"));
      const resumeBtn = $("#shadowEmbedResumeBtn", slot);
      if (resumeBtn) resumeBtn.addEventListener("click", () => controlShadowEmbed("resume", "继续影子重建"));
      const pauseBtn = $("#shadowEmbedPauseBtn", slot);
      if (pauseBtn) pauseBtn.addEventListener("click", () => controlShadowEmbed("pause", "暂停影子重建"));
      const cancelBtn = $("#shadowEmbedCancelBtn", slot);
      if (cancelBtn) cancelBtn.addEventListener("click", () => controlShadowEmbed("cancel", "取消影子重建"));
    };

    const refreshShadowEmbedInPlace = async (opts) => {
      if (shadowRefreshBusy) return;
      shadowRefreshBusy = true;
      readShadowDraftInputs();
      const slot = $("#shadowEmbeddingSlot", node);
      const refreshBtn = $("#shadowEmbedRefreshBtn", slot || node);
      const prevBtnText = refreshBtn ? refreshBtn.textContent : "";
      const activeEl = typeof document !== "undefined" ? document.activeElement : null;
      const focusedId =
        activeEl && activeEl.id && slot && typeof slot.contains === "function" && slot.contains(activeEl)
          ? activeEl.id
          : "";
      if (refreshBtn && !(opts && opts.silent)) {
        refreshBtn.disabled = true;
        refreshBtn.textContent = "刷新中…";
      }
      try {
        const nextShadow = await fetchShadowEmbeddingSnapshot();
        if (node.isConnected === false || state.view !== "migrate") return;
        if (slot) {
          slot.innerHTML = renderShadowEmbeddingCard(nextShadow, shadowDraft);
          bindShadowEmbedControls();
          scheduleShadowPollIfActive(nextShadow);
          if (focusedId) {
            const nextFocused = $("#" + focusedId.replace(/[^a-zA-Z0-9_-]/g, "\\$&"), slot);
            if (nextFocused && !nextFocused.disabled && typeof nextFocused.focus === "function") {
              try { nextFocused.focus({ preventScroll: true }); } catch (err) { nextFocused.focus(); }
            }
          }
        }
        if (nextShadow.ok && nextShadow.data && nextShadow.data.status === "completed" && opts && opts.silent) {
          invalidatePool();
          refreshDbHealthInPlace({ showToast: false });
        }
        if (opts && opts.showToast) {
          toast(
            nextShadow.ok ? "影子索引状态已刷新" : ("状态刷新失败：" + (nextShadow.error || "未知错误")),
            nextShadow.ok ? "ok" : "error"
          );
        }
      } finally {
        shadowRefreshBusy = false;
        const currentBtn = $("#shadowEmbedRefreshBtn", slot || node);
        if (currentBtn && currentBtn === refreshBtn) {
          currentBtn.disabled = false;
          currentBtn.textContent = prevBtnText || "刷新状态";
        }
      }
    };

    const syncMigrateOutputSlot = () => {
      const outputSlot = $("#migrateOutputSlot", node);
      if (outputSlot) outputSlot.innerHTML = renderMigrateOutputContent(migrateOutput);
    };

    const renderBackupsSlot = (nextRes) => {
      const slot = $("#backupManagerSlot", node);
      if (!slot || node.isConnected === false || state.view !== "migrate") return;
      slot.innerHTML = renderBackupManagerCard(nextRes);
      bindBackupControls();
    };

    const renderMutationLedgerSlot = (nextRes) => {
      latestLedgerRes = nextRes;
      const slot = $("#mutationLedgerSlot", node);
      if (!slot || node.isConnected === false || state.view !== "migrate") return;
      slot.innerHTML = renderMutationLedgerCard(nextRes, ledgerFilter);
      bindMutationLedgerControls();
    };

    const refreshMutationLedgerInPlace = async (opts) => {
      if (ledgerBusy) return;
      ledgerBusy = true;
      const slot = $("#mutationLedgerSlot", node);
      const refreshBtn = $("#mutationLedgerRefreshBtn", slot || node);
      if (refreshBtn) {
        refreshBtn.disabled = true;
        refreshBtn.textContent = "刷新中…";
      }
      try {
        const nextRes = await fetchMutationLedgerSnapshot(50);
        renderMutationLedgerSlot(nextRes);
        if (opts && opts.showToast) {
          toast(
            nextRes.ok ? "记忆时光机时间轴已刷新" : ("时间轴刷新失败：" + (nextRes.error || "未知错误")),
            nextRes.ok ? "ok" : "error"
          );
        }
      } finally {
        ledgerBusy = false;
      }
    };

    const bindMutationLedgerControls = () => {
      const slot = $("#mutationLedgerSlot", node) || node;
      const refreshBtn = $("#mutationLedgerRefreshBtn", slot);
      if (refreshBtn) {
        refreshBtn.addEventListener("click", () => refreshMutationLedgerInPlace({ showToast: true }));
      }
      $$("[data-ledger-filter]", slot).forEach((chip) => {
        chip.addEventListener("click", () => {
          const nextFilter = compact(chip.dataset.ledgerFilter) || "all";
          if (nextFilter === ledgerFilter) return;
          ledgerFilter = nextFilter;
          renderMutationLedgerSlot(latestLedgerRes);
        });
      });
      $$("[data-ledger-rollback]", slot).forEach((btn) => {
        btn.addEventListener("click", async () => {
          const batchId = compact(btn.dataset.ledgerRollback);
          const summaryText = compact(btn.dataset.ledgerSummary) || "这条记忆变动";
          if (!batchId || ledgerBusy) return;
          const confirmed = await showInlineConfirmation(
            "放回记忆里",
            "确定把「" + summaryText + "」恢复到变动前的样子吗？原记忆会完整回到记忆库，本次新生成的派生条目也会安全收起。",
            "放回记忆里"
          );
          if (!confirmed) return;
          ledgerBusy = true;
          let shouldRefresh = false;
          try {
            await withBusy("正在将记忆安稳放回原地…", async () => {
              try {
                const res = await apiPost("/maintenance/mutation-ledger/rollback", { batch_id: batchId });
                const payload = (res && res.data) || res || {};
                migrateOutput = payload;
                invalidatePool();
                shouldRefresh = true;
                if (payload.already_rolled_back) {
                  toast(payload.message || "这条记忆变动之前已经放回过啦", "ok");
                } else {
                  const restored = Math.max(0, int(payload.restored_count));
                  toast(
                    payload.message || ("已将 " + restored + " 条记忆安稳放回原地"),
                    "ok"
                  );
                }
              } catch (error) {
                migrateOutput = { error: error.message };
                toast("放回记忆失败：" + error.message, "error");
              }
              syncMigrateOutputSlot();
            });
          } finally {
            ledgerBusy = false;
          }
          if (shouldRefresh) {
            await refreshMutationLedgerInPlace({ showToast: false });
          }
        });
      });
    };

    const refreshBackupsInPlace = async (opts) => {
      if (backupBusy) return;
      backupBusy = true;
      const slot = $("#backupManagerSlot", node);
      const refreshBtn = $("#backupRefreshBtn", slot || node);
      if (refreshBtn) {
        refreshBtn.disabled = true;
        refreshBtn.textContent = "刷新中…";
      }
      try {
        const nextRes = await fetchBackupsSnapshot();
        renderBackupsSlot(nextRes);
        if (opts && opts.showToast) {
          toast(
            nextRes.ok ? "备份列表已刷新" : ("备份列表刷新失败：" + (nextRes.error || "未知错误")),
            nextRes.ok ? "ok" : "error"
          );
        }
      } finally {
        backupBusy = false;
      }
    };

    const bindBackupControls = () => {
      const slot = $("#backupManagerSlot", node) || node;
      const refreshBtn = $("#backupRefreshBtn", slot);
      if (refreshBtn) {
        refreshBtn.addEventListener("click", () => refreshBackupsInPlace({ showToast: true }));
      }
      const createBtn = $("#backupCreateBtn", slot);
      if (createBtn) {
        createBtn.addEventListener("click", async () => {
          if (backupBusy) return;
          backupBusy = true;
          try {
            await withBusy("正在生成并校验数据库快照…", async () => {
              try {
                const res = await apiPost("/maintenance/backups", { action: "create", note: "面板手动快照" });
                const payload = (res && res.data) || res || {};
                migrateOutput = payload.created || payload;
                renderBackupsSlot({ ok: true, data: payload });
                toast("已创建并校验备份快照", "ok");
              } catch (error) {
                migrateOutput = { error: error.message };
                toast("立即备份失败：" + error.message, "error");
              }
              syncMigrateOutputSlot();
            });
          } finally {
            backupBusy = false;
          }
        });
      }
      const quotaInput = $("#backupMaxTotalMbInput", slot);
      const retentionInput = $("#backupRetentionDaysInput", slot);
      const dailyInput = $("#backupDailyEnabledInput", slot);
      const dirInput = $("#backupDirInput", slot);
      const dirResetBtn = $("#backupDirResetBtn", slot);
      const presetBtns = $$("[data-backup-quota-preset]", slot);
      const syncPresetChips = () => {
        const currentVal = quotaInput ? Math.round(Number(quotaInput.value)) : 0;
        presetBtns.forEach((chip) => {
          chip.classList.toggle("is-active", Math.round(Number(chip.dataset.backupQuotaPreset)) === currentVal);
        });
      };
      presetBtns.forEach((chip) => {
        chip.addEventListener("click", () => {
          const val = Math.round(Number(chip.dataset.backupQuotaPreset));
          if (!Number.isFinite(val) || !quotaInput) return;
          quotaInput.value = String(val);
          syncPresetChips();
          if (typeof quotaInput.focus === "function") {
            try { quotaInput.focus({ preventScroll: true }); } catch (err) { quotaInput.focus(); }
          }
        });
      });
      if (quotaInput) {
        quotaInput.addEventListener("input", syncPresetChips);
      }
      const saveBackupPolicy = async (opts) => {
        if (backupBusy) return;
        const nextDaily = dailyInput ? Boolean(dailyInput.checked) : true;
        const rawDays = retentionInput ? Number(retentionInput.value) : 7;
        const rawMb = quotaInput ? Number(quotaInput.value) : 512;
        if (!Number.isFinite(rawDays) || rawDays < BACKUP_RETENTION_MIN_DAYS || rawDays > BACKUP_RETENTION_MAX_DAYS) {
          toast("保留天数需在 " + BACKUP_RETENTION_MIN_DAYS + "–" + BACKUP_RETENTION_MAX_DAYS + " 天之间", "error");
          if (retentionInput && typeof retentionInput.focus === "function") retentionInput.focus();
          return;
        }
        if (!Number.isFinite(rawMb) || rawMb < BACKUP_QUOTA_MIN_MB || rawMb > BACKUP_QUOTA_MAX_MB) {
          toast("滚动备份空间配额需在 " + BACKUP_QUOTA_MIN_MB + "–" + BACKUP_QUOTA_MAX_MB + " MB（最大 50 GB）之间", "error");
          if (quotaInput && typeof quotaInput.focus === "function") quotaInput.focus();
          return;
        }
        const nextDays = Math.round(rawDays);
        const nextMb = Math.round(rawMb);
        const hasDirOverride = opts && Object.prototype.hasOwnProperty.call(opts, "backupDir");
        const nextBackupDir = hasDirOverride
          ? String(opts.backupDir || "").trim()
          : dirInput
            ? String(dirInput.value || "").trim()
            : "";
        const values = {
          daily_backup_enabled: nextDaily,
          backup_retention_days: nextDays,
          backup_max_total_mb: nextMb,
          backup_dir: nextBackupDir,
        };
        backupBusy = true;
        try {
          await withBusy(opts && opts.resetDir ? "正在恢复默认备份目录…" : "正在保存滚动备份策略…", async () => {
            try {
              const saved = await apiPost("/config/module/update", { module: "maintenance", values });
              if (state.configSchema && state.configSchema.values) {
                state.configSchema.values.maintenance =
                  saved && saved.values && typeof saved.values === "object"
                    ? saved.values
                    : Object.assign({}, state.configSchema.values.maintenance || {}, values);
              }
              invalidatePool();
              const nextRes = await fetchBackupsSnapshot();
              if (nextRes && nextRes.ok) {
                renderBackupsSlot(nextRes);
              }
              toast(
                opts && opts.resetDir
                  ? "已恢复默认备份目录（原自定义目录中的历史快照保留不变）"
                  : "已保存滚动备份策略（配额 " +
                      formatBackupMbLabel(nextMb) +
                      " · 保留 " +
                      nextDays +
                      " 天" +
                      (nextBackupDir ? " · 自定义目录" : "") +
                      "）",
                "ok"
              );
            } catch (error) {
              migrateOutput = { error: error.message };
              toast("保存备份策略失败：" + error.message, "error");
              if (dirInput && /目录|路径|盘符|符号链接/.test(String(error.message || "")) && typeof dirInput.focus === "function") {
                dirInput.focus();
              }
              syncMigrateOutputSlot();
            }
          });
        } finally {
          backupBusy = false;
        }
      };
      const policySaveBtn = $("#backupPolicySaveBtn", slot);
      if (policySaveBtn) {
        policySaveBtn.addEventListener("click", () => saveBackupPolicy());
      }
      if (dirResetBtn) {
        dirResetBtn.addEventListener("click", () => saveBackupPolicy({ backupDir: "", resetDir: true }));
      }
      $$("[data-backup-verify]", slot).forEach((btn) => {
        btn.addEventListener("click", async () => {
          const backupId = compact(btn.dataset.backupVerify);
          if (!backupId || backupBusy) return;
          backupBusy = true;
          try {
            await withBusy("正在校验备份完整性…", async () => {
              try {
                const res = await apiPost("/maintenance/backups", { action: "verify", backup_id: backupId });
                const payload = (res && res.data) || res || {};
                const verification = payload.verification || {};
                migrateOutput = verification;
                renderBackupsSlot({ ok: true, data: payload });
                toast(
                  verification.ok ? "快照完整性校验通过" : ("快照校验异常：" + (verification.integrity_detail || "已损坏")),
                  verification.ok ? "ok" : "error"
                );
              } catch (error) {
                migrateOutput = { error: error.message };
                toast("校验失败：" + error.message, "error");
              }
              syncMigrateOutputSlot();
            });
          } finally {
            backupBusy = false;
          }
        });
      });
      $$("[data-backup-delete]", slot).forEach((btn) => {
        btn.addEventListener("click", async () => {
          const backupId = compact(btn.dataset.backupDelete);
          if (!backupId || backupBusy) return;
          const confirmed = await showInlineConfirmation(
            "删除该备份快照",
            "将从 backups/ 目录永久移除快照文件「" + backupId + "」（不影响当前运行中的记忆数据库）。确定继续？",
            "确认删除"
          );
          if (!confirmed) return;
          backupBusy = true;
          try {
            await withBusy("正在删除备份快照…", async () => {
              try {
                const res = await apiPost("/maintenance/backups", { action: "delete", backup_id: backupId });
                const payload = (res && res.data) || res || {};
                migrateOutput = payload.deleted || payload;
                renderBackupsSlot({ ok: true, data: payload });
                toast("备份快照已删除", "ok");
              } catch (error) {
                migrateOutput = { error: error.message };
                toast("删除失败：" + error.message, "error");
              }
              syncMigrateOutputSlot();
            });
          } finally {
            backupBusy = false;
          }
        });
      });
    };

    const runDbShrink = async (fullVacuum) => {
      if (fullVacuum) {
        const confirmed = await showInlineConfirmation(
          "确认执行深度整理压缩（全量 VACUUM）",
          "将重写记忆主库并开启增量回收，以彻底归还空闲磁盘空间。仅整理向量存储、清理已归档/无主向量索引与超期内部回执，绝不删除任何记忆、聊天原文、人物关系或配置。执行期间记忆写入会短暂暂停数秒（不影响日常聊天放行），且系统会对主库与副库分别预检磁盘剩余空间 ≥ 2.2 倍库大小 + 64 MiB（无法读取磁盘余量时将自动安全阻断）。确定继续？",
          "开始深度压缩"
        );
        if (!confirmed) return;
      }
      const label = fullVacuum ? "深度整理压缩" : "一键常规无损瘦身";
      await withBusy(label + "中…", async () => {
        try {
          const res = await apiPost("/maintenance/db_optimize", { run_full_vacuum: Boolean(fullVacuum) });
          migrateDbShrinkReport = res;
          migrateOutput = res;
          const reclaimed = res && res.primary ? fmtBytes(res.primary.bytes_reclaimed || 0) : "0 B";
          toast(label + "完成（释放 " + reclaimed + "）", "ok");
          invalidatePool();
        } catch (error) {
          migrateOutput = { error: error.message };
          toast(label + "失败：" + error.message, "error");
        }
        syncMigrateOutputSlot();
        await refreshDbHealthInPlace({ showToast: false });
      });
    };

    const bindDbHealthControls = () => {
      const slot = $("#dbHealthSlot", node) || node;
      const refreshHealthBtn = $("#dbHealthRefreshBtn", slot);
      if (refreshHealthBtn) {
        refreshHealthBtn.addEventListener("click", () => refreshDbHealthInPlace({ showToast: true }));
      }
      const goPerfBtn = $("#dbGoPerfBtn", slot);
      if (goPerfBtn) {
        goPerfBtn.addEventListener("click", () => go("performance"));
      }
      const shrinkRegularBtn = $("#dbShrinkRegularBtn", slot);
      if (shrinkRegularBtn) shrinkRegularBtn.addEventListener("click", () => runDbShrink(false));
      const shrinkFullBtn = $("#dbShrinkFullBtn", slot);
      if (shrinkFullBtn) shrinkFullBtn.addEventListener("click", () => runDbShrink(true));
    };

    const refreshDbHealthInPlace = async (opts) => {
      if (dbHealthRefreshBusy) return;
      dbHealthRefreshBusy = true;
      const slot = $("#dbHealthSlot", node);
      const refreshBtn = $("#dbHealthRefreshBtn", slot || node);
      const prevBtnText = refreshBtn ? refreshBtn.textContent : "";
      const activeEl = typeof document !== "undefined" ? document.activeElement : null;
      const focusedId =
        activeEl && activeEl.id && slot && typeof slot.contains === "function" && slot.contains(activeEl)
          ? activeEl.id
          : "";
      if (refreshBtn) {
        refreshBtn.disabled = true;
        refreshBtn.textContent = "体检刷新中…";
      }
      try {
        const nextHealth = await fetchDbHealthSnapshot();
        if (node.isConnected === false || state.view !== "migrate") return;
        if (slot) {
          slot.innerHTML = renderDbHealthCard(nextHealth, migrateDbShrinkReport);
          bindDbHealthControls();
          if (focusedId) {
            const nextFocused = $("#" + focusedId.replace(/[^a-zA-Z0-9_-]/g, "\\$&"), slot);
            if (nextFocused && !nextFocused.disabled && typeof nextFocused.focus === "function") {
              try { nextFocused.focus({ preventScroll: true }); } catch (err) { nextFocused.focus(); }
            }
          }
        }
        if (opts && opts.showToast) {
          toast(
            nextHealth.ok ? "数据库体检已刷新" : ("体检刷新失败：" + (nextHealth.error || "未知错误")),
            nextHealth.ok ? "ok" : "error"
          );
        }
      } finally {
        dbHealthRefreshBusy = false;
        const currentBtn = $("#dbHealthRefreshBtn", slot || node);
        if (currentBtn && currentBtn === refreshBtn) {
          currentBtn.disabled = false;
          currentBtn.textContent = prevBtnText || "刷新体检";
        }
      }
    };

    const run = async (label, fn, runOpts) => {
      await withBusy(label + "…", async () => {
        try {
          migrateOutput = await fn();
          toast(label + "完成", "ok");
        } catch (error) {
          migrateOutput = { error: error.message };
          toast(label + "失败：" + error.message, "error");
        }
        syncMigrateOutputSlot();
        if (runOpts && runOpts.refreshPreset) {
          const presetRes = await apiTry(() => apiGet("/operations/preset"), null);
          const activePreset = compact(
            (presetRes && presetRes.preset && (presetRes.preset.preset || presetRes.preset.current)) ||
            (migrateOutput && !migrateOutput.error && runOpts.refreshPreset)
          );
          if (activePreset) {
            $$("[data-preset]", node).forEach((btn) => {
              btn.classList.toggle("is-primary", btn.dataset.preset === activePreset);
            });
            const badge = $(".tool-block .badge", node);
            if (badge) badge.textContent = "当前：" + (PRESET_LABELS[activePreset] || activePreset);
          }
        }
        if (/导入|迁移|修复|维护|清空|审计/.test(label)) {
          await refreshHealthClinicInPlace({ showToast: false });
          await refreshDbHealthInPlace({ showToast: false });
          await refreshBackupsInPlace({ showToast: false });
          await refreshMutationLedgerInPlace({ showToast: false });
          await refreshShadowEmbedInPlace({ showToast: false, silent: true });
          await refreshLmOrphansInPlace({ showToast: false, silent: true });
        }
      });
    };

    const renderHealthClinicSlot = (scanRes, lastRepair) => {
      const slot = $("#healthClinicSlot", node);
      if (!slot) return;
      slot.innerHTML = renderHealthClinicCard(scanRes, lastRepair);
      bindHealthClinicControls();
    };

    const refreshHealthClinicInPlace = async (opts) => {
      if (healthClinicBusy) return;
      healthClinicBusy = true;
      const slot = $("#healthClinicSlot", node);
      const refreshBtn = $("#healthClinicRefreshBtn", slot || node);
      const prevBtnText = refreshBtn ? refreshBtn.textContent : "";
      if (refreshBtn) {
        refreshBtn.disabled = true;
        refreshBtn.textContent = "诊断中…";
      }
      try {
        const nextScan = await fetchHealthClinicScan();
        if (node.isConnected === false || state.view !== "migrate") return;
        renderHealthClinicSlot(nextScan, migrateHealthClinicRepair);
        if (opts && opts.showToast) {
          toast(
            nextScan.ok ? "记忆健康诊所已完成复检" : ("健康诊断失败：" + (nextScan.error || "未知错误")),
            nextScan.ok ? "ok" : "error"
          );
        }
      } finally {
        healthClinicBusy = false;
        const currentBtn = $("#healthClinicRefreshBtn", slot || node);
        if (currentBtn && currentBtn === refreshBtn) {
          currentBtn.disabled = false;
          currentBtn.textContent = prevBtnText || "重新诊断";
        }
      }
    };

    const runHealthClinicRepair = async (probeId) => {
      const id = compact(probeId);
      if (!id || healthClinicBusy) return;
      healthClinicBusy = true;
      try {
        await withBusy("正在自动冷备并一键修复…", async () => {
          try {
            const res = await repairHealthClinicProbe(id);
            const payload = (res && (res.result || res.data)) || res || {};
            migrateHealthClinicRepair = payload;
            migrateOutput = payload;
            if (payload.scan) {
              if (node.isConnected !== false && state.view === "migrate") {
                renderHealthClinicSlot({ ok: true, scan: payload.scan }, migrateHealthClinicRepair);
              }
            } else {
              healthClinicBusy = false;
              await refreshHealthClinicInPlace({ showToast: false });
              healthClinicBusy = true;
            }
            toast(
              payload.already_healthy
                ? "该项已处于健康状态，无需重复修复"
                : (compact(payload.summary_zh) || "已完成自动备份与一键自愈"),
              "ok"
            );
            invalidatePool();
            await refreshBackupsInPlace({ showToast: false });
            await refreshDbHealthInPlace({ showToast: false });
            await refreshShadowEmbedInPlace({ showToast: false, silent: true });
          } catch (error) {
            migrateOutput = { error: error.message };
            toast("自愈未执行：" + error.message, "error");
          }
          syncMigrateOutputSlot();
        });
      } finally {
        healthClinicBusy = false;
      }
    };

    const runHealthClinicPreview = async (probeId) => {
      const id = compact(probeId);
      if (!id || healthClinicBusy) return;
      healthClinicBusy = true;
      let previewData = null;
      try {
        await withBusy("正在干跑评估影响范围…", async () => {
          try {
            const res = await previewHealthClinicProbe(id);
            previewData = (res && (res.preview || res.data)) || res || null;
            migrateOutput = previewData;
          } catch (error) {
            migrateOutput = { error: error.message };
            toast("影响预览失败：" + error.message, "error");
          }
          syncMigrateOutputSlot();
        });
      } finally {
        healthClinicBusy = false;
      }
      if (!previewData || node.isConnected === false || state.view !== "migrate") return;
      const choice = await showHealthClinicPreviewModal(previewData);
      if (choice === "repair" && node.isConnected !== false && state.view === "migrate") {
        await runHealthClinicRepair(id);
      }
    };

    const bindHealthClinicControls = () => {
      const slot = $("#healthClinicSlot", node) || node;
      const refreshBtn = $("#healthClinicRefreshBtn", slot);
      if (refreshBtn) {
        refreshBtn.addEventListener("click", () => refreshHealthClinicInPlace({ showToast: true }));
      }
      $$("[data-clinic-preview]", slot).forEach((btn) => {
        btn.addEventListener("click", () => runHealthClinicPreview(btn.dataset.clinicPreview));
      });
      $$("[data-clinic-repair]", slot).forEach((btn) => {
        btn.addEventListener("click", () => runHealthClinicRepair(btn.dataset.clinicRepair));
      });
    };

    bindHealthClinicControls();
    bindDbHealthControls();
    bindBackupControls();
    bindMutationLedgerControls();
    bindShadowEmbedControls();
    bindLmOrphanControls();
    scheduleShadowPollIfActive(data && data.shadowEmbed);

    if (data && data.healthClinic && data.healthClinic.loading) {
      healthClinicBusy = true;
      abortHealthClinicRequests();
      healthClinicController = typeof AbortController === "function" ? new AbortController() : null;
      const clinicSignal = healthClinicController ? healthClinicController.signal : undefined;
      fetchHealthClinicScan(clinicSignal ? { signal: clinicSignal } : undefined)
        .then((nextScan) => {
          if ((clinicSignal && clinicSignal.aborted) || node.isConnected === false || state.view !== "migrate") return;
          renderHealthClinicSlot(nextScan, migrateHealthClinicRepair);
        })
        .catch(() => {
          if ((clinicSignal && clinicSignal.aborted) || node.isConnected === false || state.view !== "migrate") return;
          renderHealthClinicSlot({ ok: false, error: "暂无法读取记忆健康诊所诊断结果" }, migrateHealthClinicRepair);
        })
        .finally(() => {
          healthClinicBusy = false;
        });
    }

    if (state.pendingViewFocus && state.pendingViewFocus.viewId === "migrate") {
      const targetId = state.pendingViewFocus.target;
      state.pendingViewFocus = null;
      const targetEl = targetId ? $("#" + targetId, node) : null;
      if (targetEl) {
        const scrollTarget =
          typeof targetEl.closest === "function"
            ? targetEl.closest(".health-clinic-wrap, .backup-panel-wrap, .db-health-wrap, .ledger-card-wrap, .shadow-embed-wrap, .lm-orphan-wrap, .tool-block") || targetEl
            : targetEl;
        const highlightEl =
          typeof targetEl.closest === "function"
            ? targetEl.closest(".health-clinic-wrap, .backup-policy-bar, .backup-panel-wrap, .db-health-wrap, .ledger-card-wrap, .shadow-embed-wrap, .lm-orphan-wrap, .tool-block") || targetEl
            : targetEl;
        const isBackupTarget =
          typeof targetEl.closest === "function" && Boolean(targetEl.closest(".backup-panel-wrap"));
        const focusTargetControl = () => {
          if (typeof targetEl.focus === "function") {
            const isFormControl = /^(INPUT|SELECT|TEXTAREA|BUTTON|A)$/i.test(String(targetEl.tagName || ""));
            if (!isFormControl && typeof targetEl.hasAttribute === "function" && !targetEl.hasAttribute("tabindex")) {
              targetEl.setAttribute("tabindex", "-1");
            }
            try { targetEl.focus({ preventScroll: true }); } catch (err) {
              try { targetEl.focus(); } catch (_err) { /* 忽略 */ }
            }
            if (isFormControl && typeof targetEl.select === "function") {
              try { targetEl.select(); } catch (err) { /* 忽略 */ }
            }
          }
        };
        if (typeof scrollSearchTargetSettled === "function") {
          scrollSearchTargetSettled(scrollTarget, {
            block: isBackupTarget ? "start" : "center",
            highlightEl,
            onSettled: focusTargetControl,
          });
        } else {
          const raf2 = (fn) => {
            if (typeof requestAnimationFrame === "function") requestAnimationFrame(() => requestAnimationFrame(fn));
            else fn();
          };
          raf2(() => {
            try {
              scrollTarget.scrollIntoView({
                behavior: prefersReducedMotion() ? "auto" : "smooth",
                block: isBackupTarget ? "start" : "center",
              });
            } catch (err) { /* 忽略 */ }
            highlightEl.classList.remove("is-search-hit");
            void highlightEl.offsetWidth;
            highlightEl.classList.add("is-search-hit");
            window.setTimeout(() => highlightEl.classList.remove("is-search-hit"), 2200);
            focusTargetControl();
          });
        }
      }
    }

    $$("[data-preset]", node).forEach((button) => {
      button.addEventListener("click", () => run("应用预设", () => apiPost("/operations/preset", { preset: button.dataset.preset }), { refreshPreset: button.dataset.preset }));
    });

    $$("[data-copy-path]", node).forEach((button) => {
      button.addEventListener("click", async () => {
        const copied = await copyTextValue(button.dataset.copyPath || "");
        toast(copied ? "已复制允许目录路径" : "复制失败，请手动选中路径复制", copied ? "ok" : "error");
      });
    });

    const bind = (id, fn, label) => {
      const button = $(id, node);
      if (button) button.addEventListener("click", () => run(label, fn));
    };

    bind("#diagnosticsBtn", () => apiGet("/operations/diagnostics"), "生成诊断");
    bind("#portableExportBtn", () => apiPost("/data/export", {}), "导出数据");
    bind("#portablePreviewBtn", () => {
      const path = $("#portablePath", node).value.trim();
      if (!path) throw new Error("请先填写 JSONL 路径");
      return apiGet("/data/import/preview?path=" + encodeURIComponent(path));
    }, "预览导入");
    const portableImportBtn = $("#portableImportBtn", node);
    if (portableImportBtn) {
      portableImportBtn.addEventListener("click", async () => {
        const path = $("#portablePath", node).value.trim();
        if (!path) {
          toast("请先填写 JSONL 路径", "error");
          return;
        }
        const confirmed = await showInlineConfirmation(
          "导入可移植数据",
          "将把指定 JSONL 文件中的记忆、身份与时间线写入当前记忆库。建议先点击「预览」核对，确定继续导入？",
          "确认导入",
          false
        );
        if (!confirmed) return;
        await run("导入数据", () => apiPost("/data/import/run", { path }));
      });
    }
    bind("#lmPreviewBtn", () => {
      const input = $("#lmPath", node);
      const path = input ? input.value.trim() : "";
      return apiGet("/import/livingmemory/preview?path=" + encodeURIComponent(path));
    }, "预览迁移");
    const lmRunBtn = $("#lmRunBtn", node);
    if (lmRunBtn) {
      lmRunBtn.addEventListener("click", async () => {
        const payload = { path: $("#lmPath", node).value.trim() };
        const bindingTarget = resolveLmImportBindingTarget();
        if (bindingTarget) payload.binding_target = bindingTarget;
        const confirmed = await showInlineConfirmation(
          "执行 LivingMemory 迁移",
          "将把 LivingMemory 数据迁移写入当前记忆库。建议先点击「预览」核对，确定立即执行迁移？",
          "确认迁移",
          false
        );
        if (!confirmed) return;
        await run("执行迁移", () => apiPost("/import/livingmemory/run", payload));
      });
    }
    bind("#lmRepairBtn", () => apiPost("/maintenance/repair_livingmemory_content", { path: $("#lmRepairPath", node).value.trim() }), "修复内容");
    bind("#maintenanceBtn", () => apiPost("/maintenance", {}), "运行维护");
    bind("#releaseRetryBtn", () => {
      const batchId = $("#releaseBatchId", node).value.trim();
      if (!batchId) throw new Error("请先填写批次 ID");
      return apiPost("/maintenance/release_summary_batch", { batch_id: batchId, mode: "retry" });
    }, "释放批次事件");
    const releaseDiscardBtn = $("#releaseDiscardBtn", node);
    if (releaseDiscardBtn) {
      releaseDiscardBtn.addEventListener("click", async () => {
        const batchId = $("#releaseBatchId", node).value.trim();
        if (!batchId) {
          toast("请先填写批次 ID", "error");
          return;
        }
        const confirmed = await showInlineConfirmation(
          "放弃该批次的事件",
          "这些原始消息将被永久删除，不会进入长期记忆，且无法通过重新排队恢复。确定继续？",
          "放弃"
        );
        if (!confirmed) return;
        await run("放弃批次事件", () => apiPost("/maintenance/release_summary_batch", { batch_id: batchId, mode: "discard" }));
      });
    }
    bind("#auditPreviewBtn", () => apiPost("/maintenance/audit/preview", { limit: int($("#auditLimit", node).value) }), "生成审计预览");
    bind("#auditStatusBtn", () => apiGet("/maintenance/audit/status?batch_id=" + encodeURIComponent($("#auditBatch", node).value.trim())), "读取审计状态");
    const auditApplyBtn = $("#auditApplyBtn", node);
    if (auditApplyBtn) {
      auditApplyBtn.addEventListener("click", async () => {
        const batchId = $("#auditBatch", node).value.trim();
        if (!batchId) {
          toast("请先填写审计批次 ID", "error");
          return;
        }
        const confirmed = await showInlineConfirmation(
          "应用记忆审计变更",
          "将把审计批次「" + batchId + "」的变更正式写入记忆库。确定继续应用？",
          "确认应用",
          true
        );
        if (!confirmed) return;
        await run("应用审计", () => apiPost("/maintenance/audit/apply", { batch_id: batchId, confirm: "应用" }));
      });
    }
    const auditRollbackBtn = $("#auditRollbackBtn", node);
    if (auditRollbackBtn) {
      auditRollbackBtn.addEventListener("click", async () => {
        const batchId = $("#auditBatch", node).value.trim();
        if (!batchId) {
          toast("请先填写审计批次 ID", "error");
          return;
        }
        const confirmed = await showInlineConfirmation(
          "回滚记忆审计变更",
          "将把审计批次「" + batchId + "」已应用的变更回滚至应用前状态。确定继续回滚？",
          "确认回滚",
          true
        );
        if (!confirmed) return;
        await run("回滚审计", () => apiPost("/maintenance/audit/rollback", { batch_id: batchId, confirm: "回滚" }));
      });
    }
    const runProactiveIdentityRepair = async (action) => {
      if (action === "revert") {
        const confirmed = await showInlineConfirmation(
          "确认回滚主动消息身份修复",
          "将把此前无损修复过的记忆、知识节点与时间线记录逐字节恢复到修复前状态，并标记为已手动回滚（下次启动不会再次自动修复）。确定继续？",
          "确认回滚"
        );
        if (!confirmed) return;
      } else if (action === "apply") {
        const confirmed = await showInlineConfirmation(
          "确认执行主动消息身份无损修复",
          "将批量修复历史主动消息的异常身份字段（保留逐字节回滚记录，可随时一键回滚）。确定继续执行？",
          "确认修复",
          false
        );
        if (!confirmed) return;
      }
      const label =
        action === "preview"
          ? "预览主动消息身份修复"
          : action === "revert"
            ? "回滚主动消息身份修复"
            : "执行主动消息身份无损修复";
      await withBusy(label + "…", async () => {
        try {
          const res = await apiPost("/maintenance/repair-proactive-identity", { action });
          migrateOutput = res;
          if (action === "preview") {
            const affected = Number((res && res.affected_total) || 0);
            toast("预览完成：发现 " + affected + " 条可修复记录", "ok");
          } else if (action === "revert") {
            const reverted = Number((res && res.reverted_total) || 0);
            toast("回滚完成：已恢复 " + reverted + " 条记录", "ok");
            invalidatePool();
          } else {
            const repaired = Number((res && res.repaired_total) || 0);
            toast("无损修复完成：已处理 " + repaired + " 条记录", "ok");
            invalidatePool();
          }
        } catch (error) {
          migrateOutput = { error: error.message };
          toast(label + "失败：" + error.message, "error");
        }
        syncMigrateOutputSlot();
        if (action !== "preview") {
          await refreshDbHealthInPlace({ showToast: false });
          await refreshMutationLedgerInPlace({ showToast: false });
        }
      });
    };
    const proactivePreviewBtn = $("#proactiveRepairPreviewBtn", node);
    if (proactivePreviewBtn) {
      proactivePreviewBtn.addEventListener("click", () => runProactiveIdentityRepair("preview"));
    }
    const proactiveApplyBtn = $("#proactiveRepairApplyBtn", node);
    if (proactiveApplyBtn) {
      proactiveApplyBtn.addEventListener("click", () => runProactiveIdentityRepair("apply"));
    }
    const proactiveRevertBtn = $("#proactiveRepairRevertBtn", node);
    if (proactiveRevertBtn) {
      proactiveRevertBtn.addEventListener("click", () => runProactiveIdentityRepair("revert"));
    }
    const clearAllBtn = $("#clearAllBtn", node);
    if (clearAllBtn) {
      clearAllBtn.addEventListener("click", async () => {
        const confirmed = await showInlineConfirmation("清空全部记忆", "将清空全部记忆数据（会先备份数据库）。确定继续？", "清空");
        if (!confirmed) return;
        await run("清空记忆", () => apiPost("/maintenance/clear_all", { confirm: "清空" }));
      });
    }

    return () => {
      stopShadowPoll();
      abortLmOrphanRequests();
      abortHealthClinicRequests();
    };
  },
});

/* ============================================================
   视图：待修复批次
   ============================================================ */
const QUARANTINE_PAGE_SIZE = 50;

const BATCH_TAB_META = {
  quarantined: {
    title: "待修复批次",
    eyebrow: "Quarantine · Review",
    hint: "被隔离的总结批次：原文事件已冻结，需人工复核后重新排队或放弃",
  },
  pending: {
    title: "排队处理",
    eyebrow: "Queue · Pending",
    hint: "排队等待整理的批次，只读；具体等待原因见整理进度，总结失败的会进入「待修复」",
  },
  processed: {
    title: "已处理批次",
    eyebrow: "Processed · History",
    hint: "已经总结完的批次：产出记忆或确认没有新增，只读",
  },
};

function renderBatchRowHtml(item, fixedTab, isRepair) {
  return (
    '<div class="row">' +
    '<div class="row-main">' +
    '<div class="row-title">' + esc(compact(item.session_id)) + "</div>" +
    '<div class="row-sub">' + esc(compact(item.last_error) || "（无错误摘要）") + "</div>" +
    '<div class="row-sub" style="font-family:var(--font-mono)">' + esc(item.id) + "</div>" +
    '<div class="row-meta">' +
    badge("事件 " + fmtInt(item.event_count), "group") +
    badge(compact(item.scope), "fact") +
    (fixedTab === "processed"
      ? badge(item.state === "no_memory" ? "无新增记忆" : "已总结", item.state === "no_memory" ? "gold" : "accent")
      : "") +
    badge(String(item.updated_at || "").slice(0, 16), "private") +
    "</div></div>" +
    (isRepair
      ? '<div class="tool-actions" style="margin-top:0">' +
        '<button class="btn is-sm" type="button" data-q-action="retry" data-q-batch="' + esc(item.id) + '">重新排队</button>' +
        '<button class="btn is-sm is-danger" type="button" data-q-action="discard" data-q-batch="' + esc(item.id) + '">放弃</button>' +
        "</div>"
      : "") + "</div>"
  );
}

const batchesView = (fixedTab, viewId) => {
  const meta = BATCH_TAB_META[fixedTab];
  const isRepair = fixedTab === "quarantined";
  return {
    title: meta.title,
    navLabel: meta.title,
    eyebrow: meta.eyebrow,
    hint: meta.hint,
    async load(_opts, reqCtx) {
      const reqOpts = reqCtx && reqCtx.signal ? { signal: reqCtx.signal } : undefined;
      const [batches, recovery] = await Promise.all([
        apiTry(
          () => apiGet("/maintenance/summary_batches?state=" + fixedTab + "&limit=" + QUARANTINE_PAGE_SIZE + "&offset=0", reqOpts),
          { total: 0, legacy_failures: 0, batches: [] }
        ),
        fixedTab === "pending" ? apiTry(() => apiGet("/maintenance/summary_status", reqOpts), null) : null,
      ]);
      return { ...batches, recovery: recovery && recovery.status };
    },
    render(data) {
      const total = int(data.total);
      const legacy = int(data.legacy_failures);
      const batches = Array.isArray(data.batches) ? data.batches : [];

      const tone = isRepair ? "gold" : fixedTab === "pending" ? "accent" : "private";
      const summary =
        '<div class="pill-row" style="gap:8px;margin-bottom:12px;align-items:center">' +
        '<span id="batchTotalBadge">' + badge(meta.title + " " + fmtInt(total), tone) + "</span>" +
        (isRepair ? badge("旧版失败记录 " + fmtInt(legacy), "fact") : "") +
        (batches.length ? '<span class="kpi-foot" id="batchLoadedCount" style="margin-left:auto">已加载 ' + fmtInt(batches.length) + " / " + fmtInt(total) + " 批</span>" : "") +
        "</div>";

      const bulk = isRepair
        ? '<div class="tool-actions" style="margin-bottom:12px">' +
          '<button class="btn is-sm" type="button" id="qRetryAllBtn">全部重新排队</button>' +
          '<button class="btn is-sm is-danger" type="button" id="qDiscardAllBtn">全部放弃</button>' +
          '<button class="btn is-sm" type="button" id="qRefreshBtn">刷新</button>' +
          '<button class="btn is-sm" type="button" data-goto="queue">看排队处理</button>' +
          '<button class="btn is-sm" type="button" data-goto="processed">看已处理</button>' +
          "</div>"
        : '<div class="tool-actions" style="margin-bottom:12px">' +
          '<span class="kpi-foot" style="align-self:center">' +
          (fixedTab === "pending"
            ? "请结合整理进度查看等待原因；身份缺失或冲突的批次不会自动调用模型。"
            : "这些批次已经处理完，仅供查阅；失败的会进「待修复」。") +
          "</span>" +
          '<button class="btn is-sm" type="button" id="qRefreshBtn">刷新</button>' +
          '<button class="btn is-sm" type="button" data-goto="quarantine">去待修复</button>' +
          (fixedTab === "pending"
            ? '<button class="btn is-sm" type="button" data-goto="processed">看已处理</button>'
            : '<button class="btn is-sm" type="button" data-goto="queue">看排队处理</button>') +
          "</div>";

      const rows = batches.length
        ? '<div class="row-list" id="batchRowsList">' +
          batches.map((item) => renderBatchRowHtml(item, fixedTab, isRepair)).join("") +
          "</div>" +
          '<div id="batchAutoScroll"></div>'
        : isRepair
          ? emptyState("没有待修复批次", "被隔离的总结批次会出现在这里，可逐条或整批重新排队 / 放弃。")
          : fixedTab === "pending"
            ? emptyState("没有排队中的批次", "未分批原文另见整理进度，不能据此判断所有原文已处理。")
            : emptyState("没有已处理批次", "总结完成的批次会出现在这里。");

      return (
        '<div class="grid">' +
        (fixedTab === "pending" ? summaryRecoveryCard(data.recovery) : "") +
        card(
          meta.title,
          isRepair
            ? "隔离批次持有其原文事件，释放后事件才会重新进入总结流程"
            : fixedTab === "pending"
              ? "排队等待整理的批次，只读；具体等待原因见上方整理进度，总结失败的会进入「待修复」"
              : "已完成的总结批次，仅供查阅",
          summary + bulk + rows
        ) +
        "</div>"
      );
    },
    mount(node, data) {
      const initial = data || {};
      const initialBatches = Array.isArray(initial.batches) ? initial.batches : [];
      const seenBatchIds = new Set();
      let loadedCount = 0;
      for (const item of initialBatches) {
        const id = compact(item && item.id);
        if (id) seenBatchIds.add(id);
        loadedCount += 1;
      }
      let total = Math.max(loadedCount, int(initial.total));
      let nextOffset = initialBatches.length;
      let hasMore = nextOffset < total && initialBatches.length > 0;
      let loadingMore = false;
      let loadError = "";
      let disposed = false;

      const listEl = $("#batchRowsList", node);
      const countEl = $("#batchLoadedCount", node);
      const totalBadgeEl = $("#batchTotalBadge", node);
      const asHost = $("#batchAutoScroll", node);
      const tone = isRepair ? "gold" : fixedTab === "pending" ? "accent" : "private";

      const syncCounters = () => {
        if (totalBadgeEl) totalBadgeEl.innerHTML = badge(meta.title + " " + fmtInt(total), tone);
        if (countEl) countEl.textContent = "已加载 " + fmtInt(loadedCount) + " / " + fmtInt(total) + " 批";
      };

      const run = async (label, fn, minMs) => {
        await withBusy(label + "…", async () => {
          try {
            const result = await fn();
            const payload = result && typeof result === "object"
              ? (result.data && typeof result.data === "object" ? result.data : result)
              : {};
            const released = payload.released;
            toast(label + (released !== undefined ? "：" + released + " 条" : "完成"), "ok");
          } catch (error) {
            toast(label + "失败：" + error.message, "error");
          }
          go(viewId);
        }, minMs === undefined ? 3000 : minMs);
      };
      const bulkRelease = async (mode, label) => {
        const info = await apiTry(() => apiGet("/maintenance/summary_batches?state=quarantined&limit=1&offset=0"), { total: 0 });
        const totalToRelease = int(info.total);
        let done = 0;
        let guard = 0;
        while (guard < 500) {
          guard += 1;
          setBusyText(label + " " + done + " / " + totalToRelease);
          const result = await apiPost("/maintenance/release_summary_batches", { all: true, mode, limit: 10 });
          const payload = result && typeof result === "object"
            ? (result.data && typeof result.data === "object" ? result.data : result)
            : {};
          const released = int(payload.released);
          if (released <= 0) break;
          done += released;
        }
        setBusyText(label + " " + done + " / " + totalToRelease + " · 完成");
        return { data: { released: done, total: totalToRelease } };
      };
      const bind = (id, fn, label, minMs) => {
        const button = $(id, node);
        if (button) button.addEventListener("click", () => run(label, fn, minMs));
      };
      bind("#qRefreshBtn", () => Promise.resolve({}), "刷新");
      if (fixedTab === "pending") bindSummaryRecoveryCard(node, () => go(viewId));
      if (isRepair) {
        const qRetryAllBtn = $("#qRetryAllBtn", node);
        if (qRetryAllBtn) {
          qRetryAllBtn.addEventListener("click", async () => {
            const confirmed = await showInlineConfirmation("全部重新排队", "把全部待修复批次的事件交还，交给后续会话重新总结。确定继续？", "重新排队", false);
            if (!confirmed) return;
            await run("全部重新排队", () => bulkRelease("retry", "已重新排队"), 800);
          });
        }
        const qDiscardAllBtn = $("#qDiscardAllBtn", node);
        if (qDiscardAllBtn) {
          qDiscardAllBtn.addEventListener("click", async () => {
            const confirmed = await showInlineConfirmation("全部放弃", "全部待修复批次的原始消息将被永久删除，不会进入长期记忆，且无法通过重新排队恢复。确定继续？", "全部放弃");
            if (!confirmed) return;
            await run("全部放弃", () => bulkRelease("discard", "已放弃"), 800);
          });
        }
      }
      if (listEl && isRepair) {
        listEl.addEventListener("click", async (event) => {
          const button = event && event.target && typeof event.target.closest === "function"
            ? event.target.closest("[data-q-action]")
            : null;
          if (!button) return;
          const batchId = button.dataset.qBatch;
          if (button.dataset.qAction === "discard") {
            const confirmed = await showInlineConfirmation("放弃该批次", "该批次的原始消息将被永久删除，不会进入长期记忆，且无法通过重新排队恢复。确定继续？", "放弃");
            if (!confirmed) return;
            await run("放弃批次", () => apiPost("/maintenance/release_summary_batches", { batch_ids: [batchId], mode: "discard" }));
          } else {
            await run("重新排队", () => apiPost("/maintenance/release_summary_batches", { batch_ids: [batchId], mode: "retry" }));
          }
        });
      }

      const loadNextPage = async () => {
        if (disposed || loadingMore || !hasMore) return;
        const reqOffset = nextOffset;
        loadingMore = true;
        loadError = "";
        try {
          const result = await apiGet(
            "/maintenance/summary_batches?state=" + fixedTab + "&limit=" + QUARANTINE_PAGE_SIZE + "&offset=" + reqOffset
          );
          if (disposed) return;
          const rawList = Array.isArray(result.batches) ? result.batches : [];
          const fresh = [];
          for (const item of rawList) {
            const id = compact(item && item.id);
            if (id && seenBatchIds.has(id)) continue;
            if (id) seenBatchIds.add(id);
            fresh.push(item);
          }
          if (fresh.length && listEl) {
            const html = fresh.map((item) => renderBatchRowHtml(item, fixedTab, isRepair)).join("");
            if (typeof listEl.insertAdjacentHTML === "function") {
              listEl.insertAdjacentHTML("beforeend", html);
            } else {
              listEl.innerHTML += html;
            }
            loadedCount += fresh.length;
          }
          if (result.total != null && Number.isFinite(Number(result.total))) {
            total = Math.max(loadedCount, int(result.total));
          }
          nextOffset = reqOffset + rawList.length;
          hasMore = nextOffset < total && rawList.length > 0;
          syncCounters();
        } catch (err) {
          if (disposed) return;
          loadError = err && err.message ? err.message : String(err || "请求失败");
          toast("加载更多批次失败：" + loadError, "error");
          throw err;
        } finally {
          loadingMore = false;
        }
      };

      let autoCtrl = null;
      if (asHost && typeof window !== "undefined" && window.MemoryAutoScroll && typeof window.MemoryAutoScroll.mount === "function") {
        autoCtrl = window.MemoryAutoScroll.mount({
          host: asHost,
          scrollRoot: () => $("#content"),
          itemLabel: "批",
          getCursor: () => nextOffset,
          hasMore: () => hasMore,
          isLoading: () => loadingMore,
          hasError: () => Boolean(loadError),
          getErrorMessage: () => loadError,
          getCount: () => loadedCount,
          getTotal: () => total,
          onLoadMore: loadNextPage,
        });
      }

      registerViewCleanup(() => {
        disposed = true;
        if (autoCtrl && typeof autoCtrl.destroy === "function") autoCtrl.destroy();
      });
    },
  };
};

defineView("quarantine", batchesView("quarantined", "quarantine"));
defineView("queue", batchesView("pending", "queue"));
defineView("processed", batchesView("processed", "processed"));

/* ============================================================
   视图：模块配置
   ============================================================ */
function clearAtlasClientCaches() {
  try {
    if (window.MemoryAtlasView && typeof window.MemoryAtlasView.clearAllAtlasClientCaches === "function") {
      window.MemoryAtlasView.clearAllAtlasClientCaches();
      return;
    }
    const idb = (typeof window !== "undefined" && window && window.indexedDB) || (typeof indexedDB !== "undefined" ? indexedDB : null);
    if (!idb || typeof idb.open !== "function") return;
    const req = idb.open("mc_atlas_snapshot_v1");
    req.onsuccess = () => {
      try {
        const db = req.result;
        if (!db) return;
        if (db.objectStoreNames && db.objectStoreNames.contains("snapshots")) {
          const tx = db.transaction("snapshots", "readwrite");
          tx.objectStore("snapshots").clear();
          tx.oncomplete = () => { try { db.close(); } catch (_) {} };
          tx.onerror = () => { try { db.close(); } catch (_) {} };
        } else {
          db.close();
        }
      } catch (_) { /* 忽略 */ }
    };
  } catch (_) { /* 忽略 */ }
}

// 与 search-engine.js 共用单一真相源 PANEL_MODULE_LABELS（people.html 与 legacy.html 零分叉）
const MODULE_LABELS =
  (typeof window !== "undefined" &&
    window &&
    window.MemorySearchEngine &&
    window.MemorySearchEngine.PANEL_MODULE_LABELS) ||
  {};

function moduleLabel(id, moduleSchema) {
  const engine = typeof window !== "undefined" && window ? window.MemorySearchEngine : null;
  if (engine && typeof engine.resolvePanelModuleLabel === "function") {
    return engine.resolvePanelModuleLabel(id, moduleSchema, MODULE_LABELS);
  }
  if (MODULE_LABELS[id]) return MODULE_LABELS[id];
  const desc = compact(moduleSchema && moduleSchema.description);
  return desc || compact(id);
}

function moduleSubtitle(id, moduleSchema) {
  const title = moduleLabel(id, moduleSchema);
  const hint = compact(moduleSchema && moduleSchema.hint);
  if (hint) return hint;
  const desc = compact(moduleSchema && moduleSchema.description);
  return desc && desc !== title ? desc : "";
}

// 2.6.2：面板里只把每个模块最常用的几项摆在明面上，其余收进「高级项」折叠，
// 免得一个模块几十个输入框糊一屏、找不到该改哪一项。完整配置仍在 AstrBot 配置页。
const CONFIG_COMMON_KEYS = {
  appearance: ["theme", "ui_style"],
  memory_capture: [
    "enabled",
    "capture_user_messages",
    "capture_bot_responses",
    "extract_stable_facts",
    "write_gate_engine",
    "write_gate_async_timeout_seconds",
  ],
  scope_control: [
    "private_capture_enabled",
    "group_capture_enabled",
    "private_recall_enabled",
    "group_recall_enabled",
    "private_topology_enabled",
    "group_topology_enabled",
  ],
  portrait: ["daily_dispatch_enabled", "min_independent_evidence", "daily_success_limit_per_person"],
  memory_assertions: ["enabled", "max_per_batch"],
  memory_summary: [
    "enabled",
    "structured_output_mode",
    "thinking_mode",
    "provider_id",
    "private_provider_id",
    "group_provider_id",
    "trigger_event_count",
    "trigger_interval_minutes",
    "max_summary_chars",
  ],
  historical_chat_import: ["max_upload_mb", "qq_max_range_days", "qq_max_messages", "max_retries"],
  retrieval: [
    "embedding_enabled",
    "embedding_provider_id",
    "mode",
    "rerank_provider_id",
    "multi_turn_window_enabled",
    "csls_hubness_enabled",
    "fuzzy_correction_enabled",
  ],
  retrieval_advanced: [
    "vector_precision",
    "embedding_top_k",
    "embedding_weight",
    "embedding_score_threshold",
    "mmr_redundancy_weight",
  ],
  source_semantic: ["enabled", "provider_id"],
  memory_injection: ["enabled", "top_k", "max_chars", "enable_injection_logs"],
  memory_humanization: ["enabled", "vivid_full_days", "no_recall_hint_enabled"],
  conversation_memory: [
    "enabled",
    "capture_private_messages",
    "capture_group_messages",
    "group_capture_mode",
    "idle_gap_minutes",
  ],
  conversation_memory_advanced: [
    "cross_window_group_to_private_enabled",
    "cross_window_private_to_group_enabled",
    "cross_window_group_to_group_enabled",
    "recent_fact_guard_enabled",
    "topic_shift_guard_enabled",
  ],
  core_memory: ["enabled", "max_blocks", "max_chars"],
  context_orchestration: ["enabled", "query_mode", "include_intent_context"],
  context_orchestration_advanced: ["stable_memory_limit", "user_profile_limit", "current_window_limit"],
  persona_memory: ["enabled", "max_chars", "max_items"],
  private_companion_bridge: ["enabled", "prefer_memory_companion_memory", "accept_external_records"],
  visibility: ["allow_group_public_in_private", "hide_pending_review", "enable_acl_rules"],
  memory_tools: ["enable_recall_tool", "enable_remember_tool", "allow_group_remember", "enable_query_progress"],
  memory_reconstruction: ["enabled", "max_steps", "per_step_limit"],
  knowledge_graph: ["enabled", "retrieval_expansion_enabled"],
  livingmemory_migration: ["import_limit", "livingmemory_db_path"],
  maintenance: [
    "memory_decay_enabled",
    "auto_schedule_enabled",
    "retention_raw_event_days",
    "backup_before_import",
    "daily_backup_enabled",
    "backup_max_total_mb",
    "backup_retention_days",
    "backup_dir",
  ],
  maintenance_audit: ["enabled", "max_candidates"],
  maintenance_decay: [
    "memory_decay_after_days",
    "memory_decay_idle_days",
    "memory_decay_gradual_enabled",
    "memory_decay_timeout_seconds",
  ],
  startup: ["background_grace_seconds"],
  performance: [
    "profile",
    "sqlite_cache_size_mb",
    "sqlite_mmap_size_mb",
    "sqlite_read_pool_size",
    "sqlite_synchronous",
  ],
  identity: ["merge_platform_accounts"],
  atlas: ["perf_tier", "max_vector_points", "max_clusters", "background_prewarm_enabled"],
  external_api: ["enabled", "listen_host", "listen_port", "allow_remote", "default_rate_limit_rpm", "default_write_limit_rpm", "audit_retention_days"],
  recall_gate: ["mode", "timeout_seconds"],
};

const CONFIG_OPTION_LABELS = {
  "atlas.perf_tier": {
    follow_global: "跟随全局档位（推荐）",
    eco: "省资源（低配机 / 容器）",
    balanced: "均衡推荐（日常主机）",
    turbo: "高性能（高配机 / 大库）",
    compat: "慢盘 / 稳妥兼容",
  },
  "retrieval.mode": {
    auto: "自动（有重排模型时自动启用）",
    basic: "基础检索（语义 + 关键词）",
    rerank: "强制重排",
  },
  "memory_capture.proposal_mode": {
    hybrid: "混合模式（推荐）",
    summary_first: "阶段总结优先",
    explicit_only: "仅显式记住",
  },
  "memory_capture.write_gate_engine": {
    auto_jev: "自动优先 Laya / Decision 快速决策（推荐）",
    rules_only: "仅本地确定性规则（零外部调用）",
  },
  "memory_summary.structured_output_mode": {
    auto: "智能自动（推荐 · 严格 Schema → JSON 对象 → 提示词解析）",
    json_schema: "严格 JSON Schema（L1 优先）",
    json_object: "JSON 对象模式（L2 兼容）",
    off: "关闭原生约束（仅提示词 + 解析器）",
  },
  "memory_summary.thinking_mode": {
    inherit: "默认 · 跟随模型提供商设置（inherit）",
    smart: "智能省流 · 复用未手配主模型时自动 low（smart）",
    off: "关闭思考 · 最低延迟（off）",
    minimal: "极简思考 · 更低延迟与思考开销（minimal）",
    low: "低档思考 · 复用高思考主模型省流建议（low）",
    medium: "中档思考 · 平衡推理与成本（medium）",
    high: "高档思考 · 最高推理深度（high）",
  },
  "conversation_memory.group_capture_mode": {
    auto: "自动（沿用已有设置）",
    engaged_window: "互动前后滑窗（推荐默认）",
    all_active: "全群旁听模式（记录所有正常群友发言）",
    directed_only: "仅直呼模式（仅记录 @ 或回复她的发言）",
  },
  "context_orchestration.query_mode": {
    current_message: "按当前消息检索",
    guarded_companion: "带保护的陪伴协同",
    companion_augmented: "陪伴上下文增强",
  },
  "livingmemory_migration.default_review_status": {
    auto: "直接生效（auto）",
    pending: "进入待复核（pending）",
  },
  "retrieval_advanced.vector_precision": {
    float32: "标准精度（float32 · 推荐）",
    float16: "半精度省流（float16 · 空间直降 75%）",
  },
  "performance.profile": {
    auto: "智能自动（按机器与容器内存自动推荐）",
    eco: "省资源（1–2G 低配云服 / Docker 容器）",
    balanced: "均衡推荐（4–8G 日常主机）",
    turbo: "高性能（16G+ 桌面机 / 大记忆库）",
    compat: "慢盘 / 稳妥兼容（机械硬盘 / NAS / 弱网）",
  },
  "performance.sqlite_synchronous": {
    auto: "跟随性能档位（auto）",
    NORMAL: "NORMAL（速度与安全兼顾 · 推荐）",
    FULL: "FULL（每次提交强刷磁盘 · 防断电）",
  },
  "recall_gate.mode": {
    auto: "智能自动（推荐）",
    laya_only: "始终由语义模型判断",
    rules_only: "仅用本机快速规则",
    off: "关闭（每次都完整检索）",
  },
};

const PERFORMANCE_PROFILE_CHOICES = {
  auto: {
    title: "智能自动",
    tag: "推荐",
    code: "auto",
    desc: "自动识别物理内存与 Docker 限额，按需分配资源",
  },
  eco: {
    title: "省资源",
    tag: "1–2G 低配",
    code: "eco",
    desc: "半精度向量 + 关 mmap，压低内存杜绝 OOM",
  },
  balanced: {
    title: "均衡推荐",
    tag: "4–8G 主机",
    code: "balanced",
    desc: "标准精度无损召回，速度与内存均衡平稳",
  },
  turbo: {
    title: "高性能",
    tag: "16G+ 大库",
    code: "turbo",
    desc: "大页缓存 + 最高 1GB mmap + 并发读池全开",
  },
  compat: {
    title: "慢盘兼容",
    tag: "机械盘 / 弱网",
    code: "compat",
    desc: "关 mmap + FULL 严格落盘 + 5 秒宽裕等待预算",
  },
};

const VECTOR_PRECISION_CHOICES = {
  float32: {
    title: "标准精度",
    tag: "推荐",
    code: "float32",
    desc: "精度无损，空间减半 · 日常首选",
  },
  float16: {
    title: "半精度省流",
    tag: "省 75% 空间",
    code: "float16",
    desc: "空间直降 75%，召回几乎无感 · 低配云服推荐",
  },
};

const STRUCTURED_OUTPUT_MODE_CHOICES = {
  auto: {
    title: "智能自动",
    tag: "推荐",
    code: "auto",
    desc: "按服务商自动探测 L1 严格 Schema → L2 JSON 对象 / 工具 → L3 提示词解析，并缓存不兼容能力",
  },
  json_schema: {
    title: "严格 Schema",
    tag: "L1 优先",
    code: "json_schema",
    desc: "优先启用 OpenAI strict / Gemini response_schema 字段约束，遇不兼容自动降级",
  },
  json_object: {
    title: "JSON 对象",
    tag: "L2 兼容",
    code: "json_object",
    desc: "直接走广泛兼容的 json_object / Gemini JSON / Anthropic 工具模式，自动保底 json 锚点",
  },
  off: {
    title: "关闭约束",
    tag: "纯提示词",
    code: "off",
    desc: "不发送原生结构化参数，仅依赖提示词协议与统一 raw_decode 解析器",
  },
};

const THINKING_MODE_CHOICES = {
  inherit: {
    title: "跟随提供商设置",
    tag: "默认",
    code: "inherit",
    desc: "不传递思考覆盖参数，完全保留 AstrBot 模型提供商页与 custom_extra_body 配置",
  },
  smart: {
    title: "智能省流",
    tag: "复用主模型推荐",
    code: "smart",
    desc: "仅在未配专用总结模型且主/回退模型未手配思考参数时用 low，尊重专用模型与 custom_extra_body",
  },
  off: {
    title: "关闭思考",
    tag: "最低延迟",
    code: "off",
    desc: "尽量关闭后台推理思考，追求最快返回（推理模型遇拒自动回退不报错）",
  },
  minimal: {
    title: "极简思考",
    tag: "更低延迟",
    code: "minimal",
    desc: "以最低可用思考预算执行总结，不支持 minimal 的模型自动平滑回落至 low",
  },
  low: {
    title: "低档思考",
    tag: "省流建议",
    code: "low",
    desc: "复用高思考主模型时显著降低后台总结 Token 消耗，校验失败自动升档重试",
  },
  medium: {
    title: "中档思考",
    tag: "平衡",
    code: "medium",
    desc: "以中等推理预算执行后台总结，适合复杂多轮长对话提炼",
  },
  high: {
    title: "高档思考",
    tag: "深度推理",
    code: "high",
    desc: "显式要求高档推理深度（Token 开销最高，仅在特别需要时选用）",
  },
};

const CONFIG_CHOICE_CARDS = {
  "retrieval_advanced.vector_precision": VECTOR_PRECISION_CHOICES,
  "performance.profile": PERFORMANCE_PROFILE_CHOICES,
  "memory_summary.structured_output_mode": STRUCTURED_OUTPUT_MODE_CHOICES,
  "memory_summary.thinking_mode": THINKING_MODE_CHOICES,
};

function renderStructuredOutputStatusStrip(status) {
  const safe = status && typeof status === "object" ? status : {};
  const providers = Array.isArray(safe.providers) ? safe.providers : [];
  const tierClass = (tier) => {
    const t = String(tier || "");
    if (t === "L1_json_schema") return "is-l1";
    if (t === "L2_json_object" || t === "L2_gemini_json" || t === "L2_anthropic_tool") return "is-l2";
    if (t === "L3_prompt_only") return "is-l3";
    return "is-pending";
  };
  const rowsHtml = providers.length
    ? providers
        .map((item) => {
          const pid = compact(item && item.provider_id) || "未命名服务商";
          const model = compact(item && item.model);
          const dialect = compact(item && item.dialect);
          const tier = compact(item && item.resolved_tier) || "pending";
          const label = compact(item && item.tier_label) || "待探测";
          const downgraded = Boolean(item && item.downgraded);
          const metaParts = [model, dialect].filter(Boolean).join(" · ");
          return (
            '<div class="mc-structured-tier-row" data-structured-provider="' + esc(pid) + '">' +
              '<div class="mc-structured-tier-id">' +
                '<strong>' + esc(pid) + "</strong>" +
                (metaParts ? '<span class="mc-structured-tier-meta">' + esc(metaParts) + "</span>" : "") +
              "</div>" +
              '<span class="mc-tier-badge ' + tierClass(tier) + '" data-resolved-tier="' + esc(tier) + '">' +
                esc(label) + (downgraded ? " · 已自动降级" : "") +
              "</span>" +
            "</div>"
          );
        })
        .join("")
    : '<div class="mc-structured-tier-empty">尚未产生总结/审计调用记录，首次调用后将自动显示各服务商实时生效层级。</div>';

  return (
    '<div class="mc-structured-status-card" data-structured-status-panel>' +
      '<div class="mc-structured-status-head">' +
        '<strong>各服务商结构化输出实时层级</strong>' +
        '<span class="mc-structured-status-sub">30 分钟负能力缓存 · 自动避开重复 400</span>' +
      "</div>" +
      '<div class="mc-structured-tier-list">' + rowsHtml + "</div>" +
    "</div>"
  );
}

function fieldOptions(item) {
  if (item && Array.isArray(item.options) && item.options.length) return item.options;
  if (item && Array.isArray(item.enum) && item.enum.length) return item.enum;
  return null;
}

function renderChoiceCards(key, options, value, choiceMap, locked) {
  const current = String(value === undefined || value === null || value === "" ? options[0] : value);
  const cards = options
    .map((opt) => {
      const optStr = String(opt);
      const info = choiceMap[optStr] || { title: optStr, tag: "", code: optStr, desc: "" };
      const active = current === optStr;
      return (
        '<button type="button" class="cfg-choice-card' + (active ? " is-active" : "") + '"' +
        ' role="radio" aria-checked="' + (active ? "true" : "false") + '"' +
        ' data-choice-key="' + esc(key) + '" data-choice-val="' + esc(optStr) + '"' +
        (locked ? " disabled" : "") + ">" +
        '<span class="cfg-choice-head">' +
          '<span class="cfg-choice-dot" aria-hidden="true"></span>' +
          '<strong class="cfg-choice-title">' + esc(info.title) + "</strong>" +
          (info.tag ? '<span class="cfg-choice-tag">' + esc(info.tag) + "</span>" : "") +
          (info.code ? '<code class="cfg-choice-code">' + esc(info.code) + "</code>" : "") +
        "</span>" +
        (info.desc ? '<span class="cfg-choice-desc">' + esc(info.desc) + "</span>" : "") +
        "</button>"
      );
    })
    .join("");
  return (
    '<div class="cfg-choice-group" role="radiogroup" data-choice-group="' + esc(key) + '">' +
    '<input type="hidden" id="cfg_' + esc(key) + '" value="' + esc(current) + '"' + (locked ? " disabled" : "") + " />" +
    cards +
    "</div>"
  );
}

// P8：后端下发的受保护键（可见性 / 桥接闸门 / 凭据类）在面板里只读，
// 保存时也不提交——面板不能成为修改安全键的通道。
function protectedConfigSets(data) {
  const keys = data && Array.isArray(data.protected_keys) ? data.protected_keys : [];
  const modules = data && Array.isArray(data.protected_modules) ? data.protected_modules : [];
  return { keys: new Set(keys), modules: new Set(modules) };
}

function isProtectedConfigKey(guard, moduleId, key) {
  return guard.modules.has(moduleId) || guard.keys.has(moduleId + "." + key);
}

function orderedCommonKeys(moduleId, items) {
  const preferred = CONFIG_COMMON_KEYS[moduleId] || [];
  const out = [];
  const seen = new Set();
  for (let i = 0; i < preferred.length; i += 1) {
    const key = preferred[i];
    if (Object.prototype.hasOwnProperty.call(items, key) && !seen.has(key)) {
      seen.add(key);
      out.push(key);
    }
  }
  return out;
}

function visibleSchemaItems(moduleSchema) {
  const raw = (moduleSchema && moduleSchema.items) || {};
  const out = {};
  const keys = Object.keys(raw);
  for (let i = 0; i < keys.length; i += 1) {
    const k = keys[i];
    const item = raw[k];
    if (item && typeof item === "object" && item.invisible === true) continue;
    out[k] = item;
  }
  return out;
}

defineView("config", {
  title: "模块配置",
  navLabel: "模块配置",
  eyebrow: "Settings · Config",
  hint: "按模块调整检索、注入、编排与维护策略，保存后立即写入插件配置",
  async load(opts, reqCtx) {
    if (opts && opts.useCachedSchema && state.configSchema && state.configSchema.schema) {
      return state.configSchema;
    }
    const reqOpts = reqCtx && reqCtx.signal ? { signal: reqCtx.signal } : undefined;
    const result = await apiGet("/config/schema", reqOpts);
    state.configSchema = result;
    return result;
  },
  render(data) {
    const schema = data.schema || {};
    const values = data.values || {};
    const modules = Object.keys(schema).filter((m) => !(schema[m] && schema[m].invisible === true));
    const target = typeof configSearchState === "object" && configSearchState.pendingTarget;
    let configMissBanner = "";
    if (target) {
      const rawPath = compact(target.rawPath) || (target.moduleId ? target.moduleId + "." + target.fieldKey : compact(target.fieldKey));
      const isSingleSeg = Boolean(rawPath && !rawPath.includes("."));
      const matches = [];
      for (const moduleId of modules) {
        for (const [fieldKey, item] of Object.entries(visibleSchemaItems(schema[moduleId]))) {
          const exactFull = rawPath === moduleId + "." + fieldKey;
          const exactSingle = isSingleSeg && rawPath === fieldKey;
          const aliasHit = Array.isArray(item.search_aliases) && item.search_aliases.includes(rawPath);
          if (exactFull || exactSingle || aliasHit) {
            matches.push({ moduleId, fieldKey, exactFull, exactSingle });
          }
        }
      }
      const exactFullMatch = matches.find((m) => m.exactFull);
      const exactSingles = matches.filter((m) => m.exactSingle);
      const resolved = exactFullMatch || (exactSingles.length === 1 ? exactSingles[0] : (matches.length === 1 ? matches[0] : null));
      if (!resolved) {
        configSearchState.pendingTarget = null;
        const missTitle = matches.length ? "这条设置路径对应多个选项" : "未找到对应的设置项";
        const missDesc = matches.length
          ? "当前路径同时匹配了多个模块的配置，已为你保留完整左侧导航，试试直接搜索关键词。"
          : "这项设置可能已更名或迁移，已为你保留左侧模块导航，试试直接搜索关键词定位。";
        configMissBanner =
          '<div class="config-miss-banner" role="status">' +
            '<div class="config-miss-copy"><strong>' + esc(missTitle) + "</strong><span>" + esc(missDesc) + "</span></div>" +
            '<div class="config-miss-actions">' +
              '<button class="btn is-sm is-primary" type="button" data-open-config-search>打开全局搜索</button>' +
              '<button class="btn is-sm" type="button" data-dismiss-config-miss aria-label="关闭提示">知道了</button>' +
            "</div>" +
          "</div>";
      } else {
        state.configModule = target.moduleId = resolved.moduleId;
        target.fieldKey = resolved.fieldKey;
      }
    }
    if (!modules.includes(state.configModule)) state.configModule = modules[0] || "appearance";
    const moduleId = state.configModule;
    const moduleSchema = schema[moduleId] || { items: {} };
    const moduleValues = values[moduleId] || {};
    const items = visibleSchemaItems(moduleSchema);
    const guard = protectedConfigSets(data);
    const totalFields = modules.reduce((sum, key) => sum + Object.keys(visibleSchemaItems(schema[key])).length, 0);

    const navSearch =
      '<button type="button" class="config-nav-search" data-open-config-search aria-label="全局搜索所有配置项">' +
      icon("search", "config-nav-search-icon") +
      "<span>搜索全部 " + fmtInt(totalFields) + " 项…</span>" +
      '<kbd class="cfg-kbd">' + esc(shortcutBadgeText()) + "</kbd>" +
      "</button>";

    const nav =
      navSearch +
      modules
        .map((key) => {
          const active = key === moduleId;
          return (
            '<button type="button" class="' + (active ? "is-active" : "") + '"' +
            (active ? ' aria-current="page"' : "") +
            ' data-module="' + esc(key) + '">' +
            "<span>" + esc(moduleLabel(key, schema[key])) + "</span>" +
            "<em>" + Object.keys(visibleSchemaItems(schema[key])).length + "</em></button>"
          );
        })
        .join("");

    const commonKeys = orderedCommonKeys(moduleId, items);
    const commonKeySet = new Set(commonKeys);
    const advancedKeys = Object.keys(items).filter((key) => !commonKeySet.has(key));
    const renderFields = (keys) =>
      keys
        .map((key) => {
          const item = items[key] || {};
          const value = moduleValues[key] === undefined ? item.default : moduleValues[key];
          const desc = compact(item.description) || key;
          const hint = compact(item.hint);
          const locked = isProtectedConfigKey(guard, moduleId, key);
          const choiceMap = CONFIG_CHOICE_CARDS[moduleId + "." + key] || null;
          const optionList = fieldOptions(item);
          const optionLabelMap = CONFIG_OPTION_LABELS[moduleId + "." + key] || null;
          const isChoiceField = Boolean(choiceMap && optionList && optionList.length);
          let input;
          if (isChoiceField) {
            input = renderChoiceCards(key, optionList, value, choiceMap, locked);
          } else if (Array.isArray(item.options) && item.options.length) {
            input =
              '<select id="cfg_' + esc(key) + '">' +
              item.options
                .map((opt, idx) => {
                  const schemaLabel = Array.isArray(item.labels) ? compact(item.labels[idx]) : "";
                  const text = (optionLabelMap && optionLabelMap[String(opt)]) || schemaLabel || String(opt);
                  return '<option value="' + esc(opt) + '"' + (String(value) === String(opt) ? " selected" : "") + ">" + esc(text) + "</option>";
                })
                .join("") +
              "</select>";
          } else if (Array.isArray(item.enum) && item.enum.length) {
            input =
              '<select id="cfg_' + esc(key) + '">' +
              item.enum
                .map((opt) => {
                  const text = (optionLabelMap && optionLabelMap[String(opt)]) || String(opt);
                  return '<option value="' + esc(opt) + '"' + (String(value) === String(opt) ? " selected" : "") + ">" + esc(text) + "</option>";
                })
                .join("") +
              "</select>";
          } else if (item.type === "bool" || item.type === "boolean") {
            input =
              '<label class="switch"><input type="checkbox" id="cfg_' + esc(key) + '"' + (value ? " checked" : "") + ' /><span class="switch-track"></span><span>' + (value ? "已启用" : "已关闭") + "</span></label>";
          } else if (item.type === "int" || item.type === "float" || item.type === "number") {
            const sliderObj = item.slider && typeof item.slider === "object" ? item.slider : null;
            const rawMin = item.min !== undefined && item.min !== null ? item.min : (sliderObj && sliderObj.min !== undefined ? sliderObj.min : null);
            const rawMax = item.max !== undefined && item.max !== null ? item.max : (sliderObj && sliderObj.max !== undefined ? sliderObj.max : null);
            const rawStep = (sliderObj && sliderObj.step !== undefined && sliderObj.step !== null)
              ? sliderObj.step
              : (item.step !== undefined && item.step !== null ? item.step : (item.type === "float" ? "0.01" : "1"));
            const hasMin = rawMin !== null && rawMin !== "" && Number.isFinite(Number(rawMin));
            const hasMax = rawMax !== null && rawMax !== "" && Number.isFinite(Number(rawMax));
            const numVal = value === undefined || value === null ? "" : value;
            const attrs =
              (hasMin ? ' min="' + esc(rawMin) + '"' : "") +
              (hasMax ? ' max="' + esc(rawMax) + '"' : "") +
              ' step="' + esc(rawStep) + '"';
            const numInput = '<input type="number" id="cfg_' + esc(key) + '" value="' + esc(numVal) + '"' + attrs + " />";
            if (sliderObj && hasMin && hasMax && !locked) {
              const unitText = /（秒）|\(秒\)|秒/.test(desc) ? " 秒" : (/（MB）|\(MB\)|MB/.test(desc) ? " MB" : (/（天）|\(天\)|天/.test(desc) ? " 天" : ""));
              const rangeVal = numVal === "" ? Number(rawMin) : Math.min(Number(rawMax), Math.max(Number(rawMin), Number(numVal)));
              input =
                '<div class="cfg-num-slider-wrap">' +
                  '<div class="cfg-num-slider-row">' +
                    '<input type="range" class="cfg-range" data-range-for="cfg_' + esc(key) + '" value="' + esc(rangeVal) + '"' + attrs + ' aria-hidden="true" tabindex="-1" />' +
                    numInput +
                  "</div>" +
                  '<div class="cfg-range-bounds">' + esc(rawMin) + " – " + esc(rawMax) + esc(unitText) + "</div>" +
                "</div>";
            } else {
              input = numInput;
            }
          } else if (item.type === "list" || Array.isArray(value)) {
            input = '<input type="text" id="cfg_' + esc(key) + '" value="' + esc(Array.isArray(value) ? value.join(",") : compact(value)) + '" />';
          } else {
            input = '<input type="text" id="cfg_' + esc(key) + '" value="' + esc(value === undefined || value === null ? "" : value) + '" />';
          }
          if (locked && !isChoiceField) input = input.replace(/<(input|select)/, "<$1 disabled");
          return (
            '<div class="config-field' + (isChoiceField ? " is-choice-field" : "") + '" data-config-field="' + esc(key) + '" data-config-path="' + esc(moduleId + "." + key) + '"><div><div class="cf-label">' + esc(desc) +
            (locked ? ' <span class="cf-desc">（安全键 · 只读）</span>' : "") + "</div>" +
            (hint ? '<div class="cf-desc">' + esc(hint) + "</div>" : "") +
            '<div class="cf-desc mono" style="opacity:.66;margin-top:4px">' + esc(key) + "</div></div>" +
            '<div class="cf-input">' + input + "</div></div>"
          );
        })
        .join("");
    const fields = renderFields(commonKeys);
    const advancedFields = renderFields(advancedKeys);
    const appearanceStudioHtml =
      moduleId === "appearance" ? renderAppearanceStudioSection(moduleValues, items) : "";

    const brandIconEntry = moduleId === "appearance"
      ? '<div class="mc-bi-appearance-card">' +
          '<div class="mc-bi-appearance-copy">' +
            "<strong>自定义左上角面板图标</strong>" +
            "<span>上传并裁剪专属图标，同步替换「记忆面板」与「她记得的人」左上角徽章，也可直接点击左上角图标打开。</span>" +
          "</div>" +
          '<button class="btn is-sm" type="button" data-open-brand-icon>自定义图标</button>' +
        "</div>"
      : "";
    const structuredStatusEntry = moduleId === "memory_summary"
      ? renderStructuredOutputStatusStrip(data.structured_output_status)
      : "";

    return (
      '<div class="config-layout">' +
      '<nav class="config-nav" aria-label="配置模块">' + nav + "</nav>" +
      '<div class="config-main">' +
        configMissBanner +
        card(
          moduleLabel(moduleId, moduleSchema),
          moduleSubtitle(moduleId, moduleSchema),
          brandIconEntry +
          structuredStatusEntry +
          '<form id="configForm" class="config-form">' +
  (fields || (advancedFields ? "" : emptyState("该模块没有可配置项", ""))) +
  (advancedFields
    ? '<details class="config-advanced"><summary>高级项（' + advancedKeys.length + ' 个）· 一般不用改</summary><div class="config-advanced-body"><div class="config-advanced-inner">' + advancedFields + "</div></div></details>"
    : "") +
  "</form>",
          '<button class="btn is-primary is-sm" type="button" id="configSaveBtn">保存本模块</button>',
          "config-card"
        ) +
        appearanceStudioHtml +
      "</div>" +
      "</div>"
    );
  },
  mount(node, data) {
    const schema = data.schema || {};
    $$("[data-module]", node).forEach((button) => {
      button.addEventListener("click", () => {
        state.configModule = button.dataset.module;
        go("config", { useCachedSchema: true });
      });
    });

    $$("[data-open-config-search]", node).forEach((button) => {
      button.addEventListener("click", () => openConfigSearch());
    });

    $$("[data-open-brand-icon]", node).forEach((button) => {
      button.addEventListener("click", () => {
        if (window.MemoryBrandIcon && typeof window.MemoryBrandIcon.openStudio === "function") {
          window.MemoryBrandIcon.openStudio();
        }
      });
    });

    if (state.pendingViewFocus && state.pendingViewFocus.target === "brand-icon") {
      state.pendingViewFocus = null;
      const overlayOpen = Boolean(typeof document !== "undefined" && document.querySelector && document.querySelector("#mcBiOverlay:not([hidden])"));
      if (!overlayOpen && window.MemoryBrandIcon && typeof window.MemoryBrandIcon.openStudio === "function") {
        window.MemoryBrandIcon.openStudio();
      }
    }

    $$(".cfg-choice-group", node).forEach((group) => {
      const key = group.dataset.choiceGroup;
      const hiddenInput = $("#cfg_" + key, group);
      const cards = $$(".cfg-choice-card", group);
      const pick = (cardEl, shouldFocus) => {
        if (!cardEl || cardEl.disabled) return;
        const val = cardEl.dataset.choiceVal;
        if (hiddenInput) hiddenInput.value = val;
        cards.forEach((btn) => {
          const isSel = btn === cardEl;
          btn.classList.toggle("is-active", isSel);
          btn.setAttribute("aria-checked", isSel ? "true" : "false");
        });
        if (shouldFocus && typeof cardEl.focus === "function") cardEl.focus();
      };
      cards.forEach((btn, idx) => {
        btn.addEventListener("click", () => pick(btn, false));
        btn.addEventListener("keydown", (event) => {
          if (event.key === "ArrowRight" || event.key === "ArrowDown") {
            event.preventDefault();
            pick(cards[(idx + 1) % cards.length], true);
          } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
            event.preventDefault();
            pick(cards[(idx - 1 + cards.length) % cards.length], true);
          }
        });
      });
    });

    const saveBtn = $("#configSaveBtn", node);
    if (saveBtn) {
      saveBtn.addEventListener("click", async () => {
        const moduleId = state.configModule;
        const items = (schema[moduleId] || {}).items || {};
        const guard = protectedConfigSets(data);
        const values = {};
        Object.keys(items).forEach((key) => {
          if (isProtectedConfigKey(guard, moduleId, key)) return;
          const item = items[key] || {};
          const el = $("#cfg_" + key, node);
          if (!el) return;
          if (el.type === "checkbox") values[key] = el.checked;
          else if (el.type === "number") values[key] = el.value === "" ? null : Number(el.value);
          else if (Array.isArray(item.options) || Array.isArray(item.enum)) values[key] = el.value;
          else if (item.type === "list" || Array.isArray(items[key].default)) {
            values[key] = el.value.trim() === "" ? [] : el.value.split(",").map((v) => v.trim());
          } else values[key] = el.value;
        });
        try {
          await withBusy("正在保存…", async () => {
            const saved = await apiPost("/config/module/update", { module: moduleId, values });
            if (state.configSchema && state.configSchema.values) {
              state.configSchema.values[moduleId] =
                saved && saved.values && typeof saved.values === "object"
                  ? saved.values
                  : Object.assign({}, state.configSchema.values[moduleId] || {}, values);
              if (saved && saved.structured_output_status) {
                state.configSchema.structured_output_status = saved.structured_output_status;
              }
            }
            toast("已保存 " + moduleLabel(moduleId, schema[moduleId]), "ok");
            invalidatePool();
            // 配色改完当场生效，不用刷新页面——不然用户会以为这项又没生效
            if (moduleId === "appearance") syncPalette();
            if (moduleId === "atlas" || moduleId === "performance") {
              if (typeof clearAtlasClientCaches === "function") clearAtlasClientCaches();
              else if (window.MemoryAtlasView && typeof window.MemoryAtlasView.clearAllAtlasClientCaches === "function") {
                window.MemoryAtlasView.clearAllAtlasClientCaches();
              }
            }
            await go("config");
          });
        } catch (error) {
          toast("保存配置失败：" + ((error && error.message) || "请稍后重试"), "error");
        }
      });
    }

    $$(".switch input", node).forEach((input) => {
      input.addEventListener("change", () => {
        const label = input.parentElement.querySelector("span:last-child");
        if (label) label.textContent = input.checked ? "已启用" : "已关闭";
      });
    });

    $$("input.cfg-range[data-range-for]", node).forEach((rangeEl) => {
      const targetId = rangeEl.dataset && rangeEl.dataset.rangeFor;
      const numEl = targetId ? $("#" + targetId, node) : null;
      if (!numEl) return;
      rangeEl.addEventListener("input", () => {
        numEl.value = rangeEl.value;
      });
      numEl.addEventListener("input", () => {
        const n = Number(numEl.value);
        if (Number.isFinite(n)) {
          const mn = Number(rangeEl.min);
          const mx = Number(rangeEl.max);
          rangeEl.value = String(Math.min(mx, Math.max(mn, n)));
        }
      });
    });

    const dismissMissBtn = $("[data-dismiss-config-miss]", node);
    if (dismissMissBtn) {
      dismissMissBtn.addEventListener("click", () => {
        const banner = dismissMissBtn.closest(".config-miss-banner");
        if (banner && typeof banner.remove === "function") banner.remove();
      });
    }

    bindSmoothDetails(node);
    if (state.configModule === "appearance") {
      mountAppearanceStudioSection(node, data);
    }

    const navEl = $(".config-nav", node);
    const activeNav = $(".config-nav button.is-active", node);
    if (navEl && activeNav) {
      try {
        if (Number(navEl.scrollHeight || 0) > Number(navEl.clientHeight || 0) + 1) {
          const targetTop = Math.max(0, Number(activeNav.offsetTop || 0) - Math.round((Number(navEl.clientHeight || 0) - Number(activeNav.offsetHeight || 0)) / 2));
          navEl.scrollTop = targetTop;
        }
        if (Number(navEl.scrollWidth || 0) > Number(navEl.clientWidth || 0) + 1) {
          const targetLeft = Math.max(0, Number(activeNav.offsetLeft || 0) - Math.round((Number(navEl.clientWidth || 0) - Number(activeNav.offsetWidth || 0)) / 2));
          navEl.scrollLeft = targetLeft;
        }
      } catch (error) { /* 忽略 */ }
    }
    applyPendingConfigFocus(node);
  },
});

const STUDIO_PALETTE_LIST = [
  { name: "月白", key: "yuebai" },
  { name: "天缥", key: "tianpiao" },
  { name: "青冥", key: "qingming" },
  { name: "窃蓝", key: "qielan" },
  { name: "欧碧", key: "oubi" },
  { name: "葱倩", key: "congqing" },
  { name: "山岚", key: "shanlan" },
  { name: "海天霞", key: "haitianxia" },
  { name: "盈盈", key: "yingying" },
  { name: "退红", key: "tuihong" },
  { name: "紫蒲", key: "zipu" },
  { name: "黄白游", key: "huangbaiyou" },
  { name: "骨缥", key: "gupiao" },
  { name: "墨黪", key: "mocan" },
];

function studioSanitizeCss(raw) {
  return typeof sanitizeCustomCss === "function" ? sanitizeCustomCss(raw) : "";
}

function renderAppearanceStudioSection(moduleValues, items) {
  const activeThemeName = compact((moduleValues && moduleValues.theme) || (items && items.theme && items.theme.default) || "月白");
  const activeDensity = state.density === "compact" ? "compact" : "comfortable";
  const readinessDismissed = Boolean(state.readinessBarDismissed);
  const currentCss = typeof state.customCss === "string" ? state.customCss : "";
  const paletteChips = STUDIO_PALETTE_LIST
    .map((p) => {
      const isAct = activeThemeName === p.name;
      return (
        '<button type="button" class="studio-palette-chip' + (isAct ? " is-active" : "") + '"' +
        ' data-studio-palette="' + esc(p.key) + '" data-studio-palette-name="' + esc(p.name) + '"' +
        ' aria-pressed="' + (isAct ? "true" : "false") + '">' + esc(p.name) + "</button>"
      );
    })
    .join("");

  return (
    '<section class="studio-card" id="appearanceStudioCard" data-studio-section="studio">' +
      '<div class="studio-head">' +
        '<div><h3>外观工坊 · Appearance Studio Pro</h3><p>完整保留 14 套中国传统色深浅色板，支持舒展 / 紧凑密度切换、主题配置导入导出与安全自定义 CSS 实时微调。</p></div>' +
        '<span class="pill is-active" style="pointer-events:none">同步生效 · 控制台 + 人物页</span>' +
      "</div>" +
      '<div class="studio-section" data-studio-section="palettes">' +
        '<div class="studio-section-head">' +
          '<span class="studio-section-title">14 套中国传统色即时预览</span>' +
          '<span class="studio-section-sub">点击色名立刻预览配色并同步到上方「界面主题配色」，点击「保存本模块」后永久生效。</span>' +
        "</div>" +
        '<div class="studio-palette-grid">' + paletteChips + "</div>" +
      "</div>" +
      '<div class="studio-section" data-studio-section="density">' +
        '<div class="studio-section-head">' +
          '<span class="studio-section-title">界面密度切换</span>' +
          '<span class="studio-section-sub">即时切换并同时持久化到本地与面板偏好，控制台与「她记得的人」人物页同步生效。</span>' +
        "</div>" +
        '<div class="studio-seg-group" role="radiogroup" aria-label="界面密度">' +
          '<button type="button" class="studio-seg-btn' + (activeDensity === "comfortable" ? " is-active" : "") + '" data-studio-density="comfortable" role="radio" aria-checked="' + (activeDensity === "comfortable" ? "true" : "false") + '">' +
            '<b>舒展（默认）</b><span>留白舒适、层次清晰，适合日常浏览与长文记忆阅读。</span>' +
          "</button>" +
          '<button type="button" class="studio-seg-btn' + (activeDensity === "compact" ? " is-active" : "") + '" data-studio-density="compact" role="radio" aria-checked="' + (activeDensity === "compact" ? "true" : "false") + '">' +
            '<b>紧凑</b><span>收紧卡片留白与列表行高，同屏可浏览更多记忆与配置项。</span>' +
          "</button>" +
        "</div>" +
      "</div>" +
      '<div class="studio-section" id="studioReadinessSection" data-studio-section="readiness_tour">' +
        '<div class="studio-section-head">' +
          '<span class="studio-section-title">状态条与界面导览</span>' +
          '<span class="studio-section-sub">控制总览顶部的「记忆系统已就绪」自检状态条显示状态，或随时重新启动 30 秒交互式界面导览。</span>' +
        "</div>" +
        '<div class="studio-readiness-row">' +
          '<span class="studio-readiness-badge ' + (readinessDismissed ? "is-hidden" : "is-visible") + '" id="studioReadinessStateBadge">' +
            (readinessDismissed ? "当前状态：已隐藏" : "当前状态：显示中") +
          "</span>" +
          '<div class="studio-readiness-actions">' +
            '<button type="button" class="btn is-sm' + (readinessDismissed ? " is-primary" : "") + '" id="studioReadinessToggleBtn" aria-pressed="' + (readinessDismissed ? "true" : "false") + '">' +
              (readinessDismissed ? "恢复总览就绪状态条" : "隐藏总览就绪状态条") +
            "</button>" +
            '<button type="button" class="btn is-sm is-ghost" id="studioRestartTourBtn">重新开启 30 秒界面导览</button>' +
          "</div>" +
        "</div>" +
      "</div>" +
      '<div class="studio-section" data-studio-section="transfer">' +
        '<div class="studio-section-head">' +
          '<span class="studio-section-title">主题配置导入 / 导出</span>' +
          '<span class="studio-section-sub">一键备份或分享深浅模式、14 色板、界面密度与自定义 CSS（JSON 格式）。</span>' +
        "</div>" +
        '<div class="studio-transfer-row">' +
          '<button type="button" class="btn is-sm" id="studioExportBtn">导出主题配置 JSON</button>' +
          '<button type="button" class="btn is-sm" id="studioImportFileBtn">选择 JSON 文件导入</button>' +
          '<button type="button" class="btn is-sm is-ghost" id="studioTogglePasteBtn">粘贴 JSON 导入</button>' +
          '<input type="file" id="studioImportFileInput" accept=".json,application/json" hidden />' +
        "</div>" +
        '<div class="studio-import-box" id="studioImportBox" hidden>' +
          '<textarea id="studioImportTextarea" class="studio-css-editor" rows="4" spellcheck="false" placeholder=\'粘贴主题配置 JSON，例如 {"theme":"dark","palette":"yuebai","density":"compact","custom_css":""}\'></textarea>' +
          '<div class="studio-transfer-row">' +
            '<button type="button" class="btn is-sm is-primary" id="studioApplyImportBtn">解析并应用配置</button>' +
            '<button type="button" class="btn is-sm is-ghost" id="studioCancelImportBtn">收起</button>' +
          "</div>" +
        "</div>" +
      "</div>" +
      '<div class="studio-section" data-studio-section="custom_css">' +
        '<div class="studio-section-head">' +
          '<span class="studio-section-title">进阶自定义 CSS 微调框</span>' +
          '<span class="studio-section-sub">通过受控 &lt;style id="mcCustomUserCss"&gt; 实时注入，自动拦截 @import / javascript: / expression() 等不安全语法。</span>' +
        "</div>" +
        '<textarea id="studioCustomCssInput" class="studio-css-editor" rows="5" spellcheck="false" placeholder="/* 示例：微调记忆标题字号或圆角 */&#10;.row-title { font-size: 14px; }">' + esc(currentCss) + "</textarea>" +
        '<div class="studio-css-foot">' +
          '<span class="studio-css-hint" id="studioCssStat">字数 ' + fmtInt(currentCss.length) + " / 16,384 · 实时预览生效</span>" +
          '<div class="studio-transfer-row">' +
            '<button type="button" class="btn is-sm is-ghost" id="studioClearCssBtn">一键清空</button>' +
            '<button type="button" class="btn is-sm is-primary" id="studioSaveCssBtn">保存自定义 CSS</button>' +
          "</div>" +
        "</div>" +
      "</div>" +
    "</section>"
  );
}

function buildAppearanceExportBundle(node) {
  const themeSelect = $("#cfg_theme", node);
  const currentPaletteName = compact(themeSelect ? themeSelect.value : "") || "月白";
  const matched = STUDIO_PALETTE_LIST.find((p) => p.name === currentPaletteName);
  const paletteKey = (document.documentElement && document.documentElement.dataset && document.documentElement.dataset.palette)
    || (matched ? matched.key : "yuebai");
  const paletteName = (STUDIO_PALETTE_LIST.find((p) => p.key === paletteKey) || {}).name || currentPaletteName;
  const cssInput = $("#studioCustomCssInput", node);
  const rawCss = cssInput ? cssInput.value : (state.customCss || "");
  return {
    schema: "memory_companion.appearance.v1",
    exported_at: new Date().toISOString(),
    theme: state.theme === "light" ? "light" : "dark",
    palette: paletteKey,
    palette_name: paletteName,
    density: state.density === "compact" ? "compact" : "comfortable",
    custom_css: studioSanitizeCss(rawCss),
  };
}

function mountAppearanceStudioSection(node, data) {
  const studio = $("#appearanceStudioCard", node);
  if (!studio) return;

  // 14 色板快选与上方下拉框双向同步
  const themeSelect = $("#cfg_theme", node);
  const paletteButtons = $$("[data-studio-palette]", studio);
  const syncPaletteChips = (activeName) => {
    paletteButtons.forEach((btn) => {
      const on = btn.dataset.studioPaletteName === activeName;
      btn.classList.toggle("is-active", on);
      btn.setAttribute("aria-pressed", on ? "true" : "false");
    });
  };
  paletteButtons.forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = compact(btn.dataset.studioPalette);
      const name = compact(btn.dataset.studioPaletteName);
      if (typeof applyPalette === "function") applyPalette(key);
      if (themeSelect && name) themeSelect.value = name;
      syncPaletteChips(name);
      toast("已预览配色「" + name + "」，点击「保存本模块」即可永久生效", "ok");
    });
  });
  if (themeSelect) {
    themeSelect.addEventListener("change", () => {
      const name = compact(themeSelect.value);
      const found = STUDIO_PALETTE_LIST.find((p) => p.name === name);
      if (found && typeof applyPalette === "function") applyPalette(found.key);
      syncPaletteChips(name);
    });
  }

  // 密度切换（等待后端持久化成功后再报绿，失败自动回滚并报错）
  const densityBtns = $$("[data-studio-density]", studio);
  const syncDensityBtns = (active) => {
    densityBtns.forEach((item) => {
      const on = item.dataset.studioDensity === active;
      item.classList.toggle("is-active", on);
      item.setAttribute("aria-checked", on ? "true" : "false");
    });
  };
  densityBtns.forEach((btn) => {
    btn.addEventListener("click", async () => {
      const prevDensity = state.density === "compact" ? "compact" : "comfortable";
      const targetDensity = btn.dataset.studioDensity === "compact" ? "compact" : "comfortable";
      syncDensityBtns(targetDensity);
      try {
        await withBusy("正在保存界面密度…", async () => {
          if (typeof applyDensity === "function") {
            await applyDensity(targetDensity, { persist: true });
          } else {
            state.density = targetDensity;
            await apiPost("/ui-preferences/save", { density: targetDensity });
          }
        });
        toast("界面密度已切换为「" + (targetDensity === "compact" ? "紧凑" : "舒展") + "」", "ok");
      } catch (error) {
        if (typeof applyDensity === "function") applyDensity(prevDensity, { persist: false });
        else state.density = prevDensity;
        syncDensityBtns(prevDensity);
        toast("保存界面密度失败：" + ((error && error.message) || "请稍后重试"), "error");
      }
    });
  });

  // 状态条显示/恢复 与 重新开启 30 秒界面导览
  const readinessToggleBtn = $("#studioReadinessToggleBtn", studio);
  if (readinessToggleBtn) {
    readinessToggleBtn.addEventListener("click", async () => {
      const prevDismissed = Boolean(state.readinessBarDismissed);
      const nextDismissed = !prevDismissed;
      try {
        await withBusy(nextDismissed ? "正在隐藏总览就绪状态条…" : "正在恢复总览就绪状态条…", async () => {
          if (typeof applyReadinessBarDismissed === "function") {
            await applyReadinessBarDismissed(nextDismissed, { persist: true });
          } else {
            state.readinessBarDismissed = nextDismissed;
            await apiPost("/ui-preferences/save", { readiness_bar_dismissed: nextDismissed });
          }
        });
        if (typeof syncAppearanceReadinessControls === "function") {
          syncAppearanceReadinessControls(studio);
        }
        toast(nextDismissed ? "已隐藏总览就绪状态条，可随时在此或 Ctrl+K 中恢复" : "已恢复总览就绪状态条", "ok");
      } catch (error) {
        if (typeof applyReadinessBarDismissed === "function") {
          applyReadinessBarDismissed(prevDismissed, { persist: false });
        } else {
          state.readinessBarDismissed = prevDismissed;
        }
        if (typeof syncAppearanceReadinessControls === "function") {
          syncAppearanceReadinessControls(studio);
        }
        toast("保存状态条偏好失败：" + ((error && error.message) || "请稍后重试"), "bad");
      }
    });
  }
  const restartTourBtn = $("#studioRestartTourBtn", studio);
  if (restartTourBtn) {
    restartTourBtn.addEventListener("click", () => {
      if (typeof launchOverviewTour === "function") {
        void launchOverviewTour();
      }
    });
  }

  // 自定义 CSS 实时预览 / 保存 / 清空
  const cssInput = $("#studioCustomCssInput", studio);
  const cssStat = $("#studioCssStat", studio);
  const updateCssStat = (raw) => {
    if (!cssStat) return;
    const cleaned = studioSanitizeCss(raw);
    const trimmed = String(raw || "").trim();
    const stripped = trimmed && cleaned !== trimmed;
    cssStat.textContent =
      "字数 " + fmtInt(cleaned.length) + " / 16,384" + (stripped ? " · 已自动过滤受限语法（如 @import / javascript: / expression()）" : " · 实时预览生效");
  };
  if (cssInput) {
    cssInput.addEventListener("input", () => {
      const raw = cssInput.value || "";
      if (typeof applyCustomCss === "function") applyCustomCss(raw, { persist: false });
      else state.customCss = studioSanitizeCss(raw);
      updateCssStat(raw);
    });
  }
  const saveCssBtn = $("#studioSaveCssBtn", studio);
  if (saveCssBtn) {
    saveCssBtn.addEventListener("click", async () => {
      const raw = cssInput ? cssInput.value : "";
      const cleaned = studioSanitizeCss(raw);
      if (cssInput && cleaned !== raw.trim()) cssInput.value = cleaned;
      updateCssStat(cleaned);
      try {
        await withBusy("正在保存自定义 CSS…", async () => {
          if (typeof applyCustomCss === "function") {
            await applyCustomCss(cleaned, { persist: true });
          } else {
            state.customCss = cleaned;
            await apiPost("/ui-preferences/save", { custom_css: cleaned });
          }
        });
        toast(cleaned ? "自定义 CSS 已保存并同步至全部面板" : "自定义 CSS 已清空并保存", "ok");
      } catch (error) {
        toast("保存自定义 CSS 失败：" + ((error && error.message) || "请稍后重试"), "error");
      }
    });
  }
  const clearCssBtn = $("#studioClearCssBtn", studio);
  if (clearCssBtn) {
    clearCssBtn.addEventListener("click", async () => {
      const prevCss = state.customCss || "";
      try {
        await withBusy("正在清空自定义 CSS…", async () => {
          if (typeof applyCustomCss === "function") {
            await applyCustomCss("", { persist: true });
          } else {
            state.customCss = "";
            await apiPost("/ui-preferences/save", { custom_css: "" });
          }
        });
        if (cssInput) cssInput.value = "";
        updateCssStat("");
        toast("已清空自定义 CSS", "ok");
      } catch (error) {
        if (typeof applyCustomCss === "function") applyCustomCss(prevCss, { persist: false });
        else state.customCss = prevCss;
        toast("清空自定义 CSS 失败：" + ((error && error.message) || "请稍后重试"), "error");
      }
    });
  }

  // 主题配置导出 / 导入
  const exportBtn = $("#studioExportBtn", studio);
  if (exportBtn) {
    exportBtn.addEventListener("click", () => {
      const bundle = buildAppearanceExportBundle(node);
      const serialized = JSON.stringify(bundle, null, 2) + "\n";
      const ok = typeof downloadTextFile === "function"
        ? downloadTextFile("memory-companion-appearance.json", serialized, "application/json;charset=utf-8")
        : false;
      toast(ok ? "已导出主题配置文件（JSON）" : "主题配置 JSON 已复制到剪贴板", "ok");
    });
  }

  const applyImportedJson = async (rawText) => {
    let parsed = null;
    try {
      parsed = JSON.parse(String(rawText || ""));
    } catch (error) {
      toast("主题配置 JSON 格式无效，请检查后重试", "error");
      return;
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      toast("主题配置必须是 JSON 对象", "error");
      return;
    }
    const nextTheme = parsed.theme === "light" ? "light" : parsed.theme === "dark" ? "dark" : "";
    const nextDensity = parsed.density === "compact" ? "compact" : parsed.density === "comfortable" ? "comfortable" : "";
    const hasCss = typeof parsed.custom_css === "string";
    const safeCss = hasCss ? studioSanitizeCss(parsed.custom_css) : null;
    const rawPalette = compact(parsed.palette).toLowerCase();
    const rawPaletteName = compact(parsed.palette_name);
    const paletteEntry = STUDIO_PALETTE_LIST.find((p) => p.key === rawPalette || p.name === rawPaletteName) || null;
    if (!nextTheme && !nextDensity && !hasCss && !paletteEntry) {
      toast("未检测到可导入的主题、配色、密度或自定义 CSS 字段", "warn");
      return;
    }
    try {
      await withBusy("正在导入并应用主题配置…", async () => {
        const prefPayload = {};
        if (nextTheme) prefPayload.dark_mode = nextTheme === "dark";
        if (nextDensity) prefPayload.density = nextDensity;
        if (safeCss !== null) prefPayload.custom_css = safeCss;
        if (Object.keys(prefPayload).length) {
          await apiPost("/ui-preferences/save", prefPayload);
        }
        if (paletteEntry) {
          await apiPost("/config/module/update", { module: "appearance", values: { theme: paletteEntry.name } });
        }
        if (nextTheme) {
          if (typeof applyTheme === "function") applyTheme(nextTheme, { persist: false });
          else state.theme = nextTheme;
        }
        if (nextDensity) {
          if (typeof applyDensity === "function") applyDensity(nextDensity, { persist: false });
          else state.density = nextDensity;
          syncDensityBtns(nextDensity);
        }
        if (safeCss !== null) {
          if (typeof applyCustomCss === "function") applyCustomCss(safeCss, { persist: false });
          else state.customCss = safeCss;
          if (cssInput) cssInput.value = safeCss;
          updateCssStat(safeCss);
        }
        if (paletteEntry) {
          if (typeof applyPalette === "function") applyPalette(paletteEntry.key);
          if (themeSelect) themeSelect.value = paletteEntry.name;
          syncPaletteChips(paletteEntry.name);
        }
      });
      toast("主题配置已导入并生效", "ok");
    } catch (error) {
      toast("导入主题配置失败：" + ((error && error.message) || "请检查权限或网络连接"), "error");
    }
  };

  const fileInput = $("#studioImportFileInput", studio);
  const fileBtn = $("#studioImportFileBtn", studio);
  if (fileBtn && fileInput) {
    fileBtn.addEventListener("click", () => fileInput.click());
    fileInput.addEventListener("change", () => {
      const file = fileInput.files && fileInput.files[0];
      if (!file) return;
      if (file.size > 65536) {
        toast("主题配置文件过大（上限 64 KB）", "error");
        fileInput.value = "";
        return;
      }
      const reader = new FileReader();
      reader.onload = () => {
        void applyImportedJson(reader.result);
        fileInput.value = "";
      };
      reader.onerror = () => {
        toast("读取文件失败", "error");
        fileInput.value = "";
      };
      reader.readAsText(file, "utf-8");
    });
  }

  const pasteBox = $("#studioImportBox", studio);
  const togglePasteBtn = $("#studioTogglePasteBtn", studio);
  const cancelPasteBtn = $("#studioCancelImportBtn", studio);
  const applyPasteBtn = $("#studioApplyImportBtn", studio);
  const pasteArea = $("#studioImportTextarea", studio);
  if (togglePasteBtn && pasteBox) {
    togglePasteBtn.addEventListener("click", () => {
      pasteBox.hidden = !pasteBox.hidden;
      if (!pasteBox.hidden && pasteArea && typeof pasteArea.focus === "function") pasteArea.focus();
    });
  }
  if (cancelPasteBtn && pasteBox) {
    cancelPasteBtn.addEventListener("click", () => { pasteBox.hidden = true; });
  }
  if (applyPasteBtn && pasteArea) {
    applyPasteBtn.addEventListener("click", async () => {
      await applyImportedJson(pasteArea.value);
      if (pasteBox) pasteBox.hidden = true;
    });
  }

  // 处理 Ctrl+K 直达外观工坊子区或全局主题按钮（如 #themeToggle）的滚动与呼吸高亮
  const pendingFocus = state.pendingViewFocus;
  if (pendingFocus && compact(pendingFocus.viewId) === "config") {
    const focusTarget = compact(pendingFocus.target);
    state.pendingViewFocus = null;
    const targetEl = resolveSearchFocusTarget(focusTarget, studio, {
      studioAttr: true,
      secondaryScope: node,
      fallbackEl: studio,
    });
    if (targetEl) {
      focusSettledSearchTarget(targetEl, {
        block: "center",
        highlight: true,
        focusInteractive: targetEl !== studio,
      });
    }
  }
}

function bindSmoothDetails(rootNode) {
  $$("details.config-advanced", rootNode).forEach((details) => {
    const summary = details.querySelector(":scope > summary") || details.querySelector("summary");
    const body = details.querySelector(":scope > .config-advanced-body") || details.querySelector(".config-advanced-body");
    if (!summary || !body) return;
    let animTimer = 0;
    let animToken = 0;

    const clearInline = () => {
      body.style.height = "";
      body.style.opacity = "";
      body.style.overflow = "";
      body.style.transition = "";
      details.classList.remove("is-animating", "is-closing");
    };

    details.__cancelSmoothAnim = () => {
      animToken += 1;
      window.clearTimeout(animTimer);
      animTimer = 0;
      clearInline();
    };

    const renderedHeight = () => {
      const rect = typeof body.getBoundingClientRect === "function" ? body.getBoundingClientRect() : null;
      const h = rect && Number.isFinite(rect.height) ? rect.height : Number(body.offsetHeight);
      return Number.isFinite(h) && h > 0 ? h : 0;
    };

    summary.addEventListener("click", (event) => {
      if (prefersReducedMotion()) return;
      event.preventDefault();
      animToken += 1;
      const token = animToken;
      window.clearTimeout(animTimer);
      animTimer = 0;

      const shouldOpen = !details.open || details.classList.contains("is-closing");
      if (shouldOpen) {
        const wasOpen = Boolean(details.open);
        const startHeight = wasOpen ? renderedHeight() : 0;
        details.open = true;
        details.classList.remove("is-closing");
        details.classList.add("is-animating");
        body.style.transition = "none";
        body.style.overflow = "hidden";
        body.style.height = startHeight + "px";
        if (!wasOpen) body.style.opacity = "0";
        void body.offsetHeight;
        const targetHeight = body.scrollHeight;
        body.style.transition = "height 0.24s cubic-bezier(0.22, 1, 0.36, 1), opacity 0.2s cubic-bezier(0.22, 1, 0.36, 1)";
        body.style.height = targetHeight + "px";
        body.style.opacity = "1";
        animTimer = window.setTimeout(() => {
          if (token !== animToken) return;
          animTimer = 0;
          clearInline();
        }, 260);
      } else {
        const startHeight = renderedHeight() || body.scrollHeight;
        details.classList.add("is-animating", "is-closing");
        body.style.transition = "none";
        body.style.overflow = "hidden";
        body.style.height = startHeight + "px";
        body.style.opacity = "1";
        void body.offsetHeight;
        body.style.transition = "height 0.18s cubic-bezier(0.4, 0, 1, 1), opacity 0.15s cubic-bezier(0.4, 0, 1, 1)";
        body.style.height = "0px";
        body.style.opacity = "0";
        animTimer = window.setTimeout(() => {
          if (token !== animToken) return;
          animTimer = 0;
          details.open = false;
          clearInline();
        }, 190);
      }
    });
  });
}

/* ============================================================
   全局配置搜索（Ctrl+K / Cmd+K / / 快捷键 + 侧栏入口）
   ============================================================ */
const configSearchState = {
  open: false,
  query: "",
  scope: "all", // "all" | "config" | "memory" | "person" | "atlas"
  selectedIndex: 0,
  loading: false,
  error: "",
  schemaRef: null,
  registryVersion: -1,
  viewSignature: "",
  moduleCount: 0,
  fieldCount: 0,
  catalog: [],
  index: null,
  hits: [],
  pendingTarget: null,
  hitTimer: 0,
  closeTimer: 0,
  debounceTimer: 0,
  federatedTimer: 0,
  federatedLoading: false,
  federatedQuery: "",
  federatedError: "",
  federatedGuard: null,
  federated: { memories: [], people: [], nodes: [], mode: "", exact_id_hit: false },
  serverCatalog: null,
  serverCatalogPromise: null,
  renderPending: false,
  composing: false,
  imeState: { composing: false, lastCompositionEndAt: 0 },
  lastPointerX: null,
  lastPointerY: null,
  lastKeyboardNavAt: 0,
  jumpToken: 0,
  lastFocus: null,
  fetchPromise: null,
  initialized: false,
};

const CONFIG_SEARCH_SCOPES = [
  { id: "all", label: "全部" },
  { id: "config", label: "配置与设置" },
  { id: "memory", label: "记忆内容" },
  { id: "person", label: "人物" },
  { id: "atlas", label: "星图节点" },
];

const CONFIG_SEARCH_QUICK_CHIPS = [
  "记忆星图",
  "性能调优",
  "一键瘦身",
  "闲聊跳过",
  "私聊画像敏感度",
  "星图默认设置",
  "深色模式",
  "合并历史来源",
  "提示词模板管理",
  "批量操作",
  "外观工坊",
  "向量存储精度",
  "跨群衔接",
  "拟人化记忆",
  "记得这个人",
  "配色主题",
  "总结模型",
  "待复核",
  "旧版记忆迁移",
];

const ATLAS_CONTEXT_QUICK_CHIPS = [
  "星图默认设置",
  "星图默认配色",
  "星图默认维度",
  "星云底雾",
  "时光轴回放",
  "记忆明信片",
  "星图性能",
  "深色模式",
];

function getConfigSearchFederatedGuard() {
  if (configSearchState.federatedGuard) return configSearchState.federatedGuard;
  if (typeof createLatestRequestGuard === "function") {
    configSearchState.federatedGuard = createLatestRequestGuard();
    return configSearchState.federatedGuard;
  }
  let seq = 0;
  let ctrl = null;
  configSearchState.federatedGuard = {
    next() {
      seq += 1;
      if (ctrl) { try { ctrl.abort(); } catch (_) {} }
      ctrl = typeof AbortController === "function" ? new AbortController() : null;
      return { seq, signal: ctrl ? ctrl.signal : undefined };
    },
    isCurrent(ticket) { return Boolean(ticket && ticket.seq === seq); },
    abort() {
      seq += 1;
      if (ctrl) { try { ctrl.abort(); } catch (_) {} ctrl = null; }
    },
  };
  return configSearchState.federatedGuard;
}

// 与 search-engine.js 共用单一性能调优参数别名表
const PERFORMANCE_TUNING_PARAM_ALIASES =
  (typeof window !== "undefined" &&
    window &&
    window.MemorySearchEngine &&
    window.MemorySearchEngine.PANEL_PERF_PARAM_ALIASES) ||
  {};

function mergeSearchAliases(base, extra) {
  const out = [];
  const seen = new Set();
  const sources = [base, extra];
  for (let s = 0; s < sources.length; s += 1) {
    const arr = sources[s];
    if (!Array.isArray(arr)) continue;
    for (let i = 0; i < arr.length; i += 1) {
      const val = compact(arr[i]);
      if (!val) continue;
      const low = val.toLowerCase();
      if (seen.has(low)) continue;
      seen.add(low);
      out.push(val);
    }
  }
  return out;
}

function getSharedPanelSearchEntries() {
  const engine = typeof window !== "undefined" && window ? window.MemorySearchEngine : null;
  if (engine && typeof engine.getPanelSearchEntries === "function") {
    return engine.getPanelSearchEntries();
  }
  if (engine && Array.isArray(engine.PANEL_NAV_ENTRIES)) {
    return engine.PANEL_NAV_ENTRIES.slice();
  }
  return [];
}

function getSharedSearchRegistryVersion() {
  const engine = typeof window !== "undefined" && window ? window.MemorySearchEngine : null;
  if (engine && typeof engine.getPanelSearchRegistryVersion === "function") {
    return engine.getPanelSearchRegistryVersion();
  }
  return 0;
}

function collectLiveNavViewSignature() {
  const navPart = Array.isArray(NAV)
    ? NAV.map((g) => (g && g.id ? g.id : "") + ":" + (Array.isArray(g && g.views) ? g.views.join(",") : "")).join(";")
    : "";
  const viewPart = VIEWS && typeof VIEWS === "object"
    ? Object.keys(VIEWS)
        .map((id) => {
          const vw = VIEWS[id];
          return id + (vw && vw.hidden ? "!" : "") + ":" + compact(vw && (vw.title || vw.navLabel));
        })
        .join("|")
    : "";
  return navPart + "##" + viewPart;
}

// 单一真相源：从 search-engine.js 读取核心星图条目，零重复硬编码
const ATLAS_SEARCH_ENTRIES =
  typeof window !== "undefined" &&
  window &&
  window.MemorySearchEngine &&
  typeof window.MemorySearchEngine.getAtlasSearchEntries === "function"
    ? window.MemorySearchEngine.getAtlasSearchEntries({ includePerf: false })
    : [];

function registerAtlasPanelSearchEntries(entries) {
  if (typeof window === "undefined" || !Array.isArray(entries) || !entries.length) return;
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
    try { window.MemorySearchEngine.registerPanelSearchEntries(entries); } catch (error) { /* 忽略注册异常 */ }
  } else if (typeof window.registerPanelSearchEntries === "function") {
    try { window.registerPanelSearchEntries(entries); } catch (error) { /* 忽略注册异常 */ }
  }
}

registerAtlasPanelSearchEntries(ATLAS_SEARCH_ENTRIES);

function isMacPlatform() {
  try {
    const p = (navigator && (navigator.platform || navigator.userAgent)) || "";
    return /mac|iphone|ipad|ipod/i.test(p);
  } catch (error) {
    return false;
  }
}

function shortcutBadgeText() {
  return isMacPlatform() ? "⌘ K" : "Ctrl K";
}

function isEditableElement(target) {
  if (!target || typeof target !== "object") return false;
  const tag = String(target.tagName || "").toUpperCase();
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (target.isContentEditable) return true;
  return false;
}

function appImeNowMs() {
  return typeof performance !== "undefined" && typeof performance.now === "function"
    ? performance.now()
    : Date.now();
}

function createAppImeState() {
  const engine = typeof window !== "undefined" && window ? window.MemorySearchEngine : null;
  if (engine && typeof engine.createImeState === "function") return engine.createImeState();
  return { composing: false, lastCompositionEndAt: 0 };
}

function markAppImeStart(imeState) {
  const engine = typeof window !== "undefined" && window ? window.MemorySearchEngine : null;
  if (engine && typeof engine.markImeCompositionStart === "function") return engine.markImeCompositionStart(imeState);
  if (imeState && typeof imeState === "object") imeState.composing = true;
}

function markAppImeEnd(imeState) {
  const engine = typeof window !== "undefined" && window ? window.MemorySearchEngine : null;
  if (engine && typeof engine.markImeCompositionEnd === "function") return engine.markImeCompositionEnd(imeState);
  if (imeState && typeof imeState === "object") {
    imeState.composing = false;
    imeState.lastCompositionEndAt = appImeNowMs();
  }
}

function isImeComposing(event, stateOrFlag) {
  const engine = typeof window !== "undefined" && window ? window.MemorySearchEngine : null;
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
      if (appImeNowMs() - stateOrFlag.lastCompositionEndAt <= 80) {
        return true;
      }
      stateOrFlag.lastCompositionEndAt = 0;
    } else if (key) {
      stateOrFlag.lastCompositionEndAt = 0;
    }
  }
  return false;
}

function stopEventPropagation(event, immediate) {
  if (!event) return;
  if (typeof event.stopPropagation === "function") event.stopPropagation();
  if (immediate && typeof event.stopImmediatePropagation === "function") event.stopImmediatePropagation();
}

function buildConfigSearchCatalog(data) {
  const schema = (data && data.schema) || {};
  const guard = protectedConfigSets(data);
  const engine = typeof window !== "undefined" && window ? window.MemorySearchEngine : null;
  const commonCache = new Map();
  const isCommonField = (moduleId, fieldKey, itemsObj) => {
    let set = commonCache.get(moduleId);
    if (!set) {
      set = new Set(orderedCommonKeys(moduleId, itemsObj || {}));
      commonCache.set(moduleId, set);
    }
    return set.has(fieldKey);
  };

  let catalog;
  let moduleCount;
  let fieldCount;
  let viewEntryMap;
  let extraEntryMap;

  if (engine && typeof engine.buildUnifiedSearchCatalog === "function") {
    const unified = engine.buildUnifiedSearchCatalog({
      schema,
      moduleLabels: MODULE_LABELS,
      perfParamAliases: PERFORMANCE_TUNING_PARAM_ALIASES,
      optionLabels: CONFIG_OPTION_LABELS,
      choiceCards: CONFIG_CHOICE_CARDS,
      isCommonField,
      isLockedField: (moduleId, fieldKey) => isProtectedConfigKey(guard, moduleId, fieldKey),
      sharedEntries: getSharedPanelSearchEntries(),
      includeSharedInCatalog: false,
    });
    catalog = unified.catalog;
    moduleCount = unified.moduleCount;
    fieldCount = unified.fieldCount;
    viewEntryMap = unified.viewEntryMap;
    extraEntryMap = unified.extraEntryMap;
  } else {
    catalog = [];
    const moduleIds = Object.keys(schema);
    moduleCount = moduleIds.length;
    fieldCount = 0;
    viewEntryMap = new Map();
    extraEntryMap = new Map();
    for (let m = 0; m < moduleIds.length; m += 1) {
      const moduleId = moduleIds[m];
      const modSchema = schema[moduleId] || {};
      if (modSchema.invisible === true) continue;
      const modLabel = moduleLabel(moduleId, modSchema);
      const items = visibleSchemaItems(modSchema);
      const fieldKeys = Object.keys(items);
      catalog.push({
        kind: "module",
        moduleId,
        moduleLabel: modLabel,
        fieldKey: "",
        title: modLabel,
        group: "模块配置",
        desc: moduleSubtitle(moduleId, modSchema) || ("包含 " + fieldKeys.length + " 个配置项"),
        key: moduleId,
        aliases: [moduleId],
        fieldCount: fieldKeys.length,
        isAdvanced: false,
        locked: false,
        priority: 22,
      });
      for (let f = 0; f < fieldKeys.length; f += 1) {
        const fieldKey = fieldKeys[f];
        const item = items[fieldKey] || {};
        fieldCount += 1;
        const fullKey = moduleId + "." + fieldKey;
        catalog.push({
          kind: "field",
          moduleId,
          moduleLabel: modLabel,
          fieldKey,
          perfParamKey: PERFORMANCE_TUNING_PARAM_ALIASES[fullKey] ? fullKey : "",
          title: compact(item.description) || fieldKey,
          group: modLabel,
          desc: compact(item.hint),
          key: fullKey,
          aliases: [moduleId, fieldKey, fullKey],
          isAdvanced: !isCommonField(moduleId, fieldKey, items),
          locked: isProtectedConfigKey(guard, moduleId, fieldKey),
          priority: 12,
        });
      }
    }
  }

  // 2) 自动收割全部已注册的侧栏 NAV、defineView(VIEWS) 以及侧栏 DOM 视图（含 config 及任意新增扩展视图）
  //    确保即便未来新功能未手工写进注册表，在控制台 Ctrl+K 中也 100% 立即可搜。
  function upsertLiveViewEntry(viewId, groupLabel, viewObj, domLabel) {
    const vid = compact(viewId);
    if (!vid) return;
    if (viewObj && viewObj.hidden) {
      viewEntryMap.delete(vid);
      return;
    }
    const liveTitle = compact(viewObj && (viewObj.title || viewObj.navLabel)) || compact(domLabel);
    const liveDesc = compact(viewObj && viewObj.hint);
    const liveGroup = groupLabel ? "面板视图 · " + groupLabel : "";
    const liveAliases = mergeSearchAliases(
      [
        groupLabel || "",
        compact(viewObj && viewObj.navLabel),
        compact(viewObj && viewObj.title),
        compact(viewObj && viewObj.eyebrow),
        compact(domLabel),
        vid,
      ],
      (Array.isArray(viewObj && viewObj.aliases) ? viewObj.aliases : []).concat(
        Array.isArray(viewObj && viewObj.searchAliases) ? viewObj.searchAliases : []
      )
    );

    if (viewEntryMap.has(vid)) {
      const existing = viewEntryMap.get(vid);
      if (liveTitle) existing.title = liveTitle;
      if (liveDesc) existing.desc = liveDesc;
      if (liveGroup) {
        existing.group = liveGroup;
        existing.moduleLabel = groupLabel;
      }
      existing.aliases = mergeSearchAliases(existing.aliases, liveAliases);
    } else {
      viewEntryMap.set(vid, {
        kind: "view",
        href: "",
        viewId: vid,
        focusTarget: "",
        queryParams: null,
        moduleId: "",
        moduleLabel: groupLabel || "面板视图",
        fieldKey: "",
        title: liveTitle || vid,
        group: liveGroup || "面板视图",
        desc: liveDesc,
        key: vid,
        aliases: liveAliases,
        isAdvanced: false,
        locked: false,
        priority: -4,
      });
    }

    if (viewObj && Array.isArray(viewObj.searchEntries)) {
      for (let e = 0; e < viewObj.searchEntries.length; e += 1) {
        const sub = viewObj.searchEntries[e];
        if (!sub || !sub.title) continue;
        const subKind = sub.kind || "action";
        const subKey = compact(sub.key) || vid + "." + e;
        extraEntryMap.set(subKind + ":" + subKey, {
          kind: subKind,
          href: sub.href || "",
          viewId: compact(sub.viewId || sub.view) || vid,
          focusTarget: compact(sub.focusTarget || sub.focus),
          queryParams: sub.queryParams && typeof sub.queryParams === "object" ? Object.assign({}, sub.queryParams) : null,
          moduleId: "",
          moduleLabel: sub.group || (groupLabel ? "快捷入口 · " + groupLabel : "快捷入口"),
          fieldKey: "",
          title: sub.title,
          group: sub.group || (groupLabel ? "快捷入口 · " + groupLabel : "快捷入口"),
          desc: compact(sub.desc || sub.hint),
          key: subKey,
          aliases: mergeSearchAliases(Array.isArray(sub.aliases) ? sub.aliases : [], [vid]),
          isAdvanced: false,
          locked: false,
          priority: sub.priority != null ? sub.priority : 10,
        });
      }
    }
  }

  const navGroupByView = new Map();
  if (Array.isArray(NAV)) {
    for (let g = 0; g < NAV.length; g += 1) {
      const group = NAV[g];
      if (!group || !Array.isArray(group.views)) continue;
      for (let v = 0; v < group.views.length; v += 1) {
        const viewId = group.views[v];
        navGroupByView.set(viewId, group.label || "");
        upsertLiveViewEntry(viewId, group.label || "", VIEWS[viewId], "");
      }
    }
  }

  if (VIEWS && typeof VIEWS === "object") {
    const definedIds = Object.keys(VIEWS);
    for (let i = 0; i < definedIds.length; i += 1) {
      const viewId = definedIds[i];
      if (!navGroupByView.has(viewId)) {
        upsertLiveViewEntry(viewId, "", VIEWS[viewId], "");
      }
    }
  }

  if (typeof document !== "undefined" && document && typeof document.querySelectorAll === "function") {
    try {
      const domNavItems = document.querySelectorAll("#railNav [data-view], #railNav [data-v], .nav-item[data-v], .nav-sub[data-v]");
      for (let i = 0; i < domNavItems.length; i += 1) {
        const node = domNavItems[i];
        if (!node) continue;
        const vid = compact(
          (node.dataset && (node.dataset.view || node.dataset.v)) ||
            (typeof node.getAttribute === "function" && (node.getAttribute("data-view") || node.getAttribute("data-v")))
        );
        if (!vid || viewEntryMap.has(vid)) continue;
        const label = compact(
          node.textContent || (typeof node.getAttribute === "function" && node.getAttribute("title"))
        );
        upsertLiveViewEntry(vid, navGroupByView.get(vid) || "", VIEWS[vid], label);
      }
    } catch (error) { /* 忽略精简 DOM 环境 */ }
  }

  extraEntryMap.forEach((item) => catalog.push(item));
  viewEntryMap.forEach((item) => catalog.push(item));

  return { catalog, moduleCount, fieldCount };
}

function ensureConfigSearchIndex() {
  const data = state.configSchema;
  const hasSchema = Boolean(data && data.schema);
  const schemaMarker = hasSchema ? data : "__static_only__";
  const regVersion = getSharedSearchRegistryVersion();
  const viewSig = collectLiveNavViewSignature();
  if (
    configSearchState.schemaRef === schemaMarker &&
    configSearchState.registryVersion === regVersion &&
    configSearchState.viewSignature === viewSig &&
    configSearchState.index
  ) {
    return configSearchState.index;
  }
  const built = buildConfigSearchCatalog(hasSchema ? data : { schema: {} });
  configSearchState.schemaRef = schemaMarker;
  configSearchState.registryVersion = regVersion;
  configSearchState.viewSignature = viewSig;
  configSearchState.catalog = built.catalog;
  configSearchState.moduleCount = built.moduleCount;
  configSearchState.fieldCount = built.fieldCount;
  const engine = window.MemorySearchEngine;
  if (engine && typeof engine.prepare === "function") {
    configSearchState.index = engine.prepare(built.catalog, {
      getTitle: (it) => it.title,
      getDesc: (it) => it.desc,
      getKey: (it) => it.key,
      getGroup: (it) => it.group,
      getAliases: (it) => it.aliases,
      getPriority: (it) => it.priority,
    });
  } else {
    configSearchState.index = { fallback: true, items: built.catalog };
  }
  return configSearchState.index;
}

function runConfigSearchQuery(rawQuery, options) {
  const engine = typeof window !== "undefined" && window ? window.MemorySearchEngine : null;
  const parsed =
    engine && typeof engine.parseQueryPrefix === "function"
      ? engine.parseQueryPrefix(rawQuery)
      : { scope: "all", prefix: "", term: compact(rawQuery), raw: compact(rawQuery) };
  const query = compact(parsed.term);
  const index = ensureConfigSearchIndex();
  if (!query || !index) return [];
  let rawHits = [];
  if (engine && typeof engine.search === "function" && !index.fallback) {
    rawHits = engine.search(index, query, { limit: 36 });
  } else {
    const lower = query.toLowerCase();
    rawHits = (index.items || [])
      .filter((it) => {
        const hay = [it.group, it.title, it.key, it.desc].concat(it.aliases || []).join(" ").toLowerCase();
        return hay.includes(lower);
      })
      .slice(0, 36)
      .map((item) => ({ item, score: 100, matchKind: "exact", reason: "", matchedAlias: "", matchedTerms: [query] }));
  }
  if (engine && typeof engine.deduplicateSearchHits === "function") {
    rawHits = engine.deduplicateSearchHits(rawHits, query);
  }
  const activeScope = (options && options.scope) || parsed.scope || "all";
  if (parsed.prefix === ">") {
    return rawHits.filter((h) => h.item && (h.item.kind === "action" || h.item.kind === "view" || h.item.kind === "page"));
  }
  if (parsed.prefix === "?" || activeScope === "config") {
    return rawHits.filter((h) => h.item && (h.item.kind === "field" || h.item.kind === "module" || h.item.atlasDefaultKey || h.item.perfParamKey || h.item.inlineControl));
  }
  if (activeScope === "atlas") {
    return rawHits.filter((h) => h.item && (h.item.viewId === "atlas" || h.item.moduleId === "atlas" || String(h.item.key || "").startsWith("atlas")));
  }
  return rawHits;
}

function resolveEffectiveSearchContext(rawQuery) {
  const engine = typeof window !== "undefined" && window ? window.MemorySearchEngine : null;
  const parsed =
    engine && typeof engine.parseQueryPrefix === "function"
      ? engine.parseQueryPrefix(rawQuery)
      : { scope: "all", prefix: "", term: compact(rawQuery), raw: compact(rawQuery) };
  let effectiveScope = configSearchState.scope || "all";
  if (parsed.prefix === "#") effectiveScope = "memory";
  else if (parsed.prefix === "@") effectiveScope = "person";
  else if (parsed.prefix === ">" || parsed.prefix === "?") effectiveScope = "config";
  return {
    prefix: parsed.prefix,
    term: compact(parsed.term),
    raw: compact(rawQuery),
    scope: effectiveScope,
  };
}

function resetFederatedSearchState() {
  window.clearTimeout(configSearchState.federatedTimer);
  configSearchState.federatedTimer = 0;
  getConfigSearchFederatedGuard().abort();
  configSearchState.federatedLoading = false;
  configSearchState.federatedQuery = "";
  configSearchState.federatedError = "";
  configSearchState.federated = { memories: [], people: [], nodes: [], mode: "", exact_id_hit: false };
}

function scheduleFederatedSearch(rawQuery) {
  const ctx = resolveEffectiveSearchContext(rawQuery);
  window.clearTimeout(configSearchState.federatedTimer);
  configSearchState.federatedTimer = 0;
  if (!ctx.term || ctx.scope === "config" || ctx.prefix === ">" || ctx.prefix === "?") {
    resetFederatedSearchState();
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
  const reqSig = typesList + "::" + ctx.raw;
  if (configSearchState.federatedQuery === reqSig && !configSearchState.federatedLoading) return;

  configSearchState.federatedLoading = true;
  configSearchState.federatedTimer = window.setTimeout(async () => {
    configSearchState.federatedTimer = 0;
    if (!configSearchState.open) return;
    const guard = getConfigSearchFederatedGuard();
    const ticket = guard.next();
    try {
      const qParam = ctx.prefix === "#" ? "#" + ctx.term : ctx.term;
      const res = await apiGet(
        "/search/unified?q=" + encodeURIComponent(qParam) + "&types=" + encodeURIComponent(typesList) + "&limit=6",
        { signal: ticket.signal }
      );
      if (!guard.isCurrent(ticket) || !configSearchState.open) return;
      let people = Array.isArray(res && res.people) ? res.people.slice() : [];
      const pinyinPool = Array.isArray(res && res.people_pinyin_candidates) ? res.people_pinyin_candidates : [];
      const engine = typeof window !== "undefined" && window ? window.MemorySearchEngine : null;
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
        } catch (_) { /* ignore pinyin fallback errors */ }
      }
      configSearchState.federated = {
        memories: Array.isArray(res && res.memories) ? res.memories : [],
        people,
        nodes: Array.isArray(res && res.nodes) ? res.nodes : [],
        mode: compact(res && res.mode),
        exact_id_hit: Boolean(res && res.exact_id_hit),
      };
      configSearchState.federatedQuery = reqSig;
      configSearchState.federatedError = "";
      configSearchState.federatedLoading = false;
      renderConfigSearchResults();
    } catch (error) {
      if (isAbortError(error) || !guard.isCurrent(ticket)) return;
      configSearchState.federated = { memories: [], people: [], nodes: [], mode: "", exact_id_hit: false };
      configSearchState.federatedQuery = "";
      configSearchState.federatedError = compact(error && error.message) || "联邦搜索暂不可用";
      configSearchState.federatedLoading = false;
      if (configSearchState.open) renderConfigSearchResults();
    }
  }, 180);
}

function getInlineControlLabel(controlId) {
  if (controlId === "dark_mode") {
    return state.theme === "dark" ? "切至浅色" : "切至深色";
  }
  if (controlId === "density") {
    return state.density === "compact" ? "切至舒展" : "切至紧凑";
  }
  if (controlId === "readiness_bar") {
    return state.readinessBarDismissed ? "恢复显示" : "已显示";
  }
  if (controlId === "atlas_dim_mode") {
    const curDim =
      (state.uiPreferences && state.uiPreferences.atlas_defaults && state.uiPreferences.atlas_defaults.dim_mode) || "2d";
    return curDim === "3d" ? "默认改 2D" : "默认改 3D";
  }
  return "";
}

async function runInlineQuickControl(controlId) {
  if (controlId === "dark_mode") {
    const nextTheme = state.theme === "dark" ? "light" : "dark";
    if (typeof applyTheme === "function") applyTheme(nextTheme, { persist: true });
    else state.theme = nextTheme;
    toast("已切换为" + (nextTheme === "dark" ? "深色模式" : "护眼浅色模式"), "ok");
    renderConfigSearchResults();
    return;
  }
  if (controlId === "density") {
    const nextDensity = state.density === "compact" ? "comfortable" : "compact";
    if (typeof applyDensity === "function") applyDensity(nextDensity, { persist: true });
    else state.density = nextDensity;
    toast("已切换为" + (nextDensity === "compact" ? "紧凑密度" : "舒展密度"), "ok");
    renderConfigSearchResults();
    return;
  }
  if (controlId === "readiness_bar") {
    if (typeof applyReadinessBarDismissed === "function") {
      await Promise.resolve(applyReadinessBarDismissed(false, { persist: true })).catch(() => {});
    } else {
      state.readinessBarDismissed = false;
    }
    toast("总览就绪状态条已恢复显示", "ok");
    renderConfigSearchResults();
    return;
  }
  if (controlId === "atlas_dim_mode") {
    const curDim =
      (state.uiPreferences && state.uiPreferences.atlas_defaults && state.uiPreferences.atlas_defaults.dim_mode) || "2d";
    const nextDim = curDim === "3d" ? "2d" : "3d";
    try {
      const res = await apiPost("/ui-preferences/save", { atlas_defaults: { dim_mode: nextDim } });
      if (state.uiPreferences && typeof state.uiPreferences === "object") {
        state.uiPreferences.atlas_defaults = (res && res.atlas_defaults) || Object.assign({}, state.uiPreferences.atlas_defaults, { dim_mode: nextDim });
      }
      if (state.view === "atlas" && typeof activeAtlasController !== "undefined" && activeAtlasController && typeof activeAtlasController.applyIntent === "function") {
        activeAtlasController.applyIntent({ view: "atlas", dim: nextDim });
      }
      toast("已将星图启动默认维度设为 " + nextDim.toUpperCase(), "ok");
    } catch (error) {
      toast("保存星图默认维度失败：" + ((error && error.message) || error), "error");
    }
    renderConfigSearchResults();
  }
}

function highlightConfigText(text, matchedTerms) {
  const engine = window.MemorySearchEngine;
  if (engine && typeof engine.highlight === "function") {
    return engine.highlight(text, matchedTerms, { markClass: "cfg-search-mark" });
  }
  return esc(text);
}

async function ensureConfigSchemaLoaded() {
  if (!configSearchState.serverCatalog && !configSearchState.serverCatalogPromise) {
    configSearchState.serverCatalogPromise = apiGet("/ui-search-catalog")
      .then((cat) => {
        if (cat && typeof cat === "object") configSearchState.serverCatalog = cat;
        return cat;
      })
      .catch(() => null)
      .finally(() => {
        configSearchState.serverCatalogPromise = null;
      });
  }
  if (state.configSchema && state.configSchema.schema) return state.configSchema;
  if (!configSearchState.fetchPromise) {
    configSearchState.loading = true;
    configSearchState.error = "";
    renderConfigSearchResults();
    configSearchState.fetchPromise = apiGet("/config/schema")
      .then((result) => {
        state.configSchema = result;
        configSearchState.error = "";
        return result;
      })
      .catch((error) => {
        configSearchState.error = (error && error.message) || "配置索引加载失败";
        return null;
      })
      .finally(() => {
        configSearchState.loading = false;
        configSearchState.fetchPromise = null;
        if (configSearchState.open) renderConfigSearchResults();
      });
  }
  return configSearchState.fetchPromise;
}

function scheduleConfigSearchRender(delayMs) {
  window.clearTimeout(configSearchState.debounceTimer);
  configSearchState.debounceTimer = 0;
  configSearchState.renderPending = true;
  const ms = Number.isFinite(delayMs) ? Math.max(0, delayMs) : 90;
  if (ms === 0) {
    configSearchState.renderPending = false;
    renderConfigSearchResults();
    return;
  }
  configSearchState.debounceTimer = window.setTimeout(() => {
    configSearchState.debounceTimer = 0;
    configSearchState.renderPending = false;
    if (configSearchState.open) renderConfigSearchResults();
  }, ms);
}

function flushConfigSearchRender() {
  if (!configSearchState.renderPending && !configSearchState.debounceTimer) return;
  window.clearTimeout(configSearchState.debounceTimer);
  configSearchState.debounceTimer = 0;
  configSearchState.renderPending = false;
  renderConfigSearchResults();
}

function ensureConfigSearchModal() {
  let modal = $("#configSearchModal");
  if (modal) return modal;
  modal = document.createElement("div");
  modal.id = "configSearchModal";
  modal.className = "cfg-search-overlay";
  modal.hidden = true;
  const scopePillsHtml = CONFIG_SEARCH_SCOPES.map(
    (sc) =>
      '<button type="button" class="cfg-search-scope-pill' + (sc.id === "all" ? " is-active" : "") + '" data-search-scope="' + esc(sc.id) + '" role="tab" aria-selected="' + (sc.id === "all" ? "true" : "false") + '">' + esc(sc.label) + "</button>"
  ).join("");
  modal.innerHTML =
    '<div class="cfg-search-dialog" role="dialog" aria-modal="true" aria-labelledby="cfgSearchTitle">' +
      '<div class="cfg-search-head">' +
        '<span class="cfg-search-icon" aria-hidden="true">' +
          '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">' +
            '<circle cx="7.2" cy="7.2" r="4.5"/><path d="M10.6 10.6L14 14"/>' +
          "</svg>" +
        "</span>" +
        '<input id="configSearchInput" class="cfg-search-input" type="search" role="combobox" aria-autocomplete="list" aria-expanded="true" aria-controls="configSearchBody" placeholder="搜配置、星图设置、页面，或直接搜记忆 / #ID / @人名（支持拼音与同义词）" autocomplete="off" spellcheck="false" aria-label="全站统一双模态搜索" />' +
        '<button type="button" class="cfg-search-clear" id="configSearchClear" aria-label="清空搜索" hidden>×</button>' +
        '<span class="cfg-search-count" id="configSearchCount"></span>' +
        '<button type="button" class="cfg-search-esc" id="configSearchClose" aria-label="关闭搜索">Esc</button>' +
      "</div>" +
      '<div class="cfg-search-scopes" id="configSearchScopes" role="tablist" aria-label="搜索范围">' +
        scopePillsHtml +
        '<span class="cfg-search-prefix-hint">#ID · @人名 · &gt;动作 · ?配置</span>' +
      "</div>" +
      '<span id="cfgSearchTitle" class="sr-only">全站统一双模态搜索</span>' +
      '<div class="cfg-search-body" id="configSearchBody" role="listbox" aria-label="搜索结果"></div>' +
      '<div class="cfg-search-foot">' +
        '<span><kbd>↑</kbd><kbd>↓</kbd> 选择</span>' +
        '<span><kbd>Tab</kbd> 切范围</span>' +
        '<span><kbd>Enter</kbd> 执行/详情</span>' +
        '<span><kbd>Alt+Enter</kbd> 星图飞镜</span>' +
        '<span class="cfg-search-foot-right">双模态：0ms 配置 + 实时记忆/人物/星图</span>' +
      "</div>" +
    "</div>";

  modal.addEventListener("click", (event) => {
    if (event.target === modal) {
      closeConfigSearch();
      return;
    }
    const inlineBtn = event.target.closest("[data-inline-control]");
    if (inlineBtn) {
      event.preventDefault();
      event.stopPropagation();
      runInlineQuickControl(inlineBtn.dataset.inlineControl);
      return;
    }
    const flyBtn = event.target.closest("[data-search-atlas-fly]");
    if (flyBtn) {
      event.preventDefault();
      event.stopPropagation();
      const idx = Number(flyBtn.dataset.searchAtlasFly);
      if (Number.isFinite(idx) && configSearchState.hits[idx]) {
        activateConfigSearchHit(configSearchState.hits[idx], { atlasFly: true });
      }
      return;
    }
    const scopeBtn = event.target.closest("[data-search-scope]");
    if (scopeBtn) {
      const nextScope = scopeBtn.dataset.searchScope || "all";
      configSearchState.scope = nextScope;
      configSearchState.selectedIndex = 0;
      syncConfigSearchScopeTabs(modal);
      scheduleConfigSearchRender(0);
      scheduleFederatedSearch(configSearchState.query);
      const inputEl = $("#configSearchInput", modal);
      if (inputEl) inputEl.focus();
      return;
    }
    const chip = event.target.closest("[data-search-chip]");
    if (chip) {
      const input = $("#configSearchInput", modal);
      if (input) {
        input.value = chip.dataset.searchChip || "";
        configSearchState.query = input.value;
        configSearchState.selectedIndex = 0;
        scheduleConfigSearchRender(0);
        scheduleFederatedSearch(configSearchState.query);
        input.focus();
      }
      return;
    }
    const retry = event.target.closest("[data-search-retry]");
    if (retry) {
      ensureConfigSchemaLoaded();
      return;
    }
    const row = event.target.closest("[data-search-hit]");
    if (row) {
      const idx = Number(row.dataset.searchHit);
      if (Number.isFinite(idx) && configSearchState.hits[idx]) {
        activateConfigSearchHit(configSearchState.hits[idx], { atlasFly: Boolean(event.altKey) });
      }
      return;
    }
    const modBtn = event.target.closest("[data-search-module]");
    if (modBtn) {
      activateConfigSearchHit({ item: { kind: "module", moduleId: modBtn.dataset.searchModule } });
    }
  });

  modal.addEventListener("mousemove", (event) => {
    const cx = Number(event.clientX);
    const cy = Number(event.clientY);
    if (
      Number.isFinite(cx) &&
      Number.isFinite(cy) &&
      cx === configSearchState.lastPointerX &&
      cy === configSearchState.lastPointerY
    ) {
      return;
    }
    if (Number.isFinite(cx) && Number.isFinite(cy)) {
      configSearchState.lastPointerX = cx;
      configSearchState.lastPointerY = cy;
    }
    if (Date.now() - configSearchState.lastKeyboardNavAt < 180) return;
    const row = event.target.closest("[data-search-hit]");
    if (!row) return;
    const idx = Number(row.dataset.searchHit);
    if (Number.isFinite(idx) && idx !== configSearchState.selectedIndex) {
      configSearchState.selectedIndex = idx;
      syncConfigSearchSelection(modal, false);
    }
  });

  const input = $("#configSearchInput", modal);
  const clearBtn = $("#configSearchClear", modal);
  const closeBtn = $("#configSearchClose", modal);

  if (input) {
    input.addEventListener("compositionstart", () => {
      configSearchState.composing = true;
      markAppImeStart(configSearchState.imeState);
      window.clearTimeout(configSearchState.debounceTimer);
      configSearchState.debounceTimer = 0;
    });

    input.addEventListener("compositionend", () => {
      configSearchState.composing = false;
      markAppImeEnd(configSearchState.imeState);
      configSearchState.query = input.value;
      configSearchState.selectedIndex = 0;
      scheduleConfigSearchRender(0);
      scheduleFederatedSearch(configSearchState.query);
    });

    input.addEventListener("input", (event) => {
      configSearchState.query = input.value;
      configSearchState.selectedIndex = 0;
      if (clearBtn) clearBtn.hidden = !input.value;
      if (isImeComposing(event, configSearchState.imeState)) return;
      scheduleConfigSearchRender(90);
      scheduleFederatedSearch(configSearchState.query);
    });

    input.addEventListener("keydown", (event) => {
      if (isImeComposing(event, configSearchState.imeState)) return;
      const key = String(event.key || "");
      if (key === "Tab") {
        event.preventDefault();
        stopEventPropagation(event, false);
        const curIdx = CONFIG_SEARCH_SCOPES.findIndex((s) => s.id === configSearchState.scope);
        const delta = event.shiftKey ? -1 : 1;
        const nextIdx = (Math.max(0, curIdx) + delta + CONFIG_SEARCH_SCOPES.length) % CONFIG_SEARCH_SCOPES.length;
        configSearchState.scope = CONFIG_SEARCH_SCOPES[nextIdx].id;
        configSearchState.selectedIndex = 0;
        syncConfigSearchScopeTabs(modal);
        scheduleConfigSearchRender(0);
        scheduleFederatedSearch(configSearchState.query);
        return;
      }
      if (key === "ArrowDown") {
        flushConfigSearchRender();
        if (!configSearchState.hits.length) return;
        event.preventDefault();
        stopEventPropagation(event, false);
        configSearchState.lastKeyboardNavAt = Date.now();
        configSearchState.selectedIndex = (configSearchState.selectedIndex + 1) % configSearchState.hits.length;
        syncConfigSearchSelection(modal, true);
      } else if (key === "ArrowUp") {
        flushConfigSearchRender();
        if (!configSearchState.hits.length) return;
        event.preventDefault();
        stopEventPropagation(event, false);
        configSearchState.lastKeyboardNavAt = Date.now();
        configSearchState.selectedIndex =
          (configSearchState.selectedIndex - 1 + configSearchState.hits.length) % configSearchState.hits.length;
        syncConfigSearchSelection(modal, true);
      } else if (key === "PageDown") {
        flushConfigSearchRender();
        if (!configSearchState.hits.length) return;
        event.preventDefault();
        stopEventPropagation(event, false);
        configSearchState.lastKeyboardNavAt = Date.now();
        configSearchState.selectedIndex = Math.min(configSearchState.hits.length - 1, configSearchState.selectedIndex + 5);
        syncConfigSearchSelection(modal, true);
      } else if (key === "PageUp") {
        flushConfigSearchRender();
        if (!configSearchState.hits.length) return;
        event.preventDefault();
        stopEventPropagation(event, false);
        configSearchState.lastKeyboardNavAt = Date.now();
        configSearchState.selectedIndex = Math.max(0, configSearchState.selectedIndex - 5);
        syncConfigSearchSelection(modal, true);
      } else if (key === "Home" && (event.ctrlKey || event.metaKey || !input.value)) {
        flushConfigSearchRender();
        if (!configSearchState.hits.length) return;
        event.preventDefault();
        stopEventPropagation(event, false);
        configSearchState.lastKeyboardNavAt = Date.now();
        configSearchState.selectedIndex = 0;
        syncConfigSearchSelection(modal, true);
      } else if (key === "End" && (event.ctrlKey || event.metaKey || !input.value)) {
        flushConfigSearchRender();
        if (!configSearchState.hits.length) return;
        event.preventDefault();
        stopEventPropagation(event, false);
        configSearchState.lastKeyboardNavAt = Date.now();
        configSearchState.selectedIndex = configSearchState.hits.length - 1;
        syncConfigSearchSelection(modal, true);
      } else if (key === "Enter") {
        flushConfigSearchRender();
        const hit = configSearchState.hits[configSearchState.selectedIndex];
        if (hit) {
          event.preventDefault();
          stopEventPropagation(event, false);
          activateConfigSearchHit(hit, { atlasFly: Boolean(event.altKey) });
        }
      } else if (key === "Escape") {
        event.preventDefault();
        stopEventPropagation(event, true);
        closeConfigSearch();
      } else if (key === "ArrowLeft" || key === "ArrowRight" || key === "/") {
        stopEventPropagation(event, false);
      }
    });
  }

  if (clearBtn) {
    clearBtn.addEventListener("click", () => {
      if (input) input.value = "";
      configSearchState.query = "";
      configSearchState.selectedIndex = 0;
      resetFederatedSearchState();
      scheduleConfigSearchRender(0);
      if (input) input.focus();
    });
  }

  if (closeBtn) {
    closeBtn.addEventListener("click", () => closeConfigSearch());
  }

  document.body.appendChild(modal);
  return modal;
}

function syncConfigSearchScopeTabs(modal) {
  if (!modal) return;
  const ctx = resolveEffectiveSearchContext(configSearchState.query);
  $$("[data-search-scope]", modal).forEach((btn) => {
    const active = btn.dataset.searchScope === ctx.scope;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });
}

function syncConfigSearchSelection(modal, shouldScroll) {
  const rows = $$("[data-search-hit]", modal);
  const input = $("#configSearchInput", modal);
  let activeId = "";
  rows.forEach((row, idx) => {
    const active = idx === configSearchState.selectedIndex;
    row.classList.toggle("is-selected", active);
    row.setAttribute("aria-selected", active ? "true" : "false");
    if (active) {
      activeId = row.id || ("cfgSearchOpt-" + idx);
      if (shouldScroll && typeof row.scrollIntoView === "function") {
        try { row.scrollIntoView({ block: "nearest" }); } catch (error) { /* 忽略 */ }
      }
    }
  });
  if (input && typeof input.setAttribute === "function") {
    if (activeId) input.setAttribute("aria-activedescendant", activeId);
    else if (typeof input.removeAttribute === "function") input.removeAttribute("aria-activedescendant");
  }
}

function renderConfigSearchResults() {
  const modal = $("#configSearchModal");
  if (!modal) return;
  const body = $("#configSearchBody", modal);
  const countEl = $("#configSearchCount", modal);
  const clearBtn = $("#configSearchClear", modal);
  const input = $("#configSearchInput", modal);
  const query = compact(configSearchState.query);
  if (clearBtn) clearBtn.hidden = !configSearchState.query;
  syncConfigSearchScopeTabs(modal);

  ensureConfigSearchIndex();
  const hasSchema = Boolean(state.configSchema && state.configSchema.schema);
  const statusBanner =
    !hasSchema && configSearchState.loading
      ? '<div class="cfg-search-status-banner" role="status"><span>正在后台载入模块配置项… 快捷入口与面板视图已可直接搜索，并支持实时记忆联邦检索</span></div>'
      : !hasSchema && configSearchState.error
      ? '<div class="cfg-search-status-banner is-error" role="status"><span>模块配置暂未就绪（' + esc(configSearchState.error) + '），仍可搜索快捷入口与记忆</span><button type="button" class="btn is-sm" data-search-retry>重试加载</button></div>'
      : "";

  if (!query) {
    configSearchState.hits = [];
    if (input && typeof input.removeAttribute === "function") {
      input.removeAttribute("aria-activedescendant");
    }
    if (countEl) {
      if (hasSchema) {
        countEl.textContent = configSearchState.moduleCount + " 模块 · " + configSearchState.fieldCount + " 项";
      } else if (configSearchState.loading) {
        countEl.textContent = "快捷入口可用 · 索引中…";
      } else {
        countEl.textContent = "快捷入口 · " + configSearchState.catalog.length + " 项";
      }
    }
    const engine = typeof window !== "undefined" && window ? window.MemorySearchEngine : null;
    const recentItems =
      engine && typeof engine.getRecentSearches === "function" ? engine.getRecentSearches() : [];
    const recentHtml = recentItems.length
      ? '<div class="cfg-search-sec-label">最近访问</div><div class="cfg-search-chips">' +
        recentItems
          .map((r) => '<button type="button" class="cfg-search-chip is-recent" data-search-chip="' + esc(r.query || r.title) + '">' + esc(r.title) + "</button>")
          .join("") +
        "</div>"
      : "";
    const contextChips = state.view === "atlas" ? ATLAS_CONTEXT_QUICK_CHIPS : CONFIG_SEARCH_QUICK_CHIPS;
    const contextTitle = state.view === "atlas" ? "当前在记忆星图 · 推荐直达" : "快捷直达";
    const chipsHtml = contextChips
      .map((label) => '<button type="button" class="cfg-search-chip" data-search-chip="' + esc(label) + '">' + esc(label) + "</button>")
      .join("");
    const schema = (state.configSchema && state.configSchema.schema) || {};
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
        return (
          '<button type="button" class="cfg-search-modcard" data-search-module="' + esc(id) + '">' +
          '<b>' + esc(moduleLabel(id, mod)) + "</b>" +
          '<em>' + count + " 项</em>" +
          '<span>' + esc(clip(moduleSubtitle(id, mod) || "点击进入该模块配置", 36)) + "</span>" +
          "</button>"
        );
      })
      .join("");
    body.innerHTML =
      statusBanner +
      '<div class="cfg-search-welcome">' +
        recentHtml +
        '<div class="cfg-search-sec-label"' + (recentHtml ? ' style="margin-top:12px"' : "") + ">" + esc(contextTitle) + "</div>" +
        '<div class="cfg-search-chips">' + chipsHtml + "</div>" +
        (modGrid ? '<div class="cfg-search-sec-label" style="margin-top:14px">常用配置模块</div><div class="cfg-search-modgrid">' + modGrid + "</div>" : "") +
      "</div>";
    return;
  }

  const ctx = resolveEffectiveSearchContext(query);
  const showLocalZone = ctx.scope !== "memory" && ctx.scope !== "person";
  const localHits = showLocalZone && ctx.term ? runConfigSearchQuery(query, { scope: ctx.scope }) : [];
  const showFedZone = ctx.scope !== "config" && ctx.prefix !== ">" && ctx.prefix !== "?" && Boolean(ctx.term);
  const fed = showFedZone ? configSearchState.federated : { memories: [], people: [], nodes: [] };
  const fedPeople = ctx.scope === "all" || ctx.scope === "person" ? (fed.people || []) : [];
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
        group: "实时联邦 · 人物",
        desc: [p.band_label ? "分量 " + (p.weight || 0) + "（" + p.band_label + "）" : "", p.memory_count ? p.memory_count + " 条记忆" : "", p.relation_label || "", p.address ? "称呼「" + p.address + "」" : ""].filter(Boolean).join(" · "),
        key: ["person", p.user_id].join("."),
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
        desc: [nd.node_type || "", nd.degree ? "关联度 " + nd.degree : ""].filter(Boolean).join(" · "),
        key: ["node", nd.node_id].join("."),
      },
      matchedTerms: [ctx.term],
      matchKind: "federated",
    });
  }
  if (showFedZone && ctx.term && (ctx.scope === "all" || ctx.scope === "memory")) {
    combinedHits.push({
      item: {
        kind: "inspect_all",
        query: ctx.prefix === "#" ? "#" + ctx.term : ctx.term,
        title: "在记忆检视页查看「" + ctx.term + "」的全部匹配",
        group: "记忆库 · 全量检索",
        desc: "前往记忆检视页按多词分词与标签筛选完整记忆列表",
        key: "inspect.q=" + ctx.term,
      },
      matchedTerms: [ctx.term],
      matchKind: "action",
    });
  }

  configSearchState.hits = combinedHits;
  if (configSearchState.selectedIndex >= combinedHits.length) configSearchState.selectedIndex = 0;
  if (countEl) {
    const totalShown = combinedHits.length - (combinedHits.some((h) => h.item.kind === "inspect_all") ? 1 : 0);
    countEl.textContent = configSearchState.federatedLoading ? "命中 " + totalShown + " 项 · 检索记忆中…" : "命中 " + totalShown + " 项";
  }

  if (!combinedHits.length) {
    if (input && typeof input.removeAttribute === "function") {
      input.removeAttribute("aria-activedescendant");
    }
    const chipsHtml = CONFIG_SEARCH_QUICK_CHIPS.slice(0, 5)
      .map((label) => '<button type="button" class="cfg-search-chip" data-search-chip="' + esc(label) + '">' + esc(label) + "</button>")
      .join("");
    body.innerHTML =
      statusBanner +
      '<div class="cfg-search-empty">' +
        '<b>未找到与「' + esc(query) + '」匹配的配置或记忆</b>' +
        "<span>可以尝试简称、同义词（如 闲聊跳过 / 省内存 / 星图默认配色）、拼音首字母（如 xljd / nrh）或 #记忆ID / @人名</span>" +
        '<div class="cfg-search-chips" style="justify-content:center;margin-top:12px">' + chipsHtml + "</div>" +
      "</div>";
    return;
  }

  let htmlParts = [statusBanner];
  let renderedFedHeader = false;
  for (let idx = 0; idx < combinedHits.length; idx += 1) {
    const hit = combinedHits[idx];
    const it = hit.item;
    const isFed = it.kind === "person_hit" || it.kind === "memory_hit" || it.kind === "node_hit" || it.kind === "inspect_all";
    if (idx === 0 && !isFed && showFedZone) {
      htmlParts.push('<div class="cfg-search-zone-label">瞬时直达 · 配置 / 星图默认 / 页面</div>');
    }
    if (isFed && !renderedFedHeader) {
      renderedFedHeader = true;
      htmlParts.push(
        '<div class="cfg-search-zone-label">实时记忆联邦检索' +
        (configSearchState.federatedLoading ? ' <span class="cfg-search-zone-spin">同步中…</span>' : "") +
        "</div>"
      );
    }
    const selected = idx === configSearchState.selectedIndex;
    const tags = [];
    if (hit.matchKind === "alias" && hit.reason) {
      tags.push('<span class="cfg-search-tag is-alias">' + esc(hit.reason) + "</span>");
    } else if (hit.matchKind === "pinyin") {
      tags.push('<span class="cfg-search-tag is-pinyin">拼音</span>');
    } else if (hit.matchKind === "fuzzy") {
      tags.push('<span class="cfg-search-tag is-fuzzy">容错</span>');
    }
    if (it.kind === "person_hit") {
      tags.push('<span class="cfg-search-tag is-mod">人物</span>');
    } else if (it.kind === "memory_hit") {
      if (it.matchSource === "exact_id") tags.push('<span class="cfg-search-tag is-alias">精确 ID</span>');
      tags.push('<span class="cfg-search-tag is-mod">记忆</span>');
    } else if (it.kind === "node_hit") {
      tags.push('<span class="cfg-search-tag is-perf">星图节点</span>');
    } else if (it.kind === "inspect_all") {
      tags.push('<span class="cfg-search-tag is-mod">全量列表</span>');
    } else if (it.kind === "module") {
      tags.push('<span class="cfg-search-tag is-mod">模块 · ' + esc(it.fieldCount) + " 项</span>");
    } else if (it.kind === "page") {
      tags.push('<span class="cfg-search-tag is-mod">页面</span>');
    } else if (it.kind === "action") {
      tags.push('<span class="cfg-search-tag is-mod">' + (it.atlasDefaultKey ? "星图默认" : "直达") + "</span>");
    } else if (it.kind === "view") {
      tags.push('<span class="cfg-search-tag is-mod">视图</span>');
    } else {
      if (it.perfParamKey || it.redirectView === "performance") tags.push('<span class="cfg-search-tag is-perf">性能调优</span>');
      else if (it.isAdvanced) tags.push('<span class="cfg-search-tag is-adv">高级项</span>');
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
      quickActionHtml =
        '<span class="cfg-search-inline-btn" role="button" tabindex="-1" data-inline-control="' + esc(it.inlineControl) + '">⚡ ' + esc(getInlineControlLabel(it.inlineControl)) + "</span>";
    } else if (it.kind === "memory_hit") {
      quickActionHtml =
        '<span class="cfg-search-inline-btn" role="button" tabindex="-1" data-search-atlas-fly="' + idx + '" title="Alt+Enter 直接在记忆星图飞镜定位">✦ 星图飞镜</span>';
    } else if (it.kind === "person_hit") {
      quickActionHtml =
        '<span class="cfg-search-inline-btn" role="button" tabindex="-1" data-search-atlas-fly="' + idx + '" title="Alt+Enter 在星图脉络中查看此人">✦ 星图脉络</span>';
    }

    const crumb =
      it.kind === "field"
        ? '<span class="cfg-search-mod">' + highlightConfigText(it.moduleLabel, hit.matchedTerms) + "</span>" +
          '<span class="cfg-search-sep" aria-hidden="true">›</span>' +
          '<strong class="cfg-search-title">' + highlightConfigText(it.title, hit.matchedTerms) + "</strong>"
        : '<span class="cfg-search-mod">' + esc(it.group) + "</span>" +
          '<span class="cfg-search-sep" aria-hidden="true">›</span>' +
          '<strong class="cfg-search-title">' + highlightConfigText(it.title, hit.matchedTerms) + "</strong>";

    htmlParts.push(
      '<button type="button" id="cfgSearchOpt-' + idx + '" class="cfg-search-item' + (selected ? " is-selected" : "") + '"' +
      ' role="option" aria-selected="' + (selected ? "true" : "false") + '"' +
      ' data-search-hit="' + idx + '">' +
      '<div class="cfg-search-row-top">' +
        '<div class="cfg-search-crumb">' + crumb + "</div>" +
        '<div class="cfg-search-tags">' + quickActionHtml + tags.join("") + "</div>" +
      "</div>" +
      (it.desc ? '<div class="cfg-search-desc">' + highlightConfigText(it.desc, hit.matchedTerms) + "</div>" : "") +
      '<div class="cfg-search-key mono">' + highlightConfigText(it.key, hit.matchedTerms) + "</div>" +
      "</button>"
    );
  }
  if (showFedZone && !renderedFedHeader && configSearchState.federatedLoading) {
    htmlParts.push('<div class="cfg-search-zone-label">实时记忆联邦检索 <span class="cfg-search-zone-spin">同步中…</span></div>');
  }

  body.innerHTML = htmlParts.join("");

  if (input && typeof input.setAttribute === "function") {
    input.setAttribute("aria-activedescendant", "cfgSearchOpt-" + configSearchState.selectedIndex);
  }
}

function openConfigSearch(initialQuery) {
  const modal = ensureConfigSearchModal();
  window.clearTimeout(configSearchState.closeTimer);
  configSearchState.closeTimer = 0;
  window.clearTimeout(configSearchState.debounceTimer);
  configSearchState.debounceTimer = 0;
  configSearchState.renderPending = false;
  configSearchState.composing = false;
  configSearchState.lastPointerX = null;
  configSearchState.lastPointerY = null;
  configSearchState.lastKeyboardNavAt = 0;
  if (!configSearchState.open) {
    configSearchState.lastFocus = document.activeElement;
  }
  configSearchState.open = true;
  modal.hidden = false;
  if (prefersReducedMotion()) {
    modal.classList.add("is-open");
  } else {
    void modal.offsetWidth;
    requestAnimationFrame(() => {
      if (configSearchState.open) modal.classList.add("is-open");
    });
  }
  const input = $("#configSearchInput", modal);
  if (typeof initialQuery === "string") {
    configSearchState.query = initialQuery;
    if (input) input.value = initialQuery;
  } else if (input) {
    input.value = configSearchState.query;
  }
  if (input && typeof input.setAttribute === "function") {
    input.setAttribute("aria-expanded", "true");
  }
  configSearchState.selectedIndex = 0;
  renderConfigSearchResults();
  if (compact(configSearchState.query)) {
    scheduleFederatedSearch(configSearchState.query);
  }
  if (!state.configSchema || !state.configSchema.schema) {
    ensureConfigSchemaLoaded();
  }
  if (input) {
    input.focus();
    if (input.value) input.select();
  }
}

function closeConfigSearch(options) {
  const modal = $("#configSearchModal");
  if (!modal || !configSearchState.open) return;
  configSearchState.open = false;
  configSearchState.composing = false;
  window.clearTimeout(configSearchState.debounceTimer);
  configSearchState.debounceTimer = 0;
  resetFederatedSearchState();
  configSearchState.renderPending = false;
  window.clearTimeout(configSearchState.closeTimer);
  configSearchState.closeTimer = 0;
  modal.classList.remove("is-open");
  const input = $("#configSearchInput", modal);
  if (input && typeof input.setAttribute === "function") {
    input.setAttribute("aria-expanded", "false");
  }
  if (prefersReducedMotion() || (options && options.immediate)) {
    modal.hidden = true;
  } else {
    configSearchState.closeTimer = window.setTimeout(() => {
      configSearchState.closeTimer = 0;
      if (!configSearchState.open) modal.hidden = true;
    }, 180);
  }
  if (!options || options.restoreFocus !== false) {
    const prev = configSearchState.lastFocus;
    configSearchState.lastFocus = null;
    if (prev && typeof prev.focus === "function" && document.contains(prev)) {
      try { prev.focus({ preventScroll: true }); } catch (error) { /* 忽略 */ }
    }
  } else {
    configSearchState.lastFocus = null;
  }
}

async function activateConfigSearchHit(hit, options) {
  const item = hit && hit.item;
  if (!item) return;
  const actOpts = options && typeof options === "object" ? options : {};
  const engine = typeof window !== "undefined" && window ? window.MemorySearchEngine : null;
  if (engine && typeof engine.recordRecentSearch === "function") {
    engine.recordRecentSearch({
      key: item.key,
      kind: item.kind,
      title: item.title,
      query: compact(configSearchState.query) || item.title,
      group: item.group,
    });
  }
  configSearchState.jumpToken += 1;
  closeConfigSearch({ restoreFocus: false });

  if (item.kind === "memory_hit" && item.memoryId) {
    if (actOpts.atlasFly) {
      const flyIntent = { view: "atlas", submode: "vector", dim: "3d", target: { memoryId: item.memoryId } };
      if (state.view === "atlas" && typeof activeAtlasController !== "undefined" && activeAtlasController && typeof activeAtlasController.applyIntent === "function") {
        await activeAtlasController.applyIntent(flyIntent);
        return;
      }
      await go("atlas", { tab: "vector", dim: "3d", focusMemory: item.memoryId });
      return;
    }
    if (typeof openMemory === "function") {
      openMemory(item.memoryId);
      return;
    }
    state.filters = { scope: "", q: item.memoryId, visibility: "", lifecycle: "", memoryType: "", target: "", ownerBot: "", sourcePlugin: "" };
    await go("inspect");
    return;
  }

  if (item.kind === "person_hit" && item.userId) {
    if (actOpts.atlasFly) {
      const egoIntent = { view: "atlas", submode: "graph", target: { userId: item.userId, label: item.title } };
      if (state.view === "atlas" && typeof activeAtlasController !== "undefined" && activeAtlasController && typeof activeAtlasController.applyIntent === "function") {
        await activeAtlasController.applyIntent(egoIntent);
        return;
      }
      await go("atlas", { tab: "graph", focusPerson: item.userId });
      return;
    }
    const dest = typeof peopleHref === "function" ? peopleHref({ user_id: item.userId }) : "./people.html?user_id=" + encodeURIComponent(item.userId);
    if (typeof location !== "undefined" && location) {
      if (typeof location.assign === "function") location.assign(dest);
      else location.href = dest;
    }
    return;
  }

  if (item.kind === "node_hit" && item.nodeId) {
    const nodeIntent = { view: "atlas", submode: "graph", target: { nodeId: item.nodeId, label: item.title } };
    if (state.view === "atlas" && typeof activeAtlasController !== "undefined" && activeAtlasController && typeof activeAtlasController.applyIntent === "function") {
      await activeAtlasController.applyIntent(nodeIntent);
      return;
    }
    await go("atlas", { tab: "graph", focusNode: item.nodeId });
    return;
  }

  if (item.kind === "inspect_all") {
    if (typeof closeDrawer === "function") closeDrawer();
    state.filters = { scope: "", q: compact(item.query), visibility: "", lifecycle: "", memoryType: "", target: "", ownerBot: "", sourcePlugin: "" };
    const topSearch = $("#globalSearch");
    if (topSearch) topSearch.value = state.filters.q;
    await go("inspect");
    return;
  }

  if (item.kind === "page" && item.href) {
    let dest = item.href;
    if (typeof peopleHref === "function") {
      if (item.href === "./people.html") {
        dest = peopleHref();
      } else if (item.href.startsWith("./people.html?")) {
        try {
          const sp = new URLSearchParams(item.href.slice("./people.html?".length));
          const extra = {};
          sp.forEach((v, k) => { extra[k] = v; });
          dest = peopleHref(extra);
        } catch (_) { dest = item.href; }
      }
    }
    if (typeof location !== "undefined" && location) {
      if (typeof location.assign === "function") location.assign(dest);
      else location.href = dest;
    }
    return;
  }
  if (item.focusTarget === "brand-icon" && window.MemoryBrandIcon && typeof window.MemoryBrandIcon.openStudio === "function") {
    window.MemoryBrandIcon.openStudio();
    return;
  }
  if (item.perfParamKey) {
    state.pendingViewFocus = { viewId: "performance", target: "param:" + item.perfParamKey };
    if (state.view === "performance" && $("#perfAdvancedDetails") && typeof applyPendingPerformanceFocus === "function") {
      applyPendingPerformanceFocus($("#content"));
      return;
    }
    await go("performance");
    return;
  }
  if (item.redirectView === "performance") {
    state.pendingViewFocus = { viewId: "performance", target: item.focusTarget || "perfTierGrid" };
    if (state.view === "performance" && typeof applyPendingPerformanceFocus === "function") {
      applyPendingPerformanceFocus($("#content"));
      return;
    }
    await go("performance");
    return;
  }
  if ((item.kind === "view" || item.kind === "action") && item.viewId) {
    const targetView = compact(item.viewId);
    const isReadinessRestore =
      targetView === "overview" &&
      (item.key === "overview.readiness" || item.focusTarget === "mcReadinessBar");
    const isTourLaunch =
      targetView === "overview" &&
      (item.key === "overview.tour" || item.focusTarget === "mcStartTourBtn");
    if (isReadinessRestore) {
      if (typeof applyReadinessBarDismissed === "function") {
        Promise.resolve(applyReadinessBarDismissed(false, { persist: true })).catch(() => {});
      } else {
        state.readinessBarDismissed = false;
      }
    }
    if (item.moduleId) {
      state.configModule = item.moduleId;
    }
    // Already mounted in Atlas -> apply orthogonal RouteIntent in place without tearing down WebGL canvas
    if (
      targetView === "atlas" &&
      state.view === "atlas" &&
      typeof activeAtlasController !== "undefined" &&
      activeAtlasController &&
      typeof activeAtlasController.applyIntent === "function"
    ) {
      const normalized =
        engine && typeof engine.normalizeRouteIntent === "function"
          ? engine.normalizeRouteIntent(Object.assign({ view: "atlas", focus: item.focusTarget, atlasDefaultKey: item.atlasDefaultKey }, item.intent || {}))
          : { view: "atlas", action: item.atlasDefaultKey ? "defaults" : "", target: { atlasDefaultKey: item.atlasDefaultKey || "" } };
      await activeAtlasController.applyIntent(normalized);
      return;
    }
    // Already mounted in ACL -> switch mode only when explicitly requested; preserve current submode otherwise (e.g. acl.scope)
    if (targetView === "acl" && state.view === "acl" && window.MemoryAclView && typeof window.MemoryAclView.setMode === "function") {
      const explicitSubmode = compact(item.intent && item.intent.submode).toLowerCase();
      const desiredSubmode =
        explicitSubmode === "matrix" || item.focusTarget === "aclMxSearch"
          ? "matrix"
          : explicitSubmode === "window" || item.focusTarget === "aclPickerSearch"
          ? "window"
          : "";
      if (desiredSubmode) {
        window.MemoryAclView.setMode(desiredSubmode);
      }
      state.pendingViewFocus = {
        viewId: "acl",
        target: item.focusTarget || (desiredSubmode === "matrix" ? "aclMxSearch" : desiredSubmode === "window" ? "aclPickerSearch" : ""),
        isViewLanding: !item.focusTarget && !desiredSubmode,
      };
      const aclOpts = { inPlace: true, preserveScroll: false };
      if (desiredSubmode) aclOpts.submode = desiredSubmode;
      await go("acl", aclOpts);
      return;
    }
    if (item.focusTarget || item.atlasDefaultKey || item.intent || item.kind === "action") {
      state.pendingViewFocus = {
        viewId: item.viewId,
        target: item.focusTarget || (item.atlasDefaultKey ? "focus:defaults" : ""),
        intent: item.intent || (item.atlasDefaultKey ? { view: "atlas", action: "defaults", target: { atlasDefaultKey: item.atlasDefaultKey } } : null),
        isViewLanding: !item.focusTarget && !item.atlasDefaultKey && !item.intent,
      };
    }
    if (
      (isReadinessRestore || isTourLaunch) &&
      state.view === "overview" &&
      typeof applyPendingOverviewFocus === "function"
    ) {
      if (applyPendingOverviewFocus($("#content"))) return;
    }
    const goOpts = item.queryParams && typeof item.queryParams === "object" ? Object.assign({}, item.queryParams) : {};
    if (item.atlasDefaultKey) {
      goOpts.focusAction = "defaults";
      goOpts.atlasDefaultKey = item.atlasDefaultKey;
    }
    if (item.intent && item.intent.submode) {
      goOpts.submode = item.intent.submode;
      if (targetView === "atlas") goOpts.tab = item.intent.submode;
    }
    if (item.intent && item.intent.dim) goOpts.dim = item.intent.dim;
    if (targetView === "config" && state.configSchema && state.configSchema.schema) {
      goOpts.useCachedSchema = true;
    }
    await go(targetView, Object.keys(goOpts).length ? goOpts : undefined);
    return;
  }
  if (item.moduleId) {
    const sameModuleMounted =
      state.view === "config" &&
      state.configModule === item.moduleId &&
      Boolean($("#content #configForm") || $("#configForm"));
    state.configModule = item.moduleId;
    if (item.kind === "field" && item.fieldKey) {
      configSearchState.pendingTarget = {
        moduleId: item.moduleId,
        fieldKey: item.fieldKey,
        isAdvanced: Boolean(item.isAdvanced),
      };
    } else {
      configSearchState.pendingTarget = null;
    }
    if (sameModuleMounted) {
      applyPendingConfigFocus($("#content"));
      return;
    }
    await go("config", { useCachedSchema: Boolean(state.configSchema && state.configSchema.schema) });
  }
}

function expandAncestorDetails(targetEl) {
  if (!targetEl || typeof targetEl.closest !== "function") return false;
  let expanded = false;
  let details = targetEl.closest("details.config-advanced") || targetEl.closest("details");
  while (details) {
    if (typeof details.__cancelSmoothAnim === "function") details.__cancelSmoothAnim();
    if (!details.open) {
      details.open = true;
      expanded = true;
    }
    details =
      details.parentElement && typeof details.parentElement.closest === "function"
        ? details.parentElement.closest("details")
        : null;
  }
  return expanded;
}

function resolveStickyHeaderBottom() {
  let clearance = 76;
  const hasWin = typeof window !== "undefined" && window;
  const hasDoc = typeof document !== "undefined" && document;
  if (hasWin && typeof window.getComputedStyle === "function" && hasDoc && document.documentElement) {
    try {
      const raw = window.getComputedStyle(document.documentElement).getPropertyValue("--mc-sticky-clearance");
      const parsed = parseFloat(raw);
      if (Number.isFinite(parsed) && parsed > 0) clearance = parsed;
    } catch (error) { /* 忽略 */ }
  }
  if (hasDoc && typeof document.querySelector === "function") {
    try {
      const topbar = document.querySelector(".topbar");
      if (topbar && typeof topbar.getBoundingClientRect === "function") {
        const tbRect = topbar.getBoundingClientRect();
        if (tbRect && Number.isFinite(tbRect.bottom) && tbRect.bottom > 0 && tbRect.top <= 4 && tbRect.bottom <= 220) {
          clearance = Math.max(clearance, Math.ceil(tbRect.bottom) + 8);
        }
      }
    } catch (error) { /* 忽略 */ }
  }
  return clearance;
}

function findVerticalScrollContainer(targetEl) {
  const hasWin = typeof window !== "undefined" && window;
  let node = targetEl && targetEl.parentElement ? targetEl.parentElement : null;
  while (node) {
    const scrollableHeight = Number(node.scrollHeight || 0) > Number(node.clientHeight || 0) + 1;
    if (scrollableHeight) {
      let overflowY = "";
      if (hasWin && typeof window.getComputedStyle === "function") {
        try {
          overflowY = String((window.getComputedStyle(node) || {}).overflowY || "");
        } catch (error) { /* 忽略 */ }
      }
      if (
        overflowY === "auto" ||
        overflowY === "scroll" ||
        overflowY === "overlay" ||
        (!overflowY && (node.id === "content" || (node.classList && typeof node.classList.contains === "function" && node.classList.contains("content"))))
      ) {
        return node;
      }
    }
    node = node.parentElement || null;
  }
  return null;
}

function nudgeElementBelowStickyHeader(targetEl, stickyBottom, reducedMotion) {
  if (!targetEl || typeof targetEl.getBoundingClientRect !== "function") return false;
  const rect = targetEl.getBoundingClientRect();
  if (!rect || !Number.isFinite(rect.top)) return false;

  const scrollHost = findVerticalScrollContainer(targetEl);
  let safeTop = stickyBottom;
  if (scrollHost && typeof scrollHost.getBoundingClientRect === "function") {
    const hostRect = scrollHost.getBoundingClientRect();
    if (hostRect && Number.isFinite(hostRect.top)) {
      safeTop = Math.max(safeTop, Math.ceil(hostRect.top) + 8);
    }
  }
  if (rect.top >= safeTop) return false;

  // 若平滑滚动刚从远处起步（目标仍在视口上方极远处）且环境支持 scrollend，待平滑滚动收敛后再校准
  const hasWin = typeof window !== "undefined" && window;
  const supportsScrollEnd = Boolean(hasWin && "onscrollend" in window);
  if (!reducedMotion && supportsScrollEnd && rect.top < -Math.max(240, safeTop * 2)) {
    return false;
  }

  const delta = rect.top - safeTop;
  if (scrollHost && typeof scrollHost.scrollTop === "number") {
    scrollHost.scrollTop = Math.max(0, scrollHost.scrollTop + delta);
    return true;
  }
  if (hasWin && typeof window.scrollBy === "function") {
    try {
      window.scrollBy(0, delta);
      return true;
    } catch (error) { /* 忽略 */ }
  }
  if (typeof document !== "undefined" && document && document.scrollingElement && typeof document.scrollingElement.scrollTop === "number") {
    document.scrollingElement.scrollTop = Math.max(0, document.scrollingElement.scrollTop + delta);
    return true;
  }
  return false;
}

function ensureSearchTargetInViewport(targetEl, stickyBottom, isImmediateScroll) {
  if (!isImmediateScroll || !targetEl || typeof targetEl.getBoundingClientRect !== "function") return false;
  const hasWin = typeof window !== "undefined" && window;
  const vh = hasWin && Number.isFinite(window.innerHeight) ? window.innerHeight : 0;
  if (vh <= 0) return false;
  const rect = targetEl.getBoundingClientRect();
  if (!rect || !Number.isFinite(rect.top) || !Number.isFinite(rect.bottom)) return false;

  const scrollHost = findVerticalScrollContainer(targetEl);
  let safeTop = stickyBottom;
  let safeBottom = vh;
  if (scrollHost && typeof scrollHost.getBoundingClientRect === "function") {
    const hostRect = scrollHost.getBoundingClientRect();
    if (hostRect && Number.isFinite(hostRect.top) && Number.isFinite(hostRect.bottom)) {
      safeTop = Math.max(safeTop, Math.ceil(hostRect.top) + 8);
      safeBottom = Math.min(safeBottom, Math.floor(hostRect.bottom) - 8);
    }
  }
  const margin = 12;
  const inBounds = rect.top >= safeTop && rect.top < safeBottom - margin && rect.bottom > safeTop + margin;
  if (inBounds) return false;

  const targetCenterY = safeTop + Math.max(0, (safeBottom - safeTop) * 0.42);
  const elHeight = Number.isFinite(rect.height) ? rect.height : Math.max(0, rect.bottom - rect.top);
  const desiredTop = elHeight > safeBottom - safeTop - margin * 2
    ? safeTop + margin
    : Math.max(safeTop + margin, targetCenterY - elHeight / 2);
  const delta = rect.top - desiredTop;
  if (!Number.isFinite(delta) || Math.abs(delta) < 1) return false;

  if (scrollHost && typeof scrollHost.scrollTop === "number") {
    scrollHost.scrollTop = Math.max(0, scrollHost.scrollTop + delta);
    return true;
  }
  if (hasWin && typeof window.scrollBy === "function") {
    try {
      window.scrollBy(0, delta);
      return true;
    } catch (error) { /* 忽略 */ }
  }
  if (typeof document !== "undefined" && document && document.scrollingElement && typeof document.scrollingElement.scrollTop === "number") {
    document.scrollingElement.scrollTop = Math.max(0, document.scrollingElement.scrollTop + delta);
    return true;
  }
  return false;
}

function scheduleDoubleRaf(fn) {
  if (typeof requestAnimationFrame === "function") {
    requestAnimationFrame(() => requestAnimationFrame(fn));
  } else {
    fn();
  }
}

function scrollSearchTargetSettled(targetEl, options) {
  if (!targetEl) return;
  const opts = options && typeof options === "object" ? options : {};
  const expandedDetails = expandAncestorDetails(targetEl);

  let reducedMotion = false;
  try {
    if (typeof prefersReducedMotion === "function") {
      reducedMotion = Boolean(prefersReducedMotion());
    } else if (typeof window !== "undefined" && window && window.matchMedia) {
      reducedMotion = Boolean(window.matchMedia("(prefers-reduced-motion: reduce)").matches);
    }
  } catch (error) { /* 忽略 */ }

  const block = opts.block || "center";
  const highlightEl = opts.highlightEl || targetEl;
  const shouldHighlight = opts.highlight !== false;

  scheduleDoubleRaf(() => {
    if (targetEl.isConnected === false) return;
    void targetEl.offsetHeight;

    const vh = typeof window !== "undefined" && window && Number.isFinite(window.innerHeight) ? window.innerHeight : 0;
    const preRect = typeof targetEl.getBoundingClientRect === "function" ? targetEl.getBoundingClientRect() : null;
    const isFarJump = Boolean(
      vh > 0 &&
      preRect &&
      Number.isFinite(preRect.top) &&
      Number.isFinite(preRect.bottom) &&
      (preRect.top > vh * 1.25 || preRect.bottom < -vh * 0.25)
    );
    const scrollBehavior = reducedMotion
      ? "auto"
      : (opts.behavior === "instant" || expandedDetails || isFarJump)
      ? "instant"
      : (opts.behavior || "smooth");

    if (typeof targetEl.scrollIntoView === "function") {
      try {
        targetEl.scrollIntoView({ behavior: scrollBehavior, block });
      } catch (error) {
        try {
          targetEl.scrollIntoView({ behavior: "auto", block });
        } catch (_err) {
          try { targetEl.scrollIntoView(); } catch (_err2) { /* 忽略 */ }
        }
      }
    }

    const stickyBottom = resolveStickyHeaderBottom();
    const isImmediateScroll = reducedMotion || scrollBehavior === "instant" || scrollBehavior === "auto";
    nudgeElementBelowStickyHeader(targetEl, stickyBottom, isImmediateScroll);
    ensureSearchTargetInViewport(targetEl, stickyBottom, isImmediateScroll);

    if (!isImmediateScroll) {
      const scrollHost = findVerticalScrollContainer(targetEl);
      const scrollEndTarget = scrollHost || (typeof window !== "undefined" ? window : null);
      if (scrollEndTarget && typeof scrollEndTarget.addEventListener === "function" && typeof window !== "undefined" && window && "onscrollend" in window) {
        try {
          scrollEndTarget.addEventListener(
            "scrollend",
            () => {
              if (targetEl.isConnected !== false) {
                nudgeElementBelowStickyHeader(targetEl, resolveStickyHeaderBottom(), true);
              }
            },
            { once: true }
          );
        } catch (error) { /* 忽略 */ }
      }
    }

    if (shouldHighlight && highlightEl && highlightEl.classList) {
      if (opts.clearSelector && opts.scope) {
        $$(opts.clearSelector, opts.scope).forEach((el) => el.classList.remove("is-search-hit"));
      } else {
        highlightEl.classList.remove("is-search-hit");
      }
      void highlightEl.offsetWidth;
      highlightEl.classList.add("is-search-hit");
      if (opts.useConfigHitTimer) {
        window.clearTimeout(configSearchState.hitTimer);
        configSearchState.hitTimer = window.setTimeout(() => {
          highlightEl.classList.remove("is-search-hit");
        }, 2200);
      } else if (typeof window !== "undefined" && window && typeof window.setTimeout === "function") {
        window.setTimeout(() => {
          highlightEl.classList.remove("is-search-hit");
        }, 2200);
      }
    }

    if (typeof opts.onSettled === "function") {
      opts.onSettled(targetEl);
    }
  });
}

const RESPONSIVE_FOCUS_TARGET_CANDIDATES = {
  themeToggle: ["#themeToggle", "#topbarThemeBtn"],
  topbarThemeBtn: ["#topbarThemeBtn", "#themeToggle"],
  configSearchBtn: ["#configSearchBtn", "#topbarConfigSearchBtn"],
  topbarConfigSearchBtn: ["#topbarConfigSearchBtn", "#configSearchBtn"],
};

function isSearchFocusTargetVisible(el) {
  if (!el || el.isConnected === false || el.hidden) return false;
  const hasWin = typeof window !== "undefined" && window;
  if (hasWin && typeof window.getComputedStyle === "function") {
    let cur = el;
    while (cur && cur.nodeType !== 9) {
      try {
        const cs = window.getComputedStyle(cur);
        if (cs && (cs.display === "none" || cs.visibility === "hidden")) return false;
      } catch (error) { /* 忽略 */ }
      cur = cur.parentElement || null;
    }
  }
  if (typeof el.getClientRects === "function") {
    try {
      const rects = el.getClientRects();
      if (!rects || rects.length === 0) return false;
    } catch (error) { /* 忽略 */ }
  }
  if (typeof el.getBoundingClientRect === "function") {
    try {
      const r = el.getBoundingClientRect();
      if (r && Number.isFinite(r.width) && Number.isFinite(r.height) && r.width <= 0 && r.height <= 0) {
        return false;
      }
    } catch (error) { /* 忽略 */ }
  }
  return true;
}

function queryFirstVisibleCandidate(selectors, roots, allowDocumentFallback) {
  let firstAny = null;
  for (let i = 0; i < selectors.length; i += 1) {
    const sel = selectors[i];
    const found = [];
    for (let j = 0; j < roots.length; j += 1) {
      const r = roots[j];
      if (!r || typeof r.querySelector !== "function") continue;
      const hit = r.querySelector(sel);
      if (hit) found.push(hit);
    }
    if (allowDocumentFallback) {
      if (typeof document !== "undefined" && document) {
        if (sel.startsWith("#") && typeof document.getElementById === "function") {
          const byId = document.getElementById(sel.slice(1));
          if (byId) found.push(byId);
        }
        if (typeof document.querySelector === "function") {
          const bySel = document.querySelector(sel);
          if (bySel) found.push(bySel);
        }
      }
      if (typeof $ === "function") {
        const byDollar = $(sel);
        if (byDollar) found.push(byDollar);
      }
    }
    for (let k = 0; k < found.length; k += 1) {
      const el = found[k];
      if (!firstAny) firstAny = el;
      if (isSearchFocusTargetVisible(el)) return el;
    }
  }
  return firstAny;
}

function parseFocusSelectorList(raw) {
  if (Array.isArray(raw)) return raw.map((s) => compact(s)).filter(Boolean);
  return compact(raw)
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
}

function resolveSearchFocusTarget(targetId, scope, options) {
  const opts = options && typeof options === "object" ? options : {};
  const raw = compact(targetId);
  const roots = [];
  if (scope) roots.push(scope);
  if (opts.secondaryScope && opts.secondaryScope !== scope) roots.push(opts.secondaryScope);
  const allowDoc = opts.allowDocumentFallback !== false;

  if (raw) {
    const responsiveCandidates = RESPONSIVE_FOCUS_TARGET_CANDIDATES[raw];
    if (responsiveCandidates && responsiveCandidates.length) {
      const resolvedResponsive = queryFirstVisibleCandidate(responsiveCandidates, roots, allowDoc);
      if (resolvedResponsive) return resolvedResponsive;
    }

    const safeAttr = raw.replace(/["\\]/g, "\\$&");
    const safeId = raw.replace(/[^a-zA-Z0-9_-]/g, "\\$&");
    if (opts.studioAttr) {
      const studioSel = '[data-studio-section="' + safeAttr + '"]';
      for (let i = 0; i < roots.length; i += 1) {
        const r = roots[i];
        if (!r) continue;
        if (typeof r.matches === "function") {
          try { if (r.matches(studioSel)) return r; } catch (error) { /* 忽略 */ }
        }
        if (typeof r.querySelector === "function") {
          const hit = r.querySelector(studioSel);
          if (hit) return hit;
        }
      }
    }
    const idHit = queryFirstVisibleCandidate(["#" + safeId], roots, allowDoc);
    if (idHit) return idHit;
  }

  const fallbacks = parseFocusSelectorList(opts.fallbackSelectors);
  if (fallbacks.length) {
    const fbHit = queryFirstVisibleCandidate(fallbacks, roots, false);
    if (fbHit) return fbHit;
  }
  return opts.fallbackEl || null;
}

function focusSettledSearchTarget(targetEl, options) {
  if (!targetEl) return false;
  const opts = options && typeof options === "object" ? options : {};
  const scrollOpts = Object.assign({ block: "center", highlight: true }, opts);
  if (opts.focusInteractive && !opts.onSettled) {
    scrollOpts.onSettled = (el) => {
      if (el && typeof el.focus === "function" && !el.disabled) {
        const tag = String(el.tagName || "");
        if (/^(INPUT|SELECT|TEXTAREA|BUTTON|A)$/i.test(tag)) {
          try { el.focus({ preventScroll: true }); } catch (error) { /* 忽略 */ }
        }
      }
    };
  }
  scrollSearchTargetSettled(targetEl, scrollOpts);
  return true;
}

function applyPendingViewFocus(view, rootNode) {
  const pending = state.pendingViewFocus;
  const viewId = compact(view && view.id);
  if (!pending || !viewId || compact(pending.viewId) !== viewId) return false;
  const targetId = compact(pending.target);
  state.pendingViewFocus = null;
  const scope = rootNode || $("#content");
  if (!scope) return false;
  const fallbackSelectors = parseFocusSelectorList(view && view.primaryFocusSelector)
    .concat(["[data-search-landing]", ".card"]);
  const targetEl = resolveSearchFocusTarget(targetId, scope, { fallbackSelectors });
  if (!targetEl) return false;
  return focusSettledSearchTarget(targetEl, {
    block: "center",
    highlight: true,
    scope,
    focusInteractive: Boolean(targetId),
  });
}

function applyPendingConfigFocus(rootNode) {
  const target = configSearchState.pendingTarget;
  if (!target || target.moduleId !== state.configModule) return;
  configSearchState.pendingTarget = null;

  const scope = rootNode || $("#content");
  if (!scope) return;
  const safeKey = String(target.fieldKey || "").replace(/["\\]/g, "\\$&");
  const fieldEl = scope.querySelector('[data-config-field="' + safeKey + '"]');
  if (!fieldEl) return;

  scrollSearchTargetSettled(fieldEl, {
    behavior: "instant",
    block: "center",
    scope,
    clearSelector: ".config-field.is-search-hit",
    useConfigHitTimer: true,
    onSettled: () => {
      const focusable =
        fieldEl.querySelector('.cfg-choice-card.is-active:not([disabled])') ||
        fieldEl.querySelector(
          'input:not([type="hidden"]):not([disabled]):not([aria-hidden="true"]):not([tabindex="-1"]):not(.cfg-range), select:not([disabled]):not([aria-hidden="true"]):not([tabindex="-1"]), textarea:not([disabled]):not([aria-hidden="true"]):not([tabindex="-1"]), button:not([disabled]):not([aria-hidden="true"]):not([tabindex="-1"])'
        );
      if (focusable && typeof focusable.focus === "function") {
        try { focusable.focus({ preventScroll: true }); } catch (error) { /* 忽略 */ }
      }
    },
  });
}

function mountConfigSearchTrigger() {
  const foot = $(".rail-foot");
  if (foot && !$("#configSearchBtn")) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.id = "configSearchBtn";
    btn.className = "rail-search-btn";
    btn.title = "搜索全部配置项 (" + shortcutBadgeText() + ")";
    btn.setAttribute("aria-label", "搜索配置");
    btn.innerHTML =
      icon("search", "rail-search-icon") +
      '<span class="rail-search-label">搜索配置</span>' +
      '<kbd class="rail-search-kbd">' + esc(shortcutBadgeText()) + "</kbd>";
    btn.addEventListener("click", () => openConfigSearch());
    foot.insertBefore(btn, foot.firstChild);
  }

  const actions = $(".topbar-actions");
  const tools = $(".topbar-tools");
  const mountHost = actions || tools;
  if (mountHost && !$("#topbarConfigSearchBtn")) {
    const topBtn = document.createElement("button");
    topBtn.type = "button";
    topBtn.id = "topbarConfigSearchBtn";
    topBtn.className = "tool-btn topbar-config-search-btn";
    topBtn.title = "搜索全部配置项 (" + shortcutBadgeText() + ")";
    topBtn.setAttribute("aria-label", "搜索配置");
    topBtn.innerHTML = icon("search", "topbar-search-icon") + "<span>配置</span>";
    topBtn.addEventListener("click", () => openConfigSearch());
    const refreshBtn = $("#refreshBtn", mountHost);
    if (refreshBtn && refreshBtn.parentNode === mountHost) {
      mountHost.insertBefore(topBtn, refreshBtn);
    } else {
      mountHost.appendChild(topBtn);
    }
  }
}

function isTopLayerL0ModalOpen() {
  if (typeof document === "undefined" || !document || typeof document.querySelector !== "function") return false;
  try {
    if (document.querySelector(".inline-confirm-overlay:not(.is-closing)")) return true;
    if (document.querySelector("#mcBiOverlay:not([hidden])")) return true;
    if (document.querySelector("#assemblyViewer:not([hidden]):not(.is-closing)")) return true;
  } catch (_) {}
  return false;
}

function initConfigSearch() {
  if (configSearchState.initialized) return;
  configSearchState.initialized = true;
  mountConfigSearchTrigger();

  // ShortcutCoordinator: L0 Modals > L1 Palette (Ctrl+K global sovereign) > L2 Canvas Local (/) > L3 Page
  document.addEventListener("keydown", (event) => {
    const key = String(event.key || "");
    if ((event.ctrlKey || event.metaKey) && !event.altKey && key.toLowerCase() === "k") {
      if (isTopLayerL0ModalOpen()) return;
      event.preventDefault();
      stopEventPropagation(event, true);
      if (configSearchState.open) {
        const input = $("#configSearchInput");
        if (input) {
          input.focus();
          input.select();
        }
      } else {
        openConfigSearch();
      }
      return;
    }

    if (key === "Escape" && configSearchState.open) {
      if (isImeComposing(event, configSearchState.imeState)) return;
      if (isTopLayerL0ModalOpen()) return;
      event.preventDefault();
      stopEventPropagation(event, true);
      closeConfigSearch();
      return;
    }

    if (
      key === "/" &&
      !isImeComposing(event, false) &&
      !event.ctrlKey &&
      !event.metaKey &&
      !event.altKey &&
      !configSearchState.open &&
      !isTopLayerL0ModalOpen() &&
      !isEditableElement(event.target) &&
      state.view !== "atlas" &&
      !(state.mode === "cinema" && state.view === "overview")
    ) {
      event.preventDefault();
      stopEventPropagation(event, false);
      openConfigSearch();
    }
  });
}

/* ============================================================
   视图：权限拓扑
   ============================================================ */
function createAclViewHost(nodeRef) {
  return {
    $,
    $$,
    kpi,
    badge,
    card,
    emptyState,
    fmtInt,
    toast,
    withBusy,
    bindSmoothDetails,
    registerCleanup: registerViewCleanup,
    api: {
      aclExplain: (ownerScope, ownerId, readerScope, readerId) =>
        apiGet(
          "/acl/explain?owner_scope=" + encodeURIComponent(ownerScope) +
          "&owner_id=" + encodeURIComponent(ownerId) +
          "&reader_scope=" + encodeURIComponent(readerScope) +
          "&reader_id=" + encodeURIComponent(readerId)
        ),
      aclUpsert: (payload) => apiPost("/acl/upsert", payload),
      aclDelete: (payload) => apiPost("/acl/delete", payload),
      aclPolicy: (payload) => apiPost("/acl/policy", payload),
      aclPolicyDelete: (payload) => apiPost("/acl/policy/delete", payload),
      aclBatch: (payload) => apiPost("/acl/batch", payload),
      updateScopeControl: (values) => apiPost("/config/module/update", { module: "scope_control", values }),
    },
    refreshInPlace() {
      invalidatePool();
      return go("acl", { inPlace: true });
    },
    openMemoryInspect(opts) {
      const cfg = opts || {};
      state.filters.scope = cfg.scope || "";
      state.filters.q = cfg.q || "";
      state.filters.target = cfg.target || "";
      state.filters.visibility = "";
      state.filters.lifecycle = "";
      state.filters.memoryType = "";
      return go("inspect");
    },
    rerenderLocal(cachedData) {
      const targetNode = nodeRef.current;
      const aclMod = window.MemoryAclView;
      if (!targetNode || !aclMod) return;
      const hostEl = $("#content");
      const prevScroll = hostEl ? hostEl.scrollTop : 0;
      const active = document.activeElement;
      const activeId = active && active.id && targetNode.contains(active) ? active.id : "";
      const selStart = activeId && typeof active.selectionStart === "number" ? active.selectionStart : null;
      const selEnd = activeId && typeof active.selectionEnd === "number" ? active.selectionEnd : null;
      runActiveViewCleanups();
      const nextHost = createAclViewHost(nodeRef);
      targetNode.innerHTML = aclMod.render(cachedData, nextHost);
      aclMod.mount(targetNode, cachedData, nextHost);
      if (hostEl) hostEl.scrollTop = prevScroll;
      if (activeId) {
        const nextInput = $("#" + activeId.replace(/[^a-zA-Z0-9_-]/g, "\\$&"), targetNode);
        if (nextInput && typeof nextInput.focus === "function") {
          try { nextInput.focus({ preventScroll: true }); } catch (_) { nextInput.focus(); }
          if (selStart !== null && typeof nextInput.setSelectionRange === "function") {
            try { nextInput.setSelectionRange(selStart, selEnd === null ? selStart : selEnd); } catch (_) {}
          }
        }
      }
    },
  };
}

defineView("acl", {
  title: "权限拓扑",
  navLabel: "权限拓扑",
  eyebrow: "Settings · ACL",
  hint: "决定在某个窗口聊天时，她能否想起其他窗口的事 —— 所见即实际生效结果",
  primaryFocusSelector: ".acl-root .card, .card",
  async load(_opts, reqCtx) {
    const reqOpts = reqCtx && reqCtx.signal ? { signal: reqCtx.signal } : undefined;
    const result = await apiTry(() => apiGet("/acl/matrix", reqOpts), null);
    if (!result) return { error: "权限矩阵读取失败" };
    return result;
  },
  render(data, opts) {
    if (data.error) return card("权限拓扑", "", emptyState("读取失败", data.error));
    const aclMod = window.MemoryAclView;
    if (!aclMod || typeof aclMod.render !== "function") {
      return card("权限拓扑", "", emptyState("模块未加载", "请刷新页面后重试。"));
    }
    const pendingTarget = state.pendingViewFocus?.viewId === "acl" ? compact(state.pendingViewFocus.target) : "";
    const wantSubmode = compact(opts && (opts.submode || opts.tab)).toLowerCase();
    if (typeof aclMod.setMode === "function") {
      if (wantSubmode === "matrix" || pendingTarget === "aclMxSearch" || pendingTarget === "matrix") {
        aclMod.setMode("matrix");
      } else if (wantSubmode === "window" || pendingTarget === "aclPickerSearch") {
        aclMod.setMode("window");
      }
    }
    return aclMod.render(data, createAclViewHost({ current: null }));
  },
  mount(node, data) {
    if (!data || data.error) return;
    const aclMod = window.MemoryAclView;
    if (!aclMod || typeof aclMod.mount !== "function") return;
    aclMod.mount(node, data, createAclViewHost({ current: node }));
    if (state.pendingViewFocus?.viewId === "acl") {
      const targetId = compact(state.pendingViewFocus.target);
      state.pendingViewFocus = null;
      const resolveAclTarget = () => {
        if (targetId === "aclMxSearch" || targetId === "matrix") {
          return typeof resolveSearchFocusTarget === "function"
            ? resolveSearchFocusTarget("aclMxSearch", node, { fallbackSelectors: ["#aclPickerSearch", ".acl-root .card", ".card"] })
            : $("#aclMxSearch", node) || $("#aclPickerSearch", node) || $(".acl-root .card", node) || $(".card", node);
        }
        if (targetId === "aclQuery" || targetId === "aclPickerSearch") {
          return typeof resolveSearchFocusTarget === "function"
            ? resolveSearchFocusTarget("aclPickerSearch", node, { fallbackSelectors: ["#aclMxSearch", ".acl-root .card", ".card"] })
            : $("#aclPickerSearch", node) || $("#aclMxSearch", node) || $(".acl-root .card", node) || $(".card", node);
        }
        return typeof resolveSearchFocusTarget === "function"
          ? resolveSearchFocusTarget(targetId, node, { fallbackSelectors: [".acl-root .card", ".card"] })
          : (targetId ? $("#" + targetId.replace(/[^a-zA-Z0-9_-]/g, "\\$&"), node) : null) || $(".acl-root .card", node) || $(".card", node);
      };
      const target = resolveAclTarget();
      if (target) {
        if (typeof scrollSearchTargetSettled === "function") {
          scrollSearchTargetSettled(target, {
            block: "center",
            highlight: true,
            scope: node,
            onSettled: () => {
              if (typeof target.focus === "function") {
                try { target.focus({ preventScroll: true }); } catch (err) { /* 忽略 */ }
              }
            },
          });
        } else {
          requestAnimationFrame(() => {
            if (target.isConnected === false) return;
            target.scrollIntoView({ behavior: prefersReducedMotion() ? "auto" : "smooth", block: "center" });
            if (target.classList) {
              target.classList.remove("is-search-hit");
              void target.offsetWidth;
              target.classList.add("is-search-hit");
              if (typeof window !== "undefined" && window && typeof window.setTimeout === "function") {
                window.setTimeout(() => target.classList.remove("is-search-hit"), 2200);
              }
            }
            if (typeof target.focus === "function") {
              try { target.focus({ preventScroll: true }); } catch (err) { /* 忽略 */ }
            }
          });
        }
      }
    }
  },
});

/* ============================================================
   视图：性能调优
   ============================================================ */
const perfUiState = {
  draftProfile: "",
  preserveOnSwitch: false,
  advancedOpen: false,
  lastHotReload: null,
  tunerMode: "standard",
  tunerBusy: false,
  tunerBusyAction: "",
  tunerState: null,
  tunerRun: null,
  tunerError: "",
};

function resolvePerfWalHealth(data) {
  const lab = typeof getMicroscopeLab === "function" ? getMicroscopeLab() : null;
  return lab && typeof lab.resolvePerfWalHealth === "function" ? lab.resolvePerfWalHealth(data) : null;
}

function renderPerfWalHealthBadgeHtml(wal, opts) {
  const lab = typeof getMicroscopeLab === "function" ? getMicroscopeLab() : null;
  return lab && typeof lab.renderPerfWalHealthBadgeHtml === "function"
    ? lab.renderPerfWalHealthBadgeHtml(wal, opts)
    : "";
}

function renderPerfWalFallbackNoteHtml(wal) {
  const lab = typeof getMicroscopeLab === "function" ? getMicroscopeLab() : null;
  return lab && typeof lab.renderPerfWalFallbackNoteHtml === "function"
    ? lab.renderPerfWalFallbackNoteHtml(wal)
    : "";
}

function renderPerfAutoTunerCardHtml(tunerData) {
  const lab = typeof getMicroscopeLab === "function" ? getMicroscopeLab() : null;
  return lab && typeof lab.renderPerfAutoTunerCardHtml === "function"
    ? lab.renderPerfAutoTunerCardHtml(tunerData, perfUiState)
    : "";
}

function fmtMemMb(mb) {
  const n = Number(mb);
  if (!Number.isFinite(n) || n <= 0) return "未知内存";
  if (n < 1024) return Math.round(n) + " MiB";
  return num(n / 1024, 1) + " GiB";
}

function fmtPerfValue(param, rawVal) {
  if (param.value_type === "bool") return rawVal ? "已开启" : "已关闭";
  if (param.value_type === "enum") {
    const opts = Array.isArray(param.options) ? param.options : [];
    const hit = opts.find((o) => String(o.value) === String(rawVal));
    return hit ? compact(hit.label, String(rawVal)) : compact(rawVal, "-");
  }
  const scale = Number(param.display_scale) || 1;
  const numeric = Number(rawVal);
  if (!Number.isFinite(numeric)) return "-";
  const shown = scale > 1 ? num(numeric / scale, 1) : num(numeric, param.value_type === "float" ? 1 : 0);
  return param.unit ? shown + " " + param.unit : shown;
}

function isPerfZeroAutoParam(param) {
  return Boolean(
    param &&
    param.zero_means_auto &&
    (param.value_type === "int" || param.value_type === "float")
  );
}

function toDisplayInputValue(param, rawVal) {
  const scale = Number(param.display_scale) || 1;
  if (param.value_type === "int" || param.value_type === "float") {
    const numeric = Number(rawVal);
    if (!Number.isFinite(numeric)) return "";
    if (scale > 1) return String(Math.round(numeric / scale));
    return String(numeric);
  }
  return String(rawVal ?? "");
}

function parseInputToRawValue(param, el) {
  if (!el) return null;
  if (param.value_type === "bool") return Boolean(el.checked);
  if (param.value_type === "enum") return String(el.value || "");
  const text = String(el.value ?? "").trim();
  if (!text) return null;
  const numeric = Number(text);
  if (!Number.isFinite(numeric)) return null;
  if (isPerfZeroAutoParam(param) && numeric <= 0) return null;
  const scale = Number(param.display_scale) || 1;
  if (param.value_type === "int") return Math.round(numeric * scale);
  return Math.round(numeric * 100) / 100;
}

function perfValuesEqual(param, a, b) {
  if (param.value_type === "bool") return Boolean(a) === Boolean(b);
  if (param.value_type === "float") return Math.abs(Number(a) - Number(b)) < 1e-6;
  if (param.value_type === "int") return Math.round(Number(a)) === Math.round(Number(b));
  return String(a ?? "").trim().toLowerCase() === String(b ?? "").trim().toLowerCase();
}

defineView("performance", {
  title: "性能调优",
  navLabel: "性能调优",
  eyebrow: "Settings · Performance",
  hint: "按机器配置选择 5 档统一性能策略，也可展开微调数据库与检索底层参数",
  primaryFocusSelector: "#perfTierGrid, .card",
  async load(_opts, reqCtx) {
    const reqOpts = reqCtx && reqCtx.signal ? { signal: reqCtx.signal } : undefined;
    perfUiState.draftProfile = "";
    perfUiState.preserveOnSwitch = false;
    perfUiState.tunerBusy = false;
    perfUiState.tunerBusyAction = "";
    perfUiState.tunerError = "";
    const [res, tunerRes] = await Promise.all([
      apiGet("/performance/tuning", reqOpts),
      typeof apiTry === "function"
        ? apiTry(() => apiGet("/performance/auto-tune", reqOpts), null)
        : Promise.resolve(null),
    ]);
    const tuning = (res && res.tuning) || res || {};
    const tunerObj = tunerRes && typeof tunerRes === "object" ? (tunerRes.tuner || tunerRes) : null;
    perfUiState.tunerState = tunerObj;
    if (tunerObj && tunerObj.active_preset && !perfUiState.tunerMode) {
      perfUiState.tunerMode = compact(tunerObj.active_preset, "standard");
    }
    if (tunerObj && tunerObj.last_run && !perfUiState.tunerRun) {
      perfUiState.tunerRun = tunerObj.last_run;
    }
    return Object.assign({}, tuning, { _autoTuner: tunerObj });
  },
  render(data) {
    const hw = data.hardware || {};
    const tiers = Array.isArray(data.tiers) ? data.tiers : [];
    const groups = Array.isArray(data.groups) ? data.groups : [];
    const params = Array.isArray(data.params) ? data.params : [];
    const clamped = Array.isArray(data.clamped_fields) ? data.clamped_fields : [];
    const dbSummary = data.db_summary || {};
    const walHealth = resolvePerfWalHealth(data);
    const autoTunerData = data._autoTuner !== undefined ? data._autoTuner : perfUiState.tunerState;
    const savedProfile = compact(data.profile, "auto");
    const activeProfile = perfUiState.draftProfile || savedProfile;
    const effectiveTierLabel = compact(data.effective_tier_label || data.effective_tier, "均衡推荐");
    const profileLabel = compact(data.profile_label || savedProfile, "智能自动");
    const overrideCount = Math.max(0, int(data.override_count));
    const switchingWithOverrides = activeProfile !== savedProfile && overrideCount > 0;

    const memSourceTag = {
      cgroup_v2: "容器 cgroup v2 限额",
      cgroup_v1: "容器 cgroup v1 限额",
      windows: "主机物理内存",
      proc_meminfo: "主机物理内存",
      sysconf: "主机物理内存",
    }[hw.memory_source] || "自动识别";

    const statusBadgeText = overrideCount > 0
      ? "基于「" + effectiveTierLabel + "」· 已微调 " + overrideCount + " 项"
      : savedProfile === "auto"
      ? "智能自动 · 当前生效：" + effectiveTierLabel
      : "当前生效：" + profileLabel;

    const hero =
      '<section class="card perf-hero">' +
        '<div class="perf-hero-top">' +
          '<div class="perf-hero-copy">' +
            '<div class="perf-hw-chips">' +
              '<span class="perf-chip is-accent">可用内存：' + esc(fmtMemMb(hw.effective_memory_mb)) + "</span>" +
              '<span class="perf-chip">CPU：' + esc(fmtInt(hw.cpu_count || 2)) + " 核</span>" +
              '<span class="perf-chip">' + esc(memSourceTag) + "</span>" +
              (hw.is_32bit ? '<span class="perf-chip is-warn">32 位环境 · 自动关 mmap</span>' : "") +
              renderPerfWalHealthBadgeHtml(walHealth) +
            "</div>" +
            renderPerfWalFallbackNoteHtml(walHealth) +
            '<p class="perf-hero-reason">' + esc(compact(hw.recommendation_reason, "已根据当前硬件自动评估推荐性能档位。")) + "</p>" +
            '<p class="perf-orthogonal-note">' + esc(compact(data.orthogonal_notice, "功能预设管「记多少、用哪些能力」，性能档位管「跑多快、占多少内存硬盘」，两者互不冲突。")) + "</p>" +
          "</div>" +
          '<div class="perf-status-pill' + (overrideCount > 0 ? " is-overridden" : "") + '">' +
            '<span class="perf-status-dot" aria-hidden="true"></span>' +
            '<span>' + esc(statusBadgeText) + "</span>" +
          "</div>" +
        "</div>" +
      "</section>";

    const ramClamped = clamped.filter((c) => !c || c.kind !== "range_bound");
    const rangeClamped = clamped.filter((c) => c && c.kind === "range_bound");
    const clampBanner =
      (ramClamped.length
        ? '<section class="perf-clamp-banner" role="status">' +
            '<div class="perf-clamp-head"><b>已触发防爆内存安全限幅（' + ramClamped.length + ' 项）</b><span>为防止低配机器 OOM 崩溃，系统已按本机可用内存自动收紧下列参数：</span></div>' +
            '<ul class="perf-clamp-list">' +
              ramClamped.map((c) => "<li>" + esc(c.reason || (c.label + " 已自动限幅")) + "</li>").join("") +
            "</ul>" +
          "</section>"
        : "") +
      (rangeClamped.length
        ? '<section class="perf-clamp-banner is-range-bound" role="status">' +
            '<div class="perf-clamp-head"><b>已触发参数安全范围自动调整（' + rangeClamped.length + ' 项）</b><span>下列参数超出了允许的安全范围，系统已自动调整至边界值（填 0 可恢复跟随档位默认）：</span></div>' +
            '<ul class="perf-clamp-list">' +
              rangeClamped.map((c) => "<li>" + esc(c.reason || (c.label + " 已自动调整")) + "</li>").join("") +
            "</ul>" +
          "</section>"
        : "");

    const tierCards = tiers
      .map((tier) => {
        const isSel = tier.id === activeProfile;
        const isRecommended = tier.id === hw.recommended_tier;
        const extraTag = tier.id === "auto"
          ? "自动匹配：" + (tiers.find((t) => t.id === hw.recommended_tier)?.label || effectiveTierLabel)
          : isRecommended
          ? "本机推荐"
          : tier.badge;
        return (
          '<button type="button" class="perf-tier-card' + (isSel ? " is-active" : "") + '"' +
          ' role="radio" aria-checked="' + (isSel ? "true" : "false") + '"' +
          ' data-perf-tier="' + esc(tier.id) + '">' +
            '<div class="perf-tier-head">' +
              '<span class="cfg-choice-dot" aria-hidden="true"></span>' +
              '<strong class="perf-tier-title">' + esc(tier.label) + "</strong>" +
              (extraTag ? '<span class="perf-tier-badge' + (isRecommended || tier.id === "auto" ? " is-rec" : "") + '">' + esc(extraTag) + "</span>" : "") +
            "</div>" +
            '<div class="perf-tier-tagline">' + esc(tier.tagline) + "</div>" +
            '<div class="perf-tier-scene">' + esc(tier.target_scene) + "</div>" +
            '<div class="perf-tier-highlights">' +
              (Array.isArray(tier.highlights) ? tier.highlights.map((h) => "<span>" + esc(h) + "</span>").join("") : "") +
            "</div>" +
          "</button>"
        );
      })
      .join("");

    const switchBar =
      '<div class="perf-switch-bar" id="perfSwitchBar"' + (switchingWithOverrides ? "" : " hidden") + ">" +
        '<span class="perf-switch-msg">检测到当前有 <b>' + overrideCount + "</b> 项手动微调，切换到新档位时：</span>" +
        '<div class="perf-switch-choices" role="radiogroup" aria-label="切换档位时的微调处理">' +
          '<button type="button" class="btn is-sm' + (!perfUiState.preserveOnSwitch ? " is-primary" : "") + '" data-perf-preserve="0">全部恢复新档位默认（推荐）</button>' +
          '<button type="button" class="btn is-sm' + (perfUiState.preserveOnSwitch ? " is-primary" : "") + '" data-perf-preserve="1">保留我的微调项</button>' +
        "</div>" +
      "</div>";

    const renderParamControl = (param) => {
      const id = "perf_field_" + param.key.replace(/[^a-zA-Z0-9_]/g, "_");
      const val = param.effective_value;
      if (param.value_type === "bool") {
        return (
          '<label class="switch">' +
            '<input type="checkbox" id="' + esc(id) + '" data-perf-input="' + esc(param.key) + '"' + (val ? " checked" : "") + " />" +
            '<span class="switch-track"></span>' +
            '<span class="perf-switch-text">' + (val ? "已开启" : "已关闭") + "</span>" +
          "</label>"
        );
      }
      if (param.value_type === "enum") {
        const opts = Array.isArray(param.options) ? param.options : [];
        return (
          '<select id="' + esc(id) + '" data-perf-input="' + esc(param.key) + '">' +
            opts
              .map((opt) => '<option value="' + esc(opt.value) + '"' + (String(val) === String(opt.value) ? " selected" : "") + ">" + esc(opt.label) + "</option>")
              .join("") +
          "</select>"
        );
      }
      const scale = Number(param.display_scale) || 1;
      const zeroAuto = isPerfZeroAutoParam(param);
      const minVal = zeroAuto ? 0 : (param.min != null ? (scale > 1 ? Math.round(param.min / scale) : param.min) : null);
      const minAttr = minVal != null ? ' min="' + esc(minVal) + '"' : "";
      const maxAttr = param.max != null ? ' max="' + esc(scale > 1 ? Math.round(param.max / scale) : param.max) + '"' : "";
      const stepAttr = param.step != null ? ' step="' + esc(scale > 1 ? Math.max(1, Math.round(param.step / scale)) : param.step) + '"' : "";
      const shownInputVal = zeroAuto
        ? (param.overridden ? toDisplayInputValue(param, val) : "0")
        : toDisplayInputValue(param, val);
      const placeholderAttr = zeroAuto ? ' placeholder="0（跟随档位）"' : "";
      return (
        '<div class="perf-num-col">' +
          '<div class="perf-num-wrap">' +
            '<input type="number" id="' + esc(id) + '" data-perf-input="' + esc(param.key) + '" value="' + esc(shownInputVal) + '"' + minAttr + maxAttr + stepAttr + placeholderAttr + " />" +
            (param.unit ? '<span class="perf-unit">' + esc(param.unit) + "</span>" : "") +
          "</div>" +
          (zeroAuto
            ? '<div class="perf-zero-hint">0 = 跟随档位（推荐 <b data-perf-auto-rec="' + esc(param.key) + '">' + esc(fmtPerfValue(param, param.tier_default)) + "</b>）</div>"
            : "") +
        "</div>"
      );
    };

    const atlasTierLabel = compact(data.atlas_effective_tier_label || effectiveTierLabel, "均衡推荐");
    const atlasPerfTierSaved = compact(data.atlas_perf_tier, "follow_global");
    const atlasOverrideCount = params.filter((p) => p.group === "atlas" && p.overridden).length;

    const groupsHtml = groups
      .map((grp) => {
        const grpParams = params.filter((p) => p.group === grp.id);
        if (!grpParams.length) return "";
        const isAtlasGrp = grp.id === "atlas";
        const rows = grpParams
          .map((p) => {
            const overridden = Boolean(p.overridden);
            const isClamped = Boolean(p.clamped);
            return (
              '<div class="perf-param' + (overridden ? " is-overridden" : "") + (isClamped ? " is-clamped" : "") + '" data-perf-param="' + esc(p.key) + '">' +
                '<div class="perf-param-info">' +
                  '<div class="perf-param-head">' +
                    '<strong class="perf-param-label">' + esc(p.label) + "</strong>" +
                    '<span class="perf-override-pill' + (overridden ? " is-on" : "") + '" data-perf-override-pill="' + esc(p.key) + '">' +
                      (overridden ? "● 已微调" : "跟随档位") +
                    "</span>" +
                    '<span class="perf-scope-pill' + (p.hot_reload ? " is-hot" : "") + '">' + esc(p.effect_scope || (p.hot_reload ? "立即生效" : "下次重启生效")) + "</span>" +
                    (isClamped ? '<span class="perf-clamp-pill">已安全限幅</span>' : "") +
                  "</div>" +
                  '<div class="perf-param-summary">' + esc(p.summary) + "</div>" +
                  '<div class="perf-param-effects">' +
                    '<span><b>▲</b> ' + esc(p.up_effect) + "</span>" +
                    '<span><b>▼</b> ' + esc(p.down_effect) + "</span>" +
                  "</div>" +
                  '<div class="perf-param-meta">' +
                    '<span>当前生效：<b data-perf-eff-val="' + esc(p.key) + '">' + esc(fmtPerfValue(p, p.effective_value)) + "</b></span>" +
                    '<span>档位默认：<span data-perf-tier-def="' + esc(p.key) + '">' + esc(fmtPerfValue(p, p.tier_default)) + "</span></span>" +
                    '<code class="mono">' + esc(p.key) + "</code>" +
                  "</div>" +
                "</div>" +
                '<div class="perf-param-ctrl">' +
                  renderParamControl(p) +
                  '<button type="button" class="btn is-sm perf-reset-one" data-perf-reset-key="' + esc(p.key) + '"' + (overridden ? "" : " disabled") + ">恢复跟随档位</button>" +
                "</div>" +
              "</div>"
            );
          })
          .join("");
        const atlasHeaderExtra = isAtlasGrp
          ? '<div class="perf-group-actions">' +
              '<span class="perf-atlas-effective-badge" id="perfAtlasEffectiveBadge">' +
                esc(atlasPerfTierSaved === "follow_global" ? "星图当前跟随：" + atlasTierLabel : "星图独立档位：" + atlasTierLabel) +
              "</span>" +
              '<button type="button" class="btn is-sm" id="perfAtlasResetBtn"' + (atlasOverrideCount > 0 ? "" : " disabled") + ">恢复跟随档位默认</button>" +
            "</div>"
          : "";
        return (
          '<section class="perf-group' + (isAtlasGrp ? " is-atlas-group" : "") + '"' +
          (isAtlasGrp ? ' id="perfAtlasTuningSection"' : "") +
          ' data-perf-group="' + esc(grp.id) + '">' +
            '<div class="perf-group-head-row">' +
              '<div class="perf-group-head"><h4>' + esc(grp.label) + "</h4><span>" + esc(grp.desc) + "</span></div>" +
              atlasHeaderExtra +
            "</div>" +
            '<div class="perf-group-list">' + rows + "</div>" +
          "</section>"
        );
      })
      .join("");

    const advancedDetails =
      '<details class="config-advanced perf-advanced" id="perfAdvancedDetails"' + (perfUiState.advancedOpen ? " open" : "") + ">" +
        "<summary>" +
          "<span>展开高级性能微调（" + params.length + " 项）</span>" +
          (overrideCount > 0 ? '<span class="perf-summary-badge">已微调 ' + overrideCount + " 项</span>" : '<span class="perf-summary-hint">一般选上面 5 档即可，有特殊需求再微调</span>') +
        "</summary>" +
        '<div class="config-advanced-body"><div class="config-advanced-inner">' +
          '<div class="perf-adv-toolbar">' +
            '<span>绿色标签项保存后立即热刷新连接池与缓存；灰色标签项在下次重启 AstrBot 时生效。</span>' +
            '<button type="button" class="btn is-sm" id="perfResetAllBtn"' + (overrideCount > 0 ? "" : " disabled") + ">全部恢复档位默认</button>" +
          "</div>" +
          groupsHtml +
        "</div></div>" +
      "</details>";

    const saveBar =
      '<div class="perf-save-bar">' +
        '<div class="perf-save-hint">' +
          (perfUiState.lastHotReload
            ? "上次热刷新：读连接池代次 #" + esc(fmtInt(perfUiState.lastHotReload.read_pool_generation || 0)) +
              "（" + esc(fmtInt(perfUiState.lastHotReload.read_pool_max || 0)) + " 路 · 页缓存 " +
              esc(fmtInt(perfUiState.lastHotReload.cache_size_mb || 0)) + " MB · mmap " +
              esc(fmtInt(perfUiState.lastHotReload.mmap_size_mb || 0)) + " MB）"
            : "保存后立即写入插件配置并热刷新 SQLite 缓存、并发读连接池与检索预算。") +
        "</div>" +
        '<div class="perf-save-actions">' +
          '<button type="button" class="btn is-sm" id="perfResetAllFooterBtn"' + (overrideCount > 0 ? "" : " disabled") + ">全部恢复档位默认</button>" +
          '<button type="button" class="btn is-primary" id="perfSaveBtn">保存并立即生效</button>' +
        "</div>" +
      "</div>";

    const dbStrip =
      '<section class="card perf-db-strip">' +
        '<div class="perf-db-strip-copy">' +
          '<div class="perf-db-strip-title">' + icon("db", "perf-db-icon") + "<b>数据库体积速览</b>" +
            '<span class="perf-db-total">' + esc(fmtBytes(dbSummary.grand_total_bytes || dbSummary.primary_total_bytes || 0)) + "</span>" +
            renderPerfWalHealthBadgeHtml(walHealth, { compact: true }) +
          "</div>" +
          '<div class="perf-db-strip-meta">' +
            "主库 " + esc(fmtBytes(dbSummary.primary_db_bytes || 0)) +
            " · WAL " + esc(fmtBytes(dbSummary.wal_bytes || 0)) +
            " · 副库 " + esc(fmtBytes(dbSummary.scoped_total_bytes || 0)) +
            " — 切换半精度 float16 或感觉库偏大时，可前往一键无损瘦身。" +
          "</div>" +
        "</div>" +
        '<button type="button" class="btn is-sm" id="perfGoDbHealthBtn">前往数据库体检与一键瘦身 →</button>' +
      "</section>";

    const autoTunerCard = renderPerfAutoTunerCardHtml(autoTunerData);

    return (
      '<div class="perf-view">' +
        hero +
        clampBanner +
        card(
          "选择性能档位",
          "点选最贴合你机器配置的档位；不确定时直接选「智能自动」即可",
          '<div class="perf-tier-grid" id="perfTierGrid" role="radiogroup" aria-label="性能档位选择">' + tierCards + "</div>" +
            switchBar +
            advancedDetails +
            saveBar,
          "",
          "perf-main-card"
        ) +
        autoTunerCard +
        dbStrip +
      "</div>"
    );
  },
  mount(node, data, opts) {
    const params = Array.isArray(data.params) ? data.params : [];
    const paramMap = {};
    params.forEach((p) => { paramMap[p.key] = p; });
    const savedProfile = compact(data.profile, "auto");
    let selectedProfile = perfUiState.draftProfile || savedProfile;
    const overrideCount = Math.max(0, int(data.override_count));

    // Track per-field edits made inside this view before clicking Save.
    const editedOverrides = Object.assign({}, data.overrides || {});
    const dirtyOverrides = {};
    const atlasTierDefaultsMap = (data && data.atlas_tier_defaults && typeof data.atlas_tier_defaults === "object") ? data.atlas_tier_defaults : {};
    const tierLabelById = {};
    (Array.isArray(data.tiers) ? data.tiers : []).forEach((t) => { tierLabelById[t.id] = t.label; });
    const recommendedGlobalTier = compact((data.hardware && data.hardware.recommended_tier) || data.effective_tier, "balanced");

    const resolveDraftAtlasTier = () => {
      const explicit = compact(editedOverrides["atlas.perf_tier"], "follow_global").toLowerCase();
      if (explicit && explicit !== "follow_global" && atlasTierDefaultsMap[explicit]) return explicit;
      return selectedProfile === "auto" ? recommendedGlobalTier : selectedProfile;
    };

    const getDynamicTierDefault = (key) => {
      const param = paramMap[key];
      if (!param) return null;
      if (param.group === "atlas" && key !== "atlas.perf_tier") {
        const tId = resolveDraftAtlasTier();
        const tbl = atlasTierDefaultsMap[tId];
        if (tbl && Object.prototype.hasOwnProperty.call(tbl, key)) return tbl[key];
      }
      return param.tier_default;
    };

    const syncAtlasResetButton = () => {
      const atlasResetBtn = $("#perfAtlasResetBtn", node);
      if (!atlasResetBtn) return;
      const anyAtlasOverridden = params.some(
        (p) => p.group === "atlas" && editedOverrides[p.key] !== null && editedOverrides[p.key] !== undefined
      );
      atlasResetBtn.disabled = !anyAtlasOverridden;
    };

    const syncAtlasLiveHints = () => {
      const explicit = compact(editedOverrides["atlas.perf_tier"], "follow_global").toLowerCase();
      const effTier = resolveDraftAtlasTier();
      const effLabel = tierLabelById[effTier] || effTier;
      const badge = $("#perfAtlasEffectiveBadge", node);
      if (badge) {
        badge.textContent = explicit && explicit !== "follow_global"
          ? "星图独立档位：" + effLabel
          : "星图当前跟随：" + effLabel;
      }
      params.forEach((p) => {
        if (p.group !== "atlas" || p.key === "atlas.perf_tier") return;
        const nextDef = getDynamicTierDefault(p.key);
        const safeKey = p.key.replace(/["\\]/g, "\\$&");
        const recEl = $('[data-perf-auto-rec="' + safeKey + '"]', node);
        if (recEl) recEl.textContent = fmtPerfValue(p, nextDef);
        const defEl = $('[data-perf-tier-def="' + safeKey + '"]', node);
        if (defEl) defEl.textContent = fmtPerfValue(p, nextDef);
        const isOver = editedOverrides[p.key] !== null && editedOverrides[p.key] !== undefined;
        const effEl = $('[data-perf-eff-val="' + safeKey + '"]', node);
        if (effEl) effEl.textContent = fmtPerfValue(p, isOver ? editedOverrides[p.key] : nextDef);
        if (!isOver && p.value_type === "bool") {
          const inp = $('[data-perf-input="' + safeKey + '"]', node);
          if (inp) {
            inp.checked = Boolean(nextDef);
            const lbl = inp.parentElement && inp.parentElement.querySelector(".perf-switch-text");
            if (lbl) lbl.textContent = inp.checked ? "已开启" : "已关闭";
          }
        }
      });
      syncAtlasResetButton();
    };

    const syncTierCards = (nextProfile, shouldFocus) => {
      selectedProfile = nextProfile;
      perfUiState.draftProfile = nextProfile;
      const cards = $$(".perf-tier-card", node);
      cards.forEach((btn) => {
        const active = btn.dataset.perfTier === nextProfile;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-checked", active ? "true" : "false");
        if (active && shouldFocus && typeof btn.focus === "function") btn.focus();
      });
      const shouldShowSwitchBar = nextProfile !== savedProfile && overrideCount > 0;
      const existingBar = $("#perfSwitchBar", node);
      if (existingBar) {
        existingBar.hidden = !shouldShowSwitchBar;
      }
      syncAtlasLiveHints();
    };

    const tierButtons = $$(".perf-tier-card", node);
    tierButtons.forEach((btn, idx) => {
      btn.addEventListener("click", () => syncTierCards(btn.dataset.perfTier, false));
      btn.addEventListener("keydown", (event) => {
        if (event.key === "ArrowRight" || event.key === "ArrowDown") {
          event.preventDefault();
          const next = tierButtons[(idx + 1) % tierButtons.length];
          syncTierCards(next.dataset.perfTier, true);
        } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
          event.preventDefault();
          const prev = tierButtons[(idx - 1 + tierButtons.length) % tierButtons.length];
          syncTierCards(prev.dataset.perfTier, true);
        }
      });
    });

    $$("[data-perf-preserve]", node).forEach((btn) => {
      btn.addEventListener("click", () => {
        perfUiState.preserveOnSwitch = btn.dataset.perfPreserve === "1";
        $$("[data-perf-preserve]", node).forEach((b) => {
          b.classList.toggle("is-primary", (b.dataset.perfPreserve === "1") === perfUiState.preserveOnSwitch);
        });
      });
    });

    const syncParamRow = (key, rawVal) => {
      const param = paramMap[key];
      if (!param) return;
      const tierDef = getDynamicTierDefault(key);
      const zeroAuto = isPerfZeroAutoParam(param);
      const isSentinel =
        rawVal === null ||
        (zeroAuto && Number(rawVal) <= 0) ||
        (key === "atlas.perf_tier" && String(rawVal || "").trim().toLowerCase() === "follow_global");
      const isDiff = !isSentinel && !perfValuesEqual(param, rawVal, tierDef);
      if (isDiff) {
        editedOverrides[key] = rawVal;
        dirtyOverrides[key] = rawVal;
      } else {
        editedOverrides[key] = null;
        dirtyOverrides[key] = null;
      }
      const safeKey = key.replace(/["\\]/g, "\\$&");
      const row = $('[data-perf-param="' + safeKey + '"]', node);
      if (row) row.classList.toggle("is-overridden", isDiff);
      const pill = $('[data-perf-override-pill="' + safeKey + '"]', node);
      if (pill) {
        pill.classList.toggle("is-on", isDiff);
        pill.textContent = isDiff ? "● 已微调" : "跟随档位";
      }
      const effEl = $('[data-perf-eff-val="' + safeKey + '"]', node);
      if (effEl) effEl.textContent = fmtPerfValue(param, isDiff ? rawVal : tierDef);
      const resetBtn = $('[data-perf-reset-key="' + safeKey + '"]', node);
      if (resetBtn) resetBtn.disabled = !isDiff;
      const anyOverridden = Object.keys(editedOverrides).some((k) => editedOverrides[k] !== null && editedOverrides[k] !== undefined);
      const r1 = $("#perfResetAllBtn", node);
      const r2 = $("#perfResetAllFooterBtn", node);
      if (r1) r1.disabled = !anyOverridden;
      if (r2) r2.disabled = !anyOverridden;
      if (key === "atlas.perf_tier" || param.group === "atlas") {
        syncAtlasLiveHints();
      }
    };

    $$("[data-perf-input]", node).forEach((input) => {
      const key = input.dataset.perfInput;
      const param = paramMap[key];
      if (!param) return;
      const onChange = () => {
        if (param.value_type === "bool") {
          const lbl = input.parentElement && input.parentElement.querySelector(".perf-switch-text");
          if (lbl) lbl.textContent = input.checked ? "已开启" : "已关闭";
        }
        syncParamRow(key, parseInputToRawValue(param, input));
      };
      input.addEventListener("change", onChange);
      if (input.type === "number") input.addEventListener("input", onChange);
    });

    const resetSingleParamUi = (key) => {
      const param = paramMap[key];
      if (!param) return;
      const tierDef = getDynamicTierDefault(key);
      const safeKey = key.replace(/["\\]/g, "\\$&");
      const input = $('[data-perf-input="' + safeKey + '"]', node);
      if (input) {
        if (param.value_type === "bool") {
          input.checked = Boolean(tierDef);
          const lbl = input.parentElement && input.parentElement.querySelector(".perf-switch-text");
          if (lbl) lbl.textContent = input.checked ? "已开启" : "已关闭";
        } else if (param.value_type === "enum") {
          input.value = String(tierDef);
        } else if (isPerfZeroAutoParam(param)) {
          input.value = "0";
        } else {
          input.value = toDisplayInputValue(param, tierDef);
        }
      }
      syncParamRow(key, null);
    };

    $$("[data-perf-reset-key]", node).forEach((btn) => {
      btn.addEventListener("click", () => resetSingleParamUi(btn.dataset.perfResetKey));
    });

    const atlasResetBtn = $("#perfAtlasResetBtn", node);
    if (atlasResetBtn) {
      atlasResetBtn.addEventListener("click", () => {
        // Reset atlas.perf_tier first so subordinate defaults resolve against the active global tier.
        resetSingleParamUi("atlas.perf_tier");
        params.forEach((p) => {
          if (p.group === "atlas" && p.key !== "atlas.perf_tier") {
            resetSingleParamUi(p.key);
          }
        });
      });
    }

    const advDetails = $("#perfAdvancedDetails", node);
    if (advDetails) {
      advDetails.addEventListener("toggle", () => {
        perfUiState.advancedOpen = Boolean(advDetails.open);
      });
    }
    bindSmoothDetails(node);

    const applyTuning = async (resetAll) => {
      const profileChanged = selectedProfile !== savedProfile;
      const payload = {
        profile: selectedProfile,
        reset_overrides: Boolean(resetAll),
        preserve_overrides: resetAll ? false : (profileChanged ? Boolean(perfUiState.preserveOnSwitch) : true),
      };
      if (!resetAll) {
        const sourceMap = (!profileChanged || perfUiState.preserveOnSwitch) ? editedOverrides : dirtyOverrides;
        const delta = {};
        Object.keys(sourceMap).forEach((k) => {
          delta[k] = sourceMap[k];
        });
        if (Object.keys(delta).length) payload.overrides = delta;
      }
      await withBusy(resetAll ? "正在恢复档位默认…" : "正在应用性能调优…", async () => {
        try {
          const res = await apiPost("/performance/tuning", payload);
          const tuning = (res && res.tuning) || res || {};
          perfUiState.draftProfile = "";
          perfUiState.preserveOnSwitch = false;
          perfUiState.lastHotReload = tuning.hot_reload || null;
          state.configSchema = null;
          invalidatePool();
          if (typeof clearAtlasClientCaches === "function") clearAtlasClientCaches();
          else if (window.MemoryAtlasView && typeof window.MemoryAtlasView.clearAllAtlasClientCaches === "function") {
            window.MemoryAtlasView.clearAllAtlasClientCaches();
          }
          const clampedItems = Array.isArray(tuning.clamped_fields) ? tuning.clamped_fields : [];
          const ramCount = clampedItems.filter((c) => !c || c.kind !== "range_bound").length;
          const rangeCount = clampedItems.filter((c) => c && c.kind === "range_bound").length;
          if (ramCount > 0 && rangeCount > 0) {
            toast("性能调优已生效（" + ramCount + " 项防爆内存限幅，" + rangeCount + " 项按安全范围调整）", "ok");
          } else if (ramCount > 0) {
            toast("性能调优已生效（" + ramCount + " 项已触发防爆内存限幅）", "ok");
          } else if (rangeCount > 0) {
            toast("性能调优已生效（" + rangeCount + " 项已按安全范围自动调整）", "ok");
          } else {
            toast(resetAll ? "已恢复所选档位全部默认参数" : "性能调优已保存并热生效", "ok");
          }
          await go("performance", { inPlace: true });
        } catch (error) {
          toast("性能调优保存失败：" + error.message, "error");
        }
      });
    };

    const saveBtn = $("#perfSaveBtn", node);
    if (saveBtn) saveBtn.addEventListener("click", () => applyTuning(false));
    const resetAllBtn = $("#perfResetAllBtn", node);
    if (resetAllBtn) resetAllBtn.addEventListener("click", () => applyTuning(true));
    const resetAllFooterBtn = $("#perfResetAllFooterBtn", node);
    if (resetAllFooterBtn) resetAllFooterBtn.addEventListener("click", () => applyTuning(true));

    const goDbBtn = $("#perfGoDbHealthBtn", node);
    if (goDbBtn) {
      goDbBtn.addEventListener("click", () => {
        state.pendingViewFocus = { viewId: "migrate", target: "dbHealthCard" };
        go("migrate");
      });
    }

    const lab = typeof getMicroscopeLab === "function" ? getMicroscopeLab() : null;
    if (lab && typeof lab.bindPerfAutoTunerControls === "function") {
      lab.bindPerfAutoTunerControls(node, perfUiState);
    }

    applyPendingPerformanceFocus(node, opts);
  },
});

function applyPendingPerformanceFocus(rootNode, opts) {
  const hasPerfPending = Boolean(state.pendingViewFocus && state.pendingViewFocus.viewId === "performance");
  const target =
    (hasPerfPending ? compact(state.pendingViewFocus.target) : "") ||
    compact(opts && opts.focusAction) ||
    (hasPerfPending ? "perfTierGrid" : "");
  if (hasPerfPending) {
    state.pendingViewFocus = null;
  }
  const scope = rootNode || $("#content");
  if (!scope || !target) return;

  const focusSettled = (el, extraOpts) => {
    if (!el) return;
    if (typeof scrollSearchTargetSettled === "function") {
      scrollSearchTargetSettled(el, Object.assign({ block: "center", scope }, extraOpts || {}));
      return;
    }
    // 独立子模块测试回退路径：与 scrollSearchTargetSettled 保持完全一致的双 rAF 与吸顶避让语义
    const o = extraOpts || {};
    if (typeof el.closest === "function") {
      let d = el.closest("details.config-advanced") || el.closest("details");
      while (d) {
        if (typeof d.__cancelSmoothAnim === "function") d.__cancelSmoothAnim();
        if (!d.open) d.open = true;
        d = d.parentElement && typeof d.parentElement.closest === "function" ? d.parentElement.closest("details") : null;
      }
    }
    const reduced = typeof prefersReducedMotion === "function" && Boolean(prefersReducedMotion());
    const run = () => {
      if (el.isConnected === false) return;
      if (typeof el.scrollIntoView === "function") {
        try { el.scrollIntoView({ behavior: reduced ? "auto" : "smooth", block: o.block || "center" }); } catch (err) { /* 忽略 */ }
      }
      if (typeof el.getBoundingClientRect === "function") {
        const rect = el.getBoundingClientRect();
        let stickyBottom = 76;
        const hasWin = typeof window !== "undefined" && window;
        const hasDoc = typeof document !== "undefined" && document;
        if (hasWin && typeof window.getComputedStyle === "function" && hasDoc && document.documentElement) {
          try {
            const parsed = parseFloat(window.getComputedStyle(document.documentElement).getPropertyValue("--mc-sticky-clearance"));
            if (Number.isFinite(parsed) && parsed > 0) stickyBottom = parsed;
          } catch (err) { /* 忽略 */ }
        }
        if (hasDoc && typeof document.querySelector === "function") {
          try {
            const tb = document.querySelector(".topbar");
            if (tb && typeof tb.getBoundingClientRect === "function") {
              const tbRect = tb.getBoundingClientRect();
              if (tbRect && Number.isFinite(tbRect.bottom) && tbRect.bottom > 0 && tbRect.top <= 4 && tbRect.bottom <= 220) {
                stickyBottom = Math.max(stickyBottom, Math.ceil(tbRect.bottom) + 8);
              }
            }
          } catch (err) { /* 忽略 */ }
        }
        if (rect && Number.isFinite(rect.top) && rect.top < stickyBottom) {
          const delta = rect.top - stickyBottom;
          if (hasWin && typeof window.scrollBy === "function") {
            try { window.scrollBy(0, delta); } catch (err) { /* 忽略 */ }
          }
        }
      }
      if (o.clearSelector) {
        $$(o.clearSelector, scope).forEach((node) => node.classList.remove("is-search-hit"));
      } else {
        el.classList.remove("is-search-hit");
      }
      void el.offsetWidth;
      el.classList.add("is-search-hit");
      window.setTimeout(() => el.classList.remove("is-search-hit"), 2200);
      if (typeof o.onSettled === "function") o.onSettled(el);
    };
    if (typeof requestAnimationFrame === "function") {
      requestAnimationFrame(() => requestAnimationFrame(run));
    } else {
      run();
    }
  };

  if (target === "perfTierGrid") {
    const gridEl = $("#perfTierGrid", scope);
    if (gridEl) {
      focusSettled(gridEl);
    }
    return;
  }

  if (target.startsWith("tier:")) {
    const tierId = target.slice(5);
    const cardEl = $('[data-perf-tier="' + tierId.replace(/["\\]/g, "\\$&") + '"]', scope);
    if (cardEl) {
      focusSettled(cardEl, {
        onSettled: () => {
          if (typeof cardEl.focus === "function") {
            try { cardEl.focus({ preventScroll: true }); } catch (err) { /* 忽略 */ }
          }
        },
      });
    }
    return;
  }

  if (target.startsWith("group:")) {
    const groupId = target.slice(6);
    const advDetails = $("#perfAdvancedDetails", scope);
    if (advDetails) {
      if (typeof advDetails.__cancelSmoothAnim === "function") advDetails.__cancelSmoothAnim();
      advDetails.open = true;
      perfUiState.advancedOpen = true;
    }
    const safeGroup = groupId.replace(/["\\]/g, "\\$&");
    const groupEl = $('[data-perf-group="' + safeGroup + '"]', scope) || advDetails;
    if (groupEl) {
      focusSettled(groupEl);
    }
    return;
  }

  if (target.startsWith("param:")) {
    const paramKey = target.slice(6);
    const advDetails = $("#perfAdvancedDetails", scope);
    if (advDetails) {
      if (typeof advDetails.__cancelSmoothAnim === "function") advDetails.__cancelSmoothAnim();
      advDetails.open = true;
      perfUiState.advancedOpen = true;
    }
    const safeKey = paramKey.replace(/["\\]/g, "\\$&");
    const paramEl = $('[data-perf-param="' + safeKey + '"]', scope);
    if (paramEl) {
      focusSettled(paramEl, {
        clearSelector: ".perf-param.is-search-hit",
        onSettled: () => {
          const focusable =
            typeof paramEl.querySelector === "function"
              ? paramEl.querySelector("[data-perf-input]:not([disabled]), input:not([disabled]), select:not([disabled]), button:not([disabled])")
              : null;
          if (focusable && typeof focusable.focus === "function") {
            try { focusable.focus({ preventScroll: true }); } catch (err) { /* 忽略 */ }
          }
        },
      });
    }
  }
}

/* ============================================================
   启动
   ============================================================ */
function bindShell() {
  const toggleTheme = () => {
    applyTheme(state.theme === "dark" ? "light" : "dark");
  };
  $("#themeToggle").addEventListener("click", toggleTheme);
  $("#topbarThemeBtn")?.addEventListener("click", toggleTheme);

  const drawerNode = $("#drawer");
  if (drawerNode && !drawerNode.classList.contains("is-open")) drawerNode.inert = true;
  $("#drawerClose").addEventListener("click", closeDrawer);
  $("#scrim").addEventListener("click", closeDrawer);
  $("#assemblyViewerClose")?.addEventListener("click", closeAssemblyViewer);
  $("#assemblyViewerRetry")?.addEventListener("click", () => {
    const id = $("#assemblyViewerFile")?.textContent.replace(/^FILE\s+|\s+\/.*$/g, "").trim();
    if (id) openAssemblyViewer(id);
  });
  $("#assemblyExplode")?.addEventListener("click", () => {
    $("#assemblyExplode")?.setAttribute("aria-pressed", "true");
    $("#assemblyAssemble")?.setAttribute("aria-pressed", "false");
    state.assemblyViewer?.setExploded(true);
  });
  $("#assemblyAssemble")?.addEventListener("click", () => {
    $("#assemblyExplode")?.setAttribute("aria-pressed", "false");
    $("#assemblyAssemble")?.setAttribute("aria-pressed", "true");
    state.assemblyViewer?.setExploded(false);
  });
  $("#assemblyReset")?.addEventListener("click", () => state.assemblyViewer?.reset());

  $("#refreshBtn").addEventListener("click", () => {
    invalidatePool();
    refresh();
  });

  initConfigSearch();

  const modeToggle = $("#modeToggle");
  if (modeToggle) {
    modeToggle.addEventListener("click", () => {
      applyMode(state.mode === "cinema" ? "standard" : "cinema");
      toast(state.mode === "cinema" ? "已进入终端模式" : "已切回标准模式", "ok");
      go(state.mode === "cinema" ? "overview" : state.view);
    });
  }

  const search = $("#globalSearch");
  const globalSearchIme = createAppImeState();
  search.addEventListener("compositionstart", () => markAppImeStart(globalSearchIme));
  search.addEventListener("compositionend", () => markAppImeEnd(globalSearchIme));
  search.addEventListener("click", () => {
    openConfigSearch(search.value || "");
  });
  search.addEventListener("input", (event) => {
    if (isImeComposing(event, globalSearchIme)) return;
    if (search.value.trim()) {
      openConfigSearch(search.value);
    }
  });
  search.addEventListener("keydown", (event) => {
    if (isImeComposing(event, globalSearchIme)) return;
    if (event.key !== "Enter") return;
    const value = search.value.trim();
    if (!value) {
      if (state.view === "inspect") {
        state.filters.q = "";
        go("inspect");
      } else {
        openConfigSearch("");
      }
      return;
    }
    if (state.view === "inspect") {
      state.filters.q = value;
    } else {
      state.filters = { scope: "", q: value, visibility: "", lifecycle: "", memoryType: "", target: "", ownerBot: "", sourcePlugin: "" };
    }
    go("inspect");
  });

  $("#railNav").addEventListener("click", (event) => {
    if (event.target.closest("#mobileMoreBtn")) {
      setMobileMoreOpen(!mobileMoreOpen);
      return;
    }
    const item = event.target.closest("[data-view]");
    if (!item) return;
    if (mobileMoreOpen) setMobileMoreOpen(false);
    go(item.dataset.view);
  });

  $("#mobileSubnav")?.addEventListener("click", (event) => {
    const pill = event.target.closest("[data-view]");
    if (!pill) return;
    go(pill.dataset.view);
  });

  $("#mobileMoreScrim")?.addEventListener("click", () => setMobileMoreOpen(false));
  $("#mobileMoreSheet")?.addEventListener("click", (event) => {
    if (event.target.closest("#mobileMoreClose")) {
      setMobileMoreOpen(false);
      return;
    }
    const viewBtn = event.target.closest("[data-more-view]");
    if (viewBtn) {
      const targetView = viewBtn.dataset.moreView;
      setMobileMoreOpen(false);
      go(targetView);
      return;
    }
    const actionBtn = event.target.closest("[data-more-action]");
    if (actionBtn) {
      const action = actionBtn.dataset.moreAction;
      setMobileMoreOpen(false);
      if (action === "config-search") openConfigSearch();
    }
  });

  document.addEventListener("click", (event) => {
    const peopleLink =
      event && event.target && typeof event.target.closest === "function"
        ? event.target.closest('a[data-people-link], a[href^="./people.html"]')
        : null;
    if (peopleLink && typeof peopleLink.setAttribute === "function") {
      peopleLink.setAttribute("href", peopleHref());
      return;
    }
    const target = event.target.closest("[data-goto]");
    if (!target) return;
    const view = target.dataset.goto;
    const filter = compact(target.dataset.filter);
    const options = {};
    if (compact(target.dataset.scope)) options.scope = target.dataset.scope;
    if (compact(target.dataset.target)) options.target = target.dataset.target;
    const ownerBot = compact(target.dataset.ownerBot);
    if (ownerBot) {
      state.filters = { scope: "", q: "", visibility: "", lifecycle: "", memoryType: "", target: "", ownerBot: ownerBot, sourcePlugin: "" };
    } else if (filter === "all") {
      state.filters = { scope: "", q: "", visibility: "", lifecycle: "", memoryType: "", target: "", ownerBot: "", sourcePlugin: "" };
    } else if (filter) {
      if (filter.indexOf("scope:") === 0) {
        state.filters = { scope: filter.slice(6), q: "", visibility: "", lifecycle: "", memoryType: "", target: "", ownerBot: "", sourcePlugin: "" };
      } else if (filter === "profile") {
        state.filters = { scope: "profile", q: "", visibility: "", lifecycle: "", memoryType: "", target: "", ownerBot: "", sourcePlugin: "" };
      } else if (filter.indexOf("external:") === 0) {
        const srcPlugin = compact(filter.slice(9));
        state.filters = { scope: "external", q: "", visibility: "", lifecycle: "", memoryType: "", target: "", ownerBot: "", sourcePlugin: srcPlugin };
      } else if (filter.indexOf("tab:") === 0) {
        go(filter.slice(4) === "pending" ? "queue" : "quarantine", options);
        return;
      }
    }
    const configMod = compact(target.dataset.configModule);
    if (configMod) state.configModule = configMod;
    const focusTarget = compact(target.dataset.focusTarget);
    if (focusTarget) {
      state.pendingViewFocus = { viewId: view, target: focusTarget };
    }
    go(view, options);
  });

  document.addEventListener("keydown", (event) => {
    if (event && (event.isComposing || event.keyCode === 229)) return;
    if (configSearchState.open) return;
    const viewerEl = $("#assemblyViewer");
    if (viewerEl && !viewerEl.hidden && (!viewerEl.classList || !viewerEl.classList.contains("is-closing"))) {
      if (event.key === "Escape") {
        event.preventDefault();
        closeAssemblyViewer();
        return;
      }
      if (event.key === "Tab") {
        trapModalTabKey(event, viewerEl);
        return;
      }
    }
    const mobileSheetEl = $("#mobileMoreSheet");
    if (mobileMoreOpen && mobileSheetEl && !mobileSheetEl.hidden) {
      if (event.key === "Escape") {
        event.preventDefault();
        setMobileMoreOpen(false);
        return;
      }
      if (event.key === "Tab") {
        trapModalTabKey(event, mobileSheetEl);
        return;
      }
    }
    if (state.mode === "cinema" && state.view === "overview" && !isEditableElement(event.target)) {
      const searchBox = $("#terminalSearch");
      if (event.key === "/" && document.activeElement !== searchBox) {
        event.preventDefault();
        searchBox && searchBox.focus();
        return;
      }
      const prevColumn = $("[data-terminal-column-prev]");
      const nextColumn = $("[data-terminal-column-next]");
      const prevRecord = $("[data-terminal-prev]");
      const nextRecord = $("[data-terminal-next]");
      if (event.key === "ArrowLeft" && prevColumn) {
        event.preventDefault();
        prevColumn.click();
        return;
      }
      if (event.key === "ArrowRight" && nextColumn) {
        event.preventDefault();
        nextColumn.click();
        return;
      }
      if (event.key === "ArrowUp" && prevRecord) {
        event.preventDefault();
        prevRecord.click();
        return;
      }
      if (event.key === "ArrowDown" && nextRecord) {
        event.preventDefault();
        nextRecord.click();
        return;
      }
      if (event.key === "Enter" && document.activeElement?.classList.contains("terminal-record")) {
        event.preventDefault();
        document.activeElement.click();
        return;
      }
    }
    if (event.key === "Escape" && !event.defaultPrevented) {
      if (isTopLayerL0ModalOpen()) return;
      if (mobileMoreOpen) setMobileMoreOpen(false);
      closeDrawer();
      const box = $(".lightbox");
      if (box) closeLightbox(box);
    }
  });
}

function currentPageHash() {
  if (typeof location !== "undefined" && location && typeof location.hash === "string") {
    return location.hash;
  }
  if (typeof window !== "undefined" && window && window.location && typeof window.location.hash === "string") {
    return window.location.hash;
  }
  return "";
}

function parseDeepLinkParams(options) {
  const preferHash = Boolean(options && options.preferHash);
  const out = { view: "", module: "", field: "", focus: "", rawConfigPath: "" };
  const applyConfigPath = (params, allowOverwrite) => {
    if (!params || !params.has("config_path")) return;
    if (!allowOverwrite && out.rawConfigPath) return;
    const paths = params.getAll("config_path");
    out.view = "config";
    out.focus = "";
    if (paths.length === 1) {
      const rawPath = compact(paths[0]);
      out.rawConfigPath = rawPath;
      if (!rawPath) {
        out.module = "invalid";
        out.field = "invalid";
      } else if (rawPath.includes(".")) {
        const parts = rawPath.split(".");
        out.module = parts.shift() || "invalid";
        out.field = parts.join(".") || "invalid";
      } else {
        out.module = "";
        out.field = rawPath;
      }
    } else {
      out.rawConfigPath = "";
      out.module = "invalid";
      out.field = "invalid";
    }
  };
  try {
    const search = currentPageSearch();
    if (search && typeof URLSearchParams === "function") {
      const params = new URLSearchParams(search);
      out.view = compact(params.get("view"));
      out.module = compact(params.get("module"));
      out.field = compact(params.get("field"));
      out.focus = compact(params.get("focus"));
      applyConfigPath(params, true);
    }
  } catch (error) { /* 忽略非法查询串 */ }
  try {
    const rawHash = compact(currentPageHash()).replace(/^#\/?/, "");
    if (rawHash) {
      const qIdx = rawHash.indexOf("?");
      const head = qIdx >= 0 ? rawHash.slice(0, qIdx) : rawHash;
      const hashQuery = qIdx >= 0 ? rawHash.slice(qIdx + 1) : "";
      if (head.includes("=") && typeof URLSearchParams === "function") {
        const hp = new URLSearchParams(head);
        if (preferHash || !out.view) out.view = compact(hp.get("view")) || out.view;
        if (preferHash || !out.module) out.module = compact(hp.get("module")) || out.module;
        if (preferHash || !out.field) out.field = compact(hp.get("field")) || out.field;
        if (preferHash || !out.focus) out.focus = compact(hp.get("focus")) || out.focus;
        applyConfigPath(hp, preferHash || !out.view || !out.field);
      } else if (/^[a-z0-9_-]+$/i.test(head) && (preferHash || !out.view)) {
        out.view = head;
        if (preferHash) {
          out.module = "";
          out.field = "";
          out.focus = "";
          out.rawConfigPath = "";
        }
      }
      if (hashQuery && typeof URLSearchParams === "function") {
        const qp = new URLSearchParams(hashQuery);
        if (preferHash || !out.view) out.view = compact(qp.get("view")) || out.view;
        if (preferHash || !out.module) out.module = compact(qp.get("module")) || out.module;
        if (preferHash || !out.field) out.field = compact(qp.get("field")) || out.field;
        if (preferHash || !out.focus) out.focus = compact(qp.get("focus")) || out.focus;
        applyConfigPath(qp, preferHash || !out.rawConfigPath);
      }
    }
  } catch (error) { /* 忽略非法 hash */ }
  return out;
}

function applyDeepLinkState(deepLink) {
  if (!deepLink || !deepLink.view || !VIEWS[deepLink.view] || VIEWS[deepLink.view].hidden) return "";
  if (deepLink.view === "config") {
    if (deepLink.module) state.configModule = deepLink.module;
    if (deepLink.field || deepLink.rawConfigPath) {
      configSearchState.pendingTarget = {
        moduleId: deepLink.module || "",
        fieldKey: deepLink.field || "",
        rawPath: deepLink.rawConfigPath || "",
        isAdvanced: false,
      };
    }
    if (deepLink.focus) {
      state.pendingViewFocus = { viewId: "config", target: deepLink.focus };
    }
  } else if (deepLink.focus) {
    state.pendingViewFocus = { viewId: deepLink.view, target: deepLink.focus };
  }
  return deepLink.view;
}

function parseUrlViewTarget(options) {
  const preferHash = Boolean(options && options.preferHash);
  let urlView = "";
  const urlOptions = {};
  try {
    const sp = new URLSearchParams(currentPageSearch());
    const rawHash = currentPageHash().replace(/^#/, "");
    const hashParts = rawHash.split("?");
    const hashView = compact(hashParts[0]);
    const hashSp = hashParts[1] ? new URLSearchParams(hashParts[1]) : null;
    const pick = (key) =>
      preferHash
        ? (hashSp ? compact(hashSp.get(key)) : "") || compact(sp.get(key))
        : compact(sp.get(key)) || (hashSp ? compact(hashSp.get(key)) : "");
    const vParam = preferHash ? (hashView || compact(sp.get("view"))) : (compact(sp.get("view")) || hashView);
    if (vParam && VIEWS[vParam]) urlView = vParam;
    const sub = pick("submode") || pick("tab");
    if (sub) {
      urlOptions.tab = sub;
      urlOptions.submode = sub;
    }
    if (pick("dim")) urlOptions.dim = pick("dim");
    const act = pick("action") || pick("focus");
    if (act) {
      urlOptions.focusAction = act;
      if (pick("action")) urlOptions.action = pick("action");
    }
    if (pick("setting")) urlOptions.atlasDefaultKey = pick("setting");
    if (pick("focus_person")) urlOptions.focusPerson = pick("focus_person");
    const memParam = pick("focus_memory") || pick("memory_id");
    if (memParam) urlOptions.focusMemory = memParam;
    const geoPlaceParam = pick("geo_place_id") || pick("geoPlaceId");
    if (geoPlaceParam) urlOptions.geoPlaceId = geoPlaceParam;
    const placeNameParam = pick("place_name") || pick("placeName");
    if (placeNameParam) urlOptions.placeName = placeNameParam;
    const worldIdParam = pick("world_id") || pick("worldId");
    if (worldIdParam) urlOptions.worldId = worldIdParam;
    const hasGeoDeepParam = Boolean(geoPlaceParam || placeNameParam);
    if (
      (!urlView || (urlView === "inspect" && hasGeoDeepParam)) &&
      (memParam || hasGeoDeepParam) &&
      VIEWS.atlas &&
      !VIEWS.atlas.hidden
    ) {
      urlView = "atlas";
      if (!urlOptions.tab) {
        urlOptions.tab = "vector";
        urlOptions.submode = "vector";
      }
      if (!urlOptions.dim && hasGeoDeepParam) {
        urlOptions.dim = "3d";
      }
    }
    if (pick("focus_node")) urlOptions.focusNode = pick("focus_node");
    if (pick("probe")) urlOptions.probeQuery = pick("probe");
    if (pick("bot_id")) urlOptions.botId = pick("bot_id");
    if (pick("source_plugin")) urlOptions.sourcePlugin = pick("source_plugin");
  } catch (error) { /* 忽略非法查询串或锚点 */ }
  return { view: urlView, options: urlOptions };
}

function cleanConsumedDeepLinkQuery() {
  try {
    if (typeof window === "undefined" || !window.history || typeof window.history.replaceState !== "function") return;
    if (typeof location === "undefined" || !location || !location.search || typeof URLSearchParams !== "function") return;
    const sp = new URLSearchParams(location.search);
    const transientKeys = [
      "view",
      "module",
      "field",
      "focus",
      "tab",
      "submode",
      "dim",
      "action",
      "setting",
      "focus_person",
      "focus_memory",
      "memory_id",
      "geo_place_id",
      "geoPlaceId",
      "place_name",
      "placeName",
      "world_id",
      "worldId",
      "nav_intent",
      "focus_node",
      "probe",
      "source_plugin",
    ];
    let changed = false;
    for (let i = 0; i < transientKeys.length; i += 1) {
      if (sp.has(transientKeys[i])) {
        sp.delete(transientKeys[i]);
        changed = true;
      }
    }
    if (!changed) return;
    const qs = sp.toString();
    const nextUrl = (location.pathname || "") + (qs ? "?" + qs : "") + (location.hash || "");
    window.history.replaceState(null, "", nextUrl);
  } catch (error) { /* 忽略沙箱 history 限制 */ }
}

function normalizeCompanionOrigin(raw) {
  const text = compact(raw);
  if (!text || text === "null" || text === "*") return "";
  try {
    const parsed = new URL(text);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return "";
    return parsed.origin;
  } catch (error) {
    return "";
  }
}

function isLoopbackCompanionOrigin(origin) {
  const norm = normalizeCompanionOrigin(origin);
  if (!norm) return false;
  try {
    const parsed = new URL(norm);
    const host = String(parsed.hostname || "").toLowerCase();
    return host === "127.0.0.1" || host === "localhost" || host === "::1" || host === "[::1]";
  } catch (error) {
    return false;
  }
}

function isTrustedCompanionOrigin(origin, options) {
  const candidate = normalizeCompanionOrigin(origin);
  if (!candidate) return false;

  const opts = options && typeof options === "object" ? options : {};
  const currentOrigin = normalizeCompanionOrigin(
    opts.currentOrigin !== undefined
      ? opts.currentOrigin
      : typeof window !== "undefined" && window && window.location
        ? window.location.origin
        : ""
  );
  if (currentOrigin && candidate === currentOrigin) return true;

  const extras = [];
  if (Array.isArray(opts.trustedOrigins)) {
    for (let i = 0; i < opts.trustedOrigins.length; i += 1) extras.push(opts.trustedOrigins[i]);
  }
  if (opts.dashboardOrigin) extras.push(opts.dashboardOrigin);
  if (typeof window !== "undefined" && window) {
    if (Array.isArray(window.__MC_TRUSTED_ORIGINS__)) {
      for (let i = 0; i < window.__MC_TRUSTED_ORIGINS__.length; i += 1) {
        extras.push(window.__MC_TRUSTED_ORIGINS__[i]);
      }
    }
    if (typeof window.__MC_DASHBOARD_ORIGIN__ === "string") {
      extras.push(window.__MC_DASHBOARD_ORIGIN__);
    }
  }
  for (let i = 0; i < extras.length; i += 1) {
    const allowed = normalizeCompanionOrigin(extras[i]);
    if (allowed && candidate === allowed) return true;
  }

  return isLoopbackCompanionOrigin(candidate);
}

async function handleCompanionNavigateMessage(event, options) {
  if (!event || !event.data || typeof event.data !== "object") return false;
  const data = event.data;
  if (data.type !== "companion:navigate-memory") return false;
  const verifiedOrigin = normalizeCompanionOrigin(event.origin);
  if (!verifiedOrigin || !isTrustedCompanionOrigin(verifiedOrigin, options)) {
    return false;
  }
  const memoryId = compact(data.memory_id !== undefined ? data.memory_id : data.memoryId);
  const geoPlaceId = compact(data.geo_place_id !== undefined ? data.geo_place_id : data.geoPlaceId);
  const placeName = compact(data.place_name !== undefined ? data.place_name : data.placeName);
  const worldId = compact(data.world_id !== undefined ? data.world_id : data.worldId);
  const dim = compact(data.dim).toLowerCase();
  if (!memoryId && !geoPlaceId && !placeName) return false;

  const navOpts = {
    tab: "vector",
    submode: "vector",
    dim: dim === "2d" || dim === "3d" ? dim : ((geoPlaceId || placeName) ? "3d" : ""),
  };
  if (memoryId) navOpts.focusMemory = memoryId;
  if (geoPlaceId) navOpts.geoPlaceId = geoPlaceId;
  if (placeName) navOpts.placeName = placeName;
  if (worldId) navOpts.worldId = worldId;

  let ok = true;
  try {
    if (state.view === "atlas" && activeAtlasController && typeof activeAtlasController.applyIntent === "function") {
      await activeAtlasController.applyIntent({
        view: "atlas",
        submode: "vector",
        dim: navOpts.dim,
        target: { memoryId, geoPlaceId, placeName, worldId },
      });
    } else if (VIEWS && VIEWS.atlas && !VIEWS.atlas.hidden && typeof go === "function") {
      await go("atlas", navOpts);
    } else if (memoryId && typeof openMemory === "function") {
      await openMemory(memoryId);
    } else {
      ok = false;
    }
  } catch (error) {
    ok = false;
  }

  const replyTarget = event.source && typeof event.source.postMessage === "function" ? event.source : null;
  if (replyTarget) {
    try {
      const ackPayload = {
        type: "companion:navigate-memory-ack",
        ok,
        memory_id: memoryId,
        geo_place_id: geoPlaceId,
      };
      if (placeName) ackPayload.place_name = placeName;
      replyTarget.postMessage(ackPayload, verifiedOrigin);
    } catch (error) { /* 忽略跨窗口回执异常 */ }
  }
  return ok;
}

let companionNavigateBridgeBound = false;

function bindCompanionNavigateBridge() {
  if (companionNavigateBridgeBound) return;
  if (typeof window === "undefined" || !window || typeof window.addEventListener !== "function") return;
  companionNavigateBridgeBound = true;
  const listener = (event) => {
    void handleCompanionNavigateMessage(event);
  };
  window.addEventListener("message", listener);
  window.__MC_COMPANION_NAV__ = {
    normalizeCompanionOrigin,
    isLoopbackCompanionOrigin,
    isTrustedCompanionOrigin,
    handleCompanionNavigateMessage,
    dispose: () => {
      if (typeof window.removeEventListener === "function") {
        window.removeEventListener("message", listener);
      }
      companionNavigateBridgeBound = false;
    },
  };
}

async function boot() {
  bindShell();
  bindCompanionNavigateBridge();
  applyTheme(state.theme, { persist: false });
  applyMode(state.mode);
  try {
    const cachedDensity = safeStorageGet(DENSITY_KEY);
    if (cachedDensity) applyDensity(cachedDensity, { persist: false });
  } catch (error) { /* 忽略存储禁用 */ }
  try {
    const cachedCss = safeStorageGet(CUSTOM_CSS_KEY);
    if (cachedCss) applyCustomCss(cachedCss, { persist: false });
  } catch (error) { /* 忽略存储禁用 */ }
  const cachedReadinessDismissed = safeStorageGet(READINESS_DISMISSED_KEY);
  if (cachedReadinessDismissed === "1") state.readinessBarDismissed = true;
  const cachedTourSeen = safeStorageGet(TOUR_SEEN_KEY);
  if (cachedTourSeen === "1") state.tourSeen = true;
  renderRail();
  bindBridgeContext();
  setRailStatus("loading", "正在连接…");

  try {
    const readyBridge = getBridge();
    if (readyBridge && typeof readyBridge.ready === "function") {
      const readyCtx = await Promise.race([readyBridge.ready(), sleep(600).then(() => null)]).catch(() => null);
      if (readyCtx && readyCtx.query && typeof readyCtx.query === "object") {
        cachedBridgeReadyQuery = readyCtx.query;
      }
    }
  } catch (error) { /* 忽略桥接初始化异常 */ }

  const deepLink = parseDeepLinkParams();
  const parsedUrl = parseUrlViewTarget();
  const urlView = parsedUrl.view;
  const urlOptions = parsedUrl.options;
  const initial = document.documentElement.dataset.initialNav;
  let target = urlView || (state.mode === "cinema" ? "overview" : (initial && VIEWS[initial] ? initial : "overview"));
  const deepTarget = applyDeepLinkState(deepLink);
  if (deepTarget) {
    target = deepTarget;
  }

  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    if (!window.__MC_UNHANDLED_REJECTION_BOUND__) {
      window.__MC_UNHANDLED_REJECTION_BOUND__ = true;
      window.addEventListener("unhandledrejection", (event) => {
        const reason = event && event.reason;
        if (reason && (reason.name === "AbortError" || reason.code === "ABORT_ERR")) return;
        const msg = (reason && reason.message) || String(reason || "未知错误");
        if (typeof console !== "undefined" && typeof console.error === "function") {
          console.error("[记忆面板] 未捕获异步异常：", reason);
        }
        toast("操作未完成：" + msg, "error");
      });
    }
    window.addEventListener("hashchange", () => {
      if (!state.ready) return;
      const nextDeep = parseDeepLinkParams({ preferHash: true });
      const nextView = applyDeepLinkState(nextDeep);
      const nextUrl = parseUrlViewTarget({ preferHash: true });
      const chosenView = nextView || (nextUrl.view && VIEWS[nextUrl.view] ? nextUrl.view : "");
      if (chosenView && (chosenView !== state.view || nextDeep.focus || nextDeep.field || Object.keys(nextUrl.options || {}).length > 0)) {
        go(chosenView, nextUrl.view === chosenView ? nextUrl.options : undefined);
      }
    });
  }

  let prefsLoaded = false;
  try {
    await apiGet("/stats");
    setRailStatus("ok", "已连接");
    // 2.6.6：浏览器存储被清过也能恢复上次的深色/浅色、密度与自定义 CSS
    const prefs = await apiGet("/ui-preferences").catch(() => null);
    if (prefs) {
      prefsLoaded = true;
      state.uiPreferences = prefs;
      if (typeof prefs.palette === "string") applyPalette(prefs.palette);
      if (typeof prefs.density === "string") applyDensity(prefs.density, { persist: false });
      if (typeof prefs.custom_css === "string") applyCustomCss(prefs.custom_css, { persist: false });
      if (typeof prefs.readiness_bar_dismissed === "boolean") {
        applyReadinessBarDismissed(prefs.readiness_bar_dismissed, { persist: false });
      }
      if (typeof prefs.tour_seen === "boolean") {
        applyTourSeen(prefs.tour_seen, { persist: false });
      }
      const hasExplicitUrlTheme =
        typeof readUrlTheme === "function" &&
        Boolean(readUrlTheme()) &&
        !(typeof getBridge === "function" && getBridge());
      if (typeof prefs.dark_mode === "boolean" && prefs.dark_mode_saved !== false && !hasExplicitUrlTheme) {
        const want = prefs.dark_mode ? "dark" : "light";
        state.explicitTheme = want;
        if (!state.manualThemeToggled && want !== state.theme) {
          applyTheme(want, { persist: false });
        }
      }
    }
  } catch (error) {
    setRailStatus("bad", "连接失败");
  }

  if (typeof window !== "undefined" && window.CompanionTour && typeof window.CompanionTour.configure === "function") {
    window.CompanionTour.configure({
      initialSeen: Boolean(state.tourSeen),
      persistSeen: (seen) =>
        apiPost("/ui-preferences/save", { tour_seen: Boolean(seen) }).catch(() => {
          toast("导览进度已保存在本地，但同步到服务端失败", "warn");
        }),
    });
  }

  let effectiveTarget = target;
  let effectiveOptions = urlView ? Object.assign({}, urlOptions) : null;
  const hasExplicitUrlGeoOrMem = Boolean(
    urlOptions && (urlOptions.geoPlaceId || urlOptions.placeName || urlOptions.focusMemory)
  );
  try {
    const pendingRes = await apiGet("/atlas/pending-intent").catch(() => null);
    const pendingIntent =
      pendingRes && pendingRes.intent && typeof pendingRes.intent === "object"
        ? pendingRes.intent
        : (pendingRes && pendingRes.data && pendingRes.data.intent && typeof pendingRes.data.intent === "object"
          ? pendingRes.data.intent
          : null);
    if (pendingIntent && !hasExplicitUrlGeoOrMem && VIEWS.atlas && !VIEWS.atlas.hidden) {
      const pGeoId = compact(pendingIntent.geo_place_id || pendingIntent.geoPlaceId);
      const pPlaceName = compact(pendingIntent.place_name || pendingIntent.placeName);
      const pMemId = compact(pendingIntent.memory_id || pendingIntent.memoryId);
      const pWorldId = compact(pendingIntent.world_id || pendingIntent.worldId);
      if (pGeoId || pPlaceName || pMemId) {
        const pTab = compact(pendingIntent.tab || pendingIntent.submode).toLowerCase() === "graph" ? "graph" : "vector";
        const pDim = compact(pendingIntent.dim).toLowerCase() === "2d" ? "2d" : "3d";
        effectiveTarget = "atlas";
        effectiveOptions = {
          tab: pTab,
          submode: pTab,
          dim: pDim,
        };
        if (pGeoId) effectiveOptions.geoPlaceId = pGeoId;
        if (pPlaceName) effectiveOptions.placeName = pPlaceName;
        if (pMemId) effectiveOptions.focusMemory = pMemId;
        if (pWorldId) effectiveOptions.worldId = pWorldId;
      }
    }
  } catch (error) { /* 忽略待执行意图探测异常 */ }

  state.ready = true;
  if (effectiveOptions && effectiveOptions.sourcePlugin && effectiveTarget === "inspect") {
    state.filters.scope = "external";
    state.filters.sourcePlugin = effectiveOptions.sourcePlugin;
  }
  await go(effectiveTarget, effectiveOptions || undefined);
  if (effectiveOptions && effectiveOptions.focusMemory && effectiveTarget === "inspect" && typeof openMemory === "function") {
    openMemory(effectiveOptions.focusMemory);
  }
  cleanConsumedDeepLinkQuery();
  // 配色放最后：不阻塞首屏，失败也不影响面板可用
  if (!prefsLoaded) syncPalette();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", boot);
} else {
  boot();
}

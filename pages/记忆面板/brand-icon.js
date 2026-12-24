/* ============================================================
   自定义左上角面板图标（MemoryBrandIcon Studio）
   MIT License — Clean-room modular component shared by:
   - pages/记忆面板/legacy.html (「记忆面板」侧栏圆角方徽章 .brand-mark)
   - pages/记忆面板/people.html (「她记得的人」顶栏星珠 .heart)
   ============================================================ */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.MemoryBrandIcon = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : typeof window !== "undefined" ? window : this, function (globalRoot) {
  "use strict";

  const API_BASE = "/api/plug/astrbot_plugin_memory_companion/page";
  const PAGE_ENDPOINT_PREFIX = "page";
  const SYNC_STORAGE_KEY = "mc_brand_icon_sync_v1";
  const CACHE_STORAGE_KEY = "mc_brand_icon_cache_v1";
  const CACHE_VERSION = 1;
  const MAX_CACHE_IMAGE_BYTES = 128 * 1024;
  const MAX_CACHE_DATA_URL_CHARS = 180000;
  const MAX_CACHE_JSON_CHARS = 200000;
  const MAX_FILE_BYTES = 2 * 1024 * 1024;
  const EXPORT_EDGE = 256;
  const STAGE_SIZE = 240;
  const ALLOWED_MIMES = new Set(["image/png", "image/jpeg", "image/webp", "image/gif"]);
  const ALLOWED_EXT_RE = /\.(?:png|jpe?g|webp|gif)$/i;
  const SAFE_DATA_URL_RE = /^data:image\/(?:png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=]+$/i;
  const SAFE_PLUG_URL_RE = /^\/api\/plug\/[A-Za-z0-9_.-]+\/page\/brand-icon(?:\?[A-Za-z0-9_=&%.-]*)?$/;

  function sanitizeBrandImageSrc(src) {
    const clean = compactText(src);
    if (!clean) return "";
    if (/^data:/i.test(clean)) {
      const normalized = clean.replace(/\s+/g, "");
      return SAFE_DATA_URL_RE.test(normalized) ? normalized : "";
    }
    if (SAFE_PLUG_URL_RE.test(clean)) return clean;
    return "";
  }

  function extractVersionFromMeta(meta) {
    if (!meta || typeof meta !== "object") return "";
    const explicit = compactText(meta.etag).replace(/^"+|"+$/g, "");
    if (explicit) return explicit;
    const url = compactText(meta.url || meta.imageUrl);
    if (url) {
      const match = /[?&]v=([A-Za-z0-9_.-]+)/.exec(url);
      if (match) return match[1];
    }
    return compactText(meta.updated_at || meta.updatedAt);
  }

  function getSafeStorage() {
    if (!globalRoot) return null;
    try {
      const storage = globalRoot.localStorage;
      if (storage && (typeof storage.getItem === "function" || typeof storage.setItem === "function")) {
        return storage;
      }
    } catch (_) {}
    return null;
  }

  function clearBrandIconCache() {
    if (globalRoot && globalRoot.MemoryBrandIconBoot && typeof globalRoot.MemoryBrandIconBoot.clearCache === "function") {
      globalRoot.MemoryBrandIconBoot.clearCache(globalRoot);
      return;
    }
    const storage = getSafeStorage();
    if (!storage || typeof storage.removeItem !== "function") return;
    try {
      storage.removeItem(CACHE_STORAGE_KEY);
    } catch (_) {}
  }

  function parseBrandIconCacheRecord(raw) {
    if (globalRoot && globalRoot.MemoryBrandIconBoot && typeof globalRoot.MemoryBrandIconBoot.parseCacheRecord === "function") {
      return globalRoot.MemoryBrandIconBoot.parseCacheRecord(raw);
    }
    if (typeof raw !== "string" || !raw || raw.length > MAX_CACHE_JSON_CHARS) return null;
    let parsed;
    try {
      parsed = JSON.parse(raw);
    } catch (_) {
      return null;
    }
    if (!parsed || typeof parsed !== "object" || parsed.v !== CACHE_VERSION) return null;
    const state = parsed.state === "custom" ? "custom" : parsed.state === "default" ? "default" : "";
    if (!state) return null;
    if (state === "default") {
      return {
        v: CACHE_VERSION,
        state: "default",
        dataUrl: "",
        imageUrl: "",
        src: "",
        etag: "",
        updatedAt: "",
        mime: "",
        size: 0,
        savedAt: Number(parsed.savedAt) || 0,
      };
    }
    const rawData = typeof parsed.dataUrl === "string" && parsed.dataUrl.length <= MAX_CACHE_DATA_URL_CHARS
      ? sanitizeBrandImageSrc(parsed.dataUrl)
      : "";
    const dataUrl = /^data:/i.test(rawData) ? rawData : "";
    const rawUrl = sanitizeBrandImageSrc(parsed.imageUrl);
    const imageUrl = rawUrl && !/^data:/i.test(rawUrl) ? rawUrl : "";
    const resolvedSrc = dataUrl || imageUrl;
    if (!resolvedSrc) return null;
    return {
      v: CACHE_VERSION,
      state: "custom",
      dataUrl,
      imageUrl,
      src: resolvedSrc,
      etag: compactText(parsed.etag).replace(/^"+|"+$/g, "") || extractVersionFromMeta({ url: imageUrl }),
      updatedAt: compactText(parsed.updatedAt),
      mime: compactText(parsed.mime),
      size: Math.max(0, Number(parsed.size) || 0),
      savedAt: Number(parsed.savedAt) || 0,
    };
  }

  function readBrandIconCache() {
    if (globalRoot && globalRoot.MemoryBrandIconBoot && typeof globalRoot.MemoryBrandIconBoot.readCache === "function") {
      return globalRoot.MemoryBrandIconBoot.readCache(globalRoot);
    }
    const storage = getSafeStorage();
    if (!storage || typeof storage.getItem !== "function") return null;
    let raw = null;
    try {
      raw = storage.getItem(CACHE_STORAGE_KEY);
    } catch (_) {
      return null;
    }
    if (raw == null || raw === "") return null;
    const record = parseBrandIconCacheRecord(raw);
    if (!record) {
      clearBrandIconCache();
      return null;
    }
    return record;
  }

  function writeBrandIconCache(meta) {
    if (globalRoot && globalRoot.MemoryBrandIconBoot && typeof globalRoot.MemoryBrandIconBoot.writeCache === "function") {
      return globalRoot.MemoryBrandIconBoot.writeCache(meta, globalRoot);
    }
    const storage = getSafeStorage();
    if (!storage || typeof storage.setItem !== "function") return null;
    if (!meta || typeof meta !== "object") {
      clearBrandIconCache();
      return null;
    }
    const isCustom = meta.state === "custom" || meta.custom === true;
    if (!isCustom) {
      const payload = {
        v: CACHE_VERSION,
        state: "default",
        dataUrl: "",
        imageUrl: "",
        etag: "",
        updatedAt: "",
        mime: "",
        size: 0,
        savedAt: Date.now(),
      };
      try {
        storage.setItem(CACHE_STORAGE_KEY, JSON.stringify(payload));
      } catch (_) {}
      return payload;
    }
    const rawData = sanitizeBrandImageSrc(meta.dataUrl || meta.data_url || "");
    const safeDataUrl = /^data:/i.test(rawData) && rawData.length <= MAX_CACHE_DATA_URL_CHARS ? rawData : "";
    const rawUrl = sanitizeBrandImageSrc(meta.imageUrl || meta.url || "");
    const safeImageUrl = rawUrl && !/^data:/i.test(rawUrl) ? rawUrl : "";
    if (!safeDataUrl && !safeImageUrl) {
      clearBrandIconCache();
      return null;
    }
    const basePayload = {
      v: CACHE_VERSION,
      state: "custom",
      dataUrl: safeDataUrl,
      imageUrl: safeImageUrl,
      etag: extractVersionFromMeta({ etag: meta.etag, url: safeImageUrl }),
      updatedAt: compactText(meta.updatedAt || meta.updated_at),
      mime: compactText(meta.mime),
      size: Math.max(0, Number(meta.size) || 0),
      savedAt: Date.now(),
    };
    const serialized = JSON.stringify(basePayload);
    if (serialized.length <= MAX_CACHE_JSON_CHARS) {
      try {
        storage.setItem(CACHE_STORAGE_KEY, serialized);
        return Object.assign({ src: safeDataUrl || safeImageUrl }, basePayload);
      } catch (_) {}
    }
    if (safeImageUrl) {
      const lightPayload = Object.assign({}, basePayload, { dataUrl: "" });
      try {
        storage.setItem(CACHE_STORAGE_KEY, JSON.stringify(lightPayload));
        return Object.assign({ src: safeImageUrl }, lightPayload);
      } catch (_) {}
    }
    return null;
  }

  function isSameCachedVersion(cached, meta) {
    if (!cached || !meta) return false;
    const metaCustom = Boolean(meta.custom);
    if (cached.state === "default" && !metaCustom) return true;
    if (cached.state !== "custom" || !metaCustom) return false;

    const cachedEtag = compactText(cached.etag).replace(/^"+|"+$/g, "");
    const nextEtag = extractVersionFromMeta(meta);
    const cachedUpdatedAt = compactText(cached.updatedAt);
    const nextUpdatedAt = compactText(meta.updated_at);
    const cachedUrl = sanitizeBrandImageSrc(cached.imageUrl);
    const nextUrl = sanitizeBrandImageSrc(meta.url);

    if (cachedEtag && nextEtag) {
      if (cachedEtag !== nextEtag) return false;
      if (cachedUpdatedAt && nextUpdatedAt && cachedUpdatedAt !== nextUpdatedAt) return false;
      return true;
    }
    if (cachedUpdatedAt && nextUpdatedAt && cachedUrl && nextUrl) {
      return cachedUpdatedAt === nextUpdatedAt && cachedUrl === nextUrl;
    }
    if (cached.dataUrl && meta.data_url) {
      return sanitizeBrandImageSrc(cached.dataUrl) === sanitizeBrandImageSrc(meta.data_url);
    }
    return false;
  }

  const EDIT_BADGE_SVG =
    '<svg viewBox="0 0 16 16" aria-hidden="true">' +
      '<path d="M2.5 5.8h2.1l1-1.6h4.8l1 1.6h2.1v6.8h-11z"/>' +
      '<circle cx="8" cy="9.1" r="2.1"/>' +
    "</svg>";

  const UPLOAD_ICON_SVG =
    '<svg viewBox="0 0 24 24" aria-hidden="true">' +
      '<path d="M12 16V5"/>' +
      '<path d="M7.5 9.5 12 5l4.5 4.5"/>' +
      '<path d="M4 16.5v2a1.5 1.5 0 0 0 1.5 1.5h13a1.5 1.5 0 0 0 1.5-1.5v-2"/>' +
    "</svg>";

  function escHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function compactText(value) {
    return String(value ?? "").trim();
  }

  function clamp(value, min, max) {
    return Math.max(min, Math.min(max, value));
  }

  function clampPan(panX, panY, imgW, imgH, stageSize, zoom) {
    const w = Math.max(1, Number(imgW) || 1);
    const h = Math.max(1, Number(imgH) || 1);
    const size = Math.max(1, Number(stageSize) || STAGE_SIZE);
    const z = clamp(Number(zoom) || 1, 1, 3);
    const baseScale = size / Math.min(w, h);
    const drawW = w * baseScale * z;
    const drawH = h * baseScale * z;
    const maxOffsetX = Math.max(0, (drawW - size) / 2);
    const maxOffsetY = Math.max(0, (drawH - size) / 2);
    return {
      panX: clamp(Number(panX) || 0, -maxOffsetX, maxOffsetX),
      panY: clamp(Number(panY) || 0, -maxOffsetY, maxOffsetY),
      maxOffsetX,
      maxOffsetY,
    };
  }

  function computeCropDrawRect(imgW, imgH, stageSize, zoom, panX, panY) {
    const w = Math.max(1, Number(imgW) || 1);
    const h = Math.max(1, Number(imgH) || 1);
    const size = Math.max(1, Number(stageSize) || STAGE_SIZE);
    const z = clamp(Number(zoom) || 1, 1, 3);
    const baseScale = size / Math.min(w, h);
    const drawW = w * baseScale * z;
    const drawH = h * baseScale * z;
    const clamped = clampPan(panX, panY, w, h, size, z);
    const x = (size - drawW) / 2 + clamped.panX;
    const y = (size - drawH) / 2 + clamped.panY;
    return { x, y, drawW, drawH, panX: clamped.panX, panY: clamped.panY, zoom: z };
  }

  function validatePickedFile(file) {
    if (!file || typeof file !== "object") {
      return { ok: false, error: "请选择一张图片文件。" };
    }
    const size = Number(file.size) || 0;
    const mime = compactText(file.type).toLowerCase();
    const name = compactText(file.name);
    if (size <= 0) {
      return { ok: false, error: "图片文件为空，请重新选择。" };
    }
    if (size > MAX_FILE_BYTES) {
      return { ok: false, error: "图片超过 2 MB 上限，请换一张或先压缩后再试。" };
    }
    if (mime === "image/svg+xml" || /\.svgz?$/i.test(name) || /\.html?$/i.test(name)) {
      return { ok: false, error: "出于安全原因不支持 SVG 或 HTML，请选择 PNG、JPG、WEBP 或 GIF。" };
    }
    if (mime && !ALLOWED_MIMES.has(mime)) {
      return { ok: false, error: "仅支持 PNG、JPEG、WEBP 或 GIF 位图格式。" };
    }
    if (!mime && name && !ALLOWED_EXT_RE.test(name)) {
      return { ok: false, error: "仅支持 PNG、JPEG、WEBP 或 GIF 位图格式。" };
    }
    return {
      ok: true,
      isGif: mime === "image/gif" || /\.gif$/i.test(name),
    };
  }

  function isPeoplePage(loc) {
    const target = loc || (globalRoot && globalRoot.location) || null;
    const pathname = target && typeof target.pathname === "string" ? target.pathname : "";
    return /people\.html$/i.test(pathname);
  }

  function buildSearchEntry(options) {
    const opts = options || {};
    const onPeople = typeof opts.onPeople === "boolean" ? opts.onPeople : isPeoplePage();
    return {
      key: "brand-icon.customize",
      kind: onPeople ? "page" : "action",
      view: onPeople ? "" : "config",
      viewId: onPeople ? "" : "config",
      moduleId: onPeople ? "" : "appearance",
      focusTarget: "brand-icon",
      hash: "#brand-icon",
      href: onPeople ? "./people.html#brand-icon" : "./legacy.html?view=config&module=appearance&focus=brand-icon#brand-icon",
      title: "自定义面板图标（左上角图标）",
      group: "快捷入口 · 外观",
      desc: "上传并裁剪「记忆面板」与「她记得的人」左上角图标，支持双预览与一键恢复默认。",
      aliases: [
        "自定义面板图标",
        "自定义图标",
        "左上角图标",
        "更换图标",
        "面板图标",
        "品牌图标",
        "自定义头像",
        "图标",
        "zdytb",
        "zsjtb",
        "mbtb",
        "ghtb",
        "icon",
        "avatar",
        "brand",
      ],
      priority: 12,
    };
  }

  function registerSearchEntry(options) {
    if (!globalRoot) return null;
    const entry = buildSearchEntry(options);
    try {
      const queue = Array.isArray(globalRoot.__MC_PANEL_SEARCH_ENTRIES__)
        ? globalRoot.__MC_PANEL_SEARCH_ENTRIES__
        : [];
      let replaced = false;
      for (let i = 0; i < queue.length; i += 1) {
        if (queue[i] && queue[i].key === entry.key) {
          queue[i] = entry;
          replaced = true;
          break;
        }
      }
      if (!replaced) queue.push(entry);
      globalRoot.__MC_PANEL_SEARCH_ENTRIES__ = queue;
      if (
        globalRoot.MemorySearchEngine &&
        typeof globalRoot.MemorySearchEngine.registerPanelSearchEntries === "function"
      ) {
        globalRoot.MemorySearchEngine.registerPanelSearchEntries([entry]);
      } else if (typeof globalRoot.registerPanelSearchEntries === "function") {
        globalRoot.registerPanelSearchEntries([entry]);
      }
    } catch (_) {}
    return entry;
  }

  /* ---- 内部运行时状态与通讯层 ---- */
  const studioState = {
    meta: { custom: false, updated_at: "", mime: "", size: 0, url: "", data_url: "" },
    modalOpen: false,
    saving: false,
    pickedImage: null,
    pickedDataUrl: "",
    pickedIsGif: false,
    preserveGif: true,
    zoom: 1,
    panX: 0,
    panY: 0,
    lastFocused: null,
    dragging: false,
    dragStartX: 0,
    dragStartY: 0,
    dragOriginPanX: 0,
    dragOriginPanY: 0,
    csrfToken: "",
    csrfExpiresAt: 0,
    overlayEl: null,
    booted: false,
    hydrateSeq: 0,
  };

  function getBridge() {
    if (!globalRoot) return null;
    if (globalRoot.AstrBotPluginView) return globalRoot.AstrBotPluginView;
    if (globalRoot.AstrBotPluginPage) return globalRoot.AstrBotPluginPage;
    try {
      if (
        globalRoot.location &&
        globalRoot.location.origin &&
        globalRoot.location.origin !== "null" &&
        globalRoot.parent &&
        globalRoot.parent !== globalRoot
      ) {
        return globalRoot.parent.AstrBotPluginView || globalRoot.parent.AstrBotPluginPage || null;
      }
    } catch (_) {}
    return null;
  }

  function canUseHttp() {
    return Boolean(
      globalRoot &&
      globalRoot.location &&
      (globalRoot.location.protocol === "http:" || globalRoot.location.protocol === "https:") &&
      typeof globalRoot.fetch === "function"
    );
  }

  function unwrapEnvelope(data) {
    let parsed = data;
    if (typeof parsed === "string") {
      try {
        parsed = JSON.parse(parsed);
      } catch (_) {
        throw new Error(parsed);
      }
    }
    if (!parsed || typeof parsed !== "object") {
      throw new Error("页面 API 返回了无效数据");
    }
    if (parsed.status === "error" || parsed.success === false) {
      throw new Error(parsed.message || parsed.error || "请求失败");
    }
    return parsed.data !== undefined ? parsed.data : parsed;
  }

  async function apiCall(method, subPath, body, extraHeaders) {
    const verb = String(method || "GET").toUpperCase();
    const cleanPath = String(subPath || "").replace(/^\/+/, "");
    const bridge = getBridge();

    // DELETE：宿主桥接环境（仅开放 GET/POST 且自带 Dashboard 鉴权）优先走 bridge.apiPost + action:"delete"；
    // 纯 HTTP 同源模式先试标准 REST DELETE，遇到 405 Method Not Allowed 时自动降级重试 POST + action:"delete"。
    if (verb === "DELETE") {
      if (bridge && typeof bridge.apiPost === "function") {
        const bridgeBody = Object.assign({ action: "delete" }, body || {});
        const raw = await bridge.apiPost(PAGE_ENDPOINT_PREFIX + "/" + cleanPath, bridgeBody);
        return unwrapEnvelope(raw);
      }
      if (canUseHttp()) {
        const headers = Object.assign({ "Content-Type": "application/json" }, extraHeaders || {});
        let resp = await globalRoot.fetch(API_BASE + "/" + cleanPath, {
          method: "DELETE",
          cache: "no-store",
          credentials: "same-origin",
          headers,
          body: body ? JSON.stringify(body) : undefined,
        });
        if (resp && resp.status === 405) {
          const fallbackBody = Object.assign({ action: "delete" }, body || {});
          resp = await globalRoot.fetch(API_BASE + "/" + cleanPath, {
            method: "POST",
            cache: "no-store",
            credentials: "same-origin",
            headers,
            body: JSON.stringify(fallbackBody),
          });
        }
        const json = await resp.json().catch(() => null);
        if (!resp.ok || (json && json.success === false)) {
          throw new Error((json && (json.message || json.error)) || "删除失败（HTTP " + resp.status + "）");
        }
        return unwrapEnvelope(json || { ok: true, custom: false });
      }
      throw new Error("当前环境无法连接到面板接口");
    }

    if (bridge && typeof bridge.apiGet === "function" && typeof bridge.apiPost === "function") {
      if (verb === "GET") {
        const qIdx = cleanPath.indexOf("?");
        const routePart = qIdx >= 0 ? cleanPath.slice(0, qIdx) : cleanPath;
        const params = {};
        if (qIdx >= 0 && typeof URLSearchParams === "function") {
          new URLSearchParams(cleanPath.slice(qIdx + 1)).forEach((v, k) => {
            params[k] = v;
          });
        }
        const raw = await bridge.apiGet(
          PAGE_ENDPOINT_PREFIX + "/" + routePart,
          Object.keys(params).length ? params : undefined
        );
        return unwrapEnvelope(raw);
      }
      const raw = await bridge.apiPost(PAGE_ENDPOINT_PREFIX + "/" + cleanPath, body || {});
      return unwrapEnvelope(raw);
    }

    if (canUseHttp()) {
      const headers = Object.assign(
        verb !== "GET" ? { "Content-Type": "application/json" } : {},
        extraHeaders || {}
      );
      const resp = await globalRoot.fetch(API_BASE + "/" + cleanPath, {
        method: verb,
        cache: "no-store",
        credentials: "same-origin",
        headers: Object.keys(headers).length ? headers : undefined,
        body: verb !== "GET" && body ? JSON.stringify(body) : undefined,
      });
      const json = await resp.json().catch(() => null);
      if (!resp.ok || (json && json.success === false)) {
        throw new Error((json && (json.message || json.error)) || "请求失败（HTTP " + resp.status + "）");
      }
      return unwrapEnvelope(json || {});
    }

    throw new Error("未检测到 AstrBot 页面桥接或同源 Web API");
  }

  async function ensureCsrfToken(force) {
    const now = Date.now();
    if (!force && studioState.csrfToken && studioState.csrfExpiresAt > now + 5000) {
      return studioState.csrfToken;
    }
    try {
      const data = await apiCall("GET", "ui/csrf");
      const token = data && typeof data.token === "string" ? data.token : "";
      if (token) {
        const ttl = Number(data.expires_in) > 0 ? Number(data.expires_in) : 900;
        studioState.csrfToken = token;
        studioState.csrfExpiresAt = now + ttl * 1000;
      }
      return token;
    } catch (_) {
      return "";
    }
  }

  async function fetchMeta(options) {
    const includeData = Boolean(options && options.includeData);
    const path = includeData ? "brand-icon/meta?include_data=1" : "brand-icon/meta";
    const data = await apiCall("GET", path);
    const url = compactText(data && data.url);
    return {
      custom: Boolean(data && data.custom),
      etag: compactText(data && data.etag).replace(/^"+|"+$/g, "") || extractVersionFromMeta({ url }),
      updated_at: compactText(data && data.updated_at),
      mime: compactText(data && data.mime),
      size: Number(data && data.size) || 0,
      url,
      data_url: compactText(data && data.data_url),
    };
  }

  async function saveBrandIcon(dataUrl) {
    const token = await ensureCsrfToken(false);
    const payload = { data_url: dataUrl };
    if (token) payload.csrf_token = token;
    const headers = token ? { "X-CSRF-Token": token } : {};
    const data = await apiCall("POST", "brand-icon", payload, headers);
    const url = compactText(data && data.url);
    const result = {
      custom: Boolean(data && data.custom !== false),
      etag: compactText(data && data.etag).replace(/^"+|"+$/g, "") || extractVersionFromMeta({ url }),
      updated_at: compactText(data && data.updated_at),
      mime: compactText(data && data.mime),
      size: Number(data && data.size) || 0,
      url,
      data_url: sanitizeBrandImageSrc(dataUrl),
    };
    writeBrandIconCache(result);
    return result;
  }

  async function deleteBrandIcon() {
    const token = await ensureCsrfToken(false);
    const payload = token ? { csrf_token: token } : {};
    const headers = token ? { "X-CSRF-Token": token } : {};
    await apiCall("DELETE", "brand-icon", payload, headers);
    const result = { custom: false, etag: "", updated_at: "", mime: "", size: 0, url: "", data_url: "" };
    writeBrandIconCache(result);
    return result;
  }

  function notifyToast(message, tone) {
    if (!globalRoot || !globalRoot.document) return;
    if (typeof globalRoot.toast === "function") {
      try {
        globalRoot.toast(message, tone === "error" ? "error" : "ok");
        return;
      } catch (_) {}
    }
    const toastEl = globalRoot.document.getElementById("toast");
    if (!toastEl) return;
    toastEl.textContent = String(message || "");
    toastEl.hidden = false;
    toastEl.classList.add("is-on");
    if (tone === "error") toastEl.classList.add("is-error");
    else toastEl.classList.remove("is-error");
    if (typeof globalRoot.setTimeout === "function") {
      globalRoot.setTimeout(() => {
        toastEl.classList.remove("is-on");
        if (toastEl.dataset && toastEl.dataset.mcBiOwn) toastEl.hidden = true;
      }, 2400);
    }
  }

  function broadcastSync(meta) {
    try {
      const storage = getSafeStorage();
      if (storage && typeof storage.setItem === "function") {
        storage.setItem(
          SYNC_STORAGE_KEY,
          JSON.stringify({
            custom: Boolean(meta && meta.custom),
            updated_at: compactText(meta && meta.updated_at),
            ts: Date.now(),
          })
        );
      }
    } catch (_) {}
    try {
      if (globalRoot && typeof globalRoot.dispatchEvent === "function" && typeof CustomEvent === "function") {
        globalRoot.dispatchEvent(new CustomEvent("mc:brand-icon-changed", { detail: Object.assign({}, meta) }));
      }
    } catch (_) {}
  }

  function findEmblemTargets(doc) {
    const d = doc || (globalRoot && globalRoot.document);
    if (!d || typeof d.querySelectorAll !== "function") return [];
    const found = [];
    d.querySelectorAll(".rail-brand .brand-mark, header.top .brand .heart").forEach((el) => {
      if (el) found.push(el);
    });
    return found;
  }

  function bindEmblemTrigger(el) {
    if (!el || el.dataset.mcBiBound === "1") return;
    el.dataset.mcBiBound = "1";
    el.classList.add("mc-brand-trigger");
    el.removeAttribute("aria-hidden");
    el.setAttribute("role", "button");
    el.setAttribute("tabindex", "0");
    el.setAttribute("aria-label", "点击自定义左上角图标");
    el.setAttribute("title", "点击自定义左上角图标");

    const badge = globalRoot.document.createElement("span");
    badge.className = "mc-brand-edit-badge";
    badge.setAttribute("aria-hidden", "true");
    badge.innerHTML = EDIT_BADGE_SVG;
    el.appendChild(badge);

    el.addEventListener("click", (event) => {
      if (event && typeof event.preventDefault === "function") event.preventDefault();
      if (event && typeof event.stopPropagation === "function") event.stopPropagation();
      openStudio();
    });
    el.addEventListener("keydown", (event) => {
      if (event && (event.key === "Enter" || event.key === " ")) {
        event.preventDefault();
        openStudio();
      }
    });
  }

  function getRootBrandIconState(doc) {
    const d = doc || (globalRoot && globalRoot.document);
    const rootEl = d && d.documentElement;
    return (rootEl && rootEl.dataset && compactText(rootEl.dataset.mcBrandIcon)) || "";
  }

  function setRootBrandIconState(state, bootSrc, doc, options) {
    const d = doc || (globalRoot && globalRoot.document);
    const rootEl = d && d.documentElement;
    if (!rootEl) return;
    const nextState = state === "custom" ? "custom" : state === "loading" ? "loading" : "default";
    if (rootEl.dataset) {
      if (rootEl.dataset.mcBrandIcon !== nextState) {
        rootEl.dataset.mcBrandIcon = nextState;
      }
      if (!options || !options.fromBootCache) {
        rootEl.dataset.mcBrandIconHydrated = "1";
      }
    }
    if (rootEl.style) {
      if (nextState === "custom") {
        const safe = sanitizeBrandImageSrc(bootSrc);
        if (safe && typeof rootEl.style.setProperty === "function") {
          const cssVal = 'url("' + safe + '")';
          if (typeof rootEl.style.getPropertyValue !== "function" || rootEl.style.getPropertyValue("--mc-brand-icon-boot-img") !== cssVal) {
            rootEl.style.setProperty("--mc-brand-icon-boot-img", cssVal);
          }
        }
      } else if (typeof rootEl.style.removeProperty === "function") {
        rootEl.style.removeProperty("--mc-brand-icon-boot-img");
      }
    }
  }

  function blobToDataUrl(blob) {
    const ReaderCtor = globalRoot && globalRoot.FileReader;
    if (!blob || typeof ReaderCtor !== "function") return Promise.resolve("");
    return new Promise((resolve) => {
      try {
        const reader = new ReaderCtor();
        reader.onerror = () => resolve("");
        reader.onload = () => resolve(typeof reader.result === "string" ? reader.result : "");
        reader.readAsDataURL(blob);
      } catch (_) {
        resolve("");
      }
    });
  }

  async function fetchBrandIconAsDataUrl(url) {
    const safeUrl = sanitizeBrandImageSrc(url);
    if (!safeUrl || /^data:/i.test(safeUrl) || !canUseHttp()) return "";
    if (typeof (globalRoot && globalRoot.FileReader) !== "function") return "";
    try {
      const resp = await globalRoot.fetch(safeUrl, {
        method: "GET",
        credentials: "same-origin",
      });
      if (!resp || !resp.ok || typeof resp.blob !== "function") return "";
      const blob = await resp.blob();
      if (!blob || !blob.size || blob.size > MAX_CACHE_IMAGE_BYTES) return "";
      const rawDataUrl = await blobToDataUrl(blob);
      const safeDataUrl = sanitizeBrandImageSrc(rawDataUrl);
      if (!safeDataUrl || !/^data:/i.test(safeDataUrl) || safeDataUrl.length > MAX_CACHE_DATA_URL_CHARS) {
        return "";
      }
      return safeDataUrl;
    } catch (_) {
      return "";
    }
  }

  function decodeImageOffscreen(src) {
    const safeSrc = sanitizeBrandImageSrc(src);
    if (!safeSrc) return Promise.resolve({ ok: false, src: "" });
    const ImageCtor = globalRoot && globalRoot.Image;
    if (typeof ImageCtor !== "function") {
      return Promise.resolve({ ok: true, src: safeSrc });
    }
    return new Promise((resolve) => {
      let settled = false;
      const finish = (ok) => {
        if (settled) return;
        settled = true;
        resolve({ ok: Boolean(ok), src: ok ? safeSrc : "" });
      };
      try {
        const img = new ImageCtor();
        img.decoding = "async";
        img.onload = () => {
          if (typeof img.decode === "function") {
            img.decode().then(() => finish(true), () => finish(Boolean(img.naturalWidth > 0 || img.complete)));
          } else {
            finish(true);
          }
        };
        img.onerror = () => finish(false);
        img.src = safeSrc;
        if (typeof img.decode === "function") {
          img.decode().then(
            () => finish(true),
            () => {
              if (img.complete && img.naturalWidth > 0) finish(true);
              else if (img.complete) finish(false);
            }
          );
        } else if (img.complete && img.naturalWidth > 0) {
          finish(true);
        }
      } catch (_) {
        finish(false);
      }
    });
  }

  function scheduleFrameReveal(frame) {
    if (!frame || !frame.classList) return;
    if (globalRoot && typeof globalRoot.requestAnimationFrame === "function") {
      globalRoot.requestAnimationFrame(() => {
        if (frame.parentNode) {
          frame.classList.add("is-ready");
        }
      });
    } else {
      frame.classList.add("is-ready");
    }
  }

  function fallbackToDefaultCleanly(doc, options) {
    const d = doc || (globalRoot && globalRoot.document);
    const keepDefaultCache = Boolean(options && options.cacheDefault);
    if (keepDefaultCache) {
      writeBrandIconCache({ custom: false });
    } else {
      clearBrandIconCache();
    }
    studioState.meta = { custom: false, etag: "", updated_at: "", mime: "", size: 0, url: "", data_url: "" };
    applyMetaToTargets(studioState.meta, d);
  }

  function attachImageErrorHandler(img, el, doc) {
    if (!img || img.dataset.mcBiErrBound === "1") return;
    img.dataset.mcBiErrBound = "1";
    img.onerror = null;
    img.addEventListener("error", async () => {
      img.dataset.mcBiBroken = "1";
      if (img.dataset.mcBiFallbackTried === "1") {
        fallbackToDefaultCleanly(doc, { cacheDefault: false });
        return;
      }
      img.dataset.mcBiFallbackTried = "1";
      try {
        const full = await fetchMeta({ includeData: true });
        const safeFallback = full.custom ? sanitizeBrandImageSrc(full.data_url) : "";
        if (safeFallback) {
          const decoded = await decodeImageOffscreen(safeFallback);
          if (decoded.ok) {
            studioState.meta = full;
            writeBrandIconCache(full);
            img.dataset.mcBiBroken = "0";
            img.dataset.mcBiVersion = extractVersionFromMeta(full);
            img.setAttribute("src", safeFallback);
            setRootBrandIconState("custom", safeFallback, doc);
            return;
          }
        }
        if (!full.custom) {
          fallbackToDefaultCleanly(doc, { cacheDefault: true });
          return;
        }
      } catch (_) {}
      fallbackToDefaultCleanly(doc, { cacheDefault: false });
    });
  }

  function targetsMatchActiveVersion(targets, version, fallbackSrc) {
    if (!targets || !targets.length) return false;
    return targets.every((el) => {
      if (!el || !el.classList || !el.classList.contains("has-custom-icon")) return false;
      const frame = el.querySelector(".mc-brand-frame");
      const img = frame && frame.querySelector("img.mc-brand-img");
      if (!img || img.dataset.mcBiBroken === "1") return false;
      const currentSrc = img.getAttribute("src") || "";
      if (!currentSrc) return false;
      if (version && img.dataset.mcBiVersion === version) return true;
      return Boolean(fallbackSrc && currentSrc === fallbackSrc);
    });
  }

  function applyMetaToTargets(meta, doc, options) {
    const d = doc || (globalRoot && globalRoot.document);
    const opts = options || {};
    const targets = findEmblemTargets(d);
    const src = meta && meta.custom ? sanitizeBrandImageSrc(meta.data_url || meta.url) : "";
    const version = compactText(opts.version) || extractVersionFromMeta(meta);
    let mutated = false;

    if (!src) {
      setRootBrandIconState("default", "", d, opts);
      targets.forEach((el) => {
        bindEmblemTrigger(el);
        const frame = el.querySelector(".mc-brand-frame");
        if (el.classList.contains("has-custom-icon")) {
          el.classList.remove("has-custom-icon");
          mutated = true;
        }
        if (frame && frame.parentNode) {
          frame.parentNode.removeChild(frame);
          mutated = true;
        }
      });
      return { state: "default", mutated };
    }

    setRootBrandIconState("custom", src, d, opts);
    targets.forEach((el) => {
      bindEmblemTrigger(el);
      let frame = el.querySelector(".mc-brand-frame");
      let img = frame && frame.querySelector("img.mc-brand-img");
      const alreadyMatching =
        el.classList.contains("has-custom-icon") &&
        Boolean(img) &&
        img.dataset.mcBiBroken !== "1" &&
        (img.getAttribute("src") === src || (version && img.dataset.mcBiVersion === version));

      if (alreadyMatching) {
        if (!frame.classList.contains("is-ready")) {
          frame.classList.add("is-ready");
        }
        attachImageErrorHandler(img, el, d);
        return;
      }

      mutated = true;
      el.classList.add("has-custom-icon");
      const createdFrame = !frame;
      if (!frame) {
        frame = d.createElement("span");
        frame.className = opts.reveal ? "mc-brand-frame" : "mc-brand-frame is-ready is-instant";
      } else if (!opts.reveal) {
        frame.classList.add("is-ready");
      }

      const createdImg = !img;
      if (!img) {
        img = d.createElement("img");
        img.className = "mc-brand-img";
        img.alt = "";
        img.decoding = opts.instant ? "sync" : "async";
      }
      attachImageErrorHandler(img, el, d);

      img.dataset.mcBiVersion = version;
      img.dataset.mcBiBroken = "0";
      img.dataset.mcBiFallbackTried = "0";
      if (img.getAttribute("src") !== src) {
        img.setAttribute("src", src);
      }

      if (createdImg) {
        frame.appendChild(img);
      }
      if (createdFrame) {
        el.insertBefore(frame, el.firstChild);
      }

      if (opts.reveal && createdFrame) {
        scheduleFrameReveal(frame);
      } else if (opts.reveal && !frame.classList.contains("is-ready")) {
        scheduleFrameReveal(frame);
      }
    });

    return { state: "custom", mutated };
  }

  async function hydrate() {
    const seq = (studioState.hydrateSeq += 1);
    const d = globalRoot && globalRoot.document;
    const targets = findEmblemTargets(d);
    targets.forEach(bindEmblemTrigger);

    // 1) 优先消费本地缓存，确保冷/热态首帧均零闪烁
    const cached = readBrandIconCache();
    if (cached && cached.state === "custom" && cached.src) {
      studioState.meta = {
        custom: true,
        etag: cached.etag,
        updated_at: cached.updatedAt,
        mime: cached.mime,
        size: cached.size,
        url: cached.imageUrl,
        data_url: cached.dataUrl,
      };
      if (!targetsMatchActiveVersion(targets, cached.etag, cached.src)) {
        applyMetaToTargets(studioState.meta, d, {
          instant: true,
          fromBootCache: true,
          version: cached.etag,
        });
      } else {
        // 升级 boot 阶段注入图片的错误兜底监听，不改动任何 src/DOM
        targets.forEach((el) => {
          const img = el && el.querySelector("img.mc-brand-img");
          if (img) attachImageErrorHandler(img, el, d);
        });
      }
    } else if (cached && cached.state === "default") {
      setRootBrandIconState("default", "", d, { fromBootCache: true });
    } else if (!getRootBrandIconState(d)) {
      setRootBrandIconState("loading", "", d, { fromBootCache: true });
    }

    try {
      // 2) 后台 Stale-While-Revalidate：嵌入式桥接环境带 include_data=1，纯 HTTP 仅请求轻量 meta
      const preferIncludeData = Boolean(getBridge()) || !canUseHttp();
      const meta = await fetchMeta({ includeData: preferIncludeData });
      if (seq !== studioState.hydrateSeq) return studioState.meta;

      // 2a) 服务端确认当前为默认图标
      if (!meta.custom) {
        writeBrandIconCache(meta);
        studioState.meta = meta;
        const alreadyDefault =
          getRootBrandIconState(d) === "default" &&
          targets.every((el) => !el.classList.contains("has-custom-icon") && !el.querySelector(".mc-brand-frame"));
        if (alreadyDefault) {
          setRootBrandIconState("default", "", d);
          return meta;
        }
        applyMetaToTargets(meta, d);
        return meta;
      }

      // 2b) 服务端版本与本地缓存完全一致 -> ZERO DOM/src 变更（零闪烁）
      const nextVersion = extractVersionFromMeta(meta);
      let effectiveMeta = Object.assign({}, meta, { etag: nextVersion });
      if (cached && isSameCachedVersion(cached, meta)) {
        const merged = Object.assign({}, meta, {
          etag: nextVersion || cached.etag,
          data_url: sanitizeBrandImageSrc(meta.data_url) || cached.dataUrl,
        });
        effectiveMeta = merged;
        studioState.meta = merged;

        if (targetsMatchActiveVersion(targets, nextVersion || cached.etag, merged.data_url || merged.url)) {
          setRootBrandIconState("custom", merged.data_url || merged.url, d);
          // 静默补全小图 dataUrl 缓存（下次刷新零网络首帧），绝不触发当前页面 DOM 变更
          if (!cached.dataUrl) {
            if (merged.data_url) {
              writeBrandIconCache(merged);
            } else if (merged.url && merged.size > 0 && merged.size <= MAX_CACHE_IMAGE_BYTES) {
              fetchBrandIconAsDataUrl(merged.url).then((du) => {
                if (du && seq === studioState.hydrateSeq) {
                  merged.data_url = du;
                  studioState.meta = merged;
                  writeBrandIconCache(merged);
                }
              });
            }
          }
          return merged;
        }
      }

      // 2c) 冷启动无缓存 或 图标版本已更新：离屏解码后再平滑呈现（160ms ease）
      const wasLoading = getRootBrandIconState(d) === "loading" || !cached;
      let finalMeta = Object.assign({}, effectiveMeta);
      let candidateSrc = sanitizeBrandImageSrc(finalMeta.data_url);
      if (!candidateSrc && finalMeta.url && finalMeta.size > 0 && finalMeta.size <= MAX_CACHE_IMAGE_BYTES) {
        const fetchedDataUrl = await fetchBrandIconAsDataUrl(finalMeta.url);
        if (seq !== studioState.hydrateSeq) return studioState.meta;
        if (fetchedDataUrl) {
          finalMeta.data_url = fetchedDataUrl;
          candidateSrc = fetchedDataUrl;
        }
      }
      if (!candidateSrc) {
        candidateSrc = sanitizeBrandImageSrc(finalMeta.url);
      }

      let decoded = await decodeImageOffscreen(candidateSrc);
      if (seq !== studioState.hydrateSeq) return studioState.meta;

      if (!decoded.ok && candidateSrc && !/^data:/i.test(candidateSrc)) {
        try {
          const full = await fetchMeta({ includeData: true });
          if (seq !== studioState.hydrateSeq) return studioState.meta;
          const fallbackData = full.custom ? sanitizeBrandImageSrc(full.data_url) : "";
          if (fallbackData) {
            const retryDecoded = await decodeImageOffscreen(fallbackData);
            if (seq !== studioState.hydrateSeq) return studioState.meta;
            if (retryDecoded.ok) {
              finalMeta = Object.assign({}, full, { etag: extractVersionFromMeta(full) });
              decoded = retryDecoded;
            }
          }
        } catch (_) {}
      }

      if (!decoded.ok) {
        fallbackToDefaultCleanly(d, { cacheDefault: false });
        return studioState.meta;
      }

      studioState.meta = finalMeta;
      writeBrandIconCache(finalMeta);
      applyMetaToTargets(finalMeta, d, {
        reveal: wasLoading,
        instant: !wasLoading,
        version: finalMeta.etag || nextVersion,
      });
      return finalMeta;
    } catch (_) {
      // 网络离线兜底：若当前仍停在 loading 占位，平滑回退到默认图标，绝不永久空白
      if (seq === studioState.hydrateSeq && getRootBrandIconState(d) === "loading") {
        setRootBrandIconState("default", "", d);
      }
      return studioState.meta;
    }
  }

  /* ---- Studio 弹窗渲染与画布裁剪交互 ---- */
  function buildModalMarkup() {
    return (
      '<div class="mc-bi-modal" role="dialog" aria-modal="true" aria-labelledby="mcBiTitle">' +
        '<div class="mc-bi-head">' +
          '<div class="mc-bi-head-copy">' +
            '<h2 id="mcBiTitle">自定义左上角图标</h2>' +
            "<p>同步应用于「记忆面板」圆角方徽章与「她记得的人」星珠，支持拖拽居中与实时双预览</p>" +
          "</div>" +
          '<button class="mc-bi-close" type="button" id="mcBiClose" aria-label="关闭">×</button>' +
        "</div>" +
        '<div class="mc-bi-body">' +
          '<div class="mc-bi-stage-col">' +
            '<input id="mcBiFileInput" class="mc-bi-file-input" type="file" accept="image/png,image/jpeg,image/webp,image/gif" />' +
            '<label class="mc-bi-dropzone" id="mcBiDropzone" for="mcBiFileInput">' +
              '<span class="mc-bi-drop-icon" aria-hidden="true">' + UPLOAD_ICON_SVG + "</span>" +
              "<strong>点击选择或拖拽图片到这里</strong>" +
              "<span>支持 PNG / JPG / WEBP / GIF（最大 2 MB）<br/>支持拖动构图与 1×–3× 缩放，轻松居中角色头像</span>" +
            "</label>" +
            '<div class="mc-bi-crop-wrap" id="mcBiCropWrap" hidden>' +
              '<div class="mc-bi-canvas-shell" id="mcBiCanvasShell">' +
                '<canvas class="mc-bi-canvas" id="mcBiCanvas" width="240" height="240"></canvas>' +
                '<span class="mc-bi-circle-guide" aria-hidden="true"></span>' +
              "</div>" +
              '<div class="mc-bi-crop-tip">拖动画面调整构图 · 虚线圈为「她记得的人」圆形可见安全区</div>' +
              '<div class="mc-bi-zoom-row">' +
                '<button class="mc-bi-mini-btn" type="button" id="mcBiZoomOut" aria-label="缩小">−</button>' +
                '<input id="mcBiZoomRange" type="range" min="1" max="3" step="0.02" value="1" aria-label="缩放比例" />' +
                '<button class="mc-bi-mini-btn" type="button" id="mcBiZoomIn" aria-label="放大">+</button>' +
                '<span class="mc-bi-zoom-val" id="mcBiZoomVal">1.00×</span>' +
              "</div>" +
              '<div class="mc-bi-zoom-row">' +
                '<button class="mc-bi-mini-btn" type="button" id="mcBiCenterBtn">居中复位</button>' +
                '<button class="mc-bi-mini-btn" type="button" id="mcBiRepickBtn">重新选图</button>' +
              "</div>" +
              '<label class="mc-bi-gif-opt" id="mcBiGifOpt" hidden>' +
                '<input id="mcBiPreserveGif" type="checkbox" checked />' +
                "<span>保留 GIF 动图原样上传（取消勾选则裁剪导出高清静态 PNG）</span>" +
              "</label>" +
            "</div>" +
            '<div class="mc-bi-error" id="mcBiError" role="alert" hidden></div>' +
          "</div>" +
          '<div class="mc-bi-preview-col">' +
            '<span class="mc-bi-preview-heading">双端实时预览</span>' +
            '<div class="mc-bi-preview-card">' +
              '<span class="mc-bi-preview-label">记忆面板 · 侧栏圆角方徽章 (30×30)</span>' +
              '<div class="mc-bi-mock-bar">' +
                '<span class="mc-bi-mock-square" id="mcBiPrevSquare"></span>' +
                '<span class="mc-bi-mock-copy"><b>记忆面板</b><small>我会牢牢记住你</small></span>' +
              "</div>" +
            "</div>" +
            '<div class="mc-bi-preview-card">' +
              '<span class="mc-bi-preview-label">她记得的人 · 顶栏圆形星珠 (34×34)</span>' +
              '<div class="mc-bi-mock-bar">' +
                '<span class="mc-bi-mock-orb" id="mcBiPrevOrb"></span>' +
                '<span class="mc-bi-mock-copy"><b>她记得的人</b><small>跨页即时同步</small></span>' +
              "</div>" +
            "</div>" +
            '<div class="mc-bi-spec-note">' +
              "图标仅保存在插件数据目录，不修改源码；服务端强制校验位图魔数并剥离 EXIF，导出 256×256 高清图标，可随时一键恢复默认。" +
            "</div>" +
          "</div>" +
        "</div>" +
        '<div class="mc-bi-foot">' +
          '<button class="mc-bi-btn is-danger" type="button" id="mcBiResetBtn">恢复默认图标</button>' +
          '<div class="mc-bi-foot-right">' +
            '<button class="mc-bi-btn" type="button" id="mcBiCancelBtn">取消</button>' +
            '<button class="mc-bi-btn is-primary" type="button" id="mcBiSaveBtn" disabled>保存并应用</button>' +
          "</div>" +
        "</div>" +
      "</div>"
    );
  }

  function showStudioError(message) {
    const overlay = studioState.overlayEl;
    if (!overlay) return;
    const errEl = overlay.querySelector("#mcBiError");
    if (!errEl) return;
    const msg = compactText(message);
    errEl.textContent = msg;
    errEl.hidden = !msg;
  }

  function setPreviewSrc(src) {
    const overlay = studioState.overlayEl;
    if (!overlay) return;
    const safeSrc = sanitizeBrandImageSrc(src);
    const sq = overlay.querySelector("#mcBiPrevSquare");
    const orb = overlay.querySelector("#mcBiPrevOrb");
    const html = safeSrc ? '<img src="' + escHtml(safeSrc) + '" alt="" />' : "";
    if (sq) sq.innerHTML = html;
    if (orb) orb.innerHTML = html;
  }

  function renderCropStage() {
    const overlay = studioState.overlayEl;
    if (!overlay) return;
    const img = studioState.pickedImage;
    const canvas = overlay.querySelector("#mcBiCanvas");
    const zoomRange = overlay.querySelector("#mcBiZoomRange");
    const zoomVal = overlay.querySelector("#mcBiZoomVal");
    const saveBtn = overlay.querySelector("#mcBiSaveBtn");

    if (!img || !canvas) {
      const currentSrc = studioState.meta.custom ? compactText(studioState.meta.data_url || studioState.meta.url) : "";
      setPreviewSrc(currentSrc);
      if (saveBtn) saveBtn.disabled = true;
      return;
    }

    const rect = computeCropDrawRect(
      img.naturalWidth || img.width,
      img.naturalHeight || img.height,
      STAGE_SIZE,
      studioState.zoom,
      studioState.panX,
      studioState.panY
    );
    studioState.zoom = rect.zoom;
    studioState.panX = rect.panX;
    studioState.panY = rect.panY;

    if (zoomRange) zoomRange.value = rect.zoom.toFixed(2);
    if (zoomVal) zoomVal.textContent = rect.zoom.toFixed(2) + "×";

    const ctx = canvas.getContext && canvas.getContext("2d");
    if (ctx) {
      ctx.clearRect(0, 0, STAGE_SIZE, STAGE_SIZE);
      ctx.imageSmoothingEnabled = true;
      ctx.imageSmoothingQuality = "high";
      ctx.drawImage(img, rect.x, rect.y, rect.drawW, rect.drawH);
      if (studioState.pickedIsGif && studioState.preserveGif && studioState.pickedDataUrl) {
        setPreviewSrc(studioState.pickedDataUrl);
      } else {
        try {
          setPreviewSrc(canvas.toDataURL("image/png"));
        } catch (_) {}
      }
    }
    if (saveBtn) saveBtn.disabled = studioState.saving;
  }

  function exportCroppedDataUrl() {
    if (studioState.pickedIsGif && studioState.preserveGif && studioState.pickedDataUrl) {
      return studioState.pickedDataUrl;
    }
    const img = studioState.pickedImage;
    if (!img || !globalRoot || !globalRoot.document) return "";
    const outCanvas = globalRoot.document.createElement("canvas");
    outCanvas.width = EXPORT_EDGE;
    outCanvas.height = EXPORT_EDGE;
    const ctx = outCanvas.getContext("2d");
    const ratio = EXPORT_EDGE / STAGE_SIZE;
    const rect = computeCropDrawRect(
      img.naturalWidth || img.width,
      img.naturalHeight || img.height,
      STAGE_SIZE,
      studioState.zoom,
      studioState.panX,
      studioState.panY
    );
    ctx.clearRect(0, 0, EXPORT_EDGE, EXPORT_EDGE);
    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = "high";
    ctx.drawImage(img, rect.x * ratio, rect.y * ratio, rect.drawW * ratio, rect.drawH * ratio);
    return outCanvas.toDataURL("image/png");
  }

  function syncModalButtons() {
    const overlay = studioState.overlayEl;
    if (!overlay) return;
    const resetBtn = overlay.querySelector("#mcBiResetBtn");
    const saveBtn = overlay.querySelector("#mcBiSaveBtn");
    if (resetBtn) {
      resetBtn.disabled = studioState.saving || !studioState.meta.custom;
    }
    if (saveBtn) {
      saveBtn.disabled = studioState.saving || !studioState.pickedImage;
      saveBtn.textContent = studioState.saving ? "正在保存…" : "保存并应用";
    }
  }

  function handlePickedFile(file) {
    showStudioError("");
    const verdict = validatePickedFile(file);
    if (!verdict.ok) {
      showStudioError(verdict.error);
      return;
    }
    const ReaderCtor = globalRoot && globalRoot.FileReader;
    const ImageCtor = globalRoot && globalRoot.Image;
    if (!ReaderCtor || !ImageCtor) {
      showStudioError("当前环境不支持本地图片读取。");
      return;
    }
    const reader = new ReaderCtor();
    reader.onerror = () => showStudioError("读取图片文件失败，请重试。");
    reader.onload = () => {
      const dataUrl = typeof reader.result === "string" ? reader.result : "";
      if (!dataUrl) {
        showStudioError("读取图片内容为空。");
        return;
      }
      const img = new ImageCtor();
      img.onerror = () => showStudioError("无法解析图片，请确认文件未损坏且为 PNG/JPG/WEBP/GIF。");
      img.onload = () => {
        studioState.pickedImage = img;
        studioState.pickedDataUrl = dataUrl;
        studioState.pickedIsGif = Boolean(verdict.isGif);
        studioState.preserveGif = Boolean(verdict.isGif);
        studioState.zoom = 1;
        studioState.panX = 0;
        studioState.panY = 0;

        const overlay = studioState.overlayEl;
        if (overlay) {
          const drop = overlay.querySelector("#mcBiDropzone");
          const cropWrap = overlay.querySelector("#mcBiCropWrap");
          const gifOpt = overlay.querySelector("#mcBiGifOpt");
          const gifChk = overlay.querySelector("#mcBiPreserveGif");
          if (drop) drop.hidden = true;
          if (cropWrap) cropWrap.hidden = false;
          if (gifOpt) gifOpt.hidden = !studioState.pickedIsGif;
          if (gifChk) gifChk.checked = studioState.preserveGif;
        }
        renderCropStage();
        syncModalButtons();
      };
      img.src = dataUrl;
    };
    reader.readAsDataURL(file);
  }

  function ensureModalMounted() {
    if (studioState.overlayEl) return studioState.overlayEl;
    if (!globalRoot || !globalRoot.document || !globalRoot.document.body) return null;
    const overlay = globalRoot.document.createElement("div");
    overlay.className = "mc-bi-overlay";
    overlay.id = "mcBrandIconOverlay";
    overlay.hidden = true;
    overlay.innerHTML = buildModalMarkup();
    globalRoot.document.body.appendChild(overlay);
    studioState.overlayEl = overlay;

    const closeBtn = overlay.querySelector("#mcBiClose");
    const cancelBtn = overlay.querySelector("#mcBiCancelBtn");
    const fileInput = overlay.querySelector("#mcBiFileInput");
    const dropzone = overlay.querySelector("#mcBiDropzone");
    const canvasShell = overlay.querySelector("#mcBiCanvasShell");
    const zoomRange = overlay.querySelector("#mcBiZoomRange");
    const zoomOut = overlay.querySelector("#mcBiZoomOut");
    const zoomIn = overlay.querySelector("#mcBiZoomIn");
    const centerBtn = overlay.querySelector("#mcBiCenterBtn");
    const repickBtn = overlay.querySelector("#mcBiRepickBtn");
    const gifChk = overlay.querySelector("#mcBiPreserveGif");
    const saveBtn = overlay.querySelector("#mcBiSaveBtn");
    const resetBtn = overlay.querySelector("#mcBiResetBtn");

    overlay.addEventListener("click", (event) => {
      if (event.target === overlay) closeStudio();
    });
    if (closeBtn) closeBtn.addEventListener("click", closeStudio);
    if (cancelBtn) cancelBtn.addEventListener("click", closeStudio);

    if (fileInput) {
      fileInput.addEventListener("change", () => {
        const picked = fileInput.files && fileInput.files[0];
        if (picked) handlePickedFile(picked);
        fileInput.value = "";
      });
    }
    if (dropzone) {
      ["dragenter", "dragover"].forEach((ev) => {
        dropzone.addEventListener(ev, (event) => {
          event.preventDefault();
          dropzone.classList.add("is-dragover");
        });
      });
      ["dragleave", "drop"].forEach((ev) => {
        dropzone.addEventListener(ev, (event) => {
          event.preventDefault();
          dropzone.classList.remove("is-dragover");
        });
      });
      dropzone.addEventListener("drop", (event) => {
        const file = event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files[0];
        if (file) handlePickedFile(file);
      });
    }

    if (canvasShell) {
      canvasShell.addEventListener("pointerdown", (event) => {
        if (!studioState.pickedImage) return;
        studioState.dragging = true;
        studioState.dragStartX = event.clientX;
        studioState.dragStartY = event.clientY;
        studioState.dragOriginPanX = studioState.panX;
        studioState.dragOriginPanY = studioState.panY;
        if (typeof canvasShell.setPointerCapture === "function") {
          try { canvasShell.setPointerCapture(event.pointerId); } catch (_) {}
        }
      });
      canvasShell.addEventListener("pointermove", (event) => {
        if (!studioState.dragging || !studioState.pickedImage) return;
        const dx = event.clientX - studioState.dragStartX;
        const dy = event.clientY - studioState.dragStartY;
        studioState.panX = studioState.dragOriginPanX + dx;
        studioState.panY = studioState.dragOriginPanY + dy;
        renderCropStage();
      });
      const endDrag = () => {
        studioState.dragging = false;
      };
      canvasShell.addEventListener("pointerup", endDrag);
      canvasShell.addEventListener("pointercancel", endDrag);
      canvasShell.addEventListener(
        "wheel",
        (event) => {
          if (!studioState.pickedImage) return;
          event.preventDefault();
          const step = event.deltaY < 0 ? 0.12 : -0.12;
          studioState.zoom = clamp(studioState.zoom + step, 1, 3);
          renderCropStage();
        },
        { passive: false }
      );
    }

    if (zoomRange) {
      zoomRange.addEventListener("input", () => {
        studioState.zoom = clamp(Number(zoomRange.value) || 1, 1, 3);
        renderCropStage();
      });
    }
    if (zoomOut) {
      zoomOut.addEventListener("click", () => {
        studioState.zoom = clamp(studioState.zoom - 0.15, 1, 3);
        renderCropStage();
      });
    }
    if (zoomIn) {
      zoomIn.addEventListener("click", () => {
        studioState.zoom = clamp(studioState.zoom + 0.15, 1, 3);
        renderCropStage();
      });
    }
    if (centerBtn) {
      centerBtn.addEventListener("click", () => {
        studioState.zoom = 1;
        studioState.panX = 0;
        studioState.panY = 0;
        renderCropStage();
      });
    }
    if (repickBtn && fileInput) {
      repickBtn.addEventListener("click", () => fileInput.click());
    }
    if (gifChk) {
      gifChk.addEventListener("change", () => {
        studioState.preserveGif = Boolean(gifChk.checked);
        renderCropStage();
      });
    }

    if (saveBtn) {
      saveBtn.addEventListener("click", async () => {
        if (!studioState.pickedImage || studioState.saving) return;
        showStudioError("");
        studioState.saving = true;
        syncModalButtons();
        try {
          const dataUrl = exportCroppedDataUrl();
          if (!dataUrl) throw new Error("导出裁剪图像失败，请重新选图。");
          const saved = await saveBrandIcon(dataUrl);
          await decodeImageOffscreen(saved.data_url || saved.url);
          studioState.hydrateSeq += 1;
          studioState.meta = saved;
          applyMetaToTargets(saved, null, { instant: true, version: extractVersionFromMeta(saved) });
          broadcastSync(saved);
          notifyToast("左上角图标已更新", "ok");
          closeStudio();
        } catch (error) {
          showStudioError((error && error.message) || "保存图标失败，请稍后重试。");
        } finally {
          studioState.saving = false;
          syncModalButtons();
        }
      });
    }

    if (resetBtn) {
      resetBtn.addEventListener("click", async () => {
        if (studioState.saving || !studioState.meta.custom) return;
        showStudioError("");
        studioState.saving = true;
        syncModalButtons();
        try {
          const cleared = await deleteBrandIcon();
          studioState.hydrateSeq += 1;
          studioState.meta = cleared;
          studioState.pickedImage = null;
          studioState.pickedDataUrl = "";
          applyMetaToTargets(cleared);
          broadcastSync(cleared);
          notifyToast("已恢复默认左上角图标", "ok");
          closeStudio();
        } catch (error) {
          showStudioError((error && error.message) || "恢复默认图标失败，请稍后重试。");
        } finally {
          studioState.saving = false;
          syncModalButtons();
        }
      });
    }

    return overlay;
  }

  function resetStudioPickerUi() {
    studioState.pickedImage = null;
    studioState.pickedDataUrl = "";
    studioState.pickedIsGif = false;
    studioState.preserveGif = true;
    studioState.zoom = 1;
    studioState.panX = 0;
    studioState.panY = 0;
    const overlay = studioState.overlayEl;
    if (!overlay) return;
    const drop = overlay.querySelector("#mcBiDropzone");
    const cropWrap = overlay.querySelector("#mcBiCropWrap");
    const gifOpt = overlay.querySelector("#mcBiGifOpt");
    if (drop) drop.hidden = false;
    if (cropWrap) cropWrap.hidden = true;
    if (gifOpt) gifOpt.hidden = true;
    showStudioError("");
  }

  function openStudio() {
    const overlay = ensureModalMounted();
    if (!overlay) return;
    if (studioState.modalOpen && !overlay.hidden) {
      const closeBtn = overlay.querySelector("#mcBiClose");
      if (closeBtn && typeof closeBtn.focus === "function") {
        try { closeBtn.focus({ preventScroll: true }); } catch (_) { closeBtn.focus(); }
      }
      return;
    }
    studioState.lastFocused = globalRoot.document ? globalRoot.document.activeElement : null;
    resetStudioPickerUi();
    overlay.hidden = false;
    studioState.modalOpen = true;
    renderCropStage();
    syncModalButtons();
    const closeBtn = overlay.querySelector("#mcBiClose");
    if (closeBtn && typeof closeBtn.focus === "function") {
      try { closeBtn.focus({ preventScroll: true }); } catch (_) { closeBtn.focus(); }
    }
  }

  function closeStudio() {
    if (!studioState.overlayEl) return;
    studioState.overlayEl.hidden = true;
    studioState.modalOpen = false;
    studioState.dragging = false;
    const prev = studioState.lastFocused;
    studioState.lastFocused = null;
    if (prev && typeof prev.focus === "function") {
      try { prev.focus({ preventScroll: true }); } catch (_) {}
    }
  }

  function handleUrlTrigger() {
    if (!globalRoot || !globalRoot.location) return;
    const hash = compactText(globalRoot.location.hash).toLowerCase();
    let focusParam = "";
    try {
      if (typeof URLSearchParams === "function") {
        focusParam = compactText(new URLSearchParams(globalRoot.location.search || "").get("focus")).toLowerCase();
      }
    } catch (_) {}
    if (hash === "#brand-icon" || focusParam === "brand-icon") {
      openStudio();
      try {
        if (globalRoot.history && typeof globalRoot.history.replaceState === "function") {
          let nextSearch = globalRoot.location.search || "";
          if (focusParam === "brand-icon" && typeof URLSearchParams === "function") {
            const sp = new URLSearchParams(nextSearch);
            sp.delete("focus");
            const qs = sp.toString();
            nextSearch = qs ? "?" + qs : "";
          }
          const nextHash = hash === "#brand-icon" ? "" : (globalRoot.location.hash || "");
          globalRoot.history.replaceState(null, "", globalRoot.location.pathname + nextSearch + nextHash);
        }
      } catch (_) {}
    }
  }

  function boot() {
    if (studioState.booted) return;
    studioState.booted = true;
    registerSearchEntry();
    if (!globalRoot || !globalRoot.document) return;

    const runInit = () => {
      hydrate();
      handleUrlTrigger();
    };
    if (globalRoot.document.readyState === "loading") {
      globalRoot.document.addEventListener("DOMContentLoaded", runInit, { once: true });
    } else {
      runInit();
    }

    if (typeof globalRoot.addEventListener === "function") {
      globalRoot.addEventListener("hashchange", handleUrlTrigger);
      globalRoot.addEventListener("mc:open-brand-icon-studio", openStudio);
      globalRoot.addEventListener("storage", (event) => {
        if (!event) return;
        if (event.key === CACHE_STORAGE_KEY) {
          const fresh = readBrandIconCache();
          if (!fresh) {
            hydrate();
            return;
          }
          if (fresh.state === "default") {
            studioState.hydrateSeq += 1;
            studioState.meta = { custom: false, etag: "", updated_at: "", mime: "", size: 0, url: "", data_url: "" };
            applyMetaToTargets(studioState.meta);
            return;
          }
          const nextMeta = {
            custom: true,
            etag: fresh.etag,
            updated_at: fresh.updatedAt,
            mime: fresh.mime,
            size: fresh.size,
            url: fresh.imageUrl,
            data_url: fresh.dataUrl,
          };
          if (isSameCachedVersion(fresh, studioState.meta) && targetsMatchActiveVersion(findEmblemTargets(), fresh.etag, fresh.src)) {
            return;
          }
          decodeImageOffscreen(fresh.src).then((decoded) => {
            if (decoded.ok) {
              studioState.hydrateSeq += 1;
              studioState.meta = nextMeta;
              applyMetaToTargets(nextMeta, null, { instant: true, version: fresh.etag });
            } else {
              hydrate();
            }
          });
          return;
        }
        if (event.key === SYNC_STORAGE_KEY) {
          const fresh = readBrandIconCache();
          if (fresh && isSameCachedVersion(fresh, studioState.meta)) {
            const targets = findEmblemTargets();
            if (
              (fresh.state === "default" && getRootBrandIconState() === "default") ||
              (fresh.state === "custom" && targetsMatchActiveVersion(targets, fresh.etag, fresh.src))
            ) {
              return;
            }
          }
          hydrate();
        }
      });
      const imeState = { composing: false, lastCompositionEndAt: 0 };
      const imeNow = () =>
        typeof performance !== "undefined" && typeof performance.now === "function"
          ? performance.now()
          : Date.now();
      const isBrandImeComposing = (ev) => {
        const eng = globalRoot && globalRoot.MemorySearchEngine;
        if (eng && typeof eng.isImeComposing === "function") return eng.isImeComposing(ev, imeState);
        if (ev && (ev.isComposing || ev.keyCode === 229 || ev.key === "Process")) return true;
        if (imeState.composing) return true;
        if (imeState.lastCompositionEndAt > 0 && (ev && (ev.key === "Escape" || ev.key === "Enter"))) {
          return imeNow() - imeState.lastCompositionEndAt <= 80;
        }
        return false;
      };
      if (globalRoot.document && typeof globalRoot.document.addEventListener === "function") {
        globalRoot.document.addEventListener("compositionstart", () => { imeState.composing = true; }, true);
        globalRoot.document.addEventListener("compositionend", () => {
          imeState.composing = false;
          imeState.lastCompositionEndAt = imeNow();
        }, true);
      }
      const getStudioFocusables = (container) => {
        if (!container || typeof container.querySelectorAll !== "function") return [];
        const sel = 'button:not([disabled]), [href], input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
        return Array.from(container.querySelectorAll(sel)).filter((el) => {
          if (!el || el.hidden) return false;
          if (typeof el.closest === "function" && el.closest("[hidden]")) return false;
          return true;
        });
      };
      globalRoot.addEventListener("keydown", (event) => {
        if (!studioState.modalOpen || !event) return;
        if (event.key === "Escape") {
          if (isBrandImeComposing(event)) return;
          event.preventDefault();
          if (typeof event.stopPropagation === "function") event.stopPropagation();
          if (typeof event.stopImmediatePropagation === "function") event.stopImmediatePropagation();
          closeStudio();
          return;
        }
        if (event.key === "Tab" && studioState.overlayEl) {
          if (isBrandImeComposing(event)) return;
          const focusables = getStudioFocusables(studioState.overlayEl);
          if (!focusables.length) return;
          const first = focusables[0];
          const last = focusables[focusables.length - 1];
          const cur = globalRoot.document ? globalRoot.document.activeElement : null;
          if (event.shiftKey) {
            if (!cur || cur === first || !studioState.overlayEl.contains(cur)) {
              event.preventDefault();
              try { last.focus({ preventScroll: true }); } catch (_) { last.focus(); }
            }
          } else if (!cur || cur === last || !studioState.overlayEl.contains(cur)) {
            event.preventDefault();
            try { first.focus({ preventScroll: true }); } catch (_) { first.focus(); }
          }
        }
      });
    }
  }

  if (globalRoot && globalRoot.document) {
    boot();
  }

  return {
    CACHE_STORAGE_KEY,
    MAX_CACHE_IMAGE_BYTES,
    MAX_FILE_BYTES,
    EXPORT_EDGE,
    STAGE_SIZE,
    clampPan,
    computeCropDrawRect,
    validatePickedFile,
    sanitizeBrandImageSrc,
    extractVersionFromMeta,
    isSameCachedVersion,
    readBrandIconCache,
    writeBrandIconCache,
    clearBrandIconCache,
    decodeImageOffscreen,
    buildSearchEntry,
    registerSearchEntry,
    fetchMeta,
    saveBrandIcon,
    deleteBrandIcon,
    hydrate,
    openStudio,
    closeStudio,
    applyMetaToTargets,
    getState: () => ({
      meta: Object.assign({}, studioState.meta),
      modalOpen: studioState.modalOpen,
      zoom: studioState.zoom,
      panX: studioState.panX,
      panY: studioState.panY,
      pickedIsGif: studioState.pickedIsGif,
      preserveGif: studioState.preserveGif,
    }),
  };
});

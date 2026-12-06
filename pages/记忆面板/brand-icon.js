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
  const MAX_FILE_BYTES = 2 * 1024 * 1024;
  const EXPORT_EDGE = 256;
  const STAGE_SIZE = 240;
  const ALLOWED_MIMES = new Set(["image/png", "image/jpeg", "image/webp", "image/gif"]);
  const ALLOWED_EXT_RE = /\.(?:png|jpe?g|webp|gif)$/i;
  const SAFE_DATA_URL_RE = /^data:image\/(?:png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=\s]+$/i;
  const SAFE_PLUG_URL_RE = /^\/api\/plug\/[A-Za-z0-9_.-]+\/page\/brand-icon(?:\?[A-Za-z0-9_=&%.-]*)?$/;

  function sanitizeBrandImageSrc(src) {
    const clean = compactText(src);
    if (!clean) return "";
    if (SAFE_DATA_URL_RE.test(clean) || SAFE_PLUG_URL_RE.test(clean)) return clean;
    return "";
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
  };

  function getBridge() {
    if (!globalRoot) return null;
    if (globalRoot.AstrBotPluginPage) return globalRoot.AstrBotPluginPage;
    try {
      if (globalRoot.parent && globalRoot.parent !== globalRoot && globalRoot.parent.AstrBotPluginPage) {
        return globalRoot.parent.AstrBotPluginPage;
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
    return {
      custom: Boolean(data && data.custom),
      updated_at: compactText(data && data.updated_at),
      mime: compactText(data && data.mime),
      size: Number(data && data.size) || 0,
      url: compactText(data && data.url),
      data_url: compactText(data && data.data_url),
    };
  }

  async function saveBrandIcon(dataUrl) {
    const token = await ensureCsrfToken(false);
    const payload = { data_url: dataUrl };
    if (token) payload.csrf_token = token;
    const headers = token ? { "X-CSRF-Token": token } : {};
    const data = await apiCall("POST", "brand-icon", payload, headers);
    return {
      custom: Boolean(data && data.custom !== false),
      updated_at: compactText(data && data.updated_at),
      mime: compactText(data && data.mime),
      size: Number(data && data.size) || 0,
      url: compactText(data && data.url),
      data_url: dataUrl,
    };
  }

  async function deleteBrandIcon() {
    const token = await ensureCsrfToken(false);
    const payload = token ? { csrf_token: token } : {};
    const headers = token ? { "X-CSRF-Token": token } : {};
    await apiCall("DELETE", "brand-icon", payload, headers);
    return { custom: false, updated_at: "", mime: "", size: 0, url: "", data_url: "" };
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
      const storage = globalRoot ? globalRoot.localStorage : null;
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

  function applyMetaToTargets(meta, doc) {
    const d = doc || (globalRoot && globalRoot.document);
    const targets = findEmblemTargets(d);
    const src = meta && meta.custom ? sanitizeBrandImageSrc(meta.data_url || meta.url) : "";

    targets.forEach((el) => {
      bindEmblemTrigger(el);
      let frame = el.querySelector(".mc-brand-frame");
      if (!src) {
        el.classList.remove("has-custom-icon");
        if (frame && frame.parentNode) frame.parentNode.removeChild(frame);
        return;
      }
      el.classList.add("has-custom-icon");
      if (!frame) {
        frame = d.createElement("span");
        frame.className = "mc-brand-frame";
        el.insertBefore(frame, el.firstChild);
      }
      let img = frame.querySelector("img.mc-brand-img");
      if (!img) {
        img = d.createElement("img");
        img.className = "mc-brand-img";
        img.alt = "";
        img.decoding = "async";
        img.addEventListener("error", async () => {
          if (img.dataset.mcBiFallbackTried === "1") return;
          img.dataset.mcBiFallbackTried = "1";
          try {
            const full = await fetchMeta({ includeData: true });
            if (full.custom && full.data_url) {
              studioState.meta = full;
              img.src = full.data_url;
              return;
            }
          } catch (_) {}
          el.classList.remove("has-custom-icon");
        });
        frame.appendChild(img);
      }
      if (img.getAttribute("src") !== src) {
        img.dataset.mcBiFallbackTried = "0";
        img.setAttribute("src", src);
      }
    });
  }

  async function hydrate() {
    const targets = findEmblemTargets();
    targets.forEach(bindEmblemTrigger);
    try {
      // 嵌入式 Dashboard 桥接环境下直接带 include_data=1，避免裸 <img> 触发 401 控制台噪音并让 Studio 双预览立即可用
      const meta = await fetchMeta({ includeData: Boolean(getBridge()) || !canUseHttp() });
      studioState.meta = meta;
      applyMetaToTargets(meta);
      return meta;
    } catch (_) {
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
          studioState.meta = saved;
          applyMetaToTargets(saved);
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
        if (event && event.key === SYNC_STORAGE_KEY) {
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
      globalRoot.addEventListener("keydown", (event) => {
        if (studioState.modalOpen && event && event.key === "Escape") {
          if (isBrandImeComposing(event)) return;
          event.preventDefault();
          if (typeof event.stopPropagation === "function") event.stopPropagation();
          if (typeof event.stopImmediatePropagation === "function") event.stopImmediatePropagation();
          closeStudio();
        }
      });
    }
  }

  if (globalRoot && globalRoot.document) {
    boot();
  }

  return {
    MAX_FILE_BYTES,
    EXPORT_EDGE,
    STAGE_SIZE,
    clampPan,
    computeCropDrawRect,
    validatePickedFile,
    sanitizeBrandImageSrc,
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

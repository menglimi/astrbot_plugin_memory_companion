/* ============================================================
   记忆面板 · CompanionTour 轻量级 30 秒界面导览（零依赖）
   - 仅使用面板既有 CSS 设计令牌（var(--...)），零硬编码色值
   - SVG 遮罩高亮目标元素 + 自动避障气泡定位
   - 尊重 prefers-reduced-motion，支持 Esc / ArrowRight / ArrowLeft
   ============================================================ */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.CompanionTour = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : typeof window !== "undefined" ? window : this, function (globalRoot) {
  "use strict";

  const STORAGE_KEY = "memory_companion_tour_seen_v1";
  const PAD = 8;
  const IME_POST_COMPOSITION_GRACE_MS = 80;
  const DEFAULT_STEPS = [
    {
      selector: "#mcReadinessBar",
      title: "1 / 5 · 3 步就绪自检",
      body: "先看一眼顶部三项灯号：总结模型、向量检索与陪伴联动。任意一项未就绪，点对应卡片即可直达设置。",
    },
    {
      selector: "#globalSearch",
      title: "2 / 5 · 全局模糊搜索（Ctrl + K）",
      body: "支持中文、拼音、首字母与容错搜索。搜「向量精度」「权限拓扑」「自动备份」或「人物分量」都能一步直达。",
    },
    {
      selector: "#railNav",
      title: "3 / 5 · 左侧工作区导航",
      body: "从总览、记忆检视、记忆显微镜到维护迁移与性能调优，所有管理功能按日常使用频率分区排布。",
    },
    {
      selector: "#topbarPeopleLink",
      title: "4 / 5 · 她记得的人（人物面板）",
      body: "随时切回人物视角，按人查看亲疏分量、称呼关系与她记住的重要细节。",
    },
    {
      selector: "#themeToggle",
      title: "5 / 5 · 深浅主题与国风色板",
      body: "点击可切换深浅主题；进入「模块配置 → 外观」还能切换 14 套中国传统色板。",
    },
  ];

  let active = false;
  let steps = [];
  let index = 0;
  let overlay = null;
  let maskRect = null;
  let ringEl = null;
  let popover = null;
  let onKeyDown = null;
  let onCompositionStart = null;
  let onCompositionEnd = null;
  let imeComposing = false;
  let lastCompositionEndAt = 0;
  let onViewportChange = null;
  let onFinishCallback = null;
  let seenMemoryState = null;
  let persistSeenHandler = null;

  function nowMs() {
    if (globalRoot && globalRoot.performance && typeof globalRoot.performance.now === "function") {
      return globalRoot.performance.now();
    }
    return Date.now();
  }

  function isImeComposingEvent(ev) {
    if (!ev) return false;
    if (imeComposing || ev.isComposing || ev.keyCode === 229 || ev.which === 229 || ev.key === "Process") {
      return true;
    }
    if (
      lastCompositionEndAt > 0 &&
      (ev.key === "Enter" || ev.key === "Escape") &&
      nowMs() - lastCompositionEndAt <= IME_POST_COMPOSITION_GRACE_MS
    ) {
      return true;
    }
    return false;
  }

  function doc() {
    return globalRoot && globalRoot.document ? globalRoot.document : null;
  }

  function safeStorageGet(key) {
    try {
      const store = globalRoot && globalRoot.localStorage;
      if (store && typeof store.getItem === "function") {
        return store.getItem(key);
      }
    } catch (_) {
      return null;
    }
    return null;
  }

  function safeStorageSet(key, value) {
    try {
      const store = globalRoot && globalRoot.localStorage;
      if (!store) return;
      if (value === null || value === undefined || value === "") {
        if (typeof store.removeItem === "function") store.removeItem(key);
      } else if (typeof store.setItem === "function") {
        store.setItem(key, String(value));
      }
    } catch (_) {
      /* 沙箱 iframe 或禁用存储时静默降级 */
    }
  }

  function configure(options) {
    if (!options || typeof options !== "object") return;
    if (typeof options.initialSeen === "boolean") {
      seenMemoryState = options.initialSeen;
    }
    if (typeof options.persistSeen === "function") {
      persistSeenHandler = options.persistSeen;
    } else if (options.persistSeen === null) {
      persistSeenHandler = null;
    }
  }

  function hasSeen() {
    if (typeof seenMemoryState === "boolean") return seenMemoryState;
    return safeStorageGet(STORAGE_KEY) === "1";
  }

  function setSeenState(seen, options) {
    const opts = options && typeof options === "object" ? options : {};
    seenMemoryState = Boolean(seen);
    if (!opts.skipStorage) {
      safeStorageSet(STORAGE_KEY, seenMemoryState ? "1" : "0");
    }
    if (!opts.skipPersist && typeof persistSeenHandler === "function") {
      try {
        const res = persistSeenHandler(seenMemoryState);
        if (res && typeof res.catch === "function") {
          res.catch(() => {});
        }
      } catch (_) {
        /* 忽略服务端持久化异常 */
      }
    }
    return seenMemoryState;
  }

  function markSeen(options) {
    return setSeenState(true, options);
  }

  function prefersReducedMotion() {
    try {
      return Boolean(
        globalRoot &&
          typeof globalRoot.matchMedia === "function" &&
          globalRoot.matchMedia("(prefers-reduced-motion: reduce)").matches
      );
    } catch (_) {
      return false;
    }
  }

  function resolveSteps(inputSteps) {
    const raw = Array.isArray(inputSteps) && inputSteps.length ? inputSteps : DEFAULT_STEPS;
    const d = doc();
    const resolved = [];
    for (let i = 0; i < raw.length; i += 1) {
      const s = raw[i];
      if (!s || !s.title) continue;
      if (!d || !s.selector) {
        resolved.push(s);
        continue;
      }
      const el = d.querySelector(s.selector);
      if (el && !el.hidden) resolved.push(s);
    }
    return resolved.length ? resolved : raw.slice(0, 1);
  }

  function ensureOverlay() {
    const d = doc();
    if (!d || !d.body) return null;
    if (overlay && overlay.parentNode) return overlay;

    overlay = d.createElement("div");
    overlay.className = "mc-tour-layer";
    overlay.setAttribute("role", "dialog");
    overlay.setAttribute("aria-modal", "true");
    overlay.setAttribute("aria-label", "记忆面板界面导览");
    overlay.innerHTML =
      '<svg class="mc-tour-svg" aria-hidden="true">' +
        '<defs><mask id="mcTourMask">' +
          '<rect x="0" y="0" width="100%" height="100%" fill="white"></rect>' +
          '<rect id="mcTourHole" x="0" y="0" width="0" height="0" rx="12" ry="12" fill="black"></rect>' +
        "</mask></defs>" +
        '<rect class="mc-tour-backdrop" x="0" y="0" width="100%" height="100%" mask="url(#mcTourMask)"></rect>' +
      "</svg>" +
      '<div class="mc-tour-ring" id="mcTourRing" aria-hidden="true"></div>' +
      '<div class="mc-tour-popover" id="mcTourPopover">' +
        '<div class="mc-tour-head">' +
          '<span class="mc-tour-step" id="mcTourStep"></span>' +
          '<button class="mc-tour-close" id="mcTourClose" type="button" aria-label="跳过导览">跳过</button>' +
        "</div>" +
        '<h3 class="mc-tour-title" id="mcTourTitle"></h3>' +
        '<p class="mc-tour-body" id="mcTourBody"></p>' +
        '<div class="mc-tour-foot">' +
          '<button class="btn is-sm is-ghost" id="mcTourPrev" type="button">上一步</button>' +
          '<button class="btn is-sm is-primary" id="mcTourNext" type="button">下一步</button>' +
        "</div>" +
      "</div>";

    d.body.appendChild(overlay);
    maskRect = overlay.querySelector("#mcTourHole");
    ringEl = overlay.querySelector("#mcTourRing");
    popover = overlay.querySelector("#mcTourPopover");

    overlay.querySelector("#mcTourClose").addEventListener("click", () => stop(true));
    overlay.querySelector("#mcTourPrev").addEventListener("click", () => prev());
    overlay.querySelector("#mcTourNext").addEventListener("click", () => next());
    overlay.addEventListener("click", (ev) => {
      if (ev.target === overlay || (ev.target && ev.target.classList && ev.target.classList.contains("mc-tour-backdrop"))) {
        stop(true);
      }
    });
    return overlay;
  }

  function renderStep() {
    const d = doc();
    if (!active || !overlay || !d) return;
    const step = steps[index];
    if (!step) {
      stop(true);
      return;
    }

    const stepBadge = overlay.querySelector("#mcTourStep");
    const titleEl = overlay.querySelector("#mcTourTitle");
    const bodyEl = overlay.querySelector("#mcTourBody");
    const prevBtn = overlay.querySelector("#mcTourPrev");
    const nextBtn = overlay.querySelector("#mcTourNext");

    if (stepBadge) stepBadge.textContent = "导览 " + (index + 1) + " / " + steps.length;
    if (titleEl) titleEl.textContent = step.title || "";
    if (bodyEl) bodyEl.textContent = step.body || "";
    if (prevBtn) prevBtn.disabled = index <= 0;
    if (nextBtn) nextBtn.textContent = index >= steps.length - 1 ? "完成导览" : "下一步";

    const target = step.selector ? d.querySelector(step.selector) : null;
    const vw = globalRoot.innerWidth || 1280;
    const vh = globalRoot.innerHeight || 720;

    if (target && typeof target.getBoundingClientRect === "function") {
      if (typeof target.scrollIntoView === "function") {
        target.scrollIntoView({ behavior: prefersReducedMotion() ? "auto" : "smooth", block: "nearest", inline: "nearest" });
      }
      const r = target.getBoundingClientRect();
      const x = Math.max(4, Math.round(r.left - PAD));
      const y = Math.max(4, Math.round(r.top - PAD));
      const w = Math.max(24, Math.round(r.width + PAD * 2));
      const h = Math.max(24, Math.round(r.height + PAD * 2));

      if (maskRect) {
        maskRect.setAttribute("x", String(x));
        maskRect.setAttribute("y", String(y));
        maskRect.setAttribute("width", String(w));
        maskRect.setAttribute("height", String(h));
      }
      if (ringEl) {
        ringEl.style.display = "block";
        ringEl.style.left = x + "px";
        ringEl.style.top = y + "px";
        ringEl.style.width = w + "px";
        ringEl.style.height = h + "px";
      }
      if (popover) {
        const popW = Math.min(340, vw - 24);
        const popH = popover.offsetHeight || 190;
        let left = Math.min(Math.max(12, x), vw - popW - 12);
        let top = y + h + 14;
        if (top + popH > vh - 12) top = Math.max(12, y - popH - 14);
        popover.style.left = left + "px";
        popover.style.top = top + "px";
      }
    } else {
      if (maskRect) {
        maskRect.setAttribute("width", "0");
        maskRect.setAttribute("height", "0");
      }
      if (ringEl) ringEl.style.display = "none";
      if (popover) {
        popover.style.left = Math.max(12, Math.round((vw - 340) / 2)) + "px";
        popover.style.top = Math.max(24, Math.round((vh - 200) / 2)) + "px";
      }
    }
  }

  function start(customSteps, options) {
    const opts = options && typeof options === "object" ? options : {};
    steps = resolveSteps(customSteps);
    if (!steps.length) return false;
    const node = ensureOverlay();
    if (!node) return false;

    const d = doc();
    let lastFocused = null;
    const getTourFocusables = () => {
      if (!popover || typeof popover.querySelectorAll !== "function") return [];
      return Array.from(popover.querySelectorAll('button:not([disabled]), [tabindex]:not([tabindex="-1"])')).filter(
        (el) => el && !el.hidden
      );
    };
    if (d) lastFocused = d.activeElement || null;
    if (overlay) overlay._tourLastFocused = lastFocused;
    active = true;
    index = 0;
    onFinishCallback = typeof opts.onFinish === "function" ? opts.onFinish : null;
    node.classList.add("is-open");

    imeComposing = false;
    lastCompositionEndAt = 0;
    if (!onCompositionStart && d) {
      onCompositionStart = () => {
        imeComposing = true;
      };
      d.addEventListener("compositionstart", onCompositionStart, true);
    }
    if (!onCompositionEnd && d) {
      onCompositionEnd = () => {
        imeComposing = false;
        lastCompositionEndAt = nowMs();
      };
      d.addEventListener("compositionend", onCompositionEnd, true);
    }
    if (!onKeyDown && d) {
      onKeyDown = (ev) => {
        if (!active) return;
        if (isImeComposingEvent(ev)) return;
        if (ev.key === "Tab") {
          const focusables = getTourFocusables();
          if (!focusables.length) return;
          const first = focusables[0];
          const last = focusables[focusables.length - 1];
          const cur = d.activeElement || null;
          if (ev.shiftKey) {
            if (!cur || cur === first || !popover.contains(cur)) {
              ev.preventDefault();
              try { last.focus({ preventScroll: true }); } catch (_) { last.focus(); }
            }
          } else if (!cur || cur === last || !popover.contains(cur)) {
            ev.preventDefault();
            try { first.focus({ preventScroll: true }); } catch (_) { first.focus(); }
          }
          return;
        }
        if (ev.key === "Escape") {
          ev.preventDefault();
          stop(true);
        } else if (ev.key === "ArrowRight" || ev.key === "Enter") {
          ev.preventDefault();
          next();
        } else if (ev.key === "ArrowLeft") {
          ev.preventDefault();
          prev();
        }
      };
      d.addEventListener("keydown", onKeyDown, true);
    }
    if (!onViewportChange && globalRoot && typeof globalRoot.addEventListener === "function") {
      onViewportChange = () => renderStep();
      globalRoot.addEventListener("resize", onViewportChange);
    }
    renderStep();
    const initialBtn = popover && (popover.querySelector("#mcTourNext") || popover.querySelector("#mcTourClose"));
    if (initialBtn && typeof initialBtn.focus === "function") {
      try { initialBtn.focus({ preventScroll: true }); } catch (_) { try { initialBtn.focus(); } catch (__) {} }
    }
    return true;
  }

  function next() {
    if (!active) return;
    if (index >= steps.length - 1) {
      stop(true);
      return;
    }
    index += 1;
    renderStep();
  }

  function prev() {
    if (!active || index <= 0) return;
    index -= 1;
    renderStep();
  }

  function stop(completed) {
    if (!active && !overlay) return;
    active = false;
    if (completed) markSeen();
    const d = doc();
    if (onKeyDown && d) {
      d.removeEventListener("keydown", onKeyDown, true);
      onKeyDown = null;
    }
    if (onCompositionStart && d) {
      d.removeEventListener("compositionstart", onCompositionStart, true);
      onCompositionStart = null;
    }
    if (onCompositionEnd && d) {
      d.removeEventListener("compositionend", onCompositionEnd, true);
      onCompositionEnd = null;
    }
    imeComposing = false;
    lastCompositionEndAt = 0;
    if (onViewportChange && globalRoot && typeof globalRoot.removeEventListener === "function") {
      globalRoot.removeEventListener("resize", onViewportChange);
      onViewportChange = null;
    }
    const prevFocused = overlay && overlay._tourLastFocused ? overlay._tourLastFocused : null;
    if (overlay && overlay.parentNode) {
      overlay.parentNode.removeChild(overlay);
    }
    overlay = null;
    maskRect = null;
    ringEl = null;
    popover = null;
    if (prevFocused && typeof prevFocused.focus === "function" && (!d || !d.contains || d.contains(prevFocused))) {
      try { prevFocused.focus({ preventScroll: true }); } catch (_) { try { prevFocused.focus(); } catch (__) {} }
    }
    const cb = onFinishCallback;
    onFinishCallback = null;
    if (cb) cb(Boolean(completed));
  }

  return {
    DEFAULT_STEPS,
    STORAGE_KEY,
    IME_POST_COMPOSITION_GRACE_MS,
    isImeComposingEvent,
    configure,
    start,
    stop,
    next,
    prev,
    hasSeen,
    markSeen,
    setSeenState,
    isActive: () => active,
  };
});

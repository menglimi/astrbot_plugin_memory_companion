/* ============================================================
   Pre-Paint Brand Icon & Theme/Palette Bootstrap (Frame-1 Zero-FOUC)
   MIT License — Shared synchronous bootstrap for:
   - pages/记忆面板/people.html
   - pages/记忆面板/legacy.html
   Must execute synchronously in <head> before first paint and remain
   100% safe in sandboxed iframes where Web Storage throws SecurityError.
   ============================================================ */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.MemoryBrandIconBoot = api;
    root.MemoryThemeBoot = api.themeBoot;
  }
})(typeof globalThis !== "undefined" ? globalThis : typeof window !== "undefined" ? window : this, function (globalRoot) {
  "use strict";

  const CACHE_STORAGE_KEY = "mc_brand_icon_cache_v1";
  const CACHE_VERSION = 1;
  const MAX_CACHE_IMAGE_BYTES = 128 * 1024;
  const MAX_CACHE_DATA_URL_CHARS = 180000;
  const MAX_CACHE_JSON_CHARS = 200000;
  const SAFE_DATA_URL_RE = /^data:image\/(?:png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=]+$/i;
  const SAFE_PLUG_URL_RE = /^\/api\/plug\/[A-Za-z0-9_.-]+\/page\/brand-icon(?:\?[A-Za-z0-9_=&%.-]*)?$/;
  const TARGET_SELECTOR = ".rail-brand .brand-mark, header.top .brand .heart";

  const THEME_STORAGE_KEY = "memory_companion_theme";
  const PALETTE_STORAGE_KEY = "memory_companion_palette";
  const DENSITY_STORAGE_KEY = "memory_companion_density";
  const DEFAULT_THEME_BG = { dark: "#0b0d12", light: "#f6f7fa" };
  const PALETTE_BG = {
    huangbaiyou: { dark: "#0e0d09", light: "#f6f6f3" },
    tianpiao: { dark: "#090e0c", light: "#f3f6f5" },
    haitianxia: { dark: "#0e0a09", light: "#f6f4f3" },
    yingying: { dark: "#0e090b", light: "#f6f3f5" },
    oubi: { dark: "#0c0e09", light: "#f5f6f3" },
    qingming: { dark: "#090c0e", light: "#f3f5f6" },
    zipu: { dark: "#0e090d", light: "#f6f3f6" },
    shanlan: { dark: "#0a0e09", light: "#f4f6f3" },
    qielan: { dark: "#090b0e", light: "#f3f5f6" },
    tuihong: { dark: "#0e090c", light: "#f6f3f5" },
    congqing: { dark: "#0c0e09", light: "#f5f6f3" },
    yuebai: { dark: "#090c0e", light: "#f3f5f6" },
    mocan: { dark: "#0e0c09", light: "#f6f5f3" },
    gupiao: { dark: "#0e0d09", light: "#f6f6f3" },
  };
  const PALETTE_KEYS = new Set(Object.keys(PALETTE_BG));

  function compactText(value) {
    return String(value == null ? "" : value).trim();
  }

  function sanitizeBrandImageSrc(src) {
    const clean = compactText(src);
    if (!clean) return "";
    if (/^data:/i.test(clean)) {
      const normalized = clean.replace(/\s+/g, "");
      return SAFE_DATA_URL_RE.test(normalized) ? normalized : "";
    }
    return SAFE_PLUG_URL_RE.test(clean) ? clean : "";
  }

  function extractVersionFromUrl(url) {
    const clean = compactText(url);
    if (!clean) return "";
    const match = /[?&]v=([A-Za-z0-9_.-]+)/.exec(clean);
    return match ? match[1] : "";
  }

  function getSafeStorage(win) {
    const target = win || globalRoot;
    if (!target) return null;
    try {
      const storage = target.localStorage;
      if (storage && (typeof storage.getItem === "function" || typeof storage.setItem === "function")) {
        return storage;
      }
    } catch (_) {}
    return null;
  }

  function clearCache(win) {
    const storage = getSafeStorage(win);
    if (!storage || typeof storage.removeItem !== "function") return;
    try {
      storage.removeItem(CACHE_STORAGE_KEY);
    } catch (_) {}
  }

  function parseCacheRecord(raw) {
    if (typeof raw !== "string" || !raw || raw.length > MAX_CACHE_JSON_CHARS) {
      return null;
    }
    let parsed;
    try {
      parsed = JSON.parse(raw);
    } catch (_) {
      return null;
    }
    if (!parsed || typeof parsed !== "object" || parsed.v !== CACHE_VERSION) {
      return null;
    }
    const state = parsed.state === "custom" ? "custom" : parsed.state === "default" ? "default" : "";
    if (!state) return null;

    if (state === "default") {
      return {
        v: CACHE_VERSION,
        state: "default",
        dataUrl: "",
        imageUrl: "",
        etag: "",
        updatedAt: "",
        mime: "",
        size: 0,
        savedAt: Number(parsed.savedAt) || 0,
      };
    }

    const rawDataUrl = typeof parsed.dataUrl === "string" && parsed.dataUrl.length <= MAX_CACHE_DATA_URL_CHARS
      ? sanitizeBrandImageSrc(parsed.dataUrl)
      : "";
    const dataUrl = /^data:/i.test(rawDataUrl) ? rawDataUrl : "";
    const rawImageUrl = sanitizeBrandImageSrc(parsed.imageUrl);
    const imageUrl = rawImageUrl && !/^data:/i.test(rawImageUrl) ? rawImageUrl : "";
    const resolvedSrc = dataUrl || imageUrl;
    if (!resolvedSrc) return null;

    const etag = compactText(parsed.etag).replace(/^"+|"+$/g, "") || extractVersionFromUrl(imageUrl);
    return {
      v: CACHE_VERSION,
      state: "custom",
      dataUrl,
      imageUrl,
      src: resolvedSrc,
      etag,
      updatedAt: compactText(parsed.updatedAt),
      mime: compactText(parsed.mime),
      size: Math.max(0, Number(parsed.size) || 0),
      savedAt: Number(parsed.savedAt) || 0,
    };
  }

  function readCache(win) {
    const storage = getSafeStorage(win);
    if (!storage || typeof storage.getItem !== "function") return null;
    let raw = null;
    try {
      raw = storage.getItem(CACHE_STORAGE_KEY);
    } catch (_) {
      return null;
    }
    if (raw == null || raw === "") return null;
    const record = parseCacheRecord(raw);
    if (!record) {
      clearCache(win);
      return null;
    }
    return record;
  }

  function writeCache(entry, win) {
    const storage = getSafeStorage(win);
    if (!storage || typeof storage.setItem !== "function") return null;
    if (!entry || typeof entry !== "object") {
      clearCache(win);
      return null;
    }
    const isCustom = entry.state === "custom" || entry.custom === true;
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

    const rawData = sanitizeBrandImageSrc(entry.dataUrl || entry.data_url || "");
    const safeDataUrl = /^data:/i.test(rawData) && rawData.length <= MAX_CACHE_DATA_URL_CHARS ? rawData : "";
    const rawUrl = sanitizeBrandImageSrc(entry.imageUrl || entry.url || "");
    const safeImageUrl = rawUrl && !/^data:/i.test(rawUrl) ? rawUrl : "";
    if (!safeDataUrl && !safeImageUrl) {
      clearCache(win);
      return null;
    }

    const etag = compactText(entry.etag).replace(/^"+|"+$/g, "") || extractVersionFromUrl(safeImageUrl);
    const basePayload = {
      v: CACHE_VERSION,
      state: "custom",
      dataUrl: safeDataUrl,
      imageUrl: safeImageUrl,
      etag,
      updatedAt: compactText(entry.updatedAt || entry.updated_at),
      mime: compactText(entry.mime),
      size: Math.max(0, Number(entry.size) || 0),
      savedAt: Date.now(),
    };

    const serialized = JSON.stringify(basePayload);
    if (serialized.length <= MAX_CACHE_JSON_CHARS) {
      try {
        storage.setItem(CACHE_STORAGE_KEY, serialized);
        return Object.assign({ src: safeDataUrl || safeImageUrl }, basePayload);
      } catch (_) {}
    }

    // QuotaExceededError or size cap fallback: persist lightweight metadata + URL without inline dataUrl
    if (safeImageUrl) {
      const lightPayload = Object.assign({}, basePayload, { dataUrl: "" });
      try {
        storage.setItem(CACHE_STORAGE_KEY, JSON.stringify(lightPayload));
        return Object.assign({ src: safeImageUrl }, lightPayload);
      } catch (_) {}
    }
    return null;
  }

  function bootstrapDocument(doc, win) {
    const w = win || globalRoot;
    const d = doc || (w && w.document);
    if (!d || !d.documentElement) return { state: "loading" };

    const rootEl = d.documentElement;
    const cached = readCache(w);
    let bootState;

    if (cached && cached.state === "custom" && cached.src) {
      bootState = Object.assign({}, cached);
      rootEl.dataset.mcBrandIcon = "custom";
      if (rootEl.style && typeof rootEl.style.setProperty === "function") {
        rootEl.style.setProperty("--mc-brand-icon-boot-img", 'url("' + cached.src + '")');
      }
    } else if (cached && cached.state === "default") {
      bootState = Object.assign({}, cached);
      rootEl.dataset.mcBrandIcon = "default";
      if (rootEl.style && typeof rootEl.style.removeProperty === "function") {
        rootEl.style.removeProperty("--mc-brand-icon-boot-img");
      }
    } else {
      bootState = { state: "loading", src: "", dataUrl: "", imageUrl: "", etag: "", updatedAt: "", size: 0 };
      rootEl.dataset.mcBrandIcon = "loading";
      if (rootEl.style && typeof rootEl.style.removeProperty === "function") {
        rootEl.style.removeProperty("--mc-brand-icon-boot-img");
      }
    }

    if (w) {
      w.__MC_BRAND_ICON_BOOT__ = bootState;
    }
    return bootState;
  }

  function hydrateBootTargets(doc, win) {
    const w = win || globalRoot;
    const d = doc || (w && w.document);
    if (!d || !d.documentElement || typeof d.querySelectorAll !== "function") return false;
    const boot = w && w.__MC_BRAND_ICON_BOOT__;
    if (!boot || boot.state !== "custom" || !boot.src) return false;

    const safeSrc = sanitizeBrandImageSrc(boot.src);
    if (!safeSrc) return false;

    const rootEl = d.documentElement;
    const targets = d.querySelectorAll(TARGET_SELECTOR);
    if (!targets || !targets.length) return false;

    targets.forEach((el) => {
      if (!el) return;
      el.classList.add("has-custom-icon");
      let frame = el.querySelector(".mc-brand-frame");
      const createdFrame = !frame;
      if (!frame) {
        frame = d.createElement("span");
        frame.className = "mc-brand-frame is-ready is-instant";
      } else {
        frame.classList.add("is-ready");
      }
      let img = frame.querySelector("img.mc-brand-img");
      const createdImg = !img;
      if (!img) {
        img = d.createElement("img");
        img.className = "mc-brand-img";
        img.alt = "";
        img.decoding = "sync";
      }
      if (boot.etag) img.dataset.mcBiVersion = boot.etag;
      img.dataset.mcBiBoot = "1";
      img.dataset.mcBiBroken = "0";
      img.onerror = function () {
        img.dataset.mcBiBroken = "1";
        if (frame && frame.parentNode) frame.parentNode.removeChild(frame);
        el.classList.remove("has-custom-icon");
        if (rootEl.style && typeof rootEl.style.removeProperty === "function") {
          rootEl.style.removeProperty("--mc-brand-icon-boot-img");
        }
        clearCache(w);
        if (rootEl.dataset) {
          rootEl.dataset.mcBrandIcon = rootEl.dataset.mcBrandIconHydrated === "1" ? "default" : "loading";
        }
      };
      if (img.getAttribute("src") !== safeSrc) {
        img.setAttribute("src", safeSrc);
      }
      if (createdImg) {
        frame.appendChild(img);
      }
      if (createdFrame) {
        el.insertBefore(frame, el.firstChild);
      }
    });
    return true;
  }

  function normalizeTheme(value) {
    const clean = compactText(value).toLowerCase();
    return clean === "light" || clean === "dark" ? clean : "";
  }

  function normalizePalette(value) {
    const clean = compactText(value).toLowerCase();
    return PALETTE_KEYS.has(clean) ? clean : "";
  }

  function normalizeDensity(value) {
    const clean = compactText(value).toLowerCase();
    return clean === "compact" || clean === "comfortable" ? clean : "";
  }

  function resolveThemeMetaBg(theme, palette) {
    const t = theme === "light" ? "light" : "dark";
    const p = normalizePalette(palette);
    if (p && PALETTE_BG[p]) return PALETTE_BG[p][t];
    return DEFAULT_THEME_BG[t];
  }

  function readTheme(win) {
    const storage = getSafeStorage(win);
    if (!storage || typeof storage.getItem !== "function") return "";
    try {
      return normalizeTheme(storage.getItem(THEME_STORAGE_KEY));
    } catch (_) {
      return "";
    }
  }

  function writeTheme(theme, win) {
    const clean = normalizeTheme(theme);
    const storage = getSafeStorage(win);
    if (!storage || typeof storage.setItem !== "function" || !clean) return false;
    try {
      storage.setItem(THEME_STORAGE_KEY, clean);
      return true;
    } catch (_) {
      return false;
    }
  }

  function readPalette(win) {
    const storage = getSafeStorage(win);
    if (!storage || typeof storage.getItem !== "function") return "";
    try {
      return normalizePalette(storage.getItem(PALETTE_STORAGE_KEY));
    } catch (_) {
      return "";
    }
  }

  function writePalette(palette, win) {
    const clean = normalizePalette(palette);
    const storage = getSafeStorage(win);
    if (!storage) return false;
    try {
      if (clean && typeof storage.setItem === "function") {
        storage.setItem(PALETTE_STORAGE_KEY, clean);
        return true;
      }
      if (!clean && typeof storage.removeItem === "function") {
        storage.removeItem(PALETTE_STORAGE_KEY);
        return true;
      }
    } catch (_) {}
    return false;
  }

  function readDensity(win) {
    const storage = getSafeStorage(win);
    if (!storage || typeof storage.getItem !== "function") return "";
    try {
      return normalizeDensity(storage.getItem(DENSITY_STORAGE_KEY));
    } catch (_) {
      return "";
    }
  }

  function writeDensity(density, win) {
    const clean = normalizeDensity(density);
    const storage = getSafeStorage(win);
    if (!storage || typeof storage.setItem !== "function" || !clean) return false;
    try {
      storage.setItem(DENSITY_STORAGE_KEY, clean);
      return true;
    } catch (_) {
      return false;
    }
  }

  function readSearchParams(win) {
    const w = win || globalRoot;
    let search = "";
    try {
      if (w && w.location && typeof w.location.search === "string") {
        search = w.location.search;
      }
    } catch (_) {}
    if (!search || typeof URLSearchParams !== "function") return null;
    try {
      return new URLSearchParams(search);
    } catch (_) {
      return null;
    }
  }

  function bootstrapTheme(doc, win) {
    const w = win || globalRoot;
    const d = doc || (w && w.document);
    if (!d || !d.documentElement) {
      return { theme: "dark", palette: "", density: "", metaColor: DEFAULT_THEME_BG.dark };
    }
    const rootEl = d.documentElement;
    const params = readSearchParams(w);

    let theme = params ? normalizeTheme(params.get("theme")) : "";
    if (!theme) theme = readTheme(w);
    if (!theme && rootEl.dataset) theme = normalizeTheme(rootEl.dataset.theme);
    if (!theme) {
      try {
        if (w && typeof w.matchMedia === "function" && w.matchMedia("(prefers-color-scheme: light)").matches) {
          theme = "light";
        }
      } catch (_) {}
    }
    if (!theme) theme = "dark";

    let palette = params ? normalizePalette(params.get("palette")) : "";
    if (!palette) palette = readPalette(w);
    if (!palette && rootEl.dataset) palette = normalizePalette(rootEl.dataset.palette);

    let density = readDensity(w);
    if (!density && rootEl.dataset) density = normalizeDensity(rootEl.dataset.density);

    if (rootEl.dataset) {
      rootEl.dataset.theme = theme;
      if (palette) rootEl.dataset.palette = palette;
      else delete rootEl.dataset.palette;
      if (density) rootEl.dataset.density = density;
    }
    if (rootEl.style) {
      rootEl.style.colorScheme = theme;
    }

    const metaColor = resolveThemeMetaBg(theme, palette);
    if (typeof d.querySelector === "function") {
      try {
        const meta = d.querySelector('meta[name="theme-color"]');
        if (meta && typeof meta.setAttribute === "function") {
          meta.setAttribute("content", metaColor);
        }
      } catch (_) {}
    }

    const state = { theme, palette, density, metaColor };
    if (w) {
      w.__MC_THEME_BOOT__ = state;
    }
    return state;
  }

  const themeBoot = {
    THEME_STORAGE_KEY,
    PALETTE_STORAGE_KEY,
    DENSITY_STORAGE_KEY,
    DEFAULT_THEME_BG,
    PALETTE_BG,
    PALETTE_KEYS,
    normalizeTheme,
    normalizePalette,
    normalizeDensity,
    resolveThemeMetaBg,
    readTheme,
    writeTheme,
    readPalette,
    writePalette,
    readDensity,
    writeDensity,
    bootstrapTheme,
  };

  if (globalRoot && globalRoot.document) {
    bootstrapTheme(globalRoot.document, globalRoot);
    bootstrapDocument(globalRoot.document, globalRoot);
    globalRoot.__mcBrandIconBootHydrate = function () {
      return hydrateBootTargets(globalRoot.document, globalRoot);
    };
  }

  return {
    CACHE_STORAGE_KEY,
    CACHE_VERSION,
    MAX_CACHE_IMAGE_BYTES,
    MAX_CACHE_DATA_URL_CHARS,
    MAX_CACHE_JSON_CHARS,
    THEME_STORAGE_KEY,
    PALETTE_STORAGE_KEY,
    DENSITY_STORAGE_KEY,
    DEFAULT_THEME_BG,
    PALETTE_BG,
    PALETTE_KEYS,
    sanitizeBrandImageSrc,
    extractVersionFromUrl,
    parseCacheRecord,
    readCache,
    writeCache,
    clearCache,
    bootstrapDocument,
    hydrateBootTargets,
    readTheme,
    writeTheme,
    readPalette,
    writePalette,
    readDensity,
    writeDensity,
    bootstrapTheme,
    themeBoot,
  };
});

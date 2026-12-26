/* ============================================================
   记忆星图 · Memory Atlas — 2D Canvas Engine & Interactive Controller
   100% Clean-Room Original MIT Implementation (Zero External Dependencies)
   ============================================================ */
(function (root) {
  "use strict";

  const NODE_TYPE_META = {
    bot: { label: "核心角色", token: "bot", priority: 100 },
    person: { label: "记得的人", token: "person", priority: 92 },
    group: { label: "群聊空间", token: "group", priority: 82 },
    topic: { label: "常聊主题", token: "topic", priority: 76 },
    window: { label: "会话窗口", token: "window", priority: 64 },
    memory: { label: "记忆节点", token: "memory", priority: 55 },
    fact: { label: "事实片段", token: "fact", priority: 48 },
    cue: { label: "检索线索", token: "cue", priority: 20 },
  };

  /**
   * Single source of truth for graph node colors across 2D Canvas, 3D WebGL2,
   * and Interactive Legend pills (eliminating legend-vs-canvas color drift).
   */
  function resolveGraphNodeColor(nodeType, tokens, personWeight) {
    const t = tokens || {};
    const nc = t.nodeColors || {};
    const key = String(nodeType || "topic");
    if (key === "person") {
      const base = nc.person || t.gold || [252, 198, 108];
      const w = Number(personWeight || 0);
      if (w >= 65) return mixRgb(base, t.isLight ? [194, 114, 18] : [255, 240, 192], t.isLight ? 0.22 : 0.28);
      return base;
    }
    if (nc[key]) return nc[key];
    return t.accent || [180, 214, 240];
  }

  const SCOPE_LABELS = {
    private: "私聊",
    group: "群聊",
    personal: "角色个人",
    unknown: "其他",
  };

  const EMOTION_LABELS = {
    none: "平静",
    warm: "温暖时刻",
    scar: "敏感心事",
    vulnerable: "脆弱时刻",
    other: "其他情绪",
  };

  const DURABILITY_LABELS = {
    pinned: "刻骨置顶",
    durable: "长效留存",
    normal: "普通记忆",
    short: "短期记忆",
    ephemeral: "瞬时片段",
  };

  const MEMORY_TYPE_ZH = {
    self_action: "自身行动",
    bot_action: "助手行动",
    bot_self_fact: "角色设定",
    bot_self: "角色设定",
    self_experience: "亲身经历",
    conversation_summary: "对话摘要",
    conversation_event: "重要事件",
    important_event: "重要事件",
    timeline_event: "时间节点",
    event: "事件记录",
    stable_memory: "稳定记忆",
    stable_fact: "客观事实",
    user_fact: "用户事实",
    fact: "客观事实",
    assertion: "事实断言",
    stable_state: "当前状态",
    current_state: "当前状态",
    state: "状态记录",
    user_profile: "人物印象",
    profile: "人物印象",
    user_habit: "日常习惯",
    habit: "日常习惯",
    user_preference: "偏好习惯",
    preference: "偏好习惯",
    relationship_claim: "关系印记",
    relationship_phase_summary: "关系阶段",
    relationship: "人际关系",
    promise_memory: "待续事项",
    promise: "约定承诺",
    commitment: "约定承诺",
    open_loop: "待续事项",
    schedule_fragment: "日程约定",
    schedule: "日程约定",
    emotion_event: "情绪时刻",
    emotion: "情绪印记",
    daily_digest: "每日摘要",
    digest: "阶段摘要",
    companion_note: "陪伴手记",
    manual_memory: "手动录入",
    explicit_memory: "显式记忆",
  };

  function translateMemoryType(raw, hostMap) {
    const key = String(raw || "").trim();
    if (!key) return "记忆片段";
    if (hostMap && hostMap[key]) return String(hostMap[key]);
    const low = key.toLowerCase();
    if (MEMORY_TYPE_ZH[low]) return MEMORY_TYPE_ZH[low];
    return /^[a-z0-9_.-]+$/i.test(key) ? "记忆片段" : key;
  }

  const EDGE_DENSITY_ORDER = ["backbone", "focus", "all"];
  const EDGE_DENSITY_LABELS = {
    backbone: "核心连线",
    focus: "仅聚焦连线",
    all: "全部连线",
  };

  const ATLAS_DEFAULTS_FALLBACK_KEY = "memory_companion_atlas_defaults";
  const ATLAS_DEFAULTS_SCHEMA_VERSION = 2;
  const ATLAS_EDGE_STYLE_KEY = "memory_companion_atlas_edge_style";
  const ATLAS_EDGE_BRIGHTNESS_KEY = "memory_companion_atlas_edge_brightness";
  const ATLAS_STAR_COLORWAY_KEY = "memory_companion_atlas_star_colorway";
  const ATLAS_DISPLAY_FACTORY_DEFAULTS = Object.freeze({
    dim_mode: "2d",
    view_mode: "vector",
    projection_mode: "manifold",
    graph_tier: "macro",
    star_colorway: "observatory",
    stage_theme: "dark",
    show_nebula: true,
    show_hulls: false,
    motion_enabled: true,
    edge_style: "ribbon",
    edge_brightness: 1.0,
    label_density: "balanced",
    color_by: "cluster",
    perf_tier: "auto",
  });
  const LABEL_DENSITY_MULTIPLIERS = Object.freeze({
    sparse: 0.6,
    balanced: 1.0,
    dense: 1.45,
  });
  const EDGE_STYLE_TO_DENSITY = Object.freeze({
    ribbon: "backbone",
    crisp: "all",
    focus: "focus",
  });
  const DENSITY_TO_EDGE_STYLE = Object.freeze({
    backbone: "ribbon",
    all: "crisp",
    focus: "focus",
  });
  const ATLAS_ASSET_VERSION = "2.6.16-atlas17";
  const ATLAS_3D_MODULE_FILES = Object.freeze([
    "./atlas-3d.js",
    "./atlas-3d-shaders.js",
    "./atlas-3d-hud.js",
    "./atlas-3d-geometry.js",
    "./atlas-3d-bloom.js",
    "./atlas-hulls-export.js",
  ]);
  let _atlas3dImportPromise = null;

  function buildAtlasModuleUrl(relPath, hostSearch) {
    const search = hostSearch !== undefined ? String(hostSearch || "") : (typeof location !== "undefined" ? (location.search || "") : "");
    const params = new URLSearchParams(search);
    params.set("v", ATLAS_ASSET_VERSION);
    if (typeof location !== "undefined" && location.href) {
      return new URL(relPath + "?" + params.toString(), location.href).href;
    }
    return relPath + "?" + params.toString();
  }

  function injectAtlas3DModulePreloads(hostSearch) {
    if (typeof document === "undefined" || !document.head) return 0;
    let added = 0;
    for (let i = 0; i < ATLAS_3D_MODULE_FILES.length; i += 1) {
      const id = "mcAtlasModPreload_" + i;
      if (document.getElementById(id)) continue;
      const link = document.createElement("link");
      link.id = id;
      link.rel = "modulepreload";
      link.href = buildAtlasModuleUrl(ATLAS_3D_MODULE_FILES[i], hostSearch);
      document.head.appendChild(link);
      added += 1;
    }
    return added;
  }

  function prewarmAtlas3DEngine(hostSearch) {
    if (root.MemoryAtlas3D && typeof root.MemoryAtlas3D.create === "function") {
      return Promise.resolve(root.MemoryAtlas3D);
    }
    injectAtlas3DModulePreloads(hostSearch);
    if (_atlas3dImportPromise) return _atlas3dImportPromise;
    if (typeof location === "undefined" || !location.href) {
      return Promise.resolve(root.MemoryAtlas3D || null);
    }
    const modUrl = buildAtlasModuleUrl("./atlas-3d.js", hostSearch);
    _atlas3dImportPromise = import(modUrl)
      .then((mod) => (mod && (mod.default || mod.MemoryAtlas3D || root.MemoryAtlas3D)) || null)
      .catch((err) => {
        _atlas3dImportPromise = null;
        throw err;
      });
    return _atlas3dImportPromise;
  }
  const STAR_COLORWAY_ORDER = ["observatory", "archival_ivory", "spectrum", "obsidian_gold"];
  const STAR_COLORWAY_META = {
    observatory: { short: "天文星表", full: "天文星表（默认）" },
    archival_ivory: { short: "宣纸图版", full: "宣纸图版" },
    spectrum: { short: "语义星彩", full: "语义星彩" },
    obsidian_gold: { short: "鎏金星河", full: "鎏金星河" },
  };
  const EDGE_STYLE_ORDER = ["ribbon", "crisp", "focus"];
  const EDGE_STYLE_META = {
    ribbon: { short: "主题连线", full: "主题连线（默认）", density: "backbone" },
    crisp: { short: "完整骨架", full: "完整骨架（高对比）", density: "all" },
    focus: { short: "仅聚焦连线", full: "仅聚焦连线", density: "focus" },
  };

  /* Unified 1.5px Monochrome Architectural SVG Icon Set (Zero emojis / zero sparkles) */
  const ATLAS_SVG_PATHS = {
    search: '<circle cx="7" cy="7" r="4.5"/><path d="M10.5 10.5L13.75 13.75"/>',
    sliders: '<path d="M2.5 4.5H13.5M2.5 8H13.5M2.5 11.5H13.5"/><circle cx="5.5" cy="4.5" r="1.2" fill="currentColor"/><circle cx="10.5" cy="8" r="1.2" fill="currentColor"/><circle cx="7" cy="11.5" r="1.2" fill="currentColor"/>',
    chevronDown: '<path d="M4.5 6.25L8 9.75L11.5 6.25"/>',
    chevronLeft: '<path d="M9.75 4.25L6 8L9.75 11.75"/>',
    chevronRight: '<path d="M6.25 4.25L10 8L6.25 11.75"/>',
    mapPin: '<path d="M8 14S3.5 9.8 3.5 6.5A4.5 4.5 0 1 1 12.5 6.5C12.5 9.8 8 14 8 14Z"/><circle cx="8" cy="6.5" r="1.5"/>',
    pause: '<path d="M5.75 3.5V12.5M10.25 3.5V12.5"/>',
    play: '<path d="M5 3.5L12.5 8L5 12.5Z"/>',
    reset: '<path d="M3.5 8A4.5 4.5 0 1 0 4.8 4.8"/><path d="M3.5 2.75V5.5H6.25"/>',
    sun: '<circle cx="8" cy="8" r="2.75"/><path d="M8 2.25V3.5M8 12.5V13.75M2.25 8H3.5M12.5 8H13.75M3.9 3.9L4.8 4.8M11.2 11.2L12.1 12.1M12.1 3.9L11.2 4.8M4.8 11.2L3.9 12.1"/>',
    moon: '<path d="M12.5 9.8A4.8 4.8 0 0 1 6.2 3.5A5.2 5.2 0 1 0 12.5 9.8Z"/>',
    expand: '<path d="M2.5 6V2.5H6M10 2.5H13.5V6M13.5 10V13.5H10M6 13.5H2.5V10"/>',
    pin: '<path d="M4.5 2.75H11.5V13.25L8 10.75L4.5 13.25Z"/>',
    pinFilled: '<path d="M4.5 2.75H11.5V13.25L8 10.75L4.5 13.25Z" fill="currentColor"/>',
    network: '<circle cx="4" cy="8" r="1.6"/><circle cx="11.5" cy="4.25" r="1.6"/><circle cx="11.5" cy="11.75" r="1.6"/><path d="M5.5 7.25L10 5M5.5 8.75L10 11"/>',
    lens: '<circle cx="8" cy="8" r="4.5"/><circle cx="8" cy="8" r="1.25"/><path d="M8 2V3.5M8 12.5V14M2 8H3.5M12.5 8H14"/>',
    layers: '<path d="M8 2.75L13.25 5.75L8 8.75L2.75 5.75Z"/><path d="M2.75 9.25L8 12.25L13.25 9.25"/>',
    reticle: '<circle cx="8" cy="8" r="5"/><circle cx="8" cy="8" r="1.5" fill="currentColor" stroke="none"/><path d="M8 1.75V3.5M8 12.5V14.25M1.75 8H3.5M12.5 8H14.25"/>',
    doc: '<path d="M4.25 2.5H9.75L12.25 5V13.5H4.25Z"/><path d="M9.5 2.5V5.25H12.25M6.25 8H10.25M6.25 10.5H9"/>',
  };

  function atlasIcon(name, extraClass) {
    const body = ATLAS_SVG_PATHS[name] || "";
    const cls = extraClass ? "atlas-svg-ico " + extraClass : "atlas-svg-ico";
    return '<svg class="' + cls + '" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + body + "</svg>";
  }

  function normalizeStarColorway(raw) {
    const k = String(raw || "").trim().toLowerCase();
    if (k === "archival_ivory" || k === "ivory" || k === "paper") return "archival_ivory";
    if (k === "spectrum") return "spectrum";
    if (k === "obsidian_gold" || k === "obsidian") return "obsidian_gold";
    if (k === "observatory" || k === "classic" || k === "clear") return "observatory";
    return "observatory";
  }

  function normalizeEdgeStyle(raw) {
    const k = String(raw || "").trim().toLowerCase();
    if (k === "ribbon" || k === "backbone") return "ribbon";
    if (k === "crisp" || k === "all" || k === "high_contrast") return "crisp";
    if (k === "focus" || k === "focus_only") return "focus";
    return "ribbon";
  }

  function clampEdgeBrightness(raw) {
    const n = Number(raw);
    if (!Number.isFinite(n)) return 1.0;
    const norm = n > 5 ? n / 100 : n;
    return Math.round(clamp(norm, 0.4, 1.8) * 100) / 100;
  }

  const ATLAS_MEMORY_STORAGE = new Map();

  function resolveSafeLocalStorage(explicitStorage, hostOverride) {
    if (explicitStorage !== undefined) return explicitStorage;
    try {
      const host = hostOverride !== undefined
        ? hostOverride
        : (typeof window !== "undefined" && window
          ? window
          : (typeof root !== "undefined" && root ? root : (typeof globalThis !== "undefined" ? globalThis : null)));
      return host ? host.localStorage : null;
    } catch (_) {
      /* sandboxed iframe without allow-same-origin throws SecurityError on getter */
      return null;
    }
  }

  function safeGetStorage(key, explicitStorage) {
    const k = String(key || "");
    if (!k) return null;
    try {
      const store = resolveSafeLocalStorage(explicitStorage);
      if (store && typeof store.getItem === "function") {
        return store.getItem(k);
      }
    } catch (_) {
      /* ignore sandbox / private-mode storage restrictions */
    }
    return ATLAS_MEMORY_STORAGE.has(k) ? ATLAS_MEMORY_STORAGE.get(k) : null;
  }

  function safeSetStorage(key, value, explicitStorage) {
    const k = String(key || "");
    if (!k) return false;
    const v = String(value);
    let persisted = false;
    try {
      const store = resolveSafeLocalStorage(explicitStorage);
      if (store && typeof store.setItem === "function") {
        store.setItem(k, v);
        persisted = true;
      }
    } catch (_) {
      /* ignore sandbox / private-mode / quota storage restrictions */
    }
    if (!persisted || explicitStorage === undefined) {
      ATLAS_MEMORY_STORAGE.set(k, v);
    }
    return persisted;
  }

  function safeRemoveStorage(key, explicitStorage) {
    const k = String(key || "");
    if (!k) return;
    try {
      const store = resolveSafeLocalStorage(explicitStorage);
      if (store && typeof store.removeItem === "function") store.removeItem(k);
    } catch (_) { /* sandbox fallback */ }
    ATLAS_MEMORY_STORAGE.delete(k);
  }

  function normalizeAtlasDefaults(raw) {
    const out = Object.assign({}, ATLAS_DISPLAY_FACTORY_DEFAULTS);
    if (!raw || typeof raw !== "object") return out;
    const pickEnum = (val, allowed, fb) => {
      const s = String(val || "").trim().toLowerCase();
      return allowed.includes(s) ? s : fb;
    };
    out.dim_mode = pickEnum(raw.dim_mode, ["2d", "3d"], out.dim_mode);
    out.view_mode = pickEnum(raw.view_mode, ["vector", "graph"], out.view_mode);
    out.projection_mode = pickEnum(raw.projection_mode, ["manifold", "pca"], out.projection_mode);
    out.graph_tier = pickEnum(raw.graph_tier, ["macro", "full"], out.graph_tier);
    const rawCw = String(raw.star_colorway || "").trim().toLowerCase();
    const mappedCw = rawCw === "classic" ? "observatory" : rawCw;
    out.star_colorway = ["observatory", "archival_ivory", "spectrum", "obsidian_gold"].includes(mappedCw)
      ? mappedCw
      : out.star_colorway;
    out.stage_theme = pickEnum(raw.stage_theme, ["dark", "light"], out.stage_theme);
    if (out.star_colorway === "archival_ivory") out.stage_theme = "light";
    if (typeof raw.show_nebula === "boolean") out.show_nebula = raw.show_nebula;
    if (typeof raw.show_hulls === "boolean") out.show_hulls = raw.show_hulls;
    if (typeof raw.motion_enabled === "boolean") out.motion_enabled = raw.motion_enabled;
    out.edge_style = pickEnum(raw.edge_style, ["ribbon", "crisp", "focus"], out.edge_style);
    if (raw.edge_brightness !== undefined && raw.edge_brightness !== null && typeof raw.edge_brightness !== "boolean") {
      const n = Number(raw.edge_brightness);
      if (Number.isFinite(n)) out.edge_brightness = Number(clamp(n, 0.4, 1.8).toFixed(2));
    }
    out.label_density = pickEnum(raw.label_density, ["sparse", "balanced", "dense"], out.label_density);
    out.color_by = pickEnum(raw.color_by, ["cluster", "scope", "type", "time", "emotion"], out.color_by);
    out.perf_tier = pickEnum(raw.perf_tier, ["auto", "high", "balanced", "eco"], out.perf_tier);
    return out;
  }

  function loadAtlasDefaultsFallback(storage) {
    const raw = safeGetStorage(ATLAS_DEFAULTS_FALLBACK_KEY, storage);
    if (!raw) return null;
    try {
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== "object") return null;
      const out = normalizeAtlasDefaults(parsed);
      const savedV = Number.isInteger(parsed._v) ? parsed._v : 1;
      if (savedV < ATLAS_DEFAULTS_SCHEMA_VERSION && out.show_hulls === true) {
        out.show_hulls = false;
      }
      return out;
    } catch (_) {
      return null;
    }
  }

  function saveAtlasDefaultsFallback(defaults, storage) {
    const clean = normalizeAtlasDefaults(defaults);
    safeSetStorage(
      ATLAS_DEFAULTS_FALLBACK_KEY,
      JSON.stringify(Object.assign({}, clean, { _v: ATLAS_DEFAULTS_SCHEMA_VERSION })),
      storage
    );
    return clean;
  }

  const _EV_UNWRAP_RE = new RegExp(
    "<(" + ["reply", "seg", "voice"].map((s) => "pc_" + s).join("|") + ")\\b[^>]*>([\\s\\S]*?)<\\/\\1\\s*>",
    "gi"
  );
  const _EV_UNWRAP_ORPHAN_RE = new RegExp(
    "<\\/?(?:" + ["reply", "seg", "voice"].map((s) => "pc_" + s).join("|") + ")\\b[^>]*\\/?>",
    "gi"
  );
  const _EV_META_NAMES = [
    "meta", "instr", "reaction_expression", "boundary_flag",
    "member_safety", "history_media", "turn_done", "closing", "no_reply",
  ].map((s) => "pc_" + s).join("|");
  const _EV_META_PAIRED_RE = new RegExp("<(" + _EV_META_NAMES + ")\\b[^>]*>[\\s\\S]*?<\\/\\1\\s*>", "gi");
  const _EV_META_TAG_RE = new RegExp("<\\/?(?:" + _EV_META_NAMES + ")\\b[^>]*\\/?>", "gi");
  const _EV_TTS_PAIRED_RE = new RegExp("<pc_" + "tts\\b[^>]*>([\\s\\S]*?)<\\/pc_" + "tts\\s*>", "gi");
  const _EV_TTS_ORPHAN_RE = new RegExp("<\\/?pc_" + "tts\\b[^>]*\\/?>", "gi");
  const _EV_PC_OTHER_PAIRED_RE = /<(pc_[a-z0-9_]+)\b[^>]*>[\s\S]*?<\/\1\s*>/gi;
  const _EV_PC_OTHER_TAG_RE = /<\/?pc_[a-z0-9_]+\b[^>]*\/?>/gi;

  function sanitizeEvidencePreviewText(raw, opts) {
    if (raw === null || raw === undefined) return "";
    let text = String(raw);
    if (!text.trim()) return "";
    const keepNewlines = !(opts && opts.preserveNewlines === false);
    const sep = keepNewlines ? "\n" : " ";

    text = text
      .replace(/<!--\s*private_companion_[\s\S]*?-->/gi, "")
      .replace(/<(?:think|thinking|reasoning)\b[^>]*>[\s\S]*?<\/(?:think|thinking|reasoning)\s*>/gi, "")
      .replace(/<(?:think|thinking|reasoning)\b[^>]*\/>/gi, "")
      .replace(/<\/(?:think|thinking|reasoning)\b[^>]*>/gi, "")
      .replace(_EV_META_PAIRED_RE, "")
      .replace(_EV_META_TAG_RE, "")
      .replace(/<personality_sync\b[^>]*>[\s\S]*?<\/personality_sync\s*>/gi, "")
      .replace(/<\/?personality_sync\b[^>]*\/?>/gi, "")
      .replace(/\[\[(?:TTSBLOCK|PCTTS):[^\]]*\]\]/gi, "")
      .replace(/<timer\b[^>]*>[\s\S]*?<\/timer\s*>/gi, "")
      .replace(/<tts\b[^>]*>[\s\S]*?<\/tts\s*>/gi, "");

    for (let i = 0; i < 4; i += 1) {
      const next = text.replace(_EV_UNWRAP_RE, (_, _t, inner) => {
        const body = String(inner || "").trim();
        return body ? sep + body + sep : "";
      });
      if (next === text) break;
      text = next;
    }
    text = text.replace(_EV_UNWRAP_ORPHAN_RE, "");

    if (_EV_TTS_PAIRED_RE.test(text)) {
      _EV_TTS_PAIRED_RE.lastIndex = 0;
      const withoutTts = text.replace(_EV_TTS_PAIRED_RE, "");
      const probe = withoutTts
        .replace(_EV_PC_OTHER_PAIRED_RE, "")
        .replace(_EV_PC_OTHER_TAG_RE, "")
        .replace(/<<\s*PRIVATE_COMPANION_SPLIT\s*>>/gi, "");
      text = probe.trim() ? withoutTts : text.replace(_EV_TTS_PAIRED_RE, "$1");
    }
    _EV_TTS_PAIRED_RE.lastIndex = 0;
    text = text
      .replace(_EV_TTS_ORPHAN_RE, "")
      .replace(_EV_PC_OTHER_PAIRED_RE, "")
      .replace(_EV_PC_OTHER_TAG_RE, "")
      .replace(/<<\s*PRIVATE_COMPANION_SPLIT\s*>>/gi, sep)
      .replace(/@([^\s@()（）][^\s@]{0,39}?)\s*[(（]\s*\d{5,15}\s*[)）]/g, "@$1");

    if (text.includes("[引用链上下文]")) {
      const segs = text.split(/\s*\[引用链上下文\]\s*/);
      const lead = (segs[0] || "").trim();
      const formatted = [];
      for (let i = 1; i < segs.length; i += 1) {
        let seg = String(segs[i] || "").trim()
          .replace(/^\s*直接被引用\s*[:：]\s*/, "")
          .replace(/[\s;；]*直接被引用\s*[:：]\s*/g, " / ");
        const parts = seg.split(/[\s;；]*第\s*\d+\s*层引用\s*[:：]\s*/).map((p) => p.replace(/^[\s;；]+|[\s;；]+$/g, "")).filter(Boolean);
        if (!parts.length) continue;
        if (keepNewlines) {
          formatted.push("引用：" + parts[0]);
          for (let j = 1; j < parts.length; j += 1) formatted.push("更早引用：" + parts[j]);
        } else {
          formatted.push("引用：" + parts.join(" / "));
        }
      }
      if (formatted.length) text = lead ? lead + sep + formatted.join(sep) : formatted.join(sep);
      else text = lead;
    }

    if (keepNewlines) {
      return text
        .replace(/\r\n?/g, "\n")
        .split("\n")
        .map((line) => line.replace(/[ \t\f\v]+/g, " ").trim())
        .filter(Boolean)
        .join("\n");
    }
    return text.replace(/\s+/g, " ").trim();
  }

  function clearAtlasDefaultsFallback(storage) {
    safeRemoveStorage(ATLAS_DEFAULTS_FALLBACK_KEY, storage);
    safeRemoveStorage(ATLAS_EDGE_STYLE_KEY, storage);
    safeRemoveStorage(ATLAS_EDGE_BRIGHTNESS_KEY, storage);
    safeRemoveStorage(ATLAS_STAR_COLORWAY_KEY, storage);
  }

  function loadAtlasEdgePrefs(storage) {
    let style = "ribbon";
    let brightness = 1.0;
    let hasCustomStyle = false;
    const savedStyle = safeGetStorage(ATLAS_EDGE_STYLE_KEY, storage);
    if (savedStyle) {
      style = normalizeEdgeStyle(savedStyle);
      hasCustomStyle = true;
    }
    const savedBri = safeGetStorage(ATLAS_EDGE_BRIGHTNESS_KEY, storage);
    if (savedBri !== null && savedBri !== undefined && savedBri !== "") {
      brightness = clampEdgeBrightness(savedBri);
    }
    return { style, brightness, hasCustomStyle };
  }

  function saveAtlasEdgePrefs(prefs, storage) {
    const clean = {
      style: normalizeEdgeStyle(prefs && prefs.style),
      brightness: clampEdgeBrightness(prefs && prefs.brightness !== undefined ? prefs.brightness : 1.0),
    };
    safeSetStorage(ATLAS_EDGE_STYLE_KEY, clean.style, storage);
    safeSetStorage(ATLAS_EDGE_BRIGHTNESS_KEY, String(clean.brightness), storage);
    return clean;
  }

  function loadAtlasStarColorway(storage) {
    const saved = safeGetStorage(ATLAS_STAR_COLORWAY_KEY, storage);
    return normalizeStarColorway(saved);
  }

  function saveAtlasStarColorway(colorway, hostApi, storage) {
    const clean = normalizeStarColorway(colorway);
    safeSetStorage(ATLAS_STAR_COLORWAY_KEY, clean, storage);
    if (hostApi && typeof hostApi.apiPost === "function") {
      try {
        Promise.resolve(hostApi.apiPost("/ui-preferences/save", { atlas_star_colorway: clean })).catch(() => {
          if (typeof hostApi.toast === "function") {
            hostApi.toast("星图配色已应用，但同步偏好到服务端失败", "warn");
          }
        });
      } catch (_) {
        if (typeof hostApi.toast === "function") {
          hostApi.toast("星图配色已应用，但同步偏好到服务端失败", "warn");
        }
      }
    }
    return clean;
  }

  function renderProbeRouteChipsHtml(hit) {
    if (!hit || typeof hit !== "object") return "";
    const sb = (hit.score_breakdown && typeof hit.score_breakdown === "object")
      ? hit.score_breakdown
      : ((hit.route_scores && typeof hit.route_scores === "object") ? hit.route_scores : {});
    const readScore = (k1, k2) => {
      const raw = hit[k1] !== undefined ? hit[k1] : (k2 && sb[k2] !== undefined ? sb[k2] : sb[k1]);
      const n = Number(raw);
      return Number.isFinite(n) && n > 0 ? n : 0;
    };
    const toPct = (v) => Math.round(clamp(v > 1.001 ? v : v * 100, 1, 100));
    const chips = [];
    const vec = readScore("vector_score", "vector");
    const lex = readScore("lexical_score", "lexical");
    const grp = readScore("graph_score", "graph");
    const per = readScore("person_weight", "person");
    if (vec > 0) chips.push('<span class="atlas-probe-route-chip is-vec">向量 ' + toPct(vec) + "%</span>");
    if (lex > 0) chips.push('<span class="atlas-probe-route-chip is-lex">关键词 ' + toPct(lex) + "%</span>");
    if (grp > 0) chips.push('<span class="atlas-probe-route-chip is-grp">图谱 ' + toPct(grp) + "%</span>");
    if (per > 0) chips.push('<span class="atlas-probe-route-chip is-per">人物 ' + toPct(per) + "%</span>");
    return chips.length ? '<div class="atlas-probe-routes" aria-label="多路召回分项得分">' + chips.join("") + "</div>" : "";
  }

  const PERF_TIER_ORDER = ["high", "balanced", "eco"];

  /**
   * Pure client-side monthly memory density aggregator (0 backend changes required!).
   * Aggregates existing vector-space node timestamps (`vs.columns.ts`) and enriches
   * backend `vs.timeline.months` when present, returning normalized [0, 1] buckets.
   */
  function aggregateTimelineDensityBuckets(vectorData, mask) {
    const vs = vectorData || null;
    if (!vs) return { buckets: [], minTs: 0, maxTs: 0 };
    const cols = vs.columns || {};
    const tsArr = cols.ts || [];
    const total = Number(vs.count || tsArr.length || 0);
    let minTs = Number(vs.timeline && vs.timeline.min_ts) || 0;
    let maxTs = Number(vs.timeline && vs.timeline.max_ts) || 0;

    // Discover [minTs, maxTs] directly from client node timestamps if timeline bounds are absent
    if (!(maxTs > minTs)) {
      let lo = Infinity;
      let hi = -Infinity;
      for (let i = 0; i < total; i += 1) {
        const tv = Number(tsArr[i] || 0);
        if (tv > 0) {
          if (tv < lo) lo = tv;
          if (tv > hi) hi = tv;
        }
      }
      if (Number.isFinite(lo) && Number.isFinite(hi)) {
        minTs = lo;
        maxTs = hi > lo ? hi : lo + 86400;
      }
    }

    const span = maxTs > minTs ? (maxTs - minTs) : 0;
    const rawMonths = vs.timeline && Array.isArray(vs.timeline.months) ? vs.timeline.months : [];
    if (rawMonths.length > 0) {
      const mLen = rawMonths.length;
      const buckets = rawMonths.map((m, idx) => {
        const sTs = Number(m.start_ts || 0);
        const eTs = Number(m.end_ts || 0);
        const sNorm = span > 0 && sTs > 0 ? clamp((sTs - minTs) / span, 0, 1) : (mLen > 1 ? idx / mLen : 0);
        const eNorm = span > 0 && eTs > 0 ? clamp((eTs - minTs) / span, sNorm, 1) : ((idx + 1) / mLen);
        return {
          ym: String(m.ym || ""),
          start_ts: sTs,
          end_ts: eTs,
          count: Math.max(0, Number(m.count || 0)),
          startNorm: sNorm,
          endNorm: Math.max(sNorm, eNorm),
        };
      });
      return { buckets, minTs, maxTs };
    }

    if (!total || !(maxTs >= minTs && minTs > 0)) {
      return { buckets: [], minTs: 0, maxTs: 0 };
    }
    const byYm = new Map();
    for (let i = 0; i < total; i += 1) {
      if (mask && !mask[i]) continue;
      const tv = Number(tsArr[i] || 0);
      if (!(tv > 0)) continue;
      const ms = tv > 1e12 ? tv : tv * 1000;
      const d = new Date(ms);
      if (Number.isNaN(d.getTime())) continue;
      const yr = d.getUTCFullYear();
      const mo = d.getUTCMonth();
      const ym = yr + "-" + String(mo + 1).padStart(2, "0");
      let b = byYm.get(ym);
      if (!b) {
        const sSec = Math.floor(Date.UTC(yr, mo, 1) / 1000);
        const eSec = Math.floor(Date.UTC(yr, mo + 1, 1) / 1000) - 1;
        b = { ym, start_ts: sSec, end_ts: eSec, count: 0, startNorm: 0, endNorm: 1 };
        byYm.set(ym, b);
      }
      b.count += 1;
    }
    const buckets = Array.from(byYm.values()).sort((a, b) => a.ym.localeCompare(b.ym));
    const bLen = buckets.length;
    for (let i = 0; i < bLen; i += 1) {
      const b = buckets[i];
      b.startNorm = span > 0 ? clamp((b.start_ts - minTs) / span, 0, 1) : (i / Math.max(1, bLen));
      b.endNorm = span > 0 ? clamp((b.end_ts - minTs) / span, b.startNorm, 1) : ((i + 1) / Math.max(1, bLen));
    }
    return { buckets, minTs, maxTs };
  }

  /**
   * Real-time O(N) topic statistics inside a brushed timeline window [minNorm, maxNorm]
   * (zero backend queries; directly summarizes visible nodes & top 3 semantic clusters).
   */
  function computeTimelineRangeTopicStats(vectorData, mask, minNorm, maxNorm) {
    const vs = vectorData || null;
    if (!vs || !vs.columns || !vs.columns.ts) {
      return { count: 0, total: 0, startTs: 0, endTs: 0, topTopics: [] };
    }
    const tsArr = vs.columns.ts;
    const clArr = vs.columns.c || null;
    const total = Number(vs.count || tsArr.length || 0);
    const agg = aggregateTimelineDensityBuckets(vs, null);
    const minTs = agg.minTs;
    const maxTs = agg.maxTs;
    const span = maxTs > minTs ? (maxTs - minTs) : 0;
    const loN = clamp(Number.isFinite(Number(minNorm)) ? Number(minNorm) : 0, 0, 1);
    const hiN = clamp(Number.isFinite(Number(maxNorm)) ? Number(maxNorm) : 1, loN, 1);
    const isFull = loN <= 0.002 && hiN >= 0.998;
    const tsLo = minTs + loN * span;
    const tsHi = minTs + hiN * span;

    const clLabels = new Map();
    if (Array.isArray(vs.clusters)) {
      for (let i = 0; i < vs.clusters.length; i += 1) {
        const cl = vs.clusters[i];
        if (cl) clLabels.set(cl.id, cleanDisplayLabel(cl.label || ("星团 #" + (Number(cl.id) + 1))));
      }
    }

    const clCounts = new Map();
    let count = 0;
    for (let i = 0; i < total; i += 1) {
      if (mask && !mask[i]) continue;
      const tv = Number(tsArr[i] || 0);
      if (!isFull && span > 0 && tv > 0 && (tv < tsLo || tv > tsHi)) continue;
      count += 1;
      if (clArr) {
        const cid = clArr[i];
        if (cid !== undefined && cid !== null) {
          clCounts.set(cid, (clCounts.get(cid) || 0) + 1);
        }
      }
    }

    const topTopics = Array.from(clCounts.entries())
      .sort((a, b) => b[1] - a[1])
      .slice(0, 3)
      .map(([id, cnt]) => ({
        id,
        label: clLabels.get(id) || ("星团 #" + (Number(id) + 1)),
        count: cnt,
        share: count > 0 ? cnt / count : 0,
      }));

    return { count, total, startTs: tsLo, endTs: tsHi, topTopics };
  }

  const _adaptSortScratch = new Float32Array(30);

  /**
   * 30-frame P95 sliding-window + sustained low-FPS adaptive quality step-down controller (pure & testable).
   * Catches BOTH sustained slow frames (18 consecutive >42ms spanning >=750ms) AND periodic spikes
   * (30-frame window P95 >40ms with >=25% frames >45ms), ignoring tab switches / pauses (>=500ms).
   */
  function stepAdaptivePerfTier(perfState, frameDtMs, nowMs) {
    if (!perfState || perfState.locked || perfState.perfTier === "eco") {
      return { downgraded: false, nextTier: (perfState && perfState.perfTier) || "eco" };
    }
    if (!Number.isFinite(frameDtMs) || frameDtMs <= 0 || frameDtMs >= 500) {
      return { downgraded: false, nextTier: perfState.perfTier };
    }
    if (!(perfState.dtRing instanceof Float32Array) || perfState.dtRing.length !== 30) {
      perfState.dtRing = new Float32Array(30);
      perfState.dtIdx = 0;
      perfState.dtCount = 0;
      perfState.winStartMs = nowMs || 0;
    }
    const ring = perfState.dtRing;
    const idx = perfState.dtIdx || 0;
    ring[idx] = frameDtMs;
    perfState.dtIdx = (idx + 1) % 30;
    if ((perfState.dtCount || 0) < 30) perfState.dtCount = (perfState.dtCount || 0) + 1;
    if (!perfState.winStartMs) perfState.winStartMs = nowMs;

    let trigger = false;
    if (frameDtMs > 42) {
      perfState.lowFpsFrames = (perfState.lowFpsFrames || 0) + 1;
      if (!perfState.lowFpsStartMs) perfState.lowFpsStartMs = nowMs;
      if (perfState.lowFpsFrames >= 18 && nowMs - perfState.lowFpsStartMs >= 750) {
        trigger = true;
      }
    } else if (frameDtMs < 34) {
      perfState.lowFpsFrames = Math.max(0, (perfState.lowFpsFrames || 0) - 1);
      if (perfState.lowFpsFrames === 0) perfState.lowFpsStartMs = 0;
    }

    const cnt = perfState.dtCount;
    if (!trigger && cnt >= 24 && nowMs - perfState.winStartMs >= 1100) {
      let slow45 = 0;
      for (let i = 0; i < cnt; i += 1) {
        const v = ring[i];
        _adaptSortScratch[i] = v;
        if (v > 45) slow45 += 1;
      }
      if (slow45 * 4 >= cnt) {
        const view = _adaptSortScratch.subarray(0, cnt);
        view.sort();
        const p95 = view[Math.min(cnt - 1, Math.floor(cnt * 0.95))];
        if (p95 > 40) trigger = true;
      }
    }

    if (trigger) {
      const nextTier = perfState.perfTier === "high" ? "balanced" : "eco";
      perfState.perfTier = nextTier;
      perfState.lowFpsFrames = 0;
      perfState.lowFpsStartMs = 0;
      perfState.dtCount = 0;
      perfState.dtIdx = 0;
      perfState.winStartMs = 0;
      return { downgraded: true, nextTier };
    }
    return { downgraded: false, nextTier: perfState.perfTier };
  }
  const PERF_TIER_LABELS = {
    high: "高清画质",
    balanced: "均衡画质",
    eco: "省电模式",
  };

  /* ------------------------------------------------------------
     Instant-Load Session Cache (0ms Tab Re-Entry) & Persistent IndexedDB Cache
     ------------------------------------------------------------ */
  const ATLAS_IDB_NAME = "mc_atlas_snapshot_v1";
  const ATLAS_IDB_STORE = "snapshots";
  const ATLAS_IDB_SCHEMA_VER = 1;
  const ATLAS_IDB_MAX_AGE_MS = 7 * 24 * 3600 * 1000;

  const SESSION_CACHE = {
    overview: null,
    vector: new Map(), // reqKey -> { data, idToIdx, adj, savedAt }
    graph: new Map(),  // graphKey -> { data, nodeMap, adj, savedAt }
    perfTier: null,
    policyFingerprint: "",
    userOverrodeQuality: false,
    userOverrodeEdgeDensity: false,
  };

  function readPolicyFingerprint(payload) {
    const tier = payload && typeof payload === "object" && payload.perf_tier && typeof payload.perf_tier === "object"
      ? payload.perf_tier
      : (payload && typeof payload === "object" && typeof payload.policy_fingerprint === "string" ? payload : null);
    return tier && typeof tier.policy_fingerprint === "string" ? tier.policy_fingerprint.trim() : "";
  }

  function putSessionLru(map, key, val, cap) {
    const limit = cap || 4;
    if (map.has(key)) map.delete(key);
    map.set(key, val);
    while (map.size > limit) {
      const oldestKey = map.keys().next().value;
      map.delete(oldestKey);
    }
  }

  const AtlasIdbCache = (() => {
    let dbPromise = null;

    function getIdb() {
      try {
        if (typeof root !== "undefined" && root && root.indexedDB) return root.indexedDB;
        if (typeof indexedDB !== "undefined" && indexedDB) return indexedDB;
      } catch (_) { /* ignore */ }
      return null;
    }

    function openDb() {
      const idb = getIdb();
      if (!idb || typeof idb.open !== "function") return Promise.resolve(null);
      if (dbPromise) return dbPromise;
      dbPromise = new Promise((resolve) => {
        let settled = false;
        const finish = (db) => {
          if (settled) return;
          settled = true;
          resolve(db);
        };
        const timer = setTimeout(() => finish(null), 900);
        try {
          const req = idb.open(ATLAS_IDB_NAME, ATLAS_IDB_SCHEMA_VER);
          req.onupgradeneeded = () => {
            try {
              const db = req.result;
              if (!db.objectStoreNames.contains(ATLAS_IDB_STORE)) {
                db.createObjectStore(ATLAS_IDB_STORE, { keyPath: "key" });
              }
            } catch (_) { /* ignore */ }
          };
          req.onsuccess = () => {
            clearTimeout(timer);
            finish(req.result || null);
          };
          req.onerror = () => {
            clearTimeout(timer);
            dbPromise = null;
            finish(null);
          };
          req.onblocked = () => {
            clearTimeout(timer);
            finish(null);
          };
        } catch (_) {
          clearTimeout(timer);
          dbPromise = null;
          finish(null);
        }
      });
      return dbPromise;
    }

    async function get(key) {
      const db = await openDb();
      if (!db) return null;
      return new Promise((resolve) => {
        let settled = false;
        const finish = (val) => {
          if (settled) return;
          settled = true;
          resolve(val);
        };
        const timer = setTimeout(() => finish(null), 900);
        try {
          const tx = db.transaction(ATLAS_IDB_STORE, "readonly");
          const req = tx.objectStore(ATLAS_IDB_STORE).get(key);
          req.onsuccess = () => {
            clearTimeout(timer);
            const rec = req.result;
            if (
              !rec ||
              rec.schemaVer !== ATLAS_IDB_SCHEMA_VER ||
              !rec.data ||
              (Date.now() - Number(rec.savedAt || 0)) > ATLAS_IDB_MAX_AGE_MS
            ) {
              finish(null);
              return;
            }
            finish(rec.data);
          };
          req.onerror = () => {
            clearTimeout(timer);
            finish(null);
          };
        } catch (_) {
          clearTimeout(timer);
          finish(null);
        }
      });
    }

    async function put(key, data) {
      const db = await openDb();
      if (!db || !data) return false;
      return new Promise((resolve) => {
        try {
          const tx = db.transaction(ATLAS_IDB_STORE, "readwrite");
          tx.objectStore(ATLAS_IDB_STORE).put({
            key,
            schemaVer: ATLAS_IDB_SCHEMA_VER,
            savedAt: Date.now(),
            data,
          });
          tx.oncomplete = () => resolve(true);
          tx.onerror = () => resolve(false);
        } catch (_) {
          resolve(false);
        }
      });
    }

    async function clear() {
      const db = await openDb();
      if (!db) return false;
      return new Promise((resolve) => {
        try {
          const tx = db.transaction(ATLAS_IDB_STORE, "readwrite");
          tx.objectStore(ATLAS_IDB_STORE).clear();
          tx.oncomplete = () => resolve(true);
          tx.onerror = () => resolve(false);
        } catch (_) {
          resolve(false);
        }
      });
    }

    return { get, put, clear };
  })();

  function clearAllAtlasClientCaches() {
    SESSION_CACHE.overview = null;
    SESSION_CACHE.policyFingerprint = "";
    SESSION_CACHE.vector.clear();
    SESSION_CACHE.graph.clear();
    AtlasIdbCache.clear().catch(() => {});
  }

  /**
   * Build a clean, natural-boundary seed query for Microscope (never chops mid-word like "...讨论。B").
   */
  function buildCleanMicroscopeQuery(rawText, maxChars) {
    const cap = Math.max(24, Number(maxChars) || 72);
    const cleaned = stripRedundantFactPrefix(rawText || "").replace(/\s+/g, " ").trim();
    if (!cleaned) return "";
    if (cleaned.length <= cap) return cleaned;

    const slice = cleaned.slice(0, cap);
    // 1. Prefer a complete first sentence ending on Chinese/English sentence punctuation
    let bestSentenceEnd = -1;
    for (let i = slice.length - 1; i >= 14; i -= 1) {
      if ("。！？!?；;".includes(slice[i])) {
        bestSentenceEnd = i + 1;
        break;
      }
    }
    if (bestSentenceEnd >= 14) {
      return slice.slice(0, bestSentenceEnd).trim();
    }

    // 2. Next prefer a clean clause or whitespace boundary
    for (let i = slice.length - 1; i >= 18; i -= 1) {
      if ("，、, \t".includes(slice[i])) {
        return slice.slice(0, i).trim();
      }
    }

    // 3. Avoid slicing in the middle of an ASCII word/identifier (e.g. "...B" from "Bot")
    let end = slice.length;
    if (/[A-Za-z0-9_]/.test(slice[end - 1]) && end < cleaned.length && /[A-Za-z0-9_]/.test(cleaned[end])) {
      while (end > 12 && /[A-Za-z0-9_]/.test(slice[end - 1])) {
        end -= 1;
      }
    }
    return slice.slice(0, end).replace(/[\s，、,;；:：\-—]+$/, "").trim() || slice.trim();
  }

  /**
   * Extract clean Microscope handoff context from a memory record, aligned with
   * AstrBot session keys (FriendMessage / PrivateMessage / GroupMessage) and avoiding bot IDs in user_id.
   */
  function extractAtlasMemoryMicroContext(mem) {
    const m = mem && typeof mem === "object" ? mem : {};
    const rawScope = String(m.scope || "").trim().toLowerCase();
    const sessionId = String(m.session_id || "").trim();
    const privMatch = sessionId.match(/(?:friendmessage|privatemessage|private|friend)[:_!/-]([^:_!/-]+)$/i);
    const grpMatch = sessionId.match(/(?:groupmessage|group)[:_!/-]([^:_!/-]+)$/i);

    let scope = rawScope === "private" || rawScope === "group" ? rawScope : "";
    if (!scope) {
      if (grpMatch) scope = "group";
      else if (privMatch) scope = "private";
      else scope = "all";
    }

    let userId = "";
    if (scope === "private") {
      const explicitUid = String(m.user_id || "").trim();
      const subjKind = String((m.subject && m.subject.kind) || m.subject_kind || "").trim().toLowerCase();
      const subjId = String((m.subject && m.subject.id) || m.subject_id || "").trim();
      if (explicitUid) userId = explicitUid;
      else if (subjId && (!subjKind || subjKind === "user" || subjKind === "person")) userId = subjId;
      else if (privMatch && privMatch[1]) userId = String(privMatch[1]).trim();
    }

    let groupId = "";
    if (scope === "group") {
      const explicitGid = String(m.group_id || "").trim();
      if (explicitGid) groupId = explicitGid;
      else if (grpMatch && grpMatch[1]) groupId = String(grpMatch[1]).trim();
    }

    return {
      query: buildCleanMicroscopeQuery(m.canonical_summary || m.content || "", 72),
      scope,
      user_id: userId,
      group_id: groupId,
      bot_id: String(m.owner_bot_id || m.bot_id || "").trim(),
      persona_id: String(m.persona_id || "").trim(),
      focus_memory_id: String(m.id || "").trim(),
      auto_run: true,
    };
  }

  /**
   * Consistent thousands-grouped integer formatter (paired with tabular-nums in CSS).
   */
  function formatAtlasNumber(value) {
    const num = Math.round(Number(value) || 0);
    try {
      return num.toLocaleString("zh-CN");
    } catch (_) {
      return String(num).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    }
  }

  /**
   * Mirrors core/atlas_service.py English-to-Chinese cluster token mapping so
   * even cached v3 / IndexedDB snapshots render 100% harmonious Chinese labels.
   */
  const ENGLISH_CLUSTER_TOKEN_ZH = {
    food: "美食", foods: "美食", meal: "餐饮", meals: "餐饮", diet: "饮食",
    eat: "饮食", eating: "饮食", dining: "餐饮", cuisine: "美食", cooking: "下厨",
    cook: "下厨", recipe: "食谱", drink: "饮品", drinks: "饮品", coffee: "咖啡",
    tea: "茶饮", snack: "零食", snacks: "零食", dessert: "甜品", desserts: "甜品",
    work: "工作", job: "职场", career: "职业", office: "办公", project: "项目",
    projects: "项目", coding: "编程", code: "编程", programming: "编程", dev: "开发",
    tech: "技术", software: "软件", hardware: "硬件", game: "游戏", games: "游戏",
    gaming: "游戏", esports: "电竞", music: "音乐", song: "音乐", songs: "音乐",
    sing: "唱歌", singing: "唱歌", band: "乐队", concert: "演出", study: "学习",
    studying: "学习", learn: "学习", learning: "学习", school: "校园", college: "校园",
    university: "校园", class: "课程", course: "课程", exam: "考试", exams: "考试",
    homework: "作业", reading: "阅读", book: "阅读", books: "阅读", novel: "小说",
    sleep: "睡眠", sleeping: "睡眠", rest: "休息", nap: "午休", dream: "梦境",
    dreams: "梦境", night: "深夜", midnight: "深夜", health: "健康", medical: "健康",
    medicine: "用药", hospital: "就医", fitness: "健身", exercise: "运动", workout: "运动",
    sport: "运动", sports: "运动", running: "跑步", travel: "旅行", trip: "出游",
    trips: "出游", vacation: "假期", holiday: "假期", holidays: "假期", outing: "出游",
    movie: "电影", movies: "电影", film: "电影", films: "电影", cinema: "观影",
    drama: "剧集", series: "剧集", video: "视频", videos: "视频", show: "节目",
    anime: "动漫", manga: "漫画", comic: "漫画", comics: "漫画", acg: "二次元",
    cosplay: "漫展", daily: "日常", life: "生活", lifestyle: "生活", routine: "日常",
    everyday: "日常", living: "生活", family: "家庭", home: "居家", house: "居家",
    friends: "朋友", social: "社交", party: "聚会", pet: "宠物", pets: "宠物",
    cat: "猫咪", cats: "猫咪", dog: "小狗", dogs: "小狗", shopping: "购物",
    shop: "购物", fashion: "穿搭", clothes: "穿搭", clothing: "穿搭", beauty: "美妆",
    makeup: "美妆", art: "艺术", draw: "绘画", drawing: "绘画", paint: "绘画",
    painting: "绘画", photo: "摄影", photos: "摄影", photography: "摄影", design: "设计",
    craft: "手作", weather: "天气", season: "季节", rain: "雨天", snow: "雪景",
    flower: "花卉", nature: "自然", hobby: "爱好", hobbies: "爱好", interest: "兴趣",
    interests: "兴趣", finance: "理财", money: "财务", budget: "预算", plan: "计划",
    plans: "计划", planning: "计划", goal: "目标", goals: "目标", todo: "待办",
    reminder: "提醒", milestone: "纪念", birthday: "生日", festival: "节日",
    boundary: "边界", boundaries: "边界", privacy: "隐私", safety: "安全", trust: "信任",
    care: "关心", comfort: "安慰", support: "支持", warmth: "温暖", conflict: "分歧",
    apology: "致歉", gratitude: "感谢", chat: "闲聊", chats: "闲聊", emotion: "情绪",
    mood: "心情", feeling: "感受", relationship: "关系", commitment: "约定",
    commitments: "约定", preference: "偏好", preferences: "偏好", habit: "习惯",
    habits: "习惯", schedule: "日程",
  };

  const TEMPLATE_NOISE_SEGMENTS = new Set([
    "主动向", "主动", "发送", "发送了", "分享", "分享了", "近况", "日常",
    "私聊中", "群聊里", "群聊中", "私聊里", "提到", "进行", "表示", "认为",
    "觉得", "时候", "一些", "什么", "今天", "昨天", "凌晨", "上午", "下午",
    "晚上", "对话", "聊天", "消息", "记录", "回复", "询问",
  ]);

  function hasCjkChars(str) {
    return /[\u4e00-\u9fff]/.test(String(str || ""));
  }

  function restoreSlicedPersonName(tok, knownNames) {
    if (!tok || !knownNames || !knownNames.length || tok.length !== 2 || !hasCjkChars(tok)) return tok;
    if (knownNames.includes(tok)) return tok;
    const pref = knownNames.filter((n) => n.length >= 3 && n.startsWith(tok));
    if (pref.length === 1) return pref[0];
    const suff = knownNames.filter((n) => n.length >= 3 && n.endsWith(tok));
    if (suff.length === 1) return suff[0];
    return tok;
  }

  function formatAtlasClusterLabel(rawLabel, fallback, personDict) {
    const fb = String(fallback || "日常交流星团");
    const raw = String(rawLabel || "").trim();
    if (!raw) return fb;
    const parts = raw.split(/\s*[·•|/]\s*/).map((s) => s.trim()).filter(Boolean);
    if (!parts.length) return fb;
    const knownNames = Array.isArray(personDict)
      ? personDict
          .map((p) => (typeof p === "string" ? p : (p && p.name) || "").trim())
          .filter((nm) => nm.length >= 2 && !/^\d{4,}$/.test(nm))
      : [];
    const out = [];
    for (let i = 0; i < parts.length; i += 1) {
      let tok = parts[i];
      if (/^[A-Za-z0-9_-]+$/.test(tok)) {
        const mapped = ENGLISH_CLUSTER_TOKEN_ZH[tok.toLowerCase()];
        if (mapped) tok = mapped;
      } else {
        if (TEMPLATE_NOISE_SEGMENTS.has(tok)) continue;
        if (knownNames.length) tok = restoreSlicedPersonName(tok, knownNames);
      }
      if (out.some((prev) => prev.includes(tok) || tok.includes(prev))) continue;
      out.push(tok);
    }
    if (!out.length) return fb;
    const cjkParts = out.filter((p) => hasCjkChars(p));
    let finalParts = out;
    if (cjkParts.length) {
      const filtered = out.filter((p) => hasCjkChars(p) || (p.length >= 2 && /[A-Z]/.test(p)));
      finalParts = filtered.length ? filtered : cjkParts;
    }
    return finalParts.slice(0, 2).join(" · ");
  }

  /**
   * Deduplicate ambient (unselected) graph labels by normalized label string so
   * identical names never float 4-5x around the viewport; keeps highest-priority hub.
   */
  function deduplicateAmbientLabels(candidates) {
    if (!Array.isArray(candidates) || !candidates.length) return [];
    const sorted = candidates.slice().sort((a, b) => (b.priority || 0) - (a.priority || 0));
    const seen = new Set();
    const out = [];
    for (let i = 0; i < sorted.length; i += 1) {
      const c = sorted[i];
      if (c.kind === "focus" || c.kind === "neighbor") {
        out.push(c);
        continue;
      }
      const key = String(c.text || "").replace(/[…\s·•]+$/g, "").trim().toLowerCase();
      if (!key) continue;
      if (seen.has(key)) continue;
      seen.add(key);
      out.push(c);
    }
    return out;
  }

  /**
   * Compute initial safe-zone camera fit keeping ALL rendered points & clusters cleanly
   * framed inside HUD margins (desktop: top >=78px, bottom >=64px, sides >=28px) with zero clipping.
   */
  function computeSafeFitCamera(xs, ys, w, h, viewMode) {
    const width = Math.max(240, Number(w) || 1280);
    const height = Math.max(200, Number(h) || 720);
    const topPad = width < 768 ? 64 : 80;
    const bottomPad = width < 768 ? 58 : 66;
    const sidePad = width < 768 ? 22 : 30;
    const safeW = Math.max(120, width - sidePad * 2);
    const safeH = Math.max(120, height - topPad - bottomPad);
    const vFactor = viewMode === "graph" ? 0.44 : 0.40;
    const baseUnit = Math.min(width, height) * vFactor;
    if (!xs || !ys || !xs.length || baseUnit <= 0) {
      return { x: 0, y: 0, zoom: 1.0 };
    }
    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity, valid = 0;
    const n = Math.min(xs.length, ys.length);
    for (let i = 0; i < n; i += 1) {
      const vx = xs[i], vy = ys[i];
      if (!Number.isFinite(vx) || !Number.isFinite(vy)) continue;
      if (Math.abs(vx) > 12 || Math.abs(vy) > 12) continue;
      if (vx < minX) minX = vx;
      if (vx > maxX) maxX = vx;
      if (vy < minY) minY = vy;
      if (vy > maxY) maxY = vy;
      valid += 1;
    }
    if (valid < 2 || !Number.isFinite(minX) || !Number.isFinite(minY)) {
      return { x: 0, y: 0, zoom: 1.0 };
    }
    const spanX = Math.max(0.24, maxX - minX);
    const spanY = Math.max(0.24, maxY - minY);
    const midX = (minX + maxX) * 0.5;
    const midY = (minY + maxY) * 0.5;
    const zoomX = (safeW * 0.94) / (spanX * baseUnit);
    const zoomY = (safeH * 0.94) / (spanY * baseUnit);
    const zoom = clamp(Math.min(zoomX, zoomY), 0.45, 1.32);
    // Center bounding box vertically inside [topPad .. height - bottomPad] so top/bottom clusters NEVER clip!
    const targetScreenY = topPad + safeH * 0.5;
    const dyPx = targetScreenY - height * 0.5;
    const camY = midY - dyPx / (baseUnit * zoom);
    return { x: midX, y: camY, zoom };
  }

  /**
   * Place observatory cartography cluster labels on the clear outer shoulder of each
   * galaxy rather than covering its luminous core, respecting top/bottom HUD clearance.
   */
  function computeClusterShoulderAnchor(cl, w, h, worldToScreenFn) {
    const [cx, cy, scale] = worldToScreenFn(cl.cx, cl.cy, w, h);
    const radPx = clamp((cl.radius || 0.22) * scale * 0.72, 20, 74);
    const topSafe = w < 768 ? 68 : 84;
    const bottomSafe = w < 768 ? 60 : 72;
    const dx = cx - w * 0.5;
    const dy = cy - h * 0.5;
    const d = Math.hypot(dx, dy);
    let ox = 0, oy = -radPx;
    if (d > 24) {
      const ux = dx / d, uy = dy / d;
      ox = ux * radPx * 0.62;
      oy = uy * radPx * 0.68 - 10;
    }
    // If cluster sits near top HUD bar, drop label gracefully below its lower shoulder instead of colliding with search bar
    if (cy + oy < topSafe + 6 && cy < topSafe + 56) {
      oy = Math.max(24, Math.min(radPx * 0.65, 48));
    }
    return {
      sx: clamp(cx + ox, 66, Math.max(66, w - 66)),
      sy: clamp(cy + oy, topSafe, Math.max(topSafe, h - bottomSafe)),
    };
  }

  /**
   * Compute a curved quadratic Bezier control point for astronomical star-lane
   * bundling: bows gracefully around the galactic center and pulls parallel
   * sibling links toward their shared inter-cluster corridor.
   */
  function computeBundledArcControl(x1, y1, x2, y2, options) {
    const o = options || {};
    const dx = x2 - x1;
    const dy = y2 - y1;
    const dist = Math.hypot(dx, dy) || 1;
    const mx = (x1 + x2) * 0.5;
    const my = (y1 + y2) * 0.5;
    let nx = -dy / dist;
    let ny = dx / dist;

    // Orient arc normal gently around the galactic center so inter-cluster lanes bow outward
    if (Number.isFinite(o.gx) && Number.isFinite(o.gy)) {
      const rx = mx - o.gx;
      const ry = my - o.gy;
      const rLen = Math.hypot(rx, ry);
      if (rLen > 1e-4) {
        const dot = rx * nx + ry * ny;
        if (dot < -1e-4) {
          nx = -nx;
          ny = -ny;
        } else if (Math.abs(dot) <= 1e-4 && (o.sign || 1) < 0) {
          nx = -nx;
          ny = -ny;
        }
      } else if ((o.sign || 1) < 0) {
        nx = -nx;
        ny = -ny;
      }
    } else if ((o.sign || 1) < 0) {
      nx = -nx;
      ny = -ny;
    }

    const bendRatio = Number.isFinite(o.bendRatio) ? o.bendRatio : 0.19;
    const minBow = Number.isFinite(o.minBow) ? o.minBow : 8;
    const maxBow = Number.isFinite(o.maxBow) ? o.maxBow : 76;
    const strandOffset = Number.isFinite(o.strandOffset) ? o.strandOffset : 0;
    const bow = clamp(dist * bendRatio, Math.min(minBow, dist * 0.35), maxBow) + strandOffset;

    let bx = mx;
    let by = my;
    const bundleFactor = clamp(Number.isFinite(o.bundleFactor) ? o.bundleFactor : 0, 0, 0.65);
    if (bundleFactor > 0 && Number.isFinite(o.guideX) && Number.isFinite(o.guideY)) {
      bx = mx + (o.guideX - mx) * bundleFactor;
      by = my + (o.guideY - my) * bundleFactor;
    }
    const cx = bx + nx * bow;
    const cy = by + ny * bow;
    return {
      cx,
      cy,
      midX: (x1 + 2 * cx + x2) * 0.25,
      midY: (y1 + 2 * cy + y2) * 0.25,
      dist,
    };
  }

  function evalQuadBezier(x1, y1, cx, cy, x2, y2, t) {
    const u = clamp(t, 0, 1);
    const inv = 1 - u;
    const x = inv * inv * x1 + 2 * inv * u * cx + u * u * x2;
    const y = inv * inv * y1 + 2 * inv * u * cy + u * u * y2;
    const dtx = 2 * inv * (cx - x1) + 2 * u * (x2 - cx);
    const dty = 2 * inv * (cy - y1) + 2 * u * (y2 - cy);
    const dLen = Math.hypot(dtx, dty) || 1;
    return { x, y, tx: dtx / dLen, ty: dty / dLen };
  }

  /**
   * Calibrated edge opacity and line-width bounds for both Dark (深空) and Light (浅幕)
   * across idle bridges, intra-cluster ribs, secondary threads, and focused bloom rays.
   */
  function computeEdgeVisualStyle(kind, weight, isLight, edgeStyle, brightness) {
    const w = clamp(Number.isFinite(weight) ? weight : 0.5, 0, 1);
    const style = normalizeEdgeStyle(edgeStyle);
    const bri = clampEdgeBrightness(brightness);
    const isCrisp = style === "crisp";

    if (kind === "focus") {
      const coreAlpha = clamp((isLight ? 0.78 + w * 0.18 : 0.76 + w * 0.21) * Math.min(1.15, 0.85 + bri * 0.15), 0.75, 0.98);
      const glowAlpha = clamp((isLight ? 0.12 + w * 0.08 : 0.16 + w * 0.12) * Math.min(1.25, bri), 0.08, 0.30);
      const coreWidth = clamp((isLight ? 1.05 + w * 0.65 : 1.00 + w * 0.75), 0.95, 1.75);
      const glowWidth = clamp(coreWidth * (isLight ? 2.1 : 2.4), 2.2, 4.2);
      return { coreAlpha, glowAlpha, coreWidth, glowWidth };
    }
    if (kind === "bridge") {
      if (isCrisp) {
        const baseA = isLight ? (0.30 + w * 0.16) : (0.38 + w * 0.20);
        const baseGlow = isLight ? (0.04 + w * 0.03) : (0.06 + w * 0.04);
        const baseW = isLight ? (0.90 + w * 0.44) : (1.02 + w * 0.50);
        const coreAlpha = clamp(baseA * bri, 0.22, isLight ? 0.54 : 0.68);
        const glowAlpha = clamp(baseGlow * bri, 0.03, isLight ? 0.10 : 0.14);
        const coreWidth = clamp(baseW, 0.85, isLight ? 1.42 : 1.62);
        const glowWidth = clamp(coreWidth * (isLight ? 1.85 : 2.1), 1.8, 3.2);
        return { coreAlpha, glowAlpha, coreWidth, glowWidth };
      }
      const baseA = isLight ? (0.12 + w * 0.12) : (0.11 + w * 0.13);
      const baseGlow = isLight ? (0.02 + w * 0.022) : (0.022 + w * 0.026);
      const baseW = isLight ? (0.58 + w * 0.44) : (0.56 + w * 0.48);
      const coreAlpha = clamp(baseA * bri, 0.10, isLight ? 0.32 : 0.34);
      const glowAlpha = clamp(baseGlow * bri, 0.018, isLight ? 0.06 : 0.07);
      const coreWidth = clamp(baseW, 0.55, 1.12);
      const glowWidth = clamp(coreWidth * (isLight ? 1.9 : 2.15), 1.3, 2.6);
      return { coreAlpha, glowAlpha, coreWidth, glowWidth };
    }
    if (kind === "rib") {
      if (isCrisp) {
        const baseA = isLight ? (0.16 + w * 0.10) : (0.22 + w * 0.14);
        const baseGlow = isLight ? (0.02 + w * 0.02) : (0.03 + w * 0.03);
        const baseW = isLight ? (0.56 + w * 0.28) : (0.62 + w * 0.32);
        const coreAlpha = clamp(baseA * bri, 0.12, isLight ? 0.34 : 0.46);
        const glowAlpha = clamp(baseGlow * bri, 0.015, isLight ? 0.06 : 0.09);
        const coreWidth = clamp(baseW, 0.50, 0.98);
        const glowWidth = clamp(coreWidth * 1.9, 1.1, 2.0);
        return { coreAlpha, glowAlpha, coreWidth, glowWidth };
      }
      const baseA = isLight ? (0.09 + w * 0.08) : (0.09 + w * 0.09);
      const baseGlow = isLight ? (0.012 + w * 0.014) : (0.015 + w * 0.018);
      const baseW = isLight ? (0.42 + w * 0.22) : (0.38 + w * 0.24);
      const coreAlpha = clamp(baseA * bri, 0.06, 0.24);
      const glowAlpha = clamp(baseGlow * bri, 0.01, 0.05);
      const coreWidth = clamp(baseW, 0.38, 0.72);
      const glowWidth = clamp(coreWidth * 1.85, 0.9, 1.5);
      return { coreAlpha, glowAlpha, coreWidth, glowWidth };
    }
    // secondary / ambient whisper hairline
    const baseA = isCrisp ? (isLight ? 0.14 + w * 0.10 : 0.18 + w * 0.12) : (isLight ? 0.10 + w * 0.08 : 0.10 + w * 0.09);
    const coreAlpha = clamp(baseA * bri, 0.05, isCrisp ? 0.36 : 0.26);
    const coreWidth = clamp((isLight ? 0.42 + w * 0.18 : 0.40 + w * 0.20) * (isCrisp ? 1.18 : 1.0), 0.35, 0.78);
    return { coreAlpha, glowAlpha: 0, coreWidth, glowWidth: 0 };
  }

  /**
   * Precompute hierarchical constellation topology once per vector-space hydration
   * (scans ALL knn_links so tail-appended inter-cluster bridges are NEVER truncated!).
   */
  function buildVectorEdgeTopology(vs) {
    const empty = {
      gx: 0,
      gy: 0,
      gz: 0,
      clusterMap: new Map(),
      bridges: [],
      bridgesByCluster: new Map(),
      ribsByCluster: new Map(),
      extraRibsByCluster: new Map(),
      totalRibs: 0,
    };
    if (!vs || !vs.count || !vs.columns) return empty;
    const cols = vs.columns;
    const xs = cols.x || [];
    const ys = cols.y || [];
    const zs = cols.z || [];
    const cs = cols.c || [];
    const n = vs.count;
    const clusters = Array.isArray(vs.clusters) ? vs.clusters : [];
    const clusterMap = new Map();
    let gx = 0, gy = 0, gz = 0, gWeight = 0;

    for (let i = 0; i < clusters.length; i += 1) {
      const cl = clusters[i];
      if (!cl) continue;
      clusterMap.set(cl.id, cl);
      const w = Math.max(1, cl.count || 1);
      gx += (cl.cx || 0) * w;
      gy += (cl.cy || 0) * w;
      gz += (cl.cz || 0) * w;
      gWeight += w;
    }
    if (gWeight > 0) {
      gx /= gWeight;
      gy /= gWeight;
      gz /= gWeight;
    } else if (n > 0) {
      const stride = Math.max(1, Math.floor(n / 400));
      let cnt = 0;
      for (let i = 0; i < n; i += stride) {
        gx += xs[i] || 0;
        gy += ys[i] || 0;
        gz += zs[i] || 0;
        cnt += 1;
      }
      if (cnt > 0) {
        gx /= cnt;
        gy /= cnt;
        gz /= cnt;
      }
    }

    const links = Array.isArray(vs.knn_links) ? vs.knn_links : [];
    const bridgeAgg = new Map();
    const intraRawByCluster = new Map();

    for (let i = 0; i < links.length; i += 1) {
      const l = links[i];
      if (!l || l.length < 2) continue;
      const a = l[0];
      const b = l[1];
      if (a < 0 || b < 0 || a >= n || b >= n || a === b) continue;
      const sim = Number.isFinite(l[2]) ? Number(l[2]) : 0.5;
      const ca = cs[a];
      const cb = cs[b];
      if (ca !== undefined && cb !== undefined && ca !== cb) {
        const lo = ca < cb ? ca : cb;
        const hi = ca < cb ? cb : ca;
        const key = lo + ":" + hi;
        let agg = bridgeAgg.get(key);
        if (!agg) {
          agg = { ca: lo, cb: hi, count: 0, maxSim: 0, sumSim: 0, strands: [] };
          bridgeAgg.set(key, agg);
        }
        agg.count += 1;
        agg.sumSim += sim;
        if (sim > agg.maxSim) agg.maxSim = sim;
        const u = ca === lo ? a : b;
        const v = ca === lo ? b : a;
        if (agg.strands.length < 3) {
          agg.strands.push([u, v, sim]);
          agg.strands.sort((p, q) => q[2] - p[2]);
        } else if (sim > agg.strands[2][2]) {
          agg.strands[2] = [u, v, sim];
          agg.strands.sort((p, q) => q[2] - p[2]);
        }
      } else {
        const cid = ca !== undefined ? ca : 0;
        let arr = intraRawByCluster.get(cid);
        if (!arr) {
          arr = [];
          intraRawByCluster.set(cid, arr);
        }
        arr.push([a, b, sim]);
      }
    }

    // Rank inter-cluster semantic bridges by combined semantic similarity + cross-cluster traffic
    const rawBridges = Array.from(bridgeAgg.values());
    for (let i = 0; i < rawBridges.length; i += 1) {
      const br = rawBridges[i];
      br.rawScore = br.maxSim * 0.68 + Math.min(1, Math.log2(1 + br.count) / 4.2) * 0.32;
    }
    rawBridges.sort((u, v) => v.rawScore - u.rawScore || v.count - u.count || u.ca - v.ca);

    const maxBridges = Math.min(44, Math.max(18, clusters.length * 3));
    const keptBridges = rawBridges.slice(0, maxBridges);

    // Guarantee every isolated cluster with >= 3 stars gets at least 1 subtle nearest-neighbor bridge
    if (clusters.length >= 2) {
      const connected = new Set();
      for (let i = 0; i < keptBridges.length; i += 1) {
        connected.add(keptBridges[i].ca);
        connected.add(keptBridges[i].cb);
      }
      const repByCluster = new Map();
      for (let i = 0; i < n; i += 1) {
        const cid = cs[i];
        const cl = clusterMap.get(cid);
        if (!cl) continue;
        const d2 = (xs[i] - (cl.cx || 0)) ** 2 + (ys[i] - (cl.cy || 0)) ** 2;
        const prev = repByCluster.get(cid);
        if (!prev || d2 < prev.d2) repByCluster.set(cid, { idx: i, d2 });
      }
      for (let i = 0; i < clusters.length; i += 1) {
        const cl = clusters[i];
        if (!cl || connected.has(cl.id) || (cl.count || 0) < 2) continue;
        let bestNbr = null;
        let bestD = Infinity;
        for (let j = 0; j < clusters.length; j += 1) {
          const other = clusters[j];
          if (!other || other.id === cl.id || (other.count || 0) < 2) continue;
          const d = Math.hypot((cl.cx || 0) - (other.cx || 0), (cl.cy || 0) - (other.cy || 0));
          if (d < bestD) {
            bestD = d;
            bestNbr = other;
          }
        }
        if (bestNbr) {
          const lo = Math.min(cl.id, bestNbr.id);
          const hi = Math.max(cl.id, bestNbr.id);
          const rA = repByCluster.get(lo);
          const rB = repByCluster.get(hi);
          if (rA && rB) {
            keptBridges.push({
              ca: lo,
              cb: hi,
              count: 1,
              maxSim: 0.34,
              rawScore: 0.32,
              strands: [[rA.idx, rB.idx, 0.34]],
              synthetic: true,
            });
            connected.add(lo);
            connected.add(hi);
          }
        }
      }
    }

    const topScore = keptBridges.length ? Math.max(0.35, keptBridges[0].rawScore) : 1;
    const minScore = keptBridges.length ? keptBridges[keptBridges.length - 1].rawScore : 0;
    const scoreSpan = Math.max(0.08, topScore - minScore);
    const bridges = [];
    const bridgesByCluster = new Map();

    for (let i = 0; i < keptBridges.length; i += 1) {
      const br = keptBridges[i];
      const normW = br.synthetic
        ? 0.24
        : clamp(0.26 + ((br.rawScore - minScore) / scoreSpan) * 0.74, 0.24, 1.0);
      const clA = clusterMap.get(br.ca);
      const clB = clusterMap.get(br.cb);
      const primaryPair = br.strands[0];
      const item = {
        id: br.ca + ":" + br.cb,
        ca: br.ca,
        cb: br.cb,
        a: primaryPair[0],
        b: primaryPair[1],
        sim: br.maxSim,
        pairCount: br.count,
        weight: normW,
        isPrimary: i < 24 && !br.synthetic,
        strands: br.strands,
        synthetic: Boolean(br.synthetic),
        guideWx: clA && clB ? ((clA.cx || 0) + (clB.cx || 0)) * 0.5 : (xs[primaryPair[0]] + xs[primaryPair[1]]) * 0.5,
        guideWy: clA && clB ? ((clA.cy || 0) + (clB.cy || 0)) * 0.5 : (ys[primaryPair[0]] + ys[primaryPair[1]]) * 0.5,
        guideWz: clA && clB ? ((clA.cz || 0) + (clB.cz || 0)) * 0.5 : ((zs[primaryPair[0]] || 0) + (zs[primaryPair[1]] || 0)) * 0.5,
      };
      const bIdx = bridges.length;
      bridges.push(item);
      if (!bridgesByCluster.has(br.ca)) bridgesByCluster.set(br.ca, []);
      if (!bridgesByCluster.has(br.cb)) bridgesByCluster.set(br.cb, []);
      bridgesByCluster.get(br.ca).push(bIdx);
      bridgesByCluster.get(br.cb).push(bIdx);
    }

    // Stratified Intra-Cluster Constellation Ribs: balanced skeleton across EVERY cluster!
    const ribsByCluster = new Map();
    const extraRibsByCluster = new Map();
    let totalRibs = 0;

    for (const [cid, list] of intraRawByCluster.entries()) {
      const cl = clusterMap.get(cid);
      const rad = Math.max(0.08, (cl && cl.radius) || 0.18);
      const clCount = (cl && cl.count) || Math.max(10, list.length);
      const primaryQuota = clamp(Math.round(Math.sqrt(clCount) * 1.25), 8, 26);
      const extraQuota = Math.min(42, Math.round(primaryQuota * 1.6));

      const scored = [];
      for (let i = 0; i < list.length; i += 1) {
        const [a, b, sim] = list[i];
        const d = Math.hypot((xs[a] || 0) - (xs[b] || 0), (ys[a] || 0) - (ys[b] || 0));
        if (d < 0.008) continue;
        // Favor readable constellation spans (18%..125% of cluster radius) + strong semantic similarity
        const spanFit = 1 - Math.abs(clamp(d / rad, 0.05, 1.8) - 0.52) * 0.52;
        scored.push([a, b, sim, sim * 0.68 + clamp(spanFit, 0.15, 1.0) * 0.32]);
      }
      scored.sort((u, v) => v[3] - u[3]);

      const deg = new Map();
      const prim = [];
      const extra = [];
      for (let i = 0; i < scored.length; i += 1) {
        const [a, b, sim] = scored[i];
        const da = deg.get(a) || 0;
        const db = deg.get(b) || 0;
        if (prim.length < primaryQuota && da < 3 && db < 3) {
          prim.push([a, b, sim]);
          deg.set(a, da + 1);
          deg.set(b, db + 1);
        } else if (extra.length < extraQuota) {
          extra.push([a, b, sim]);
        }
        if (prim.length >= primaryQuota && extra.length >= extraQuota) break;
      }
      // If low-degree constraint left primary underfilled, top up cleanly
      if (prim.length < primaryQuota && extra.length > 0) {
        const need = Math.min(primaryQuota - prim.length, extra.length);
        for (let k = 0; k < need; k += 1) prim.push(extra.shift());
      }
      if (prim.length > 0) {
        ribsByCluster.set(cid, prim);
        totalRibs += prim.length;
      }
      if (extra.length > 0) extraRibsByCluster.set(cid, extra);
    }

    return {
      gx,
      gy,
      gz,
      clusterMap,
      bridges,
      bridgesByCluster,
      ribsByCluster,
      extraRibsByCluster,
      totalRibs,
    };
  }

  /**
   * Classify a Graph-mode relationship edge for clean semantic styling & source->target gradients.
   */
  function classifyGraphEdgeStyle(edge, srcNode, tgtNode, tokens) {
    const t = tokens || {};
    const rel = String((edge && edge.relation_type) || "").toLowerCase();
    const sType = (srcNode && srcNode.node_type) || "topic";
    const tType = (tgtNode && tgtNode.node_type) || "topic";
    const isDust = sType === "memory" || sType === "cue" || tType === "memory" || tType === "cue";
    const srcRgb = resolveGraphNodeColor(sType, t, srcNode && srcNode.person_weight);
    const tgtRgb = resolveGraphNodeColor(tType, t, tgtNode && tgtNode.person_weight);
    const rawW = Number((edge && edge.weight) || 1);
    const normW = clamp(Math.log2(1 + Math.max(0, rawW)) / 3.6, 0.12, 1.0);

    let category = "topic";
    let dashed = false;
    if (sType === "cue" || tType === "cue" || rel.includes("cue")) {
      category = "cue";
      dashed = true;
    } else if (isDust) {
      category = "memory";
    } else if (
      rel.includes("rel") ||
      rel.includes("know") ||
      rel.includes("friend") ||
      rel.includes("partner") ||
      rel.includes("interact") ||
      (sType === "person" && tType === "person") ||
      (sType === "bot" && tType === "person") ||
      (sType === "person" && tType === "bot")
    ) {
      category = "relation";
    } else if (
      rel.includes("group") ||
      rel.includes("member") ||
      rel.includes("belong") ||
      sType === "group" ||
      tType === "group" ||
      sType === "window" ||
      tType === "window"
    ) {
      category = "group";
    }
    return {
      category,
      dashed,
      srcRgb,
      tgtRgb,
      weight: normW,
      isDust,
    };
  }

  /**
   * Fast iterative 2D AABB repulsion pass for cluster pill labels so adjacent
   * cluster titles (e.g. dense sibling clusters) smoothly separate and NEVER collide!
   */
  function relaxClusterLabelPositions(labels, viewport, options) {
    const list = Array.isArray(labels) ? labels : [];
    if (list.length <= 1) return list.map((it) => Object.assign({}, it));
    const vp = viewport || {};
    const w = Math.max(200, Number(vp.w) || 1280);
    const h = Math.max(200, Number(vp.h) || 720);
    const leftPad = Number.isFinite(vp.leftPad) ? vp.leftPad : 14;
    const rightPad = Number.isFinite(vp.rightPad) ? vp.rightPad : 14;
    const topSafe = Number.isFinite(vp.topSafe) ? vp.topSafe : (w < 768 ? 68 : 74);
    const bottomSafe = Number.isFinite(vp.bottomSafe) ? vp.bottomSafe : (w < 768 ? 60 : 66);
    const o = options || {};
    const padX = Number.isFinite(o.padX) ? o.padX : 12;
    const padY = Number.isFinite(o.padY) ? o.padY : 8;
    const iterations = Number.isFinite(o.iterations) ? o.iterations : 36;
    const springK = Number.isFinite(o.springK) ? o.springK : 0.06;

    const nodes = list.map((it, idx) => {
      const pw = Math.max(36, Number(it.width) || 88);
      const ph = Math.max(16, Number(it.height) || 21);
      const ax = clamp(Number(it.sx) || w * 0.5, leftPad + pw * 0.5, Math.max(leftPad + pw * 0.5, w - rightPad - pw * 0.5));
      const ay = clamp(Number(it.sy) || h * 0.5, topSafe + ph, Math.max(topSafe + ph, h - bottomSafe));
      return Object.assign({}, it, {
        _idx: idx,
        width: pw,
        height: ph,
        anchorX: Number.isFinite(it.anchorX) ? it.anchorX : ax,
        anchorY: Number.isFinite(it.anchorY) ? it.anchorY : ay,
        sx: ax,
        sy: ay,
      });
    });

    const clampNode = (nd) => {
      const halfW = nd.width * 0.5;
      nd.sx = clamp(nd.sx, leftPad + halfW, Math.max(leftPad + halfW, w - rightPad - halfW));
      nd.sy = clamp(nd.sy, topSafe + nd.height, Math.max(topSafe + nd.height, h - bottomSafe));
    };

    for (let iter = 0; iter < iterations; iter += 1) {
      let movedAny = false;
      for (let i = 0; i < nodes.length; i += 1) {
        const a = nodes[i];
        const aCy = a.sy - a.height * 0.5;
        for (let j = i + 1; j < nodes.length; j += 1) {
          const b = nodes[j];
          const bCy = b.sy - b.height * 0.5;
          const dx = b.sx - a.sx;
          const dy = bCy - aCy;
          const reqX = (a.width + b.width) * 0.5 + padX;
          const reqY = (a.height + b.height) * 0.5 + padY;
          const ox = reqX - Math.abs(dx);
          const oy = reqY - Math.abs(dy);
          if (ox <= 0 || oy <= 0) continue;

          movedAny = true;
          const priA = Number(a.priority || 0);
          const priB = Number(b.priority || 0);
          const shareA = priA >= priB ? 0.38 : 0.62;
          const shareB = 1 - shareA;

          // Smooth continuous elliptical vector repulsion (ZERO 90-degree axis-flip jumps!)
          const nx = dx / Math.max(1, reqX);
          const ny = dy / Math.max(1, reqY);
          let ux, uy;
          if (Math.hypot(nx, ny) < 1e-4) {
            const ang = ((a._idx * 1.61803 + b._idx * 0.75487) % 1) * Math.PI * 2;
            ux = Math.cos(ang) * 0.55;
            uy = Math.sin(ang) * 1.15;
          } else {
            const bx = nx;
            const by = ny * 1.48;
            const bl = Math.hypot(bx, by) || 1;
            ux = bx / bl;
            uy = by / bl;
          }
          const pushMag = Math.min(ox, oy) * 0.58 + 0.55;
          const stepX = ux * Math.min(ox * 0.68 + 0.4, pushMag * 1.38);
          const stepY = uy * Math.min(oy * 0.68 + 0.4, pushMag * 1.28);
          a.sx -= stepX * shareA;
          a.sy -= stepY * shareA;
          b.sx += stepX * shareB;
          b.sy += stepY * shareB;
          clampNode(a);
          clampNode(b);
        }
      }
      // Mild spring tether toward home cluster shoulder during early iterations
      if (iter < iterations - 12 && springK > 0) {
        const decay = springK * (1 - iter / iterations);
        for (let i = 0; i < nodes.length; i += 1) {
          const nd = nodes[i];
          const prevX = nd.sx;
          const prevY = nd.sy;
          nd.sx += (nd.anchorX - nd.sx) * decay;
          nd.sy += (nd.anchorY - nd.sy) * decay;
          clampNode(nd);
          // Revert spring step if it re-introduces an overlap
          let hit = false;
          const nCy = nd.sy - nd.height * 0.5;
          for (let j = 0; j < nodes.length; j += 1) {
            if (j === i) continue;
            const o2 = nodes[j];
            const oCy = o2.sy - o2.height * 0.5;
            if (
              Math.abs(nd.sx - o2.sx) < (nd.width + o2.width) * 0.5 + padX * 0.8 &&
              Math.abs(nCy - oCy) < (nd.height + o2.height) * 0.5 + padY * 0.8
            ) {
              hit = true;
              break;
            }
          }
          if (hit) {
            nd.sx = prevX;
            nd.sy = prevY;
          }
        }
      }
      if (!movedAny) break;
    }

    return nodes.map((nd) => {
      delete nd._idx;
      return nd;
    });
  }

  /**
   * De-hairball Graph ambient edges:
   * - Sorts ALL candidate hub/dust edges by strength BEFORE truncating (reading optional `is_backbone` gracefully)
   * - Caps ambient edges per super-hub (Top 12-16 strongest backbone edges) so super-hubs never white-out
   * - Applies inverse-degree alpha attenuation 1 / sqrt(min(degA, degB))
   */
  function selectGraphAmbientEdges(edges, posMap, options) {
    const o = options || {};
    const t = o.tokens || readThemeTokens(null, "dark");
    const isCrisp = o.edgeStyle === "crisp";
    const isEco = o.perfTier === "eco";
    const isDense = Boolean(o.isDense);
    const maxPerHub = Number.isFinite(o.maxPerHub) ? o.maxPerHub : (isEco ? 12 : (isCrisp ? 16 : 14));
    const maxHubEdges = Number.isFinite(o.maxHubEdges) ? o.maxHubEdges : (isDense ? 900 : 650);
    const maxDustEdges = Number.isFinite(o.maxDustEdges) ? o.maxDustEdges : (isCrisp ? (isDense ? 960 : 640) : (isDense ? 360 : 280));
    const maxCueEdges = 240;

    const degMap = new Map();
    for (let i = 0; i < edges.length; i += 1) {
      const e = edges[i];
      if (!posMap.has(e.source) || !posMap.has(e.target)) continue;
      degMap.set(e.source, (degMap.get(e.source) || 0) + 1);
      degMap.set(e.target, (degMap.get(e.target) || 0) + 1);
    }

    const hubCands = [];
    const dustCands = [];
    const cueCands = [];

    for (let i = 0; i < edges.length; i += 1) {
      const edge = edges[i];
      const a = posMap.get(edge.source);
      const b = posMap.get(edge.target);
      if (!a || !b) continue;
      const info = classifyGraphEdgeStyle(edge, a.node, b.node, t);
      const degA = Math.max(1, degMap.get(edge.source) || 0, Number(a.node && a.node.degree) || 0);
      const degB = Math.max(1, degMap.get(edge.target) || 0, Number(b.node && b.node.degree) || 0);
      const minDeg = Math.min(degA, degB);
      const degAtten = clamp(1 / Math.sqrt(minDeg), 0.18, 1.0);
      const bbBoost = edge.is_backbone === true ? 1.55 : (edge.is_backbone === false ? -0.25 : 0);
      const catBoost = info.category === "relation" ? 0.38 : info.category === "group" ? 0.18 : 0;
      const rank = info.weight + bbBoost + catBoost;

      if (info.category === "cue") {
        cueCands.push({ edge, a, b, idx: i, info, rank, degAtten });
      } else if (info.isDust && a.node.community === b.node.community) {
        dustCands.push({ edge, a, b, idx: i, info, rank, degAtten });
      } else {
        hubCands.push({ edge, a, b, idx: i, info, rank, degAtten });
      }
    }

    // Sort ALL candidates BEFORE applying per-hub & total caps!
    hubCands.sort((u, v) => v.rank - u.rank);
    dustCands.sort((u, v) => v.rank - u.rank);
    cueCands.sort((u, v) => v.rank - u.rank);

    const hubCounts = new Map();
    const rankedHubArcs = [];
    for (let i = 0; i < hubCands.length && rankedHubArcs.length < maxHubEdges; i += 1) {
      const c = hubCands[i];
      const ca = hubCounts.get(c.edge.source) || 0;
      const cb = hubCounts.get(c.edge.target) || 0;
      if (ca >= maxPerHub || cb >= maxPerHub) continue;
      hubCounts.set(c.edge.source, ca + 1);
      hubCounts.set(c.edge.target, cb + 1);
      rankedHubArcs.push(c);
    }

    const dustHubCap = Math.max(4, Math.floor(maxPerHub * 0.55));
    const dustHubCounts = new Map();
    const dustArcs = [];
    for (let i = 0; i < dustCands.length && dustArcs.length < maxDustEdges; i += 1) {
      const c = dustCands[i];
      const ca = dustHubCounts.get(c.edge.source) || 0;
      const cb = dustHubCounts.get(c.edge.target) || 0;
      if (ca >= dustHubCap || cb >= dustHubCap) continue;
      dustHubCounts.set(c.edge.source, ca + 1);
      dustHubCounts.set(c.edge.target, cb + 1);
      dustArcs.push(c);
    }

    const cueArcs = cueCands.slice(0, maxCueEdges);
    return { rankedHubArcs, dustArcs, cueArcs, degMap };
  }

  function estimateLegendPillWidth(label, countText) {
    const lbl = String(label || "");
    let lblPx = 0;
    for (let i = 0; i < lbl.length; i += 1) {
      const code = lbl.charCodeAt(i);
      lblPx += code > 255 ? 11.4 : 6.4;
    }
    const cntPx = String(countText || "").length * 6.5;
    // 16px horizontal padding + 7px dot + 2*5px gaps + 4px safety
    return Math.ceil(lblPx + cntPx + 37);
  }

  /**
   * Pure single-row legend fitter: packs complete pills within availableWidth
   * without EVER producing a 2-row ragged orphan wrap.
   */
  function fitSingleRowLegendItems(items, availableWidth, options) {
    const list = Array.isArray(items) ? items : [];
    const o = options || {};
    const avail = Math.max(0, Number(availableWidth) || 0);
    const gap = Number.isFinite(o.gap) ? o.gap : 2;
    const moreBtnW = Number.isFinite(o.moreBtnWidth) ? o.moreBtnWidth : 58;
    const isolatedKey = String(o.isolatedKey || "");
    if (!list.length) {
      return { visible: [], overflowCount: 0, isolatedInOverflow: false, allItems: [] };
    }

    const widths = list.map((it) =>
      Number(it.measuredWidth) > 0
        ? Number(it.measuredWidth)
        : estimateLegendPillWidth(it.label, it.cntText || formatAtlasNumber(it.cnt))
    );

    // 1. Check if ALL items fit cleanly on ONE row with zero "+N" button needed
    const totalAllW = widths.reduce((acc, w, idx) => acc + w + (idx > 0 ? gap : 0), 0);
    if (totalAllW <= avail) {
      return { visible: list.slice(), overflowCount: 0, isolatedInOverflow: false, allItems: list };
    }

    // 2. Reserve space for the sleek "+N ▾" button and greedily pack complete chips
    const budget = Math.max(0, avail - moreBtnW - gap);
    const chosenIndices = [];
    let used = 0;

    // Prioritize an active isolated chip at slot 0 if it would otherwise be hidden
    const isoIdx = isolatedKey ? list.findIndex((it) => it.key === isolatedKey) : -1;
    if (isoIdx >= 0 && widths[isoIdx] <= budget) {
      chosenIndices.push(isoIdx);
      used = widths[isoIdx];
    }

    for (let i = 0; i < list.length; i += 1) {
      if (i === isoIdx && chosenIndices.length > 0 && chosenIndices[0] === isoIdx) continue;
      const addW = widths[i] + (chosenIndices.length > 0 ? gap : 0);
      if (used + addW <= budget) {
        chosenIndices.push(i);
        used += addW;
      } else {
        break;
      }
    }

    // Preserve natural descending-count order for non-isolated items (keeping isolated visible)
    const visible = chosenIndices.map((idx) => list[idx]);
    const visibleKeys = new Set(visible.map((it) => it.key));
    const overflowCount = Math.max(0, list.length - visible.length);
    const isolatedInOverflow = Boolean(isolatedKey && !visibleKeys.has(isolatedKey));
    return { visible, overflowCount, isolatedInOverflow, allItems: list };
  }

  /**
   * Monotonic volumetric radial opening for dense clusters (works on both fresh
   * builds and pre-existing schema_version=3 sidecar/IDB caches without mutating DB).
   * Preserves centroid, angular direction, rank order, and outer cluster boundary.
   */
  function openDenseClusterCoords(vs) {
    if (!vs || vs._denseOpened || vs.mode === "pca" || !vs.columns || !Array.isArray(vs.clusters)) return vs;
    const cols = vs.columns;
    const n = Number(vs.count || (cols.x && cols.x.length) || 0);
    if (n < 120 || !cols.x || !cols.y || !cols.c) {
      vs._denseOpened = true;
      return vs;
    }
    const xs = cols.x, ys = cols.y, zs = cols.z || new Float32Array(n), cs = cols.c;
    const byCid = new Map();
    for (let i = 0; i < n; i += 1) {
      const cid = cs[i];
      let arr = byCid.get(cid);
      if (!arr) { arr = []; byCid.set(cid, arr); }
      arr.push(i);
    }
    const golden = Math.PI * (3 - Math.sqrt(5));
    for (let ci = 0; ci < vs.clusters.length; ci += 1) {
      const cl = vs.clusters[ci];
      const members = byCid.get(cl.id);
      if (!members || members.length < 180) continue;
      const cx = Number(cl.cx || 0), cy = Number(cl.cy || 0), cz = Number(cl.cz || 0);
      const m = members.length;
      const dists = new Float32Array(m);
      for (let k = 0; k < m; k += 1) {
        const idx = members[k];
        dists[k] = Math.hypot(xs[idx] - cx, ys[idx] - cy, (zs[idx] || 0) - cz);
      }
      const sorted = Array.from(dists).sort((a, b) => a - b);
      const med = sorted[(m * 0.5) | 0] || 0;
      const p95 = sorted[Math.min(m - 1, (m * 0.95) | 0)] || 0;
      // Only open clusters whose inner core is noticeably squashed (median / p95 < 0.56)
      if (p95 <= 1e-4 || med / p95 >= 0.56) continue;
      const gamma = 0.72;
      for (let k = 0; k < m; k += 1) {
        const idx = members[k];
        const dx = xs[idx] - cx, dy = ys[idx] - cy, dz = (zs[idx] || 0) - cz;
        const r = dists[k];
        if (r < 0.0025) {
          // Deterministic golden-sphere micro-separation for coincident embeddings
          const t = (k + 0.5) / m;
          const phi = Math.acos(1 - 2 * ((k * 0.6180339887) % 1));
          const th = golden * k;
          const jr = Math.min(0.018, p95 * 0.06) * Math.sqrt(t);
          xs[idx] = cx + jr * Math.sin(phi) * Math.cos(th);
          ys[idx] = cy + jr * Math.sin(phi) * Math.sin(th);
          if (cols.z) zs[idx] = cz + jr * Math.cos(phi);
        } else {
          const normR = r / p95;
          const scale = normR <= 1 ? Math.pow(normR, gamma) / normR : 1;
          xs[idx] = cx + dx * scale;
          ys[idx] = cy + dy * scale;
          if (cols.z) zs[idx] = cz + dz * scale;
        }
      }
    }
    vs._denseOpened = true;
    return vs;
  }

  const PALETTE_ZH = {
    yuebai: "月白",
    tianqing: "天青",
    zhuyue: "竹月",
    haitianxia: "海天霞",
    canglv: "苍绿",
    songyan: "松烟",
    zheshi: "赭石",
    dingxiang: "丁香",
    yanzhi: "胭脂",
    qiuxiang: "秋香",
    shiqing: "石青",
    xuanqing: "玄青",
    jiangzi: "绛紫",
    yunfeng: "云峰",
  };

  function getHost() {
    return root.__MC_ATLAS_HOST__ || {};
  }

  function esc(val) {
    const h = getHost();
    if (typeof h.esc === "function") return h.esc(val);
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function easeOutCubic(t) {
    const inv = 1 - clamp(t, 0, 1);
    return 1 - inv * inv * inv;
  }

  const NARRATIVE_BOILERPLATE_RES = [
    /^(?:bot|机器人|助手)\s*主动(?:向|给|对)\s*[^:：，,\n]{1,32}?\s*(?:发送|发消息|发去|说|留言|表示|汇报|分享)(?:了|说|道)?\s*[:：]?\s*/iu,
    /^(?:bot|机器人|助手)\s*主动(?:联系|私聊|找|问候)\s*[^:：，,\n]{0,24}?(?:时|后)?(?:说|表示|提到|写道|发消息说)?\s*[:：]\s*/iu,
    /^(?:bot|机器人|助手)\s*在\s*(?:\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}[日号]?|\d{1,2}[-/.月]\d{1,2}[日号]?)[^:：\n]{0,48}[:：]\s*/iu,
    /^(?:用户本轮)?(?:图片|图像|照片)?视觉摘要\s*[:：]\s*(?:图片类型\s*[:：]\s*)?/iu,
    /^图片类型\s*[:：]\s*/iu,
    /^我在\s*[^:：，,\n]{1,32}?(?:群里|群聊里|群聊中|群中|频道里|房间里)\s*(?:看到|观察到|旁观了|注意到|听到|见到了|发现)(?:了)?\s*[:：，,]?\s*/iu,
    /^(?:事实|摘要|记录|对话摘要)\s*[:：]\s*/iu,
  ];

  function stripRedundantFactPrefix(text) {
    let s = String(text || "").trim();
    const orig = s;
    for (let pass = 0; pass < 3; pass += 1) {
      const prev = s;
      // Strip leading Chinese / ISO date-time stamps like 2026年8月2日凌晨1点多， or [2026-06-15]
      s = s.replace(
        /^(?:[\[\(【]?\s*(?:在\s*)?(?:\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}[日号]?|\d{1,2}[-/.月]\d{1,2}[日号]?)(?:\s*(?:凌晨|清晨|早上|上午|中午|下午|傍晚|晚上|深夜|半夜|夜间|晚间))?(?:\s*\d{1,2}(?::\d{2}(?::\d{2})?|[点时](?:\d{1,2}分?|半|多|左右)?))?\s*[\]\)】]?[\s,，:：、\-—·]+)+/u,
        ""
      ).trim();
      for (let i = 0; i < NARRATIVE_BOILERPLATE_RES.length; i += 1) {
        const next = s.replace(NARRATIVE_BOILERPLATE_RES[i], "").trim();
        if (next) s = next;
      }
      if (s === prev) break;
    }
    return s.trim() || orig;
  }

  function cleanDisplayLabel(text) {
    const base = stripRedundantFactPrefix(text);
    // Strip raw parenthesized numeric ID suffixes like "(123456789)" or "(9876543…)" from ambient display labels
    const stripped = base
      .replace(/\s*[\(（]\s*\d{5,}(?:[….·]*|\s*)\s*[\)）]\s*/g, " ")
      .replace(/\s{2,}/g, " ")
      .trim();
    return stripped || base;
  }

  function truncateAtlasLabel(text, maxChars) {
    const clean = cleanDisplayLabel(text);
    const lim = maxChars || 12;
    if (!clean) return "";
    const chars = Array.from(clean);
    return chars.length > lim ? chars.slice(0, lim).join("") + "…" : clean;
  }

  function estimateMiniLabelWidth(text, fontSize) {
    const s = String(text || "");
    const fs = Number(fontSize) || 9.5;
    let w = 0;
    for (let i = 0; i < s.length; i += 1) {
      const code = s.charCodeAt(i);
      w += code > 0x2e80 ? fs * 1.08 : fs * 0.65;
    }
    return Math.max(fs * 1.6, w + 4);
  }

  function boxesOverlap2D(a, b, padX, padY) {
    const px = padX || 0;
    const py = padY || 0;
    return !(
      a.x2 + px <= b.x1 ||
      a.x1 - px >= b.x2 ||
      a.y2 + py <= b.y1 ||
      a.y1 - py >= b.y2
    );
  }

  function computeMiniConstellationLayout(orbitItems, options) {
    const o = options || {};
    const W = Number(o.width) || 320;
    const H = Number(o.height) || 192;
    const cx = W * 0.5;
    const cy = H * 0.5;
    const narrow = Boolean(o.narrow);
    const maxItems = Number(o.maxItems) || (narrow ? 8 : 10);
    const rawItems = Array.isArray(orbitItems) ? orbitItems : [];
    const items = rawItems.slice(0, maxItems);
    const count = items.length;
    const fontSize = Number(o.fontSize) || 9.5;
    const padEdgeX = 8;
    const padEdgeTop = 12;
    const padEdgeBot = H - 6;
    const rxBase = 84;
    const ryBase = 64;

    const ringFactorFor = (i) => {
      if (count <= 6) return 0.96;
      if (count === 10) {
        return (i === 1 || i === 4 || i === 6 || i === 9) ? 0.60 : 0.98;
      }
      return i % 2 === 1 ? 0.60 : 0.98;
    };

    const nodes = items.map((it, i) => {
      const ang = (Math.PI * 2 * i) / Math.max(1, count) - Math.PI * 0.5;
      const ringLayer = ringFactorFor(i);
      const rx = rxBase * ringLayer;
      const ry = ryBase * ringLayer;
      const nx = cx + Math.cos(ang) * rx;
      const ny = cy + Math.sin(ang) * ry;
      const strength = clamp(Number(it && it.strength) || 0.65, 0.25, 1.0);
      const r = clamp(3.4 + strength * 2.4, 3.4, 5.8);
      return {
        index: i,
        item: it,
        ang,
        cosA: Math.cos(ang),
        sinA: Math.sin(ang),
        ringLayer,
        nx,
        ny,
        r,
        strength,
        label: truncateAtlasLabel((it && it.label) || "", narrow ? 5 : 6),
        anchor: "middle",
        lx: nx,
        ly: ny,
        box: null,
        hideLabel: false,
      };
    });

    const centerBox = { x1: cx - 15, y1: cy - 15, x2: cx + 15, y2: cy + 15 };
    const dotBoxes = nodes.map((nd) => ({
      index: nd.index,
      x1: nd.nx - nd.r - 2.5,
      y1: nd.ny - nd.r - 2.5,
      x2: nd.nx + nd.r + 2.5,
      y2: nd.ny + nd.r + 2.5,
    }));

    const buildLabelBox = (lx, ly, anchor, text) => {
      const estW = estimateMiniLabelWidth(text, fontSize);
      const halfW = estW * 0.5;
      let clampedX = lx;
      let x1;
      let x2;
      if (anchor === "start") {
        clampedX = clamp(lx, padEdgeX, Math.max(padEdgeX, W - padEdgeX - estW));
        x1 = clampedX;
        x2 = clampedX + estW;
      } else if (anchor === "end") {
        clampedX = clamp(lx, Math.min(W - padEdgeX, padEdgeX + estW), W - padEdgeX);
        x1 = clampedX - estW;
        x2 = clampedX;
      } else {
        clampedX = clamp(lx, padEdgeX + halfW, W - padEdgeX - halfW);
        x1 = clampedX - halfW;
        x2 = clampedX + halfW;
      }
      const clampedY = clamp(ly, padEdgeTop, padEdgeBot);
      const y1 = clampedY - 10.5;
      const y2 = clampedY + 3.0;
      return { lx: clampedX, ly: clampedY, box: { x1, y1, x2, y2 } };
    };

    const placedBoxes = [];
    const order = nodes
      .map((nd) => nd.index)
      .sort((a, b) => {
        const na = nodes[a];
        const nb = nodes[b];
        const poleA = Math.abs(na.cosA) < 0.24 ? 1 : 0;
        const poleB = Math.abs(nb.cosA) < 0.24 ? 1 : 0;
        if (poleA !== poleB) return poleB - poleA;
        return nb.strength - na.strength || a - b;
      });

    for (let oi = 0; oi < order.length; oi += 1) {
      const nd = nodes[order[oi]];
      const isPole = Math.abs(nd.cosA) < 0.24;
      const defaultAnchor = isPole ? "middle" : (nd.cosA > 0 ? "start" : "end");
      const baseLx = isPole
        ? nd.nx
        : (defaultAnchor === "start" ? nd.nx + nd.r + 5 : nd.nx - nd.r - 5);
      const baseLy = isPole
        ? (nd.sinA < 0 ? nd.ny - nd.r - 5 : nd.ny + nd.r + 11)
        : (nd.ny + 3.5 + nd.sinA * 2.5);

      const labelVariants = [nd.label];
      const shorter = truncateAtlasLabel((nd.item && nd.item.label) || "", 4);
      if (shorter && shorter !== nd.label) labelVariants.push(shorter);

      const offsets = isPole
        ? [0, -10, 10, -20, 20]
        : [0, nd.sinA <= 0 ? -13 : 13, nd.sinA <= 0 ? 13 : -13, -24, 24, -34, 34];

      let chosen = null;
      for (let vi = 0; vi < labelVariants.length && !chosen; vi += 1) {
        const textCandidate = labelVariants[vi];
        const candidates = [];
        for (let k = 0; k < offsets.length; k += 1) {
          candidates.push({ anchor: defaultAnchor, lx: baseLx, ly: baseLy + offsets[k] });
        }
        if (!isPole) {
          candidates.push({ anchor: "middle", lx: nd.nx, ly: nd.ny - nd.r - 5 });
          candidates.push({ anchor: "middle", lx: nd.nx, ly: nd.ny + nd.r + 11 });
        }
        for (let ci = 0; ci < candidates.length; ci += 1) {
          const cand = candidates[ci];
          const placed = buildLabelBox(cand.lx, cand.ly, cand.anchor, textCandidate);
          if (boxesOverlap2D(placed.box, centerBox, 2, 1.5)) continue;
          let hitDot = false;
          for (let di = 0; di < dotBoxes.length; di += 1) {
            if (dotBoxes[di].index === nd.index) continue;
            if (boxesOverlap2D(placed.box, dotBoxes[di], 1.5, 1.5)) {
              hitDot = true;
              break;
            }
          }
          if (hitDot) continue;
          let hitLabel = false;
          for (let pi = 0; pi < placedBoxes.length; pi += 1) {
            if (boxesOverlap2D(placed.box, placedBoxes[pi], 3, 2)) {
              hitLabel = true;
              break;
            }
          }
          if (!hitLabel) {
            chosen = {
              label: textCandidate,
              anchor: cand.anchor,
              lx: placed.lx,
              ly: placed.ly,
              box: placed.box,
            };
            break;
          }
        }
      }

      if (chosen) {
        nd.label = chosen.label;
        nd.anchor = chosen.anchor;
        nd.lx = chosen.lx;
        nd.ly = chosen.ly;
        nd.box = chosen.box;
        nd.hideLabel = false;
        placedBoxes.push(chosen.box);
      } else {
        nd.hideLabel = true;
      }
    }

    let overlapCount = 0;
    for (let i = 0; i < placedBoxes.length; i += 1) {
      for (let j = i + 1; j < placedBoxes.length; j += 1) {
        if (boxesOverlap2D(placedBoxes[i], placedBoxes[j], 0, 0)) overlapCount += 1;
      }
    }

    return { width: W, height: H, cx, cy, nodes, totalCount: rawItems.length, overlapCount };
  }

  function drawPillRect(ctx, x, y, w, h, radius) {
    const r = Math.min(radius, w * 0.5, h * 0.5);
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.lineTo(x + w - r, y);
    ctx.arcTo(x + w, y, x + w, y + r, r);
    ctx.lineTo(x + w, y + h - r);
    ctx.arcTo(x + w, y + h, x + w - r, y + h, r);
    ctx.lineTo(x + r, y + h);
    ctx.arcTo(x, y + h, x, y + h - r, r);
    ctx.lineTo(x, y + r);
    ctx.arcTo(x, y, x + r, y, r);
    ctx.closePath();
  }

  function formatYearMonthZh(ym) {
    const m = String(ym || "").match(/^(\d{4})-(\d{2})$/);
    if (!m) return String(ym || "");
    return m[1] + "年 " + Number(m[2]) + "月";
  }

  function parseCssColorToRgb(raw, fallback) {
    const fb = fallback || [124, 108, 240];
    const str = String(raw || "").trim();
    if (!str) return fb;
    if (str[0] === "#") {
      let hex = str.slice(1);
      if (hex.length === 3) hex = hex[0] + hex[0] + hex[1] + hex[1] + hex[2] + hex[2];
      if (hex.length >= 6) {
        const r = parseInt(hex.slice(0, 2), 16);
        const g = parseInt(hex.slice(2, 4), 16);
        const b = parseInt(hex.slice(4, 6), 16);
        if (Number.isFinite(r) && Number.isFinite(g) && Number.isFinite(b)) return [r, g, b];
      }
      return fb;
    }
    const m = str.match(/rgba?\(\s*([\d.]+)\s*[,\s]\s*([\d.]+)\s*[,\s]\s*([\d.]+)/i);
    if (m) {
      return [
        clamp(Math.round(Number(m[1])), 0, 255),
        clamp(Math.round(Number(m[2])), 0, 255),
        clamp(Math.round(Number(m[3])), 0, 255),
      ];
    }
    return fb;
  }

  function rgba(rgb, alpha) {
    return "rgba(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + "," + clamp(alpha, 0, 1).toFixed(3) + ")";
  }

  function mixRgb(a, b, ratio) {
    const t = clamp(ratio, 0, 1);
    return [
      Math.round(a[0] + (b[0] - a[0]) * t),
      Math.round(a[1] + (b[1] - a[1]) * t),
      Math.round(a[2] + (b[2] - a[2]) * t),
    ];
  }

  function computeClusterCovariance2D(pts, cx, cy, fallbackRad, seedId) {
    const fb = Math.max(24, Number(fallbackRad) || 64);
    const sd = Math.abs(Number(seedId) || 0);
    if (!Array.isArray(pts) || pts.length < 3) {
      return { rx: fb, ry: fb * 0.84, theta: (sd * 2.399963) % Math.PI };
    }
    let sxx = 0;
    let syy = 0;
    let sxy = 0;
    let cnt = 0;
    for (let i = 0; i < pts.length; i += 1) {
      const p = pts[i];
      if (!p) continue;
      const dx = (Array.isArray(p) ? p[0] : p.x) - cx;
      const dy = (Array.isArray(p) ? p[1] : p.y) - cy;
      if (!Number.isFinite(dx) || !Number.isFinite(dy)) continue;
      sxx += dx * dx;
      syy += dy * dy;
      sxy += dx * dy;
      cnt += 1;
    }
    if (cnt < 3) {
      return { rx: fb, ry: fb * 0.84, theta: (sd * 2.399963) % Math.PI };
    }
    const cxx = sxx / cnt;
    const cyy = syy / cnt;
    const cxy = sxy / cnt;
    const tr = cxx + cyy;
    const diff = cxx - cyy;
    const disc = Math.hypot(diff, 2 * cxy);
    const lam1 = Math.max(0, 0.5 * (tr + disc));
    const lam2 = Math.max(0, 0.5 * (tr - disc));
    const theta = Math.abs(cxy) < 1e-6 && Math.abs(diff) < 1e-6
      ? ((sd * 2.399963) % Math.PI)
      : 0.5 * Math.atan2(2 * cxy, diff);
    const rx = clamp(Math.sqrt(lam1) * 2.15, fb * 0.68, fb * 1.62);
    const rawRy = clamp(Math.sqrt(lam2) * 2.15, fb * 0.48, rx);
    const ry = Math.max(rawRy, rx / 2.35);
    return { rx, ry, theta };
  }

  function drawNebulaWash2D(ctx, cx, cy, radPx, cRgb, alphaScale, seedId, isLight, isEco, cov) {
    if (!ctx || alphaScale <= 0.004 || radPx <= 4) return;
    const TWO_PI = Math.PI * 2;
    const ecoBoost = isEco ? 1.12 : 1.0;
    const peakA = clamp((isLight ? 0.22 : 0.26) * alphaScale * ecoBoost, 0, isLight ? 0.26 : 0.30);
    const rx = cov && Number.isFinite(cov.rx) && cov.rx > 4 ? cov.rx : radPx;
    const ry = cov && Number.isFinite(cov.ry) && cov.ry > 4 ? cov.ry : radPx * 0.86;
    const theta = cov && Number.isFinite(cov.theta) ? cov.theta : ((Math.abs(seedId || 0) * 2.399963) % Math.PI);
    const baseR = Math.max(12, rx);
    const scaleY = clamp(ry / baseR, 0.42, 1.0);

    const paintGaussianLobe = (ox, oy, rad, rgb, lobePeak) => {
      if (lobePeak <= 0.002 || rad <= 2) return;
      const g = ctx.createRadialGradient(ox, oy, 1, ox, oy, rad);
      g.addColorStop(0, rgba(rgb, lobePeak));
      g.addColorStop(0.24, rgba(rgb, lobePeak * 0.68));
      g.addColorStop(0.50, rgba(rgb, lobePeak * 0.32));
      g.addColorStop(0.76, rgba(rgb, lobePeak * 0.10));
      g.addColorStop(1, rgba(rgb, 0));
      ctx.fillStyle = g;
      ctx.beginPath();
      ctx.arc(ox, oy, rad, 0, TWO_PI);
      ctx.fill();
    };

    const hasTransform = typeof ctx.save === "function" && typeof ctx.translate === "function" && typeof ctx.rotate === "function" && typeof ctx.scale === "function";
    if (hasTransform) {
      ctx.save();
      ctx.translate(cx, cy);
      ctx.rotate(theta);
      ctx.scale(1, scaleY);
    }
    try {
      const originX = hasTransform ? 0 : cx;
      const originY = hasTransform ? 0 : cy;
      // Lobe 1: Primary anisotropic cosmic envelope (5-stop smooth Gaussian KDE falloff)
      paintGaussianLobe(originX, originY, baseR, cRgb, peakA);

      if (!isEco) {
        // Lobe 2: Luminous warm-jewel inner core shifted gently along major axis
        const coreRgb = isLight ? cRgb : mixRgb(cRgb, [255, 248, 232], 0.16);
        paintGaussianLobe(originX + baseR * 0.20, originY + baseR * 0.06, baseR * 0.66, coreRgb, peakA * 0.62);

        // Lobe 3: Cool counter-arm outer wisp for organic Hubble depth
        const wispRgb = isLight ? mixRgb(cRgb, [118, 138, 170], 0.14) : mixRgb(cRgb, [156, 198, 255], 0.18);
        paintGaussianLobe(originX - baseR * 0.22, originY - baseR * 0.09, baseR * 0.58, wispRgb, peakA * 0.48);
      }
    } finally {
      if (hasTransform) ctx.restore();
    }
  }

  function readThemeTokens(doc, stageOverride, colorwayOverride) {
    const d = doc || (typeof document !== "undefined" ? document : null);
    const el = d && d.documentElement ? d.documentElement : null;
    const hostIsLight = Boolean(el && el.dataset && el.dataset.theme === "light");
    const starColorway = normalizeStarColorway(colorwayOverride);
    const isArchivalIvory = starColorway === "archival_ivory";
    const isLight = isArchivalIvory
      ? true
      : stageOverride === "light"
        ? true
        : stageOverride === "dark"
          ? false
          : hostIsLight;
    const isObservatory = !isLight && starColorway === "observatory";
    const isCinema = Boolean(el && el.dataset && el.dataset.uiMode === "cinema");
    const palette = (el && el.dataset && el.dataset.palette) || "yuebai";
    const style = el && typeof getComputedStyle === "function" ? getComputedStyle(el) : null;
    const prop = (name, fb) => {
      const val = style ? String(style.getPropertyValue(name) || "").trim() : "";
      return val || fb;
    };

    const rawAccent = parseCssColorToRgb(prop("--accent", ""), isLight ? [54, 110, 148] : [180, 214, 240]);
    const rawAccent2 = parseCssColorToRgb(prop("--accent-2", ""), isLight ? [28, 74, 102] : [208, 232, 250]);
    const hostSpace1 = parseCssColorToRgb(prop("--space-1", ""), [13, 14, 17]);
    const hostSurface = parseCssColorToRgb(prop("--surface", ""), [18, 19, 23]);
    const hostSpaceLuma = hostSpace1[0] * 0.299 + hostSpace1[1] * 0.587 + hostSpace1[2] * 0.114;
    const darkHostAnchor = hostSpaceLuma < 45 ? hostSpace1 : [13, 14, 17];
    const darkSurfaceAnchor = hostSpaceLuma < 45 ? hostSurface : [18, 19, 23];

    // Curated stage backdrops harmonized with panel traditional ink palettes:
    // - Archival Ivory: tactile warm paper plate (#f4efe6 / #ece5d8) with sumi-ink typography
    // - Observatory (new default dark): warm obsidian-ink (#0d0e11) gently harmonized with host palette
    // - Spectrum / Obsidian Gold: deep night-sky obsidian (#05070d)
    // - Porcelain Light (generic light toggle): clean pearl-porcelain glazed gently by --accent
    const bgRgb = isArchivalIvory
      ? [244, 239, 230]
      : isLight
        ? mixRgb([250, 252, 255], rawAccent, 0.02)
        : isObservatory
          ? [5, 7, 13]
          : mixRgb([5, 7, 13], rawAccent, 0.03);
    const space1Rgb = isArchivalIvory
      ? [244, 239, 230]
      : isLight
        ? mixRgb([247, 250, 253], rawAccent, 0.03)
        : isObservatory
          ? [7, 10, 18]
          : mixRgb([5, 7, 13], rawAccent, 0.04);
    const space2Rgb = isArchivalIvory
      ? [236, 229, 216]
      : isLight
        ? mixRgb([238, 243, 248], rawAccent, 0.04)
        : isObservatory
          ? [11, 15, 27]
          : mixRgb([10, 14, 26], rawAccent, 0.08);
    const surfaceRgb = isArchivalIvory
      ? [249, 246, 240]
      : isLight
        ? mixRgb([252, 253, 255], rawAccent, 0.015)
        : isObservatory
          ? [13, 17, 29]
          : mixRgb([12, 16, 28], rawAccent, 0.06);
    const textRgb = isArchivalIvory
      ? [31, 28, 24]
      : isLight
        ? [22, 33, 50]
        : isObservatory
          ? [236, 235, 231]
          : [240, 245, 252];
    const text2Rgb = isArchivalIvory
      ? [84, 77, 68]
      : isLight
        ? [68, 84, 108]
        : isObservatory
          ? [176, 175, 169]
          : [180, 194, 214];
    const text3Rgb = isArchivalIvory
      ? [130, 122, 110]
      : isLight
        ? [116, 132, 156]
        : isObservatory
          ? [124, 124, 119]
          : [126, 142, 168];

    // Luminous star accent on dark stage; deep mineral accent on light stage
    const accentLuma = rawAccent[0] * 0.299 + rawAccent[1] * 0.587 + rawAccent[2] * 0.114;
    const accentRgb = !isLight && accentLuma < 145
      ? mixRgb(rawAccent, [224, 238, 255], 0.42)
      : isLight && accentLuma > 165
        ? mixRgb(rawAccent, [28, 52, 74], 0.48)
        : rawAccent;
    const accent2Rgb = !isLight && accentLuma < 145
      ? mixRgb(rawAccent2, [242, 248, 255], 0.52)
      : isLight && accentLuma > 165
        ? mixRgb(rawAccent2, [20, 38, 56], 0.52)
        : rawAccent2;

    const cPrivate = parseCssColorToRgb(prop("--c-private", ""), [168, 154, 255]);
    const cGroup = parseCssColorToRgb(prop("--c-group", ""), [74, 222, 206]);
    const cPersonal = parseCssColorToRgb(prop("--c-personal", ""), [252, 178, 106]);
    const cRelation = parseCssColorToRgb(prop("--c-relation", ""), [244, 142, 196]);
    const cFact = parseCssColorToRgb(prop("--c-fact", ""), [118, 188, 255]);
    const cGold = parseCssColorToRgb(prop("--c-gold", ""), [244, 199, 107]);
    const cExternal = parseCssColorToRgb(prop("--c-external", ""), [144, 218, 255]);
    const cOk = parseCssColorToRgb(prop("--ok", ""), [86, 224, 174]);
    const cWarn = parseCssColorToRgb(prop("--warn", ""), [252, 204, 104]);
    const cDanger = parseCssColorToRgb(prop("--danger", ""), [248, 132, 132]);

    const adapt = (rgb) => {
      if (isArchivalIvory) {
        return mixRgb(rgb, [46, 38, 30], 0.24);
      }
      if (isLight) {
        return mixRgb(rgb, [32, 46, 72], 0.18);
      }
      const luma = rgb[0] * 0.299 + rgb[1] * 0.587 + rgb[2] * 0.114;
      const lifted = luma < 140 ? mixRgb(rgb, [242, 240, 234], 0.32) : mixRgb(rgb, [248, 244, 234], 0.10);
      return mixRgb(lifted, accentRgb, isObservatory ? 0.05 : 0.08);
    };

    // Curated 4-Way Aesthetic Presets:
    // 1. 「天文星表」(observatory — new default): warm obsidian-ink + muted mineral celestial pigments, near-zero bloom, zero diffraction flares
    // 2. 「宣纸图版」(archival_ivory): warm tactile rice-paper plate (#f4efe6) + sumi-ink & botanical mineral pigments, zero bloom
    // 3. 「语义星彩」(spectrum): tempered 10-hue semantic clusters + restrained dark-stage bloom
    // 4. 「鎏金星河」(obsidian_gold): dramatic deep obsidian + champagne-gold cores + ice-silver arms
    const observatoryDark = [
      [236, 202, 128], // 鎏金香槟 Champagne Gold (Cluster #0)
      [108, 198, 224], // 冰澈天青 Ice-Cyan Sapphire
      [126, 164, 240], // 星辉蓝宝 Starlight Sapphire
      [234, 142, 132], // 珊瑚暖玫 Warm Rose-Coral
      [102, 212, 174], // 翠岚碧玉 Seafoam-Emerald
      [188, 152, 236], // 晶韵紫晶 Soft Amethyst
      [240, 186, 124], // 象牙暖琥 Ivory-Amber
      [136, 214, 216], // 碧波海蓝 Aquamarine Crystal
      [232, 154, 192], // 晨霞粉晶 Starlight Rose-Quartz
      [162, 194, 238], // 月华冰蓝 Moonstone Periwinkle
    ];
    const archivalIvoryLight = [
      [45, 74, 111],   // 靛蓝 Deep Indigo
      [166, 61, 47],   // 朱砂 Botanical Cinnabar
      [52, 92, 71],    // 松烟绿 Pine Ink
      [168, 109, 35],  // 赭黄 Warm Amber-Ochre
      [93, 77, 115],   // 紫檀灰 Plum-Slate
      [43, 107, 115],  // 石绿 Verdigris
      [140, 76, 87],   // 茜草 Madder Rose
      [74, 89, 112],   // 花青 Sumi-Blue
      [124, 99, 64],   // 熟褐 Raw Umber
      [62, 107, 88],   // 苔青 Mineral Moss
    ];
    const obsidianGoldDark = [
      [246, 214, 138], // Incandescent Champagne Gold
      [196, 216, 248], // Ice Silver-Blue
      [244, 200, 166], // Soft Rose-Champagne
      [164, 194, 236], // Pale Cerulean
      [252, 232, 176], // Ivory Starlight Gold
      [182, 204, 242], // Silver Periwinkle
      [238, 196, 140], // Warm Honey-Amber Gold
      [208, 224, 248], // Moonstone Ice
      [240, 210, 178], // Pearl Apricot-Gold
      [172, 202, 234], // Starlight Quartz-Blue
    ];
    const spectrumDark = [
      [236, 204, 126], // Refined Celestial Gold
      [126, 176, 234], // Tempered Sapphire
      [96, 200, 186],  // Refined Teal
      [226, 152, 188], // Soft Rose
      [172, 152, 232], // Tempered Amethyst
      [236, 174, 118], // Warm Amber
      [158, 196, 226], // Pale Silver-Blue
      [122, 204, 164], // Jade Mist
      [230, 150, 146], // Soft Coral
      mixRgb(accentRgb, [232, 238, 248], 0.25),
    ];
    const astroLight = [
      [42, 92, 178],   // 石青 Celestial Lapis / Mineral Cobalt
      [46, 138, 126],  // 松烟青 Pine-Mist Jade
      [126, 102, 188], // 丁香紫 Soft Wisteria
      [216, 146, 36],  // 清透琥珀 Clear Honey-Amber
      [206, 92, 86],   // 淡朱砂 Muted Cinnabar-Coral
      [56, 144, 198],  // 天青 Cerulean Mist
      [196, 106, 142], // 海棠粉 Rose Quartz
      [40, 126, 148],  // 青黛 Teal Verdigris
      [88, 112, 186],  // 花青 Periwinkle Slate
      [222, 158, 62],  // 杏金 Warm Apricot-Gold
    ];
    const rawClusterPal = isArchivalIvory
      ? archivalIvoryLight
      : isLight
        ? astroLight
        : starColorway === "obsidian_gold"
          ? obsidianGoldDark
          : starColorway === "spectrum"
            ? spectrumDark
            : observatoryDark;
    const clusterPalette = rawClusterPal.map((rgb) =>
      mixRgb(
        rgb,
        accentRgb,
        isArchivalIvory ? 0.03 : isLight ? 0.05 : isObservatory ? 0.04 : (starColorway === "obsidian_gold" ? 0.04 : 0.08)
      )
    );

    const nodeColors = isArchivalIvory
      ? {
          bot: [45, 74, 111],
          person: [168, 109, 35],
          topic: [93, 77, 115],
          group: [52, 92, 71],
          window: [43, 107, 115],
          fact: [62, 107, 88],
          memory: [92, 102, 118],
          cue: text3Rgb,
        }
      : isLight
        ? {
            bot: [42, 92, 178],
            person: [208, 138, 34],
            topic: [138, 124, 194],
            group: [42, 138, 126],
            window: [56, 144, 198],
            fact: [62, 148, 118],
            memory: [96, 132, 176],
            cue: text3Rgb,
          }
        : starColorway === "obsidian_gold"
          ? {
              bot: [255, 247, 223],
              person: [244, 199, 107],
              topic: [204, 222, 250],
              group: [232, 216, 184],
              window: [184, 210, 244],
              fact: [198, 218, 242],
              memory: [156, 184, 230],
              cue: text3Rgb,
            }
          : isObservatory
            ? {
                bot: [240, 228, 196],
                person: [238, 198, 120],
                topic: [186, 154, 236],
                group: [104, 210, 178],
                window: [112, 198, 226],
                fact: [132, 212, 172],
                memory: [134, 178, 238],
                cue: [232, 162, 144],
              }
            : {
                bot: [250, 240, 206],
                person: [240, 196, 118],
                topic: [222, 150, 194],
                group: [96, 200, 178],
                window: [112, 194, 222],
                fact: [120, 208, 164],
                memory: [136, 158, 212],
                cue: text3Rgb,
              };

    return {
      isLight,
      isArchivalIvory,
      hostIsLight,
      stageTheme: isLight ? "light" : "dark",
      starColorway,
      isCinema,
      palette,
      bg: bgRgb,
      space1: space1Rgb,
      space2: space2Rgb,
      surface: surfaceRgb,
      text: textRgb,
      text2: text2Rgb,
      text3: text3Rgb,
      accent: accentRgb,
      accent2: accent2Rgb,
      private: adapt(cPrivate),
      group: adapt(cGroup),
      personal: adapt(cPersonal),
      relation: adapt(cRelation),
      fact: adapt(cFact),
      gold: adapt(cGold),
      external: adapt(cExternal),
      ok: adapt(cOk),
      warn: adapt(cWarn),
      danger: adapt(cDanger),
      clusterPalette,
      nodeColors,
    };
  }

  /* ============================================================
     Spatial Grid (O(1) Screen-Space Picking with Integer Bucket Keys)
     ============================================================ */
  class SpatialGrid {
    constructor(cellSize) {
      this.cellSize = Math.max(12, cellSize || 28);
      this.buckets = new Map();
    }

    clear() {
      this.buckets.clear();
    }

    insert(id, x, y, radius) {
      const cs = this.cellSize;
      const cx = (x / cs) | 0;
      const cy = (y / cs) | 0;
      const key = ((cx + 8192) << 15) | ((cy + 8192) & 0x7fff);
      let list = this.buckets.get(key);
      if (!list) {
        list = [];
        this.buckets.set(key, list);
      }
      list.push(id, x, y, radius || 4);
    }

    pick(px, py, extraRadius) {
      const pad = extraRadius || 7;
      const cs = this.cellSize;
      const minX = Math.floor((px - pad - 18) / cs);
      const maxX = Math.floor((px + pad + 18) / cs);
      const minY = Math.floor((py - pad - 18) / cs);
      const maxY = Math.floor((py + pad + 18) / cs);

      let bestId = null;
      let bestDistSq = Infinity;
      for (let gx = minX; gx <= maxX; gx += 1) {
        const xShift = (gx + 8192) << 15;
        for (let gy = minY; gy <= maxY; gy += 1) {
          const list = this.buckets.get(xShift | ((gy + 8192) & 0x7fff));
          if (!list) continue;
          for (let i = 0; i < list.length; i += 4) {
            const dx = px - list[i + 1];
            const dy = py - list[i + 2];
            const r = list[i + 3];
            const hitR = (r > 4 ? r : 4) + pad;
            const distSq = dx * dx + dy * dy;
            if (distSq <= hitR * hitR && distSq < bestDistSq) {
              bestDistSq = distSq;
              bestId = list[i];
            }
          }
        }
      }
      return bestId;
    }

    /**
     * Clean-room O(1) Voronoi-equivalent magnetic nearest-site query within maxRadius (default 22px).
     * Because the Voronoi cell of site i restricted to disk B(p, R) equals the Euclidean nearest
     * site inside B(p, R), uniform grid lookup resolves magnetic snaps in < 0.05ms with zero GC churn.
     */
    pickNearest(px, py, maxRadius) {
      const R = Number.isFinite(Number(maxRadius)) ? Math.max(4, Number(maxRadius)) : 22;
      const maxR2 = R * R;
      const cs = this.cellSize;
      const minX = Math.floor((px - R) / cs);
      const maxX = Math.floor((px + R) / cs);
      const minY = Math.floor((py - R) / cs);
      const maxY = Math.floor((py + R) / cs);

      let bestId = null;
      let bestX = 0;
      let bestY = 0;
      let bestR = 4;
      let bestDistSq = maxR2;
      for (let gx = minX; gx <= maxX; gx += 1) {
        const xShift = (gx + 8192) << 15;
        for (let gy = minY; gy <= maxY; gy += 1) {
          const list = this.buckets.get(xShift | ((gy + 8192) & 0x7fff));
          if (!list) continue;
          for (let i = 0; i < list.length; i += 4) {
            const x = list[i + 1];
            const y = list[i + 2];
            const dx = px - x;
            const dy = py - y;
            const distSq = dx * dx + dy * dy;
            if (distSq <= bestDistSq) {
              bestDistSq = distSq;
              bestId = list[i];
              bestX = x;
              bestY = y;
              bestR = list[i + 3];
            }
          }
        }
      }
      if (bestId === null) return null;
      const dist = Math.sqrt(bestDistSq);
      return {
        id: bestId,
        x: bestX,
        y: bestY,
        r: bestR,
        dist,
        magnetic: dist > Math.max(bestR, 4) + 2,
      };
    }
  }

  /* ============================================================
     Pure Filtering & Subgraph Export Helpers (Testable in Node)
     ============================================================ */
  function computeVisibleMask(vectorData, filters) {
    const cols = (vectorData && vectorData.columns) || {};
    const ids = cols.id || [];
    const n = ids.length;
    const mask = new Uint8Array(n);
    if (!n) return { mask, visibleCount: 0 };

    const scopeDict = vectorData.scope_dict || [];
    const typeDict = vectorData.type_dict || [];
    const botDict = vectorData.bot_dict || [];
    const sessDict = vectorData.session_dict || [];
    const personDict = vectorData.person_dict || [];
    const emotionDict = vectorData.emotion_dict || [];

    const f = filters || {};
    const scopeNeed = f.scope || "";
    const botNeed = f.bot || "";
    const sessionNeed = f.session || "";
    const personNeed = f.person || "";
    const typeNeed = f.type || "";
    const durMin = Number(f.durabilityMin || 0);
    const impMin = Number(f.minImportance || 0);
    const emotionNeed = f.emotion || "";
    const includeArchived = Boolean(f.includeArchived);
    const tsMin = Number(f.tsMin || 0);
    const tsMax = Number(f.tsMax || 0);
    const legendKey = f.legendIsolated || "";
    const legendMuted = f.legendMuted || new Set();
    const colorBy = f.colorBy || "scope";

    let visibleCount = 0;
    for (let i = 0; i < n; i += 1) {
      if (!includeArchived && cols.st && cols.st[i] === 1) continue;
      if (scopeNeed && scopeDict[cols.s[i]] !== scopeNeed) continue;
      if (botNeed && botDict[cols.b[i]] !== botNeed) continue;
      if (sessionNeed && sessDict[cols.sess[i]] !== sessionNeed) continue;
      if (personNeed) {
        const pi = cols.p[i];
        if (pi < 0 || !personDict[pi] || personDict[pi].id !== personNeed) continue;
      }
      if (typeNeed && typeDict[cols.t[i]] !== typeNeed) continue;
      if (durMin > 0 && cols.d[i] < durMin) continue;
      if (impMin > 0 && cols.w[i] < impMin) continue;
      if (emotionNeed && emotionDict[cols.em[i]] !== emotionNeed) continue;
      if (tsMin > 0 && cols.ts[i] > 0 && cols.ts[i] < tsMin) continue;
      if (tsMax > 0 && cols.ts[i] > 0 && cols.ts[i] > tsMax) continue;

      let catKey = "";
      if (colorBy === "scope") catKey = scopeDict[cols.s[i]] || "unknown";
      else if (colorBy === "type") catKey = typeDict[cols.t[i]] || "fact";
      else if (colorBy === "cluster") catKey = String(cols.c[i]);
      else if (colorBy === "emotion") catKey = emotionDict[cols.em[i]] || "none";
      else catKey = scopeDict[cols.s[i]] || "unknown";

      if (legendKey && catKey !== legendKey) continue;
      if (legendMuted && typeof legendMuted.has === "function" && legendMuted.has(catKey)) continue;

      mask[i] = 1;
      visibleCount += 1;
    }
    return { mask, visibleCount };
  }

  function buildExportSubgraph(state) {
    const mode = state.viewMode || "vector";
    if (mode === "graph") {
      const g = state.graphData || {};
      const nodes = (g.nodes || []).filter((n) => state.visibleNodeIds.has(n.id));
      const edges = (g.edges || []).filter(
        (e) => state.visibleNodeIds.has(e.source) && state.visibleNodeIds.has(e.target)
      );
      return {
        exported_at: new Date().toISOString(),
        view_mode: "graph",
        tier: g.tier || "macro",
        revision: g.revision || 0,
        node_count: nodes.length,
        edge_count: edges.length,
        nodes,
        edges,
        communities: g.communities || [],
      };
    }
    const vs = state.vectorData || {};
    const cols = vs.columns || {};
    const ids = cols.id || [];
    const items = [];
    for (let i = 0; i < ids.length; i += 1) {
      if (state.vectorMask && !state.vectorMask[i]) continue;
      items.push({
        id: ids[i],
        label: (cols.lbl && cols.lbl[i]) || "",
        x: cols.x[i],
        y: cols.y[i],
        z: cols.z[i],
        scope: (vs.scope_dict || [])[cols.s[i]] || "",
        memory_type: (vs.type_dict || [])[cols.t[i]] || "",
        durability: (vs.durability_dict || [])[cols.d[i]] || "normal",
        importance: (cols.w[i] || 0) / 100,
        cluster: cols.c[i],
        ts: cols.ts[i],
      });
    }
    return {
      exported_at: new Date().toISOString(),
      view_mode: "vector",
      projection_mode: state.projectionMode || "manifold",
      revision: vs.revision || 0,
      count: items.length,
      clusters: vs.clusters || [],
      items,
    };
  }

  /* ============================================================
     Territory Hulls & GEXF / GraphML Bridge (Delegates to atlas-hulls-export.js)
     ============================================================ */
  let _cachedHullsExportApi = null;
  function resolveHullsExportApi() {
    if (root && root.__MEMORY_ATLAS_HULLS_EXPORT__) {
      _cachedHullsExportApi = root.__MEMORY_ATLAS_HULLS_EXPORT__;
      return _cachedHullsExportApi;
    }
    if (_cachedHullsExportApi) return _cachedHullsExportApi;
    if (typeof require === "function") {
      try {
        const mod = require("./atlas-hulls-export.js");
        _cachedHullsExportApi = (mod && (mod.default || mod)) || null;
        return _cachedHullsExportApi;
      } catch (_) {
        /* fallback to pure helpers when running inside restricted sandboxes */
      }
    }
    return null;
  }

  function _normPt2(p) {
    if (!p) return null;
    const x = Array.isArray(p) ? Number(p[0]) : Number(p.x);
    const y = Array.isArray(p) ? Number(p[1]) : Number(p.y);
    return Number.isFinite(x) && Number.isFinite(y) ? [x, y] : null;
  }

  function _fallbackConvexHull2D(points) {
    const raw = [];
    if (Array.isArray(points)) {
      for (let i = 0; i < points.length; i += 1) {
        const p = _normPt2(points[i]);
        if (p) raw.push(p);
      }
    }
    if (raw.length <= 1) return raw;
    raw.sort((a, b) => (a[0] !== b[0] ? a[0] - b[0] : a[1] - b[1]));
    const uniq = [];
    for (let i = 0; i < raw.length; i += 1) {
      const prev = uniq[uniq.length - 1];
      if (!prev || Math.abs(raw[i][0] - prev[0]) > 1e-9 || Math.abs(raw[i][1] - prev[1]) > 1e-9) uniq.push(raw[i]);
    }
    if (uniq.length <= 2) return uniq;
    const cross = (o, a, b) => (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]);
    const lo = [], hi = [];
    for (let i = 0; i < uniq.length; i += 1) {
      while (lo.length >= 2 && cross(lo[lo.length - 2], lo[lo.length - 1], uniq[i]) <= 0) lo.pop();
      lo.push(uniq[i]);
    }
    for (let i = uniq.length - 1; i >= 0; i -= 1) {
      while (hi.length >= 2 && cross(hi[hi.length - 2], hi[hi.length - 1], uniq[i]) <= 0) hi.pop();
      hi.push(uniq[i]);
    }
    lo.pop();
    hi.pop();
    return lo.concat(hi);
  }

  function _fallbackExpandHullPolygon(pts, pad) {
    const poly = (Array.isArray(pts) ? pts : []).map(_normPt2).filter(Boolean);
    const n = poly.length;
    const m = Number.isFinite(Number(pad)) ? Math.max(0, Number(pad)) : 0.03;
    if (n <= 1 || m <= 0) return poly.map((p) => [p[0], p[1]]);
    let cx = 0, cy = 0;
    for (let i = 0; i < n; i += 1) { cx += poly[i][0]; cy += poly[i][1]; }
    cx /= n; cy /= n;
    return poly.map((p, idx) => {
      const dx = p[0] - cx, dy = p[1] - cy, len = Math.hypot(dx, dy);
      if (len > 1e-9) return [p[0] + (dx / len) * m, p[1] + (dy / len) * m];
      const ang = (Math.PI * 2 * idx) / n;
      return [p[0] + Math.cos(ang) * m, p[1] + Math.sin(ang) * m];
    });
  }

  function _fallbackBuildSmoothHullPath(pts, samplesPerSegment) {
    const poly = (Array.isArray(pts) ? pts : []).map(_normPt2).filter(Boolean);
    const n = poly.length;
    if (n <= 2) return poly.map((p) => [p[0], p[1]]);
    const segs = clamp(Math.round(Number(samplesPerSegment) || 8), 1, 32);
    const lerp2 = (a, b, t) => [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t];
    const out = [];
    for (let i = 0; i < n; i += 1) {
      const p0 = poly[(i - 1 + n) % n], p1 = poly[i], p2 = poly[(i + 1) % n], p3 = poly[(i + 2) % n];
      const t1 = Math.sqrt(Math.max(1e-6, Math.hypot(p1[0] - p0[0], p1[1] - p0[1])));
      const t2 = t1 + Math.sqrt(Math.max(1e-6, Math.hypot(p2[0] - p1[0], p2[1] - p1[1])));
      const t3 = t2 + Math.sqrt(Math.max(1e-6, Math.hypot(p3[0] - p2[0], p3[1] - p2[1])));
      const s01 = Math.max(1e-6, t1), s12 = Math.max(1e-6, t2 - t1), s23 = Math.max(1e-6, t3 - t2);
      const s02 = Math.max(1e-6, t2), s13 = Math.max(1e-6, t3 - t1);
      for (let s = 0; s < segs; s += 1) {
        const t = t1 + s12 * (s / segs);
        const a1 = lerp2(p0, p1, t / s01), a2 = lerp2(p1, p2, (t - t1) / s12), a3 = lerp2(p2, p3, (t - t2) / s23);
        const b1 = lerp2(a1, a2, t / s02), b2 = lerp2(a2, a3, (t - t1) / s13);
        out.push(lerp2(b1, b2, (t - t1) / s12));
      }
    }
    return out;
  }

  function _fallbackTrimRadialOutliers2D(points, percentile) {
    const raw = (Array.isArray(points) ? points : []).map(_normPt2).filter(Boolean);
    const n = raw.length;
    if (n < 6) return raw;
    const pct = clamp(Number.isFinite(Number(percentile)) ? Number(percentile) : 0.78, 0.45, 1.0);
    if (pct >= 0.999) return raw;
    const xs = raw.map((p) => p[0]).sort((a, b) => a - b);
    const ys = raw.map((p) => p[1]).sort((a, b) => a - b);
    const mid = (n / 2) | 0;
    const cx = n % 2 === 1 ? xs[mid] : (xs[mid - 1] + xs[mid]) * 0.5;
    const cy = n % 2 === 1 ? ys[mid] : (ys[mid - 1] + ys[mid]) * 0.5;
    const ranked = raw.map((pt) => ({ pt, d2: (pt[0] - cx) * (pt[0] - cx) + (pt[1] - cy) * (pt[1] - cy) }));
    ranked.sort((a, b) => a.d2 - b.d2);
    return ranked.slice(0, Math.max(4, Math.ceil(n * pct))).map((r) => r.pt);
  }

  function _fallbackBuildOrganicContour2D(pts, passes, samplesPerEdge) {
    const poly = (Array.isArray(pts) ? pts : []).map(_normPt2).filter(Boolean);
    if (poly.length <= 2) return poly.map((p) => [p[0], p[1]]);
    const iters = clamp(Math.round(Number(passes) || 2), 1, 4);
    let cur = poly.map((p) => [p[0], p[1]]);
    for (let pass = 0; pass < iters; pass += 1) {
      const m = cur.length;
      const next = new Array(m * 2);
      for (let i = 0; i < m; i += 1) {
        const a = cur[i], b = cur[(i + 1) % m];
        next[i * 2] = [a[0] * 0.75 + b[0] * 0.25, a[1] * 0.75 + b[1] * 0.25];
        next[i * 2 + 1] = [a[0] * 0.25 + b[0] * 0.75, a[1] * 0.25 + b[1] * 0.75];
      }
      cur = next;
    }
    const segs = clamp(Math.round(Number(samplesPerEdge) || 2), 1, 8);
    const m = cur.length;
    const out = [];
    for (let i = 0; i < m; i += 1) {
      const p0 = cur[(i - 1 + m) % m], p1 = cur[i], p2 = cur[(i + 1) % m];
      const m0 = [(p0[0] + p1[0]) * 0.5, (p0[1] + p1[1]) * 0.5];
      const m1 = [(p1[0] + p2[0]) * 0.5, (p1[1] + p2[1]) * 0.5];
      for (let s = 0; s < segs; s += 1) {
        const t = s / segs, iv = 1 - t;
        out.push([iv * iv * m0[0] + 2 * iv * t * p1[0] + t * t * m1[0], iv * iv * m0[1] + 2 * iv * t * p1[1] + t * t * m1[1]]);
      }
    }
    return out;
  }

  function _fallbackDrawTerritoryHulls2D(ctx, clusters, projectFn, opts) {
    if (!ctx || !Array.isArray(clusters) || !clusters.length || typeof projectFn !== "function") return 0;
    const o = opts || {};
    const isLight = Boolean(o.isLight);
    const fade = Number.isFinite(Number(o.fade)) ? clamp(Number(o.fade), 0, 1) : 1;
    if (fade <= 0.01) return 0;
    const fillCeil = isLight ? 0.08 : 0.06;
    const strokeCeil = isLight ? 0.34 : 0.26;
    const baseFillA = clamp(Number.isFinite(Number(o.fillAlpha)) ? Number(o.fillAlpha) : (isLight ? 0.068 : 0.050), 0, Math.min(fillCeil, isLight ? 0.075 : 0.055));
    const baseStrokeA = clamp(Number.isFinite(Number(o.strokeAlpha)) ? Number(o.strokeAlpha) : (isLight ? 0.26 : 0.20), 0, strokeCeil);
    const lineW = clamp(Number.isFinite(Number(o.lineWidth)) ? Number(o.lineWidth) : (isLight ? 1.15 : 1.05), 0.5, 2.0);
    const pal = Array.isArray(o.palette) && o.palette.length ? o.palette : [[118, 188, 255]];
    const hasFocId = o.focusedClusterId !== null && o.focusedClusterId !== undefined && o.focusedClusterId !== "";
    const anyFoc = hasFocId || clusters.some((c) => Boolean(c && c.focused));
    const dashPattern = Array.isArray(o.lineDash) ? o.lineDash : [6, 5];
    let drawn = 0;
    if (typeof ctx.save === "function") ctx.save();
    try {
      ctx.lineJoin = "round";
      ctx.lineCap = "round";
      for (let i = 0; i < clusters.length; i += 1) {
        const cl = clusters[i];
        let smooth = Array.isArray(cl && cl.smoothHull) && cl.smoothHull.length >= 3 ? cl.smoothHull : null;
        if (!smooth) {
          const raw = Array.isArray(cl && cl.points) && cl.points.length >= 3
            ? _fallbackConvexHull2D(_fallbackTrimRadialOutliers2D(cl.points, 0.78))
            : (Array.isArray(cl && cl.hull) && cl.hull.length >= 3 ? cl.hull.map(_normPt2).filter(Boolean) : null);
          if (!raw || raw.length < 3) continue;
          const padW = Number.isFinite(Number(o.padWorld)) ? Math.max(0, Number(o.padWorld)) : clamp((Number(cl.radius) || 0.18) * 0.08, 0.010, 0.032);
          smooth = _fallbackBuildOrganicContour2D(_fallbackExpandHullPolygon(raw, padW), 2, 2);
        }
        const pts = [];
        let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity, sumX = 0, sumY = 0;
        for (let k = 0; k < smooth.length; k += 1) {
          const pt = _normPt2(projectFn(smooth[k][0], smooth[k][1]));
          if (!pt) { pts.length = 0; break; }
          if (pt[0] < minX) minX = pt[0]; if (pt[0] > maxX) maxX = pt[0];
          if (pt[1] < minY) minY = pt[1]; if (pt[1] > maxY) maxY = pt[1];
          sumX += pt[0]; sumY += pt[1];
          pts.push(pt);
        }
        if (pts.length < 3 || (maxX - minX < 10 && maxY - minY < 10)) continue;
        const isFoc = Boolean(cl.focused) || (hasFocId && String(cl.id) === String(o.focusedClusterId));
        const scA = Number.isFinite(Number(cl.alphaScale)) ? clamp(Number(cl.alphaScale), 0, 1) : 1;
        const fA = anyFoc
          ? clamp((isFoc ? (isLight ? 0.072 : 0.054) : (isLight ? 0.022 : 0.015)) * fade * scA, 0, fillCeil)
          : clamp(baseFillA * fade * scA, 0, fillCeil);
        const sA = anyFoc
          ? clamp((isFoc ? (isLight ? 0.32 : 0.26) : 0.05) * fade * scA, 0, strokeCeil)
          : clamp(baseStrokeA * fade * scA, 0, strokeCeil);
        const rgb = Array.isArray(cl.color) && cl.color.length >= 3 ? cl.color : pal[Math.abs(Number(cl.id) || 0) % pal.length];
        ctx.beginPath();
        ctx.moveTo(pts[0][0], pts[0][1]);
        for (let k = 1; k < pts.length; k += 1) ctx.lineTo(pts[k][0], pts[k][1]);
        ctx.closePath();
        if (fA > 0.002) {
          if (typeof ctx.createRadialGradient === "function") {
            const scx = sumX / pts.length, scy = sumY / pts.length;
            const maxR = Math.max(12, Math.hypot((maxX - minX) * 0.5, (maxY - minY) * 0.5) * 1.05);
            const gr = ctx.createRadialGradient(scx, scy, 1, scx, scy, maxR);
            gr.addColorStop(0, rgba(rgb, fA));
            gr.addColorStop(0.58, rgba(rgb, fA * 0.34));
            gr.addColorStop(1, rgba(rgb, 0));
            ctx.fillStyle = gr;
          } else {
            ctx.fillStyle = rgba(rgb, fA);
          }
          ctx.fill();
        }
        if (sA > 0.002) {
          const auraA = clamp(Math.min(0.05, sA * 0.25), 0, strokeCeil);
          if (auraA > 0.004) {
            if (typeof ctx.setLineDash === "function") ctx.setLineDash([]);
            ctx.strokeStyle = rgba(rgb, auraA);
            ctx.lineWidth = isFoc ? 3.2 : 3.0;
            ctx.stroke();
          }
          if (typeof ctx.setLineDash === "function") ctx.setLineDash(isFoc ? [] : dashPattern);
          ctx.strokeStyle = rgba(rgb, sA);
          ctx.lineWidth = isFoc ? Math.min(2.0, lineW * 1.25) : lineW;
          ctx.stroke();
          if (typeof ctx.setLineDash === "function") ctx.setLineDash([]);
        }
        drawn += 1;
      }
    } finally {
      if (typeof ctx.setLineDash === "function") {
        try { ctx.setLineDash([]); } catch (_) { /* ignore */ }
      }
      if (typeof ctx.restore === "function") ctx.restore();
    }
    return drawn;
  }

  function _fallbackXmlEsc(s) {
    return String(s === null || s === undefined ? "" : s)
      .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F\uFFFE\uFFFF]/g, "")
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&apos;");
  }

  function coerceXmlExportPayload(input) {
    if (
      input &&
      typeof input === "object" &&
      (input.viewMode || input.graphData || input.vectorData) &&
      !Array.isArray(input.nodes) &&
      !Array.isArray(input.items) &&
      !input.columns
    ) {
      const payload = buildExportSubgraph(input);
      if (payload && payload.view_mode === "vector" && input.vectorData && Array.isArray(input.vectorData.knn_links)) {
        const cols = input.vectorData.columns || {};
        const ids = cols.id || [];
        const mask = input.vectorMask || null;
        const edges = [];
        for (let i = 0; i < input.vectorData.knn_links.length; i += 1) {
          const e = input.vectorData.knn_links[i];
          if (!Array.isArray(e) || e.length < 2) continue;
          const a = e[0], b = e[1];
          if (mask && (!mask[a] || !mask[b])) continue;
          if (ids[a] !== undefined && ids[b] !== undefined) {
            edges.push({
              id: "k" + i,
              source: String(ids[a]),
              target: String(ids[b]),
              weight: Number(e[2] || 0.5),
              relation: "semantic_knn",
              kind: "knn",
            });
          }
        }
        payload.edges = edges;
      }
      return payload;
    }
    return input || {};
  }

  function computeConvexHull2D(points) {
    const api = resolveHullsExportApi();
    return api && typeof api.computeConvexHull2D === "function"
      ? api.computeConvexHull2D(points)
      : _fallbackConvexHull2D(points);
  }

  function computeConcaveHull2D(points, opts) {
    const api = resolveHullsExportApi();
    return api && typeof api.computeConcaveHull2D === "function"
      ? api.computeConcaveHull2D(points, opts)
      : _fallbackConvexHull2D(points);
  }

  function expandHullPolygon(pts, pad) {
    const api = resolveHullsExportApi();
    return api && typeof api.expandHullPolygon === "function"
      ? api.expandHullPolygon(pts, pad)
      : _fallbackExpandHullPolygon(pts, pad);
  }

  function trimRadialOutliers2D(points, percentile) {
    const api = resolveHullsExportApi();
    return api && typeof api.trimRadialOutliers2D === "function"
      ? api.trimRadialOutliers2D(points, percentile)
      : _fallbackTrimRadialOutliers2D(points, percentile);
  }

  function buildSmoothHullPath(pts, samplesPerSegment) {
    const api = resolveHullsExportApi();
    return api && typeof api.buildSmoothHullPath === "function"
      ? api.buildSmoothHullPath(pts, samplesPerSegment)
      : _fallbackBuildSmoothHullPath(pts, samplesPerSegment);
  }

  function buildOrganicContour2D(pts, passes, samplesPerEdge) {
    const api = resolveHullsExportApi();
    return api && typeof api.buildOrganicContour2D === "function"
      ? api.buildOrganicContour2D(pts, passes, samplesPerEdge)
      : _fallbackBuildOrganicContour2D(pts, passes, samplesPerEdge);
  }

  function computeClusterOrganicHull2D(cl, trimPercentile, padWorld) {
    const api = resolveHullsExportApi();
    if (api && typeof api.computeClusterOrganicHull2D === "function") {
      return api.computeClusterOrganicHull2D(cl, trimPercentile, padWorld);
    }
    if (!cl) return null;
    const raw = Array.isArray(cl.points) && cl.points.length >= 3
      ? _fallbackConvexHull2D(_fallbackTrimRadialOutliers2D(cl.points, trimPercentile || 0.78))
      : (Array.isArray(cl.hull) && cl.hull.length >= 3 ? cl.hull.map(_normPt2).filter(Boolean) : null);
    if (!raw || raw.length < 3) return null;
    const padW = Number.isFinite(Number(padWorld)) ? Math.max(0, Number(padWorld)) : clamp((Number(cl.radius) || 0.18) * 0.08, 0.010, 0.032);
    const sm = _fallbackBuildOrganicContour2D(_fallbackExpandHullPolygon(raw, padW), 2, 2);
    return sm && sm.length >= 3 ? sm : null;
  }

  function drawTerritoryHulls2D(ctx, clusters, projectFn, opts) {
    const api = resolveHullsExportApi();
    return api && typeof api.drawTerritoryHulls2D === "function"
      ? api.drawTerritoryHulls2D(ctx, clusters, projectFn, opts)
      : _fallbackDrawTerritoryHulls2D(ctx, clusters, projectFn, opts);
  }

  function buildExportGexf(payloadOrState, opts) {
    const payload = coerceXmlExportPayload(payloadOrState);
    const api = resolveHullsExportApi();
    if (api && typeof api.buildAtlasGexf === "function") {
      return api.buildAtlasGexf(payload, opts);
    }
    const today = new Date().toISOString().slice(0, 10);
    return (
      '<?xml version="1.0" encoding="UTF-8"?>\n' +
      '<gexf xmlns="http://gexf.net/1.3" xmlns:viz="http://gexf.net/1.3/viz" version="1.3">\n' +
      '  <meta lastmodifieddate="' + _fallbackXmlEsc(today) + '"><creator>Memory Atlas</creator></meta>\n' +
      '  <graph mode="static" defaultedgetype="undirected"><nodes></nodes><edges></edges></graph>\n' +
      "</gexf>\n"
    );
  }

  function buildExportGraphML(payloadOrState, opts) {
    const payload = coerceXmlExportPayload(payloadOrState);
    const api = resolveHullsExportApi();
    if (api && typeof api.buildAtlasGraphML === "function") {
      return api.buildAtlasGraphML(payload, opts);
    }
    return (
      '<?xml version="1.0" encoding="UTF-8"?>\n' +
      '<graphml xmlns="http://graphml.graphdrawing.org/xmlns">\n' +
      '  <graph id="memory_atlas" edgedefault="undirected"></graph>\n' +
      "</graphml>\n"
    );
  }

  /* ============================================================
     Deterministic Subtle Deep-Space Background Dust
     ============================================================ */
  const COSMIC_DUST = [];
  for (let i = 0; i < 110; i += 1) {
    const s1 = Math.sin(i * 12.9898 + 78.233) * 43758.5453;
    const s2 = Math.sin(i * 39.3468 + 11.135) * 28461.1234;
    const s3 = Math.sin(i * 73.156 + 4.19) * 19283.74;
    COSMIC_DUST.push([
      s1 - Math.floor(s1),
      s2 - Math.floor(s2),
      0.45 + (s3 - Math.floor(s3)) * 0.75,
      0.06 + (s3 - Math.floor(s3)) * 0.14,
    ]);
  }

  /* ============================================================
     HTML Skeleton Template (Single-Row Sleek HUD + Popover + Studios)
     ============================================================ */
  function renderAtlasMarkup() {
    const now = new Date();
    const defaultPcTitle = "记忆星图 · " + now.getFullYear() + "年" + (now.getMonth() + 1) + "月";

    return (
      '<section class="atlas-root" id="atlasRoot" data-atlas-stage="dark" data-atlas-star-colorway="observatory" aria-label="记忆星图工作台">' +
        '<div class="atlas-stage" id="atlasStage">' +
          '<canvas class="atlas-canvas" id="atlasCanvas2d" tabindex="0" role="img" aria-label="记忆图谱画布，按 J/K 浏览主题组，按 I 键打开可搜索索引目录"></canvas>' +
          '<canvas class="atlas-canvas-3d" id="atlasCanvas3d" tabindex="0" hidden role="img" aria-label="记忆图谱三维空间画布，按 J/K 浏览星团，方向键旋转视角"></canvas>' +
          '<canvas class="atlas-hud-canvas-3d" id="atlasHudCanvas3d" hidden aria-hidden="true"></canvas>' +
          '<div class="atlas-overlay-labels" id="atlasOverlayLabels" aria-hidden="true"></div>' +
          '<button class="atlas-compass-3d" id="atlasCompass3d" type="button" hidden aria-label="三维方位罗盘，点击回正北视角" data-atlas-tip="三维方位罗盘 · 点击平滑回正北 (R)">' +
            '<svg class="atlas-compass-svg" viewBox="0 0 36 36" width="36" height="36" aria-hidden="true">' +
              '<circle cx="18" cy="18" r="15" fill="none" stroke="currentColor" stroke-width="1" opacity="0.28"/>' +
              '<g class="atlas-compass-needle" id="atlasCompassNeedle">' +
                '<polygon points="18,4 21.2,18 18,15.6 14.8,18" fill="var(--accent)"/>' +
                '<polygon points="18,32 20.6,18 18,20.4 15.4,18" fill="currentColor" opacity="0.38"/>' +
                '<circle cx="18" cy="18" r="2.2" fill="currentColor" opacity="0.88"/>' +
              "</g>" +
            "</svg>" +
            '<span class="atlas-compass-n" aria-hidden="true">N</span>' +
          "</button>" +
          '<div class="atlas-sr-only" id="atlasLiveRegion" aria-live="polite"></div>' +
        "</div>" +

        /* Single-Row Swiss Editorial Top Bar (Collapses to ~42px Native Mobile Bar on <=768px) */
        '<div class="atlas-hud-top" id="atlasHudTop">' +
          '<div class="atlas-hud-group">' +
            '<div class="atlas-seg" role="tablist" aria-label="视图模式">' +
              '<button class="atlas-seg-btn is-active" type="button" role="tab" aria-selected="true" data-atlas-mode="vector" data-atlas-tip="按记忆语义相近度排布，内容相近的片段彼此靠近 (快捷键 V)"><span class="atlas-lbl-full">语义分布</span><span class="atlas-lbl-short">语义</span></button>' +
              '<button class="atlas-seg-btn" type="button" role="tab" aria-selected="false" data-atlas-mode="graph" data-atlas-tip="展示人物、群聊与常聊主题之间的关联结构 (快捷键 G)"><span class="atlas-lbl-full">关系图谱</span><span class="atlas-lbl-short">图谱</span></button>' +
            "</div>" +
            '<div class="atlas-seg" role="group" aria-label="维度切换">' +
              '<button class="atlas-seg-btn is-active" type="button" data-atlas-dim="2d" data-atlas-tip="平面视图，适合快速浏览、筛选与点选 (快捷键 2)"><span class="atlas-lbl-full">平面 2D</span><span class="atlas-lbl-short">2D</span></button>' +
              '<button class="atlas-seg-btn" type="button" data-atlas-dim="3d" data-atlas-tip="三维空间视图，支持自由旋转与缩放观察聚类结构 (快捷键 3)"><span class="atlas-lbl-full">立体 3D</span><span class="atlas-lbl-short">3D</span></button>' +
            "</div>" +
          "</div>" +

          '<div class="atlas-search-wrap">' +
            '<input id="atlasProbeInput" type="search" placeholder="搜索记忆片段、主题或关键词… (/)" autocomplete="off" />' +
            '<button class="atlas-search-clear" id="atlasProbeClear" type="button" hidden aria-label="清空检索">×</button>' +
            '<button class="atlas-search-btn" id="atlasProbeBtn" type="button" data-atlas-tip="按语义相近度定位相关记忆并显示关联线">检索</button>' +
          "</div>" +

          '<div class="atlas-hud-group">' +
            '<button class="atlas-mobile-icon-btn" type="button" id="atlasMobileSearchToggle" aria-expanded="false" aria-label="打开语义检索">' + atlasIcon("search") + "</button>" +
            '<button class="atlas-pill-btn atlas-desktop-only" type="button" id="atlasFilterToggle" aria-expanded="false" data-atlas-tip="按私聊或群聊、人物、重要度、情绪等条件实时筛选">筛选</button>' +
            '<button class="atlas-pill-btn" type="button" id="atlasViewMenuToggle" aria-expanded="false" data-atlas-tip="切换排布方式、画面风格、连线样式、全量目录与画质"><span class="atlas-lbl-full">视图 ' + atlasIcon("chevronDown", "is-xs") + '</span><span class="atlas-lbl-short" aria-label="更多设置">' + atlasIcon("sliders") + "</span></button>" +
            '<button class="atlas-pill-btn atlas-desktop-only" type="button" id="atlasTimelineToggle" aria-expanded="false" data-atlas-tip="按月份回放记忆随时间的累积过程">时光轴</button>' +
            '<button class="atlas-pill-btn atlas-desktop-only" type="button" id="atlasExportPngBtn" data-atlas-tip="将当前视图导出为高清图版或桌面/手机壁纸">导出图版</button>' +
          "</div>" +
        "</div>" +

        /* 「视图」Settings Popover (Bottom Sheet on <=768px) */
        '<div class="atlas-view-popover" id="atlasViewPopover" hidden role="region" aria-label="视图与工具设置">' +
          '<button type="button" class="atlas-popover-grabber" id="atlasPopoverGrabber" aria-label="下滑或轻点收起视图设置"><span class="atlas-popover-grabber-pill" aria-hidden="true"></span></button>' +
          '<div class="atlas-pop-section atlas-mobile-sheet-quick">' +
            '<div class="atlas-pop-title">常用功能</div>' +
            '<button class="atlas-pill-btn" type="button" id="atlasMobFilterBtn">多维筛选</button>' +
            '<button class="atlas-pill-btn" type="button" id="atlasMobTimelineBtn">时光轴回放</button>' +
            '<button class="atlas-pill-btn" type="button" id="atlasMobPostcardBtn">导出图版</button>' +
            '<button class="atlas-pill-btn is-active" type="button" id="atlasMobMotionBtn">' + atlasIcon("pause") + "<span>暂停漂移</span></button>" +
          "</div>" +
          '<div class="atlas-pop-section" id="atlasSubModeWrap">' +
            '<div class="atlas-pop-title">节点排布</div>' +
            '<button class="atlas-pop-option is-active" type="button" data-atlas-proj="manifold">' +
              '<span class="atlas-pop-option-head"><span>语义聚类（推荐）</span></span>' +
              '<span class="atlas-pop-option-sub">按语义相近度自然分组，层次分明便于浏览</span>' +
            "</button>" +
            '<button class="atlas-pop-option" type="button" data-atlas-proj="pca">' +
              '<span class="atlas-pop-option-head"><span>正交语义坐标</span></span>' +
              '<span class="atlas-pop-option-sub">严格按高维语义距离正交投影，不额外拉散，适合精确对比</span>' +
            "</button>" +
          "</div>" +

          '<div class="atlas-pop-section" id="atlasGraphTierWrap" hidden>' +
            '<div class="atlas-pop-title">关系范围</div>' +
            '<button class="atlas-pop-option is-active" type="button" data-atlas-tier="macro">' +
              '<span class="atlas-pop-option-head"><span>核心关系网（推荐）</span></span>' +
              '<span class="atlas-pop-option-sub">只展示最常聊的核心人物、群聊与主题，清爽流畅不卡顿</span>' +
            "</button>" +
            '<button class="atlas-pop-option" type="button" data-atlas-tier="full">' +
              '<span class="atlas-pop-option-head"><span>完整关系网</span></span>' +
              '<span class="atlas-pop-option-sub">展开更多细节话题节点与关联脉络</span>' +
            "</button>" +
            '<button class="atlas-pop-option" type="button" id="atlasEgoScopeBtn">' +
              '<span class="atlas-pop-option-head"><span>只看所选周边</span><span class="mono" id="atlasHopsBtn">1 层关系</span></span>' +
              '<span class="atlas-pop-option-sub">选中某人或主题后，只聚焦与 TA 直接相连的 1～2 层关系</span>' +
            "</button>" +
          "</div>" +

          '<div class="atlas-pop-section">' +
            '<div class="atlas-pop-title">画面与连线</div>' +
            '<div class="atlas-edge-ctl">' +
              '<div class="atlas-pop-subrow">' +
                '<span class="atlas-pop-sublabel">画面风格</span>' +
                '<span class="atlas-pop-subhint" id="atlasColorwayHint">天文星表（默认）</span>' +
              "</div>" +
              '<div class="atlas-edge-seg atlas-colorway-seg" role="radiogroup" aria-label="画面风格">' +
                '<button class="atlas-edge-seg-btn is-active" type="button" role="radio" aria-checked="true" data-atlas-colorway="observatory" title="天文星表（默认）：低饱和矿物色、极微辉光与锐利点位，沉静耐看">天文星表</button>' +
                '<button class="atlas-edge-seg-btn" type="button" role="radio" aria-checked="false" data-atlas-colorway="archival_ivory" title="宣纸图版：温润浅色纸本底图与传统矿彩点位，零辉光印版质感">宣纸图版</button>' +
                '<button class="atlas-edge-seg-btn" type="button" role="radio" aria-checked="false" data-atlas-colorway="spectrum" title="语义星彩：十色主题分区与克制暗场辉光，直观区分不同语义群">语义星彩</button>' +
                '<button class="atlas-edge-seg-btn" type="button" role="radio" aria-checked="false" data-atlas-colorway="obsidian_gold" title="鎏金星河：深黑曜石底幕、暖金星核与银蓝旋臂，更具夜空层次">鎏金星河</button>' +
              "</div>" +
              '<div class="atlas-pop-subrow">' +
                '<span class="atlas-pop-sublabel">连线风格</span>' +
                '<span class="atlas-pop-subhint" id="atlasEdgeStyleHint">主题连线（默认）</span>' +
              "</div>" +
              '<div class="atlas-edge-seg" role="radiogroup" aria-label="连线风格">' +
                '<button class="atlas-edge-seg-btn is-active" type="button" role="radio" aria-checked="true" data-atlas-edge-style="ribbon" aria-label="主题连线（默认）" title="主题连线（显示相近主题间的细线关联）">主题连线</button>' +
                '<button class="atlas-edge-seg-btn" type="button" role="radio" aria-checked="false" data-atlas-edge-style="crisp" aria-label="完整骨架（高对比）" title="完整骨架（高对比）：显示更清晰的主题骨架与次级连线">完整骨架</button>' +
                '<button class="atlas-edge-seg-btn" type="button" role="radio" aria-checked="false" data-atlas-edge-style="focus" aria-label="仅聚焦连线" title="仅悬停或选中时显示连线">仅聚焦连线</button>' +
              "</div>" +
              '<div class="atlas-edge-slider-row">' +
                '<label class="atlas-pop-sublabel" for="atlasEdgeBrightness">连线亮度</label>' +
                '<input class="atlas-edge-range" id="atlasEdgeBrightness" type="range" min="40" max="180" step="10" value="100" aria-label="连线亮度" />' +
                '<span class="atlas-edge-bri-val mono" id="atlasEdgeBrightnessVal">100%</span>' +
              "</div>" +
            "</div>" +
            '<div class="atlas-pop-grid">' +
              '<button class="atlas-pill-btn is-active" type="button" id="atlasNebulaBtn" aria-pressed="true"><span class="atlas-toggle-dot" aria-hidden="true"></span><span>星团底雾</span></button>' +
              '<button class="atlas-pill-btn" type="button" id="atlasHullsBtn" aria-pressed="false"><span class="atlas-toggle-dot" aria-hidden="true"></span><span>社群疆域</span></button>' +
              '<button class="atlas-pill-btn" type="button" id="atlasPerfBtn">高清画质</button>' +
              '<button class="atlas-pill-btn" type="button" id="atlasIndexToggle" aria-expanded="false">全量目录 (I)</button>' +
            "</div>" +
            '<div class="atlas-tier-note" id="atlasPerfTierBadge" hidden></div>' +
          "</div>" +

          '<div class="atlas-pop-section">' +
            '<div class="atlas-pop-title">视角与工具</div>' +
            '<div class="atlas-pop-grid">' +
              '<button class="atlas-pill-btn" type="button" id="atlasCamBackBtn" disabled>← 上一视角</button>' +
              '<button class="atlas-pill-btn" type="button" id="atlasCamFwdBtn" disabled>下一视角 →</button>' +
              '<button class="atlas-pill-btn" type="button" id="atlasDefaultsBtn">默认显示设置</button>' +
              '<button class="atlas-pill-btn" type="button" id="atlasExportJsonBtn">导出数据 JSON</button>' +
              '<button class="atlas-pill-btn" type="button" id="atlasHelpBtn">快捷键 (?)</button>' +
            "</div>" +
          "</div>" +
        "</div>" +

        /* Custom Hover Tooltip for Top-Bar & Dock Controls */
        '<div class="atlas-btn-tip" id="atlasBtnTip" hidden role="tooltip"></div>' +

        /* Centered Non-Overlapping Status Banner (single-row compact bar on mobile) */
        '<div class="atlas-banner atlas-graph-banner" id="atlasBanner" hidden>' +
          '<span class="atlas-banner-dot"></span>' +
          '<span class="atlas-banner-text" id="atlasBannerText"></span>' +
          '<button class="atlas-banner-action" id="atlasBannerAction" type="button" hidden></button>' +
          '<button class="atlas-search-clear" id="atlasBannerClose" type="button" aria-label="收起提示">×</button>' +
        "</div>" +

        '<div class="atlas-geo-spot-pill" id="atlasGeoSpotPill" hidden role="region" aria-label="地点记忆筛选">' +
          '<span class="atlas-geo-spot-pin" aria-hidden="true">' + atlasIcon("mapPin", "is-xs") + "</span>" +
          '<span class="atlas-geo-spot-label" id="atlasGeoSpotLabel"></span>' +
          '<div class="atlas-geo-spot-nav" id="atlasGeoSpotNav" hidden>' +
            '<button class="atlas-geo-spot-btn" type="button" id="atlasGeoSpotPrev" aria-label="上一条地点记忆" title="上一条">' + atlasIcon("chevronLeft", "is-xs") + "</button>" +
            '<span class="atlas-geo-spot-counter mono" id="atlasGeoSpotCounter">1/1</span>' +
            '<button class="atlas-geo-spot-btn" type="button" id="atlasGeoSpotNext" aria-label="下一条地点记忆" title="下一条">' + atlasIcon("chevronRight", "is-xs") + "</button>" +
          "</div>" +
          '<button class="atlas-geo-spot-clear" type="button" id="atlasGeoSpotClear" aria-label="清除地点筛选">× 清除</button>' +
        "</div>" +

        /* Collapsible Multi-Facet Filter Drawer */
        '<div class="atlas-filters" id="atlasFilters" hidden aria-label="多维实时筛选">' +
          '<div class="atlas-filter-field"><label for="atlasFColor">着色维度</label>' +
            '<select id="atlasFColor"><option value="cluster">按主题分组（推荐）</option><option value="scope">按私聊 / 群聊</option><option value="type">按记忆类型</option><option value="time">按时间远近</option><option value="emotion">按情绪印记</option></select></div>' +
          '<div class="atlas-filter-field"><label for="atlasFScope">来源场景</label>' +
            '<select id="atlasFScope"><option value="">全部场景</option><option value="private">私聊</option><option value="group">群聊</option><option value="personal">角色个人</option></select></div>' +
          '<div class="atlas-filter-field"><label for="atlasFBot">归属助手</label>' +
            '<select id="atlasFBot"><option value="">全部助手</option></select></div>' +
          '<div class="atlas-filter-field"><label for="atlasFPerson">关联人物</label>' +
            '<select id="atlasFPerson"><option value="">全部人物</option></select></div>' +
          '<div class="atlas-filter-field"><label for="atlasFSession">会话窗口</label>' +
            '<select id="atlasFSession"><option value="">全部会话</option></select></div>' +
          '<div class="atlas-filter-field"><label for="atlasFType">记忆类型</label>' +
            '<select id="atlasFType"><option value="">全部类型</option></select></div>' +
          '<div class="atlas-filter-field"><label for="atlasFDur">留存级别</label>' +
            '<select id="atlasFDur"><option value="0">全部级别</option><option value="4">仅刻骨置顶</option><option value="3">长效留存以上</option><option value="2">普通以上</option></select></div>' +
          '<div class="atlas-filter-field"><label for="atlasFEmotion">情绪印记</label>' +
            '<select id="atlasFEmotion"><option value="">全部情绪</option><option value="warm">温暖时刻</option><option value="scar">敏感心事</option><option value="vulnerable">脆弱时刻</option></select></div>' +
          '<div class="atlas-filter-field"><label for="atlasFImp"><span>最低重要度</span><span id="atlasFImpVal" class="mono">0%</span></label>' +
            '<input id="atlasFImp" type="range" min="0" max="90" step="5" value="0" /></div>' +
          '<div class="atlas-filter-checks">' +
            '<div style="display:flex;flex-wrap:wrap;gap:14px">' +
              '<label class="atlas-check"><input type="checkbox" id="atlasFArchived" /> 包含已归档记忆</label>' +
              '<label class="atlas-check"><input type="checkbox" id="atlasFCues" /> 高级：显示内部检索线索</label>' +
            "</div>" +
            '<div style="display:flex;gap:6px">' +
              '<button class="atlas-pill-btn" type="button" id="atlasRebuildBtn">重建布局</button>' +
              '<button class="atlas-pill-btn" type="button" id="atlasResetFiltersBtn">重置筛选</button>' +
            "</div>" +
          "</div>" +
        "</div>" +

        /* Virtualized Searchable Node & Memory Index (I key) */
        '<aside class="atlas-index-panel" id="atlasIndexPanel" hidden aria-label="全量索引目录">' +
          '<div class="atlas-index-head">' +
            '<div class="atlas-index-title-row">' +
              '<h3 id="atlasIndexTitle">记忆索引目录</h3>' +
              '<button class="atlas-search-clear" type="button" id="atlasIndexClose" aria-label="关闭目录">×</button>' +
            "</div>" +
            '<div class="atlas-index-controls">' +
              '<input id="atlasIndexSearch" type="search" placeholder="搜索全部记忆、人物或主题…" autocomplete="off" />' +
              '<select id="atlasIndexSort" aria-label="排序方式">' +
                '<option value="weight">按分量/重要度</option>' +
                '<option value="time">按时间</option>' +
                '<option value="degree">按关联度</option>' +
                '<option value="name">按名称</option>' +
              "</select>" +
            "</div>" +
          "</div>" +
          '<div class="atlas-index-viewport" id="atlasIndexViewport" tabindex="0">' +
            '<div class="atlas-index-spacer" id="atlasIndexSpacer">' +
              '<div class="atlas-index-items" id="atlasIndexItems"></div>' +
            "</div>" +
          "</div>" +
        "</aside>" +

        /* Semantic Retrieval Results Floating Card */
        '<aside class="atlas-probe-panel" id="atlasProbePanel" hidden aria-label="语义检索结果">' +
          '<div class="atlas-probe-head">' +
            '<div class="atlas-probe-head-top">' +
              '<div class="atlas-probe-query-row">' +
                '<span class="atlas-probe-spark" aria-hidden="true">' + atlasIcon("reticle") + "</span>" +
                '<span class="atlas-probe-query" id="atlasProbeTitle">语义检索</span>' +
              "</div>" +
              '<button class="atlas-search-clear" type="button" id="atlasProbePanelClose" aria-label="关闭检索结果">×</button>' +
            "</div>" +
            '<div class="atlas-probe-meta-row" id="atlasProbeMetaRow"></div>' +
          "</div>" +
          '<div class="atlas-probe-toolbar" id="atlasProbeToolbar">' +
            '<button class="atlas-probe-tool-btn is-primary" type="button" id="atlasProbeFocusAllBtn">聚焦全部</button>' +
            '<button class="atlas-probe-tool-btn" type="button" id="atlasProbeToMicroBtn">显微镜深入 ›</button>' +
            '<button class="atlas-probe-tool-btn is-clear" type="button" id="atlasProbeClearBtn">清除</button>' +
          "</div>" +
          '<div class="atlas-probe-list" id="atlasProbeList" role="listbox" aria-label="检索命中列表"></div>' +
        "</aside>" +

        /* Bottom HUD: Timeline Dock + Telemetry/Legend + 4-Button Dock */
        '<div class="atlas-hud-bottom" id="atlasHudBottom">' +
          '<div class="atlas-timeline" id="atlasTimeline" hidden aria-label="时光轴记忆累积回放">' +
            '<div class="atlas-timeline-head">' +
              '<div class="atlas-timeline-left">' +
                '<button class="atlas-tl-play-btn" type="button" id="atlasTlPlay" aria-label="播放或暂停时光轴" data-atlas-tip="按月份回放记忆随时间的累积过程 (Space)">' + atlasIcon("play") + "</button>" +
                '<div class="atlas-tl-readout">' +
                  '<div class="atlas-tl-date-big" id="atlasTlRangeLabel">全部时间</div>' +
                  '<div class="atlas-tl-lit-sub" id="atlasTlLitCount">已载入全部记忆</div>' +
                "</div>" +
              "</div>" +
              '<div class="atlas-tl-actions">' +
                '<div class="atlas-tl-speeds" role="group" aria-label="回放倍速">' +
                  '<button class="atlas-tl-speed-pill is-active" type="button" data-tl-speed="1">1×</button>' +
                  '<button class="atlas-tl-speed-pill" type="button" data-tl-speed="2">2×</button>' +
                  '<button class="atlas-tl-speed-pill" type="button" data-tl-speed="4">4×</button>' +
                "</div>" +
                '<button class="atlas-tl-jump-btn" type="button" id="atlasTlJumpStart">起点</button>' +
                '<button class="atlas-tl-jump-btn" type="button" id="atlasTlJumpPeak">最热月份</button>' +
                '<button class="atlas-tl-jump-btn" type="button" id="atlasTlReset">至今</button>' +
                '<button class="atlas-search-clear" type="button" id="atlasTlClose" aria-label="关闭时光轴">×</button>' +
              "</div>" +
            "</div>" +
            '<div class="atlas-timeline-chart-wrap">' +
              '<div class="atlas-timeline-bars" id="atlasTlBars" role="group" aria-label="记忆密度迷你直方图，横向拖拉双向刷选时间区间，双击还原全时间段">' +
                '<canvas class="atlas-tl-hist-canvas" id="atlasTlHistCanvas" height="36" aria-hidden="true"></canvas>' +
                '<div class="atlas-tl-brush-window" id="atlasTlBrushWindow" hidden>' +
                  '<span class="atlas-tl-brush-handle is-left" data-tl-handle="start" role="slider" tabindex="0" aria-label="调整起始时间"></span>' +
                  '<span class="atlas-tl-brush-handle is-right" data-tl-handle="end" role="slider" tabindex="0" aria-label="调整结束时间"></span>' +
                "</div>" +
                '<div class="atlas-tl-track" id="atlasTlTrack" aria-hidden="true"><div class="atlas-tl-track-fill" id="atlasTlTrackFill"></div></div>' +
              "</div>" +
              '<div class="atlas-timeline-foot"><span id="atlasTlMinLabel">—</span><span class="atlas-tl-topic-stats" id="atlasTlHoverHint">拖拉直方图双向刷选任意时段 · 双击还原全部</span><span id="atlasTlMaxLabel">—</span></div>' +
              '<div class="atlas-timeline-sliders" hidden>' +
                '<input id="atlasTlStart" type="range" min="0" max="100" value="0" aria-label="起始月份" />' +
                '<input id="atlasTlEnd" type="range" min="0" max="100" value="100" aria-label="结束月份" />' +
              "</div>" +
            "</div>" +
          "</div>" +

          '<div class="atlas-bottom-row" id="atlasBottomRow">' +
            '<div class="atlas-bottom-left" id="atlasBottomLeft">' +
              '<button class="atlas-pill-btn atlas-mobile-only" type="button" id="atlasMobileLegendToggle" aria-expanded="false" aria-haspopup="dialog" aria-controls="atlasLegendPopover">图例</button>' +
              '<div class="atlas-glass-bar atlas-telemetry-bar" id="atlasTelemetryBar">' +
                '<button class="atlas-stat-capsule" type="button" id="atlasStatCapsule" aria-expanded="false" aria-haspopup="dialog" aria-controls="atlasStatPopover" data-atlas-tip="点击查看完整图谱统计与性能档位"><span class="atlas-stat-dot" id="atlasStatDot"></span><span class="atlas-stat-text" id="atlasStatText">加载中…</span></button>' +
                '<span class="atlas-sync-chip" id="atlasSyncChip" hidden aria-live="polite"><span class="atlas-sync-dot" aria-hidden="true"></span><span>后台更新中…</span></span>' +
                '<span class="atlas-dock-sep atlas-telemetry-sep" id="atlasTelemetrySep" aria-hidden="true"></span>' +
                '<div class="atlas-legend" id="atlasLegend" aria-label="交互式图例（点击只看该分类，Shift+点击隐藏）"></div>' +
                '<button class="atlas-legend-more" type="button" id="atlasLegendMoreBtn" hidden aria-expanded="false" aria-haspopup="dialog" aria-controls="atlasLegendPopover" data-atlas-tip="展开全部分组与分类筛选"></button>' +
              "</div>" +
              '<div class="atlas-bottom-popover atlas-stat-popover" id="atlasStatPopover" hidden role="dialog" aria-label="图谱完整统计与性能档位"></div>' +
              '<div class="atlas-bottom-popover atlas-legend-popover" id="atlasLegendPopover" hidden role="dialog" aria-label="全部分组与分类筛选"></div>' +
            "</div>" +
            '<div class="atlas-glass-bar atlas-dock-bar" id="atlasDockBar" aria-label="画布控制">' +
              '<button class="atlas-pill-btn atlas-desktop-only" type="button" id="atlasMotionBtn" aria-pressed="false" data-atlas-tip="暂停或恢复画面缓慢漂移 (Space)">' + atlasIcon("pause") + "<span>暂停漂移</span></button>" +
              '<span class="atlas-dock-sep atlas-desktop-only" aria-hidden="true"></span>' +
              '<button class="atlas-pill-btn" type="button" id="atlasResetCamBtn" data-atlas-tip="回到全景默认视角 (R)">' + atlasIcon("reset") + "<span>复位</span></button>" +
              '<span class="atlas-dock-sep" aria-hidden="true"></span>' +
              '<button class="atlas-pill-btn" type="button" id="atlasStageThemeBtn" aria-pressed="false" aria-label="当前深色画布（独立于宿主主题），点击切换浅色画布" data-atlas-tip="当前：深色画布（独立于宿主主题）· 点击切换浅色画布"><span class="atlas-lbl-full">' + atlasIcon("sun") + '<span>浅色</span></span><span class="atlas-lbl-short">' + atlasIcon("sun") + "<span>浅色</span></span></button>" +
              '<span class="atlas-dock-sep" aria-hidden="true"></span>' +
              '<button class="atlas-pill-btn" type="button" id="atlasImmersiveBtn" aria-pressed="false" data-atlas-tip="隐藏周边工具栏，全屏浏览 (H)">' + atlasIcon("expand") + "<span>全屏</span></button>" +
            "</div>" +
          "</div>" +
        "</div>" +

        '<button class="atlas-pill-btn atlas-immersive-exit" type="button" id="atlasImmersiveExit" hidden>退出全屏 (H)</button>' +

        /* Hover Preview Floating Tooltip (180ms dwell) */
        '<div class="atlas-tooltip" id="atlasTooltip" hidden role="tooltip">' +
          '<div class="atlas-tooltip-head"><span id="atlasTipKind"></span><span id="atlasTipTime" class="mono"></span></div>' +
          '<div class="atlas-tooltip-title" id="atlasTipTitle"></div>' +
          '<div class="atlas-tooltip-meta" id="atlasTipMeta"></div>' +
        "</div>" +

        /* Export Plate Modal */
        '<div class="atlas-postcard-overlay" id="atlasPostcardModal" hidden role="dialog" aria-modal="true" aria-label="导出图版">' +
          '<div class="atlas-postcard-card">' +
            '<div class="atlas-index-title-row"><h3>导出图版</h3><button class="atlas-search-clear" type="button" id="atlasPcClose" aria-label="关闭导出图版">×</button></div>' +
            '<div class="atlas-postcard-body">' +
              '<div class="atlas-postcard-preview-box">' +
                '<canvas class="atlas-postcard-preview" id="atlasPcPreview" width="640" height="480"></canvas>' +
              "</div>" +
              '<div class="atlas-postcard-controls">' +
                '<div class="atlas-pc-field"><span>画面比例</span>' +
                  '<div class="atlas-pc-ratios">' +
                    '<button class="atlas-pc-ratio-btn" type="button" data-pc-ratio="16:9">16:9 桌面</button>' +
                    '<button class="atlas-pc-ratio-btn is-active" type="button" data-pc-ratio="4:3">4:3 图版</button>' +
                    '<button class="atlas-pc-ratio-btn" type="button" data-pc-ratio="9:16">9:16 竖屏</button>' +
                  "</div>" +
                "</div>" +
                '<label class="atlas-pc-field"><span>主标题</span><input id="atlasPcTitle" type="text" maxlength="40" value="' + esc(defaultPcTitle) + '" /></label>' +
                '<label class="atlas-pc-field"><span>副标题 / 备注（可选）</span><input id="atlasPcQuote" type="text" maxlength="54" placeholder="例如：2026 年度记忆索引归档" /></label>' +
                '<div class="atlas-pc-toggles">' +
                  '<label class="atlas-check"><input type="checkbox" id="atlasPcFrame" checked /> 细线装裱框</label>' +
                  '<label class="atlas-check"><input type="checkbox" id="atlasPcStats" checked /> 底部统计注记</label>' +
                  '<label class="atlas-check"><input type="checkbox" id="atlasPcSeal" checked /> 传统色朱文印记</label>' +
                "</div>" +
                '<div class="atlas-pc-actions">' +
                  '<button class="atlas-pc-primary" type="button" id="atlasPcDownloadPng">保存 2× 高清图版 (PNG)</button>' +
                  '<button class="atlas-pill-btn" type="button" id="atlasPcDownloadJson">导出结构化数据 (JSON)</button>' +
                  '<button class="atlas-pill-btn" type="button" id="atlasPcDownloadGexf">导出图谱 (GEXF)</button>' +
                  '<button class="atlas-pill-btn" type="button" id="atlasPcDownloadGraphml">导出图谱 (GraphML)</button>' +
                "</div>" +
              "</div>" +
            "</div>" +
          "</div>" +
        "</div>" +

        /* Startup Display Defaults Modal */
        '<div class="atlas-defaults-overlay" id="atlasDefaultsModal" hidden role="dialog" aria-modal="true" aria-label="默认显示设置">' +
          '<div class="atlas-defaults-card">' +
            '<div class="atlas-defaults-header">' +
              '<div class="atlas-index-title-row"><h3>默认显示设置</h3><button class="atlas-search-clear" type="button" id="atlasDefaultsClose" aria-label="关闭默认显示设置">×</button></div>' +
              '<p class="atlas-defaults-lead">配置每次打开记忆星图时的默认显示偏好，保存后将持久保存在插件数据目录中。</p>' +
            "</div>" +
            '<div class="atlas-defaults-body">' +
              '<div class="atlas-defaults-section">' +
                '<h4 class="atlas-defaults-section-title">启动视图与维度</h4>' +
                '<div class="atlas-defaults-grid">' +
                  '<label class="atlas-defaults-field"><span>默认维度</span>' +
                    '<select id="atlasDefDimMode"><option value="2d">平面 2D</option><option value="3d">立体 3D</option></select></label>' +
                  '<label class="atlas-defaults-field"><span>默认视图</span>' +
                    '<select id="atlasDefViewMode"><option value="vector">语义分布</option><option value="graph">关系图谱</option></select></label>' +
                  '<label class="atlas-defaults-field"><span>语义投影方式</span>' +
                    '<select id="atlasDefProjectionMode"><option value="manifold">语义聚类（推荐）</option><option value="pca">正交语义坐标</option></select></label>' +
                  '<label class="atlas-defaults-field"><span>图谱展开层级</span>' +
                    '<select id="atlasDefGraphTier"><option value="macro">宏观关系（默认）</option><option value="full">完整图谱</option></select></label>' +
                "</div>" +
              "</div>" +
              '<div class="atlas-defaults-section">' +
                '<h4 class="atlas-defaults-section-title">星图视觉与图层</h4>' +
                '<div class="atlas-defaults-grid">' +
                  '<label class="atlas-defaults-field"><span>画面风格</span>' +
                    '<select id="atlasDefStarColorway"><option value="observatory">天文星表（默认）</option><option value="archival_ivory">宣纸图版</option><option value="spectrum">语义星彩</option><option value="obsidian_gold">鎏金星河</option></select></label>' +
                  '<label class="atlas-defaults-field"><span>画布明暗（独立于宿主主题）</span>' +
                    '<select id="atlasDefStageTheme"><option value="dark">深色画布</option><option value="light">浅色画布</option></select></label>' +
                  '<label class="atlas-defaults-field"><span>默认着色维度</span>' +
                    '<select id="atlasDefColorBy"><option value="cluster">按主题分组（推荐）</option><option value="scope">按私聊 / 群聊</option><option value="type">按记忆类型</option><option value="time">按时间远近</option><option value="emotion">按情绪印记</option></select></label>' +
                "</div>" +
                '<div class="atlas-defaults-checks">' +
                  '<label class="atlas-check"><input type="checkbox" id="atlasDefShowNebula" checked /> 星团底雾</label>' +
                  '<label class="atlas-check"><input type="checkbox" id="atlasDefShowHulls" /> 社群疆域</label>' +
                  '<label class="atlas-check"><input type="checkbox" id="atlasDefMotionEnabled" checked /> 启用缓慢漂移</label>' +
                "</div>" +
              "</div>" +
              '<div class="atlas-defaults-section">' +
                '<h4 class="atlas-defaults-section-title">连线、标签与画质</h4>' +
                '<div class="atlas-defaults-grid">' +
                  '<label class="atlas-defaults-field"><span>连线风格</span>' +
                    '<select id="atlasDefEdgeStyle"><option value="ribbon">主题连线（默认）</option><option value="crisp">完整骨架</option><option value="focus">仅聚焦连线</option></select></label>' +
                  '<label class="atlas-defaults-field"><span><span>连线亮度</span><span class="mono" id="atlasDefEdgeBrightnessVal">100%</span></span>' +
                    '<input id="atlasDefEdgeBrightness" type="range" min="40" max="180" step="10" value="100" /></label>' +
                  '<label class="atlas-defaults-field"><span>标签密度</span>' +
                    '<select id="atlasDefLabelDensity"><option value="sparse">精简</option><option value="balanced">均衡（默认）</option><option value="dense">丰富</option></select></label>' +
                  '<label class="atlas-defaults-field"><span>画质档位</span>' +
                    '<select id="atlasDefPerfTier"><option value="auto">跟随性能调优（自动）</option><option value="high">高清画质</option><option value="balanced">均衡画质</option><option value="eco">省电模式</option></select></label>' +
                "</div>" +
              "</div>" +
            "</div>" +
            '<div class="atlas-defaults-footer">' +
              '<div class="atlas-defaults-footer-left">' +
                '<button class="atlas-pill-btn" type="button" id="atlasDefaultsSyncCurrentBtn">读取当前视图</button>' +
                '<button class="atlas-pill-btn atlas-defaults-reset-btn" type="button" id="atlasDefaultsResetBtn">恢复默认</button>' +
              "</div>" +
              '<div class="atlas-defaults-footer-right">' +
                '<button class="atlas-pc-primary" type="button" id="atlasDefaultsSaveBtn">保存为默认</button>' +
              "</div>" +
            "</div>" +
          "</div>" +
        "</div>" +

        /* Loading / Empty State Overlay */
        '<div class="atlas-overlay-state" id="atlasOverlayState" hidden>' +
          '<div class="atlas-state-card" id="atlasStateCard"></div>' +
        "</div>" +

        /* Shortcuts Modal (? key) */
        '<div class="atlas-shortcuts-overlay" id="atlasShortcuts" hidden role="dialog" aria-modal="true" aria-label="快捷键参考">' +
          '<div class="atlas-shortcuts-card">' +
            '<div class="atlas-index-title-row"><h3>快捷键参考</h3><button class="atlas-search-clear" type="button" id="atlasShortcutsClose" aria-label="关闭">×</button></div>' +
            '<div class="atlas-shortcuts-grid">' +
              '<div class="atlas-shortcut-row"><span>聚焦星图语义探针</span><kbd>/</kbd></div>' +
              '<div class="atlas-shortcut-row"><span>全站统一搜索面板</span><kbd>Ctrl+K</kbd></div>' +
              '<div class="atlas-shortcut-row"><span>语义分布 / 关系图谱</span><span><kbd>V</kbd> / <kbd>G</kbd></span></div>' +
              '<div class="atlas-shortcut-row"><span>平面 2D / 立体 3D</span><span><kbd>2</kbd> / <kbd>3</kbd></span></div>' +
              '<div class="atlas-shortcut-row"><span>回到全景默认视角</span><kbd>R</kbd></div>' +
              '<div class="atlas-shortcut-row"><span>暂停漂移 / 播放时光轴</span><kbd>Space</kbd></div>' +
              '<div class="atlas-shortcut-row"><span>切换连线样式</span><kbd>L</kbd></div>' +
              '<div class="atlas-shortcut-row"><span>聚焦此节点 / 全屏浏览</span><kbd>F</kbd></div>' +
              '<div class="atlas-shortcut-row"><span>主题组与核心节点浏览</span><span><kbd>J</kbd> / <kbd>K</kbd> <kbd>方向键</kbd></span></div>' +
              '<div class="atlas-shortcut-row"><span>打开全量索引目录</span><kbd>I</kbd></div>' +
              '<div class="atlas-shortcut-row"><span>全屏浏览</span><kbd>H</kbd></div>' +
              '<div class="atlas-shortcut-row"><span>视角历史前后退</span><span><kbd>Alt+←</kbd> <kbd>Alt+→</kbd></span></div>' +
              '<div class="atlas-shortcut-row"><span>时光轴单月步进</span><span><kbd>[</kbd> / <kbd>]</kbd></span></div>' +
              '<div class="atlas-shortcut-row"><span>逐层关闭 / 清空选中</span><kbd>Esc</kbd></div>' +
            "</div>" +
          "</div>" +
        "</div>" +
      "</section>"
    );
  }

  const IME_POST_COMPOSITION_GRACE_MS = 80;
  function createImeState() {
    return { composing: false, lastCompositionEndAt: 0 };
  }
  function imeNowMs() {
    return typeof performance !== "undefined" && typeof performance.now === "function"
      ? performance.now()
      : Date.now();
  }
  function markImeCompositionStart(imeState) {
    if (imeState && typeof imeState === "object") imeState.composing = true;
  }
  function markImeCompositionEnd(imeState) {
    if (!imeState || typeof imeState !== "object") return;
    imeState.composing = false;
    imeState.lastCompositionEndAt = imeNowMs();
  }
  function isAtlasImeComposing(ev, imeState) {
    const eng = root && root.MemorySearchEngine;
    if (eng && typeof eng.isImeComposing === "function") {
      return eng.isImeComposing(ev, imeState);
    }
    if (ev && (ev.isComposing || ev.keyCode === 229 || ev.key === "Process")) return true;
    if (!imeState) return false;
    if (typeof imeState === "boolean") return imeState;
    if (imeState.composing) return true;
    if (imeState.lastCompositionEndAt > 0) {
      const key = String((ev && ev.key) || "");
      if (key === "Enter" || key === "Escape") {
        if (imeNowMs() - imeState.lastCompositionEndAt <= IME_POST_COMPOSITION_GRACE_MS) {
          return true;
        }
        imeState.lastCompositionEndAt = 0;
      } else if (key) {
        imeState.lastCompositionEndAt = 0;
      }
    }
    return false;
  }

  function createLatestRequestGuard() {
    const shared =
      (root && typeof root.__MC_CREATE_LATEST_REQUEST_GUARD__ === "function" && root.__MC_CREATE_LATEST_REQUEST_GUARD__) ||
      (root && root.MemorySearchEngine && typeof root.MemorySearchEngine.createLatestRequestGuard === "function" && root.MemorySearchEngine.createLatestRequestGuard);
    if (shared) return shared();
    let seq = 0;
    let activeController = null;
    const abortActive = () => {
      if (!activeController) return;
      try { activeController.abort(); } catch (_) { /* ignore */ }
      activeController = null;
    };
    return {
      next() {
        seq += 1;
        abortActive();
        activeController = typeof AbortController === "function" ? new AbortController() : null;
        return { seq, signal: activeController ? activeController.signal : undefined };
      },
      isCurrent(ticket) {
        return Boolean(ticket && ticket.seq === seq);
      },
      abort() {
        seq += 1;
        abortActive();
      },
      currentSeq() {
        return seq;
      },
    };
  }

  function isAbortError(error) {
    return Boolean(error && (error.name === "AbortError" || error.code === 20));
  }

  let activeAtlasController = null;

  const ATLAS_DEFAULT_CONTROL_IDS = Object.freeze({
    dim_mode: "atlasDefDimMode",
    view_mode: "atlasDefViewMode",
    projection_mode: "atlasDefProjectionMode",
    graph_tier: "atlasDefGraphTier",
    star_colorway: "atlasDefStarColorway",
    stage_theme: "atlasDefStageTheme",
    color_by: "atlasDefColorBy",
    show_nebula: "atlasDefShowNebula",
    show_hulls: "atlasDefShowHulls",
    motion_enabled: "atlasDefMotionEnabled",
    edge_style: "atlasDefEdgeStyle",
    edge_brightness: "atlasDefEdgeBrightness",
    label_density: "atlasDefLabelDensity",
    perf_tier: "atlasDefPerfTier",
  });

  function isGlobalOverlayBlockingAtlas() {
    if (typeof document === "undefined" || !document || typeof document.querySelector !== "function") return false;
    try {
      if (document.querySelector("#configSearchModal:not([hidden])")) return true;
      if (document.querySelector("#mcBiOverlay:not([hidden])")) return true;
      if (document.querySelector(".inline-confirm-overlay")) return true;
      if (document.querySelector("#drawer.is-open")) return true;
      if (document.querySelector("#assemblyViewer:not([hidden])")) return true;
      if (document.querySelector("#mobileMoreSheet:not([hidden])")) return true;
    } catch (_) { /* ignore minimal DOM */ }
    return false;
  }

  /* ============================================================
     Atlas Controller (State, Canvas 2D Engine, Interaction, Studios)
     ============================================================ */
  function createController(container, initialOptionsOrPayload, maybeOptions) {
    if (activeAtlasController && typeof activeAtlasController.dispose === "function") {
      try { activeAtlasController.dispose(); } catch (_) { /* ignore */ }
      activeAtlasController = null;
    }
    const host = getHost();
    const opts = (maybeOptions && typeof maybeOptions === "object")
      ? maybeOptions
      : (initialOptionsOrPayload && typeof initialOptionsOrPayload === "object" && !("ready" in initialOptionsOrPayload && Object.keys(initialOptionsOrPayload).length === 1)
          ? initialOptionsOrPayload
          : {});
    const q = (sel) => container.querySelector(sel);
    const makeGuard = typeof host.createLatestRequestGuard === "function"
      ? host.createLatestRequestGuard
      : createLatestRequestGuard;
    const hoverPreviewGuard = makeGuard();
    const vectorSelectGuard = makeGuard();
    const miniEgoGuard = makeGuard();
    const personWeightGuard = makeGuard();
    const probeGuard = makeGuard();

    const els = {
      root: q("#atlasRoot"),
      stage: q("#atlasStage"),
      canvas2d: q("#atlasCanvas2d"),
      canvas3d: q("#atlasCanvas3d"),
      hudCanvas3d: q("#atlasHudCanvas3d"),
      compass3d: q("#atlasCompass3d"),
      compassNeedle: q("#atlasCompassNeedle"),
      overlayLabels: q("#atlasOverlayLabels"),
      liveRegion: q("#atlasLiveRegion"),
      viewMenuToggle: q("#atlasViewMenuToggle"),
      viewPopover: q("#atlasViewPopover"),
      popoverGrabber: q("#atlasPopoverGrabber"),
      colorwayHint: q("#atlasColorwayHint"),
      mobileSearchToggle: q("#atlasMobileSearchToggle"),
      mobileLegendToggle: q("#atlasMobileLegendToggle"),
      mobFilterBtn: q("#atlasMobFilterBtn"),
      mobTimelineBtn: q("#atlasMobTimelineBtn"),
      mobPostcardBtn: q("#atlasMobPostcardBtn"),
      mobMotionBtn: q("#atlasMobMotionBtn"),
      btnTip: q("#atlasBtnTip"),
      subModeWrap: q("#atlasSubModeWrap"),
      graphTierWrap: q("#atlasGraphTierWrap"),
      egoScopeBtn: q("#atlasEgoScopeBtn"),
      hopsBtn: q("#atlasHopsBtn"),
      probeInput: q("#atlasProbeInput"),
      probeClear: q("#atlasProbeClear"),
      probeBtn: q("#atlasProbeBtn"),
      probePanel: q("#atlasProbePanel"),
      probeTitle: q("#atlasProbeTitle"),
      probeMetaRow: q("#atlasProbeMetaRow"),
      probeFocusAllBtn: q("#atlasProbeFocusAllBtn"),
      probeToMicroBtn: q("#atlasProbeToMicroBtn"),
      probeClearBtn: q("#atlasProbeClearBtn"),
      probeList: q("#atlasProbeList"),
      probePanelClose: q("#atlasProbePanelClose"),
      bottomRow: q("#atlasBottomRow"),
      bottomLeft: q("#atlasBottomLeft"),
      telemetryBar: q("#atlasTelemetryBar"),
      telemetrySep: q("#atlasTelemetrySep"),
      statCapsule: q("#atlasStatCapsule"),
      statPopover: q("#atlasStatPopover"),
      statDot: q("#atlasStatDot"),
      statText: q("#atlasStatText"),
      banner: q("#atlasBanner"),
      bannerText: q("#atlasBannerText"),
      bannerAction: q("#atlasBannerAction"),
      bannerClose: q("#atlasBannerClose"),
      geoSpotPill: q("#atlasGeoSpotPill"),
      geoSpotLabel: q("#atlasGeoSpotLabel"),
      geoSpotNav: q("#atlasGeoSpotNav"),
      geoSpotPrev: q("#atlasGeoSpotPrev"),
      geoSpotNext: q("#atlasGeoSpotNext"),
      geoSpotCounter: q("#atlasGeoSpotCounter"),
      geoSpotClear: q("#atlasGeoSpotClear"),
      filters: q("#atlasFilters"),
      filterToggle: q("#atlasFilterToggle"),
      fColor: q("#atlasFColor"),
      fScope: q("#atlasFScope"),
      fBot: q("#atlasFBot"),
      fPerson: q("#atlasFPerson"),
      fSession: q("#atlasFSession"),
      fType: q("#atlasFType"),
      fDur: q("#atlasFDur"),
      fEmotion: q("#atlasFEmotion"),
      fImp: q("#atlasFImp"),
      fImpVal: q("#atlasFImpVal"),
      fArchived: q("#atlasFArchived"),
      fCues: q("#atlasFCues"),
      rebuildBtn: q("#atlasRebuildBtn"),
      resetFiltersBtn: q("#atlasResetFiltersBtn"),
      indexToggle: q("#atlasIndexToggle"),
      indexPanel: q("#atlasIndexPanel"),
      indexTitle: q("#atlasIndexTitle"),
      indexClose: q("#atlasIndexClose"),
      indexSearch: q("#atlasIndexSearch"),
      indexSort: q("#atlasIndexSort"),
      indexViewport: q("#atlasIndexViewport"),
      indexSpacer: q("#atlasIndexSpacer"),
      indexItems: q("#atlasIndexItems"),
      timelineToggle: q("#atlasTimelineToggle"),
      timeline: q("#atlasTimeline"),
      tlPlay: q("#atlasTlPlay"),
      tlReset: q("#atlasTlReset"),
      tlJumpStart: q("#atlasTlJumpStart"),
      tlJumpPeak: q("#atlasTlJumpPeak"),
      tlClose: q("#atlasTlClose"),
      tlRangeLabel: q("#atlasTlRangeLabel"),
      tlLitCount: q("#atlasTlLitCount"),
      tlBars: q("#atlasTlBars"),
      tlHistCanvas: q("#atlasTlHistCanvas"),
      tlBrushWindow: q("#atlasTlBrushWindow"),
      tlTrackFill: q("#atlasTlTrackFill"),
      tlMinLabel: q("#atlasTlMinLabel"),
      tlMaxLabel: q("#atlasTlMaxLabel"),
      tlHoverHint: q("#atlasTlHoverHint"),
      tlStart: q("#atlasTlStart"),
      tlEnd: q("#atlasTlEnd"),
      legend: q("#atlasLegend"),
      legendMoreBtn: q("#atlasLegendMoreBtn"),
      legendPopover: q("#atlasLegendPopover"),
      dockBar: q("#atlasDockBar"),
      camBackBtn: q("#atlasCamBackBtn"),
      camFwdBtn: q("#atlasCamFwdBtn"),
      motionBtn: q("#atlasMotionBtn"),
      edgesBtn: q("#atlasEdgesBtn"),
      edgeStyleHint: q("#atlasEdgeStyleHint"),
      edgeBrightness: q("#atlasEdgeBrightness"),
      edgeBrightnessVal: q("#atlasEdgeBrightnessVal"),
      nebulaBtn: q("#atlasNebulaBtn"),
      hullsBtn: q("#atlasHullsBtn"),
      perfBtn: q("#atlasPerfBtn"),
      perfTierBadge: q("#atlasPerfTierBadge"),
      syncChip: q("#atlasSyncChip"),
      resetCamBtn: q("#atlasResetCamBtn"),
      stageThemeBtn: q("#atlasStageThemeBtn"),
      immersiveBtn: q("#atlasImmersiveBtn"),
      immersiveExit: q("#atlasImmersiveExit"),
      exportPngBtn: q("#atlasExportPngBtn"),
      exportJsonBtn: q("#atlasExportJsonBtn"),
      defaultsBtn: q("#atlasDefaultsBtn"),
      defaultsModal: q("#atlasDefaultsModal"),
      defaultsClose: q("#atlasDefaultsClose"),
      defDimMode: q("#atlasDefDimMode"),
      defViewMode: q("#atlasDefViewMode"),
      defProjectionMode: q("#atlasDefProjectionMode"),
      defGraphTier: q("#atlasDefGraphTier"),
      defStarColorway: q("#atlasDefStarColorway"),
      defStageTheme: q("#atlasDefStageTheme"),
      defColorBy: q("#atlasDefColorBy"),
      defShowNebula: q("#atlasDefShowNebula"),
      defShowHulls: q("#atlasDefShowHulls"),
      defMotionEnabled: q("#atlasDefMotionEnabled"),
      defEdgeStyle: q("#atlasDefEdgeStyle"),
      defEdgeBrightness: q("#atlasDefEdgeBrightness"),
      defEdgeBrightnessVal: q("#atlasDefEdgeBrightnessVal"),
      defLabelDensity: q("#atlasDefLabelDensity"),
      defPerfTier: q("#atlasDefPerfTier"),
      defaultsSyncCurrentBtn: q("#atlasDefaultsSyncCurrentBtn"),
      defaultsResetBtn: q("#atlasDefaultsResetBtn"),
      defaultsSaveBtn: q("#atlasDefaultsSaveBtn"),
      helpBtn: q("#atlasHelpBtn"),
      shortcuts: q("#atlasShortcuts"),
      shortcutsClose: q("#atlasShortcutsClose"),
      tooltip: q("#atlasTooltip"),
      tipKind: q("#atlasTipKind"),
      tipTime: q("#atlasTipTime"),
      tipTitle: q("#atlasTipTitle"),
      tipMeta: q("#atlasTipMeta"),
      overlayState: q("#atlasOverlayState"),
      stateCard: q("#atlasStateCard"),
      postcardModal: q("#atlasPostcardModal"),
      pcClose: q("#atlasPcClose"),
      pcPreview: q("#atlasPcPreview"),
      pcTitle: q("#atlasPcTitle"),
      pcQuote: q("#atlasPcQuote"),
      pcFrame: q("#atlasPcFrame"),
      pcStats: q("#atlasPcStats"),
      pcSeal: q("#atlasPcSeal"),
      pcDownloadPng: q("#atlasPcDownloadPng"),
      pcDownloadJson: q("#atlasPcDownloadJson"),
      pcDownloadGexf: q("#atlasPcDownloadGexf"),
      pcDownloadGraphml: q("#atlasPcDownloadGraphml"),
    };

    let reducedMotion = typeof host.prefersReducedMotion === "function" ? host.prefersReducedMotion() : false;
    const bootUrlGeo = parseGeoDeepLink(
      typeof window !== "undefined" && window && window.location ? window.location.search : "",
      typeof window !== "undefined" && window && window.location ? window.location.hash : ""
    );
    const hasBootGeoTarget = Boolean(
      opts.geoPlaceId || opts.geo_place_id || opts.placeName || opts.place_name || bootUrlGeo.geoPlaceId || bootUrlGeo.placeName
    );
    const explicitTabOpt = opts.tab === "graph" || opts.tab === "vector" ? opts.tab : (hasBootGeoTarget ? "vector" : "");
    const explicitDimOpt = opts.dim === "3d" || opts.dim === "2d" ? opts.dim : (hasBootGeoTarget ? (bootUrlGeo.dim || "3d") : "");

    function extractPrefsDefaults(prefPayload) {
      if (!prefPayload || typeof prefPayload !== "object") return null;
      const body = prefPayload.data && typeof prefPayload.data === "object" ? prefPayload.data : prefPayload;
      if (body.atlas_defaults && typeof body.atlas_defaults === "object") {
        const merged = normalizeAtlasDefaults(body.atlas_defaults);
        return { defaults: merged, saved: body.atlas_defaults_saved !== false };
      }
      if (typeof body.atlas_star_colorway === "string" && body.atlas_star_colorway.trim()) {
        const merged = normalizeAtlasDefaults({ star_colorway: body.atlas_star_colorway });
        return { defaults: merged, saved: false };
      }
      return null;
    }

    const hostCachedPrefs = host && host.state && host.state.uiPreferences ? extractPrefsDefaults(host.state.uiPreferences) : null;
    const fallbackCachedDefaults = loadAtlasDefaultsFallback();
    const savedEdgePrefs = loadAtlasEdgePrefs();
    const fallbackStarColorway = loadAtlasStarColorway();
    const hasIndividualFallback = savedEdgePrefs.hasCustomStyle || fallbackStarColorway !== "observatory" || savedEdgePrefs.brightness !== 1.0;
    const initialBootDefaults = hostCachedPrefs
      ? hostCachedPrefs.defaults
      : (fallbackCachedDefaults || normalizeAtlasDefaults(
          hasIndividualFallback
            ? {
                star_colorway: fallbackStarColorway,
                edge_style: savedEdgePrefs.style,
                edge_brightness: savedEdgePrefs.brightness,
              }
            : null
        ));
    const initialDefaultsSaved = Boolean(hostCachedPrefs ? hostCachedPrefs.saved : fallbackCachedDefaults);
    const initialPerfTier = initialBootDefaults.perf_tier === "auto" ? "high" : initialBootDefaults.perf_tier;
    const initialStageTheme = initialBootDefaults.star_colorway === "archival_ivory" ? "light" : initialBootDefaults.stage_theme;
    const initialEdgeStyle = initialBootDefaults.edge_style;
    const initialEdgeDensity = EDGE_STYLE_TO_DENSITY[initialEdgeStyle] || "backbone";

    const st = {
      disposed: false,
      generation: 0,
      stageTheme: initialStageTheme,                      // "dark" | "light"
      starColorway: initialBootDefaults.star_colorway,    // "observatory" (default) | "archival_ivory" | "spectrum" | "obsidian_gold"
      viewMode: explicitTabOpt || initialBootDefaults.view_mode,
      dimMode: explicitDimOpt || initialBootDefaults.dim_mode,
      projectionMode: initialBootDefaults.projection_mode, // "manifold" | "pca"
      graphTier: initialBootDefaults.graph_tier,           // "macro" | "ego" | "full"
      hopDepth: 1,                                         // 1 | 2
      motionEnabled: reducedMotion ? false : Boolean(initialBootDefaults.motion_enabled),
      edgeStyle: initialEdgeStyle,                         // "ribbon" | "crisp" | "focus"
      edgeBrightness: initialBootDefaults.edge_brightness, // 0.40 .. 1.80
      hasSavedEdgeStyle: (initialDefaultsSaved && initialEdgeStyle !== ATLAS_DISPLAY_FACTORY_DEFAULTS.edge_style) || (!initialDefaultsSaved && savedEdgePrefs.hasCustomStyle),
      edgeDensity: initialEdgeDensity,                     // "backbone" | "focus" | "all"
      showNebula: Boolean(initialBootDefaults.show_nebula),
      showHulls: Boolean(initialBootDefaults.show_hulls),
      labelDensity: initialBootDefaults.label_density,     // "sparse" | "balanced" | "dense"
      perfTierPref: initialBootDefaults.perf_tier,         // "auto" | "high" | "balanced" | "eco"
      hasCustomPerfTier: initialBootDefaults.perf_tier !== "auto",
      perfTier: initialPerfTier,                           // "high" | "balanced" | "eco"
      savedDefaults: Object.assign({}, initialBootDefaults),
      savedDefaultsActive: initialDefaultsSaved,
      immersive: false,

      tokens: readThemeTokens(undefined, initialStageTheme, initialBootDefaults.star_colorway),
      overview: null,
      vectorData: null,
      vectorMask: null,
      vectorVisibleCount: 0,
      vectorIdToIdx: new Map(),
      vectorAdj: null,
      vectorTopology: null,
      projectedBridges: [],

      graphData: null,
      graphNodeMap: new Map(),
      graphAdj: new Map(),
      visibleNodeIds: new Set(),

      filters: {
        colorBy: initialBootDefaults.color_by,
        scope: "",
        bot: String(opts.botId || ""),
        person: "",
        session: "",
        type: "",
        durabilityMin: 0,
        minImportance: 0,
        emotion: "",
        includeArchived: false,
        includeCues: false,
        tsMin: 0,
        tsMax: 0,
        legendIsolated: "",
        legendMuted: new Set(),
        legendHover: "",
      },

      selected: null,        // { kind: "memory"|"node"|"edge", id, index?, data? }
      hovered: null,         // { kind: "memory"|"node"|"edge"|"cluster", id, index?, sx, sy }
      hoverDwellTimer: 0,
      pointerOverDrawer: false,
      legendRefitTimer: 0,
      previewCache: new Map(),
      drawerDirty: false,
      probeResult: null,     // { query, mode, dimension, probe_point, hits, hitSet }
      probeAnimStart: 0,
      probeHoverId: "",
      probeActiveIdx: -1,
      probeReturnOpen: false,
      geoSpotFilter: null,   // { geoPlaceId, placeName, displayLabel, memoryIds, indices, cursor, spotlightObj }
      highlightMemoryIds: new Set(Array.isArray(opts.highlightIds) ? opts.highlightIds : []),

      // Legend & bottom HUD state
      legendItems: [],

      // Timeline playback (continuous 0..1 GPU uniform cursor + month indices)
      tlMonths: [],
      tlStartIdx: 0,
      tlEndIdx: 0,
      tlMinNorm: 0,
      tlCursorNorm: 1,
      tlPlaying: false,
      tlSpeed: 1,
      tlLastStepMs: 0,
      tlScrubbing: false,
      tlBrushMode: "",
      tlBrushAnchorNorm: 0,
      tlBrushMoved: false,
      tlDragStartMin: 0,
      tlDragStartMax: 1,
      tlLastRangeStats: null,
      kbCycleIdx: -1,
      graphPosMap: new Map(),
      graphCentroid: { x: 400, y: 280 },
      graphBaseBakeCount: 0,

      // Postcard Studio state
      pcRatio: "4:3",

      // Camera 2D
      cam: { x: 0, y: 0, zoom: 1 },
      savedCamera: null,
      camAnim: null,
      camHistory: [],
      camHistoryIdx: -1,
      dimAlpha: 0,
      prevLabelIds: new Set(),
      lastPlacedLabelBoxes: [],

      pointer: {
        down: false,
        draggingNode: null,
        moved: false,
        lastX: 0,
        lastY: 0,
        startX: 0,
        startY: 0,
        activePointers: new Map(),
        pinchDist: 0,
        lastTapMs: 0,
      },

      indexRows: [],
      indexActiveIdx: 0,

      grid: new SpatialGrid(28),
      screenCoords: null,
      baseCanvas: null,
      baseCtx: null,
      baseKey: "",
      baseRev: 0,
      maskRev: 0,
      cachedHulls2DKey: "",
      cachedHulls2DVs: null,
      cachedHulls2D: new Map(),
      measure2dLru: new Map(),
      adaptiveEcoHud: false,
      spriteCache: new Map(),
      spriteKey: "",
      pinnedIndices: [],
      pendingHover: null,
      dirty: true,
      rafId: 0,
      paceTimer: 0,
      lastFrameMs: 0,
      lastIdleRenderMs: 0,
      lowFpsStartMs: 0,
      lowFpsFrames: 0,
      perfRing: new Float32Array(30),
      perfRingIdx: 0,
      perfRingCount: 0,
      perfWinStartMs: 0,
      prevActiveFrameMs: 0,
      softwareRendererDetected: false,
      pulsePhase: 0,
      edgePulseClock: 0,
      renderer3d: null,
      vectorCacheKey: "",
      graphCacheKey: "",
      lastFittedViewKey: "",
      swrPollTimer: 0,
      swrPollAttempts: 0,
      pendingFocus: (() => {
        const urlGeo = bootUrlGeo;
        return {
          personId: opts.focusPerson || "",
          memoryId: String(opts.focusMemory || opts.memory_id || opts.memoryId || urlGeo.memoryId || "").trim(),
          geoPlaceId: String(opts.geoPlaceId || opts.geo_place_id || urlGeo.geoPlaceId || "").trim(),
          placeName: String(opts.placeName || opts.place_name || urlGeo.placeName || "").trim(),
          worldId: String(opts.worldId || opts.world_id || urlGeo.worldId || "").trim(),
          nodeId: opts.focusNode || "",
          query: opts.probeQuery || "",
        };
      })(),
    };

    const cleanupFns = [];
    const on = (target, evt, fn, options) => {
      if (!target || typeof target.addEventListener !== "function") return;
      target.addEventListener(evt, fn, options);
      cleanupFns.push(() => target.removeEventListener(evt, fn, options));
    };

    function announce(msg) {
      if (els.liveRegion) els.liveRegion.textContent = msg;
    }

    function invalidateBaseLayer() {
      st.baseRev += 1;
      st.baseKey = "";
    }

    function markDirty() {
      st.dirty = true;
      if (st.paceTimer) {
        clearTimeout(st.paceTimer);
        st.paceTimer = 0;
      }
      scheduleFrame();
    }

    function stageSize() {
      const rect = els.stage ? els.stage.getBoundingClientRect() : { width: 800, height: 560 };
      return {
        w: Math.max(200, Math.round(rect.width || 800)),
        h: Math.max(200, Math.round(rect.height || 560)),
      };
    }

    function effectiveDpr() {
      const raw = typeof window !== "undefined" ? window.devicePixelRatio || 1 : 1;
      if (st.perfTier === "eco") return 1;
      const { w } = stageSize();
      const cap = w < 768 ? 1.5 : 2;
      return Math.min(cap, raw);
    }

    function effectiveHudDpr() {
      const raw = typeof window !== "undefined" ? window.devicePixelRatio || 1 : 1;
      if (st.perfTier === "eco" && st.adaptiveEcoHud) return Math.min(1.25, raw);
      const { w } = stageSize();
      return Math.min(w < 768 ? 1.5 : 2, raw);
    }

    function resizeCanvases() {
      const { w, h } = stageSize();
      const dpr = effectiveDpr();
      const hudDpr = effectiveHudDpr();
      const bw = Math.round(w * dpr);
      const bh = Math.round(h * dpr);
      const hbw = Math.round(w * hudDpr);
      const hbh = Math.round(h * hudDpr);
      if (els.canvas2d) {
        if (els.canvas2d.width !== bw || els.canvas2d.height !== bh) {
          els.canvas2d.width = bw;
          els.canvas2d.height = bh;
        }
      }
      if (els.hudCanvas3d) {
        if (els.hudCanvas3d.width !== hbw || els.hudCanvas3d.height !== hbh) {
          els.hudCanvas3d.width = hbw;
          els.hudCanvas3d.height = hbh;
        }
      }
      if (st.renderer3d && typeof st.renderer3d.resize === "function") {
        st.renderer3d.resize(w, h, dpr, hudDpr);
      }
      if (st.legendItems && st.legendItems.length) {
        fitLegendStrip();
      }
      if (els.timeline && !els.timeline.hidden) {
        drawTimelineHistogramCanvas();
      }
      markDirty();
    }

    /* ---------- Coordinate transforms (World [-1.2..1.2] <-> Screen px) ---------- */
    function viewportScaleFactor() {
      return st.viewMode === "graph" ? 0.44 : 0.40;
    }

    function worldToScreen(wx, wy, w, h, cam) {
      const c = cam || st.cam;
      const baseScale = Math.min(w, h) * viewportScaleFactor() * c.zoom;
      return [
        w * 0.5 + (wx - c.x) * baseScale,
        h * 0.5 + (wy - c.y) * baseScale,
        baseScale,
      ];
    }

    function screenToWorld(sx, sy, w, h, cam) {
      const c = cam || st.cam;
      const baseScale = Math.min(w, h) * viewportScaleFactor() * c.zoom;
      return [
        c.x + (sx - w * 0.5) / baseScale,
        c.y + (sy - h * 0.5) / baseScale,
      ];
    }

    /* ---------- Camera Fly-To, _savedCamera, History Stack ---------- */
    function pushCameraHistory(camSnapshot) {
      const snap = { x: camSnapshot.x, y: camSnapshot.y, zoom: camSnapshot.zoom };
      if (st.camHistoryIdx < st.camHistory.length - 1) {
        st.camHistory = st.camHistory.slice(0, st.camHistoryIdx + 1);
      }
      const last = st.camHistory[st.camHistory.length - 1];
      if (
        last &&
        Math.abs(last.x - snap.x) < 0.01 &&
        Math.abs(last.y - snap.y) < 0.01 &&
        Math.abs(last.zoom - snap.zoom) < 0.05
      ) {
        return;
      }
      st.camHistory.push(snap);
      if (st.camHistory.length > 30) st.camHistory.shift();
      st.camHistoryIdx = st.camHistory.length - 1;
      syncHistoryButtons();
    }

    function syncHistoryButtons() {
      if (els.camBackBtn) els.camBackBtn.disabled = st.camHistoryIdx <= 0;
      if (els.camFwdBtn) els.camFwdBtn.disabled = st.camHistoryIdx < 0 || st.camHistoryIdx >= st.camHistory.length - 1;
    }

    function drawerScreenOffset() {
      const { w, h } = stageSize();
      const drawer = typeof document !== "undefined" ? document.getElementById("drawer") : null;
      const open = Boolean(drawer && drawer.classList.contains("is-open"));
      if (!open) return { ox: 0, oy: 0 };
      const docEl = typeof document !== "undefined" ? document.documentElement : null;
      const winW = (docEl && docEl.clientWidth > 0 ? docEl.clientWidth : 0)
        || (typeof window !== "undefined" && window.innerWidth > 0 ? window.innerWidth : 0)
        || w;
      const cRect = els.canvas2d && typeof els.canvas2d.getBoundingClientRect === "function"
        ? els.canvas2d.getBoundingClientRect()
        : null;
      if (winW >= 769) {
        const dw = (drawer.offsetWidth > 0 ? drawer.offsetWidth : 0)
          || (typeof drawer.getBoundingClientRect === "function" ? drawer.getBoundingClientRect().width : 0)
          || (winW <= 1024 ? Math.min(360, winW * 0.44) : Math.min(480, winW * 0.92));
        const rawOverlap = cRect && cRect.width > 0 ? (cRect.right - (winW - dw)) : dw;
        const overlap = clamp(rawOverlap, 0, w * 0.65);
        return { ox: -overlap * 0.5, oy: 0 };
      }
      const winH = (docEl && docEl.clientHeight > 0 ? docEl.clientHeight : 0)
        || (typeof window !== "undefined" && window.innerHeight > 0 ? window.innerHeight : 0)
        || h;
      const dRect = typeof drawer.getBoundingClientRect === "function" ? drawer.getBoundingClientRect() : null;
      const rectH = dRect && Number.isFinite(dRect.height) && dRect.height > 0 ? dRect.height : 0;
      const rawH = (drawer.offsetHeight > 0 ? drawer.offsetHeight : 0) || rectH || h * 0.5;
      let dh = rawH;
      const isAtlasPeek = Boolean(drawer.classList && drawer.classList.contains("is-atlas-peek"));
      const detent = (drawer.dataset && drawer.dataset.atlasDetent) || "";
      if (dRect && Number.isFinite(dRect.top)) {
        const visibleH = clamp(winH - dRect.top, 0, rawH);
        if (isAtlasPeek && detent === "peek" && visibleH < winH * 0.2) {
          dh = Math.min(rawH, winH * 0.56);
        } else if (visibleH > 1) {
          dh = visibleH;
        } else if (isAtlasPeek) {
          dh = Math.min(rawH, winH * 0.56);
        }
      } else if (isAtlasPeek && detent === "peek") {
        dh = Math.min(rawH, winH * 0.56);
      }
      const rawOverlapY = cRect && cRect.height > 0 ? (cRect.bottom - (winH - dh)) : dh;
      const overlapY = clamp(rawOverlapY, 0, h * 0.65);
      return { ox: 0, oy: -overlapY * 0.5 };
    }

    function flyToWorld(wx, wy, targetZoom, options) {
      const o = options || {};
      if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.flyTo === "function") {
        const wz = Number.isFinite(o.wz) ? o.wz : 0;
        st.renderer3d.flyTo(wx, wy, wz, targetZoom, o);
        return;
      }
      const { w, h } = stageSize();
      const zoom = clamp(targetZoom || st.cam.zoom, 0.35, 40);
      const baseScale = Math.min(w, h) * viewportScaleFactor() * zoom;
      let tx = wx;
      let ty = wy;
      if (o.drawerOffset !== false) {
        const off = drawerScreenOffset();
        tx -= off.ox / baseScale;
        ty -= off.oy / baseScale;
      }
      if (o.savePrev && !st.savedCamera) {
        st.savedCamera = { x: st.cam.x, y: st.cam.y, zoom: st.cam.zoom };
      }
      if (o.recordHistory !== false) {
        pushCameraHistory(st.cam);
      }
      if (reducedMotion || o.instant) {
        st.camAnim = null;
        st.cam.x = tx;
        st.cam.y = ty;
        st.cam.zoom = zoom;
        if (o.recordHistory !== false) pushCameraHistory(st.cam);
        markDirty();
        return;
      }
      st.camAnim = {
        fromX: st.cam.x,
        fromY: st.cam.y,
        fromZ: st.cam.zoom,
        toX: tx,
        toY: ty,
        toZ: zoom,
        startMs: performance.now(),
        durationMs: o.durationMs || 520,
        recordEnd: o.recordHistory !== false,
      };
      markDirty();
    }

    function computeDefaultCameraForActiveData() {
      const { w, h } = stageSize();
      if (st.viewMode === "graph" && st.graphData && Array.isArray(st.graphData.nodes) && st.graphData.nodes.length >= 2) {
        const xs = [];
        const ys = [];
        for (const n of st.graphData.nodes) {
          if (st.visibleNodeIds && st.visibleNodeIds.size && !st.visibleNodeIds.has(n.id)) continue;
          xs.push(n.x || 0);
          ys.push(n.y || 0);
        }
        return computeSafeFitCamera(xs, ys, w, h, "graph");
      }
      if (st.viewMode === "vector" && st.vectorData && st.vectorData.columns && st.vectorData.count >= 2) {
        return computeSafeFitCamera(st.vectorData.columns.x, st.vectorData.columns.y, w, h, "vector");
      }
      return { x: 0, y: 0, zoom: 1.0 };
    }

    function fitCameraToSafeViewport(instant) {
      const fit = computeDefaultCameraForActiveData();
      if (instant) {
        st.camAnim = null;
        st.cam.x = fit.x;
        st.cam.y = fit.y;
        st.cam.zoom = fit.zoom;
        markDirty();
      } else {
        flyToWorld(fit.x, fit.y, fit.zoom, { drawerOffset: false, durationMs: 480 });
      }
    }

    function resetCamera() {
      st.savedCamera = null;
      if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.resetCamera === "function") {
        st.renderer3d.resetCamera();
        return;
      }
      fitCameraToSafeViewport(false);
      announce("已回到全景默认视角");
    }

    function stepCameraHistory(delta) {
      const nextIdx = st.camHistoryIdx + delta;
      if (nextIdx < 0 || nextIdx >= st.camHistory.length) return;
      st.camHistoryIdx = nextIdx;
      const snap = st.camHistory[nextIdx];
      syncHistoryButtons();
      flyToWorld(snap.x, snap.y, snap.zoom, { drawerOffset: false, recordHistory: false, durationMs: 420 });
    }

    /* ---------- Color Resolution ---------- */
    function vectorPointColor(idx) {
      const vs = st.vectorData;
      const cols = vs.columns;
      const t = st.tokens;
      const mode = st.filters.colorBy;
      if (mode === "cluster") {
        const cid = Math.abs(cols.c[idx] || 0);
        return t.clusterPalette[cid % t.clusterPalette.length];
      }
      if (mode === "type") {
        const mtype = (vs.type_dict || [])[cols.t[idx]] || "";
        if (mtype.includes("profile") || mtype.includes("preference")) return t.relation;
        if (mtype.includes("relationship")) return t.personal;
        if (mtype.includes("event") || mtype.includes("action")) return t.group;
        if (mtype.includes("promise") || mtype.includes("schedule")) return t.gold;
        if (mtype.includes("emotion")) return t.danger;
        if (mtype.includes("fact") || mtype.includes("state") || mtype.includes("assertion")) return t.fact;
        return t.private;
      }
      if (mode === "time") {
        const minTs = (vs.timeline && vs.timeline.min_ts) || 0;
        const maxTs = (vs.timeline && vs.timeline.max_ts) || 0;
        const ts = cols.ts[idx] || 0;
        const ratio = maxTs > minTs && ts > 0 ? clamp((ts - minTs) / (maxTs - minTs), 0, 1) : 0.5;
        return mixRgb(t.fact, t.gold, ratio);
      }
      if (mode === "emotion") {
        const em = (vs.emotion_dict || [])[cols.em[idx]] || "none";
        if (em === "warm") return t.gold;
        if (em === "scar") return t.danger;
        if (em === "vulnerable") return t.external;
        if (em === "other") return t.relation;
        return mixRgb(t.text3, t.accent, t.isLight ? 0.15 : 0.25);
      }
      const sc = (vs.scope_dict || [])[cols.s[iOr(idx)]] || "unknown";
      if (sc === "private") return t.private;
      if (sc === "group") return t.group;
      if (sc === "personal") return t.personal;
      return t.external;
    }

    function iOr(idx) {
      return idx >= 0 ? idx : 0;
    }

    function graphNodeColor(node) {
      return resolveGraphNodeColor(node && node.node_type, st.tokens, node && node.person_weight);
    }

    /* ---------- Rich Semantic & Graph Focus Constellation ---------- */
    function getVectorFocusNeighbors(focusIdx, maxCount) {
      const limit = maxCount || 8;
      const vs = st.vectorData;
      if (!vs || focusIdx < 0 || focusIdx >= vs.count) return [];
      const cols = vs.columns;
      const mask = st.vectorMask;
      const result = [];
      const seen = new Set([focusIdx]);

      // 1. Direct kNN neighbors from backend
      const direct = (st.vectorAdj && st.vectorAdj.get(focusIdx)) || [];
      for (let i = 0; i < direct.length && result.length < limit; i += 1) {
        const nb = direct[i];
        if (seen.has(nb) || (mask && !mask[nb])) continue;
        seen.add(nb);
        result.push(nb);
      }

      // 2. If sparse (< 6 links), organically pull nearest visible same-cluster semantic stars
      // so clicking ANY star ALWAYS reveals a luminous local constellation (never a lone dot!)
      if (result.length < 6) {
        const fx = cols.x[focusIdx];
        const fy = cols.y[focusIdx];
        const fz = cols.z[focusIdx] || 0;
        const fc = cols.c[focusIdx];
        const cands = [];
        for (let i = 0; i < vs.count; i += 1) {
          if (seen.has(i) || (mask && !mask[i])) continue;
          const sameC = cols.c[i] === fc;
          const dx = cols.x[i] - fx;
          const dy = cols.y[i] - fy;
          const dz = (cols.z[i] || 0) - fz;
          const d2 = dx * dx + dy * dy + dz * dz + (sameC ? 0 : 0.35);
          cands.push([d2, i]);
        }
        cands.sort((a, b) => a[0] - b[0]);
        for (let i = 0; i < cands.length && result.length < limit; i += 1) {
          const nb = cands[i][1];
          if (!seen.has(nb)) {
            seen.add(nb);
            result.push(nb);
          }
        }
      }
      return result;
    }

    function activeNeighborSet() {
      const focus = st.hovered || st.selected;
      if (!focus || focus.kind === "cluster") return null;
      const set = new Set();
      if (st.viewMode === "vector" && focus.kind === "memory") {
        const idx = focus.index;
        set.add(idx);
        const nbrs = getVectorFocusNeighbors(idx, 6);
        for (let i = 0; i < nbrs.length; i += 1) set.add(nbrs[i]);
        return set;
      }
      if (st.viewMode === "graph") {
        if (focus.kind === "edge" && focus.data) {
          set.add(focus.data.source);
          set.add(focus.data.target);
          return set;
        }
        if (focus.kind === "node") {
          set.add(focus.id);
          const adj = st.graphAdj;
          if (adj.has(focus.id)) {
            for (const nb of adj.get(focus.id)) {
              set.add(nb);
              if (st.hopDepth >= 2 && adj.has(nb)) {
                for (const nb2 of adj.get(nb)) set.add(nb2);
              }
            }
          }
          return set;
        }
      }
      return null;
    }

    /* ---------- Canvas 2D Cinema-Grade Celestial Renderer (Offscreen Cached Base + Batched Sprites) ---------- */
    function getGlowSprite(rgbKey, rgb, isLight) {
      const cacheKey = (isLight ? "L:" : "D:") + rgbKey;
      if (st.spriteKey !== (st.stageTheme + ":" + st.tokens.palette)) {
        st.spriteCache.clear();
        st.spriteKey = st.stageTheme + ":" + st.tokens.palette;
      }
      let sp = st.spriteCache.get(cacheKey);
      if (sp) return sp;
      if (typeof document === "undefined" || typeof document.createElement !== "function") return null;
      const sz = 32;
      const c = document.createElement("canvas");
      c.width = sz;
      c.height = sz;
      const g = c.getContext("2d");
      if (!g) return null;
      const half = sz * 0.5;
      const grad = g.createRadialGradient(half, half, 0.5, half, half, half);
      grad.addColorStop(0, rgba(rgb, isLight ? 0.28 : 0.48));
      grad.addColorStop(0.45, rgba(rgb, isLight ? 0.10 : 0.16));
      grad.addColorStop(1, rgba(rgb, 0));
      g.fillStyle = grad;
      g.fillRect(0, 0, sz, sz);
      st.spriteCache.set(cacheKey, c);
      return c;
    }

    function ensureBaseCanvas(w, h, dpr) {
      const bw = Math.round(w * dpr);
      const bh = Math.round(h * dpr);
      if (!st.baseCanvas && typeof document !== "undefined" && typeof document.createElement === "function") {
        st.baseCanvas = document.createElement("canvas");
        st.baseCtx = st.baseCanvas.getContext("2d");
      }
      if (!st.baseCanvas || !st.baseCtx) return null;
      if (st.baseCanvas.width !== bw || st.baseCanvas.height !== bh) {
        st.baseCanvas.width = bw;
        st.baseCanvas.height = bh;
        st.baseKey = "";
      }
      return st.baseCtx;
    }

    function render2D(nowMs) {
      const canvas = els.canvas2d;
      if (!canvas || st.dimMode !== "2d") return;
      const ctx = canvas.getContext("2d");
      if (!ctx) return;

      const { w, h } = stageSize();
      const dpr = effectiveDpr();
      ctx.save();
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

      const t = st.tokens;
      const hasFocus = Boolean(
        st.hovered ||
        st.selected ||
        st.filters.legendHover ||
        st.probeResult ||
        st.highlightMemoryIds.size > 0
      );
      const targetDim = hasFocus ? 1 : 0;
      st.dimAlpha += (targetDim - st.dimAlpha) * (reducedMotion ? 1 : 0.26);
      if (Math.abs(targetDim - st.dimAlpha) < 0.008) st.dimAlpha = targetDim;

      if (st.viewMode === "vector") {
        drawVectorSpace2D(ctx, w, h, dpr, t, nowMs);
      } else {
        drawGraph2D(ctx, w, h, dpr, t, nowMs);
      }

      if (st.probeResult && st.viewMode === "vector") {
        drawProbeOverlay2D(ctx, w, h, t, nowMs);
      }

      ctx.restore();
    }

    function drawCelestialBackdrop(ctx, w, h, t) {
      // Defensive radial stage backdrop so 2D Canvas is ALWAYS deep obsidian (dark) or warm rice-paper (light)
      const rad = Math.max(w, h) * 0.72;
      const bgGrad = ctx.createRadialGradient(w * 0.5, h * 0.42, 4, w * 0.5, h * 0.46, rad);
      if (t.isLight) {
        bgGrad.addColorStop(0, rgba(t.surface, 1));
        bgGrad.addColorStop(0.6, rgba(t.space1, 1));
        bgGrad.addColorStop(1, rgba(t.space2, 1));
      } else {
        bgGrad.addColorStop(0, rgba(t.space2, 1));
        bgGrad.addColorStop(0.56, rgba(t.space1, 1));
        bgGrad.addColorStop(1, rgba(t.bg, 1));
      }
      ctx.fillStyle = bgGrad;
      ctx.fillRect(0, 0, w, h);

      // Subtle ambient deep-space dust flecks batched into 6 color/opacity buckets (6 fill() calls vs 120!)
      if (!t.isLight && st.perfTier !== "eco") {
        const TWO_PI = Math.PI * 2;
        const bins = [[], [], [], [], [], []];
        for (let i = 0; i < COSMIC_DUST.length; i += 1) {
          const d = COSMIC_DUST[i];
          const cIdx = i % 4 === 0 ? 0 : 1;
          const aIdx = d[3] < 0.13 ? 0 : (d[3] < 0.21 ? 1 : 2);
          bins[cIdx * 3 + aIdx].push(d[0] * w, d[1] * h, d[2]);
        }
        const alphas = [0.10, 0.17, 0.25];
        for (let b = 0; b < 6; b += 1) {
          const pts = bins[b];
          if (!pts.length) continue;
          ctx.fillStyle = rgba(b < 3 ? t.accent : [225, 236, 255], alphas[b % 3]);
          ctx.beginPath();
          for (let k = 0; k < pts.length; k += 3) {
            ctx.moveTo(pts[k] + pts[k + 2], pts[k + 1]);
            ctx.arc(pts[k], pts[k + 1], pts[k + 2], 0, TWO_PI);
          }
          ctx.fill();
        }
      }

      // Whisper-quiet astrolabe calibration rings anchored to world origin
      const [ox, oy, scale] = worldToScreen(0, 0, w, h);
      const ringAlpha = t.isLight ? 0.08 : 0.035;
      ctx.strokeStyle = rgba(t.isLight ? [72, 94, 138] : t.accent, ringAlpha);
      ctx.lineWidth = t.isLight ? 0.85 : 0.8;
      const radii = [0.36, 0.72, 1.08];
      for (let i = 0; i < radii.length; i += 1) {
        const r = radii[i] * scale;
        if (r < 28 || r > Math.max(w, h) * 2.4) continue;
        ctx.beginPath();
        ctx.arc(ox, oy, r, 0, Math.PI * 2);
        ctx.stroke();
      }
    }

    function drawCurvedArc(ctx, x1, y1, x2, y2, sign) {
      const dx = x2 - x1;
      const dy = y2 - y1;
      const dist = Math.hypot(dx, dy) || 1;
      const curve = Math.min(28, dist * 0.13) * (sign || 1);
      const mx = (x1 + x2) * 0.5 - (dy / dist) * curve;
      const my = (y1 + y2) * 0.5 + (dx / dist) * curve;
      ctx.moveTo(x1, y1);
      ctx.quadraticCurveTo(mx, my, x2, y2);
      return [(x1 + 2 * mx + x2) * 0.25, (y1 + 2 * my + y2) * 0.25];
    }

    function clusterFilamentRgb(cid, t) {
      const pal = t.clusterPalette || [];
      const base = pal.length ? pal[Math.abs(cid || 0) % pal.length] : t.accent;
      return t.isLight ? mixRgb(base, [24, 38, 66], 0.14) : mixRgb(base, [246, 250, 255], 0.24);
    }

    function drawLuminousArc2D(ctx, x1, y1, cx, cy, x2, y2, srcRgb, tgtRgb, vis, isLight, isEco, dashed) {
      const midRgb = isLight
        ? mixRgb(srcRgb, tgtRgb, 0.5)
        : mixRgb(mixRgb(srcRgb, tgtRgb, 0.5), [255, 250, 236], 0.24);
      if (dashed) ctx.setLineDash([4, 4]);
      if (!isEco && vis.glowAlpha > 0.01 && vis.glowWidth > 0.5) {
        const gGlow = ctx.createLinearGradient(x1, y1, x2, y2);
        gGlow.addColorStop(0, rgba(srcRgb, vis.glowAlpha));
        gGlow.addColorStop(0.5, rgba(midRgb, clamp(vis.glowAlpha * 1.15, 0, 0.42)));
        gGlow.addColorStop(1, rgba(tgtRgb, vis.glowAlpha));
        ctx.strokeStyle = gGlow;
        ctx.lineWidth = vis.glowWidth;
        ctx.beginPath();
        ctx.moveTo(x1, y1);
        ctx.quadraticCurveTo(cx, cy, x2, y2);
        ctx.stroke();
      }
      const gCore = ctx.createLinearGradient(x1, y1, x2, y2);
      gCore.addColorStop(0, rgba(srcRgb, vis.coreAlpha));
      gCore.addColorStop(0.5, rgba(midRgb, clamp(vis.coreAlpha * (isLight ? 0.96 : 1.08), 0.08, 0.98)));
      gCore.addColorStop(1, rgba(tgtRgb, vis.coreAlpha));
      ctx.strokeStyle = gCore;
      ctx.lineWidth = vis.coreWidth;
      ctx.beginPath();
      ctx.moveTo(x1, y1);
      ctx.quadraticCurveTo(cx, cy, x2, y2);
      ctx.stroke();
      if (dashed) ctx.setLineDash([]);
    }

    function traceClusterRibsPath(ctx, list, sc, clSx, clSy, w, h) {
      let drawn = 0;
      ctx.beginPath();
      for (let i = 0; i < list.length; i += 1) {
        const a = list[i][0];
        const b = list[i][1];
        if (sc[a * 3 + 2] < 0 || sc[b * 3 + 2] < 0) continue;
        const x1 = sc[a * 3], y1 = sc[a * 3 + 1];
        const x2 = sc[b * 3], y2 = sc[b * 3 + 1];
        if ((x1 < -60 && x2 < -60) || (x1 > w + 60 && x2 > w + 60) || (y1 < -60 && y2 < -60) || (y1 > h + 60 && y2 > h + 60)) continue;
        const ctrl = computeBundledArcControl(x1, y1, x2, y2, {
          gx: clSx,
          gy: clSy,
          bendRatio: 0.14,
          minBow: 4,
          maxBow: 26,
          sign: i % 2 === 0 ? 1 : -1,
        });
        ctx.moveTo(x1, y1);
        ctx.quadraticCurveTo(ctrl.cx, ctrl.cy, x2, y2);
        drawn += 1;
      }
      return drawn;
    }

    function appendFourPointGlintPath(ctx, x, y, r) {
      const inner = r * 0.28;
      for (let i = 0; i < 8; i += 1) {
        const ang = (i * Math.PI) / 4;
        const rad = i % 2 === 0 ? r : inner;
        const px = x + Math.cos(ang) * rad;
        const py = y + Math.sin(ang) * rad;
        if (i === 0) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
      }
      ctx.closePath();
    }

    function drawFourPointGlint(ctx, x, y, r) {
      ctx.beginPath();
      appendFourPointGlintPath(ctx, x, y, r);
    }

    // World-space 2D concave hull & anisotropic covariance cache (recomputed ONCE per data/mask rev, 0ms on hover/pan!)
    function ensureVectorHullsCache2D(vs, mask) {
      const rev = (vs && vs.revision) || 0;
      const key = rev + "|" + st.baseRev + "|" + (mask ? st.maskRev : "all");
      if (st.cachedHulls2DKey === key && st.cachedHulls2DVs === vs && st.cachedHulls2D.size > 0) return st.cachedHulls2D;
      const cache = new Map();
      const clusters = (vs && vs.clusters) || [];
      const cols = vs && vs.columns;
      const n = (vs && vs.count) || 0;
      const clVis = new Map();
      const clWorldPts = new Map();
      if (clusters.length > 0 && cols && cols.c) {
        const sampleStep = n > 2400 ? Math.max(1, Math.floor(n / 1800)) : 1;
        for (let i = 0; i < n; i += 1) {
          if (mask && !mask[i]) continue;
          const cid = cols.c[i];
          clVis.set(cid, (clVis.get(cid) || 0) + 1);
          if (i % sampleStep === 0) {
            let arr = clWorldPts.get(cid);
            if (!arr) { arr = []; clWorldPts.set(cid, arr); }
            arr.push([cols.x[i], cols.y[i]]);
          }
        }
      }
      for (let ci = 0; ci < clusters.length; ci += 1) {
        const cl = clusters[ci];
        if (!cl) continue;
        const vc = mask ? (clVis.get(cl.id) || 0) : (cl.count || clVis.get(cl.id) || 0);
        const wPts = clWorldPts.get(cl.id) || null;
        const hasHull = Array.isArray(cl.hull) && cl.hull.length >= 3;
        const smoothHull = (hasHull || (wPts && wPts.length >= 3))
          ? computeClusterOrganicHull2D({
              id: cl.id,
              cx: cl.cx,
              cy: cl.cy,
              radius: cl.radius,
              hull: hasHull ? cl.hull : undefined,
              points: wPts && wPts.length >= 3 ? wPts : undefined,
            }, 0.78)
          : null;
        // Scale-invariant world-space covariance normalized by unit radius for zero-alloc nebula rendering
        let covUnit = null;
        if (wPts && wPts.length >= 3) {
          const baseRadW = Math.max(0.05, cl.radius || 0.18);
          const worldCov = computeClusterCovariance2D(wPts, cl.cx || 0, cl.cy || 0, baseRadW * 1.68, cl.id);
          // Recompute directly in normalized unit space since computeClusterCovariance2D clamps fb >= 24px
          const scaleNorm = 100 / baseRadW;
          const normPts = new Array(wPts.length);
          for (let k = 0; k < wPts.length; k += 1) {
            normPts[k] = [(wPts[k][0] - (cl.cx || 0)) * scaleNorm, (wPts[k][1] - (cl.cy || 0)) * scaleNorm];
          }
          const nc = computeClusterCovariance2D(normPts, 0, 0, 100, cl.id);
          covUnit = { rxMul: nc.rx / 100, ryMul: nc.ry / 100, theta: nc.theta || worldCov.theta };
        }
        cache.set(cl.id, { visCount: vc, smoothHull, covUnit });
      }
      st.cachedHulls2DKey = key;
      st.cachedHulls2DVs = vs;
      st.cachedHulls2D = cache;
      return cache;
    }

    function bakeVectorBase2D(bctx, w, h, dpr, t) {
      const vs = st.vectorData;
      const cols = vs.columns;
      const n = vs.count;
      const mask = st.vectorMask;
      const clusters = vs.clusters || [];
      const zoom = st.cam.zoom;
      const TWO_PI = Math.PI * 2;

      bctx.save();
      bctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      drawCelestialBackdrop(bctx, w, h, t);

      // 1. Hubble-Grade Anisotropic Nebula Washes & Cached World-Space IAU Territory Contours
      const hullCache = (st.showNebula || st.showHulls) && clusters.length > 0 ? ensureVectorHullsCache2D(vs, mask) : null;
      const focusedVecCluster = (() => {
        if (st.hoveredClusterId !== null && st.hoveredClusterId !== undefined) return st.hoveredClusterId;
        if (st.hovered && st.hovered.kind === "memory" && cols && cols.c && Number.isFinite(st.hovered.index)) {
          return cols.c[st.hovered.index];
        }
        if (st.selected && st.selected.kind === "memory" && cols && cols.c && Number.isFinite(st.selected.index)) {
          return cols.c[st.selected.index];
        }
        return null;
      })();
      if (st.showNebula && clusters.length > 0) {
        const nebulaFade = clamp(1.12 - zoom * 0.06, 0.44, 1.0);
        if (nebulaFade > 0.02) {
          const isEco = st.perfTier === "eco";
          const colorMul = st.filters.colorBy === "cluster" ? 1.0 : 0.86;
          const maxRadPx = Math.max(w, h) * 1.15;
          for (let ci = 0; ci < clusters.length; ci += 1) {
            const cl = clusters[ci];
            const entry = hullCache ? hullCache.get(cl.id) : null;
            let visMul = 1.0;
            if (mask) {
              const vc = entry ? entry.visCount : 0;
              if (vc <= 0) continue;
              visMul = 0.55 + 0.45 * clamp(vc / Math.max(1, cl.count || 1), 0, 1);
            }
            const cRgb = t.clusterPalette[Math.abs(cl.id) % t.clusterPalette.length];
            const [cx, cy, scale] = worldToScreen(cl.cx, cl.cy, w, h);
            const radPx = Math.min(maxRadPx, Math.max(54, (cl.radius || 0.18) * scale * (t.isLight ? 1.72 : 1.68)));
            if (cx + radPx * 1.65 < -80 || cx - radPx * 1.65 > w + 80 || cy + radPx * 1.65 < -80 || cy - radPx * 1.65 > h + 80) continue;
            const cov = entry && entry.covUnit
              ? { rx: radPx * entry.covUnit.rxMul, ry: radPx * entry.covUnit.ryMul, theta: entry.covUnit.theta }
              : null;
            drawNebulaWash2D(bctx, cx, cy, radPx, cRgb, nebulaFade * visMul * colorMul, cl.id, t.isLight, isEco, cov);
          }
        }
      }
      if (st.showHulls && clusters.length > 0) {
        const hullFade = clamp(1.24 - zoom * 0.08, 0.24, 1.0);
        const hullEntries = [];
        for (let ci = 0; ci < clusters.length; ci += 1) {
          const cl = clusters[ci];
          const entry = hullCache ? hullCache.get(cl.id) : null;
          let visMul = 1.0;
          if (mask) {
            const vc = entry ? entry.visCount : 0;
            if (vc <= 0) continue;
            visMul = 0.55 + 0.45 * clamp(vc / Math.max(1, cl.count || 1), 0, 1);
          }
          const sm = entry && entry.smoothHull;
          const hasHull = Array.isArray(cl.hull) && cl.hull.length >= 3;
          if (!sm && !hasHull) continue;
          hullEntries.push({
            id: cl.id,
            cx: cl.cx,
            cy: cl.cy,
            radius: cl.radius,
            smoothHull: sm || undefined,
            hull: !sm && hasHull ? cl.hull : undefined,
            alphaScale: visMul,
          });
        }
        if (hullEntries.length > 0) {
          drawTerritoryHulls2D(bctx, hullEntries, (wx, wy) => worldToScreen(wx, wy, w, h), {
            isLight: t.isLight,
            palette: t.clusterPalette,
            width: w,
            height: h,
            fade: hullFade,
            focusedClusterId: focusedVecCluster,
          });
        }
      }

      // 2. Project 10k+ stars & populate O(1) Uniform Spatial Grid ONCE per viewport/filter change
      if (!st.screenCoords || st.screenCoords.length < n * 3) {
        st.screenCoords = new Float32Array(n * 3);
      }
      const sc = st.screenCoords;
      st.grid.clear();
      const baseScale = Math.min(w, h) * viewportScaleFactor() * st.cam.zoom;
      const cxCam = st.cam.x;
      const cyCam = st.cam.y;
      const halfW = w * 0.5;
      const halfH = h * 0.5;
      // Logarithmic sub-linear zoom radius: world gaps grow 40x while dots stay razor-sharp pinpoints!
      const zoomR = clamp(0.72 + Math.log2(1 + zoom) * 0.13, 0.72, 1.38);
      const pickFloor = zoom > 6 ? 2.2 : 3.5;
      const pinnedList = [];

      // Group pinpoint stars by discrete palette color + apparent-magnitude hierarchy:
      // ~75% fine field stars (0.9-1.25px), ~20% luminous mid-tier jewels (1.55-2.15px), ~5% hero beacons (2.7-3.9px w/ 4-pt spikes!)
      const fineBuckets = new Map();
      const midBuckets = new Map();
      const specCoords = [];
      const heroDraws = [];
      const pinnedDraws = [];

      // Fast deterministic magnitude cutoff for top ~5% hero beacons & top ~25% mid-tier jewels
      const heroCap = Math.min(180, Math.max(18, Math.round(n * 0.05)));
      const midImpFloor = 0.62;
      const heroImpFloor = 0.82;

      for (let i = 0; i < n; i += 1) {
        if (mask && !mask[i]) {
          sc[i * 3 + 2] = -1;
          continue;
        }
        const sx = halfW + (cols.x[i] - cxCam) * baseScale;
        const sy = halfH + (cols.y[i] - cyCam) * baseScale;
        const imp = (cols.w[i] || 30) / 100;
        const sal = cols.sal ? (cols.sal[i] || 30) / 100 : imp;
        const magScore = imp * 0.7 + sal * 0.3;
        const dur = cols.d[i] || 2;
        const isHeroBeacon = dur !== 4 && magScore >= heroImpFloor && heroDraws.length < heroCap * 5;
        const isMidJewel = dur !== 4 && !isHeroBeacon && (dur === 3 || magScore >= midImpFloor);
        const baseR = dur === 4
          ? clamp(2.8 + imp * 1.0, 2.8, 3.85)
          : isHeroBeacon
            ? clamp(2.5 + imp * 0.9, 2.5, 3.4)
            : isMidJewel
              ? clamp(1.55 + imp * 0.55, 1.55, 2.15)
              : clamp(0.88 + imp * 0.38, 0.88, 1.28);
        const r = baseR * zoomR;
        sc[i * 3] = sx;
        sc[i * 3 + 1] = sy;
        sc[i * 3 + 2] = r;
        if (sx < -24 || sx > w + 24 || sy < -24 || sy > h + 24) continue;

        st.grid.insert(i, sx, sy, r > pickFloor ? r : pickFloor);
        const rgb = vectorPointColor(i);
        const rgbKey = (rgb[0] << 16) | (rgb[1] << 8) | rgb[2];
        if (dur === 4) {
          pinnedDraws.push(i, sx, sy, r, rgbKey, rgb);
          if (pinnedList.length < 36) pinnedList.push(i);
        } else if (isHeroBeacon) {
          heroDraws.push(sx, sy, r, rgbKey, rgb);
        } else {
          const mapRef = isMidJewel ? midBuckets : fineBuckets;
          let b = mapRef.get(rgbKey);
          if (!b) {
            b = { rgb, pts: [] };
            mapRef.set(rgbKey, b);
          }
          b.pts.push(sx, sy, r);
          if (isMidJewel) {
            specCoords.push(sx, sy, r * (t.isLight ? 0.36 : 0.42));
          }
        }
      }
      st.pinnedIndices = pinnedList;

      // 3. Curved Constellation Edge Bundling (星河引力弧线):
      //    Differentiated Top Inter-Cluster Semantic Bridges + Intra-Cluster Constellation Ribs
      st.projectedBridges = [];
      const topo = st.vectorTopology || (st.vectorTopology = buildVectorEdgeTopology(vs));
      if (st.edgeStyle !== "focus" && (topo.bridges.length > 0 || topo.totalRibs > 0)) {
        const [gSx, gSy] = worldToScreen(topo.gx, topo.gy, w, h);
        const isEco = st.perfTier === "eco";
        const isCrisp = st.edgeStyle === "crisp";
        bctx.save();
        bctx.lineCap = "round";
        bctx.lineJoin = "round";

        // 3A. Secondary Intra-Cluster Threads (in High-Contrast "清晰星轨" mode)
        if (isCrisp && topo.extraRibsByCluster.size > 0) {
          const secVis = computeEdgeVisualStyle("secondary", 0.55, t.isLight, st.edgeStyle, st.edgeBrightness);
          bctx.lineWidth = secVis.coreWidth;
          for (const [cid, list] of topo.extraRibsByCluster.entries()) {
            const cl = topo.clusterMap.get(cid);
            const [clSx, clSy] = cl ? worldToScreen(cl.cx, cl.cy, w, h) : [gSx, gSy];
            const col = clusterFilamentRgb(cid, t);
            bctx.strokeStyle = rgba(col, secVis.coreAlpha);
            if (traceClusterRibsPath(bctx, list, sc, clSx, clSy, w, h) > 0) {
              bctx.stroke();
            }
          }
        }

        // 3B. Intra-Cluster Constellation Ribs:
        // - crisp (完整骨架): ALWAYS visible at panorama; light themes deepen ink chroma for contrast
        // - ribbon (主题连线): 0 clutter at panorama (zoom < 1.85), softly emerges only on deep zoom
        if (topo.ribsByCluster.size > 0 && (isCrisp || st.cam.zoom >= 1.85)) {
          const ribVis = computeEdgeVisualStyle("rib", 0.56, t.isLight, st.edgeStyle, st.edgeBrightness);
          for (const [cid, list] of topo.ribsByCluster.entries()) {
            const cl = topo.clusterMap.get(cid);
            const [clSx, clSy] = cl ? worldToScreen(cl.cx, cl.cy, w, h) : [gSx, gSy];
            const rawCol = clusterFilamentRgb(cid, t);
            const col = t.isLight
              ? [Math.round(rawCol[0] * 0.68 + 31 * 0.32), Math.round(rawCol[1] * 0.68 + 41 * 0.32), Math.round(rawCol[2] * 0.68 + 61 * 0.32)]
              : rawCol;
            const drawn = traceClusterRibsPath(bctx, list, sc, clSx, clSy, w, h);
            if (drawn <= 0) continue;
            if (!t.isLight && !isEco && ribVis.glowAlpha > 0.01) {
              bctx.lineWidth = ribVis.glowWidth;
              bctx.strokeStyle = rgba(col, ribVis.glowAlpha);
              bctx.stroke();
            }
            bctx.lineWidth = ribVis.coreWidth;
            bctx.strokeStyle = rgba(col, ribVis.coreAlpha);
            bctx.stroke();
          }
        }

        // 3C. Top Inter-Cluster Semantic Bridges:
        // - ribbon: sweeping single-strand cluster arcs (bendRatio=0.24)
        // - crisp: taut architectural trunks (bendRatio=0.06, dual-track deep ink on light / star-silver on dark)
        const bridges = topo.bridges;
        const maxBridgeDraw = isEco ? Math.min(bridges.length, 20) : (isCrisp ? bridges.length : Math.min(bridges.length, 28));
        const isArchival2d = st.starColorway === "archival_ivory";
        const crispSrcRgb = t.isLight
          ? (isArchival2d ? [68, 58, 46] : [44, 62, 92])
          : [214, 232, 255];
        const crispTgtRgb = t.isLight
          ? (isArchival2d ? [96, 76, 54] : [58, 78, 110])
          : [245, 217, 152];
        for (let bi = 0; bi < maxBridgeDraw; bi += 1) {
          const br = bridges[bi];
          const [guideSx, guideSy] = worldToScreen(br.guideWx, br.guideWy, w, h);
          const srcRgb = isCrisp ? crispSrcRgb : clusterFilamentRgb(br.ca, t);
          const tgtRgb = isCrisp ? crispTgtRgb : clusterFilamentRgb(br.cb, t);
          const strandCap = !isEco && isCrisp ? Math.min(br.strands.length, 2) : 1;
          for (let si = 0; si < strandCap; si += 1) {
            const pair = br.strands[si];
            const a = pair[0];
            const b = pair[1];
            if (sc[a * 3 + 2] < 0 || sc[b * 3 + 2] < 0) continue;
            const x1 = sc[a * 3], y1 = sc[a * 3 + 1];
            const x2 = sc[b * 3], y2 = sc[b * 3 + 1];
            if ((x1 < -90 && x2 < -90) || (x1 > w + 90 && x2 > w + 90) || (y1 < -90 && y2 < -90) || (y1 > h + 90 && y2 > h + 90)) continue;
            const ctrl = computeBundledArcControl(x1, y1, x2, y2, {
              gx: gSx,
              gy: gSy,
              guideX: guideSx,
              guideY: guideSy,
              bundleFactor: isCrisp ? 0.14 : 0.34,
              bendRatio: isCrisp ? 0.06 : 0.24,
              minBow: isCrisp ? 4 : 14,
              maxBow: isCrisp ? 28 : 88,
              strandOffset: si === 0 ? 0 : (bi % 2 === 0 ? 6 : -6),
              sign: bi % 2 === 0 ? 1 : -1,
            });
            const strandW = si === 0 ? br.weight : br.weight * 0.56;
            const vis = computeEdgeVisualStyle("bridge", strandW, t.isLight, st.edgeStyle, st.edgeBrightness);
            drawLuminousArc2D(bctx, x1, y1, ctrl.cx, ctrl.cy, x2, y2, srcRgb, tgtRgb, vis, t.isLight, isEco || si > 0, false);
            if (si === 0 && st.projectedBridges.length < 14 && ctrl.dist >= 34) {
              st.projectedBridges.push({
                x1, y1, cx: ctrl.cx, cy: ctrl.cy, x2, y2,
                srcRgb, tgtRgb,
                weight: br.weight,
                seed: ((br.ca * 0.381966 + br.cb * 0.618034) % 1 + 1) % 1,
                speed: 0.68 + br.weight * 0.45,
              });
            }
          }
        }
        bctx.restore();
      }

      // 4A. Batched Fine Field Stars (~75% — airy layered mineral stippling in Light mode; crisp starfield in Dark)
      const fineAlpha = t.isLight ? (n > 3000 ? 0.48 : 0.56) : (n > 3000 ? 0.64 : 0.74);
      for (const bucket of fineBuckets.values()) {
        const pts = bucket.pts;
        bctx.fillStyle = rgba(bucket.rgb, fineAlpha);
        bctx.beginPath();
        for (let k = 0; k < pts.length; k += 3) {
          const sx = pts[k], sy = pts[k + 1], r = pts[k + 2];
          bctx.moveTo(sx + r, sy);
          bctx.arc(sx, sy, r, 0, TWO_PI);
        }
        bctx.fill();
      }

      // 4B. Batched Mid-Tier Luminous Jewels (~20% — luminous mineral jewels + bright pinpoint centers!)
      const midAlpha = t.isLight ? 0.72 : 0.88;
      for (const bucket of midBuckets.values()) {
        const pts = bucket.pts;
        bctx.fillStyle = rgba(bucket.rgb, midAlpha);
        bctx.beginPath();
        for (let k = 0; k < pts.length; k += 3) {
          const sx = pts[k], sy = pts[k + 1], r = pts[k + 2];
          bctx.moveTo(sx + r, sy);
          bctx.arc(sx, sy, r, 0, TWO_PI);
        }
        bctx.fill();
      }
      if (specCoords.length > 0) {
        bctx.fillStyle = t.isLight ? "rgba(255,255,255,0.82)" : "rgba(255,252,244,0.68)";
        bctx.beginPath();
        for (let k = 0; k < specCoords.length; k += 3) {
          const sx = specCoords[k], sy = specCoords[k + 1], r = specCoords[k + 2];
          bctx.moveTo(sx + r, sy);
          bctx.arc(sx, sy, r, 0, TWO_PI);
        }
        bctx.fill();
      }

      // 5. Batched Top ~5% Hero Beacons & Pinned Stars (grouped by color bucket -> ~16 draw calls instead of ~600!)
      const useFourPointSpikes = !t.isLight && (t.starColorway === "obsidian_gold" || t.starColorway === "spectrum");
      const heroCorePts = [];
      if (heroDraws.length > 0) {
        const heroBuckets = new Map();
        if (useFourPointSpikes && st.perfTier !== "eco") {
          bctx.save();
          bctx.globalAlpha = t.starColorway === "obsidian_gold" ? 0.24 : 0.14;
          for (let k = 0; k < heroDraws.length; k += 5) {
            const sx = heroDraws[k], sy = heroDraws[k + 1], r = heroDraws[k + 2];
            const sp = getGlowSprite(String(heroDraws[k + 3]), heroDraws[k + 4], false);
            if (sp) { const hr = r * 2.4; bctx.drawImage(sp, sx - hr, sy - hr, hr * 2, hr * 2); }
          }
          bctx.restore();
        }
        for (let k = 0; k < heroDraws.length; k += 5) {
          const sx = heroDraws[k], sy = heroDraws[k + 1], r = heroDraws[k + 2];
          const rgbKey = heroDraws[k + 3], rgb = heroDraws[k + 4];
          let b = heroBuckets.get(rgbKey);
          if (!b) { b = { rgb, pts: [] }; heroBuckets.set(rgbKey, b); }
          b.pts.push(sx, sy, r);
          heroCorePts.push(sx, sy, r * (t.isLight ? 0.34 : 0.40));
        }
        if (t.isLight) {
          for (const b of heroBuckets.values()) {
            const pts = b.pts;
            bctx.fillStyle = rgba(b.rgb, 0.10);
            bctx.beginPath();
            for (let j = 0; j < pts.length; j += 3) {
              const hr = pts[j + 2] * 1.85;
              bctx.moveTo(pts[j] + hr, pts[j + 1]);
              bctx.arc(pts[j], pts[j + 1], hr, 0, TWO_PI);
            }
            bctx.fill();
          }
        }
        for (const b of heroBuckets.values()) {
          const pts = b.pts;
          if (useFourPointSpikes) {
            bctx.fillStyle = rgba(mixRgb(b.rgb, [255, 250, 236], 0.35), 0.92);
            bctx.beginPath();
            for (let j = 0; j < pts.length; j += 3) appendFourPointGlintPath(bctx, pts[j], pts[j + 1], pts[j + 2] * 1.32);
            bctx.fill();
          } else {
            bctx.fillStyle = rgba(t.isLight ? b.rgb : mixRgb(b.rgb, [242, 240, 234], 0.22), t.isLight ? 0.92 : 0.94);
            bctx.beginPath();
            for (let j = 0; j < pts.length; j += 3) {
              const rr = pts[j + 2] * 1.05;
              bctx.moveTo(pts[j] + rr, pts[j + 1]);
              bctx.arc(pts[j], pts[j + 1], rr, 0, TWO_PI);
            }
            bctx.fill();
            bctx.strokeStyle = rgba(b.rgb, t.isLight ? 0.36 : 0.34);
            bctx.lineWidth = 0.75;
            bctx.beginPath();
            for (let j = 0; j < pts.length; j += 3) {
              const rr = pts[j + 2] * 1.65;
              bctx.moveTo(pts[j] + rr, pts[j + 1]);
              bctx.arc(pts[j], pts[j + 1], rr, 0, TWO_PI);
            }
            bctx.stroke();
          }
        }
        bctx.fillStyle = t.isLight ? (t.isArchivalIvory ? "rgba(249,246,240,0.92)" : "rgba(255,255,255,0.92)") : "rgba(252,250,244,0.90)";
        bctx.beginPath();
        for (let j = 0; j < heroCorePts.length; j += 3) {
          bctx.moveTo(heroCorePts[j] + heroCorePts[j + 2], heroCorePts[j + 1]);
          bctx.arc(heroCorePts[j], heroCorePts[j + 1], heroCorePts[j + 2], 0, TWO_PI);
        }
        bctx.fill();
      }
      if (pinnedDraws.length > 0) {
        const pinBuckets = new Map();
        const pinCores = [];
        if (useFourPointSpikes && st.perfTier !== "eco") {
          bctx.save();
          bctx.globalAlpha = t.starColorway === "obsidian_gold" ? 0.28 : 0.16;
          for (let k = 0; k < pinnedDraws.length; k += 6) {
            const sx = pinnedDraws[k + 1], sy = pinnedDraws[k + 2], r = pinnedDraws[k + 3];
            const sp = getGlowSprite(String(pinnedDraws[k + 4]), pinnedDraws[k + 5], false);
            if (sp) { const hr = r * 3.0; bctx.drawImage(sp, sx - hr, sy - hr, hr * 2, hr * 2); }
          }
          bctx.restore();
        }
        for (let k = 0; k < pinnedDraws.length; k += 6) {
          const sx = pinnedDraws[k + 1], sy = pinnedDraws[k + 2], r = pinnedDraws[k + 3];
          const rgbKey = pinnedDraws[k + 4], rgb = pinnedDraws[k + 5];
          let b = pinBuckets.get(rgbKey);
          if (!b) { b = { rgb, pts: [] }; pinBuckets.set(rgbKey, b); }
          b.pts.push(sx, sy, r);
          if (t.isLight) pinCores.push(sx, sy, r * 0.34);
        }
        if (t.isLight) {
          for (const b of pinBuckets.values()) {
            const pts = b.pts;
            bctx.fillStyle = rgba(b.rgb, 0.12);
            bctx.beginPath();
            for (let j = 0; j < pts.length; j += 3) {
              const hr = pts[j + 2] * 2.0;
              bctx.moveTo(pts[j] + hr, pts[j + 1]);
              bctx.arc(pts[j], pts[j + 1], hr, 0, TWO_PI);
            }
            bctx.fill();
          }
        }
        for (const b of pinBuckets.values()) {
          const pts = b.pts;
          if (useFourPointSpikes) {
            bctx.fillStyle = rgba(mixRgb(b.rgb, [255, 250, 232], 0.45), 0.96);
            bctx.beginPath();
            for (let j = 0; j < pts.length; j += 3) appendFourPointGlintPath(bctx, pts[j], pts[j + 1], pts[j + 2] * 1.44);
            bctx.fill();
          } else {
            bctx.fillStyle = rgba(t.isLight ? b.rgb : mixRgb(b.rgb, [246, 242, 232], 0.28), 0.95);
            bctx.beginPath();
            for (let j = 0; j < pts.length; j += 3) {
              const rr = pts[j + 2] * 1.12;
              bctx.moveTo(pts[j] + rr, pts[j + 1]);
              bctx.arc(pts[j], pts[j + 1], rr, 0, TWO_PI);
            }
            bctx.fill();
            bctx.strokeStyle = rgba(b.rgb, t.isLight ? 0.50 : 0.48);
            bctx.lineWidth = 0.9;
            bctx.beginPath();
            for (let j = 0; j < pts.length; j += 3) {
              const rr = pts[j + 2] * 1.85;
              bctx.moveTo(pts[j] + rr, pts[j + 1]);
              bctx.arc(pts[j], pts[j + 1], rr, 0, TWO_PI);
            }
            bctx.stroke();
          }
        }
        if (pinCores.length > 0) {
          bctx.fillStyle = t.isArchivalIvory ? "rgba(249,246,240,0.94)" : "rgba(255,255,255,0.94)";
          bctx.beginPath();
          for (let j = 0; j < pinCores.length; j += 3) {
            bctx.moveTo(pinCores[j] + pinCores[j + 2], pinCores[j + 1]);
            bctx.arc(pinCores[j], pinCores[j + 1], pinCores[j + 2], 0, TWO_PI);
          }
          bctx.fill();
        }
      }

      bctx.restore();
    }

    function drawDynamicVectorStar(ctx, idx, w, h, t, nowMs, flags) {
      const sc = st.screenCoords;
      const r = sc[idx * 3 + 2];
      if (r < 0) return;
      const sx = sc[idx * 3];
      const sy = sc[idx * 3 + 1];
      if (sx < -20 || sx > w + 20 || sy < -20 || sy > h + 20) return;

      const cols = st.vectorData.columns;
      const rgb = vectorPointColor(idx);
      const dur = cols.d[idx] || 2;
      const isSel = flags.isSel, isHov = flags.isHov, isNbr = flags.isNbr;
      const isProbe = flags.isProbe, isNew = flags.isNew;

      if (!t.isLight && st.perfTier !== "eco") {
        const pulse = reducedMotion ? 1 : 1 + 0.14 * Math.sin(nowMs * 0.0045 + idx * 0.2);
        const haloR = (isSel || isHov ? r * 5.2 : isNew || isProbe ? r * 4.4 : r * 3.2) * pulse;
        const glowRgb = isSel || isProbe || isNew ? t.gold : rgb;
        const sp = getGlowSprite(isSel || isProbe || isNew ? "gold" : String((glowRgb[0] << 16) | (glowRgb[1] << 8) | glowRgb[2]), glowRgb, false);
        if (sp) ctx.drawImage(sp, sx - haloR, sy - haloR, haloR * 2, haloR * 2);
      } else if (t.isLight && (isSel || isHov || isProbe || isNew)) {
        const pulse = reducedMotion ? 1 : 1 + 0.12 * Math.sin(nowMs * 0.005);
        ctx.beginPath();
        ctx.arc(sx, sy, r * 3.2 * pulse, 0, Math.PI * 2);
        ctx.fillStyle = rgba(isProbe || isNew ? t.gold : t.accent, 0.22);
        ctx.fill();
      }

      const drawR = isSel ? Math.max(r * 1.65, 4.2) : isHov || isNbr ? Math.max(r * 1.32, 3.0) : r;
      if (dur === 4) {
        drawFourPointGlint(ctx, sx, sy, drawR * 1.65);
        ctx.fillStyle = rgba(t.isLight ? rgb : mixRgb(rgb, [255, 250, 232], 0.45), 1.0);
        ctx.fill();
      } else {
        ctx.beginPath();
        ctx.arc(sx, sy, drawR, 0, Math.PI * 2);
        ctx.fillStyle = rgba(rgb, t.isLight ? 0.94 : 0.92);
        ctx.fill();
        if (!t.isLight) {
          ctx.beginPath();
          ctx.arc(sx, sy, drawR * 0.44, 0, Math.PI * 2);
          ctx.fillStyle = "rgba(255,252,244,0.95)";
          ctx.fill();
        }
      }

      if (isSel) {
        const pulse = reducedMotion ? 1 : 1 + 0.10 * Math.sin(nowMs * 0.004);
        ctx.beginPath();
        ctx.arc(sx, sy, drawR + 4.5, 0, Math.PI * 2);
        ctx.strokeStyle = rgba(t.isLight ? t.accent : t.gold, 0.92);
        ctx.lineWidth = 1.45;
        ctx.stroke();
        ctx.beginPath();
        ctx.arc(sx, sy, (drawR + 9.5) * pulse, 0, Math.PI * 2);
        ctx.strokeStyle = rgba(t.isLight ? t.accent : [255, 246, 214], 0.46);
        ctx.lineWidth = 1.0;
        ctx.stroke();
      } else if (isHov) {
        // Subtle 2D Voronoi magnetic capture halo ring (zero shadowBlur, precision observatory reticle)
        const magPulse = reducedMotion ? 1 : 1 + 0.06 * Math.sin(nowMs * 0.006);
        const magR = (drawR + 5.8) * magPulse;
        ctx.save();
        ctx.beginPath();
        ctx.arc(sx, sy, magR, 0, Math.PI * 2);
        ctx.strokeStyle = rgba(t.isLight ? t.accent : t.gold, 0.72);
        ctx.lineWidth = 1.15;
        ctx.stroke();
        ctx.beginPath();
        ctx.arc(sx, sy, magR + 3.2, 0, Math.PI * 2);
        ctx.strokeStyle = rgba(t.isLight ? t.accent : rgb, 0.26);
        ctx.lineWidth = 0.85;
        ctx.stroke();
        if (st.hovered && st.hovered.magnetic && Number.isFinite(st.hovered.sx) && Number.isFinite(st.hovered.sy)) {
          const dist = Math.hypot(st.hovered.sx - sx, st.hovered.sy - sy);
          if (dist > magR + 1.5 && dist <= 28) {
            ctx.beginPath();
            ctx.moveTo(st.hovered.sx, st.hovered.sy);
            ctx.lineTo(sx, sy);
            ctx.strokeStyle = rgba(t.isLight ? t.accent : t.gold, clamp(0.32 * (1 - dist / 28), 0.08, 0.30));
            ctx.lineWidth = 0.75;
            if (typeof ctx.setLineDash === "function") ctx.setLineDash([2.5, 2.5]);
            ctx.stroke();
            if (typeof ctx.setLineDash === "function") ctx.setLineDash([]);
          }
        }
        ctx.restore();
      } else if (isNbr) {
        ctx.beginPath();
        ctx.arc(sx, sy, drawR + 2.6, 0, Math.PI * 2);
        ctx.strokeStyle = rgba(t.isLight ? t.accent : [232, 242, 255], 0.58);
        ctx.lineWidth = 0.9;
        ctx.stroke();
      }
    }

    function drawVectorSpace2D(ctx, w, h, dpr, t, nowMs) {
      const vs = st.vectorData;
      if (!vs || !vs.count) {
        drawCelestialBackdrop(ctx, w, h, t);
        return;
      }
      const cols = vs.columns;
      const n = vs.count;
      const clusters = vs.clusters || [];
      const zoom = st.cam.zoom;
      const neighbors = activeNeighborSet();

      // 1. Pre-Baked Offscreen Static Sky Blit (~0.2ms on hover/overlay frames!)
      const bctx = ensureBaseCanvas(w, h, dpr);
      const baseKey =
        w + "|" + h + "|" + dpr + "|" + st.stageTheme + "|" + t.palette + "|" +
        st.cam.x.toFixed(5) + "|" + st.cam.y.toFixed(5) + "|" + st.cam.zoom.toFixed(5) + "|" +
        st.baseRev + "|" + st.filters.colorBy + "|" + st.edgeStyle + "|" + st.edgeBrightness.toFixed(2) + "|" + (st.showNebula ? 1 : 0) + "|" + (st.showHulls ? 1 : 0) + "|" + st.perfTier;
      if (bctx) {
        if (st.baseKey !== baseKey) {
          bakeVectorBase2D(bctx, w, h, dpr, t);
          st.baseKey = baseKey;
        }
        ctx.drawImage(st.baseCanvas, 0, 0, w, h);
      } else {
        bakeVectorBase2D(ctx, w, h, dpr, t);
      }

      // Soft focus dimming veil over cached static sky (~15% residual ambient visibility!)
      if (st.dimAlpha > 0.01) {
        ctx.fillStyle = rgba(t.isLight ? t.surface : t.bg, st.dimAlpha * (t.isLight ? 0.82 : 0.84));
        ctx.fillRect(0, 0, w, h);
      }

      // Dynamic focused-territory elevation via O(1) cached world-space organic hull (0ms per hover frame!)
      if (st.showHulls && clusters.length > 0) {
        const focVecCid =
          st.hoveredClusterId !== null && st.hoveredClusterId !== undefined
            ? st.hoveredClusterId
            : st.hovered && st.hovered.kind === "memory" && cols && cols.c && Number.isFinite(st.hovered.index)
              ? cols.c[st.hovered.index]
              : st.selected && st.selected.kind === "memory" && cols && cols.c && Number.isFinite(st.selected.index)
                ? cols.c[st.selected.index]
                : null;
        if (focVecCid !== null && focVecCid !== undefined) {
          const fCl = clusters.find((c) => c && c.id === focVecCid);
          if (fCl) {
            const hullCache = ensureVectorHullsCache2D(vs, st.vectorMask);
            const cached = hullCache.get(fCl.id);
            const sm = cached && cached.smoothHull;
            const hasH = Array.isArray(fCl.hull) && fCl.hull.length >= 3;
            if (sm || hasH) {
              drawTerritoryHulls2D(ctx, [{ id: fCl.id, cx: fCl.cx, cy: fCl.cy, radius: fCl.radius, smoothHull: sm || undefined, hull: !sm && hasH ? fCl.hull : undefined, focused: true }], (wx, wy) => worldToScreen(wx, wy, w, h), {
                isLight: t.isLight,
                palette: t.clusterPalette,
                width: w,
                height: h,
                fade: 1,
                focusedClusterId: fCl.id,
              });
            }
          }
        }
      }

      const sc = st.screenCoords;
      const topo = st.vectorTopology;
      const isEco = st.perfTier === "eco";

      // 1B. Slow-Drifting Energy Pulses (enabled only for opt-in spectrum / obsidian_gold presets; observatory & archival_ivory stay calm)
      if (
        (t.starColorway === "spectrum" || t.starColorway === "obsidian_gold") &&
        !t.isLight &&
        st.edgeStyle !== "focus" &&
        st.motionEnabled &&
        !reducedMotion &&
        !isEco &&
        st.dimAlpha < 0.25 &&
        st.projectedBridges &&
        st.projectedBridges.length > 0
      ) {
        const pulseList = st.projectedBridges;
        const maxPulses = Math.min(pulseList.length, t.isLight ? 8 : 12);
        const clock = st.edgePulseClock || 0;
        const bri = clampEdgeBrightness(st.edgeBrightness);
        ctx.save();
        ctx.lineCap = "round";
        for (let pi = 0; pi < maxPulses; pi += 1) {
          const pb = pulseList[pi];
          const pT = ((clock * 0.000105 * pb.speed + pb.seed) % 1 + 1) % 1;
          const endFade = Math.sin(pT * Math.PI);
          if (endFade <= 0.04) continue;
          const head = evalQuadBezier(pb.x1, pb.y1, pb.cx, pb.cy, pb.x2, pb.y2, pT);
          const colBase = mixRgb(pb.srcRgb, pb.tgtRgb, pT);
          const sparkCol = t.isLight ? mixRgb(colBase, [255, 232, 168], 0.24) : mixRgb(colBase, [255, 250, 234], 0.58);
          const tailStart = Math.max(0, pT - 0.11);
          const p1 = evalQuadBezier(pb.x1, pb.y1, pb.cx, pb.cy, pb.x2, pb.y2, tailStart);
          const p2 = evalQuadBezier(pb.x1, pb.y1, pb.cx, pb.cy, pb.x2, pb.y2, (tailStart + pT) * 0.5);
          const wakeGrad = ctx.createLinearGradient(p1.x, p1.y, head.x, head.y);
          wakeGrad.addColorStop(0, rgba(sparkCol, 0));
          wakeGrad.addColorStop(1, rgba(sparkCol, clamp((t.isLight ? 0.52 : 0.72) * endFade * Math.min(1.25, bri), 0, 0.92)));
          ctx.strokeStyle = wakeGrad;
          ctx.lineWidth = 1.5 + pb.weight * 0.85;
          ctx.beginPath();
          ctx.moveTo(p1.x, p1.y);
          ctx.quadraticCurveTo(p2.x, p2.y, head.x, head.y);
          ctx.stroke();

          if (!t.isLight) {
            const sp = getGlowSprite("p:" + ((sparkCol[0] << 16) | (sparkCol[1] << 8) | sparkCol[2]), sparkCol, false);
            if (sp) {
              const hr = 6.5 + pb.weight * 3.5;
              ctx.globalAlpha = clamp(0.68 * endFade * Math.min(1.25, bri), 0, 0.92);
              ctx.drawImage(sp, head.x - hr, head.y - hr, hr * 2, hr * 2);
              ctx.globalAlpha = 1;
            }
          }
          ctx.beginPath();
          ctx.arc(head.x, head.y, 1.45 + pb.weight * 0.65, 0, Math.PI * 2);
          ctx.fillStyle = rgba(t.isLight ? sparkCol : [255, 253, 245], clamp((t.isLight ? 0.80 : 0.94) * endFade, 0, 1));
          ctx.fill();
        }
        ctx.restore();
      }

      // 2. Radiant Interactive Focus Bloom: Selected/Hovered Star OR Hovered/Isolated Cluster Pill!
      const activeFocus =
        (st.hovered && st.hovered.kind === "memory" && st.hovered) ||
        (st.selected && st.selected.kind === "memory" && st.selected) ||
        null;
      const activeClusterId = !activeFocus
        ? (st.hovered && st.hovered.kind === "cluster"
            ? Number(st.hovered.id)
            : st.filters.colorBy === "cluster" && st.filters.legendHover !== ""
              ? Number(st.filters.legendHover)
              : null)
        : null;
      const dynamicDrawn = new Set();
      const [gSx, gSy] = topo ? worldToScreen(topo.gx, topo.gy, w, h) : [w * 0.5, h * 0.5];

      if (activeFocus) {
        const srcIdx = activeFocus.index;
        if (sc[srcIdx * 3 + 2] >= 0) {
          const fx = sc[srcIdx * 3];
          const fy = sc[srcIdx * 3 + 1];
          const srcRgb = t.isLight ? mixRgb(vectorPointColor(srcIdx), [20, 34, 62], 0.14) : mixRgb(vectorPointColor(srcIdx), [255, 248, 224], 0.34);
          // Bloom up to 8 closest semantic constellation rays with glowing core & highlighted endpoints
          const focusNbrs = getVectorFocusNeighbors(srcIdx, 8);
          ctx.save();
          ctx.lineCap = "round";
          for (let i = 0; i < focusNbrs.length; i += 1) {
            const nb = focusNbrs[i];
            if (sc[nb * 3 + 2] < 0) continue;
            const nx = sc[nb * 3];
            const ny = sc[nb * 3 + 1];
            const tgtRgb = t.isLight ? mixRgb(vectorPointColor(nb), [20, 34, 62], 0.14) : mixRgb(vectorPointColor(nb), [244, 249, 255], 0.28);
            const rayW = clamp(1 - i * 0.11, 0.22, 1.0);
            const vis = computeEdgeVisualStyle("focus", rayW, t.isLight, st.edgeStyle, st.edgeBrightness);
            const ctrl = computeBundledArcControl(fx, fy, nx, ny, {
              gx: gSx,
              gy: gSy,
              bendRatio: 0.16,
              minBow: 8,
              maxBow: 48,
              sign: i % 2 === 0 ? 1 : -1,
            });
            drawLuminousArc2D(ctx, fx, fy, ctrl.cx, ctrl.cy, nx, ny, srcRgb, tgtRgb, vis, t.isLight, isEco && i >= 4, false);
          }
          ctx.restore();
        }
      } else if (activeClusterId !== null && Number.isFinite(activeClusterId) && topo) {
        // Cluster Pill / Cluster Title Focus Bloom: illuminate all internal ribs & connected inter-cluster bridges!
        const cl = topo.clusterMap.get(activeClusterId);
        const [clSx, clSy] = cl ? worldToScreen(cl.cx, cl.cy, w, h) : [gSx, gSy];
        const homeRgb = clusterFilamentRgb(activeClusterId, t);
        const homeRibs = topo.ribsByCluster.get(activeClusterId) || [];
        const extraRibs = st.edgeStyle === "crisp" ? (topo.extraRibsByCluster.get(activeClusterId) || []) : [];
        ctx.save();
        ctx.lineCap = "round";
        ctx.lineJoin = "round";
        const allClusterRibs = extraRibs.length ? homeRibs.concat(extraRibs) : homeRibs;
        if (allClusterRibs.length > 0) {
          const drawn = traceClusterRibsPath(ctx, allClusterRibs, sc, clSx, clSy, w, h);
          if (drawn > 0) {
            if (!isEco) {
              ctx.lineWidth = t.isLight ? 3.8 : 4.6;
              ctx.strokeStyle = rgba(homeRgb, t.isLight ? 0.16 : 0.24);
              ctx.stroke();
            }
            ctx.lineWidth = t.isLight ? 1.55 : 1.50;
            ctx.strokeStyle = rgba(homeRgb, t.isLight ? 0.78 : 0.82);
            ctx.stroke();
          }
        }
        // Bloom outgoing inter-cluster bridges connected to this cluster + glow target cluster endpoints!
        const brIndices = topo.bridgesByCluster.get(activeClusterId) || [];
        for (let bi = 0; bi < brIndices.length; bi += 1) {
          const br = topo.bridges[brIndices[bi]];
          if (!br) continue;
          const [guideSx, guideSy] = worldToScreen(br.guideWx, br.guideWy, w, h);
          const srcRgb = clusterFilamentRgb(br.ca, t);
          const tgtRgb = clusterFilamentRgb(br.cb, t);
          const vis = computeEdgeVisualStyle("focus", br.weight, t.isLight, st.edgeStyle, st.edgeBrightness);
          const strandCap = Math.min(br.strands.length, isEco ? 1 : 2);
          for (let si = 0; si < strandCap; si += 1) {
            const pair = br.strands[si];
            const a = pair[0], b = pair[1];
            if (sc[a * 3 + 2] < 0 || sc[b * 3 + 2] < 0) continue;
            const x1 = sc[a * 3], y1 = sc[a * 3 + 1];
            const x2 = sc[b * 3], y2 = sc[b * 3 + 1];
            const ctrl = computeBundledArcControl(x1, y1, x2, y2, {
              gx: gSx,
              gy: gSy,
              guideX: guideSx,
              guideY: guideSy,
              bundleFactor: 0.32,
              bendRatio: 0.19,
              minBow: 12,
              maxBow: 78,
              strandOffset: si === 0 ? 0 : 7,
              sign: bi % 2 === 0 ? 1 : -1,
            });
            drawLuminousArc2D(ctx, x1, y1, ctrl.cx, ctrl.cy, x2, y2, srcRgb, tgtRgb, si === 0 ? vis : {
              coreAlpha: vis.coreAlpha * 0.65,
              glowAlpha: vis.glowAlpha * 0.55,
              coreWidth: vis.coreWidth * 0.72,
              glowWidth: vis.glowWidth * 0.72,
            }, t.isLight, isEco || si > 0, false);
            if (si === 0) {
              // Highlight glowing anchor rings on both endpoints
              for (const [ex, ey, erCol] of [[x1, y1, srcRgb], [x2, y2, tgtRgb]]) {
                ctx.beginPath();
                ctx.arc(ex, ey, 4.6, 0, Math.PI * 2);
                ctx.strokeStyle = rgba(erCol, t.isLight ? 0.84 : 0.92);
                ctx.lineWidth = 1.25;
                ctx.stroke();
              }
            }
          }
        }
        ctx.restore();
      }

      // 3. Lightweight Dynamic Overlay Pass (ONLY focused/hovered/neighbors/probe/newborn/legend stars!)
      if (st.filters.legendHover || activeClusterId !== null) {
        const legendHover = st.filters.legendHover || (activeClusterId !== null ? String(activeClusterId) : "");
        const cb = activeClusterId !== null && !st.filters.legendHover ? "cluster" : st.filters.colorBy;
        const dict = cb === "scope" ? vs.scope_dict : cb === "type" ? vs.type_dict : cb === "emotion" ? vs.emotion_dict : null;
        const arr = cb === "scope" ? cols.s : cb === "type" ? cols.t : cb === "cluster" ? cols.c : cb === "emotion" ? cols.em : cols.s;
        const fillCol = activeClusterId !== null
          ? clusterFilamentRgb(activeClusterId, t)
          : (t.isLight ? t.accent : t.gold);
        ctx.fillStyle = rgba(fillCol, 0.92);
        ctx.beginPath();
        for (let i = 0; i < n; i += 1) {
          const r = sc[i * 3 + 2];
          if (r < 0) continue;
          const ck = dict ? dict[arr[i]] : String(arr[i]);
          if (ck !== legendHover) continue;
          const sx = sc[i * 3], sy = sc[i * 3 + 1];
          ctx.moveTo(sx + r * 1.25, sy);
          ctx.arc(sx, sy, r * 1.25, 0, Math.PI * 2);
        }
        ctx.fill();
      }

      const curTlMonth = (st.tlPlaying || st.tlScrubbing) && st.tlMonths[st.tlEndIdx];
      if (curTlMonth) {
        for (let i = 0; i < n; i += 1) {
          if (sc[i * 3 + 2] < 0) continue;
          if (cols.ts[i] >= curTlMonth.start_ts && cols.ts[i] <= curTlMonth.end_ts) {
            dynamicDrawn.add(i);
            drawDynamicVectorStar(ctx, i, w, h, t, nowMs, { isNew: true });
          }
        }
      }
      if (st.probeResult && Array.isArray(st.probeResult.hits)) {
        for (let i = 0; i < st.probeResult.hits.length; i += 1) {
          const mid = st.probeResult.hits[i].memory_id;
          const idx = st.vectorIdToIdx.get(mid);
          if (idx !== undefined && !dynamicDrawn.has(idx)) {
            dynamicDrawn.add(idx);
            drawDynamicVectorStar(ctx, idx, w, h, t, nowMs, {
              isProbe: true,
              isHov: Boolean(st.probeHoverId && mid === st.probeHoverId),
            });
          }
        }
      }
      if (st.highlightMemoryIds.size > 0) {
        for (const mid of st.highlightMemoryIds) {
          const idx = st.vectorIdToIdx.get(mid);
          if (idx !== undefined && !dynamicDrawn.has(idx)) {
            dynamicDrawn.add(idx);
            drawDynamicVectorStar(ctx, idx, w, h, t, nowMs, { isProbe: true });
          }
        }
      }
      if (neighbors) {
        for (const idx of neighbors) {
          if (dynamicDrawn.has(idx)) continue;
          if (st.selected && st.selected.kind === "memory" && st.selected.index === idx) continue;
          if (st.hovered && st.hovered.kind === "memory" && st.hovered.index === idx) continue;
          dynamicDrawn.add(idx);
          drawDynamicVectorStar(ctx, idx, w, h, t, nowMs, { isNbr: true });
        }
      }
      if (st.hovered && st.hovered.kind === "memory" && !dynamicDrawn.has(st.hovered.index)) {
        dynamicDrawn.add(st.hovered.index);
        drawDynamicVectorStar(ctx, st.hovered.index, w, h, t, nowMs, { isHov: true });
      }
      if (st.selected && st.selected.kind === "memory") {
        dynamicDrawn.add(st.selected.index);
        drawDynamicVectorStar(ctx, st.selected.index, w, h, t, nowMs, { isSel: true });
      }

      // Calm breathing shimmer on up to 36 pinned stars when motion is active & no star is hovered/selected (0.2ms!)
      if (!t.isLight && st.motionEnabled && !reducedMotion && !st.hovered && !st.selected && !st.pointer.down && st.dimAlpha < 0.05 && st.pinnedIndices.length) {
        const pins = st.pinnedIndices;
        for (let i = 0; i < pins.length; i += 1) {
          const idx = pins[i];
          if (dynamicDrawn.has(idx)) continue;
          const r = sc[idx * 3 + 2];
          if (r < 0) continue;
          const sx = sc[idx * 3], sy = sc[idx * 3 + 1];
          const tw = 0.55 + 0.45 * Math.sin(st.pulsePhase * 2.2 + i * 1.1);
          const sp = getGlowSprite("gold", t.gold, false);
          if (sp) {
            const hr = r * (2.2 + tw * 1.4);
            ctx.globalAlpha = 0.28 + tw * 0.32;
            ctx.drawImage(sp, sx - hr, sy - hr, hr * 2, hr * 2);
            ctx.globalAlpha = 1;
          }
        }
      }

      // 4. Borderless Whisper-Quiet Typography (Globally Unique Ambient Labels + Focus & Neighbors)
      drawLabelsWithCollision(ctx, w, h, t, deduplicateAmbientLabels(collectVectorLabels(w, h, zoom, clusters, neighbors)));
    }

    function collectVectorLabels(w, h, zoom, clusters, neighbors) {
      const vs = st.vectorData;
      const cols = vs.columns;
      const sc = st.screenCoords;
      const items = [];

      // Cluster titles — Observatory Cartography anchored on outer shoulder/clear rim (decoupled from nebula glow!)
      if (zoom < 5.5) {
        const fade = clamp(1.12 - zoom * 0.17, 0.18, 0.96);
        const pal = st.tokens.clusterPalette || [];
        for (let i = 0; i < clusters.length; i += 1) {
          const cl = clusters[i];
          const isActiveCl =
            (st.filters.colorBy === "cluster" && (st.filters.legendIsolated === String(cl.id) || st.filters.legendHover === String(cl.id))) ||
            (st.hovered && st.hovered.kind === "cluster" && st.hovered.id === cl.id);
          const anchor = computeClusterShoulderAnchor(cl, w, h, worldToScreen);
          if (anchor.sx < 24 || anchor.sx > w - 24 || anchor.sy < 62 || anchor.sy > h - 62) continue;
          const clRgb = pal.length ? pal[Math.abs(cl.id) % pal.length] : st.tokens.accent;
          items.push({
            id: "cl:" + cl.id,
            clusterId: cl.id,
            text: truncateAtlasLabel(cl.label, 12),
            sx: anchor.sx,
            sy: anchor.sy,
            priority: (isActiveCl ? 195 : 78) + Math.min(20, cl.count / 12),
            kind: "cluster",
            clusterPromoted: Boolean(isActiveCl),
            clusterRgb: clRgb,
            alpha: isActiveCl ? 1.0 : fade * (1 - st.dimAlpha * 0.72),
          });
        }
      } else if (clusters.length) {
        // Deep zoom (>= 5.5x): keep focal cluster breadcrumb title visible at top-center
        const pal = st.tokens.clusterPalette || [];
        let focalCl = null;
        let bestD2 = Infinity;
        const selClId = st.selected && st.selected.kind === "memory" && cols.c ? cols.c[st.selected.index] : null;
        for (let i = 0; i < clusters.length; i += 1) {
          const cl = clusters[i];
          if (selClId !== null && cl.id === selClId) { focalCl = cl; break; }
          const dx = (cl.cx || 0) - st.cam.x;
          const dy = (cl.cy || 0) - st.cam.y;
          const d2 = dx * dx + dy * dy;
          if (d2 < bestD2) { bestD2 = d2; focalCl = cl; }
        }
        if (focalCl) {
          const clRgb = pal.length ? pal[Math.abs(focalCl.id) % pal.length] : st.tokens.accent;
          items.push({
            id: "cl-bc:" + focalCl.id,
            clusterId: focalCl.id,
            text: truncateAtlasLabel(focalCl.label, 14),
            sx: w * 0.5,
            sy: w < 768 ? 72 : 78,
            priority: 202,
            kind: "cluster",
            isBreadcrumb: true,
            clusterPromoted: true,
            clusterRgb: clRgb,
            alpha: 0.94,
          });
        }
      }

      const addMemLabel = (idx, prio, kind) => {
        const r = sc[idx * 3 + 2];
        if (r < 0) return;
        const sx = sc[idx * 3];
        const sy = sc[idx * 3 + 1];
        if (sx < 18 || sx > w - 18 || sy < 54 || sy > h - 54) return;
        const raw = (cols.lbl && cols.lbl[idx]) || cols.id[idx];
        items.push({
          id: "m:" + idx,
          text: truncateAtlasLabel(raw, 12),
          sx,
          sy: sy - Math.max(4, r) - 7,
          priority: prio,
          kind,
          alpha: 1,
        });
      };

      if (st.selected && st.selected.kind === "memory") addMemLabel(st.selected.index, 220, "focus");
      if (st.hovered && st.hovered.kind === "memory") addMemLabel(st.hovered.index, 210, "focus");
      if (st.probeResult && Array.isArray(st.probeResult.hits)) {
        for (let i = 0; i < st.probeResult.hits.length; i += 1) {
          const mid = st.probeResult.hits[i].memory_id;
          const isPHov = Boolean(st.probeHoverId && mid === st.probeHoverId);
          if (!isPHov && i >= 6) continue;
          const idx = st.vectorIdToIdx.get(mid);
          if (idx !== undefined) addMemLabel(idx, isPHov ? 228 : 185 - i * 3, "focus");
        }
      }
      if (neighbors) {
        let count = 0;
        for (const idx of neighbors) {
          if (st.selected && st.selected.kind === "memory" && st.selected.index === idx) continue;
          if (count >= 8) break;
          addMemLabel(idx, 185 - count, "neighbor");
          count += 1;
        }
      }

      // Continuous 2D Zoom LOD + Rational Foveal Weighting (mirrors 3D HUD so center micro stars emerge smoothly!)
      if (!st.selected && zoom > 1.5) {
        const n = vs.count;
        const microT2d = clamp((zoom - 1.8) / 1.8, 0, 1);
        const step = zoom >= 2.2 ? 1 : (n > 2500 ? Math.ceil(n / 1500) : 1);
        const topK = 128;
        const off2d = drawerScreenOffset();
        const visW2d = Math.max(180, w + off2d.ox * 2);
        const visCx = visW2d * 0.5, visCy = h * 0.5;
        const invRx = 1 / Math.max(80, 0.40 * visW2d), invRy = 1 / Math.max(80, 0.40 * h);
        const amb = [];
        let minAmbPri = -1e9;
        for (let i = 0; i < n; i += step) {
          if (sc[i * 3 + 2] < 0) continue;
          const sx = sc[i * 3], sy = sc[i * 3 + 1];
          if (sx < 18 || sx > visW2d - 18 || sy < 54 || sy > h - 54) continue;
          const dur = cols.d[i] || 2;
          const imp = cols.w[i] || 0;
          if (zoom < 1.85 && dur < 4 && imp < 78) continue;
          const du = (sx - visCx) * invRx, dv = (sy - visCy) * invRy;
          const wFovea = 1 / (1 + du * du + dv * dv);
          const rawPri = 28 + imp * 0.4 + (dur === 4 ? 58 : 0);
          const pri = rawPri * (1 - 0.55 * microT2d) + wFovea * (118 * microT2d) + (st.prevLabelIds.has("m:" + i) ? 14 : 0);
          if (amb.length >= topK && pri < minAmbPri) continue;
          amb.push({ idx: i, pri });
          if (amb.length >= topK * 2) {
            amb.sort((a, b) => b.pri - a.pri);
            amb.length = topK;
            minAmbPri = amb[topK - 1].pri;
          }
        }
        if (amb.length > 1) amb.sort((a, b) => b.pri - a.pri);
        const lim = Math.min(amb.length, topK);
        for (let k = 0; k < lim; k += 1) {
          const it = amb[k];
          addMemLabel(it.idx, it.pri, "normal");
        }
      }
      return items;
    }

    function drawGraphHubNode2D(ctx, entry, alpha, t, nowMs, isSel, isHov, highlighted) {
      const { sx, sy, r, node } = entry;
      const TWO_PI = Math.PI * 2;
      const rgb = graphNodeColor(node);

      if (!t.isLight && st.perfTier !== "eco" && (highlighted || node.node_type === "bot" || (node.person_weight || 0) >= 35 || (node.degree || 0) >= 8)) {
        const pulse = reducedMotion ? 1 : 1 + 0.08 * Math.sin(nowMs * 0.0045);
        const haloR = r * (isSel || isHov ? 4.2 : 2.9) * pulse;
        const glowRgb = isSel ? t.gold : rgb;
        const sp = getGlowSprite(isSel ? "gold" : String((glowRgb[0] << 16) | (glowRgb[1] << 8) | glowRgb[2]), glowRgb, false);
        if (sp) {
          ctx.save();
          ctx.globalAlpha = (isSel || isHov ? 0.72 : 0.42) * alpha;
          ctx.drawImage(sp, sx - haloR, sy - haloR, haloR * 2, haloR * 2);
          ctx.restore();
        }
      } else if (t.isLight && (isSel || isHov)) {
        ctx.beginPath();
        ctx.arc(sx, sy, r * 2.4, 0, TWO_PI);
        ctx.fillStyle = rgba(t.accent, 0.16);
        ctx.fill();
      }

      if (node.node_type === "cue") {
        ctx.save();
        ctx.setLineDash([2, 2]);
        ctx.beginPath();
        ctx.arc(sx, sy, r, 0, TWO_PI);
        ctx.strokeStyle = rgba(t.text3, alpha * 0.80);
        ctx.lineWidth = 0.95;
        ctx.stroke();
        ctx.restore();
      } else if (t.isLight) {
        const isTopic = node.node_type === "topic";
        const fillAlpha = isTopic
          ? alpha * (highlighted ? 0.90 : 0.62)
          : node.node_type === "person" || node.node_type === "bot"
            ? alpha * 0.94
            : alpha * 0.84;

        ctx.beginPath();
        ctx.arc(sx, sy, r, 0, TWO_PI);
        ctx.fillStyle = rgba(rgb, fillAlpha);
        ctx.fill();

        if (node.node_type === "bot") {
          ctx.beginPath();
          ctx.arc(sx, sy, r * 0.62, 0, TWO_PI);
          ctx.strokeStyle = rgba([255, 255, 255], 0.94 * alpha);
          ctx.lineWidth = 1.25;
          ctx.stroke();
          ctx.beginPath();
          ctx.arc(sx, sy, r + 2.4, 0, TWO_PI);
          ctx.strokeStyle = rgba([214, 150, 42], 0.78 * alpha);
          ctx.lineWidth = 1.05;
          ctx.stroke();
          ctx.beginPath();
          ctx.arc(sx, sy, r + 5.2, 0, TWO_PI);
          ctx.strokeStyle = rgba(rgb, 0.36 * alpha);
          ctx.lineWidth = 0.85;
          ctx.stroke();
        } else if (node.node_type === "person") {
          ctx.beginPath();
          ctx.arc(sx, sy, Math.max(1.4, r * 0.66), 0, TWO_PI);
          ctx.strokeStyle = rgba([255, 255, 255], 0.92 * alpha);
          ctx.lineWidth = 1.1;
          ctx.stroke();
          ctx.beginPath();
          ctx.arc(sx, sy, r + 2.1, 0, TWO_PI);
          ctx.strokeStyle = rgba(rgb, ((node.person_weight || 0) >= 35 || highlighted ? 0.50 : 0.30) * alpha);
          ctx.lineWidth = 0.9;
          ctx.stroke();
        } else if (isTopic) {
          ctx.beginPath();
          ctx.arc(sx, sy, r + 0.9, 0, TWO_PI);
          ctx.strokeStyle = rgba(rgb, (highlighted ? 0.56 : 0.28) * alpha);
          ctx.lineWidth = 0.65;
          ctx.stroke();
        } else if (node.node_type === "group" || node.node_type === "window") {
          ctx.beginPath();
          ctx.arc(sx, sy, r * 0.42, 0, TWO_PI);
          ctx.fillStyle = rgba([255, 255, 255], 0.84 * alpha);
          ctx.fill();
          ctx.beginPath();
          ctx.arc(sx, sy, r + 1.8, 0, TWO_PI);
          ctx.strokeStyle = rgba(rgb, 0.44 * alpha);
          ctx.lineWidth = 0.8;
          ctx.stroke();
        }
      } else {
        ctx.beginPath();
        ctx.arc(sx, sy, r, 0, TWO_PI);
        ctx.fillStyle = rgba(rgb, alpha * 0.84);
        ctx.fill();

        ctx.beginPath();
        ctx.arc(sx, sy, r * 0.44, 0, TWO_PI);
        ctx.fillStyle = rgba([255, 252, 245], alpha * (highlighted ? 0.96 : 0.72));
        ctx.fill();

        if (node.node_type === "bot") {
          ctx.beginPath();
          ctx.arc(sx, sy, r + 2.6, 0, TWO_PI);
          ctx.strokeStyle = rgba(t.accent, 0.76 * alpha);
          ctx.lineWidth = 1.05;
          ctx.stroke();
        } else if (node.node_type === "person" && ((node.person_weight || 0) >= 35 || highlighted)) {
          ctx.beginPath();
          ctx.arc(sx, sy, r + 2.0, 0, TWO_PI);
          ctx.strokeStyle = rgba(rgb, 0.56 * alpha);
          ctx.lineWidth = 0.9;
          ctx.stroke();
        } else if (node.node_type === "group" || node.node_type === "window") {
          ctx.beginPath();
          ctx.arc(sx, sy, r + 1.9, 0, TWO_PI);
          ctx.strokeStyle = rgba(t.group, 0.50 * alpha);
          ctx.lineWidth = 0.85;
          ctx.stroke();
        }
      }

      if (isSel) {
        const pulse = reducedMotion ? 1 : 1 + 0.09 * Math.sin(nowMs * 0.0045);
        ctx.beginPath();
        ctx.arc(sx, sy, r + 4.2, 0, TWO_PI);
        ctx.strokeStyle = rgba(t.isLight ? t.accent : t.gold, 0.94);
        ctx.lineWidth = 1.35;
        ctx.stroke();
        ctx.beginPath();
        ctx.arc(sx, sy, (r + 8.5) * pulse, 0, TWO_PI);
        ctx.strokeStyle = rgba(t.isLight ? t.accent : [255, 246, 214], 0.42);
        ctx.lineWidth = 0.95;
        ctx.stroke();
      }

      if (node._pinned) {
        ctx.beginPath();
        ctx.arc(sx + r * 0.78, sy - r * 0.78, 2.2, 0, TWO_PI);
        ctx.fillStyle = rgba(t.gold, 0.95);
        ctx.fill();
      }
    }

    function bakeGraphBase2D(bctx, w, h, dpr, t) {
      const g = st.graphData;
      const nodes = (g && g.nodes) || [];
      const edges = (g && g.edges) || [];
      const visIds = st.visibleNodeIds;
      const zoom = st.cam.zoom;
      const TWO_PI = Math.PI * 2;

      st.graphBaseBakeCount += 1;
      bctx.save();
      bctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      drawCelestialBackdrop(bctx, w, h, t);
      st.grid.clear();

      // 1. Hubble-Grade Anisotropic Community Nebula Washes & IAU Territory Contours (baked once per camera/filter change!)
      if ((st.showNebula || st.showHulls) && Array.isArray(g.communities) && g.communities.length > 0 && visIds.size > 0) {
        const commVis = new Map();
        let hasNodeComm = false;
        const activeGraphNodeId = (st.hovered && st.hovered.kind === "node" && st.hovered.id)
          || (st.selected && st.selected.kind === "node" && st.selected.id)
          || "";
        let focusedGraphComm = null;
        for (let i = 0; i < nodes.length; i += 1) {
          const nd = nodes[i];
          if (nd.community !== undefined) hasNodeComm = true;
          if (!visIds.has(nd.id) || nd.community === undefined) continue;
          if (activeGraphNodeId && nd.id === activeGraphNodeId) focusedGraphComm = nd.community;
          let entry = commVis.get(nd.community);
          if (!entry) {
            entry = { cnt: 0, sx: 0, sy: 0, pts: [] };
            commVis.set(nd.community, entry);
          }
          entry.cnt += 1;
          entry.sx += nd.x || 0;
          entry.sy += nd.y || 0;
          entry.pts.push([nd.x || 0, nd.y || 0]);
        }
        const isEco = st.perfTier === "eco";
        const graphHullEntries = [];
        for (let i = 0; i < g.communities.length; i += 1) {
          const cm = g.communities[i];
          const live = commVis.get(cm.id);
          const cnt = hasNodeComm ? (live ? live.cnt : 0) : (cm.count || 0);
          if (cnt < 2) continue;
          const wx = live ? live.sx / live.cnt : (cm.cx || 0);
          const wy = live ? live.sy / live.cnt : (cm.cy || 0);
          if (st.showNebula) {
            const [cx, cy] = worldToScreen(wx, wy, w, h);
            const rad = clamp(Math.sqrt(cnt) * 21 * Math.sqrt(zoom), 54, 220);
            if (!(cx + rad * 1.65 < -80 || cx - rad * 1.65 > w + 80 || cy + rad * 1.65 < -80 || cy - rad * 1.65 > h + 80)) {
              const rgb = t.clusterPalette[Math.abs(cm.id) % t.clusterPalette.length];
              let cov = null;
              if (live && live.pts.length >= 3) {
                const sPts = live.pts.map((p) => {
                  const sp = worldToScreen(p[0], p[1], w, h);
                  return [sp[0], sp[1]];
                });
                cov = computeClusterCovariance2D(sPts, cx, cy, rad, cm.id);
              }
              drawNebulaWash2D(bctx, cx, cy, rad, rgb, 0.94, cm.id, t.isLight, isEco, cov);
            }
          }
          if (st.showHulls) {
            const hasServerHull = Array.isArray(cm.hull) && cm.hull.length >= 3;
            const livePts = live && live.pts.length >= 3 ? live.pts : null;
            if (hasServerHull || livePts) {
              graphHullEntries.push({
                id: cm.id,
                cx: wx,
                cy: wy,
                radius: cm.radius || clamp(0.12 + Math.sqrt(cnt) * 0.032, 0.14, 0.36),
                hull: hasServerHull ? cm.hull : undefined,
                points: livePts || undefined,
                alphaScale: 1,
              });
            }
          }
        }
        if (st.showHulls && graphHullEntries.length > 0) {
          drawTerritoryHulls2D(bctx, graphHullEntries, (wx, wy) => worldToScreen(wx, wy, w, h), {
            isLight: t.isLight,
            palette: t.clusterPalette,
            width: w,
            height: h,
            fade: 1,
            focusedClusterId: focusedGraphComm,
          });
        }
      }

      // 2. Project nodes + populate O(1) SpatialGrid
      const posMap = new Map();
      const zoomR = clamp(0.74 + Math.log2(1 + zoom) * 0.13, 0.74, 1.38);
      let gCx = 0, gCy = 0, gCnt = 0;
      for (let i = 0; i < nodes.length; i += 1) {
        const node = nodes[i];
        if (!visIds.has(node.id)) continue;
        const [sx, sy] = worldToScreen(node.x || 0, node.y || 0, w, h);
        const deg = Number(node.degree || 0);
        const pw = Number(node.person_weight || 0);
        const logDeg = Math.log2(1 + Math.max(0, deg));
        let r;
        if (node.node_type === "memory") {
          r = t.isLight
            ? clamp((1.00 + Math.min(0.42, logDeg * 0.12)) * zoomR, 1.0, 1.5)
            : clamp((1.10 + Math.min(0.45, logDeg * 0.14)) * zoomR, 1.1, 1.7);
        } else if (node.node_type === "cue") {
          r = clamp(1.6 * zoomR, 1.4, 2.3);
        } else {
          let baseR = 2.6 + logDeg * 0.42;
          if (node.node_type === "bot") baseR = t.isLight ? 6.2 : 5.6;
          else if (node.node_type === "person") {
            baseR = t.isLight
              ? 3.8 + (pw / 100) * 2.4 + Math.min(1.2, logDeg * 0.24)
              : 3.2 + (pw / 100) * 2.2 + Math.min(1.2, logDeg * 0.25);
          } else if (node.node_type === "topic") {
            baseR = t.isLight
              ? 2.0 + Math.min(1.25, logDeg * 0.28)
              : 2.6 + Math.min(2.1, logDeg * 0.46);
          } else if (node.node_type === "group" || node.node_type === "window") {
            baseR = 3.2 + Math.min(1.4, logDeg * 0.30);
          } else if (node.node_type === "fact") {
            baseR = 2.2 + Math.min(1.0, logDeg * 0.28);
          }
          r = clamp(baseR * zoomR, t.isLight ? 1.9 : 2.2, t.isLight ? 7.2 : 6.4);
        }
        posMap.set(node.id, { sx, sy, r, node });
        gCx += sx; gCy += sy; gCnt += 1;
        if (sx >= -30 && sx <= w + 30 && sy >= -30 && sy <= h + 30) {
          st.grid.insert(node.id, sx, sy, Math.max(4.5, r));
        }
      }
      if (gCnt > 0) { gCx /= gCnt; gCy /= gCnt; }
      else { gCx = w * 0.5; gCy = h * 0.5; }
      st.graphPosMap = posMap;
      st.graphCentroid = { x: gCx, y: gCy };

      // 3. De-Hairballed Ambient Constellation Edges (sorted BEFORE truncation + per-super-hub Top 12-16 cap + 1/sqrt(minDeg) attenuation!)
      const isDenseGraph = posMap.size > 500;
      const isEco = st.perfTier === "eco";
      const isCrisp = st.edgeStyle === "crisp";
      const edgeZoomFade = clamp(1.12 - Math.log2(1 + zoom) * 0.08, 0.62, 1.0);
      // Semantic zoom LOD for memory dust: at 1x panorama soften memory dust into airy mist so people & topics shine!
      const dustSemLod = clamp((zoom - 0.72) / 1.15, 0.36, 1.0);

      if (st.edgeStyle !== "focus") {
        const { rankedHubArcs, dustArcs, cueArcs } = selectGraphAmbientEdges(edges, posMap, {
          tokens: t,
          edgeStyle: st.edgeStyle,
          perfTier: st.perfTier,
          isDense: isDenseGraph,
        });

        // 3A. Batched memory-dust filaments (softened at 1x zoom via semantic LOD)
        if (dustArcs.length > 0) {
          const dVis = computeEdgeVisualStyle("secondary", 0.36, t.isLight, st.edgeStyle, st.edgeBrightness);
          bctx.save();
          bctx.lineCap = "round";
          bctx.lineWidth = dVis.coreWidth;
          bctx.strokeStyle = rgba(resolveGraphNodeColor("memory", t), clamp(dVis.coreAlpha * edgeZoomFade * dustSemLod * 0.85, 0.025, 0.38));
          bctx.beginPath();
          for (let k = 0; k < dustArcs.length; k += 1) {
            const { edge, a, b, idx } = dustArcs[k];
            const ctrl = computeBundledArcControl(a.sx, a.sy, b.sx, b.sy, { gx: gCx, gy: gCy, bendRatio: 0.15, minBow: 6, maxBow: 34, sign: idx % 2 === 0 ? 1 : -1 });
            bctx.moveTo(a.sx, a.sy);
            bctx.quadraticCurveTo(ctrl.cx, ctrl.cy, b.sx, b.sy);
            edge._mx = ctrl.midX;
            edge._my = ctrl.midY;
          }
          bctx.stroke();
          bctx.restore();
        }

        // 3B. Dashed retrieval cue arcs
        if (cueArcs.length > 0) {
          const cVis = computeEdgeVisualStyle("secondary", 0.30, t.isLight, st.edgeStyle, st.edgeBrightness);
          bctx.save();
          bctx.setLineDash([3, 4]);
          bctx.lineWidth = cVis.coreWidth;
          bctx.strokeStyle = rgba(t.text3, clamp(cVis.coreAlpha * 0.85 * dustSemLod, 0.025, 0.34));
          bctx.beginPath();
          for (let k = 0; k < cueArcs.length; k += 1) {
            const { edge, a, b, idx } = cueArcs[k];
            const ctrl = computeBundledArcControl(a.sx, a.sy, b.sx, b.sy, { gx: gCx, gy: gCy, bendRatio: 0.14, minBow: 5, maxBow: 28, sign: idx % 2 === 0 ? 1 : -1 });
            bctx.moveTo(a.sx, a.sy);
            bctx.quadraticCurveTo(ctrl.cx, ctrl.cy, b.sx, b.sy);
            edge._mx = ctrl.midX;
            edge._my = ctrl.midY;
          }
          bctx.stroke();
          bctx.restore();
        }

        // 3C. Structural Backbone Hub Arcs (inverse-degree attenuated, zero white hairball!)
        if (rankedHubArcs.length > 0) {
          const gradCap = isEco ? 24 : (isCrisp ? 80 : 52);
          const batchBuckets = { relation: [], group: [], topic: [] };
          for (let k = gradCap; k < rankedHubArcs.length; k += 1) {
            const it = rankedHubArcs[k];
            const cat = it.info.category === "relation" ? "relation" : it.info.category === "group" ? "group" : "topic";
            batchBuckets[cat].push(it);
          }
          const catRgb = {
            relation: resolveGraphNodeColor("person", t, 80),
            group: resolveGraphNodeColor("group", t),
            topic: resolveGraphNodeColor("topic", t),
          };
          const ribVis = computeEdgeVisualStyle("rib", 0.56, t.isLight, st.edgeStyle, st.edgeBrightness);
          bctx.save();
          bctx.lineCap = "round";
          for (const cat of ["topic", "group", "relation"]) {
            const arr = batchBuckets[cat];
            if (!arr.length) continue;
            const cRgb = t.isLight ? mixRgb(catRgb[cat], [24, 38, 66], 0.15) : mixRgb(catRgb[cat], [246, 250, 255], 0.22);
            // Bucket mean inverse-degree attenuation so high-degree hubs stay refined & never wash out
            let attenSum = 0;
            for (let k = 0; k < arr.length; k += 1) attenSum += arr[k].degAtten;
            const avgAtten = clamp((attenSum / arr.length) * 1.45, 0.26, 0.92);
            bctx.lineWidth = ribVis.coreWidth;
            bctx.strokeStyle = rgba(cRgb, clamp(ribVis.coreAlpha * edgeZoomFade * avgAtten, 0.04, 0.58));
            bctx.beginPath();
            for (let k = 0; k < arr.length; k += 1) {
              const { edge, a, b, idx } = arr[k];
              const ctrl = computeBundledArcControl(a.sx, a.sy, b.sx, b.sy, { gx: gCx, gy: gCy, bendRatio: 0.16, minBow: 8, maxBow: 44, sign: idx % 2 === 0 ? 1 : -1 });
              bctx.moveTo(a.sx, a.sy);
              bctx.quadraticCurveTo(ctrl.cx, ctrl.cy, b.sx, b.sy);
              edge._mx = ctrl.midX;
              edge._my = ctrl.midY;
            }
            bctx.stroke();
          }

          const topLim = Math.min(gradCap, rankedHubArcs.length);
          for (let k = topLim - 1; k >= 0; k -= 1) {
            const { edge, a, b, idx, info, degAtten } = rankedHubArcs[k];
            const ctrl = computeBundledArcControl(a.sx, a.sy, b.sx, b.sy, {
              gx: gCx, gy: gCy, bendRatio: 0.18, minBow: 10, maxBow: 56, sign: idx % 2 === 0 ? 1 : -1,
            });
            const srcCol = t.isLight ? mixRgb(info.srcRgb, [24, 38, 66], 0.14) : mixRgb(info.srcRgb, [248, 251, 255], 0.24);
            const tgtCol = t.isLight ? mixRgb(info.tgtRgb, [24, 38, 66], 0.14) : mixRgb(info.tgtRgb, [248, 251, 255], 0.24);
            const rawVis = computeEdgeVisualStyle("bridge", info.weight, t.isLight, st.edgeStyle, st.edgeBrightness);
            const atten = clamp(degAtten * 1.48, 0.30, 1.0);
            const vis = {
              coreAlpha: clamp(rawVis.coreAlpha * edgeZoomFade * atten, 0.04, 0.82),
              glowAlpha: clamp(rawVis.glowAlpha * edgeZoomFade * atten, 0.01, 0.24),
              coreWidth: rawVis.coreWidth,
              glowWidth: rawVis.glowWidth,
            };
            drawLuminousArc2D(bctx, a.sx, a.sy, ctrl.cx, ctrl.cy, b.sx, b.sy, srcCol, tgtCol, vis, t.isLight, isEco, info.dashed);
            edge._mx = ctrl.midX;
            edge._my = ctrl.midY;
          }
          bctx.restore();
        }
      }

      // 4. Batched Memory Stardust Pinpoints (Semantic Zoom LOD: soft mist at 1x, crisp detail zoomed in!)
      const memDustPts = [];
      const hubEntries = [];
      for (const entry of posMap.values()) {
        const { sx, sy, r, node } = entry;
        if (sx < -28 || sx > w + 28 || sy < -28 || sy > h + 28) continue;
        if (node.node_type === "memory") {
          memDustPts.push(sx, sy, r);
        } else {
          hubEntries.push(entry);
        }
      }
      if (memDustPts.length > 0) {
        const baseDustA = isDenseGraph ? (t.isLight ? 0.28 : 0.32) : (t.isLight ? 0.36 : 0.36);
        const dustAlpha = baseDustA * dustSemLod;
        if (dustAlpha > 0.015) {
          bctx.save();
          bctx.fillStyle = rgba(resolveGraphNodeColor("memory", t), dustAlpha);
          bctx.beginPath();
          for (let k = 0; k < memDustPts.length; k += 3) {
            const sx = memDustPts[k], sy = memDustPts[k + 1], r = memDustPts[k + 2];
            bctx.moveTo(sx + r, sy);
            bctx.arc(sx, sy, r, 0, TWO_PI);
          }
          bctx.fill();
          bctx.restore();
        }
      }

      // 5. Bake Ambient Structural Hub Nodes
      for (let i = 0; i < hubEntries.length; i += 1) {
        drawGraphHubNode2D(bctx, hubEntries[i], 1.0, t, 0, false, false, false);
      }
      bctx.restore();
    }

    function drawGraph2D(ctx, w, h, dpr, t, nowMs) {
      const g = st.graphData;
      if (!g || !Array.isArray(g.nodes) || !g.nodes.length) {
        drawCelestialBackdrop(ctx, w, h, t);
        return;
      }
      const edges = g.edges || [];
      const neighbors = activeNeighborSet();
      const zoom = st.cam.zoom;

      // 1. Pre-Baked Offscreen Static Graph Base Blit (< 0.3ms on hover/selection frames!)
      const bctx = ensureBaseCanvas(w, h, dpr);
      const graphBaseKey =
        "g|" + w + "|" + h + "|" + dpr + "|" + st.stageTheme + "|" + t.palette + "|" +
        st.cam.x.toFixed(5) + "|" + st.cam.y.toFixed(5) + "|" + st.cam.zoom.toFixed(5) + "|" +
        st.baseRev + "|" + st.edgeStyle + "|" + st.edgeBrightness.toFixed(2) + "|" +
        (st.showNebula ? 1 : 0) + "|" + (st.showHulls ? 1 : 0) + "|" + st.perfTier + "|" + st.graphTier;
      if (bctx) {
        if (st.baseKey !== graphBaseKey) {
          bakeGraphBase2D(bctx, w, h, dpr, t);
          st.baseKey = graphBaseKey;
        }
        ctx.drawImage(st.baseCanvas, 0, 0, w, h);
      } else {
        bakeGraphBase2D(ctx, w, h, dpr, t);
      }

      const posMap = st.graphPosMap;
      const gCx = st.graphCentroid.x;
      const gCy = st.graphCentroid.y;
      const isEco = st.perfTier === "eco";

      // Soft focus dimming veil over cached static graph base
      if (st.dimAlpha > 0.01) {
        ctx.fillStyle = rgba(t.isLight ? t.surface : t.bg, st.dimAlpha * (t.isLight ? 0.80 : 0.82));
        ctx.fillRect(0, 0, w, h);
      }

      // Dynamic focused-community elevation (0 baseCanvas rebakes on hover!)
      if (st.showHulls && Array.isArray(g.communities) && g.communities.length > 0) {
        const focCommId =
          st.hovered && st.hovered.kind === "node" && st.hovered.data && st.hovered.data.community !== undefined
            ? st.hovered.data.community
            : st.selected && st.selected.kind === "node" && st.selected.data && st.selected.data.community !== undefined
              ? st.selected.data.community
              : null;
        if (focCommId !== null) {
          const fCm = g.communities.find((c) => c && c.id === focCommId);
          if (fCm) {
            const pts = [];
            for (let i = 0; i < (g.nodes || []).length; i += 1) {
              const nd = g.nodes[i];
              if (nd.community === focCommId && st.visibleNodeIds.has(nd.id)) pts.push([nd.x || 0, nd.y || 0]);
            }
            const hasH = Array.isArray(fCm.hull) && fCm.hull.length >= 3;
            if (hasH || pts.length >= 3) {
              drawTerritoryHulls2D(ctx, [{ id: fCm.id, cx: fCm.cx || 0, cy: fCm.cy || 0, radius: fCm.radius || 0.2, hull: hasH ? fCm.hull : undefined, points: pts.length >= 3 ? pts : undefined, focused: true }], (wx, wy) => worldToScreen(wx, wy, w, h), {
                isLight: t.isLight,
                palette: t.clusterPalette,
                width: w,
                height: h,
                fade: 1,
                focusedClusterId: fCm.id,
              });
            }
          }
        }
      }

      // 2. Dynamic Focus Ego Constellation Unfurl (hovering/clicking ANY hub unfurls its full connections!)
      const activeEdgePills = [];
      const focusEdges = [];
      const activeHubId =
        (st.selected && st.selected.kind === "node" && st.selected.id) ||
        (st.hovered && st.hovered.kind === "node" && st.hovered.id) ||
        "";
      const hasEdgeFocus = Boolean(
        (st.hovered && st.hovered.kind === "edge") ||
        (st.selected && st.selected.kind === "edge")
      );
      if (activeHubId || hasEdgeFocus || (neighbors && neighbors.size)) {
        for (let i = 0; i < edges.length; i += 1) {
          const edge = edges[i];
          const isEdgeFocused =
            (st.hovered && st.hovered.kind === "edge" && st.hovered.id === edge.id) ||
            (st.selected && st.selected.kind === "edge" && st.selected.id === edge.id);
          const isAdj = Boolean(
            isEdgeFocused ||
            (activeHubId && (edge.source === activeHubId || edge.target === activeHubId)) ||
            (neighbors && neighbors.has(edge.source) && neighbors.has(edge.target))
          );
          if (!isAdj) continue;
          const a = posMap.get(edge.source);
          const b = posMap.get(edge.target);
          if (a && b) focusEdges.push({ edge, a, b, idx: i, isEdgeFocused });
        }
      }

      const topFocusNeighbors = new Set();
      if (focusEdges.length > 0) {
        focusEdges.sort((u, v) => {
          if (u.isEdgeFocused !== v.isEdgeFocused) return u.isEdgeFocused ? -1 : 1;
          const uOther = u.edge.source === activeHubId ? u.b.node : u.a.node;
          const vOther = v.edge.source === activeHubId ? v.b.node : v.a.node;
          const uScore = (u.edge.is_backbone ? 12 : 0) + (u.edge.weight || 1) * 4 + (uOther.person_weight || 0) * 0.15 + (uOther.degree || 0) * 0.4;
          const vScore = (v.edge.is_backbone ? 12 : 0) + (v.edge.weight || 1) * 4 + (vOther.person_weight || 0) * 0.15 + (vOther.degree || 0) * 0.4;
          return vScore - uScore;
        });
        const allowHubEdgePills = focusEdges.length <= 4;
        const seenPillLabels = new Set();
        ctx.save();
        ctx.lineCap = "round";
        for (let i = 0; i < focusEdges.length; i += 1) {
          const { edge, a, b, idx, isEdgeFocused } = focusEdges[i];
          const isPrimaryRay = isEdgeFocused || i < 20;
          if (isPrimaryRay) {
            topFocusNeighbors.add(edge.source);
            topFocusNeighbors.add(edge.target);
          }
          const ctrl = computeBundledArcControl(a.sx, a.sy, b.sx, b.sy, {
            gx: gCx, gy: gCy, bendRatio: 0.17, minBow: 10, maxBow: 52, sign: idx % 2 === 0 ? 1 : -1,
          });
          if (isPrimaryRay) {
            const info = classifyGraphEdgeStyle(edge, a.node, b.node, t);
            const cHead = isEdgeFocused
              ? (t.isLight ? t.accent : t.gold)
              : (t.isLight ? mixRgb(info.srcRgb, [20, 34, 60], 0.12) : mixRgb(info.srcRgb, [255, 248, 224], 0.34));
            const cTail = isEdgeFocused
              ? (t.isLight ? info.tgtRgb : t.accent)
              : (t.isLight ? mixRgb(info.tgtRgb, [20, 34, 60], 0.12) : mixRgb(info.tgtRgb, [242, 248, 255], 0.28));
            const fWeight = isEdgeFocused ? 1.0 : clamp(1 - i * 0.045, 0.25, 0.95);
            const vis = computeEdgeVisualStyle("focus", fWeight, t.isLight, st.edgeStyle, st.edgeBrightness);
            drawLuminousArc2D(ctx, a.sx, a.sy, ctrl.cx, ctrl.cy, b.sx, b.sy, cHead, cTail, vis, t.isLight, isEco && i >= 6, info.dashed);
          } else {
            ctx.strokeStyle = rgba(t.isLight ? t.text2 : t.accent, t.isLight ? 0.16 : 0.15);
            ctx.lineWidth = 0.8;
            ctx.beginPath();
            ctx.moveTo(a.sx, a.sy);
            ctx.quadraticCurveTo(ctrl.cx, ctrl.cy, b.sx, b.sy);
            ctx.stroke();
          }
          edge._mx = ctrl.midX;
          edge._my = ctrl.midY;
          if (isEdgeFocused || (allowHubEdgePills && activeEdgePills.length < 4)) {
            const lblKey = edge.relation_label || edge.relation_type || "关联";
            if (isEdgeFocused || !seenPillLabels.has(lblKey)) {
              seenPillLabels.add(lblKey);
              activeEdgePills.push({ edge, x: ctrl.midX, y: ctrl.midY, focused: isEdgeFocused });
            }
          }
        }
        ctx.restore();
      }

      // 3. Re-draw ONLY highlighted / focused / legend-hovered nodes brightly over dim veil
      const legendHover = st.filters.legendHover;
      if (st.dimAlpha > 0.01 || activeHubId || legendHover) {
        for (const entry of posMap.values()) {
          const { sx, sy, node } = entry;
          if (sx < -28 || sx > w + 28 || sy < -28 || sy > h + 28) continue;
          const isSel = Boolean(st.selected && st.selected.kind === "node" && st.selected.id === node.id);
          const isHov = Boolean(st.hovered && st.hovered.kind === "node" && st.hovered.id === node.id);
          const isNbr = Boolean(topFocusNeighbors.size ? topFocusNeighbors.has(node.id) : (neighbors && neighbors.has(node.id)));
          const isLegendMatch = Boolean(legendHover && node.node_type === legendHover);
          if (!(isSel || isHov || isNbr || isLegendMatch)) continue;
          drawGraphHubNode2D(ctx, entry, 1.0, t, nowMs, isSel, isHov, true);
          if (isHov && !isSel) {
            const hr = (entry.r || 6) + 5.5;
            ctx.save();
            ctx.beginPath();
            ctx.arc(sx, sy, hr, 0, Math.PI * 2);
            ctx.strokeStyle = rgba(t.isLight ? t.accent : t.gold, 0.68);
            ctx.lineWidth = 1.1;
            ctx.stroke();
            ctx.restore();
          }
        }
      }

      // 4. Sleek Translucent Relation Pills along focused edges
      if (activeEdgePills.length > 0) {
        ctx.save();
        ctx.font = "500 10.5px system-ui, -apple-system, sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        for (let i = 0; i < activeEdgePills.length; i += 1) {
          const item = activeEdgePills[i];
          const label = truncateAtlasLabel(item.edge.relation_label || item.edge.relation_type || "关联", 10);
          const pw = Math.min(120, ctx.measureText(label).width + 12);
          const ph = 18;
          drawPillRect(ctx, item.x - pw * 0.5, item.y - ph * 0.5, pw, ph, ph * 0.5);
          ctx.fillStyle = t.isLight ? "rgba(255,255,255,0.94)" : "rgba(8,12,24,0.80)";
          ctx.fill();
          ctx.strokeStyle = rgba(item.focused ? t.gold : t.accent, t.isLight ? 0.30 : 0.36);
          ctx.lineWidth = 0.8;
          ctx.stroke();
          ctx.fillStyle = rgba(item.focused ? (t.isLight ? t.accent : t.gold) : (t.isLight ? t.text : [236, 242, 254]), 0.96);
          ctx.fillText(label, item.x, item.y + 0.5, pw - 8);
        }
        ctx.restore();
      }

      // 5. Museum-Grade Deduplicated & Zoom-Progressive Node Labels
      const rawLabelItems = [];
      for (const entry of posMap.values()) {
        const { sx, sy, r, node } = entry;
        if (sx < 18 || sx > w - 18 || sy < 58 || sy > h - 58) continue;
        const isSel = st.selected && st.selected.kind === "node" && st.selected.id === node.id;
        const isHov = st.hovered && st.hovered.kind === "node" && st.hovered.id === node.id;
        const isNbr = Boolean(topFocusNeighbors.size ? topFocusNeighbors.has(node.id) : (neighbors && neighbors.has(node.id)));
        if (activeHubId && !isSel && !isHov && !isNbr) continue;
        if (node.node_type === "memory" && !isSel && !isHov && !isNbr && zoom <= 2.5) continue;
        if (node.node_type === "cue" && !isSel && !isHov && !isNbr && zoom <= 1.8) continue;
        const meta = NODE_TYPE_META[node.node_type] || NODE_TYPE_META.topic;
        const prio =
          (isSel ? 230 : isHov ? 215 : isNbr ? 168 : meta.priority) +
          (node.person_weight || 0) * 0.35 +
          Math.min(30, (node.degree || 0) * 1.4);
        rawLabelItems.push({
          id: "g:" + node.id,
          text: truncateAtlasLabel(node.label || node.id, 12),
          sx,
          sy: sy - r - 6,
          anchorX: sx,
          anchorY: sy,
          priority: prio,
          kind: isSel || isHov ? "focus" : isNbr ? "neighbor" : "normal",
          isGraphLabel: true,
          alpha: isSel || isHov || isNbr ? 1.0 : 1.0 - st.dimAlpha * 0.80,
        });
      }
      const labelItems = deduplicateAmbientLabels(rawLabelItems);
      drawLabelsWithCollision(ctx, w, h, t, labelItems);
    }

    function measureText2DCached(ctx, fontStr, text) {
      const s = String(text || "");
      if (!s) return 0;
      const cache = st.measure2dLru;
      const key = fontStr + "|" + s;
      const hit = cache.get(key);
      if (hit !== undefined) {
        cache.delete(key);
        cache.set(key, hit);
        return hit;
      }
      if (ctx.font !== fontStr) ctx.font = fontStr;
      const w = Number(ctx.measureText(s).width) || 0;
      if (cache.size >= 2048) {
        const oldest = cache.keys().next().value;
        if (oldest !== undefined) cache.delete(oldest);
      }
      cache.set(key, w);
      return w;
    }

    function drawLabelsWithCollision(ctx, w, h, t, candidates) {
      st.lastPlacedLabelBoxes = [];
      if (!candidates || !candidates.length) return;
      for (let i = 0; i < candidates.length; i += 1) {
        if (st.prevLabelIds.has(candidates[i].id)) candidates[i].priority += 6;
      }
      candidates.sort((a, b) => b.priority - a.priority);

      // Iterative 2D bounding-box anti-overlap relaxation for cluster pill labels!
      const clusterCands = [];
      const clusterFont = "600 12px system-ui, -apple-system, sans-serif";
      for (let i = 0; i < candidates.length; i += 1) {
        const c = candidates[i];
        if (c.kind === "cluster" && c.text && c.alpha >= 0.14) {
          const tw = Math.min(148, measureText2DCached(ctx, clusterFont, c.text));
          const pX = !c.clusterPromoted ? 20 : 16;
          clusterCands.push({
            ref: c,
            id: c.id,
            text: c.text,
            sx: c.sx,
            sy: c.sy,
            anchorX: c.sx,
            anchorY: c.sy,
            width: tw + pX,
            height: 21,
            priority: c.priority,
          });
        }
      }
      if (clusterCands.length > 1) {
        const relaxed = relaxClusterLabelPositions(
          clusterCands,
          { w, h, leftPad: 12, rightPad: 12, topSafe: w < 768 ? 64 : 66, bottomSafe: w < 768 ? 58 : 62 },
          { padX: 14, padY: 9, iterations: 36, springK: 0.06 }
        );
        for (let i = 0; i < relaxed.length; i += 1) {
          const r = relaxed[i];
          if (r.ref) {
            r.ref.anchorX = Number.isFinite(r.anchorX) ? r.anchorX : r.ref.sx;
            r.ref.anchorY = Number.isFinite(r.anchorY) ? r.anchorY : r.ref.sy;
            r.ref.sx = r.sx;
            r.ref.sy = r.sy;
          }
        }
      }

      // Zoom-progressive LOD scaled cleanly by user label_density preference (0.6x / 1.0x / 1.45x)
      const zoom = st.cam.zoom;
      const hasClusters = clusterCands.length > 0;
      const baseMax = zoom > 2.5 ? (w < 640 ? 18 : 32) : zoom > 1.5 ? (w < 640 ? 14 : 24) : (w < 640 ? 10 : (hasClusters ? 22 : 16));
      const densityMul = LABEL_DENSITY_MULTIPLIERS[st.labelDensity] || 1.0;
      const scaledMax = Math.max(4, Math.round(baseMax * densityMul));
      const maxLabels = st.perfTier === "eco" ? Math.min(scaledMax, Math.max(6, Math.round(16 * densityMul))) : scaledMax;
      const topCap = Math.min(candidates.length, Math.max(64, maxLabels * 4));
      const placed = [];
      const nextVisible = new Set();

      ctx.textAlign = "center";
      ctx.textBaseline = "middle";

      for (let i = 0; i < topCap && placed.length < maxLabels; i += 1) {
        const c = candidates[i];
        if (!c.text || c.alpha < 0.14) continue;
        const isCluster = c.kind === "cluster";
        const isCartoCluster = isCluster && !c.clusterPromoted;
        const isFocus = c.kind === "focus";
        const isNbr = c.kind === "neighbor";
        const fontStr =
          (isCluster || isFocus ? "600 " : "500 ") +
          (isCluster ? "12px " : isFocus ? "11.5px " : "10.5px ") +
          "system-ui, -apple-system, sans-serif";
        const textW = Math.min(148, measureText2DCached(ctx, fontStr, c.text));
        if (ctx.font !== fontStr) ctx.font = fontStr;
        const padX = isCartoCluster ? 20 : isCluster || isFocus ? 16 : 12;
        const pillW = textW + padX;
        const pillH = isCluster ? 21 : isFocus ? 20 : 18;
        const pillX = c.sx - pillW * 0.5;
        const pillY = c.sy - pillH;

        // Generous collision margin (graph labels get extra >=10px X / >=6px Y breathing space so core people never stack!)
        const colPadX = c.isGraphLabel ? 10 : 5;
        const colPadY = c.isGraphLabel ? 6 : 3.5;
        const colBox = {
          x1: c.isGraphLabel ? pillX - colPadX : pillX - 5,
          y1: pillY - colPadY,
          x2: pillX + pillW + colPadX,
          y2: pillY + pillH + colPadY,
        };
        if (pillX < 10 || pillX + pillW > w - 10 || pillY < 62 || pillY + pillH > h - 58) continue;

        let overlaps = false;
        for (let j = 0; j < placed.length; j += 1) {
          const p = placed[j];
          if (!(colBox.x2 <= p.x1 || colBox.x1 >= p.x2 || colBox.y2 <= p.y1 || colBox.y1 >= p.y2)) {
            overlaps = true;
            break;
          }
        }
        if (overlaps) continue;
        placed.push(colBox);
        st.lastPlacedLabelBoxes.push({
          x1: pillX,
          y1: pillY,
          x2: pillX + pillW,
          y2: pillY + pillH,
          text: c.text,
          kind: c.kind,
          clusterId: c.clusterId,
        });
        nextVisible.add(c.id);

        ctx.save();
        ctx.globalAlpha = clamp(c.alpha, 0, 1);
        const cyMid = pillY + pillH * 0.5;

        // Delicate 1px translucent leader line for displaced vector cluster labels;
        // 0 ambient leader lines in Graph mode (only <=28px focus/neighbor micro-tether).
        if (!c.isBreadcrumb && Number.isFinite(c.anchorX) && Number.isFinite(c.anchorY)) {
          const disp = Math.hypot(c.sx - c.anchorX, c.sy - c.anchorY);
          const allowLeader = c.isGraphLabel
            ? ((isFocus || isNbr) && disp > 12 && disp <= 28.5)
            : disp > 14;
          if (allowLeader) {
            const lRgb = c.clusterRgb || t.accent;
            ctx.save();
            ctx.beginPath();
            ctx.moveTo(c.anchorX, c.anchorY);
            ctx.lineTo(c.sx, cyMid + (c.anchorY > cyMid ? pillH * 0.46 : -pillH * 0.46));
            ctx.strokeStyle = rgba(t.isLight ? mixRgb(lRgb, [42, 60, 92], 0.35) : mixRgb(lRgb, [235, 244, 255], 0.35), t.isLight ? 0.36 : 0.34);
            ctx.lineWidth = 1.0;
            ctx.stroke();
            ctx.beginPath();
            ctx.arc(c.anchorX, c.anchorY, 1.8, 0, Math.PI * 2);
            ctx.fillStyle = rgba(lRgb, 0.72);
            ctx.fill();
            ctx.restore();
          }
        }

        if (isCartoCluster) {
          const clRgb = c.clusterRgb || t.accent;
          const dmX = c.sx - textW * 0.5 - 6;
          if (t.isLight) {
            // Swiss/Museum Editorial Light-Mode Cluster Label: clean paper/porcelain tag + crisp mineral marker
            const tagRad = t.isArchivalIvory ? 4 : pillH * 0.5;
            ctx.save();
            ctx.shadowColor = t.isArchivalIvory ? "rgba(42,34,24,0.06)" : "rgba(24,42,72,0.08)";
            ctx.shadowBlur = t.isArchivalIvory ? 3 : 7;
            ctx.shadowOffsetY = 1;
            drawPillRect(ctx, pillX, pillY, pillW, pillH, tagRad);
            ctx.fillStyle = t.isArchivalIvory ? "rgba(249,246,240,0.94)" : "rgba(255,255,255,0.90)";
            ctx.fill();
            ctx.restore();
            drawPillRect(ctx, pillX, pillY, pillW, pillH, tagRad);
            ctx.strokeStyle = t.isArchivalIvory ? "rgba(58,49,38,0.18)" : "rgba(74,96,134,0.18)";
            ctx.lineWidth = 1.0;
            ctx.stroke();

            ctx.beginPath();
            ctx.moveTo(dmX, cyMid - 3.0);
            ctx.lineTo(dmX + 3.0, cyMid);
            ctx.lineTo(dmX, cyMid + 3.0);
            ctx.lineTo(dmX - 3.0, cyMid);
            ctx.closePath();
            ctx.fillStyle = rgba(clRgb, 0.96);
            ctx.fill();

            ctx.fillStyle = t.isArchivalIvory ? "rgba(31,28,24,0.94)" : "rgba(24,36,56,0.96)";
            ctx.fillText(c.text, c.sx + 4, cyMid + 0.5, textW + 2);
            ctx.restore();
            continue;
          }

          // Dark Stage 2D Frameless Observatory Typography (ZERO opaque dark box clutter!)
          ctx.beginPath();
          ctx.moveTo(dmX, cyMid - 2.8);
          ctx.lineTo(dmX + 2.8, cyMid);
          ctx.lineTo(dmX, cyMid + 2.8);
          ctx.lineTo(dmX - 2.8, cyMid);
          ctx.closePath();
          ctx.fillStyle = rgba(clRgb, 0.94);
          ctx.fill();

          ctx.shadowColor = "rgba(5,7,13,0.96)";
          ctx.shadowBlur = 8;
          ctx.shadowOffsetY = 1;
          ctx.fillStyle = rgba(mixRgb(clRgb, [255, 247, 223], 0.66), 0.96);
          ctx.fillText(c.text, c.sx + 4, cyMid + 0.5, textW + 2);
          ctx.restore();
          continue;
        }

        // Light Stage: clean porcelain capsule; Dark Stage: frameless astronomical typography + hairline gold focus underline
        if (t.isLight) {
          ctx.save();
          ctx.shadowColor = "rgba(24,42,72,0.07)";
          ctx.shadowBlur = 6;
          ctx.shadowOffsetY = 1;
          drawPillRect(ctx, pillX, pillY, pillW, pillH, pillH * 0.5);
          ctx.fillStyle = isFocus ? "rgba(255,255,255,0.97)" : isCluster ? "rgba(255,255,255,0.94)" : "rgba(255,255,255,0.92)";
          ctx.fill();
          ctx.restore();
          drawPillRect(ctx, pillX, pillY, pillW, pillH, pillH * 0.5);
          ctx.strokeStyle = isFocus
            ? rgba(t.accent, 0.42)
            : isCluster && c.clusterRgb
              ? rgba(c.clusterRgb, 0.42)
              : "rgba(68,90,126,0.16)";
          ctx.lineWidth = isFocus || isCluster ? 0.95 : 0.75;
          ctx.stroke();
        } else {
          ctx.shadowColor = "rgba(5,7,13,0.96)";
          ctx.shadowBlur = isFocus ? 9 : 7;
          ctx.shadowOffsetY = 1;
          if (isFocus) {
            ctx.beginPath();
            ctx.moveTo(c.sx - textW * 0.5, cyMid + pillH * 0.44);
            ctx.lineTo(c.sx + textW * 0.5, cyMid + pillH * 0.44);
            ctx.strokeStyle = rgba(t.gold, 0.72);
            ctx.lineWidth = 1.0;
            ctx.stroke();
          }
        }

        if (isFocus) {
          ctx.fillStyle = rgba(t.isLight ? [20, 32, 50] : [255, 249, 228], 1);
        } else if (isCluster) {
          ctx.fillStyle = rgba(t.isLight ? mixRgb(t.accent, [24, 36, 56], 0.42) : mixRgb(c.clusterRgb || t.accent, [246, 248, 255], 0.56), 0.98);
        } else if (isNbr) {
          ctx.fillStyle = rgba(t.isLight ? [26, 38, 56] : [228, 238, 254], 0.95);
        } else {
          ctx.fillStyle = rgba(t.isLight ? [42, 56, 78] : [222, 232, 248], 0.94);
        }
        ctx.fillText(c.text, c.sx, cyMid + 0.5, textW + 2);
        ctx.restore();
      }
      st.prevLabelIds = nextVisible;
    }

    function drawProbeOverlay2D(ctx, w, h, t, nowMs) {
      const pr = st.probeResult;
      if (!pr || !pr.probe_point || !Array.isArray(pr.hits)) return;
      const pp = pr.probe_point;
      const [px, py] = worldToScreen(pp.x, pp.y, w, h);
      const elapsed = reducedMotion ? 1 : clamp((nowMs - st.probeAnimStart) / 680, 0, 1);
      const progress = easeOutCubic(elapsed);
      if (elapsed < 1) st.dirty = true;

      const hovId = st.probeHoverId || "";
      let hoveredBeam = null;

      const resolveHitScreen = (hit) => {
        const idx = st.vectorIdToIdx.get(hit.memory_id);
        if (idx !== undefined && st.screenCoords && st.screenCoords[idx * 3 + 2] >= 0) {
          return [st.screenCoords[idx * 3], st.screenCoords[idx * 3 + 1]];
        }
        const pt = worldToScreen(hit.x, hit.y, w, h);
        return [pt[0], pt[1]];
      };

      for (let i = 0; i < pr.hits.length; i += 1) {
        const hit = pr.hits[i];
        const [tx, ty] = resolveHitScreen(hit);
        const isHov = Boolean(hovId && hit.memory_id === hovId);
        if (isHov) {
          hoveredBeam = { hit, i, tx, ty };
          continue;
        }
        const curX = px + (tx - px) * progress;
        const curY = py + (ty - py) * progress;
        const dimMul = hovId ? 0.32 : 1.0;
        const strength = clamp(0.35 + (hit.score || 0.5) * 0.65, 0.35, 1.0) * dimMul;
        const grad = ctx.createLinearGradient(px, py, curX, curY);
        grad.addColorStop(0, rgba(t.gold, 0.92 * strength));
        grad.addColorStop(1, rgba(t.accent, 0.28 * strength));
        ctx.strokeStyle = grad;
        ctx.lineWidth = i < 3 ? 1.85 : 1.1;
        ctx.beginPath();
        ctx.moveTo(px, py);
        ctx.lineTo(curX, curY);
        ctx.stroke();

        if (i < 3 && !hovId && elapsed > 0.72) {
          const tag = "#" + (i + 1) + " " + Math.round((hit.score || 0) * 100) + "%";
          ctx.font = "600 10.5px monospace";
          ctx.textAlign = "left";
          ctx.textBaseline = "middle";
          ctx.lineWidth = 3.2;
          ctx.lineJoin = "round";
          ctx.strokeStyle = t.isLight ? "rgba(248,250,252,0.94)" : "rgba(5,8,16,0.94)";
          ctx.strokeText(tag, tx + 9, ty);
          ctx.fillStyle = rgba(t.isLight ? t.accent : t.gold, 0.98);
          ctx.fillText(tag, tx + 9, ty);
        }
      }

      if (hoveredBeam) {
        const { hit, i, tx, ty } = hoveredBeam;
        const curX = px + (tx - px) * progress;
        const curY = py + (ty - py) * progress;
        // Soft luminous outer aura beam + crisp bright core
        ctx.save();
        ctx.strokeStyle = rgba(t.isLight ? t.accent : t.gold, 0.28);
        ctx.lineWidth = 6.5;
        ctx.lineCap = "round";
        ctx.beginPath();
        ctx.moveTo(px, py);
        ctx.lineTo(curX, curY);
        ctx.stroke();

        const grad = ctx.createLinearGradient(px, py, curX, curY);
        grad.addColorStop(0, rgba(t.gold, 0.98));
        grad.addColorStop(1, rgba(t.isLight ? t.accent : [255, 250, 224], 0.95));
        ctx.strokeStyle = grad;
        ctx.lineWidth = 2.4;
        ctx.beginPath();
        ctx.moveTo(px, py);
        ctx.lineTo(curX, curY);
        ctx.stroke();

        // Crisp target halo ring on the hovered star
        ctx.beginPath();
        ctx.arc(tx, ty, 12.5, 0, Math.PI * 2);
        ctx.strokeStyle = rgba(t.isLight ? t.accent : t.gold, 0.92);
        ctx.lineWidth = 1.6;
        ctx.stroke();

        const tag = "#" + (i + 1) + " · " + Math.round((hit.score || 0) * 100) + "%";
        ctx.font = "700 11px monospace";
        ctx.textAlign = "left";
        ctx.textBaseline = "middle";
        ctx.lineWidth = 3.6;
        ctx.lineJoin = "round";
        ctx.strokeStyle = t.isLight ? "rgba(248,250,252,0.96)" : "rgba(5,8,16,0.96)";
        ctx.strokeText(tag, tx + 15, ty);
        ctx.fillStyle = rgba(t.isLight ? t.accent : t.gold, 1);
        ctx.fillText(tag, tx + 15, ty);
        ctx.restore();
      }

      const pulse = reducedMotion ? 1 : 1 + 0.22 * Math.sin(nowMs * 0.008);
      ctx.beginPath();
      ctx.arc(px, py, 14 * pulse, 0, Math.PI * 2);
      ctx.strokeStyle = rgba(t.gold, 0.76);
      ctx.lineWidth = 1.5;
      ctx.stroke();

      ctx.beginPath();
      ctx.arc(px, py, 4.8, 0, Math.PI * 2);
      ctx.fillStyle = rgba(t.gold, 1);
      ctx.fill();
    }

    /* ---------- Event-Driven Animation Loop (TRUE Zero-CPU/GPU Idle + Adaptive Pacing) ---------- */
    function processPendingHover2D() {
      const ph = st.pendingHover;
      if (!ph) return;
      st.pendingHover = null;
      const c = els.canvas2d;
      if (!c || st.dimMode !== "2d") return;
      const sx = ph[0], sy = ph[1], pType = ph[2];
      const magRadius = pType === "touch" ? 26 : 22;
      const nearHit = st.grid.pickNearest(sx, sy, magRadius);
      let nextHover = null;
      if (nearHit !== null) {
        if (st.viewMode === "graph" && nearHit.magnetic) {
          const edge = pickGraphEdge(sx, sy);
          if (edge && Math.hypot(sx - edge._mx, sy - edge._my) < nearHit.dist) {
            nextHover = { kind: "edge", id: edge.id, data: edge, sx, sy };
          }
        }
        if (!nextHover) {
          if (st.viewMode === "vector") {
            const mid = st.vectorData && st.vectorData.columns && st.vectorData.columns.id[nearHit.id];
            if (mid) {
              nextHover = {
                kind: "memory",
                id: mid,
                index: nearHit.id,
                sx,
                sy,
                starX: nearHit.x,
                starY: nearHit.y,
                magDist: nearHit.dist,
                magnetic: nearHit.magnetic,
              };
            }
          } else {
            const node = st.graphNodeMap.get(nearHit.id);
            if (node) {
              nextHover = {
                kind: "node",
                id: node.id,
                data: node,
                sx,
                sy,
                starX: nearHit.x,
                starY: nearHit.y,
                magDist: nearHit.dist,
                magnetic: nearHit.magnetic,
              };
            }
          }
        }
      } else if (st.viewMode === "graph") {
        const edge = pickGraphEdge(sx, sy);
        if (edge) nextHover = { kind: "edge", id: edge.id, data: edge, sx, sy };
      } else if (st.viewMode === "vector" && st.lastPlacedLabelBoxes && st.lastPlacedLabelBoxes.length) {
        for (let i = 0; i < st.lastPlacedLabelBoxes.length; i += 1) {
          const box = st.lastPlacedLabelBoxes[i];
          if (box.kind === "cluster" && sx >= box.x1 - 4 && sx <= box.x2 + 4 && sy >= box.y1 - 3 && sy <= box.y2 + 3) {
            const cl = st.vectorTopology && st.vectorTopology.clusterMap.get(box.clusterId);
            if (cl) {
              nextHover = { kind: "cluster", id: cl.id, data: cl, sx, sy };
              break;
            }
          }
        }
      }

      c.classList.toggle("is-hovering", Boolean(nextHover));
      const prevId = st.hovered ? st.hovered.id : null;
      const nextId = nextHover ? nextHover.id : null;
      st.hovered = nextHover;
      if (prevId !== nextId) {
        scheduleHoverPreview(nextHover, sx, sy);
        st.dirty = true;
      } else if (nextHover && els.tooltip && !els.tooltip.hidden) {
        positionTooltip(sx, sy);
      }
    }

    function scheduleFrame() {
      if (st.disposed || st.rafId) return;
      if (typeof document !== "undefined" && document.hidden) return;
      if (st.paceTimer) {
        clearTimeout(st.paceTimer);
        st.paceTimer = 0;
      }
      st.rafId = requestAnimationFrame(tick);
    }

    function schedulePacedFrame(delayMs) {
      if (st.disposed || st.rafId || st.paceTimer) return;
      if (typeof document !== "undefined" && document.hidden) return;
      st.paceTimer = window.setTimeout(() => {
        st.paceTimer = 0;
        scheduleFrame();
      }, delayMs);
    }

    function tick(nowMs) {
      st.rafId = 0;
      if (st.disposed || (typeof document !== "undefined" && document.hidden)) return;

      processPendingHover2D();

      const dt = st.lastFrameMs ? Math.min(120, nowMs - st.lastFrameMs) : 16.7;
      st.lastFrameMs = nowMs;

      if (st.camAnim) {
        const a = st.camAnim;
        const p = clamp((nowMs - a.startMs) / a.durationMs, 0, 1);
        const e = easeOutCubic(p);
        st.cam.x = a.fromX + (a.toX - a.fromX) * e;
        st.cam.y = a.fromY + (a.toY - a.fromY) * e;
        st.cam.zoom = a.fromZ + (a.toZ - a.fromZ) * e;
        st.dirty = true;
        if (p >= 1) {
          st.camAnim = null;
          if (a.recordEnd) pushCameraHistory(st.cam);
        }
      }

      if (st.tlPlaying && st.tlMonths.length > 1) {
        const totalDurationMs = Math.max(2400, (st.tlMonths.length - 1) * 720) / Math.max(0.25, st.tlSpeed || 1);
        const stepNorm = dt / totalDurationMs;
        let nextNorm = (Number.isFinite(st.tlCursorNorm) ? st.tlCursorNorm : 0) + stepNorm;
        if (nextNorm >= 1) {
          nextNorm = st.tlMinNorm || 0;
        }
        st.tlCursorNorm = clamp(nextNorm, st.tlMinNorm || 0, 1);
        const birthWin = clamp(600 / totalDurationMs, 0.015, 0.14);
        const nextEndIdx = clamp(Math.floor(st.tlCursorNorm * st.tlMonths.length), st.tlStartIdx, st.tlMonths.length - 1);
        if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.setTimelineCutoff === "function") {
          // Pure GPU uniform update: ZERO WebGL buffer re-uploads during 60fps continuous timeline playback!
          st.renderer3d.setTimelineCutoff(st.tlMinNorm || 0, st.tlCursorNorm, birthWin);
          if (nextEndIdx !== st.tlEndIdx) {
            st.tlEndIdx = nextEndIdx;
            if (els.tlEnd) els.tlEnd.value = String(st.tlEndIdx);
            updateTimelineLitCounterContinuous();
            renderTimelineBars();
          }
        } else {
          const stepInterval = 720 / st.tlSpeed;
          if (nowMs - st.tlLastStepMs >= stepInterval) {
            st.tlLastStepMs = nowMs;
            if (st.tlEndIdx < st.tlMonths.length - 1) {
              st.tlEndIdx += 1;
            } else {
              st.tlEndIdx = st.tlStartIdx;
            }
            applyTimelineRange();
          }
        }
        st.dirty = true;
      }

      if (st.dimMode === "3d") {
        const eng = st.renderer3d;
        const pace = eng && typeof eng.needsFrame === "function" ? eng.needsFrame() : (st.motionEnabled && !reducedMotion ? 33 : 0);
        const idleThrottle = Boolean(
          !st.dirty && !st.tlPlaying && pace >= 33 &&
          eng && typeof eng.isIdleOrbiting === "function" && eng.isIdleOrbiting()
        );
        const activeFrame = Boolean((st.dirty || st.tlPlaying || pace === 1) && !idleThrottle);
        if (st.dirty || st.tlPlaying || (pace > 0 && (!idleThrottle || nowMs - st.lastIdleRenderMs >= 32))) {
          st.dirty = false;
          const prevIdleMs = st.lastIdleRenderMs;
          if (idleThrottle) st.lastIdleRenderMs = nowMs;
          const rStart = typeof performance !== "undefined" ? performance.now() : nowMs;
          if (eng && typeof eng.render === "function") eng.render(nowMs);
          const renderCpuMs = (typeof performance !== "undefined" ? performance.now() : nowMs) - rStart;
          const idleDt = idleThrottle && prevIdleMs > 0 ? nowMs - prevIdleMs : 0;
          const sampleDt = activeFrame
            ? (st.prevActiveFrameMs > 0 ? nowMs - st.prevActiveFrameMs : 0)
            : (idleDt > 42 || renderCpuMs > 34 ? Math.max(idleDt, renderCpuMs) : (idleThrottle ? 16.6 : 0));
          st.prevActiveFrameMs = activeFrame ? nowMs : 0;
          if (sampleDt > 0) {
            const locked = Boolean(st.hasCustomPerfTier || SESSION_CACHE.userOverrodeQuality);
            const stepState = {
              perfTier: st.perfTier,
              lowFpsStartMs: st.lowFpsStartMs,
              lowFpsFrames: st.lowFpsFrames,
              dtRing: st.perfRing,
              dtIdx: st.perfRingIdx,
              dtCount: st.perfRingCount,
              winStartMs: st.perfWinStartMs,
              locked,
            };
            const adapt = stepAdaptivePerfTier(stepState, sampleDt, nowMs);
            st.lowFpsStartMs = stepState.lowFpsStartMs;
            st.lowFpsFrames = stepState.lowFpsFrames;
            st.perfRingIdx = stepState.dtIdx;
            st.perfRingCount = stepState.dtCount;
            st.perfWinStartMs = stepState.winStartMs;
            if (adapt.downgraded) {
              st.perfTier = adapt.nextTier;
              if (st.perfTier === "eco") st.adaptiveEcoHud = true;
              if (eng && typeof eng.setPerfTier === "function") eng.setPerfTier(st.perfTier);
              syncControlButtons();
              resizeCanvases();
              announce("检测到持续掉帧，已自动切换至" + (st.perfTier === "eco" ? "省电模式" : "均衡画质"));
            }
          }
        } else {
          st.prevActiveFrameMs = 0;
        }
        const nextPace = eng && typeof eng.needsFrame === "function" ? eng.needsFrame() : 0;
        if (st.dirty || st.tlPlaying || nextPace > 0) {
          // Pure vsync-locked rAF (active 60/120fps + smooth 30fps deep-idle orbit skip, ZERO setTimeout beat jitter!)
          scheduleFrame();
        }
        // nextPace === 0 -> TRUE ZERO RAF (0% CPU, 0% GPU!)
        return;
      }

      // 2D Mode adaptive pacing
      const hasFocus = Boolean(
        st.hovered ||
        st.selected ||
        st.filters.legendHover ||
        st.probeResult ||
        st.highlightMemoryIds.size > 0
      );
      const targetDim = hasFocus ? 1 : 0;
      const probeAnim = Boolean(st.probeResult && !reducedMotion && nowMs - st.probeAnimStart < 1200);
      const dimMoving = Math.abs(targetDim - st.dimAlpha) > 0.01;
      const hasEdgePulses = Boolean(
        st.edgeStyle !== "focus" && st.perfTier !== "eco" && st.projectedBridges && st.projectedBridges.length > 0
      );
      const canTwinkle = Boolean(
        st.motionEnabled && !reducedMotion && !st.selected && !st.hovered && !st.pointer.down &&
        st.viewMode === "vector" && ((st.pinnedIndices.length > 0 && !st.tokens.isLight) || hasEdgePulses)
      );

      if (st.dirty || st.camAnim || st.tlPlaying || probeAnim || dimMoving) {
        st.dirty = false;
        if (st.motionEnabled && !reducedMotion) {
          st.edgePulseClock += dt;
        }
        render2D(nowMs);
      } else if (canTwinkle && nowMs - st.lastIdleRenderMs >= (hasEdgePulses ? 38 : 64)) {
        st.lastIdleRenderMs = nowMs;
        st.pulsePhase += dt * 0.00045;
        st.edgePulseClock += dt;
        render2D(nowMs);
      }

      const postDimMoving = Math.abs(targetDim - st.dimAlpha) > 0.01;
      if (st.dirty || st.camAnim || st.tlPlaying || probeAnim || postDimMoving || st.pendingHover) {
        scheduleFrame();
      } else if (canTwinkle) {
        // Gentle paced starlight-pulse & twinkle pass over cached baseCanvas (~0.35ms); 0% CPU when paused/reduced-motion!
        schedulePacedFrame(hasEdgePulses ? 40 : 66);
      }
    }

    /* ---------- Edge & Cluster Hit Testing ---------- */
    function pickGraphEdge(sx, sy) {
      if (st.viewMode !== "graph" || !st.graphData) return null;
      const edges = st.graphData.edges || [];
      let best = null;
      let bestD = 12;
      for (let i = 0; i < edges.length; i += 1) {
        const e = edges[i];
        if (!Number.isFinite(e._mx) || !Number.isFinite(e._my)) continue;
        const d = Math.hypot(sx - e._mx, sy - e._my);
        if (d < bestD) {
          bestD = d;
          best = e;
        }
      }
      return best;
    }

    function pickClusterCentroid(sx, sy) {
      if (st.viewMode !== "vector" || !st.vectorData) return null;
      const { w, h } = stageSize();
      const clusters = st.vectorData.clusters || [];
      for (let i = 0; i < clusters.length; i += 1) {
        const cl = clusters[i];
        const [cx, cy] = worldToScreen(cl.cx, cl.cy, w, h);
        if (Math.hypot(sx - cx, sy - (cy - 14)) <= 44) return cl;
      }
      return null;
    }

    /* ---------- Hover Preview (180ms dwell, zero network on fast sweep) ---------- */
    function getOpenDrawerWidth() {
      const { w } = stageSize();
      if (w <= 768) return 0;
      const drawer = typeof document !== "undefined" ? document.getElementById("drawer") : null;
      if (!drawer || !drawer.classList || !drawer.classList.contains("is-open")) return 0;
      const measured =
        (typeof drawer.getBoundingClientRect === "function" ? drawer.getBoundingClientRect().width : 0) ||
        drawer.offsetWidth ||
        0;
      if (measured > 0) return Math.round(measured);
      return w <= 1024 ? Math.min(360, Math.round(w * 0.44)) : Math.min(480, Math.round(w * 0.92));
    }

    function isSameAsSelected(hit) {
      if (!hit || !st.selected) return false;
      if (hit.kind === st.selected.kind) {
        if (hit.id !== undefined && st.selected.id !== undefined && hit.id === st.selected.id) return true;
        if (hit.kind === "memory" && Number.isFinite(hit.index) && hit.index === st.selected.index) return true;
      }
      return false;
    }

    function hideTooltip() {
      window.clearTimeout(st.hoverDwellTimer);
      st.hoverDwellTimer = 0;
      hoverPreviewGuard.next();
      if (els.tooltip) els.tooltip.hidden = true;
    }

    function clearHoverAndTooltip() {
      st.pendingHover = null;
      st.hovered = null;
      hideTooltip();
      if (els.canvas2d && els.canvas2d.classList) els.canvas2d.classList.remove("is-hovering");
      if (els.canvas3d && els.canvas3d.classList) els.canvas3d.classList.remove("is-hovering");
      if (st.renderer3d && typeof st.renderer3d.clearHover === "function") {
        st.renderer3d.clearHover();
      }
    }

    function positionTooltip(sx, sy) {
      const tip = els.tooltip;
      if (!tip) return false;
      const { w, h } = stageSize();
      const drawerW = getOpenDrawerWidth();
      const usableW = drawerW > 0 ? Math.max(0, w - drawerW - 14) : w;
      const tipW = Math.min(288, Math.max(220, tip.offsetWidth || 288));
      const tipH = Math.max(120, tip.offsetHeight || 140);
      if (drawerW > 0 && (usableW < tipW + 24 || sx >= usableW)) {
        tip.hidden = true;
        return false;
      }
      const preferredLeft = sx + 16 + tipW <= usableW - 10 ? sx + 16 : sx - tipW - 16;
      const maxLeft = Math.max(12, usableW - tipW - 12);
      const left = clamp(preferredLeft, 12, maxLeft);
      const top = clamp(sy + 14, 58, Math.max(58, h - tipH - 56));
      tip.style.left = left + "px";
      tip.style.top = top + "px";
      return true;
    }

    function scheduleHoverPreview(hit, sx, sy) {
      window.clearTimeout(st.hoverDwellTimer);
      st.hoverDwellTimer = 0;
      const drawerW = getOpenDrawerWidth();
      if (!hit || st.pointerOverDrawer || (drawerW > 0 && (isSameAsSelected(hit) || sx >= stageSize().w - drawerW - 14))) {
        hideTooltip();
        return;
      }
      st.hoverDwellTimer = window.setTimeout(async () => {
        if (st.disposed || st.pointerOverDrawer || !st.hovered || st.hovered.id !== hit.id) return;
        const activeDrawerW = getOpenDrawerWidth();
        if (activeDrawerW > 0 && (isSameAsSelected(hit) || sx >= stageSize().w - activeDrawerW - 14)) {
          hideTooltip();
          return;
        }
        const tip = els.tooltip;
        if (!tip) return;
        if (!positionTooltip(sx, sy)) {
          hideTooltip();
          return;
        }

        if (hit.kind === "memory") {
          const vs = st.vectorData;
          const cols = vs.columns;
          const idx = hit.index;
          const mid = cols.id[idx];
          const scope = (vs.scope_dict || [])[cols.s[idx]] || "unknown";
          const mtype = (vs.type_dict || [])[cols.t[idx]] || "fact";
          const dur = (vs.durability_dict || [])[cols.d[idx]] || "normal";
          const ts = cols.ts[idx] ? new Date(cols.ts[idx] * 1000).toLocaleDateString("zh-CN") : "";

          els.tipKind.textContent = (SCOPE_LABELS[scope] || scope) + " · " + (DURABILITY_LABELS[dur] || dur);
          els.tipTime.textContent = ts;
          const cached = st.previewCache.get(mid);
          els.tipTitle.textContent = stripRedundantFactPrefix(cached ? cached.snippet : (cols.lbl[idx] || mid));
          els.tipMeta.innerHTML =
            '<span class="badge is-fact">' + esc((host.TYPE_LABEL && host.TYPE_LABEL[mtype]) || mtype) + "</span>" +
            '<span class="badge is-accent">重要度 ' + esc(cols.w[idx]) + "%</span>";
          tip.hidden = false;

          if (!cached && typeof host.apiGet === "function") {
            const hoverTicket = hoverPreviewGuard.next();
            try {
              const res = await host.apiGet("/atlas/preview?ids=" + encodeURIComponent(mid), { signal: hoverTicket.signal });
              if (st.disposed || !hoverPreviewGuard.isCurrent(hoverTicket)) return;
              const item = res && res.items && res.items[mid];
              if (item) {
                st.previewCache.set(mid, item);
                if (st.hovered && st.hovered.id === mid && !tip.hidden) {
                  els.tipTitle.textContent = stripRedundantFactPrefix(item.snippet || els.tipTitle.textContent);
                }
              }
            } catch (_) { /* 悬停预览静默容错 */ }
          }
          return;
        }

        if (hit.kind === "node" && hit.data) {
          const n = hit.data;
          const meta = NODE_TYPE_META[n.node_type] || NODE_TYPE_META.topic;
          els.tipKind.textContent = meta.label + (n.band_label ? " · " + n.band_label : "");
          els.tipTime.textContent = "关联 " + (n.degree || 0);
          els.tipTitle.textContent = n.full_label || n.label || n.id;
          els.tipMeta.innerHTML =
            (n.person_weight ? '<span class="badge is-gold">分量 ' + esc(n.person_weight) + "</span>" : "") +
            '<span class="badge">' + esc(SCOPE_LABELS[n.scope] || n.scope || "通用") + "</span>" +
            '<span class="badge">双击只看 TA 的周边</span>';
          tip.hidden = false;
          return;
        }

        if (hit.kind === "edge" && hit.data) {
          const e = hit.data;
          const src = st.graphNodeMap.get(e.source);
          const dst = st.graphNodeMap.get(e.target);
          els.tipKind.textContent = "关系连线 · " + (e.relation_label || e.relation_type);
          els.tipTime.textContent = "置信 " + Math.round((e.confidence || 0.5) * 100) + "%";
          els.tipTitle.textContent =
            (src ? src.label : e.source) + " → " + (dst ? dst.label : e.target);
          els.tipMeta.innerHTML = e.evidence
            ? '<span class="badge">' + esc(e.evidence.slice(0, 60)) + "</span>"
            : '<span class="badge">共现 ' + esc(e.weight || 1) + " 次</span>";
          tip.hidden = false;
        }
      }, 180);
    }

    /* ---------- Non-Modal Peek Inspection Drawer + Unsaved Guard ---------- */
    async function confirmDiscardDirty() {
      if (!st.drawerDirty) return true;
      if (typeof host.showInlineConfirmation === "function") {
        const ok = await host.showInlineConfirmation(
          "有未保存的修改",
          "当前详情表单还有未保存的内容，确定放弃修改吗？",
          "放弃修改"
        );
        if (ok) st.drawerDirty = false;
        return ok;
      }
      st.drawerDirty = false;
      return true;
    }

    function isMobileSheetViewport() {
      return typeof window !== "undefined" && Number(window.innerWidth || 0) > 0 && Number(window.innerWidth || 0) <= 768;
    }

    function getSheetMetrics() {
      const docEl = typeof document !== "undefined" ? document.documentElement : null;
      const vh = (docEl && docEl.clientHeight > 0 ? docEl.clientHeight : 0)
        || (typeof window !== "undefined" && window.innerHeight > 0 ? window.innerHeight : 0)
        || 844;
      const drawer = typeof document !== "undefined" ? document.getElementById("drawer") : null;
      const sheetH = (drawer && drawer.offsetHeight > 0) ? drawer.offsetHeight : Math.round(vh * 0.88);
      const peekY = Math.round(vh * 0.32);
      const dismissY = Math.max(sheetH, Math.round(vh * 0.88));
      return { vh, sheetH, peekY, dismissY };
    }

    function ensureSheetControls() {
      if (typeof document === "undefined") return { drawer: null, grabber: null, scrim: null, head: null, body: null };
      const drawer = document.getElementById("drawer");
      let grabber = document.getElementById("atlasSheetGrabber");
      if (drawer && !grabber && typeof document.createElement === "function") {
        grabber = document.createElement("button");
        grabber.type = "button";
        grabber.id = "atlasSheetGrabber";
        grabber.className = "atlas-sheet-grabber";
        grabber.setAttribute("aria-expanded", "false");
        grabber.setAttribute("aria-label", "展开或收起详情面板");
        grabber.innerHTML = '<span class="atlas-sheet-grabber-pill" aria-hidden="true"></span>';
        if (typeof drawer.insertBefore === "function") {
          drawer.insertBefore(grabber, drawer.firstChild || null);
        }
      }
      let scrim = document.getElementById("atlasSheetScrim");
      if (!scrim && document.body && typeof document.createElement === "function" && typeof document.body.appendChild === "function") {
        scrim = document.createElement("div");
        scrim.id = "atlasSheetScrim";
        scrim.className = "atlas-sheet-scrim";
        scrim.setAttribute("aria-hidden", "true");
        document.body.appendChild(scrim);
      }
      const head = drawer && typeof drawer.querySelector === "function" ? drawer.querySelector(".drawer-head") : null;
      const body = document.getElementById("drawerBody");
      return { drawer, grabber, scrim, head, body };
    }

    function syncSheetBackdrop(expanded) {
      if (typeof document === "undefined") return;
      const scrim = document.getElementById("atlasSheetScrim");
      const drawer = document.getElementById("drawer");
      if (!scrim || !scrim.classList) return;
      const shouldShow = Boolean(
        expanded &&
        isMobileSheetViewport() &&
        drawer &&
        drawer.classList &&
        drawer.classList.contains("is-open") &&
        drawer.classList.contains("is-atlas-peek")
      );
      scrim.classList.toggle("is-visible", shouldShow);
      if (scrim.style && typeof scrim.style.removeProperty === "function") {
        scrim.style.removeProperty("opacity");
      }
    }

    function setSheetDetent(detent) {
      const next = detent === "expanded" ? "expanded" : "peek";
      st.sheetDetent = next;
      const { drawer, grabber } = ensureSheetControls();
      if (drawer) {
        if (drawer.dataset) drawer.dataset.atlasDetent = next;
        if (drawer.style && typeof drawer.style.setProperty === "function") {
          if (isMobileSheetViewport()) {
            const { peekY } = getSheetMetrics();
            drawer.style.setProperty("--atlas-sheet-y", next === "expanded" ? "0px" : (peekY + "px"));
          } else {
            drawer.style.removeProperty("--atlas-sheet-y");
          }
        }
      }
      if (grabber && typeof grabber.setAttribute === "function") {
        grabber.setAttribute("aria-expanded", next === "expanded" ? "true" : "false");
      }
      syncSheetBackdrop(next === "expanded");
      if (st.dimMode === "3d" && st.renderer3d) {
        markDirty();
      }
    }

    function syncDrawerOpenState() {
      const drawer = typeof document !== "undefined" ? document.getElementById("drawer") : null;
      const isOpen = Boolean(drawer && drawer.classList && drawer.classList.contains("is-open"));
      const wasOpen = Boolean(st._wasDrawerOpen);
      st._wasDrawerOpen = isOpen;
      if (els.root && els.root.classList) {
        els.root.classList.toggle("is-drawer-open", isOpen);
        const rootStyle = els.root.style;
        const bodyStyle = typeof document !== "undefined" && document.body ? document.body.style : null;
        if (isOpen && drawer && typeof drawer.getBoundingClientRect === "function") {
          const dRect = drawer.getBoundingClientRect();
          if (dRect && dRect.width > 0) {
            const widthPx = Math.round(dRect.width) + "px";
            if (rootStyle && typeof rootStyle.setProperty === "function") {
              rootStyle.setProperty("--atlas-drawer-width", widthPx);
            }
            if (bodyStyle && typeof bodyStyle.setProperty === "function") {
              bodyStyle.setProperty("--atlas-drawer-width", widthPx);
            }
          }
          const measureHud = () => {
            if (st.disposed || !els.root || !els.root.style || typeof els.root.style.setProperty !== "function") return;
            const hud = typeof els.root.querySelector === "function" ? els.root.querySelector("#atlasHudTop") : null;
            if (hud && typeof hud.getBoundingClientRect === "function") {
              const hRect = hud.getBoundingClientRect();
              if (hRect && hRect.height > 0) {
                els.root.style.setProperty("--atlas-hud-top-h", Math.round(hRect.height) + "px");
              }
            }
            if (st.legendItems && st.legendItems.length) fitLegendStrip();
          };
          measureHud();
          if (typeof requestAnimationFrame === "function") {
            requestAnimationFrame(measureHud);
          }
        } else if (!isOpen) {
          if (rootStyle && typeof rootStyle.removeProperty === "function") {
            rootStyle.removeProperty("--atlas-drawer-width");
            rootStyle.removeProperty("--atlas-hud-top-h");
          }
          if (bodyStyle && typeof bodyStyle.removeProperty === "function") {
            bodyStyle.removeProperty("--atlas-drawer-width");
          }
        }
      }
      if (typeof document !== "undefined" && document.body && document.body.classList) {
        document.body.classList.toggle("is-drawer-open", isOpen);
      }
      if (isOpen) {
        hideTooltip();
        if (!drawer || !drawer.classList || !drawer.classList.contains("is-atlas-peek")) {
          syncSheetBackdrop(false);
        }
      } else {
        syncSheetBackdrop(false);
      }
      if (
        !isOpen &&
        wasOpen &&
        !st._closingPeekDrawer &&
        (st.selected || (drawer && drawer.classList && drawer.classList.contains("is-atlas-inspector")))
      ) {
        st.selected = null;
        sync3DSelection();
        if (st.probeResult && st.probeReturnOpen && els.probePanel) {
          els.probePanel.hidden = false;
          st.probeReturnOpen = false;
          const activeCard = els.probeList && els.probeList.querySelector(".atlas-probe-hit.is-active");
          if (activeCard && typeof activeCard.scrollIntoView === "function") {
            activeCard.scrollIntoView({ block: "nearest" });
          }
        } else if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.restoreCameraVantage === "function") {
          st.renderer3d.restoreCameraVantage(true);
        } else if (st.savedCamera) {
          const back = st.savedCamera;
          st.savedCamera = null;
          flyToWorld(back.x, back.y, back.zoom, { drawerOffset: false, durationMs: 480 });
        }
        markDirty();
      }
      if (st.legendItems && st.legendItems.length) {
        fitLegendStrip();
        window.clearTimeout(st.legendRefitTimer);
        st.legendRefitTimer = window.setTimeout(() => {
          st.legendRefitTimer = 0;
          if (!st.disposed && st.legendItems && st.legendItems.length) fitLegendStrip();
        }, 310);
      }
      if (st.dimMode === "3d" && st.renderer3d) {
        markDirty();
      }
    }

    function openPeekDrawer(title, eyebrow, html) {
      clearHoverAndTooltip();
      const { drawer, body } = ensureSheetControls();
      const wasAtlasOpen = Boolean(
        drawer &&
        drawer.classList &&
        drawer.classList.contains("is-open") &&
        drawer.classList.contains("is-atlas-peek")
      );
      const nextDetent = wasAtlasOpen ? (st.sheetDetent || "peek") : "peek";
      const sheetY = isMobileSheetViewport()
        ? (nextDetent === "expanded" ? "0px" : (getSheetMetrics().peekY + "px"))
        : "";
      if (typeof host.openDrawer === "function") {
        host.openDrawer(title, eyebrow, html, {
          nonModal: true,
          atlasInspector: true,
          atlasStage: st.stageTheme || "dark",
          atlasStarColorway: st.starColorway || "observatory",
          atlasDetent: nextDetent,
          atlasSheetY: sheetY,
        });
      }
      const liveDrawer = drawer || (typeof document !== "undefined" ? document.getElementById("drawer") : null);
      if (liveDrawer) {
        if (liveDrawer.classList) liveDrawer.classList.add("is-atlas-peek", "is-atlas-inspector");
        if (liveDrawer.dataset) {
          liveDrawer.dataset.atlasStage = st.stageTheme || "dark";
          liveDrawer.dataset.atlasStarColorway = st.starColorway || "observatory";
        }
      }
      setSheetDetent(nextDetent);
      const liveBody = body || (typeof document !== "undefined" ? document.getElementById("drawerBody") : null);
      if (liveBody) liveBody.scrollTop = 0;
      syncDrawerOpenState();
      st.drawerDirty = false;
    }

    async function closePeekDrawer(flyBack) {
      if (!(await confirmDiscardDirty())) return false;
      const drawer = typeof document !== "undefined" ? document.getElementById("drawer") : null;
      st._closingPeekDrawer = true;
      try {
        syncSheetBackdrop(false);
        st.selected = null;
        if (typeof host.closeDrawer === "function") {
          host.closeDrawer();
        } else if (drawer && drawer.classList) {
          drawer.classList.remove("is-open", "is-dragging");
        }
        syncDrawerOpenState();
      } finally {
        st._closingPeekDrawer = false;
      }
      sync3DSelection();
      if (st.probeResult && st.probeReturnOpen && els.probePanel) {
        els.probePanel.hidden = false;
        st.probeReturnOpen = false;
        const activeCard = els.probeList && els.probeList.querySelector(".atlas-probe-hit.is-active");
        if (activeCard && typeof activeCard.scrollIntoView === "function") {
          activeCard.scrollIntoView({ block: "nearest" });
        }
      } else if (flyBack) {
        if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.restoreCameraVantage === "function") {
          st.renderer3d.restoreCameraVantage(true);
        } else if (st.savedCamera) {
          const back = st.savedCamera;
          st.savedCamera = null;
          flyToWorld(back.x, back.y, back.zoom, { drawerOffset: false, durationMs: 480 });
        }
      }
      markDirty();
      return true;
    }

    function bindSheetGestures() {
      const { drawer, grabber, scrim, head, body } = ensureSheetControls();
      if (!drawer) return;
      let lastDragEndMs = 0;

      const isAtlasSheetActive = () =>
        !st.disposed &&
        isMobileSheetViewport() &&
        Boolean(drawer.classList && drawer.classList.contains("is-open") && drawer.classList.contains("is-atlas-peek"));

      const updateScrimProgress = (clampedY, peekY) => {
        if (!scrim || !scrim.style) return;
        const progress = clamp(1 - clampedY / Math.max(1, peekY), 0, 1);
        if (scrim.classList) scrim.classList.toggle("is-visible", progress > 0.05);
        scrim.style.opacity = progress.toFixed(3);
      };

      const commitSheetRelease = (startSheetY, currentY, vy, peekY, dismissY) => {
        if (drawer.classList) drawer.classList.remove("is-dragging");
        const dismissThreshold = peekY + (dismissY - peekY) * 0.38;
        if (vy > 0.45) {
          if (startSheetY === 0 && currentY < dismissThreshold) {
            setSheetDetent("peek");
          } else {
            closePeekDrawer(true);
          }
          return;
        }
        if (vy < -0.45) {
          setSheetDetent("expanded");
          return;
        }
        if (currentY > dismissThreshold) {
          closePeekDrawer(true);
        } else if (currentY < peekY * 0.5) {
          setSheetDetent("expanded");
        } else {
          setSheetDetent("peek");
        }
      };

      // 1) Grabber + drawer-head pointer drag (touch-action: none -> 1:1 60/120fps GPU transform)
      const bindHandleDrag = (targetEl, isGrabber) => {
        if (!targetEl) return;
        let drag = null;
        const onPointerDown = (ev) => {
          if (!isAtlasSheetActive()) return;
          if (ev.pointerType === "mouse" && ev.button !== 0) return;
          if (!isGrabber && ev.target && typeof ev.target.closest === "function" && ev.target.closest("button, a, input, select, textarea")) {
            return;
          }
          const metrics = getSheetMetrics();
          const startSheetY = st.sheetDetent === "expanded" ? 0 : metrics.peekY;
          drag = {
            pointerId: ev.pointerId,
            startY: ev.clientY,
            lastY: ev.clientY,
            lastTime: Date.now(),
            vy: 0,
            startSheetY,
            currentY: startSheetY,
            peekY: metrics.peekY,
            dismissY: metrics.dismissY,
            moved: false,
          };
          if (typeof targetEl.setPointerCapture === "function") {
            try { targetEl.setPointerCapture(ev.pointerId); } catch (_) { /* ignore */ }
          }
        };
        const onPointerMove = (ev) => {
          if (!drag || ev.pointerId !== drag.pointerId) return;
          const dy = ev.clientY - drag.startY;
          if (!drag.moved && Math.abs(dy) >= 4) {
            drag.moved = true;
            if (drawer.classList) drawer.classList.add("is-dragging");
          }
          if (!drag.moved) return;
          const now = Date.now();
          const dt = now - drag.lastTime;
          if (dt > 0) {
            const instVy = (ev.clientY - drag.lastY) / dt;
            drag.vy = drag.vy * 0.4 + instVy * 0.6;
            drag.lastY = ev.clientY;
            drag.lastTime = now;
          }
          const rawY = drag.startSheetY + dy;
          const clampedY = rawY < 0 ? rawY * 0.22 : Math.min(drag.dismissY, rawY);
          drag.currentY = clampedY;
          if (drawer.style && typeof drawer.style.setProperty === "function") {
            drawer.style.setProperty("--atlas-sheet-y", clampedY.toFixed(1) + "px");
          }
          updateScrimProgress(clampedY, drag.peekY);
        };
        const endDrag = (ev) => {
          if (!drag || (ev && ev.pointerId !== undefined && ev.pointerId !== drag.pointerId)) return;
          const finished = drag;
          drag = null;
          if (typeof targetEl.releasePointerCapture === "function") {
            try { targetEl.releasePointerCapture(finished.pointerId); } catch (_) { /* ignore */ }
          }
          if (!finished.moved) return;
          lastDragEndMs = Date.now();
          commitSheetRelease(finished.startSheetY, finished.currentY, finished.vy, finished.peekY, finished.dismissY);
        };
        on(targetEl, "pointerdown", onPointerDown);
        on(targetEl, "pointermove", onPointerMove);
        on(targetEl, "pointerup", endDrag);
        on(targetEl, "pointercancel", endDrag);
      };

      bindHandleDrag(grabber, true);
      bindHandleDrag(head, false);

      if (grabber) {
        on(grabber, "click", () => {
          if (!isAtlasSheetActive()) return;
          if (Date.now() - lastDragEndMs < 260) return;
          setSheetDetent(st.sheetDetent === "expanded" ? "peek" : "expanded");
        });
      }

      if (scrim) {
        on(scrim, "click", () => {
          if (!isAtlasSheetActive()) return;
          if (st.sheetDetent === "expanded") {
            setSheetDetent("peek");
          }
        });
      }

      // 2) Body pull-down-at-top handoff: engages sheet drag ONLY when scrollTop <= 0 and downward dy > 8 && dy > |dx| * 1.4
      if (body) {
        let touchDrag = null;
        const onTouchStart = (ev) => {
          if (!isAtlasSheetActive()) return;
          if (!ev.touches || ev.touches.length !== 1) return;
          if (ev.target && typeof ev.target.closest === "function" && ev.target.closest('input[type="range"], textarea, select')) {
            return;
          }
          const t = ev.touches[0];
          const metrics = getSheetMetrics();
          touchDrag = {
            startX: t.clientX,
            startY: t.clientY,
            dragOriginY: t.clientY,
            lastY: t.clientY,
            lastTime: Date.now(),
            vy: 0,
            startScrollTop: body.scrollTop || 0,
            startSheetY: st.sheetDetent === "expanded" ? 0 : metrics.peekY,
            currentY: st.sheetDetent === "expanded" ? 0 : metrics.peekY,
            peekY: metrics.peekY,
            dismissY: metrics.dismissY,
            mode: "undecided",
          };
        };
        const onTouchMove = (ev) => {
          if (!touchDrag || !ev.touches || ev.touches.length !== 1) return;
          const t = ev.touches[0];
          const dx = t.clientX - touchDrag.startX;
          const dy = t.clientY - touchDrag.startY;
          if (touchDrag.mode === "undecided") {
            if (touchDrag.startScrollTop <= 0 && (body.scrollTop || 0) <= 0 && dy > 8 && dy > Math.abs(dx) * 1.4) {
              touchDrag.mode = "sheet";
              touchDrag.dragOriginY = t.clientY;
              touchDrag.lastY = t.clientY;
              touchDrag.lastTime = Date.now();
              if (drawer.classList) drawer.classList.add("is-dragging");
            } else if (Math.abs(dy) > 6 || Math.abs(dx) > 6) {
              touchDrag.mode = "scroll";
              return;
            } else {
              return;
            }
          }
          if (touchDrag.mode !== "sheet") return;
          if (ev.cancelable) ev.preventDefault();
          const now = Date.now();
          const dt = now - touchDrag.lastTime;
          if (dt > 0) {
            const instVy = (t.clientY - touchDrag.lastY) / dt;
            touchDrag.vy = touchDrag.vy * 0.4 + instVy * 0.6;
            touchDrag.lastY = t.clientY;
            touchDrag.lastTime = now;
          }
          const rawY = touchDrag.startSheetY + (t.clientY - touchDrag.dragOriginY);
          const clampedY = rawY < 0 ? rawY * 0.22 : Math.min(touchDrag.dismissY, rawY);
          touchDrag.currentY = clampedY;
          if (drawer.style && typeof drawer.style.setProperty === "function") {
            drawer.style.setProperty("--atlas-sheet-y", clampedY.toFixed(1) + "px");
          }
          updateScrimProgress(clampedY, touchDrag.peekY);
        };
        const endTouchDrag = () => {
          if (!touchDrag) return;
          const finished = touchDrag;
          touchDrag = null;
          if (finished.mode !== "sheet") return;
          lastDragEndMs = Date.now();
          commitSheetRelease(finished.startSheetY, finished.currentY, finished.vy, finished.peekY, finished.dismissY);
        };
        body.addEventListener("touchstart", onTouchStart, { passive: true });
        body.addEventListener("touchmove", onTouchMove, { passive: false });
        body.addEventListener("touchend", endTouchDrag, { passive: true });
        body.addEventListener("touchcancel", endTouchDrag, { passive: true });
        cleanupFns.push(() => {
          body.removeEventListener("touchstart", onTouchStart);
          body.removeEventListener("touchmove", onTouchMove);
          body.removeEventListener("touchend", endTouchDrag);
          body.removeEventListener("touchcancel", endTouchDrag);
        });
      }

      // 3) Re-sync sheet transform cleanly if viewport resizes across 768px breakpoint
      on(window, "resize", () => {
        if (st.disposed) return;
        if (drawer.classList && drawer.classList.contains("is-open") && drawer.classList.contains("is-atlas-peek")) {
          setSheetDetent(st.sheetDetent || "peek");
        } else {
          syncSheetBackdrop(false);
        }
      });
    }

    function bindPopoverSwipeDismiss() {
      const pop = els.viewPopover;
      const grabber = els.popoverGrabber;
      if (!pop) return;
      let drag = null;
      let lastPopoverDragMs = 0;

      const finishDrag = (finished) => {
        if (pop.classList) pop.classList.remove("is-dragging");
        if (finished.currentY > 56 || finished.vy > 0.42) {
          closeViewPopover();
        } else if (pop.style && typeof pop.style.setProperty === "function") {
          pop.style.setProperty("--atlas-popover-y", "0px");
        }
      };

      if (grabber) {
        on(grabber, "pointerdown", (ev) => {
          if (!isMobileSheetViewport() || pop.hidden) return;
          if (ev.pointerType === "mouse" && ev.button !== 0) return;
          drag = { pointerId: ev.pointerId, startY: ev.clientY, lastY: ev.clientY, lastTime: Date.now(), vy: 0, currentY: 0, moved: false };
          if (typeof grabber.setPointerCapture === "function") {
            try { grabber.setPointerCapture(ev.pointerId); } catch (_) { /* ignore */ }
          }
        });
        on(grabber, "pointermove", (ev) => {
          if (!drag || ev.pointerId !== drag.pointerId) return;
          const dy = Math.max(0, ev.clientY - drag.startY);
          if (!drag.moved && dy >= 4) {
            drag.moved = true;
            if (pop.classList) pop.classList.add("is-dragging");
          }
          if (!drag.moved) return;
          const now = Date.now();
          const dt = now - drag.lastTime;
          if (dt > 0) {
            drag.vy = drag.vy * 0.4 + ((ev.clientY - drag.lastY) / dt) * 0.6;
            drag.lastY = ev.clientY;
            drag.lastTime = now;
          }
          drag.currentY = dy;
          if (pop.style && typeof pop.style.setProperty === "function") {
            pop.style.setProperty("--atlas-popover-y", dy.toFixed(1) + "px");
          }
        });
        const onUp = (ev) => {
          if (!drag || (ev && ev.pointerId !== undefined && ev.pointerId !== drag.pointerId)) return;
          const finished = drag;
          drag = null;
          if (typeof grabber.releasePointerCapture === "function") {
            try { grabber.releasePointerCapture(finished.pointerId); } catch (_) { /* ignore */ }
          }
          if (!finished.moved) return;
          lastPopoverDragMs = Date.now();
          finishDrag(finished);
        };
        on(grabber, "pointerup", onUp);
        on(grabber, "pointercancel", onUp);
        on(grabber, "click", () => {
          if (Date.now() - lastPopoverDragMs < 250) return;
          closeViewPopover();
        });
      }
    }

    function vectorPairSimilarityPct(aIdx, bIdx) {
      const vs = st.vectorData;
      if (!vs || !vs.columns) return 68;
      if (Array.isArray(vs.knn_links)) {
        for (let i = 0; i < vs.knn_links.length; i += 1) {
          const lk = vs.knn_links[i];
          if ((lk[0] === aIdx && lk[1] === bIdx) || (lk[1] === aIdx && lk[0] === bIdx)) {
            return clamp(Math.round((Number(lk[2]) || 0.72) * 100), 30, 99);
          }
        }
      }
      const c = vs.columns;
      const dx = (c.x[aIdx] || 0) - (c.x[bIdx] || 0);
      const dy = (c.y[aIdx] || 0) - (c.y[bIdx] || 0);
      const dz = (c.z[aIdx] || 0) - (c.z[bIdx] || 0);
      const dist = Math.hypot(dx, dy, dz);
      const sameC = c.c && c.c[aIdx] === c.c[bIdx] ? 0.08 : 0;
      return clamp(Math.round((0.88 - dist * 0.42 + sameC) * 100), 38, 95);
    }

    function formatShortDateCompact(occurredAt, tsSec) {
      let d = null;
      if (tsSec && Number.isFinite(tsSec) && tsSec > 0) d = new Date(tsSec * 1000);
      else if (occurredAt) {
        const p = Date.parse(String(occurredAt));
        if (Number.isFinite(p)) d = new Date(p);
      }
      if (!d || Number.isNaN(d.getTime())) return "";
      const mm = String(d.getMonth() + 1).padStart(2, "0");
      const dd = String(d.getDate()).padStart(2, "0");
      return d.getFullYear() === new Date().getFullYear() ? mm + "/" + dd : d.getFullYear() + "/" + mm + "/" + dd;
    }

    function renderInteractiveMiniSvg(hostEl, centerItem, orbitItems, onPick, onHoverItem) {
      if (!hostEl) return;
      if (!orbitItems || !orbitItems.length) {
        hostEl.innerHTML = '<div class="atlas-mini-caption">暂无直连节点，可点击上方按钮展开关联范围</div>';
        return;
      }
      const viewportW = (typeof window !== "undefined" && Number(window.innerWidth || 0)) || 0;
      const narrow = viewportW > 0 && viewportW < 400;
      const layout = computeMiniConstellationLayout(orbitItems, {
        width: 320,
        height: 192,
        narrow,
      });
      const W = layout.width;
      const H = layout.height;
      const cx = layout.cx;
      const cy = layout.cy;
      const count = layout.nodes.length;
      const items = layout.nodes.map((nd) => nd.item);
      const t = st.tokens;
      const ringStroke = t.isLight ? "rgba(24,34,46,0.10)" : "rgba(226,236,255,0.10)";
      const centerRgb = centerItem.rgb || t.gold;
      const centerFill = "rgb(" + centerRgb[0] + "," + centerRgb[1] + "," + centerRgb[2] + ")";

      const lines = [];
      const nodesSvg = [];
      for (let i = 0; i < count; i += 1) {
        const nd = layout.nodes[i];
        const it = nd.item;
        const rgb = it.rgb || t.accent;
        const fillCss = "rgb(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + ")";
        lines.push(
          '<line x1="' + cx.toFixed(1) + '" y1="' + cy.toFixed(1) + '" x2="' + nd.nx.toFixed(1) + '" y2="' + nd.ny.toFixed(1) +
          '" stroke="' + fillCss + '" stroke-opacity="' + (0.24 + nd.strength * 0.52).toFixed(2) +
          '" stroke-width="' + (0.9 + nd.strength * 0.9).toFixed(2) + '" />'
        );
        const textSvg = nd.hideLabel
          ? ""
          : '<text x="' + nd.lx.toFixed(1) + '" y="' + nd.ly.toFixed(1) + '" text-anchor="' + nd.anchor + '" fill="var(--ins-ink-2)" font-size="9.5">' + esc(nd.label) + "</text>";
        nodesSvg.push(
          '<g class="atlas-mini-node" data-mini-key="' + esc(it.key) + '" data-mini-idx="' + i + '" tabindex="0" role="button" aria-label="' + esc(it.label) + '">' +
            '<circle cx="' + nd.nx.toFixed(1) + '" cy="' + nd.ny.toFixed(1) + '" r="' + nd.r.toFixed(1) + '" fill="' + fillCss + '" fill-opacity="0.92" />' +
            textSvg +
          "</g>"
        );
      }

      const defaultCap = layout.totalCount > count
        ? "点按星点聚焦（展示前 " + count + " / " + layout.totalCount + " 项强关联）"
        : "悬停节点预览关联，点击聚焦对应节点（共 " + count + " 项关联）";
      hostEl.innerHTML =
        '<svg class="atlas-mini-svg" viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="局部关联微图">' +
          '<circle cx="' + cx + '" cy="' + cy + '" r="42" fill="none" stroke="' + ringStroke + '" stroke-width="0.9" stroke-dasharray="2 3" />' +
          '<circle cx="' + cx + '" cy="' + cy + '" r="74" fill="none" stroke="' + ringStroke + '" stroke-width="0.9" />' +
          lines.join("") +
          '<circle cx="' + cx + '" cy="' + cy + '" r="12" fill="' + centerFill + '" fill-opacity="0.18" />' +
          '<circle cx="' + cx + '" cy="' + cy + '" r="6.2" fill="' + centerFill + '" stroke="var(--ins-ink)" stroke-width="1.2" />' +
          nodesSvg.join("") +
        "</svg>" +
        '<div class="atlas-mini-caption" data-mini-caption>' + esc(defaultCap) + "</div>";

      const capEl = hostEl.querySelector("[data-mini-caption]");
      hostEl.querySelectorAll(".atlas-mini-node").forEach((gEl) => {
        const idx = Number(gEl.dataset.miniIdx || 0);
        const item = items[idx];
        if (!item) return;
        const enter = () => {
          if (capEl) capEl.textContent = item.label + (item.meta ? " · " + item.meta : "");
          if (typeof onHoverItem === "function") onHoverItem(item);
        };
        const leave = () => {
          if (capEl) capEl.textContent = defaultCap;
          if (typeof onHoverItem === "function") onHoverItem(null);
        };
        gEl.addEventListener("pointerenter", enter);
        gEl.addEventListener("focus", enter);
        gEl.addEventListener("pointerleave", leave);
        gEl.addEventListener("blur", leave);
        gEl.addEventListener("click", () => { if (typeof onPick === "function") onPick(item); });
        gEl.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            if (typeof onPick === "function") onPick(item);
          }
        });
      });
    }

    async function selectMemoryByIdx(idx, options) {
      const o = options || {};
      if (!(await confirmDiscardDirty())) return;
      clearHoverAndTooltip();
      const vs = st.vectorData;
      if (!vs || idx < 0 || idx >= vs.count) return;
      const cols = vs.columns;
      const mid = cols.id[idx];
      // Unified Top-8 1-hop neighbor source of truth shared by drawer, 3D highlight, 3D silk & HUD labels
      const nbrList = getVectorFocusNeighbors(idx, 8);
      const miniNbrList = getVectorFocusNeighbors(idx, 10);
      st.selected = { kind: "memory", id: mid, index: idx, neighbors: nbrList, hopDepth: st.hopDepth };
      if (st.geoSpotFilter && Array.isArray(st.geoSpotFilter.memoryIds)) {
        const spotPos = st.geoSpotFilter.memoryIds.indexOf(mid);
        if (spotPos >= 0 && spotPos !== st.geoSpotFilter.cursor) {
          st.geoSpotFilter.cursor = spotPos;
          syncGeoSpotHud();
        }
      }
      announce("已选中记忆：" + stripRedundantFactPrefix(cols.lbl[idx] || mid));
      if (st.probeResult && els.probePanel && !els.probePanel.hidden) {
        st.probeReturnOpen = true;
        els.probePanel.hidden = true;
      }

      // Strict transactional order: ① openPeekDrawer -> ② sync3DSelection -> ③ flyToWorld!
      openPeekDrawer(
        truncateAtlasLabel((cols.lbl && cols.lbl[idx]) || mid, 18),
        "记忆记录 · 读取中",
        '<div class="skeleton" style="height:180px;border-radius:var(--mc-radius-sm)"></div>'
      );
      sync3DSelection();
      flyToWorld(cols.x[idx], cols.y[idx], Math.max(st.cam.zoom, 2.8), {
        wz: cols.z[idx],
        clusterId: cols.c ? cols.c[idx] : undefined,
        savePrev: true,
        drawerOffset: true,
        preserveAngles: true,
        instant: Boolean(o.instant),
      });
      markDirty();

      const selectTicket = vectorSelectGuard.next();
      try {
        const res = await host.apiGet("/memory?id=" + encodeURIComponent(mid), { signal: selectTicket.signal });
        if (st.disposed || !vectorSelectGuard.isCurrent(selectTicket) || !st.selected || st.selected.id !== mid) return;
        const mem = res && res.memory ? res.memory : res;
        if (!mem) return;
        renderMemoryPeekDrawer(mem, nbrList, idx, miniNbrList);
      } catch (err) {
        if (st.disposed || isAbortError(err) || !vectorSelectGuard.isCurrent(selectTicket)) return;
        openPeekDrawer(truncateAtlasLabel(mid, 18), "记忆记录", '<p class="section-note">读取详情失败：' + esc(err.message) + "</p>");
      }
    }

    function renderMemoryPeekDrawer(mem, nbrIndices, selfIdx, miniNbrIndices) {
      const isPinned = String(mem.durability || "") === "pinned";
      const scope = String(mem.scope || "unknown");
      const scopeZh = SCOPE_LABELS[scope] || scope;
      const mtype = String(mem.memory_type || "fact");
      const mtypeZh = translateMemoryType(mtype, host.TYPE_LABEL);
      const durZh = DURABILITY_LABELS[mem.durability] || "普通记忆";
      const impScore = clamp(Number(mem.importance || 0.5), 0, 1);
      const impOutOf10 = (impScore * 10).toFixed(1);
      const confVal = Number.isFinite(Number(mem.confidence)) ? Math.round(clamp(Number(mem.confidence), 0, 1) * 100) : null;
      const tags = Array.isArray(mem.tags) ? mem.tags.filter((tg) => tg && !/^[a-z0-9_]+$/i.test(String(tg).trim())) : [];
      const durOpts = ["pinned", "durable", "normal", "short", "ephemeral"]
        .map((k) => '<option value="' + k + '"' + (mem.durability === k ? " selected" : "") + ">" + esc(DURABILITY_LABELS[k] || k) + "</option>")
        .join("");
      const visOpts = Object.keys(host.VISIBILITY_LABEL || { private_pair: "私聊", group_public: "群聊公开", internal: "内部" })
        .map((k) => '<option value="' + esc(k) + '"' + (mem.visibility === k ? " selected" : "") + ">" + esc((host.VISIBILITY_LABEL && host.VISIBILITY_LABEL[k]) || k) + "</option>")
        .join("");
      const lifeOpts = Object.keys(host.LIFECYCLE_LABEL || { stable_memory: "稳定", recent: "近期", archived: "归档" })
        .map((k) => '<option value="' + esc(k) + '"' + (mem.lifecycle === k ? " selected" : "") + ">" + esc((host.LIFECYCLE_LABEL && host.LIFECYCLE_LABEL[k]) || k) + "</option>")
        .join("");

      const vs = st.vectorData;
      const cols = (vs && vs.columns) || {};
      const vIdx = Number.isFinite(selfIdx) ? selfIdx : st.vectorIdToIdx.get(mem.id);
      let clusterLabel = "未分组";
      if (vs && Array.isArray(vs.clusters) && vIdx !== undefined && cols.c) {
        const cl = vs.clusters.find((c) => c.id === cols.c[vIdx]);
        if (cl && cl.label) clusterLabel = cl.label;
      }

      const rawContent = String(mem.content || "（空）").trim();
      const cleanSummary = stripRedundantFactPrefix(mem.canonical_summary || "");
      const showSeparateSummary = Boolean(cleanSummary && cleanSummary !== stripRedundantFactPrefix(rawContent));
      const conciseTitle = cleanSummary
        ? truncateAtlasLabel(cleanSummary, 20)
        : truncateAtlasLabel(rawContent, 18) || ("记忆 #" + String(mem.id || "").slice(-6));

      const relatedItems = (nbrIndices || []).slice(0, 6).map((nIdx) => {
        const lbl = stripRedundantFactPrefix((cols.lbl && cols.lbl[nIdx]) || (cols.id && cols.id[nIdx]) || "");
        const simPct = vIdx !== undefined ? vectorPairSimilarityPct(vIdx, nIdx) : 72;
        const nRgb = vectorPointColor(nIdx);
        const nScope = (vs && vs.scope_dict && cols.s ? SCOPE_LABELS[vs.scope_dict[cols.s[nIdx]]] : "") || "";
        const nDate = formatShortDateCompact("", cols.ts ? cols.ts[nIdx] : 0);
        return { nIdx, lbl, simPct, nRgb, meta: [nScope, nDate].filter(Boolean).join(" · ") || "相近记忆" };
      }).filter((x) => x.lbl);

      const relatedHtml = relatedItems
        .map((it) =>
          '<button class="atlas-ins-nbr" type="button" data-atlas-fly-mem="' + it.nIdx + '" data-mini-match="m:' + it.nIdx + '">' +
            '<div class="atlas-ins-nbr-top">' +
              '<span class="atlas-ins-nbr-meta"><span class="atlas-ins-nbr-dot" style="--nbr-dot:rgb(' + it.nRgb[0] + "," + it.nRgb[1] + "," + it.nRgb[2] + ')"></span><span>' + esc(it.meta) + "</span></span>" +
              '<span class="atlas-ins-nbr-score">' + it.simPct + "%</span>" +
            "</div>" +
            '<div class="atlas-ins-nbr-bar"><div class="atlas-ins-nbr-fill" style="width:' + it.simPct + '%"></div></div>' +
            '<div class="atlas-ins-nbr-text">' + esc(it.lbl) + "</div>" +
          "</button>"
        )
        .join("");

      const timeStr = typeof host.fmtTime === "function" ? host.fmtTime(mem.occurred_at || mem.created_at) : (mem.occurred_at || "-");
      const metaTiles = [
        ["来源场景", scopeZh],
        ["记忆类型", mtypeZh],
        ["发生时间", timeStr || "未知"],
        ["所属主题组", clusterLabel],
        ["重要度" + (confVal !== null ? " / 置信度" : ""), impOutOf10 + " / 10" + (confVal !== null ? " · " + confVal + "%" : "")],
      ];
      if (mem.subject && mem.subject.name) metaTiles.push(["关联人物", mem.subject.name]);
      else if (mem.owner_bot_id) metaTiles.push(["归属角色", String(mem.owner_bot_id)]);
      const memMeta = mem.metadata && typeof mem.metadata === "object" ? mem.metadata : {};
      const memGeoPlaceId = String(mem.geo_place_id || memMeta.geo_place_id || memMeta.place_id || "").trim();
      const memGeoPlaceName = String(mem.geo_place_name || memMeta.geo_place_name || memMeta.place_name || "").trim();
      const memGeoCity = String(mem.geo_city || memMeta.geo_city || "").trim();
      const memGeoLabel = memGeoPlaceName || memGeoCity || "";
      if (memGeoLabel) metaTiles.push(["关联地点", memGeoLabel]);
      const mapJumpBtnHtml =
        memGeoPlaceId || memGeoPlaceName || memGeoCity
          ? '<button class="btn is-sm" type="button" id="atlasJumpMapBtn" title="在陪伴地图中查看此地点">' + atlasIcon("mapPin", "is-xs") + "<span>地图定位</span></button>"
          : "";

      const probeBackBar =
        st.probeResult && Array.isArray(st.probeResult.hits) && st.probeResult.hits.length
          ? '<button class="atlas-probe-back-bar" type="button" id="atlasBackToProbeBtn">' +
              '<span class="atlas-probe-back-arrow" aria-hidden="true">←</span>' +
              "<span>返回检索结果（" + st.probeResult.hits.length + "）</span>" +
              '<span class="atlas-probe-back-q">“' + esc(st.probeResult.query || "") + "”</span>" +
            "</button>"
          : "";

      const matchedProbeHit =
        st.probeResult && Array.isArray(st.probeResult.hits)
          ? st.probeResult.hits.find((h) => h && h.memory_id === mem.id)
          : null;
      const probeRouteHtml = matchedProbeHit ? renderProbeRouteChipsHtml(matchedProbeHit) : "";

      const statusStripHtml =
        '<div class="atlas-ins-status-strip">' +
          '<span class="atlas-ins-pill ' + (isPinned ? "is-gold" : "is-accent") + '"><span class="atlas-ins-dot" aria-hidden="true"></span><span>' + (isPinned ? "刻骨置顶" : esc(durZh)) + "</span></span>" +
          '<span class="atlas-ins-pill">重要度 ' + esc(impOutOf10) + "/10</span>" +
          (confVal !== null ? '<span class="atlas-ins-pill">置信度 ' + confVal + "%</span>" : "") +
        "</div>" +
        probeRouteHtml;

      const cleanEvidencePreview = sanitizeEvidencePreviewText(mem.evidence_preview);
      const html =
        probeBackBar +
        statusStripHtml +
        '<div class="atlas-drawer-actions-row">' +
          '<button class="btn is-sm ' + (isPinned ? "is-primary" : "") + '" type="button" id="atlasQuickPinBtn">' + atlasIcon(isPinned ? "pinFilled" : "pin") + "<span>" + (isPinned ? "已刻骨置顶" : "刻骨置顶") + "</span></button>" +
          '<button class="btn is-sm" type="button" id="atlasJumpEgoBtn">' + atlasIcon("network") + "<span>关系脉络</span></button>" +
          '<button class="btn is-sm" type="button" id="atlasJumpMicroBtn">' + atlasIcon("lens") + "<span>显微镜</span></button>" +
          mapJumpBtnHtml +
        "</div>" +
        '<div class="drawer-section"><h4>记忆内容</h4><div class="drawer-content">' + esc(rawContent) + "</div>" +
          (tags.length ? '<div class="atlas-ins-tags">' + tags.map((tg) => '<span class="atlas-ins-tag">#' + esc(tg) + "</span>").join("") + "</div>" : "") +
        "</div>" +
        (showSeparateSummary ? '<div class="drawer-section"><h4>凝练摘要</h4><div class="drawer-content">' + esc(cleanSummary) + "</div></div>" : "") +
        (cleanEvidencePreview
          ? '<div class="drawer-section"><h4>证据原文</h4><div class="atlas-ins-quote">' + esc(cleanEvidencePreview) + "</div></div>"
          : "") +
        '<div class="drawer-section">' +
          '<div class="atlas-mini-card">' +
            '<div class="atlas-mini-card-head">' +
              '<span class="atlas-mini-card-title">' + atlasIcon("reticle") + "<span>局部关联</span></span>" +
              '<button class="atlas-mini-card-btn" type="button" id="atlasMiniLocateBtn">在图谱中定位 ›</button>' +
            "</div>" +
            '<div class="atlas-mini-graph-wrap" id="atlasMiniGraphHost"></div>' +
          "</div>" +
        "</div>" +
        '<div class="drawer-section"><h4>记忆档案</h4><div class="atlas-ins-meta-grid">' +
          metaTiles.map(([k, v]) => '<div class="atlas-ins-meta-tile"><span class="atlas-ins-meta-k">' + esc(k) + '</span><span class="atlas-ins-meta-v" title="' + esc(v) + '">' + esc(v) + "</span></div>").join("") +
        "</div></div>" +
        (relatedHtml
          ? '<div class="drawer-section"><h4>语义近邻（' + relatedItems.length + '）</h4><div class="atlas-ins-nbr-list">' + relatedHtml + "</div></div>"
          : "") +
        '<div class="drawer-section"><h4>原地编辑</h4>' +
          '<div class="config-form">' +
            '<label class="field"><span>内容</span><textarea id="atlasEditContent" rows="4">' + esc(mem.content || "") + "</textarea></label>" +
            '<label class="field is-inline"><span>留存级别</span><select id="atlasEditDur">' + durOpts + "</select></label>" +
            '<label class="field is-inline"><span>重要度</span><input id="atlasEditImp" type="number" step="0.05" min="0" max="1" value="' + esc(impScore.toFixed(2)) + '" /></label>' +
            '<label class="field is-inline"><span>可见性</span><select id="atlasEditVis">' + visOpts + "</select></label>" +
            '<label class="field is-inline"><span>生命周期</span><select id="atlasEditLife">' + lifeOpts + "</select></label>" +
            '<div class="pill-row" style="justify-content:flex-end;margin-top:6px">' +
              '<button class="btn is-sm" type="button" id="atlasArchiveMemBtn">归档</button>' +
              '<button class="btn is-sm is-danger" type="button" id="atlasDeleteMemBtn">删除</button>' +
              '<button class="btn is-sm is-primary" type="button" id="atlasSaveMemBtn">保存修改</button>' +
            "</div>" +
          "</div>" +
        "</div>";

      openPeekDrawer(conciseTitle, "记忆记录 · " + scopeZh, html);
      bindMemoryPeekDrawerActions(mem);

      // Immediately populate interactive radial constellation SVG from Top 10 semantic neighbors (0 flicker!)
      const miniHost = document.getElementById("atlasMiniGraphHost");
      const miniList = (miniNbrIndices || nbrIndices || []).slice(0, 10);
      const orbitItems = miniList.map((nIdx) => {
        const sim = vIdx !== undefined ? vectorPairSimilarityPct(vIdx, nIdx) : 70;
        return {
          key: "m:" + nIdx,
          idx: nIdx,
          label: stripRedundantFactPrefix((cols.lbl && cols.lbl[nIdx]) || (cols.id && cols.id[nIdx]) || ""),
          meta: "语义相似度 " + sim + "%",
          strength: sim / 100,
          rgb: vectorPointColor(nIdx),
        };
      }).filter((x) => x.label);

      renderInteractiveMiniSvg(
        miniHost,
        { label: conciseTitle, rgb: vIdx !== undefined ? vectorPointColor(vIdx) : st.tokens.gold },
        orbitItems,
        (item) => selectMemoryByIdx(item.idx),
        (item) => {
          if (item && cols.id && cols.id[item.idx]) {
            st.hovered = { kind: "memory", id: cols.id[item.idx], index: item.idx, sx: 0, sy: 0 };
          } else if (st.hovered && st.hovered.kind === "memory") {
            st.hovered = null;
          }
          markDirty();
        }
      );

      const locateBtn = document.getElementById("atlasMiniLocateBtn");
      if (locateBtn) {
        locateBtn.addEventListener("click", () => {
          openEgoSubgraph({ memory_id: mem.id, label: truncateAtlasLabel(mem.content || mem.id, 14) });
        });
      }
    }

    function bindMemoryPeekDrawerActions(mem) {
      const body = document.getElementById("drawerBody");
      if (!body) return;
      const backProbeBtn = body.querySelector("#atlasBackToProbeBtn");
      if (backProbeBtn) {
        backProbeBtn.addEventListener("click", async () => {
          st.probeReturnOpen = true;
          await closePeekDrawer(false);
        });
      }
      ["#atlasEditContent", "#atlasEditDur", "#atlasEditImp", "#atlasEditVis", "#atlasEditLife"].forEach((sel) => {
        const input = body.querySelector(sel);
        if (input) input.addEventListener("input", () => { st.drawerDirty = true; });
      });

      const cols = (st.vectorData && st.vectorData.columns) || {};
      body.querySelectorAll("[data-atlas-fly-mem]").forEach((btn) => {
        const nIdx = Number(btn.dataset.atlasFlyMem);
        const matchKey = btn.dataset.miniMatch || "";
        btn.addEventListener("pointerenter", () => {
          const svgG = matchKey ? body.querySelector('.atlas-mini-node[data-mini-key="' + matchKey + '"]') : null;
          if (svgG) svgG.classList.add("is-lit");
          if (Number.isFinite(nIdx) && cols.id && cols.id[nIdx]) {
            st.hovered = { kind: "memory", id: cols.id[nIdx], index: nIdx, sx: 0, sy: 0 };
            markDirty();
          }
        });
        btn.addEventListener("pointerleave", () => {
          const svgG = matchKey ? body.querySelector('.atlas-mini-node[data-mini-key="' + matchKey + '"]') : null;
          if (svgG) svgG.classList.remove("is-lit");
          if (st.hovered && st.hovered.kind === "memory") {
            st.hovered = null;
            markDirty();
          }
        });
        btn.addEventListener("click", () => {
          if (Number.isFinite(nIdx)) selectMemoryByIdx(nIdx);
        });
      });

      const jumpMapBtn = body.querySelector("#atlasJumpMapBtn");
      if (jumpMapBtn) {
        jumpMapBtn.addEventListener("click", () => {
          const metaObj = mem.metadata && typeof mem.metadata === "object" ? mem.metadata : {};
          navigateToCompanionMap(
            {
              geoPlaceId: String(mem.geo_place_id || metaObj.geo_place_id || metaObj.place_id || "").trim(),
              placeName: String(mem.geo_place_name || metaObj.geo_place_name || metaObj.place_name || mem.geo_city || metaObj.geo_city || "").trim(),
              memoryId: String(mem.id || "").trim(),
              worldId: String(mem.geo_world_id || metaObj.geo_world_id || metaObj.world_id || "").trim(),
            },
            {
              win: typeof window !== "undefined" ? window : null,
              onToast: typeof host.toast === "function" ? host.toast : null,
            }
          );
        });
      }

      const pinBtn = body.querySelector("#atlasQuickPinBtn");
      if (pinBtn) {
        pinBtn.addEventListener("click", async () => {
          const nextDur = mem.durability === "pinned" ? "durable" : "pinned";
          try {
            await host.apiPost("/memory/update", { id: mem.id, durability: nextDur });
            if (typeof host.invalidatePool === "function") host.invalidatePool();
            st.drawerDirty = false;
            host.toast(nextDur === "pinned" ? "已设为刻骨置顶" : "已取消刻骨置顶", "ok");
            await reloadActiveData({ silent: true, force: true });
            const idx = st.vectorIdToIdx.get(mem.id);
            if (idx !== undefined) await selectMemoryByIdx(idx, { instant: true });
          } catch (err) {
            host.toast("更新失败：" + err.message, "error");
          }
        });
      }

      const saveBtn = body.querySelector("#atlasSaveMemBtn");
      if (saveBtn) {
        saveBtn.addEventListener("click", async () => {
          const payload = {
            id: mem.id,
            content: body.querySelector("#atlasEditContent").value,
            durability: body.querySelector("#atlasEditDur").value,
            importance: Number(body.querySelector("#atlasEditImp").value),
            visibility: body.querySelector("#atlasEditVis").value,
            lifecycle: body.querySelector("#atlasEditLife").value,
          };
          try {
            await host.apiPost("/memory/update", payload);
            if (typeof host.invalidatePool === "function") host.invalidatePool();
            st.drawerDirty = false;
            host.toast("记忆已保存", "ok");
            await reloadActiveData({ silent: true, force: true });
          } catch (err) {
            host.toast("保存失败：" + err.message, "error");
          }
        });
      }

      const archBtn = body.querySelector("#atlasArchiveMemBtn");
      if (archBtn) {
        archBtn.addEventListener("click", async () => {
          const ok = await host.showInlineConfirmation("归档记忆", "归档后这条记忆不会在日常召回中出现，可随时在筛选中查看。", "归档");
          if (!ok) return;
          try {
            await host.apiPost("/memory/update", { id: mem.id, lifecycle: "archived" });
            if (typeof host.invalidatePool === "function") host.invalidatePool();
            st.drawerDirty = false;
            host.toast("已归档", "ok");
            await closePeekDrawer(false);
            await reloadActiveData({ silent: true, force: true });
          } catch (err) {
            host.toast("归档失败：" + err.message, "error");
          }
        });
      }

      const delBtn = body.querySelector("#atlasDeleteMemBtn");
      if (delBtn) {
        delBtn.addEventListener("click", async () => {
          const ok = await host.showInlineConfirmation("删除记忆", "确定永久删除这条记忆？该操作不可撤销。", "删除");
          if (!ok) return;
          try {
            await host.apiPost("/memory/delete", { id: mem.id });
            if (typeof host.invalidatePool === "function") host.invalidatePool();
            st.drawerDirty = false;
            host.toast("记忆已删除", "ok");
            await closePeekDrawer(true);
            await reloadActiveData({ silent: true, force: true });
          } catch (err) {
            host.toast("删除失败：" + err.message, "error");
          }
        });
      }

      const egoBtn = body.querySelector("#atlasJumpEgoBtn");
      if (egoBtn) {
        egoBtn.addEventListener("click", () => {
          openEgoSubgraph({ memory_id: mem.id, label: stripRedundantFactPrefix(mem.content || mem.id).slice(0, 18) });
        });
      }

      const microBtn = body.querySelector("#atlasJumpMicroBtn");
      if (microBtn) {
        microBtn.addEventListener("click", async () => {
          if (!(await confirmDiscardDirty())) return;
          await openInMicroscope(extractAtlasMemoryMicroContext(mem));
        });
      }
    }

    async function openInMicroscope(handoff) {
      const h = handoff && typeof handoff === "object" ? handoff : {};
      const cleanScope = h.scope === "private" || h.scope === "group" ? h.scope : "all";
      const payload = {
        query: String(h.query || "").trim(),
        scope: cleanScope,
        user_id: String(h.user_id || h.userId || "").trim(),
        userId: String(h.user_id || h.userId || "").trim(),
        group_id: String(h.group_id || h.groupId || "").trim(),
        groupId: String(h.group_id || h.groupId || "").trim(),
        bot_id: String(h.bot_id || h.owner_bot_id || h.botId || "").trim(),
        owner_bot_id: String(h.bot_id || h.owner_bot_id || h.botId || "").trim(),
        botId: String(h.bot_id || h.owner_bot_id || h.botId || "").trim(),
        persona_id: String(h.persona_id || h.personaId || "").trim(),
        personaId: String(h.persona_id || h.personaId || "").trim(),
        focus_memory_id: String(h.focus_memory_id || h.focusMemoryId || "").trim(),
        auto_run: h.auto_run !== false,
      };
      await closePeekDrawer(false);
      if (typeof host.openMicroscopeWithContext === "function") {
        await host.openMicroscopeWithContext(payload);
        return;
      }
      if (typeof root !== "undefined" && root && typeof root.MemoryMicroscopeHandoff === "function") {
        await root.MemoryMicroscopeHandoff(payload);
        return;
      }
      if (host.microState) {
        host.microState.query = payload.query;
        host.microState.scope = payload.scope;
        host.microState.userId = payload.user_id;
        host.microState.groupId = payload.group_id;
        if (payload.bot_id) host.microState.botId = payload.bot_id;
        if (payload.persona_id) host.microState.personaId = payload.persona_id;
        if (payload.focus_memory_id) host.microState.focusMemoryId = payload.focus_memory_id;
      }
      if (typeof host.go === "function") host.go("microscope", { handoff: payload });
    }

    async function hydrateMiniEgoPreview(queryStr) {
      const box = document.getElementById("atlasMiniGraphHost");
      if (!box || typeof host.apiGet !== "function") return;
      const ticket = miniEgoGuard.next();
      try {
        const ego = await host.apiGet(
          "/atlas/ego?" + queryStr + "&hops=1&max_nodes=18&max_edges=24",
          { signal: ticket.signal }
        );
        if (st.disposed || !miniEgoGuard.isCurrent(ticket)) return;
        const liveBox = document.getElementById("atlasMiniGraphHost");
        if (!liveBox) return;
        const nodes = (ego && ego.nodes) || [];
        const edges = (ego && ego.edges) || [];
        if (!nodes.length) {
          liveBox.innerHTML = '<span class="section-note">这条记录暂无直接知识图谱连边</span>';
          return;
        }
        const centerIds = new Set(ego.center_ids || []);
        const centerNode = nodes.find((n) => centerIds.has(n.id)) || nodes[0];
        const orbitNodes = nodes.filter((n) => n !== centerNode).map((n) => ({
          key: "ego:" + n.id,
          label: n.label || n.id,
          strength: 0.65,
          rgb: st.tokens.accent,
        }));
        renderInteractiveMiniSvg(
          liveBox,
          { label: (centerNode && centerNode.label) || "", rgb: st.tokens.gold },
          orbitNodes
        );
      } catch (err) {
        if (st.disposed || isAbortError(err) || !miniEgoGuard.isCurrent(ticket)) return;
        const liveBox = document.getElementById("atlasMiniGraphHost");
        if (liveBox) liveBox.innerHTML = '<span class="section-note">迷你关联图暂不可用</span>';
      }
    }

    async function selectGraphNode(node) {
      if (!node || !(await confirmDiscardDirty())) return;
      clearHoverAndTooltip();
      st.selected = { kind: "node", id: node.id, data: node, hopDepth: st.hopDepth };
      announce("已选中节点：" + (node.full_label || node.label || node.id));

      const meta = NODE_TYPE_META[node.node_type] || NODE_TYPE_META.topic;
      const scopeZh = SCOPE_LABELS[node.scope] || node.scope || "通用";
      const confPct = Math.round(clamp(Number(node.confidence || 0.5), 0, 1) * 100);
      const edges = (st.graphData && st.graphData.edges) || [];
      const edgeWeightByNbr = new Map();
      const edgeRelByNbr = new Map();
      for (let i = 0; i < edges.length; i += 1) {
        const e = edges[i];
        const other = e.source === node.id ? e.target : e.target === node.id ? e.source : "";
        if (!other) continue;
        const w = Number(e.weight || 1);
        if (w > (edgeWeightByNbr.get(other) || 0)) {
          edgeWeightByNbr.set(other, w);
          edgeRelByNbr.set(other, e.relation_label || e.relation_type || "");
        }
      }

      const nbrRanked = Array.from(st.graphAdj.get(node.id) || [])
        .map((nid) => st.graphNodeMap.get(nid))
        .filter(Boolean)
        .sort((a, b) => {
          const sa = (edgeWeightByNbr.get(a.id) || 1) * 4 + (a.person_weight || 0) * 0.15 + (a.degree || 0) * 0.4;
          const sb = (edgeWeightByNbr.get(b.id) || 1) * 4 + (b.person_weight || 0) * 0.15 + (b.degree || 0) * 0.4;
          return sb - sa;
        });

      const maxDeg = nbrRanked.reduce((m, nb) => Math.max(m, Number(nb.degree || 1)), 1);
      const nbrHtml = nbrRanked
        .slice(0, 16)
        .map((nb) => {
          const nRgb = graphNodeColor(nb);
          const nMeta = NODE_TYPE_META[nb.node_type] || NODE_TYPE_META.topic;
          const relLbl = edgeRelByNbr.get(nb.id) || nMeta.label;
          const barPct = clamp(Math.round(((nb.degree || 1) / maxDeg) * 100), 16, 100);
          return (
            '<button class="atlas-ins-nbr" type="button" data-atlas-fly-node="' + esc(nb.id) + '" data-mini-match="g:' + esc(nb.id) + '">' +
              '<div class="atlas-ins-nbr-top">' +
                '<span class="atlas-ins-nbr-meta"><span class="atlas-ins-nbr-dot" style="--nbr-dot:rgb(' + nRgb[0] + "," + nRgb[1] + "," + nRgb[2] + ')"></span><span>' + esc(nMeta.label) + (relLbl && relLbl !== nMeta.label ? " · " + esc(relLbl) : "") + "</span></span>" +
                '<span class="atlas-ins-nbr-score">关联 ' + esc(nb.degree || 0) + "</span>" +
              "</div>" +
              '<div class="atlas-ins-nbr-bar"><div class="atlas-ins-nbr-fill" style="width:' + barPct + '%"></div></div>' +
              '<div class="atlas-ins-nbr-text">' + esc(nb.full_label || nb.label) + "</div>" +
            "</button>"
          );
        })
        .join("");

      const isPerson = node.node_type === "person" && (node.node_key || node.label);
      const initW = clamp(Number(node.person_weight || 0), 0, 100);
      let personBlock = "";
      if (isPerson) {
        const targetUid = String(node.node_key || node.id || "").trim();
        const peopleDest =
          typeof host.peopleHref === "function"
            ? host.peopleHref(targetUid ? { user_id: targetUid } : undefined)
            : targetUid
              ? "./people.html?user_id=" + encodeURIComponent(targetUid)
              : "./people.html";
        personBlock =
          '<div class="drawer-section" id="atlasPersonCardSlot"><h4>人物分量</h4>' +
            '<div class="atlas-ins-weight-card">' +
              '<div class="atlas-ins-weight-head">' +
                '<span>当前分量<span id="atlasPersonBandSlot">' + (node.band_label ? " · " + esc(node.band_label) : "") + "</span></span>" +
                '<span class="atlas-ins-weight-num" id="atlasPersonWeightVal">' + esc(initW) + "</span>" +
              "</div>" +
              '<input class="atlas-ins-range" id="atlasPersonWeightRange" type="range" min="0" max="100" step="1" value="' + esc(initW) + '" style="--slider-pct:' + initW + '%" />' +
              '<div class="pill-row">' +
                '<button class="btn is-sm is-primary" type="button" id="atlasSaveWeightBtn">保存分量调整</button>' +
                '<a class="btn is-sm" href="' + esc(peopleDest) + '">去「她记得的人」↗</a>' +
              "</div>" +
            "</div>" +
          "</div>";
      }

      const statusStrip =
        '<div class="atlas-ins-status-strip">' +
          '<span class="atlas-ins-pill is-accent"><span class="atlas-ins-dot" aria-hidden="true"></span><span>' + esc(meta.label) + "</span></span>" +
          '<span class="atlas-ins-pill">关联度 ' + esc(node.degree || 0) + "</span>" +
          '<span class="atlas-ins-pill">置信度 ' + confPct + "%</span>" +
          (isPerson && initW > 0 ? '<span class="atlas-ins-pill is-gold" id="atlasPersonWeightPill">分量 ' + esc(initW) + "</span>" : "") +
        "</div>";

      const metaTiles = [
        ["节点类型", meta.label],
        ["来源场景", scopeZh],
        ["关联度", String(node.degree || 0)],
        ["置信度", confPct + "%"],
      ];

      const html =
        statusStrip +
        '<div class="atlas-drawer-actions-row">' +
          '<button class="btn is-sm is-primary" type="button" id="atlasExpandEgo1Btn">' + atlasIcon("network") + "<span>只看直连关系</span></button>" +
          '<button class="btn is-sm" type="button" id="atlasExpandEgo2Btn">' + atlasIcon("layers") + "<span>展开 2 层</span></button>" +
          (node.node_type === "memory" && node.node_key ? '<button class="btn is-sm" type="button" id="atlasOpenMemDetailBtn">' + atlasIcon("doc") + "<span>查看完整记忆</span></button>" : "") +
        "</div>" +
        '<div class="drawer-section">' +
          '<div class="atlas-mini-card">' +
            '<div class="atlas-mini-card-head">' +
              '<span class="atlas-mini-card-title">' + atlasIcon("reticle") + "<span>局部关联</span></span>" +
              '<button class="atlas-mini-card-btn" type="button" id="atlasMiniEgoBtn">只看直连关系 ›</button>' +
            "</div>" +
            '<div class="atlas-mini-graph-wrap" id="atlasMiniGraphHost"></div>' +
          "</div>" +
        "</div>" +
        '<div class="drawer-section"><h4>节点档案</h4><div class="atlas-ins-meta-grid">' +
          metaTiles.map(([k, v]) => '<div class="atlas-ins-meta-tile"><span class="atlas-ins-meta-k">' + esc(k) + '</span><span class="atlas-ins-meta-v">' + esc(v) + "</span></div>").join("") +
        "</div></div>" +
        personBlock +
        '<div class="drawer-section"><h4>主要关联节点（' + nbrRanked.length + '）</h4>' +
          (nbrHtml ? '<div class="atlas-ins-nbr-list">' + nbrHtml + "</div>" : '<p class="section-note">当前视图内暂无直连节点，可点击上方展开关系。</p>') +
        "</div>";

      // Strict transactional order: ① openPeekDrawer -> ② sync3DSelection -> ③ flyToWorld!
      openPeekDrawer(node.full_label || node.label || node.id, meta.label + " · " + scopeZh, html);
      sync3DSelection();
      flyToWorld(node.x || 0, node.y || 0, Math.max(st.cam.zoom, 2.3), {
        wz: node.z || 0,
        savePrev: true,
        drawerOffset: true,
        preserveAngles: true,
      });
      markDirty();

      const body = document.getElementById("drawerBody");
      if (!body) return;
      const e1 = body.querySelector("#atlasExpandEgo1Btn");
      const e2 = body.querySelector("#atlasExpandEgo2Btn");
      const miniEgoBtn = body.querySelector("#atlasMiniEgoBtn");
      const open1 = () => openEgoSubgraph({ node_id: node.id, person_id: isPerson ? (node._resolvedUserId || node.node_key) : "", hops: 1, label: node.label });
      if (e1) e1.addEventListener("click", open1);
      if (miniEgoBtn) miniEgoBtn.addEventListener("click", open1);
      if (e2) e2.addEventListener("click", () => openEgoSubgraph({ node_id: node.id, person_id: isPerson ? (node._resolvedUserId || node.node_key) : "", hops: 2, label: node.label }));

      // Populate interactive radial mini-constellation SVG immediately from Top 12 strongest neighbors!
      const miniHost = body.querySelector("#atlasMiniGraphHost");
      const orbitItems = nbrRanked.slice(0, 12).map((nb) => ({
        key: "g:" + nb.id,
        node: nb,
        label: nb.full_label || nb.label || nb.id,
        meta: (edgeRelByNbr.get(nb.id) || (NODE_TYPE_META[nb.node_type] || {}).label || "关联") + " · 关联 " + (nb.degree || 0),
        strength: clamp((nb.degree || 1) / maxDeg, 0.3, 1.0),
        rgb: graphNodeColor(nb),
      }));
      renderInteractiveMiniSvg(
        miniHost,
        { label: node.label || node.id, rgb: graphNodeColor(node) },
        orbitItems,
        (item) => { if (item && item.node) selectGraphNode(item.node); },
        (item) => {
          if (item && item.node) st.hovered = { kind: "node", id: item.node.id, data: item.node, sx: 0, sy: 0 };
          else if (st.hovered && st.hovered.kind === "node") st.hovered = null;
          markDirty();
        }
      );

      const openMemBtn = body.querySelector("#atlasOpenMemDetailBtn");
      if (openMemBtn && typeof host.openMemory === "function") {
        openMemBtn.addEventListener("click", () => host.openMemory(node.node_key));
      }

      body.querySelectorAll("[data-atlas-fly-node]").forEach((btn) => {
        const targetId = btn.dataset.atlasFlyNode;
        const matchKey = btn.dataset.miniMatch || "";
        btn.addEventListener("pointerenter", () => {
          const svgG = matchKey ? body.querySelector('.atlas-mini-node[data-mini-key="' + matchKey + '"]') : null;
          if (svgG) svgG.classList.add("is-lit");
          const target = st.graphNodeMap.get(targetId);
          if (target) {
            st.hovered = { kind: "node", id: target.id, data: target, sx: 0, sy: 0 };
            markDirty();
          }
        });
        btn.addEventListener("pointerleave", () => {
          const svgG = matchKey ? body.querySelector('.atlas-mini-node[data-mini-key="' + matchKey + '"]') : null;
          if (svgG) svgG.classList.remove("is-lit");
          if (st.hovered && st.hovered.kind === "node") {
            st.hovered = null;
            markDirty();
          }
        });
        btn.addEventListener("click", () => {
          const target = st.graphNodeMap.get(targetId);
          if (target) selectGraphNode(target);
        });
      });

      if (isPerson) {
        const range = body.querySelector("#atlasPersonWeightRange");
        const valEl = body.querySelector("#atlasPersonWeightVal");
        const bandSlot = body.querySelector("#atlasPersonBandSlot");
        const saveBtn = body.querySelector("#atlasSaveWeightBtn");
        const syncSlider = (wNum, bandText) => {
          const wClamped = clamp(Math.round(Number(wNum || 0)), 0, 100);
          if (range) {
            range.value = String(wClamped);
            range.style.setProperty("--slider-pct", wClamped + "%");
          }
          if (valEl) valEl.textContent = String(wClamped);
          if (bandSlot && bandText) bandSlot.textContent = " · " + bandText;
        };
        if (range && valEl) {
          range.addEventListener("input", () => {
            syncSlider(range.value);
            st.drawerDirty = true;
          });
        }

        // Hydrate real saved weight from /person or /people so cached 0 nodes always show true saved person weight!
        const rawKey = String(node.node_key || "").replace(/^(?:user|person|rel:person):/i, "").trim();
        let resolvedUserId = rawKey || String(node.node_key || "");
        if (typeof host.apiGet === "function") {
          const pwTicket = personWeightGuard.next();
          (async () => {
            try {
              let found = null;
              if (rawKey) {
                try {
                  const pRes = await host.apiGet("/person?user_id=" + encodeURIComponent(rawKey), { signal: pwTicket.signal });
                  if (st.disposed || !personWeightGuard.isCurrent(pwTicket)) return;
                  const card = (pRes && (pRes.person || pRes.card || pRes)) || null;
                  if (card && Number.isFinite(Number(card.weight))) found = card;
                } catch (_) { /* try /people search fallback */ }
              }
              if ((!found || Number(found.weight || 0) === 0) && (node.full_label || node.label)) {
                if (st.disposed || !personWeightGuard.isCurrent(pwTicket)) return;
                const qName = String(node.full_label || node.label || "").trim();
                const listRes = await host.apiGet("/people?q=" + encodeURIComponent(qName) + "&limit=8", { signal: pwTicket.signal });
                if (st.disposed || !personWeightGuard.isCurrent(pwTicket)) return;
                const items = (listRes && (listRes.people || listRes.items || listRes.cards)) || [];
                const hit = items.find((it) =>
                  String(it.user_id || "") === rawKey ||
                  String(it.display_name || it.name || "").trim() === qName
                ) || items[0];
                if (hit && Number.isFinite(Number(hit.weight))) found = hit;
              }
              if (found && !st.disposed && personWeightGuard.isCurrent(pwTicket) && st.selected && st.selected.id === node.id && !st.drawerDirty) {
                const realW = clamp(Math.round(Number(found.weight || 0)), 0, 100);
                const realBand = String(found.band_label || found.band || node.band_label || "");
                if (found.user_id) {
                  resolvedUserId = String(found.user_id);
                  node._resolvedUserId = resolvedUserId;
                }
                node.person_weight = realW;
                if (realBand) node.band_label = realBand;
                syncSlider(realW, realBand);
              }
            } catch (_) { /* ignore hydration error silently */ }
          })();
        }

        if (saveBtn && range) {
          saveBtn.addEventListener("click", async () => {
            const wVal = Number(range.value);
            const ok = await host.showInlineConfirmation(
              "更新人物分量",
              "确认将「" + (node.full_label || node.label) + "」的分量调整为 " + wVal + "？",
              "保存分量"
            );
            if (!ok) return;
            try {
              await host.apiPost("/person/weight", { user_id: resolvedUserId || node.node_key, weight: wVal });
              node.person_weight = wVal;
              st.drawerDirty = false;
              host.toast("人物分量已更新", "ok");
              markDirty();
            } catch (err) {
              host.toast("保存分量失败：" + err.message, "error");
            }
          });
        }
      }
    }

    async function selectGraphEdge(edge) {
      if (!edge || !(await confirmDiscardDirty())) return;
      clearHoverAndTooltip();
      st.selected = { kind: "edge", id: edge.id, data: edge };
      const src = st.graphNodeMap.get(edge.source);
      const dst = st.graphNodeMap.get(edge.target);
      const cleanEdgeEv = sanitizeEvidencePreviewText(edge.evidence, { preserveNewlines: false });
      const html =
        '<div class="drawer-section"><h4>关系详情</h4><dl class="kv">' +
          "<dt>关系类型</dt><dd>" + esc(edge.relation_label || edge.relation_type) + "</dd>" +
          "<dt>起点</dt><dd>" + esc(src ? src.full_label || src.label : edge.source) + "</dd>" +
          "<dt>终点</dt><dd>" + esc(dst ? dst.full_label || dst.label : edge.target) + "</dd>" +
          "<dt>置信度</dt><dd>" + esc(Math.round((edge.confidence || 0.5) * 100)) + "%</dd>" +
          "<dt>共现权重</dt><dd>" + esc(edge.weight || 1) + "</dd>" +
        "</dl></div>" +
        (cleanEdgeEv ? '<div class="drawer-section"><details class="atlas-evidence-fold" open><summary>证据原句</summary><div class="atlas-evidence-box">' + esc(cleanEdgeEv) + "</div></details></div>" : "") +
        '<div class="atlas-drawer-actions-row">' +
          (src ? '<button class="btn is-sm" type="button" data-atlas-fly-node="' + esc(src.id) + '">定位起点</button>' : "") +
          (dst ? '<button class="btn is-sm" type="button" data-atlas-fly-node="' + esc(dst.id) + '">定位终点</button>' : "") +
          (edge.source_memory_id ? '<button class="btn is-sm is-primary" type="button" id="atlasEdgeSourceMemBtn">查看来源记忆</button>' : "") +
        "</div>";
      openPeekDrawer(edge.relation_label || "关系连线", "关系图谱 · 关联边", html);
      const body = document.getElementById("drawerBody");
      if (!body) return;
      body.querySelectorAll("[data-atlas-fly-node]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const target = st.graphNodeMap.get(btn.dataset.atlasFlyNode);
          if (target) selectGraphNode(target);
        });
      });
      const memBtn = body.querySelector("#atlasEdgeSourceMemBtn");
      if (memBtn && edge.source_memory_id && typeof host.openMemory === "function") {
        memBtn.addEventListener("click", () => host.openMemory(edge.source_memory_id));
      }
      markDirty();
    }

    /* ---------- Data Loading & Overlay Helpers ---------- */
    function showOverlay(kind, title, desc, actionText, actionFn) {
      if (!els.overlayState || !els.stateCard) return;
      if (!kind) {
        els.overlayState.hidden = true;
        return;
      }
      els.stateCard.innerHTML =
        (kind === "loading" ? '<div class="atlas-orbit-spinner" aria-hidden="true"></div>' : "") +
        "<h3>" + esc(title) + "</h3>" +
        "<p>" + esc(desc) + "</p>" +
        (actionText ? '<button class="btn is-sm is-primary" type="button" id="atlasOverlayActionBtn">' + esc(actionText) + "</button>" : "");
      els.overlayState.hidden = false;
      const btn = els.stateCard.querySelector("#atlasOverlayActionBtn");
      if (btn && typeof actionFn === "function") btn.addEventListener("click", actionFn);
    }

    function updateBanner(text, actionLabel, actionFn) {
      if (!els.banner || !els.bannerText) return;
      if (!text) {
        els.banner.hidden = true;
        return;
      }
      els.bannerText.textContent = text;
      els.banner.hidden = false;
      if (els.bannerAction) {
        if (actionLabel && typeof actionFn === "function") {
          els.bannerAction.textContent = actionLabel;
          els.bannerAction.hidden = false;
          els.bannerAction.onclick = actionFn;
        } else {
          els.bannerAction.hidden = true;
          els.bannerAction.onclick = null;
        }
      }
    }

    function populateFilterOptionsFromVector(vs) {
      if (!vs) return;
      const fillSelect = (selEl, allLabel, items) => {
        if (!selEl) return;
        const prev = selEl.value;
        selEl.innerHTML =
          '<option value="">' + esc(allLabel) + "</option>" +
          items.map((it) => '<option value="' + esc(it.value) + '">' + esc(it.label) + "</option>").join("");
        selEl.value = prev;
      };
      const botValues = (vs.bot_dict || []).filter(Boolean);
      if (st.filters.bot && !botValues.includes(st.filters.bot)) {
        botValues.unshift(st.filters.bot);
      }
      fillSelect(
        els.fBot,
        "全部助手",
        botValues.map((b) => ({ value: b, label: b }))
      );
      if (els.fBot && st.filters.bot) els.fBot.value = st.filters.bot;
      fillSelect(
        els.fPerson,
        "全部人物",
        (vs.person_dict || []).slice(0, 120).map((p) => ({ value: p.id, label: p.name || p.id }))
      );
      fillSelect(
        els.fSession,
        "全部会话",
        (vs.session_dict || []).filter(Boolean).slice(0, 120).map((s) => ({ value: s, label: s.slice(0, 32) }))
      );
      fillSelect(
        els.fType,
        "全部类型",
        (vs.type_dict || []).filter(Boolean).map((tp) => ({ value: tp, label: (host.TYPE_LABEL && host.TYPE_LABEL[tp]) || tp }))
      );
    }

    function buildVectorAdjacency(vs) {
      const adj = new Map();
      const links = (vs && vs.knn_links) || [];
      for (let i = 0; i < links.length; i += 1) {
        const a = links[i][0];
        const b = links[i][1];
        if (!adj.has(a)) adj.set(a, []);
        if (!adj.has(b)) adj.set(b, []);
        adj.get(a).push(b);
        adj.get(b).push(a);
      }
      st.vectorAdj = adj;
    }

    function applyVectorFilters() {
      const vs = st.vectorData;
      if (!vs) return;
      const { mask, visibleCount } = computeVisibleMask(vs, st.filters);
      st.vectorMask = mask;
      st.maskRev += 1;
      st.vectorVisibleCount = visibleCount;
      invalidateBaseLayer();
      updateHudStats();
      renderInteractiveLegend();
      rebuildIndexRows();
      if (els.timeline && !els.timeline.hidden) updateTimelineLitCounter();
      if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.updateFilterMask === "function") {
        st.renderer3d.updateFilterMask(mask, st.filters.colorBy);
      }
      markDirty();
    }

    function applyGraphFilters() {
      const g = st.graphData;
      if (!g) return;
      const vis = new Set();
      const scopeNeed = st.filters.scope;
      const iso = st.filters.legendIsolated;
      const muted = st.filters.legendMuted;
      for (const n of g.nodes || []) {
        if (scopeNeed && n.scope && n.scope !== scopeNeed) continue;
        if (iso && n.node_type !== iso) continue;
        if (muted && muted.has(n.node_type)) continue;
        vis.add(n.id);
      }
      st.visibleNodeIds = vis;
      invalidateBaseLayer();
      updateHudStats();
      renderInteractiveLegend();
      rebuildIndexRows();
      if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.setGraphData === "function") {
        st.renderer3d.setGraphData(g, vis);
      }
      markDirty();
    }

    function closeBottomPopovers() {
      if (els.statPopover) els.statPopover.hidden = true;
      if (els.statCapsule) {
        els.statCapsule.classList.remove("is-active");
        els.statCapsule.setAttribute("aria-expanded", "false");
      }
      if (els.legendPopover) els.legendPopover.hidden = true;
      if (els.legendMoreBtn) {
        els.legendMoreBtn.classList.remove("is-open");
        els.legendMoreBtn.setAttribute("aria-expanded", "false");
      }
      if (els.root) els.root.classList.remove("is-mobile-legend-open");
      if (els.mobileLegendToggle) {
        els.mobileLegendToggle.classList.remove("is-active");
        els.mobileLegendToggle.setAttribute("aria-expanded", "false");
      }
    }

    function buildTelemetrySnapshot() {
      const ov = st.overview || {};
      const perfTier = (st.vectorData && st.vectorData.perf_tier) || ov.perf_tier || SESSION_CACHE.perfTier || null;
      if (st.viewMode === "vector") {
        const total = (st.vectorData && st.vectorData.count) || 0;
        const vis = st.vectorVisibleCount;
        const clusterCnt = (st.vectorData && st.vectorData.clusters && st.vectorData.clusters.length) || 0;
        const personCnt = Number(ov.person_count || (st.vectorData && st.vectorData.person_dict && st.vectorData.person_dict.length) || 0);
        const topicCnt = Number((ov.node_counts && ov.node_counts.topic) || 0);
        const isFiltered = vis < total;
        const summaryParts = [
          (isFiltered ? formatAtlasNumber(vis) + " / " : "") + formatAtlasNumber(total) + " 记忆",
        ];
        if (clusterCnt) summaryParts.push(formatAtlasNumber(clusterCnt) + " 主题组");
        if (personCnt) summaryParts.push(formatAtlasNumber(personCnt) + " 人物");
        if (topicCnt) summaryParts.push(formatAtlasNumber(topicCnt) + " 主题");
        return {
          mode: "vector",
          modeBadge: st.projectionMode === "pca" ? "语义分布 · 正交坐标" : "语义分布 · 聚类",
          compactHtml: isFiltered
            ? "<strong>" + formatAtlasNumber(vis) + "</strong> / " + formatAtlasNumber(total) + " 记忆"
            : "<strong>" + formatAtlasNumber(total) + "</strong> 记忆" + (clusterCnt ? " · " + formatAtlasNumber(clusterCnt) + " 主题组" : ""),
          fullLine: summaryParts.join(" · "),
          metrics: [
            { label: isFiltered ? "已筛选记忆" : "记忆总数", value: isFiltered ? formatAtlasNumber(vis) + " / " + formatAtlasNumber(total) : formatAtlasNumber(total) },
            { label: "语义分组", value: formatAtlasNumber(clusterCnt) },
            { label: "关联人物", value: formatAtlasNumber(personCnt) },
            { label: "常聊主题", value: formatAtlasNumber(topicCnt) },
          ],
          perfTier,
          ariaLabel: "记忆图谱语义分布视图：当前展示 " + formatAtlasNumber(vis) + " / " + formatAtlasNumber(total) + " 条记忆，按 I 键打开全量目录",
          dotClass: "atlas-stat-dot" + (st.vectorData && st.vectorData.using_cached_embeddings ? " is-warn" : ""),
        };
      }
      const g = st.graphData || {};
      const totalN = (g.nodes || []).length;
      const visN = st.visibleNodeIds.size;
      const eCount = (g.edges || []).length;
      const commCnt = (g.communities && g.communities.length) || 0;
      const personCnt = (g.nodes || []).filter((n) => n.node_type === "person").length;
      const tierLabel = g.tier === "ego" ? "所选周边" : g.tier === "full" ? "完整关系网" : "核心关系网";
      const summaryParts = [
        tierLabel + " " + formatAtlasNumber(visN) + (visN < totalN ? " / " + formatAtlasNumber(totalN) : "") + " 节点",
        formatAtlasNumber(eCount) + " 条关系",
      ];
      if (commCnt > 1) summaryParts.push(formatAtlasNumber(commCnt) + " 社群");
      if (personCnt) summaryParts.push(formatAtlasNumber(personCnt) + " 人物");
      return {
        mode: "graph",
        modeBadge: "图谱 · " + tierLabel,
        compactHtml:
          "<strong>" + formatAtlasNumber(visN) + "</strong> 节点 · " + formatAtlasNumber(eCount) + " 条关系" +
          (commCnt > 1 ? " · " + formatAtlasNumber(commCnt) + " 社群" : ""),
        fullLine: summaryParts.join(" · "),
        metrics: [
          { label: "当前节点", value: visN < totalN ? formatAtlasNumber(visN) + " / " + formatAtlasNumber(totalN) : formatAtlasNumber(visN) },
          { label: "关联连线", value: formatAtlasNumber(eCount) },
          { label: "识别社群", value: formatAtlasNumber(commCnt) },
          { label: "人物节点", value: formatAtlasNumber(personCnt) },
        ],
        perfTier,
        ariaLabel: "记忆星图关系图谱：当前展示 " + formatAtlasNumber(visN) + " 个节点与 " + formatAtlasNumber(eCount) + " 条关系",
        dotClass: "atlas-stat-dot is-accent",
      };
    }

    function renderStatPopover() {
      if (!els.statPopover) return;
      const snap = buildTelemetrySnapshot();
      const tier = snap.perfTier;
      const tierText = tier
        ? (Number(tier.max_stars || 0) > 0
          ? "跟随性能调优 · " + String(tier.label || tier.effective_tier || "均衡推荐") + "（上限 " + formatAtlasNumber(tier.max_stars) + " 星）"
          : "跟随性能调优 · " + String(tier.label || tier.effective_tier || "均衡推荐"))
        : "";
      els.statPopover.innerHTML =
        '<div class="atlas-bottom-pop-head">' +
          '<span class="atlas-bottom-pop-title">星图统计</span>' +
          '<span class="atlas-bottom-pop-badge">' + esc(snap.modeBadge) + "</span>" +
        "</div>" +
        '<div class="atlas-stat-grid">' +
          snap.metrics
            .map(
              (m) =>
                '<div class="atlas-stat-metric">' +
                  '<span class="atlas-stat-metric-lbl">' + esc(m.label) + "</span>" +
                  '<strong class="atlas-stat-metric-val">' + esc(m.value) + "</strong>" +
                "</div>"
            )
            .join("") +
        "</div>" +
        (tierText
          ? '<div class="atlas-stat-pop-foot"><span class="atlas-stat-dot"></span><span>' + esc(tierText) + "</span></div>"
          : "");
    }

    function updateHudStats() {
      if (!els.statText) return;
      const snap = buildTelemetrySnapshot();
      els.statText.innerHTML = snap.compactHtml;
      if (els.statCapsule) {
        els.statCapsule.dataset.atlasTip = snap.fullLine + " · 点击展开统计详情";
      }
      if (els.statDot) {
        els.statDot.className = snap.dotClass;
      }
      if (els.canvas2d) {
        els.canvas2d.setAttribute("aria-label", snap.ariaLabel);
      }
      if (els.statPopover && !els.statPopover.hidden) {
        renderStatPopover();
      }
      if (st.legendItems && st.legendItems.length) {
        fitLegendStrip();
      }
    }

    function bindLegendPillEvents(rootEl) {
      if (!rootEl) return;
      rootEl.querySelectorAll("[data-legend-key]").forEach((btn) => {
        const key = btn.dataset.legendKey;
        btn.addEventListener("click", (ev) => {
          if (ev.shiftKey) {
            if (st.filters.legendMuted.has(key)) st.filters.legendMuted.delete(key);
            else st.filters.legendMuted.add(key);
          } else {
            st.filters.legendIsolated = st.filters.legendIsolated === key ? "" : key;
          }
          if (st.viewMode === "vector") applyVectorFilters();
          else applyGraphFilters();
        });
        btn.addEventListener("mouseenter", () => {
          st.filters.legendHover = key;
          if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.setClusterHover === "function" && st.viewMode === "vector" && st.filters.colorBy === "cluster") {
            st.renderer3d.setClusterHover(Number(key));
          }
          markDirty();
        });
        btn.addEventListener("mouseleave", () => {
          if (st.filters.legendHover === key) {
            st.filters.legendHover = "";
            if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.setClusterHover === "function") {
              st.renderer3d.setClusterHover(null);
            }
            markDirty();
          }
        });
      });
    }

    function legendCategoryTitle() {
      if (st.viewMode === "graph") return "全部图谱节点";
      const cb = st.filters.colorBy;
      if (cb === "cluster") return "全部语义星团";
      if (cb === "scope") return "全部来源场景";
      if (cb === "type") return "全部记忆类型";
      if (cb === "emotion") return "全部情绪印记";
      return "全部图例分类";
    }

    function renderLegendPopover() {
      if (!els.legendPopover) return;
      const items = st.legendItems || [];
      const hasLegendFilter = Boolean(st.filters.legendIsolated || st.filters.legendMuted.size);
      const colClass = items.length >= 9 ? "is-cols-3" : items.length >= 4 ? "is-cols-2" : "is-cols-1";
      const snap = buildTelemetrySnapshot();
      els.legendPopover.innerHTML =
        '<div class="atlas-bottom-pop-head">' +
          '<div class="atlas-bottom-pop-title-wrap">' +
            '<span class="atlas-bottom-pop-title">' + esc(legendCategoryTitle()) + "</span>" +
            '<span class="atlas-bottom-pop-count">' + formatAtlasNumber(items.length) + "</span>" +
          "</div>" +
          '<div class="atlas-bottom-pop-actions">' +
            (hasLegendFilter
              ? '<button class="atlas-bottom-pop-reset" type="button" id="atlasLegendResetBtn">重置筛选</button>'
              : '<span class="atlas-bottom-pop-hint">点击只看 · Shift+点隐藏</span>') +
            '<button class="atlas-search-clear" type="button" id="atlasLegendPopClose" aria-label="收起图例列表">×</button>' +
          "</div>" +
        "</div>" +
        '<div class="atlas-legend-pop-mobile-stat">' + esc(snap.fullLine) + "</div>" +
        '<div class="atlas-legend-grid ' + colClass + '">' +
          items
            .map((it) => {
              const isIso = st.filters.legendIsolated === it.key;
              const isMuted = st.filters.legendMuted.has(it.key);
              return (
                '<button class="atlas-legend-tile' + (isIso ? " is-isolated" : "") + (isMuted ? " is-muted" : "") + '" type="button" data-legend-key="' + esc(it.key) + '" title="' + esc(it.label + " (" + it.cntText + ")") + '">' +
                  '<span class="atlas-legend-swatch" style="background:' + esc(it.color) + '"></span>' +
                  '<span class="atlas-legend-tile-label">' + esc(it.label) + "</span>" +
                  '<span class="atlas-legend-count">' + esc(it.cntText) + "</span>" +
                "</button>"
              );
            })
            .join("") +
        "</div>";

      bindLegendPillEvents(els.legendPopover);
      const closeBtn = els.legendPopover.querySelector("#atlasLegendPopClose");
      if (closeBtn) closeBtn.addEventListener("click", () => closeBottomPopovers());
      const resetBtn = els.legendPopover.querySelector("#atlasLegendResetBtn");
      if (resetBtn) {
        resetBtn.addEventListener("click", () => {
          st.filters.legendIsolated = "";
          st.filters.legendMuted.clear();
          if (st.viewMode === "vector") applyVectorFilters();
          else applyGraphFilters();
        });
      }
    }

    function renderLegendPillHtml(it) {
      const isIso = st.filters.legendIsolated === it.key;
      const isMuted = st.filters.legendMuted.has(it.key);
      return (
        '<button class="atlas-legend-pill' + (isIso ? " is-isolated" : "") + (isMuted ? " is-muted" : "") + '" type="button" data-legend-key="' + esc(it.key) + '">' +
          '<span class="atlas-legend-swatch" style="background:' + esc(it.color) + '"></span>' +
          '<span class="atlas-legend-label">' + esc(it.label) + "</span>" +
          '<span class="atlas-legend-count">' + esc(it.cntText) + "</span>" +
        "</button>"
      );
    }

    function fitLegendStrip() {
      if (!els.legend) return;
      const items = st.legendItems || [];
      if (!items.length) {
        els.legend.innerHTML = "";
        if (els.legendMoreBtn) els.legendMoreBtn.hidden = true;
        if (els.telemetrySep) els.telemetrySep.hidden = true;
        return;
      }

      const stageW = stageSize().w;
      const drawerW = getOpenDrawerWidth();
      const targetRowW = drawerW > 0 && stageW > 768
        ? Math.max(0, stageW - drawerW - 28)
        : Math.max(0, stageW - 28);
      const measuredRowW = els.bottomRow && els.bottomRow.clientWidth > 0 ? els.bottomRow.clientWidth : targetRowW;
      const rowW = drawerW > 0 && stageW > 768 ? Math.min(measuredRowW, targetRowW) : measuredRowW;
      const dockW = (els.dockBar && els.dockBar.offsetWidth) || 268;
      const statW = (els.statCapsule && els.statCapsule.offsetWidth) || 176;
      const syncW = els.syncChip && !els.syncChip.hidden ? ((els.syncChip.offsetWidth || 104) + 6) : 0;
      // Leave comfortable 14px breathing room between left telemetry bar and right dock
      const availW = Math.max(0, rowW - dockW - statW - syncW - 36);

      let fit = fitSingleRowLegendItems(items, availW, {
        isolatedKey: st.filters.legendIsolated,
        moreBtnWidth: 58,
        gap: 2,
      });

      const paintVisible = (visibleList, overflowCnt, isoInOverflow) => {
        els.legend.innerHTML = visibleList.map(renderLegendPillHtml).join("");
        if (els.telemetrySep) {
          els.telemetrySep.hidden = visibleList.length === 0 && overflowCnt === 0;
        }
        if (els.legendMoreBtn) {
          if (overflowCnt > 0) {
            els.legendMoreBtn.hidden = false;
            els.legendMoreBtn.textContent =
              visibleList.length > 0 ? "+" + formatAtlasNumber(overflowCnt) + " ▾" : "全部 " + formatAtlasNumber(items.length) + " ▾";
            els.legendMoreBtn.classList.toggle("is-active", isoInOverflow);
            els.legendMoreBtn.classList.toggle("is-open", Boolean(els.legendPopover && !els.legendPopover.hidden));
            els.legendMoreBtn.dataset.atlasTip =
              "查看全部 " + formatAtlasNumber(items.length) + " 个" + (st.viewMode === "graph" ? "节点分类" : "语义星团") + "并一键筛选";
          } else {
            els.legendMoreBtn.hidden = true;
            els.legendMoreBtn.classList.remove("is-active", "is-open");
          }
        }
      };

      paintVisible(fit.visible, fit.overflowCount, fit.isolatedInOverflow);

      // Exact DOM guard: if custom fonts render slightly wider than estimate, trim until guaranteed 0px overflow
      if (els.telemetryBar && els.bottomRow && els.dockBar && stageW > 768) {
        let vis = fit.visible.slice();
        const maxLeftW = Math.max(120, rowW - dockW - 14);
        while (vis.length > 0) {
          const leftW = els.telemetryBar.scrollWidth;
          const legendClipped = els.legend.clientWidth > 0 && els.legend.scrollWidth > els.legend.clientWidth + 1;
          if (leftW <= maxLeftW && !legendClipped) {
            break;
          }
          vis.pop();
          const visKeys = new Set(vis.map((x) => x.key));
          const ovCnt = Math.max(0, items.length - vis.length);
          const isoInOv = Boolean(st.filters.legendIsolated && !visKeys.has(st.filters.legendIsolated));
          paintVisible(vis, ovCnt, isoInOv);
        }
      }

      bindLegendPillEvents(els.legend);
      if (els.legendPopover && !els.legendPopover.hidden) {
        renderLegendPopover();
      }
    }

    function renderInteractiveLegend() {
      if (!els.legend) return;
      const items = [];
      const t = st.tokens;
      if (st.viewMode === "vector" && st.vectorData) {
        const vs = st.vectorData;
        const cols = vs.columns;
        const cb = st.filters.colorBy;
        const counts = new Map();
        for (let i = 0; i < vs.count; i += 1) {
          let key = "";
          if (cb === "scope") key = (vs.scope_dict || [])[cols.s[i]] || "unknown";
          else if (cb === "type") key = (vs.type_dict || [])[cols.t[i]] || "fact";
          else if (cb === "cluster") key = String(cols.c[i]);
          else if (cb === "emotion") key = (vs.emotion_dict || [])[cols.em[i]] || "none";
          else key = (vs.scope_dict || [])[cols.s[i]] || "unknown";
          counts.set(key, (counts.get(key) || 0) + 1);
        }
        const entries = Array.from(counts.entries()).sort((a, b) => b[1] - a[1]);
        for (const [key, cnt] of entries) {
          let label = key;
          let rgb = t.accent;
          if (cb === "scope") {
            label = SCOPE_LABELS[key] || key;
            rgb = key === "private" ? t.private : key === "group" ? t.group : key === "personal" ? t.personal : t.external;
          } else if (cb === "type") {
            label = (host.TYPE_LABEL && host.TYPE_LABEL[key]) || translateMemoryType(key);
            rgb = key.includes("fact") ? t.fact : key.includes("event") ? t.group : t.private;
          } else if (cb === "cluster") {
            const cl = (vs.clusters || []).find((c) => String(c.id) === key);
            label = cl ? formatAtlasClusterLabel(cl.label, "星团 #" + (Number(key) + 1), vs.person_dict) : "星团 #" + (Number(key) + 1);
            rgb = t.clusterPalette[Math.abs(Number(key)) % t.clusterPalette.length];
          } else if (cb === "emotion") {
            label = EMOTION_LABELS[key] || key;
            rgb = key === "warm" ? t.gold : key === "scar" ? t.danger : key === "vulnerable" ? t.external : t.text3;
          }
          items.push({ key, label, cnt, cntText: formatAtlasNumber(cnt), color: rgba(rgb, 1) });
        }
      } else if (st.viewMode === "graph" && st.graphData) {
        const counts = new Map();
        for (const n of st.graphData.nodes || []) {
          counts.set(n.node_type, (counts.get(n.node_type) || 0) + 1);
        }
        for (const [ntype, cnt] of Array.from(counts.entries()).sort((a, b) => b[1] - a[1])) {
          const meta = NODE_TYPE_META[ntype] || NODE_TYPE_META.topic;
          items.push({
            key: ntype,
            label: meta.label,
            cnt,
            cntText: formatAtlasNumber(cnt),
            color: rgba(resolveGraphNodeColor(ntype, t), 1),
          });
        }
      }

      st.legendItems = items;
      fitLegendStrip();
    }

    /* ---------- Virtualized Full Searchable Index (NO 300-node cap!) ---------- */
    const ROW_H = 44;
    let indexSearchDebounceTimer = 0;
    let indexNormalizedVecRef = null;
    let indexNormalizedVecNames = null;
    let indexNormalizedVecTexts = null;

    function ensureNormalizedVectorIndexCache(vs) {
      if (!vs || !vs.columns) return;
      if (indexNormalizedVecRef === vs && indexNormalizedVecNames && indexNormalizedVecTexts) return;
      const cols = vs.columns;
      const count = Number(vs.count || 0);
      const typeDict = vs.type_dict || [];
      const names = new Array(count);
      const texts = new Array(count);
      for (let i = 0; i < count; i += 1) {
        const cleanName = stripRedundantFactPrefix((cols.lbl && cols.lbl[i]) || (cols.id && cols.id[i]) || "");
        const mtype = cols.t ? (typeDict[cols.t[i]] || "") : "";
        names[i] = cleanName;
        texts[i] = (cleanName + " " + String((cols.id && cols.id[i]) || "") + " " + String(mtype)).toLowerCase();
      }
      indexNormalizedVecRef = vs;
      indexNormalizedVecNames = names;
      indexNormalizedVecTexts = texts;
    }

    function ensureIndexRowVisible(idx) {
      if (!els.indexViewport) return;
      const vpH = els.indexViewport.clientHeight || 360;
      const top = idx * ROW_H;
      const bottom = top + ROW_H;
      const curTop = els.indexViewport.scrollTop || 0;
      if (top < curTop) {
        els.indexViewport.scrollTop = top;
      } else if (bottom > curTop + vpH) {
        els.indexViewport.scrollTop = Math.max(0, bottom - vpH);
      }
    }

    function rebuildIndexRows() {
      const qStr = (els.indexSearch && els.indexSearch.value ? els.indexSearch.value : "").trim().toLowerCase();
      const qTokens = qStr ? qStr.split(/\s+/).filter(Boolean) : [];
      const sortBy = (els.indexSort && els.indexSort.value) || "weight";
      const rows = [];

      if (st.viewMode === "vector" && st.vectorData) {
        const vs = st.vectorData;
        const cols = vs.columns;
        ensureNormalizedVectorIndexCache(vs);
        for (let i = 0; i < vs.count; i += 1) {
          if (st.vectorMask && !st.vectorMask[i]) continue;
          const normText = indexNormalizedVecTexts ? indexNormalizedVecTexts[i] : "";
          if (qTokens.length && !qTokens.every((t) => normText.includes(t))) {
            continue;
          }
          const name = indexNormalizedVecNames ? indexNormalizedVecNames[i] : stripRedundantFactPrefix((cols.lbl && cols.lbl[i]) || cols.id[i]);
          const scope = (vs.scope_dict || [])[cols.s[i]] || "";
          const mtype = (vs.type_dict || [])[cols.t[i]] || "";
          rows.push({
            kind: "memory",
            idx: i,
            id: cols.id[i],
            name,
            sub: (SCOPE_LABELS[scope] || scope) + " · " + ((host.TYPE_LABEL && host.TYPE_LABEL[mtype]) || mtype),
            weight: (cols.d[i] === 4 ? 1000 : 0) + (cols.w[i] || 0),
            time: cols.ts[i] || 0,
            degree: st.vectorAdj && st.vectorAdj.has(i) ? st.vectorAdj.get(i).length : 0,
            scoreText: (cols.d[i] === 4 ? "置顶 · " : "") + (cols.w[i] || 0) + "%",
            color: rgba(vectorPointColor(i), 1),
          });
        }
      } else if (st.viewMode === "graph" && st.graphData) {
        for (const n of st.graphData.nodes || []) {
          if (!st.visibleNodeIds.has(n.id)) continue;
          const name = n.full_label || n.label || n.id;
          if (!n._normSearchText) {
            n._normSearchText = (name + " " + String(n.node_type || "") + " " + String(n.node_key || "")).toLowerCase();
          }
          if (qTokens.length && !qTokens.every((t) => n._normSearchText.includes(t))) continue;
          rows.push({
            kind: "node",
            id: n.id,
            node: n,
            name,
            sub: ((NODE_TYPE_META[n.node_type] || {}).label || n.node_type) + (n.band_label ? " · " + n.band_label : ""),
            weight: (n.person_weight || 0) * 10 + (n.degree || 0),
            time: 0,
            degree: n.degree || 0,
            scoreText: n.person_weight ? "分量 " + n.person_weight : "关联 " + (n.degree || 0),
            color: rgba(graphNodeColor(n), 1),
          });
        }
      }

      if (sortBy === "time") rows.sort((a, b) => b.time - a.time);
      else if (sortBy === "degree") rows.sort((a, b) => b.degree - a.degree);
      else if (sortBy === "name") rows.sort((a, b) => a.name.localeCompare(b.name, "zh-CN"));
      else rows.sort((a, b) => b.weight - a.weight);

      st.indexRows = rows;
      st.indexActiveIdx = Math.min(st.indexActiveIdx, Math.max(0, rows.length - 1));
      if (els.indexTitle) {
        els.indexTitle.textContent = (st.viewMode === "vector" ? "记忆索引目录" : "人物关系目录") + "（" + rows.length.toLocaleString("zh-CN") + "）";
      }
      renderVirtualIndexSlice();
    }

    function renderVirtualIndexSlice() {
      if (!els.indexViewport || !els.indexSpacer || !els.indexItems || els.indexPanel.hidden) return;
      const rows = st.indexRows;
      const totalH = rows.length * ROW_H;
      els.indexSpacer.style.height = totalH + "px";

      const scrollTop = els.indexViewport.scrollTop || 0;
      const vpH = els.indexViewport.clientHeight || 360;
      const start = Math.max(0, Math.floor(scrollTop / ROW_H) - 4);
      const end = Math.min(rows.length, Math.ceil((scrollTop + vpH) / ROW_H) + 4);

      els.indexItems.style.transform = "translateY(" + start * ROW_H + "px)";
      const html = [];
      for (let i = start; i < end; i += 1) {
        const r = rows[i];
        html.push(
          '<button class="atlas-index-row' + (i === st.indexActiveIdx ? " is-active" : "") + '" type="button" data-idx-pos="' + i + '">' +
            '<span class="atlas-index-dot" style="background:' + esc(r.color) + '"></span>' +
            '<span class="atlas-index-main"><span class="atlas-index-name">' + esc(r.name) + '</span><span class="atlas-index-sub">' + esc(r.sub) + "</span></span>" +
            '<span class="atlas-index-score">' + esc(r.scoreText) + "</span>" +
          "</button>"
        );
      }
      els.indexItems.innerHTML = html.join("") || '<p class="section-note" style="padding:14px">没有匹配的星图项目</p>';
      els.indexItems.querySelectorAll("[data-idx-pos]").forEach((btn) => {
        btn.addEventListener("click", () => activateIndexRow(Number(btn.dataset.idxPos)));
      });
    }

    function activateIndexRow(pos) {
      const row = st.indexRows[pos];
      if (!row) return;
      st.indexActiveIdx = pos;
      renderVirtualIndexSlice();
      const isNarrowViewport =
        typeof window !== "undefined" && Number(window.innerWidth || 0) > 0 && Number(window.innerWidth || 0) <= 768;
      if (isNarrowViewport && els.indexPanel && !els.indexPanel.hidden) {
        els.indexPanel.hidden = true;
        if (els.indexToggle) {
          els.indexToggle.setAttribute("aria-expanded", "false");
          els.indexToggle.classList.remove("is-active");
        }
      }
      if (row.kind === "memory") {
        selectMemoryByIdx(row.idx);
      } else if (row.kind === "node" && row.node) {
        selectGraphNode(row.node);
      }
    }

    /* ---------- Museum-Grade Timeline Dock (36px Luminous Density Mini-Histogram + Bidirectional Brush) ---------- */
    function initTimelineFromVector(vs) {
      const agg = aggregateTimelineDensityBuckets(vs, null);
      const months = agg.buckets;
      st.tlMonths = months;
      st.tlStartIdx = 0;
      st.tlEndIdx = Math.max(0, months.length - 1);
      st.tlMinNorm = 0;
      st.tlCursorNorm = 1;
      st.tlPlaying = false;
      st.tlBrushMode = "";
      st.tlLastRangeStats = null;
      if (els.tlPlay) els.tlPlay.innerHTML = atlasIcon("play");
      if (els.tlStart) {
        els.tlStart.min = "0";
        els.tlStart.max = String(Math.max(0, months.length - 1));
        els.tlStart.value = "0";
      }
      if (els.tlEnd) {
        els.tlEnd.min = "0";
        els.tlEnd.max = String(Math.max(0, months.length - 1));
        els.tlEnd.value = String(Math.max(0, months.length - 1));
      }
      if (els.tlMinLabel) els.tlMinLabel.textContent = months.length ? months[0].ym : "—";
      if (els.tlMaxLabel) els.tlMaxLabel.textContent = months.length ? months[months.length - 1].ym : "—";
      renderTimelineBars();
    }

    function formatTimelineTopicSummary(stats) {
      if (!stats || !Array.isArray(stats.topTopics) || !stats.topTopics.length) {
        return "拖拉直方图双向刷选任意时段 · 双击还原全部";
      }
      const parts = stats.topTopics.map((tp) => truncateAtlasLabel(tp.label, 8) + " (" + tp.count + ")");
      return "选中主题：" + parts.join(" · ") + " · 双击还原";
    }

    function updateTimelineLitCounterContinuous() {
      const vs = st.vectorData;
      if (!vs || !vs.count) return;
      const total = vs.count;
      const isFull = st.tlMinNorm <= 0.002 && st.tlCursorNorm >= 0.998;
      const stats = computeTimelineRangeTopicStats(vs, st.vectorMask, st.tlMinNorm, st.tlCursorNorm);
      st.tlLastRangeStats = stats;
      st.vectorVisibleCount = stats.count;
      if (els.tlLitCount) {
        els.tlLitCount.textContent =
          "已载入 " + stats.count.toLocaleString("zh-CN") + " / " + total.toLocaleString("zh-CN") + " 条记忆";
      }
      if (els.tlHoverHint) {
        els.tlHoverHint.textContent = isFull
          ? "拖拉直方图双向刷选任意时段 · 双击还原全部"
          : formatTimelineTopicSummary(stats);
      }
    }

    function updateTimelineLitCounter() {
      const total = (st.vectorData && st.vectorData.count) || 0;
      const vis = st.vectorVisibleCount;
      if (els.tlLitCount) {
        els.tlLitCount.textContent =
          "已载入 " + vis.toLocaleString("zh-CN") + " / " + total.toLocaleString("zh-CN") + " 条记忆";
      }
    }

    function drawTimelineHistogramCanvas() {
      const canvas = els.tlHistCanvas;
      const wrap = els.tlBars;
      const months = st.tlMonths || [];
      const loN = clamp(Number.isFinite(st.tlMinNorm) ? st.tlMinNorm : 0, 0, 1);
      const hiN = clamp(Number.isFinite(st.tlCursorNorm) ? st.tlCursorNorm : 1, loN, 1);
      const isFull = loN <= 0.002 && hiN >= 0.998;

      if (els.tlBrushWindow) {
        els.tlBrushWindow.hidden = !months.length;
        els.tlBrushWindow.classList.toggle("is-brushed", !isFull);
        els.tlBrushWindow.style.left = (loN * 100).toFixed(3) + "%";
        els.tlBrushWindow.style.width = (Math.max(0.015, hiN - loN) * 100).toFixed(3) + "%";
      }
      if (els.tlTrackFill) {
        els.tlTrackFill.style.left = (loN * 100).toFixed(3) + "%";
        els.tlTrackFill.style.width = (Math.max(0.01, hiN - loN) * 100).toFixed(3) + "%";
      }
      if (!canvas || typeof canvas.getContext !== "function") return;

      const cssW = Math.max(120, Math.round((wrap && wrap.clientWidth) || canvas.clientWidth || 640));
      const cssH = 36;
      const dpr = typeof window !== "undefined" ? Math.min(2, window.devicePixelRatio || 1) : 1;
      const pw = Math.round(cssW * dpr);
      const ph = Math.round(cssH * dpr);
      if (canvas.width !== pw || canvas.height !== ph) {
        canvas.width = pw;
        canvas.height = ph;
      }
      const ctx = canvas.getContext("2d");
      if (!ctx) return;

      ctx.save();
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, cssW, cssH);
      if (!months.length) {
        ctx.restore();
        return;
      }

      const t = st.tokens || readThemeTokens(undefined, st.stageTheme, st.starColorway);
      const isL = Boolean(t.isLight);
      const accent = t.accent || [142, 198, 255];
      const gold = t.gold || [244, 199, 107];
      const count = months.length;
      const maxC = Math.max(1, ...months.map((m) => m.count || 0));
      const slotW = cssW / count;
      const gap = count > 36 ? 1 : 2.5;
      const barW = Math.max(2, slotW - gap);
      const baseLineY = cssH - 1.5;

      // 1. Soft translucent brush selection backdrop wash
      const xLo = loN * cssW;
      const xHi = hiN * cssW;
      if (!isFull) {
        ctx.fillStyle = rgba(accent, isL ? 0.08 : 0.11);
        ctx.fillRect(xLo, 1, Math.max(2, xHi - xLo), cssH - 2);
      }

      // 2. Smooth luminous memory density wave curve beneath bars
      if (count >= 2) {
        ctx.beginPath();
        ctx.moveTo(slotW * 0.5, baseLineY);
        for (let i = 0; i < count; i += 1) {
          const cx = (i + 0.5) * slotW;
          const hPx = Math.max(3, ((months[i].count || 0) / maxC) * (cssH - 7));
          const cy = baseLineY - hPx;
          if (i === 0) {
            ctx.lineTo(cx, cy);
          } else {
            const px = (i - 0.5) * slotW;
            const phPrev = Math.max(3, ((months[i - 1].count || 0) / maxC) * (cssH - 7));
            const py = baseLineY - phPrev;
            const mx = (px + cx) * 0.5;
            ctx.quadraticCurveTo(px, py, mx, (py + cy) * 0.5);
            if (i === count - 1) ctx.lineTo(cx, cy);
          }
        }
        ctx.lineTo((count - 0.5) * slotW, baseLineY);
        ctx.closePath();
        const waveGrad = ctx.createLinearGradient(0, 2, 0, cssH);
        waveGrad.addColorStop(0, rgba(isL ? accent : gold, isL ? 0.18 : 0.22));
        waveGrad.addColorStop(1, rgba(accent, 0.02));
        ctx.fillStyle = waveGrad;
        ctx.fill();
      }

      // 3. Individual monthly density bars colored by active design tokens with glowing peak caps
      for (let i = 0; i < count; i += 1) {
        const m = months[i];
        const ratioVal = (m.count || 0) / maxC;
        const barH = Math.max(3, ratioVal * (cssH - 7));
        const bx = i * slotW + gap * 0.5;
        const by = baseLineY - barH;
        const midNorm = (i + 0.5) / count;
        const inRange = isFull || (midNorm >= loN - 0.004 && midNorm <= hiN + 0.004) || (i >= st.tlStartIdx && i <= st.tlEndIdx);
        const isPeak = ratioVal >= 0.72;

        if (inRange) {
          const grad = ctx.createLinearGradient(0, by, 0, baseLineY);
          const topCol = isPeak ? (isL ? mixRgb(accent, gold, 0.35) : mixRgb(accent, gold, 0.62)) : accent;
          grad.addColorStop(0, rgba(topCol, isL ? 0.90 : 0.95));
          grad.addColorStop(1, rgba(accent, isL ? 0.36 : 0.44));
          ctx.fillStyle = grad;
        } else {
          ctx.fillStyle = rgba(accent, isL ? 0.16 : 0.18);
        }
        ctx.fillRect(bx, by, barW, barH);

        // Luminous peak crest on active high-density months (zero shadowBlur!)
        if (inRange && isPeak) {
          ctx.fillStyle = rgba(isL ? accent : gold, 0.96);
          ctx.fillRect(bx, Math.max(0.5, by - 1.2), barW, 1.8);
        }
      }

      // 4. Crisp brushed range rails
      if (!isFull) {
        ctx.fillStyle = rgba(isL ? accent : gold, 0.92);
        ctx.fillRect(clamp(xLo, 0, cssW - 1.5), 1, 1.5, cssH - 2);
        ctx.fillRect(clamp(xHi - 1.5, 0, cssW - 1.5), 1, 1.5, cssH - 2);
      }

      ctx.restore();
    }

    function renderTimelineBars() {
      if (!els.tlBars) return;
      const months = st.tlMonths;
      if (!months.length) {
        if (els.tlBrushWindow) els.tlBrushWindow.hidden = true;
        if (els.tlRangeLabel) els.tlRangeLabel.textContent = "暂无时间轴";
        if (els.tlLitCount) els.tlLitCount.textContent = "";
        if (els.tlHoverHint) els.tlHoverHint.textContent = "暂无按月时间分布";
        drawTimelineHistogramCanvas();
        return;
      }
      drawTimelineHistogramCanvas();
      if (els.tlRangeLabel) {
        const sM = months[st.tlStartIdx];
        const eM = months[st.tlEndIdx];
        const isFull = st.tlMinNorm <= 0.002 && st.tlCursorNorm >= 0.998;
        if (isFull && eM) {
          els.tlRangeLabel.textContent = formatYearMonthZh(eM.ym) + " · 全部记忆";
        } else if (sM && eM) {
          els.tlRangeLabel.textContent =
            st.tlMinNorm <= 0.002 ? "截至 " + formatYearMonthZh(eM.ym) : formatYearMonthZh(sM.ym) + " — " + formatYearMonthZh(eM.ym);
        }
      }
      updateTimelineLitCounter();
    }

    function applyTimelineBrushNorm(minNorm, maxNorm, birthWindow) {
      const months = st.tlMonths;
      if (!months.length) return;
      const lo = clamp(Number.isFinite(minNorm) ? minNorm : 0, 0, 1);
      const hi = clamp(Number.isFinite(maxNorm) ? maxNorm : 1, lo, 1);
      const isFull = lo <= 0.002 && hi >= 0.998;
      st.tlMinNorm = isFull ? 0 : lo;
      st.tlCursorNorm = isFull ? 1 : hi;
      st.tlStartIdx = isFull ? 0 : clamp(Math.floor(st.tlMinNorm * months.length), 0, months.length - 1);
      st.tlEndIdx = isFull ? months.length - 1 : clamp(Math.ceil(st.tlCursorNorm * months.length) - 1, st.tlStartIdx, months.length - 1);
      if (els.tlStart) els.tlStart.value = String(st.tlStartIdx);
      if (els.tlEnd) els.tlEnd.value = String(st.tlEndIdx);

      if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.setTimelineCutoff === "function") {
        // Pure GPU uniform update: ZERO WebGL vertex buffer re-uploads during 60fps brush dragging!
        st.filters.tsMin = 0;
        st.filters.tsMax = 0;
        const bw = isFull ? 0 : (Number.isFinite(birthWindow) ? birthWindow : 0.028);
        st.renderer3d.setTimelineCutoff(isFull ? -1 : st.tlMinNorm, isFull ? 2.0 : st.tlCursorNorm, bw);
        updateTimelineLitCounterContinuous();
        renderTimelineBars();
        markDirty();
        return;
      }

      const vs = st.vectorData;
      const agg = aggregateTimelineDensityBuckets(vs, null);
      const span = agg.maxTs > agg.minTs ? (agg.maxTs - agg.minTs) : 0;
      st.filters.tsMin = isFull ? 0 : (span > 0 ? agg.minTs + st.tlMinNorm * span : (months[st.tlStartIdx].start_ts || 0));
      st.filters.tsMax = isFull ? 0 : (span > 0 ? agg.minTs + st.tlCursorNorm * span : (months[st.tlEndIdx].end_ts || 0));
      applyVectorFilters();
      updateTimelineLitCounterContinuous();
      renderTimelineBars();
    }

    function resetTimelineBrush() {
      if (!st.tlMonths.length) return;
      st.tlPlaying = false;
      if (els.tlPlay) els.tlPlay.innerHTML = atlasIcon("play");
      st.tlStartIdx = 0;
      st.tlEndIdx = st.tlMonths.length - 1;
      applyTimelineBrushNorm(0, 1, 0);
      announce("已还原全部时间段");
    }

    function seekTimelineToClientX(clientX) {
      const months = st.tlMonths;
      if (!months.length || !els.tlBars) return;
      const rect = els.tlBars.getBoundingClientRect();
      if (!rect.width) return;
      const ratio = clamp((clientX - rect.left) / rect.width, 0, 1);
      const lo = st.tlStartIdx > 0 && ratio > st.tlMinNorm ? st.tlMinNorm : 0;
      applyTimelineBrushNorm(lo, Math.max(lo + 0.015, ratio), 0.036);
    }

    function applyTimelineRange() {
      const months = st.tlMonths;
      if (!months.length) return;
      if (st.tlStartIdx > st.tlEndIdx) {
        const tmp = st.tlStartIdx;
        st.tlStartIdx = st.tlEndIdx;
        st.tlEndIdx = tmp;
      }
      const isFull = st.tlStartIdx === 0 && st.tlEndIdx === months.length - 1;
      const lo = isFull ? 0 : st.tlStartIdx / Math.max(1, months.length);
      const hi = isFull ? 1 : (st.tlEndIdx + 1) / Math.max(1, months.length);
      applyTimelineBrushNorm(lo, hi, isFull ? 0 : 0.04);
    }

    /* ---------- Semantic Probe (Real-Time Query Beam + Offline Fallback) ---------- */
    async function runSemanticProbe(rawQuery) {
      const query = String(rawQuery !== undefined ? rawQuery : (els.probeInput ? els.probeInput.value : "")).trim();
      if (!query) {
        clearProbe();
        return;
      }
      if (els.probeInput) els.probeInput.value = query;
      if (els.probeClear) els.probeClear.hidden = false;

      if (st.viewMode === "graph") {
        const allNodes = (st.graphData && Array.isArray(st.graphData.nodes) ? st.graphData.nodes : []);
        let matches = [];
        const engine = typeof window !== "undefined" && window ? window.MemorySearchEngine : null;
        if (engine && typeof engine.prepare === "function" && typeof engine.search === "function" && allNodes.length) {
          try {
            if (!st._graphSearchIdx || st._graphSearchRef !== st.graphData) {
              st._graphSearchRef = st.graphData;
              st._graphSearchIdx = engine.prepare(allNodes, {
                getTitle: (n) => n.full_label || n.label || n.id || "",
                getDesc: (n) => ((NODE_TYPE_META[n.node_type] || {}).label || n.node_type || "") + " " + (n.band_label || ""),
                getKey: (n) => n.node_key || n.id || "",
                getAliases: (n) => [n.label, n.full_label, n.node_key, n.id].filter(Boolean),
                getPriority: (n) => (n.person_weight || 0) * 0.2 + (n.degree || 0) * 0.5,
              });
            }
            const engineHits = engine.search(st._graphSearchIdx, query, { limit: 12 });
            matches = engineHits.map((h) => h.item);
          } catch (_) {
            matches = [];
          }
        }
        if (!matches.length) {
          const qLow = query.toLowerCase();
          matches = allNodes.filter((n) =>
            (n.full_label || n.label || "").toLowerCase().includes(qLow) ||
            (n.node_key || "").toLowerCase().includes(qLow)
          ).slice(0, 12);
        }
        if (matches.length) {
          const graphHits = matches.map((nd, idxPos) => ({
            rank: idxPos + 1,
            kind: "graph_node",
            memory_id: nd.id,
            node: nd,
            score: Math.max(0.25, Math.min(0.99, (matches.length - idxPos) / Math.max(1, matches.length))),
            snippet: nd.full_label || nd.label || nd.id,
            scope: nd.scope || "",
            memory_type: nd.node_type || "topic",
            in_canvas: true,
          }));
          st.probeResult = {
            query,
            mode: "graph",
            dimension: 0,
            fallback_reason: "",
            probe_point: null,
            hits: graphHits,
            hitSet: new Set(graphHits.map((h) => h.memory_id)),
          };
          st.probeActiveIdx = 0;
          st.probeHoverId = graphHits[0].memory_id;
          renderProbePanel();
          if (matches.length === 1) {
            selectGraphNode(matches[0]);
          } else {
            flyToWorld(matches[0].x || 0, matches[0].y || 0, 2.2, { wz: matches[0].z || 0, savePrev: true, durationMs: 520 });
            if (typeof host.toast === "function") {
              host.toast("找到 " + matches.length + " 个图谱节点，点击候选可查看或展开 1-hop 关系", "ok");
            }
          }
        } else {
          if (typeof host.toast === "function") {
            host.toast("当前图谱中未找到「" + query + "」，可切换「完整关系网」或「语义分布」检索", "error");
          }
        }
        return;
      }

      const gen = ++st.generation;
      const probeTicket = probeGuard.next();
      try {
        const params = new URLSearchParams({
          q: query,
          top_k: "12",
          mode: st.projectionMode,
        });
        if (st.filters.scope) params.set("scope", st.filters.scope);
        if (st.filters.bot) params.set("bot_id", st.filters.bot);
        const res = await host.apiGet("/atlas/probe?" + params.toString(), { signal: probeTicket.signal });
        if (st.disposed || gen !== st.generation || !probeGuard.isCurrent(probeTicket)) return;

        const hits = (res && res.hits) || [];
        const dim = Number(
          (res && res.dimension) ||
          (st.vectorData && st.vectorData.dimension) ||
          (st.overview && st.overview.embedding_dim) ||
          0
        );
        st.probeResult = {
          query,
          mode: res.mode || "vector",
          dimension: dim,
          fallback_reason: res.fallback_reason || "",
          probe_point: res.probe_point || null,
          hits,
          hitSet: new Set(hits.map((h) => h.memory_id)),
        };
        st.probeAnimStart = performance.now();
        st.probeHoverId = "";
        st.probeActiveIdx = -1;
        st.probeReturnOpen = false;
        const openDrawerEl = typeof document !== "undefined" ? document.getElementById("drawer") : null;
        if (openDrawerEl && openDrawerEl.classList.contains("is-open")) {
          await closePeekDrawer(false);
        }
        renderProbePanel();
        if (hits.length || res.probe_point) {
          focusAllProbeHits({ savePrev: true });
        }
        if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.setProbeResult === "function") {
          st.renderer3d.setProbeResult(st.probeResult);
        }
        markDirty();
      } catch (err) {
        if (st.disposed || isAbortError(err) || !probeGuard.isCurrent(probeTicket)) return;
        host.toast("语义检索请求失败：" + err.message, "error");
      }
    }

    function formatProbeShortDate(occurredAt, tsSec) {
      let d = null;
      if (tsSec && Number.isFinite(tsSec) && tsSec > 0) {
        d = new Date(tsSec * 1000);
      } else if (occurredAt) {
        const parsed = Date.parse(String(occurredAt));
        if (Number.isFinite(parsed)) d = new Date(parsed);
      }
      if (!d || Number.isNaN(d.getTime())) return "";
      const nowY = new Date().getFullYear();
      const mm = String(d.getMonth() + 1).padStart(2, "0");
      const dd = String(d.getDate()).padStart(2, "0");
      return d.getFullYear() === nowY ? mm + "/" + dd : d.getFullYear() + "/" + mm + "/" + dd;
    }

    function focusAllProbeHits(options) {
      const o = options || {};
      const pr = st.probeResult;
      if (!pr) return;
      const pts = [];
      const cols = st.vectorData && st.vectorData.columns;
      if (pr.probe_point && Number.isFinite(pr.probe_point.x) && Number.isFinite(pr.probe_point.y)) {
        pts.push([pr.probe_point.x, pr.probe_point.y, pr.probe_point.z || 0]);
      }
      for (let i = 0; i < (pr.hits || []).length; i += 1) {
        const h = pr.hits[i];
        const idx = st.vectorIdToIdx.get(h.memory_id);
        if (idx !== undefined && cols) {
          pts.push([cols.x[idx], cols.y[idx], cols.z[idx] || 0]);
        } else if (Number.isFinite(h.x) && Number.isFinite(h.y)) {
          pts.push([h.x, h.y, h.z || 0]);
        }
      }
      if (!pts.length) return;
      let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity, minZ = Infinity, maxZ = -Infinity;
      for (let i = 0; i < pts.length; i += 1) {
        const [x, y, z] = pts[i];
        if (x < minX) minX = x; if (x > maxX) maxX = x;
        if (y < minY) minY = y; if (y > maxY) maxY = y;
        if (z < minZ) minZ = z; if (z > maxZ) maxZ = z;
      }
      const cx = (minX + maxX) * 0.5;
      const cy = (minY + maxY) * 0.5;
      const cz = (minZ + maxZ) * 0.5;
      const spanX = Math.max(0.18, maxX - minX);
      const spanY = Math.max(0.18, maxY - minY);
      const spanZ = Math.max(0.12, maxZ - minZ);
      if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.flyTo === "function") {
        const targetZoom3d = clamp(1.9 / Math.max(Math.hypot(spanX, spanY, spanZ), 0.45), 0.85, 3.2);
        st.renderer3d.flyTo(cx, cy, cz, targetZoom3d, o);
        return;
      }
      const { w, h } = stageSize();
      const targetZoom = clamp(0.76 / Math.max(spanX, spanY, 0.24), 0.72, 3.5);
      const baseScale = Math.min(w, h) * 0.40 * targetZoom;
      // Offset gently away from the Probe Panel (right on desktop, bottom sheet on mobile)
      const panelOpen = Boolean(els.probePanel && !els.probePanel.hidden);
      const shiftX = panelOpen && w >= 900 ? 156 / baseScale : 0;
      const shiftY = panelOpen && w < 768 ? (h * 0.16) / baseScale : 0;
      flyToWorld(cx + shiftX, cy + shiftY, targetZoom, {
        wz: cz,
        savePrev: Boolean(o.savePrev),
        drawerOffset: false,
        durationMs: 520,
      });
    }

    function setProbeHover(memId, activeIdx) {
      const nextId = memId || "";
      const nextIdx = Number.isFinite(activeIdx) ? activeIdx : -1;
      if (st.probeHoverId === nextId && st.probeActiveIdx === nextIdx) return;
      st.probeHoverId = nextId;
      st.probeActiveIdx = nextIdx;
      if (els.probeList) {
        const cards = els.probeList.querySelectorAll(".atlas-probe-hit");
        for (let i = 0; i < cards.length; i += 1) {
          const isAct = i === nextIdx;
          cards[i].classList.toggle("is-active", isAct);
          cards[i].setAttribute("aria-selected", isAct ? "true" : "false");
        }
      }
      if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.setProbeHover === "function") {
        st.renderer3d.setProbeHover(st.probeHoverId);
      }
      markDirty();
    }

    function ensureStarVisibleByIdx(idx) {
      if (!st.vectorMask || idx < 0 || idx >= st.vectorMask.length) return false;
      if (st.vectorMask[idx]) return false;
      // Target star is hidden by active filters/legend/timeline — relax blocking filters automatically
      st.filters.scope = "";
      st.filters.bot = "";
      st.filters.person = "";
      st.filters.session = "";
      st.filters.type = "";
      st.filters.durabilityMin = 0;
      st.filters.minImportance = 0;
      st.filters.emotion = "";
      st.filters.legendIsolated = "";
      st.filters.legendMuted.clear();
      [els.fScope, els.fBot, els.fPerson, els.fSession, els.fType, els.fEmotion].forEach((e) => { if (e) e.value = ""; });
      if (els.fDur) els.fDur.value = "0";
      if (els.fImp) els.fImp.value = "0";
      if (els.fImpVal) els.fImpVal.textContent = "0%";
      if (st.tlMonths && st.tlMonths.length) {
        st.tlStartIdx = 0;
        st.tlEndIdx = st.tlMonths.length - 1;
        if (els.tlStart) els.tlStart.value = "0";
        if (els.tlEnd) els.tlEnd.value = String(st.tlEndIdx);
      }
      applyVectorFilters();
      return true;
    }

    async function focusMemorySelfHealing(memoryId, options) {
      const mid = String(memoryId || "").trim();
      if (!mid) return false;
      const idx = st.vectorIdToIdx.get(mid);
      if (idx === undefined) {
        if (typeof host.openMemory === "function") {
          host.openMemory(mid);
        }
        if (typeof host.toast === "function") {
          host.toast("该记忆当前未投影在星海点数内，已直接打开详情", "info");
        }
        return false;
      }
      const relaxed = ensureStarVisibleByIdx(idx);
      if (relaxed && typeof host.toast === "function") {
        host.toast("该记忆原本被筛选条件隐藏，已自动放宽筛选并定位", "info");
      }
      await selectMemoryByIdx(idx, options);
      return true;
    }

    function buildGeoSpotlightPayload(placeLabel, indices) {
      const vs = st.vectorData;
      const cols = vs && vs.columns;
      if (!cols || !Array.isArray(indices) || !indices.length) return null;
      const hits = [];
      const hitSet = new Set();
      let sx = 0;
      let sy = 0;
      let sz = 0;
      for (let i = 0; i < indices.length; i += 1) {
        const idx = indices[i];
        const mid = String((cols.id && cols.id[idx]) || "").trim();
        if (!mid || hitSet.has(mid)) continue;
        hitSet.add(mid);
        const x = Number(cols.x ? cols.x[idx] : 0) || 0;
        const y = Number(cols.y ? cols.y[idx] : 0) || 0;
        const z = Number(cols.z ? cols.z[idx] : 0) || 0;
        sx += x;
        sy += y;
        sz += z;
        hits.push({ memory_id: mid, score: 1.0, rank: hits.length + 1, x, y, z });
      }
      if (!hits.length) return null;
      const cnt = hits.length;
      const centroid = cnt >= 2 ? { x: sx / cnt, y: sy / cnt, z: sz / cnt } : null;
      return {
        query: placeLabel || "",
        mode: "geo_spotlight",
        dimension: st.dimMode,
        probe_point: centroid,
        hits,
        hitSet,
        isGeoSpotlight: true,
      };
    }

    function syncGeoSpotHud() {
      const gf = st.geoSpotFilter;
      if (!els.geoSpotPill) return;
      if (!gf || !Array.isArray(gf.indices) || !gf.indices.length) {
        els.geoSpotPill.hidden = true;
        if (els.root && els.root.classList) els.root.classList.remove("is-geo-spot-active");
        return;
      }
      const total = gf.indices.length;
      const label = gf.displayLabel || "关联地点";
      if (els.geoSpotLabel) {
        els.geoSpotLabel.textContent = "地点筛选：" + label + " · " + total + " 条";
        els.geoSpotLabel.title = "地点筛选：" + label + "（共 " + total + " 条关联记忆）";
      }
      if (els.geoSpotNav) els.geoSpotNav.hidden = total <= 1;
      if (els.geoSpotCounter) els.geoSpotCounter.textContent = (gf.cursor + 1) + "/" + total;
      els.geoSpotPill.hidden = false;
      if (els.root && els.root.classList) els.root.classList.add("is-geo-spot-active");
    }

    function syncActive3DSpotlight() {
      if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.setProbeResult === "function") {
        const activeSpot = st.probeResult || (st.geoSpotFilter && st.geoSpotFilter.spotlightObj) || null;
        st.renderer3d.setProbeResult(activeSpot);
      }
    }

    function clearGeoSpotlight(options) {
      const silent = Boolean(options && options.silent);
      if (!st.geoSpotFilter && !st.highlightMemoryIds.size) {
        syncGeoSpotHud();
        return;
      }
      st.geoSpotFilter = null;
      st.highlightMemoryIds.clear();
      syncGeoSpotHud();
      syncActive3DSpotlight();
      markDirty();
      if (!silent) announce("已清除地点筛选");
    }

    async function applyGeoSpotlight(matchInfo, options) {
      const indices = Array.isArray(matchInfo && matchInfo.indices) ? matchInfo.indices.slice() : [];
      const memoryIds = Array.isArray(matchInfo && matchInfo.memoryIds) ? matchInfo.memoryIds.slice() : [];
      if (!indices.length) return false;

      let relaxedAny = false;
      for (let i = 0; i < indices.length; i += 1) {
        if (ensureStarVisibleByIdx(indices[i])) relaxedAny = true;
      }
      const displayLabel = String(matchInfo.displayLabel || matchInfo.placeName || "关联地点").trim();
      const targetMid = String(matchInfo.focusMemoryId || "").trim();
      let cursor = 0;
      if (targetMid) {
        const foundPos = memoryIds.indexOf(targetMid);
        if (foundPos >= 0) cursor = foundPos;
      }

      if (st.probeResult) clearProbe();
      const spotlightObj = buildGeoSpotlightPayload(displayLabel, indices);
      st.geoSpotFilter = {
        geoPlaceId: String(matchInfo.geoPlaceId || "").trim(),
        placeName: String(matchInfo.placeName || "").trim(),
        displayLabel,
        memoryIds,
        indices,
        cursor,
        spotlightObj,
      };
      st.highlightMemoryIds = new Set(memoryIds);
      syncGeoSpotHud();
      syncActive3DSpotlight();
      markDirty();

      if (relaxedAny && typeof host.toast === "function") {
        host.toast("部分地点记忆原本被筛选条件隐藏，已自动放宽筛选并高亮", "info");
      }
      await selectMemoryByIdx(indices[cursor], options);
      announce("已定位地点「" + displayLabel + "」，共关联 " + indices.length + " 条记忆");
      return true;
    }

    async function stepGeoSpotlight(delta) {
      const gf = st.geoSpotFilter;
      if (!gf || !Array.isArray(gf.indices) || gf.indices.length <= 1) return;
      const total = gf.indices.length;
      gf.cursor = ((gf.cursor + delta) % total + total) % total;
      syncGeoSpotHud();
      await selectMemoryByIdx(gf.indices[gf.cursor]);
    }

    async function focusGeoPlaceSelfHealing(targetOrId, options) {
      const rawObj = targetOrId && typeof targetOrId === "object" ? targetOrId : { geoPlaceId: targetOrId };
      const extra = options && typeof options === "object" ? options : {};
      const gid = String(rawObj.geoPlaceId || rawObj.geo_place_id || extra.geoPlaceId || extra.geo_place_id || "").trim();
      const placeName = String(rawObj.placeName || rawObj.place_name || extra.placeName || extra.place_name || "").trim();
      const focusMemoryId = String(rawObj.memoryId || rawObj.memory_id || extra.memoryId || extra.memory_id || "").trim();
      if (!gid && !placeName) {
        if (focusMemoryId) return focusMemorySelfHealing(focusMemoryId, options);
        return false;
      }

      // Stage 1 (geo_index exact place_id) & Stage 2a/2b (geo_name_index + local label scan)
      const localMatch = resolveGeoPlaceMatches(st.vectorData, st.vectorIdToIdx, {
        geoPlaceId: gid,
        placeName,
        memoryId: focusMemoryId,
      });
      if (localMatch.indices.length > 0) {
        return applyGeoSpotlight(
          {
            geoPlaceId: gid,
            placeName,
            displayLabel: localMatch.displayLabel || placeName || "关联地点",
            memoryIds: localMatch.memoryIds,
            indices: localMatch.indices,
            focusMemoryId,
          },
          options
        );
      }

      // Stage 2c: Silent unified search (prefer human-readable placeName; fallback to geo_place_id
      // against backend json_extract($.geo_place_id) without EVER touching probeInput!)
      if (host && typeof host.apiGet === "function") {
        const remoteQueries = [];
        if (placeName) remoteQueries.push(placeName);
        if (gid && gid !== placeName) remoteQueries.push(gid);
        for (let qIdx = 0; qIdx < remoteQueries.length; qIdx += 1) {
          try {
            const res = await host.apiGet(
              "/search/unified?q=" + encodeURIComponent(remoteQueries[qIdx]) + "&types=memory&limit=20"
            );
            const payload = res && res.data && typeof res.data === "object" ? res.data : res;
            const mems = payload && Array.isArray(payload.memories) ? payload.memories : [];
            const foundIds = [];
            const foundIndices = [];
            const seen = new Set();
            for (let i = 0; i < mems.length; i += 1) {
              const mid = String((mems[i] && mems[i].id) || "").trim();
              if (!mid || seen.has(mid)) continue;
              const idx = st.vectorIdToIdx.get(mid);
              if (idx !== undefined) {
                seen.add(mid);
                foundIds.push(mid);
                foundIndices.push(idx);
              }
            }
            if (foundIndices.length > 0) {
              return applyGeoSpotlight(
                {
                  geoPlaceId: gid,
                  placeName,
                  displayLabel: placeName || "关联地点",
                  memoryIds: foundIds,
                  indices: foundIndices,
                  focusMemoryId,
                },
                options
              );
            }
            if (mems.length > 0 && mems[0] && mems[0].id) {
              return focusMemorySelfHealing(String(mems[0].id), options);
            }
          } catch (_) { /* 继续下一回退或进入温和空态 */ }
        }
      }

      if (focusMemoryId) {
        return focusMemorySelfHealing(focusMemoryId, options);
      }

      // Stage 3: Gentle non-destructive empty state (never stuff machine place_id into probeInput!)
      clearGeoSpotlight({ silent: true });
      if (typeof host.toast === "function") {
        const labelText = placeName ? "「" + placeName + "」" : "该地点";
        host.toast(labelText + "暂未沉淀关联记忆，可在对话或地图回忆胶囊中记录", "info");
      }
      return false;
    }

    function openProbeHitAt(hitIdx) {
      const pr = st.probeResult;
      if (!pr || !Array.isArray(pr.hits) || hitIdx < 0 || hitIdx >= pr.hits.length) return;
      const hit = pr.hits[hitIdx];
      if (hit.kind === "graph_node" && hit.node) {
        st.probeActiveIdx = hitIdx;
        st.probeHoverId = hit.memory_id;
        selectGraphNode(hit.node);
        return;
      }
      const idx = st.vectorIdToIdx.get(hit.memory_id);
      if (idx === undefined || hit.in_canvas === false) {
        st.probeActiveIdx = hitIdx;
        st.probeHoverId = hit.memory_id;
        if (typeof host.openMemory === "function") {
          host.openMemory(hit.memory_id);
        }
        if (typeof host.toast === "function") {
          host.toast("该记忆当前未投影在星海点数内，已直接打开详情", "info");
        }
        return;
      }
      st.probeActiveIdx = hitIdx;
      st.probeHoverId = hit.memory_id;
      st.probeReturnOpen = true;
      if (els.probePanel) els.probePanel.hidden = true;
      const relaxed = ensureStarVisibleByIdx(idx);
      if (relaxed && typeof host.toast === "function") {
        host.toast("该记忆原本被筛选条件隐藏，已自动放宽筛选并定位", "info");
      }
      selectMemoryByIdx(idx);
    }

    function renderProbePanel() {
      const pr = st.probeResult;
      if (!els.probePanel || !els.probeList) return;
      if (!pr) {
        els.probePanel.hidden = true;
        return;
      }
      const hits = Array.isArray(pr.hits) ? pr.hits : [];
      if (els.probeTitle) {
        els.probeTitle.textContent = "“" + (pr.query || "") + "”";
        els.probeTitle.title = pr.query || "";
      }
      if (els.probeMetaRow) {
        const isVec = pr.mode === "vector";
        const isGraph = pr.mode === "graph";
        const engineText = isGraph
          ? "关系网匹配"
          : isVec
            ? "语义向量" + (pr.dimension > 0 ? " · " + pr.dimension + "D" : "")
            : "关键词回退";
        els.probeMetaRow.innerHTML =
          '<span class="atlas-probe-engine-pill ' + (isVec ? "is-vector" : "is-fallback") + '">' + esc(engineText) + "</span>" +
          '<span class="atlas-probe-count-pill">命中 ' + hits.length + " 条</span>" +
          (hits.length ? '<span class="atlas-probe-kbd-hint">↑↓ 浏览 · ⏎ 查看</span>' : "");
      }
      if (els.probeFocusAllBtn) {
        els.probeFocusAllBtn.disabled = !hits.length && !pr.probe_point;
      }

      const vs = st.vectorData;
      const cols = vs && vs.columns;
      const clusterMap = new Map();
      if (vs && Array.isArray(vs.clusters)) {
        for (let i = 0; i < vs.clusters.length; i += 1) {
          clusterMap.set(vs.clusters[i].id, vs.clusters[i].label || "");
        }
      }

      els.probeList.innerHTML = hits.length
        ? hits
            .map((h, i) => {
              const rank = Number(h.rank || i + 1);
              const isTop3 = rank <= 3;
              const pct = Math.round(clamp(Number(h.score || 0), 0, 1) * 100);
              const barPct = clamp(pct, 6, 100);
              const vIdx = st.vectorIdToIdx.get(h.memory_id);
              const dotRgb = vIdx !== undefined ? vectorPointColor(vIdx) : st.tokens.accent;
              const dotCss = "rgb(" + dotRgb[0] + "," + dotRgb[1] + "," + dotRgb[2] + ")";
              const clusterName =
                vIdx !== undefined && cols && cols.c
                  ? clusterMap.get(cols.c[vIdx]) || ""
                  : "";
              const scopeName = SCOPE_LABELS[h.scope] || h.scope || "";
              const shortDate = formatProbeShortDate(
                h.occurred_at,
                vIdx !== undefined && cols && cols.ts ? cols.ts[vIdx] : 0
              );
              const metaStr = [clusterName, scopeName, shortDate].filter(Boolean).join(" · ");
              const excerpt = stripRedundantFactPrefix(h.snippet || h.memory_id);
              const isPin = String(h.durability || "") === "pinned";
              const mTypeLbl =
                (host.TYPE_LABEL && host.TYPE_LABEL[h.memory_type]) ||
                (h.memory_type ? String(h.memory_type) : "");
              const offCanvas = hitIsOffCanvas(h, vIdx);
              const tagHtml = isPin
                ? '<span class="atlas-probe-tag is-pin">' + atlasIcon("pinFilled", "is-xs") + "<span>置顶</span></span>"
                : offCanvas
                  ? '<span class="atlas-probe-tag">未投影 · 直看详情</span>'
                  : mTypeLbl
                    ? '<span class="atlas-probe-tag">' + esc(mTypeLbl) + "</span>"
                    : "";
              const routeChipsHtml = renderProbeRouteChipsHtml(h);
              const isAct = i === st.probeActiveIdx;
              return (
                '<button class="atlas-probe-hit' + (isTop3 ? " is-top3" : "") + (isAct ? " is-active" : "") + '" type="button" role="option" aria-selected="' + (isAct ? "true" : "false") + '" data-probe-mem="' + esc(h.memory_id) + '" data-probe-idx="' + i + '">' +
                  '<div class="atlas-probe-hit-head">' +
                    '<div class="atlas-probe-hit-meta-wrap">' +
                      '<span class="atlas-probe-rank' + (isTop3 ? " is-top3" : "") + '">#' + rank + "</span>" +
                      '<span class="atlas-probe-dot" style="--probe-dot:' + dotCss + '"></span>' +
                      '<span class="atlas-probe-meta">' + esc(metaStr || "记忆片段") + "</span>" +
                    "</div>" +
                    '<span class="atlas-probe-hit-score">' + pct + "%</span>" +
                  "</div>" +
                  '<div class="atlas-probe-meter"><div class="atlas-probe-meter-fill" style="width:' + barPct + '%"></div></div>' +
                  '<div class="atlas-probe-hit-text">' + esc(excerpt) + "</div>" +
                  routeChipsHtml +
                  '<div class="atlas-probe-hit-foot">' +
                    tagHtml +
                    '<span class="atlas-probe-go">查看详情 ›</span>' +
                  "</div>" +
                "</button>"
              );
            })
            .join("")
        : '<div class="atlas-probe-empty">没有命中匹配的记忆<br/>可以换个关键词或更具体的说法再试。</div>';

      els.probePanel.hidden = false;
      els.probeList.querySelectorAll("[data-probe-mem]").forEach((btn) => {
        const hitIdx = Number(btn.dataset.probeIdx || 0);
        const memId = btn.dataset.probeMem || "";
        btn.addEventListener("pointerenter", () => setProbeHover(memId, hitIdx));
        btn.addEventListener("focus", () => setProbeHover(memId, hitIdx));
        btn.addEventListener("click", () => openProbeHitAt(hitIdx));
      });
    }

    function hitIsOffCanvas(hit, vIdx) {
      if (!hit || hit.kind === "graph_node") return false;
      return hit.in_canvas === false || vIdx === undefined;
    }

    function clearProbe() {
      st.probeResult = null;
      st.probeHoverId = "";
      st.probeActiveIdx = -1;
      st.probeReturnOpen = false;
      if (els.probeInput) els.probeInput.value = "";
      if (els.probeClear) els.probeClear.hidden = true;
      if (els.probePanel) els.probePanel.hidden = true;
      if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.setProbeResult === "function") {
        const fallbackSpot = st.geoSpotFilter && st.geoSpotFilter.spotlightObj ? st.geoSpotFilter.spotlightObj : null;
        st.renderer3d.setProbeResult(fallbackSpot);
      }
      markDirty();
    }

    /* ---------- Collector-Grade Postcard Studio (Live Framed Preview + 2× HD PNG) ---------- */
    function renderPostcardToCanvas(targetCanvas, outScale) {
      if (!targetCanvas) return;
      const ratioMap = {
        "16:9": [960, 540],
        "4:3": [840, 630],
        "9:16": [540, 960],
      };
      const [baseW, baseH] = ratioMap[st.pcRatio] || ratioMap["4:3"];
      const sc = outScale || 1;
      targetCanvas.width = Math.round(baseW * sc);
      targetCanvas.height = Math.round(baseH * sc);
      const ctx = targetCanvas.getContext("2d");
      if (!ctx) return;
      ctx.save();
      ctx.scale(sc, sc);

      const t = st.tokens;
      const isDark = !t.isLight;
      const showFrame = !els.pcFrame || els.pcFrame.checked;
      const showStats = !els.pcStats || els.pcStats.checked;
      const showSeal = !els.pcSeal || els.pcSeal.checked;
      const titleText = (els.pcTitle && els.pcTitle.value.trim()) || "记忆星图";
      const quoteText = (els.pcQuote && els.pcQuote.value.trim()) || "";

      // Backdrop gradient matching active stage & 14-palette accent
      const bgGrad = ctx.createRadialGradient(baseW * 0.5, baseH * 0.42, 20, baseW * 0.5, baseH * 0.5, Math.max(baseW, baseH) * 0.78);
      if (isDark) {
        bgGrad.addColorStop(0, rgba(t.space2, 1));
        bgGrad.addColorStop(0.62, rgba(t.space1, 1));
        bgGrad.addColorStop(1, rgba(t.bg, 1));
      } else {
        bgGrad.addColorStop(0, rgba(t.surface, 1));
        bgGrad.addColorStop(0.65, rgba(t.space1, 1));
        bgGrad.addColorStop(1, rgba(t.space2, 1));
      }
      ctx.fillStyle = bgGrad;
      ctx.fillRect(0, 0, baseW, baseH);

      // Force synchronous 3D redraw right before snapshot capture (with calibrated radial backdrop!)
      if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.render === "function") {
        st.renderer3d.render(performance.now(), { backdrop: true });
      }
      const srcCanvas = st.dimMode === "3d" && els.canvas3d && !els.canvas3d.hidden ? els.canvas3d : els.canvas2d;
      const pad = showFrame ? 24 : 0;
      const footH = showStats ? 96 : 64;
      const artX = pad;
      const artY = pad;
      const artW = baseW - pad * 2;
      const artH = baseH - pad * 2 - footH;

      // Draw starfield canvas with crisp center-cover crop
      if (srcCanvas && srcCanvas.width > 0 && srcCanvas.height > 0) {
        const srcAspect = srcCanvas.width / srcCanvas.height;
        const dstAspect = artW / Math.max(1, artH);
        let sx = 0, sy = 0, sw = srcCanvas.width, sh = srcCanvas.height;
        if (srcAspect > dstAspect) {
          sw = srcCanvas.height * dstAspect;
          sx = (srcCanvas.width - sw) * 0.5;
        } else {
          sh = srcCanvas.width / dstAspect;
          sy = (srcCanvas.height - sh) * 0.5;
        }
        ctx.save();
        ctx.beginPath();
        if (ctx.roundRect) ctx.roundRect(artX, artY, artW, artH, showFrame ? 10 : 0);
        else ctx.rect(artX, artY, artW, artH);
        ctx.clip();
        try {
          ctx.drawImage(srcCanvas, sx, sy, sw, sh, artX, artY, artW, artH);
          // Composite synchronized 3D HUD label canvas so exported 3D postcards include ALL crisp labels & leader lines!
          if (
            st.dimMode === "3d" &&
            els.hudCanvas3d &&
            els.hudCanvas3d.width > 0 &&
            els.hudCanvas3d.height > 0
          ) {
            const hScaleX = els.hudCanvas3d.width / Math.max(1, srcCanvas.width);
            const hScaleY = els.hudCanvas3d.height / Math.max(1, srcCanvas.height);
            ctx.drawImage(
              els.hudCanvas3d,
              sx * hScaleX,
              sy * hScaleY,
              sw * hScaleX,
              sh * hScaleY,
              artX,
              artY,
              artW,
              artH
            );
          }
        } catch (_) { /* 忽略离屏限制 */ }
        // Subtle vignette blend into postcard footer
        const fadeH = 44;
        const vGrad = ctx.createLinearGradient(0, artY + artH - fadeH, 0, artY + artH);
        vGrad.addColorStop(0, rgba(t.space1, 0));
        vGrad.addColorStop(1, rgba(t.space1, 0.72));
        ctx.fillStyle = vGrad;
        ctx.fillRect(artX, artY + artH - fadeH, artW, fadeH);
        ctx.restore();
      }

      // Editorial border frame
      if (showFrame) {
        ctx.strokeStyle = rgba(t.accent, isDark ? 0.34 : 0.42);
        ctx.lineWidth = 1.25;
        ctx.strokeRect(14, 14, baseW - 28, baseH - 28);
        ctx.strokeStyle = rgba(t.accent, isDark ? 0.16 : 0.22);
        ctx.lineWidth = 0.75;
        ctx.strokeRect(artX, artY, artW, artH);
      }

      // Footer Editorial Typography
      const textLeft = pad + 8;
      const titleY = artY + artH + 34;
      ctx.fillStyle = rgba(t.text, 0.96);
      ctx.font = "600 21px 'Noto Serif SC', 'Songti SC', Georgia, system-ui, serif";
      ctx.textAlign = "left";
      ctx.textBaseline = "alphabetic";
      ctx.fillText(titleText, textLeft, titleY);

      if (quoteText) {
        ctx.fillStyle = rgba(t.text2, 0.88);
        ctx.font = "400 12.5px system-ui, sans-serif";
        ctx.fillText(quoteText, textLeft, titleY + 22);
      }

      if (showStats) {
        const ov = st.overview || {};
        const memCount = (st.vectorData && st.vectorData.count) || ov.recallable_count || 0;
        const personCount = ov.person_count || (st.vectorData && st.vectorData.person_dict && st.vectorData.person_dict.length) || 0;
        const topicCount = (ov.node_counts && ov.node_counts.topic) || 0;
        const statParts = [];
        if (memCount) statParts.push(memCount.toLocaleString("zh-CN") + " 条记忆");
        if (personCount) statParts.push(personCount + " 位关联人物");
        if (topicCount) statParts.push(topicCount + " 个主题");
        const palName = PALETTE_ZH[t.palette] || t.palette;
        statParts.push("色盘 · " + palName);
        ctx.fillStyle = rgba(t.text3, 0.92);
        ctx.font = "500 11.5px system-ui, sans-serif";
        ctx.fillText(statParts.join("  ·  "), textLeft, artY + artH + footH - 12);
      }

      // Traditional Chinese Seal Stamp matching active palette
      if (showSeal) {
        const sealSize = 40;
        const sealX = baseW - pad - sealSize - 6;
        const sealY = artY + artH + Math.max(12, (footH - sealSize) * 0.5);
        const sealColor = isDark ? mixRgb(t.danger, t.gold, 0.25) : mixRgb(t.danger, [175, 42, 42], 0.5);
        ctx.save();
        ctx.strokeStyle = rgba(sealColor, 0.92);
        ctx.lineWidth = 1.8;
        if (ctx.roundRect) {
          ctx.beginPath();
          ctx.roundRect(sealX, sealY, sealSize, sealSize, 5);
          ctx.stroke();
        } else {
          ctx.strokeRect(sealX, sealY, sealSize, sealSize);
        }
        ctx.fillStyle = rgba(sealColor, 0.14);
        ctx.fillRect(sealX + 2, sealY + 2, sealSize - 4, sealSize - 4);
        ctx.fillStyle = rgba(sealColor, 0.96);
        ctx.font = "700 13px 'Noto Serif SC', 'STKaiti', serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText("记忆", sealX + sealSize * 0.5, sealY + 13);
        ctx.fillText("星图", sealX + sealSize * 0.5, sealY + 28);
        ctx.restore();
      }

      ctx.restore();
    }

    function getModalFocusables(modalEl) {
      if (!modalEl || typeof modalEl.querySelectorAll !== "function") return [];
      const selector = 'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])';
      return Array.from(modalEl.querySelectorAll(selector)).filter((el) => {
        if (!el || el.hidden) return false;
        if (typeof el.getBoundingClientRect === "function") {
          const r = el.getBoundingClientRect();
          if (r && r.width === 0 && r.height === 0 && typeof window !== "undefined") return false;
        }
        return true;
      });
    }

    function getActiveAtlasModal() {
      if (els.defaultsModal && !els.defaultsModal.hidden) return els.defaultsModal;
      if (els.postcardModal && !els.postcardModal.hidden) return els.postcardModal;
      if (els.shortcuts && !els.shortcuts.hidden) return els.shortcuts;
      return null;
    }

    function openAtlasModal(modalEl) {
      if (!modalEl) return;
      modalEl._returnFocusEl = typeof document !== "undefined" ? document.activeElement : null;
      const isNarrowViewport = typeof window !== "undefined" && Number(window.innerWidth || 0) > 0 && Number(window.innerWidth || 0) <= 768;
      if (isNarrowViewport && typeof document !== "undefined") {
        const openDrawer = document.getElementById("drawer");
        if (openDrawer && openDrawer.classList && openDrawer.classList.contains("is-open")) {
          if (typeof closePeekDrawer === "function") {
            closePeekDrawer(false);
          } else if (typeof host.closeDrawer === "function") {
            host.closeDrawer();
          } else {
            openDrawer.classList.remove("is-open");
          }
        }
      }
      modalEl.hidden = false;
      if (typeof document !== "undefined" && document.body && document.body.classList) {
        document.body.classList.add("is-atlas-modal-open");
      }
      const focusFirst = () => {
        if (st.disposed || modalEl.hidden) return;
        const focusables = getModalFocusables(modalEl);
        const first = focusables[0];
        if (first && typeof first.focus === "function") {
          try { first.focus({ preventScroll: true }); } catch (_) { first.focus(); }
        }
      };
      if (typeof requestAnimationFrame === "function") requestAnimationFrame(focusFirst);
      else focusFirst();
    }

    function closeAtlasModal(modalEl) {
      if (!modalEl) return;
      modalEl.hidden = true;
      if (typeof document !== "undefined" && document.body && document.body.classList && !getActiveAtlasModal()) {
        document.body.classList.remove("is-atlas-modal-open");
      }
      const ret = modalEl._returnFocusEl;
      modalEl._returnFocusEl = null;
      if (ret && typeof ret.focus === "function" && (typeof document === "undefined" || !document.contains || document.contains(ret))) {
        try { ret.focus({ preventScroll: true }); } catch (_) { ret.focus(); }
      }
    }

    function openPostcardStudio() {
      if (!els.postcardModal) return;
      openAtlasModal(els.postcardModal);
      renderPostcardToCanvas(els.pcPreview, 1);
    }

    function downloadPostcardPng() {
      const hiRes = document.createElement("canvas");
      renderPostcardToCanvas(hiRes, 2);
      const url = hiRes.toDataURL("image/png");
      const a = document.createElement("a");
      a.href = url;
      a.download = "memory-atlas-" + st.pcRatio.replace(":", "x") + "-" + new Date().toISOString().slice(0, 10) + ".png";
      a.click();
      if (typeof host.toast === "function") host.toast("已保存 2× 高清图版 (PNG)", "ok");
    }

    let hullsExportLoadPromise = null;
    function ensureHullsExportModule() {
      const cached = resolveHullsExportApi();
      if (cached) return Promise.resolve(cached);
      if (hullsExportLoadPromise) return hullsExportLoadPromise;
      if (typeof location === "undefined" || !location.href) return Promise.resolve(null);
      try {
        const search = typeof host.currentPageSearch === "function" ? host.currentPageSearch() : (location.search || "");
        const params = new URLSearchParams(search);
        params.set("v", ATLAS_ASSET_VERSION || "2.6.16-r309");
        const modUrl = new URL("./atlas-hulls-export.js?" + params.toString(), location.href).href;
        hullsExportLoadPromise = import(modUrl)
          .then((mod) => {
            const api = (mod && (mod.default || mod)) || root.__MEMORY_ATLAS_HULLS_EXPORT__ || null;
            if (api) {
              root.__MEMORY_ATLAS_HULLS_EXPORT__ = api;
              _cachedHullsExportApi = api;
            } else {
              hullsExportLoadPromise = null;
            }
            if (!st.disposed && st.showHulls && st.dimMode === "2d") {
              st.baseKey = "";
              markDirty();
            }
            return api;
          })
          .catch(() => {
            hullsExportLoadPromise = null;
            return null;
          });
        return hullsExportLoadPromise;
      } catch (_) {
        hullsExportLoadPromise = null;
        return Promise.resolve(null);
      }
    }

    function countExportableNodes(payload) {
      if (!payload || typeof payload !== "object") return 0;
      if (payload.view_mode === "graph") {
        return Array.isArray(payload.nodes) ? payload.nodes.length : 0;
      }
      return Array.isArray(payload.items) ? payload.items.length : 0;
    }

    function exportSubgraphJson() {
      const payload = buildExportSubgraph(st);
      if (countExportableNodes(payload) <= 0) {
        if (typeof host.toast === "function") host.toast("当前无可导出的星图节点", "ok");
        return false;
      }
      const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "memory-atlas-" + st.viewMode + "-" + new Date().toISOString().slice(0, 10) + ".json";
      a.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      if (typeof host.toast === "function") host.toast("已导出当前星图结构化数据 (JSON)", "ok");
      return true;
    }

    async function exportSubgraphXml(format) {
      const payload = buildExportSubgraph(st);
      if (countExportableNodes(payload) <= 0) {
        if (typeof host.toast === "function") host.toast("当前无可导出的星图节点", "ok");
        return false;
      }
      const isGexf = format === "gexf";
      const api = await ensureHullsExportModule();
      if (st.disposed) return false;
      const fnName = isGexf ? "buildAtlasGexf" : "buildAtlasGraphML";
      if (!api || typeof api[fnName] !== "function") {
        if (typeof host.toast === "function") {
          host.toast("星图导出模块加载失败，请重试", "error");
        }
        return false;
      }
      const exportOpts = { tokens: st.tokens, palette: st.tokens.clusterPalette, nodeColors: st.tokens.nodeColors };
      const xml = isGexf ? buildExportGexf(payload, exportOpts) : buildExportGraphML(payload, exportOpts);
      const mime = isGexf ? "application/gexf+xml;charset=utf-8" : "application/graphml+xml;charset=utf-8";
      const ext = isGexf ? "gexf" : "graphml";
      const ts = new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);
      const blob = new Blob([xml], { type: mime });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "memory-atlas-" + st.viewMode + "-" + ts + "." + ext;
      a.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      if (typeof host.toast === "function") {
        host.toast(isGexf ? "已导出当前图谱标准文件 (GEXF)" : "已导出当前图谱标准文件 (GraphML)", "ok");
      }
      return true;
    }

    /* ---------- 3D Lazy-Loading Engine Bridge ---------- */
    function sync3DSelection() {
      if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.setSelection === "function") {
        let enriched = st.selected;
        if (st.selected && st.selected.kind === "memory") {
          enriched = Object.assign({}, st.selected, {
            neighbors: st.selected.neighbors || getVectorFocusNeighbors(st.selected.index, 8),
            hopDepth: st.selected.hopDepth || st.hopDepth || 1,
          });
        } else if (st.selected && st.selected.kind === "node") {
          enriched = Object.assign({}, st.selected, {
            hopDepth: st.selected.hopDepth || st.hopDepth || 1,
          });
        }
        st.renderer3d.setSelection(enriched);
      }
    }

    function recreateCanvas3D(visible) {
      const old = els.canvas3d;
      if (!old) return null;
      if (old.parentNode && typeof document !== "undefined" && typeof document.createElement === "function") {
        const fresh = document.createElement("canvas");
        fresh.className = old.className || "atlas-canvas-3d";
        fresh.id = old.id || "atlasCanvas3d";
        fresh.setAttribute("tabindex", "0");
        fresh.setAttribute("role", old.getAttribute("role") || "img");
        fresh.setAttribute("aria-label", old.getAttribute("aria-label") || "记忆星图三维空间画布");
        fresh.hidden = !visible;
        old.parentNode.replaceChild(fresh, old);
        els.canvas3d = fresh;
        return fresh;
      }
      old.hidden = !visible;
      return old;
    }

    async function switchDimension(nextDim) {
      if (st.disposed) return;
      clearHoverAndTooltip();
      const target = nextDim === "3d" ? "3d" : "2d";
      if (target === st.dimMode && (target === "2d" || st.renderer3d)) return;

      if (target === "2d") {
        if (st.renderer3d && typeof st.renderer3d.dispose === "function") {
          st.renderer3d.dispose();
          st.renderer3d = null;
          // Dispose invokes WEBGL_lose_context; swap in a fresh canvas so next 3D entry never hits a lost context
          recreateCanvas3D(false);
        }
        st.dimMode = "2d";
        if (els.canvas3d) els.canvas3d.hidden = true;
        if (els.hudCanvas3d) els.hudCanvas3d.hidden = true;
        if (els.compass3d) els.compass3d.hidden = true;
        if (els.canvas2d) els.canvas2d.hidden = false;
        if (els.overlayLabels) els.overlayLabels.innerHTML = "";
        syncModeButtons();
        resizeCanvases();
        if (st.viewMode === "vector" && st.tlMonths.length > 1 && (st.tlStartIdx > 0 || st.tlEndIdx < st.tlMonths.length - 1)) {
          applyTimelineRange();
        }
        markDirty();
        return;
      }

      if (st.switching3d) return;
      st.switching3d = true;
      try {
        let engineFactory = root.MemoryAtlas3D;
        if (!engineFactory) {
          const search = typeof host.currentPageSearch === "function" ? host.currentPageSearch() : (location.search || "");
          engineFactory = await prewarmAtlas3DEngine(search);
          if (st.disposed) return;
        }
        if (st.disposed) return;
        if (!engineFactory || typeof engineFactory.create !== "function") {
          throw new Error("3D 引擎模块暂未加载");
        }
        // Always mount WebGL2 onto a brand-new, visible canvas (prevents lost-context & 0x0 hidden-canvas issues)
        const canvas3d = recreateCanvas3D(true);
        const { w, h } = stageSize();
        const instance = engineFactory.create({
          canvas: canvas3d,
          hudCanvas: els.hudCanvas3d,
          overlayLabels: els.overlayLabels,
          tokens: st.tokens,
          stageTheme: st.stageTheme,
          starColorway: st.starColorway,
          dpr: effectiveDpr(),
          hudDpr: effectiveHudDpr(),
          width: w,
          height: h,
          reducedMotion,
          motionEnabled: st.motionEnabled,
          showNebula: st.showNebula,
          showHulls: st.showHulls,
          labelDensity: st.labelDensity,
          perfTier: st.perfTier,
          edgeStyle: st.edgeStyle,
          edgeBrightness: st.edgeBrightness,
          onNeedFrame: markDirty,
          onCompassChange: (yaw) => {
            if (els.compassNeedle) {
              els.compassNeedle.style.transform = "rotate(" + (-yaw).toFixed(4) + "rad)";
            }
          },
          onSelect: (hit) => {
            if (!hit) closePeekDrawer(true);
            else if (hit.kind === "memory") selectMemoryByIdx(hit.index);
            else if (hit.kind === "node") selectGraphNode(hit.data);
          },
          onHover: (hit, sx, sy) => {
            if (!hit || st.pointerOverDrawer) {
              st.hovered = null;
              hideTooltip();
              return;
            }
            st.hovered = hit;
            scheduleHoverPreview(hit, sx, sy);
          },
          onContextRestored: () => {
            markDirty();
            announce("WebGL2 三维上下文已自动恢复");
          },
          onContextLost: () => {
            if (st.disposed) return;
            if (typeof host.toast === "function") {
              host.toast("WebGL2 上下文不可用，已平滑切换回平面 2D 星图", "ok");
            }
            switchDimension("2d");
          },
        });
        if (st.disposed) {
          if (instance && typeof instance.dispose === "function") {
            try { instance.dispose(); } catch (_) { /* ignore */ }
          }
          return;
        }
        st.renderer3d = instance;
        st.dimMode = "3d";
        // Auto-detect software rasterizers (SwiftShader / llvmpipe / Basic Render Driver) and engage eco tier (DPR=1)
        const rStats = typeof instance.getRenderStats === "function" ? instance.getRenderStats() : null;
        if (rStats && rStats.isSoftwareRenderer) {
          st.softwareRendererDetected = true;
          if (!st.hasCustomPerfTier && !SESSION_CACHE.userOverrodeQuality && st.perfTier !== "eco") {
            st.perfTier = "eco";
            if (typeof instance.setPerfTier === "function") instance.setPerfTier("eco");
            if (typeof instance.resize === "function") instance.resize(w, h, 1, effectiveHudDpr());
          }
        }
        if (els.canvas2d) els.canvas2d.hidden = true;
        if (els.canvas3d) els.canvas3d.hidden = false;
        if (els.hudCanvas3d) els.hudCanvas3d.hidden = false;
        if (els.compass3d) els.compass3d.hidden = false;
        sync3DData();
        syncModeButtons();
        markDirty();
      } catch (err) {
        if (st.disposed) return;
        if (els.canvas3d) els.canvas3d.hidden = true;
        if (els.hudCanvas3d) els.hudCanvas3d.hidden = true;
        if (els.compass3d) els.compass3d.hidden = true;
        if (typeof host.toast === "function") {
          host.toast("当前环境暂不支持 WebGL2 3D（" + (err && err.message ? err.message : "已回退 2D") + "）", "ok");
        }
        switchDimension("2d");
      } finally {
        st.switching3d = false;
      }
    }

    function sync3DData() {
      if (!st.renderer3d) return;
      const run = () => {
        if (typeof st.renderer3d.setPerfTier === "function") {
          st.renderer3d.setPerfTier(st.perfTier);
        }
        if (typeof st.renderer3d.setEdgeDensity === "function") {
          st.renderer3d.setEdgeDensity(st.edgeDensity);
        }
        if (typeof st.renderer3d.setEdgeStyle === "function") {
          st.renderer3d.setEdgeStyle(st.edgeStyle);
        }
        if (typeof st.renderer3d.setEdgeBrightness === "function") {
          st.renderer3d.setEdgeBrightness(st.edgeBrightness);
        }
        if (typeof st.renderer3d.setShowNebula === "function") {
          st.renderer3d.setShowNebula(st.showNebula);
        }
        if (typeof st.renderer3d.setShowHulls === "function") {
          st.renderer3d.setShowHulls(st.showHulls);
        }
        if (typeof st.renderer3d.setLabelDensity === "function") {
          st.renderer3d.setLabelDensity(st.labelDensity);
        }
        if (typeof st.renderer3d.setStarColorway === "function") {
          st.renderer3d.setStarColorway(st.starColorway);
        }
        if (typeof st.renderer3d.setTokens === "function") {
          st.renderer3d.setTokens(st.tokens, st.stageTheme);
        }
        if (st.viewMode === "vector" && st.vectorData && typeof st.renderer3d.setVectorData === "function") {
          st.renderer3d.setVectorData(st.vectorData, st.vectorMask, st.filters.colorBy);
          if (
            st.tlMonths.length > 1 &&
            (st.tlMinNorm > 0 || st.tlCursorNorm < 0.995) &&
            typeof st.renderer3d.setTimelineCutoff === "function"
          ) {
            st.renderer3d.setTimelineCutoff(st.tlMinNorm, st.tlCursorNorm, 0);
          }
        } else if (st.viewMode === "graph" && st.graphData && typeof st.renderer3d.setGraphData === "function") {
          st.renderer3d.setGraphData(st.graphData, st.visibleNodeIds);
        }
        const activeSpot = st.probeResult || (st.geoSpotFilter && st.geoSpotFilter.spotlightObj) || null;
        if (activeSpot && typeof st.renderer3d.setProbeResult === "function") {
          st.renderer3d.setProbeResult(activeSpot);
        }
        sync3DSelection();
      };
      if (typeof st.renderer3d.batch === "function") st.renderer3d.batch(run);
      else run();
    }

    /* ---------- Data Fetching Pipelines (Session Cache + IndexedDB + SWR + Perf-Tier Sync) ---------- */
    function setRevalidatingIndicator(active) {
      if (!els.syncChip) return;
      const nextHidden = !active;
      if (els.syncChip.hidden !== nextHidden) {
        els.syncChip.hidden = nextHidden;
        if (st.legendItems && st.legendItems.length) fitLegendStrip();
      }
    }

    function stopSwrPoll() {
      if (st.swrPollTimer) {
        clearTimeout(st.swrPollTimer);
        st.swrPollTimer = 0;
      }
      st.swrPollAttempts = 0;
    }

    function scheduleSwrPoll(kind, targetLiveRev) {
      if (st.disposed || !targetLiveRev) return;
      if (st.swrPollTimer) return;
      if (st.swrPollAttempts >= 12) {
        setRevalidatingIndicator(false);
        return;
      }
      st.swrPollAttempts += 1;
      st.swrPollTimer = setTimeout(async () => {
        st.swrPollTimer = 0;
        if (st.disposed) return;
        try {
          const ov = await host.apiGet("/atlas/overview");
          if (st.disposed || !ov) return;
          st.overview = ov;
          SESSION_CACHE.overview = ov;
          applyServerPerfTier(ov.perf_tier);
          const readyRev = kind === "graph" ? Number(ov.graph_cache_revision || 0) : Number(ov.cache_revision || 0);
          if (!ov.revalidating || readyRev >= targetLiveRev) {
            setRevalidatingIndicator(false);
            st.swrPollAttempts = 0;
            if (kind === "vector" && st.viewMode === "vector") {
              const needsVectorSwap =
                !st.vectorData ||
                Boolean(st.vectorData.is_stale) ||
                Boolean(st.vectorData.revalidating) ||
                Number(st.vectorData.revision || 0) < readyRev;
              if (needsVectorSwap) {
                await loadVectorSpace({ silent: true, skipLocal: true });
              }
            } else if (kind === "graph" && st.viewMode === "graph") {
              const needsGraphSwap =
                !st.graphData ||
                Boolean(st.graphData.is_stale) ||
                Boolean(st.graphData.revalidating) ||
                Number(st.graphData.revision || 0) < readyRev;
              if (needsGraphSwap) {
                await loadGraph(st.graphTier === "full" ? "full" : "macro", { silent: true, confirmed: true, skipLocal: true });
              }
            }
          } else {
            scheduleSwrPoll(kind, targetLiveRev);
          }
        } catch (_) {
          setRevalidatingIndicator(false);
        }
      }, 2400);
    }

    function applyServerPerfTier(perfTier, fromLocalCache) {
      if (!perfTier || typeof perfTier !== "object") return;
      if (!fromLocalCache) {
        const nextFp = readPolicyFingerprint(perfTier);
        const prevFp = SESSION_CACHE.policyFingerprint || "";
        if (nextFp && prevFp && nextFp !== prevFp) {
          SESSION_CACHE.vector.clear();
          SESSION_CACHE.graph.clear();
          AtlasIdbCache.clear().catch(() => {});
        }
        if (nextFp) SESSION_CACHE.policyFingerprint = nextFp;
      }
      SESSION_CACHE.perfTier = perfTier;
      let changed = false;
      if (!SESSION_CACHE.userOverrodeQuality && !st.hasCustomPerfTier && PERF_TIER_ORDER.includes(perfTier.render_quality)) {
        if (st.perfTier !== perfTier.render_quality) {
          st.perfTier = perfTier.render_quality;
          changed = true;
        }
      }
      if (!SESSION_CACHE.userOverrodeEdgeDensity && !st.hasSavedEdgeStyle && EDGE_DENSITY_ORDER.includes(perfTier.edge_density)) {
        const mappedStyle = normalizeEdgeStyle(perfTier.edge_density);
        if (st.edgeDensity !== perfTier.edge_density || st.edgeStyle !== mappedStyle) {
          st.edgeDensity = perfTier.edge_density;
          st.edgeStyle = mappedStyle;
          changed = true;
        }
      }
      if (els.perfTierBadge) {
        const lbl = String(perfTier.label || perfTier.effective_tier || "均衡推荐");
        const cap = Number(perfTier.max_stars || 0);
        els.perfTierBadge.textContent = cap > 0
          ? "跟随性能调优 · " + lbl + "（上限 " + formatAtlasNumber(cap) + " 星）"
          : "跟随性能调优 · " + lbl;
        els.perfTierBadge.hidden = false;
      }
      if (els.statPopover && !els.statPopover.hidden) {
        renderStatPopover();
      }
      if (changed) {
        syncControlButtons();
        if (st.renderer3d) {
          if (typeof st.renderer3d.setPerfTier === "function") st.renderer3d.setPerfTier(st.perfTier);
          if (typeof st.renderer3d.setEdgeStyle === "function") st.renderer3d.setEdgeStyle(st.edgeStyle);
          else if (typeof st.renderer3d.setEdgeDensity === "function") st.renderer3d.setEdgeDensity(st.edgeDensity);
        }
        resizeCanvases();
      }
    }

    function applyHydratedVectorSpace(vs, reqKey, cachedIndices, preserveCamera, fromLocalCache) {
      const fitKey = "vec:" + reqKey;
      const shouldFit = !preserveCamera && st.lastFittedViewKey !== fitKey;
      if (vs && Array.isArray(vs.clusters)) {
        for (let i = 0; i < vs.clusters.length; i += 1) {
          const cl = vs.clusters[i];
          if (cl && typeof cl === "object" && cl.label) {
            cl.label = formatAtlasClusterLabel(cl.label, "星团 #" + (Number(cl.id) + 1), vs.person_dict);
          }
        }
      }
      openDenseClusterCoords(vs);
      st.vectorData = vs;
      st.vectorCacheKey = reqKey;
      st.vectorTopology = buildVectorEdgeTopology(vs);
      st.projectedBridges = [];
      if (cachedIndices && cachedIndices.idToIdx && cachedIndices.adj) {
        st.vectorIdToIdx = cachedIndices.idToIdx;
        st.vectorAdj = cachedIndices.adj;
      } else {
        st.vectorIdToIdx = new Map();
        const ids = (vs.columns && vs.columns.id) || [];
        for (let i = 0; i < ids.length; i += 1) st.vectorIdToIdx.set(ids[i], i);
        buildVectorAdjacency(vs);
      }
      if (vs.perf_tier) applyServerPerfTier(vs.perf_tier, Boolean(fromLocalCache));
      populateFilterOptionsFromVector(vs);
      initTimelineFromVector(vs);

      if (!vs.count) {
        showOverlay("empty", "暂无可展示的记忆记录", "开始对话并沉淀记忆后，这里将按语义与人物关联自动成图。");
        updateBanner("");
      } else {
        showOverlay(null);
        if (vs.layout_source === "metadata_fallback") {
          updateBanner("当前为轻量主题布局 · 开启向量检索后可启用完整语义分布");
        } else if (vs.truncated && Number(vs.sampled_total || 0) > Number(vs.count || 0)) {
          const tierLabel = (vs.perf_tier && vs.perf_tier.label) || "省资源";
          updateBanner(
            "当前为「" + tierLabel + "」档位，已载入 " + Number(vs.count).toLocaleString("zh-CN") +
            " / " + Number(vs.sampled_total).toLocaleString("zh-CN") + " 条核心记忆"
          );
        } else if (vs.using_cached_embeddings) {
          updateBanner("已载入 " + vs.count.toLocaleString("zh-CN") + " 条历史语义记忆（当前未开启新向量生成）");
        } else {
          updateBanner("");
        }
      }
      applyVectorFilters();
      if (shouldFit && st.dimMode === "2d" && vs.count >= 2 && !st.selected) {
        st.lastFittedViewKey = fitKey;
        fitCameraToSafeViewport(true);
      }
      if (st.dimMode === "3d") {
        sync3DData();
        if (shouldFit && !st.selected) {
          st.lastFittedViewKey = fitKey;
          if (st.renderer3d && typeof st.renderer3d.resetCamera === "function") {
            st.renderer3d.resetCamera(false);
          }
        }
      }
    }

    async function runPendingVectorFocus() {
      if (st.pendingFocus.geoPlaceId || st.pendingFocus.placeName) {
        const placeId = st.pendingFocus.geoPlaceId;
        const placeName = st.pendingFocus.placeName;
        const targetId = st.pendingFocus.memoryId;
        st.pendingFocus.geoPlaceId = "";
        st.pendingFocus.placeName = "";
        st.pendingFocus.memoryId = "";
        await focusGeoPlaceSelfHealing({ geoPlaceId: placeId, placeName, memoryId: targetId });
      } else if (st.pendingFocus.memoryId) {
        const targetId = st.pendingFocus.memoryId;
        st.pendingFocus.memoryId = "";
        await focusMemorySelfHealing(targetId);
      }
      if (st.pendingFocus.query) {
        const qText = st.pendingFocus.query;
        st.pendingFocus.query = "";
        await runSemanticProbe(qText);
      }
    }

    async function loadVectorSpace(options) {
      const o = options || {};
      const reqKey = st.projectionMode + "|" + (st.filters.includeArchived ? 1 : 0);
      const idbKey = "v1:vec:" + reqKey;

      if (o.force) {
        SESSION_CACHE.vector.delete(reqKey);
      }

      const activeServerFp = SESSION_CACHE.policyFingerprint || "";
      // 0. Same-mount instant hit
      if (
        !o.force &&
        !o.skipLocal &&
        st.vectorData &&
        st.vectorCacheKey === reqKey &&
        (!activeServerFp || readPolicyFingerprint(st.vectorData) === activeServerFp)
      ) {
        applyHydratedVectorSpace(st.vectorData, reqKey, { idToIdx: st.vectorIdToIdx, adj: st.vectorAdj }, Boolean(o.silent), true);
        await runPendingVectorFocus();
        return;
      }

      const gen = ++st.generation;
      let hydratedFromCache = false;
      let knownRev = null;
      let knownPolicy = "";

      // 1. Module-level SESSION_CACHE (0ms sidebar tab re-entry!)
      if (!o.force && !o.skipLocal) {
        const sessEntry = SESSION_CACHE.vector.get(reqKey);
        const sessFp = sessEntry && sessEntry.data ? readPolicyFingerprint(sessEntry.data) : "";
        const sessMatchesPolicy = !activeServerFp || (sessFp && sessFp === activeServerFp);
        if (sessEntry && sessEntry.data && sessMatchesPolicy) {
          hydratedFromCache = true;
          knownRev = Number(sessEntry.data.revision || 0);
          knownPolicy = sessFp;
          applyHydratedVectorSpace(sessEntry.data, reqKey, sessEntry, Boolean(o.silent), true);
          await runPendingVectorFocus();
        } else {
          // 2. Persistent IndexedDB cache (<150ms even after hard browser reload!)
          const idbData = await AtlasIdbCache.get(idbKey);
          if (st.disposed || gen !== st.generation) return;
          const idbFp = idbData ? readPolicyFingerprint(idbData) : "";
          const latestServerFp = SESSION_CACHE.policyFingerprint || activeServerFp;
          const idbMatchesPolicy = !latestServerFp || (idbFp && idbFp === latestServerFp);
          if (idbData && idbData.columns && Array.isArray(idbData.columns.id) && idbMatchesPolicy) {
            hydratedFromCache = true;
            knownRev = Number(idbData.revision || 0);
            knownPolicy = idbFp;
            applyHydratedVectorSpace(idbData, reqKey, null, Boolean(o.silent), true);
            putSessionLru(SESSION_CACHE.vector, reqKey, {
              data: idbData,
              idToIdx: st.vectorIdToIdx,
              adj: st.vectorAdj,
              savedAt: Date.now(),
            });
            await runPendingVectorFocus();
          }
        }
      }

      if (!hydratedFromCache && !o.silent) {
        showOverlay("loading", "正在载入记忆图谱…", "读取高维语义向量 → 聚类分组 → 生成索引标注");
      }

      try {
        const params = new URLSearchParams({
          mode: st.projectionMode,
          compact: "1",
          allow_stale: o.force ? "0" : "1",
        });
        if (st.filters.includeArchived) params.set("include_archived", "1");
        if (!o.force && knownRev !== null && knownRev > 0 && knownPolicy) {
          params.set("known_revision", String(knownRev));
          params.set("known_policy", knownPolicy);
        }
        let vs = null;
        const prefetch = root.__MC_ATLAS_PREFETCH__;
        if (
          !o.force &&
          knownRev === null &&
          prefetch &&
          prefetch.key === reqKey &&
          prefetch.promise &&
          Date.now() - prefetch.startedAt < 15000
        ) {
          root.__MC_ATLAS_PREFETCH__ = null;
          vs = await prefetch.promise;
        }
        if (!vs) {
          vs = await host.apiGet("/atlas/vector-space?" + params.toString());
        }
        if (st.disposed || gen !== st.generation) return;

        if (vs && vs.perf_tier) applyServerPerfTier(vs.perf_tier);

        if (vs && vs.not_modified && hydratedFromCache) {
          const serverFp = readPolicyFingerprint(vs);
          if (!knownPolicy || (serverFp && serverFp !== knownPolicy)) {
            clearAllAtlasClientCaches();
            return loadVectorSpace({ force: false, skipLocal: true, silent: true });
          }
          setRevalidatingIndicator(Boolean(vs.revalidating));
          if (vs.revalidating && vs.live_revision) {
            scheduleSwrPoll("vector", Number(vs.live_revision));
          }
          return;
        }

        if (!vs || !vs.columns) {
          if (!hydratedFromCache) {
            showOverlay("error", "记忆图谱数据格式异常", "请稍后重试", "重试", () => loadVectorSpace({ force: true }));
          }
          return;
        }

        applyHydratedVectorSpace(vs, reqKey, null, Boolean(o.silent || hydratedFromCache));
        putSessionLru(SESSION_CACHE.vector, reqKey, {
          data: vs,
          idToIdx: st.vectorIdToIdx,
          adj: st.vectorAdj,
          savedAt: Date.now(),
        });
        AtlasIdbCache.put(idbKey, vs).catch(() => {});

        const isReval = Boolean(vs.revalidating);
        setRevalidatingIndicator(isReval);
        if (isReval && vs.live_revision) {
          scheduleSwrPoll("vector", Number(vs.live_revision));
        }
        if (!hydratedFromCache) {
          await runPendingVectorFocus();
        }
      } catch (err) {
        if (st.disposed || gen !== st.generation) return;
        setRevalidatingIndicator(false);
        if (!hydratedFromCache) {
          showOverlay("error", "记忆图谱加载失败", err.message || "无法连接记忆图谱服务", "重试", () => loadVectorSpace({ force: true }));
        }
      }
    }

    function indexGraphData(g) {
      st.graphData = g;
      st.graphNodeMap = new Map();
      st.graphAdj = new Map();
      for (const n of g.nodes || []) {
        st.graphNodeMap.set(n.id, n);
        st.graphAdj.set(n.id, new Set());
      }
      for (const e of g.edges || []) {
        if (st.graphAdj.has(e.source)) st.graphAdj.get(e.source).add(e.target);
        if (st.graphAdj.has(e.target)) st.graphAdj.get(e.target).add(e.source);
      }
    }

    function applyHydratedGraph(g, graphKey, targetTier, cachedIndices, preserveCamera, fromLocalCache) {
      const fitKey = "graph:" + graphKey;
      const shouldFit = !preserveCamera && st.lastFittedViewKey !== fitKey;
      st.graphTier = targetTier;
      st.graphCacheKey = graphKey;
      syncModeButtons();
      if (cachedIndices && cachedIndices.nodeMap && cachedIndices.adj) {
        st.graphData = g;
        st.graphNodeMap = cachedIndices.nodeMap;
        st.graphAdj = cachedIndices.adj;
      } else {
        indexGraphData(g);
      }
      if (g.perf_tier) applyServerPerfTier(g.perf_tier, Boolean(fromLocalCache));
      if (!g.nodes || !g.nodes.length) {
        showOverlay("empty", "暂无人物关系脉络", "随着对话积累，人物、话题与群聊会自动编织成星群图谱。");
        updateBanner("");
      } else {
        showOverlay(null);
        if (g.truncated && st.graphTier === "macro") {
          updateBanner(
            "当前呈现核心关系网（" + g.nodes.length + " 个高频枢纽）",
            "展开完整关系网",
            () => loadGraph("full")
          );
        } else {
          updateBanner("");
        }
      }
      applyGraphFilters();
      if (shouldFit && st.dimMode === "2d" && g.nodes && g.nodes.length >= 2 && !st.selected) {
        st.lastFittedViewKey = fitKey;
        fitCameraToSafeViewport(true);
      }
      if (st.dimMode === "3d") {
        sync3DData();
        if (shouldFit && !st.selected) {
          st.lastFittedViewKey = fitKey;
          if (st.renderer3d && typeof st.renderer3d.resetCamera === "function") {
            st.renderer3d.resetCamera(false);
          }
        }
      }
    }

    async function runPendingGraphFocus() {
      if (st.pendingFocus.personId) {
        const pid = st.pendingFocus.personId;
        st.pendingFocus.personId = "";
        await openEgoSubgraph({ person_id: pid, hops: 2, label: pid });
      } else if (st.pendingFocus.memoryId) {
        const mid = st.pendingFocus.memoryId;
        st.pendingFocus.memoryId = "";
        await openEgoSubgraph({ memory_id: mid, hops: 1, label: mid });
      } else if (st.pendingFocus.nodeId) {
        const nid = st.pendingFocus.nodeId;
        st.pendingFocus.nodeId = "";
        const found = st.graphNodeMap.get(nid);
        if (found) await selectGraphNode(found);
        else await openEgoSubgraph({ node_id: nid, hops: 1, label: nid });
      }
    }

    async function loadGraph(tier, options) {
      const o = options || {};
      if (tier === "full" && !o.confirmed) {
        const est = (st.overview && st.overview.effective_node_count) || 0;
        if (est > 1500 && typeof host.showInlineConfirmation === "function") {
          const ok = await host.showInlineConfirmation(
            "展开完整关系网",
            "当前记忆库包含约 " + est.toLocaleString("zh-CN") + " 个图谱节点，完整模式会自动裁除孤立节点并做限幅保护。确定展开吗？",
            "展开完整关系网"
          );
          if (!ok) return;
        }
      }

      const targetTier = tier === "full" ? "full" : "macro";
      const graphKey = targetTier + "|" + (st.filters.includeCues ? 1 : 0) + "|" + (st.filters.scope || "") + "|" + (st.filters.bot || "");
      const idbKey = "v2:graph:" + graphKey;

      if (o.force) {
        SESSION_CACHE.graph.delete(graphKey);
      }

      const activeServerFp = SESSION_CACHE.policyFingerprint || "";
      if (
        !o.force &&
        !o.skipLocal &&
        st.graphData &&
        st.graphCacheKey === graphKey &&
        (!activeServerFp || readPolicyFingerprint(st.graphData) === activeServerFp)
      ) {
        applyHydratedGraph(st.graphData, graphKey, targetTier, { nodeMap: st.graphNodeMap, adj: st.graphAdj }, Boolean(o.silent), true);
        await runPendingGraphFocus();
        return;
      }

      const gen = ++st.generation;
      st.graphTier = targetTier;
      syncModeButtons();

      let hydratedFromCache = false;
      let knownRev = null;
      let knownPolicy = "";

      if (!o.force && !o.skipLocal) {
        const sessEntry = SESSION_CACHE.graph.get(graphKey);
        const sessFp = sessEntry && sessEntry.data ? readPolicyFingerprint(sessEntry.data) : "";
        const sessMatchesPolicy = !activeServerFp || (sessFp && sessFp === activeServerFp);
        if (sessEntry && sessEntry.data && sessMatchesPolicy) {
          hydratedFromCache = true;
          knownRev = Number(sessEntry.data.revision || 0);
          knownPolicy = sessFp;
          applyHydratedGraph(sessEntry.data, graphKey, targetTier, sessEntry, Boolean(o.silent), true);
          await runPendingGraphFocus();
        } else {
          const idbData = await AtlasIdbCache.get(idbKey);
          if (st.disposed || gen !== st.generation) return;
          const idbFp = idbData ? readPolicyFingerprint(idbData) : "";
          const latestServerFp = SESSION_CACHE.policyFingerprint || activeServerFp;
          const idbMatchesPolicy = !latestServerFp || (idbFp && idbFp === latestServerFp);
          if (idbData && Array.isArray(idbData.nodes) && idbMatchesPolicy) {
            hydratedFromCache = true;
            knownRev = Number(idbData.revision || 0);
            knownPolicy = idbFp;
            applyHydratedGraph(idbData, graphKey, targetTier, null, Boolean(o.silent), true);
            putSessionLru(SESSION_CACHE.graph, graphKey, {
              data: idbData,
              nodeMap: st.graphNodeMap,
              adj: st.graphAdj,
              savedAt: Date.now(),
            });
            await runPendingGraphFocus();
          }
        }
      }

      if (!hydratedFromCache && !o.silent) {
        showOverlay("loading", "正在编织人物关系图谱…", "聚合核心人物、群聊空间与常聊主题星群");
      }

      try {
        const params = new URLSearchParams({
          tier: st.graphTier,
          allow_stale: o.force ? "0" : "1",
        });
        if (st.filters.includeCues) params.set("include_cues", "1");
        if (st.filters.scope) params.set("scope", st.filters.scope);
        if (st.filters.bot) params.set("bot_id", st.filters.bot);
        if (!o.force && knownRev !== null && knownRev > 0 && knownPolicy) {
          params.set("known_revision", String(knownRev));
          params.set("known_policy", knownPolicy);
        }
        const g = await host.apiGet("/atlas/graph?" + params.toString());
        if (st.disposed || gen !== st.generation) return;

        if (g && g.perf_tier) applyServerPerfTier(g.perf_tier);

        if (g && g.not_modified && hydratedFromCache) {
          const serverFp = readPolicyFingerprint(g);
          if (!knownPolicy || (serverFp && serverFp !== knownPolicy)) {
            clearAllAtlasClientCaches();
            return loadGraph(targetTier, { force: false, skipLocal: true, silent: true, confirmed: true });
          }
          setRevalidatingIndicator(Boolean(g.revalidating));
          if (g.revalidating && g.live_revision) {
            scheduleSwrPoll("graph", Number(g.live_revision));
          }
          return;
        }

        applyHydratedGraph(g, graphKey, targetTier, null, Boolean(o.silent || hydratedFromCache));
        putSessionLru(SESSION_CACHE.graph, graphKey, {
          data: g,
          nodeMap: st.graphNodeMap,
          adj: st.graphAdj,
          savedAt: Date.now(),
        });
        AtlasIdbCache.put(idbKey, g).catch(() => {});

        const isReval = Boolean(g && g.revalidating);
        setRevalidatingIndicator(isReval);
        if (isReval && g.live_revision) {
          scheduleSwrPoll("graph", Number(g.live_revision));
        }
        if (!hydratedFromCache) {
          await runPendingGraphFocus();
        }
      } catch (err) {
        if (st.disposed || gen !== st.generation) return;
        setRevalidatingIndicator(false);
        if (!hydratedFromCache) {
          showOverlay("error", "人物关系图谱加载失败", err.message || "无法连接星图接口", "重试", () => loadGraph(st.graphTier, { force: true, confirmed: true }));
        }
      }
    }

    async function openEgoSubgraph(target) {
      clearHoverAndTooltip();
      const gen = ++st.generation;
      st.viewMode = "graph";
      st.graphTier = "ego";
      syncModeButtons();
      showOverlay("loading", "正在聚焦所选周边关系…", "提取与 TA 直接相连的 1～2 层关系脉络");
      try {
        const params = new URLSearchParams({ hops: String(target.hops || st.hopDepth || 1) });
        if (target.node_id) params.set("node_id", target.node_id);
        if (target.person_id) params.set("person_id", target.person_id);
        if (target.memory_id) params.set("memory_id", target.memory_id);
        if (st.filters.includeCues) params.set("include_cues", "1");
        const ego = await host.apiGet("/atlas/ego?" + params.toString());
        if (st.disposed || gen !== st.generation) return;

        st.graphCacheKey = "";
        st.lastFittedViewKey = "ego";
        indexGraphData(ego);
        showOverlay(null);
        const truncMsg = ego.truncated ? " · 已自动隐藏 " + ego.truncated_edge_count + " 条弱关联" : "";
        updateBanner(
          "只看周边：" + (target.label || target.person_id || target.node_id || "所选节点") + truncMsg,
          "返回核心关系网",
          () => loadGraph("macro")
        );
        applyGraphFilters();
        resetCamera();
        if (st.dimMode === "3d") sync3DData();
        if (ego.center_ids && ego.center_ids.length) {
          const centerNode = st.graphNodeMap.get(ego.center_ids[0]);
          if (centerNode) selectGraphNode(centerNode);
        }
      } catch (err) {
        if (st.disposed || gen !== st.generation) return;
        showOverlay("error", "周边关系加载失败", err.message || "接口异常", "返回核心关系网", () => loadGraph("macro"));
      }
    }

    async function reloadActiveData(options) {
      if (options && options.force) clearAllAtlasClientCaches();
      if (st.viewMode === "vector") await loadVectorSpace(options);
      else await loadGraph(st.graphTier === "full" ? "full" : "macro", Object.assign({ confirmed: true }, options));
    }

    /* ---------- UI Sync Helpers ---------- */
    function syncModeButtons() {
      container.querySelectorAll("[data-atlas-mode]").forEach((btn) => {
        const active = btn.dataset.atlasMode === st.viewMode;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
      container.querySelectorAll("[data-atlas-dim]").forEach((btn) => {
        btn.classList.toggle("is-active", btn.dataset.atlasDim === st.dimMode);
      });
      container.querySelectorAll("[data-atlas-proj]").forEach((btn) => {
        btn.classList.toggle("is-active", btn.dataset.atlasProj === st.projectionMode);
      });
      container.querySelectorAll("[data-atlas-tier]").forEach((btn) => {
        btn.classList.toggle("is-active", btn.dataset.atlasTier === st.graphTier);
      });
      if (els.egoScopeBtn) els.egoScopeBtn.classList.toggle("is-active", st.graphTier === "ego");
      if (els.subModeWrap) els.subModeWrap.hidden = st.viewMode !== "vector";
      if (els.graphTierWrap) els.graphTierWrap.hidden = st.viewMode !== "graph";
      if (els.hopsBtn) els.hopsBtn.textContent = st.hopDepth + " 层关系";
      if (els.timelineToggle) els.timelineToggle.hidden = st.viewMode !== "vector";
      if (els.mobTimelineBtn) els.mobTimelineBtn.hidden = st.viewMode !== "vector";
      if (st.viewMode !== "vector" && els.timeline) els.timeline.hidden = true;
    }

    function syncControlButtons() {
      if (els.root) els.root.dataset.atlasStage = st.stageTheme;
      const activeDrawer = typeof document !== "undefined" ? document.getElementById("drawer") : null;
      if (activeDrawer && activeDrawer.classList.contains("is-atlas-inspector")) {
        activeDrawer.dataset.atlasStage = st.stageTheme;
        activeDrawer.dataset.atlasStarColorway = st.starColorway;
      }
      if (els.motionBtn) {
        const paused = !st.motionEnabled;
        els.motionBtn.innerHTML = paused
          ? atlasIcon("play") + "<span>已暂停</span>"
          : atlasIcon("pause") + "<span>暂停漂移</span>";
        els.motionBtn.classList.toggle("is-active", paused);
        els.motionBtn.setAttribute("aria-pressed", paused ? "true" : "false");
      }
      if (els.mobMotionBtn) {
        const paused = !st.motionEnabled;
        els.mobMotionBtn.innerHTML = paused
          ? atlasIcon("play") + "<span>恢复漂移</span>"
          : atlasIcon("pause") + "<span>暂停漂移</span>";
        els.mobMotionBtn.classList.toggle("is-active", paused);
        els.mobMotionBtn.setAttribute("aria-pressed", paused ? "true" : "false");
      }
      if (st.renderer3d && typeof st.renderer3d.setMotionEnabled === "function") {
        st.renderer3d.setMotionEnabled(st.motionEnabled);
      }
      if (els.stageThemeBtn) {
        const isDark = st.stageTheme === "dark";
        const sunHtml = atlasIcon("sun") + "<span>浅色</span>";
        const moonHtml = atlasIcon("moon") + "<span>深色</span>";
        els.stageThemeBtn.innerHTML = isDark
          ? '<span class="atlas-lbl-full">' + sunHtml + '</span><span class="atlas-lbl-short">' + sunHtml + "</span>"
          : '<span class="atlas-lbl-full">' + moonHtml + '</span><span class="atlas-lbl-short">' + moonHtml + "</span>";
        els.stageThemeBtn.setAttribute("aria-pressed", isDark ? "false" : "true");
        const tip = isDark
          ? "当前：深色画布（独立于宿主主题）· 点击切换浅色画布"
          : "当前：浅色画布（独立于宿主主题）· 点击切换深色画布";
        els.stageThemeBtn.setAttribute("aria-label", tip);
        els.stageThemeBtn.dataset.atlasTip = tip;
      }
      if (els.immersiveBtn) {
        els.immersiveBtn.setAttribute("aria-pressed", st.immersive ? "true" : "false");
        els.immersiveBtn.classList.toggle("is-active", st.immersive);
      }
      if (els.edgesBtn) els.edgesBtn.textContent = EDGE_DENSITY_LABELS[st.edgeDensity];
      const activeColorMeta = STAR_COLORWAY_META[st.starColorway] || STAR_COLORWAY_META.observatory;
      if (els.colorwayHint) els.colorwayHint.textContent = activeColorMeta.full;
      container.querySelectorAll("button[data-atlas-colorway]").forEach((btn) => {
        const isAct = btn.dataset.atlasColorway === st.starColorway;
        btn.classList.toggle("is-active", isAct);
        btn.setAttribute("aria-checked", isAct ? "true" : "false");
      });
      if (els.root) els.root.dataset.atlasStarColorway = st.starColorway;
      const activeStyleMeta = EDGE_STYLE_META[st.edgeStyle] || EDGE_STYLE_META.ribbon;
      if (els.edgeStyleHint) els.edgeStyleHint.textContent = activeStyleMeta.full;
      container.querySelectorAll("[data-atlas-edge-style]").forEach((btn) => {
        const isAct = btn.dataset.atlasEdgeStyle === st.edgeStyle;
        btn.classList.toggle("is-active", isAct);
        btn.setAttribute("aria-checked", isAct ? "true" : "false");
      });
      const briPct = Math.round(clampEdgeBrightness(st.edgeBrightness) * 100);
      if (els.edgeBrightness) els.edgeBrightness.value = String(briPct);
      if (els.edgeBrightnessVal) els.edgeBrightnessVal.textContent = briPct + "%";
      if (els.nebulaBtn) {
        els.nebulaBtn.classList.toggle("is-active", st.showNebula);
        els.nebulaBtn.setAttribute("aria-pressed", st.showNebula ? "true" : "false");
        const nTip = st.showNebula ? "当前：星团底雾已开启 · 点击关闭" : "当前：星团底雾已关闭 · 点击开启";
        els.nebulaBtn.setAttribute("aria-label", nTip);
        els.nebulaBtn.dataset.atlasTip = nTip;
      }
      if (els.hullsBtn) {
        els.hullsBtn.classList.toggle("is-active", st.showHulls);
        els.hullsBtn.setAttribute("aria-pressed", st.showHulls ? "true" : "false");
        const hTip = st.showHulls ? "当前：社群疆域轮廓已开启 · 点击关闭" : "当前：社群疆域轮廓已关闭 · 点击开启";
        els.hullsBtn.setAttribute("aria-label", hTip);
        els.hullsBtn.dataset.atlasTip = hTip;
      }
      if (els.perfBtn) els.perfBtn.textContent = PERF_TIER_LABELS[st.perfTier];
      if (els.root) els.root.classList.toggle("is-immersive", st.immersive);
      if (els.immersiveExit) els.immersiveExit.hidden = !st.immersive;
    }

    /* ---------- Custom Frosted-Glass Hover Tooltips (Zero Right-Edge Clip!) ---------- */
    function bindButtonTooltips() {
      const tip = els.btnTip;
      if (!tip || !els.root) return;
      let activeEl = null;

      const isCoarsePointer = () =>
        typeof window !== "undefined" &&
        typeof window.matchMedia === "function" &&
        window.matchMedia("(hover: none), (pointer: coarse)").matches;

      const showTip = (target) => {
        if (isCoarsePointer()) return;
        const text = target && target.dataset && target.dataset.atlasTip;
        if (!text) return;
        activeEl = target;
        tip.textContent = text;
        tip.hidden = false;
        const rootRect = els.root.getBoundingClientRect();
        const btnRect = target.getBoundingClientRect();
        const tipW = Math.min(260, tip.offsetWidth || 200);
        const tipH = tip.offsetHeight || 34;
        const rawLeft = btnRect.left - rootRect.left + btnRect.width * 0.5 - tipW * 0.5;
        const left = clamp(rawLeft, 10, Math.max(10, rootRect.width - tipW - 10));
        let top = btnRect.bottom - rootRect.top + 8;
        if (top + tipH > rootRect.height - 10) {
          top = Math.max(10, btnRect.top - rootRect.top - tipH - 8);
        }
        tip.style.left = left + "px";
        tip.style.top = top + "px";
      };

      const hideTip = () => {
        activeEl = null;
        tip.hidden = true;
      };

      container.querySelectorAll("[data-atlas-tip]").forEach((btn) => {
        on(btn, "pointerenter", (ev) => {
          if (ev.pointerType === "touch") return;
          showTip(btn);
        });
        on(btn, "pointerleave", () => {
          if (activeEl === btn) hideTip();
        });
        on(btn, "focusin", () => {
          if (typeof btn.matches === "function" && !btn.matches(":focus-visible")) return;
          showTip(btn);
        });
        on(btn, "focusout", () => {
          if (activeEl === btn) hideTip();
        });
        on(btn, "click", hideTip);
      });
    }

    /* ---------- Pointer & Touch Interactions on 2D Canvas ---------- */
    function bindCanvas2DEvents() {
      const c = els.canvas2d;
      if (!c) return;

      const relXY = (ev) => {
        const rect = c.getBoundingClientRect();
        return [ev.clientX - rect.left, ev.clientY - rect.top];
      };

      on(c, "pointerenter", () => { st.canvasHover = true; });
      on(c, "pointerleave", () => { st.canvasHover = false; });

      on(c, "pointerdown", (ev) => {
        c.setPointerCapture && c.setPointerCapture(ev.pointerId);
        st.camAnim = null;
        // Close top popovers gently when interacting with canvas
        if (els.viewPopover && !els.viewPopover.hidden) {
          els.viewPopover.hidden = true;
          els.viewMenuToggle && els.viewMenuToggle.classList.remove("is-active");
          els.viewMenuToggle && els.viewMenuToggle.setAttribute("aria-expanded", "false");
        }
        const [sx, sy] = relXY(ev);
        st.pointer.activePointers.set(ev.pointerId, { x: sx, y: sy });

        if (st.pointer.activePointers.size === 2) {
          const pts = Array.from(st.pointer.activePointers.values());
          st.pointer.pinchDist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
          st.pointer.draggingNode = null;
          return;
        }

        st.pointer.down = true;
        st.pointer.moved = false;
        st.pointer.startX = sx;
        st.pointer.startY = sy;
        st.pointer.lastX = sx;
        st.pointer.lastY = sy;

        const touchTol = ev.pointerType === "touch" ? 18 : 7;
        if (st.viewMode === "graph") {
          const hitId = st.grid.pick(sx, sy, touchTol);
          if (hitId !== null && st.graphNodeMap.has(hitId)) {
            st.pointer.draggingNode = st.graphNodeMap.get(hitId);
          }
        }
        c.classList.add("is-dragging");
      });

      on(c, "pointermove", (ev) => {
        const [sx, sy] = relXY(ev);
        if (st.pointer.activePointers.has(ev.pointerId)) {
          st.pointer.activePointers.set(ev.pointerId, { x: sx, y: sy });
        }

        if (st.pointer.activePointers.size === 2) {
          const pts = Array.from(st.pointer.activePointers.values());
          const newDist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
          if (st.pointer.pinchDist > 10 && newDist > 10) {
            const factor = newDist / st.pointer.pinchDist;
            zoomAtPoint((pts[0].x + pts[1].x) * 0.5, (pts[0].y + pts[1].y) * 0.5, factor);
          }
          st.pointer.pinchDist = newDist;
          st.pointer.moved = true;
          return;
        }

        if (st.pointer.down) {
          const dx = sx - st.pointer.lastX;
          const dy = sy - st.pointer.lastY;
          if (Math.hypot(sx - st.pointer.startX, sy - st.pointer.startY) > 4) {
            st.pointer.moved = true;
            hideTooltip();
          }
          const { w, h } = stageSize();
          if (st.pointer.draggingNode && st.pointer.moved) {
            const [wx, wy] = screenToWorld(sx, sy, w, h);
            st.pointer.draggingNode.x = wx;
            st.pointer.draggingNode.y = wy;
            st.pointer.draggingNode._pinned = true;
            invalidateBaseLayer();
          } else {
            const baseScale = Math.min(w, h) * 0.40 * st.cam.zoom;
            st.cam.x -= dx / baseScale;
            st.cam.y -= dy / baseScale;
          }
          st.pointer.lastX = sx;
          st.pointer.lastY = sy;
          markDirty();
          return;
        }

        // Coalesce hover hit-testing into RAF so high-DPI 1000Hz mice never choke the main thread
        st.pendingHover = [sx, sy, ev.pointerType];
        scheduleFrame();
      });

      const finishPointer = (ev) => {
        st.pointer.activePointers.delete(ev.pointerId);
        if (st.pointer.activePointers.size < 2) st.pointer.pinchDist = 0;
        if (!st.pointer.down) return;
        const wasMoved = st.pointer.moved;
        const [sx, sy] = relXY(ev);
        st.pointer.down = false;
        st.pointer.draggingNode = null;
        c.classList.remove("is-dragging");

        if (wasMoved) return;

        if (ev.pointerType === "touch") {
          const now = Date.now();
          if (now - st.pointer.lastTapMs < 300) {
            st.pointer.lastTapMs = 0;
            resetCamera();
            return;
          }
          st.pointer.lastTapMs = now;
        }

        const magRadius = ev.pointerType === "touch" ? 26 : 22;
        const nearHit = st.grid.pickNearest(sx, sy, magRadius);
        if (nearHit !== null) {
          if (st.viewMode === "graph" && nearHit.magnetic) {
            const edge = pickGraphEdge(sx, sy);
            if (edge && Math.hypot(sx - edge._mx, sy - edge._my) < nearHit.dist) {
              selectGraphEdge(edge);
              return;
            }
          }
          if (st.viewMode === "vector") {
            selectMemoryByIdx(nearHit.id);
          } else {
            const node = st.graphNodeMap.get(nearHit.id);
            if (node) selectGraphNode(node);
          }
          return;
        }

        if (st.viewMode === "graph") {
          const edge = pickGraphEdge(sx, sy);
          if (edge) {
            selectGraphEdge(edge);
            return;
          }
        } else {
          const cl = pickClusterCentroid(sx, sy);
          if (cl) {
            flyToWorld(cl.cx, cl.cy, clamp(0.85 / Math.max(0.15, cl.radius || 0.25), 1.8, 4.8), {
              savePrev: true,
              drawerOffset: false,
            });
            announce("已聚焦星团：" + cl.label);
            return;
          }
        }

        if (st.selected) {
          closePeekDrawer(true);
        }
      };

      on(c, "pointerup", finishPointer);
      on(c, "pointercancel", finishPointer);
      on(c, "pointerleave", () => {
        st.canvasHover = false;
        st.pendingHover = null;
        st.hovered = null;
        hideTooltip();
        markDirty();
      });

      on(c, "dblclick", (ev) => {
        const [sx, sy] = relXY(ev);
        const hitId = st.grid.pick(sx, sy, 8);
        if (st.viewMode === "graph" && hitId !== null) {
          const node = st.graphNodeMap.get(hitId);
          if (node) {
            if (node._pinned) {
              node._pinned = false;
              host.toast("已解除节点「" + node.label + "」固定", "ok");
              markDirty();
            } else {
              openEgoSubgraph({
                node_id: node.id,
                person_id: node.node_type === "person" ? node.node_key : "",
                hops: st.hopDepth,
                label: node.label,
              });
            }
          }
        } else if (hitId === null) {
          resetCamera();
        }
      });

      on(
        c,
        "wheel",
        (ev) => {
          ev.preventDefault();
          st.camAnim = null;
          const [sx, sy] = relXY(ev);
          const factor = Math.exp(-ev.deltaY * 0.0014);
          zoomAtPoint(sx, sy, factor);
        },
        { passive: false }
      );
    }

    function zoomAtPoint(sx, sy, factor) {
      const { w, h } = stageSize();
      const [wxBefore, wyBefore] = screenToWorld(sx, sy, w, h);
      st.cam.zoom = clamp(st.cam.zoom * factor, 0.32, 40);
      const [wxAfter, wyAfter] = screenToWorld(sx, sy, w, h);
      st.cam.x += wxBefore - wxAfter;
      st.cam.y += wyBefore - wyAfter;
      markDirty();
    }

    /* ---------- Controls & Keyboard Shortcuts ---------- */
    let defaultsHitTimer = 0;
    let openDefaultsModalImpl = null;

    function openDefaultsModal(settingKey) {
      if (typeof openDefaultsModalImpl === "function") {
        openDefaultsModalImpl(settingKey);
      }
    }

    function closeViewPopover() {
      if (els.viewPopover) {
        els.viewPopover.hidden = true;
        if (els.viewPopover.classList) els.viewPopover.classList.remove("is-dragging");
        if (els.viewPopover.style && typeof els.viewPopover.style.removeProperty === "function") {
          els.viewPopover.style.removeProperty("--atlas-popover-y");
        }
      }
      if (els.viewMenuToggle) {
        els.viewMenuToggle.classList.remove("is-active");
        els.viewMenuToggle.setAttribute("aria-expanded", "false");
      }
    }

    function bindControls() {
      bindButtonTooltips();

      container.querySelectorAll("[data-atlas-mode]").forEach((btn) => {
        on(btn, "click", async () => {
          const next = btn.dataset.atlasMode;
          if (next === st.viewMode) return;
          if (!(await confirmDiscardDirty())) return;
          clearHoverAndTooltip();
          clearProbe();
          st.viewMode = next;
          st.filters.legendIsolated = "";
          st.filters.legendMuted.clear();
          st.selected = null;
          st.lastFittedViewKey = "";
          if (typeof closePeekDrawer === "function") {
            await closePeekDrawer(false);
          }
          closeViewPopover();
          closeBottomPopovers();
          syncModeButtons();
          await reloadActiveData();
        });
      });

      container.querySelectorAll("[data-atlas-dim]").forEach((btn) => {
        on(btn, "click", () => switchDimension(btn.dataset.atlasDim));
      });

      // View settings popover / mobile bottom-sheet toggle
      on(els.viewMenuToggle, "click", () => {
        const nextOpen = els.viewPopover.hidden;
        if (nextOpen) {
          closeBottomPopovers();
          const isNarrowViewport =
            typeof window !== "undefined" && Number(window.innerWidth || 0) > 0 && Number(window.innerWidth || 0) <= 768;
          if (isNarrowViewport && typeof document !== "undefined") {
            const openDrawer = document.getElementById("drawer");
            if (openDrawer && openDrawer.classList && openDrawer.classList.contains("is-open")) {
              if (typeof closePeekDrawer === "function") {
                closePeekDrawer(false);
              } else if (typeof host.closeDrawer === "function") {
                host.closeDrawer();
              } else {
                openDrawer.classList.remove("is-open");
              }
            }
          }
        }
        els.viewPopover.hidden = !nextOpen;
        els.viewMenuToggle.classList.toggle("is-active", nextOpen);
        els.viewMenuToggle.setAttribute("aria-expanded", nextOpen ? "true" : "false");
        if (nextOpen && els.filters && !els.filters.hidden) {
          els.filters.hidden = true;
          els.filterToggle && els.filterToggle.classList.remove("is-active");
        }
      });

      // Mobile collapsible search bar toggle (keeps top bar ~42px on 360px-430px phones)
      on(els.mobileSearchToggle, "click", () => {
        const open = !els.root.classList.contains("is-mobile-search-open");
        els.root.classList.toggle("is-mobile-search-open", open);
        els.mobileSearchToggle.classList.toggle("is-active", open);
        els.mobileSearchToggle.setAttribute("aria-expanded", open ? "true" : "false");
        if (open) {
          closeViewPopover();
          closeBottomPopovers();
          if (els.probeInput) els.probeInput.focus();
        }
      });

      // Bottom-left Telemetry Detail Popover (#atlasStatCapsule -> #atlasStatPopover)
      on(els.statCapsule, "click", () => {
        if (!els.statPopover) return;
        const nextOpen = els.statPopover.hidden;
        closeBottomPopovers();
        if (nextOpen) {
          closeViewPopover();
          renderStatPopover();
          els.statPopover.hidden = false;
          els.statCapsule.classList.add("is-active");
          els.statCapsule.setAttribute("aria-expanded", "true");
        }
      });

      // Bottom-left All-Clusters / All-Legend Grid Popover (+N ▾ button)
      on(els.legendMoreBtn, "click", () => {
        if (!els.legendPopover) return;
        const nextOpen = els.legendPopover.hidden;
        closeBottomPopovers();
        if (nextOpen) {
          closeViewPopover();
          renderLegendPopover();
          els.legendPopover.hidden = false;
          els.legendMoreBtn.classList.add("is-open");
          els.legendMoreBtn.setAttribute("aria-expanded", "true");
        }
      });

      // Mobile collapsible bottom legend button -> opens unified upward glass grid sheet
      on(els.mobileLegendToggle, "click", () => {
        const nextOpen = !(els.legendPopover && !els.legendPopover.hidden);
        closeBottomPopovers();
        if (nextOpen && els.legendPopover) {
          closeViewPopover();
          renderLegendPopover();
          els.legendPopover.hidden = false;
          els.root.classList.add("is-mobile-legend-open");
          els.mobileLegendToggle.classList.add("is-active");
          els.mobileLegendToggle.setAttribute("aria-expanded", "true");
        }
      });

      // Dismiss bottom popovers cleanly when clicking anywhere outside .atlas-bottom-left
      on(document, "pointerdown", (ev) => {
        if (st.disposed) return;
        const statOpen = Boolean(els.statPopover && !els.statPopover.hidden);
        const legOpen = Boolean(els.legendPopover && !els.legendPopover.hidden);
        if (!statOpen && !legOpen) return;
        if (els.bottomLeft && ev.target && els.bottomLeft.contains(ev.target)) return;
        closeBottomPopovers();
      });

      // Mobile bottom-sheet quick action buttons
      on(els.mobFilterBtn, "click", () => {
        closeViewPopover();
        els.filterToggle && els.filterToggle.click();
      });
      on(els.mobTimelineBtn, "click", () => {
        closeViewPopover();
        els.timelineToggle && els.timelineToggle.click();
      });
      on(els.mobPostcardBtn, "click", () => {
        closeViewPopover();
        openPostcardStudio();
      });
      on(els.mobMotionBtn, "click", () => {
        st.motionEnabled = !st.motionEnabled;
        syncControlButtons();
        markDirty();
      });

      container.querySelectorAll("[data-atlas-proj]").forEach((btn) => {
        on(btn, "click", () => {
          const next = btn.dataset.atlasProj;
          if (next === st.projectionMode) {
            closeViewPopover();
            return;
          }
          st.projectionMode = next;
          syncModeButtons();
          closeViewPopover();
          loadVectorSpace();
        });
      });

      container.querySelectorAll("[data-atlas-tier]").forEach((btn) => {
        on(btn, "click", () => {
          closeViewPopover();
          loadGraph(btn.dataset.atlasTier);
        });
      });

      on(els.egoScopeBtn, "click", () => {
        if (st.selected && st.selected.kind === "node" && st.selected.data) {
          const n = st.selected.data;
          closeViewPopover();
          openEgoSubgraph({
            node_id: n.id,
            person_id: n.node_type === "person" ? n.node_key : "",
            hops: st.hopDepth,
            label: n.label,
          });
        } else {
          st.hopDepth = st.hopDepth === 1 ? 2 : 1;
          syncModeButtons();
          if (st.selected) {
            st.selected.hopDepth = st.hopDepth;
            sync3DSelection();
            markDirty();
          }
          host.toast("已切换至 " + st.hopDepth + " 层关联视野", "ok");
        }
      });

      on(els.bannerClose, "click", () => updateBanner(""));
      on(els.geoSpotPrev, "click", () => stepGeoSpotlight(-1));
      on(els.geoSpotNext, "click", () => stepGeoSpotlight(1));
      on(els.geoSpotClear, "click", () => clearGeoSpotlight());

      // Probe input & Raycast-grade Probe Panel toolbar
      on(els.probeBtn, "click", () => runSemanticProbe());
      on(els.probeClear, "click", () => clearProbe());
      on(els.probePanelClose, "click", () => clearProbe());
      on(els.probeClearBtn, "click", () => clearProbe());
      on(els.probeFocusAllBtn, "click", () => focusAllProbeHits({ savePrev: false }));
      on(els.probeToMicroBtn, "click", async () => {
        if (!st.probeResult) return;
        if (!(await confirmDiscardDirty())) return;
        st.probeReturnOpen = false;
        await openInMicroscope({
          query: buildCleanMicroscopeQuery(st.probeResult.query || "", 96),
          scope: st.filters.scope === "private" || st.filters.scope === "group" ? st.filters.scope : "all",
          bot_id: st.filters.bot || "",
          auto_run: true,
        });
      });
      on(els.probeList, "pointerleave", () => {
        if (st.probeHoverId) setProbeHover("", -1);
      });
      const probeIme = createImeState();
      on(els.probeInput, "compositionstart", () => markImeCompositionStart(probeIme));
      on(els.probeInput, "compositionend", () => markImeCompositionEnd(probeIme));
      on(els.probeInput, "input", () => {
        if (els.probeClear) els.probeClear.hidden = !els.probeInput.value.trim();
      });
      on(els.probeInput, "keydown", (ev) => {
        if (isAtlasImeComposing(ev, probeIme)) return;
        if (ev.key === "Enter") {
          ev.preventDefault();
          runSemanticProbe();
        }
      });

      // Filters
      on(els.filterToggle, "click", () => {
        const nextOpen = els.filters.hidden;
        els.filters.hidden = !nextOpen;
        els.filterToggle.setAttribute("aria-expanded", nextOpen ? "true" : "false");
        els.filterToggle.classList.toggle("is-active", nextOpen);
        if (nextOpen) closeViewPopover();
      });

      const onFilterChange = () => {
        const prevBot = st.filters.bot;
        st.filters.colorBy = els.fColor.value;
        st.filters.scope = els.fScope.value;
        st.filters.bot = els.fBot.value;
        st.filters.person = els.fPerson.value;
        st.filters.session = els.fSession.value;
        st.filters.type = els.fType.value;
        st.filters.durabilityMin = Number(els.fDur.value || 0);
        st.filters.emotion = els.fEmotion.value;
        st.filters.minImportance = Number(els.fImp.value || 0);
        if (els.fImpVal) els.fImpVal.textContent = st.filters.minImportance + "%";
        st.filters.legendIsolated = "";
        st.filters.legendMuted.clear();
        if (st.viewMode === "vector") applyVectorFilters();
        else if (prevBot !== st.filters.bot) loadGraph(st.graphTier === "full" ? "full" : "macro", { confirmed: true });
        else applyGraphFilters();
      };

      [els.fColor, els.fScope, els.fBot, els.fPerson, els.fSession, els.fType, els.fDur, els.fEmotion].forEach((el) => {
        on(el, "change", onFilterChange);
      });
      on(els.fImp, "input", onFilterChange);

      on(els.fArchived, "change", () => {
        st.filters.includeArchived = Boolean(els.fArchived.checked);
        if (st.viewMode === "vector") loadVectorSpace();
      });

      on(els.fCues, "change", () => {
        st.filters.includeCues = Boolean(els.fCues.checked);
        if (st.viewMode === "graph") loadGraph(st.graphTier === "full" ? "full" : "macro", { confirmed: true });
      });

      on(els.resetFiltersBtn, "click", () => {
        st.filters.scope = "";
        st.filters.bot = "";
        st.filters.person = "";
        st.filters.session = "";
        st.filters.type = "";
        st.filters.durabilityMin = 0;
        st.filters.minImportance = 0;
        st.filters.emotion = "";
        st.filters.legendIsolated = "";
        st.filters.legendMuted.clear();
        [els.fScope, els.fBot, els.fPerson, els.fSession, els.fType, els.fEmotion].forEach((e) => { if (e) e.value = ""; });
        if (els.fDur) els.fDur.value = "0";
        if (els.fImp) els.fImp.value = "0";
        if (els.fImpVal) els.fImpVal.textContent = "0%";
        if (st.viewMode === "vector") applyVectorFilters();
        else applyGraphFilters();
      });

      on(els.rebuildBtn, "click", async () => {
        try {
          closeViewPopover();
          stopSwrPoll();
          setRevalidatingIndicator(false);
          clearAllAtlasClientCaches();
          showOverlay("loading", "正在重建记忆图谱布局…", "清空缓存并重新计算语义聚类与关系网络");
          await host.apiPost("/atlas/rebuild", { clear_cache: true });
          host.toast("图谱布局缓存已重建", "ok");
          await reloadActiveData({ force: true });
        } catch (err) {
          showOverlay(null);
          host.toast("校准失败：" + err.message, "error");
        }
      });

      // Virtualized index panel
      const toggleIndex = (forceState) => {
        const next = forceState !== undefined ? Boolean(forceState) : els.indexPanel.hidden;
        if (next) {
          const isNarrowViewport =
            typeof window !== "undefined" && Number(window.innerWidth || 0) > 0 && Number(window.innerWidth || 0) <= 768;
          if (isNarrowViewport && typeof document !== "undefined") {
            const openDrawer = document.getElementById("drawer");
            if (openDrawer && openDrawer.classList && openDrawer.classList.contains("is-open")) {
              if (typeof closePeekDrawer === "function") {
                closePeekDrawer(false);
              } else if (typeof host.closeDrawer === "function") {
                host.closeDrawer();
              } else {
                openDrawer.classList.remove("is-open");
              }
            }
          }
        }
        els.indexPanel.hidden = !next;
        if (els.indexToggle) {
          els.indexToggle.setAttribute("aria-expanded", next ? "true" : "false");
          els.indexToggle.classList.toggle("is-active", next);
        }
        if (next) {
          closeViewPopover();
          rebuildIndexRows();
          if (els.indexSearch) els.indexSearch.focus();
        }
      };
      const indexIme = createImeState();
      const scheduleIndexRebuild = (delayMs) => {
        window.clearTimeout(indexSearchDebounceTimer);
        indexSearchDebounceTimer = 0;
        if (!delayMs) {
          rebuildIndexRows();
          return;
        }
        indexSearchDebounceTimer = window.setTimeout(() => {
          indexSearchDebounceTimer = 0;
          if (!st.disposed) rebuildIndexRows();
        }, delayMs);
      };
      on(els.indexToggle, "click", () => toggleIndex());
      on(els.indexClose, "click", () => toggleIndex(false));
      on(els.indexSearch, "compositionstart", () => {
        markImeCompositionStart(indexIme);
        window.clearTimeout(indexSearchDebounceTimer);
        indexSearchDebounceTimer = 0;
      });
      on(els.indexSearch, "compositionend", () => {
        markImeCompositionEnd(indexIme);
        scheduleIndexRebuild(0);
      });
      on(els.indexSearch, "input", (ev) => {
        if (isAtlasImeComposing(ev, indexIme)) return;
        scheduleIndexRebuild(120);
      });
      on(els.indexSort, "change", () => rebuildIndexRows());
      on(els.indexViewport, "scroll", () => renderVirtualIndexSlice());
      on(els.indexPanel, "keydown", (ev) => {
        if (isAtlasImeComposing(ev, indexIme)) return;
        if (ev.key === "ArrowDown") {
          ev.preventDefault();
          if (!st.indexRows.length) return;
          st.indexActiveIdx = Math.min(st.indexRows.length - 1, st.indexActiveIdx + 1);
          ensureIndexRowVisible(st.indexActiveIdx);
          renderVirtualIndexSlice();
        } else if (ev.key === "ArrowUp") {
          ev.preventDefault();
          if (!st.indexRows.length) return;
          st.indexActiveIdx = Math.max(0, st.indexActiveIdx - 1);
          ensureIndexRowVisible(st.indexActiveIdx);
          renderVirtualIndexSlice();
        } else if (ev.key === "Enter") {
          ev.preventDefault();
          activateIndexRow(st.indexActiveIdx);
        }
      });

      // Museum-grade Timeline Dock controls + interactive drag scrubbing
      on(els.timelineToggle, "click", () => {
        const next = els.timeline.hidden;
        els.timeline.hidden = !next;
        els.timelineToggle.setAttribute("aria-expanded", next ? "true" : "false");
        els.timelineToggle.classList.toggle("is-active", next);
        if (next) renderTimelineBars();
      });
      on(els.tlClose, "click", () => {
        els.timeline.hidden = true;
        els.timelineToggle.setAttribute("aria-expanded", "false");
        els.timelineToggle.classList.remove("is-active");
      });
      on(els.tlPlay, "click", () => toggleTimelinePlayback());
      container.querySelectorAll("[data-tl-speed]").forEach((btn) => {
        on(btn, "click", () => {
          const spd = Number(btn.dataset.tlSpeed || 1);
          st.tlSpeed = spd;
          container.querySelectorAll("[data-tl-speed]").forEach((b) => {
            b.classList.toggle("is-active", Number(b.dataset.tlSpeed) === spd);
          });
        });
      });
      on(els.tlJumpStart, "click", () => {
        if (!st.tlMonths.length) return;
        st.tlPlaying = false;
        if (els.tlPlay) els.tlPlay.innerHTML = atlasIcon("play");
        st.tlStartIdx = 0;
        st.tlEndIdx = 0;
        applyTimelineRange();
      });
      on(els.tlJumpPeak, "click", () => {
        if (!st.tlMonths.length) return;
        let peakIdx = 0;
        for (let i = 1; i < st.tlMonths.length; i += 1) {
          if ((st.tlMonths[i].count || 0) > (st.tlMonths[peakIdx].count || 0)) peakIdx = i;
        }
        st.tlPlaying = false;
        if (els.tlPlay) els.tlPlay.innerHTML = atlasIcon("play");
        st.tlStartIdx = 0;
        st.tlEndIdx = peakIdx;
        applyTimelineRange();
      });
      on(els.tlReset, "click", () => resetTimelineBrush());
      const getTimelineRatio = (clientX) => {
        if (!els.tlBars) return 0;
        const rect = els.tlBars.getBoundingClientRect();
        if (!rect || !rect.width) return 0;
        return clamp((clientX - rect.left) / rect.width, 0, 1);
      };
      on(els.tlBars, "pointerdown", (ev) => {
        if (!st.tlMonths.length) return;
        const ratio = getTimelineRatio(ev.clientX);
        st.tlScrubbing = true;
        st.tlBrushMoved = false;
        st.tlBrushAnchorNorm = ratio;
        st.tlDragStartMin = st.tlMinNorm;
        st.tlDragStartMax = st.tlCursorNorm;
        st.tlPlaying = false;
        if (els.tlPlay) els.tlPlay.innerHTML = atlasIcon("play");

        const handleEl = ev.target && typeof ev.target.closest === "function" ? ev.target.closest("[data-tl-handle]") : null;
        const isBrushed = !(st.tlMinNorm <= 0.002 && st.tlCursorNorm >= 0.998);
        if (handleEl && handleEl.dataset.tlHandle === "start") {
          st.tlBrushMode = "resize-start";
        } else if (handleEl && handleEl.dataset.tlHandle === "end") {
          st.tlBrushMode = "resize-end";
        } else if (isBrushed && ratio > st.tlMinNorm + 0.02 && ratio < st.tlCursorNorm - 0.02) {
          st.tlBrushMode = "move";
        } else {
          st.tlBrushMode = "brush";
        }
        els.tlBars.setPointerCapture && els.tlBars.setPointerCapture(ev.pointerId);
      });
      on(els.tlBars, "pointermove", (ev) => {
        if (!st.tlMonths.length) return;
        const ratio = getTimelineRatio(ev.clientX);
        if (!st.tlScrubbing) {
          const idx = clamp(Math.floor(ratio * st.tlMonths.length), 0, st.tlMonths.length - 1);
          const m = st.tlMonths[idx];
          if (m && els.tlHoverHint) {
            els.tlHoverHint.textContent = formatYearMonthZh(m.ym) + " · 新增 " + (m.count || 0) + " 条记忆（拖拉可刷选区间）";
          }
          return;
        }
        const delta = ratio - st.tlBrushAnchorNorm;
        if (Math.abs(delta) > 0.012) st.tlBrushMoved = true;
        if (st.tlBrushMode === "resize-start") {
          applyTimelineBrushNorm(clamp(ratio, 0, Math.max(0, st.tlCursorNorm - 0.02)), st.tlCursorNorm, 0.028);
        } else if (st.tlBrushMode === "resize-end") {
          applyTimelineBrushNorm(st.tlMinNorm, clamp(ratio, Math.min(1, st.tlMinNorm + 0.02), 1), 0.028);
        } else if (st.tlBrushMode === "move") {
          const span = Math.max(0.02, st.tlDragStartMax - st.tlDragStartMin);
          const nextLo = clamp(st.tlDragStartMin + delta, 0, 1 - span);
          applyTimelineBrushNorm(nextLo, nextLo + span, 0.024);
        } else if (st.tlBrushMoved) {
          const lo = Math.min(st.tlBrushAnchorNorm, ratio);
          const hi = Math.max(st.tlBrushAnchorNorm, ratio);
          applyTimelineBrushNorm(lo, Math.max(lo + 0.015, hi), 0.028);
        }
      });
      const endTlScrub = (ev) => {
        if (!st.tlScrubbing) return;
        const wasMoved = st.tlBrushMoved;
        const mode = st.tlBrushMode;
        st.tlScrubbing = false;
        st.tlBrushMode = "";
        if (!wasMoved && mode === "brush" && ev && Number.isFinite(ev.clientX)) {
          seekTimelineToClientX(ev.clientX);
        }
      };
      on(els.tlBars, "pointerup", endTlScrub);
      on(els.tlBars, "pointercancel", endTlScrub);
      on(els.tlBars, "dblclick", (ev) => {
        ev.preventDefault();
        resetTimelineBrush();
      });
      on(els.tlBars, "keydown", (ev) => {
        if (!st.tlMonths.length) return;
        const handleEl = ev.target && typeof ev.target.closest === "function" ? ev.target.closest("[data-tl-handle]") : null;
        if (!handleEl) return;
        const step = 1 / Math.max(2, st.tlMonths.length);
        if (ev.key === "ArrowLeft" || ev.key === "ArrowRight") {
          ev.preventDefault();
          const dir = ev.key === "ArrowRight" ? 1 : -1;
          if (handleEl.dataset.tlHandle === "start") {
            applyTimelineBrushNorm(clamp(st.tlMinNorm + dir * step, 0, Math.max(0, st.tlCursorNorm - step)), st.tlCursorNorm, 0.025);
          } else {
            applyTimelineBrushNorm(st.tlMinNorm, clamp(st.tlCursorNorm + dir * step, Math.min(1, st.tlMinNorm + step), 1), 0.025);
          }
        } else if (ev.key === "Home" || ev.key === "End") {
          ev.preventDefault();
          resetTimelineBrush();
        }
      });
      on(els.tlBars, "pointerleave", () => {
        if (!st.tlScrubbing && els.tlHoverHint) {
          const isFull = st.tlMinNorm <= 0.002 && st.tlCursorNorm >= 0.998;
          els.tlHoverHint.textContent = isFull
            ? "拖拉直方图双向刷选任意时段 · 双击还原全部"
            : formatTimelineTopicSummary(st.tlLastRangeStats);
        }
      });
      on(els.tlStart, "input", () => {
        st.tlStartIdx = Number(els.tlStart.value || 0);
        applyTimelineRange();
      });
      on(els.tlEnd, "input", () => {
        st.tlEndIdx = Number(els.tlEnd.value || 0);
        applyTimelineRange();
      });

      // Bottom Dock & View Popover Controls
      on(els.camBackBtn, "click", () => stepCameraHistory(-1));
      on(els.camFwdBtn, "click", () => stepCameraHistory(1));
      on(els.motionBtn, "click", () => {
        st.motionEnabled = !st.motionEnabled;
        syncControlButtons();
        markDirty();
      });
      on(els.stageThemeBtn, "click", () => {
        const nextStage = st.stageTheme === "dark" ? "light" : "dark";
        st.stageTheme = nextStage;
        if (nextStage === "dark" && st.starColorway === "archival_ivory") {
          st.starColorway = "observatory";
          saveAtlasStarColorway(st.starColorway, host);
          if (st.renderer3d && typeof st.renderer3d.setStarColorway === "function") {
            st.renderer3d.setStarColorway(st.starColorway);
          }
        }
        st.tokens = readThemeTokens(undefined, st.stageTheme, st.starColorway);
        syncControlButtons();
        if (st.renderer3d && typeof st.renderer3d.setTokens === "function") {
          st.renderer3d.setTokens(st.tokens, st.stageTheme);
        }
        invalidateBaseLayer();
        renderInteractiveLegend();
        if (els.timeline && !els.timeline.hidden) drawTimelineHistogramCanvas();
        markDirty();
      });
      const applyStarColorwayChoice = (nextColorway, persist) => {
        const clean = normalizeStarColorway(nextColorway);
        st.starColorway = clean;
        st.stageTheme = clean === "archival_ivory" ? "light" : "dark";
        st.tokens = readThemeTokens(undefined, st.stageTheme, st.starColorway);
        if (persist !== false) {
          saveAtlasStarColorway(st.starColorway, host);
        }
        syncControlButtons();
        if (st.renderer3d) {
          if (typeof st.renderer3d.setStarColorway === "function") st.renderer3d.setStarColorway(st.starColorway);
          if (typeof st.renderer3d.setTokens === "function") st.renderer3d.setTokens(st.tokens, st.stageTheme);
        }
        invalidateBaseLayer();
        renderInteractiveLegend();
        if (els.timeline && !els.timeline.hidden) drawTimelineHistogramCanvas();
        markDirty();
        announce("已切换画面风格：" + ((STAR_COLORWAY_META[clean] && STAR_COLORWAY_META[clean].short) || clean));
      };
      container.querySelectorAll("button[data-atlas-colorway]").forEach((btn) => {
        on(btn, "click", () => applyStarColorwayChoice(btn.dataset.atlasColorway, true));
      });
      const applyEdgeStyleChoice = (nextStyle, persist) => {
        const clean = normalizeEdgeStyle(nextStyle);
        st.edgeStyle = clean;
        st.edgeDensity = (EDGE_STYLE_META[clean] && EDGE_STYLE_META[clean].density) || "backbone";
        SESSION_CACHE.userOverrodeEdgeDensity = true;
        if (persist !== false) {
          st.hasSavedEdgeStyle = true;
          saveAtlasEdgePrefs({ style: st.edgeStyle, brightness: st.edgeBrightness });
        }
        syncControlButtons();
        if (st.dimMode === "3d" && st.renderer3d) {
          if (typeof st.renderer3d.setEdgeStyle === "function") st.renderer3d.setEdgeStyle(st.edgeStyle);
          else if (typeof st.renderer3d.setEdgeDensity === "function") st.renderer3d.setEdgeDensity(st.edgeDensity);
        }
        markDirty();
      };
      container.querySelectorAll("[data-atlas-edge-style]").forEach((btn) => {
        on(btn, "click", () => applyEdgeStyleChoice(btn.dataset.atlasEdgeStyle, true));
      });
      if (els.edgeBrightness) {
        const onBriInput = () => {
          st.edgeBrightness = clampEdgeBrightness(Number(els.edgeBrightness.value || 100) / 100);
          saveAtlasEdgePrefs({ style: st.edgeStyle, brightness: st.edgeBrightness });
          syncControlButtons();
          if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.setEdgeBrightness === "function") {
            st.renderer3d.setEdgeBrightness(st.edgeBrightness);
          }
          markDirty();
        };
        on(els.edgeBrightness, "input", onBriInput);
        on(els.edgeBrightness, "change", onBriInput);
      }
      on(els.edgesBtn, "click", () => {
        const idx = (EDGE_STYLE_ORDER.indexOf(st.edgeStyle) + 1) % EDGE_STYLE_ORDER.length;
        applyEdgeStyleChoice(EDGE_STYLE_ORDER[idx], true);
      });
      on(els.nebulaBtn, "click", () => {
        st.showNebula = !st.showNebula;
        invalidateBaseLayer();
        syncControlButtons();
        if (st.renderer3d && typeof st.renderer3d.setShowNebula === "function") {
          st.renderer3d.setShowNebula(st.showNebula);
        }
        markDirty();
      });
      on(els.hullsBtn, "click", () => {
        st.showHulls = !st.showHulls;
        st.baseKey = "";
        syncControlButtons();
        if (st.renderer3d && typeof st.renderer3d.setShowHulls === "function") {
          st.renderer3d.setShowHulls(st.showHulls);
        }
        markDirty();
      });
      on(els.perfBtn, "click", () => {
        const idx = (PERF_TIER_ORDER.indexOf(st.perfTier) + 1) % PERF_TIER_ORDER.length;
        st.perfTier = PERF_TIER_ORDER[idx];
        SESSION_CACHE.userOverrodeQuality = true;
        syncControlButtons();
        if (st.renderer3d && typeof st.renderer3d.setPerfTier === "function") {
          st.renderer3d.setPerfTier(st.perfTier);
        }
        resizeCanvases();
      });
      on(els.resetCamBtn, "click", () => resetCamera());
      on(els.immersiveBtn, "click", () => {
        st.immersive = true;
        closeViewPopover();
        closeBottomPopovers();
        syncControlButtons();
      });
      on(els.immersiveExit, "click", () => {
        st.immersive = false;
        syncControlButtons();
      });

      // Collector Postcard Studio Modal
      on(els.exportPngBtn, "click", () => {
        closeViewPopover();
        openPostcardStudio();
      });
      on(els.pcClose, "click", () => { closeAtlasModal(els.postcardModal); });
      on(els.postcardModal, "click", (ev) => {
        if (ev.target === els.postcardModal) closeAtlasModal(els.postcardModal);
      });
      container.querySelectorAll("[data-pc-ratio]").forEach((btn) => {
        on(btn, "click", () => {
          st.pcRatio = btn.dataset.pcRatio || "4:3";
          container.querySelectorAll("[data-pc-ratio]").forEach((b) => {
            b.classList.toggle("is-active", b.dataset.pcRatio === st.pcRatio);
          });
          renderPostcardToCanvas(els.pcPreview, 1);
        });
      });
      [els.pcTitle, els.pcQuote].forEach((inp) => {
        on(inp, "input", () => renderPostcardToCanvas(els.pcPreview, 1));
      });
      [els.pcFrame, els.pcStats, els.pcSeal].forEach((chk) => {
        on(chk, "change", () => renderPostcardToCanvas(els.pcPreview, 1));
      });
      on(els.pcDownloadPng, "click", () => downloadPostcardPng());
      on(els.pcDownloadJson, "click", () => exportSubgraphJson());
      on(els.pcDownloadGexf, "click", () => { exportSubgraphXml("gexf"); });
      on(els.pcDownloadGraphml, "click", () => { exportSubgraphXml("graphml"); });
      on(els.exportJsonBtn, "click", () => {
        closeViewPopover();
        exportSubgraphJson();
      });

      /* ---------- Startup Display Defaults Modal (14 Persisted Controls + 1-Click Reset) ---------- */
      function snapshotLiveDefaults() {
        return normalizeAtlasDefaults({
          dim_mode: st.dimMode,
          view_mode: st.viewMode,
          projection_mode: st.projectionMode,
          graph_tier: st.graphTier === "full" ? "full" : "macro",
          star_colorway: st.starColorway,
          stage_theme: st.stageTheme,
          show_nebula: st.showNebula,
          show_hulls: st.showHulls,
          motion_enabled: st.motionEnabled,
          edge_style: st.edgeStyle,
          edge_brightness: st.edgeBrightness,
          label_density: st.labelDensity,
          color_by: st.filters.colorBy,
          perf_tier: st.hasCustomPerfTier ? st.perfTier : st.perfTierPref,
        });
      }

      function populateDefaultsForm(rawDefaults) {
        const d = normalizeAtlasDefaults(rawDefaults);
        if (els.defDimMode) els.defDimMode.value = d.dim_mode;
        if (els.defViewMode) els.defViewMode.value = d.view_mode;
        if (els.defProjectionMode) els.defProjectionMode.value = d.projection_mode;
        if (els.defGraphTier) els.defGraphTier.value = d.graph_tier;
        if (els.defStarColorway) els.defStarColorway.value = d.star_colorway;
        if (els.defStageTheme) els.defStageTheme.value = d.star_colorway === "archival_ivory" ? "light" : d.stage_theme;
        if (els.defColorBy) els.defColorBy.value = d.color_by;
        if (els.defShowNebula) els.defShowNebula.checked = Boolean(d.show_nebula);
        if (els.defShowHulls) els.defShowHulls.checked = Boolean(d.show_hulls);
        if (els.defMotionEnabled) els.defMotionEnabled.checked = Boolean(d.motion_enabled);
        if (els.defEdgeStyle) els.defEdgeStyle.value = d.edge_style;
        const briPct = Math.round(clamp(Number(d.edge_brightness) || 1.0, 0.4, 1.8) * 100);
        if (els.defEdgeBrightness) els.defEdgeBrightness.value = String(briPct);
        if (els.defEdgeBrightnessVal) els.defEdgeBrightnessVal.textContent = briPct + "%";
        if (els.defLabelDensity) els.defLabelDensity.value = d.label_density;
        if (els.defPerfTier) els.defPerfTier.value = d.perf_tier;
      }

      function readDefaultsForm() {
        return normalizeAtlasDefaults({
          dim_mode: els.defDimMode ? els.defDimMode.value : st.dimMode,
          view_mode: els.defViewMode ? els.defViewMode.value : st.viewMode,
          projection_mode: els.defProjectionMode ? els.defProjectionMode.value : st.projectionMode,
          graph_tier: els.defGraphTier ? els.defGraphTier.value : st.graphTier,
          star_colorway: els.defStarColorway ? els.defStarColorway.value : st.starColorway,
          stage_theme: els.defStageTheme ? els.defStageTheme.value : st.stageTheme,
          color_by: els.defColorBy ? els.defColorBy.value : st.filters.colorBy,
          show_nebula: els.defShowNebula ? Boolean(els.defShowNebula.checked) : st.showNebula,
          show_hulls: els.defShowHulls ? Boolean(els.defShowHulls.checked) : st.showHulls,
          motion_enabled: els.defMotionEnabled ? Boolean(els.defMotionEnabled.checked) : st.motionEnabled,
          edge_style: els.defEdgeStyle ? els.defEdgeStyle.value : st.edgeStyle,
          edge_brightness: els.defEdgeBrightness ? Number(els.defEdgeBrightness.value || 100) / 100 : st.edgeBrightness,
          label_density: els.defLabelDensity ? els.defLabelDensity.value : st.labelDensity,
          perf_tier: els.defPerfTier ? els.defPerfTier.value : st.perfTierPref,
        });
      }

      async function applyDisplayDefaultsLive(rawDefaults, applyOpts) {
        const ao = applyOpts || {};
        const d = normalizeAtlasDefaults(rawDefaults);
        const prevView = st.viewMode;
        const prevProj = st.projectionMode;
        const prevTier = st.graphTier;
        const prevDim = st.dimMode;

        st.starColorway = d.star_colorway;
        st.stageTheme = d.star_colorway === "archival_ivory" ? "light" : d.stage_theme;
        st.tokens = readThemeTokens(undefined, st.stageTheme, st.starColorway);
        st.showNebula = Boolean(d.show_nebula);
        st.showHulls = Boolean(d.show_hulls);
        st.motionEnabled = reducedMotion ? false : Boolean(d.motion_enabled);
        st.edgeStyle = d.edge_style;
        st.edgeDensity = EDGE_STYLE_TO_DENSITY[d.edge_style] || "backbone";
        st.edgeBrightness = d.edge_brightness;
        st.hasSavedEdgeStyle = !ao.isReset && d.edge_style !== ATLAS_DISPLAY_FACTORY_DEFAULTS.edge_style;
        if (ao.isReset) {
          SESSION_CACHE.userOverrodeQuality = false;
          SESSION_CACHE.userOverrodeEdgeDensity = false;
        }
        st.labelDensity = d.label_density;
        st.filters.colorBy = d.color_by;
        if (els.fColor) els.fColor.value = d.color_by;
        st.perfTierPref = d.perf_tier;
        st.hasCustomPerfTier = d.perf_tier !== "auto";
        if (d.perf_tier !== "auto") {
          st.perfTier = d.perf_tier;
          SESSION_CACHE.userOverrodeQuality = true;
        } else if (SESSION_CACHE.perfTier && PERF_TIER_ORDER.includes(SESSION_CACHE.perfTier.render_quality)) {
          st.perfTier = SESSION_CACHE.perfTier.render_quality;
        } else {
          st.perfTier = "high";
        }
        st.projectionMode = d.projection_mode;
        st.graphTier = d.graph_tier;
        st.baseKey = "";

        if (ao.applyNavigation) {
          st.viewMode = ao.respectExplicitOpts && explicitTabOpt ? explicitTabOpt : d.view_mode;
          if (!ao.skipDataLoad) {
            if (st.viewMode === "graph" && (prevView !== "graph" || prevTier !== st.graphTier)) {
              await loadGraph(st.graphTier === "full" ? "full" : "macro", { confirmed: true });
            } else if (st.viewMode === "vector" && (prevView !== "vector" || prevProj !== st.projectionMode)) {
              await loadVectorSpace();
            }
          }
          const targetDim = ao.respectExplicitOpts && explicitDimOpt ? explicitDimOpt : d.dim_mode;
          if (ao.skipDataLoad) {
            st.dimMode = targetDim;
          } else if (targetDim !== prevDim || (targetDim === "3d" && !st.renderer3d)) {
            await switchDimension(targetDim);
          }
        }

        syncModeButtons();
        syncControlButtons();
        if (st.renderer3d) {
          if (typeof st.renderer3d.setTokens === "function") st.renderer3d.setTokens(st.tokens, st.stageTheme);
          if (typeof st.renderer3d.setStarColorway === "function") st.renderer3d.setStarColorway(st.starColorway);
          if (typeof st.renderer3d.setShowNebula === "function") st.renderer3d.setShowNebula(st.showNebula);
          if (typeof st.renderer3d.setShowHulls === "function") st.renderer3d.setShowHulls(st.showHulls);
          if (typeof st.renderer3d.setMotionEnabled === "function") st.renderer3d.setMotionEnabled(st.motionEnabled);
          if (typeof st.renderer3d.setEdgeDensity === "function") st.renderer3d.setEdgeDensity(st.edgeDensity);
          if (typeof st.renderer3d.setEdgeStyle === "function") st.renderer3d.setEdgeStyle(st.edgeStyle);
          if (typeof st.renderer3d.setEdgeBrightness === "function") st.renderer3d.setEdgeBrightness(st.edgeBrightness);
          if (typeof st.renderer3d.setLabelDensity === "function") st.renderer3d.setLabelDensity(st.labelDensity);
          if (typeof st.renderer3d.setPerfTier === "function") st.renderer3d.setPerfTier(st.perfTier);
          if (st.viewMode === "vector" && st.vectorData && typeof st.renderer3d.updateFilterMask === "function") {
            st.renderer3d.updateFilterMask(st.vectorMask, st.filters.colorBy);
          }
        }
        invalidateBaseLayer();
        renderInteractiveLegend();
        resizeCanvases();
        markDirty();
      }

      function syncCachedHostUiPrefs(nextDefaults, savedFlag, colorwayVal) {
        if (!host || !host.state || typeof host.state !== "object") return;
        const cur = (host.state.uiPreferences && typeof host.state.uiPreferences === "object")
          ? Object.assign({}, host.state.uiPreferences)
          : {};
        cur.atlas_defaults = normalizeAtlasDefaults(nextDefaults);
        cur.atlas_defaults_saved = Boolean(savedFlag);
        cur.atlas_star_colorway = colorwayVal !== undefined ? String(colorwayVal) : (savedFlag ? cur.atlas_defaults.star_colorway : "");
        host.state.uiPreferences = cur;
      }

      openDefaultsModalImpl = (settingKey) => {
        closeViewPopover();
        populateDefaultsForm(st.savedDefaultsActive ? st.savedDefaults : snapshotLiveDefaults());
        openAtlasModal(els.defaultsModal);
        const rawKey = String(settingKey || "").trim().replace(/^atlas_defaults\./, "");
        const controlId = ATLAS_DEFAULT_CONTROL_IDS[rawKey] || (rawKey && rawKey.startsWith("atlasDef") ? rawKey : "");
        if (controlId && els.defaultsModal) {
          const highlight = () => {
            if (st.disposed || !els.defaultsModal || els.defaultsModal.hidden) return;
            const ctrl = els.defaultsModal.querySelector("#" + controlId);
            if (!ctrl) return;
            const fieldWrap = ctrl.closest ? ctrl.closest(".atlas-defaults-field, .atlas-check") : null;
            const targetEl = fieldWrap || ctrl;
            if (typeof targetEl.scrollIntoView === "function") {
              try { targetEl.scrollIntoView({ behavior: "smooth", block: "center" }); } catch (_) { targetEl.scrollIntoView(); }
            }
            els.defaultsModal.querySelectorAll(".is-search-hit").forEach((el) => el.classList.remove("is-search-hit"));
            targetEl.classList.add("is-search-hit");
            window.clearTimeout(defaultsHitTimer);
            defaultsHitTimer = window.setTimeout(() => {
              targetEl.classList.remove("is-search-hit");
            }, 2200);
            if (typeof ctrl.focus === "function") {
              try { ctrl.focus({ preventScroll: true }); } catch (_) { ctrl.focus(); }
            }
          };
          if (typeof requestAnimationFrame === "function") requestAnimationFrame(highlight);
          else highlight();
        }
      };

      on(els.defaultsBtn, "click", () => openDefaultsModal());
      on(els.defaultsClose, "click", () => { closeAtlasModal(els.defaultsModal); });
      on(els.defaultsModal, "click", (ev) => {
        if (ev.target === els.defaultsModal) closeAtlasModal(els.defaultsModal);
      });
      on(els.defStarColorway, "change", () => {
        if (els.defStarColorway && els.defStageTheme && els.defStarColorway.value === "archival_ivory") {
          els.defStageTheme.value = "light";
        }
      });
      if (els.defEdgeBrightness) {
        const syncDefBri = () => {
          if (els.defEdgeBrightnessVal) els.defEdgeBrightnessVal.textContent = String(els.defEdgeBrightness.value || 100) + "%";
        };
        on(els.defEdgeBrightness, "input", syncDefBri);
        on(els.defEdgeBrightness, "change", syncDefBri);
      }
      on(els.defaultsSyncCurrentBtn, "click", () => {
        populateDefaultsForm(snapshotLiveDefaults());
        if (typeof host.toast === "function") host.toast("已读取当前视图配置", "ok");
      });
      on(els.defaultsResetBtn, "click", async () => {
        const factory = normalizeAtlasDefaults(ATLAS_DISPLAY_FACTORY_DEFAULTS);
        st.savedDefaults = Object.assign({}, factory);
        st.savedDefaultsActive = false;
        populateDefaultsForm(factory);
        clearAtlasDefaultsFallback();
        syncCachedHostUiPrefs(factory, false, "");
        await applyDisplayDefaultsLive(factory, { applyNavigation: true, isReset: true });
        let resetSyncFailed = false;
        if (host && typeof host.apiPost === "function") {
          try {
            await host.apiPost("/ui-preferences/save", { atlas_defaults: null, atlas_star_colorway: "" });
          } catch (_) {
            resetSyncFailed = true;
          }
        }
        if (typeof host.toast === "function") {
          host.toast(
            resetSyncFailed ? "已恢复本地默认显示设置，但同步到服务端失败" : "已恢复全部默认显示设置",
            resetSyncFailed ? "warn" : "ok"
          );
        }
      });
      on(els.defaultsSaveBtn, "click", async () => {
        const nextDef = readDefaultsForm();
        st.savedDefaults = Object.assign({}, nextDef);
        st.savedDefaultsActive = true;
        saveAtlasDefaultsFallback(nextDef);
        syncCachedHostUiPrefs(nextDef, true, nextDef.star_colorway);
        let saveSyncFailed = false;
        if (host && typeof host.apiPost === "function") {
          try {
            await host.apiPost("/ui-preferences/save", { atlas_defaults: nextDef });
          } catch (_) {
            saveSyncFailed = true;
          }
        }
        await applyDisplayDefaultsLive(nextDef, { applyNavigation: true, isReset: false });
        closeAtlasModal(els.defaultsModal);
        if (typeof host.toast === "function") {
          host.toast(
            saveSyncFailed ? "已保存启动默认设置（仅本地生效，同步服务端失败）" : "已保存启动默认设置",
            saveSyncFailed ? "warn" : "ok"
          );
        }
      });

      on(els.helpBtn, "click", () => {
        closeViewPopover();
        if (els.shortcuts.hidden) openAtlasModal(els.shortcuts);
        else closeAtlasModal(els.shortcuts);
      });
      on(els.shortcutsClose, "click", () => { closeAtlasModal(els.shortcuts); });
      on(els.shortcuts, "click", (ev) => { if (ev.target === els.shortcuts) closeAtlasModal(els.shortcuts); });

      // Global Keyboard Shortcuts (WCAG 2.1.2 Zero-Trap Tab + Modal Focus Containment + Layered Esc Stack + IME Guard)
      const atlasImeState = createImeState();
      on(document, "compositionstart", () => markImeCompositionStart(atlasImeState), true);
      on(document, "compositionend", () => markImeCompositionEnd(atlasImeState), true);
      on(document, "keydown", async (ev) => {
        if (st.disposed) return;
        const activeModal = getActiveAtlasModal();
        if (activeModal) {
          if (
            typeof document !== "undefined" &&
            document &&
            typeof document.querySelector === "function" &&
            document.querySelector("#configSearchModal:not([hidden]), #mcBiOverlay:not([hidden]), .inline-confirm-overlay, #assemblyViewer:not([hidden]), #mobileMoreSheet:not([hidden])")
          ) {
            return;
          }
        } else if (isGlobalOverlayBlockingAtlas()) {
          return;
        }
        if (isAtlasImeComposing(ev, atlasImeState)) return;
        const tag = ev.target && ev.target.tagName ? ev.target.tagName.toUpperCase() : "";
        const inInput = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (ev.target && ev.target.isContentEditable);

        // WCAG 2.1.2 compliant ARIA dialog focus containment ONLY while a modal dialog is open;
        // outside modals, Tab is NEVER intercepted so users can freely traverse sidebar -> topbar -> canvas -> dock -> drawer!
        if (ev.key === "Tab") {
          if (activeModal) {
            const focusables = getModalFocusables(activeModal);
            if (focusables.length > 0) {
              const first = focusables[0];
              const last = focusables[focusables.length - 1];
              const cur = typeof document !== "undefined" ? document.activeElement : null;
              if (ev.shiftKey) {
                if (!cur || cur === first || !activeModal.contains(cur)) {
                  ev.preventDefault();
                  last.focus();
                }
              } else if (!cur || cur === last || !activeModal.contains(cur)) {
                ev.preventDefault();
                first.focus();
              }
            }
          }
          return;
        }

        // Ctrl/Cmd+K is exclusively owned by the site-wide unified command palette; Atlas never intercepts it.
        if ((ev.ctrlKey || ev.metaKey) && String(ev.key || "").toLowerCase() === "k") {
          return;
        }

        if (ev.key === "Escape") {
          if (document.querySelector(".inline-confirm-overlay")) return;
          if (els.defaultsModal && !els.defaultsModal.hidden) {
            ev.preventDefault();
            ev.stopImmediatePropagation();
            closeAtlasModal(els.defaultsModal);
            return;
          }
          if (els.postcardModal && !els.postcardModal.hidden) {
            ev.preventDefault();
            ev.stopImmediatePropagation();
            closeAtlasModal(els.postcardModal);
            return;
          }
          if (!els.shortcuts.hidden) {
            ev.preventDefault();
            ev.stopImmediatePropagation();
            closeAtlasModal(els.shortcuts);
            return;
          }
          if (els.viewPopover && !els.viewPopover.hidden) {
            ev.preventDefault();
            ev.stopImmediatePropagation();
            closeViewPopover();
            return;
          }
          if ((els.statPopover && !els.statPopover.hidden) || (els.legendPopover && !els.legendPopover.hidden)) {
            ev.preventDefault();
            ev.stopImmediatePropagation();
            closeBottomPopovers();
            return;
          }
          if (inInput && ev.target && typeof ev.target.blur === "function") {
            ev.preventDefault();
            ev.stopImmediatePropagation();
            ev.target.blur();
            return;
          }
          if (!els.indexPanel.hidden) {
            ev.preventDefault();
            ev.stopImmediatePropagation();
            els.indexPanel.hidden = true;
            els.indexToggle && els.indexToggle.classList.remove("is-active");
            return;
          }
          if (!els.filters.hidden) {
            ev.preventDefault();
            ev.stopImmediatePropagation();
            els.filters.hidden = true;
            els.filterToggle && els.filterToggle.classList.remove("is-active");
            return;
          }
          const drawer = document.getElementById("drawer");
          if (drawer && drawer.classList.contains("is-open")) {
            ev.preventDefault();
            ev.stopImmediatePropagation();
            await closePeekDrawer(true);
            return;
          }
          if (st.probeResult) {
            ev.preventDefault();
            ev.stopImmediatePropagation();
            clearProbe();
            return;
          }
          if (st.geoSpotFilter) {
            ev.preventDefault();
            ev.stopImmediatePropagation();
            clearGeoSpotlight();
            return;
          }
          if (st.selected) {
            ev.preventDefault();
            ev.stopImmediatePropagation();
            st.selected = null;
            sync3DSelection();
            markDirty();
          }
          return;
        }

        if (inInput || activeModal) return;

        // Keyboard ↑ / ↓ / Enter stepping through Semantic Probe results
        if (
          st.probeResult &&
          Array.isArray(st.probeResult.hits) &&
          st.probeResult.hits.length &&
          els.probePanel &&
          !els.probePanel.hidden &&
          els.indexPanel.hidden &&
          !ev.altKey &&
          !ev.ctrlKey &&
          !ev.metaKey
        ) {
          const hits = st.probeResult.hits;
          if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
            ev.preventDefault();
            const delta = ev.key === "ArrowDown" ? 1 : -1;
            const nextIdx =
              st.probeActiveIdx < 0
                ? delta > 0 ? 0 : hits.length - 1
                : clamp(st.probeActiveIdx + delta, 0, hits.length - 1);
            setProbeHover(hits[nextIdx].memory_id, nextIdx);
            const card = els.probeList && els.probeList.querySelector('[data-probe-idx="' + nextIdx + '"]');
            if (card && typeof card.scrollIntoView === "function") {
              card.scrollIntoView({ block: "nearest" });
            }
            return;
          }
          if (ev.key === "Enter" && st.probeActiveIdx >= 0) {
            ev.preventDefault();
            openProbeHitAt(st.probeActiveIdx);
            return;
          }
        }

        if (ev.altKey && ev.key === "ArrowLeft") {
          ev.preventDefault();
          stepCameraHistory(-1);
          return;
        }
        if (ev.altKey && ev.key === "ArrowRight") {
          ev.preventDefault();
          stepCameraHistory(1);
          return;
        }
        if (ev.ctrlKey || ev.metaKey || ev.altKey) return;

        const k = ev.key;
        // J / K keyboard roaming across clusters or structural hubs (replaces WCAG-violating Tab trap!)
        if (
          (k === "j" || k === "J" || k === "k" || k === "K") &&
          els.indexPanel.hidden &&
          (!els.defaultsModal || els.defaultsModal.hidden) &&
          (!els.postcardModal || els.postcardModal.hidden) &&
          (!els.shortcuts || els.shortcuts.hidden) &&
          (!els.viewPopover || els.viewPopover.hidden) &&
          (!els.filters || els.filters.hidden)
        ) {
          const targets =
            st.viewMode === "vector" && st.vectorData && Array.isArray(st.vectorData.clusters) && st.vectorData.clusters.length
              ? st.vectorData.clusters.map((cl) => ({
                  kind: "cluster",
                  id: cl.id,
                  label: cl.label || "星团",
                  x: cl.cx || 0,
                  y: cl.cy || 0,
                  z: cl.cz || 0,
                }))
              : st.viewMode === "graph" && st.graphData && Array.isArray(st.graphData.nodes)
                ? st.graphData.nodes
                    .filter((nd) => st.visibleNodeIds.has(nd.id) && nd.node_type !== "memory" && nd.node_type !== "cue")
                    .sort((a, b) => (b.degree || 0) + (b.person_weight || 0) * 0.4 - ((a.degree || 0) + (a.person_weight || 0) * 0.4))
                    .slice(0, 24)
                    .map((nd) => ({
                      kind: "node",
                      id: nd.id,
                      label: nd.label || nd.id,
                      x: nd.x || 0,
                      y: nd.y || 0,
                      z: nd.z || 0,
                      data: nd,
                    }))
                : [];
          if (targets.length > 0) {
            ev.preventDefault();
            const delta = (k === "k" || k === "K") ? -1 : 1;
            st.kbCycleIdx = ((st.kbCycleIdx + delta) % targets.length + targets.length) % targets.length;
            const cur = targets[st.kbCycleIdx];
            if (cur.kind === "cluster") {
              flyToWorld(cur.x, cur.y, 1.85, { wz: cur.z, durationMs: 520 });
              if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.setClusterHover === "function") {
                st.renderer3d.setClusterHover(cur.id);
              }
              announce("已定位到星团：" + cur.label + "（" + (st.kbCycleIdx + 1) + "/" + targets.length + "）");
            } else {
              flyToWorld(cur.x, cur.y, 2.2, { wz: cur.z, durationMs: 520 });
              st.hovered = { kind: "node", id: cur.id, data: cur.data };
              announce("已定位到节点：" + cur.label + "（" + (st.kbCycleIdx + 1) + "/" + targets.length + "）");
            }
            markDirty();
            return;
          }
        }

        // Arrow keys: smoothly orbit 3D camera or pan 2D camera
        if (k === "ArrowLeft" || k === "ArrowRight" || k === "ArrowUp" || k === "ArrowDown") {
          ev.preventDefault();
          if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.nudgeOrbit === "function") {
            const dy = k === "ArrowLeft" ? 0.18 : k === "ArrowRight" ? -0.18 : 0;
            const dp = k === "ArrowUp" ? 0.14 : k === "ArrowDown" ? -0.14 : 0;
            st.renderer3d.nudgeOrbit(dy, dp);
          } else {
            const step = 0.18 / Math.max(0.35, st.cam.zoom);
            if (k === "ArrowLeft") st.cam.x -= step;
            else if (k === "ArrowRight") st.cam.x += step;
            else if (k === "ArrowUp") st.cam.y -= step;
            else if (k === "ArrowDown") st.cam.y += step;
            markDirty();
          }
          return;
        }

        if (k === "/") {
          ev.preventDefault();
          if (typeof ev.stopImmediatePropagation === "function") ev.stopImmediatePropagation();
          else if (typeof ev.stopPropagation === "function") ev.stopPropagation();
          if (els.probeInput) els.probeInput.focus();
        } else if (k === "2") {
          switchDimension("2d");
          announce("已切换至平面 2D 星图");
        } else if (k === "3") {
          switchDimension("3d");
          announce("已切换至立体 3D 星图");
        } else if (k === "v" || k === "V") {
          if (st.viewMode !== "vector") {
            clearHoverAndTooltip();
            clearProbe();
            st.viewMode = "vector";
            syncModeButtons();
            loadVectorSpace();
          }
        } else if (k === "g" || k === "G") {
          if (st.viewMode !== "graph") {
            clearHoverAndTooltip();
            clearProbe();
            st.viewMode = "graph";
            syncModeButtons();
            loadGraph("macro");
          }
        } else if (k === "r" || k === "R") {
          resetCamera();
        } else if (k === " ") {
          if (tag === "BUTTON" || tag === "A") return;
          ev.preventDefault();
          if (els.timeline && !els.timeline.hidden) toggleTimelinePlayback();
          else {
            st.motionEnabled = !st.motionEnabled;
            syncControlButtons();
            announce(st.motionEnabled ? "已恢复画面漂移" : "已暂停画面漂移");
            markDirty();
          }
        } else if (k === "l" || k === "L") {
          const idx = (EDGE_STYLE_ORDER.indexOf(st.edgeStyle) + 1) % EDGE_STYLE_ORDER.length;
          applyEdgeStyleChoice(EDGE_STYLE_ORDER[idx], true);
        } else if (k === "f" || k === "F") {
          if (st.selected && st.selected.kind === "memory" && st.vectorData) {
            const cols = st.vectorData.columns;
            flyToWorld(cols.x[st.selected.index], cols.y[st.selected.index], 3.2, { wz: (cols.z && cols.z[st.selected.index]) || 0, drawerOffset: true });
            announce("已聚焦此节点");
          } else if (st.selected && st.selected.kind === "node" && st.selected.data) {
            flyToWorld(st.selected.data.x || 0, st.selected.data.y || 0, 2.6, { wz: st.selected.data.z || 0, drawerOffset: true });
            announce("已聚焦选中图谱节点");
          } else {
            st.immersive = !st.immersive;
            syncControlButtons();
            announce(st.immersive ? "已进入全屏浏览" : "已退出全屏浏览");
          }
        } else if (k === "i" || k === "I") {
          toggleIndex();
        } else if (k === "h" || k === "H") {
          st.immersive = !st.immersive;
          syncControlButtons();
          announce(st.immersive ? "已进入全屏浏览" : "已退出全屏浏览");
        } else if (k === "?") {
          if (els.shortcuts.hidden) openAtlasModal(els.shortcuts);
          else closeAtlasModal(els.shortcuts);
        } else if (k === "[" && st.tlMonths.length) {
          st.tlEndIdx = Math.max(st.tlStartIdx, st.tlEndIdx - 1);
          applyTimelineRange();
        } else if (k === "]" && st.tlMonths.length) {
          st.tlEndIdx = Math.min(st.tlMonths.length - 1, st.tlEndIdx + 1);
          applyTimelineRange();
        }
      }, true);

      // Minimal 36px 3D Celestial Compass: click to smoothly align back to true north
      on(els.compass3d, "click", () => {
        if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.resetCamera === "function") {
          st.renderer3d.resetCamera(true);
          announce("三维视角已回正北");
        } else {
          resetCamera();
        }
      });

      // Theme, palette, cinema mode, resize, and visibility listeners
      const refreshTokens = () => {
        st.tokens = readThemeTokens(undefined, st.stageTheme, st.starColorway);
        const activeDrawer = typeof document !== "undefined" ? document.getElementById("drawer") : null;
        if (activeDrawer && activeDrawer.classList && activeDrawer.classList.contains("is-atlas-inspector")) {
          activeDrawer.dataset.atlasStage = st.stageTheme || "dark";
          activeDrawer.dataset.atlasStarColorway = st.starColorway || "observatory";
        }
        if (st.renderer3d && typeof st.renderer3d.setTokens === "function") {
          st.renderer3d.setTokens(st.tokens, st.stageTheme);
        }
        renderInteractiveLegend();
        if (els.timeline && !els.timeline.hidden) drawTimelineHistogramCanvas();
        markDirty();
      };
      const drawerHoverEl = typeof document !== "undefined" ? document.getElementById("drawer") : null;
      if (drawerHoverEl) {
        on(drawerHoverEl, "pointerenter", () => {
          st.pointerOverDrawer = true;
          clearHoverAndTooltip();
        });
        on(drawerHoverEl, "pointerleave", () => {
          st.pointerOverDrawer = false;
        });
      }
      const hudBottomEl = els.root && typeof els.root.querySelector === "function" ? els.root.querySelector(".atlas-hud-bottom") : null;
      if (hudBottomEl) {
        on(hudBottomEl, "transitionend", (ev) => {
          if (st.disposed) return;
          if (!ev || !ev.propertyName || ev.propertyName === "right" || ev.propertyName === "width") {
            if (st.legendItems && st.legendItems.length) fitLegendStrip();
          }
        });
      }
      on(window, "mc:theme", refreshTokens);
      on(window, "mc:palette", refreshTokens);
      on(window, "mc:mode", refreshTokens);
      on(window, "resize", () => {
        resizeCanvases();
        syncDrawerOpenState();
      });
      if (typeof ResizeObserver === "function" && els.stage) {
        let stageResizeRaf = 0;
        const stageResizeObs = new ResizeObserver(() => {
          if (st.disposed || stageResizeRaf) return;
          stageResizeRaf = requestAnimationFrame(() => {
            stageResizeRaf = 0;
            if (!st.disposed) {
              resizeCanvases();
              syncDrawerOpenState();
            }
          });
        });
        stageResizeObs.observe(els.stage);
        cleanupFns.push(() => {
          if (stageResizeRaf) {
            cancelAnimationFrame(stageResizeRaf);
            stageResizeRaf = 0;
          }
          stageResizeObs.disconnect();
        });
      }
      on(document, "visibilitychange", () => {
        if (document.hidden) {
          st.prevActiveFrameMs = 0;
          if (st.rafId) {
            cancelAnimationFrame(st.rafId);
            st.rafId = 0;
          }
          if (st.paceTimer) {
            clearTimeout(st.paceTimer);
            st.paceTimer = 0;
          }
        } else {
          markDirty();
        }
      });

      // Live prefers-reduced-motion media query listener (freezes 3D uTime & 2D shimmer immediately on OS toggle)
      if (typeof window !== "undefined" && typeof window.matchMedia === "function") {
        try {
          const rmQuery = window.matchMedia("(prefers-reduced-motion: reduce)");
          const onRmChange = (ev) => {
            if (st.disposed) return;
            reducedMotion = Boolean(ev && ev.matches);
            if (reducedMotion) {
              st.motionEnabled = false;
            }
            if (st.renderer3d) {
              if (typeof st.renderer3d.setReducedMotion === "function") st.renderer3d.setReducedMotion(reducedMotion);
              if (typeof st.renderer3d.setMotionEnabled === "function") st.renderer3d.setMotionEnabled(st.motionEnabled);
            }
            syncControlButtons();
            markDirty();
          };
          if (typeof rmQuery.addEventListener === "function") {
            rmQuery.addEventListener("change", onRmChange);
            cleanupFns.push(() => rmQuery.removeEventListener("change", onRmChange));
          } else if (typeof rmQuery.addListener === "function") {
            rmQuery.addListener(onRmChange);
            cleanupFns.push(() => rmQuery.removeListener(onRmChange));
          }
        } catch (_) { /* ignore */ }
      }

      const drawerCloseBtn = typeof document !== "undefined" ? document.getElementById("drawerClose") : null;
      if (drawerCloseBtn && typeof drawerCloseBtn.addEventListener === "function") {
        const onAtlasDrawerClose = (ev) => {
          if (st.disposed) return;
          const d = document.getElementById("drawer");
          if (
            d &&
            d.classList &&
            d.classList.contains("is-open") &&
            (d.classList.contains("is-atlas-peek") || d.classList.contains("is-atlas-inspector"))
          ) {
            ev.preventDefault();
            if (typeof ev.stopImmediatePropagation === "function") ev.stopImmediatePropagation();
            closePeekDrawer(true);
          }
        };
        drawerCloseBtn.addEventListener("click", onAtlasDrawerClose, true);
        cleanupFns.push(() => drawerCloseBtn.removeEventListener("click", onAtlasDrawerClose, true));
      }

      bindSheetGestures();
      bindPopoverSwipeDismiss();

      if (typeof MutationObserver === "function") {
        const obs = new MutationObserver(refreshTokens);
        obs.observe(document.documentElement, {
          attributes: true,
          attributeFilter: ["data-theme", "data-palette", "data-ui-mode"],
        });
        cleanupFns.push(() => obs.disconnect());
        const drawerEl = typeof document !== "undefined" ? document.getElementById("drawer") : null;
        if (drawerEl) {
          const drawerObs = new MutationObserver(syncDrawerOpenState);
          drawerObs.observe(drawerEl, { attributes: true, attributeFilter: ["class"] });
          cleanupFns.push(() => drawerObs.disconnect());
        }
      }
      syncDrawerOpenState();
    }

    function toggleTimelinePlayback() {
      if (!st.tlMonths.length) return;
      st.tlPlaying = !st.tlPlaying;
      if (st.tlPlaying && (st.tlEndIdx >= st.tlMonths.length - 1 || st.tlCursorNorm >= 0.995)) {
        st.tlEndIdx = st.tlStartIdx;
        st.tlCursorNorm = st.tlMinNorm || 0;
        applyTimelineRange();
      }
      st.tlLastStepMs = performance.now();
      if (els.tlPlay) els.tlPlay.innerHTML = st.tlPlaying ? atlasIcon("pause") : atlasIcon("play");
      announce(st.tlPlaying ? "开始播放记忆时光轴" : "已暂停记忆时光轴");
      markDirty();
    }

    /* ---------- Lifecycle: Parallel Instant Boot & Strict Dispose ---------- */
    async function boot() {
      if (typeof document !== "undefined" && document.body) {
        document.body.classList.add("is-atlas-active");
        const topbarHint = document.querySelector(".topbar-hint");
        if (topbarHint) {
          st._prevTopbarHint = topbarHint.textContent;
          topbarHint.textContent = "按语义相近度与人物关联排列的记忆图谱";
        }
      }
      const hasExplicitBootFocus = Boolean(
        st.pendingFocus.memoryId ||
        st.pendingFocus.geoPlaceId ||
        st.pendingFocus.placeName ||
        st.pendingFocus.personId ||
        st.pendingFocus.nodeId
      );
      if (!hasExplicitBootFocus && typeof document !== "undefined") {
        const staleDrawer = document.getElementById("drawer");
        if (staleDrawer && staleDrawer.classList && staleDrawer.classList.contains("is-open")) {
          if (typeof host.closeDrawer === "function") host.closeDrawer();
          else staleDrawer.classList.remove("is-open");
        }
      }
      if (SESSION_CACHE.perfTier) {
        applyServerPerfTier(SESSION_CACHE.perfTier);
      }
      if (SESSION_CACHE.overview) {
        st.overview = SESSION_CACHE.overview;
      }
      syncModeButtons();
      syncControlButtons();
      if (els.fBot && st.filters.bot) {
        const hasOpt = Array.from(els.fBot.options || []).some((o) => o.value === st.filters.bot);
        if (!hasOpt) {
          const opt = document.createElement("option");
          opt.value = st.filters.bot;
          opt.textContent = st.filters.bot;
          els.fBot.appendChild(opt);
        }
        els.fBot.value = st.filters.bot;
      }
      bindCanvas2DEvents();
      bindControls();
      resizeCanvases();
      ensureHullsExportModule();
      const pageSearch = typeof host.currentPageSearch === "function" ? host.currentPageSearch() : (typeof location !== "undefined" ? (location.search || "") : "");
      // Parallel 3D prewarm: as soon as Atlas opens (and eagerly when 3D is targeted), overlap module graph fetch with backend APIs!
      injectAtlas3DModulePreloads(pageSearch);
      let prewarm3dTask = st.dimMode === "3d" ? prewarmAtlas3DEngine(pageSearch).catch(() => null) : null;

      // Hydrate persisted startup defaults BEFORE first starfield fetch when host did not pre-cache /ui-preferences
      if (!hostCachedPrefs && host && typeof host.apiGet === "function") {
        try {
          const prefRes = await Promise.resolve(host.apiGet("/ui-preferences")).catch(() => null);
          if (st.disposed) return;
          const extracted = extractPrefsDefaults(prefRes);
          if (extracted) {
            const prefBody = prefRes && prefRes.data && typeof prefRes.data === "object" ? prefRes.data : prefRes;
            if (host.state && typeof host.state === "object" && prefBody) {
              host.state.uiPreferences = prefBody;
            }
            if (extracted.saved) {
              st.savedDefaults = Object.assign({}, extracted.defaults);
              st.savedDefaultsActive = true;
              st.starColorway = extracted.defaults.star_colorway;
              st.stageTheme = extracted.defaults.star_colorway === "archival_ivory" ? "light" : extracted.defaults.stage_theme;
              st.tokens = readThemeTokens(undefined, st.stageTheme, st.starColorway);
              st.viewMode = explicitTabOpt || extracted.defaults.view_mode;
              st.dimMode = explicitDimOpt || extracted.defaults.dim_mode;
              st.projectionMode = extracted.defaults.projection_mode;
              st.graphTier = extracted.defaults.graph_tier;
              st.showNebula = Boolean(extracted.defaults.show_nebula);
              st.showHulls = Boolean(extracted.defaults.show_hulls);
              st.motionEnabled = reducedMotion ? false : Boolean(extracted.defaults.motion_enabled);
              st.edgeStyle = extracted.defaults.edge_style;
              st.edgeDensity = EDGE_STYLE_TO_DENSITY[extracted.defaults.edge_style] || "backbone";
              st.edgeBrightness = extracted.defaults.edge_brightness;
              st.hasSavedEdgeStyle = extracted.defaults.edge_style !== ATLAS_DISPLAY_FACTORY_DEFAULTS.edge_style;
              st.labelDensity = extracted.defaults.label_density;
              st.filters.colorBy = extracted.defaults.color_by;
              if (els.fColor) els.fColor.value = extracted.defaults.color_by;
              st.perfTierPref = extracted.defaults.perf_tier;
              st.hasCustomPerfTier = extracted.defaults.perf_tier !== "auto";
              if (extracted.defaults.perf_tier !== "auto") {
                st.perfTier = extracted.defaults.perf_tier;
                SESSION_CACHE.userOverrodeQuality = true;
              }
              syncModeButtons();
              syncControlButtons();
            } else if (prefBody && prefBody.atlas_star_colorway && normalizeStarColorway(prefBody.atlas_star_colorway) !== st.starColorway) {
              st.starColorway = normalizeStarColorway(prefBody.atlas_star_colorway);
              st.stageTheme = st.starColorway === "archival_ivory" ? "light" : st.stageTheme;
              st.tokens = readThemeTokens(undefined, st.stageTheme, st.starColorway);
              syncControlButtons();
            }
          }
        } catch (_) { /* non-fatal */ }
      }
      if (els.fColor && st.filters.colorBy) {
        els.fColor.value = st.filters.colorBy;
      }

      // Launch overview in parallel so it NEVER blocks initial starfield hydration
      const overviewTask = host.apiGet("/atlas/overview")
        .then((ov) => {
          if (st.disposed || !ov) return;
          st.overview = ov;
          SESSION_CACHE.overview = ov;
          if (ov.perf_tier) applyServerPerfTier(ov.perf_tier);
          updateHudStats();
        })
        .catch(() => { /* non-fatal */ });

      if (st.dimMode === "3d" && !prewarm3dTask) {
        prewarm3dTask = prewarmAtlas3DEngine(pageSearch).catch(() => null);
      }

      const dataTask = st.viewMode === "graph"
        ? loadGraph(st.graphTier === "full" ? "full" : "macro", { confirmed: st.graphTier === "full" })
        : loadVectorSpace();
      if (prewarm3dTask) {
        await Promise.all([dataTask, prewarm3dTask]);
      } else {
        await dataTask;
      }
      if (st.disposed) return;
      if (st.dimMode === "3d") {
        await switchDimension("3d");
        if (st.disposed) {
          if (st.renderer3d && typeof st.renderer3d.dispose === "function") {
            try { st.renderer3d.dispose(); } catch (_) { /* ignore */ }
            st.renderer3d = null;
          }
          return;
        }
      }
      const focusAction = String(opts.focusAction || opts.action || "").trim().toLowerCase();
      const defaultSetting = String(opts.atlasDefaultKey || opts.setting || "").trim();
      if (focusAction === "probe" && els.probeInput) {
        try { els.probeInput.focus({ preventScroll: true }); } catch (_) { els.probeInput.focus(); }
      } else if (focusAction === "timeline" && st.viewMode === "vector" && els.timeline && els.timeline.hidden && els.timelineToggle) {
        els.timelineToggle.click();
      } else if (focusAction === "postcard") {
        openPostcardStudio();
      } else if (focusAction === "defaults" || defaultSetting) {
        openDefaultsModal(defaultSetting);
      } else if (focusAction === "index" && els.indexToggle && els.indexPanel && els.indexPanel.hidden) {
        els.indexToggle.click();
      }
      await overviewTask;
      if (st.disposed) return;
    }

    async function applyIntent(intent) {
      if (st.disposed || !intent || typeof intent !== "object") return false;
      const target = intent.target && typeof intent.target === "object" ? intent.target : {};
      const wantSubmode = String(intent.submode || intent.tab || "").trim().toLowerCase();
      const wantDim = String(intent.dim || "").trim().toLowerCase();
      const wantAction = String(intent.action || intent.focusAction || "").trim().toLowerCase();
      const settingKey = String(target.atlasDefaultKey || intent.setting || "").trim();
      const targetGeoPlaceId = String(
        target.geoPlaceId || target.geo_place_id || intent.geoPlaceId || intent.geo_place_id || ""
      ).trim();
      const targetPlaceName = String(
        target.placeName || target.place_name || intent.placeName || intent.place_name || ""
      ).trim();
      const targetMemoryId = String(
        target.memoryId || target.memory_id || intent.memoryId || intent.memory_id || ""
      ).trim();
      const hasGeoTarget = Boolean(targetGeoPlaceId || targetPlaceName);

      const resolvedSubmode =
        wantSubmode === "vector" || wantSubmode === "graph"
          ? wantSubmode
          : wantAction === "timeline" || targetMemoryId || hasGeoTarget
            ? "vector"
            : "";
      const resolvedDim =
        wantDim === "2d" || wantDim === "3d"
          ? wantDim
          : hasGeoTarget
            ? "3d"
            : "";

      if (resolvedSubmode && resolvedSubmode !== st.viewMode) {
        clearProbe();
        if (resolvedSubmode === "graph") clearGeoSpotlight({ silent: true });
        st.viewMode = resolvedSubmode;
        st.selected = null;
        syncModeButtons();
        if (resolvedSubmode === "graph") {
          await loadGraph(st.graphTier === "full" ? "full" : "macro", { confirmed: st.graphTier === "full" });
        } else {
          await loadVectorSpace();
        }
      }

      if ((resolvedDim === "2d" || resolvedDim === "3d") && resolvedDim !== st.dimMode) {
        await switchDimension(resolvedDim);
      }

      if (hasGeoTarget) {
        if (st.viewMode !== "vector") {
          clearProbe();
          st.viewMode = "vector";
          syncModeButtons();
          await loadVectorSpace();
        }
        await focusGeoPlaceSelfHealing({
          geoPlaceId: targetGeoPlaceId,
          placeName: targetPlaceName,
          memoryId: targetMemoryId,
        });
      } else if (targetMemoryId) {
        if (st.viewMode !== "vector") {
          clearProbe();
          st.viewMode = "vector";
          syncModeButtons();
          await loadVectorSpace();
        }
        await focusMemorySelfHealing(targetMemoryId);
      } else if (target.userId) {
        await openEgoSubgraph({ person_id: target.userId, hops: 2, label: target.label || target.userId });
      } else if (target.nodeId) {
        if (st.viewMode !== "graph") {
          clearProbe();
          st.viewMode = "graph";
          syncModeButtons();
          await loadGraph(st.graphTier === "full" ? "full" : "macro", { confirmed: st.graphTier === "full" });
        }
        const matchedNode = (st.graphData && Array.isArray(st.graphData.nodes) ? st.graphData.nodes : []).find(
          (n) => n.id === target.nodeId || n.node_key === target.nodeId
        );
        if (matchedNode) selectGraphNode(matchedNode);
        else await openEgoSubgraph({ node_id: target.nodeId, hops: 1, label: target.label || target.nodeId });
      } else if (target.probeQuery) {
        await runSemanticProbe(target.probeQuery);
      }

      if (wantAction === "probe" && els.probeInput) {
        try { els.probeInput.focus({ preventScroll: true }); } catch (_) { els.probeInput.focus(); }
      } else if (wantAction === "timeline") {
        if (els.timeline && els.timeline.hidden && els.timelineToggle) els.timelineToggle.click();
      } else if (wantAction === "postcard") {
        openPostcardStudio();
      } else if (wantAction === "defaults" || settingKey) {
        openDefaultsModal(settingKey);
      } else if (wantAction === "index") {
        if (els.indexPanel && els.indexPanel.hidden && els.indexToggle) els.indexToggle.click();
      }
      return true;
    }

    function dispose() {
      st.disposed = true;
      st.generation += 1;
      stopSwrPoll();
      if (st.rafId) {
        cancelAnimationFrame(st.rafId);
        st.rafId = 0;
      }
      hoverPreviewGuard.abort();
      vectorSelectGuard.abort();
      miniEgoGuard.abort();
      personWeightGuard.abort();
      probeGuard.abort();
      if (st.paceTimer) {
        clearTimeout(st.paceTimer);
        st.paceTimer = 0;
      }
      window.clearTimeout(indexSearchDebounceTimer);
      indexSearchDebounceTimer = 0;
      window.clearTimeout(defaultsHitTimer);
      defaultsHitTimer = 0;
      st.baseCanvas = null;
      st.baseCtx = null;
      st.spriteCache.clear();
      window.clearTimeout(st.hoverDwellTimer);
      st.hoverDwellTimer = 0;
      window.clearTimeout(st.legendRefitTimer);
      st.legendRefitTimer = 0;
      st.pointerOverDrawer = false;
      if (st.renderer3d && typeof st.renderer3d.dispose === "function") {
        st.renderer3d.dispose();
        st.renderer3d = null;
      }
      const drawer = typeof document !== "undefined" ? document.getElementById("drawer") : null;
      if (drawer) {
        const ownedByAtlas =
          drawer.classList.contains("is-atlas-inspector") ||
          drawer.classList.contains("is-atlas-peek");
        if (ownedByAtlas) {
          if (typeof host.closeDrawer === "function") {
            host.closeDrawer();
          } else {
            drawer.classList.remove("is-open");
          }
        }
        drawer.classList.remove("is-atlas-peek", "is-atlas-inspector", "is-dragging");
        delete drawer.dataset.atlasStage;
        delete drawer.dataset.atlasStarColorway;
        delete drawer.dataset.atlasDetent;
        if (drawer.style && typeof drawer.style.removeProperty === "function") {
          drawer.style.removeProperty("--atlas-sheet-y");
        }
      }
      if (typeof document !== "undefined") {
        const grabber = document.getElementById("atlasSheetGrabber");
        if (grabber && grabber.parentNode) grabber.parentNode.removeChild(grabber);
        const scrim = document.getElementById("atlasSheetScrim");
        if (scrim && scrim.parentNode) scrim.parentNode.removeChild(scrim);
      }
      if (els.root && els.root.classList) {
        els.root.classList.remove("is-drawer-open");
        els.root.classList.remove("is-geo-spot-active");
        if (els.root.style && typeof els.root.style.removeProperty === "function") {
          els.root.style.removeProperty("--atlas-drawer-width");
          els.root.style.removeProperty("--atlas-hud-top-h");
        }
      }
      if (typeof document !== "undefined" && document.body) {
        document.body.classList.remove("is-atlas-active");
        document.body.classList.remove("is-drawer-open");
        document.body.classList.remove("is-atlas-modal-open");
        if (document.body.style && typeof document.body.style.removeProperty === "function") {
          document.body.style.removeProperty("--atlas-drawer-width");
        }
        const topbarHint = document.querySelector(".topbar-hint");
        if (topbarHint && st._prevTopbarHint !== undefined && topbarHint.textContent === "按语义相近度与人物关联排列的记忆图谱") {
          topbarHint.textContent = st._prevTopbarHint;
        }
      }
      while (cleanupFns.length) {
        const fn = cleanupFns.pop();
        try { fn(); } catch (_) { /* ignore */ }
      }
      if (activeAtlasController === controller) {
        activeAtlasController = null;
      }
    }

    on(window, "message", async (event) => {
      if (st.disposed) return;
      if (host && host.__handlesCompanionNavigateMessage && !opts.forceAtlasMessageListener) return;
      if (!event || !event.data || typeof event.data !== "object") return;
      const data = event.data;
      if (data.type !== "companion:navigate-memory") return;
      if (!isTrustedCompanionOrigin(event.origin, opts)) return;
      const memoryId = String(data.memory_id !== undefined ? data.memory_id : data.memoryId || "").trim();
      const geoPlaceId = String(data.geo_place_id !== undefined ? data.geo_place_id : data.geoPlaceId || "").trim();
      const placeName = String(data.place_name !== undefined ? data.place_name : data.placeName || "").trim();
      const dim = String(data.dim || "").trim().toLowerCase();
      if (!memoryId && !geoPlaceId && !placeName) return;
      let ok = true;
      try {
        await applyIntent({
          submode: "vector",
          dim: dim === "2d" || dim === "3d" ? dim : ((geoPlaceId || placeName) ? "3d" : ""),
          target: { memoryId, geoPlaceId, placeName },
        });
      } catch (_) {
        ok = false;
      }
      const ackPayload = {
        type: "companion:navigate-memory-ack",
        ok,
        memory_id: memoryId,
        geo_place_id: geoPlaceId,
      };
      if (placeName) ackPayload.place_name = placeName;
      safePostTrustedMessage(
        event.source,
        ackPayload,
        event.origin,
        opts
      );
    });

    const controller = {
      dispose,
      applyIntent,
      openDefaultsModal,
      focusMemory: (memoryId) => {
        const idx = st.vectorIdToIdx.get(memoryId);
        if (idx !== undefined) {
          focusMemorySelfHealing(memoryId);
        } else if (st.vectorData && st.vectorData.columns) {
          focusMemorySelfHealing(memoryId);
        } else {
          st.pendingFocus.memoryId = memoryId;
          loadVectorSpace();
        }
      },
      focusGeoPlace: (geoPlaceId, extraOpts) => {
        const payload =
          geoPlaceId && typeof geoPlaceId === "object"
            ? geoPlaceId
            : Object.assign({ geoPlaceId: String(geoPlaceId || "").trim() }, extraOpts || {});
        if (st.vectorData && st.vectorData.columns) {
          return focusGeoPlaceSelfHealing(payload);
        }
        st.pendingFocus.geoPlaceId = String(payload.geoPlaceId || payload.geo_place_id || "").trim();
        st.pendingFocus.placeName = String(payload.placeName || payload.place_name || "").trim();
        if (payload.memoryId || payload.memory_id) {
          st.pendingFocus.memoryId = String(payload.memoryId || payload.memory_id || "").trim();
        }
        return loadVectorSpace();
      },
      clearGeoSpotlight: () => clearGeoSpotlight(),
      focusPerson: (personId) => openEgoSubgraph({ person_id: personId, hops: 2, label: personId }),
      runProbe: (queryText) => runSemanticProbe(queryText),
      getState: () => st,
    };

    activeAtlasController = controller;
    boot();

    return controller;
  }

  function normalizeCompanionOrigin(raw) {
    const text = String(raw || "").trim();
    if (!text || text === "null" || text === "*") return "";
    try {
      const parsed = new URL(text);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return "";
      return parsed.origin;
    } catch (_) {
      return "";
    }
  }

  function isLoopbackOrigin(origin) {
    const norm = normalizeCompanionOrigin(origin);
    if (!norm) return false;
    try {
      const parsed = new URL(norm);
      const host = String(parsed.hostname || "").toLowerCase();
      return host === "127.0.0.1" || host === "localhost" || host === "::1" || host === "[::1]";
    } catch (_) {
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

    return isLoopbackOrigin(candidate);
  }

  function normalizeGeoNameKey(raw) {
    const text = String(raw || "").trim();
    if (!text) return "";
    const trimmed = text.replace(/^[\s"'“”‘’「」『』【】\[\]()]+|[\s"'“”‘’「」『』【】\[\]()]+$/g, "");
    if (!trimmed) return "";
    return trimmed.replace(/\s+/g, " ").toLowerCase();
  }

  function resolveGeoPlaceMatches(vectorData, idToIdx, target) {
    const t = target && typeof target === "object" ? target : {};
    const gid = String(t.geoPlaceId || t.geo_place_id || "").trim();
    const placeName = String(t.placeName || t.place_name || "").trim();
    const focusMid = String(t.memoryId || t.memory_id || "").trim();
    const normPlaceName = normalizeGeoNameKey(placeName);
    const out = { stage: "none", memoryIds: [], indices: [], displayLabel: placeName || "" };
    if (!vectorData || !idToIdx || typeof idToIdx.get !== "function") return out;

    const seen = new Set();
    const pushId = (rawId) => {
      const mid = String(rawId || "").trim();
      if (!mid || seen.has(mid)) return;
      const idx = idToIdx.get(mid);
      if (idx === undefined) return;
      seen.add(mid);
      out.memoryIds.push(mid);
      out.indices.push(idx);
    };

    // Stage 1: Exact geo_index lookup by place_id
    const geoIndex = vectorData.geo_index && typeof vectorData.geo_index === "object" ? vectorData.geo_index : null;
    if (gid && geoIndex && Array.isArray(geoIndex[gid]) && geoIndex[gid].length > 0) {
      for (let i = 0; i < geoIndex[gid].length; i += 1) pushId(geoIndex[gid][i]);
      if (out.indices.length > 0) out.stage = "geo_index";
    }

    // Stage 2a: Normalized place_name lookup via geo_name_index
    const geoNameIndex =
      vectorData.geo_name_index && typeof vectorData.geo_name_index === "object" ? vectorData.geo_name_index : null;
    if (!out.indices.length && normPlaceName && geoNameIndex) {
      if (Array.isArray(geoNameIndex[normPlaceName]) && geoNameIndex[normPlaceName].length > 0) {
        for (let i = 0; i < geoNameIndex[normPlaceName].length; i += 1) pushId(geoNameIndex[normPlaceName][i]);
        if (out.indices.length > 0) out.stage = "geo_name_index";
      } else {
        const keys = Object.keys(geoNameIndex);
        for (let k = 0; k < keys.length; k += 1) {
          const key = keys[k];
          const normKey = normalizeGeoNameKey(key);
          if (!normKey) continue;
          if (normKey.includes(normPlaceName) || (normKey.length >= 2 && normPlaceName.includes(normKey))) {
            const list = geoNameIndex[key];
            if (Array.isArray(list)) {
              for (let j = 0; j < list.length; j += 1) pushId(list[j]);
            }
          }
        }
        if (out.indices.length > 0) out.stage = "geo_name_partial";
      }
    }

    // Stage 2b: Local star label scan by human-readable place_name
    const cols = vectorData.columns && typeof vectorData.columns === "object" ? vectorData.columns : null;
    if (!out.indices.length && normPlaceName && cols && Array.isArray(cols.lbl) && Array.isArray(cols.id)) {
      for (let i = 0; i < cols.lbl.length; i += 1) {
        const lbl = String(cols.lbl[i] || "").toLowerCase();
        if (lbl && lbl.includes(normPlaceName)) {
          pushId(cols.id[i]);
        }
      }
      if (out.indices.length > 0) out.stage = "local_label";
    }

    if (focusMid && !seen.has(focusMid) && idToIdx.get(focusMid) !== undefined) {
      out.memoryIds.unshift(focusMid);
      out.indices.unshift(idToIdx.get(focusMid));
      if (out.stage === "none") out.stage = "memory_id";
    }

    if (!out.displayLabel && placeName) out.displayLabel = placeName;
    return out;
  }

  function resolvePluginBridge(win) {
    const target = win || (typeof window !== "undefined" ? window : null);
    if (!target) return null;
    if (target.AstrBotPluginView) return target.AstrBotPluginView;
    if (target.AstrBotPluginPage) return target.AstrBotPluginPage;
    try {
      if (
        target.location &&
        target.location.origin &&
        target.location.origin !== "null" &&
        target.parent &&
        target.parent !== target
      ) {
        return target.parent.AstrBotPluginView || target.parent.AstrBotPluginPage || null;
      }
    } catch (_) {}
    return null;
  }

  const PENDING_MAP_INTENT_KEY = "pending_map_intent";
  const DEFAULT_PENDING_MAP_INTENT_TTL_MS = 120000;

  function _resolveSessionStorageCandidate(win) {
    if (!win || typeof win !== "object") return null;
    try {
      const store = win.sessionStorage;
      if (store && typeof store.getItem === "function" && typeof store.setItem === "function") {
        return store;
      }
    } catch (_) {
      /* opaque sandbox or restricted storage */
    }
    return null;
  }

  function _collectMapIntentStores(win, explicitStorage) {
    const stores = [];
    if (explicitStorage && typeof explicitStorage.getItem === "function" && typeof explicitStorage.setItem === "function") {
      stores.push(["custom", explicitStorage]);
    }
    const persistent = resolveSafeLocalStorage(undefined, win);
    if (persistent && typeof persistent.getItem === "function" && typeof persistent.setItem === "function") {
      stores.push(["persistent", persistent]);
    }
    const sess = _resolveSessionStorageCandidate(win);
    if (sess) stores.push(["session", sess]);
    return stores;
  }

  function stagePendingMapIntent(target, options) {
    const t = target && typeof target === "object" ? target : {};
    const opts = options && typeof options === "object" ? options : {};
    const win = opts.win || (typeof window !== "undefined" ? window : null);
    const placeId = String(t.place_id || t.geoPlaceId || t.geo_place_id || "").trim();
    const placeName = String(t.place_name || t.placeName || t.geo_place_name || "").trim();
    const memoryId = String(t.memory_id || t.memoryId || "").trim();
    const worldId = String(t.world_id || t.worldId || "").trim();
    if (!placeId && !placeName && !memoryId) {
      return { staged: false, channel: "none", key: PENDING_MAP_INTENT_KEY, record: null };
    }

    const nowMs = Number.isFinite(opts.nowMs) ? Number(opts.nowMs) : Date.now();
    const rawTtl = Number(opts.ttlMs);
    const ttlMs = Number.isFinite(rawTtl)
      ? Math.max(5000, Math.min(600000, rawTtl))
      : DEFAULT_PENDING_MAP_INTENT_TTL_MS;

    const record = {
      version: 1,
      source: "memory_companion",
      place_id: placeId,
      place_name: placeName,
      memory_id: memoryId,
      world_id: worldId,
      created_at: nowMs,
      expires_at: nowMs + ttlMs,
    };
    const serialized = JSON.stringify(record);

    for (const [channel, store] of _collectMapIntentStores(win, opts.storage)) {
      try {
        store.setItem(PENDING_MAP_INTENT_KEY, serialized);
        return { staged: true, channel, key: PENDING_MAP_INTENT_KEY, record };
      } catch (_) {
        /* quota or sandbox restriction -> try next storage */
      }
    }
    return { staged: false, channel: "none", key: PENDING_MAP_INTENT_KEY, record };
  }

  function readPendingMapIntent(options) {
    const opts = options && typeof options === "object" ? options : {};
    const win = opts.win || (typeof window !== "undefined" ? window : null);
    const nowMs = Number.isFinite(opts.nowMs) ? Number(opts.nowMs) : Date.now();
    const consume = Boolean(opts.consume);

    for (const [, store] of _collectMapIntentStores(win, opts.storage)) {
      let raw = null;
      try {
        raw = store.getItem(PENDING_MAP_INTENT_KEY);
      } catch (_) {
        continue;
      }
      if (!raw) continue;
      let parsed = null;
      try {
        parsed = JSON.parse(raw);
      } catch (_) {
        if (consume) {
          try { if (typeof store.removeItem === "function") store.removeItem(PENDING_MAP_INTENT_KEY); } catch (_e) {}
        }
        continue;
      }
      if (!parsed || typeof parsed !== "object") continue;
      const exp = Number(parsed.expires_at);
      if (Number.isFinite(exp) && exp > 0 && nowMs > exp) {
        try { if (typeof store.removeItem === "function") store.removeItem(PENDING_MAP_INTENT_KEY); } catch (_e) {}
        continue;
      }
      if (consume) {
        try { if (typeof store.removeItem === "function") store.removeItem(PENDING_MAP_INTENT_KEY); } catch (_e) {}
      }
      return parsed;
    }
    return null;
  }

  function consumePendingMapIntent(options) {
    return readPendingMapIntent(Object.assign({}, options, { consume: true }));
  }

  function navigateToCompanionMap(target, options) {
    const t = target && typeof target === "object" ? target : {};
    const opts = options && typeof options === "object" ? options : {};
    const win = opts.win || (typeof window !== "undefined" ? window : null);
    const onToast = typeof opts.onToast === "function" ? opts.onToast : null;
    const geoPlaceId = String(t.geoPlaceId || t.geo_place_id || t.place_id || "").trim();
    const placeName = String(t.placeName || t.place_name || "").trim();
    const memoryId = String(t.memoryId || t.memory_id || "").trim();
    const worldId = String(t.worldId || t.world_id || "").trim();
    const query = {};
    if (geoPlaceId) query.place_id = geoPlaceId;
    if (placeName) query.place_name = placeName;
    if (memoryId) query.memory_id = memoryId;
    if (worldId) query.world_id = worldId;

    const stageAndShowHint = () => {
      const staged = stagePendingMapIntent(
        { place_id: geoPlaceId, place_name: placeName, memory_id: memoryId, world_id: worldId },
        { win, storage: opts.storage, ttlMs: opts.ttlMs, nowMs: opts.nowMs }
      );
      const locLabel = placeName ? "「" + placeName + "」" : "该地点";
      if (onToast) {
        onToast(
          staged.staged
            ? "已暂存" + locLabel + "定位，请在左侧边栏点击「陪伴地图」查看"
            : "请在左侧边栏点击「陪伴地图」查看" + locLabel,
          "info"
        );
      }
      return staged;
    };

    const bridge = resolvePluginBridge(win);
    if (bridge && typeof bridge.navigatePluginView === "function") {
      try {
        const res = bridge.navigatePluginView("astrbot_plugin_map_companion", "陪伴地图", query);
        if (res && typeof res.then === "function") {
          res.then(
            (val) => {
              if (val === false || (val && (val.ok === false || val.supported === false || val.navigated === false))) {
                stageAndShowHint();
              }
            },
            () => stageAndShowHint()
          );
          return { dispatched: true, mode: "host_bridge", query };
        }
        if (res === false || (res && (res.ok === false || res.supported === false || res.navigated === false))) {
          const pendingIntent = stageAndShowHint();
          return { dispatched: false, mode: "legacy_hint", query, pendingIntent };
        }
        return { dispatched: true, mode: "host_bridge", query };
      } catch (_) {
        const pendingIntent = stageAndShowHint();
        return { dispatched: false, mode: "legacy_hint", query, pendingIntent };
      }
    }

    const pendingIntent = stageAndShowHint();
    return { dispatched: false, mode: "legacy_hint", query, pendingIntent };
  }

  function parseGeoDeepLink(searchStr, hashStr) {
    const out = { memoryId: "", geoPlaceId: "" };
    let placeName = "";
    let worldId = "";
    let dim = "";
    const readParams = (raw) => {
      if (!raw || typeof URLSearchParams !== "function") return null;
      try {
        return new URLSearchParams(raw);
      } catch (_) {
        return null;
      }
    };
    const fillFrom = (params) => {
      if (!params) return;
      if (!out.memoryId) out.memoryId = String(params.get("memory_id") || params.get("focus_memory") || "").trim();
      if (!out.geoPlaceId) out.geoPlaceId = String(params.get("geo_place_id") || params.get("geoPlaceId") || "").trim();
      if (!placeName) placeName = String(params.get("place_name") || params.get("placeName") || "").trim();
      if (!worldId) worldId = String(params.get("world_id") || params.get("worldId") || "").trim();
      if (!dim) {
        const d = String(params.get("dim") || "").trim().toLowerCase();
        if (d === "2d" || d === "3d") dim = d;
      }
    };
    fillFrom(readParams(String(searchStr || "")));
    const rawHash = String(hashStr || "").replace(/^#\/?/, "");
    const qIdx = rawHash.indexOf("?");
    if (qIdx >= 0) {
      fillFrom(readParams(rawHash.slice(qIdx + 1)));
    }
    if (placeName) out.placeName = placeName;
    if (worldId) out.worldId = worldId;
    if (dim) out.dim = dim;
    return out;
  }

  function safePostTrustedMessage(targetWin, payload, targetOrigin, options) {
    if (!targetWin || typeof targetWin.postMessage !== "function") return false;
    const verifiedOrigin = normalizeCompanionOrigin(targetOrigin);
    if (!verifiedOrigin || !isTrustedCompanionOrigin(verifiedOrigin, options)) return false;
    try {
      targetWin.postMessage(payload, verifiedOrigin);
      return true;
    } catch (_) {
      return false;
    }
  }

  function unmountActiveController() {
    if (activeAtlasController && typeof activeAtlasController.dispose === "function") {
      try { activeAtlasController.dispose(); } catch (_) { /* ignore */ }
      activeAtlasController = null;
    }
  }

  const MemoryAtlasView = {
    render: renderAtlasMarkup,
    mount: createController,
    unmount: unmountActiveController,
    ATLAS_DEFAULT_CONTROL_IDS,
    SpatialGrid,
    computeVisibleMask,
    buildExportSubgraph,
    buildExportGexf,
    buildExportGraphML,
    computeConvexHull2D,
    computeConcaveHull2D,
    trimRadialOutliers2D,
    expandHullPolygon,
    buildSmoothHullPath,
    buildOrganicContour2D,
    drawTerritoryHulls2D,
    computeClusterCovariance2D,
    stripRedundantFactPrefix,
    cleanDisplayLabel,
    buildCleanMicroscopeQuery,
    extractAtlasMemoryMicroContext,
    NODE_TYPE_META,
    resolveGraphNodeColor,
    formatAtlasNumber,
    formatAtlasClusterLabel,
    deduplicateAmbientLabels,
    computeSafeFitCamera,
    computeClusterShoulderAnchor,
    computeBundledArcControl,
    evalQuadBezier,
    computeEdgeVisualStyle,
    buildVectorEdgeTopology,
    classifyGraphEdgeStyle,
    selectGraphAmbientEdges,
    relaxClusterLabelPositions,
    ATLAS_EDGE_STYLE_KEY,
    ATLAS_EDGE_BRIGHTNESS_KEY,
    ATLAS_STAR_COLORWAY_KEY,
    ATLAS_ASSET_VERSION,
    ATLAS_3D_MODULE_FILES,
    injectAtlas3DModulePreloads,
    prewarmAtlas3DEngine,
    STAR_COLORWAY_ORDER,
    STAR_COLORWAY_META,
    atlasIcon,
    ATLAS_MEMORY_STORAGE,
    EDGE_STYLE_ORDER,
    EDGE_STYLE_META,
    normalizeEdgeStyle,
    normalizeStarColorway,
    clampEdgeBrightness,
    safeGetStorage,
    safeSetStorage,
    safeRemoveStorage,
    ATLAS_DISPLAY_FACTORY_DEFAULTS,
    ATLAS_DEFAULTS_SCHEMA_VERSION,
    LABEL_DENSITY_MULTIPLIERS,
    sanitizeEvidencePreviewText,
    normalizeAtlasDefaults,
    loadAtlasDefaultsFallback,
    saveAtlasDefaultsFallback,
    clearAtlasDefaultsFallback,
    loadAtlasEdgePrefs,
    saveAtlasEdgePrefs,
    loadAtlasStarColorway,
    saveAtlasStarColorway,
    renderProbeRouteChipsHtml,
    fitSingleRowLegendItems,
    openDenseClusterCoords,
    drawNebulaWash2D,
    truncateAtlasLabel,
    computeMiniConstellationLayout,
    translateMemoryType,
    readThemeTokens,
    AtlasIdbCache,
    SESSION_CACHE,
    clearAllAtlasClientCaches,
    createLatestRequestGuard,
    isAtlasImeComposing,
    createImeState,
    markImeCompositionStart,
    markImeCompositionEnd,
    stepAdaptivePerfTier,
    aggregateTimelineDensityBuckets,
    computeTimelineRangeTopicStats,
    normalizeCompanionOrigin,
    isLoopbackOrigin,
    isTrustedCompanionOrigin,
    normalizeGeoNameKey,
    resolveGeoPlaceMatches,
    resolvePluginBridge,
    PENDING_MAP_INTENT_KEY,
    stagePendingMapIntent,
    readPendingMapIntent,
    consumePendingMapIntent,
    navigateToCompanionMap,
    parseGeoDeepLink,
    safePostTrustedMessage,
  };

  root.MemoryAtlasView = MemoryAtlasView;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = MemoryAtlasView;
  }
})(typeof window !== "undefined" ? window : globalThis);

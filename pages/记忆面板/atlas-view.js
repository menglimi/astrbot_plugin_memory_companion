/* ============================================================
   记忆星图 · Memory Atlas — 2D Canvas Engine & Interactive Controller
   100% Clean-Room Original MIT Implementation (Zero External Dependencies)
   ============================================================ */
(function (root) {
  "use strict";

  const NODE_TYPE_META = {
    bot: { label: "助手星核", token: "bot", priority: 100 },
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

  const PERF_TIER_ORDER = ["high", "balanced", "eco"];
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

  function stripRedundantFactPrefix(text) {
    let s = String(text || "").trim();
    // Strip leading Chinese / ISO date-time stamps like 2026年8月2日凌晨1点多， or [2026-06-15]
    s = s.replace(
      /^(?:[\[\(【]?\s*(?:在\s*)?(?:\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}[日号]?|\d{1,2}[-/.月]\d{1,2}[日号]?)(?:\s*(?:凌晨|清晨|早上|上午|中午|下午|傍晚|晚上|深夜|半夜|夜间|晚间))?(?:\s*\d{1,2}(?::\d{2}(?::\d{2})?|[点时](?:\d{1,2}分?|半|多|左右)?))?\s*[\]\)】]?[\s,，:：、\-—·]+)+/u,
      ""
    );
    s = s.replace(/^(?:事实|摘要|记录|对话摘要)\s*[:：]\s*/u, "");
    return s.trim() || String(text || "").trim();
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

  function drawNebulaWash2D(ctx, cx, cy, radPx, cRgb, alphaScale, seedId, isLight, isEco) {
    if (!ctx || alphaScale <= 0.004 || radPx <= 4) return;
    const TWO_PI = Math.PI * 2;
    const ecoBoost = isEco ? 1.15 : 1.0;
    const outer = ctx.createRadialGradient(cx, cy, 2, cx, cy, radPx);
    outer.addColorStop(0, rgba(cRgb, (isLight ? 0.19 : 0.25) * alphaScale * ecoBoost));
    outer.addColorStop(0.38, rgba(cRgb, (isLight ? 0.105 : 0.145) * alphaScale * ecoBoost));
    outer.addColorStop(0.72, rgba(cRgb, (isLight ? 0.032 : 0.045) * alphaScale * ecoBoost));
    outer.addColorStop(1, rgba(cRgb, 0));
    ctx.fillStyle = outer;
    ctx.beginPath();
    ctx.arc(cx, cy, radPx, 0, TWO_PI);
    ctx.fill();

    if (isEco) return;
    const ang = (Math.abs(seedId || 0) * 2.399963) % TWO_PI;
    const ix = cx + Math.cos(ang) * radPx * 0.14;
    const iy = cy + Math.sin(ang) * radPx * 0.12;
    const iRad = radPx * 0.62;
    const coreRgb = isLight ? cRgb : mixRgb(cRgb, [255, 250, 238], 0.16);
    const inner = ctx.createRadialGradient(ix, iy, 1, ix, iy, iRad);
    inner.addColorStop(0, rgba(coreRgb, (isLight ? 0.115 : 0.155) * alphaScale));
    inner.addColorStop(0.52, rgba(coreRgb, (isLight ? 0.04 : 0.056) * alphaScale));
    inner.addColorStop(1, rgba(coreRgb, 0));
    ctx.fillStyle = inner;
    ctx.beginPath();
    ctx.arc(ix, iy, iRad, 0, TWO_PI);
    ctx.fill();
  }

  function readThemeTokens(doc, stageOverride) {
    const d = doc || (typeof document !== "undefined" ? document : null);
    const el = d && d.documentElement ? d.documentElement : null;
    const hostIsLight = Boolean(el && el.dataset && el.dataset.theme === "light");
    const isLight = stageOverride === "light" ? true : stageOverride === "dark" ? false : hostIsLight;
    const isCinema = Boolean(el && el.dataset && el.dataset.uiMode === "cinema");
    const palette = (el && el.dataset && el.dataset.palette) || "yuebai";
    const style = el && typeof getComputedStyle === "function" ? getComputedStyle(el) : null;
    const prop = (name, fb) => {
      const val = style ? String(style.getPropertyValue(name) || "").trim() : "";
      return val || fb;
    };

    const rawAccent = parseCssColorToRgb(prop("--accent", ""), isLight ? [54, 110, 148] : [180, 214, 240]);
    const rawAccent2 = parseCssColorToRgb(prop("--accent-2", ""), isLight ? [28, 74, 102] : [208, 232, 250]);

    // Stage-isolated palette: Dark Stage is ALWAYS deep celestial obsidian tinted by --accent;
    // Light Stage is ALWAYS clean luminous pearl-porcelain glazed gently by --accent (zero murky gray-yellow!).
    const bgRgb = isLight
      ? mixRgb([250, 252, 255], rawAccent, 0.02)
      : mixRgb([5, 8, 16], rawAccent, 0.06);
    const space1Rgb = isLight
      ? mixRgb([247, 250, 253], rawAccent, 0.03)
      : mixRgb([7, 10, 20], rawAccent, 0.08);
    const space2Rgb = isLight
      ? mixRgb([238, 243, 248], rawAccent, 0.04)
      : mixRgb([13, 18, 34], rawAccent, 0.12);
    const surfaceRgb = isLight
      ? mixRgb([252, 253, 255], rawAccent, 0.015)
      : mixRgb([15, 21, 36], rawAccent, 0.08);
    const textRgb = isLight
      ? [22, 33, 50]
      : [240, 245, 252];
    const text2Rgb = isLight
      ? [68, 84, 108]
      : [180, 194, 214];
    const text3Rgb = isLight
      ? [116, 132, 156]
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
    const cGold = parseCssColorToRgb(prop("--c-gold", ""), [254, 222, 134]);
    const cExternal = parseCssColorToRgb(prop("--c-external", ""), [144, 218, 255]);
    const cOk = parseCssColorToRgb(prop("--ok", ""), [86, 224, 174]);
    const cWarn = parseCssColorToRgb(prop("--warn", ""), [252, 204, 104]);
    const cDanger = parseCssColorToRgb(prop("--danger", ""), [248, 132, 132]);

    // Light stage: luminous mineral-ink watercolor pigments (clean saturation, never muddy gray-brown!)
    // Dark stage: refined astronomical starlight lifted gently toward champagne/pearl clarity
    const adapt = (rgb) => {
      if (isLight) {
        return mixRgb(rgb, [32, 46, 72], 0.18);
      }
      const luma = rgb[0] * 0.299 + rgb[1] * 0.587 + rgb[2] * 0.114;
      const lifted = luma < 140 ? mixRgb(rgb, [245, 248, 255], 0.34) : mixRgb(rgb, [255, 250, 236], 0.12);
      return mixRgb(lifted, accentRgb, 0.08);
    };

    // Curated Hubble / Observatory astronomical cluster palette
    // Dark Obsidian (UNCHANGED) & Light Porcelain Mineral-Ink Watercolor Cartography
    const astroDark = [
      [246, 212, 126], // Celestial Gold
      [118, 178, 250], // Sapphire Starlight
      [82, 216, 198],  // Aurora Teal
      [238, 152, 196], // Nebula Soft Rose
      [176, 152, 248], // Amethyst Violet
      [248, 176, 110], // Warm Amber
      [164, 206, 240], // Pale Silver-Blue
      [112, 220, 168], // Jade Mist
      [244, 148, 148], // Coral Blush
      mixRgb(accentRgb, [238, 244, 255], 0.25),
    ];
    const astroLight = [
      [42, 92, 178],   // 石青 Celestial Lapis / Mineral Cobalt (Cluster #0 flagship!)
      [46, 138, 126],  // 松烟青 Pine-Mist Jade
      [126, 102, 188], // 丁香紫 Soft Wisteria
      [216, 146, 36],  // 清透琥珀 Clear Honey-Amber (luminous, never muddy brown!)
      [206, 92, 86],   // 淡朱砂 Muted Cinnabar-Coral
      [56, 144, 198],  // 天青 Cerulean Mist
      [196, 106, 142], // 海棠粉 Rose Quartz
      [40, 126, 148],  // 青黛 Teal Verdigris
      [88, 112, 186],  // 花青 Periwinkle Slate
      [222, 158, 62],  // 杏金 Warm Apricot-Gold
    ];
    const clusterPalette = (isLight ? astroLight : astroDark).map((rgb) =>
      mixRgb(rgb, accentRgb, isLight ? 0.05 : 0.10)
    );

    // Unified single-source NODE_TYPE_PALETTE shared by 2D Canvas, 3D WebGL2, and Legend Pills
    const nodeColors = isLight
      ? {
          bot: [42, 92, 178],       // Celestial Lapis Sapphire emblem anchor
          person: [208, 138, 34],   // Luminous mineral-amber editorial hero stars
          topic: [138, 124, 194],   // Airy soft-wisteria / slate-lavender satellite beads
          group: [42, 138, 126],    // Pine-mist jade
          window: [56, 144, 198],   // Cerulean mist session beacon
          fact: [62, 148, 118],     // Celadon jade glint
          memory: [96, 132, 176],   // Whisper-soft celadon-blue ink mist
          cue: text3Rgb,
        }
      : {
          bot: [255, 244, 204],     // Pure ivory-gold central anchor
          person: [252, 204, 114],  // Warm luminous gold/amber hero stars
          topic: [236, 148, 206],   // Radiant soft-rose / violet hubs
          group: [78, 214, 186],    // Aurora teal
          window: [98, 206, 236],   // Teal beacon
          fact: [108, 224, 164],    // Emerald glint
          memory: [132, 156, 222],  // Muted luminous indigo/slate-blue stardust
          cue: text3Rgb,
        };

    return {
      isLight,
      hostIsLight,
      stageTheme: isLight ? "light" : "dark",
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
      '<section class="atlas-root" id="atlasRoot" data-atlas-stage="dark" aria-label="记忆星图工作台">' +
        '<div class="atlas-stage" id="atlasStage">' +
          '<canvas class="atlas-canvas" id="atlasCanvas2d" role="img" aria-label="记忆星图画布，按 I 键打开可搜索索引目录"></canvas>' +
          '<canvas class="atlas-canvas-3d" id="atlasCanvas3d" hidden role="img" aria-label="记忆星图三维空间画布"></canvas>' +
          '<div class="atlas-overlay-labels" id="atlasOverlayLabels" aria-hidden="true"></div>' +
          '<div class="atlas-sr-only" id="atlasLiveRegion" aria-live="polite"></div>' +
        "</div>" +

        /* Single-Row Floating Frosted-Glass Top Bar (Collapses to ~42px Native Mobile Bar on <=768px) */
        '<div class="atlas-hud-top" id="atlasHudTop">' +
          '<div class="atlas-hud-group">' +
            '<div class="atlas-seg" role="tablist" aria-label="星图视角">' +
              '<button class="atlas-seg-btn is-active" type="button" role="tab" aria-selected="true" data-atlas-mode="vector" data-atlas-tip="把聊过的所有记忆按含义聚成星空，内容越像的星点离得越近 (快捷键 V)"><span class="atlas-lbl-full">星海 · 相似内容</span><span class="atlas-lbl-short">星海</span></button>' +
              '<button class="atlas-seg-btn" type="button" role="tab" aria-selected="false" data-atlas-mode="graph" data-atlas-tip="展示她记得的人、群聊与常聊话题之间的关联脉络 (快捷键 G)"><span class="atlas-lbl-full">图谱 · 人物关系</span><span class="atlas-lbl-short">图谱</span></button>' +
            "</div>" +
            '<div class="atlas-seg" role="group" aria-label="维度切换">' +
              '<button class="atlas-seg-btn is-active" type="button" data-atlas-dim="2d" data-atlas-tip="清爽平面星图，适合快速浏览、筛选与点选 (快捷键 2)"><span class="atlas-lbl-full">平面 2D</span><span class="atlas-lbl-short">2D</span></button>' +
              '<button class="atlas-seg-btn" type="button" data-atlas-dim="3d" data-atlas-tip="可自由旋转缩放的立体深空星图，沉浸探索星团层次 (快捷键 3)"><span class="atlas-lbl-full">立体 3D</span><span class="atlas-lbl-short">3D</span></button>' +
            "</div>" +
          "</div>" +

          '<div class="atlas-search-wrap">' +
            '<input id="atlasProbeInput" type="search" placeholder="输入一句话或关键词探索记忆星空… (/)" autocomplete="off" />' +
            '<button class="atlas-search-clear" id="atlasProbeClear" type="button" hidden aria-label="清空探索">×</button>' +
            '<button class="atlas-search-btn" id="atlasProbeBtn" type="button" data-atlas-tip="发射语义探针，在星海中高亮最相关的记忆并连出星光射线">探针</button>' +
          "</div>" +

          '<div class="atlas-hud-group">' +
            '<button class="atlas-mobile-icon-btn" type="button" id="atlasMobileSearchToggle" aria-expanded="false" aria-label="打开搜索探针">🔍</button>' +
            '<button class="atlas-pill-btn atlas-desktop-only" type="button" id="atlasFilterToggle" aria-expanded="false" data-atlas-tip="按私聊或群聊、人物、重要度、情绪等条件实时筛选星点">筛选</button>' +
            '<button class="atlas-pill-btn" type="button" id="atlasViewMenuToggle" aria-expanded="false" data-atlas-tip="切换星点排布、关系范围、连线密度、全量目录与画质设置"><span class="atlas-lbl-full">视图 ▾</span><span class="atlas-lbl-short" aria-label="更多设置">⚙</span></button>' +
            '<button class="atlas-pill-btn atlas-desktop-only" type="button" id="atlasTimelineToggle" aria-expanded="false" data-atlas-tip="按月份回放她的记忆如何一点点生长与点亮">时光轴</button>' +
            '<button class="atlas-pill-btn atlas-desktop-only" type="button" id="atlasExportPngBtn" data-atlas-tip="把当前星空装裱成高清纪念明信片或桌面/手机壁纸保存">明信片</button>' +
          "</div>" +
        "</div>" +

        /* 「视图 ▾」Frosted-Glass Settings Popover (iOS Bottom Sheet on <=768px) */
        '<div class="atlas-view-popover" id="atlasViewPopover" hidden role="region" aria-label="视图与工具设置">' +
          '<div class="atlas-pop-section atlas-mobile-sheet-quick">' +
            '<div class="atlas-pop-title">常用功能</div>' +
            '<button class="atlas-pill-btn" type="button" id="atlasMobFilterBtn">多维筛选</button>' +
            '<button class="atlas-pill-btn" type="button" id="atlasMobTimelineBtn">时光轴回放</button>' +
            '<button class="atlas-pill-btn" type="button" id="atlasMobPostcardBtn">制作明信片</button>' +
            '<button class="atlas-pill-btn is-active" type="button" id="atlasMobMotionBtn">暂停微动</button>' +
          "</div>" +
          '<div class="atlas-pop-section" id="atlasSubModeWrap">' +
            '<div class="atlas-pop-title">星点排布</div>' +
            '<button class="atlas-pop-option is-active" type="button" data-atlas-proj="manifold">' +
              '<span class="atlas-pop-option-head"><span>自然星系（推荐）</span></span>' +
              '<span class="atlas-pop-option-sub">把聊得相近的记忆自然聚成清晰的星团，层次分明最易读</span>' +
            "</button>" +
            '<button class="atlas-pop-option" type="button" data-atlas-proj="pca">' +
              '<span class="atlas-pop-option-head"><span>严格语义坐标</span></span>' +
              '<span class="atlas-pop-option-sub">严格按高维语义距离正交投影，不额外拉散，适合精准对比</span>' +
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
            '<div class="atlas-pop-grid">' +
              '<button class="atlas-pill-btn" type="button" id="atlasEdgesBtn">核心连线</button>' +
              '<button class="atlas-pill-btn is-active" type="button" id="atlasNebulaBtn" aria-pressed="true"><span class="atlas-toggle-dot" aria-hidden="true"></span><span>星云光晕</span></button>' +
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
              '<button class="atlas-pill-btn" type="button" id="atlasExportJsonBtn">导出数据 JSON</button>' +
              '<button class="atlas-pill-btn" type="button" id="atlasHelpBtn">快捷键 (?)</button>' +
            "</div>" +
          "</div>" +
        "</div>" +

        /* Custom Frosted-Glass Hover Tooltip for Top-Bar & Dock Controls */
        '<div class="atlas-btn-tip" id="atlasBtnTip" hidden role="tooltip"></div>' +

        /* Centered Non-Overlapping Status Banner (single-row compact bar on mobile) */
        '<div class="atlas-banner atlas-graph-banner" id="atlasBanner" hidden>' +
          '<span class="atlas-banner-dot"></span>' +
          '<span class="atlas-banner-text" id="atlasBannerText"></span>' +
          '<button class="atlas-banner-action" id="atlasBannerAction" type="button" hidden></button>' +
          '<button class="atlas-search-clear" id="atlasBannerClose" type="button" aria-label="收起提示">×</button>' +
        "</div>" +

        /* Collapsible Multi-Facet Filter Drawer */
        '<div class="atlas-filters" id="atlasFilters" hidden aria-label="多维实时筛选">' +
          '<div class="atlas-filter-field"><label for="atlasFColor">星点配色</label>' +
            '<select id="atlasFColor"><option value="cluster">按主题星团（推荐）</option><option value="scope">按私聊 / 群聊</option><option value="type">按记忆类型</option><option value="time">按时间远近</option><option value="emotion">按情绪印记</option></select></div>' +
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
              '<button class="atlas-pill-btn" type="button" id="atlasRebuildBtn">重新校准星图</button>' +
              '<button class="atlas-pill-btn" type="button" id="atlasResetFiltersBtn">重置筛选</button>' +
            "</div>" +
          "</div>" +
        "</div>" +

        /* Virtualized Searchable Node & Memory Index (I key) */
        '<aside class="atlas-index-panel" id="atlasIndexPanel" hidden aria-label="全量星图索引目录">' +
          '<div class="atlas-index-head">' +
            '<div class="atlas-index-title-row">' +
              '<h3 id="atlasIndexTitle">星图目录</h3>' +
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

        /* Probe Results Floating Card (Raycast / Museum Grade) */
        '<aside class="atlas-probe-panel" id="atlasProbePanel" hidden aria-label="语义探针命中">' +
          '<div class="atlas-probe-head">' +
            '<div class="atlas-probe-head-top">' +
              '<div class="atlas-probe-query-row">' +
                '<span class="atlas-probe-spark" aria-hidden="true">✦</span>' +
                '<span class="atlas-probe-query" id="atlasProbeTitle">语义探针</span>' +
              "</div>" +
              '<button class="atlas-search-clear" type="button" id="atlasProbePanelClose" aria-label="关闭探针结果">×</button>' +
            "</div>" +
            '<div class="atlas-probe-meta-row" id="atlasProbeMetaRow"></div>' +
          "</div>" +
          '<div class="atlas-probe-toolbar" id="atlasProbeToolbar">' +
            '<button class="atlas-probe-tool-btn is-primary" type="button" id="atlasProbeFocusAllBtn">聚焦全部</button>' +
            '<button class="atlas-probe-tool-btn" type="button" id="atlasProbeToMicroBtn">显微镜深入 ›</button>' +
            '<button class="atlas-probe-tool-btn is-clear" type="button" id="atlasProbeClearBtn">清除</button>' +
          "</div>" +
          '<div class="atlas-probe-list" id="atlasProbeList" role="listbox" aria-label="探针命中列表"></div>' +
        "</aside>" +

        /* Bottom HUD: Museum-Grade Timeline Dock + Whisper Telemetry/Legend + 4-Button Dock */
        '<div class="atlas-hud-bottom" id="atlasHudBottom">' +
          '<div class="atlas-timeline" id="atlasTimeline" hidden aria-label="时光轴记忆生长回放">' +
            '<div class="atlas-timeline-head">' +
              '<div class="atlas-timeline-left">' +
                '<button class="atlas-tl-play-btn" type="button" id="atlasTlPlay" aria-label="播放或暂停时光轴" data-atlas-tip="按月份播放她的记忆如何一点点生长 (Space)">▶</button>' +
                '<div class="atlas-tl-readout">' +
                  '<div class="atlas-tl-date-big" id="atlasTlRangeLabel">全部时间</div>' +
                  '<div class="atlas-tl-lit-sub" id="atlasTlLitCount">已点亮全部记忆星</div>' +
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
              '<div class="atlas-timeline-bars" id="atlasTlBars" role="slider" aria-label="拖动或点击柱状图跳转月份"></div>' +
              '<div class="atlas-timeline-foot"><span id="atlasTlMinLabel">—</span><span id="atlasTlHoverHint">点击或拖动柱状图可随时跳转月份</span><span id="atlasTlMaxLabel">—</span></div>' +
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
                '<button class="atlas-stat-capsule" type="button" id="atlasStatCapsule" aria-expanded="false" aria-haspopup="dialog" aria-controls="atlasStatPopover" data-atlas-tip="点击查看完整星图统计与性能档位"><span class="atlas-stat-dot" id="atlasStatDot"></span><span class="atlas-stat-text" id="atlasStatText">加载中…</span></button>' +
                '<span class="atlas-sync-chip" id="atlasSyncChip" hidden aria-live="polite"><span class="atlas-sync-dot" aria-hidden="true"></span><span>后台更新中…</span></span>' +
                '<span class="atlas-dock-sep atlas-telemetry-sep" id="atlasTelemetrySep" aria-hidden="true"></span>' +
                '<div class="atlas-legend" id="atlasLegend" aria-label="交互式图例（点击只看该分类，Shift+点击隐藏）"></div>' +
                '<button class="atlas-legend-more" type="button" id="atlasLegendMoreBtn" hidden aria-expanded="false" aria-haspopup="dialog" aria-controls="atlasLegendPopover" data-atlas-tip="展开全部星团与分类筛选"></button>' +
              "</div>" +
              '<div class="atlas-bottom-popover atlas-stat-popover" id="atlasStatPopover" hidden role="dialog" aria-label="星图完整统计与性能档位"></div>' +
              '<div class="atlas-bottom-popover atlas-legend-popover" id="atlasLegendPopover" hidden role="dialog" aria-label="全部星团与分类筛选"></div>' +
            "</div>" +
            '<div class="atlas-glass-bar atlas-dock-bar" id="atlasDockBar" aria-label="星图画布控制">' +
              '<button class="atlas-pill-btn atlas-desktop-only" type="button" id="atlasMotionBtn" aria-pressed="false" data-atlas-tip="暂停或恢复星海缓缓漂浮微动 (Space)">⏸ 暂停</button>' +
              '<span class="atlas-dock-sep atlas-desktop-only" aria-hidden="true"></span>' +
              '<button class="atlas-pill-btn" type="button" id="atlasResetCamBtn" data-atlas-tip="一键回到全景默认视角 (R)">↺ 复位</button>' +
              '<span class="atlas-dock-sep" aria-hidden="true"></span>' +
              '<button class="atlas-pill-btn" type="button" id="atlasStageThemeBtn" aria-pressed="false" aria-label="当前深空星幕，点击切换为宣纸浅幕" data-atlas-tip="当前：深空星幕 · 点击切换为宣纸浅幕"><span class="atlas-lbl-full">☀ 浅幕</span><span class="atlas-lbl-short">☀ 浅幕</span></button>' +
              '<span class="atlas-dock-sep" aria-hidden="true"></span>' +
              '<button class="atlas-pill-btn" type="button" id="atlasImmersiveBtn" aria-pressed="false" data-atlas-tip="隐藏周边工具栏，纯享全屏星空 (H)">⛶ 沉浸</button>' +
            "</div>" +
          "</div>" +
        "</div>" +

        '<button class="atlas-pill-btn atlas-immersive-exit" type="button" id="atlasImmersiveExit" hidden>退出沉浸 (H)</button>' +

        /* Hover Preview Floating Tooltip (180ms dwell) */
        '<div class="atlas-tooltip" id="atlasTooltip" hidden role="tooltip">' +
          '<div class="atlas-tooltip-head"><span id="atlasTipKind"></span><span id="atlasTipTime" class="mono"></span></div>' +
          '<div class="atlas-tooltip-title" id="atlasTipTitle"></div>' +
          '<div class="atlas-tooltip-meta" id="atlasTipMeta"></div>' +
        "</div>" +

        /* Collector-Grade Postcard Studio Modal */
        '<div class="atlas-postcard-overlay" id="atlasPostcardModal" hidden role="dialog" aria-modal="true" aria-label="纪念明信片生成器">' +
          '<div class="atlas-postcard-card">' +
            '<div class="atlas-index-title-row"><h3>纪念明信片与壁纸工坊</h3><button class="atlas-search-clear" type="button" id="atlasPcClose" aria-label="关闭明信片工坊">×</button></div>' +
            '<div class="atlas-postcard-body">' +
              '<div class="atlas-postcard-preview-box">' +
                '<canvas class="atlas-postcard-preview" id="atlasPcPreview" width="640" height="480"></canvas>' +
              "</div>" +
              '<div class="atlas-postcard-controls">' +
                '<div class="atlas-pc-field"><span>画面比例</span>' +
                  '<div class="atlas-pc-ratios">' +
                    '<button class="atlas-pc-ratio-btn" type="button" data-pc-ratio="16:9">16:9 桌面</button>' +
                    '<button class="atlas-pc-ratio-btn is-active" type="button" data-pc-ratio="4:3">4:3 明信片</button>' +
                    '<button class="atlas-pc-ratio-btn" type="button" data-pc-ratio="9:16">9:16 手机</button>' +
                  "</div>" +
                "</div>" +
                '<label class="atlas-pc-field"><span>主标题</span><input id="atlasPcTitle" type="text" maxlength="40" value="' + esc(defaultPcTitle) + '" /></label>' +
                '<label class="atlas-pc-field"><span>副标题 / 寄语（可选）</span><input id="atlasPcQuote" type="text" maxlength="54" placeholder="例如：那些并肩聊过的夜晚，都化作了星光" /></label>' +
                '<div class="atlas-pc-toggles">' +
                  '<label class="atlas-check"><input type="checkbox" id="atlasPcFrame" checked /> 典藏细线画框</label>' +
                  '<label class="atlas-check"><input type="checkbox" id="atlasPcStats" checked /> 记忆数据丝带</label>' +
                  '<label class="atlas-check"><input type="checkbox" id="atlasPcSeal" checked /> 传统色朱文印章</label>' +
                "</div>" +
                '<div class="atlas-pc-actions">' +
                  '<button class="atlas-pc-primary" type="button" id="atlasPcDownloadPng">保存 2× 高清纪念图 (PNG)</button>' +
                  '<button class="atlas-pill-btn" type="button" id="atlasPcDownloadJson">导出结构化数据 (JSON)</button>' +
                "</div>" +
              "</div>" +
            "</div>" +
          "</div>" +
        "</div>" +

        /* Loading / Empty State Overlay */
        '<div class="atlas-overlay-state" id="atlasOverlayState" hidden>' +
          '<div class="atlas-state-card" id="atlasStateCard"></div>' +
        "</div>" +

        /* Shortcuts Modal (? key) */
        '<div class="atlas-shortcuts-overlay" id="atlasShortcuts" hidden role="dialog" aria-modal="true" aria-label="记忆星图快捷键">' +
          '<div class="atlas-shortcuts-card">' +
            '<div class="atlas-index-title-row"><h3>记忆星图快捷键</h3><button class="atlas-search-clear" type="button" id="atlasShortcutsClose" aria-label="关闭">×</button></div>' +
            '<div class="atlas-shortcuts-grid">' +
              '<div class="atlas-shortcut-row"><span>聚焦语义探针搜索框</span><span><kbd>/</kbd> <kbd>Ctrl+K</kbd></span></div>' +
              '<div class="atlas-shortcut-row"><span>星海 / 图谱切换</span><span><kbd>V</kbd> / <kbd>G</kbd></span></div>' +
              '<div class="atlas-shortcut-row"><span>平面 2D / 立体 3D</span><span><kbd>2</kbd> / <kbd>3</kbd></span></div>' +
              '<div class="atlas-shortcut-row"><span>回到全景默认视角</span><kbd>R</kbd></div>' +
              '<div class="atlas-shortcut-row"><span>暂停微动 / 播放时光轴</span><kbd>Space</kbd></div>' +
              '<div class="atlas-shortcut-row"><span>切换连线密度</span><kbd>L</kbd></div>' +
              '<div class="atlas-shortcut-row"><span>飞向当前选中星点</span><kbd>F</kbd></div>' +
              '<div class="atlas-shortcut-row"><span>打开全量搜索目录</span><kbd>I</kbd></div>' +
              '<div class="atlas-shortcut-row"><span>纯享沉浸模式</span><kbd>H</kbd></div>' +
              '<div class="atlas-shortcut-row"><span>视角历史前后退</span><span><kbd>Alt+←</kbd> <kbd>Alt+→</kbd></span></div>' +
              '<div class="atlas-shortcut-row"><span>时光轴单月步进</span><span><kbd>[</kbd> / <kbd>]</kbd></span></div>' +
              '<div class="atlas-shortcut-row"><span>逐层关闭 / 清空选中</span><kbd>Esc</kbd></div>' +
            "</div>" +
          "</div>" +
        "</div>" +
      "</section>"
    );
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
          } catch (_) { /* ignore */ }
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
          } catch (_) { /* ignore */ }
          activeController = null;
        }
      },
      currentSeq() {
        return seq;
      },
    };
  }

  function isAbortError(error) {
    return Boolean(error && (error.name === "AbortError" || error.code === 20));
  }

  /* ============================================================
     Atlas Controller (State, Canvas 2D Engine, Interaction, Studios)
     ============================================================ */
  function createController(container, initialOptions) {
    const host = getHost();
    const opts = initialOptions || {};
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
      overlayLabels: q("#atlasOverlayLabels"),
      liveRegion: q("#atlasLiveRegion"),
      viewMenuToggle: q("#atlasViewMenuToggle"),
      viewPopover: q("#atlasViewPopover"),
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
      nebulaBtn: q("#atlasNebulaBtn"),
      perfBtn: q("#atlasPerfBtn"),
      perfTierBadge: q("#atlasPerfTierBadge"),
      syncChip: q("#atlasSyncChip"),
      resetCamBtn: q("#atlasResetCamBtn"),
      stageThemeBtn: q("#atlasStageThemeBtn"),
      immersiveBtn: q("#atlasImmersiveBtn"),
      immersiveExit: q("#atlasImmersiveExit"),
      exportPngBtn: q("#atlasExportPngBtn"),
      exportJsonBtn: q("#atlasExportJsonBtn"),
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
    };

    const reducedMotion = typeof host.prefersReducedMotion === "function" ? host.prefersReducedMotion() : false;

    const st = {
      disposed: false,
      generation: 0,
      stageTheme: "dark",                                 // "dark" (深空星幕 default) | "light" (宣纸浅幕)
      viewMode: opts.tab === "graph" ? "graph" : "vector",
      dimMode: opts.dim === "3d" ? "3d" : "2d",
      projectionMode: "manifold",                         // "manifold" | "pca"
      graphTier: "macro",                                 // "macro" | "ego" | "full"
      hopDepth: 1,                                        // 1 | 2
      motionEnabled: !reducedMotion,
      edgeDensity: "backbone",                            // "backbone" | "focus" | "all"
      showNebula: true,
      perfTier: "high",                                   // "high" | "balanced" | "eco"
      immersive: false,

      tokens: readThemeTokens(undefined, "dark"),
      overview: null,
      vectorData: null,
      vectorMask: null,
      vectorVisibleCount: 0,
      vectorIdToIdx: new Map(),
      vectorAdj: null,

      graphData: null,
      graphNodeMap: new Map(),
      graphAdj: new Map(),
      visibleNodeIds: new Set(),

      filters: {
        colorBy: "cluster",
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
      previewCache: new Map(),
      drawerDirty: false,
      probeResult: null,     // { query, mode, dimension, probe_point, hits, hitSet }
      probeAnimStart: 0,
      probeHoverId: "",
      probeActiveIdx: -1,
      probeReturnOpen: false,
      highlightMemoryIds: new Set(Array.isArray(opts.highlightIds) ? opts.highlightIds : []),

      // Legend & bottom HUD state
      legendItems: [],

      // Timeline playback
      tlMonths: [],
      tlStartIdx: 0,
      tlEndIdx: 0,
      tlPlaying: false,
      tlSpeed: 1,
      tlLastStepMs: 0,
      tlScrubbing: false,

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
      pulsePhase: 0,
      renderer3d: null,
      vectorCacheKey: "",
      graphCacheKey: "",
      lastFittedViewKey: "",
      swrPollTimer: 0,
      swrPollAttempts: 0,
      pendingFocus: {
        personId: opts.focusPerson || "",
        memoryId: opts.focusMemory || "",
        nodeId: opts.focusNode || "",
        query: opts.probeQuery || "",
      },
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
      const cap = w < 768 ? 1.25 : 1.5;
      return Math.min(cap, raw);
    }

    function resizeCanvases() {
      const { w, h } = stageSize();
      const dpr = effectiveDpr();
      if (els.canvas2d) {
        const bw = Math.round(w * dpr);
        const bh = Math.round(h * dpr);
        if (els.canvas2d.width !== bw || els.canvas2d.height !== bh) {
          els.canvas2d.width = bw;
          els.canvas2d.height = bh;
        }
      }
      if (st.renderer3d && typeof st.renderer3d.resize === "function") {
        st.renderer3d.resize(w, h, dpr);
      }
      if (st.legendItems && st.legendItems.length) {
        fitLegendStrip();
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
      if (w >= 900) {
        const dw = drawer.getBoundingClientRect().width || 400;
        return { ox: -dw * 0.44, oy: 0 };
      }
      if (w < 768) {
        const dh = drawer.getBoundingClientRect().height || h * 0.5;
        return { ox: 0, oy: -dh * 0.40 };
      }
      return { ox: 0, oy: 0 };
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
        (st.hovered && st.hovered.kind !== "cluster") ||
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
        drawCelestialBackdrop(ctx, w, h, t);
        st.grid.clear();
        drawGraph2D(ctx, w, h, t, nowMs);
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

      // Subtle ambient deep-space dust flecks (dark stage only)
      if (!t.isLight && st.perfTier !== "eco") {
        for (let i = 0; i < COSMIC_DUST.length; i += 1) {
          const d = COSMIC_DUST[i];
          ctx.fillStyle = rgba(i % 4 === 0 ? t.accent : [225, 236, 255], d[3]);
          ctx.beginPath();
          ctx.arc(d[0] * w, d[1] * h, d[2], 0, Math.PI * 2);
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

    function drawFourPointGlint(ctx, x, y, r) {
      const inner = r * 0.28;
      ctx.beginPath();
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

      // 1. Two-Layer Astronomical Nebula Washes (luminous cosmic clouds in Dark / mineral watercolor silk wash in Light)
      if (st.showNebula && clusters.length > 0) {
        const nebulaFade = clamp(1.18 - zoom * 0.13, 0.0, 1.0);
        if (nebulaFade > 0.02) {
          let clVis = null;
          if (mask && cols && cols.c) {
            clVis = new Map();
            for (let i = 0; i < n; i += 1) {
              if (!mask[i]) continue;
              const cid = cols.c[i];
              clVis.set(cid, (clVis.get(cid) || 0) + 1);
            }
          }
          const isEco = st.perfTier === "eco";
          const colorMul = st.filters.colorBy === "cluster" ? 1.0 : 0.86;
          for (let ci = 0; ci < clusters.length; ci += 1) {
            const cl = clusters[ci];
            let visMul = 1.0;
            if (clVis) {
              const vc = clVis.get(cl.id) || 0;
              if (vc <= 0) continue;
              visMul = 0.55 + 0.45 * clamp(vc / Math.max(1, cl.count || 1), 0, 1);
            }
            const cRgb = t.clusterPalette[Math.abs(cl.id) % t.clusterPalette.length];
            const [cx, cy, scale] = worldToScreen(cl.cx, cl.cy, w, h);
            const radPx = Math.max(54, (cl.radius || 0.18) * scale * (t.isLight ? 1.82 : 1.78));
            if (cx + radPx < -80 || cx - radPx > w + 80 || cy + radPx < -80 || cy - radPx > h + 80) continue;
            drawNebulaWash2D(bctx, cx, cy, radPx, cRgb, nebulaFade * visMul * colorMul, cl.id, t.isLight, isEco);
          }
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

      // 3. Whisper-Delicate Curved Quadratic Bezier Starlight Arcs (alpha 0.048 dark / 0.10 cool slate-indigo light)
      const links = vs.knn_links || [];
      if (links.length > 0 && st.edgeDensity !== "focus") {
        const showAll = st.edgeDensity === "all";
        const simFloor = showAll ? 0.40 : 0.66;
        const maxDraw = showAll ? Math.min(links.length, 2600) : Math.min(links.length, 620);
        bctx.lineWidth = t.isLight ? 0.64 : 0.56;
        bctx.strokeStyle = rgba(
          t.isLight ? [74, 96, 142] : mixRgb(t.accent, [225, 238, 255], 0.35),
          t.isLight ? 0.10 : 0.052
        );
        bctx.beginPath();
        for (let i = 0; i < maxDraw; i += 1) {
          const link = links[i];
          if (link[2] < simFloor) continue;
          const a = link[0];
          const b = link[1];
          if (sc[a * 3 + 2] < 0 || sc[b * 3 + 2] < 0) continue;
          drawCurvedArc(bctx, sc[a * 3], sc[a * 3 + 1], sc[b * 3], sc[b * 3 + 1], i % 2 === 0 ? 1 : -1);
        }
        bctx.stroke();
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

      // 5. Top ~5% Hero Beacons & Pinned Celestial Stars with Crisp 4-Point Diffraction Spikes (✦)
      if (heroDraws.length > 0) {
        for (let k = 0; k < heroDraws.length; k += 5) {
          const sx = heroDraws[k], sy = heroDraws[k + 1], r = heroDraws[k + 2];
          const rgbKey = heroDraws[k + 3], rgb = heroDraws[k + 4];
          if (!t.isLight && st.perfTier !== "eco") {
            const sp = getGlowSprite(String(rgbKey), rgb, false);
            if (sp) {
              const hr = r * 2.5;
              bctx.save();
              bctx.globalAlpha = 0.24;
              bctx.drawImage(sp, sx - hr, sy - hr, hr * 2, hr * 2);
              bctx.restore();
            }
          } else if (t.isLight) {
            bctx.beginPath();
            bctx.arc(sx, sy, r * 2.1, 0, TWO_PI);
            bctx.fillStyle = rgba(rgb, 0.12);
            bctx.fill();
          }
          drawFourPointGlint(bctx, sx, sy, r * 1.38);
          bctx.fillStyle = rgba(t.isLight ? rgb : mixRgb(rgb, [255, 250, 236], 0.35), t.isLight ? 0.90 : 0.92);
          bctx.fill();
          bctx.beginPath();
          bctx.arc(sx, sy, r * (t.isLight ? 0.36 : 0.42), 0, TWO_PI);
          bctx.fillStyle = t.isLight ? "rgba(255,255,255,0.92)" : "rgba(255,252,244,0.92)";
          bctx.fill();
        }
      }
      for (let k = 0; k < pinnedDraws.length; k += 6) {
        const sx = pinnedDraws[k + 1], sy = pinnedDraws[k + 2], r = pinnedDraws[k + 3];
        const rgbKey = pinnedDraws[k + 4], rgb = pinnedDraws[k + 5];
        if (!t.isLight && st.perfTier !== "eco") {
          const sp = getGlowSprite(String(rgbKey), rgb, false);
          if (sp) {
            const hr = r * 3.2;
            bctx.drawImage(sp, sx - hr, sy - hr, hr * 2, hr * 2);
          }
        } else if (t.isLight) {
          bctx.beginPath();
          bctx.arc(sx, sy, r * 2.3, 0, TWO_PI);
          bctx.fillStyle = rgba(rgb, 0.14);
          bctx.fill();
        }
        drawFourPointGlint(bctx, sx, sy, r * 1.48);
        bctx.fillStyle = rgba(t.isLight ? rgb : mixRgb(rgb, [255, 250, 232], 0.45), t.isLight ? 0.94 : 0.96);
        bctx.fill();
        if (t.isLight) {
          bctx.beginPath();
          bctx.arc(sx, sy, r * 0.34, 0, TWO_PI);
          bctx.fillStyle = "rgba(255,255,255,0.94)";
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
        st.baseRev + "|" + st.filters.colorBy + "|" + st.edgeDensity + "|" + (st.showNebula ? 1 : 0) + "|" + st.perfTier;
      if (bctx) {
        if (st.baseKey !== baseKey) {
          bakeVectorBase2D(bctx, w, h, dpr, t);
          st.baseKey = baseKey;
        }
        ctx.drawImage(st.baseCanvas, 0, 0, w, h);
      } else {
        bakeVectorBase2D(ctx, w, h, dpr, t);
      }

      // Soft focus dimming veil over cached static sky (0 per-star redraw!)
      if (st.dimAlpha > 0.01) {
        ctx.fillStyle = rgba(t.isLight ? t.surface : t.bg, st.dimAlpha * (t.isLight ? 0.68 : 0.74));
        ctx.fillRect(0, 0, w, h);
      }

      const sc = st.screenCoords;
      // 2. Radiant Curved Constellation Rays for Selected OR Hovered Star
      const activeFocus =
        (st.hovered && st.hovered.kind === "memory" && st.hovered) ||
        (st.selected && st.selected.kind === "memory" && st.selected) ||
        null;
      const dynamicDrawn = new Set();
      if (activeFocus) {
        const srcIdx = activeFocus.index;
        if (sc[srcIdx * 3 + 2] >= 0) {
          const fx = sc[srcIdx * 3];
          const fy = sc[srcIdx * 3 + 1];
          // Strictly Top 6 closest semantic rays for crisp negative space
          const focusNbrs = getVectorFocusNeighbors(srcIdx, 6);
          for (let i = 0; i < focusNbrs.length; i += 1) {
            const nb = focusNbrs[i];
            if (sc[nb * 3 + 2] < 0) continue;
            const nx = sc[nb * 3];
            const ny = sc[nb * 3 + 1];
            const grad = ctx.createLinearGradient(fx, fy, nx, ny);
            const rayCore = t.isLight ? t.accent : t.gold;
            const rayTip = t.isLight ? t.private : t.accent;
            grad.addColorStop(0, rgba(rayCore, t.isLight ? 0.78 : 0.84));
            grad.addColorStop(1, rgba(rayTip, t.isLight ? 0.30 : 0.34));
            ctx.strokeStyle = grad;
            ctx.lineWidth = i < 3 ? 1.5 : 1.0;
            ctx.beginPath();
            drawCurvedArc(ctx, fx, fy, nx, ny, i % 2 === 0 ? 1 : -1);
            ctx.stroke();
          }
        }
      }

      // 3. Lightweight Dynamic Overlay Pass (ONLY focused/hovered/neighbors/probe/newborn/legend stars, <=60 stars!)
      if (st.filters.legendHover) {
        const legendHover = st.filters.legendHover;
        const cb = st.filters.colorBy;
        const dict = cb === "scope" ? vs.scope_dict : cb === "type" ? vs.type_dict : cb === "emotion" ? vs.emotion_dict : null;
        const arr = cb === "scope" ? cols.s : cb === "type" ? cols.t : cb === "cluster" ? cols.c : cb === "emotion" ? cols.em : cols.s;
        ctx.fillStyle = rgba(t.isLight ? t.accent : t.gold, 0.92);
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

      // 4. Borderless Whisper-Quiet Typography (Cluster Titles + Focus & Neighbors)
      drawLabelsWithCollision(ctx, w, h, t, collectVectorLabels(w, h, zoom, clusters, neighbors));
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
          if (count >= 6) break;
          addMemLabel(idx, 158 - count, "neighbor");
          count += 1;
        }
      }

      // Skip cluttered background sentences when a star is focused so the selected constellation breathes cleanly;
      // at deep zoom (>4x), inspect every in-viewport star cleanly without stride skipping!
      if (!st.selected && zoom > 1.5) {
        const n = vs.count;
        const step = zoom >= 4.0 ? 1 : (n > 2500 ? Math.ceil(n / 1500) : 1);
        for (let i = 0; i < n; i += step) {
          if (sc[i * 3 + 2] < 0) continue;
          const sx = sc[i * 3], sy = sc[i * 3 + 1];
          if (sx < 18 || sx > w - 18 || sy < 54 || sy > h - 54) continue;
          const dur = cols.d[i] || 2;
          const imp = cols.w[i] || 0;
          if (zoom <= 2.5 && dur < 4 && imp < 82) continue;
          if (zoom <= 3.6 && dur < 4 && imp < 68) continue;
          addMemLabel(i, 42 + imp * 0.4 + (dur === 4 ? 18 : 0), "normal");
        }
      }
      return items;
    }

    function drawGraph2D(ctx, w, h, t, nowMs) {
      const g = st.graphData;
      if (!g || !Array.isArray(g.nodes) || !g.nodes.length) return;
      const nodes = g.nodes;
      const edges = g.edges || [];
      const visIds = st.visibleNodeIds;
      const neighbors = activeNeighborSet();
      const zoom = st.cam.zoom;
      const TWO_PI = Math.PI * 2;

      // 1. Two-Layer Astronomical Community Nebula Washes (mask-aware, works cleanly across all perf tiers)
      if (st.showNebula && Array.isArray(g.communities) && g.communities.length > 0 && visIds.size > 0) {
        const commFade = 1 - st.dimAlpha * 0.62;
        const commVis = new Map();
        let hasNodeComm = false;
        for (let i = 0; i < nodes.length; i += 1) {
          const nd = nodes[i];
          if (nd.community !== undefined) hasNodeComm = true;
          if (!visIds.has(nd.id) || nd.community === undefined) continue;
          let entry = commVis.get(nd.community);
          if (!entry) {
            entry = { cnt: 0, sx: 0, sy: 0 };
            commVis.set(nd.community, entry);
          }
          entry.cnt += 1;
          entry.sx += nd.x || 0;
          entry.sy += nd.y || 0;
        }
        const isEco = st.perfTier === "eco";
        for (let i = 0; i < g.communities.length; i += 1) {
          const cm = g.communities[i];
          const live = commVis.get(cm.id);
          const cnt = hasNodeComm ? (live ? live.cnt : 0) : (cm.count || 0);
          if (cnt < 2) continue;
          const wx = live ? live.sx / live.cnt : (cm.cx || 0);
          const wy = live ? live.sy / live.cnt : (cm.cy || 0);
          const [cx, cy] = worldToScreen(wx, wy, w, h);
          const rad = clamp(Math.sqrt(cnt) * 21 * Math.sqrt(zoom), 54, 230);
          if (cx + rad < -80 || cx - rad > w + 80 || cy + rad < -80 || cy - rad > h + 80) continue;
          const rgb = t.clusterPalette[Math.abs(cm.id) % t.clusterPalette.length];
          drawNebulaWash2D(ctx, cx, cy, rad, rgb, commFade * 0.92, cm.id, t.isLight, isEco);
        }
      }

      // Compute node screen coordinates with Hero-vs-Nebula Hierarchy:
      // - `memory` (~90%): delicate ultra-fine nebula star-dust (1.1-1.65px, NEVER chunky polka dots!)
      // - `person`: warm luminous gold/amber hero stars (3.2-6.2px scaled by weight/degree)
      // - `topic`: radiant soft-rose/violet constellation hubs (2.6-4.8px)
      const posMap = new Map();
      const zoomR = clamp(0.74 + Math.log2(1 + zoom) * 0.13, 0.74, 1.38);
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
        if (sx >= -30 && sx <= w + 30 && sy >= -30 && sy <= h + 30) {
          st.grid.insert(node.id, sx, sy, Math.max(4.5, r));
        }
      }

      const isDenseGraph = posMap.size > 500;

      // 2. Delicate Curved Constellation Edges (prioritizing structural person/topic/bot & inter-community arcs!)
      const activeEdgePills = [];
      const focusEdges = [];
      const edgeZoomFade = clamp(1.15 - Math.log2(1 + zoom) * 0.12, 0.45, 1.0);
      const hubEdgeAlpha = (isDenseGraph ? (t.isLight ? 0.16 : 0.11) : (t.isLight ? 0.22 : 0.14)) * edgeZoomFade * (1 - st.dimAlpha * 0.86);
      const dustEdgeAlpha = (isDenseGraph ? (t.isLight ? 0.055 : 0.042) : (t.isLight ? 0.095 : 0.075)) * edgeZoomFade * (1 - st.dimAlpha * 0.88);
      if (st.edgeDensity !== "focus" && hubEdgeAlpha > 0.012) {
        const hubArcs = [];
        const dustArcs = [];
        const maxHubEdges = isDenseGraph ? 1600 : 1000;
        const maxDustEdges = st.edgeDensity === "all" ? (isDenseGraph ? 1800 : 900) : (isDenseGraph ? 480 : 360);
        for (let i = 0; i < edges.length; i += 1) {
          const edge = edges[i];
          const a = posMap.get(edge.source);
          const b = posMap.get(edge.target);
          if (!a || !b) continue;
          const isEdgeFocused =
            (st.hovered && st.hovered.kind === "edge" && st.hovered.id === edge.id) ||
            (st.selected && st.selected.kind === "edge" && st.selected.id === edge.id);
          const isAdj = Boolean(
            isEdgeFocused ||
            (neighbors && neighbors.has(edge.source) && neighbors.has(edge.target))
          );
          if (isAdj) {
            focusEdges.push({ edge, a, b, idx: i, isEdgeFocused });
            continue;
          }
          const aIsDust = a.node.node_type === "memory" || a.node.node_type === "cue";
          const bIsDust = b.node.node_type === "memory" || b.node.node_type === "cue";
          const isCrossComm = a.node.community !== b.node.community;
          if ((!aIsDust && !bIsDust) || isCrossComm) {
            if (hubArcs.length < maxHubEdges) hubArcs.push([edge, a, b, i]);
          } else if (dustArcs.length < maxDustEdges) {
            dustArcs.push([edge, a, b, i]);
          }
        }
        if (dustArcs.length > 0 && dustEdgeAlpha > 0.01) {
          ctx.save();
          ctx.lineWidth = 0.55;
          ctx.strokeStyle = rgba(resolveGraphNodeColor("memory", t), dustEdgeAlpha);
          ctx.beginPath();
          for (let k = 0; k < dustArcs.length; k += 1) {
            const [edge, a, b, idx] = dustArcs[k];
            const [midX, midY] = drawCurvedArc(ctx, a.sx, a.sy, b.sx, b.sy, idx % 2 === 0 ? 1 : -1);
            edge._mx = midX;
            edge._my = midY;
          }
          ctx.stroke();
          ctx.restore();
        }
        if (hubArcs.length > 0) {
          ctx.save();
          ctx.lineWidth = isDenseGraph ? (t.isLight ? 0.78 : 0.72) : (t.isLight ? 0.90 : 0.82);
          ctx.strokeStyle = rgba(t.isLight ? [74, 96, 142] : mixRgb(t.accent, t.gold, 0.22), hubEdgeAlpha);
          ctx.beginPath();
          for (let k = 0; k < hubArcs.length; k += 1) {
            const [edge, a, b, idx] = hubArcs[k];
            const [midX, midY] = drawCurvedArc(ctx, a.sx, a.sy, b.sx, b.sy, idx % 2 === 0 ? 1 : -1);
            edge._mx = midX;
            edge._my = midY;
          }
          ctx.stroke();
          ctx.restore();
        }
      } else {
        for (let i = 0; i < edges.length; i += 1) {
          const edge = edges[i];
          const a = posMap.get(edge.source);
          const b = posMap.get(edge.target);
          if (!a || !b) continue;
          const isEdgeFocused =
            (st.hovered && st.hovered.kind === "edge" && st.hovered.id === edge.id) ||
            (st.selected && st.selected.kind === "edge" && st.selected.id === edge.id);
          const isAdj = Boolean(
            isEdgeFocused ||
            (neighbors && neighbors.has(edge.source) && neighbors.has(edge.target))
          );
          if (isAdj) focusEdges.push({ edge, a, b, idx: i, isEdgeFocused });
        }
      }

      // Sort focused edges by descending strength: render radiant tapered rays ONLY to Top 16 strongest neighbors
      // (subtle faint periphery for the rest; NEVER pile repeated "共同记忆" labels in a high-degree hub center!)
      const activeHubId =
        (st.selected && st.selected.kind === "node" && st.selected.id) ||
        (st.hovered && st.hovered.kind === "node" && st.hovered.id) ||
        "";
      const topFocusNeighbors = new Set();
      if (focusEdges.length > 0) {
        focusEdges.sort((u, v) => {
          if (u.isEdgeFocused !== v.isEdgeFocused) return u.isEdgeFocused ? -1 : 1;
          const uOther = u.edge.source === activeHubId ? u.b.node : u.a.node;
          const vOther = v.edge.source === activeHubId ? v.b.node : v.a.node;
          const uScore = (u.edge.weight || 1) * 4 + (uOther.person_weight || 0) * 0.15 + (uOther.degree || 0) * 0.4;
          const vScore = (v.edge.weight || 1) * 4 + (vOther.person_weight || 0) * 0.15 + (vOther.degree || 0) * 0.4;
          return vScore - uScore;
        });
      }
      const allowHubEdgePills = focusEdges.length <= 4;
      const seenPillLabels = new Set();
      for (let i = 0; i < focusEdges.length; i += 1) {
        const { edge, a, b, idx, isEdgeFocused } = focusEdges[i];
        const isPrimaryRay = isEdgeFocused || i < 16;
        if (isPrimaryRay) {
          topFocusNeighbors.add(edge.source);
          topFocusNeighbors.add(edge.target);
        }
        ctx.beginPath();
        const [midX, midY] = drawCurvedArc(ctx, a.sx, a.sy, b.sx, b.sy, idx % 2 === 0 ? 1 : -1);
        if (isPrimaryRay) {
          const grad = ctx.createLinearGradient(a.sx, a.sy, b.sx, b.sy);
          const cHead = isEdgeFocused ? t.gold : (t.isLight ? t.accent : t.gold);
          const cTail = t.isLight ? t.accent : t.accent;
          grad.addColorStop(0, rgba(cHead, isEdgeFocused ? 0.92 : (t.isLight ? 0.74 : 0.80)));
          grad.addColorStop(1, rgba(cTail, isEdgeFocused ? 0.72 : (t.isLight ? 0.30 : 0.34)));
          ctx.strokeStyle = grad;
          ctx.lineWidth = isEdgeFocused ? 2.0 : i < 5 ? 1.45 : 1.05;
        } else {
          ctx.strokeStyle = rgba(t.isLight ? t.text2 : t.accent, t.isLight ? 0.10 : 0.09);
          ctx.lineWidth = 0.65;
        }
        ctx.stroke();
        edge._mx = midX;
        edge._my = midY;
        // Only show relation pill when hovering/selecting a specific edge OR sparse <=4-edge focus (deduplicated!)
        if (isEdgeFocused || (allowHubEdgePills && activeEdgePills.length < 4)) {
          const lblKey = edge.relation_label || edge.relation_type || "关联";
          if (isEdgeFocused || !seenPillLabels.has(lblKey)) {
            seenPillLabels.add(lblKey);
            activeEdgePills.push({ edge, x: midX, y: midY, focused: isEdgeFocused });
          }
        }
      }

      // 3A. Batched Luminous Stardust Pinpoints for Background `memory` Nodes (ZERO purple blobbing!)
      const legendHover = st.filters.legendHover;
      const hubEntries = [];
      const memDustPts = [];
      for (const entry of posMap.values()) {
        const { sx, sy, r, node } = entry;
        if (sx < -28 || sx > w + 28 || sy < -28 || sy > h + 28) continue;
        const isSel = st.selected && st.selected.kind === "node" && st.selected.id === node.id;
        const isHov = st.hovered && st.hovered.kind === "node" && st.hovered.id === node.id;
        const isNbr = Boolean(neighbors && neighbors.has(node.id));
        const isLegendMatch = Boolean(legendHover && node.node_type === legendHover);
        const highlighted = isSel || isHov || isNbr || isLegendMatch;
        if (node.node_type === "memory" && !highlighted) {
          memDustPts.push(sx, sy, r);
          continue;
        }
        hubEntries.push({ sx, sy, r, node, isSel, isHov, isNbr, highlighted });
      }

      if (memDustPts.length > 0) {
        // Ultra-fine low-alpha indigo/celadon nebula dust matching Legend 1:1 (dims cleanly to *0.18 on spotlight!)
        const baseDustA = isDenseGraph ? (t.isLight ? 0.28 : 0.32) : (t.isLight ? 0.36 : 0.36);
        const dustAlpha = baseDustA * (1 - st.dimAlpha * 0.82);
        if (dustAlpha > 0.015) {
          ctx.save();
          ctx.fillStyle = rgba(resolveGraphNodeColor("memory", t), dustAlpha);
          ctx.beginPath();
          for (let k = 0; k < memDustPts.length; k += 3) {
            const sx = memDustPts[k], sy = memDustPts[k + 1], r = memDustPts[k + 2];
            ctx.moveTo(sx + r, sy);
            ctx.arc(sx, sy, r, 0, TWO_PI);
          }
          ctx.fill();
          ctx.restore();
        }
      }

      // 3B. Refined Celestial Structural Hub Cores (`bot`, `person`, `topic`, `group`, `window`, + focused memories)
      for (let i = 0; i < hubEntries.length; i += 1) {
        const { sx, sy, r, node, isSel, isHov, highlighted } = hubEntries[i];
        const alpha = highlighted ? 1.0 : 1.0 - st.dimAlpha * 0.82;
        const rgb = graphNodeColor(node);

        // Soft pre-baked glow sprite halo in Dark Stage (fast + authentic planetarium luminosity)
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
          // Porcelain-Ivory Mineral-Ink Graph Hierarchy:
          // - Person: unmistakably crisp editorial medallion (mineral-amber + porcelain-white inner ring + outer halo)
          // - Topic: airy translucent wisteria satellite bead (NEVER opaque magenta polka dots!)
          // - Bot: luminous sapphire & porcelain-gold emblem star with double concentric rings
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
            // Porcelain-white inner jewel ring + fine double concentric gold/sapphire emblem rings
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
            // Crisp porcelain-white inner ring + subtle colored outer halo ring so every person pops immediately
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
          // Dark Obsidian Stage (100% UNCHANGED)
          ctx.beginPath();
          ctx.arc(sx, sy, r, 0, TWO_PI);
          ctx.fillStyle = rgba(rgb, alpha * 0.84);
          ctx.fill();

          // Warm pearl pinpoint core on dark stage
          ctx.beginPath();
          ctx.arc(sx, sy, r * 0.44, 0, TWO_PI);
          ctx.fillStyle = rgba([255, 252, 245], alpha * (highlighted ? 0.96 : 0.72));
          ctx.fill();

          // Crisp thin semantic rings ONLY on top hubs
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

        // Radiant double-ring focus beacon on selected node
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

      // 4. Sleek Translucent Relation Pills along focused edges (NO jagged thick strokeText!)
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

      // 5. Museum-Grade Deduplicated & Zoom-Progressive Node Labels (ZERO duplicate bare names & generous padding!)
      const rawLabelItems = [];
      for (const entry of posMap.values()) {
        const { sx, sy, r, node } = entry;
        if (sx < 18 || sx > w - 18 || sy < 58 || sy > h - 58) continue;
        const isSel = st.selected && st.selected.kind === "node" && st.selected.id === node.id;
        const isHov = st.hovered && st.hovered.kind === "node" && st.hovered.id === node.id;
        const isNbr = Boolean(topFocusNeighbors.size ? topFocusNeighbors.has(node.id) : (neighbors && neighbors.has(node.id)));
        // When a hub is selected, keep non-neighbor background labels quiet so Top-16 focus neighbors read cleanly
        if (activeHubId && !isSel && !isHov && !isNbr) continue;
        // At default 1x zoom, keep memory stardust unlabeled so structural hubs shine with wide negative space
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
          priority: prio,
          kind: isSel || isHov ? "focus" : isNbr ? "neighbor" : "normal",
          isGraphLabel: true,
          alpha: isSel || isHov || isNbr ? 1.0 : 1.0 - st.dimAlpha * 0.80,
        });
      }
      const labelItems = (!activeHubId && zoom < 3.5) ? deduplicateAmbientLabels(rawLabelItems) : rawLabelItems;
      drawLabelsWithCollision(ctx, w, h, t, labelItems);
    }

    function drawLabelsWithCollision(ctx, w, h, t, candidates) {
      st.lastPlacedLabelBoxes = [];
      if (!candidates || !candidates.length) return;
      for (let i = 0; i < candidates.length; i += 1) {
        if (st.prevLabelIds.has(candidates[i].id)) candidates[i].priority += 6;
      }
      candidates.sort((a, b) => b.priority - a.priority);

      // Zoom-progressive LOD: spacious 12-18 labels at 1x zoom, unlocking finer detail as user zooms in
      const zoom = st.cam.zoom;
      const baseMax = zoom > 2.5 ? (w < 640 ? 18 : 32) : zoom > 1.5 ? (w < 640 ? 14 : 24) : (w < 640 ? 10 : 16);
      const maxLabels = st.perfTier === "eco" ? Math.min(baseMax, 14) : baseMax;
      const placed = [];
      const nextVisible = new Set();

      ctx.textAlign = "center";
      ctx.textBaseline = "middle";

      for (let i = 0; i < candidates.length && placed.length < maxLabels; i += 1) {
        const c = candidates[i];
        if (!c.text || c.alpha < 0.14) continue;
        const isCluster = c.kind === "cluster";
        const isCartoCluster = isCluster && !c.clusterPromoted;
        const isFocus = c.kind === "focus";
        const isNbr = c.kind === "neighbor";
        ctx.font =
          (isCluster || isFocus ? "600 " : "500 ") +
          (isCluster ? "12px " : isFocus ? "11.5px " : "10.5px ") +
          "system-ui, -apple-system, sans-serif";
        const textW = Math.min(148, ctx.measureText(c.text).width);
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
        st.lastPlacedLabelBoxes.push({ x1: pillX, y1: pillY, x2: pillX + pillW, y2: pillY + pillH, text: c.text });
        nextVisible.add(c.id);

        ctx.save();
        ctx.globalAlpha = clamp(c.alpha, 0, 1);
        const cyMid = pillY + pillH * 0.5;

        if (isCartoCluster) {
          const clRgb = c.clusterRgb || t.accent;
          const dmX = c.sx - textW * 0.5 - 6;
          if (t.isLight) {
            // Swiss/Museum Editorial Light-Mode Cluster Label: whisper-clean luminous porcelain halo pill + crisp mineral gem ◆
            ctx.save();
            ctx.shadowColor = "rgba(24,42,72,0.08)";
            ctx.shadowBlur = 7;
            ctx.shadowOffsetY = 1;
            drawPillRect(ctx, pillX, pillY, pillW, pillH, pillH * 0.5);
            ctx.fillStyle = "rgba(255,255,255,0.90)";
            ctx.fill();
            ctx.restore();
            drawPillRect(ctx, pillX, pillY, pillW, pillH, pillH * 0.5);
            ctx.strokeStyle = "rgba(74,96,134,0.18)";
            ctx.lineWidth = 1.0;
            ctx.stroke();

            ctx.beginPath();
            ctx.moveTo(dmX, cyMid - 3.2);
            ctx.lineTo(dmX + 3.2, cyMid);
            ctx.lineTo(dmX, cyMid + 3.2);
            ctx.lineTo(dmX - 3.2, cyMid);
            ctx.closePath();
            ctx.fillStyle = rgba(clRgb, 0.96);
            ctx.fill();

            ctx.fillStyle = "rgba(24,36,56,0.96)";
            ctx.fillText(c.text, c.sx + 4, cyMid + 0.5, textW + 2);
            ctx.restore();
            continue;
          }

          // Dark Obsidian Observatory Cartography (100% UNCHANGED)
          const scrimGrad = ctx.createRadialGradient(c.sx, cyMid, 2, c.sx, cyMid, pillW * 0.58);
          scrimGrad.addColorStop(0, "rgba(6,9,18,0.68)");
          scrimGrad.addColorStop(0.65, "rgba(6,9,18,0.28)");
          scrimGrad.addColorStop(1, "rgba(6,9,18,0)");
          ctx.fillStyle = scrimGrad;
          ctx.fillRect(pillX - 6, pillY - 3, pillW + 12, pillH + 6);

          ctx.beginPath();
          ctx.moveTo(dmX, cyMid - 3.2);
          ctx.lineTo(dmX + 3.2, cyMid);
          ctx.lineTo(dmX, cyMid + 3.2);
          ctx.lineTo(dmX - 3.2, cyMid);
          ctx.closePath();
          ctx.fillStyle = rgba(clRgb, 0.94);
          ctx.fill();

          ctx.shadowColor = "rgba(4,6,14,0.96)";
          ctx.shadowBlur = 7;
          ctx.fillStyle = rgba(mixRgb(clRgb, [246, 249, 255], 0.62), 0.96);
          ctx.fillText(c.text, c.sx + 4, cyMid + 0.5, textW + 2);
          ctx.restore();
          continue;
        }

        // Sleek soft translucent pill backdrop for focused / neighbor / promoted-cluster / graph-hub labels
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
          drawPillRect(ctx, pillX, pillY, pillW, pillH, pillH * 0.5);
          ctx.fillStyle = isFocus ? "rgba(7,11,22,0.88)" : isCluster ? "rgba(7,11,22,0.84)" : "rgba(7,11,22,0.78)";
          ctx.fill();
          if (isFocus || isNbr || isCluster) {
            ctx.strokeStyle = isFocus
              ? rgba(t.gold, 0.54)
              : rgba(isCluster && c.clusterRgb ? c.clusterRgb : t.accent, isCluster ? 0.48 : 0.28);
            ctx.lineWidth = isFocus || isCluster ? 0.9 : 0.7;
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
      const tol = pType === "touch" ? 18 : 7;
      const hitId = st.grid.pick(sx, sy, tol);
      let nextHover = null;
      if (hitId !== null) {
        if (st.viewMode === "vector") {
          const mid = st.vectorData && st.vectorData.columns && st.vectorData.columns.id[hitId];
          if (mid) nextHover = { kind: "memory", id: mid, index: hitId, sx, sy };
        } else {
          const node = st.graphNodeMap.get(hitId);
          if (node) nextHover = { kind: "node", id: node.id, data: node, sx, sy };
        }
      } else if (st.viewMode === "graph") {
        const edge = pickGraphEdge(sx, sy);
        if (edge) nextHover = { kind: "edge", id: edge.id, data: edge, sx, sy };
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
        st.dirty = true;
      }

      if (st.dimMode === "3d") {
        const eng = st.renderer3d;
        const pace = eng && typeof eng.needsFrame === "function" ? eng.needsFrame() : (st.motionEnabled && !reducedMotion ? 33 : 0);
        if (st.dirty || pace > 0) {
          st.dirty = false;
          if (eng && typeof eng.render === "function") eng.render(nowMs);
        }
        const nextPace = eng && typeof eng.needsFrame === "function" ? eng.needsFrame() : 0;
        if (st.dirty || st.tlPlaying || nextPace === 1) {
          scheduleFrame();
        } else if (nextPace > 1) {
          schedulePacedFrame(nextPace);
        }
        // nextPace === 0 -> TRUE ZERO RAF (0% CPU, 0% GPU!)
        return;
      }

      // 2D Mode adaptive pacing
      const hasFocus = Boolean(
        (st.hovered && st.hovered.kind !== "cluster") ||
        st.selected ||
        st.filters.legendHover ||
        st.probeResult ||
        st.highlightMemoryIds.size > 0
      );
      const targetDim = hasFocus ? 1 : 0;
      const probeAnim = Boolean(st.probeResult && !reducedMotion && nowMs - st.probeAnimStart < 1200);
      const dimMoving = Math.abs(targetDim - st.dimAlpha) > 0.01;
      const canTwinkle = Boolean(
        st.motionEnabled && !reducedMotion && !st.selected && !st.hovered && !st.pointer.down &&
        st.viewMode === "vector" && st.pinnedIndices.length > 0 && !st.tokens.isLight
      );

      if (st.dirty || st.camAnim || st.tlPlaying || probeAnim || dimMoving) {
        st.dirty = false;
        render2D(nowMs);
      } else if (canTwinkle && nowMs - st.lastIdleRenderMs >= 64) {
        st.lastIdleRenderMs = nowMs;
        st.pulsePhase += dt * 0.00045;
        render2D(nowMs);
      }

      const postDimMoving = Math.abs(targetDim - st.dimAlpha) > 0.01;
      if (st.dirty || st.camAnim || st.tlPlaying || probeAnim || postDimMoving || st.pendingHover) {
        scheduleFrame();
      } else if (canTwinkle) {
        // Gentle <=15fps pinned-star twinkle over cached baseCanvas (~0.3ms); 0fps when hovered/paused/selected!
        schedulePacedFrame(66);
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
    function hideTooltip() {
      window.clearTimeout(st.hoverDwellTimer);
      st.hoverDwellTimer = 0;
      if (els.tooltip) els.tooltip.hidden = true;
    }

    function positionTooltip(sx, sy) {
      const tip = els.tooltip;
      if (!tip) return;
      const { w, h } = stageSize();
      const left = clamp(sx + 16, 12, Math.max(12, w - 300));
      const top = clamp(sy + 14, 58, Math.max(58, h - 140));
      tip.style.left = left + "px";
      tip.style.top = top + "px";
    }

    function scheduleHoverPreview(hit, sx, sy) {
      window.clearTimeout(st.hoverDwellTimer);
      st.hoverDwellTimer = 0;
      if (!hit) {
        hideTooltip();
        return;
      }
      st.hoverDwellTimer = window.setTimeout(async () => {
        if (st.disposed || !st.hovered || st.hovered.id !== hit.id) return;
        const tip = els.tooltip;
        if (!tip) return;
        positionTooltip(sx, sy);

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

    function openPeekDrawer(title, eyebrow, html) {
      if (typeof host.openDrawer === "function") {
        host.openDrawer(title, eyebrow, html, { nonModal: true });
      }
      const drawer = document.getElementById("drawer");
      if (drawer) {
        drawer.classList.add("is-atlas-peek", "is-atlas-inspector");
        drawer.dataset.atlasStage = st.stageTheme || "dark";
      }
      st.drawerDirty = false;
    }

    async function closePeekDrawer(flyBack) {
      if (!(await confirmDiscardDirty())) return false;
      const drawer = document.getElementById("drawer");
      if (drawer) {
        drawer.classList.remove("is-atlas-peek", "is-atlas-inspector");
        delete drawer.dataset.atlasStage;
      }
      if (typeof host.closeDrawer === "function") host.closeDrawer();
      st.selected = null;
      sync3DSelection();
      if (st.probeResult && st.probeReturnOpen && els.probePanel) {
        els.probePanel.hidden = false;
        st.probeReturnOpen = false;
        const activeCard = els.probeList && els.probeList.querySelector(".atlas-probe-hit.is-active");
        if (activeCard && typeof activeCard.scrollIntoView === "function") {
          activeCard.scrollIntoView({ block: "nearest" });
        }
      } else if (flyBack && st.savedCamera) {
        const back = st.savedCamera;
        st.savedCamera = null;
        flyToWorld(back.x, back.y, back.zoom, { drawerOffset: false, durationMs: 480 });
      }
      markDirty();
      return true;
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
        hostEl.innerHTML = '<div class="atlas-mini-caption">暂无直连星轨，可点击上方按钮探索更广脉络</div>';
        return;
      }
      const W = 320;
      const H = 160;
      const cx = W * 0.5;
      const cy = H * 0.5;
      const count = Math.min(14, orbitItems.length);
      const items = orbitItems.slice(0, count);
      const t = st.tokens;
      const ringStroke = t.isLight ? "rgba(24,34,46,0.10)" : "rgba(226,236,255,0.10)";
      const centerRgb = centerItem.rgb || t.gold;
      const centerFill = "rgb(" + centerRgb[0] + "," + centerRgb[1] + "," + centerRgb[2] + ")";

      const lines = [];
      const nodesSvg = [];
      for (let i = 0; i < count; i += 1) {
        const it = items[i];
        const ang = (Math.PI * 2 * i) / count - Math.PI * 0.5;
        const ringLayer = count > 8 && i % 2 === 1 ? 1.0 : 0.78;
        const rx = 112 * ringLayer;
        const ry = 54 * ringLayer;
        const nx = cx + Math.cos(ang) * rx;
        const ny = cy + Math.sin(ang) * ry;
        const strength = clamp(it.strength || 0.65, 0.25, 1.0);
        const rgb = it.rgb || t.accent;
        const fillCss = "rgb(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + ")";
        const r = clamp(3.4 + strength * 2.4, 3.4, 5.8);
        lines.push(
          '<line x1="' + cx.toFixed(1) + '" y1="' + cy.toFixed(1) + '" x2="' + nx.toFixed(1) + '" y2="' + ny.toFixed(1) +
          '" stroke="' + fillCss + '" stroke-opacity="' + (0.24 + strength * 0.52).toFixed(2) +
          '" stroke-width="' + (0.9 + strength * 0.9).toFixed(2) + '" />'
        );
        const shortLbl = truncateAtlasLabel(it.label, 6);
        const labelY = ny < cy ? ny - r - 4 : ny + r + 10;
        nodesSvg.push(
          '<g class="atlas-mini-node" data-mini-key="' + esc(it.key) + '" data-mini-idx="' + i + '" tabindex="0" role="button" aria-label="' + esc(it.label) + '">' +
            '<circle cx="' + nx.toFixed(1) + '" cy="' + ny.toFixed(1) + '" r="' + r.toFixed(1) + '" fill="' + fillCss + '" fill-opacity="0.92" />' +
            '<text x="' + nx.toFixed(1) + '" y="' + labelY.toFixed(1) + '" text-anchor="middle" fill="var(--ins-ink-2)" font-size="9.5">' + esc(shortLbl) + "</text>" +
          "</g>"
        );
      }

      const defaultCap = "悬停星点预览关联，点击飞向对应星点（共 " + count + " 颗近邻）";
      hostEl.innerHTML =
        '<svg class="atlas-mini-svg" viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="星轨微图">' +
          '<circle cx="' + cx + '" cy="' + cy + '" r="38" fill="none" stroke="' + ringStroke + '" stroke-width="0.9" stroke-dasharray="2 3" />' +
          '<circle cx="' + cx + '" cy="' + cy + '" r="64" fill="none" stroke="' + ringStroke + '" stroke-width="0.9" />' +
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
      const vs = st.vectorData;
      if (!vs || idx < 0 || idx >= vs.count) return;
      const cols = vs.columns;
      const mid = cols.id[idx];
      // Strictly Top 6 closest semantic neighbors on focus canvas (plus up to 10 for mini-constellation)
      const nbrList = getVectorFocusNeighbors(idx, 6);
      const miniNbrList = getVectorFocusNeighbors(idx, 10);
      st.selected = { kind: "memory", id: mid, index: idx, neighbors: nbrList };
      announce("已选中记忆：" + stripRedundantFactPrefix(cols.lbl[idx] || mid));
      if (st.probeResult && els.probePanel && !els.probePanel.hidden) {
        st.probeReturnOpen = true;
        els.probePanel.hidden = true;
      }

      openPeekDrawer(
        truncateAtlasLabel((cols.lbl && cols.lbl[idx]) || mid, 18),
        "记忆星点 · 读取中",
        '<div class="skeleton" style="height:180px;border-radius:10px"></div>'
      );
      flyToWorld(cols.x[idx], cols.y[idx], Math.max(st.cam.zoom, 2.8), {
        wz: cols.z[idx],
        savePrev: true,
        drawerOffset: true,
        instant: Boolean(o.instant),
      });
      sync3DSelection();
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
        openPeekDrawer(truncateAtlasLabel(mid, 18), "记忆星点", '<p class="section-note">读取详情失败：' + esc(err.message) + "</p>");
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
      let clusterLabel = "未归类星团";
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
        ["所属星团", clusterLabel],
        ["重要度" + (confVal !== null ? " / 置信度" : ""), impOutOf10 + " / 10" + (confVal !== null ? " · " + confVal + "%" : "")],
      ];
      if (mem.subject && mem.subject.name) metaTiles.push(["关联人物", mem.subject.name]);
      else if (mem.owner_bot_id) metaTiles.push(["归属角色", String(mem.owner_bot_id)]);

      const probeBackBar =
        st.probeResult && Array.isArray(st.probeResult.hits) && st.probeResult.hits.length
          ? '<button class="atlas-probe-back-bar" type="button" id="atlasBackToProbeBtn">' +
              '<span class="atlas-probe-back-arrow" aria-hidden="true">←</span>' +
              "<span>返回探针结果（" + st.probeResult.hits.length + "）</span>" +
              '<span class="atlas-probe-back-q">“' + esc(st.probeResult.query || "") + "”</span>" +
            "</button>"
          : "";

      const statusStripHtml =
        '<div class="atlas-ins-status-strip">' +
          '<span class="atlas-ins-pill ' + (isPinned ? "is-gold" : "is-accent") + '">' + (isPinned ? "● 刻骨置顶" : "● " + esc(durZh)) + "</span>" +
          '<span class="atlas-ins-pill">重要度 ' + esc(impOutOf10) + "/10</span>" +
          (confVal !== null ? '<span class="atlas-ins-pill">置信度 ' + confVal + "%</span>" : "") +
        "</div>";

      const html =
        probeBackBar +
        statusStripHtml +
        '<div class="atlas-drawer-actions-row">' +
          '<button class="btn is-sm ' + (isPinned ? "is-primary" : "") + '" type="button" id="atlasQuickPinBtn">' + (isPinned ? "★ 已刻骨置顶" : "☆ 刻骨置顶") + "</button>" +
          '<button class="btn is-sm" type="button" id="atlasJumpEgoBtn">🕸 关系脉络</button>' +
          '<button class="btn is-sm" type="button" id="atlasJumpMicroBtn">🔬 显微镜</button>' +
        "</div>" +
        '<div class="drawer-section"><h4>记忆内容</h4><div class="drawer-content">' + esc(rawContent) + "</div>" +
          (tags.length ? '<div class="atlas-ins-tags">' + tags.map((tg) => '<span class="atlas-ins-tag">#' + esc(tg) + "</span>").join("") + "</div>" : "") +
        "</div>" +
        (showSeparateSummary ? '<div class="drawer-section"><h4>凝练摘要</h4><div class="drawer-content">' + esc(cleanSummary) + "</div></div>" : "") +
        (mem.evidence_preview
          ? '<div class="drawer-section"><h4>证据原文</h4><div class="atlas-ins-quote">' + esc(mem.evidence_preview) + "</div></div>"
          : "") +
        '<div class="drawer-section">' +
          '<div class="atlas-mini-card">' +
            '<div class="atlas-mini-card-head">' +
              '<span class="atlas-mini-card-title">✦ 星轨微图</span>' +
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

      openPeekDrawer(conciseTitle, "记忆星点 · " + scopeZh, html);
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
        const W = 280;
        const H = 136;
        const map = new Map();
        const svgNodes = nodes.map((n, i) => {
          const isCenter = (ego.center_ids || []).includes(n.id) || i === 0;
          const ang = (Math.PI * 2 * i) / Math.max(1, nodes.length);
          const rx = isCenter ? 0 : 94;
          const ry = isCenter ? 0 : 46;
          const x = W * 0.5 + Math.cos(ang) * rx;
          const y = H * 0.5 + Math.sin(ang) * ry;
          map.set(n.id, { x, y, n, isCenter });
          return { x, y, n, isCenter };
        });
        const lines = edges
          .map((e) => {
            const a = map.get(e.source);
            const b = map.get(e.target);
            if (!a || !b) return "";
            return '<line x1="' + a.x.toFixed(1) + '" y1="' + a.y.toFixed(1) + '" x2="' + b.x.toFixed(1) + '" y2="' + b.y.toFixed(1) + '" stroke="var(--accent-line)" stroke-width="1.2" />';
          })
          .join("");
        const dots = svgNodes
          .map((item) =>
            '<circle cx="' + item.x.toFixed(1) + '" cy="' + item.y.toFixed(1) + '" r="' + (item.isCenter ? 6 : 4) + '" fill="' + (item.isCenter ? "var(--accent)" : "var(--c-fact)") + '" />' +
            '<text x="' + item.x.toFixed(1) + '" y="' + (item.y - (item.isCenter ? 9 : 7)).toFixed(1) + '" text-anchor="middle" fill="var(--text-2)" font-size="9.5">' + esc((item.n.label || "").slice(0, 8)) + "</text>"
          )
          .join("");
        liveBox.innerHTML = '<svg class="atlas-mini-svg" viewBox="0 0 ' + W + " " + H + '" aria-hidden="true">' + lines + dots + "</svg>";
      } catch (err) {
        if (st.disposed || isAbortError(err) || !miniEgoGuard.isCurrent(ticket)) return;
        const liveBox = document.getElementById("atlasMiniGraphHost");
        if (liveBox) liveBox.innerHTML = '<span class="section-note">迷你关联图暂不可用</span>';
      }
    }

    async function selectGraphNode(node) {
      if (!node || !(await confirmDiscardDirty())) return;
      st.selected = { kind: "node", id: node.id, data: node };
      announce("已选中节点：" + (node.full_label || node.label || node.id));
      flyToWorld(node.x || 0, node.y || 0, Math.max(st.cam.zoom, 2.3), {
        wz: node.z || 0,
        savePrev: true,
        drawerOffset: true,
      });
      sync3DSelection();
      markDirty();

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
                '<a class="btn is-sm" href="' + esc(typeof host.peopleHref === "function" ? host.peopleHref() : "./people.html") + '">去「她记得的人」↗</a>' +
              "</div>" +
            "</div>" +
          "</div>";
      }

      const statusStrip =
        '<div class="atlas-ins-status-strip">' +
          '<span class="atlas-ins-pill is-accent">● ' + esc(meta.label) + "</span>" +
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
          '<button class="btn is-sm is-primary" type="button" id="atlasExpandEgo1Btn">🕸 只看直连关系</button>' +
          '<button class="btn is-sm" type="button" id="atlasExpandEgo2Btn">✦ 展开 2 层</button>' +
          (node.node_type === "memory" && node.node_key ? '<button class="btn is-sm" type="button" id="atlasOpenMemDetailBtn">📄 查看完整记忆</button>' : "") +
        "</div>" +
        '<div class="drawer-section">' +
          '<div class="atlas-mini-card">' +
            '<div class="atlas-mini-card-head">' +
              '<span class="atlas-mini-card-title">✦ 星轨微图</span>' +
              '<button class="atlas-mini-card-btn" type="button" id="atlasMiniEgoBtn">只看直连关系 ›</button>' +
            "</div>" +
            '<div class="atlas-mini-graph-wrap" id="atlasMiniGraphHost"></div>' +
          "</div>" +
        "</div>" +
        '<div class="drawer-section"><h4>节点档案</h4><div class="atlas-ins-meta-grid">' +
          metaTiles.map(([k, v]) => '<div class="atlas-ins-meta-tile"><span class="atlas-ins-meta-k">' + esc(k) + '</span><span class="atlas-ins-meta-v">' + esc(v) + "</span></div>").join("") +
        "</div></div>" +
        personBlock +
        '<div class="drawer-section"><h4>最强关联星点（' + nbrRanked.length + '）</h4>' +
          (nbrHtml ? '<div class="atlas-ins-nbr-list">' + nbrHtml + "</div>" : '<p class="section-note">当前视图内暂无直连节点，可点击上方展开关系。</p>') +
        "</div>";

      openPeekDrawer(node.full_label || node.label || node.id, meta.label + " · " + scopeZh, html);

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
      st.selected = { kind: "edge", id: edge.id, data: edge };
      const src = st.graphNodeMap.get(edge.source);
      const dst = st.graphNodeMap.get(edge.target);
      const html =
        '<div class="drawer-section"><h4>关系详情</h4><dl class="kv">' +
          "<dt>关系类型</dt><dd>" + esc(edge.relation_label || edge.relation_type) + "</dd>" +
          "<dt>起点</dt><dd>" + esc(src ? src.full_label || src.label : edge.source) + "</dd>" +
          "<dt>终点</dt><dd>" + esc(dst ? dst.full_label || dst.label : edge.target) + "</dd>" +
          "<dt>置信度</dt><dd>" + esc(Math.round((edge.confidence || 0.5) * 100)) + "%</dd>" +
          "<dt>共现权重</dt><dd>" + esc(edge.weight || 1) + "</dd>" +
        "</dl></div>" +
        (edge.evidence ? '<div class="drawer-section"><details class="atlas-evidence-fold" open><summary>证据原句</summary><div class="atlas-evidence-box">' + esc(edge.evidence) + "</div></details></div>" : "") +
        '<div class="atlas-drawer-actions-row">' +
          (src ? '<button class="btn is-sm" type="button" data-atlas-fly-node="' + esc(src.id) + '">飞向起点</button>' : "") +
          (dst ? '<button class="btn is-sm" type="button" data-atlas-fly-node="' + esc(dst.id) + '">飞向终点</button>' : "") +
          (edge.source_memory_id ? '<button class="btn is-sm is-primary" type="button" id="atlasEdgeSourceMemBtn">查看来源记忆</button>' : "") +
        "</div>";
      openPeekDrawer(edge.relation_label || "关系连线", "星图 · 关系边", html);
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
        if (clusterCnt) summaryParts.push(formatAtlasNumber(clusterCnt) + " 星团");
        if (personCnt) summaryParts.push(formatAtlasNumber(personCnt) + " 人物");
        if (topicCnt) summaryParts.push(formatAtlasNumber(topicCnt) + " 主题");
        return {
          mode: "vector",
          modeBadge: st.projectionMode === "pca" ? "星海 · 严格坐标" : "星海 · 自然星系",
          compactHtml: isFiltered
            ? "<strong>" + formatAtlasNumber(vis) + "</strong> / " + formatAtlasNumber(total) + " 记忆"
            : "<strong>" + formatAtlasNumber(total) + "</strong> 记忆" + (clusterCnt ? " · " + formatAtlasNumber(clusterCnt) + " 星团" : ""),
          fullLine: summaryParts.join(" · "),
          metrics: [
            { label: isFiltered ? "已筛选记忆" : "记忆星点", value: isFiltered ? formatAtlasNumber(vis) + " / " + formatAtlasNumber(total) : formatAtlasNumber(total) },
            { label: "语义星团", value: formatAtlasNumber(clusterCnt) },
            { label: "关联人物", value: formatAtlasNumber(personCnt) },
            { label: "常聊主题", value: formatAtlasNumber(topicCnt) },
          ],
          perfTier,
          ariaLabel: "记忆星图星海视图：当前展示 " + formatAtlasNumber(vis) + " / " + formatAtlasNumber(total) + " 颗记忆星，按 I 键打开全量目录",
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
          markDirty();
        });
        btn.addEventListener("mouseleave", () => {
          if (st.filters.legendHover === key) {
            st.filters.legendHover = "";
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
      const rowW = (els.bottomRow && els.bottomRow.clientWidth) || Math.max(0, stageW - 28);
      const dockW = (els.dockBar && els.dockBar.offsetWidth) || 268;
      const statW = (els.statCapsule && els.statCapsule.offsetWidth) || 176;
      const syncW = els.syncChip && !els.syncChip.hidden ? ((els.syncChip.offsetWidth || 104) + 6) : 0;
      // Leave comfortable 14px breathing room between left telemetry bar and right dock
      const availW = Math.max(0, rowW - dockW - statW - syncW - 34);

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
      if (els.telemetryBar && els.bottomRow && els.dockBar && rowW > 768) {
        let vis = fit.visible.slice();
        while (vis.length > 0) {
          const leftW = els.telemetryBar.scrollWidth;
          const maxLeftW = Math.max(120, rowW - dockW - 14);
          if (leftW <= maxLeftW && els.legend.scrollWidth <= els.legend.clientWidth + 1) {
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

    function rebuildIndexRows() {
      const qStr = (els.indexSearch && els.indexSearch.value ? els.indexSearch.value : "").trim().toLowerCase();
      const sortBy = (els.indexSort && els.indexSort.value) || "weight";
      const rows = [];

      if (st.viewMode === "vector" && st.vectorData) {
        const vs = st.vectorData;
        const cols = vs.columns;
        for (let i = 0; i < vs.count; i += 1) {
          if (st.vectorMask && !st.vectorMask[i]) continue;
          const name = stripRedundantFactPrefix((cols.lbl && cols.lbl[i]) || cols.id[i]);
          const scope = (vs.scope_dict || [])[cols.s[i]] || "";
          const mtype = (vs.type_dict || [])[cols.t[i]] || "";
          if (qStr && !name.toLowerCase().includes(qStr) && !cols.id[i].toLowerCase().includes(qStr) && !mtype.toLowerCase().includes(qStr)) {
            continue;
          }
          rows.push({
            kind: "memory",
            idx: i,
            id: cols.id[i],
            name,
            sub: (SCOPE_LABELS[scope] || scope) + " · " + ((host.TYPE_LABEL && host.TYPE_LABEL[mtype]) || mtype),
            weight: (cols.d[i] === 4 ? 1000 : 0) + (cols.w[i] || 0),
            time: cols.ts[i] || 0,
            degree: st.vectorAdj && st.vectorAdj.has(i) ? st.vectorAdj.get(i).length : 0,
            scoreText: (cols.d[i] === 4 ? "★ " : "") + (cols.w[i] || 0) + "%",
            color: rgba(vectorPointColor(i), 1),
          });
        }
      } else if (st.viewMode === "graph" && st.graphData) {
        for (const n of st.graphData.nodes || []) {
          if (!st.visibleNodeIds.has(n.id)) continue;
          const name = n.full_label || n.label || n.id;
          if (qStr && !name.toLowerCase().includes(qStr) && !n.node_type.toLowerCase().includes(qStr) && !(n.node_key || "").toLowerCase().includes(qStr)) continue;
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
        els.indexTitle.textContent = (st.viewMode === "vector" ? "记忆星海目录" : "人物关系目录") + "（" + rows.length.toLocaleString("zh-CN") + "）";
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
      if (row.kind === "memory") {
        selectMemoryByIdx(row.idx);
      } else if (row.kind === "node" && row.node) {
        selectGraphNode(row.node);
      }
    }

    /* ---------- Museum-Grade Timeline Dock (Interactive Histogram Scrubbing) ---------- */
    function initTimelineFromVector(vs) {
      const months = (vs && vs.timeline && vs.timeline.months) || [];
      st.tlMonths = months;
      st.tlStartIdx = 0;
      st.tlEndIdx = Math.max(0, months.length - 1);
      st.tlPlaying = false;
      if (els.tlPlay) els.tlPlay.textContent = "▶";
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

    function updateTimelineLitCounter() {
      const total = (st.vectorData && st.vectorData.count) || 0;
      const vis = st.vectorVisibleCount;
      if (els.tlLitCount) {
        els.tlLitCount.textContent =
          "已点亮 " + vis.toLocaleString("zh-CN") + " / " + total.toLocaleString("zh-CN") + " 颗记忆星";
      }
    }

    function renderTimelineBars() {
      if (!els.tlBars) return;
      const months = st.tlMonths;
      if (!months.length) {
        els.tlBars.innerHTML = '<span class="section-note">暂无按月时间分布</span>';
        if (els.tlRangeLabel) els.tlRangeLabel.textContent = "暂无时间轴";
        if (els.tlLitCount) els.tlLitCount.textContent = "";
        return;
      }
      const maxC = Math.max(1, ...months.map((m) => m.count || 0));
      els.tlBars.innerHTML = months
        .map((m, idx) => {
          const hPct = Math.max(14, Math.round(((m.count || 0) / maxC) * 100));
          const inRange = idx >= st.tlStartIdx && idx <= st.tlEndIdx;
          const isCur = idx === st.tlEndIdx;
          return (
            '<div class="atlas-timeline-bar ' +
            (isCur ? "is-cursor" : inRange ? "is-in-range" : "is-outside") +
            '" data-tl-month-idx="' + idx + '" style="height:' + hPct + '%"></div>'
          );
        })
        .join("");
      if (els.tlRangeLabel) {
        const sM = months[st.tlStartIdx];
        const eM = months[st.tlEndIdx];
        const isFull = st.tlStartIdx === 0 && st.tlEndIdx === months.length - 1;
        if (isFull && eM) {
          els.tlRangeLabel.textContent = formatYearMonthZh(eM.ym) + " · 全部记忆";
        } else if (sM && eM) {
          els.tlRangeLabel.textContent =
            st.tlStartIdx === 0 ? "截至 " + formatYearMonthZh(eM.ym) : formatYearMonthZh(sM.ym) + " — " + formatYearMonthZh(eM.ym);
        }
      }
      updateTimelineLitCounter();
    }

    function seekTimelineToClientX(clientX) {
      const months = st.tlMonths;
      if (!months.length || !els.tlBars) return;
      const rect = els.tlBars.getBoundingClientRect();
      if (!rect.width) return;
      const ratio = clamp((clientX - rect.left) / rect.width, 0, 1);
      const idx = clamp(Math.round(ratio * (months.length - 1)), 0, months.length - 1);
      st.tlEndIdx = idx;
      if (st.tlStartIdx > idx) st.tlStartIdx = 0;
      applyTimelineRange();
    }

    function applyTimelineRange() {
      const months = st.tlMonths;
      if (!months.length) return;
      if (st.tlStartIdx > st.tlEndIdx) {
        const tmp = st.tlStartIdx;
        st.tlStartIdx = st.tlEndIdx;
        st.tlEndIdx = tmp;
      }
      if (els.tlStart) els.tlStart.value = String(st.tlStartIdx);
      if (els.tlEnd) els.tlEnd.value = String(st.tlEndIdx);
      const isFull = st.tlStartIdx === 0 && st.tlEndIdx === months.length - 1;
      st.filters.tsMin = isFull ? 0 : months[st.tlStartIdx].start_ts || 0;
      st.filters.tsMax = isFull ? 0 : months[st.tlEndIdx].end_ts || 0;
      renderTimelineBars();
      applyVectorFilters();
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
        const qLow = query.toLowerCase();
        const matches = (st.graphData && st.graphData.nodes || []).filter((n) =>
          (n.full_label || n.label || "").toLowerCase().includes(qLow) ||
          (n.node_key || "").toLowerCase().includes(qLow)
        );
        if (matches.length) {
          selectGraphNode(matches[0]);
          host.toast("已定位到节点「" + matches[0].label + "」（共找到 " + matches.length + " 个）", "ok");
        } else {
          host.toast("当前图谱中未找到「" + query + "」，可切换「完整关系网」或「星海」搜索", "error");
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
        host.toast("语义探针请求失败：" + err.message, "error");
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

    function openProbeHitAt(hitIdx) {
      const pr = st.probeResult;
      if (!pr || !Array.isArray(pr.hits) || hitIdx < 0 || hitIdx >= pr.hits.length) return;
      const hit = pr.hits[hitIdx];
      const idx = st.vectorIdToIdx.get(hit.memory_id);
      if (idx === undefined) return;
      st.probeActiveIdx = hitIdx;
      st.probeHoverId = hit.memory_id;
      st.probeReturnOpen = true;
      if (els.probePanel) els.probePanel.hidden = true;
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
        const engineText = isVec
          ? "✦ 语义向量" + (pr.dimension > 0 ? " · " + pr.dimension + "D" : "")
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
              const tagHtml = isPin
                ? '<span class="atlas-probe-tag is-pin">★ 刻骨</span>'
                : mTypeLbl
                  ? '<span class="atlas-probe-tag">' + esc(mTypeLbl) + "</span>"
                  : "";
              const isAct = i === st.probeActiveIdx;
              return (
                '<button class="atlas-probe-hit' + (isTop3 ? " is-top3" : "") + (isAct ? " is-active" : "") + '" type="button" role="option" aria-selected="' + (isAct ? "true" : "false") + '" data-probe-mem="' + esc(h.memory_id) + '" data-probe-idx="' + i + '">' +
                  '<div class="atlas-probe-hit-head">' +
                    '<div class="atlas-probe-hit-meta-wrap">' +
                      '<span class="atlas-probe-rank' + (isTop3 ? " is-top3" : "") + '">#' + rank + "</span>" +
                      '<span class="atlas-probe-dot" style="--probe-dot:' + dotCss + '"></span>' +
                      '<span class="atlas-probe-meta">' + esc(metaStr || "语义星点") + "</span>" +
                    "</div>" +
                    '<span class="atlas-probe-hit-score">' + pct + "%</span>" +
                  "</div>" +
                  '<div class="atlas-probe-meter"><div class="atlas-probe-meter-fill" style="width:' + barPct + '%"></div></div>' +
                  '<div class="atlas-probe-hit-text">' + esc(excerpt) + "</div>" +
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

    function clearProbe() {
      st.probeResult = null;
      st.probeHoverId = "";
      st.probeActiveIdx = -1;
      st.probeReturnOpen = false;
      if (els.probeInput) els.probeInput.value = "";
      if (els.probeClear) els.probeClear.hidden = true;
      if (els.probePanel) els.probePanel.hidden = true;
      if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.setProbeResult === "function") {
        st.renderer3d.setProbeResult(null);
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

      // Force synchronous 3D redraw right before snapshot capture so WebGL buffer is fresh
      if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.render === "function") {
        st.renderer3d.render(performance.now());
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
        if (memCount) statParts.push(memCount.toLocaleString("zh-CN") + " 颗记忆星");
        if (personCount) statParts.push(personCount + " 位记得的人");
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

    function openPostcardStudio() {
      if (!els.postcardModal) return;
      els.postcardModal.hidden = false;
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
      if (typeof host.toast === "function") host.toast("已保存 2× 高清纪念明信片 (PNG)", "ok");
    }

    function exportSubgraphJson() {
      const payload = buildExportSubgraph(st);
      const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "memory-atlas-" + st.viewMode + "-" + new Date().toISOString().slice(0, 10) + ".json";
      a.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      if (typeof host.toast === "function") host.toast("已导出当前星图结构化数据 (JSON)", "ok");
    }

    /* ---------- 3D Lazy-Loading Engine Bridge ---------- */
    function sync3DSelection() {
      if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.setSelection === "function") {
        let enriched = st.selected;
        if (st.selected && st.selected.kind === "memory" && !st.selected.neighbors) {
          enriched = Object.assign({}, st.selected, {
            neighbors: getVectorFocusNeighbors(st.selected.index, st.hopDepth >= 2 ? 12 : 8),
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
        if (els.canvas2d) els.canvas2d.hidden = false;
        if (els.overlayLabels) els.overlayLabels.innerHTML = "";
        syncModeButtons();
        resizeCanvases();
        markDirty();
        return;
      }

      if (st.switching3d) return;
      st.switching3d = true;
      try {
        let engineFactory = root.MemoryAtlas3D;
        if (!engineFactory) {
          const search = typeof host.currentPageSearch === "function" ? host.currentPageSearch() : (location.search || "");
          const params = new URLSearchParams(search);
          params.set("v", "2.6.10-atlas10");
          const modUrl = new URL("./atlas-3d.js?" + params.toString(), location.href).href;
          const mod = await import(modUrl);
          engineFactory = mod && (mod.default || mod.MemoryAtlas3D || root.MemoryAtlas3D);
        }
        if (!engineFactory || typeof engineFactory.create !== "function") {
          throw new Error("3D 引擎模块暂未加载");
        }
        // Always mount WebGL2 onto a brand-new, visible canvas (prevents lost-context & 0x0 hidden-canvas issues)
        const canvas3d = recreateCanvas3D(true);
        const { w, h } = stageSize();
        const instance = engineFactory.create({
          canvas: canvas3d,
          overlayLabels: els.overlayLabels,
          tokens: st.tokens,
          stageTheme: st.stageTheme,
          dpr: effectiveDpr(),
          width: w,
          height: h,
          reducedMotion,
          motionEnabled: st.motionEnabled,
          showNebula: st.showNebula,
          perfTier: st.perfTier,
          onNeedFrame: markDirty,
          onSelect: (hit) => {
            if (!hit) closePeekDrawer(true);
            else if (hit.kind === "memory") selectMemoryByIdx(hit.index);
            else if (hit.kind === "node") selectGraphNode(hit.data);
          },
          onHover: (hit, sx, sy) => {
            st.hovered = hit;
            scheduleHoverPreview(hit, sx, sy);
          },
          onContextLost: () => {
            if (typeof host.toast === "function") {
              host.toast("WebGL2 上下文不可用，已平滑切换回平面 2D 星图", "ok");
            }
            switchDimension("2d");
          },
        });
        st.renderer3d = instance;
        st.dimMode = "3d";
        if (els.canvas2d) els.canvas2d.hidden = true;
        if (els.canvas3d) els.canvas3d.hidden = false;
        sync3DData();
        syncModeButtons();
        markDirty();
      } catch (err) {
        if (els.canvas3d) els.canvas3d.hidden = true;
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
      if (typeof st.renderer3d.setPerfTier === "function") {
        st.renderer3d.setPerfTier(st.perfTier);
      }
      if (typeof st.renderer3d.setEdgeDensity === "function") {
        st.renderer3d.setEdgeDensity(st.edgeDensity);
      }
      if (typeof st.renderer3d.setShowNebula === "function") {
        st.renderer3d.setShowNebula(st.showNebula);
      }
      if (typeof st.renderer3d.setTokens === "function") {
        st.renderer3d.setTokens(st.tokens, st.stageTheme);
      }
      if (st.viewMode === "vector" && st.vectorData && typeof st.renderer3d.setVectorData === "function") {
        st.renderer3d.setVectorData(st.vectorData, st.vectorMask, st.filters.colorBy);
      } else if (st.viewMode === "graph" && st.graphData && typeof st.renderer3d.setGraphData === "function") {
        st.renderer3d.setGraphData(st.graphData, st.visibleNodeIds);
      }
      if (st.probeResult && typeof st.renderer3d.setProbeResult === "function") {
        st.renderer3d.setProbeResult(st.probeResult);
      }
      sync3DSelection();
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
      if (!SESSION_CACHE.userOverrodeQuality && PERF_TIER_ORDER.includes(perfTier.render_quality)) {
        if (st.perfTier !== perfTier.render_quality) {
          st.perfTier = perfTier.render_quality;
          changed = true;
        }
      }
      if (!SESSION_CACHE.userOverrodeEdgeDensity && EDGE_DENSITY_ORDER.includes(perfTier.edge_density)) {
        if (st.edgeDensity !== perfTier.edge_density) {
          st.edgeDensity = perfTier.edge_density;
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
          if (typeof st.renderer3d.setEdgeDensity === "function") st.renderer3d.setEdgeDensity(st.edgeDensity);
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
        showOverlay("empty", "记忆星海还是空的", "等她和你多聊几句，记忆就会在这里点亮成一片璀璨星海。");
        updateBanner("");
      } else {
        showOverlay(null);
        if (vs.layout_source === "metadata_fallback") {
          updateBanner("当前为轻量主题布局 · 开启向量检索后可解锁高精度语义星海");
        } else if (vs.truncated && Number(vs.sampled_total || 0) > Number(vs.count || 0)) {
          const tierLabel = (vs.perf_tier && vs.perf_tier.label) || "省资源";
          updateBanner(
            "当前为「" + tierLabel + "」档位，已精选 " + Number(vs.count).toLocaleString("zh-CN") +
            " / " + Number(vs.sampled_total).toLocaleString("zh-CN") + " 颗核心星点"
          );
        } else if (vs.using_cached_embeddings) {
          updateBanner("已点亮 " + vs.count.toLocaleString("zh-CN") + " 颗历史语义星点（当前未开启新向量生成）");
        } else {
          updateBanner("");
        }
      }
      applyVectorFilters();
      if (shouldFit && st.dimMode === "2d" && vs.count >= 2 && !st.selected) {
        st.lastFittedViewKey = fitKey;
        fitCameraToSafeViewport(true);
      }
      if (st.dimMode === "3d") sync3DData();
    }

    async function runPendingVectorFocus() {
      if (st.pendingFocus.memoryId) {
        const targetId = st.pendingFocus.memoryId;
        st.pendingFocus.memoryId = "";
        const idx = st.vectorIdToIdx.get(targetId);
        if (idx !== undefined) await selectMemoryByIdx(idx);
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
        showOverlay("loading", "正在点亮记忆星海…", "读取高维语义向量 → 聚合成自然星系 → 标注星团主题");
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
        const vs = await host.apiGet("/atlas/vector-space?" + params.toString());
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
            showOverlay("error", "记忆星海数据格式异常", "请稍后重试", "重试", () => loadVectorSpace({ force: true }));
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
          showOverlay("error", "记忆星海加载失败", err.message || "无法连接记忆星图服务", "重试", () => loadVectorSpace({ force: true }));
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
      if (st.dimMode === "3d") sync3DData();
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
      }
      if (els.motionBtn) {
        const paused = !st.motionEnabled;
        els.motionBtn.textContent = paused ? "▶ 已暂停" : "⏸ 暂停";
        els.motionBtn.classList.toggle("is-active", paused);
        els.motionBtn.setAttribute("aria-pressed", paused ? "true" : "false");
      }
      if (els.mobMotionBtn) {
        const paused = !st.motionEnabled;
        els.mobMotionBtn.textContent = paused ? "▶ 恢复微动" : "⏸ 暂停微动";
        els.mobMotionBtn.classList.toggle("is-active", paused);
        els.mobMotionBtn.setAttribute("aria-pressed", paused ? "true" : "false");
      }
      if (st.renderer3d && typeof st.renderer3d.setMotionEnabled === "function") {
        st.renderer3d.setMotionEnabled(st.motionEnabled);
      }
      if (els.stageThemeBtn) {
        const isDark = st.stageTheme === "dark";
        els.stageThemeBtn.innerHTML = isDark
          ? '<span class="atlas-lbl-full">☀ 浅幕</span><span class="atlas-lbl-short">☀ 浅幕</span>'
          : '<span class="atlas-lbl-full">☾ 深空</span><span class="atlas-lbl-short">☾ 深空</span>';
        els.stageThemeBtn.setAttribute("aria-pressed", isDark ? "false" : "true");
        const tip = isDark ? "当前：深空星幕 · 点击切换为宣纸浅幕" : "当前：宣纸浅幕 · 点击切换为深空星幕";
        els.stageThemeBtn.setAttribute("aria-label", tip);
        els.stageThemeBtn.dataset.atlasTip = tip;
      }
      if (els.immersiveBtn) {
        els.immersiveBtn.setAttribute("aria-pressed", st.immersive ? "true" : "false");
        els.immersiveBtn.classList.toggle("is-active", st.immersive);
      }
      if (els.edgesBtn) els.edgesBtn.textContent = EDGE_DENSITY_LABELS[st.edgeDensity];
      if (els.nebulaBtn) {
        els.nebulaBtn.classList.toggle("is-active", st.showNebula);
        els.nebulaBtn.setAttribute("aria-pressed", st.showNebula ? "true" : "false");
        const nTip = st.showNebula ? "当前：星云光晕已开启 · 点击关闭" : "当前：星云光晕已关闭 · 点击开启";
        els.nebulaBtn.setAttribute("aria-label", nTip);
        els.nebulaBtn.dataset.atlasTip = nTip;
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

        const tol = ev.pointerType === "touch" ? 18 : 7;
        const hitId = st.grid.pick(sx, sy, tol);
        if (hitId !== null) {
          if (st.viewMode === "vector") {
            selectMemoryByIdx(hitId);
          } else {
            const node = st.graphNodeMap.get(hitId);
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
    function closeViewPopover() {
      if (els.viewPopover) els.viewPopover.hidden = true;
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
          st.viewMode = next;
          st.filters.legendIsolated = "";
          st.filters.legendMuted.clear();
          st.selected = null;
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
        if (nextOpen) closeBottomPopovers();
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
          host.toast("请先点击图谱中的任意人物或主题节点，即可只看 TA 的 " + st.hopDepth + " 层周边关系", "ok");
        }
      });

      on(els.bannerClose, "click", () => updateBanner(""));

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
      on(els.probeInput, "input", () => {
        if (els.probeClear) els.probeClear.hidden = !els.probeInput.value.trim();
      });
      on(els.probeInput, "keydown", (ev) => {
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
          showOverlay("loading", "正在重新校准记忆星图…", "清空独立缓存并重新构建高维星系与关系网络");
          await host.apiPost("/atlas/rebuild", { clear_cache: true });
          host.toast("星图缓存已重新校准", "ok");
          await reloadActiveData({ force: true });
        } catch (err) {
          showOverlay(null);
          host.toast("校准失败：" + err.message, "error");
        }
      });

      // Virtualized index panel
      const toggleIndex = (forceState) => {
        const next = forceState !== undefined ? Boolean(forceState) : els.indexPanel.hidden;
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
      on(els.indexToggle, "click", () => toggleIndex());
      on(els.indexClose, "click", () => toggleIndex(false));
      on(els.indexSearch, "input", () => rebuildIndexRows());
      on(els.indexSort, "change", () => rebuildIndexRows());
      on(els.indexViewport, "scroll", () => renderVirtualIndexSlice());
      on(els.indexPanel, "keydown", (ev) => {
        if (ev.key === "ArrowDown") {
          ev.preventDefault();
          st.indexActiveIdx = Math.min(st.indexRows.length - 1, st.indexActiveIdx + 1);
          renderVirtualIndexSlice();
        } else if (ev.key === "ArrowUp") {
          ev.preventDefault();
          st.indexActiveIdx = Math.max(0, st.indexActiveIdx - 1);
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
        if (els.tlPlay) els.tlPlay.textContent = "▶";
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
        if (els.tlPlay) els.tlPlay.textContent = "▶";
        st.tlStartIdx = 0;
        st.tlEndIdx = peakIdx;
        applyTimelineRange();
      });
      on(els.tlReset, "click", () => {
        st.tlPlaying = false;
        if (els.tlPlay) els.tlPlay.textContent = "▶";
        st.tlStartIdx = 0;
        st.tlEndIdx = Math.max(0, st.tlMonths.length - 1);
        applyTimelineRange();
      });
      on(els.tlBars, "pointerdown", (ev) => {
        if (!st.tlMonths.length) return;
        st.tlScrubbing = true;
        st.tlPlaying = false;
        if (els.tlPlay) els.tlPlay.textContent = "▶";
        els.tlBars.setPointerCapture && els.tlBars.setPointerCapture(ev.pointerId);
        seekTimelineToClientX(ev.clientX);
      });
      on(els.tlBars, "pointermove", (ev) => {
        if (!st.tlMonths.length) return;
        const rect = els.tlBars.getBoundingClientRect();
        if (rect.width) {
          const ratio = clamp((ev.clientX - rect.left) / rect.width, 0, 1);
          const idx = clamp(Math.round(ratio * (st.tlMonths.length - 1)), 0, st.tlMonths.length - 1);
          const m = st.tlMonths[idx];
          if (m && els.tlHoverHint) {
            els.tlHoverHint.textContent = formatYearMonthZh(m.ym) + " · 新增 " + (m.count || 0) + " 颗记忆星";
          }
        }
        if (st.tlScrubbing) seekTimelineToClientX(ev.clientX);
      });
      const endTlScrub = () => {
        st.tlScrubbing = false;
      };
      on(els.tlBars, "pointerup", endTlScrub);
      on(els.tlBars, "pointercancel", endTlScrub);
      on(els.tlBars, "pointerleave", () => {
        if (!st.tlScrubbing && els.tlHoverHint) {
          els.tlHoverHint.textContent = "点击或拖动柱状图可随时跳转月份";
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
        st.stageTheme = st.stageTheme === "dark" ? "light" : "dark";
        st.tokens = readThemeTokens(undefined, st.stageTheme);
        syncControlButtons();
        if (st.renderer3d && typeof st.renderer3d.setTokens === "function") {
          st.renderer3d.setTokens(st.tokens, st.stageTheme);
        }
        renderInteractiveLegend();
        markDirty();
      });
      on(els.edgesBtn, "click", () => {
        const idx = (EDGE_DENSITY_ORDER.indexOf(st.edgeDensity) + 1) % EDGE_DENSITY_ORDER.length;
        st.edgeDensity = EDGE_DENSITY_ORDER[idx];
        SESSION_CACHE.userOverrodeEdgeDensity = true;
        syncControlButtons();
        if (st.dimMode === "3d" && st.renderer3d && typeof st.renderer3d.setEdgeDensity === "function") {
          st.renderer3d.setEdgeDensity(st.edgeDensity);
        }
        markDirty();
      });
      on(els.nebulaBtn, "click", () => {
        st.showNebula = !st.showNebula;
        syncControlButtons();
        if (st.renderer3d && typeof st.renderer3d.setShowNebula === "function") {
          st.renderer3d.setShowNebula(st.showNebula);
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
      on(els.pcClose, "click", () => { els.postcardModal.hidden = true; });
      on(els.postcardModal, "click", (ev) => {
        if (ev.target === els.postcardModal) els.postcardModal.hidden = true;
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
      on(els.exportJsonBtn, "click", () => {
        closeViewPopover();
        exportSubgraphJson();
      });

      on(els.helpBtn, "click", () => {
        closeViewPopover();
        els.shortcuts.hidden = !els.shortcuts.hidden;
      });
      on(els.shortcutsClose, "click", () => { els.shortcuts.hidden = true; });
      on(els.shortcuts, "click", (ev) => { if (ev.target === els.shortcuts) els.shortcuts.hidden = true; });

      // Global Keyboard Shortcuts (Layered Esc Stack & Input Auto-Yield)
      on(document, "keydown", async (ev) => {
        if (st.disposed) return;
        const tag = ev.target && ev.target.tagName ? ev.target.tagName.toUpperCase() : "";
        const inInput = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (ev.target && ev.target.isContentEditable);

        if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "k") {
          ev.preventDefault();
          if (els.probeInput) els.probeInput.focus();
          return;
        }

        if (ev.key === "Escape") {
          if (document.querySelector(".inline-confirm-overlay")) return;
          if (els.postcardModal && !els.postcardModal.hidden) {
            ev.preventDefault();
            ev.stopImmediatePropagation();
            els.postcardModal.hidden = true;
            return;
          }
          if (!els.shortcuts.hidden) {
            ev.preventDefault();
            ev.stopImmediatePropagation();
            els.shortcuts.hidden = true;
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
          if (st.selected) {
            ev.preventDefault();
            ev.stopImmediatePropagation();
            st.selected = null;
            sync3DSelection();
            markDirty();
          }
          return;
        }

        if (inInput) return;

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
        if (k === "/") {
          ev.preventDefault();
          if (els.probeInput) els.probeInput.focus();
        } else if (k === "2") {
          switchDimension("2d");
        } else if (k === "3") {
          switchDimension("3d");
        } else if (k === "v" || k === "V") {
          if (st.viewMode !== "vector") {
            st.viewMode = "vector";
            syncModeButtons();
            loadVectorSpace();
          }
        } else if (k === "g" || k === "G") {
          if (st.viewMode !== "graph") {
            st.viewMode = "graph";
            syncModeButtons();
            loadGraph("macro");
          }
        } else if (k === "r" || k === "R") {
          resetCamera();
        } else if (k === " ") {
          ev.preventDefault();
          if (els.timeline && !els.timeline.hidden) toggleTimelinePlayback();
          else {
            st.motionEnabled = !st.motionEnabled;
            syncControlButtons();
            markDirty();
          }
        } else if (k === "l" || k === "L") {
          els.edgesBtn && els.edgesBtn.click();
        } else if (k === "f" || k === "F") {
          if (st.selected && st.selected.kind === "memory" && st.vectorData) {
            const cols = st.vectorData.columns;
            flyToWorld(cols.x[st.selected.index], cols.y[st.selected.index], 3.2, { drawerOffset: true });
          } else if (st.selected && st.selected.kind === "node" && st.selected.data) {
            flyToWorld(st.selected.data.x || 0, st.selected.data.y || 0, 2.6, { drawerOffset: true });
          }
        } else if (k === "i" || k === "I") {
          toggleIndex();
        } else if (k === "h" || k === "H") {
          st.immersive = !st.immersive;
          syncControlButtons();
        } else if (k === "?") {
          els.shortcuts.hidden = !els.shortcuts.hidden;
        } else if (k === "[" && st.tlMonths.length) {
          st.tlEndIdx = Math.max(st.tlStartIdx, st.tlEndIdx - 1);
          applyTimelineRange();
        } else if (k === "]" && st.tlMonths.length) {
          st.tlEndIdx = Math.min(st.tlMonths.length - 1, st.tlEndIdx + 1);
          applyTimelineRange();
        }
      }, true);

      // Theme, palette, cinema mode, resize, and visibility listeners
      const refreshTokens = () => {
        st.tokens = readThemeTokens(undefined, st.stageTheme);
        if (st.renderer3d && typeof st.renderer3d.setTokens === "function") {
          st.renderer3d.setTokens(st.tokens, st.stageTheme);
        }
        renderInteractiveLegend();
        markDirty();
      };
      on(window, "mc:theme", refreshTokens);
      on(window, "mc:palette", refreshTokens);
      on(window, "mc:mode", refreshTokens);
      on(window, "resize", resizeCanvases);
      on(document, "visibilitychange", () => {
        if (!document.hidden) markDirty();
      });

      if (typeof MutationObserver === "function") {
        const obs = new MutationObserver(refreshTokens);
        obs.observe(document.documentElement, {
          attributes: true,
          attributeFilter: ["data-theme", "data-palette", "data-ui-mode"],
        });
        cleanupFns.push(() => obs.disconnect());
      }
    }

    function toggleTimelinePlayback() {
      if (!st.tlMonths.length) return;
      st.tlPlaying = !st.tlPlaying;
      if (st.tlPlaying && st.tlEndIdx >= st.tlMonths.length - 1) {
        st.tlEndIdx = st.tlStartIdx;
        applyTimelineRange();
      }
      st.tlLastStepMs = performance.now();
      if (els.tlPlay) els.tlPlay.textContent = st.tlPlaying ? "⏸" : "▶";
      markDirty();
    }

    /* ---------- Lifecycle: Parallel Instant Boot & Strict Dispose ---------- */
    async function boot() {
      if (typeof document !== "undefined" && document.body) {
        document.body.classList.add("is-atlas-active");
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

      if (st.viewMode === "graph") {
        await loadGraph("macro");
      } else {
        await loadVectorSpace();
      }
      if (st.dimMode === "3d") {
        await switchDimension("3d");
      }
      const focusAction = String(opts.focusAction || "").trim().toLowerCase();
      if (focusAction === "probe" && els.probeInput) {
        try { els.probeInput.focus({ preventScroll: true }); } catch (_) { els.probeInput.focus(); }
      } else if (focusAction === "timeline" && st.viewMode === "vector" && els.timeline && els.timeline.hidden && els.timelineToggle) {
        els.timelineToggle.click();
      } else if (focusAction === "postcard") {
        openPostcardStudio();
      }
      await overviewTask;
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
      st.baseCanvas = null;
      st.baseCtx = null;
      st.spriteCache.clear();
      window.clearTimeout(st.hoverDwellTimer);
      st.hoverDwellTimer = 0;
      if (st.renderer3d && typeof st.renderer3d.dispose === "function") {
        st.renderer3d.dispose();
        st.renderer3d = null;
      }
      const drawer = typeof document !== "undefined" ? document.getElementById("drawer") : null;
      if (drawer) {
        drawer.classList.remove("is-atlas-peek", "is-atlas-inspector");
        delete drawer.dataset.atlasStage;
      }
      if (typeof document !== "undefined" && document.body) {
        document.body.classList.remove("is-atlas-active");
      }
      while (cleanupFns.length) {
        const fn = cleanupFns.pop();
        try { fn(); } catch (_) { /* ignore */ }
      }
    }

    boot();

    return {
      dispose,
      focusMemory: (memoryId) => {
        const idx = st.vectorIdToIdx.get(memoryId);
        if (idx !== undefined) selectMemoryByIdx(idx);
        else {
          st.pendingFocus.memoryId = memoryId;
          loadVectorSpace();
        }
      },
      focusPerson: (personId) => openEgoSubgraph({ person_id: personId, hops: 2, label: personId }),
      runProbe: (queryText) => runSemanticProbe(queryText),
      getState: () => st,
    };
  }

  const MemoryAtlasView = {
    render: renderAtlasMarkup,
    mount: createController,
    SpatialGrid,
    computeVisibleMask,
    buildExportSubgraph,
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
    fitSingleRowLegendItems,
    openDenseClusterCoords,
    drawNebulaWash2D,
    truncateAtlasLabel,
    translateMemoryType,
    readThemeTokens,
    AtlasIdbCache,
    SESSION_CACHE,
    clearAllAtlasClientCaches,
    createLatestRequestGuard,
  };

  root.MemoryAtlasView = MemoryAtlasView;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = MemoryAtlasView;
  }
})(typeof window !== "undefined" ? window : globalThis);

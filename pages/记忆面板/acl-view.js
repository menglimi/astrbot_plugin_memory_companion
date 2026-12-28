/* ============================================================
   记忆面板 · 权限拓扑视图模块（SETTINGS · ACL）
   双视角设计：
     1) 「按窗口配置 · 场景视图（默认，推荐萌新）」
     2) 「全局矩阵 · 连通性自检器（高级拓扑）」
   纯依赖注入（通过 host 传入 API 与基础组件），同时兼容浏览器与 Node 单测。
   ============================================================ */
(function (root, factory) {
  const globalRoot = root || (typeof window !== "undefined" ? window : typeof globalThis !== "undefined" ? globalThis : null);
  const api = factory(globalRoot);
  if (typeof module === "object" && module && typeof module.exports === "object") {
    module.exports = api;
  }
  if (globalRoot) {
    globalRoot.MemoryAclView = api;
  }
})(typeof window !== "undefined" ? window : typeof globalThis !== "undefined" ? globalThis : null, function (root) {
  "use strict";

  const SCOPE_SWITCHES = [
    ["private_capture_enabled", "私聊捕获"],
    ["group_capture_enabled", "群聊捕获"],
    ["private_recall_enabled", "私聊召回"],
    ["group_recall_enabled", "群聊召回"],
    ["private_topology_enabled", "私聊参与拓扑"],
    ["group_topology_enabled", "群聊参与拓扑"],
  ];

  const MODE_LABELS = {
    whitelist: "默认隔离（白名单：只读/只传显式允许的）",
    blacklist: "默认开放（黑名单：除显式拒绝外互通）",
  };

  const MODE_SHORT = {
    whitelist: "白名单（默认隔离）",
    blacklist: "黑名单（默认开放）",
  };

  const MATRIX_PAGE_SIZE = 12;

  /* ------------------------------------------------------------
     纯函数数据层（零 DOM 依赖，可独立单测）
     ------------------------------------------------------------ */
  function compact(value, fallback) {
    const text = String(value ?? "").trim();
    return text || (fallback === undefined ? "" : fallback);
  }

  function escHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function clipText(value, max) {
    const text = compact(value);
    if (!text) return "-";
    return text.length > max ? text.slice(0, max).trimEnd() + "…" : text;
  }

  function shortIdText(value) {
    const text = compact(value);
    if (!text) return "-";
    if (text.length <= 16) return text;
    return text.slice(0, 8) + "…" + text.slice(-4);
  }

  function winKey(scope, id) {
    return compact(scope).toLowerCase() + ":" + compact(id);
  }

  function parseWinKey(key) {
    const text = compact(key);
    const idx = text.indexOf(":");
    if (idx <= 0) return { scope: "", id: "" };
    return { scope: text.slice(0, idx), id: text.slice(idx + 1) };
  }

  function cleanFallbackName(value) {
    let text = compact(value);
    if (!text) return "";
    text = text.replace(
      /\s+(?:Avatar|Owner\s*ID|Admin\s*IDs?|Member\s*Count|Max\s*Member\s*Count|Description)\s*[:：].*$/i,
      ""
    );
    text = text.replace(/^(?:Group\s*ID|Group\s*Name|Name|User\s*ID|User\s*Name|Nick(?:name)?|QQ)\s*[:：]\s*/i, "");
    text = text.replace(/^\d{4,}\s+(?:Group\s*)?Name\s*[:：]\s*/i, "");
    return text.trim();
  }

  function isLegacyUuidWindow(win) {
    if (!win) return false;
    const id = compact(win.id);
    return /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(id);
  }

  function isWebchatWindow(win) {
    if (!win) return false;
    if (compact(win.scope).toLowerCase() !== "private") return false;
    const id = compact(win.id).toLowerCase();
    const sess = compact(win.sample_session_id).toLowerCase();
    if (
      id.indexOf("bot_personal:") === 0 ||
      id.indexOf("private_companion") === 0 ||
      id.indexOf("together_companion") === 0 ||
      sess.indexOf("bot_personal:") === 0 ||
      sess.indexOf("private_companion") === 0 ||
      sess.indexOf("together_companion") === 0
    ) {
      return false;
    }
    return (
      compact(win.target_kind).toLowerCase() === "webchat" ||
      id.indexOf("webchat!") >= 0 ||
      id.indexOf("webchat:") === 0 ||
      sess.indexOf("webchat:") === 0 ||
      sess.indexOf("webchat!") >= 0
    );
  }

  function parseWebchatUserAndCid(win) {
    const candidates = [compact(win && win.id), compact(win && win.sample_session_id)];
    for (let i = 0; i < candidates.length; i += 1) {
      const text = candidates[i];
      if (!text) continue;
      const idx = text.toLowerCase().indexOf("webchat!");
      if (idx >= 0) {
        const parts = text.slice(idx + 8).split("!");
        const user = compact(parts[0]);
        const cid = compact(parts[1]);
        if (user) return { user, cid };
      }
    }
    const id = compact(win && win.id);
    return { user: id && id.toLowerCase().indexOf("webchat:") !== 0 ? id : "", cid: "" };
  }

  function formatPromotedWebchatName(win, disambiguate) {
    const id = compact(win && win.id);
    const direct = compact(win && win.display_name);
    if (direct && direct !== id && direct.toLowerCase().indexOf("webchat!") !== 0 && direct.indexOf("网页对话 · ") !== 0) {
      return direct;
    }
    const parsed = parseWebchatUserAndCid(win);
    const cleaned = cleanFallbackName(win && win.label) || cleanFallbackName(win && win.target_name);
    const baseUser = (cleaned && cleaned !== id && cleaned.toLowerCase().indexOf("webchat!") !== 0) ? cleaned : parsed.user;
    if (baseUser) {
      if (baseUser.indexOf("WebChat · ") === 0) return baseUser;
      if (disambiguate && parsed.cid) return "WebChat · " + baseUser + " (" + parsed.cid.slice(0, 6) + ")";
      return "WebChat · " + baseUser;
    }
    return id ? "WebChat · " + id.slice(0, 8) : "WebChat";
  }

  function hasExternalRealWindows(windows) {
    return (Array.isArray(windows) ? windows : []).some((win) => {
      if (!win) return false;
      const id = compact(win.id).toLowerCase();
      const sess = compact(win.sample_session_id).toLowerCase();
      const rawCat = compact(win.window_category).toLowerCase();
      if (
        rawCat === "bot_personal_archive" ||
        rawCat === "companion_bridge" ||
        id.indexOf("bot_personal:") === 0 ||
        id.indexOf("private_companion") === 0 ||
        id.indexOf("together_companion") === 0 ||
        sess.indexOf("bot_personal:") === 0 ||
        sess.indexOf("private_companion") === 0 ||
        sess.indexOf("together_companion") === 0
      ) {
        return false;
      }
      if (isWebchatWindow(win) || isLegacyUuidWindow(win)) return false;
      if (typeof win.is_system === "boolean") return !win.is_system;
      return true;
    });
  }

  function windowDisplayName(win) {
    if (!win) return "未命名窗口";
    const direct = compact(win.display_name);
    if (direct) return direct;
    if (isWebchatWindow(win) && !isSystemWindow(win)) {
      return formatPromotedWebchatName(win, false);
    }
    const cleaned = cleanFallbackName(win.label) || cleanFallbackName(win.target_name);
    if (cleaned) return cleaned;
    return compact(win.id) || "未命名窗口";
  }

  function inferWindowCategory(win) {
    if (!win) return "";
    const cat = compact(win.window_category);
    if (cat) return cat;
    const id = compact(win.id).toLowerCase();
    const sess = compact(win.sample_session_id).toLowerCase();
    if (id.indexOf("bot_personal:") === 0 || sess.indexOf("bot_personal:") === 0) {
      return "bot_personal_archive";
    }
    if (
      id.indexOf("private_companion") === 0 ||
      id.indexOf("together_companion") === 0 ||
      sess.indexOf("private_companion") === 0 ||
      sess.indexOf("together_companion") === 0
    ) {
      return "companion_bridge";
    }
    if (
      id.indexOf("webchat!") === 0 ||
      id.indexOf("webchat:") === 0 ||
      sess.indexOf("webchat:") === 0 ||
      sess.indexOf("webchat!") >= 0
    ) {
      return "webchat_ephemeral";
    }
    const scope = compact(win.scope).toLowerCase();
    return scope === "group" ? "group" : "private";
  }

  function windowCategoryMeta(win) {
    const cat = inferWindowCategory(win);
    const scope = compact(win && win.scope).toLowerCase();
    if (cat === "bot_personal_archive") {
      return { label: "角色归档·只读", shortTag: "归档", tone: "personal", dotColor: "var(--c-personal)" };
    }
    if (cat === "companion_bridge") {
      return { label: "外部联动", shortTag: "联动", tone: "external", dotColor: "var(--c-external)" };
    }
    if (cat === "webchat_ephemeral") {
      return { label: "网页临时会话", shortTag: "网页", tone: "", dotColor: "var(--text-3)" };
    }
    if (cat === "group" || scope === "group") {
      return { label: "群聊", shortTag: "群", tone: "group", dotColor: "var(--c-group)" };
    }
    if (cat === "private" || scope === "private") {
      return { label: "私聊", shortTag: "私", tone: "private", dotColor: "var(--c-private)" };
    }
    return { label: scope || "窗口", shortTag: "窗", tone: "", dotColor: "var(--text-3)" };
  }

  function isSystemWindow(win) {
    if (!win) return false;
    if (typeof win.is_system === "boolean") return win.is_system;
    const cat = inferWindowCategory(win);
    return cat === "bot_personal_archive" || cat === "companion_bridge" || cat === "webchat_ephemeral";
  }

  function partitionWindows(windows, rules) {
    const list = Array.isArray(windows) ? windows.slice() : [];
    const ruleList = Array.isArray(rules) ? rules : [];
    const outDeg = {};
    const inDeg = {};
    ruleList.forEach((rule) => {
      const ok = winKey(rule.owner_scope, rule.owner_id);
      const rk = winKey(rule.reader_scope, rule.reader_id);
      outDeg[ok] = (outDeg[ok] || 0) + 1;
      inDeg[rk] = (inDeg[rk] || 0) + 1;
    });

    const sortByActivity = (a, b) => {
      const mc = (Number(b.memory_count) || 0) - (Number(a.memory_count) || 0);
      if (mc !== 0) return mc;
      return windowDisplayName(a).localeCompare(windowDisplayName(b), "zh-CN");
    };

    const realWindows = [];
    const systemWindows = [];
    const byKey = {};
    let systemRuleCount = 0;
    const externalExists = hasExternalRealWindows(list);
    const allowedWebchatKeys = {};
    ruleList.forEach((rule) => {
      if (rule && rule.enabled !== false && compact(rule.effect).toLowerCase() === "allow") {
        if (compact(rule.owner_scope).toLowerCase() === "private" && compact(rule.owner_id)) {
          allowedWebchatKeys[winKey("private", rule.owner_id)] = true;
        }
        if (compact(rule.reader_scope).toLowerCase() === "private" && compact(rule.reader_id)) {
          allowedWebchatKeys[winKey("private", rule.reader_id)] = true;
        }
      }
    });

    const promotedWebchatUserCounts = {};
    const resolvedItems = list.map((win) => {
      const key = winKey(win.scope, win.id);
      if (!isWebchatWindow(win)) {
        return { key, win, promotedWebchat: false, sys: isSystemWindow(win), webUserKey: "" };
      }
      const explicitBound =
        win.webchat_bound === true ||
        (typeof win.is_system === "boolean" && win.is_system === false) ||
        (compact(win.window_category).toLowerCase() === "private" && win.is_system !== true) ||
        (typeof win.is_system !== "boolean" && (win.has_custom_policy === true || Boolean(allowedWebchatKeys[key])));
      const isActive = win.memory_count === undefined ? true : Number(win.memory_count) > 0;
      const shouldPromote = externalExists ? explicitBound : (explicitBound || isActive);
      const webUserKey = shouldPromote ? parseWebchatUserAndCid(win).user.toLowerCase() : "";
      if (shouldPromote && webUserKey) {
        promotedWebchatUserCounts[webUserKey] = (promotedWebchatUserCounts[webUserKey] || 0) + 1;
      }
      return { key, win, promotedWebchat: shouldPromote, sys: !shouldPromote, webUserKey };
    });

    resolvedItems.forEach((entry) => {
      let item = entry.win;
      if (entry.promotedWebchat) {
        const disambiguate = Boolean(entry.webUserKey && promotedWebchatUserCounts[entry.webUserKey] > 1);
        item = Object.assign({}, item, {
          window_category: "private",
          is_system: false,
          display_name: formatPromotedWebchatName(item, disambiguate),
        });
      }
      byKey[entry.key] = item;
      if (entry.sys) {
        systemWindows.push(item);
        systemRuleCount += (outDeg[entry.key] || 0) + (inDeg[entry.key] || 0);
      } else {
        realWindows.push(item);
      }
    });

    realWindows.sort(sortByActivity);
    systemWindows.sort((a, b) => {
      const ka = winKey(a.scope, a.id);
      const kb = winKey(b.scope, b.id);
      const ra = (outDeg[ka] || 0) + (inDeg[ka] || 0);
      const rb = (outDeg[kb] || 0) + (inDeg[kb] || 0);
      if (rb !== ra) return rb - ra;
      return sortByActivity(a, b);
    });

    const realGroups = realWindows.filter((w) => compact(w.scope) === "group");
    const realPrivates = realWindows.filter((w) => compact(w.scope) === "private");
    const webchatWindows = systemWindows.filter((w) => inferWindowCategory(w) === "webchat_ephemeral");
    const nonWebchatSystem = systemWindows.filter((w) => inferWindowCategory(w) !== "webchat_ephemeral");

    return {
      allWindows: realWindows.concat(systemWindows),
      realWindows,
      realGroups,
      realPrivates,
      systemWindows,
      nonWebchatSystem,
      webchatWindows,
      systemRuleCount,
      byKey,
      outDeg,
      inDeg,
    };
  }

  function indexEffectivePairs(effectivePairs) {
    const map = {};
    (Array.isArray(effectivePairs) ? effectivePairs : []).forEach((item) => {
      const k = winKey(item.owner_scope, item.owner_id) + ">" + winKey(item.reader_scope, item.reader_id);
      map[k] = item;
    });
    return map;
  }

  function indexRules(rules) {
    const map = {};
    (Array.isArray(rules) ? rules : []).forEach((rule) => {
      const k = winKey(rule.owner_scope, rule.owner_id) + ">" + winKey(rule.reader_scope, rule.reader_id);
      map[k] = rule;
    });
    return map;
  }

  function indexPolicies(policies) {
    const map = {};
    (Array.isArray(policies) ? policies : []).forEach((pol) => {
      map[winKey(pol.window_scope, pol.window_id)] = pol;
    });
    return map;
  }

  function valueToTriState(value) {
    if (value === true) return "on";
    if (value === false) return "off";
    return "inherit";
  }

  function triStateToValue(stateStr) {
    if (stateStr === "on") return true;
    if (stateStr === "off") return false;
    return null;
  }

  function effectiveBadgeMeta(verdict, ownerScope, readerScope) {
    const st = compact(verdict && verdict.effective_state);
    const isP2G = ownerScope === "private" && readerScope === "group";
    const isG2G = ownerScope === "group" && readerScope === "group";
    if (st === "explicit_allow_redundant") {
      return {
        text: "实际可读 · 显式允许（冗余）",
        shortText: "可读（冗余规则）",
        tone: "warn",
        rowClass: "is-readable",
      };
    }
    if (st === "explicit_allow") {
      return {
        text: isP2G
          ? "有条件可读 · 仅限本人相关"
          : isG2G
          ? "完整可读 · 已开启跨群共享"
          : "实际可读 · 显式允许",
        shortText: isP2G ? "仅本人可读" : isG2G ? "已开启共享" : "显式允许",
        tone: isP2G ? "accent" : "ok",
        rowClass: "is-readable",
      };
    }
    if (st === "implicit_allow") {
      const code = compact(verdict && verdict.reason_code);
      if (isG2G && code !== "group_public_allowed_in_private") {
        return {
          text: "仅随人可读 · 完整共享需允许",
          shortText: "仅随人可读",
          tone: "accent",
          rowClass: "is-readable",
        };
      }
      const why = code === "group_public_allowed_in_private" ? "全局私聊可见群" : "群间默认互通";
      return {
        text: "实际可读 · " + why,
        shortText: why,
        tone: "ok",
        rowClass: "is-readable",
      };
    }
    if (st === "explicit_deny") {
      return {
        text: "实际不可读 · 显式拒绝",
        shortText: "显式拒绝",
        tone: "danger",
        rowClass: "is-denied",
      };
    }
    if (st === "blocked_topology") {
      return {
        text: "实际不可读 · 开关已关闭",
        shortText: "总开关关闭",
        tone: "warn",
        rowClass: "is-isolated",
      };
    }
    if (st === "non_recallable") {
      return {
        text: "内部归档 · 不参与跨窗召回",
        shortText: "内部归档",
        tone: "",
        rowClass: "is-isolated",
      };
    }
    if (st === "self") {
      return { text: "同窗口自身", shortText: "自身", tone: "", rowClass: "is-readable" };
    }
    const guard = compact(verdict && verdict.reason_code) === "acl_privacy_guard_requires_allow";
    return {
      text: guard ? "实际不可读 · 隐私护栏拦截" : "实际不可读 · 默认隔离",
      shortText: guard ? "隐私护栏" : "默认隔离",
      tone: "",
      rowClass: "is-isolated",
    };
  }

  /**
   * Build a backend POST /acl/batch payload for any of the 5 beginner presets.
   * Pure & deterministic: always preserves existing tri-state capture/recall overrides.
   */
  function buildPresetPlan(presetId, params) {
    const data = (params && params.data) || {};
    const rules = Array.isArray(data.rules) ? data.rules : [];
    const policies = indexPolicies(data.policies);
    const vis = data.visibility_defaults || {};
    const part = partitionWindows(data.windows, rules);
    const upsert_rules = [];
    const delete_rule_ids = [];
    const upsert_policies = [];
    const delete_policies = [];

    const keepTriState = (scope, id) => {
      const existing = policies[winKey(scope, id)];
      return {
        capture_enabled: existing && existing.capture_enabled !== undefined ? existing.capture_enabled : null,
        recall_enabled: existing && existing.recall_enabled !== undefined ? existing.recall_enabled : null,
      };
    };

    if (presetId === "cleanup_redundant") {
      const ids = Array.isArray(data.diagnostics && data.diagnostics.redundant_rule_ids)
        ? data.diagnostics.redundant_rule_ids
        : [];
      ids.forEach((id) => {
        if (compact(id)) delete_rule_ids.push(compact(id));
      });
      return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
    }

    if (presetId === "isolate_window") {
      const target = params && params.target;
      if (!target) return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
      const tScope = compact(target.scope);
      const tId = compact(target.id);
      const tKey = winKey(tScope, tId);
      const tri = keepTriState(tScope, tId);
      upsert_policies.push({
        window_scope: tScope,
        window_id: tId,
        read_mode: "whitelist",
        share_mode: "whitelist",
        capture_enabled: tri.capture_enabled,
        recall_enabled: tri.recall_enabled,
      });
      rules.forEach((rule) => {
        const ok = winKey(rule.owner_scope, rule.owner_id);
        const rk = winKey(rule.reader_scope, rule.reader_id);
        if ((ok === tKey || rk === tKey) && compact(rule.effect) !== "deny" && compact(rule.id)) {
          delete_rule_ids.push(compact(rule.id));
        }
      });
      if (tScope === "group" && vis.allow_group_public_in_private && params.blockPrivate !== false) {
        part.realPrivates.forEach((priv) => {
          upsert_rules.push({
            owner_scope: "group",
            owner_id: tId,
            reader_scope: "private",
            reader_id: compact(priv.id),
            effect: "deny",
            enabled: true,
          });
        });
      }
      return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
    }

    if (presetId === "group_circle") {
      const selectedKeys = Array.isArray(params && params.memberKeys) ? params.memberKeys : [];
      const memberSet = new Set(selectedKeys);
      const members = part.realGroups.filter((g) => memberSet.has(winKey(g.scope, g.id)));
      members.forEach((g) => {
        const tri = keepTriState(g.scope, g.id);
        upsert_policies.push({
          window_scope: "group",
          window_id: compact(g.id),
          read_mode: "whitelist",
          share_mode: "whitelist",
          capture_enabled: tri.capture_enabled,
          recall_enabled: tri.recall_enabled,
        });
      });
      // Pairwise allow within circle
      for (let i = 0; i < members.length; i += 1) {
        for (let j = 0; j < members.length; j += 1) {
          if (i === j) continue;
          upsert_rules.push({
            owner_scope: "group",
            owner_id: compact(members[i].id),
            reader_scope: "group",
            reader_id: compact(members[j].id),
            effect: "allow",
            enabled: true,
          });
        }
      }
      // Remove any explicit allow rules crossing the circle boundary to/from other groups
      rules.forEach((rule) => {
        if (compact(rule.owner_scope) !== "group" || compact(rule.reader_scope) !== "group") return;
        const ok = winKey(rule.owner_scope, rule.owner_id);
        const rk = winKey(rule.reader_scope, rule.reader_id);
        const inO = memberSet.has(ok);
        const inR = memberSet.has(rk);
        if (inO !== inR && compact(rule.effect) !== "deny" && compact(rule.id)) {
          delete_rule_ids.push(compact(rule.id));
        }
      });
      return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
    }

    if (presetId === "private_read_groups") {
      const priv = params && params.target;
      const allowKeys = new Set(Array.isArray(params && params.groupKeys) ? params.groupKeys : []);
      if (!priv || compact(priv.scope) !== "private") {
        return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
      }
      const pId = compact(priv.id);
      const ruleMap = indexRules(rules);
      part.realGroups.forEach((grp) => {
        const gKey = winKey("group", grp.id);
        const wantRead = allowKeys.has(gKey);
        const existing = ruleMap[gKey + ">" + winKey("private", pId)];
        if (vis.allow_group_public_in_private) {
          if (wantRead) {
            if (existing && compact(existing.id)) delete_rule_ids.push(compact(existing.id));
          } else {
            upsert_rules.push({
              owner_scope: "group",
              owner_id: compact(grp.id),
              reader_scope: "private",
              reader_id: pId,
              effect: "deny",
              enabled: true,
            });
          }
        } else {
          if (wantRead) {
            upsert_rules.push({
              owner_scope: "group",
              owner_id: compact(grp.id),
              reader_scope: "private",
              reader_id: pId,
              effect: "allow",
              enabled: true,
            });
          } else if (existing && compact(existing.effect) !== "deny" && compact(existing.id)) {
            delete_rule_ids.push(compact(existing.id));
          }
        }
      });
      return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
    }

    if (presetId === "private_to_groups") {
      const priv = params && params.target;
      const allowKeys = new Set(Array.isArray(params && params.groupKeys) ? params.groupKeys : []);
      if (!priv || compact(priv.scope) !== "private") {
        return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
      }
      const pId = compact(priv.id);
      const ruleMap = indexRules(rules);
      part.realGroups.forEach((grp) => {
        const gKey = winKey("group", grp.id);
        const wantShare = allowKeys.has(gKey);
        const existing = ruleMap[winKey("private", pId) + ">" + gKey];
        if (wantShare) {
          upsert_rules.push({
            owner_scope: "private",
            owner_id: pId,
            reader_scope: "group",
            reader_id: compact(grp.id),
            effect: "allow",
            enabled: true,
          });
        } else if (existing && compact(existing.effect) !== "deny" && compact(existing.id)) {
          delete_rule_ids.push(compact(existing.id));
        }
      });
      return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
    }

    if (presetId === "unisolate_window") {
      const target = params && params.target;
      if (!target) return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
      const tScope = compact(target.scope);
      const tId = compact(target.id);
      const tKey = winKey(tScope, tId);
      const existingPol = policies[tKey];
      const defaultMode = tScope === "group" ? "blacklist" : "whitelist";
      if (existingPol) {
        const tri = keepTriState(tScope, tId);
        if (tri.capture_enabled === null && tri.recall_enabled === null) {
          delete_policies.push({ window_scope: tScope, window_id: tId });
        } else {
          upsert_policies.push({
            window_scope: tScope,
            window_id: tId,
            read_mode: defaultMode,
            share_mode: defaultMode,
            capture_enabled: tri.capture_enabled,
            recall_enabled: tri.recall_enabled,
          });
        }
      }
      rules.forEach((rule) => {
        const ok = winKey(rule.owner_scope, rule.owner_id);
        const rk = winKey(rule.reader_scope, rule.reader_id);
        if ((ok === tKey || rk === tKey) && compact(rule.effect) === "deny" && compact(rule.id)) {
          delete_rule_ids.push(compact(rule.id));
        }
      });
      return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
    }

    if (presetId === "global_groups_all_open") {
      const keepIsolated = Boolean(params && params.keepIsolated);
      const keptIsolatedKeys = new Set();
      part.realGroups.forEach((grp) => {
        const gKey = winKey("group", grp.id);
        const pol = policies[gKey];
        const isWhitelisted = Boolean(pol && compact(pol.read_mode) === "whitelist" && compact(pol.share_mode) === "whitelist");
        if (keepIsolated && isWhitelisted) {
          keptIsolatedKeys.add(gKey);
          return;
        }
        if (pol && (compact(pol.read_mode) !== "blacklist" || compact(pol.share_mode) !== "blacklist")) {
          const tri = keepTriState("group", grp.id);
          if (tri.capture_enabled === null && tri.recall_enabled === null) {
            delete_policies.push({ window_scope: "group", window_id: compact(grp.id) });
          } else {
            upsert_policies.push({
              window_scope: "group",
              window_id: compact(grp.id),
              read_mode: "blacklist",
              share_mode: "blacklist",
              capture_enabled: tri.capture_enabled,
              recall_enabled: tri.recall_enabled,
            });
          }
        }
      });
      const realGroupKeySet = new Set(part.realGroups.map((g) => winKey("group", g.id)));
      const openGroups = part.realGroups.filter((g) => !keptIsolatedKeys.has(winKey("group", g.id)));
      const ruleMap = indexRules(rules);
      rules.forEach((rule) => {
        if (compact(rule.owner_scope) !== "group" || compact(rule.reader_scope) !== "group") return;
        const ok = winKey("group", rule.owner_id);
        const rk = winKey("group", rule.reader_id);
        if (!realGroupKeySet.has(ok) || !realGroupKeySet.has(rk)) return;
        if (keptIsolatedKeys.has(ok) || keptIsolatedKeys.has(rk)) return;
        if (compact(rule.effect) === "deny" && compact(rule.id)) {
          delete_rule_ids.push(compact(rule.id));
        }
      });
      for (let i = 0; i < openGroups.length; i += 1) {
        for (let j = 0; j < openGroups.length; j += 1) {
          if (i === j) continue;
          const oid = compact(openGroups[i].id);
          const rid = compact(openGroups[j].id);
          const existing = ruleMap[winKey("group", oid) + ">" + winKey("group", rid)];
          if (!existing || compact(existing.effect) !== "allow") {
            upsert_rules.push({
              owner_scope: "group",
              owner_id: oid,
              reader_scope: "group",
              reader_id: rid,
              effect: "allow",
              enabled: true,
            });
          }
        }
      }
      return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
    }

    if (presetId === "global_groups_all_isolated") {
      part.realGroups.forEach((grp) => {
        const gKey = winKey("group", grp.id);
        const pol = policies[gKey];
        if (!pol || compact(pol.read_mode) !== "whitelist" || compact(pol.share_mode) !== "whitelist") {
          const tri = keepTriState("group", grp.id);
          upsert_policies.push({
            window_scope: "group",
            window_id: compact(grp.id),
            read_mode: "whitelist",
            share_mode: "whitelist",
            capture_enabled: tri.capture_enabled,
            recall_enabled: tri.recall_enabled,
          });
        }
      });
      const realGroupKeySet = new Set(part.realGroups.map((g) => winKey("group", g.id)));
      rules.forEach((rule) => {
        if (compact(rule.owner_scope) !== "group" || compact(rule.reader_scope) !== "group") return;
        const ok = winKey("group", rule.owner_id);
        const rk = winKey("group", rule.reader_id);
        if (!realGroupKeySet.has(ok) || !realGroupKeySet.has(rk)) return;
        if (compact(rule.effect) !== "deny" && compact(rule.id)) {
          delete_rule_ids.push(compact(rule.id));
        }
      });
      return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
    }

    if (presetId === "global_private_read_all_groups" || presetId === "global_private_read_no_groups") {
      const wantRead = presetId === "global_private_read_all_groups";
      const ruleMap = indexRules(rules);
      part.realPrivates.forEach((priv) => {
        const pId = compact(priv.id);
        const pKey = winKey("private", pId);
        part.realGroups.forEach((grp) => {
          const gId = compact(grp.id);
          const gKey = winKey("group", gId);
          const existing = ruleMap[gKey + ">" + pKey];
          if (vis.allow_group_public_in_private) {
            if (wantRead) {
              if (existing && compact(existing.effect) === "deny" && compact(existing.id)) {
                delete_rule_ids.push(compact(existing.id));
              }
            } else if (!existing || compact(existing.effect) !== "deny") {
              upsert_rules.push({
                owner_scope: "group",
                owner_id: gId,
                reader_scope: "private",
                reader_id: pId,
                effect: "deny",
                enabled: true,
              });
            }
          } else {
            if (wantRead) {
              if (!existing || compact(existing.effect) !== "allow") {
                upsert_rules.push({
                  owner_scope: "group",
                  owner_id: gId,
                  reader_scope: "private",
                  reader_id: pId,
                  effect: "allow",
                  enabled: true,
                });
              }
            } else if (existing && compact(existing.effect) !== "deny" && compact(existing.id)) {
              delete_rule_ids.push(compact(existing.id));
            }
          }
        });
      });
      return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
    }

    if (presetId === "global_private_pick_groups") {
      const allowKeys = new Set(Array.isArray(params && params.groupKeys) ? params.groupKeys : []);
      const pickedPrivs = Array.isArray(params && params.privateKeys) && params.privateKeys.length
        ? part.realPrivates.filter((p) => params.privateKeys.indexOf(winKey("private", p.id)) >= 0)
        : part.realPrivates;
      const ruleMap = indexRules(rules);
      pickedPrivs.forEach((priv) => {
        const pId = compact(priv.id);
        const pKey = winKey("private", pId);
        part.realGroups.forEach((grp) => {
          const gId = compact(grp.id);
          const gKey = winKey("group", gId);
          const wantRead = allowKeys.has(gKey);
          const existing = ruleMap[gKey + ">" + pKey];
          if (vis.allow_group_public_in_private) {
            if (wantRead) {
              if (existing && compact(existing.id)) delete_rule_ids.push(compact(existing.id));
            } else if (!existing || compact(existing.effect) !== "deny") {
              upsert_rules.push({
                owner_scope: "group",
                owner_id: gId,
                reader_scope: "private",
                reader_id: pId,
                effect: "deny",
                enabled: true,
              });
            }
          } else {
            if (wantRead) {
              if (!existing || compact(existing.effect) !== "allow") {
                upsert_rules.push({
                  owner_scope: "group",
                  owner_id: gId,
                  reader_scope: "private",
                  reader_id: pId,
                  effect: "allow",
                  enabled: true,
                });
              }
            } else if (existing && compact(existing.effect) !== "deny" && compact(existing.id)) {
              delete_rule_ids.push(compact(existing.id));
            }
          }
        });
      });
      return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
    }

    if (presetId === "global_block_private_to_groups") {
      rules.forEach((rule) => {
        if (compact(rule.owner_scope) === "private" && compact(rule.reader_scope) === "group" && compact(rule.effect) !== "deny" && compact(rule.id)) {
          delete_rule_ids.push(compact(rule.id));
        }
      });
      return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
    }

    if (presetId === "global_pick_private_to_groups") {
      const allowKeys = new Set(Array.isArray(params && params.groupKeys) ? params.groupKeys : []);
      const pickedPrivs = Array.isArray(params && params.privateKeys) && params.privateKeys.length
        ? part.realPrivates.filter((p) => params.privateKeys.indexOf(winKey("private", p.id)) >= 0)
        : part.realPrivates;
      const ruleMap = indexRules(rules);
      pickedPrivs.forEach((priv) => {
        const pId = compact(priv.id);
        const pKey = winKey("private", pId);
        part.realGroups.forEach((grp) => {
          const gId = compact(grp.id);
          const gKey = winKey("group", gId);
          const wantShare = allowKeys.has(gKey);
          const existing = ruleMap[pKey + ">" + gKey];
          if (wantShare) {
            if (!existing || compact(existing.effect) !== "allow") {
              upsert_rules.push({
                owner_scope: "private",
                owner_id: pId,
                reader_scope: "group",
                reader_id: gId,
                effect: "allow",
                enabled: true,
              });
            }
          } else if (existing && compact(existing.effect) !== "deny" && compact(existing.id)) {
            delete_rule_ids.push(compact(existing.id));
          }
        });
      });
      return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
    }

    if (presetId === "global_privates_all_isolated") {
      part.realPrivates.forEach((priv) => {
        const pKey = winKey("private", priv.id);
        const pol = policies[pKey];
        if (pol && (compact(pol.read_mode) !== "whitelist" || compact(pol.share_mode) !== "whitelist")) {
          const tri = keepTriState("private", priv.id);
          if (tri.capture_enabled === null && tri.recall_enabled === null) {
            delete_policies.push({ window_scope: "private", window_id: compact(priv.id) });
          } else {
            upsert_policies.push({
              window_scope: "private",
              window_id: compact(priv.id),
              read_mode: "whitelist",
              share_mode: "whitelist",
              capture_enabled: tri.capture_enabled,
              recall_enabled: tri.recall_enabled,
            });
          }
        }
      });
      const realPrivKeySet = new Set(part.realPrivates.map((p) => winKey("private", p.id)));
      rules.forEach((rule) => {
        if (compact(rule.owner_scope) !== "private" || compact(rule.reader_scope) !== "private") return;
        const ok = winKey("private", rule.owner_id);
        const rk = winKey("private", rule.reader_id);
        if (!realPrivKeySet.has(ok) || !realPrivKeySet.has(rk)) return;
        if (compact(rule.effect) !== "deny" && compact(rule.id)) {
          delete_rule_ids.push(compact(rule.id));
        }
      });
      return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
    }

    if (presetId === "window_bulk_direction") {
      const target = params && params.target;
      const direction = params && params.direction === "out" ? "out" : "in";
      const action = compact(params && params.action);
      const peers = Array.isArray(params && params.peers) ? params.peers : [];
      if (!target || !peers.length || (action !== "allow" && action !== "deny" && action !== "default")) {
        return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
      }
      const tScope = compact(target.scope);
      const tId = compact(target.id);
      const tKey = winKey(tScope, tId);
      const ruleMap = indexRules(rules);
      peers.forEach((peer) => {
        const pScope = compact(peer.scope);
        const pId = compact(peer.id);
        const pKey = winKey(pScope, pId);
        if (!pScope || !pId || pKey === tKey) return;
        const ownerScope = direction === "in" ? pScope : tScope;
        const ownerId = direction === "in" ? pId : tId;
        const readerScope = direction === "in" ? tScope : pScope;
        const readerId = direction === "in" ? tId : pId;
        const pairKey = winKey(ownerScope, ownerId) + ">" + winKey(readerScope, readerId);
        const existing = ruleMap[pairKey];
        if (action === "default") {
          if (existing && compact(existing.id)) delete_rule_ids.push(compact(existing.id));
        } else if (!existing || compact(existing.effect) !== action) {
          upsert_rules.push({
            owner_scope: ownerScope,
            owner_id: ownerId,
            reader_scope: readerScope,
            reader_id: readerId,
            effect: action,
            enabled: true,
          });
        }
      });
      return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
    }

    return { upsert_rules, delete_rule_ids, upsert_policies, delete_policies };
  }

  /* ------------------------------------------------------------
     持久视图状态（单次会话内切 Tab / inPlace 刷新不丢失）
     ------------------------------------------------------------ */
  const uiState = {
    mode: "window", // "window"（默认萌新场景视图）| "matrix"（全局矩阵 + 自检器）
    selected: "",
    query: "",
    scopeFilter: "all", // "all" | "group" | "private" | "ruled"
    systemOpen: false,
    webchatOpen: false,
    diagDismissed: false,
    matrixIncludeSystem: false,
    matrixOnlyRuled: false,
    matrixQuery: "",
    matrixPage: 0,
    checkerReader: "",
    checkerOwner: "",
    checkerResult: null,
    checkerLoading: false,
  };

  const windowSearchIndexCache = typeof WeakMap === "function" ? new WeakMap() : null;
  let lastWindowSearchCacheSig = "";
  let lastWindowSearchCacheIdx = null;

  function setMode(mode) {
    uiState.mode = mode === "matrix" ? "matrix" : "window";
    return uiState.mode;
  }

  function getOrPrepareWindowIndex(windows, engine) {
    if (!Array.isArray(windows) || !windows.length) return null;
    if (windowSearchIndexCache && windowSearchIndexCache.has(windows)) {
      return windowSearchIndexCache.get(windows);
    }
    const firstId = windows[0] ? compact(windows[0].id) : "";
    const lastId = windows[windows.length - 1] ? compact(windows[windows.length - 1].id) : "";
    const sig = windows.length + "|" + firstId + "|" + lastId;
    if (sig === lastWindowSearchCacheSig && lastWindowSearchCacheIdx) {
      return lastWindowSearchCacheIdx;
    }
    const idx = engine.prepare(windows, {
      getTitle: (w) => windowDisplayName(w),
      getDesc: (w) => windowCategoryMeta(w).label + " " + compact(w.target_name),
      getKey: (w) => compact(w.id),
    });
    if (windowSearchIndexCache) windowSearchIndexCache.set(windows, idx);
    lastWindowSearchCacheSig = sig;
    lastWindowSearchCacheIdx = idx;
    return idx;
  }

  function filterWindowsByQuery(windows, query) {
    const q = compact(query).toLowerCase();
    if (!q) return windows;
    const engine = typeof window !== "undefined" ? window.MemorySearchEngine : null;
    if (engine && typeof engine.prepare === "function" && typeof engine.search === "function") {
      try {
        const idx = getOrPrepareWindowIndex(windows, engine);
        const hits = idx ? engine.search(idx, q, { limit: windows.length }) : [];
        if (hits && hits.length) {
          return hits.map((h) => h.item);
        }
      } catch (_) {
        /* 退回子串匹配 */
      }
    }
    return windows.filter((win) => {
      const hay = (windowDisplayName(win) + " " + compact(win.id) + " " + compact(win.target_name)).toLowerCase();
      return hay.indexOf(q) >= 0;
    });
  }

  /* ------------------------------------------------------------
     渲染层
     ------------------------------------------------------------ */
  function renderGlyph(effState) {
    if (effState === "explicit_allow") return '<span class="acl-glyph-solid" aria-hidden="true"></span>';
    if (effState === "explicit_allow_redundant") {
      return '<span class="acl-glyph-solid" aria-hidden="true"></span><i class="acl-redundant-pip" title="冗余规则"></i>';
    }
    if (effState === "implicit_allow") return '<span class="acl-glyph-ring" aria-hidden="true"></span>';
    if (effState === "explicit_deny") return '<span class="acl-glyph-cross" aria-hidden="true">×</span>';
    if (effState === "blocked_topology" || effState === "non_recallable") {
      return '<span class="acl-glyph-lock" aria-hidden="true">🔒</span>';
    }
    if (effState === "self") return "自身";
    return '<span class="acl-glyph-dash" aria-hidden="true"></span>';
  }

  function renderBaselineBar(vis, badgeFn) {
    const g2p = Boolean(vis.allow_group_public_in_private);
    const botSelf = vis.allow_self_timeline_everywhere !== false;
    const aclOn = vis.enable_acl_rules !== false;
    return (
      '<div class="acl-baseline-bar">' +
        '<span class="acl-baseline-title">当前全局默认基线</span>' +
        '<div class="acl-baseline-pills">' +
          badgeFn(
            g2p ? "私聊可读全部群公共记忆：已开启" : "私聊可读群公共记忆：仅显式允许",
            g2p ? "ok" : ""
          ) +
          badgeFn(
            botSelf ? "Bot 自我时间线全局共享：已开启" : "Bot 自我时间线全局共享：已关闭",
            botSelf ? "accent" : ""
          ) +
          badgeFn(
            aclOn ? "卡片权限规则引擎：已开启" : "卡片权限规则引擎：已关闭",
            aclOn ? "ok" : "warn"
          ) +
        "</div>" +
        '<span class="acl-baseline-note">由配置文件 visibility 模块控制（只读展示）</span>' +
      "</div>"
    );
  }

  function computeStrategyPostures(model) {
    const { part, effMap } = model;
    const groups = part.realGroups || [];
    const privates = part.realPrivates || [];

    // 1. Group <-> Group posture
    let g2gTotal = 0;
    let g2gAllowed = 0;
    let g2gExplicitAllowed = 0;
    const isolatedGroups = [];
    groups.forEach((g) => {
      const gk = winKey("group", g.id);
      let anyLink = false;
      groups.forEach((other) => {
        const ok = winKey("group", other.id);
        if (ok === gk) return;
        g2gTotal += 1;
        const vOut = effMap[gk + ">" + ok];
        const vIn = effMap[ok + ">" + gk];
        if (vOut && vOut.effective_allowed) {
          g2gAllowed += 1;
          anyLink = true;
          if (compact(vOut.effective_state) === "explicit_allow" || compact(vOut.effective_state) === "explicit_allow_redundant") {
            g2gExplicitAllowed += 1;
          }
        }
        if (vIn && vIn.effective_allowed) anyLink = true;
      });
      if (groups.length >= 2 && !anyLink) isolatedGroups.push(g);
    });

    // 2. Group -> Private posture
    let g2pTotal = 0;
    let g2pAllowed = 0;
    const blockedG2PGroups = [];
    groups.forEach((g) => {
      const gk = winKey("group", g.id);
      let anyAllowedForGroup = false;
      privates.forEach((p) => {
        const pk = winKey("private", p.id);
        g2pTotal += 1;
        const v = effMap[gk + ">" + pk];
        if (v && v.effective_allowed) {
          g2pAllowed += 1;
          anyAllowedForGroup = true;
        }
      });
      if (privates.length >= 1 && !anyAllowedForGroup) blockedG2PGroups.push(g);
    });

    // 3. Private -> Group posture
    let p2gTotal = 0;
    let p2gAllowed = 0;
    const allowedP2GGroups = [];
    groups.forEach((g) => {
      const gk = winKey("group", g.id);
      let anyPrivAllowed = false;
      privates.forEach((p) => {
        const pk = winKey("private", p.id);
        p2gTotal += 1;
        const v = effMap[pk + ">" + gk];
        if (v && v.effective_allowed) {
          p2gAllowed += 1;
          anyPrivAllowed = true;
        }
      });
      if (anyPrivAllowed) allowedP2GGroups.push(g);
    });

    // 4. Private <-> Private posture
    let p2pTotal = 0;
    let p2pAllowed = 0;
    privates.forEach((a) => {
      const ak = winKey("private", a.id);
      privates.forEach((b) => {
        const bk = winKey("private", b.id);
        if (ak === bk) return;
        p2pTotal += 1;
        const v = effMap[ak + ">" + bk];
        if (v && v.effective_allowed) p2pAllowed += 1;
      });
    });

    return {
      groupCount: groups.length,
      privateCount: privates.length,
      g2gTotal,
      g2gAllowed,
      g2gExplicitAllowed,
      isolatedGroups,
      g2pTotal,
      g2pAllowed,
      blockedG2PGroups,
      p2gTotal,
      p2gAllowed,
      allowedP2GGroups,
      p2pTotal,
      p2pAllowed,
    };
  }

  const SHORT_TERM_DEFAULTS = {
    cross_window_recent_continuity_enabled: true,
    cross_window_recent_minutes: 120,
    cross_window_recent_event_limit: 6,
    cross_window_group_to_private_enabled: true,
    cross_window_group_to_group_enabled: true,
    trusted_group_recent_private_mode: "off",
    trusted_group_recent_private_owner_only: true,
    trusted_group_recent_private_redact: true,
    companion_v2_linked: false,
    companion_v2_handles_model_memory: false,
    companion_v2_dedup_enabled: true,
    companion_v2_dedup_strategy: "standalone",
    roles: {
      companion: "我会永远陪着你 · 负责陪伴在场感、关系推进与多窗关系信号",
      memory: "我会牢牢记住你 · 负责长期记忆沉淀 + 近窗跨窗口短期上下文衔接（按覆盖度协商去重）",
    },
  };

  const TRUSTED_PRIVATE_MODE_LABELS = {
    off: "关闭（最安全）",
    summary_only: "仅安全摘要",
    recent_turns: "近期完整轮次",
  };

  const TRUSTED_OWNER_ONLY_RISK_ZH =
    "关闭后，信任群内其他成员发言时也可能触发你（主人）近期私聊上下文的承接，在多人公开群中存在私聊信息被旁人套出或外泄的风险。仅建议在纯个人测试群或极度信任的亲友小群中关闭。";

  const TRUSTED_REDACT_RISK_ZH =
    "关闭后，私聊中的手机号、身份证号、邮箱或密钥令牌等敏感内容将原样作为短期上下文带入信任群，Bot 回复时可能不慎复述隐私信息。请确认该信任群环境绝对安全后再关闭。";

  function normalizeShortTermContext(raw) {
    const src = raw && typeof raw === "object" ? raw : {};
    const rawMode = compact(src.trusted_group_recent_private_mode || "off").toLowerCase();
    const mode = rawMode === "summary_only" || rawMode === "recent_turns" ? rawMode : "off";
    const rawMins = src.cross_window_recent_minutes;
    const mins = rawMins === "" || rawMins === null || rawMins === undefined ? NaN : Number(rawMins);
    const rawLim = src.cross_window_recent_event_limit;
    const lim = rawLim === "" || rawLim === null || rawLim === undefined ? NaN : Number(rawLim);
    return {
      cross_window_recent_continuity_enabled:
        typeof src.cross_window_recent_continuity_enabled === "boolean"
          ? src.cross_window_recent_continuity_enabled
          : SHORT_TERM_DEFAULTS.cross_window_recent_continuity_enabled,
      cross_window_recent_minutes: Number.isFinite(mins) ? Math.max(0, Math.min(1440, Math.round(mins))) : SHORT_TERM_DEFAULTS.cross_window_recent_minutes,
      cross_window_recent_event_limit: Number.isFinite(lim) ? Math.max(1, Math.min(64, Math.round(lim))) : SHORT_TERM_DEFAULTS.cross_window_recent_event_limit,
      cross_window_group_to_private_enabled:
        typeof src.cross_window_group_to_private_enabled === "boolean"
          ? src.cross_window_group_to_private_enabled
          : SHORT_TERM_DEFAULTS.cross_window_group_to_private_enabled,
      cross_window_group_to_group_enabled:
        typeof src.cross_window_group_to_group_enabled === "boolean"
          ? src.cross_window_group_to_group_enabled
          : SHORT_TERM_DEFAULTS.cross_window_group_to_group_enabled,
      trusted_group_recent_private_mode: mode,
      trusted_group_recent_private_owner_only:
        typeof src.trusted_group_recent_private_owner_only === "boolean"
          ? src.trusted_group_recent_private_owner_only
          : true,
      trusted_group_recent_private_redact:
        typeof src.trusted_group_recent_private_redact === "boolean"
          ? src.trusted_group_recent_private_redact
          : true,
      companion_v2_linked: Boolean(src.companion_v2_linked),
      companion_v2_handles_model_memory: Boolean(src.companion_v2_handles_model_memory),
      companion_v2_dedup_enabled:
        typeof src.companion_v2_dedup_enabled === "boolean" ? src.companion_v2_dedup_enabled : true,
      companion_v2_dedup_strategy: compact(src.companion_v2_dedup_strategy) || "standalone",
      roles:
        src.roles && typeof src.roles === "object"
          ? {
              companion: compact(src.roles.companion) || SHORT_TERM_DEFAULTS.roles.companion,
              memory: compact(src.roles.memory) || SHORT_TERM_DEFAULTS.roles.memory,
            }
          : SHORT_TERM_DEFAULTS.roles,
    };
  }

  function mergeAclPlans(plans) {
    const upsertRuleMap = new Map();
    const deleteRuleSet = new Set();
    const upsertPolicyMap = new Map();
    const deletePolicyMap = new Map();
    (Array.isArray(plans) ? plans : []).forEach((plan) => {
      if (!plan || typeof plan !== "object") return;
      (plan.delete_rule_ids || []).forEach((id) => {
        const clean = compact(id);
        if (clean) deleteRuleSet.add(clean);
      });
      (plan.upsert_rules || []).forEach((rule) => {
        if (!rule) return;
        const rk =
          winKey(rule.owner_scope, rule.owner_id) + ">" + winKey(rule.reader_scope, rule.reader_id);
        upsertRuleMap.set(rk, rule);
      });
      (plan.upsert_policies || []).forEach((pol) => {
        if (!pol) return;
        const pk = winKey(pol.window_scope, pol.window_id);
        upsertPolicyMap.set(pk, pol);
        deletePolicyMap.delete(pk);
      });
      (plan.delete_policies || []).forEach((pol) => {
        if (!pol) return;
        const pk = winKey(pol.window_scope, pol.window_id);
        if (!upsertPolicyMap.has(pk)) deletePolicyMap.set(pk, pol);
      });
    });
    return {
      upsert_rules: Array.from(upsertRuleMap.values()),
      delete_rule_ids: Array.from(deleteRuleSet),
      upsert_policies: Array.from(upsertPolicyMap.values()),
      delete_policies: Array.from(deletePolicyMap.values()),
    };
  }

  function detectActiveScenePreset(model) {
    const st = normalizeShortTermContext(model && model.data && model.data.short_term_context);
    const summary = model && model.data && model.data.diagnostics && model.data.diagnostics.strategy;
    const p = summary || computeStrategyPostures(model);
    const g2pAllOpen = p.g2pTotal > 0 && p.g2pAllowed === p.g2pTotal;
    const g2pAllOff = p.g2pTotal > 0 && p.g2pAllowed === 0;
    const p2gSafe = p.p2gTotal === 0 || p.p2gAllowed === 0;
    const g2gAllIso = p.g2gTotal === 0 || p.g2gAllowed === 0;
    const hasTrustedP2G = p.p2gAllowed > 0;

    if (
      g2pAllOff &&
      p2gSafe &&
      g2gAllIso &&
      !st.cross_window_recent_continuity_enabled &&
      st.trusted_group_recent_private_mode === "off"
    ) {
      return "strict_isolated";
    }
    if (
      hasTrustedP2G &&
      st.cross_window_recent_continuity_enabled &&
      st.trusted_group_recent_private_mode !== "off"
    ) {
      return "trusted_circle";
    }
    if (
      (p.g2pTotal === 0 || g2pAllOpen) &&
      p2gSafe &&
      st.cross_window_recent_continuity_enabled &&
      st.cross_window_group_to_private_enabled &&
      st.trusted_group_recent_private_mode === "off"
    ) {
      return "recommended";
    }
    return "custom";
  }

  function buildScenePresetBundle(sceneId, params) {
    const data = (params && params.data) || {};
    const vis = data.visibility_defaults || {};
    const rules = Array.isArray(data.rules) ? data.rules : [];
    const part = partitionWindows(data.windows || [], rules);

    if (sceneId === "recommended") {
      const stCur = normalizeShortTermContext(data.short_term_context);
      const minsLabel =
        stCur.cross_window_recent_minutes > 0
          ? stCur.cross_window_recent_minutes
          : SHORT_TERM_DEFAULTS.cross_window_recent_minutes;
      const aclPlan = mergeAclPlans([
        buildPresetPlan("global_private_read_all_groups", { data }),
        buildPresetPlan("global_block_private_to_groups", { data }),
      ]);
      const shortTermValues = {
        cross_window_recent_continuity_enabled: true,
        cross_window_group_to_private_enabled: true,
        trusted_group_recent_private_mode: "off",
      };
      return {
        sceneId: "recommended",
        title: "推荐方案：群 → 私单向全通，私 → 群严格隔离",
        descZh: "私聊可自然承接全部群聊的长期与近 " + minsLabel + " 分钟短期记忆，同时所有群聊均不可见私聊内容。",
        aclPlan,
        shortTermValues,
        summaryLines: [
          "长期记忆：私聊可读全部真实群聊公开记忆；所有群聊不可见私聊记忆",
          "短期上下文：开启跨窗口近窗衔接（群 → 私放行，私 → 群保持关闭）",
        ],
        riskWarnings: [],
      };
    }

    if (sceneId === "trusted_circle") {
      const groupKeys = Array.isArray(params && params.groupKeys) ? params.groupKeys : [];
      const rawMode = compact((params && params.privateMode) || "summary_only").toLowerCase();
      const privateMode = rawMode === "recent_turns" ? "recent_turns" : rawMode === "off" ? "off" : "summary_only";
      const ownerOnly = params && typeof params.ownerOnly === "boolean" ? params.ownerOnly : true;
      const redact = params && typeof params.redact === "boolean" ? params.redact : true;

      // 1. Private -> trusted groups ALLOW, other groups blocked
      const p2gPlan = buildPresetPlan("global_pick_private_to_groups", { data, groupKeys });
      // 2. Ensure trusted groups -> private is also readable (bidirectional for chosen circle)
      const g2pUpserts = [];
      const g2pDeletes = [];
      const ruleMap = indexRules(rules);
      const allowKeySet = new Set(groupKeys);
      part.realPrivates.forEach((priv) => {
        const pId = compact(priv.id);
        const pKey = winKey("private", pId);
        part.realGroups.forEach((grp) => {
          const gId = compact(grp.id);
          const gKey = winKey("group", gId);
          if (!allowKeySet.has(gKey)) return;
          const existing = ruleMap[gKey + ">" + pKey];
          if (vis.allow_group_public_in_private) {
            if (existing && compact(existing.effect) === "deny" && compact(existing.id)) {
              g2pDeletes.push(compact(existing.id));
            }
          } else if (!existing || compact(existing.effect) !== "allow") {
            g2pUpserts.push({
              owner_scope: "group",
              owner_id: gId,
              reader_scope: "private",
              reader_id: pId,
              effect: "allow",
              enabled: true,
            });
          }
        });
      });

      const aclPlan = mergeAclPlans([
        p2gPlan,
        { upsert_rules: g2pUpserts, delete_rule_ids: g2pDeletes, upsert_policies: [], delete_policies: [] },
      ]);
      const shortTermValues = {
        cross_window_recent_continuity_enabled: true,
        cross_window_group_to_private_enabled: true,
        trusted_group_recent_private_mode: groupKeys.length ? privateMode : "off",
        trusted_group_recent_private_owner_only: ownerOnly,
        trusted_group_recent_private_redact: redact,
      };
      const riskWarnings = [];
      if (groupKeys.length && privateMode !== "off") {
        if (!ownerOnly) riskWarnings.push("已关闭「仅限主人本人发言时承接近期私聊」：" + TRUSTED_OWNER_ONLY_RISK_ZH);
        if (!redact) riskWarnings.push("已关闭「承接近期私聊时自动脱敏隐私信息」：" + TRUSTED_REDACT_RISK_ZH);
      }
      return {
        sceneId: "trusted_circle",
        title: "亲友小群：选定群长短期双向互通",
        descZh: groupKeys.length
          ? "已选定 " + groupKeys.length + " 个亲友信任群开启私聊 ↔ 群聊双向互通，其余未勾选群仍与私聊严格隔离。"
          : "未勾选任何信任群，将收口全部私聊 → 群聊规则并关闭信任群近期私聊承接。",
        aclPlan,
        shortTermValues,
        summaryLines: [
          "长期记忆：放行私聊 ↔ 已勾选的 " + groupKeys.length + " 个信任群双向读取，未勾选群禁止读取私聊",
          "短期上下文：信任群私 → 群档位设为「" + (TRUSTED_PRIVATE_MODE_LABELS[shortTermValues.trusted_group_recent_private_mode] || "关闭") + "」",
          "隐私护栏：仅主人本人触发 = " + (ownerOnly ? "开启（推荐）" : "已关闭（高风险）") + " · 自动脱敏 = " + (redact ? "开启（推荐）" : "已关闭（高风险）"),
        ],
        riskWarnings,
      };
    }

    if (sceneId === "strict_isolated") {
      const aclPlan = mergeAclPlans([
        buildPresetPlan("global_groups_all_isolated", { data }),
        buildPresetPlan("global_private_read_no_groups", { data }),
        buildPresetPlan("global_block_private_to_groups", { data }),
      ]);
      const shortTermValues = {
        cross_window_recent_continuity_enabled: false,
        cross_window_group_to_private_enabled: false,
        cross_window_group_to_group_enabled: false,
        trusted_group_recent_private_mode: "off",
      };
      return {
        sceneId: "strict_isolated",
        title: "严格全隔离：群聊私聊互不串味",
        descZh: "所有群聊彼此隔离，私聊与群聊长短期记忆完全互不相通，每个聊天窗口彻底独立。",
        aclPlan,
        shortTermValues,
        summaryLines: [
          "长期记忆：群 ↔ 群全部隔离，群 → 私全部屏蔽，私 → 群全部撤回（保留原有捕获/召回三态）",
          "短期上下文：关闭跨窗口近窗衔接、群 → 私与私 → 群短期承接",
        ],
        riskWarnings: [],
      };
    }

    return {
      sceneId: compact(sceneId),
      title: "自定义场景",
      descZh: "",
      aclPlan: { upsert_rules: [], delete_rule_ids: [], upsert_policies: [], delete_policies: [] },
      shortTermValues: {},
      summaryLines: [],
      riskWarnings: [],
    };
  }

  function renderScenePresetsDeck(model, host) {
    const st = normalizeShortTermContext(model.data && model.data.short_term_context);
    const summary = model.data && model.data.diagnostics && model.data.diagnostics.strategy;
    const p = summary || computeStrategyPostures(model);
    const activeScene = detectActiveScenePreset(model);
    const badgeFn = host.badge;

    // Long-term track status summary
    let ltTone = "ok";
    let ltText = "暂无足够窗口对照";
    if (p.groupCount >= 1 && p.privateCount >= 1) {
      const g2pTxt = p.g2pAllowed === p.g2pTotal ? "群→私全通" : p.g2pAllowed === 0 ? "群→私隔离" : "群→私部分(" + p.g2pAllowed + "/" + p.g2pTotal + ")";
      const p2gTxt = p.p2gAllowed === 0 ? "私→群严格隔离" : "私→群已开 " + p.p2gAllowed + " 群";
      ltTone = p.p2gAllowed > 0 ? "warn" : p.g2pAllowed === 0 ? "accent" : "ok";
      ltText = g2pTxt + " · " + p2gTxt;
    } else if (p.groupCount >= 2) {
      ltTone = p.g2gAllowed === 0 ? "accent" : "ok";
      ltText = p.g2gAllowed === 0 ? "群间已全部隔离" : "群间可互通 " + p.g2gAllowed + "/" + p.g2gTotal + " 对";
    }

    // Short-term track status summary
    let stTone = "ok";
    let stText = "";
    if (!st.cross_window_recent_continuity_enabled || st.cross_window_recent_minutes <= 0) {
      stTone = "muted";
      stText = "跨窗近窗衔接已关闭";
    } else {
      const p2gMode = st.trusted_group_recent_private_mode;
      const g2pShort = st.cross_window_group_to_private_enabled ? "群→私已开" : "群→私已关";
      if (p2gMode === "off") {
        stTone = "ok";
        stText = "近 " + st.cross_window_recent_minutes + " 分钟 · " + g2pShort + " · 私→群关闭";
      } else {
        const modeZh = p2gMode === "recent_turns" ? "完整轮次" : "仅摘要";
        const guardBits = [];
        guardBits.push(st.trusted_group_recent_private_owner_only ? "仅主人触发" : "⚠全员可触发");
        guardBits.push(st.trusted_group_recent_private_redact ? "自动脱敏" : "⚠未脱敏");
        stTone = (!st.trusted_group_recent_private_owner_only || !st.trusted_group_recent_private_redact) ? "warn" : "accent";
        stText = "近 " + st.cross_window_recent_minutes + " 分钟 · 信任群私→群(" + modeZh + " · " + guardBits.join(" · ") + ")";
      }
    }

    const pluginTrackHtml = st.companion_v2_linked
      ? '<div class="acl-dual-track-item" data-track="plugin">' +
          '<i class="acl-track-dot" data-tone="accent" aria-hidden="true"></i>' +
          '<span class="acl-track-label">双插件协作</span>' +
          '<strong class="acl-track-val">双插件已协同 · 按覆盖度协商去重</strong>' +
        "</div>"
      : "";

    const dualRoleNoteHtml = st.companion_v2_linked
      ? '<div class="acl-dual-role-note">' +
          "<span><b>分工说明：</b>" + escHtml(st.roles.companion) + "；" + escHtml(st.roles.memory) + "。</span>" +
        "</div>"
      : "";

    const sceneCards = [
      {
        id: "recommended",
        icon: "🌿",
        tone: "ok",
        tag: activeScene === "recommended" ? "当前生效" : "新手首选",
        tagTone: activeScene === "recommended" ? "ok" : "accent",
        title: "推荐：群 → 私单向全通，私 → 群严格隔离",
        flow: "群聊 ──► 私聊 放行 · 私聊 ──✕ 群聊 隔离",
        longDesc: "私聊可读全部群聊公开记忆；所有群聊均不可见私聊记忆",
        shortDesc: "开启群 → 私近窗短期衔接（刚才在群里聊的事，回私聊接着聊）；私 → 群保持关闭",
        btnLabel: activeScene === "recommended" ? "✓ 当前方案 · 重新校准" : "一键应用推荐方案",
        primary: activeScene !== "recommended",
      },
      {
        id: "trusted_circle",
        icon: "🤝",
        tone: "accent",
        tag: activeScene === "trusted_circle" ? "当前生效" : "亲友/主群",
        tagTone: activeScene === "trusted_circle" ? "ok" : "warn",
        title: "亲友小群：选定群长短期双向互通",
        flow: "私聊 ◄──► 指定信任群 · 其他群 ──✕ 隔离",
        longDesc: "仅对勾选的亲友信任群放行私聊 ↔ 群聊双向记忆，其他群照常隔离",
        shortDesc: "可按需开启信任群私 → 群短期承接（仅摘要/完整轮次），并自由配置「仅主人触发」「自动脱敏」",
        btnLabel: activeScene === "trusted_circle" ? "调整亲友群与护栏…" : "选择亲友群并配置…",
        primary: false,
      },
      {
        id: "strict_isolated",
        icon: "🔒",
        tone: "private",
        tag: activeScene === "strict_isolated" ? "当前生效" : "最高隐私",
        tagTone: activeScene === "strict_isolated" ? "ok" : "",
        title: "严格全隔离：群聊私聊互不串味",
        flow: "群聊 ✕ 群聊 · 群聊 ✕ 私聊 全向独立",
        longDesc: "所有群聊彼此隔离，私聊不读任何群，群聊不可见任何私聊记忆",
        shortDesc: "关闭跨窗口近窗短期衔接与私 → 群承接，每个聊天窗口彻底独立",
        btnLabel: activeScene === "strict_isolated" ? "✓ 当前方案 · 重新校准" : "一键启用严格全隔离",
        primary: false,
      },
    ];

    const sceneCardsHtml = sceneCards
      .map((card) => {
        const isCurrent = activeScene === card.id;
        return (
          '<article class="acl-scene-card' + (isCurrent ? " is-current" : "") + '" data-scene-preset="' + card.id + '">' +
            '<div class="acl-scene-card-head">' +
              '<span class="acl-scene-icon" data-tone="' + card.tone + '" aria-hidden="true">' + card.icon + "</span>" +
              '<div class="acl-scene-title-wrap">' +
                "<strong>" + escHtml(card.title) + "</strong>" +
                '<span class="acl-scene-flow">' + escHtml(card.flow) + "</span>" +
              "</div>" +
              badgeFn(card.tag, card.tagTone) +
            "</div>" +
            '<dl class="acl-scene-tracks">' +
              "<div><dt>长期记忆</dt><dd>" + escHtml(card.longDesc) + "</dd></div>" +
              "<div><dt>短期上下文</dt><dd>" + escHtml(card.shortDesc) + "</dd></div>" +
            "</dl>" +
            '<div class="acl-scene-foot">' +
              '<button class="acl-scene-btn' + (card.primary ? " is-primary" : "") + (isCurrent ? " is-active" : "") + '" type="button" data-acl-scene="' + card.id + '">' +
                escHtml(card.btnLabel) +
              "</button>" +
            "</div>" +
          "</article>"
        );
      })
      .join("");

    const shortTermOpen =
      st.trusted_group_recent_private_mode !== "off" ||
      !st.trusted_group_recent_private_owner_only ||
      !st.trusted_group_recent_private_redact ||
      p.p2gAllowed > 0;

    const ownerRiskHidden = st.trusted_group_recent_private_owner_only ? " hidden" : "";
    const redactRiskHidden = st.trusted_group_recent_private_redact ? " hidden" : "";

    const shortTermPanelHtml =
      '<details class="acl-details acl-shortterm-details"' + (shortTermOpen ? " open" : "") + ">" +
        "<summary>" +
          "<div>" +
            '<b style="font-size:13px;color:var(--text)">🧭 短期跨窗上下文与信任群隐私护栏（独立可调）</b>' +
            '<div style="font-size:11.5px;color:var(--text-3);margin-top:2px">长期记忆靠下方拓扑规则控制；「刚才聊到的事」短期衔接与信任群护栏可在此精细开关。</div>' +
          "</div>" +
          '<div class="acl-shortterm-summary-badges">' +
            badgeFn(st.cross_window_recent_continuity_enabled ? "近窗衔接：开" : "近窗衔接：关", st.cross_window_recent_continuity_enabled ? "ok" : "") +
            badgeFn("私→群：" + (TRUSTED_PRIVATE_MODE_LABELS[st.trusted_group_recent_private_mode] || "关闭"), st.trusted_group_recent_private_mode === "off" ? "" : "accent") +
          "</div>" +
        "</summary>" +
        '<div class="acl-details-body acl-shortterm-body">' +
          '<div class="acl-shortterm-row">' +
            '<label class="acl-toggle-row">' +
              '<input type="checkbox" id="aclStEnabled" data-st-field="cross_window_recent_continuity_enabled"' + (st.cross_window_recent_continuity_enabled ? " checked" : "") + " />" +
              "<span><strong>开启跨窗口近期上下文衔接</strong><small>刚在群里/私聊聊完切窗口时，自然承接近窗短期对话（仅走临时区，零 KV-Cache 失效）</small></span>" +
            "</label>" +
            '<label class="acl-toggle-row">' +
              '<input type="checkbox" id="aclStG2P" data-st-field="cross_window_group_to_private_enabled"' + (st.cross_window_group_to_private_enabled ? " checked" : "") + " />" +
              "<span><strong>允许群聊 → 私聊近窗承接</strong><small>支持只读直窥 5 分钟未落库静默缓冲，群里刚说完切私聊立刻接得上</small></span>" +
            "</label>" +
            '<label class="acl-toggle-row">' +
              '<input type="checkbox" id="aclStG2G" data-st-field="cross_window_group_to_group_enabled"' + (st.cross_window_group_to_group_enabled ? " checked" : "") + " />" +
              "<span><strong>允许群聊 → 群聊近窗承接</strong><small>仅对已在拓扑中显式允许跨群读取的群生效</small></span>" +
            "</label>" +
            '<label class="acl-minutes-field">' +
              '<span class="acl-minutes-copy"><strong>近窗回溯时间（分钟）</strong><small>0 = 禁用，默认 ' + SHORT_TERM_DEFAULTS.cross_window_recent_minutes + '，支持 0–1440</small></span>' +
              '<span class="acl-minutes-control">' +
                '<input class="acl-minutes-input" type="number" min="0" max="1440" step="5" id="aclStMinutes" data-st-field="cross_window_recent_minutes" value="' + escHtml(String(st.cross_window_recent_minutes)) + '" />' +
                '<span class="acl-unit">分钟</span>' +
              "</span>" +
            "</label>" +
          "</div>" +

          '<div class="acl-trusted-guard-box">' +
            '<div class="acl-trusted-guard-head">' +
              "<div>" +
                "<strong>信任群承接近期私聊档位（私 → 群短期上下文）</strong>" +
                "<small>仅对已在拓扑中显式授权「私聊 → 群聊 ALLOW」的信任群生效；未授权群永远不会读到私聊。</small>" +
              "</div>" +
              '<div class="acl-shortterm-seg" role="radiogroup" aria-label="信任群承接近期私聊档位" data-st-mode-group>' +
                '<button class="acl-shortterm-seg-btn' + (st.trusted_group_recent_private_mode === "off" ? " is-active" : "") + '" type="button" role="radio" aria-checked="' + (st.trusted_group_recent_private_mode === "off" ? "true" : "false") + '" data-st-mode="off">关闭</button>' +
                '<button class="acl-shortterm-seg-btn' + (st.trusted_group_recent_private_mode === "summary_only" ? " is-active" : "") + '" type="button" role="radio" aria-checked="' + (st.trusted_group_recent_private_mode === "summary_only" ? "true" : "false") + '" data-st-mode="summary_only" data-tone="accent">仅安全摘要</button>' +
                '<button class="acl-shortterm-seg-btn' + (st.trusted_group_recent_private_mode === "recent_turns" ? " is-active" : "") + '" type="button" role="radio" aria-checked="' + (st.trusted_group_recent_private_mode === "recent_turns" ? "true" : "false") + '" data-st-mode="recent_turns" data-tone="warn">近期完整轮次</button>' +
              "</div>" +
            "</div>" +

            '<div class="acl-guard-switches">' +
              '<div class="acl-guard-item">' +
                '<label class="acl-toggle-row">' +
                  '<input type="checkbox" id="aclStOwnerOnly" data-st-field="trusted_group_recent_private_owner_only"' + (st.trusted_group_recent_private_owner_only ? " checked" : "") + " />" +
                  "<span><strong>仅限主人本人发言时承接近期私聊</strong><small>默认开启（推荐）：只有私聊主人本人在信任群发言时，才承接该主人的近期私聊上下文。</small></span>" +
                "</label>" +
                '<div class="acl-risk-callout" id="aclStOwnerRisk" role="alert"' + ownerRiskHidden + ">" +
                  "<strong>⚠️ 风险提示：</strong>" + escHtml(TRUSTED_OWNER_ONLY_RISK_ZH) +
                "</div>" +
              "</div>" +
              '<div class="acl-guard-item">' +
                '<label class="acl-toggle-row">' +
                  '<input type="checkbox" id="aclStRedact" data-st-field="trusted_group_recent_private_redact"' + (st.trusted_group_recent_private_redact ? " checked" : "") + " />" +
                  "<span><strong>承接近期私聊时自动脱敏隐私信息</strong><small>默认开启（推荐）：带入信任群前自动脱敏手机号、身份证号、邮箱与密钥令牌。</small></span>" +
                "</label>" +
                '<div class="acl-risk-callout" id="aclStRedactRisk" role="alert"' + redactRiskHidden + ">" +
                  "<strong>⚠️ 风险提示：</strong>" + escHtml(TRUSTED_REDACT_RISK_ZH) +
                "</div>" +
              "</div>" +
            "</div>" +

            '<div class="acl-shortterm-actions">' +
              '<span class="acl-shortterm-hint">修改上方短期衔接或护栏设置后，点击保存立即热生效（无需重启）。</span>' +
              '<button class="btn is-primary acl-save-st-btn" type="button" id="aclShortTermSave">保存短期上下文设置</button>' +
            "</div>" +
          "</div>" +
        "</div>" +
      "</details>";

    return (
      '<section class="acl-scene-deck" aria-label="一键场景预设与双轨状态">' +
        '<div class="acl-scene-header">' +
          '<div class="acl-scene-header-copy">' +
            "<h3>✨ 萌新向导 · 一键场景预设</h3>" +
            "<span>长期记忆管「过往印象与总结」，短期上下文管「刚才聊到的事」——选好场景，长短期规则一次配齐。</span>" +
          "</div>" +
        "</div>" +

        '<div class="acl-dual-track-strip' + (st.companion_v2_linked ? "" : " is-two-col") + '" role="status" aria-label="长短期双轨状态">' +
          '<div class="acl-dual-track-item" data-track="long">' +
            '<i class="acl-track-dot" data-tone="' + ltTone + '" aria-hidden="true"></i>' +
            '<span class="acl-track-label">长期记忆</span>' +
            '<strong class="acl-track-val">' + escHtml(ltText) + "</strong>" +
          "</div>" +
          '<div class="acl-dual-track-item" data-track="short">' +
            '<i class="acl-track-dot" data-tone="' + stTone + '" aria-hidden="true"></i>' +
            '<span class="acl-track-label">短期上下文</span>' +
            '<strong class="acl-track-val">' + escHtml(stText) + "</strong>" +
          "</div>" +
          pluginTrackHtml +
        "</div>" +
        dualRoleNoteHtml +

        '<div class="acl-scene-grid">' + sceneCardsHtml + "</div>" +
        shortTermPanelHtml +
      "</section>"
    );
  }

  function renderStrategyDeck(model, host) {
    const p = computeStrategyPostures(model);
    const badgeFn = host.badge;
    if (p.groupCount === 0 && p.privateCount === 0) return "";

    // Card 1: Group <-> Group
    let g2gBadge = badgeFn("群数量不足", "");
    let g2gSummary = "目前只有 " + p.groupCount + " 个真实群聊，加入更多群后可在此一键配置互通或隔离。";
    const g2gExplicitCount = Number(p.g2gExplicitAllowed || 0);
    const g2gAllOpen = p.g2gTotal > 0 && g2gExplicitCount === p.g2gTotal;
    const g2gAllImplicitOnly = p.g2gTotal > 0 && p.g2gAllowed === p.g2gTotal && g2gExplicitCount === 0;
    const g2gAllIso = p.g2gTotal > 0 && p.g2gAllowed === 0;
    if (p.groupCount >= 2) {
      if (g2gAllOpen) {
        g2gBadge = badgeFn("全部互通", "ok");
        g2gSummary = "当前 " + p.groupCount + " 个真实群聊已开启显式跨群共享，在任一群聊均可查阅其他群的摘要与群友公开记录。";
      } else if (g2gAllIso) {
        g2gBadge = badgeFn("全部隔离", "accent");
        g2gSummary = "当前 " + p.groupCount + " 个真实群聊已彼此完全隔离，互不串话。";
      } else if (g2gAllImplicitOnly) {
        g2gBadge = badgeFn("仅随人可读", "accent");
        g2gSummary = "当前 " + p.groupCount + " 个真实群聊处于默认模式（仅本人公开资料随人可见）；如需共享完整群聊摘要与群友记录，请显式开启跨群共享。";
      } else {
        const isoNames = p.isolatedGroups.slice(0, 2).map(windowDisplayName).join("、");
        g2gBadge = badgeFn("部分互通", "warn");
        g2gSummary = p.isolatedGroups.length
          ? "当前已开启 " + g2gExplicitCount + " / " + p.g2gTotal + " 对显式跨群共享，" + p.isolatedGroups.length + " 个群已隔离" +
            (isoNames ? "（" + escHtml(isoNames) + (p.isolatedGroups.length > 2 ? " 等" : "") + "）" : "") + "。"
          : "当前已开启 " + g2gExplicitCount + " / " + p.g2gTotal + " 对显式跨群共享，其余方向仍按默认随人模式或已拦截。";
      }
    }

    // Card 2: Group -> Private
    let g2pBadge = badgeFn("暂无对照", "");
    let g2pSummary = "同时存在真实群聊与私聊后，可一键设置私聊能否读取群记忆。";
    const g2pAllOpen = p.g2pTotal > 0 && p.g2pAllowed === p.g2pTotal;
    const g2pAllOff = p.g2pTotal > 0 && p.g2pAllowed === 0;
    if (p.groupCount >= 1 && p.privateCount >= 1) {
      if (g2pAllOpen) {
        g2pBadge = badgeFn("全部可读", "ok");
        g2pSummary = "私聊当前可读取全部 " + p.groupCount + " 个真实群聊的公共记忆。";
      } else if (g2pAllOff) {
        g2pBadge = badgeFn("全部屏蔽", "");
        g2pSummary = "私聊当前不会想起任何群聊中的记忆。";
      } else {
        const readableGroups = p.groupCount - p.blockedG2PGroups.length;
        const blockedNames = p.blockedG2PGroups.slice(0, 2).map(windowDisplayName).join("、");
        g2pBadge = badgeFn("部分可读", "accent");
        g2pSummary = "私聊当前可读 " + readableGroups + " / " + p.groupCount + " 个群" +
          (p.blockedG2PGroups.length ? "（已屏蔽 " + escHtml(blockedNames) + (p.blockedG2PGroups.length > 2 ? " 等" : "") + "）" : "") + "。";
      }
    }

    // Card 3: Private -> Group
    let p2gBadge = badgeFn("暂无对照", "");
    let p2gSummary = "同时存在真实群聊与私聊后，可一键控制群聊是否可见私聊记忆。";
    const p2gSafe = p.p2gTotal > 0 && p.p2gAllowed === 0;
    if (p.groupCount >= 1 && p.privateCount >= 1) {
      if (p2gSafe) {
        p2gBadge = badgeFn("默认最安全", "ok");
        p2gSummary = "所有群聊均不可见任何私聊记忆，私聊内容不会带入群内。";
      } else {
        const openNames = p.allowedP2GGroups.slice(0, 2).map(windowDisplayName).join("、");
        p2gBadge = badgeFn("已开放 " + p.allowedP2GGroups.length + " 群", "warn");
        p2gSummary = "已允许 " + escHtml(openNames) + (p.allowedP2GGroups.length > 2 ? " 等 " + p.allowedP2GGroups.length + " 个群" : "") +
          "在私聊本人发言且相关时参考私聊记忆。";
      }
    }

    const cards = [
      '<article class="acl-strategy-card" data-strategy-card="g2g">' +
        '<div class="acl-strategy-card-top">' +
          '<div class="acl-strategy-title">' +
            '<span class="acl-strategy-icon" data-tone="group" aria-hidden="true">💬</span>' +
            "<div><strong>群聊之间互通</strong><small>群 ↔ 群 · 公共记忆流向</small></div>" +
          "</div>" +
          g2gBadge +
        "</div>" +
        '<div class="acl-strategy-summary">' + g2gSummary + "</div>" +
        '<div class="acl-strategy-actions">' +
          '<button class="acl-strategy-btn' + (g2gAllOpen ? " is-active" : "") + '" type="button" data-acl-strategy="global_groups_all_open"' + (p.groupCount < 2 ? " disabled" : "") + ">群聊记忆全部互通</button>" +
          '<button class="acl-strategy-btn' + (g2gAllIso ? " is-active" : "") + '" type="button" data-acl-strategy="global_groups_all_isolated"' + (p.groupCount < 2 ? " disabled" : "") + ">群聊全部互相隔离</button>" +
          '<button class="acl-strategy-btn" type="button" data-acl-strategy="group_circle"' + (p.groupCount < 2 ? " disabled" : "") + ">划定互通群圈…</button>" +
        "</div>" +
      "</article>",

      '<article class="acl-strategy-card" data-strategy-card="g2p">' +
        '<div class="acl-strategy-card-top">' +
          '<div class="acl-strategy-title">' +
            '<span class="acl-strategy-icon" data-tone="private" aria-hidden="true">👤</span>' +
            "<div><strong>私聊读取群聊</strong><small>群 → 私聊 · 私聊能否提起群里事</small></div>" +
          "</div>" +
          g2pBadge +
        "</div>" +
        '<div class="acl-strategy-summary">' + g2pSummary + "</div>" +
        '<div class="acl-strategy-actions">' +
          '<button class="acl-strategy-btn' + (g2pAllOpen ? " is-active" : "") + '" type="button" data-acl-strategy="global_private_read_all_groups"' + (p.g2pTotal === 0 ? " disabled" : "") + ">私聊可读取全部群聊记忆</button>" +
          '<button class="acl-strategy-btn' + (g2pAllOff ? " is-active" : "") + '" type="button" data-acl-strategy="global_private_read_no_groups"' + (p.g2pTotal === 0 ? " disabled" : "") + ">私聊不读任何群</button>" +
          '<button class="acl-strategy-btn" type="button" data-acl-strategy="global_private_pick_groups"' + (p.g2pTotal === 0 ? " disabled" : "") + ">只读勾选的群…</button>" +
        "</div>" +
      "</article>",

      '<article class="acl-strategy-card" data-strategy-card="p2g">' +
        '<div class="acl-strategy-card-top">' +
          '<div class="acl-strategy-title">' +
            '<span class="acl-strategy-icon" data-tone="ok" aria-hidden="true">🛡️</span>' +
            "<div><strong>群聊读取私聊</strong><small>私聊 → 群聊 · 隐私护栏保护</small></div>" +
          "</div>" +
          p2gBadge +
        "</div>" +
        '<div class="acl-strategy-summary">' + p2gSummary + "</div>" +
        '<div class="acl-strategy-actions">' +
          '<button class="acl-strategy-btn' + (p2gSafe ? " is-active" : " is-primary") + '" type="button" data-acl-strategy="global_block_private_to_groups"' + (p.p2gTotal === 0 ? " disabled" : "") + ">群聊不可见私聊记忆</button>" +
          '<button class="acl-strategy-btn" type="button" data-acl-strategy="global_pick_private_to_groups"' + (p.p2gTotal === 0 ? " disabled" : "") + ">仅允许指定群参考…</button>" +
        "</div>" +
      "</article>",
    ];

    if (p.privateCount >= 2) {
      const p2pSafe = p.p2pAllowed === 0;
      cards.push(
        '<article class="acl-strategy-card" data-strategy-card="p2p">' +
          '<div class="acl-strategy-card-top">' +
            '<div class="acl-strategy-title">' +
              '<span class="acl-strategy-icon" data-tone="private" aria-hidden="true">🔐</span>' +
              "<div><strong>跨私聊记忆共享</strong><small>私聊 ↔ 私聊 · 仅共享长期摘要</small></div>" +
            "</div>" +
            (p2pSafe ? badgeFn("严格隔离", "ok") : badgeFn("已开 " + p.p2pAllowed + " 对", "accent")) +
          "</div>" +
          '<div class="acl-strategy-summary">' +
            (p2pSafe
              ? "当前 " + p.privateCount + " 位私聊用户的记忆彼此完全隔离；如需共享，仅共享已总结摘要，不含当天原文。"
              : "已开启 " + p.p2pAllowed + " 对跨私聊摘要共享（不含对方未总结的当天原文；建议按需开启避免召回串味）。") +
          "</div>" +
          '<div class="acl-strategy-actions">' +
            '<button class="acl-strategy-btn' + (p2pSafe ? " is-active" : "") + '" type="button" data-acl-strategy="global_privates_all_isolated">全部私聊互相隔离</button>' +
            '<button class="acl-strategy-btn" type="button" data-acl-strategy="focus_private_sharing">按需配置某两人…</button>' +
          "</div>" +
        "</article>"
      );
    }

    return (
      '<section class="acl-strategy-deck" aria-label="快捷策略总控台">' +
        '<div class="acl-strategy-head">' +
          "<h3>⚡ 快捷策略总控台</h3>" +
          "<span>常用全局规则一键配好，全部支持「先看变更预览、再确认生效」</span>" +
        "</div>" +
        '<div class="acl-strategy-grid">' + cards.join("") + "</div>" +
      "</section>"
    );
  }

  function renderDiagnosticsBanner(diag) {
    if (uiState.diagDismissed || !diag) return "";
    const redundantIds = Array.isArray(diag.redundant_rule_ids) ? diag.redundant_rule_ids : [];
    const openWarnings = Array.isArray(diag.open_group_warnings) ? diag.open_group_warnings : [];
    const highOpen = openWarnings.filter((w) => w.priority === "high");
    const shownOpen = highOpen.length ? highOpen : openWarnings.slice(0, 2);
    if (!redundantIds.length && !shownOpen.length) return "";

    const items = [];
    if (redundantIds.length) {
      items.push(
        '<div class="acl-diag-item">' +
          "<span>检测到 <b>" + redundantIds.length + " 条显式允许规则</b> 已被当前默认策略覆盖（删除后实际互通效果不变）。</span>" +
          '<button class="btn is-sm is-primary" type="button" data-acl-preset="cleanup_redundant">预览并一键清理</button>' +
        "</div>"
      );
    }
    shownOpen.forEach((warn) => {
      items.push(
        '<div class="acl-diag-item">' +
          "<span>" + escHtml(warn.message_zh) + "</span>" +
          '<button class="btn is-sm" type="button" data-acl-isolate-key="' +
          escHtml(winKey(warn.scope, warn.id)) + '">去隔离此群</button>' +
        "</div>"
      );
    });

    return (
      '<div class="acl-diag-banner" role="region" aria-label="权限拓扑智能体检">' +
        '<div class="acl-diag-head">' +
          "<strong>体检提醒 · 发现 " + items.length + " 项值得核对的默认权限状态</strong>" +
          '<button class="btn is-sm is-ghost" type="button" id="aclDismissDiag">暂不提示</button>' +
        "</div>" +
        '<div class="acl-diag-list">' + items.join("") + "</div>" +
      "</div>"
    );
  }

  function renderPeerRow(peer, direction, verdict, rule, badgeFn) {
    const meta = windowCategoryMeta(peer);
    const ownerScope = direction === "in" ? compact(peer.scope) : compact(verdict && verdict.owner_scope);
    const readerScope = direction === "in" ? compact(verdict && verdict.reader_scope) : compact(peer.scope);
    const eff = effectiveBadgeMeta(verdict, ownerScope, readerScope);
    const explicit = rule ? (compact(rule.effect) === "deny" ? "deny" : "allow") : "default";
    const ruleId = rule ? compact(rule.id) : "";
    const peerKey = winKey(peer.scope, peer.id);
    const reasonText = compact(verdict && verdict.reason_zh);
    const condNote = compact(verdict && verdict.conditional_note);

    const isG2G = ownerScope === "group" && readerScope === "group";
    return (
      '<div class="acl-peer-row ' + eff.rowClass + '">' +
        '<div class="acl-peer-info">' +
          '<div class="acl-peer-head">' +
            '<span class="acl-win-dot" style="background:' + meta.dotColor + '"></span>' +
            '<span class="acl-peer-name">' + escHtml(windowDisplayName(peer)) + "</span>" +
            badgeFn(meta.label, meta.tone) +
            '<span class="acl-peer-id">' + escHtml(shortIdText(peer.id)) + "</span>" +
          "</div>" +
          '<div class="acl-peer-status">' +
            badgeFn(eff.text, eff.tone) +
            (reasonText && reasonText !== eff.text ? "<span>" + escHtml(reasonText) + "</span>" : "") +
          "</div>" +
          (condNote ? '<div class="acl-peer-status"><span>' + escHtml(condNote) + "</span></div>" : "") +
        "</div>" +
        '<div class="acl-seg" role="group" aria-label="设置与 ' + escHtml(windowDisplayName(peer)) + ' 的权限">' +
          '<button class="acl-seg-btn' + (explicit === "default" ? " is-active" : "") + '" type="button"' +
            ' data-acl-set="default" data-dir="' + direction + '" data-peer="' + escHtml(peerKey) + '"' +
            ' data-rule-id="' + escHtml(ruleId) + '">跟随默认</button>' +
          '<button class="acl-seg-btn' + (explicit === "allow" ? " is-active" : "") + '" data-tone="ok" type="button"' +
            ' data-acl-set="allow" data-dir="' + direction + '" data-peer="' + escHtml(peerKey) + '"' +
            ' data-rule-id="' + escHtml(ruleId) + '">' + (isG2G ? "允许跨群共享" : "允许") + "</button>" +
          '<button class="acl-seg-btn' + (explicit === "deny" ? " is-active" : "") + '" data-tone="danger" type="button"' +
            ' data-acl-set="deny" data-dir="' + direction + '" data-peer="' + escHtml(peerKey) + '"' +
            ' data-rule-id="' + escHtml(ruleId) + '">拒绝</button>' +
        "</div>" +
      "</div>"
    );
  }

  function renderPickerListMarkup(model, host) {
    const { part, policyMap, selected } = model;
    const fmtInt = host.fmtInt;
    const badgeFn = host.badge;
    const emptyFn = host.emptyState;

    // Filter real windows for left picker
    let filteredReal = filterWindowsByQuery(part.realWindows, uiState.query);
    if (uiState.scopeFilter === "group") {
      filteredReal = filteredReal.filter((w) => compact(w.scope) === "group");
    } else if (uiState.scopeFilter === "private") {
      filteredReal = filteredReal.filter((w) => compact(w.scope) === "private");
    } else if (uiState.scopeFilter === "ruled") {
      filteredReal = filteredReal.filter((w) => {
        const k = winKey(w.scope, w.id);
        return (part.outDeg[k] || 0) + (part.inDeg[k] || 0) > 0 || Boolean(policyMap[k]);
      });
    }

    const selKey = selected ? winKey(selected.scope, selected.id) : "";

    const renderWinItem = (win) => {
      const k = winKey(win.scope, win.id);
      const meta = windowCategoryMeta(win);
      const rc = (part.outDeg[k] || 0) + (part.inDeg[k] || 0);
      const hasPol = Boolean(policyMap[k]);
      return (
        '<button class="acl-win-item' + (k === selKey ? " is-sel" : "") + '" type="button" data-acl-pick="' + escHtml(k) + '">' +
          '<span class="acl-win-dot" style="background:' + meta.dotColor + '"></span>' +
          '<div class="acl-win-copy">' +
            '<div class="acl-win-title">' + escHtml(windowDisplayName(win)) + "</div>" +
            '<div class="acl-win-sub">' + escHtml(shortIdText(win.id)) + " · " + escHtml(fmtInt(win.memory_count)) + " 条</div>" +
          "</div>" +
          '<div class="acl-win-flags">' +
            (hasPol ? badgeFn("策略", "accent") : "") +
            (rc > 0 ? badgeFn(String(rc), "") : "") +
          "</div>" +
        "</button>"
      );
    };

    const groups = filteredReal.filter((w) => compact(w.scope) === "group");
    const privates = filteredReal.filter((w) => compact(w.scope) === "private");

    let pickerItems = "";
    if (groups.length) {
      pickerItems +=
        '<div class="acl-group-heading"><span>群聊</span><span>' + groups.length + "</span></div>" +
        groups.map(renderWinItem).join("");
    }
    if (privates.length) {
      pickerItems +=
        '<div class="acl-group-heading"><span>私聊</span><span>' + privates.length + "</span></div>" +
        privates.map(renderWinItem).join("");
    }
    if (!pickerItems) {
      pickerItems = emptyFn("没有匹配的聊天窗口", "换个关键词或切换上方筛选标签试试。");
    }

    // Collapsible system / ephemeral drawer inside picker
    let systemFold = "";
    if (part.systemWindows.length) {
      const filteredNonWeb = filterWindowsByQuery(part.nonWebchatSystem, uiState.query);
      const filteredWeb = filterWindowsByQuery(part.webchatWindows, uiState.query);
      const webMemSum = filteredWeb.reduce((acc, w) => acc + (Number(w.memory_count) || 0), 0);
      const forceOpen = uiState.systemOpen || (selected && isSystemWindow(selected));
      systemFold =
        '<details class="acl-sys-fold" id="aclSystemFold"' + (forceOpen ? " open" : "") + ">" +
          "<summary>" +
            "<span>系统与临时会话（" + part.systemWindows.length + "）</span>" +
            (part.systemRuleCount > 0 ? badgeFn("含 " + part.systemRuleCount + " 条旧规则", "warn") : "<span>展开 ▾</span>") +
          "</summary>" +
          '<div class="acl-sys-body">' +
            filteredNonWeb.map(renderWinItem).join("") +
            (filteredWeb.length
              ? '<details class="acl-sys-fold" id="aclWebchatFold"' + (uiState.webchatOpen ? " open" : "") + ">" +
                  "<summary><span>网页临时对话（" + filteredWeb.length + " 个 · " + fmtInt(webMemSum) + " 条）</span><span>▾</span></summary>" +
                  '<div class="acl-sys-body">' +
                    '<div class="acl-ghost-hint">' +
                      "<span>💡 删除 AstrBot 聊天列表不会自动删除记忆库里已提取的长期记忆。这些早期网页临时对话已被自动隐藏在真实聊天之外；如需彻底清理，可前往记忆检视筛选删除。</span>" +
                      '<div class="acl-ghost-hint-actions">' +
                        '<button class="btn is-sm" type="button" data-acl-open-inspect="webchat!">前往记忆检视排查/清理 ›</button>' +
                      "</div>" +
                    "</div>" +
                    filteredWeb.map(renderWinItem).join("") +
                  "</div>" +
                "</details>"
              : "") +
          "</div>" +
        "</details>";
    }

    return pickerItems + systemFold;
  }

  function renderWindowView(model, host) {
    const { data, part, effMap, ruleMap, policyMap, selected } = model;
    const scopeControl = data.scope_control || {};
    const diag = data.diagnostics || {};
    const fmtInt = host.fmtInt;
    const badgeFn = host.badge;
    const cardFn = host.card;
    const emptyFn = host.emptyState;
    const selKey = selected ? winKey(selected.scope, selected.id) : "";

    const leftPicker = cardFn(
      "选择聊天窗口",
      "默认优先展示真实日常聊天，系统与临时会话已自动收纳",
      '<input id="aclPickerSearch" class="acl-picker-search" type="search" placeholder="搜索群名、昵称、拼音或 ID" value="' +
        escHtml(uiState.query) + '" />' +
        '<div class="pill-row">' +
          '<button class="pill' + (uiState.scopeFilter === "all" ? " is-active" : "") + '" type="button" data-acl-scope="all">全部 (' + part.realWindows.length + ")</button>" +
          '<button class="pill' + (uiState.scopeFilter === "group" ? " is-active" : "") + '" type="button" data-acl-scope="group">群聊 (' + part.realGroups.length + ")</button>" +
          '<button class="pill' + (uiState.scopeFilter === "private" ? " is-active" : "") + '" type="button" data-acl-scope="private">私聊 (' + part.realPrivates.length + ")</button>" +
          '<button class="pill' + (uiState.scopeFilter === "ruled" ? " is-active" : "") + '" type="button" data-acl-scope="ruled">有规则</button>' +
        "</div>" +
        '<div class="acl-picker-list" id="aclPickerListWrap">' + renderPickerListMarkup(model, host) + "</div>",
      "",
      "acl-picker-card"
    );

    if (!selected) {
      return (
        '<div class="acl-workspace">' +
          leftPicker +
          cardFn("窗口权限详情", "", emptyFn("暂无可配置的聊天窗口", "开始聊天产生记忆后，窗口会自动出现在这里。")) +
        "</div>"
      );
    }

    const sMeta = windowCategoryMeta(selected);
    const sScope = compact(selected.scope);
    const sId = compact(selected.id);
    const sName = windowDisplayName(selected);
    const policy = policyMap[selKey] || null;
    const defaultMode = sScope === "group" ? "blacklist" : "whitelist";
    const readMode = compact(policy && policy.read_mode) || defaultMode;
    const shareMode = compact(policy && policy.share_mode) || defaultMode;
    const captureTri = valueToTriState(policy ? policy.capture_enabled : null);
    const recallTri = valueToTriState(policy ? policy.recall_enabled : null);
    const globalCapture = Boolean(scopeControl[sScope + "_capture_enabled"]);
    const globalRecall = Boolean(scopeControl[sScope + "_recall_enabled"]);

    // Peers: all real windows except selected, plus any system window that currently has an explicit rule with selected
    const peerPool = part.realWindows.filter((w) => winKey(w.scope, w.id) !== selKey);
    part.systemWindows.forEach((sw) => {
      const sk = winKey(sw.scope, sw.id);
      if (sk === selKey) return;
      if (ruleMap[sk + ">" + selKey] || ruleMap[selKey + ">" + sk]) {
        peerPool.push(sw);
      }
    });

    const sortPeersByEffective = (direction) =>
      peerPool.slice().sort((a, b) => {
        const ka = winKey(a.scope, a.id);
        const kb = winKey(b.scope, b.id);
        const va = effMap[direction === "in" ? ka + ">" + selKey : selKey + ">" + ka];
        const vb = effMap[direction === "in" ? kb + ">" + selKey : selKey + ">" + kb];
        const aa = va && va.effective_allowed ? 1 : 0;
        const ab = vb && vb.effective_allowed ? 1 : 0;
        if (ab !== aa) return ab - aa;
        return (Number(b.memory_count) || 0) - (Number(a.memory_count) || 0);
      });

    const incomingPeers = sortPeersByEffective("in");
    const outgoingPeers = sortPeersByEffective("out");
    const readableInCount = incomingPeers.filter((p) => {
      const v = effMap[winKey(p.scope, p.id) + ">" + selKey];
      return Boolean(v && v.effective_allowed);
    }).length;
    const readableOutCount = outgoingPeers.filter((p) => {
      const v = effMap[selKey + ">" + winKey(p.scope, p.id)];
      return Boolean(v && v.effective_allowed);
    }).length;

    const postureSummary = isSystemWindow(selected) && compact(selected.window_category) === "bot_personal_archive"
      ? "这是内部 <b>Bot 自我日程归档</b>，已被系统视图排除在普通跨窗召回之外；无需为此窗口手动配置放行，如有历史残留规则可直接一键清理。"
      : "当前在 <b>" + escHtml(sName) + "</b> 聊天时，她可以想起 <b>" + readableInCount + " 个其他窗口</b> 的事；" +
        "同时这里的记忆可被 <b>" + readableOutCount + " 个其他窗口</b> 读到。";

    // Context-aware preset buttons
    const presetButtons = [];
    if (!isSystemWindow(selected)) {
      presetButtons.push('<button class="btn is-sm" type="button" data-acl-preset="isolate_window">🔒 完全隔离本窗口</button>');
      if (sScope === "group" && part.realGroups.length >= 2) {
        presetButtons.push('<button class="btn is-sm" type="button" data-acl-preset="group_circle">🔗 组建私密互通群圈</button>');
      }
      if (sScope === "private" && part.realGroups.length >= 1) {
        presetButtons.push('<button class="btn is-sm" type="button" data-acl-preset="private_read_groups">👀 设置私聊可读哪些群</button>');
        presetButtons.push('<button class="btn is-sm" type="button" data-acl-preset="private_to_groups">💬 允许某群想起我的私聊</button>');
      }
    }
    if ((diag.redundant_rule_ids || []).length > 0) {
      presetButtons.push(
        '<button class="btn is-sm" type="button" data-acl-preset="cleanup_redundant">🧹 清理冗余规则 (' +
          diag.redundant_rule_ids.length + ")</button>"
      );
    }

    const isRealGroup = sScope === "group" && !isSystemWindow(selected);
    const isGroupFullyIsolated = isRealGroup && readableInCount === 0 && readableOutCount === 0 && readMode === "whitelist" && shareMode === "whitelist";
    const heroActionPill = isRealGroup
      ? (isGroupFullyIsolated
          ? '<button class="acl-isolate-toggle is-isolated" type="button" data-acl-preset="unisolate_window">🔓 本群已完全隔离 · 恢复默认互通</button>'
          : '<button class="acl-isolate-toggle" type="button" data-acl-preset="isolate_window">🔒 完全隔离本群</button>')
      : isSystemWindow(selected)
        ? '<button class="btn is-sm" type="button" data-acl-open-inspect-target="' + escHtml(sId) + '" data-acl-open-inspect-scope="' + escHtml(sScope) + '">前往记忆检视查看 ›</button>'
        : "";

    const heroCard = cardFn(
      "",
      "",
      '<div class="acl-win-hero">' +
        '<div class="acl-win-hero-main">' +
          '<span class="acl-win-dot" style="background:' + sMeta.dotColor + ';margin-top:6px"></span>' +
          '<div style="min-width:0;flex:1">' +
            "<h2>" + escHtml(sName) + "</h2>" +
            '<div class="acl-win-meta-row">' +
              badgeFn(sMeta.label, sMeta.tone) +
              (selected.is_archived ? badgeFn("已归档窗口", "warn") : "") +
              (policy ? badgeFn("已单独设置策略", "accent") : badgeFn("沿用范围默认：" + MODE_SHORT[defaultMode], "")) +
              '<button class="acl-copy-id" type="button" data-acl-copy-id="' + escHtml(sId) + '" title="点击复制窗口 ID">ID: ' +
                escHtml(shortIdText(sId)) + "</button>" +
              "<span>" + escHtml(fmtInt(selected.memory_count)) + " 条记忆</span>" +
            "</div>" +
          "</div>" +
        "</div>" +
        heroActionPill +
      "</div>" +
      '<div class="acl-posture-box">' + postureSummary + "</div>" +
      (presetButtons.length
        ? '<div class="acl-preset-row"><span style="font-size:11.5px;color:var(--text-3)">⚡ 快捷场景（先预览后生效）：</span>' +
            presetButtons.join("") + "</div>"
        : "")
    );

    const renderBulkBar = (dir, count) =>
      '<div class="acl-bulk-bar">' +
        "<span>批量设置全部 " + count + " 个对照窗口：</span>" +
        '<div class="acl-bulk-actions">' +
          '<button class="btn is-sm" type="button" data-acl-bulk-dir="' + dir + '" data-acl-bulk-act="allow">全部允许</button>' +
          '<button class="btn is-sm" type="button" data-acl-bulk-dir="' + dir + '" data-acl-bulk-act="deny">全部拒绝</button>' +
          '<button class="btn is-sm is-ghost" type="button" data-acl-bulk-dir="' + dir + '" data-acl-bulk-act="default">全部跟随默认</button>' +
        "</div>" +
      "</div>";

    const incomingCard = cardFn(
      "在这里聊天时，她能想起哪些地方的事？",
      "读取视角（原“入站”）· 当前实际可读 " + readableInCount + " / " + incomingPeers.length + " 个窗口",
      incomingPeers.length
        ? renderBulkBar("in", incomingPeers.length) +
          '<div class="acl-peer-list">' +
            incomingPeers
              .map((peer) => {
                const k = winKey(peer.scope, peer.id) + ">" + selKey;
                return renderPeerRow(peer, "in", effMap[k], ruleMap[k], badgeFn);
              })
              .join("") +
          "</div>"
        : emptyFn("没有其他可对照的窗口", "当出现多个私聊或群聊窗口后，可以在这里逐一管理。")
    );

    const outgoingCard = cardFn(
      "在别的地方聊天时，哪些窗口能想起这里的事？",
      "分享视角（原“出站”）· 当前可被 " + readableOutCount + " / " + outgoingPeers.length + " 个窗口读到",
      (sScope === "private" && !isSystemWindow(selected)
        ? '<div class="acl-privacy-callout">🛡️ <b>私聊隐私双保险</b>：即使把本私聊「允许」给某个群，也只在<b>您本人发言且话题直接相关</b>时作为回忆候选，绝不会向群里其他人泄露您的私聊内容。</div>'
        : "") +
      (outgoingPeers.length
        ? renderBulkBar("out", outgoingPeers.length) +
          '<div class="acl-peer-list">' +
            outgoingPeers
              .map((peer) => {
                const k = selKey + ">" + winKey(peer.scope, peer.id);
                return renderPeerRow(peer, "out", effMap[k], ruleMap[k], badgeFn);
              })
              .join("") +
          "</div>"
        : emptyFn("没有其他可分享的窗口", "当出现多个私聊或群聊窗口后，可以在这里逐一管理。"))
    );

    const triSeg = (idPrefix, currentTri, globalOn) =>
      '<div class="acl-seg" role="radiogroup" data-tri-group="' + idPrefix + '">' +
        '<button class="acl-seg-btn' + (currentTri === "inherit" ? " is-active" : "") + '" data-tone="accent" type="button" data-tri-val="inherit">沿用全局（' + (globalOn ? "开" : "关") + "）</button>" +
        '<button class="acl-seg-btn' + (currentTri === "on" ? " is-active" : "") + '" data-tone="ok" type="button" data-tri-val="on">强制开启</button>' +
        '<button class="acl-seg-btn' + (currentTri === "off" ? " is-active" : "") + '" data-tone="danger" type="button" data-tri-val="off">强制关闭</button>' +
      "</div>";

    const policyCard =
      '<details class="acl-details" id="aclPolicyDetails">' +
        "<summary>" +
          '<div><strong style="font-size:13px">高级：本窗口独立策略</strong>' +
          '<div style="font-size:11.5px;color:var(--text-3);margin-top:2px">' +
          (policy ? "已单独配置（读取：" + MODE_SHORT[readMode] + " · 分享：" + MODE_SHORT[shareMode] + "）" : "当前沿用范围默认（" + MODE_SHORT[defaultMode] + "）") +
          "</div></div>" +
          '<span style="font-size:11.5px;color:var(--text-3)">展开调节 ▾</span>' +
        "</summary>" +
        '<div class="acl-details-body">' +
          '<div class="acl-policy-grid">' +
            '<div class="acl-policy-field">' +
              '<label for="aclReadMode">读取其他窗口的默认态度</label>' +
              '<select id="aclReadMode" class="acl-select">' +
                Object.keys(MODE_LABELS)
                  .map((m) => '<option value="' + m + '"' + (readMode === m ? " selected" : "") + ">" + escHtml(MODE_LABELS[m]) + "</option>")
                  .join("") +
              "</select>" +
              "<small>决定未显式配置规则时，在这里聊天是否主动读取同样开放的窗口。</small>" +
            "</div>" +
            '<div class="acl-policy-field">' +
              '<label for="aclShareMode">分享给其他窗口的默认态度</label>' +
              '<select id="aclShareMode" class="acl-select">' +
                Object.keys(MODE_LABELS)
                  .map((m) => '<option value="' + m + '"' + (shareMode === m ? " selected" : "") + ">" + escHtml(MODE_LABELS[m]) + "</option>")
                  .join("") +
              "</select>" +
              "<small>决定未显式配置规则时，本窗口内容是否对同样开放的窗口可见。</small>" +
            "</div>" +
            '<div class="acl-policy-field">' +
              '<span class="acl-field-title">本窗口捕获新记忆（capture_enabled）</span>' +
              triSeg("capture", captureTri, globalCapture) +
              '<input type="hidden" id="aclCaptureTri" value="' + captureTri + '" />' +
              "<small>选「沿用全局」后将随底部全局范围开关联动，不会把本窗口写死。</small>" +
            "</div>" +
            '<div class="acl-policy-field">' +
              '<span class="acl-field-title">本窗口参与记忆召回（recall_enabled）</span>' +
              triSeg("recall", recallTri, globalRecall) +
              '<input type="hidden" id="aclRecallTri" value="' + recallTri + '" />' +
              "<small>仅在需要单独静音或强开这一个窗口的记忆注入时再改为强制档位。</small>" +
            "</div>" +
          "</div>" +
          '<div class="pill-row" style="justify-content:flex-end;margin-top:14px">' +
            (policy
              ? '<button class="btn is-sm is-ghost" type="button" id="aclPolicyReset">恢复沿用范围默认</button>'
              : "") +
            '<button class="btn is-sm is-primary" type="button" id="aclPolicySave">保存窗口策略</button>' +
          "</div>" +
        "</div>" +
      "</details>";

    return (
      '<div class="acl-workspace">' +
        leftPicker +
        '<div class="acl-detail-stack">' + heroCard + incomingCard + outgoingCard + policyCard + "</div>" +
      "</div>"
    );
  }

  function renderCheckerCard(model, host) {
    const { part, effMap } = model;
    const badgeFn = host.badge;
    const cardFn = host.card;
    const pool = part.allWindows;
    if (pool.length < 2) {
      return cardFn("连通性自检器", "至少需要 2 个窗口才能模拟跨窗口读取", host.emptyState("窗口数量不足", "产生更多对话窗口后即可在此随时测试。"));
    }

    const optHtml = (currentVal) =>
      pool
        .map((w) => {
          const k = winKey(w.scope, w.id);
          const meta = windowCategoryMeta(w);
          return (
            '<option value="' + escHtml(k) + '"' + (k === currentVal ? " selected" : "") + ">" +
            escHtml(windowDisplayName(w) + "（" + meta.label + " · " + shortIdText(w.id) + "）") +
            "</option>"
          );
        })
        .join("");

    const readerKey = uiState.checkerReader;
    const ownerKey = uiState.checkerOwner;
    const result = uiState.checkerResult || effMap[ownerKey + ">" + readerKey] || null;

    let verdictHtml = "";
    if (uiState.checkerLoading) {
      verdictHtml = '<div class="acl-verdict-box">正在按后端 4 层判定引擎实时核查…</div>';
    } else if (result) {
      const rWin = part.byKey[readerKey];
      const oWin = part.byKey[ownerKey];
      const eff = effectiveBadgeMeta(result, result.owner_scope, result.reader_scope);
      const boxCls = result.effective_allowed ? "is-allow" : result.effective_state === "explicit_deny" ? "is-deny" : "";
      const steps = Array.isArray(result.steps) ? result.steps : [];
      const actions = Array.isArray(result.suggested_actions) ? result.suggested_actions : [];
      verdictHtml =
        '<div class="acl-verdict-box ' + boxCls + '">' +
          '<div class="acl-verdict-head">' +
            '<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">' +
              badgeFn(eff.text, eff.tone) +
              '<span class="acl-verdict-title">' +
                (result.effective_allowed ? "可以想起" : "不会想起") + "：" +
                escHtml(rWin ? windowDisplayName(rWin) : readerKey) + " ← " +
                escHtml(oWin ? windowDisplayName(oWin) : ownerKey) +
              "</span>" +
            "</div>" +
            (actions.length
              ? '<div class="pill-row">' +
                  actions
                    .map(
                      (act) =>
                        '<button class="btn is-sm" type="button" data-checker-act="' + escHtml(act.action) + '"' +
                        ' data-rule-id="' + escHtml(compact(result.explicit_rule_id)) + '">' +
                        escHtml(act.label) + "</button>"
                    )
                    .join("") +
                "</div>"
              : "") +
          "</div>" +
          '<div style="font-size:12px;color:var(--text-2)">' + escHtml(compact(result.reason_zh)) +
            (result.reason_code ? '<span class="acl-step-code">' + escHtml(result.reason_code) + "</span>" : "") +
          "</div>" +
          (result.conditional_note
            ? '<div style="font-size:12px;color:var(--text-2)">' + escHtml(result.conditional_note) + "</div>"
            : "") +
          (steps.length
            ? '<div class="acl-steps">' +
                steps
                  .map((step) => {
                    const markCls = step.passed === true ? "is-ok" : step.passed === false ? "is-deny" : "is-skip";
                    const markChar = step.matched ? "★" : step.passed === true ? "✓" : step.passed === false ? "×" : "·";
                    return (
                      '<div class="acl-step' + (step.matched ? " is-matched" : "") + '">' +
                        '<span class="acl-step-mark ' + markCls + '">' + markChar + "</span>" +
                        "<div><b>" + escHtml(step.title_zh) + "</b>" +
                          '<span class="acl-step-code">' + escHtml(step.code) + "</span>" +
                          '<div style="margin-top:2px">' + escHtml(step.detail_zh) + "</div>" +
                        "</div>" +
                      "</div>"
                    );
                  })
                  .join("") +
              "</div>"
            : "") +
        "</div>";
    }

    return cardFn(
      "🔍 连通性自检器",
      "测一测：在某个窗口聊天时，到底能不能想起另一个窗口的事，以及命中了哪一层规则",
      '<div class="acl-checker-row">' +
        '<span class="acl-checker-text">在</span>' +
        '<select id="aclCheckerReader" class="acl-checker-select" aria-label="当前聊天窗口（读取方）">' + optHtml(readerKey) + "</select>" +
        '<span class="acl-checker-text">聊天时，能否想起</span>' +
        '<select id="aclCheckerOwner" class="acl-checker-select" aria-label="记忆来源窗口（被读方）">' + optHtml(ownerKey) + "</select>" +
        '<span class="acl-checker-text">的事？</span>' +
        '<button class="btn is-sm" type="button" id="aclCheckerSwap" title="互换读写方向">⇄ 互换</button>' +
        '<button class="btn is-sm is-primary" type="button" id="aclCheckerRun">查看判定链路</button>' +
      "</div>" +
      verdictHtml
    );
  }

  function buildMatrixTableAndPager(model, host) {
    const { part, effMap, ruleMap, selected } = model;
    const emptyFn = host.emptyState;
    const selKey = selected ? winKey(selected.scope, selected.id) : "";

    let candidates = uiState.matrixIncludeSystem ? part.allWindows.slice() : part.realWindows.slice();
    if (uiState.matrixOnlyRuled) {
      candidates = candidates.filter((w) => {
        const k = winKey(w.scope, w.id);
        return (part.outDeg[k] || 0) + (part.inDeg[k] || 0) > 0;
      });
    }
    candidates = filterWindowsByQuery(candidates, uiState.matrixQuery);

    const totalPages = Math.max(1, Math.ceil(candidates.length / MATRIX_PAGE_SIZE));
    if (uiState.matrixPage >= totalPages) uiState.matrixPage = totalPages - 1;
    if (uiState.matrixPage < 0) uiState.matrixPage = 0;
    const pageStart = uiState.matrixPage * MATRIX_PAGE_SIZE;
    const shown = candidates.slice(pageStart, pageStart + MATRIX_PAGE_SIZE);

    let matrixHtml = "";
    if (!shown.length) {
      matrixHtml = emptyFn("当前筛选下没有可展示的窗口", "尝试关闭“仅看有规则”或清空搜索词。");
    } else {
      const colsStyle = "--mx-cols:" + shown.length;
      const headRow =
        '<div class="acl-mx-corner"><span>记忆来源 ↓</span><span>＼ 读取方 →</span></div>' +
        shown
          .map((win, c) => {
            const name = windowDisplayName(win);
            const meta = windowCategoryMeta(win);
            const idTail = compact(win.id).slice(-4);
            return (
              '<div class="acl-mx-ch" data-c="' + c + '" title="' + escHtml(name + " (" + win.id + ")") + '">' +
                "<b>" + escHtml(clipText(name, 7)) + "</b>" +
                '<span><i style="background:' + meta.dotColor + '"></i>' + escHtml(meta.shortTag + "·" + idTail) + "</span>" +
              "</div>"
            );
          })
          .join("");

      const bodyRows = shown
        .map((owner, r) => {
          const ok = winKey(owner.scope, owner.id);
          const oName = windowDisplayName(owner);
          const oMeta = windowCategoryMeta(owner);
          const rowHead =
            '<button class="acl-mx-rh' + (ok === selKey ? " is-sel" : "") + '" type="button" data-r="' + r +
            '" data-acl-jump-win="' + escHtml(ok) + '" title="点击切到「' + escHtml(oName) + '」场景视图">' +
              '<i style="background:' + oMeta.dotColor + '"></i>' +
              "<b>" + escHtml(oName) + "</b>" +
              "<em>" + escHtml(host.fmtInt(owner.memory_count)) + "</em>" +
            "</button>";

          const cells = shown
            .map((reader, c) => {
              if (r === c) {
                return '<div class="acl-mx-cell" data-eff="self">自身</div>';
              }
              const rk = winKey(reader.scope, reader.id);
              const pairKey = ok + ">" + rk;
              const verdict = effMap[pairKey];
              const rule = ruleMap[pairKey];
              const effState = verdict ? compact(verdict.effective_state) : rule ? (rule.effect === "deny" ? "explicit_deny" : "explicit_allow") : "implicit_deny";
              const rName = windowDisplayName(reader);
              const reasonZh = compact(verdict && verdict.reason_zh) || "点击查看或修改该方向权限";
              return (
                '<button class="acl-mx-cell" type="button" data-eff="' + escHtml(effState) + '"' +
                  ' data-r="' + r + '" data-c="' + c + '"' +
                  ' data-owner-key="' + escHtml(ok) + '" data-reader-key="' + escHtml(rk) + '"' +
                  ' data-owner-name="' + escHtml(oName) + '" data-reader-name="' + escHtml(rName) + '"' +
                  ' data-reason="' + escHtml(reasonZh) + '"' +
                  (rule ? ' data-rule-id="' + escHtml(rule.id) + '" data-explicit="' + escHtml(rule.effect) + '"' : ' data-explicit=""') +
                  ' aria-label="在 ' + escHtml(rName) + " 聊天时读取 " + escHtml(oName) + "：" + escHtml(reasonZh) + '">' +
                  renderGlyph(effState) +
                "</button>"
              );
            })
            .join("");
          return rowHead + cells;
        })
        .join("");

      matrixHtml =
        '<div class="acl-mx-ribbon" id="aclMxRibbon">悬停任意格子可实时查看生效原因；点击格子可弹出安全操作菜单（不会误触连点）。</div>' +
        '<div class="acl-mx-scroll"><div class="acl-mx" id="aclMxGrid" style="' + colsStyle + '">' + headRow + bodyRows + "</div></div>";
    }

    const pager =
      totalPages > 1
        ? '<div class="pill-row" style="align-items:center;margin-left:auto">' +
            '<button class="pill" type="button" data-mx-page="' + (uiState.matrixPage - 1) + '"' + (uiState.matrixPage <= 0 ? " disabled" : "") + ">‹ 上一页</button>" +
            '<span style="font-size:11.5px;color:var(--text-3)">第 ' + (uiState.matrixPage + 1) + " / " + totalPages + " 页（共 " + candidates.length + " 个窗口）</span>" +
            '<button class="pill" type="button" data-mx-page="' + (uiState.matrixPage + 1) + '"' + (uiState.matrixPage >= totalPages - 1 ? " disabled" : "") + ">下一页 ›</button>" +
          "</div>"
        : '<span style="font-size:11.5px;color:var(--text-3);margin-left:auto">展示全部 ' + shown.length + " 个匹配窗口</span>";

    return { matrixHtml, pager };
  }

  function renderMatrixView(model, host) {
    const { part } = model;
    const cardFn = host.card;
    const { matrixHtml, pager } = buildMatrixTableAndPager(model, host);

    const legend =
      '<div class="acl-legend">' +
        '<span class="acl-legend-item"><span class="acl-legend-sample" style="background:var(--acl-allow-bg);border:1px solid var(--acl-allow-border)">' + renderGlyph("explicit_allow") + "</span>显式允许</span>" +
        '<span class="acl-legend-item"><span class="acl-legend-sample" style="background:var(--acl-allow-bg);border:1px solid var(--acl-allow-border)">' + renderGlyph("explicit_allow_redundant") + "</span>冗余允许（默认已通）</span>" +
        '<span class="acl-legend-item"><span class="acl-legend-sample" style="background:var(--acl-allow-soft);border:1px dashed var(--acl-allow-dash)">' + renderGlyph("implicit_allow") + "</span>默认策略可读</span>" +
        '<span class="acl-legend-item"><span class="acl-legend-sample" style="background:var(--acl-deny-bg);border:1px solid var(--acl-deny-border)">' + renderGlyph("explicit_deny") + "</span>显式拒绝</span>" +
        '<span class="acl-legend-item"><span class="acl-legend-sample" style="background:var(--surface-2);border:1px dashed var(--border-strong)">' + renderGlyph("implicit_deny") + "</span>默认隔离</span>" +
        '<span class="acl-legend-item"><span class="acl-legend-sample" style="background:var(--surface-3);border:1px dotted var(--border-strong)">' + renderGlyph("blocked_topology") + "</span>关闭 / 内部归档</span>" +
      "</div>";

    const matrixCard = cardFn(
      "全局生效矩阵",
      "每一格直接呈现「实际生效结果」——再也不用猜灰色空格到底通不通",
      '<div class="acl-toolbar">' +
        '<div class="pill-row">' +
          '<button class="pill' + (!uiState.matrixIncludeSystem ? " is-active" : "") + '" type="button" data-mx-filter="real">仅真实聊天 (' + part.realWindows.length + ")</button>" +
          '<button class="pill' + (uiState.matrixIncludeSystem ? " is-active" : "") + '" type="button" data-mx-filter="all">含系统/临时 (' + part.allWindows.length + ")</button>" +
          '<button class="pill' + (uiState.matrixOnlyRuled ? " is-active" : "") + '" type="button" data-mx-filter="ruled">仅看有规则</button>' +
        "</div>" +
        '<input id="aclMxSearch" class="acl-search-input" type="search" placeholder="筛选矩阵窗口名或 ID" value="' + escHtml(uiState.matrixQuery) + '" />' +
        '<div id="aclMxPagerWrap" style="margin-left:auto;display:flex;align-items:center">' + pager + "</div>" +
      "</div>" +
      '<div id="aclMxContentWrap">' + matrixHtml + "</div>" +
      legend
    );

    return '<div class="grid" style="gap:14px">' + renderCheckerCard(model, host) + matrixCard + "</div>";
  }

  function renderScopeControlCard(scopeControl, host) {
    const sw = (key, label) =>
      '<label class="switch"><input type="checkbox" data-scope-control="' + key + '"' +
      (scopeControl[key] ? " checked" : "") + ' /><span class="switch-track"></span><span>' + escHtml(label) + "</span></label>";

    const body =
      '<div class="acl-scope-table">' +
        '<div class="acl-scope-th">范围</div>' +
        '<div class="acl-scope-th">捕获新记忆</div>' +
        '<div class="acl-scope-th">参与记忆召回</div>' +
        '<div class="acl-scope-th">参与跨窗权限拓扑</div>' +
        '<div class="acl-scope-row-label"><span class="acl-win-dot" style="background:var(--c-private)"></span>私聊</div>' +
        sw("private_capture_enabled", "私聊捕获") +
        sw("private_recall_enabled", "私聊召回") +
        sw("private_topology_enabled", "私聊参与拓扑") +
        '<div class="acl-scope-row-label"><span class="acl-win-dot" style="background:var(--c-group)"></span>群聊</div>' +
        sw("group_capture_enabled", "群聊捕获") +
        sw("group_recall_enabled", "群聊召回") +
        sw("group_topology_enabled", "群聊参与拓扑") +
      "</div>";

    return host.card(
      "全局范围总开关（scope_control）",
      "关闭只停用对应能力、不删除已有记忆；关闭「参与拓扑」后该范围的跨窗放行将全部停用",
      body,
      '<button class="btn is-sm is-primary" type="button" id="aclScopeSave">保存范围开关</button>'
    );
  }

  function buildModel(data) {
    const part = partitionWindows(data.windows, data.rules);
    const effMap = indexEffectivePairs(data.effective_pairs);
    const ruleMap = indexRules(data.rules);
    const policyMap = indexPolicies(data.policies);

    // Ensure valid selected window (prefer real window with highest memory_count)
    if (!part.byKey[uiState.selected]) {
      const first = part.realWindows[0] || part.allWindows[0] || null;
      uiState.selected = first ? winKey(first.scope, first.id) : "";
    }
    const selected = part.byKey[uiState.selected] || null;

    // Ensure valid checker selections (default to 2 distinct real windows)
    const checkerPool = part.realWindows.length >= 2 ? part.realWindows : part.allWindows;
    if (!part.byKey[uiState.checkerReader] && checkerPool[0]) {
      uiState.checkerReader = winKey(checkerPool[0].scope, checkerPool[0].id);
    }
    if (!part.byKey[uiState.checkerOwner] && checkerPool[1]) {
      uiState.checkerOwner = winKey(checkerPool[1].scope, checkerPool[1].id);
    } else if (!part.byKey[uiState.checkerOwner] && checkerPool[0]) {
      uiState.checkerOwner = winKey(checkerPool[0].scope, checkerPool[0].id);
    }

    return { data, part, effMap, ruleMap, policyMap, selected };
  }

  function render(data, host) {
    const model = buildModel(data);
    const { part } = model;
    const diag = data.diagnostics || {};
    const stats = diag.real_pair_stats || {};
    const rules = Array.isArray(data.rules) ? data.rules : [];
    const policies = Array.isArray(data.policies) ? data.policies : [];
    const redundantCnt = (diag.redundant_rule_ids || []).length;
    const denyCnt = rules.filter((r) => compact(r.effect) === "deny").length;

    const kpiRow =
      '<div class="kpi-row">' +
        host.kpi(
          "真实聊天窗口",
          host.fmtInt(part.realWindows.length),
          part.systemWindows.length ? "另收纳 " + host.fmtInt(part.systemWindows.length) + " 个系统/临时" : "全部为真实聊天",
          "fact"
        ) +
        host.kpi(
          "跨窗口实际互通",
          host.fmtInt(stats.effective_allowed_pairs || 0) + " / " + host.fmtInt(stats.total_directed_pairs || 0),
          "显式 " + host.fmtInt(stats.explicit_allow_pairs || 0) + " · 默认 " + host.fmtInt(stats.implicit_allow_pairs || 0),
          "group"
        ) +
        host.kpi(
          "显式权限规则",
          host.fmtInt(rules.length),
          redundantCnt ? "含 " + host.fmtInt(redundantCnt) + " 条可清理冗余规则" : "拒绝 " + host.fmtInt(denyCnt) + " 条",
          redundantCnt ? "gold" : denyCnt ? "relation" : "accent"
        ) +
        host.kpi(
          "单窗自定义策略",
          host.fmtInt(policies.length),
          "未设置沿用范围默认",
          "accent"
        ) +
      "</div>";

    const modeBar =
      '<div class="acl-mode-bar">' +
        '<div class="acl-tabs" role="tablist" aria-label="权限拓扑视图模式">' +
          '<button class="acl-tab' + (uiState.mode === "window" ? " is-active" : "") + '" type="button" role="tab" aria-selected="' +
            (uiState.mode === "window" ? "true" : "false") + '" data-acl-mode="window">' +
            '按窗口配置 <span class="acl-tab-tag">推荐萌新</span></button>' +
          '<button class="acl-tab' + (uiState.mode === "matrix" ? " is-active" : "") + '" type="button" role="tab" aria-selected="' +
            (uiState.mode === "matrix" ? "true" : "false") + '" data-acl-mode="matrix">' +
            "全局矩阵 · 自检器</button>" +
        "</div>" +
        '<span class="acl-metaphor-tip">💡 把每个聊天想成一间带记事本的房间：这里决定在 A 聊天时，她能不能翻看 B 的记事本。</span>' +
      "</div>";

    const bodyHtml = uiState.mode === "matrix" ? renderMatrixView(model, host) : renderWindowView(model, host);

    return (
      '<div class="acl-root">' +
        modeBar +
        kpiRow +
        renderScenePresetsDeck(model, host) +
        renderStrategyDeck(model, host) +
        renderBaselineBar(data.visibility_defaults || {}, host.badge) +
        renderDiagnosticsBanner(diag) +
        bodyHtml +
        renderScopeControlCard(data.scope_control || {}, host) +
      "</div>"
    );
  }

  /* ------------------------------------------------------------
     交互层：弹窗预览（Dry-Run）、锚定 Popover、零闪烁局部刷新
     ------------------------------------------------------------ */
  const activeModalClosers = new Set();

  function aclImeNowMs() {
    return typeof performance !== "undefined" && typeof performance.now === "function"
      ? performance.now()
      : Date.now();
  }
  function createAclImeState() {
    const eng = root && root.MemorySearchEngine;
    if (eng && typeof eng.createImeState === "function") return eng.createImeState();
    return { composing: false, lastCompositionEndAt: 0 };
  }
  function markAclImeStart(st) {
    const eng = root && root.MemorySearchEngine;
    if (eng && typeof eng.markImeCompositionStart === "function") return eng.markImeCompositionStart(st);
    if (st && typeof st === "object") st.composing = true;
  }
  function markAclImeEnd(st) {
    const eng = root && root.MemorySearchEngine;
    if (eng && typeof eng.markImeCompositionEnd === "function") return eng.markImeCompositionEnd(st);
    if (st && typeof st === "object") {
      st.composing = false;
      st.lastCompositionEndAt = aclImeNowMs();
    }
  }
  function isAclImeComposing(ev, st) {
    const eng = root && root.MemorySearchEngine;
    if (eng && typeof eng.isImeComposing === "function") return eng.isImeComposing(ev, st);
    if (ev && (ev.isComposing || ev.keyCode === 229 || ev.key === "Process")) return true;
    if (!st) return false;
    if (typeof st === "boolean") return st;
    if (st.composing) return true;
    if (st.lastCompositionEndAt > 0) {
      const key = String((ev && ev.key) || "");
      if (key === "Enter" || key === "Escape") {
        if (aclImeNowMs() - st.lastCompositionEndAt <= 80) {
          return true;
        }
        st.lastCompositionEndAt = 0;
      } else if (key) {
        st.lastCompositionEndAt = 0;
      }
    }
    return false;
  }

  function getAclModalFocusables(container) {
    if (!container || typeof container.querySelectorAll !== "function") return [];
    const sel = 'button:not([disabled]), [href], input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
    return Array.from(container.querySelectorAll(sel)).filter((el) => {
      if (!el || el.hidden) return false;
      if (typeof el.closest === "function" && el.closest("[hidden]")) return false;
      return true;
    });
  }

  function openModal(title, bodyHtml, footerHtml, onMount) {
    closeActiveModals();
    const prevFocus = typeof document !== "undefined" ? document.activeElement : null;
    const overlay = document.createElement("div");
    overlay.className = "acl-modal-overlay";
    overlay.dataset.aclModal = "1";
    overlay.innerHTML =
      '<div class="acl-modal" role="dialog" aria-modal="true" aria-label="' + escHtml(title) + '">' +
        '<div class="acl-modal-head"><h3>' + escHtml(title) + '</h3>' +
          '<button class="btn is-sm is-ghost" type="button" data-modal-close>关闭</button></div>' +
        '<div class="acl-modal-body">' + bodyHtml + "</div>" +
        '<div class="acl-modal-foot">' + footerHtml + "</div>" +
      "</div>";
    const modalImeState = createAclImeState();
    const onCompStart = () => markAclImeStart(modalImeState);
    const onCompEnd = () => markAclImeEnd(modalImeState);
    let closed = false;
    const close = () => {
      if (closed) return;
      closed = true;
      activeModalClosers.delete(close);
      if (overlay.parentNode) overlay.parentNode.removeChild(overlay);
      document.removeEventListener("keydown", onEsc);
      document.removeEventListener("compositionstart", onCompStart, true);
      document.removeEventListener("compositionend", onCompEnd, true);
      if (
        prevFocus &&
        typeof prevFocus.focus === "function" &&
        (typeof document === "undefined" || !document.contains || document.contains(prevFocus))
      ) {
        try { prevFocus.focus({ preventScroll: true }); } catch (_) { try { prevFocus.focus(); } catch (__) {} }
      }
    };
    const onEsc = (ev) => {
      if (isAclImeComposing(ev, modalImeState)) return;
      if (ev.key === "Escape") {
        ev.preventDefault();
        if (typeof ev.stopPropagation === "function") ev.stopPropagation();
        close();
        return;
      }
      if (ev.key === "Tab") {
        const focusables = getAclModalFocusables(overlay);
        if (!focusables.length) return;
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        const cur = typeof document !== "undefined" ? document.activeElement : null;
        if (ev.shiftKey) {
          if (!cur || cur === first || !overlay.contains(cur)) {
            ev.preventDefault();
            try { last.focus({ preventScroll: true }); } catch (_) { last.focus(); }
          }
        } else if (!cur || cur === last || !overlay.contains(cur)) {
          ev.preventDefault();
          try { first.focus({ preventScroll: true }); } catch (_) { first.focus(); }
        }
      }
    };
    overlay.addEventListener("click", (ev) => {
      if (ev.target === overlay || ev.target.closest("[data-modal-close]")) close();
    });
    activeModalClosers.add(close);
    document.addEventListener("compositionstart", onCompStart, true);
    document.addEventListener("compositionend", onCompEnd, true);
    document.addEventListener("keydown", onEsc);
    document.body.appendChild(overlay);
    if (typeof onMount === "function") onMount(overlay, close);
    const activeNow = typeof document !== "undefined" ? document.activeElement : null;
    if (!activeNow || !overlay.contains(activeNow)) {
      const focusables = getAclModalFocusables(overlay);
      const first = focusables[0];
      if (first && typeof first.focus === "function") {
        try { first.focus({ preventScroll: true }); } catch (_) { try { first.focus(); } catch (__) {} }
      }
    }
    return close;
  }

  function closeActiveModals() {
    Array.from(activeModalClosers).forEach((closer) => {
      try { closer(); } catch (_) { /* ignore */ }
    });
    activeModalClosers.clear();
    if (typeof document === "undefined") return;
    Array.from(document.querySelectorAll("[data-acl-modal], [data-acl-popover]")).forEach((el) => {
      if (el.parentNode) el.parentNode.removeChild(el);
    });
  }

  async function runDryRunAndConfirm(title, descZh, plan, host) {
    const totalOps =
      (plan.upsert_rules || []).length +
      (plan.delete_rule_ids || []).length +
      (plan.upsert_policies || []).length +
      (plan.delete_policies || []).length;
    if (totalOps === 0) {
      host.toast("当前已经是目标状态，无需任何修改", "ok");
      return;
    }

    let preview;
    try {
      preview = await host.withBusy("正在生成变更预览…", () =>
        host.api.aclBatch(Object.assign({ dry_run: true }, plan))
      );
    } catch (err) {
      host.toast("预览失败：" + (err && err.message ? err.message : "未知错误"), "error");
      return;
    }

    const sum = (preview && preview.summary) || {};
    const pairs = Array.isArray(preview && preview.affected_pairs) ? preview.affected_pairs : [];
    const diffHtml = pairs.length
      ? '<div class="acl-diff-list">' +
          pairs
            .map(
              (p) =>
                '<div class="acl-diff-row">' +
                  "<span><b>" + escHtml(p.reader_name) + "</b> ← " + escHtml(p.owner_name) + "</span>" +
                  "<span>" +
                    (p.before_allowed ? "✅ 可读" : "🚫 不可读") + " → " +
                    (p.after_allowed ? "<b>✅ 可读</b>" : "<b>🚫 不可读</b>") +
                  "</span>" +
                "</div>"
            )
            .join("") +
        "</div>"
      : '<div class="acl-posture-box">本次仅清理或整理规则元数据，<b>不会改变任何一对窗口的实际可读结果</b>。</div>';

    const body =
      '<div style="font-size:12.5px;color:var(--text-2);line-height:1.6">' + escHtml(descZh) + "</div>" +
      '<div class="pill-row">' +
        host.badge("新增/更新规则 " + (sum.upsert_rules || 0) + " 条", "accent") +
        host.badge("删除规则 " + (sum.delete_rules || 0) + " 条", sum.delete_rules ? "warn" : "") +
        host.badge("调整单窗策略 " + (sum.upsert_policies || 0) + " 个", "") +
        host.badge("实际互通变化 " + (sum.effective_access_changes || 0) + " 对", sum.effective_access_changes ? "ok" : "") +
      "</div>" +
      diffHtml;

    const foot =
      '<button class="btn is-sm is-ghost" type="button" data-modal-close>取消</button>' +
      '<button class="btn is-sm is-primary" type="button" id="aclConfirmBatchApply">确认应用变更</button>';

    openModal("变更预览 · " + title, body, foot, (overlay, close) => {
      const btn = overlay.querySelector("#aclConfirmBatchApply");
      if (!btn) return;
      btn.addEventListener("click", async () => {
        close();
        try {
          await host.withBusy("正在原子应用权限变更…", async () => {
            await host.api.aclBatch(Object.assign({ dry_run: false }, plan));
            host.toast("权限方案已生效", "ok");
            await host.refreshInPlace();
          });
        } catch (err) {
          host.toast("应用权限变更失败：" + ((err && err.message) || "请稍后重试"), "error");
        }
      });
    });
  }

  function openPresetWizard(presetId, model, host) {
    const { data, part, selected } = model;
    const vis = data.visibility_defaults || {};

    if (presetId === "cleanup_redundant") {
      const plan = buildPresetPlan("cleanup_redundant", { data });
      runDryRunAndConfirm(
        "清理冗余规则",
        "将删除所有已被当前默认策略覆盖的显式允许规则，让权限表保持清爽易读，不影响任何真实互通效果。",
        plan,
        host
      );
      return;
    }

    if (presetId === "isolate_window" && selected) {
      const name = windowDisplayName(selected);
      const isGroupWithG2P = compact(selected.scope) === "group" && Boolean(vis.allow_group_public_in_private) && part.realPrivates.length > 0;
      const body =
        '<div style="font-size:12.5px;color:var(--text-2);line-height:1.6">将 <b>' + escHtml(name) +
        "</b> 设为「白名单（默认隔离）」并清除相关显式允许规则，使其不再与其他群互通。</div>" +
        (isGroupWithG2P
          ? '<label class="acl-check-card"><input type="checkbox" id="aclIsoBlockPriv" checked />' +
            "<span>同时禁止私聊提起本群（因为全局已开启「私聊可见群公共记忆」，需显式拒绝）</span></label>"
          : "");
      openModal(
        "完全隔离「" + name + "」",
        body,
        '<button class="btn is-sm is-ghost" type="button" data-modal-close>取消</button>' +
          '<button class="btn is-sm is-primary" type="button" id="aclPresetNext">下一步：查看变更预览 ›</button>',
        (overlay, close) => {
          overlay.querySelector("#aclPresetNext").addEventListener("click", () => {
            const cb = overlay.querySelector("#aclIsoBlockPriv");
            const blockPrivate = cb ? cb.checked : false;
            close();
            const plan = buildPresetPlan("isolate_window", { data, target: selected, blockPrivate });
            runDryRunAndConfirm("完全隔离「" + name + "」", "请核对以下生效变化后确认提交：", plan, host);
          });
        }
      );
      return;
    }

    if (presetId === "group_circle") {
      const selKey = selected ? winKey(selected.scope, selected.id) : "";
      const checks = part.realGroups
        .map((g) => {
          const k = winKey(g.scope, g.id);
          const checked = k === selKey ? " checked" : "";
          return (
            '<label class="acl-check-card"><input type="checkbox" name="aclCircleGrp" value="' + escHtml(k) + '"' + checked + " />" +
              "<span>" + escHtml(windowDisplayName(g)) + "</span></label>"
          );
        })
        .join("");
      openModal(
        "组建私密互通群圈",
        '<div style="font-size:12.5px;color:var(--text-2);line-height:1.6">勾选要互相共享记忆的群聊（至少 2 个）。系统会把圈内各群设为「白名单」并两两放行，天然隔绝圈外群与今后新加的群。</div>' +
          '<div class="acl-check-grid">' + checks + "</div>",
        '<button class="btn is-sm is-ghost" type="button" data-modal-close>取消</button>' +
          '<button class="btn is-sm is-primary" type="button" id="aclPresetNext">下一步：查看变更预览 ›</button>',
        (overlay, close) => {
          overlay.querySelector("#aclPresetNext").addEventListener("click", () => {
            const picked = Array.from(overlay.querySelectorAll('input[name="aclCircleGrp"]:checked')).map((i) => i.value);
            if (picked.length < 2) {
              host.toast("请至少勾选 2 个群聊", "error");
              return;
            }
            close();
            const plan = buildPresetPlan("group_circle", { data, memberKeys: picked });
            runDryRunAndConfirm("组建私密互通群圈（" + picked.length + " 群）", "圈内群将互相共享记忆，且对外完全隔离：", plan, host);
          });
        }
      );
      return;
    }

    if ((presetId === "private_read_groups" || presetId === "private_to_groups") && selected) {
      const isRead = presetId === "private_read_groups";
      const effMap = model.effMap;
      const selKey = winKey(selected.scope, selected.id);
      const checks = part.realGroups
        .map((g) => {
          const gk = winKey(g.scope, g.id);
          const v = effMap[isRead ? gk + ">" + selKey : selKey + ">" + gk];
          const checked = v && v.effective_allowed ? " checked" : "";
          return (
            '<label class="acl-check-card"><input type="checkbox" name="aclPrivGrp" value="' + escHtml(gk) + '"' + checked + " />" +
              "<span>" + escHtml(windowDisplayName(g)) + "</span></label>"
          );
        })
        .join("");
      const title = isRead ? "设置私聊可读哪些群" : "允许哪些群想起我的私聊";
      const intro = isRead
        ? "勾选希望在「" + windowDisplayName(selected) + "」私聊里能想起的群聊，未勾选的群将被屏蔽。"
        : "勾选允许回忆「" + windowDisplayName(selected) + "」私聊内容的群聊（仅在您本人发言且直接相关时生效，不会向他人泄露）。";
      openModal(
        title,
        '<div style="font-size:12.5px;color:var(--text-2);line-height:1.6">' + escHtml(intro) + "</div>" +
          '<div class="acl-check-grid">' + checks + "</div>",
        '<button class="btn is-sm is-ghost" type="button" data-modal-close>取消</button>' +
          '<button class="btn is-sm is-primary" type="button" id="aclPresetNext">下一步：查看变更预览 ›</button>',
        (overlay, close) => {
          overlay.querySelector("#aclPresetNext").addEventListener("click", () => {
            const picked = Array.from(overlay.querySelectorAll('input[name="aclPrivGrp"]:checked')).map((i) => i.value);
            close();
            const plan = buildPresetPlan(presetId, { data, target: selected, groupKeys: picked });
            runDryRunAndConfirm(title, "请确认以下生效变更：", plan, host);
          });
        }
      );
      return;
    }

    if (presetId === "unisolate_window" && selected) {
      const name = windowDisplayName(selected);
      const plan = buildPresetPlan("unisolate_window", { data, target: selected });
      runDryRunAndConfirm(
        "恢复「" + name + "」默认互通",
        "将恢复「" + name + "」的群聊默认模式并清除其拒绝规则，使其重新与开放群聊和私聊互通。",
        plan,
        host
      );
    }
  }

  async function runSceneBundleConfirm(bundle, host) {
    const plan = bundle.aclPlan || { upsert_rules: [], delete_rule_ids: [], upsert_policies: [], delete_policies: [] };
    const stValues = bundle.shortTermValues || {};
    const totalAclOps =
      (plan.upsert_rules || []).length +
      (plan.delete_rule_ids || []).length +
      (plan.upsert_policies || []).length +
      (plan.delete_policies || []).length;
    const hasStOps = Object.keys(stValues).length > 0;
    if (totalAclOps === 0 && !hasStOps) {
      host.toast("当前已经是目标方案，无需修改", "ok");
      return;
    }

    let preview = null;
    if (totalAclOps > 0) {
      try {
        preview = await host.withBusy("正在生成场景变更预览…", () =>
          host.api.aclBatch(Object.assign({ dry_run: true }, plan))
        );
      } catch (err) {
        host.toast("预览失败：" + (err && err.message ? err.message : "未知错误"), "error");
        return;
      }
    }

    const sum = (preview && preview.summary) || {};
    const pairs = Array.isArray(preview && preview.affected_pairs) ? preview.affected_pairs : [];
    const diffHtml = totalAclOps > 0
      ? pairs.length
        ? '<div class="acl-diff-list">' +
            pairs
              .map(
                (p) =>
                  '<div class="acl-diff-row">' +
                    "<span><b>" + escHtml(p.reader_name) + "</b> ← " + escHtml(p.owner_name) + "</span>" +
                    "<span>" +
                      (p.before_allowed ? "✅ 可读" : "🚫 不可读") + " → " +
                      (p.after_allowed ? "<b>✅ 可读</b>" : "<b>🚫 不可读</b>") +
                    "</span>" +
                  "</div>"
              )
              .join("") +
          "</div>"
        : '<div class="acl-posture-box">长期记忆规则已处于一致状态，本次将同步更新短期上下文设置。</div>'
      : '<div class="acl-posture-box">长期记忆规则无需变动，本次仅应用短期上下文与隐私护栏设置。</div>';

    const linesHtml = (bundle.summaryLines || []).length
      ? '<ul class="acl-scene-preview-list">' +
          bundle.summaryLines.map((line) => "<li>" + escHtml(line) + "</li>").join("") +
        "</ul>"
      : "";

    const warnHtml = (bundle.riskWarnings || []).length
      ? '<div class="acl-risk-callout" role="alert">' +
          bundle.riskWarnings.map((w) => "<div><b>⚠️ 风险确认：</b>" + escHtml(w) + "</div>").join("") +
        "</div>"
      : "";

    const body =
      '<div style="font-size:12.5px;color:var(--text-2);line-height:1.6">' + escHtml(bundle.descZh || "") + "</div>" +
      linesHtml +
      warnHtml +
      '<div class="pill-row">' +
        host.badge("规则变更 " + ((sum.upsert_rules || 0) + (sum.delete_rules || 0)) + " 条", "accent") +
        host.badge("单窗策略 " + (sum.upsert_policies || 0) + " 个", "") +
        host.badge("互通变化 " + (sum.effective_access_changes || 0) + " 对", sum.effective_access_changes ? "ok" : "") +
        host.badge("短期配置 " + Object.keys(stValues).length + " 项", hasStOps ? "accent" : "") +
      "</div>" +
      diffHtml;

    const foot =
      '<button class="btn is-sm is-ghost" type="button" data-modal-close>取消</button>' +
      '<button class="btn is-sm is-primary" type="button" id="aclConfirmSceneApply">确认应用此场景方案</button>';

    openModal("场景方案预览 · " + (bundle.title || ""), body, foot, (overlay, close) => {
      const btn = overlay.querySelector("#aclConfirmSceneApply");
      if (!btn) return;
      btn.addEventListener("click", async () => {
        close();
        try {
          await host.withBusy("正在应用长短期场景方案…", async () => {
            if (totalAclOps > 0) {
              await host.api.aclBatch(Object.assign({ dry_run: false }, plan));
            }
            if (hasStOps && host.api && typeof host.api.updateShortTermConfig === "function") {
              await host.api.updateShortTermConfig(stValues);
            }
            host.toast("场景方案已生效", "ok");
            await host.refreshInPlace();
          });
        } catch (err) {
          host.toast("应用方案失败：" + ((err && err.message) || "请稍后重试"), "error");
        }
      });
    });
  }

  function openScenePresetAction(sceneId, model, host) {
    const { data, part, effMap } = model;
    if (sceneId === "recommended" || sceneId === "strict_isolated") {
      const bundle = buildScenePresetBundle(sceneId, { data });
      runSceneBundleConfirm(bundle, host);
      return;
    }

    if (sceneId === "trusted_circle") {
      const st = normalizeShortTermContext(data.short_term_context);
      const groups = part.realGroups;
      const privates = part.realPrivates;
      const initMode = st.trusted_group_recent_private_mode === "recent_turns" ? "recent_turns" : "summary_only";
      const checks = groups.length
        ? groups
            .map((g) => {
              const gk = winKey("group", g.id);
              const anyAllowed = privates.some((p) => {
                const pk = winKey("private", p.id);
                const v = effMap[pk + ">" + gk];
                return Boolean(v && v.effective_allowed);
              });
              return (
                '<label class="acl-check-card"><input type="checkbox" name="aclSceneTrustedGrp" value="' + escHtml(gk) + '"' + (anyAllowed ? " checked" : "") + " />" +
                  "<span>" + escHtml(windowDisplayName(g)) + "</span></label>"
              );
            })
            .join("")
        : '<div class="acl-posture-box">当前暂无真实群聊窗口；仍可先预设信任群短期承接档位与隐私护栏，日后加群授权后即自动生效。</div>';

      const modalBody =
        '<div style="font-size:12.5px;color:var(--text-2);line-height:1.6">勾选信任的亲友小群：将放行<b>私聊 ↔ 信任群</b>长短期双向记忆，未勾选的群继续与私聊严格隔离。</div>' +
        '<div class="acl-check-grid">' + checks + "</div>" +
        '<div class="acl-trusted-guard-box">' +
          '<div class="acl-trusted-guard-head">' +
            "<div><strong>信任群短期承接近期私聊档位</strong><small>选择在信任群聊天时如何带入你刚才的私聊上下文</small></div>" +
            '<div class="acl-shortterm-seg" role="radiogroup" aria-label="亲友群短期私聊档位" data-modal-st-mode-group>' +
              '<button class="acl-shortterm-seg-btn' + (initMode === "off" ? " is-active" : "") + '" type="button" role="radio" aria-checked="' + (initMode === "off" ? "true" : "false") + '" data-modal-st-mode="off">仅长期</button>' +
              '<button class="acl-shortterm-seg-btn' + (initMode === "summary_only" ? " is-active" : "") + '" type="button" role="radio" aria-checked="' + (initMode === "summary_only" ? "true" : "false") + '" data-modal-st-mode="summary_only" data-tone="accent">仅安全摘要</button>' +
              '<button class="acl-shortterm-seg-btn' + (initMode === "recent_turns" ? " is-active" : "") + '" type="button" role="radio" aria-checked="' + (initMode === "recent_turns" ? "true" : "false") + '" data-modal-st-mode="recent_turns" data-tone="warn">近期完整轮次</button>' +
            "</div>" +
          "</div>" +
          '<div class="acl-guard-switches">' +
            '<div class="acl-guard-item">' +
              '<label class="acl-toggle-row">' +
                '<input type="checkbox" id="aclModalOwnerOnly"' + (st.trusted_group_recent_private_owner_only ? " checked" : "") + " />" +
                "<span><strong>仅限主人本人发言时承接近期私聊</strong><small>默认开启（推荐）：仅当主人本人在群内发言时才承接近期私聊。</small></span>" +
              "</label>" +
              '<div class="acl-risk-callout" id="aclModalOwnerRisk" role="alert"' + (st.trusted_group_recent_private_owner_only ? " hidden" : "") + ">" +
                "<strong>⚠️ 风险提示：</strong>" + escHtml(TRUSTED_OWNER_ONLY_RISK_ZH) +
              "</div>" +
            "</div>" +
            '<div class="acl-guard-item">' +
              '<label class="acl-toggle-row">' +
                '<input type="checkbox" id="aclModalRedact"' + (st.trusted_group_recent_private_redact ? " checked" : "") + " />" +
                "<span><strong>承接近期私聊时自动脱敏隐私信息</strong><small>默认开启（推荐）：自动脱敏手机号、证件号、邮箱与密钥。</small></span>" +
              "</label>" +
              '<div class="acl-risk-callout" id="aclModalRedactRisk" role="alert"' + (st.trusted_group_recent_private_redact ? " hidden" : "") + ">" +
                "<strong>⚠️ 风险提示：</strong>" + escHtml(TRUSTED_REDACT_RISK_ZH) +
              "</div>" +
            "</div>" +
          "</div>" +
        "</div>";

      openModal(
        "配置亲友小群双向互通",
        modalBody,
        '<button class="btn is-sm is-ghost" type="button" data-modal-close>取消</button>' +
          '<button class="btn is-sm is-primary" type="button" id="aclSceneTrustedNext">下一步：查看变更预览 ›</button>',
        (overlay, close) => {
          let chosenMode = initMode;
          const modeBtns = Array.from(overlay.querySelectorAll("[data-modal-st-mode]"));
          modeBtns.forEach((btn) => {
            btn.addEventListener("click", () => {
              chosenMode = btn.dataset.modalStMode || "summary_only";
              modeBtns.forEach((b) => {
                const active = b === btn;
                b.classList.toggle("is-active", active);
                b.setAttribute("aria-checked", active ? "true" : "false");
              });
            });
          });
          const ownerCb = overlay.querySelector("#aclModalOwnerOnly");
          const ownerRisk = overlay.querySelector("#aclModalOwnerRisk");
          if (ownerCb && ownerRisk) {
            ownerCb.addEventListener("change", () => { ownerRisk.hidden = ownerCb.checked; });
          }
          const redactCb = overlay.querySelector("#aclModalRedact");
          const redactRisk = overlay.querySelector("#aclModalRedactRisk");
          if (redactCb && redactRisk) {
            redactCb.addEventListener("change", () => { redactRisk.hidden = redactCb.checked; });
          }
          const nextBtn = overlay.querySelector("#aclSceneTrustedNext");
          if (nextBtn) {
            nextBtn.addEventListener("click", () => {
              const picked = Array.from(overlay.querySelectorAll('input[name="aclSceneTrustedGrp"]:checked')).map((i) => i.value);
              const ownerOnly = ownerCb ? ownerCb.checked : true;
              const redact = redactCb ? redactCb.checked : true;
              close();
              const bundle = buildScenePresetBundle("trusted_circle", {
                data,
                groupKeys: picked,
                privateMode: chosenMode,
                ownerOnly,
                redact,
              });
              runSceneBundleConfirm(bundle, host);
            });
          }
        }
      );
    }
  }

  function openStrategyAction(actionId, model, host) {
    const { data, part, effMap, policyMap } = model;

    if (actionId === "group_circle") {
      openPresetWizard("group_circle", model, host);
      return;
    }

    if (actionId === "global_groups_all_open") {
      const isolatedCount = part.realGroups.filter((g) => {
        const pol = policyMap[winKey("group", g.id)];
        return Boolean(pol && compact(pol.read_mode) === "whitelist" && compact(pol.share_mode) === "whitelist");
      }).length;
      if (isolatedCount > 0) {
        openModal(
          "群聊记忆全部互通",
          '<div style="font-size:12.5px;color:var(--text-2);line-height:1.6">将清除群间拒绝规则并让真实群聊互相共享公共记忆。</div>' +
            '<label class="acl-check-card"><input type="checkbox" id="aclKeepIsolated" />' +
            "<span>保留当前已单独隔离的 " + isolatedCount + " 个群聊不动（仅互通其余群聊）</span></label>",
          '<button class="btn is-sm is-ghost" type="button" data-modal-close>取消</button>' +
            '<button class="btn is-sm is-primary" type="button" id="aclStratNext">下一步：查看变更预览 ›</button>',
          (overlay, close) => {
            overlay.querySelector("#aclStratNext").addEventListener("click", () => {
              const keep = Boolean(overlay.querySelector("#aclKeepIsolated") && overlay.querySelector("#aclKeepIsolated").checked);
              close();
              const plan = buildPresetPlan("global_groups_all_open", { data, keepIsolated: keep });
              runDryRunAndConfirm(
                keep ? "非隔离群聊全部互通" : "全部真实群聊记忆互通",
                "请核对以下实际生效变化后确认提交：",
                plan,
                host
              );
            });
          }
        );
      } else {
        const plan = buildPresetPlan("global_groups_all_open", { data, keepIsolated: false });
        runDryRunAndConfirm(
          "群聊记忆全部互通",
          "将清除所有真实群之间的拒绝与冗余规则，使全部真实群聊互相共享公共记忆。",
          plan,
          host
        );
      }
      return;
    }

    if (actionId === "global_groups_all_isolated") {
      const plan = buildPresetPlan("global_groups_all_isolated", { data });
      runDryRunAndConfirm(
        "群聊全部互相隔离",
        "将所有真实群聊切换为「白名单（默认隔离）」并清除群间显式允许规则，从此各群互不串话（不影响单窗捕获/召回三态开关）。",
        plan,
        host
      );
      return;
    }

    if (actionId === "global_private_read_all_groups") {
      const plan = buildPresetPlan("global_private_read_all_groups", { data });
      runDryRunAndConfirm(
        "私聊可读取全部群聊记忆",
        "将解除所有「群聊 → 私聊」的屏蔽规则（或在全局开关关闭时补齐允许规则），使私聊能够想起全部真实群聊的公共记忆。",
        plan,
        host
      );
      return;
    }

    if (actionId === "global_private_read_no_groups") {
      const plan = buildPresetPlan("global_private_read_no_groups", { data });
      runDryRunAndConfirm(
        "私聊不读任何群聊",
        "将屏蔽所有「群聊 → 私聊」方向的记忆流向，在私聊聊天时不再提起任何群聊里的事。",
        plan,
        host
      );
      return;
    }

    if (actionId === "global_block_private_to_groups") {
      const plan = buildPresetPlan("global_block_private_to_groups", { data });
      runDryRunAndConfirm(
        "群聊不可见私聊记忆（一键安全收口）",
        "将撤回所有「私聊 → 群聊」方向的显式允许规则，确保任何群聊都不会引用私聊记忆。",
        plan,
        host
      );
      return;
    }

    if (actionId === "global_private_pick_groups" || actionId === "global_pick_private_to_groups") {
      const isRead = actionId === "global_private_pick_groups";
      const privates = part.realPrivates;
      const groups = part.realGroups;
      if (!privates.length || !groups.length) return;
      const checks = groups
        .map((g) => {
          const gk = winKey("group", g.id);
          const anyAllowed = privates.some((p) => {
            const pk = winKey("private", p.id);
            const v = effMap[isRead ? gk + ">" + pk : pk + ">" + gk];
            return Boolean(v && v.effective_allowed);
          });
          return (
            '<label class="acl-check-card"><input type="checkbox" name="aclStratGrp" value="' + escHtml(gk) + '"' + (anyAllowed ? " checked" : "") + " />" +
              "<span>" + escHtml(windowDisplayName(g)) + "</span></label>"
          );
        })
        .join("");
      const title = isRead ? "选择私聊可读哪些群" : "选择允许哪些群参考私聊";
      const intro = isRead
        ? "勾选希望私聊可以读取记忆的群聊，未勾选的群将自动对私聊屏蔽。"
        : "勾选允许在「私聊本人发言且话题直接相关」时参考私聊记忆的群聊（🛡️ 隐私护栏会阻止向群里其他人泄露私聊）。";
      openModal(
        title,
        '<div style="font-size:12.5px;color:var(--text-2);line-height:1.6">' + escHtml(intro) + "</div>" +
          '<div class="acl-check-grid">' + checks + "</div>",
        '<button class="btn is-sm is-ghost" type="button" data-modal-close>取消</button>' +
          '<button class="btn is-sm is-primary" type="button" id="aclStratNext">下一步：查看变更预览 ›</button>',
        (overlay, close) => {
          overlay.querySelector("#aclStratNext").addEventListener("click", () => {
            const picked = Array.from(overlay.querySelectorAll('input[name="aclStratGrp"]:checked')).map((i) => i.value);
            close();
            const plan = buildPresetPlan(actionId, { data, groupKeys: picked });
            runDryRunAndConfirm(title, "请核对以下生效变化后确认提交：", plan, host);
          });
        }
      );
      return;
    }

    if (actionId === "global_privates_all_isolated") {
      const plan = buildPresetPlan("global_privates_all_isolated", { data });
      runDryRunAndConfirm(
        "全部私聊互相隔离",
        "将清除所有跨私聊显式允许规则并恢复白名单隔离模式，确保不同私聊用户的记忆彼此独立。",
        plan,
        host
      );
      return;
    }

    if (actionId === "focus_private_sharing") {
      if (part.realPrivates.length) {
        uiState.mode = "window";
        uiState.scopeFilter = "private";
        if (!model.selected || compact(model.selected.scope) !== "private" || isSystemWindow(model.selected)) {
          uiState.selected = winKey("private", part.realPrivates[0].id);
        }
        host.rerenderLocal(data);
        host.toast("已切到私聊视图，请按需勾选单个对象（建议仅开目标窗口，避免全开串味）", "ok");
      }
    }
  }

  function mount(node, data, host) {
    const model = buildModel(data);
    const $ = host.$;
    const $$ = host.$$;

    const closePopovers = () => {
      if (typeof document === "undefined") return;
      Array.from(document.querySelectorAll("[data-acl-popover]")).forEach((el) => {
        if (el.parentNode) el.parentNode.removeChild(el);
      });
    };
    const onDocClick = (ev) => {
      if (!ev.target.closest("[data-acl-popover]") && !ev.target.closest(".acl-mx-cell")) {
        closePopovers();
      }
    };
    const onDocKey = (ev) => {
      if (ev.key === "Escape") closePopovers();
    };
    if (typeof document !== "undefined") {
      document.addEventListener("click", onDocClick);
      document.addEventListener("keydown", onDocKey);
    }
    if (typeof host.registerCleanup === "function") {
      host.registerCleanup(() => {
        closePopovers();
        closeActiveModals();
        if (typeof document !== "undefined") {
          document.removeEventListener("click", onDocClick);
          document.removeEventListener("keydown", onDocKey);
        }
      });
    }

    if (typeof host.bindSmoothDetails === "function") {
      host.bindSmoothDetails(node);
    }

    // Mode tabs
    $$("[data-acl-mode]", node).forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextMode = btn.dataset.aclMode === "matrix" ? "matrix" : "window";
        if (uiState.mode === nextMode) return;
        uiState.mode = nextMode;
        host.rerenderLocal(data);
      });
    });

    // Dismiss diagnostics banner
    const dismissBtn = $("#aclDismissDiag", node);
    if (dismissBtn) {
      dismissBtn.addEventListener("click", () => {
        uiState.diagDismissed = true;
        host.rerenderLocal(data);
      });
    }

    // Diagnostics quick-isolate shortcut
    $$("[data-acl-isolate-key]", node).forEach((btn) => {
      btn.addEventListener("click", () => {
        uiState.selected = btn.dataset.aclIsolateKey;
        uiState.mode = "window";
        const target = model.part.byKey[uiState.selected];
        host.rerenderLocal(data);
        if (target) openPresetWizard("isolate_window", Object.assign({}, model, { selected: target }), host);
      });
    });

    // Top one-click scene preset cards
    $$("[data-acl-scene]", node).forEach((btn) => {
      btn.addEventListener("click", () => {
        openScenePresetAction(btn.dataset.aclScene, model, host);
      });
    });

    // Inline short-term cross-window & trusted-group guardrail controls
    const stInitial = normalizeShortTermContext(data.short_term_context);
    let currentStMode = stInitial.trusted_group_recent_private_mode;
    const stModeBtns = $$("[data-st-mode]", node);
    stModeBtns.forEach((btn) => {
      btn.addEventListener("click", () => {
        currentStMode = btn.dataset.stMode || "off";
        stModeBtns.forEach((b) => {
          const active = b === btn;
          b.classList.toggle("is-active", active);
          b.setAttribute("aria-checked", active ? "true" : "false");
        });
      });
    });
    const stOwnerCb = $("#aclStOwnerOnly", node);
    const stOwnerRisk = $("#aclStOwnerRisk", node);
    if (stOwnerCb && stOwnerRisk) {
      stOwnerCb.addEventListener("change", () => {
        stOwnerRisk.hidden = stOwnerCb.checked;
      });
    }
    const stRedactCb = $("#aclStRedact", node);
    const stRedactRisk = $("#aclStRedactRisk", node);
    if (stRedactCb && stRedactRisk) {
      stRedactCb.addEventListener("change", () => {
        stRedactRisk.hidden = stRedactCb.checked;
      });
    }
    const stSaveBtn = $("#aclShortTermSave", node);
    if (stSaveBtn) {
      stSaveBtn.addEventListener("click", async () => {
        const enabledEl = $("#aclStEnabled", node);
        const g2pEl = $("#aclStG2P", node);
        const g2gEl = $("#aclStG2G", node);
        const minsEl = $("#aclStMinutes", node);
        const rawMinsText = minsEl ? String(minsEl.value == null ? "" : minsEl.value).trim() : "";
        const fallbackMins = Number.isFinite(stInitial.cross_window_recent_minutes)
          ? stInitial.cross_window_recent_minutes
          : SHORT_TERM_DEFAULTS.cross_window_recent_minutes;
        const rawMins = rawMinsText === "" ? fallbackMins : Number(rawMinsText);
        const clampedMins = Number.isFinite(rawMins)
          ? Math.max(0, Math.min(1440, Math.round(rawMins)))
          : SHORT_TERM_DEFAULTS.cross_window_recent_minutes;
        const values = {
          cross_window_recent_continuity_enabled: enabledEl ? enabledEl.checked : stInitial.cross_window_recent_continuity_enabled,
          cross_window_group_to_private_enabled: g2pEl ? g2pEl.checked : stInitial.cross_window_group_to_private_enabled,
          cross_window_group_to_group_enabled: g2gEl ? g2gEl.checked : stInitial.cross_window_group_to_group_enabled,
          cross_window_recent_minutes: clampedMins,
          trusted_group_recent_private_mode: currentStMode,
          trusted_group_recent_private_owner_only: stOwnerCb ? stOwnerCb.checked : true,
          trusted_group_recent_private_redact: stRedactCb ? stRedactCb.checked : true,
        };
        if (!host.api || typeof host.api.updateShortTermConfig !== "function") {
          host.toast("当前面板版本不支持保存短期上下文设置", "error");
          return;
        }
        try {
          await host.withBusy("正在保存短期上下文与隐私护栏设置…", async () => {
            await host.api.updateShortTermConfig(values);
            host.toast("短期上下文设置已保存并热生效", "ok");
            await host.refreshInPlace();
          });
        } catch (err) {
          host.toast("保存短期上下文设置失败：" + ((err && err.message) || "请稍后重试"), "error");
        }
      });
    }

    // Top quick strategy cards
    $$("[data-acl-strategy]", node).forEach((btn) => {
      btn.addEventListener("click", () => {
        openStrategyAction(btn.dataset.aclStrategy, model, host);
      });
    });

    // Preset wizard buttons
    $$("[data-acl-preset]", node).forEach((btn) => {
      btn.addEventListener("click", () => {
        openPresetWizard(btn.dataset.aclPreset, model, host);
      });
    });

    // Window incoming/outgoing bulk quick-bar
    $$("[data-acl-bulk-dir]", node).forEach((btn) => {
      btn.addEventListener("click", () => {
        if (!model.selected) return;
        const dir = btn.dataset.aclBulkDir === "out" ? "out" : "in";
        const act = compact(btn.dataset.aclBulkAct);
        const selKey = winKey(model.selected.scope, model.selected.id);
        const peers = model.part.realWindows.filter((w) => winKey(w.scope, w.id) !== selKey);
        model.part.systemWindows.forEach((sw) => {
          const sk = winKey(sw.scope, sw.id);
          if (sk === selKey) return;
          if (model.ruleMap[sk + ">" + selKey] || model.ruleMap[selKey + ">" + sk]) peers.push(sw);
        });
        const plan = buildPresetPlan("window_bulk_direction", {
          data,
          target: model.selected,
          direction: dir,
          action: act,
          peers,
        });
        const actLabel = act === "allow" ? "全部设为显式允许" : act === "deny" ? "全部设为显式拒绝" : "全部清除规则并跟随默认";
        const dirLabel = dir === "in" ? "读取其他窗口" : "被其他窗口读取";
        const extraWarn =
          dir === "out" && act === "allow" && compact(model.selected.scope) === "private"
            ? "（提示：私聊分享给群聊仅在本人发言且相关时生效；跨私聊仅共享已总结长期摘要，建议按需开启避免召回串味。）"
            : "";
        runDryRunAndConfirm(
          windowDisplayName(model.selected) + " · " + dirLabel + " · " + actLabel,
          "将对当前列表中的 " + peers.length + " 个对照窗口批量执行「" + actLabel + "」" + extraWarn,
          plan,
          host
        );
      });
    });

    // Jump to memory inspect (for webchat ghost cleanup or system window inspection)
    $$("[data-acl-open-inspect]", node).forEach((btn) => {
      btn.addEventListener("click", () => {
        if (typeof host.openMemoryInspect === "function") {
          host.openMemoryInspect({ scope: "private", q: btn.dataset.aclOpenInspect || "" });
        } else {
          host.toast("请前往左侧「记忆库 → 记忆检视」搜索 " + (btn.dataset.aclOpenInspect || "webchat!"), "ok");
        }
      });
    });
    $$("[data-acl-open-inspect-target]", node).forEach((btn) => {
      btn.addEventListener("click", () => {
        if (typeof host.openMemoryInspect === "function") {
          host.openMemoryInspect({
            scope: btn.dataset.aclOpenInspectScope || "",
            target: btn.dataset.aclOpenInspectTarget || "",
          });
        }
      });
    });

    // Left picker selection & filters
    $$("[data-acl-pick]", node).forEach((btn) => {
      btn.addEventListener("click", () => {
        uiState.selected = btn.dataset.aclPick;
        host.rerenderLocal(data);
      });
    });
    $$("[data-acl-scope]", node).forEach((btn) => {
      btn.addEventListener("click", () => {
        uiState.scopeFilter = btn.dataset.aclScope || "all";
        host.rerenderLocal(data);
      });
    });

    const sysFold = $("#aclSystemFold", node);
    if (sysFold) {
      sysFold.addEventListener("toggle", () => {
        uiState.systemOpen = sysFold.open;
      });
    }
    const webFold = $("#aclWebchatFold", node);
    if (webFold) {
      webFold.addEventListener("toggle", () => {
        uiState.webchatOpen = webFold.open;
      });
    }

    const bindPickerListHandlers = (scopeRoot) => {
      if (!scopeRoot) return;
      $$("[data-acl-pick]", scopeRoot).forEach((btn) => {
        btn.addEventListener("click", () => {
          uiState.selected = btn.dataset.aclPick;
          host.rerenderLocal(data);
        });
      });
      $$("[data-acl-open-inspect]", scopeRoot).forEach((btn) => {
        btn.addEventListener("click", () => {
          if (typeof host.openMemoryInspect === "function") {
            host.openMemoryInspect({ scope: "private", q: btn.dataset.aclOpenInspect || "" });
          } else {
            host.toast("请前往左侧「记忆库 → 记忆检视」搜索 " + (btn.dataset.aclOpenInspect || "webchat!"), "ok");
          }
        });
      });
      const sFold = $("#aclSystemFold", scopeRoot);
      if (sFold) {
        sFold.addEventListener("toggle", () => { uiState.systemOpen = sFold.open; });
      }
      const wFold = $("#aclWebchatFold", scopeRoot);
      if (wFold) {
        wFold.addEventListener("toggle", () => { uiState.webchatOpen = wFold.open; });
      }
    };

    const patchPickerListInPlace = () => {
      const wrap = $("#aclPickerListWrap", node);
      if (!wrap) {
        host.rerenderLocal(data);
        return;
      }
      wrap.innerHTML = renderPickerListMarkup(model, host);
      bindPickerListHandlers(wrap);
    };

    // IME-safe instant search for picker & matrix (localized DOM patch, zero full-page rebuild)
    const bindImeSearch = (inputEl, getVal, setVal, onPatch) => {
      if (!inputEl) return;
      const imeState = createAclImeState();
      let timer = null;
      const commit = () => {
        if (imeState.composing) return;
        const next = inputEl.value.trim();
        if (next === getVal()) return;
        setVal(next);
        onPatch();
      };
      inputEl.addEventListener("compositionstart", () => markAclImeStart(imeState));
      inputEl.addEventListener("compositionend", () => {
        markAclImeEnd(imeState);
        commit();
      });
      inputEl.addEventListener("input", (ev) => {
        if (isAclImeComposing(ev, imeState)) return;
        if (timer) window.clearTimeout(timer);
        timer = window.setTimeout(commit, 160);
      });
      inputEl.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" && !isAclImeComposing(ev, imeState)) {
          if (timer) window.clearTimeout(timer);
          commit();
        }
      });
    };
    bindImeSearch($("#aclPickerSearch", node), () => uiState.query, (v) => { uiState.query = v; }, patchPickerListInPlace);
    bindImeSearch($("#aclMxSearch", node), () => uiState.matrixQuery, (v) => { uiState.matrixQuery = v; uiState.matrixPage = 0; }, () => {
      const contentWrap = $("#aclMxContentWrap", node);
      const pagerWrap = $("#aclMxPagerWrap", node);
      if (!contentWrap || !pagerWrap) {
        host.rerenderLocal(data);
        return;
      }
      const { matrixHtml, pager } = buildMatrixTableAndPager(model, host);
      contentWrap.innerHTML = matrixHtml;
      pagerWrap.innerHTML = pager;
      $$("[data-mx-page]", pagerWrap).forEach((btn) => {
        btn.addEventListener("click", () => {
          uiState.matrixPage = Math.max(0, Number(btn.dataset.mxPage) || 0);
          host.rerenderLocal(data);
        });
      });
      $$("[data-acl-jump-win]", contentWrap).forEach((btn) => {
        btn.addEventListener("click", () => {
          uiState.selected = btn.dataset.aclJumpWin;
          uiState.mode = "window";
          host.rerenderLocal(data);
        });
      });
      if (typeof bindMatrixInteractiveGrid === "function") bindMatrixInteractiveGrid(contentWrap);
    });

    // Copy window ID chip
    $$("[data-acl-copy-id]", node).forEach((btn) => {
      btn.addEventListener("click", async () => {
        const val = btn.dataset.aclCopyId || "";
        let copied = false;
        try {
          if (navigator && navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(val);
            copied = true;
          }
        } catch (_) {}
        if (!copied && typeof document !== "undefined" && document.body) {
          let area = null;
          try {
            area = document.createElement("textarea");
            area.value = val;
            area.setAttribute("readonly", "readonly");
            area.style.position = "fixed";
            area.style.top = "-9999px";
            area.style.left = "-9999px";
            area.style.opacity = "0";
            document.body.appendChild(area);
            area.focus();
            area.select();
            copied = typeof document.execCommand === "function" && Boolean(document.execCommand("copy"));
            document.body.removeChild(area);
          } catch (_) {
            if (area && area.parentNode) {
              try { area.parentNode.removeChild(area); } catch (__) {}
            }
          }
        }
        host.toast((copied ? "已复制窗口 ID：" : "窗口 ID：") + val, "ok");
      });
    });

    // Direct 3-state peer toggle: [ 跟随默认 | 允许 | 拒绝 ]
    const applyPairMutation = async (ownerKey, readerKey, action, ruleId) => {
      const o = parseWinKey(ownerKey);
      const r = parseWinKey(readerKey);
      if (!o.scope || !o.id || !r.scope || !r.id) return;
      try {
        await host.withBusy("正在更新权限…", async () => {
          if (action === "default" || action === "delete_rule") {
            if (ruleId) {
              await host.api.aclDelete({ id: ruleId });
              host.toast("已恢复跟随默认策略", "ok");
            }
          } else {
            const effect = action === "deny" ? "deny" : "allow";
            await host.api.aclUpsert({
              owner_scope: o.scope,
              owner_id: o.id,
              reader_scope: r.scope,
              reader_id: r.id,
              effect,
              enabled: true,
            });
            host.toast(effect === "deny" ? "已设为显式拒绝" : "已设为显式允许", "ok");
          }
          uiState.checkerResult = null;
          await host.refreshInPlace();
        });
      } catch (err) {
        host.toast("更新权限失败：" + ((err && err.message) || "请稍后重试"), "error");
      }
    };

    $$("[data-acl-set]", node).forEach((btn) => {
      btn.addEventListener("click", async () => {
        const action = btn.dataset.aclSet;
        const dir = btn.dataset.dir;
        const peerKey = btn.dataset.peer;
        const ruleId = btn.dataset.ruleId || "";
        const selKey = uiState.selected;
        const ownerKey = dir === "in" ? peerKey : selKey;
        const readerKey = dir === "in" ? selKey : peerKey;
        if (action === "default" && !ruleId) return;
        await applyPairMutation(ownerKey, readerKey, action, ruleId);
      });
    });

    // Tri-state policy segmented buttons (capture_enabled / recall_enabled)
    $$("[data-tri-group]", node).forEach((groupEl) => {
      const name = groupEl.dataset.triGroup;
      const hidden = $(name === "capture" ? "#aclCaptureTri" : "#aclRecallTri", node);
      $$("[data-tri-val]", groupEl).forEach((btn) => {
        btn.addEventListener("click", () => {
          $$("[data-tri-val]", groupEl).forEach((b) => b.classList.remove("is-active"));
          btn.classList.add("is-active");
          if (hidden) hidden.value = btn.dataset.triVal || "inherit";
        });
      });
    });

    const policySave = $("#aclPolicySave", node);
    if (policySave) {
      policySave.addEventListener("click", async () => {
        const cur = parseWinKey(uiState.selected);
        if (!cur.scope || !cur.id) return;
        const capVal = triStateToValue(($("#aclCaptureTri", node) || {}).value || "inherit");
        const recVal = triStateToValue(($("#aclRecallTri", node) || {}).value || "inherit");
        try {
          await host.withBusy("正在保存窗口策略…", async () => {
            await host.api.aclPolicy({
              window_scope: cur.scope,
              window_id: cur.id,
              read_mode: ($("#aclReadMode", node) || {}).value || "",
              share_mode: ($("#aclShareMode", node) || {}).value || "",
              capture_enabled: capVal,
              recall_enabled: recVal,
            });
            uiState.checkerResult = null;
            host.toast("窗口策略已保存", "ok");
            await host.refreshInPlace();
          });
        } catch (err) {
          host.toast("保存窗口策略失败：" + ((err && err.message) || "请稍后重试"), "error");
        }
      });
    }

    const policyReset = $("#aclPolicyReset", node);
    if (policyReset) {
      policyReset.addEventListener("click", async () => {
        const cur = parseWinKey(uiState.selected);
        if (!cur.scope || !cur.id) return;
        try {
          await host.withBusy("正在恢复范围默认…", async () => {
            await host.api.aclPolicyDelete({
              window_scope: cur.scope,
              window_id: cur.id,
            });
            uiState.checkerResult = null;
            host.toast("已恢复沿用范围默认策略", "ok");
            await host.refreshInPlace();
          });
        } catch (err) {
          host.toast("恢复范围默认失败：" + ((err && err.message) || "请稍后重试"), "error");
        }
      });
    }

    // Matrix toolbar filters & pagination
    $$("[data-mx-filter]", node).forEach((btn) => {
      btn.addEventListener("click", () => {
        const f = btn.dataset.mxFilter;
        if (f === "real") uiState.matrixIncludeSystem = false;
        else if (f === "all") uiState.matrixIncludeSystem = true;
        else if (f === "ruled") uiState.matrixOnlyRuled = !uiState.matrixOnlyRuled;
        uiState.matrixPage = 0;
        host.rerenderLocal(data);
      });
    });
    $$("[data-mx-page]", node).forEach((btn) => {
      btn.addEventListener("click", () => {
        uiState.matrixPage = Number(btn.dataset.mxPage) || 0;
        host.rerenderLocal(data);
      });
    });
    $$("[data-acl-jump-win]", node).forEach((btn) => {
      btn.addEventListener("click", () => {
        uiState.selected = btn.dataset.aclJumpWin || "";
        uiState.mode = "window";
        host.rerenderLocal(data);
      });
    });

    // Connectivity checker
    const runExplain = async (oKey, rKey) => {
      const o = parseWinKey(oKey);
      const r = parseWinKey(rKey);
      if (!o.scope || !o.id || !r.scope || !r.id) return;
      uiState.checkerOwner = oKey;
      uiState.checkerReader = rKey;
      uiState.checkerLoading = true;
      host.rerenderLocal(data);
      try {
        const explained = await host.api.aclExplain(o.scope, o.id, r.scope, r.id);
        uiState.checkerResult = explained;
      } catch (err) {
        host.toast("连通性核查失败：" + (err && err.message ? err.message : "未知错误"), "error");
      } finally {
        uiState.checkerLoading = false;
        host.rerenderLocal(data);
      }
    };

    const chkReader = $("#aclCheckerReader", node);
    const chkOwner = $("#aclCheckerOwner", node);
    if (chkReader) {
      chkReader.addEventListener("change", () => {
        uiState.checkerReader = chkReader.value;
        uiState.checkerResult = null;
        runExplain(uiState.checkerOwner, uiState.checkerReader);
      });
    }
    if (chkOwner) {
      chkOwner.addEventListener("change", () => {
        uiState.checkerOwner = chkOwner.value;
        uiState.checkerResult = null;
        runExplain(uiState.checkerOwner, uiState.checkerReader);
      });
    }
    const chkSwap = $("#aclCheckerSwap", node);
    if (chkSwap) {
      chkSwap.addEventListener("click", () => {
        const nextO = uiState.checkerReader;
        const nextR = uiState.checkerOwner;
        runExplain(nextO, nextR);
      });
    }
    const chkRun = $("#aclCheckerRun", node);
    if (chkRun) {
      chkRun.addEventListener("click", () => {
        runExplain(uiState.checkerOwner, uiState.checkerReader);
      });
    }
    $$("[data-checker-act]", node).forEach((btn) => {
      btn.addEventListener("click", async () => {
        await applyPairMutation(uiState.checkerOwner, uiState.checkerReader, btn.dataset.checkerAct, btn.dataset.ruleId || "");
      });
    });

    // Matrix hover crosshair + edge-aware click Popover
    function bindMatrixInteractiveGrid(scopeRoot) {
      const mxGrid = $("#aclMxGrid", scopeRoot);
      const ribbon = $("#aclMxRibbon", scopeRoot);
      if (!mxGrid) return;
      const clearHot = () => {
        $$(".is-hot", mxGrid).forEach((el) => el.classList.remove("is-hot"));
      };
      const highlight = (cell) => {
        clearHot();
        const r = cell.dataset.r;
        const c = cell.dataset.c;
        $$('.acl-mx-cell[data-r="' + r + '"], .acl-mx-cell[data-c="' + c + '"]', mxGrid).forEach((el) => el.classList.add("is-hot"));
        const rh = $('.acl-mx-rh[data-r="' + r + '"]', mxGrid);
        const ch = $('.acl-mx-ch[data-c="' + c + '"]', mxGrid);
        if (rh) rh.classList.add("is-hot");
        if (ch) ch.classList.add("is-hot");
        if (ribbon) {
          ribbon.innerHTML =
            "在 <b>" + escHtml(cell.dataset.readerName) + "</b> 聊天时 → 能否想起 <b>" +
            escHtml(cell.dataset.ownerName) + "</b>：<b>" + escHtml(cell.dataset.reason) + "</b>";
        }
      };
      mxGrid.addEventListener("mouseover", (ev) => {
        const cell = ev.target.closest(".acl-mx-cell[data-owner-key]");
        if (!cell) { clearHot(); return; }
        highlight(cell);
      });
      mxGrid.addEventListener("mouseleave", clearHot);

      $$(".acl-mx-cell[data-owner-key]", mxGrid).forEach((cell) => {
        cell.addEventListener("click", (ev) => {
          ev.stopPropagation();
          closePopovers();
          const ok = cell.dataset.ownerKey;
          const rk = cell.dataset.readerKey;
          const explicit = cell.dataset.explicit || "";
          const ruleId = cell.dataset.ruleId || "";
          const pop = document.createElement("div");
          pop.className = "acl-popover";
          pop.dataset.aclPopover = "1";
          pop.innerHTML =
            '<div class="acl-popover-title">在「' + escHtml(cell.dataset.readerName) + "」读取「" + escHtml(cell.dataset.ownerName) + "」</div>" +
            '<div class="acl-popover-sub">' + escHtml(cell.dataset.reason) + "</div>" +
            '<div class="acl-popover-actions">' +
              '<button class="btn is-sm' + (explicit === "allow" ? " is-primary" : "") + '" type="button" data-pop-act="allow">● 设为显式允许</button>' +
              '<button class="btn is-sm' + (explicit === "deny" ? " is-danger" : "") + '" type="button" data-pop-act="deny">× 设为显式拒绝（一票否决）</button>' +
              (ruleId
                ? '<button class="btn is-sm is-ghost" type="button" data-pop-act="default">↺ 清除规则（恢复默认策略）</button>'
                : "") +
              '<button class="btn is-sm is-ghost" type="button" data-pop-act="explain">🔍 在自检器查看 4 层判定链路 ›</button>' +
            "</div>";
          document.body.appendChild(pop);

          // Edge-aware viewport positioning (never clips off screen)
          const rect = cell.getBoundingClientRect();
          const pw = pop.offsetWidth || 290;
          const ph = pop.offsetHeight || 190;
          const vw = window.innerWidth || 1280;
          const vh = window.innerHeight || 720;
          let left = rect.left + rect.width / 2 - pw / 2;
          left = Math.max(12, Math.min(vw - pw - 12, left));
          let top = rect.bottom + 8;
          if (top + ph > vh - 12) top = Math.max(12, rect.top - ph - 8);
          pop.style.left = Math.round(left) + "px";
          pop.style.top = Math.round(top) + "px";

          pop.querySelectorAll("[data-pop-act]").forEach((btn) => {
            btn.addEventListener("click", async () => {
              const act = btn.dataset.popAct;
              closePopovers();
              if (act === "explain") {
                runExplain(ok, rk);
                return;
              }
              await applyPairMutation(ok, rk, act, ruleId);
            });
          });
        });
      });
    }
    bindMatrixInteractiveGrid(node);

    // Global scope_control save
    const scopeSave = $("#aclScopeSave", node);
    if (scopeSave) {
      scopeSave.addEventListener("click", async () => {
        const values = {};
        SCOPE_SWITCHES.forEach((row) => {
          const input = $('[data-scope-control="' + row[0] + '"]', node);
          if (input) values[row[0]] = input.checked;
        });
        try {
          await host.withBusy("正在保存范围开关…", async () => {
            await host.api.updateScopeControl(values);
            host.toast("范围开关已保存", "ok");
            await host.refreshInPlace();
          });
        } catch (err) {
          host.toast("保存范围开关失败：" + ((err && err.message) || "请稍后重试"), "error");
        }
      });
    }
  }

  return {
    SCOPE_SWITCHES,
    MODE_LABELS,
    MODE_SHORT,
    MATRIX_PAGE_SIZE,
    uiState,
    setMode,
    winKey,
    parseWinKey,
    windowDisplayName,
    inferWindowCategory,
    windowCategoryMeta,
    isSystemWindow,
    isWebchatWindow,
    hasExternalRealWindows,
    partitionWindows,
    indexEffectivePairs,
    indexRules,
    indexPolicies,
    valueToTriState,
    triStateToValue,
    effectiveBadgeMeta,
    computeStrategyPostures,
    normalizeShortTermContext,
    detectActiveScenePreset,
    buildScenePresetBundle,
    buildPresetPlan,
    render,
    mount,
  };
});

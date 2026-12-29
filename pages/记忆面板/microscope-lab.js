/* ============================================================
   记忆面板 · 显微镜实时追踪瀑布 · 记忆血缘抽屉 · 防退化检索调优器模块
   纯依赖注入（通过 configure(host) 接入 app.js 宿主能力），兼容浏览器与 Node 单测。
   ============================================================ */
(function (root, factory) {
  const globalRoot =
    root ||
    (typeof window !== "undefined" ? window : typeof globalThis !== "undefined" ? globalThis : null);
  const api = factory(globalRoot);
  if (typeof module === "object" && module && typeof module.exports === "object") {
    module.exports = api;
  }
  if (globalRoot) {
    globalRoot.MemoryMicroscopeLab = api;
  }
})(typeof window !== "undefined" ? window : typeof globalThis !== "undefined" ? globalThis : null, function () {
  "use strict";

  let host = {};
  const lineageNavStack = [];

  function configure(nextHost) {
    host = nextHost && typeof nextHost === "object" ? nextHost : {};
    return api;
  }

  function $(sel, scope) {
    if (typeof host.$ === "function") return host.$(sel, scope);
    return (scope || document).querySelector(sel);
  }

  function $$(sel, scope) {
    if (typeof host.$$ === "function") return host.$$(sel, scope);
    return Array.from((scope || document).querySelectorAll(sel));
  }

  function esc(value) {
    if (typeof host.esc === "function") return host.esc(value);
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function compact(value, fallback) {
    if (typeof host.compact === "function") return host.compact(value, fallback);
    const text = String(value ?? "").trim();
    return text || (fallback === undefined ? "" : fallback);
  }

  function clip(value, max) {
    if (typeof host.clip === "function") return host.clip(value, max);
    const text = compact(value);
    if (!text) return "";
    return text.length > max ? text.slice(0, max).trimEnd() + "…" : text;
  }

  function intVal(value) {
    if (typeof host.int === "function") return host.int(value);
    const n = Number(value);
    return Number.isFinite(n) ? Math.round(n) : 0;
  }

  function badge(label, tone) {
    if (typeof host.badge === "function") return host.badge(label, tone);
    return '<span class="badge' + (tone ? " is-" + esc(tone) : "") + '">' + esc(label) + "</span>";
  }

  function card(title, subtitle, body, extra, cls) {
    if (typeof host.card === "function") return host.card(title, subtitle, body, extra, cls);
    return '<section class="card ' + esc(cls || "") + '">' + body + "</section>";
  }

  function fmtTime(value) {
    return typeof host.fmtTime === "function" ? host.fmtTime(value) : compact(value);
  }

  function fmtMicroMs(value) {
    if (typeof host.fmtMicroMs === "function") return host.fmtMicroMs(value);
    const n = Number(value);
    if (!Number.isFinite(n) || n < 0) return "0 ms";
    return (n < 10 ? n.toFixed(1) : Math.round(n)) + " ms";
  }

  function typeLabelMap() {
    return (host && host.TYPE_LABEL) || {};
  }

  function lifecycleLabelMap() {
    return (host && host.LIFECYCLE_LABEL) || {};
  }

  function validityLabelMap() {
    return (host && host.VALIDITY_LABEL) || {};
  }

  /* ============================================================
     1. 统一记忆血缘追踪抽屉（Memory Lineage Drawer）
     ============================================================ */
  function lineageMemoryTypeLabel(rawType) {
    const key = compact(rawType);
    if (!key) return "记忆";
    return (
      typeLabelMap()[key] ||
      {
        conversation_summary: "对话摘要",
        episode: "事件片段",
        assertion: "长期断言",
        user_profile: "人物画像",
        core_memory: "核心记忆",
        stable_fact: "稳定事实",
        important_event: "重要事件",
      }[key] ||
      key
    );
  }

  function lineageEventTypeLabel(rawType) {
    const key = compact(rawType).toLowerCase();
    return (
      {
        private_message: "私聊原话",
        group_message: "群聊原话",
        user_message: "用户发言",
        assistant_reply: "她的回复",
        assistant_message: "她的回复",
        conversation: "对话原话",
        tool_event: "工具记录",
      }[key] || compact(rawType, "对话原文")
    );
  }

  function lineageLifecycleLabel(rawLifecycle) {
    const key = compact(rawLifecycle);
    if (!key) return "";
    return (
      lifecycleLabelMap()[key] ||
      {
        stable_memory: "稳定记忆",
        active: "活跃记忆",
        recent: "近期记忆",
        fading: "衰减中",
        archived: "已归档",
        expired: "已过期",
      }[key.toLowerCase()] ||
      key
    );
  }

  function lineageAssertionStatusLabel(rawStatus, expired) {
    if (expired) return "已过期";
    const key = compact(rawStatus).toLowerCase();
    return (
      {
        active: "有效",
        confirmed: "已确认",
        pending: "待确认",
        superseded: "已更新",
        expired: "已过期",
      }[key] || compact(rawStatus, "有效")
    );
  }

  function lineageValidityBadge(status) {
    const key = compact(status).toLowerCase();
    const vMap = validityLabelMap();
    if (!key || key === "active") return badge("当前有效", "ok");
    if (key === "superseded" || key === "merged") return badge(vMap[key] || "已更新替代", "accent");
    if (key === "expired" || key === "archived") return badge(vMap[key] || "已归档/过期", "warn");
    return badge(vMap[key] || key, "");
  }

  function renderLineageMemoryChipHtml(node, roleLabel) {
    if (!node || typeof node !== "object") return "";
    const id = compact(node.id);
    const missing = Boolean(node.missing);
    const preview =
      compact(node.content_preview || node.content || node.summary) ||
      (missing ? "该历史源记忆已从库中清理" : "记忆 #" + id);
    const when = compact(node.occurred_at || node.updated_at);
    const typeText = lineageMemoryTypeLabel(node.memory_type);
    const inner =
      '<div class="lineage-node-top">' +
        '<span class="lineage-node-badges">' +
          (roleLabel ? '<span class="lineage-role-tag">' + esc(roleLabel) + "</span>" : "") +
          (!missing ? badge(typeText, "fact") : badge("已清理", "warn")) +
          (!missing && node.validity_status ? lineageValidityBadge(node.validity_status) : "") +
        "</span>" +
        (when ? '<span class="lineage-node-time">' + esc(fmtTime(when)) + "</span>" : "") +
      "</div>" +
      '<div class="lineage-node-text">' + esc(clip(preview, 180)) + "</div>" +
      '<div class="lineage-node-foot">' +
        '<code class="lineage-node-id">' + esc(id) + "</code>" +
        (!missing ? '<span class="lineage-node-cue">追溯此节点 ›</span>' : "") +
      "</div>";
    if (missing || !id) {
      return '<div class="lineage-node is-missing">' + inner + "</div>";
    }
    return (
      '<button class="lineage-node is-clickable" type="button" data-lineage-jump="' + esc(id) + '">' +
        inner +
      "</button>"
    );
  }

  function renderLineageDrawerHtml(lineage, opts) {
    const data = lineage && typeof lineage === "object" ? lineage : {};
    const mem = data.memory && typeof data.memory === "object" ? data.memory : {};
    const mid = compact(mem.id || (opts && opts.memoryId));
    const sourceEvents = Array.isArray(data.source_events) ? data.source_events : [];
    const episodes = Array.isArray(data.episodes) ? data.episodes : [];
    const assertions = Array.isArray(data.assertions) ? data.assertions : [];
    const consolidatedFrom = Array.isArray(data.consolidated_from) ? data.consolidated_from : [];
    const supersedes = Array.isArray(data.supersedes_chain) ? data.supersedes_chain : [];
    const supersededBy = Array.isArray(data.superseded_by_chain) ? data.superseded_by_chain : [];
    const portraitLinks = Array.isArray(data.portrait_links) ? data.portrait_links : [];
    const kgEdges = Array.isArray(data.knowledge_graph_edges) ? data.knowledge_graph_edges : [];
    const citations = Array.isArray(data.recent_injection_citations) ? data.recent_injection_citations : [];
    const versions = Array.isArray(data.version_history) ? data.version_history : [];
    const canBack = Boolean(opts && opts.canBack);

    const stageCounts = [
      { label: "原始对话", count: sourceEvents.length },
      { label: "提炼事件/断言", count: episodes.length + assertions.length + 1 },
      { label: "融合与演变", count: consolidatedFrom.length + supersedes.length + supersededBy.length },
      { label: "画像与图谱", count: portraitLinks.length + kgEdges.length },
    ];

    const navStrip =
      '<div class="lineage-toolbar">' +
        (canBack
          ? '<button class="btn is-sm is-ghost" type="button" id="lineageBackBtn">‹ 返回上一节点</button>'
          : '<span class="lineage-toolbar-note">从原始对话到长期画像的完整证据链</span>') +
        (mid
          ? '<button class="btn is-sm" type="button" id="lineageOpenDetailBtn" data-lineage-open-detail="' + esc(mid) + '">打开编辑详情</button>'
          : "") +
      "</div>" +
      '<div class="lineage-overview-pills" aria-label="血缘链路概览">' +
        stageCounts
          .map(
            (s) =>
              '<span class="lineage-ov-pill"><span>' + esc(s.label) + "</span><b>" + esc(String(s.count)) + "</b></span>"
          )
          .join("") +
      "</div>";

    const rawStageBody = sourceEvents.length
      ? '<div class="lineage-stack">' +
          sourceEvents
            .map((ev) => {
              const evType = lineageEventTypeLabel(ev.event_type);
              const evSubject = compact(ev.subject_id);
              return (
                '<article class="lineage-raw-quote">' +
                  '<div class="lineage-node-top">' +
                    '<span class="lineage-node-badges">' +
                      badge(evType, "private") +
                      (evSubject ? '<span class="lineage-meta-chip">' + esc(evSubject) + "</span>" : "") +
                    "</span>" +
                    (ev.occurred_at ? '<span class="lineage-node-time">' + esc(fmtTime(ev.occurred_at)) + "</span>" : "") +
                  "</div>" +
                  '<p class="lineage-raw-text">「' + esc(compact(ev.content_preview || ev.content, "（原文片段）")) + "」</p>" +
                "</article>"
              );
            })
            .join("") +
        "</div>"
      : '<p class="lineage-empty-hint">未绑定更早的原始对话片段（可能是手动记入、外部导入或直接提炼形成的记忆）。</p>';

    const focusCardHtml =
      '<article class="lineage-node is-current">' +
        '<div class="lineage-node-top">' +
          '<span class="lineage-node-badges">' +
            '<span class="lineage-role-tag is-current">当前查看</span>' +
            badge(lineageMemoryTypeLabel(mem.memory_type), "accent") +
            lineageValidityBadge(mem.validity_status) +
          "</span>" +
          (mem.occurred_at ? '<span class="lineage-node-time">' + esc(fmtTime(mem.occurred_at)) + "</span>" : "") +
        "</div>" +
        '<div class="lineage-node-text">' + esc(compact(mem.content_preview || mem.content, "（空）")) + "</div>" +
        '<div class="lineage-node-foot">' +
          '<code class="lineage-node-id">' + esc(mid) + "</code>" +
          (mem.lifecycle ? '<span class="lineage-meta-chip">' + esc(lineageLifecycleLabel(mem.lifecycle)) + "</span>" : "") +
        "</div>" +
      "</article>";

    const episodesHtml = episodes.length
      ? '<div class="lineage-subblock"><div class="lineage-subhead">关联事件片段（Episode）</div><div class="lineage-stack">' +
          episodes
            .map(
              (ep) =>
                '<div class="lineage-episode-card">' +
                  '<div class="lineage-node-top">' +
                    '<strong class="lineage-episode-title">' + esc(compact(ep.title, "未命名事件片段")) + "</strong>" +
                    (ep.memory_count ? '<span class="lineage-meta-chip">' + esc(String(intVal(ep.memory_count))) + " 条关联</span>" : "") +
                  "</div>" +
                  (ep.summary ? '<p class="lineage-episode-summary">' + esc(ep.summary) + "</p>" : "") +
                  (ep.start_at || ep.end_at
                    ? '<div class="lineage-node-time">' + esc(fmtTime(ep.start_at)) + " → " + esc(fmtTime(ep.end_at)) + "</div>"
                    : "") +
                "</div>"
            )
            .join("") +
        "</div></div>"
      : "";

    const assertionsHtml = assertions.length
      ? '<div class="lineage-subblock"><div class="lineage-subhead">提炼断言（Assertion）</div><div class="lineage-stack">' +
          assertions
            .map((asrt) => {
              const expired = Boolean(asrt.expired) || compact(asrt.status).toLowerCase() === "expired";
              return (
                '<div class="lineage-assertion-row' + (expired ? " is-expired" : "") + '">' +
                  '<div class="lineage-node-top">' +
                    '<span class="lineage-node-badges">' +
                      badge(compact(asrt.dimension, "事实断言"), "fact") +
                      badge(lineageAssertionStatusLabel(asrt.status, expired), expired ? "warn" : "ok") +
                    "</span>" +
                    (asrt.valid_to ? '<span class="lineage-node-time">有效至 ' + esc(fmtTime(asrt.valid_to)) + "</span>" : "") +
                  "</div>" +
                  '<div class="lineage-node-text">' + esc(compact(asrt.claim, "—")) + "</div>" +
                "</div>"
              );
            })
            .join("") +
        "</div></div>"
      : "";

    const evolutionCards = []
      .concat(consolidatedFrom.map((n) => renderLineageMemoryChipHtml(n, "融合来源")))
      .concat(supersedes.map((n) => renderLineageMemoryChipHtml(n, "此前旧版")))
      .concat(supersededBy.map((n) => renderLineageMemoryChipHtml(n, "后续更新")))
      .filter(Boolean);
    const evolutionStageBody = evolutionCards.length
      ? '<div class="lineage-stack">' + evolutionCards.join("") + "</div>"
      : '<p class="lineage-empty-hint">这条记忆目前保持独立原貌，尚未触发合并汇总或新旧覆盖。</p>';

    const portraitHtml = portraitLinks.length
      ? '<div class="lineage-subblock"><div class="lineage-subhead">写入人物画像</div><div class="lineage-stack">' +
          portraitLinks
            .map(
              (pl) =>
                '<div class="lineage-portrait-row">' +
                  '<span class="lineage-portrait-who">' + esc(compact(pl.display_name || pl.user_id, "关联人物")) + "</span>" +
                  '<span class="lineage-meta-chip">' + esc(compact(pl.dimension, "画像印象")) + "</span>" +
                  '<span class="lineage-portrait-claim">' + esc(compact(pl.claim, "")) + "</span>" +
                "</div>"
            )
            .join("") +
        "</div></div>"
      : "";

    const kgHtml = kgEdges.length
      ? '<div class="lineage-subblock"><div class="lineage-subhead">知识图谱关系</div><div class="lineage-kg-list">' +
          kgEdges
            .map(
              (edge) =>
                '<div class="lineage-kg-edge">' +
                  '<span class="lineage-kg-node">' + esc(compact(edge.source, "主体")) + "</span>" +
                  '<span class="lineage-kg-rel">' + esc(compact(edge.relation, "关联")) + "</span>" +
                  '<span class="lineage-kg-node">' + esc(compact(edge.target, "客体")) + "</span>" +
                  (edge.confidence != null
                    ? '<span class="lineage-kg-conf">' + esc(Math.round(Number(edge.confidence) * 100) + "%") + "</span>"
                    : "") +
                "</div>"
            )
            .join("") +
        "</div></div>"
      : "";

    const portraitStageBody =
      portraitHtml || kgHtml
        ? portraitHtml + kgHtml
        : '<p class="lineage-empty-hint">暂未关联到人物画像条目或知识图谱关系边。</p>';

    const extraStageHtml =
      citations.length || versions.length
        ? '<section class="lineage-stage" data-lineage-stage="citations">' +
            '<div class="lineage-stage-head"><span class="lineage-stage-num">05</span><div><h4>近期召回引用与版本足迹</h4><p>这条记忆最近被带入对话或被修订的记录</p></div></div>' +
            '<div class="lineage-stage-body">' +
              (citations.length
                ? '<div class="lineage-subblock"><div class="lineage-subhead">近期召回引用（' + citations.length + ' 次）</div><div class="lineage-stack">' +
                    citations
                      .slice(0, 6)
                      .map(
                        (c) =>
                          '<div class="lineage-cite-row">' +
                            '<div class="lineage-node-top">' +
                              badge(compact(c.scope) === "group" ? "群聊" : "私聊", compact(c.scope) === "group" ? "group" : "private") +
                              '<span class="lineage-node-time">' + esc(fmtTime(c.created_at)) + "</span>" +
                            "</div>" +
                            '<div class="lineage-cite-query">' + esc(compact(c.query_preview, "对话上下文召回")) + "</div>" +
                          "</div>"
                      )
                      .join("") +
                  "</div></div>"
                : "") +
              (versions.length
                ? '<div class="lineage-subblock"><div class="lineage-subhead">历史版本快照（' + versions.length + ' 版）</div><div class="lineage-ver-pills">' +
                    versions
                      .slice(0, 8)
                      .map(
                        (v) =>
                          '<span class="lineage-meta-chip">v' + esc(String(intVal(v.version))) + (v.source ? " · " + esc(v.source) : "") + "</span>"
                      )
                      .join("") +
                  "</div></div>"
                : "") +
            "</div>" +
          "</section>"
        : "";

    return (
      '<div class="lineage-view" id="memoryLineageView" data-lineage-id="' + esc(mid) + '">' +
        navStrip +
        '<div class="lineage-chain">' +
          '<section class="lineage-stage" data-lineage-stage="raw">' +
            '<div class="lineage-stage-head"><span class="lineage-stage-num">01</span><div><h4>原始对话片段</h4><p>最初触发这段记忆的原始聊天记录</p></div></div>' +
            '<div class="lineage-stage-body">' + rawStageBody + "</div>" +
          "</section>" +
          '<section class="lineage-stage is-primary" data-lineage-stage="extracted">' +
            '<div class="lineage-stage-head"><span class="lineage-stage-num">02</span><div><h4>提炼事件与断言</h4><p>从原话沉淀出的结构化记忆、事件片段与断言</p></div></div>' +
            '<div class="lineage-stage-body">' + focusCardHtml + episodesHtml + assertionsHtml + "</div>" +
          "</section>" +
          '<section class="lineage-stage" data-lineage-stage="evolution">' +
            '<div class="lineage-stage-head"><span class="lineage-stage-num">03</span><div><h4>融合摘要与演变链</h4><p>记忆之间的合并来源、旧版替代与后续演进</p></div></div>' +
            '<div class="lineage-stage-body">' + evolutionStageBody + "</div>" +
          "</section>" +
          '<section class="lineage-stage" data-lineage-stage="portrait">' +
            '<div class="lineage-stage-head"><span class="lineage-stage-num">04</span><div><h4>人物画像与关系图谱</h4><p>沉淀到人物长期印象与关系网络中的关联节点</p></div></div>' +
            '<div class="lineage-stage-body">' + portraitStageBody + "</div>" +
          "</section>" +
          extraStageHtml +
        "</div>" +
      "</div>"
    );
  }

  async function openLineageDrawer(memoryId, options) {
    const mid = compact(memoryId);
    if (!mid) return;
    const opts = options && typeof options === "object" ? options : {};
    if (!opts.fromStack) {
      const existingView = $("#memoryLineageView");
      const prevId = compact(existingView && existingView.dataset && existingView.dataset.lineageId);
      if (opts.resetStack) {
        lineageNavStack.length = 0;
      } else if (prevId && prevId !== mid) {
        lineageNavStack.push(prevId);
        if (lineageNavStack.length > 12) lineageNavStack.shift();
      }
    }
    const guard = host.openMemoryGuard;
    const ticket = guard && typeof guard.next === "function" ? guard.next() : { signal: null };
    const skeletonHtml =
      '<div class="lineage-loading" id="memoryLineageLoading">' +
        '<div class="lineage-skel-line is-short"></div>' +
        '<div class="lineage-skel-card"></div>' +
        '<div class="lineage-skel-card"></div>' +
        '<div class="lineage-skel-card"></div>' +
      "</div>";
    host.openDrawer("记忆血缘追踪", "Lineage · 记忆血缘", skeletonHtml, { lineageDrawer: true });

    try {
      const response =
        typeof host.withRequestSignal === "function"
          ? await host.withRequestSignal(ticket.signal, (_scopedSignal, scopedApiGet) =>
              scopedApiGet("/memory/lineage?id=" + encodeURIComponent(mid))
            )
          : await host.apiGet("/memory/lineage?id=" + encodeURIComponent(mid));
      if (guard && typeof guard.isCurrent === "function" && !guard.isCurrent(ticket)) return;
      const lineage = response && response.lineage ? response.lineage : response;
      if (!lineage || typeof lineage !== "object") {
        throw new Error("未返回血缘数据");
      }
      const memPreview = compact(lineage.memory && (lineage.memory.content_preview || lineage.memory.content)) || mid;
      host.openDrawer(
        clip(memPreview, 38),
        "Lineage · 记忆血缘",
        renderLineageDrawerHtml(lineage, { memoryId: mid, canBack: lineageNavStack.length > 0 }),
        { lineageDrawer: true }
      );
      const body = $("#drawerBody");
      if (body) {
        const backBtn = $("#lineageBackBtn", body);
        if (backBtn) {
          backBtn.addEventListener("click", () => {
            const prev = lineageNavStack.pop();
            if (prev) openLineageDrawer(prev, { fromStack: true });
          });
        }
        const detailBtn = $("#lineageOpenDetailBtn", body);
        if (detailBtn) {
          detailBtn.addEventListener("click", () => host.openMemory(mid));
        }
        $$("[data-lineage-jump]", body).forEach((btn) => {
          btn.addEventListener("click", () => {
            const nextId = compact(btn.dataset.lineageJump);
            if (nextId) openLineageDrawer(nextId);
          });
        });
      }
    } catch (error) {
      if (
        (typeof host.isAbortError === "function" && host.isAbortError(error)) ||
        (guard && typeof guard.isCurrent === "function" && !guard.isCurrent(ticket))
      ) {
        return;
      }
      const msg = (error && error.message) || "血缘接口暂不可用";
      const errHtml =
        '<div class="lineage-error-box">' +
          "<strong>暂时无法读取这条记忆的血缘链</strong>" +
          "<p>" + esc(msg) + "</p>" +
          '<div class="pill-row">' +
            '<button class="btn is-sm is-primary" type="button" id="lineageRetryBtn">重新读取</button>' +
            '<button class="btn is-sm" type="button" id="lineageFallbackDetailBtn">改为打开记忆详情</button>' +
          "</div>" +
        "</div>";
      host.openDrawer("记忆血缘追踪", "Lineage · 记忆血缘", errHtml, { lineageDrawer: true });
      const retryBtn = $("#lineageRetryBtn");
      if (retryBtn) retryBtn.addEventListener("click", () => openLineageDrawer(mid, { fromStack: true }));
      const fbBtn = $("#lineageFallbackDetailBtn");
      if (fbBtn) fbBtn.addEventListener("click", () => host.openMemory(mid));
    }
  }

  /* ============================================================
     2. 记忆显微镜实时召回追踪瀑布流（Live Recall-Trace Waterfall）
     ============================================================ */
  const MICRO_TRACE_KIND_META = {
    auto_recall: { label: "自动回忆", tone: "accent" },
    tool_recall: { label: "工具召回", tone: "fact" },
    tool_navigate: { label: "记忆导航", tone: "private" },
    image_search: { label: "图像召回", tone: "group" },
  };

  const MICRO_TRACE_STAGE_GUIDE = {
    embedding: {
      label: "Embedding 语义编码",
      cls: "is-embed",
      explain: "把当前提问转为语义向量，方便按意思而非字面找回忆。",
    },
    embed_ms: {
      label: "Embedding 语义编码",
      cls: "is-embed",
      explain: "把当前提问转为语义向量，方便按意思而非字面找回忆。",
    },
    prefilter: {
      label: "前置范围筛选",
      cls: "is-prefilter",
      explain: "先按当前窗口、机器人与可见权限划定安全候选池。",
    },
    prefilter_ms: {
      label: "前置范围筛选",
      cls: "is-prefilter",
      explain: "先按当前窗口、机器人与可见权限划定安全候选池。",
    },
    sq8_coarse: {
      label: "SQ8 粗筛 → Top-64 精确重排",
      cls: "is-sq8",
      explain: "先用轻量 8-bit 量化快速初筛，再做高精度浮点重排，省内存零降质。",
    },
    sq8_rerank: {
      label: "SQ8 粗筛 → Top-64 精确重排",
      cls: "is-sq8",
      explain: "先用轻量 8-bit 量化快速初筛，再做高精度浮点重排，省内存零降质。",
    },
    vector: {
      label: "向量语义检索",
      cls: "is-vector",
      explain: "在向量库里寻找意思最相近的历史记忆。",
    },
    vector_ms: {
      label: "向量语义检索",
      cls: "is-vector",
      explain: "在向量库里寻找意思最相近的历史记忆。",
    },
    fts: {
      label: "FTS5 全文检索",
      cls: "is-fts",
      explain: "按关键词字面直接命中原话、专有名词和具体事件。",
    },
    fts_ms: {
      label: "FTS5 全文检索",
      cls: "is-fts",
      explain: "按关键词字面直接命中原话、专有名词和具体事件。",
    },
    graph: {
      label: "图谱 PPR 扩散",
      cls: "is-graph",
      explain: "沿着人物与主题关系图谱顺藤摸瓜找关联线索。",
    },
    graph_ppr: {
      label: "图谱 PPR 扩散",
      cls: "is-graph",
      explain: "沿着人物与主题关系图谱顺藤摸瓜找关联线索。",
    },
    graph_ms: {
      label: "图谱 PPR 扩散",
      cls: "is-graph",
      explain: "沿着人物与主题关系图谱顺藤摸瓜找关联线索。",
    },
    rrf: {
      label: "RRF 多路融合",
      cls: "is-rrf",
      explain: "把向量、全文与图谱多条通道的排名公平汇总成统一候选榜。",
    },
    rrf_ms: {
      label: "RRF 多路融合",
      cls: "is-rrf",
      explain: "把向量、全文与图谱多条通道的排名公平汇总成统一候选榜。",
    },
    rerank: {
      label: "精排模型复核",
      cls: "is-rerank",
      explain: "用重排模型逐条核对语义相关性，把最贴题的回忆推到最前。",
    },
    rerank_ms: {
      label: "精排模型复核",
      cls: "is-rerank",
      explain: "用重排模型逐条核对语义相关性，把最贴题的回忆推到最前。",
    },
    gate: {
      label: "门控与预算过滤",
      cls: "is-budget",
      explain: "筛掉把握不足或超预算的候选，只保留最稳妥的记忆带入回复。",
    },
    evt_gate: {
      label: "门控与预算过滤",
      cls: "is-budget",
      explain: "筛掉把握不足或超预算的候选，只保留最稳妥的记忆带入回复。",
    },
    budget: {
      label: "门控与预算过滤",
      cls: "is-budget",
      explain: "筛掉把握不足或超预算的候选，只保留最稳妥的记忆带入回复。",
    },
    budget_ms: {
      label: "门控与预算过滤",
      cls: "is-budget",
      explain: "筛掉把握不足或超预算的候选，只保留最稳妥的记忆带入回复。",
    },
  };

  function resolveMicroTraceStageStyle(stageId) {
    const key = compact(stageId).toLowerCase();
    if (MICRO_TRACE_STAGE_GUIDE[key]) return MICRO_TRACE_STAGE_GUIDE[key];
    if (key.indexOf("sq8") >= 0) return MICRO_TRACE_STAGE_GUIDE.sq8_coarse;
    if (key.indexOf("embed") >= 0) return MICRO_TRACE_STAGE_GUIDE.embedding;
    if (key.indexOf("fts") >= 0 || key.indexOf("bm25") >= 0) return MICRO_TRACE_STAGE_GUIDE.fts;
    if (key.indexOf("vec") >= 0) return MICRO_TRACE_STAGE_GUIDE.vector;
    if (key.indexOf("graph") >= 0 || key.indexOf("ppr") >= 0) return MICRO_TRACE_STAGE_GUIDE.graph_ppr;
    if (key.indexOf("rrf") >= 0 || key.indexOf("fus") >= 0) return MICRO_TRACE_STAGE_GUIDE.rrf;
    if (key.indexOf("rerank") >= 0) return MICRO_TRACE_STAGE_GUIDE.rerank;
    if (key.indexOf("gate") >= 0 || key.indexOf("budget") >= 0) return MICRO_TRACE_STAGE_GUIDE.gate;
    return {
      label: compact(stageId) || "检索阶段",
      cls: "is-prefilter",
      explain: "本阶段参与召回候选处理与排序。",
    };
  }

  function normalizeMicroTraceStages(trace) {
    if (!trace || typeof trace !== "object") return [];
    if (Array.isArray(trace.stages) && trace.stages.length) {
      return trace.stages.map((st) => {
        const id = compact(st && (st.id || st.stage || st.key)) || "stage";
        const guide = resolveMicroTraceStageStyle(id);
        const durationMs = Math.max(0, Number(st && (st.duration_ms != null ? st.duration_ms : st.ms)) || 0);
        const candIn =
          st && st.candidates_in != null && Number.isFinite(Number(st.candidates_in))
            ? Math.max(0, Math.round(Number(st.candidates_in)))
            : null;
        const candOut =
          st && st.candidates_out != null && Number.isFinite(Number(st.candidates_out))
            ? Math.max(0, Math.round(Number(st.candidates_out)))
            : null;
        return {
          id,
          label: compact(st && (st.label_zh || st.label)) || guide.label,
          cls: guide.cls,
          durationMs,
          candidatesIn: candIn,
          candidatesOut: candOut,
          detail: compact(st && (st.detail_zh || st.detail)) || guide.explain,
        };
      });
    }
    const timings =
      trace.stage_timings_ms && typeof trace.stage_timings_ms === "object" ? trace.stage_timings_ms : {};
    const sq8 = trace.sq8 && typeof trace.sq8 === "object" ? trace.sq8 : null;
    const keys = Object.keys(timings).filter((k) => k !== "total_ms");
    return keys.map((k) => {
      const isSq8Vec = (k === "vector_ms" || k === "vector") && sq8 && sq8.active;
      const guide = isSq8Vec ? MICRO_TRACE_STAGE_GUIDE.sq8_coarse : resolveMicroTraceStageStyle(k);
      return {
        id: isSq8Vec ? "sq8_rerank" : k,
        label: isSq8Vec
          ? "SQ8 粗筛 → Top-" + Math.max(1, intVal(sq8.coarse_candidates || sq8.exact_reranked || 64)) + " 精确重排"
          : guide.label,
        cls: guide.cls,
        durationMs: Math.max(0, Number(timings[k]) || 0),
        candidatesIn: isSq8Vec && sq8.total_vectors ? intVal(sq8.total_vectors) : null,
        candidatesOut:
          isSq8Vec && (sq8.exact_reranked || sq8.coarse_candidates)
            ? intVal(sq8.exact_reranked || sq8.coarse_candidates)
            : null,
        detail: guide.explain,
      };
    });
  }

  function renderMicroLiveTracesHtml(traces, activeFilter, available) {
    const filterKey = compact(activeFilter, "all");
    const allTraces = Array.isArray(traces) ? traces : [];
    const filtered =
      filterKey === "all"
        ? allTraces
        : allTraces.filter((item) => compact(item && item.kind) === filterKey);

    const filterSpecs = [
      { id: "all", label: "全部", count: allTraces.length },
      { id: "auto_recall", label: "自动回忆", count: allTraces.filter((t) => compact(t && t.kind) === "auto_recall").length },
      { id: "tool_recall", label: "工具召回", count: allTraces.filter((t) => compact(t && t.kind) === "tool_recall").length },
    ];

    const filterBar =
      '<div class="micro-traces-toolbar">' +
        '<div class="micro-traces-filters" role="group" aria-label="按召回来源筛选追踪">' +
          filterSpecs
            .map(
              (sp) =>
                '<button class="micro-trace-filter-btn' + (filterKey === sp.id ? " is-active" : "") + '" type="button" data-trace-filter="' + esc(sp.id) + '" aria-pressed="' + (filterKey === sp.id ? "true" : "false") + '">' +
                  "<span>" + esc(sp.label) + "</span>" +
                  '<span class="micro-trace-filter-cnt">' + esc(String(sp.count)) + "</span>" +
                "</button>"
            )
            .join("") +
        "</div>" +
        '<button class="btn is-sm" type="button" id="microRefreshTracesBtn">刷新实时追踪</button>' +
      "</div>";

    let bodyHtml = "";
    if (available === false) {
      bodyHtml =
        '<div class="micro-empty">' +
          "<strong>实时召回追踪暂未就绪</strong>" +
          "<p>当前后端版本暂未暴露 <code>/recall-traces</code> 接口，上方模拟召回与瀑布图仍可正常使用。</p>" +
        "</div>";
    } else if (!filtered.length) {
      bodyHtml =
        '<div class="micro-empty">' +
          "<strong>" + (allTraces.length ? "当前筛选下暂无追踪记录" : "还没有实时召回追踪记录") + "</strong>" +
          "<p>" +
            (allTraces.length
              ? "可切换上方「全部」查看最近自动回忆或工具检索留下的阶段瀑布记录。"
              : "日常对话触发回忆或工具检索后，这里会自动沉淀每一次召回的阶段耗时瀑布与血缘入口。") +
          "</p>" +
        "</div>";
    } else {
      const tMap = typeLabelMap();
      bodyHtml =
        '<div class="micro-trace-list" id="microLiveTraceList">' +
          filtered
            .map((trace, idx) => {
              const tid = compact(trace && trace.trace_id) || "trace_" + idx;
              const kindKey = compact(trace && trace.kind) || "auto_recall";
              const kindMeta = MICRO_TRACE_KIND_META[kindKey] || { label: kindKey, tone: "" };
              const scopeRaw = compact(trace && trace.scope).toLowerCase();
              const scopeLabel = scopeRaw === "group" ? "群聊" : scopeRaw === "private" ? "私聊" : scopeRaw || "全库";
              const fallbackFinger = compact(trace && trace.query_sha256).slice(0, 8) || tid.slice(-8);
              const queryText = compact(trace && trace.query_preview)
                ? clip(trace.query_preview, 68)
                : "查询指纹 #" + fallbackFinger;
              const stages = normalizeMicroTraceStages(trace);
              const sumStageMs = stages.reduce((acc, st) => acc + st.durationMs, 0);
              const totalMs = Math.max(
                0,
                Number(
                  trace && trace.total_ms != null
                    ? trace.total_ms
                    : trace && trace.stage_timings_ms && trace.stage_timings_ms.total_ms != null
                      ? trace.stage_timings_ms.total_ms
                      : sumStageMs
                ) || 0
              );
              const scaleMax = Math.max(
                totalMs,
                stages.reduce((mx, st) => Math.max(mx, st.durationMs), 0),
                0.1
              );
              const selCount = intVal(trace && trace.selected_count);
              const blkCount = intVal(trace && trace.blocked_count);
              const sq8 = trace && trace.sq8 && typeof trace.sq8 === "object" ? trace.sq8 : null;
              const hasErr = Boolean(compact(trace && trace.interrupted_stage) || compact(trace && trace.error_type));

              let runningOffsetPct = 0;
              const stageRowsHtml = stages.length
                ? '<div class="micro-lt-stages">' +
                    stages
                      .map((st) => {
                        const widthPct = st.durationMs > 0 ? Math.max(3, Math.min(100, (st.durationMs / scaleMax) * 100)) : 0;
                        const isParallel =
                          st.cls === "is-fts" || st.cls === "is-vector" || st.cls === "is-sq8" || st.cls === "is-graph";
                        const offsetPct = Math.min(
                          Math.max(0, 100 - widthPct),
                          isParallel ? Math.min(runningOffsetPct, 28) : runningOffsetPct
                        );
                        if (!isParallel && st.durationMs > 0) {
                          runningOffsetPct = Math.min(82, runningOffsetPct + Math.min(widthPct * 0.65, 26));
                        }
                        const flowBadge =
                          st.candidatesIn != null || st.candidatesOut != null
                            ? '<span class="micro-lt-flow" title="进入该阶段的候选数 → 保留数">' +
                                esc(st.candidatesIn != null ? st.candidatesIn.toLocaleString("zh-CN") : "—") +
                                " → " +
                                esc(st.candidatesOut != null ? st.candidatesOut.toLocaleString("zh-CN") : "—") +
                              "</span>"
                            : "";
                        return (
                          '<div class="micro-lt-stage-row' + (st.durationMs <= 0 ? " is-idle" : "") + '" data-lt-stage="' + esc(st.id) + '">' +
                            '<div class="micro-lt-stage-meta">' +
                              '<div class="micro-lt-stage-head">' +
                                '<strong class="micro-lt-stage-label">' + esc(st.label) + "</strong>" +
                                flowBadge +
                                '<span class="micro-lt-stage-ms">' + esc(fmtMicroMs(st.durationMs)) + "</span>" +
                              "</div>" +
                              '<div class="micro-lt-stage-bar-track">' +
                                '<i class="micro-lt-stage-bar-fill ' + st.cls + '" style="margin-left:' + offsetPct.toFixed(1) + "%;width:" + widthPct.toFixed(1) + '%"></i>' +
                              "</div>" +
                              '<p class="micro-lt-stage-explain">' + esc(st.detail) + "</p>" +
                            "</div>" +
                          "</div>"
                        );
                      })
                      .join("") +
                  "</div>"
                : '<p class="micro-lt-empty-stages">本次追踪未上报逐阶段耗时明细。</p>';

              const sq8NoteHtml =
                sq8 && sq8.active
                  ? '<div class="micro-lt-sq8-strip">' +
                      '<span class="micro-lt-sq8-dot" aria-hidden="true"></span>' +
                      "<span><b>SQ8 两阶段精确重排已启用</b> · 向量池 " +
                        esc(intVal(sq8.total_vectors).toLocaleString("zh-CN")) + " 条 → 粗筛 " +
                        esc(intVal(sq8.coarse_candidates || 64).toLocaleString("zh-CN")) + " 条 → 浮点精确重排 " +
                        esc(intVal(sq8.exact_reranked || sq8.coarse_candidates || 64).toLocaleString("zh-CN")) + " 条（零精度损失）</span>" +
                    "</div>"
                  : "";

              const evtGate = trace && trace.evt_gate && typeof trace.evt_gate === "object" ? trace.evt_gate : null;
              const gateReasonRaw = compact(evtGate && evtGate.reason);
              const gateReasonText =
                {
                  high_relevance: "高相关性通过",
                  passed: "相关性通过",
                  below_threshold: "低于相关性门槛",
                  budget_capped: "达到槽位预算上限",
                  empty_candidates: "暂无匹配候选",
                }[gateReasonRaw.toLowerCase()] || gateReasonRaw;
              const gateHtml =
                (evtGate && Object.keys(evtGate).length) || hasErr
                  ? '<div class="micro-lt-diag-row">' +
                      (evtGate && Object.keys(evtGate).length
                        ? '<span class="micro-lt-diag-chip' + (evtGate.allow === false ? " is-warn" : "") + '">门控决策：' +
                            esc(evtGate.allow === false ? "已拦截" : "放行") +
                            (gateReasonText ? " · " + esc(gateReasonText) : "") +
                          "</span>"
                        : "") +
                      (hasErr
                        ? '<span class="micro-lt-diag-chip is-danger">中断诊断：' +
                            esc(compact(trace.interrupted_stage) || "检索超时") +
                            (compact(trace.error_type) ? "（" + esc(trace.error_type) + "）" : "") +
                          "</span>"
                        : "") +
                    "</div>"
                  : "";

              const selectedItems =
                Array.isArray(trace && trace.selected_items) && trace.selected_items.length
                  ? trace.selected_items
                  : Array.isArray(trace && trace.selected_ids)
                    ? trace.selected_ids.map((id) => ({ id }))
                    : [];
              const itemsHtml = selectedItems.length
                ? '<div class="micro-lt-memories">' +
                    '<div class="micro-lt-memories-head"><span>本次召回记忆（点击直接展开记忆血缘抽屉）</span><b>' + selectedItems.length + " 条</b></div>" +
                    '<div class="micro-lt-mem-chips">' +
                      selectedItems
                        .map((it) => {
                          const mid = compact(it && it.id);
                          if (!mid) return "";
                          const preview = compact(it && (it.content_preview || it.content)) || "记忆 " + mid;
                          const scoreNum =
                            it && it.score != null && Number.isFinite(Number(it.score)) ? Number(it.score) : null;
                          return (
                            '<div class="micro-lt-mem-item">' +
                              '<button class="micro-lt-mem-btn" type="button" data-lineage-memory="' + esc(mid) + '" title="点击展开这条记忆的完整血缘链">' +
                                '<span class="micro-lt-mem-type">' + esc(compact(it && it.memory_type) ? tMap[it.memory_type] || it.memory_type : "记忆") + "</span>" +
                                '<span class="micro-lt-mem-text">' + esc(clip(preview, 72)) + "</span>" +
                                (scoreNum !== null ? '<span class="micro-lt-mem-score">' + esc(scoreNum.toFixed(2)) + "</span>" : "") +
                                '<span class="micro-lt-mem-cue">血缘 ›</span>' +
                              "</button>" +
                              '<button class="btn is-xs is-ghost micro-lt-detail-btn" type="button" data-memory="' + esc(mid) + '" title="打开记忆编辑详情">详情</button>' +
                            "</div>"
                          );
                        })
                        .filter(Boolean)
                        .join("") +
                    "</div>" +
                  "</div>"
                : "";

              return (
                '<details class="micro-trace-item' + (hasErr ? " is-interrupted" : "") + '" data-trace-id="' + esc(tid) + '"' + (idx === 0 ? " open" : "") + ">" +
                  '<summary class="micro-trace-summary">' +
                    '<div class="micro-trace-sum-left">' +
                      badge(kindMeta.label, kindMeta.tone) +
                      badge(scopeLabel, scopeRaw === "group" ? "group" : "private") +
                      (sq8 && sq8.active ? '<span class="micro-trace-sq8-pill">SQ8</span>' : "") +
                      (hasErr ? badge("部分中断", "danger") : "") +
                      '<span class="micro-trace-query">' + esc(queryText) + "</span>" +
                    "</div>" +
                    '<div class="micro-trace-sum-right">' +
                      '<span class="micro-trace-kpi">选中 <b>' + selCount + "</b> · 过滤 <b>" + blkCount + "</b></span>" +
                      '<span class="micro-trace-latency">' + esc(fmtMicroMs(totalMs)) + "</span>" +
                      (trace && trace.created_at ? '<span class="micro-trace-time">' + esc(fmtTime(trace.created_at)) + "</span>" : "") +
                    "</div>" +
                  "</summary>" +
                  '<div class="micro-trace-body">' +
                    sq8NoteHtml +
                    stageRowsHtml +
                    gateHtml +
                    itemsHtml +
                  "</div>" +
                "</details>"
              );
            })
            .join("") +
        "</div>";
    }

    return (
      '<div id="microLiveTracesCard">' +
        card(
          "实时召回追踪 · 阶段瀑布时间轴",
          "自动记录最近对话与工具召回的逐阶段毫秒耗时、候选过滤数与记忆血缘入口",
          filterBar + bodyHtml,
          badge("最近 " + allTraces.length + " 次", allTraces.length ? "accent" : ""),
          "micro-live-traces-card"
        ) +
      "</div>"
    );
  }

  async function handleMicroLiveTraceClick(target, node, microState) {
    const traceFilterBtn = target.closest("[data-trace-filter]");
    if (traceFilterBtn) {
      const nextFilter = compact(traceFilterBtn.dataset.traceFilter) || "all";
      if (microState.liveTraceFilter !== nextFilter) {
        microState.liveTraceFilter = nextFilter;
        const liveCard = $("#microLiveTracesCard", node);
        if (liveCard) {
          liveCard.outerHTML = renderMicroLiveTracesHtml(
            microState.liveTraces,
            microState.liveTraceFilter,
            microState.liveTracesAvailable
          );
        }
      }
      return true;
    }

    const refreshTracesBtn = target.closest("#microRefreshTracesBtn");
    if (refreshTracesBtn) {
      refreshTracesBtn.disabled = true;
      refreshTracesBtn.textContent = "刷新中…";
      try {
        const tracePayload =
          typeof host.apiTry === "function" && typeof host.apiGet === "function"
            ? await host.apiTry(() => host.apiGet("/recall-traces?limit=24"), null)
            : null;
        if (tracePayload && typeof tracePayload === "object") {
          microState.liveTracesAvailable = true;
          microState.liveTraces = Array.isArray(tracePayload.traces) ? tracePayload.traces : [];
          if (typeof host.toast === "function") {
            host.toast("已刷新 " + microState.liveTraces.length + " 条实时召回追踪", "ok");
          }
        } else {
          microState.liveTracesAvailable = false;
          microState.liveTraces = [];
        }
        const liveCard = $("#microLiveTracesCard", node);
        if (liveCard) {
          liveCard.outerHTML = renderMicroLiveTracesHtml(
            microState.liveTraces,
            microState.liveTraceFilter,
            microState.liveTracesAvailable
          );
        }
      } catch (err) {
        if (typeof host.toast === "function") {
          host.toast("刷新追踪失败：" + ((err && err.message) || "请稍后重试"), "error");
        }
        refreshTracesBtn.disabled = false;
        refreshTracesBtn.textContent = "刷新实时追踪";
      }
      return true;
    }

    const lineageBtn = target.closest("[data-lineage-memory]");
    if (lineageBtn && lineageBtn.dataset && lineageBtn.dataset.lineageMemory) {
      openLineageDrawer(lineageBtn.dataset.lineageMemory, { resetStack: true });
      return true;
    }
    return false;
  }

  function hydrateMicroLiveTraces(mountHost, microState) {
    if (
      !mountHost ||
      typeof mountHost.querySelector !== "function" ||
      typeof host.apiTry !== "function" ||
      typeof host.apiGet !== "function"
    ) {
      return;
    }
    host.apiTry(() => host.apiGet("/recall-traces?limit=24"), null).then((tracePayload) => {
      if (!mountHost || mountHost.isConnected === false) return;
      microState.liveTracesLoaded = true;
      if (tracePayload && typeof tracePayload === "object") {
        microState.liveTracesAvailable = true;
        microState.liveTraces = Array.isArray(tracePayload.traces) ? tracePayload.traces : [];
      } else {
        microState.liveTracesAvailable = false;
        microState.liveTraces = [];
      }
      const liveCard = $("#microLiveTracesCard", mountHost);
      if (liveCard) {
        liveCard.outerHTML = renderMicroLiveTracesHtml(
          microState.liveTraces,
          microState.liveTraceFilter,
          microState.liveTracesAvailable
        );
      }
    });
  }

  /* ============================================================
     3. SQLite WAL 健康状态徽标 & 一键防退化检索自动调优器
     ============================================================ */
  function fmtPerfSignedPct(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return "0.0%";
    const sign = n > 0.005 ? "+" : "";
    return sign + n.toFixed(1) + "%";
  }

  function fmtPerfRatioPct(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return "—";
    const pct = n <= 1.0001 ? n * 100 : n;
    return pct.toFixed(1) + "%";
  }

  function fmtPerfLatencyMs(value) {
    const n = Number(value);
    if (!Number.isFinite(n) || n < 0) return "—";
    if (n < 1) return n.toFixed(2) + " ms";
    if (n < 100) return n.toFixed(1) + " ms";
    return Math.round(n) + " ms";
  }

  function resolvePerfWalHealth(data) {
    if (!data || typeof data !== "object") return null;
    const direct = data.wal_health && typeof data.wal_health === "object" ? data.wal_health : null;
    const nested =
      data.db_summary && data.db_summary.wal_health && typeof data.db_summary.wal_health === "object"
        ? data.db_summary.wal_health
        : null;
    const wal = direct || nested;
    if (!wal) return null;
    const jMode = compact(wal.journal_mode).toUpperCase();
    const isWal = wal.wal_mode === true || (wal.wal_mode !== false && jMode === "WAL");
    const isHealthy = wal.healthy !== false && isWal;
    const label = compact(wal.label_zh) || (isHealthy ? "WAL 高速并发模式" : "安全降级模式 (DELETE)");
    const fallbackReason = compact(wal.fallback_reason);
    const detail =
      compact(wal.detail_zh) ||
      (isHealthy
        ? "文件系统已通过 WAL 并发读写探测，支持高吞吐读写互不阻塞。"
        : fallbackReason
          ? "当前存储环境未通过 WAL 安全探测（" + fallbackReason + "），已自动降级为 DELETE 日志模式以保护数据库安全。"
          : "当前存储环境已自动降级为 DELETE 日志模式，确保在网络盘或受限容器挂载下零损坏。");
    const fsTag = compact(wal.filesystem);
    const probeMs = wal.probe_ms != null && Number.isFinite(Number(wal.probe_ms)) ? Number(wal.probe_ms) : null;
    return {
      isWal,
      isHealthy,
      journalMode: jMode || (isWal ? "WAL" : "DELETE"),
      label,
      fallbackReason,
      detail,
      filesystem: fsTag,
      probeMs,
    };
  }

  function renderPerfWalHealthBadgeHtml(wal, opts) {
    if (!wal) return "";
    const compactMode = Boolean(opts && opts.compact);
    const cls = wal.isHealthy ? "perf-wal-badge is-wal" : "perf-wal-badge is-fallback";
    const tooltipParts = [wal.detail];
    if (wal.filesystem) tooltipParts.push("文件系统：" + wal.filesystem);
    if (wal.probeMs !== null) tooltipParts.push("探测耗时：" + fmtPerfLatencyMs(wal.probeMs));
    const tooltip = tooltipParts.join(" · ");
    return (
      '<span class="' + cls + (compactMode ? " is-compact" : "") + '"' +
        (compactMode ? "" : ' id="perfWalHealthBadge"') +
        ' data-wal-mode="' + (wal.isHealthy ? "wal" : "delete") + '"' +
        ' title="' + esc(tooltip) + '" role="status">' +
        '<span class="perf-wal-dot" aria-hidden="true"></span>' +
        "<span>" + esc(wal.label) + "</span>" +
        (!compactMode && wal.probeMs !== null
          ? '<span class="perf-wal-probe">' + esc(fmtPerfLatencyMs(wal.probeMs)) + "</span>"
          : "") +
      "</span>"
    );
  }

  function renderPerfWalFallbackNoteHtml(wal) {
    if (!wal || wal.isHealthy) return "";
    return (
      '<div class="perf-wal-notice" id="perfWalFallbackNotice" role="note">' +
        '<div class="perf-wal-notice-head">' +
          "<strong>SQLite 存储已启用安全降级模式（DELETE）</strong>" +
          (wal.filesystem ? '<span class="perf-wal-notice-fs">' + esc(wal.filesystem) + "</span>" : "") +
        "</div>" +
        "<p>" + esc(wal.detail) + "</p>" +
      "</div>"
    );
  }

  function renderPerfAutoTunerCardHtml(tunerData, perfUiState) {
    const ui = perfUiState || {};
    const tuner = tunerData && typeof tunerData === "object" ? tunerData : null;
    if (!tuner || tuner.available === false) {
      return (
        '<section class="card perf-tuner-card is-unavailable" id="perfAutoTunerCard">' +
          '<div class="perf-tuner-head">' +
            '<div class="perf-tuner-title-wrap">' +
              '<span class="perf-tuner-eyebrow">RETRIEVAL AUTO-TUNER · 检索自动调优</span>' +
              "<h3>一键防退化检索调优器</h3>" +
              '<p class="perf-tuner-sub">当前后端暂未开放防退化检索调优接口（<code>/performance/auto-tune</code>），上方 5 档性能策略与高级微调仍可正常使用。</p>' +
            "</div>" +
          "</div>" +
        "</section>"
      );
    }

    const run =
      ui.tunerRun && typeof ui.tunerRun === "object"
        ? ui.tunerRun
        : tuner.last_run && typeof tuner.last_run === "object"
          ? tuner.last_run
          : null;
    const activeMode = compact(ui.tunerMode || tuner.active_preset, "standard");
    const maxDeg = Number.isFinite(Number(tuner.max_degradation_pct)) ? Number(tuner.max_degradation_pct) : 1.0;
    const canRollback = Boolean((run && run.can_rollback) || tuner.can_rollback);
    const canApply = Boolean(run && !run.vetoed && !run.applied && run.can_apply !== false);
    const isBusy = Boolean(ui.tunerBusy);

    const modeChoices = [
      { id: "quick", label: "快速探测", hint: "4 组候选 · 轻量采样" },
      { id: "standard", label: "标准验证", hint: "10 组候选 · 推荐" },
      { id: "deep", label: "深度基准", hint: "18 组候选 · 全量网格" },
    ];

    const modeSelectorHtml =
      '<div class="perf-tuner-modes" role="radiogroup" aria-label="自动调优探测强度">' +
        modeChoices
          .map(
            (m) =>
              '<button type="button" class="perf-tuner-mode-btn' + (activeMode === m.id ? " is-active" : "") + '"' +
                ' role="radio" aria-checked="' + (activeMode === m.id ? "true" : "false") + '"' +
                ' data-tuner-mode="' + esc(m.id) + '"' + (isBusy ? " disabled" : "") + ">" +
                "<span>" + esc(m.label) + "</span>" +
                "<small>" + esc(m.hint) + "</small>" +
              "</button>"
          )
          .join("") +
      "</div>";

    let resultHtml = "";
    if (run) {
      const before = run.before && typeof run.before === "object" ? run.before : {};
      const after = run.after && typeof run.after === "object" ? run.after : {};
      const delta = run.delta && typeof run.delta === "object" ? run.delta : {};
      const sq8 = run.sq8_status && typeof run.sq8_status === "object" ? run.sq8_status : {};
      const vetoed = Boolean(run.vetoed);
      const manualRolledBack = Boolean(run.rolled_back) && !vetoed;
      const applied = Boolean(run.applied) && !vetoed;

      const qualityDelta = Number(delta.quality_pct);
      const recallDelta = Number(delta.recall_at_5_pct);
      const mrrDelta = Number(delta.mrr_pct);
      const latDeltaPct = Number(delta.latency_pct);
      const latDeltaMs = Number(delta.latency_ms);

      const qualityTone = Number.isFinite(qualityDelta)
        ? qualityDelta < -maxDeg
          ? "is-danger"
          : qualityDelta >= 0
            ? "is-ok"
            : "is-warn"
        : "";
      const latencyTone = Number.isFinite(latDeltaMs) ? (latDeltaMs <= 0 ? "is-ok" : "is-warn") : "";
      const sq8Active = Boolean(sq8.active);
      const sq8Label =
        compact(sq8.label_zh) || (sq8Active ? "SQ8 粗筛 → 精确重排已启用" : "当前为标准浮点直算");
      const corpusLabel = compact(run.corpus_label_zh);
      const trialsCount = intVal(run.trials_evaluated);

      const verdictCls = vetoed ? "is-vetoed" : applied ? "is-applied" : "is-ready";
      const verdictBadge = vetoed
        ? "质量退化超过 " + esc(String(maxDeg)) + "% · 已自动拦截回滚"
        : applied
          ? "已通过防退化护栏 · 优化配置生效中"
          : manualRolledBack
            ? "已回滚至调优前配置 · 可随时重新应用"
            : "通过防退化护栏 · 可安全一键应用";
      const verdictDesc =
        compact(run.reason_zh) ||
        (vetoed
          ? "探测结果显示新配置召回质量退化超过 " + maxDeg + "% 红线，系统已自动拦截并保持原有参数，不会影响记忆准确度。"
          : applied
            ? "新检索参数满足质量零退化要求并已写入生效；如后续体感有波动，随时支持一键回滚。"
            : manualRolledBack
              ? "已一键回滚至调优前参数快照并热恢复，如需再次启用可随时点击下方重新应用。"
              : "新检索参数满足 ≤" + maxDeg + "% 质量退化护栏要求，点击下方「确认应用本次调优」即可生效。");

      const corpusStripHtml =
        corpusLabel || trialsCount > 0
          ? '<div class="perf-tuner-corpus-strip" data-corpus-source="' + esc(compact(run.corpus_source, "real_store")) + '">' +
              (corpusLabel ? '<span class="perf-tuner-corpus-pill">' + esc(corpusLabel) + "</span>" : "") +
              (trialsCount > 0 ? '<span class="perf-tuner-corpus-pill">已评估 ' + esc(String(trialsCount)) + " 组真实参数</span>" : "") +
            "</div>"
          : "";

      resultHtml =
        '<div class="perf-tuner-result" id="perfAutoTunerResult" data-tuner-state="' + (vetoed ? "vetoed" : applied ? "applied" : "ready") + '">' +
          '<div class="perf-tuner-verdict ' + verdictCls + '" role="status">' +
            '<div class="perf-tuner-verdict-badge">' +
              '<span class="perf-tuner-verdict-dot" aria-hidden="true"></span>' +
              "<strong>" + verdictBadge + "</strong>" +
            "</div>" +
            "<p>" + esc(verdictDesc) + "</p>" +
            corpusStripHtml +
          "</div>" +
          '<div class="perf-tuner-pills" aria-label="调优前后核心指标对比">' +
            '<div class="perf-tuner-pill ' + qualityTone + '" data-tuner-metric="quality">' +
              '<span class="perf-tuner-pill-label">召回质量变化</span>' +
              '<div class="perf-tuner-pill-main">' +
                '<strong class="perf-tuner-delta">' + esc(fmtPerfSignedPct(qualityDelta)) + "</strong>" +
                '<span class="perf-tuner-compare">' + esc(fmtPerfRatioPct(before.quality_score)) + " → " + esc(fmtPerfRatioPct(after.quality_score)) + "</span>" +
              "</div>" +
              '<span class="perf-tuner-pill-sub">Recall@5 ' + esc(fmtPerfSignedPct(recallDelta)) + " · MRR " + esc(fmtPerfSignedPct(mrrDelta)) + "</span>" +
            "</div>" +
            '<div class="perf-tuner-pill ' + latencyTone + '" data-tuner-metric="latency">' +
              '<span class="perf-tuner-pill-label">P95 检索延迟变化</span>' +
              '<div class="perf-tuner-pill-main">' +
                '<strong class="perf-tuner-delta">' + esc(fmtPerfSignedPct(latDeltaPct)) + "</strong>" +
                '<span class="perf-tuner-compare">' + esc(fmtPerfLatencyMs(before.p95_latency_ms)) + " → " + esc(fmtPerfLatencyMs(after.p95_latency_ms)) + "</span>" +
              "</div>" +
              '<span class="perf-tuner-pill-sub">' +
                (Number.isFinite(latDeltaMs)
                  ? latDeltaMs <= 0
                    ? "平均节省 " + esc(fmtPerfLatencyMs(Math.abs(latDeltaMs)))
                    : "增加 " + esc(fmtPerfLatencyMs(latDeltaMs))
                  : "真实回放耗时") +
              "</span>" +
            "</div>" +
            '<div class="perf-tuner-pill ' + (sq8Active ? "is-ok" : "") + '" data-tuner-metric="sq8">' +
              '<span class="perf-tuner-pill-label">SQ8 量化加速状态</span>' +
              '<div class="perf-tuner-pill-main">' +
                '<strong class="perf-tuner-sq8-state">' + esc(sq8Active ? "两阶段精确加速" : "标准浮点模式") + "</strong>" +
              "</div>" +
              '<span class="perf-tuner-pill-sub">' + esc(sq8Label) +
                (sq8Active && sq8.coarse_top_k && !/top[- ]?\d+/i.test(sq8Label)
                  ? " · Top-" + esc(String(intVal(sq8.coarse_top_k)))
                  : "") +
              "</span>" +
            "</div>" +
          "</div>" +
          '<div class="perf-tuner-result-actions">' +
            (canApply
              ? '<button type="button" class="btn is-primary" id="perfAutoTuneApplyBtn" data-tuner-run-id="' + esc(compact(run.run_id)) + '"' + (isBusy ? " disabled" : "") + ">" +
                  (isBusy && ui.tunerBusyAction === "apply" ? "正在应用优化…" : "确认应用本次调优") +
                "</button>"
              : "") +
            (canRollback
              ? '<button type="button" class="btn" id="perfAutoTuneRollbackBtn" data-tuner-run-id="' + esc(compact(run.run_id)) + '"' + (isBusy ? " disabled" : "") + ">" +
                  (isBusy && ui.tunerBusyAction === "rollback" ? "正在回滚…" : "一键回滚到调优前") +
                "</button>"
              : "") +
          "</div>" +
        "</div>";
    }

    const errHtml = ui.tunerError ? '<div class="perf-tuner-error" role="alert">' + esc(ui.tunerError) + "</div>" : "";

    return (
      '<section class="card perf-tuner-card" id="perfAutoTunerCard" aria-label="一键防退化检索调优器">' +
        '<div class="perf-tuner-head">' +
          '<div class="perf-tuner-title-wrap">' +
            '<span class="perf-tuner-eyebrow">GUARDRAILED AUTO-TUNER · ≤ ' + esc(String(maxDeg)) + '% 质量零退化红线</span>' +
            "<h3>一键防退化检索调优器</h3>" +
            '<p class="perf-tuner-sub">基于本机真实记忆只读采样（空库自动回退脱敏基准）试跑多组检索参数，对比召回质量与 P95 延迟；质量退化超过 ' + esc(String(maxDeg)) + '% 自动拦截回滚，绝不拿准确度换速度。</p>' +
          "</div>" +
          '<div class="perf-tuner-cta-wrap">' +
            '<button type="button" class="btn is-primary perf-tuner-run-btn" id="perfAutoTuneRunBtn"' + (isBusy ? " disabled" : "") + ">" +
              (isBusy && ui.tunerBusyAction === "probe" ? "正在回放探测中…" : "一键探测最优检索配置") +
            "</button>" +
          "</div>" +
        "</div>" +
        modeSelectorHtml +
        errHtml +
        resultHtml +
      "</section>"
    );
  }

  function bindPerfAutoTunerControls(node, perfUiState) {
    const rerenderAutoTunerCard = () => {
      const existing = $("#perfAutoTunerCard", node);
      if (!existing) return;
      existing.outerHTML = renderPerfAutoTunerCardHtml(perfUiState.tunerState, perfUiState);
      bindControls();
    };

    const runAutoTunerAction = async (action, runId) => {
      if (perfUiState.tunerBusy) return;
      perfUiState.tunerBusy = true;
      perfUiState.tunerBusyAction = action;
      perfUiState.tunerError = "";
      rerenderAutoTunerCard();
      try {
        const body = { action, mode: perfUiState.tunerMode || "standard" };
        if (runId) body.run_id = runId;
        const res = await host.apiPost("/performance/auto-tune", body);
        const runObj = res && typeof res === "object" ? res.tuner || res : null;
        perfUiState.tunerBusy = false;
        perfUiState.tunerBusyAction = "";
        if (runObj && typeof runObj === "object") {
          perfUiState.tunerRun = runObj;
          perfUiState.tunerState = Object.assign({}, perfUiState.tunerState || { available: true }, {
            available: runObj.available !== false,
            can_rollback: Boolean(runObj.can_rollback),
            last_run: runObj,
          });
          if (action === "probe") {
            if (runObj.vetoed) {
              host.toast("质量退化超过 1% · 已自动拦截回滚", "warn");
            } else if (runObj.applied) {
              host.toast("防退化探测通过并已应用优化配置", "ok");
            } else {
              host.toast("防退化探测完成，可查看前后对比并决定是否应用", "ok");
            }
          } else if (action === "apply") {
            if (runObj.vetoed) {
              host.toast("质量退化超过 1% · 已自动拦截回滚", "warn");
            } else {
              if (typeof host.invalidateConfigAndPool === "function") host.invalidateConfigAndPool();
              host.toast("已安全应用检索优化配置", "ok");
            }
          } else if (action === "rollback") {
            if (typeof host.invalidateConfigAndPool === "function") host.invalidateConfigAndPool();
            host.toast("已一键回滚至调优前的检索配置", "ok");
          }
        }
        rerenderAutoTunerCard();
      } catch (error) {
        perfUiState.tunerBusy = false;
        perfUiState.tunerBusyAction = "";
        perfUiState.tunerError = "调优操作失败：" + ((error && error.message) || "请稍后重试");
        if (typeof host.toast === "function") host.toast(perfUiState.tunerError, "error");
        rerenderAutoTunerCard();
      }
    };

    const bindControls = () => {
      const cardEl = $("#perfAutoTunerCard", node);
      if (!cardEl) return;
      $$("[data-tuner-mode]", cardEl).forEach((btn) => {
        btn.addEventListener("click", () => {
          const nextMode = compact(btn.dataset.tunerMode, "standard");
          if (perfUiState.tunerMode === nextMode) return;
          perfUiState.tunerMode = nextMode;
          $$("[data-tuner-mode]", cardEl).forEach((b) => {
            const active = b.dataset.tunerMode === nextMode;
            b.classList.toggle("is-active", active);
            b.setAttribute("aria-checked", active ? "true" : "false");
          });
        });
      });
      const runBtn = $("#perfAutoTuneRunBtn", cardEl);
      if (runBtn) {
        runBtn.addEventListener("click", () => runAutoTunerAction("probe", ""));
      }
      const applyBtn = $("#perfAutoTuneApplyBtn", cardEl);
      if (applyBtn) {
        applyBtn.addEventListener("click", () => runAutoTunerAction("apply", compact(applyBtn.dataset.tunerRunId)));
      }
      const rollbackBtn = $("#perfAutoTuneRollbackBtn", cardEl);
      if (rollbackBtn) {
        rollbackBtn.addEventListener("click", () => runAutoTunerAction("rollback", compact(rollbackBtn.dataset.tunerRunId)));
      }
    };
    bindControls();
  }

  const api = {
    configure,
    lineageNavStack,
    lineageMemoryTypeLabel,
    lineageEventTypeLabel,
    lineageLifecycleLabel,
    lineageAssertionStatusLabel,
    lineageValidityBadge,
    renderLineageMemoryChipHtml,
    renderLineageDrawerHtml,
    openLineageDrawer,
    MICRO_TRACE_KIND_META,
    MICRO_TRACE_STAGE_GUIDE,
    resolveMicroTraceStageStyle,
    normalizeMicroTraceStages,
    renderMicroLiveTracesHtml,
    handleMicroLiveTraceClick,
    hydrateMicroLiveTraces,
    fmtPerfSignedPct,
    fmtPerfRatioPct,
    fmtPerfLatencyMs,
    resolvePerfWalHealth,
    renderPerfWalHealthBadgeHtml,
    renderPerfWalFallbackNoteHtml,
    renderPerfAutoTunerCardHtml,
    bindPerfAutoTunerControls,
  };

  return api;
});

"""Modular panel diagnostics API handlers and trace/lineage enrichment.

Keeps ``page_api.py`` strictly under the module size ratchet while cleanly
exposing:
  - ``GET/POST /performance/auto-tune`` (guardrailed 1-click retrieval tuner);
  - Enriched ``/recall-traces`` (normalized waterfall ``stages``, ``total_ms``,
    ``sq8`` coarse/rerank stats, and ``selected_items``);
  - SQLite ``wal_health`` probe status injection for ``/performance/tuning`` & ``/stats``.
"""

from __future__ import annotations

from typing import Any

from .models import clean_text
from .retrieval_auto_tuner import AutoTunerBusyError, get_service_auto_tuner

_STAGE_LABELS_ZH: dict[str, tuple[str, str]] = {
    "embedding": ("向量编码", "将当前查询编码为稠密语义向量"),
    "embedding_ms": ("向量编码", "将当前查询编码为稠密语义向量"),
    "sq8_coarse": ("SQ8 粗筛 → 精确重排", "8-bit 标量量化粗筛后执行 float32 精确余弦重排"),
    "sq8_stage1_ms": ("SQ8 粗筛", "Pure-NumPy 8-bit 标量量化快速粗筛"),
    "sq8_stage2_ms": ("float32 精确重排", "对粗筛候选执行无损 float32 余弦精确重排"),
    "vector": ("向量检索", "在作用域授权向量库内执行余弦相似度召回"),
    "vector_ms": ("向量检索", "在作用域授权向量库内执行余弦相似度召回"),
    "fts5": ("FTS5 全文检索", "SQLite FTS5 BM25 词面精确与双字匹配"),
    "fts_ms": ("FTS5 全文检索", "SQLite FTS5 BM25 词面精确与双字匹配"),
    "bm25_ms": ("FTS5 全文检索", "SQLite FTS5 BM25 词面精确与双字匹配"),
    "graph_ppr": ("图谱 PPR 扩散", "基于话题门控的个性化 PageRank 关联回忆"),
    "ppr_ms": ("图谱 PPR 扩散", "基于话题门控的个性化 PageRank 关联回忆"),
    "episode_kg_ppr": ("Episode / 图谱召回", "一等事件片段与话题门控图谱协同扩展"),
    "rrf": ("RRF 多路融合", "加权倒数排名融合与去重合并"),
    "fusion_ms": ("RRF 多路融合", "加权倒数排名融合与去重合并"),
    "rerank": ("精排打分", "交叉编码器 / 重排模型精排"),
    "rerank_ms": ("精排打分", "交叉编码器 / 重排模型精排"),
    "gate": ("门控过滤", "EVT 显著性门控、可见性与预算裁剪"),
    "gate_ms": ("门控过滤", "EVT 显著性门控、可见性与预算裁剪"),
    "candidates_ms": ("候选加载", "从作用域隔离存储读取活跃记忆候选集"),
}


def enrich_trace_entry_payload(raw_entry: dict[str, Any]) -> dict[str, Any]:
    """Attach normalized ``stages``, ``total_ms``, ``sq8``, and ``selected_items`` to a trace dict."""
    entry = dict(raw_entry)
    timings = entry.get("stage_timings_ms")
    if not isinstance(timings, dict):
        timings = {}
    extra = entry.get("extra")
    if not isinstance(extra, dict):
        extra = {}

    sq8_raw = extra.get("sq8")
    sq8_payload: dict[str, Any] | None = None
    if isinstance(sq8_raw, dict):
        sq8_payload = {
            "active": bool(sq8_raw.get("active", False)),
            "mode": clean_text(sq8_raw.get("mode") or "auto", 32),
            "total_vectors": int(sq8_raw.get("total_vectors") or 0),
            "coarse_candidates": int(sq8_raw.get("coarse_candidates") or 0),
            "exact_reranked": int(sq8_raw.get("exact_reranked") or 0),
        }

    stages: list[dict[str, Any]] = []
    explicit_stages = extra.get("stages")
    if isinstance(explicit_stages, list) and explicit_stages:
        for st in explicit_stages:
            if not isinstance(st, dict):
                continue
            sid = clean_text(st.get("id") or st.get("stage"), 48)
            default_lbl, default_desc = _STAGE_LABELS_ZH.get(sid, (sid or "阶段", ""))
            stages.append(
                {
                    "id": sid,
                    "label_zh": clean_text(st.get("label_zh") or default_lbl, 80),
                    "duration_ms": round(float(st.get("duration_ms") or 0.0), 2),
                    "candidates_in": int(st.get("candidates_in") or 0),
                    "candidates_out": int(st.get("candidates_out") or 0),
                    "detail_zh": clean_text(st.get("detail_zh") or default_desc, 160),
                }
            )
    else:
        counts_map = extra.get("stage_counts") if isinstance(extra.get("stage_counts"), dict) else {}
        for key, raw_ms in timings.items():
            k = clean_text(key, 64)
            if not k or k == "total_ms":
                continue
            try:
                dur = round(float(raw_ms), 2)
            except (TypeError, ValueError):
                continue
            lbl, desc = _STAGE_LABELS_ZH.get(k, (k, ""))
            if k in {"sq8_coarse", "sq8_stage1_ms"} and sq8_payload and sq8_payload.get("active"):
                coarse_n = sq8_payload["coarse_candidates"]
                lbl = f"SQ8 粗筛 → Top-{coarse_n} 精确重排"
                c_in = sq8_payload["total_vectors"]
                c_out = coarse_n
            else:
                cnt = counts_map.get(k) if isinstance(counts_map.get(k), dict) else {}
                c_in = int(cnt.get("in") or cnt.get("candidates_in") or 0)
                c_out = int(cnt.get("out") or cnt.get("candidates_out") or 0)
            stages.append(
                {
                    "id": k,
                    "label_zh": lbl,
                    "duration_ms": dur,
                    "candidates_in": c_in,
                    "candidates_out": c_out,
                    "detail_zh": desc,
                }
            )
        if sq8_payload and sq8_payload.get("active") and not any(
            s["id"] in {"sq8_coarse", "sq8_stage1_ms"} for s in stages
        ):
            s1 = float(sq8_raw.get("stage1_ms") or 0.0) if isinstance(sq8_raw, dict) else 0.0
            s2 = float(sq8_raw.get("stage2_ms") or 0.0) if isinstance(sq8_raw, dict) else 0.0
            coarse_n = sq8_payload["coarse_candidates"]
            stages.insert(
                0,
                {
                    "id": "sq8_coarse",
                    "label_zh": f"SQ8 粗筛 → Top-{coarse_n} 精确重排",
                    "duration_ms": round(s1 + s2, 2),
                    "candidates_in": sq8_payload["total_vectors"],
                    "candidates_out": coarse_n,
                    "detail_zh": "Pure-NumPy 8-bit 标量量化粗筛后执行 float32 精确重排",
                },
            )

    raw_total = timings.get("total_ms")
    if raw_total is not None:
        try:
            total_ms = round(float(raw_total), 2)
        except (TypeError, ValueError):
            total_ms = round(sum(float(s["duration_ms"]) for s in stages), 2)
    else:
        total_ms = round(sum(float(s["duration_ms"]) for s in stages), 2)

    selected_items: list[dict[str, Any]] = []
    raw_sel_items = extra.get("selected_items")
    if isinstance(raw_sel_items, list):
        for item in raw_sel_items[:16]:
            if not isinstance(item, dict):
                continue
            mid = clean_text(item.get("id"), 120)
            if not mid:
                continue
            selected_items.append(
                {
                    "id": mid,
                    "memory_type": clean_text(item.get("memory_type"), 48),
                    "content_preview": clean_text(item.get("content_preview") or item.get("preview"), 180),
                    "score": round(float(item.get("score") or 0.0), 4),
                }
            )
    elif isinstance(entry.get("selected_ids"), list):
        for mid in entry["selected_ids"][:16]:
            cmid = clean_text(mid, 120)
            if cmid:
                selected_items.append({"id": cmid, "memory_type": "", "content_preview": "", "score": 0.0})

    entry["total_ms"] = total_ms
    entry["stages"] = stages
    entry["sq8"] = sq8_payload
    entry["selected_items"] = selected_items
    return entry


def get_store_wal_health_dict(service: Any) -> dict[str, Any]:
    """Read the active SQLite WAL probe health payload from ``service.store``."""
    store = getattr(service, "store", None)
    getter = getattr(store, "wal_health_status", None)
    if callable(getter):
        try:
            data = getter()
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    probe = getattr(store, "_wal_probe_result", None)
    if probe is not None and callable(getattr(probe, "to_dict", None)):
        return probe.to_dict()
    return {
        "wal_mode": True,
        "journal_mode": "WAL",
        "requested_mode": "auto",
        "healthy": True,
        "fallback_reason": "",
        "filesystem": "",
        "probe_ms": 0.0,
        "label_zh": "WAL 高速并发模式",
        "detail_zh": "当前磁盘支持 SQLite WAL 并发读写，已启用多连接读池。",
    }


async def handle_performance_auto_tune(api: Any, req_method: str):
    """Handler for ``GET/POST /performance/auto-tune``."""
    service = getattr(api.plugin, "service", None)
    if service is None:
        return api._err("service unavailable", 503)
    tuner = get_service_auto_tuner(service)
    if str(req_method or "GET").upper() == "GET":
        return api._ok({"tuner": tuner.status()})

    if api._dashboard_admin_state() == "denied":
        return api._admin_required_response()

    payload = await api._json()
    if not isinstance(payload, dict):
        payload = {}
    action = clean_text(payload.get("action") or "probe", 24).lower()
    mode = clean_text(payload.get("mode") or "standard", 24).lower()
    run_id = clean_text(payload.get("run_id") or "", 80)
    auto_apply = bool(payload.get("auto_apply", False))

    try:
        if action == "probe":
            run_obj = await tuner.probe(service, mode=mode)
            if auto_apply and not run_obj.get("vetoed"):
                run_obj = await tuner.apply(service, run_id=str(run_obj.get("run_id") or ""))
            return api._ok({"tuner": run_obj})
        if action == "apply":
            run_obj = await tuner.apply(service, run_id=run_id)
            return api._ok({"tuner": run_obj})
        if action == "rollback":
            run_obj = await tuner.rollback(service)
            return api._ok({"tuner": run_obj})
        return api._err(f"unsupported auto-tune action: {action}", 400)
    except AutoTunerBusyError as exc:
        return api._err(str(exc), 409)
    except ValueError as exc:
        return api._err(str(exc), 400)
    except Exception as exc:
        return api._err(f"自动调优执行失败: {exc}", 500)

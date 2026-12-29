"""Zero-lexicon Health Clinic offline preview & tagging for legacy tool-availability claims (Refs #249).

Detects unmigrated historical self-report / summary memories that claim an
assistant tool/capability failure without relying on hardcoded natural-language
wordlists:
  1. Local embedding Semantic Prototype margin (``failure_centroid`` vs
     ``daily_life_centroid``), mirroring Probe 6.
  2. Optional caller-supplied semantic reviewer (``classifier_fn``, e.g. LLM /
     Laya offline classification).
  3. Exact identifier-boundary matching against explicit ``known_tool_names``
     when provided by the host/caller.

Applying the repair is strictly non-destructive and idempotent: it writes
``metadata.tool_availability_claim = True`` (plus optional ``affected_tools``
and an audit stamp) without deleting or archiving any user memory.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
import inspect
import math
import re
import sqlite3
from typing import Any

from .models import clean_text, json_dumps, json_loads, utc_now

PROBE_LEGACY_TOOL_AVAILABILITY_CLAIM = "legacy_tool_availability_claim"
TOOL_AVAILABILITY_PROTOTYPE_METADATA_KEY = "health_clinic_tool_availability_prototype_v1"

# Concept anchor sentences used ONLY for local vector centroid embedding
# (never substring- or regex-matched against memory content).
TOOL_FAILURE_PROTOTYPE_ANCHORS: tuple[str, ...] = (
    "助手尝试调用外部功能接口执行任务时失败、超时或返回不可用报错",
    "因为当前自动化工具暂时无响应或服务故障，未能完成生成图片或查询操作",
    "记录到某项系统能力在当时调用出错且没有返回结果，暂时无法正常使用",
)
DAILY_LIFE_PROTOTYPE_ANCHORS: tuple[str, ...] = (
    "朋友分享日常生活琐事、聊聊自己电脑软件、浏览网页、饮食或工作学习经历",
    "两个人聊天交流真实心情、回忆一起经历的事情以及接下来的日常安排",
    "记录对方个人偏好、生活习惯、人际关系与随口吐槽，与助手能力故障无关",
)

DEFAULT_TOOL_CLAIM_MIN_SIMILARITY = 0.64
DEFAULT_TOOL_CLAIM_MIN_MARGIN = 0.12

_LEGACY_CANDIDATE_MEMORY_TYPES: tuple[str, ...] = (
    "conversation_summary",
    "self_action",
    "self_experience",
    "self_reflection",
)
_MAX_SCAN_SAMPLES = 8
_MAX_PREVIEW_ITEMS = 50


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _l2_normalize(vec: Any) -> list[float]:
    if not isinstance(vec, (list, tuple)) or not vec:
        return []
    out: list[float] = []
    sq_sum = 0.0
    for item in vec:
        if isinstance(item, bool):
            return []
        try:
            fv = float(item)
        except (TypeError, ValueError):
            return []
        if not math.isfinite(fv):
            return []
        out.append(fv)
        sq_sum += fv * fv
    norm = math.sqrt(sq_sum)
    if not math.isfinite(norm) or norm <= 0.0:
        return []
    return [v / norm for v in out]


def _centroid(vectors: Iterable[list[float]]) -> list[float]:
    rows = [v for v in vectors if v]
    if not rows:
        return []
    dim = len(rows[0])
    acc = [0.0] * dim
    used = 0
    for vec in rows:
        if len(vec) != dim:
            continue
        for i, val in enumerate(vec):
            acc[i] += val
        used += 1
    if not used:
        return []
    return _l2_normalize(acc)


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    return float(sum(x * y for x, y in zip(a, b)))


def _normalize_prototype_payload(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, Mapping):
        return None
    failure = _l2_normalize(payload.get("failure_centroid"))
    if not failure:
        return None
    dim = int(payload.get("dimension") or len(failure))
    if dim != len(failure):
        return None
    daily = _l2_normalize(payload.get("daily_centroid"))
    if daily and len(daily) != dim:
        daily = []
    return {
        "provider_id": clean_text(payload.get("provider_id"), 160),
        "model_name": clean_text(payload.get("model_name"), 160),
        "dimension": dim,
        "failure_centroid": failure,
        "daily_centroid": daily,
        "updated_at": clean_text(payload.get("updated_at"), 64),
    }


def _read_prototype(conn: sqlite3.Connection, *, service: Any = None) -> dict[str, Any] | None:
    if service is not None:
        override = _normalize_prototype_payload(
            getattr(service, "_health_clinic_tool_availability_prototype", None)
        )
        if override is not None:
            return override
    if not _table_exists(conn, "schema_metadata"):
        return None
    try:
        row = conn.execute(
            "SELECT value FROM schema_metadata WHERE key = ?",
            (TOOL_AVAILABILITY_PROTOTYPE_METADATA_KEY,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    raw_val = row["value"] if isinstance(row, sqlite3.Row) else row[0]
    return _normalize_prototype_payload(json_loads(raw_val, None))


def save_tool_availability_prototype_sync(
    store: Any,
    *,
    provider_id: str,
    dimension: int,
    failure_centroid: list[float],
    daily_centroid: list[float] | None = None,
    model_name: str = "",
) -> dict[str, Any]:
    """Persist normalized tool-availability semantic prototype vectors in ``schema_metadata``."""
    norm_failure = _l2_normalize(failure_centroid)
    if not norm_failure or int(dimension) != len(norm_failure):
        raise ValueError("Invalid tool-availability failure centroid vector")
    norm_daily = _l2_normalize(daily_centroid) if daily_centroid else []
    if norm_daily and len(norm_daily) != len(norm_failure):
        norm_daily = []
    now = utc_now()
    payload = {
        "provider_id": clean_text(provider_id, 160),
        "model_name": clean_text(model_name, 160),
        "dimension": len(norm_failure),
        "failure_centroid": norm_failure,
        "daily_centroid": norm_daily,
        "updated_at": now,
    }
    with store._lock:
        with store._transaction_sync():
            store._conn.execute(
                """
                INSERT INTO schema_metadata(key, value, updated_at) VALUES(?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (TOOL_AVAILABILITY_PROTOTYPE_METADATA_KEY, json_dumps(payload), now),
            )
    return payload


def _read_tool_availability_prototype_cache_state_sync(
    store: Any,
    service: Any = None,
    resolved_provider: str = "",
) -> tuple[dict[str, Any] | None, Any, int]:
    from .health_clinic import _read_prototype_validation_context

    with store._read_conn_sync() as conn:
        existing = _read_prototype(conn, service=service)
        active_fp, observed_dim = _read_prototype_validation_context(conn, resolved_provider)
        return existing, active_fp, observed_dim


async def warm_tool_availability_prototype(
    store: Any,
    *,
    service: Any = None,
    embed_fn: Any = None,
    provider_id: str | None = None,
    force: bool = False,
) -> dict[str, Any] | None:
    """Embed concept anchor sentences once and cache the prototype centroids in ``schema_metadata``."""
    from .health_clinic import (
        _is_cached_prototype_valid,
        _read_active_fingerprint_sync,
        _resolve_clinic_embedder,
        _resolve_expected_prototype_identity,
        _run_store_op,
    )

    embedder, resolved_provider = await _resolve_clinic_embedder(
        store,
        service=service,
        embed_fn=embed_fn,
        provider_id=provider_id or "",
    )
    if embedder is None:
        return None

    is_custom_embed = bool(
        callable(embed_fn) or getattr(embedder, "_clinic_is_custom_embed_fn", False)
    )
    existing: dict[str, Any] | None = None
    active_fp: Any = None
    observed_dim = 0
    if not force:
        existing, active_fp, observed_dim = await _run_store_op(
            store,
            _read_tool_availability_prototype_cache_state_sync,
            store,
            service=service,
            resolved_provider=resolved_provider,
        )
    elif (
        not clean_text(getattr(embedder, "_clinic_model_name", ""), 160)
        and resolved_provider
        and not is_custom_embed
        and store is not None
    ):
        try:
            active_fp = await _run_store_op(store, _read_active_fingerprint_sync, store)
        except Exception:
            active_fp = None

    expected_model, expected_dim = _resolve_expected_prototype_identity(
        embedder,
        resolved_provider,
        active_fp=active_fp,
        observed_dim=observed_dim,
        custom_embed_fn=is_custom_embed,
    )
    if not force and _is_cached_prototype_valid(
        existing,
        resolved_provider=resolved_provider,
        expected_model=expected_model,
        expected_dim=expected_dim,
        custom_embed_fn=is_custom_embed,
    ):
        return existing

    async def _embed_all(texts: tuple[str, ...]) -> list[list[float]]:
        out: list[list[float]] = []
        for text in texts:
            raw = embedder(text)
            if inspect.isawaitable(raw):
                raw = await raw
            vec = _l2_normalize(raw)
            if vec:
                out.append(vec)
        return out

    failure_vecs = await _embed_all(TOOL_FAILURE_PROTOTYPE_ANCHORS)
    if not failure_vecs:
        return None
    failure_centroid = _centroid(failure_vecs)
    if not failure_centroid:
        return None
    daily_vecs = await _embed_all(DAILY_LIFE_PROTOTYPE_ANCHORS)
    daily_centroid = _centroid(daily_vecs)
    return await _run_store_op(
        store,
        save_tool_availability_prototype_sync,
        store,
        provider_id=resolved_provider,
        model_name=expected_model,
        dimension=len(failure_centroid),
        failure_centroid=failure_centroid,
        daily_centroid=daily_centroid,
    )


def _match_known_tool_identifiers(text: str, known_tool_names: Iterable[str] | None) -> list[str]:
    if not text or not known_tool_names:
        return []
    lowered = text.lower()
    seen: list[str] = []
    seen_low: set[str] = set()
    for raw_name in known_tool_names:
        orig = clean_text(raw_name, 80)
        low = orig.lower()
        if len(low) < 4 or low in seen_low:
            continue
        if re.search(rf"(?<![a-z0-9_]){re.escape(low)}(?![a-z0-9_])", lowered):
            seen_low.add(low)
            seen.append(orig)
            if len(seen) >= 4:
                break
    return seen


def inspect_legacy_tool_availability_claims(
    conn: sqlite3.Connection,
    *,
    service: Any = None,
    store: Any = None,
    classifier_fn: Callable[[dict[str, Any]], Any] | None = None,
    known_tool_names: Iterable[str] | None = None,
    min_similarity: float | None = None,
    min_margin: float | None = None,
) -> dict[str, Any]:
    """Read-only scan for unmigrated legacy tool-availability claims (zero keyword lexicons)."""
    from .health_clinic import _decode_unit_embedding_vector

    if not _table_exists(conn, "memories"):
        return {
            "prototype_ready": False,
            "provider_id": "",
            "dimension": 0,
            "scanned_count": 0,
            "flagged_rows": [],
        }

    prototype = _read_prototype(conn, service=service)
    has_embeddings_table = _table_exists(conn, "memory_embeddings")
    eff_min_sim = float(DEFAULT_TOOL_CLAIM_MIN_SIMILARITY if min_similarity is None else min_similarity)
    eff_min_margin = float(DEFAULT_TOOL_CLAIM_MIN_MARGIN if min_margin is None else min_margin)
    clean_known_tools = [
        clean_text(name, 80)
        for name in (known_tool_names or ())
        if len(clean_text(name, 80)) >= 4
    ]
    if not clean_known_tools and service is not None:
        raw_known = getattr(service, "_health_clinic_known_tool_names", None)
        if isinstance(raw_known, (list, tuple, set, frozenset)):
            clean_known_tools = [
                clean_text(name, 80) for name in raw_known if len(clean_text(name, 80)) >= 4
            ]
    eff_classifier = classifier_fn or (
        getattr(service, "_health_clinic_tool_claim_classifier", None) if service is not None else None
    )

    # Semantic prototype or semantic classifier is required to confirm unavailability;
    # known_tool_names alone is strictly an auxiliary clue (never short-circuits daily memories).
    if prototype is None and not callable(eff_classifier):
        return {
            "prototype_ready": False,
            "provider_id": "",
            "dimension": 0,
            "scanned_count": 0,
            "flagged_rows": [],
        }

    type_marks = ",".join("?" for _ in _LEGACY_CANDIDATE_MEMORY_TYPES)
    proto_dim = int(prototype["dimension"]) if prototype is not None else 0
    proto_provider = str(prototype["provider_id"]) if prototype is not None else ""
    failure_centroid = prototype["failure_centroid"] if prototype is not None else []
    daily_centroid = (prototype.get("daily_centroid") or []) if prototype is not None else []

    if prototype is not None and has_embeddings_table:
        sql = f"""
            SELECT m.rowid AS _rowid, m.id, m.memory_type, m.content, m.metadata,
                   e.provider_id AS emb_provider_id, e.dimension AS emb_dimension, e.vector AS emb_vector
            FROM memories m
            LEFT JOIN memory_embeddings e
              ON e.memory_id = m.id
             AND e.dimension = ?
             {"AND e.provider_id = ?" if proto_provider else ""}
            WHERE m.lifecycle != 'archived'
              AND COALESCE(m.validity_status, 'active') NOT IN ('archived', 'deleted', 'superseded', 'quarantined')
              AND m.memory_type IN ({type_marks})
            ORDER BY m.rowid ASC
        """
        params: list[Any] = [proto_dim]
        if proto_provider:
            params.append(proto_provider)
        params.extend(_LEGACY_CANDIDATE_MEMORY_TYPES)
    else:
        sql = f"""
            SELECT m.rowid AS _rowid, m.id, m.memory_type, m.content, m.metadata,
                   NULL AS emb_provider_id, 0 AS emb_dimension, NULL AS emb_vector
            FROM memories m
            WHERE m.lifecycle != 'archived'
              AND COALESCE(m.validity_status, 'active') NOT IN ('archived', 'deleted', 'superseded', 'quarantined')
              AND m.memory_type IN ({type_marks})
            ORDER BY m.rowid ASC
        """
        params = list(_LEGACY_CANDIDATE_MEMORY_TYPES)

    scanned_count = 0
    flagged_rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    cursor = conn.execute(sql, tuple(params))
    while True:
        batch = cursor.fetchmany(200)
        if not batch:
            break
        for row in batch:
            mid = str(row["id"])
            if mid in seen_ids:
                continue
            seen_ids.add(mid)
            meta = json_loads(row["metadata"], {})
            if not isinstance(meta, dict):
                meta = {}
            # Skip already-structured / already-tagged records (strictly idempotent).
            if (
                "tool_availability_claim" in meta
                or "transient_tool_failure" in meta
                or (isinstance(meta.get("affected_tools"), list) and bool(meta.get("affected_tools")))
            ):
                continue

            scanned_count += 1
            content = clean_text(row["content"], 800)
            canonical = clean_text(meta.get("canonical_summary"), 800)
            combined = f"{content}\n{canonical}".strip() if canonical and canonical != content else content
            if not combined:
                continue

            matched_tools: list[str] = _match_known_tool_identifiers(combined, clean_known_tools)
            signal_source = ""
            sim_failure: float | None = None
            sim_daily: float | None = None
            margin: float | None = None

            # Semantic confirmation MUST run first (never short-circuit on bare tool names
            # such as "schedule", "weather", or "poke" appearing in ordinary daily chat).
            if callable(eff_classifier):
                try:
                    verdict = eff_classifier(
                        {
                            "id": mid,
                            "memory_type": clean_text(row["memory_type"], 40),
                            "content": content,
                            "canonical_summary": canonical,
                            "metadata": meta,
                            "matched_tools": list(matched_tools),
                        }
                    )
                except Exception:
                    verdict = False
                if isinstance(verdict, Mapping):
                    if bool(verdict.get("tool_availability_claim") or verdict.get("flagged")):
                        signal_source = clean_text(verdict.get("source"), 40) or "classifier"
                        raw_tools = verdict.get("affected_tools")
                        if isinstance(raw_tools, list):
                            matched_tools = [
                                clean_text(t, 80) for t in raw_tools if clean_text(t, 80)
                            ][:4]
                elif bool(verdict):
                    signal_source = "classifier"

            if not signal_source and prototype is not None and row["emb_vector"] is not None:
                v_mem = _decode_unit_embedding_vector(row["emb_vector"], int(row["emb_dimension"] or 0))
                if v_mem and len(v_mem) == proto_dim:
                    sim_f = _cosine(v_mem, failure_centroid)
                    sim_d = _cosine(v_mem, daily_centroid) if daily_centroid else 0.0
                    cur_margin = sim_f - sim_d
                    if sim_f >= eff_min_sim and cur_margin >= eff_min_margin:
                        signal_source = (
                            "semantic_prototype+tool_identifier"
                            if matched_tools
                            else "semantic_prototype"
                        )
                        sim_failure = round(sim_f, 4)
                        sim_daily = round(sim_d, 4)
                        margin = round(cur_margin, 4)

            if not signal_source:
                continue

            flagged_rows.append(
                {
                    "memory_id": mid,
                    "rowid": int(row["_rowid"]),
                    "memory_type": clean_text(row["memory_type"], 40),
                    "signal_source": signal_source,
                    "affected_tools": matched_tools,
                    "sim_failure": sim_failure,
                    "sim_daily": sim_daily,
                    "margin": margin,
                    "content_preview": clean_text(content, 120),
                }
            )

    flagged_rows.sort(
        key=lambda item: (
            -(float(item["margin"]) if item["margin"] is not None else 1.0),
            item["memory_id"],
        )
    )
    return {
        "prototype_ready": prototype is not None,
        "provider_id": proto_provider,
        "dimension": proto_dim,
        "scanned_count": scanned_count,
        "flagged_rows": flagged_rows,
    }


def scan_legacy_tool_availability_claims(
    conn: sqlite3.Connection,
    *,
    service: Any = None,
    store: Any = None,
    classifier_fn: Callable[[dict[str, Any]], Any] | None = None,
    known_tool_names: Iterable[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build standard Health Clinic probe summary for legacy tool-availability claims."""
    from .health_clinic import _build_probe_item

    raw = inspect_legacy_tool_availability_claims(
        conn,
        service=service,
        store=store,
        classifier_fn=classifier_fn,
        known_tool_names=known_tool_names,
    )
    flagged = raw["flagged_rows"]
    affected = len(flagged)
    samples = [
        {
            "label": item["memory_id"],
            "memory_id": item["memory_id"],
            "signal_source": item["signal_source"],
            "affected_tools": list(item["affected_tools"]),
            "sim_failure": item["sim_failure"],
            "margin": item["margin"],
            "content_preview": item["content_preview"],
            "detail_zh": (
                f"旧记录 {item['memory_id']}（来源：{item['signal_source']}）：{item['content_preview']}"
            ),
        }
        for item in flagged[:_MAX_SCAN_SAMPLES]
    ]
    healthy_msg = (
        f"已检查 {raw['scanned_count']} 条未结构化旧记忆，未发现残留的工具故障断言记录。"
        if raw["prototype_ready"] or raw["scanned_count"] > 0
        else "当前无待迁移的旧工具故障记忆。"
    )
    probe = _build_probe_item(
        probe_id=PROBE_LEGACY_TOOL_AVAILABILITY_CLAIM,
        title_zh="旧工具故障记忆离线打标（#249）",
        description_zh=(
            "使用零词表语义原型或精确工具标识符扫描历史遗留的“工具不可用”旧记忆，"
            "非破坏性补写 tool_availability_claim=true 结构化标签，彻底替代脆弱关键词正则且零误伤日常记忆。"
        ),
        action_hint_zh="只写结构化标签（tool_availability_claim=true），不删不改任何记忆正文，完全幂等可撤销。",
        healthy_summary_zh=healthy_msg,
        issue_summary_zh=(
            f"发现 {affected} 条未打标的历史工具故障旧记忆，建议先预览后一键补写 tool_availability_claim=true 结构化标记。"
        ),
        issue_severity="warn",
        affected_count=affected,
        sample_items=samples,
    )
    return probe, raw


def build_legacy_tool_claim_preview_fields(
    conn: sqlite3.Connection,
    *,
    service: Any = None,
    store: Any = None,
    classifier_fn: Callable[[dict[str, Any]], Any] | None = None,
    known_tool_names: Iterable[str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str], dict[str, Any]]:
    """Build preview payload tuples for ``preview_health_clinic_fix_sync``."""
    probe, raw = scan_legacy_tool_availability_claims(
        conn,
        service=service,
        store=store,
        classifier_fn=classifier_fn,
        known_tool_names=known_tool_names,
    )
    flagged = raw["flagged_rows"]
    affected_items = [
        {
            "memory_id": item["memory_id"],
            "memory_type": item["memory_type"],
            "signal_source": item["signal_source"],
            "affected_tools": list(item["affected_tools"]),
            "sim_failure": item["sim_failure"],
            "margin": item["margin"],
            "content_preview": item["content_preview"],
            "detail_zh": (
                f"为旧记忆 {item['memory_id']} 补写 tool_availability_claim=true"
                + (f"（工具：{','.join(item['affected_tools'])}）" if item["affected_tools"] else "")
                + f"：{item['content_preview']}"
            ),
        }
        for item in flagged[:_MAX_PREVIEW_ITEMS]
    ]
    planned = (
        [
            f"为 {len(flagged)} 条历史未结构化工具故障记忆写入 metadata.tool_availability_claim = true（含审计戳）。",
            "仅更新结构化元数据，不删除、不归档、不改写任何记忆正文，普通生活记忆 0 受影响。",
        ]
        if flagged
        else ["当前未发现需要离线打标的历史工具故障记忆，无需修改。"]
    )
    counts = {
        "flagged_memories": len(flagged),
        "scanned_memories": int(raw.get("scanned_count") or 0),
        "prototype_ready": bool(raw.get("prototype_ready")),
    }
    return probe, affected_items, planned, counts


def apply_legacy_tool_availability_claims_sync(
    store: Any,
    *,
    service: Any = None,
    classifier_fn: Callable[[dict[str, Any]], Any] | None = None,
    known_tool_names: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Non-destructively tag flagged legacy memories with ``tool_availability_claim=True``."""
    from .health_clinic import _clear_store_clinic_caches

    with store._lock:
        with store._transaction_sync():
            conn = store._conn
            raw = inspect_legacy_tool_availability_claims(
                conn,
                service=service,
                store=store,
                classifier_fn=classifier_fn,
                known_tool_names=known_tool_names,
            )
            flagged = raw["flagged_rows"]
            if not flagged:
                return {
                    "affected": 0,
                    "already_healthy": True,
                    "details": {
                        "tagged_count": 0,
                        "memory_ids": [],
                    },
                }

            now = utc_now()
            tagged_ids: list[str] = []
            for item in flagged:
                mid = item["memory_id"]
                row = conn.execute(
                    "SELECT metadata FROM memories WHERE id = ?",
                    (mid,),
                ).fetchone()
                if row is None:
                    continue
                meta = json_loads(row["metadata"], {})
                if not isinstance(meta, dict):
                    meta = {}
                if meta.get("tool_availability_claim") is True:
                    continue
                meta["tool_availability_claim"] = True
                if item["affected_tools"] and not meta.get("affected_tools"):
                    meta["affected_tools"] = list(item["affected_tools"])
                meta["health_clinic_tool_availability_audit"] = {
                    "probe_id": PROBE_LEGACY_TOOL_AVAILABILITY_CLAIM,
                    "signal_source": item["signal_source"],
                    "sim_failure": item["sim_failure"],
                    "sim_daily": item["sim_daily"],
                    "margin": item["margin"],
                    "tagged_at": now,
                }
                conn.execute(
                    "UPDATE memories SET metadata = ?, updated_at = ? WHERE id = ?",
                    (json_dumps(meta), now, mid),
                )
                tagged_ids.append(mid)

            _clear_store_clinic_caches(store)
            return {
                "affected": len(tagged_ids),
                "already_healthy": len(tagged_ids) == 0,
                "details": {
                    "tagged_count": len(tagged_ids),
                    "memory_ids": tagged_ids,
                },
            }


__all__ = [
    "DAILY_LIFE_PROTOTYPE_ANCHORS",
    "DEFAULT_TOOL_CLAIM_MIN_MARGIN",
    "DEFAULT_TOOL_CLAIM_MIN_SIMILARITY",
    "PROBE_LEGACY_TOOL_AVAILABILITY_CLAIM",
    "TOOL_AVAILABILITY_PROTOTYPE_METADATA_KEY",
    "TOOL_FAILURE_PROTOTYPE_ANCHORS",
    "apply_legacy_tool_availability_claims_sync",
    "build_legacy_tool_claim_preview_fields",
    "inspect_legacy_tool_availability_claims",
    "save_tool_availability_prototype_sync",
    "scan_legacy_tool_availability_claims",
    "warm_tool_availability_prototype",
]

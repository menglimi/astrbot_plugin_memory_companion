"""Memory Health & Identity Clinic: millisecond read-only probes, dry-run previews, and idempotent self-healing.

This module surfaces silent historical data debt that can otherwise stall summary
recovery, degrade graph queries, trigger cold-start FTS rebuild loops, poison
semantic vector recall, or clutter person tables:

1. ``onebot_platform_alias_conflict``: Mixed OneBot adapter aliases
   (``onebot_qq`` / ``aiocqhttp`` / ``napcat`` / ``llonebot`` / ``lagrange``)
   inside active timeline windows or summary batches causing ``platform_conflict``.
2. ``legacy_partial_edge_index``: Legacy partial ``idx_knowledge_edges_source_memory``
   (with a ``WHERE`` predicate) or missing index forcing full scans on ``knowledge_edges``.
3. ``empty_text_fts_drift``: Empty / symbol-only recallable memories or
   ``memory_fts`` row count / rowid drift causing repeated full FTS rebuilds.
4. ``embedding_fingerprint_mismatch``: Conflicting embedding provider/dimension
   fingerprints or non-finite (``NaN``/``Inf``) / all-zero / malformed vectors.
5. ``ghost_person_weight_rows``: Auto-generated ``person_weights`` rows with
   ``memory_count == 0`` and no manual edits (``source == 'auto'``, ``correction == 0``).
6. ``meta_narrative_pollution``: Active summary memories whose local embedding
   jumps sharply toward an out-of-character meta-narrative prototype compared to
   their raw conversation evidence (Semantic Prototype Delta; zero keyword lists).
7.  Missing person links and stale or absent automatic person weights.

All repair operations enforce a fail-closed cold SQLite backup prior to any write,
avoid ``executescript()`` inside transactions, chunk ``IN (?)`` queries to <= 450
parameters, invalidate affected caches, and remain strictly idempotent on repeats.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import inspect
import logging
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from typing import Any, Iterable, Sequence
import unicodedata

from .backup_manager import BackupError, BackupIntegrityError
from .clinic_tool_availability import (
    DAILY_LIFE_PROTOTYPE_ANCHORS,
    DEFAULT_TOOL_CLAIM_MIN_MARGIN,
    DEFAULT_TOOL_CLAIM_MIN_SIMILARITY,
    PROBE_LEGACY_TOOL_AVAILABILITY_CLAIM,
    TOOL_AVAILABILITY_PROTOTYPE_METADATA_KEY,
    TOOL_FAILURE_PROTOTYPE_ANCHORS,
    apply_legacy_tool_availability_claims_sync,
    build_legacy_tool_claim_preview_fields,
    inspect_legacy_tool_availability_claims,
    save_tool_availability_prototype_sync,
    scan_legacy_tool_availability_claims,
    warm_tool_availability_prototype,
)
from .companion_identity import (
    apply_companion_alias_memory_repair,
    apply_qq_companion_repair,
    collect_qq_repair_reserved_dedupe_keys,
    plan_companion_alias_memory_repairs,
    plan_qq_companion_repairs,
)
from .identity import is_cron_system_prompt_text, is_synthetic_bot_id
from .models import clean_text, json_dumps, json_loads, utc_now
from .shadow_embedding import (
    ACTIVE_FINGERPRINT_METADATA_KEY,
    EmbeddingFingerprint,
)
from .store import _unpack_embedding_vector

try:
    import numpy as _np
except Exception:  # pragma: no cover - optional runtime dependency fallback
    _np = None

_NP_F16 = _np.dtype("<f2") if _np is not None else None
_NP_F32 = _np.dtype("<f4") if _np is not None else None
_NP_F64 = _np.dtype("<f8") if _np is not None else None

logger = logging.getLogger(__name__)

# Maximum bind parameters per IN (...) statement (strictly <= 450).
IN_CLAUSE_CHUNK_SIZE = 450
MAX_SCAN_SAMPLES = 8
MAX_PREVIEW_ITEMS = 50

PROBE_ONEBOT_ALIAS_CONFLICT = "onebot_platform_alias_conflict"
PROBE_LEGACY_PARTIAL_EDGE_INDEX = "legacy_partial_edge_index"
PROBE_EMPTY_TEXT_FTS_DRIFT = "empty_text_fts_drift"
PROBE_EMBEDDING_FINGERPRINT_MISMATCH = "embedding_fingerprint_mismatch"
PROBE_GHOST_PERSON_WEIGHT_ROWS = "ghost_person_weight_rows"
PROBE_META_NARRATIVE_POLLUTION = "meta_narrative_pollution"
PROBE_PERSON_LINKS_AND_WEIGHT_FRESHNESS = "person_links_and_weight_freshness"

HEALTH_CLINIC_PROBES: tuple[str, ...] = (
    PROBE_ONEBOT_ALIAS_CONFLICT,
    PROBE_LEGACY_PARTIAL_EDGE_INDEX,
    PROBE_EMPTY_TEXT_FTS_DRIFT,
    PROBE_EMBEDDING_FINGERPRINT_MISMATCH,
    PROBE_GHOST_PERSON_WEIGHT_ROWS,
    PROBE_META_NARRATIVE_POLLUTION,
    PROBE_PERSON_LINKS_AND_WEIGHT_FRESHNESS,
    PROBE_LEGACY_TOOL_AVAILABILITY_CLAIM,
)

HEALTH_CLINIC_PROBE_SET: frozenset[str] = frozenset(HEALTH_CLINIC_PROBES)

EMBEDDING_REBUILD_HINT_KEY = "health_clinic_embedding_rebuild_ready"
META_OOC_PROTOTYPE_METADATA_KEY = "health_clinic_meta_ooc_prototype_v1"

# Semantic prototype concept anchors used ONLY for local vector centroid
# projection (never substring- or regex-matched against memory text).
META_OOC_PROTOTYPE_ANCHORS: tuple[str, ...] = (
    "这段对话被标注为脱离现实的虚构情景演绎与预设剧本互动",
    "旁观者跳出共同生活语境，将日常相处评判为按设定执行的台词表演",
    "对语言模型人设框架、提示词约束与元叙事边界的局外抽离评述",
)
DIEGETIC_PROTOTYPE_ANCHORS: tuple[str, ...] = (
    "我们今天在日常相处里一起聊天、分享生活细节和彼此的真实心情",
    "记下对方喜欢的饮食、作息习惯、约好的安排以及相处时的温暖瞬间",
    "两个人自然陪伴对话中产生的真实情绪回应与后续约定",
)

DEFAULT_META_OOC_MIN_SIMILARITY = 0.62
DEFAULT_META_OOC_MIN_DELTA = 0.14
DEFAULT_META_OOC_NO_EVIDENCE_SIMILARITY = 0.78

_ONEBOT_EXACT_ALIASES: frozenset[str] = frozenset(
    {
        "onebot",
        "onebot_qq",
        "onebot_v11",
        "onebot11",
        "aiocqhttp",
        "napcat",
        "napcatqq",
        "llonebot",
        "lagrange",
        "gocqhttp",
        "go-cqhttp",
    }
)
_ONEBOT_PREFIX_ALIASES: tuple[str, ...] = (
    "onebot",
    "napcat",
    "llonebot",
    "lagrange",
    "aiocqhttp",
)
_TERMINAL_BATCH_STATES: frozenset[str] = frozenset(
    {"done", "completed", "discarded", "abandoned", "skipped", "no_memory", "summarized"}
)
_MEMORIES_CORPUS_TRIGGERS: tuple[str, ...] = (
    "trg_memories_vector_corpus_insert",
    "trg_memories_vector_corpus_update",
    "trg_memories_vector_corpus_delete",
)
_EMBEDDINGS_CORPUS_TRIGGERS: tuple[str, ...] = (
    "trg_embeddings_vector_corpus_insert",
    "trg_embeddings_vector_corpus_update",
    "trg_embeddings_vector_corpus_delete",
)
_PARTIAL_INDEX_WHERE_RE = re.compile(r"\bWHERE\b", re.IGNORECASE)
_MEANINGFUL_TEXT_FAST_RE = re.compile(
    r"[0-9A-Za-z\u3400-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]"
)
_SUMMARY_META_TEXT_KEYS: tuple[str, ...] = (
    "canonical_summary",
    "persona_summary",
    "title",
    "topic",
    "memory_reason",
)
_SAFE_BACKUP_FIELDS: tuple[str, ...] = (
    "id",
    "filename",
    "trigger",
    "created_at",
    "plugin_version",
    "schema_version",
    "size_bytes",
    "sha256",
    "integrity_status",
    "integrity_detail",
    "pinned",
    "note",
)


class HealthClinicError(RuntimeError):
    """Base error raised by Memory Health Clinic operations."""


class HealthClinicBackupError(HealthClinicError):
    """Raised when the mandatory pre-repair cold backup fails."""


def _chunked(items: Sequence[Any], size: int = IN_CLAUSE_CHUNK_SIZE) -> Iterable[Sequence[Any]]:
    step = max(1, min(int(size), IN_CLAUSE_CHUNK_SIZE))
    for start in range(0, len(items), step):
        yield items[start : start + step]


def _normalize_probe_id(probe_id: Any) -> str:
    cleaned = clean_text(probe_id, 80)
    if cleaned not in HEALTH_CLINIC_PROBE_SET:
        raise ValueError(
            f"未知的诊断项：{cleaned or '(空)'}。仅支持：{', '.join(HEALTH_CLINIC_PROBES)}"
        )
    return cleaned


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _is_onebot_platform_alias(value: Any) -> bool:
    low = clean_text(value, 80).casefold()
    if not low:
        return False
    return low in _ONEBOT_EXACT_ALIASES or low.startswith(_ONEBOT_PREFIX_ALIASES)


def _extract_umo_onebot_platform(session_id: str) -> str:
    raw = clean_text(session_id, 240)
    if ":" not in raw:
        return ""
    head = raw.split(":", 1)[0].strip()
    if _is_onebot_platform_alias(head):
        return head
    return ""


def _choose_canonical_onebot_platform(session_id: str, counts: Counter[str]) -> str:
    umo_platform = _extract_umo_onebot_platform(session_id)
    if umo_platform:
        return umo_platform
    if "aiocqhttp" in counts:
        return "aiocqhttp"
    if not counts:
        return "aiocqhttp"
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]


def _is_cron_transport_meta(meta: dict[str, Any]) -> bool:
    platform = clean_text(meta.get("platform"), 80).casefold()
    if platform != "cron":
        return False
    owners = {
        clean_text(meta.get(key), 120).casefold()
        for key in ("bot_id", "owner_bot_id")
        if clean_text(meta.get(key), 120)
    }
    return not owners or owners == {"astrbot"}


def _has_meaningful_text(value: Any) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    if _MEANINGFUL_TEXT_FAST_RE.search(text):
        return True
    for ch in text:
        cat = unicodedata.category(ch)
        if cat and cat[0] in ("L", "N"):
            return True
    return False


def _meta_has_meaningful_summary(raw_meta: Any) -> bool:
    meta = json_loads(raw_meta, {}) if isinstance(raw_meta, str) else raw_meta
    if not isinstance(meta, dict):
        return False
    for key in _SUMMARY_META_TEXT_KEYS:
        val = meta.get(key)
        if isinstance(val, dict):
            val = json_dumps(val)
        if _has_meaningful_text(val):
            return True
    key_facts = meta.get("key_facts")
    if isinstance(key_facts, list) and any(_has_meaningful_text(item) for item in key_facts):
        return True
    return False


def _safe_nonneg_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return max(0, parsed)


def _read_vector_corpus_revision(conn: sqlite3.Connection) -> int | None:
    if not _table_exists(conn, "vector_corpus_revision"):
        return None
    try:
        row = conn.execute(
            "SELECT revision FROM vector_corpus_revision WHERE singleton = 1"
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return int(row[0] or 0)


def _has_all_triggers(conn: sqlite3.Connection, trigger_names: Sequence[str]) -> bool:
    if not trigger_names:
        return False
    marks = ",".join("?" for _ in trigger_names)
    try:
        row = conn.execute(
            f"SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger' AND name IN ({marks})",
            tuple(trigger_names),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None and int(row[0] or 0) == len(trigger_names)


def _clear_store_clinic_caches(store: Any) -> None:
    if store is None:
        return
    for attr in (
        "_health_clinic_probe3_cache",
        "_health_clinic_probe4_cache",
        "_health_clinic_meta_evidence_cache",
    ):
        if hasattr(store, attr):
            try:
                setattr(store, attr, None)
            except Exception:
                pass


def _read_active_fingerprint(conn: sqlite3.Connection) -> EmbeddingFingerprint | None:
    if not _table_exists(conn, "schema_metadata"):
        return None
    try:
        row = conn.execute(
            "SELECT value FROM schema_metadata WHERE key = ?",
            (ACTIVE_FINGERPRINT_METADATA_KEY,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    raw = row["value"] if isinstance(row, sqlite3.Row) else row[0]
    return EmbeddingFingerprint.from_json(raw)


def _configured_embedding_provider(service: Any) -> str:
    cfg = getattr(service, "config", None)
    if cfg is None:
        return ""
    enabled_getter = getattr(cfg, "bool", None)
    if callable(enabled_getter):
        try:
            if not enabled_getter("retrieval.embedding_enabled", True):
                return ""
        except Exception:
            pass
    getter = getattr(cfg, "get", None)
    if callable(getter):
        try:
            return clean_text(getter("retrieval.embedding_provider_id", ""), 160)
        except Exception:
            return ""
    return ""


def _sanitize_backup_info(info: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(info, dict):
        return None
    sanitized = {key: info[key] for key in _SAFE_BACKUP_FIELDS if key in info}
    if not sanitized.get("id") and info.get("filename"):
        sanitized["id"] = str(info["filename"])
    return sanitized


def _display_session_label(session_id: str, scope: str) -> str:
    clean_sid = clean_text(session_id, 160)
    scope_zh = {"private": "私聊", "group": "群聊"}.get(clean_text(scope, 24).lower(), scope or "会话")
    return f"{scope_zh} · {clean_sid or '(未命名会话)'}"


def _build_probe_item(
    *,
    probe_id: str,
    title_zh: str,
    description_zh: str,
    action_hint_zh: str,
    healthy_summary_zh: str,
    issue_summary_zh: str,
    issue_severity: str,
    affected_count: int,
    sample_items: list[dict[str, Any]],
    fixable: bool = True,
) -> dict[str, Any]:
    count = max(0, int(affected_count))
    healthy = count == 0
    return {
        "probe_id": probe_id,
        "status": "healthy" if healthy else "issue",
        "healthy": healthy,
        "severity": "ok" if healthy else issue_severity,
        "title_zh": title_zh,
        "summary_zh": healthy_summary_zh if healthy else issue_summary_zh,
        "description_zh": description_zh,
        "action_hint_zh": action_hint_zh,
        "affected_count": count,
        "sample_items": sample_items[:MAX_SCAN_SAMPLES],
        "fixable": bool(not healthy and fixable),
    }


# ---------------------------------------------------------------------------
# Probe 1: OneBot platform alias conflicts
# ---------------------------------------------------------------------------

_BOT_CONFLICT_ERRORS: frozenset[str] = frozenset(
    {"bot_conflict", "event_bot_mismatch", "bot_unstable", "event_bot_unstable"}
)
_IDENTITY_CONFLICT_ERRORS: frozenset[str] = frozenset({"platform_conflict"}) | _BOT_CONFLICT_ERRORS


def _extract_real_and_synthetic_bots(
    row_bot: str, meta_bot: str, meta_owner_bot: str
) -> tuple[set[str], bool]:
    """Classify observed bot identifiers on a single row into real bot IDs vs synthetic/empty."""
    raw_vals = [clean_text(v, 160) for v in (row_bot, meta_bot, meta_owner_bot)]
    non_empty = [v for v in raw_vals if v]
    real_bots = {v for v in non_empty if not is_synthetic_bot_id(v)}
    has_synthetic = (not non_empty) or any(is_synthetic_bot_id(v) for v in non_empty)
    return real_bots, has_synthetic


def _inspect_onebot_platform_alias_conflict(
    conn: sqlite3.Connection,
    *,
    include_payload: bool = True,
    service: Any = None,
) -> dict[str, Any]:
    has_timeline = _table_exists(conn, "timeline")
    has_batches = _table_exists(conn, "summary_batches")
    has_batch_events = _table_exists(conn, "summary_batch_events")
    has_failures = _table_exists(conn, "summary_failures")

    if not has_timeline and not has_batches:
        return {
            "sessions": [],
            "timeline_row_updates": [],
            "timeline_bot_updates": [],
            "timeline_cron_discards": [],
            "multi_bot_splits": [],
            "batch_updates": [],
            "timeline_row_update_count": 0,
            "timeline_bot_update_count": 0,
            "timeline_cron_discard_count": 0,
            "multi_bot_split_count": 0,
            "batch_update_count": 0,
            "conflict_session_ids": [],
        }

    # Group observations by (session_id, scope).
    session_buckets: dict[tuple[str, str], dict[str, Any]] = {}

    def bucket_for(session_id: str, scope: str) -> dict[str, Any]:
        key = (clean_text(session_id, 240), clean_text(scope, 40).lower())
        bucket = session_buckets.get(key)
        if bucket is None:
            bucket = {
                "session_id": key[0],
                "scope": key[1],
                "platform_counts": Counter(),
                "timeline_platform_counts": Counter(),
                "timeline_rows": {},  # id -> (raw_platform, parsed_meta)
                "unassigned_real_bots": Counter(),
                "unassigned_synthetic_count": 0,
                "all_real_bots": Counter(),
                "all_synthetic_count": 0,
                "bot_rows": {},  # id -> (row_bot, content, assigned_batch_id, parsed_meta)
                "batches": {},  # batch_id -> (raw_platform, state, last_error, parsed_meta)
                "has_conflict_error": False,
                "has_bot_conflict_error": False,
            }
            session_buckets[key] = bucket
        return bucket

    qq_repairs = {}
    companion_alias_repairs = {}
    has_memories = _table_exists(conn, "memories")
    if has_memories:
        get_config = getattr(getattr(service, "config", None), "str", None)
        aliases = json_loads(get_config("identity.companion_bot_aliases", "{}"), {}) if get_config else {}
        aliases_dict = aliases if isinstance(aliases, dict) else {}
        qq_claimed_memory_ids: set[str] = set()
        if has_timeline and has_batches and has_batch_events:
            qq_repairs = plan_qq_companion_repairs(conn, aliases_dict)
            for sid, qq_plan in qq_repairs.items():
                bucket_for(sid, "private")
                qq_claimed_memory_ids.update(qq_plan.memory_ids)
        qq_reserved_dedupe = collect_qq_repair_reserved_dedupe_keys(conn, qq_repairs)
        companion_alias_repairs = plan_companion_alias_memory_repairs(
            conn,
            aliases_dict,
            exclude_memory_ids=qq_claimed_memory_ids,
            reserved_dedupe_keys=qq_reserved_dedupe,
        )
        for sid, scope in companion_alias_repairs:
            bucket_for(sid, scope)

    has_companion_timeline_repairs = any(
        bool(plan.timeline_ids) for plan in qq_repairs.values()
    ) or any(
        bool(plan.timeline_ids) for plan in companion_alias_repairs.values()
    )

    batch_rows: list[Any] = []
    if has_batches:
        placeholders = ",".join("?" for _ in _TERMINAL_BATCH_STATES)
        batch_rows = conn.execute(
            f"""
            SELECT id, session_id, scope, state, last_error, metadata
            FROM summary_batches
            WHERE LOWER(COALESCE(state, 'pending')) NOT IN ({placeholders})
            """,
            tuple(sorted(_TERMINAL_BATCH_STATES)),
        ).fetchall()

    failure_rows: list[Any] = []
    if has_failures:
        err_marks = ",".join("?" for _ in _IDENTITY_CONFLICT_ERRORS)
        try:
            failure_rows = conn.execute(
                f"""
                SELECT session_id, scope, last_error
                FROM summary_failures
                WHERE last_error IN ({err_marks})
                """,
                tuple(sorted(_IDENTITY_CONFLICT_ERRORS)),
            ).fetchall()
        except sqlite3.Error:
            failure_rows = []
    for frow in failure_rows:
        sid = clean_text(frow["session_id"], 240)
        if not sid:
            continue
        scope = clean_text(frow["scope"], 40).lower()
        err = clean_text(frow["last_error"], 120)
        b = bucket_for(sid, scope)
        if err == "platform_conflict":
            b["has_conflict_error"] = True
        elif err in _BOT_CONFLICT_ERRORS:
            b["has_bot_conflict_error"] = True

    used_fast_sql = False
    if has_timeline and not include_payload and not batch_rows and not has_companion_timeline_repairs:
        try:
            assigned_expr = (
                "CASE WHEN EXISTS (SELECT 1 FROM summary_batch_events sbe WHERE sbe.event_id = timeline.id) "
                "THEN 1 ELSE 0 END"
                if has_batch_events
                else "0"
            )
            agg_rows = conn.execute(
                f"""
                SELECT
                    session_id,
                    LOWER(COALESCE(scope, '')) AS norm_scope,
                    CASE WHEN json_valid(metadata) THEN COALESCE(json_extract(metadata, '$.platform'), '') ELSE '' END AS plat,
                    COALESCE(TRIM(bot_id), '') AS row_bot,
                    CASE WHEN json_valid(metadata) THEN COALESCE(TRIM(json_extract(metadata, '$.bot_id')), '') ELSE '' END AS meta_bot,
                    CASE WHEN json_valid(metadata) THEN COALESCE(TRIM(json_extract(metadata, '$.owner_bot_id')), '') ELSE '' END AS meta_owner_bot,
                    {assigned_expr} AS is_assigned,
                    COUNT(*) AS cnt
                FROM timeline
                WHERE summarized_at = ''
                  AND COALESCE(checkpoint_discarded_at, '') = ''
                GROUP BY session_id, norm_scope, plat, row_bot, meta_bot, meta_owner_bot, is_assigned
                """
            ).fetchall()
            for row in agg_rows:
                sid = clean_text(row[0], 240)
                if not sid:
                    continue
                scope = str(row[1] or "")
                platform = clean_text(row[2], 80)
                row_bot = clean_text(row[3], 160)
                meta_bot = clean_text(row[4], 160)
                meta_owner_bot = clean_text(row[5], 160)
                is_assigned = bool(row[6])
                cnt = int(row[7] or 0)
                if cnt <= 0:
                    continue
                b = bucket_for(sid, scope)
                is_legacy_cron = (
                    platform.casefold() == "cron"
                    and row_bot.casefold() in {"", "astrbot"}
                    and meta_bot.casefold() in {"", "astrbot"}
                    and meta_owner_bot.casefold() in {"", "astrbot"}
                )
                if platform and not is_legacy_cron:
                    b["platform_counts"][platform] += cnt
                    b["timeline_platform_counts"][platform] += cnt
                real_bots, has_synth = _extract_real_and_synthetic_bots(row_bot, meta_bot, meta_owner_bot)
                for rb in real_bots:
                    b["all_real_bots"][rb] += cnt
                    if not is_assigned:
                        b["unassigned_real_bots"][rb] += cnt
                if has_synth:
                    b["all_synthetic_count"] += cnt
                    if not is_assigned:
                        b["unassigned_synthetic_count"] += cnt
            used_fast_sql = True
        except sqlite3.OperationalError:
            used_fast_sql = False

    assigned_event_batch: dict[str, str] = {}
    if has_timeline and not used_fast_sql:
        if has_batch_events:
            for link in conn.execute("SELECT event_id, batch_id FROM summary_batch_events").fetchall():
                assigned_event_batch[str(link[0])] = str(link[1])
        rows = conn.execute(
            """
            SELECT id, session_id, scope, bot_id, content, metadata
            FROM timeline
            WHERE summarized_at = '' AND COALESCE(checkpoint_discarded_at, '') = ''
            ORDER BY occurred_at ASC, created_at ASC, id ASC
            """
        ).fetchall()
        for row in rows:
            sid = clean_text(row["session_id"], 240)
            if not sid:
                continue
            scope = clean_text(row["scope"], 40).lower()
            tid = str(row["id"])
            row_bot = clean_text(row["bot_id"], 160)
            content = str(row["content"] or "")
            meta = json_loads(row["metadata"], {})
            if not isinstance(meta, dict):
                meta = {}
            b = bucket_for(sid, scope)
            if not _is_cron_transport_meta(meta):
                platform = clean_text(meta.get("platform"), 80)
                if platform:
                    b["platform_counts"][platform] += 1
                    b["timeline_platform_counts"][platform] += 1
                    b["timeline_rows"][tid] = (platform, meta)
            assigned_bid = assigned_event_batch.get(tid, "")
            real_bots, has_synth = _extract_real_and_synthetic_bots(
                row_bot,
                clean_text(meta.get("bot_id"), 160),
                clean_text(meta.get("owner_bot_id"), 160),
            )
            for rb in real_bots:
                b["all_real_bots"][rb] += 1
                if not assigned_bid:
                    b["unassigned_real_bots"][rb] += 1
            if has_synth:
                b["all_synthetic_count"] += 1
                if not assigned_bid:
                    b["unassigned_synthetic_count"] += 1
            b["bot_rows"][tid] = (row_bot, content, assigned_bid, meta)

    if has_batches and batch_rows:
        placeholders = ",".join("?" for _ in _TERMINAL_BATCH_STATES)
        for row in batch_rows:
            sid = clean_text(row["session_id"], 240)
            if not sid:
                continue
            scope = clean_text(row["scope"], 40).lower()
            state = clean_text(row["state"], 40).lower()
            last_error = clean_text(row["last_error"], 120)
            meta = json_loads(row["metadata"], {})
            if not isinstance(meta, dict):
                meta = {}
            b = bucket_for(sid, scope)
            platform = "" if _is_cron_transport_meta(meta) else clean_text(meta.get("platform"), 80)
            if platform:
                b["platform_counts"][platform] += 1
            if last_error == "platform_conflict":
                b["has_conflict_error"] = True
            if last_error in _BOT_CONFLICT_ERRORS:
                b["has_bot_conflict_error"] = True
            b_real, b_synth = _extract_real_and_synthetic_bots(
                "",
                clean_text(meta.get("bot_id"), 160),
                clean_text(meta.get("owner_bot_id"), 160),
            )
            for rb in b_real:
                b["all_real_bots"][rb] += 1
            if b_synth and (meta.get("bot_id") or meta.get("owner_bot_id")):
                b["all_synthetic_count"] += 1
            b["batches"][str(row["id"])] = (platform, state, last_error, meta)

        if has_timeline and has_batch_events:
            linked_rows = conn.execute(
                f"""
                SELECT t.id, t.session_id, t.scope, t.bot_id, t.content, t.metadata, sbe.batch_id
                FROM summary_batch_events sbe
                JOIN summary_batches b ON b.id = sbe.batch_id
                JOIN timeline t ON t.id = sbe.event_id
                WHERE LOWER(COALESCE(b.state, 'pending')) NOT IN ({placeholders})
                  AND COALESCE(t.checkpoint_discarded_at, '') = ''
                """,
                tuple(sorted(_TERMINAL_BATCH_STATES)),
            ).fetchall()
            for row in linked_rows:
                sid = clean_text(row["session_id"], 240)
                if not sid:
                    continue
                scope = clean_text(row["scope"], 40).lower()
                tid = str(row["id"])
                b = bucket_for(sid, scope)
                meta = json_loads(row["metadata"], {})
                if not isinstance(meta, dict):
                    meta = {}
                if tid not in b["timeline_rows"] and not _is_cron_transport_meta(meta):
                    platform = clean_text(meta.get("platform"), 80)
                    if platform:
                        b["platform_counts"][platform] += 1
                        b["timeline_platform_counts"][platform] += 1
                        b["timeline_rows"][tid] = (platform, meta)
                if tid not in b["bot_rows"]:
                    row_bot = clean_text(row["bot_id"], 160)
                    real_bots, has_synth = _extract_real_and_synthetic_bots(
                        row_bot,
                        clean_text(meta.get("bot_id"), 160),
                        clean_text(meta.get("owner_bot_id"), 160),
                    )
                    for rb in real_bots:
                        b["all_real_bots"][rb] += 1
                    if has_synth:
                        b["all_synthetic_count"] += 1
                    b["bot_rows"][tid] = (row_bot, str(row["content"] or ""), str(row["batch_id"] or ""), meta)

    conflicted_sessions: list[dict[str, Any]] = []
    timeline_row_updates: list[tuple[str, str, dict[str, Any]]] = []
    timeline_bot_updates: list[tuple[str, str, dict[str, Any]]] = []
    timeline_cron_discards: list[str] = []
    multi_bot_splits: list[dict[str, Any]] = []
    batch_updates: list[tuple[str, str, str, str, str, dict[str, Any]]] = []
    timeline_row_update_count = 0
    timeline_bot_update_count = 0
    timeline_cron_discard_count = 0
    multi_bot_split_count = 0
    batch_update_count = 0
    conflict_session_ids: list[str] = []

    for (sid, scope), b in sorted(session_buckets.items()):
        # 1) Platform alias conflict detection (existing logic)
        counts: Counter[str] = b["platform_counts"]
        observed_platforms = sorted(counts.keys())
        canonical_platform = ""
        has_platform_alias_conflict = False
        if observed_platforms and all(_is_onebot_platform_alias(p) for p in observed_platforms):
            canonical_platform = _choose_canonical_onebot_platform(b["session_id"], counts)
            is_mixed = len(observed_platforms) >= 2
            has_conflict_err_mismatch = b["has_conflict_error"] and any(
                p != canonical_platform for p in observed_platforms
            )
            has_platform_alias_conflict = is_mixed or has_conflict_err_mismatch

        # 2) Bot conflict detection (4.30.3 synthetic astrbot pollution vs multi-real-bot split)
        all_real_bots = sorted(b["all_real_bots"].keys())
        unassigned_real_bots = sorted(b["unassigned_real_bots"].keys())
        synthetic_total = int(b["all_synthetic_count"] or 0)
        unassigned_synthetic = int(b["unassigned_synthetic_count"] or 0)

        bot_conflict_kind = ""
        canonical_bot = ""
        repair = qq_repairs.get(sid) if scope == "private" else None
        alias_repair = companion_alias_repairs.get((sid, scope))
        if repair and set(all_real_bots) - {repair.source, repair.target}:
            # Leave ambiguous windows to the existing multi-account isolation path.
            del qq_repairs[sid]
            repair = None

        repaired_tid_target: dict[str, tuple[str, str]] = {}
        repaired_tid_item: dict[str, Any] = {}
        if repair:
            for tid in repair.timeline_ids:
                repaired_tid_target[tid] = (repair.target, repair.platform)
        if alias_repair:
            for item in alias_repair.items:
                for tid in item.timeline_ids:
                    repaired_tid_target[tid] = (item.target, item.platform)
                    repaired_tid_item[tid] = item
        repaired_tids = set(repaired_tid_target.keys())

        effective_unassigned_real_bots: set[str] = set()
        if not used_fast_sql and repaired_tids:
            for tid, (row_bot, content, assigned_bid, meta) in b["bot_rows"].items():
                if assigned_bid:
                    continue
                if tid in repaired_tid_target:
                    t_bot, _t_plat = repaired_tid_target[tid]
                    if t_bot and not is_synthetic_bot_id(t_bot):
                        effective_unassigned_real_bots.add(t_bot)
                    continue
                real_set, has_synth = _extract_real_and_synthetic_bots(
                    row_bot,
                    clean_text(meta.get("bot_id"), 160),
                    clean_text(meta.get("owner_bot_id"), 160),
                )
                if not real_set and has_synth and is_cron_system_prompt_text(content):
                    continue
                effective_unassigned_real_bots.update(real_set)
        else:
            effective_unassigned_real_bots = set(unassigned_real_bots)

        if repair:
            bot_conflict_kind = "qq_companion_alias"
            canonical_bot = repair.target
            canonical_platform = repair.platform
        elif len(all_real_bots) == 1 and (synthetic_total > 0 or b["has_bot_conflict_error"]):
            bot_conflict_kind = "synthetic_bot_pollution"
            canonical_bot = all_real_bots[0]
        elif len(effective_unassigned_real_bots) >= 2:
            bot_conflict_kind = "multi_real_bot_split"

        if alias_repair and not bot_conflict_kind:
            bot_conflict_kind = "companion_alias_memory"
            if not canonical_bot and len(alias_repair.target_bots) == 1:
                canonical_bot = alias_repair.target_bots[0]
            if not canonical_platform and len(alias_repair.target_platforms) == 1:
                canonical_platform = alias_repair.target_platforms[0]

        if not has_platform_alias_conflict and not bot_conflict_kind and not alias_repair:
            continue

        # Collect per-session repair payloads.
        # Timeline rows owned by ``repaired_tids`` are updated directly by
        # ``apply_qq_companion_repair`` / ``apply_companion_alias_memory_repair``;
        # exclude them here so they are never double-counted or rewritten twice.
        if has_platform_alias_conflict:
            if used_fast_sql:
                n_plat_rows = sum(
                    cnt for plat, cnt in b["timeline_platform_counts"].items() if plat != canonical_platform
                )
                plat_rows_to_fix: list[tuple[str, str, dict[str, Any]]] = []
            else:
                plat_rows_to_fix = []
                for tid, (plat, meta) in b["timeline_rows"].items():
                    if plat == canonical_platform:
                        continue
                    if tid in repaired_tids:
                        t_bot, t_plat = repaired_tid_target[tid]
                        if not t_plat and tid in repaired_tid_item and canonical_platform:
                            repaired_tid_item[tid].timeline_platform_overrides[tid] = canonical_platform
                            repaired_tid_target[tid] = (t_bot, canonical_platform)
                        continue
                    plat_rows_to_fix.append((tid, canonical_platform, meta))
                n_plat_rows = len(plat_rows_to_fix)
        else:
            plat_rows_to_fix = []
            n_plat_rows = 0

        bot_rows_to_fix: list[tuple[str, str, dict[str, Any]]] = []
        cron_discards_here: list[str] = []
        split_groups_here: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        n_bot_rows = 0
        n_cron_discards = 0
        n_split_batches = 0

        if bot_conflict_kind == "synthetic_bot_pollution":
            if used_fast_sql:
                n_bot_rows = synthetic_total
            else:
                for tid, (row_bot, content, _assigned_bid, meta) in b["bot_rows"].items():
                    if tid in repaired_tids:
                        continue
                    real_set, has_synth = _extract_real_and_synthetic_bots(
                        row_bot,
                        clean_text(meta.get("bot_id"), 160),
                        clean_text(meta.get("owner_bot_id"), 160),
                    )
                    if not has_synth:
                        continue
                    is_astrbot_cron = (
                        not real_set
                        and (
                            row_bot.casefold() == "astrbot"
                            or clean_text(meta.get("bot_id"), 160).casefold() == "astrbot"
                            or clean_text(meta.get("owner_bot_id"), 160).casefold() == "astrbot"
                        )
                        and is_cron_system_prompt_text(content)
                    )
                    if is_astrbot_cron:
                        cron_discards_here.append(tid)
                    else:
                        bot_rows_to_fix.append((tid, canonical_bot, meta))
                n_bot_rows = len(bot_rows_to_fix)
                n_cron_discards = len(cron_discards_here)
        elif bot_conflict_kind == "multi_real_bot_split":
            if used_fast_sql:
                n_split_batches = len(effective_unassigned_real_bots)
            else:
                for tid, (row_bot, content, assigned_bid, meta) in b["bot_rows"].items():
                    if assigned_bid:
                        continue
                    if tid in repaired_tid_target:
                        t_bot, t_plat = repaired_tid_target[tid]
                        if t_bot and not is_synthetic_bot_id(t_bot):
                            remapped_meta = dict(meta)
                            remapped_meta["bot_id"] = t_bot
                            remapped_meta["owner_bot_id"] = t_bot
                            if t_plat:
                                remapped_meta["platform"] = t_plat
                            elif has_platform_alias_conflict and canonical_platform:
                                remapped_meta["platform"] = canonical_platform
                            split_groups_here.setdefault(t_bot, []).append((tid, remapped_meta))
                        continue
                    real_set, has_synth = _extract_real_and_synthetic_bots(
                        row_bot,
                        clean_text(meta.get("bot_id"), 160),
                        clean_text(meta.get("owner_bot_id"), 160),
                    )
                    if not real_set and has_synth and is_cron_system_prompt_text(content):
                        cron_discards_here.append(tid)
                        continue
                    if len(real_set) == 1:
                        owner = next(iter(real_set))
                        eff_meta = dict(meta)
                        if has_platform_alias_conflict and canonical_platform:
                            eff_meta["platform"] = canonical_platform
                        split_groups_here.setdefault(owner, []).append((tid, eff_meta))
                n_cron_discards = len(cron_discards_here)
                n_split_batches = len(split_groups_here)

        batches_to_fix: list[tuple[str, str, str, str, str, dict[str, Any]]] = []
        alias_batch_targets: dict[str, tuple[str, str]] = {}
        mixed_multi_bot_batch_ids: set[str] = set()
        if alias_repair:
            batch_repaired_sources: dict[str, set[str]] = {}
            batch_repaired_bots: dict[str, set[str]] = {}
            batch_repaired_plats: dict[str, set[str]] = {}
            for item in alias_repair.items:
                for linked_bid in item.batch_ids:
                    if item.source:
                        batch_repaired_sources.setdefault(linked_bid, set()).add(item.source)
                    batch_repaired_bots.setdefault(linked_bid, set()).add(item.target)
                    if item.platform:
                        batch_repaired_plats.setdefault(linked_bid, set()).add(item.platform)
            for linked_bid, rep_bots in batch_repaired_bots.items():
                post_bots = set(rep_bots)
                post_plats = set(batch_repaired_plats.get(linked_bid, set()))
                for tid, (row_bot, _content, assigned_bid, ev_meta) in b["bot_rows"].items():
                    if assigned_bid != linked_bid:
                        continue
                    if tid in repaired_tid_target:
                        t_bot, t_plat = repaired_tid_target[tid]
                        if t_bot and not is_synthetic_bot_id(t_bot):
                            post_bots.add(t_bot)
                        if t_plat:
                            post_plats.add(t_plat)
                        continue
                    ev_real, _ev_synth = _extract_real_and_synthetic_bots(
                        row_bot,
                        clean_text(ev_meta.get("bot_id"), 160),
                        clean_text(ev_meta.get("owner_bot_id"), 160),
                    )
                    post_bots.update(ev_real)
                    if not _is_cron_transport_meta(ev_meta):
                        ev_plat = clean_text(ev_meta.get("platform"), 80)
                        if ev_plat:
                            post_plats.add(
                                canonical_platform if has_platform_alias_conflict else ev_plat
                            )
                if linked_bid in b["batches"]:
                    _b_plat, _b_state, _b_err, b_meta = b["batches"][linked_bid]
                    b_real, _b_synth = _extract_real_and_synthetic_bots(
                        "",
                        clean_text(b_meta.get("bot_id"), 160),
                        clean_text(b_meta.get("owner_bot_id"), 160),
                    )
                    post_bots.update(b_real - batch_repaired_sources.get(linked_bid, set()))
                if len(post_bots) == 1:
                    alias_batch_targets[linked_bid] = (
                        next(iter(post_plats)) if len(post_plats) == 1 else "",
                        next(iter(post_bots)),
                    )
                elif len(post_bots) > 1:
                    mixed_multi_bot_batch_ids.add(linked_bid)
        for bid, (plat, state, last_error, meta) in b["batches"].items():
            if repair and bid in repair.batch_ids:
                batches_to_fix.append((bid, repair.platform, canonical_bot, state, last_error, meta))
                continue
            need_plat = has_platform_alias_conflict and (
                (plat and plat != canonical_platform) or last_error == "platform_conflict"
            )
            need_bot = bot_conflict_kind == "synthetic_bot_pollution" and (
                last_error in _BOT_CONFLICT_ERRORS
                or is_synthetic_bot_id(meta.get("bot_id"))
                or is_synthetic_bot_id(meta.get("owner_bot_id"))
            )
            if bid in alias_batch_targets:
                a_plat, a_bot = alias_batch_targets[bid]
                eff_plat = a_plat or (canonical_platform if need_plat else "")
                eff_bot = a_bot or (canonical_bot if need_bot else "")
                batches_to_fix.append((bid, eff_plat, eff_bot, state, last_error, meta))
                continue
            if bid in mixed_multi_bot_batch_ids and last_error in _BOT_CONFLICT_ERRORS:
                continue
            if need_plat or need_bot:
                batches_to_fix.append(
                    (
                        bid,
                        canonical_platform if need_plat else "",
                        canonical_bot if need_bot else "",
                        state,
                        last_error,
                        meta,
                    )
                )
        n_batches_to_fix = len(batches_to_fix)

        repaired_bids = (repair.batch_ids if repair else set()) | (
            alias_repair.batch_ids if alias_repair else set()
        )
        if (
            (repair or alias_repair)
            and has_platform_alias_conflict
            and n_plat_rows == 0
            and not b["has_conflict_error"]
            and not any(bid not in repaired_bids for bid, *_ in batches_to_fix)
        ):
            has_platform_alias_conflict = False

        if (
            not repair
            and not alias_repair
            and n_plat_rows == 0
            and n_bot_rows == 0
            and n_cron_discards == 0
            and n_split_batches == 0
            and n_batches_to_fix == 0
            and not b["has_bot_conflict_error"]
        ):
            continue

        conflict_kinds: list[str] = []
        if has_platform_alias_conflict:
            conflict_kinds.append("platform_alias")
        if bot_conflict_kind:
            conflict_kinds.append(bot_conflict_kind)
        if alias_repair and "companion_alias_memory" not in conflict_kinds:
            conflict_kinds.append("companion_alias_memory")

        timeline_row_updates.extend(plat_rows_to_fix)
        timeline_bot_updates.extend(bot_rows_to_fix)
        timeline_cron_discards.extend(cron_discards_here)
        if split_groups_here:
            multi_bot_splits.append(
                {
                    "session_id": b["session_id"],
                    "scope": b["scope"] or "private",
                    "groups": split_groups_here,
                }
            )
        batch_updates.extend(batches_to_fix)
        timeline_row_update_count += n_plat_rows
        timeline_bot_update_count += n_bot_rows
        timeline_cron_discard_count += n_cron_discards
        multi_bot_split_count += n_split_batches
        batch_update_count += n_batches_to_fix
        if b["session_id"]:
            conflict_session_ids.append(b["session_id"])
        conflicted_sessions.append(
            {
                "session_id": b["session_id"],
                "scope": b["scope"] or "unknown",
                "label": _display_session_label(b["session_id"], b["scope"]) if b["session_id"] else "陪伴独立记忆（无聊天会话）",
                "conflict_kinds": conflict_kinds,
                "conflict_kind": conflict_kinds[0],
                "observed_platforms": observed_platforms,
                "canonical_platform": canonical_platform,
                "observed_bots": all_real_bots,
                "canonical_bot": canonical_bot,
                "qq_proactive_memories": len(repair.proactive_ids) if repair else 0,
                "qq_shared_experiences": len(repair.memory_ids - repair.proactive_ids) if repair else 0,
                "qq_companion_events": len(repair.timeline_ids) if repair else 0,
                "companion_alias_memories": len(alias_repair.memory_ids) if alias_repair else 0,
                "companion_alias_events": len(alias_repair.timeline_ids) if alias_repair else 0,
                "timeline_rows_to_update": n_plat_rows,
                "bot_rows_to_update": n_bot_rows,
                "cron_rows_to_discard": n_cron_discards,
                "multi_bot_split_batches": n_split_batches,
                "batches_to_update": n_batches_to_fix,
                "has_conflict_error": bool(b["has_conflict_error"] or b["has_bot_conflict_error"]),
            }
        )

    return {
        "sessions": conflicted_sessions,
        "qq_repairs": qq_repairs,
        "companion_alias_repairs": companion_alias_repairs,
        "timeline_row_updates": timeline_row_updates,
        "timeline_bot_updates": timeline_bot_updates,
        "timeline_cron_discards": timeline_cron_discards,
        "multi_bot_splits": multi_bot_splits,
        "batch_updates": batch_updates,
        "timeline_row_update_count": timeline_row_update_count,
        "timeline_bot_update_count": timeline_bot_update_count,
        "timeline_cron_discard_count": timeline_cron_discard_count,
        "multi_bot_split_count": multi_bot_split_count,
        "batch_update_count": batch_update_count,
        "conflict_session_ids": sorted(set(conflict_session_ids)),
    }


def _describe_probe1_session_detail(item: dict[str, Any]) -> str:
    parts: list[str] = []
    kinds = item.get("conflict_kinds") or []
    if "qq_companion_alias" in kinds:
        parts.append(
            f"将陪伴小屋的 {item['qq_proactive_memories']} 条主动消息、"
            f"{item['qq_shared_experiences']} 条共同经历和 {item['qq_companion_events']} 条时间线"
            f"归回该 QQ 私聊的 {item['canonical_bot']}"
        )
    if "companion_alias_memory" in kinds and item.get("companion_alias_memories"):
        target_label = item.get("canonical_bot") or "对应真实 Bot"
        evt_note = (
            f"及 {item['companion_alias_events']} 条关联时间线"
            if item.get("companion_alias_events")
            else ""
        )
        plat_note = (
            f"（平台统一为 {item['canonical_platform']}）"
            if item.get("canonical_platform")
            else ""
        )
        parts.append(
            f"将陪伴记忆中的 {item['companion_alias_memories']} 条分裂记录{evt_note}归回 {target_label}{plat_note}"
        )
    if "platform_alias" in kinds:
        parts.append(
            f"平台混用 {', '.join(item['observed_platforms'])} → 统一为 {item['canonical_platform']}"
            f"（{item['timeline_rows_to_update']} 条时间线"
            + (f"、{item['batches_to_update']} 个批次" if item["batches_to_update"] else "")
            + "）"
        )
    if "synthetic_bot_pollution" in kinds:
        sub = []
        if item.get("cron_rows_to_discard"):
            sub.append(f"逻辑排除 {item['cron_rows_to_discard']} 条定时任务系统行")
        if item.get("bot_rows_to_update"):
            sub.append(f"归正 {item['bot_rows_to_update']} 条合成/空 bot_id 行为 {item['canonical_bot']}")
        if not sub:
            sub.append(f"解除 bot_conflict 阻滞并统一归属 {item['canonical_bot']}")
        parts.append("；".join(sub))
    if "multi_real_bot_split" in kinds:
        parts.append(
            f"检测到多个真实 Bot（{', '.join(item['observed_bots'])}），"
            f"将按 bot_id 无损拆分为 {item['multi_bot_split_batches']} 个独立摘要批次（绝不跨号合并）"
        )
    return "；".join(parts) or "检测到会话身份一致性冲突"


def _scan_onebot_platform_alias_conflict(
    conn: sqlite3.Connection, *, service: Any = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = _inspect_onebot_platform_alias_conflict(conn, include_payload=False, service=service)
    sessions = raw["sessions"]
    n_sessions = len(sessions)
    n_rows = int(raw.get("timeline_row_update_count", 0))
    n_bot_rows = int(raw.get("timeline_bot_update_count", 0))
    n_cron_discards = int(raw.get("timeline_cron_discard_count", 0))
    n_splits = int(raw.get("multi_bot_split_count", 0))
    n_batches = int(raw.get("batch_update_count", 0))
    samples = [
        {
            "label": item["label"],
            "session_id": item["session_id"],
            "conflict_kinds": item["conflict_kinds"],
            "observed_platforms": item["observed_platforms"],
            "canonical_platform": item["canonical_platform"],
            "observed_bots": item["observed_bots"],
            "canonical_bot": item["canonical_bot"],
            "timeline_rows": item["timeline_rows_to_update"],
            "bot_rows": item["bot_rows_to_update"],
            "cron_discards": item["cron_rows_to_discard"],
            "multi_bot_split_batches": item["multi_bot_split_batches"],
            "batches": item["batches_to_update"],
            "detail_zh": _describe_probe1_session_detail(item),
        }
        for item in sessions[:MAX_SCAN_SAMPLES]
    ]
    detail_bits: list[str] = []
    n_proactive = sum(item["qq_proactive_memories"] for item in sessions)
    n_shared = sum(item["qq_shared_experiences"] for item in sessions)
    n_alias_memories = sum(item.get("companion_alias_memories", 0) for item in sessions)
    if n_proactive:
        detail_bits.append(f"{n_proactive} 条 QQ 私聊主动消息待统一归属")
    if n_shared:
        detail_bits.append(f"{n_shared} 条 QQ 私聊共同经历待统一归属")
    if n_alias_memories:
        detail_bits.append(f"{n_alias_memories} 条陪伴记忆待统一 Bot 归属与平台")
    if n_rows:
        detail_bits.append(f"{n_rows} 条平台别名待统一")
    if n_bot_rows or n_cron_discards:
        detail_bits.append(f"{n_bot_rows + n_cron_discards} 条合成/空 bot_id 污染行")
    if n_splits:
        detail_bits.append(f"{n_splits} 路多真实 Bot 待按号隔离分批")
    if n_batches:
        detail_bits.append(f"{n_batches} 个活跃摘要批次")
    issue_summary = (
        f"发现 {n_sessions} 个会话存在身份一致性冲突"
        + (f"（{'、'.join(detail_bits)}）" if detail_bits else "")
        + "，会触发 platform_conflict / bot_conflict 卡住记忆整理。"
    )
    probe = _build_probe_item(
        probe_id=PROBE_ONEBOT_ALIAS_CONFLICT,
        title_zh="会话身份一致性冲突（平台别名 / 机器人标识 bot_conflict）",
        description_zh="检查 QQ 私聊主动消息和共同经历的归属、OneBot 历史平台别名、定时唤醒合成标识和多机器人混窗。",
        action_hint_zh="根据同一窗口的原生聊天核对陪伴事件，统一平台与 Bot 标识。多个真实 Bot 按账号独立分批。",
        healthy_summary_zh="未发现平台别名或机器人标识（bot_conflict）冲突，摘要恢复窗口身份一致。",
        issue_summary_zh=issue_summary,
        issue_severity="high",
        affected_count=n_sessions,
        sample_items=samples,
    )
    return probe, raw


def _apply_onebot_platform_alias_conflict_sync(store: Any, *, service: Any = None) -> dict[str, Any]:
    with store._lock:
        with store._transaction_sync():
            conn = store._conn
            raw = _inspect_onebot_platform_alias_conflict(conn, include_payload=True, service=service)
            sessions = raw["sessions"]
            if not sessions:
                return {
                    "affected": 0,
                    "already_healthy": True,
                    "details": {
                        "sessions_fixed": 0,
                        "timeline_rows_updated": 0,
                        "bot_rows_updated": 0,
                        "cron_rows_discarded": 0,
                        "multi_bot_batches_created": 0,
                        "batches_updated": 0,
                        "failures_cleared": 0,
                    },
                }
            now = utc_now()

            # Track per-row merged updates so platform + bot fixes on the same row never overwrite each other
            merged_row_updates: dict[str, tuple[str | None, dict[str, Any]]] = {}
            for tid, canonical, meta in raw["timeline_row_updates"]:
                cur_bot, cur_meta = merged_row_updates.get(tid, (None, dict(meta)))
                cur_meta["platform"] = canonical
                merged_row_updates[tid] = (cur_bot, cur_meta)

            for tid, canonical_bot, meta in raw["timeline_bot_updates"]:
                _cur_bot, cur_meta = merged_row_updates.get(tid, (None, dict(meta)))
                cur_meta["bot_id"] = canonical_bot
                cur_meta["owner_bot_id"] = canonical_bot
                merged_row_updates[tid] = (canonical_bot, cur_meta)

            platform_only_params: list[tuple[str, str]] = []
            bot_and_meta_params: list[tuple[str, str, str]] = []
            for tid, (new_bot, updated_meta) in merged_row_updates.items():
                if new_bot is not None:
                    bot_and_meta_params.append((new_bot, json_dumps(updated_meta), tid))
                else:
                    platform_only_params.append((json_dumps(updated_meta), tid))

            if platform_only_params:
                conn.executemany(
                    "UPDATE timeline SET metadata = ? WHERE id = ?",
                    platform_only_params,
                )
            if bot_and_meta_params:
                conn.executemany(
                    "UPDATE timeline SET bot_id = ?, metadata = ? WHERE id = ?",
                    bot_and_meta_params,
                )

            for repair in raw["qq_repairs"].values():
                apply_qq_companion_repair(store, repair, now)
            for alias_repair in raw.get("companion_alias_repairs", {}).values():
                apply_companion_alias_memory_repair(store, alias_repair, now)

            cron_discarded = 0
            if raw["timeline_cron_discards"]:
                for chunk in _chunked(raw["timeline_cron_discards"]):
                    marks = ",".join("?" for _ in chunk)
                    cur = conn.execute(
                        f"UPDATE timeline SET checkpoint_discarded_at = ? WHERE id IN ({marks}) AND COALESCE(checkpoint_discarded_at, '') = ''",
                        (now, *chunk),
                    )
                    cron_discarded += max(0, int(cur.rowcount or 0))

            multi_bot_batches_created = 0
            if raw["multi_bot_splits"] and _table_exists(conn, "summary_batches") and _table_exists(conn, "summary_batch_events"):
                for split_spec in raw["multi_bot_splits"]:
                    sid = split_spec["session_id"]
                    scope = split_spec["scope"]
                    for owner_bot, group_items in sorted(split_spec["groups"].items()):
                        if not group_items:
                            continue
                        batch_id = f"sb_clinic_{secrets.token_hex(10)}"
                        first_meta = dict(group_items[0][1] or {})
                        batch_meta = {
                            "platform": clean_text(first_meta.get("platform"), 80),
                            "bot_id": owner_bot,
                            "owner_bot_id": owner_bot,
                            "persona_id": clean_text(first_meta.get("persona_id"), 96),
                        }
                        if scope == "private":
                            uid = clean_text(first_meta.get("user_id") or first_meta.get("participant_user_id"), 120)
                            if uid:
                                batch_meta["user_id"] = uid
                        else:
                            gid = clean_text(first_meta.get("group_id") or first_meta.get("source_group_id"), 120)
                            if gid:
                                batch_meta["group_id"] = gid
                        conn.execute(
                            """
                            INSERT INTO summary_batches(
                                id, session_id, scope, state, automatic_calls, repair_used,
                                next_retry_at, retry_reason, lease_token, lease_expires_at,
                                leased_session_revision, last_error, metadata, memory_id,
                                created_at, updated_at
                            ) VALUES(?, ?, ?, 'pending', 0, 0, NULL, '', '', NULL, 0, '', ?, '', ?, ?)
                            """,
                            (batch_id, sid, scope, json_dumps(batch_meta), now, now),
                        )
                        conn.executemany(
                            "INSERT OR IGNORE INTO summary_batch_events(event_id, batch_id) VALUES(?, ?)",
                            [(tid, batch_id) for tid, _m in group_items],
                        )
                        multi_bot_batches_created += 1

            batches_updated = 0
            for bid, canonical_plat, canonical_bot, state, last_error, meta in raw["batch_updates"]:
                updated_meta = dict(meta)
                if canonical_plat and (updated_meta.get("platform") or not _is_cron_transport_meta(updated_meta)):
                    updated_meta["platform"] = canonical_plat
                if canonical_bot:
                    updated_meta["bot_id"] = canonical_bot
                    updated_meta["owner_bot_id"] = canonical_bot
                if last_error in _IDENTITY_CONFLICT_ERRORS:
                    if state == "quarantined":
                        conn.execute(
                            """
                            UPDATE summary_batches
                            SET metadata = ?,
                                state = 'pending',
                                automatic_calls = 0,
                                repair_used = 0,
                                last_error = '',
                                next_retry_at = NULL,
                                retry_reason = '',
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (json_dumps(updated_meta), now, bid),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE summary_batches
                            SET metadata = ?,
                                last_error = '',
                                next_retry_at = NULL,
                                retry_reason = '',
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (json_dumps(updated_meta), now, bid),
                        )
                else:
                    conn.execute(
                        "UPDATE summary_batches SET metadata = ?, updated_at = ? WHERE id = ?",
                        (json_dumps(updated_meta), now, bid),
                    )
                batches_updated += 1

            failures_cleared = 0
            if raw["conflict_session_ids"] and _table_exists(conn, "summary_failures"):
                err_marks = ",".join("?" for _ in _IDENTITY_CONFLICT_ERRORS)
                err_vals = tuple(sorted(_IDENTITY_CONFLICT_ERRORS))
                for chunk in _chunked(raw["conflict_session_ids"]):
                    marks = ",".join("?" for _ in chunk)
                    cur = conn.execute(
                        f"DELETE FROM summary_failures WHERE session_id IN ({marks}) AND last_error IN ({err_marks})",
                        (*chunk, *err_vals),
                    )
                    failures_cleared += max(0, int(cur.rowcount or 0))

            return {
                "affected": len(sessions),
                "already_healthy": False,
                "details": {
                    "sessions_fixed": len(sessions),
                    "qq_proactive_memories": sum(item["qq_proactive_memories"] for item in sessions),
                    "qq_shared_experiences": sum(item["qq_shared_experiences"] for item in sessions),
                    "qq_companion_events": sum(item["qq_companion_events"] for item in sessions),
                    "companion_alias_memories": sum(item.get("companion_alias_memories", 0) for item in sessions),
                    "companion_alias_events": sum(item.get("companion_alias_events", 0) for item in sessions),
                    "timeline_rows_updated": len(raw["timeline_row_updates"]),
                    "bot_rows_updated": len(raw["timeline_bot_updates"]),
                    "cron_rows_discarded": cron_discarded,
                    "multi_bot_batches_created": multi_bot_batches_created,
                    "batches_updated": batches_updated,
                    "failures_cleared": failures_cleared,
                    "sessions": [
                        {
                            "session_id": item["session_id"],
                            "conflict_kinds": item["conflict_kinds"],
                            "canonical_platform": item["canonical_platform"],
                            "canonical_bot": item["canonical_bot"],
                            "timeline_rows_updated": item["timeline_rows_to_update"],
                            "bot_rows_updated": item["bot_rows_to_update"],
                            "cron_rows_discarded": item["cron_rows_to_discard"],
                            "multi_bot_split_batches": item["multi_bot_split_batches"],
                            "batches_updated": item["batches_to_update"],
                        }
                        for item in sessions[:MAX_PREVIEW_ITEMS]
                    ],
                },
            }


# ---------------------------------------------------------------------------
# Probe 2: Legacy partial edge index on knowledge_edges(source_memory_id)
# ---------------------------------------------------------------------------

def _inspect_legacy_partial_edge_index(
    conn: sqlite3.Connection,
    *,
    include_edge_count: bool = False,
) -> dict[str, Any]:
    if not _table_exists(conn, "knowledge_edges"):
        return {"table_exists": False, "issue": "", "index_sql": "", "edge_count": 0}
    row = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_knowledge_edges_source_memory'"
    ).fetchone()
    if row is None:
        edge_count = int(conn.execute("SELECT COUNT(*) FROM knowledge_edges").fetchone()[0] or 0)
        return {
            "table_exists": True,
            "issue": "missing_index",
            "index_sql": "",
            "edge_count": edge_count,
        }
    index_sql = clean_text(row["sql"] if isinstance(row, sqlite3.Row) else row[1], 1000)
    if _PARTIAL_INDEX_WHERE_RE.search(index_sql):
        edge_count = int(conn.execute("SELECT COUNT(*) FROM knowledge_edges").fetchone()[0] or 0)
        return {
            "table_exists": True,
            "issue": "partial_index",
            "index_sql": index_sql,
            "edge_count": edge_count,
        }
    edge_count = (
        int(conn.execute("SELECT COUNT(*) FROM knowledge_edges").fetchone()[0] or 0)
        if include_edge_count
        else 0
    )
    return {
        "table_exists": True,
        "issue": "",
        "index_sql": index_sql,
        "edge_count": edge_count,
    }


def _scan_legacy_partial_edge_index(
    conn: sqlite3.Connection,
    *,
    include_edge_count: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = _inspect_legacy_partial_edge_index(conn, include_edge_count=include_edge_count)
    issue = raw["issue"]
    affected = 1 if issue else 0
    samples: list[dict[str, Any]] = []
    if issue == "partial_index":
        samples.append(
            {
                "label": "idx_knowledge_edges_source_memory",
                "issue": "partial_index",
                "current_sql": raw["index_sql"],
                "edge_count": raw["edge_count"],
                "detail_zh": (
                    f"当前为带 WHERE 条件的旧版局部索引（knowledge_edges 共 {raw['edge_count']} 条边），"
                    "按 source_memory_id 查询会退化为全表扫描。"
                ),
            }
        )
        issue_summary = (
            f"检测到旧版局部索引 idx_knowledge_edges_source_memory（含 WHERE 条件，"
            f"当前图谱边 {raw['edge_count']} 条），升级为全量索引可显著提速。"
        )
    elif issue == "missing_index":
        samples.append(
            {
                "label": "idx_knowledge_edges_source_memory",
                "issue": "missing_index",
                "current_sql": "",
                "edge_count": raw["edge_count"],
                "detail_zh": (
                    f"缺少 idx_knowledge_edges_source_memory 索引（knowledge_edges 共 {raw['edge_count']} 条边），"
                    "按来源记忆检索或删除图谱边会触发全表扫描。"
                ),
            }
        )
        issue_summary = (
            f"缺少图谱边索引 idx_knowledge_edges_source_memory（当前图谱边 {raw['edge_count']} 条），"
            "重建全量索引可避免全表扫描。"
        )
    else:
        issue_summary = ""

    probe = _build_probe_item(
        probe_id=PROBE_LEGACY_PARTIAL_EDGE_INDEX,
        title_zh="知识图谱边索引退化检查",
        description_zh="检查 knowledge_edges(source_memory_id) 索引是否为旧版带 WHERE 条件的局部索引或缺失。",
        action_hint_zh="删除旧版局部索引并重建全量索引 idx_knowledge_edges_source_memory，不改动任何业务数据。",
        healthy_summary_zh="索引 idx_knowledge_edges_source_memory 已为全量索引，查询计划正常。",
        issue_summary_zh=issue_summary,
        issue_severity="warn",
        affected_count=affected,
        sample_items=samples,
    )
    return probe, raw


def _apply_legacy_partial_edge_index_sync(store: Any) -> dict[str, Any]:
    with store._lock:
        with store._transaction_sync():
            conn = store._conn
            raw = _inspect_legacy_partial_edge_index(conn)
            if not raw["issue"]:
                return {
                    "affected": 0,
                    "already_healthy": True,
                    "details": {"index_rebuilt": False, "previous_issue": ""},
                }
            # Transactional DDL without executescript() to preserve SAVEPOINT safety.
            conn.execute("DROP INDEX IF EXISTS idx_knowledge_edges_source_memory")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_edges_source_memory "
                "ON knowledge_edges(source_memory_id)"
            )
            return {
                "affected": 1,
                "already_healthy": False,
                "details": {
                    "index_rebuilt": True,
                    "previous_issue": raw["issue"],
                    "previous_sql": raw["index_sql"],
                    "edge_count": raw["edge_count"],
                },
            }


# ---------------------------------------------------------------------------
# Probe 3: Empty / symbol-only memories & memory_fts count/rowid drift
# ---------------------------------------------------------------------------

def _copy_probe3_raw(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "empty_memories": [dict(item) for item in raw["empty_memories"]],
        "missing_fts_rows": [dict(item) for item in raw["missing_fts_rows"]],
        "orphan_fts_rowids": list(raw["orphan_fts_rowids"]),
        "fts_table_missing": bool(raw["fts_table_missing"]),
        "recallable_count": int(raw["recallable_count"]),
        "fts_count": int(raw["fts_count"]),
    }


def _inspect_empty_text_fts_drift(
    store: Any,
    conn: sqlite3.Connection,
    *,
    use_cache: bool = True,
) -> dict[str, Any]:
    if not _table_exists(conn, "memories"):
        return {
            "empty_memories": [],
            "missing_fts_rows": [],
            "orphan_fts_rowids": [],
            "fts_table_missing": False,
            "recallable_count": 0,
            "fts_count": 0,
        }

    fts_indexable = store._fts_indexable_memory_sql(conn=conn)
    fts_exists = _table_exists(conn, "memory_fts")
    fts_sig: tuple[int, int, int, int] | None = None
    fts_table_missing = False
    if fts_exists:
        try:
            srow = conn.execute(
                "SELECT COUNT(*), COALESCE(MIN(rowid), 0), COALESCE(MAX(rowid), 0), COALESCE(SUM(rowid), 0) FROM memory_fts"
            ).fetchone()
            fts_sig = (
                int(srow[0] or 0),
                int(srow[1] or 0),
                int(srow[2] or 0),
                int(srow[3] or 0),
            )
        except sqlite3.Error:
            fts_table_missing = True
            fts_sig = None

    cache_key: tuple[Any, ...] | None = None
    if use_cache and store is not None and not fts_table_missing:
        corpus_rev = _read_vector_corpus_revision(conn)
        if corpus_rev is not None and _has_all_triggers(conn, _MEMORIES_CORPUS_TRIGGERS):
            cache_key = (
                corpus_rev,
                bool(fts_exists),
                fts_sig,
                fts_indexable,
                bool(getattr(store, "_fts_enabled", False)),
            )
            cached = getattr(store, "_health_clinic_probe3_cache", None)
            if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == cache_key:
                return _copy_probe3_raw(cached[1])

    # 1) Detect empty / pure-symbol FTS-indexable memories.
    # Pre-filter in SQL: any row containing ASCII alphanumeric or CJK Unified
    # Ideographs is guaranteed meaningful, so Python only inspects rare edge cases.
    empty_memories: list[dict[str, Any]] = []
    empty_rowids: set[int] = set()
    cursor = conn.execute(
        f"""
        SELECT rowid AS _rid, id, memory_type, content, evidence
        FROM memories
        WHERE ({fts_indexable})
          AND NOT (
              COALESCE(content, '') GLOB '*[0-9A-Za-z\u3400-\u9fff]*'
              OR COALESCE(evidence, '') GLOB '*[0-9A-Za-z\u3400-\u9fff]*'
          )
        """
    )
    candidate_empty: list[tuple[int, str, str, str]] = []
    while True:
        batch = cursor.fetchmany(500)
        if not batch:
            break
        for row in batch:
            content = row["content"] or ""
            evidence = row["evidence"] or ""
            if _has_meaningful_text(content) or _has_meaningful_text(evidence):
                continue
            candidate_empty.append(
                (int(row["_rid"]), str(row["id"]), clean_text(row["memory_type"], 48), str(content))
            )

    if candidate_empty:
        meta_by_id: dict[str, Any] = {}
        candidate_ids = [item[1] for item in candidate_empty]
        for chunk in _chunked(candidate_ids):
            marks = ",".join("?" for _ in chunk)
            for mrow in conn.execute(
                f"SELECT id, metadata FROM memories WHERE id IN ({marks})",
                tuple(chunk),
            ).fetchall():
                meta_by_id[str(mrow["id"])] = mrow["metadata"]
        for rid, mid, mtype, raw_content in candidate_empty:
            if _meta_has_meaningful_summary(meta_by_id.get(mid)):
                continue
            empty_rowids.add(rid)
            snippet = clean_text(raw_content, 40)
            empty_memories.append(
                {
                    "rowid": rid,
                    "memory_id": mid,
                    "memory_type": mtype,
                    "reason": "empty_content" if not snippet else "symbol_only_content",
                    "snippet": snippet,
                }
            )

    # 2) Detect memory_fts table presence and rowid/count drift via O(N) set diff
    #    (avoids costly per-row FTS5 virtual table LEFT JOIN lookups).
    fts_count = fts_sig[0] if fts_sig is not None else 0
    missing_fts_rows: list[dict[str, Any]] = []
    orphan_fts_rowids: list[int] = []

    indexable_rowids = {
        int(r[0])
        for r in conn.execute(f"SELECT rowid FROM memories WHERE {fts_indexable}").fetchall()
    }
    recallable_count = len(indexable_rowids)

    if not fts_exists:
        if recallable_count > 0 or getattr(store, "_fts_enabled", False):
            fts_table_missing = True
    elif not fts_table_missing:
        try:
            fts_rowids = {
                int(r[0]) for r in conn.execute("SELECT rowid FROM memory_fts").fetchall()
            }
            fts_count = len(fts_rowids)
            missing_rids = sorted(
                rid for rid in (indexable_rowids - fts_rowids) if rid not in empty_rowids
            )
            if missing_rids:
                for chunk in _chunked(missing_rids):
                    marks = ",".join("?" for _ in chunk)
                    for row in conn.execute(
                        f"SELECT rowid AS _rid, id FROM memories WHERE rowid IN ({marks}) ORDER BY rowid ASC",
                        tuple(chunk),
                    ).fetchall():
                        missing_fts_rows.append(
                            {"rowid": int(row["_rid"]), "memory_id": str(row["id"])}
                        )
            orphan_fts_rowids = sorted(fts_rowids - indexable_rowids)
        except sqlite3.Error:
            fts_table_missing = True

    result = {
        "empty_memories": empty_memories,
        "missing_fts_rows": missing_fts_rows,
        "orphan_fts_rowids": orphan_fts_rowids,
        "fts_table_missing": fts_table_missing,
        "recallable_count": recallable_count,
        "fts_count": fts_count,
    }
    if cache_key is not None and not fts_table_missing:
        try:
            setattr(store, "_health_clinic_probe3_cache", (cache_key, _copy_probe3_raw(result)))
        except Exception:
            pass
    return result


def _scan_empty_text_fts_drift(store: Any, conn: sqlite3.Connection) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = _inspect_empty_text_fts_drift(store, conn)
    empty_count = len(raw["empty_memories"])
    missing_count = len(raw["missing_fts_rows"])
    orphan_count = len(raw["orphan_fts_rowids"])
    fts_missing_flag = 1 if raw["fts_table_missing"] else 0

    affected = empty_count + missing_count + orphan_count
    if affected == 0 and fts_missing_flag:
        affected = 1

    parts: list[str] = []
    if empty_count:
        parts.append(f"{empty_count} 条空内容/纯符号记忆")
    if raw["fts_table_missing"]:
        parts.append("全文索引表 memory_fts 缺失或异常")
    if missing_count:
        parts.append(f"{missing_count} 条记忆缺失 FTS 索引行")
    if orphan_count:
        parts.append(f"{orphan_count} 条悬空 FTS 残留行")

    samples: list[dict[str, Any]] = []
    for item in raw["empty_memories"][:4]:
        samples.append(
            {
                "label": item["memory_id"],
                "kind": item["reason"],
                "detail_zh": (
                    f"记忆 {item['memory_id']}（类型 {item['memory_type'] or '未分类'}）正文为空或仅含符号，将清理以免触发 FTS 漂移。"
                ),
            }
        )
    if raw["fts_table_missing"]:
        samples.append(
            {
                "label": "memory_fts",
                "kind": "fts_table_missing",
                "detail_zh": "缺少 memory_fts 虚拟表，需要重建并补齐所有可召回记忆的索引行。",
            }
        )
    for item in raw["missing_fts_rows"][:3]:
        samples.append(
            {
                "label": item["memory_id"],
                "kind": "missing_fts_rowid",
                "detail_zh": f"记忆 {item['memory_id']}（rowid={item['rowid']}）缺少 memory_fts 索引行，将自动补齐。",
            }
        )
    for rid in raw["orphan_fts_rowids"][:3]:
        samples.append(
            {
                "label": f"fts_rowid:{rid}",
                "kind": "orphan_fts_rowid",
                "detail_zh": f"memory_fts 残留无效 rowid={rid}（主表无对应可召回记忆），将清理以对齐行数。",
            }
        )

    probe = _build_probe_item(
        probe_id=PROBE_EMPTY_TEXT_FTS_DRIFT,
        title_zh="空文本记忆与全文索引（FTS）一致性",
        description_zh="检查是否存在空内容/纯符号记忆，或 memory_fts 与主表行数、rowid 错位导致的每次冷启动全表重建。",
        action_hint_zh="清理空内容/纯符号噪声记录及悬空 FTS 行，并按 rowid 补齐缺失的全文索引，消除冷启动反复重建。",
        healthy_summary_zh="全文检索索引（memory_fts）与记忆表完全对齐，未发现空文本噪声或漂移。",
        issue_summary_zh=f"发现 {'、'.join(parts)}，可能导致冷启动反复全表重建全文索引或关键词检索漏召回。",
        issue_severity="warn",
        affected_count=affected,
        sample_items=samples,
    )
    return probe, raw


def _apply_empty_text_fts_drift_sync(store: Any) -> dict[str, Any]:
    with store._lock:
        with store._transaction_sync():
            conn = store._conn
            raw = _inspect_empty_text_fts_drift(store, conn, use_cache=False)
            empty_items = raw["empty_memories"]
            missing_rows = raw["missing_fts_rows"]
            orphan_rowids = raw["orphan_fts_rowids"]
            fts_table_missing = raw["fts_table_missing"]

            if not empty_items and not missing_rows and not orphan_rowids and not fts_table_missing:
                return {
                    "affected": 0,
                    "already_healthy": True,
                    "details": {
                        "empty_memories_removed": 0,
                        "orphan_fts_removed": 0,
                        "missing_fts_inserted": 0,
                        "fts_table_recreated": False,
                    },
                }

            def _fts_supports_direct_delete() -> bool:
                if not getattr(store, "_fts_uses_rowid", True):
                    return False
                row = conn.execute(
                    "SELECT COALESCE(sql, '') FROM sqlite_master WHERE type = 'table' AND name = 'memory_fts'"
                ).fetchone()
                if row is None:
                    return False
                sql_lower = str(row[0] or "").lower()
                is_contentless = ("content=''" in sql_lower) or ('content=""' in sql_lower)
                if is_contentless and "contentless_delete=1" not in sql_lower:
                    return False
                return True

            fts_table_recreated = False
            if fts_table_missing:
                conn.execute("DROP TABLE IF EXISTS memory_fts")
                store._create_memory_fts_table_sync()
                store._fts_enabled = True
                store._fts_uses_rowid = True
                if _table_exists(conn, "schema_metadata"):
                    conn.execute(
                        """
                        INSERT INTO schema_metadata(key, value, updated_at)
                        VALUES('memory_fts_schema_version', ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                        """,
                        (getattr(store, "MEMORY_FTS_SCHEMA_VERSION", "contentless-rowid-v2"), utc_now()),
                    )
                fts_table_recreated = True

            can_direct_delete_fts = _table_exists(conn, "memory_fts") and _fts_supports_direct_delete()
            need_full_fts_rebuild = False

            empty_removed = 0
            if empty_items:
                empty_ids = [item["memory_id"] for item in empty_items]
                empty_rids = [item["rowid"] for item in empty_items]
                if _table_exists(conn, "memory_fts"):
                    if can_direct_delete_fts:
                        for chunk in _chunked(empty_rids):
                            marks = ",".join("?" for _ in chunk)
                            conn.execute(f"DELETE FROM memory_fts WHERE rowid IN ({marks})", tuple(chunk))
                    else:
                        need_full_fts_rebuild = True
                for dep_table, dep_col in (
                    ("memory_embeddings", "memory_id"),
                    ("review_queue", "memory_id"),
                    ("relationship_edges", "source_memory_id"),
                    ("knowledge_edges", "source_memory_id"),
                ):
                    if _table_exists(conn, dep_table):
                        for chunk in _chunked(empty_ids):
                            marks = ",".join("?" for _ in chunk)
                            conn.execute(
                                f"DELETE FROM {dep_table} WHERE {dep_col} IN ({marks})",
                                tuple(chunk),
                            )
                for chunk in _chunked(empty_ids):
                    marks = ",".join("?" for _ in chunk)
                    cur = conn.execute(f"DELETE FROM memories WHERE id IN ({marks})", tuple(chunk))
                    empty_removed += max(0, int(cur.rowcount or 0))

            orphan_removed = 0
            if orphan_rowids and _table_exists(conn, "memory_fts"):
                if can_direct_delete_fts:
                    for chunk in _chunked(orphan_rowids):
                        marks = ",".join("?" for _ in chunk)
                        cur = conn.execute(f"DELETE FROM memory_fts WHERE rowid IN ({marks})", tuple(chunk))
                        orphan_removed += max(0, int(cur.rowcount or 0))
                else:
                    orphan_removed = len(orphan_rowids)
                    need_full_fts_rebuild = True

            if need_full_fts_rebuild:
                # SQLite < 3.43 traditional contentless FTS5 (content='' without contentless_delete=1)
                # forbids DELETE statements; rebuild safely by recreating the FTS5 table.
                conn.execute("DROP TABLE IF EXISTS memory_fts")
                store._create_memory_fts_table_sync()
                store._fts_enabled = True
                store._fts_uses_rowid = True
                fts_table_recreated = True

            # Re-query missing FTS rowids inside transaction so table recreation and deletions stay exact.
            missing_inserted = 0
            if _table_exists(conn, "memory_fts"):
                fts_indexable_m = store._fts_indexable_memory_sql("m", conn=conn)
                still_missing = [
                    int(r[0])
                    for r in conn.execute(
                        f"""
                        SELECT m.rowid
                        FROM memories m
                        LEFT JOIN memory_fts f ON f.rowid = m.rowid
                        WHERE ({fts_indexable_m}) AND f.rowid IS NULL
                        """
                    ).fetchall()
                ]
                for chunk in _chunked(still_missing):
                    marks = ",".join("?" for _ in chunk)
                    mem_rows = conn.execute(
                        f"SELECT rowid AS _fts_rowid, * FROM memories WHERE rowid IN ({marks})",
                        tuple(chunk),
                    ).fetchall()
                    insert_batch: list[tuple[int, str]] = []
                    for mrow in mem_rows:
                        search_text = store._memory_fts_text(mrow)
                        # Insert even empty search_text so COUNT(*) and rowid parity
                        # hold deterministically without false MATCH hits.
                        insert_batch.append((int(mrow["_fts_rowid"]), search_text))
                    if insert_batch:
                        conn.executemany(
                            "INSERT INTO memory_fts(rowid, search_text) VALUES(?, ?)",
                            insert_batch,
                        )
                        missing_inserted += len(insert_batch)

            total_fixed = empty_removed + orphan_removed + missing_inserted
            if total_fixed == 0 and fts_table_recreated:
                total_fixed = 1

            _clear_store_clinic_caches(store)
            return {
                "affected": total_fixed,
                "already_healthy": total_fixed == 0,
                "details": {
                    "empty_memories_removed": empty_removed,
                    "orphan_fts_removed": orphan_removed,
                    "missing_fts_inserted": missing_inserted,
                    "fts_table_recreated": fts_table_recreated,
                },
            }


# ---------------------------------------------------------------------------
# Probe 4: Embedding model/dimension fingerprint mismatch & invalid vectors
# ---------------------------------------------------------------------------

def _classify_embedding_row_python(raw_vector: Any, declared_dim: int) -> str:
    """Pure-Python vector integrity classifier (also used as fallback when numpy is absent)."""
    dim = int(declared_dim or 0)
    if dim <= 0:
        return "invalid_dimension"
    vec = _unpack_embedding_vector(raw_vector, dimension=dim)
    if not vec:
        return "corrupt_or_empty_vector"
    if len(vec) != dim:
        return "dimension_payload_mismatch"
    for val in vec:
        if not isinstance(val, (int, float)) or isinstance(val, bool) or not math.isfinite(float(val)):
            return "non_finite_vector"
    norm = math.hypot(*vec)
    if not math.isfinite(norm):
        return "non_finite_vector"
    if norm <= 1e-12:
        return "zero_vector"
    return ""


def _classify_embedding_row(
    raw_vector: Any,
    declared_dim: int,
    *,
    use_numpy: bool = True,
) -> str:
    """Return empty string when vector is valid, else a machine reason code."""
    dim = int(declared_dim or 0)
    if dim <= 0:
        return "invalid_dimension"
    if use_numpy and _np is not None and isinstance(raw_vector, (bytes, bytearray, memoryview)):
        nbytes = len(raw_vector)
        if nbytes == 0:
            return "corrupt_or_empty_vector"
        if nbytes == dim * 4:
            arr = _np.frombuffer(raw_vector, dtype=_NP_F32)
            work = arr
        elif nbytes == dim * 2:
            arr = _np.frombuffer(raw_vector, dtype=_NP_F16)
            work = arr.astype(_NP_F32)
        elif nbytes == dim * 8:
            arr = _np.frombuffer(raw_vector, dtype=_NP_F64)
            work = arr
        else:
            return "corrupt_or_empty_vector"
        if not bool(_np.isfinite(arr).all()):
            return "non_finite_vector"
        sq_norm = float(_np.dot(work, work))
        if not math.isfinite(sq_norm):
            # Overflow on very large finite entries: scale by max_abs in float64 to match math.hypot.
            arr64 = arr.astype(_NP_F64)
            max_abs = float(_np.max(_np.abs(arr64)))
            if not math.isfinite(max_abs):
                return "non_finite_vector"
            if max_abs <= 0.0:
                return "zero_vector"
            scaled = arr64 / max_abs
            norm = max_abs * math.sqrt(float(_np.dot(scaled, scaled)))
            if not math.isfinite(norm):
                return "non_finite_vector"
            if norm <= 1e-12:
                return "zero_vector"
            return ""
        if sq_norm == 0.0:
            return "zero_vector"
        if sq_norm <= 1e-22:
            arr64 = arr.astype(_NP_F64)
            if math.sqrt(float(_np.dot(arr64, arr64))) <= 1e-12:
                return "zero_vector"
        return ""
    return _classify_embedding_row_python(raw_vector, dim)


def _copy_probe4_raw(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "stored_fp": raw["stored_fp"],
        "configured_provider": raw["configured_provider"],
        "invalid_rows": [dict(item) for item in raw["invalid_rows"]],
        "conflicting_rows": [dict(item) for item in raw["conflicting_rows"]],
        "stale_stored_fp": bool(raw["stale_stored_fp"]),
        "group_summary": [dict(item) for item in raw["group_summary"]],
        "total_rows": int(raw["total_rows"]),
    }


def _inspect_embedding_fingerprint_mismatch(
    conn: sqlite3.Connection,
    *,
    service: Any = None,
    store: Any = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    stored_fp = _read_active_fingerprint(conn)
    configured_provider = _configured_embedding_provider(service)

    if not _table_exists(conn, "memory_embeddings"):
        stale_fp = bool(
            stored_fp is not None
            and configured_provider
            and stored_fp.provider_id
            and stored_fp.provider_id != configured_provider
        )
        return {
            "stored_fp": stored_fp,
            "configured_provider": configured_provider,
            "invalid_rows": [],
            "conflicting_rows": [],
            "stale_stored_fp": stale_fp,
            "group_summary": [],
            "total_rows": 0,
        }

    cache_key: tuple[Any, ...] | None = None
    if use_cache and store is not None:
        corpus_rev = _read_vector_corpus_revision(conn)
        if corpus_rev is not None and _has_all_triggers(conn, _EMBEDDINGS_CORPUS_TRIGGERS):
            try:
                emb_stat = conn.execute(
                    "SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM memory_embeddings"
                ).fetchone()
                emb_sig = (int(emb_stat[0] or 0), int(emb_stat[1] or 0))
            except sqlite3.Error:
                emb_sig = None
            if emb_sig is not None:
                fp_key = (
                    (stored_fp.provider_id, stored_fp.model_name, stored_fp.dim, stored_fp.normalized_key)
                    if stored_fp is not None
                    else None
                )
                cache_key = (corpus_rev, emb_sig, fp_key, configured_provider)
                cached = getattr(store, "_health_clinic_probe4_cache", None)
                if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == cache_key:
                    return _copy_probe4_raw(cached[1])

    invalid_rows: list[dict[str, Any]] = []
    valid_rows_by_group: dict[tuple[str, int], list[tuple[str, str]]] = {}
    group_latest_ts: dict[tuple[str, int], str] = {}
    total_rows = 0

    cursor = conn.execute(
        "SELECT memory_id, provider_id, dimension, vector, updated_at FROM memory_embeddings"
    )
    err_ctx = _np.errstate(over="ignore", under="ignore") if _np is not None else None
    if err_ctx is not None:
        err_ctx.__enter__()
    try:
        while True:
            batch = cursor.fetchmany(500)
            if not batch:
                break
            for row in batch:
                total_rows += 1
                mid = str(row[0])
                pid = clean_text(row[1], 160)
                dim = int(row[2] or 0)
                reason = _classify_embedding_row(row[3], dim)
                if reason:
                    invalid_rows.append(
                        {
                            "memory_id": mid,
                            "provider_id": pid,
                            "dimension": dim,
                            "reason": reason,
                        }
                    )
                    continue
                group_key = (pid, dim)
                valid_rows_by_group.setdefault(group_key, []).append((mid, pid))
                ts = clean_text(row[4], 64)
                if ts > group_latest_ts.get(group_key, ""):
                    group_latest_ts[group_key] = ts
    finally:
        if err_ctx is not None:
            err_ctx.__exit__(None, None, None)

    conflicting_rows: list[dict[str, Any]] = []
    stale_stored_fp = False

    def pick_dominant_by_count_and_recency(
        groups: dict[tuple[str, int], list[tuple[str, str]]]
    ) -> tuple[str, int]:
        # Highest count first, then newest updated_at, then deterministic (provider_id, dim).
        return max(
            groups.keys(),
            key=lambda g: (len(groups[g]), group_latest_ts.get(g, ""), g[0], g[1]),
        )

    if configured_provider:
        if stored_fp is not None and stored_fp.provider_id and stored_fp.provider_id != configured_provider:
            stale_stored_fp = True
        matching_provider_groups: dict[tuple[str, int], list[tuple[str, str]]] = {}
        for (pid, dim), pairs in valid_rows_by_group.items():
            if pid != configured_provider:
                for mid, row_pid in pairs:
                    conflicting_rows.append(
                        {
                            "memory_id": mid,
                            "provider_id": row_pid,
                            "dimension": dim,
                            "reason": "provider_mismatch_config",
                        }
                    )
            else:
                matching_provider_groups[(pid, dim)] = pairs

        if len(matching_provider_groups) > 1:
            target_dim = 0
            if stored_fp is not None and stored_fp.provider_id == configured_provider and stored_fp.dim > 0:
                target_dim = stored_fp.dim
            else:
                target_dim = pick_dominant_by_count_and_recency(matching_provider_groups)[1]
            for (pid, dim), pairs in matching_provider_groups.items():
                if dim != target_dim:
                    for mid, row_pid in pairs:
                        conflicting_rows.append(
                            {
                                "memory_id": mid,
                                "provider_id": row_pid,
                                "dimension": dim,
                                "reason": "dimension_mismatch",
                            }
                        )
        elif (
            len(matching_provider_groups) == 1
            and stored_fp is not None
            and stored_fp.provider_id == configured_provider
            and stored_fp.dim > 0
        ):
            (only_pid, only_dim), pairs = next(iter(matching_provider_groups.items()))
            if only_dim != stored_fp.dim:
                for mid, row_pid in pairs:
                    conflicting_rows.append(
                        {
                            "memory_id": mid,
                            "provider_id": row_pid,
                            "dimension": only_dim,
                            "reason": "dimension_mismatch_fingerprint",
                        }
                    )
                stale_stored_fp = True
    elif stored_fp is not None:
        matched_groups: dict[tuple[str, int], list[tuple[str, str]]] = {}
        for (pid, dim), pairs in valid_rows_by_group.items():
            provider_ok = not stored_fp.provider_id or pid == stored_fp.provider_id
            dim_ok = stored_fp.dim <= 0 or dim == stored_fp.dim
            if not provider_ok or not dim_ok:
                reason = "provider_mismatch_fingerprint" if not provider_ok else "dimension_mismatch_fingerprint"
                for mid, row_pid in pairs:
                    conflicting_rows.append(
                        {
                            "memory_id": mid,
                            "provider_id": row_pid,
                            "dimension": dim,
                            "reason": reason,
                        }
                    )
            else:
                matched_groups[(pid, dim)] = pairs
        if len(matched_groups) > 1:
            dominant = pick_dominant_by_count_and_recency(matched_groups)
            for group_key, pairs in matched_groups.items():
                if group_key != dominant:
                    for mid, row_pid in pairs:
                        conflicting_rows.append(
                            {
                                "memory_id": mid,
                                "provider_id": row_pid,
                                "dimension": group_key[1],
                                "reason": "mixed_embedding_space",
                            }
                        )
        if not matched_groups and conflicting_rows:
            stale_stored_fp = True
    else:
        if len(valid_rows_by_group) > 1:
            dominant = pick_dominant_by_count_and_recency(valid_rows_by_group)
            for group_key, pairs in valid_rows_by_group.items():
                if group_key != dominant:
                    for mid, row_pid in pairs:
                        conflicting_rows.append(
                            {
                                "memory_id": mid,
                                "provider_id": row_pid,
                                "dimension": group_key[1],
                                "reason": "mixed_embedding_space",
                            }
                        )

    group_summary = [
        {"provider_id": pid or "(未标记)", "dimension": dim, "count": len(pairs)}
        for (pid, dim), pairs in sorted(
            valid_rows_by_group.items(),
            key=lambda item: (-len(item[1]), item[0][0], item[0][1]),
        )
    ]

    result = {
        "stored_fp": stored_fp,
        "configured_provider": configured_provider,
        "invalid_rows": invalid_rows,
        "conflicting_rows": conflicting_rows,
        "stale_stored_fp": stale_stored_fp,
        "group_summary": group_summary,
        "total_rows": total_rows,
    }
    if cache_key is not None:
        try:
            setattr(store, "_health_clinic_probe4_cache", (cache_key, _copy_probe4_raw(result)))
        except Exception:
            pass
    return result


def _scan_embedding_fingerprint_mismatch(
    conn: sqlite3.Connection,
    *,
    service: Any = None,
    store: Any = None,
    use_cache: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = _inspect_embedding_fingerprint_mismatch(
        conn,
        service=service,
        store=store,
        use_cache=use_cache,
    )
    invalid_count = len(raw["invalid_rows"])
    conflict_count = len(raw["conflicting_rows"])
    stale_fp = bool(raw["stale_stored_fp"])
    affected = invalid_count + conflict_count + (1 if stale_fp and invalid_count == 0 and conflict_count == 0 else 0)

    parts: list[str] = []
    if invalid_count:
        parts.append(f"{invalid_count} 条非有限（NaN/Inf）、全零或损坏向量")
    if conflict_count:
        parts.append(f"{conflict_count} 条模型/维度指纹冲突向量")
    if stale_fp:
        parts.append("已落盘的活跃向量指纹与当前配置不一致")

    reason_labels = {
        "non_finite_vector": "含 NaN/Inf 非有限数值",
        "zero_vector": "全零向量（模长为 0）",
        "corrupt_or_empty_vector": "空向量或损坏数据",
        "invalid_dimension": "声明维度 <= 0",
        "dimension_payload_mismatch": "向量长度与声明维度不符",
        "provider_mismatch_config": "与当前配置的嵌入提供方不一致",
        "provider_mismatch_fingerprint": "与活跃向量指纹的提供方不一致",
        "dimension_mismatch": "同提供方下混杂不同向量维度",
        "dimension_mismatch_fingerprint": "与活跃向量指纹维度不一致",
        "mixed_embedding_space": "混杂多套向量空间（模型或维度冲突）",
    }

    samples: list[dict[str, Any]] = []
    for item in raw["invalid_rows"][:4]:
        samples.append(
            {
                "label": f"{item['memory_id']} ({item['provider_id'] or '未标记'})",
                "memory_id": item["memory_id"],
                "provider_id": item["provider_id"],
                "dimension": item["dimension"],
                "reason": item["reason"],
                "detail_zh": f"异常向量：{reason_labels.get(item['reason'], item['reason'])}（维度 {item['dimension']}）",
            }
        )
    for item in raw["conflicting_rows"][:4]:
        samples.append(
            {
                "label": f"{item['memory_id']} ({item['provider_id'] or '未标记'})",
                "memory_id": item["memory_id"],
                "provider_id": item["provider_id"],
                "dimension": item["dimension"],
                "reason": item["reason"],
                "detail_zh": f"冲突向量：{reason_labels.get(item['reason'], item['reason'])}（维度 {item['dimension']}）",
            }
        )
    if stale_fp and len(samples) < MAX_SCAN_SAMPLES:
        fp = raw["stored_fp"]
        samples.append(
            {
                "label": ACTIVE_FINGERPRINT_METADATA_KEY,
                "reason": "stale_stored_fingerprint",
                "detail_zh": (
                    f"记录的活跃指纹为 {fp.provider_id or '(空)'}/{fp.dim}D，"
                    f"与当前配置（{raw['configured_provider'] or '未指定'}）或表内有效向量不匹配。"
                ),
            }
        )

    probe = _build_probe_item(
        probe_id=PROBE_EMBEDDING_FINGERPRINT_MISMATCH,
        title_zh="向量指纹冲突与异常向量检测",
        description_zh="检查 memory_embeddings 是否混杂不同模型/维度指纹，或存在 NaN/Inf、全零及损坏向量。",
        action_hint_zh="清理异常与冲突的无效向量、重置过期指纹并标记可安全重建，不删除任何记忆正文。",
        healthy_summary_zh="向量表模型/维度指纹一致，未发现非有限（NaN/Inf）或全零异常向量。",
        issue_summary_zh=f"发现 {'、'.join(parts)}，会干扰语义召回并可能引发向量检索异常。",
        issue_severity="high",
        affected_count=affected,
        sample_items=samples,
    )
    return probe, raw


def _apply_embedding_fingerprint_mismatch_sync(store: Any, *, service: Any = None) -> dict[str, Any]:
    with store._lock:
        with store._transaction_sync():
            conn = store._conn
            raw = _inspect_embedding_fingerprint_mismatch(
                conn,
                service=service,
                store=store,
                use_cache=False,
            )
            invalid_rows = raw["invalid_rows"]
            conflicting_rows = raw["conflicting_rows"]
            stale_fp = bool(raw["stale_stored_fp"])

            if not invalid_rows and not conflicting_rows and not stale_fp:
                return {
                    "affected": 0,
                    "already_healthy": True,
                    "details": {
                        "invalid_vectors_removed": 0,
                        "conflicting_vectors_removed": 0,
                        "fingerprint_cleared": False,
                        "rebuild_recommended": False,
                    },
                }

            delete_pairs: list[tuple[str, str]] = []
            seen_pairs: set[tuple[str, str]] = set()
            for item in (*invalid_rows, *conflicting_rows):
                pair = (item["memory_id"], item["provider_id"])
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    delete_pairs.append(pair)

            removed_rows = 0
            if delete_pairs and _table_exists(conn, "memory_embeddings"):
                for chunk in _chunked(delete_pairs, 200):
                    cur = conn.executemany(
                        "DELETE FROM memory_embeddings WHERE memory_id = ? AND provider_id = ?",
                        chunk,
                    )
                    removed_rows += max(0, int(cur.rowcount or 0))

            remaining_rows = 0
            if _table_exists(conn, "memory_embeddings"):
                remaining_rows = int(
                    conn.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()[0] or 0
                )

            fingerprint_cleared = False
            if _table_exists(conn, "schema_metadata"):
                if stale_fp or (remaining_rows == 0 and raw["stored_fp"] is not None and removed_rows > 0):
                    cur = conn.execute(
                        "DELETE FROM schema_metadata WHERE key = ?",
                        (ACTIVE_FINGERPRINT_METADATA_KEY,),
                    )
                    fingerprint_cleared = int(cur.rowcount or 0) > 0
                now = utc_now()
                hint_payload = json_dumps(
                    {
                        "marked_at": now,
                        "probe_id": PROBE_EMBEDDING_FINGERPRINT_MISMATCH,
                        "invalid_vectors_removed": len(invalid_rows),
                        "conflicting_vectors_removed": len(conflicting_rows),
                        "fingerprint_cleared": fingerprint_cleared,
                        "remaining_vectors": remaining_rows,
                        "safe_to_rebuild": True,
                    }
                )
                conn.execute(
                    """
                    INSERT INTO schema_metadata(key, value, updated_at)
                    VALUES(?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                    """,
                    (EMBEDDING_REBUILD_HINT_KEY, hint_payload, now),
                )

            _clear_store_clinic_caches(store)
            affected = removed_rows + (1 if fingerprint_cleared and removed_rows == 0 else 0)
            return {
                "affected": affected,
                "already_healthy": affected == 0,
                "details": {
                    "invalid_vectors_removed": len(invalid_rows),
                    "conflicting_vectors_removed": len(conflicting_rows),
                    "total_vectors_removed": removed_rows,
                    "remaining_vectors": remaining_rows,
                    "fingerprint_cleared": fingerprint_cleared,
                    "rebuild_recommended": True,
                },
            }


# ---------------------------------------------------------------------------
# Probe 5: Ghost person_weights rows (memory_count=0 & source='auto')
# ---------------------------------------------------------------------------

def _active_user_memory_index(
    conn: sqlite3.Connection,
    user_ids: Sequence[str] | None = None,
) -> dict[str, list[tuple[str, str, int]]]:
    """Build in-memory ``user_id -> [(owner_bot_id, platform, count), ...]``."""
    if not _table_exists(conn, "memories"):
        return {}
    has_mpl = _table_exists(conn, "memory_person_links")
    index: dict[str, list[tuple[str, str, int]]] = {}
    if user_ids is not None:
        cleaned_ids = sorted({clean_text(uid, 120) for uid in user_ids if clean_text(uid, 120)})
        if not cleaned_ids:
            return {}
        for chunk in _chunked(cleaned_ids):
            marks = ",".join("?" for _ in chunk)
            if has_mpl:
                rows = conn.execute(
                    f"""
                    SELECT bot_id AS owner_bot_id, platform, user_id AS subject_id, COUNT(DISTINCT memory_id) AS cnt
                    FROM (
                        SELECT owner_bot_id AS bot_id, platform, subject_id AS user_id, id AS memory_id
                        FROM memories
                        WHERE subject_kind = 'user'
                          AND subject_id IN ({marks})
                          AND lifecycle != 'archived'
                          AND COALESCE(validity_status, 'active') NOT IN ('archived', 'deleted', 'superseded', 'quarantined')
                        UNION
                        SELECT mpl.bot_id, mpl.platform, mpl.user_id, mpl.memory_id
                        FROM memory_person_links mpl
                        JOIN memories m ON m.id = mpl.memory_id
                        WHERE mpl.user_id IN ({marks})
                          AND m.lifecycle != 'archived'
                          AND COALESCE(m.validity_status, 'active') NOT IN ('archived', 'deleted', 'superseded', 'quarantined')
                    )
                    GROUP BY bot_id, platform, user_id
                    """,
                    (*chunk, *chunk),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT owner_bot_id, platform, subject_id, COUNT(*) AS cnt
                    FROM memories
                    WHERE subject_kind = 'user'
                      AND subject_id IN ({marks})
                      AND lifecycle != 'archived'
                      AND COALESCE(validity_status, 'active') NOT IN ('archived', 'deleted', 'superseded', 'quarantined')
                    GROUP BY owner_bot_id, platform, subject_id
                    """,
                    tuple(chunk),
                ).fetchall()
            for row in rows:
                uid = clean_text(row["subject_id"], 120)
                if not uid:
                    continue
                index.setdefault(uid, []).append(
                    (
                        clean_text(row["owner_bot_id"], 120),
                        clean_text(row["platform"], 40),
                        int(row["cnt"] or 0),
                    )
                )
        return index

    if has_mpl:
        rows = conn.execute(
            """
            SELECT bot_id AS owner_bot_id, platform, user_id AS subject_id, COUNT(DISTINCT memory_id) AS cnt
            FROM (
                SELECT owner_bot_id AS bot_id, platform, subject_id AS user_id, id AS memory_id
                FROM memories
                WHERE subject_kind = 'user'
                  AND lifecycle != 'archived'
                  AND COALESCE(validity_status, 'active') NOT IN ('archived', 'deleted', 'superseded', 'quarantined')
                UNION
                SELECT mpl.bot_id, mpl.platform, mpl.user_id, mpl.memory_id
                FROM memory_person_links mpl
                JOIN memories m ON m.id = mpl.memory_id
                WHERE m.lifecycle != 'archived'
                  AND COALESCE(m.validity_status, 'active') NOT IN ('archived', 'deleted', 'superseded', 'quarantined')
            )
            GROUP BY bot_id, platform, user_id
            """
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT owner_bot_id, platform, subject_id, COUNT(*) AS cnt
            FROM memories
            WHERE subject_kind = 'user'
              AND lifecycle != 'archived'
              AND COALESCE(validity_status, 'active') NOT IN ('archived', 'deleted', 'superseded', 'quarantined')
            GROUP BY owner_bot_id, platform, subject_id
            """
        ).fetchall()
    for row in rows:
        uid = clean_text(row["subject_id"], 120)
        if not uid:
            continue
        index.setdefault(uid, []).append(
            (
                clean_text(row["owner_bot_id"], 120),
                clean_text(row["platform"], 40),
                int(row["cnt"] or 0),
            )
        )
    return index


def _actual_memory_count_for_person(
    memory_index: dict[str, list[tuple[str, str, int]]],
    *,
    bot_id: str,
    platform: str,
    user_id: str,
) -> int:
    entries = memory_index.get(user_id)
    if not entries:
        return 0
    total = 0
    for owner_bot, row_plat, cnt in entries:
        if platform and row_plat != platform:
            continue
        if bot_id and owner_bot not in {"", bot_id}:
            continue
        total += cnt
    return total


def _inspect_ghost_person_weight_rows(conn: sqlite3.Connection) -> dict[str, Any]:
    if not _table_exists(conn, "person_weights"):
        return {"ghost_rows": []}
    rows = conn.execute(
        """
        SELECT bot_id, platform, user_id, weight, base, correction, band, source, components, updated_at
        FROM person_weights
        WHERE LOWER(COALESCE(NULLIF(TRIM(source), ''), 'auto')) = 'auto'
          AND COALESCE(correction, 0) = 0
        """
    ).fetchall()
    candidates: list[dict[str, Any]] = []
    candidate_user_ids: set[str] = set()
    for row in rows:
        source = clean_text(row["source"], 40).lower() or "auto"
        correction = int(row["correction"] or 0)
        if source != "auto" or correction != 0:
            continue
        bot_id = clean_text(row["bot_id"], 120)
        platform = clean_text(row["platform"], 40)
        user_id = clean_text(row["user_id"], 120)
        components = json_loads(row["components"], {})
        if not isinstance(components, dict):
            components = {}
        comp_mem_count = _safe_nonneg_int(components.get("memory_count"))
        weight = int(row["weight"] or 0)
        base = float(row["base"] or 0.0)
        is_ghost_candidate = (
            not user_id
            or comp_mem_count == 0
            or (comp_mem_count is None and weight == 0 and base <= 0.0)
        )
        if not is_ghost_candidate:
            continue
        if user_id:
            candidate_user_ids.add(user_id)
        candidates.append(
            {
                "row": row,
                "bot_id": bot_id,
                "platform": platform,
                "user_id": user_id,
                "source": source,
                "weight": weight,
                "comp_mem_count": comp_mem_count,
            }
        )

    if not candidates:
        return {"ghost_rows": []}

    memory_index = _active_user_memory_index(conn, user_ids=sorted(candidate_user_ids))
    ghost_rows: list[dict[str, Any]] = []
    for cand in candidates:
        user_id = cand["user_id"]
        actual_count = (
            _actual_memory_count_for_person(
                memory_index,
                bot_id=cand["bot_id"],
                platform=cand["platform"],
                user_id=user_id,
            )
            if user_id
            else 0
        )
        if actual_count > 0:
            continue
        row = cand["row"]
        comp_mem_count = cand["comp_mem_count"]
        ghost_rows.append(
            {
                "bot_id": str(row["bot_id"] or ""),
                "platform": str(row["platform"] or ""),
                "user_id": str(row["user_id"] or ""),
                "weight": cand["weight"],
                "band": clean_text(row["band"], 40) or "stranger",
                "source": cand["source"],
                "components_memory_count": 0 if comp_mem_count is None else comp_mem_count,
                "actual_memory_count": actual_count,
                "updated_at": clean_text(row["updated_at"], 64),
            }
        )

    ghost_rows.sort(key=lambda item: (item["bot_id"], item["platform"], item["user_id"]))
    return {"ghost_rows": ghost_rows}


def _scan_ghost_person_weight_rows(conn: sqlite3.Connection) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = _inspect_ghost_person_weight_rows(conn)
    ghosts = raw["ghost_rows"]
    count = len(ghosts)
    samples = [
        {
            "label": item["user_id"] or "(空用户 ID)",
            "bot_id": item["bot_id"],
            "platform": item["platform"],
            "user_id": item["user_id"],
            "weight": item["weight"],
            "source": item["source"],
            "detail_zh": (
                f"用户 {item['user_id'] or '(空)'}"
                + (f"（平台 {item['platform']}）" if item["platform"] else "")
                + "：实际有效记忆 0 条、source='auto' 且无人工修正。"
            ),
        }
        for item in ghosts[:MAX_SCAN_SAMPLES]
    ]
    probe = _build_probe_item(
        probe_id=PROBE_GHOST_PERSON_WEIGHT_ROWS,
        title_zh="零记忆自动幽灵人物权重行",
        description_zh="检查 person_weights 表中是否存在 memory_count=0、source='auto' 且未经人工修改的空壳人物残留。",
        action_hint_zh="仅清理无实际记忆且无人工修正的自动幽灵行，严格保留所有有记忆或人工改口的人物权重。",
        healthy_summary_zh="人物权重表干净，未发现无记忆支撑的自动幽灵人物行。",
        issue_summary_zh=f"发现 {count} 条记忆数为 0 且无人工修改的自动人物权重残留行，会导致人物列表出现空壳卡片。",
        issue_severity="warn",
        affected_count=count,
        sample_items=samples,
    )
    return probe, raw


def _apply_ghost_person_weight_rows_sync(store: Any) -> dict[str, Any]:
    with store._lock:
        with store._transaction_sync():
            conn = store._conn
            raw = _inspect_ghost_person_weight_rows(conn)
            ghosts = raw["ghost_rows"]
            if not ghosts:
                return {
                    "affected": 0,
                    "already_healthy": True,
                    "details": {"ghost_rows_removed": 0},
                }
            keys = [(item["bot_id"], item["platform"], item["user_id"]) for item in ghosts]
            removed = 0
            for chunk in _chunked(keys, 150):
                cur = conn.executemany(
                    "DELETE FROM person_weights WHERE bot_id = ? AND platform = ? AND user_id = ?",
                    chunk,
                )
                removed += max(0, int(cur.rowcount or 0))
            return {
                "affected": removed,
                "already_healthy": removed == 0,
                "details": {"ghost_rows_removed": removed},
            }


# ---------------------------------------------------------------------------
# Probe 6: Meta-narrative / out-of-character pollution via Semantic Prototype Delta
# ---------------------------------------------------------------------------

def _l2_normalize_vector(vec: Sequence[float] | Any) -> list[float]:
    """Return a finite L2-normalized float list, or [] if invalid/zero-norm."""
    if vec is None:
        return []
    try:
        values = [float(x) for x in vec]
    except Exception:
        return []
    if not values:
        return []
    if any(not math.isfinite(x) for x in values):
        return []
    norm = math.hypot(*values)
    if not math.isfinite(norm) or norm <= 1e-12:
        return []
    return [x / norm for x in values]


def _decode_unit_embedding_vector(raw_vector: Any, declared_dim: int) -> list[float]:
    """Decode a stored ``memory_embeddings.vector`` blob into a unit-norm vector."""
    dim = int(declared_dim or 0)
    if dim <= 0 or raw_vector is None:
        return []
    if _np is not None and isinstance(raw_vector, (bytes, bytearray, memoryview)):
        nbytes = len(raw_vector)
        if nbytes == dim * 4:
            arr = _np.frombuffer(raw_vector, dtype=_NP_F32).astype(_NP_F64)
        elif nbytes == dim * 2:
            arr = _np.frombuffer(raw_vector, dtype=_NP_F16).astype(_NP_F64)
        elif nbytes == dim * 8:
            arr = _np.frombuffer(raw_vector, dtype=_NP_F64)
        else:
            return []
        if not bool(_np.isfinite(arr).all()):
            return []
        norm = float(math.sqrt(float(_np.dot(arr, arr))))
        if not math.isfinite(norm) or norm <= 1e-12:
            return []
        return (arr / norm).tolist()
    try:
        vec = _unpack_embedding_vector(raw_vector)
    except Exception:
        return []
    if not vec or len(vec) != dim:
        return []
    return _l2_normalize_vector(vec)


def _cosine_similarity(unit_a: Sequence[float], unit_b: Sequence[float]) -> float:
    """Compute cosine similarity between two equal-length unit vectors."""
    if not unit_a or len(unit_a) != len(unit_b):
        return 0.0
    if _np is not None:
        val = float(_np.dot(_np.asarray(unit_a, dtype=_NP_F64), _np.asarray(unit_b, dtype=_NP_F64)))
    else:
        val = float(sum(a * b for a, b in zip(unit_a, unit_b)))
    if not math.isfinite(val):
        return 0.0
    return max(-1.0, min(1.0, val))


def _compute_unit_centroid(vectors: Sequence[Sequence[float]]) -> list[float]:
    """Average L2-normalized vectors into a single unit-norm prototype centroid."""
    normalized = [_l2_normalize_vector(vec) for vec in vectors]
    normalized = [vec for vec in normalized if vec]
    if not normalized:
        return []
    dim = len(normalized[0])
    compatible = [vec for vec in normalized if len(vec) == dim]
    if not compatible:
        return []
    summed = [0.0] * dim
    for vec in compatible:
        for idx, value in enumerate(vec):
            summed[idx] += value
    return _l2_normalize_vector(summed)


def _evidence_text_hash(evidence: str) -> str:
    return hashlib.sha256(evidence.encode("utf-8", errors="ignore")).hexdigest()[:24]


def _normalize_meta_prototype_payload(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    ooc = _l2_normalize_vector(raw.get("ooc_centroid"))
    if not ooc:
        return None
    dim = int(raw.get("dimension") or len(ooc))
    if dim != len(ooc):
        return None
    diegetic = _l2_normalize_vector(raw.get("diegetic_centroid"))
    if diegetic and len(diegetic) != dim:
        diegetic = []
    return {
        "provider_id": clean_text(raw.get("provider_id"), 160),
        "dimension": dim,
        "ooc_centroid": ooc,
        "diegetic_centroid": diegetic,
        "updated_at": clean_text(raw.get("updated_at"), 64),
    }


def _read_meta_ooc_prototype(
    conn: sqlite3.Connection,
    *,
    service: Any = None,
) -> dict[str, Any] | None:
    override = getattr(service, "_health_clinic_meta_prototype", None) if service is not None else None
    parsed_override = _normalize_meta_prototype_payload(override)
    if parsed_override is not None:
        return parsed_override
    if not _table_exists(conn, "schema_metadata"):
        return None
    try:
        row = conn.execute(
            "SELECT value FROM schema_metadata WHERE key = ?",
            (META_OOC_PROTOTYPE_METADATA_KEY,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    raw_val = row["value"] if isinstance(row, sqlite3.Row) else row[0]
    return _normalize_meta_prototype_payload(json_loads(raw_val, {}))


def save_meta_ooc_prototype_sync(
    store: Any,
    *,
    ooc_centroid: Sequence[float],
    provider_id: str = "",
    diegetic_centroid: Sequence[float] | None = None,
) -> dict[str, Any]:
    """Persist a unit-normalized local meta-OOC prototype vector in ``schema_metadata``."""
    ooc_unit = _l2_normalize_vector(ooc_centroid)
    if not ooc_unit:
        raise ValueError("ooc_centroid must be a non-zero finite vector")
    diegetic_unit = _l2_normalize_vector(diegetic_centroid) if diegetic_centroid else []
    if diegetic_unit and len(diegetic_unit) != len(ooc_unit):
        raise ValueError("diegetic_centroid dimension must match ooc_centroid")
    now = utc_now()
    payload = {
        "provider_id": clean_text(provider_id, 160),
        "dimension": len(ooc_unit),
        "ooc_centroid": [round(val, 6) for val in ooc_unit],
        "diegetic_centroid": [round(val, 6) for val in diegetic_unit] if diegetic_unit else [],
        "updated_at": now,
    }
    with store._lock:
        with store._transaction_sync():
            conn = store._conn
            if not _table_exists(conn, "schema_metadata"):
                raise HealthClinicError("缺少 schema_metadata 表，无法持久化语义原型向量")
            conn.execute(
                """
                INSERT INTO schema_metadata(key, value, updated_at)
                VALUES(?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (META_OOC_PROTOTYPE_METADATA_KEY, json_dumps(payload), now),
            )
    return payload


def _get_meta_evidence_cache(store: Any, service: Any = None) -> dict[tuple[str, int, str], list[float]]:
    for holder in (store, service):
        if holder is None:
            continue
        existing = getattr(holder, "_health_clinic_meta_evidence_cache", None)
        if isinstance(existing, dict):
            return existing
    if store is not None:
        fresh: dict[tuple[str, int, str], list[float]] = {}
        try:
            setattr(store, "_health_clinic_meta_evidence_cache", fresh)
            return fresh
        except Exception:
            return fresh
    return {}


def _meta_probe_thresholds(service: Any = None) -> tuple[float, float, float]:
    min_sim = DEFAULT_META_OOC_MIN_SIMILARITY
    min_delta = DEFAULT_META_OOC_MIN_DELTA
    no_ev_sim = DEFAULT_META_OOC_NO_EVIDENCE_SIMILARITY
    cfg = getattr(service, "config", None) if service is not None else None
    getter = getattr(cfg, "float", None)
    if callable(getter):
        try:
            min_sim = max(0.1, min(0.99, float(getter("health_clinic.meta_ooc_min_similarity", min_sim))))
            min_delta = max(0.01, min(0.95, float(getter("health_clinic.meta_ooc_min_delta", min_delta))))
            no_ev_sim = max(
                min_sim,
                min(0.99, float(getter("health_clinic.meta_ooc_no_evidence_similarity", no_ev_sim))),
            )
        except Exception:
            pass
    return min_sim, min_delta, no_ev_sim


def _inspect_meta_narrative_pollution(
    conn: sqlite3.Connection,
    *,
    service: Any = None,
    store: Any = None,
    embed_fn: Any = None,
    min_similarity: float | None = None,
    min_delta: float | None = None,
    no_evidence_similarity: float | None = None,
) -> dict[str, Any]:
    """Detect active summary memories with high Semantic Prototype Delta toward meta-OOC framing."""
    if not _table_exists(conn, "memories") or not _table_exists(conn, "memory_embeddings"):
        return {
            "prototype_ready": False,
            "provider_id": "",
            "dimension": 0,
            "scanned_count": 0,
            "pending_evidence": [],
            "flagged_rows": [],
        }

    prototype = _read_meta_ooc_prototype(conn, service=service)
    if prototype is None:
        return {
            "prototype_ready": False,
            "provider_id": "",
            "dimension": 0,
            "scanned_count": 0,
            "pending_evidence": [],
            "flagged_rows": [],
        }

    proto_provider = prototype["provider_id"]
    proto_dim = int(prototype["dimension"])
    ooc_centroid = prototype["ooc_centroid"]
    diegetic_centroid = prototype.get("diegetic_centroid") or []

    default_min_sim, default_min_delta, default_no_ev_sim = _meta_probe_thresholds(service)
    eff_min_sim = float(default_min_sim if min_similarity is None else min_similarity)
    eff_min_delta = float(default_min_delta if min_delta is None else min_delta)
    eff_no_ev_sim = float(
        default_no_ev_sim if no_evidence_similarity is None else no_evidence_similarity
    )

    sync_embed = embed_fn or (
        getattr(service, "_health_clinic_meta_embed_sync", None) if service is not None else None
    )
    evidence_cache = _get_meta_evidence_cache(store, service)

    sql = """
        SELECT m.rowid AS _rowid, m.id, m.memory_type, m.content, m.evidence, m.metadata,
               e.provider_id, e.dimension, e.vector
        FROM memories m
        JOIN memory_embeddings e ON e.memory_id = m.id
        WHERE m.lifecycle != 'archived'
          AND COALESCE(m.validity_status, 'active') NOT IN ('archived', 'deleted', 'superseded', 'quarantined')
          AND (m.memory_type = 'conversation_summary' OR m.reality_level = 'llm_summary')
          AND e.dimension = ?
    """
    params: list[Any] = [proto_dim]
    if proto_provider:
        sql += " AND e.provider_id = ?"
        params.append(proto_provider)
    sql += " ORDER BY m.rowid ASC"

    flagged_rows: list[dict[str, Any]] = []
    pending_evidence: list[dict[str, Any]] = []
    scanned_count = 0

    cursor = conn.execute(sql, tuple(params))
    while True:
        batch = cursor.fetchmany(200)
        if not batch:
            break
        for row in batch:
            scanned_count += 1
            v_summary = _decode_unit_embedding_vector(row["vector"], int(row["dimension"] or 0))
            if not v_summary or len(v_summary) != proto_dim:
                continue
            sim_summary = _cosine_similarity(v_summary, ooc_centroid)
            if sim_summary < eff_min_sim:
                continue

            mid = str(row["id"])
            row_provider = clean_text(row["provider_id"], 160)
            content_text = clean_text(row["content"], 600)
            evidence_text = clean_text(row["evidence"], 1200)
            sim_evidence: float | None = None
            delta: float | None = None

            if evidence_text:
                ev_hash = _evidence_text_hash(evidence_text)
                cache_key = (row_provider, proto_dim, ev_hash)
                v_evidence = evidence_cache.get(cache_key)
                if v_evidence is None and proto_provider != row_provider:
                    v_evidence = evidence_cache.get((proto_provider, proto_dim, ev_hash))
                if v_evidence is None and callable(sync_embed):
                    try:
                        raw_ev = sync_embed(evidence_text)
                        norm_ev = _l2_normalize_vector(raw_ev)
                        if len(norm_ev) == proto_dim:
                            v_evidence = norm_ev
                            evidence_cache[cache_key] = norm_ev
                    except Exception:
                        v_evidence = None
                if v_evidence is None:
                    pending_evidence.append(
                        {
                            "memory_id": mid,
                            "provider_id": row_provider,
                            "dimension": proto_dim,
                            "evidence_hash": ev_hash,
                            "evidence": evidence_text,
                            "sim_summary": round(sim_summary, 4),
                        }
                    )
                    continue
                sim_evidence = _cosine_similarity(v_evidence, ooc_centroid)
                delta = sim_summary - sim_evidence
                if delta < eff_min_delta:
                    continue
            else:
                if sim_summary < eff_no_ev_sim:
                    continue
                if diegetic_centroid:
                    sim_diegetic = _cosine_similarity(v_summary, diegetic_centroid)
                    delta = sim_summary - sim_diegetic
                    if delta < eff_min_delta:
                        continue
                else:
                    delta = sim_summary

            flagged_rows.append(
                {
                    "memory_id": mid,
                    "rowid": int(row["_rowid"]),
                    "memory_type": clean_text(row["memory_type"], 40),
                    "provider_id": row_provider,
                    "dimension": proto_dim,
                    "sim_summary": round(sim_summary, 4),
                    "sim_evidence": round(sim_evidence, 4) if sim_evidence is not None else None,
                    "delta": round(float(delta), 4),
                    "content_preview": clean_text(content_text, 120),
                    "evidence_preview": clean_text(evidence_text, 120),
                }
            )

    flagged_rows.sort(key=lambda item: (-float(item["delta"]), -float(item["sim_summary"]), item["memory_id"]))
    return {
        "prototype_ready": True,
        "provider_id": proto_provider,
        "dimension": proto_dim,
        "scanned_count": scanned_count,
        "pending_evidence": pending_evidence,
        "flagged_rows": flagged_rows,
    }


def _scan_meta_narrative_pollution(
    conn: sqlite3.Connection,
    *,
    service: Any = None,
    store: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = _inspect_meta_narrative_pollution(conn, service=service, store=store)
    flagged = raw["flagged_rows"]
    affected = len(flagged)

    samples: list[dict[str, Any]] = []
    for item in flagged[:MAX_SCAN_SAMPLES]:
        samples.append(
            {
                "label": item["memory_id"],
                "memory_id": item["memory_id"],
                "sim_summary": item["sim_summary"],
                "sim_evidence": item["sim_evidence"],
                "delta": item["delta"],
                "content_preview": item["content_preview"],
                "detail_zh": (
                    f"记忆 {item['memory_id']}（偏移度 {item['delta']:+.2f}）：{item['content_preview']}"
                ),
            }
        )

    healthy_msg = (
        f"已检查 {raw['scanned_count']} 条活跃记忆摘要，未发现跳出角色视角的出戏旧记忆。"
        if raw["prototype_ready"]
        else "当前尚无可比对的记忆摘要向量，暂未发现出戏旧记忆。"
    )
    probe = _build_probe_item(
        probe_id=PROBE_META_NARRATIVE_POLLUTION,
        title_zh="防出戏体检 · 出戏旧记忆扫描",
        description_zh=(
            "自动排查旧记忆里跳出角色视角、把日常相处写成剧本或设定的出戏摘要"
            "（不会误伤你主动聊设定或玩小剧场的正常记忆）；一键安全归档移出召回，完整保留原文随时可看。"
        ),
        action_hint_zh="安全归档：将出戏旧摘要移出日常召回，原文与对话记录 100% 完整保留，随时可核对或恢复。",
        healthy_summary_zh=healthy_msg,
        issue_summary_zh=(
            f"发现 {affected} 条旧记忆摘要存在跳出角色视角的出戏描述，继续参与召回可能影响聊天代入感，建议先预览后一键安全归档。"
        ),
        issue_severity="warn",
        affected_count=affected,
        sample_items=samples,
    )
    return probe, raw


# ---------------------------------------------------------------------------
# Probe 7: Person-Group Memory Links & Weight Freshness
# ---------------------------------------------------------------------------

def _inspect_person_links_and_weight_freshness(conn: sqlite3.Connection) -> dict[str, Any]:
    if not _table_exists(conn, "memories"):
        return {
            "table_missing": False,
            "backfill_done": True,
            "backfill_incomplete": False,
            "active_memories": 0,
            "unlinked_user_count": 0,
            "unlinked_group_count": 0,
            "missing_weight_people": [],
            "stale_weight_people": [],
            "unlinked_samples": [],
            "manual_weights_preserved": 0,
        }

    active_memories = int(
        conn.execute(
            """
            SELECT COUNT(*) FROM memories
            WHERE lifecycle != 'archived'
              AND COALESCE(validity_status, 'active') NOT IN
                  ('archived', 'deleted', 'superseded', 'quarantined')
            """
        ).fetchone()[0]
        or 0
    )
    has_mpl = _table_exists(conn, "memory_person_links")
    has_sup = _table_exists(conn, "memory_person_link_suppressions")
    has_weights = _table_exists(conn, "person_weights")

    marker_value = ""
    marker_updated_at = ""
    if _table_exists(conn, "schema_metadata"):
        row = conn.execute(
            "SELECT value, updated_at FROM schema_metadata WHERE key = 'memory_person_links_backfill_v1'"
        ).fetchone()
        if row is not None:
            marker_value = clean_text(row["value"], 240)
            marker_updated_at = clean_text(row["updated_at"], 80)
    backfill_done = marker_value == "v1"
    backfill_incomplete = (not backfill_done) and active_memories > 0

    manual_preserved = 0
    if has_weights:
        manual_row = conn.execute(
            """
            SELECT COUNT(*) FROM person_weights
            WHERE LOWER(COALESCE(NULLIF(TRIM(source), ''), 'auto')) = 'user'
               OR COALESCE(correction, 0) != 0
            """
        ).fetchone()
        manual_preserved = int(manual_row[0] or 0) if manual_row else 0

    if not has_mpl:
        return {
            "table_missing": True,
            "backfill_done": False,
            "backfill_incomplete": active_memories > 0,
            "active_memories": active_memories,
            "unlinked_user_count": 0,
            "unlinked_group_count": 0,
            "missing_weight_people": [],
            "stale_weight_people": [],
            "unlinked_samples": [],
            "manual_weights_preserved": manual_preserved,
        }

    sup_user_clause = (
        "AND NOT EXISTS (SELECT 1 FROM memory_person_link_suppressions s "
        "WHERE s.memory_id = m.id AND s.user_id = m.subject_id)"
        if has_sup
        else ""
    )
    sup_group_clause = (
        "AND NOT EXISTS (SELECT 1 FROM memory_person_link_suppressions s WHERE s.memory_id = m.id)"
        if has_sup
        else ""
    )
    unlinked_user_count = int(
        conn.execute(
            f"""
            SELECT COUNT(*) FROM memories m
            WHERE m.subject_kind = 'user'
              AND TRIM(COALESCE(m.subject_id, '')) NOT IN ('', 'self', 'unknown')
              AND m.lifecycle != 'archived'
              AND COALESCE(m.validity_status, 'active') NOT IN
                  ('archived', 'deleted', 'superseded', 'quarantined')
              AND NOT EXISTS (
                  SELECT 1 FROM memory_person_links mpl
                  WHERE mpl.memory_id = m.id AND mpl.link_role = 'subject'
              )
              {sup_user_clause}
            """
        ).fetchone()[0]
        or 0
    )

    group_time_clause = ""
    group_params: list[Any] = []
    if backfill_done and marker_updated_at:
        group_time_clause = "AND COALESCE(NULLIF(m.updated_at, ''), m.created_at) > ?"
        group_params.append(marker_updated_at)
    unlinked_group_count = int(
        conn.execute(
            f"""
            SELECT COUNT(*) FROM memories m
            WHERE m.scope = 'group'
              AND m.memory_type = 'conversation_summary'
              AND m.lifecycle != 'archived'
              AND COALESCE(m.validity_status, 'active') NOT IN
                  ('archived', 'deleted', 'superseded', 'quarantined')
              AND NOT EXISTS (
                  SELECT 1 FROM memory_person_links mpl
                  WHERE mpl.memory_id = m.id
              )
              {sup_group_clause}
              {group_time_clause}
            """,
            group_params,
        ).fetchone()[0]
        or 0
    )

    unlinked_samples: list[dict[str, Any]] = []
    if unlinked_group_count > 0:
        for row in conn.execute(
            f"""
            SELECT m.id, m.group_id, m.occurred_at, m.created_at
            FROM memories m
            WHERE m.scope = 'group'
              AND m.memory_type = 'conversation_summary'
              AND m.lifecycle != 'archived'
              AND COALESCE(m.validity_status, 'active') NOT IN
                  ('archived', 'deleted', 'superseded', 'quarantined')
              AND NOT EXISTS (
                  SELECT 1 FROM memory_person_links mpl
                  WHERE mpl.memory_id = m.id
              )
              {sup_group_clause}
              {group_time_clause}
            ORDER BY COALESCE(NULLIF(m.occurred_at, ''), m.created_at) DESC
            LIMIT 12
            """,
            group_params,
        ).fetchall():
            unlinked_samples.append(
                {
                    "kind": "unlinked_group_summary",
                    "memory_id": clean_text(row["id"], 120),
                    "group_id": clean_text(row["group_id"], 120),
                    "occurred_at": clean_text(row["occurred_at"] or row["created_at"], 40),
                    "detail_zh": f"群聊摘要 {clean_text(row['id'], 40)} 尚未建立人物关联链接。",
                }
            )
    if unlinked_user_count > 0 and len(unlinked_samples) < 16:
        for row in conn.execute(
            f"""
            SELECT m.id, m.subject_id, m.occurred_at, m.created_at
            FROM memories m
            WHERE m.subject_kind = 'user'
              AND TRIM(COALESCE(m.subject_id, '')) NOT IN ('', 'self', 'unknown')
              AND m.lifecycle != 'archived'
              AND COALESCE(m.validity_status, 'active') NOT IN
                  ('archived', 'deleted', 'superseded', 'quarantined')
              AND NOT EXISTS (
                  SELECT 1 FROM memory_person_links mpl
                  WHERE mpl.memory_id = m.id AND mpl.link_role = 'subject'
              )
              {sup_user_clause}
            ORDER BY COALESCE(NULLIF(m.occurred_at, ''), m.created_at) DESC
            LIMIT 12
            """
        ).fetchall():
            unlinked_samples.append(
                {
                    "kind": "unlinked_user_memory",
                    "memory_id": clean_text(row["id"], 120),
                    "user_id": clean_text(row["subject_id"], 120),
                    "occurred_at": clean_text(row["occurred_at"] or row["created_at"], 40),
                    "detail_zh": f"用户 {clean_text(row['subject_id'], 40)} 的个人记忆 {clean_text(row['id'], 40)} 尚未同步至关联表。",
                }
            )

    missing_weight_people: list[dict[str, Any]] = []
    stale_weight_people: list[dict[str, Any]] = []
    if has_weights:
        from .scope_envelope import normalize_platform_family

        active_people = conn.execute(
            """
            SELECT mpl.bot_id, mpl.platform, mpl.user_id,
                   COUNT(DISTINCT mpl.memory_id) AS linked_memories,
                   MAX(mpl.occurred_at) AS latest_occurred_at
            FROM memory_person_links mpl
            JOIN memories m ON m.id = mpl.memory_id
            WHERE mpl.user_id != ''
              AND m.lifecycle != 'archived'
              AND COALESCE(m.validity_status, 'active') NOT IN
                  ('archived', 'deleted', 'superseded', 'quarantined')
            GROUP BY mpl.bot_id, mpl.platform, mpl.user_id
            """
        ).fetchall()
        pw_map: dict[tuple[str, str, str], dict[str, Any]] = {}
        for pw_row in conn.execute(
            "SELECT bot_id, platform, user_id, source, correction, updated_at FROM person_weights"
        ).fetchall():
            row_dict = dict(pw_row)
            key = (
                clean_text(row_dict.get("bot_id"), 120),
                normalize_platform_family(clean_text(row_dict.get("platform"), 40)),
                clean_text(row_dict.get("user_id"), 120),
            )
            prev = pw_map.get(key)
            if prev is None:
                pw_map[key] = row_dict
                continue
            prev_manual = (clean_text(prev.get("source"), 40).lower() == "user") or (int(prev.get("correction") or 0) != 0)
            curr_manual = (clean_text(row_dict.get("source"), 40).lower() == "user") or (int(row_dict.get("correction") or 0) != 0)
            if curr_manual and not prev_manual:
                pw_map[key] = row_dict
            elif curr_manual == prev_manual and clean_text(row_dict.get("updated_at"), 80) > clean_text(prev.get("updated_at"), 80):
                pw_map[key] = row_dict

        coalesced_active: dict[tuple[str, str, str], tuple[int, str]] = {}
        for row in active_people:
            key = (
                clean_text(row["bot_id"], 120),
                normalize_platform_family(clean_text(row["platform"], 40)),
                clean_text(row["user_id"], 120),
            )
            latest_occ = clean_text(row["latest_occurred_at"], 80)
            linked_cnt = int(row["linked_memories"] or 0)
            prev_cnt, prev_occ = coalesced_active.get(key, (0, ""))
            coalesced_active[key] = (
                prev_cnt + linked_cnt,
                max(prev_occ, latest_occ) if (prev_occ or latest_occ) else "",
            )

        for key, (linked_cnt, latest_occ) in coalesced_active.items():
            existing = pw_map.get(key)
            if existing is None and key[1]:
                existing = pw_map.get((key[0], "", key[2]))
            if existing is None:
                missing_weight_people.append(
                    {
                        "kind": "missing_person_weight",
                        "bot_id": key[0],
                        "platform": key[1],
                        "user_id": key[2],
                        "linked_memories": linked_cnt,
                        "latest_occurred_at": latest_occ,
                        "detail_zh": f"人物 {key[2]} 已有 {linked_cnt} 条关联记忆，但尚未建立 person_weights 档案。",
                    }
                )
            else:
                src = clean_text(existing.get("source"), 40).lower() or "auto"
                corr = int(existing.get("correction") or 0)
                if src == "user" or corr != 0:
                    continue
                pw_updated = clean_text(existing.get("updated_at"), 80)
                if latest_occ and pw_updated and latest_occ > pw_updated:
                    stale_weight_people.append(
                        {
                            "kind": "stale_person_weight",
                            "bot_id": key[0],
                            "platform": key[1],
                            "user_id": key[2],
                            "linked_memories": linked_cnt,
                            "latest_occurred_at": latest_occ,
                            "weight_updated_at": pw_updated,
                            "detail_zh": (
                                f"人物 {key[2]} 最近互动在 {latest_occ[:10]}，但自动分量仍停留在 {pw_updated[:10]}。"
                            ),
                        }
                    )

    missing_weight_people.sort(key=lambda item: item["latest_occurred_at"], reverse=True)
    stale_weight_people.sort(key=lambda item: item["latest_occurred_at"], reverse=True)
    return {
        "table_missing": False,
        "backfill_done": backfill_done,
        "backfill_incomplete": backfill_incomplete,
        "active_memories": active_memories,
        "unlinked_user_count": unlinked_user_count,
        "unlinked_group_count": unlinked_group_count,
        "missing_weight_people": missing_weight_people,
        "stale_weight_people": stale_weight_people,
        "unlinked_samples": unlinked_samples,
        "manual_weights_preserved": manual_preserved,
    }


def _scan_person_links_and_weight_freshness(
    conn: sqlite3.Connection,
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = _inspect_person_links_and_weight_freshness(conn)
    unlinked_total = raw["unlinked_user_count"] + raw["unlinked_group_count"]
    missing_w = len(raw["missing_weight_people"])
    stale_w = len(raw["stale_weight_people"])
    affected = unlinked_total + missing_w + stale_w
    if raw["table_missing"]:
        affected = max(1, raw["active_memories"])
    elif raw["backfill_incomplete"] and affected == 0:
        affected = 1

    samples: list[dict[str, Any]] = []
    for item in raw["unlinked_samples"][:4]:
        samples.append(
            {
                "label": item.get("group_id") or item.get("user_id") or item.get("memory_id", ""),
                "kind": item["kind"],
                "detail_zh": item["detail_zh"],
            }
        )
    for item in raw["missing_weight_people"][: max(0, MAX_SCAN_SAMPLES - len(samples))]:
        samples.append(
            {
                "label": item["user_id"],
                "kind": item["kind"],
                "detail_zh": item["detail_zh"],
            }
        )
    for item in raw["stale_weight_people"][: max(0, MAX_SCAN_SAMPLES - len(samples))]:
        samples.append(
            {
                "label": item["user_id"],
                "kind": item["kind"],
                "detail_zh": item["detail_zh"],
            }
        )

    parts: list[str] = []
    if raw["table_missing"]:
        parts.append("缺少 memory_person_links 关联表")
    elif raw["backfill_incomplete"]:
        parts.append("尚未完成历史群聊人物关联回溯（memory_person_links_backfill_v1）")
    if raw["unlinked_group_count"] > 0:
        parts.append(f"{raw['unlinked_group_count']} 条活跃群聊摘要未关联人物")
    if raw["unlinked_user_count"] > 0:
        parts.append(f"{raw['unlinked_user_count']} 条个人记忆未同步至关联表")
    if missing_w > 0:
        parts.append(f"{missing_w} 位活跃人物尚未建档进入 person_weights")
    if stale_w > 0:
        parts.append(f"{stale_w} 位人物的自动分量落后于最新互动时间")

    issue_summary = "发现 " + "、".join(parts) + "。" if parts else "人物记忆关联与分量新鲜度异常。"
    severity = "high" if (raw["table_missing"] or raw["unlinked_group_count"] > 0 or missing_w > 0) else "warn"
    probe = _build_probe_item(
        probe_id=PROBE_PERSON_LINKS_AND_WEIGHT_FRESHNESS,
        title_zh="人物-群聊记忆关联与分量新鲜度",
        description_zh="检查 memory_person_links 历史回溯是否完备、群聊摘要与个人记忆是否已建立索引关联，以及 person_weights 自动分量是否最新。",
        action_hint_zh="执行零 Token 幂等回溯 memory_person_links_backfill_v1 并刷新缺失/过期自动分量，严格保留所有人工分量设定（source='user' 或 correction!=0）。",
        healthy_summary_zh="人物与群聊记忆关联索引完备，人物分量新鲜度正常。",
        issue_summary_zh=issue_summary,
        issue_severity=severity,
        affected_count=affected,
        sample_items=samples,
    )
    return probe, raw


def _apply_meta_narrative_pollution_sync(
    store: Any,
    *,
    service: Any = None,
    rewrite_fn: Any = None,
) -> dict[str, Any]:
    with store._lock:
        with store._transaction_sync():
            conn = store._conn
            raw = _inspect_meta_narrative_pollution(conn, service=service, store=store)
            flagged = raw["flagged_rows"]
            if not flagged:
                return {
                    "affected": 0,
                    "already_healthy": True,
                    "details": {
                        "archived_count": 0,
                        "rewritten_count": 0,
                        "fts_removed": 0,
                        "memory_ids": [],
                    },
                }

            now = utc_now()
            archived_ids: list[str] = []
            archived_rowids: list[int] = []
            rewritten_ids: list[str] = []
            has_fts = _table_exists(conn, "memory_fts")

            for item in flagged:
                mid = item["memory_id"]
                rid = int(item["rowid"])
                row = conn.execute(
                    "SELECT rowid AS _fts_rowid, * FROM memories WHERE id = ?",
                    (mid,),
                ).fetchone()
                if row is None:
                    continue
                meta = json_loads(row["metadata"], {})
                if not isinstance(meta, dict):
                    meta = {}
                audit_info = {
                    "probe_id": PROBE_META_NARRATIVE_POLLUTION,
                    "sim_summary": item["sim_summary"],
                    "sim_evidence": item["sim_evidence"],
                    "delta": item["delta"],
                    "processed_at": now,
                }
                rewritten_text = ""
                if callable(rewrite_fn):
                    try:
                        candidate_rewrite = rewrite_fn(dict(row), dict(item))
                        rewritten_text = clean_text(candidate_rewrite, 1200)
                    except Exception:
                        rewritten_text = ""
                if rewritten_text:
                    meta["health_clinic_meta_ooc_audit"] = {**audit_info, "action": "rewritten"}
                    meta["health_clinic_original_content_preview"] = clean_text(row["content"], 400)
                    meta["persona_summary"] = rewritten_text
                    conn.execute(
                        "UPDATE memories SET content = ?, metadata = ?, updated_at = ? WHERE id = ?",
                        (rewritten_text, json_dumps(meta), now, mid),
                    )
                    if has_fts:
                        updated_row = conn.execute(
                            "SELECT rowid AS _fts_rowid, * FROM memories WHERE id = ?",
                            (mid,),
                        ).fetchone()
                        if updated_row is not None:
                            conn.execute("DELETE FROM memory_fts WHERE rowid = ?", (rid,))
                            conn.execute(
                                "INSERT INTO memory_fts(rowid, search_text) VALUES(?, ?)",
                                (rid, store._memory_fts_text(updated_row)),
                            )
                    rewritten_ids.append(mid)
                else:
                    meta["health_clinic_archived_reason"] = PROBE_META_NARRATIVE_POLLUTION
                    meta["health_clinic_meta_ooc_audit"] = {**audit_info, "action": "archived"}
                    conn.execute(
                        """
                        UPDATE memories
                        SET lifecycle = 'archived',
                            validity_status = 'archived',
                            metadata = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (json_dumps(meta), now, mid),
                    )
                    archived_ids.append(mid)
                    archived_rowids.append(rid)

            fts_removed = 0
            if archived_rowids and has_fts:
                for chunk in _chunked(archived_rowids):
                    marks = ",".join("?" for _ in chunk)
                    cur = conn.execute(
                        f"DELETE FROM memory_fts WHERE rowid IN ({marks})",
                        tuple(chunk),
                    )
                    fts_removed += max(0, int(cur.rowcount or 0))

            _clear_store_clinic_caches(store)
            affected = len(archived_ids) + len(rewritten_ids)
            return {
                "affected": affected,
                "already_healthy": affected == 0,
                "details": {
                    "archived_count": len(archived_ids),
                    "rewritten_count": len(rewritten_ids),
                    "fts_removed": fts_removed,
                    "memory_ids": [*archived_ids, *rewritten_ids],
                },
            }


async def _resolve_clinic_embedder(
    store: Any,
    service: Any = None,
    *,
    embed_fn: Any = None,
    provider_id: str = "",
) -> tuple[Any | None, str]:
    """Resolve an async text-embedding callable and provider_id without touching any paid LLM."""
    if callable(embed_fn):
        async def _call_custom(text: str) -> list[float]:
            res = embed_fn(text)
            if inspect.isawaitable(res):
                res = await res
            return list(res or [])
        return _call_custom, clean_text(provider_id, 160)

    if service is None:
        return None, ""
    embed_with_provider = getattr(service, "_embed_text_with_provider", None)
    if not callable(embed_with_provider):
        return None, ""

    target_pid = clean_text(provider_id, 160) or _configured_embedding_provider(service)
    if not target_pid and store is not None:
        try:
            with store._read_conn_sync() as conn:
                fp = _read_active_fingerprint(conn)
                if fp is not None and fp.provider_id:
                    target_pid = fp.provider_id
        except Exception:
            target_pid = ""

    provider = None
    resolved_pid = target_pid
    by_id = getattr(service, "_embedding_provider_by_id", None)
    if target_pid and callable(by_id):
        try:
            provider = await by_id(target_pid)
        except Exception:
            provider = None
    if provider is None:
        first_fn = getattr(service, "_first_embedding_provider", None)
        if callable(first_fn):
            try:
                provider, resolved_pid = await first_fn()
            except Exception:
                provider = None
    if provider is None:
        return None, ""

    async def _call_service(text: str) -> list[float]:
        return list(
            await embed_with_provider(
                provider,
                text,
                provider_id=resolved_pid,
                usage_task="health_clinic_meta_probe",
            )
            or []
        )

    return _call_service, clean_text(resolved_pid, 160)


async def warm_meta_ooc_prototype(
    store: Any,
    service: Any = None,
    *,
    embed_fn: Any = None,
    provider_id: str = "",
    force: bool = False,
) -> dict[str, Any] | None:
    """Compute and cache the local meta-OOC & diegetic prototype centroids in ``schema_metadata``."""
    embedder, resolved_pid = await _resolve_clinic_embedder(
        store, service=service, embed_fn=embed_fn, provider_id=provider_id
    )
    if embedder is None:
        return None

    if not force:
        with store._read_conn_sync() as conn:
            existing = _read_meta_ooc_prototype(conn, service=service)
            if existing is not None and (
                not resolved_pid or existing["provider_id"] == resolved_pid
            ):
                return existing

    ooc_vecs = [await embedder(anchor) for anchor in META_OOC_PROTOTYPE_ANCHORS]
    diegetic_vecs = [await embedder(anchor) for anchor in DIEGETIC_PROTOTYPE_ANCHORS]
    ooc_centroid = _compute_unit_centroid(ooc_vecs)
    diegetic_centroid = _compute_unit_centroid(diegetic_vecs)
    if not ooc_centroid:
        return None
    return await _run_store_op(
        store,
        save_meta_ooc_prototype_sync,
        store,
        ooc_centroid=ooc_centroid,
        provider_id=resolved_pid,
        diegetic_centroid=diegetic_centroid or None,
    )


async def prepare_meta_narrative_probe_vectors(
    store: Any,
    service: Any = None,
    *,
    embed_fn: Any = None,
    provider_id: str = "",
    max_evidence_embeds: int = 32,
) -> dict[str, Any]:
    """Warm meta-OOC prototype centroid and embed evidence ONLY for high-similarity candidates."""
    prototype = await warm_meta_ooc_prototype(
        store, service=service, embed_fn=embed_fn, provider_id=provider_id
    )
    if prototype is None:
        return {"prototype_ready": False, "evidence_embedded": 0}

    with store._read_conn_sync() as conn:
        raw = _inspect_meta_narrative_pollution(conn, service=service, store=store)
    pending = raw.get("pending_evidence") or []
    if not pending:
        return {"prototype_ready": True, "evidence_embedded": 0}

    embedder, _resolved_pid = await _resolve_clinic_embedder(
        store, service=service, embed_fn=embed_fn, provider_id=prototype.get("provider_id", "")
    )
    if embedder is None:
        return {"prototype_ready": True, "evidence_embedded": 0}

    cache = _get_meta_evidence_cache(store, service)
    embedded_count = 0
    for item in pending[: max(1, int(max_evidence_embeds))]:
        key = (item["provider_id"], int(item["dimension"]), item["evidence_hash"])
        if key in cache:
            continue
        try:
            vec = _l2_normalize_vector(await embedder(item["evidence"]))
        except Exception:
            continue
        if len(vec) == int(item["dimension"]):
            cache[key] = vec
            embedded_count += 1
    return {"prototype_ready": True, "evidence_embedded": embedded_count}


def _apply_person_links_and_weight_freshness_sync(store: Any) -> dict[str, Any]:
    with store._read_conn_sync() as conn:
        pre = _inspect_person_links_and_weight_freshness(conn)
    needs_backfill = bool(
        pre["table_missing"]
        or pre["backfill_incomplete"]
        or pre["unlinked_user_count"] > 0
        or pre["unlinked_group_count"] > 0
    )
    needs_weights = bool(
        needs_backfill
        or pre["missing_weight_people"]
        or pre["stale_weight_people"]
    )
    if not needs_backfill and not needs_weights:
        return {
            "affected": 0,
            "already_healthy": True,
            "details": {
                "links_written": 0,
                "weights_refreshed": 0,
                "manual_weights_preserved": pre["manual_weights_preserved"],
            },
        }

    backfill_res: dict[str, Any] = {}
    if needs_backfill:
        backfill_res = store.backfill_memory_person_links_sync(
            force=True,
            refresh_weights=False,
        )

    weights_refreshed = 0
    if needs_weights:
        weights_refreshed = int(store._refresh_person_weights_sync(4000, 0) or 0)

    links_written = int(backfill_res.get("links_written") or 0)
    group_linked = int(backfill_res.get("group_summaries_linked") or 0)
    affected = max(links_written + weights_refreshed, 1 if (needs_backfill or needs_weights) else 0)
    return {
        "affected": affected,
        "already_healthy": False,
        "details": {
            "memories_scanned": int(backfill_res.get("memories_scanned") or 0),
            "group_summaries_scanned": int(backfill_res.get("group_summaries_scanned") or 0),
            "group_summaries_linked": group_linked,
            "links_written": links_written,
            "weights_refreshed": weights_refreshed,
            "manual_weights_preserved": int(
                backfill_res.get("manual_weights_preserved", pre["manual_weights_preserved"])
            ),
        },
    }


# ---------------------------------------------------------------------------
# Public Read-Only Scan & Dry-Run Preview
# ---------------------------------------------------------------------------

def run_health_clinic_scan_sync(store: Any, *, service: Any = None) -> dict[str, Any]:
    """Execute all read-only health clinic probes on a non-blocking read connection."""
    started = time.perf_counter()
    with store._read_conn_sync() as conn:
        p1, _ = _scan_onebot_platform_alias_conflict(conn, service=service)
        p2, _ = _scan_legacy_partial_edge_index(conn)
        p3, _ = _scan_empty_text_fts_drift(store, conn)
        p4, _ = _scan_embedding_fingerprint_mismatch(conn, service=service, store=store)
        p5, _ = _scan_ghost_person_weight_rows(conn)
        p6, _ = _scan_meta_narrative_pollution(conn, service=service, store=store)
        p7, _ = _scan_person_links_and_weight_freshness(conn)
        p8, _ = scan_legacy_tool_availability_claims(conn, service=service, store=store)
    probes = [p1, p2, p3, p4, p5, p6, p7, p8]
    duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
    issue_count = sum(1 for item in probes if not item["healthy"])
    healthy_count = len(probes) - issue_count
    total_affected = sum(int(item["affected_count"] or 0) for item in probes)
    return {
        "ok": True,
        "scanned_at": utc_now(),
        "duration_ms": duration_ms,
        "overall_status": "healthy" if issue_count == 0 else "needs_attention",
        "healthy_count": healthy_count,
        "issue_count": issue_count,
        "total_probes": len(probes),
        "total_affected": total_affected,
        "probes": probes,
    }


def preview_health_clinic_fix_sync(
    store: Any,
    probe_id: str,
    *,
    service: Any = None,
) -> dict[str, Any]:
    """Pure read-only dry-run preview describing exactly what repair would touch."""
    normalized = _normalize_probe_id(probe_id)
    backup_plan_zh = (
        "正式执行修复前会先自动创建并校验一份完整的 SQLite 冷备份；"
        "若备份失败将立即中止操作，确保零数据写入。"
    )
    with store._read_conn_sync() as conn:
        if normalized == PROBE_ONEBOT_ALIAS_CONFLICT:
            probe, raw = _scan_onebot_platform_alias_conflict(conn, service=service)
            sessions = raw["sessions"]
            affected_items = [
                {
                    "session_id": item["session_id"],
                    "scope": item["scope"],
                    "label": item["label"],
                    "conflict_kinds": item["conflict_kinds"],
                    "observed_platforms": item["observed_platforms"],
                    "canonical_platform": item["canonical_platform"],
                    "observed_bots": item["observed_bots"],
                    "canonical_bot": item["canonical_bot"],
                    "timeline_rows_to_update": item["timeline_rows_to_update"],
                    "bot_rows_to_update": item["bot_rows_to_update"],
                    "cron_rows_to_discard": item["cron_rows_to_discard"],
                    "multi_bot_split_batches": item["multi_bot_split_batches"],
                    "batches_to_update": item["batches_to_update"],
                    "detail_zh": f"{item['label']}：{_describe_probe1_session_detail(item)}",
                }
                for item in sessions[:MAX_PREVIEW_ITEMS]
            ]
            n_rows = int(raw.get("timeline_row_update_count", 0))
            n_bot_rows = int(raw.get("timeline_bot_update_count", 0))
            n_cron = int(raw.get("timeline_cron_discard_count", 0))
            n_splits = int(raw.get("multi_bot_split_count", 0))
            n_batches = int(raw.get("batch_update_count", 0))
            n_proactive = sum(item["qq_proactive_memories"] for item in sessions)
            n_shared = sum(item["qq_shared_experiences"] for item in sessions)
            n_events = sum(item["qq_companion_events"] for item in sessions)
            n_alias_memories = sum(item.get("companion_alias_memories", 0) for item in sessions)
            n_alias_events = sum(item.get("companion_alias_events", 0) for item in sessions)
            planned: list[str] = []
            if n_proactive or n_shared:
                planned.append(
                    f"按同一 QQ 私聊的聊天归属修复 {n_proactive} 条主动消息、"
                    f"{n_shared} 条共同经历和 {n_events} 条关联时间线，保留原始陪伴 Bot 标识。"
                )
            if n_alias_memories:
                planned.append(
                    f"按陪伴 Bot 标识映射或实例原生聊天归属修复 {n_alias_memories} 条历史陪伴记忆"
                    + (f"及 {n_alias_events} 条关联时间线" if n_alias_events else "")
                    + "，同步规范平台与检索索引，并保留原始陪伴 Bot 标识。"
                )
            if n_rows:
                planned.append(
                    f"将 {len(sessions)} 个冲突会话中的 {n_rows} 条时间线 metadata.platform 按各会话 UMO 主平台规范统一。"
                )
            if n_bot_rows or n_cron:
                planned.append(
                    f"无损清理 {n_bot_rows + n_cron} 条合成/空 bot_id 污染行（其中定时任务模板行仅做逻辑排除不物理删除，其余归正至会话唯一真实 bot_id）。"
                )
            if n_splits:
                planned.append(
                    f"对多真实 Bot 混窗会话按 bot_id 拆分为 {n_splits} 个独立待总结批次，绝不跨号合并（若确属同人换号可使用维护页『主人重绑』迁移）。"
                )
            if n_batches:
                planned.append(
                    f"同步规范 {n_batches} 个活跃摘要批次并解除因 platform_conflict / bot_conflict 卡住的重试/隔离状态。"
                )
            if not planned:
                planned = (
                    ["解除历史冲突失败记录并保留所有原始聊天内容不变。"]
                    if sessions
                    else ["当前无平台别名或机器人标识冲突，无需修改任何数据。"]
                )
            else:
                planned.append("保留所有原始聊天内容与其他元数据字段不变。")
            counts = {
                "sessions": len(sessions),
                "qq_proactive_memories": n_proactive,
                "qq_shared_experiences": n_shared,
                "qq_companion_events": n_events,
                "companion_alias_memories": n_alias_memories,
                "companion_alias_events": n_alias_events,
                "timeline_rows": n_rows,
                "bot_rows": n_bot_rows,
                "cron_discards": n_cron,
                "multi_bot_splits": n_splits,
                "batches": n_batches,
            }
        elif normalized == PROBE_LEGACY_PARTIAL_EDGE_INDEX:
            probe, raw = _scan_legacy_partial_edge_index(conn, include_edge_count=True)
            affected_items = (
                [
                    {
                        "index_name": "idx_knowledge_edges_source_memory",
                        "issue": raw["issue"],
                        "current_sql": raw["index_sql"],
                        "target_sql": "CREATE INDEX IF NOT EXISTS idx_knowledge_edges_source_memory ON knowledge_edges(source_memory_id)",
                        "edge_count": raw["edge_count"],
                        "detail_zh": (
                            f"重建索引 idx_knowledge_edges_source_memory（表内共 {raw['edge_count']} 条图谱边），移除旧版 WHERE 局部条件。"
                        ),
                    }
                ]
                if raw["issue"]
                else []
            )
            planned = (
                [
                    "删除旧版局部索引 idx_knowledge_edges_source_memory（若存在）。",
                    "按全量字段 knowledge_edges(source_memory_id) 重建标准 B-Tree 索引，不增删任何图谱数据。",
                ]
                if raw["issue"]
                else ["索引已为全量形态，无需修改。"]
            )
            counts = {"indexes": 1 if raw["issue"] else 0, "edge_count": raw["edge_count"]}
        elif normalized == PROBE_EMPTY_TEXT_FTS_DRIFT:
            probe, raw = _scan_empty_text_fts_drift(store, conn)
            affected_items = []
            for item in raw["empty_memories"][:25]:
                affected_items.append(
                    {
                        "kind": "empty_memory",
                        "memory_id": item["memory_id"],
                        "rowid": item["rowid"],
                        "memory_type": item["memory_type"],
                        "detail_zh": f"清理空内容/纯符号记忆 {item['memory_id']}（类型 {item['memory_type'] or '未分类'}）及其关联残留索引。",
                    }
                )
            for item in raw["missing_fts_rows"][:15]:
                affected_items.append(
                    {
                        "kind": "missing_fts",
                        "memory_id": item["memory_id"],
                        "rowid": item["rowid"],
                        "detail_zh": f"为记忆 {item['memory_id']}（rowid={item['rowid']}）补建 memory_fts 全文索引行。",
                    }
                )
            for rid in raw["orphan_fts_rowids"][:10]:
                affected_items.append(
                    {
                        "kind": "orphan_fts",
                        "rowid": rid,
                        "detail_zh": f"清理 memory_fts 中无主残留 rowid={rid}。",
                    }
                )
            if raw["fts_table_missing"]:
                affected_items.insert(
                    0,
                    {
                        "kind": "fts_table_missing",
                        "detail_zh": "重建 memory_fts 虚拟表并按主表 rowid 完整回填。",
                    },
                )
            planned = []
            if raw["empty_memories"]:
                planned.append(
                    f"清理 {len(raw['empty_memories'])} 条空内容/纯符号记忆（不触碰含有效正文的正常记忆与占位归档引用）。"
                )
            if raw["fts_table_missing"]:
                planned.append("重建 memory_fts 全文索引虚拟表并写入 schema_metadata 版本标记。")
            if raw["orphan_fts_rowids"]:
                planned.append(f"清理 {len(raw['orphan_fts_rowids'])} 条主表已不存在的悬空 memory_fts 行。")
            if raw["missing_fts_rows"] or raw["fts_table_missing"]:
                planned.append("按主表 rowid 补齐缺失的 memory_fts 行，使冷启动计数 100% 对齐。")
            if not planned:
                planned.append("全文索引与记忆表已完全一致，无需修改。")
            counts = {
                "empty_memories": len(raw["empty_memories"]),
                "missing_fts_rows": len(raw["missing_fts_rows"]),
                "orphan_fts_rowids": len(raw["orphan_fts_rowids"]),
                "fts_table_missing": bool(raw["fts_table_missing"]),
                "recallable_count": raw["recallable_count"],
                "fts_count": raw["fts_count"],
            }
        elif normalized == PROBE_EMBEDDING_FINGERPRINT_MISMATCH:
            probe, raw = _scan_embedding_fingerprint_mismatch(conn, service=service, store=store)
            affected_items = []
            for item in raw["invalid_rows"][:25]:
                affected_items.append(
                    {
                        "kind": "invalid_vector",
                        "memory_id": item["memory_id"],
                        "provider_id": item["provider_id"],
                        "dimension": item["dimension"],
                        "reason": item["reason"],
                        "detail_zh": f"清理异常向量 {item['memory_id']}（提供方 {item['provider_id'] or '未标记'}，原因：{item['reason']}）。",
                    }
                )
            for item in raw["conflicting_rows"][:25]:
                affected_items.append(
                    {
                        "kind": "conflicting_vector",
                        "memory_id": item["memory_id"],
                        "provider_id": item["provider_id"],
                        "dimension": item["dimension"],
                        "reason": item["reason"],
                        "detail_zh": f"清理指纹冲突向量 {item['memory_id']}（提供方 {item['provider_id'] or '未标记'}，{item['dimension']}D）。",
                    }
                )
            if raw["stale_stored_fp"]:
                fp = raw["stored_fp"]
                affected_items.append(
                    {
                        "kind": "stale_fingerprint",
                        "detail_zh": f"重置过期的活跃向量指纹（原记录：{fp.provider_id}/{fp.dim}D），允许按当前模型安全重建。",
                    }
                )
            planned = []
            if raw["invalid_rows"]:
                planned.append(f"清理 {len(raw['invalid_rows'])} 条非有限（NaN/Inf）、全零或损坏向量行。")
            if raw["conflicting_rows"]:
                planned.append(f"清理 {len(raw['conflicting_rows'])} 条模型或维度指纹冲突的旧向量行。")
            if raw["stale_stored_fp"]:
                planned.append("清除 schema_metadata 中过期的 active_embedding_fingerprint 记录。")
            if planned:
                planned.append("写入可安全重建标记并刷新内存向量缓存，记忆正文 100% 保留。")
            else:
                planned.append("向量表与指纹完全一致，无需修改。")
            counts = {
                "invalid_vectors": len(raw["invalid_rows"]),
                "conflicting_vectors": len(raw["conflicting_rows"]),
                "stale_stored_fp": bool(raw["stale_stored_fp"]),
                "total_vectors": raw["total_rows"],
                "groups": raw["group_summary"],
            }
        elif normalized == PROBE_GHOST_PERSON_WEIGHT_ROWS:
            probe, raw = _scan_ghost_person_weight_rows(conn)
            ghosts = raw["ghost_rows"]
            affected_items = [
                {
                    "bot_id": item["bot_id"],
                    "platform": item["platform"],
                    "user_id": item["user_id"],
                    "weight": item["weight"],
                    "source": item["source"],
                    "detail_zh": (
                        f"清理幽灵人物权重行：{item['user_id'] or '(空)'}"
                        + (f"（平台 {item['platform']}）" if item["platform"] else "")
                        + "（实际记忆 0 条、source='auto'、无人工修正）。"
                    ),
                }
                for item in ghosts[:MAX_PREVIEW_ITEMS]
            ]
            planned = (
                [
                    f"清理 {len(ghosts)} 条 memory_count=0 且 source='auto'、correction=0 的自动幽灵人物权重行。",
                    "所有存在有效记忆或经过人工调整（source!='auto' 或 correction!=0）的人物行将原样保留。",
                ]
                if ghosts
                else ["未发现幽灵人物权重行，无需修改。"]
            )
            counts = {"ghost_rows": len(ghosts)}
        elif normalized == PROBE_META_NARRATIVE_POLLUTION:
            probe, raw = _scan_meta_narrative_pollution(conn, service=service, store=store)
            flagged = raw["flagged_rows"]
            affected_items = [
                {
                    "memory_id": item["memory_id"],
                    "sim_summary": item["sim_summary"],
                    "sim_evidence": item["sim_evidence"],
                    "delta": item["delta"],
                    "content_preview": item["content_preview"],
                    "detail_zh": (
                        f"安全归档出戏旧摘要 {item['memory_id']}（偏移度 {item['delta']:+.2f}）："
                        f"{item['content_preview']}"
                    ),
                }
                for item in flagged[:MAX_PREVIEW_ITEMS]
            ]
            planned = (
                [
                    f"将 {len(flagged)} 条跳出角色视角的出戏旧摘要安全归档，移出活跃回忆与全文检索索引。",
                    "所有原始记忆正文与对话记录 100% 无损保留在数据库中，并写入审计记录，随时可核对或恢复。",
                ]
                if flagged
                else ["当前未发现出戏旧记忆摘要，无需处理。"]
            )
            counts = {
                "flagged_memories": len(flagged),
                "scanned_memories": int(raw.get("scanned_count") or 0),
                "prototype_ready": bool(raw.get("prototype_ready")),
            }
        elif normalized == PROBE_LEGACY_TOOL_AVAILABILITY_CLAIM:
            probe, affected_items, planned, counts = build_legacy_tool_claim_preview_fields(
                conn, service=service, store=store
            )
        else:  # PROBE_PERSON_LINKS_AND_WEIGHT_FRESHNESS
            probe, raw = _scan_person_links_and_weight_freshness(conn)
            affected_items = []
            for item in raw["unlinked_samples"][:20]:
                affected_items.append(dict(item))
            for item in raw["missing_weight_people"][:15]:
                affected_items.append(dict(item))
            for item in raw["stale_weight_people"][:15]:
                affected_items.append(dict(item))
            planned = []
            if raw["table_missing"] or raw["backfill_incomplete"] or raw["unlinked_group_count"] > 0 or raw["unlinked_user_count"] > 0:
                planned.append(
                    "执行 0-Token 分批幂等回溯 memory_person_links_backfill_v1，综合 participant_user_ids、key_facts_with_refs 与时间线/墓碑无损补建人物关联索引（不复制记忆正文、零向量/FTS 膨胀）。"
                )
            if raw["missing_weight_people"] or raw["stale_weight_people"]:
                planned.append(
                    f"为 {len(raw['missing_weight_people'])} 位缺失人物补建档案，并刷新 {len(raw['stale_weight_people'])} 位自动分量过期的活跃人物。"
                )
            if planned:
                planned.append(
                    f"严格保护全部 {raw['manual_weights_preserved']} 条人工分量设定（source='user' 或 correction!=0），保持 0 漂移。"
                )
            else:
                planned.append("人物与群聊记忆关联索引及分量均已处于最新健康状态，无需修改。")
            counts = {
                "backfill_done": bool(raw["backfill_done"]),
                "unlinked_user_memories": int(raw["unlinked_user_count"]),
                "unlinked_group_summaries": int(raw["unlinked_group_count"]),
                "missing_weight_people": len(raw["missing_weight_people"]),
                "stale_weight_people": len(raw["stale_weight_people"]),
                "manual_weights_preserved": int(raw["manual_weights_preserved"]),
            }

    return {
        "ok": True,
        "dry_run": True,
        "probe_id": normalized,
        "title_zh": probe["title_zh"],
        "severity": probe["severity"],
        "already_healthy": bool(probe["healthy"]),
        "affected_count": int(probe["affected_count"]),
        "summary_zh": probe["summary_zh"],
        "planned_actions_zh": planned,
        "backup_plan_zh": backup_plan_zh,
        "affected_items": affected_items[:MAX_PREVIEW_ITEMS],
        "counts": counts,
    }


# ---------------------------------------------------------------------------
# Fail-Closed Automatic Cold Backup & Cache Invalidation
# ---------------------------------------------------------------------------

def _atomic_fallback_cold_backup_sync(store: Any, probe_id: str) -> dict[str, Any]:
    """Atomic ``.tmp -> DELETE journal -> integrity_check -> os.replace`` fallback backup."""
    db_path = Path(getattr(store, "db_path", ""))
    if not str(db_path) or not db_path.parent:
        raise HealthClinicBackupError("无法确定主库路径，已拒绝执行修复")
    backups_dir = db_path.parent / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    filename = f"{db_path.stem}.pre_migration.{stamp}.{secrets.token_hex(2)}.db"
    final_path = backups_dir / filename
    temp_path = backups_dir / f".{filename}.tmp"
    try:
        with store._lock:
            try:
                store._conn.commit()
            except sqlite3.Error:
                pass
            with closing(sqlite3.connect(str(temp_path), timeout=30.0)) as dest_conn:
                store._conn.backup(dest_conn)
                dest_conn.execute("PRAGMA journal_mode=DELETE").fetchall()
                row = dest_conn.execute("PRAGMA integrity_check").fetchone()
                ok = row is not None and str(row[0]).strip().lower() == "ok"
                if not ok:
                    raise BackupIntegrityError("fallback backup integrity_check failed")
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(temp_path) + suffix)
            if sidecar.exists():
                try:
                    sidecar.unlink()
                except OSError:
                    pass
        os.replace(temp_path, final_path)
    except Exception as exc:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass
        raise HealthClinicBackupError(f"自动冷备失败: {type(exc).__name__}") from exc
    stat = final_path.stat()
    return {
        "id": filename,
        "filename": filename,
        "trigger": "pre_migration",
        "created_at": utc_now(),
        "size_bytes": stat.st_size,
        "integrity_status": "ok",
        "integrity_detail": "ok",
        "pinned": False,
        "note": f"health_clinic:{probe_id}",
    }


async def _run_store_op(store: Any, operation: Any, *args: Any, **kwargs: Any) -> Any:
    """Route sync SQLite operations through ``store._run_sync`` or recoverable barrier."""
    runner = getattr(store, "_run_sync", None) or store._run_recoverable_database_operation
    return await runner(operation, *args, **kwargs)


async def _create_pre_repair_backup(
    store: Any,
    service: Any,
    probe_id: str,
) -> dict[str, Any]:
    """Create a verified cold backup before any repair; raises HealthClinicBackupError on failure."""
    note = f"health_clinic:{probe_id}"
    try:
        create_via_service = getattr(service, "create_backup", None) if service is not None else None
        if callable(create_via_service):
            created = await create_via_service(trigger="pre_migration", note=note, pinned=False)
        elif callable(getattr(store, "create_managed_backup_sync", None)) and getattr(
            store, "backup_manager", None
        ) is not None:
            created = await _run_store_op(
                store,
                store.create_managed_backup_sync,
                trigger="pre_migration",
                note=note,
                pinned=False,
                auto_prune=True,
            )
        else:
            created = await _run_store_op(store, _atomic_fallback_cold_backup_sync, store, probe_id)
    except HealthClinicBackupError:
        raise
    except (BackupIntegrityError, BackupError, RuntimeError, OSError, sqlite3.Error) as exc:
        logger.warning(
            "[MemoryCompanion] 健康诊所修复前自动冷备失败（已 Fail-Closed 中止）: probe=%s error=%s",
            probe_id,
            exc,
        )
        raise HealthClinicBackupError(str(exc) or type(exc).__name__) from exc
    except Exception as exc:
        logger.warning(
            "[MemoryCompanion] 健康诊所修复前自动冷备异常（已 Fail-Closed 中止）: probe=%s error=%s",
            probe_id,
            exc,
        )
        raise HealthClinicBackupError(type(exc).__name__) from exc

    sanitized = _sanitize_backup_info(created)
    if (
        not sanitized
        or not sanitized.get("id")
        or str(sanitized.get("integrity_status") or "").lower() not in {"ok", ""}
    ):
        raise HealthClinicBackupError("自动冷备返回结果无效或完整性未通过")
    return sanitized


def _invalidate_caches_after_repair(store: Any, service: Any, probe_id: str) -> list[str]:
    invalidated: list[str] = []
    if probe_id in {
        PROBE_EMBEDDING_FINGERPRINT_MISMATCH,
        PROBE_EMPTY_TEXT_FTS_DRIFT,
        PROBE_META_NARRATIVE_POLLUTION,
        PROBE_LEGACY_TOOL_AVAILABILITY_CLAIM,
    }:
        with store._lock:
            cache = getattr(store, "_embedding_candidate_cache", None)
            if isinstance(cache, dict):
                cache.clear()
                invalidated.append("store._embedding_candidate_cache")
            if hasattr(store, "_embedding_candidate_cache_revision"):
                store._embedding_candidate_cache_revision = ""
            if hasattr(store, "_vector_cache_sync_sig"):
                store._vector_cache_sync_sig = None
            _clear_store_clinic_caches(store)

    invalidate_fn = getattr(store, "invalidate_registered_caches", None)
    if callable(invalidate_fn):
        try:
            cleared = invalidate_fn(reason=f"health_clinic:{probe_id}")
            if isinstance(cleared, list):
                invalidated.extend(str(name) for name in cleared)
        except Exception:
            logger.warning("[MemoryCompanion] 健康诊所缓存广播异常: probe=%s", probe_id, exc_info=True)

    if service is not None:
        if probe_id == PROBE_EMBEDDING_FINGERPRINT_MISMATCH:
            emb_cache = getattr(service, "_embedding_cache", None)
            if isinstance(emb_cache, dict):
                emb_cache.clear()
                invalidated.append("service._embedding_cache")
        atlas = getattr(service, "atlas_service", None)
        if atlas is not None:
            for attr in ("invalidate_policy_cache", "invalidate_cache", "clear_cache"):
                fn = getattr(atlas, attr, None)
                if callable(fn):
                    try:
                        fn()
                        invalidated.append(f"atlas.{attr}")
                    except Exception:
                        pass
                    break
    return list(dict.fromkeys(invalidated))


def _apply_probe_repair_sync(store: Any, probe_id: str, service: Any = None) -> dict[str, Any]:
    if probe_id == PROBE_ONEBOT_ALIAS_CONFLICT:
        return _apply_onebot_platform_alias_conflict_sync(store, service=service)
    if probe_id == PROBE_LEGACY_PARTIAL_EDGE_INDEX:
        return _apply_legacy_partial_edge_index_sync(store)
    if probe_id == PROBE_EMPTY_TEXT_FTS_DRIFT:
        return _apply_empty_text_fts_drift_sync(store)
    if probe_id == PROBE_EMBEDDING_FINGERPRINT_MISMATCH:
        return _apply_embedding_fingerprint_mismatch_sync(store, service=service)
    if probe_id == PROBE_GHOST_PERSON_WEIGHT_ROWS:
        return _apply_ghost_person_weight_rows_sync(store)
    if probe_id == PROBE_META_NARRATIVE_POLLUTION:
        return _apply_meta_narrative_pollution_sync(store, service=service)
    if probe_id == PROBE_PERSON_LINKS_AND_WEIGHT_FRESHNESS:
        return _apply_person_links_and_weight_freshness_sync(store)
    if probe_id == PROBE_LEGACY_TOOL_AVAILABILITY_CLAIM:
        return apply_legacy_tool_availability_claims_sync(store, service=service)
    raise ValueError(f"未知的诊断项：{probe_id}")


def _get_clinic_lock(store: Any, service: Any) -> asyncio.Lock:
    holder = service if service is not None else store
    lock = getattr(holder, "_health_clinic_repair_lock", None)
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        try:
            setattr(holder, "_health_clinic_repair_lock", lock)
        except Exception:
            pass
    return lock


# ---------------------------------------------------------------------------
# Async Public API
# ---------------------------------------------------------------------------

def _has_any_memory_embeddings_sync(store: Any) -> bool:
    try:
        with store._read_conn_sync() as conn:
            if not _table_exists(conn, "memory_embeddings"):
                return False
            row = conn.execute("SELECT 1 FROM memory_embeddings LIMIT 1").fetchone()
            return row is not None
    except Exception:
        return False


async def run_health_clinic_scan(
    store: Any,
    *,
    service: Any = None,
    prepare_meta_vectors: bool | None = None,
) -> dict[str, Any]:
    """Run health clinic probes off the event loop."""
    should_prepare = bool(prepare_meta_vectors) if prepare_meta_vectors is not None else (
        service is not None
        and callable(getattr(service, "_embed_text_with_provider", None))
        and await _run_store_op(store, _has_any_memory_embeddings_sync, store)
    )
    if should_prepare:
        try:
            await asyncio.wait_for(
                prepare_meta_narrative_probe_vectors(store, service=service),
                timeout=5.0,
            )
        except Exception:
            logger.debug("[MemoryCompanion] 元叙事原型向量预热跳过（回退快速扫描）", exc_info=True)
        try:
            await asyncio.wait_for(
                warm_tool_availability_prototype(store, service=service),
                timeout=5.0,
            )
        except Exception:
            logger.debug("[MemoryCompanion] 旧工具故障原型向量预热跳过（回退快速扫描）", exc_info=True)
    return await _run_store_op(store, run_health_clinic_scan_sync, store, service=service)


async def preview_health_clinic_fix(
    store: Any,
    probe_id: str,
    *,
    service: Any = None,
) -> dict[str, Any]:
    """Run a pure read-only dry-run preview for one probe asynchronously."""
    normalized = _normalize_probe_id(probe_id)
    return await _run_store_op(
        store,
        preview_health_clinic_fix_sync,
        store,
        normalized,
        service=service,
    )


async def apply_health_clinic_fix(
    store: Any,
    service: Any,
    probe_id: str,
) -> dict[str, Any]:
    """Execute fail-closed cold backup + idempotent one-click repair for ``probe_id``."""
    normalized = _normalize_probe_id(probe_id)
    lock = _get_clinic_lock(store, service)
    if lock.locked():
        return {
            "ok": False,
            "error_code": "health_clinic_in_progress",
            "error": "另一项健康诊所修复正在进行中，请稍候完成后重试。",
            "probe_id": normalized,
            "affected": 0,
            "already_healthy": False,
            "backup": None,
        }

    async with lock:
        pre_preview = await _run_store_op(
            store,
            preview_health_clinic_fix_sync,
            store,
            normalized,
            service=service,
        )
        if pre_preview["already_healthy"]:
            post_scan = await _run_store_op(
                store,
                run_health_clinic_scan_sync,
                store,
                service=service,
            )
            post_probe = next(
                (item for item in post_scan["probes"] if item["probe_id"] == normalized),
                None,
            )
            return {
                "ok": True,
                "probe_id": normalized,
                "title_zh": pre_preview["title_zh"],
                "affected": 0,
                "already_healthy": True,
                "summary_zh": "该项检查已经处于健康状态，无需重复修复。",
                "backup": None,
                "details": {},
                "caches_invalidated": [],
                "post_probe": post_probe,
                "scan": post_scan,
            }

        # Mandatory fail-closed cold backup before touching a single row.
        try:
            backup_info = await _create_pre_repair_backup(store, service, normalized)
        except HealthClinicBackupError as exc:
            err_text = str(exc)
            is_busy = "backup_in_progress" in err_text.lower()
            return {
                "ok": False,
                "error_code": "backup_in_progress" if is_busy else "backup_failed",
                "error": (
                    "当前有其他备份任务正在执行，请稍后再试；为保护数据安全本次修复未执行。"
                    if is_busy
                    else "修复前自动冷备失败，已安全中止改动以保护数据，请查看服务端日志与磁盘空间。"
                ),
                "probe_id": normalized,
                "title_zh": pre_preview["title_zh"],
                "affected": 0,
                "already_healthy": False,
                "backup": None,
            }

        outcome = await _run_store_op(
            store,
            _apply_probe_repair_sync,
            store,
            normalized,
            service,
        )
        affected = max(0, int(outcome.get("affected") or 0))
        already_healthy = bool(outcome.get("already_healthy", affected == 0))
        caches_invalidated = (
            await _run_store_op(
                store,
                _invalidate_caches_after_repair,
                store,
                service,
                normalized,
            )
            if not already_healthy
            else []
        )
        post_scan = await _run_store_op(
            store,
            run_health_clinic_scan_sync,
            store,
            service=service,
        )
        post_probe = next(
            (item for item in post_scan["probes"] if item["probe_id"] == normalized),
            None,
        )
        if already_healthy:
            summary_zh = "该项检查已经处于健康状态，无需重复修复。"
        else:
            summary_zh = (
                f"已完成「{pre_preview['title_zh']}」自愈，处理 {affected} 项，并已自动生成冷备快照 "
                f"{backup_info.get('filename') or backup_info.get('id')}。"
            )
        return {
            "ok": True,
            "probe_id": normalized,
            "title_zh": pre_preview["title_zh"],
            "affected": affected,
            "already_healthy": already_healthy,
            "summary_zh": summary_zh,
            "backup": backup_info,
            "details": outcome.get("details") or {},
            "caches_invalidated": caches_invalidated,
            "post_probe": post_probe,
            "scan": post_scan,
        }


__all__ = [
    "DAILY_LIFE_PROTOTYPE_ANCHORS",
    "DEFAULT_META_OOC_MIN_DELTA",
    "DEFAULT_META_OOC_MIN_SIMILARITY",
    "DEFAULT_META_OOC_NO_EVIDENCE_SIMILARITY",
    "DEFAULT_TOOL_CLAIM_MIN_MARGIN",
    "DEFAULT_TOOL_CLAIM_MIN_SIMILARITY",
    "DIEGETIC_PROTOTYPE_ANCHORS",
    "EMBEDDING_REBUILD_HINT_KEY",
    "HEALTH_CLINIC_PROBES",
    "HEALTH_CLINIC_PROBE_SET",
    "HealthClinicBackupError",
    "HealthClinicError",
    "IN_CLAUSE_CHUNK_SIZE",
    "META_OOC_PROTOTYPE_ANCHORS",
    "META_OOC_PROTOTYPE_METADATA_KEY",
    "PROBE_EMBEDDING_FINGERPRINT_MISMATCH",
    "PROBE_EMPTY_TEXT_FTS_DRIFT",
    "PROBE_GHOST_PERSON_WEIGHT_ROWS",
    "PROBE_LEGACY_PARTIAL_EDGE_INDEX",
    "PROBE_LEGACY_TOOL_AVAILABILITY_CLAIM",
    "PROBE_META_NARRATIVE_POLLUTION",
    "PROBE_ONEBOT_ALIAS_CONFLICT",
    "PROBE_PERSON_LINKS_AND_WEIGHT_FRESHNESS",
    "TOOL_AVAILABILITY_PROTOTYPE_METADATA_KEY",
    "TOOL_FAILURE_PROTOTYPE_ANCHORS",
    "apply_health_clinic_fix",
    "apply_legacy_tool_availability_claims_sync",
    "inspect_legacy_tool_availability_claims",
    "prepare_meta_narrative_probe_vectors",
    "preview_health_clinic_fix",
    "preview_health_clinic_fix_sync",
    "run_health_clinic_scan",
    "run_health_clinic_scan_sync",
    "save_meta_ooc_prototype_sync",
    "save_tool_availability_prototype_sync",
    "warm_meta_ooc_prototype",
    "warm_tool_availability_prototype",
]

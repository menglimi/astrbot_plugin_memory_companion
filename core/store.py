"""Thin backward-compatible facade for MemoryStore composed from core.storage vertical mixins."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import os

from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import re
import shutil
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Sequence

from .absorb import RELATION_SOURCE_USER
from .identity import (
    clean_group_display_name, is_bloated_group_name_dump, is_synthetic_bot_id,
    parse_scope_from_session, sanitize_display_name, sanitize_group_name,
)
from .astrbot_compat import logger
from .memory_tier import (
    apply_tier_to_record, classify_tier, durability_for_tier, is_protected_from_retention, tier_of,
)
from .person_weight import BAND_LABELS, band_of, clamp_weight, compute_person_weight
from .memory_atom import (
    DURABILITY_LEVELS, SENSITIVITY_LEVELS, VALIDITY_STATUSES, clamp_score,
    normalize_durability, normalize_sensitivity, normalize_validity_status, row_value, validity_where_clause,
)
from .models import (
    EntityRef, MemoryRecord, clean_text, normalize_explicit_person_binding,
    is_memory_placeholder, json_dumps, json_loads, new_id, stable_fingerprint, utc_now,
)
from .assertions import ASSERTION_MEMORY_TYPE
from .memory_lifecycle import (
    OPEN_LOOP_CLOSED_STATUSES,
    REINFORCEMENT_HEAT_DEFAULT_HALF_LIFE_DAYS,
    REINFORCEMENT_HEAT_ZERO_EPSILON,
    compute_decayed_reinforcement,
    is_open_loop_candidate,
    is_open_loop_resolved,
    open_loop_expired,
)
from .models import memory_embedding_text_hash
from .memory_revision import (
    MemoryRevisionError, correction_owner, correction_scope, current_memory, digest, memory_ref, revised_memory,
)
from .scope_envelope import (
    QQ_PLATFORM_ALIASES,
    ScopeEnvelope,
    can_dedup_merge,
    extract_record_persona_id,
    is_active_validity,
    max_sensitivity,
    normalize_owner_bot_id,
    normalize_persona_id,
    normalize_platform_family,
    normalize_scope,
    normalize_visibility,
)
from .sensitive_data import redact_sensitive_text, redact_sensitive_value
from .backup_manager import (
    BackupCancelledError,
    BackupManager,
    DEFAULT_BACKUP_PAGES_PER_STEP,
    DEFAULT_BACKUP_SLEEP_SECONDS,
    DEFAULT_MAX_TOTAL_MB,
    DEFAULT_RETENTION_DAYS,
    _cleanup_sqlite_sidecars,
    _open_readonly_backup_source,
    validate_custom_backup_dir,
)
import importlib
import types

from .summary_batches import SummaryBatchStore
from .storage import (
    common as _storage_common,
    connection as _storage_connection,
    schema as _storage_schema,
    portrait as _storage_portrait,
    profiles as _storage_profiles,
    identities as _storage_identities,
    person_weights as _storage_person_weights,
    graph as _storage_graph,
    imports as _storage_imports,
    timeline as _storage_timeline,
    revisions as _storage_revisions,
    retrieval as _storage_retrieval,
    queries as _storage_queries,
    acl as _storage_acl,
    memories as _storage_memories,
    maintenance as _storage_maintenance,
    vectors as _storage_vectors,
    emotions as _storage_emotions,
)
from .storage.common import (
    CLOSE_DRAIN_TIMEOUT_SECONDS,
    DEFAULT_SQLITE_ANALYSIS_LIMIT,
    LARGE_DB_FULL_VACUUM_THRESHOLD_BYTES,
    MemoryStoreUnavailableError,
    PERSON_WEIGHT_EVIDENCE_LIMIT,
    PERSON_WEIGHT_EVIDENCE_WINDOW_DAYS,
    PERSON_WEIGHT_NEGATIVE_EVENTS,
    PERSON_WEIGHT_POSITIVE_EVENTS,
    PRUNE_DELETE_BATCH_SIZE,
    SQLITE_IN_CHUNK_SIZE,
    SharedTextCache,
    _ACL_UNSET,
    _CANONICAL_ROUTES_TO,
    _DYNAMIC_ROUTES_TO_RE,
    _FTS_REBUILD_REGISTRY,
    _FtsRebuildSpec,
    _PERSON_RELATION_FIELDS,
    _RECORD_LIGHT_CACHE_MAX_ENTRIES,
    _RecordLightCacheEntry,
    _chunk_sequence,
    _detect_cpu_count,
    _detect_total_memory_mb,
    _keyset_seek_predicate,
    _memory_time_sql,
    _merge_association_tags,
    _read_pool_capacity,
    _row_scalar_fields_match,
    _run_bounded_pragma_optimize,
    _sqlite_connection_pragmas,
    _sqlite_hardware_tier,
    _text_fingerprint,
    _timeline_time_sql,
    decode_time_keyset_cursor,
    encode_time_keyset_cursor,
    is_dynamic_routes_to_relation,
    normalize_knowledge_relation_type,
)
from .storage.vectors import (
    DEFAULT_VECTOR_PRECISION,
    SUPPORTED_VECTOR_PRECISIONS,
    _EMBEDDING_VECTOR_FMT,
    _VECTOR_PRECISION_SPEC,
    _normalize_embedding_vector_values,
    _pack_embedding_vector,
    _parse_embedding_json_text,
    _unpack_embedding_vector,
    detect_embedding_blob_precision,
    normalize_vector_precision,
    vector_precision_element_bytes,
)
from .storage.connection import StoreConnectionMixin
from .storage.schema import StoreSchemaMixin
from .storage.portrait import StorePortraitMixin
from .storage.profiles import StoreProfilesMixin
from .storage.identities import StoreIdentitiesMixin
from .storage.person_weights import StorePersonWeightsMixin
from .storage.graph import StoreGraphMixin
from .storage.imports import StoreImportsMixin
from .storage.timeline import StoreTimelineMixin, _timeline_order_key
from .storage.revisions import StoreRevisionsMixin
from .storage.retrieval import StoreRetrievalMixin
from .storage.queries import StoreQueriesMixin
from .storage.acl import StoreAclMixin
from .storage.memories import StoreMemoriesMixin
from .storage.maintenance import StoreMaintenanceMixin
from .storage.vectors import StoreVectorsMixin
from .storage.emotions import StoreEmotionsMixin

_STORAGE_SUBMODULES: tuple[types.ModuleType, ...] = (
    _storage_common,
    _storage_connection,
    _storage_schema,
    _storage_portrait,
    _storage_profiles,
    _storage_identities,
    _storage_person_weights,
    _storage_graph,
    _storage_imports,
    _storage_timeline,
    _storage_revisions,
    _storage_retrieval,
    _storage_queries,
    _storage_acl,
    _storage_memories,
    _storage_maintenance,
    _storage_vectors,
    _storage_emotions,
)


class MemoryStore(
    StoreConnectionMixin,
    StoreSchemaMixin,
    StorePortraitMixin,
    StoreProfilesMixin,
    StoreIdentitiesMixin,
    StorePersonWeightsMixin,
    StoreGraphMixin,
    StoreImportsMixin,
    StoreTimelineMixin,
    StoreRevisionsMixin,
    StoreRetrievalMixin,
    StoreQueriesMixin,
    StoreAclMixin,
    StoreMemoriesMixin,
    StoreMaintenanceMixin,
    StoreVectorsMixin,
    StoreEmotionsMixin,
    SummaryBatchStore,
):
    """SQLite-backed memory storage facade composed of vertical domain mixins."""

    EMBEDDING_CANDIDATE_CACHE_MAX = 64
    SCHEMA_VERSION = "memory-atom-v2.1"
    # Redaction is idempotent but scanning the whole history at every startup
    # is needlessly expensive for large installations.  Bump this when the
    # storage redaction rules change so existing data gets one fresh pass.
    MAINTENANCE_REPAIR_BATCH_SIZE = 200
    MAINTENANCE_FINGERPRINT_REPAIR_VERSION = "v1"
    MEMORY_ATOM_BACKFILL_VERSION = "v1"
    SENSITIVE_REDACTION_VERSION = "storage-redaction-v1"
    # A reopen can lose a race with antivirus/backup/sync tools that hold the
    # database file for a moment; one attempt made recovery look random.
    DATABASE_RECOVERY_OPEN_ATTEMPTS = 3
    DATABASE_RECOVERY_OPEN_BACKOFF_SECONDS = (0.05, 0.2, 0.5)
    # 2.3.7 给旧库补一次"轻重"：不够格的保持原样，够格的钉住，一条都不删。
    MEMORY_TIER_BACKFILL_VERSION = "memory-tier-v1"
    MEMORY_TIER_BACKFILL_CHUNK = 500
    # 群聊人物记忆关联表零成本无损历史回溯迁移（幂等分批 500 条）
    MEMORY_PERSON_LINKS_BACKFILL_KEY = "memory_person_links_backfill_v1"
    MEMORY_PERSON_LINKS_BACKFILL_VERSION = "v1"
    MEMORY_PERSON_LINKS_BACKFILL_CHUNK = 500
    PROFILE_MEMORY_TYPES = frozenset({"user_profile", "user_preference", "user_habit"})
    PROFILE_RULE_EXTRACTORS = frozenset({"rule_v1", "rule_v2"})
    PROFILE_RULE_PORTRAIT_VERSIONS = frozenset(
        {"req036.rule.v1", "req036.rule.v2"}
    )
    RECALLABLE_MEMORY_VIEW = "recallable_memories"
    PROFILE_SINGLE_VALUE_DIMENSIONS = frozenset(
        {
            "preferred_address",
            "name",
            "birthday",
            "birth_date",
            "occupation",
            "profession",
            "education",
            "major",
            "zodiac",
            "zodiac_or_blood_type",
            "blood_type",
        }
    )
    MEMORY_FTS_SCHEMA_VERSION = "contentless-rowid-v3-cjk-dual"
    # ------------------------------------------------------------------
    # memory_person_links 原子同步、0-Token 历史回溯与单人解绑
    # ------------------------------------------------------------------
    _MPL_ROLE_PRIORITY_SQL = (
        "CASE link_role WHEN 'subject' THEN 3 WHEN 'fact_subject' THEN 2 ELSE 1 END"
    )
    _MPL_SKIP_USER_IDS = frozenset({"", "self", "bot", "unknown"})
    CLEAR_ALL_PRESERVED_METADATA_TABLES = frozenset(
        {
            "schema_metadata",
            "shadow_rebuild_state",
            "retrieval_revision",
            "knowledge_revision",
            "buckets_meta_revision",
            "vector_corpus_revision",
            "acl_revision",
            "source_query_revision",
            "source_semantic_revision",
            "capture_runtime",
            "role_input_meta",
            "external_api_keys",
            "life_message_source_watches",
            "life_message_withdrawals",
            "message_retention_tombstones",
            "message_source_tombstones",
            "life_source_watches",
        }
    )
    _CLEAR_ALL_PRIORITY_CHILD_TABLES = (
        "emotion_event_deliveries",
        "emotion_events",
        "summary_batch_events",
        "summary_batch_calls",
        "summary_batches",
        "livingmemory_claim_batch_items",
        "livingmemory_claim_batches",
        "source_semantic_dependencies",
        "source_semantic_documents",
        "source_semantic_generations",
        "portrait_learning_queue",
        "portrait_daily_runs",
        "portrait_suppressions",
        "portrait_facts",
        "portrait_evidence",
        "portrait_operations",
        "portrait_scope_capabilities",
        "portrait_people",
        "chat_import_segments",
        "chat_import_batches",
        "capture_chunks",
        "capture_operations",
        "capture_suppression",
        "capture_sources",
        "knowledge_edges",
        "knowledge_nodes",
        "relationship_edges",
        "memory_vectors_shadow",
        "embedding_retries",
        "memory_embeddings",
        "memory_person_link_suppressions",
        "memory_person_links",
        "identity_relations",
        "person_weight_overrides",
        "person_memory_actions",
        "memory_remediation_actions",
        "identities",
        "memories",
        "timeline",
    )
    _CLEAR_ALL_POST_DATA_CHANGE_TABLES = (
        "message_retention_tombstones",
        "message_source_tombstones",
        "vector_corpus_changes",
        "shadow_rebuild_dirty",
        "capture_changes",
        "source_semantic_dirty",
        "source_semantic_order_changes",
        "role_input_versions",
        "role_input_contexts",
        "role_input_registrations",
    )
    _IDENTITY_RELATION_KEYS = (
        "relation_label",
        "relation_address",
        "relation_note",
        "relation_source",
        "relation_seen_at",
    )
    PERSON_WEIGHT_CACHE_SECONDS = 6 * 3600
    _MPL_HIGHEST_ROLE_EXISTS_SQL = (
        "NOT EXISTS ("
        "SELECT 1 FROM memory_person_links hi "
        "WHERE hi.memory_id = mpl.memory_id "
        "AND hi.user_id = mpl.user_id "
        "AND ("
        "(mpl.link_role = 'participant' AND hi.link_role IN ('subject', 'fact_subject')) "
        "OR (mpl.link_role = 'fact_subject' AND hi.link_role = 'subject')"
        "))"
    )
    _MPL_ROLE_WEIGHTS = {
        "subject": 1.0,
        "fact_subject": 0.45,
        "participant": 0.20,
    }
    _MPL_PARTICIPANT_EFFECTIVE_CAP = 15.0
    # ------------------------------------------------------------------
    # 人物面板（page API 用）：她记得的人
    # ------------------------------------------------------------------
    ALL_BOTS_SENTINEL = "__all__"
    EMPTY_BOT_ID_SENTINEL = "__empty__"
    LEGACY_BOT_IDS = frozenset({"", "self"})
    _TIMELINE_DISPLAY_BACKFILL_KEYS = (
        "sender_name",
        "participant_user_id",
        "participant_user_name",
        "source_group_id",
        "source_group_name",
        "reply_chain",
        "image_asset_ids",
        "image_refs",
    )
    _RESUMMARIZE_TRACKED_META_KEYS: tuple[str, ...] = (
        "canonical_summary",
        "persona_summary",
        "summary",
        "topics",
        "key_facts",
        "key_facts_with_refs",
        "associations",
        "routine_check_notes",
        "participants",
        "sentiment",
        "summary_refs",
        "summary_quality",
        "evidence_gate_passed",
        "quality_warnings",
        "style_warnings",
        "summary_provider_id",
        "summary_provider_source",
        "summary_event_count",
        "source_event_ids",
        "resummarized_at",
        "resummarize_count",
        "previous_id",
    )
    _INVALID_IDENTITY_SPEAKER_NAMES = frozenset(
        {
            "",
            "unknown",
            "none",
            "null",
            "n/a",
            "用户",
            "某用户",
            "某人",
            "某群成员",
            "群成员",
            "未知",
            "bot",
            "self",
        }
    )


_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "MemoryPerformancePlan": (".performance_tuning", "MemoryPerformancePlan"),
    "SourceQuery": (".source_query", "SourceQuery"),
    "SourceQueryError": (".source_query", "SourceQueryError"),
    "_has_hard_safety_or_credential_redline": (".portrait", "_has_hard_safety_or_credential_redline"),
    "classify_sensitivity": (".portrait", "classify_sensitivity"),
    "cross_scene_whitelisted_fact": (".portrait", "cross_scene_whitelisted_fact"),
    "escalate_memory_sensitivity": (".portrait", "escalate_memory_sensitivity"),
    "escalate_portrait_sensitivity": (".portrait", "escalate_portrait_sensitivity"),
    "normalize_profile_value": (".profile_quality", "normalize_profile_value"),
    "portrait_scope_kind": (".portrait_namespace", "portrait_scope_kind"),
    "portrait_scope_persona": (".portrait_namespace", "portrait_scope_persona"),
    "profile_quality_decision": (".profile_quality", "profile_quality_decision"),
    "source_partition": (".source_query", "source_partition"),
}


_LIVE_COMMON_STATE_ATTRS: frozenset[str] = frozenset({
    "_DETECTED_TOTAL_MEMORY_MB_CACHE", "_DETECTED_TOTAL_MEMORY_PROBED",
})


_LAZY_ORIG: dict[str, Any] = {}


class _StoreFacadeModule(types.ModuleType):
    """Propagate monkeypatches and live scalar state between core.store and storage/lazy modules."""

    def __getattr__(self, name: str) -> Any:
        if name in _LIVE_COMMON_STATE_ATTRS:
            return getattr(_storage_common, name)
        spec = _LAZY_EXPORTS.get(name)
        if spec is None:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        mod = importlib.import_module(spec[0], __package__)
        value = getattr(mod, spec[1]) if spec[1] else mod
        super().__setattr__(name, value)
        return value

    def __setattr__(self, name: str, value: Any) -> None:
        if name in _LIVE_COMMON_STATE_ATTRS:
            setattr(_storage_common, name, value)
            return
        super().__setattr__(name, value)
        for _submod in _STORAGE_SUBMODULES:
            if name in _submod.__dict__:
                setattr(_submod, name, value)
        spec = _LAZY_EXPORTS.get(name)
        if spec is not None and spec[1]:
            src_mod = importlib.import_module(spec[0], __package__)
            if name not in _LAZY_ORIG:
                _LAZY_ORIG[name] = getattr(src_mod, spec[1])
            elif value is _LAZY_ORIG[name]:
                _LAZY_ORIG.pop(name, None)
            setattr(src_mod, spec[1], value)

    def __delattr__(self, name: str) -> None:
        if name in _LIVE_COMMON_STATE_ATTRS:
            delattr(_storage_common, name)
            return
        super().__delattr__(name)
        for _submod in _STORAGE_SUBMODULES:
            if name in _submod.__dict__:
                delattr(_submod, name)
        spec = _LAZY_EXPORTS.get(name)
        if spec is not None and spec[1] and name in _LAZY_ORIG:
            setattr(importlib.import_module(spec[0], __package__), spec[1], _LAZY_ORIG.pop(name))

    def __dir__(self) -> list[str]:
        return sorted(set(super().__dir__()) | set(_LAZY_EXPORTS) | set(_LIVE_COMMON_STATE_ATTRS))


sys.modules[__name__].__class__ = _StoreFacadeModule

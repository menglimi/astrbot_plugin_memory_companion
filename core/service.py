"""Thin backward-compatible facade for MemoryCompanionService composed from core.runtime vertical mixins."""
from __future__ import annotations
import asyncio
from contextvars import ContextVar
import math
import threading
import time
from collections import Counter, OrderedDict, defaultdict
from copy import copy, deepcopy
from dataclasses import dataclass, field, is_dataclass, replace
import json
import hashlib
import inspect
import os
import secrets
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from .astrbot_compat import (
    _plain_request_text, append_temp_text, clean_private_companion_history_text,
    detect_private_companion_request, event_capture_observed_at, is_static_begin_dialog_context_item,
    logger, remove_marked_text, remove_temp_text, retrieval_history_text, sanitize_request_history,
)
from .assertions import (
    ASSERTION_MEMORY_TYPE, CROSS_SCENE_DIMENSIONS, MAX_ASSERTIONS_PER_BATCH,
    SITUATIONAL_ASSERTION_TTL_DAYS, assertion_is_promotable, assertion_is_short_term_visible,
    cardinality_for, normalize_assertion, normalize_epistemic_stance,
)
from .backup_manager import clamp_backup_max_total_mb, clamp_backup_retention_days
from .absorb import RELATION_SOURCE_USER, merge_relation_profile, parse_relation_hints
from .person_card import build_person_card, render_person_card
from .person_weight import BAND_LABELS, band_of, clamp_weight, decay_factor, merge_external_weight
from .bridge import (
    consume_authenticated_companion_projection,
    serialize_memory,
)
from .capture_runtime import (
    clear_incoming_capture_receipt,
    extract_outgoing_capture_segments,
    get_incoming_capture_receipt,
    get_incoming_capture_receipts,
    has_outgoing_capture_receipt,
)
from .evidence_sanitize import sanitize_protocol_markup
from .bot_personal_dto import (
    BotPersonalArchiveDTO,
    BotPersonalValidationError,
    bot_personal_payload_fingerprint,
    build_bot_personal_archive,
    sanitize_bot_personal_value,
)
from .profile_api import build_profile_result
from .profile_quality import apply_write_salience_gate
from .classifier import MemoryClassifier
from .config import ConfigView
from .context_orchestrator import RetrievalIntent, RetrievalIntentBuilder
from .continuity import build_context_snapshot
from .memory_revision import current_memory, memory_ref
from .memory_lifecycle import is_open_loop_candidate, is_open_loop_resolved, open_loop_expired
from .scope_envelope import ScopeEnvelope, normalize_persona_id
from .emotion_event_contract import normalize_emotion_event
from .emotion_targeting import memory_emotion_refs
from .forward_extractor import (
    ParsedForwards,
    TIMELINE_FORWARD_MAX_CHARS,
    extract_forwards,
    format_forward_timeline_text,
    format_single_card_text,
    group_separate_card_entries,
    normalize_forward_timestamp,
    split_distinct_card_entries,
    strip_forward_digest_segments,
    timeline_row_has_forward,
)
from .group_capture_window import (
    BufferedGroupMessage,
    GROUP_CAPTURE_MODE_ALL_ACTIVE,
    GROUP_CAPTURE_MODE_DIRECTED_ONLY,
    GROUP_CAPTURE_MODE_ENGAGED_WINDOW,
    GroupCaptureWindow,
    resolve_group_capture_mode,
)
from .portrait import (
    cross_scene_whitelisted_fact,
    escalate_memory_sensitivity,
    escalate_portrait_sensitivity,
    portrait_owner_sensitivity_override_enabled,
)
from .identity import (
    IdentityResolver,
    canonical_user_id,
    event_indicates_context_reset,
    event_looks_like_command,
    is_cron_system_prompt_text,
    is_synthetic_bot_id,
    is_synthetic_wakeup_event,
    maybe_await,
    normalize_session_context_fields,
    sanitize_display_name,
    session_target_id,
)
from .importance import ImportanceEvaluator
from .injection import (
    CORE_MEMORY_PREFIX_FOOTER,
    CORE_MEMORY_PREFIX_HEADER,
    DEFAULT_CORE_MEMORY_CHARS,
    DEFAULT_INJECTION_CHARS,
    DEFAULT_MAX_ITEM_CHARS,
    MAX_INJECTION_CHARS,
    MEMORY_COMPANION_INJECTION_FOOTER,
    MEMORY_COMPANION_INJECTION_HEADER,
    MEMORY_CONTEXT_RULES_FOOTER,
    MEMORY_CONTEXT_RULES_HEADER,
    MIN_INJECTION_CHARS,
    SHORT_REPLY_INJECTION_CHARS,
    TEMPORAL_INJECTION_CHARS,
    InjectionComposer,
)
from .json_persistence import BackgroundJsonWriter, plain_json_copy
from .local_time import bind_timezone_provider, local_tz, timezone_name
from .models import (
    EntityRef,
    MemoryRecord,
    SearchResult,
    SessionContext,
    clean_text,
    is_memory_placeholder,
    json_dumps,
    json_loads,
    memory_embedding_text,
    memory_embedding_text_hash,
    stable_fingerprint,
    utc_now,
)
from .core_memory_guard import (
    enforce_block_char_limit,
    filter_core_memory_text,
    is_valid_time_order,
    normalize_core_valid_time,
    normalize_llm_management_mode,
    pattern_fingerprint,
)
from .memory_proposal import MemoryProposal
from .prompt_overrides import DEFAULT_DECAY_SYSTEM_PROMPT, PromptOverrideStore
from .structured_llm import (
    DEFAULT_CAPABILITY_CACHE,
    DEFAULT_STRUCTURED_OUTPUT_MODE,
    DEFAULT_SUMMARY_THINKING_MODE,
    StructuredParseError,
    StructuredRefusalError,
    StructuredTruncationError,
    call_structured_json,
    normalize_structured_output_mode,
    normalize_thinking_mode,
    parse_json_object_text,
)
from .structured_schemas import get_decay_summary_schema
from .write_gates import (
    DEFAULT_ASYNC_SUMMARY_GATE_TIMEOUT_SECONDS,
    DEFAULT_WRITE_GATE_ENGINE,
    MemoryWriteGates,
    normalize_write_gate_engine,
    resolve_write_gate_async_timeout_seconds,
)
from .provenance import observed_from_companion_snapshot
from .provenance_store import ProvenanceLedger, load_or_create_integrity_key
from .recall_gate import (
    HybridRecallGate,
    RecallGateDecision,
    resolve_recall_gate_mode,
)
from .reply_chain import ReplyChainResolver
from .latency import (
    MAX_MODEL_CALL_TIMEOUT_MS,
    await_with_timeout,
    bounded_model_call_timeout_ms,
    detach_memory_hook_budget,
)
from .store import DEFAULT_VECTOR_PRECISION, MemoryStore, normalize_vector_precision
from .source_query import query_sources, source_visible
from .source_discovery import discover_sources as run_source_discovery
from .source_evidence import record_source_read, message_source_version, remember_source_reads
from .source_surface import (
    aggregate_source_surface,
    parse_surface_weights,
    source_surface_metadata,
    source_surface_rules,
    surface_specs,
)
from .source_semantic import (
    acknowledge_dirty as acknowledge_semantic_dirty,
    build_semantic_window,
    capture_semantic_fence,
    enqueue_semantic_source,
    expand_semantic_order_changes,
    find_active_generation,
    generation_status as source_semantic_generation_status,
    list_generations as list_source_semantic_generations,
    list_semantic_dirty,
    mark_generation_ready as mark_source_semantic_generation_ready,
    pack_semantic_vector,
    pause_generation as pause_source_semantic_generation,
    prune_semantic_documents,
    read_semantic_neighbors,
    read_semantic_source,
    register_generation as register_source_semantic_generation,
    remove_semantic_documents_for_source,
    resume_generation as resume_source_semantic_generation,
    retire_generation as retire_source_semantic_generation,
    scan_generation_sources,
    semantic_document_id,
    semantic_document_is_ready,
    split_source_fragments,
    store_semantic_document,
    validate_semantic_snapshot,
)
from .query_session import (
    PROFILE_V3 as QUERY_SESSION_PROFILE_V3,
    SOURCE_DISCOVERY_PROFILE,
    execute as execute_query,
    execute_v3 as execute_query_v3,
    note_budget,
    offer_query_tool,
    precompile_query_tool_schemas,
    query_context,
    source_range_batch_offered,
    track_query,
)
from .laya_turn_bundle import (
    evaluate_shared_recall_bundle,
    extract_laya_turn_bundle,
    extract_raw_laya_turn_bundle,
    extract_temporal_recall_scope,
)
from .recall_gate import classify_temporal_recall_scope_via_laya
from .scoped_store import ScopedStore
from .summarizer import (
    MemorySummarizer,
    SummaryFormatError,
    normalize_weight_adjustment,
)
from .summary_admission import SummaryAdmission, SummaryAdmissionMethods
from .summary_batches import SummarySessionRevisionMismatchError
from .summary_status import SummaryStatusMethods
from .summary_worthiness_gate import (
    SummaryWorthinessGate,
    assess_summary_batch_worthiness,
)
from .time_intent import (
    TEMPORAL_RECALL_SCOPE_CHOICES,
    VALID_TEMPORAL_RECALL_SCOPES,
    TimeIntent,
    _now as _time_intent_now,
    extract_temporal_intent_via_llm,
    parse_calendar_syntax_time_intent,
    parse_time_intent,
    time_intent_from_temporal_scope,
)
from .turn_signal import analyze_turn_signal, message_terms
from .visibility import (
    VisibilityPolicy,
    _platform_family,
    can_change_person_weight,
    can_remember_in_scope,
    parse_structured_weight_adjustment,
)
import importlib
import sys
import types

from .runtime import (
    common as _runtime_common,
    bootstrap as _runtime_bootstrap,
    ingest as _runtime_ingest,
    capture_outbound as _runtime_capture_outbound,
    dispatchers as _runtime_dispatchers,
    bridge as _runtime_bridge,
    providers as _runtime_providers,
    summaries as _runtime_summaries,
    distillation as _runtime_distillation,
    prefix_freeze as _runtime_prefix_freeze,
    tools as _runtime_tools,
    maintenance as _runtime_maintenance,
    injection as _runtime_injection,
    routing as _runtime_routing,
    companion as _runtime_companion,
)
from .runtime.common import (
    GROUP_REGULARS_PREFIX_FOOTER,
    GROUP_REGULARS_PREFIX_HEADER,
    MemoryRouteDecision,
    SlotSearchOutcome,
    USER_MEMORY_SUMMARY_VERSION,
    _CORE_MEMORY_TOOL_CONTRACT,
    _CORE_MEMORY_TOOL_CONTRACT_FOOTER,
    _CORE_MEMORY_TOOL_CONTRACT_HEADER,
    _CORE_MEMORY_TOOL_CONTRACT_PROACTIVE,
    _FrozenCoreMemorySnapshot,
    _FrozenGroupRegularsSnapshot,
    _GROUP_PROMPT_CONTROL_RE,
    _HOOK_STAGE_TIMER,
    _HookStageTimer,
    _LARGE_DIGEST_CACHE_MAX_BYTES,
    _LARGE_DIGEST_CACHE_MAX_ENTRIES,
    _LARGE_DIGEST_ENTRY_MAX_BYTES,
    _LARGE_DIGEST_STR_LIMIT,
    _LARGE_STR_DIGEST_CACHE,
    _LARGE_STR_DIGEST_LOCK,
    _RECALL_EMPTY_HINT,
    _RECALL_EMPTY_HINT_V2,
    _RECALL_GUIDANCE_FOOTER,
    _RECALL_GUIDANCE_HEADER,
    _RECALL_STATIC_GUIDANCE,
    _RECALL_STATIC_GUIDANCE_V2,
    _RECENT_FACT_ASSERTION_MARKERS,
    _RECENT_FACT_PATTERNS,
    _RECONSTRUCTION_ACTIONS,
    _RECONSTRUCTION_CONTRACT_FOOTER,
    _RECONSTRUCTION_CONTRACT_HEADER,
    _RECONSTRUCTION_DYNAMIC_FOOTER,
    _RECONSTRUCTION_DYNAMIC_HEADER,
    _RECONSTRUCTION_GUIDANCE_FOOTER,
    _RECONSTRUCTION_GUIDANCE_HEADER,
    _RECONSTRUCTION_STATIC_GUIDANCE,
    _RECONSTRUCTION_TOOL_NAMES,
    _RECONSTRUCTION_TURN_GUIDANCE,
    _REMEMBER_TOOL_CONTRACT,
    _REMEMBER_TOOL_CONTRACT_FOOTER,
    _REMEMBER_TOOL_CONTRACT_HEADER,
    _RULE_PROFILE_MEMORY_TYPES,
    _TURN_INJECTION_MEMO,
    _TURN_RETRIEVAL_PATH_INFO,
    _TURN_TIMELINE_CACHE,
    _TURN_TRACE_UNSET,
    _USER_MEMORY_CONVERSATION_TYPES,
    _USER_MEMORY_PREFERENCE_TYPES,
    _USER_MEMORY_PROFILE_TYPES,
    _USER_MEMORY_RELATIONSHIP_TYPES,
    _cached_large_str_sha256,
    _canonical_history_digest,
    _canonicalize_digest_value,
    _checkpoint_id_from_content,
    _clear_large_str_digest_cache,
    _is_large_or_data_uri,
    _is_static_begin_dialog_context_item,
    _read_event_extra,
    _recall_empty_hint,
    _recall_static_guidance,
    extract_context_checkpoint_ids,
    extract_explicit_rollback_directive,
    extract_llm_checkpoint_id,
    sanitize_group_prompt_token,
)
from .runtime.bootstrap import ServiceBootstrapMixin
from .runtime.ingest import ServiceIngestMixin
from .runtime.capture_outbound import ServiceOutboundCaptureMixin
from .runtime.dispatchers import ServiceDispatchersMixin
from .runtime.bridge import ServiceBridgeMixin
from .runtime.providers import ServiceProvidersMixin
from .runtime.summaries import ServiceSummariesMixin
from .runtime.distillation import ServiceDistillationMixin
from .runtime.prefix_freeze import ServicePrefixFreezeMixin
from .runtime.tools import ServiceToolsMixin
from .runtime.maintenance import ServiceMaintenanceMixin
from .runtime.injection import ServiceInjectionMixin
from .runtime.routing import ServiceRoutingMixin
from .runtime.companion import ServiceCompanionMixin

_RUNTIME_SUBMODULES: tuple[types.ModuleType, ...] = (
    _runtime_common,
    _runtime_bootstrap,
    _runtime_ingest,
    _runtime_capture_outbound,
    _runtime_dispatchers,
    _runtime_bridge,
    _runtime_providers,
    _runtime_summaries,
    _runtime_distillation,
    _runtime_prefix_freeze,
    _runtime_tools,
    _runtime_maintenance,
    _runtime_injection,
    _runtime_routing,
    _runtime_companion,
)
_LIVE_COMMON_STATE_ATTRS: frozenset[str] = frozenset({"_LARGE_STR_DIGEST_CACHE_BYTES"})


class MemoryCompanionService(
    ServiceBootstrapMixin,
    ServiceIngestMixin,
    ServiceOutboundCaptureMixin,
    ServiceDispatchersMixin,
    ServiceBridgeMixin,
    ServiceProvidersMixin,
    ServiceSummariesMixin,
    ServiceDistillationMixin,
    ServicePrefixFreezeMixin,
    ServiceToolsMixin,
    ServiceMaintenanceMixin,
    ServiceInjectionMixin,
    ServiceRoutingMixin,
    ServiceCompanionMixin,
    SummaryAdmissionMethods,
    SummaryStatusMethods,
):
    """Memory Companion service facade composed of vertical runtime mixins."""

    KG_INDEXED_VERSION = "kg-v2"
    _FROZEN_CORE_MEMORY_MAX = 512
    _FROZEN_CORE_MEMORY_IDLE_SECONDS = 1800.0
    _OBSERVE_QUEUE_MAX_PER_SESSION = 64
    _OBSERVE_INLINE_TIMEOUT_SECONDS = 0.04
    _SCOPE_CONTROL_FEATURES = frozenset({"capture", "recall", "topology"})
    # Token statistics are rewritten at most this often; the document grows to
    # several megabytes, so an unbounded write per provider call would dominate
    # the hook budget. Shutdown paths flush dirty state via _close_json_writers.
    _TOKEN_USAGE_SAVE_INTERVAL_SECONDS = 30.0
    _TOKEN_USAGE_MAX_HOUR_BUCKETS = 336
    # How often the worker thread compares the stored revision and rebuilds the
    # in-process ACL projection.  The hot read never touches the database, so a
    # missed write-path update self-heals within one interval.
    _ACL_RECONCILE_INTERVAL_SECONDS = 60.0
    _MAINTENANCE_BARRIER_INFO_DELAY_SECONDS: float = 60.0
    _MAINTENANCE_BARRIER_INFO_INTERVAL_SECONDS: float = 60.0
    _RECENT_WITHDRAWN_TTL_SECONDS = 300.0
    _RECENT_WITHDRAWN_MAX_ENTRIES = 512
    _MEMORY_RECALL_EMOTION_COOLDOWN_SECONDS = 21600.0
    _MEMORY_RECALL_EMOTION_COOLDOWN_MAX = 4096
    _SUMMARY_INTERACTION_EVENT_TYPES = frozenset({
        "hurt", "apology", "comfort", "praise", "intimacy", "play", "boundary",
    })
    _RECALL_TOOL_MAX_JSON_CHARS = 12000
    _RECALL_TOOL_ITEM_CONTENT_MAX_CHARS = 600
    _RECALL_TOOL_ITEM_EVIDENCE_MAX_CHARS = 240
    _SOURCE_FALLBACK_BUDGET = 2
    _RECONSTRUCTION_HARD_STEP_CEILING = 8
    _SENSITIVITY_RANK = {"internal": 0, "private": 1, "restricted": 2}
    _VALID_MEMORY_REACTIONS = frozenset({
        "corrected", "denied", "awkward", "comforted", "touched", "nostalgic", "accepted",
    })
    _PHASES = ["acquaintance", "familiar", "close", "intimate", "deeply_bonded"]
    _PHASE_THRESHOLDS = [0.0, 0.20, 0.45, 0.65, 0.85]
    _PHASE_MOMENTUM_MAX = 1.0
    _PHASE_MOMENTUM_MIN = -0.3
    _RELATIONSHIP_TOUCH_HISTORY_LIMIT = 256
    _ADDRESS_TERMS = {
        "formal": ["你好", "请问", "麻烦", "您好"],
        "casual": ["嘿", "哈喽", "hi", "hello", "喂"],
        "intimate": ["亲爱的", "宝贝", "宝宝", "老公", "老婆", "哥哥", "姐姐", "笨蛋", "傻瓜", "猪猪"],
        "playful": ["小子", "丫头", "笨蛋", "大笨蛋", "小可爱"],
    }
    # Bot-side address suggestions based on relationship phase
    _BOT_ADDRESS_SUGGESTIONS = {
        "acquaintance": {
            "tone": "礼貌自然",
            "hint": "你们还不太熟，用自然的语气称呼对方名字或“你”就好，不要太亲昵也不要太疏远。",
        },
        "familiar": {
            "tone": "轻松友好",
            "hint": "你们已经比较熟了，可以用更轻松的方式称呼对方，偶尔用昵称或缩写名字。",
        },
        "close": {
            "tone": "温暖亲近",
            "hint": "你们关系很近了，可以用温暖的方式称呼对方，比如“你呀”、“笨蛋”这种带着善意的词，自然地用名字缩写或昵称。",
        },
        "intimate": {
            "tone": "亲密柔软",
            "hint": "你们关系很亲密，可以用柔软的方式称呼对方，像“宝贝”、“亲爱的”这种词在自然的时候可以用，但不要刻意。",
        },
        "deeply_bonded": {
            "tone": "默契无间",
            "hint": "你们之间已经不需要刻意称呼了，用只有你们才懂的称呼或昵称，语气里带着只有彼此才理解的默契。",
        },
    }


_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "BindingTarget": (".migration_livingmemory", "BindingTarget"),
    "CorrectionCascadeCoordinator": (".correction_cascade", "CorrectionCascadeCoordinator"),
    "ForegroundLinkedLeaseVerification": (".companion_linkage", "ForegroundLinkedLeaseVerification"),
    "HistoricalChatImporter": (".chat_import", "HistoricalChatImporter"),
    "LivingMemoryMigrator": (".migration_livingmemory", "LivingMemoryMigrator"),
    "LivingMemoryOrphanRepairer": (".livingmemory_repair", "LivingMemoryOrphanRepairer"),
    "MemoryAuditManager": (".audit", "MemoryAuditManager"),
    "MemoryPerformancePlan": (".performance_tuning", "MemoryPerformancePlan"),
    "PRESET_LABELS": (".operations", "PRESET_LABELS"),
    "PortableMemoryArchive": (".operations", "PortableMemoryArchive"),
    "PortraitService": (".portrait_service", "PortraitService"),
    "QQHistoryReader": (".qq_history", "QQHistoryReader"),
    "RerankCircuitBreaker": (".retrieval", "RerankCircuitBreaker"),
    "RetrievalEngine": (".retrieval", "RetrievalEngine"),
    "apply_first_person_verdict": (".first_person_verifier", "apply_first_person_verdict"),
    "apply_preset": (".operations", "apply_preset"),
    "bounded_cache_bytes": (".vector_search", "bounded_cache_bytes"),
    "build_operational_report": (".operations", "build_operational_report"),
    "build_performance_config_updates": (".performance_tuning", "build_performance_config_updates"),
    "consolidate_core_memories": (".core_memory_consolidator", "consolidate_core_memories"),
    "detect_preset": (".operations", "detect_preset"),
    "event_query_rejected": (".event_query", "rejected"),
    "extract_recent_turns_from_context": (".multi_turn_window", "extract_recent_turns_from_context"),
    "is_durable_personal_assertion": (".first_person_verifier", "is_durable_personal_assertion"),
    "is_transient_provider_failure": (".retrieval", "is_transient_provider_failure"),
    "persist_runtime_config": (".operations", "persist_runtime_config"),
    "pull_foreground_linked_memories_with_verification": (".companion_linkage", "pull_foreground_linked_memories_with_verification"),
    "query_events": (".event_query", "query_events"),
    "resolve_performance_plan": (".performance_tuning", "resolve_performance_plan"),
    "verify_first_person_assertions": (".first_person_verifier", "verify_first_person_assertions"),
}


_LAZY_ORIG: dict[str, Any] = {}


class _ServiceFacadeModule(types.ModuleType):
    """Propagate module-level monkeypatches on core.service to runtime & lazy source modules."""

    def __getattr__(self, name: str) -> Any:
        if name in _LIVE_COMMON_STATE_ATTRS:
            return getattr(_runtime_common, name)
        spec = _LAZY_EXPORTS.get(name)
        if spec is None:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        mod = importlib.import_module(spec[0], __package__)
        value = getattr(mod, spec[1]) if spec[1] else mod
        super().__setattr__(name, value)
        return value

    def __setattr__(self, name: str, value: Any) -> None:
        if name in _LIVE_COMMON_STATE_ATTRS:
            setattr(_runtime_common, name, value)
            return
        super().__setattr__(name, value)
        for _submod in _RUNTIME_SUBMODULES:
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
            delattr(_runtime_common, name)
            return
        super().__delattr__(name)
        for _submod in _RUNTIME_SUBMODULES:
            if name in _submod.__dict__:
                delattr(_submod, name)
        spec = _LAZY_EXPORTS.get(name)
        if spec is not None and spec[1] and name in _LAZY_ORIG:
            setattr(importlib.import_module(spec[0], __package__), spec[1], _LAZY_ORIG.pop(name))

    def __dir__(self) -> list[str]:
        return sorted(set(super().__dir__()) | set(_LAZY_EXPORTS) | set(_LIVE_COMMON_STATE_ATTRS))


sys.modules[__name__].__class__ = _ServiceFacadeModule

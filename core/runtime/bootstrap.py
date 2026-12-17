"""Service initialization, performance tuning, timezone/persona/gate resolution, provenance/chat-import facades, DB init, resummarize, mutation ledger, and shutdown."""
from __future__ import annotations
import asyncio
import inspect
import secrets
import threading
import time
from collections import OrderedDict
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from ..astrbot_compat import logger
from ..backup_manager import clamp_backup_max_total_mb, clamp_backup_retention_days
from ..classifier import MemoryClassifier
from ..config import ConfigView
from ..context_orchestrator import RetrievalIntentBuilder
from ..group_capture_window import GroupCaptureWindow
from ..identity import IdentityResolver, maybe_await
from ..importance import ImportanceEvaluator
from ..injection import InjectionComposer
from ..json_persistence import BackgroundJsonWriter
from ..local_time import bind_timezone_provider
from ..memory_revision import memory_ref
from ..models import MemoryRecord, SessionContext, clean_text, json_dumps
from ..prompt_overrides import PromptOverrideStore
from ..provenance import observed_from_companion_snapshot
from ..provenance_store import ProvenanceLedger, load_or_create_integrity_key
from ..query_session import precompile_query_tool_schemas
from ..recall_gate import HybridRecallGate
from ..reply_chain import ReplyChainResolver
from ..scoped_store import ScopedStore
from ..store import MemoryStore, normalize_vector_precision
from ..structured_llm import (
    DEFAULT_STRUCTURED_OUTPUT_MODE,
    DEFAULT_SUMMARY_THINKING_MODE,
    normalize_structured_output_mode,
    normalize_thinking_mode,
)
from ..summarizer import MemorySummarizer, SummaryFormatError
from ..summary_admission import SummaryAdmission
from ..write_gates import (
    DEFAULT_ASYNC_SUMMARY_GATE_TIMEOUT_SECONDS,
    DEFAULT_WRITE_GATE_ENGINE,
    MemoryWriteGates,
    normalize_write_gate_engine,
    resolve_write_gate_async_timeout_seconds,
)
from .common import (
    _FrozenCoreMemorySnapshot,
    _FrozenGroupRegularsSnapshot,
    _HookStageTimer,
    _RULE_PROFILE_MEMORY_TYPES,
    _TURN_TIMELINE_CACHE,
    _TURN_TRACE_UNSET,
    _clear_large_str_digest_cache,
)


class ServiceBootstrapMixin:
    """Service initialization, performance tuning, timezone/persona/gate resolution, provenance/chat-import facades, DB init, resummarize, mutation ledger, and shutdown."""

    def performance_plan(self) -> MemoryPerformancePlan:
        """Resolve the current 12-parameter performance plan (preset + sparse overrides + Anti-OOM)."""
        from ..performance_tuning import resolve_performance_plan
        plan = resolve_performance_plan(self.config)
        self._performance_plan = plan
        return plan

    def _configured_vector_precision(self) -> str:
        return normalize_vector_precision(self.performance_plan().vector_precision)

    def _sync_store_vector_precision(self) -> str:
        precision = self._configured_vector_precision()
        self.store.vector_storage_precision = precision
        return precision

    def _performance_db_summary_sync(self) -> dict[str, Any]:
        files = self.store._database_file_snapshot()
        primary_total = (
            int(files.get("db_bytes", 0))
            + int(files.get("wal_bytes", 0))
            + int(files.get("shm_bytes", 0))
        )
        scoped_bytes = 0
        try:
            scoped_health = self.scoped_store.health_snapshot()
            if isinstance(scoped_health, dict):
                scoped_bytes = int(scoped_health.get("total_bytes", 0) or 0)
        except Exception:
            scoped_bytes = 0
        return {
            "primary_db_bytes": int(files.get("db_bytes", 0)),
            "wal_bytes": int(files.get("wal_bytes", 0)),
            "shm_bytes": int(files.get("shm_bytes", 0)),
            "primary_total_bytes": primary_total,
            "scoped_total_bytes": scoped_bytes,
            "grand_total_bytes": primary_total + scoped_bytes,
        }

    def refresh_performance_tuning(self) -> dict[str, Any]:
        """Hot-apply the active performance plan to store PRAGMAs, read pool, and runtime knobs."""
        from ..vector_search import bounded_cache_bytes
        plan = self.performance_plan()
        store_reload = self.store.apply_performance_plan(plan)
        self.store.vector_snapshot_cache_bytes = bounded_cache_bytes(
            plan.vector_snapshot_cache_mb
        )
        self._background_grace_seconds = max(0, int(plan.background_grace_seconds))
        next_concurrency = max(1, int(plan.embedding_background_concurrency))
        if next_concurrency != getattr(self, "_embedding_background_concurrency", 0):
            self._embedding_background_concurrency = next_concurrency
            self._embedding_background_semaphore = asyncio.Semaphore(next_concurrency)
        self._retrieval_result_cache.clear()
        return {
            **store_reload,
            "vector_snapshot_cache_mb": plan.vector_snapshot_cache_mb,
            "embedding_background_concurrency": next_concurrency,
            "wal_checkpoint_min_bytes": plan.wal_checkpoint_min_bytes,
            "hook_request_budget_seconds": plan.hook_request_budget_seconds,
            "recall_latency_budget_ms": plan.recall_latency_budget_ms,
        }

    async def get_performance_tuning_snapshot(self) -> dict[str, Any]:
        """Return hardware detection, active 5-tier plan, sparse overrides, and DB size summary."""
        plan = self.performance_plan()
        try:
            db_summary = await self._run_store_sync(self._performance_db_summary_sync)
        except Exception:
            db_summary = {}
        return plan.to_api_payload(db_summary=db_summary)

    async def apply_performance_tuning(
        self,
        *,
        profile: str | None = None,
        overrides: dict[str, Any] | None = None,
        preserve_overrides: bool = True,
        reset_overrides: bool = False,
    ) -> dict[str, Any]:
        """Persist performance profile/overrides and hot-reload store and runtime parameters."""
        from ..operations import persist_runtime_config
        from ..performance_tuning import build_performance_config_updates
        raw = self.config.raw
        if not isinstance(raw, dict):
            raise RuntimeError("runtime config is not writable")
        updated, plan = build_performance_config_updates(
            raw,
            profile=profile,
            overrides=overrides,
            preserve_overrides=preserve_overrides,
            reset_overrides=reset_overrides,
        )
        config_path = persist_runtime_config(raw, updated)
        hot_reload = self.refresh_performance_tuning()
        hot_reload["config_path"] = config_path
        try:
            db_summary = await self._run_store_sync(self._performance_db_summary_sync)
        except Exception:
            db_summary = {}
        return plan.to_api_payload(db_summary=db_summary, hot_reload=hot_reload)

    async def _recent_timeline_cached(
        self,
        *,
        limit: int,
        scope: str = "",
        session_id: str = "",
        entity_id: str = "",
        bot_id: str = "",
    ) -> list[dict[str, Any]]:
        """Share recent_timeline reads within a single LLM turn without cross-turn staleness."""
        need = max(1, int(limit or 1))
        cache = _TURN_TIMELINE_CACHE.get()
        if cache is None:
            return await self.store.recent_timeline(
                limit=need,
                scope=scope,
                session_id=session_id,
                entity_id=entity_id,
                bot_id=bot_id,
            )
        norm_scope = clean_text(scope, 40)
        norm_session = clean_text(session_id, 160)
        norm_entity = clean_text(entity_id, 120)
        norm_bot = clean_text(bot_id, 120)
        key = (norm_scope, norm_session, norm_entity, norm_bot)
        cached = cache.get(key)
        if cached is not None and cached[0] >= need:
            return list(cached[1][:need])
        if norm_bot:
            unfiltered = cache.get((norm_scope, norm_session, norm_entity, ""))
            if unfiltered is not None and unfiltered[0] >= need:
                unfiltered_limit, unfiltered_rows = unfiltered
                filtered = [
                    row
                    for row in unfiltered_rows
                    if clean_text(row.get("bot_id"), 120) in {"", norm_bot}
                ]
                if len(filtered) >= need or len(unfiltered_rows) < unfiltered_limit:
                    cache[key] = (max(need, len(filtered)), filtered)
                    return list(filtered[:need])
        fetch_limit = max(need, 24)
        rows = await self.store.recent_timeline(
            limit=fetch_limit,
            scope=scope,
            session_id=session_id,
            entity_id=entity_id,
            bot_id=bot_id,
        )
        rows_list = list(rows)
        cache[key] = (fetch_limit, rows_list)
        return list(rows_list[:need])

    def _host_timezone_name(self) -> str:
        """Read AstrBot's global ``timezone`` for the plugin's wall clock.

        AstrBot is the single owner of this setting and other plugins read the
        same value, so mirroring it keeps memory summaries and time queries
        aligned with the rest of the deployment.
        """
        context = getattr(self, "context", None)
        getter = getattr(context, "get_config", None)
        if not callable(getter):
            return ""
        try:
            config = getter()
        except Exception:
            return ""
        if config is None:
            return ""
        try:
            value = config.get("timezone") if hasattr(config, "get") else getattr(config, "timezone", "")
        except Exception:
            return ""
        return clean_text(value, 80)

    def __init__(
        self,
        *,
        context: Any,
        config: Any,
        plugin_root: Path,
        data_dir: Path,
        defer_database_initialization: bool = False,
        plugin_version: str = "",
    ):
        from ..audit import MemoryAuditManager
        from ..chat_import import HistoricalChatImporter
        from ..livingmemory_repair import LivingMemoryOrphanRepairer
        from ..migration_livingmemory import LivingMemoryMigrator
        from ..operations import PortableMemoryArchive
        from ..performance_tuning import MemoryPerformancePlan, resolve_performance_plan
        from ..portrait_service import PortraitService
        from ..qq_history import QQHistoryReader
        from ..retrieval import RerankCircuitBreaker
        from ..vector_search import bounded_cache_bytes
        self.context = context
        self.config = ConfigView(config)
        self.plugin_root = Path(plugin_root)
        self.data_dir = Path(data_dir)
        self.plugin_version = clean_text(plugin_version, 64)
        # The host owns the wall-clock timezone; bind it before any time-based
        # work so summaries and queries use the same zone as AstrBot itself.
        bind_timezone_provider(self._host_timezone_name)

        # 启动宽限期：插件加载后的前 N 秒内暂缓创建任何后台任务，
        # 避开 AstrBot 核心加载完插件后执行的 SQLAlchemy 连接池迁移窗口，
        # 防止插件后台线程的高频 DB 并发撞上核心 deque 迭代（RuntimeError: deque mutated during iteration）。
        self._service_created_at = time.monotonic()
        self._performance_plan: MemoryPerformancePlan = resolve_performance_plan(self.config)
        self._background_grace_seconds = max(
            0,
            int(self._performance_plan.background_grace_seconds),
        )

        self.store = MemoryStore(
            self.data_dir / "memory_companion.db",
            performance_plan=self._performance_plan,
            plugin_version=self.plugin_version,
            backup_max_total_mb=clamp_backup_max_total_mb(
                self.config.int("maintenance.backup_max_total_mb", 512)
            ),
            backup_retention_days=clamp_backup_retention_days(
                self.config.int("maintenance.backup_retention_days", 7)
            ),
            backup_dir=clean_text(self.config.get("maintenance.backup_dir", ""), 400),
        )
        self._sync_store_vector_precision()
        self.store.vector_snapshot_cache_bytes = bounded_cache_bytes(
            self._performance_plan.vector_snapshot_cache_mb
        )
        self.scoped_store = ScopedStore(
            self.data_dir / "req041_scoped.db",
            initialize=False,
        )
        self._database_init_lock = threading.Lock()
        self._database_initialized = False
        self._database_init_task: asyncio.Task[bool] | None = None
        self._capture_init_task: asyncio.Task[Any] | None = None
        if not defer_database_initialization:
            try:
                self._initialize_database_sync()
            except BaseException:
                self.store.close()
                self.scoped_store.close()
                raise
        self.portraits = PortraitService(self.store, self.config)

        self.identity = IdentityResolver(
            self._resolve_default_bot_id,
            self._resolve_default_persona_id,
        )
        self.reply_chain = ReplyChainResolver()
        self.intent_builder = RetrievalIntentBuilder()
        self._query_vector_cache: dict[Any, tuple[float, list[float]]] = {}
        self._last_blocked_index: dict[str, list[dict[str, str]]] = {}
        self._last_stage_timings_ms: dict[str, float] = {}
        self._last_intent_profile: dict[str, Any] = {}
        self._rerank_circuit_breaker = RerankCircuitBreaker()
        self._hook_persistence_tasks: set[asyncio.Task[Any]] = set()
        self.classifier = MemoryClassifier(
            capture_min_chars=self.config.int("memory_capture.capture_min_chars", 2)
        )
        self.injection = InjectionComposer()
        # 拟人化注入（memory_humanization.*）走运行期配置提供者：
        # 面板改配置即时生效，无需重建注入器。enabled=false 时注入器
        # 所有 humanize 分支保持旧行为。
        self.injection.set_humanize_config_provider(
            lambda dotted, default: self.config.get(dotted, default)
        )
        self.prompt_overrides = PromptOverrideStore(self.data_dir)
        self.summarizer = MemorySummarizer(
            max_input_chars=self.config.int("memory_summary.max_input_chars", 6000),
            max_summary_chars=self.config.int("memory_summary.max_summary_chars", 1200),
            provider_timeout_seconds=self.config.int("memory_summary.provider_timeout_seconds", 300),
            request_max_retries=self.config.int("memory_summary.request_max_retries", 2),
            prompt_override_provider=self.prompt_overrides.get_effective,
            structured_output_mode_provider=self._structured_output_mode,
            thinking_mode_provider=self._summary_thinking_mode,
        )
        self.importance = ImportanceEvaluator(
            mention_policy_relax=self.config.bool("memory_capture.relax_mention_policy", False)
        )
        self._summary_locks: dict[str, asyncio.Lock] = {}
        self._summary_admission = SummaryAdmission(self.data_dir / "summary_admission.json")
        self._summary_lock_ts: dict[str, float] = {}
        self._summary_workers: dict[str, asyncio.Task[Any]] = {}
        self._summary_coalesce_timers: dict[str, asyncio.Task[Any]] = {}
        precompile_query_tool_schemas(self)
        self._summary_recovery_task: asyncio.Task[Any] | None = None
        self._summary_recovery_cursor: str = ""
        self._summary_prefer_old: dict[str, bool] = {}
        self._summary_recovery_status: dict[str, Any] = {
            "state": "idle",
            "last_error": "",
            "last_completed_at": "",
            "last_scheduled": 0,
            "last_skipped": 0,
        }
        self._summary_pending: set[str] = set()
        self._summary_pending_contexts: dict[str, SessionContext] = {}
        self._summary_pending_reasons: dict[str, str] = {}
        self._summary_lock_last_cleanup: float = time.monotonic()
        self._SUMMARY_LOCK_TTL: float = 600.0  # 10 minutes
        self._decay_lock = asyncio.Lock()
        self._core_distill_lock = asyncio.Lock()
        self._core_consolidator_lock = asyncio.Lock()
        self._core_memory_mutation_seq: int = 0
        self._core_distill_dirty_lock = threading.RLock()
        self._core_distill_dirty_queue: set[str] = set()
        self._core_distill_last_revision: str = ""
        self._core_distill_startup_revision: str = (
            self.store._memory_revision_sync() if self._database_initialized else "0"
        )
        self._db_optimize_lock = asyncio.Lock()
        self._backup_lock = asyncio.Lock()
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._portrait_dispatch_task: asyncio.Task[Any] | None = None
        self._core_consolidator_task: asyncio.Task[Any] | None = None
        self._maintenance_dispatch_task: asyncio.Task[Any] | None = None
        self._summary_drain_task: asyncio.Task[Any] | None = None
        self._summary_drain_status: dict[str, Any] = {
            "state": "idle",
            "last_error": "",
            "last_completed_at": "",
            "last_result": "",
        }
        self._maintenance_dispatch_status: dict[str, Any] = {
            "state": "idle",
            "last_error": "",
            "last_completed_at": "",
        }
        self._wal_checkpoint_task: asyncio.Task[Any] | None = None
        self._wal_checkpoint_status: dict[str, Any] = {
            "state": "idle",
            "last_error": "",
            "last_completed_at": "",
            "last_result": {},
        }
        self._acl_reconcile_task: asyncio.Task[Any] | None = None
        self._acl_reconcile_status: dict[str, Any] = {
            "state": "idle",
            "last_error": "",
            "last_completed_at": "",
            "last_revision": "",
            "last_changed": False,
        }
        self._portrait_dispatch_status: dict[str, Any] = {
            "state": "idle",
            "last_run_day": "",
            "last_result": "",
            "last_completed_at": "",
        }
        self._core_consolidator_status: dict[str, Any] = {
            "state": "idle",
            "last_run_day": "",
            "last_msg_at": "",
            "last_result": "",
            "last_completed_at": "",
        }
        self._closing = False
        self.capture = None
        if self._database_initialized:
            from ..capture_runtime import CaptureRuntime
            self.capture = CaptureRuntime(self)
        self._closed = False
        self._embedding_backfill_inflight: set[str] = set()
        self._embedding_memory_inflight: set[str] = set()
        self._embedding_backfill_last_run: dict[str, float] = {}
        self._embedding_backfill_offsets: dict[str, int] = {}
        self._embedding_background_concurrency = max(
            1, int(self._performance_plan.embedding_background_concurrency)
        )
        self._embedding_background_semaphore = asyncio.Semaphore(
            self._embedding_background_concurrency
        )
        # 前台来源语义查询等待槽位时，后台建库主动让步，避免历史回填长期占满
        # 共享 embedding 并发额度。
        self._source_semantic_query_waiters = 0
        self._source_semantic_inflight: set[str] = set()
        self._source_semantic_pending_sources: dict[str, set[str]] = {}
        self._source_semantic_tasks: dict[str, asyncio.Task[Any]] = {}
        self._source_semantic_context_keys: dict[str, str] = {}
        self._source_semantic_status: dict[str, Any] = {
            "state": "disabled", "last_error": "", "last_run_at": "", "last_generation": "",
        }
        # 全局摘要调用并发上限（#10）：每会话 worker 并行调 provider 会压垮
        # 模型网关，默认串行化所有后台阶段性总结的 provider 调用。
        self._summary_call_semaphore = asyncio.Semaphore(
            max(1, self.config.int("memory_summary.max_concurrent_calls", 1))
        )
        self._embedding_provider_warned: set[str] = set()
        self._retrieval_path_info_var: ContextVar[Any] = ContextVar(
            f"mc_retrieval_path_info_{id(self)}", default=_TURN_TRACE_UNSET
        )
        self._last_retrieval_path_info_fallback: dict[str, Any] | None = {}
        self._recall_gate_trace_var: ContextVar[Any] = ContextVar(
            f"mc_recall_gate_trace_{id(self)}", default=_TURN_TRACE_UNSET
        )
        self._last_recall_gate_trace_fallback: dict[str, Any] = {}
        self._recall_gate_traces_by_session: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self.recall_gate = HybridRecallGate(self.config, context=self.context)
        self._hook_stage_timer: _HookStageTimer | None = None
        self._retrieval_result_cache: dict[str, dict[str, Any]] = {}
        self._retrieval_result_cache_stats: dict[str, int] = {"hits": 0, "misses": 0, "evictions": 0}
        self._RETRIEVAL_RESULT_CACHE_TTL: float = 45.0
        self._RETRIEVAL_RESULT_CACHE_MAX: int = 128
        # 注入结果 TTL 缓存（§3.5）：同一会话短时间连续提问的注入包变化很小，
        # 命中缓存可毫秒级注入，避免重复检索与编排。
        self._injection_cache: dict[str, tuple[float, str, str]] = {}
        # 注入缓存是派生投影：数据 revision 变化后必须整体失效。注册到 store
        # 的失效广播里，而不是让每个缓存各自记得去比对 revision。
        self.store.register_invalidation("injection", self._injection_cache.clear)
        self._person_card_cache: dict[tuple[Any, ...], tuple[float, str, str]] = {}
        self.store.register_invalidation("person_card", self._invalidate_person_card_cache)
        self._person_weight_refresh_pending: OrderedDict[tuple[str, str, str], float] = OrderedDict()
        self._person_weight_refresh_last_at: dict[tuple[str, str, str], float] = {}
        self._person_weight_refresh_task: asyncio.Task[Any] | None = None
        self._person_weight_refresh_wakeup: asyncio.Event | None = None
        self._person_weight_refresh_flush_requested: bool = False
        self._person_weight_refresh_total_refreshed: int = 0
        self._person_weight_refresh_debounce_seconds: float = 0.25
        self._person_weight_refresh_min_interval_seconds: float = 5.0
        self._frozen_core_memory_lock = threading.RLock()
        self._frozen_core_memory_cache: OrderedDict[tuple[Any, ...], _FrozenCoreMemorySnapshot] = OrderedDict()
        self._frozen_group_regulars_cache: OrderedDict[tuple[Any, ...], _FrozenGroupRegularsSnapshot] = OrderedDict()
        self._frozen_core_session_personas: OrderedDict[str, set[str]] = OrderedDict()
        self._frozen_core_generation = 0
        from ..group_roster import GroupRosterProvider

        self.group_roster = GroupRosterProvider()
        register_core_inv = getattr(self.store, "register_core_memory_invalidation", None)
        if callable(register_core_inv):
            register_core_inv("frozen_core_memory", self._on_store_core_memory_mutation)
        self._observe_queues: dict[str, asyncio.Queue[tuple[Any, asyncio.Future[None]]]] = {}
        self._observe_workers: dict[str, asyncio.Task[Any]] = {}
        self._group_capture_window = GroupCaptureWindow()
        self._sleep_state_cache: dict[str, Any] | None = None
        self.store.register_invalidation("query_vector", self._query_vector_cache.clear)
        self.store.register_invalidation("retrieval_result", self._retrieval_result_cache.clear)
        self._reconstruction_states: dict[str, dict[str, Any]] = {}
        self._query_generation = secrets.token_hex(8)
        self._reconstruction_lock = asyncio.Lock()
        self._reconstruction_last_cleanup: float = 0.0
        self._RECONSTRUCTION_STATE_TTL: float = 600.0
        self._RECONSTRUCTION_STATE_MAX: int = 512
        self.migrator = LivingMemoryMigrator(self.store, self.plugin_root, self.data_dir)
        self.livingmemory_repairer = LivingMemoryOrphanRepairer(self.store)
        self.portable_archive = PortableMemoryArchive(self.store, self.data_dir)
        self.memory_audit = MemoryAuditManager(self, self.data_dir / "memory_audits")
        self.chat_importer = HistoricalChatImporter(self)
        self.qq_history_reader = QQHistoryReader(self)
        self.sleep_state_path = self.data_dir / "memory_companion_sleep_state.json"
        self.token_usage_path = self.data_dir / "memory_companion_token_usage.json"
        self._token_usage_last_save_at: float = 0.0
        self._token_usage: dict[str, Any] = self._load_token_usage()
        self._emotional_event_queue: dict[str, list[dict[str, Any]]] = {}
        self._EMOTIONAL_EVENT_MAX_PER_SESSION = 10
        self._EMOTIONAL_EVENT_TTL = 3600.0
        self._emotional_event_last_cleanup: float = 0.0
        # Bounded per-session window-reset boundaries observed from host /reset (/new).
        # Maps normalized session_id -> (reset_at_utc, reset_wall_ts, reset_monotonic_ts).
        self._window_reset_boundaries: OrderedDict[str, tuple[datetime, float, float]] = OrderedDict()
        self._WINDOW_RESET_BOUNDARY_MAX = 2048
        self._WINDOW_RESET_BOUNDARY_TTL = 24 * 3600.0
        # Bounded short-window idempotent dedupe guard for outbound assistant captures.
        # Maps (session_id, "assistant", target_sender_id, normalized_text) -> monotonic_ts.
        self._recent_outgoing_dedupe: OrderedDict[tuple[str, str, str, str], float] = OrderedDict()
        self._OUTGOING_CAPTURE_DEDUPE_TTL = 10.0
        self._OUTGOING_CAPTURE_DEDUPE_MAX = 1024
        self._memory_recall_emotion_cooldown: dict[tuple[str, str, str], float] = {}
        self._relationship_phase_state: dict[str, dict[str, Any]] = {}
        self._RELATIONSHIP_PHASE_FILE = self.data_dir / "memory_companion_relationship_phase.json"
        self._RELATIONSHIP_PHASE_STATE_TTL = 180 * 86400.0
        self._RELATIONSHIP_PHASE_STATE_MAX = 4096
        self._relationship_phase_last_cleanup: float = 0.0
        self._load_relationship_phase_state()
        # P11：账本带密钥哈希链（密钥落在 data 目录、尽量 0600）。
        # 取不到密钥也不报错：退化成空密钥链，仍能发现改/删/截断。
        try:
            _provenance_key = load_or_create_integrity_key(self.data_dir / "provenance_ledger.key")
        except Exception:  # pragma: no cover - 极端只读环境
            _provenance_key = b""
        self.provenance_ledger = ProvenanceLedger(
            self.data_dir / "provenance_ledger.json", integrity_key=_provenance_key
        )
        self._last_p5_gate_status: dict[str, Any] = {"state": "disabled", "enabled": False}

    def _resolve_default_bot_id(self, _event: Any = None) -> str:
        """Return a Bot ID only when the runtime exposes one unambiguous value."""
        ids: set[str] = set()

        def add(value: Any) -> None:
            value = clean_text(value, 120)
            if value and value.casefold() not in {"self", "bot", "bot_self", "unknown"}:
                ids.add(value)

        context = self.context
        for source in (
            context,
            getattr(context, "platform_manager", None),
            getattr(_event, "message_obj", None),
            _event,
        ):
            if source is None:
                continue
            for attr in ("bot_user_id", "bot_self_id", "self_id", "client_self_id"):
                add(getattr(source, attr, ""))

        manager = getattr(context, "platform_manager", None)
        for instance in list(getattr(manager, "platform_insts", []) or []):
            for attr in ("self_id", "bot_self_id", "bot_user_id", "client_self_id"):
                add(getattr(instance, attr, ""))
            bot = getattr(instance, "bot", None)
            for attr in ("self_id", "bot_self_id", "bot_user_id"):
                add(getattr(bot, attr, ""))

        getter = getattr(context, "get_all_stars", None)
        if callable(getter):
            try:
                stars = getter() or []
            except Exception:
                stars = []
            for star in stars:
                for attr in ("bot_user_id", "bot_self_id", "self_id"):
                    add(getattr(star, attr, ""))
                star_config = getattr(star, "config", None)
                if isinstance(star_config, dict):
                    for key in ("bot_user_id", "bot_self_id", "self_id"):
                        add(star_config.get(key))

        return next(iter(ids)) if len(ids) == 1 else ""

    async def _resolve_default_persona_id(self, event: Any = None) -> str:
        """Return the persona AstrBot applies to this session, or ``""`` for none.

        ``AstrMessageEvent`` carries no persona and a single-persona companion
        leaves ``private_companion_persona_id`` unset, so the host persona has
        to come from AstrBot's persona manager.  ``get_default_persona_v3`` is
        not enough: it cannot report AstrBot's explicit "no persona" marker
        (``[%None]``) and ignores session-level persona overrides.  Resolution
        therefore uses ``resolve_selected_persona``, whose result is the persona
        the runtime actually applies and the one the write path stamps.  When no
        persona applies the id stays empty, so ``persona_context_missing``
        remains an honest diagnostic instead of being replaced by a guess.
        """
        context = getattr(self, "context", None)
        persona_manager = getattr(context, "persona_manager", None)
        if persona_manager is None:
            return ""
        umo = clean_text(getattr(event, "unified_msg_origin", ""), 200)
        provider_settings = self._persona_provider_settings(
            context, persona_manager, umo
        )
        resolver = getattr(persona_manager, "resolve_selected_persona", None)
        if callable(resolver) and umo:
            try:
                resolver_parameters = inspect.signature(resolver).parameters
                accepts_extra_keywords = any(
                    parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in resolver_parameters.values()
                )

                def supports_parameter(name: str) -> bool:
                    return accepts_extra_keywords or name in resolver_parameters

                resolver_kwargs: dict[str, Any] = {"umo": umo}
                if supports_parameter("conversation_persona_id"):
                    resolver_kwargs["conversation_persona_id"] = (
                        await self._conversation_persona_id(event, umo)
                    )
                if supports_parameter("platform_name"):
                    resolver_kwargs["platform_name"] = await self._event_platform_name(
                        event
                    )
                if supports_parameter("provider_settings"):
                    resolver_kwargs["provider_settings"] = provider_settings

                selected = await maybe_await(resolver(**resolver_kwargs))
            except Exception:
                return ""
            persona_id = selected[0] if isinstance(selected, tuple) else selected
            persona_id = clean_text(persona_id, 96)
            return "" if persona_id == "[%None]" else persona_id
        return await self._fallback_persona_id(
            persona_manager, provider_settings, umo
        )

    @staticmethod
    def _persona_provider_settings(
        context: Any, persona_manager: Any, umo: str
    ) -> dict[str, Any]:
        """Return AstrBot's ``provider_settings`` for one session, if exposed.

        Args:
            context: The AstrBot context the service was built with.
            persona_manager: The host persona manager.
            umo: Session origin used to select a per-session configuration.

        Returns:
            The provider settings mapping, or an empty mapping when the host
            does not expose one.
        """
        acm = getattr(persona_manager, "acm", None)
        for owner, name in ((context, "get_config"), (acm, "get_conf")):
            getter = getattr(owner, name, None)
            if not callable(getter):
                continue
            try:
                config = getter(umo=umo) if umo else getter()
            except TypeError:
                try:
                    config = getter(umo)
                except Exception:
                    continue
            except Exception:
                continue
            settings = config.get("provider_settings") if hasattr(config, "get") else None
            if isinstance(settings, dict):
                return settings
        return {}

    async def _conversation_persona_id(self, event: Any, umo: str) -> str | None:
        """Return the persona pinned on the session's active conversation.

        The built provider request already carries it during LLM hooks; other
        entry points read it from the host conversation manager.
        """
        get_extra = getattr(event, "get_extra", None)
        if callable(get_extra):
            try:
                request = get_extra("provider_request")
            except Exception:
                request = None
            value = getattr(getattr(request, "conversation", None), "persona_id", None)
            if value:
                return clean_text(value, 96)
        manager = getattr(getattr(self, "context", None), "conversation_manager", None)
        get_id = getattr(manager, "get_curr_conversation_id", None)
        get_conversation = getattr(manager, "get_conversation", None)
        if not umo or not callable(get_id) or not callable(get_conversation):
            return None
        try:
            conversation_id = await maybe_await(get_id(umo))
            if not conversation_id:
                return None
            conversation = await maybe_await(get_conversation(umo, conversation_id))
        except Exception:
            return None
        return clean_text(getattr(conversation, "persona_id", None), 96) or None

    @staticmethod
    def _platform_name_from_umo(event: Any) -> str:
        umo = clean_text(getattr(event, "unified_msg_origin", "") or "", 200)
        if ":" in umo:
            return clean_text(umo.split(":", 1)[0], 80).casefold()
        return ""

    @classmethod
    def _event_platform_name_sync(cls, event: Any) -> str:
        raw = clean_text(cls._call_event_sync(event, "get_platform_name"), 80).casefold()
        if raw:
            return raw
        return cls._platform_name_from_umo(event)

    @classmethod
    async def _event_platform_name(cls, event: Any) -> str:
        getter = getattr(event, "get_platform_name", None)
        if callable(getter):
            try:
                raw = clean_text(await maybe_await(getter()), 80).casefold()
                if raw:
                    return raw
            except Exception:
                pass
        return cls._platform_name_from_umo(event)

    async def _fallback_persona_id(
        self,
        persona_manager: Any,
        provider_settings: dict[str, Any],
        umo: str,
    ) -> str:
        """Resolve the configured default persona on hosts without the richer API."""
        configured = clean_text(provider_settings.get("default_personality"), 96)
        if configured == "[%None]":
            return ""
        getter = getattr(persona_manager, "get_default_persona_v3", None)
        if not callable(getter):
            return ""
        try:
            persona = await maybe_await(getter(umo=umo) if umo else getter())
        except Exception:
            return ""
        name = (
            persona.get("name")
            if isinstance(persona, dict)
            else getattr(persona, "name", "")
        )
        name = clean_text(name, 96)
        return "" if name == "[%None]" else name

    def _structured_output_mode(self) -> str:
        cfg = getattr(self, "config", None)
        getter = getattr(cfg, "get", None)
        if callable(getter):
            try:
                return normalize_structured_output_mode(
                    getter("memory_summary.structured_output_mode", DEFAULT_STRUCTURED_OUTPUT_MODE)
                )
            except Exception:
                return DEFAULT_STRUCTURED_OUTPUT_MODE
        return DEFAULT_STRUCTURED_OUTPUT_MODE

    def _summary_thinking_mode(self) -> str:
        cfg = getattr(self, "config", None)
        getter = getattr(cfg, "get", None)
        if callable(getter):
            try:
                return normalize_thinking_mode(
                    getter("memory_summary.thinking_mode", DEFAULT_SUMMARY_THINKING_MODE),
                    default=DEFAULT_SUMMARY_THINKING_MODE,
                )
            except Exception:
                return DEFAULT_SUMMARY_THINKING_MODE
        return DEFAULT_SUMMARY_THINKING_MODE

    def _write_gate_engine(self) -> str:
        cfg = getattr(self, "config", None)
        getter = getattr(cfg, "get", None)
        if callable(getter):
            try:
                return normalize_write_gate_engine(
                    getter("memory_capture.write_gate_engine", DEFAULT_WRITE_GATE_ENGINE)
                )
            except Exception:
                return DEFAULT_WRITE_GATE_ENGINE
        return DEFAULT_WRITE_GATE_ENGINE

    def _write_gate_async_timeout_seconds(self) -> float:
        cfg = getattr(self, "config", None)
        if cfg is None:
            return DEFAULT_ASYNC_SUMMARY_GATE_TIMEOUT_SECONDS
        try:
            return resolve_write_gate_async_timeout_seconds(cfg)
        except Exception:
            return DEFAULT_ASYNC_SUMMARY_GATE_TIMEOUT_SECONDS

    def _write_gates(self) -> MemoryWriteGates:
        gates = self.__dict__.get("_write_gates_instance")
        if not isinstance(gates, MemoryWriteGates):
            gates = MemoryWriteGates()
            self._write_gates_instance = gates
        return gates

    def laya_gate_status_snapshot(self) -> dict[str, Any]:
        """Return a read-only, secret-free snapshot of MemoryCompanion's Laya gate settings."""
        from ..recall_gate import build_laya_gate_status_snapshot

        return build_laya_gate_status_snapshot(
            getattr(self, "config", None),
            context=getattr(self, "context", None),
            write_gates=self.__dict__.get("_write_gates_instance"),
        )

    def _p5_gate_enabled(self, sink: str) -> bool:
        key = (
            "private_companion_bridge.enable_p5_b1_recall_gate"
            if sink == "memory_recall"
            else "private_companion_bridge.enable_p5_b1_bridge_gate"
        )
        return self.config.bool(key, False)

    def _scope_feature_enabled(self, scope_or_ctx: str | SessionContext, feature: str) -> bool:
        window_id = ""
        scope = (
            scope_or_ctx.scope
            if isinstance(scope_or_ctx, SessionContext)
            else clean_text(scope_or_ctx, 40)
        )
        if isinstance(scope_or_ctx, SessionContext):
            window_id = clean_text(scope_or_ctx.current_target_id, 160)
        scope = clean_text(scope, 40).lower()
        feature = clean_text(feature, 40).lower()
        if scope not in {"private", "group"} or feature not in self._SCOPE_CONTROL_FEATURES:
            return True
        if window_id and feature in {"capture", "recall"}:
            getter = getattr(self.store, "get_scope_feature_override_sync", None)
            if callable(getter):
                try:
                    override = getter(scope, window_id)
                except Exception:
                    override = {}
                value = override.get(f"{feature}_enabled") if isinstance(override, dict) else None
                if value is not None:
                    return bool(value)
        config = getattr(self, "config", None)
        config_bool = getattr(config, "bool", None)
        if not callable(config_bool):
            return True
        return bool(config_bool(f"scope_control.{scope}_{feature}_enabled", True))

    async def _p5_gate(
        self,
        *,
        event: Any = None,
        sink: str,
        attestation: Any = None,
        consumer: Any = None,
        content: str = "",
        memory_type: str = "",
        subject_id: str = "",
        scope: str = "private",
    ) -> dict[str, Any]:
        """Consume an opaque Companion attestation when a P5 gate is enabled.

        When ``content`` is supplied for a write sink (i.e. ``sink != "memory_recall"``)
        and AstrBot has a fast Decision provider (Laya JEV / ``gemini-decision-1``),
        also attaches an optional write-time salience check (0ms silent fallback
        when unavailable).
        """

        async def _attach_write_salience(result: dict[str, Any]) -> dict[str, Any]:
            if not result.get("ok") or not content or sink == "memory_recall":
                return result
            salience = await self._write_gates().judge_write_salience(
                context=getattr(self, "context", None),
                engine=self._write_gate_engine(),
                content=content,
                memory_type=memory_type,
                sink=sink,
                subject_id=subject_id,
                scope=scope,
            )
            result["salience"] = salience.to_dict()
            return result

        if not self._p5_gate_enabled(sink):
            if attestation is not None and callable(consumer):
                try:
                    consumed = consumer(attestation, sink)
                    if inspect.isawaitable(consumed):
                        await consumed
                except Exception:
                    pass
            result = {"ok": True, "state": "legacy", "legacy": True, "enabled": False}
            self._last_p5_gate_status = result
            return result
        if attestation is None and event is not None:
            issuer = getattr(event, "private_companion_p5_issue_attestation", None)
            if callable(issuer):
                try:
                    issued = issuer(sink)
                except Exception:
                    issued = None
                if isinstance(issued, tuple) and len(issued) == 2:
                    attestation, consumer = issued
        if attestation is None or not callable(consumer):
            result = {
                "ok": False,
                "state": "degraded",
                "enabled": True,
                "error_code": "p5_attestation_required",
                "warnings": ["legacy_call_not_attested"],
            }
            self._last_p5_gate_status = result
            return result
        try:
            snapshot = consumer(attestation, sink)
            if inspect.isawaitable(snapshot):
                snapshot = await snapshot
        except Exception:
            snapshot = None
        snapshot_record = observed_from_companion_snapshot("p5_gate", snapshot)
        snapshot_sink = getattr(snapshot, "sink", None)
        if snapshot_sink is None and isinstance(snapshot, Mapping):
            snapshot_sink = snapshot.get("sink")
        if snapshot_record.get("provenance_state") != "observed" or snapshot_sink != sink:
            result = {
                "ok": False,
                "state": "denied",
                "enabled": True,
                "error_code": "p5_attestation_invalid",
                "warnings": ["invalid_or_replayed_attestation"],
            }
            self._last_p5_gate_status = result
            return result
        disposition = str(getattr(snapshot, "disposition", "") or "")
        trust = str(getattr(snapshot, "source_trust", "") or "")
        if isinstance(snapshot, Mapping):
            disposition = str(snapshot.get("disposition") or disposition)
            trust = str(snapshot.get("source_trust") or snapshot.get("trust") or trust)
        if disposition == "deny_high_risk":
            state, error_code, allowed = "denied", "p5_high_risk_denied", False
        elif disposition != "allow" or trust in {"T3", "T4"}:
            state, error_code, allowed = "shadow", "p5_source_shadowed", False
        else:
            state, error_code, allowed = "allowed", "", True
        result = {
            "ok": allowed,
            "state": state,
            "enabled": True,
            "snapshot": snapshot,
            "error_code": error_code or None,
            "warnings": [] if allowed else [error_code],
        }
        await _attach_write_salience(result)
        self._last_p5_gate_status = {key: value for key, value in result.items() if key != "snapshot"}
        return result

    def p5_capability_status(self) -> dict[str, Any]:
        ledger = getattr(self, "provenance_ledger", None)
        snapshot = ledger.snapshot() if isinstance(ledger, ProvenanceLedger) else {
            "records": {}, "operation_count": 0, "observation_count": 0, "path_present": False,
        }
        try:
            integrity = ledger.verify_integrity() if isinstance(ledger, ProvenanceLedger) else {
                "ok": False, "state": "unavailable", "reason": "ledger_unavailable",
            }
        except Exception as exc:
            integrity = {"ok": False, "state": "error", "reason": type(exc).__name__}
        return {
            "schema_version": "ops.p5.provenance.v1",
            "provenance_integrity": integrity,
            "recall_gate": self._p5_gate_enabled("memory_recall"),
            "bridge_gate": self._p5_gate_enabled("bridge_serialization"),
            "last_gate_state": str(getattr(self, "_last_p5_gate_status", {}).get("state") or "disabled"),
            "provenance_records": len(snapshot.get("records", {})),
            "provenance_operations": int(snapshot.get("operation_count", 0) or 0),
            "provenance_observations": int(snapshot.get("observation_count", 0) or 0),
            "provenance_file_present": bool(snapshot.get("path_present", False)),
        }

    async def _p5_record_observed(self, memory_ids: list[str], snapshot: Any) -> dict[str, Any]:
        ledger = getattr(self, "provenance_ledger", None)
        if not isinstance(ledger, ProvenanceLedger):
            return {"ok": False, "state": "degraded", "error_code": "provenance_ledger_unavailable"}
        return await asyncio.to_thread(ledger.record_observed, memory_ids, snapshot)

    def provenance_snapshot(self) -> dict[str, Any]:
        ledger = getattr(self, "provenance_ledger", None)
        return ledger.snapshot() if isinstance(ledger, ProvenanceLedger) else {"records": {}, "operation_count": 0}

    def provenance_preview(self, candidates: list[Mapping[str, Any]], *, operation_ref_hash: str) -> dict[str, Any]:
        ledger = getattr(self, "provenance_ledger", None)
        if not isinstance(ledger, ProvenanceLedger):
            return {"mode": "preview", "readonly": True, "write_count": 0, "error_codes": ["ledger_unavailable"]}
        return ledger.preview_legacy(candidates, operation_ref_hash=operation_ref_hash)

    async def provenance_backup(self) -> dict[str, Any]:
        ledger = getattr(self, "provenance_ledger", None)
        if not isinstance(ledger, ProvenanceLedger):
            return {"ok": False, "state": "degraded", "error_code": "ledger_unavailable"}
        return await asyncio.to_thread(ledger.backup)

    async def provenance_apply(self, operation: Mapping[str, Any]) -> dict[str, Any]:
        ledger = getattr(self, "provenance_ledger", None)
        if not isinstance(ledger, ProvenanceLedger):
            return {"ok": False, "state": "degraded", "error_code": "ledger_unavailable"}
        return await asyncio.to_thread(ledger.apply, operation)

    async def provenance_rollback(self, operation: Mapping[str, Any]) -> dict[str, Any]:
        ledger = getattr(self, "provenance_ledger", None)
        if not isinstance(ledger, ProvenanceLedger):
            return {"ok": False, "state": "degraded", "error_code": "ledger_unavailable"}
        return await asyncio.to_thread(ledger.rollback, operation)

    def historical_chat_import_capabilities(self) -> dict[str, Any]:
        return self.chat_importer.import_capabilities()

    def preview_historical_chat_upload(
        self,
        *,
        filename: str,
        content: bytes,
        base_year: int = 0,
        chat_id: str = "",
    ) -> dict[str, Any]:
        return self.chat_importer.stage_upload(
            filename=filename,
            content=content,
            base_year=base_year,
            chat_id=chat_id,
        )

    def init_historical_chat_chunk_upload(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.chat_importer.init_chunked_upload(
            filename=clean_text(payload.get("filename"), 240) or "conversation.txt",
            total_bytes=payload.get("total_bytes"),
            chunk_size=payload.get("chunk_size"),
            file_sha256=clean_text(payload.get("file_sha256"), 128),
            base_year=int(payload.get("base_year") or 0),
            chat_id=clean_text(payload.get("chat_id"), 120),
        )

    def upload_historical_chat_chunk(
        self,
        *,
        session_id: str,
        chunk_index: int,
        chunk_bytes: bytes,
        chunk_sha256: str = "",
    ) -> dict[str, Any]:
        return self.chat_importer.upload_chunk(
            session_id=session_id,
            chunk_index=chunk_index,
            chunk_bytes=chunk_bytes,
            chunk_sha256=chunk_sha256,
        )

    def complete_historical_chat_chunk_upload(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_year = payload.get("base_year")
        raw_chat = payload.get("chat_id")
        return self.chat_importer.complete_chunked_upload(
            session_id=clean_text(payload.get("session_id"), 120),
            file_sha256=clean_text(payload.get("file_sha256"), 128),
            base_year=int(raw_year) if raw_year is not None and str(raw_year).strip() != "" else None,
            chat_id=clean_text(raw_chat, 120) if raw_chat is not None else None,
        )

    def abort_historical_chat_chunk_upload(self, session_id: str) -> dict[str, Any]:
        return self.chat_importer.abort_chunked_upload(session_id)

    def preview_local_historical_chat(
        self,
        *,
        relative_path: str,
        base_year: int = 0,
        chat_id: str = "",
    ) -> dict[str, Any]:
        return self.chat_importer.stage_local_file(
            relative_path=relative_path,
            base_year=base_year,
            chat_id=chat_id,
        )

    def select_telegram_historical_chat(
        self,
        *,
        selection_token: str = "",
        local_path: str = "",
        chat_id: str = "",
    ) -> dict[str, Any]:
        return self.chat_importer.select_telegram_chat(
            selection_token=selection_token,
            local_path=local_path,
            chat_id=chat_id,
        )

    async def qq_history_capabilities(self) -> dict[str, Any]:
        return await self.qq_history_reader.capabilities()

    async def preview_qq_historical_chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        read_result = await self.qq_history_reader.read(
            platform_id=clean_text(payload.get("platform_id"), 160),
            user_id=clean_text(payload.get("user_id"), 40),
            start_at=payload.get("start_at"),
            end_at=payload.get("end_at"),
        )
        return await asyncio.to_thread(
            self.chat_importer.stage_structured_messages,
            source_name=read_result["source_name"],
            source_hash=read_result["source_hash"],
            messages=read_result["messages"],
            stats=read_result["stats"],
            source_kind=read_result["source_kind"],
            source_metadata=read_result["source_metadata"],
            identity_context=read_result["identity_context"],
            speaker_suggestions=read_result["speaker_suggestions"],
            read_stats=read_result["read_stats"],
            truncated=read_result["truncated"],
            warnings=read_result["warnings"],
        )

    async def start_historical_chat_import(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self.chat_importer.start_import(payload)

    async def historical_chat_import_status(
        self,
        batch_id: str = "",
        *,
        upgrade_legacy: bool = True,
    ) -> dict[str, Any]:
        return await self.chat_importer.status(batch_id, upgrade_legacy=upgrade_legacy)

    async def pause_historical_chat_import(self, batch_id: str) -> dict[str, Any]:
        return await self.chat_importer.pause_batch(batch_id)

    async def resume_historical_chat_import(self, batch_id: str) -> dict[str, Any]:
        return await self.chat_importer.resume_batch(batch_id)

    async def rollback_historical_chat_import(self, batch_id: str) -> dict[str, Any]:
        return await self.chat_importer.rollback_batch(batch_id)

    async def rebind_historical_chat_import(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = await self.chat_importer.rebind_batch(payload)
        self._retrieval_result_cache.clear()
        batch_id = clean_text(result.get("batch_id"), 120)
        records = await self.store.list_chat_import_memories(batch_id)
        embeddings_scheduled = 0
        if self.config.bool("retrieval.embedding_enabled", False):
            for record in records:
                self._schedule_memory_embedding(record.id, record)
                embeddings_scheduled += 1
        if self.config.bool("knowledge_graph.enabled", True):
            for record in records:
                metadata = record.metadata if isinstance(record.metadata, dict) else {}
                if not any(metadata.get(key) for key in ("topics", "key_facts", "participants", "associations")):
                    continue
                await self._index_summary_knowledge_graph(
                    self._context_from_memory_record(record),
                    record,
                    metadata,
                    record.id,
                )
        rebind = result.get("rebind")
        if isinstance(rebind, dict):
            rebind["embeddings_scheduled"] = embeddings_scheduled
        return result

    async def rebind_memory_owners(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Preview or apply a narrowly selected Bot-owner repair.

        Unowned legacy rows are the default repair target.  Rebinding rows
        already owned by another Bot requires an explicit source owner, which
        keeps multi-Bot isolation intact while still allowing migrations.
        """
        payload = payload if isinstance(payload, dict) else {}
        target_bot_id = clean_text(payload.get("target_bot_id") or payload.get("bot_id"), 120)
        if not target_bot_id or target_bot_id.casefold() in {"self", "bot", "bot_self"}:
            raise ValueError("target_bot_id 必须是明确的 Bot ID")

        raw_ids = payload.get("memory_ids")
        memory_ids = [clean_text(item, 120) for item in raw_ids] if isinstance(raw_ids, list) else []
        memory_ids = list(dict.fromkeys(item for item in memory_ids if item))
        selector = {
            "session_id": clean_text(payload.get("session_id"), 200),
            "source_plugin": clean_text(payload.get("source_plugin"), 120),
            "memory_type": clean_text(payload.get("memory_type"), 80),
            "visibility": clean_text(payload.get("visibility"), 40),
            "scope": clean_text(payload.get("scope"), 40),
        }
        if not memory_ids and not any(selector.values()):
            raise ValueError("请提供 memory_ids，或至少一个精确筛选条件")
        if len(memory_ids) > 2000:
            raise ValueError("一次最多重新绑定 2000 条记忆")

        if memory_ids:
            records_by_id = await self.store.get_memories_by_ids(memory_ids)
            records = [records_by_id[item] for item in memory_ids if item in records_by_id]
        else:
            records = await self.store.list_memories(
                limit=min(2000, max(1, int(payload.get("limit") or 500))),
                include_pending=True,
                session_id=selector["session_id"],
                memory_type=selector["memory_type"],
                visibility=selector["visibility"],
                scope=selector["scope"],
            )
            if selector["source_plugin"]:
                records = [item for item in records if clean_text(item.source_plugin, 120) == selector["source_plugin"]]

        source_owner_present = "source_bot_id" in payload or "from_owner_bot_id" in payload
        source_owner = clean_text(payload.get("source_bot_id") or payload.get("from_owner_bot_id"), 120)
        candidates: list[MemoryRecord] = []
        skipped: dict[str, int] = {}
        for record in records:
            metadata = record.metadata if isinstance(record.metadata, dict) else {}
            current_owner = clean_text(record.owner_bot_id or metadata.get("owner_bot_id"), 120)
            if source_owner_present:
                if current_owner != source_owner:
                    skipped["source_owner_mismatch"] = skipped.get("source_owner_mismatch", 0) + 1
                    continue
            elif current_owner and current_owner != "self":
                skipped["already_owned"] = skipped.get("already_owned", 0) + 1
                continue
            candidates.append(record)

        preview = {
            "count": len(candidates),
            "sample_ids": [record.id for record in candidates[:20]],
            "skipped": skipped,
            "target_bot_id": target_bot_id,
            "selector": {key: value for key, value in selector.items() if value},
            "source_owner": source_owner if source_owner_present else "<empty-or-self>",
        }
        if not bool(payload.get("confirm")):
            return {"mode": "preview", "preview": preview}
        if not candidates:
            return {"mode": "applied", "updated": 0, "preview": preview}

        backup = await self.store.backup_async(".before_memory_owner_rebind")
        updated = 0
        for record in candidates:
            if await self.store.update_memory_owner_bot(record.id, target_bot_id):
                updated += 1
        self._retrieval_result_cache.clear()
        return {
            "mode": "applied",
            "updated": updated,
            "preview": preview,
            "backup_path": str(backup),
        }

    @staticmethod
    def _prepare_rule_profile_write(
        record: MemoryRecord,
        *,
        demote_to_candidate: bool = False,
    ) -> tuple[str, str]:
        """Return (write mode, reason) and normalize rule profile state in place."""
        metadata = dict(record.metadata) if isinstance(record.metadata, dict) else {}
        extractor = clean_text(metadata.get("extractor"), 40).lower()
        if (
            record.memory_type not in _RULE_PROFILE_MEMORY_TYPES
            or not extractor.startswith("rule_")
        ):
            return "generic", "not_rule_profile"

        rejection_reason = clean_text(
            metadata.get("rejection_reason")
            or metadata.get("profile_rejection_reason")
            or metadata.get("quality_rejection_reason"),
            120,
        )
        if rejection_reason or metadata.get("quality_gate_passed") is False:
            return "reject", rejection_reason or "profile_quality_rejected"

        dimension = clean_text(metadata.get("profile_dimension"), 80).lower()
        value = clean_text(metadata.get("profile_value"), 240)
        normalized = clean_text(metadata.get("normalized_value"), 240)
        try:
            quality_score = float(metadata.get("extraction_quality_score"))
        except (TypeError, ValueError):
            quality_score = -1.0
        if (
            not dimension
            or not value
            or not normalized
            or not 0.0 <= quality_score <= 1.0
        ):
            return "reject", "profile_candidate_metadata_missing"
        if extractor not in MemoryStore.PROFILE_RULE_EXTRACTORS:
            return "reject", "profile_extractor_unsupported"

        extraction_quality = clean_text(metadata.get("extraction_quality"), 40).lower()
        evidence_strength = clean_text(metadata.get("evidence_strength"), 40).lower()
        requested_state = clean_text(
            metadata.get("profile_state") or metadata.get("profile_status"),
            32,
        ).lower()
        explicit_active = bool(
            not demote_to_candidate
            and requested_state == "active"
            and extraction_quality == "explicit"
            and evidence_strength == "direct_statement"
            and quality_score >= 0.8
        )
        next_state = "active" if explicit_active else "candidate"
        try:
            configured_evidence_count = int(
                metadata.get("required_evidence_count") or 2
            )
        except (TypeError, ValueError):
            configured_evidence_count = 2
        metadata["extractor"] = extractor
        metadata["profile_dimension"] = dimension
        metadata["profile_value"] = value
        metadata["normalized_value"] = normalized
        metadata["profile_state"] = next_state
        metadata["profile_status"] = next_state
        metadata["quality_gate_passed"] = True
        metadata["required_evidence_count"] = (
            1 if explicit_active else max(2, min(10, configured_evidence_count))
        )
        if demote_to_candidate:
            metadata["hybrid_regex_demoted"] = True
        record.metadata = metadata
        record.confidence = quality_score
        record.lifecycle = (
            "stable_memory"
            if explicit_active
            else ("short_term_candidate" if demote_to_candidate else "raw_event")
        )
        record.review_status = "auto" if explicit_active else "pending"
        if not explicit_active:
            record.importance = min(float(record.importance or 0.3), 0.55)
            if demote_to_candidate:
                record.durability = "short"
        return "profile", next_state

    @staticmethod
    def _demote_hybrid_non_profile_record(record: MemoryRecord) -> None:
        """Demote single-turn regex non-profile derivations (promises/claims) to candidate."""
        metadata = dict(record.metadata) if isinstance(record.metadata, dict) else {}
        metadata["hybrid_regex_demoted"] = True
        metadata["decay_mode"] = "short_decay"
        record.metadata = metadata
        record.lifecycle = "short_term_candidate"
        record.review_status = "pending"
        record.durability = "short"
        record.importance = min(float(record.importance or 0.45), 0.55)
        if not clean_text(record.valid_to, 80):
            record.valid_to = (
                datetime.now(timezone.utc) + timedelta(days=7)
            ).isoformat(timespec="seconds")

    @staticmethod
    def _log_profile_write_gate(
        record: MemoryRecord, *, decision: str, reason: str
    ) -> None:
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        logger.info(
            "[MemoryCompanion] 画像写入门禁: decision=%s reason=%s type=%s dimension=%s "
            "subject=%s source=%s",
            clean_text(decision, 40),
            clean_text(reason, 120),
            clean_text(record.memory_type, 80),
            clean_text(metadata.get("profile_dimension"), 80),
            clean_text(record.subject.id, 120),
            clean_text(metadata.get("source_memory_id"), 160),
        )

    def _cancel_hook_persistence_tasks(self) -> None:
        hook_tasks = self.__dict__.get("_hook_persistence_tasks")
        if not isinstance(hook_tasks, set):
            return
        for task in list(hook_tasks):
            if not task.done():
                task.cancel()
        hook_tasks.clear()

    @property
    def shadow_embedding_rebuilder(self) -> Any:
        rebuilder = self.__dict__.get("_shadow_embedding_rebuilder_instance")
        if rebuilder is None:
            from ..shadow_embedding import ShadowEmbeddingRebuilder

            rebuilder = ShadowEmbeddingRebuilder(self)
            self._shadow_embedding_rebuilder_instance = rebuilder
        return rebuilder

    async def shadow_embedding_status(self) -> dict[str, Any]:
        """Return active vs live embedding fingerprint and shadow rebuild progress."""
        return await self.shadow_embedding_rebuilder.status()

    async def control_shadow_embedding(
        self,
        action: str,
        *,
        batch_size: int | None = None,
        batch_delay_ms: int | None = None,
        wait_for_completion: bool = False,
    ) -> dict[str, Any]:
        """Control generational shadow embedding index rebuild safely."""
        return await self.shadow_embedding_rebuilder.control(
            action,
            batch_size=batch_size,
            batch_delay_ms=batch_delay_ms,
            wait_for_completion=wait_for_completion,
        )

    async def _run_store_sync(self, operation: Any, *args: Any, **kwargs: Any) -> Any:
        run_sync = getattr(self.store, "_run_sync", None)
        if callable(run_sync):
            return await run_sync(operation, *args, **kwargs)
        return await asyncio.to_thread(operation, *args, **kwargs)

    def _shutdown_atlas_service(self) -> None:
        seen: set[int] = set()
        for attr in ("_atlas_service_instance", "atlas_service"):
            atlas_svc = self.__dict__.get(attr)
            if atlas_svc is None or id(atlas_svc) in seen:
                continue
            seen.add(id(atlas_svc))
            shutdown_fn = getattr(atlas_svc, "shutdown", None)
            if callable(shutdown_fn):
                try:
                    shutdown_fn()
                except Exception as exc:
                    logger.warning("[MemoryCompanion] 停止星图服务任务失败: %s", exc)

    def close(self) -> None:
        if self._closed:
            return
        self._closing = True
        rebuilder = self.__dict__.get("_shadow_embedding_rebuilder_instance")
        if rebuilder is not None:
            try:
                rebuilder.shutdown()
            except Exception as exc:
                logger.warning("[MemoryCompanion] 停止影子索引重建任务失败: %s", exc)
        self._shutdown_atlas_service()
        if self._summary_recovery_task is not None and not self._summary_recovery_task.done():
            self._summary_recovery_status["state"] = "stopping"
        for task in list(self._background_tasks):
            task.cancel()
        self._background_tasks.clear()
        cancel_warmup = getattr(self.store, "_cancel_vector_warmup_tasks", None)
        if callable(cancel_warmup):
            cancel_warmup()
        self._cancel_hook_persistence_tasks()
        self._cancel_person_weight_refresh_task()
        observe_workers = getattr(self, "_observe_workers", None)
        if isinstance(observe_workers, dict):
            for task in list(observe_workers.values()):
                task.cancel()
            observe_workers.clear()
        observe_queues = getattr(self, "_observe_queues", None)
        if isinstance(observe_queues, dict):
            observe_queues.clear()
        window = getattr(self, "_group_capture_window", None)
        if window is not None:
            window.clear()
        coalesce_timers = getattr(self, "_summary_coalesce_timers", None)
        if isinstance(coalesce_timers, dict):
            for task in list(coalesce_timers.values()):
                task.cancel()
            coalesce_timers.clear()
        for task in list(self._summary_workers.values()):
            task.cancel()
        self._summary_workers.clear()
        self._summary_pending.clear()
        self._summary_pending_contexts.clear()
        self._summary_pending_reasons.clear()
        self._close_json_writers()
        try:
            self._close_store_sync()
        except Exception as exc:
            logger.warning("[MemoryCompanion] 关闭记忆库连接失败: %s", exc, exc_info=True)
        finally:
            _clear_large_str_digest_cache()
            self._closed = True

    def _existing_json_writers(self) -> tuple[BackgroundJsonWriter, ...]:
        """Return only already-instantiated writers so shutdown never writes empty state."""
        writers: list[BackgroundJsonWriter] = []
        for attr in ("_token_usage_writer_instance", "_relationship_phase_writer_instance"):
            writer = self.__dict__.get(attr)
            if isinstance(writer, BackgroundJsonWriter):
                writers.append(writer)
        return tuple(writers)

    def _close_json_writers(self) -> None:
        """Synchronously flush any dirty instantiated JSON writers and seal them."""
        for writer in self._existing_json_writers():
            try:
                writer.close()
            except Exception as exc:
                logger.warning("[MemoryCompanion] 关闭 JSON 持久化失败: %s", exc)

    async def _aclose_json_writers(self) -> None:
        """Asynchronously flush any dirty instantiated JSON writers and seal them."""
        for writer in self._existing_json_writers():
            try:
                await writer.aclose()
            except Exception as exc:
                logger.warning("[MemoryCompanion] 关闭 JSON 持久化失败: %s", exc)

    def _close_store_sync(self) -> None:
        with self._database_init_lock:
            # 两个库各自收尾：主库关闭失败不能连累作用域库，否则
            # Windows 上残留的 sqlite 句柄会让临时目录无法删除。
            try:
                self.store.close()
            except Exception:
                logger.warning("[MemoryCompanion] 关闭主记忆库连接失败", exc_info=True)
            close_scoped = getattr(self.scoped_store, "close", None)
            if callable(close_scoped):
                try:
                    close_scoped()
                except Exception:  # pragma: no cover - 收尾失败不该盖住主库关闭
                    logger.warning(
                        "[MemoryCompanion] 关闭作用域记忆库连接失败", exc_info=True
                    )

    def shutdown_evidence(self) -> dict[str, Any]:
        """Return structured resource state for the shutdown completion log."""
        try:
            store_state = self.store.shutdown_state()
        except Exception:
            # Keep plugin termination successful even when an older store object
            # does not expose the optional diagnostic method.
            store_state = {
                "main_conn_closed": bool(getattr(self.store, "_closed", False)),
                "read_conn_closed": getattr(self.store, "_read_conn", None) is None,
                "tracked_ops": int(getattr(self.store, "_active_tracked_operations", 0) or 0),
                "error": "store_shutdown_state_unavailable",
            }
        return {
            "background_tasks": len(self._background_tasks),
            "summary_workers": len(self._summary_workers),
            "summary_pending": len(self._summary_pending),
            "summary_recovery_dispatcher": {
                **self._summary_recovery_status,
                "running": bool(
                    self._summary_recovery_task is not None
                    and not self._summary_recovery_task.done()
                ),
            },
            "store": store_state,
        }

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closing = True
        self._summary_recovery_status["state"] = "stopping"
        await self.flush_observation_queues()
        current = asyncio.current_task()
        rebuilder = self.__dict__.get("_shadow_embedding_rebuilder_instance")
        if rebuilder is not None:
            try:
                rebuilder_task = rebuilder.shutdown()
                if (
                    isinstance(rebuilder_task, asyncio.Task)
                    and rebuilder_task is not current
                    and not rebuilder_task.done()
                ):
                    await asyncio.gather(rebuilder_task, return_exceptions=True)
            except Exception as exc:
                logger.warning("[MemoryCompanion] 停止影子索引重建任务失败: %s", exc)
        self._shutdown_atlas_service()
        tasks = [task for task in self._background_tasks if task is not current and not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.clear()
        cancel_warmup = getattr(self.store, "_cancel_vector_warmup_tasks", None)
        warmup_tasks = list(cancel_warmup() or []) if callable(cancel_warmup) else []
        if warmup_tasks:
            await asyncio.gather(*warmup_tasks, return_exceptions=True)
        await self.flush_hook_persistence()
        weight_refresh_task = self._cancel_person_weight_refresh_task()
        if weight_refresh_task is not None and weight_refresh_task is not current:
            await asyncio.gather(weight_refresh_task, return_exceptions=True)
        observe_workers = getattr(self, "_observe_workers", None)
        if isinstance(observe_workers, dict):
            obs_tasks = [
                task for task in observe_workers.values() if task is not current and not task.done()
            ]
            for task in obs_tasks:
                task.cancel()
            if obs_tasks:
                await asyncio.gather(*obs_tasks, return_exceptions=True)
            observe_workers.clear()
        observe_queues = getattr(self, "_observe_queues", None)
        if isinstance(observe_queues, dict):
            observe_queues.clear()
        window = getattr(self, "_group_capture_window", None)
        if window is not None:
            window.clear()
        coalesce_timers = getattr(self, "_summary_coalesce_timers", None)
        if isinstance(coalesce_timers, dict):
            c_tasks = [
                task
                for task in coalesce_timers.values()
                if task is not current and not task.done()
            ]
            for task in c_tasks:
                task.cancel()
            if c_tasks:
                await asyncio.gather(*c_tasks, return_exceptions=True)
            coalesce_timers.clear()
        # Summary workers are tracked separately from _background_tasks.
        # Cancel and await them before closing SQLite connections.
        summary_tasks = [
            task
            for task in self._summary_workers.values()
            if task is not current and not task.done()
        ]
        for task in summary_tasks:
            task.cancel()
        if summary_tasks:
            await asyncio.gather(*summary_tasks, return_exceptions=True)
        self._summary_workers.clear()
        self._summary_recovery_task = None
        self._summary_recovery_status["state"] = "stopped"
        self._summary_pending.clear()
        self._summary_pending_contexts.clear()
        self._summary_pending_reasons.clear()
        await self._aclose_json_writers()
        try:
            await asyncio.to_thread(self._close_store_sync)
        except Exception as exc:
            logger.warning("[MemoryCompanion] 关闭记忆库连接失败: %s", exc, exc_info=True)
        finally:
            _clear_large_str_digest_cache()
            self._closed = True

    def _reset_stores_after_failed_initialize(self) -> None:
        # 初始化失败时先把半开的连接收掉再抛错，别把坏句柄留给下一次。
        # 但 store 必须保持可重试（见 test_initialization_failure_keeps_store_retryable），
        # 所以这里是「关掉再立刻重开」，而不是彻底 close。
        for store in (self.store, self.scoped_store):
            reset = getattr(store, "reset_connection_after_failed_initialize", None)
            if not callable(reset):
                continue
            try:
                reset()
            except Exception:  # pragma: no cover - 收尾失败不该盖住原始错误
                logger.warning(
                    "[MemoryCompanion] 初始化失败后回收数据库连接出错", exc_info=True
                )

    def _initialize_database_sync(self) -> bool:
        with self._database_init_lock:
            if getattr(self, "_closing", False) or getattr(self, "_closed", False):
                return False
            if self._database_initialized:
                return True
            try:
                self.store.initialize()
            except Exception as exc:
                self._reset_stores_after_failed_initialize()
                raise RuntimeError(
                    f"记忆主库初始化失败 [primary_store.initialize]: {type(exc).__name__}: {exc}"
                ) from exc
            try:
                self.scoped_store.initialize()
            except Exception as exc:
                self._reset_stores_after_failed_initialize()
                raise RuntimeError(
                    f"作用域记忆库初始化失败 [scoped_store.initialize]: {type(exc).__name__}: {exc}"
                ) from exc
            try:
                normalized = self.store.normalize_legacy_manual_visibility()
                if normalized:
                    logger.info(
                        "[MemoryCompanion] 已收回早期过宽的手动记忆可见性: count=%s",
                        normalized,
                    )
                internal_normalized = self.store.normalize_internal_bot_self_scopes()
                if internal_normalized:
                    logger.info(
                        "[MemoryCompanion] 已将内部 Bot 梦境移出私聊用户范围: count=%s",
                        internal_normalized,
                    )
            except Exception as exc:
                self._reset_stores_after_failed_initialize()
                raise RuntimeError(
                    f"旧记忆规范化失败 [legacy_memory.normalize]: {type(exc).__name__}: {exc}"
                ) from exc
            self._database_initialized = True
            return True

    def _initialize_capture_runtime_sync(self) -> Any:
        with self._database_init_lock:
            if getattr(self, "_closing", False) or getattr(self, "_closed", False):
                return None
            if self.capture is not None:
                return self.capture
            from ..capture_runtime import CaptureRuntime

            runtime = CaptureRuntime(self)
            self.capture = runtime
            return runtime

    async def initialize_database(self) -> bool:
        """Initialize or upgrade databases without blocking AstrBot's loop."""
        if self._closing or self._closed:
            return False
        if not self._database_initialized:
            task = self._database_init_task
            if task is None or task.done():
                task = asyncio.create_task(asyncio.to_thread(self._initialize_database_sync))
                self._database_init_task = task
            # A timed-out request waiter must not cancel initialization or queue
            # another executor thread behind the database initialization lock.
            initialized = await asyncio.shield(task)
            if not initialized:
                return False
        if self._closing or self._closed:
            return False
        if self.capture is None:
            capture_task = getattr(self, "_capture_init_task", None)
            if capture_task is None or capture_task.done():
                capture_task = asyncio.create_task(
                    asyncio.to_thread(self._initialize_capture_runtime_sync)
                )
                self._capture_init_task = capture_task
            await asyncio.shield(capture_task)
        if self._closing or self._closed:
            return False
        self._ensure_summary_recovery_dispatcher()
        return True

    async def repair_synthetic_proactive_unknown_records(
        self,
        *,
        action: str = "preview",
        dry_run: bool | None = None,
    ) -> dict[str, Any]:
        """Preview, apply, or revert lossless repair of synthetic proactive/unknown memories."""
        result = await self.store.repair_synthetic_proactive_unknown_records(
            action=action,
            dry_run=dry_run,
        )
        mode = clean_text(result.get("action") or action, 32).lower()
        mutated = (
            (mode == "apply" and int(result.get("repaired_total") or 0) > 0)
            or (mode == "revert" and int(result.get("reverted_total") or 0) > 0)
        )
        if mutated:
            inj_cache = getattr(self, "_injection_cache", None)
            if isinstance(inj_cache, dict):
                inj_cache.clear()
            if mode == "apply":
                repaired_ids = result.get("repaired_memory_ids") or []
                for mem_id in repaired_ids[:200]:
                    cleaned_id = clean_text(mem_id, 120)
                    if cleaned_id:
                        self._schedule_memory_embedding(cleaned_id, None)
        return result

    def _session_context_for_memory_record(self, record: MemoryRecord) -> SessionContext:
        """Reconstruct a faithful SessionContext from a persisted memory's preserved identity."""
        meta = record.metadata if isinstance(record.metadata, dict) else {}
        scope = clean_text(record.scope, 40).lower() or "private"
        user_id = ""
        user_name = ""
        group_id = clean_text(record.group_id, 120)
        group_name = ""
        if record.subject.kind == "user":
            user_id = clean_text(record.subject.id, 120)
            user_name = clean_text(record.subject.name, 80)
        elif record.object.kind == "user":
            user_id = clean_text(record.object.id, 120)
            user_name = clean_text(record.object.name, 80)
        if not user_id:
            user_id = clean_text(meta.get("user_id") or meta.get("participant_user_id"), 120)
        if not user_name:
            user_name = clean_text(meta.get("user_name") or meta.get("sender_name"), 80)
        if record.object.kind == "group":
            group_id = group_id or clean_text(record.object.id, 120)
            group_name = clean_text(record.object.name, 80)
        if not group_name:
            group_name = clean_text(meta.get("group_name") or meta.get("source_group_name"), 80)
        bot_id = clean_text(record.owner_bot_id or meta.get("owner_bot_id") or meta.get("bot_id"), 120)
        persona_id = clean_text(meta.get("persona_id"), 96)
        return SessionContext(
            session_id=clean_text(record.session_id, 200),
            scope=scope,
            platform=clean_text(record.platform, 80),
            user_id=user_id,
            user_name=user_name,
            group_id=group_id,
            group_name=group_name,
            bot_id=bot_id,
            persona_id=persona_id,
            subject_person_id=clean_text(record.subject_person_id, 120),
            identity_assurance=clean_text(record.identity_assurance, 40),
        )

    async def resummarize_memory_from_timeline(
        self,
        memory_id: str,
        *,
        action: str = "preview",
    ) -> dict[str, Any]:
        """Preview, apply, or revert one-click re-summarization from preserved verbatim timeline rows."""
        mid = clean_text(memory_id, 120)
        mode = clean_text(action, 24).lower() or "preview"
        if not mid:
            raise ValueError("缺少记忆 ID")
        if mode not in {"preview", "apply", "revert"}:
            raise ValueError("action 必须为 preview（预览）、apply（重新总结）或 revert（撤销回滚）")

        if mode == "revert":
            reverted = await self.store.revert_memory_resummarize(mid)
            inj_cache = getattr(self, "_injection_cache", None)
            if isinstance(inj_cache, dict):
                inj_cache.clear()
            restored_record = reverted.get("memory_record")
            self._schedule_memory_embedding(mid, restored_record if isinstance(restored_record, MemoryRecord) else None)
            source_info = await self.store.resolve_memory_source_timeline_rows(mid)
            reverted["source_event_count"] = int(source_info.get("source_event_count") or 0)
            reverted["resummarize_eligible"] = bool(source_info.get("resummarize_eligible"))
            return reverted

        source_info = await self.store.resolve_memory_source_timeline_rows(mid)
        if not source_info.get("found") or not isinstance(source_info.get("memory"), MemoryRecord):
            raise LookupError("memory not found")
        record: MemoryRecord = source_info["memory"]
        if clean_text(record.source_plugin, 120) == "bot_personal_bridge":
            raise ValueError("伴侣个人档案桥接记忆不支持基于对话原文重新总结")
        if not clean_text(record.session_id, 200):
            raise ValueError("该记忆缺少会话归属（session_id），为保证隔离安全无法重新总结")
        if not source_info.get("resummarize_eligible"):
            raise ValueError("该记忆关联的保留原文不足 2 条，无法基于原文重新总结")

        raw_rows = list(source_info.get("rows") or [])
        prompt_rows = self.summarizer.rows_for_prompt(raw_rows)
        if len(prompt_rows) < 2:
            raise ValueError("过滤无效消息后可用原文不足 2 条，无法重新总结")

        ctx = self._session_context_for_memory_record(record)
        summary_ctx, prompt_rows = await self._resolve_summary_speaker_context(ctx, prompt_rows)
        summary_attempts = await self._summary_provider_attempts(ctx)
        if not summary_attempts:
            raise RuntimeError("当前未配置可用的总结模型 Provider，请先在设置中配置总结模型")

        payload: dict[str, Any] | None = None
        used_attempt: dict[str, Any] = {}
        last_error = ""
        for attempt in summary_attempts:
            feedback = ""
            previous_response = ""
            for round_idx in range(2):
                try:
                    candidate = await self.summarizer.summarize_with_provider(
                        attempt["provider"],
                        rows=prompt_rows,
                        session_label=summary_ctx.label,
                        provider_id=attempt.get("provider_id") or attempt.get("source") or "",
                        provider_source=clean_text(attempt.get("source"), 40),
                        usage_recorder=self._record_token_usage,
                        usage_task="memory_resummarize_repair" if round_idx > 0 else "memory_resummarize",
                        repair_feedback=feedback,
                        previous_response=previous_response,
                    )
                    errors = self.summarizer.validation_errors(candidate or {})
                    is_no_memory = isinstance(candidate, dict) and candidate.get("outcome") == "no_memory"
                    composed = self.summarizer.compose_memory_content(candidate or {})
                    if candidate and not errors and (is_no_memory or composed):
                        payload = candidate
                        used_attempt = attempt
                        break
                    reason = "; ".join(errors) if errors else "empty summary body"
                    last_error = reason
                    feedback = reason
                    previous_response = json_dumps(candidate or {})
                except SummaryFormatError as exc:
                    last_error = self._describe_exception(exc)
                    feedback = last_error
                    previous_response = exc.response
                except Exception as exc:
                    last_error = self._describe_exception(exc)
                    break
            if payload is not None:
                break

        if not payload:
            raise RuntimeError(f"重新总结调用失败：{last_error or '总结模型未返回有效结果'}")
        if payload.get("outcome") == "no_memory" or self.summarizer.summary_quality(payload) == "no_memory":
            raise RuntimeError("总结模型判定这批原文无长期记忆价值，已保留原记忆内容不变")
        final_errors = self.summarizer.validation_errors(payload)
        if final_errors:
            raise RuntimeError(f"重新总结证据校验未通过，已保留原记忆内容不变：{'; '.join(final_errors)}")

        new_content = self.summarizer.compose_memory_content(payload)
        if not new_content:
            raise RuntimeError("重新总结返回内容为空，已保留原记忆内容不变")

        evidence_limit = max(1, self.config.int("memory_summary.evidence_events", 12))
        new_evidence = "\n".join(
            clean_text(row.get("content"), 220)
            for row in prompt_rows[:evidence_limit]
            if clean_text(row.get("content"), 220)
        )
        summary_quality = self.summarizer.summary_quality(payload)
        provider_id = clean_text(used_attempt.get("provider_id"), 120)
        provider_source = clean_text(used_attempt.get("source"), 40)
        source_event_ids = [
            clean_text(row.get("id"), 160)
            for row in prompt_rows
            if clean_text(row.get("id"), 160)
        ]

        old_meta = record.metadata if isinstance(record.metadata, dict) else {}
        before_view = {
            "content": clean_text(record.content, 4000),
            "canonical_summary": clean_text(old_meta.get("canonical_summary"), 2000),
            "key_facts": list(old_meta.get("key_facts") or []) if isinstance(old_meta.get("key_facts"), list) else [],
            "topics": list(old_meta.get("topics") or []) if isinstance(old_meta.get("topics"), list) else [],
            "summary_provider_id": clean_text(old_meta.get("summary_provider_id"), 120),
        }
        new_canonical = clean_text(payload.get("canonical_summary"), 2000)
        new_persona = clean_text(payload.get("persona_summary") or payload.get("summary"), 2000)
        new_topics = list(payload.get("topics") or []) if isinstance(payload.get("topics"), list) else []
        new_key_facts = list(payload.get("key_facts") or []) if isinstance(payload.get("key_facts"), list) else []
        new_key_facts_refs = (
            list(payload.get("key_facts_with_refs") or [])
            if isinstance(payload.get("key_facts_with_refs"), list)
            else []
        )
        new_participants = (
            list(payload.get("participants") or [])
            if isinstance(payload.get("participants"), list)
            else []
        )
        after_view = {
            "content": new_content,
            "canonical_summary": new_canonical,
            "persona_summary": new_persona,
            "key_facts": new_key_facts,
            "topics": new_topics,
            "participants": new_participants,
            "sentiment": clean_text(payload.get("sentiment"), 20),
            "summary_quality": summary_quality,
            "summary_provider_id": provider_id,
            "style_warnings": self.summarizer.style_warnings(payload),
        }

        if mode == "preview":
            return {
                "ok": True,
                "action": "preview",
                "memory_id": mid,
                "source_event_count": len(prompt_rows),
                "source_event_ids": source_event_ids,
                "provider_id": provider_id,
                "provider_source": provider_source,
                "before": before_view,
                "after": after_view,
                "resummarize_eligible": True,
                "can_revert_resummarize": bool(source_info.get("can_revert_resummarize")),
                "history_count": int(source_info.get("resummarize_history_count") or 0),
            }

        metadata_updates: dict[str, Any] = {
            "canonical_summary": new_canonical,
            "persona_summary": new_persona,
            "summary": clean_text(payload.get("summary"), 2000),
            "topics": new_topics,
            "key_facts": new_key_facts,
            "key_facts_with_refs": new_key_facts_refs,
            "associations": list(payload.get("associations") or []) if isinstance(payload.get("associations"), list) else [],
            "routine_check_notes": list(payload.get("routine_check_notes") or []) if isinstance(payload.get("routine_check_notes"), list) else [],
            "participants": new_participants,
            "sentiment": clean_text(payload.get("sentiment"), 20),
            "summary_refs": list(payload.get("summary_refs") or []) if isinstance(payload.get("summary_refs"), list) else [],
            "summary_quality": summary_quality,
            "evidence_gate_passed": summary_quality == "normal",
            "quality_warnings": list(payload.get("_quality_warnings") or []),
            "style_warnings": self.summarizer.style_warnings(payload),
        }
        from ..source_evidence import message_source_version

        applied = await self.store.apply_memory_resummarize(
            mid,
            content=new_content,
            evidence=new_evidence,
            metadata_updates=metadata_updates,
            topics=new_topics,
            provider_id=provider_id,
            provider_source=provider_source,
            source_event_ids=source_event_ids,
            expected_memory_version=memory_ref(record)["version"],
            expected_source_versions={row["id"]: message_source_version(row) for row in raw_rows},
        )
        inj_cache = getattr(self, "_injection_cache", None)
        if isinstance(inj_cache, dict):
            inj_cache.clear()
        updated_record = applied.get("memory_record")
        self._schedule_memory_embedding(mid, updated_record if isinstance(updated_record, MemoryRecord) else None)
        applied.update(
            {
                "source_event_count": len(prompt_rows),
                "source_event_ids": source_event_ids,
                "provider_id": provider_id,
                "provider_source": provider_source,
                "before": before_view,
                "after": after_view,
                "resummarize_eligible": True,
            }
        )
        return applied

    async def list_mutation_ledger(
        self,
        *,
        limit: int = 50,
        op_kind: str = "",
        include_rolled_back: bool = True,
    ) -> dict[str, Any]:
        """Return recent 30-day Time Machine mutation ledger entries for the panel."""
        from ..mutation_ledger import (
            DEFAULT_MUTATION_LEDGER_TTL_DAYS,
            MUTATION_OP_META,
        )

        items = await self.store.list_mutation_ledger(
            limit=limit,
            op_kind=op_kind,
            include_rolled_back=include_rolled_back,
        )
        active_count = sum(1 for item in items if item.get("can_rollback"))
        rolled_back_count = sum(1 for item in items if item.get("status") == "rolled_back")
        return {
            "items": items,
            "total": len(items),
            "active_count": active_count,
            "rolled_back_count": rolled_back_count,
            "ttl_days": DEFAULT_MUTATION_LEDGER_TTL_DAYS,
            "op_kinds": {
                key: dict(meta) for key, meta in MUTATION_OP_META.items()
            },
        }

    async def _rebuild_embeddings_after_rollback(
        self,
        memory_ids: Sequence[str],
        *,
        inline_limit: int = 20,
    ) -> tuple[int, int]:
        """Rebuild or schedule missing embeddings for active memories restored by rollback."""
        config = getattr(self, "config", None)
        if config is None or not callable(getattr(config, "bool", None)):
            return 0, 0
        if not config.bool("retrieval.embedding_enabled", False):
            return 0, 0
        clean_ids = [clean_text(mid, 120) for mid in (memory_ids or ()) if clean_text(mid, 120)]
        if not clean_ids:
            return 0, 0
        records_by_id: dict[str, MemoryRecord] = {}
        try:
            records_by_id = await self.store.get_memories_by_ids(clean_ids)
        except Exception as exc:
            logger.warning("[MemoryCompanion] 回滚后读取待重建向量记忆失败: %s", exc)

        provider: Any = None
        provider_id = ""
        if getattr(self, "context", None) is not None:
            try:
                configured_pid = ""
                if callable(getattr(config, "get", None)):
                    configured_pid = clean_text(config.get("retrieval.embedding_provider_id", ""), 160)
                if configured_pid and callable(getattr(self, "_embedding_provider_by_id", None)):
                    candidate = await self._embedding_provider_by_id(configured_pid)
                    if candidate is not None:
                        provider, provider_id = candidate, configured_pid
                if provider is None and callable(getattr(self, "_first_embedding_provider", None)):
                    provider, provider_id = await self._first_embedding_provider()
            except Exception as exc:
                logger.warning("[MemoryCompanion] 回滚后解析向量提供方失败，转入异步队列: %s", exc)
                provider, provider_id = None, ""

        completed = 0
        scheduled = 0
        remaining_ids: list[str] = []
        embed_record = getattr(self, "_embed_memory_record", None)
        max_inline = max(0, int(inline_limit))

        for mid in clean_ids:
            rec = records_by_id.get(mid)
            if (
                provider is not None
                and provider_id
                and rec is not None
                and callable(embed_record)
                and completed < max_inline
            ):
                try:
                    if await embed_record(provider, provider_id, rec):
                        completed += 1
                        continue
                except Exception as exc:
                    logger.warning(
                        "[MemoryCompanion] 回滚后即时重建向量失败，回退异步队列: memory_id=%s error=%s",
                        mid,
                        exc,
                    )
            remaining_ids.append(mid)

        schedule_fn = getattr(self, "_schedule_memory_embedding", None)
        if callable(schedule_fn):
            for mid in remaining_ids:
                try:
                    schedule_fn(mid, records_by_id.get(mid))
                    scheduled += 1
                except Exception as exc:
                    logger.warning(
                        "[MemoryCompanion] 回滚后入队向量重建失败: memory_id=%s error=%s",
                        mid,
                        exc,
                    )

        if completed > 0:
            inv_vec = getattr(self.store, "invalidate_vector_caches_sync", None)
            if callable(inv_vec):
                try:
                    inv_vec()
                except Exception:
                    pass
            inv_retrieval = getattr(self, "invalidate_retrieval_cache", None)
            if callable(inv_retrieval):
                try:
                    inv_retrieval()
                except Exception:
                    pass
        return completed, scheduled

    async def rollback_mutation_batch(
        self,
        batch_id: str,
        *,
        actor: str = "panel_admin",
        force: bool = False,
    ) -> dict[str, Any]:
        """Idempotently roll back a mutation ledger batch, clear caches, and rebuild missing vectors."""
        result = await self.store.rollback_mutation_batch(
            batch_id,
            actor=actor,
            force=force,
        )
        if isinstance(result, dict) and result.get("status") == "rolled_back":
            inj_cache = getattr(self, "_injection_cache", None)
            if isinstance(inj_cache, dict):
                inj_cache.clear()
            if isinstance(getattr(self, "_retrieval_result_cache", None), dict):
                inv_retrieval = getattr(self, "invalidate_retrieval_cache", None)
                if callable(inv_retrieval):
                    inv_retrieval()
            if hasattr(self, "_person_card_cache"):
                inv_person = getattr(self, "_invalidate_person_card_cache", None)
                if callable(inv_person):
                    inv_person()
            inv_frozen = getattr(self, "_invalidate_frozen_core_memory_cache", None)
            if callable(inv_frozen):
                try:
                    inv_frozen()
                except Exception:
                    pass
            rebuild_ids = list(result.get("embedding_rebuild_ids") or [])
            if rebuild_ids:
                completed, scheduled = await self._rebuild_embeddings_after_rollback(rebuild_ids)
                result["embedding_rebuild_completed"] = completed
                result["embedding_rebuild_scheduled"] = scheduled
        return result

    async def prune_mutation_ledger(self) -> int:
        """Delete expired rows beyond the 30-day rolling TTL."""
        return await self.store.prune_mutation_ledger()

"""SQLite connection lifecycle, read connection pool, recovery, WAL, transactions, and cache invalidation."""
from __future__ import annotations
import asyncio
import os
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable
from ..astrbot_compat import logger
from ..backup_manager import (
    BackupManager,
    DEFAULT_MAX_TOTAL_MB,
    DEFAULT_RETENTION_DAYS,
    validate_custom_backup_dir,
)
from ..memory_atom import row_value
from ..models import MemoryRecord, clean_text, json_loads, utc_now

from .common import (
    CLOSE_DRAIN_TIMEOUT_SECONDS,
    DEFAULT_SQLITE_ANALYSIS_LIMIT,
    MemoryStoreUnavailableError,
    SharedTextCache,
    _read_pool_capacity,
    _run_bounded_pragma_optimize,
    _sqlite_connection_pragmas,
)
from .vectors import DEFAULT_VECTOR_PRECISION


class StoreConnectionMixin:
    """SQLite connection lifecycle, read connection pool, recovery, WAL, transactions, and cache invalidation."""

    def __init__(
        self,
        db_path: Path,
        *,
        read_only: bool = False,
        performance_plan: MemoryPerformancePlan | None = None,
        plugin_version: str = "",
        backup_max_total_mb: int = DEFAULT_MAX_TOTAL_MB,
        backup_retention_days: int = DEFAULT_RETENTION_DAYS,
        backup_dir: str = "",
    ):
        from ..performance_tuning import MemoryPerformancePlan
        self.db_path = Path(db_path)
        self._read_only = bool(read_only)
        self._performance_plan: MemoryPerformancePlan | None = performance_plan
        self._plugin_version: str = clean_text(plugin_version, 64)
        self._backup_max_total_mb: int = max(0, int(backup_max_total_mb))
        self._backup_retention_days: int = max(0, int(backup_retention_days))
        self._default_backups_dir: Path = self.db_path.parent / "backups"
        self._configured_backup_dir: str = ""
        self.backup_manager = BackupManager(
            self._default_backups_dir,
            db_stem=self.db_path.stem,
        )
        if str(backup_dir or "").strip():
            try:
                validated_dir = validate_custom_backup_dir(
                    str(backup_dir),
                    db_path=self.db_path,
                    check_writable=False,
                )
                if validated_dir is not None:
                    self._configured_backup_dir = str(validated_dir)
                    self.backup_manager = BackupManager(
                        validated_dir,
                        db_stem=self.db_path.stem,
                    )
            except ValueError as exc:
                logger.warning(
                    "[MemoryCompanion] 自定义备份目录无效，已回退默认 backups/ 目录: %s",
                    exc,
                )
        if self._read_only:
            if not self.db_path.is_file():
                raise FileNotFoundError(
                    f"memory database does not exist: {self.db_path}"
                )
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = self._open_connection()
        self._lock = threading.RLock()
        # 专用只读连接（WAL 下与主连接写入真正并行）：候选加载等纯读操作
        # 不再排队等主连接写锁，对应 optimization_plan.md §6.1。
        self._read_conn: sqlite3.Connection | None = None
        self._read_lock = threading.RLock()
        # 硬件自适应常驻 LIFO 只读连接池：低配 1-2G 保持 2 路瘦身，中高配扩展至 4-12 路，
        # 面板并发 10+ GET 突发时零排队且完全不与主写锁或 live timeline/vector 读连接争抢。
        self._read_pool_max: int = self._effective_read_pool_capacity()
        self._read_pool_idle: list[sqlite3.Connection] = []
        self._read_pool_all: set[sqlite3.Connection] = set()
        self._read_pool_checked_out: set[sqlite3.Connection] = set()
        self._read_pool_conn_gen: dict[sqlite3.Connection, int] = {}
        self._read_pool_generation: int = 0
        self._read_pool_creating: int = 0
        self._read_pool_draining: bool = False
        self._maintenance_ro_barrier: bool = False
        self._read_pool_cond = threading.Condition()
        self._buckets_cache_lock = threading.Lock()
        self._buckets_cache: dict[tuple[str, bool, bool], list[dict[str, Any]]] = {}
        # 近期时间线单独使用连接，避免与候选读取共用同一把线程锁。
        self._timeline_read_conn: sqlite3.Connection | None = None
        self._timeline_read_lock = threading.RLock()
        # 向量扫描同样单独使用连接：它和候选包在 retrieval._rank_candidates 里
        # 由 asyncio.gather 同时发起，共用一个连接就只能排队（实测两段锁窗口
        # 首尾相接、零重叠，每轮白付约 1 秒）。WAL 下第三条读连接看到的仍是
        # 一致快照，语义不变。
        self._vector_read_conn: sqlite3.Connection | None = None
        self._vector_read_lock = threading.RLock()
        # 向量快照缓存的字节预算。None = 用 core.vector_search.CACHE_BYTES 默认值；
        # service 启动时按 retrieval_advanced.vector_snapshot_cache_mb 注入。
        self.vector_snapshot_cache_bytes: int | None = None
        # 向量存储与内存精度：float32（标准精度，默认）或 float16（半精度省流）。
        self.vector_storage_precision: str = DEFAULT_VECTOR_PRECISION
        # FTS5 是否使用 rowid=memories.rowid 绑定模式（v2 contentless/rowid 架构）。
        self._fts_uses_rowid: bool = True
        # S4：is_archive_ref 生成列是否可用。None = 还没探测（只读库打不开迁移），
        # False 时谓词退回旧的 lower(content) LIKE，老库/只读快照仍可查询。
        self._archive_ref_column_available: bool | None = None
        # S5：has_timeline_ref 生成列是否可用（口径同上）。
        self._timeline_ref_column_available: bool | None = None
        self._operation_condition = threading.Condition()
        self._guard_local = threading.local()
        self._active_tracked_operations = 0
        self._close_callbacks_lock = threading.Lock()
        self._close_callbacks: list[Callable[[], Any]] = []
        self._operation_waiters = 0
        self._operation_owner_stack = ""
        self._record_operation_stacks = False
        self._closing = False
        self._closed = False
        self._close_callbacks_lock = threading.Lock()
        self._close_callbacks: list[Callable[[], Any]] = []
        self._fts_enabled = False
        self._knowledge_trgm_enabled = False
        self._knowledge_cjk_fts_enabled = False
        self._source_fts_enabled = False
        self._savepoint_counter = 0
        self._embedding_candidate_cache_revision = ""
        self._embedding_candidate_cache: dict[
            tuple[str, bool, int],
            list[tuple[MemoryRecord, list[float], str]],
        ] = {}
        self._vector_search_lock = threading.RLock()
        self._vector_search_cache: dict[tuple, Any] = {}
        self._vector_corpus_cache: dict[tuple, Any] = {}
        self._vector_cache_sync_sig: Any = None
        self._vector_cache_epoch: int = 0
        self._vector_build_locks: dict[tuple, threading.Lock] = {}
        self._vector_warmup_lock = threading.Lock()
        self._vector_warmup_tasks: dict[tuple, tuple[asyncio.Task[Any], threading.Event]] = {}
        self._acl_feature_override_cache: dict[
            tuple[str, str], tuple[bool | None, bool | None]
        ] = {}
        # `memory_acl_policies` is administrator configuration: one row per
        # window, no hot writes.  The in-process projection above is therefore
        # authoritative for the synchronous hot path, refreshed by the write
        # path after its transaction commits and reconciled in the background.
        self._acl_projection_pending: dict[
            tuple[str, str], tuple[bool | None, bool | None]
        ] = {}
        self._acl_projection_lock = threading.Lock()
        self._acl_projection_revision = ""
        # Lock-free monotonic write counter for turn-local revision memoization.
        self._mem_rev_base: int = 0
        self._cache_invalidation_lock = threading.Lock()
        self._cache_invalidation_callbacks: dict[str, Callable[[], None]] = {}
        self._core_memory_invalidation_lock = threading.Lock()
        self._core_memory_invalidation_callbacks: dict[str, Callable[..., None]] = {}
        self.haystack_cache = SharedTextCache(4096)
        self._last_wal_health: dict[str, Any] = {}
        self._last_database_error: dict[str, Any] = {}
        self._last_recovery_failure: dict[str, Any] = {}
        self._database_recovery_attempts = 0
        self._database_recovery_successes = 0
        # Set once ``initialize`` proved the file really is our schema.  A
        # reconnect must never adopt a fresh/foreign file just because SQLite
        # happily created an empty database at the same path.
        self._schema_ready = False
        self.last_schema_backup_path = ""
        self._context_checkpoint_sessions: set[str] = set()

    @property
    def _mem_rev_counter(self) -> int:
        """Lock-free monotonic write counter for turn-local revision memoization."""
        base = int(getattr(self, "_mem_rev_base", 0) or 0)
        if getattr(self, "_closed", False):
            return base
        conn = getattr(self, "_conn", None)
        if conn is None:
            return base
        try:
            return base + int(conn.total_changes)
        except sqlite3.Error:
            return base

    def _effective_sqlite_pragmas(self, *, role: str) -> dict[str, Any]:
        plan = getattr(self, "_performance_plan", None)
        norm_role = str(role or "main").strip().lower()
        if plan is not None:
            pragmas = dict(plan.sqlite_pragmas())
            if (
                sys.platform == "win32"
                and "performance.sqlite_mmap_size_mb" not in getattr(plan, "overrides", {})
            ):
                pragmas["mmap_size"] = 0
            raw_cache = int(pragmas.get("cache_size", -8192))
            if raw_cache < 0:
                abs_kb = abs(raw_cache)
                if norm_role == "pool":
                    pragmas["cache_size"] = -min(abs_kb, 8192)
                elif norm_role == "read":
                    pragmas["cache_size"] = -min(abs_kb, 16384)
            return pragmas
        pragmas = _sqlite_connection_pragmas(role=norm_role)
        pragmas.setdefault("synchronous", "NORMAL")
        return pragmas

    def _effective_read_pool_capacity(self) -> int:
        plan = getattr(self, "_performance_plan", None)
        if plan is not None:
            return min(4, max(1, int(plan.sqlite_read_pool_size)))
        return _read_pool_capacity()

    def is_write_lock_busy(self) -> bool:
        """Non-blocking probe indicating whether another thread currently holds the SQLite write lock."""
        acquired = self._lock.acquire(blocking=False)
        if not acquired:
            return True
        self._lock.release()
        return False

    def invalidate_vector_caches_sync(self) -> None:
        """Clear vector search, corpus, EVT, CSLS, and entity vector pool caches safely."""
        from ..csls_index import clear_csls_index_cache
        from ..entity_vector_pool import clear_entity_vector_pool_cache
        from ..evt_probe_pool import clear_evt_probe_pool_cache

        with self._vector_search_lock:
            self._vector_search_cache.clear()
            self._vector_corpus_cache.clear()
            self._vector_cache_sync_sig = None
            self._vector_cache_epoch = int(getattr(self, "_vector_cache_epoch", 0)) + 1
            clear_evt_probe_pool_cache(self)
            clear_csls_index_cache(self)
            clear_entity_vector_pool_cache(self)

    def register_core_memory_invalidation(self, name: str, callback: Callable[..., None]) -> None:
        """Register a listener invoked when core_memory rows are deleted or cleared."""
        key = clean_text(name, 80)
        if not key or not callable(callback):
            return
        with self._core_memory_invalidation_lock:
            self._core_memory_invalidation_callbacks[key] = callback

    @staticmethod
    def _row_is_core_memory(row: Any) -> bool:
        if row is None:
            return False
        mtype = clean_text(row_value(row, "memory_type", ""), 80).lower()
        if mtype == "core_memory":
            return True
        meta_raw = row_value(row, "metadata", "")
        if isinstance(meta_raw, dict):
            return bool(meta_raw.get("core_memory"))
        if isinstance(meta_raw, str) and "core_memory" in meta_raw:
            parsed = json_loads(meta_raw, {})
            if isinstance(parsed, dict):
                return bool(parsed.get("core_memory"))
            return True
        return False

    def _notify_core_memory_mutation_sync(self, *, reason: str = "", memory_id: str = "") -> None:
        with self._core_memory_invalidation_lock:
            callbacks = list(self._core_memory_invalidation_callbacks.items())
        for name, callback in callbacks:
            try:
                callback(reason=reason, memory_id=memory_id)
            except Exception as exc:
                logger.warning(
                    "[MemoryCompanion] core_memory 失效回调失败，已跳过: name=%s reason=%s error=%s",
                    name,
                    reason,
                    exc,
                )

    def _apply_memory_pragmas(self, connection: sqlite3.Connection, *, role: str) -> None:
        pragmas = self._effective_sqlite_pragmas(role=role)
        mmap_size = int(pragmas.get("mmap_size", 0) or 0)
        statements = [
            f"PRAGMA cache_size={int(pragmas['cache_size'])}",
            f"PRAGMA temp_store={pragmas['temp_store']}",
            f"PRAGMA mmap_size={mmap_size}",
        ]
        if role == "main" and not self._read_only:
            sync_mode = str(pragmas.get("synchronous", "NORMAL") or "NORMAL").upper()
            if sync_mode not in {"NORMAL", "FULL"}:
                sync_mode = "NORMAL"
            statements.append(f"PRAGMA synchronous={sync_mode}")
        for statement in statements:
            try:
                connection.execute(statement)
            except sqlite3.OperationalError:
                pass

    def apply_performance_plan(self, plan: MemoryPerformancePlan) -> dict[str, Any]:
        """Hot-reload SQLite PRAGMAs and roll over LIFO read-pool generation safely."""
        self._performance_plan = plan
        self.vector_storage_precision = plan.vector_precision
        if not self._closed:
            with self._lock:
                if not self._closed:
                    self._apply_memory_pragmas(self._conn, role="main")
            for conn_attr, lock_attr in (
                ("_read_conn", "_read_lock"),
                ("_timeline_read_conn", "_timeline_read_lock"),
                ("_vector_read_conn", "_vector_read_lock"),
            ):
                lock = getattr(self, lock_attr)
                with lock:
                    conn = getattr(self, conn_attr, None)
                    if conn is not None and not self._closed:
                        self._apply_memory_pragmas(conn, role="read")

        idle_to_close: list[sqlite3.Connection] = []
        with self._read_pool_cond:
            self._read_pool_max = min(4, max(1, int(plan.sqlite_read_pool_size)))
            self._read_pool_generation += 1
            new_generation = self._read_pool_generation
            idle_to_close = list(self._read_pool_idle)
            self._read_pool_idle.clear()
            for conn in idle_to_close:
                self._read_pool_all.discard(conn)
                self._read_pool_conn_gen.pop(conn, None)
            self._read_pool_cond.notify_all()
        for conn in idle_to_close:
            try:
                conn.close()
            except sqlite3.Error:
                pass

        effective_mmap_mb = (
            0
            if (
                sys.platform == "win32"
                and "performance.sqlite_mmap_size_mb" not in getattr(plan, "overrides", {})
            )
            else plan.sqlite_mmap_size_mb
        )
        return {
            "read_pool_generation": new_generation,
            "read_pool_max": self._read_pool_max,
            "idle_connections_recycled": len(idle_to_close),
            "cache_size_mb": plan.sqlite_cache_size_mb,
            "mmap_size_mb": effective_mmap_mb,
            "synchronous": plan.sqlite_synchronous,
            "vector_precision": plan.vector_precision,
        }

    def _open_connection(self) -> sqlite3.Connection:
        database = str(self.db_path)
        uri = False
        if self._read_only:
            database = f"{self.db_path.resolve().as_uri()}?mode=ro"
            uri = True
        connection = sqlite3.connect(
            database,
            timeout=3.0,
            check_same_thread=False,
            uri=uri,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=3000")
        if not self._read_only:
            connection.execute("PRAGMA wal_autocheckpoint=500")
            try:
                connection.execute(f"PRAGMA analysis_limit={DEFAULT_SQLITE_ANALYSIS_LIMIT}")
            except sqlite3.OperationalError:
                pass
        self._apply_memory_pragmas(connection, role="main")
        return connection

    def _open_dedicated_read_connection(self, *, role: str = "read") -> sqlite3.Connection:
        """Open one worker-thread-shared read-only connection.

        Every dedicated reader (candidate bundle, timeline, vector scan) is a
        plain ``mode=ro`` handle with memory-adaptive cache/temp/mmap settings;
        pooled overflow readers pass ``role="pool"`` to cap per-connection cache.
        """
        conn = sqlite3.connect(
            f"{self.db_path.resolve().as_uri()}?mode=ro",
            timeout=3.0,
            check_same_thread=False,
            uri=True,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=3000")
        self._apply_memory_pragmas(conn, role=role)
        return conn

    def _assert_read_connection_open_allowed_sync(self) -> None:
        if self._closed:
            raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
        if self._closing and not self._is_in_guarded_operation():
            raise sqlite3.OperationalError("database is closing")
        if self._maintenance_ro_barrier:
            raise sqlite3.OperationalError("database is busy (maintenance barrier active)")
        if self._read_pool_draining:
            raise sqlite3.OperationalError("database is closing")

    def _ensure_read_connection(self) -> sqlite3.Connection:
        """Lazily open a dedicated read-only connection.

        Under WAL this reader runs concurrently with the main connection's
        writes, so pure-read paths (candidate loading) stop queueing behind
        the main write lock. Read-only stores simply reuse the main
        connection, which is already opened with mode=ro.
        """
        if self._read_only:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            if self._closing and not self._is_in_guarded_operation():
                raise sqlite3.OperationalError("database is closing")
            return self._conn
        self._assert_read_connection_open_allowed_sync()
        conn = self._read_conn
        if conn is None:
            with self._read_lock:
                self._assert_read_connection_open_allowed_sync()
                conn = self._read_conn
                if conn is None:
                    new_conn = self._open_dedicated_read_connection()
                    with self._read_pool_cond:
                        if (
                            self._closed
                            or self._maintenance_ro_barrier
                            or self._read_pool_draining
                            or (self._closing and not self._is_in_guarded_operation())
                        ):
                            try:
                                new_conn.close()
                            except sqlite3.Error:
                                pass
                            self._assert_read_connection_open_allowed_sync()
                        self._read_conn = new_conn
                        conn = new_conn
        return conn

    def _read_connection_for_bundle(self) -> tuple[sqlite3.Connection, threading.RLock]:
        if self._read_only:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            if self._closing and not self._is_in_guarded_operation():
                raise sqlite3.OperationalError("database is closing")
            return self._conn, self._lock
        return self._ensure_read_connection(), self._read_lock

    def _ensure_timeline_read_connection(self) -> sqlite3.Connection:
        if self._read_only:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            if self._closing and not self._is_in_guarded_operation():
                raise sqlite3.OperationalError("database is closing")
            return self._conn
        self._assert_read_connection_open_allowed_sync()
        conn = self._timeline_read_conn
        if conn is None:
            with self._timeline_read_lock:
                self._assert_read_connection_open_allowed_sync()
                conn = self._timeline_read_conn
                if conn is None:
                    new_conn = self._open_dedicated_read_connection()
                    with self._read_pool_cond:
                        if (
                            self._closed
                            or self._maintenance_ro_barrier
                            or self._read_pool_draining
                            or (self._closing and not self._is_in_guarded_operation())
                        ):
                            try:
                                new_conn.close()
                            except sqlite3.Error:
                                pass
                            self._assert_read_connection_open_allowed_sync()
                        self._timeline_read_conn = new_conn
                        conn = new_conn
        return conn

    def _timeline_read_connection(self) -> tuple[sqlite3.Connection, threading.RLock]:
        if self._read_only:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            if self._closing and not self._is_in_guarded_operation():
                raise sqlite3.OperationalError("database is closing")
            return self._conn, self._lock
        return self._ensure_timeline_read_connection(), self._timeline_read_lock

    def _ensure_vector_read_connection(self) -> sqlite3.Connection:
        if self._read_only:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            if self._closing and not self._is_in_guarded_operation():
                raise sqlite3.OperationalError("database is closing")
            return self._conn
        self._assert_read_connection_open_allowed_sync()
        conn = self._vector_read_conn
        if conn is None:
            with self._vector_read_lock:
                self._assert_read_connection_open_allowed_sync()
                conn = self._vector_read_conn
                if conn is None:
                    new_conn = self._open_dedicated_read_connection()
                    with self._read_pool_cond:
                        if (
                            self._closed
                            or self._maintenance_ro_barrier
                            or self._read_pool_draining
                            or (self._closing and not self._is_in_guarded_operation())
                        ):
                            try:
                                new_conn.close()
                            except sqlite3.Error:
                                pass
                            self._assert_read_connection_open_allowed_sync()
                        self._vector_read_conn = new_conn
                        conn = new_conn
        return conn

    def _vector_read_connection(self) -> tuple[sqlite3.Connection, threading.RLock]:
        """Reader pair for the exact embedding scan.

        Must stay distinct from ``_read_connection_for_bundle``: the candidate
        bundle and the vector scan are started together by ``asyncio.gather``
        in ``retrieval._rank_candidates``, so sharing one connection/lock
        serializes them (observed: lock windows [28..886ms] then
        [904..2437ms] with zero overlap, ~1.2s wasted per turn). Read-only
        stores keep reusing the main connection, which is already ``mode=ro``.
        """
        if self._read_only:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            if self._closing and not self._is_in_guarded_operation():
                raise sqlite3.OperationalError("database is closing")
            return self._conn, self._lock
        return self._ensure_vector_read_connection(), self._vector_read_lock

    def _acquire_pooled_read_conn_sync(self) -> sqlite3.Connection:
        """Check out a warm read-only connection from the bounded LIFO overflow pool."""
        while True:
            should_open = False
            open_gen = 0
            stale_conn: sqlite3.Connection | None = None
            with self._read_pool_cond:
                self._assert_read_connection_open_allowed_sync()
                extra_cap = max(1, int(getattr(self, "_read_pool_max", 2) or 2) - 1)
                if self._read_pool_idle:
                    candidate = self._read_pool_idle.pop()
                    if self._read_pool_conn_gen.get(candidate) == self._read_pool_generation:
                        self._read_pool_checked_out.add(candidate)
                        return candidate
                    self._read_pool_all.discard(candidate)
                    self._read_pool_conn_gen.pop(candidate, None)
                    stale_conn = candidate
                elif len(self._read_pool_all) + self._read_pool_creating < extra_cap:
                    open_gen = self._read_pool_generation
                    self._read_pool_creating += 1
                    should_open = True
                else:
                    self._read_pool_cond.wait(timeout=0.05)
                    continue
            if stale_conn is not None:
                try:
                    stale_conn.close()
                except sqlite3.Error:
                    pass
                continue
            if should_open:
                try:
                    conn = self._open_dedicated_read_connection(role="pool")
                except BaseException:
                    with self._read_pool_cond:
                        self._read_pool_creating = max(0, self._read_pool_creating - 1)
                        self._read_pool_cond.notify_all()
                    raise
                discard_stale = False
                with self._read_pool_cond:
                    self._read_pool_creating = max(0, self._read_pool_creating - 1)
                    if (
                        self._closed
                        or self._read_pool_draining
                        or self._maintenance_ro_barrier
                        or (self._closing and not self._is_in_guarded_operation())
                    ):
                        self._read_pool_cond.notify_all()
                        try:
                            conn.close()
                        except sqlite3.Error:
                            pass
                        self._assert_read_connection_open_allowed_sync()
                    if open_gen != self._read_pool_generation:
                        discard_stale = True
                        self._read_pool_cond.notify_all()
                    else:
                        self._read_pool_all.add(conn)
                        self._read_pool_checked_out.add(conn)
                        self._read_pool_conn_gen[conn] = open_gen
                        return conn
                if discard_stale:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass

    def _release_pooled_read_conn_sync(
        self,
        conn: sqlite3.Connection,
        *,
        broken: bool = False,
    ) -> None:
        close_now = broken
        with self._read_pool_cond:
            self._read_pool_checked_out.discard(conn)
            conn_gen = self._read_pool_conn_gen.get(conn)
            if (
                self._closed
                or self._read_pool_draining
                or self._maintenance_ro_barrier
                or broken
                or conn_gen != self._read_pool_generation
            ):
                self._read_pool_all.discard(conn)
                self._read_pool_conn_gen.pop(conn, None)
                close_now = True
            else:
                self._read_pool_idle.append(conn)
            self._read_pool_cond.notify_all()
        if close_now:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _close_read_pool_sync(
        self,
        *,
        drain_timeout: float = 5.0,
        force_interrupt: bool = False,
        keep_draining: bool = False,
    ) -> None:
        with self._read_pool_cond:
            self._read_pool_generation += 1
            self._read_pool_draining = True
            to_close = list(self._read_pool_idle)
            self._read_pool_idle.clear()
            for conn in to_close:
                self._read_pool_all.discard(conn)
                self._read_pool_conn_gen.pop(conn, None)
            self._read_pool_cond.notify_all()
        for conn in to_close:
            try:
                conn.close()
            except Exception:
                pass
        deadline = time.monotonic() + max(0.0, float(drain_timeout))
        stragglers: list[sqlite3.Connection] = []
        with self._read_pool_cond:
            while self._read_pool_checked_out or self._read_pool_creating > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._read_pool_cond.wait(timeout=min(0.05, remaining))
            if force_interrupt and self._read_pool_checked_out:
                stragglers = list(self._read_pool_checked_out)
                for conn in stragglers:
                    self._read_pool_checked_out.discard(conn)
                    self._read_pool_all.discard(conn)
                    self._read_pool_conn_gen.pop(conn, None)
            if (
                not force_interrupt
                and not keep_draining
                and not self._maintenance_ro_barrier
                and not self._closing
                and not self._closed
            ):
                self._read_pool_draining = False
            self._read_pool_cond.notify_all()
        for conn in stragglers:
            try:
                conn.interrupt()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass

    def _close_all_read_connections_sync(
        self,
        *,
        drain_timeout: float = 5.0,
        force_interrupt: bool = False,
        keep_draining: bool = False,
    ) -> None:
        """Close the pooled reader set and all 3 dedicated read-only handles.

        Shared by ``close()``, ``_recover_connection_sync()``,
        ``reset_connection_after_failed_initialize()``, and
        ``_optimize_and_shrink_sync()`` so no read handle is ever left pointing
        at a stale file descriptor or blocking WAL truncation / VACUUM.
        """
        try:
            self._close_read_pool_sync(
                drain_timeout=drain_timeout,
                force_interrupt=force_interrupt,
                keep_draining=keep_draining,
            )
        except Exception:
            logger.warning("[MemoryCompanion] 关闭只读连接池失败", exc_info=True)
        for conn_attr, lock_attr in (
            ("_read_conn", "_read_lock"),
            ("_timeline_read_conn", "_timeline_read_lock"),
            ("_vector_read_conn", "_vector_read_lock"),
        ):
            try:
                lock = getattr(self, lock_attr)
                with lock:
                    conn = getattr(self, conn_attr, None)
                    setattr(self, conn_attr, None)
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
            except Exception:
                logger.warning(
                    "[MemoryCompanion] 关闭专用只读连接 %s 失败",
                    conn_attr,
                    exc_info=True,
                )

    @contextmanager
    def _maintenance_ro_barrier_sync(self, *, drain_timeout: float = 5.0):
        """Block reopening any read-only connection while VACUUM/truncation runs."""
        with self._read_pool_cond:
            self._maintenance_ro_barrier = True
            self._read_pool_draining = True
            self._read_pool_cond.notify_all()
        try:
            self._close_all_read_connections_sync(
                drain_timeout=drain_timeout,
                force_interrupt=False,
                keep_draining=True,
            )
            yield
        finally:
            with self._read_pool_cond:
                self._maintenance_ro_barrier = False
                if not self._closing and not self._closed:
                    self._read_pool_draining = False
                self._read_pool_cond.notify_all()

    @contextmanager
    def _read_conn_sync(self):
        """Yield a non-blocking read-only connection from the persistent LIFO pool.

        - Preserves read-your-own-writes when the calling thread has an open
          uncommitted transaction on ``self._conn``.
        - Uses ``_read_conn`` (slot #0) under ``_read_lock`` when immediately free,
          keeping the hottest page cache warm under light load.
        - On concurrent bursts (e.g. parallel dashboard GETs or multi-group hooks),
          immediately checks out additional persistent ``mode=ro`` handles from
          the hardware-scaled LIFO pool without queueing behind ``_read_lock``,
          ``_timeline_read_lock``, ``_vector_read_lock``, or main ``self._lock``.
        """
        if self._read_only:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            if self._closing and not self._is_in_guarded_operation():
                raise sqlite3.OperationalError("database is closing")
            if self._lock.acquire(blocking=False):
                try:
                    if self._closed:
                        raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
                    yield self._conn
                finally:
                    self._lock.release()
                return
            if self.db_path.is_file():
                conn = self._acquire_pooled_read_conn_sync()
                broken = False
                try:
                    yield conn
                except sqlite3.DatabaseError:
                    broken = True
                    raise
                finally:
                    self._release_pooled_read_conn_sync(conn, broken=broken)
                return
            with self._lock:
                if self._closed:
                    raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
                yield self._conn
            return
        if self._closed:
            raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
        if self._closing and not self._is_in_guarded_operation():
            raise sqlite3.OperationalError("database is closing")
        if self._maintenance_ro_barrier:
            raise sqlite3.OperationalError("database is busy (maintenance barrier active)")
        if self._lock.acquire(blocking=False):
            try:
                if self._closed:
                    raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
                if self._conn.in_transaction:
                    yield self._conn
                    return
            finally:
                self._lock.release()
        if self._read_lock.acquire(blocking=False):
            try:
                conn, _lock = self._read_connection_for_bundle()
                yield conn
            finally:
                self._read_lock.release()
            return
        conn = self._acquire_pooled_read_conn_sync()
        broken = False
        try:
            yield conn
        except sqlite3.DatabaseError:
            broken = True
            raise
        finally:
            self._release_pooled_read_conn_sync(conn, broken=broken)

    @staticmethod
    def _is_database_path_error(error: BaseException) -> bool:
        if not isinstance(error, sqlite3.OperationalError):
            return False
        if isinstance(error, MemoryStoreUnavailableError):
            # Already diagnosed: the reconnect was attempted and reported.
            # Retrying it again would just multiply the wait.
            return False
        message = str(error).strip().lower()
        return "unable to open database file" in message or "cannot open database" in message

    @staticmethod
    def _directory_is_writable(path: Path) -> bool:
        """Prove writability by creating a file, not by trusting ``os.access``.

        ``os.access`` returns the advisory bits and lies on Windows for
        inherited/deny ACEs, which is exactly the situation that makes SQLite
        report "unable to open database file" in the first place.
        """
        try:
            fd, probe = tempfile.mkstemp(prefix=".memory-write-probe-", dir=str(path))
        except OSError:
            return False
        try:
            os.close(fd)
            os.unlink(probe)
        except OSError:
            return False
        return True

    def _database_open_diagnostics_sync(self, error: BaseException | None = None) -> dict[str, Any]:
        """Collect everything needed to explain a failed database open."""
        snapshot = self._database_file_snapshot()
        directory = self.db_path.parent
        directory_exists = directory.is_dir()
        directory_writable = self._directory_is_writable(directory) if directory_exists else False
        message = clean_text(error, 500) if error is not None else ""
        lowered = message.lower()
        if not directory_exists:
            reason = "database_directory_missing"
            hint = f"记忆库目录不存在：{directory}。请检查数据目录是否被移动或删除。"
        elif not snapshot["db_exists"]:
            reason = "database_file_missing"
            hint = (
                f"记忆库文件不存在：{self.db_path}。"
                "请从备份恢复 memory_companion.db 后重启插件；插件不会用空库覆盖真实记忆。"
            )
        elif not directory_writable:
            reason = "database_directory_not_writable"
            hint = (
                f"记忆库目录不可写：{directory}。"
                "常见原因是目录权限被改、被设为只读，或被同步盘/杀毒软件的文件夹保护接管。"
            )
        elif "readonly" in lowered or "read-only" in lowered:
            reason = "database_readonly"
            hint = f"记忆库文件是只读的：{self.db_path}。请去掉只读属性或修正文件权限后重试。"
        elif "locked" in lowered or "busy" in lowered:
            reason = "database_locked"
            hint = f"记忆库被其它进程占用：{self.db_path}。请关闭占用该文件的备份/同步/扫描工具后重试。"
        elif "not a database" in lowered or "malformed" in lowered:
            reason = "database_not_a_database"
            hint = f"记忆库文件不是有效的 SQLite 数据库：{self.db_path}。请从备份恢复该文件。"
        else:
            reason = "database_open_failed"
            hint = (
                f"无法打开记忆库：{self.db_path}（{message or 'unknown error'}）。"
                f"数据目录可写={directory_writable}，库文件={snapshot['db_bytes']} 字节。"
            )
        return {
            "recorded_at": utc_now(),
            "db_path": str(self.db_path),
            "db_path_exists": snapshot["db_exists"],
            "db_bytes": snapshot["db_bytes"],
            "wal_bytes": snapshot["wal_bytes"],
            "shm_bytes": snapshot["shm_bytes"],
            "directory": str(directory),
            "directory_exists": directory_exists,
            "directory_writable": directory_writable,
            "message": message,
            "sqlite_errorcode": getattr(error, "sqlite_errorcode", None),
            "sqlite_errorname": clean_text(getattr(error, "sqlite_errorname", ""), 80),
            "reason": reason,
            "hint": hint,
        }

    def _database_unavailable_error(
        self,
        error: BaseException | None,
        *,
        reason: str = "",
        attempts: int = 0,
    ) -> MemoryStoreUnavailableError:
        diagnostics = self._database_open_diagnostics_sync(error)
        diagnostics["recovery_attempts"] = max(0, int(attempts))
        resolved_reason = reason or clean_text(diagnostics.get("reason"), 80) or "database_open_failed"
        hint = clean_text(diagnostics.get("hint"), 600)
        detail = clean_text(error, 300) if error is not None else ""
        message = f"记忆库暂时无法写入（{detail or resolved_reason}）"
        if hint:
            message = f"{message}。{hint}"
        return MemoryStoreUnavailableError(
            message,
            reason=resolved_reason,
            diagnostics=diagnostics,
            original=error,
        )

    def _open_verified_connection_sync(self) -> sqlite3.Connection:
        """Open a replacement connection and verify it is still our database."""
        replacement = self._open_connection()
        try:
            replacement.execute("PRAGMA journal_mode=WAL")
            replacement.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            if self._schema_ready and not self._connection_has_table(replacement, "memories"):
                raise MemoryStoreUnavailableError(
                    f"记忆库文件里没有 memories 表，已放弃用它替换当前连接：{self.db_path}",
                    reason="database_schema_missing",
                    diagnostics=self._database_open_diagnostics_sync(),
                )
        except BaseException:
            replacement.close()
            raise
        return replacement

    @staticmethod
    def _connection_has_table(connection: sqlite3.Connection, table: str) -> bool:
        row = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        return row is not None

    def _recover_connection_sync(self) -> None:
        """Replace a broken connection without ever creating an empty database.

        A single reopen is not enough on Windows: antivirus/backup/sync tools
        hold the database file for a few hundred milliseconds at a time, and a
        reopen attempted inside that window fails with the very same
        "unable to open database file".  That is why "retry once" looked like a
        random failure to users.  Retry with a short backoff instead, and if it
        still fails, raise a diagnosable error that names the real cause.
        """
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError("memory database is closed")
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            if not self.db_path.is_file():
                raise self._database_unavailable_error(None, reason="database_file_missing")
            backoff = self.DATABASE_RECOVERY_OPEN_BACKOFF_SECONDS
            last_error: BaseException | None = None
            for attempt in range(1, self.DATABASE_RECOVERY_OPEN_ATTEMPTS + 1):
                try:
                    replacement = self._open_verified_connection_sync()
                    break
                except MemoryStoreUnavailableError:
                    raise
                except (sqlite3.Error, OSError) as error:
                    last_error = error
                    if attempt >= self.DATABASE_RECOVERY_OPEN_ATTEMPTS:
                        raise self._database_unavailable_error(
                            error,
                            attempts=attempt,
                        ) from error
                    time.sleep(backoff[min(attempt - 1, len(backoff) - 1)])
            else:  # pragma: no cover - the loop always breaks or raises
                raise self._database_unavailable_error(last_error)
            previous = self._conn
            try:
                self._mem_rev_base += int(previous.total_changes) + 1
            except sqlite3.Error:
                self._mem_rev_base += 1
            self._conn = replacement
            try:
                previous.close()
            except sqlite3.Error:
                pass
        with self._buckets_cache_lock:
            self._buckets_cache.clear()
        self._close_all_read_connections_sync()

    def _run_with_database_recovery_sync(self, operation: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return operation(*args, **kwargs)
        except sqlite3.OperationalError as error:
            if not self._is_database_path_error(error):
                raise
            self._database_recovery_attempts += 1
            error_details = {
                "recorded_at": utc_now(),
                "message": clean_text(error, 500),
                "sqlite_errorcode": getattr(error, "sqlite_errorcode", None),
                "sqlite_errorname": clean_text(getattr(error, "sqlite_errorname", ""), 80),
                **self._database_file_snapshot(),
            }
            self._last_database_error = dict(error_details)
            try:
                health = self._wal_health_sync(checkpoint=False)
            except Exception as health_error:
                health = {
                    "health_error": clean_text(health_error, 500),
                    **self._database_file_snapshot(),
                }
            self._last_wal_health = {
                **health,
                "last_database_error": dict(error_details),
                "database_recovery_attempts": self._database_recovery_attempts,
                "database_recovery_successes": self._database_recovery_successes,
            }
            with self._lock:
                if self._conn.in_transaction:
                    self._conn.rollback()
            try:
                self._recover_connection_sync()
            except BaseException as recovery_error:
                failure = {
                    "recorded_at": utc_now(),
                    "operation": clean_text(getattr(operation, "__name__", ""), 120),
                    "sqlite_error": clean_text(error, 500),
                    "recovery_error": clean_text(recovery_error, 800),
                    "reason": clean_text(getattr(recovery_error, "reason", ""), 80)
                    or "database_unavailable",
                    "diagnostics": dict(
                        getattr(recovery_error, "diagnostics", {}) or self._database_file_snapshot()
                    ),
                    "database_recovery_attempts": self._database_recovery_attempts,
                }
                self._last_recovery_failure = failure
                self._last_wal_health = {
                    **self._last_wal_health,
                    "last_recovery_failure": dict(failure),
                }
                logger.warning(
                    "[MemoryCompanion] 记忆库连接重建失败 operation=%s reason=%s: %s",
                    failure["operation"] or "unknown",
                    failure["reason"],
                    failure["recovery_error"],
                )
                raise
            self._database_recovery_successes += 1
            # The standing failure is over; keep it only in the error history.
            self._last_recovery_failure = {}
            return operation(*args, **kwargs)

    def register_close_callback(self, callback: Callable[[], Any]) -> None:
        """Register a consumer shutdown hook invoked before store connections close."""
        if not callable(callback):
            return
        with self._close_callbacks_lock:
            if not self._is_closing():
                if callback not in self._close_callbacks:
                    self._close_callbacks.append(callback)
                return
        try:
            callback()
        except Exception:
            logger.warning("[MemoryCompanion] 关闭回调执行失败", exc_info=True)

    def _is_closing(self) -> bool:
        return bool(self._closing or self._closed)

    def _is_in_guarded_operation(self) -> bool:
        return int(getattr(self._guard_local, "depth", 0) or 0) > 0

    async def _run_sync(self, operation: Any, *args: Any, **kwargs: Any) -> Any:
        """Run a synchronous database operation off-loop under the shutdown barrier."""
        return await asyncio.to_thread(
            self._guard_operation_sync,
            operation,
            *args,
            **kwargs,
        )

    async def _run_recoverable_database_operation(self, operation: Any, *args: Any, **kwargs: Any) -> Any:
        return await self._run_sync(
            self._run_with_database_recovery_sync,
            operation,
            *args,
            **kwargs,
        )

    def _guard_operation_sync(self, operation: Any, *args: Any, **kwargs: Any) -> Any:
        """Run a SQLite operation while participating in the close barrier."""
        depth = int(getattr(self._guard_local, "depth", 0) or 0)
        if depth > 0:
            self._guard_local.depth = depth + 1
            try:
                return operation(*args, **kwargs)
            finally:
                self._guard_local.depth = depth
        with self._operation_condition:
            if self._closing or self._closed:
                raise sqlite3.OperationalError("database is closing")
            self._active_tracked_operations += 1
            self._operation_owner_stack = (
                "".join(traceback.format_stack(limit=8))
                if self._record_operation_stacks
                else ""
            )
        self._guard_local.depth = 1
        try:
            return operation(*args, **kwargs)
        finally:
            self._guard_local.depth = 0
            with self._operation_condition:
                self._active_tracked_operations -= 1
                self._operation_owner_stack = ""
                if self._operation_waiters:
                    self._operation_condition.notify_all()

    async def _run_tracked_operation(
        self,
        operation: Any,
        *args: Any,
        closed_result: Any = None,
    ) -> Any:
        """Keep a queued executor write alive until store shutdown can flush it."""

        with self._operation_condition:
            if self._closing or self._closed:
                return closed_result
            self._active_tracked_operations += 1

        def run() -> Any:
            try:
                return operation(*args)
            finally:
                with self._operation_condition:
                    self._active_tracked_operations -= 1
                    self._operation_condition.notify_all()

        try:
            future = asyncio.get_running_loop().run_in_executor(None, run)
        except BaseException:
            with self._operation_condition:
                self._active_tracked_operations -= 1
                self._operation_condition.notify_all()
            raise
        return await asyncio.shield(future)

    def _database_file_snapshot(self) -> dict[str, Any]:
        def size(path: Path) -> int:
            try:
                return int(path.stat().st_size)
            except OSError:
                return -1

        wal_path = Path(str(self.db_path) + "-wal")
        shm_path = Path(str(self.db_path) + "-shm")
        return {
            "db_exists": self.db_path.is_file(),
            "db_bytes": size(self.db_path),
            "wal_exists": wal_path.is_file(),
            "wal_bytes": size(wal_path),
            "shm_exists": shm_path.is_file(),
            "shm_bytes": size(shm_path),
        }

    async def wal_health(self, *, checkpoint: bool = False) -> dict[str, Any]:
        return await self._run_sync(self._wal_health_sync, checkpoint)

    def _wal_health_sync(self, checkpoint: bool = False) -> dict[str, Any]:
        result = self._database_file_snapshot()
        result.update(
            {
                "checkpoint_attempted": False,
                "checkpoint_busy": None,
                "checkpoint_log_frames": None,
                "checkpointed_frames": None,
            }
        )
        with self._lock:
            result["in_transaction"] = bool(self._conn.in_transaction)
            result["busy_timeout_ms"] = int(self._conn.execute("PRAGMA busy_timeout").fetchone()[0] or 0)
            result["wal_autocheckpoint_pages"] = int(
                self._conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0] or 0
            )
            if checkpoint and not self._conn.in_transaction:
                row = self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                result["checkpoint_attempted"] = True
                if row is not None and len(row) >= 3:
                    result["checkpoint_busy"] = int(row[0] or 0)
                    result["checkpoint_log_frames"] = int(row[1] or 0)
                    result["checkpointed_frames"] = int(row[2] or 0)
        result.update({f"after_{key}": value for key, value in self._database_file_snapshot().items()})
        result["database_recovery_attempts"] = self._database_recovery_attempts
        result["database_recovery_successes"] = self._database_recovery_successes
        if self._last_database_error:
            result["last_database_error"] = dict(self._last_database_error)
        self._last_wal_health = dict(result)
        return result

    async def wal_checkpoint_truncate(self, *, min_wal_bytes: int = 8 * 1024 * 1024) -> dict[str, Any]:
        """Best-effort TRUNCATE checkpoint to bound the WAL file size.

        A long-running WAL reader (the dedicated candidate-load connection) can
        keep the passive auto-checkpoint from ever truncating the ``-wal`` file,
        so it grows to its high-water mark and stays there — a 146MB WAL was
        observed in production, which slows every subsequent read. This runs a
        ``wal_checkpoint(TRUNCATE)`` on the main connection only when the WAL is
        above ``min_wal_bytes`` and no write transaction is active; a busy
        result is not an error.
        """
        return await self._run_sync(
            self._wal_checkpoint_truncate_sync,
            min_wal_bytes,
        )

    def _wal_checkpoint_truncate_sync(self, min_wal_bytes: int) -> dict[str, Any]:
        result = self._database_file_snapshot()
        result.update(
            {
                "checkpoint_attempted": False,
                "checkpoint_mode": "truncate",
                "checkpoint_busy": None,
                "checkpoint_log_frames": None,
                "checkpointed_frames": None,
            }
        )
        if self._read_only:
            result["skipped"] = "read_only"
            return result
        if result.get("wal_bytes", -1) < max(0, int(min_wal_bytes)):
            result["skipped"] = "below_threshold"
            return result
        with self._lock:
            if self._conn.in_transaction:
                result["skipped"] = "in_transaction"
                return result
            try:
                passive_row = self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                result["checkpoint_attempted"] = True
                result["checkpoint_mode"] = "passive"
                passive_busy = int(passive_row[0] or 0) if passive_row and len(passive_row) >= 3 else 1
                if passive_row is not None and len(passive_row) >= 3:
                    result["checkpoint_busy"] = passive_busy
                    result["checkpoint_log_frames"] = int(passive_row[1] or 0)
                    result["checkpointed_frames"] = int(passive_row[2] or 0)
                    result["passive_busy"] = passive_busy
                if passive_busy == 0:
                    prev_timeout = 3000
                    try:
                        to_row = self._conn.execute("PRAGMA busy_timeout").fetchone()
                        if to_row is not None:
                            prev_timeout = int(to_row[0] or 3000)
                    except sqlite3.Error:
                        prev_timeout = 3000
                    try:
                        self._conn.execute("PRAGMA busy_timeout=200")
                        row = self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                        result["checkpoint_mode"] = "truncate"
                        if row is not None and len(row) >= 3:
                            result["checkpoint_busy"] = int(row[0] or 0)
                            result["checkpoint_log_frames"] = int(row[1] or 0)
                            result["checkpointed_frames"] = int(row[2] or 0)
                    finally:
                        try:
                            self._conn.execute(f"PRAGMA busy_timeout={max(0, int(prev_timeout))}")
                        except sqlite3.Error:
                            pass
            except sqlite3.Error as exc:
                result["checkpoint_error"] = clean_text(exc, 200)
        result.update({f"after_{key}": value for key, value in self._database_file_snapshot().items()})
        return result

    @contextmanager
    def _transaction_sync(self):
        """Run a write unit atomically; callers must hold ``self._lock``.

        Projection updates staged by write paths are published only after the
        outermost commit succeeds, so a rolled back unit (including a single
        failed item isolated by a SAVEPOINT) can never leak an uncommitted
        value into the in-process projections.
        """
        if self._conn.in_transaction:
            self._savepoint_counter += 1
            savepoint = f"memory_companion_{self._savepoint_counter}"
            with self._acl_projection_lock:
                staged_before = dict(self._acl_projection_pending)
            self._conn.execute(f"SAVEPOINT {savepoint}")
            try:
                yield
            except BaseException:
                self._conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                self._conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                self._restore_acl_projection_pending_sync(staged_before)
                raise
            else:
                self._conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._conn.rollback()
            self._discard_acl_projection_pending_sync()
            raise
        else:
            self._conn.commit()
            self._flush_acl_projection_pending_sync()

    def register_invalidation(self, name: str, callback: Callable[[], None]) -> None:
        """Register a cache that must be dropped whenever stored data changes.

        Caches register themselves instead of each one remembering to compare
        a revision: anything registered here is cleared by the same broadcast
        that refreshes the store-owned projections, so a new cache cannot be
        forgotten by the invalidation path.
        """
        key = clean_text(name, 80)
        if not key or not callable(callback):
            return
        with self._cache_invalidation_lock:
            self._cache_invalidation_callbacks[key] = callback

    def invalidate_registered_caches(self, *, reason: str = "") -> list[str]:
        """Broadcast an invalidation to every registered cache."""
        self._mem_rev_base += 1
        with self._cache_invalidation_lock:
            callbacks = list(self._cache_invalidation_callbacks.items())
        cleared: list[str] = []
        for name, callback in callbacks:
            try:
                callback()
            except Exception as exc:
                logger.warning(
                    "[MemoryCompanion] 缓存失效回调失败，已跳过: name=%s reason=%s error=%s",
                    name,
                    reason,
                    exc,
                    exc_info=True,
                )
                continue
            cleared.append(name)
        return cleared

    def reconcile_caches_sync(self, *, force: bool = False) -> dict[str, Any]:
        """Rebuild projections and broadcast invalidation when data changed.

        Runs in a worker thread: comparing the stored revision needs the store
        lock, which must never be taken from the event loop thread.
        """
        revision = self._memory_revision_sync()
        if not force and revision == self._acl_projection_revision:
            return {
                "revision": revision,
                "changed": False,
                "projection_entries": len(self._acl_feature_override_cache),
                "caches": [],
            }
        projection_entries = self.rebuild_acl_projection_sync()
        cleared = self.invalidate_registered_caches(reason="retrieval_revision")
        self.haystack_cache.clear()
        self._acl_projection_revision = revision
        return {
            "revision": revision,
            "changed": True,
            "projection_entries": projection_entries,
            "caches": cleared,
        }

    def shutdown_state(self) -> dict[str, Any]:
        """Return a lightweight snapshot for plugin shutdown diagnostics."""
        with self._operation_condition:
            tracked_ops = int(self._active_tracked_operations)
            owner_stack = self._operation_owner_stack
        with self._read_pool_cond:
            read_pool_open = len(self._read_pool_all)
            read_pool_checked_out = len(self._read_pool_checked_out)
        return {
            "main_conn_closed": bool(self._closed),
            "read_conn_closed": self._read_conn is None,
            "read_pool_closed": read_pool_open == 0,
            "read_pool_checked_out": read_pool_checked_out,
            "timeline_read_conn_closed": self._timeline_read_conn is None,
            "vector_read_conn_closed": self._vector_read_conn is None,
            "tracked_ops": tracked_ops,
            "operation_owner_stack": owner_stack,
        }

    def reset_connection_after_failed_initialize(self) -> None:
        # A failed initialize() must not leave a half-open handle behind, but
        # the store still has to stay retryable: the next initialize() call
        # re-runs the whole schema upgrade.  Closing and immediately reopening
        # gives both - no leaked connection and no "closed store" state.
        if self._read_only or self._closed:
            return
        self._close_all_read_connections_sync()
        with self._lock:
            try:
                self._mem_rev_base += int(self._conn.total_changes) + 1
            except sqlite3.Error:
                self._mem_rev_base += 1
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = self._open_connection()

    def _cancel_vector_warmup_tasks(self) -> list[asyncio.Task[Any]]:
        """Signal and cancel all active background vector snapshot warmup tasks."""
        with self._vector_warmup_lock:
            entries = list(self._vector_warmup_tasks.values())
            self._vector_warmup_tasks.clear()
        try:
            current_task = asyncio.current_task()
        except RuntimeError:
            current_task = None
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        cancelled_tasks: list[asyncio.Task[Any]] = []
        for task, cancel_event in entries:
            cancel_event.set()
            if task is current_task or task.done():
                continue
            cancelled_tasks.append(task)
            task_loop = task.get_loop()
            if running_loop is task_loop:
                task.cancel()
            elif task_loop.is_running():
                try:
                    task_loop.call_soon_threadsafe(task.cancel)
                except RuntimeError:
                    pass
            elif not task_loop.is_closed():
                task.cancel()
        return cancelled_tasks

    def close(self) -> None:
        with self._operation_condition:
            if self._closed:
                return
            self._closing = True
        # Step 1: Cancel warmups & fire registered consumer close callbacks first
        # (each step isolated so one failure never skips subsequent handle closes).
        try:
            self._cancel_vector_warmup_tasks()
        except Exception:
            logger.warning("[MemoryCompanion] 取消向量预热任务失败", exc_info=True)
        with self._close_callbacks_lock:
            callbacks = list(self._close_callbacks)
            self._close_callbacks.clear()
        for callback in callbacks:
            try:
                callback()
            except Exception:
                logger.warning("[MemoryCompanion] 关闭回调执行失败", exc_info=True)

        # Step 2: Drain all in-flight tracked database operations.
        with self._operation_condition:
            if self._closed:
                return
            if self._active_tracked_operations:
                self._operation_waiters += 1
                try:
                    deadline = time.monotonic() + CLOSE_DRAIN_TIMEOUT_SECONDS
                    while self._active_tracked_operations:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            logger.warning(
                                "[MemoryCompanion] close() 等待在飞操作超时（剩余 %s）",
                                self._active_tracked_operations,
                            )
                            break
                        self._operation_condition.wait(timeout=min(0.1, remaining))
                finally:
                    self._operation_waiters -= 1

        # Step 3: Close ALL read-only connections (pool + 3 dedicated RO) BEFORE
        # the sole RW connection so SQLite WAL final checkpoint removes -wal/-shm.
        self._close_all_read_connections_sync(
            drain_timeout=5.0,
            force_interrupt=True,
        )

        # Step 4: Finalize & close the sole RW main connection LAST (always in finally).
        with self._lock:
            if self._closed:
                return
            try:
                try:
                    self._conn.commit()
                except Exception:
                    try:
                        if self._conn.in_transaction:
                            self._conn.rollback()
                    except Exception:
                        pass
                if not self._read_only:
                    try:
                        _run_bounded_pragma_optimize(self._conn)
                    except Exception:
                        pass
                    try:
                        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    except Exception:
                        pass
            finally:
                try:
                    self._mem_rev_base += int(self._conn.total_changes) + 1
                except sqlite3.Error:
                    self._mem_rev_base += 1
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._closed = True

        # Step 5: Clear in-memory caches under their own locks.
        try:
            self.invalidate_vector_caches_sync()
        except Exception:
            pass
        try:
            with self._buckets_cache_lock:
                self._buckets_cache.clear()
        except Exception:
            pass
        try:
            light_lock = getattr(self, "_record_light_cache_lock", None)
            light_cache = self.__dict__.get("_record_light_cache")
            if light_lock is not None and light_cache is not None:
                with light_lock:
                    light_cache.clear()
        except Exception:
            pass

    async def aclose(self) -> None:
        """Cancel active vector warmup tasks, drain tracked operations, and close handles."""
        with self._operation_condition:
            if self._closed:
                return
            self._closing = True
        tasks = self._cancel_vector_warmup_tasks()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.to_thread(self.close)

    def _schema_meta_get_sync(self, key: str) -> str:
        row = self._conn.execute(
            "SELECT value FROM schema_metadata WHERE key=?",
            (key,),
        ).fetchone()
        return clean_text(row["value"], 160) if row is not None else ""

    def _schema_meta_set_sync(self, key: str, value: str, now_iso: str) -> None:
        self._conn.execute(
            """
            INSERT INTO schema_metadata(key, value, updated_at)
            VALUES(?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (key, value, now_iso),
        )

    async def get_schema_metadata(self, key: str) -> str:
        """Read a schema_metadata value using the read connection without writer contention."""
        return await self._run_sync(self._get_schema_metadata_ro_sync, clean_text(key, 120))

    def _get_schema_metadata_ro_sync(self, key: str) -> str:
        if not key:
            return ""
        with self._read_conn_sync() as conn:
            row = conn.execute(
                "SELECT value FROM schema_metadata WHERE key=?",
                (key,),
            ).fetchone()
        return str(row["value"] or "") if row is not None else ""

    async def set_schema_metadata(self, key: str, value: str) -> None:
        """Persist a schema_metadata key-value pair atomically."""
        clean_key = clean_text(key, 120)
        if not clean_key:
            return
        await self._run_recoverable_database_operation(
            self._set_schema_metadata_tx_sync,
            clean_key,
            str(value or ""),
        )

    def _set_schema_metadata_tx_sync(self, key: str, value: str) -> None:
        with self._lock:
            with self._transaction_sync():
                self._schema_meta_set_sync(key, value, utc_now())

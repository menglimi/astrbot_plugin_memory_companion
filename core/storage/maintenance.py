"""Managed backups, full/scoped clear, maintenance repair, retention pruning, decay compression, mutation ledger, health snapshot, and vacuum/shrink."""
from __future__ import annotations
import math
import os
import shutil
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable
from ..astrbot_compat import logger
from ..backup_manager import (
    BackupCancelledError,
    BackupManager,
    DEFAULT_BACKUP_PAGES_PER_STEP,
    DEFAULT_BACKUP_SLEEP_SECONDS,
    _cleanup_sqlite_sidecars,
    _open_readonly_backup_source,
    validate_custom_backup_dir,
)
from ..memory_tier import is_protected_from_retention
from ..models import MemoryRecord, clean_text, json_dumps, json_loads, utc_now
from .common import (
    LARGE_DB_FULL_VACUUM_THRESHOLD_BYTES,
    PRUNE_DELETE_BATCH_SIZE,
    SQLITE_IN_CHUNK_SIZE,
    _FTS_REBUILD_REGISTRY,
    _chunk_sequence,
    _memory_time_sql,
    _run_bounded_pragma_optimize,
)
from .vectors import (
    DEFAULT_VECTOR_PRECISION,
    normalize_vector_precision,
    vector_precision_element_bytes,
)


class StoreMaintenanceMixin:
    """Managed backups, full/scoped clear, maintenance repair, retention pruning, decay compression, mutation ledger, health snapshot, and vacuum/shrink."""

    def _read_db_size_bytes_sync(self) -> int:
        try:
            return int(self.db_path.stat().st_size) if self.db_path.is_file() else 0
        except OSError:
            return 0

    def backup(
        self,
        suffix: str = "",
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> Path:
        stamp = utc_now().replace(":", "").replace("-", "").replace("+", "_")
        target = self.db_path.with_name(f"{self.db_path.stem}.backup.{stamp}{suffix}.db")
        tmp_target = target.with_name(
            f"{target.name}.tmp.{os.getpid()}.{threading.get_ident()}"
        )
        effective_cancel = cancel_check if cancel_check is not None else self._is_closing

        def _progress(_status: int, _remaining: int, _total: int) -> None:
            if effective_cancel is not None and effective_cancel():
                raise BackupCancelledError("backup cancelled during shutdown")

        if effective_cancel is not None and effective_cancel():
            raise BackupCancelledError("backup cancelled during shutdown")

        try:
            if self.db_path.is_file():
                with closing(_open_readonly_backup_source(self.db_path)) as src_conn:
                    with closing(sqlite3.connect(str(tmp_target), timeout=30.0)) as target_conn:
                        try:
                            target_conn.execute("PRAGMA mmap_size=0")
                        except sqlite3.OperationalError:
                            pass
                        src_conn.backup(
                            target_conn,
                            pages=DEFAULT_BACKUP_PAGES_PER_STEP,
                            progress=_progress,
                            sleep=DEFAULT_BACKUP_SLEEP_SECONDS,
                        )
                        try:
                            target_conn.execute("PRAGMA journal_mode=DELETE").fetchall()
                            target_conn.commit()
                        except sqlite3.Error:
                            pass
            else:
                with self._lock:
                    self._conn.commit()
                    with closing(sqlite3.connect(str(tmp_target), timeout=30.0)) as target_conn:
                        try:
                            target_conn.execute("PRAGMA mmap_size=0")
                        except sqlite3.OperationalError:
                            pass
                        self._conn.backup(
                            target_conn,
                            pages=DEFAULT_BACKUP_PAGES_PER_STEP,
                            progress=_progress,
                            sleep=DEFAULT_BACKUP_SLEEP_SECONDS,
                        )
                        try:
                            target_conn.execute("PRAGMA journal_mode=DELETE").fetchall()
                            target_conn.commit()
                        except sqlite3.Error:
                            pass
            if effective_cancel is not None and effective_cancel():
                raise BackupCancelledError("backup cancelled during shutdown")
            _cleanup_sqlite_sidecars(tmp_target)
            os.replace(str(tmp_target), str(target))
            return target
        except BaseException:
            _cleanup_sqlite_sidecars(tmp_target)
            try:
                if tmp_target.exists():
                    tmp_target.unlink()
            except OSError:
                pass
            raise

    async def backup_async(self, suffix: str = "") -> Path:
        """Copy the whole database lock-free off the event loop under the close barrier."""
        return await self._run_sync(self.backup, suffix)

    def configure_backup_dir(
        self,
        raw_backup_dir: str = "",
        *,
        check_writable: bool = False,
    ) -> Path:
        """Hot-switch the active backup directory without touching previous snapshots."""
        validated = validate_custom_backup_dir(
            raw_backup_dir,
            db_path=self.db_path,
            check_writable=check_writable,
        )
        target_dir = validated if validated is not None else self._default_backups_dir
        configured = str(validated) if validated is not None else ""
        with self._lock:
            self._configured_backup_dir = configured
            if self.backup_manager.backups_dir != target_dir:
                self.backup_manager = BackupManager(
                    target_dir,
                    db_stem=self.db_path.stem,
                )
        return target_dir

    def _last_backup_plugin_version_sync(self) -> str:
        with self._lock:
            return self._read_schema_meta_value_locked("last_backup_plugin_version")

    def list_backups_sync(
        self,
        *,
        max_total_mb: int | None = None,
        retention_days: int | None = None,
        daily_enabled: bool = True,
    ) -> dict[str, Any]:
        last_ver = self._last_backup_plugin_version_sync()
        try:
            db_size = int(self.db_path.stat().st_size) if self.db_path.is_file() else 0
        except OSError:
            db_size = 0
        with self._lock:
            manager = self.backup_manager
            configured_dir = self._configured_backup_dir
        return manager.list_backups(
            max_total_mb=self._backup_max_total_mb if max_total_mb is None else max_total_mb,
            retention_days=self._backup_retention_days if retention_days is None else retention_days,
            daily_enabled=daily_enabled,
            plugin_version=self._plugin_version,
            last_backup_plugin_version=last_ver,
            last_pre_migration_backup=Path(self.last_schema_backup_path).name if self.last_schema_backup_path else "",
            db_size_bytes=db_size,
            using_custom_dir=bool(configured_dir),
            configured_backup_dir=configured_dir,
        )

    async def list_backups_async(
        self,
        *,
        max_total_mb: int | None = None,
        retention_days: int | None = None,
        daily_enabled: bool = True,
    ) -> dict[str, Any]:
        return await self._run_sync(
            self.list_backups_sync,
            max_total_mb=max_total_mb,
            retention_days=retention_days,
            daily_enabled=daily_enabled,
        )

    def create_managed_backup_sync(
        self,
        *,
        trigger: str = "manual",
        note: str = "",
        pinned: bool = False,
        auto_prune: bool = True,
        max_total_mb: int | None = None,
        retention_days: int | None = None,
        integrity_mode: str = "auto",
    ) -> dict[str, Any]:
        def _run() -> dict[str, Any]:
            with self._lock:
                manager = self.backup_manager
                plugin_version = self._plugin_version
                resolved_max_mb = self._backup_max_total_mb if max_total_mb is None else max_total_mb
                resolved_ret_days = self._backup_retention_days if retention_days is None else retention_days
            # Lock-free paginated hot backup using a dedicated short-lived mode=ro handle
            # (never holds self._lock across copy, integrity verification, SHA-256, or prune).
            return manager.create_backup(
                source_db_path=self.db_path,
                trigger=trigger,
                plugin_version=plugin_version,
                schema_version=self.SCHEMA_VERSION,
                note=note,
                pinned=pinned,
                auto_prune=auto_prune,
                max_total_mb=resolved_max_mb,
                retention_days=resolved_ret_days,
                db_size_bytes=self._read_db_size_bytes_sync(),
                pages_per_step=DEFAULT_BACKUP_PAGES_PER_STEP,
                sleep_seconds=DEFAULT_BACKUP_SLEEP_SECONDS,
                integrity_mode=integrity_mode,
                cancel_check=self._is_closing,
            )

        return self._guard_operation_sync(_run)

    async def create_managed_backup_async(
        self,
        *,
        trigger: str = "manual",
        note: str = "",
        pinned: bool = False,
        auto_prune: bool = True,
        max_total_mb: int | None = None,
        retention_days: int | None = None,
        integrity_mode: str = "auto",
    ) -> dict[str, Any]:
        return await self._run_sync(
            self.create_managed_backup_sync,
            trigger=trigger,
            note=note,
            pinned=pinned,
            auto_prune=auto_prune,
            max_total_mb=max_total_mb,
            retention_days=retention_days,
            integrity_mode=integrity_mode,
        )

    def verify_managed_backup_sync(self, backup_id: str) -> dict[str, Any]:
        with self._lock:
            manager = self.backup_manager
        return manager.verify_backup(backup_id)

    async def verify_managed_backup_async(self, backup_id: str) -> dict[str, Any]:
        return await self._run_sync(self.verify_managed_backup_sync, backup_id)

    def delete_managed_backup_sync(self, backup_id: str) -> dict[str, Any]:
        with self._lock:
            manager = self.backup_manager
        return manager.delete_backup(backup_id)

    async def delete_managed_backup_async(self, backup_id: str) -> dict[str, Any]:
        return await self._run_sync(self.delete_managed_backup_sync, backup_id)

    def maybe_run_daily_backup_sync(
        self,
        *,
        enabled: bool = True,
        max_total_mb: int | None = None,
        retention_days: int | None = None,
        integrity_mode: str = "auto",
    ) -> dict[str, Any]:
        def _run() -> dict[str, Any]:
            with self._lock:
                manager = self.backup_manager
                plugin_version = self._plugin_version
                resolved_max_mb = self._backup_max_total_mb if max_total_mb is None else max_total_mb
                resolved_ret_days = self._backup_retention_days if retention_days is None else retention_days
            return manager.maybe_create_daily_backup(
                source_db_path=self.db_path,
                enabled=enabled,
                plugin_version=plugin_version,
                schema_version=self.SCHEMA_VERSION,
                max_total_mb=resolved_max_mb,
                retention_days=resolved_ret_days,
                db_size_bytes=self._read_db_size_bytes_sync(),
                pages_per_step=DEFAULT_BACKUP_PAGES_PER_STEP,
                sleep_seconds=DEFAULT_BACKUP_SLEEP_SECONDS,
                integrity_mode=integrity_mode,
                cancel_check=self._is_closing,
            )

        return self._guard_operation_sync(_run)

    async def maybe_run_daily_backup_async(
        self,
        *,
        enabled: bool = True,
        max_total_mb: int | None = None,
        retention_days: int | None = None,
        integrity_mode: str = "auto",
    ) -> dict[str, Any]:
        return await self._run_sync(
            self.maybe_run_daily_backup_sync,
            enabled=enabled,
            max_total_mb=max_total_mb,
            retention_days=retention_days,
            integrity_mode=integrity_mode,
        )

    @staticmethod
    def _quote_sqlite_ident(name: str) -> str:
        return '"' + str(name).replace('"', '""') + '"'

    async def clear_all_memory_data(self) -> dict[str, Any]:
        return await self._run_sync(self._clear_all_memory_data_sync)

    def _check_clear_backup_disk_space_sync(self) -> None:
        """Fail fast before copying a large SQLite DB if free disk space is insufficient."""
        try:
            if not self.db_path.is_file():
                return
            db_size = int(self.db_path.stat().st_size)
            if db_size <= 0:
                return
            free_bytes = int(shutil.disk_usage(self.db_path.parent).free)
        except OSError:
            return
        required_bytes = max(int(db_size * 1.15) + 4 * 1024 * 1024, 16 * 1024 * 1024)
        if free_bytes < required_bytes:
            req_mb = max(1, (required_bytes + 1024 * 1024 - 1) // (1024 * 1024))
            free_mb = free_bytes // (1024 * 1024)
            raise ValueError(
                f"磁盘剩余空间不足，无法安全创建清空前备份（约需 {req_mb} MB，当前可用 {free_mb} MB），已中止清空以保护数据。"
            )

    def _clear_all_memory_data_sync(self) -> dict[str, Any]:
        self._check_clear_backup_disk_space_sync()
        backup = self.backup(".before_clear_all")
        deleted: dict[str, int] = {}
        with self._lock:
            with self._transaction_sync():
                # Reset shadow rebuild state FIRST so trg_shadow_dirty_mem_delete does
                # not re-populate shadow_rebuild_dirty while memories are being deleted.
                try:
                    self._conn.execute(
                        """
                        UPDATE shadow_rebuild_state
                        SET generation = generation + 1,
                            status = 'idle',
                            target_fingerprint_json = '',
                            source_fingerprint_json = '',
                            cursor_memory_id = '',
                            total_candidates = 0,
                            processed_count = 0,
                            succeeded_count = 0,
                            failed_count = 0,
                            dirty_replayed_count = 0,
                            last_error = '',
                            abort_reason = '',
                            started_at = '',
                            updated_at = '',
                            completed_at = ''
                        WHERE singleton = 1
                        """
                    )
                    self._conn.execute(
                        "DELETE FROM schema_metadata WHERE key = 'active_embedding_fingerprint'"
                    )
                except sqlite3.Error:
                    pass

                # Dynamically discover every non-internal table from sqlite_master so
                # newly added business/aux/FTS5 tables can never be silently missed.
                master_rows = self._conn.execute(
                    "SELECT name, COALESCE(sql, '') AS sql "
                    "FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                    "ORDER BY name"
                ).fetchall()
                fts_virtual_tables: dict[str, str] = {}
                fts_shadow_tables: set[str] = set()
                all_tables: set[str] = set()
                for row in master_rows:
                    name = str(row["name"] or "")
                    sql_lower = str(row["sql"] or "").lower()
                    if not name:
                        continue
                    all_tables.add(name)
                    if "using fts5" in sql_lower:
                        fts_virtual_tables[name] = sql_lower
                        for shadow_suffix in ("config", "content", "data", "docsize", "idx"):
                            fts_shadow_tables.add(f"{name}_{shadow_suffix}")

                regular_targets = {
                    name
                    for name in all_tables
                    if name not in self.CLEAR_ALL_PRESERVED_METADATA_TABLES
                    and name not in fts_virtual_tables
                    and name not in fts_shadow_tables
                }
                post_change_set = set(self._CLEAR_ALL_POST_DATA_CHANGE_TABLES)
                ordered_tables: list[str] = []
                for name in self._CLEAR_ALL_PRIORITY_CHILD_TABLES:
                    if name in regular_targets and name not in post_change_set:
                        ordered_tables.append(name)
                ordered_set = set(ordered_tables)
                for name in sorted(regular_targets - ordered_set - post_change_set):
                    ordered_tables.append(name)
                # Clear trigger-fed change/dirty tables AFTER primary data tables so
                # AFTER DELETE triggers leave zero trailing tombstones behind.
                for name in self._CLEAR_ALL_POST_DATA_CHANGE_TABLES:
                    if name in regular_targets:
                        ordered_tables.append(name)

                for table in ordered_tables:
                    cur = self._conn.execute(f"DELETE FROM {self._quote_sqlite_ident(table)}")
                    deleted[table] = int(cur.rowcount or 0)

                # Clear or rebuild every FTS5 virtual table last.
                for fts_name in sorted(fts_virtual_tables):
                    sql_lower = fts_virtual_tables[fts_name]
                    quoted = self._quote_sqlite_ident(fts_name)
                    is_external_content = (
                        "content=" in sql_lower
                        and "content=''" not in sql_lower
                        and 'content=""' not in sql_lower
                    )
                    try:
                        if is_external_content:
                            self._conn.execute(
                                f"INSERT INTO {quoted}({quoted}) VALUES('rebuild')"
                            )
                            deleted[fts_name] = 0
                        else:
                            cur = self._conn.execute(f"DELETE FROM {quoted}")
                            deleted[fts_name] = int(cur.rowcount or 0)
                    except sqlite3.Error:
                        continue

            # The policy table was just emptied; every in-memory projection/cache has to follow.
            self.clear_acl_projection_sync()
            self._context_checkpoint_sessions.clear()
        with self._buckets_cache_lock:
            self._buckets_cache.clear()
        self.invalidate_vector_caches_sync()
        light_lock = getattr(self, "_record_light_cache_lock", None)
        light_cache = self.__dict__.get("_record_light_cache")
        if light_lock is not None and light_cache is not None:
            with light_lock:
                light_cache.clear()
        self._notify_core_memory_mutation_sync(reason="clear_all_memory_data")
        return {"backup": str(backup), "deleted": deleted}

    async def preview_scoped_memory_clear(
        self,
        *,
        target_type: str,
        group_id: str = "",
        user_id: str = "",
    ) -> dict[str, Any]:
        return await self._run_sync(
            self._scoped_memory_clear_sync,
            target_type,
            group_id,
            user_id,
            False,
        )

    async def clear_scoped_memory(
        self,
        *,
        target_type: str,
        group_id: str = "",
        user_id: str = "",
    ) -> dict[str, Any]:
        return await self._run_sync(
            self._scoped_memory_clear_sync,
            target_type,
            group_id,
            user_id,
            True,
        )

    def _scoped_memory_clear_sync(
        self,
        target_type: str,
        group_id: str,
        user_id: str,
        execute: bool,
    ) -> dict[str, Any]:
        target_type = clean_text(target_type, 40).lower()
        group_id = clean_text(group_id, 120)
        user_id = clean_text(user_id, 120)
        if target_type not in {"group", "private", "group_member"}:
            raise ValueError("target_type must be group, private or group_member")
        if target_type == "group" and not group_id:
            raise ValueError("group_id is required")
        if target_type == "private" and not user_id:
            raise ValueError("user_id is required")
        if target_type == "group_member" and (not group_id or not user_id):
            raise ValueError("group_id and user_id are required")

        memory_where, memory_params = self._scoped_memory_where(target_type, group_id, user_id)
        timeline_where, timeline_params = self._scoped_timeline_where(target_type, group_id, user_id)
        relation_where, relation_params = self._scoped_relation_where(target_type, group_id, user_id)
        knowledge_node_where, knowledge_node_params = self._scoped_knowledge_node_where(target_type, group_id, user_id)
        knowledge_edge_where, knowledge_edge_params = self._scoped_knowledge_edge_where(target_type, group_id, user_id)
        injection_where, injection_params = self._scoped_session_log_where(target_type, group_id, user_id)
        session_rev_where, session_rev_params = self._scoped_session_revision_where(target_type, group_id, user_id)
        thread_where, thread_params = self._scoped_thread_where(target_type, group_id, user_id)

        with self._lock:
            memory_ids = [
                row["id"]
                for row in self._conn.execute(
                    f"SELECT id FROM memories WHERE {memory_where}",
                    memory_params,
                ).fetchall()
            ]
            timeline_rows = self._conn.execute(
                f"SELECT id, session_id FROM timeline WHERE {timeline_where}", timeline_params
            ).fetchall()
            timeline_ids = [row["id"] for row in timeline_rows]
            if target_type in {"group", "private"}:
                extra_sessions = sorted(
                    {
                        clean_text(row["session_id"], 200)
                        for row in timeline_rows
                        if clean_text(row["session_id"], 200)
                    }
                )
                if extra_sessions:
                    marks = ",".join("?" for _ in extra_sessions)
                    session_rev_where = f"({session_rev_where} OR session_id IN ({marks}))"
                    session_rev_params = [*session_rev_params, *extra_sessions]
            linked_memory_ids = [
                memory_id
                for memory_id, _metadata in self._timeline_reference_memories_sync(set(timeline_ids))
            ]
            all_memory_ids = list(dict.fromkeys([*memory_ids, *linked_memory_ids]))
            counts = {
                "memories": len(all_memory_ids),
                "timeline": len(timeline_ids),
                "relationship_edges": self._count_relationship_edges_for_scope_or_memory_ids(
                    relation_where,
                    relation_params,
                    all_memory_ids,
                ),
                "knowledge_nodes": self._count_where("knowledge_nodes", knowledge_node_where, knowledge_node_params),
                "knowledge_edges": self._count_knowledge_edges_for_scope_or_memory_ids(
                    knowledge_edge_where,
                    knowledge_edge_params,
                    all_memory_ids,
                ),
                "injection_logs": self._count_where("injection_logs", injection_where, injection_params),
                "session_revisions": self._count_where("session_revisions", session_rev_where, session_rev_params),
                "summary_failures": self._count_where("summary_failures", injection_where, injection_params),
                "summary_batches": self._count_where("summary_batches", injection_where, injection_params),
                "cross_window_threads": self._count_where("cross_window_threads", thread_where, thread_params),
            }
            if not execute:
                return {
                    "target_type": target_type,
                    "group_id": group_id,
                    "user_id": user_id,
                    "preview": True,
                    "counts": counts,
                }

            backup = self.backup(f".before_clear_{target_type}")
            deleted: dict[str, int] = {}
            with self._transaction_sync():
                if all_memory_ids:
                    self._delete_many_by_ids("review_queue", "memory_id", all_memory_ids, deleted)
                    self._delete_many_by_ids("memory_embeddings", "memory_id", all_memory_ids, deleted)
                    self._delete_many_by_ids("knowledge_edges", "source_memory_id", all_memory_ids, deleted)
                    self._delete_many_by_ids("relationship_edges", "source_memory_id", all_memory_ids, deleted)
                    for memory_id in all_memory_ids:
                        self._delete_memory_fts_row(memory_id)
                deleted["memories"] = self._delete_where("memories", memory_where, memory_params)
                deleted["memories"] += self._delete_memories_referencing_timeline_ids_sync(timeline_ids)
                deleted["timeline"] = self._delete_where("timeline", timeline_where, timeline_params)
                deleted["relationship_edges"] = deleted.get("relationship_edges", 0) + self._delete_where(
                    "relationship_edges", relation_where, relation_params
                )
                deleted["knowledge_edges"] = deleted.get("knowledge_edges", 0) + self._delete_where(
                    "knowledge_edges",
                    knowledge_edge_where,
                    knowledge_edge_params,
                )
                deleted["knowledge_nodes"] = self._delete_where("knowledge_nodes", knowledge_node_where, knowledge_node_params)
                deleted["injection_logs"] = self._delete_where("injection_logs", injection_where, injection_params)
                deleted["session_revisions"] = self._delete_where("session_revisions", session_rev_where, session_rev_params)
                self._reload_context_checkpoint_sessions_locked()
                deleted["summary_failures"] = self._delete_where("summary_failures", injection_where, injection_params)
                deleted["summary_batches"] = self._delete_where("summary_batches", injection_where, injection_params)
                deleted["cross_window_threads"] = self._delete_where("cross_window_threads", thread_where, thread_params)
        self._notify_core_memory_mutation_sync(reason=f"clear_scoped_memory:{target_type}")
        return {
            "target_type": target_type,
            "group_id": group_id,
            "user_id": user_id,
            "preview": False,
            "backup": str(backup),
            "counts": counts,
            "deleted": deleted,
        }

    def _count_where(self, table: str, where: str, params: list[Any]) -> int:
        row = self._conn.execute(f"SELECT COUNT(*) AS c FROM {table} WHERE {where}", params).fetchone()
        return int(row["c"] if row else 0)

    def _delete_where(self, table: str, where: str, params: list[Any]) -> int:
        cur = self._conn.execute(f"DELETE FROM {table} WHERE {where}", params)
        return int(cur.rowcount or 0)

    def _delete_many_by_ids(self, table: str, column: str, ids: list[str], deleted: dict[str, int]) -> None:
        total = 0
        for index in range(0, len(ids), 500):
            chunk = ids[index:index + 500]
            placeholders = ",".join("?" for _ in chunk)
            cur = self._conn.execute(f"DELETE FROM {table} WHERE {column} IN ({placeholders})", chunk)
            total += int(cur.rowcount or 0)
        deleted[table] = deleted.get(table, 0) + total

    @staticmethod
    def _like_id(value: str) -> str:
        escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}"

    def _session_target_where(self, column: str, scope: str, target_id: str) -> tuple[str, list[Any]]:
        target_id = clean_text(target_id, 120)
        lowered = target_id.lower()
        if scope == "group":
            tokens = (":groupmessage:", ":group:")
        else:
            tokens = (":friendmessage:", ":privatemessage:", ":friend:", ":private:")
        clauses = [f"{column}=?"]
        params: list[Any] = [target_id]
        for token in tokens:
            clauses.append(f"LOWER({column}) LIKE ? ESCAPE '\\'")
            params.append(self._like_id(f"{token}{lowered}"))
        return f"({' OR '.join(clauses)})", params

    def _count_knowledge_edges_for_scope_or_memory_ids(
        self,
        where: str,
        params: list[Any],
        memory_ids: list[str],
    ) -> int:
        edge_ids = {
            row["id"]
            for row in self._conn.execute(f"SELECT id FROM knowledge_edges WHERE {where}", params).fetchall()
        }
        for index in range(0, len(memory_ids), 500):
            chunk = memory_ids[index:index + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT id FROM knowledge_edges WHERE source_memory_id IN ({placeholders})",
                chunk,
            ).fetchall()
            edge_ids.update(row["id"] for row in rows)
        return len(edge_ids)

    def _count_relationship_edges_for_scope_or_memory_ids(
        self,
        where: str,
        params: list[Any],
        memory_ids: list[str],
    ) -> int:
        edge_ids = {
            row["id"]
            for row in self._conn.execute(
                f"SELECT id FROM relationship_edges WHERE {where}", params
            ).fetchall()
        }
        for index in range(0, len(memory_ids), 500):
            chunk = memory_ids[index:index + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT id FROM relationship_edges WHERE source_memory_id IN ({placeholders})",
                chunk,
            ).fetchall()
            edge_ids.update(row["id"] for row in rows)
        return len(edge_ids)

    def _scoped_memory_where(self, target_type: str, group_id: str, user_id: str) -> tuple[str, list[Any]]:
        if target_type == "group":
            session_where, session_params = self._session_target_where("session_id", "group", group_id)
            return (
                f"scope='group' AND (group_id=? OR object_id=? OR {session_where})",
                [group_id, group_id, *session_params],
            )
        if target_type == "private":
            session_where, session_params = self._session_target_where("session_id", "private", user_id)
            return (
                f"scope='private' AND (subject_id=? OR object_id=? OR {session_where})",
                [user_id, user_id, *session_params],
            )
        session_where, session_params = self._session_target_where("session_id", "group", group_id)
        return (
            f"scope='group' AND (group_id=? OR {session_where}) AND (subject_id=? OR object_id=?)",
            [group_id, *session_params, user_id, user_id],
        )

    def _scoped_timeline_where(self, target_type: str, group_id: str, user_id: str) -> tuple[str, list[Any]]:
        if target_type == "group":
            session_where, session_params = self._session_target_where("session_id", "group", group_id)
            return (f"scope='group' AND ({session_where} OR object_id=?)", [*session_params, group_id])
        if target_type == "private":
            session_where, session_params = self._session_target_where("session_id", "private", user_id)
            return (
                f"scope='private' AND (subject_id=? OR object_id=? OR {session_where})",
                [user_id, user_id, *session_params],
            )
        session_where, session_params = self._session_target_where("session_id", "group", group_id)
        return (
            f"scope='group' AND {session_where} AND (subject_id=? OR object_id=?)",
            [*session_params, user_id, user_id],
        )

    def _scoped_relation_where(self, target_type: str, group_id: str, user_id: str) -> tuple[str, list[Any]]:
        if target_type == "group":
            session_where, session_params = self._session_target_where("session_id", "group", group_id)
            return (f"scope='group' AND (group_id=? OR {session_where})", [group_id, *session_params])
        if target_type == "private":
            session_where, session_params = self._session_target_where("session_id", "private", user_id)
            return (
                f"scope='private' AND (subject_id=? OR object_id=? OR {session_where})",
                [user_id, user_id, *session_params],
            )
        session_where, session_params = self._session_target_where("session_id", "group", group_id)
        return (
            f"scope='group' AND (group_id=? OR {session_where}) AND (subject_id=? OR object_id=?)",
            [group_id, *session_params, user_id, user_id],
        )

    def _scoped_knowledge_node_where(self, target_type: str, group_id: str, user_id: str) -> tuple[str, list[Any]]:
        if target_type == "group":
            session_where, session_params = self._session_target_where("session_id", "group", group_id)
            return (f"scope='group' AND (group_id=? OR {session_where})", [group_id, *session_params])
        if target_type == "private":
            session_where, session_params = self._session_target_where("session_id", "private", user_id)
            return (f"scope='private' AND {session_where}", session_params)
        session_where, session_params = self._session_target_where("session_id", "group", group_id)
        return (
            f"scope='group' AND (group_id=? OR {session_where}) AND node_type='user' AND node_key=?",
            [group_id, *session_params, user_id.lower()],
        )

    def _scoped_knowledge_edge_where(self, target_type: str, group_id: str, user_id: str) -> tuple[str, list[Any]]:
        if target_type == "group":
            session_where, session_params = self._session_target_where("session_id", "group", group_id)
            return (f"scope='group' AND (group_id=? OR {session_where})", [group_id, *session_params])
        if target_type == "private":
            session_where, session_params = self._session_target_where("session_id", "private", user_id)
            return (f"scope='private' AND {session_where}", session_params)
        session_where, session_params = self._session_target_where("session_id", "group", group_id)
        return (
            f"""scope='group' AND (group_id=? OR {session_where}) AND (
                source_node_id IN (SELECT id FROM knowledge_nodes WHERE node_type='user' AND node_key=?)
                OR target_node_id IN (SELECT id FROM knowledge_nodes WHERE node_type='user' AND node_key=?)
            )""",
            [group_id, *session_params, user_id.lower(), user_id.lower()],
        )

    def _scoped_session_log_where(self, target_type: str, group_id: str, user_id: str) -> tuple[str, list[Any]]:
        if target_type == "group":
            session_where, session_params = self._session_target_where("session_id", "group", group_id)
            return (f"scope='group' AND {session_where}", session_params)
        if target_type == "private":
            session_where, session_params = self._session_target_where("session_id", "private", user_id)
            return (f"scope='private' AND {session_where}", session_params)
        return ("1=0", [])

    def _scoped_session_revision_where(self, target_type: str, group_id: str, user_id: str) -> tuple[str, list[Any]]:
        if target_type == "group":
            return self._session_target_where("session_id", "group", group_id)
        if target_type == "private":
            return self._session_target_where("session_id", "private", user_id)
        return ("1=0", [])

    def _scoped_thread_where(self, target_type: str, group_id: str, user_id: str) -> tuple[str, list[Any]]:
        if target_type == "group_member":
            return ("1=0", [])
        value = group_id if target_type in {"group", "group_member"} else user_id
        scope = "group" if target_type == "group" else "private"
        from_where, from_params = self._session_target_where("from_session", scope, value)
        to_where, to_params = self._session_target_where("to_session", scope, value)
        return (f"{from_where} OR {to_where}", [*from_params, *to_params])

    async def maintenance_repair(self) -> dict[str, Any]:
        return await self._run_sync(self._maintenance_repair_sync)

    def _maintenance_repair_sync(self) -> dict[str, Any]:
        with self._lock, self._transaction_sync():
            manual_fixed = self._normalize_legacy_manual_visibility_sync()
            internal_bot_self_fixed = self._normalize_internal_bot_self_scopes_sync()
            utterance_fixed_cur = self._conn.execute(
                """
                UPDATE memories
                SET reality_level='observed_utterance', updated_at=?
                WHERE memory_type='conversation_event' AND reality_level='real_user_fact'
                """,
                (utc_now(),),
            )
            utterance_fixed = int(utterance_fixed_cur.rowcount or 0)

        fingerprint_fixed = 0
        batch_size = max(1, int(self.MAINTENANCE_REPAIR_BATCH_SIZE))
        with self._lock:
            marker = self._conn.execute(
                "SELECT value FROM schema_metadata WHERE key='maintenance_fingerprint_repair_version'"
            ).fetchone()
        full_fingerprint_audit = (
            marker is None
            or clean_text(marker["value"], 40) != self.MAINTENANCE_FINGERPRINT_REPAIR_VERSION
        )
        last_rowid = 0
        while True:
            with self._lock, self._transaction_sync():
                fingerprint_filter = "" if full_fingerprint_audit else (
                    " AND (content_fingerprint='' OR COALESCE(merged_count, 0)<1)"
                )
                rows = self._conn.execute(
                    "SELECT rowid AS _repair_rowid, * FROM memories "
                    f"WHERE rowid>?{fingerprint_filter} ORDER BY rowid LIMIT ?",
                    (last_rowid, batch_size),
                ).fetchall()
                for row in rows:
                    record = MemoryRecord.from_row(row)
                    old_fingerprint = record.content_fingerprint
                    record.content_fingerprint = ""
                    record.ensure_defaults()
                    if record.content_fingerprint != old_fingerprint or int(row["merged_count"] or 0) < 1:
                        self._conn.execute(
                            "UPDATE memories SET content_fingerprint=?, merged_count=max(merged_count, 1), updated_at=? WHERE id=?",
                            (record.content_fingerprint, utc_now(), record.id),
                        )
                        fingerprint_fixed += 1
                if rows:
                    last_rowid = int(rows[-1]["_repair_rowid"])
            if len(rows) < batch_size:
                break
            time.sleep(0)

        with self._lock, self._transaction_sync():
            duplicates = self._conn.execute(
                """
                SELECT content_fingerprint, COUNT(*) AS count
                FROM memories
                WHERE content_fingerprint!='' AND lifecycle!='archived'
                GROUP BY content_fingerprint
                HAVING count > 1
                """
            ).fetchall()
            merged = 0
            dedup_before_ids: list[str] = []
            dedup_kept_ids: list[str] = []
            dedup_groups: list[tuple[sqlite3.Row, list[sqlite3.Row]]] = []
            for dup in duplicates:
                rows = self._conn.execute(
                    """
                    SELECT rowid AS _dup_rowid, id, importance, confidence, merged_count, created_at
                    FROM memories
                    WHERE content_fingerprint=? AND lifecycle!='archived'
                    ORDER BY merged_count DESC, importance DESC, created_at ASC
                    """,
                    (dup["content_fingerprint"],),
                ).fetchall()
                if len(rows) < 2:
                    continue
                keep = rows[0]
                dedup_groups.append((keep, list(rows[1:])))
                dedup_kept_ids.append(str(keep["id"]))
                dedup_before_ids.append(str(keep["id"]))
                dedup_before_ids.extend(str(r["id"]) for r in rows[1:])

            dedup_before_rows: list[dict[str, Any]] = []
            if dedup_before_ids:
                from ..mutation_ledger import snapshot_memory_rows_sync

                dedup_before_rows = snapshot_memory_rows_sync(self._conn, dedup_before_ids)

            for keep, dup_rows in dedup_groups:
                for row in dup_rows:
                    self._conn.execute(
                        """
                        UPDATE memories
                        SET lifecycle='archived', validity_status='archived', supersedes_id=?, updated_at=?
                        WHERE id=?
                        """,
                        (keep["id"], utc_now(), row["id"]),
                    )
                    self._conn.execute(
                        """
                        UPDATE memories
                        SET importance=max(importance, ?),
                            confidence=max(confidence, ?),
                            merged_count=COALESCE(merged_count, 1) + COALESCE(?, 1),
                            updated_at=?
                        WHERE id=?
                        """,
                        (
                            row["importance"],
                            row["confidence"],
                            row["merged_count"],
                            utc_now(),
                            keep["id"],
                        ),
                    )
                    if self._fts_enabled:
                        self._delete_memory_fts_row(row["id"], rowid=int(row["_dup_rowid"]))
                    merged += 1

            dedup_ledger_batch_id = ""
            if merged > 0 and dedup_before_rows:
                try:
                    from ..mutation_ledger import OP_KIND_DEDUP_MERGE, record_mutation_batch_sync

                    with self._transaction_sync():
                        ledger_entry = record_mutation_batch_sync(
                            self,
                            op_kind=OP_KIND_DEDUP_MERGE,
                            actor="maintenance_dedup",
                            before_rows=dedup_before_rows,
                            after_ids=dedup_kept_ids,
                            affected_count=merged,
                            metadata={
                                "duplicates_archived": merged,
                                "kept_count": len(dedup_kept_ids),
                            },
                            _conn=self._conn,
                        )
                        dedup_ledger_batch_id = str(ledger_entry.get("batch_id") or "")
                except Exception as exc:
                    logger.warning(
                        "[MemoryCompanion] 记录维护去重时光机账本失败，不影响主维护: %s",
                        exc,
                    )
            if full_fingerprint_audit:
                self._conn.execute(
                    """
                    INSERT INTO schema_metadata(key,value,updated_at)
                    VALUES('maintenance_fingerprint_repair_version',?,?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                    """,
                    (self.MAINTENANCE_FINGERPRINT_REPAIR_VERSION, utc_now()),
                )
            # Fingerprint fixes do not affect FTS text, and archived duplicates
            # are removed from the index above. Rebuild only if the searchable
            # row count still differs from the index.
            fts_rebuild_needed = False
            if self._fts_enabled:
                recallable_count = int(
                    self._conn.execute(
                        f"SELECT COUNT(*) FROM memories WHERE {self._fts_indexable_memory_sql()}"
                    ).fetchone()[0]
                    or 0
                )
                fts_count = int(self._conn.execute("SELECT COUNT(*) FROM memory_fts").fetchone()[0] or 0)
                fts_rebuild_needed = recallable_count != fts_count
            fts_rebuilt = self._rebuild_memory_fts_sync() if self._fts_enabled and fts_rebuild_needed else 0
        return {
            "manual_visibility_fixed": manual_fixed,
            "internal_bot_self_scope_fixed": internal_bot_self_fixed,
            "utterance_reality_fixed": utterance_fixed,
            "fingerprint_fixed": fingerprint_fixed,
            "duplicates_archived": merged,
            "fts_rebuilt": fts_rebuilt,
            "dedup_ledger_batch_id": dedup_ledger_batch_id,
        }

    async def list_decay_candidate_pool(
        self,
        limit: int = 2000,
        *,
        exclude_faded_since: str = "",
        fade_floor: float = 0.25,
    ) -> list[MemoryRecord]:
        return await self._run_sync(
            self._list_decay_candidate_pool_sync,
            limit,
            exclude_faded_since,
            fade_floor,
        )

    def _list_decay_candidate_pool_sync(
        self,
        limit: int,
        exclude_faded_since: str = "",
        fade_floor: float = 0.25,
    ) -> list[MemoryRecord]:
        exclude_since = clean_text(exclude_faded_since, 80)
        floor_val = max(0.0, min(1.0, float(fade_floor)))
        where_parts = [
            "((lifecycle='stable_memory' AND review_status!='pending') OR (lifecycle='short_term_candidate' AND review_status='pending'))"
        ]
        params: list[Any] = []
        if exclude_since:
            valid_metadata = "(CASE WHEN json_valid(metadata) THEN metadata ELSE '{}' END)"
            fade_level_expr = (
                "COALESCE("
                f"CAST(json_extract({valid_metadata}, '$.fade_level') AS INTEGER), "
                f"CAST(json_extract({valid_metadata}, '$.decay_fade.fade_level') AS INTEGER), "
                "0)"
            )
            faded_at_expr = (
                "COALESCE("
                f"NULLIF(json_extract({valid_metadata}, '$.faded_at'), ''), "
                f"NULLIF(json_extract({valid_metadata}, '$.decay_fade.faded_at'), ''), "
                "'')"
            )
            where_parts.append(
                "NOT ("
                f"{fade_level_expr} > 0 "
                "AND COALESCE(salience, importance, 0) > (? + 1e-6) "
                f"AND {faded_at_expr} != '' "
                f"AND julianday({faded_at_expr}) IS NOT NULL "
                f"AND julianday({faded_at_expr}) > julianday(?)"
                ")"
            )
            params.extend([floor_val, exclude_since])
        params.append(max(1, int(limit or 1)))
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT *
                FROM memories
                WHERE {' AND '.join(where_parts)}
                ORDER BY
                    {_memory_time_sql()} ASC,
                    created_at ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [MemoryRecord.from_row(row) for row in rows]

    async def archive_raw_events_older_than(
        self, cutoff_at: str, limit: int = 1000, *, protect_imprint: bool = True
    ) -> int:
        return await self._run_sync(
            self._archive_raw_events_older_than_sync, cutoff_at, limit, protect_imprint
        )

    def _archive_raw_events_older_than_sync(
        self, cutoff_at: str, limit: int, protect_imprint: bool = True
    ) -> int:
        cutoff_at = clean_text(cutoff_at, 80)
        if not cutoff_at:
            return 0
        now = utc_now()
        with self._lock:
            with self._transaction_sync():
                rows = self._conn.execute(
                    """
                    SELECT id, metadata, tags, durability
                    FROM memories
                    WHERE lifecycle='raw_event'
                      AND COALESCE(durability, 'normal') NOT IN ('pinned', 'durable')
                      AND COALESCE(julianday(NULLIF(occurred_at, '')), julianday(NULLIF(created_at, '')), 0) < julianday(?)
                    ORDER BY COALESCE(julianday(NULLIF(occurred_at, '')), julianday(NULLIF(created_at, '')), 0) ASC
                    LIMIT ?
                    """,
                    (cutoff_at, max(1, int(limit or 1))),
                ).fetchall()
                archived = 0
                for row in rows:
                    metadata = json_loads(row["metadata"], {})
                    if not isinstance(metadata, dict):
                        metadata = {}
                    tags = json_loads(row["tags"], [])
                    if protect_imprint and is_protected_from_retention(
                        durability=row["durability"],
                        tags=tags if isinstance(tags, list) else [],
                        metadata=metadata,
                    ):
                        # 刻骨的、要紧的、她指定要留的，到这里就绕开。
                        continue
                    metadata["retention_archived"] = {
                        "reason": "raw_event_retention",
                        "cutoff_at": cutoff_at,
                        "archived_at": now,
                    }
                    cur = self._conn.execute(
                        """
                        UPDATE memories
                        SET lifecycle='archived',
                            validity_status='archived',
                            metadata=?,
                            updated_at=?
                        WHERE id=? AND lifecycle='raw_event'
                        """,
                        (json_dumps(metadata), now, row["id"]),
                    )
                    if cur.rowcount:
                        self._delete_memory_fts_row(row["id"])
                        archived += int(cur.rowcount or 0)
        return archived

    async def archive_expired_pending_candidates(self, cutoff_at: str, limit: int = 1000) -> int:
        return await self._run_sync(self._archive_expired_pending_candidates_sync, cutoff_at, limit)

    def _archive_expired_pending_candidates_sync(self, cutoff_at: str, limit: int) -> int:
        cutoff_at = clean_text(cutoff_at, 80)
        if not cutoff_at:
            return 0
        now = utc_now()
        with self._lock, self._transaction_sync():
            rows = self._conn.execute(
                """
                SELECT id, metadata, tags, durability
                FROM memories
                WHERE lifecycle='short_term_candidate'
                  AND review_status='pending'
                  AND COALESCE(julianday(NULLIF(valid_to, '')), julianday(NULLIF(created_at, '')), 0) < julianday(?)
                ORDER BY COALESCE(julianday(NULLIF(valid_to, '')), julianday(NULLIF(created_at, '')), 0) ASC
                LIMIT ?
                """,
                (cutoff_at, max(1, int(limit or 1))),
            ).fetchall()
            archived = 0
            for row in rows:
                tags = json_loads(row["tags"], [])
                tags = {clean_text(tag, 80).casefold() for tag in tags} if isinstance(tags, list) else set()
                if row["durability"] == "pinned" or tags & {"manual", "protected", "keep", "no_decay"}:
                    continue
                metadata = json_loads(row["metadata"], {})
                if not isinstance(metadata, dict):
                    metadata = {}
                metadata["pending_review_archived"] = {
                    "reason": "review_retention_expired",
                    "cutoff_at": cutoff_at,
                    "archived_at": now,
                }
                cur = self._conn.execute(
                    """
                    UPDATE memories
                    SET lifecycle='archived', validity_status='archived', review_status='expired',
                        metadata=?, updated_at=?
                    WHERE id=? AND lifecycle='short_term_candidate' AND review_status='pending'
                    """,
                    (json_dumps(metadata), now, row["id"]),
                )
                if cur.rowcount:
                    self._delete_memory_fts_row(row["id"])
                    self._conn.execute(
                        "UPDATE review_queue SET status='expired', updated_at=? WHERE memory_id=? AND status='pending'",
                        (now, row["id"]),
                    )
                    archived += 1
        return archived

    async def prune_retained_rows(
        self,
        *,
        summarized_timeline_cutoff: str = "",
        unsummarized_timeline_cutoff: str = "",
        injection_log_cutoff: str = "",
        limit: int = 2000,
        summary_batch_cutoff: str = "",
        tombstone_cutoff: str = "",
    ) -> dict[str, int]:
        return await self._run_sync(
            self._prune_retained_rows_sync,
            summarized_timeline_cutoff,
            unsummarized_timeline_cutoff,
            injection_log_cutoff,
            limit,
            summary_batch_cutoff,
            tombstone_cutoff,
        )

    async def unsummarized_timeline_backlog(self) -> dict[str, Any]:
        """Report how much raw history never became a memory, and how old it is."""
        def read():
            with self._lock:
                row = self._conn.execute(
                    """
                    SELECT COUNT(*) AS total,
                           MIN(COALESCE(NULLIF(occurred_at, ''), created_at)) AS oldest
                    FROM timeline
                    WHERE summarized_at='' AND COALESCE(checkpoint_discarded_at,'')=''
                    """
                ).fetchone()
                frozen = self._conn.execute(
                    """
                    SELECT COUNT(*) FROM timeline t
                    JOIN summary_batch_events e ON e.event_id=t.id
                    JOIN summary_batches b ON b.id=e.batch_id
                    WHERE t.summarized_at='' AND COALESCE(t.checkpoint_discarded_at,'')='' AND b.state='quarantined'
                    """
                ).fetchone()
            return {
                "unsummarized_events": int((row["total"] if row else 0) or 0),
                "oldest_unsummarized_at": clean_text(row["oldest"] if row else "", 80),
                "quarantined_frozen_events": int((frozen[0] if frozen else 0) or 0),
            }

        return await self._run_sync(read)

    async def list_summary_backlog_sessions(self, *, limit: int = 5) -> list[dict[str, Any]]:
        """Sessions whose raw timeline never became memory, oldest backlog first.

        Synthetic companion push/journal channels and non-conversational mirror
        event types are excluded so the background backlog drain never attempts
        to summarize standalone proactive/journal artifacts as chat sessions.
        """

        def read():
            with self._read_conn_sync() as conn:
                rows = conn.execute(
                    """
                    SELECT session_id,
                           COALESCE(MAX(scope), '') AS scope,
                           COALESCE(MAX(bot_id), '') AS bot_id,
                           COUNT(*) AS pending_events,
                           MIN(COALESCE(NULLIF(occurred_at, ''), created_at)) AS oldest
                    FROM timeline
                    WHERE summarized_at=''
                      AND scope IN ('private', 'group')
                      AND lower(session_id) NOT LIKE 'private_companion:%'
                      AND lower(session_id) NOT LIKE 'private_companion_v2:%'
                      AND lower(session_id) NOT LIKE 'together_companion:%'
                      AND lower(COALESCE(event_type, '')) NOT IN (
                          'proactive_message',
                          'persona_life',
                          'qzone_action',
                          'schedule_fragment'
                      )
                      AND COALESCE(checkpoint_discarded_at,'')=''
                      AND NOT EXISTS(SELECT 1 FROM summary_batch_events e WHERE e.event_id=timeline.id)
                    GROUP BY session_id
                    ORDER BY oldest
                    LIMIT ?
                    """,
                    (max(1, int(limit or 1)),),
                ).fetchall()
                return [dict(row) for row in rows]

        return await self._run_sync(read)

    def _prune_retained_rows_sync(
        self,
        summarized_timeline_cutoff: str,
        unsummarized_timeline_cutoff: str,
        injection_log_cutoff: str,
        limit: int,
        summary_batch_cutoff: str = "",
        tombstone_cutoff: str = "",
    ) -> dict[str, int]:
        summarized_timeline_cutoff = clean_text(summarized_timeline_cutoff, 80)
        unsummarized_timeline_cutoff = clean_text(unsummarized_timeline_cutoff, 80)
        injection_log_cutoff = clean_text(injection_log_cutoff, 80)
        summary_batch_cutoff = clean_text(summary_batch_cutoff, 80)
        tombstone_cutoff = clean_text(tombstone_cutoff, 80)
        safe_limit = max(1, int(limit or 1))
        batch_cap = PRUNE_DELETE_BATCH_SIZE
        deleted: dict[str, int] = {
            "timeline": 0,
            "injection_logs": 0,
        }
        if summary_batch_cutoff:
            deleted["summary_batches"] = 0
            deleted["summary_batch_events"] = 0
        if tombstone_cutoff:
            deleted["tombstones"] = 0

        def _record_retention_tombstones(expired_ids: list[str]) -> None:
            for chunk in _chunk_sequence(expired_ids, SQLITE_IN_CHUNK_SIZE):
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    "INSERT OR IGNORE INTO message_retention_tombstones(source_id) "
                    f"SELECT source_id FROM message_source_tombstones WHERE source_id IN ({placeholders})",
                    chunk,
                )

        # 1. Summarized timeline rows: read-pick <= 500 IDs via RO handle, then short write-lock PK delete.
        if summarized_timeline_cutoff:
            remaining = safe_limit
            while remaining > 0 and not self._is_closing():
                take = min(batch_cap, remaining)
                with self._read_conn_sync() as rconn:
                    rows = rconn.execute(
                        """
                        SELECT id
                        FROM timeline
                        WHERE summarized_at!=''
                          AND retention_class!='historical_archive'
                          AND COALESCE(julianday(NULLIF(occurred_at, '')),julianday(NULLIF(created_at, '')),0) < julianday(?)
                        ORDER BY COALESCE(julianday(NULLIF(occurred_at, '')),julianday(NULLIF(created_at, '')),0) ASC
                        LIMIT ?
                        """,
                        (summarized_timeline_cutoff, take),
                    ).fetchall()
                ids = [row["id"] for row in rows]
                if not ids:
                    break
                batch_deleted = 0
                with self._lock:
                    with self._transaction_sync():
                        self._mark_timeline_sources_expired_sync(ids)
                        for chunk in _chunk_sequence(ids, SQLITE_IN_CHUNK_SIZE):
                            placeholders = ",".join("?" for _ in chunk)
                            cur = self._conn.execute(
                                f"DELETE FROM timeline WHERE id IN ({placeholders}) "
                                "AND summarized_at!='' AND retention_class!='historical_archive'",
                                chunk,
                            )
                            batch_deleted += int(cur.rowcount or 0)
                        _record_retention_tombstones(ids)
                deleted["timeline"] += batch_deleted
                remaining -= len(ids)
                if len(ids) < take or batch_deleted <= 0:
                    break

        # 2. Unsummarized timeline rows: read-pick <= 500 IDs via RO handle, then short write-lock PK delete.
        if unsummarized_timeline_cutoff:
            remaining = safe_limit
            while remaining > 0 and not self._is_closing():
                take = min(batch_cap, remaining)
                with self._read_conn_sync() as rconn:
                    rows = rconn.execute(
                        """
                        SELECT id
                        FROM timeline
                        WHERE summarized_at=''
                          AND retention_class!='historical_archive'
                          AND COALESCE(NULLIF(occurred_at, ''), created_at) < ?
                          AND NOT EXISTS(SELECT 1 FROM summary_batch_events e WHERE e.event_id=timeline.id)
                        ORDER BY COALESCE(NULLIF(occurred_at, ''), created_at) ASC
                        LIMIT ?
                        """,
                        (unsummarized_timeline_cutoff, take),
                    ).fetchall()
                ids = [row["id"] for row in rows]
                if not ids:
                    break
                batch_deleted = 0
                with self._lock:
                    with self._transaction_sync():
                        for chunk in _chunk_sequence(ids, SQLITE_IN_CHUNK_SIZE):
                            placeholders = ",".join("?" for _ in chunk)
                            cur = self._conn.execute(
                                f"DELETE FROM timeline WHERE id IN ({placeholders}) "
                                "AND summarized_at='' AND retention_class!='historical_archive' "
                                "AND NOT EXISTS(SELECT 1 FROM summary_batch_events e WHERE e.event_id=timeline.id)",
                                chunk,
                            )
                            batch_deleted += int(cur.rowcount or 0)
                        _record_retention_tombstones(ids)
                deleted["timeline"] += batch_deleted
                remaining -= len(ids)
                if len(ids) < take or batch_deleted <= 0:
                    break

        # 3. Injection logs: read-pick <= 500 IDs via RO handle, then short write-lock PK delete.
        if injection_log_cutoff:
            remaining = safe_limit
            while remaining > 0 and not self._is_closing():
                take = min(batch_cap, remaining)
                with self._read_conn_sync() as rconn:
                    rows = rconn.execute(
                        """
                        SELECT id
                        FROM injection_logs
                        WHERE created_at < ?
                        ORDER BY created_at ASC
                        LIMIT ?
                        """,
                        (injection_log_cutoff, take),
                    ).fetchall()
                ids = [row["id"] for row in rows]
                if not ids:
                    break
                result: dict[str, int] = {}
                with self._lock:
                    with self._transaction_sync():
                        self._delete_many_by_ids("injection_logs", "id", ids, result)
                batch_deleted = int(result.get("injection_logs", 0) or 0)
                deleted["injection_logs"] += batch_deleted
                remaining -= len(ids)
                if len(ids) < take or batch_deleted <= 0:
                    break

        # 4. Summary batches: read-pick <= 500 IDs via RO handle, then short write-lock PK delete.
        if summary_batch_cutoff:
            has_batches = False
            with self._read_conn_sync() as rconn:
                has_batches = (
                    rconn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='summary_batches'"
                    ).fetchone()
                    is not None
                )
            if has_batches:
                remaining = safe_limit
                while remaining > 0 and not self._is_closing():
                    take = min(batch_cap, remaining)
                    with self._read_conn_sync() as rconn:
                        batch_rows = rconn.execute(
                            """
                            SELECT b.id
                            FROM summary_batches b
                            WHERE b.state IN ('completed', 'no_memory')
                              AND COALESCE(NULLIF(b.updated_at, ''), b.created_at) < ?
                              AND NOT EXISTS (
                                  SELECT 1 FROM summary_batch_events e
                                  JOIN timeline t ON t.id = e.event_id
                                  WHERE e.batch_id = b.id AND t.summarized_at = ''
                              )
                            ORDER BY COALESCE(NULLIF(b.updated_at, ''), b.created_at) ASC
                            LIMIT ?
                            """,
                            (summary_batch_cutoff, take),
                        ).fetchall()
                    batch_ids = [
                        clean_text(row["id"], 160)
                        for row in batch_rows
                        if clean_text(row["id"], 160)
                    ]
                    if not batch_ids:
                        break
                    batch_removed = 0
                    with self._lock:
                        with self._transaction_sync():
                            for chunk in _chunk_sequence(batch_ids, SQLITE_IN_CHUNK_SIZE):
                                placeholders = ",".join("?" for _ in chunk)
                                deleted["summary_batch_events"] += int(
                                    self._conn.execute(
                                        f"DELETE FROM summary_batch_events WHERE batch_id IN ({placeholders})",
                                        chunk,
                                    ).rowcount
                                    or 0
                                )
                                self._conn.execute(
                                    f"DELETE FROM summary_batch_calls WHERE batch_id IN ({placeholders})",
                                    chunk,
                                )
                                removed_now = int(
                                    self._conn.execute(
                                        f"DELETE FROM summary_batches WHERE id IN ({placeholders})",
                                        chunk,
                                    ).rowcount
                                    or 0
                                )
                                batch_removed += removed_now
                                deleted["summary_batches"] += removed_now
                    remaining -= len(batch_ids)
                    if len(batch_ids) < take or batch_removed <= 0:
                        break

        # 5. Tombstones: read-pick <= 500 IDs via RO handle, then short write-lock PK delete.
        if tombstone_cutoff:
            remaining = safe_limit
            while remaining > 0 and not self._is_closing():
                take = min(batch_cap, remaining)
                with self._read_conn_sync() as rconn:
                    tomb_rows = rconn.execute(
                        """
                        SELECT t.source_id
                        FROM message_source_tombstones t
                        JOIN message_retention_tombstones r ON r.source_id = t.source_id
                        WHERE t.deleted_at < ?
                          AND NOT EXISTS (SELECT 1 FROM life_message_withdrawals w WHERE w.source_id = t.source_id)
                          AND NOT EXISTS (SELECT 1 FROM life_message_source_watches w WHERE w.source_id = t.source_id)
                        ORDER BY t.deleted_at ASC, t.source_id ASC
                        LIMIT ?
                        """,
                        (tombstone_cutoff, take),
                    ).fetchall()
                tomb_ids = [row[0] for row in tomb_rows]
                if not tomb_ids:
                    break
                tomb_result: dict[str, int] = {}
                with self._lock:
                    with self._transaction_sync():
                        self._delete_many_by_ids(
                            "message_source_tombstones",
                            "source_id",
                            tomb_ids,
                            tomb_result,
                        )
                batch_deleted = int(tomb_result.get("message_source_tombstones", 0) or 0)
                deleted["tombstones"] += batch_deleted
                remaining -= len(tomb_ids)
                if len(tomb_ids) < take or batch_deleted <= 0:
                    break

        # 6. Trim vector_corpus_changes tail under a brief write lock.
        if not self._is_closing():
            with self._lock:
                with self._transaction_sync():
                    try:
                        self._conn.execute(
                            """
                            DELETE FROM vector_corpus_changes
                            WHERE seq <= (
                                SELECT COALESCE(MAX(seq), 0) - 8192
                                FROM vector_corpus_changes
                            )
                            """
                        )
                    except sqlite3.OperationalError:
                        pass
        return deleted

    async def archive_stale_pending_memories(self, cutoff_at: str, limit: int = 500) -> int:
        """冷归档没人审的候选（P0-5：真正的工作丢给线程，别冻住事件循环）。"""
        return await self._run_sync(
            self._archive_stale_pending_memories_sync, cutoff_at, limit
        )

    def _archive_stale_pending_memories_sync(self, cutoff_at: str, limit: int = 500) -> int:
        """Cold-archive review candidates nobody looked at within the window.

        A pending candidate is excluded from every recall query and, before this,
        from the decay pool as well, so a batch that could not be validated used
        to hang in ``short_term_candidate``/``pending`` forever. Archiving keeps
        it recoverable while letting the review queue drain.
        """
        cutoff_at = clean_text(cutoff_at, 80)
        if not cutoff_at:
            return 0
        safe_limit = max(1, int(limit or 1))
        with self._lock:
            with self._transaction_sync():
                rows = self._conn.execute(
                    """
                    SELECT id
                    FROM memories
                    WHERE review_status='pending'
                      AND lifecycle='short_term_candidate'
                      AND COALESCE(NULLIF(occurred_at, ''), created_at) < ?
                    ORDER BY COALESCE(NULLIF(occurred_at, ''), created_at) ASC
                    LIMIT ?
                    """,
                    (cutoff_at, safe_limit),
                ).fetchall()
                if not rows:
                    return 0
                ids = [row["id"] for row in rows]
                now = utc_now()
                archived = 0
                for memory_id in ids:
                    metadata_row = self._conn.execute(
                        "SELECT metadata FROM memories WHERE id=?", (memory_id,)
                    ).fetchone()
                    metadata = json_loads(metadata_row["metadata"], {}) if metadata_row else {}
                    metadata = metadata if isinstance(metadata, dict) else {}
                    metadata["pending_review_expired"] = {
                        "archived_at": now,
                        "cutoff": cutoff_at,
                    }
                    cur = self._conn.execute(
                        """
                        UPDATE memories
                        SET lifecycle='archived',
                            validity_status='archived',
                            metadata=?,
                            updated_at=?
                        WHERE id=? AND lifecycle!='archived'
                        """,
                        (json_dumps(metadata), now, memory_id),
                    )
                    archived += int(cur.rowcount or 0)
                    self._delete_memory_fts_row(memory_id)
                    self._conn.execute(
                        "DELETE FROM memory_embeddings WHERE memory_id=?", (memory_id,)
                    )
                    self._conn.execute(
                        "UPDATE review_queue SET status='superseded', updated_at=? "
                        "WHERE memory_id=? AND status='pending'",
                        (now, memory_id),
                    )
                self._embedding_candidate_cache.clear()
                self._embedding_candidate_cache_revision = ""
        return archived

    async def archive_memories(
        self,
        memory_ids: list[str],
        *,
        reason: str,
        supersedes_id: str = "",
    ) -> int:
        return await self._run_sync(
            self._archive_memories_sync,
            memory_ids,
            reason,
            supersedes_id,
        )

    def _archive_memories_in_tx_sync(
        self,
        memory_ids: list[str],
        *,
        reason: str,
        superseded_by: str,
        now: str,
    ) -> list[str]:
        archived_ids: list[str] = []
        for chunk in _chunk_sequence(memory_ids):
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT rowid AS _mem_rowid, id, metadata, valid_to FROM memories "
                f"WHERE id IN ({placeholders}) AND lifecycle != 'archived'",
                chunk,
            ).fetchall()
            changed_ids: list[str] = []
            for row in rows:
                metadata = json_loads(row["metadata"], {})
                if not isinstance(metadata, dict):
                    metadata = {}
                metadata["decay_archived"] = {
                    "reason": reason,
                    "superseded_by": superseded_by,
                    "supersedes_id": superseded_by,
                    "archived_at": now,
                }
                if superseded_by:
                    metadata["superseded_by"] = superseded_by
                self._conn.execute(
                    """
                    UPDATE memories
                    SET lifecycle='archived', validity_status='archived', valid_to=?,
                        metadata=?, updated_at=?
                    WHERE id=?
                    """,
                    (clean_text(row["valid_to"], 80) or now, json_dumps(metadata), now, row["id"]),
                )
                changed_ids.append(str(row["id"]))
                self._delete_memory_fts_row(str(row["id"]), rowid=int(row["_mem_rowid"]))
            if changed_ids:
                embedding_marks = ",".join("?" for _ in changed_ids)
                self._conn.execute(
                    f"DELETE FROM memory_embeddings WHERE memory_id IN ({embedding_marks})",
                    changed_ids,
                )
                archived_ids.extend(changed_ids)
        return archived_ids

    def _archive_memories_sync(
        self,
        memory_ids: list[str],
        reason: str,
        supersedes_id: str,
        *,
        prune_knowledge_edges: bool = True,
    ) -> int:
        ids = list(dict.fromkeys(filter(None, (clean_text(value, 120) for value in memory_ids))))
        with self._lock, self._transaction_sync():
            archived_ids = self._archive_memories_in_tx_sync(
                ids,
                reason=clean_text(reason, 120),
                superseded_by=clean_text(supersedes_id, 120),
                now=utc_now(),
            )
            if archived_ids:
                if prune_knowledge_edges:
                    self._scrub_knowledge_nodes_for_memories_sync(archived_ids)
                self._embedding_candidate_cache.clear()
                self._embedding_candidate_cache_revision = ""
        if archived_ids:
            self._notify_core_memory_mutation_sync(reason="archive_memories")
        return len(archived_ids)

    async def commit_decay_compression(
        self,
        source_memory_ids: list[str],
        *,
        summary_record: MemoryRecord | None = None,
        reason: str = "sleep_decay_consolidated",
        actor: str = "sleep_decay",
        summary_text: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically persist a decay summary, archive source rows, and record a ledger batch."""
        from ..mutation_ledger import run_store_sync

        return await run_store_sync(
            self,
            self._commit_decay_compression_sync,
            source_memory_ids,
            summary_record,
            reason,
            actor,
            summary_text,
            metadata or {},
        )

    def _commit_decay_compression_sync(
        self,
        source_memory_ids: list[str],
        summary_record: MemoryRecord | None,
        reason: str,
        actor: str,
        summary_text: str,
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        from ..mutation_ledger import (
            OP_KIND_DECAY_ARCHIVE,
            record_mutation_batch_sync,
            snapshot_memory_rows_sync,
        )

        ids = list(
            dict.fromkeys(
                clean_text(memory_id, 120)
                for memory_id in (source_memory_ids or [])
                if clean_text(memory_id, 120)
            )
        )
        if not ids and summary_record is None:
            return {"summary_id": "", "archived": 0, "ledger_batch_id": ""}

        now = utc_now()
        clean_reason = clean_text(reason, 120)
        summary_id = ""
        archived = 0
        ledger_batch_id = ""

        with self._lock, self._transaction_sync():
            before_rows = snapshot_memory_rows_sync(
                self._conn,
                ids,
                exclude_archived=True,
            )
            if summary_record is not None:
                if ids and len(before_rows) != len(ids):
                    return {"summary_id": "", "archived": 0, "ledger_batch_id": ""}
                summary_id = self._insert_memory_sync(summary_record, _commit=False)

            archived_ids = self._archive_memories_in_tx_sync(
                [str(row["id"]) for row in before_rows],
                reason=clean_reason,
                superseded_by=summary_id,
                now=now,
            )
            archived = len(archived_ids)

            if archived > 0 or summary_id:
                self._embedding_candidate_cache.clear()
                self._embedding_candidate_cache_revision = ""

            if archived_ids:
                archived_set = set(archived_ids)
                touched_before = [row for row in before_rows if str(row["id"]) in archived_set]
                after_ids = [summary_id] if summary_id else []
                ledger_meta = dict(metadata) if isinstance(metadata, dict) else {}
                ledger_meta.update(
                    {
                        "reason": clean_reason,
                        "summary_id": summary_id,
                        "archived_count": len(archived_ids),
                    }
                )
                try:
                    with self._transaction_sync():
                        entry = record_mutation_batch_sync(
                            self,
                            op_kind=OP_KIND_DECAY_ARCHIVE,
                            actor=clean_text(actor, 80) or "sleep_decay",
                            before_rows=touched_before,
                            after_ids=after_ids,
                            affected_count=len(archived_ids),
                            summary_text=summary_text,
                            metadata=ledger_meta,
                            _conn=self._conn,
                        )
                        ledger_batch_id = str(entry.get("batch_id") or "")
                except Exception as exc:
                    logger.warning(
                        "[MemoryCompanion] 记录睡眠衰减时光机账本失败，不影响衰减归档: %s",
                        exc,
                    )

        if archived > 0 or summary_id:
            haystack_cache = getattr(self, "haystack_cache", None)
            if haystack_cache is not None and hasattr(haystack_cache, "clear"):
                haystack_cache.clear()
            self.invalidate_registered_caches(reason="decay_archive")
            self._notify_core_memory_mutation_sync(reason="decay_archive")

        return {
            "summary_id": summary_id,
            "archived": archived,
            "ledger_batch_id": ledger_batch_id,
        }

    def record_mutation_batch_sync(self, **kwargs: Any) -> dict[str, Any]:
        from ..mutation_ledger import record_mutation_batch_sync as _record

        return _record(self, **kwargs)

    async def record_mutation_batch(self, **kwargs: Any) -> dict[str, Any]:
        from ..mutation_ledger import record_mutation_batch as _record_async

        return await _record_async(self, **kwargs)

    def list_mutation_batches_sync(self, **kwargs: Any) -> list[dict[str, Any]]:
        from ..mutation_ledger import list_mutation_batches_sync as _list

        return _list(self, **kwargs)

    async def list_mutation_ledger(self, **kwargs: Any) -> list[dict[str, Any]]:
        from ..mutation_ledger import list_mutation_batches as _list_async

        return await _list_async(self, **kwargs)

    def rollback_mutation_batch_sync(
        self,
        batch_id: str,
        *,
        actor: str = "operator",
        now: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        from ..mutation_ledger import rollback_mutation_batch_sync as _rollback

        return _rollback(self, batch_id, actor=actor, now=now, force=force)

    async def rollback_mutation_batch(
        self,
        batch_id: str,
        *,
        actor: str = "operator",
        force: bool = False,
    ) -> dict[str, Any]:
        from ..mutation_ledger import rollback_mutation_batch as _rollback_async

        return await _rollback_async(self, batch_id, actor=actor, force=force)

    def prune_mutation_ledger_sync(self, *, now: str = "") -> int:
        from ..mutation_ledger import prune_expired_mutation_batches_sync as _prune

        return _prune(self, now=now)

    async def prune_mutation_ledger(self, *, now: str = "") -> int:
        from ..mutation_ledger import prune_expired_mutation_batches as _prune_async

        return await _prune_async(self, now=now)

    def apply_orphan_claim_batch_sync(
        self,
        updates: list[dict[str, Any]],
        *,
        actor: str = "orphan_claim",
        summary_text: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        from ..mutation_ledger import apply_orphan_claim_batch_sync as _apply

        return _apply(
            self,
            updates,
            actor=actor,
            summary_text=summary_text,
            metadata=metadata,
        )

    async def apply_orphan_claim_batch(
        self,
        updates: list[dict[str, Any]],
        *,
        actor: str = "orphan_claim",
        summary_text: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        from ..mutation_ledger import apply_orphan_claim_batch as _apply_async

        return await _apply_async(
            self,
            updates,
            actor=actor,
            summary_text=summary_text,
            metadata=metadata,
        )

    async def stats(self) -> dict[str, Any]:
        return await self._run_recoverable_database_operation(self._stats_sync)

    async def owner_bot_counts(self) -> dict[str, int]:
        return await self._run_recoverable_database_operation(self._owner_bot_counts_sync)

    def _owner_bot_counts_sync(self) -> dict[str, int]:
        with self._read_conn_sync() as conn:
            return {
                row["owner"] or "<empty>": int(row["count"] or 0)
                for row in conn.execute(
                    "SELECT owner_bot_id AS owner, COUNT(*) AS count FROM memories "
                    "GROUP BY owner_bot_id ORDER BY count DESC LIMIT 20"
                ).fetchall()
            }

    def _available_disk_bytes(self) -> int | None:
        try:
            target_dir = self.db_path.parent if self.db_path.parent.exists() else Path(".")
            return int(shutil.disk_usage(target_dir).free)
        except OSError:
            return None

    def _full_vacuum_disk_preflight(self, db_bytes: int) -> dict[str, Any]:
        """Pre-flight disk check for full VACUUM: require >= 2.2x primary DB + 64 MiB free (fail-closed)."""
        size_bytes = max(0, int(db_bytes))
        required_free_bytes = int(math.ceil(size_bytes * 2.2)) + 64 * 1024 * 1024
        available_free_bytes = self._available_disk_bytes()
        if available_free_bytes is None:
            req_mb = required_free_bytes / (1024 * 1024)
            return {
                "ok": False,
                "reason": "disk_usage_unavailable",
                "db_bytes": size_bytes,
                "required_free_bytes": required_free_bytes,
                "available_free_bytes": None,
                "message": (
                    f"无法读取磁盘剩余空间，出于安全保护已阻断深度整理压缩（全量 VACUUM，"
                    f"需确认至少预留 2.2 倍主库空间 + 64 MiB，约 {req_mb:.1f} MiB）。"
                    f"建议先改用「一键常规无损瘦身」。"
                ),
            }
        ok = available_free_bytes >= required_free_bytes
        if ok:
            reason = ""
            message = ""
        else:
            reason = "insufficient_disk_space"
            db_mb = size_bytes / (1024 * 1024)
            req_mb = required_free_bytes / (1024 * 1024)
            free_mb = available_free_bytes / (1024 * 1024)
            message = (
                f"磁盘剩余空间不足，已安全取消深度整理压缩（全量 VACUUM）。"
                f"当前主库约 {db_mb:.1f} MiB，深度压缩需至少预留 2.2 倍主库空间 + 64 MiB（约 {req_mb:.1f} MiB），"
                f"当前磁盘仅剩约 {free_mb:.1f} MiB。建议先清理磁盘空间，或先使用「一键常规无损瘦身」。"
            )
        return {
            "ok": ok,
            "reason": reason,
            "db_bytes": size_bytes,
            "required_free_bytes": required_free_bytes,
            "available_free_bytes": available_free_bytes,
            "message": message,
        }

    async def database_health_snapshot(self) -> dict[str, Any]:
        return await self._run_sync(self._database_health_snapshot_sync)

    async def scrub_bloated_timeline_metadata(
        self,
        *,
        batch_size: int = 500,
        max_rows: int | None = 10000,
    ) -> dict[str, Any]:
        """Safely scrub legacy stringified Group dumps from ``timeline.metadata`` in bounded batches.

        Preserve timeline metadata referenced by capture receipts, active source
        watches or current role inputs.
        """
        return await self._run_sync(
            self._scrub_bloated_timeline_metadata_sync,
            batch_size,
            max_rows,
        )

    def _scrub_bloated_timeline_metadata_sync(
        self,
        batch_size: int = 500,
        max_rows: int | None = 10000,
    ) -> dict[str, Any]:
        safe_batch = max(16, min(2000, int(batch_size or 500)))
        if max_rows is None:
            unlimited = True
            limit_rows = 0
        else:
            parsed = int(max_rows)
            unlimited = parsed < 0
            limit_rows = max(0, parsed)
        if self._read_only or (not unlimited and limit_rows == 0):
            return {
                "skipped": True,
                "scanned": 0,
                "scrubbed": 0,
                "skipped_watched": 0,
                "bytes_before": 0,
                "bytes_after": 0,
                "bytes_saved": 0,
            }
        scanned = 0
        scrubbed = 0
        skipped_watched = 0
        bytes_before = 0
        bytes_after = 0
        last_rowid = 0
        protection_queries = (
            ("life_message_source_watches", "source_id", "state='active'"),
            ("role_input_versions", "source_id", "source_kind='timeline' AND state='current'"),
            ("capture_sources", "timeline_id", "state='current'"),
        )
        while unlimited or scanned < limit_rows:
            take = safe_batch if unlimited else min(safe_batch, limit_rows - scanned)
            if take <= 0:
                break
            with self._read_conn_sync() as conn:
                rows = conn.execute(
                    """
                    SELECT rowid AS _rid, id, metadata
                    FROM timeline
                    WHERE rowid > ?
                      AND (
                          metadata LIKE '%Group ID:%'
                          OR metadata LIKE '%Group ID：%'
                          OR metadata LIKE '%GroupID:%'
                          OR metadata LIKE '%Group(%'
                          OR metadata LIKE '%Group (%'
                          OR metadata LIKE '% Name:%'
                          OR metadata LIKE '% Name：%'
                          OR metadata LIKE '%object at 0x%'
                      )
                    ORDER BY rowid ASC
                    LIMIT ?
                    """,
                    (last_rowid, take),
                ).fetchall()
            if not rows:
                break
            last_rowid = int(rows[-1]["_rid"])
            scanned += len(rows)
            updates: list[tuple[str, str, str]] = []
            for row in rows:
                rid = clean_text(row["id"], 160)
                if not rid:
                    continue
                raw_meta = str(row["metadata"] or "")
                parsed_meta = json_loads(raw_meta, None)
                if not isinstance(parsed_meta, dict):
                    continue
                cleaned_meta = self._sanitize_timeline_metadata_dict(parsed_meta)
                if cleaned_meta == parsed_meta:
                    continue
                encoded = json_dumps(cleaned_meta)
                if encoded == raw_meta:
                    continue
                updates.append((rid, raw_meta, encoded))
            if updates:
                with self._lock, self._transaction_sync():
                    protected_ids: set[str] = set()
                    active_queries = tuple(
                        query for query in protection_queries if self._table_exists_sync(query[0])
                    )
                    for chunk in _chunk_sequence([rid for rid, _, _ in updates], SQLITE_IN_CHUNK_SIZE):
                        placeholders = ",".join("?" for _ in chunk)
                        for table, column, active_condition in active_queries:
                            protected_ids.update(
                                row[0] for row in self._conn.execute(
                                    f"SELECT {column} FROM {table} WHERE {active_condition} AND {column} IN ({placeholders})",
                                    chunk,
                                )
                            )
                    for rid, raw_meta, encoded in updates:
                        if rid in protected_ids:
                            skipped_watched += 1
                            continue
                        try:
                            cur = self._conn.execute(
                                "UPDATE timeline SET metadata=? WHERE id=? AND metadata=?",
                                (encoded, rid, raw_meta),
                            )
                        except sqlite3.IntegrityError:
                            # Revoked timeline row guarded by life_message_source_no_rebind: skip safely.
                            skipped_watched += 1
                            continue
                        if cur.rowcount:
                            scrubbed += 1
                            bytes_before += len(raw_meta.encode("utf-8"))
                            bytes_after += len(encoded.encode("utf-8"))
            if len(rows) < take:
                break
            time.sleep(0)
        return {
            "skipped": False,
            "scanned": scanned,
            "scrubbed": scrubbed,
            "skipped_watched": skipped_watched,
            "bytes_before": bytes_before,
            "bytes_after": bytes_after,
            "bytes_saved": max(0, bytes_before - bytes_after),
        }

    def _database_health_snapshot_sync(self) -> dict[str, Any]:
        target_precision = normalize_vector_precision(
            getattr(self, "vector_storage_precision", DEFAULT_VECTOR_PRECISION)
        )
        target_elem_bytes = vector_precision_element_bytes(target_precision)
        files = self._database_file_snapshot()
        disk_preflight = self._full_vacuum_disk_preflight(int(files.get("db_bytes", 0)))
        with self._read_conn_sync() as conn:
            page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 4096)
            page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
            freelist_count = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
            auto_vacuum = int(conn.execute("PRAGMA auto_vacuum").fetchone()[0] or 0)
            journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0] or "")
            valid_transcode_cond = (
                "dimension>0 AND ("
                "(typeof(vector)='blob' AND length(vector) IN (dimension*2, dimension*4, dimension*8)) "
                "OR (typeof(vector)!='blob' AND json_valid(vector) "
                "AND json_type(vector)='array' AND json_array_length(vector)=dimension)"
                ")"
            )
            emb_row = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total_rows,
                    COALESCE(SUM(CASE WHEN typeof(vector)='blob' AND dimension>0 AND length(vector)=dimension*8 THEN 1 ELSE 0 END), 0) AS float64_rows,
                    COALESCE(SUM(CASE WHEN typeof(vector)='blob' AND dimension>0 AND length(vector)=dimension*4 THEN 1 ELSE 0 END), 0) AS float32_rows,
                    COALESCE(SUM(CASE WHEN typeof(vector)='blob' AND dimension>0 AND length(vector)=dimension*2 THEN 1 ELSE 0 END), 0) AS float16_rows,
                    COALESCE(SUM(CASE WHEN typeof(vector)!='blob' THEN 1 ELSE 0 END), 0) AS json_rows,
                    COALESCE(SUM(CASE WHEN typeof(vector)='blob' THEN length(vector) ELSE length(CAST(vector AS BLOB)) END), 0) AS vector_bytes,
                    COALESCE(SUM(CASE WHEN {valid_transcode_cond} THEN (CASE WHEN typeof(vector)='blob' THEN length(vector) ELSE length(CAST(vector AS BLOB)) END) ELSE 0 END), 0) AS transcodable_vector_bytes,
                    COALESCE(SUM(CASE WHEN {valid_transcode_cond} THEN dimension * ? ELSE 0 END), 0) AS target_vector_bytes,
                    COALESCE(SUM(CASE WHEN {valid_transcode_cond} THEN dimension * 2 ELSE 0 END), 0) AS float16_vector_bytes
                FROM memory_embeddings
                """,
                (target_elem_bytes,),
            ).fetchone()
            archived_orphan_embeddings = int(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM memory_embeddings e
                    LEFT JOIN memories m ON m.id = e.memory_id
                    WHERE m.id IS NULL OR m.lifecycle = 'archived'
                    """
                ).fetchone()[0]
                or 0
            )
            fts_meta = conn.execute(
                "SELECT value FROM schema_metadata WHERE key='memory_fts_schema_version'"
            ).fetchone()
            has_legacy_content_index = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_memories_content'"
                ).fetchone()
            )
        vector_bytes = int(emb_row["vector_bytes"] or 0) if emb_row else 0
        transcodable_vector_bytes = int(emb_row["transcodable_vector_bytes"] or 0) if emb_row else 0
        target_vector_bytes = int(emb_row["target_vector_bytes"] or 0) if emb_row else 0
        float16_vector_bytes = int(emb_row["float16_vector_bytes"] or 0) if emb_row else 0
        estimated_transcode_savings = max(0, transcodable_vector_bytes - target_vector_bytes)
        estimated_float16_savings = max(0, transcodable_vector_bytes - float16_vector_bytes)
        float64_rows = int(emb_row["float64_rows"] or 0) if emb_row else 0
        float32_rows = int(emb_row["float32_rows"] or 0) if emb_row else 0
        json_rows = int(emb_row["json_rows"] or 0) if emb_row else 0
        freelist_bytes = freelist_count * page_size
        recommendations: list[str] = []
        if float64_rows > 0:
            recommendations.append(
                f"检测到 {float64_rows} 条旧版 float64 向量，执行一键瘦身可转为 {target_precision} 并预计节省约 {round(estimated_transcode_savings / (1024 * 1024), 1)} MiB。"
            )
        if target_precision == "float16" and (float32_rows > 0 or json_rows > 0):
            mismatched = float32_rows + json_rows
            recommendations.append(
                f"检测到 {mismatched} 条非 float16 向量与当前精度配置不一致，执行一键瘦身或等待维护任务可平滑转为 float16，预计节省约 {round(estimated_transcode_savings / (1024 * 1024), 1)} MiB。"
            )
        elif target_precision == "float32" and float32_rows > 0 and estimated_float16_savings >= 16 * 1024 * 1024:
            recommendations.append(
                f"当前 {float32_rows} 条 float32 向量约占 {round(vector_bytes / (1024 * 1024), 1)} MiB，可在「检索进阶 → 向量存储精度」启用 float16 或执行半精度瘦身，预计节省约 {round(estimated_float16_savings / (1024 * 1024), 1)} MiB 且召回质量几乎无损。"
            )
        if archived_orphan_embeddings > 0:
            recommendations.append(f"检测到 {archived_orphan_embeddings} 条已归档/孤儿记忆向量可安全清理。")
        if auto_vacuum != 2:
            recommendations.append("当前库尚未开启 incremental auto_vacuum，执行完整瘦身可开启并回收空闲页。")
        if freelist_bytes >= 8 * 1024 * 1024:
            recommendations.append(f"存在约 {round(freelist_bytes / (1024 * 1024), 1)} MiB 空闲页可回收。")
        return {
            "db_path": str(self.db_path),
            "files": files,
            "total_bytes": int(files.get("db_bytes", 0)) + int(files.get("wal_bytes", 0)) + int(files.get("shm_bytes", 0)),
            "page_size": page_size,
            "page_count": page_count,
            "freelist_count": freelist_count,
            "freelist_bytes": freelist_bytes,
            "auto_vacuum": auto_vacuum,
            "journal_mode": journal_mode,
            "vector_precision": target_precision,
            "embeddings": {
                "total_rows": int(emb_row["total_rows"] or 0) if emb_row else 0,
                "float64_rows": float64_rows,
                "float32_rows": float32_rows,
                "float16_rows": int(emb_row["float16_rows"] or 0) if emb_row else 0,
                "json_rows": json_rows,
                "archived_orphan_rows": archived_orphan_embeddings,
                "vector_bytes": vector_bytes,
                "estimated_transcode_savings_bytes": estimated_transcode_savings,
                "estimated_float16_savings_bytes": estimated_float16_savings,
            },
            "fts_schema_version": clean_text(fts_meta["value"], 64) if fts_meta else "legacy",
            "fts_uses_rowid": bool(self._fts_uses_rowid),
            "has_legacy_content_index": has_legacy_content_index,
            "disk_preflight": disk_preflight,
            "recommendations": recommendations,
        }

    async def optimize_and_shrink(
        self,
        *,
        target_precision: str = "",
        transcode_limit: int | None = 20000,
        vacuum_pages: int = 2000,
        run_full_vacuum: bool = False,
        allow_large_full_vacuum: bool = False,
    ) -> dict[str, Any]:
        """Run embedding precision transcode + incremental/full vacuum + PRAGMA optimize.

        ``transcode_limit == 0`` skips embedding transcoding cleanly;
        ``transcode_limit is None`` or ``< 0`` transcodes all mismatched rows;
        ``transcode_limit > 0`` caps transcoded rows to that limit.
        """
        return await self._run_sync(
            self._optimize_and_shrink_sync,
            target_precision,
            transcode_limit,
            vacuum_pages,
            run_full_vacuum,
            allow_large_full_vacuum,
        )

    def _table_rowid_bounds_sync(self, table: str) -> tuple[int, int | None, int | None]:
        row = self._conn.execute(
            f"SELECT COUNT(*), MIN(rowid), MAX(rowid) FROM {table}"
        ).fetchone()
        if row is None:
            return (0, None, None)
        return (int(row[0] or 0), row[1], row[2])

    def _optimize_and_shrink_sync(
        self,
        target_precision: str = "",
        transcode_limit: int | None = 20000,
        vacuum_pages: int = 2000,
        run_full_vacuum: bool = False,
        allow_large_full_vacuum: bool = False,
    ) -> dict[str, Any]:
        def _run() -> dict[str, Any]:
            precision = normalize_vector_precision(
                target_precision or getattr(self, "vector_storage_precision", DEFAULT_VECTOR_PRECISION)
            )
            before = self._database_file_snapshot()
            db_bytes_before = max(0, int(before.get("db_bytes", 0)))
            before_total = (
                db_bytes_before
                + max(0, int(before.get("wal_bytes", 0)))
                + max(0, int(before.get("shm_bytes", 0)))
            )
            large_db_downgraded = bool(
                run_full_vacuum
                and not allow_large_full_vacuum
                and db_bytes_before > LARGE_DB_FULL_VACUUM_THRESHOLD_BYTES
            )
            effective_full_vacuum = bool(run_full_vacuum and not large_db_downgraded)
            disk_preflight = self._full_vacuum_disk_preflight(db_bytes_before)
            if effective_full_vacuum and not disk_preflight["ok"]:
                preflight_code = str(disk_preflight.get("reason") or "insufficient_disk_space")
                return {
                    "ok": False,
                    "error_code": preflight_code,
                    "error": disk_preflight["message"],
                    "disk_preflight": disk_preflight,
                    "transcode": {
                        "skipped": True,
                        "target_precision": precision,
                        "transcoded": 0,
                        "purged_orphans": 0,
                        "skipped_invalid": 0,
                        "bytes_before": 0,
                        "bytes_after": 0,
                        "bytes_saved": 0,
                    },
                    "vacuum_mode": f"full_vacuum_blocked_{preflight_code}",
                    "large_db_downgraded": False,
                    "fts_rebuilt": [],
                    "before_bytes": before_total,
                    "after_bytes": before_total,
                    "bytes_reclaimed": 0,
                }
            if transcode_limit is not None and int(transcode_limit) == 0:
                transcode = {
                    "skipped": True,
                    "target_precision": precision,
                    "transcoded": 0,
                    "purged_orphans": 0,
                    "skipped_invalid": 0,
                    "bytes_before": 0,
                    "bytes_after": 0,
                    "bytes_saved": 0,
                }
            else:
                transcode = self._transcode_memory_embeddings_sync(
                    target_precision=precision,
                    batch_size=500,
                    max_rows=transcode_limit,
                    purge_archived_orphans=True,
                )
            vacuum_mode = "none"
            fts_rebuilt: list[str] = []
            fts_rebuild_errors: dict[str, str] = {}
            blocked_after_transcode: dict[str, Any] | None = None

            with self._lock:
                try:
                    auto_vacuum = int(self._conn.execute("PRAGMA auto_vacuum").fetchone()[0] or 0)
                except sqlite3.OperationalError:
                    auto_vacuum = 0

            if effective_full_vacuum:
                current_files = self._database_file_snapshot()
                disk_preflight = self._full_vacuum_disk_preflight(
                    max(db_bytes_before, max(0, int(current_files.get("db_bytes", 0))))
                )
                if not disk_preflight["ok"]:
                    preflight_code = str(disk_preflight.get("reason") or "insufficient_disk_space")
                    vacuum_mode = f"full_vacuum_blocked_{preflight_code}"
                    blocked_after_transcode = disk_preflight
                else:
                    # Step 1: Hold maintenance RO barrier & drain ALL read-only connections
                    # throughout VACUUM + FTS rebuild + WAL truncation so concurrent readers
                    # cannot reopen RO handles (prevents WinError 1224 / database locked).
                    with self._maintenance_ro_barrier_sync():
                        with self._lock:
                            try:
                                try:
                                    self._conn.execute("PRAGMA mmap_size=0")
                                except sqlite3.OperationalError:
                                    pass
                                try:
                                    if self._conn.in_transaction:
                                        self._conn.commit()
                                except sqlite3.Error:
                                    pass
                                try:
                                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                                except sqlite3.OperationalError:
                                    pass

                                bounds_before: dict[str, tuple[int, int | None, int | None]] = {}
                                for spec in _FTS_REBUILD_REGISTRY:
                                    if not getattr(self, spec.enabled_attr, False):
                                        continue
                                    if spec.requires_rowid_flag and not getattr(
                                        self, spec.requires_rowid_flag, False
                                    ):
                                        continue
                                    try:
                                        bounds_before[spec.fts_table] = self._table_rowid_bounds_sync(
                                            spec.source_table
                                        )
                                    except sqlite3.OperationalError:
                                        pass

                                try:
                                    if auto_vacuum != 2:
                                        self._conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                                    self._conn.execute("VACUUM")
                                    vacuum_mode = "full_vacuum_incremental_enabled"
                                except sqlite3.OperationalError as exc:
                                    vacuum_mode = f"full_vacuum_skipped:{clean_text(exc, 80)}"
                                else:
                                    # Rebuild every registered FTS5 table whose source implicit rowids
                                    # compacted during VACUUM or whose rowid mapping is misaligned.
                                    # NEVER swallow OperationalError: mark ok=False and persist
                                    # fts_needs_rebuild=1 so next startup/retry heals rowids.
                                    for spec in _FTS_REBUILD_REGISTRY:
                                        if spec.fts_table not in bounds_before:
                                            continue
                                        try:
                                            shifted = (
                                                self._table_rowid_bounds_sync(spec.source_table)
                                                != bounds_before[spec.fts_table]
                                            )
                                            misaligned = (
                                                bool(getattr(self, spec.misalignment_method)())
                                                if spec.misalignment_method
                                                else False
                                            )
                                            if shifted or misaligned:
                                                with self._transaction_sync():
                                                    getattr(self, spec.rebuild_method)()
                                                fts_rebuilt.append(spec.fts_table)
                                        except sqlite3.Error as exc:
                                            err_msg = clean_text(exc, 200) or type(exc).__name__
                                            fts_rebuild_errors[spec.fts_table] = err_msg
                                            logger.error(
                                                "[MemoryCompanion] VACUUM 后重建 FTS5 表 %s 失败: %s",
                                                spec.fts_table,
                                                err_msg,
                                            )
                                    if fts_rebuild_errors:
                                        try:
                                            self._conn.execute(
                                                """INSERT INTO schema_metadata(key, value, updated_at)
                                                   VALUES('fts_needs_rebuild', '1', ?)
                                                   ON CONFLICT(key) DO UPDATE SET value='1', updated_at=excluded.updated_at""",
                                                (utc_now(),),
                                            )
                                            self._conn.commit()
                                        except sqlite3.Error:
                                            logger.error(
                                                "[MemoryCompanion] 写入 fts_needs_rebuild=1 标记失败",
                                                exc_info=True,
                                            )
                                    else:
                                        try:
                                            self._conn.execute(
                                                "DELETE FROM schema_metadata WHERE key='fts_needs_rebuild'"
                                            )
                                            self._conn.commit()
                                        except sqlite3.Error:
                                            pass
                                    try:
                                        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                                    except sqlite3.OperationalError:
                                        pass
                                    _run_bounded_pragma_optimize(self._conn)
                                    try:
                                        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                                    except sqlite3.OperationalError:
                                        pass
                            finally:
                                self._apply_memory_pragmas(self._conn, role="main")
            elif auto_vacuum == 2 and vacuum_pages > 0:
                # Hold maintenance RO barrier while incremental_vacuum + WAL truncation run
                # so no sibling RO handle can reopen and trigger Windows WinError 1224.
                with self._maintenance_ro_barrier_sync():
                    step = max(1, min(2048, int(vacuum_pages)))
                    budget = max(int(vacuum_pages), 16384)
                    reclaimed_pages = 0
                    vacuum_error = ""
                    with self._lock:
                        try:
                            self._conn.execute("PRAGMA mmap_size=0")
                        except sqlite3.OperationalError:
                            pass
                    try:
                        while reclaimed_pages < budget and not self._is_closing():
                            with self._lock:
                                try:
                                    before_free = int(
                                        self._conn.execute("PRAGMA freelist_count").fetchone()[0] or 0
                                    )
                                    if before_free <= 0:
                                        break
                                    take = min(step, budget - reclaimed_pages, before_free)
                                    self._conn.execute(f"PRAGMA incremental_vacuum({take})")
                                    after_free = int(
                                        self._conn.execute("PRAGMA freelist_count").fetchone()[0] or 0
                                    )
                                except sqlite3.OperationalError as exc:
                                    vacuum_error = clean_text(exc, 80)
                                    break
                            freed_now = max(0, before_free - after_free)
                            if freed_now <= 0:
                                break
                            reclaimed_pages += freed_now
                            if reclaimed_pages < budget and after_free > 0 and not self._is_closing():
                                # Yield self._lock briefly so foreground writers stay low-latency.
                                time.sleep(0.005)
                    finally:
                        with self._lock:
                            _run_bounded_pragma_optimize(self._conn)
                            try:
                                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                            except sqlite3.OperationalError:
                                pass
                            self._apply_memory_pragmas(self._conn, role="main")
                if vacuum_error:
                    vacuum_mode = f"incremental_vacuum_skipped:{vacuum_error}"
                elif large_db_downgraded:
                    vacuum_mode = "incremental_vacuum_large_db_guard"
                else:
                    vacuum_mode = "incremental_vacuum"
            else:
                if large_db_downgraded:
                    vacuum_mode = "full_vacuum_deferred_large_db"
                with self._lock:
                    _run_bounded_pragma_optimize(self._conn)
                    try:
                        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    except sqlite3.OperationalError:
                        pass

            after = self._database_file_snapshot()
            after_total = (
                max(0, int(after.get("db_bytes", 0)))
                + max(0, int(after.get("wal_bytes", 0)))
                + max(0, int(after.get("shm_bytes", 0)))
            )
            if blocked_after_transcode is not None:
                blocked_code = str(blocked_after_transcode.get("reason") or "insufficient_disk_space")
                return {
                    "ok": False,
                    "error_code": blocked_code,
                    "error": blocked_after_transcode["message"],
                    "disk_preflight": blocked_after_transcode,
                    "transcode": transcode,
                    "vacuum_mode": vacuum_mode,
                    "large_db_downgraded": large_db_downgraded,
                    "fts_rebuilt": fts_rebuilt,
                    "before_bytes": before_total,
                    "after_bytes": after_total,
                    "bytes_reclaimed": max(0, before_total - after_total),
                }
            if fts_rebuild_errors:
                return {
                    "ok": False,
                    "error_code": "fts_rebuild_failed",
                    "error": f"FTS5 rebuild failed after VACUUM: {', '.join(sorted(fts_rebuild_errors))}",
                    "disk_preflight": disk_preflight,
                    "transcode": transcode,
                    "vacuum_mode": vacuum_mode,
                    "large_db_downgraded": large_db_downgraded,
                    "fts_rebuilt": fts_rebuilt,
                    "fts_rebuild_errors": fts_rebuild_errors,
                    "fts_needs_rebuild": True,
                    "before_bytes": before_total,
                    "after_bytes": after_total,
                    "bytes_reclaimed": max(0, before_total - after_total),
                }
            return {
                "ok": True,
                "disk_preflight": disk_preflight,
                "transcode": transcode,
                "vacuum_mode": vacuum_mode,
                "large_db_downgraded": large_db_downgraded,
                "fts_rebuilt": fts_rebuilt,
                "before_bytes": before_total,
                "after_bytes": after_total,
                "bytes_reclaimed": max(0, before_total - after_total),
            }

        return self._guard_operation_sync(_run)

    def _stats_sync(self) -> dict[str, Any]:
        with self._read_conn_sync() as conn:
            mem_counts = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN review_status='pending' THEN 1 ELSE 0 END), 0) AS pending,
                    COALESCE(SUM(CASE WHEN lifecycle='stable_memory' THEN 1 ELSE 0 END), 0) AS stable
                FROM memories
                """
            ).fetchone()
            total = int(mem_counts["total"] or 0) if mem_counts else 0
            pending = int(mem_counts["pending"] or 0) if mem_counts else 0
            stable = int(mem_counts["stable"] or 0) if mem_counts else 0
            identities = conn.execute("SELECT COUNT(*) FROM identities").fetchone()[0]
            timeline = conn.execute("SELECT COUNT(*) FROM timeline").fetchone()[0]
            relationships = conn.execute("SELECT COUNT(*) FROM relationship_edges").fetchone()[0]
            knowledge_nodes = conn.execute("SELECT COUNT(*) FROM knowledge_nodes").fetchone()[0]
            knowledge_edges = conn.execute("SELECT COUNT(*) FROM knowledge_edges").fetchone()[0]
            open_threads = conn.execute(
                "SELECT COUNT(*) FROM cross_window_threads WHERE status='open'"
            ).fetchone()[0]
            injection_logs = conn.execute("SELECT COUNT(*) FROM injection_logs").fetchone()[0]
            acl_rules = conn.execute("SELECT COUNT(*) FROM memory_acl_rules WHERE enabled=1").fetchone()[0]
            by_scope = {
                row["scope"]: row["count"]
                for row in conn.execute("SELECT scope, COUNT(*) AS count FROM memories GROUP BY scope").fetchall()
            }
            # Rows owned by a different Bot are invisible to recall by design, so
            # an owner that drifted (a redeployed adapter, a second platform) used
            # to look like missing memory. Surface the split next to the counts.
            by_owner_bot = {
                row["owner"] or "<empty>": row["count"]
                for row in conn.execute(
                    "SELECT owner_bot_id AS owner, COUNT(*) AS count FROM memories "
                    "GROUP BY owner_bot_id ORDER BY count DESC LIMIT 20"
                ).fetchall()
            }
        current_wal_files = self._database_file_snapshot()
        last_wal_health = dict(self._last_wal_health)
        memory_storage = {
            "database_bytes": max(0, int(current_wal_files.get("db_bytes") or 0)),
            "wal_bytes": max(0, int(current_wal_files.get("wal_bytes") or 0)),
            "shm_bytes": max(0, int(current_wal_files.get("shm_bytes") or 0)),
        }
        memory_storage["total_bytes"] = sum(memory_storage.values())
        return {
            "db_path": str(self.db_path),
            "memory_storage_bytes": memory_storage["total_bytes"],
            "memory_storage": memory_storage,
            "total_memories": total,
            "pending_review": pending,
            "stable_memories": stable,
            "identities": identities,
            "timeline_events": timeline,
            "relationships": relationships,
            "knowledge_nodes": knowledge_nodes,
            "knowledge_edges": knowledge_edges,
            "open_threads": open_threads,
            "injection_logs": injection_logs,
            "acl_rules": acl_rules,
            "by_scope": by_scope,
            "by_owner_bot": by_owner_bot,
            "wal": {
                **last_wal_health,
                **current_wal_files,
                "current_files": current_wal_files,
                "last_health_check": last_wal_health,
                "last_database_error": dict(self._last_database_error),
                "last_recovery_failure": dict(self._last_recovery_failure),
                "database_recovery_attempts": self._database_recovery_attempts,
                "database_recovery_successes": self._database_recovery_successes,
            },
        }

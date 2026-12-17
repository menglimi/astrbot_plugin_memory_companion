# -*- coding: utf-8 -*-
"""Regression suite for Windows-safe SQLite storage, VACUUM FTS rebuild, lock-free
paginated hot backup, dynamic backup quota floor, ironclad shutdown barrier,
index/SQL plans, LivingMemory handle hygiene, ScopedStore generation, and full clear.
"""
from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timedelta, timezone
import gc
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core import atlas_service as atlas_mod
from astrbot_plugin_memory_companion.core import backup_manager as backup_mod
from astrbot_plugin_memory_companion.core.backup_manager import (
    BackupCancelledError,
    BackupManager,
    DEFAULT_MAX_TOTAL_MB,
    DEFAULT_MIN_KEEP_COPIES,
    compute_effective_max_total_mb,
)
from astrbot_plugin_memory_companion.core.migration_livingmemory import LivingMemoryMigrator
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, utc_now
from astrbot_plugin_memory_companion.core.performance_tuning import (
    detect_host_hardware,
    resolve_performance_plan,
)
from astrbot_plugin_memory_companion.core.scoped_store import ScopedStore, ScopedStoreError
from astrbot_plugin_memory_companion.core import store as store_mod
from astrbot_plugin_memory_companion.core.store import (
    LARGE_DB_FULL_VACUUM_THRESHOLD_BYTES,
    MemoryStore,
    _FTS_REBUILD_REGISTRY,
    _memory_time_sql,
)


def _explain(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> str:
    return " | ".join(
        str(row[3])
        for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    )


def _make_record(mem_id: str, *, content: str = "测试记忆", session_id: str = "qq:FriendMessage:u1") -> MemoryRecord:
    return MemoryRecord(
        id=mem_id,
        memory_type="fact",
        scope="private",
        platform="qq",
        session_id=session_id,
        owner_bot_id="b1",
        subject=EntityRef(kind="user", id="u1", name="用户"),
        object=EntityRef(kind="bot", id="b1", name="小伴"),
        lifecycle="stable_memory",
        visibility="private_pair",
        content=content,
        metadata={"owner_bot_id": "b1", "persona_id": "p1"},
    ).ensure_defaults()


class VacuumFtsAndWindowsMmapTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_windows_default_mmap_zero_and_posix_adaptive_mmap(self) -> None:
        hw_32g = detect_host_hardware(host_memory_mb=32768, cpu_count=16, is_32bit=False)
        plan_turbo = resolve_performance_plan({"performance": {"profile": "turbo"}}, hardware=hw_32g)
        plan_explicit = resolve_performance_plan(
            {"performance": {"profile": "turbo", "sqlite_mmap_size_mb": 64}},
            hardware=hw_32g,
        )

        # Windows: default mmap_size is forced to 0 for both default and tier-default plans.
        with (
            patch.object(store_mod.sys, "platform", "win32"),
            patch.object(store_mod, "_detect_total_memory_mb", return_value=32768),
            patch.object(store_mod, "_detect_cpu_count", return_value=16),
        ):
            s_def = MemoryStore(self.tmp_dir / "win_def.db")
            s_def.initialize()
            try:
                self.assertEqual(0, s_def._conn.execute("PRAGMA mmap_size").fetchone()[0])
                rconn, _ = s_def._read_connection_for_bundle()
                self.assertEqual(0, rconn.execute("PRAGMA mmap_size").fetchone()[0])
                pconn = s_def._acquire_pooled_read_conn_sync()
                try:
                    self.assertEqual(0, pconn.execute("PRAGMA mmap_size").fetchone()[0])
                finally:
                    s_def._release_pooled_read_conn_sync(pconn)
            finally:
                s_def.close()

            s_plan = MemoryStore(self.tmp_dir / "win_plan.db", performance_plan=plan_turbo)
            s_plan.initialize()
            try:
                self.assertEqual(0, s_plan._conn.execute("PRAGMA mmap_size").fetchone()[0])
            finally:
                s_plan.close()

            s_override = MemoryStore(self.tmp_dir / "win_override.db", performance_plan=plan_explicit)
            s_override.initialize()
            try:
                self.assertEqual(64 * 1024 * 1024, s_override._conn.execute("PRAGMA mmap_size").fetchone()[0])
            finally:
                s_override.close()

        # POSIX: adaptive mmap_size stays active as configured.
        with (
            patch.object(store_mod.sys, "platform", "linux"),
            patch.object(store_mod, "_detect_total_memory_mb", return_value=32768),
            patch.object(store_mod, "_detect_cpu_count", return_value=16),
        ):
            pragmas = store_mod._sqlite_connection_pragmas(total_memory_mb=32768, cpu_count=16)
            self.assertEqual(1073741824, pragmas["mmap_size"])

    async def test_full_vacuum_rebuilds_knowledge_label_trgm_and_drains_ro_connections(self) -> None:
        registered = {spec.fts_table for spec in _FTS_REBUILD_REGISTRY}
        self.assertEqual(
            {"memory_fts", "timeline_source_fts", "knowledge_label_trgm", "knowledge_label_cjk_fts"},
            registered,
        )

        store = MemoryStore(self.tmp_dir / "vacuum_kg_trgm.db")
        store.initialize()
        try:
            node_ids: list[str] = []
            for idx in range(20):
                nid = await store.upsert_knowledge_node(
                    node_type="topic",
                    label=f"咖啡烘焙馆{idx:02d}",
                    scope="group",
                    session_id="qq:GroupMessage:g1",
                    group_id="g1",
                )
                node_ids.append(nid)

            # Open all 3 dedicated read connections + 1 pooled RO connection before VACUUM.
            old_rconn, _ = store._read_connection_for_bundle()
            old_tconn, _ = store._timeline_read_connection()
            old_vconn, _ = store._vector_read_connection()
            old_pconn = store._acquire_pooled_read_conn_sync()
            store._release_pooled_read_conn_sync(old_pconn)

            # Delete the first 10 nodes so implicit rowids have a gap 1..10 that VACUUM compacts.
            with store._lock, store._conn:
                placeholders = ",".join("?" for _ in node_ids[:10])
                store._conn.execute(
                    f"DELETE FROM knowledge_nodes WHERE id IN ({placeholders})",
                    node_ids[:10],
                )

            res = await store.optimize_and_shrink(transcode_limit=0, run_full_vacuum=True)
            self.assertTrue(res["ok"])
            self.assertEqual("full_vacuum_incremental_enabled", res["vacuum_mode"])

            # All pre-VACUUM read connections must have been closed cleanly.
            for stale_conn in (old_rconn, old_tconn, old_vconn, old_pconn):
                with self.assertRaises(sqlite3.ProgrammingError):
                    stale_conn.execute("SELECT 1")

            # Also verify that when VACUUM shifts implicit rowids (older SQLite build) OR
            # knowledge_label_trgm has shifted rowids, _FTS_REBUILD_REGISTRY rebuilds it cleanly.
            with store._lock, store._conn:
                store._conn.execute("DELETE FROM knowledge_label_trgm")
                store._conn.execute(
                    "INSERT INTO knowledge_label_trgm(rowid, node_id, label) "
                    "SELECT rowid + 500, id, label FROM knowledge_nodes"
                )
                store._conn.execute("DELETE FROM knowledge_label_cjk_fts")
                store._conn.execute(
                    "INSERT INTO knowledge_label_cjk_fts(rowid, node_id, search_text) "
                    "SELECT rowid + 500, id, label FROM knowledge_nodes"
                )
            self.assertTrue(store._knowledge_trgm_is_misaligned_sync())
            self.assertTrue(store._knowledge_cjk_fts_is_misaligned_sync())
            res_shifted = await store.optimize_and_shrink(transcode_limit=0, run_full_vacuum=True)
            self.assertTrue(res_shifted["ok"])
            self.assertIn("knowledge_label_trgm", res_shifted["fts_rebuilt"])
            self.assertFalse(store._knowledge_trgm_is_misaligned_sync())
            self.assertIn("knowledge_label_cjk_fts", res_shifted["fts_rebuilt"])
            self.assertFalse(store._knowledge_cjk_fts_is_misaligned_sync())

            # Verify exact rowid/label alignment for every surviving node via fresh RO handle.
            with store._read_conn_sync() as rconn:
                for idx in range(10, 20):
                    label = f"咖啡烘焙馆{idx:02d}"
                    rows = rconn.execute(
                        """
                        SELECT n.id, n.label
                        FROM knowledge_nodes n
                        WHERE n.rowid IN (
                            SELECT rowid FROM knowledge_label_trgm WHERE knowledge_label_trgm MATCH ?
                        )
                        """,
                        (f'"{label}"',),
                    ).fetchall()
                    self.assertEqual([(node_ids[idx], label)], [(r["id"], r["label"]) for r in rows])

            # Deleting all remaining nodes must fire AFTER DELETE trigger cleanly without FTS errors.
            with store._lock, store._conn:
                store._conn.execute("DELETE FROM knowledge_nodes")
                trgm_left = store._conn.execute("SELECT COUNT(*) FROM knowledge_label_trgm").fetchone()[0]
            self.assertEqual(0, trgm_left)
        finally:
            store.close()

    async def test_startup_auto_heals_misaligned_knowledge_label_trgm(self) -> None:
        db_path = self.tmp_dir / "misaligned_trgm.db"
        store = MemoryStore(db_path)
        store.initialize()
        try:
            n1 = await store.upsert_knowledge_node(node_type="topic", label="焦糖玛奇朵")
            n2 = await store.upsert_knowledge_node(node_type="topic", label="抹茶拿铁")
            # Intentionally corrupt rowid mapping while keeping row count identical (2 == 2).
            with store._lock, store._conn:
                store._conn.execute("DELETE FROM knowledge_label_trgm")
                store._conn.execute(
                    "INSERT INTO knowledge_label_trgm(rowid, node_id, label) VALUES (9991, ?, '焦糖玛奇朵'), (9992, ?, '抹茶拿铁')",
                    (n1, n2),
                )
        finally:
            store.close()

        reopened = MemoryStore(db_path)
        reopened.initialize()
        try:
            self.assertFalse(reopened._knowledge_trgm_is_misaligned_sync())
            with reopened._read_conn_sync() as rconn:
                rows = rconn.execute(
                    """
                    SELECT n.id, n.label FROM knowledge_nodes n
                    WHERE n.rowid IN (
                        SELECT rowid FROM knowledge_label_trgm WHERE knowledge_label_trgm MATCH '"抹茶拿铁"'
                    )
                    """
                ).fetchall()
            self.assertEqual([(n2, "抹茶拿铁")], [(r["id"], r["label"]) for r in rows])
        finally:
            reopened.close()

    async def test_large_db_over_256mb_downgrades_full_vacuum_to_chunked_incremental_vacuum(self) -> None:
        store = MemoryStore(self.tmp_dir / "large_guard.db")
        store.initialize()
        try:
            # Create real freelist pages so incremental_vacuum reclaims pages.
            big_payload = "x" * 16000
            with store._lock:
                with store._conn:
                    for i in range(60):
                        store._conn.execute(
                            """INSERT INTO timeline(
                                   id, event_type, session_id, scope, subject_id, object_id,
                                   content, occurred_at, created_at, summarized_at
                               ) VALUES (?, 'user_message', 's1', 'private', 'u1', 'b1', ?, ?, ?, '')""",
                            (f"tl-big-{i}", big_payload, utc_now(), utc_now()),
                        )
                    store._conn.execute("DELETE FROM timeline WHERE id LIKE 'tl-big-%'")
                store._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            freelist_before = store._conn.execute("PRAGMA freelist_count").fetchone()[0]
            self.assertGreater(freelist_before, 0)

            orig_snap = store._database_file_snapshot

            def _fake_large_snap() -> dict:
                snap = orig_snap()
                snap["db_bytes"] = LARGE_DB_FULL_VACUUM_THRESHOLD_BYTES + 100 * 1024 * 1024
                return snap

            with patch.object(store, "_database_file_snapshot", side_effect=_fake_large_snap):
                res = await store.optimize_and_shrink(
                    transcode_limit=0,
                    vacuum_pages=64,
                    run_full_vacuum=True,
                )
            self.assertTrue(res["ok"])
            self.assertTrue(res["large_db_downgraded"])
            self.assertEqual("incremental_vacuum_large_db_guard", res["vacuum_mode"])
            freelist_after = store._conn.execute("PRAGMA freelist_count").fetchone()[0]
            self.assertLess(freelist_after, freelist_before)
        finally:
            store.close()


class LockFreeBackupAndDynamicQuotaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_lock_free_backup_does_not_block_concurrent_foreground_writes(self) -> None:
        store = MemoryStore(self.tmp_dir / "hot_backup.db")
        store.initialize()
        try:
            for i in range(25):
                await store.insert_memory(_make_record(f"seed-{i}", content=f"预置备份数据 {i}"))

            check_started = threading.Event()
            release_check = threading.Event()
            orig_check = backup_mod._integrity_check_connection

            def _slow_check(conn, *, quick: bool = False):
                check_started.set()
                release_check.wait(timeout=3.0)
                return orig_check(conn, quick=quick)

            backup_result: dict = {}
            backup_errors: list[BaseException] = []

            def _run_backup() -> None:
                try:
                    backup_result["data"] = store.create_managed_backup_sync(
                        trigger="manual",
                        note="lock-free-test",
                    )
                except BaseException as exc:
                    backup_errors.append(exc)

            with patch.object(backup_mod, "_integrity_check_connection", side_effect=_slow_check):
                worker = threading.Thread(target=_run_backup, daemon=True)
                worker.start()
                self.assertTrue(check_started.wait(timeout=3.0), "backup integrity phase should start")

                # While backup is busy in integrity check (holding NO store._lock!),
                # fire 15 foreground writes and assert every single write completes fast (< 150ms).
                write_latencies_ms: list[float] = []
                for idx in range(15):
                    t0 = time.perf_counter()
                    await store.add_timeline_event(
                        event_type="user_message",
                        session_id="qq:FriendMessage:u1",
                        scope="private",
                        subject_id="u1",
                        object_id="b1",
                        content=f"热备期间并发写入 {idx}",
                        metadata={},
                    )
                    write_latencies_ms.append((time.perf_counter() - t0) * 1000.0)

                release_check.set()
                worker.join(timeout=5.0)

            self.assertEqual([], backup_errors)
            self.assertEqual("ok", backup_result["data"]["integrity_status"])
            self.assertEqual("quick_check", backup_result["data"]["integrity_mode"])
            self.assertLess(max(write_latencies_ms), 150.0, f"writes stalled during backup: {write_latencies_ms}")

            verified = await store.verify_managed_backup_async(backup_result["data"]["id"])
            self.assertTrue(verified["ok"])
            self.assertTrue(verified["sha256_match"])
        finally:
            store.close()

    def test_daily_quick_check_vs_weekly_full_integrity_check(self) -> None:
        db_path = self.tmp_dir / "check_modes.db"
        store = MemoryStore(db_path)
        store.initialize()
        try:
            seen_modes: list[bool] = []
            orig_check = backup_mod._integrity_check_connection

            def _spy_check(conn, *, quick: bool = False):
                seen_modes.append(bool(quick))
                return orig_check(conn, quick=quick)

            sunday = datetime(2026, 6, 7, 4, 0, 0, tzinfo=timezone.utc)   # weekday == 6 (Sunday)
            monday = datetime(2026, 6, 8, 4, 0, 0, tzinfo=timezone.utc)   # weekday == 0 (Monday)
            next_mon = datetime(2026, 6, 16, 4, 0, 0, tzinfo=timezone.utc)  # >7 days after Sunday

            with patch.object(backup_mod, "_integrity_check_connection", side_effect=_spy_check):
                # Sunday daily_auto -> full integrity_check (quick=False)
                r_sun = store.backup_manager.create_backup(
                    source_db_path=db_path, trigger="daily_auto", now=sunday
                )
                # Monday daily_auto (1 day after full check) -> quick_check (quick=True)
                r_mon = store.backup_manager.create_backup(
                    source_db_path=db_path, trigger="daily_auto", now=monday
                )
                # >7 days later daily_auto -> full integrity_check again (quick=False)
                r_week = store.backup_manager.create_backup(
                    source_db_path=db_path, trigger="daily_auto", now=next_mon
                )
                # pre_migration -> always full integrity_check (quick=False)
                r_mig = store.backup_manager.create_backup(
                    source_db_path=db_path, trigger="pre_migration", now=next_mon + timedelta(hours=1)
                )

            self.assertEqual([False, True, False, False], seen_modes)
            self.assertEqual("integrity_check", r_sun["integrity_mode"])
            self.assertEqual("quick_check", r_mon["integrity_mode"])
            self.assertEqual("integrity_check", r_week["integrity_mode"])
            self.assertEqual("integrity_check", r_mig["integrity_mode"])
        finally:
            store.close()

    def test_backup_cancels_on_shutdown_and_cleans_temp_file(self) -> None:
        db_path = self.tmp_dir / "cancel_backup.db"
        store = MemoryStore(db_path)
        store.initialize()
        try:
            with self.assertRaises(BackupCancelledError):
                store.backup_manager.create_backup(
                    source_db_path=db_path,
                    trigger="manual",
                    cancel_check=lambda: True,
                )
            leftovers = [
                p.name
                for p in store.backup_manager.backups_dir.iterdir()
                if p.name.endswith(".tmp") or p.name.endswith("-wal") or p.name.endswith("-shm")
            ]
            self.assertEqual([], leftovers)
        finally:
            store.close()

    def test_dynamic_backup_quota_floor_preserves_three_snapshots_for_over_512mb_db(self) -> None:
        db_651mb = int(651.2 * 1024 * 1024)
        eff_mb = compute_effective_max_total_mb(DEFAULT_MAX_TOTAL_MB, db_size_bytes=db_651mb)
        self.assertGreaterEqual(eff_mb, int(651.2 * DEFAULT_MIN_KEEP_COPIES * 1.15))

        mgr = BackupManager(self.tmp_dir / "large_quota_backups", db_stem="memory_companion")
        mgr._ensure_dir()
        base = datetime(2026, 7, 10, 12, 0, 0, tzinfo=timezone.utc)
        fake_size = 600 * 1024 * 1024  # 600 MiB > 512 MiB default quota!

        # Seed 3 verified snapshots whose recorded size is 600 MiB each (total 1800 MiB).
        entries: dict[str, dict] = {}
        ids: list[str] = []
        for idx in range(3):
            dt = base - timedelta(days=2 - idx)
            bid = f"memory_companion.daily_auto.{dt.strftime('%Y%m%dT%H%M%S000000Z')}.{idx:04x}.db"
            (mgr.backups_dir / bid).write_bytes(b"placeholder")
            entries[bid] = {
                "id": bid,
                "filename": bid,
                "trigger": "daily_auto",
                "created_at": dt.isoformat(),
                "size_bytes": fake_size,
                "integrity_status": "ok",
                "integrity_mode": "quick_check",
                "pinned": False,
            }
            ids.append(bid)

        # Under default max_total_mb=512, dynamic floor = ceil(600 * 3 * 1.15) = 2070 MiB -> keeps all 3!
        report3 = mgr._prune_locked(
            entries,
            max_total_mb=DEFAULT_MAX_TOTAL_MB,
            retention_days=7,
            db_size_bytes=fake_size,
            now=base,
            protect_ids={ids[-1]},
        )
        self.assertEqual(0, report3["pruned_count"])
        self.assertEqual(3, len(entries))

        # Add a 4th 600 MiB snapshot (total 2400 MiB > 2070 MiB floor) -> prunes ONLY oldest 1, keeping 3!
        dt4 = base + timedelta(hours=1)
        bid4 = f"memory_companion.daily_auto.{dt4.strftime('%Y%m%dT%H%M%S000000Z')}.0004.db"
        (mgr.backups_dir / bid4).write_bytes(b"placeholder")
        entries[bid4] = {
            "id": bid4,
            "filename": bid4,
            "trigger": "daily_auto",
            "created_at": dt4.isoformat(),
            "size_bytes": fake_size,
            "integrity_status": "ok",
            "integrity_mode": "quick_check",
            "pinned": False,
        }
        report4 = mgr._prune_locked(
            entries,
            max_total_mb=DEFAULT_MAX_TOTAL_MB,
            retention_days=7,
            db_size_bytes=fake_size,
            now=dt4,
            protect_ids={bid4},
        )
        self.assertEqual([ids[0]], report4["pruned_ids"])
        self.assertEqual(3, len(entries))


class ShutdownBarrierAndWindowsHandleHygieneTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_ast_zero_bare_to_thread_bypass_in_store_and_summary_batches(self) -> None:
        allowed_by_file: dict[str, set[str]] = {
            "core/store.py": {"_run_sync", "aclose"},
            "core/summary_batches.py": {"_run_sync"},
        }
        storage_dir = ROOT / "core" / "storage"
        if storage_dir.is_dir():
            for path in sorted(storage_dir.glob("*.py")):
                rel = path.relative_to(ROOT).as_posix()
                allowed_by_file[rel] = {"_run_sync", "aclose"} if rel == "core/storage/connection.py" else set()
        for rel_path, allowed in allowed_by_file.items():
            src = (ROOT / rel_path).read_text(encoding="utf-8")
            tree = ast.parse(src)
            bypasses: list[tuple[int, str]] = []

            class _Visitor(ast.NodeVisitor):
                def __init__(self) -> None:
                    self.stack: list[str] = []

                def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                    self.stack.append(node.name)
                    self.generic_visit(node)
                    self.stack.pop()

                def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                    self.stack.append(node.name)
                    self.generic_visit(node)
                    self.stack.pop()

                def visit_Call(self, node: ast.Call) -> None:
                    if isinstance(node.func, ast.Attribute) and node.func.attr == "to_thread":
                        owner = self.stack[-1] if self.stack else "<module>"
                        if owner not in allowed:
                            bypasses.append((node.lineno, owner))
                    self.generic_visit(node)

            _Visitor().visit(tree)
            self.assertEqual([], bypasses, f"Found bare asyncio.to_thread bypasses in {rel_path}: {bypasses}")

    async def test_concurrent_16_threads_close_zero_winerror32_and_zero_wal_shm(self) -> None:
        db_path = self.tmp_dir / "concurrent_shutdown.db"
        store = MemoryStore(db_path)
        store.initialize()
        for i in range(10):
            await store.insert_memory(_make_record(f"cs-{i}", content=f"并发关停测试 {i}"))
        # Touch all 3 dedicated read connections so they are live before close().
        store._read_connection_for_bundle()
        store._timeline_read_connection()
        store._vector_read_connection()

        stop_flag = threading.Event()
        started_count = 0
        started_lock = threading.Lock()
        all_started = threading.Event()

        def _worker(idx: int) -> None:
            nonlocal started_count
            with started_lock:
                started_count += 1
                if started_count >= 16:
                    all_started.set()
            seq = 0
            while not stop_flag.is_set():
                seq += 1
                try:
                    if idx % 4 == 0:
                        store._guard_operation_sync(
                            store._add_timeline_event_sync,
                            "user_message",
                            f"s-{idx}",
                            "private",
                            f"u-{idx}",
                            "b1",
                            f"并发写入 {idx}-{seq}",
                            {},
                            "",
                            "",
                        )
                    else:
                        store._guard_operation_sync(store._stats_sync)
                except (sqlite3.OperationalError, sqlite3.ProgrammingError):
                    break

        threads = [threading.Thread(target=_worker, args=(i,), daemon=True) for i in range(16)]
        for t in threads:
            t.start()
        self.assertTrue(all_started.wait(timeout=3.0))
        time.sleep(0.05)

        store.close()
        stop_flag.set()
        for t in threads:
            t.join(timeout=5.0)

        state = store.shutdown_state()
        self.assertTrue(state["main_conn_closed"])
        self.assertTrue(state["read_conn_closed"])
        self.assertTrue(state["read_pool_closed"])
        self.assertEqual(0, state["read_pool_checked_out"])
        self.assertTrue(state["timeline_read_conn_closed"])
        self.assertTrue(state["vector_read_conn_closed"])
        self.assertEqual(0, state["tracked_ops"])

        # WAL & SHM must be cleanly removed after closing RO first then RW last.
        self.assertFalse(Path(f"{db_path}-wal").exists(), "-wal residue left after close()")
        self.assertFalse(Path(f"{db_path}-shm").exists(), "-shm residue left after close()")

        # Windows immediate rename must succeed with zero WinError 32.
        renamed = self.tmp_dir / "concurrent_shutdown_renamed.db"
        os.rename(db_path, renamed)
        self.assertTrue(renamed.is_file())

    def test_close_fault_isolation_and_strict_order_when_commit_raises(self) -> None:
        db_path = self.tmp_dir / "fault_close.db"
        store = MemoryStore(db_path)
        store.initialize()

        events: list[str] = []
        rconn, _ = store._read_connection_for_bundle()
        tconn, _ = store._timeline_read_connection()
        vconn, _ = store._vector_read_connection()
        pconn = store._acquire_pooled_read_conn_sync()
        store._release_pooled_read_conn_sync(pconn)

        def _bad_cb() -> None:
            events.append("cb_bad")
            raise RuntimeError("simulated consumer shutdown error")

        def _good_cb() -> None:
            events.append("cb_good")

        store.register_close_callback(_bad_cb)
        store.register_close_callback(_good_cb)

        real_conn = store._conn

        class _FailingCommitConnProxy:
            def __getattr__(self, name: str):
                return getattr(real_conn, name)

            def commit(self):
                events.append("rw_commit_fail")
                # By the time RW commit runs, all RO connections must already be closed.
                assert store._read_conn is None
                assert store._timeline_read_conn is None
                assert store._vector_read_conn is None
                assert len(store._read_pool_all) == 0
                raise sqlite3.OperationalError("simulated disk I/O error on commit")

            def close(self):
                events.append("rw_close")
                return real_conn.close()

        store._conn = _FailingCommitConnProxy()  # type: ignore[assignment]
        store.close()

        self.assertEqual(["cb_bad", "cb_good", "rw_commit_fail", "rw_close"], events)
        self.assertTrue(store._closed)
        for stale in (rconn, tconn, vconn, pconn, real_conn):
            with self.assertRaises(sqlite3.ProgrammingError):
                stale.execute("SELECT 1")

        # File must be completely unlocked on Windows.
        renamed = self.tmp_dir / "fault_close_renamed.db"
        os.rename(db_path, renamed)
        self.assertTrue(renamed.is_file())


class P1MaintenanceSqlIndexRecoverySynchronousTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_compat_profile_initialize_preserves_synchronous_full(self) -> None:
        hw = detect_host_hardware(host_memory_mb=16384, cpu_count=8, is_32bit=False)
        plan_compat = resolve_performance_plan({"performance": {"profile": "compat"}}, hardware=hw)
        self.assertEqual("FULL", plan_compat.sqlite_synchronous)

        store = MemoryStore(self.tmp_dir / "compat_sync.db", performance_plan=plan_compat)
        store.initialize()
        try:
            # PRAGMA synchronous: 0=OFF, 1=NORMAL, 2=FULL
            self.assertEqual(2, store._conn.execute("PRAGMA synchronous").fetchone()[0])
            self.assertEqual(0, store._conn.execute("PRAGMA mmap_size").fetchone()[0])
        finally:
            store.close()

    def test_recover_connection_closes_all_dedicated_read_connections_and_pool(self) -> None:
        store = MemoryStore(self.tmp_dir / "recover_ro.db")
        store.initialize()
        try:
            old_rconn, _ = store._read_connection_for_bundle()
            old_tconn, _ = store._timeline_read_connection()
            old_vconn, _ = store._vector_read_connection()
            old_pconn = store._acquire_pooled_read_conn_sync()
            store._release_pooled_read_conn_sync(old_pconn)

            store._recover_connection_sync()

            self.assertIsNone(store._read_conn)
            self.assertIsNone(store._timeline_read_conn)
            self.assertIsNone(store._vector_read_conn)
            self.assertEqual(0, len(store._read_pool_all))
            for stale in (old_rconn, old_tconn, old_vconn, old_pconn):
                with self.assertRaises(sqlite3.ProgrammingError):
                    stale.execute("SELECT 1")
        finally:
            store.close()

    async def test_list_active_open_loops_uses_read_connection_without_write_lock(self) -> None:
        store = MemoryStore(self.tmp_dir / "open_loops_ro.db")
        store.initialize()
        try:
            rec = _make_record("loop-1", content="周末约好一起去看电影")
            rec.metadata["open_loops"] = [{"topic": "周末看电影", "status": "open"}]
            rec.metadata["open_loop_weight"] = 0.8
            await store.insert_memory(rec)

            lock_held = threading.Event()
            release_lock = threading.Event()

            def _hold_write_lock() -> None:
                with store._lock:
                    lock_held.set()
                    release_lock.wait(timeout=3.0)

            holder = threading.Thread(target=_hold_write_lock, daemon=True)
            holder.start()
            self.assertTrue(lock_held.wait(timeout=2.0))
            try:
                t0 = time.perf_counter()
                loops = await asyncio.wait_for(
                    store.list_active_open_loops(
                        session_id="qq:FriendMessage:u1",
                        owner_bot_id="b1",
                        scope="private",
                        persona_id="p1",
                        limit=5,
                    ),
                    timeout=1.0,
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertLess(elapsed_ms, 500.0)
                self.assertEqual(1, len(loops))
                self.assertEqual("loop-1", loops[0]["memory_id"])
            finally:
                release_lock.set()
                holder.join(timeout=2.0)
        finally:
            store.close()

    async def test_prune_retained_rows_ro_batches_and_indexed_query_plans(self) -> None:
        store = MemoryStore(self.tmp_dir / "prune_and_indexes.db")
        store.initialize()
        try:
            old_ts = "2025-01-01T00:00:00+00:00"
            new_ts = "2026-12-01T00:00:00+00:00"
            with store._lock, store._conn:
                for i in range(620):
                    store._conn.execute(
                        """INSERT INTO timeline(
                               id, event_type, session_id, scope, subject_id, object_id,
                               content, occurred_at, created_at, summarized_at, retention_class
                           ) VALUES (?, 'user_message', 's1', 'private', 'u1', 'b1', ?, ?, ?, ?, 'standard')""",
                        (f"tl-sum-{i:04d}", f"旧已摘要 {i}", old_ts, old_ts, old_ts),
                    )
                for i in range(40):
                    store._conn.execute(
                        """INSERT INTO timeline(
                               id, event_type, session_id, scope, subject_id, object_id,
                               content, occurred_at, created_at, summarized_at, retention_class
                           ) VALUES (?, 'user_message', 's1', 'private', 'u1', 'b1', ?, ?, ?, '', 'standard')""",
                        (f"tl-unsum-{i:04d}", f"旧未摘要 {i}", old_ts, old_ts),
                    )
                for i in range(40):
                    store._conn.execute(
                        """INSERT INTO memories(
                               id, memory_type, scope, platform, session_id, group_id, owner_bot_id,
                               subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                               content, validity_status, occurred_at, created_at, updated_at, source_plugin
                           ) VALUES (?, 'fact', 'private', 'qq', 's1', '', 'b1',
                                     'user', 'u1', 'U', 'bot', 'b1', 'B', ?, 'active', ?, ?, ?, 'memory_companion')""",
                        (f"m-{i:04d}", f"记忆 {i}", new_ts, new_ts, new_ts),
                    )
                for i in range(20):
                    store._conn.execute(
                        "INSERT INTO identities(id, platform, entity_kind, entity_id, display_name) VALUES (?, 'qq', 'user', ?, ?)",
                        (f"qq:user:u{i}", f"u{i}", f"用户{i}"),
                    )
                    store._conn.execute(
                        "INSERT INTO injection_logs(id, session_id, user_id, bot_id, scope, query, created_at) VALUES (?, 's1', 'u1', ?, 'private', 'q', ?)",
                        (f"log-{i}", f"bot-{i % 3}", old_ts if i < 10 else new_ts),
                    )
                    store._conn.execute(
                        "INSERT INTO review_queue(id, memory_id, reason, status, created_at, updated_at) VALUES (?, ?, 'r', 'pending', ?, ?)",
                        (f"rq-{i}", f"m-{i:04d}", new_ts, new_ts),
                    )
                    store._conn.execute(
                        "INSERT INTO cross_window_threads(id, status, from_session, to_session, topic, content, created_at, updated_at) VALUES (?, 'open', 's0', ?, 't', 'c', ?, ?)",
                        (f"cwt-{i}", f"to-{i % 4}", new_ts, new_ts),
                    )
                    store._conn.execute(
                        "INSERT INTO person_weights(bot_id, platform, user_id, weight) VALUES (?, 'qq', ?, 50)",
                        (f"b{i % 3}", f"u{i}"),
                    )
                store._conn.execute("ANALYZE")

            # Check redundant memories indexes were cleaned up.
            mem_indexes = store._table_index_names_sync("memories")
            for dropped in (
                "idx_memories_candidate",
                "idx_memories_reality",
                "idx_memories_visibility",
                "idx_memories_scope_session",
                "idx_memories_archive_ref",
                "idx_memories_created_at",
                "idx_memories_updated_at",
            ):
                self.assertNotIn(dropped, mem_indexes)

            conn = store._conn
            mt = _memory_time_sql(include_updated=False)

            # Verify EXPLAIN QUERY PLAN eliminates SCAN and TEMP B-TREE on every target query.
            plan_sum = _explain(
                conn,
                """SELECT id FROM timeline
                   WHERE summarized_at!='' AND retention_class!='historical_archive'
                     AND COALESCE(julianday(NULLIF(occurred_at, '')),julianday(NULLIF(created_at, '')),0) < julianday(?)
                   ORDER BY COALESCE(julianday(NULLIF(occurred_at, '')),julianday(NULLIF(created_at, '')),0) ASC
                   LIMIT 500""",
                ("2026-01-01T00:00:00+00:00",),
            )
            self.assertIn("idx_timeline_retention_prune", plan_sum)
            self.assertNotIn("TEMP B-TREE", plan_sum.upper())

            plan_unsum = _explain(
                conn,
                """SELECT id FROM timeline
                   WHERE summarized_at='' AND retention_class!='historical_archive'
                     AND COALESCE(NULLIF(occurred_at, ''), created_at) < ?
                   ORDER BY COALESCE(NULLIF(occurred_at, ''), created_at) ASC
                   LIMIT 500""",
                ("2026-01-01T00:00:00+00:00",),
            )
            self.assertIn("idx_timeline_unsummarized_retention_prune", plan_unsum)
            self.assertNotIn("TEMP B-TREE", plan_unsum.upper())

            plan_list = _explain(
                conn,
                f"SELECT id FROM memories WHERE is_archive_ref=0 ORDER BY {mt} DESC, created_at DESC, id DESC LIMIT 50",
            )
            self.assertIn("idx_memories_archive_time_order_nullif", plan_list)
            self.assertNotIn("TEMP B-TREE", plan_list.upper())

            plan_ident = _explain(conn, "SELECT * FROM identities WHERE entity_id=?", ("u1",))
            self.assertIn("idx_identities_entity_id", plan_ident)

            plan_logs = _explain(
                conn,
                "SELECT * FROM injection_logs WHERE bot_id=? ORDER BY created_at DESC LIMIT 20",
                ("bot-0",),
            )
            self.assertIn("idx_injection_logs_bot_created", plan_logs)
            self.assertNotIn("TEMP B-TREE", plan_logs.upper())

            plan_rq = _explain(
                conn,
                "SELECT * FROM review_queue WHERE status=? ORDER BY created_at DESC LIMIT 20",
                ("pending",),
            )
            self.assertIn("idx_review_queue_status_created", plan_rq)
            self.assertNotIn("TEMP B-TREE", plan_rq.upper())

            plan_cwt = _explain(
                conn,
                "SELECT * FROM cross_window_threads WHERE status=? AND to_session=? ORDER BY updated_at DESC LIMIT 20",
                ("open", "to-1"),
            )
            self.assertIn("idx_cross_window_threads_status_to_updated", plan_cwt)
            self.assertNotIn("TEMP B-TREE", plan_cwt.upper())

            plan_pw = _explain(conn, "SELECT * FROM person_weights WHERE user_id=?", ("u1",))
            self.assertIn("idx_person_weights_user_id", plan_pw)

            # Prune 620 summarized + 40 unsummarized timeline rows across >1 batch (<= 500 per write lock).
            pruned = await store.prune_retained_rows(
                summarized_timeline_cutoff="2026-01-01T00:00:00+00:00",
                unsummarized_timeline_cutoff="2026-01-01T00:00:00+00:00",
                injection_log_cutoff="2026-01-01T00:00:00+00:00",
                limit=1000,
            )
            self.assertEqual(660, pruned["timeline"])
            self.assertEqual(10, pruned["injection_logs"])
            self.assertEqual(0, store._conn.execute("SELECT COUNT(*) FROM timeline").fetchone()[0])
        finally:
            store.close()

    def test_livingmemory_corrupt_and_missing_table_db_releases_handle(self) -> None:
        store = MemoryStore(self.tmp_dir / "lm_store.db")
        store.initialize()
        try:
            migrator = LivingMemoryMigrator(store, self.tmp_dir, self.tmp_dir)
            corrupt_path = self.tmp_dir / "corrupt_livingmemory.db"
            corrupt_path.write_bytes(b"definitely-not-a-sqlite-file-at-all")
            inspect_res = migrator._inspect_db(corrupt_path)
            self.assertIsNotNone(inspect_res)
            self.assertTrue(inspect_res.get("error"))
            # Immediate Windows unlink succeeds with zero WinError 32.
            corrupt_path.unlink()
            self.assertFalse(corrupt_path.exists())

            missing_tbl_path = self.tmp_dir / "missing_table.db"
            conn = sqlite3.connect(str(missing_tbl_path))
            conn.execute("CREATE TABLE other (id INTEGER PRIMARY KEY)")
            conn.commit()
            conn.close()
            rows = migrator._read_rows(missing_tbl_path, "nonexistent_table", ["id"], 10)
            self.assertEqual([], rows)
            missing_tbl_path.unlink()
            self.assertFalse(missing_tbl_path.exists())
        finally:
            store.close()


class ScopedStoreGenerationAndClearAllTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_scoped_store_generation_invalidates_cross_thread_connections_and_reaps_exited_threads(self) -> None:
        db_path = self.tmp_dir / "scoped_gen.db"
        scoped = ScopedStore(db_path)
        try:
            ready = threading.Barrier(3)
            after_reset = threading.Event()
            thread_errors: list[BaseException] = []
            gen_ids_before: list[int] = []
            gen_ids_after: list[int] = []

            def _worker() -> None:
                try:
                    with scoped._connection() as c1:
                        self.assertEqual(1, c1.execute("SELECT 1").fetchone()[0])
                        gen_ids_before.append(id(c1))
                    ready.wait(timeout=3.0)
                    self.assertTrue(after_reset.wait(timeout=3.0))
                    # Must seamlessly open a fresh connection on the new generation without ProgrammingError.
                    with scoped._connection() as c2:
                        self.assertEqual(1, c2.execute("SELECT 1").fetchone()[0])
                        gen_ids_after.append(id(c2))
                except BaseException as exc:
                    thread_errors.append(exc)

            t1 = threading.Thread(target=_worker, daemon=True)
            t2 = threading.Thread(target=_worker, daemon=True)
            t1.start()
            t2.start()
            ready.wait(timeout=3.0)

            scoped.reset_connection_after_failed_initialize()
            after_reset.set()
            t1.join(timeout=3.0)
            t2.join(timeout=3.0)

            self.assertEqual([], thread_errors)
            self.assertEqual(2, len(gen_ids_after))
            self.assertTrue(set(gen_ids_before).isdisjoint(set(gen_ids_after)))

            # Short-lived threads must have their handles automatically reaped on exit.
            def _ephemeral() -> None:
                with scoped._connection() as conn:
                    conn.execute("SELECT 1").fetchone()

            ephemeral_threads = [threading.Thread(target=_ephemeral) for _ in range(8)]
            for t in ephemeral_threads:
                t.start()
            for t in ephemeral_threads:
                t.join(timeout=3.0)
            del ephemeral_threads
            gc.collect()
            self.assertLessEqual(len(scoped._connections), 2)
        finally:
            scoped.close()

        # After close, Windows rename must succeed cleanly with zero WinError 32.
        renamed = self.tmp_dir / "scoped_gen_renamed.db"
        os.rename(db_path, renamed)
        self.assertTrue(renamed.is_file())

    async def test_clear_all_memory_data_empties_all_business_and_fts_tables(self) -> None:
        store = MemoryStore(self.tmp_dir / "clear_all_complete.db")
        store.initialize()
        try:
            # Seed core + ALL 7 previously missed tables + auxiliary tables.
            await store.insert_memory(_make_record("ca-1", content="全表清零验证记忆"))
            await store.add_timeline_event(
                event_type="user_message",
                session_id="qq:FriendMessage:u1",
                scope="private",
                subject_id="u1",
                object_id="b1",
                content="全表清零验证时间线",
                metadata={},
            )
            await store.upsert_knowledge_node(node_type="topic", label="全表清零节点")
            with store._lock, store._conn:
                store._conn.execute(
                    "INSERT INTO person_weights(bot_id, platform, user_id, weight) VALUES ('b1', 'qq', 'u1', 80)"
                )
                store._conn.execute(
                    "INSERT INTO portrait_people(person_id, resolved_identity_key) VALUES ('p1', 'qq:user:u1')"
                )
                store._conn.execute(
                    "INSERT INTO portrait_scope_capabilities(person_id, source_scope, capability_summary, updated_at) "
                    "VALUES ('p1', 'private:u1', '{}', '2026-12-01T00:00:00Z')"
                )
                store._conn.execute(
                    "INSERT INTO profile_repair_operations(operation_id, rule_version, state, created_at) "
                    "VALUES ('op1', 'v1', 'done', '2026-12-01T00:00:00Z')"
                )
                store._conn.execute(
                    "INSERT INTO memory_correction_receipts(scope_ref, correction_id, request_hash, receipt) "
                    "VALUES ('private:u1', 'c1', 'h1', '{}')"
                )
                store._conn.execute(
                    "INSERT INTO vector_corpus_changes(memory_id) VALUES ('ca-1')"
                )
                # Ensure metadata/config tables we MUST preserve are populated too.
                store._conn.execute(
                    "INSERT OR IGNORE INTO external_api_keys(id, name, key_prefix, key_hash, created_at) "
                    "VALUES ('k1', 'test', 'mc_', 'hash1', '2026-12-01T00:00:00Z')"
                )

            result = await store.clear_all_memory_data()
            self.assertTrue(Path(result["backup"]).is_file())

            # Verify EVERY non-metadata business table AND all 3 FTS5 tables are at 0 rows.
            master_rows = store._conn.execute(
                "SELECT name, COALESCE(sql, '') AS sql "
                "FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            fts_shadows: set[str] = set()
            for r in master_rows:
                if "using fts5" in str(r["sql"] or "").lower():
                    for suffix in ("config", "content", "data", "docsize", "idx"):
                        fts_shadows.add(f"{r['name']}_{suffix}")

            non_empty: dict[str, int] = {}
            for r in master_rows:
                name = str(r["name"])
                if name in store.CLEAR_ALL_PRESERVED_METADATA_TABLES or name in fts_shadows:
                    continue
                cnt = int(store._conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0] or 0)
                if cnt != 0:
                    non_empty[name] = cnt
            self.assertEqual({}, non_empty, f"Tables not cleared by clear_all_memory_data: {non_empty}")

            # Verify preserved metadata tables stayed intact.
            schema_ver = store._conn.execute(
                "SELECT value FROM schema_metadata WHERE key='schema_version'"
            ).fetchone()
            self.assertIsNotNone(schema_ver)
            self.assertEqual(store.SCHEMA_VERSION, schema_ver[0])
            self.assertEqual(
                1,
                store._conn.execute("SELECT COUNT(*) FROM external_api_keys").fetchone()[0],
            )
            self.assertEqual(
                1,
                store._conn.execute("SELECT COUNT(*) FROM retrieval_revision").fetchone()[0],
            )
        finally:
            store.close()


class RedTeamStorageHardeningRegressionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_p0_11_maintenance_ro_barrier_blocks_all_readers_and_atlas(self) -> None:
        db_path = self.tmp_dir / "ro_barrier.db"
        store = MemoryStore(db_path)
        store.initialize()
        try:
            old_rconn, _ = store._read_connection_for_bundle()
            old_tconn, _ = store._timeline_read_connection()
            old_vconn, _ = store._vector_read_connection()
            old_pconn = store._acquire_pooled_read_conn_sync()
            store._release_pooled_read_conn_sync(old_pconn)

            atlas = atlas_mod.AtlasService(
                service=None,
                store=store,
                cache_path=self.tmp_dir / "atlas_barrier.db",
            )

            with store._maintenance_ro_barrier_sync():
                self.assertTrue(store._maintenance_ro_barrier)
                for stale in (old_rconn, old_tconn, old_vconn, old_pconn):
                    with self.assertRaises(sqlite3.ProgrammingError):
                        stale.execute("SELECT 1")

                with self.assertRaises(sqlite3.OperationalError):
                    store._ensure_read_connection()
                with self.assertRaises(sqlite3.OperationalError):
                    store._ensure_timeline_read_connection()
                with self.assertRaises(sqlite3.OperationalError):
                    store._ensure_vector_read_connection()
                with self.assertRaises(sqlite3.OperationalError):
                    store._acquire_pooled_read_conn_sync()
                with self.assertRaises(sqlite3.OperationalError):
                    with store._read_conn_sync():
                        pass
                with self.assertRaises(sqlite3.OperationalError):
                    atlas._open_ro_conn()

                self.assertIsNone(store._read_conn)
                self.assertIsNone(store._timeline_read_conn)
                self.assertIsNone(store._vector_read_conn)
                self.assertEqual(0, len(store._read_pool_all))

            self.assertFalse(store._maintenance_ro_barrier)
            with store._read_conn_sync() as fresh:
                self.assertEqual(1, fresh.execute("SELECT 1").fetchone()[0])
            fresh_rconn, _ = store._read_connection_for_bundle()
            self.assertEqual(1, fresh_rconn.execute("SELECT 1").fetchone()[0])
        finally:
            store.close()

    async def test_p0_11_fts_rebuild_failure_sets_flag_and_startup_self_heals(self) -> None:
        db_path = self.tmp_dir / "fts_fail_recover.db"
        store = MemoryStore(db_path)
        store.initialize()
        try:
            await store.insert_memory(_make_record("m-fts-1", content="蓝山咖啡手冲笔记"))
            nid = await store.upsert_knowledge_node(node_type="topic", label="蓝山手冲馆")
            # Force knowledge_label_trgm misalignment so optimize_and_shrink attempts rebuild.
            with store._lock, store._conn:
                store._conn.execute("DELETE FROM knowledge_label_trgm")
                store._conn.execute(
                    "INSERT INTO knowledge_label_trgm(rowid, node_id, label) VALUES (8888, ?, '蓝山手冲馆')",
                    (nid,),
                )
            self.assertTrue(store._knowledge_trgm_is_misaligned_sync())

            with patch.object(
                store,
                "_rebuild_knowledge_label_trgm_sync",
                side_effect=sqlite3.OperationalError("simulated disk full during FTS rebuild"),
            ):
                res = await store.optimize_and_shrink(transcode_limit=0, run_full_vacuum=True)

            self.assertFalse(res["ok"])
            self.assertEqual("fts_rebuild_failed", res["error_code"])
            self.assertTrue(res["fts_needs_rebuild"])
            self.assertIn("knowledge_label_trgm", res["fts_rebuild_errors"])

            flag_row = store._conn.execute(
                "SELECT value FROM schema_metadata WHERE key='fts_needs_rebuild'"
            ).fetchone()
            self.assertIsNotNone(flag_row)
            self.assertEqual("1", flag_row["value"])
        finally:
            store.close()

        # Reopening the store must detect fts_needs_rebuild=1, force rebuild, and clear flag.
        reopened = MemoryStore(db_path)
        reopened.initialize()
        try:
            flag_after = reopened._conn.execute(
                "SELECT value FROM schema_metadata WHERE key='fts_needs_rebuild'"
            ).fetchone()
            self.assertIsNone(flag_after)
            self.assertFalse(reopened._knowledge_trgm_is_misaligned_sync())
            with reopened._read_conn_sync() as rconn:
                hits = rconn.execute(
                    """
                    SELECT n.id, n.label FROM knowledge_nodes n
                    WHERE n.rowid IN (
                        SELECT rowid FROM knowledge_label_trgm WHERE knowledge_label_trgm MATCH '"蓝山手冲馆"'
                    )
                    """
                ).fetchall()
            self.assertEqual([(nid, "蓝山手冲馆")], [(r["id"], r["label"]) for r in hits])
        finally:
            reopened.close()

    def test_p1_4_dedicated_read_connections_reject_while_closing(self) -> None:
        store = MemoryStore(self.tmp_dir / "closing_ro.db")
        store.initialize()
        try:
            store._close_all_read_connections_sync()
            store._closing = True
            with self.assertRaises(sqlite3.OperationalError):
                store._ensure_read_connection()
            with self.assertRaises(sqlite3.OperationalError):
                store._ensure_timeline_read_connection()
            with self.assertRaises(sqlite3.OperationalError):
                store._ensure_vector_read_connection()
            self.assertIsNone(store._read_conn)
            self.assertIsNone(store._timeline_read_conn)
            self.assertIsNone(store._vector_read_conn)
        finally:
            store._closing = False
            store.close()

    def test_p1_4_scoped_store_close_drains_inflight_and_blocks_new_ops(self) -> None:
        db_path = self.tmp_dir / "scoped_drain.db"
        scoped = ScopedStore(db_path)
        entered = threading.Event()
        release = threading.Event()
        close_done = threading.Event()
        worker_errors: list[BaseException] = []

        def _inflight_worker() -> None:
            try:
                with scoped._connection() as conn:
                    conn.execute("SELECT 1").fetchone()
                    entered.set()
                    release.wait(timeout=3.0)
            except BaseException as exc:
                worker_errors.append(exc)

        def _closer() -> None:
            scoped.close()
            close_done.set()

        t_work = threading.Thread(target=_inflight_worker, daemon=True)
        t_work.start()
        self.assertTrue(entered.wait(timeout=2.0))

        t_close = threading.Thread(target=_closer, daemon=True)
        t_close.start()
        # While _inflight_worker is inside _connection(), close() must wait rather than yanking handles.
        self.assertFalse(close_done.wait(timeout=0.12))

        # New operations arriving while closing must fail closed immediately.
        with self.assertRaises(ScopedStoreError):
            with scoped._connection():
                pass

        release.set()
        t_work.join(timeout=3.0)
        t_close.join(timeout=3.0)
        self.assertEqual([], worker_errors)
        self.assertTrue(close_done.is_set())
        self.assertEqual(0, len(scoped._connections))

        renamed = self.tmp_dir / "scoped_drain_renamed.db"
        os.rename(db_path, renamed)
        self.assertTrue(renamed.is_file())

    async def test_p1_4_service_aclose_shuts_down_shadow_rebuilder_and_atlas(self) -> None:
        from astrbot_plugin_memory_companion.core.service import MemoryCompanionService

        svc = MemoryCompanionService(
            context=None,
            config={},
            plugin_root=Path(ROOT),
            data_dir=self.tmp_dir / "svc_aclose_data",
        )
        svc.store.initialize()
        try:
            atlas = atlas_mod.AtlasService(
                service=svc,
                store=svc.store,
                cache_path=self.tmp_dir / "svc_aclose_atlas.db",
            )

            task_cancelled = False

            async def _forever() -> None:
                nonlocal task_cancelled
                try:
                    await asyncio.sleep(60.0)
                except asyncio.CancelledError:
                    task_cancelled = True
                    raise

            bg_task = asyncio.create_task(_forever())
            await asyncio.sleep(0)

            class _FakeRebuilder:
                def __init__(self) -> None:
                    self.called = False

                def shutdown(self) -> asyncio.Task:
                    self.called = True
                    bg_task.cancel()
                    return bg_task

            rebuilder = _FakeRebuilder()
            svc.__dict__["_shadow_embedding_rebuilder_instance"] = rebuilder

            await svc.aclose()

            self.assertTrue(rebuilder.called)
            self.assertTrue(bg_task.done())
            self.assertTrue(task_cancelled)
            self.assertTrue(atlas._cancel_event.is_set())
            self.assertTrue(svc.store._closed)
        finally:
            if not svc.store._closed:
                svc.store.close()

    def test_p1_4_ast_zero_bare_to_thread_bypass_in_shadow_embedding_and_external_api(self) -> None:
        allowed_by_file = {
            "core/shadow_embedding.py": {"_run_store_sync"},
            "core/external_api.py": {"_run_store_sync"},
        }
        for rel_path, allowed in allowed_by_file.items():
            src = (ROOT / rel_path).read_text(encoding="utf-8")
            tree = ast.parse(src)
            bypasses: list[tuple[int, str]] = []

            class _Visitor(ast.NodeVisitor):
                def __init__(self) -> None:
                    self.stack: list[str] = []

                def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                    self.stack.append(node.name)
                    self.generic_visit(node)
                    self.stack.pop()

                def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                    self.stack.append(node.name)
                    self.generic_visit(node)
                    self.stack.pop()

                def visit_Call(self, node: ast.Call) -> None:
                    if isinstance(node.func, ast.Attribute) and node.func.attr == "to_thread":
                        owner = self.stack[-1] if self.stack else "<module>"
                        if owner not in allowed:
                            bypasses.append((node.lineno, owner))
                    self.generic_visit(node)

            _Visitor().visit(tree)
            self.assertEqual([], bypasses, f"Found bare asyncio.to_thread bypasses in {rel_path}: {bypasses}")

    async def test_p1_10_store_backup_atomic_delete_journal_and_cancel_cleanup(self) -> None:
        db_path = self.tmp_dir / "store_backup.db"
        store = MemoryStore(db_path)
        store.initialize()
        try:
            await store.insert_memory(_make_record("bk-1", content="原子备份验证记录"))

            with self.assertRaises(BackupCancelledError):
                store.backup(suffix=".cancelled", cancel_check=lambda: True)
            cancelled_leftovers = [
                p.name for p in self.tmp_dir.iterdir()
                if ".tmp." in p.name or ".cancelled" in p.name
            ]
            self.assertEqual([], cancelled_leftovers)

            target = store.backup(suffix=".ok")
            self.assertTrue(target.is_file())
            self.assertFalse(Path(f"{target}-wal").exists())
            self.assertFalse(Path(f"{target}-shm").exists())
            tmp_leftovers = [p.name for p in self.tmp_dir.iterdir() if ".tmp." in p.name]
            self.assertEqual([], tmp_leftovers)

            # Backup file must be in DELETE journal mode and readable via immutable=1.
            check_conn = sqlite3.connect(
                f"{target.resolve().as_uri()}?mode=ro&immutable=1",
                uri=True,
            )
            try:
                jmode = str(check_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                self.assertEqual("delete", jmode)
                cnt = check_conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE id='bk-1'"
                ).fetchone()[0]
                self.assertEqual(1, cnt)
            finally:
                check_conn.close()
        finally:
            store.close()

    def test_p1_10_verify_backup_releases_lock_during_integrity_check(self) -> None:
        db_path = self.tmp_dir / "verify_lockfree.db"
        store = MemoryStore(db_path)
        store.initialize()
        try:
            created = store.backup_manager.create_backup(
                source_db_path=db_path,
                trigger="manual",
                note="verify-lockfree",
            )
            bid = created["id"]

            entered = threading.Event()
            release = threading.Event()
            orig_check = backup_mod._integrity_check_file

            def _slow_integrity_file(path: Path):
                entered.set()
                release.wait(timeout=3.0)
                return orig_check(path)

            verify_out: dict = {}
            verify_err: list[BaseException] = []

            def _run_verify() -> None:
                try:
                    verify_out["res"] = store.backup_manager.verify_backup(bid)
                except BaseException as exc:
                    verify_err.append(exc)

            with patch.object(backup_mod, "_integrity_check_file", side_effect=_slow_integrity_file):
                worker = threading.Thread(target=_run_verify, daemon=True)
                worker.start()
                self.assertTrue(entered.wait(timeout=3.0))

                # While verify_backup is busy inside _integrity_check_file, BackupManager._lock MUST be free!
                t0 = time.perf_counter()
                listing = store.backup_manager.list_backups()
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertLess(elapsed_ms, 300.0, f"list_backups blocked on verify_backup: {elapsed_ms}ms")
                self.assertGreaterEqual(len(listing["backups"]), 1)

                release.set()
                worker.join(timeout=5.0)

            self.assertEqual([], verify_err)
            self.assertTrue(verify_out["res"]["ok"])
            self.assertTrue(verify_out["res"]["sha256_match"])
        finally:
            store.close()

    async def test_p1_10_wal_checkpoint_skips_truncate_when_passive_busy(self) -> None:
        db_path = self.tmp_dir / "wal_ckpt.db"
        store = MemoryStore(db_path)
        store.initialize()
        try:
            await store.insert_memory(_make_record("wal-1", content="WAL 初始数据"))

            # Hold a read transaction open on a separate RO connection so PASSIVE checkpoint reports busy=1.
            ro_holder = sqlite3.connect(
                f"{db_path.resolve().as_uri()}?mode=ro",
                uri=True,
                isolation_level=None,
            )
            try:
                ro_holder.execute("BEGIN")
                ro_holder.execute("SELECT COUNT(*) FROM memories").fetchone()
                # Write new WAL frames while the RO reader holds the older snapshot.
                await store.insert_memory(_make_record("wal-2", content="WAL 并发帧"))

                t0 = time.perf_counter()
                store._wal_checkpoint_truncate_sync(0)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                # Must not block waiting on busy_timeout for TRUNCATE while passive is busy.
                self.assertLess(elapsed_ms, 500.0)
            finally:
                try:
                    ro_holder.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                ro_holder.close()

            # Once reader releases snapshot, checkpoint completes cleanly and restores busy_timeout.
            store._wal_checkpoint_truncate_sync(0)
            self.assertGreaterEqual(
                int(store._conn.execute("PRAGMA busy_timeout").fetchone()[0]),
                1000,
            )
        finally:
            store.close()

    def test_p2_1_validate_custom_backup_dir_rejects_windows_junction(self) -> None:
        real_target = self.tmp_dir / "real_backup_target"
        real_target.mkdir()
        self.assertFalse(backup_mod._is_reparse_or_symlink(real_target))

        if os.name == "nt":
            junction = self.tmp_dir / "backup_junction"
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junction), str(real_target)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(0, proc.returncode, f"mklink /J failed: {proc.stdout} {proc.stderr}")
            try:
                self.assertTrue(backup_mod._is_reparse_or_symlink(junction))
                with self.assertRaises(ValueError):
                    backup_mod.validate_custom_backup_dir(str(junction), db_path=self.tmp_dir / "mc.db")
                with self.assertRaises(ValueError):
                    backup_mod.validate_custom_backup_dir(
                        str(junction / "nested"),
                        db_path=self.tmp_dir / "mc.db",
                    )
            finally:
                try:
                    os.rmdir(junction)
                except OSError:
                    pass
        else:
            symlink = self.tmp_dir / "backup_symlink"
            symlink.symlink_to(real_target, target_is_directory=True)
            self.assertTrue(backup_mod._is_reparse_or_symlink(symlink))
            with self.assertRaises(ValueError):
                backup_mod.validate_custom_backup_dir(str(symlink), db_path=self.tmp_dir / "mc.db")

    def test_p1_6_legacy_partial_knowledge_edges_index_upgraded_to_full_index(self) -> None:
        db_path = self.tmp_dir / "partial_idx_upgrade.db"
        store = MemoryStore(db_path)
        store.initialize()
        try:
            with store._lock, store._conn:
                store._conn.execute("DROP INDEX IF EXISTS idx_knowledge_edges_source_memory")
                store._conn.execute(
                    "CREATE INDEX idx_knowledge_edges_source_memory "
                    "ON knowledge_edges(source_memory_id) WHERE source_memory_id != ''"
                )
            before_sql = str(
                store._conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_knowledge_edges_source_memory'"
                ).fetchone()["sql"]
                or ""
            )
            self.assertIn("WHERE", before_sql.upper())
        finally:
            store.close()

        reopened = MemoryStore(db_path)
        reopened.initialize()
        try:
            after_sql = str(
                reopened._conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_knowledge_edges_source_memory'"
                ).fetchone()["sql"]
                or ""
            )
            self.assertNotIn("WHERE", after_sql.upper())
            plan = _explain(
                reopened._conn,
                "SELECT id FROM knowledge_edges WHERE source_memory_id = ?",
                ("mem-1",),
            )
            self.assertIn("idx_knowledge_edges_source_memory", plan)
            self.assertNotIn("SCAN", plan.upper())
        finally:
            reopened.close()


if __name__ == "__main__":
    unittest.main()

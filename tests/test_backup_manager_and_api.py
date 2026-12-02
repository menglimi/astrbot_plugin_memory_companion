# -*- coding: utf-8 -*-
"""Tests for automatic version/pre-migration backups, rolling retention, and /maintenance/backups API."""
from __future__ import annotations

import importlib
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package


ROOT = bootstrap_package()

if "quart" not in sys.modules:
    quart_stub = types.ModuleType("quart")
    quart_stub.jsonify = lambda payload=None, **kwargs: payload if payload is not None else kwargs
    quart_stub.request = SimpleNamespace(args={}, method="GET", headers={})
    quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = quart_stub

from astrbot_plugin_memory_companion.core import backup_manager as backup_mod
from astrbot_plugin_memory_companion.core.backup_manager import (
    MAX_RETENTION_DAYS,
    MAX_TOTAL_MB,
    MIN_RETENTION_DAYS,
    MIN_TOTAL_MB,
    BackupError,
    BackupIntegrityError,
    BackupManager,
    clamp_backup_max_total_mb,
    clamp_backup_retention_days,
    validate_custom_backup_dir,
)
from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.store import MemoryStore

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
service_module = importlib.import_module("astrbot_plugin_memory_companion.core.service")
PluginPageApi = page_api_module.PluginPageApi
MemoryCompanionService = service_module.MemoryCompanionService


class _FakeResponse:
    status_code = 200

    def __init__(self, payload) -> None:
        self.payload = payload


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


def _create_sample_sqlite_db(path: Path, *, rows: int = 40) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
    conn.executemany(
        "INSERT INTO notes(body) VALUES(?)",
        [(f"sample-record-{idx}-" + ("x" * 240),) for idx in range(rows)],
    )
    conn.commit()
    return conn


def _create_legacy_memories_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(
        """CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            memory_type TEXT NOT NULL,
            subject_kind TEXT NOT NULL DEFAULT '',
            subject_id TEXT NOT NULL DEFAULT '',
            subject_name TEXT NOT NULL DEFAULT '',
            subject_role TEXT NOT NULL DEFAULT '',
            object_kind TEXT NOT NULL DEFAULT '',
            object_id TEXT NOT NULL DEFAULT '',
            object_name TEXT NOT NULL DEFAULT '',
            object_role TEXT NOT NULL DEFAULT '',
            scope TEXT NOT NULL DEFAULT '',
            session_id TEXT NOT NULL DEFAULT '',
            platform TEXT NOT NULL DEFAULT '',
            message_id TEXT NOT NULL DEFAULT '',
            group_id TEXT NOT NULL DEFAULT '',
            visibility TEXT NOT NULL DEFAULT '',
            sayability TEXT NOT NULL DEFAULT '',
            reality_level TEXT NOT NULL DEFAULT '',
            lifecycle TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL DEFAULT '',
            evidence TEXT NOT NULL DEFAULT '',
            confidence REAL NOT NULL DEFAULT 0.5,
            importance REAL NOT NULL DEFAULT 0.3,
            review_status TEXT NOT NULL DEFAULT 'auto',
            tags TEXT NOT NULL DEFAULT '[]',
            metadata TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            occurred_at TEXT NOT NULL DEFAULT '',
            last_accessed_at TEXT NOT NULL DEFAULT '',
            access_count INTEGER NOT NULL DEFAULT 0,
            source_plugin TEXT NOT NULL DEFAULT '',
            import_batch_id TEXT NOT NULL DEFAULT '',
            content_fingerprint TEXT NOT NULL DEFAULT '',
            merged_count INTEGER NOT NULL DEFAULT 1,
            supersedes_id TEXT NOT NULL DEFAULT ''
        )"""
    )
    conn.execute(
        """INSERT INTO memories(
            id, memory_type, subject_kind, subject_id, object_kind, object_id,
            scope, session_id, platform, visibility, sayability, reality_level,
            lifecycle, content, metadata
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            "legacy-1",
            "stable_fact",
            "user",
            "u-test",
            "bot",
            "b-test",
            "private",
            "qq:FriendMessage:u-test",
            "qq",
            "private_pair",
            "direct",
            "real_user_fact",
            "stable_memory",
            "升级前的旧记忆内容",
            "{}",
        ),
    )
    conn.commit()
    conn.close()


class BackupManagerCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name)
        self.db_path = self.root / "memory_companion.db"
        self.conn = _create_sample_sqlite_db(self.db_path)
        self.addCleanup(self.conn.close)
        self.manager = BackupManager(self.root / "backups", db_stem="memory_companion")

    def test_create_list_verify_delete_consistent_snapshot(self) -> None:
        t1 = datetime(2026, 5, 1, 8, 0, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 5, 1, 9, 0, 0, tzinfo=timezone.utc)

        first = self.manager.create_backup(
            self.conn,
            trigger="version_upgrade",
            plugin_version="2.6.10",
            schema_version="2",
            note="plugin 2.6.9 -> 2.6.10",
            now=t1,
        )
        # Add another uncommitted row before taking the second snapshot to ensure commit + consistency.
        self.conn.execute("INSERT INTO notes(body) VALUES(?)", ("uncommitted-row-check",))
        second = self.manager.create_backup(
            self.conn,
            trigger="manual",
            plugin_version="2.6.10",
            schema_version="2",
            note="手动一致性快照",
            now=t2,
        )

        self.assertEqual("ok", first["integrity_status"])
        self.assertEqual("ok", second["integrity_status"])
        self.assertTrue(Path(first["path"]).is_file())
        self.assertTrue(Path(second["path"]).is_file())
        self.assertEqual(self.root / "backups", Path(second["path"]).parent)

        # Verify snapshot database contains the committed row.
        snap_conn = sqlite3.connect(second["path"])
        try:
            count = snap_conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
            self.assertEqual(41, count)
        finally:
            snap_conn.close()

        listing = self.manager.list_backups(
            max_total_mb=512,
            retention_days=7,
            daily_enabled=True,
            plugin_version="2.6.10",
            last_backup_plugin_version="2.6.10",
        )
        backups = listing["backups"]
        self.assertEqual(2, len(backups))
        # Reverse-chronological: newest first.
        self.assertEqual(second["id"], backups[0]["id"])
        self.assertEqual(first["id"], backups[1]["id"])
        self.assertEqual(2, listing["summary"]["total_count"])
        self.assertGreater(listing["summary"]["total_bytes"], 0)

        verified = self.manager.verify_backup(second["id"])
        self.assertTrue(verified["ok"])
        self.assertEqual("ok", verified["integrity_status"])
        self.assertTrue(verified["sha256_match"])

        deleted = self.manager.delete_backup(first["id"])
        self.assertTrue(deleted["ok"])
        self.assertGreater(deleted["freed_bytes"], 0)
        self.assertFalse(Path(first["path"]).exists())
        self.assertEqual(1, len(self.manager.list_backups()["backups"]))

    def test_create_backup_fails_closed_on_integrity_failure(self) -> None:
        with patch.object(
            backup_mod,
            "_integrity_check_connection",
            return_value=(False, "row 1 missing from index"),
        ):
            with self.assertRaises(BackupIntegrityError):
                self.manager.create_backup(
                    self.conn,
                    trigger="pre_migration",
                    plugin_version="2.6.10",
                )
        if self.manager.backups_dir.exists():
            leftovers = [p.name for p in self.manager.backups_dir.iterdir()]
            self.assertEqual([], leftovers)

    def test_verify_backup_detects_corruption_and_sha256_tampering(self) -> None:
        created = self.manager.create_backup(self.conn, trigger="manual")
        backup_path = Path(created["path"])

        # Case A: valid SQLite modification invalidates SHA-256 checksum.
        tamper_conn = sqlite3.connect(str(backup_path))
        try:
            tamper_conn.execute("INSERT INTO notes(body) VALUES('tampered')")
            tamper_conn.commit()
        finally:
            tamper_conn.close()
        res_tamper = self.manager.verify_backup(created["id"])
        self.assertFalse(res_tamper["ok"])
        self.assertEqual("corrupted", res_tamper["integrity_status"])
        self.assertFalse(res_tamper["sha256_match"])
        self.assertEqual("sha256_mismatch", res_tamper["integrity_detail"])

        # Case B: binary corruption fails PRAGMA integrity_check.
        backup_path.write_bytes(b"not-a-valid-sqlite-database-at-all")
        res_corrupt = self.manager.verify_backup(created["id"])
        self.assertFalse(res_corrupt["ok"])
        self.assertEqual("corrupted", res_corrupt["integrity_status"])
        listing = self.manager.list_backups()["backups"]
        self.assertEqual("corrupted", listing[0]["integrity_status"])

    def test_strict_path_traversal_and_symlink_rejection(self) -> None:
        bad_ids = [
            "",
            "..",
            "../outside.db",
            "..\\outside.db",
            "sub/nested.db",
            "sub\\nested.db",
            "bad.txt",
            "manifest.json",
            ".hidden.db",
            "evil\x00.db",
            "a..b.db",
        ]
        for bad in bad_ids:
            with self.subTest(bad_id=bad):
                with self.assertRaises(ValueError):
                    self.manager.resolve_safe_path(bad)
                with self.assertRaises(ValueError):
                    self.manager.verify_backup(bad)
                with self.assertRaises(ValueError):
                    self.manager.delete_backup(bad)

        # Symlink escape check (best-effort on Windows if developer mode / privileges unavailable).
        self.manager._ensure_dir()
        outside = self.root / "outside_secret.db"
        outside.write_bytes(b"secret")
        symlink_path = self.manager.backups_dir / "escape.manual.20260501T000000Z.abcd.db"
        try:
            symlink_path.symlink_to(outside)
        except OSError:
            return
        with self.assertRaises(ValueError):
            self.manager.resolve_safe_path(symlink_path.name)
        with self.assertRaises(ValueError):
            self.manager.delete_backup(symlink_path.name)
        self.assertTrue(outside.exists())
        listed_ids = [item["id"] for item in self.manager.list_backups()["backups"]]
        self.assertNotIn(symlink_path.name, listed_ids)

    def test_rolling_prune_retention_and_capacity_keeps_pinned_and_newest_verified(self) -> None:
        base = datetime(2026, 5, 20, 12, 0, 0, tzinfo=timezone.utc)
        b_old = self.manager.create_backup(
            self.conn, trigger="daily_auto", auto_prune=False, now=base - timedelta(days=15)
        )
        b_pinned = self.manager.create_backup(
            self.conn, trigger="manual", pinned=True, auto_prune=False, now=base - timedelta(days=10)
        )
        b_mid1 = self.manager.create_backup(
            self.conn, trigger="daily_auto", auto_prune=False, now=base - timedelta(days=3)
        )
        b_mid2 = self.manager.create_backup(
            self.conn, trigger="daily_auto", auto_prune=False, now=base - timedelta(days=2)
        )
        b_newest = self.manager.create_backup(
            self.conn, trigger="daily_auto", auto_prune=False, now=base - timedelta(days=1)
        )

        # Retention pruning: 7 days removes b_old, keeps pinned b_pinned + recent 3.
        report_ret = self.manager.prune_backups(
            max_total_mb=512, retention_days=7, now=base
        )
        self.assertIn(b_old["id"], report_ret["pruned_ids"])
        remaining_ids = {item["id"] for item in self.manager.list_backups()["backups"]}
        self.assertEqual({b_pinned["id"], b_mid1["id"], b_mid2["id"], b_newest["id"]}, remaining_ids)

        # Capacity pruning: cap smaller than a single snapshot prunes b_mid1 & b_mid2,
        # while ALWAYS preserving pinned AND the newest verified snapshot!
        report_cap = self.manager.prune_backups(
            max_total_bytes=1, retention_days=30, now=base
        )
        self.assertEqual([b_mid1["id"], b_mid2["id"]], report_cap["pruned_ids"])
        final_ids = {item["id"] for item in self.manager.list_backups()["backups"]}
        self.assertEqual({b_pinned["id"], b_newest["id"]}, final_ids)

    def test_daily_auto_backup_once_per_utc_day_and_respects_disabled(self) -> None:
        day1_morning = datetime(2026, 5, 10, 3, 0, 0, tzinfo=timezone.utc)
        day1_evening = datetime(2026, 5, 10, 22, 0, 0, tzinfo=timezone.utc)
        day2_morning = datetime(2026, 5, 11, 2, 0, 0, tzinfo=timezone.utc)

        skipped_off = self.manager.maybe_create_daily_backup(
            self.conn, enabled=False, now=day1_morning
        )
        self.assertTrue(skipped_off["skipped"])
        self.assertEqual("daily_backup_disabled", skipped_off["reason"])
        self.assertEqual(0, len(self.manager.list_backups()["backups"]))

        created_day1 = self.manager.maybe_create_daily_backup(
            self.conn, enabled=True, plugin_version="2.6.10", now=day1_morning
        )
        self.assertFalse(created_day1["skipped"])
        self.assertEqual("daily_auto", created_day1["backup"]["trigger"])

        skipped_same_day = self.manager.maybe_create_daily_backup(
            self.conn, enabled=True, plugin_version="2.6.10", now=day1_evening
        )
        self.assertTrue(skipped_same_day["skipped"])
        self.assertEqual("already_backed_up_today", skipped_same_day["reason"])
        self.assertEqual(1, len(self.manager.list_backups()["backups"]))

        created_day2 = self.manager.maybe_create_daily_backup(
            self.conn, enabled=True, plugin_version="2.6.10", now=day2_morning
        )
        self.assertFalse(created_day2["skipped"])
        self.assertEqual(2, len(self.manager.list_backups()["backups"]))

    def test_validate_custom_backup_dir_rejects_unsafe_paths_and_accepts_valid_dir(self) -> None:
        # Empty / None -> None (default backups/ dir).
        self.assertIsNone(validate_custom_backup_dir(""))
        self.assertIsNone(validate_custom_backup_dir("   "))
        self.assertIsNone(validate_custom_backup_dir(None))

        # Relative, traversal, control chars, UNC/device, drive/FS roots, system critical dirs.
        unsafe_paths = [
            "relative/backups",
            ".\\local_backups",
            "D:drive_relative",
            str(self.root / "sub" / ".." / "escape"),
            str(self.root / "bad\x00dir"),
            str(self.root / "bad\ndir"),
            "\\\\server\\share\\backups",
            "//server/share/backups",
            "/",
            "/etc/mc_backups",
            "/var/mc_backups",
            "/usr/local/mc_backups",
            "/bin/mc_backups",
            "/proc/mc_backups",
            str(self.db_path.parent),  # live DB's own parent dir!
            str(self.db_path),  # existing regular file!
        ]
        if os.name == "nt":
            drive = self.root.drive or "C:"
            unsafe_paths.extend(
                [
                    f"{drive}\\",
                    f"{drive}\\Windows\\Temp\\mc_backups",
                    f"{drive}\\Program Files\\mc_backups",
                    f"{drive}\\Program Files (x86)\\mc_backups",
                    f"{drive}\\ProgramData\\mc_backups",
                ]
            )
        for bad in unsafe_paths:
            with self.subTest(bad_dir=bad):
                with self.assertRaises(ValueError):
                    validate_custom_backup_dir(bad, db_path=self.db_path, check_writable=False)

        # Non-string input rejected.
        with self.assertRaises(ValueError):
            validate_custom_backup_dir(12345, db_path=self.db_path)

        # Existing regular file rejected.
        regular_file = self.root / "not_a_dir.txt"
        regular_file.write_text("hi", encoding="utf-8")
        with self.assertRaises(ValueError):
            validate_custom_backup_dir(str(regular_file), db_path=self.db_path)

        # Valid standalone directory created & probed cleanly (no leftover probe files).
        valid_dir = self.root / "custom_disk_backups" / "mc"
        resolved = validate_custom_backup_dir(str(valid_dir), db_path=self.db_path, check_writable=True)
        self.assertEqual(valid_dir.resolve(), resolved)
        self.assertTrue(valid_dir.is_dir())
        self.assertEqual([], list(valid_dir.iterdir()))

        # Symlink target rejected (best-effort on Windows if symlink privilege unavailable).
        sym_dir = self.root / "symlink_backup_dir"
        try:
            sym_dir.symlink_to(valid_dir, target_is_directory=True)
        except OSError:
            return
        with self.assertRaises(ValueError):
            validate_custom_backup_dir(str(sym_dir), db_path=self.db_path)
        with self.assertRaises(ValueError):
            validate_custom_backup_dir(str(sym_dir / "nested"), db_path=self.db_path)

    def test_custom_backup_dir_zero_collateral_damage_on_unrelated_user_files(self) -> None:
        custom_dir = self.root / "shared_user_folder"
        custom_dir.mkdir(parents=True, exist_ok=True)
        notes = custom_dir / "notes.txt"
        important_db = custom_dir / "important.db"
        other_sqlite = custom_dir / "archive.sqlite"
        notes.write_text("do not touch my notes", encoding="utf-8")
        important_db.write_bytes(b"SQLite-user-owned-important-database-bytes")
        other_sqlite.write_bytes(b"other-sqlite-file")

        custom_mgr = BackupManager(custom_dir, db_stem="memory_companion")
        base = datetime(2026, 6, 10, 12, 0, 0, tzinfo=timezone.utc)
        old_snap = custom_mgr.create_backup(
            self.conn, trigger="daily_auto", auto_prune=False, now=base - timedelta(days=20)
        )
        mid_snap = custom_mgr.create_backup(
            self.conn, trigger="daily_auto", auto_prune=False, now=base - timedelta(days=5)
        )
        new_snap = custom_mgr.create_backup(
            self.conn, trigger="manual", auto_prune=False, now=base - timedelta(days=1)
        )

        # Aggressive retention + tiny capacity prune must ONLY remove older managed snapshots.
        report = custom_mgr.prune_backups(max_total_bytes=1, retention_days=7, now=base)
        self.assertIn(old_snap["id"], report["pruned_ids"])
        self.assertIn(mid_snap["id"], report["pruned_ids"])
        listed = custom_mgr.list_backups()["backups"]
        self.assertEqual([new_snap["id"]], [item["id"] for item in listed])

        # Arbitrary unrelated user files (including .db files!) remain 100% untouched.
        self.assertEqual("do not touch my notes", notes.read_text(encoding="utf-8"))
        self.assertEqual(b"SQLite-user-owned-important-database-bytes", important_db.read_bytes())
        self.assertEqual(b"other-sqlite-file", other_sqlite.read_bytes())

        # Direct verify/delete on unrelated .db file must be rejected.
        with self.assertRaises(ValueError):
            custom_mgr.verify_backup("important.db")
        with self.assertRaises(ValueError):
            custom_mgr.delete_backup("important.db")
        self.assertTrue(important_db.exists())


class StoreFailClosedUpgradeBackupTests(unittest.TestCase):
    def test_legacy_schema_upgrade_takes_verified_pre_migration_backup(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db_path = Path(tmp) / "memory_companion.db"
            _create_legacy_memories_db(db_path)

            store = MemoryStore(db_path, plugin_version="2.6.10")
            self.addCleanup(store.close)
            store.initialize()

            self.assertTrue(store.last_schema_backup_path)
            backup_file = Path(store.last_schema_backup_path)
            self.assertTrue(backup_file.is_file())
            self.assertEqual(db_path.parent / "backups", backup_file.parent)

            listing = store.list_backups_sync()
            self.assertEqual(1, len(listing["backups"]))
            self.assertEqual("pre_migration", listing["backups"][0]["trigger"])
            self.assertEqual("ok", listing["backups"][0]["integrity_status"])
            self.assertEqual("2.6.10", listing["summary"]["last_backup_plugin_version"])

            # Verify backup preserves legacy pre-migration schema.
            snap_conn = sqlite3.connect(str(backup_file))
            try:
                cols = {row[1] for row in snap_conn.execute("PRAGMA table_info(memories)").fetchall()}
                self.assertNotIn("canonical_key", cols)
                self.assertEqual(
                    "升级前的旧记忆内容",
                    snap_conn.execute("SELECT content FROM memories WHERE id='legacy-1'").fetchone()[0],
                )
            finally:
                snap_conn.close()

    def test_pre_migration_backup_failure_aborts_schema_mutation_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db_path = Path(tmp) / "memory_companion.db"
            _create_legacy_memories_db(db_path)

            store = MemoryStore(db_path, plugin_version="2.6.10")
            self.addCleanup(store.close)
            with patch.object(
                store.backup_manager,
                "create_backup",
                side_effect=BackupIntegrityError("simulated integrity failure"),
            ):
                with self.assertRaises(BackupIntegrityError):
                    store.initialize()

            # Confirm ZERO DDL mutations happened on the legacy database!
            cols = {row[1] for row in store._conn.execute("PRAGMA table_info(memories)").fetchall()}
            self.assertNotIn("canonical_key", cols)
            self.assertNotIn("salience", cols)
            meta_table = store._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_metadata'"
            ).fetchone()
            self.assertIsNone(meta_table)

    def test_plugin_version_change_creates_version_upgrade_backup_and_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db_path = Path(tmp) / "memory_companion.db"

            # Fresh DB on v2.6.10: no empty-DB backup, records last_backup_plugin_version.
            store1 = MemoryStore(db_path, plugin_version="2.6.10")
            store1.initialize()
            self.assertEqual("", store1.last_schema_backup_path)
            self.assertEqual("2.6.10", store1._last_backup_plugin_version_sync())
            store1.close()

            # Same version restart: no redundant backup.
            store2 = MemoryStore(db_path, plugin_version="2.6.10")
            store2.initialize()
            self.assertEqual("", store2.last_schema_backup_path)
            self.assertEqual(0, len(store2.list_backups_sync()["backups"]))
            store2.close()

            # Upgrade to v2.6.11: creates verified version_upgrade backup.
            store3 = MemoryStore(db_path, plugin_version="2.6.11")
            store3.initialize()
            self.assertTrue(store3.last_schema_backup_path)
            listing = store3.list_backups_sync()
            self.assertEqual(1, len(listing["backups"]))
            self.assertEqual("version_upgrade", listing["backups"][0]["trigger"])
            self.assertEqual("ok", listing["backups"][0]["integrity_status"])
            self.assertEqual("2.6.11", store3._last_backup_plugin_version_sync())
            store3.close()

            # Upgrade to v2.6.12 when backup fails -> fail closed, version marker untouched!
            store4 = MemoryStore(db_path, plugin_version="2.6.12")
            self.addCleanup(store4.close)
            with patch.object(
                store4.backup_manager,
                "create_backup",
                side_effect=BackupError("disk full"),
            ):
                with self.assertRaises(BackupError):
                    store4.initialize()
            self.assertEqual("2.6.11", store4._last_backup_plugin_version_sync())

    def test_wal_store_backup_verify_delete_leaves_zero_wal_shm_sidecars(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db_path = Path(tmp) / "memory_companion.db"
            store = MemoryStore(db_path, plugin_version="2.6.10")
            self.addCleanup(store.close)
            store.initialize()

            journal_mode = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual("wal", str(journal_mode).lower())

            backups_dir = db_path.parent / "backups"
            created = store.create_managed_backup_sync(trigger="manual", note="wal-check")
            backup_id = created["id"]

            def _sidecar_files() -> list[str]:
                return [
                    p.name
                    for p in backups_dir.iterdir()
                    if p.name.endswith(("-wal", "-shm", "-journal"))
                ]

            self.assertEqual([], _sidecar_files())
            # Snapshot itself must be converted to self-contained DELETE journal mode (write_version != 2).
            header = Path(created["path"]).read_bytes()[:20]
            self.assertEqual(1, header[18])
            self.assertEqual(1, header[19])

            verified = store.verify_managed_backup_sync(backup_id)
            self.assertTrue(verified["ok"])
            self.assertEqual([], _sidecar_files())

            # Even verifying an externally placed WAL-header .db file must never create -wal/-shm sidecars.
            ext_wal_path = backups_dir / "external.manual.20260501T000000Z.0001.db"
            ext_conn = sqlite3.connect(str(ext_wal_path))
            try:
                ext_conn.execute("PRAGMA journal_mode=WAL")
                ext_conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
                ext_conn.execute("INSERT INTO t VALUES (1)")
                ext_conn.commit()
            finally:
                ext_conn.close()
            for suffix in ("-wal", "-shm"):
                p = ext_wal_path.with_name(ext_wal_path.name + suffix)
                if p.exists():
                    p.unlink()

            ext_verified = store.verify_managed_backup_sync(ext_wal_path.name)
            self.assertTrue(ext_verified["ok"])
            self.assertEqual([], _sidecar_files())

            # Deleting managed backups leaves zero orphan sidecars behind.
            store.delete_managed_backup_sync(backup_id)
            store.delete_managed_backup_sync(ext_wal_path.name)
            self.assertEqual(["manifest.json"], sorted(p.name for p in backups_dir.iterdir()))

    def test_dotdot_filename_in_backups_dir_excluded_from_listing_and_rejected(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            manager = BackupManager(Path(tmp) / "backups")
            manager._ensure_dir()
            phantom = manager.backups_dir / "foo..bar.db"
            phantom.write_bytes(b"not-a-managed-backup")

            listed_ids = [item["id"] for item in manager.list_backups()["backups"]]
            self.assertNotIn("foo..bar.db", listed_ids)
            with self.assertRaises(ValueError):
                manager.verify_backup("foo..bar.db")
            with self.assertRaises(ValueError):
                manager.delete_backup("foo..bar.db")


class _SavableConfig(dict):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.save_calls = 0

    def save_config(self) -> None:
        self.save_calls += 1


class BackupApiSecurityAndFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmpdir.cleanup)
        self.data_dir = Path(self._tmpdir.name)
        self.store = MemoryStore(
            self.data_dir / "memory_companion.db",
            plugin_version="2.6.10",
            backup_max_total_mb=512,
            backup_retention_days=7,
        )
        self.store.initialize()
        self.addCleanup(self.store.close)

        self.raw_config = _SavableConfig(
            {
                "maintenance": {
                    "daily_backup_enabled": True,
                    "backup_max_total_mb": 512,
                    "backup_retention_days": 7,
                }
            }
        )
        config = ConfigView(self.raw_config)
        # Bind real MemoryCompanionService backup methods onto a lightweight host object.
        svc = SimpleNamespace(
            store=self.store,
            config=config,
            data_dir=self.data_dir,
            plugin_version="2.6.10",
        )
        for name in (
            "backup_policy",
            "list_backups",
            "create_backup",
            "verify_backup",
            "delete_backup",
            "maybe_run_daily_backup",
        ):
            setattr(svc, name, types.MethodType(getattr(MemoryCompanionService, name), svc))
        self.service = svc

        context = SimpleNamespace(
            get_config=lambda: {"dashboard": {"username": "panel_admin"}}
        )
        self.plugin = SimpleNamespace(service=self.service, context=context)
        self.api = PluginPageApi(self.plugin)

    async def _call_backups(
        self,
        payload: dict,
        *,
        username: str | None = "panel_admin",
        headers: dict | None = None,
    ):
        guarded = self.api._wrap_route("/maintenance/backups", self.api.maintenance_backups)
        fake_req = SimpleNamespace(
            args={},
            method="POST",
            headers=headers if headers is not None else {},
            get_json=AsyncMock(return_value=payload),
        )
        bound = SimpleNamespace(username=username) if username is not None else None
        with patch.object(page_api_module, "request", fake_req), patch.object(
            page_api_module, "jsonify", side_effect=_fake_jsonify
        ), patch.object(page_api_module, "astrbot_web_request", bound):
            return await guarded()

    async def test_requires_bound_dashboard_admin_and_browser_csrf(self) -> None:
        # Non-admin user rejected with 403 admin_required.
        resp_non_admin = await self._call_backups({"action": "list"}, username="guest_user")
        self.assertEqual(403, resp_non_admin.status_code)
        self.assertEqual("admin_required", resp_non_admin.payload["error"])

        # Missing bound dashboard user also fails closed inside maintenance_backups.
        resp_unbound = await self._call_backups({"action": "list"}, username=None)
        self.assertEqual(403, resp_unbound.status_code)
        self.assertEqual("admin_required", resp_unbound.payload["error"])

        # Browser Origin without CSRF token rejected with 403 csrf_required.
        resp_no_csrf = await self._call_backups(
            {"action": "list"},
            username="panel_admin",
            headers={"Origin": "http://127.0.0.1:6185"},
        )
        self.assertEqual(403, resp_no_csrf.status_code)
        self.assertEqual("csrf_required", resp_no_csrf.payload["error"])

        # Issue valid CSRF token and succeed.
        token, _ttl = self.api._issue_csrf_token()
        resp_ok = await self._call_backups(
            {"action": "list"},
            username="panel_admin",
            headers={"Origin": "http://127.0.0.1:6185", "X-CSRF-Token": token},
        )
        self.assertEqual(200, resp_ok.status_code)
        self.assertTrue(resp_ok.payload["success"])
        self.assertEqual([], resp_ok.payload["data"]["backups"])

    async def test_full_crud_and_security_validation_via_post_route(self) -> None:
        token, _ttl = self.api._issue_csrf_token()
        headers = {"Origin": "http://127.0.0.1:6185", "X-CSRF-Token": token}

        # Create manual snapshot.
        created_resp = await self._call_backups(
            {"action": "create", "note": "运维前手工备份"},
            headers=headers,
        )
        self.assertEqual(200, created_resp.status_code)
        data = created_resp.payload["data"]
        created = data["created"]
        backup_id = created["id"]
        self.assertEqual("manual", created["trigger"])
        self.assertEqual("ok", created["integrity_status"])
        # Never leak raw host filesystem path in API payload.
        self.assertNotIn("path", created)
        self.assertEqual(1, len(data["backups"]))
        self.assertNotIn("path", data["backups"][0])

        # Verify snapshot.
        verify_resp = await self._call_backups(
            {"action": "verify", "backup_id": backup_id},
            headers=headers,
        )
        self.assertEqual(200, verify_resp.status_code)
        self.assertTrue(verify_resp.payload["data"]["verification"]["ok"])

        # Reject path traversal, null-byte, unknown action, missing ID, and missing file.
        for bad_payload, expected_status in (
            ({"action": "delete", "backup_id": "../escape.db"}, 400),
            ({"action": "verify", "backup_id": "bad\x00.db"}, 400),
            ({"action": "drop_table"}, 400),
            ({"action": "delete"}, 400),
            ({"action": "verify", "backup_id": "memory_companion.manual.20260101T000000Z.0000.db"}, 404),
        ):
            with self.subTest(payload=bad_payload):
                bad_resp = await self._call_backups(bad_payload, headers=headers)
                self.assertEqual(expected_status, bad_resp.status_code)
                self.assertFalse(bad_resp.payload["success"])

        # Delete snapshot cleanly.
        delete_resp = await self._call_backups(
            {"action": "delete", "backup_id": backup_id},
            headers=headers,
        )
        self.assertEqual(200, delete_resp.status_code)
        self.assertTrue(delete_resp.payload["data"]["deleted"]["ok"])
        self.assertEqual([], delete_resp.payload["data"]["backups"])

    async def test_500_errors_and_verify_errors_never_leak_host_paths(self) -> None:
        token, _ttl = self.api._issue_csrf_token()
        headers = {"Origin": "http://127.0.0.1:6185", "X-CSRF-Token": token}
        secret_path = str(self.data_dir / "backups" / "secret.db")

        # 1) Generic BackupError carrying OS PermissionError + host path -> sanitized 500 without host path.
        with patch.object(
            self.store.backup_manager,
            "create_backup",
            side_effect=BackupError(
                f"backup snapshot failed: PermissionError: [Errno 13] Permission denied: '{secret_path}'"
            ),
        ):
            err_resp = await self._call_backups({"action": "create"}, headers=headers)
        self.assertEqual(500, err_resp.status_code)
        serialized = str(err_resp.payload)
        self.assertNotIn(str(self.data_dir), serialized)
        self.assertNotIn(self.data_dir.name, serialized)
        self.assertIn("服务端日志", err_resp.payload["error"])

        # 2) BackupIntegrityError -> specific integrity error message, still zero host paths.
        with patch.object(
            self.store.backup_manager,
            "create_backup",
            side_effect=BackupIntegrityError(f"corrupt page in {secret_path}"),
        ):
            int_resp = await self._call_backups({"action": "create"}, headers=headers)
        self.assertEqual(500, int_resp.status_code)
        self.assertEqual("备份完整性校验失败，快照未落盘", int_resp.payload["error"])
        self.assertNotIn(str(self.data_dir), str(int_resp.payload))

        # 3) verify_backup exception embedding host path -> sanitized integrity_detail with zero host path.
        created = self.store.create_managed_backup_sync(trigger="manual")
        with patch.object(
            backup_mod,
            "_integrity_check_file",
            side_effect=PermissionError(13, "Permission denied", secret_path),
        ):
            ver_resp = await self._call_backups(
                {"action": "verify", "backup_id": created["id"]},
                headers=headers,
            )
        self.assertEqual(200, ver_resp.status_code)
        verification = ver_resp.payload["data"]["verification"]
        self.assertFalse(verification["ok"])
        self.assertEqual("corrupted", verification["integrity_status"])
        self.assertNotIn(str(self.data_dir), str(ver_resp.payload))
        self.assertNotIn(self.data_dir.name, str(ver_resp.payload))

    async def test_quota_and_retention_50gb_cap_and_live_config_update(self) -> None:
        import json as _json

        # 1) Schema and clamping helpers allow up to 51200 MB (50 GB) and 365 days.
        schema = _json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        quota_schema = schema["maintenance"]["items"]["backup_max_total_mb"]
        ret_schema = schema["maintenance"]["items"]["backup_retention_days"]
        self.assertEqual(MIN_TOTAL_MB, quota_schema["min"])
        self.assertEqual(MAX_TOTAL_MB, quota_schema["max"])
        self.assertEqual(51200, MAX_TOTAL_MB)
        self.assertEqual(512, quota_schema["default"])
        self.assertEqual(MIN_RETENTION_DAYS, ret_schema["min"])
        self.assertEqual(MAX_RETENTION_DAYS, ret_schema["max"])
        self.assertEqual(365, MAX_RETENTION_DAYS)

        self.assertEqual(64, clamp_backup_max_total_mb(10))
        self.assertEqual(20480, clamp_backup_max_total_mb(20480))
        self.assertEqual(51200, clamp_backup_max_total_mb(99999))
        self.assertEqual(1, clamp_backup_retention_days(0))
        self.assertEqual(365, clamp_backup_retention_days(999))

        # 2) Backup keys are NOT blocked by UI_PROTECTED_CONFIG_KEYS.
        for key in (
            "maintenance.daily_backup_enabled",
            "maintenance.backup_max_total_mb",
            "maintenance.backup_retention_days",
        ):
            self.assertNotIn(key, page_api_module.UI_PROTECTED_CONFIG_KEYS)

        # 3) POST /config/module/update persists policy, syncs store, and reflects live in /maintenance/backups.
        token, _ttl = self.api._issue_csrf_token()
        headers = {"Origin": "http://127.0.0.1:6185", "X-CSRF-Token": token}
        confirm_val, _nonce_ttl = self.api._issue_confirmation_nonce("/config/module/update", {})
        guarded_cfg = self.api._wrap_route("/config/module/update", self.api.config_module_update)
        fake_cfg_req = SimpleNamespace(
            args={},
            method="POST",
            headers=headers,
            get_json=AsyncMock(
                return_value={
                    "module": "maintenance",
                    "values": {
                        "daily_backup_enabled": False,
                        "backup_retention_days": 30,
                        "backup_max_total_mb": 20480,
                    },
                    "confirm": confirm_val,
                }
            ),
        )
        bound = SimpleNamespace(username="panel_admin")
        with patch.object(page_api_module, "request", fake_cfg_req), patch.object(
            page_api_module, "jsonify", side_effect=_fake_jsonify
        ), patch.object(page_api_module, "astrbot_web_request", bound):
            cfg_resp = await guarded_cfg()

        self.assertEqual(200, cfg_resp.status_code)
        self.assertTrue(cfg_resp.payload["success"])
        self.assertEqual(1, self.raw_config.save_calls)
        self.assertEqual(20480, self.store._backup_max_total_mb)
        self.assertEqual(30, self.store._backup_retention_days)

        list_resp = await self._call_backups({"action": "list"}, headers=headers)
        self.assertEqual(200, list_resp.status_code)
        summary = list_resp.payload["data"]["summary"]
        self.assertEqual(20480, summary["max_total_mb"])
        self.assertEqual(51200, summary["max_total_mb_limit"])
        self.assertEqual(30, summary["retention_days"])
        self.assertEqual(365, summary["retention_days_limit"])
        self.assertFalse(summary["daily_enabled"])
        self.assertGreater(summary["db_size_bytes"], 0)

        # 4) Out-of-range values sent to /config/module/update are clamped to [64, 51200] & [1, 365].
        confirm_val2, _ = self.api._issue_confirmation_nonce("/config/module/update", {})
        fake_cfg_req2 = SimpleNamespace(
            args={},
            method="POST",
            headers=headers,
            get_json=AsyncMock(
                return_value={
                    "module": "maintenance",
                    "values": {
                        "backup_retention_days": 999,
                        "backup_max_total_mb": 999999,
                    },
                    "confirm": confirm_val2,
                }
            ),
        )
        with patch.object(page_api_module, "request", fake_cfg_req2), patch.object(
            page_api_module, "jsonify", side_effect=_fake_jsonify
        ), patch.object(page_api_module, "astrbot_web_request", bound):
            cfg_resp2 = await guarded_cfg()
        self.assertEqual(200, cfg_resp2.status_code)
        self.assertEqual(51200, self.raw_config["maintenance"]["backup_max_total_mb"])
        self.assertEqual(365, self.raw_config["maintenance"]["backup_retention_days"])

    async def test_live_backup_dir_hot_switch_preserves_old_snapshots_and_rejects_unsafe(self) -> None:
        token, _ttl = self.api._issue_csrf_token()
        headers = {"Origin": "http://127.0.0.1:6185", "X-CSRF-Token": token}
        bound = SimpleNamespace(username="panel_admin")
        guarded_cfg = self.api._wrap_route("/config/module/update", self.api.config_module_update)

        async def _save_maintenance(values: dict):
            confirm_val, _ = self.api._issue_confirmation_nonce("/config/module/update", {})
            fake_req = SimpleNamespace(
                args={},
                method="POST",
                headers=headers,
                get_json=AsyncMock(
                    return_value={"module": "maintenance", "values": values, "confirm": confirm_val}
                ),
            )
            with patch.object(page_api_module, "request", fake_req), patch.object(
                page_api_module, "jsonify", side_effect=_fake_jsonify
            ), patch.object(page_api_module, "astrbot_web_request", bound):
                return await guarded_cfg()

        # 1) Create snapshot in default <data_dir>/backups/.
        self.assertNotIn("maintenance.backup_dir", page_api_module.UI_PROTECTED_CONFIG_KEYS)
        default_created = await self._call_backups({"action": "create", "note": "default-dir-snap"}, headers=headers)
        self.assertEqual(200, default_created.status_code)
        default_id = default_created.payload["data"]["created"]["id"]
        default_file = self.data_dir / "backups" / default_id
        self.assertTrue(default_file.is_file())
        self.assertFalse(default_created.payload["data"]["summary"]["using_custom_dir"])
        self.assertEqual("", default_created.payload["data"]["summary"]["configured_backup_dir"])
        self.assertGreater(default_created.payload["data"]["summary"]["disk_free_bytes"], 0)
        self.assertGreater(default_created.payload["data"]["summary"]["disk_total_bytes"], 0)

        # 2) Unsafe backup_dir rejected with HTTP 400 without mutating config.
        for bad_dir in ("relative/dir", "/", str(self.data_dir), str(self.data_dir / ".." / "escape")):
            with self.subTest(bad_dir=bad_dir):
                bad_resp = await _save_maintenance({"backup_dir": bad_dir})
                self.assertEqual(400, bad_resp.status_code)
                self.assertFalse(bad_resp.payload["success"])
        self.assertEqual("", self.raw_config["maintenance"].get("backup_dir", ""))

        # 3) Switch live to custom backup_dir (outside data_dir) -> no restart needed!
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as ext_tmp:
            custom_dir = Path(ext_tmp) / "mc_custom_backups"
            ok_resp = await _save_maintenance({"backup_dir": str(custom_dir)})
            self.assertEqual(200, ok_resp.status_code)
            self.assertTrue(custom_dir.is_dir())
            self.assertEqual(str(custom_dir.resolve()), self.raw_config["maintenance"]["backup_dir"])

            list_custom = await self._call_backups({"action": "list"}, headers=headers)
            summary_custom = list_custom.payload["data"]["summary"]
            self.assertTrue(summary_custom["using_custom_dir"])
            self.assertEqual(str(custom_dir.resolve()), summary_custom["configured_backup_dir"])
            self.assertGreater(summary_custom["disk_free_bytes"], 0)
            self.assertEqual([], list_custom.payload["data"]["backups"])

            # Create backup in new custom dir -> lands inside custom_dir; default snapshot untouched!
            custom_created = await self._call_backups({"action": "create", "note": "custom-dir-snap"}, headers=headers)
            self.assertEqual(200, custom_created.status_code)
            custom_id = custom_created.payload["data"]["created"]["id"]
            custom_file = custom_dir / custom_id
            self.assertTrue(custom_file.is_file())
            self.assertTrue(default_file.is_file())

            # 4) Reset back to default dir -> old default snapshot reappears, custom snapshot untouched!
            reset_resp = await _save_maintenance({"backup_dir": ""})
            self.assertEqual(200, reset_resp.status_code)
            list_back = await self._call_backups({"action": "list"}, headers=headers)
            self.assertFalse(list_back.payload["data"]["summary"]["using_custom_dir"])
            self.assertEqual("", list_back.payload["data"]["summary"]["configured_backup_dir"])
            self.assertEqual([default_id], [item["id"] for item in list_back.payload["data"]["backups"]])
            self.assertTrue(custom_file.is_file())


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""Comprehensive tests for Memory Health Clinic (core/health_clinic.py & page_api.py)."""
from __future__ import annotations

import importlib
import json
import math
import sqlite3
import struct
import sys
import tempfile
import types
import unittest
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

from astrbot_plugin_memory_companion.core.backup_manager import BackupError
from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.health_clinic import (
    EMBEDDING_REBUILD_HINT_KEY,
    HEALTH_CLINIC_PROBES,
    PROBE_EMBEDDING_FINGERPRINT_MISMATCH,
    PROBE_EMPTY_TEXT_FTS_DRIFT,
    PROBE_GHOST_PERSON_WEIGHT_ROWS,
    PROBE_LEGACY_PARTIAL_EDGE_INDEX,
    PROBE_ONEBOT_ALIAS_CONFLICT,
    _classify_embedding_row,
    apply_health_clinic_fix,
    preview_health_clinic_fix,
    preview_health_clinic_fix_sync,
    run_health_clinic_scan,
    run_health_clinic_scan_sync,
)
from astrbot_plugin_memory_companion.core.models import utc_now
from astrbot_plugin_memory_companion.core.shadow_embedding import (
    ACTIVE_FINGERPRINT_METADATA_KEY,
    build_embedding_fingerprint,
    set_active_embedding_fingerprint_sync,
)
from astrbot_plugin_memory_companion.core.store import MemoryStore, _pack_embedding_vector

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi


class _FakeResponse:
    status_code = 200

    def __init__(self, payload) -> None:
        self.payload = payload


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


def _insert_memory(
    conn: sqlite3.Connection,
    memory_id: str,
    *,
    content: str = "正常记忆正文",
    evidence: str = "",
    memory_type: str = "fact",
    subject_kind: str = "user",
    subject_id: str = "u_normal",
    platform: str = "aiocqhttp",
    owner_bot_id: str = "bot_1",
    source_plugin: str = "memory_companion",
    lifecycle: str = "active",
    validity_status: str = "active",
    metadata: dict | None = None,
    sync_fts: bool = True,
    store: MemoryStore | None = None,
) -> int:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO memories(
            id, memory_type, subject_kind, subject_id, subject_name,
            scope, session_id, platform, visibility, lifecycle, validity_status,
            content, evidence, owner_bot_id, source_plugin, metadata,
            created_at, updated_at, occurred_at
        ) VALUES(?, ?, ?, ?, ?, 'private', 's1', ?, 'private', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            memory_id,
            memory_type,
            subject_kind,
            subject_id,
            "测试用户",
            platform,
            lifecycle,
            validity_status,
            content,
            evidence,
            owner_bot_id,
            source_plugin,
            json.dumps(metadata or {}, ensure_ascii=False),
            now,
            now,
            now,
        ),
    )
    rowid = int(conn.execute("SELECT rowid FROM memories WHERE id = ?", (memory_id,)).fetchone()[0])
    if sync_fts and store is not None:
        row = conn.execute("SELECT rowid AS _fts_rowid, * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        store._upsert_memory_fts_row(row)
        store._sync_memory_person_links_in_tx_sync(row)
    return rowid


def _insert_timeline(
    conn: sqlite3.Connection,
    event_id: str,
    *,
    session_id: str,
    scope: str = "private",
    platform: str = "onebot_qq",
    bot_id: str = "bot_1",
    user_id: str = "1538054427",
    content: str = "你好呀",
    summarized_at: str = "",
    extra_meta: dict | None = None,
) -> None:
    now = utc_now()
    meta = {
        "platform": platform,
        "bot_id": bot_id,
        "persona_id": "default",
        "user_id": user_id,
    }
    if extra_meta:
        meta.update(extra_meta)
    conn.execute(
        """
        INSERT INTO timeline(
            id, event_type, session_id, scope, subject_id, object_id,
            content, metadata, occurred_at, created_at, summarized_at, bot_id
        ) VALUES(?, 'user_message', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_id,
            session_id,
            scope,
            user_id,
            user_id,
            content,
            json.dumps(meta, ensure_ascii=False),
            now,
            now,
            summarized_at,
            bot_id,
        ),
    )


def _probe_by_id(scan: dict, probe_id: str) -> dict:
    for item in scan["probes"]:
        if item["probe_id"] == probe_id:
            return item
    raise AssertionError(f"missing probe {probe_id}")


class HealthClinicCoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.db_path = self.data_dir / "memory_companion.db"
        self.store = MemoryStore(self.db_path)
        self.store.initialize()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _service_stub(self, config_raw: dict | None = None) -> SimpleNamespace:
        store = self.store
        config = ConfigView(config_raw or {})

        async def _create_backup(*, trigger: str = "manual", note: str = "", pinned: bool = False):
            created = store.create_managed_backup_sync(
                trigger=trigger,
                note=note,
                pinned=pinned,
                auto_prune=True,
            )
            created.pop("path", None)
            return created

        return SimpleNamespace(
            store=store,
            config=config,
            data_dir=self.data_dir,
            create_backup=_create_backup,
            _embedding_cache={"k1": [1.0, 0.0]},
        )

    async def test_clean_database_reports_6_of_6_healthy(self) -> None:
        scan = await run_health_clinic_scan(self.store)
        self.assertTrue(scan["ok"])
        self.assertEqual("healthy", scan["overall_status"])
        self.assertEqual(len(HEALTH_CLINIC_PROBES), scan["total_probes"])
        self.assertEqual(len(HEALTH_CLINIC_PROBES), scan["healthy_count"])
        self.assertEqual(0, scan["issue_count"])
        self.assertEqual(0, scan["total_affected"])
        self.assertEqual(list(HEALTH_CLINIC_PROBES), [p["probe_id"] for p in scan["probes"]])
        for probe in scan["probes"]:
            self.assertTrue(probe["healthy"])
            self.assertEqual("ok", probe["severity"])
            self.assertEqual(0, probe["affected_count"])
            self.assertEqual([], probe["sample_items"])
            self.assertFalse(probe["fixable"])
            self.assertTrue(probe["title_zh"])
            self.assertTrue(probe["summary_zh"])

        # Add clean healthy business records across all 5 domains -> still 5/5 healthy.
        with self.store._lock:
            _insert_memory(
                self.store._conn,
                "m_healthy_1",
                content="她喜欢晚上喝热可可",
                subject_id="u_real",
                platform="aiocqhttp",
                owner_bot_id="bot_1",
                store=self.store,
            )
            _insert_timeline(
                self.store._conn,
                "tl_clean_1",
                session_id="onebot_qq:FriendMessage:1001",
                platform="onebot_qq",
            )
            _insert_timeline(
                self.store._conn,
                "tl_clean_2",
                session_id="onebot_qq:FriendMessage:1001",
                platform="onebot_qq",
            )
            vec_blob = _pack_embedding_vector([0.6, 0.8, 0.0, 0.0])
            now = utc_now()
            self.store._conn.execute(
                """
                INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at)
                VALUES('m_healthy_1', 'emb_a', 'h1', 4, ?, ?, ?)
                """,
                (vec_blob, now, now),
            )
            self.store._conn.execute(
                """
                INSERT INTO person_weights(bot_id, platform, user_id, weight, base, correction, band, source, components, created_at, updated_at)
                VALUES
                    ('bot_1', 'aiocqhttp', 'u_real', 25, 25.0, 0, 'familiar', 'auto', '{"memory_count": 1}', ?, ?),
                    ('bot_1', 'aiocqhttp', 'u_manual_zero', 40, 0.0, 40, 'familiar', 'user', '{"memory_count": 0}', ?, ?)
                """,
                (now, now, now, now),
            )
            self.store._conn.commit()
        set_active_embedding_fingerprint_sync(
            self.store, build_embedding_fingerprint("emb_a", "bge-m3", 4)
        )

        scan_after = await run_health_clinic_scan(self.store)
        self.assertEqual("healthy", scan_after["overall_status"])
        self.assertEqual(len(HEALTH_CLINIC_PROBES), scan_after["healthy_count"])
        self.assertEqual(0, scan_after["issue_count"])

    async def test_probe1_onebot_platform_alias_conflict_preview_repair_and_idempotency(self) -> None:
        sid = "onebot_qq:FriendMessage:1538054427"
        cross_sid = "telegram:FriendMessage:8888"
        now = utc_now()
        with self.store._lock:
            _insert_timeline(self.store._conn, "tl_1", session_id=sid, platform="onebot_qq")
            _insert_timeline(self.store._conn, "tl_2", session_id=sid, platform="aiocqhttp")
            _insert_timeline(self.store._conn, "tl_3", session_id=sid, platform="napcat")
            _insert_timeline(self.store._conn, "tl_4", session_id=sid, platform="llonebot")
            _insert_timeline(self.store._conn, "tl_5", session_id=sid, platform="lagrange")
            # Cron transport row must be ignored and preserved as cron.
            _insert_timeline(
                self.store._conn,
                "tl_cron",
                session_id=sid,
                platform="cron",
                bot_id="astrbot",
                extra_meta={"bot_id": "astrbot"},
            )
            # Genuine cross-platform mix (telegram + onebot_qq) must NOT be silently unified.
            _insert_timeline(self.store._conn, "tl_cross_1", session_id=cross_sid, platform="telegram")
            _insert_timeline(self.store._conn, "tl_cross_2", session_id=cross_sid, platform="onebot_qq")

            self.store._conn.execute(
                """
                INSERT INTO summary_batches(
                    id, session_id, scope, state, automatic_calls, repair_used,
                    next_retry_at, retry_reason, last_error, metadata, created_at, updated_at
                ) VALUES(
                    'sb_conflict_1', ?, 'private', 'quarantined', 3, 1,
                    ?, 'transient', 'platform_conflict', ?, ?, ?
                )
                """,
                (
                    sid,
                    now,
                    json.dumps({"platform": "aiocqhttp", "bot_id": "bot_1", "persona_id": "default"}),
                    now,
                    now,
                ),
            )
            self.store._conn.execute(
                """
                INSERT INTO summary_failures(session_id, scope, last_error, created_at, updated_at)
                VALUES(?, 'private', 'platform_conflict', ?, ?)
                """,
                (sid, now, now),
            )
            self.store._conn.commit()

        scan = run_health_clinic_scan_sync(self.store)
        probe = _probe_by_id(scan, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertFalse(probe["healthy"])
        self.assertEqual("high", probe["severity"])
        self.assertEqual(1, probe["affected_count"])
        self.assertTrue(probe["fixable"])
        self.assertEqual("onebot_qq", probe["sample_items"][0]["canonical_platform"])

        # Preview must be 100% read-only.
        before_rows = self.store._conn.execute(
            "SELECT id, metadata FROM timeline ORDER BY id"
        ).fetchall()
        preview = await preview_health_clinic_fix(self.store, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(1, preview["affected_count"])
        self.assertEqual(4, preview["counts"]["timeline_rows"])
        self.assertEqual(1, preview["counts"]["batches"])
        after_preview_rows = self.store._conn.execute(
            "SELECT id, metadata FROM timeline ORDER BY id"
        ).fetchall()
        self.assertEqual([tuple(r) for r in before_rows], [tuple(r) for r in after_preview_rows])

        # Repair with automatic cold backup.
        service = self._service_stub()
        result = await apply_health_clinic_fix(self.store, service, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertTrue(result["ok"])
        self.assertFalse(result["already_healthy"])
        self.assertEqual(1, result["affected"])
        self.assertIsNotNone(result["backup"])
        self.assertEqual("pre_migration", result["backup"]["trigger"])
        self.assertEqual("ok", result["backup"]["integrity_status"])
        self.assertNotIn("path", result["backup"])
        # Cold backup file exists on disk inside backups/.
        backup_file = self.store.backup_manager.backups_dir / result["backup"]["filename"]
        self.assertTrue(backup_file.is_file())

        # Verify timeline metadata unified to UMO primary platform ("onebot_qq"), cron & cross untouched.
        rows = {
            r["id"]: json.loads(r["metadata"])["platform"]
            for r in self.store._conn.execute("SELECT id, metadata FROM timeline").fetchall()
        }
        for tid in ("tl_1", "tl_2", "tl_3", "tl_4", "tl_5"):
            self.assertEqual("onebot_qq", rows[tid])
        self.assertEqual("cron", rows["tl_cron"])
        self.assertEqual("telegram", rows["tl_cross_1"])
        self.assertEqual("onebot_qq", rows["tl_cross_2"])

        batch = self.store._conn.execute(
            "SELECT state, last_error, next_retry_at, metadata FROM summary_batches WHERE id='sb_conflict_1'"
        ).fetchone()
        self.assertEqual("pending", batch["state"])
        self.assertEqual("", batch["last_error"])
        self.assertIsNone(batch["next_retry_at"])
        self.assertEqual("onebot_qq", json.loads(batch["metadata"])["platform"])
        self.assertEqual(
            0,
            self.store._conn.execute(
                "SELECT COUNT(*) FROM summary_failures WHERE session_id = ?", (sid,)
            ).fetchone()[0],
        )

        # Post-repair re-scan healthy & second repair strictly idempotent.
        self.assertTrue(_probe_by_id(result["scan"], PROBE_ONEBOT_ALIAS_CONFLICT)["healthy"])
        second = await apply_health_clinic_fix(self.store, service, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertTrue(second["ok"])
        self.assertTrue(second["already_healthy"])
        self.assertEqual(0, second["affected"])
        self.assertIsNone(second["backup"])

    async def test_probe2_legacy_partial_edge_index_preview_repair_and_query_plan(self) -> None:
        with self.store._lock:
            self.store._conn.execute("DROP INDEX IF EXISTS idx_knowledge_edges_source_memory")
            self.store._conn.execute(
                "CREATE INDEX idx_knowledge_edges_source_memory "
                "ON knowledge_edges(source_memory_id) WHERE source_memory_id != ''"
            )
            self.store._conn.commit()

        scan = run_health_clinic_scan_sync(self.store)
        probe = _probe_by_id(scan, PROBE_LEGACY_PARTIAL_EDGE_INDEX)
        self.assertFalse(probe["healthy"])
        self.assertEqual(1, probe["affected_count"])
        self.assertIn("WHERE", probe["sample_items"][0]["current_sql"].upper())

        # Preview does not touch index DDL.
        preview = preview_health_clinic_fix_sync(self.store, PROBE_LEGACY_PARTIAL_EDGE_INDEX)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(1, preview["affected_count"])
        ddl_after_preview = self.store._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_knowledge_edges_source_memory'"
        ).fetchone()[0]
        self.assertIn("WHERE", ddl_after_preview.upper())

        # Repair drops partial index and creates full index.
        service = self._service_stub()
        res = await apply_health_clinic_fix(self.store, service, PROBE_LEGACY_PARTIAL_EDGE_INDEX)
        self.assertTrue(res["ok"])
        self.assertEqual(1, res["affected"])
        self.assertFalse(res["already_healthy"])
        self.assertIsNotNone(res["backup"])

        ddl_after_repair = self.store._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_knowledge_edges_source_memory'"
        ).fetchone()[0]
        self.assertNotIn("WHERE", ddl_after_repair.upper())

        plan_rows = self.store._conn.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM knowledge_edges WHERE source_memory_id = ''"
        ).fetchall()
        plan_text = " ".join(str(r[-1]) for r in plan_rows)
        self.assertIn("idx_knowledge_edges_source_memory", plan_text)

        # Second repair is idempotent.
        again = await apply_health_clinic_fix(self.store, service, PROBE_LEGACY_PARTIAL_EDGE_INDEX)
        self.assertTrue(again["already_healthy"])
        self.assertEqual(0, again["affected"])
        self.assertIsNone(again["backup"])

    async def test_probe3_empty_text_fts_drift_chunked_repair_and_cold_start_stability(self) -> None:
        with self.store._lock:
            _insert_memory(self.store._conn, "m_good_1", content="喜欢抹茶拿铁", store=self.store)
            good2_rid = _insert_memory(
                self.store._conn,
                "m_good_missing_fts",
                content="周末要去爬山",
                sync_fts=False,
                store=self.store,
            )
            _insert_memory(self.store._conn, "m_empty_1", content="", evidence="", store=self.store)
            _insert_memory(self.store._conn, "m_sym_1", content="  ...!!!???  ", evidence="---", store=self.store)
            # Bot personal bridge placeholder must NEVER be deleted or flagged.
            _insert_memory(
                self.store._conn,
                "m_placeholder",
                content="Bot personal archive reference [id=42]",
                source_plugin="bot_personal_bridge",
                sync_fts=False,
                store=self.store,
            )
            # Insert > 450 orphan FTS rows to prove chunked IN (<=450) works cleanly.
            self.store._conn.executemany(
                "INSERT INTO memory_fts(rowid, search_text) VALUES(?, ?)",
                [(900000 + i, f"orphan_{i}") for i in range(470)],
            )
            self.store._conn.commit()

        scan = run_health_clinic_scan_sync(self.store)
        probe = _probe_by_id(scan, PROBE_EMPTY_TEXT_FTS_DRIFT)
        self.assertFalse(probe["healthy"])
        # 2 empty/symbol + 1 missing FTS + 470 orphan FTS = 473
        self.assertEqual(473, probe["affected_count"])

        # Preview leaves DB completely untouched.
        mem_before = self.store._conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        fts_before = self.store._conn.execute("SELECT COUNT(*) FROM memory_fts").fetchone()[0]
        preview = preview_health_clinic_fix_sync(self.store, PROBE_EMPTY_TEXT_FTS_DRIFT)
        self.assertEqual(2, preview["counts"]["empty_memories"])
        self.assertEqual(1, preview["counts"]["missing_fts_rows"])
        self.assertEqual(470, preview["counts"]["orphan_fts_rowids"])
        self.assertEqual(mem_before, self.store._conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
        self.assertEqual(fts_before, self.store._conn.execute("SELECT COUNT(*) FROM memory_fts").fetchone()[0])

        service = self._service_stub()
        res = await apply_health_clinic_fix(self.store, service, PROBE_EMPTY_TEXT_FTS_DRIFT)
        self.assertTrue(res["ok"])
        self.assertFalse(res["already_healthy"])
        self.assertEqual(2, res["details"]["empty_memories_removed"])
        self.assertEqual(470, res["details"]["orphan_fts_removed"])
        self.assertEqual(1, res["details"]["missing_fts_inserted"])
        self.assertIsNotNone(res["backup"])

        remaining_ids = {
            r[0] for r in self.store._conn.execute("SELECT id FROM memories").fetchall()
        }
        self.assertEqual({"m_good_1", "m_good_missing_fts", "m_placeholder"}, remaining_ids)
        fts_rowids = {
            int(r[0]) for r in self.store._conn.execute("SELECT rowid FROM memory_fts").fetchall()
        }
        self.assertIn(good2_rid, fts_rowids)
        self.assertEqual(2, len(fts_rowids))

        # Cold-start FTS verification must NOT trigger a full rebuild now!
        with patch.object(self.store, "_rebuild_memory_fts_sync") as rebuild_mock:
            with self.store._lock:
                self.store._ensure_memory_fts_sync()
        rebuild_mock.assert_not_called()

        # Re-scan healthy & idempotent repeat.
        self.assertTrue(_probe_by_id(res["scan"], PROBE_EMPTY_TEXT_FTS_DRIFT)["healthy"])
        again = await apply_health_clinic_fix(self.store, service, PROBE_EMPTY_TEXT_FTS_DRIFT)
        self.assertTrue(again["already_healthy"])
        self.assertEqual(0, again["affected"])

    async def test_probe4_embedding_fingerprint_mismatch_and_invalid_vectors(self) -> None:
        now = utc_now()
        set_active_embedding_fingerprint_sync(
            self.store, build_embedding_fingerprint("prov_a", "model-a", 4)
        )
        valid_blob = _pack_embedding_vector([0.5, 0.5, 0.5, 0.5])
        nan_blob = struct.pack("<4f", float("nan"), 1.0, 0.0, 0.0)
        inf_blob = struct.pack("<4f", float("inf"), 1.0, 0.0, 0.0)
        zero_blob = _pack_embedding_vector([0.0, 0.0, 0.0, 0.0])
        conflict_blob = _pack_embedding_vector([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])

        with self.store._lock:
            for mid in ("m1", "m2", "m3", "m4", "m5"):
                _insert_memory(self.store._conn, mid, content=f"记忆 {mid}", store=self.store)
            self.store._conn.executemany(
                """
                INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at)
                VALUES(?, ?, 'h', ?, ?, ?, ?)
                """,
                [
                    ("m1", "prov_a", 4, valid_blob, now, now),
                    ("m2", "prov_a", 4, nan_blob, now, now),
                    ("m3", "prov_a", 4, inf_blob, now, now),
                    ("m4", "prov_a", 4, zero_blob, now, now),
                    ("m5", "prov_b", 8, conflict_blob, now, now),
                ],
            )
            self.store._conn.commit()

        # Populate in-memory caches to verify invalidation after repair.
        self.store._embedding_candidate_cache[("k",)] = ["stale"]
        invalidated_events: list[str] = []
        self.store.register_invalidation("test_cb", lambda: invalidated_events.append("hit"))
        service = self._service_stub()

        scan = run_health_clinic_scan_sync(self.store, service=service)
        probe = _probe_by_id(scan, PROBE_EMBEDDING_FINGERPRINT_MISMATCH)
        self.assertFalse(probe["healthy"])
        self.assertEqual("high", probe["severity"])
        self.assertEqual(4, probe["affected_count"])  # 3 invalid + 1 conflicting

        # Dry-run preview leaves all 5 rows untouched.
        preview = preview_health_clinic_fix_sync(
            self.store, PROBE_EMBEDDING_FINGERPRINT_MISMATCH, service=service
        )
        self.assertEqual(3, preview["counts"]["invalid_vectors"])
        self.assertEqual(1, preview["counts"]["conflicting_vectors"])
        self.assertEqual(5, self.store._conn.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()[0])

        res = await apply_health_clinic_fix(self.store, service, PROBE_EMBEDDING_FINGERPRINT_MISMATCH)
        self.assertTrue(res["ok"])
        self.assertEqual(4, res["affected"])
        self.assertTrue(res["details"]["rebuild_recommended"])
        self.assertEqual(1, res["details"]["remaining_vectors"])
        self.assertIsNotNone(res["backup"])

        remaining = self.store._conn.execute(
            "SELECT memory_id, provider_id FROM memory_embeddings"
        ).fetchall()
        self.assertEqual([("m1", "prov_a")], [tuple(r) for r in remaining])

        # Safe rebuild marker written and caches invalidated.
        hint_row = self.store._conn.execute(
            "SELECT value FROM schema_metadata WHERE key = ?",
            (EMBEDDING_REBUILD_HINT_KEY,),
        ).fetchone()
        self.assertIsNotNone(hint_row)
        self.assertTrue(json.loads(hint_row[0])["safe_to_rebuild"])
        self.assertEqual({}, self.store._embedding_candidate_cache)
        self.assertEqual({}, service._embedding_cache)
        self.assertEqual(["hit"], invalidated_events)

        # Post-repair scan healthy & repeat idempotent.
        self.assertTrue(_probe_by_id(res["scan"], PROBE_EMBEDDING_FINGERPRINT_MISMATCH)["healthy"])
        again = await apply_health_clinic_fix(self.store, service, PROBE_EMBEDDING_FINGERPRINT_MISMATCH)
        self.assertTrue(again["already_healthy"])
        self.assertEqual(0, again["affected"])

        # Switch configured embedding provider -> stale fingerprint & old rows detected and cleared.
        service_new = self._service_stub(
            {"retrieval": {"embedding_enabled": True, "embedding_provider_id": "prov_new"}}
        )
        scan_switched = run_health_clinic_scan_sync(self.store, service=service_new)
        self.assertEqual(1, _probe_by_id(scan_switched, PROBE_EMBEDDING_FINGERPRINT_MISMATCH)["affected_count"])
        res_switched = await apply_health_clinic_fix(
            self.store, service_new, PROBE_EMBEDDING_FINGERPRINT_MISMATCH
        )
        self.assertTrue(res_switched["details"]["fingerprint_cleared"])
        self.assertIsNone(
            self.store._conn.execute(
                "SELECT value FROM schema_metadata WHERE key = ?",
                (ACTIVE_FINGERPRINT_METADATA_KEY,),
            ).fetchone()
        )
        self.assertTrue(_probe_by_id(res_switched["scan"], PROBE_EMBEDDING_FINGERPRINT_MISMATCH)["healthy"])

    async def test_probe5_ghost_person_weight_rows_preserves_manual_and_real_people(self) -> None:
        now = utc_now()
        with self.store._lock:
            _insert_memory(
                self.store._conn,
                "m_person_real",
                content="小明喜欢猫咪",
                subject_id="u_real",
                platform="aiocqhttp",
                owner_bot_id="bot_1",
                store=self.store,
            )
            self.store._conn.executemany(
                """
                INSERT INTO person_weights(
                    bot_id, platform, user_id, weight, base, correction,
                    band, source, components, created_at, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    ("bot_1", "aiocqhttp", "u_ghost_1", 0, 0.0, 0, "stranger", "auto", '{"memory_count": 0}', now, now),
                    ("bot_1", "onebot_qq", "u_ghost_2", 0, 0.0, 0, "stranger", "auto", '{}', now, now),
                    ("bot_1", "aiocqhttp", "u_manual_edit", 30, 0.0, 30, "familiar", "user", '{"memory_count": 0}', now, now),
                    ("bot_1", "aiocqhttp", "u_auto_corrected", 12, 0.0, 12, "acquaintance", "auto", '{"memory_count": 0}', now, now),
                    ("bot_1", "aiocqhttp", "u_real", 20, 20.0, 0, "acquaintance", "auto", '{"memory_count": 1}', now, now),
                ],
            )
            self.store._conn.commit()

        scan = run_health_clinic_scan_sync(self.store)
        probe = _probe_by_id(scan, PROBE_GHOST_PERSON_WEIGHT_ROWS)
        self.assertFalse(probe["healthy"])
        self.assertEqual(2, probe["affected_count"])

        # Preview strictly read-only.
        preview = preview_health_clinic_fix_sync(self.store, PROBE_GHOST_PERSON_WEIGHT_ROWS)
        self.assertEqual(2, preview["affected_count"])
        self.assertEqual(5, self.store._conn.execute("SELECT COUNT(*) FROM person_weights").fetchone()[0])

        service = self._service_stub()
        res = await apply_health_clinic_fix(self.store, service, PROBE_GHOST_PERSON_WEIGHT_ROWS)
        self.assertTrue(res["ok"])
        self.assertEqual(2, res["affected"])
        self.assertIsNotNone(res["backup"])

        kept_users = {
            r[0] for r in self.store._conn.execute("SELECT user_id FROM person_weights").fetchall()
        }
        self.assertEqual({"u_manual_edit", "u_auto_corrected", "u_real"}, kept_users)
        self.assertTrue(_probe_by_id(res["scan"], PROBE_GHOST_PERSON_WEIGHT_ROWS)["healthy"])

        again = await apply_health_clinic_fix(self.store, service, PROBE_GHOST_PERSON_WEIGHT_ROWS)
        self.assertTrue(again["already_healthy"])
        self.assertEqual(0, again["affected"])
        self.assertIsNone(again["backup"])

    async def test_fail_closed_when_pre_repair_cold_backup_fails(self) -> None:
        now = utc_now()
        with self.store._lock:
            self.store._conn.execute(
                """
                INSERT INTO person_weights(
                    bot_id, platform, user_id, weight, base, correction,
                    band, source, components, created_at, updated_at
                ) VALUES('bot_1', 'aiocqhttp', 'u_ghost_guard', 0, 0.0, 0, 'stranger', 'auto', '{"memory_count": 0}', ?, ?)
                """,
                (now, now),
            )
            self.store._conn.commit()

        secret_path = str(self.data_dir / "backups" / "secret_host_file.db")

        async def _broken_backup(**kwargs):
            raise BackupError(f"Permission denied: '{secret_path}'")

        service = SimpleNamespace(
            store=self.store,
            config=ConfigView({}),
            create_backup=_broken_backup,
        )
        res = await apply_health_clinic_fix(self.store, service, PROBE_GHOST_PERSON_WEIGHT_ROWS)
        self.assertFalse(res["ok"])
        self.assertEqual("backup_failed", res["error_code"])
        self.assertEqual(0, res["affected"])
        self.assertIsNone(res["backup"])
        self.assertNotIn(str(self.data_dir), res["error"])
        # Database MUST remain untouched (Fail-Closed).
        self.assertEqual(
            1,
            self.store._conn.execute(
                "SELECT COUNT(*) FROM person_weights WHERE user_id = 'u_ghost_guard'"
            ).fetchone()[0],
        )

    async def test_probe3_excludes_archived_memories_and_cleans_archived_orphan_fts(self) -> None:
        with self.store._lock:
            _insert_memory(self.store._conn, "m_active_1", content="喜欢在雨天看书", store=self.store)
            # Archived memories WITHOUT FTS rows must NEVER be flagged as missing FTS.
            _insert_memory(
                self.store._conn,
                "m_archived_clean_1",
                content="旧归档记忆一",
                lifecycle="archived",
                validity_status="archived",
                sync_fts=False,
                store=self.store,
            )
            _insert_memory(
                self.store._conn,
                "m_archived_clean_2",
                content="   ",
                evidence="",
                lifecycle="archived",
                validity_status="archived",
                sync_fts=False,
                store=self.store,
            )
            self.store._conn.commit()

        scan_clean = run_health_clinic_scan_sync(self.store)
        probe_clean = _probe_by_id(scan_clean, PROBE_EMPTY_TEXT_FTS_DRIFT)
        self.assertTrue(probe_clean["healthy"])
        self.assertEqual(0, probe_clean["affected_count"])

        # Now inject 1 archived memory that still has a stale orphan FTS row (simulating archive path leak).
        with self.store._lock:
            archived_rid = _insert_memory(
                self.store._conn,
                "m_archived_orphan_fts",
                content="本该退出 FTS 的归档记忆",
                lifecycle="archived",
                validity_status="archived",
                sync_fts=False,
                store=self.store,
            )
            self.store._conn.execute(
                "INSERT INTO memory_fts(rowid, search_text) VALUES(?, ?)",
                (archived_rid, "本该退出 FTS 的归档记忆"),
            )
            self.store._conn.commit()

        scan_dirty = run_health_clinic_scan_sync(self.store)
        probe_dirty = _probe_by_id(scan_dirty, PROBE_EMPTY_TEXT_FTS_DRIFT)
        self.assertFalse(probe_dirty["healthy"])
        self.assertEqual(1, probe_dirty["affected_count"])
        self.assertIn("发现 1 条悬空 FTS 残留行", probe_dirty["summary_zh"])

        preview = preview_health_clinic_fix_sync(self.store, PROBE_EMPTY_TEXT_FTS_DRIFT)
        self.assertEqual(0, preview["counts"]["empty_memories"])
        self.assertEqual(0, preview["counts"]["missing_fts_rows"])
        self.assertEqual(1, preview["counts"]["orphan_fts_rowids"])

        service = self._service_stub()
        res = await apply_health_clinic_fix(self.store, service, PROBE_EMPTY_TEXT_FTS_DRIFT)
        self.assertTrue(res["ok"])
        self.assertEqual(1, res["affected"])
        self.assertEqual(1, res["details"]["orphan_fts_removed"])
        self.assertEqual(0, res["details"]["missing_fts_inserted"])
        self.assertEqual(0, res["details"]["empty_memories_removed"])
        self.assertTrue(_probe_by_id(res["scan"], PROBE_EMPTY_TEXT_FTS_DRIFT)["healthy"])

        # Archived memory itself stays intact, while FTS contains ONLY the 1 active memory.
        self.assertEqual(4, self.store._conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
        self.assertEqual(1, self.store._conn.execute("SELECT COUNT(*) FROM memory_fts").fetchone()[0])
        # Second scan hits cache and remains healthy; idempotent repair does nothing.
        again = await apply_health_clinic_fix(self.store, service, PROBE_EMPTY_TEXT_FTS_DRIFT)
        self.assertTrue(again["already_healthy"])
        self.assertEqual(0, again["affected"])

    async def test_probe1_skips_terminal_no_memory_batches_and_avoids_false_positive(self) -> None:
        now = utc_now()
        clean_sid = "onebot_qq:GroupMessage:200001001"
        mixed_sid = "onebot_qq:GroupMessage:1538054427"
        with self.store._lock:
            # Single-platform unsummarized timeline + terminal no_memory batch with another alias -> NOT a conflict.
            _insert_timeline(self.store._conn, "tl_single_1", session_id=clean_sid, scope="group", platform="aiocqhttp")
            _insert_timeline(self.store._conn, "tl_single_2", session_id=clean_sid, scope="group", platform="aiocqhttp")
            self.store._conn.execute(
                """
                INSERT INTO summary_batches(
                    id, session_id, scope, state, automatic_calls, repair_used,
                    next_retry_at, retry_reason, last_error, metadata, created_at, updated_at
                ) VALUES('sb_nomem_1', ?, 'group', 'no_memory', 0, 0, '', '', '', ?, ?, ?)
                """,
                (clean_sid, json.dumps({"platform": "onebot_qq"}), now, now),
            )
            # Real mixed session + terminal no_memory batch -> only timeline rows updated, no_memory batch untouched.
            _insert_timeline(self.store._conn, "tl_mix_1", session_id=mixed_sid, scope="group", platform="aiocqhttp")
            _insert_timeline(self.store._conn, "tl_mix_2", session_id=mixed_sid, scope="group", platform="onebot_qq")
            self.store._conn.execute(
                """
                INSERT INTO summary_batches(
                    id, session_id, scope, state, automatic_calls, repair_used,
                    next_retry_at, retry_reason, last_error, metadata, created_at, updated_at
                ) VALUES('sb_nomem_2', ?, 'group', 'no_memory', 0, 0, '', '', '', ?, ?, ?)
                """,
                (mixed_sid, json.dumps({"platform": "aiocqhttp"}), now, now),
            )
            self.store._conn.commit()

        scan = run_health_clinic_scan_sync(self.store)
        probe = _probe_by_id(scan, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertFalse(probe["healthy"])
        self.assertEqual(1, probe["affected_count"])
        self.assertEqual(mixed_sid, probe["sample_items"][0]["session_id"])

        preview = preview_health_clinic_fix_sync(self.store, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertEqual(1, preview["counts"]["sessions"])
        self.assertEqual(1, preview["counts"]["timeline_rows"])
        self.assertEqual(0, preview["counts"]["batches"])

        service = self._service_stub()
        res = await apply_health_clinic_fix(self.store, service, PROBE_ONEBOT_ALIAS_CONFLICT)
        self.assertTrue(res["ok"])
        self.assertEqual(1, res["details"]["sessions_fixed"])
        self.assertEqual(1, res["details"]["timeline_rows_updated"])
        self.assertEqual(0, res["details"]["batches_updated"])
        # Terminal no_memory batch metadata must remain untouched.
        nm_meta = json.loads(
            self.store._conn.execute(
                "SELECT metadata FROM summary_batches WHERE id = 'sb_nomem_2'"
            ).fetchone()[0]
        )
        self.assertEqual("aiocqhttp", nm_meta["platform"])

    async def test_probe4_numpy_parity_and_vector_corpus_revision_cache(self) -> None:
        # 1) Verify numpy vectorized classification matches pure-Python fallback across all edge cases.
        cases = [
            (_pack_embedding_vector([0.6, 0.8, 0.0, 0.0], precision="float32"), 4, ""),
            (_pack_embedding_vector([0.6, 0.8, 0.0, 0.0], precision="float16"), 4, ""),
            (_pack_embedding_vector([0.6, 0.8, 0.0, 0.0], precision="float64"), 4, ""),
            (struct.pack("<4f", float("nan"), 1.0, 0.0, 0.0), 4, "non_finite_vector"),
            (struct.pack("<4f", float("inf"), 1.0, 0.0, 0.0), 4, "non_finite_vector"),
            (struct.pack("<4f", float("-inf"), 1.0, 0.0, 0.0), 4, "non_finite_vector"),
            (struct.pack("<4e", float("nan"), 1.0, 0.0, 0.0), 4, "non_finite_vector"),
            (struct.pack("<4f", 0.0, 0.0, 0.0, 0.0), 4, "zero_vector"),
            (struct.pack("<4f", 1e-13, 0.0, 0.0, 0.0), 4, "zero_vector"),
            (struct.pack("<4f", 1e-11, 0.0, 0.0, 0.0), 4, ""),
            (struct.pack("<4f", 1e25, 1e25, 0.0, 0.0), 4, ""),
            (b"", 4, "corrupt_or_empty_vector"),
            (b"bad", 4, "corrupt_or_empty_vector"),
            (struct.pack("<4f", 1.0, 0.0, 0.0, 0.0), 0, "invalid_dimension"),
            (json.dumps([0.5, 0.5, 0.5, 0.5]), 4, ""),
            (json.dumps([0.0, 0.0, 0.0, 0.0]), 4, "zero_vector"),
        ]
        for raw_vec, dim, expected in cases:
            py_res = _classify_embedding_row(raw_vec, dim, use_numpy=False)
            np_res = _classify_embedding_row(raw_vec, dim, use_numpy=True)
            self.assertEqual(expected, py_res)
            self.assertEqual(py_res, np_res)

        # 2) Verify vector_corpus_revision read-only cache hit & automatic invalidation on mutation.
        now = utc_now()
        set_active_embedding_fingerprint_sync(
            self.store, build_embedding_fingerprint("prov_a", "model-a", 4)
        )
        valid_blob = _pack_embedding_vector([0.5, 0.5, 0.5, 0.5])
        with self.store._lock:
            _insert_memory(self.store._conn, "m_vec_1", content="向量缓存测试一", store=self.store)
            _insert_memory(self.store._conn, "m_vec_2", content="向量缓存测试二", store=self.store)
            self.store._conn.execute(
                """
                INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at)
                VALUES('m_vec_1', 'prov_a', 'h1', 4, ?, ?, ?)
                """,
                (valid_blob, now, now),
            )
            self.store._conn.commit()

        # First scan populates cache.
        scan1 = run_health_clinic_scan_sync(self.store)
        self.assertTrue(_probe_by_id(scan1, PROBE_EMBEDDING_FINGERPRINT_MISMATCH)["healthy"])
        self.assertIsNotNone(getattr(self.store, "_health_clinic_probe4_cache", None))

        # Second scan with unchanged vector_corpus_revision hits cache without invoking _classify_embedding_row.
        with patch(
            "astrbot_plugin_memory_companion.core.health_clinic._classify_embedding_row",
            side_effect=AssertionError("Probe 4 warm scan should hit revision cache"),
        ):
            scan2 = run_health_clinic_scan_sync(self.store)
        self.assertTrue(_probe_by_id(scan2, PROBE_EMBEDDING_FINGERPRINT_MISMATCH)["healthy"])

        # Inserting a NaN vector bumps vector_corpus_revision via trigger -> cache misses and detects immediately.
        nan_blob = struct.pack("<4f", float("nan"), 1.0, 0.0, 0.0)
        with self.store._lock:
            self.store._conn.execute(
                """
                INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at)
                VALUES('m_vec_2', 'prov_a', 'h2', 4, ?, ?, ?)
                """,
                (nan_blob, now, now),
            )
            self.store._conn.commit()

        scan3 = run_health_clinic_scan_sync(self.store)
        p4_after = _probe_by_id(scan3, PROBE_EMBEDDING_FINGERPRINT_MISMATCH)
        self.assertFalse(p4_after["healthy"])
        self.assertEqual(1, p4_after["affected_count"])

        # Switching configured provider in service also misses cache without DB changes.
        svc_other = self._service_stub(
            {"retrieval": {"embedding_enabled": True, "embedding_provider_id": "prov_other"}}
        )
        scan4 = run_health_clinic_scan_sync(self.store, service=svc_other)
        self.assertEqual(2, _probe_by_id(scan4, PROBE_EMBEDDING_FINGERPRINT_MISMATCH)["affected_count"])


class HealthClinicPageApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.db_path = self.data_dir / "memory_companion.db"
        self.store = MemoryStore(self.db_path)
        self.store.initialize()

        store = self.store

        async def _create_backup(*, trigger: str = "manual", note: str = "", pinned: bool = False):
            created = store.create_managed_backup_sync(
                trigger=trigger,
                note=note,
                pinned=pinned,
                auto_prune=True,
            )
            created.pop("path", None)
            return created

        self.service = SimpleNamespace(
            store=self.store,
            config=ConfigView({}),
            data_dir=self.data_dir,
            create_backup=_create_backup,
        )
        self.plugin = SimpleNamespace(
            service=self.service,
            terminated=False,
            context=SimpleNamespace(get_config=lambda: {"dashboard": {"username": "panel_admin"}}),
        )
        self.api = PluginPageApi(self.plugin)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    async def _call(
        self,
        route: str,
        *,
        method: str = "GET",
        payload: dict | None = None,
        headers: dict | None = None,
        username: str | None = "panel_admin",
    ):
        specs = {path: handler for path, handler, _m, _d in self.api._route_specs()}
        handler = specs[route]
        guarded = self.api._wrap_route(route, handler)
        fake_req = SimpleNamespace(
            args={},
            method=method,
            headers=headers or {},
            get_json=AsyncMock(return_value=payload if payload is not None else {}),
        )
        bound = SimpleNamespace(username=username) if username is not None else None
        with (
            patch.object(page_api_module, "request", fake_req),
            patch.object(page_api_module, "jsonify", side_effect=_fake_jsonify),
            patch.object(page_api_module, "astrbot_web_request", bound),
        ):
            return await guarded()

    def test_route_policy_classifications(self) -> None:
        self.assertIn("/maintenance/health-clinic/scan", page_api_module.UI_READ_ENDPOINTS)
        self.assertIn("/maintenance/health-clinic/preview", page_api_module.UI_WRITE_ENDPOINTS)
        self.assertIn("/maintenance/health-clinic/repair", page_api_module.UI_WRITE_ENDPOINTS)
        self.assertNotIn("/maintenance/health-clinic/preview", page_api_module.UI_READ_ENDPOINTS)
        self.assertNotIn("/maintenance/health-clinic/repair", page_api_module.UI_READ_ENDPOINTS)

    async def test_admin_and_csrf_guards_on_all_health_clinic_routes(self) -> None:
        token, _ttl = self.api._issue_csrf_token()
        browser_no_csrf = {"Origin": "http://127.0.0.1:6185"}
        browser_with_csrf = {"Origin": "http://127.0.0.1:6185", "X-CSRF-Token": token}

        # 1) Non-admin & unbound admin rejected on GET scan.
        for bad_user in ("guest", "", None):
            resp = await self._call("/maintenance/health-clinic/scan", method="GET", username=bad_user)
            self.assertEqual(403, resp.status_code)
            self.assertEqual("admin_required", resp.payload["error"])

        # 2) Browser POST preview & repair without CSRF -> 403 csrf_required.
        for route in ("/maintenance/health-clinic/preview", "/maintenance/health-clinic/repair"):
            resp = await self._call(
                route,
                method="POST",
                payload={"probe_id": PROBE_GHOST_PERSON_WEIGHT_ROWS},
                headers=browser_no_csrf,
                username="panel_admin",
            )
            self.assertEqual(403, resp.status_code)
            self.assertEqual("csrf_required", resp.payload["error"])

        # 3) Browser POST preview & repair with valid CSRF but non-admin / unbound -> 403 admin_required.
        for route in ("/maintenance/health-clinic/preview", "/maintenance/health-clinic/repair"):
            for bad_user in ("guest", None):
                resp = await self._call(
                    route,
                    method="POST",
                    payload={"probe_id": PROBE_GHOST_PERSON_WEIGHT_ROWS},
                    headers=browser_with_csrf,
                    username=bad_user,
                )
                self.assertEqual(403, resp.status_code)
                self.assertEqual("admin_required", resp.payload["error"])

    async def test_end_to_end_api_scan_preview_repair_and_validation(self) -> None:
        now = utc_now()
        with self.store._lock:
            self.store._conn.execute(
                """
                INSERT INTO person_weights(
                    bot_id, platform, user_id, weight, base, correction,
                    band, source, components, created_at, updated_at
                ) VALUES('bot_1', 'aiocqhttp', 'u_api_ghost', 0, 0.0, 0, 'stranger', 'auto', '{"memory_count": 0}', ?, ?)
                """,
                (now, now),
            )
            self.store._conn.commit()

        token, _ttl = self.api._issue_csrf_token()
        headers = {"Origin": "http://127.0.0.1:6185", "X-CSRF-Token": token}

        # Invalid / missing probe_id -> 400.
        bad_empty = await self._call(
            "/maintenance/health-clinic/preview",
            method="POST",
            payload={},
            headers=headers,
        )
        self.assertEqual(400, bad_empty.status_code)
        bad_unknown = await self._call(
            "/maintenance/health-clinic/repair",
            method="POST",
            payload={"probe_id": "non_existent_probe"},
            headers=headers,
        )
        self.assertEqual(400, bad_unknown.status_code)

        # GET scan reports 1 issue.
        scan_resp = await self._call("/maintenance/health-clinic/scan", method="GET")
        self.assertEqual(200, scan_resp.status_code)
        self.assertTrue(scan_resp.payload["success"])
        self.assertEqual(1, scan_resp.payload["scan"]["issue_count"])

        # POST preview returns dry-run impact without writing DB.
        prev_resp = await self._call(
            "/maintenance/health-clinic/preview",
            method="POST",
            payload={"probe_id": PROBE_GHOST_PERSON_WEIGHT_ROWS},
            headers=headers,
        )
        self.assertEqual(200, prev_resp.status_code)
        self.assertTrue(prev_resp.payload["preview"]["dry_run"])
        self.assertEqual(1, prev_resp.payload["preview"]["affected_count"])

        # POST repair creates cold backup, fixes row, and returns clean post-scan without raw host path.
        rep_resp = await self._call(
            "/maintenance/health-clinic/repair",
            method="POST",
            payload={"probe_id": PROBE_GHOST_PERSON_WEIGHT_ROWS},
            headers=headers,
        )
        self.assertEqual(200, rep_resp.status_code)
        result = rep_resp.payload["result"]
        self.assertTrue(result["ok"])
        self.assertEqual(1, result["affected"])
        self.assertFalse(result["already_healthy"])
        self.assertIsNotNone(result["backup"])
        self.assertNotIn("path", result["backup"])
        self.assertNotIn(str(self.data_dir), str(rep_resp.payload))
        self.assertEqual(0, result["scan"]["issue_count"])

        # Repeat repair is strictly idempotent.
        rep2 = await self._call(
            "/maintenance/health-clinic/repair",
            method="POST",
            payload={"probe_id": PROBE_GHOST_PERSON_WEIGHT_ROWS},
            headers=headers,
        )
        self.assertEqual(200, rep2.status_code)
        self.assertTrue(rep2.payload["result"]["already_healthy"])
        self.assertEqual(0, rep2.payload["result"]["affected"])


if __name__ == "__main__":
    unittest.main()

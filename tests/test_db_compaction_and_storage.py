# -*- coding: utf-8 -*-
"""PR mc-12 regressions: req041_scoped.db compaction, float16 precision & recall fidelity, timeline.metadata scrubber."""
from __future__ import annotations

import json
import math
from pathlib import Path
import random
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.identity import (
    IdentityResolver,
    is_bloated_group_name_dump,
    sanitize_group_name,
)
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
    json_dumps,
    memory_embedding_text_hash,
    utc_now,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.scoped_store import ScopedStore
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.source_evidence import message_source_version
from astrbot_plugin_memory_companion.core.store import (
    MemoryStore,
    _pack_embedding_vector,
    _unpack_embedding_vector,
)
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


class _FakeAstrBotGroup:
    def __init__(self, group_id: str, name: str = "", *, expose_attr: bool = False) -> None:
        self.group_id = group_id
        if expose_attr:
            self.group_name = name
        self._name = name or "N/A"

    def __str__(self) -> str:
        return f"Group ID: {self.group_id} Name: {self._name} Avatar: N/A Owner ID: N/A"


def _cosine(a: list[float], b: list[float]) -> float:
    dot = math.fsum(x * y for x, y in zip(a, b))
    na = math.hypot(*a)
    nb = math.hypot(*b)
    return dot / (na * nb) if na > 0 and nb > 0 else 0.0


class DbCompactionAndStorageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_req041_scoped_db_compaction_in_automatic_and_one_click_workflows(self) -> None:
        service = MemoryCompanionService(
            context=SimpleNamespace(),
            config={},
            plugin_root=ROOT,
            data_dir=self.tmp_dir,
        )
        try:
            scoped = service.scoped_store
            now_ts = time.time()
            # Bloat scoped_operations with ~3.5 MiB of rows, then delete them to create heavy freelist waste
            big_hash = "x" * 16000
            with scoped._lock, scoped._connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                for i in range(240):
                    conn.execute(
                        """INSERT INTO scoped_operations(
                               event_id, migration_epoch, request_hash, result_code, created_at
                           ) VALUES (?, 'ep1', ?, 'ok', ?)""",
                        (f"ev-bloat-{i:04d}", f"{i}:{big_hash}", now_ts),
                    )
                conn.execute("COMMIT")
                # Delete rows directly (leaving 0 expired rows to delete, simulating already-pruned freelist)
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM scoped_operations WHERE event_id LIKE 'ev-bloat-%'")
                conn.execute("COMMIT")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            health_before = await service.database_health_snapshot()
            scoped_before = health_before["scoped"]
            self.assertGreater(scoped_before["freelist_count"], 500)
            self.assertGreater(scoped_before["waste_ratio"], 0.8)
            self.assertTrue(scoped_before["needs_compaction"])
            self.assertTrue(
                any("req041_scoped.db" in rec for rec in health_before["primary"]["recommendations"]),
                health_before["primary"]["recommendations"],
            )

            # One-click optimize (even with deleted_operations == 0 and run_full_vacuum=True) MUST compact scoped DB!
            opt_res = await service.optimize_and_shrink_database(
                transcode_limit=0,
                run_full_vacuum=True,
            )
            self.assertTrue(opt_res["ok"])
            self.assertEqual(0, opt_res["scoped_prune"]["deleted_operations"])
            self.assertTrue(opt_res["scoped_prune"]["vacuumed"])
            self.assertEqual("full_vacuum_incremental_enabled", opt_res["scoped_prune"]["vacuum_mode"])
            self.assertEqual(0, opt_res["scoped_prune"]["freelist_pages_after"])
            self.assertGreater(opt_res["scoped_prune"]["bytes_reclaimed"], 1024 * 1024)
            self.assertGreater(opt_res["total_bytes_reclaimed"], 1024 * 1024)
            self.assertLess(opt_res["health"]["scoped"]["db_bytes"], 512 * 1024)
            self.assertFalse(opt_res["health"]["scoped"]["needs_compaction"])

            # Re-bloat and verify automatic sleep_maintenance drains all freelist pages (>256 pages!) in one pass
            with scoped._lock, scoped._connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                for i in range(180):
                    conn.execute(
                        """INSERT INTO scoped_operations(
                               event_id, migration_epoch, request_hash, result_code, created_at
                           ) VALUES (?, 'ep1', ?, 'ok', ?)""",
                        (f"ev-sleep-{i:04d}", f"{i}:{big_hash}", now_ts - 30 * 86400.0),
                    )
                conn.execute("COMMIT")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            sleep_res = await service.sleep_maintenance(reason="scheduled_natural_forgetting")
            self.assertTrue(sleep_res["ok"])
            self.assertEqual(180, sleep_res["scoped_pruned"]["deleted_operations"])
            self.assertEqual(0, sleep_res["scoped_pruned"]["freelist_pages_after"])
            self.assertGreater(sleep_res["scoped_pruned"]["bytes_reclaimed"], 512 * 1024)
        finally:
            service.close()

    async def test_float16_scale_resilience_backwards_compat_recall_and_health_savings(self) -> None:
        # Tiny-magnitude vectors must NOT underflow to zero in float16, large vectors must NOT overflow to inf
        tiny_vec = [1e-5 * (i + 1) for i in range(32)]
        huge_vec = [1e5 * (i + 1) for i in range(32)]
        for vec in (tiny_vec, huge_vec):
            packed = _pack_embedding_vector(vec, precision="float16")
            self.assertEqual(len(vec) * 2, len(packed))
            unpacked = _unpack_embedding_vector(packed, dimension=len(vec))
            self.assertTrue(all(math.isfinite(x) for x in unpacked))
            self.assertAlmostEqual(1.0, _cosine(vec, unpacked), delta=1e-2)

        # Backwards-compatible read of mixed float32 + float16 + maintenance transcode preserving top-K ranking
        service = MemoryCompanionService(
            context=SimpleNamespace(),
            config={
                "retrieval": {"embedding_enabled": True, "embedding_provider_id": "test"},
                "retrieval_advanced": {"vector_precision": "float16"},
            },
            plugin_root=ROOT,
            data_dir=self.tmp_dir,
        )
        try:
            rng = random.Random(20261130)
            dim = 256
            query = [rng.uniform(-1.0, 1.0) for _ in range(dim)]
            ctx = SessionContext(
                scope="group",
                platform="qq",
                user_id="u1",
                group_id="g1",
                bot_id="b1",
                persona_id="p1",
                session_id="qq:GroupMessage:g1",
            )
            now = utc_now()
            vectors: list[tuple[str, list[float]]] = []
            for idx in range(20):
                rec = MemoryRecord(
                    id=f"f16-mem-{idx:02d}",
                    memory_type="fact",
                    scope="group",
                    platform="qq",
                    session_id=ctx.session_id,
                    group_id="g1",
                    owner_bot_id="b1",
                    subject=EntityRef(kind="user", id="u1", name="用户"),
                    object=EntityRef(kind="group", id="g1", name="群"),
                    content=f"半精度向量召回测试 {idx}",
                    visibility="group_public",
                    metadata={"owner_bot_id": "b1", "persona_id": "p1"},
                ).ensure_defaults()
                await service.store.insert_memory(rec)
                vec = [rng.uniform(-1.0, 1.0) for _ in range(dim)]
                vectors.append((rec.id, vec))
                # Store existing float32 blobs for the first 15 rows, float16 for the last 5
                blob = _pack_embedding_vector(vec, precision="float32" if idx < 15 else "float16")
                with service.store._lock, service.store._conn:
                    service.store._conn.execute(
                        """INSERT INTO memory_embeddings(
                               memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at
                           ) VALUES (?, 'test', ?, ?, ?, ?, ?)""",
                        (rec.id, memory_embedding_text_hash(rec, max_chars=1200), dim, blob, now, now),
                    )

            # Health snapshot must surface float32 -> float16 mismatch recommendation and estimated savings
            health_before = await service.database_health_snapshot()
            emb_info = health_before["primary"]["embeddings"]
            self.assertEqual(15, emb_info["float32_rows"])
            self.assertEqual(5, emb_info["float16_rows"])
            self.assertEqual(15 * dim * 2, emb_info["estimated_float16_savings_bytes"])
            self.assertTrue(
                any("float16" in rec for rec in health_before["primary"]["recommendations"]),
                health_before["primary"]["recommendations"],
            )

            # Recall before transcode (mixed float32 + float16)
            provider = SimpleNamespace(get_embedding=AsyncMock(return_value=query))
            engine = RetrievalEngine(
                service.store,
                VisibilityPolicy(),
                embedding_enabled=True,
                embedding_provider=provider,
                embedding_provider_id="test",
                embedding_top_k=5,
                embedding_score_threshold=-1.0,
                knowledge_graph_enabled=False,
            )
            m_before, s_before, _ = await engine._embedding_candidate_memories("测试", ctx, include_pending=False)
            top_ids_before = [m.id for m in m_before]

            # Compact conversion via one-click optimize_and_shrink_database
            opt = await service.optimize_and_shrink_database(target_precision="float16", transcode_limit=100)
            self.assertEqual(15, opt["primary"]["transcode"]["transcoded"])
            self.assertEqual(15 * dim * 2, opt["primary"]["transcode"]["bytes_saved"])

            # Recall after full float16 conversion matches top-K cleanly
            m_after, s_after, _ = await engine._embedding_candidate_memories("测试", ctx, include_pending=False)
            self.assertEqual(top_ids_before, [m.id for m in m_after])
            for mid in top_ids_before:
                self.assertAlmostEqual(s_before[mid], s_after[mid], delta=5e-3)
        finally:
            service.close()

    async def test_group_name_sanitizer_write_prevention_and_safe_timeline_metadata_scrubber(self) -> None:
        # 1. Pure sanitizer unit tests
        self.assertTrue(is_bloated_group_name_dump("Group ID: 100000001 Name: 咖啡群 Avatar: N/A Owner ID: N/A"))
        self.assertFalse(is_bloated_group_name_dump("深夜茶话会"))
        self.assertEqual(
            "咖啡群",
            sanitize_group_name("Group ID: 100000001 Name: 咖啡群 Avatar: N/A Owner ID: N/A"),
        )
        self.assertEqual(
            "",
            sanitize_group_name("Group ID: 100000001 Name: N/A Avatar: N/A Owner ID: N/A"),
        )
        self.assertEqual(
            "读书会",
            sanitize_group_name("Group(group_id='123', group_name='读书会')"),
        )
        self.assertEqual(
            "",
            sanitize_group_name("<astrbot.core.platform.Group object at 0x7f9988>"),
        )
        self.assertEqual("真实群名", sanitize_group_name(_FakeAstrBotGroup("100000001", "真实群名", expose_attr=True)))
        self.assertEqual("", sanitize_group_name(_FakeAstrBotGroup("100000001", "", expose_attr=False)))

        # 2. IdentityResolver never stringifies message_obj.group into Group ID:... dump
        resolver = IdentityResolver()
        fake_event_named = SimpleNamespace(
            unified_msg_origin="qq:GroupMessage:100000001",
            message_str="大家好",
            message_obj=SimpleNamespace(
                group=_FakeAstrBotGroup("100000001", "甜品研究社", expose_attr=True),
                message_id="m-1",
            ),
            get_platform_name=lambda: "qq",
            get_group_id=lambda: "100000001",
            get_group_name=lambda: "",
            get_sender_id=lambda: "u1",
            get_sender_name=lambda: "小夏",
            get_self_id=lambda: "b1",
        )
        ctx_named = await resolver.resolve_event_context(fake_event_named, resolve_persona=False)
        self.assertEqual("甜品研究社", ctx_named.group_name)

        fake_event_unnamed = SimpleNamespace(
            unified_msg_origin="qq:GroupMessage:100000001",
            message_str="大家好",
            message_obj=SimpleNamespace(
                group=_FakeAstrBotGroup("100000001", "", expose_attr=False),
                message_id="m-2",
            ),
            get_platform_name=lambda: "qq",
            get_group_id=lambda: "100000001",
            get_group_name=lambda: "",
            get_sender_id=lambda: "u1",
            get_sender_name=lambda: "小夏",
            get_self_id=lambda: "b1",
        )
        ctx_unnamed = await resolver.resolve_event_context(fake_event_unnamed, resolve_persona=False)
        self.assertEqual("", ctx_unnamed.group_name)

        # 3. Write-side guard + maintenance scrubber skips active watches and cleans legacy polluted rows
        service = MemoryCompanionService(
            context=SimpleNamespace(),
            config={},
            plugin_root=ROOT,
            data_dir=self.tmp_dir,
        )
        try:
            # Write-side guard prevents bloated dump on new inserts
            new_tl = await service.store.add_timeline_event(
                event_type="user_message",
                session_id="qq:GroupMessage:100000001",
                scope="group",
                subject_id="u1",
                object_id="100000001",
                content="新群消息",
                metadata={
                    "owner_bot_id": "b1",
                    "platform": "qq",
                    "source_group_name": "Group ID: 100000001 Name: 奶茶同好会 Avatar: N/A Owner ID: N/A",
                },
            )
            new_row = (await service.store.get_timeline_by_ids([new_tl]))[new_tl]
            self.assertEqual("奶茶同好会", json.loads(new_row["metadata"]).get("source_group_name"))

            # Seed legacy polluted timeline rows directly via SQL (bypassing write guard)
            now = utc_now()
            polluted_named = json_dumps({
                "owner_bot_id": "b1",
                "platform": "qq",
                "persona_id": "p1",
                "source_group_name": "Group ID: 100000001 Name: 老群名字 Avatar: N/A Owner ID: N/A Admin: []",
            })
            polluted_na = json_dumps({
                "owner_bot_id": "b1",
                "platform": "qq",
                "persona_id": "p1",
                "source_group_name": "Group ID: 100000001 Name: N/A Avatar: N/A Owner ID: N/A",
            })
            polluted_watched = json_dumps({
                "owner_bot_id": "b1",
                "platform": "qq",
                "persona_id": "p1",
                "source_group_name": "Group ID: 999 Name: 受保护 Avatar: N/A Owner ID: N/A",
            })
            with service.store._lock, service.store._conn:
                service.store._conn.execute(
                    """INSERT INTO timeline(id, event_type, session_id, scope, subject_id, object_id, content, metadata, occurred_at, created_at)
                       VALUES
                       ('tl_legacy_named', 'user_message', 'qq:GroupMessage:717', 'group', 'u1', '717', '旧消息1', ?, ?, ?),
                       ('tl_legacy_na', 'user_message', 'qq:GroupMessage:717', 'group', 'u1', '717', '旧消息2', ?, ?, ?),
                       ('tl_legacy_watched', 'user_message', 'qq:FriendMessage:u1', 'private', 'u1', 'u1', '受监听消息', ?, ?, ?),
                       ('tl_legacy_captured', 'user_message', 'qq:GroupMessage:717', 'group', 'u1', '717', '原始归档', ?, ?, ?)""",
                    (polluted_named, now, now, polluted_na, now, now, polluted_watched, now, now, polluted_named, now, now),
                )
                service.store._conn.execute(
                    "INSERT INTO capture_sources VALUES ('legacy-capture', '{}', 'tl_legacy_captured', 1, '{}', 'current')"
                )
            watched_row = (await service.store.get_timeline_by_ids(["tl_legacy_watched"]))["tl_legacy_watched"]
            watched_version_before = message_source_version(watched_row)
            sanitize = service.store._sanitize_timeline_metadata_dict

            def issue_watch_during_scrub(metadata):
                if metadata.get("source_group_name") == json.loads(polluted_watched)["source_group_name"]:
                    with service.store._lock, service.store._transaction_sync():
                        service.store._conn.execute(
                            """INSERT INTO life_message_source_watches(ticket, binding, source_id, version, context, state)
                               VALUES ('0123456789abcdef0123456789abcdef', 'user:u1', 'tl_legacy_watched', ?, '{}', 'active')""",
                            (watched_version_before,),
                        )
                return sanitize(metadata)

            with patch.object(service.store, "_sanitize_timeline_metadata_dict", side_effect=issue_watch_during_scrub):
                opt = await service.optimize_and_shrink_database(transcode_limit=0, run_full_vacuum=False)
            scrub = opt["timeline_metadata_scrub"]
            self.assertEqual(4, scrub["scanned"])
            self.assertEqual(2, scrub["scrubbed"])
            self.assertEqual(2, scrub["skipped_watched"])
            self.assertGreater(scrub["bytes_saved"], 80)

            rows_after = await service.store.get_timeline_by_ids(
                ["tl_legacy_named", "tl_legacy_na", "tl_legacy_watched", "tl_legacy_captured"]
            )
            meta_named = json.loads(rows_after["tl_legacy_named"]["metadata"])
            self.assertEqual("老群名字", meta_named["source_group_name"])
            self.assertEqual("b1", meta_named["owner_bot_id"])

            meta_na = json.loads(rows_after["tl_legacy_na"]["metadata"])
            self.assertNotIn("source_group_name", meta_na)
            self.assertEqual("b1", meta_na["owner_bot_id"])

            # Watched row was NOT modified so its version receipt stays 100% valid
            self.assertEqual(watched_version_before, message_source_version(rows_after["tl_legacy_watched"]))
            self.assertEqual(polluted_named, rows_after["tl_legacy_captured"]["metadata"])

            # Second pass is idempotent (0 scrubbed)
            scrub2 = await service.store.scrub_bloated_timeline_metadata(max_rows=100)
            self.assertEqual(0, scrub2["scrubbed"])
        finally:
            service.close()


if __name__ == "__main__":
    unittest.main()

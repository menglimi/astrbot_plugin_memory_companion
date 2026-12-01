# -*- coding: utf-8 -*-
"""PR mc-13 regressions: canonical routes_to_* relations, summary_batches & tombstones TTL, archived cold-edge cleanup."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SessionContext, json_dumps, utc_now
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import (
    MemoryStore,
    is_dynamic_routes_to_relation,
    normalize_knowledge_relation_type,
)


def _make_memory(memory_id: str, *, lifecycle: str = "stable_memory", content: str = "测试记忆") -> MemoryRecord:
    return MemoryRecord(
        id=memory_id,
        memory_type="conversation_summary",
        scope="private",
        platform="qq",
        session_id="qq:FriendMessage:u1",
        owner_bot_id="b1",
        subject=EntityRef(kind="user", id="u1", name="小夏"),
        object=EntityRef(kind="bot", id="b1", name="小伴"),
        lifecycle=lifecycle,
        visibility="private_pair",
        content=content,
        metadata={
            "owner_bot_id": "b1",
            "persona_id": "p1",
            "participants": ["小夏"],
            "topics": ["咖啡"],
            "key_facts": ["小夏喜欢无糖拿铁"],
            "associations": [
                {
                    "cue": "午后咖啡",
                    "tag": "饮食偏好",
                    "content": "小夏喜欢无糖拿铁",
                    "layer": "semantic",
                },
                {
                    "cue": "下午茶",
                    "tag": "日常习惯",
                    "content": "常去街角那家店",
                    "layer": "episodic",
                },
            ],
        },
    ).ensure_defaults()


class DbGraphRelationsAndTtlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_dynamic_routes_to_relations_normalized_on_write_read_and_maintenance(self) -> None:
        self.assertTrue(is_dynamic_routes_to_relation("routes_to_fact_a1b2c3d4"))
        self.assertTrue(is_dynamic_routes_to_relation("routes_to_memory_deadbeef"))
        self.assertTrue(is_dynamic_routes_to_relation("routes_to_topic_1234abcd"))
        self.assertFalse(is_dynamic_routes_to_relation("routes_to_fact"))
        self.assertFalse(is_dynamic_routes_to_relation("has_fact"))
        self.assertEqual("routes_to_fact", normalize_knowledge_relation_type("routes_to_fact_a1b2c3d4"))
        self.assertEqual("routes_to_topic", normalize_knowledge_relation_type("routes_to_topic_1234abcd"))
        self.assertEqual("routes_to_memory", normalize_knowledge_relation_type("routes_to_memory_deadbeef"))
        self.assertEqual("has_fact", normalize_knowledge_relation_type("has_fact"))

        service = MemoryCompanionService(
            context=SimpleNamespace(),
            config={},
            plugin_root=ROOT,
            data_dir=self.tmp_dir,
        )
        try:
            rec = _make_memory("mem-assoc-1")
            await service.store.insert_memory(rec)
            ctx = SessionContext(
                scope="private",
                platform="qq",
                user_id="u1",
                user_name="小夏",
                bot_id="b1",
                persona_id="p1",
                session_id="qq:FriendMessage:u1",
                message_text=rec.content,
            )
            await service._index_summary_knowledge_graph_inner(ctx, rec, rec.metadata, rec.id)

            # New writes must ONLY produce canonical relation names (no dynamic _<hex> suffix)
            raw_rels = {
                row[0]
                for row in service.store._conn.execute("SELECT DISTINCT relation_type FROM knowledge_edges").fetchall()
            }
            self.assertIn("routes_to_fact", raw_rels)
            self.assertIn("routes_to_memory", raw_rels)
            self.assertFalse(any(is_dynamic_routes_to_relation(r) for r in raw_rels), raw_rels)

            # Seed legacy dynamic routes_to_* rows directly via SQL (including two that collide onto same canonical tuple)
            now = utc_now()
            n_cue = await service.store.upsert_knowledge_node(
                node_type="cue", label="旧线索", scope="private", session_id=ctx.session_id
            )
            n_mem = await service.store.upsert_knowledge_node(
                node_type="memory", label="旧记忆", scope="private", session_id=ctx.session_id
            )
            with service.store._lock, service.store._conn:
                service.store._conn.execute(
                    """INSERT INTO knowledge_edges(
                           id, source_node_id, target_node_id, relation_type, scope, session_id, group_id,
                           source_memory_id, evidence, confidence, review_status, metadata, created_at, updated_at
                       ) VALUES
                       ('leg-e1', ?, ?, 'routes_to_memory_1111aaaa', 'private', ?, '', 'mem-assoc-1', '证据1', 0.6, 'auto', ?, ?, ?),
                       ('leg-e2', ?, ?, 'routes_to_memory_2222bbbb', 'private', ?, '', 'mem-assoc-1', '证据2', 0.85, 'auto', ?, ?, ?)""",
                    (
                        n_cue, n_mem, ctx.session_id, json_dumps({"associative_tag": "标签甲"}), now, now,
                        n_cue, n_mem, ctx.session_id, json_dumps({"associative_tag": "标签乙"}), now, now,
                    ),
                )

            # Read-side backwards compatibility BEFORE migration: both list and query_paths return canonical relation_type
            listed = await service.store.list_knowledge_edges(limit=50, node="旧线索")
            self.assertEqual(2, len(listed))
            self.assertTrue(all(item["relation_type"] == "routes_to_memory" for item in listed))

            paths = await service.store.query_knowledge_paths(["旧线索"], limit=10)
            self.assertEqual(2, len(paths))
            self.assertTrue(all(item["relation_type"] == "routes_to_memory" for item in paths))

            # Maintenance migration normalizes one and merges the colliding sibling without IntegrityError
            mig = await service.store.normalize_dynamic_knowledge_relations(batch_size=10, max_rows=100)
            self.assertEqual(2, mig["scanned"])
            self.assertEqual(1, mig["normalized"])
            self.assertEqual(1, mig["merged"])

            remaining = service.store._conn.execute(
                "SELECT relation_type, confidence, metadata FROM knowledge_edges WHERE source_node_id=? AND target_node_id=?",
                (n_cue, n_mem),
            ).fetchall()
            self.assertEqual(1, len(remaining))
            self.assertEqual("routes_to_memory", remaining[0]["relation_type"])
            self.assertAlmostEqual(0.85, float(remaining[0]["confidence"]), places=4)
            merged_meta = json.loads(remaining[0]["metadata"])
            self.assertEqual("标签甲", merged_meta.get("associative_tag"))
            self.assertIn("标签乙", merged_meta.get("extra_associative_tags") or [])
            tagged = await service.store.query_knowledge_paths([], tag="标签乙", limit=10)
            self.assertEqual(["leg-e1"], [item["edge_id"] for item in tagged])

            saved_id = await service.store.upsert_knowledge_edge(
                source_node_id=n_cue, target_node_id=n_mem, relation_type="routes_to_memory",
                scope="private", session_id=ctx.session_id, source_memory_id=rec.id,
                metadata={"associative_tag": "新标签"},
            )
            self.assertEqual("leg-e1", saved_id)
            for tag in ("标签甲", "标签乙", "新标签"):
                tagged = await service.store.query_knowledge_paths([], tag=tag, limit=10)
                self.assertEqual([saved_id], [item["edge_id"] for item in tagged])

            # Idempotent second pass
            mig2 = await service.store.normalize_dynamic_knowledge_relations(batch_size=10, max_rows=100)
            self.assertEqual(0, mig2["scanned"])
        finally:
            service.close()

    async def test_ttl_pruning_for_summary_batches_tombstones_and_archived_cold_edges(self) -> None:
        service = MemoryCompanionService(
            context=SimpleNamespace(),
            config={
                "maintenance": {
                    "retention_summary_batch_days": 30,
                    "retention_tombstone_days": 30,
                    "prune_archived_knowledge_edges_enabled": True,
                }
            },
            plugin_root=ROOT,
            data_dir=self.tmp_dir,
        )
        try:
            now_dt = datetime.now(timezone.utc)
            old_ts = (now_dt - timedelta(days=120)).isoformat(timespec="seconds")
            fresh_ts = (now_dt - timedelta(days=5)).isoformat(timespec="seconds")
            store = service.store

            # 1. Seed summary_batches (terminal old, terminal with unsummarized event, quarantined old, retry_pending old, fresh completed)
            with store._lock, store._conn:
                store._conn.execute(
                    """INSERT INTO timeline(id, event_type, session_id, scope, subject_id, object_id, content, occurred_at, created_at, summarized_at, retention_class)
                       VALUES
                       ('tl_old_sum', 'user_message', 's1', 'private', 'u1', 'u1', '已总结', ?, ?, ?, 'historical_archive'),
                       ('tl_old_unsum', 'user_message', 's1', 'private', 'u1', 'u1', '未总结', ?, ?, '', 'default'),
                       ('tl_tomb_old_routine', 'user_message', 's1', 'private', 'u1', 'u1', '保留期限到期', ?, ?, ?, 'default')""",
                    (old_ts, old_ts, old_ts, old_ts, old_ts, old_ts, old_ts, old_ts),
                )
                batches = [
                    ("b_old_completed", "completed", old_ts),
                    ("b_old_nomem", "no_memory", old_ts),
                    ("b_old_completed_unsum", "completed", old_ts),
                    ("b_old_quarantined", "quarantined", old_ts),
                    ("b_old_retry", "retry_pending", old_ts),
                    ("b_fresh_completed", "completed", fresh_ts),
                ]
                for bid, state, ts in batches:
                    store._conn.execute(
                        """INSERT INTO summary_batches(id, session_id, scope, state, created_at, updated_at)
                           VALUES (?, 's1', 'private', ?, ?, ?)""",
                        (bid, state, ts, ts),
                    )
                    store._conn.execute(
                        """INSERT INTO summary_batch_calls(batch_id, session_id, attempted_at, automatic)
                           VALUES (?, 's1', ?, 1)""",
                        (bid, ts),
                    )
                store._conn.execute(
                    "INSERT INTO summary_batch_events(event_id, batch_id) VALUES ('tl_old_sum', 'b_old_completed')"
                )
                store._conn.execute(
                    "INSERT INTO summary_batch_events(event_id, batch_id) VALUES ('tl_old_unsum', 'b_old_completed_unsum')"
                )

            await store.prune_retained_rows(summarized_timeline_cutoff=fresh_ts)
            with store._lock, store._transaction_sync():
                store._conn.execute(
                    "UPDATE message_source_tombstones SET deleted_at=? WHERE source_id='tl_tomb_old_routine'", (old_ts,)
                )
                tombstones = [
                    ("tl_tomb_old_withdrawn", old_ts),
                    ("tl_tomb_old_unknown", old_ts),
                    ("tl_tomb_old_watched", old_ts),
                    ("tl_tomb_fresh", fresh_ts),
                ]
                for sid, ts in tombstones:
                    store._conn.execute(
                        """INSERT INTO message_source_tombstones(
                               source_id, event_type, scope, session_id, subject_id, object_id,
                               message_id, platform, owner_bot_id, persona_id, deleted_at
                           ) VALUES (?, 'user_message', 'private', 's1', 'u1', 'u1', ?, 'qq', 'b1', 'p1', ?)""",
                        (sid, f"msg_{sid}", ts),
                    )
                store._conn.execute(
                    "INSERT INTO message_retention_tombstones VALUES ('tl_tomb_fresh'), ('tl_tomb_old_watched'), ('tl_tomb_old_withdrawn')"
                )
                store._conn.execute(
                    "INSERT INTO life_message_source_watches VALUES ('ticket-a', 'user:u1', 'tl_tomb_old_watched', 'v1', '{}', 'revoked')"
                )
                store._conn.execute(
                    """INSERT INTO life_message_withdrawals(scope_key, operation_id, source_id, version, receipt)
                       VALUES ('scope1', 'op-withdraw-keep', 'tl_tomb_old_withdrawn', 'v1', '{"ok":true}')"""
                )

            # 3. Seed active memory, archived memory, deleted memory reference, shared node & orphan nodes
            await store.insert_memory(_make_memory("mem-active-1", lifecycle="stable_memory", content="活跃记忆"))
            await store.insert_memory(_make_memory("mem-archived-1", lifecycle="archived", content="已归档记忆"))
            n_shared = await store.upsert_knowledge_node(node_type="topic", label="共享咖啡主题", scope="private", session_id="s1")
            n_active_only = await store.upsert_knowledge_node(node_type="fact", label="活跃专属事实", scope="private", session_id="s1")
            n_archived_only = await store.upsert_knowledge_node(node_type="fact", label="归档专属事实", scope="private", session_id="s1")
            n_deleted_only = await store.upsert_knowledge_node(node_type="fact", label="已删记忆事实", scope="private", session_id="s1")
            await store.upsert_knowledge_edge(
                source_node_id=n_active_only, target_node_id=n_shared, relation_type="about_topic",
                scope="private", session_id="s1", source_memory_id="mem-active-1",
            )
            await store.upsert_knowledge_edge(
                source_node_id=n_archived_only, target_node_id=n_shared, relation_type="about_topic",
                scope="private", session_id="s1", source_memory_id="mem-archived-1",
            )
            await store.upsert_knowledge_edge(
                source_node_id=n_deleted_only, target_node_id=n_shared, relation_type="about_topic",
                scope="private", session_id="s1", source_memory_id="mem-never-existed",
            )

            # Verify indexes exist for TTL queries
            tomb_plan = " | ".join(
                str(r[3])
                for r in store._conn.execute(
                    "EXPLAIN QUERY PLAN SELECT source_id FROM message_source_tombstones WHERE deleted_at < ? ORDER BY deleted_at ASC LIMIT 100",
                    (fresh_ts,),
                ).fetchall()
            )
            self.assertIn("idx_message_source_tombstones_deleted_at", tomb_plan)

            # Execute retention pass via service
            ret = await service._run_raw_event_retention()
            self.assertEqual(2, ret["summary_batches_deleted"])
            self.assertEqual(1, ret["summary_batch_events_deleted"])
            self.assertEqual(1, ret["tombstones_deleted"])
            self.assertEqual(2, ret["archived_knowledge_edges_deleted"])
            self.assertEqual(2, ret["archived_knowledge_nodes_deleted"])

            # Verify exact surviving summary_batches
            surviving_batches = {
                r[0] for r in store._conn.execute("SELECT id FROM summary_batches").fetchall()
            }
            self.assertEqual(
                {"b_old_completed_unsum", "b_old_quarantined", "b_old_retry", "b_fresh_completed"},
                surviving_batches,
            )

            surviving_tombs = {
                r[0] for r in store._conn.execute("SELECT source_id FROM message_source_tombstones").fetchall()
            }
            self.assertEqual(
                {"tl_tomb_old_withdrawn", "tl_tomb_old_unknown", "tl_tomb_old_watched", "tl_tomb_fresh"},
                surviving_tombs,
            )

            # Verify exact surviving knowledge nodes & edges (active + shared preserved, archived/deleted cold edges & orphans removed!)
            surviving_nodes = {
                r[0] for r in store._conn.execute("SELECT id FROM knowledge_nodes").fetchall()
            }
            self.assertIn(n_shared, surviving_nodes)
            self.assertIn(n_active_only, surviving_nodes)
            self.assertNotIn(n_archived_only, surviving_nodes)
            self.assertNotIn(n_deleted_only, surviving_nodes)
            surviving_edge_mems = [
                r[0] for r in store._conn.execute("SELECT source_memory_id FROM knowledge_edges").fetchall()
            ]
            self.assertEqual(["mem-active-1"], surviving_edge_mems)
        finally:
            service.close()

    async def test_ttl_can_be_disabled_when_configured_zero(self) -> None:
        service = MemoryCompanionService(
            context=SimpleNamespace(),
            config={
                "maintenance": {
                    "retention_summary_batch_days": 0,
                    "retention_tombstone_days": 0,
                    "prune_archived_knowledge_edges_enabled": False,
                }
            },
            plugin_root=ROOT,
            data_dir=self.tmp_dir,
        )
        try:
            old_ts = "2020-01-01T00:00:00+00:00"
            with service.store._lock, service.store._conn:
                service.store._conn.execute(
                    "INSERT INTO summary_batches(id, session_id, scope, state, created_at, updated_at) "
                    "VALUES ('b_keep', 's1', 'private', 'completed', ?, ?)",
                    (old_ts, old_ts),
                )
                service.store._conn.execute(
                    """INSERT INTO message_source_tombstones(
                           source_id, event_type, scope, session_id, subject_id, object_id,
                           message_id, platform, owner_bot_id, persona_id, deleted_at
                       ) VALUES ('t_keep', 'user_message', 'private', 's1', 'u1', 'u1', 'm1', 'qq', 'b1', 'p1', ?)""",
                    (old_ts,),
                )
            ret = await service._run_raw_event_retention()
            self.assertEqual(0, ret["summary_batches_deleted"])
            self.assertEqual(0, ret["tombstones_deleted"])
            self.assertEqual(0, ret["archived_knowledge_edges_deleted"])
            self.assertEqual(1, service.store._conn.execute("SELECT COUNT(*) FROM summary_batches").fetchone()[0])
            self.assertEqual(1, service.store._conn.execute("SELECT COUNT(*) FROM message_source_tombstones").fetchone()[0])
        finally:
            service.close()


if __name__ == "__main__":
    unittest.main()

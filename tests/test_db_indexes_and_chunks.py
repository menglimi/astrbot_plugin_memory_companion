# -*- coding: utf-8 -*-
"""PR mc-11 regressions: redundant index cleanup, EXPLAIN QUERY PLAN hot paths, chunked IN & N+1 elimination."""
from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import unittest

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, json_dumps, utc_now
from astrbot_plugin_memory_companion.core.store import (
    MemoryStore,
    SQLITE_IN_CHUNK_SIZE,
    _chunk_sequence,
    _memory_time_sql,
    _timeline_time_sql,
)


def _explain(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> str:
    return " | ".join(
        str(row[3])
        for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    )


class DbIndexesAndChunksTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_idempotent_drop_of_redundant_indexes_and_no_redundant_analyze_on_reopen(self) -> None:
        db_path = self.tmp_dir / "legacy_indexes.db"
        store = MemoryStore(db_path)
        store.initialize()
        mt = _memory_time_sql(include_updated=False)
        with store._lock, store._conn:
            # Seed one memory and one knowledge node, then recreate the 3 legacy redundant/dead indexes.
            store._conn.execute(
                """INSERT INTO memories(
                       id, memory_type, scope, platform, session_id, group_id, owner_bot_id,
                       subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                       content, validity_status, occurred_at, created_at, updated_at, source_plugin
                   ) VALUES (
                       'm1', 'fact', 'group', 'qq', 'sess1', 'g1', 'b1',
                       'user', 'u1', 'U', 'bot', 'b1', 'B',
                       '测试内容', 'active', '2026-11-29T10:00:00+00:00',
                       '2026-11-29T10:00:00+00:00', '2026-11-29T10:00:00+00:00', 'memory_companion'
                   )"""
            )
            store._conn.execute(
                """INSERT INTO knowledge_nodes(
                       id, node_type, node_key, label, scope, session_id, group_id, created_at, updated_at
                   ) VALUES (
                       'kn1', 'topic', 't1', '咖啡', 'group', 'sess1', 'g1',
                       '2026-11-29T10:00:00Z', '2026-11-29T10:00:00Z'
                   )"""
            )
            store._conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_session_id ON memories(session_id)")
            store._conn.execute(f"CREATE INDEX IF NOT EXISTS idx_memories_time_order_nullif ON memories({mt})")
            store._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_time_order "
                "ON memories(COALESCE(julianday(occurred_at), julianday(updated_at), julianday(created_at), 0))"
            )
        store.close()

        # Re-open: all 3 redundant/dead indexes must be dropped idempotently and stats populated.
        upgraded = MemoryStore(db_path)
        upgraded.initialize()
        try:
            mem_indexes = upgraded._table_index_names_sync("memories")
            self.assertNotIn("idx_memories_session_id", mem_indexes)
            self.assertNotIn("idx_memories_time_order_nullif", mem_indexes)
            self.assertNotIn("idx_memories_time_order", mem_indexes)
            self.assertIn("idx_memories_validity_list_order", mem_indexes)
            self.assertIn("idx_memories_session_order", mem_indexes)
            self.assertIn("idx_memories_list_order", mem_indexes)

            kn_indexes = upgraded._table_index_names_sync("knowledge_nodes")
            self.assertIn("idx_knowledge_nodes_scope_session_updated", kn_indexes)

            tl_indexes = upgraded._table_index_names_sync("timeline")
            self.assertIn("idx_timeline_unsummarized", tl_indexes)
            self.assertIn("idx_timeline_unsummarized_event_time", tl_indexes)
            self.assertIn("idx_timeline_unsummarized_session_time", tl_indexes)
        finally:
            upgraded.close()

        # Third open: idempotent and must NOT re-run ANALYZE memories or ANALYZE knowledge_nodes.
        reopened = MemoryStore(db_path)
        analyzed_sqls: list[str] = []
        reopened._conn.set_trace_callback(
            lambda sql: analyzed_sqls.append(sql) if sql.strip().upper().startswith("ANALYZE ") else None
        )
        reopened.initialize()
        try:
            self.assertFalse(any("memories" in sql for sql in analyzed_sqls), analyzed_sqls)
            self.assertFalse(any("knowledge_nodes" in sql for sql in analyzed_sqls), analyzed_sqls)
        finally:
            reopened._conn.set_trace_callback(None)
            reopened.close()

    def test_explain_query_plan_eliminates_temp_btree_on_hot_paths(self) -> None:
        store = MemoryStore(self.tmp_dir / "eqp_hot_paths.db")
        store.initialize()
        try:
            conn = store._conn
            with store._lock, conn:
                for i in range(600):
                    conn.execute(
                        """INSERT INTO memories(
                               id, memory_type, scope, platform, session_id, group_id, owner_bot_id,
                               subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                               content, validity_status, occurred_at, created_at, updated_at, source_plugin
                           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            f"m-{i:04d}",
                            "fact",
                            "group" if i % 2 == 0 else "private",
                            "qq",
                            f"sess-{i % 6}",
                            f"g-{i % 6}" if i % 2 == 0 else "",
                            "b1",
                            "user",
                            f"u-{i % 15}",
                            "U",
                            "bot",
                            "b1",
                            "B",
                            f"热路径测试记忆 {i}",
                            "active" if i % 10 != 0 else "expired",
                            f"2026-11-{(i % 28) + 1:02d}T10:{i % 60:02d}:00+00:00",
                            f"2026-11-{(i % 28) + 1:02d}T10:{i % 60:02d}:00+00:00",
                            f"2026-11-{(i % 28) + 1:02d}T10:{i % 60:02d}:00+00:00",
                            "memory_companion",
                        ),
                    )
                for i in range(600):
                    conn.execute(
                        """INSERT INTO knowledge_nodes(
                               id, node_type, node_key, label, scope, session_id, group_id, created_at, updated_at
                           ) VALUES (?,?,?,?,?,?,?,?,?)""",
                        (
                            f"kn-{i:04d}",
                            "topic",
                            f"key-{i:04d}",
                            f"主题-{i}",
                            "group" if i % 2 == 0 else "private",
                            f"sess-{i % 6}",
                            f"g-{i % 6}",
                            "2026-11-01T00:00:00Z",
                            f"2026-11-{(i % 28) + 1:02d}T10:{i % 60:02d}:00Z",
                        ),
                    )
                for i in range(800):
                    conn.execute(
                        """INSERT INTO timeline(
                               id, event_type, session_id, scope, subject_id, object_id,
                               content, occurred_at, created_at, summarized_at
                           ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (
                            f"tl-{i:04d}",
                            "user_message",
                            f"sess-{i % 6}",
                            "group",
                            "u-1",
                            "g-1",
                            f"时间线消息 {i}",
                            f"2026-11-{(i % 28) + 1:02d}T10:{i % 60:02d}:00+00:00",
                            f"2026-11-{(i % 28) + 1:02d}T10:{i % 60:02d}:00+00:00",
                            "" if i >= 740 else "2026-11-29T00:00:00Z",
                        ),
                    )
                conn.execute("ANALYZE")

            mt = _memory_time_sql(include_updated=False)
            tt = _timeline_time_sql()

            # 1. memories main list via recallable_memories view (literal & parameterized)
            plan_mem_view = _explain(
                conn,
                f"SELECT id FROM recallable_memories WHERE validity_status='active' "
                f"ORDER BY {mt} DESC, created_at DESC, id DESC LIMIT 50",
            )
            self.assertIn("idx_memories_validity_list_order", plan_mem_view)
            self.assertNotIn("SCAN memories", plan_mem_view)
            self.assertNotIn("TEMP B-TREE", plan_mem_view.upper())

            plan_mem_param = _explain(
                conn,
                f"SELECT id FROM memories WHERE validity_status=? "
                f"ORDER BY {mt} DESC, created_at DESC, id DESC LIMIT 50",
                ("active",),
            )
            self.assertIn("idx_memories_validity_list_order", plan_mem_param)
            self.assertNotIn("SCAN memories", plan_mem_param)
            self.assertNotIn("TEMP B-TREE", plan_mem_param.upper())

            # Session lookup remains indexed via idx_memories_session_order after dropping idx_memories_session_id
            plan_mem_sess = _explain(conn, "SELECT * FROM memories WHERE session_id=?", ("sess-0",))
            self.assertIn("idx_memories_session_order", plan_mem_sess)
            self.assertNotIn("SCAN memories", plan_mem_sess)

            # 2. knowledge_nodes by (scope, session_id, updated_at DESC) -> indexed, zero TEMP B-TREE
            plan_kn = _explain(
                conn,
                "SELECT id, label FROM knowledge_nodes "
                "WHERE scope=? AND session_id=? ORDER BY updated_at DESC LIMIT 50",
                ("group", "sess-0"),
            )
            self.assertIn("idx_knowledge_nodes_scope_session_updated", plan_kn)
            self.assertNotIn("SCAN knowledge_nodes", plan_kn)
            self.assertNotIn("TEMP B-TREE", plan_kn.upper())

            # 3. timeline unsummarized queries (plain occurred_at, windowed with scope, windowed without scope)
            plan_tl_plain = _explain(
                conn,
                "SELECT * FROM timeline WHERE session_id=? AND scope=? AND summarized_at='' "
                "ORDER BY occurred_at, created_at LIMIT 50",
                ("sess-0", "group"),
            )
            self.assertIn("idx_timeline_unsummarized", plan_tl_plain)
            self.assertNotIn("TEMP B-TREE", plan_tl_plain.upper())

            plan_tl_win = _explain(
                conn,
                f"SELECT * FROM timeline WHERE session_id=? AND summarized_at='' AND scope=? "
                f"ORDER BY {tt} ASC, created_at ASC, id ASC LIMIT 50",
                ("sess-0", "group"),
            )
            self.assertIn("idx_timeline_unsummarized_event_time", plan_tl_win)
            self.assertNotIn("TEMP B-TREE", plan_tl_win.upper())

            plan_tl_noscope = _explain(
                conn,
                f"SELECT * FROM timeline WHERE session_id=? AND summarized_at='' "
                f"ORDER BY {tt} ASC, created_at ASC, id ASC LIMIT 50",
                ("sess-0",),
            )
            self.assertIn("idx_timeline_unsummarized_session_time", plan_tl_noscope)
            self.assertNotIn("TEMP B-TREE", plan_tl_noscope.upper())
        finally:
            store.close()

    async def test_chunked_in_batches_and_orphan_node_cleanup_without_n_plus_1(self) -> None:
        self.assertLessEqual(SQLITE_IN_CHUNK_SIZE, 500)
        self.assertEqual([450, 450, 150], [len(c) for c in _chunk_sequence(list(range(1050)))])

        store = MemoryStore(self.tmp_dir / "chunked_in.db")
        store.initialize()
        try:
            now = utc_now()
            # 1. Seed >1000 secret knowledge_nodes + edges + portrait_facts, verify chunked redaction
            with store._lock, store._conn:
                for i in range(1050):
                    nid = f"sec-node-{i:04d}"
                    store._conn.execute(
                        """INSERT INTO knowledge_nodes(
                               id, node_type, node_key, label, scope, session_id, group_id, created_at, updated_at
                           ) VALUES (?, 'fact', ?, ?, 'private', 's1', '', ?, ?)""",
                        (nid, f"k-{i}", f"token sk-1234567890abcdef123456_{i}", now, now),
                    )
                    store._conn.execute(
                        """INSERT INTO knowledge_edges(
                               id, source_node_id, target_node_id, relation_type,
                               scope, session_id, group_id, created_at, updated_at
                           ) VALUES (?, ?, ?, 'mentions', 'private', 's1', '', ?, ?)""",
                        (f"sec-edge-{i:04d}", nid, nid, now, now),
                    )
                    store._conn.execute(
                        """INSERT INTO portrait_facts(
                               id, person_id, dimension, normalized_claim_hash, claim_summary,
                               portrait_tier, source_scope, status, sensitivity, confidence, created_at, updated_at
                           ) VALUES (?, 'p1', 'note', ?, ?, 'stable', 'private:s1', 'active', 'normal', 0.8, ?, ?)""",
                        (f"sec-fact-{i:04d}", f"hash-{i:04d}", f"api_key=super_secret_token_{i}", now, now),
                    )
                # Keep one clean node and one clean fact to ensure no over-deletion
                store._conn.execute(
                    """INSERT INTO knowledge_nodes(
                           id, node_type, node_key, label, scope, session_id, group_id, created_at, updated_at
                       ) VALUES ('safe-node', 'topic', 'safe', '普通话题', 'private', 's1', '', ?, ?)""",
                    (now, now),
                )
                store._conn.execute(
                    """INSERT INTO portrait_facts(
                           id, person_id, dimension, normalized_claim_hash, claim_summary,
                           portrait_tier, source_scope, status, sensitivity, confidence, created_at, updated_at
                       ) VALUES ('safe-fact', 'p1', 'note', 'safe-hash', '喜欢抹茶拿铁', 'stable', 'private:s1', 'active', 'normal', 0.9, ?, ?)""",
                    (now, now),
                )

            traced_sqls: list[str] = []
            store._conn.set_trace_callback(traced_sqls.append)
            try:
                with store._lock, store._conn:
                    store._redact_legacy_auxiliary_tables_sync()
            finally:
                store._conn.set_trace_callback(None)

            self.assertEqual(
                ["safe-node"],
                [r[0] for r in store._conn.execute("SELECT id FROM knowledge_nodes").fetchall()],
            )
            self.assertEqual(
                0,
                store._conn.execute("SELECT COUNT(*) FROM knowledge_edges").fetchone()[0],
            )
            self.assertEqual(
                ["safe-fact"],
                [r[0] for r in store._conn.execute("SELECT id FROM portrait_facts").fetchall()],
            )
            # Every single DELETE ... IN (...) statement had <= 2 * SQLITE_IN_CHUNK_SIZE literals (chunked!)
            for sql in traced_sqls:
                if "IN (" in sql:
                    self.assertLessEqual(sql.count("','"), SQLITE_IN_CHUNK_SIZE * 2)

            # 2. Batch orphan knowledge_node cleanup (eliminates N+1 loop):
            #    Create 1050 orphan nodes + 10 shared nodes (with surviving edges)
            with store._lock, store._conn:
                for i in range(1050):
                    store._conn.execute(
                        """INSERT INTO knowledge_nodes(
                               id, node_type, node_key, label, scope, session_id, group_id, created_at, updated_at
                           ) VALUES (?, 'topic', ?, ?, 'private', 's1', '', ?, ?)""",
                        (f"orphan-{i:04d}", f"ok-{i}", f"孤儿节点{i}", now, now),
                    )
                for i in range(10):
                    nid = f"shared-{i:02d}"
                    store._conn.execute(
                        """INSERT INTO knowledge_nodes(
                               id, node_type, node_key, label, scope, session_id, group_id, created_at, updated_at
                           ) VALUES (?, 'topic', ?, ?, 'private', 's1', '', ?, ?)""",
                        (nid, f"sk-{i}", f"共享节点{i}", now, now),
                    )
                    store._conn.execute(
                        """INSERT INTO knowledge_edges(
                               id, source_node_id, target_node_id, relation_type,
                               scope, session_id, group_id, created_at, updated_at
                           ) VALUES (?, ?, 'safe-node', 'related_to', 'private', 's1', '', ?, ?)""",
                        (f"keep-edge-{i:02d}", nid, now, now),
                    )

            candidates = [f"orphan-{i:04d}" for i in range(1050)] + [f"shared-{i:02d}" for i in range(10)]
            orphan_select_sqls: list[str] = []
            orphan_delete_sqls: list[str] = []

            def _trace_orphan(sql: str) -> None:
                stripped = sql.strip()
                if stripped.startswith("SELECT source_node_id AS node_id FROM knowledge_edges"):
                    orphan_select_sqls.append(stripped)
                elif stripped.startswith("DELETE FROM knowledge_nodes WHERE id IN ("):
                    orphan_delete_sqls.append(stripped)

            store._conn.set_trace_callback(_trace_orphan)
            try:
                with store._lock, store._conn:
                    removed = store._delete_orphan_knowledge_nodes_sync(candidates)
            finally:
                store._conn.set_trace_callback(None)

            self.assertEqual(1050, removed)
            # 1060 candidates in chunks of 450 = 3 batched SELECTs (NOT 1060 N+1 SELECTs!)
            self.assertEqual(3, len(orphan_select_sqls), f"Expected 3 batched SELECTs, got {len(orphan_select_sqls)}")
            self.assertGreaterEqual(len(orphan_delete_sqls), 3)
            remaining_ids = {
                r[0] for r in store._conn.execute("SELECT id FROM knowledge_nodes").fetchall()
            }
            self.assertIn("safe-node", remaining_ids)
            for i in range(10):
                self.assertIn(f"shared-{i:02d}", remaining_ids)
            self.assertEqual(11, len(remaining_ids))

            # 3. Chunked mark_timeline_summarized with >1000 event IDs
            tl_ids: list[str] = []
            with store._lock, store._conn:
                for i in range(1050):
                    tid = f"tl_chunk_{i:04d}"
                    tl_ids.append(tid)
                    store._conn.execute(
                        """INSERT INTO timeline(
                               id, event_type, session_id, scope, subject_id, object_id,
                               content, occurred_at, created_at, summarized_at
                           ) VALUES (?, 'user_message', 's1', 'private', 'u1', 'u1', ?, ?, ?, '')""",
                        (tid, f"msg {i}", now, now),
                    )
            updated = await store.mark_timeline_summarized(tl_ids)
            self.assertEqual(1050, updated)
            unsumm = store._conn.execute("SELECT COUNT(*) FROM timeline WHERE summarized_at=''").fetchone()[0]
            self.assertEqual(0, unsumm)
        finally:
            store.close()

    async def test_rebind_chat_import_batch_chunks_above_500_memories_and_eliminates_n_plus_1(self) -> None:
        store = MemoryStore(self.tmp_dir / "rebind_chunked.db")
        store.initialize()
        try:
            now = utc_now()
            old_session = "qq:FriendMessage:u_old"
            new_session = "qq:FriendMessage:u_new"
            batch_id = "imp_chunk_batch"

            # Seed target private context memory (required by _private_memory_context_row_sync)
            await store.insert_memory(
                MemoryRecord(
                    id="target-ctx-mem",
                    memory_type="fact",
                    scope="private",
                    platform="qq",
                    session_id=new_session,
                    owner_bot_id="bot_new",
                    subject=EntityRef(kind="user", id="u_new", name="新用户"),
                    object=EntityRef(kind="bot", id="bot_new", name="新Bot"),
                    content="目标私聊已有记忆",
                    visibility="private_pair",
                    metadata={"owner_bot_id": "bot_new"},
                ).ensure_defaults()
            )
            with store._lock, store._conn:
                store._conn.execute(
                    """INSERT INTO chat_import_batches(
                           id, source_name, scope, session_id, platform, user_id, bot_id,
                           state, created_at, updated_at
                       ) VALUES (?, 'qq_json', 'private', ?, 'qq', 'u_old', 'bot_old', 'completed', ?, ?)""",
                    (batch_id, old_session, now, now),
                )
                # Shared node referenced by an unrelated edge (must survive rebind)
                store._conn.execute(
                    """INSERT INTO knowledge_nodes(
                           id, node_type, node_key, label, scope, session_id, group_id, created_at, updated_at
                       ) VALUES ('kn-keep-shared', 'topic', 'keep', '共享话题', 'private', ?, '', ?, ?)""",
                    (new_session, now, now),
                )
                store._conn.execute(
                    """INSERT INTO knowledge_nodes(
                           id, node_type, node_key, label, scope, session_id, group_id, created_at, updated_at
                       ) VALUES ('kn-anchor', 'topic', 'anchor', '锚点', 'private', ?, '', ?, ?)""",
                    (new_session, now, now),
                )
                store._conn.execute(
                    """INSERT INTO knowledge_edges(
                           id, source_node_id, target_node_id, relation_type,
                           scope, session_id, group_id, source_memory_id, created_at, updated_at
                       ) VALUES ('ke-anchor', 'kn-keep-shared', 'kn-anchor', 'related_to', 'private', ?, '', 'target-ctx-mem', ?, ?)""",
                    (new_session, now, now),
                )

                # Seed 520 imported memories (> SQLITE_IN_CHUNK_SIZE) with knowledge edges & orphan nodes
                for i in range(520):
                    mid = f"imp-mem-{i:04d}"
                    nid = f"kn-imp-{i:04d}"
                    store._conn.execute(
                        """INSERT INTO memories(
                               id, memory_type, scope, platform, session_id, group_id, owner_bot_id,
                               subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                               content, visibility, metadata, import_batch_id, occurred_at, created_at, updated_at
                           ) VALUES (?, 'fact', 'private', 'qq', ?, '', 'bot_old',
                                     'user', 'u_old', '旧用户', 'bot', 'bot_old', '旧Bot',
                                     ?, 'private_pair', ?, ?, ?, ?, ?)""",
                        (
                            mid,
                            old_session,
                            f"导入记忆 {i}",
                            json_dumps({"owner_bot_id": "bot_old"}),
                            batch_id,
                            now,
                            now,
                            now,
                        ),
                    )
                    store._conn.execute(
                        """INSERT INTO knowledge_nodes(
                               id, node_type, node_key, label, scope, session_id, group_id, created_at, updated_at
                           ) VALUES (?, 'topic', ?, ?, 'private', ?, '', ?, ?)""",
                        (nid, f"imp-k-{i}", f"导入主题{i}", old_session, now, now),
                    )
                    store._conn.execute(
                        """INSERT INTO knowledge_edges(
                               id, source_node_id, target_node_id, relation_type,
                               scope, session_id, group_id, source_memory_id, created_at, updated_at
                           ) VALUES (?, ?, 'kn-keep-shared', 'mentions', 'private', ?, '', ?, ?, ?)""",
                        (f"ke-imp-{i:04d}", nid, old_session, mid, now, now),
                    )
                for i in range(5):
                    store._conn.execute(
                        """INSERT INTO relationship_edges(
                               id, subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                               relation_type, scope, session_id, group_id, source_memory_id, metadata, created_at, updated_at
                           ) VALUES (?, 'user', 'u_old', '旧用户', 'bot', 'bot_old', '旧Bot',
                                     ?, 'private', ?, '', ?, '{}', ?, ?)""",
                        (f"re-imp-{i}", f"rel_{i}", old_session, f"imp-mem-{i:04d}", now, now),
                    )

            traced_kg_selects = 0

            def _trace(sql: str) -> None:
                nonlocal traced_kg_selects
                if "FROM knowledge_edges" in sql and "WHERE source_node_id" in sql:
                    traced_kg_selects += 1

            store._conn.set_trace_callback(_trace)
            try:
                counts = await store.rebind_chat_import_batch(
                    batch_id=batch_id,
                    session_id=new_session,
                    platform="qq",
                    user_id="u_new",
                    user_name="新用户",
                    bot_id="bot_new",
                    bot_name="新Bot",
                    backup_path="/tmp/fake-backup.db",
                )
            finally:
                store._conn.set_trace_callback(None)

            self.assertEqual(520, counts["memories"])
            self.assertEqual(5, counts["relationships"])
            self.assertEqual(520, counts["knowledge_edges_removed"])
            self.assertEqual(520, counts["knowledge_nodes_removed"])
            # 521 candidate nodes in 450-sized chunks -> 2 batched UNION queries, NOT 521 N+1 queries!
            self.assertLessEqual(traced_kg_selects, 4, f"Expected batched orphan check, got {traced_kg_selects}")
            # Shared node must remain intact
            self.assertIsNotNone(
                store._conn.execute("SELECT 1 FROM knowledge_nodes WHERE id='kn-keep-shared'").fetchone()
            )
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()

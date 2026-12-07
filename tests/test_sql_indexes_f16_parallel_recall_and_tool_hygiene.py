from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import random
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core import vector_search
from astrbot_plugin_memory_companion.core.atlas_service import (
    ATLAS_CACHE_FILENAME,
    AtlasService,
    _AtlasSidecarCache,
)
from astrbot_plugin_memory_companion.core.migration_livingmemory import LivingMemoryMigrator
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SearchResult,
    SessionContext,
    memory_embedding_text_hash,
)
from astrbot_plugin_memory_companion.core.query_session import (
    bind_query_tool_schema,
    offer_query_tool,
)
from astrbot_plugin_memory_companion.core.retrieval import (
    ProviderCircuitBreaker,
    RerankCircuitBreaker,
    RetrievalEngine,
    is_transient_provider_failure,
)
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import (
    MemoryStore,
    _memory_time_sql,
    _pack_embedding_vector,
    _timeline_time_sql,
    _unpack_embedding_vector,
)
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


def _explain(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> str:
    return " | ".join(
        str(row[3])
        for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    )


def _make_record(
    memory_id: str,
    *,
    content: str = "测试记忆内容",
    scope: str = "group",
    session_id: str = "qq:GroupMessage:g1",
    group_id: str = "g1",
    user_id: str = "u1",
    bot_id: str = "b1",
    persona_id: str = "p1",
    visibility: str = "group_public",
    memory_type: str = "fact",
    metadata: dict | None = None,
    tags: list[str] | None = None,
) -> MemoryRecord:
    meta = {"owner_bot_id": bot_id, "persona_id": persona_id}
    if metadata:
        meta.update(metadata)
    return MemoryRecord(
        id=memory_id,
        memory_type=memory_type,
        scope=scope,
        platform="qq",
        session_id=session_id,
        group_id=group_id,
        subject=EntityRef(kind="user", id=user_id, name=f"用户{user_id}"),
        object=EntityRef(
            kind="group" if scope == "group" else "bot",
            id=group_id if scope == "group" else bot_id,
            name="目标",
        ),
        content=content,
        visibility=visibility,
        lifecycle="stable_memory",
        review_status="auto",
        validity_status="active",
        importance=0.8,
        confidence=0.9,
        metadata=meta,
        tags=list(tags or []),
    ).ensure_defaults()


class _FakeTool:
    def __init__(
        self,
        name: str,
        *,
        description: str = "tool",
        parameters: dict | None = None,
        handler: object | None = None,
        handler_module_path: str = "memory.test.main",
        active: bool = True,
    ) -> None:
        self.name = name
        self.description = description
        self.parameters = deepcopy(parameters) if parameters is not None else {}
        self.handler = handler
        self.handler_module_path = handler_module_path
        self.active = active


class _FakeToolSet:
    def __init__(self, tools: list[_FakeTool]) -> None:
        self.tools = list(tools)

    def names(self) -> list[str]:
        return [tool.name for tool in self.tools]

    def get_tool(self, name: str) -> _FakeTool | None:
        return next((tool for tool in self.tools if tool.name == name), None)


def _tools_hash(toolset: _FakeToolSet) -> str:
    payload = [
        {
            "name": tool.name,
            "active": bool(getattr(tool, "active", True)),
            "description": getattr(tool, "description", ""),
            "parameters": getattr(tool, "parameters", {}),
        }
        for tool in toolset.tools
    ]
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


class SqlIndexesF16AndPragmaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_covering_and_composite_indexes_eqp_no_full_scan(self) -> None:
        store = MemoryStore(self.tmp_dir / "eqp_perf.db")
        store.initialize()
        try:
            conn = store._conn
            with store._lock, conn:
                for i in range(400):
                    conn.execute(
                        """INSERT INTO memories(
                               id, memory_type, scope, platform, session_id, group_id, owner_bot_id,
                               subject_kind, subject_id, subject_name, object_kind, object_id, object_name,
                               subject_person_id, identity_assurance, visibility, reality_level,
                               content, validity_status, lifecycle, review_status, importance,
                               occurred_at, created_at, updated_at, source_plugin
                           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            f"m-{i:04d}",
                            "user_profile" if i % 20 == 0 else ("core_memory" if i % 40 == 0 else "fact"),
                            "group" if i % 2 == 0 else "private",
                            "qq",
                            f"sess-{i % 8}",
                            f"g-{i % 8}" if i % 2 == 0 else "",
                            "b1",
                            "user",
                            f"u-{i % 16}",
                            "U",
                            "bot",
                            "b1",
                            "B",
                            f"p-{i % 8}",
                            "explicit_linked",
                            "group_public" if i % 2 == 0 else "private_pair",
                            "real_user_fact",
                            f"记忆内容 {i}",
                            "active",
                            "stable_memory",
                            "auto",
                            0.5 + (i % 5) * 0.1,
                            f"2026-11-{(i % 28) + 1:02d}T10:{i % 60:02d}:00+00:00",
                            f"2026-11-{(i % 28) + 1:02d}T10:{i % 60:02d}:00+00:00",
                            f"2026-11-{(i % 28) + 1:02d}T10:{i % 60:02d}:00+00:00",
                            "memory_companion",
                        ),
                    )
                    conn.execute(
                        """INSERT INTO memory_embeddings(
                               memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at
                           ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (
                            f"m-{i:04d}",
                            "primary_embed" if i % 4 != 0 else "alt_provider",
                            f"h-{i}",
                            4096 if i % 4 != 0 else 1536,
                            b"\x00" * 16,
                            "2026-11-29T00:00:00Z",
                            "2026-11-29T00:00:00Z",
                        ),
                    )
                    conn.execute(
                        """INSERT INTO injection_logs(
                               id, session_id, user_id, bot_id, scope, query,
                               selected_memory_ids, blocked_reasons, retrieval_info, injection_chars, created_at
                           ) VALUES (?, ?, 'u1', 'b1', 'group', 'q', '[]', '[]', '{}', 100, ?)""",
                        (
                            f"inj-{i:04d}",
                            f"sess-{i % 8}",
                            f"2026-11-{(i % 28) + 1:02d}T10:{i % 60:02d}:00+00:00",
                        ),
                    )
                    conn.execute(
                        """INSERT INTO timeline(
                               id, event_type, session_id, scope, subject_id, object_id,
                               content, occurred_at, created_at, summarized_at
                           ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (
                            f"tl-{i:04d}",
                            "user_message",
                            f"sess-{i % 8}",
                            "group" if i % 2 == 0 else "private",
                            f"u-{i % 16}",
                            f"g-{i % 8}",
                            f"消息 {i}",
                            f"2026-11-{(i % 28) + 1:02d}T10:{i % 60:02d}:00+00:00",
                            f"2026-11-{(i % 28) + 1:02d}T10:{i % 60:02d}:00+00:00",
                            "" if i >= 380 else "2026-11-29T00:00:00Z",
                        ),
                    )
                conn.execute("ANALYZE")

            emb_indexes = store._table_index_names_sync("memory_embeddings")
            inj_indexes = store._table_index_names_sync("injection_logs")
            self.assertIn("idx_memory_embeddings_provider_dim", emb_indexes)
            self.assertIn("idx_injection_logs_session_created", inj_indexes)

            # 1. Atlas summary & vector dimension probes must use covering index, never full table scan.
            plan_grouped = _explain(
                conn,
                "SELECT provider_id, dimension, COUNT(*) AS cnt FROM memory_embeddings GROUP BY provider_id, dimension",
            )
            self.assertIn("COVERING INDEX idx_memory_embeddings_provider_dim", plan_grouped)
            self.assertNotIn("TEMP B-TREE", plan_grouped.upper())

            plan_top_provider_dim = _explain(
                conn,
                "SELECT provider_id, dimension, COUNT(*) AS cnt FROM memory_embeddings "
                "WHERE dimension > 0 GROUP BY provider_id, dimension ORDER BY cnt DESC LIMIT 1",
            )
            self.assertIn("COVERING INDEX idx_memory_embeddings_provider_dim", plan_top_provider_dim)

            plan_by_provider = _explain(
                conn,
                "SELECT dimension, COUNT(*) AS cnt FROM memory_embeddings "
                "WHERE provider_id = ? AND dimension > 0 GROUP BY dimension ORDER BY cnt DESC LIMIT 1",
                ("primary_embed",),
            )
            self.assertIn("COVERING INDEX idx_memory_embeddings_provider_dim", plan_by_provider)

            plan_by_dim = _explain(
                conn,
                "SELECT dimension, COUNT(*) AS cnt FROM memory_embeddings "
                "WHERE dimension > 0 GROUP BY dimension ORDER BY cnt DESC",
            )
            self.assertIn("COVERING INDEX idx_memory_embeddings_provider_dim", plan_by_dim)

            # 2. injection_logs session lookup must use composite index without temp B-tree or SCAN.
            plan_inj = _explain(
                conn,
                "SELECT * FROM injection_logs WHERE 1=1 AND session_id=? ORDER BY created_at DESC LIMIT 20",
                ("sess-0",),
            )
            self.assertIn("idx_injection_logs_session_created", plan_inj)
            self.assertNotIn("SCAN injection_logs", plan_inj)
            self.assertNotIn("TEMP B-TREE", plan_inj.upper())

            # 3. Verify zero hot-query regressions on memories & timeline after index slimming.
            mt = _memory_time_sql(include_updated=False)
            mtu = _memory_time_sql(include_updated=True)
            tt = _timeline_time_sql()
            recallable = store._recallable_memory_sql()
            for label, sql, params in (
                (
                    "profile_domain",
                    "SELECT * FROM memories WHERE memory_type IN ('user_profile','user_preference') "
                    "AND platform='qq' AND subject_kind='user' AND subject_id=? AND scope='private' "
                    "AND lifecycle!='archived'",
                    ("u-1",),
                ),
                (
                    "core_memory",
                    "SELECT * FROM memories WHERE memory_type='core_memory' AND lifecycle!='archived'",
                    (),
                ),
                (
                    "cw_session",
                    f"SELECT * FROM memories WHERE lifecycle!='archived' AND {recallable} "
                    f"AND session_id=? ORDER BY importance DESC, {mtu} DESC LIMIT 50",
                    ("sess-0",),
                ),
                (
                    "cw_person",
                    f"SELECT * FROM memories WHERE lifecycle!='archived' AND {recallable} "
                    "AND scope='private' AND visibility='private_pair' AND subject_person_id=? "
                    f"AND identity_assurance='explicit_linked' ORDER BY importance DESC, {mtu} DESC LIMIT 50",
                    ("p-1",),
                ),
                (
                    "mat_imp",
                    f"SELECT * FROM memories WHERE is_archive_ref=0 AND lifecycle!='archived' "
                    f"ORDER BY importance DESC, {mt} DESC LIMIT 100",
                    (),
                ),
                (
                    "tl_session_scope",
                    f"SELECT * FROM timeline WHERE COALESCE(checkpoint_discarded_at,'')='' "
                    f"AND scope=? AND session_id=? ORDER BY {tt} DESC, created_at DESC, id DESC LIMIT 20",
                    ("group", "sess-0"),
                ),
            ):
                plan = _explain(conn, sql, params)
                self.assertIn("SEARCH", plan, f"{label} regressed to SCAN: {plan}")

            # 4. AtlasService overview aggregates identical provider & dimension counts via covering index.
            atlas_service = AtlasService(store)
            try:
                summary = atlas_service._get_overview_sync()
                self.assertEqual(400, summary["embedding_count"])
                self.assertEqual(300, summary["embedding_providers"]["primary_embed"])
                self.assertEqual(100, summary["embedding_providers"]["alt_provider"])
                self.assertEqual(300, summary["embedding_dimensions"]["4096"])
                self.assertEqual(100, summary["embedding_dimensions"]["1536"])
                self.assertEqual(4096, summary["embedding_dim"])
            finally:
                atlas_service.shutdown()
        finally:
            store.close()

    def test_redundant_indexes_dropped_idempotently_and_pragmas_consistent(self) -> None:
        db_path = self.tmp_dir / "slim_indexes.db"
        store = MemoryStore(db_path)
        store.initialize()
        legacy_redundant = (
            "idx_memories_reality",
            "idx_memories_visibility",
            "idx_memories_candidate",
            "idx_memories_scope_session",
            "idx_memories_updated_at",
            "idx_memories_archive_ref",
            "idx_memories_subject_person",
            "idx_memories_type_review_created",
            "idx_memories_profile_domain",
            "idx_timeline_scope_recent",
            "idx_timeline_session_recent",
            "idx_timeline_retention",
        )
        # Re-create legacy redundant indexes to simulate pre-upgrade DB.
        with store._lock, store._conn:
            store._conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_reality ON memories(reality_level, memory_type, occurred_at)")
            store._conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_visibility ON memories(visibility, review_status, lifecycle)")
            store._conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_candidate ON memories(importance DESC, occurred_at DESC, id)")
            store._conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_scope_session ON memories(scope, session_id, group_id, subject_id, object_id)")
            store._conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_updated_at ON memories(updated_at)")
            store._conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_archive_ref ON memories(is_archive_ref, source_plugin)")
            store._conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_subject_person ON memories(subject_person_id, identity_assurance, visibility, lifecycle)")
            store._conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_type_review_created ON memories(memory_type, review_status, created_at DESC)")
            store._conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_profile_domain ON memories(platform, subject_kind, subject_id, object_kind, object_id, scope, group_id, visibility, memory_type, lifecycle)")
            store._conn.execute("CREATE INDEX IF NOT EXISTS idx_timeline_scope_recent ON timeline(scope, occurred_at DESC)")
            store._conn.execute("CREATE INDEX IF NOT EXISTS idx_timeline_session_recent ON timeline(session_id, occurred_at DESC, created_at DESC)")
            store._conn.execute("CREATE INDEX IF NOT EXISTS idx_timeline_retention ON timeline(occurred_at, created_at) WHERE summarized_at!=''")
        store.close()

        upgraded = MemoryStore(db_path)
        upgraded.initialize()
        try:
            all_explicit = {
                row[0]
                for row in upgraded._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"
                ).fetchall()
            }
            for idx in legacy_redundant:
                self.assertNotIn(idx, all_explicit)
            mem_explicit = [
                row[0]
                for row in upgraded._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='memories' AND sql IS NOT NULL"
                ).fetchall()
            ]
            tl_explicit = [
                row[0]
                for row in upgraded._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='timeline' AND sql IS NOT NULL"
                ).fetchall()
            ]
            self.assertLessEqual(len(mem_explicit), 25)
            # Also cover withdraw lookup, unsummarized retention and all-scope pagination.
            self.assertLessEqual(len(tl_explicit), 19)
            self.assertIn("idx_timeline_retention_prune", tl_explicit)

            # Verify consistent SQLite PRAGMAs on main connection.
            self.assertGreaterEqual(int(upgraded._conn.execute("PRAGMA busy_timeout").fetchone()[0]), 3000)
            self.assertEqual(2, int(upgraded._conn.execute("PRAGMA temp_store").fetchone()[0]))
            self.assertEqual(1, int(upgraded._conn.execute("PRAGMA synchronous").fetchone()[0]))
            self.assertEqual(500, int(upgraded._conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0]))
        finally:
            upgraded.close()

        # Verify consistent SQLite PRAGMAs on _AtlasSidecarCache sidecar DB.
        cache_store = _AtlasSidecarCache(self.tmp_dir / ATLAS_CACHE_FILENAME)
        try:
            cache_conn = cache_store._get_conn(create=True)
            assert cache_conn is not None
            self.assertGreaterEqual(int(cache_conn.execute("PRAGMA busy_timeout").fetchone()[0]), 3000)
            self.assertEqual(2, int(cache_conn.execute("PRAGMA temp_store").fetchone()[0]))
            self.assertEqual(1, int(cache_conn.execute("PRAGMA synchronous").fetchone()[0]))
            self.assertEqual(500, int(cache_conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0]))
        finally:
            cache_store.close()

    async def test_float16_compaction_halves_storage_with_sub_001_cosine_accuracy(self) -> None:
        store = MemoryStore(self.tmp_dir / "f16_compact.db")
        store.initialize()
        try:
            rng = random.Random(20261205)
            dim = 512

            def _unit_vec() -> list[float]:
                raw = [rng.gauss(0.0, 1.0) for _ in range(dim)]
                norm = math.sqrt(sum(v * v for v in raw))
                return [v / norm for v in raw]

            query_vec = _unit_vec()
            orig_vecs: dict[str, list[float]] = {}
            now = datetime.now(timezone.utc).isoformat()
            for idx in range(20):
                rec = _make_record(f"f16-{idx:02d}", content=f"半精度向量精度验证 {idx}")
                store._insert_memory_sync(rec)
                vec = _unit_vec()
                orig_vecs[rec.id] = vec
                blob32 = _pack_embedding_vector(vec, precision="float32")
                self.assertEqual(dim * 4, len(blob32))
                with store._lock, store._conn:
                    store._conn.execute(
                        """INSERT INTO memory_embeddings(
                               memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at
                           ) VALUES (?, 'p_f16', ?, ?, ?, ?, ?)""",
                        (rec.id, memory_embedding_text_hash(rec, max_chars=1200), dim, blob32, now, now),
                    )

            report = await store.optimize_and_shrink(
                target_precision="float16",
                transcode_limit=100,
                run_full_vacuum=False,
            )
            self.assertTrue(report.get("ok", True))
            self.assertEqual(20, int(report["transcode"]["transcoded"]))

            rows = store._conn.execute(
                "SELECT memory_id, dimension, vector FROM memory_embeddings WHERE provider_id='p_f16'"
            ).fetchall()
            self.assertEqual(20, len(rows))
            max_cos_diff = 0.0
            for row in rows:
                mid = str(row["memory_id"])
                blob = row["vector"]
                self.assertEqual(dim * 2, len(blob))
                unpacked = _unpack_embedding_vector(blob, dimension=dim)
                orig = orig_vecs[mid]
                cos32 = math.fsum(a * b for a, b in zip(query_vec, orig)) / (
                    math.hypot(*query_vec) * math.hypot(*orig)
                )
                cos16 = math.fsum(a * b for a, b in zip(query_vec, unpacked)) / (
                    math.hypot(*query_vec) * math.hypot(*unpacked)
                )
                max_cos_diff = max(max_cos_diff, abs(cos32 - cos16))
            self.assertLess(max_cos_diff, 0.001)
        finally:
            store.close()


class SyncOffloadParallelRecallAndMemoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_livingmemory_repair_offloads_sqlite_reads_to_worker_thread(self) -> None:
        store = MemoryStore(self.tmp_dir / "lm_offload.db")
        store.initialize()
        try:
            source_db = self.tmp_dir / "livingmemory.db"
            conn = sqlite3.connect(str(source_db))
            try:
                conn.execute(
                    "CREATE TABLE documents (id INTEGER PRIMARY KEY, doc_id TEXT, text TEXT, metadata TEXT, created_at TEXT)"
                )
                conn.execute(
                    "INSERT INTO documents(id, doc_id, text, metadata, created_at) VALUES (1, 'doc-1', '修复后的原文内容', '{\"session_id\": \"qq:GroupMessage:g1\"}', '2026-11-29T00:00:00Z')"
                )
                conn.commit()
            finally:
                conn.close()

            migrator = LivingMemoryMigrator(store, ROOT, self.tmp_dir)
            loop_thread_id = threading.get_ident()
            worker_thread_ids: list[int] = []
            orig_collect = migrator._collect_repair_payloads_sync

            def _tracked_collect(path: Path, candidates: list[dict]):
                worker_thread_ids.append(threading.get_ident())
                return orig_collect(path, candidates)

            with (
                patch.object(
                    migrator,
                    "preview",
                    return_value={"candidates": [{"path": str(source_db)}]},
                ),
                patch.object(
                    store,
                    "list_livingmemory_content_repair_candidates",
                    AsyncMock(return_value=[{"id": "mem-1", "content": "1", "metadata": {"source_table": "documents", "source_row_id": 1}}]),
                ),
                patch.object(
                    store,
                    "update_livingmemory_import_payload",
                    AsyncMock(return_value=True),
                ),
                patch.object(migrator, "_collect_repair_payloads_sync", side_effect=_tracked_collect),
            ):
                report = await migrator.repair_imported_content()

            self.assertEqual(1, len(worker_thread_ids))
            self.assertNotEqual(loop_thread_id, worker_thread_ids[0])
            self.assertEqual(1, report["updated"])
        finally:
            store.close()

    async def test_rank_candidates_parallelizes_embedding_with_graph_bundle_weights_and_mood(self) -> None:
        store = MemoryStore(self.tmp_dir / "parallel_rank.db")
        store.initialize()
        try:
            rec = _make_record("m-par-1", content="一起去京都喝抹茶拿铁")
            await store.insert_memory(rec)
            ctx = SessionContext(
                session_id="qq:GroupMessage:g1",
                scope="group",
                platform="qq",
                user_id="u1",
                group_id="g1",
                bot_id="b1",
                persona_id="p1",
                message_text="京都抹茶拿铁",
            )

            async def _slow_embed(text: str) -> list[float]:
                await asyncio.sleep(0.08)
                return [1.0, 0.0]

            provider = SimpleNamespace(get_embedding=_slow_embed)
            engine = RetrievalEngine(
                store,
                VisibilityPolicy(),
                embedding_enabled=True,
                embedding_provider=provider,
                embedding_provider_id="par-emb",
                query_vector_cache_ttl_seconds=0.0,
                knowledge_graph_enabled=True,
            )

            orig_bundle = store.list_retrieval_candidate_bundle
            orig_weights = store.all_person_weights_map

            async def _slow_rel(*args, **kwargs):
                await asyncio.sleep(0.05)
                return ["抹茶"]

            async def _slow_bundle(*args, **kwargs):
                await asyncio.sleep(0.05)
                return await orig_bundle(*args, **kwargs)

            async def _slow_weights(*args, **kwargs):
                await asyncio.sleep(0.08)
                return await orig_weights(*args, **kwargs)

            async def _slow_mood(*args, **kwargs):
                await asyncio.sleep(0.08)
                return None

            with (
                patch.object(store, "related_knowledge_terms", side_effect=_slow_rel),
                patch.object(store, "list_retrieval_candidate_bundle", side_effect=_slow_bundle),
                patch.object(store, "all_person_weights_map", side_effect=_slow_weights),
                patch.object(engine, "_emotion_retrieval_mood", side_effect=_slow_mood),
            ):
                t0 = time.perf_counter()
                results, _ = await engine._rank_candidates("京都抹茶拿铁", ctx)
                elapsed = time.perf_counter() - t0

            # Serial sum would be >= 0.08 + (0.05+0.05) + 0.08 + 0.08 = 0.34s.
            # Concurrent wave finishes near max branch (~0.10-0.22s).
            self.assertLess(elapsed, 0.28, f"Expected parallel wave, took {elapsed:.3f}s")
            self.assertTrue(any(item.memory.id == "m-par-1" for item in results))
        finally:
            store.close()

    async def test_inject_memories_turn_local_memoization_and_async_mark_injected(self) -> None:
        service = MemoryCompanionService(
            context=None,
            config={
                "retrieval": {"embedding_enabled": False},
                "memory_capture": {"enabled": False},
                "core_memory": {"enabled": True},
            },
            plugin_root=ROOT,
            data_dir=self.tmp_dir,
        )
        try:
            await service.initialize_database()
            service._p5_gate = AsyncMock(return_value={"ok": True})
            ctx = SessionContext(
                session_id="qq:FriendMessage:u1",
                scope="private",
                platform="qq",
                user_id="u1",
                bot_id="b1",
                persona_id="p1",
                message_id="turn-memo-1",
                message_text="帮我回忆一下我之前在蓝瓶咖啡喝了什么手冲咖啡",
            )
            core_rec = _make_record(
                "core-1",
                scope="private",
                session_id="qq:FriendMessage:u1",
                group_id="",
                visibility="private_pair",
                memory_type="core_memory",
                content="用户喜欢手冲浅烘咖啡",
                metadata={
                    "core_memory": True,
                    "core_enabled": True,
                    "core_label": "coffee_pref",
                    "core_scope": "private",
                    "target_id": "u1",
                },
            )
            fact_rec = _make_record(
                "fact-1",
                scope="private",
                session_id="qq:FriendMessage:u1",
                group_id="",
                visibility="private_pair",
                memory_type="fact",
                content="上次去蓝瓶咖啡喝了耶加雪菲手冲咖啡",
            )
            await service.store.insert_memory(core_rec)
            await service.store.insert_memory(fact_rec)

            req = SimpleNamespace(
                system_prompt="系统提示",
                prompt=ctx.message_text,
                contexts=[],
                extra_user_content_parts=[],
            )
            event = SimpleNamespace()

            mark_gate = asyncio.Event()
            mark_called: list[list[str]] = []
            orig_mark = service.store.mark_injected

            async def _gated_mark(ids: list[str]):
                mark_called.append(list(ids))
                await mark_gate.wait()
                return await orig_mark(ids)

            with (
                patch.object(service.store, "memory_revision", wraps=service.store.memory_revision) as rev_spy,
                patch.object(service, "core_memories_for_context", wraps=service.core_memories_for_context) as core_spy,
                patch.object(service.store, "mark_injected", side_effect=_gated_mark),
            ):
                # inject_memories must return BEFORE _gated_mark finishes (fire-and-forget!).
                try:
                    await asyncio.wait_for(service.inject_memories(ctx, req, event=event), timeout=3.0)
                    self.assertEqual(1, rev_spy.call_count)
                    self.assertEqual(1, core_spy.call_count)
                finally:
                    mark_gate.set()
                await service.flush_hook_persistence()
                self.assertTrue(mark_called)
        finally:
            await service.aclose()


class CacheCircuitBreakerRerankAndToolHygieneTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        vector_search.clear_shared_query_embedding_cache()

    def tearDown(self) -> None:
        vector_search.clear_shared_query_embedding_cache()
        self._tmp.cleanup()

    async def test_query_embedding_30s_cache_normalizes_and_dedupes_concurrent_calls(self) -> None:
        store = MemoryStore(self.tmp_dir / "emb_cache.db")
        store.initialize()
        try:
            call_count = 0

            async def _slow_embed(text: str) -> list[float]:
                nonlocal call_count
                call_count += 1
                await asyncio.sleep(0.05)
                return [0.6, 0.8]

            provider = SimpleNamespace(get_embedding=_slow_embed)
            eng1 = RetrievalEngine(
                store,
                VisibilityPolicy(),
                embedding_enabled=True,
                embedding_provider=provider,
                embedding_provider_id="primary_embed",
                query_vector_cache_ttl_seconds=30.0,
            )
            eng2 = RetrievalEngine(
                store,
                VisibilityPolicy(),
                embedding_enabled=True,
                embedding_provider=provider,
                embedding_provider_id="primary_embed",
                query_vector_cache_ttl_seconds=30.0,
            )
            self.assertEqual(30.0, eng1.query_vector_cache_ttl_seconds)
            svc = MemoryCompanionService(context=None, config={}, plugin_root=ROOT, data_dir=self.tmp_dir)
            try:
                svc_engine = await svc._retrieval_engine(
                    SessionContext(
                        session_id="qq:GroupMessage:g1",
                        scope="group",
                        platform="qq",
                        user_id="u1",
                        group_id="g1",
                        bot_id="b1",
                    )
                )
                self.assertEqual(30.0, svc_engine.query_vector_cache_ttl_seconds)
            finally:
                await svc.aclose()

            # Concurrent callers with different whitespace/casing share ONE in-flight HTTP call.
            v1, v2 = await asyncio.gather(
                eng1._call_embedding_provider("  Hello   World  "),
                eng2._call_embedding_provider("hello world"),
            )
            self.assertEqual(1, call_count)
            self.assertEqual(v1, v2)

            # Subsequent repeat within 30s hits cache without any HTTP call.
            v3 = await eng2._call_embedding_provider("HELLO\tWORLD")
            self.assertEqual(1, call_count)
            self.assertEqual(v1, v3)
        finally:
            store.close()

    async def test_503_exponential_circuit_breaker_fast_fails_to_bm25(self) -> None:
        # 1. Verify exponential backoff 30s -> 60s -> 120s and reset on success.
        breaker = ProviderCircuitBreaker(
            failure_threshold=2,
            cooldown_seconds=30.0,
            max_cooldown_seconds=120.0,
        )
        self.assertTrue(is_transient_provider_failure(RuntimeError("HTTP 503 Service Unavailable")))
        self.assertTrue(is_transient_provider_failure(asyncio.TimeoutError()))

        breaker.record_failure("prov_a", now=100.0)
        self.assertEqual((True, False), breaker.allow_request("prov_a", now=101.0))
        breaker.record_failure("prov_a", now=102.0)  # trip 1 -> +30s (132.0)
        self.assertEqual((False, False), breaker.allow_request("prov_a", now=131.0))
        self.assertEqual((True, True), breaker.allow_request("prov_a", now=132.0))

        breaker.record_failure("prov_a", is_probe=True, now=133.0)  # trip 2 -> +60s (193.0)
        self.assertEqual((False, False), breaker.allow_request("prov_a", now=192.0))
        self.assertEqual((True, True), breaker.allow_request("prov_a", now=193.0))

        breaker.record_failure("prov_a", is_probe=True, now=194.0)  # trip 3 -> +120s (314.0)
        self.assertEqual((False, False), breaker.allow_request("prov_a", now=313.0))
        self.assertEqual((True, True), breaker.allow_request("prov_a", now=314.0))

        breaker.record_success("prov_a")
        self.assertEqual((True, False), breaker.allow_request("prov_a", now=315.0))

        # 2. Verify RetrievalEngine fast-fails embedding to local BM25/FTS when circuit opens.
        store = MemoryStore(self.tmp_dir / "emb_breaker.db")
        store.initialize()
        try:
            rec = _make_record("bm25-hit", content="周六约好去吃博多豚骨拉面")
            await store.insert_memory(rec)
            ctx = SessionContext(
                session_id="qq:GroupMessage:g1",
                scope="group",
                platform="qq",
                user_id="u1",
                group_id="g1",
                bot_id="b1",
                persona_id="p1",
                message_text="博多豚骨拉面",
            )
            calls = 0

            async def _fail_503(text: str) -> list[float]:
                nonlocal calls
                calls += 1
                raise RuntimeError("Error code: 503 - Service Unavailable")

            emb_breaker = RerankCircuitBreaker(
                failure_threshold=2, cooldown_seconds=30.0, max_cooldown_seconds=120.0
            )
            provider = SimpleNamespace(get_embedding=_fail_503)
            for idx in range(3):
                eng = RetrievalEngine(
                    store,
                    VisibilityPolicy(),
                    embedding_enabled=True,
                    embedding_provider=provider,
                    embedding_provider_id="primary_embed",
                    embedding_circuit_breaker=emb_breaker,
                    knowledge_graph_enabled=False,
                )
                results, _ = await eng._rank_candidates(f"博多豚骨拉面 {idx}", ctx)
                self.assertTrue(any(r.memory.id == "bm25-hit" for r in results))
            self.assertEqual(2, calls)
            self.assertEqual("embedding_circuit_open", eng._rank_path_info["embedding_reason"])
            self.assertEqual("local_fts_keyword", eng._rank_path_info["embedding_fallback"])
        finally:
            store.close()

    async def test_prefused_rerank_budget_preserves_vector_and_bm25_specialists(self) -> None:
        captured_docs: list[str] = []

        class _CaptureRerankProvider:
            async def rerank(self, *, query: str, documents: list[str], top_n: int | None = None):
                captured_docs.clear()
                captured_docs.extend(documents)
                return SimpleNamespace(
                    results=[
                        SimpleNamespace(index=i, relevance_score=1.0 - i * 0.02)
                        for i in range(len(documents))
                    ]
                )

        ranked: list[SearchResult] = []
        for idx in range(28):
            reason = "hybrid"
            if idx == 21:
                reason = "vec=0.985"
            elif idx == 24:
                reason = "bm25=9.500"
            ranked.append(
                SearchResult(
                    memory=_make_record(f"cand-{idx:02d}", content=f"候选记录内容 #{idx:02d}"),
                    score=1.0 - idx * 0.02,
                    reason=reason,
                )
            )
        engine = RetrievalEngine(
            None,
            None,
            retrieval_mode="rerank",
            rerank_provider=_CaptureRerankProvider(),
            rerank_provider_id="primary_rerank",
            rerank_candidate_multiplier=5,
            rerank_candidate_limit=32,
            rerank_prefusion_window=16,
            knowledge_graph_enabled=False,
        )
        out = await engine._maybe_rerank_results("查询", ranked, final_limit=6)
        self.assertLessEqual(len(captured_docs), 16)
        self.assertEqual(28, len(out))
        self.assertTrue(any("#21" in doc for doc in captured_docs), "high-vector specialist dropped")
        self.assertTrue(any("#24" in doc for doc in captured_docs), "high-BM25 specialist dropped")
        self.assertGreater(int(engine.last_path_info.get("rerank_prefused_trimmed", 0)), 0)

    async def test_group_tool_hygiene_and_stable_query_tool_registration(self) -> None:
        path = "memory.test.main"

        def _build_tools() -> _FakeToolSet:
            tools = [
                _FakeTool(name="memory_companion_" + op, description=f"{op} tool", handler_module_path=path)
                for op in ("recall", "sources", "navigate", "events")
            ]
            wrapper = _FakeTool(name="memory_companion_query", description="raw", handler_module_path=path)
            manager = SimpleNamespace(get_func=lambda name: wrapper if name == wrapper.name else None)
            assert bind_query_tool_schema(manager, path)
            tools.append(wrapper)
            tools.append(_FakeTool(name="memory_companion_remember", description="remember", handler_module_path=path))
            tools.append(_FakeTool(name="memory_companion_core_memory", description="core", handler_module_path=path))
            return _FakeToolSet(tools)

        service = MemoryCompanionService(
            context=None,
            config={
                "retrieval": {"embedding_enabled": False},
                "memory_capture": {"enabled": False},
                "memory_tools": {"allow_group_remember": False},
            },
            plugin_root=ROOT,
            data_dir=self.tmp_dir,
        )
        try:
            service.capture = None
            service._reply_chain_for_event = AsyncMock(return_value=None)
            service.inject_memories = AsyncMock()

            shared_tools = _build_tools()
            group_event = SimpleNamespace(
                unified_msg_origin="qq:GroupMessage:g100",
                message_str="今天吃什么",
                get_platform_name=lambda: "qq",
                get_group_id=lambda: "g100",
                get_sender_id=lambda: "u200",
                get_sender_name=lambda: "群友",
                get_self_id=lambda: "b1",
                get_message_str=lambda: "今天吃什么",
                message_obj=SimpleNamespace(message_id="gm-1", message_str="今天吃什么"),
            )
            group_req = SimpleNamespace(
                system_prompt="系统基础提示",
                prompt="今天吃什么",
                contexts=[],
                extra_user_content_parts=[],
                func_tool=shared_tools,
            )
            await service.handle_llm_request(group_event, group_req)

            # Group with allow_group_remember=False: remember tool & contract omitted; shared toolset untouched.
            self.assertNotIn("memory_companion_remember", group_req.func_tool.names())
            self.assertNotIn("<MemoryCompanion-Remember-Tool-Contract>", group_req.system_prompt)
            self.assertIn("memory_companion_remember", shared_tools.names())
            self.assertIn("memory_companion_query", group_req.func_tool.names())

            # Query tool registration remains byte-identical when event is None vs present (no mid-session flip).
            group_ctx = SessionContext(
                session_id="qq:GroupMessage:g100",
                scope="group",
                platform="qq",
                user_id="u200",
                group_id="g100",
                bot_id="b1",
                message_text="今天吃什么",
            )
            req_with_event = SimpleNamespace(func_tool=_build_tools(), system_prompt="base")
            req_no_event = SimpleNamespace(func_tool=_build_tools(), system_prompt="base")
            offer_query_tool(service, req_with_event, group_ctx, SimpleNamespace())
            offer_query_tool(service, req_no_event, group_ctx, None)
            self.assertIn("memory_companion_query", req_with_event.func_tool.names())
            self.assertIn("memory_companion_query", req_no_event.func_tool.names())
            self.assertEqual(_tools_hash(req_with_event.func_tool), _tools_hash(req_no_event.func_tool))

            # Private scope still exposes memory_companion_remember and its contract.
            priv_event = SimpleNamespace(
                unified_msg_origin="qq:FriendMessage:u200",
                message_str="帮我记住周日体检",
                get_platform_name=lambda: "qq",
                get_group_id=lambda: "",
                get_sender_id=lambda: "u200",
                get_sender_name=lambda: "用户",
                get_self_id=lambda: "b1",
                get_message_str=lambda: "帮我记住周日体检",
                message_obj=SimpleNamespace(message_id="pm-1", message_str="帮我记住周日体检"),
            )
            priv_req = SimpleNamespace(
                system_prompt="系统基础提示",
                prompt="帮我记住周日体检",
                contexts=[],
                extra_user_content_parts=[],
                func_tool=_build_tools(),
            )
            await service.handle_llm_request(priv_event, priv_req)
            self.assertIn("memory_companion_remember", priv_req.func_tool.names())
            self.assertIn("<MemoryCompanion-Remember-Tool-Contract>", priv_req.system_prompt)

            # Group with allow_group_remember=True exposes remember tool & contract.
            service.config.raw.setdefault("memory_tools", {})["allow_group_remember"] = True
            group_req_allowed = SimpleNamespace(
                system_prompt="系统基础提示",
                prompt="记一下群公告",
                contexts=[],
                extra_user_content_parts=[],
                func_tool=_build_tools(),
            )
            await service.handle_llm_request(group_event, group_req_allowed)
            self.assertIn("memory_companion_remember", group_req_allowed.func_tool.names())
            self.assertIn("<MemoryCompanion-Remember-Tool-Contract>", group_req_allowed.system_prompt)
        finally:
            await service.aclose()

    def test_hook6_fts_purity_keeps_internal_metadata_out_of_tags(self) -> None:
        store = MemoryStore(self.tmp_dir / "hook6_fts.db")
        store.initialize()
        try:
            rec = _make_record(
                "fts-pure-1",
                content="在滨海公园散步看日落",
                metadata={"owner_bot_id": "b1", "persona_id": "p1", "source_trace_id": "trace-xyz-999"},
                tags=["散步", "日落"],
            )
            store._insert_memory_sync(rec)
            row = store._conn.execute("SELECT tags, metadata FROM memories WHERE id='fts-pure-1'").fetchone()
            self.assertNotIn("trace-xyz-999", str(row["tags"]))
            self.assertIn("trace-xyz-999", str(row["metadata"]))
            fts_rows = store._conn.execute(
                "SELECT rowid FROM memory_fts WHERE memory_fts MATCH 'trace'"
            ).fetchall()
            self.assertEqual([], fts_rows)
        finally:
            store.close()

    async def test_rerank_30_high_raw_score_candidates_never_inverted_by_mmr_or_injection(self) -> None:
        from astrbot_plugin_memory_companion.core.injection import InjectionComposer

        # 30 candidates with realistic multi-channel raw fusion scores (1.5 ~ 3.0).
        # Un-reranked tail (#16..#29) carries high raw scores and importance=1.0.
        ranked: list[SearchResult] = []
        for idx in range(30):
            rec = _make_record(
                f"cand-{idx:02d}",
                content=f"独特主题记忆条目编号{idx:02d} 关键细节内容{idx * 7}",
                memory_type="fact",
            )
            rec.importance = 0.2 if idx < 16 else 1.0
            ranked.append(
                SearchResult(
                    memory=rec,
                    score=3.0 - idx * 0.05,
                    reason=f"hits=2;bm25=2.50;vector=0.400;importance={rec.importance:.2f}",
                )
            )

        # Cross-encoder favors items #15, #14, #13, #12, #11, #10 inside the 16-item pool.
        class _ReversePoolReranker:
            async def rerank(self, *, query: str, documents: list[str], top_n: int | None = None):
                total = len(documents)
                return SimpleNamespace(
                    results=[
                        SimpleNamespace(index=i, relevance_score=float(i) / max(1, total - 1))
                        for i in range(total)
                    ]
                )

        engine = RetrievalEngine(
            None,
            None,
            retrieval_mode="rerank",
            rerank_provider=_ReversePoolReranker(),
            rerank_provider_id="rerank_p",
            rerank_candidate_multiplier=5,
            rerank_candidate_limit=16,
            rerank_prefusion_window=16,
            knowledge_graph_enabled=False,
        )
        reranked_all = await engine._maybe_rerank_results("独特主题记忆", ranked, final_limit=6)
        self.assertEqual(30, len(reranked_all))
        pool_ids = {f"cand-{idx:02d}" for idx in range(16)}
        reranked_slice = [item for item in reranked_all if item.memory.id in pool_ids]
        tail_slice = [item for item in reranked_all if item.memory.id not in pool_ids]
        self.assertEqual(16, len(reranked_slice))
        self.assertEqual(14, len(tail_slice))
        # Strict monotonic boundary: min(reranked) > max(tail) with headroom for importance*0.25.
        min_reranked = min(item.score for item in reranked_slice)
        max_tail = max(item.score for item in tail_slice)
        self.assertGreater(min_reranked, max_tail)
        self.assertGreater(min_reranked, max_tail + 0.25)

        # Run full search_by_slots (MMR head_size=144 >> 16) and verify Top-6 are 100% from reranked pool.
        ctx = SessionContext(
            session_id="qq:GroupMessage:g1",
            scope="group",
            platform="qq",
            user_id="u1",
            group_id="g1",
            bot_id="b1",
            persona_id="p1",
            message_text="独特主题记忆",
        )
        with patch.object(engine, "_rank_candidates", AsyncMock(return_value=(list(ranked), []))):
            selected, _blocked, slot_map = await engine.search_by_slots(
                "独特主题记忆",
                ctx,
                slot_limits={"current_window": 6, "stable_memory": 6},
                total_limit=6,
            )
        self.assertEqual(6, len(selected))
        self.assertTrue(
            all(item.memory.id in pool_ids for item in selected),
            f"Un-reranked tail leaked into Top-6: {[item.memory.id for item in selected]}",
        )

        # Even if InjectionComposer receives a mixed list (reranked low-importance + unreranked high-importance),
        # budget sorting & truncation must pack reranked winners strictly ahead of un-reranked tail items.
        composer = InjectionComposer()
        mixed = [tail_slice[0], reranked_slice[-1], tail_slice[1], reranked_slice[0]]
        included_ids: list[str] = []
        composer.compose(
            ctx,
            mixed,
            max_chars=1200,
            slot_sections=[("stable_memory", mixed)],
            included_memory_ids=included_ids,
            static_rules_hoisted=True,
        )
        self.assertGreaterEqual(len(included_ids), 2)
        self.assertEqual(
            {reranked_slice[0].memory.id, reranked_slice[-1].memory.id},
            set(included_ids[:2]),
            f"Expected reranked items packed first, got {included_ids}",
        )
        if tail_slice[0].memory.id in included_ids:
            self.assertLess(
                included_ids.index(reranked_slice[-1].memory.id),
                included_ids.index(tail_slice[0].memory.id),
            )

    async def test_prefused_rerank_pool_activates_vector_specialist_with_real_score_format_and_breakdown(
        self,
    ) -> None:
        # 16 pure-lexical hits (real _score() format includes vector=0.000!) + 4 pure-vector hits.
        ranked: list[SearchResult] = []
        for idx in range(16):
            ranked.append(
                SearchResult(
                    memory=_make_record(f"lex-{idx:02d}", content=f"词法高频候选 #{idx:02d}"),
                    score=2.5 - idx * 0.05,
                    reason=f"hits=3;exact=1;profile=0;bm25={6.0 - idx * 0.1:.2f};vector=0.000;graph=0.00",
                )
            )
        for idx in range(4):
            ranked.append(
                SearchResult(
                    memory=_make_record(f"vec-{idx:02d}", content=f"纯语义召回候选 #{idx:02d}"),
                    score=1.1 - idx * 0.02,
                    reason=f"hits=0;exact=0;profile=0;bm25=0.00;vector={0.940 - idx * 0.01:.3f};graph=0.00",
                )
            )
        engine = RetrievalEngine(
            None,
            None,
            rerank_candidate_multiplier=5,
            rerank_candidate_limit=32,
            rerank_prefusion_window=16,
            knowledge_graph_enabled=False,
        )
        pool, _rest, trimmed = engine._select_prefused_rerank_pool(ranked, final_limit=6)
        pool_ids = {item.memory.id for item in pool}
        self.assertEqual(16, len(pool))
        self.assertEqual(4, trimmed)
        # Top-2 pure semantic specialists (vec-00, vec-01) must be rescued into vector reserve slots.
        self.assertIn("vec-00", pool_ids)
        self.assertIn("vec-01", pool_ids)

        # Also verify structured score_breakdown.vector takes precedence over reason text.
        ranked_sb: list[SearchResult] = []
        for idx in range(16):
            ranked_sb.append(
                SearchResult(
                    memory=_make_record(f"sbl-{idx:02d}", content=f"词法 #{idx:02d}"),
                    score=2.0 - idx * 0.04,
                    reason="vector=0.999",  # misleading reason, structured breakdown says vector=0.0
                    score_breakdown={"bm25": 4.0 - idx * 0.1, "vector": 0.0},
                )
            )
        ranked_sb.append(
            SearchResult(
                memory=_make_record("sbv-00", content="结构化高向量语义候选"),
                score=0.9,
                reason="structured_only",
                score_breakdown={"bm25": 0.0, "vector": 0.91},
            )
        )
        pool_sb, _rest_sb, _ = engine._select_prefused_rerank_pool(ranked_sb, final_limit=6)
        self.assertIn("sbv-00", {item.memory.id for item in pool_sb})

    async def test_inflight_embedding_isolates_leader_cancel_budget_and_counts_breaker_once(self) -> None:
        from astrbot_plugin_memory_companion.core.latency import (
            _ACTIVE_MEMORY_HOOK_BUDGET,
            await_with_memory_hook_budget,
        )

        store = MemoryStore(self.tmp_dir / "inflight_iso.db")
        store.initialize()
        try:
            rec = _make_record("fts-fallback-1", content="周末去植物园赏樱花")
            await store.insert_memory(rec)
            ctx = SessionContext(
                session_id="qq:GroupMessage:g1",
                scope="group",
                platform="qq",
                user_id="u1",
                group_id="g1",
                bot_id="b1",
                persona_id="p1",
                message_text="植物园赏樱花",
            )

            # 1. Leader cancelled mid-flight: Follower must NOT receive CancelledError and still succeeds.
            started_evt = asyncio.Event()
            call_seq = 0

            async def _embed_after_cancel(text: str) -> list[float]:
                nonlocal call_seq
                call_seq += 1
                seq = call_seq
                if seq == 1:
                    started_evt.set()
                    await asyncio.sleep(5.0)
                return [0.8, 0.6]

            provider_cancel = SimpleNamespace(get_embedding=_embed_after_cancel)
            eng_leader = RetrievalEngine(
                store,
                VisibilityPolicy(),
                embedding_enabled=True,
                embedding_provider=provider_cancel,
                embedding_provider_id="iso_cancel",
                query_vector_cache_ttl_seconds=30.0,
                knowledge_graph_enabled=False,
            )
            eng_follower = RetrievalEngine(
                store,
                VisibilityPolicy(),
                embedding_enabled=True,
                embedding_provider=provider_cancel,
                embedding_provider_id="iso_cancel",
                query_vector_cache_ttl_seconds=30.0,
                knowledge_graph_enabled=False,
            )
            leader_task = asyncio.create_task(eng_leader._rank_candidates("植物园赏樱花", ctx))
            await asyncio.wait_for(started_evt.wait(), timeout=2.0)
            follower_task = asyncio.create_task(eng_follower._rank_candidates("植物园赏樱花", ctx))
            await asyncio.sleep(0.03)
            leader_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await leader_task
            follower_results, _ = await asyncio.wait_for(follower_task, timeout=2.0)
            self.assertTrue(any(item.memory.id == "fts-fallback-1" for item in follower_results))

            # 2. Follower waiting on Leader must exclude model wait from local hook budget.
            vector_search.clear_shared_query_embedding_cache()
            slow_started = asyncio.Event()

            async def _slow_embed(text: str) -> list[float]:
                slow_started.set()
                await asyncio.sleep(0.12)
                return [1.0, 0.0]

            provider_slow = SimpleNamespace(get_embedding=_slow_embed)
            eng_l2 = RetrievalEngine(
                store,
                VisibilityPolicy(),
                embedding_enabled=True,
                embedding_provider=provider_slow,
                embedding_provider_id="iso_budget",
                query_vector_cache_ttl_seconds=30.0,
                knowledge_graph_enabled=False,
            )
            eng_f2 = RetrievalEngine(
                store,
                VisibilityPolicy(),
                embedding_enabled=True,
                embedding_provider=provider_slow,
                embedding_provider_id="iso_budget",
                query_vector_cache_ttl_seconds=30.0,
                knowledge_graph_enabled=False,
            )
            l2_task = asyncio.create_task(eng_l2._call_embedding_provider("预算测试短语"))
            await asyncio.wait_for(slow_started.wait(), timeout=2.0)
            budget_snapshot: dict[str, float] = {}

            async def _run_follower_with_tight_budget() -> list[float]:
                vec = await eng_f2._call_embedding_provider("预算测试短语")
                active = _ACTIVE_MEMORY_HOOK_BUDGET.get()
                assert active is not None
                budget_snapshot["excluded"] = active.excluded_elapsed
                budget_snapshot["remaining"] = active.remaining
                return vec

            # Local hook budget is 0.08s while remote Leader takes 0.12s:
            # Follower MUST NOT time out because waiting is wrapped in exclude_model_call_wait().
            vec_f2 = await await_with_memory_hook_budget(
                _run_follower_with_tight_budget(),
                timeout_seconds=0.08,
            )
            await l2_task
            self.assertEqual([1.0, 0.0], vec_f2)
            self.assertGreaterEqual(budget_snapshot["excluded"], 0.05)
            self.assertGreater(budget_snapshot["remaining"], 0.02)

            # 3. 1 Leader + 4 Followers sharing a 503 failure increments breaker ONCE (not 5x);
            # non-transient ValueError increments breaker 0 times.
            vector_search.clear_shared_query_embedding_cache()
            fail_calls = 0

            async def _fail_503(text: str) -> list[float]:
                nonlocal fail_calls
                fail_calls += 1
                await asyncio.sleep(0.04)
                raise RuntimeError("HTTP 503 Service Unavailable")

            shared_breaker = RerankCircuitBreaker(
                failure_threshold=3, cooldown_seconds=30.0, max_cooldown_seconds=120.0
            )
            provider_503 = SimpleNamespace(get_embedding=_fail_503)
            engines = [
                RetrievalEngine(
                    store,
                    VisibilityPolicy(),
                    embedding_enabled=True,
                    embedding_provider=provider_503,
                    embedding_provider_id="iso_503",
                    embedding_circuit_breaker=shared_breaker,
                    query_vector_cache_ttl_seconds=30.0,
                    knowledge_graph_enabled=False,
                )
                for _ in range(5)
            ]
            await asyncio.gather(*(eng._rank_candidates("并发熔断测试", ctx) for eng in engines))
            self.assertEqual(1, fail_calls)
            self.assertEqual(1, shared_breaker._states["iso_503"].consecutive_failures)

            # Non-transient ValueError must NOT trip embedding breaker.
            async def _fail_value_error(text: str) -> list[float]:
                raise ValueError("invalid embedding payload shape")

            eng_val = RetrievalEngine(
                store,
                VisibilityPolicy(),
                embedding_enabled=True,
                embedding_provider=SimpleNamespace(get_embedding=_fail_value_error),
                embedding_provider_id="iso_non_transient",
                embedding_circuit_breaker=shared_breaker,
                query_vector_cache_ttl_seconds=0.0,
                knowledge_graph_enabled=False,
            )
            await eng_val._rank_candidates("非瞬时异常测试", ctx)
            self.assertNotIn("iso_non_transient", shared_breaker._states)
        finally:
            store.close()

    def test_atlas_sidecar_closed_guard_prevents_reopen_after_shutdown_and_allows_unlink(self) -> None:
        cache_path = self.tmp_dir / ATLAS_CACHE_FILENAME
        sidecar = _AtlasSidecarCache(cache_path)
        sidecar.put_vector("k1", 1, "p1", {"points": [1, 2]}, b"basis")
        self.assertIsNotNone(sidecar.get_vector("k1", 1))

        # Corrupt-file recovery uses permanent=False and still allows subsequent writes.
        sidecar._reset_corrupt_file()
        self.assertFalse(sidecar._closed)
        sidecar.put_vector("k2", 2, "p1", {"points": [3, 4]}, b"basis2")
        self.assertIsNotNone(sidecar.get_vector("k2", 2))

        # Permanent shutdown/close prevents late SWR threads from reopening atlas_cache.db.
        sidecar.close()
        self.assertTrue(sidecar._closed)
        self.assertIsNone(sidecar._conn)

        def _late_writer() -> None:
            sidecar.put_vector("k3", 3, "p1", {"points": [5, 6]}, b"basis3")
            sidecar.put_graph("g1", 3, {"nodes": []})
            self.assertIsNone(sidecar.get_vector("k2", 2))
            self.assertIsNone(sidecar.get_graph("g1", 3))

        threads = [threading.Thread(target=_late_writer) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        self.assertIsNone(sidecar._conn)
        # File handle is genuinely closed so Windows unlink succeeds without WinError 32.
        if cache_path.exists():
            cache_path.unlink()
        self.assertFalse(cache_path.exists())

    async def test_person_weights_where_pushdown_specificity_barrier_and_retention_prune_index(self) -> None:
        store = MemoryStore(self.tmp_dir / "pw_ret.db")
        store.initialize()
        try:
            now = "2026-11-29T00:00:00Z"
            with store._lock, store._conn:
                # Insert in intentionally mixed orders to prove specificity is order-independent.
                rows = [
                    ("b1", "aiocqhttp", "u1", 90),
                    ("b1", "", "u1", 40),
                    ("", "aiocqhttp", "u1", 30),
                    ("", "", "u1", 10),
                    ("b1", "", "u2", 35),
                    ("b1", "onebot", "u2", 75),
                    ("b1", "telegram", "u2", 99),
                    ("other_bot", "aiocqhttp", "u3", 88),
                ]
                # Add realistic multi-bot/platform table cardinality so SQLite's planner uses PK index SEARCH.
                for filler_idx in range(300):
                    rows.append(
                        (f"bot_{filler_idx % 20}", f"plat_{filler_idx % 5}", f"user_{filler_idx}", 15)
                    )
                for bot_id, platform, user_id, weight in rows:
                    store._conn.execute(
                        """INSERT INTO person_weights(
                               bot_id, platform, user_id, weight, base, correction,
                               band, source, confidence, components, created_at, updated_at
                           ) VALUES (?, ?, ?, ?, ?, 0, 'close', 'auto', 1.0, '{}', ?, ?)""",
                        (bot_id, platform, user_id, weight, float(weight), now, now),
                    )
                for i in range(40):
                    store._conn.execute(
                        """INSERT INTO timeline(
                               id, event_type, session_id, scope, subject_id, object_id,
                               content, occurred_at, created_at, summarized_at, retention_class
                           ) VALUES (?, 'user_message', 's1', 'private', 'u1', 'b1', 'msg', ?, ?, ?, 'normal')""",
                        (
                            f"ret-{i:02d}",
                            f"2026-01-{(i % 28) + 1:02d}T10:00:00Z",
                            f"2026-01-{(i % 28) + 1:02d}T10:00:00Z",
                            "2026-02-01T00:00:00Z",
                        ),
                    )
                store._conn.execute("ANALYZE")

            # Exact (bot_id, platform) beats wildcard; QQ family alias (onebot) beats empty platform
            # and ignores unrelated telegram / other_bot rows.
            weights = await store.all_person_weights_map(platform="aiocqhttp", bot_id="b1")
            self.assertEqual(90.0, weights.get("u1"))
            self.assertEqual(75.0, weights.get("u2"))
            self.assertNotIn("u3", weights)

            # Verify EXPLAIN QUERY PLAN for person_weights uses PRIMARY KEY prefix SEARCH.
            pw_plan = _explain(
                store._conn,
                "SELECT user_id, bot_id, platform, weight FROM person_weights "
                "WHERE bot_id IN ('', ?) AND platform IN ('', ?, ?)",
                ("b1", "aiocqhttp", "onebot"),
            )
            self.assertIn("SEARCH person_weights", pw_plan)
            self.assertNotIn("SCAN person_weights", pw_plan)

            # Verify replacement partial index idx_timeline_retention_prune accelerates retention pruning.
            tl_indexes = store._table_index_names_sync("timeline")
            self.assertIn("idx_timeline_retention_prune", tl_indexes)
            ret_plan = _explain(
                store._conn,
                "SELECT id FROM timeline "
                "WHERE summarized_at!='' AND retention_class!='historical_archive' "
                "AND COALESCE(julianday(NULLIF(occurred_at, '')),julianday(NULLIF(created_at, '')),0) < julianday(?) "
                "ORDER BY COALESCE(julianday(NULLIF(occurred_at, '')),julianday(NULLIF(created_at, '')),0) ASC "
                "LIMIT 50",
                ("2026-01-20T00:00:00Z",),
            )
            self.assertIn("idx_timeline_retention_prune", ret_plan)
            self.assertNotIn("SCAN timeline", ret_plan)
            self.assertNotIn("TEMP B-TREE", ret_plan.upper())
        finally:
            store.close()

        # After store.close(), close barrier rejects all_person_weights_map cleanly.
        with self.assertRaises(sqlite3.OperationalError):
            await store.all_person_weights_map(platform="qq", bot_id="b1")

    async def test_schema_defaults_aligned_and_embedding_rerank_breakers_decoupled(self) -> None:
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        schema_rerank_limit = schema["retrieval"]["items"]["rerank_candidate_limit"]["default"]
        schema_qvec_ttl = schema["retrieval_advanced"]["items"]["query_vector_cache_ttl_seconds"]["default"]
        schema_rerank_cd = schema["retrieval_advanced"]["items"]["rerank_failure_cooldown_seconds"]["default"]
        self.assertEqual(32, schema_rerank_limit)
        self.assertEqual(30.0, schema_qvec_ttl)
        self.assertEqual(30.0, schema_rerank_cd)

        svc = MemoryCompanionService(
            context=None,
            config={
                "retrieval_advanced": {
                    "rerank_failure_cooldown_threshold": 7,
                    "rerank_failure_cooldown_seconds": 180.0,
                    "embedding_failure_cooldown_threshold": 3,
                    "embedding_failure_cooldown_seconds": 45.0,
                }
            },
            plugin_root=ROOT,
            data_dir=self.tmp_dir,
        )
        try:
            engine = await svc._retrieval_engine(
                SessionContext(
                    session_id="qq:GroupMessage:g1",
                    scope="group",
                    platform="qq",
                    user_id="u1",
                    group_id="g1",
                    bot_id="b1",
                )
            )
            self.assertEqual(schema_rerank_limit, engine.rerank_candidate_limit)
            self.assertEqual(schema_qvec_ttl, engine.query_vector_cache_ttl_seconds)
            rerank_br = svc._configured_rerank_circuit_breaker()
            emb_br = svc._configured_embedding_circuit_breaker()
            self.assertEqual(7, rerank_br.failure_threshold)
            self.assertEqual(180.0, rerank_br.cooldown_seconds)
            self.assertEqual(3, emb_br.failure_threshold)
            self.assertEqual(45.0, emb_br.cooldown_seconds)
        finally:
            await svc.aclose()

    async def test_embedding_normalization_rejects_nan_inf_bool_zero_and_prevents_cache_poisoning(
        self,
    ) -> None:
        # P0-12: _normalize_embedding_vector uses math.hypot + isfinite + rejects bool/zero/overflow.
        self.assertEqual([], MemoryCompanionService._normalize_embedding_vector([float("nan"), 0.5]))
        self.assertEqual([], MemoryCompanionService._normalize_embedding_vector([float("inf"), 0.5]))
        self.assertEqual([], MemoryCompanionService._normalize_embedding_vector([float("-inf"), 0.5]))
        self.assertEqual([], MemoryCompanionService._normalize_embedding_vector([0.0, 0.0, 0.0]))
        self.assertEqual([], MemoryCompanionService._normalize_embedding_vector([True, 0.5]))
        self.assertEqual([], MemoryCompanionService._normalize_embedding_vector([0.5, False]))
        self.assertEqual([], MemoryCompanionService._normalize_embedding_vector([1.5e308, 1.5e308]))
        # [1e308, 1e308] previously overflowed sum(v*v)**0.5 to inf -> [0.0, 0.0]; math.hypot normalizes cleanly.
        large_norm = MemoryCompanionService._normalize_embedding_vector([1e308, 1e308])
        self.assertEqual(2, len(large_norm))
        self.assertTrue(all(math.isfinite(x) for x in large_norm))
        self.assertAlmostEqual(math.sqrt(0.5), large_norm[0], places=6)
        self.assertAlmostEqual(math.sqrt(0.5), large_norm[1], places=6)

        # RetrievalEngine._coerce_vector also rejects bool/non-finite.
        self.assertEqual([], RetrievalEngine._normalize_vector([True, 1.0]))
        self.assertEqual([], RetrievalEngine._normalize_vector([float("nan"), 1.0]))

        vector_search.clear_shared_query_embedding_cache()
        svc = MemoryCompanionService(
            context=None,
            config={
                "retrieval_advanced": {
                    "query_vector_cache_ttl_seconds": 30.0,
                    "embedding_failure_cooldown_threshold": 2,
                    "embedding_failure_cooldown_seconds": 30.0,
                }
            },
            plugin_root=ROOT,
            data_dir=self.tmp_dir / "p0_12_poison",
        )
        try:

            class _BadProvider:
                def __init__(self, payload):
                    self.payload = payload

                async def get_embedding(self, _text: str):
                    return self.payload

            class _MismatchBatchProvider:
                async def get_embeddings(self, _texts: list[str]):
                    return [[0.3, 0.4], [0.5, 0.6]]

            breaker = svc._configured_embedding_circuit_breaker()
            for idx, bad_payload in enumerate(
                ([0.0, 0.0], [float("nan"), 0.5], [True, 0.5], [1.5e308, 1.5e308])
            ):
                prov = _BadProvider(bad_payload)
                pid = f"bad-emb-{idx}"
                vec = await svc._embed_text_with_provider(
                    prov,
                    f"poison-query-{idx}",
                    provider_id=pid,
                    usage_task="memory_embedding_query",
                )
                self.assertEqual([], vec)
                # Shared 30s query cache must NOT be poisoned.
                self.assertEqual(
                    [],
                    vector_search.get_shared_query_embedding(prov, pid, f"poison-query-{idx}", 30.0),
                )
                # Repeating a second bad response must trip the breaker instead of marking it healthy.
                vec2 = await svc._embed_text_with_provider(
                    prov,
                    f"poison-query-{idx}",
                    provider_id=pid,
                    usage_task="memory_embedding_query",
                )
                self.assertEqual([], vec2)
                self.assertTrue(breaker.is_open(pid))

            # Batch length mismatch (2 vectors for 1 text) must be rejected & not cached.
            mismatch_prov = _MismatchBatchProvider()
            self.assertEqual(
                [],
                await svc._embed_text_with_provider(
                    mismatch_prov,
                    "batch-mismatch",
                    provider_id="mismatch-emb",
                    usage_task="memory_embedding_query",
                ),
            )
            self.assertEqual(
                [],
                vector_search.get_shared_query_embedding(mismatch_prov, "mismatch-emb", "batch-mismatch", 30.0),
            )

            # Poisoned vector must NOT be written into SQLite memory_embeddings.
            rec = _make_record("mem-poison-1", content="这条不应写入 NaN 向量")
            await svc.store.insert_memory(rec)
            wrote = await svc._embed_memory_record(_BadProvider([float("nan"), 0.5]), "bad-db-emb", rec)
            self.assertFalse(wrote)
            row = svc.store._conn.execute(
                "SELECT COUNT(*) FROM memory_embeddings WHERE memory_id=?",
                ("mem-poison-1",),
            ).fetchone()
            self.assertEqual(0, int(row[0]))

            # Valid query embedding is normalized, cached, and resets breaker.
            class _GoodProvider:
                async def get_embedding(self, _text: str):
                    return [3.0, 4.0]

            good_prov = _GoodProvider()
            good_vec = await svc._embed_text_with_provider(
                good_prov,
                "healthy query",
                provider_id="good-emb",
                usage_task="memory_embedding_query",
            )
            self.assertEqual(2, len(good_vec))
            self.assertAlmostEqual(0.6, good_vec[0], places=6)
            self.assertAlmostEqual(0.8, good_vec[1], places=6)
            cached = vector_search.get_shared_query_embedding(good_prov, "good-emb", "healthy query", 30.0)
            self.assertEqual(good_vec, cached)
            self.assertFalse(breaker.is_open("good-emb"))
        finally:
            vector_search.clear_shared_query_embedding_cache()
            await svc.aclose()

    async def test_background_backfill_breaks_on_timeout_or_circuit_open_and_preserves_offset(
        self,
    ) -> None:
        # P1-2: break immediately on TimeoutError / embedding_circuit_open, preserve offset, single summary WARN.
        svc = MemoryCompanionService(
            context=None,
            config={
                "retrieval": {
                    "embedding_enabled": True,
                    "embedding_backfill_batch_size": 10,
                },
                "retrieval_advanced": {
                    "embedding_failure_cooldown_threshold": 2,
                    "embedding_failure_cooldown_seconds": 60.0,
                },
            },
            plugin_root=ROOT,
            data_dir=self.tmp_dir / "p1_2_backfill",
        )
        try:
            for i in range(6):
                await svc.store.insert_memory(
                    _make_record(f"mem-bf-{i}", content=f"待补索引记忆条目 {i}")
                )

            # Scenario 1: 2 succeed, 3rd raises TimeoutError -> immediate break, offset advances to 2, 1 WARN.
            timeout_calls = 0

            class _TimeoutOnThirdProvider:
                async def get_embedding(self, _text: str):
                    nonlocal timeout_calls
                    timeout_calls += 1
                    if timeout_calls == 3:
                        raise asyncio.TimeoutError("simulated timeout")
                    return [1.0, 0.0]

            with patch("astrbot_plugin_memory_companion.core.service.logger") as mock_logger:
                await svc._background_backfill_embeddings(_TimeoutOnThirdProvider(), "emb-timeout")
            self.assertEqual(3, timeout_calls)
            self.assertEqual(2, svc._embedding_backfill_offsets.get("emb-timeout"))
            self.assertEqual(1, mock_logger.warning.call_count)

            # Scenario 2: 503 trips circuit breaker (threshold=2) -> breaks after 2 calls, offset stays 0, 1 WARN.
            fail_calls = 0

            class _Always503Provider:
                async def get_embedding(self, _text: str):
                    nonlocal fail_calls
                    fail_calls += 1
                    raise RuntimeError("HTTP 503 Service Unavailable")

            with patch("astrbot_plugin_memory_companion.core.service.logger") as mock_logger:
                await svc._background_backfill_embeddings(_Always503Provider(), "emb-503")
            self.assertEqual(2, fail_calls)
            self.assertEqual(0, svc._embedding_backfill_offsets.get("emb-503"))
            self.assertEqual(1, mock_logger.warning.call_count)
            self.assertTrue(svc._configured_embedding_circuit_breaker().is_open("emb-503"))

            # Subsequent backfill call while circuit is open skips immediately without touching provider/offset.
            with patch("astrbot_plugin_memory_companion.core.service.logger") as mock_logger:
                await svc._background_backfill_embeddings(_Always503Provider(), "emb-503")
            self.assertEqual(2, fail_calls)
            self.assertEqual(0, svc._embedding_backfill_offsets.get("emb-503"))
            self.assertEqual(1, mock_logger.warning.call_count)
        finally:
            await svc.aclose()

    def test_legacy_partial_knowledge_edges_source_memory_index_upgraded_to_full(self) -> None:
        # P1-6: legacy partial index with WHERE must be dropped and recreated as full index on initialize().
        db_path = self.tmp_dir / "legacy_partial_edge_idx.db"
        store1 = MemoryStore(db_path)
        store1.initialize()
        store1._conn.execute("DROP INDEX IF EXISTS idx_knowledge_edges_source_memory")
        store1._conn.execute(
            "CREATE INDEX idx_knowledge_edges_source_memory "
            "ON knowledge_edges(source_memory_id) WHERE source_memory_id != ''"
        )
        store1._conn.commit()
        legacy_sql = store1._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_knowledge_edges_source_memory'"
        ).fetchone()[0]
        self.assertIn("WHERE", legacy_sql.upper())
        legacy_plan = _explain(
            store1._conn,
            "SELECT id FROM knowledge_edges WHERE source_memory_id = ?",
            ("m-1",),
        )
        self.assertIn("SCAN knowledge_edges", legacy_plan)
        store1.close()

        store2 = MemoryStore(db_path)
        try:
            store2.initialize()
            upgraded_sql = store2._conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_knowledge_edges_source_memory'"
            ).fetchone()[0]
            self.assertNotIn("WHERE", upgraded_sql.upper())
            upgraded_plan = _explain(
                store2._conn,
                "SELECT id FROM knowledge_edges WHERE source_memory_id = ?",
                ("m-1",),
            )
            self.assertIn("idx_knowledge_edges_source_memory", upgraded_plan)
            self.assertNotIn("SCAN knowledge_edges", upgraded_plan)
        finally:
            store2.close()


if __name__ == "__main__":
    unittest.main()

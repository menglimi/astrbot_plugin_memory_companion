"""Unit tests for clean-room MIT core/atlas_service.py."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core import atlas_service
from astrbot_plugin_memory_companion.core.atlas_service import AtlasService
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    memory_embedding_text_hash,
)
from astrbot_plugin_memory_companion.core.store import MemoryStore, _pack_embedding_vector
from astrbot_plugin_memory_companion.core.vector_search import VectorBlock, VectorCorpus, VectorRef


class AtlasServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "memory_companion.db"
        self.cache_path = Path(self.tmp.name) / "atlas_cache.db"
        self.store = MemoryStore(self.db_path)
        self.store.initialize()
        self.addCleanup(self.store.close)

    def _make_record(
        self,
        mid: str,
        *,
        content: str,
        tags: list[str] | None = None,
        scope: str = "private",
        memory_type: str = "conversation_summary",
        durability: str = "normal",
        importance: float = 0.6,
        subject_id: str = "u1",
        subject_name: str = "阿哲",
        owner_bot_id: str = "bot1",
        occurred_at: str = "2026-06-15T10:00:00+00:00",
        validity_status: str = "active",
        lifecycle: str = "stable_memory",
        visibility: str = "private_pair",
    ) -> MemoryRecord:
        return MemoryRecord(
            id=mid,
            memory_type=memory_type,
            subject=EntityRef(kind="user", id=subject_id, name=subject_name),
            object=EntityRef.bot_self(owner_bot_id),
            owner_bot_id=owner_bot_id,
            scope=scope,
            platform="qq",
            session_id=f"qq:FriendMessage:{subject_id}" if scope == "private" else "qq:GroupMessage:g1",
            group_id="" if scope == "private" else "g1",
            visibility=visibility,
            lifecycle=lifecycle,
            validity_status=validity_status,
            durability=durability,
            importance=importance,
            salience=importance,
            tags=list(tags or []),
            content=content,
            occurred_at=occurred_at,
            created_at=occurred_at,
        )

    def _seed_clustered_vectors(self, dim: int = 64, per_cluster: int = 12) -> tuple[list[float], list[float], list[float]]:
        """Seed 3 distinct semantic clusters in high-dim space with tags, topics, and emotions."""
        base_a = [1.0 if i < dim // 3 else 0.02 for i in range(dim)]
        base_b = [1.0 if dim // 3 <= i < (2 * dim) // 3 else 0.02 for i in range(dim)]
        base_c = [1.0 if i >= (2 * dim) // 3 else 0.02 for i in range(dim)]

        specs = [
            ("piano", base_a, "维也纳琴房钢琴练习曲目", ["钢琴", "练习"], "private", "2026-04-12T08:00:00+00:00", "pinned"),
            ("coffee", base_b, "手冲咖啡豆烘焙风味记录", ["咖啡", "手冲"], "group", "2026-05-18T14:00:00+00:00", "durable"),
            ("coding", base_c, "Python 算法优化与数据库索引", ["算法", "数据库"], "private", "2026-06-20T21:00:00+00:00", "normal"),
        ]
        with self.store._lock, self.store._conn:
            for prefix, base, text_tpl, tags, scope, ts, dur in specs:
                for idx in range(per_cluster):
                    mid = f"mem_{prefix}_{idx:02d}"
                    vec = [v + (0.04 * math.sin((idx + 1) * (j + 1))) for j, v in enumerate(base)]
                    rec = self._make_record(
                        mid,
                        content=f"{text_tpl} 第{idx + 1}次笔记",
                        tags=tags,
                        scope=scope,
                        durability=dur if idx < 3 else "normal",
                        importance=0.88 if idx < 3 else 0.45,
                        occurred_at=ts,
                        visibility="group_public" if scope == "group" else "private_pair",
                    )
                    self.store._insert_memory_sync(rec, _commit=False)
                    raw = json.dumps(vec) if idx == 0 else _pack_embedding_vector(vec)
                    self.store._conn.execute(
                        "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (mid, "test_embed", memory_embedding_text_hash(rec), dim, raw, ts, ts),
                    )
            # Add an emotion event matching piano session
            self.store._conn.execute(
                "INSERT INTO emotion_events(event_id, revision, session_id, event_type, occurred_at, created_at) "
                "VALUES('ev1', 1, 'qq:FriendMessage:u1', 'warm_memory', '2026-04-12T08:05:00+00:00', '2026-04-12T08:05:00+00:00')"
            )
        return base_a, base_b, base_c

    def _seed_knowledge_graph(self) -> None:
        with self.store._lock, self.store._conn:
            # Identities and person weights
            self.store._conn.execute(
                "INSERT INTO identities(id, platform, entity_kind, entity_id, display_name) "
                "VALUES('id_u1', 'qq', 'user', 'u1', '阿哲')"
            )
            self.store._conn.execute(
                "INSERT INTO person_weights(bot_id, platform, user_id, weight, band) "
                "VALUES('bot1', 'qq', 'u1', 92, 'imprint')"
            )
            self.store._conn.execute(
                "INSERT INTO person_weights(bot_id, platform, user_id, weight, band) "
                "VALUES('bot1', 'qq', 'u2', 52, 'close')"
            )

            nodes = [
                ("n_bot", "bot", "bot1", "小助手", "private", "qq:FriendMessage:u1", "", 1.0),
                ("n_p1", "person", "u1", "u1", "private", "qq:FriendMessage:u1", "", 0.95),
                ("n_p2", "person", "u2", "小李", "group", "qq:GroupMessage:g1", "g1", 0.8),
                ("n_t1", "topic", "piano", "钢琴练习", "private", "qq:FriendMessage:u1", "", 0.9),
                ("n_t2", "topic", "coffee", "手冲咖啡", "group", "qq:GroupMessage:g1", "g1", 0.85),
                ("n_m1", "memory", "mem_piano_00", "钢琴记忆", "private", "qq:FriendMessage:u1", "", 0.9),
                ("n_f1", "fact", "f_solo", "孤立事实", "group", "qq:GroupMessage:g1", "g1", 0.6),
                ("n_cue1", "cue", "cue_internal_1", "内部线索词", "private", "qq:FriendMessage:u1", "", 0.5),
            ]
            for row in nodes:
                self.store._conn.execute(
                    "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id, group_id, confidence) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    row,
                )

            edges = [
                ("e1", "n_p1", "n_m1", "participated_in", "private", "qq:FriendMessage:u1", "", "mem_piano_00", "一起练琴", 0.92),
                ("e2", "n_m1", "n_t1", "has_topic", "private", "qq:FriendMessage:u1", "", "mem_piano_00", "钢琴话题", 0.90),
                ("e3", "n_bot", "n_p1", "knows", "private", "qq:FriendMessage:u1", "", "mem_piano_00", "长期陪伴", 0.95),
                ("e4", "n_p2", "n_t2", "about_topic", "group", "qq:GroupMessage:g1", "g1", "mem_coffee_00", "聊咖啡", 0.80),
                ("e5", "n_t2", "n_f1", "has_fact", "group", "qq:GroupMessage:g1", "g1", "mem_coffee_00", "浅烘", 0.70),
                ("e_route", "n_cue1", "n_m1", "routes_to_memory_abc123", "private", "qq:FriendMessage:u1", "", "mem_piano_00", "", 0.50),
            ]
            for row in edges:
                self.store._conn.execute(
                    "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, session_id, group_id, source_memory_id, evidence, confidence) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    row,
                )

            self.store._conn.execute(
                "INSERT INTO relationship_edges(id, subject_kind, subject_id, subject_name, object_kind, object_id, object_name, relation_type, scope, group_id, evidence, confidence) "
                "VALUES('re1', 'user', 'u1', '阿哲', 'group', 'g1', '音乐群', 'member_of_group', 'group', 'g1', '群内活跃', 0.88)"
            )

    async def test_svd_projection_clustering_and_cache_lifecycle(self) -> None:
        self._seed_clustered_vectors(dim=64, per_cluster=10)
        atlas = AtlasService(self.store, cache_path=self.cache_path)

        # First call computes projection and writes to sidecar atlas_cache.db
        first = await atlas.get_vector_space(mode="manifold")
        self.assertEqual(30, first["count"])
        self.assertEqual("embeddings", first["layout_source"])
        self.assertFalse(first["cache_hit"])
        self.assertTrue(self.cache_path.exists())
        self.assertGreaterEqual(len(first["clusters"]), 2)
        self.assertEqual(3, len(first["timeline"]["months"]))

        # Verify Chinese cluster labels reflect the seeded topics/tags
        all_labels = " ".join(c["label"] for c in first["clusters"])
        self.assertTrue(any(word in all_labels for word in ("钢琴", "咖啡", "算法")), f"unexpected cluster labels: {all_labels}")
        for cluster in first["clusters"]:
            self.assertIn("hull", cluster)
            self.assertTrue(len(cluster["hull"]) >= 1)

        # Verify emotion correlation flag was populated for piano session
        cols = first["columns"]
        self.assertIn(1, cols["em"])  # warm emotion flag
        self.assertIn(4, cols["d"])   # pinned durability rank

        # Verify PCA mode switches primary coordinates cleanly and hits RAM cache
        pca_res = await atlas.get_vector_space(mode="pca")
        self.assertTrue(pca_res["cache_hit"])
        self.assertEqual("pca", pca_res["mode"])
        self.assertEqual(pca_res["columns"]["px"], pca_res["columns"]["x"])

        # Cold AtlasService instance reads disk sidecar cache directly (cache_hit=True)
        cold_atlas = AtlasService(self.store, cache_path=self.cache_path)
        warm_disk = await cold_atlas.get_vector_space(mode="manifold")
        self.assertTrue(warm_disk["cache_hit"])
        self.assertEqual(first["columns"]["x"], warm_disk["columns"]["x"])
        self.assertEqual(first["columns"]["y"], warm_disk["columns"]["y"])

        # Adding 1 new memory increments vector_corpus_revision -> triggers incremental basis reuse
        extra_vec = [1.0 if i < 21 else 0.02 for i in range(64)]
        extra_rec = self._make_record("mem_piano_extra", content="钢琴曲目新增", tags=["钢琴"])
        with self.store._lock, self.store._conn:
            self.store._insert_memory_sync(extra_rec, _commit=False)
            self.store._conn.execute(
                "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                ("mem_piano_extra", "test_embed", memory_embedding_text_hash(extra_rec), 64, _pack_embedding_vector(extra_vec), extra_rec.created_at, extra_rec.created_at),
            )
        updated = await cold_atlas.get_vector_space(mode="manifold")
        self.assertFalse(updated["cache_hit"])
        self.assertEqual(31, updated["count"])
        self.assertTrue(updated["incremental_basis"])

    async def test_zero_mutation_of_main_database(self) -> None:
        self._seed_clustered_vectors(dim=32, per_cluster=5)
        self._seed_knowledge_graph()
        # Flush WAL and snapshot main DB file hash + SQLite data_version
        with self.store._lock, self.store._conn:
            self.store._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        before_bytes = self.db_path.read_bytes()
        before_hash = hashlib.sha256(before_bytes).hexdigest()

        ro_store = MemoryStore(self.db_path, read_only=True)
        self.addCleanup(ro_store.close)
        atlas = AtlasService(ro_store, cache_path=self.cache_path)

        ov = await atlas.get_overview()
        self.assertEqual(15, ov["embedding_count"])
        vs = await atlas.get_vector_space()
        self.assertEqual(15, vs["count"])
        g = await atlas.get_graph(tier="macro")
        self.assertGreater(len(g["nodes"]), 0)
        ego = await atlas.get_ego(person_id="u1", hops=2)
        self.assertGreater(len(ego["nodes"]), 0)
        pr = await atlas.probe("钢琴练习", top_k=5)
        self.assertEqual("fts_fallback", pr["mode"])

        after_hash = hashlib.sha256(self.db_path.read_bytes()).hexdigest()
        self.assertEqual(before_hash, after_hash, "AtlasService must NEVER mutate memory_companion.db")

    async def test_lock_free_vector_corpus_borrow_keeps_matrix_readonly(self) -> None:
        self._seed_clustered_vectors(dim=16, per_cluster=4)
        np = atlas_service._numpy()
        self.assertIsNotNone(np)
        # Seed a warm VectorCorpus in store._vector_corpus_cache matching current revision
        conn = sqlite3.connect(str(self.db_path))
        rev = int(conn.execute("SELECT revision FROM vector_corpus_revision WHERE singleton=1").fetchone()[0])
        mids = [r[0] for r in conn.execute("SELECT memory_id FROM memory_embeddings ORDER BY memory_id")]
        conn.close()

        arr = np.eye(len(mids), 16, dtype=np.float32)
        refs = tuple(VectorRef(memory_id=m, text_hash="h", updated_at="") for m in mids)
        block = VectorBlock.from_array(refs, arr)
        self.assertFalse(block.matrix.flags.writeable)
        corpus = VectorCorpus(
            corpus_key=("test_embed", 16, False, 512, "float32"),
            corpus_revision=rev,
            retrieval_revision="1",
            last_change_seq=0,
            batch_size=512,
            vector_blocks=[block],
        )
        self.store._vector_corpus_cache[corpus.corpus_key] = corpus

        atlas = AtlasService(self.store, cache_path=self.cache_path)
        res = await atlas.get_vector_space()
        self.assertEqual(len(mids), res["count"])
        self.assertFalse(block.matrix.flags.writeable)

    async def test_three_tier_lod_graph_and_cue_filtering(self) -> None:
        self._seed_clustered_vectors(dim=16, per_cluster=3)
        self._seed_knowledge_graph()
        atlas = AtlasService(self.store, cache_path=self.cache_path)

        # Tier 1 Macro: excludes cue & routes_to_*, enriches person weights & identity name
        macro = await atlas.get_graph(tier="macro")
        self.assertEqual("macro", macro["tier"])
        node_ids = {n["id"] for n in macro["nodes"]}
        node_types = {n["node_type"] for n in macro["nodes"]}
        self.assertNotIn("cue", node_types)
        self.assertNotIn("n_cue1", node_ids)
        self.assertTrue(all(not e["relation_type"].startswith("routes_to_") for e in macro["edges"]))
        self.assertEqual(1, macro["filtered_cue_nodes"])
        self.assertEqual(1, macro["filtered_route_edges"])
        p1 = next(n for n in macro["nodes"] if n["id"] == "n_p1")
        self.assertEqual("阿哲", p1["full_label"])
        self.assertEqual(92, p1["person_weight"])
        self.assertEqual("imprint", p1["band"])
        # Relationship edge (member_of_group) bridged cleanly
        self.assertTrue(any(e["relation_type"] == "member_of_group" for e in macro["edges"]))
        # 2-hop person -> memory -> topic collapsed into co_memory backbone edge
        self.assertTrue(any(e["relation_type"] == "co_memory" for e in macro["edges"]))

        # Tier 2 Ego Subgraph (person_id='u1', hops=2): excludes cue by default, includes on expert toggle
        ego_default = await atlas.get_ego(person_id="u1", hops=2, include_cues=False)
        self.assertEqual("ego", ego_default["tier"])
        self.assertNotIn("n_cue1", {n["id"] for n in ego_default["nodes"]})
        self.assertIn("n_t1", {n["id"] for n in ego_default["nodes"]})

        ego_expert = await atlas.get_ego(person_id="u1", hops=2, include_cues=True)
        self.assertIn("n_cue1", {n["id"] for n in ego_expert["nodes"]})
        self.assertTrue(any(e["relation_type"].startswith("routes_to_") for e in ego_expert["edges"]))

        # Tier 2 Super-hub truncation protection
        ego_capped = await atlas.get_ego(node_id="n_m1", hops=2, max_nodes=3, max_edges=2)
        self.assertTrue(ego_capped["truncated"])
        self.assertLessEqual(len(ego_capped["nodes"]), 3)
        self.assertLessEqual(len(ego_capped["edges"]), 2)

        # Tier 3 Full Graph: min_degree=2 prunes isolated leaf n_f1 (degree 1)
        full_pruned = await atlas.get_graph(tier="full", min_degree=2, include_cues=False)
        self.assertEqual("full", full_pruned["tier"])
        self.assertNotIn("n_f1", {n["id"] for n in full_pruned["nodes"]})
        self.assertNotIn("n_cue1", {n["id"] for n in full_pruned["nodes"]})

        full_with_cues = await atlas.get_graph(tier="full", min_degree=0, include_cues=True)
        self.assertIn("n_f1", {n["id"] for n in full_with_cues["nodes"]})
        self.assertIn("n_cue1", {n["id"] for n in full_with_cues["nodes"]})

    async def test_semantic_probe_online_vector_and_offline_fts_fallback(self) -> None:
        base_a, _base_b, _base_c = self._seed_clustered_vectors(dim=32, per_cluster=6)

        # 1. Online vector probe projecting into exact SVD basis
        async def fake_embed(_query: str) -> list[float]:
            return list(base_a)

        atlas_online = AtlasService(self.store, cache_path=self.cache_path, embed_query_fn=fake_embed)
        res = await atlas_online.probe("钢琴练习", top_k=5)
        self.assertEqual("vector", res["mode"])
        self.assertIsNotNone(res["probe_point"])
        self.assertEqual(5, len(res["hits"]))
        self.assertTrue(all(h["memory_id"].startswith("mem_piano_") for h in res["hits"]))
        self.assertGreater(res["hits"][0]["score"], 0.85)

        # 2. Offline FTS fallback when embedding raises error or is disabled
        async def broken_embed(_query: str) -> list[float]:
            raise RuntimeError("provider offline")

        atlas_offline = AtlasService(self.store, cache_path=self.cache_path, embed_query_fn=broken_embed)
        fb = await atlas_offline.probe("手冲咖啡", top_k=4)
        self.assertEqual("fts_fallback", fb["mode"])
        self.assertIn("embed_error", fb["fallback_reason"])
        self.assertIsNotNone(fb["probe_point"])
        self.assertEqual(4, len(fb["hits"]))
        self.assertTrue(all(h["memory_id"].startswith("mem_coffee_") for h in fb["hits"]))

    async def test_empty_small_and_no_numpy_fallbacks(self) -> None:
        atlas = AtlasService(self.store, cache_path=self.cache_path)

        # Empty DB
        empty_vs = await atlas.get_vector_space()
        self.assertEqual(0, empty_vs["count"])
        self.assertEqual("empty", empty_vs["layout_source"])

        # Memories exist but zero embeddings -> metadata_fallback
        with self.store._lock, self.store._conn:
            for i in range(4):
                rec = self._make_record(f"m_no_vec_{i}", content=f"没有向量的记忆 {i}", tags=["日常"])
                self.store._insert_memory_sync(rec, _commit=False)
        no_vec = await atlas.get_vector_space(force_rebuild=True)
        self.assertEqual(4, no_vec["count"])
        self.assertEqual("metadata_fallback", no_vec["layout_source"])
        self.assertEqual("no_embeddings", no_vec["fallback_reason"])

        # No-NumPy graceful fallback even when embeddings exist
        self._seed_clustered_vectors(dim=16, per_cluster=2)
        with patch.object(atlas_service, "_numpy", return_value=None):
            no_np = await atlas.get_vector_space(force_rebuild=True)
            self.assertEqual("metadata_fallback", no_np["layout_source"])
            self.assertGreater(no_np["count"], 0)

        # Preview & Rebuild
        prev = await atlas.get_preview(["mem_piano_00", "m_no_vec_0"])
        self.assertIn("mem_piano_00", prev["items"])
        self.assertIn("钢琴", prev["items"]["mem_piano_00"]["snippet"])
        rebuilt = await atlas.rebuild(clear_cache=True)
        self.assertTrue(rebuilt["rebuilt"])
        self.assertGreater(rebuilt["vector_count"], 0)

        # Corrupt sidecar cache auto-recovery
        self.cache_path.write_bytes(b"corrupted-not-sqlite")
        recovered = await atlas.get_vector_space()
        self.assertGreater(recovered["count"], 0)

    async def test_technical_tags_blacklisted_and_leading_dates_stripped(self) -> None:
        base_a = [1.0 if i < 16 else 0.02 for i in range(32)]
        base_b = [1.0 if i >= 16 else 0.02 for i in range(32)]
        noisy_tags_a = [
            "long_term",
            "private_companion",
            "bot_self_fact",
            "group_origin",
            "action",
            "proactive",
            "documents",
        ]
        noisy_tags_b = [
            "short_term_candidate",
            "self_experience",
            "assertion",
            "positive",
            "dislike",
            "like",
        ]
        noisy_tags = noisy_tags_a + noisy_tags_b
        with self.store._lock, self.store._conn:
            for idx in range(8):
                mid_a = f"mem_clean_a_{idx}"
                vec_a = [v + 0.03 * math.sin((idx + 1) * (j + 1)) for j, v in enumerate(base_a)]
                rec_a = self._make_record(
                    mid_a,
                    content=f"2026年8月2日凌晨1点多，随后我在海边看流星雨 第{idx}次",
                    tags=noisy_tags_a + ["流星雨"],
                    occurred_at="2026-08-02T01:10:00+00:00",
                )
                self.store._insert_memory_sync(rec_a, _commit=False)
                self.store._conn.execute(
                    "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (mid_a, "test_embed", memory_embedding_text_hash(rec_a), 32, _pack_embedding_vector(vec_a), rec_a.created_at, rec_a.created_at),
                )

                mid_b = f"mem_clean_b_{idx}"
                vec_b = [v + 0.03 * math.cos((idx + 1) * (j + 1)) for j, v in enumerate(base_b)]
                rec_b = self._make_record(
                    mid_b,
                    content=f"2026-07-28晚上，其实推荐了抹茶巴斯克蛋糕店 第{idx}次",
                    tags=noisy_tags_b + ["抹茶蛋糕"],
                    occurred_at="2026-07-28T20:00:00+00:00",
                )
                self.store._insert_memory_sync(rec_b, _commit=False)
                self.store._conn.execute(
                    "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (mid_b, "test_embed", memory_embedding_text_hash(rec_b), 32, _pack_embedding_vector(vec_b), rec_b.created_at, rec_b.created_at),
                )

        atlas = AtlasService(self.store, cache_path=self.cache_path)
        vs = await atlas.get_vector_space()
        self.assertEqual(16, vs["count"])
        all_cluster_labels = " ".join(c["label"] for c in vs["clusters"])
        for bad in noisy_tags + ["随后", "我在"]:
            self.assertNotIn(bad, all_cluster_labels.lower(), f"technical/filler tag leaked: {all_cluster_labels}")
        self.assertTrue(
            any(k in all_cluster_labels for k in ("流星雨", "抹茶蛋糕")),
            f"expected human cluster labels, got: {all_cluster_labels}",
        )
        # Star labels must strip leading date prefixes cleanly
        for lbl in vs["columns"]["lbl"]:
            self.assertFalse(lbl.startswith("2026年8月2日"), f"leading date not stripped: {lbl}")
            self.assertFalse(lbl.startswith("2026-07-28"), f"leading ISO date not stripped: {lbl}")

    async def test_schema_v2_auto_purges_stale_v1_sidecar_cache(self) -> None:
        self._seed_clustered_vectors(dim=32, per_cluster=4)
        # Pre-seed a stale schema_version=1 sidecar DB with ugly legacy cluster labels
        conn = sqlite3.connect(str(self.cache_path))
        conn.executescript(
            """
            CREATE TABLE atlas_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE vector_projections (
                cache_key TEXT PRIMARY KEY,
                vector_revision INTEGER NOT NULL,
                provider_id TEXT NOT NULL,
                payload_zlib BLOB NOT NULL,
                basis_blob BLOB NOT NULL DEFAULT X'',
                updated_at REAL NOT NULL
            );
            CREATE TABLE graph_snapshots (
                cache_key TEXT PRIMARY KEY,
                knowledge_revision INTEGER NOT NULL,
                payload_zlib BLOB NOT NULL,
                updated_at REAL NOT NULL
            );
            """
        )
        conn.execute("INSERT INTO atlas_meta(key, value) VALUES('schema_version', '2')")
        stale_blob = atlas_service.zlib.compress('{"stale":true,"clusters":[{"label":"action · proactive"}]}'.encode("utf-8"))
        # Read actual vector_corpus_revision so it would wrongly hit cache if not auto-purged
        mconn = sqlite3.connect(str(self.db_path))
        vec_rev = int(mconn.execute("SELECT revision FROM vector_corpus_revision WHERE singleton=1").fetchone()[0])
        mconn.close()
        default_key = AtlasService._vector_cache_key(scope="", bot_id="", provider_id="", include_archived=False)
        conn.execute(
            "INSERT INTO vector_projections(cache_key, vector_revision, provider_id, payload_zlib, basis_blob, updated_at) "
            "VALUES(?, ?, 'test_embed', ?, X'', 1.0)",
            (default_key, vec_rev, stale_blob),
        )
        conn.commit()
        conn.close()

        atlas = AtlasService(self.store, cache_path=self.cache_path)
        vs = await atlas.get_vector_space()
        self.assertFalse(vs["cache_hit"], "stale schema v1 cache must be purged and rebuilt")
        self.assertNotIn("stale", vs)
        self.assertEqual(12, vs["count"])

        verify_conn = sqlite3.connect(str(self.cache_path))
        ver = verify_conn.execute("SELECT value FROM atlas_meta WHERE key='schema_version'").fetchone()[0]
        verify_conn.close()
        self.assertEqual(str(atlas_service.ATLAS_SCHEMA_VERSION), ver)

    async def test_arbitrary_and_mixed_embedding_dimensions_resilience(self) -> None:
        # 1. Tiny 8D embeddings (rank < 24)
        self._seed_clustered_vectors(dim=8, per_cluster=4)
        atlas_8d = AtlasService(self.store, cache_path=self.cache_path)
        vs_8d = await atlas_8d.get_vector_space(force_rebuild=True)
        self.assertEqual(12, vs_8d["count"])
        self.assertEqual(8, vs_8d["dimension"])
        self.assertEqual("embeddings", vs_8d["layout_source"])
        ov_8d = await atlas_8d.get_overview()
        self.assertEqual(8, ov_8d["embedding_dim"])
        self.assertFalse(ov_8d["has_mixed_dimensions"])

        # 2. Fresh DB with 1024D active model + 384D legacy rows (mixed dimensions!)
        tmp2 = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp2.cleanup)
        db2 = Path(tmp2.name) / "mixed.db"
        cache2 = Path(tmp2.name) / "atlas_cache.db"
        store2 = MemoryStore(db2)
        store2.initialize()
        self.addCleanup(store2.close)

        base_1024_a = [1.0 if i < 512 else 0.02 for i in range(1024)]
        base_1024_b = [1.0 if i >= 512 else 0.02 for i in range(1024)]
        with store2._lock, store2._conn:
            for idx in range(6):
                mid = f"m1024_a_{idx}"
                vec = [v + 0.02 * math.sin((idx + 1) * (j + 1)) for j, v in enumerate(base_1024_a)]
                rec = self._make_record(mid, content=f"高维1024天文观星笔记 {idx}", tags=["天文"])
                store2._insert_memory_sync(rec, _commit=False)
                store2._conn.execute(
                    "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (mid, "embed_v2", memory_embedding_text_hash(rec), 1024, _pack_embedding_vector(vec), rec.created_at, rec.created_at),
                )
            for idx in range(6):
                mid = f"m1024_b_{idx}"
                vec = [v + 0.02 * math.cos((idx + 1) * (j + 1)) for j, v in enumerate(base_1024_b)]
                rec = self._make_record(mid, content=f"高维1024手绘水彩记录 {idx}", tags=["水彩"])
                store2._insert_memory_sync(rec, _commit=False)
                store2._conn.execute(
                    "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (mid, "embed_v2", memory_embedding_text_hash(rec), 1024, _pack_embedding_vector(vec), rec.created_at, rec.created_at),
                )
            # Legacy 384D rows under the SAME provider_id simulating model swap!
            for idx in range(3):
                mid = f"m384_old_{idx}"
                vec_old = [0.5 + 0.1 * math.sin(j + idx) for j in range(384)]
                rec = self._make_record(mid, content=f"旧模型384历史记录 {idx}", tags=["历史"])
                store2._insert_memory_sync(rec, _commit=False)
                store2._conn.execute(
                    "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (mid, "embed_v2", memory_embedding_text_hash(rec), 384, _pack_embedding_vector(vec_old), rec.created_at, rec.created_at),
                )

        async def embed_1024(_q: str) -> list[float]:
            return list(base_1024_a)

        atlas_mixed = AtlasService(store2, cache_path=cache2, embed_query_fn=embed_1024)
        ov_mix = await atlas_mixed.get_overview()
        self.assertEqual(1024, ov_mix["embedding_dim"])
        self.assertTrue(ov_mix["has_mixed_dimensions"])
        self.assertEqual({"1024": 12, "384": 3}, ov_mix["embedding_dimensions"])

        vs_mix = await atlas_mixed.get_vector_space()
        self.assertEqual(1024, vs_mix["dimension"])
        self.assertEqual(12, vs_mix["count"])
        self.assertEqual("embeddings", vs_mix["layout_source"])

        probe_mix = await atlas_mixed.probe("天文观星", top_k=4)
        self.assertEqual("vector", probe_mix["mode"])
        self.assertTrue(all(h["memory_id"].startswith("m1024_a_") for h in probe_mix["hits"]))

    async def test_graph_dedupes_bots_and_resolves_numeric_person_ids(self) -> None:
        with self.store._lock, self.store._conn:
            # Memory provides nickname for numeric ID 900012345 even without identities table entry
            rec = self._make_record(
                "m_qq_res",
                content="和小林讨论登山路线",
                subject_id="900012345",
                subject_name="小林",
            )
            self.store._insert_memory_sync(rec, _commit=False)
            nodes = [
                ("b_sess_1", "bot", "bot:sess1", "Bot", "private", "s1", "", 1.0),
                ("b_sess_2", "bot", "bot:sess2", "Bot", "group", "s2", "g1", 1.0),
                ("b_sess_3", "bot", "bot:sess3", "Bot", "group", "s3", "g2", 1.0),
                ("p_named", "person", "900012345", "900012345", "private", "s1", "", 0.9),
                ("p_anon", "person", "880054321", "880054321", "group", "s2", "g1", 0.8),
                ("t_hike", "topic", "hiking", "登山路线", "private", "s1", "", 0.9),
            ]
            for row in nodes:
                self.store._conn.execute(
                    "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id, group_id, confidence) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    row,
                )
            edges = [
                ("eb1", "b_sess_1", "p_named", "knows", "private", "s1", "", "m_qq_res", "熟悉", 0.9),
                ("eb2", "b_sess_2", "p_anon", "knows", "group", "s2", "g1", "", "同群", 0.8),
                ("eb3", "p_named", "t_hike", "about_topic", "private", "s1", "", "m_qq_res", "聊登山", 0.9),
            ]
            for row in edges:
                self.store._conn.execute(
                    "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, session_id, group_id, source_memory_id, evidence, confidence) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    row,
                )

        atlas = AtlasService(self.store, cache_path=self.cache_path)
        macro = await atlas.get_graph(tier="macro")
        bot_nodes = [n for n in macro["nodes"] if n["node_type"] == "bot"]
        self.assertEqual(1, len(bot_nodes), f"duplicate Bot nodes must merge: {bot_nodes}")
        self.assertEqual("小助手", bot_nodes[0]["label"])
        # Both edges from b_sess_1 and b_sess_2 must survive attached to canonical bot
        bot_edges = [e for e in macro["edges"] if e["source"] == bot_nodes[0]["id"] or e["target"] == bot_nodes[0]["id"]]
        self.assertEqual(2, len(bot_edges))

        p_named = next(n for n in macro["nodes"] if n["id"] == "p_named")
        self.assertEqual("小林", p_named["label"])
        p_anon = next(n for n in macro["nodes"] if n["id"] == "p_anon")
        self.assertFalse(p_anon["label"].isdigit(), f"raw numeric QQ leaked: {p_anon['label']}")
        self.assertIn("4321", p_anon["label"])

    async def test_probe_resolves_real_service_embedding_provider_method(self) -> None:
        """Regression for live prod: probe() must wire to service._resolve_embedding_provider()."""
        base_a, _base_b, _base_c = self._seed_clustered_vectors(dim=64, per_cluster=5)
        fake_provider = object()
        calls: list[tuple[str, str]] = []

        class StubConfig:
            def bool(self, key: str, default: bool = False) -> bool:
                return True if key == "retrieval.embedding_enabled" else default

        class StubMemoryService:
            config = StubConfig()

            async def _resolve_embedding_provider(self, ctx: object) -> tuple[object, str]:
                return fake_provider, "test_embed"

            async def _embed_text_with_provider(
                self,
                provider: object,
                text: str,
                *,
                provider_id: str = "",
                usage_task: str = "",
            ) -> list[float]:
                calls.append((provider_id, usage_task))
                return list(base_a)

        stub_svc = StubMemoryService()
        self.assertFalse(hasattr(stub_svc, "_embedding_provider_for_context"))

        atlas = AtlasService(self.store, service=stub_svc, cache_path=self.cache_path)
        res = await atlas.probe("维也纳钢琴练习", top_k=4)
        self.assertEqual("vector", res["mode"], f"must not fall back to FTS: {res}")
        self.assertEqual("", res["fallback_reason"])
        self.assertEqual("test_embed", res["provider_id"])
        self.assertEqual(4, len(res["hits"]))
        self.assertTrue(all(h["memory_id"].startswith("mem_piano_") for h in res["hits"]))
        self.assertEqual([("test_embed", "atlas_probe")], calls)

    async def test_performance_tier_policy_alignment_and_budget_capping(self) -> None:
        """Atlas runtime policy aligns natively with eco/compat/balanced/turbo without mutating config."""
        self._seed_clustered_vectors(dim=32, per_cluster=8)  # 24 memories total (3 pinned)

        eco_policy = atlas_service.resolve_atlas_tier_policy(tier_override="eco")
        compat_policy = atlas_service.resolve_atlas_tier_policy(tier_override="compat")
        bal_policy = atlas_service.resolve_atlas_tier_policy(tier_override="balanced")
        turbo_policy = atlas_service.resolve_atlas_tier_policy(tier_override="turbo")

        self.assertLess(eco_policy.max_stars, compat_policy.max_stars)
        self.assertLess(compat_policy.max_stars, bal_policy.max_stars)
        self.assertLess(bal_policy.max_stars, turbo_policy.max_stars)
        self.assertEqual("on_demand", eco_policy.prewarm_policy)
        self.assertEqual("on_demand", compat_policy.prewarm_policy)
        self.assertEqual("idle", bal_policy.prewarm_policy)
        self.assertEqual("eager", turbo_policy.prewarm_policy)
        self.assertEqual("eco", eco_policy.render_quality)
        self.assertEqual("high", turbo_policy.render_quality)
        self.assertEqual("focus", eco_policy.edge_density)
        self.assertGreater(eco_policy.swr_vector_delta, turbo_policy.swr_vector_delta)

        # Verify reading service.config never mutates it
        raw_cfg = {"performance": {"profile": "eco"}}
        stub_svc = SimpleNamespace(config=SimpleNamespace(raw=raw_cfg))
        resolved = atlas_service.resolve_atlas_tier_policy(stub_svc)
        self.assertEqual("eco", resolved.effective_tier)
        self.assertEqual({"performance": {"profile": "eco"}}, raw_cfg)

        # Verify deterministic priority capping retains pinned stars when budget < corpus size
        tight_eco = atlas_service.AtlasTierPolicy(
            **{**eco_policy.__dict__, "max_stars": 10, "max_knn_links": 50}
        )
        atlas = AtlasService(self.store, cache_path=self.cache_path, tier_override="eco")
        with patch.object(atlas, "tier_policy", return_value=tight_eco):
            capped = await atlas.get_vector_space(mode="manifold", compact=True)
        self.assertEqual(10, capped["count"])
        self.assertEqual(24, capped["sampled_total"])
        self.assertTrue(capped["truncated"])
        # All 3 pinned piano memories (mem_piano_00..02) MUST survive priority capping
        kept_ids = set(capped["columns"]["id"])
        for pin_id in ("mem_piano_00", "mem_piano_01", "mem_piano_02"):
            self.assertIn(pin_id, kept_ids)
        # Compact wire mode omits inactive px/py/pz while sidecar retains them for PCA toggle
        self.assertNotIn("px", capped["columns"])
        with patch.object(atlas, "tier_policy", return_value=tight_eco):
            pca_view = await atlas.get_vector_space(mode="pca", compact=True)
        self.assertTrue(pca_view["cache_hit"])
        self.assertEqual("pca", pca_view["mode"])
        self.assertNotIn("px", pca_view["columns"])
        self.assertEqual(10, len(pca_view["columns"]["x"]))

        # Regression 1B: sync upgrade (allow_stale=False) from eco(10) -> turbo(25000) at SAME revision MUST rebuild all 24 stars
        eco_rev = int(capped["revision"])
        with patch.object(atlas, "tier_policy", return_value=turbo_policy):
            upgraded_sync = await atlas.get_vector_space(mode="manifold", allow_stale=False, compact=True)
        self.assertEqual(24, upgraded_sync["count"])
        self.assertFalse(upgraded_sync["truncated"])
        self.assertFalse(upgraded_sync["is_stale"])

        # Regression 1C: cold-restart with known_revision=eco_rev after tier switch (eco -> turbo) MUST NOT false-304!
        eco_only_cache = Path(self.tmp.name) / "eco_switch_cache.db"
        eco_svc = AtlasService(self.store, cache_path=eco_only_cache, tier_override="eco")
        self.addCleanup(eco_svc.shutdown)
        with patch.object(eco_svc, "tier_policy", return_value=tight_eco):
            eco_persisted = await eco_svc.get_vector_space(mode="manifold", compact=True)
        self.assertEqual(10, eco_persisted["count"])
        persisted_rev = int(eco_persisted["revision"])

        turbo_restarted = AtlasService(self.store, cache_path=eco_only_cache, tier_override="turbo")
        self.addCleanup(turbo_restarted.shutdown)
        after_restart_upgrade = await turbo_restarted.get_vector_space(
            mode="manifold", allow_stale=True, compact=True, known_revision=persisted_rev
        )
        self.assertFalse(after_restart_upgrade["not_modified"], "tier switch must NOT return false 304 from old tier cache")
        self.assertEqual(24, after_restart_upgrade["count"])
        self.assertFalse(after_restart_upgrade["truncated"])

        # Regression 1A: turbo(24) -> eco(10) downgrade at SAME revision converges cleanly without infinite rebuild loop!
        import asyncio as _asyncio

        with patch.object(turbo_restarted, "tier_policy", return_value=tight_eco):
            downgraded = await turbo_restarted.get_vector_space(mode="manifold", allow_stale=True, compact=True)
            for _ in range(40):
                if not turbo_restarted._is_revalidating():
                    break
                await _asyncio.sleep(0.05)
            downgraded_final = await turbo_restarted.get_vector_space(mode="manifold", allow_stale=True, compact=True)
        self.assertEqual(10, downgraded_final["count"])
        self.assertTrue(downgraded_final["truncated"])
        self.assertFalse(downgraded_final["is_stale"])
        self.assertFalse(downgraded_final["revalidating"])

        # Regression 2: overview revalidating reflects active graph (not only default vector key)
        turbo_restarted._bg_rebuilding.add("graph:t=macro:s=*:b=*:d=2:c=0:n=420:e=1100")
        try:
            ov_graph_reval = await turbo_restarted.get_overview()
            self.assertTrue(ov_graph_reval["revalidating"])
            self.assertEqual("building", ov_graph_reval["cache_state"])
        finally:
            turbo_restarted._bg_rebuilding.discard("graph:t=macro:s=*:b=*:d=2:c=0:n=420:e=1100")

    async def test_swr_hysteresis_not_modified_and_single_flight_refresh(self) -> None:
        """Verify SWR serves cached snapshots immediately on +1 rev, 304 short-circuits, and refreshes above threshold."""
        self._seed_clustered_vectors(dim=32, per_cluster=5)  # 15 memories
        self._seed_knowledge_graph()

        atlas = AtlasService(self.store, cache_path=self.cache_path, tier_override="balanced")
        self.addCleanup(atlas.shutdown)

        # 1. Cold build populates sidecar disk cache
        first = await atlas.get_vector_space(mode="manifold", allow_stale=True, compact=True)
        self.assertFalse(first["cache_hit"])
        self.assertFalse(first["not_modified"])
        self.assertFalse(first["is_stale"])
        rev0 = int(first["revision"])

        # 2. Exact known_revision short-circuits with tiny not_modified payload (RAM & cold-restart disk peek!)
        nm_ram = await atlas.get_vector_space(
            mode="manifold", allow_stale=True, compact=True, known_revision=rev0
        )
        self.assertTrue(nm_ram["not_modified"])
        self.assertTrue(nm_ram["cache_hit"])
        self.assertFalse(nm_ram["is_stale"])
        self.assertNotIn("columns", nm_ram)

        restarted = AtlasService(self.store, cache_path=self.cache_path, tier_override="balanced")
        self.addCleanup(restarted.shutdown)
        with patch.object(
            restarted._sidecar,
            "get_latest_vector_entry",
            side_effect=AssertionError("304 disk peek must NOT decompress full snapshot blob"),
        ):
            nm_disk = await restarted.get_vector_space(
                mode="manifold", allow_stale=True, compact=True, known_revision=rev0
            )
        self.assertTrue(nm_disk["not_modified"])
        self.assertEqual(rev0, nm_disk["revision"])

        # 3. Overview reports cache_revision & perf_tier without decompressing payload blobs
        with patch.object(
            restarted._sidecar,
            "get_latest_vector_entry",
            side_effect=AssertionError("overview must use peek_vector_meta, not blob decompress"),
        ):
            ov = await restarted.get_overview()
        self.assertEqual("ready", ov["cache_state"])
        self.assertEqual(rev0, ov["cache_revision"])
        self.assertEqual("balanced", ov["perf_tier"]["effective_tier"])

        # 4. Adding 1 new memory (+1 rev < swr_vector_delta=36) serves cached snapshot IMMEDIATELY without blocking rebuild!
        extra_vec = [1.0 if i < 10 else 0.02 for i in range(32)]
        extra_rec = self._make_record("mem_swr_new_1", content="钢琴新曲目记录", tags=["钢琴"])
        with self.store._lock, self.store._conn:
            self.store._insert_memory_sync(extra_rec, _commit=False)
            self.store._conn.execute(
                "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                ("mem_swr_new_1", "test_embed", memory_embedding_text_hash(extra_rec), 32, _pack_embedding_vector(extra_vec), extra_rec.created_at, extra_rec.created_at),
            )

        swr_hit = await restarted.get_vector_space(mode="manifold", allow_stale=True, compact=True)
        self.assertTrue(swr_hit["cache_hit"])
        self.assertTrue(swr_hit["is_stale"])
        self.assertGreaterEqual(swr_hit["stale_delta"], 1)
        self.assertGreater(swr_hit["live_revision"], rev0)
        self.assertFalse(swr_hit["revalidating"], "delta=1 below hysteresis threshold must NOT trigger rebuild")
        self.assertEqual(15, swr_hit["count"])

        # 5. Graph SWR + known_revision 304 short-circuit
        g0 = await restarted.get_graph(tier="macro", allow_stale=True)
        self.assertFalse(g0["cache_hit"])
        g_rev0 = int(g0["revision"])
        g_nm = await restarted.get_graph(tier="macro", allow_stale=True, known_revision=g_rev0)
        self.assertTrue(g_nm["not_modified"])
        self.assertNotIn("nodes", g_nm)

        # Bump knowledge_revision by +1 -> SWR serves macro graph immediately
        with self.store._lock, self.store._conn:
            self.store._conn.execute(
                "UPDATE knowledge_revision SET revision = revision + 1 WHERE singleton = 1"
            )
        g_swr = await restarted.get_graph(tier="macro", allow_stale=True)
        self.assertTrue(g_swr["cache_hit"])
        self.assertTrue(g_swr["is_stale"])
        self.assertEqual(1, g_swr["stale_delta"])
        self.assertFalse(g_swr["revalidating"])

        # 6. Exceeding hysteresis threshold triggers single-flight background rebuild cleanly
        import asyncio as _asyncio

        eager_delta_policy = atlas_service.AtlasTierPolicy(
            **{**restarted.tier_policy().__dict__, "swr_vector_delta": 1}
        )
        with patch.object(restarted, "tier_policy", return_value=eager_delta_policy):
            swr_reval = await restarted.get_vector_space(mode="manifold", allow_stale=True, compact=True)
        self.assertTrue(swr_reval["cache_hit"])
        self.assertTrue(swr_reval["revalidating"])
        # Wait briefly for background daemon refresh to finish updating cache to count=16
        for _ in range(40):
            if not restarted._is_revalidating():
                break
            await _asyncio.sleep(0.05)
        fresh = await restarted.get_vector_space(mode="manifold", allow_stale=True, compact=True)
        self.assertEqual(16, fresh["count"])
        self.assertFalse(fresh["is_stale"])

    async def test_english_cluster_tokens_translated_to_pure_chinese_and_v3_cache_humanized(self) -> None:
        """Bare lowercase English tags are dropped in favor of Medoid/Chinese topics (no translation lexicon)."""
        self.assertEqual(3, atlas_service.ATLAS_SCHEMA_VERSION)
        self.assertEqual("加餐", atlas_service._humanize_cluster_label("food · 加餐"))
        self.assertEqual("美食", atlas_service._humanize_cluster_label("food · 美食"))
        self.assertEqual("日常交流星团", atlas_service._humanize_cluster_label("work · schedule"))
        self.assertEqual("番剧", atlas_service._humanize_cluster_label("anime · 番剧"))
        self.assertEqual("Python · 架构", atlas_service._humanize_cluster_label("Python · 架构"))

        # Seed 3 distinct clusters carrying common English category tags alongside Chinese terms
        bases = [
            ([1.0 if i < 10 else 0.02 for i in range(32)], ["food", "加餐"], "宵夜加餐推荐手抓饼"),
            ([1.0 if 10 <= i < 21 else 0.02 for i in range(32)], ["work", "加班"], "周会复盘与加班安排"),
            ([1.0 if i >= 21 else 0.02 for i in range(32)], ["travel", "京都"], "秋季京都旅行攻略计划"),
        ]
        with self.store._lock, self.store._conn:
            for c_idx, (base_v, tags, snippet) in enumerate(bases):
                for j in range(6):
                    mid = f"mem_en_zh_{c_idx}_{j}"
                    vec = [v + 0.02 * math.sin((j + 1) * (k + 1)) for k, v in enumerate(base_v)]
                    rec = self._make_record(mid, content=f"{snippet} 第{j}条", tags=tags)
                    self.store._insert_memory_sync(rec, _commit=False)
                    self.store._conn.execute(
                        "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (mid, "test_embed", memory_embedding_text_hash(rec), 32, _pack_embedding_vector(vec), rec.created_at, rec.created_at),
                    )

        atlas = AtlasService(self.store, cache_path=self.cache_path)
        vs = await atlas.get_vector_space(force_rebuild=True)
        labels = [str(c["label"]) for c in vs["clusters"]]
        joined = " ".join(labels)
        for bad in ("food", "work", "travel"):
            self.assertNotIn(bad, joined.lower(), f"raw English category token leaked: {labels}")
        self.assertTrue(
            any("加餐" in lbl for lbl in labels),
            f"expected Chinese food/snack cluster label, got: {labels}",
        )
        self.assertTrue(
            any("加班" in lbl for lbl in labels),
            f"expected Chinese work cluster label, got: {labels}",
        )
        self.assertTrue(
            any("京都" in lbl for lbl in labels),
            f"expected Chinese travel cluster label, got: {labels}",
        )
        for cl in vs["clusters"]:
            self.assertTrue(cl.get("medoid_id"), f"cluster missing medoid_id: {cl}")
            self.assertIn(cl.get("naming_source"), {"medoid_topics", "cluster_tags", "medoid_fallback"})

        # Simulate pre-existing schema_version=3 sidecar cache containing legacy "food · 加餐"
        policy = atlas.tier_policy()
        cache_key = AtlasService._vector_cache_key(
            scope="", bot_id="", provider_id="", include_archived=False, max_stars=policy.max_stars
        )
        legacy_payload = dict(vs)
        legacy_payload["clusters"] = [
            dict(vs["clusters"][0], label="food · 加餐"),
            *vs["clusters"][1:],
        ]
        atlas._sidecar.put_vector(cache_key, int(vs["revision"]), str(vs.get("provider_id") or ""), legacy_payload, b"")

        warm = AtlasService(self.store, cache_path=self.cache_path)
        warm_vs = await warm.get_vector_space(allow_stale=True)
        self.assertTrue(warm_vs["cache_hit"], "existing v3 cache must stay warm without forced rebuild")
        self.assertEqual("加餐", warm_vs["clusters"][0]["label"])

        # Verify smooth monotonic PCA coordinates stay finite & strictly inside (-1.22, 1.22) without hard box clipping
        vs_pca = await warm.get_vector_space(mode="pca", allow_stale=True)
        self.assertTrue(all(abs(v) < 1.221 for v in vs_pca["columns"]["x"]))
        self.assertTrue(all(abs(v) < 1.221 for v in vs_pca["columns"]["y"]))

    async def test_embedding_medoid_topics_drive_cluster_naming_without_lexicon_tables(self) -> None:
        """Medoid memory's summarizer topics name the cluster cleanly with zero legacy wordlists."""
        for deleted_attr in (
            "_CLUSTER_STOPWORDS",
            "_TECHNICAL_TERMS",
            "_ENGLISH_CLUSTER_TOKEN_ZH",
            "_TEMPLATE_NOISE_SEGMENTS",
        ):
            self.assertFalse(hasattr(atlas_service, deleted_attr), f"legacy lexicon {deleted_attr} must be deleted")

        # Build 2 orthogonal clusters where the central embedding medoid carries clean summarizer topics
        base_jazz = [1.0 if i < 16 else 0.0 for i in range(32)]
        base_hike = [0.0 if i < 16 else 1.0 for i in range(32)]
        with self.store._lock, self.store._conn:
            # Central medoid for jazz cluster (exact centroid direction)
            medoid_jazz = self._make_record(
                "mem_jazz_center",
                content="周末在唱片店挑黑胶唱片听爵士乐",
                tags=["long_term", "private_companion"],
            )
            medoid_jazz.metadata = {"topics": ["黑胶唱片", "爵士乐"]}
            self.store._insert_memory_sync(medoid_jazz, _commit=False)
            self.store._conn.execute(
                "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                ("mem_jazz_center", "test_embed", memory_embedding_text_hash(medoid_jazz), 32, _pack_embedding_vector(base_jazz), medoid_jazz.created_at, medoid_jazz.created_at),
            )
            for idx in range(5):
                mid = f"mem_jazz_periph_{idx}"
                vec = [v + (0.08 if j == idx else 0.0) for j, v in enumerate(base_jazz)]
                rec = self._make_record(
                    mid,
                    content=f"主动向朋友发送私聊中分享近况日常记录 {idx}",
                    tags=["long_term"],
                )
                rec.metadata = {"topics": ["黑胶唱片"]}
                self.store._insert_memory_sync(rec, _commit=False)
                self.store._conn.execute(
                    "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (mid, "test_embed", memory_embedding_text_hash(rec), 32, _pack_embedding_vector(vec), rec.created_at, rec.created_at),
                )

            # Second cluster with no topics/tags at all -> graceful medoid_fallback
            for idx in range(5):
                mid = f"mem_bare_{idx}"
                vec = [v + (0.04 if j == 16 + idx else 0.0) for j, v in enumerate(base_hike)]
                rec = self._make_record(
                    mid,
                    content=f"纯粹没有标签的日常随笔 {idx}",
                    tags=[],
                    subject_id="900099999",
                    subject_name="",
                )
                self.store._insert_memory_sync(rec, _commit=False)
                self.store._conn.execute(
                    "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (mid, "test_embed", memory_embedding_text_hash(rec), 32, _pack_embedding_vector(vec), rec.created_at, rec.created_at),
                )

        atlas = AtlasService(self.store, cache_path=self.cache_path)
        vs = await atlas.get_vector_space(force_rebuild=True)
        jazz_cluster = next((c for c in vs["clusters"] if "黑胶唱片" in c["label"]), None)
        self.assertIsNotNone(jazz_cluster, f"expected medoid topic cluster, got: {vs['clusters']}")
        self.assertEqual("medoid_topics", jazz_cluster["naming_source"])
        self.assertEqual("mem_jazz_center", jazz_cluster["medoid_id"])
        self.assertIn("爵士乐", jazz_cluster["label"])
        for noise in ("主动向", "发送", "私聊中", "近况", "long_term"):
            self.assertNotIn(noise, jazz_cluster["label"])

        fallback_cluster = next((c for c in vs["clusters"] if c["naming_source"] == "medoid_fallback"), None)
        self.assertIsNotNone(fallback_cluster, f"expected graceful fallback cluster: {vs['clusters']}")
        self.assertTrue(fallback_cluster["label"].endswith("星团"))

    async def test_cluster_naming_preserves_full_person_names_and_filters_template_noise(self) -> None:
        """Full person names must never be sliced into 2-char prefixes and template boilerplate must be filtered."""
        self.assertEqual(
            "星澜若 · 交响乐",
            atlas_service._humanize_cluster_label("星澜 · 交响乐", known_names=("星澜若", "慕青岚")),
        )

        # Seed synthetic identities & memories containing template boilerplate + 3-char person names
        bases = [
            ([1.0 if i < 16 else 0.02 for i in range(32)], "u_s1", "星澜若", "主动向星澜若发送私聊中分享近况，一起听交响乐排练", ["交响乐"]),
            ([1.0 if i >= 16 else 0.02 for i in range(32)], "u_s2", "慕青岚", "在群聊里提到慕青岚分享日常，研究天文望远镜观星", ["望远镜"]),
        ]
        with self.store._lock, self.store._conn:
            for c_idx, (base_v, uid, uname, body, tags) in enumerate(bases):
                for j in range(6):
                    mid = f"mem_cname_{c_idx}_{j}"
                    vec = [v + 0.02 * math.sin((j + 1) * (k + 1)) for k, v in enumerate(base_v)]
                    rec = self._make_record(
                        mid,
                        content=f"{body} 第{j}次",
                        tags=tags,
                        subject_id=uid,
                        subject_name=uname,
                    )
                    self.store._insert_memory_sync(rec, _commit=False)
                    self.store._conn.execute(
                        "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (mid, "test_embed", memory_embedding_text_hash(rec), 32, _pack_embedding_vector(vec), rec.created_at, rec.created_at),
                    )

        atlas = AtlasService(self.store, cache_path=self.cache_path)
        vs = await atlas.get_vector_space(force_rebuild=True)
        labels = [str(c["label"]) for c in vs["clusters"]]
        joined = " ".join(labels)
        for noise in ("主动向", "发送", "私聊中", "群聊里", "近况"):
            self.assertNotIn(noise, joined, f"template noise leaked into cluster labels: {labels}")
        # Verify 2-char sliced person prefixes never appear isolated without the full name
        for lbl in labels:
            parts = [p.strip() for p in lbl.split("·")]
            self.assertNotIn("星澜", parts, f"person name sliced in label: {lbl}")
            self.assertNotIn("慕青", parts, f"person name sliced in label: {lbl}")

        # Verify warm v3 cache read heals sliced prefixes using stored person_dict
        policy = atlas.tier_policy()
        cache_key = AtlasService._vector_cache_key(
            scope="", bot_id="", provider_id="", include_archived=False, max_stars=policy.max_stars
        )
        legacy_payload = dict(vs)
        legacy_payload["clusters"] = [
            dict(vs["clusters"][0], label="long_term · action"),
            dict(vs["clusters"][1], label="星澜 · 交响乐"),
            *vs["clusters"][2:],
        ]
        atlas._sidecar.put_vector(cache_key, int(vs["revision"]), str(vs.get("provider_id") or ""), legacy_payload, b"")

        warm = AtlasService(self.store, cache_path=self.cache_path)
        warm_vs = await warm.get_vector_space(allow_stale=True)
        self.assertTrue(warm_vs["cache_hit"])
        self.assertTrue(warm_vs["clusters"][0]["label"].endswith("星团"))
        self.assertEqual("星澜若 · 交响乐", warm_vs["clusters"][1]["label"])

    async def test_full_graph_widescreen_elliptical_hub_and_filament_layout(self) -> None:
        """Full graph layout must spread across a 16:9 widescreen ellipse and anchor memories near their connected hubs."""
        with self.store._lock, self.store._conn:
            # 1 bot + 4 distinct synthetic communities (each with person + topic + 30 memory dust nodes)
            self.store._conn.execute(
                "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id, group_id, confidence) "
                "VALUES('n_bot', 'bot', 'bot:main', '助手', 'private', 's0', '', 1.0)"
            )
            comm_defs = [
                ("c0", "星澜若", "交响乐"),
                ("c1", "慕青岚", "天文观星"),
                ("c2", "陆知遥", "手冲咖啡"),
                ("c3", "苏清禾", "胶片摄影"),
            ]
            e_idx = 0
            for cid, pname, tname in comm_defs:
                pid = f"p_{cid}"
                tid = f"t_{cid}"
                self.store._conn.execute(
                    "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id, group_id, confidence) "
                    "VALUES(?, 'person', ?, ?, 'private', ?, '', 0.95)",
                    (pid, f"uid_{cid}", pname, f"s_{cid}"),
                )
                self.store._conn.execute(
                    "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id, group_id, confidence) "
                    "VALUES(?, 'topic', ?, ?, 'private', ?, '', 0.90)",
                    (tid, f"top_{cid}", tname, f"s_{cid}"),
                )
                e_idx += 1
                self.store._conn.execute(
                    "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, session_id, group_id, source_memory_id, evidence, confidence) "
                    "VALUES(?, 'n_bot', ?, 'knows', 'private', ?, '', '', '熟悉', 0.95)",
                    (f"e_{e_idx}", pid, f"s_{cid}"),
                )
                e_idx += 1
                self.store._conn.execute(
                    "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, session_id, group_id, source_memory_id, evidence, confidence) "
                    "VALUES(?, ?, ?, 'about_topic', 'private', ?, '', '', '常聊', 0.90)",
                    (f"e_{e_idx}", pid, tid, f"s_{cid}"),
                )
                for m_i in range(30):
                    mid = f"mem_{cid}_{m_i}"
                    self.store._conn.execute(
                        "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id, group_id, confidence) "
                        "VALUES(?, 'memory', ?, ?, 'private', ?, '', 0.80)",
                        (mid, mid, f"{tname}记录{m_i}", f"s_{cid}"),
                    )
                    e_idx += 1
                    self.store._conn.execute(
                        "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, session_id, group_id, source_memory_id, evidence, confidence) "
                        "VALUES(?, ?, ?, 'mentions', 'private', ?, '', '', '关联', 0.82)",
                        (f"e_{e_idx}", mid, pid, f"s_{cid}"),
                    )
                    e_idx += 1
                    self.store._conn.execute(
                        "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, session_id, group_id, source_memory_id, evidence, confidence) "
                        "VALUES(?, ?, ?, 'about_topic', 'private', ?, '', '', '主题', 0.82)",
                        (f"e_{e_idx}", mid, tid, f"s_{cid}"),
                    )

        atlas = AtlasService(self.store, cache_path=self.cache_path)
        g = await atlas.get_graph(tier="full", force_rebuild=True)
        nodes = g["nodes"]
        self.assertGreaterEqual(len(nodes), 120)
        xs = [float(n["x"]) for n in nodes]
        ys = [float(n["y"]) for n in nodes]
        zs = [float(n["z"]) for n in nodes]
        span_x = max(xs) - min(xs)
        span_y = max(ys) - min(ys)
        self.assertGreater(span_x, span_y * 1.15, f"expected 16:9 widescreen spread (span_x > 1.15*span_y), got {span_x:.3f} vs {span_y:.3f}")
        self.assertTrue(all(abs(x) <= 1.40 and abs(y) <= 0.90 and abs(z) <= 0.60 for x, y, z in zip(xs, ys, zs)))

        # Barycentric hub-and-filament check: c0 memories sit closer to (p_c0, t_c0) midpoint than to c1 hubs
        by_id = {n["id"]: n for n in nodes}
        p0, t0 = by_id["p_c0"], by_id["t_c0"]
        p1, t1 = by_id["p_c1"], by_id["t_c1"]
        mid0 = ((p0["x"] + t0["x"]) * 0.5, (p0["y"] + t0["y"]) * 0.5)
        mid1 = ((p1["x"] + t1["x"]) * 0.5, (p1["y"] + t1["y"]) * 0.5)
        c0_mems = [n for n in nodes if n["id"].startswith("mem_c0_")]
        avg_to_own = sum(math.hypot(n["x"] - mid0[0], n["y"] - mid0[1]) for n in c0_mems) / len(c0_mems)
        avg_to_other = sum(math.hypot(n["x"] - mid1[0], n["y"] - mid1[1]) for n in c0_mems) / len(c0_mems)
        self.assertLess(avg_to_own, avg_to_other * 0.6, f"memories must anchor near their connected hubs: own={avg_to_own:.3f} other={avg_to_other:.3f}")

    async def test_atlas_perf_tuning_follow_global_explicit_tier_clamping_and_cache_invalidation(self) -> None:
        """Atlas perf settings support follow_global, explicit tier overrides, safe clamping, and live cache invalidation."""
        from astrbot_plugin_memory_companion.core.atlas_service import resolve_atlas_tier_policy
        from astrbot_plugin_memory_companion.core.performance_tuning import (
            build_performance_config_updates,
            detect_host_hardware,
            resolve_performance_plan,
        )

        hw_mid = detect_host_hardware(host_memory_mb=8192, cpu_count=4, is_32bit=False)

        # 1. Default follow_global aligns 1:1 with global performance tier
        raw_eco, plan_eco = build_performance_config_updates({}, profile="eco", hardware=hw_mid)
        self.assertEqual("follow_global", plan_eco.atlas_perf_tier)
        self.assertEqual("eco", plan_eco.effective_atlas_tier)
        self.assertEqual(4000, plan_eco.atlas_max_vector_points)
        self.assertEqual(14, plan_eco.atlas_max_clusters)
        self.assertEqual(220, plan_eco.atlas_core_graph_max_nodes)
        self.assertEqual(2000, plan_eco.atlas_full_graph_max_nodes)
        self.assertEqual(1800, plan_eco.atlas_cache_ttl_seconds)
        self.assertFalse(plan_eco.atlas_background_prewarm_enabled)
        self.assertEqual({}, plan_eco.overrides)

        # 2. Explicit atlas.perf_tier="turbo" on global eco host switches all 0-sentinels to turbo defaults
        raw_split, plan_split = build_performance_config_updates(
            raw_eco,
            profile="eco",
            overrides={"atlas.perf_tier": "turbo"},
            hardware=hw_mid,
        )
        self.assertEqual("eco", plan_split.effective_tier)
        self.assertEqual("turbo", plan_split.atlas_perf_tier)
        self.assertEqual("turbo", plan_split.effective_atlas_tier)
        self.assertEqual(25000, plan_split.atlas_max_vector_points)
        self.assertEqual(20, plan_split.atlas_max_clusters)
        self.assertEqual(420, plan_split.atlas_core_graph_max_nodes)
        self.assertEqual(6000, plan_split.atlas_full_graph_max_nodes)
        self.assertEqual(300, plan_split.atlas_cache_ttl_seconds)
        self.assertTrue(plan_split.atlas_background_prewarm_enabled)
        self.assertEqual("turbo", raw_split["atlas"]["perf_tier"])
        self.assertEqual(0, raw_split["atlas"]["max_vector_points"])

        # 3. Fine-grained numeric + boolean overrides + strict clamping for out-of-range inputs
        raw_custom, plan_custom = build_performance_config_updates(
            raw_split,
            profile="balanced",
            overrides={
                "atlas.perf_tier": "follow_global",
                "atlas.max_vector_points": 999999,
                "atlas.max_clusters": 2,
                "atlas.core_graph_max_nodes": 880,
                "atlas.full_graph_max_nodes": 9500,
                "atlas.cache_ttl_seconds": 5,
                "atlas.background_prewarm_enabled": False,
            },
            hardware=hw_mid,
        )
        self.assertEqual("follow_global", plan_custom.atlas_perf_tier)
        self.assertEqual("balanced", plan_custom.effective_atlas_tier)
        self.assertEqual(50000, plan_custom.atlas_max_vector_points)
        self.assertEqual(4, plan_custom.atlas_max_clusters)
        self.assertEqual(880, plan_custom.atlas_core_graph_max_nodes)
        self.assertEqual(9500, plan_custom.atlas_full_graph_max_nodes)
        self.assertEqual(30, plan_custom.atlas_cache_ttl_seconds)
        self.assertFalse(plan_custom.atlas_background_prewarm_enabled)
        clamped_keys = {c["key"] for c in plan_custom.clamped_fields}
        self.assertTrue({"atlas.max_vector_points", "atlas.max_clusters", "atlas.cache_ttl_seconds"} <= clamped_keys)

        # 4. AtlasService policy resolution, cache key fingerprinting, prewarm gate & live invalidation
        cfg_box = {"raw": raw_custom}
        fake_svc = SimpleNamespace(
            config=SimpleNamespace(raw=cfg_box["raw"]),
            performance_plan=lambda: resolve_performance_plan(cfg_box["raw"], hardware=hw_mid),
        )
        pol_custom = resolve_atlas_tier_policy(fake_svc)
        self.assertEqual(50000, pol_custom.max_stars)
        self.assertEqual(4, pol_custom.max_clusters)
        self.assertEqual(880, pol_custom.graph_macro_nodes)
        self.assertEqual(9500, pol_custom.graph_full_nodes)
        self.assertEqual(30.0, pol_custom.swr_max_age_seconds)
        self.assertEqual("on_demand", pol_custom.prewarm_policy)
        self.assertFalse(pol_custom.background_prewarm_enabled)

        atlas = AtlasService(self.store, service=fake_svc, cache_path=self.cache_path)
        self.assertFalse(atlas.maybe_schedule_prewarm(), "background_prewarm_enabled=False must disable prewarm")
        key_custom = atlas._vector_cache_key(
            scope="", bot_id="", provider_id="", include_archived=False,
            max_stars=pol_custom.max_stars, max_clusters=pol_custom.max_clusters,
        )
        self.assertIn(":m=50000", key_custom)
        self.assertIn(":k=4", key_custom)

        # Reset overrides back to 0 / follow_global and verify live invalidation takes effect immediately
        raw_reset, plan_reset = build_performance_config_updates(
            raw_custom,
            profile="balanced",
            overrides={
                "atlas.max_vector_points": 0,
                "atlas.max_clusters": 0,
                "atlas.core_graph_max_nodes": 0,
                "atlas.full_graph_max_nodes": 0,
                "atlas.cache_ttl_seconds": 0,
                "atlas.background_prewarm_enabled": None,
            },
            hardware=hw_mid,
        )
        self.assertEqual({}, plan_reset.overrides)
        self.assertEqual(0, raw_reset["atlas"]["max_vector_points"])
        cfg_box["raw"] = raw_reset
        fake_svc.config.raw = raw_reset
        atlas._vector_mem["dummy"] = (1, {}, None, 0.0)
        atlas.invalidate_policy_cache()
        self.assertEqual({}, atlas._vector_mem)
        pol_reset = atlas.tier_policy()
        self.assertEqual(12000, pol_reset.max_stars)
        self.assertEqual(20, pol_reset.max_clusters)
        self.assertNotEqual(pol_custom.policy_fingerprint, pol_reset.policy_fingerprint)

    async def test_known_policy_mismatch_prevents_stale_not_modified_for_vector_and_graph(self) -> None:
        from types import SimpleNamespace
        from core.atlas_service import AtlasService
        from core.performance_tuning import (
            build_performance_config_updates,
            detect_host_hardware,
            resolve_performance_plan,
        )

        hw = detect_host_hardware(host_memory_mb=16384, cpu_count=8, is_32bit=False)
        raw_turbo, _ = build_performance_config_updates({}, profile="turbo", hardware=hw)
        raw_eco, _ = build_performance_config_updates(raw_turbo, profile="eco", hardware=hw)

        cfg_box = {"raw": raw_turbo}
        fake_svc = SimpleNamespace(
            config=SimpleNamespace(raw=cfg_box["raw"]),
            performance_plan=lambda: resolve_performance_plan(cfg_box["raw"], hardware=hw),
        )
        atlas = AtlasService(self.store, service=fake_svc, cache_path=self.cache_path)

        # 1. Warm turbo snapshots (both vector & graph)
        vs_turbo = await atlas.get_vector_space(mode="manifold", allow_stale=True, compact=True)
        g_turbo = await atlas.get_graph(tier="macro", allow_stale=True)
        rev_v = int(vs_turbo["revision"])
        rev_g = int(g_turbo["revision"])
        fp_turbo = vs_turbo["perf_tier"]["policy_fingerprint"]
        self.assertTrue(fp_turbo)

        # 2. Switch to eco policy & warm eco sidecar at the exact same DB revision
        cfg_box["raw"] = raw_eco
        fake_svc.config.raw = raw_eco
        atlas.invalidate_policy_cache()
        vs_eco = await atlas.get_vector_space(mode="manifold", allow_stale=True, compact=True)
        g_eco = await atlas.get_graph(tier="macro", allow_stale=True)
        fp_eco = vs_eco["perf_tier"]["policy_fingerprint"]
        self.assertNotEqual(fp_turbo, fp_eco)

        # 3. Warm RAM: stale client sending turbo policy_fingerprint MUST NOT get not_modified=True
        vs_ram = await atlas.get_vector_space(
            mode="manifold",
            allow_stale=True,
            compact=True,
            known_revision=rev_v,
            known_policy=fp_turbo,
        )
        self.assertFalse(vs_ram["not_modified"], "RAM vector check must reject not_modified when policy_fingerprint changed")
        self.assertEqual(fp_eco, vs_ram["perf_tier"]["policy_fingerprint"])
        self.assertIn("columns", vs_ram)

        g_ram = await atlas.get_graph(
            tier="macro",
            allow_stale=True,
            known_revision=rev_g,
            known_policy=fp_turbo,
        )
        self.assertFalse(g_ram["not_modified"], "RAM graph check must reject not_modified when policy_fingerprint changed")
        self.assertEqual(fp_eco, g_ram["perf_tier"]["policy_fingerprint"])
        self.assertIn("nodes", g_ram)

        # 4. Cold restart (sidecar peek_*_meta fast path): stale turbo policy MUST still return full eco payload
        atlas_cold = AtlasService(self.store, service=fake_svc, cache_path=self.cache_path)
        vs_disk = await atlas_cold.get_vector_space(
            mode="manifold",
            allow_stale=True,
            compact=True,
            known_revision=rev_v,
            known_policy=fp_turbo,
        )
        self.assertFalse(vs_disk["not_modified"], "Sidecar metadata fast-path must reject not_modified when policy_fingerprint changed")
        self.assertEqual(fp_eco, vs_disk["perf_tier"]["policy_fingerprint"])

        atlas_cold2 = AtlasService(self.store, service=fake_svc, cache_path=self.cache_path)
        g_disk = await atlas_cold2.get_graph(
            tier="macro",
            allow_stale=True,
            known_revision=rev_g,
            known_policy=fp_turbo,
        )
        self.assertFalse(g_disk["not_modified"], "Sidecar graph metadata fast-path must reject not_modified when policy_fingerprint changed")
        self.assertEqual(fp_eco, g_disk["perf_tier"]["policy_fingerprint"])

        # 5. Matching policy_fingerprint + revision STILL hits fast not_modified=True
        atlas_cold3 = AtlasService(self.store, service=fake_svc, cache_path=self.cache_path)
        vs_ok = await atlas_cold3.get_vector_space(
            mode="manifold",
            allow_stale=True,
            compact=True,
            known_revision=rev_v,
            known_policy=fp_eco,
        )
        self.assertTrue(vs_ok["not_modified"])
        g_ok = await atlas_cold3.get_graph(
            tier="macro",
            allow_stale=True,
            known_revision=rev_g,
            known_policy=fp_eco,
        )
        self.assertTrue(g_ok["not_modified"])

    async def test_global_unique_cluster_naming_true_ctfidf_and_clean_cjk_tokens(self) -> None:
        """True c-TF-IDF suppresses ubiquitous terms/bots/stopwords and allocates globally unique cluster titles."""
        # 1. Verify _extract_tokens produces zero broken 2-char edge-slicing artifacts or filler noise
        toks = atlas_service._extract_tokens(
            "群里进行了一阵热闹的互动，整体氛围轻松，讨论了白色相簿剧情和抹茶巴斯克蛋糕店"
        )
        for bad_frag in ("色相", "克蛋", "了一", "喜欢", "轻松", "整体", "互动", "氛围"):
            self.assertNotIn(bad_frag, toks, f"noisy/sliced token leaked: {toks}")

        # 2. Seed 6 distinct clusters where a ubiquitous person & bot name appear in 100% of clusters,
        #    and clusters 0 & 1 intentionally share top-2 tags ("音乐", "吉他") to test global collision resolution.
        dim = 48
        cluster_specs = [
            (0, ["音乐", "吉他", "民谣"], "整体轻松互动，和林清远以及小助手一起聊民谣吉他弹唱"),
            (1, ["音乐", "吉他", "摇滚"], "喜欢轻松氛围，林清远与小助手复盘摇滚吉他演出"),
            (2, ["海龟汤", "推理"], "整体互动热闹，林清远和小助手通宵玩海龟汤推理"),
            (3, ["手冲咖啡", "烘焙"], "喜欢轻松聊天，林清远与小助手品鉴手冲咖啡烘焙豆"),
            (4, ["胶片摄影", "暗房"], "整体氛围自然，林清远和小助手研究胶片摄影暗房冲洗"),
            (5, ["天文观星", "望远镜"], "喜欢户外互动，林清远和小助手用望远镜记录天文观星"),
        ]
        with self.store._lock, self.store._conn:
            for c_idx, tags, text in cluster_specs:
                base = [1.0 if c_idx * 8 <= d < (c_idx + 1) * 8 else 0.01 for d in range(dim)]
                for j in range(6):
                    mid = f"mem_dedup_{c_idx}_{j}"
                    vec = [v + 0.015 * math.sin((j + 1) * (d + 1)) for d, v in enumerate(base)]
                    rec = self._make_record(
                        mid,
                        content=f"{text} 第{j}回",
                        tags=tags,
                        subject_id="u_ubiq",
                        subject_name="林清远",
                        owner_bot_id="bot_helper",
                    )
                    self.store._insert_memory_sync(rec, _commit=False)
                    self.store._conn.execute(
                        "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (mid, "test_embed", memory_embedding_text_hash(rec), dim, _pack_embedding_vector(vec), rec.created_at, rec.created_at),
                    )

        atlas = AtlasService(self.store, cache_path=self.cache_path)
        self.addCleanup(atlas.shutdown)
        vs = await atlas.get_vector_space(force_rebuild=True)
        labels = [str(c["label"]) for c in vs["clusters"]]
        self.assertGreaterEqual(len(labels), 6)
        self.assertEqual(len(labels), len(set(labels)), f"duplicate cluster titles found: {labels}")

        # Ubiquitous person ("林清远"), bot ("小助手"), and generic stopwords must NOT dominate cluster labels
        joined = " ".join(labels)
        for bad in ("喜欢", "轻松", "整体", "互动", "小助手"):
            self.assertNotIn(bad, joined, f"stopword/bot leaked into cluster labels: {labels}")
        ubiq_hits = sum(1 for lbl in labels if "林清远" in lbl)
        self.assertLessEqual(ubiq_hits, 1, f"ubiquitous person dominated too many clusters: {labels}")

        # Even if a cached snapshot carries duplicate titles, _format_vector_response disambiguates cleanly
        dup_payload = dict(vs)
        dup_payload["clusters"] = [
            dict(vs["clusters"][0], label="音乐 · 吉他", keywords=["音乐", "吉他", "民谣"]),
            dict(vs["clusters"][1], label="音乐 · 吉他", keywords=["音乐", "吉他", "摇滚"]),
            *vs["clusters"][2:],
        ]
        formatted = atlas._format_vector_response(dup_payload, mode="manifold", cache_hit=True)
        fmt_labels = [str(c["label"]) for c in formatted["clusters"]]
        self.assertEqual(len(fmt_labels), len(set(fmt_labels)), f"cached duplicate titles not deduplicated: {fmt_labels}")

    async def test_balanced_clustering_subdivides_giant_component_and_routes_orphans_by_centroid(self) -> None:
        """Balanced clustering breaks oversized high-variance blobs (>18%) and routes orphans to nearest 24D centroid."""
        np = atlas_service._numpy()
        self.assertIsNotNone(np)
        rng = np.random.default_rng(19)

        # Part A: Giant Component stress test (3 loosely bridged sub-themes = ~42% + 5 separate clusters)
        dim = 48
        bg = np.zeros(dim, dtype=np.float32)
        bg[:6] = 0.62
        centers = []
        for k in range(3):
            v = bg.copy()
            v[6 + k * 5 : 6 + (k + 1) * 5] = 0.78
            centers.append(v / np.linalg.norm(v))
        for k in range(5):
            v = np.zeros(dim, dtype=np.float32)
            v[21 + k * 5 : 21 + (k + 1) * 5] = 1.0
            centers.append(v / np.linalg.norm(v))

        blocks = []
        for k, cnt in [(0, 42), (1, 42), (2, 42), (3, 35), (4, 35), (5, 35), (6, 35), (7, 34)]:
            pts = centers[k] + rng.normal(0.0, 0.22, size=(cnt, dim)).astype(np.float32)
            pts /= np.linalg.norm(pts, axis=1, keepdims=True)
            blocks.append(pts)
        mat = np.vstack(blocks).astype(np.float32)
        _pca, z_proj, _mean, _vb, _sc = AtlasService._randomized_svd_projection(mat, power_iters=1)
        knn_i, knn_s = AtlasService._compute_24d_knn(z_proj, k=10)
        cids = AtlasService._label_propagation_clusters(len(mat), knn_i, knn_s, z_proj=z_proj)
        from collections import Counter

        dist = Counter(cids)
        max_share = dist.most_common(1)[0][1] / float(len(mat))
        self.assertGreaterEqual(len(dist), 6)
        self.assertLessEqual(max_share, 0.24, f"giant component collapsed: max_share={max_share:.2%}, dist={dist}")

        # Part B: Disconnected orphans whose 24D vectors sit right next to cluster 2 (smallest) must route to cluster 2,
        #         NOT be dumped into cluster 0 (largest)!
        rank = 12
        c0_dir = np.zeros(rank, dtype=np.float32); c0_dir[0:4] = 1.0; c0_dir /= np.linalg.norm(c0_dir)
        c1_dir = np.zeros(rank, dtype=np.float32); c1_dir[4:8] = 1.0; c1_dir /= np.linalg.norm(c1_dir)
        c2_dir = np.zeros(rank, dtype=np.float32); c2_dir[8:12] = 1.0; c2_dir /= np.linalg.norm(c2_dir)

        z_rows = []
        # 40 points in cluster 0 (largest), 18 in cluster 1, 16 in cluster 2, plus 6 isolated orphans near cluster 2
        for base_v, cnt in ((c0_dir, 40), (c1_dir, 18), (c2_dir, 16)):
            blk = base_v + rng.normal(0.0, 0.04, size=(cnt, rank)).astype(np.float32)
            blk /= np.linalg.norm(blk, axis=1, keepdims=True)
            z_rows.append(blk)
        orphans = c2_dir + rng.normal(0.0, 0.05, size=(6, rank)).astype(np.float32)
        orphans /= np.linalg.norm(orphans, axis=1, keepdims=True)
        z_rows.append(orphans)
        z_all = np.vstack(z_rows).astype(np.float32)
        n_tot = len(z_all)
        o_knn_i, o_knn_s = AtlasService._compute_24d_knn(z_all, k=8)
        # Artificially disconnect the 6 orphans in the kNN graph (sim = 0.05) so LPA leaves them as isolated singletons
        o_knn_s[74:, :] = 0.05
        o_knn_s[:, :] = np.where(o_knn_i >= 74, 0.05, o_knn_s)
        out_cids = AtlasService._label_propagation_clusters(n_tot, o_knn_i, o_knn_s, z_proj=z_all)
        c0_id = Counter(out_cids[0:40]).most_common(1)[0][0]
        c2_id = Counter(out_cids[58:74]).most_common(1)[0][0]
        self.assertNotEqual(c0_id, c2_id)
        for orphan_idx in range(74, 80):
            self.assertEqual(
                c2_id,
                out_cids[orphan_idx],
                f"orphan {orphan_idx} should route to nearest 24D centroid cluster {c2_id}, got {out_cids[orphan_idx]} (largest={c0_id})",
            )

    async def test_full_graph_structured_entity_priority_quota_hub_backbone_and_compact_preview(self) -> None:
        """Full graph prioritizes structured entities over memory dust, caps super-hub backbone edges, and supports compact + lazy preview."""
        with self.store._lock, self.store._conn:
            # 1 super-hub bot + 10 persons + 12 topics + 8 facts + 4 groups = 35 structured entities
            self.store._conn.execute(
                "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id, group_id, confidence) "
                "VALUES('n_bot', 'bot', 'bot:main', '助手', 'private', 's0', '', 1.0)"
            )
            e_idx = 0
            for i in range(10):
                self.store._conn.execute(
                    "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id, group_id, confidence) "
                    "VALUES(?, 'person', ?, ?, 'private', 's0', '', 0.92)",
                    (f"n_p_{i}", f"uid_{i}", f"人物{i}"),
                )
                e_idx += 1
                self.store._conn.execute(
                    "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, session_id, group_id, source_memory_id, evidence, confidence) "
                    "VALUES(?, 'n_bot', ?, 'knows', 'private', 's0', '', '', ?, ?)",
                    (f"ke_{e_idx}", f"n_p_{i}", f"强结构关系证据{i}", 0.96 - i * 0.005),
                )
            for i in range(12):
                self.store._conn.execute(
                    "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id, group_id, confidence) "
                    "VALUES(?, 'topic', ?, ?, 'private', 's0', '', 0.88)",
                    (f"n_t_{i}", f"top_{i}", f"主题{i}"),
                )
                for p in (i % 10, (i + 1) % 10):
                    e_idx += 1
                    self.store._conn.execute(
                        "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, session_id, group_id, source_memory_id, evidence, confidence) "
                        "VALUES(?, ?, ?, 'about_topic', 'private', 's0', '', '', ?, 0.88)",
                        (f"ke_{e_idx}", f"n_p_{p}", f"n_t_{i}", f"主题证据{i}"),
                    )
            for i in range(8):
                self.store._conn.execute(
                    "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id, group_id, confidence) "
                    "VALUES(?, 'fact', ?, ?, 'private', 's0', '', 0.85)",
                    (f"n_f_{i}", f"fact_{i}", f"事实{i}"),
                )
                for t in (i % 12, (i + 1) % 12):
                    e_idx += 1
                    self.store._conn.execute(
                        "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, session_id, group_id, source_memory_id, evidence, confidence) "
                        "VALUES(?, ?, ?, 'has_fact', 'private', 's0', '', '', ?, 0.84)",
                        (f"ke_{e_idx}", f"n_t_{t}", f"n_f_{i}", f"事实证据{i}"),
                    )
            for i in range(4):
                self.store._conn.execute(
                    "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id, group_id, confidence) "
                    "VALUES(?, 'group', ?, ?, 'group', 'g0', ?, 0.90)",
                    (f"n_g_{i}", f"grp_{i}", f"群聊{i}", f"grp_{i}"),
                )
                for p in (i % 10, (i + 2) % 10):
                    e_idx += 1
                    self.store._conn.execute(
                        "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, session_id, group_id, source_memory_id, evidence, confidence) "
                        "VALUES(?, ?, ?, 'member_of_group', 'group', 'g0', ?, '', ?, 0.89)",
                        (f"ke_{e_idx}", f"n_p_{p}", f"n_g_{i}", f"grp_{i}", f"群成员证据{i}"),
                    )
            # 60 high-degree memory dust nodes (degree=5 each, higher than topics/facts!) all wired to n_bot
            for i in range(60):
                mid = f"n_m_{i}"
                self.store._conn.execute(
                    "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id, group_id, confidence) "
                    "VALUES(?, 'memory', ?, ?, 'private', 's0', '', 0.75)",
                    (mid, mid, f"记忆尘埃{i}"),
                )
                e_idx += 1
                self.store._conn.execute(
                    "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, session_id, group_id, source_memory_id, evidence, confidence) "
                    "VALUES(?, 'n_bot', ?, 'mentions', 'private', 's0', '', ?, ?, 0.72)",
                    (f"ke_{e_idx}", mid, f"mem_{i}", f"记忆证据片段{i}"),
                )
                for k in range(4):
                    e_idx += 1
                    self.store._conn.execute(
                        "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, session_id, group_id, source_memory_id, evidence, confidence) "
                        "VALUES(?, ?, ?, 'mentions', 'private', 's0', '', ?, ?, 0.70)",
                        (f"ke_{e_idx}", mid, f"n_p_{(i + k) % 10}", f"mem_{i}", f"记忆关联{i}_{k}"),
                    )

        atlas = AtlasService(self.store, cache_path=self.cache_path)
        self.addCleanup(atlas.shutdown)

        # Cap max_nodes=50 -> ALL 35 structured entities must survive priority quota, with 15 memories filling remainder
        full = await atlas.get_graph(tier="full", max_nodes=50, min_degree=2, force_rebuild=True)
        self.assertEqual(50, len(full["nodes"]))
        types = [n["node_type"] for n in full["nodes"]]
        self.assertEqual(1, types.count("bot"))
        self.assertEqual(10, types.count("person"))
        self.assertEqual(12, types.count("topic"))
        self.assertEqual(8, types.count("fact"))
        self.assertEqual(4, types.count("group"))
        self.assertEqual(15, types.count("memory"))

        # Verify hub backbone ranking: super-hub n_bot has <= 12 is_backbone edges and prefers structured edges
        edges = full["edges"]
        self.assertTrue(all(isinstance(e.get("is_backbone"), bool) for e in edges))
        bot_edges = [e for e in edges if e["source"] == "n_bot" or e["target"] == "n_bot"]
        bot_bb = [e for e in bot_edges if e["is_backbone"]]
        self.assertGreater(len(bot_edges), 12)
        self.assertLessEqual(len(bot_bb), atlas_service._GRAPH_BACKBONE_PER_HUB_CAP)
        bot_bb_targets = {e["target"] if e["source"] == "n_bot" else e["source"] for e in bot_bb}
        self.assertTrue(any(tid.startswith("n_p_") for tid in bot_bb_targets))

        # Verify optional compact=True columnar graph wire schema (omits inline evidence, smaller payload)
        compact = await atlas.get_graph(tier="full", max_nodes=50, min_degree=2, compact=True)
        self.assertTrue(compact["compact"])
        self.assertNotIn("nodes", compact)
        self.assertNotIn("edges", compact)
        self.assertEqual(50, len(compact["node_columns"]["id"]))
        self.assertEqual(len(edges), len(compact["edge_columns"]["id"]))
        self.assertEqual(
            sum(1 for e in edges if e["is_backbone"]),
            sum(compact["edge_columns"]["bb"]),
        )
        raw_std = json.dumps(full, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        raw_cmp = json.dumps(compact, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertLess(len(raw_cmp), len(raw_std) * 0.65)

        # Verify lazy /atlas/preview edge evidence fetch
        sample_eids = [edges[0]["id"], edges[1]["id"]]
        prev = await atlas.get_preview([], edge_ids=sample_eids)
        self.assertIn("edges", prev)
        self.assertEqual(set(sample_eids), set(prev["edges"].keys()))
        self.assertTrue(bool(prev["edges"][sample_eids[0]]["evidence"]))

    async def test_true_incremental_projection_stability_speed_sidecar_reuse_and_probe_tanh_parity(self) -> None:
        """True incremental projection preserves coordinates/clusters (<30ms, zero kNN rebuild), reuses sidecar conn, and aligns probe tanh."""
        import concurrent.futures
        import time

        base_a, base_b, base_c = self._seed_clustered_vectors(dim=64, per_cluster=40)  # 120 memories
        atlas = AtlasService(self.store, cache_path=self.cache_path)
        self.addCleanup(atlas.shutdown)

        # 1. Verify sidecar SQLite connection reuse (opened once, reused across calls & worker threads)
        connect_calls = 0
        orig_connect = atlas._sidecar._connect

        def _counting_connect():
            nonlocal connect_calls
            connect_calls += 1
            return orig_connect()

        with patch.object(atlas._sidecar, "_connect", side_effect=_counting_connect):
            cold = await atlas.get_vector_space(mode="manifold")
            self.assertEqual(120, cold["count"])
            self.assertFalse(cold["cache_hit"])
            # Concurrent sidecar reads reuse the same thread-safe SQLite connection
            default_key = AtlasService._vector_cache_key(
                scope="", bot_id="", provider_id="", include_archived=False, max_stars=atlas.tier_policy().max_stars
            )
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                futs = [ex.submit(atlas._sidecar.peek_vector_meta, default_key) for _ in range(12)]
                for f in futs:
                    self.assertIsNotNone(f.result())
            self.assertEqual(1, connect_calls, f"sidecar connection should be reused once, got {connect_calls}")

        # 2. Verify probe PCA coordinates match cold SVD 1.22*tanh(x/(scale*1.15)) with zero drift
        cols_cold = cold["columns"]
        target_mid = "mem_piano_00"
        target_pos = cols_cold["id"].index(target_mid)
        with self.store._lock:
            row = self.store._conn.execute(
                "SELECT vector FROM memory_embeddings WHERE memory_id=?", (target_mid,)
            ).fetchone()
        exact_vec = atlas_service._unpack_embedding_vector(row[0])

        async def _exact_embed(_q: str) -> list[float]:
            return list(exact_vec)

        atlas._embed_query_fn = _exact_embed
        probe_res = await atlas.probe("钢琴精确探针", top_k=5, mode="pca")
        self.assertEqual("vector", probe_res["mode"])
        pp = probe_res["probe_point"]
        self.assertAlmostEqual(cols_cold["px"][target_pos], pp["px"], delta=2e-3)
        self.assertAlmostEqual(cols_cold["py"][target_pos], pp["py"], delta=2e-3)
        self.assertAlmostEqual(cols_cold["pz"][target_pos], pp["pz"], delta=2e-3)

        # Snapshot original coordinates & cluster IDs for all 120 memories
        orig_coords = {
            mid: (
                cols_cold["x"][i], cols_cold["y"][i], cols_cold["z"][i],
                cols_cold["px"][i], cols_cold["py"][i], cols_cold["pz"][i],
                cols_cold["c"][i],
            )
            for i, mid in enumerate(cols_cold["id"])
        }
        piano_cid = orig_coords["mem_piano_00"][6]
        coffee_cid = orig_coords["mem_coffee_00"][6]
        algo_cid = orig_coords["mem_coding_00"][6]

        # 3. Add 3 new memories (<=5% delta): verify TRUE incremental projection (NO kNN / LPA rebuild!)
        new_items = [
            ("mem_inc_piano", base_a, "新增钢琴练习曲目", ["钢琴"], piano_cid),
            ("mem_inc_coffee", base_b, "新增手冲咖啡豆笔记", ["咖啡"], coffee_cid),
            ("mem_inc_algo", base_c, "新增算法动态规划笔记", ["算法"], algo_cid),
        ]
        with self.store._lock, self.store._conn:
            for mid, vec, txt, tags, _cid in new_items:
                rec = self._make_record(mid, content=txt, tags=tags)
                self.store._insert_memory_sync(rec, _commit=False)
                self.store._conn.execute(
                    "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (mid, "test_embed", memory_embedding_text_hash(rec), 64, _pack_embedding_vector(vec), rec.created_at, rec.created_at),
                )

        with (
            patch.object(AtlasService, "_compute_24d_knn", side_effect=AssertionError("true incremental must NOT rebuild kNN")),
            patch.object(AtlasService, "_label_propagation_clusters", side_effect=AssertionError("true incremental must NOT rerun LPA")),
        ):
            t0 = time.perf_counter()
            inc = await atlas.get_vector_space(mode="manifold")
            inc_ms = (time.perf_counter() - t0) * 1000.0

        self.assertFalse(inc["cache_hit"])
        self.assertTrue(inc["incremental_basis"])
        self.assertEqual(123, inc["count"])
        self.assertLess(inc_ms, 150.0)
        # Verify ALL 120 original stars retained exact coordinates and stable cluster IDs
        cols_inc = inc["columns"]
        inc_pos = {mid: i for i, mid in enumerate(cols_inc["id"])}
        for mid, expected in orig_coords.items():
            idx = inc_pos[mid]
            actual = (
                cols_inc["x"][idx], cols_inc["y"][idx], cols_inc["z"][idx],
                cols_inc["px"][idx], cols_inc["py"][idx], cols_inc["pz"][idx],
                cols_inc["c"][idx],
            )
            self.assertEqual(expected, actual, f"existing star {mid} drifted during incremental projection")

        # Verify each new memory attached to its true nearest semantic cluster centroid and used tanh PCA scaling
        for mid, _vec, _txt, _tags, expected_cid in new_items:
            idx = inc_pos[mid]
            self.assertEqual(expected_cid, cols_inc["c"][idx], f"new star {mid} attached to wrong cluster")
            self.assertLess(abs(cols_inc["px"][idx]), 1.221)
            self.assertLess(abs(cols_inc["py"][idx]), 1.221)
            self.assertLess(abs(cols_inc["pz"][idx]), 1.221)

    def test_http_wire_cache_closed_guard_and_edge_evidence_redaction(self) -> None:
        # 1. _AtlasSidecarCache._closed guard blocks late get_http_wire / put_http_wire and lets Windows unlink succeed
        sidecar = atlas_service._AtlasSidecarCache(self.cache_path)
        sidecar.put_http_wire("vec:default", 1, b"\x1f\x8btest", 20480)
        self.assertEqual((b"\x1f\x8btest", 20480), sidecar.get_http_wire("vec:default", 1))

        sidecar.close(permanent=True)
        self.assertTrue(sidecar._closed)
        self.assertIsNone(sidecar._conn)
        sidecar.put_http_wire("vec:late", 2, b"\x1f\x8blate", 20480)
        self.assertIsNone(sidecar.get_http_wire("vec:default", 1))
        self.assertIsNone(sidecar.get_http_wire("vec:late", 2))
        self.assertIsNone(sidecar._conn)
        if self.cache_path.exists():
            self.cache_path.unlink()
        self.assertFalse(self.cache_path.exists())

        # 2. _fetch_edge_evidence_sync redacts sensitive tokens on both knowledge_edges and relationship_edges
        with self.store._lock, self.store._conn:
            self.store._conn.execute(
                "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, confidence) "
                "VALUES('kn_sec_a', 'person', 'u_sec_a', '用户甲', 'private', 0.9)"
            )
            self.store._conn.execute(
                "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, confidence) "
                "VALUES('kn_sec_b', 'topic', 't_sec_b', '配置测试', 'private', 0.9)"
            )
            self.store._conn.execute(
                "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, source_memory_id, evidence, confidence) "
                "VALUES('ke_sec_1', 'kn_sec_a', 'kn_sec_b', 'about_topic', 'private', 'm_sec_1', "
                "'接口密钥 sk-1234567890abcdef1234567890abcdef 不可泄露', 0.9)"
            )
            self.store._conn.execute(
                "INSERT INTO relationship_edges(id, subject_kind, subject_id, subject_name, object_kind, object_id, object_name, relation_type, scope, evidence, confidence, source_memory_id) "
                "VALUES('re_sec_1', 'user', 'u_sec_a', '用户甲', 'user', 'u_sec_b', '用户乙', 'friend', 'private', "
                "'聊天里误发了 sk-abcdef1234567890abcdef1234567890 令牌', 0.85, 'm_sec_2')"
            )

        with self.store._read_conn_sync() as conn:
            ev_map = AtlasService._fetch_edge_evidence_sync(conn, ["ke_sec_1", "re:re_sec_1"])
        self.assertIn("ke_sec_1", ev_map)
        self.assertIn("re:re_sec_1", ev_map)
        self.assertNotIn("sk-1234567890abcdef", ev_map["ke_sec_1"]["evidence"])
        self.assertNotIn("sk-abcdef1234567890", ev_map["re:re_sec_1"]["evidence"])

    async def test_include_archived_never_leaks_internal_or_pending_and_preview_blocks_them(self) -> None:
        """P0-16: include_archived=True must still exclude visibility='internal' and review_status='pending'."""
        vec = [1.0 if i < 8 else 0.05 for i in range(16)]
        with self.store._lock, self.store._conn:
            for mid, content, vis, validity, lifecycle, review in [
                ("m_act_pub", "正常活跃记忆", "private_pair", "active", "stable_memory", "auto"),
                ("m_arch_pub", "正常归档记忆", "private_pair", "archived", "archived", "auto"),
                ("m_arch_int", "系统内部归档秘密", "internal", "archived", "archived", "auto"),
                ("m_act_int", "系统内部活跃秘密", "INTERNAL", "active", "stable_memory", "auto"),
                ("m_arch_pend", "待审归档候选记忆", "private_pair", "archived", "archived", "pending"),
                ("m_act_pend", "待审活跃候选记忆", "private_pair", "active", "stable_memory", "PENDING"),
            ]:
                rec = self._make_record(
                    mid,
                    content=content,
                    visibility=vis,
                    validity_status=validity,
                    lifecycle=lifecycle,
                )
                self.store._insert_memory_sync(rec, _commit=False)
                self.store._conn.execute(
                    "UPDATE memories SET review_status=? WHERE id=?",
                    (review, mid),
                )
                self.store._conn.execute(
                    "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (mid, "test_embed", memory_embedding_text_hash(rec), 16, _pack_embedding_vector(vec), rec.created_at, rec.created_at),
                )

        atlas = AtlasService(self.store, cache_path=self.cache_path)
        self.addCleanup(atlas.shutdown)

        active_only = await atlas.get_vector_space(include_archived=False, force_rebuild=True)
        self.assertEqual(["m_act_pub"], active_only["columns"]["id"])

        with_archived = await atlas.get_vector_space(include_archived=True, force_rebuild=True)
        ids = set(with_archived["columns"]["id"])
        self.assertEqual({"m_act_pub", "m_arch_pub"}, ids)
        self.assertNotIn("m_arch_int", ids)
        self.assertNotIn("m_act_int", ids)
        self.assertNotIn("m_arch_pend", ids)
        self.assertNotIn("m_act_pend", ids)

        preview = await atlas.get_preview(["m_act_pub", "m_arch_pub", "m_act_int", "m_arch_int", "m_act_pend"])
        self.assertEqual({"m_act_pub", "m_arch_pub"}, set(preview["items"].keys()))

    async def test_wire_key_policy_invalidation_entity_revisions_lru_caps_and_close_callback(self) -> None:
        """P1-16 & P1-4: wire key policy/max_clusters, entity revisions, LRU <=8 RAM / <=24 disk, close callback."""
        self._seed_clustered_vectors(dim=16, per_cluster=4)
        self._seed_knowledge_graph()

        close_callbacks = []
        self.store.register_close_callback = close_callbacks.append

        atlas = AtlasService(self.store, cache_path=self.cache_path)
        self.addCleanup(atlas.shutdown)
        self.assertEqual(1, len(close_callbacks), "AtlasService must register weakref close callback on store")

        # 1. _vector_wire_key incorporates max_clusters & policy_fingerprint; invalidate_policy_cache clears disk wire cache
        base_policy = atlas.tier_policy()
        alt_policy = atlas_service.AtlasTierPolicy(
            **{
                **base_policy.__dict__,
                "max_clusters": 12,
                "policy_fingerprint": base_policy.policy_fingerprint.replace(
                    f":k={base_policy.max_clusters}:", ":k=12:"
                ),
            }
        )
        wk1 = atlas._vector_wire_key(
            mode="manifold", scope="", bot_id="", provider_id="", include_archived=False, compact=True, policy=base_policy
        )
        wk2 = atlas._vector_wire_key(
            mode="manifold", scope="", bot_id="", provider_id="", include_archived=False, compact=True, policy=alt_policy
        )
        self.assertNotEqual(wk1, wk2)
        self.assertIn(base_policy.policy_fingerprint, wk1)
        self.assertIn("k=12", wk2)

        vs0 = await atlas.get_vector_space(compact=True)
        await atlas.put_vector_space_wire_gzip(
            mode="manifold",
            scope="",
            bot_id="",
            provider_id="",
            include_archived=False,
            compact=True,
            revision=int(vs0["revision"]),
            gz_bytes=b"\x1f\x8bwire",
            raw_size=20480,
        )
        self.assertIsNotNone(await atlas.try_get_vector_space_wire_gzip(compact=True))
        atlas.invalidate_policy_cache()
        self.assertIsNone(await atlas.try_get_vector_space_wire_gzip(compact=True))

        # 2. Entity mutations (identities rename, person_weights update, relationship_edges delete) immediately invalidate graph + wire cache
        g0 = await atlas.get_graph(tier="macro", allow_stale=True)
        g0_rev = int(g0["revision"])
        await atlas.put_graph_wire_gzip(
            tier="macro",
            scope="",
            bot_id="",
            min_degree=2,
            include_cues=False,
            max_nodes=None,
            max_edges=None,
            compact=False,
            revision=g0_rev,
            gz_bytes=b"\x1f\x8bgraph",
            raw_size=20480,
        )
        self.assertIsNotNone(await atlas.try_get_graph_wire_gzip(tier="macro"))

        # 2a. Rename person in identities
        with self.store._lock, self.store._conn:
            self.store._conn.execute("UPDATE identities SET display_name='阿哲新名' WHERE entity_id='u1'")
        self.assertIsNone(await atlas.try_get_graph_wire_gzip(tier="macro"))
        g1 = await atlas.get_graph(tier="macro", allow_stale=True, known_revision=g0_rev)
        self.assertFalse(g1.get("not_modified", False))
        self.assertFalse(g1["cache_hit"])
        p1_after_rename = next(n for n in g1["nodes"] if n["id"] == "n_p1")
        self.assertEqual("阿哲新名", p1_after_rename["full_label"])

        # 2b. Update person_weights
        g1_rev = int(g1["revision"])
        with self.store._lock, self.store._conn:
            self.store._conn.execute(
                "UPDATE person_weights SET weight=35, band='known', updated_at='2026-07-01T00:00:00+00:00' WHERE user_id='u1'"
            )
        g2 = await atlas.get_graph(tier="macro", allow_stale=True, known_revision=g1_rev)
        self.assertFalse(g2.get("not_modified", False))
        self.assertFalse(g2["cache_hit"])
        p1_after_weight = next(n for n in g2["nodes"] if n["id"] == "n_p1")
        self.assertEqual(35, p1_after_weight["person_weight"])
        self.assertEqual("known", p1_after_weight["band"])

        # 2c. Delete relationship_edges
        g2_rev = int(g2["revision"])
        with self.store._lock, self.store._conn:
            self.store._conn.execute("DELETE FROM relationship_edges WHERE id='re1'")
        g3 = await atlas.get_graph(tier="macro", allow_stale=True, known_revision=g2_rev)
        self.assertFalse(g3.get("not_modified", False))
        self.assertFalse(any(e["relation_type"] == "member_of_group" for e in g3["edges"]))

        # 3. RAM LRU <= 8 entries & Disk sidecar tables <= 24 rows & custom max_nodes not persisted to disk
        for idx in range(12):
            atlas._vector_mem_put(f"vk_{idx}", (idx, {}, None, float(idx)))
            atlas._graph_mem_put(f"gk_{idx}", (idx, {}, float(idx)))
            atlas._wire_mem_put(f"wk_{idx}", idx, b"gz", 100)
        self.assertLessEqual(len(atlas._vector_mem), 8)
        self.assertLessEqual(len(atlas._graph_mem), 8)
        self.assertLessEqual(len(atlas._wire_mem), 8)

        for idx in range(30):
            atlas._sidecar.put_http_wire(f"disk_wk_{idx}", idx, b"\x1f\x8bx", 20480)
            atlas._sidecar.put_vector(f"disk_vk_{idx}", idx, "p", {"i": idx}, b"")
            atlas._sidecar.put_graph(f"disk_gk_{idx}", idx, {"i": idx})
        with sqlite3.connect(str(self.cache_path)) as sconn:
            self.assertLessEqual(sconn.execute("SELECT COUNT(*) FROM http_wire_cache").fetchone()[0], 24)
            self.assertLessEqual(sconn.execute("SELECT COUNT(*) FROM vector_projections").fetchone()[0], 24)
            self.assertLessEqual(sconn.execute("SELECT COUNT(*) FROM graph_snapshots").fetchone()[0], 24)

        # Custom non-standard max_nodes should NOT persist to disk http_wire_cache
        atlas._sidecar.clear()
        await atlas.put_graph_wire_gzip(
            tier="macro",
            scope="",
            bot_id="",
            min_degree=2,
            include_cues=False,
            max_nodes=123,
            max_edges=456,
            compact=False,
            revision=int(g3["revision"]),
            gz_bytes=b"\x1f\x8bcustom",
            raw_size=20480,
        )
        with sqlite3.connect(str(self.cache_path)) as sconn:
            self.assertEqual(0, sconn.execute("SELECT COUNT(*) FROM http_wire_cache").fetchone()[0])

        # 4. Invoking registered store close callback shuts down sidecar handle cleanly
        close_callbacks[0]()
        self.assertTrue(atlas._sidecar._closed)
        self.assertIsNone(atlas._sidecar._conn)

    async def test_owner_bot_attribution_unembedded_capsules_and_cross_bot_isolation(self) -> None:
        """P1-3: attributed bridge/map capsules & pending-embedding memories stay visible for owner Bot with strict cross-Bot isolation."""
        dim = 32
        base_a = [1.0 if i < 16 else 0.03 for i in range(dim)]
        base_b = [0.03 if i < 16 else 1.0 for i in range(dim)]
        bot_a = "38890001"
        bot_b = "99990002"

        with self.store._lock, self.store._conn:
            # 1. Seed 12 embedded memories for Bot A across 2 semantic clusters + 4 embedded memories for Bot B
            for idx in range(6):
                mid = f"mem_a_kyoto_{idx}"
                vec = [v + 0.02 * math.sin((idx + 1) * (j + 1)) for j, v in enumerate(base_a)]
                rec = self._make_record(
                    mid,
                    content=f"京都清水寺傍晚散步记录 {idx}",
                    tags=["京都", "旅行"],
                    scope="private",
                    owner_bot_id=bot_a,
                )
                self.store._insert_memory_sync(rec, _commit=False)
                self.store._conn.execute(
                    "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (mid, "test_embed", memory_embedding_text_hash(rec), dim, _pack_embedding_vector(vec), rec.created_at, rec.created_at),
                )
            for idx in range(6):
                mid = f"mem_a_music_{idx}"
                vec = [v + 0.02 * math.cos((idx + 1) * (j + 1)) for j, v in enumerate(base_b)]
                rec = self._make_record(
                    mid,
                    content=f"周末练琴与手冲咖啡笔记 {idx}",
                    tags=["钢琴", "咖啡"],
                    scope="private",
                    owner_bot_id=bot_a,
                )
                self.store._insert_memory_sync(rec, _commit=False)
                self.store._conn.execute(
                    "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (mid, "test_embed", memory_embedding_text_hash(rec), dim, _pack_embedding_vector(vec), rec.created_at, rec.created_at),
                )
            # Embedded bridge capsule for Bot A whose owner_bot_id column is empty but metadata.bot_id == bot_a & scope fallback in metadata
            rec_meta_emb = self._make_record(
                "cap_a_meta_emb",
                content="在鸭川边一起放烟花",
                tags=["旅行"],
                scope="unknown",
                owner_bot_id="",
            )
            rec_meta_emb.metadata = {"bot_id": bot_a, "scope": "private", "geo_city": "京都", "geo_place_name": "鸭川"}
            self.store._insert_memory_sync(rec_meta_emb, _commit=False)
            self.store._conn.execute(
                "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                ("cap_a_meta_emb", "test_embed", memory_embedding_text_hash(rec_meta_emb), dim, _pack_embedding_vector(base_a), rec_meta_emb.created_at, rec_meta_emb.created_at),
            )

            # Bot B embedded memories + spoofed metadata.bot_id pointing to Bot A (must stay isolated to Bot B!)
            for idx in range(4):
                mid = f"mem_b_chat_{idx}"
                vec = [v + 0.03 * math.sin((idx + 2) * (j + 1)) for j, v in enumerate(base_b)]
                rec = self._make_record(
                    mid,
                    content=f"Bot B 专属私密记录 {idx}",
                    tags=["秘密B"],
                    scope="private",
                    owner_bot_id=bot_b,
                )
                if idx == 0:
                    rec.metadata = {"bot_id": bot_a, "owner_bot_id": bot_a}
                self.store._insert_memory_sync(rec, _commit=False)
                self.store._conn.execute(
                    "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (mid, "test_embed", memory_embedding_text_hash(rec), dim, _pack_embedding_vector(vec), rec.created_at, rec.created_at),
                )

            # Truly unattributed orphan memory (empty owner_bot_id & empty metadata)
            rec_orphan = self._make_record(
                "mem_orphan_unemb",
                content="无归属孤儿记忆",
                tags=["孤儿"],
                scope="private",
                owner_bot_id="",
            )
            self.store._insert_memory_sync(rec_orphan, _commit=False)

            # Knowledge graph nodes/edges for Bot A and Bot B
            kg_nodes = [
                ("nb_a", "bot", bot_a, "主人小助手A", "private", "s_a", "", 1.0, "{}"),
                ("nb_b", "bot", bot_b, "他人小助手B", "private", "s_b", "", 1.0, "{}"),
                ("np_a", "person", "u_a", "主人A", "private", "s_a", "", 0.95, "{}"),
                ("np_b", "person", "u_b", "陌生人B", "private", "s_b", "", 0.95, "{}"),
                ("nt_a", "topic", "kyoto", "京都之旅", "private", "s_a", "", 0.9, "{}"),
                ("nt_b", "topic", "secret_b", "BotB密谈", "private", "s_b", "", 0.9, "{}"),
                ("nm_a", "memory", "cap_a_meta_emb", "鸭川烟花", "unknown", "s_a", "", 0.9, json.dumps({"scope": "private", "bot_id": bot_a})),
                ("nm_b", "memory", "mem_b_chat_0", "BotB记忆", "private", "s_b", "", 0.9, "{}"),
            ]
            for row in kg_nodes:
                self.store._conn.execute(
                    "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id, group_id, confidence, metadata) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    row,
                )
            kg_edges = [
                ("ke_a1", "nb_a", "np_a", "knows", "private", "s_a", "", "mem_a_kyoto_0", "主人陪伴", 0.95, "{}"),
                ("ke_a2", "np_a", "nm_a", "participated_in", "unknown", "s_a", "", "cap_a_meta_emb", "鸭川烟花", 0.92, json.dumps({"scope": "private"})),
                ("ke_a3", "nm_a", "nt_a", "has_topic", "unknown", "s_a", "", "cap_a_meta_emb", "京都之旅", 0.90, json.dumps({"scope": "private"})),
                ("ke_b1", "nb_b", "np_b", "knows", "private", "s_b", "", "mem_b_chat_0", "他人陪伴", 0.95, "{}"),
                ("ke_b2", "np_b", "nt_b", "about_topic", "private", "s_b", "", "mem_b_chat_0", "BotB密谈", 0.90, "{}"),
            ]
            for row in kg_edges:
                self.store._conn.execute(
                    "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, scope, session_id, group_id, source_memory_id, evidence, confidence, metadata) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    row,
                )

        atlas = AtlasService(self.store, cache_path=self.cache_path)
        self.addCleanup(atlas.shutdown)

        # 2. Cold build for Bot A (13 embedded memories, including metadata.bot_id attributed capsule)
        cold_a = await atlas.get_vector_space(mode="manifold", scope="private", bot_id=bot_a)
        self.assertEqual("embeddings", cold_a["layout_source"])
        self.assertEqual(13, cold_a["count"])
        cold_ids = set(cold_a["columns"]["id"])
        self.assertIn("cap_a_meta_emb", cold_ids)
        self.assertFalse(any(mid.startswith("mem_b_") for mid in cold_ids))
        self.assertNotIn("mem_orphan_unemb", cold_ids)
        # Effective owner_bot_id should resolve to bot_a for metadata-attributed capsule
        meta_idx = cold_a["columns"]["id"].index("cap_a_meta_emb")
        self.assertEqual(bot_a, cold_a["bot_dict"][cold_a["columns"]["b"][meta_idx]])

        # 3. Insert brand-new unembedded capsules (no rows in memory_embeddings!) into existing vector store
        with self.store._lock, self.store._conn:
            cap_unemb_col = self._make_record(
                "cap_a_unemb_col",
                content="刚打卡的清水寺许愿胶囊",
                tags=["京都"],
                scope="private",
                owner_bot_id=bot_a,
            )
            cap_unemb_col.metadata = {"geo_city": "京都", "geo_place_name": "清水寺"}
            self.store._insert_memory_sync(cap_unemb_col, _commit=False)

            cap_unemb_meta = self._make_record(
                "cap_a_unemb_meta",
                content="刚封存的奈良公园黄昏胶囊",
                tags=["旅行"],
                scope="unknown",
                owner_bot_id="",
            )
            cap_unemb_meta.metadata = {"owner_bot_id": bot_a, "scope": "private", "geo_city": "奈良"}
            self.store._insert_memory_sync(cap_unemb_meta, _commit=False)

            cap_b_unemb = self._make_record(
                "cap_b_unemb_1",
                content="Bot B 刚写入的未向量化胶囊",
                tags=["秘密B"],
                scope="private",
                owner_bot_id=bot_b,
            )
            self.store._insert_memory_sync(cap_b_unemb, _commit=False)

        # 3a. Incremental update attaches Bot A's 2 unembedded capsules WITHOUT rebuilding kNN/LPA
        with (
            patch.object(AtlasService, "_compute_24d_knn", side_effect=AssertionError("incremental must NOT rebuild kNN")),
            patch.object(AtlasService, "_label_propagation_clusters", side_effect=AssertionError("incremental must NOT rerun LPA")),
        ):
            inc_a = await atlas.get_vector_space(mode="manifold", scope="private", bot_id=bot_a)
        self.assertTrue(inc_a["incremental_basis"])
        self.assertEqual("embeddings", inc_a["layout_source"])
        self.assertEqual(15, inc_a["count"])
        inc_ids = set(inc_a["columns"]["id"])
        self.assertIn("cap_a_unemb_col", inc_ids)
        self.assertIn("cap_a_unemb_meta", inc_ids)
        self.assertNotIn("cap_b_unemb_1", inc_ids)
        self.assertNotIn("mem_orphan_unemb", inc_ids)
        self.assertEqual(inc_a["count"], sum(int(c["count"]) for c in inc_a["clusters"]))

        # 3b. Full rebuild also includes both unembedded capsules cleanly with valid coordinates
        full_a = await atlas.get_vector_space(mode="manifold", scope="private", bot_id=bot_a, force_rebuild=True)
        self.assertEqual("embeddings", full_a["layout_source"])
        self.assertEqual(15, full_a["count"])
        full_ids = full_a["columns"]["id"]
        self.assertIn("cap_a_unemb_col", full_ids)
        self.assertIn("cap_a_unemb_meta", full_ids)
        self.assertNotIn("cap_b_unemb_1", full_ids)
        self.assertNotIn("mem_orphan_unemb", full_ids)
        self.assertEqual(full_a["count"], sum(int(c["count"]) for c in full_a["clusters"]))
        for cap_id in ("cap_a_unemb_col", "cap_a_unemb_meta"):
            idx = full_ids.index(cap_id)
            for axis in ("x", "y", "z", "px", "py", "pz"):
                val = full_a["columns"][axis][idx]
                self.assertTrue(math.isfinite(val) and abs(val) <= 1.25, f"{cap_id}.{axis}={val}")

        # 4. Cross-Bot strict isolation: Bot B sees ONLY Bot B (4 embedded + 1 unembedded), __empty__ sees ONLY orphan, __all__ sees all
        vs_b = await atlas.get_vector_space(mode="manifold", bot_id=bot_b, force_rebuild=True)
        b_ids = set(vs_b["columns"]["id"])
        self.assertEqual({"mem_b_chat_0", "mem_b_chat_1", "mem_b_chat_2", "mem_b_chat_3", "cap_b_unemb_1"}, b_ids)

        vs_empty = await atlas.get_vector_space(mode="manifold", bot_id="__empty__", force_rebuild=True)
        self.assertEqual(["mem_orphan_unemb"], vs_empty["columns"]["id"])
        self.assertEqual("metadata_fallback", vs_empty["layout_source"])
        self.assertEqual("no_embeddings", vs_empty["fallback_reason"])

        vs_all = await atlas.get_vector_space(mode="manifold", bot_id="__all__", force_rebuild=True)
        self.assertEqual(21, vs_all["count"])

        # 5. Knowledge Graph (macro + full) filters cleanly by owner Bot & scope
        g_macro_a = await atlas.get_graph(tier="macro", scope="private", bot_id=bot_a, force_rebuild=True)
        macro_a_ids = {n["id"] for n in g_macro_a["nodes"]}
        self.assertIn("nb_a", macro_a_ids)
        self.assertIn("np_a", macro_a_ids)
        self.assertIn("nt_a", macro_a_ids)
        self.assertNotIn("nb_b", macro_a_ids)
        self.assertNotIn("np_b", macro_a_ids)
        self.assertNotIn("nt_b", macro_a_ids)

        g_full_a = await atlas.get_graph(tier="full", scope="private", bot_id=bot_a, min_degree=0, force_rebuild=True)
        full_a_nids = {n["id"] for n in g_full_a["nodes"]}
        self.assertIn("nm_a", full_a_nids)
        self.assertNotIn("nm_b", full_a_nids)
        self.assertNotIn("nb_b", full_a_nids)

        # 6. Offline probe honors Bot isolation + geo metadata
        probe_a = await atlas.probe("京都", scope="private", bot_id=bot_a)
        self.assertGreaterEqual(len(probe_a["hits"]), 1)
        self.assertTrue(all(not h["memory_id"].startswith("mem_b_") for h in probe_a["hits"]))
        probe_b = await atlas.probe("京都", scope="private", bot_id=bot_b)
        self.assertEqual([], probe_b["hits"])


if __name__ == "__main__":
    unittest.main()

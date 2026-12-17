"""Tests for T2-4B: CSLS hubness debiasing + independent graph entity vector pool."""
from __future__ import annotations

import math
import random
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.config import ConfigView  # noqa: E402
from astrbot_plugin_memory_companion.core.csls_index import (  # noqa: E402
    CSLS_DEFAULT_K,
    compute_local_neighbor_densities,
    csls_calibrated_score,
    csls_raw_score,
    get_cached_csls_index,
)
from astrbot_plugin_memory_companion.core.entity_vector_pool import (  # noqa: E402
    GRAPH_WEIGHT_DEFAULT,
    GRAPH_WEIGHT_RELATIONAL,
    EntityVectorPool,
)
from astrbot_plugin_memory_companion.core.graph_ppr import GraphEdge, GraphNode  # noqa: E402
from astrbot_plugin_memory_companion.core.models import (  # noqa: E402
    EntityRef,
    MemoryRecord,
    SessionContext,
    memory_embedding_text_hash,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine  # noqa: E402
from astrbot_plugin_memory_companion.core.store import (  # noqa: E402
    MemoryStore,
    _pack_embedding_vector,
)
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy  # noqa: E402


def _unit(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _make_record(
    mem_id: str,
    content: str,
    *,
    scope: str = "private",
    user_id: str = "u-1",
    group_id: str = "",
    bot_id: str = "bot-1",
    importance: float = 0.72,
    tags: list[str] | None = None,
) -> MemoryRecord:
    ts = _now_iso()
    session_id = (
        f"onebot:GroupMessage:{group_id}"
        if scope == "group"
        else f"onebot:FriendMessage:{user_id}"
    )
    return MemoryRecord(
        id=mem_id,
        memory_type="conversation_summary",
        subject=EntityRef(kind="user", id=user_id, name="林夏"),
        object=EntityRef(kind="bot", id=bot_id, name="助手"),
        platform="onebot",
        scope=scope,
        visibility="group_public" if scope == "group" else "private_pair",
        lifecycle="stable_memory",
        session_id=session_id,
        group_id=group_id if scope == "group" else "",
        owner_bot_id=bot_id,
        content=content,
        tags=list(tags or []),
        importance=importance,
        confidence=0.9,
        occurred_at=ts,
        created_at=ts,
        updated_at=ts,
    )


class CslsMathUnitTests(unittest.TestCase):
    def test_csls_formula_and_monotonic_calibration_match_standard_definition(self) -> None:
        # Exact standard formula: CSLS(q, x) = 2 * cos(q, x) - r_T(x)
        self.assertAlmostEqual(2.0 * 0.65 - 0.20, csls_raw_score(0.65, 0.20), places=6)
        self.assertAlmostEqual(2.0 * 0.72 - 0.90, csls_raw_score(0.72, 0.90), places=6)

        # Hub has HIGHER raw cosine (0.72 > 0.65), but high r_T=0.90 flips ranking below true match (r_T=0.20)
        med = 0.25
        hub_cal = csls_calibrated_score(0.72, 0.90, corpus_median_density=med)
        niche_cal = csls_calibrated_score(0.65, 0.20, corpus_median_density=med)
        self.assertGreater(csls_raw_score(0.65, 0.20), csls_raw_score(0.72, 0.90))
        self.assertGreater(niche_cal, hub_cal)

    def test_local_neighbor_density_k10_excludes_self_and_detects_hub_cluster(self) -> None:
        # 12 hub vectors tightly clustered around axis 0, plus 10 orthogonal niche vectors on axes 1..10
        dim = 24
        mids: list[str] = []
        vecs: list[list[float]] = []
        rng = random.Random(42)
        for i in range(12):
            v = [1.0] + [rng.uniform(-0.08, 0.08) for _ in range(dim - 1)]
            mids.append(f"hub-{i}")
            vecs.append(_unit(v))
        for j in range(10):
            v = [0.0] * dim
            v[1 + j] = 1.0
            mids.append(f"niche-{j}")
            vecs.append(v)

        densities = compute_local_neighbor_densities(mids, vecs, k=CSLS_DEFAULT_K)
        self.assertEqual(len(mids), len(densities))
        for i in range(12):
            self.assertGreater(densities[f"hub-{i}"], 0.90)
        for j in range(10):
            self.assertLess(densities[f"niche-{j}"], 0.10)

    def test_config_view_alias_and_default_enabled(self) -> None:
        self.assertTrue(ConfigView({}).bool("retrieval.csls_hubness_enabled", True))
        cfg_alias = ConfigView({"retrieval_advanced": {"csls_hubness_enabled": False}})
        self.assertFalse(cfg_alias.bool("retrieval.csls_hubness_enabled", True))


class CslsHubnessStressIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.store = MemoryStore(Path(self.temp.name) / "csls.db")
        self.store.initialize()
        self.addCleanup(self.store.close)
        self.ctx = SessionContext(
            session_id="onebot:FriendMessage:u-1",
            scope="private",
            platform="onebot",
            user_id="u-1",
            user_name="林夏",
            bot_id="bot-1",
        )
        self.policy = VisibilityPolicy()

    def _seed_vectors(self, items: list[tuple[MemoryRecord, list[float]]]) -> None:
        with self.store._lock, self.store._conn:
            for rec, vec in items:
                self.store._insert_memory_sync(rec, _commit=False)
                self.store._conn.execute(
                    "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (
                        rec.id,
                        "emb-test",
                        memory_embedding_text_hash(rec),
                        len(vec),
                        _pack_embedding_vector(vec),
                        rec.created_at,
                        rec.created_at,
                    ),
                )

    async def test_synthetic_hubness_stress_reduces_false_positive_domination_by_at_least_50_percent(
        self,
    ) -> None:
        """20-query Hubness stress test: dense centroid hubs dominate raw cosine Top-1,
        while CSLS (2*cos - r_T) cuts hub false positives by >= 50% and restores true matches.
        """
        dim = 32
        rng = random.Random(20261216)
        centroid = _unit([1.0] + [0.0] * (dim - 1))

        records: list[tuple[MemoryRecord, list[float]]] = []

        # 14 universal hub memories tightly packed near centroid (high r_T ~ 0.96)
        hub_ids: set[str] = set()
        for h in range(14):
            hid = f"hub-old-{h:02d}"
            hub_ids.add(hid)
            jitter = [rng.uniform(-0.04, 0.04) for _ in range(dim)]
            v = _unit([centroid[d] + jitter[d] for d in range(dim)])
            records.append(
                (
                    _make_record(
                        hid,
                        f"泛泛的旧日常寒暄与通用聊天记录编号 {h}",
                        importance=0.80,
                    ),
                    v,
                )
            )

        # 20 distinct niche memories on orthogonal dimensions 1..20 (low r_T ~ 0.0)
        # Each query sits between the centroid hub direction (weight 0.78) and the
        # true niche axis (weight 0.625), so raw cosine prefers hubs (~0.78) over
        # the true niche memory (~0.625), whereas CSLS flips every single one!
        query_specs: list[tuple[str, list[float]]] = []
        for t in range(20):
            tid = f"niche-target-{t:02d}"
            niche_vec = [0.0] * dim
            niche_vec[1 + t] = 1.0
            records.append(
                (
                    _make_record(
                        tid,
                        f"专属小众细节记忆条目 {t}",
                        importance=0.72,
                    ),
                    niche_vec,
                )
            )
            q_vec = [0.0] * dim
            q_vec[0] = 0.78
            q_vec[1 + t] = 0.625
            query_specs.append((tid, _unit(q_vec)))

        # 16 additional orthogonal background memories so corpus > 48
        for b in range(16):
            bid = f"bg-other-{b:02d}"
            bv = [0.0] * dim
            bv[21 + (b % 11)] = 1.0
            records.append((_make_record(bid, f"背景普通事件 {b}"), bv))

        self._seed_vectors(records)

        provider = SimpleNamespace(get_embedding=AsyncMock())
        engine_raw = RetrievalEngine(
            self.store,
            self.policy,
            retrieval_mode="basic",
            embedding_enabled=True,
            embedding_provider=provider,
            embedding_provider_id="emb-test",
            embedding_top_k=5,
            embedding_score_threshold=0.30,
            knowledge_graph_enabled=False,
            csls_hubness_enabled=False,
        )
        engine_csls = RetrievalEngine(
            self.store,
            self.policy,
            retrieval_mode="basic",
            embedding_enabled=True,
            embedding_provider=provider,
            embedding_provider_id="emb-test",
            embedding_top_k=5,
            embedding_score_threshold=0.30,
            knowledge_graph_enabled=False,
            csls_hubness_enabled=True,
        )

        raw_hub_top1 = 0
        csls_hub_top1 = 0
        raw_niche_top1 = 0
        csls_niche_top1 = 0
        csls_applied_count = 0

        for idx, (target_id, q_vec) in enumerate(query_specs):
            query_text = f"语义检索测试问题编号{idx}"
            provider.get_embedding.return_value = q_vec

            mem_raw, _scores_raw, _info_raw = await engine_raw._embedding_candidate_memories(
                query_text, self.ctx, include_pending=False
            )
            if mem_raw:
                if mem_raw[0].id in hub_ids:
                    raw_hub_top1 += 1
                if mem_raw[0].id == target_id:
                    raw_niche_top1 += 1

            mem_csls, _scores_csls, info_csls = await engine_csls._embedding_candidate_memories(
                query_text, self.ctx, include_pending=False, apply_csls=True
            )
            if info_csls.get("csls_applied"):
                csls_applied_count += 1
            if mem_csls:
                if mem_csls[0].id in hub_ids:
                    csls_hub_top1 += 1
                if mem_csls[0].id == target_id:
                    csls_niche_top1 += 1

        self.assertEqual(len(query_specs), csls_applied_count)
        self.assertGreaterEqual(raw_hub_top1, 18, f"Baseline hubs should dominate raw cosine: {raw_hub_top1}")
        reduction = (raw_hub_top1 - csls_hub_top1) / max(1, raw_hub_top1)
        # Hard acceptance bar: hub false-positive domination drops >= 50%
        self.assertGreaterEqual(
            reduction,
            0.50,
            f"Expected >=50% hub false-positive drop, got raw={raw_hub_top1}, csls={csls_hub_top1}",
        )
        self.assertGreaterEqual(csls_niche_top1, 18)
        self.assertLess(raw_niche_top1, 3)

    async def test_csls_lazy_cache_refreshes_on_vector_revision_change(self) -> None:
        dim = 8
        base = [
            (_make_record(f"v-{i}", f"向量记录 {i}"), _unit([1.0 if d == i else 0.0 for d in range(dim)]))
            for i in range(6)
        ]
        self._seed_vectors(base)

        provider = SimpleNamespace(get_embedding=AsyncMock(return_value=_unit([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])))
        engine = RetrievalEngine(
            self.store,
            self.policy,
            retrieval_mode="basic",
            embedding_enabled=True,
            embedding_provider=provider,
            embedding_provider_id="emb-test",
            embedding_top_k=4,
            knowledge_graph_enabled=False,
            csls_hubness_enabled=True,
        )

        evt1: dict = {}
        _, _, info1 = await engine._embedding_candidate_memories(
            "第一次查询", self.ctx, include_pending=False, evt_context_out=evt1, apply_csls=True
        )
        self.assertTrue(info1.get("csls_applied"))
        idx1 = get_cached_csls_index(
            self.store, scope_key=evt1["scope_key"], vector_revision=evt1["vector_revision"]
        )
        self.assertIsNotNone(idx1)
        self.assertEqual(6, idx1.corpus_size)

        # Second call at same revision reuses exact cached CslsNeighborhoodIndex object
        evt2: dict = {}
        await engine._embedding_candidate_memories(
            "第二次查询", self.ctx, include_pending=False, evt_context_out=evt2, apply_csls=True
        )
        idx2 = get_cached_csls_index(
            self.store, scope_key=evt2["scope_key"], vector_revision=evt2["vector_revision"]
        )
        self.assertIs(idx1, idx2)

        # Insert new memory + vector via public API -> memory_revision bumps -> CSLS cache refreshes lazily
        extra_rec = _make_record("v-6", "新增向量记录 6")
        await self.store.insert_memory(extra_rec)
        with self.store._lock, self.store._conn:
            self.store._conn.execute(
                "INSERT INTO memory_embeddings(memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    extra_rec.id,
                    "emb-test",
                    memory_embedding_text_hash(extra_rec),
                    8,
                    _pack_embedding_vector(_unit([0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0])),
                    extra_rec.created_at,
                    extra_rec.created_at,
                ),
            )

        evt3: dict = {}
        await engine._embedding_candidate_memories(
            "第三次查询", self.ctx, include_pending=False, evt_context_out=evt3, apply_csls=True
        )
        self.assertNotEqual(evt1["vector_revision"], evt3["vector_revision"])
        idx3 = get_cached_csls_index(
            self.store, scope_key=evt3["scope_key"], vector_revision=evt3["vector_revision"]
        )
        self.assertIsNotNone(idx3)
        self.assertEqual(7, idx3.corpus_size)
        self.assertIsNot(idx1, idx3)


class EntityVectorPoolAndRelationalWeightTests(unittest.IsolatedAsyncioTestCase):
    def test_entity_vector_pool_boosts_graph_weight_to_1_15_only_for_relational_queries(
        self,
    ) -> None:
        nodes = [
            GraphNode(id="n-lin", label="林夏", node_type="person", node_key="u-lin", confidence=0.95),
            GraphNode(id="n-zhou", label="周明", node_type="person", node_key="u-zhou", confidence=0.95),
            GraphNode(id="n-cat", label="橘猫团子", node_type="entity", node_key="cat-tuanzi", confidence=0.90),
            GraphNode(id="n-cafe", label="蓝瓶咖啡", node_type="place", node_key="blue-bottle", confidence=0.88),
        ]
        edges = [
            GraphEdge(
                source_node_id="n-lin",
                target_node_id="n-zhou",
                relation_type="室友",
                source_memory_id="m-rel-roommate",
                confidence=0.95,
                evidence="林夏和周明大学同住一个宿舍",
            ),
            GraphEdge(
                source_node_id="n-zhou",
                target_node_id="n-cat",
                relation_type="养了",
                source_memory_id="m-rel-cat",
                confidence=0.92,
                evidence="周明在阳台养了一只橘猫团子",
            ),
            GraphEdge(
                source_node_id="n-lin",
                target_node_id="n-cafe",
                relation_type="常去",
                source_memory_id="m-rel-cafe",
                confidence=0.85,
                evidence="林夏周末常去蓝瓶咖啡写稿",
            ),
        ]
        pool = EntityVectorPool(nodes, edges)
        self.assertEqual(4, pool.entity_count)
        self.assertEqual(3, pool.relation_count)

        # Relational query connecting two entities (zero Chinese keyword list needed!)
        rel_eval = pool.assess_relational_intent(
            "林夏和周明是怎么认识的",
            matched_seed_ids=["n-lin", "n-zhou"],
        )
        self.assertTrue(rel_eval.is_relational)
        self.assertTrue(rel_eval.connected_entity_pair)
        self.assertAlmostEqual(GRAPH_WEIGHT_RELATIONAL, rel_eval.graph_channel_weight, places=4)
        self.assertIn("m-rel-roommate", rel_eval.relation_memory_scores)

        # 2-hop relational query: 林夏 & 橘猫团子 connected through 周明
        two_hop_eval = pool.assess_relational_intent(
            "林夏见过橘猫团子吗",
            matched_seed_ids=["n-lin", "n-cat"],
        )
        self.assertTrue(two_hop_eval.is_relational)
        self.assertTrue(two_hop_eval.connected_entity_pair)
        self.assertAlmostEqual(1.15, two_hop_eval.graph_channel_weight, places=4)

        # Unrelated generic non-relational query stays at default 0.75
        plain_eval = pool.assess_relational_intent("明天天气预报有雨吗")
        self.assertFalse(plain_eval.is_relational)
        self.assertAlmostEqual(GRAPH_WEIGHT_DEFAULT, plain_eval.graph_channel_weight, places=4)

    async def test_retrieval_engine_dynamically_elevates_graph_weight_and_improves_relational_precision(
        self,
    ) -> None:
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        store = MemoryStore(Path(temp.name) / "rel_graph.db")
        store.initialize()
        self.addCleanup(store.close)

        ctx = SessionContext(
            session_id="onebot:FriendMessage:u-1",
            scope="private",
            platform="onebot",
            user_id="u-1",
            user_name="林夏",
            bot_id="bot-1",
        )
        # Seed a relation-backed memory vs a generic distractor mentioning the same names without relation
        rel_mem = _make_record(
            "m-rel-core",
            "林夏和周明是大学吉他社认识的老室友，经常一起排练。",
            importance=0.68,
            tags=["林夏", "周明", "吉他社"],
        )
        generic_mem = _make_record(
            "m-generic-noise",
            "林夏顺口提过周明昨天发了条朋友圈，内容是吐槽天气太热。",
            importance=0.92,
            tags=["朋友圈", "天气"],
        )
        await store.insert_memory(rel_mem)
        await store.insert_memory(generic_mem)

        # Provide scoped subgraph matching the store API
        async def _fake_subgraph(**_kwargs):
            return {
                "nodes": [
                    {"id": "n-lin", "label": "林夏", "node_type": "person", "node_key": "u-1", "confidence": 0.95},
                    {"id": "n-zhou", "label": "周明", "node_type": "person", "node_key": "u-zhou", "confidence": 0.95},
                    {"id": "n-club", "label": "吉他社", "node_type": "topic", "node_key": "guitar-club", "confidence": 0.90},
                ],
                "edges": [
                    {
                        "source_node_id": "n-lin",
                        "target_node_id": "n-zhou",
                        "relation_type": "大学室友",
                        "source_memory_id": "m-rel-core",
                        "confidence": 0.96,
                        "evidence": "林夏和周明是大学吉他社认识的老室友",
                    },
                    {
                        "source_node_id": "n-zhou",
                        "target_node_id": "n-club",
                        "relation_type": "社团成员",
                        "source_memory_id": "m-rel-core",
                        "confidence": 0.90,
                        "evidence": "吉他社排练",
                    },
                ],
                "person_links": [],
                "cross_window_threads": [],
            }

        store.fetch_scoped_knowledge_subgraph = _fake_subgraph  # type: ignore[method-assign]

        engine = RetrievalEngine(
            store,
            VisibilityPolicy(),
            retrieval_mode="basic",
            embedding_enabled=False,
            knowledge_graph_enabled=True,
            graph_ppr_enabled=True,
            mad_rrf_fusion_enabled=True,
        )
        results = await engine.search("林夏和周明", ctx, top_k=5)
        self.assertTrue(results)
        self.assertEqual("m-rel-core", results[0].memory.id)
        rel_info = engine.last_path_info.get("relational_intent")
        self.assertIsInstance(rel_info, dict)
        self.assertTrue(rel_info["is_relational"])
        self.assertAlmostEqual(1.15, rel_info["graph_channel_weight"], places=4)


if __name__ == "__main__":
    unittest.main()

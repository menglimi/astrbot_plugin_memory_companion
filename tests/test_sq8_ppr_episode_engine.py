"""Integration and unit tests for 2-stage SQ8 quantization, Topic-Gated PPR,
first-class Episode storage & 3-way aggregate RRF, KG edge lazy lifecycle,
resumable person-fact reverification, and schema-validated text tool-call recovery."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.aggregate_recall import aggregate_recall_3way
from astrbot_plugin_memory_companion.core.episode_store import (
    ensure_episodes_schema_sync,
    get_episodes_for_memory_sync,
    search_episodes_sync,
    upsert_episode_sync,
)
from astrbot_plugin_memory_companion.core.kg_edge_lifecycle import (
    compute_threshold_crossing_iso,
    ensure_kg_edge_lifecycle_schema_sync,
    lazy_prune_expired_edges_sync,
    protect_edge_sync,
    reinforce_edge_sync,
    restore_edge_sync,
    weaken_edge_sync,
)
from astrbot_plugin_memory_companion.core.models import MemoryRecord, SearchResult, SessionContext
from astrbot_plugin_memory_companion.core.performance_tuning import (
    HostHardwareInfo,
    PERFORMANCE_PARAMS,
    resolve_performance_plan,
)
from astrbot_plugin_memory_companion.core.person_fact_reverify import (
    reverify_person_facts_batch_sync,
    run_person_fact_reverify_async,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.sq8_quantizer import (
    PureNumpySQ8Index,
    begin_sq8_search_context,
    build_sq8_diagnostics_for_search,
    end_sq8_search_context,
    maybe_block_top_k_sq8,
    set_sq8_search_total_vectors,
    should_activate_sq8,
)
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.structured_llm import call_structured_json
from astrbot_plugin_memory_companion.core.text_tool_call_recovery import recover_text_tool_calls
from astrbot_plugin_memory_companion.core.topic_graph_gating import SphericalTopicClusterer, TopicGatedPPR
from astrbot_plugin_memory_companion.core.topic_segmentation import memory_embedding_text_hash_v2
from astrbot_plugin_memory_companion.core.vector_search import (
    VectorBlock,
    VectorRef,
    VectorSnapshot,
    search_embeddings_sync,
)
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


class _CountingEmbeddingProvider:
    """Deterministic unit-vector embedding provider that counts exact API calls."""

    def __init__(self, dim: int = 16) -> None:
        self.dim = dim
        self.calls: list[str] = []

    def _vec(self, text: str) -> list[float]:
        vec = np.zeros((self.dim,), dtype=np.float32)
        if any(k in text for k in ("京都", "日出", "摄影", "钢琴", "音乐", "Chopin")):
            vec[: self.dim // 2] = 1.0
        elif any(k in text for k in ("拉面", "料理", "厨艺", "ramen")):
            vec[self.dim // 2 :] = 1.0
        else:
            vec[:] = 1.0
        vec /= float(np.linalg.norm(vec))
        return [float(x) for x in vec]

    async def get_embedding(self, text: str) -> list[float]:
        self.calls.append(text)
        return self._vec(text)


class PureNumpySq8TwoStageTests(unittest.IsolatedAsyncioTestCase):
    def test_sq8_4x_memory_reduction_chunked_scan_and_zero_span_append(self) -> None:
        rng = np.random.default_rng(7)
        n, d = 3000, 128
        mat = rng.normal(size=(n, d)).astype(np.float32)
        # Force dimension 0 to be strictly constant (zero span) to verify fit() == append() scaling.
        mat[:, 0] = 0.0
        ids = [f"v_{i}" for i in range(n)]
        query = rng.normal(size=(d,)).astype(np.float32)
        query[0] = 0.25

        idx = PureNumpySQ8Index.fit(ids, mat)
        self.assertEqual(n, idx.size)
        self.assertLess(idx.memory_bytes, mat.nbytes * 0.30)
        self.assertEqual(0.0, float(idx._scale[0]))
        self.assertTrue(np.all(idx._codes[:, 0] == 0))

        extra_vec = query.copy()
        extra_vec[0] = 0.5  # differs on constant dim -> must clamp to code 0 like fit()
        idx.append(["v_exact_hit"], extra_vec)
        self.assertEqual(0, int(idx._codes[-1, 0]))
        mat_full = np.vstack([mat, extra_vec.reshape(1, -1)])

        results, stats = idx.search_two_stage(
            query,
            exact_vectors=mat_full,
            top_k=10,
            coarse_k=128,
            mode="sq8_rerank",
        )
        self.assertTrue(stats.active)
        self.assertEqual(128, stats.coarse_candidates)
        self.assertEqual(128, stats.exact_reranked)
        self.assertEqual("v_exact_hit", results[0][0])

        q_u = query / np.linalg.norm(query)
        m_u = mat_full / np.linalg.norm(mat_full, axis=1, keepdims=True)
        exact_all = m_u @ q_u
        self.assertAlmostEqual(float(exact_all[n]), results[0][1], places=5)
        id_to_row = {f"v_{i}": i for i in range(n)}
        id_to_row["v_exact_hit"] = n
        for rid, score in results:
            self.assertAlmostEqual(float(exact_all[id_to_row[rid]]), score, places=5)

        self.assertFalse(should_activate_sq8("off", 20000))
        self.assertFalse(should_activate_sq8("auto", 500))
        self.assertTrue(should_activate_sq8("auto", 2500))
        self.assertTrue(should_activate_sq8("sq8_rerank", 50))
        # build_sq8_diagnostics_for_search must NEVER fabricate active=True when actually_ran=False.
        fake_diag = build_sq8_diagnostics_for_search(mode="sq8_rerank", total_vectors=5000, coarse_top_k=128)
        self.assertFalse(fake_diag["active"])
        self.assertEqual(0, fake_diag["coarse_candidates"])

    def test_vector_block_slots_cache_hit_view_sharing_and_real_ram_savings(self) -> None:
        self.assertIn("_sq8_index", VectorBlock.__slots__)
        rng = np.random.default_rng(19)
        n, d = 2500, 512
        mat = rng.normal(size=(n, d)).astype(np.float32)
        mat /= np.linalg.norm(mat, axis=1, keepdims=True)
        refs = tuple(VectorRef(memory_id=f"m_{i}", text_hash="h", updated_at="2026-12-20T00:00:00+00:00") for i in range(n))
        block = VectorBlock.from_array(refs, mat, dtype="<f4")
        float32_owned = block.owned_bytes

        view_indices = list(range(0, n, 2))
        view_refs = tuple(refs[i] for i in view_indices)
        view_block = VectorBlock.from_view(view_refs, block, view_indices)

        query = mat[42].tolist()
        fit_calls = 0
        orig_fit = PureNumpySQ8Index.fit

        def _counting_fit(ids_arg, mat_arg):
            nonlocal fit_calls
            fit_calls += 1
            return orig_fit(ids_arg, mat_arg)

        with patch.object(PureNumpySQ8Index, "fit", side_effect=_counting_fit):
            timings: list[float] = []
            for _ in range(3):
                t0 = time.perf_counter()
                begin_sq8_search_context("sq8_rerank", 64)
                try:
                    hits = maybe_block_top_k_sq8(block, query, top_k=5)
                finally:
                    st = end_sq8_search_context()
                timings.append((time.perf_counter() - t0) * 1000.0)
                self.assertIsNotNone(hits)
                self.assertEqual("m_42", hits[0][1].memory_id)
                self.assertAlmostEqual(1.0, hits[0][0], places=5)
                self.assertTrue(st["active"])

            # Searching a view block reuses root._sq8_index with ZERO extra fit() calls!
            begin_sq8_search_context("sq8_rerank", 64)
            try:
                view_hits = maybe_block_top_k_sq8(view_block, query, top_k=5)
            finally:
                end_sq8_search_context()
            self.assertEqual("m_42", view_hits[0][1].memory_id)

        self.assertEqual(1, fit_calls)
        self.assertIsInstance(block._sq8_index, PureNumpySQ8Index)
        # Cached 2nd/3rd queries must be strictly faster than initial fit query.
        self.assertLess(timings[1], timings[0])

        # Compacting root block drops redundant float32 matrix -> real ~4x vector RAM savings!
        block.compact_to_sq8()
        self.assertIsNone(block._matrix)
        self.assertEqual(b"", block._values)
        self.assertLess(block._sq8_index.memory_bytes, mat.nbytes * 0.28)
        self.assertLess(block.owned_bytes, float32_owned * 0.40)

        # Scanning two views sharing the same root SQ8 index must count memory_bytes once.
        view_b_indices = list(range(1, n, 2))
        view_b = VectorBlock.from_view(tuple(refs[i] for i in view_b_indices), block, view_b_indices)
        begin_sq8_search_context("sq8_rerank", 64)
        try:
            maybe_block_top_k_sq8(view_block, query, top_k=5)
            maybe_block_top_k_sq8(view_b, query, top_k=5)
        finally:
            st_dedup = end_sq8_search_context()
        self.assertIsNotNone(st_dedup)
        self.assertEqual(block._sq8_index.memory_bytes, st_dedup["memory_bytes"])
        self.assertEqual(n, st_dedup["total_vectors"])

    async def test_sq8_auto_activates_across_multiblock_1024d_snapshot_and_compacts_under_default_csls(self) -> None:
        # 2,500 rows of 1024-dim float32 split into 3 x <=4 MiB blocks (1024 + 1024 + 452).
        # Every single block is < DEFAULT_SQ8_AUTO_THRESHOLD (2000), yet total corpus >= 2000,
        # so sq8_quantization_mode="auto" MUST activate across all blocks!
        rng = np.random.default_rng(1024)
        n_total, dim = 2500, 1024
        mat = rng.normal(size=(n_total, dim)).astype(np.float32)
        mat /= np.linalg.norm(mat, axis=1, keepdims=True)
        target_idx = 2222
        query = mat[target_idx].tolist()

        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "sq8_multiblock.db")
            store.initialize()
            try:
                target_id = f"mb_{target_idx}"
                target_rec = MemoryRecord(
                    id=target_id,
                    scope="private",
                    session_id="qq:FriendMessage:u1",
                    platform="qq",
                    owner_bot_id="b1",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    memory_type="conversation_summary",
                    content="多块1024维向量自动触发SQ8测试目标记忆",
                )
                await store.insert_memory(target_rec)
                target_hash = memory_embedding_text_hash_v2(target_rec)
                await store.upsert_memory_embedding(
                    memory_id=target_id,
                    provider_id="test_1024",
                    text_hash=target_hash,
                    vector=query,
                )

                # Build 3 VectorBlocks (1024, 1024, 452) mirroring real 4 MiB BLOCK_BYTES splits.
                slices = [(0, 1024), (1024, 2048), (2048, n_total)]
                blocks: list[VectorBlock] = []
                for start, end in slices:
                    part_refs = tuple(
                        VectorRef(
                            memory_id=target_id if i == target_idx else f"mb_{i}",
                            text_hash=target_hash if i == target_idx else "h",
                            updated_at=target_rec.updated_at if i == target_idx else "2026-12-20T00:00:00+00:00",
                        )
                        for i in range(start, end)
                    )
                    blocks.append(VectorBlock.from_array(part_refs, mat[start:end], dtype="<f4"))
                self.assertEqual([1024, 1024, 452], [len(b.refs) for b in blocks])

                rev = await store.memory_revision()
                auth_key = ("private", "qq:FriendMessage:u1", "b1")
                cache_key = ("test_1024", dim, True, 1200, auth_key)
                snap = VectorSnapshot(
                    revision=rev,
                    valid_until=time.time() + 3600.0,
                    blocks=tuple(blocks),
                    counts=(("embedding_scanned_rows", n_total), ("embedding_candidates", n_total)),
                    byte_size=sum(b.byte_size for b in blocks),
                    complete=True,
                    precision="float32",
                )
                store._vector_search_cache = {cache_key: snap}

                # 1. mode="auto" on 3-block 2500x1024 snapshot with default csls_hubness_enabled=True!
                mems, scores, diag = await store.search_memory_embeddings(
                    provider_id="test_1024",
                    query=query,
                    expected_revision=rev,
                    authorization_key=auth_key,
                    eligible=lambda _m: True,
                    include_pending=True,
                    top_k=1,
                    threshold=-1.0,
                    batch_size=1024,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    csls_hubness_enabled=True,
                    sq8_mode="auto",
                    sq8_coarse_top_k=64,
                )
                self.assertEqual([target_id], [m.id for m in mems])
                self.assertAlmostEqual(1.0, scores[target_id], places=5)
                self.assertTrue(diag["sq8"]["active"])
                self.assertEqual("auto", diag["sq8"]["mode"])
                self.assertEqual(n_total, diag["sq8"]["total_vectors"])
                # Under auto (compact_dense=False), root blocks retain _matrix while caching _sq8_index.
                self.assertTrue(all(b._sq8_index is not None for b in blocks))
                self.assertTrue(all(b._matrix is not None for b in blocks))

                # 2. Switching already-cached blocks from auto -> sq8_rerank under default
                # csls_hubness_enabled=True MUST compact dense matrices to SQ8-only!
                mems2, scores2, diag2 = await store.search_memory_embeddings(
                    provider_id="test_1024",
                    query=query,
                    expected_revision=rev,
                    authorization_key=auth_key,
                    eligible=lambda _m: True,
                    include_pending=True,
                    top_k=1,
                    threshold=-1.0,
                    batch_size=1024,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    csls_hubness_enabled=True,
                    sq8_mode="sq8_rerank",
                    sq8_coarse_top_k=64,
                )
                self.assertEqual([target_id], [m.id for m in mems2])
                self.assertAlmostEqual(1.0, scores2[target_id], places=5)
                self.assertTrue(diag2["sq8"]["active"])
                self.assertEqual("sq8_rerank", diag2["sq8"]["mode"])
                for blk in blocks:
                    self.assertIsNotNone(blk._sq8_index)
                    self.assertIsNone(blk._matrix)
                    self.assertEqual(b"", blk._values)
            finally:
                store.close()

    async def test_retrieval_engine_forwards_sq8_config_and_populates_honest_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "sq8_store.db")
            store.initialize()
            try:
                provider = _CountingEmbeddingProvider(dim=16)
                for i in range(6):
                    mid = f"sq8_mem_{i}"
                    content = f"京都岚山日出摄影第{i}次记录" if i % 2 == 0 else f"东京拉面料理第{i}次记录"
                    rec = MemoryRecord(
                        id=mid,
                        scope="private",
                        session_id="qq:FriendMessage:u1",
                        platform="qq",
                        owner_bot_id="b1",
                        visibility="private_pair",
                        lifecycle="stable_memory",
                        memory_type="conversation_summary",
                        content=content,
                    )
                    await store.insert_memory(rec)
                    vec = await provider.get_embedding(content)
                    await store.upsert_memory_embedding(
                        memory_id=mid,
                        provider_id="test_emb",
                        text_hash=memory_embedding_text_hash_v2(rec),
                        vector=vec,
                    )

                ctx = SessionContext(
                    scope="private",
                    platform="qq",
                    session_id="qq:FriendMessage:u1",
                    user_id="u1",
                    bot_id="b1",
                )

                # 1. sq8_quantization_mode="sq8_rerank" activates SQ8 on real store EVEN UNDER
                # default csls_hubness_enabled=True, populates last_sq8_stats, AND compacts root blocks!
                engine_sq8 = RetrievalEngine(
                    store,
                    VisibilityPolicy(),
                    retrieval_mode="basic",
                    embedding_enabled=True,
                    embedding_provider=provider,
                    embedding_provider_id="test_emb",
                    csls_hubness_enabled=True,
                    sq8_quantization_mode="sq8_rerank",
                    sq8_coarse_top_k=64,
                )
                results, _blocked = await engine_sq8.search_with_diagnostics("京都 日出", ctx, top_k=3)
                self.assertGreaterEqual(len(results), 1)
                self.assertIsInstance(engine_sq8.last_sq8_stats, dict)
                self.assertTrue(engine_sq8.last_sq8_stats["active"])
                self.assertEqual("sq8_rerank", engine_sq8.last_sq8_stats["mode"])
                self.assertGreater(engine_sq8.last_sq8_stats["memory_bytes"], 0)
                cached_roots = [
                    blk.parent_block if blk.is_view else blk
                    for snap in getattr(store, "_vector_search_cache", {}).values()
                    for blk in snap.blocks
                ]
                self.assertTrue(cached_roots)
                for root_blk in cached_roots:
                    self.assertIsNotNone(root_blk._sq8_index)
                    self.assertIsNone(root_blk._matrix)
                    self.assertEqual(b"", root_blk._values)

                # 2. sq8_quantization_mode="auto" on 6 vectors (<2000) MUST report active=False (never fabricated!).
                engine_auto = RetrievalEngine(
                    store,
                    VisibilityPolicy(),
                    retrieval_mode="basic",
                    embedding_enabled=True,
                    embedding_provider=provider,
                    embedding_provider_id="test_emb",
                    csls_hubness_enabled=False,
                    sq8_quantization_mode="auto",
                    sq8_coarse_top_k=128,
                )
                await engine_auto.search_with_diagnostics("京都 日出", ctx, top_k=3)
                self.assertIsInstance(engine_auto.last_sq8_stats, dict)
                self.assertFalse(engine_auto.last_sq8_stats["active"])
                self.assertEqual(0, engine_auto.last_sq8_stats["coarse_candidates"])
            finally:
                store.close()

    def test_sq8_performance_tuning_integrated_into_params(self) -> None:
        hw = HostHardwareInfo(
            host_memory_mb=8192,
            cgroup_memory_mb=None,
            effective_memory_mb=8192,
            memory_source="windows",
            cpu_count=4,
            is_32bit=False,
            recommended_tier="balanced",
            recommendation_reason="test",
        )
        plan = resolve_performance_plan(
            {"performance": {"profile": "eco"}, "retrieval_advanced": {"sq8_coarse_top_k": 0}},
            hardware=hw,
        )
        self.assertEqual("sq8_rerank", plan.sq8_quantization_mode)
        self.assertEqual(64, plan.sq8_coarse_top_k)
        payload = plan.to_api_payload()
        self.assertEqual("sq8_rerank", payload["sq8_tuning"]["mode"])
        self.assertEqual(64, payload["sq8_tuning"]["coarse_top_k"])
        param_keys = {item["key"]: item["group"] for item in payload["params"]}
        self.assertEqual("retrieval", param_keys["retrieval_advanced.sq8_quantization_mode"])
        self.assertEqual("retrieval", param_keys["retrieval_advanced.sq8_coarse_top_k"])
        self.assertEqual(len(PERFORMANCE_PARAMS), len(payload["params"]))

    async def test_global_multiblock_sq8_caps_coarse_pool_and_supports_prewarm_and_python_fallback(self) -> None:
        """Multi-block corpus runs ONE global coarse pool (not coarse_k * blocks), supports fast matrix reload, mode switch, and pure-Python fallback."""
        from astrbot_plugin_memory_companion.core import vector_search as vs_mod
        from astrbot_plugin_memory_companion.core.models import EntityRef, memory_embedding_text_hash
        from astrbot_plugin_memory_companion.core.sq8_quantizer import search_blocks_top_k_sq8

        rng = np.random.default_rng(20261230)
        n_total, dim = 2400, 128
        mat = rng.normal(size=(n_total, dim)).astype(np.float32)
        mat /= np.linalg.norm(mat, axis=1, keepdims=True)
        target_idx = 2111
        query = mat[target_idx].tolist()

        # 1) Direct global 2-stage across 10 x 240-row blocks with coarse_k=64:
        #    MUST rerank ONLY 64 global candidates (NOT 10 * 64 = 640!).
        blocks: list[VectorBlock] = []
        for b in range(10):
            s, e = b * 240, (b + 1) * 240
            part_refs = tuple(
                VectorRef(memory_id=f"gb_{i}", text_hash="h", updated_at="2026-12-30T00:00:00+00:00")
                for i in range(s, e)
            )
            blocks.append(VectorBlock.from_array(part_refs, mat[s:e], dtype="<f4"))

        begin_sq8_search_context("sq8_rerank", 64)
        try:
            hits = search_blocks_top_k_sq8(blocks, query, top_k=5, threshold=-1.0)
        finally:
            st = end_sq8_search_context()
        self.assertIsNotNone(hits)
        self.assertEqual(f"gb_{target_idx}", hits[0][1].memory_id)
        self.assertAlmostEqual(1.0, hits[0][0], places=5)
        self.assertEqual(n_total, st["total_vectors"])
        self.assertEqual(64, st["coarse_candidates"])
        self.assertEqual(64, st["exact_reranked"])

        # 2) Pure-Python fallback (numpy unavailable) matches exact cosine on owned & view blocks.
        view_indices = list(range(10, 230, 3))
        view_blk = VectorBlock.from_view(tuple(blocks[0].refs[i] for i in view_indices), blocks[0], view_indices)
        np_scores_owned = vs_mod.block_scores(blocks[0], query)
        np_scores_view = vs_mod.block_scores(view_blk, query)
        with patch.object(vs_mod, "_numpy", return_value=None):
            py_scores_owned = vs_mod.block_scores(blocks[0], query)
            py_scores_view = vs_mod.block_scores(view_blk, query)
        self.assertEqual(len(np_scores_owned), len(py_scores_owned))
        self.assertLess(max(abs(a - b) for a, b in zip(np_scores_owned, py_scores_owned)), 1e-5)
        self.assertLess(max(abs(a - b) for a, b in zip(np_scores_view, py_scores_view)), 1e-5)

        # 3) Store prewarm in sq8_rerank mode compacts corpus RAM, reloads exact matrix via fast loader,
        #    and switching to sq8_mode='off' rebuilds exact dense vectors cleanly without stale SQ8 approximation.
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "global_sq8_store.db")
            store.initialize()
            try:
                sub_n = 300
                sub_dim = 64
                sub_mat = rng.normal(size=(sub_n, sub_dim)).astype(np.float32)
                sub_mat /= np.linalg.norm(sub_mat, axis=1, keepdims=True)
                sub_query = sub_mat[250].tolist()
                with store._lock, store._conn:
                    for i in range(sub_n):
                        rec = MemoryRecord(
                            id=f"gs_{i:04d}",
                            scope="private",
                            session_id="qq:FriendMessage:u1",
                            platform="qq",
                            owner_bot_id="b1",
                            subject=EntityRef(kind="user", id="u1"),
                            object=EntityRef.bot_self("b1"),
                            visibility="private_pair",
                            lifecycle="stable_memory",
                            memory_type="conversation_summary",
                            content=f"Global SQ8 integration record {i}",
                            metadata={"persona_id": "p1"},
                        )
                        store._insert_memory_sync(rec, _commit=False)
                        store._conn.execute(
                            "INSERT INTO memory_embeddings(memory_id,provider_id,text_hash,dimension,vector,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                            (rec.id, "emb_g", memory_embedding_text_hash(rec), sub_dim, sub_mat[i].tobytes(), rec.created_at, rec.created_at),
                        )

                hw_local = HostHardwareInfo(
                    host_memory_mb=8192,
                    cgroup_memory_mb=None,
                    effective_memory_mb=8192,
                    memory_source="test",
                    cpu_count=4,
                    is_32bit=False,
                    recommended_tier="balanced",
                    recommendation_reason="test",
                )
                store._performance_plan = resolve_performance_plan(
                    {"performance": {"profile": "eco"}, "retrieval_advanced": {"sq8_quantization_mode": "sq8_rerank", "sq8_coarse_top_k": 48}},
                    hardware=hw_local,
                )
                pw = await store.prewarm_vector_corpus(provider_id="emb_g", dimension=sub_dim, batch_size=60)
                self.assertTrue(pw["warmed"])
                corpus = next(iter(store._vector_corpus_cache.values()))
                self.assertTrue(all(b._sq8_index is not None and b._matrix is None for b in corpus.vector_blocks))

                rev = await store.memory_revision()
                auth_key = ("private", "qq:FriendMessage:u1", "b1")
                mems, scores, diag = await store.search_memory_embeddings(
                    provider_id="emb_g",
                    query=sub_query,
                    expected_revision=rev,
                    authorization_key=auth_key,
                    eligible=lambda _m: True,
                    include_pending=False,
                    top_k=5,
                    threshold=-1.0,
                    batch_size=60,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    sq8_mode="sq8_rerank",
                    sq8_coarse_top_k=48,
                )
                self.assertEqual("gs_0250", mems[0].id)
                self.assertAlmostEqual(1.0, scores["gs_0250"], places=5)
                self.assertTrue(diag["sq8"]["active"])
                self.assertEqual(48, diag["sq8"]["coarse_candidates"])
                self.assertEqual(48, diag["sq8"]["exact_reranked"])

                # Switching sq8_mode='off' after sq8_rerank compaction MUST NOT use dequantized SQ8 approximations
                mems_off, scores_off, diag_off = await store.search_memory_embeddings(
                    provider_id="emb_g",
                    query=sub_query,
                    expected_revision=rev,
                    authorization_key=auth_key,
                    eligible=lambda _m: True,
                    include_pending=False,
                    top_k=5,
                    threshold=-1.0,
                    batch_size=60,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    sq8_mode="off",
                )
                self.assertEqual("gs_0250", mems_off[0].id)
                self.assertAlmostEqual(1.0, scores_off["gs_0250"], places=5)
                self.assertFalse(diag_off["sq8"]["active"])
            finally:
                store.close()

    async def test_compacted_sq8_incremental_delete_preserves_codes_and_isolates_dense_mode(self) -> None:
        """Deleting a row from a compacted SQ8 corpus slices codes directly without dequantization and never pollutes dense mode."""
        from astrbot_plugin_memory_companion.core.models import EntityRef, memory_embedding_text_hash

        rng = np.random.default_rng(20261231)
        n_total, dim = 90, 64
        mat = rng.normal(size=(n_total, dim)).astype(np.float32)
        mat /= np.linalg.norm(mat, axis=1, keepdims=True)
        # Construct query with a non-1.0 exact dot product against target row 10 so SQ8 approx != exact float32.
        q_raw = 0.72 * mat[10] + 0.69 * mat[11]
        q_unit = q_raw / np.linalg.norm(q_raw)
        exact_target_score = float(np.dot(mat[10], q_unit))
        query = q_unit.tolist()

        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "sq8_inc_delete.db")
            store.initialize()
            try:
                with store._lock, store._conn:
                    for i in range(n_total):
                        rec = MemoryRecord(
                            id=f"inc_{i:03d}",
                            scope="private",
                            session_id="qq:FriendMessage:u1",
                            platform="qq",
                            owner_bot_id="b1",
                            subject=EntityRef(kind="user", id="u1"),
                            object=EntityRef.bot_self("b1"),
                            visibility="private_pair",
                            lifecycle="stable_memory",
                            memory_type="conversation_summary",
                            content=f"Incremental SQ8 slice record {i}",
                            metadata={"persona_id": "p1"},
                        )
                        store._insert_memory_sync(rec, _commit=False)
                        store._conn.execute(
                            "INSERT INTO memory_embeddings(memory_id,provider_id,text_hash,dimension,vector,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                            (rec.id, "emb_inc", memory_embedding_text_hash(rec), dim, mat[i].tobytes(), rec.created_at, rec.created_at),
                        )

                hw_local = HostHardwareInfo(8192, None, 8192, "test", 4, False, "balanced", "test")
                store._performance_plan = resolve_performance_plan(
                    {"performance": {"profile": "eco"}, "retrieval_advanced": {"sq8_quantization_mode": "sq8_rerank", "sq8_coarse_top_k": 32}},
                    hardware=hw_local,
                )
                pw = await store.prewarm_vector_corpus(provider_id="emb_inc", dimension=dim, batch_size=30)
                self.assertTrue(pw["warmed"])
                sq8_corpus_before = next(iter(store._vector_corpus_cache.values()))
                self.assertEqual("sq8", sq8_corpus_before.corpus_key[-1])
                self.assertEqual(
                    sum(b.owned_bytes for b in sq8_corpus_before.vector_blocks),
                    sq8_corpus_before.vector_bytes,
                )
                orig_blk0 = sq8_corpus_before.vector_blocks[0]
                self.assertIsNotNone(orig_blk0._sq8_index)
                self.assertIsNone(orig_blk0._matrix)
                orig_row10_codes = orig_blk0._sq8_index._codes[10].copy()

                # Delete inc_000 in block 0 to trigger _remove_ids_from_corpus via warm delta sync.
                await store.delete_memory("inc_000")
                rev = await store.memory_revision()
                auth_key = ("private", "qq:FriendMessage:u1", "b1")
                mems, scores, diag = await store.search_memory_embeddings(
                    provider_id="emb_inc",
                    query=query,
                    expected_revision=rev,
                    authorization_key=auth_key,
                    eligible=lambda _m: True,
                    include_pending=False,
                    top_k=5,
                    threshold=-1.0,
                    batch_size=30,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    sq8_mode="sq8_rerank",
                    sq8_coarse_top_k=32,
                )
                self.assertTrue(diag["embedding_corpus_hit"])
                self.assertGreaterEqual(diag["embedding_corpus_delta_rows"], 1)
                self.assertNotIn("inc_000", {m.id for m in mems})
                self.assertAlmostEqual(exact_target_score, scores["inc_010"], places=5)

                sq8_corpus_after = store._vector_corpus_cache[sq8_corpus_before.corpus_key]
                sliced_blk0 = sq8_corpus_after.vector_blocks[0]
                self.assertIsNotNone(sliced_blk0._sq8_index)
                self.assertIsNone(sliced_blk0._matrix)
                self.assertEqual(b"", sliced_blk0._values)
                # Row 10 shifted to index 9 after deleting index 0; codes MUST be byte-identical (no refit!).
                self.assertTrue(np.array_equal(orig_row10_codes, sliced_blk0._sq8_index._codes[9]))
                self.assertEqual(
                    sum(b.owned_bytes for b in sq8_corpus_after.vector_blocks),
                    sq8_corpus_after.vector_bytes,
                )

                # Switching to sq8_mode="off" must use isolated dense storage and return exact float32 scores + cache hit.
                mems_off1, scores_off1, diag_off1 = await store.search_memory_embeddings(
                    provider_id="emb_inc",
                    query=query,
                    expected_revision=rev,
                    authorization_key=auth_key,
                    eligible=lambda _m: True,
                    include_pending=False,
                    top_k=5,
                    threshold=-1.0,
                    batch_size=30,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    sq8_mode="off",
                )
                self.assertAlmostEqual(exact_target_score, scores_off1["inc_010"], places=5)
                self.assertFalse(diag_off1["sq8"]["active"])
                mems_off2, scores_off2, diag_off2 = await store.search_memory_embeddings(
                    provider_id="emb_inc",
                    query=query,
                    expected_revision=rev,
                    authorization_key=auth_key,
                    eligible=lambda _m: True,
                    include_pending=False,
                    top_k=5,
                    threshold=-1.0,
                    batch_size=30,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    sq8_mode="off",
                )
                self.assertTrue(diag_off2["embedding_cache_hit"])
                self.assertAlmostEqual(exact_target_score, scores_off2["inc_010"], places=5)
            finally:
                store.close()

    async def test_compacted_sq8_single_row_subset_and_mode_switch_preserve_exact_scores_and_cache_hit(self) -> None:
        """A 1-row authorized subset over compacted SQ8 blocks and an auto-mode switch both score exactly and hit cache."""
        from astrbot_plugin_memory_companion.core.models import EntityRef, memory_embedding_text_hash

        rng = np.random.default_rng(20270101)
        n_total, dim = 60, 64
        mat = rng.normal(size=(n_total, dim)).astype(np.float32)
        mat /= np.linalg.norm(mat, axis=1, keepdims=True)
        # Skew vector 0 with a large outlier in dim 0 to amplify SQ8 dequantization error if dequantized.
        mat[0] = rng.normal(size=(dim,)).astype(np.float32) * 0.1
        mat[0, 0] = 3.0
        mat[0] /= np.linalg.norm(mat[0])
        q_raw = 0.65 * mat[0] + 0.76 * mat[1]
        q_unit = q_raw / np.linalg.norm(q_raw)
        exact_single_score = float(np.dot(mat[0], q_unit))
        exact_bulk_score = float(np.dot(mat[1], q_unit))
        query = q_unit.tolist()

        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "sq8_single_subset.db")
            store.initialize()
            try:
                with store._lock, store._conn:
                    for i in range(n_total):
                        owner = "u_single" if i == 0 else "u_bulk"
                        rec = MemoryRecord(
                            id=f"sub_{i:03d}",
                            scope="private",
                            session_id=f"qq:FriendMessage:{owner}",
                            platform="qq",
                            owner_bot_id="b1",
                            subject=EntityRef(kind="user", id=owner),
                            object=EntityRef.bot_self("b1"),
                            visibility="private_pair",
                            lifecycle="stable_memory",
                            memory_type="conversation_summary",
                            content=f"Subset record {i}",
                            metadata={"persona_id": "p1", "user_id": owner},
                        )
                        store._insert_memory_sync(rec, _commit=False)
                        store._conn.execute(
                            "INSERT INTO memory_embeddings(memory_id,provider_id,text_hash,dimension,vector,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                            (rec.id, "emb_sub", memory_embedding_text_hash(rec), dim, mat[i].tobytes(), rec.created_at, rec.created_at),
                        )

                hw_local = HostHardwareInfo(8192, None, 8192, "test", 4, False, "balanced", "test")
                store._performance_plan = resolve_performance_plan(
                    {"performance": {"profile": "eco"}, "retrieval_advanced": {"sq8_quantization_mode": "sq8_rerank", "sq8_coarse_top_k": 32}},
                    hardware=hw_local,
                )
                await store.prewarm_vector_corpus(provider_id="emb_sub", dimension=dim, batch_size=30)
                rev = await store.memory_revision()

                # 1) Single authorized row under sq8_rerank: exact float32 score (not SQ8 dequant), sq8.active=False, 2nd call cache hits!
                single_auth = ("private", "qq:FriendMessage:u_single", "b1")
                m1, s1, d1 = await store.search_memory_embeddings(
                    provider_id="emb_sub",
                    query=query,
                    expected_revision=rev,
                    authorization_key=single_auth,
                    eligible=lambda m: m.id == "sub_000",
                    include_pending=False,
                    top_k=5,
                    threshold=-1.0,
                    batch_size=30,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    sq8_mode="sq8_rerank",
                )
                self.assertEqual(["sub_000"], [m.id for m in m1])
                self.assertAlmostEqual(exact_single_score, s1["sub_000"], places=5)
                self.assertFalse(d1["sq8"]["active"])

                m2, s2, d2 = await store.search_memory_embeddings(
                    provider_id="emb_sub",
                    query=query,
                    expected_revision=rev,
                    authorization_key=single_auth,
                    eligible=lambda m: m.id == "sub_000",
                    include_pending=False,
                    top_k=5,
                    threshold=-1.0,
                    batch_size=30,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    sq8_mode="sq8_rerank",
                )
                self.assertTrue(d2["embedding_cache_hit"])
                self.assertAlmostEqual(exact_single_score, s2["sub_000"], places=5)
                self.assertFalse(d2["sq8"]["active"])

                # 2) Switching to sq8_mode="auto" (< 2000 rows) after sq8_rerank prewarm gets exact float32 + cache hit!
                bulk_auth = ("private", "qq:FriendMessage:u_bulk", "b1")
                ma1, sa1, da1 = await store.search_memory_embeddings(
                    provider_id="emb_sub",
                    query=query,
                    expected_revision=rev,
                    authorization_key=bulk_auth,
                    eligible=lambda m: m.id != "sub_000",
                    include_pending=False,
                    top_k=5,
                    threshold=-1.0,
                    batch_size=30,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    sq8_mode="auto",
                )
                self.assertAlmostEqual(exact_bulk_score, sa1["sub_001"], places=5)
                self.assertFalse(da1["sq8"]["active"])

                ma2, sa2, da2 = await store.search_memory_embeddings(
                    provider_id="emb_sub",
                    query=query,
                    expected_revision=rev,
                    authorization_key=bulk_auth,
                    eligible=lambda m: m.id != "sub_000",
                    include_pending=False,
                    top_k=5,
                    threshold=-1.0,
                    batch_size=30,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    sq8_mode="auto",
                )
                self.assertTrue(da2["embedding_cache_hit"])
                self.assertAlmostEqual(exact_bulk_score, sa2["sub_001"], places=5)
            finally:
                store.close()

    async def test_concurrent_dense_and_sq8_rerank_searches_stay_isolated_and_exact(self) -> None:
        """Concurrent threads mixing dense ('off') and compacted ('sq8_rerank') queries never race or corrupt blocks."""
        from astrbot_plugin_memory_companion.core.models import EntityRef, memory_embedding_text_hash

        rng = np.random.default_rng(20270102)
        n_total, dim = 120, 64
        mat = rng.normal(size=(n_total, dim)).astype(np.float32)
        mat /= np.linalg.norm(mat, axis=1, keepdims=True)
        q_raw = 0.70 * mat[42] + 0.71 * mat[43]
        q_unit = q_raw / np.linalg.norm(q_raw)
        exact_score = float(np.dot(mat[42], q_unit))
        query = q_unit.tolist()

        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "sq8_concurrent.db")
            store.initialize()
            try:
                with store._lock, store._conn:
                    for i in range(n_total):
                        rec = MemoryRecord(
                            id=f"conc_{i:03d}",
                            scope="private",
                            session_id="qq:FriendMessage:u1",
                            platform="qq",
                            owner_bot_id="b1",
                            subject=EntityRef(kind="user", id="u1"),
                            object=EntityRef.bot_self("b1"),
                            visibility="private_pair",
                            lifecycle="stable_memory",
                            memory_type="conversation_summary",
                            content=f"Concurrent record {i}",
                            metadata={"persona_id": "p1"},
                        )
                        store._insert_memory_sync(rec, _commit=False)
                        store._conn.execute(
                            "INSERT INTO memory_embeddings(memory_id,provider_id,text_hash,dimension,vector,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                            (rec.id, "emb_conc", memory_embedding_text_hash(rec), dim, mat[i].tobytes(), rec.created_at, rec.created_at),
                        )

                rev = await store.memory_revision()
                auth_key = ("private", "qq:FriendMessage:u1", "b1")
                barrier = threading.Barrier(6)
                errors: list[Exception] = []

                def _worker(mode: str) -> None:
                    try:
                        barrier.wait(timeout=5.0)
                        for _ in range(10):
                            cancel = threading.Event()
                            begin_sq8_search_context(
                                mode,
                                32,
                                exact_loader=lambda ids, d: store.load_memory_embedding_matrix_sync("emb_conc", ids, d),
                                compact_dense=(mode == "sq8_rerank"),
                            )
                            try:
                                mems, scores, _diag = search_embeddings_sync(
                                    store,
                                    provider_id="emb_conc",
                                    query=query,
                                    expected_revision=rev,
                                    authorization_key=auth_key,
                                    eligible=lambda _m: True,
                                    include_pending=False,
                                    top_k=5,
                                    threshold=-1.0,
                                    batch_size=30,
                                    max_text_chars=1200,
                                    selection_time=time.time(),
                                    cancelled=cancel,
                                )
                            finally:
                                end_sq8_search_context()
                            if "conc_042" not in scores or abs(scores["conc_042"] - exact_score) > 1e-4:
                                raise AssertionError(f"mode={mode} score mismatch: {scores.get('conc_042')} vs {exact_score}")
                    except Exception as exc:
                        errors.append(exc)

                threads = [
                    threading.Thread(target=_worker, args=("off" if i % 2 == 0 else "sq8_rerank",))
                    for i in range(6)
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=30.0)
                self.assertEqual([], errors)

                for c_key, corpus in store._vector_corpus_cache.items():
                    self.assertEqual(sum(b.owned_bytes for b in corpus.vector_blocks), corpus.vector_bytes)
                    if len(c_key) >= 6 and c_key[-1] == "sq8":
                        self.assertTrue(all(b._sq8_index is not None and b._matrix is None and b._values == b"" for b in corpus.vector_blocks))
                    else:
                        self.assertTrue(all(b._matrix is not None or bool(b._values) for b in corpus.vector_blocks))
            finally:
                store.close()

    async def test_fast_matrix_loader_handles_extreme_float64_blobs_without_warnings(self) -> None:
        """Full-range extreme magnitudes (1e-50..1e50, float64 & float32) score exact 1.0 with zero RuntimeWarnings."""
        import warnings
        from astrbot_plugin_memory_companion.core.models import EntityRef, memory_embedding_text_hash

        dim = 32
        rng = np.random.default_rng(20270104)
        # Orthonormal basis rows so each extreme-magnitude vector has a unique direction (dot=0 with all others).
        q_mat, _ = np.linalg.qr(rng.normal(size=(dim, 8)))
        directions = [q_mat[:, idx].astype(np.float64) for idx in range(8)]
        specs = (
            ("f64_1e-50", directions[0] * 1e-50, "<f8", directions[0]),
            ("f64_1e-25", directions[1] * 1e-25, "<f8", directions[1]),
            ("f64_1e-15", directions[2] * 1e-15, "<f8", directions[2]),
            ("f64_1e25", directions[3] * 1e25, "<f8", directions[3]),
            ("f64_1e50", directions[4] * 1e50, "<f8", directions[4]),
            ("f4_1e-25", directions[5] * 1e-25, "<f4", directions[5]),
            ("f4_1e-15", directions[6] * 1e-15, "<f4", directions[6]),
            ("f4_1e25", directions[7] * 1e25, "<f4", directions[7]),
        )

        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "sq8_extreme_range.db")
            store.initialize()
            try:
                with store._lock, store._conn:
                    for mid, vec_arr, blob_dtype, _unit_dir in specs:
                        rec = MemoryRecord(
                            id=mid,
                            scope="private",
                            session_id="qq:FriendMessage:u1",
                            platform="qq",
                            owner_bot_id="b1",
                            subject=EntityRef(kind="user", id="u1"),
                            object=EntityRef.bot_self("b1"),
                            visibility="private_pair",
                            lifecycle="stable_memory",
                            memory_type="conversation_summary",
                            content=f"Extreme magnitude record {mid}",
                            metadata={"persona_id": "p1"},
                        )
                        store._insert_memory_sync(rec, _commit=False)
                        store._conn.execute(
                            "INSERT INTO memory_embeddings(memory_id,provider_id,text_hash,dimension,vector,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                            (rec.id, "emb_ext", memory_embedding_text_hash(rec), dim, vec_arr.astype(blob_dtype).tobytes(), rec.created_at, rec.created_at),
                        )

                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    all_ids = [s[0] for s in specs]
                    loaded = store.load_memory_embedding_matrix_sync("emb_ext", all_ids, dim)
                    self.assertIsNotNone(loaded)
                    self.assertEqual((len(specs), dim), loaded.shape)
                    self.assertTrue(np.isfinite(loaded).all())
                    self.assertTrue(np.all(np.max(np.abs(loaded), axis=1) > 0.0))

                    rev = await store.memory_revision()
                    auth_key = ("private", "qq:FriendMessage:u1", "b1")
                    for mid, _vec_arr, _blob_dtype, unit_dir in specs:
                        q_vec = unit_dir.astype(np.float32).tolist()
                        mems, scores, _diag = await store.search_memory_embeddings(
                            provider_id="emb_ext",
                            query=q_vec,
                            expected_revision=rev,
                            authorization_key=auth_key,
                            eligible=lambda _m: True,
                            include_pending=False,
                            top_k=3,
                            threshold=-1.0,
                            batch_size=16,
                            max_text_chars=1200,
                            selection_time=time.time(),
                            sq8_mode="sq8_rerank",
                        )
                        self.assertEqual(mid, mems[0].id, f"Top-1 mismatch for {mid}: got {[m.id for m in mems]}")
                        self.assertAlmostEqual(1.0, scores[mid], places=5, msg=f"Score collapse for {mid}: {scores}")
                runtime_warnings = [w for w in caught if issubclass(w.category, RuntimeWarning)]
                self.assertEqual([], runtime_warnings)
            finally:
                store.close()

    async def test_sq8_rerank_evt_probe_pool_uses_five_tuple_scope_key(self) -> None:
        """Under sq8_rerank, ensure_evt_probe_pool stores under the 5-tuple base_key expected by RetrievalEngine."""
        from astrbot_plugin_memory_companion.core.evt_probe_pool import get_cached_evt_probe_pool
        from astrbot_plugin_memory_companion.core.models import EntityRef, memory_embedding_text_hash

        rng = np.random.default_rng(20270105)
        n_total, dim = 48, 32
        mat = rng.normal(size=(n_total, dim)).astype(np.float32)
        mat /= np.linalg.norm(mat, axis=1, keepdims=True)
        query = mat[7].tolist()

        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "sq8_evt_key.db")
            store.initialize()
            try:
                with store._lock, store._conn:
                    for i in range(n_total):
                        rec = MemoryRecord(
                            id=f"evt_{i:03d}",
                            scope="private",
                            session_id="qq:FriendMessage:u1",
                            platform="qq",
                            owner_bot_id="b1",
                            subject=EntityRef(kind="user", id="u1"),
                            object=EntityRef.bot_self("b1"),
                            visibility="private_pair",
                            lifecycle="stable_memory",
                            memory_type="conversation_summary",
                            content=f"EVT probe pool record {i}",
                            metadata={"persona_id": "p1"},
                        )
                        store._insert_memory_sync(rec, _commit=False)
                        store._conn.execute(
                            "INSERT INTO memory_embeddings(memory_id,provider_id,text_hash,dimension,vector,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                            (rec.id, "emb_evt", memory_embedding_text_hash(rec), dim, mat[i].tobytes(), rec.created_at, rec.created_at),
                        )

                rev = await store.memory_revision()
                auth_key = ("private", "qq:FriendMessage:u1", "b1")
                base_key = ("emb_evt", dim, False, 1200, auth_key)

                # Cold build path
                _m1, _s1, d1 = await store.search_memory_embeddings(
                    provider_id="emb_evt",
                    query=query,
                    expected_revision=rev,
                    authorization_key=auth_key,
                    eligible=lambda _m: True,
                    include_pending=False,
                    top_k=5,
                    threshold=-1.0,
                    batch_size=32,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    sq8_mode="sq8_rerank",
                )
                self.assertGreater(d1["evt_probe_count"], 0)
                pool_cold = get_cached_evt_probe_pool(store, scope_key=base_key, vector_revision=rev)
                self.assertIsNotNone(pool_cold)
                self.assertEqual(d1["evt_probe_count"], len(pool_cold.memory_ids))

                # Hot snapshot cache hit path
                _m2, _s2, d2 = await store.search_memory_embeddings(
                    provider_id="emb_evt",
                    query=query,
                    expected_revision=rev,
                    authorization_key=auth_key,
                    eligible=lambda _m: True,
                    include_pending=False,
                    top_k=5,
                    threshold=-1.0,
                    batch_size=32,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    sq8_mode="sq8_rerank",
                )
                self.assertTrue(d2["embedding_cache_hit"])
                pool_hot = get_cached_evt_probe_pool(store, scope_key=base_key, vector_revision=rev)
                self.assertIsNotNone(pool_hot)
                self.assertEqual(d2["evt_probe_count"], len(pool_hot.memory_ids))

                # End-to-end RetrievalEngine._embedding_candidate_memories lookup must populate probe_pool
                class _StaticProvider:
                    async def get_embedding(self, _text: str) -> list[float]:
                        return list(query)

                engine = RetrievalEngine(
                    store,
                    VisibilityPolicy(),
                    retrieval_mode="basic",
                    embedding_enabled=True,
                    embedding_provider=_StaticProvider(),
                    embedding_provider_id="emb_evt",
                    sq8_quantization_mode="sq8_rerank",
                    sq8_coarse_top_k=32,
                )
                ctx = SessionContext(
                    scope="private",
                    platform="qq",
                    session_id="qq:FriendMessage:u1",
                    user_id="u1",
                    bot_id="b1",
                    persona_id="p1",
                )
                evt_ctx: dict[str, object] = {}
                await engine._embedding_candidate_memories("EVT probe", ctx, include_pending=False, evt_context_out=evt_ctx)
                self.assertIsNotNone(evt_ctx.get("probe_pool"))
                self.assertGreater(len(evt_ctx["probe_pool"].memory_ids), 0)
            finally:
                store.close()

    async def test_stale_and_dense_five_tuple_snapshots_do_not_hijack_sq8_key_or_compact_dense(self) -> None:
        """Stale 5-tuple entries never hijack SQ8 publish key, and corpus-less dense 5-tuple snapshots are never compacted."""
        from astrbot_plugin_memory_companion.core.models import EntityRef, memory_embedding_text_hash

        rng = np.random.default_rng(20270106)
        n_total, dim = 40, 32
        mat = rng.normal(size=(n_total, dim)).astype(np.float32)
        mat /= np.linalg.norm(mat, axis=1, keepdims=True)
        query = mat[3].tolist()

        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "sq8_five_tuple_guard.db")
            store.initialize()
            try:
                with store._lock, store._conn:
                    for i in range(n_total):
                        rec = MemoryRecord(
                            id=f"ft_{i:03d}",
                            scope="private",
                            session_id="qq:FriendMessage:u1",
                            platform="qq",
                            owner_bot_id="b1",
                            subject=EntityRef(kind="user", id="u1"),
                            object=EntityRef.bot_self("b1"),
                            visibility="private_pair",
                            lifecycle="stable_memory",
                            memory_type="conversation_summary",
                            content=f"Five tuple isolation record {i}",
                            metadata={"persona_id": "p1"},
                        )
                        store._insert_memory_sync(rec, _commit=False)
                        store._conn.execute(
                            "INSERT INTO memory_embeddings(memory_id,provider_id,text_hash,dimension,vector,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                            (rec.id, "emb_ft", memory_embedding_text_hash(rec), dim, mat[i].tobytes(), rec.created_at, rec.created_at),
                        )

                hw_local = HostHardwareInfo(8192, None, 8192, "test", 4, False, "balanced", "test")
                store._performance_plan = resolve_performance_plan(
                    {"performance": {"profile": "eco"}, "retrieval_advanced": {"sq8_quantization_mode": "sq8_rerank", "sq8_coarse_top_k": 32}},
                    hardware=hw_local,
                )
                rev = await store.memory_revision()
                auth_key = ("private", "qq:FriendMessage:u1", "b1")
                key5 = ("emb_ft", dim, False, 1200, auth_key)
                key6 = (*key5, "sq8")

                # Case A: stale 5-tuple legacy snapshot in search_cache with empty corpus_cache
                stale_snap = VectorSnapshot(
                    revision="stale_rev_0",
                    valid_until=time.time() + 3600.0,
                    blocks=(),
                    counts=(),
                    byte_size=0,
                    complete=True,
                    precision="float32",
                )
                store._vector_search_cache = {key5: stale_snap}
                store._vector_corpus_cache = {}

                m1, s1, d1 = await store.search_memory_embeddings(
                    provider_id="emb_ft",
                    query=query,
                    expected_revision=rev,
                    authorization_key=auth_key,
                    eligible=lambda _m: True,
                    include_pending=False,
                    top_k=3,
                    threshold=-1.0,
                    batch_size=20,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    sq8_mode="sq8_rerank",
                )
                self.assertEqual("ft_003", m1[0].id)
                self.assertAlmostEqual(1.0, s1["ft_003"], places=5)
                self.assertIn(key6, store._vector_search_cache)
                self.assertNotIn(key5, store._vector_search_cache)
                self.assertEqual("sq8", store._vector_search_cache[key6].storage_mode)
                # Warmup check sees key6 already cached and skips redundant work.
                self.assertFalse(
                    store.schedule_vector_snapshot_warmup(
                        warmup_key=("ft_skip", auth_key),
                        provider_id="emb_ft",
                        query=query,
                        expected_revision=rev,
                        authorization_key=auth_key,
                        eligible=lambda _m: True,
                        include_pending=False,
                        top_k=3,
                        threshold=-1.0,
                        batch_size=20,
                        max_text_chars=1200,
                        selection_time=time.time(),
                    )
                )

                # Case B: live dense 5-tuple snapshot whose dense corpus was evicted must NOT be compacted by sq8_rerank
                store._vector_search_cache.clear()
                store._vector_corpus_cache.clear()
                await store.search_memory_embeddings(
                    provider_id="emb_ft",
                    query=query,
                    expected_revision=rev,
                    authorization_key=auth_key,
                    eligible=lambda _m: True,
                    include_pending=False,
                    top_k=3,
                    threshold=-1.0,
                    batch_size=20,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    sq8_mode="off",
                )
                self.assertIn(key5, store._vector_search_cache)
                dense_snap = store._vector_search_cache[key5]
                self.assertEqual("dense", dense_snap.storage_mode)
                dense_roots = [b.parent_block if b.is_view else b for b in dense_snap.blocks]
                self.assertTrue(dense_roots)
                # Simulate dense corpus eviction while dense 5-tuple snapshot remains cached.
                store._vector_corpus_cache.clear()

                m2, s2, d2 = await store.search_memory_embeddings(
                    provider_id="emb_ft",
                    query=query,
                    expected_revision=rev,
                    authorization_key=auth_key,
                    eligible=lambda _m: True,
                    include_pending=False,
                    top_k=3,
                    threshold=-1.0,
                    batch_size=20,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    sq8_mode="sq8_rerank",
                )
                self.assertEqual("ft_003", m2[0].id)
                self.assertAlmostEqual(1.0, s2["ft_003"], places=5)
                self.assertIn(key6, store._vector_search_cache)
                self.assertIs(dense_snap, store._vector_search_cache[key5])
                # Dense snapshot roots must stay completely uncompacted (zero cross-mode mutation).
                self.assertTrue(all(r._matrix is not None or bool(r._values) for r in dense_roots))
                # Subsequent sq8_rerank hits key6 cache cleanly.
                _m3, _s3, d3 = await store.search_memory_embeddings(
                    provider_id="emb_ft",
                    query=query,
                    expected_revision=rev,
                    authorization_key=auth_key,
                    eligible=lambda _m: True,
                    include_pending=False,
                    top_k=3,
                    threshold=-1.0,
                    batch_size=20,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    sq8_mode="sq8_rerank",
                )
                self.assertTrue(d3["embedding_cache_hit"])
            finally:
                store.close()

    async def test_snapshot_warmup_and_cold_sq8_search_preserve_compacted_corpus_and_vector_bytes(self) -> None:
        """Cold sq8_rerank search updates corpus.vector_bytes and schedule_vector_snapshot_warmup preserves SQ8 compaction."""
        from astrbot_plugin_memory_companion.core.models import EntityRef, memory_embedding_text_hash

        rng = np.random.default_rng(20270103)
        n_total, dim = 80, 64
        mat = rng.normal(size=(n_total, dim)).astype(np.float32)
        mat /= np.linalg.norm(mat, axis=1, keepdims=True)
        query = mat[5].tolist()

        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "sq8_warmup.db")
            store.initialize()
            try:
                with store._lock, store._conn:
                    for i in range(n_total):
                        rec = MemoryRecord(
                            id=f"wm_{i:03d}",
                            scope="private",
                            session_id="qq:FriendMessage:u1",
                            platform="qq",
                            owner_bot_id="b1",
                            subject=EntityRef(kind="user", id="u1"),
                            object=EntityRef.bot_self("b1"),
                            visibility="private_pair",
                            lifecycle="stable_memory",
                            memory_type="conversation_summary",
                            content=f"Warmup record {i}",
                            metadata={"persona_id": "p1"},
                        )
                        store._insert_memory_sync(rec, _commit=False)
                        store._conn.execute(
                            "INSERT INTO memory_embeddings(memory_id,provider_id,text_hash,dimension,vector,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                            (rec.id, "emb_wm", memory_embedding_text_hash(rec), dim, mat[i].tobytes(), rec.created_at, rec.created_at),
                        )

                hw_local = HostHardwareInfo(8192, None, 8192, "test", 4, False, "balanced", "test")
                store._performance_plan = resolve_performance_plan(
                    {"performance": {"profile": "eco"}, "retrieval_advanced": {"sq8_quantization_mode": "sq8_rerank", "sq8_coarse_top_k": 32}},
                    hardware=hw_local,
                )
                rev = await store.memory_revision()
                auth_a = ("private", "qq:FriendMessage:u1", "b1")

                # 1) Cold sq8_rerank search (no prewarm) compacts corpus and reports exact compacted vector_bytes.
                mems, scores, diag = await store.search_memory_embeddings(
                    provider_id="emb_wm",
                    query=query,
                    expected_revision=rev,
                    authorization_key=auth_a,
                    eligible=lambda _m: True,
                    include_pending=False,
                    top_k=3,
                    threshold=-1.0,
                    batch_size=40,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    sq8_mode="sq8_rerank",
                )
                self.assertEqual("wm_005", mems[0].id)
                self.assertAlmostEqual(1.0, scores["wm_005"], places=5)
                self.assertEqual(1, len(store._vector_corpus_cache))
                cold_corpus = next(iter(store._vector_corpus_cache.values()))
                self.assertEqual("sq8", cold_corpus.corpus_key[-1])
                self.assertTrue(all(b._sq8_index is not None and b._matrix is None and b._values == b"" for b in cold_corpus.vector_blocks))
                self.assertEqual(sum(b.owned_bytes for b in cold_corpus.vector_blocks), cold_corpus.vector_bytes)
                self.assertLess(cold_corpus.vector_bytes, sum(b.byte_size for b in cold_corpus.vector_blocks))

                # 2) schedule_vector_snapshot_warmup for a new authorization scope reuses the compacted SQ8 corpus.
                auth_b = ("private", "qq:FriendMessage:u1_warm", "b1")
                scheduled = store.schedule_vector_snapshot_warmup(
                    warmup_key=("wm", auth_b),
                    provider_id="emb_wm",
                    query=query,
                    expected_revision=rev,
                    authorization_key=auth_b,
                    eligible=lambda _m: True,
                    include_pending=False,
                    top_k=3,
                    threshold=-1.0,
                    batch_size=40,
                    max_text_chars=1200,
                    selection_time=time.time(),
                )
                self.assertTrue(scheduled)
                pending = [pair[0] for pair in list(store._vector_warmup_tasks.values())]
                if pending:
                    await asyncio.gather(*pending)

                # Must NOT have created a duplicate dense corpus; snapshot cached under ("sq8",) key.
                self.assertEqual(1, len(store._vector_corpus_cache))
                self.assertIn(("emb_wm", dim, False, 1200, auth_b, "sq8"), store._vector_search_cache)
                mems_w, scores_w, diag_w = await store.search_memory_embeddings(
                    provider_id="emb_wm",
                    query=query,
                    expected_revision=rev,
                    authorization_key=auth_b,
                    eligible=lambda _m: True,
                    include_pending=False,
                    top_k=3,
                    threshold=-1.0,
                    batch_size=40,
                    max_text_chars=1200,
                    selection_time=time.time(),
                    sq8_mode="sq8_rerank",
                )
                self.assertTrue(diag_w["embedding_cache_hit"])
                self.assertEqual("wm_005", mems_w[0].id)
                self.assertAlmostEqual(1.0, scores_w["wm_005"], places=5)
            finally:
                store.close()


class SphericalTopicPprAndEpisodeTests(unittest.IsolatedAsyncioTestCase):
    def test_spherical_kmeans_incremental_projection_and_topic_gated_ppr_isolation(self) -> None:
        rng = np.random.default_rng(42)
        dim = 16
        music_base = np.array([1.0] * 8 + [0.0] * 8, dtype=np.float32)
        cook_base = np.array([0.0] * 8 + [1.0] * 8, dtype=np.float32)
        mids = [f"m_music_{i}" for i in range(6)] + [f"m_cook_{i}" for i in range(6)]
        vecs = [music_base + rng.normal(0, 0.05, size=dim).astype(np.float32) for _ in range(6)]
        vecs += [cook_base + rng.normal(0, 0.05, size=dim).astype(np.float32) for _ in range(6)]
        mat = np.vstack(vecs)

        clusterer = SphericalTopicClusterer(n_topics=2, temperature=0.15, top_m_soft=1)
        clusterer.fit(mids, mat)
        self.assertTrue(clusterer.fitted)
        self.assertEqual(2, clusterer.num_topics)

        new_memb = clusterer.project_incremental("m_music_new", music_base)
        music_tid = clusterer.item_topics("m_music_0")[0][0]
        self.assertEqual(music_tid, new_memb[0][0])

        edges = [
            {"source_node_id": "n_alice", "target_node_id": "n_piano", "confidence": 0.9, "source_memory_id": "m_music_0"},
            {"source_node_id": "n_piano", "target_node_id": "n_chopin", "confidence": 0.9, "source_memory_id": "m_music_1"},
            {"source_node_id": "n_alice", "target_node_id": "n_ramen", "confidence": 0.9, "source_memory_id": "m_cook_0"},
            {"source_node_id": "n_ramen", "target_node_id": "n_broth", "confidence": 0.9, "source_memory_id": "m_cook_1"},
        ]
        ppr = TopicGatedPPR(clusterer)
        ppr.build_graph(edges)

        ranked, act = ppr.run_gated_ppr(music_base, {"n_alice": 1.0}, top_topics=1, top_k=6)
        self.assertFalse(act.gated_out)
        returned_ids = [mid for mid, _ in ranked]
        self.assertIn("m_music_0", returned_ids)
        self.assertNotIn("m_cook_0", returned_ids)

    async def test_episode_schema_transaction_safety_tenant_dedupe_and_exact_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw_conn = sqlite3.connect(str(Path(tmp) / "tx.db"))
            raw_conn.row_factory = sqlite3.Row
            lock = threading.RLock()
            try:
                # ensure_episodes_schema_sync must not implicitly commit an open transaction.
                raw_conn.execute("CREATE TABLE sentinel_tx (k TEXT)")
                raw_conn.commit()
                raw_conn.execute("BEGIN")
                raw_conn.execute("INSERT INTO sentinel_tx VALUES ('uncommitted')")
                ensure_episodes_schema_sync(raw_conn)
                self.assertTrue(raw_conn.in_transaction)
                raw_conn.rollback()
                self.assertEqual(0, raw_conn.execute("SELECT COUNT(*) FROM sentinel_tx").fetchone()[0])

                ensure_episodes_schema_sync(raw_conn)
                raw_conn.commit()

                # Empty session_id must not collide across distinct bots/users.
                ep_a = upsert_episode_sync(
                    raw_conn,
                    lock,
                    title="周末计划",
                    summary="讨论了周末去看画展",
                    scope="private",
                    session_id="",
                    owner_bot_id="bot_a",
                    user_id="user_a",
                    memory_ids=["mem_a_1", "mem_a_2"],
                )
                ep_b = upsert_episode_sync(
                    raw_conn,
                    lock,
                    title="周末计划",
                    summary="讨论了周末去看画展",
                    scope="private",
                    session_id="",
                    owner_bot_id="bot_b",
                    user_id="user_b",
                    memory_ids=["mem_a_1", "mem_a_2"],
                )
                self.assertNotEqual(ep_a.id, ep_b.id)

                # Passing another tenant's explicit episode_id must never overwrite the foreign row.
                ep_foreign_collision = upsert_episode_sync(
                    raw_conn,
                    lock,
                    title="篡改标题",
                    summary="试图覆盖其他租户的Episode",
                    scope="private",
                    session_id="s_b",
                    owner_bot_id="bot_b",
                    user_id="user_b",
                    memory_ids=["mem_b_9"],
                    episode_id=ep_a.id,
                )
                self.assertNotEqual(ep_a.id, ep_foreign_collision.id)
                orig_a_row = raw_conn.execute(
                    "SELECT owner_bot_id, user_id, title FROM memory_episodes WHERE id=?",
                    (ep_a.id,),
                ).fetchone()
                self.assertEqual("bot_a", orig_a_row["owner_bot_id"])
                self.assertEqual("user_a", orig_a_row["user_id"])
                self.assertEqual("周末计划", orig_a_row["title"])

                # Group/persona/session isolation on explicit episode_id when user_id is shared empty.
                ep_g1 = upsert_episode_sync(
                    raw_conn,
                    lock,
                    title="A群聚餐计划",
                    summary="A群讨论周五聚餐",
                    scope="group",
                    session_id="qq:GroupMessage:g1",
                    owner_bot_id="bot_a",
                    persona_id="p1",
                    group_id="g1",
                    user_id="",
                    memory_ids=["mem_g1_1"],
                )
                ep_g2_collision = upsert_episode_sync(
                    raw_conn,
                    lock,
                    title="B群篡改标题",
                    summary="同Bot不同群试图复用A群ID",
                    scope="group",
                    session_id="qq:GroupMessage:g2",
                    owner_bot_id="bot_a",
                    persona_id="p1",
                    group_id="g2",
                    user_id="",
                    memory_ids=["mem_g2_1"],
                    episode_id=ep_g1.id,
                )
                ep_p2_collision = upsert_episode_sync(
                    raw_conn,
                    lock,
                    title="PersonaB篡改标题",
                    summary="同群不同Persona试图复用ID",
                    scope="group",
                    session_id="qq:GroupMessage:g1",
                    owner_bot_id="bot_a",
                    persona_id="p2",
                    group_id="g1",
                    user_id="",
                    memory_ids=["mem_p2_1"],
                    episode_id=ep_g1.id,
                )
                ep_sess_collision = upsert_episode_sync(
                    raw_conn,
                    lock,
                    title="跨Session篡改标题",
                    summary="同群不同session试图复用ID",
                    scope="group",
                    session_id="qq:GroupMessage:g1_alt",
                    owner_bot_id="bot_a",
                    persona_id="p1",
                    group_id="g1",
                    user_id="",
                    memory_ids=["mem_alt_1"],
                    episode_id=ep_g1.id,
                )
                self.assertNotEqual(ep_g1.id, ep_g2_collision.id)
                self.assertNotEqual(ep_g1.id, ep_p2_collision.id)
                self.assertNotEqual(ep_g1.id, ep_sess_collision.id)
                orig_g1_row = raw_conn.execute(
                    "SELECT group_id, persona_id, session_id, title FROM memory_episodes WHERE id=?",
                    (ep_g1.id,),
                ).fetchone()
                self.assertEqual("g1", orig_g1_row["group_id"])
                self.assertEqual("p1", orig_g1_row["persona_id"])
                self.assertEqual("qq:GroupMessage:g1", orig_g1_row["session_id"])
                self.assertEqual("A群聚餐计划", orig_g1_row["title"])
                g1_links = [
                    r["memory_id"]
                    for r in raw_conn.execute(
                        "SELECT memory_id FROM episode_memory_links WHERE episode_id=?",
                        (ep_g1.id,),
                    ).fetchall()
                ]
                self.assertEqual(["mem_g1_1"], g1_links)

                # Same tenant (owner_bot_id, persona_id, user_id, group_id, scope, session_id) updates in place.
                ep_g1_updated = upsert_episode_sync(
                    raw_conn,
                    lock,
                    title="A群聚餐计划（定稿）",
                    summary="A群敲定周五七点火锅",
                    scope="group",
                    session_id="qq:GroupMessage:g1",
                    owner_bot_id="bot_a",
                    persona_id="p1",
                    group_id="g1",
                    user_id="",
                    memory_ids=["mem_g1_1", "mem_g1_2"],
                    episode_id=ep_g1.id,
                )
                self.assertEqual(ep_g1.id, ep_g1_updated.id)
                self.assertEqual(
                    "A群聚餐计划（定稿）",
                    raw_conn.execute("SELECT title FROM memory_episodes WHERE id=?", (ep_g1.id,)).fetchone()["title"],
                )

                # Exact lookup via episode_memory_links with lock; underscore wildcard must not false-match.
                ep_wild = upsert_episode_sync(
                    raw_conn,
                    lock,
                    title="无关事件",
                    summary="包含不同字符的ID",
                    scope="private",
                    session_id="s_w",
                    owner_bot_id="bot_a",
                    user_id="user_a",
                    memory_ids=["memXaX1"],
                )
                linked = get_episodes_for_memory_sync(raw_conn, "mem_a_1", lock=lock, limit=8)
                linked_ids = {item["id"] for item in linked}
                self.assertIn(ep_a.id, linked_ids)
                self.assertNotIn(ep_wild.id, linked_ids)

                # Private cross-session search must strictly isolate by user_id.
                only_a = search_episodes_sync(
                    raw_conn,
                    lock,
                    query="画展",
                    scope="private",
                    session_id="",
                    owner_bot_id="bot_a",
                    user_id="user_a",
                )
                self.assertEqual([ep_a.id], [ep.id for ep, _ in only_a])
            finally:
                raw_conn.close()

    async def test_aggregate_recall_single_embedding_all_episode_ids_and_user_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "agg.db")
            store.initialize()
            try:
                provider = _CountingEmbeddingProvider(dim=16)
                m1 = MemoryRecord(
                    id="mem_kyoto_1",
                    scope="private",
                    session_id="qq:FriendMessage:u1",
                    platform="qq",
                    owner_bot_id="b1",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    memory_type="conversation_summary",
                    content="计划十月去京都岚山看日出拍照片",
                )
                m2 = MemoryRecord(
                    id="mem_kyoto_2",
                    scope="private",
                    session_id="qq:FriendMessage:u1",
                    platform="qq",
                    owner_bot_id="b1",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    memory_type="conversation_summary",
                    content="胶片镜头决定带35mm定焦去旅行",
                )
                m_other = MemoryRecord(
                    id="mem_other_user",
                    scope="private",
                    session_id="qq:FriendMessage:u2",
                    platform="qq",
                    owner_bot_id="b1",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    memory_type="conversation_summary",
                    content="u2的私密京都行程",
                )
                for rec in (m1, m2, m_other):
                    await store.insert_memory(rec)
                    # Insert real stored embeddings so aggregate_recall exercises the real vector leg!
                    await store.upsert_memory_embedding(
                        memory_id=rec.id,
                        provider_id="test_emb",
                        text_hash=memory_embedding_text_hash_v2(rec),
                        vector=provider._vec(rec.content),
                    )

                ep_u1 = upsert_episode_sync(
                    store._conn,
                    store._lock,
                    title="京都秋季摄影行",
                    summary="讨论了十月去京都岚山看日出与胶片相机镜头选择",
                    scope="private",
                    session_id="qq:FriendMessage:u1",
                    owner_bot_id="b1",
                    persona_id="p1",
                    user_id="u1",
                    start_at="2026-12-20T08:00:00+00:00",
                    end_at="2026-12-20T09:30:00+00:00",
                    memory_ids=["mem_kyoto_1", "mem_kyoto_2"],
                    vector=provider._vec("京都 摄影"),
                )
                upsert_episode_sync(
                    store._conn,
                    store._lock,
                    title="u2京都行程",
                    summary="讨论了京都摄影",
                    scope="private",
                    session_id="",
                    owner_bot_id="b1",
                    persona_id="p1",
                    user_id="u2",
                    memory_ids=["mem_other_user"],
                    vector=provider._vec("京都 摄影"),
                )

                # Test aggregate_recall with embedding enabled: provider must be called AT MOST ONCE!
                engine = RetrievalEngine(
                    store,
                    VisibilityPolicy(),
                    retrieval_mode="basic",
                    embedding_enabled=True,
                    embedding_provider=provider,
                    embedding_provider_id="test_emb",
                )
                ctx = SessionContext(
                    scope="private",
                    platform="qq",
                    session_id="qq:FriendMessage:u1",
                    user_id="u1",
                    bot_id="b1",
                    persona_id="p1",
                )
                provider.calls.clear()
                agg = await engine.aggregate_recall("京都日出摄影与胶片相机镜头选择", ctx, top_k=6)
                self.assertEqual(1, len(provider.calls))
                # Vector way must succeed with zero way_errors and contribute vector hits.
                self.assertEqual({}, agg["diagnostics"]["way_errors"])
                self.assertTrue(any("vector" in it["sources"] for it in agg["items"]))
                # Both ep.memory_ids[0] AND ep.memory_ids[1] are materialized into SearchResult!
                res_ids = {r.memory.id for r in agg["results"]}
                self.assertTrue(all(isinstance(r, SearchResult) for r in agg["results"]))
                self.assertIn("mem_kyoto_1", res_ids)
                self.assertIn("mem_kyoto_2", res_ids)
                self.assertNotIn("mem_other_user", res_ids)
                self.assertTrue(any(ep["id"] == ep_u1.id for ep in agg["episodes"]))

                # Also verify _embedding_candidate_memories accepts numpy ndarray precomputed_vector with 0 extra calls!
                calls_before_pre = len(provider.calls)
                pre_mems, pre_scores, pre_info = await engine._embedding_candidate_memories(
                    "京都日出摄影",
                    ctx,
                    include_pending=False,
                    precomputed_vector=np.asarray(provider._vec("京都 摄影"), dtype=np.float32),
                )
                self.assertEqual(calls_before_pre, len(provider.calls))
                self.assertTrue(pre_info.get("embedding_query_precomputed"))
                self.assertIn("mem_kyoto_1", {m.id for m in pre_mems})
                self.assertGreater(pre_scores["mem_kyoto_1"], 0.5)

                # Also verify graceful 3-way RRF degradation when one way fails.
                async def _ok_vec():
                    return [("mem_kyoto_1", 0.92), ("mem_other", 0.55)]

                async def _failing_fts():
                    raise RuntimeError("optional_fts_unavailable")

                async def _ok_ep():
                    return [("mem_kyoto_1", 0.88)]

                rep = await aggregate_recall_3way(vector_fn=_ok_vec, fts_fn=_failing_fts, episode_kg_fn=_ok_ep, top_k=5)
                self.assertEqual("mem_kyoto_1", rep.items[0].item_id)
                self.assertEqual({"vector", "episode_kg_ppr"}, set(rep.items[0].sources))
                self.assertIn("fts5_bm25", rep.way_errors)
            finally:
                store.close()


class LazyKgExpiryCursorReverifyAndTextToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_lazy_kg_edge_expiry_read_time_filter_and_thread_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "kg_reverify.db")
            store.initialize()
            try:
                ensure_kg_edge_lifecycle_schema_sync(store._conn)
                t0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
                cross = compute_threshold_crossing_iso(strength=1.0, anchor_at=t0, half_life_days=90.0, freeze_threshold=0.25)
                self.assertEqual("2026-06-30T00:00:00+00:00", cross)

                with store._lock:
                    store._conn.execute(
                        "INSERT INTO knowledge_nodes(id, node_type, node_key, label) VALUES ('n1','user','u1','小夏'),('n2','topic','t1','滑雪'),('n3','topic','t2','钢琴')"
                    )
                    store._conn.execute(
                        """
                        INSERT INTO knowledge_edges(
                            id, source_node_id, target_node_id, relation_type, scope, session_id,
                            confidence, strength, anchor_at, half_life_days, threshold_crossing_at, lifecycle_state, protected
                        ) VALUES
                        ('e_expire', 'n1', 'n2', 'likes', 'private', 's1', 0.8, 1.0, '2025-01-01T00:00:00+00:00', 30.0, '2025-03-02T00:00:00+00:00', 'active', 0),
                        ('e_protect', 'n1', 'n3', 'likes', 'private', 's1', 0.9, 1.0, '2025-01-01T00:00:00+00:00', 30.0, '2025-03-02T00:00:00+00:00', 'active', 1)
                        """
                    )
                    store._conn.commit()

                # Read-time lazy expiry filter hides expired unprotected edge EVEN BEFORE prune runs!
                edges_before_prune = await store.list_knowledge_edges(session_id="s1")
                self.assertEqual({"e_protect"}, {e["id"] for e in edges_before_prune})

                # Concurrent KG reads and writes must never race on self._conn.
                errors: list[Exception] = []

                def _reader() -> None:
                    try:
                        for _ in range(25):
                            store._list_knowledge_edges_sync(50, "private", "s1", "", "")
                    except Exception as exc:
                        errors.append(exc)

                def _writer() -> None:
                    try:
                        for i in range(25):
                            with store._lock:
                                store._conn.execute(
                                    "UPDATE knowledge_edges SET confidence=? WHERE id='e_protect'",
                                    (0.85 + (i % 5) * 0.01,),
                                )
                                store._conn.commit()
                    except Exception as exc:
                        errors.append(exc)

                t_r = threading.Thread(target=_reader)
                t_w = threading.Thread(target=_writer)
                t_r.start()
                t_w.start()
                t_r.join()
                t_w.join()
                self.assertEqual([], errors)

                pruned = await store.lazy_prune_expired_knowledge_edges(limit=200)
                self.assertEqual(1, pruned["frozen_expired"])

                restored = restore_edge_sync(store._conn, store._lock, "e_expire", now=t0)
                self.assertEqual("active", restored["lifecycle_state"])
                reinf = reinforce_edge_sync(store._conn, store._lock, "e_expire", factor=2.0, now=t0)
                self.assertGreater(reinf["strength"], restored["strength"])
                weak = weaken_edge_sync(store._conn, store._lock, "e_expire", factor=0.5, now=t0)
                self.assertLess(weak["strength"], reinf["strength"])
                prot = protect_edge_sync(store._conn, store._lock, "e_expire", protected=True)
                self.assertTrue(prot["protected"])
            finally:
                store.close()

    async def test_person_fact_reverify_cursor_and_toctou_human_edit_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "reverify.db")
            store.initialize()
            try:
                await store.insert_memory(
                    MemoryRecord(
                        id="pf_grounded",
                        memory_type="user_profile",
                        content="每天早上喝黑咖啡",
                        confidence=0.85,
                        review_status="auto",
                        metadata={"source_event_ids": ["ev1"]},
                    )
                )
                await store.insert_memory(
                    MemoryRecord(
                        id="pf_weak",
                        memory_type="user_profile",
                        content="听说可能喜欢滑雪",
                        confidence=0.45,
                        review_status="auto",
                        metadata={"epistemic_stance": "hearsay"},
                    )
                )
                await store.insert_memory(
                    MemoryRecord(
                        id="pf_manual_locked",
                        memory_type="user_profile",
                        content="用户手动编辑的生日",
                        confidence=0.40,
                        review_status="auto",
                        metadata={"user_edited": True},
                    )
                )
                b1 = reverify_person_facts_batch_sync(store._conn, store._lock, batch_size=2)
                self.assertEqual(2, b1["processed"])
                self.assertFalse(b1["completed"])
                b2 = await run_person_fact_reverify_async(store, batch_size=2, max_batches=4)
                self.assertTrue(b2["completed"])

                rows = {
                    r["id"]: r["review_status"]
                    for r in store._conn.execute("SELECT id, review_status FROM memories WHERE id LIKE 'pf_%'").fetchall()
                }
                self.assertEqual("approved", rows["pf_grounded"])
                self.assertEqual("pending", rows["pf_weak"])
                self.assertEqual("auto", rows["pf_manual_locked"])

                # Simulate a human editing and locking a fact mid-verification (TOCTOU guard).
                await store.insert_memory(
                    MemoryRecord(
                        id="pf_race",
                        memory_type="user_profile",
                        content="可能喜欢猫",
                        confidence=0.50,
                        review_status="auto",
                        metadata={},
                    )
                )

                def _concurrent_human_edit_verifier(row_dict, _meta):
                    if row_dict["id"] == "pf_race":
                        with store._lock:
                            store._conn.execute(
                                "UPDATE memories SET content='用户刚修改为养狗', review_status='auto', "
                                "metadata='{\"user_edited\": true}', updated_at='2099-01-01T00:00:00+00:00' "
                                "WHERE id='pf_race'"
                            )
                            store._conn.commit()
                    return "keep_pending", 0.40, "test_flag"

                res_race = reverify_person_facts_batch_sync(
                    store._conn,
                    store._lock,
                    batch_size=10,
                    verifier=_concurrent_human_edit_verifier,
                )
                self.assertEqual(1, res_race["skipped_concurrent"])
                live = store._conn.execute(
                    "SELECT content, review_status FROM memories WHERE id='pf_race'"
                ).fetchone()
                self.assertEqual("用户刚修改为养狗", live["content"])
                self.assertEqual("auto", live["review_status"])
            finally:
                store.close()

    async def test_pure_text_tool_call_recovery_strict_schema_and_structured_llm_wiring(self) -> None:
        schemas = {
            "memory_companion_recall": {
                "type": "object",
                "required": ["query"],
                "additionalProperties": False,
                "properties": {
                    "query": {"type": "string"},
                    "top_k": {"type": "integer", "minimum": 1, "maximum": 20},
                },
            }
        }
        fenced = '示例代码：\n```xml\n<tool_call>{"name": "memory_companion_recall", "arguments": {"query": "demo"}}</tool_call>\n```\n普通回复。'
        res_fenced = recover_text_tool_calls(fenced, schemas)
        self.assertEqual((), res_fenced.calls)

        mixed = (
            '让我帮你查一下\n'
            '<tool_call>{"name": "memory_companion_recall", "arguments": {"query": "京都", "top_k": 5}}</tool_call>\n'
            '<tool_call>{"name": "shell_exec", "arguments": {"cmd": "rm -rf"}}</tool_call>\n'
            '<invoke name="memory_companion_recall"><parameter name="query">抹茶</parameter><parameter name="top_k">bad_int</parameter></invoke>'
        )
        res = recover_text_tool_calls(mixed, schemas)
        self.assertEqual(1, len(res.calls))
        self.assertEqual("memory_companion_recall", res.calls[0].name)
        self.assertEqual({"query": "京都", "top_k": 5}, res.calls[0].arguments)
        self.assertEqual(2, len(res.rejected))
        self.assertEqual("unknown_tool", res.rejected[0]["reason"])
        self.assertIn("invalid_type", res.rejected[1]["reason"])

        # End-to-end production wiring in structured_llm.call_structured_json for weak XML-invoke relays!
        class _WeakRelayProvider:
            model_name = "weak-relay"

            async def text_chat(self, prompt="", system_prompt="", **kwargs):
                return SimpleNamespace(
                    completion_text=(
                        '正在输出结构化结果：\n'
                        '<invoke name="emit_json">'
                        '<parameter name="decision">allow</parameter>'
                        '<parameter name="score">9</parameter>'
                        '</invoke>'
                    ),
                    tools_call_args=None,
                    tools_call_name=None,
                )

        structured_res = await call_structured_json(
            _WeakRelayProvider(),
            task="unit_test_recovery",
            schema_name="decision_schema",
            schema={
                "type": "object",
                "required": ["decision", "score"],
                "additionalProperties": False,
                "properties": {
                    "decision": {"type": "string", "enum": ["allow", "deny"]},
                    "score": {"type": "integer", "minimum": 0, "maximum": 10},
                },
            },
            system_prompt="sys",
            prompt="user",
            mode="prompt",
        )
        self.assertEqual({"decision": "allow", "score": 9}, structured_res.data)


if __name__ == "__main__":
    unittest.main()

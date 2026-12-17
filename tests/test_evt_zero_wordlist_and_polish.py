from __future__ import annotations

import ast
from datetime import datetime, timezone
import random
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.astrbot_compat import _sanitize_context_content
from core.evt_probe_pool import (
    EVT_MAX_PROBE_POOL_BYTES,
    EVT_MIN_CORPUS_SIZE,
    ensure_evt_probe_pool,
    get_cached_evt_probe_pool,
)
from core.models import EntityRef, MemoryRecord, SessionContext
from core.recall_trace import (
    detect_query_intent,
    estimate_null_distribution,
    evaluate_evt_small_talk_gate,
    gumbel_evt_threshold,
)
from core.retrieval import RetrievalEngine, memory_embedding_text_hash
from core.store import MemoryStore
from core.vector_search import VectorBlock, VectorRef
from core.visibility import VisibilityPolicy


ROOT = Path(__file__).resolve().parents[1]


def test_recall_trace_contains_zero_hardcoded_intent_wordlists() -> None:
    source = (ROOT / "core" / "recall_trace.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden_names = {
        "_PERSON_RELATION_MARKERS",
        "_TIME_EVENT_MARKERS",
        "_CONCEPTUAL_MARKERS",
    }
    defined_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    defined_names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            defined_names.add(node.target.id)
    assert forbidden_names.isdisjoint(defined_names)

    # Raw natural-language marker words alone must NOT shift intent away from balanced
    for raw_query in (
        "朋友 关系 同事 同学 喜欢谁",
        "昨天 上周 什么时候 发生 经历",
        "为什么 原理 方案 偏好 习惯 概念",
        "who is my colleague and what happened yesterday why do I prefer this",
    ):
        profile = detect_query_intent(raw_query)
        assert profile.kind == "balanced"


def test_detect_query_intent_embedding_confidence_gating_and_margin() -> None:
    centroids = {
        "person_relation": [1.0, 0.0, 0.0, 0.0],
        "time_event": [0.0, 1.0, 0.0, 0.0],
        "conceptual": [0.0, 0.0, 1.0, 0.0],
    }
    # Clear match with healthy top-2 margin
    person = detect_query_intent(
        "multilingual query",
        query_embedding=[0.95, 0.15, 0.05, 0.0],
        intent_centroids=centroids,
    )
    assert person.kind == "person_relation"

    # Ambiguous tie between two centroids -> fail-open to balanced
    ambiguous = detect_query_intent(
        "ambiguous query",
        query_embedding=[0.71, 0.70, 0.0, 0.0],
        intent_centroids=centroids,
    )
    assert ambiguous.kind == "balanced"

    # Low similarity below confidence floor -> fail-open to balanced
    low_sim = detect_query_intent(
        "unrelated small talk",
        query_embedding=[0.20, 0.10, 0.05, 0.97],
        intent_centroids=centroids,
    )
    assert low_sim.kind == "balanced"

    # Explicit upstream structured focus takes priority over everything except temporal
    focused = detect_query_intent(
        "any text",
        memory_query_focus="relationship",
        query_embedding=[0.0, 0.0, 1.0, 0.0],
        intent_centroids=centroids,
    )
    assert focused.kind == "person_relation"


def test_gumbel_evt_small_talk_rejection_accuracy_and_latency() -> None:
    rng = random.Random(20261211)
    n_candidates = 24
    false_alarms = 0
    hits_accepted = 0
    trials = 100

    # 1) Flat noise (small talk): max draw from N(0.37, 0.03) across 24 memories
    for _ in range(trials):
        noise_scores = [rng.gauss(0.37, 0.03) for _ in range(n_candidates)]
        decision = evaluate_evt_small_talk_gate(noise_scores, effective_n=n_candidates)
        if decision.allow:
            false_alarms += 1

    # 2) Peaked semantic signal: genuine hit around 0.62..0.78 over N(0.35, 0.03) background
    for _ in range(trials):
        bg_scores = [rng.gauss(0.35, 0.03) for _ in range(n_candidates - 1)]
        peak = rng.uniform(0.60, 0.78)
        decision = evaluate_evt_small_talk_gate([peak, *bg_scores], effective_n=n_candidates)
        if decision.allow:
            hits_accepted += 1

    assert false_alarms <= 8, f"Expected low small-talk false-alarm rate, got {false_alarms}/{trials}"
    assert hits_accepted >= 98, f"Expected high peaked-signal recall, got {hits_accepted}/{trials}"

    # 3) Dense multi-hit cluster (all top hits genuinely strong cosine similarity >= 0.72)
    dense_cluster = evaluate_evt_small_talk_gate([0.82, 0.80, 0.79, 0.78, 0.76, 0.75], effective_n=6)
    assert dense_cluster.allow is True
    assert dense_cluster.reason == "embedding_high_confidence"

    # 4) Null-probe estimation + Gumbel threshold sanity
    q_vec = [1.0, 0.0, 0.0, 0.0]
    probes = [
        [0.10, 0.99, 0.0, 0.0],
        [-0.05, 0.0, 0.99, 0.0],
        [0.08, 0.0, 0.0, 0.99],
        [0.02, 0.70, 0.70, 0.0],
        [-0.03, 0.0, 0.70, 0.70],
    ]
    null_mean, null_std = estimate_null_distribution(query_embedding=q_vec, probe_vectors=probes)
    tau, a_n, b_n = gumbel_evt_threshold(null_mean, null_std, 50)
    assert tau > null_mean + 2.0 * null_std
    assert a_n > 0.0 and b_n > 0.0

    # 5) Sub-millisecond latency budget (< 0.5 ms per call)
    sample_scores = [0.64, 0.40, 0.39, 0.38, 0.37, 0.36, 0.35, 0.34, 0.33, 0.32]
    started = time.perf_counter()
    for _ in range(1000):
        evaluate_evt_small_talk_gate(sample_scores, effective_n=40)
    per_call_ms = ((time.perf_counter() - started) * 1000.0) / 1000.0
    assert per_call_ms < 0.5, f"EVT gate latency {per_call_ms:.4f}ms exceeded 0.5ms budget"


@pytest.mark.asyncio
async def test_retrieval_engine_evt_gate_rejects_flat_vector_small_talk_and_accepts_peak() -> None:
    import math

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        store = MemoryStore(Path(tmp) / "evt.db")
        store.initialize()
        now_iso = datetime.now(timezone.utc).isoformat()
        session_id = "qq:FriendMessage:u_evt"
        # 40 memories (>=32 so scoped random background probe pool activates).
        # Query [1, 0, ...] has flat cosines ~0.35..0.40 across the corpus (small talk),
        # while peaked query [0.35, 0.937, 0, ...] aligns sharply with mem_evt_1.
        dim = 8
        memories: list[tuple[str, str, list[float]]] = [
            ("mem_evt_1", "喜欢周末去城东植物园写生", [0.40, 0.9165, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
            ("mem_evt_2", "习惯每天晚上十点读历史书", [0.39, 0.0, 0.9208, 0.0, 0.0, 0.0, 0.0, 0.0]),
            ("mem_evt_3", "去年秋天在青岛吃过海鲜面", [0.38, 0.0, 0.0, 0.9250, 0.0, 0.0, 0.0, 0.0]),
            ("mem_evt_4", "养了一只橘猫名字叫年糕", [0.37, 0.0, 0.0, 0.0, 0.9290, 0.0, 0.0, 0.0]),
            ("mem_evt_5", "计划明年春天去大理骑行", [0.36, 0.0, 0.0, 0.0, 0.0, 0.9330, 0.0, 0.0]),
            ("mem_evt_6", "书桌角落放着一盏暖光台灯", [0.35, 0.0, 0.0, 0.0, 0.0, 0.0, 0.9367, 0.0]),
        ]
        rng = random.Random(20261216)
        for idx in range(7, 41):
            base = 0.35 + 0.05 * ((idx % 6) / 5.0)
            rem = math.sqrt(max(1e-6, 1.0 - base * base))
            raw_tail = [rng.gauss(0.0, 1.0) for _ in range(dim - 2)]
            tail_norm = math.hypot(*raw_tail) or 1.0
            vec = [base, 0.0] + [rem * (v / tail_norm) for v in raw_tail]
            memories.append((f"mem_evt_{idx}", f"日常记录条目编号{idx}关于生活琐事", vec))
        for mid, content, vec in memories:
            rec = MemoryRecord(
                id=mid,
                memory_type="stable_fact",
                subject=EntityRef(kind="user", id="u_evt", name="Tester"),
                scope="private",
                session_id=session_id,
                platform="qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                content=content,
                importance=0.8,
                confidence=0.85,
                occurred_at=now_iso,
                created_at=now_iso,
            ).ensure_defaults()
            await store.insert_memory(rec)
            stored = await store.get_memory(mid)
            assert stored is not None
            await store.upsert_memory_embedding(
                memory_id=mid,
                provider_id="stub-embed",
                vector=vec,
                text_hash=memory_embedding_text_hash(stored),
            )

        ctx = SessionContext(
            scope="private",
            user_id="u_evt",
            session_id=session_id,
            platform="qq",
            message_text="哈哈嗯嗯好的呀",
        )

        class _StaticEmbedProvider:
            def __init__(self, vec: list[float]) -> None:
                self._vec = list(vec)

            async def get_embedding(self, _text: str) -> list[float]:
                return list(self._vec)

        # 1) Flat small-talk query vector [1, 0, ...] produces flat cosines 0.35..0.40 -> rejected by EVT gate
        engine_flat = RetrievalEngine(
            store,
            VisibilityPolicy(admin_read_all=True, enable_acl_rules=False),
            retrieval_mode="basic",
            embedding_enabled=True,
            embedding_provider=_StaticEmbedProvider([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
            embedding_provider_id="stub-embed",
            embedding_score_threshold=0.30,
        )
        flat_results, flat_blocked = await engine_flat.search_with_diagnostics(
            "哈哈嗯嗯好的呀",
            ctx,
            top_k=4,
        )
        assert flat_results == []
        assert any(item.get("stage") == "evt_gate" for item in flat_blocked)
        assert engine_flat.last_evt_gate["allow"] is False

        # 2) Peaked semantic vector closely aligned with mem_evt_1 -> EVT accepts!
        engine_peak = RetrievalEngine(
            store,
            VisibilityPolicy(admin_read_all=True, enable_acl_rules=False),
            retrieval_mode="basic",
            embedding_enabled=True,
            embedding_provider=_StaticEmbedProvider([0.35, 0.9367, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
            embedding_provider_id="stub-embed",
            embedding_score_threshold=0.30,
        )
        peak_results, _peak_blocked = await engine_peak.search_with_diagnostics(
            "周末画画的好地方",
            ctx,
            top_k=4,
        )
        assert peak_results
        assert peak_results[0].memory.id == "mem_evt_1"
        assert engine_peak.last_evt_gate["allow"] is True


@pytest.mark.asyncio
async def test_evt_random_probes_familiar_topic_100pct_recall_and_small_talk_ge_92pct_rejection() -> None:
    """Regression for T1-5: 5 synonym familiar-topic hits (0 BM25) recall 100%, small-talk rejection >=92%."""
    import math

    def _unit(vec: list[float]) -> list[float]:
        norm = math.hypot(*vec) or 1.0
        return [v / norm for v in vec]

    dim = 64
    rng = random.Random(2026121601)
    # Realistic anisotropic sentence-embedding geometry:
    # axis 0 = shared language-cone mean (unrelated texts share ~0.28-0.36 cosine),
    # axis 1 = familiar piano/music topic direction,
    # axes 2..63 = orthogonal semantic subspace across diverse life topics.
    # Synonym query sits on the familiar topic direction: [0.35, 0.9367, 0, ...].
    topic_query = _unit([0.35, 0.9367] + [0.0] * (dim - 2))

    # 5 familiar-topic memories clustered around topic_query with cosines ~0.58..0.54
    # (all below high_conf_floor=0.68 and with ZERO lexical overlap).
    familiar_cosines = [0.58, 0.57, 0.56, 0.55, 0.54]
    # Prove the old probe-less candidate-self-comparison would have falsely killed this cluster!
    legacy_decision = evaluate_evt_small_talk_gate(
        familiar_cosines,
        effective_n=70,
        min_confidence=0.34,
    )
    assert legacy_decision.allow is False
    assert legacy_decision.reason == "score_gap_too_narrow"

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        store = MemoryStore(Path(tmp) / "evt_familiar.db")
        store.initialize()
        now_iso = datetime.now(timezone.utc).isoformat()
        session_id = "qq:FriendMessage:u_familiar"
        familiar_contents = [
            "每周三晚上在琴房弹肖邦夜曲练指法",
            "给三角钢琴换了新的弱音踏板毡垫",
            "跟着节拍器慢练贝多芬悲怆奏鸣曲第一乐章",
            "老师夸我最近音阶跑动比上个月稳多了",
            "准备下个月音乐会独奏拉赫玛尼诺夫前奏曲",
        ]
        familiar_ids: set[str] = set()
        for i, (text, cos_val) in enumerate(zip(familiar_contents, familiar_cosines), start=1):
            mid = f"mem_fam_{i}"
            familiar_ids.add(mid)
            # Construct unit vector with exact dot(vec, topic_query) == cos_val and
            # baseline cone component ~0.35 along axis 0.
            c_cone = 0.35
            c_topic = (cos_val - c_cone * topic_query[0]) / topic_query[1]
            rem = math.sqrt(max(1e-6, 1.0 - c_cone * c_cone - c_topic * c_topic))
            vec = [0.0] * dim
            vec[0] = c_cone
            vec[1] = c_topic
            vec[1 + i] = rem
            rec = MemoryRecord(
                id=mid,
                memory_type="stable_fact",
                subject=EntityRef(kind="user", id="u_familiar", name="Kazusa"),
                scope="private",
                session_id=session_id,
                platform="qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                content=text,
                importance=0.82,
                confidence=0.90,
                occurred_at=now_iso,
                created_at=now_iso,
            ).ensure_defaults()
            await store.insert_memory(rec)
            stored = await store.get_memory(mid)
            assert stored is not None
            await store.upsert_memory_embedding(
                memory_id=mid,
                provider_id="stub-embed",
                vector=vec,
                text_hash=memory_embedding_text_hash(stored),
            )

        # 65 unrelated background memories: sit in the shared language cone (axis 0 ~ 0.36..0.41)
        # so small-talk queries along axis 0 cross the 0.34 threshold and truly exercise EVT,
        # while their similarity to topic_query stays ~0.12..0.22 (below 0.34).
        for j in range(1, 66):
            mid = f"mem_bg_{j}"
            c_cone = rng.uniform(0.35, 0.41)
            c_topic = rng.uniform(-0.02, 0.06)
            tail = [rng.gauss(0.0, 1.0) for _ in range(dim - 2)]
            t_norm = math.hypot(*tail) or 1.0
            rem = math.sqrt(max(1e-6, 1.0 - c_cone * c_cone - c_topic * c_topic))
            vec = [c_cone, c_topic] + [rem * (x / t_norm) for x in tail]
            rec = MemoryRecord(
                id=mid,
                memory_type="stable_fact",
                subject=EntityRef(kind="user", id="u_familiar", name="Kazusa"),
                scope="private",
                session_id=session_id,
                platform="qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                content=f"无关生活记录第{j}号关于天气美食出行和电影",
                importance=0.75,
                confidence=0.85,
                occurred_at=now_iso,
                created_at=now_iso,
            ).ensure_defaults()
            await store.insert_memory(rec)
            stored = await store.get_memory(mid)
            assert stored is not None
            await store.upsert_memory_embedding(
                memory_id=mid,
                provider_id="stub-embed",
                vector=vec,
                text_hash=memory_embedding_text_hash(stored),
            )

        ctx = SessionContext(
            scope="private",
            user_id="u_familiar",
            session_id=session_id,
            platform="qq",
            message_text="最近黑白键的手感怎么样",
        )

        class _SwitchableEmbedProvider:
            def __init__(self, vec: list[float]) -> None:
                self.vec = list(vec)

            async def get_embedding(self, _text: str) -> list[float]:
                return list(self.vec)

        provider = _SwitchableEmbedProvider(topic_query)
        engine = RetrievalEngine(
            store,
            VisibilityPolicy(admin_read_all=True, enable_acl_rules=False),
            retrieval_mode="basic",
            embedding_enabled=True,
            embedding_provider=provider,
            embedding_provider_id="stub-embed",
            embedding_score_threshold=0.34,
            query_vector_cache_ttl_seconds=0.0,
        )

        # Synonym query with ZERO BM25 hit against the 5 piano memories -> 100% (5/5) recalled!
        results, blocked = await engine.search_with_diagnostics(
            "最近黑白键的手感怎么样",
            ctx,
            top_k=5,
        )
        recalled_ids = {r.memory.id for r in results}
        assert familiar_ids.issubset(recalled_ids), f"Expected all 5 familiar memories, got {recalled_ids}; blocked={blocked}"
        assert engine.last_evt_gate is not None
        assert engine.last_evt_gate["allow"] is True
        assert 64 <= int(engine._rank_path_info.get("evt_probe_count", 0)) <= 128
        assert 0 < int(engine._rank_path_info.get("evt_probe_bytes", 0)) < 256 * 1024

        # Small-talk rejection rate >= 92% over 100 pure small-talk trials ("哈哈" / "嗯")
        # whose embeddings sit near the shared language cone (crossing 0.34 on every trial!).
        small_talk_texts = ("哈哈", "嗯", "嗯嗯", "哈哈哈哈", "好的")
        small_talk_rejected = 0
        evt_evaluated = 0
        trials = 100
        for t in range(trials):
            q_raw = [0.96, rng.gauss(0.0, 0.04)] + [rng.gauss(0.0, 0.035) for _ in range(dim - 2)]
            provider.vec = _unit(q_raw)
            utterance = small_talk_texts[t % len(small_talk_texts)]
            st_ctx = SessionContext(
                scope="private",
                user_id="u_familiar",
                session_id=session_id,
                platform="qq",
                message_text=utterance,
            )
            st_res, _st_blocked = await engine.search_with_diagnostics(utterance, st_ctx, top_k=4)
            if engine.last_evt_gate is not None:
                evt_evaluated += 1
            if not st_res:
                small_talk_rejected += 1
        assert evt_evaluated >= 95, f"Expected small-talk trials to exercise EVT gate, only {evt_evaluated}/100"
        assert small_talk_rejected >= 92, f"Small-talk rejection rate {small_talk_rejected}/{trials} < 92%"


@pytest.mark.asyncio
async def test_evt_small_corpus_under_32_retains_min_confidence_only_and_never_triggers_narrow_gap() -> None:
    import math

    # Direct gate check: corpus_size < 32 or missing probes with require_probes=True
    d_accept = evaluate_evt_small_talk_gate(
        [0.58, 0.57, 0.56, 0.55, 0.54],
        effective_n=5,
        min_confidence=0.34,
        corpus_size=5,
        require_probes=True,
    )
    assert d_accept.allow is True
    assert d_accept.reason == "embedding_confidence_accepted"

    d_floor = evaluate_evt_small_talk_gate(
        [0.29, 0.28, 0.27, 0.26, 0.25],
        effective_n=5,
        min_confidence=0.34,
        corpus_size=5,
        require_probes=True,
    )
    assert d_floor.allow is False
    assert d_floor.reason == "embedding_confidence_below_floor"

    # End-to-end store with only 5 familiar-topic memories (<32): 100% recall, zero score_gap_too_narrow.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        store = MemoryStore(Path(tmp) / "evt_small.db")
        store.initialize()
        now_iso = datetime.now(timezone.utc).isoformat()
        session_id = "qq:FriendMessage:u_small"
        dim = 8
        for i, cos_val in enumerate([0.58, 0.57, 0.56, 0.55, 0.54], start=1):
            mid = f"mem_sm_{i}"
            vec = [0.0] * dim
            vec[0] = cos_val
            vec[i] = math.sqrt(max(1e-6, 1.0 - cos_val * cos_val))
            rec = MemoryRecord(
                id=mid,
                memory_type="stable_fact",
                subject=EntityRef(kind="user", id="u_small", name="SmallUser"),
                scope="private",
                session_id=session_id,
                platform="qq",
                visibility="private_pair",
                lifecycle="stable_memory",
                content=f"肖邦夜曲第{i}段琴房练习笔记",
                importance=0.8,
                confidence=0.85,
                occurred_at=now_iso,
                created_at=now_iso,
            ).ensure_defaults()
            await store.insert_memory(rec)
            stored = await store.get_memory(mid)
            assert stored is not None
            await store.upsert_memory_embedding(
                memory_id=mid,
                provider_id="stub-embed",
                vector=vec,
                text_hash=memory_embedding_text_hash(stored),
            )

        ctx = SessionContext(
            scope="private",
            user_id="u_small",
            session_id=session_id,
            platform="qq",
            message_text="黑白键最近进展",
        )

        class _StaticEmbedProvider:
            async def get_embedding(self, _text: str) -> list[float]:
                return [1.0] + [0.0] * (dim - 1)

        engine = RetrievalEngine(
            store,
            VisibilityPolicy(admin_read_all=True, enable_acl_rules=False),
            retrieval_mode="basic",
            embedding_enabled=True,
            embedding_provider=_StaticEmbedProvider(),
            embedding_provider_id="stub-embed",
            embedding_score_threshold=0.34,
        )
        results, blocked = await engine.search_with_diagnostics("黑白键最近进展", ctx, top_k=5)
        assert len(results) == 5
        assert not any(b.get("rule_code") == "score_gap_too_narrow" for b in blocked)
        assert engine.last_evt_gate is not None
        assert engine.last_evt_gate["allow"] is True
        assert engine.last_evt_gate["reason"] == "embedding_confidence_accepted"


def test_evt_probe_pool_lazy_revision_refresh_memory_cap_and_top_exclusion() -> None:
    import numpy as np

    store = SimpleNamespace()
    # High-dimensional corpus (1536-dim, 200 vectors) -> stays strictly < 256 KB & 64..128 probes.
    dim = 1536
    rng = np.random.default_rng(42)
    mat = rng.standard_normal((200, dim)).astype(np.float32)
    mat /= np.linalg.norm(mat, axis=1, keepdims=True)
    refs = tuple(VectorRef(f"m_{i}", f"h_{i}", (), "stable_fact") for i in range(200))
    blk = VectorBlock.from_array(refs, mat)
    scope_a = ("prov", dim, False, 500, ("private", "s1"))
    scope_b = ("prov", dim, False, 500, ("group", "g1"))

    pool_a1 = ensure_evt_probe_pool(
        store, scope_key=scope_a, vector_revision="rev_1", cache_epoch=1, blocks=(blk,), total_rows=200
    )
    assert pool_a1 is not None
    assert 64 <= len(pool_a1) <= 128
    assert pool_a1.byte_size <= EVT_MAX_PROBE_POOL_BYTES < 256 * 1024

    # Identical vector_revision -> O(1) cache hit returns exact same pool object.
    pool_a1_again = ensure_evt_probe_pool(
        store, scope_key=scope_a, vector_revision="rev_1", cache_epoch=1, blocks=(blk,), total_rows=200
    )
    assert pool_a1_again is pool_a1
    assert get_cached_evt_probe_pool(store, scope_key=scope_a, vector_revision="rev_1") is pool_a1

    # Scope isolation: scope_b is independent and not served scope_a's pool.
    assert get_cached_evt_probe_pool(store, scope_key=scope_b, vector_revision="rev_1") is None

    # Revision bump lazily refreshes the pool.
    pool_a2 = ensure_evt_probe_pool(
        store, scope_key=scope_a, vector_revision="rev_2", cache_epoch=1, blocks=(blk,), total_rows=200
    )
    assert pool_a2 is not None
    assert pool_a2 is not pool_a1
    assert pool_a2.vector_revision == "rev_2"

    # Top candidate exclusion removes specified memory IDs without mutating pool.
    exclude_set = set(pool_a2.memory_ids[:5])
    filtered = pool_a2.select_excluding(exclude_set)
    assert len(filtered) == len(pool_a2) - 5

    # Corpus below EVT_MIN_CORPUS_SIZE (32) yields None and clears stale entry.
    small_pool = ensure_evt_probe_pool(
        store, scope_key=scope_a, vector_revision="rev_3", cache_epoch=1, blocks=(blk,), total_rows=EVT_MIN_CORPUS_SIZE - 1
    )
    assert small_pool is None


def test_astrbot_compat_sanitize_context_content_shallow_copies_without_mutating_original() -> None:
    original_text = "普通对话正文 [[PCTTS:calm]]"
    part = SimpleNamespace(text=original_text)
    sanitized, changed, drop_entire = _sanitize_context_content(part)
    assert changed is True
    assert drop_entire is False
    assert sanitized is not part
    assert "[[PCTTS:calm]]" not in sanitized.text
    assert "普通对话正文" in sanitized.text
    # Original object MUST remain completely unmutated!
    assert part.text == original_text


def test_panel_js_polish_syntax_aliases_geo_fallback_and_abort_signal() -> None:
    panel_dir = ROOT / "pages" / "记忆面板"
    atlas_js = panel_dir / "atlas-view.js"
    search_js = panel_dir / "search-engine.js"
    app_js = panel_dir / "app.js"

    # Verify JS syntax validity for all three edited panel scripts
    for js_file in (atlas_js, search_js, app_js):
        res = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True, check=False)
        assert res.returncode == 0, f"node --check failed for {js_file.name}: {res.stderr}"

    atlas_src = atlas_js.read_text(encoding="utf-8")
    assert "memGeoPlaceId || memGeoPlaceName || memGeoCity" in atlas_src

    search_src = search_js.read_text(encoding="utf-8")
    for alias in ("人物关联", "人物-群聊记忆关联", "群聊记忆回溯", "分量新鲜度"):
        assert f'"{alias}"' in search_src

    # Verify withRequestTimeout aborts cleanly when passed an AbortSignal
    node_probe = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const start = src.indexOf("function withRequestTimeout(");
const end = src.indexOf("function isAbortError(");
const makeAbortStart = src.indexOf("function makeAbortError(");
const makeAbortEnd = src.indexOf("function createScopedApiGet(");
const snippet = src.slice(start, end) + "\n" + src.slice(makeAbortStart, makeAbortEnd) + "\nmodule.exports = { withRequestTimeout };";
const mod = { exports: {} };
vm.runInNewContext(snippet, { module: mod, setTimeout, clearTimeout, Promise, Error });
(async () => {
  const ac = new AbortController();
  const never = new Promise(() => {});
  const raced = mod.exports.withRequestTimeout(never, 60000, null, ac.signal);
  setTimeout(() => ac.abort(), 15);
  try {
    await raced;
    process.exit(2);
  } catch (err) {
    if (err && err.name === "AbortError") {
      process.exit(0);
    }
    console.error("unexpected error:", err);
    process.exit(3);
  }
})();
"""
    probe = subprocess.run(["node", "-e", node_probe, str(app_js)], capture_output=True, text=True, check=False)
    assert probe.returncode == 0, f"withRequestTimeout AbortSignal probe failed: {probe.stderr}"

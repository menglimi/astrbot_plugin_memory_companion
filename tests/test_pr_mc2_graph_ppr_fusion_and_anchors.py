"""Tests for PR-MC2: Multi-Hop Sparse PPR, Posterior Coverage Gate, MAD/RRF Fusion,
and Group [P1]/[P2] Participant Anchors + relation_support_indices check.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from core.graph_ppr import (
    GraphEdge,
    GraphNode,
    SparseGraphPPR,
    edge_grounding_reliability,
    match_seed_nodes,
    posterior_coverage_fill,
)
from core.models import EntityRef, MemoryRecord, SessionContext
from core.retrieval import RetrievalEngine
from core.score_fusion import (
    fuse_channel_scores,
    rank_percentile_normalize,
    robust_sigmoid_normalize,
    weighted_rrf_fuse,
)
from core.store import MemoryStore
from core.summarizer import MemorySummarizer
from core.visibility import VisibilityPolicy


# ---------------------------------------------------------------------------
# 1. MAD Robust Sigmoid & Weighted RRF Score Fusion
# ---------------------------------------------------------------------------


def test_mad_robust_sigmoid_affine_invariance_and_outlier_resilience():
    base = {"m1": 1.0, "m2": 2.0, "m3": 3.0, "m4": 4.0, "m5": 5.0}
    scaled = {k: v * 100.0 + 50.0 for k, v in base.items()}

    norm_base = robust_sigmoid_normalize(base)
    norm_scaled = robust_sigmoid_normalize(scaled)
    assert norm_base == norm_scaled
    assert norm_base["m5"] > norm_base["m4"] > norm_base["m3"] > norm_base["m2"] > norm_base["m1"]

    # Extreme outlier must NOT collapse separation among normal items
    with_outlier = {**base, "m_extreme": 10000.0}
    norm_out = robust_sigmoid_normalize(with_outlier)
    assert norm_out["m5"] - norm_out["m1"] > 0.35
    assert norm_out["m_extreme"] == pytest.approx(1.0, abs=1e-4)


def test_weighted_rrf_and_rank_percentile_multi_channel_consensus():
    pct = rank_percentile_normalize({"a": 10.0, "b": 10.0, "c": 5.0})
    assert pct["a"] == pct["b"]
    assert pct["a"] > pct["c"]

    fused, diag = fuse_channel_scores(
        {
            "bm25": {"consensus": 8.0, "bm25_only": 12.0, "weak": 1.0},
            "vector": {"consensus": 0.91, "vec_only": 0.94, "weak": 0.2},
            "graph": {"consensus": 0.45, "weak": 0.05},
        },
        weights={"bm25": 1.0, "vector": 1.0, "graph": 0.8},
        k=60,
        blend_robust_sigmoid=0.35,
    )
    assert fused["consensus"] > fused["bm25_only"]
    assert fused["consensus"] > fused["vec_only"]
    assert fused["consensus"] > fused["weak"]
    assert set(diag["consensus"]["channels"].keys()) == {"bm25", "vector", "graph"}

    direct = weighted_rrf_fuse(
        {
            "bm25": {"consensus": 8.0, "bm25_only": 12.0, "other": 2.0},
            "vector": {"consensus": 0.91, "other": 0.40},
        }
    )
    assert direct["consensus"] > direct["bm25_only"]


# ---------------------------------------------------------------------------
# 2. Sparse PPR Unit Mechanics & Edge Grounding Reliability
# ---------------------------------------------------------------------------


def test_edge_grounding_reliability_tiers():
    grounded = frozenset({"n_a", "n_b"})
    e_both = GraphEdge("n_a", "n_b", "knows", source_memory_id="m1", confidence=0.9)
    e_single = GraphEdge("n_a", "n_unknown", "mentions", source_memory_id="m1", confidence=0.9)
    e_ungrounded = GraphEdge("n_x", "n_y", "guess", source_memory_id="", confidence=0.9)

    r_both = edge_grounding_reliability(e_both, grounded)
    r_single = edge_grounding_reliability(e_single, grounded)
    r_ungrounded = edge_grounding_reliability(e_ungrounded, grounded)
    assert r_both > r_single > r_ungrounded > 0.0


def test_sparse_ppr_two_hop_diffusion_and_posterior_restraint():
    nodes = [
        GraphNode(id="n_a", label="林川", node_type="person", node_key="linchuan", confidence=0.9),
        GraphNode(id="n_b", label="大提琴老师", node_type="person", node_key="cello_teacher", confidence=0.85),
        GraphNode(id="n_c", label="维也纳老琴行", node_type="place", node_key="vienna_luthier", confidence=0.9),
    ]
    edges = [
        GraphEdge("n_a", "n_b", "studies_with", source_memory_id="m_ab", confidence=0.9),
        GraphEdge("n_b", "n_c", "recommends", source_memory_id="m_vienna", confidence=0.9),
    ]
    engine = SparseGraphPPR(nodes, edges, damping=0.85, max_iters=15, max_hops=3)
    seeds = match_seed_nodes(nodes, ["林川"], raw_query="林川最近的线索")
    assert "n_a" in seeds

    res = engine.diffuse(seeds)
    assert res.elapsed_ms < 15.0
    assert "维也纳老琴行" in res.expanded_labels
    assert "m_vienna" in res.memory_scores
    hit_vienna = next(h for h in res.memory_hits if h.memory_id == "m_vienna")
    assert "维也纳老琴行" in hit_vienna.path_summary
    assert hit_vienna.hop_distance >= 1

    # Gap exists -> fills m_vienna (<= 2 slots)
    fill_gap = posterior_coverage_fill(
        ppr_result=res,
        primary_memory_ids=["m_ab"],
        primary_memory_texts={"m_ab": "林川跟着大提琴老师练琴"},
        candidate_memory_texts={"m_vienna": "大提琴老师推荐去维也纳老琴行修琴弓"},
        seed_labels=["林川"],
        max_graph_slots=2,
    )
    assert fill_gap.selected_memory_ids == ["m_vienna"]
    assert fill_gap.primary_coverage_ratio < 0.85

    # Primary already covers all concepts -> 0 graph slots inserted
    fill_covered = posterior_coverage_fill(
        ppr_result=res,
        primary_memory_ids=["m_ab", "m_vienna"],
        primary_memory_texts={
            "m_ab": "林川跟着大提琴老师练琴",
            "m_vienna": "大提琴老师推荐去维也纳老琴行修琴弓",
        },
        candidate_memory_texts={},
        seed_labels=["林川"],
        max_graph_slots=2,
    )
    assert fill_covered.selected_memory_ids == []
    assert fill_covered.skipped_reason == "primary_coverage_sufficient"


# ---------------------------------------------------------------------------
# 3. S10 End-to-End SQLite Retrieval + ScopeEnvelope Privacy Isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s10_e2e_two_hop_ppr_fill_restraint_latency_and_scope_isolation(tmp_path: Path):
    store = MemoryStore(tmp_path / "mc_ppr.db")
    store.initialize()

    group_ctx = SessionContext(
        session_id="qq:GroupMessage:g100",
        platform="qq",
        scope="group",
        group_id="g100",
        user_id="u1",
        bot_id="bot_a",
        persona_id="kazusa",
    )
    private_ctx = SessionContext(
        session_id="qq:FriendMessage:u_secret",
        platform="qq",
        scope="private",
        user_id="u_secret",
        bot_id="bot_a",
        persona_id="kazusa",
    )

    # Seed memories in g100: m_a mentions A only; m_vienna mentions B + 维也纳老琴行 (NOT A)
    m_a = MemoryRecord(
        id="mem_s10_a",
        scope="group",
        session_id=group_ctx.session_id,
        platform="qq",
        group_id="g100",
        owner_bot_id="bot_a",
        visibility="group_public",
        sensitivity="internal",
        lifecycle="summary",
        memory_type="conversation_summary",
        content="阿哲提到最近在整理演出曲目单",
        subject=EntityRef(kind="user", id="u1", name="阿哲"),
        metadata={"persona_id": "kazusa"},
        importance=0.8,
        confidence=0.9,
    )
    m_vienna = MemoryRecord(
        id="mem_s10_vienna",
        scope="group",
        session_id=group_ctx.session_id,
        platform="qq",
        group_id="g100",
        owner_bot_id="bot_a",
        visibility="group_public",
        sensitivity="internal",
        lifecycle="summary",
        memory_type="conversation_summary",
        content="白石先生推荐的那家维也纳老琴行可以定制松香和琴弓",
        subject=EntityRef(kind="user", id="u2", name="白石"),
        metadata={"persona_id": "kazusa"},
        importance=0.8,
        confidence=0.9,
    )
    # Private memory in another session that MUST NOT leak to g100 via graph!
    m_private_secret = MemoryRecord(
        id="mem_s10_private_secret",
        scope="private",
        session_id=private_ctx.session_id,
        platform="qq",
        owner_bot_id="bot_a",
        visibility="private_pair",
        lifecycle="summary",
        memory_type="conversation_summary",
        content="私密日记：秘密保险箱密码藏在维也纳秘密地窖",
        subject=EntityRef(kind="user", id="u_secret", name="私密好友"),
        metadata={"persona_id": "kazusa"},
        importance=0.95,
        confidence=0.95,
    )
    await store.insert_memory(m_a)
    await store.insert_memory(m_vienna)
    await store.insert_memory(m_private_secret)

    # Insert 2-hop graph in g100: 阿哲 -> 白石先生 -> 维也纳老琴行
    def _seed_graph() -> None:
        now = "2026-12-12T10:00:00+00:00"
        store._conn.execute(
            """
            INSERT INTO knowledge_nodes
            (id, node_type, node_key, label, scope, session_id, group_id, owner_bot_id, persona_id, visibility, confidence, created_at, updated_at)
            VALUES
            ('gn_a', 'person', 'azhe', '阿哲', 'group', ?, 'g100', 'bot_a', 'kazusa', 'group_public', 0.9, ?, ?),
            ('gn_b', 'person', 'shiraishi', '白石先生', 'group', ?, 'g100', 'bot_a', 'kazusa', 'group_public', 0.9, ?, ?),
            ('gn_c', 'place', 'vienna_shop', '维也纳老琴行', 'group', ?, 'g100', 'bot_a', 'kazusa', 'group_public', 0.9, ?, ?),
            ('gn_priv', 'place', 'secret_vault', '维也纳秘密地窖', 'private', ?, '', 'bot_a', 'kazusa', 'private_pair', 0.95, ?, ?)
            """,
            (
                group_ctx.session_id, now, now,
                group_ctx.session_id, now, now,
                group_ctx.session_id, now, now,
                private_ctx.session_id, now, now,
            ),
        )
        store._conn.execute(
            """
            INSERT INTO knowledge_edges
            (id, source_node_id, target_node_id, relation_type, scope, session_id, group_id, owner_bot_id, persona_id, visibility, source_memory_id, evidence, confidence, created_at, updated_at)
            VALUES
            ('ge_1', 'gn_a', 'gn_b', '师从', 'group', ?, 'g100', 'bot_a', 'kazusa', 'group_public', 'mem_s10_a', '阿哲向白石先生请教', 0.9, ?, ?),
            ('ge_2', 'gn_b', 'gn_c', '推荐', 'group', ?, 'g100', 'bot_a', 'kazusa', 'group_public', 'mem_s10_vienna', '白石先生推荐维也纳老琴行', 0.9, ?, ?),
            ('ge_priv', 'gn_a', 'gn_priv', '私密关联', 'private', ?, '', 'bot_a', 'kazusa', 'private_pair', 'mem_s10_private_secret', '私密关联', 0.95, ?, ?)
            """,
            (
                group_ctx.session_id, now, now,
                group_ctx.session_id, now, now,
                private_ctx.session_id, now, now,
            ),
        )
        store._conn.commit()

    await store._run_sync(_seed_graph)

    engine = RetrievalEngine(
        store,
        VisibilityPolicy(),
        knowledge_graph_enabled=True,
        graph_ppr_enabled=True,
        graph_ppr_max_slots=2,
        mad_rrf_fusion_enabled=True,
    )

    # Case A: Query only mentions A ("阿哲") -> 2-hop posterior fill surfaces mem_s10_vienna (<15ms PPR)
    t0 = time.perf_counter()
    results, _blocked = await engine.search_with_diagnostics("阿哲演出曲目单", group_ctx, top_k=4)
    _elapsed_ms = (time.perf_counter() - t0) * 1000.0
    result_ids = [r.memory.id for r in results]

    assert "mem_s10_a" in result_ids
    assert "mem_s10_vienna" in result_ids
    # Privacy isolation: private_pair memory & node MUST NEVER appear in group context!
    assert "mem_s10_private_secret" not in result_ids
    assert "维也纳秘密地窖" not in engine.last_ppr_trace.get("expanded_labels", [])
    assert engine.last_ppr_trace.get("ppr_ms", 999.0) < 15.0
    assert len(engine.last_ppr_trace.get("filled_memory_ids", [])) <= 2
    vienna_res = next(r for r in results if r.memory.id == "mem_s10_vienna")
    assert vienna_res.score_breakdown and vienna_res.score_breakdown.get("ppr_fill") is True

    # Case B: Primary retrieval ALREADY covers all concepts (阿哲, 白石先生, 维也纳老琴行) -> 0 posterior graph fills!
    m_full = MemoryRecord(
        id="mem_s10_full_cover",
        scope="group",
        session_id=group_ctx.session_id,
        platform="qq",
        group_id="g100",
        owner_bot_id="bot_a",
        visibility="group_public",
        sensitivity="internal",
        lifecycle="summary",
        memory_type="conversation_summary",
        content="阿哲和白石先生周末约好一起去维也纳老琴行试琴弓",
        subject=EntityRef(kind="user", id="u1", name="阿哲"),
        metadata={"persona_id": "kazusa"},
        importance=0.9,
        confidence=0.95,
    )
    await store.insert_memory(m_full)
    results_cov, _ = await engine.search_with_diagnostics("阿哲 白石先生 维也纳老琴行", group_ctx, top_k=4)
    assert len(engine.last_ppr_trace.get("filled_memory_ids", [])) == 0
    assert engine.last_ppr_trace.get("primary_coverage_ratio", 0.0) >= 0.85
    assert any(r.memory.id == "mem_s10_full_cover" for r in results_cov)

    store.close()


# ---------------------------------------------------------------------------
# 4. S11 Group [P1]/[P2]/[BOT] Participant Anchors & relation_support_indices
# ---------------------------------------------------------------------------


def test_s11_group_participant_anchors_disambiguate_identical_nicknames():
    summarizer = MemorySummarizer()
    rows = [
        {
            "id": "ev_1",
            "scope": "group",
            "event_type": "message",
            "subject_id": "u_1001",
            "content": "我最喜欢喝宇治抹茶拿铁了",
            "occurred_at": "2026-12-12T10:00:00+08:00",
            "metadata": json.dumps({"sender_name": "小张"}),
        },
        {
            "id": "ev_2",
            "scope": "group",
            "event_type": "message",
            "subject_id": "u_2002",
            "content": "我对虾严重过敏，海鲜火锅千万别放虾",
            "occurred_at": "2026-12-12T10:02:00+08:00",
            "metadata": json.dumps({"sender_name": "小张"}),
        },
        {
            "id": "ev_3",
            "scope": "group",
            "event_type": "bot_response",
            "subject_id": "self",
            "content": "好哒，都记下来啦",
            "occurred_at": "2026-12-12T10:03:00+08:00",
            "metadata": json.dumps({"sender_name": "和纱"}),
        },
    ]

    # Prompt construction: anchors appear in dynamic_tail & JSONL, NOT static_prompt_prefix!
    prefix_1 = summarizer.static_prompt_prefix(is_group=True, has_injected_memories=False)
    static_prefix, dynamic_tail, is_group, _has_inj = summarizer._build_prompt_parts(rows, "群聊测试")
    assert is_group is True
    assert static_prefix == prefix_1
    assert "<participant_directory" in dynamic_tail
    assert "[P1] | speaker_id=u_1001 | nickname=小张" in dynamic_tail
    assert "[P2] | speaker_id=u_2002 | nickname=小张" in dynamic_tail
    assert '"speaker_anchor":"[P1]"' in dynamic_tail
    assert '"speaker_anchor":"[P2]"' in dynamic_tail
    assert '"speaker_anchor":"[BOT]"' in dynamic_tail

    # Normalize payload where LLM outputs [P1] and [P2] anchors instead of raw IDs
    raw_payload = {
        "outcome": "memory",
        "summary": "2026-12-12 上午群聊里，小张(u_1001)说最喜欢喝宇治抹茶拿铁，另一位小张(u_2002)说自己对虾严重过敏。",
        "summary_refs": ["ev_1", "ev_2"],
        "key_facts": [
            {
                "fact": "小张最喜欢喝宇治抹茶拿铁",
                "subject_ids": ["[P1]"],
                "refs": ["ev_1"],
                "evidence": [{"ref": "ev_1", "quote": "我最喜欢喝宇治抹茶拿铁了"}],
            },
            {
                "fact": "小张对虾严重过敏",
                "subject_ids": ["P2"],
                "refs": ["ev_2"],
                "evidence": [{"ref": "ev_2", "quote": "我对虾严重过敏"}],
            },
        ],
        "assertions": [
            {
                "subject": "[P1]",
                "predicate": "preference",
                "value": "喜欢喝宇治抹茶拿铁",
                "polarity": "positive",
                "durability": "stable",
                "epistemic_stance": "direct_fact",
                "about_who": "speaker_self",
                "refs": ["ev_1"],
            },
            {
                "subject": "[P2]",
                "predicate": "dietary_restriction",
                "value": "对虾严重过敏",
                "polarity": "negative",
                "durability": "stable",
                "epistemic_stance": "direct_fact",
                "about_who": "speaker_self",
                "refs": ["ev_2"],
            },
        ],
        "participants": ["[P1]", "[P2]"],
    }

    normalized = summarizer._normalize_payload(raw_payload, rows)
    assert normalized["participants"] == ["u_1001", "u_2002"]
    assert normalized["key_facts_with_refs"][0]["subject_ids"] == ["u_1001"]
    assert normalized["key_facts_with_refs"][1]["subject_ids"] == ["u_2002"]
    by_subj = {a["subject"]: a for a in normalized["assertions"]}
    assert set(by_subj.keys()) == {"u_1001", "u_2002"}
    assert "抹茶拿铁" in by_subj["u_1001"]["value"]
    assert "虾" in by_subj["u_2002"]["value"]


def test_relation_support_indices_grounding_gate():
    summarizer = MemorySummarizer()
    rows = [
        {
            "id": "ev_r1",
            "scope": "group",
            "event_type": "message",
            "subject_id": "u_a",
            "content": "阿明是我的大学室友",
            "occurred_at": "2026-12-12T10:00:00+08:00",
            "metadata": json.dumps({"sender_name": "小林"}),
        },
    ]
    kept, warnings = summarizer._normalize_assertions(
        [
            {
                "subject": "[P1]",
                "predicate": "relation",
                "value": "阿明是大学室友",
                "polarity": "positive",
                "durability": "stable",
                "refs": ["ev_r1"],
                "relation_support_indices": [0],
            },
            {
                "subject": "[P1]",
                "predicate": "relation",
                "value": "阿明是大学室友",
                "qualifier": "bad_idx",
                "polarity": "positive",
                "durability": "stable",
                "refs": ["ev_r1"],
                "relation_support_indices": [99],
            },
        ],
        rows,
        key_facts_count=1,
    )
    assert len(kept) == 1
    assert kept[0]["subject"] == "u_a"
    assert kept[0]["relation_support_indices"] == [0]
    assert any("relation_support_indices" in w for w in warnings)

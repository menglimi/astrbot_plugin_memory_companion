from __future__ import annotations

import importlib
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

if "quart" not in sys.modules:
    _quart_stub = types.ModuleType("quart")
    _quart_stub.jsonify = lambda payload=None, **kwargs: payload if payload is not None else kwargs
    _quart_stub.request = types.SimpleNamespace(args={}, method="GET")
    _quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = _quart_stub

from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SessionContext,
    memory_embedding_text_hash,
)
from astrbot_plugin_memory_companion.core.recall_trace import (
    build_score_breakdown,
    build_stage_timings,
    compute_channel_agreement_bonus,
    detect_query_intent,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi


class _FakeResponse:
    """Minimal jsonify stand-in so tests run identically with or without Quart installed."""

    status_code = 200

    def __init__(self, payload) -> None:
        self.payload = payload

    async def get_json(self):
        return self.payload


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


class _StubEmbeddingProvider:
    async def get_embedding(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0, 0.0]


class _StubRerankProvider:
    async def rerank(self, query: str, documents: list[str], top_n: int | None = None):
        return [
            {"index": idx, "relevance_score": max(0.1, 0.95 - idx * 0.25)}
            for idx in range(len(documents))
        ]


class RecallTraceScoreBreakdownAndWaterfallTests(unittest.IsolatedAsyncioTestCase):
    def _make_env(
        self,
        *,
        embedding_enabled: bool = False,
        rerank_enabled: bool = False,
    ) -> tuple[MemoryCompanionService, PluginPageApi, None]:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        cfg = {
            "retrieval": {
                "mode": "rerank" if rerank_enabled else "basic",
                "embedding_enabled": embedding_enabled,
                "embedding_provider_id": "stub-embed" if embedding_enabled else "",
                "rerank_provider_id": "stub-rerank" if rerank_enabled else "",
            },
            "visibility": {
                "allow_self_timeline_everywhere": True,
                "allow_group_public_in_private": False,
                "enable_acl_rules": True,
                "hide_pending_review": True,
            },
            "context_orchestration": {"enabled": True},
            "memory_tools": {"enable_query_progress": False},
        }
        service = MemoryCompanionService(
            context=None,
            config=cfg,
            plugin_root=ROOT,
            data_dir=Path(tmp.name),
        )
        self.addCleanup(service.close)
        if embedding_enabled:
            stub_embed = _StubEmbeddingProvider()
            service._resolve_embedding_provider = AsyncMock(return_value=(stub_embed, "stub-embed"))
        if rerank_enabled:
            stub_rerank = _StubRerankProvider()
            service._resolve_rerank_provider = AsyncMock(return_value=(stub_rerank, "stub-rerank"))
        plugin = types.SimpleNamespace(service=service, context=None, config=cfg)
        return service, PluginPageApi(plugin), None

    async def _post_search(self, api: PluginPageApi, _app, body: dict) -> tuple[int, dict]:
        fake_req = types.SimpleNamespace(
            args={},
            method="POST",
            headers={},
            remote_addr="127.0.0.1",
            get_json=AsyncMock(return_value=body),
        )
        with patch.object(page_api_module, "request", fake_req), patch.object(
            page_api_module, "jsonify", side_effect=_fake_jsonify
        ):
            resp = await api.search()
        if isinstance(resp, tuple):
            resp_obj, status = resp[0], int(resp[1])
        else:
            resp_obj, status = resp, int(getattr(resp, "status_code", 200))
        return status, await resp_obj.get_json()

    def test_detect_query_intent_adaptive_weights(self) -> None:
        # Zero-wordlist structured / statistical / embedding-confidence intent detection
        person = detect_query_intent("林知夏", target_person_active=True)
        self.assertEqual(person.kind, "person_relation")
        self.assertGreater(person.weights.graph, 1.2)

        person_evidence = detect_query_intent(
            "任意语言查询",
            channel_evidence={"graph": 0.72, "vector": 0.30, "bm25": 0.25, "time": 0.0},
        )
        self.assertEqual(person_evidence.kind, "person_relation")

        time_ev = detect_query_intent("任意时间查询", time_intent_active=True)
        self.assertEqual(time_ev.kind, "time_event")
        self.assertGreater(time_ev.weights.time, 1.2)

        concept = detect_query_intent(
            "手冲方案偏好",
            channel_evidence={"vector": 0.84, "bm25": 0.35, "graph": 0.0, "time": 0.0},
        )
        self.assertEqual(concept.kind, "conceptual")
        self.assertGreater(concept.weights.vector, 1.2)
        self.assertGreater(concept.weights.bm25, 1.0)

        # Raw text with no structured/statistical/embedding signals stays balanced (zero wordlists!)
        balanced = detect_query_intent("林知夏和她朋友昨天为什么推荐蓝山手冲咖啡")
        self.assertEqual(balanced.kind, "balanced")
        self.assertEqual(balanced.weights.as_dict(), {"bm25": 1.0, "vector": 1.0, "graph": 1.0, "time": 1.0})

    def test_multi_channel_agreement_bonus_bounded_and_monotonic(self) -> None:
        self.assertEqual(compute_channel_agreement_bonus(frozenset()), 0.0)
        self.assertEqual(compute_channel_agreement_bonus(frozenset({"bm25"})), 0.0)
        two_ch = compute_channel_agreement_bonus(frozenset({"bm25", "vector"}))
        three_ch = compute_channel_agreement_bonus(frozenset({"bm25", "vector", "graph"}))
        self.assertGreater(two_ch, 0.0)
        self.assertGreater(three_ch, two_ch)
        self.assertLessEqual(three_ch, 0.15)

    def test_intent_adaptive_weighting_and_agreement_in_scoring_engine(self) -> None:
        service, _api, _app = self._make_env(embedding_enabled=True)
        now_iso = datetime.now(timezone.utc).isoformat()
        mem = MemoryRecord(
            id="mem_trace_unit",
            memory_type="stable_fact",
            subject=EntityRef(kind="user", id="u_demo", name="林知夏"),
            scope="private",
            session_id="qq:FriendMessage:u_demo",
            platform="qq",
            visibility="private_pair",
            lifecycle="stable_memory",
            content="林知夏和朋友陈安周末在画廊讨论手冲咖啡方案。",
            importance=0.80,
            confidence=0.85,
            occurred_at=now_iso,
            created_at=now_iso,
        ).ensure_defaults()
        ctx = SessionContext(scope="private", user_id="u_demo", session_id="qq:FriendMessage:u_demo", platform="qq")
        engine = RetrievalEngine(
            service.store,
            VisibilityPolicy(admin_read_all=True, enable_acl_rules=False),
            retrieval_mode="basic",
            embedding_enabled=True,
            embedding_score_threshold=0.34,
        )
        term_stats = {"林知夏": 1.4, "咖啡": 1.2, "画廊": 1.5}

        # Person/relation intent boosts graph contribution over balanced query
        bd_balanced: dict = {}
        score_balanced, _ = engine._score(
            mem,
            ["林知夏", "咖啡"],
            ctx,
            {"query_text": "林知夏 咖啡", "exact_phrases": [], "min_hits": 1, "intent_profile": detect_query_intent("林知夏 咖啡")},
            term_stats,
            vector_score=0.82,
            route_families=frozenset({"lexical", "vector"}),
            graph_terms=frozenset({"画廊", "陈安"}),
            out_breakdown=bd_balanced,
        )
        bd_person: dict = {}
        score_person, _ = engine._score(
            mem,
            ["林知夏", "咖啡"],
            ctx,
            {
                "query_text": "林知夏的朋友关系是谁",
                "exact_phrases": [],
                "min_hits": 1,
                "intent_profile": detect_query_intent("林知夏", target_person_active=True),
            },
            term_stats,
            vector_score=0.82,
            route_families=frozenset({"lexical", "vector"}),
            graph_terms=frozenset({"画廊", "陈安"}),
            out_breakdown=bd_person,
        )
        self.assertGreater(bd_person["graph"], bd_balanced["graph"])
        self.assertGreater(score_person, score_balanced)
        self.assertEqual(bd_person["channels"], ["bm25", "graph", "vector"])
        self.assertGreater(bd_person["agreement_bonus"], 0.0)
        self.assertGreater(bd_person["intent_boost"], 0.0)

        # Conceptual intent boosts vector & bm25 over balanced
        bd_concept: dict = {}
        engine._score(
            mem,
            ["林知夏", "咖啡"],
            ctx,
            {
                "query_text": "手冲方案偏好",
                "exact_phrases": [],
                "min_hits": 1,
                "intent_profile": detect_query_intent(
                    "手冲方案偏好",
                    channel_evidence={"vector": 0.82, "bm25": 0.30, "graph": 0.0, "time": 0.0},
                ),
            },
            term_stats,
            vector_score=0.82,
            route_families=frozenset({"lexical", "vector"}),
            graph_terms=frozenset(),
            out_breakdown=bd_concept,
        )
        self.assertGreater(bd_concept["vector"], bd_balanced["vector"])
        self.assertGreater(bd_concept["bm25"], bd_balanced["bm25"])

        # Triple-channel agreement beats single-channel score
        bd_single: dict = {}
        score_single, _ = engine._score(
            mem,
            ["林知夏", "咖啡"],
            ctx,
            {"query_text": "林知夏 咖啡", "exact_phrases": [], "min_hits": 1, "intent_profile": detect_query_intent("林知夏 咖啡")},
            term_stats,
            vector_score=0.0,
            route_families=frozenset({"lexical"}),
            graph_terms=frozenset(),
            out_breakdown=bd_single,
        )
        self.assertEqual(bd_single["agreement_bonus"], 0.0)
        self.assertGreater(bd_balanced["agreement_bonus"], 0.0)
        self.assertGreater(score_balanced, score_single)

    async def test_search_api_surfaces_score_breakdown_stage_timings_rerank_and_cache(self) -> None:
        service, api, app = self._make_env(embedding_enabled=True, rerank_enabled=True)
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        mem_hit = MemoryRecord(
            id="mem_trace_hit_1",
            memory_type="stable_fact",
            subject=EntityRef(kind="user", id="u_trace_1", name="苏禾"),
            scope="private",
            session_id="qq:FriendMessage:u_trace_1",
            platform="qq",
            visibility="private_pair",
            lifecycle="stable_memory",
            content="苏禾偏好耶加雪菲手冲咖啡，习惯周末看建筑展。",
            importance=0.88,
            confidence=0.90,
            occurred_at=now_iso,
            created_at=now_iso,
        ).ensure_defaults()
        mem_expired = MemoryRecord(
            id="mem_trace_exp_2",
            memory_type="stable_fact",
            subject=EntityRef(kind="user", id="u_trace_1", name="苏禾"),
            scope="private",
            session_id="qq:FriendMessage:u_trace_1",
            platform="qq",
            visibility="private_pair",
            lifecycle="stable_memory",
            valid_to=(now - timedelta(days=2)).isoformat(),
            content="苏禾过期提醒：手冲咖啡展览已结束。",
            importance=0.92,
            confidence=0.92,
            occurred_at=now_iso,
            created_at=now_iso,
        ).ensure_defaults()

        for rec in (mem_hit, mem_expired):
            await service.store.insert_memory(rec)
            stored = await service.store.get_memory(rec.id)
            assert stored is not None
            await service.store.upsert_memory_embedding(
                memory_id=rec.id,
                provider_id="stub-embed",
                vector=[1.0, 0.0, 0.0, 0.0],
                text_hash=memory_embedding_text_hash(stored),
            )

        status1, data1 = await self._post_search(
            api,
            app,
            {"query": "为什么推荐耶加雪菲手冲咖啡偏好", "context_mode": "all", "top_k": 6},
        )
        self.assertEqual(status1, 200)
        # Lifecycle gate still blocks expired memory despite matching channels
        hit_ids = [row["id"] for row in data1["results"]]
        self.assertEqual(hit_ids, ["mem_trace_hit_1"])

        sb = data1["results"][0]["score_breakdown"]
        for key in (
            "bm25",
            "vector",
            "graph",
            "rerank",
            "time_decay",
            "agreement_bonus",
            "intent_boost",
            "final_score",
            "channels",
            "intent",
            "decay_factor",
        ):
            self.assertIn(key, sb)
        self.assertGreater(sb["bm25"], 0.0)
        self.assertGreater(sb["vector"], 0.0)
        self.assertGreater(sb["rerank"], 0.0)
        self.assertGreater(sb["agreement_bonus"], 0.0)
        self.assertEqual(sb["intent"], "conceptual")
        self.assertIn("rerank", sb["channels"])

        timings = data1["stage_timings_ms"]
        self.assertEqual(timings, data1["retrieval"]["stage_timings_ms"])
        for tkey in (
            "prefilter_ms",
            "fts_ms",
            "vector_ms",
            "graph_ms",
            "rerank_ms",
            "budget_ms",
            "total_ms",
        ):
            self.assertIn(tkey, timings)
            self.assertGreaterEqual(timings[tkey], 0.0)
        self.assertGreaterEqual(timings["total_ms"], max(timings["fts_ms"], timings["vector_ms"]))
        self.assertEqual(data1["retrieval"]["intent_profile"]["kind"], "conceptual")

        # Second identical search hits retrieval cache and preserves score_breakdown + stage_timings_ms
        status2, data2 = await self._post_search(
            api,
            app,
            {"query": "为什么推荐耶加雪菲手冲咖啡偏好", "context_mode": "all", "top_k": 6},
        )
        self.assertEqual(status2, 200)
        self.assertEqual(data2["retrieval"]["cache"], "hit")
        self.assertEqual(data2["stage_timings_ms"], timings)
        self.assertEqual(data2["results"][0]["score_breakdown"]["intent"], "conceptual")
        self.assertGreater(data2["results"][0]["score_breakdown"]["rerank"], 0.0)

    def test_recall_trace_hot_path_overhead_is_negligible(self) -> None:
        iterations = 1000
        started = time.perf_counter()
        for _ in range(iterations):
            intent = detect_query_intent("林知夏的朋友关系怎么样？")
            bonus = compute_channel_agreement_bonus(frozenset({"bm25", "vector", "graph"}))
            build_score_breakdown(
                bm25=0.41,
                vector=0.32,
                graph=0.14,
                rerank=0.0,
                time_decay=0.05,
                agreement_bonus=bonus,
                intent_boost=0.05,
                final_score=0.97,
                channels=("bm25", "vector", "graph"),
                intent=intent.kind,
            )
            build_stage_timings(
                prefilter_ms=0.8,
                fts_ms=3.2,
                vector_ms=4.5,
                graph_ms=1.1,
                rerank_ms=0.0,
                budget_ms=0.4,
                total_ms=7.0,
            )
        per_call_ms = ((time.perf_counter() - started) * 1000.0) / iterations
        self.assertLess(per_call_ms, 0.2, f"Recall trace overhead {per_call_ms:.4f}ms exceeded 0.2ms budget")


if __name__ == "__main__":
    unittest.main()

"""Tests for Memory Microscope live recall traces, unified Lineage drawer, guardrailed Auto-Tuner, and WAL health."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:  # pragma: no cover
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion import page_api as page_api_module
from astrbot_plugin_memory_companion.core.commands import MemoryCompanionCommandHandler
from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.memory_lineage import build_memory_lineage_sync
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, memory_embedding_text_hash
from astrbot_plugin_memory_companion.core.recall_trace_buffer import get_service_trace_buffer
from astrbot_plugin_memory_companion.core.retrieval_auto_tuner import (
    AutoTunerBusyError,
    RetrievalAutoTunerService,
    _synthetic_text_vector,
    evaluate_guardrail_verdict,
)
from astrbot_plugin_memory_companion.core.store import MemoryStore


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code


class _TrackingLock:
    """RLock wrapper that records whether the lock is currently held on the calling thread."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.depth = 0

    def __enter__(self):
        self._lock.acquire()
        self.depth += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        self.depth -= 1
        self._lock.release()
        return False


class _LockedConnProxy:
    """Proxy asserting that every SQLite execute happens while lock is held."""

    def __init__(self, conn, lock: _TrackingLock) -> None:
        self._conn = conn
        self._lock = lock

    def execute(self, *args, **kwargs):
        if self._lock.depth <= 0:
            raise AssertionError("Unsynchronized SQLite execute outside store lock!")
        return self._conn.execute(*args, **kwargs)


class MicroscopeLineageAutoTunerTests(unittest.IsolatedAsyncioTestCase):
    async def test_auto_tuner_guardrail_real_store_modes_schema_keys_sentinel_and_concurrency(self) -> None:
        # 1. <=1% guardrail verdict logic
        veto = evaluate_guardrail_verdict(
            {"recall_at_5": 0.90, "mrr": 0.85, "quality_score": 0.875, "p95_latency_ms": 15.0},
            {"recall_at_5": 0.88, "mrr": 0.84, "quality_score": 0.860, "p95_latency_ms": 10.0},
        )
        self.assertTrue(veto["vetoed"])
        self.assertTrue(veto["rolled_back"])
        self.assertFalse(veto["can_apply"])
        self.assertIn("超过 1%", veto["reason_zh"])

        safe = evaluate_guardrail_verdict(
            {"recall_at_5": 0.85, "mrr": 0.80, "quality_score": 0.825, "p95_latency_ms": 18.0},
            {"recall_at_5": 0.85, "mrr": 0.80, "quality_score": 0.825, "p95_latency_ms": 12.0},
        )
        self.assertFalse(safe["vetoed"])
        self.assertTrue(safe["can_apply"])

        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        schema_ra_keys = set((schema.get("retrieval_advanced") or {}).get("items", {}).keys())

        # 2. Real-store read-only benchmark (zero access_count mutation) + real vector path + mode grid differentiation
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "real_tuner.db")
            store.initialize()
            try:
                seed_contents = [
                    ("rt_1", "喜欢周末去湖边骑行并喝一杯无糖燕麦拿铁。"),
                    ("rt_2", "约定周四下午三点去口腔诊所做年度牙齿复查。"),
                    ("rt_3", "对海鲜甲壳类过敏，吃火锅绝不放虾滑和蟹棒。"),
                    ("rt_4", "最近用 Rust 写音频合成器，偏好静音红轴键盘。"),
                    ("rt_5", "养了一只叫芝麻的英短猫咪，最喜欢追小鱼干。"),
                    ("rt_6", "计划秋天去京都岚山拍摄清晨杉木林和红叶胶片。"),
                ]
                for mid, content in seed_contents:
                    rec = MemoryRecord(
                        id=mid,
                        scope="private",
                        session_id="qq:FriendMessage:u_real",
                        platform="qq",
                        owner_bot_id="b_real",
                        visibility="private_pair",
                        lifecycle="summary",
                        memory_type="conversation_summary",
                        content=content,
                        subject=EntityRef(kind="user", id="u_real", name="林晴"),
                        importance=0.85,
                        confidence=0.92,
                    )
                    await store.insert_memory(rec)
                    await store.upsert_memory_embedding(
                        memory_id=rec.id,
                        provider_id="local_vec_real",
                        text_hash=memory_embedding_text_hash(rec, max_chars=1200),
                        vector=_synthetic_text_vector(rec.content, dim=32),
                    )

                raw_cfg: dict = {"retrieval_advanced": {"mmr_redundancy_weight": 0.35}}
                service = SimpleNamespace(
                    store=store,
                    config=ConfigView(raw_cfg),
                    refresh_performance_tuning=lambda: {},
                )
                tuner = RetrievalAutoTunerService()

                run_quick = await tuner.probe(service, mode="quick")
                self.assertEqual("real_store", run_quick["corpus_source"])
                self.assertTrue(run_quick["vector_exercised"])
                self.assertGreaterEqual(run_quick["sample_count"], 4)
                self.assertEqual(4, run_quick["trials_evaluated"])

                run_std = await tuner.probe(service, mode="standard")
                self.assertEqual(10, run_std["trials_evaluated"])

                run_deep = await tuner.probe(service, mode="deep")
                self.assertEqual(18, run_deep["trials_evaluated"])

                # Verify read-only benchmark did NOT mutate access_count
                with store._lock:
                    counts = [
                        int(r[0] or 0)
                        for r in store._conn.execute("SELECT access_count FROM memories").fetchall()
                    ]
                self.assertTrue(all(c == 0 for c in counts), f"Auto-tuner must not mutate access_count: {counts}")

                # Apply and verify ONLY real schema-declared keys are persisted (ZERO phantom keys!)
                applied = await tuner.apply(service, run_id=run_deep["run_id"])
                self.assertTrue(applied["applied"])
                persisted_keys = set(raw_cfg["retrieval_advanced"].keys())
                for phantom in ("bm25_k1", "bm25_b", "mad_rrf_blend"):
                    self.assertNotIn(phantom, persisted_keys)
                self.assertTrue(
                    persisted_keys <= schema_ra_keys,
                    f"Unexpected non-schema keys persisted: {persisted_keys - schema_ra_keys}",
                )

                rolled = await tuner.rollback(service)
                self.assertTrue(rolled["rolled_back"])
                self.assertEqual(0.35, raw_cfg["retrieval_advanced"]["mmr_redundancy_weight"])
                self.assertEqual({"mmr_redundancy_weight"}, set(raw_cfg["retrieval_advanced"].keys()))
            finally:
                store.close()

        # 3. Graceful synthetic fallback on empty DB
        with tempfile.TemporaryDirectory() as tmp:
            empty_store = MemoryStore(Path(tmp) / "empty.db")
            empty_store.initialize()
            try:
                empty_cfg: dict = {"retrieval_advanced": {}}
                empty_service = SimpleNamespace(
                    store=empty_store,
                    config=ConfigView(empty_cfg),
                    refresh_performance_tuning=lambda: {},
                )
                tuner_fb = RetrievalAutoTunerService()
                fb_run = await tuner_fb.probe(empty_service, mode="quick")
                self.assertEqual("synthetic_fallback", fb_run["corpus_source"])
                self.assertTrue(fb_run["vector_exercised"])
                self.assertIn("脱敏", fb_run["corpus_label_zh"])
            finally:
                empty_store.close()

        # 4. Rollback faithfully preserves sq8_coarse_top_k=0 sentinel (never corrupted to 128) + >1% veto
        sentinel_cfg = {
            "retrieval_advanced": {
                "mmr_redundancy_weight": 0.35,
                "sq8_quantization_mode": "auto",
                "sq8_coarse_top_k": 0,
            }
        }
        sentinel_service = SimpleNamespace(
            config=ConfigView(sentinel_cfg),
            refresh_performance_tuning=lambda: {},
        )
        tuner_s = RetrievalAutoTunerService()

        async def _degrading_eval(p):
            if p.get("mmr_redundancy_weight") == 0.99:
                return {"recall_at_5": 0.70, "mrr": 0.70, "quality_score": 0.70, "p95_latency_ms": 8.0, "params": p}
            return {"recall_at_5": 0.90, "mrr": 0.90, "quality_score": 0.90, "p95_latency_ms": 12.0, "params": p}

        vetoed_run = await tuner_s.probe(
            sentinel_service,
            evaluator=_degrading_eval,
            candidate_params={"mmr_redundancy_weight": 0.99},
        )
        self.assertTrue(vetoed_run["vetoed"])
        refused = await tuner_s.apply(sentinel_service, run_id=vetoed_run["run_id"])
        self.assertFalse(refused["applied"])
        self.assertEqual(0, sentinel_cfg["retrieval_advanced"]["sq8_coarse_top_k"])

        async def _improving_eval(p):
            if p.get("sq8_coarse_top_k") == 64:
                return {"recall_at_5": 0.92, "mrr": 0.91, "quality_score": 0.915, "p95_latency_ms": 7.0, "params": p}
            return {"recall_at_5": 0.90, "mrr": 0.90, "quality_score": 0.90, "p95_latency_ms": 12.0, "params": p}

        ok_run = await tuner_s.probe(
            sentinel_service,
            evaluator=_improving_eval,
            candidate_params={"sq8_quantization_mode": "sq8_rerank", "sq8_coarse_top_k": 64},
        )
        self.assertFalse(ok_run["vetoed"])
        self.assertEqual(0, ok_run["rollback_snapshot"]["sq8_coarse_top_k"])
        await tuner_s.apply(sentinel_service, run_id=ok_run["run_id"])
        self.assertEqual(64, sentinel_cfg["retrieval_advanced"]["sq8_coarse_top_k"])
        await tuner_s.rollback(sentinel_service)
        self.assertEqual(0, sentinel_cfg["retrieval_advanced"]["sq8_coarse_top_k"])
        self.assertEqual("auto", sentinel_cfg["retrieval_advanced"]["sq8_quantization_mode"])

        # 5. Async concurrency guard (rejects concurrent probe with AutoTunerBusyError / HTTP 409)
        gate = asyncio.Event()
        started = asyncio.Event()

        async def _slow_eval(p):
            started.set()
            await gate.wait()
            return {"recall_at_5": 0.9, "mrr": 0.9, "quality_score": 0.9, "p95_latency_ms": 10.0, "params": p}

        tuner_c = RetrievalAutoTunerService()
        task1 = asyncio.create_task(tuner_c.probe(sentinel_service, evaluator=_slow_eval, candidate_params={"mmr_redundancy_weight": 0.30}))
        await started.wait()
        with self.assertRaises(AutoTunerBusyError):
            await tuner_c.probe(sentinel_service, evaluator=_slow_eval)

        api_c = page_api_module.PluginPageApi(SimpleNamespace(service=sentinel_service, context=SimpleNamespace(), terminated=False))
        sentinel_service._retrieval_auto_tuner = tuner_c
        with patch.object(api_c, "_dashboard_admin_state", return_value="allowed"), patch.object(
            page_api_module, "jsonify", side_effect=lambda p=None, **kw: _FakeResponse(p or kw)
        ):
            req_busy = SimpleNamespace(args={}, method="POST", get_json=AsyncMock(return_value={"action": "probe", "mode": "quick"}))
            with patch.object(page_api_module, "request", req_busy):
                resp_busy = await api_c.performance_auto_tune()
            self.assertEqual(409, resp_busy.status_code)
        gate.set()
        await task1

    async def test_trace_cli_strict_session_isolation_and_admin_gating(self) -> None:
        sess_a = "qq:FriendMessage:user_a"
        sess_b = "qq:GroupMessage:group_b"
        service = SimpleNamespace(
            identity=SimpleNamespace(resolve_event_context=AsyncMock()),
        )
        buf = get_service_trace_buffer(service)
        entry_a = buf.record(
            kind="auto_recall",
            session_id=sess_a,
            scope="private",
            query="私聊秘密话题",
            selected_ids=["mem_secret_a"],
            stage_timings_ms={"fts_ms": 2.0, "total_ms": 5.0},
            include_preview=True,
        )
        handler = MemoryCompanionCommandHandler(service, "2.7.0")

        # 1. MEMBER in session B (no traces in B) must NEVER fall back to global / leak session A
        service.identity.resolve_event_context.return_value = SimpleNamespace(session_id=sess_b)
        member_ev = SimpleNamespace(is_admin=lambda: False, is_group_admin=True, role="owner")
        list_b = await handler.trace(member_ev)
        self.assertNotIn(entry_a.trace_id, list_b)
        self.assertIn("当前会话还没有召回追踪记录", list_b)

        # 2. MEMBER (even group owner/admin) querying session A's trace_id directly is blocked
        cross_id = await handler.trace(member_ev, trace_id=entry_a.trace_id)
        self.assertIn("未找到追踪记录", cross_id)
        self.assertNotIn("私聊秘密话题", cross_id)
        self.assertNotIn("mem_secret_a", cross_id)

        # 3. MEMBER with empty session_id fails closed
        service.identity.resolve_event_context.return_value = SimpleNamespace(session_id="")
        empty_sess = await handler.trace(member_ev)
        self.assertNotIn(entry_a.trace_id, empty_sess)
        self.assertIn("未找到追踪记录", await handler.trace(member_ev, trace_id=entry_a.trace_id))

        # 4. MEMBER in session A CAN view their own session's trace list & detail
        service.identity.resolve_event_context.return_value = SimpleNamespace(session_id=sess_a)
        own_list = await handler.trace(member_ev)
        self.assertIn(entry_a.trace_id, own_list)
        own_detail = await handler.trace(member_ev, trace_id=entry_a.trace_id)
        self.assertIn(entry_a.trace_id, own_detail)
        self.assertIn("mem_secret_a", own_detail)

        # 5. Verified AstrBot bot ADMIN CAN inspect cross-session trace_id and global fallback
        service.identity.resolve_event_context.return_value = SimpleNamespace(session_id=sess_b)
        admin_ev = SimpleNamespace(is_admin=lambda: True, role="admin")
        admin_list = await handler.trace(admin_ev)
        self.assertIn(entry_a.trace_id, admin_list)
        self.assertIn("管理员视角", admin_list)
        admin_detail = await handler.trace(admin_ev, trace_id=entry_a.trace_id)
        self.assertIn(entry_a.trace_id, admin_detail)
        self.assertIn("mem_secret_a", admin_detail)

    async def test_memory_lineage_real_injection_logs_like_escaping_locking_kg_and_display_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "lineage.db")
            store.initialize()
            try:
                await store.insert_memory(
                    MemoryRecord(
                        id="mem_old_1",
                        scope="private",
                        session_id="qq:FriendMessage:u1",
                        platform="qq",
                        owner_bot_id="b1",
                        visibility="private_pair",
                        lifecycle="summary",
                        memory_type="conversation_summary",
                        content="以前喜欢喝美式咖啡",
                    )
                )
                await store.insert_memory(
                    MemoryRecord(
                        id="mem_1",
                        scope="private",
                        session_id="qq:FriendMessage:u1",
                        platform="qq",
                        owner_bot_id="b1",
                        visibility="private_pair",
                        lifecycle="summary",
                        memory_type="conversation_summary",
                        content="现在每天早上喝无糖抹茶拿铁",
                        supersedes_id="mem_old_1",
                        metadata={
                            "linked_assertion_refs": [
                                {"assertion_id": "a1", "dimension": "preference", "claim": "喜欢无糖抹茶拿铁", "status": "active"}
                            ]
                        },
                    )
                )
                await store.insert_memory(
                    MemoryRecord(
                        id="mem_10",
                        scope="private",
                        session_id="qq:FriendMessage:u1",
                        platform="qq",
                        owner_bot_id="b1",
                        visibility="private_pair",
                        lifecycle="summary",
                        memory_type="conversation_summary",
                        content="周末去城南植物园散步",
                    )
                )
                await store.insert_memory(
                    MemoryRecord(
                        id="mem_%_lit",
                        scope="private",
                        session_id="qq:FriendMessage:u1",
                        platform="qq",
                        owner_bot_id="b1",
                        visibility="private_pair",
                        lifecycle="summary",
                        memory_type="conversation_summary",
                        content="包含通配符 ID 的测试记忆",
                    )
                )
                await store.insert_memory(
                    MemoryRecord(
                        id="mem_X_lit",
                        scope="private",
                        session_id="qq:FriendMessage:u1",
                        platform="qq",
                        owner_bot_id="b1",
                        visibility="private_pair",
                        lifecycle="summary",
                        memory_type="conversation_summary",
                        content="容易被未转义 LIKE 误命中的记忆",
                    )
                )

                # Insert real injection_logs rows using real columns (query, selected_memory_ids)
                with store._lock:
                    store._conn.execute(
                        "INSERT INTO injection_logs(id, session_id, user_id, bot_id, scope, query, selected_memory_ids, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        ("inj_1", "qq:FriendMessage:u1", "u1", "b1", "private", "早上喝什么抹茶拿铁", json.dumps(["mem_1"]), "2026-12-27T10:00:00Z"),
                    )
                    store._conn.execute(
                        "INSERT INTO injection_logs(id, session_id, user_id, bot_id, scope, query, selected_memory_ids, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        ("inj_10", "qq:FriendMessage:u1", "u1", "b1", "private", "植物园和误匹配校验", json.dumps(["mem_10", "mem_X_lit"]), "2026-12-27T11:00:00Z"),
                    )
                    # Insert identities + memory_person_links to verify display_name resolution
                    store._conn.execute(
                        "INSERT INTO identities(id, platform, entity_kind, entity_id, display_name, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        ("ident_u1", "qq", "user", "u1", "小夏", "2026-12-27T09:00:00Z"),
                    )
                    store._conn.execute(
                        "INSERT INTO memory_person_links(memory_id, user_id, bot_id, platform, scope, link_role, fact_excerpt, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("mem_1", "u1", "b1", "qq", "private", "subject", "每天早上喝无糖抹茶拿铁", "2026-12-27T09:00:00Z", "2026-12-27T09:00:00Z"),
                    )
                    # Insert active & rejected KG edges
                    store._conn.execute(
                        "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id) VALUES (?, ?, ?, ?, ?, ?)",
                        ("kn_u1", "person", "u1", "小夏", "private", "qq:FriendMessage:u1"),
                    )
                    store._conn.execute(
                        "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id) VALUES (?, ?, ?, ?, ?, ?)",
                        ("kn_latte", "topic", "matcha_latte", "无糖抹茶拿铁", "private", "qq:FriendMessage:u1"),
                    )
                    store._conn.execute(
                        "INSERT INTO knowledge_nodes(id, node_type, node_key, label, scope, session_id) VALUES (?, ?, ?, ?, ?, ?)",
                        ("kn_bad", "topic", "rejected_topic", "已作废关系", "private", "qq:FriendMessage:u1"),
                    )
                    store._conn.execute(
                        "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, source_memory_id, confidence, review_status) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        ("ke_ok", "kn_u1", "kn_latte", "喜欢", "mem_1", 0.92, "auto"),
                    )
                    store._conn.execute(
                        "INSERT INTO knowledge_edges(id, source_node_id, target_node_id, relation_type, source_memory_id, confidence, review_status) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        ("ke_rej", "kn_u1", "kn_bad", "误连", "mem_1", 0.4, "rejected"),
                    )
                    store._conn.commit()

                # Verify real injection_logs citations, LIKE escaping, active KG filter, and display_name resolution
                lin_1 = build_memory_lineage_sync(store, "mem_1")
                self.assertIsNotNone(lin_1)
                self.assertEqual("mem_old_1", lin_1["supersedes_chain"][0]["id"])
                self.assertEqual(1, len(lin_1["assertions"]))
                self.assertEqual(1, len(lin_1["recent_injection_citations"]))
                self.assertEqual("inj_1", lin_1["recent_injection_citations"][0]["log_id"])
                self.assertEqual("早上喝什么抹茶拿铁", lin_1["recent_injection_citations"][0]["query_preview"])
                # Substring mem_10 MUST NOT leak into mem_1 citations
                self.assertNotIn("inj_10", [c["log_id"] for c in lin_1["recent_injection_citations"]])
                # Display name resolved from identities instead of raw user_id
                self.assertEqual(1, len(lin_1["portrait_links"]))
                self.assertEqual("小夏", lin_1["portrait_links"][0]["display_name"])
                # Active KG edge included, rejected edge filtered out
                self.assertEqual(1, len(lin_1["knowledge_graph_edges"]))
                self.assertEqual("无糖抹茶拿铁", lin_1["knowledge_graph_edges"][0]["target"])

                # Wildcard LIKE check: mem_%_lit MUST NOT match mem_X_lit!
                lin_wild = build_memory_lineage_sync(store, "mem_%_lit")
                self.assertEqual([], lin_wild["recent_injection_citations"])
                lin_x = build_memory_lineage_sync(store, "mem_X_lit")
                self.assertEqual(["inj_10"], [c["log_id"] for c in lin_x["recent_injection_citations"]])

                # Verify ALL conn.execute calls (including entity_version_history fallback) happen strictly inside lock
                tlock = _TrackingLock()
                proxy_store = SimpleNamespace(
                    _conn=_LockedConnProxy(store._conn, tlock),
                    _lock=tlock,
                )
                with patch("astrbot_plugin_memory_companion.core.memory_lineage.list_entity_versions_sync", None):
                    lin_locked = build_memory_lineage_sync(proxy_store, "mem_1")
                self.assertIsNotNone(lin_locked)
                self.assertEqual(0, tlock.depth)

                # Verify page_api endpoints: /recall-traces, /memory/lineage, /stats wal_health, AND NO /person/pending-review dup
                service = SimpleNamespace(store=store)
                buf = get_service_trace_buffer(service)
                buf.record(
                    kind="auto_recall",
                    session_id="qq:FriendMessage:u1",
                    scope="private",
                    query="抹茶拿铁",
                    selected_ids=["mem_1"],
                    stage_timings_ms={"embedding_ms": 4.1, "fts_ms": 2.3, "total_ms": 11.5},
                    extra={
                        "sq8": {"active": True, "mode": "sq8_rerank", "total_vectors": 14640, "coarse_candidates": 64, "exact_reranked": 64, "stage1_ms": 1.4, "stage2_ms": 0.9},
                        "selected_items": [{"id": "mem_1", "memory_type": "conversation_summary", "content_preview": "喜欢抹茶", "score": 0.91}],
                    },
                )
                api = page_api_module.PluginPageApi(SimpleNamespace(service=service, context=SimpleNamespace(), terminated=False))
                self.assertFalse(hasattr(api, "person_pending_review"))
                self.assertNotIn("/person/pending-review", page_api_module.UI_ENDPOINT_EXPOSURE)
                self.assertNotIn("/person/pending-review", page_api_module.UI_WRITE_ENDPOINTS)

                with patch.object(page_api_module, "jsonify", side_effect=lambda p=None, **kw: _FakeResponse(p or kw)):
                    with patch.object(page_api_module, "request", SimpleNamespace(args={"limit": "10"}, method="GET")):
                        r_traces = await api.recall_traces()
                    self.assertEqual(200, r_traces.status_code)
                    trace = r_traces.payload["traces"][0]
                    self.assertEqual(11.5, trace["total_ms"])
                    self.assertTrue(trace["sq8"]["active"])
                    self.assertTrue(any(s["id"] == "sq8_coarse" for s in trace["stages"]))

                    with patch.object(page_api_module, "request", SimpleNamespace(args={"id": "mem_1"}, method="GET")):
                        r_lin = await api.memory_lineage()
                    self.assertEqual(200, r_lin.status_code)
                    self.assertEqual("mem_old_1", r_lin.payload["supersedes_chain"][0]["id"])
                    self.assertEqual(1, len(r_lin.payload["recent_injection_citations"]))

                    with patch.object(page_api_module, "request", SimpleNamespace(args={}, method="GET")):
                        r_stats = await api.stats()
                    self.assertEqual(200, r_stats.status_code)
                    self.assertIn("wal_health", r_stats.payload)
            finally:
                store.close()


    async def test_tool_recall_uses_per_call_stage_timings_without_shared_race_or_duplicate_trace(self) -> None:
        from astrbot_plugin_memory_companion.core.models import SearchResult, SessionContext
        from astrbot_plugin_memory_companion.core.service import MemoryCompanionService, SlotSearchOutcome

        mem = MemoryRecord(
            id="mem_tool_1",
            scope="private",
            session_id="qq:FriendMessage:u_tool",
            platform="qq",
            owner_bot_id="b1",
            visibility="private_pair",
            lifecycle="summary",
            memory_type="conversation_summary",
            content="周日晚上一起复盘项目进度",
        )
        fake_ctx = SessionContext(
            session_id="qq:FriendMessage:u_tool",
            platform="qq",
            scope="private",
            user_id="u_tool",
            bot_id="b1",
        )
        svc = MemoryCompanionService.__new__(MemoryCompanionService)
        svc.config = ConfigView({"memory_tools": {"enable_query_progress": False}})
        svc._last_stage_timings_ms = {"stale_from_other_turn_ms": 999.0}
        svc._RECALL_TOOL_MAX_JSON_CHARS = 8000
        svc.identity = SimpleNamespace(resolve_event_context=AsyncMock(return_value=fake_ctx))
        svc._normalized_session_context = lambda c: c
        svc._p5_tool_gate = AsyncMock(return_value={"allowed": True, "state": "ok", "snapshot": None})
        svc._p5_record_observed = AsyncMock()
        svc._remember_observed_refs = lambda _ev, _refs: None
        svc._memory_reconstruction_enabled = lambda _ctx: False
        svc._serialize_recall_tool_memories = lambda res, **_kw: ([{"id": r.memory.id} for r in res], False, 0)
        svc.store = SimpleNamespace(mark_accessed=AsyncMock())

        per_call_outcome = SlotSearchOutcome(
            results=[SearchResult(memory=mem, score=0.91, reason="fts_hit")],
            blocked=[],
            slot_map={"stable_memory": [SearchResult(memory=mem, score=0.91, reason="fts_hit")]},
            path_info={"evt_gate": {"allow": True, "reason": "high_relevance"}},
            blocked_index={},
            stage_timings_ms={"fts_ms": 3.2, "total_ms": 4.8},
            intent_profile={},
        )
        from astrbot_plugin_memory_companion.core.recall_trace_buffer import is_auto_recall_trace_suppressed

        suppressed_inside = []

        async def _fake_slots_with_trace(*args, **kwargs):
            suppressed_inside.append(is_auto_recall_trace_suppressed())
            return per_call_outcome

        svc.search_context_slots_with_trace = _fake_slots_with_trace

        self.assertFalse(is_auto_recall_trace_suppressed())
        res = await svc.tool_recall(SimpleNamespace(), "周日复盘")
        self.assertTrue(res["ok"])
        self.assertEqual([True], suppressed_inside)
        self.assertFalse(is_auto_recall_trace_suppressed())
        traces = get_service_trace_buffer(svc).recent(limit=10)
        self.assertEqual(1, len(traces))
        self.assertEqual("tool_recall", traces[0].kind)
        self.assertEqual({"fts_ms": 3.2, "total_ms": 4.8}, traces[0].stage_timings_ms)
        self.assertNotIn("stale_from_other_turn_ms", traces[0].stage_timings_ms)

        # Direct monkey-patch of search_context_slots must still be honored by tool_recall
        # without falling back to stale instance-level timings.
        with patch.object(
            svc,
            "search_context_slots",
            new=AsyncMock(return_value=([SearchResult(memory=mem, score=0.88, reason="patched")], [], {})),
        ) as patched_slots:
            patched_res = await svc.tool_recall(SimpleNamespace(), "抹茶蛋糕")
        patched_slots.assert_awaited_once()
        self.assertTrue(patched_res["ok"])
        self.assertEqual(1, len(patched_res["memories"]))
        latest_trace = get_service_trace_buffer(svc).recent(limit=1)[0]
        self.assertEqual("tool_recall", latest_trace.kind)
        self.assertEqual({}, latest_trace.stage_timings_ms)


if __name__ == "__main__":
    unittest.main()

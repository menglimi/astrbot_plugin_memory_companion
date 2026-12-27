"""Regression & unit tests for retrieval quality, attribution, and tool ergonomics fixes."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.context_orchestrator import RetrievalIntentBuilder
from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SearchResult,
    SessionContext,
    memory_embedding_text_hash,
)
from astrbot_plugin_memory_companion.core.reply_chain import (
    ReplyChainResolver,
    is_diagnostic_quote,
    split_primary_and_reply_text,
    strip_reply_chain_labels,
)
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.store import MemoryStore
from astrbot_plugin_memory_companion.core.target_resolver import (
    TargetRecallFilter,
    resolve_authorized_target_person,
)
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy


def _group_summary(
    mem_id: str,
    content: str,
    *,
    group_id: str = "g100",
    bot_id: str = "bot1",
    importance: float = 0.55,
    occurred_at: str = "2026-12-24T12:00:00+00:00",
    participants: list[str] | None = None,
    metadata: dict | None = None,
    memory_type: str = "conversation_summary",
    visibility: str = "group_public",
) -> MemoryRecord:
    meta = {"owner_bot_id": bot_id, **(metadata or {})}
    if participants is not None:
        meta["participant_user_ids"] = list(participants)
    return MemoryRecord(
        id=mem_id,
        memory_type=memory_type,
        subject=EntityRef(kind="bot", id=bot_id, name="Bot", role="bot"),
        object=EntityRef(kind="group", id=group_id, name="Group", role="group"),
        owner_bot_id=bot_id,
        platform="onebot_qq",
        scope="group",
        session_id=f"onebot_qq:GroupMessage:{group_id}",
        group_id=group_id,
        visibility=visibility,
        lifecycle="stable_memory",
        review_status="auto",
        validity_status="active",
        content=content,
        importance=importance,
        confidence=0.9,
        occurred_at=occurred_at,
        created_at=occurred_at,
        updated_at=occurred_at,
        metadata=meta,
    ).ensure_defaults()


class _FixedVecEmbeddingProvider:
    def __init__(self, vec: list[float]) -> None:
        self.vec = list(vec)

    async def get_embedding(self, _text: str) -> list[float]:
        return list(self.vec)


class _CaptureRerankProvider:
    model = "test/rerank"

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def rerank(self, *, query: str, documents: list[str], **_kwargs):
        self.calls.append({"query": query, "documents": list(documents)})
        return {
            "results": [
                {"index": idx, "relevance_score": max(0.05, 0.95 - idx * 0.02)}
                for idx in range(len(documents))
            ]
        }


class UniversalRecallRootFixTests(unittest.IsolatedAsyncioTestCase):
    def make_store(self) -> MemoryStore:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = MemoryStore(Path(tmp.name) / "memory.db")
        store.initialize()
        self.addCleanup(store.close)
        return store

    # ------------------------------------------------------------------
    # Reply-Chain Quote Separation & Primary-First FTS5 Budgeting
    # ------------------------------------------------------------------

    def test_reply_label_stripping_and_diagnostic_quote_detection(self) -> None:
        raw = "不然我之前给你的焦糖布丁怎么吃的 直接被引用: 少拿些莫名其妙的东西糊弄我；第2层引用: 之前的对话"
        primary, reply = split_primary_and_reply_text(raw)
        self.assertEqual("不然我之前给你的焦糖布丁怎么吃的", primary)
        self.assertNotIn("直接被引用", reply)
        self.assertNotIn("第2层引用", reply)
        self.assertIn("少拿些莫名其妙的东西糊弄我", reply)

        self.assertEqual("你好世界", strip_reply_chain_labels("[引用链上下文] 直接被引用: 你好世界"))

        # Structural diagnostic / error / stack-trace / URL detection (zero wordlist)
        self.assertTrue(
            is_diagnostic_quote(
                "Error occurred while processing agent request: Failed to download file "
                "from https URL host='gzc-download.ftn.qq.com' HTTP status code: 403"
            )
        )
        self.assertTrue(is_diagnostic_quote('Traceback: File "/app/core/run.py", line 88, in main'))
        self.assertTrue(is_diagnostic_quote("https://example.com/assets/file.bin?sig=abc&exp=123"))
        self.assertTrue(is_diagnostic_quote("status=502 retry=3 host=api.internal.local"))

        # Natural conversational quotes (including normal messages with a URL) stay eligible
        self.assertFalse(is_diagnostic_quote("少拿些莫名其妙的东西糊弄我"))
        self.assertFalse(is_diagnostic_quote("把贝多芬第九交响曲和弦谱发我一下"))
        self.assertFalse(is_diagnostic_quote("帮我看下 https://docs.python.org 这个异步锁文档怎么写"))

    async def test_intent_builder_separates_reply_context_and_prevents_fts_pollution(self) -> None:
        store = self.make_store()
        ctx = SessionContext(
            session_id="onebot_qq:GroupMessage:g100",
            scope="group",
            platform="onebot_qq",
            user_id="u1",
            group_id="g100",
            bot_id="bot1",
            message_text="我之前送的焦糖布丁好吃吗",
        )
        event = SimpleNamespace(
            memory_companion_reply_chain=[
                {"message_id": "m-q1", "depth": 1, "text": "少拿些莫名其妙的东西糊弄我"}
            ]
        )
        intent = RetrievalIntentBuilder().build(ctx, event=event)
        self.assertEqual("我之前送的焦糖布丁好吃吗", intent.query)
        self.assertEqual("少拿些莫名其妙的东西糊弄我", intent.reply_context)
        self.assertNotIn("直接被引用", intent.query)

        # Seed one true target + 12 distractors matching the unrelated quote words
        target = _group_summary(
            "mem-target-pudding",
            "平安夜晚上 u1 送来一盒焦糖布丁，我夸布丁味道很不错。",
            participants=["u1"],
            importance=0.55,
            occurred_at="2026-12-24T12:00:00+00:00",
        )
        await store.insert_memory(target)
        for idx in range(12):
            await store.insert_memory(
                _group_summary(
                    f"mem-quote-noise-{idx}",
                    f"大家在群里聊莫名其妙的东西和糊弄人的笑话 第{idx}次讨论直接被引用模板。",
                    participants=["u_other"],
                    importance=0.88,
                    occurred_at=f"2026-08-{(idx % 20) + 1:02d}T10:00:00+00:00",
                )
            )

        rerank_prov = _CaptureRerankProvider()
        engine = RetrievalEngine(
            store,
            VisibilityPolicy(enable_acl_rules=False),
            retrieval_mode="rerank",
            rerank_provider=rerank_prov,
            rerank_provider_id="test_rerank",
            embedding_enabled=False,
            knowledge_graph_enabled=False,
        )

        # Works identically for BOTH structured reply_context AND raw legacy inline "直接被引用:" strings!
        for raw_query, rctx in (
            (intent.query, intent.reply_context),
            (f"{intent.query} 直接被引用: {intent.reply_context}", ""),
        ):
            ranked, _blocked = await engine._rank_candidates(raw_query, ctx, reply_context=rctx)
            self.assertGreater(len(ranked), 0)
            self.assertEqual("mem-target-pudding", ranked[0].memory.id)
            self.assertNotIn("mem-quote-noise-0", [item.memory.id for item in ranked[:5]])

        # Cross-encoder rerank still sees clean reply context without synthetic "直接被引用:" label
        await engine.search_with_diagnostics(intent.query, ctx, top_k=3, reply_context=intent.reply_context)
        self.assertEqual(1, len(rerank_prov.calls))
        rerank_query = rerank_prov.calls[0]["query"]
        self.assertIn("焦糖布丁", rerank_query)
        self.assertIn("少拿些莫名其妙的东西糊弄我", rerank_query)
        self.assertNotIn("直接被引用", rerank_query)

    async def test_sparse_deictic_reply_borrows_bounded_clean_quote_but_ignores_http_error_quote(self) -> None:
        store = self.make_store()
        await store.insert_memory(
            _group_summary(
                "mem-beethoven",
                "群里之前分享了贝多芬第九交响曲的黑胶录音。",
                participants=["u1"],
            )
        )
        await store.insert_memory(
            _group_summary(
                "mem-http-noise",
                "之前排查过 download request agent error status 403 问题。",
                participants=["u1"],
            )
        )
        engine = RetrievalEngine(
            store,
            VisibilityPolicy(enable_acl_rules=False),
            retrieval_mode="basic",
            embedding_enabled=False,
            knowledge_graph_enabled=False,
        )
        ctx = SessionContext(
            session_id="onebot_qq:GroupMessage:g100",
            scope="group",
            platform="onebot_qq",
            user_id="u1",
            group_id="g100",
            bot_id="bot1",
        )

        # 1) Sparse primary ("再来点") borrows clean non-diagnostic quote terms (<= 4) and recalls Beethoven!
        results_clean = await engine.search(
            "再来点",
            ctx,
            top_k=5,
            reply_context="把贝多芬第九交响曲黑胶录音发我听听",
        )
        self.assertIn("mem-beethoven", [item.memory.id for item in results_clean])

        # 2) Sparse primary with HTTP 403 error quote does NOT borrow error tokens!
        ranked_diag, _ = await engine._rank_candidates(
            "(╥﹏╥)",
            ctx,
            reply_context="Error occurred while processing agent request: Failed to download file from https URL host='gzc.qq.com' HTTP status code: 403",
        )
        self.assertEqual(0, engine._rank_path_info.get("fts_candidates", 0))
        self.assertTrue(
            all("bm25=" not in item.reason and "hits=0" not in item.reason for item in ranked_diag)
        )
        # With KG enabled (default runtime), empty diagnostic quote produces zero false matches
        engine_kg = RetrievalEngine(
            store,
            VisibilityPolicy(enable_acl_rules=False),
            retrieval_mode="basic",
            embedding_enabled=False,
            knowledge_graph_enabled=True,
        )
        results_diag = await engine_kg.search(
            "(╥﹏╥)",
            ctx,
            top_k=5,
            reply_context="Error occurred while processing agent request: Failed to download file from https URL host='gzc.qq.com' HTTP status code: 403",
        )
        self.assertNotIn("mem-http-noise", [item.memory.id for item in results_diag])

    # ------------------------------------------------------------------
    # Recency-Balanced Dual-Slice current_window + Cohort-Fair Prior
    # ------------------------------------------------------------------

    async def test_dual_slice_current_window_and_cohort_fair_importance(self) -> None:
        store = self.make_store()
        # 24 legacy uncalibrated high-importance memories (Aug 2026, imp=0.88..0.92)
        for i in range(24):
            await store.insert_memory(
                _group_summary(
                    f"legacy-{i:02d}",
                    f"八月旧聊天记录 {i} 顺便提了一句甜品话题。",
                    importance=0.90,
                    occurred_at=f"2026-08-{(i % 20) + 1:02d}T10:00:00+00:00",
                    participants=["u_other"],
                    metadata={"importance_authority": "legacy_heuristic"},
                )
            )
        # 12 recent calibrated memories (Dec 2026, imp=0.42..0.60)
        for i in range(12):
            await store.insert_memory(
                _group_summary(
                    f"recent-{i:02d}",
                    f"十二月新聊天记录 {i} 聊了焦糖甜品做法。" if i != 11 else "十二月新聊天记录 11 讨论了手冲咖啡豆和焦糖甜品。",
                    importance=0.45 + (0.015 * i),
                    occurred_at=f"2026-12-{10 + i:02d}T12:00:00+00:00",
                    participants=["u_other"],
                    metadata={"importance_authority": "llm_authoritative"},
                )
            )

        # Dual-slice with limit=16 MUST keep 8 most recent (Dec) + 8 highest importance (Aug)
        cw_sql = await store.list_current_window_candidate_memories(
            scope="group",
            session_id="onebot_qq:GroupMessage:g100",
            group_id="g100",
            limit=16,
            include_pending=False,
        )
        cw_sql_ids = [m.id for m in cw_sql]
        self.assertEqual(16, len(cw_sql_ids))
        dec_count = sum(1 for mid in cw_sql_ids if mid.startswith("recent-"))
        leg_count = sum(1 for mid in cw_sql_ids if mid.startswith("legacy-"))
        self.assertEqual(8, dec_count)
        self.assertEqual(8, leg_count)
        self.assertIn("recent-11", cw_sql_ids)

        # Light-projection cache-first hydration MUST match full SQL order 100%
        with store._read_conn_sync() as conn:
            light_rows = store._current_window_candidate_rows(
                conn,
                "group",
                "onebot_qq:GroupMessage:g100",
                "",
                "g100",
                16,
                False,
                light_projection=True,
            )
            cw_fast = store._hydrate_light_rows_from_cache_sync(
                conn,
                light_rows,
                revision="rev-test",
            )
        self.assertEqual(cw_sql_ids, [m.id for m in cw_fast])

        # Cohort-fair importance: recent calibrated top-tier (imp=0.615) beats legacy imp=0.90 on equal lexical match!
        engine = RetrievalEngine(
            store,
            VisibilityPolicy(enable_acl_rules=False),
            retrieval_mode="basic",
            embedding_enabled=False,
            knowledge_graph_enabled=False,
        )
        ctx = SessionContext(
            session_id="onebot_qq:GroupMessage:g100",
            scope="group",
            platform="onebot_qq",
            user_id="u_neutral",
            group_id="g100",
            bot_id="bot1",
        )
        ranked, _ = await engine._rank_candidates("甜品", ctx)
        rank_map = {item.memory.id: idx for idx, item in enumerate(ranked)}
        self.assertLess(rank_map["recent-11"], rank_map["legacy-00"])
        # Within-cohort monotonicity preserved: recent-11 (0.615) beats recent-00 (0.45)
        self.assertLess(rank_map["recent-11"], rank_map["recent-00"])

    # ------------------------------------------------------------------
    # Group Current-Speaker Participation Slice & Soft Affinity
    # ------------------------------------------------------------------

    async def test_group_speaker_slice_affinity_and_strict_privacy_isolation(self) -> None:
        store = self.make_store()
        # Speaker's group memory (old enough to be outside a small current_window limit, only reachable via speaker slice!)
        speaker_mem = _group_summary(
            "grp-speaker-mem",
            "群里 u_speaker 分享了自己烤的焦糖布丁秘方。",
            participants=["u_speaker"],
            importance=0.50,
            occurred_at="2026-12-10T10:00:00+00:00",
        )
        other_mem = _group_summary(
            "grp-other-mem",
            "群里 u_other 分享了自己烤的焦糖布丁秘方。",
            participants=["u_other"],
            importance=0.50,
            occurred_at="2026-12-10T10:00:00+00:00",
        )
        # Private memory & another group's memory for the SAME speaker — MUST NEVER leak into speaker_candidates!
        private_mem = MemoryRecord(
            id="priv-secret-mem",
            memory_type="conversation_summary",
            subject=EntityRef(kind="user", id="u_speaker", name="Speaker", role="user"),
            object=EntityRef(kind="bot", id="bot1", name="Bot", role="bot"),
            owner_bot_id="bot1",
            platform="onebot_qq",
            scope="private",
            session_id="onebot_qq:FriendMessage:u_speaker",
            visibility="private_pair",
            lifecycle="stable_memory",
            review_status="auto",
            validity_status="active",
            content="私聊秘密：u_speaker 的私人焦糖布丁配方。",
            importance=0.95,
            occurred_at="2026-12-25T10:00:00+00:00",
            metadata={"owner_bot_id": "bot1"},
        ).ensure_defaults()
        other_group_mem = _group_summary(
            "other-grp-mem",
            "隔壁群 u_speaker 聊了焦糖布丁。",
            group_id="g999",
            participants=["u_speaker"],
            importance=0.95,
            occurred_at="2026-12-25T10:00:00+00:00",
        )
        for rec in (speaker_mem, other_mem, private_mem, other_group_mem):
            await store.insert_memory(rec)

        bundle = await store.list_retrieval_candidate_bundle(
            materialize_limit=20,
            current_window={
                "scope": "group",
                "session_id": "onebot_qq:GroupMessage:g100",
                "user_id": "u_speaker",
                "group_id": "g100",
                "bot_id": "bot1",
                "limit": 20,
            },
            fts_terms=["焦糖布丁"],
            fts_limit=20,
            keyword_terms=["焦糖布丁"],
            keyword_limit=20,
            keyword_fallback_min_fts=0,
            time_window=None,
            include_pending=False,
        )
        spk_ids = {m.id for m in bundle["speaker_candidates"]}
        self.assertIn("grp-speaker-mem", spk_ids)
        self.assertNotIn("priv-secret-mem", spk_ids)
        self.assertNotIn("other-grp-mem", spk_ids)
        self.assertNotIn("grp-other-mem", spk_ids)

        # Soft affinity breaks tie in favor of current speaker WITHOUT hard-filtering out other group members!
        engine = RetrievalEngine(
            store,
            VisibilityPolicy(enable_acl_rules=False),
            retrieval_mode="basic",
            embedding_enabled=False,
            knowledge_graph_enabled=False,
        )
        ctx = SessionContext(
            session_id="onebot_qq:GroupMessage:g100",
            scope="group",
            platform="onebot_qq",
            user_id="u_speaker",
            group_id="g100",
            bot_id="bot1",
        )
        results = await engine.search("焦糖布丁秘方", ctx, top_k=5)
        result_ids = [item.memory.id for item in results]
        self.assertEqual("grp-speaker-mem", result_ids[0])
        self.assertIn("grp-other-mem", result_ids)
        self.assertNotIn("priv-secret-mem", result_ids)
        self.assertNotIn("other-grp-mem", result_ids)
        self.assertIn("speaker_aff=0.18", results[0].reason)
        self.assertIn("speaker_aff=0.00", results[1].reason)

    # ------------------------------------------------------------------
    # Target-Scoped Vectors, Link-First Attribution & self_action
    # ------------------------------------------------------------------

    async def test_target_scoped_vector_search_retrieves_inside_target_subpool(self) -> None:
        store = self.make_store()
        # 8 other-user memories with near-identical vector [1.0, 0.0, 0.0, 0.0]
        for idx in range(8):
            m = _group_summary(
                f"vec-other-{idx}",
                f"群友 B 讨论甜点记录 #{idx}",
                participants=["u_other"],
                occurred_at=f"2026-12-20T10:{idx:02d}:00+00:00",
            )
            await store.insert_memory(m)
            h = memory_embedding_text_hash(m, max_chars=1200)
            await store.upsert_memory_embedding(
                memory_id=m.id,
                provider_id="emb-prov",
                text_hash=h,
                vector=[1.0, 0.0, 0.0, 0.0],
            )

        # 2 target-user memories with slightly lower cosine [0.8, 0.6, 0.0, 0.0] (would lose global top-3!)
        target_ids: set[str] = set()
        for idx in range(2):
            m = _group_summary(
                f"vec-target-{idx}",
                f"目标用户 A 圣诞礼盒记录 #{idx}",
                participants=["u_target"],
                occurred_at=f"2026-12-24T10:{idx:02d}:00+00:00",
            )
            await store.insert_memory(m)
            h = memory_embedding_text_hash(m, max_chars=1200)
            await store.upsert_memory_embedding(
                memory_id=m.id,
                provider_id="emb-prov",
                text_hash=h,
                vector=[0.8, 0.6, 0.0, 0.0],
            )
            target_ids.add(m.id)

        engine = RetrievalEngine(
            store,
            VisibilityPolicy(enable_acl_rules=False),
            retrieval_mode="basic",
            embedding_enabled=True,
            embedding_provider=_FixedVecEmbeddingProvider([1.0, 0.0, 0.0, 0.0]),
            embedding_provider_id="emb-prov",
            embedding_top_k=3,
            embedding_score_threshold=0.30,
            knowledge_graph_enabled=False,
        )
        ctx = SessionContext(
            session_id="onebot_qq:GroupMessage:g100",
            scope="group",
            platform="onebot_qq",
            user_id="u_target",
            group_id="g100",
            bot_id="bot1",
        )
        tf = TargetRecallFilter(
            user_id="u_target",
            display_name="目标用户A",
            scope="group",
            allow_private=False,
            allow_group=True,
            allowed_group_ids=("g100",),
            linked_memory_ids=frozenset(target_ids),
        )
        vec_mems, vec_scores, _info = await engine._embedding_candidate_memories(
            "圣诞礼盒",
            ctx,
            include_pending=False,
            target_filter=tf,
        )
        returned_ids = {m.id for m in vec_mems}
        self.assertEqual(target_ids, returned_ids)
        self.assertTrue(all(vec_scores[mid] > 0.75 for mid in target_ids))

    async def test_link_first_blocks_false_alias_collision_and_links_self_action(self) -> None:
        store = self.make_store()
        # 1) Linked summary for OTHER users mentioning book title "《届不到的恋》" (false alias collision for "届不到"!)
        collision_mem = _group_summary(
            "mem-false-collision",
            "2026-09-16 群里天若有晴推荐了小说《届不到的恋》，还聊了布丁。",
            participants=["u_other_1", "u_other_2"],
            importance=0.85,
            occurred_at="2026-09-16T11:00:00+00:00",
        )
        # 2) Legacy unlinked summary (NO participant_user_ids, NO memory_person_links) mentioning alias "届不到"
        legacy_unlinked = _group_summary(
            "mem-legacy-unlinked",
            "2026-07-01 早期记录：届不到在群里问起了焦糖布丁。",
            participants=None,
            importance=0.55,
            occurred_at="2026-07-01T10:00:00+00:00",
        )
        # 3) Parent segmented summary linked to u_target
        parent_seg = _group_summary(
            "mem-parent-sum:seg2",
            "2026-12-25 群里聊到昨天送的布丁，我夸 u_target 做的不错。",
            participants=["u_target"],
            importance=0.52,
            occurred_at="2026-12-25T10:57:30+00:00",
        )
        # 4) Historical unlinked self_action referencing parent summary base ID
        legacy_self_action = _group_summary(
            "mem-legacy-self-act",
            "我跟他说昨天的布丁还不赖，祝他圣诞快乐。",
            memory_type="self_action",
            visibility="bot_self",
            participants=None,
            metadata={"source_summary_id": "mem-parent-sum"},
            importance=0.52,
            occurred_at="2026-12-25T10:57:14+00:00",
        )
        # 5) Newly distilled self_action WITH participant_user_ids -> MUST auto-link in memory_person_links!
        new_self_action = _group_summary(
            "mem-new-self-act",
            "我夸他圣诞送的焦糖布丁很好吃。",
            memory_type="self_action",
            visibility="bot_self",
            participants=["u_target"],
            metadata={"source_summary_id": "mem-parent-sum"},
            importance=0.55,
            occurred_at="2026-12-25T11:00:00+00:00",
        )
        for rec in (collision_mem, legacy_unlinked, parent_seg, legacy_self_action, new_self_action):
            await store.insert_memory(rec)

        # Verify new_self_action wrote a real memory_person_links row!
        with store._read_conn_sync() as conn:
            sa_links = conn.execute(
                "SELECT user_id, link_role FROM memory_person_links WHERE memory_id=?",
                ("mem-new-self-act",),
            ).fetchall()
        self.assertTrue(any(r["user_id"] == "u_target" for r in sa_links))

        # Seed identity for u_target with alias "届不到"
        await store.upsert_identity(
            platform="onebot_qq",
            entity=EntityRef(kind="user", id="u_target", name="届不到的爱恋", role="user"),
            aliases=["届不到"],
        )
        ctx = SessionContext(
            session_id="onebot_qq:GroupMessage:g100",
            scope="group",
            platform="onebot_qq",
            user_id="u_target",
            group_id="g100",
            bot_id="bot1",
        )
        res = await resolve_authorized_target_person(
            store,
            VisibilityPolicy(enable_acl_rules=False),
            {"allow": set(), "deny": set(), "policies": {}, "disabled_scopes": set()},
            ctx,
            "u_target",
            "group",
        )
        self.assertEqual("resolved", res.status)
        tf = res.target
        assert tf is not None

        # False alias collision MUST be rejected in both TargetRecallFilter AND SQL candidate fetch!
        self.assertFalse(tf.matches_memory(collision_mem))
        sql_cands = await store.list_target_person_candidate_memories(tf.store_query_spec(), include_pending=False)
        sql_cand_ids = {m.id for m in sql_cands}
        self.assertNotIn("mem-false-collision", sql_cand_ids)
        # Legacy unlinked summary STILL matches via alias fallback!
        self.assertTrue(tf.matches_memory(legacy_unlinked))
        self.assertIn("mem-legacy-unlinked", sql_cand_ids)
        # Both new linked self_action AND historical parent-linked self_action match!
        self.assertTrue(tf.matches_memory(new_self_action))
        self.assertIn("mem-new-self-act", sql_cand_ids)
        self.assertTrue(tf.matches_memory(legacy_self_action))

    # ------------------------------------------------------------------
    # Tokenization, Conditional Anchors & Rerank Window Alignment
    # ------------------------------------------------------------------

    def test_single_han_tokens_anchor_gate_and_rerank_window(self) -> None:
        store = self.make_store()
        engine = RetrievalEngine(
            store,
            VisibilityPolicy(enable_acl_rules=False),
            rerank_candidate_multiplier=5,
            rerank_candidate_limit=24,
            knowledge_graph_enabled=False,
        )

        # 1) Space-delimited single-Han tokens preserved (bounded to 4) alongside multi-char terms
        terms = engine._terms("布丁 给 送 吃 图 多")
        self.assertEqual(["布丁", "给", "送", "吃", "图"], terms)
        # FTS5 anchors single-Han clauses to multi-char term so unrelated single-char docs don't flood
        fts_q = store._fts_match_query(terms)
        self.assertIn('"布丁"', fts_q)
        self.assertIn('("布丁" AND "送")', fts_q)
        self.assertNotIn(' OR "送"', fts_q)
        # Pure single-Han query still uses direct unigram clause
        self.assertEqual('"猫"', store._fts_match_query(["猫"]))

        # 2) Current-state anchor expansion gated: NEVER injects 吃饭/吃过/吃了/喝了 on targeted/historical queries!
        self.assertEqual([], RetrievalEngine._current_state_anchor_terms("100001 布丁 图片 请吃 送 小晴"))
        engine._active_has_target_filter = True
        engine._active_relevance_only = True
        tool_terms = engine._terms("100001 布丁 图片 请吃 送 小晴")
        for noisy in ("吃饭", "吃过", "吃了", "喝了"):
            self.assertNotIn(noisy, tool_terms)
        self.assertIn("送", tool_terms)

        # Genuine current-state query (non-targeted, non-relevance_only) STILL expands normally!
        engine._active_has_target_filter = False
        engine._active_relevance_only = False
        cs_terms = engine._terms("今天晚饭吃什么呀")
        self.assertIn("晚饭", cs_terms)

        # 3) Configured rerank_candidate_limit=24 is honored even at final_limit=5 (no silent clamp to 14/16!)
        self.assertEqual(24, engine.rerank_prefusion_window)
        ranked = [
            SearchResult(memory=_group_summary(f"r-{i:02d}", f"记录 #{i}"), score=2.0 - i * 0.02)
            for i in range(30)
        ]
        pool, rest, trimmed = engine._select_prefused_rerank_pool(ranked, final_limit=5)
        self.assertEqual(24, len(pool))
        self.assertEqual(6, len(rest))
        self.assertEqual(0, trimmed)

        # Explicit rerank_prefusion_window=16 still trims to 16 as requested
        clamped_engine = RetrievalEngine(
            store,
            VisibilityPolicy(enable_acl_rules=False),
            rerank_candidate_multiplier=5,
            rerank_candidate_limit=32,
            rerank_prefusion_window=16,
            knowledge_graph_enabled=False,
        )
        pool_16, _rest_16, trimmed_16 = clamped_engine._select_prefused_rerank_pool(ranked, final_limit=6)
        self.assertEqual(16, len(pool_16))
        self.assertGreater(trimmed_16, 0)

    # ------------------------------------------------------------------
    # memory_companion_sources_tool Ergonomics (query alias & kwargs)
    # ------------------------------------------------------------------

    async def test_sources_tool_accepts_query_alias_and_rejects_extra_kwargs_gracefully(self) -> None:
        import importlib
        from astrbot_plugin_memory_companion.core.config import ConfigView

        main_mod = importlib.import_module("astrbot_plugin_memory_companion.main")
        plugin = main_mod.MemoryCompanionPlugin.__new__(main_mod.MemoryCompanionPlugin)
        plugin._terminated = False
        plugin._init_failed = False
        query_for_model = AsyncMock(return_value={"ok": True, "status": "ok", "sources": []})
        plugin.service = SimpleNamespace(
            config=ConfigView(
                {
                    "memory_reconstruction": {"enabled": True},
                    "memory_tools": {"enable_reconstruction_tool": True},
                }
            ),
            query_for_model=query_for_model,
        )
        ev = SimpleNamespace()

        # 1) query="布丁 焦糖，平安夜" splits into terms=["布丁", "焦糖", "平安夜"] when terms omitted
        raw_ok = await plugin.memory_companion_sources_tool(
            ev, action="search", query="布丁 焦糖，平安夜", limit=20
        )
        parsed_ok = json.loads(raw_ok)
        self.assertTrue(parsed_ok["ok"])
        query_for_model.assert_awaited_once()
        call_kwargs = query_for_model.call_args.kwargs
        self.assertEqual(["布丁", "焦糖", "平安夜"], call_kwargs["terms"])
        self.assertEqual(20, call_kwargs["limit"])

        # 2) Unexpected keyword args (e.g. speaker_id="100001") return structured JSON hint, NEVER TypeError!
        raw_err = await plugin.memory_companion_sources_tool(
            ev, action="search", terms=["布丁"], speaker_id="100001"
        )
        parsed_err = json.loads(raw_err)
        self.assertFalse(parsed_err["ok"])
        self.assertEqual("invalid_arguments", parsed_err["error"])
        self.assertEqual(["speaker_id"], parsed_err["unexpected_arguments"])
        self.assertTrue(parsed_err.get("hint"))

        # 3) query paired with action="range" returns clean self-correcting JSON error
        raw_range_err = await plugin.memory_companion_sources_tool(
            ev, action="range", query="布丁"
        )
        parsed_range_err = json.loads(raw_range_err)
        self.assertFalse(parsed_range_err["ok"])
        self.assertEqual("invalid_arguments", parsed_range_err["error"])

    # ------------------------------------------------------------------
    # Multi-turn group attribution + legacy self_action + deterministic links
    # ------------------------------------------------------------------

    def test_verified_group_turn_participant_ids_preserves_all_turns_in_multi_turn_batch(self) -> None:
        from astrbot_plugin_memory_companion.core.service import MemoryCompanionService

        ctx = SessionContext(
            session_id="aiocqhttp:GroupMessage:g1",
            scope="group",
            platform="aiocqhttp",
            group_id="g1",
            bot_id="bot1",
        )
        rows = [
            {"id": "e1", "event_type": "user_message", "subject_id": "u1", "content": "第一轮"},
            {"id": "e2", "event_type": "bot_response", "subject_id": "bot1", "content": "回复一"},
            {"id": "e3", "event_type": "user_message", "subject_id": "u2", "content": "第二轮"},
            {"id": "e4", "event_type": "bot_response", "subject_id": "bot1", "content": "回复二"},
        ]
        found = MemoryCompanionService._verified_group_turn_participant_ids(
            ctx, rows, ["e2", "e4"], bot_id="bot1"
        )
        self.assertEqual(["u1", "u2"], found)

        # Repeated explicit target u_alice with intervening bystander u_bob MUST NOT misattribute u_bob!
        rows_bystander = [
            {"id": "e10", "event_type": "user_message", "subject_id": "u_alice", "content": "问题一"},
            {"id": "e11", "event_type": "bot_response", "subject_id": "bot1", "content": "回复一", "metadata": {"reply_to_user_id": "u_alice"}},
            {"id": "e12", "event_type": "user_message", "subject_id": "u_bob", "content": "路过插话"},
            {"id": "e13", "event_type": "bot_response", "subject_id": "bot1", "content": "补充回复", "metadata": {"reply_to_user_id": "u_alice"}},
        ]
        found_no_bystander = MemoryCompanionService._verified_group_turn_participant_ids(
            ctx, rows_bystander, ["e11", "e13"], bot_id="bot1"
        )
        self.assertEqual(["u_alice"], found_no_bystander)

    def test_fts_match_query_keeps_full_24_multi_cap_and_preserves_trailing_single_han(self) -> None:
        from astrbot_plugin_memory_companion.core.storage import retrieval_queries as rq

        # Zero single-Han terms -> full 24 multi-char clauses (no premature 20-clause cap!)
        q_24 = rq._fts_match_query([f"term{i}" for i in range(30)])
        self.assertEqual(24, len(q_24.split(" OR ")))

        # 25 multi-char terms followed by 2 trailing single-Han tokens -> BOTH single-Han tokens preserved!
        mixed_terms = ["火锅"] + [f"topic{i}" for i in range(24)] + ["送", "茶"]
        q_mixed = rq._fts_match_query(mixed_terms)
        parts = q_mixed.split(" OR ")
        self.assertEqual(24, len(parts))
        self.assertIn('("火锅" AND "送")', parts)
        self.assertIn('("火锅" AND "茶")', parts)

    async def test_target_candidate_sql_includes_legacy_self_action_and_orders_group_links_deterministically(self) -> None:
        from astrbot_plugin_memory_companion.core.target_resolver import TargetRecallFilter

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "memory.db")
            store.initialize()
            try:
                summary = MemoryRecord(
                    id="sum_g1",
                    memory_type="conversation_summary",
                    subject=EntityRef(kind="group", id="g1", name="群1", role="group"),
                    object=EntityRef(kind="group", id="g1", name="群1", role="group"),
                    scope="group",
                    session_id="aiocqhttp:GroupMessage:g1",
                    platform="aiocqhttp",
                    group_id="g1",
                    visibility="group_public",
                    content="u1 聊到了烘焙计划",
                    owner_bot_id="bot1",
                    occurred_at="2026-12-26T10:00:00+00:00",
                    metadata={"owner_bot_id": "bot1", "participant_user_ids": ["u1"]},
                )
                newer_summary = MemoryRecord(
                    id="sum_g2",
                    memory_type="conversation_summary",
                    subject=EntityRef(kind="group", id="g1", name="群1", role="group"),
                    object=EntityRef(kind="group", id="g1", name="群1", role="group"),
                    scope="group",
                    session_id="aiocqhttp:GroupMessage:g1",
                    platform="aiocqhttp",
                    group_id="g1",
                    visibility="group_public",
                    content="u2 最近讨论了露营",
                    owner_bot_id="bot1",
                    occurred_at="2026-12-28T10:00:00+00:00",
                    metadata={"owner_bot_id": "bot1", "participant_user_ids": ["u2"]},
                )
                legacy_self_action = MemoryRecord(
                    id="sa_legacy",
                    memory_type="self_action",
                    subject=EntityRef(kind="bot", id="bot1", name="小晴", role="bot"),
                    object=EntityRef(kind="group", id="g1", name="群1", role="group"),
                    scope="group",
                    session_id="aiocqhttp:GroupMessage:g1",
                    platform="aiocqhttp",
                    group_id="g1",
                    visibility="bot_self",
                    content="我记录了烘焙体验",
                    owner_bot_id="bot1",
                    metadata={"owner_bot_id": "bot1", "source_summary_id": "sum_g1"},
                )
                await store.insert_memory(summary)
                await store.insert_memory(newer_summary)
                await store.insert_memory(legacy_self_action)
                with store._lock:
                    store._conn.execute(
                        """
                        INSERT OR REPLACE INTO memory_person_links
                        (memory_id, user_id, group_id, scope, bot_id, link_role, fact_excerpt, occurred_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?), (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            "sum_g1", "u1", "g1", "group", "bot1", "participant", "烘焙", "2026-12-26T10:00:00+00:00",
                            "sum_g2", "u2", "g1", "group", "bot1", "participant", "露营", "2026-12-28T10:00:00+00:00",
                        ),
                    )
                    store._conn.commit()

                tf = TargetRecallFilter(
                    user_id="u1",
                    display_name="Alice",
                    allow_private=True,
                    allow_group=True,
                    allowed_group_ids=("g1",),
                    linked_memory_ids=frozenset({"sum_g1"}),
                )
                rows = await store.list_target_person_candidate_memories(tf.store_query_spec(limit=100))
                ids = {m.id for m in rows}
                self.assertIn("sa_legacy", ids)
                self.assertTrue(tf.matches_memory(legacy_self_action))

                top1 = await store.list_group_any_person_linked_memory_ids(
                    allowed_group_ids=("g1",),
                    allow_all_groups=False,
                    denied_group_ids=(),
                    target_group_id="g1",
                    bot_id="bot1",
                    limit=1,
                )
                self.assertEqual(["sum_g2"], top1)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()

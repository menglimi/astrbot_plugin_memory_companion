"""Tests for Dual-Key v2 denoised embeddings, cited evidence, bubble coalescing, and topic segmentation."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

from astrbot_plugin_memory_companion.core.models import (
    EntityRef,
    MemoryRecord,
    SearchResult,
    SessionContext,
    is_matching_embedding_hash,
    memory_embedding_text,
    memory_embedding_text_hash,
    memory_embedding_text_hash_v1,
    memory_embedding_text_v1,
)
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.store import MemoryStore, _pack_embedding_vector
from astrbot_plugin_memory_companion.core.structured_schemas import (
    get_summarizer_schema,
    normalize_schema_for_gemini,
    to_anthropic_tool_definition,
    validate_openai_strict_schema,
)
from astrbot_plugin_memory_companion.core.summarizer import MemorySummarizer
from astrbot_plugin_memory_companion.core.topic_segmentation import (
    _cosine_sparse,
    _hash_text_vector,
    assign_facts_and_check_segment_coverage,
    build_cited_summary_evidence,
    build_topic_pre_hints,
    count_logical_turns,
    find_streaming_topic_boundary,
    normalize_and_guard_topic_segments,
)
from astrbot_plugin_memory_companion.core.vector_search import search_embeddings_sync


class DualKeyEmbeddingAndSearchTests(unittest.IsolatedAsyncioTestCase):
    def test_v2_embedding_text_denoises_and_prevents_key_fact_truncation(self) -> None:
        long_prose = "今天晚上我和阿林在客厅聊了很久日常琐事与天气变化，大家互相分享了白天路上的见闻。" * 18
        noisy_evidence = "\n".join(f"哈哈哈哈好的呢嗯嗯嗯第{i}条闲聊气泡" for i in range(12))
        rec = MemoryRecord(
            id="mem_dual_1",
            memory_type="conversation_summary",
            scope="private",
            visibility="private_pair",
            content=long_prose,
            evidence=noisy_evidence,
            tags=["summary", "long_term", "private", "宠物猫"],
            metadata={
                "canonical_summary": "2026-12-20 晚上阿林确认橘猫布丁对三文鱼罐头过敏。",
                "persona_summary": long_prose,
                "topics": ["猫咪饮食", "过敏忌口"],
                "key_facts": ["阿林的橘猫布丁对三文鱼罐头过敏", "改为喂鸡肉主食罐头"],
                "associations": [
                    {
                        "cue": "买猫粮罐头",
                        "tag": "宠物忌口",
                        "content": "布丁吃三文鱼罐头会过敏，只能选鸡肉口味",
                        "refs": ["ev_9"],
                        "layer": "semantic",
                    }
                ],
            },
        )

        v1_text = memory_embedding_text_v1(rec, max_chars=900)
        v2_text = memory_embedding_text(rec, max_chars=900)

        # In v1, long prose + duplicated persona_summary pushed key_facts off the 900-char limit.
        self.assertNotIn("鸡肉主食罐头", v1_text)
        # In v2, boilerplate & duplicated persona_summary & raw chat noise are removed;
        # topics, canonical_summary, key_facts, and associations sit at the front intact.
        self.assertNotIn("类型: conversation_summary", v2_text)
        self.assertNotIn("范围: private/private_pair", v2_text)
        self.assertNotIn("哈哈哈哈", v2_text)
        self.assertIn("猫咪饮食", v2_text)
        self.assertIn("宠物猫", v2_text)
        self.assertIn("阿林的橘猫布丁对三文鱼罐头过敏", v2_text)
        self.assertIn("鸡肉主食罐头", v2_text)
        self.assertIn("买猫粮罐头", v2_text)

    def test_v1_and_v2_dual_hash_read_compatibility_prevents_upgrade_blackout(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "compat.db")
            store.initialize()
            try:
                rec = MemoryRecord(
                    id="mem_v1_legacy",
                    memory_type="conversation_summary",
                    scope="private",
                    session_id="qq:FriendMessage:u1",
                    visibility="private_pair",
                    lifecycle="stable_memory",
                    review_status="auto",
                    content="2026-12-20 晚上阿林说周末要去爬香山看红叶。",
                    tags=["summary", "long_term", "private", "登山"],
                    metadata={
                        "canonical_summary": "阿林计划周末去香山爬山。",
                        "persona_summary": "2026-12-20 晚上阿林说周末要去爬香山看红叶。",
                        "key_facts": ["阿林计划周末去香山"],
                    },
                )
                store._insert_memory_sync(rec)
                stored_rec = store._conn.execute("SELECT * FROM memories WHERE id='mem_v1_legacy'").fetchone()
                mem = MemoryRecord.from_row(stored_rec)
                v1_hash = memory_embedding_text_hash_v1(mem, max_chars=1200)
                v2_hash = memory_embedding_text_hash(mem, max_chars=1200)
                self.assertNotEqual(v1_hash, v2_hash)
                self.assertTrue(is_matching_embedding_hash(mem, v1_hash, max_chars=1200))
                self.assertTrue(is_matching_embedding_hash(mem, v2_hash, max_chars=1200))

                # Persist embedding under legacy v1 hash (simulating pre-upgrade DB).
                vec_blob = _pack_embedding_vector([1.0, 0.0, 0.0, 0.0])
                now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
                store._conn.execute(
                    "INSERT INTO memory_embeddings (memory_id, provider_id, text_hash, dimension, vector, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("mem_v1_legacy", "prov_embed", v1_hash, 4, vec_blob, now_iso, now_iso),
                )
                store._conn.commit()

                # Vector recall must immediately serve the legacy v1 vector (zero blackout).
                rev1 = store._memory_revision_sync()
                hits, scores, diag = search_embeddings_sync(
                    store,
                    "prov_embed",
                    [1.0, 0.0, 0.0, 0.0],
                    rev1,
                    ("scope", "private"),
                    lambda _m: True,
                    False,
                    5,
                    0.0,
                    64,
                    1200,
                    datetime.now(timezone.utc).timestamp(),
                    threading.Event(),
                )
                self.assertEqual(["mem_v1_legacy"], [m.id for m in hits])
                self.assertAlmostEqual(1.0, scores["mem_v1_legacy"], places=4)
                self.assertEqual(0, diag["embedding_stale"])

                # Background backfill still identifies legacy v1 row for lazy upgrade to v2.
                backfill_rows, _next_off, _exhausted = store._scan_memories_missing_embeddings_sync(
                    "prov_embed",
                    10,
                    False,
                    1200,
                    0,
                )
                self.assertEqual(["mem_v1_legacy"], [r.id for r in backfill_rows])

                # Once content mutates, neither v1 nor v2 matches -> properly marked stale.
                store._conn.execute(
                    "UPDATE memories SET content='2026-12-20 晚上阿林改成去海边散步了。', updated_at=? WHERE id='mem_v1_legacy'",
                    (datetime.now(timezone.utc).isoformat(timespec="seconds"),),
                )
                store._conn.commit()
                rev2 = store._memory_revision_sync()
                hits_after, _scores_after, diag_after = search_embeddings_sync(
                    store,
                    "prov_embed",
                    [1.0, 0.0, 0.0, 0.0],
                    rev2,
                    ("scope", "private"),
                    lambda _m: True,
                    False,
                    5,
                    0.0,
                    64,
                    1200,
                    datetime.now(timezone.utc).timestamp(),
                    threading.Event(),
                )
                self.assertEqual([], hits_after)
                self.assertEqual(1, diag_after["embedding_stale"])
            finally:
                store.close()

    def test_rerank_haystack_and_fts_include_associations_and_keep_empty_fts_guard(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryStore(Path(tmp) / "fts.db")
            store.initialize()
            try:
                retriever = RetrievalEngine(store, VisibilityPolicy())
                rec = MemoryRecord(
                    id="mem_assoc_1",
                    memory_type="conversation_summary",
                    scope="private",
                    visibility="private_pair",
                    content="2026-12-20 晚上我们聊了周末烘培计划。",
                    tags=["summary", "long_term", "private"],
                    metadata={
                        "canonical_summary": "周末计划做焦糖布丁。",
                        "persona_summary": "2026-12-20 晚上我们聊了周末烘培计划。",
                        "associations": [
                            {
                                "cue": "喷枪焦糖壳",
                                "tag": "甜点步骤",
                                "content": "烤好布丁后用小喷枪把白糖烤脆",
                                "refs": ["ev_1"],
                                "layer": "episodic",
                            }
                        ],
                    },
                )
                rerank_doc = retriever._rerank_document_text(SearchResult(memory=rec, score=0.8))
                self.assertNotIn("类型: conversation_summary", rerank_doc)
                self.assertIn("喷枪焦糖壳", rerank_doc)
                self.assertIn("焦糖布丁", rerank_doc)

                haystack = retriever._haystack(rec)
                self.assertIn("喷枪焦糖壳", haystack)
                self.assertEqual(1, haystack.count("周末烘培计划"))

                store._insert_memory_sync(rec)
                row = store._conn.execute("SELECT * FROM memories WHERE id='mem_assoc_1'").fetchone()
                fts_text = store._memory_fts_text(row)
                self.assertIn("喷枪", fts_text)
                self.assertIn("焦糖", fts_text)

                # Empty row guard must still return "".
                empty_row = {k: "" for k in row.keys()}
                empty_row["tags"] = "[]"
                empty_row["metadata"] = "{}"
                self.assertEqual("", store._memory_fts_text(empty_row))
            finally:
                store.close()


class CitedEvidenceAndBubbleCoalescingTests(unittest.TestCase):
    def test_cited_evidence_selects_later_grounded_quotes_over_early_chitchat(self) -> None:
        rows = [
            {"id": f"ev_{i}", "content": f"哈哈好的嗯嗯第{i}句开头闲聊"}
            for i in range(1, 15)
        ] + [
            {"id": "ev_15", "content": "对了，我其实对花生和杏仁严重过敏，点外卖千万别放"},
            {"id": "ev_16", "content": "还有我下周三上午九点要去仁济医院复查牙科"},
        ]
        payload = {
            "summary_refs": ["ev_15", "ev_16"],
            "key_facts_with_refs": [
                {
                    "fact": "阿林对花生和杏仁严重过敏",
                    "refs": ["ev_15"],
                    "evidence": [{"ref": "ev_15", "quote": "我对花生和杏仁严重过敏"}],
                }
            ],
        }
        evidence = build_cited_summary_evidence(rows, payload, max_events=6, max_item_chars=220)
        self.assertIn("花生和杏仁严重过敏", evidence)
        self.assertIn("仁济医院复查牙科", evidence)
        self.assertNotIn("开头闲聊", evidence)

    def test_logical_turn_counting_collapses_same_speaker_bubble_bursts(self) -> None:
        base = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
        burst_rows = [
            {
                "id": f"b_{i}",
                "event_type": "message",
                "subject_id": "u_1",
                "occurred_at": (base + timedelta(seconds=i * 5)).isoformat(),
                "content": f"连发短句{i}",
            }
            for i in range(8)
        ]
        self.assertEqual(1, count_logical_turns(burst_rows, merge_seconds=60))

        alternating_rows = [
            {
                "id": f"a_{i}",
                "event_type": "message" if i % 2 == 0 else "bot_response",
                "subject_id": "u_1" if i % 2 == 0 else "self",
                "occurred_at": (base + timedelta(seconds=i * 5)).isoformat(),
                "content": f"对话第{i}句",
            }
            for i in range(8)
        ]
        self.assertEqual(8, count_logical_turns(alternating_rows, merge_seconds=60))

    def test_private_coalesce_opt_in_default_zero_and_active_defer(self) -> None:
        now = datetime.now(timezone.utc)
        base = now - timedelta(seconds=40)
        burst_rows = [
            {
                "id": f"p_{i}",
                "event_type": "message",
                "subject_id": "u_1",
                "occurred_at": (base + timedelta(seconds=i * 4)).isoformat(),
                "content": f"气泡{i}",
            }
            for i in range(5)
        ]
        window = {
            "total": 5,
            "first_occurred_at": burst_rows[0]["occurred_at"],
            "last_occurred_at": (now - timedelta(seconds=5)).isoformat(),
            "rows": burst_rows,
        }
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            # Default private_coalesce_quiet_seconds=0 preserves immediate trigger.
            svc_default = MemoryCompanionService(
                context=None,
                config={"memory_summary": {"min_events": 4, "trigger_event_count": 4, "max_events_per_summary": 8}},
                plugin_root=ROOT,
                data_dir=Path(tmp) / "d1",
            )
            self.assertTrue(svc_default._summary_window_ready(window, force=False, scope="private"))

            # Enabled private_coalesce_quiet_seconds=120 defers active burst until quiet or max_events.
            svc_optin = MemoryCompanionService(
                context=None,
                config={
                    "memory_summary": {
                        "min_events": 4,
                        "trigger_event_count": 4,
                        "max_events_per_summary": 8,
                        "private_coalesce_quiet_seconds": 120,
                    }
                },
                plugin_root=ROOT,
                data_dir=Path(tmp) / "d2",
            )
            self.assertFalse(svc_optin._summary_window_ready(window, force=False, scope="private"))
            defer_s = svc_optin._summary_coalesce_defer_seconds(window, scope="private", force=False)
            self.assertGreater(defer_s, 100.0)
            self.assertTrue(svc_optin._summary_window_ready({**window, "total": 8}, force=False, scope="private"))
            self.assertTrue(svc_optin._summary_window_ready(window, force=True, scope="private"))


class TopicSegmentationAndAtomicCommitTests(unittest.IsolatedAsyncioTestCase):
    def test_pre_hints_emit_only_for_multi_topic_and_keep_static_prefix_invariant(self) -> None:
        base = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
        # Single-topic private conversation -> 0 hint tokens
        single_rows = [
            {
                "id": f"s_{i}",
                "scope": "private",
                "event_type": "message" if i % 2 == 0 else "bot_response",
                "subject_id": "u_1" if i % 2 == 0 else "self",
                "occurred_at": (base + timedelta(minutes=i)).isoformat(),
                "content": f"手冲咖啡手磨咖啡豆水温萃取手冲滤杯第{i}轮",
                "metadata": {"sender_name": "阿林"},
            }
            for i in range(8)
        ]
        self.assertEqual("", build_topic_pre_hints(single_rows, is_group=False))

        # Two clearly independent private topics separated by 45 min gap -> hint emitted
        mixed_private = [
            {
                "id": "mp_1",
                "scope": "private",
                "event_type": "message",
                "subject_id": "u_1",
                "occurred_at": base.isoformat(),
                "content": "早上试了耶加雪菲手冲咖啡豆，水温九十二度很香",
                "metadata": {"sender_name": "阿林"},
            },
            {
                "id": "mp_2",
                "scope": "private",
                "event_type": "bot_response",
                "subject_id": "self",
                "occurred_at": (base + timedelta(minutes=1)).isoformat(),
                "content": "耶加雪菲手冲咖啡豆配九十二度水温果香会特别明显",
                "metadata": {"sender_name": "和纱"},
            },
            {
                "id": "mp_3",
                "scope": "private",
                "event_type": "message",
                "subject_id": "u_1",
                "occurred_at": (base + timedelta(minutes=2)).isoformat(),
                "content": "下次准备再买一包瑰夏手冲咖啡豆试试滤杯萃取",
                "metadata": {"sender_name": "阿林"},
            },
            {
                "id": "mp_4",
                "scope": "private",
                "event_type": "bot_response",
                "subject_id": "self",
                "occurred_at": (base + timedelta(minutes=3)).isoformat(),
                "content": "瑰夏手冲咖啡豆滤杯萃取记得控好闷蒸时间",
                "metadata": {"sender_name": "和纱"},
            },
            {
                "id": "mp_5",
                "scope": "private",
                "event_type": "message",
                "subject_id": "u_1",
                "occurred_at": (base + timedelta(minutes=50)).isoformat(),
                "content": "Rust tokio async runtime deadlock bug排查卡住了，互斥锁跨await持有",
                "metadata": {"sender_name": "阿林"},
            },
            {
                "id": "mp_6",
                "scope": "private",
                "event_type": "bot_response",
                "subject_id": "self",
                "occurred_at": (base + timedelta(minutes=51)).isoformat(),
                "content": "Rust tokio里把std Mutex换成tokio sync Mutex或者缩小作用域就能解死锁",
                "metadata": {"sender_name": "和纱"},
            },
            {
                "id": "mp_7",
                "scope": "private",
                "event_type": "message",
                "subject_id": "u_1",
                "occurred_at": (base + timedelta(minutes=52)).isoformat(),
                "content": "改成缩小Mutex作用域后再跑tokio cargo test终于不死锁了",
                "metadata": {"sender_name": "阿林"},
            },
        ]
        hint_priv = build_topic_pre_hints(mixed_private, is_group=False)
        self.assertIn("<topic_segmentation_hint", hint_priv)
        self.assertIn("候选主题段 1", hint_priv)
        self.assertIn("候选主题段 2", hint_priv)

        # Interleaved group chat threads [A1, B1, A2, B2, A3, B3] -> non-contiguous thread clusters
        interleaved_group = [
            {
                "id": "g_1",
                "scope": "group",
                "event_type": "message",
                "subject_id": "u_a",
                "message_id": "m_1",
                "occurred_at": base.isoformat(),
                "content": "周末剧本杀推理本大家想玩古风机制本还是本格悬疑本",
                "metadata": {"sender_name": "小甲"},
            },
            {
                "id": "g_2",
                "scope": "group",
                "event_type": "message",
                "subject_id": "u_b",
                "message_id": "m_2",
                "occurred_at": (base + timedelta(seconds=10)).isoformat(),
                "content": "我的机械键盘轴体弹簧音好重，润轴用什么润滑脂比较好",
                "metadata": {"sender_name": "小乙"},
            },
            {
                "id": "g_3",
                "scope": "group",
                "event_type": "message",
                "subject_id": "u_c",
                "message_id": "m_3",
                "occurred_at": (base + timedelta(seconds=20)).isoformat(),
                "content": "我想打本格悬疑剧本杀推理本，古风机制太费脑了",
                "metadata": {"sender_name": "小丙", "reply_to_message_id": "m_1"},
            },
            {
                "id": "g_4",
                "scope": "group",
                "event_type": "message",
                "subject_id": "u_d",
                "message_id": "m_4",
                "occurred_at": (base + timedelta(seconds=30)).isoformat(),
                "content": "机械键盘润轴推荐205g0润滑脂，弹簧音直接涂105油",
                "metadata": {"sender_name": "小丁", "reply_to_message_id": "m_2"},
            },
            {
                "id": "g_5",
                "scope": "group",
                "event_type": "message",
                "subject_id": "u_a",
                "message_id": "m_5",
                "occurred_at": (base + timedelta(seconds=40)).isoformat(),
                "content": "那我先去预约周六下午两点本格悬疑剧本杀场次",
                "metadata": {"sender_name": "小甲", "reply_to_message_id": "m_3"},
            },
            {
                "id": "g_6",
                "scope": "group",
                "event_type": "message",
                "subject_id": "u_b",
                "message_id": "m_6",
                "occurred_at": (base + timedelta(seconds=50)).isoformat(),
                "content": "好嘞我马上下单205g0润滑脂和105油给键盘轴体消弹簧音",
                "metadata": {"sender_name": "小乙", "reply_to_message_id": "m_4"},
            },
        ]
        hint_grp = build_topic_pre_hints(interleaved_group, is_group=True)
        self.assertIn("<topic_segmentation_hint", hint_grp)
        self.assertIn("g_1, g_3, g_5", hint_grp)
        self.assertIn("g_2, g_4, g_6", hint_grp)

        # Static prefix must remain 100% byte-identical and free of dynamic hints/meta words.
        summarizer = MemorySummarizer()
        p_priv = summarizer.static_prompt_prefix(is_group=False, has_injected_memories=False)
        p_grp = summarizer.static_prompt_prefix(is_group=True, has_injected_memories=True)
        self.assertEqual(p_priv, p_grp)
        self.assertIn("topic_segments", p_priv)
        self.assertNotIn("<topic_segmentation_hint", p_priv)
        for forbidden in ("角色扮演", "第四面墙", "元叙事", "元评论", "局外", "旁观者", "共同世界"):
            self.assertNotIn(forbidden, p_priv)

        static_part, dynamic_part, is_grp, _has_inj = summarizer._build_prompt_parts(
            interleaved_group, "测试群"
        )
        self.assertTrue(is_grp)
        self.assertEqual(p_priv, static_part)
        self.assertIn("<topic_segmentation_hint", dynamic_part)

    def test_summarizer_schema_topic_segments_strict_across_all_providers(self) -> None:
        for is_group in (False, True):
            for has_fb in (False, True):
                for include_wa in (False, True):
                    schema = get_summarizer_schema(
                        is_group,
                        has_fb,
                        include_weight_adjustment=include_wa,
                    )
                    self.assertIn("topic_segments", schema["properties"])
                    self.assertIn("topic_segments", schema["required"])
                    self.assertEqual([], validate_openai_strict_schema(schema))
                    gemini = normalize_schema_for_gemini(schema)
                    self.assertIn("topic_segments", gemini["properties"])
                    anthropic = to_anthropic_tool_definition("emit_json", schema)
                    self.assertIn("topic_segments", anthropic["input_schema"]["properties"])

    def test_anti_over_segmentation_guard_rejects_noise_overlap_and_singletons(self) -> None:
        rows = [
            {"id": "e1", "content": "阿林很喜欢喝耶加雪菲手冲咖啡"},
            {"id": "e2", "content": "水温控制在九十二度最香"},
            {"id": "e3", "content": "周末想去公园骑公路车"},
            {"id": "e4", "content": "计划骑行三十公里锻炼"},
        ]
        # Single segment -> returns []
        self.assertEqual(
            [],
            normalize_and_guard_topic_segments(
                [{"topic": "咖啡", "event_ids": ["e1", "e2"], "summary": "阿林喜欢喝九十二度水温手冲的耶加雪菲咖啡。"}],
                rows,
            ),
        )
        # Heavily overlapping segments (Jaccard >= 0.70) -> second dropped -> only 1 left -> returns []
        self.assertEqual(
            [],
            normalize_and_guard_topic_segments(
                [
                    {"topic": "咖啡A", "event_ids": ["e1", "e2", "e3"], "summary": "阿林聊起手冲咖啡和周末骑车安排。"},
                    {"topic": "咖啡B", "event_ids": ["e1", "e2", "e3"], "summary": "阿林再次聊起手冲咖啡和周末骑车安排。"},
                ],
                rows,
            ),
        )
        # Singleton segment (<2 event_ids) -> dropped -> only 1 left -> returns []
        self.assertEqual(
            [],
            normalize_and_guard_topic_segments(
                [
                    {"topic": "咖啡", "event_ids": ["e1", "e2"], "summary": "阿林聊起耶加雪菲手冲咖啡九十二度水温。"},
                    {"topic": "骑行", "event_ids": ["e3"], "summary": "阿林说周末想去公园骑公路车。"},
                ],
                rows,
            ),
        )

    async def test_end_to_end_multi_segment_atomic_commit_and_assertion_routing(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            service = MemoryCompanionService(
                context=None,
                config={
                    "memory_summary": {
                        "enabled": True,
                        "min_events": 4,
                        "trigger_event_count": 4,
                        "max_events_per_summary": 20,
                        "worthiness_gate_enabled": False,
                        "topic_segmentation_enabled": True,
                    },
                    "memory_assertions": {"enabled": True},
                    "knowledge_graph": {"enabled": False},
                },
                plugin_root=ROOT,
                data_dir=Path(tmp),
            )
            service._background_grace_seconds = 0.0
            try:
                ctx = SessionContext(
                    session_id="qq:FriendMessage:u_secom",
                    scope="private",
                    platform="qq",
                    user_id="u_secom",
                    user_name="阿林",
                    bot_id="bot_1",
                )
                base = datetime(2026, 12, 20, 6, 0, 0, tzinfo=timezone.utc)  # 14:00+08:00 (下午)
                msgs = [
                    ("user_message", "u_secom", "self", "我最近超爱喝桂花乌龙冷泡茶，每周都自己泡", 0),
                    ("bot_response", "self", "u_secom", "桂花乌龙冷泡茶清甜不腻，冷藏一晚最好喝啦", 1),
                    ("user_message", "u_secom", "self", "对了，我今年打算报名参加十月的上海半程马拉松", 45),
                    ("bot_response", "self", "u_secom", "太棒啦，提前慢慢拉体能配速一定能顺利完赛", 46),
                ]
                eids: list[str] = []
                for etype, sid, oid, text, mins in msgs:
                    eid = await service.store.add_timeline_event(
                        event_type=etype,
                        session_id=ctx.session_id,
                        scope=ctx.scope,
                        subject_id=sid,
                        object_id=oid,
                        content=text,
                        occurred_at=(base + timedelta(minutes=mins)).isoformat(),
                        metadata={
                            "sender_name": "阿林" if sid == "u_secom" else "和纱",
                            "platform": ctx.platform,
                            "bot_id": "bot_1",
                        },
                    )
                    eids.append(eid)
                e1, e2, e3, e4 = eids

                mock_provider = SimpleNamespace(id="mock_sum")
                service._summary_provider_attempts = AsyncMock(
                    return_value=[{"provider": mock_provider, "provider_id": "mock_sum", "source": "private"}]
                )
                raw_payload = {
                    "outcome": "memory",
                    "summary_refs": [e1, e2, e3, e4],
                    "summary": "2026-12-20 下午阿林先和我分享了爱喝桂花乌龙冷泡茶的习惯，后来又聊起今年打算报名参加十月的上海半程马拉松。",
                    "canonical_summary": "2026-12-20 下午阿林提到爱喝桂花乌龙冷泡茶，并计划报名十月上海半程马拉松。",
                    "topics": ["桂花乌龙冷泡茶", "上海半程马拉松"],
                    "key_facts": [
                        {
                            "fact": "阿林很喜欢喝桂花乌龙冷泡茶",
                            "subject_ids": ["u_secom"],
                            "refs": [e1],
                            "evidence": [{"ref": e1, "quote": "我最近超爱喝桂花乌龙冷泡茶"}],
                        },
                        {
                            "fact": "阿林打算报名十月的上海半程马拉松",
                            "subject_ids": ["u_secom"],
                            "refs": [e3],
                            "evidence": [{"ref": e3, "quote": "我今年打算报名参加十月的上海半程马拉松"}],
                        },
                    ],
                    "assertions": [
                        {
                            "subject": "u_secom",
                            "predicate": "preference",
                            "value": "喜欢喝桂花乌龙冷泡茶",
                            "qualifier": "",
                            "polarity": "positive",
                            "durability": "stable",
                            "epistemic_stance": "direct_fact",
                            "about_who": "speaker_self",
                            "sensitivity": "low",
                            "cross_scene_safe": True,
                            "supersedes_ids": [],
                            "merges_with_id": "",
                            "refs": [e1],
                        },
                        {
                            "subject": "u_secom",
                            "predicate": "schedule",
                            "value": "计划参加十月上海半程马拉松",
                            "qualifier": "",
                            "polarity": "positive",
                            "durability": "stable",
                            "epistemic_stance": "direct_fact",
                            "about_who": "speaker_self",
                            "sensitivity": "low",
                            "cross_scene_safe": True,
                            "supersedes_ids": [],
                            "merges_with_id": "",
                            "refs": [e3],
                        },
                    ],
                    "topic_segments": [
                        {
                            "topic": "桂花乌龙冷泡茶",
                            "event_ids": [e1, e2],
                            "summary": "2026-12-20 下午阿林和我聊起最近超爱喝桂花乌龙冷泡茶，每周都会自己冷藏泡着喝。",
                            "canonical_summary": "2026-12-20 下午阿林表示爱喝自制桂花乌龙冷泡茶。",
                            "topics": ["桂花乌龙冷泡茶", "饮品偏好"],
                        },
                        {
                            "topic": "上海半程马拉松",
                            "event_ids": [e3, e4],
                            "summary": "2026-12-20 下午阿林告诉我今年打算报名参加十月的上海半程马拉松，我鼓励阿林提前慢慢练体能配速。",
                            "canonical_summary": "2026-12-20 下午阿林计划报名十月上海半程马拉松。",
                            "topics": ["上海半程马拉松", "跑步计划"],
                        },
                    ],
                    "importance": 0.72,
                }

                async def fake_summarize(_provider, *, rows, **_kwargs):
                    normalized = service.summarizer._normalize_payload(raw_payload, rows)
                    normalized["_consumed_event_ids"] = [r["id"] for r in rows]
                    return normalized

                service.summarizer.summarize_with_provider = AsyncMock(side_effect=fake_summarize)

                primary_id = await service.maybe_summarize_session(ctx, force=True)
                self.assertTrue(primary_id)

                # Both focused topic segment memories must be atomically committed in memories table.
                seg1 = await service.store.get_memory(primary_id)
                seg2 = await service.store.get_memory(f"{primary_id}:seg2")
                self.assertIsNotNone(seg1)
                self.assertIsNotNone(seg2)
                self.assertIn("桂花乌龙冷泡茶", seg1.content)
                self.assertNotIn("马拉松", seg1.content)
                self.assertEqual(0, seg1.metadata.get("topic_segment_index"))
                self.assertEqual(2, seg1.metadata.get("topic_segment_total"))
                self.assertEqual(["阿林很喜欢喝桂花乌龙冷泡茶"], seg1.metadata.get("key_facts"))

                self.assertIn("上海半程马拉松", seg2.content)
                self.assertNotIn("桂花乌龙", seg2.content)
                self.assertEqual(1, seg2.metadata.get("topic_segment_index"))
                self.assertEqual(2, seg2.metadata.get("topic_segment_total"))
                self.assertEqual(["阿林打算报名十月的上海半程马拉松"], seg2.metadata.get("key_facts"))

                # summary_batches.metadata must record both segment_memory_ids with zero schema changes.
                batch_row = service.store._conn.execute(
                    "SELECT state, memory_id, metadata FROM summary_batches LIMIT 1"
                ).fetchone()
                self.assertEqual("completed", batch_row["state"])
                self.assertEqual(primary_id, batch_row["memory_id"])
                batch_meta = json.loads(batch_row["metadata"])
                self.assertEqual([primary_id, f"{primary_id}:seg2"], batch_meta.get("segment_memory_ids"))

                # Assertions must route to their own matching segment summary_memory_id!
                assertion_rows = service.store._conn.execute(
                    "SELECT content, metadata FROM memories WHERE memory_type='assertion'"
                ).fetchall()
                self.assertEqual(2, len(assertion_rows))
                source_by_content = {
                    row["content"]: json.loads(row["metadata"]).get("assertion_source_summary_id")
                    for row in assertion_rows
                }
                tea_src = next(v for k, v in source_by_content.items() if "桂花乌龙" in k)
                run_src = next(v for k, v in source_by_content.items() if "马拉松" in k)
                self.assertEqual(primary_id, tea_src)
                self.assertEqual(f"{primary_id}:seg2", run_src)
            finally:
                await service.aclose()

    def test_zero_fact_loss_coverage_guard_and_streaming_boundary_slicing(self) -> None:
        # 1. Coverage guard aborts lossy split when an uncovered key_fact would be lost.
        rows = [
            {"id": "e1", "content": "阿林喜欢喝桂花乌龙冷泡茶"},
            {"id": "e2", "content": "每周自己冷藏泡一壶"},
            {"id": "e3", "content": "打算报名十月上海半程马拉松"},
            {"id": "e4", "content": "提前拉体能配速"},
            {"id": "e5", "content": "另外我下周四要去口腔医院拔智齿"},
        ]
        segments = [
            {
                "topic": "冷泡茶",
                "topics": ["桂花乌龙冷泡茶"],
                "event_ids": ["e1", "e2"],
                "summary": "阿林爱喝桂花乌龙冷泡茶。",
                "canonical_summary": "阿林爱喝桂花乌龙冷泡茶。",
            },
            {
                "topic": "马拉松",
                "topics": ["上海半程马拉松"],
                "event_ids": ["e3", "e4"],
                "summary": "阿林打算报名十月上海半程马拉松。",
                "canonical_summary": "阿林计划报名上海半程马拉松。",
            },
        ]
        ok_lossy, _f, _a = assign_facts_and_check_segment_coverage(
            segments,
            rows,
            summary_refs=["e1", "e2", "e3", "e4", "e5"],
            key_facts_with_refs=[
                {"fact": "阿林下周四去口腔医院拔智齿", "refs": ["e5"], "evidence": []},
            ],
        )
        self.assertFalse(ok_lossy)

        # Coverage guard passes when all facts are accounted for and ref coverage >= 65%.
        ok_good, seg_facts, _seg_assocs = assign_facts_and_check_segment_coverage(
            segments,
            rows,
            summary_refs=["e1", "e2", "e3", "e4"],
            key_facts_with_refs=[
                {"fact": "阿林爱喝桂花乌龙冷泡茶", "refs": ["e1"], "evidence": []},
                {"fact": "阿林打算报名上海半程马拉松", "refs": ["e3"], "evidence": []},
            ],
        )
        self.assertTrue(ok_good)
        self.assertEqual(1, len(seg_facts[0]))
        self.assertEqual(1, len(seg_facts[1]))

        # 2. Online streaming boundary cuts cleanly before an actively unfolding new topic tail.
        now = datetime(2026, 12, 20, 18, 0, 0, tzinfo=timezone.utc)
        stream_rows = [
            {"id": "r1", "event_type": "message", "subject_id": "u1", "occurred_at": (now - timedelta(minutes=50)).isoformat(), "content": "周末去郊区露营搭天幕帐篷"},
            {"id": "r2", "event_type": "bot_response", "subject_id": "self", "occurred_at": (now - timedelta(minutes=49)).isoformat(), "content": "露营搭天幕帐篷记得带防潮垫和营地灯"},
            {"id": "r3", "event_type": "message", "subject_id": "u1", "occurred_at": (now - timedelta(minutes=48)).isoformat(), "content": "我还准备带卡式炉在露营地煮寿喜烧火锅"},
            {"id": "r4", "event_type": "bot_response", "subject_id": "self", "occurred_at": (now - timedelta(minutes=47)).isoformat(), "content": "露营煮寿喜烧配天幕氛围太棒了"},
            {"id": "r5", "event_type": "message", "subject_id": "u1", "occurred_at": (now - timedelta(seconds=35)).isoformat(), "content": "对了刚打开电脑发现CUDA显存溢出PyTorch训练报错了"},
            {"id": "r6", "event_type": "bot_response", "subject_id": "self", "occurred_at": (now - timedelta(seconds=15)).isoformat(), "content": "PyTorch显存溢出可以先调小batch_size或者开gradient checkpointing"},
        ]
        cut = find_streaming_topic_boundary(stream_rows, min_prefix=4, active_tail_seconds=120, now_utc=now)
        self.assertEqual(4, cut)
        # Quiet tail (>= 120s old) must NOT be cut — summarize the whole window cleanly.
        quiet_cut = find_streaming_topic_boundary(
            stream_rows,
            min_prefix=4,
            active_tail_seconds=120,
            now_utc=now + timedelta(minutes=5),
        )
        self.assertEqual(0, quiet_cut)

    def test_quantitative_retrieval_precision_benchmark_v2_segmented_beats_v1_mixed(self) -> None:
        """Deterministic retrieval benchmark: Dual-Key v2 + topic_segments strictly beats v1 mixed sessions."""
        filler = "今天晚上大家又在群里随口寒暄打招呼聊天气和表情包哈哈哈哈嗯嗯嗯好的呢没问题。" * 14
        topic_pairs = [
            (
                ("猫粮过敏", "橘猫布丁对三文鱼罐头过敏改吃鸡肉罐头", "布丁吃什么罐头过敏"),
                ("异步死锁", "Rust tokio互斥锁跨await导致async死锁排查", "Rust tokio死锁怎么解决"),
            ),
            (
                ("手冲咖啡", "耶加雪菲手冲咖啡豆九十二度水温滤杯闷蒸", "耶加雪菲手冲水温多少度"),
                ("牙科复查", "下周三上午九点去仁济医院口腔科复查智齿", "仁济医院复查智齿是什么时候"),
            ),
            (
                ("剧本杀预约", "周六下午两点预约本格悬疑推理剧本杀场次", "周六剧本杀预约几点"),
                ("键盘润轴", "机械键盘轴体弹簧音涂205g0润滑脂与105油", "机械键盘弹簧音用什么润滑脂"),
            ),
            (
                ("焦糖布丁", "周末烘焙烤焦糖布丁用小喷枪把白糖烤脆壳", "焦糖布丁怎么烤脆壳"),
                ("半程马拉松", "报名参加十月上海半程马拉松提前练体能配速", "上海半程马拉松几月报名"),
            ),
            (
                ("露营装备", "周末郊区露营搭天幕帐篷带卡式炉煮寿喜烧", "露营带卡式炉煮什么"),
                ("显存溢出", "PyTorch训练CUDA显存溢出调小batch_size开checkpoint", "PyTorch CUDA显存溢出怎么调"),
            ),
            (
                ("桂花冷泡茶", "自制桂花乌龙冷泡茶冰箱冷藏过夜清甜解腻", "桂花乌龙冷泡茶怎么做"),
                ("香山看红叶", "秋天计划去香山爬山看红叶带保温杯和登山杖", "香山爬山看红叶带什么"),
            ),
        ]

        # Build legacy v1 mixed-session bank (6 mixed summaries with long filler + duplicated persona_summary)
        v1_docs: list[tuple[set[str], dict[int, float]]] = []
        # Build Dual-Key v2 + SeCom segmented bank (12 focused denoised topic segments)
        v2_seg_docs: list[tuple[set[str], dict[int, float]]] = []
        queries: list[tuple[str, str]] = []

        for pair_idx, (t_a, t_b) in enumerate(topic_pairs):
            tag_a, fact_a, query_a = t_a
            tag_b, fact_b, query_b = t_b
            queries.append((tag_a, query_a))
            queries.append((tag_b, query_b))

            mixed_rec = MemoryRecord(
                id=f"mix_{pair_idx}",
                memory_type="conversation_summary",
                scope="private",
                visibility="private_pair",
                content=f"{filler}顺便提了{tag_a}和{tag_b}。",
                evidence="\n".join(f"哈哈好的嗯嗯闲聊气泡{k}" for k in range(12)),
                tags=["summary", "long_term", "private"],
                metadata={
                    "canonical_summary": f"先聊日常寒暄，随后提到{tag_a}和{tag_b}。",
                    "persona_summary": f"{filler}顺便提了{tag_a}和{tag_b}。",
                    "topics": [tag_a, tag_b],
                    "key_facts": [fact_a, fact_b],
                },
            )
            v1_docs.append(({tag_a, tag_b}, _hash_text_vector(memory_embedding_text_v1(mixed_rec, max_chars=900))))

            for seg_tag, seg_fact in ((tag_a, fact_a), (tag_b, fact_b)):
                seg_rec = MemoryRecord(
                    id=f"seg_{pair_idx}_{seg_tag}",
                    memory_type="conversation_summary",
                    scope="private",
                    visibility="private_pair",
                    content=f"2026-12-20 聊了{seg_fact}。",
                    evidence="\n".join(f"哈哈好的嗯嗯闲聊气泡{k}" for k in range(12)),
                    tags=["summary", "long_term", "private", seg_tag],
                    metadata={
                        "canonical_summary": seg_fact,
                        "persona_summary": f"2026-12-20 聊了{seg_fact}。",
                        "topics": [seg_tag],
                        "key_facts": [seg_fact],
                    },
                )
                v2_seg_docs.append(({seg_tag}, _hash_text_vector(memory_embedding_text(seg_rec, max_chars=900))))

        def _eval_bank(docs: list[tuple[set[str], dict[int, float]]]) -> tuple[float, float]:
            top1_hits = 0
            mrr_sum = 0.0
            for expected_tag, q in queries:
                qvec = _hash_text_vector(q)
                ranked = sorted(
                    docs,
                    key=lambda item: _cosine_sparse(qvec, item[1]),
                    reverse=True,
                )
                if ranked and expected_tag in ranked[0][0]:
                    top1_hits += 1
                for rank_idx, (tags_set, _dvec) in enumerate(ranked, start=1):
                    if expected_tag in tags_set:
                        mrr_sum += 1.0 / rank_idx
                        break
            total_q = float(len(queries))
            return top1_hits / total_q, mrr_sum / total_q

        v1_top1, v1_mrr = _eval_bank(v1_docs)
        v2_top1, v2_mrr = _eval_bank(v2_seg_docs)
        # Dual-Key v2 + topic segmentation must achieve >= 0.90 Top-1 & MRR and strictly beat v1 mixed.
        self.assertGreaterEqual(v2_top1, 0.90)
        self.assertGreaterEqual(v2_mrr, 0.92)
        self.assertGreater(v2_top1, v1_top1)
        self.assertGreater(v2_mrr, v1_mrr)


if __name__ == "__main__":
    unittest.main()

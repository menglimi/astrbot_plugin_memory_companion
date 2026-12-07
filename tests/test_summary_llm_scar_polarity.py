"""回归测试：总结 LLM 语义情感极性与未释怀伤害标记（零额外调用）。

覆盖四类核心场景：
  a) 含负向字眼的打趣/撒娇/反话（如「气死我了哈哈」「讨厌啦抱抱」）在
     emotional_polarity="positive" 或 unresolved_hurt=False 时：低伤痕权、高温暖度；
  b) 已道歉和好的冲突记忆（unresolved_hurt=False）：不得标成活跃伤痕；
  c) 真实未释怀的伤害（emotional_polarity="negative", unresolved_hurt=True），
     即使未命中字面冲突词也能被准确识别，且被动召回仍不扣关系动量、不压人物分量；
  d) 旧版/弱模型缺省或畸形字段：不报错、不阻断总结入库，平滑回退到确定性规则。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import MethodType

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.importance import ImportanceEvaluator  # noqa: E402
from core.models import EntityRef, MemoryRecord, SearchResult, SessionContext  # noqa: E402
from core.service import MemoryCompanionService  # noqa: E402
from core.summarizer import MemorySummarizer  # noqa: E402


def _sample_rows(texts: list[str]) -> list[dict]:
    return [
        {
            "id": f"ev-{idx}",
            "scope": "private",
            "event_type": "user_message" if idx % 2 == 0 else "bot_response",
            "speaker_id": "u-test" if idx % 2 == 0 else "bot-1",
            "speaker_name": "小木" if idx % 2 == 0 else "她",
            "content": text,
            "occurred_at": f"2026-06-01T12:0{idx}:00+08:00",
        }
        for idx, text in enumerate(texts, start=1)
    ]


class SummaryLlmScarPolarityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.summarizer = MemorySummarizer()
        self.evaluator = ImportanceEvaluator()

    def test_prompt_includes_emotional_polarity_and_unresolved_hurt_contract(self) -> None:
        rows = _sample_rows(["气死我了哈哈，讨厌啦快抱抱我。", "好啦好啦抱抱你。"])
        prompt = self.summarizer._build_prompt(rows, "私聊 小木")
        self.assertIn("emotional_polarity", prompt)
        self.assertIn("unresolved_hurt", prompt)
        self.assertIn("撒娇打趣", prompt)
        self.assertIn("已经道歉和好", prompt)

    def test_playful_banter_with_negative_words_stays_warm_and_zero_scar(self) -> None:
        rows = _sample_rows(["气死我了哈哈，讨厌啦快抱抱我，差点委屈哭了。", "好啦抱抱你。"])
        normalized = self.summarizer._normalize_payload(
            {
                "outcome": "memory",
                "summary": "2026-06-01 中午小木开玩笑说气死我了哈哈、讨厌啦快抱抱我，气氛轻松亲密。",
                "canonical_summary": "2026-06-01 中午小木与我撒娇打趣，气氛轻松愉快。",
                "summary_refs": ["ev-1", "ev-2"],
                "sentiment": "positive",
                "emotional_polarity": "positive",
                "unresolved_hurt": False,
                "importance": 0.72,
            },
            rows,
        )
        self.assertEqual([], normalized["_validation_errors"])
        self.assertEqual("positive", normalized["emotional_polarity"])
        self.assertIs(False, normalized["unresolved_hurt"])

        extra_meta = MemoryCompanionService._extract_summary_emotion_metadata(normalized)
        self.assertEqual({"emotional_polarity": "positive", "unresolved_hurt": False}, extra_meta)

        record = MemoryRecord(
            id="m-banter",
            memory_type="conversation_summary",
            content=normalized["summary"],
            metadata={"sentiment": normalized["sentiment"], **extra_meta},
        )
        dims = self.evaluator.persona_dimensions(record)
        self.assertEqual(0.0, dims["scar_weight"])
        self.assertGreaterEqual(dims["emotional_weight"], 0.46)

    def test_reconciled_conflict_with_unresolved_hurt_false_is_not_active_scar(self) -> None:
        rows = _sample_rows(["昨天吵架误会的事我都想通了，对不起让你委屈了。", "没关系，我们已经和好了。"])
        normalized = self.summarizer._normalize_payload(
            {
                "outcome": "memory",
                "summary": "2026-06-01 中午小木为之前的吵架误会道歉，双方已经和好释怀。",
                "canonical_summary": "2026-06-01 中午小木道歉并与我和好。",
                "summary_refs": ["ev-1", "ev-2"],
                "sentiment": "neutral",
                "emotional_polarity": "mixed",
                "unresolved_hurt": False,
                "importance": 0.75,
            },
            rows,
        )
        extra_meta = MemoryCompanionService._extract_summary_emotion_metadata(normalized)
        record = MemoryRecord(
            id="m-reconciled",
            memory_type="conversation_summary",
            content=normalized["summary"],
            metadata={"sentiment": normalized["sentiment"], **extra_meta},
        )
        dims = self.evaluator.persona_dimensions(record)
        self.assertLess(dims["scar_weight"], 0.25)
        self.assertFalse(
            MemoryCompanionService._is_genuine_scar_memory(
                record,
                {**record.metadata, "scar_weight": 0.75},
                0.75,
            )
        )

    def test_genuine_unresolved_hurt_detected_even_without_literal_keywords_and_no_momentum_penalty(self) -> None:
        # 措辞含蓄，不直接含「吵架/受伤/哭」字面词，依赖 LLM 语义标记识别真实未释怀伤害
        rows = _sample_rows(["那天你突然不回我消息，我到现在心里还是有个解不开的疙瘩。", "对不起，我当时疏忽了。"])
        normalized = self.summarizer._normalize_payload(
            {
                "outcome": "memory",
                "summary": "2026-06-01 中午小木坦言对之前被冷落一直耿耿于怀，心里仍有解不开的疙瘩。",
                "canonical_summary": "2026-06-01 中午小木表示对之前被冷落仍未释怀。",
                "summary_refs": ["ev-1", "ev-2"],
                "sentiment": "negative",
                "emotional_polarity": "negative",
                "unresolved_hurt": True,
                "importance": 0.80,
            },
            rows,
        )
        self.assertEqual("negative", normalized["emotional_polarity"])
        self.assertIs(True, normalized["unresolved_hurt"])

        extra_meta = MemoryCompanionService._extract_summary_emotion_metadata(normalized)
        record = MemoryRecord(
            id="m-subtle-hurt",
            memory_type="conversation_summary",
            content=normalized["summary"],
            scope="private",
            platform="qq",
            session_id="qq:FriendMessage:u-test",
            subject=EntityRef(kind="user", id="u-test"),
            object=EntityRef(kind="bot", id="bot-1"),
            metadata={"sentiment": normalized["sentiment"], **extra_meta},
        )
        dims = self.evaluator.persona_dimensions(record)
        self.assertGreaterEqual(dims["scar_weight"], 0.55)
        record.metadata.update(dims)
        self.assertTrue(
            MemoryCompanionService._is_genuine_scar_memory(record, record.metadata, dims["scar_weight"])
        )

        # 验证被动召回这条真实伤痕记忆仍然不会扣减关系动量，也不会跨轮次刷屏事件
        service = MemoryCompanionService.__new__(MemoryCompanionService)
        service._relationship_phase_state = {}
        service._emotional_event_queue = {}
        service._EMOTIONAL_EVENT_MAX_PER_SESSION = 10
        service._EMOTIONAL_EVENT_TTL = 3600.0
        service._emotional_event_last_cleanup = 0.0
        service._memory_recall_emotion_cooldown = {}
        service._save_relationship_phase_state = MethodType(lambda _self: None, service)

        ctx = SessionContext(
            session_id="qq:FriendMessage:u-test",
            scope="private",
            platform="qq",
            bot_id="bot-1",
            user_id="u-test",
            message_id="turn-1",
        )
        recalled = [SearchResult(record, score=0.9)]
        service._maybe_record_persona_touch(ctx, recalled, emotional_tone="neutral")
        state = service._get_relationship_phase(ctx)
        self.assertGreaterEqual(state["momentum"], 0.0)

        emitted_1 = service._collect_and_queue_emotional_events(ctx, recalled)
        self.assertEqual(1, len(emitted_1))
        self.assertEqual("scar_touched", emitted_1[0]["event_type"])
        ctx.message_id = "turn-2"
        self.assertEqual([], service._collect_and_queue_emotional_events(ctx, recalled))

    def test_missing_or_malformed_llm_fields_gracefully_fallback_to_deterministic_rules(self) -> None:
        rows = _sample_rows(["今天聊得很开心，分享了喜欢的音乐。", "我也喜欢这首歌。"])
        for bad_payload in (
            # 旧模型完全省略两个字段
            {
                "outcome": "memory",
                "summary": "2026-06-01 中午小木聊得很开心，分享了喜欢的音乐。",
                "summary_refs": ["ev-1"],
                "sentiment": "positive",
            },
            # 弱模型输出畸形类型
            {
                "outcome": "memory",
                "summary": "2026-06-01 中午小木聊得很开心，分享了喜欢的音乐。",
                "summary_refs": ["ev-1"],
                "sentiment": "positive",
                "emotional_polarity": ["positive"],
                "unresolved_hurt": {"maybe": 1},
            },
            {
                "outcome": "memory",
                "summary": "2026-06-01 中午小木聊得很开心，分享了喜欢的音乐。",
                "summary_refs": ["ev-1"],
                "sentiment": "positive",
                "emotional_polarity": "super_happy",
                "unresolved_hurt": "unknown",
            },
        ):
            with self.subTest(payload=bad_payload):
                normalized = self.summarizer._normalize_payload(bad_payload, rows)
                self.assertEqual([], normalized["_validation_errors"])
                self.assertEqual("", normalized["emotional_polarity"])
                self.assertIsNone(normalized["unresolved_hurt"])
                self.assertEqual({}, MemoryCompanionService._extract_summary_emotion_metadata(normalized))

                record = MemoryRecord(
                    id="m-fallback",
                    memory_type="conversation_summary",
                    content=normalized["summary"],
                    metadata={
                        "sentiment": normalized["sentiment"],
                        "emotional_polarity": bad_payload.get("emotional_polarity"),
                        "unresolved_hurt": bad_payload.get("unresolved_hurt"),
                    },
                )
                dims = self.evaluator.persona_dimensions(record)
                self.assertEqual(0.0, dims["scar_weight"])

        # 缺失 unresolved_hurt 但负向情绪的旧记录获得受控负向基线，显式冲突 signals 则达高伤痕阈值
        legacy_conflict = MemoryRecord(
            id="m-legacy-conflict",
            memory_type="conversation_summary",
            content="我们吵架了，觉得很受伤很委屈。",
            metadata={"sentiment": "negative"},
        )
        legacy_dims = self.evaluator.persona_dimensions(legacy_conflict)
        self.assertGreater(legacy_dims["scar_weight"], 0.30)

        structured_conflict = MemoryRecord(
            id="m-structured-conflict",
            memory_type="conversation_summary",
            content="我们吵架了，觉得很受伤很委屈。",
            metadata={
                "sentiment": "negative",
                "signals": {
                    "emotional_polarity": "negative",
                    "unresolved_hurt": True,
                    "relationship_phase": "conflict",
                    "dimensions": ["emotional", "relationship"],
                },
            },
        )
        structured_dims = self.evaluator.persona_dimensions(structured_conflict)
        self.assertGreaterEqual(structured_dims["scar_weight"], 0.55)

    def test_contradictory_positive_polarity_with_unresolved_hurt_true_stays_bounded(self) -> None:
        record = MemoryRecord(
            id="m-contradict",
            memory_type="conversation_summary",
            content="聊得很开心，虽然提起一点旧事。",
            metadata={
                "sentiment": "positive",
                "emotional_polarity": "positive",
                "unresolved_hurt": True,
            },
        )
        dims = self.evaluator.persona_dimensions(record)
        self.assertLess(dims["scar_weight"], 0.45)


if __name__ == "__main__":
    unittest.main()

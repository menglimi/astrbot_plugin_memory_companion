"""回归测试：P1-1 统一 signals 语义打分、P1-3 写侧互动情绪事件与承诺统计、P1-4 记忆反馈收严与批总结回流。

覆盖三组核心改造（全部 100% 合成数据，零外部调用）：
  1) P1-1：summarizer.py 输出统一 signals（兼容 mc-25 扁平字段），ImportanceEvaluator
     优先消费结构化维度/关系阶段/提及建议，根治「修复 bug/笑哭了/特别好吃」词表误判，
     同时保留确定性数值边界与群聊抑制；
  2) P1-3：私聊总结顺路产出 <=2 条 grounded interaction_events 写入 emotion_events
     （origin_kind="summary_observation"），群聊与转发消息硬拦截；store.py 的
     commitments 统计兼容 active assertion(commitment|relation)；
  3) P1-4：在线 _classify_memory_reaction 移除高频误伤子串且对 awkward 强制目标过滤，
     批总结向 bot_response 注入精简 injected_memory_ids 并受白名单与 delta 钳位护栏约束。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import MethodType

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.importance import ImportanceEvaluator  # noqa: E402
from core.models import EntityRef, MemoryRecord, SessionContext, utc_now  # noqa: E402
from core.service import MemoryCompanionService  # noqa: E402
from core.store import MemoryStore  # noqa: E402
from core.summarizer import MemorySummarizer  # noqa: E402


def _private_rows(messages: list[tuple[str, str, dict | None]]) -> list[dict]:
    rows = []
    for idx, (event_type, content, meta) in enumerate(messages, start=1):
        is_bot = event_type == "bot_response"
        rows.append({
            "id": f"ev-{idx}",
            "scope": "private",
            "event_type": event_type,
            "subject_id": "self" if is_bot else "u-p1",
            "content": content,
            "occurred_at": f"2026-07-01T18:0{idx}:00+08:00",
            "metadata": json.dumps(meta or {"sender_name": "她" if is_bot else "小木"}, ensure_ascii=False),
        })
    return rows


class P1SignalsImportanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.summarizer = MemorySummarizer()
        self.evaluator = ImportanceEvaluator()

    def test_structured_signals_prevent_lexicon_false_positives_on_tech_and_food_chats(self) -> None:
        # 1) 技术聊天含「冲突/修复/重新」，词表旧逻辑会误判 conflict/repair + scar_slow_decay
        tech_rows = _private_rows([
            ("user_message", "今天把那个 git 合并冲突解决并修复了两个 bug，重新部署上线了。", None),
            ("bot_response", "辛苦啦，顺利上线就好。", None),
        ])
        normalized_tech = self.summarizer._normalize_payload(
            {
                "outcome": "memory",
                "summary": "2026-07-01 晚上小木解决了 git 合并冲突并修复两个 bug，顺利重新部署上线。",
                "summary_refs": ["ev-1", "ev-2"],
                "sentiment": "neutral",
                "signals": {
                    "emotional_polarity": "neutral",
                    "unresolved_hurt": False,
                    "relationship_phase": "neutral",
                    "dimensions": [],
                    "mention_hint": "direct",
                },
                "importance": 0.62,
            },
            tech_rows,
        )
        self.assertEqual([], normalized_tech["_validation_errors"])
        extra_tech = MemoryCompanionService._extract_summary_emotion_metadata(normalized_tech)
        tech_rec = MemoryRecord(
            id="m-tech",
            memory_type="conversation_summary",
            content=normalized_tech["summary"],
            sayability="direct",
            confidence=0.78,
            metadata={"sentiment": "neutral", **extra_tech},
        )
        tech_dims = self.evaluator.persona_dimensions(tech_rec)
        self.assertEqual("neutral", tech_dims["relationship_phase"])
        self.assertEqual(0.0, tech_dims["scar_weight"])
        self.assertNotEqual("scar_slow_decay", tech_dims["decay_mode"])
        self.assertEqual("direct", tech_dims["mention_policy"])

        # 2) 美食闲聊含「笑哭了/特别好吃/画面」，词表旧逻辑会误激活 intimacy/vulnerability/creative/scar
        food_record = MemoryRecord(
            id="m-food",
            memory_type="conversation_summary",
            content="笑哭了，这家店菜特别好吃，动漫画面也很棒。",
            metadata={
                "sentiment": "positive",
                "signals": {
                    "emotional_polarity": "warm",
                    "unresolved_hurt": False,
                    "relationship_phase": "neutral",
                    "dimensions": ["preference"],
                    "mention_hint": "soft_echo",
                },
            },
        )
        food_dims = self.evaluator.persona_dimensions(food_record)
        self.assertEqual(0.0, food_dims["scar_weight"])
        self.assertGreaterEqual(food_dims["preference_weight"], 0.60)
        self.assertLess(food_dims["intimacy_weight"], 0.25)
        self.assertLess(food_dims["vulnerability_weight"], 0.25)
        self.assertLess(food_dims["creative_weight"], 0.25)

    def test_group_dampening_and_safety_mention_guardrails_stay_deterministic(self) -> None:
        group_summary = MemoryRecord(
            id="m-group-sig",
            memory_type="conversation_summary",
            scope="group",
            visibility="group_public",
            content="群里大家约定明天继续联机。",
            metadata={
                "signals": {
                    "emotional_polarity": "positive",
                    "unresolved_hurt": False,
                    "relationship_phase": "neutral",
                    "dimensions": ["promise", "open_loop", "self_continuity"],
                    "mention_hint": "direct",
                }
            },
        )
        dims = self.evaluator.persona_dimensions(group_summary)
        self.assertLessEqual(dims["promise_weight"], 0.25)
        self.assertLessEqual(dims["open_loop_weight"], 0.25)
        self.assertLessEqual(dims["self_continuity_weight"], 0.20)

        # 高伤痕冲突不能被 LLM 的 mention_hint="direct" 强行改成 direct
        scar_record = MemoryRecord(
            id="m-scar-guard",
            memory_type="conversation_summary",
            content="大吵一架非常受伤委屈哭了。",
            confidence=0.9,
            metadata={
                "sentiment": "negative",
                "signals": {
                    "emotional_polarity": "negative",
                    "unresolved_hurt": True,
                    "relationship_phase": "conflict",
                    "dimensions": ["emotional", "relationship"],
                    "mention_hint": "direct",
                },
            },
        )
        scar_dims = self.evaluator.persona_dimensions(scar_record)
        self.assertGreaterEqual(scar_dims["scar_weight"], 0.55)
        self.assertNotEqual("direct", scar_dims["mention_policy"])

    def test_flat_mc25_fields_remain_backward_compatible_in_signals(self) -> None:
        rows = _private_rows([("user_message", "气死我了哈哈抱抱", None)])
        normalized = self.summarizer._normalize_payload(
            {
                "outcome": "memory",
                "summary": "2026-07-01 晚上小木打趣说气死我了哈哈抱抱。",
                "summary_refs": ["ev-1"],
                "emotional_polarity": "positive",
                "unresolved_hurt": False,
            },
            rows,
        )
        self.assertEqual("positive", normalized["emotional_polarity"])
        self.assertIs(False, normalized["unresolved_hurt"])
        self.assertEqual({}, normalized["signals"])
        extra = MemoryCompanionService._extract_summary_emotion_metadata(normalized)
        self.assertEqual({"emotional_polarity": "positive", "unresolved_hurt": False}, extra)


class P1InteractionEventsAndCommitmentsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = MemoryStore(Path(self.temp.name) / "memory_companion.db")
        self.store.initialize()
        self.addCleanup(self.store.close)
        self.service = MemoryCompanionService.__new__(MemoryCompanionService)
        self.service.store = self.store
        self.service._bot_subject_id = MethodType(lambda _self, ctx: ctx.bot_id or "bot-1", self.service)
        self.summarizer = MemorySummarizer()

    async def test_private_interaction_events_persist_with_cap_dedupe_and_group_block(self) -> None:
        rows = _private_rows([
            ("user_message", "刚才是我太急了，对不起让你难过。", None),
            ("bot_response", "没关系的，说开就好。", None),
            ("user_message", "谢谢你一直耐心安慰我，有你在真安心。", None),
        ])
        normalized = self.summarizer._normalize_payload(
            {
                "outcome": "memory",
                "summary": "2026-07-01 晚上小木为语气太急道歉并感谢我的安慰。",
                "summary_refs": ["ev-1", "ev-3"],
                "interaction_events": [
                    {"event_type": "apology", "intensity": 0.7, "valence": 0.4, "refs": ["ev-1"]},
                    {"event_type": "comfort", "intensity": 80, "valence": 0.8, "refs": ["ev-3"]},
                    {"event_type": "praise", "intensity": 0.9, "valence": 0.9, "refs": ["ev-3"]},  # 超 2 条上限应截断
                    {"event_type": "hurt", "intensity": 0.9, "valence": -0.9, "refs": ["ev-2"]},  # bot_response ref 应拒绝
                    {"event_type": "invalid_type", "intensity": 0.5, "valence": 0.0, "refs": ["ev-1"]},
                ],
            },
            rows,
        )
        self.assertEqual(2, len(normalized["interaction_events"]))
        self.assertEqual(["apology", "comfort"], [e["event_type"] for e in normalized["interaction_events"]])
        self.assertAlmostEqual(0.8, normalized["interaction_events"][1]["intensity"], places=3)

        ctx = SessionContext(
            session_id="qq:FriendMessage:u-p1",
            scope="private",
            platform="qq",
            bot_id="bot-1",
            user_id="u-p1",
        )
        stored_1 = await self.service._persist_summary_interaction_events(ctx, normalized, "batch-1", rows)
        stored_2 = await self.service._persist_summary_interaction_events(ctx, normalized, "batch-1", rows)
        self.assertEqual(2, stored_1)
        self.assertEqual(2, stored_2)

        persisted = await self.store.list_emotion_events(bot_id="bot-1", session_id=ctx.session_id, limit=10)
        # 相同 batch_id + event_type 幂等去重，数据库始终只有 2 条
        self.assertEqual(2, len(persisted))
        self.assertTrue(all(ev["origin_kind"] == "summary_observation" for ev in persisted))
        self.assertEqual({"apology", "comfort"}, {ev["event_type"] for ev in persisted})

        # 群聊场景硬禁止写入 interaction_events
        group_ctx = SessionContext(
            session_id="qq:GroupMessage:g1",
            scope="group",
            platform="qq",
            bot_id="bot-1",
            group_id="g1",
            user_id="u-p1",
        )
        self.assertEqual(0, await self.service._persist_summary_interaction_events(group_ctx, normalized, "batch-g", rows))

    async def test_person_weight_commitments_counts_active_commitment_and_relation_assertions(self) -> None:
        # 1) Active commitment assertion -> 计入 commitments
        await self.store.insert_memory(
            MemoryRecord(
                id="assert-commit-1",
                memory_type="assertion",
                subject=EntityRef(kind="user", id="u-bond"),
                object=EntityRef(kind="bot", id="bot-1"),
                scope="private",
                platform="qq",
                owner_bot_id="bot-1",
                lifecycle="stable_memory",
                content="答应年底一起看雪",
                metadata={
                    "profile_dimension": "commitment",
                    "profile_state": "active",
                    "profile_polarity": "positive",
                },
            )
        )
        # 2) Active relation assertion -> 计入 commitments
        await self.store.insert_memory(
            MemoryRecord(
                id="assert-rel-1",
                memory_type="assertion",
                subject=EntityRef(kind="user", id="u-bond"),
                object=EntityRef(kind="bot", id="bot-1"),
                scope="private",
                platform="qq",
                owner_bot_id="bot-1",
                lifecycle="stable_memory",
                content="彼此是很重要的朋友",
                metadata={
                    "profile_dimension": "relation",
                    "profile_state": "active",
                    "profile_polarity": "positive",
                },
            )
        )
        # 3) Candidate / negative / unrelated preference -> 不计入 commitments
        await self.store.insert_memory(
            MemoryRecord(
                id="assert-cand-1",
                memory_type="assertion",
                subject=EntityRef(kind="user", id="u-bond"),
                object=EntityRef(kind="bot", id="bot-1"),
                scope="private",
                platform="qq",
                owner_bot_id="bot-1",
                lifecycle="short_term_candidate",
                content="随口说的约定",
                metadata={
                    "profile_dimension": "commitment",
                    "profile_state": "candidate",
                    "profile_polarity": "positive",
                },
            )
        )
        await self.store.insert_memory(
            MemoryRecord(
                id="assert-neg-1",
                memory_type="assertion",
                subject=EntityRef(kind="user", id="u-bond"),
                object=EntityRef(kind="bot", id="bot-1"),
                scope="private",
                platform="qq",
                owner_bot_id="bot-1",
                lifecycle="stable_memory",
                content="不再继续那个约定",
                metadata={
                    "profile_dimension": "commitment",
                    "profile_state": "active",
                    "profile_polarity": "negative",
                },
            )
        )
        stats = self.store._person_weight_stats_sync("u-bond", "qq", "bot-1")
        self.assertEqual(2, stats["commitment_count"])


class P1ReactionClassificationAndSummaryFeedbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = MemoryStore(Path(self.temp.name) / "memory_companion.db")
        self.store.initialize()
        self.addCleanup(self.store.close)
        self.summarizer = MemorySummarizer()

    def test_online_reaction_classifier_eliminates_high_fp_substrings(self) -> None:
        classify = MemoryCompanionService._classify_memory_reaction
        # Schema-first: raw text without structured LLM reaction never triggers substring guesses.
        for raw in (
            "不是吧你居然还记得！太感动了",
            "其实是我自己也忘了，谢谢你提醒",
            "其实是下雨了才堵车",
            "你真的太烦了",
            "今天被老板骂哭了",
            "算了今天不加班了",
            "那件事早过去了",
            "我对这个没兴趣",
            "我觉得不对劲",
            "你记错了，我不喝牛奶",
        ):
            self.assertEqual("", classify(raw))
        # Validated structured reactions pass cleanly; invalid labels are rejected.
        self.assertEqual("corrected", classify("你记错了，我不喝牛奶", structured_reaction="corrected"))
        self.assertEqual("denied", classify("没有这回事，我没说过", structured_reaction="denied"))
        self.assertEqual("awkward", classify("别提这事了，好尴尬", structured_reaction="awkward"))
        self.assertEqual("accepted", classify("对啊，就是这个", structured_reaction="accepted"))
        self.assertEqual("", classify("对啊", structured_reaction="unknown_label"))

    async def test_online_awkward_enforces_target_filter_and_batch_feedback_respects_whitelist(self) -> None:
        # 准备两条被注入记忆：一条谈滑雪，一条谈吉他
        await self.store.insert_memory(
            MemoryRecord(
                id="mem-ski",
                memory_type="conversation_summary",
                subject=EntityRef(kind="user", id="u-p1"),
                object=EntityRef(kind="bot", id="bot-1"),
                scope="private",
                platform="qq",
                owner_bot_id="bot-1",
                content="上次去崇礼滑雪摔了一跤特别尴尬。",
                confidence=0.8,
                metadata={"mentionability_score": 0.6},
            )
        )
        await self.store.insert_memory(
            MemoryRecord(
                id="mem-guitar",
                memory_type="conversation_summary",
                subject=EntityRef(kind="user", id="u-p1"),
                object=EntityRef(kind="bot", id="bot-1"),
                scope="private",
                platform="qq",
                owner_bot_id="bot-1",
                content="周末在家里练木吉他弹唱。",
                confidence=0.8,
                metadata={"mentionability_score": 0.6},
            )
        )

        # 1) bot_response JSONL 携带精简 injected_memory_ids，且提示词按需包含 memory_feedback 规则
        rows = _private_rows([
            (
                "bot_response",
                "哈哈我还记得你去崇礼滑雪摔跤和练木吉他的事。",
                {
                    "sender_name": "她",
                    "memory_companion_injection_state": {
                        "feedback_target_memory_ids": ["mem-ski", "mem-guitar"],
                    },
                },
            ),
            ("user_message", "别提滑雪摔跤那事了，好尴尬！不过你居然还记得我练吉他，好感动。", None),
        ])
        lines, _ = self.summarizer._transcript_lines_and_rows(rows)
        first_line = json.loads(lines[0])
        self.assertEqual(["mem-ski", "mem-guitar"], first_line.get("injected_memory_ids"))
        prompt = self.summarizer._build_prompt(rows, "私聊 小木")
        self.assertIn("memory_feedback", prompt)

        # 2) _normalize_memory_feedback 严格拦截白名单外的 memory_id 和伪造 bot ref
        normalized = self.summarizer._normalize_payload(
            {
                "outcome": "memory",
                "summary": "2026-07-01 晚上小木对重提滑雪摔跤感到尴尬，但对记得练吉他很感动。",
                "summary_refs": ["ev-1", "ev-2"],
                "memory_feedback": [
                    {"memory_id": "mem-ski", "reaction": "awkward", "refs": ["ev-2"]},
                    {"memory_id": "mem-guitar", "reaction": "touched", "refs": ["ev-2"]},
                    {"memory_id": "mem-unauthorized", "reaction": "denied", "refs": ["ev-2"]},
                    {"memory_id": "mem-ski", "reaction": "denied", "refs": ["ev-1"]},
                ],
            },
            rows,
        )
        self.assertEqual(2, len(normalized["memory_feedback"]))
        self.assertEqual(
            [("mem-ski", "awkward"), ("mem-guitar", "touched")],
            [(item["memory_id"], item["reaction"]) for item in normalized["memory_feedback"]],
        )

        # 3) _apply_summary_memory_feedback 使用固定 delta 钳位且幂等不重复扣分
        service = MemoryCompanionService.__new__(MemoryCompanionService)
        service.store = self.store
        ctx = SessionContext(
            session_id="qq:FriendMessage:u-p1",
            scope="private",
            platform="qq",
            bot_id="bot-1",
            user_id="u-p1",
        )
        applied_1 = await service._apply_summary_memory_feedback(ctx, normalized, "batch-fb", rows)
        applied_2 = await service._apply_summary_memory_feedback(ctx, normalized, "batch-fb", rows)
        self.assertEqual(2, applied_1)
        self.assertEqual(0, applied_2)  # 同一 bot_response source_id 已记录，不重复叠加

        updated = await self.store.get_memories_by_ids(["mem-ski", "mem-guitar"])
        self.assertAlmostEqual(0.48, updated["mem-ski"].metadata["mentionability_score"], places=2)
        self.assertAlmostEqual(0.74, updated["mem-guitar"].metadata["mentionability_score"], places=2)

    async def test_online_awkward_filters_targets_instead_of_penalizing_all_injected(self) -> None:
        await self.store.insert_memory(
            MemoryRecord(
                id="mem-awk-ski",
                memory_type="conversation_summary",
                subject=EntityRef(kind="user", id="u-p1"),
                object=EntityRef(kind="bot", id="bot-1"),
                scope="private",
                platform="qq",
                owner_bot_id="bot-1",
                content="上次在崇礼滑雪摔跤，真的很丢人。",
                confidence=0.8,
                metadata={"mentionability_score": 0.6},
            )
        )
        await self.store.insert_memory(
            MemoryRecord(
                id="mem-awk-tea",
                memory_type="conversation_summary",
                subject=EntityRef(kind="user", id="u-p1"),
                object=EntityRef(kind="bot", id="bot-1"),
                scope="private",
                platform="qq",
                owner_bot_id="bot-1",
                content="喜欢喝乌龙茶配绿豆糕。",
                confidence=0.8,
                metadata={"mentionability_score": 0.6},
            )
        )
        service = MemoryCompanionService.__new__(MemoryCompanionService)
        service.store = self.store
        service.config = type("Cfg", (), {"bool": staticmethod(lambda _k, d=True: d)})()
        service._window_reset_boundaries = {}
        async def _recent(**_kw):
            return [{
                "id": "tl-bot-1",
                "event_type": "bot_response",
                "metadata": json.dumps({
                    "memory_companion_injection_state": {
                        "feedback_target_memory_ids": ["mem-awk-ski", "mem-awk-tea"],
                    }
                }),
            }]
        service._recent_timeline_cached = _recent
        # 1) 未命中任何具体记忆的泛泛结构化反应应直接跳过，不连坐全部注入记忆
        vague_ctx = SessionContext(
            session_id="qq:FriendMessage:u-p1",
            scope="private",
            platform="qq",
            bot_id="bot-1",
            user_id="u-p1",
            message_text="别提了，好尴尬",
        )
        await service._apply_user_reaction_feedback(vague_ctx, structured_reaction="awkward")
        before_specific = await self.store.get_memories_by_ids(["mem-awk-ski", "mem-awk-tea"])
        self.assertAlmostEqual(0.60, before_specific["mem-awk-ski"].metadata["mentionability_score"], places=2)
        self.assertAlmostEqual(0.60, before_specific["mem-awk-tea"].metadata["mentionability_score"], places=2)

        # 2) 明确提到崇礼滑雪摔跤且携带结构化反应时，仅扣 mem-awk-ski，绝不连坐无关的 mem-awk-tea
        ctx = SessionContext(
            session_id="qq:FriendMessage:u-p1",
            scope="private",
            platform="qq",
            bot_id="bot-1",
            user_id="u-p1",
            message_text="别提了，崇礼滑雪摔跤那次好尴尬",
        )
        await service._apply_user_reaction_feedback(ctx, structured_reaction="awkward")
        fetched = await self.store.get_memories_by_ids(["mem-awk-ski", "mem-awk-tea"])
        self.assertAlmostEqual(0.48, fetched["mem-awk-ski"].metadata["mentionability_score"], places=2)
        self.assertAlmostEqual(0.60, fetched["mem-awk-tea"].metadata["mentionability_score"], places=2)


if __name__ == "__main__":
    unittest.main()
